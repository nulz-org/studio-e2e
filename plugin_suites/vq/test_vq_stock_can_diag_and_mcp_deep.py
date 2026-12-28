"""Deep E2E tests for VQ stock CAN (22 IDs), NCS services, chassis DTCs, events, dyno, and MCP."""

from __future__ import annotations

import json
import math
import sys
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import (
    _call_diag_tool_with_confirm,
    _parse_mcp_json,
    _run_studio_python_json,
    _virtual_can_settings,
)
from plugin_suites.vq.test_vq_telemetry_presets_events import (
    _wait_for_event,
    _wait_for_live_values,
    _wait_until,
)
from plugin_suites.vq.virtual_hitachi_ecu import VQ_STOCK_CAN_IDS
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_DIR = _ECU_PACK_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

_EXPECTED_KB_TOOLS: frozenset[str] = frozenset(
    {
        "kb_brief",
        "kb_show",
        "kb_at",
        "kb_where",
        "kb_find",
        "kb_impact",
        "kb_path",
        "kb_code",
        "kb_gaps",
        "kb_suggest",
        "kb_log",
    }
)
_EXPECTED_CONSULT_TOOLS: frozenset[str] = frozenset(
    {
        "consult_did",
        "consult_monitor",
        "consult_dtc",
        "consult_atws",
        "consult_repro",
        "consult_vehicle",
    }
)

_NCS_EXT_PROBE_SCRIPT = r"""
import json, struct, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

can_prov = host.transports.get("e2e-virtual-can")
ncs_proto = host.protocols.get("nissan_ncs")
cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=2400.0, coolant_c=92.0, vbat_v=14.1)
    ncs = ncs_proto.create_session(can_conn)
    ncs.open()
    try:
        ecu_info = ncs.read_ecu_info()
        ncs.start_diagnostic_session(0xC0)

        did_1101 = ncs.read_data_by_identifier([0x1101])
        did_1201 = ncs.read_data_by_identifier([0x1201])
        did_f190 = ncs.read_data_by_identifier([0xF190])
        lid_10 = ncs.read_data_by_local_identifier(0x10)
        lid_fe = ncs.read_data_by_local_identifier(0xFE)

        io_resp = ncs.nissan_io_control(0x80, 0x03, b"\x01")
        ws_caps = ncs.nissan_work_support(0x00)
        ws_set = ncs.nissan_work_support(0x01, value=0x10, control=0x55)
        stats = ctrl.get_stats()
    finally:
        ncs.close()

payload = {
    "vin": ecu_info.vin,
    "cal_id": ecu_info.cal_id,
    "part_number": ecu_info.part_number,
    "ect_c": float(did_1101[2]) - 50.0,
    "rpm": float(struct.unpack(">H", did_1201[2:4])[0]) * 12.5,
    "vin_did": did_f190[2:].decode("ascii").strip(),
    "lid_10_hex": lid_10.hex().upper(),
    "lid_fe_len": len(lid_fe),
    "io_hex": io_resp.hex().upper(),
    "ws_caps_hex": ws_caps.hex().upper(),
    "ws_set_hex": ws_set.hex().upper(),
    "active_tests_count": stats["active_tests_count"],
    "work_support_count": stats["work_support_count"],
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""

_MCP_PROXY_PROBE_SCRIPT = r"""
import json, subprocess, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import McpToolError, ValidationError

vq_dir = Path(sys.argv[1])
stub_repo = Path(sys.argv[2])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"

import importlib
vq_mod_name = None
for name in sys.modules:
    if name.endswith(".mcp_ext"):
        vq_mod_name = name
        break
assert vq_mod_name is not None, "nulz.vq mcp_ext module not loaded"
mcp_ext = importlib.import_module(vq_mod_name)

calls = []
def _runner(cmd, cwd, timeout_s):
    calls.append({"cmd": list(cmd), "cwd": str(cwd), "timeout_s": float(timeout_s)})
    return 0, "OK: " + " ".join(cmd[1:]), ""

def _timeout_runner(cmd, cwd, timeout_s):
    raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout_s)

kb_handler = mcp_ext.build_vq_kb_handler(stub_repo, runner=_runner)
consult_handler = mcp_ext.build_vq_consult_handler(stub_repo, runner=_runner)
assert kb_handler is not None and consult_handler is not None

def _call(handler, tool_name, arguments=None):
    return handler.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
        read_only=True,
    )

kb_list = kb_handler.handle_payload(
    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    read_only=True,
)
kb_tool_names = sorted(t["name"] for t in kb_list["result"]["tools"])
all_kb_read_only = all(
    bool(spec.read_only) for spec in kb_handler.registry.list_specs()
)

kb_brief = _call(kb_handler, "kb_brief")
kb_show = _call(kb_handler, "kb_show", {"target": "maf_sensor"})
kb_find = _call(kb_handler, "kb_find", {"query": "cvtc target"})
kb_path = _call(kb_handler, "kb_path", {"source": "a", "target": "b"})
kb_gaps = _call(kb_handler, "kb_gaps", {"feature": "launch", "layout": "7mfk"})
kb_suggest = _call(kb_handler, "kb_suggest", {"target": "tbl1", "layout": "1me3b"})
kb_apply = _call(kb_handler, "kb_apply", {"target": "x"})

consult_did = _call(consult_handler, "consult_did", {"query": "0x1101"})
consult_monitor = _call(consult_handler, "consult_monitor", {"query": "RPM"})
consult_dtc = _call(consult_handler, "consult_dtc", {"query": "P0300"})
consult_atws = _call(consult_handler, "consult_atws", {"query": "fan"})
consult_repro = _call(consult_handler, "consult_repro", {"query": "JK08A"})
consult_vehicle = _call(consult_handler, "consult_vehicle", {"query": "V36"})
consult_vehicle_empty = _call(consult_handler, "consult_vehicle", {})

kb_timeout_handler = mcp_ext.build_vq_kb_handler(stub_repo, runner=_timeout_runner)
timeout_resp = _call(kb_timeout_handler, "kb_brief")

payload = {
    "kb_tool_names": kb_tool_names,
    "all_kb_read_only": all_kb_read_only,
    "apply_allowed": "apply" in mcp_ext.READ_ONLY_KB_COMMANDS,
    "kb_brief": kb_brief["result"],
    "kb_show": kb_show["result"],
    "kb_find": kb_find["result"],
    "kb_path": kb_path["result"],
    "kb_gaps": kb_gaps["result"],
    "kb_suggest": kb_suggest["result"],
    "kb_apply_is_error": bool(kb_apply.get("error") or kb_apply.get("result", {}).get("isError")),
    "consult_results": {
        "did": consult_did["result"],
        "monitor": consult_monitor["result"],
        "dtc": consult_dtc["result"],
        "atws": consult_atws["result"],
        "repro": consult_repro["result"],
        "vehicle": consult_vehicle["result"],
    },
    "consult_vehicle_empty_error": bool(
        consult_vehicle_empty.get("error")
        or consult_vehicle_empty.get("result", {}).get("isError")
    ),
    "timeout_resp": timeout_resp["result"],
    "call_count": len(calls),
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def _connect_live_virtual_can(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    server: VirtualHitachiServer,
) -> tuple[StudioSession, Any]:
    addr = f"{server.host}:{server.port}"
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir, _ECU_PACK_DIR),
        extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID),
        extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
        settings_overrides=_virtual_can_settings(addr, listen_only=True),
    )
    session.client.click({"ui_id": "shell.btn.connect"})
    mcp = session.mcp_http()
    mcp.initialize()
    _wait_until(
        lambda: (
            _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
            .get("connection", {})
            .get("mode")
            == "live"
        ),
        timeout=10.0,
        description="live VirtualCAN connection to VirtualHitachiServer",
    )
    return session, mcp


def _write_wot_pull_csv(csv_path: Path) -> None:
    lines = ["time,rpm,vehicle_speed_kmh,throttle_pct"]
    for idx in range(45):
        t_s = idx * 0.1
        rpm = 2500.0 + idx * 105.0
        speed_kmh = 42.0 + idx * 2.1 + 0.012 * (idx**2)
        lines.append(f"{t_s:.2f},{rpm:.1f},{speed_kmh:.2f},100.0")
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _add_road_dyno_widget(client: BridgeClient, title: str) -> str:
    before_ids = set(client.get_state().get("widget_ids", ()))
    client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.widget_editor")
    client.select_combo({"ui_id": "dialog.widget_editor.type"}, text="Road Dyno")
    client.set_text({"ui_id": "dialog.widget_editor.title"}, title)
    client.click({"ui_id": "dialog.widget_editor.save_btn"})
    client.wait_for_no_modal()
    after_state = client.wait_for_state(
        lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
        description=f"Road Dyno widget {title!r} created",
    )
    new_id = next(iter(set(after_state["widget_ids"]) - before_ids))
    client.wait_for({"ui_id": f"card.{new_id}"})
    return str(new_id)


def test_vq_stock_can_22_ids_and_live_decoded_channels(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
) -> None:
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=20.0, cal_id="JK08A")
    server.start()
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_vq_state",
                rpm=3200.0,
                throttle_pct=50.0,
                vehicle_speed_kmh=84.5,
                wheel_speed_fl_kmh=84.0,
                wheel_speed_fr_kmh=84.5,
                wheel_speed_rl_kmh=85.5,
                wheel_speed_rr_kmh=86.0,
                steering_angle_deg=-23.5,
                lateral_g=0.45,
                yaw_rate_deg_s=-12.4,
                brake_pressure_raw=320,
                brake_switch=True,
                abs_active=True,
                bcm_brake_switch=True,
                vdc_status_raw=5,
                tcm_output_speed=2100,
                tcm_turbine_speed=2800,
                tcm_gear=3,
                tcm_target_gear=4,
                tcm_status=3,
                tcm_174_alive=11,
                tcm_drive_load=2,
                tcm_176_alive=13,
                can_actual_torque=240.0,
                can_request=260.5,
                can_limited_request=255.0,
                can_parallel_torque=-40.0,
                tcm_word_a=180.5,
                tcm_word_b=510.0,
                app_160_status_b4=2,
                torque_cut_enable_160=True,
                ecm_160_status_b6=10,
                ecm_180_torque_ctrl_status=2,
                ecm_182_engine_running=True,
                throttle_monitor_182=42,
                ecm_182_shift_tcc_inhibit=True,
                cold_fast_idle_garage_gate=True,
                attesa_snow_lock=True,
                ecm_1f9_status=True,
                tcs_gear_keep=True,
                vdc_tcs_active_b3=True,
                vdc_tcs_active_b5=True,
                tcs_signal_1=True,
                tcs_signal_2=True,
                powershift_sw=True,
                paddle_upshift_sw=True,
                gear_raw=4,
                at_check_lamp=True,
                atf_warn_lamp=False,
                od_off_lamp=True,
                ascd_button=64,
                dashboard_state=0x06,
                mil_on_551=True,
                atf_temp_c=85.0,
                tcm_diag_mux_tag=0x10,
                tcm_diag_mux_data=0x52,
            )

        _session, mcp = _connect_live_virtual_can(studio_launcher, vq_plugin_dir, server)
        frames = server.broadcast_stock_can_frames()
        emitted_ids = {can_id for can_id, _payload in frames}
        assert emitted_ids == set(VQ_STOCK_CAN_IDS)
        assert len(frames) == 22

        _wait_for_live_values(
            mcp,
            {
                "wheel_speed_fl_kmh": (84.0, 0.2),
                "wheel_speed_fr_kmh": (84.5, 0.2),
                "wheel_speed_rl_kmh": (85.5, 0.2),
                "wheel_speed_rr_kmh": (86.0, 0.2),
                "steering_angle_deg": (-23.5, 0.2),
                "lateral_g": (0.45, 0.02),
                "yaw_rate_deg_s": (-12.4, 0.3),
                "tcm_output_speed": (2100.0, 1.0),
                "tcm_turbine_speed": (2800.0, 1.0),
                "tcm_speed_ratio": (0.75, 0.01),
                "tcm_gear": (3.0, 0.01),
                "tcm_target_gear": (4.0, 0.01),
                "tcm_status": (3.0, 0.01),
                "tcm_174_alive": (11.0, 0.01),
                "tcm_drive_load": (2.0, 0.01),
                "tcm_176_alive": (13.0, 0.01),
                "can_actual_torque": (240.0, 0.25),
                "can_request": (260.5, 0.25),
                "can_limited_request": (255.0, 0.25),
                "can_parallel_torque": (-40.0, 0.25),
                "tcm_word_a": (180.5, 0.25),
                "tcm_word_b": (510.0, 0.25),
                "app_160_pct": (50.0, 0.2),
                "app_160_redundant_pct": (50.0, 0.2),
                "wot_160": (0.0, 0.01),
                "closed_throttle_160": (0.0, 0.01),
                "app_160_status_b4": (2.0, 0.01),
                "torque_cut_enable_160": (1.0, 0.01),
                "ecm_160_status_b6": (10.0, 0.01),
                "ecm_180_torque_ctrl_status": (2.0, 0.01),
                "ecm_182_engine_running": (1.0, 0.01),
                "throttle_monitor_182": (42.0, 0.5),
                "ecm_182_shift_tcc_inhibit": (1.0, 0.01),
                "cold_fast_idle_garage_gate": (1.0, 0.01),
                "attesa_snow_lock": (1.0, 0.01),
                "ecm_1f9_status": (1.0, 0.01),
                "tcs_gear_keep": (1.0, 0.01),
                "vdc_tcs_active_b3": (1.0, 0.01),
                "vdc_tcs_active_b5": (1.0, 0.01),
                "tcs_signal_1": (1.0, 0.01),
                "tcs_signal_2": (1.0, 0.01),
                "non_manual_mode_sw": (1.0, 0.01),
                "paddle_upshift_sw": (1.0, 0.01),
                "powershift_sw": (1.0, 0.01),
                "brake_pressure_raw": (320.0, 1.0),
                "vdc_status_raw": (5.0, 0.5),
                "abs_active": (1.0, 0.01),
                "brake_switch": (1.0, 0.01),
                "bcm_brake_switch": (1.0, 0.01),
                "at_check_lamp": (1.0, 0.01),
                "atf_warn_lamp": (0.0, 0.01),
                "od_off_lamp": (1.0, 0.01),
                "mil_on_551": (1.0, 0.01),
                "atf_temp_c": (85.0, 0.5),
                "tcm_diag_mux_data": (82.0, 0.01),
            },
            timeout=10.0,
        )
        enum_snap = _parse_mcp_json(
            mcp.call_tool(
                "get_live_snapshot",
                {
                    "channels": [
                        "ascd_button",
                        "dashboard_state",
                        "gear",
                        "tcm_gear_state",
                        "tcm_target_gear_state",
                        "tcm_diag_mux_tag",
                    ]
                },
            )
        )["values"]
        assert enum_snap["ascd_button"] == "0x40"
        assert enum_snap["dashboard_state"] == "0x06"
        assert enum_snap["gear"] == "D"
        assert enum_snap["tcm_gear_state"] == "3"
        assert enum_snap["tcm_target_gear_state"] == "4"
        assert enum_snap["tcm_diag_mux_tag"] == "CALID_0"

        torque_rows = _parse_mcp_json(
            mcp.call_tool("list_channels", {"group": "Torque", "include_descriptions": True})
        )["channels"]
        trans_rows = _parse_mcp_json(
            mcp.call_tool("list_channels", {"group": "Transmission", "include_descriptions": True})
        )["channels"]
        by_key = {row["key"]: row for row in (*torque_rows, *trans_rows)}
        for torque_key in (
            "can_limited_request",
            "can_parallel_torque",
            "tcm_word_a",
            "tcm_word_b",
            "can_actual_torque",
            "can_request",
        ):
            assert by_key[torque_key]["unit"] == "Nm"
            assert by_key[torque_key]["digits"] == 1
        assert by_key["tcm_output_speed"]["unit"] == "RPM"
        assert by_key["tcm_turbine_speed"]["unit"] == "RPM"

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command("set_vq_state", tcm_gear=10, tcm_target_gear=9, tcm_word_a=None)
        server.broadcast_stock_can_frames()
        _wait_until(
            lambda: (
                _parse_mcp_json(
                    mcp.call_tool(
                        "get_live_snapshot",
                        {
                            "channels": [
                                "tcm_gear_state",
                                "tcm_target_gear_state",
                                "tcm_gear",
                                "tcm_target_gear",
                                "tcm_word_a",
                            ]
                        },
                    )
                )["values"]
                == {
                    "tcm_gear_state": "P/N",
                    "tcm_target_gear_state": "R",
                    "tcm_gear": None,
                    "tcm_target_gear": None,
                    "tcm_word_a": None,
                }
            ),
            timeout=10.0,
            description="0x174 non-numeric gear state (P/N, R) and sentinel None resets",
        )
    finally:
        server.stop()


def test_vq_ncs_extended_services(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("NissanNcsSession direct probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _NCS_EXT_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
            timeout=90.0,
        )
    finally:
        server.stop()

    assert probe["vin"] == "JN1CV64E88M000001"
    assert probe["vin_did"] == "JN1CV64E88M000001"
    assert probe["cal_id"] == "JK08A"
    assert "JK08A" in probe["part_number"]
    assert probe["ect_c"] == pytest.approx(92.0, abs=1.0)
    assert probe["rpm"] == pytest.approx(2400.0, abs=15.0)
    assert probe["lid_10_hex"]
    assert probe["lid_fe_len"] > 0
    assert probe["io_hex"] == "800301"
    assert probe["ws_caps_hex"] == "F0000000"
    assert probe["ws_set_hex"] == "1055"
    assert probe["active_tests_count"] == 1
    assert probe["work_support_count"] == 1


def test_vq_additional_diag_modules_abs_meter_bcm_ipdm(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
) -> None:
    module_cases: tuple[tuple[str, str, int, str], ...] = (
        ("abs", "nissan.vq.abs", 0xC110, "C0110"),
        ("meter", "nissan.vq.meter", 0xC120, "C0120"),
        ("bcm", "nissan.vq.bcm", 0xB210, "B0210"),
        ("ipdm", "nissan.vq.ipdm", 0xC140, "C0140"),
    )
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            for mod_key, _target_id, dtc_code, _expected in module_cases:
                ctrl.command("set_module_dtcs", module=mod_key, dtcs=[dtc_code])

        addr = f"{server.host}:{server.port}"
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR, vq_plugin_dir),
            extra_enabled_plugins=(_ECU_PACK_ID, _VQ_PLUGIN_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
            settings_overrides=_virtual_can_settings(addr, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        for idx, (mod_key, target_id, _dtc_code, _expected_prefix) in enumerate(module_cases):
            read_res = _call_diag_tool_with_confirm(
                client,
                mcp,
                "read_dtcs",
                {"target_id": target_id, "rationale": f"Read {mod_key} DTCs"},
                allow_session=(idx == 0),
            )
            assert read_res["approved"] is True
            assert len(read_res["dtcs"]) == 1, f"Expected 1 DTC for {target_id}: {read_res!r}"

            clear_res = _call_diag_tool_with_confirm(
                client,
                mcp,
                "clear_dtcs",
                {"target_id": target_id, "rationale": f"Clear {mod_key} DTCs"},
                allow_session=False,
            )
            assert clear_res["approved"] is True
            assert clear_res["cleared"] is True

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            stats = ctrl.get_stats()
        for mod_key, _target_id, _dtc_code, _expected_prefix in module_cases:
            assert stats["module_dtc_counts"][mod_key] == 0
    finally:
        server.stop()


def test_vq_events_exits_virtuals_aliases_and_road_dyno_presets(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=25.0, cal_id="JK08A")
    server.start()
    try:
        session, mcp = _connect_live_virtual_can(studio_launcher, vq_plugin_dir, server)
        client = session.client
        client.set_window_size(1440, 900, x=0, y=0)
        _wait_for_live_values(mcp, {"selected_map": (1.0, 0.01)}, timeout=10.0)

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command("set_vq_state", selected_map=2)
            _wait_for_event(mcp, kind="MAP", expected_label="MAP 1 to MAP 2")
            ctrl.command("set_vq_state", selected_map=1)
            _wait_for_event(mcp, kind="MAP", expected_label="MAP 2 to MAP 1")

            ctrl.command(
                "set_vq_state",
                knock_count=3,
                knock_retard_deg=-4.5,
                knock_high_det=True,
            )
            _wait_for_event(mcp, kind="Knock", expected_label="Knock retard begins")
            ctrl.command(
                "set_vq_state",
                knock_count=0,
                knock_retard_deg=0.0,
                knock_high_det=False,
            )
            _wait_for_event(mcp, kind="Knock", expected_label="Knock retard ends")

            ctrl.command("set_vq_state", launch_phase=1)
            _wait_for_event(mcp, kind="Launch Control", expected_label="Launch Control active")
            ctrl.command("set_vq_state", launch_phase=2)
            _wait_for_event(mcp, kind="Launch Control", expected_label="Launch Control cooldown")
            ctrl.command("set_vq_state", launch_phase=0)
            _wait_for_event(mcp, kind="Launch Control", expected_label="Launch Control idle")

            ctrl.command("set_vq_state", afr_b1=13.5, afr_b2=14.5)

        _wait_for_live_values(
            mcp,
            {
                "measured_afr_b1": (13.5, 0.05),
                "measured_afr_b2": (14.5, 0.05),
                "fx:afr_delta": (-1.0, 0.08),
                "fx:maf_delta": (0.0, 0.05),
                "fx:stft_delta": (0.0, 0.05),
                "fx:cvtc_in_delta": (0.0, 0.05),
            },
            timeout=10.0,
        )
        virt_snap = _parse_mcp_json(
            mcp.call_tool("get_live_snapshot", {"channels": ["maf_b1", "maf_b2", "fx:maf_avg"]})
        )["values"]
        expected_maf_avg = (float(virt_snap["maf_b1"]) + float(virt_snap["maf_b2"])) / 2.0
        assert float(virt_snap["fx:maf_avg"]) == pytest.approx(expected_maf_avg, abs=0.02)

        ch_res = _parse_mcp_json(
            mcp.call_tool("list_channels", {"search": "maf_b1", "include_descriptions": True})
        )
        maf_b1_row = next(c for c in ch_res["channels"] if c["key"] == "maf_b1")
        assert maf_b1_row["alias"] == "mafb1"
        assert "Mass airflow" in str(maf_b1_row.get("description") or "")

        ign_res = _parse_mcp_json(
            mcp.call_tool("list_channels", {"search": "final_timing", "include_descriptions": True})
        )
        ign_row = next(c for c in ign_res["channels"] if c["key"] == "final_timing")
        assert str(ign_row["alias"]).startswith("ign")
        assert str(ign_row.get("description") or "").strip()

        # Road Dyno widget with VQ dyno presets (vq25hr_v36_5at and vq37vhr_370z_6mt).
        csv_path = tmp_path / "vq_wot_pull.csv"
        _write_wot_pull_csv(csv_path)
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {"action": "open", "path": str(csv_path), "paused": True, "seek_s": 2.0},
            )
        )
        dyno_id = _add_road_dyno_widget(client, "VQ Road Dyno")
        dyno_summary_loc = {"class_name": "QLabel", "within": {"ui_id": f"card.{dyno_id}.body"}}
        dyno_combo_loc = {"class_name": "QComboBox", "within": {"ui_id": f"card.{dyno_id}.body"}}

        _wait_until(
            lambda: "kW" in str(client.get_widget_info(dyno_summary_loc).get("text") or ""),
            timeout=10.0,
            description="Road Dyno computes initial pull peak metrics",
        )
        client.select_combo(dyno_combo_loc, data="vq25hr_v36_5at")
        client.process_events(rounds=4, delay_ms=150)
        v36_text = str(client.get_widget_info(dyno_summary_loc).get("text") or "")
        assert "kW" in v36_text and "Nm" in v36_text and "Peak: --" not in v36_text

        client.select_combo(dyno_combo_loc, data="vq37vhr_370z_6mt")
        client.process_events(rounds=4, delay_ms=150)
        z34_text = str(client.get_widget_info(dyno_summary_loc).get("text") or "")
        assert "kW" in z34_text and "Nm" in z34_text and "Peak: --" not in z34_text
        assert z34_text != v36_text
    finally:
        server.stop()


def test_vq_mcp_kb_proxy_deep_cross_platform(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "empty_no_vq_repo"
    empty_dir.mkdir()

    # 1. Standalone mode without NULZ_VQ_REPO_ROOT -> 0 extra MCP servers, prompt still registered.
    standalone = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        settings_overrides={"agent": {"repo_root": str(empty_dir)}},
    )
    standalone_info = standalone.client.get_plugin_host_info()
    assert standalone_info["mcp_extra_servers"] == {}
    assert any("VQ" in str(frag) for frag in standalone_info["mcp_prompt_fragments"])
    standalone.stop(force=True)

    # 2. Configured via agent_settings.repo_root (no NULZ_VQ_REPO_ROOT env var), cross-platform.
    stub_repo = tmp_path / "vq_stub_repo"
    (stub_repo / "tools" / "kb").mkdir(parents=True)
    (stub_repo / "tools" / "consult_kb.py").write_text(
        "import sys\nprint('CONSULT_STUB:', ' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    if sys.platform != "win32":
        kb_bin = stub_repo / ".venv" / "bin" / "kb"
        kb_bin.parent.mkdir(parents=True)
        kb_bin.write_text("#!/bin/sh\nprintf 'KB_STUB: %s\\n' \"$*\"\n", encoding="utf-8")
        kb_bin.chmod(0o755)

    configured = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        settings_overrides={"agent": {"repo_root": str(stub_repo)}},
    )
    cfg_client = configured.client
    cfg_info = cfg_client.get_plugin_host_info()
    assert set(cfg_info["mcp_extra_servers"]["vq_kb"]) == _EXPECTED_KB_TOOLS
    assert set(cfg_info["mcp_extra_servers"]["vq_consult"]) == _EXPECTED_CONSULT_TOOLS

    dtc_resp = cfg_client.invoke_plugin_mcp_tool(
        "vq_consult",
        "consult_dtc",
        {"query": "P0300"},
        timeout=30.0,
    )
    dtc_out = _parse_mcp_json(dtc_resp["response"]["result"])
    assert dtc_out["ok"] is True
    assert "dtc P0300 --family 1" in dtc_out["output"]

    did_resp = cfg_client.invoke_plugin_mcp_tool(
        "vq_consult",
        "consult_did",
        {"query": "0x1101", "family": 2},
        timeout=30.0,
    )
    did_out = _parse_mcp_json(did_resp["response"]["result"])
    assert did_out["ok"] is True
    assert "did 0x1101 --family 2" in did_out["output"]

    veh_resp = cfg_client.invoke_plugin_mcp_tool(
        "vq_consult",
        "consult_vehicle",
        {"query": "VQ25HR"},
        timeout=30.0,
    )
    veh_out = _parse_mcp_json(veh_resp["response"]["result"])
    assert veh_out["ok"] is True
    assert "vehicle VQ25HR" in veh_out["output"]

    if sys.platform != "win32":
        kb_show_resp = cfg_client.invoke_plugin_mcp_tool(
            "vq_kb",
            "kb_show",
            {"target": "maf_sensor"},
            timeout=15.0,
        )
        kb_show_out = _parse_mcp_json(kb_show_resp["response"]["result"])
        assert kb_show_out["ok"] is True
        assert "show maf_sensor" in kb_show_out["output"]
    configured.stop(force=True)

    # 3. Direct cross-platform runner checks (works identically on Windows, macOS, and Linux).
    if studio_bin is None:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _MCP_PROXY_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(stub_repo)],
            timeout=60.0,
        )
        assert set(probe["kb_tool_names"]) == _EXPECTED_KB_TOOLS
        assert probe["all_kb_read_only"] is True
        assert probe["apply_allowed"] is False
        assert probe["kb_apply_is_error"] is True
        assert probe["consult_vehicle_empty_error"] is True
        assert probe["timeout_resp"]["isError"] is True
        timeout_text = probe["timeout_resp"]["content"][0]["text"]
        assert "timed out" in timeout_text.lower()
        assert probe["call_count"] == 12
        for key in ("kb_brief", "kb_show", "kb_find", "kb_path", "kb_gaps", "kb_suggest"):
            assert not probe[key]["isError"]
            parsed = json.loads(probe[key]["content"][0]["text"])
            assert parsed["ok"] is True
            assert math.isfinite(float(len(parsed["output"])))
        for sub, res in probe["consult_results"].items():
            assert not res["isError"], f"consult_{sub} failed: {res!r}"
            parsed = json.loads(res["content"][0]["text"])
            assert parsed["ok"] is True
