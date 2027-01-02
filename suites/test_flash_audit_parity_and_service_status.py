"""E2E and offscreen Qt coverage for FlashDialog audit parity and ServiceFunctions status guard."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.bridge_client import BridgeError
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.rom_fixture import SYNTH_ROM_SIZE

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_FLASH_PROVIDER_ID = "e2e.uds_flash"
_SVC_ACTION_IDLE = "e2e.idle_rpm_trim"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"
_DBC_COOLANT_KEY = "dbc:telemetryframe.coolant_temp"


def _skip(reason: str) -> None:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_all_dialogs(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"Unexpected MCP error: {result!r}"
    text = str((result.get("content") or [{}])[0].get("text") or "{}")
    parsed = json.loads(text)
    assert isinstance(parsed, dict), parsed
    return parsed


def _run_offscreen_studio_probe(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    env_root: Path | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    env["QT_QPA_PLATFORM"] = "offscreen"
    if env_root is not None:
        home_dir = env_root / "home"
        for sub in ("home", "config", "cache", "data", "appdata", "localappdata"):
            (env_root / sub).mkdir(parents=True, exist_ok=True)
        env.update(
            {
                "HOME": str(home_dir),
                "USERPROFILE": str(home_dir),
                "XDG_CONFIG_HOME": str(env_root / "config"),
                "XDG_CACHE_HOME": str(env_root / "cache"),
                "XDG_DATA_HOME": str(env_root / "data"),
                "APPDATA": str(env_root / "appdata"),
                "LOCALAPPDATA": str(env_root / "localappdata"),
            }
        )
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    prefixes = [str(sdk_src)] if sdk_src.is_dir() else []
    prefixes.extend([str(studio_dir), str(REPO_ROOT)])
    env["PYTHONPATH"] = os.pathsep.join([*prefixes, *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python probe failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def _flash_dialog_label_texts(client: BridgeClient, modal_ui_id: str) -> list[str]:
    matches = client.query(
        {"class_name": "QLabel", "within": {"ui_id": modal_ui_id}, "visible_only": True}
    ).get("matches", [])
    return [str(m.get("text") or "") for m in matches if isinstance(m, dict)]


def _write_no_checksum_xml(dest: Path, rom_id: str) -> None:
    dest.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<roms><rom><romid>'
        f"<xmlid>{rom_id}</xmlid><internalidaddress>0</internalidaddress>"
        f"<internalidstring>{rom_id}</internalidstring><ecuid>{rom_id}</ecuid>"
        f"<make>E2E</make><model>AuditParity</model><filesize>{SYNTH_ROM_SIZE}</filesize>"
        f"<endian>big</endian></romid>"
        f'<table name="Rev Limit" category="Limits" type="1D" address="0x0200" '
        f'storagetype="uint16" endian="big">'
        f'<scaling units="RPM" expression="x" to_byte="x" format="0"/>'
        f"</table></rom></roms>\n",
        encoding="utf-8",
    )


def _build_rom_with_header(rom_id: str) -> bytes:
    buf = bytearray(SYNTH_ROM_SIZE)
    raw_id = rom_id.encode("ascii")
    buf[0 : len(raw_id)] = raw_id
    return bytes(buf)


def _assert_flash_confirm_blocked(
    client: BridgeClient,
    *,
    expected_checksum_label: str,
    expected_blocker_substring: str,
) -> None:
    for trigger_ui_id in ("dialog.flash.write_btn", "dialog.flash.recover_btn"):
        client.click({"ui_id": trigger_ui_id}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.flash_confirm")
        confirm_btn = client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"})
        assert confirm_btn.get("enabled") is False, confirm_btn
        recalc_btn = client.get_widget_info(
            {"ui_id": "dialog.flash_confirm.recalc_btn", "visible_only": False}
        )
        assert recalc_btn.get("visible") is False, recalc_btn
        labels = _flash_dialog_label_texts(client, "dialog.flash_confirm")
        assert any(txt.strip().lower() == expected_checksum_label.lower() for txt in labels), labels
        blocked = [txt for txt in labels if txt.startswith("Blocked:")]
        assert any(expected_blocker_substring.lower() in txt.lower() for txt in blocked), labels
        client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
        client.wait_for_modal(ui_id="dialog.flash")


def _count_service_audit(audit_path: Path, event_name: str, action_id: str) -> int:
    if not audit_path.is_file():
        return 0
    count = 0
    for raw_line in audit_path.read_text(encoding="utf-8").splitlines(keepends=True):
        if not raw_line.endswith("\n"):
            continue
        if line := raw_line.strip():
            rec = json.loads(line)
            if rec.get("event") == event_name and rec.get("action_id") == action_id:
                count += 1
    return count


def _read_service_values(client: BridgeClient) -> dict[str, str]:
    loc = {"ui_id": "dialog.service_functions.values"}
    for attempt in range(3):
        row_count = int(client.get_widget_info(loc).get("count") or 0)
        out: dict[str, str] = {}
        try:
            for row in range(row_count):
                key = str(
                    client.call(
                        "select_list_item",
                        {"locator": loc, "row": row, "column": 0, "click": False},
                    ).get("text", "")
                )
                val = str(
                    client.call(
                        "select_list_item",
                        {"locator": loc, "row": row, "column": 1, "click": False},
                    ).get("text", "")
                )
                if key:
                    out[key] = val
        except BridgeError:
            if attempt == 2:
                raise
            time.sleep(0.05)
        else:
            return out
    return {}


def _svc_status(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.service_functions.status"}).get("text", ""))


def _click_svc_btn_until(
    client: BridgeClient,
    suffix: str,
    predicate: Callable[[], bool],
    *,
    description: str,
    timeout: float = 10.0,
) -> None:
    btn_loc = {"ui_id": f"dialog.service_functions.{suffix}"}
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {description}")
        if not bool(client.get_widget_info(btn_loc).get("enabled")):
            time.sleep(0.05)
            continue
        client.click(btn_loc)
        step_end = min(deadline, time.monotonic() + 0.25)
        while time.monotonic() < step_end:
            if predicate():
                return
            time.sleep(0.05)


def test_flash_dialog_distinguishes_no_rom_definition_vs_unsupported_checksums_live(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify FlashDialog live UI separates 'no ROM definition' vs 'unsupported' checksums."""
    nocs_rom_id = "E2E_NOCS_209"
    nocs_xml_path = tmp_path / "nocs_209.xml"
    _write_no_checksum_xml(nocs_xml_path, nocs_rom_id)

    nocs_rom_path = tmp_path / "nocs_209.bin"
    nocs_rom_path.write_bytes(_build_rom_with_header(nocs_rom_id))

    unmatched_rom_path = tmp_path / "unmatched_209.bin"
    unmatched_rom_path.write_bytes(_build_rom_with_header("UNMATCHED_209"))

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        client = session.client
        try:
            client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.rom_defs")
            client.click({"ui_id": "dialog.rom_defs.add_file_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=nocs_xml_path, accept=True)
            client.wait_for_modal(ui_id="dialog.rom_defs")
            client.dialog_action("accept")
            client.wait_for_no_modal()

            client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=nocs_rom_path, accept=True)
            client.wait_for_no_modal()
            client.wait_for_state(
                lambda s: any(
                    f"Loaded ROM {nocs_rom_id}" in str(t.get("text", ""))
                    for t in s.get("toasts", ())
                ),
                timeout=12.0,
                description=f"Loaded ROM {nocs_rom_id} toast",
            )

            client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.select_combo({"ui_id": "dialog.flash.provider"}, data=_FLASH_PROVIDER_ID)

            # 1. Definition matched without checksum provider -> "Checksums: unsupported".
            _wait_until(
                lambda: (
                    "Checksums: unsupported" in _flash_dialog_label_texts(client, "dialog.flash")
                ),
                timeout=10.0,
                description="FlashDialog badge 'Checksums: unsupported'",
            )
            fix_loc = {"ui_id": "dialog.flash.fix_checksums_btn", "visible_only": False}
            assert client.get_widget_info(fix_loc).get("visible") is False
            _assert_flash_confirm_blocked(
                client,
                expected_checksum_label="unsupported",
                expected_blocker_substring="checksums unsupported",
            )

            # 2. Switch target to unrecognized ROM -> "Checksums: no ROM definition".
            client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=unmatched_rom_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: (
                    "Checksums: no ROM definition"
                    in _flash_dialog_label_texts(client, "dialog.flash")
                ),
                timeout=10.0,
                description="FlashDialog badge 'Checksums: no ROM definition'",
            )
            assert client.get_widget_info(fix_loc).get("visible") is False
            _assert_flash_confirm_blocked(
                client,
                expected_checksum_label="no ROM definition",
                expected_blocker_substring="no rom definition matched",
            )

            client.dialog_action("reject")
            client.wait_for_no_modal()
        finally:
            _dismiss_all_dialogs(session)


def test_flash_dialog_offline_audit_parity_and_protected_prefix_checksums_probe(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify FlashDialog offline ROM ID, size, and fallback checksum parity with preflight."""
    if studio_bin is not None:
        _skip("studio_python offscreen probe skipped when testing packaged --studio-bin")

    work_dir = tmp_path / "flash_parity_probe"
    work_dir.mkdir(parents=True, exist_ok=True)
    probe_script = textwrap.dedent(
        f"""\
        import hashlib, json
        from dataclasses import replace
        from pathlib import Path
        from unittest import mock

        from nulz_studio_sdk import RomImageResolution
        from PySide6.QtWidgets import QApplication, QMessageBox

        from nulz.flashing import SimulatedFlashProvider
        from nulz.plugins.api import FlashRegistry, FlashResult
        from nulz.qt_ui.dialogs._flash_dialog_builder import execute_confirmed_write
        from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
        from nulz.rom import (
            ChecksumLayoutDef, RomDefinition, RomIdDef,
            Runtime32DomainDef, StockPrefixDef, Sum16DomainDef, materialize_rom_overlay,
        )
        from nulz.rom.checksum_core import ChecksumError, recalculate_checksums
        from nulz.rom.checksums import ChecksumRegistry, verify_checksums

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            app = QApplication([])
        out_dir = Path({str(work_dir)!r})

        class _LayoutCsProvider:
            provider_id = "e2e-parity-layout-cs"
            display_name = "E2E Parity Layout Checksums"
            aliases = ("e2e-parity-layout-cs",)
            def can_handle(self, definition): return definition.checksum_layout is not None
            def verify(self, image, definition):
                return verify_checksums(image, definition.checksum_layout)
            def recalculate(self, image, definition):
                return recalculate_checksums(image, definition.checksum_layout)

        class _ParitySimProvider(SimulatedFlashProvider):
            def __init__(self, initial_rom, *, ecu_id, rom_id, expected_rom_sizes=None,
                         protected_prefix_bytes=0x1000, recalc_hook=False):
                super().__init__(
                    initial_rom, provider_id="sim.e2e.parity",
                    display_name="Simulated E2E Parity Flasher", ecu_id=ecu_id, rom_id=rom_id,
                    mcu="MCU-SIM", block_size=0x1000, chunk_size=0x1000,
                    battery_voltage=12.6, write_hardware_qualified=True,
                )
                self._expected_rom_sizes = expected_rom_sizes or (len(initial_rom),)
                self._protected_prefix_bytes = protected_prefix_bytes
                self._recalc_hook = recalc_hook
                self.recalc_hook_calls = 0

            def capabilities(self):
                return replace(
                    super().capabilities(), supports_block_write=True, supports_recovery=True,
                    expected_rom_sizes=self._expected_rom_sizes,
                    protected_prefix_bytes=self._protected_prefix_bytes,
                    cal_region_range=(self._protected_prefix_bytes, len(self._memory)),
                )

            def write_rom(self, connection, image, *, confirmed=False, on_progress=None):
                prot = min(self._protected_prefix_bytes, len(self._memory))
                saved = bytes(self._memory[:prot])
                res = super().write_rom(connection, image, confirmed=confirmed,
                                        on_progress=on_progress)
                self._memory[:prot] = saved
                return res

            def write_blocks(self, connection, image, blocks, *, confirmed=False,
                             on_progress=None):
                prot = min(self._protected_prefix_bytes, len(self._memory))
                saved = bytes(self._memory[:prot])
                eff = [b for b in blocks if (b + 1) * self.block_size > prot]
                res = super().write_blocks(connection, image, eff, confirmed=confirmed,
                                           on_progress=on_progress)
                self._memory[:prot] = saved
                return res

            def verify_rom(self, connection, image, *, on_progress=None):
                del connection, on_progress
                prot = min(self._protected_prefix_bytes, len(self._memory))
                ok = bytes(self._memory[prot:]) == bytes(image[prot:])
                return FlashResult(ok=ok, detail="verified" if ok else "mismatch")

            def recalculate_image_checksums(self, image):
                self.recalc_hook_calls += 1
                if not self._recalc_hook:
                    return bytes(image)
                buf = bytearray(image)
                buf[0x2400] ^= 0x0A
                return bytes(buf)

        def _make_rom(rom_id, *, prefix_fill, body_fill, size=0x4000, splice=0x1000,
                      writable_covers_prefix=False):
            id_off = 0x1100
            buf = bytearray(size)
            for idx in range(splice): buf[idx] = (prefix_fill + idx * 3) & 0xFF
            for idx in range(splice, size): buf[idx] = (body_fill + idx * 5) & 0xFF
            buf[id_off : id_off + len(rom_id)] = rom_id.encode("latin-1")
            main_start = 0x0000 if writable_covers_prefix else splice
            boot = Sum16DomainDef("sum16_boot", 0x0FFE, 0x0000, splice, frozenset({{0x0FFE}}))
            cal = Sum16DomainDef("sum16_cal", size - 0x10, main_start, size - 0x0E,
                                 frozenset({{size - 0x10}}))
            rt = Runtime32DomainDef("rt32", size - 0x04, size - 0x08, main_start, size,
                                    frozenset({{size - 0x08, size - 0x04}}))
            raw_layout = ChecksumLayoutDef(
                key=f"{{rom_id}}_cs", rom_size=size,
                recalculation_order=("sum16_boot", "sum16_cal", "rt32"),
                sum16_domains=(boot, cal), runtime32_domains=(rt,),
            )
            img = recalculate_checksums(bytes(buf), raw_layout)
            layout = replace(raw_layout, build_stock_prefix=StockPrefixDef(
                end=splice, sha256=hashlib.sha256(img[:splice]).hexdigest(),
                retained_sum16="sum16_boot",
            ))
            rom_def = RomDefinition(
                rom_id=RomIdDef(xmlid=rom_id, ecu_id=rom_id, internal_id_address=id_off,
                                internal_id_string=rom_id, file_size=size),
                checksum_layout=layout, code_layout_id=f"layout_{{rom_id.lower()}}",
                checksum_layout_id=f"cs_{{rom_id.lower()}}", tables=(),
            )
            return img, layout, rom_def

        def _pf_codes(outcome):
            pf = outcome.preflight
            return sorted(c.code for c in pf.blocking_failures) if pf is not None else []

        # 1. Distinguish "Checksums: no ROM definition" vs "Checksums: unsupported".
        base_img, base_layout, base_def = _make_rom("ECU_V2", prefix_fill=0x11, body_fill=0x22)
        sim_cs = _ParitySimProvider(base_img, ecu_id="ECU_V2", rom_id="ECU_V2")
        dlg_cs = FlashDialog(
            FlashRegistry((sim_cs,)), checksum_registry=ChecksumRegistry(()),
            connection_factory=lambda _p: object(), active_rom_bytes=base_img,
            active_rom_definition=None, active_rom_label="no_def.bin",
            get_dir=lambda _k: str(out_dir),
        )
        try:
            badge_no_def = dlg_cs.check_checksum_badge.text()
            dlg_cs.set_target_image(
                base_img, rom_definition=replace(base_def, checksum_layout=None,
                                                 format_id="nulz-json"), label="json_nocs.bin",
            )
            badge_json_unsup = dlg_cs.check_checksum_badge.text()
            dlg_cs.set_target_image(
                base_img, rom_definition=replace(base_def, checksum_layout=None,
                                                 format_id="romraider-xml"), label="xml_nocs.bin",
            )
            badge_xml_unsup = dlg_cs.check_checksum_badge.text()
        finally:
            dlg_cs.cleanup_signals(); dlg_cs.deleteLater()

        # 2. Unverified RomImageResolution / ROM ID mismatch and unreadable embedded ROM ID.
        var_buf = bytearray(base_img)
        var_buf[0x1100:0x1106] = b"ECU_VA"
        var_buf[0x2200] ^= 0x33
        variant_img = recalculate_checksums(bytes(var_buf), base_layout)
        ecu_var_buf = bytearray(variant_img); ecu_var_buf[0x2200] ^= 0x01
        ecu_var_img = recalculate_checksums(bytes(ecu_var_buf), base_layout)

        valid_res = RomImageResolution(
            match_kind="calibration_variant", code_layout_id=base_def.code_layout_id,
            checksum_layout_id=base_def.checksum_layout_id, base_definition=base_def,
            base_xmlid="ECU_V2",
        )
        var_def = materialize_rom_overlay(base_def, valid_res)
        sim_id = _ParitySimProvider(ecu_var_img, ecu_id="ECU_VA", rom_id="ECU_VA")
        dlg_id = FlashDialog(
            FlashRegistry((sim_id,)), checksum_registry=ChecksumRegistry((_LayoutCsProvider(),)),
            connection_factory=lambda _p: object(), active_rom_bytes=variant_img,
            active_rom_original_bytes=ecu_var_img, active_rom_definition=var_def,
            active_rom_resolution=None, active_rom_label="unverified.bin",
            get_dir=lambda _k: str(out_dir),
        )
        try:
            mismatch_badge = dlg_id.check_id_badge.text()
            mc = dlg_id.build_confirm_dialog("write")
            mismatch_write_enabled = mc.confirm_btn.isEnabled()
            mismatch_blockers = mc.blockers_label.text()
            with mock.patch.object(QMessageBox, "warning") as wm:
                execute_confirmed_write(dlg_id, mc)
            mismatch_exec_warns, mismatch_write_calls = wm.call_count, sim_id.write_calls
            mc.deleteLater()
            mr = dlg_id.build_confirm_dialog("recovery")
            mismatch_recovery_enabled = mr.confirm_btn.isEnabled()
            mr.deleteLater()
            mismatch_pf_codes = _pf_codes(dlg_id.run_write(mode="full", allow_rom_id_mismatch=True))

            dlg_id.set_target_image(
                variant_img, rom_definition=var_def, rom_resolution=valid_res,
                reference_image=ecu_var_img, label="verified.bin",
            )
            verified_badge_hidden = dlg_id.check_id_badge.isHidden()
            okc = dlg_id.build_confirm_dialog("write")
            verified_write_enabled = okc.confirm_btn.isEnabled()
            okc.deleteLater()
            verified_write_ok = dlg_id.run_write(mode="block", reference_image=ecu_var_img).ok
            writes_before_blank = sim_id.write_calls

            blank_buf = bytearray(variant_img); blank_buf[0x1100:0x1106] = b"\\x00" * 6
            blank_img = recalculate_checksums(bytes(blank_buf), base_layout)
            dlg_id.set_target_image(
                blank_img, rom_definition=var_def, rom_resolution=valid_res,
                reference_image=ecu_var_img, label="blank_id.bin",
            )
            unreadable_badge = dlg_id.check_id_badge.text()
            bc = dlg_id.build_confirm_dialog("write")
            unreadable_write_enabled = bc.confirm_btn.isEnabled()
            unreadable_blockers = bc.blockers_label.text()
            with mock.patch.object(QMessageBox, "warning") as wb:
                execute_confirmed_write(dlg_id, bc)
            unreadable_exec_warns = wb.call_count
            unreadable_extra_writes = sim_id.write_calls - writes_before_blank
            bc.deleteLater()
            br = dlg_id.build_confirm_dialog("recovery")
            unreadable_recovery_enabled = br.confirm_btn.isEnabled()
            br.deleteLater()
            unreadable_pf_codes = _pf_codes(
                dlg_id.run_write(mode="full", allow_rom_id_mismatch=True)
            )
        finally:
            dlg_id.cleanup_signals(); dlg_id.deleteLater()

        # 3. rom_id.file_size mismatch blocks BOTH write and recovery in parity with preflight.
        img_16k, _l16, def_16k = _make_rom("ECU_16K", prefix_fill=0x11, body_fill=0x22)
        wrong_sz = replace(def_16k, rom_id=replace(def_16k.rom_id, file_size=0x2000))
        wild_sz = replace(def_16k, rom_id=replace(def_16k.rom_id, file_size=0))
        sim_sz = _ParitySimProvider(
            img_16k, ecu_id="ECU_16K", rom_id="ECU_16K", expected_rom_sizes=(0x2000, 0x4000),
        )
        dlg_sz = FlashDialog(
            FlashRegistry((sim_sz,)), checksum_registry=ChecksumRegistry((_LayoutCsProvider(),)),
            connection_factory=lambda _p: object(), active_rom_bytes=img_16k,
            active_rom_definition=wrong_sz, active_rom_label="ECU_16K.bin",
            get_dir=lambda _k: str(out_dir),
        )
        try:
            size_mismatch_badge = dlg_sz.check_size_badge.text()
            swc = dlg_sz.build_confirm_dialog("write")
            size_write_enabled, size_write_blockers = (
                swc.confirm_btn.isEnabled(), swc.blockers_label.text()
            )
            swc.deleteLater()
            src = dlg_sz.build_confirm_dialog("recovery")
            size_recovery_enabled, size_recovery_blockers = (
                src.confirm_btn.isEnabled(), src.blockers_label.text()
            )
            src.deleteLater()
            size_pf_codes = _pf_codes(dlg_sz.run_write(mode="full"))
            dlg_sz.set_target_image(img_16k, rom_definition=wild_sz, label="ECU_16K_wild.bin")
            wildcard_size_badge = dlg_sz.check_size_badge.text()
        finally:
            dlg_sz.cleanup_signals(); dlg_sz.deleteLater()

        # 4. recalculate_checksums(protected_prefix_end=...) + FlashDialog fallback path.
        v9_img, v9_layout, v9_def = _make_rom(
            "ECU_V9", prefix_fill=0x77, body_fill=0x33, writable_covers_prefix=True
        )
        spliced = bytearray(base_img[:0x1000] + v9_img[0x1000:])
        spliced[0x0FFE] ^= 0xFF; spliced[0x2000] ^= 0x5A
        orig_prefix = bytes(spliced[:0x1000])
        recalced_core = recalculate_checksums(
            bytes(spliced), v9_layout, protected_prefix_end=0x1000
        )
        core_report = verify_checksums(recalced_core, v9_layout)
        zero_writable_err = ""
        try:
            recalculate_checksums(bytes(spliced), v9_layout, protected_prefix_end=len(spliced))
        except ChecksumError as exc:
            zero_writable_err = str(exc)

        sim_fb = _ParitySimProvider(
            base_img, ecu_id="ECU_V9", rom_id="ECU_V9",
            protected_prefix_bytes=0x1000, recalc_hook=True,
        )
        dlg_fb = FlashDialog(
            FlashRegistry((sim_fb,)), checksum_registry=ChecksumRegistry(()),
            connection_factory=lambda _p: object(), active_rom_bytes=bytes(spliced),
            active_rom_definition=v9_def, active_rom_label="ECU_V9_spliced.bin",
            get_dir=lambda _k: str(out_dir),
        )
        try:
            fb_before_valid = dlg_fb._last_checksum_valid
            fb_ok, _fb_txt, fb_sha8 = dlg_fb.recalculate_target_checksums()
            fb_prefix_preserved = dlg_fb._target_image[:0x1000] == orig_prefix
            fb_after_valid = dlg_fb._last_checksum_valid
            fb_write_ok = dlg_fb.run_write(mode="full").ok
            fb_hook_calls = sim_fb.recalc_hook_calls
        finally:
            dlg_fb.cleanup_signals(); dlg_fb.deleteLater()

        print(json.dumps({{
            "badge_no_def": badge_no_def, "badge_json_unsup": badge_json_unsup,
            "badge_xml_unsup": badge_xml_unsup, "mismatch_badge": mismatch_badge,
            "mismatch_write_enabled": mismatch_write_enabled,
            "mismatch_blockers": mismatch_blockers, "mismatch_exec_warns": mismatch_exec_warns,
            "mismatch_write_calls": mismatch_write_calls,
            "mismatch_recovery_enabled": mismatch_recovery_enabled,
            "mismatch_pf_codes": mismatch_pf_codes,
            "verified_badge_hidden": verified_badge_hidden,
            "verified_write_enabled": verified_write_enabled,
            "verified_write_ok": verified_write_ok, "unreadable_badge": unreadable_badge,
            "unreadable_write_enabled": unreadable_write_enabled,
            "unreadable_blockers": unreadable_blockers,
            "unreadable_exec_warns": unreadable_exec_warns,
            "unreadable_extra_writes": unreadable_extra_writes,
            "unreadable_recovery_enabled": unreadable_recovery_enabled,
            "unreadable_pf_codes": unreadable_pf_codes,
            "size_mismatch_badge": size_mismatch_badge, "size_write_enabled": size_write_enabled,
            "size_write_blockers": size_write_blockers,
            "size_recovery_enabled": size_recovery_enabled,
            "size_recovery_blockers": size_recovery_blockers, "size_pf_codes": size_pf_codes,
            "wildcard_size_badge": wildcard_size_badge,
            "core_prefix_preserved": recalced_core[:0x1000] == orig_prefix,
            "core_writable_bad": [d.key for d in core_report.mismatches if d.field >= 0x1000],
            "core_low_still_stale": any(d.field < 0x1000 for d in core_report.mismatches),
            "zero_writable_err": zero_writable_err, "fb_before_valid": fb_before_valid,
            "fb_ok": fb_ok, "fb_sha8_nonempty": bool(fb_sha8),
            "fb_prefix_preserved": fb_prefix_preserved, "fb_after_valid": fb_after_valid,
            "fb_write_ok": fb_write_ok, "fb_hook_calls": fb_hook_calls,
        }}))
        """
    )
    res = _run_offscreen_studio_probe(
        studio_dir, studio_python, probe_script, env_root=tmp_path / "flash_probe_env"
    )

    assert res["badge_no_def"] == "Checksums: no ROM definition", res
    assert res["badge_json_unsup"] == "Checksums: unsupported", res
    assert res["badge_xml_unsup"] == "Checksums: unsupported", res

    assert str(res["mismatch_badge"]).startswith("ROM ID: mismatch ("), res
    assert res["mismatch_write_enabled"] is False, res
    assert "Blocked:" in str(res["mismatch_blockers"]), res
    assert "RomImageResolution" in str(res["mismatch_blockers"]), res
    assert res["mismatch_exec_warns"] == 1 and res["mismatch_write_calls"] == 0, res
    assert res["mismatch_recovery_enabled"] is True, res
    assert "rom_id_match" in res["mismatch_pf_codes"], res

    assert res["verified_badge_hidden"] is True and res["verified_write_enabled"] is True, res
    assert res["verified_write_ok"] is True, res

    assert str(res["unreadable_badge"]).startswith("ROM ID: unreadable ("), res
    assert res["unreadable_write_enabled"] is False, res
    assert "Blocked:" in str(res["unreadable_blockers"]), res
    assert res["unreadable_exec_warns"] == 1 and res["unreadable_extra_writes"] == 0, res
    assert res["unreadable_recovery_enabled"] is True, res
    assert "rom_id_match" in res["unreadable_pf_codes"], res

    assert str(res["size_mismatch_badge"]).startswith("Size mismatch ("), res
    assert res["size_write_enabled"] is False and res["size_recovery_enabled"] is False, res
    for key in ("size_write_blockers", "size_recovery_blockers"):
        assert "Blocked:" in str(res[key]) and "ROM size mismatch" in str(res[key]), res
    assert "image_size_match" in res["size_pf_codes"], res
    assert res["wildcard_size_badge"] == "Size: 16 KB", res

    assert res["core_prefix_preserved"] is True and res["core_writable_bad"] == [], res
    assert res["core_low_still_stale"] is True, res
    assert "0 writable checksum domains" in str(res["zero_writable_err"]), res

    assert res["fb_before_valid"] is False and res["fb_ok"] is True, res
    assert res["fb_sha8_nonempty"] is True and res["fb_prefix_preserved"] is True, res
    assert res["fb_after_valid"] is True and res["fb_write_ok"] is True, res
    assert res["fb_hook_calls"] == 1, res


def test_service_status_controller_and_dialog_keepalive_guard_probe(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify ServiceStatusController, keepalive dedup, auto-poll values, and terminal events."""
    if studio_bin is not None:
        _skip("studio_python offscreen probe skipped when testing packaged --studio-bin")

    probe_script = textwrap.dedent(
        """\
        import json, time
        from nulz_studio_sdk import (
            DiagnosticsExtensionProvider, DiagnosticsRegistry, DiagnosticTargetSpec,
            ServiceActionEvent, ServiceActionPrecondition, ServiceActionProvider,
            ServiceActionRegistry, ServiceActionResult, ServiceActionSpec,
        )
        from PySide6.QtWidgets import QApplication, QLabel
        from nulz.controller import DashboardController
        from nulz.protocols.base import (
            ProtocolCapabilities, ProtocolProvider, ProtocolRegistry,
            ProtocolSample, ProtocolSession,
        )
        from nulz.qt_ui.dialogs._service_functions_ui import (
            ServiceStatusContext, ServiceStatusController, format_runner_event_status,
        )
        from nulz.qt_ui.dialogs.service_functions_dialog import ServiceFunctionsDialog
        from nulz.transport.base import TransportConfig, TransportConnection

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            app = QApplication([])

        def _pump_until(pred, *, timeout_s=6.0, desc=""):
            deadline = time.monotonic() + timeout_s
            while not pred() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            app.processEvents()
            assert pred(), f"Timed out after {timeout_s:.1f}s waiting for {desc or 'condition'}"

        # 1. format_runner_event_status deduplicates repeated "keepalive #N".
        dup_ev = ServiceActionEvent(
            action_id="acme.a", target_id="acme.ecm", status="running",
            message="keepalive #3", keepalive_count=3,
        )
        custom_ev = ServiceActionEvent(
            action_id="acme.a", target_id="acme.ecm", status="running",
            message="session 0x03", keepalive_count=4,
        )
        formatted_dup = format_runner_event_status(dup_ev)
        formatted_custom = format_runner_event_status(custom_ev)

        lbl = QLabel("Ready")
        sc = ServiceStatusController(lbl)
        sc.set_status("acme.a: running", keepalive_action_id="acme.a")
        ctx_a = ServiceStatusContext(selected_action_id="acme.a")
        ctx_b = ServiceStatusContext(selected_action_id="acme.b")
        sc_ka_owned = sc.apply_runner_event(dup_ev, ctx_a)
        sc_ka_other = sc.apply_runner_event(dup_ev, ctx_b)
        sc.set_status("Error occurred", tooltip="tech detail", keepalive_action_id=None)
        sc_ka_after_err = sc.apply_runner_event(dup_ev, ctx_a)
        sc_err_text, sc_err_tip = lbl.text(), lbl.toolTip()
        term_ev = ServiceActionEvent(
            action_id="acme.a", target_id="acme.ecm", status="failed",
            message="link dropped", keepalive_count=5,
        )
        sc_term_applied = sc.apply_runner_event(term_ev, ctx_b)
        sc_term_text, sc_term_tip = lbl.text(), lbl.toolTip()
        lbl.deleteLater()

        class _FakeConn(TransportConnection):
            def __init__(self):
                super().__init__(TransportConfig(
                    provider_id="mock", interface="virtual", channel="vcan0",
                    bitrate=500_000, listen_only=False,
                ))
                self._open = True
            def open(self): self._open = True
            def close(self): self._open = False
            def send_frame(self, can_id, data, *, is_extended_id=False,
                           is_remote_frame=False, timeout_s=0.1):
                del can_id, data, is_extended_id, is_remote_frame, timeout_s
            def recv_frame(self, timeout_s=0.05): del timeout_s

        class _FakeSession(ProtocolSession):
            protocol_id = "mock.diag"
            def __init__(self, conn): super().__init__(conn); self._open = True
            def open(self): self._open = True
            def close(self): self._open = False
            def available_parameters(self): return ()
            def poll_once(self, *, timeout_s=1.0):
                del timeout_s
                return ProtocolSample(timestamp=0.0, protocol_id=self.protocol_id, values={})

        class _FakeProtoProvider(ProtocolProvider):
            protocol_id = "mock.diag"
            display_name = "Mock Diag"
            capabilities = ProtocolCapabilities(read_dtc=True, active_tests=True, work_support=True)
            def create_session(self, connection, **options):
                del options
                return _FakeSession(connection)

        class _FakeDiagExt(DiagnosticsExtensionProvider):
            provider_id = "acme.diag"
            display_name = "Acme Diagnostics"
            def diagnostic_targets(self):
                return (DiagnosticTargetSpec(target_id="acme.ecm", name="Acme ECM",
                                             protocol_id="mock.diag"),)

        # 2. Dialog check: auto-poll + keepalive + rejection + active error + terminal fail.
        st = {"ka": 0, "poll": 0, "fail_poll": False, "fail_ka": False}

        class _PollKaProvider(ServiceActionProvider):
            provider_id = "acme.poll_ka"
            display_name = "Acme Poll Keepalive"
            def actions(self):
                return (
                    ServiceActionSpec(
                        action_id="acme.rt_a", name="Auto-Polled Action", category="routine",
                        target_id="acme.ecm", requires_confirmation=False,
                        requires_keepalive=True, keepalive_interval_s=0.04,
                        supports_poll=True, poll_interval_s=0.15,
                    ),
                    ServiceActionSpec(
                        action_id="acme.rt_b", name="Secondary Action", category="work_support",
                        target_id="acme.ecm", requires_confirmation=False,
                    ),
                )
            def start_action(self, session, action_id, params, *, confirmed=False, timeout_s=None):
                del session, params, confirmed, timeout_s
                return ServiceActionResult(action_id=action_id, status="running",
                                           message="started", values={"step": "0"}, completed=False)
            def poll_action(self, session, action_id, *, timeout_s=None):
                del session, timeout_s
                if st["fail_poll"]:
                    raise RuntimeError("active poll fault detail")
                st["poll"] += 1
                return ServiceActionResult(
                    action_id=action_id, status="running", message=f"polled #{st['poll']}",
                    values={"step": str(st["poll"])}, completed=False,
                )
            def keepalive(self, session, action_id, *, timeout_s=0.5):
                del session, action_id, timeout_s
                if st["fail_ka"]:
                    raise RuntimeError("ecu link disconnected")
                st["ka"] += 1
            def stop_action(self, session, action_id, *, timeout_s=None):
                del session, timeout_s
                return ServiceActionResult(action_id=action_id, status="stopped",
                                           message="stopped", completed=True)

        ctrl = DashboardController()
        proto_reg = ProtocolRegistry(); proto_reg.register(_FakeProtoProvider())
        diag_reg = DiagnosticsRegistry([_FakeDiagExt()])

        def _on_active(active):
            if active: ctrl.acquire_bus_exclusive("service_action")
            else: ctrl.release_bus_exclusive("service_action")

        dlg = ServiceFunctionsDialog(
            ctrl, service_action_registry=ServiceActionRegistry([_PollKaProvider()]),
            protocol_registry=proto_reg, diagnostics_registry=diag_reg,
            connection_factory=lambda _t: _FakeConn(), confirm_fn=lambda _t, _m: True,
            live_bus_conflict_provider=lambda: (
                "active service function" if ctrl.bus_exclusive_active else ""
            ),
            on_active_changed=_on_active,
        )
        try:
            row_a = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.rt_a")
            row_b = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.rt_b")
            dlg.action_list.setCurrentRow(row_a)
            dlg.on_start_action()
            _pump_until(
                lambda: not dlg._busy and st["poll"] >= 1,
                desc="initial auto-poll after start",
            )

            dlg.on_check_preconditions()
            expected_rej = dlg.status_label.text()
            polls_before, ka_before = st["poll"], st["ka"]
            _pump_until(
                lambda: (
                    not dlg._busy and st["poll"] >= polls_before + 2 and st["ka"] >= ka_before + 4
                ),
                desc="auto-poll (+2) and keepalives (+4) during rejection",
            )
            poll_delta_during_reject = st["poll"] - polls_before
            ka_delta_during_reject = st["ka"] - ka_before
            rej_after_autopoll = dlg.status_label.text()
            val_item = dlg.values_table.item(0, 1)
            step_after_autopoll = int(val_item.text()) if val_item is not None else -1

            st["fail_poll"] = True
            dlg.on_poll_action(from_timer=False)
            _pump_until(
                lambda: not dlg._busy and "active poll fault detail" in dlg.status_label.toolTip(),
                desc="active poll fault tooltip",
            )
            err_text_before, err_tip_before = dlg.status_label.text(), dlg.status_label.toolTip()
            ka_before_err = st["ka"]
            _pump_until(
                lambda: st["ka"] >= ka_before_err + 3,
                desc="keepalives (+3) during active poll error",
            )
            ka_delta_during_err = st["ka"] - ka_before_err
            err_text_after, err_tip_after = dlg.status_label.text(), dlg.status_label.toolTip()

            dlg.action_list.setCurrentRow(row_b)
            st["fail_ka"] = True
            _pump_until(
                lambda: not dlg.runner.has_active_actions(),
                desc="terminal keepalive failure stopping active action",
            )
            term_status_text = dlg.status_label.text()
            term_status_tip = dlg.status_label.toolTip()
            term_bus_exclusive = ctrl.bus_exclusive_active
        finally:
            if not dlg._closed:
                dlg.close()
                _pump_until(
                    lambda: dlg._closed or not dlg.runner.has_active_actions(),
                    desc="dlg closed",
                )
            dlg.deleteLater()

        # 3. Other-action conflict error (with tooltip) and precondition block survive keepalives.
        ck = {"n": 0}

        class _ConflictProvider(ServiceActionProvider):
            provider_id = "acme.conflict"
            display_name = "Acme Conflict"
            def actions(self):
                return (
                    ServiceActionSpec(
                        action_id="acme.excl_a", name="Exclusive Action", category="active_test",
                        target_id="acme.ecm", exclusive_target=True, requires_confirmation=False,
                        requires_keepalive=True, keepalive_interval_s=0.04,
                    ),
                    ServiceActionSpec(
                        action_id="acme.other_b", name="Conflicting Action",
                        category="work_support", target_id="acme.ecm",
                        preconditions=(ServiceActionPrecondition(
                            precondition_id="rpm_zero", label="Engine stopped",
                            channel_key="rpm", max_value=0.0, blocking=True,
                        ),),
                        requires_confirmation=False,
                    ),
                )
            def start_action(self, session, action_id, params, *, confirmed=False, timeout_s=None):
                del session, params, confirmed, timeout_s
                return ServiceActionResult(action_id=action_id, status="running",
                                           message="active", completed=False)
            def keepalive(self, session, action_id, *, timeout_s=0.5):
                del session, action_id, timeout_s
                ck["n"] += 1
            def stop_action(self, session, action_id, *, timeout_s=None):
                del session, timeout_s
                return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

        dlg2 = ServiceFunctionsDialog(
            DashboardController(),
            service_action_registry=ServiceActionRegistry([_ConflictProvider()]),
            protocol_registry=proto_reg, diagnostics_registry=diag_reg,
            connection_factory=lambda _t: _FakeConn(), confirm_fn=lambda _t, _m: True,
        )
        try:
            ra = next(i for i, s in enumerate(dlg2._visible_specs) if s.action_id == "acme.excl_a")
            rb = next(i for i, s in enumerate(dlg2._visible_specs) if s.action_id == "acme.other_b")
            dlg2.action_list.setCurrentRow(ra)
            dlg2.on_start_action()
            _pump_until(
                lambda: not dlg2._busy and "keepalive #" in dlg2.status_label.text(),
                desc="exclusive action initial keepalive status",
            )

            dlg2.action_list.setCurrentRow(rb)
            dlg2.on_start_action()
            _pump_until(
                lambda: not dlg2._busy
                and "conflicts with active exclusive action" in dlg2.status_label.toolTip(),
                desc="conflict error tooltip on exclusive target",
            )
            conflict_text_before = dlg2.status_label.text()
            conflict_tip_before = dlg2.status_label.toolTip()
            k0 = ck["n"]
            _pump_until(
                lambda: ck["n"] >= k0 + 4,
                desc="keepalives (+4) during conflict error",
            )
            ck_delta_during_conflict = ck["n"] - k0
            conflict_text_after = dlg2.status_label.text()
            conflict_tip_after = dlg2.status_label.toolTip()

            dlg2.on_check_preconditions()
            _pump_until(
                lambda: not dlg2._busy
                and dlg2.status_label.text() == "Preconditions blocked (1 failed)",
                desc="preconditions blocked status",
            )
            pre_tip = dlg2.status_label.toolTip()
            k1 = ck["n"]
            _pump_until(
                lambda: ck["n"] >= k1 + 4,
                desc="keepalives (+4) during preconditions block",
            )
            ck_delta_during_pre = ck["n"] - k1
            pre_text_after = dlg2.status_label.text()
        finally:
            if not dlg2._closed:
                dlg2.close()
                _pump_until(
                    lambda: dlg2._closed or not dlg2.runner.has_active_actions(),
                    desc="dlg2 closed",
                )
            dlg2.deleteLater()

        print(json.dumps({
            "formatted_dup": formatted_dup, "formatted_custom": formatted_custom,
            "sc_ka_owned": sc_ka_owned, "sc_ka_other": sc_ka_other,
            "sc_ka_after_err": sc_ka_after_err, "sc_err_text": sc_err_text,
            "sc_err_tip": sc_err_tip, "sc_term_applied": sc_term_applied,
            "sc_term_text": sc_term_text, "sc_term_tip": sc_term_tip,
            "expected_rej": expected_rej, "rej_after_autopoll": rej_after_autopoll,
            "polls_before": polls_before, "step_after_autopoll": step_after_autopoll,
            "poll_delta_during_reject": poll_delta_during_reject,
            "ka_delta_during_reject": ka_delta_during_reject,
            "ka_delta_during_err": ka_delta_during_err,
            "err_text_before": err_text_before, "err_text_after": err_text_after,
            "err_tip_before": err_tip_before, "err_tip_after": err_tip_after,
            "term_status_text": term_status_text, "term_status_tip": term_status_tip,
            "term_bus_exclusive": term_bus_exclusive,
            "ck_delta_during_conflict": ck_delta_during_conflict,
            "ck_delta_during_pre": ck_delta_during_pre,
            "conflict_text_before": conflict_text_before,
            "conflict_text_after": conflict_text_after,
            "conflict_tip_before": conflict_tip_before,
            "conflict_tip_after": conflict_tip_after,
            "pre_tip": pre_tip, "pre_text_after": pre_text_after,
        }))
        """
    )
    res = _run_offscreen_studio_probe(
        studio_dir, studio_python, probe_script, env_root=tmp_path / "svc_probe_env"
    )

    assert res["formatted_dup"] == "acme.a: running \u00b7 keepalive #3", res
    assert str(res["formatted_dup"]).count("keepalive #") == 1, res
    assert res["formatted_custom"] == "acme.a: running \u00b7 keepalive #4 session 0x03", res
    assert res["sc_ka_owned"] is True and res["sc_ka_other"] is False, res
    assert res["sc_ka_after_err"] is False, res
    assert res["sc_err_text"] == "Error occurred" and res["sc_err_tip"] == "tech detail", res
    assert res["sc_term_applied"] is True and "failed" in str(res["sc_term_text"]), res
    assert res["sc_term_tip"] == "", res

    assert "exclusive bus operation" in str(res["expected_rej"]).lower(), res
    assert res["rej_after_autopoll"] == res["expected_rej"], res
    assert int(res["poll_delta_during_reject"]) >= 2, res
    assert int(res["ka_delta_during_reject"]) >= 4, res
    assert int(res["step_after_autopoll"]) >= int(res["polls_before"]) + 2, res

    assert int(res["ka_delta_during_err"]) >= 3, res
    assert res["err_text_before"] != "" and res["err_text_after"] == res["err_text_before"], res
    assert "active poll fault detail" in str(res["err_tip_before"]), res
    assert res["err_tip_after"] == res["err_tip_before"], res

    assert "acme.rt_a:" in str(res["term_status_text"]), res
    assert res["term_status_tip"] == "" and res["term_bus_exclusive"] is False, res

    assert int(res["ck_delta_during_conflict"]) >= 4, res
    assert res["conflict_text_after"] == res["conflict_text_before"], res
    assert "conflicts with active exclusive action" in str(res["conflict_tip_before"]), res
    assert res["conflict_tip_after"] == res["conflict_tip_before"], res
    assert int(res["ck_delta_during_pre"]) >= 4, res
    assert res["pre_tip"] == "" and res["pre_text_after"] == "Preconditions blocked (1 failed)", res


def test_service_functions_live_keepalive_and_autopoll_guard(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify live ServiceFunctionsDialog keeps rejection across keepalives and auto-polls."""
    dbc_path = tmp_path / "service_guard.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    audit_path = tmp_path / "service_guard_audit.jsonl"

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(rpm=2200.0, coolant_c=85.0)
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_SERVICE_AUDIT_PATH": str(audit_path),
            },
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()
        try:
            client.trigger_action(ui_id="menu.dbc.load_file", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=dbc_path, accept=True)
            client.wait_for_no_modal()
            client.wait_for_state(
                lambda s: any(
                    f"Loaded DBC {dbc_path.name}" in str(t.get("text", ""))
                    for t in s.get("toasts", ())
                ),
                timeout=10.0,
                description="DBC loaded toast",
            )
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _parse_mcp_json(
                        mcp.call_tool(
                            "get_live_snapshot", {"channels": [_DBC_RPM_KEY, _DBC_COOLANT_KEY]}
                        )
                    )
                    .get("values", {})
                    .get(_DBC_RPM_KEY)
                    is not None
                ),
                timeout=10.0,
                description="DBC telemetry channels populated",
            )
            disc = _parse_mcp_json(
                mcp.call_tool("control_can_connection", {"action": "disconnect"})
            )
            assert disc.get("connected") is False

            client.trigger_action(ui_id="menu.tools.service_functions", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.service_functions", modal=False)
            client.select_list_item(
                {"ui_id": "dialog.service_functions.action_list"},
                text_contains="Idle RPM Trim Override",
                click=True,
            )
            client.click({"ui_id": "dialog.service_functions.start_btn"})
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.service_functions.stop_btn"}).get(
                        "enabled"
                    )
                ),
                timeout=10.0,
                description="Idle RPM Trim Override started",
            )
            _wait_until(
                lambda: (
                    int(_read_service_values(client).get("poll_count", "0")) >= 1
                    and _count_service_audit(audit_path, "keepalive", _SVC_ACTION_IDLE) >= 1
                ),
                timeout=10.0,
                description="initial auto-poll and keepalive observed",
            )
            assert _svc_status(client).count("keepalive #") <= 1

            # Trigger exclusive-bus rejection via Check Preconditions while action is active.
            _click_svc_btn_until(
                client,
                "check_btn",
                lambda: "exclusive bus operation" in _svc_status(client).lower(),
                description="exclusive-bus rejection shown on status_label",
            )
            rejection = _svc_status(client)

            poll_before = int(_read_service_values(client).get("poll_count", "0"))
            ka_before = _count_service_audit(audit_path, "keepalive", _SVC_ACTION_IDLE)
            _wait_until(
                lambda: (
                    int(_read_service_values(client).get("poll_count", "0")) >= poll_before + 1
                    and _count_service_audit(audit_path, "keepalive", _SVC_ACTION_IDLE)
                    >= ka_before + 3
                ),
                timeout=10.0,
                description="auto-poll values_table updated and >= 3 keepalives elapsed",
            )
            client.process_events(rounds=3)
            assert _svc_status(client) == rejection

            # Stopping action is a terminal lifecycle event and updates status_label cleanly.
            _click_svc_btn_until(
                client,
                "stop_btn",
                lambda: (
                    not bool(
                        client.get_widget_info({"ui_id": "dialog.service_functions.stop_btn"}).get(
                            "enabled"
                        )
                    )
                ),
                description="Idle RPM Trim Override stopped cleanly",
            )
            status_stopped = _svc_status(client)
            assert status_stopped != rejection and "stopped" in status_stopped.lower()
        finally:
            _dismiss_all_dialogs(session)
