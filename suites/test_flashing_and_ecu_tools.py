"""Live out-of-process E2E tests for ECU Flasher (UDS) and ECU Tools workflows."""

from __future__ import annotations

import csv
import json
import struct
import textwrap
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
    SYNTH_ROM_ID_ADDR,
    SYNTH_ROM_SIZE,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites.test_coverage_gaps_deep import (
    _ANALYTICS_UNSET_ENV,
    _PostHogCaptureServer,
    _run_studio_python_json,
)
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_tool_payload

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
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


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
        client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)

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

        client.dialog_action("reject", locator={"ui_id": "dialog.ecu_tools"})
        client.wait_for_dialog_closed(ui_id="dialog.ecu_tools")
    finally:
        _dismiss_active_modal_if_any(session)


def _write_ltv_trim_replay_csv(dest: Path) -> Path:
    fields = (
        "time_s",
        "engine_rpm",
        "stft_pct",
        "ltft_pct",
        "stft_b1",
        "ltft_b1",
        "ignition_timing_deg",
        "coolant_temp_c",
        "intake_air_temp_c",
    )
    with dest.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(fields)
        for idx in range(25):
            writer.writerow(
                (
                    f"{idx * 0.1:.2f}",
                    f"{2200 + idx * 40:.1f}",
                    f"{1.5 + idx * 0.05:.2f}",
                    "-2.35",
                    "1.25",
                    "-1.80",
                    "16.5",
                    "89.0",
                    "32.5",
                )
            )
    return dest


def test_ltv_diagnostics_replay_gui_and_virtual_ecu_protocols(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Exercise LTV snapshot in live EcuToolsDialog + OBD-II/UDS/SSM2 protocols on VirtualECU."""
    replay_csv = _write_ltv_trim_replay_csv(tmp_path / "ltv_trims_replay.csv")
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    try:
        _parse_tool_payload(
            mcp.call_tool(
                "control_replay", {"action": "open", "path": str(replay_csv), "paused": True}
            )
        )
        _parse_tool_payload(mcp.call_tool("control_replay", {"action": "seek", "position_s": 1.0}))
        client.process_events(rounds=4)

        client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)
        client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Learning Table Values")
        client.click({"ui_id": "dialog.ecu_tools.ltv_btn"})
        _wait_until(
            lambda: (
                int(client.get_widget_info({"ui_id": "dialog.ecu_tools.trims_table"})["count"]) >= 5
            ),
            timeout=10.0,
            description="EcuToolsDialog trims_table populated with replay learned trims",
        )
        status_text = str(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
        )
        assert "read from active live/replay telemetry model" in status_text.lower()
        client.dialog_action("reject", locator={"ui_id": "dialog.ecu_tools"})
        client.wait_for_dialog_closed(ui_id="dialog.ecu_tools")
    finally:
        _dismiss_active_modal_if_any(session)
    session.stop(graceful=True, force=True)

    if studio_bin is not None:
        return

    logger_xml = tmp_path / "ssm_ltv_logger.xml"
    logger_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<logger><protocols><protocol id="SSM"><parameters>
  <parameter id="P3" name="A/F Correction #1" desc="Short term trim">
    <address length="1">0x000009</address>
    <conversions><conversion units="%" expr="(x-128)*100/128" format="0.00" /></conversions>
  </parameter>
  <parameter id="P10" name="Ignition Total Timing" desc="Timing">
    <address length="1">0x000011</address>
    <conversions><conversion units="deg" expr="(x-128)/2" format="0.0" /></conversions>
  </parameter>
</parameters></protocol></protocols></logger>
""",
        encoding="utf-8",
    )

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(rpm=2800.0, coolant_c=88.0, throttle_pct=42.0, vbat_v=13.8, vss_kmh=70.0)
        script = textwrap.dedent(
            f"""\
            import json, os
            from pathlib import Path
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from PySide6.QtWidgets import QApplication
            from nulz._diagnostics_ltv import ConfirmationRequiredError, EcuToolsProvider, SsmLtvProfile
            from nulz.controller import DashboardController
            from nulz.plugins.builtins import create_plugin_host
            from nulz.protocols.base import ProtocolError
            from nulz.protocols.obd2 import Obd2Protocol
            from nulz.protocols.ssm import SsmProtocol
            from nulz.protocols.uds import UdsDidSpec, UdsProtocol
            from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
            from nulz.transport.base import TransportConfig

            ecu_addr = {ecu.address!r}
            host = create_plugin_host(
                include_entry_points=False,
                plugin_dirs=(Path({str(_ECU_PACK_DIR)!r}),),
                enabled_ids=("subaru", {_ECU_PACK_ID!r}),
            )
            dash_ctrl = DashboardController(plugin_host=host)
            logger_def = dash_ctrl.load_logger_xml(Path({str(logger_xml)!r}), ecu_id="E2E5594E01")
            can_prov = host.transports.get("e2e-virtual-can")
            kline_prov = host.transports.get("e2e-virtual-kline")

            def _raises(exc_cls, fn):
                try:
                    fn()
                except exc_cls:
                    return True
                return False

            with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=False)) as can_conn:
                obd = Obd2Protocol().create_session(can_conn); obd.open()
                try:
                    op = EcuToolsProvider(obd)
                    obd_info = op.read_ecu_info(timeout_s=2.0)
                    obd_ltv = op.read_learning_table_values(timeout_s=2.0)
                    confirm_blocked = _raises(ConfirmationRequiredError, lambda: op.reset_ecu(mode="learned", confirmed=False))
                    hard_blocked = _raises(ProtocolError, lambda: op.reset_ecu(mode="hard", confirmed=True))
                    obd_reset_msg = op.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                finally:
                    obd.close()
                closed_blocked = _raises(ProtocolError, lambda: EcuToolsProvider(obd).read_learning_table_values())

                uds = UdsProtocol().create_session(can_conn, dids=[
                    UdsDidSpec(key="s", label="Active Trim Session", did=0xF186, length=1, logparam="P3"),
                    UdsDidSpec(key="k", label="Knock Trim Limit", ram_address=0x0260, length=2, scale=0.01),
                    UdsDidSpec(key="m", label="Unsupported Trim", did=0xEE99, length=1),
                ])
                uds.open()
                try:
                    up = EcuToolsProvider(uds)
                    uds_info, uds_ltv = up.read_ecu_info(timeout_s=2.0), up.read_learning_table_values(timeout_s=2.0)
                    uds_learned = up.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                    uds_hard = up.reset_ecu(mode="hard", confirmed=True, timeout_s=2.0)
                finally:
                    uds.close()

            with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)) as ro_conn:
                ro_obd = Obd2Protocol().create_session(ro_conn); ro_obd.open()
                try:
                    listen_only_blocked = _raises(ProtocolError, lambda: EcuToolsProvider(ro_obd).read_learning_table_values())
                finally:
                    ro_obd.close()

            with kline_prov.open(TransportConfig(interface="kline", channel=ecu_addr, listen_only=False)) as kl_conn:
                ssm = SsmProtocol().create_session(kl_conn, transport_mode="kline", logger_def=logger_def); ssm.open()
                try:
                    ssm.ecu_init(timeout_s=2.0)
                    ssm.write_address(0x000009, 132, timeout_s=2.0)
                    ssm.write_address(0x000011, 160, timeout_s=2.0)
                    for off, b in enumerate((128, 134, 122, 130)): ssm.write_address(0xFF1000 + off, b, timeout_s=2.0)
                    for off, b in enumerate((0xFC, 0x00, 0x02, 0xFA, 0xFE, 0x04)): ssm.write_address(0xFF1100 + off, b, timeout_s=2.0)
                    prof = SsmLtvProfile(
                        af_band_addresses=(
                            ("A/F Learning A", "0-5 g/s", 0xFF1000), ("A/F Learning B", "5-15 g/s", 0xFF1001),
                            ("A/F Learning C", "15-40 g/s", 0xFF1002), ("A/F Learning D", "40+ g/s", 0xFF1003),
                        ),
                        flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3,
                        flkc_x_breakpoints=(1.0, 1.5, 2.0), flkc_y_breakpoints=(2400.0, 4400.0),
                        flkc_scale=0.3515625, flkc_storage_type="int8",
                    )
                    sp = EcuToolsProvider(ssm)
                    ssm_ltv = sp.read_learning_table_values(ssm_profile=prof, timeout_s=2.0)
                    _app = QApplication.instance() or QApplication([])
                    dlg = EcuToolsDialog(dash_ctrl, session=ssm, ssm_profile=prof)
                    dlg_ok = dlg.refresh_ltv() is not None
                    trims_rows, grid_dims = dlg.trims_table.rowCount(), [dlg.grid_table.rowCount(), dlg.grid_table.columnCount()]
                    dlg.close()
                    bad_profs = (
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=1, flkc_cols=1, flkc_storage_type="bad"),
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3, flkc_x_breakpoints=(1.0,)),
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3, flkc_y_breakpoints=(2000.0,)),
                    )
                    bad_errs = sum(_raises(ValueError, lambda bp=bp: sp.read_learning_table_values(ssm_profile=bp, timeout_s=2.0)) for bp in bad_profs)
                    ssm_reset_msg = sp.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                finally:
                    ssm.close()

            print(json.dumps({{
                "obd_vin": obd_info.vin, "obd_ltv_fields": [f.label for f in obd_ltv.summary_fields],
                "confirm_blocked": confirm_blocked, "hard_blocked": hard_blocked,
                "closed_blocked": closed_blocked, "listen_only_blocked": listen_only_blocked,
                "obd_reset_msg": obd_reset_msg, "uds_vin": uds_info.vin,
                "uds_ltv_fields": {{f.label: f.value for f in uds_ltv.summary_fields}},
                "uds_learned": uds_learned, "uds_hard": uds_hard,
                "ssm_bands": [round(b.value, 2) for b in ssm_ltv.af_bands],
                "ssm_summary_count": len(ssm_ltv.summary_fields),
                "ssm_grid": [[round(v, 3) for v in r] for r in ssm_ltv.knock_grid.values],
                "dlg_ok": dlg_ok, "dlg_trims_rows": trims_rows, "dlg_grid_dims": grid_dims,
                "bad_errs": bad_errs, "ssm_reset_msg": ssm_reset_msg,
            }}))
            """  # noqa: E501
        )
        data = _run_studio_python_json(studio_dir, studio_python, script)
        stats = ctrl.get_stats()["stats"]

    assert data["obd_vin"] and len(data["obd_ltv_fields"]) >= 3
    assert data["confirm_blocked"] and data["hard_blocked"]
    assert data["closed_blocked"] and data["listen_only_blocked"]
    assert "Mode 04" in data["obd_reset_msg"]
    assert data["uds_vin"]
    assert data["uds_ltv_fields"]["Active Trim Session"] == pytest.approx(1.0, abs=0.01)
    assert data["uds_ltv_fields"]["Knock Trim Limit"] == pytest.approx(68.0, abs=0.1)
    assert "Unsupported Trim" not in data["uds_ltv_fields"]
    assert "0x14" in data["uds_learned"] and "0x11 0x01" in data["uds_hard"]
    assert stats["ecu_resets"] >= 1
    assert data["ssm_bands"] == [0.0, 4.69, -4.69, 1.56]
    assert data["ssm_summary_count"] >= 2
    assert data["ssm_grid"][0][0] == pytest.approx(-4 * 0.3515625, abs=1e-3)
    assert data["ssm_grid"][1][2] == pytest.approx(4 * 0.3515625, abs=1e-3)
    assert data["dlg_ok"] is True and data["dlg_trims_rows"] >= 6
    assert data["dlg_grid_dims"] == [2, 3] and data["bad_errs"] == 3
    assert "SSM2 ECU Reset" in data["ssm_reset_msg"]


def test_checksum_core_prefix_free_vector_retention_and_flash_audit_fallback(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    """Verify prefix-free checksum_core, low-ROM vector_sum16 retention, and flash fallbacks."""
    if studio_bin is not None:
        pytest.skip("checksum_core and _flash_dialog_audit contract probe requires studio_python")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    script = textwrap.dedent(
        r"""
        import hashlib
        import json
        import os
        import struct
        from types import SimpleNamespace

        os.environ["QT_QPA_PLATFORM"] = "offscreen"

        from PySide6.QtWidgets import QApplication
        from nulz.flashing.helpers import _verify_writable_image_checksums
        from nulz.qt_ui.dialogs._flash_dialog_audit import (
            recalculate_target_checksums,
            run_local_image_audit,
        )
        from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
        from nulz.rom.checksum_core import (
            DEFAULT_LOW_ROM_PROTECTED_END,
            _is_unrewritable_vector_sum16,
            recalculate_checksums,
            verify_checksums,
        )
        from nulz.rom.models import (
            ChecksumLayoutDef,
            RomDefinition,
            RomIdDef,
            StockPrefixDef,
            Sum16DomainDef,
        )
        from nulz_studio_sdk import (
            ChecksumError,
            ChecksumRegistry,
            FlashCapabilities,
            FlashRegistry,
        )

        rom_size = 0x10000
        prot_end = DEFAULT_LOW_ROM_PROTECTED_END  # 0x8200

        def _sum16(buf: bytearray, start: int, end: int, excl: frozenset[int]) -> int:
            total = 0
            for off in range(start, end, 2):
                if off in excl:
                    continue
                total = (total + struct.unpack_from(">H", buf, off)[0]) & 0xFFFF
            return total

        # Build a synthetic low-ROM image matching SH7059 layout geometry:
        # boot_sum16: [0x0000..0x6000) field 0x5FFE
        # vector_sum16: [0x6000..0x7800) field 0x6FFE (field < 0x7000, end > 0x7000)
        # cal_sum16: [0x8200..0x10000) field 0x8200
        base = bytearray((i * 29 + 7) & 0xFF for i in range(rom_size))
        struct.pack_into(">H", base, 0x5FFE, _sum16(base, 0x0000, 0x6000, frozenset({0x5FFE})))
        struct.pack_into(">H", base, 0x6FFE, _sum16(base, 0x6000, 0x7800, frozenset({0x6FFE})))
        struct.pack_into(">H", base, 0x8200, _sum16(base, 0x8200, rom_size, frozenset({0x8200})))
        stock_prefix_sha = hashlib.sha256(base[:prot_end]).hexdigest()

        boot_dom = Sum16DomainDef(
            key="boot_sum16", field=0x5FFE, start=0x0000, end=0x6000,
            exclusions=frozenset({0x5FFE}),
        )
        vec_dom = Sum16DomainDef(
            key="vector_sum16", field=0x6FFE, start=0x6000, end=0x7800,
            exclusions=frozenset({0x6FFE}),
        )
        cal_dom = Sum16DomainDef(
            key="cal_sum16", field=0x8200, start=0x8200, end=rom_size,
            exclusions=frozenset({0x8200}),
        )
        layout_pinned = ChecksumLayoutDef(
            key="e2e_low_rom_pinned",
            rom_size=rom_size,
            recalculation_order=("boot_sum16", "vector_sum16", "cal_sum16"),
            sum16_domains=(boot_dom, vec_dom, cal_dom),
            runtime32_domains=(),
            build_stock_prefix=StockPrefixDef(
                end=prot_end, sha256=stock_prefix_sha, retained_sum16="vector_sum16"
            ),
        )
        layout_no_prefix = ChecksumLayoutDef(
            key="e2e_low_rom_noprefix",
            rom_size=rom_size,
            recalculation_order=("boot_sum16", "vector_sum16", "cal_sum16"),
            sum16_domains=(boot_dom, vec_dom, cal_dom),
            runtime32_domains=(),
            build_stock_prefix=None,
        )

        # 1. _is_unrewritable_vector_sum16 classification across pinned & fallback layouts.
        vec_flags = {
            "vec_pinned": _is_unrewritable_vector_sum16(vec_dom, layout_pinned),
            "vec_noprefix": _is_unrewritable_vector_sum16(vec_dom, layout_no_prefix),
            "boot": _is_unrewritable_vector_sum16(boot_dom, layout_pinned),
            "cal": _is_unrewritable_vector_sum16(cal_dom, layout_pinned),
        }

        # 2. Mutate [0x7100] (inside prefix & vector_sum16, outside boot_sum16) + [0x9000] (cal).
        mut = bytearray(base)
        mut[0x7100] ^= 0x55
        mut[0x9000] ^= 0x33

        # Default recalc: prefix-free, preserves [:0x8200], retains vector_sum16, fixes cal_sum16.
        recalced = recalculate_checksums(bytes(mut), layout_pinned)
        rep_default = verify_checksums(recalced, layout_pinned)
        rep_default_by_key = {d.key: d for d in rep_default.domains}
        prefix_preserved = recalced[:prot_end] == bytes(mut[:prot_end])

        # Opt-in strict_stock_prefix=True rejects mismatched prefix on verify and recalculate.
        def _raises_cs(fn):
            try:
                fn()
            except ChecksumError as exc:
                return str(exc)
            return ""

        strict_verify_err = _raises_cs(
            lambda: verify_checksums(recalced, layout_pinned, strict_stock_prefix=True)
        )
        strict_recalc_err = _raises_cs(
            lambda: recalculate_checksums(bytes(mut), layout_pinned, strict_stock_prefix=True)
        )

        # Corrupt boot_sum16 is ALWAYS rejected even in prefix-free default mode.
        bad_boot = bytearray(recalced)
        bad_boot[0x1200] ^= 0xFF
        rep_bad_boot = verify_checksums(bytes(bad_boot), layout_pinned)
        bad_boot_mismatches = [d.key for d in rep_bad_boot.mismatches]

        # Opt-in retain_unrewritable_vector=False flags vector_sum16; rewrite_low_rom=True fixes it.
        rep_no_retain = verify_checksums(
            recalced, layout_pinned, retain_unrewritable_vector=False
        )
        no_retain_mismatches = [d.key for d in rep_no_retain.mismatches]
        full_recalced = recalculate_checksums(bytes(mut), layout_pinned, rewrite_low_rom=True)
        rep_full = verify_checksums(
            full_recalced, layout_pinned, retain_unrewritable_vector=False
        )
        full_rewrote_vec_field = full_recalced[0x6FFE:0x7000] != bytes(mut[0x6FFE:0x7000])

        # 3. Non-boot build_stock_prefix.retained_sum16 preservation + fallback wiring in
        #    flashing/helpers.py and _flash_dialog_audit.py vs external ChecksumProvider stripping.
        custom_dom = Sum16DomainDef(
            key="custom_prefix_sum16", field=0x6FFC, start=0x6000, end=0x7800,
            exclusions=frozenset({0x6FFC}),
        )
        nb_base = bytearray((i * 19 + 3) & 0xFF for i in range(rom_size))
        struct.pack_into(">H", nb_base, 0x6FFC, 0xDEAD)  # intentionally mismatched stock retained
        nb_cal_cs = _sum16(nb_base, 0x8200, rom_size, frozenset({0x8200}))
        struct.pack_into(">H", nb_base, 0x8200, nb_cal_cs)
        nb_prefix_sha = hashlib.sha256(nb_base[:prot_end]).hexdigest()
        nb_layout = ChecksumLayoutDef(
            key="e2e_nonboot_retained",
            rom_size=rom_size,
            recalculation_order=("custom_prefix_sum16", "cal_sum16"),
            sum16_domains=(custom_dom, cal_dom),
            runtime32_domains=(),
            build_stock_prefix=StockPrefixDef(
                end=prot_end, sha256=nb_prefix_sha, retained_sum16="custom_prefix_sum16"
            ),
        )
        nb_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="E2E_CS_PF",
                internal_id_address=0x8204,
                internal_id_string="E2E_CS_PF",
                file_size=rom_size,
            ),
            tables=(),
            checksum_layout=nb_layout,
        )
        nb_base[0x8204 : 0x8204 + 9] = b"E2E_CS_PF"
        nb_cal_cs2 = _sum16(nb_base, 0x8200, rom_size, frozenset({0x8200}))
        struct.pack_into(">H", nb_base, 0x8200, nb_cal_cs2)
        nb_img_valid = bytes(nb_base)
        nb_bad_cal = bytearray(nb_img_valid)
        nb_bad_cal[0x9100] ^= 0x77
        nb_img_bad_cal = bytes(nb_bad_cal)

        # 3A. flashing/helpers._verify_writable_image_checksums with empty registry (checksum_core
        #     fallback receives unstripped nb_def.checksum_layout -> custom_prefix_sum16 retained).
        empty_cs_reg = ChecksumRegistry()
        h_ok, h_rep, h_msg = _verify_writable_image_checksums(
            nb_img_valid,
            rom_definition=nb_def,
            checksum_registry=empty_cs_reg,
            checksum_verifier=None,
            provider=SimpleNamespace(),
            prot_end=prot_end,
        )
        h_retained = {d.key: d.retained for d in h_rep.domains} if h_rep is not None else {}

        # 3B. External ChecksumProvider still receives stripped build_stock_prefix=None.
        seen_prefix_calls: list[tuple[str, bool]] = []

        class _SpyChecksumProvider:
            provider_id = "e2e.spy.checksum"
            display_name = "Spy Checksum"
            priority = 100

            def can_handle(self, rom_def, /):
                return getattr(rom_def.rom_id, "xmlid", "") == "E2E_CS_PF"

            def verify(self, image, rom_def, /):
                seen_prefix_calls.append(
                    ("verify", rom_def.checksum_layout.build_stock_prefix is None)
                )
                return verify_checksums(image, nb_layout)

            def recalculate(self, image, rom_def, /):
                seen_prefix_calls.append(
                    ("recalculate", rom_def.checksum_layout.build_stock_prefix is None)
                )
                return recalculate_checksums(image, nb_layout)

        spy_cs_reg = ChecksumRegistry()
        spy_cs_reg.register(_SpyChecksumProvider())
        h_spy_ok, _, _ = _verify_writable_image_checksums(
            nb_img_valid,
            rom_definition=nb_def,
            checksum_registry=spy_cs_reg,
            checksum_verifier=None,
            provider=SimpleNamespace(),
            prot_end=prot_end,
        )

        # 3C. FlashDialog _flash_dialog_audit: run_local_image_audit + recalculate_target_checksums
        #     using checksum_core fallback (empty checksum_registry) and spy external provider.
        class _DummyFlashProvider:
            provider_id = "e2e.dummy.flash"
            display_name = "Dummy Protected Prefix Flasher"
            ecu_family = "Synthetic"
            supported_transports = ("virtual-can",)

            def __init__(self, protected_bytes: int) -> None:
                self._protected_bytes = protected_bytes

            def capabilities(self):
                return FlashCapabilities(
                    supports_read=True,
                    supports_write=True,
                    protected_prefix_bytes=self._protected_bytes,
                )

            def identify_ecu(self, conn):
                del conn
                raise NotImplementedError

            def read_rom(self, conn, *, on_progress=None, cancel_check=None):
                del conn, on_progress, cancel_check
                raise NotImplementedError

        _app = QApplication.instance() or QApplication([])
        flash_reg = FlashRegistry()
        flash_reg.register(_DummyFlashProvider(prot_end))

        dlg_fb = FlashDialog(
            flash_reg,
            checksum_registry=empty_cs_reg,
            active_rom_bytes=nb_img_bad_cal,
            active_rom_definition=nb_def,
            active_rom_label="nb_bad_cal.bin",
        )
        try:
            run_local_image_audit(dlg_fb)
            fb_valid_before = bool(dlg_fb._last_checksum_valid)
            recalc_ok, recalc_msg, _ = recalculate_target_checksums(dlg_fb)
            run_local_image_audit(dlg_fb)
            fb_valid_after = bool(dlg_fb._last_checksum_valid)
            fb_badge_tooltip = str(dlg_fb.check_checksum_badge.toolTip())
            fb_prefix_untouched = (
                dlg_fb._target_image is not None
                and bytes(dlg_fb._target_image[:prot_end]) == nb_img_bad_cal[:prot_end]
            )
            fb_custom_field_kept = (
                dlg_fb._target_image is not None
                and bytes(dlg_fb._target_image[0x6FFC:0x6FFE]) == b"\xde\xad"
            )
        finally:
            dlg_fb.close()

        dlg_spy = FlashDialog(
            flash_reg,
            checksum_registry=spy_cs_reg,
            active_rom_bytes=nb_img_bad_cal,
            active_rom_definition=nb_def,
            active_rom_label="nb_bad_cal.bin",
        )
        try:
            run_local_image_audit(dlg_spy)
            spy_recalc_ok, _, _ = recalculate_target_checksums(dlg_spy)
        finally:
            dlg_spy.close()

        # 3D. Fail-open guard: build_stock_prefix.end=0x1000 (< 0x8200) with boot_sum16 @ 0x0FFE
        #     and broken writable vector_sum16 @ 0x2000. Preserving unstripped build_stock_prefix
        #     in fallback audit/recalc ensures vector_sum16 is NOT falsely retained as < 0x8200.
        small_prot_end = 0x1000
        sm_boot_dom = Sum16DomainDef(
            key="boot_sum16", field=0x0FFE, start=0x0000, end=small_prot_end,
            exclusions=frozenset({0x0FFE}),
        )
        sm_vec_dom = Sum16DomainDef(
            key="vector_sum16", field=0x2000, start=0x1000, end=0x4000,
            exclusions=frozenset({0x2000}),
        )
        sm_base = bytearray((i * 23 + 11) & 0xFF for i in range(rom_size))
        sm_base[0x8204 : 0x8204 + 9] = b"E2E_CS_SM"
        sm_boot_cs = _sum16(sm_base, 0x0000, small_prot_end, frozenset({0x0FFE}))
        struct.pack_into(">H", sm_base, 0x0FFE, sm_boot_cs)
        sm_expected_vec_cs = _sum16(sm_base, 0x1000, 0x4000, frozenset({0x2000}))
        struct.pack_into(">H", sm_base, 0x2000, sm_expected_vec_cs ^ 0xFFFF)
        sm_cal_cs = _sum16(sm_base, 0x8200, rom_size, frozenset({0x8200}))
        struct.pack_into(">H", sm_base, 0x8200, sm_cal_cs)
        sm_prefix_sha = hashlib.sha256(sm_base[:small_prot_end]).hexdigest()
        sm_layout = ChecksumLayoutDef(
            key="e2e_small_prefix_writable_vec",
            rom_size=rom_size,
            recalculation_order=("boot_sum16", "vector_sum16", "cal_sum16"),
            sum16_domains=(sm_boot_dom, sm_vec_dom, cal_dom),
            runtime32_domains=(),
            build_stock_prefix=StockPrefixDef(
                end=small_prot_end, sha256=sm_prefix_sha, retained_sum16=""
            ),
        )
        sm_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="E2E_CS_SM",
                internal_id_address=0x8204,
                internal_id_string="E2E_CS_SM",
                file_size=rom_size,
            ),
            tables=(),
            checksum_layout=sm_layout,
        )
        sm_img = bytes(sm_base)
        sm_h_ok, sm_h_rep, _ = _verify_writable_image_checksums(
            sm_img,
            rom_definition=sm_def,
            checksum_registry=empty_cs_reg,
            checksum_verifier=None,
            provider=SimpleNamespace(),
            prot_end=small_prot_end,
        )
        sm_h_mismatches = [d.key for d in sm_h_rep.mismatches] if sm_h_rep is not None else []

        flash_reg_sm = FlashRegistry()
        flash_reg_sm.register(_DummyFlashProvider(small_prot_end))
        dlg_sm = FlashDialog(
            flash_reg_sm,
            checksum_registry=empty_cs_reg,
            active_rom_bytes=sm_img,
            active_rom_definition=sm_def,
            active_rom_label="sm_bad_vec.bin",
        )
        try:
            run_local_image_audit(dlg_sm)
            sm_audit_before = bool(dlg_sm._last_checksum_valid)
            sm_text_before = str(dlg_sm._last_checksum_text)
            sm_recalc_ok, sm_recalc_msg, _ = recalculate_target_checksums(dlg_sm)
            sm_audit_after = bool(dlg_sm._last_checksum_valid)
            sm_vec_recalced = (
                dlg_sm._target_image is not None
                and struct.unpack_from(">H", dlg_sm._target_image, 0x2000)[0] == sm_expected_vec_cs
            )
            sm_prefix_untouched = (
                dlg_sm._target_image is not None
                and bytes(dlg_sm._target_image[:small_prot_end]) == sm_img[:small_prot_end]
            )
        finally:
            dlg_sm.close()

        print(json.dumps({
            "default_prot_end": prot_end,
            "vec_flags": vec_flags,
            "rep_default_valid": bool(rep_default.valid),
            "rep_default_vec_retained": bool(rep_default_by_key["vector_sum16"].retained),
            "rep_default_boot_retained": bool(rep_default_by_key["boot_sum16"].retained),
            "prefix_preserved": prefix_preserved,
            "strict_verify_err": strict_verify_err,
            "strict_recalc_err": strict_recalc_err,
            "bad_boot_valid": bool(rep_bad_boot.valid),
            "bad_boot_mismatches": bad_boot_mismatches,
            "no_retain_valid": bool(rep_no_retain.valid),
            "no_retain_mismatches": no_retain_mismatches,
            "rep_full_valid": bool(rep_full.valid),
            "full_rewrote_vec_field": full_rewrote_vec_field,
            "h_ok": h_ok,
            "h_msg": h_msg,
            "h_retained": h_retained,
            "h_spy_ok": h_spy_ok,
            "seen_prefix_calls": [list(c) for c in seen_prefix_calls],
            "fb_valid_before": fb_valid_before,
            "recalc_ok": recalc_ok,
            "recalc_msg": recalc_msg,
            "fb_valid_after": fb_valid_after,
            "fb_badge_tooltip": fb_badge_tooltip,
            "fb_prefix_untouched": fb_prefix_untouched,
            "fb_custom_field_kept": fb_custom_field_kept,
            "spy_recalc_ok": spy_recalc_ok,
            "sm_h_ok": sm_h_ok,
            "sm_h_mismatches": sm_h_mismatches,
            "sm_audit_before": sm_audit_before,
            "sm_text_before": sm_text_before,
            "sm_recalc_ok": sm_recalc_ok,
            "sm_recalc_msg": sm_recalc_msg,
            "sm_audit_after": sm_audit_after,
            "sm_vec_recalced": sm_vec_recalced,
            "sm_prefix_untouched": sm_prefix_untouched,
        }))
        """
    )
    data = _run_studio_python_json(studio_dir, studio_python, script)

    assert data["default_prot_end"] == 0x8200
    assert data["vec_flags"] == {
        "vec_pinned": True,
        "vec_noprefix": True,
        "boot": False,
        "cal": False,
    }
    assert data["rep_default_valid"] is True
    assert data["rep_default_vec_retained"] is True
    assert data["rep_default_boot_retained"] is False
    assert data["prefix_preserved"] is True
    assert data["strict_verify_err"]
    assert data["strict_recalc_err"]
    assert data["bad_boot_valid"] is False
    assert data["bad_boot_mismatches"] == ["boot_sum16"]
    assert data["no_retain_valid"] is False
    assert data["no_retain_mismatches"] == ["vector_sum16"]
    assert data["rep_full_valid"] is True
    assert data["full_rewrote_vec_field"] is True

    assert data["h_ok"] is True, data["h_msg"]
    assert data["h_retained"].get("custom_prefix_sum16") is True
    assert data["h_spy_ok"] is True
    seen_calls = [tuple(c) for c in data["seen_prefix_calls"]]
    assert ("verify", True) in seen_calls, seen_calls
    assert ("recalculate", True) in seen_calls, seen_calls
    assert all(stripped for _, stripped in seen_calls), seen_calls
    assert data["fb_valid_before"] is False
    assert data["recalc_ok"] is True, data["recalc_msg"]
    assert data["fb_valid_after"] is True
    assert "ignored immutable low-ROM" not in str(data["fb_badge_tooltip"])
    assert data["fb_prefix_untouched"] is True
    assert data["fb_custom_field_kept"] is True
    assert data["spy_recalc_ok"] is True

    assert data["sm_h_ok"] is False
    assert data["sm_h_mismatches"] == ["vector_sum16"]
    assert data["sm_audit_before"] is False
    assert "vector_sum16" in str(data["sm_text_before"])
    assert data["sm_recalc_ok"] is True, data["sm_recalc_msg"]
    assert data["sm_audit_after"] is True
    assert data["sm_vec_recalced"] is True
    assert data["sm_prefix_untouched"] is True


def _build_rom_with_custom_id_no_checksum(rom_id: str) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    id_bytes = rom_id.encode("ascii")
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + 16] = b"\xff" * 16
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(id_bytes)] = id_bytes
    return bytes(buf)


def _write_no_checksum_romraider_xml(xml_path: Path, rom_id: str) -> None:
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>{rom_id}</xmlid>
      <internalidaddress>0x{SYNTH_ROM_ID_ADDR:04X}</internalidaddress>
      <internalidstring>{rom_id}</internalidstring>
      <ecuid>{rom_id}</ecuid>
      <make>Nulz</make>
      <model>VirtualECU</model>
      <endian>big</endian>
      <filesize>{SYNTH_ROM_SIZE}</filesize>
    </romid>
    <table name="Rev Limit" category="Limiters" type="1D" storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" endian="big" sizex="1" sizey="1">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )


def _create_fallback_checksum_flasher_plugin(
    plugins_root: Path,
    *,
    call_log_path: Path,
    rom_id: str,
) -> tuple[str, str]:
    """Create an SDK-only external flasher plugin implementing fallback checksum hooks."""
    plugin_id = "e2e.fallback_cs_flasher"
    provider_id = "e2e.fallback_cs_flash"
    pkg_name = "e2e_fallback_cs_flasher"
    plugin_dir = plugins_root / pkg_name
    pkg_dir = plugin_dir / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)

    (plugin_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f"id = {json.dumps(plugin_id)}\n"
        'name = "E2E Fallback Checksum Flasher"\n'
        'version = "0.1.0"\n'
        'api_version = "1.1"\n'
        f'entrypoint = "{pkg_name}:FallbackChecksumFlasherPlugin"\n'
        "default_enabled = false\n"
        'capabilities = ["flash"]\n'
        'description = "SDK-only flasher plugin verifying fail-closed checksum audit parity."\n',
        encoding="utf-8",
    )

    plugin_source = textwrap.dedent(
        f"""\
        from __future__ import annotations

        from pathlib import Path
        from typing import Any

        from nulz_studio_sdk import (
            ChecksumDomainStatus, ChecksumReport, FlashCapabilities,
            FlashEcuIdentity, FlashResult, PluginManifest,
        )

        _CALL_LOG = Path({str(call_log_path)!r})


        class FallbackChecksumFlashProvider:
            provider_id = {provider_id!r}
            display_name = "E2E Fallback Checksum Flasher"
            ecu_family = "Synthetic"
            supported_ecus = ({rom_id!r},)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True, supports_write=True, supports_recovery=True,
                    supports_verify=False, write_hardware_qualified=True,
                    read_only_default=True, supported_transports=("simulated",),
                    expected_rom_sizes=({SYNTH_ROM_SIZE},), block_size=0x1000,
                    protected_prefix_bytes=0,
                )

            def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
                del connection
                return FlashEcuIdentity(
                    ecu_id={rom_id!r}, rom_id={rom_id!r}, mcu="SIM", rom_size={SYNTH_ROM_SIZE},
                )

            def read_rom(self, connection: Any, *, on_progress: Any = None) -> bytes:
                del connection, on_progress
                return b"\\x11" * {SYNTH_ROM_SIZE}

            def write_rom(self, connection: Any, image: bytes, *, confirmed: bool = False, on_progress: Any = None) -> FlashResult:
                del connection, image, confirmed, on_progress
                return FlashResult(ok=True, detail="wrote")

            def recover_ecu(self, connection: Any, image: bytes, *, confirmed: bool = False, on_progress: Any = None) -> FlashResult:
                del connection, image, confirmed, on_progress
                return FlashResult(ok=True, detail="recovered")

            def verify_image_checksums(self, image: bytes) -> ChecksumReport:
                del image
                with _CALL_LOG.open("a", encoding="utf-8") as fh:
                    fh.write("verify\\n")
                return ChecksumReport(
                    layout_key="e2e_fallback_sum16",
                    domains=(ChecksumDomainStatus(
                        key="boot_sum16", kind="sum16", field=0x0800,
                        stored=0x1234, calculated=0x1234,
                    ),),
                )

            def recalculate_image_checksums(self, image: bytes) -> bytes:
                with _CALL_LOG.open("a", encoding="utf-8") as fh:
                    fh.write("recalc\\n")
                return bytes(image)


        class FallbackChecksumFlasherPlugin:
            manifest = PluginManifest(
                plugin_id={plugin_id!r}, name="E2E Fallback Checksum Flasher",
                version="0.1.0", api_version="1.1",
                description="SDK-only flasher plugin verifying fail-closed checksum parity.",
                capabilities=("flash",), default_enabled=False,
            )

            def register_core(self, ctx: Any) -> None:
                ctx.register_flash(FallbackChecksumFlashProvider())
        """  # noqa: E501
    )
    (pkg_dir / "__init__.py").write_text(plugin_source, encoding="utf-8")
    return plugin_id, provider_id


def _flash_dialog_label_texts(client: BridgeClient, modal_ui_id: str) -> list[str]:
    matches = client.query(
        {"class_name": "QLabel", "within": {"ui_id": modal_ui_id}, "visible_only": True}
    ).get("matches", [])
    return [str(m.get("text") or "") for m in matches if isinstance(m, dict)]


def _assert_flash_dialog_fail_closed_no_checksum_def(
    client: BridgeClient,
    provider_id: str,
) -> None:
    client.select_combo({"ui_id": "dialog.flash.provider"}, data=provider_id)
    # Transitional studio#203 dual-compat: drop legacy "Checksums: no definition" after merge.
    accepted_badges = ("Checksums: unsupported", "Checksums: no definition")
    matched_badge: list[str] = []

    def _badge_ready() -> bool:
        for lbl in _flash_dialog_label_texts(client, "dialog.flash"):
            if lbl in accepted_badges:
                matched_badge[:] = [lbl]
                return True
        return False

    _wait_until(
        _badge_ready,
        timeout=10.0,
        description=(
            f"FlashDialog badge showing unsupported/no-definition checksums for {provider_id}"
        ),
    )
    is_unsupported_copy = matched_badge[0] == "Checksums: unsupported"
    expected_confirm_status = "unsupported" if is_unsupported_copy else "no definition"
    fix_btn = client.get_widget_info(
        {"ui_id": "dialog.flash.fix_checksums_btn", "visible_only": False}
    )
    assert fix_btn.get("visible") is False, f"Expected fix_checksums_btn hidden: {fix_btn!r}"

    for trigger_ui_id in ("dialog.flash.write_btn", "dialog.flash.recover_btn"):
        client.click({"ui_id": trigger_ui_id}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.flash_confirm")
        confirm_btn = client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"})
        assert confirm_btn.get("enabled") is False, (
            f"Expected confirm_btn disabled for {provider_id}/{trigger_ui_id}: {confirm_btn!r}"
        )
        recalc_btn = client.get_widget_info(
            {"ui_id": "dialog.flash_confirm.recalc_btn", "visible_only": False}
        )
        assert recalc_btn.get("visible") is False, (
            f"Expected recalc_btn hidden for {provider_id}/{trigger_ui_id}: {recalc_btn!r}"
        )
        confirm_labels = _flash_dialog_label_texts(client, "dialog.flash_confirm")
        assert any(txt.strip().lower() == expected_confirm_status for txt in confirm_labels), (
            confirm_labels
        )
        blocked_labels = [txt for txt in confirm_labels if txt.startswith("Blocked:")]
        assert blocked_labels, confirm_labels
        if is_unsupported_copy:
            assert any(
                "checksums unsupported" in txt.lower() or "no checksum provider" in txt.lower()
                for txt in blocked_labels
            ), blocked_labels
        client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
        client.wait_for_modal(ui_id="dialog.flash")


def test_flash_dialog_checksum_audit_fail_closed_parity_and_preflight_telemetry(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify FlashDialog fail-closed checksum parity and preflight telemetry out-of-process."""
    nocs_rom_id = "E2E_NOCS_01"
    nocs_xml_path = tmp_path / "no_checksum_def.xml"
    _write_no_checksum_romraider_xml(nocs_xml_path, nocs_rom_id)

    nocs_rom_path = tmp_path / "no_cs.bin"
    nocs_rom_path.write_bytes(_build_rom_with_custom_id_no_checksum(nocs_rom_id))

    mod_rom_path = tmp_path / "synth_8k_mod.bin"
    mod_rom_path.write_bytes(_build_modified_rom_image(rev_limit=7200))

    fallback_plugins_dir = tmp_path / "fallback_plugins"
    fallback_call_log = tmp_path / "fallback_checksum_calls.log"
    fallback_plugin_id, fallback_provider_id = _create_fallback_checksum_flasher_plugin(
        fallback_plugins_dir,
        call_log_path=fallback_call_log,
        rom_id=nocs_rom_id,
    )

    capture = _PostHogCaptureServer()
    capture.start()
    try:
        telemetry_env = {
            "NULZ_TELEMETRY": "1",
            "NULZ_TELEMETRY_HOST": capture.url,
            "NULZ_TELEMETRY_PUBLIC_API_KEY": "phc_e2e_test_key",
        }
        with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
            session = studio_launcher(
                case_dir=tmp_path / "flash_parity_preflight_e2e",
                demo=False,
                no_auto_connect=True,
                extra_plugin_dirs=(_ECU_PACK_DIR, fallback_plugins_dir),
                extra_enabled_plugins=(_ECU_PACK_ID, fallback_plugin_id),
                unset_env=_ANALYTICS_UNSET_ENV,
                extra_env={**telemetry_env, "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
                settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
            )
            client = session.client
            try:
                # 1. Load custom RomRaider XML without checksum definition and open matching ROM.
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
                    description=f"toast confirming {nocs_rom_id} loaded",
                )

                # 2. Open FlashDialog: verify fail-closed parity with NO provider fallback.
                client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
                client.wait_for_modal(ui_id="dialog.flash")

                _assert_flash_dialog_fail_closed_no_checksum_def(client, fallback_provider_id)
                _assert_flash_dialog_fail_closed_no_checksum_def(client, _FLASH_PROVIDER_ID)
                assert not fallback_call_log.exists(), (
                    "FlashDialog unexpectedly called provider checksum fallback when "
                    f"active_rom_definition lacked checksum support: "
                    f"{fallback_call_log.read_text(encoding='utf-8')!r}"
                )

                # 3. Switch to valid checksummed E2E_SYNTH_8K ROM and trigger failing + passing
                #    preflight writes to verify flash_preflight_completed telemetry end-to-end.
                _select_target_image(client, mod_rom_path)
                _wait_until(
                    lambda: any(
                        "Checksums: OK" in txt
                        for txt in _flash_dialog_label_texts(client, "dialog.flash")
                    ),
                    timeout=10.0,
                    description="FlashDialog checksum badge showing OK for valid E2E_SYNTH_8K ROM",
                )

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

                ctrl.set_vbat(13.6)
                offset = len(_flash_log_text(client))
                client.click({"ui_id": "dialog.flash.identify_btn"})
                _wait_for_flash_log(client, "ECU identified", SYNTH_ROM_ID, start_offset=offset)

                offset = len(_flash_log_text(client))
                client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
                _confirm_flash_modal(client)
                _wait_for_flash_log(client, "ECU write complete", start_offset=offset)
                assert ctrl.get_stats()["stats"]["flash_writes_committed"] >= 1

                _close_flash_dialog(client)
            finally:
                _dismiss_active_modal_if_any(session)
            assert session.stop(graceful=True, force=True) == 0

        _wait_until(
            lambda: any(ev.get("event") == "app_closed" for ev in capture.snapshot_events()),
            timeout=10.0,
            description="flash preflight telemetry flushed through app_closed",
        )
        events = capture.snapshot_events()
        pf_events = [
            ev.get("properties", {})
            for ev in events
            if ev.get("event") == "flash_preflight_completed"
        ]
        assert len(pf_events) == 2, f"Expected 2 flash_preflight_completed events: {pf_events!r}"

        fail_pf, pass_pf = pf_events[0], pf_events[1]
        assert fail_pf.get("operation") == "write"
        assert fail_pf.get("provider") == "custom"
        assert fail_pf.get("passed") is False
        assert fail_pf.get("blocker_codes") == ["battery_voltage"]

        assert pass_pf.get("operation") == "write"
        assert pass_pf.get("provider") == "custom"
        assert pass_pf.get("passed") is True
        assert pass_pf.get("blocker_codes") == []
        assert not fallback_call_log.exists()
    finally:
        capture.stop()
