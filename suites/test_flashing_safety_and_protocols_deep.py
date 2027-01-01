"""Deep live E2E tests for flashing safety, DTC/ECU tools, protocols, DBC, and sensors."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.external_sensors import (
    PtySerialEmitter,
    UdpJsonSensorEmitter,
    encode_aem_uego_serial_line,
    encode_aem_xseries_can_frame,
    encode_innovate_mts_packet,
    encode_nmea_rmc,
)
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.protocol_state import DEFAULT_CAL_ID, DEFAULT_VIN, EEPROM_SIZE
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_ADDR,
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    build_synthetic_rom_image,
    compute_sum16_be,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_FLASH_PROVIDER_ID = "e2e.uds_flash"
_KNOWN_PREV_ROM_ID = "E2E_KNOWN_PREV_8K"
_ALL_TARGETS_SENTINEL = "__all_compatible_targets__"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.08,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _wait_for_toast(session: StudioSession, substring: str, *, timeout: float = 10.0) -> None:
    session.client.wait_for_state(
        lambda s: any(substring in str(t.get("text", "")) for t in s.get("toasts", ())),
        timeout=timeout,
        description=f"toast containing {substring!r}",
    )


def _virtual_can_settings(addr: str, *, listen_only: bool = False) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


def _flash_log_text(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))


def _wait_for_flash_idle(client: BridgeClient, *, timeout: float = 20.0) -> None:
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")),
        timeout=timeout,
        description="FlashDialog idle (close button enabled)",
    )


def _wait_for_flash_log(
    client: BridgeClient,
    *substrings: str,
    start_offset: int = 0,
    case_sensitive: bool = True,
    timeout: float = 25.0,
) -> str:
    last_slice = ""

    def _matches() -> bool:
        nonlocal last_slice
        full = _flash_log_text(client)
        last_slice = full[start_offset:]
        hay = last_slice if case_sensitive else last_slice.lower()
        needles = substrings if case_sensitive else tuple(s.lower() for s in substrings)
        return all(n in hay for n in needles)

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"FlashDialog log containing {substrings!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for FlashDialog log {substrings!r}; log_slice={last_slice!r}"
        ) from exc
    _wait_for_flash_idle(client, timeout=timeout)
    return last_slice


def _open_flash_dialog(session: StudioSession, *, wait_identify: bool = True) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.flash")
    client.select_combo({"ui_id": "dialog.flash.provider"}, data=_FLASH_PROVIDER_ID)
    if wait_identify:
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")
            ),
            timeout=10.0,
            description="FlashDialog identify_btn enabled",
        )


def _select_flash_image(client: BridgeClient, rom_path: Path) -> None:
    client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=rom_path, accept=True)
    client.wait_for_modal(ui_id="dialog.flash")
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.write_btn"}).get("enabled")),
        timeout=10.0,
        description="FlashDialog write_btn enabled",
    )


def _load_dbc_via_ui(session: StudioSession, dbc_path: Path) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.dbc.load_file", async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=dbc_path, accept=True)
    client.wait_for_no_modal()
    _wait_for_toast(session, f"Loaded DBC {dbc_path.name}")


def _build_prefix_only_rom() -> bytes:
    """Mutate bytes only inside [0..256) while keeping sum16 checksum unchanged."""
    buf = bytearray(build_synthetic_rom_image())
    word_a = 0x1234
    word_b = (0xFFFE - word_a) & 0xFFFF
    buf[0x0000:0x0002] = word_a.to_bytes(2, "big")
    buf[0x0002:0x0004] = word_b.to_bytes(2, "big")
    assert compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR) == int.from_bytes(
        buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
        "big",
    )
    return bytes(buf)


def _build_cal_only_rom() -> bytes:
    """Mutate bytes only inside [256..4096) while keeping sum16 checksum unchanged."""
    buf = bytearray(build_synthetic_rom_image())
    orig_fuel = int.from_bytes(buf[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2], "big")
    orig_pad = int.from_bytes(buf[0x0280:0x0282], "big")
    delta = 20
    buf[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] = ((orig_fuel + delta) & 0xFFFF).to_bytes(2, "big")
    buf[0x0280:0x0282] = ((orig_pad - delta) & 0xFFFF).to_bytes(2, "big")
    assert compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR) == int.from_bytes(
        buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
        "big",
    )
    return bytes(buf)


def _build_modified_rom(*, rev_limit: int = 7200, corrupt_checksum: bool = False) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    packed = rev_limit.to_bytes(2, "big")
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    if corrupt_checksum:
        cs ^= 0xFFFF
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")
    return bytes(buf)


def _build_complex_dbc_text() -> str:
    ext_id = 0x80000000 | 0x123
    return (
        'VERSION ""\n'
        "BS_:\n"
        "BU_: ECU\n"
        f"BO_ {ext_id} ExtSensorMsg: 8 ECU\n"
        ' SG_ boost_signed : 7|16@0- (0.1,0) [-3276.8|3276.7] "kPa" Vector__XXX\n'
        ' SG_ mux_id M : 16|8@1+ (1,0) [0|255] "" Vector__XXX\n'
        ' SG_ branch_a_val m0 : 24|16@1+ (1,0) [0|65535] "u" Vector__XXX\n'
        ' SG_ branch_b_val m1 : 24|16@1+ (1,0) [0|65535] "u" Vector__XXX\n'
    )


def _encode_complex_ext_frame(boost_kpa: float, mux_id: int, branch_val: int) -> bytes:
    raw_boost = round(boost_kpa / 0.1)
    return (
        raw_boost.to_bytes(2, "big", signed=True)
        + bytes((mux_id & 0xFF,))
        + (branch_val & 0xFFFF).to_bytes(2, "little")
        + b"\x00\x00\x00"
    )


def _snapshot_values(mcp: McpHttpClient, channels: list[str]) -> dict[str, Any]:
    snap = _parse_tool_payload(mcp.call_tool("get_live_snapshot", {"channels": channels}))
    raw = snap.get("values")
    return raw if isinstance(raw, dict) else {}


def _is_close(val: object, target: float, abs_tol: float) -> bool:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return False
    return math.isclose(float(val), target, abs_tol=abs_tol)


def _is_missing_or_nan(val: object) -> bool:
    if val is None:
        return True
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return not math.isfinite(float(val))
    return False


def _modal_label_texts(client: BridgeClient) -> list[str]:
    matches = client.query({"class_name": "QLabel", "scope": "modal"}, limit=50).get("matches", [])
    return [str(m.get("text", "")) for m in matches]


def _confirm_mode_entries(client: BridgeClient) -> list[str]:
    info = client.get_widget_info({"ui_id": "dialog.flash_confirm.mode"})
    count = int(info.get("count") or 0)
    entries: list[str] = []
    for idx in range(count):
        res = client.select_combo({"ui_id": "dialog.flash_confirm.mode"}, index=idx)
        entries.append(str(res.get("text", "")))
    if count > 0:
        client.select_combo({"ui_id": "dialog.flash_confirm.mode"}, index=0)
    return entries


def test_flash_protected_prefix_block_ref_known_supersession_and_toctou(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    prefix_rom = tmp_path / "prefix_only.bin"
    cal_rom = tmp_path / "cal_only.bin"
    readback_path = tmp_path / "baseline_read.bin"
    prefix_rom.write_bytes(_build_prefix_only_rom())
    cal_rom.write_bytes(_build_cal_only_rom())

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_FLASH_PROTECTED_PREFIX": "256",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client

        try:
            _open_flash_dialog(session)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", SYNTH_ROM_ID, start_offset=off)

            # Read baseline ROM to establish _ecu_baseline_bytes.
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=readback_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "ROM read complete", start_offset=off)

            # Prefix-only edits inside [0..256) are ignored by protected_prefix_bytes.
            _select_flash_image(client, prefix_rom)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.compare_btn"})
            _wait_for_flash_log(
                client,
                "Writable flash [0x100..end] is identical",
                start_offset=off,
            )

            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            prefix_modes = _confirm_mode_entries(client)
            assert any("Full flash (0x100..end)" in m for m in prefix_modes), prefix_modes
            assert any("Calibrations only" in m for m in prefix_modes), prefix_modes
            assert any("byte-identical" in lbl.lower() for lbl in _modal_label_texts(client)), (
                _modal_label_texts(client)
            )
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")

            # Cal-only edits inside [256..4096) offer block_ref fast write first.
            _select_flash_image(client, cal_rom)
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            cal_modes = _confirm_mode_entries(client)
            assert "Calibrations only (0x100..0xFFF, fast)" in cal_modes[0]
            assert any("Full flash (0x100..end)" in m for m in cal_modes)
            client.select_combo({"ui_id": "dialog.flash_confirm.mode"}, data="block_ref")
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "ECU write complete", start_offset=off)

            # Known supersession: E2E_KNOWN_PREV_8K -> E2E_SYNTH_8K.
            ctrl.set_identity(sw_version=_KNOWN_PREV_ROM_ID)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", _KNOWN_PREV_ROM_ID, start_offset=off)

            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            cf_labels = " ".join(_modal_label_texts(client))
            assert _KNOWN_PREV_ROM_ID in cf_labels and SYNTH_ROM_ID in cf_labels, cf_labels
            assert "not listed in compatibility catalog" not in cf_labels.lower(), cf_labels
            cf_modes = _confirm_mode_entries(client)
            assert len(cf_modes) == 1 and "Full flash (0x100..end)" in cf_modes[0]
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(
                client,
                "ECU write complete",
                "Cross-flash complete",
                start_offset=off,
            )

            # Verify _best_reference_for_target does NOT reuse stale pre-cross-flash baseline.
            _select_flash_image(client, cal_rom)
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            post_cf_modes = _confirm_mode_entries(client)
            assert len(post_cf_modes) == 1 and "Full flash (0x100..end)" in post_cf_modes[0], (
                post_cf_modes
            )
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")

            # TOCTOU check: identify as E2E_KNOWN_PREV_8K, mutate ECU ID before confirming.
            ctrl.set_identity(sw_version=_KNOWN_PREV_ROM_ID)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", _KNOWN_PREV_ROM_ID, start_offset=off)
            writes_before = int(ctrl.get_stats()["stats"]["flash_writes_committed"])

            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            ctrl.set_identity(sw_version="E2E_UNEXPECTED_8K")
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(
                client,
                "does not match confirmed ECU ROM ID",
                "WRITE failed",
                start_offset=off,
            )
            assert int(ctrl.get_stats()["stats"]["flash_writes_committed"]) == writes_before
        finally:
            _dismiss_active_modal_if_any(session)


def test_flash_confirm_recalc_bus_conflict_preflight_readback_and_eeprom_guards(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_dbc.dbc"
    bad_cs_path = tmp_path / "bad_cs.bin"
    wrong_size_rom = tmp_path / "wrong_4k.bin"
    readback_path = tmp_path / "readback_open.bin"
    wrong_eep_path = tmp_path / "eep_128.bin"
    valid_eep_path = tmp_path / "eep_256.bin"
    existing_bkp = tmp_path / "already_exists.bin"
    new_bkp = tmp_path / "fresh_backup.bin"

    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    bad_cs_path.write_bytes(_build_modified_rom(rev_limit=7250, corrupt_checksum=True))
    wrong_size_rom.write_bytes(b"\xff" * 4096)
    wrong_eep_path.write_bytes(b"\xaa" * 128)
    existing_bkp.write_bytes(b"\x00")

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu, ecu.control_client() as ctrl:
        orig_eep = bytes.fromhex(ctrl.get_stats()["eeprom_hex"])
        assert len(orig_eep) == EEPROM_SIZE
        valid_eep_path.write_bytes(orig_eep)

        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client

        try:
            # Start live CAN telemetry -> FlashDialog displays conflict banner.
            _load_dbc_via_ui(session, dbc_path)
            client.click({"ui_id": "shell.btn.connect"})
            mcp = session.mcp_http()
            mcp.initialize()
            _wait_until(
                lambda: isinstance(_snapshot_values(mcp, [_DBC_RPM_KEY]).get(_DBC_RPM_KEY), float),
                timeout=10.0,
                description="live telemetry streaming before FlashDialog",
            )

            _open_flash_dialog(session, wait_identify=False)
            assert client.get_widget_info({"ui_id": "dialog.flash.disconnect_bus_btn"}).get(
                "visible"
            )
            assert (
                client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")
                is False
            )
            client.click({"ui_id": "dialog.flash.disconnect_bus_btn"})
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")
                ),
                timeout=10.0,
                description="identify_btn enabled after disconnecting live bus",
            )

            # Settings button opens SettingsDialog and returns to FlashDialog.
            client.click({"ui_id": "dialog.flash.settings_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.settings")
            client.dialog_action("reject")
            client.wait_for_modal(ui_id="dialog.flash")

            # Read ROM + Open Readback + Clear Log.
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=readback_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "ROM read complete", start_offset=off)
            assert (
                client.get_widget_info({"ui_id": "dialog.flash.open_readback_btn"}).get("enabled")
                is True
            )
            client.click({"ui_id": "dialog.flash.open_readback_btn"})
            _wait_for_flash_log(client, "Opened readback in ROM Editor")
            client.click({"ui_id": "dialog.flash.clear_log_btn"})
            _wait_until(
                lambda: _flash_log_text(client) == "",
                timeout=5.0,
                description="FlashDialog log cleared",
            )

            # Corrupted checksum blocked until FlashConfirmDialog.recalc_btn clicked.
            _select_flash_image(client, bad_cs_path)
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            assert (
                client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"}).get("enabled")
                is False
            )
            assert (
                client.get_widget_info({"ui_id": "dialog.flash_confirm.recalc_btn"}).get("visible")
                is True
            )
            client.click({"ui_id": "dialog.flash_confirm.recalc_btn"})
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"}).get(
                        "enabled"
                    )
                ),
                timeout=5.0,
                description="confirm_btn enabled after recalc_btn",
            )
            # Cancel first to verify cancel_btn aborts cleanly without writing.
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            assert int(ctrl.get_stats()["stats"]["flash_writes_committed"]) == 0

            # Now confirm write succeeds.
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "ECU write complete", start_offset=off)

            # Bootloader mode blocks normal Write ROM.
            ctrl.set_fault(in_bootloader=True)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", start_offset=off)
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            assert (
                client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"}).get("enabled")
                is False
            )
            assert any("bootloader" in t.lower() for t in _modal_label_texts(client))
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            ctrl.set_fault(in_bootloader=False)

            # Wrong ROM file size blocks Write ROM.
            _select_flash_image(client, wrong_size_rom)
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            assert (
                client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"}).get("enabled")
                is False
            )
            assert any("size" in t.lower() for t in _modal_label_texts(client))
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")

            # Wrong EEPROM size rejected safely with warning dialog.
            client.click({"ui_id": "dialog.flash.write_eeprom_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=wrong_eep_path, accept=True)
            client.wait_for_modal(class_name="QMessageBox")
            assert any("256 bytes" in t for t in _modal_label_texts(client))
            client.dialog_action("accept")
            client.wait_for_modal(ui_id="dialog.flash")

            # EepromWriteConfirmDialog: existing backup blocks confirm; all pages + auto-reboot.
            client.click({"ui_id": "dialog.flash.write_eeprom_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=valid_eep_path, accept=True)
            client.wait_for_modal(ui_id="dialog.eeprom_confirm")
            client.set_text({"ui_id": "dialog.eeprom_confirm.backup_path"}, str(existing_bkp))
            _wait_until(
                lambda: (
                    not bool(
                        client.get_widget_info({"ui_id": "dialog.eeprom_confirm.confirm_btn"}).get(
                            "enabled"
                        )
                    )
                ),
                timeout=5.0,
                description="EEPROM confirm disabled when backup path exists",
            )
            assert any("already exists" in t.lower() for t in _modal_label_texts(client))

            client.set_text({"ui_id": "dialog.eeprom_confirm.backup_path"}, str(new_bkp))
            client.select_combo({"ui_id": "dialog.eeprom_confirm.mode"}, data=False)
            client.click({"ui_id": "dialog.eeprom_confirm.auto_reboot_check"})
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.eeprom_confirm.confirm_btn"}).get(
                        "enabled"
                    )
                ),
                timeout=5.0,
                description="EEPROM confirm re-enabled for new backup path",
            )
            resets_before = int(ctrl.get_stats()["stats"]["ecu_resets"])
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.eeprom_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "EEPROM write complete", start_offset=off)
            assert new_bkp.read_bytes() == orig_eep
            snap_after = ctrl.get_stats()
            assert int(snap_after["stats"]["eeprom_writes"]) >= 8
            assert int(snap_after["stats"]["ecu_resets"]) > resets_before

            client.click({"ui_id": "dialog.flash.close_btn"})
            client.wait_for_no_modal()
            assert (
                client.get_widget_info(
                    {"ui_id": "dock.rom_tree.rom_id_badge", "visible_only": False}
                ).get("text")
                == SYNTH_ROM_ID
            )
        finally:
            _dismiss_active_modal_if_any(session)


def test_flash_abort_pre_and_post_ponr(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    read_out = tmp_path / "aborted_read.bin"
    mod_rom = tmp_path / "mod_delay.bin"
    mod_rom.write_bytes(_build_modified_rom(rev_limit=7100))

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_FLASH_DELAY_MS": "120",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client

        try:
            _open_flash_dialog(session)

            # Pre-PONR abort during Read ROM.
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=read_out, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.abort_btn"}).get("enabled")
                ),
                timeout=10.0,
                description="abort_btn enabled during Read ROM",
            )
            client.click({"ui_id": "dialog.flash.abort_btn"})
            _wait_for_flash_log(
                client,
                "aborted",
                start_offset=off,
                case_sensitive=False,
                timeout=20.0,
            )

            # Post-PONR abort button is disabled once write enters erasing/writing.
            _select_flash_image(client, mod_rom)
            off = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            saw_ponr_locked = False
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                log_slice = _flash_log_text(client)[off:].upper()
                abort_en = bool(
                    client.get_widget_info({"ui_id": "dialog.flash.abort_btn"}).get("enabled")
                )
                if ("[WRITING]" in log_slice or "[ERASING]" in log_slice) and not abort_en:
                    saw_ponr_locked = True
                    break
                if bool(client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")):
                    break
                time.sleep(0.05)
            _wait_for_flash_log(client, "ECU write complete", start_offset=off, timeout=30.0)
            assert saw_ponr_locked, "Expected abort_btn disabled during PONR erasing/writing"
        finally:
            _dismiss_active_modal_if_any(session)


def test_dtc_manager_uds_pending_permanent_scan_all_and_nrc_errors(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_permanent_dtcs([0x0442])
        ctrl.set_uds_dtcs(
            [(0x030012, 0x09)],
            snapshots={"0x030012": {"rpm": 3100.0, "coolant_c": 95.0}},
        )

        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client

        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

            # OBD-II confirmed + pending (default: pending=True, permanent=False -> 3 rows).
            assert client.get_widget_info({"ui_id": "dialog.dtc.pending_check"}).get("checked")
            assert not client.get_widget_info({"ui_id": "dialog.dtc.permanent_check"}).get(
                "checked"
            )
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 3,
                description="OBD-II read returned 3 rows (confirmed + pending)",
            )

            # Include permanent -> 4 rows.
            client.click({"ui_id": "dialog.dtc.permanent_check"})
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 4,
                description="OBD-II read returned 4 rows with permanent enabled",
            )

            # Confirmed only -> 2 rows.
            client.click({"ui_id": "dialog.dtc.pending_check"})
            client.click({"ui_id": "dialog.dtc.permanent_check"})
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 2,
                description="OBD-II read returned 2 confirmed rows",
            )

            # UDS target: 24-bit DTC P0300-12 + 0x19 0x04 freeze frame.
            client.select_combo({"ui_id": "dialog.dtc.session"}, text="E2E Virtual ECU (UDS)")
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 1,
                description="UDS target returned 1 DTC",
            )
            client.select_list_item({"ui_id": "dialog.dtc.table"}, row=0, click=True)
            client.click({"ui_id": "dialog.dtc.freeze_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.ff_table"})["count"] >= 1,
                description="UDS 0x19 0x04 freeze frame populated",
            )

            # NRC override 0x22 surfaces clean error message without crashing.
            ctrl.set_nrc_override(0x19, 0x22)
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: (
                    "22"
                    in str(client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", ""))
                    or "conditions"
                    in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
                    ).lower()
                    or "failed"
                    in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
                    ).lower()
                ),
                description="NRC 0x22 diagnostic error displayed cleanly",
            )
            ctrl.set_nrc_override(0x19, None)
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.dtc.clear_btn"}).get("enabled")
                ),
                description="DtcManagerDialog idle after NRC 0x22 error",
            )

            # Clear UDS DTCs.
            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            _wait_until(
                lambda: ctrl.get_stats()["dtcs"]["uds"] == [],
                description="UDS DTCs cleared on VirtualECU",
            )
            _wait_until(
                lambda: (
                    "cleared"
                    in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
                    ).lower()
                    and bool(
                        client.get_widget_info({"ui_id": "dialog.dtc.connection_btn"}).get(
                            "enabled"
                        )
                    )
                ),
                description="DtcManagerDialog clear worker finished and connection_btn enabled",
            )

            # Connection button opens modeless SettingsDialog -> Connection alongside DtcManager.
            client.click({"ui_id": "dialog.dtc.connection_btn"}, async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.settings", modal=False)
            client.dialog_action("reject", locator={"ui_id": "dialog.settings"})
            client.wait_for_dialog_closed(ui_id="dialog.settings")
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)


def test_ecu_tools_live_and_protocol_edge_cases(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    if studio_bin is not None:
        reason = "Direct EcuToolsDialog/protocol/Subaru16-bit probe requires source checkout"
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_nrc78(2, sid=0x22)
        ctrl.set_fault(fail_multi_pid=True)
        script = f"""
import json, os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from PySide6.QtWidgets import QApplication
from nulz.controller import DashboardController
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.subaru.plugin import SUBARU_DTC_DESCRIPTIONS, SubaruDiagnosticsProvider
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.uds import UdsProtocol
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.rom.checksum_subaru import SUBARU_16BIT_MAGIC, Subaru16BitChecksumProvider
from nulz.rom.romraider_xml import parse_romraider_xml
from nulz.transport.base import TransportConfig

app = QApplication.instance() or QApplication([])
ecu_addr = {ecu.address!r}
host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(Path({str(_ECU_PACK_DIR)!r}),),
    enabled_ids=("subaru", {_ECU_PACK_ID!r}),
)
can_prov = host.transports.get("e2e-virtual-can")
ctrl_obj = DashboardController(plugin_host=host)

# 1. Live OBD-II EcuToolsDialog + multi-PID single fallback.
with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr)) as obd_conn:
    obd = Obd2Protocol().create_session(obd_conn)
    obd.open()
    try:
        obd.select_parameters(["obd:rpm", "obd:ect", "obd:vss", "obd:vbat"])
        sample = obd.poll_once(timeout_s=2.0)
        obd_dlg = EcuToolsDialog(ctrl_obj, session=obd)
        obd_dlg.read_ecu_info()
        obd_vin = obd_dlg.vin_label.text()
        obd_cal = obd_dlg.cal_label.text()
        obd_dlg.close()
    finally:
        obd.close()

# 2. Live UDS EcuToolsDialog + NRC 0x78 transparency + Cancel vs Yes ECU Reset.
with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr)) as uds_conn:
    uds = UdsProtocol().create_session(uds_conn, tx_id=0x7E0, rx_id=0x7E8)
    uds.open()
    try:
        uds_dlg_cancel = EcuToolsDialog(ctrl_obj, session=uds, confirm_fn=lambda *_: False)
        uds_dlg_cancel.read_ecu_info()
        uds_vin = uds_dlg_cancel.vin_label.text()
        uds_cal = uds_dlg_cancel.cal_label.text()
        idx_hard = uds_dlg_cancel.reset_mode_combo.findData("hard")
        assert idx_hard >= 0
        uds_dlg_cancel.reset_mode_combo.setCurrentIndex(idx_hard)
        cancelled_ok = uds_dlg_cancel.execute_reset()
        uds_dlg_cancel.close()

        uds_dlg_yes = EcuToolsDialog(ctrl_obj, session=uds, confirm_fn=lambda *_: True)
        uds_dlg_yes.reset_mode_combo.setCurrentIndex(idx_hard)
        reset_ok = uds_dlg_yes.execute_reset()
        uds_dlg_yes.close()
    finally:
        uds.close()

# 3. DtcManagerDialog in listen-only mode disables active diagnostic buttons.
with can_prov.open(
    TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)
) as ro_conn:
    ro_obd = Obd2Protocol().create_session(ro_conn)
    ro_obd.open()
    try:
        ro_dlg = DtcManagerDialog(ctrl_obj, session=ro_obd)
        ro_states = {{
            "read": ro_dlg.read_btn.isEnabled(),
            "freeze": ro_dlg.freeze_btn.isEnabled(),
            "clear": ro_dlg.clear_btn.isEnabled(),
            "status": ro_dlg.status_label.text(),
        }}
        ro_dlg.close()
    finally:
        ro_obd.close()

# 3b. DtcManagerDialog scan-all mode (_ALL_TARGETS_SENTINEL) disables freeze & clear.
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.plugins.api import DiagnosticsExtensionProvider, DiagnosticsRegistry

class _TwoModuleDiagExt(DiagnosticsExtensionProvider):
    provider_id = "e2e.two_modules"
    display_name = "Two Modules"
    def diagnostic_targets(self):
        return (
            DiagnosticTargetSpec(
                target_id="e2e.ecm",
                name="ECM (UDS)",
                protocol_id="uds",
                transport_hint="can",
                protocol_options={{"tx_id": 0x7E0, "rx_id": 0x7E8}},
            ),
            DiagnosticTargetSpec(
                target_id="e2e.tcm",
                name="TCM (UDS)",
                protocol_id="uds",
                transport_hint="can",
                protocol_options={{"tx_id": 0x7E1, "rx_id": 0x7E9}},
            ),
        )

diag_reg = DiagnosticsRegistry()
diag_reg.register(_TwoModuleDiagExt())
scan_dlg = DtcManagerDialog(
    ctrl_obj,
    transport_registry=host.transports,
    protocol_registry=host.protocols,
    diagnostics_registry=diag_reg,
    default_transport_provider="e2e-virtual-can",
    default_interface="virtual-can",
    default_channel=ecu_addr,
)
idx_all = scan_dlg.session_combo.findData({_ALL_TARGETS_SENTINEL!r})
assert idx_all >= 0, "Expected _ALL_TARGETS_SENTINEL entry for 2 compatible modules"
scan_dlg.session_combo.setCurrentIndex(idx_all)
scan_states = {{
    "read": scan_dlg.read_btn.isEnabled(),
    "freeze": scan_dlg.freeze_btn.isEnabled(),
    "clear": scan_dlg.clear_btn.isEnabled(),
    "is_scan_all": scan_dlg.is_scan_all_selected(),
}}
scan_dlg.close()

# 4. Subaru 16-bit checksum verify/recalculate + DTC descriptions.
xml_text = (
    '<roms><rom><romid><xmlid>SUB16E2</xmlid><internalidaddress>0</internalidaddress>'
    '<internalidstring>SUB16</internalidstring><endian>big</endian><filesize>64</filesize>'
    '<checksummodule>subaru-16bit</checksummodule></romid>'
    '<checksum type="subaru-16bit" start="0x00" end="0x3F" sumloc="0x3E"/></rom></roms>'
)
defn = parse_romraider_xml(xml_text).roms[0]
prov16 = Subaru16BitChecksumProvider()
raw16 = bytearray(b"SUB16" + b"\\x01" * 59)
bad_valid = prov16.verify(bytes(raw16), defn).valid
fixed16 = prov16.recalculate(bytes(raw16), defn)
fixed_valid = prov16.verify(fixed16, defn).valid
word_sum = sum(int.from_bytes(fixed16[i : i + 2], "big") for i in range(0, 64, 2)) & 0xFFFF
descs = SubaruDiagnosticsProvider().dtc_descriptions()

print(json.dumps({{
    "obd_values": dict(sample.values),
    "obd_vin": obd_vin,
    "obd_cal": obd_cal,
    "uds_vin": uds_vin,
    "uds_cal": uds_cal,
    "cancelled_ok": cancelled_ok,
    "reset_ok": reset_ok,
    "ro_states": ro_states,
    "scan_states": scan_states,
    "sub16_bad_valid": bad_valid,
    "sub16_fixed_valid": fixed_valid,
    "sub16_magic_ok": word_sum == SUBARU_16BIT_MAGIC,
    "p0244": descs.get("P0244", ""),
    "p2004": descs.get("P2004", ""),
    "has_p0244": "P0244" in SUBARU_DTC_DESCRIPTIONS,
}}))
"""
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{studio_dir}{os.pathsep}{existing_pp}" if existing_pp else str(studio_dir)
        )
        proc = subprocess.run(
            [str(studio_python), "-c", script],
            cwd=str(studio_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        data = json.loads(proc.stdout.strip().splitlines()[-1])

        assert data["obd_vin"] == DEFAULT_VIN
        assert DEFAULT_CAL_ID in data["obd_cal"]
        assert "DEADBEEF" in data["obd_cal"].upper()
        assert data["uds_vin"] == DEFAULT_VIN
        assert DEFAULT_CAL_ID in data["uds_cal"]
        assert data["obd_values"].get("obd:rpm", 0) > 1000
        assert data["cancelled_ok"] is False
        assert data["reset_ok"] is True

        stats = ctrl.get_stats()["stats"]
        assert int(stats["nrc78_emitted"]) >= 2
        assert int(stats["ecu_resets"]) == 1

        ro = data["ro_states"]
        assert ro["read"] is False and ro["freeze"] is False and ro["clear"] is False
        assert "listen-only" in ro["status"].lower()

        sc = data["scan_states"]
        assert sc["is_scan_all"] is True
        assert sc["read"] is True and sc["freeze"] is False and sc["clear"] is True

        assert data["sub16_bad_valid"] is False
        assert data["sub16_fixed_valid"] is True
        assert data["sub16_magic_ok"] is True
        assert data["has_p0244"] is True
        assert "wastegate" in data["p0244"].lower() or "overboost" in data["p0244"].lower()
        assert "tgv" in data["p2004"].lower() or "runner" in data["p2004"].lower()


def test_live_disconnect_reconnect_recovery(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_dbc.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        _load_dbc_via_ui(session, dbc_path)
        client.click({"ui_id": "shell.btn.connect"})
        _wait_until(
            lambda: _is_close(_snapshot_values(mcp, [_DBC_RPM_KEY]).get(_DBC_RPM_KEY), 2400.0, 2.0),
            timeout=10.0,
            description="initial DBC RPM streaming",
        )

        # Drop all TCP data clients on VirtualECU -> source_state leaves 'connected'
        # and the live worker finishes exiting before reconnect.
        ctrl.drop_data_clients()
        _wait_until(
            lambda: (
                _parse_tool_payload(
                    mcp.call_tool("get_dashboard_state", {"section": "connection"})
                )["connection"].get("source_state")
                in {"error", "stopped"}
                and (st := client.get_state())["retiring_live_workers"] == 0
                and st["live_bus_active"] is False
            ),
            timeout=10.0,
            description=(
                "source_state transitions to error/stopped and live worker exits "
                "after drop_data_clients"
            ),
        )

        # Change telemetry and reconnect via shell.btn.connect.
        ctrl.set_telemetry(rpm=3600.0)
        client.click({"ui_id": "shell.btn.connect"})
        _wait_until(
            lambda: _is_close(_snapshot_values(mcp, [_DBC_RPM_KEY]).get(_DBC_RPM_KEY), 3600.0, 2.0),
            timeout=10.0,
            description="telemetry resumed streaming 3600 RPM after reconnect",
        )


def test_complex_dbc_extended_motorola_signed_mux_merge_binding_and_invalid_dbc(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    broken_dbc = tmp_path / "broken.dbc"
    complex_dbc = tmp_path / "complex.dbc"
    extra_dbc = tmp_path / "extra.dbc"

    broken_dbc.write_text(
        'VERSION ""\nBO_ 256 BadMsg: 8 ECU\n SG_ bad_sig : 0|0@1+ (1,0) [0|1] "" Vector__XXX\n',
        encoding="utf-8",
    )
    complex_dbc.write_text(_build_complex_dbc_text(), encoding="utf-8")
    extra_dbc.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            # Invalid DBC triggers warning QMessageBox safely without crashing.
            client.trigger_action(ui_id="menu.dbc.load_file", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=broken_dbc, accept=True)
            client.wait_for_modal(class_name="QMessageBox")
            assert any("failed to load dbc" in t.lower() for t in _modal_label_texts(client))
            client.dialog_action("accept")
            client.wait_for_no_modal()

            # Load complex DBC then merge extra DBC.
            _load_dbc_via_ui(session, complex_dbc)
            _load_dbc_via_ui(session, extra_dbc)

            channels = _parse_tool_payload(mcp.call_tool("list_channels", {"only_active": False}))[
                "channels"
            ]
            ch_keys = {str(c["key"]) for c in channels if isinstance(c, dict)}
            boost_key = "dbc:extsensormsg.boost_signed"
            branch_a_key = "dbc:extsensormsg.branch_a_val"
            branch_b_key = "dbc:extsensormsg.branch_b_val"
            assert {boost_key, branch_a_key, branch_b_key, _DBC_RPM_KEY} <= ch_keys

            # Bind dbc:extsensormsg.boost_signed to a workspace widget via channel MIME drop.
            before_ids = set(client.get_state()["widget_ids"])
            client.drag_drop_mime(
                {"ui_id": "workspace.canvas"},
                {"application/x-nulz-channel-key": boost_key, "text/plain": boost_key},
                action="copy",
            )
            after_state = client.wait_for_state(
                lambda s: len(s.get("widget_ids", ())) == len(before_ids) + 1,
                description="DBC channel dropped onto workspace canvas",
            )
            assert len(after_state["widget_ids"]) == len(before_ids) + 1

            client.click({"ui_id": "shell.btn.connect"})

            # Inject mux 0 frame (extended 29-bit ID 0x123, signed negative -25.5 kPa).
            frame_m0 = _encode_complex_ext_frame(-25.5, mux_id=0, branch_val=1234)
            _wait_until(
                lambda: (
                    ctrl.inject_frame(0x123, frame_m0, is_extended_id=True) is not None
                    and _is_close(
                        (
                            vals := _snapshot_values(mcp, [boost_key, branch_a_key, _DBC_RPM_KEY])
                        ).get(boost_key),
                        -25.5,
                        0.2,
                    )
                    and _is_close(vals.get(branch_a_key), 1234.0, 0.5)
                    and _is_close(vals.get(_DBC_RPM_KEY), 2400.0, 2.0)
                ),
                timeout=10.0,
                description="complex DBC mux 0 extended signed Motorola frame decoded",
            )

            # Inject mux 1 frame and confirm branch_b_val decodes.
            frame_m1 = _encode_complex_ext_frame(-12.0, mux_id=1, branch_val=5678)
            _wait_until(
                lambda: (
                    ctrl.inject_frame(0x123, frame_m1, is_extended_id=True) is not None
                    and _is_close(
                        (vals := _snapshot_values(mcp, [boost_key, branch_b_key])).get(boost_key),
                        -12.0,
                        0.2,
                    )
                    and _is_close(vals.get(branch_b_key), 5678.0, 0.5)
                ),
                timeout=10.0,
                description="complex DBC mux 1 frame decoded",
            )
        finally:
            _dismiss_active_modal_if_any(session)


def test_external_sensor_parser_edge_cases(
    studio_launcher: Callable[..., StudioSession],
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        client.click({"ui_id": "shell.btn.connect"})
        mcp = session.mcp_http()
        mcp.initialize()
        _wait_until(
            lambda: (
                _parse_tool_payload(
                    mcp.call_tool("get_dashboard_state", {"section": "connection"})
                )["connection"].get("source_state")
                == "connected"
            ),
            timeout=10.0,
            description="VirtualECU connected for external sensor edge cases",
        )

        # 1. udp_json flat JSON AND key=value (kv) format.
        udp = client.attach_external_sensor("udp_json", "127.0.0.1:0")
        udp_id = str(udp["sensor_id"])
        udp_port = int(udp["bound_port"])
        try:
            with UdpJsonSensorEmitter(
                "127.0.0.1",
                udp_port,
                {"flat_afr": 13.8},
                hz=20.0,
                payload_format="flat",
            ):
                _wait_until(
                    lambda: _is_close(
                        _snapshot_values(mcp, ["ext:flat_afr"]).get("ext:flat_afr"),
                        13.8,
                        0.05,
                    ),
                    timeout=10.0,
                    description="udp_json flat format decoded",
                )
            with UdpJsonSensorEmitter(
                "127.0.0.1",
                udp_port,
                {"kv_psi": 18.5, "kv_egt": 742.0},
                payload_format="kv",
                hz=20.0,
            ):
                _wait_until(
                    lambda: (
                        _is_close(
                            (vals := _snapshot_values(mcp, ["ext:kv_psi", "ext:kv_egt"])).get(
                                "ext:kv_psi"
                            ),
                            18.5,
                            0.1,
                        )
                        and _is_close(vals.get("ext:kv_egt"), 742.0, 0.5)
                    ),
                    timeout=10.0,
                    description="udp_json kv format decoded",
                )
        finally:
            client.detach_external_sensor(udp_id)

        # 2. aem_xseries_can: 11-bit standard vs 29-bit extended ID filtering.
        aem_std = client.attach_external_sensor(
            "aem_xseries_can",
            "0x181",
            options={"can_id": 0x181, "is_extended_id": False},
        )
        std_id = str(aem_std["sensor_id"])
        try:
            _cid, payload_std = encode_aem_xseries_can_frame(0.91, vbat_v=13.6)
            # Extended frame must be ignored by 11-bit parser.
            for _ in range(4):
                ctrl.inject_frame(0x181, payload_std, is_extended_id=True)
                time.sleep(0.05)
            assert _is_missing_or_nan(_snapshot_values(mcp, ["ext:wb_lambda"]).get("ext:wb_lambda"))
            _wait_until(
                lambda: (
                    ctrl.inject_frame(0x181, payload_std, is_extended_id=False) is not None
                    and _is_close(
                        _snapshot_values(mcp, ["ext:wb_lambda"]).get("ext:wb_lambda"),
                        0.91,
                        0.005,
                    )
                ),
                timeout=10.0,
                description="aem_xseries_can standard 11-bit frame decoded",
            )
        finally:
            client.detach_external_sensor(std_id)

        aem_ext = client.attach_external_sensor(
            "aem_xseries_can",
            "0x182",
            options={"can_id": 0x182, "is_extended_id": True},
        )
        ext_id = str(aem_ext["sensor_id"])
        try:
            _cid, payload_ext = encode_aem_xseries_can_frame(0.84, vbat_v=13.9)
            _wait_until(
                lambda: (
                    ctrl.inject_frame(0x182, payload_ext, is_extended_id=True) is not None
                    and _is_close(
                        _snapshot_values(mcp, ["ext:wb_lambda"]).get("ext:wb_lambda"),
                        0.84,
                        0.005,
                    )
                ),
                timeout=10.0,
                description="aem_xseries_can extended 29-bit frame decoded",
            )
        finally:
            client.detach_external_sensor(ext_id)

        # 3. POSIX PTY serial edge cases (NMEA bad checksum & lost fix, Innovate status, AEM range).
        if sys.platform == "win32":
            return
        if studio_bin is None:
            probe = subprocess.run(
                [str(studio_python), "-c", "import serial"],
                capture_output=True,
                check=False,
                timeout=10.0,
            )
            if probe.returncode != 0:
                return

        # NMEA GPS: valid -> corrupt XOR checksum ignored -> lost fix 'V' clears lat.
        good_rmc = encode_nmea_rmc(37.7749, -122.4194, 54.0, 90.0)
        bad_cs_rmc = encode_nmea_rmc(12.3456, -98.7654, 10.0, 0.0)[:-4] + b"00\r\n"
        lost_fix_rmc = encode_nmea_rmc(37.7749, -122.4194, 0.0, 0.0, active=False)
        nmea_stage = [good_rmc]
        with PtySerialEmitter(lambda: nmea_stage[0], hz=15.0) as emitter:
            nmea = client.attach_external_sensor("nmea_gps", emitter.slave_path, bitrate=9600)
            nmea_id = str(nmea["sensor_id"])
            try:
                _wait_until(
                    lambda: _is_close(
                        _snapshot_values(mcp, ["ext:gps_lat"]).get("ext:gps_lat"),
                        37.7749,
                        0.002,
                    ),
                    timeout=10.0,
                    description="valid NMEA RMC decoded",
                )
                nmea_stage[0] = bad_cs_rmc
                time.sleep(0.35)
                assert _is_close(
                    _snapshot_values(mcp, ["ext:gps_lat"]).get("ext:gps_lat"),
                    37.7749,
                    0.002,
                )
                nmea_stage[0] = lost_fix_rmc
                _wait_until(
                    lambda: _is_missing_or_nan(
                        _snapshot_values(mcp, ["ext:gps_lat"]).get("ext:gps_lat")
                    ),
                    timeout=10.0,
                    description="NMEA lost fix 'V' cleared gps_lat",
                )
            finally:
                client.detach_external_sensor(nmea_id)

        # Innovate MTS: status=0 -> valid, status=1 -> NaN.
        mts_stage = [encode_innovate_mts_packet(0.86, status=0, af_mult=14.7)]
        with PtySerialEmitter(lambda: mts_stage[0], hz=15.0) as emitter:
            mts = client.attach_external_sensor("innovate_mts", emitter.slave_path, bitrate=19200)
            mts_id = str(mts["sensor_id"])
            try:
                _wait_until(
                    lambda: _is_close(
                        _snapshot_values(mcp, ["ext:wb_lambda"]).get("ext:wb_lambda"),
                        0.86,
                        0.01,
                    ),
                    timeout=10.0,
                    description="Innovate MTS status=0 decoded",
                )
                mts_stage[0] = encode_innovate_mts_packet(0.86, status=1, af_mult=14.7)
                _wait_until(
                    lambda: (
                        _is_close(
                            (vals := _snapshot_values(mcp, ["ext:wb_status", "ext:wb_lambda"])).get(
                                "ext:wb_status"
                            ),
                            1.0,
                            0.1,
                        )
                        and _is_missing_or_nan(vals.get("ext:wb_lambda"))
                    ),
                    timeout=10.0,
                    description="Innovate MTS non-zero status sets lambda NaN",
                )
            finally:
                client.detach_external_sensor(mts_id)

        # AEM UEGO ASCII serial: valid 13.2 -> out-of-range 42.5 ignored.
        aem_stage = [encode_aem_uego_serial_line(13.2)]
        with PtySerialEmitter(lambda: aem_stage[0], hz=15.0) as emitter:
            aem_s = client.attach_external_sensor(
                "aem_uego_serial", emitter.slave_path, bitrate=9600
            )
            aem_s_id = str(aem_s["sensor_id"])
            try:
                _wait_until(
                    lambda: _is_close(
                        _snapshot_values(mcp, ["ext:wb_afr"]).get("ext:wb_afr"),
                        13.2,
                        0.05,
                    ),
                    timeout=10.0,
                    description="AEM UEGO serial valid AFR decoded",
                )
                aem_stage[0] = b"42.5\r\n"
                time.sleep(0.35)
                assert _is_close(
                    _snapshot_values(mcp, ["ext:wb_afr"]).get("ext:wb_afr"),
                    13.2,
                    0.05,
                )
            finally:
                client.detach_external_sensor(aem_s_id)
