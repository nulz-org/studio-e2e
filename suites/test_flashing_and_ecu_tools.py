"""Live out-of-process E2E tests for ECU Flasher (UDS) and ECU Tools workflows."""

from __future__ import annotations

import struct
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import (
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

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_FLASH_PROVIDER_ID = "e2e.uds_flash"


def _virtual_can_settings(addr: str, *, listen_only: bool) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.1,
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
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _build_modified_rom_image(*, rev_limit: int = 7200) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    packed_limit = struct.pack(">H", rev_limit)
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed_limit
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed_limit
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


def _flash_log_text(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))


def _wait_for_flash_idle(client: BridgeClient, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")),
        timeout=timeout,
        description="FlashDialog operation to finish (close button re-enabled)",
    )


def _wait_for_flash_log(
    client: BridgeClient,
    *substrings: str,
    start_offset: int = 0,
    case_sensitive: bool = True,
    timeout: float = 20.0,
) -> str:
    last_slice = ""

    def _matches() -> bool:
        nonlocal last_slice
        full = _flash_log_text(client)
        last_slice = full[start_offset:]
        haystack = last_slice if case_sensitive else last_slice.lower()
        needles = substrings if case_sensitive else tuple(s.lower() for s in substrings)
        return all(needle in haystack for needle in needles)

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


def _open_flash_dialog(session: StudioSession) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.flash")
    client.select_combo({"ui_id": "dialog.flash.provider"}, data=_FLASH_PROVIDER_ID)
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")),
        timeout=10.0,
        description="FlashDialog identify button enabled for E2E UDS flasher",
    )


def _select_target_image(client: BridgeClient, rom_path: Path) -> None:
    client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=rom_path, accept=True)
    client.wait_for_modal(ui_id="dialog.flash")
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.write_btn"}).get("enabled")),
        timeout=10.0,
        description="FlashDialog write button enabled after loading target image",
    )


def _confirm_flash_modal(client: BridgeClient) -> None:
    client.wait_for_modal(ui_id="dialog.flash_confirm")
    confirm_info = client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"})
    assert confirm_info.get("enabled") is True, (
        f"FlashConfirmDialog confirm button unexpectedly disabled: {confirm_info!r}"
    )
    client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
    client.wait_for_modal(ui_id="dialog.flash")


def _close_flash_dialog(client: BridgeClient) -> None:
    _wait_for_flash_idle(client)
    client.click({"ui_id": "dialog.flash.close_btn"})
    client.wait_for_no_modal()


def test_flash_dialog_identify_read_write_and_verify_against_virtual_ecu(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    stock_rom = build_synthetic_rom_image()
    mod_rom = _build_modified_rom_image(rev_limit=7200)
    assert mod_rom != stock_rom

    readback_path = tmp_path / "readback.bin"
    mod_rom_path = tmp_path / "synth_8k_mod.bin"
    mod_rom_path.write_bytes(mod_rom)

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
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
            _open_flash_dialog(session)

            # Identify ECU
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", SYNTH_ROM_ID, start_offset=offset)

            # Read ROM
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=readback_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "ROM read complete", start_offset=offset)
            assert readback_path.read_bytes() == stock_rom

            # Write modified valid ROM
            _select_target_image(client, mod_rom_path)
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            _confirm_flash_modal(client)
            _wait_for_flash_log(client, "ECU write complete", start_offset=offset)

            # Verify ECU flash against target image
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.verify_btn"})
            _wait_for_flash_log(
                client,
                "[complete]",
                "verified",
                start_offset=offset,
                case_sensitive=False,
            )

            snapshot = ctrl.get_stats()
            assert snapshot["stats"]["flash_writes_committed"] >= 1
            assert snapshot["ecu_corrupted"] is False

            _close_flash_dialog(client)
        finally:
            _dismiss_active_modal_if_any(session)


def test_flash_dialog_low_vbat_preflight_block_and_ponr_recovery(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    mod_rom_path = tmp_path / "synth_8k_mod.bin"
    mod_rom_path.write_bytes(_build_modified_rom_image(rev_limit=7200))

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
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
            _open_flash_dialog(session)
            _select_target_image(client, mod_rom_path)

            # Low VBAT preflight block (below UI hard floor 10.5 V)
            ctrl.set_vbat(10.2)
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            _confirm_flash_modal(client)
            _wait_for_flash_log(
                client,
                "battery_voltage",
                "WRITE failed",
                start_offset=offset,
            )
            assert ctrl.get_stats()["stats"]["flash_writes_committed"] == 0

            # PONR write failure marks ECU corrupted
            ctrl.set_vbat(13.6)
            ctrl.set_fault(fail_transfer_block=1)
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            _confirm_flash_modal(client)
            _wait_for_flash_log(
                client,
                "CRITICAL",
                "WRITE failed",
                start_offset=offset,
            )
            assert ctrl.get_stats()["ecu_corrupted"] is True

            # Recover ECU after clearing transfer fault
            ctrl.set_fault(fail_transfer_block=None)
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.recover_btn"}, async_dispatch=True)
            _confirm_flash_modal(client)
            _wait_for_flash_log(
                client,
                "ECU recovery complete",
                start_offset=offset,
            )

            snapshot = ctrl.get_stats()
            assert snapshot["ecu_corrupted"] is False
            assert snapshot["stats"]["flash_writes_committed"] >= 1

            _close_flash_dialog(client)
        finally:
            _dismiss_active_modal_if_any(session)


def test_ecu_tools_dialog_readonly_ltv_mode(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True, no_auto_connect=True)
    client = session.client

    try:
        client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.ecu_tools")

        client.select_combo(
            {"ui_id": "dialog.ecu_tools.session"},
            text="Live / Replay Telemetry Model (read-only LTV)",
        )
        session_combo = client.get_widget_info({"ui_id": "dialog.ecu_tools.session"})
        assert "read-only LTV" in str(session_combo.get("current_text", ""))

        assert (
            client.get_widget_info({"ui_id": "dialog.ecu_tools.info_btn"}).get("enabled") is False
        )
        client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Reset")
        assert (
            client.get_widget_info({"ui_id": "dialog.ecu_tools.reset_btn"}).get("enabled") is False
        )
        client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Learning Table Values")
        assert client.get_widget_info({"ui_id": "dialog.ecu_tools.ltv_btn"}).get("enabled") is True

        initial_status = str(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
        )
        assert "read-only LTV" in initial_status

        client.click({"ui_id": "dialog.ecu_tools.ltv_btn"})
        updated_status = ""

        def _status_updated() -> bool:
            nonlocal updated_status
            updated_status = str(
                client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
            )
            return updated_status != initial_status

        _wait_until(
            _status_updated,
            timeout=10.0,
            description="EcuToolsDialog status updated after Refresh LTV",
        )
        lowered = updated_status.lower()
        assert "failed" not in lowered
        assert (
            "read from active live/replay telemetry model" in lowered
            or "no learned trim values in telemetry" in lowered
        ), f"Unexpected LTV status text: {updated_status!r}"

        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)
