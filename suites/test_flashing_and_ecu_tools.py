"""Live out-of-process E2E tests for ECU Flasher (UDS) and ECU Tools workflows."""

from __future__ import annotations

import csv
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
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites.test_coverage_gaps_deep import _run_studio_python_json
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
        client.wait_for_modal(ui_id="dialog.ecu_tools")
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
        client.dialog_action("reject")
        client.wait_for_no_modal()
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
