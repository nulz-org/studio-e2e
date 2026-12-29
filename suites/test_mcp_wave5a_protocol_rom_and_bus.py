"""Out-of-process E2E coverage for MCP protocol/bus state, service actions, and ROM live/diff."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites.test_rom_editing_and_live_tuning import (
    _dismiss_active_modal_if_any,
    _open_file_via_menu,
    _parse_tool_payload,
    _virtual_can_settings,
    _wait_for_toast,
    _wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"
_DBC_COOLANT_KEY = "dbc:telemetryframe.coolant_temp"
_PERF_DECODER_ID = "e2e.perf_can"


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def _rom_rev(mcp: McpHttpClient) -> int:
    return int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])


def _build_cross_rom_switch_pack() -> tuple[dict[str, Any], bytes, bytes]:
    rom_size = 0x400
    id_addr = 0x0010

    def _rom_def(
        xmlid: str,
        *,
        sw_addr: int,
        bw_addr: int,
        bit1_name: str,
        extra_bit: str,
    ) -> dict[str, Any]:
        return {
            "rom_id": {
                "xmlid": xmlid,
                "internal_id_address": id_addr,
                "internal_id_string": xmlid,
                "file_size": rom_size,
                "endian": "big",
                "ecu_id": xmlid,
                "make": "Nulz",
                "model": "Wave5A",
            },
            "tables": [
                {
                    "id": f"{xmlid.lower()}_mode_sw",
                    "name": "Drive Mode Switch",
                    "category": "Switches",
                    "type": "Switch",
                    "storage_type": "uint8",
                    "size_x": 1,
                    "size_y": 1,
                    "address": sw_addr,
                    "states": [
                        {"name": "Normal", "data_hex": "00"},
                        {"name": "Sport", "data_hex": "01"},
                        {"name": "Track", "data_hex": "02"},
                    ],
                },
                {
                    "id": f"{xmlid.lower()}_diag_bits",
                    "name": "Monitor Bitwise Flags",
                    "category": "Diagnostics",
                    "type": "BitwiseSwitch",
                    "storage_type": "uint8",
                    "size_x": 1,
                    "size_y": 1,
                    "address": bw_addr,
                    "bits": [
                        {"name": "P0420 Catalyst Monitor", "position": 0, "address": bw_addr},
                        {"name": bit1_name, "position": 1, "address": bw_addr},
                        {"name": extra_bit, "position": 2, "address": bw_addr},
                    ],
                },
            ],
        }

    pack = {
        "schema_version": 1,
        "roms": [
            _rom_def(
                "E2E_W5_A",
                sw_addr=0x0100,
                bw_addr=0x0110,
                bit1_name="O2 Rear Heater Monitor [CAUTION: emissions]",
                extra_bit="Primary Only Flag",
            ),
            _rom_def(
                "E2E_W5_B",
                sw_addr=0x0200,
                bw_addr=0x0210,
                bit1_name="O2 Rear Heater Monitor",
                extra_bit="Compare Only Flag",
            ),
        ],
    }
    rom_a = bytearray(b"\x00" * rom_size)
    rom_a[id_addr : id_addr + 8] = b"E2E_W5_A"
    rom_a[0x0100] = 0x02  # Track
    rom_a[0x0110] = 0b0000_0101  # bit0=ON, bit1=OFF, bit2=ON
    rom_a[0x0350:0x0354] = b"\xde\xad\xbe\xef"

    rom_b = bytearray(b"\x00" * rom_size)
    rom_b[id_addr : id_addr + 8] = b"E2E_W5_B"
    rom_b[0x0200] = 0x00  # Normal
    rom_b[0x0210] = 0b0000_0010  # bit0=OFF, bit1=ON, bit2=OFF
    rom_b[0x0350:0x0354] = b"\x11\x22\x33\x44"
    return pack, bytes(rom_a), bytes(rom_b)


def test_mcp_protocol_info_passive_decoders_diag_ring_and_list_service_actions(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify protocol string IDs, passive CAN decoders, diag ring, and list_service_actions."""
    dbc_path = tmp_path / "wave5a_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_ENABLE_CAN_DECODER": "1",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _open_file_via_menu(
                session,
                "menu.dbc.load_file",
                dbc_path,
                toast_substring=f"Loaded DBC {dbc_path.name}",
            )
            client.click({"ui_id": "shell.btn.connect"})

            def _live_dbc_and_decoder_ready() -> bool:
                vals = _parse_tool_payload(
                    mcp.call_tool(
                        "get_live_snapshot",
                        {"channels": [_DBC_RPM_KEY, _DBC_COOLANT_KEY, "engine_rpm"]},
                    )
                )["values"]
                return isinstance(vals.get(_DBC_RPM_KEY), (int, float)) and isinstance(
                    vals.get("engine_rpm"), (int, float)
                )

            _wait_until(
                _live_dbc_and_decoder_ready,
                timeout=10.0,
                description="live DBC and passive CAN decoder values received",
            )

            # 1. get_protocol_info: clean string IDs + active/passive CAN decoder tracking.
            proto = _parse_tool_payload(mcp.call_tool("get_protocol_info"))
            reg_protos = proto["registered_protocols"]
            assert isinstance(reg_protos, list) and reg_protos
            assert all(
                isinstance(pid, str) and pid.strip() and not pid.startswith("<")
                for pid in reg_protos
            ), f"Unexpected registered_protocols entries: {reg_protos!r}"
            assert {"dbc-can", "obd2", "uds"} <= set(reg_protos)
            assert proto["active_protocol_sessions"] == []
            assert proto["neutral_model"] is False

            active_decoders = proto["active_can_decoders"]
            passive_decoders = proto["passive_can_decoders"]
            assert isinstance(active_decoders, list) and _PERF_DECODER_ID in active_decoders
            assert isinstance(passive_decoders, list)
            perf_entry = next(
                (row for row in passive_decoders if row.get("decoder_id") == _PERF_DECODER_ID),
                None,
            )
            assert perf_entry is not None, f"Missing {_PERF_DECODER_ID} in {passive_decoders!r}"
            assert perf_entry["active"] is True
            assert int(perf_entry["decoded_frames"]) > 0

            # 2. Consistent active_can_decoders across get_dashboard_state, live snapshot, /health.
            dash = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "summary"}))
            assert _PERF_DECODER_ID in dash["connection"]["active_can_decoders"]
            assert _PERF_DECODER_ID in dash["health"]["active_can_decoders"]
            assert dash["connection"]["active_protocols"] == []

            live_snap = _parse_tool_payload(
                mcp.call_tool("get_live_snapshot", {"channels": [_DBC_RPM_KEY, "engine_rpm"]})
            )
            assert live_snap["mode"] == "live"
            assert isinstance(live_snap["values"][_DBC_RPM_KEY], (int, float))
            assert isinstance(live_snap["values"]["engine_rpm"], (int, float))

            health = mcp.health(authenticated=True)
            assert health["status"] == "ok"
            assert isinstance(health.get("dashboard"), dict)
            assert _PERF_DECODER_ID in health["dashboard"]["active_can_decoders"]
            assert health["dashboard"]["active_protocols"] == []

            # 3. Diagnostic retention ring (standard 0x700..0x7FF + extended 0x18DA..0x18DB).
            with ecu.control_client() as ctrl:
                ctrl.command(
                    "inject_frame",
                    can_id=0x7E0,
                    data_hex="0210030000000000",
                    is_extended_id=False,
                )
                ctrl.command(
                    "inject_frame",
                    can_id=0x7E8,
                    data_hex="065003003201F400",
                    is_extended_id=False,
                )
                ctrl.command(
                    "inject_frame",
                    can_id=0x18DA10F1,
                    data_hex="023E000000000000",
                    is_extended_id=True,
                )
                ctrl.command(
                    "inject_frame",
                    can_id=0x18DAF110,
                    data_hex="027E000000000000",
                    is_extended_id=True,
                )

            diag_snap: dict[str, Any] = {}

            def _diag_frames_captured() -> bool:
                nonlocal diag_snap
                diag_snap = _parse_tool_payload(
                    mcp.call_tool(
                        "monitor_can_bus",
                        {
                            "mode": "frames",
                            "can_ids": ["0x7E0", "0x7E8", "0x18DA10F1", "0x18DAF110"],
                            "max_frames": 32,
                        },
                    )
                )
                seen = {int(f["can_id"]) for f in diag_snap.get("frames", ())}
                return {0x7E0, 0x7E8, 0x18DA10F1, 0x18DAF110} <= seen

            _wait_until(
                _diag_frames_captured,
                timeout=10.0,
                description="standard and extended diagnostic frames captured in diag ring",
            )
            assert int(diag_snap["diag_buffered_frames"]) >= 4
            assert isinstance(diag_snap["diag_oldest_seq"], int)
            assert int(diag_snap["diag_dropped_total"]) == 0

            # 4. Read-only list_service_actions + passive precondition status with zero bus TX.
            with ecu.control_client() as ctrl:
                rx_before = int(ctrl.get_stats()["stats"]["can_rx_frames"])
                all_sa = _parse_tool_payload(
                    mcp.call_tool("list_service_actions", {"include_precondition_status": True})
                )
                assert all_sa["execution_supported"] is False
                assert all_sa["service_action_active"] is False
                assert int(all_sa["count"]) >= 3
                assert "e2e.uds.ecu" in all_sa["target_ids"]
                assert {"active_test", "work_support", "routine"} <= set(all_sa["categories"])

                idle_act = next(
                    a for a in all_sa["actions"] if a["action_id"] == "e2e.idle_rpm_trim"
                )
                assert idle_act["safety"]["requires_confirmation"] is False
                assert idle_act["safety"]["commits_nvm"] is False
                assert {p["name"] for p in idle_act["parameters"]} == {"rpm_offset", "trim_gain"}
                pre_by_id = {p["precondition_id"]: p for p in idle_act["preconditions"]}
                assert pre_by_id["rpm_max"]["status"]["passed"] is True
                assert pre_by_id["coolant_min"]["status"]["passed"] is True

                # Raising live RPM above 3000 flips rpm_max precondition to False passively.
                ctrl.set_telemetry(rpm=3600.0)
                _wait_until(
                    lambda: (
                        float(
                            _parse_tool_payload(
                                mcp.call_tool("get_live_snapshot", {"channels": [_DBC_RPM_KEY]})
                            )["values"][_DBC_RPM_KEY]
                        )
                        >= 3500.0
                    ),
                    timeout=10.0,
                    description="live RPM updated to 3600",
                )
                filtered_sa = _parse_tool_payload(
                    mcp.call_tool(
                        "list_service_actions",
                        {
                            "target_id": "e2e.uds.ecu",
                            "category": "active_test",
                            "search": "idle",
                            "include_precondition_status": True,
                        },
                    )
                )
                assert filtered_sa["count"] == 1
                rpm_pre = next(
                    p
                    for p in filtered_sa["actions"][0]["preconditions"]
                    if p["precondition_id"] == "rpm_max"
                )
                assert rpm_pre["status"]["passed"] is False
                assert float(rpm_pre["status"]["observed_value"]) >= 3500.0

                rx_after = int(ctrl.get_stats()["stats"]["can_rx_frames"])
                assert rx_after == rx_before

            bad_cat = mcp.call_tool("list_service_actions", {"category": "invalid_cat"})
            assert bad_cat.get("isError") is True
        finally:
            _dismiss_active_modal_if_any(session)

    # Verify RawBusMonitor default 65536/4096 capacities and diag retention across ring overflow.
    if studio_bin is None:
        ring_script = """
import json
from nulz.raw_bus import DEFAULT_DIAG_RING_CAPACITY, DEFAULT_RAW_BUS_CAPACITY, RawBusMonitor

mon = RawBusMonitor(capacity=16, diag_capacity=8)
mon.record_raw(arbitration_id=0x7E0, data=b"\\x02\\x10\\x03", timestamp=1.0)
mon.record_raw(
    arbitration_id=0x18DA10F1,
    data=b"\\x02\\x3e\\x00",
    timestamp=1.1,
    is_extended_id=True,
)
for idx in range(32):
    mon.record_raw(arbitration_id=0x200, data=idx.to_bytes(2, "big"), timestamp=2.0 + idx * 0.01)
snap = mon.snapshot_frames(can_ids=[0x7E0, 0x18DA10F1], limit=16)
print(json.dumps({
    "default_cap": DEFAULT_RAW_BUS_CAPACITY,
    "default_diag_cap": DEFAULT_DIAG_RING_CAPACITY,
    "diag_buffered": snap["diag_buffered_frames"],
    "diag_oldest": snap["diag_oldest_seq"],
    "diag_dropped": snap["diag_dropped_total"],
    "main_oldest": snap["oldest_seq"],
    "matched_ids": [f["can_id"] for f in snap["frames"]],
}))
"""
        ring = _run_studio_python_json(studio_dir, studio_python, ring_script)
        assert ring["default_cap"] == 65536
        assert ring["default_diag_cap"] == 4096
        assert ring["diag_buffered"] == 2
        assert ring["diag_dropped"] == 0
        assert ring["diag_oldest"] < ring["main_oldest"]
        assert ring["matched_ids"] == [0x7E0, 0x18DA10F1]


def test_mcp_rom_live_tuning_axis_channel_key_diff_filters_and_byte_diff(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify ROM MCP live_tuning/allocations, axis channel_key, diff filters, and byte diff."""
    dbc_path = tmp_path / "live_rom.dbc"
    rom_path = tmp_path / "synth_8k.bin"
    compare_path = tmp_path / "synth_8k_cmp.bin"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    stock_bytes = build_synthetic_rom_image()
    rom_path.write_bytes(stock_bytes)

    # Compare image has: (a) mapped fuel_main change, (b) unmapped byte change at 0x1200,
    # and (c) updated checksum field at 0x1FFE..0x1FFF.
    cmp_buf = bytearray(stock_bytes)
    struct.pack_into(">H", cmp_buf, FUEL_MAIN_ADDR, 1380)
    cmp_buf[0x1200:0x1204] = b"\xaa\xbb\xcc\xdd"
    cs = compute_sum16_be(cmp_buf, 0, SYNTH_CHECKSUM_FIELD_ADDR)
    struct.pack_into(">H", cmp_buf, SYNTH_CHECKSUM_FIELD_ADDR, cs)
    compare_path.write_bytes(bytes(cmp_buf))

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _open_file_via_menu(
                session,
                "menu.dbc.load_file",
                dbc_path,
                toast_substring=f"Loaded DBC {dbc_path.name}",
            )
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: isinstance(
                    _parse_tool_payload(
                        mcp.call_tool("get_live_snapshot", {"channels": [_DBC_RPM_KEY]})
                    )["values"].get(_DBC_RPM_KEY),
                    (int, float),
                ),
                timeout=10.0,
                description="live ECU connected for ROM live tuning",
            )
            _open_file_via_menu(
                session,
                "menu.rom.open",
                rom_path,
                toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
            )

            # 1. Pre-arm get_rom_info, list_rom_tables, read_rom_table metadata & channel_key.
            info0 = _parse_tool_payload(mcp.call_tool("get_rom_info"))
            lt0 = info0["live_tuning"]
            assert lt0["supported"] is True
            assert lt0["provider_available"] is True
            assert lt0["armed"] is False
            assert lt0["active"] is False
            assert lt0["protocol"] == "e2e-live"
            assert lt0["live_tunable_tables"] == 2
            assert lt0["allowed_windows"] == [{"start": "0x100", "end": "0x600"}]

            listed = _parse_tool_payload(mcp.call_tool("list_rom_tables"))
            assert listed["live_tuning"]["armed"] is False
            fuel_row = next(t for t in listed["tables"] if t["id"] == "fuel_main")
            assert fuel_row["x_axis"]["channel_key"] == "engine_rpm"
            assert fuel_row["y_axis"]["channel_key"] == "throttle_pos"
            assert fuel_row["live_tuning"]["live_tunable"] is True

            fuel_read0 = _parse_tool_payload(
                mcp.call_tool("read_rom_table", {"table_id": "fuel_main"})
            )
            assert fuel_read0["x_axis"]["channel_key"] == "engine_rpm"
            assert fuel_read0["y_axis"]["channel_key"] == "throttle_pos"
            assert fuel_read0["live_tuning"]["armed"] is False

            # 2. Arm Live Edit in Qt UI -> QtWorkbenchBridge.live_tuning_manager() exposes
            #    armed state, allocations, and per-table sync_state over MCP.
            client.trigger_action(ui_id="menu.rom.live.toggle_arm")
            _wait_for_toast(session, "Live Edit enabled")

            def _mcp_reports_armed() -> bool:
                doc = _parse_tool_payload(mcp.call_tool("get_rom_info"))
                return bool(doc["live_tuning"]["armed"]) and bool(doc["live_tuning"]["connected"])

            _wait_until(_mcp_reports_armed, timeout=10.0, description="MCP reports Live Edit armed")

            # Edit fuel_main, Switch (launch_enable), and BitwiseSwitch (dtc_monitor_flags).
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": _rom_rev(mcp),
                        "rationale": "Live Edit cell update",
                        "updates": [{"row": 0, "col": 0, "value": 13.45}],
                    },
                )
            )
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "launch_enable",
                        "op": "set_switch",
                        "expected_revision": _rom_rev(mcp),
                        "rationale": "Enable launch switch",
                        "state_name": "Enabled",
                    },
                )
            )
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "dtc_monitor_flags",
                        "op": "set_bitwise",
                        "expected_revision": _rom_rev(mcp),
                        "rationale": "Disable P0420 monitor bit",
                        "bit_name": "P0420 Catalyst Monitor",
                        "enabled": False,
                    },
                )
            )

            info_armed = _parse_tool_payload(mcp.call_tool("get_rom_info"))
            lt_armed = info_armed["live_tuning"]
            assert lt_armed["armed"] is True
            assert lt_armed["active"] is True
            assert int(lt_armed["active_allocation_count"]) >= 1
            assert any(
                "Primary Fuel Map" in str(a.get("table_name", "")) for a in lt_armed["allocations"]
            )
            fuel_read_armed = _parse_tool_payload(
                mcp.call_tool("read_rom_table", {"table_id": "fuel_main"})
            )
            assert fuel_read_armed["live_tuning"]["armed"] is True
            assert fuel_read_armed["table"]["live_tuning"]["sync_state"] == "synced"

            # 3. Switch and BitwiseSwitch delta_stock reads.
            sw_delta = _parse_tool_payload(
                mcp.call_tool(
                    "read_rom_table",
                    {"table_id": "launch_enable", "mode": "delta_stock"},
                )
            )
            assert sw_delta["changed"] is True
            assert sw_delta["state"] == "Enabled"
            assert sw_delta["baseline_state"] == "Disabled"
            assert sw_delta["delta"]["against"] == "stock"
            assert sw_delta["delta"]["from_state"] == "Disabled"
            assert sw_delta["delta"]["to_state"] == "Enabled"

            bw_delta = _parse_tool_payload(
                mcp.call_tool(
                    "read_rom_table",
                    {"table_id": "dtc_monitor_flags", "mode": "delta_stock"},
                )
            )
            assert bw_delta["changed"] is True
            assert bw_delta["delta"]["changed_count"] == 1
            p0420_chg = bw_delta["changed_bits"][0]
            assert p0420_chg["name"] == "P0420 Catalyst Monitor"
            assert p0420_chg["address"] == "0x000279"
            assert p0420_chg["from"] is True
            assert p0420_chg["to"] is False
            assert p0420_chg["transition"] == "ON -> OFF"

            # 4. get_rom_diff filters: category, search, kind, summary_only, include_unmapped.
            diff_fuel = _parse_tool_payload(
                mcp.call_tool("get_rom_diff", {"against": "stock", "category": "Fuel"})
            )
            assert diff_fuel["changed_tables"] == 1
            assert diff_fuel["total_changed_tables"] >= 3
            assert [t["table_id"] for t in diff_fuel["tables"]] == ["fuel_main"]

            diff_bw = _parse_tool_payload(
                mcp.call_tool(
                    "get_rom_diff",
                    {"against": "stock", "kind": "BitwiseSwitch", "search": "P0420"},
                )
            )
            assert [t["table_id"] for t in diff_bw["tables"]] == ["dtc_monitor_flags"]

            diff_summary = _parse_tool_payload(
                mcp.call_tool(
                    "get_rom_diff",
                    {"against": "stock", "summary_only": True, "include_unmapped": True},
                )
            )
            assert diff_summary["summary_only"] is True
            assert "tables" not in diff_summary
            assert diff_summary["by_kind"]["3D"] == 1
            assert diff_summary["by_kind"]["Switch"] == 1
            assert diff_summary["by_kind"]["BitwiseSwitch"] == 1
            assert diff_summary["unmapped_bytes"]["changed_bytes"] == 0
            assert "runs" not in diff_summary["unmapped_bytes"]

            # 5. Revert live edits in RAM and confirm MCP reflects zero allocations.
            client.trigger_action(ui_id="menu.rom.live.revert_all")
            _wait_for_toast(session, "Reverted all live edits in ECU RAM")
            _wait_until(
                lambda: (
                    int(
                        _parse_tool_payload(mcp.call_tool("get_rom_info"))["live_tuning"][
                            "active_allocation_count"
                        ]
                    )
                    == 0
                ),
                timeout=10.0,
                description="MCP reports zero live allocations after revert",
            )
            client.trigger_action(ui_id="menu.rom.live.toggle_arm", async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Keep changes active in RAM (until ignition off)")
            client.wait_for_no_modal()

            # 6. Load same-ROM compare image -> test diff_rom_bytes & get_rom_diff include_unmapped.
            _parse_tool_payload(
                mcp.call_tool(
                    "open_rom_session",
                    {"action": "load_compare", "path": str(compare_path)},
                )
            )
            diff_cmp_unmapped = _parse_tool_payload(
                mcp.call_tool(
                    "get_rom_diff",
                    {
                        "against": "compare",
                        "include_unmapped": True,
                        "include_checksums": False,
                    },
                )
            )
            assert diff_cmp_unmapped["unmapped_bytes"]["unmapped_changed_bytes"] == 4
            assert any(r["start"] == "0x1200" for r in diff_cmp_unmapped["unmapped_bytes"]["runs"])

            bytes_unmapped = _parse_tool_payload(
                mcp.call_tool(
                    "diff_rom_bytes",
                    {
                        "against": "compare",
                        "unmapped_only": True,
                        "include_checksums": False,
                    },
                )
            )
            assert bytes_unmapped["cross_rom"] is False
            assert bytes_unmapped["address_space_aligned"] is True
            assert bytes_unmapped["unmapped_changed_bytes"] == 4
            assert bytes_unmapped["mapped_changed_bytes"] >= 2
            assert bytes_unmapped["checksum_changed_bytes"] >= 1
            assert [r["start"] for r in bytes_unmapped["runs"]] == ["0x1200"]
            assert bytes_unmapped["runs"][0]["mapped"] is False

            bytes_with_cs = _parse_tool_payload(
                mcp.call_tool(
                    "diff_rom_bytes",
                    {
                        "against": "compare",
                        "unmapped_only": True,
                        "include_checksums": True,
                    },
                )
            )
            cs_runs = [r for r in bytes_with_cs["runs"] if r["in_checksum"]]
            assert cs_runs, f"Expected checksum run when include_checksums=True: {bytes_with_cs!r}"

            bytes_mapped_window = _parse_tool_payload(
                mcp.call_tool(
                    "diff_rom_bytes",
                    {
                        "against": "compare",
                        "unmapped_only": False,
                        "start_address": f"0x{FUEL_MAIN_ADDR:X}",
                        "end_address": f"0x{FUEL_MAIN_ADDR + 0x20:X}",
                        "context_bytes": 2,
                    },
                )
            )
            assert bytes_mapped_window["returned_runs"] >= 1
            first_run = bytes_mapped_window["runs"][0]
            assert first_run["mapped"] is True
            assert "fuel_main" in first_run["table_ids"]
            assert len(bytes.fromhex(first_run["leading_context_hex"])) == 2
            assert len(bytes.fromhex(first_run["trailing_context_hex"])) == 2

            # Verify concurrent MCP byte-diff and dashboard state reads complete cleanly
            # against the live Studio process without deadlocking the Qt bridge.
            mcp_a = session.mcp_http()
            mcp_b = session.mcp_http()
            mcp_a.initialize()
            mcp_b.initialize()
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_bytes = pool.submit(
                    mcp_a.call_tool,
                    "diff_rom_bytes",
                    {"against": "compare", "unmapped_only": True},
                )
                fut_state = pool.submit(
                    mcp_b.call_tool,
                    "get_dashboard_state",
                    {"section": "rom"},
                )
                conc_bytes = _parse_tool_payload(fut_bytes.result(timeout=10.0))
                conc_state = _parse_tool_payload(fut_state.result(timeout=10.0))
            assert [r["start"] for r in conc_bytes["runs"]] == ["0x1200"]
            assert conc_state["rom"]["compare_loaded"] is True
        finally:
            _dismiss_active_modal_if_any(session)


def test_mcp_rom_cross_rom_switch_bitwise_delta_and_unaligned_byte_diff(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify cross-ROM Switch/BitwiseSwitch delta_compare and unaligned diff_rom_bytes."""
    pack_doc, rom_a_bytes, rom_b_bytes = _build_cross_rom_switch_pack()
    pack_path = tmp_path / "wave5a_cross_rom.json"
    rom_a_path = tmp_path / "rom_a.bin"
    rom_b_path = tmp_path / "rom_b.bin"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")
    rom_a_path.write_bytes(rom_a_bytes)
    rom_b_path.write_bytes(rom_b_bytes)

    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _parse_tool_payload(
            mcp.call_tool(
                "open_rom_session",
                {"action": "open", "path": str(rom_a_path), "defs_path": str(pack_path)},
            )
        )
        _parse_tool_payload(
            mcp.call_tool("open_rom_session", {"action": "load_compare", "path": str(rom_b_path)})
        )

        sw_cmp = _parse_tool_payload(
            mcp.call_tool(
                "read_rom_table",
                {"table_id": "e2e_w5_a_mode_sw", "mode": "delta_compare"},
            )
        )
        assert sw_cmp["compare_rom_id"] == "E2E_W5_B"
        assert sw_cmp["changed"] is True
        assert sw_cmp["delta"]["against"] == "compare"
        assert sw_cmp["delta"]["from_state"] == "Normal"
        assert sw_cmp["delta"]["to_state"] == "Track"

        bw_cmp = _parse_tool_payload(
            mcp.call_tool(
                "read_rom_table",
                {"table_id": "e2e_w5_a_diag_bits", "mode": "delta_compare"},
            )
        )
        assert bw_cmp["compare_rom_id"] == "E2E_W5_B"
        assert bw_cmp["changed"] is True
        assert bw_cmp["delta"]["changed_count"] == 2
        assert bw_cmp["delta"]["unmatched_bits"] == ["Primary Only Flag"]
        by_name = {row["name"]: row for row in bw_cmp["changed_bits"]}
        assert by_name["P0420 Catalyst Monitor"]["transition"] == "OFF -> ON"
        o2_row = by_name["O2 Rear Heater Monitor [CAUTION: emissions]"]
        assert o2_row["transition"] == "ON -> OFF"
        assert o2_row["compare_name"] == "O2 Rear Heater Monitor"

        byte_diff = _parse_tool_payload(
            mcp.call_tool(
                "diff_rom_bytes",
                {"against": "compare", "unmapped_only": False},
            )
        )
        assert byte_diff["cross_rom"] is True
        assert byte_diff["address_space_aligned"] is False
        assert byte_diff["compare_rom_id"] == "E2E_W5_B"
        assert int(byte_diff["total_changed_bytes"]) > 0
        assert any(r["start"] == "0x350" for r in byte_diff["runs"])
        assert math.isfinite(float(byte_diff["matched_changed_bytes"]))
    finally:
        _dismiss_active_modal_if_any(session)
