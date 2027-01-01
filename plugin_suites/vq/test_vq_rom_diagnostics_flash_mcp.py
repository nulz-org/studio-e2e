"""E2E tests for VQ ROM defs, editing, SH705x checksums, diagnostics, flashers, and MCP KB."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    CAL_END,
    CAL_START,
    MPC555_ROM_SIZE,
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
    verify_tcm_mpc555_checksums,
    verify_vq_rom_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_DIR = _ECU_PACK_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

_JK08A_2D_TABLE_ID = "0x08FDC:Accelerator Pedal High-State Hysteresis"
_JK08A_2D_ADDR = 0x08FDC
_JK08A_3D_TABLE_ID = "0x0B43A:Intake CVTC Target - Main"
_JK08A_3D_ADDR = 0x0B43A
_JK08A_FLOW_QTY_TABLE_ID = "0x0A29A:Fuel Compensation - Main"
_JK08A_FLOW_POT_TABLE_ID = "0x0E98E:Requested Torque Conversion by QH0"

_JK08A_EXPECTED_CHECKSUM_KEYS: frozenset[str] = frozenset(
    {
        "sum16_a",
        "sum16_b",
        "runtime_a_sum",
        "runtime_a_xor",
        "runtime_b_sum",
        "runtime_b_xor",
    }
)
_ME3B_EXPECTED_CHECKSUM_KEYS: frozenset[str] = _JK08A_EXPECTED_CHECKSUM_KEYS | frozenset(
    {"boot_sum16", "vector_sum16"}
)
_EXPECTED_QH0_AXIS_RULES: tuple[str, ...] = (
    "nulz.vq.qh0_flow_qty_pct",
    "nulz.vq.qh0_flow_qty_raw",
    "nulz.vq.qh0_flow_pot_pct",
    "nulz.vq.qh0_flow_pot_raw",
)
_EXPECTED_DIAG_TARGETS: tuple[str, ...] = (
    "nissan.vq.ecm",
    "nissan.vq.tcm_can",
    "nissan.vq.awd",
    "nissan.vq.abs",
    "nissan.vq.meter",
    "nissan.vq.bcm",
    "nissan.vq.ipdm",
    "nissan.vq.tcm_kline",
    "nissan.vq.awd_kline",
    "nissan.vq.abs_kline",
    "nissan.vq.4was_main",
    "nissan.vq.4was_front",
    "nissan.vq.eps",
)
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

_RESULT_MARKER = "__NULZ_VQ_E2E_JSON__:"

_FLASHERS_PROBE_SCRIPT = r"""
import hashlib, json, sys, time
from pathlib import Path
from nulz.flashing.engine import FlashStateMachine
from nulz.flashing.types import FlashPolicy, expected_confirmation_token
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
stock_path = Path(sys.argv[4])
mod_path = Path(sys.argv[5])
patch_addr = int(sys.argv[6])
readback_path = Path(sys.argv[7])
tcm_dump_path = Path(sys.argv[8])
backup_dir = Path(sys.argv[9])
backup_dir.mkdir(parents=True, exist_ok=True)

stock_rom = stock_path.read_bytes()
mod_rom = mod_path.read_bytes()

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
ecu_rec = load_dir_plugin(
    host,
    ecu_pack_dir,
    disabled=frozenset(),
    enabled=frozenset({"nulz.e2e.ecu_pack"}),
)
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"

rom_paths = host.bundled_rom_definition_paths()
assert rom_paths, "nulz.vq registered no bundled ROM definition paths"
pack = load_definition_pack(rom_paths[0])
jk_def = pack.match_image(mod_rom)
assert jk_def is not None, "Bundled ROM definition pack failed to match JK08A image"

can_prov = host.transports.get("e2e-virtual-can")
kline_prov = host.transports.get("e2e-virtual-kline")
hitachi = host.flash_providers.get("hitachi.can_native")
tcm = host.flash_providers.get("nissan.tcm.re5r05a_mpc555")

can_cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)
kline_cfg = TransportConfig(
    provider_id="e2e-virtual-kline",
    interface="kline",
    channel=addr,
    bitrate=10400,
    listen_only=False,
)
policy = FlashPolicy(
    read_only=False,
    dry_run=False,
    allow_unqualified_write=True,
    require_checksum=True,
    require_rom_id_match=True,
    require_size_match=True,
    require_readback_backup=True,
    verify_after_write=True,
    require_confirmation_token=True,
    min_battery_voltage=11.8,
    backup_dir=backup_dir,
)
machine = FlashStateMachine(checksum_registry=host.checksums)


def _outcome_summary(outcome):
    pf = outcome.preflight
    return {
        "ok": bool(outcome.ok),
        "state": str(outcome.state),
        "bytes_transferred": int(outcome.bytes_transferred),
        "ecu_corrupted_possible": bool(outcome.ecu_corrupted_possible),
        "detail": str(outcome.detail),
        "error": str(outcome.error),
        "preflight_passed": None if pf is None else bool(pf.passed),
        "blocking_codes": [] if pf is None else [c.code for c in pf.blocking_failures],
    }


with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(can_cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    ident = hitachi.identify_ecu(can_conn)
    confirm_token = expected_confirmation_token(
        ident.display_id, hashlib.sha256(mod_rom).hexdigest()
    )

    unconfirmed = machine.write_rom(
        hitachi,
        can_conn,
        mod_rom,
        rom_definition=jk_def,
        policy=policy,
        confirmed=False,
        reference_image=stock_rom,
    )

    ctrl.command("set_vbat", voltage=10.2)
    low_vbat_res = machine.write_rom(
        hitachi,
        can_conn,
        mod_rom,
        rom_definition=jk_def,
        policy=policy,
        confirmed=True,
        confirm_token=confirm_token,
        reference_image=stock_rom,
    )

    ctrl.command("set_vbat", voltage=13.4)
    ctrl.command("set_vq_state", rpm=1500.0)
    rpm_guard_res = machine.write_rom(
        hitachi,
        can_conn,
        mod_rom,
        rom_definition=jk_def,
        policy=policy,
        confirmed=True,
        confirm_token=confirm_token,
        mode="block",
        reference_image=stock_rom,
    )

    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    write_t0 = time.monotonic()
    write_res = machine.write_rom(
        hitachi,
        can_conn,
        mod_rom,
        rom_definition=jk_def,
        policy=policy,
        confirmed=True,
        confirm_token=confirm_token,
        mode="block",
        reference_image=stock_rom,
    )
    write_s = round(time.monotonic() - write_t0, 3)

    slice_resp = ctrl.command("read_flash_slice", addr=patch_addr, size=16)

    read_t0 = time.monotonic()
    read_res = machine.read_rom(hitachi, can_conn, output_path=readback_path)
    read_s = round(time.monotonic() - read_t0, 3)

tcm_caps = tcm.capabilities()
tcm_read_baud_options = [int(baud) for _label, baud in tcm.read_baud_options()]
tcm_rejected_read_bauds = []
tcm_rejected_write_bauds = []
for bad_baud in (57_600, 115_200):
    try:
        tcm.set_read_baudrate(bad_baud)
    except ValueError:
        tcm_rejected_read_bauds.append(bad_baud)
    try:
        tcm.set_write_baudrate(bad_baud)
    except ValueError:
        tcm_rejected_write_bauds.append(bad_baud)

with kline_prov.open(kline_cfg) as kline_conn:
    tcm_ident = tcm.identify_ecu(kline_conn)
    tcm_t0 = time.monotonic()
    tcm_read_res = machine.read_rom(tcm, kline_conn, output_path=tcm_dump_path)
    tcm_read_s = round(time.monotonic() - tcm_t0, 3)
    tcm_sram_bytes = tcm.read_sram(kline_conn)

    tcm_dump_bytes = tcm_dump_path.read_bytes()
    tcm_matched_def = pack.match_image(tcm_dump_bytes)
    tcm_confirm_token = expected_confirmation_token(
        tcm_ident.display_id, hashlib.sha256(tcm_dump_bytes).hexdigest()
    )
    tcm_default_policy = FlashPolicy(
        read_only=False,
        dry_run=False,
        allow_unqualified_write=False,
        require_checksum=True,
        require_rom_id_match=True,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=False,
        require_confirmation_token=True,
        min_battery_voltage=11.8,
    )
    tcm_write_unqualified = machine.write_rom(
        tcm,
        kline_conn,
        tcm_dump_bytes,
        rom_definition=tcm_matched_def,
        policy=tcm_default_policy,
        confirmed=True,
        confirm_token=tcm_confirm_token,
    )
    tcm_write_bad_img = machine.write_rom(
        tcm,
        kline_conn,
        b"\xff" * 0x70000,
        policy=policy,
        confirmed=True,
    )

tcm_cs_report = tcm.verify_image_checksums(tcm_dump_bytes)

payload = {
    "hitachi_ident": {
        "ecu_id": ident.ecu_id,
        "rom_id": ident.rom_id,
        "mcu": ident.mcu,
        "rom_size": ident.rom_size,
        "protocol": ident.protocol,
        "in_bootloader": ident.in_bootloader,
        "extra": dict(ident.extra),
    },
    "unconfirmed": _outcome_summary(unconfirmed),
    "low_vbat": _outcome_summary(low_vbat_res),
    "rpm_guard": _outcome_summary(rpm_guard_res),
    "write": {**_outcome_summary(write_res), "elapsed_s": write_s},
    "flash_slice_hex": slice_resp["data_hex"],
    "hitachi_read": {**_outcome_summary(read_res), "elapsed_s": read_s},
    "tcm_caps": {
        "supports_read": tcm_caps.supports_read,
        "supports_verify": tcm_caps.supports_verify,
        "supports_write": tcm_caps.supports_write,
        "supports_block_write": tcm_caps.supports_block_write,
        "supports_recovery": tcm_caps.supports_recovery,
        "supports_reboot": tcm_caps.supports_reboot,
        "self_verifying_write": tcm_caps.self_verifying_write,
        "write_hardware_qualified": tcm_caps.write_hardware_qualified,
        "read_only_default": tcm_caps.read_only_default,
        "block_size": int(tcm_caps.block_size),
        "erase_blocks": [[int(s), int(e)] for s, e in tcm_caps.erase_blocks],
        "protected_prefix_bytes": int(tcm_caps.protected_prefix_bytes),
        "cal_region_range": (
            list(tcm_caps.cal_region_range) if tcm_caps.cal_region_range is not None else None
        ),
    },
    "tcm_read_baud_options": tcm_read_baud_options,
    "tcm_rejected_read_bauds": tcm_rejected_read_bauds,
    "tcm_rejected_write_bauds": tcm_rejected_write_bauds,
    "tcm_ident": {
        "ecu_id": tcm_ident.ecu_id,
        "rom_id": tcm_ident.rom_id,
        "mcu": tcm_ident.mcu,
        "rom_size": tcm_ident.rom_size,
        "extra": dict(tcm_ident.extra),
    },
    "tcm_write_unqualified": _outcome_summary(tcm_write_unqualified),
    "tcm_write_bad_img": _outcome_summary(tcm_write_bad_img),
    "tcm_read": {**_outcome_summary(tcm_read_res), "elapsed_s": tcm_read_s},
    "tcm_sram_len": len(tcm_sram_bytes),
    "tcm_plugin_cs": {
        "valid": bool(tcm_cs_report.valid),
        "provider_id": str(tcm_cs_report.provider_id),
        "domain_count": len(tcm_cs_report.domains),
    },
    "tcm_matched_xmlid": None if tcm_matched_def is None else str(tcm_matched_def.rom_id.xmlid),
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


_TCM_KLINE_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import ProtocolError, TransportConfig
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
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
ecu_rec = load_dir_plugin(
    host,
    ecu_pack_dir,
    disabled=frozenset(),
    enabled=frozenset({"nulz.e2e.ecu_pack"}),
)
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"

kline_prov = host.transports.get("e2e-virtual-kline")
tcm_proto = host.protocols.get("nissan-tcm-kline")
diag_ext = next(
    (p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics"),
    None,
)
svc_prov = host.service_actions.get("nulz.vq.service_actions")
assert tcm_proto is not None and diag_ext is not None and svc_prov is not None

kline_cfg = TransportConfig(
    provider_id="e2e-virtual-kline",
    interface="kline",
    channel=addr,
    bitrate=10400,
    listen_only=False,
)

# 1. ServiceActionProvider contract: 20 total actions (+2 RE5R05A TCM K-Line actions).
all_actions = svc_prov.actions()
tcm_action_ids = sorted(
    a.action_id for a in all_actions if a.target_id == "nissan.vq.tcm_kline"
)
tcm_target_spec = next(
    t for t in diag_ext.diagnostic_targets() if t.target_id == "nissan.vq.tcm_kline"
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, kline_prov.open(kline_cfg) as conn:
    # Seed realistic live TCM telemetry (3rd gear ~1.529 -> 0x111C=98, 0x1124 wraps around 1.280:
    # raw=50 -> 0.250 + 1.280 = 1.530 unwrapped; 0x1305 silicon b5=ACC_SIGNAL, b0=CLSD_THL_POS).
    ctrl.command(
        "set_tcm_kline_state",
        clear_logs=True,
        allow_0xa2=True,
        allow_0xac=True,
        allow_0x2c=True,
        allow_0x12=True,
        dids={
            "0x1101": "3C",  # 60 km/h
            "0x1102": "3C",  # 60 km/h
            "0x1103": "32",  # 1600 RPM
            "0x1104": "40",  # 2048 RPM
            "0x1107": "46",  # 2240 RPM
            "0x110B": "7C",  # 84 C
            "0x110C": "7A",  # 82 C
            "0x110F": "AE",  # 13.92 V
            "0x111C": "62",  # 98/64 = 1.53125
            "0x1124": "32",  # 50 * 0.005 + 1.280 = 1.530
            "0x113C": "3C",  # 60 km/h
            "0x1304": "00",  # BRAKE_SW=0
            "0x1305": "21",  # ACC_SIGNAL=1 (b5), CLSD_THL_POS=1 (b0)
            "0x1306": "40",  # CLSD_THL_POS=1, W/O_THL_POS=0
            "0x130A": "84",  # P/N
            "0x130B": "03",  # 3rd gear
            "0x130D": "03",  # next 3rd gear
        },
        freeze_frame={
            "dtc_raw": 0x1757,
            "vss_kmh": 48.0,
            "input_rpm": 1600.0,
            "engine_rpm": 2048.0,
            "accel_eighths": 4.0,
            "gear_ratio": 1.5,
            "atf_temp_1_c": 82.0,
            "atf_temp_2_c": 80.0,
            "tc_slip_rpm": -20.0,
            "atf_pres_sw_raw": 0x05,
        },
    )
    ctrl.set_dtcs(tcm_kline_dtcs=[[0x1757, 0x60]])

    sess = tcm_proto.create_session(conn)
    sess.open()
    try:
        avail_params = sess.available_parameters()
        chan_defs = sess.channel_defs()
        default_keys = sess.default_poll_keys()
        has_blob_lids = any(p.param_id.startswith("21_") for p in avail_params)
        chan_defs_has_blob_lids = any(p.param_id.startswith("21_") for p in chan_defs)

        # 2. SID 0x1A Nissan + Bosch identification (and verify bare 21 83 is never transmitted).
        ctrl.command("set_tcm_kline_state", clear_logs=True)
        ecu_info = sess.read_ecu_info()
        ecu_info_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]

        # 3. SID 0x3E TesterPresent keepalive.
        ctrl.command("set_tcm_kline_state", clear_logs=True)
        sess.tester_present()
        tp_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]

        # 4. Bare 3B SID 0x22 & 2B SID 0x21 support bitmap discovery.
        caps_snap = sess.discover_capabilities()
        discovered_params = sess.discover_parameters()

        # 5. Fast-poll via SID 0xAC 0x81 + 21 81 04 01.
        ctrl.command("set_tcm_kline_state", clear_logs=True)
        sample_ac = sess.poll_once()
        ac_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]

        # 6. SID 0xA2 0x00 DTCs + SID 0x12 freeze-frame + fallback to SID 0x22 on NRC 0x11.
        dprov = diag_ext.create_provider(sess)
        assert dprov is not None
        ctrl.command("set_tcm_kline_state", clear_logs=True)
        dtcs_a2 = dprov.read_dtcs()
        a2_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]

        ctrl.command("set_tcm_kline_state", clear_logs=True)
        ff_sid12 = dprov.read_freeze_frame()
        ff12_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]

        ctrl.command("set_tcm_kline_state", clear_logs=True, allow_0x12=False)
        ff_sid22 = dprov.read_freeze_frame()
        ff22_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
        ctrl.command("set_tcm_kline_state", allow_0x12=True)

        # 7. Preflight-guarded SID 0x14 clear_dtcs: refuse in R + throttle, allow in P/N.
        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            dids={"0x130A": "8C", "0x1306": "80"},
        )
        clear_refused_msg = ""
        try:
            sess.clear_dtcs()
        except ProtocolError as exc:
            clear_refused_msg = str(exc)
        refused_stats = ctrl.get_stats()

        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            dids={"0x130A": "84", "0x1306": "40"},
        )
        clear_ok = sess.clear_dtcs()
        clear_ok_stats = ctrl.get_stats()

        # 8. Live K-Line check_preconditions() (5 blocking results) + Level 11 & Level 12 resets.
        pre_unmet = svc_prov.check_preconditions(sess, "nissan.vq.tcm.ws.adaptation_reset")

        # Set KOEO stationary + R + throttle depressed + brake released -> Level 11 passes.
        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            dids={
                "0x1101": "00",
                "0x1102": "00",
                "0x1103": "00",
                "0x1104": "00",
                "0x1107": "00",
                "0x113C": "00",
                "0x130A": "8C",
                "0x1306": "80",
                "0x1304": "00",
            },
        )
        pre_l11_ok = svc_prov.check_preconditions(sess, "nissan.vq.tcm.ws.adaptation_reset")
        pre_l12_brake_fail = svc_prov.check_preconditions(sess, "nissan.vq.tcm.ws.factory_init")
        ctrl.command("set_tcm_kline_state", clear_logs=True)
        res_l11 = svc_prov.start_action(
            sess, "nissan.vq.tcm.ws.adaptation_reset", {}, confirmed=True
        )
        l11_stats = ctrl.get_stats()
        l11_levels = l11_stats["tcm_kline_sid14_levels"]
        l11_pdus = l11_stats["tcm_kline_pdu_log"]

        # Depress brake (BRAKE_SW=1) -> Level 12 passes, Level 11 fails brake check.
        ctrl.command("set_tcm_kline_state", clear_logs=True, dids={"0x1304": "08"})
        pre_l12_ok = svc_prov.check_preconditions(sess, "nissan.vq.tcm.ws.factory_init")
        pre_l11_brake_fail = svc_prov.check_preconditions(
            sess, "nissan.vq.tcm.ws.adaptation_reset"
        )
        res_l12 = svc_prov.start_action(sess, "nissan.vq.tcm.ws.factory_init", {}, confirmed=True)
        l12_levels = ctrl.get_stats()["tcm_kline_sid14_levels"]
    finally:
        sess.close()

    # 9. Fresh session with 0xAC NRC 0x11 (without read_ecu_info) degrades cleanly to SID 0x22.
    ctrl.command(
        "set_tcm_kline_state",
        clear_logs=True,
        allow_0xac=False,
        dids={"0x110B": "7C", "0x111C": "62", "0x1124": "32"},
    )
    sess_fallback = tcm_proto.create_session(conn)
    sess_fallback.open()
    try:
        sample_22 = sess_fallback.poll_once()
        fb22_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
    finally:
        sess_fallback.close()

    # 10. Explicit Bosch SID 0x2C + 21 F0 fast-poll mode.
    ctrl.command("set_tcm_kline_state", clear_logs=True, allow_0xac=True, allow_0x2c=True)
    sess_2c = tcm_proto.create_session(conn, fast_poll_mode="0x2c")
    sess_2c.open()
    try:
        sample_2c = sess_2c.poll_once()
        p2c_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
    finally:
        sess_2c.close()

def _ser_pre(items):
    return [
        {"id": r.precondition_id, "passed": bool(r.passed), "blocking": bool(r.blocking)}
        for r in items
    ]

payload = {
    "proto_caps": {
        "live_polling": bool(tcm_proto.capabilities.live_polling),
        "fast_poll": bool(tcm_proto.capabilities.fast_poll),
        "read_dtc": bool(tcm_proto.capabilities.read_dtc),
        "clear_dtc": bool(tcm_proto.capabilities.clear_dtc),
        "read_ecu_info": bool(tcm_proto.capabilities.read_ecu_info),
        "read_memory": bool(tcm_proto.capabilities.read_memory),
        "work_support": bool(tcm_proto.capabilities.work_support),
    },
    "target_supports_freeze_frame": bool(tcm_target_spec.supports_freeze_frame),
    "target_supports_live_polling": bool(
        getattr(tcm_target_spec, "supports_live_polling", False)
    ),
    "total_service_actions": len(all_actions),
    "tcm_action_ids": tcm_action_ids,
    "available_param_count": len(avail_params),
    "channel_def_count": len(chan_defs),
    "discovered_param_count": len(discovered_params),
    "has_blob_lids": has_blob_lids,
    "chan_defs_has_blob_lids": chan_defs_has_blob_lids,
    "default_poll_keys": list(default_keys),
    "supported_did_count": len(caps_snap.supported_dids),
    "supported_lid_count": len(caps_snap.supported_lids),
    "ecu_info": {
        "part_number": ecu_info.part_number,
        "cal_id": ecu_info.cal_id,
        "extra": dict(ecu_info.extra),
    },
    "ecu_info_pdus": ecu_info_pdus,
    "tp_pdus": tp_pdus,
    "sample_ac": dict(sample_ac.values),
    "ac_pdus": ac_pdus,
    "sample_22": dict(sample_22.values),
    "fb22_pdus": fb22_pdus,
    "sample_2c": dict(sample_2c.values),
    "p2c_pdus": p2c_pdus,
    "dtcs_a2": [
        {"code": d.code, "status_byte": d.status_byte} for d in dtcs_a2
    ],
    "a2_pdus": a2_pdus,
    "ff_sid12": {
        "dtc_code": ff_sid12.dtc_code,
        "fields": {f.name: f.value for f in ff_sid12.fields},
    },
    "ff12_pdus": ff12_pdus,
    "ff_sid22": {
        "dtc_code": ff_sid22.dtc_code,
        "fields": {f.name: f.value for f in ff_sid22.fields},
    },
    "ff22_pdus": ff22_pdus,
    "clear_refused_msg": clear_refused_msg,
    "refused_sid14_levels": refused_stats["tcm_kline_sid14_levels"],
    "clear_ok": bool(clear_ok),
    "clear_ok_levels": clear_ok_stats["tcm_kline_sid14_levels"],
    "clear_ok_pdus": clear_ok_stats["tcm_kline_pdu_log"],
    "pre_unmet": _ser_pre(pre_unmet),
    "pre_l11_ok": _ser_pre(pre_l11_ok),
    "pre_l12_brake_fail": _ser_pre(pre_l12_brake_fail),
    "res_l11": {"status": res_l11.status, "values": dict(res_l11.values)},
    "l11_levels": l11_levels,
    "l11_pdus": l11_pdus,
    "pre_l12_ok": _ser_pre(pre_l12_ok),
    "pre_l11_brake_fail": _ser_pre(pre_l11_brake_fail),
    "res_l12": {"status": res_l12.status, "values": dict(res_l12.values)},
    "l12_levels": l12_levels,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


@pytest.fixture
def _vq_ecu() -> Iterator[VirtualHitachiServer]:
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        cal_id="JK08A",
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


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


def _virtual_kline_settings(addr: str) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-kline",
            "interface": "kline",
            "channel": addr,
            "bitrate": 10400,
            "listen_only": False,
        }
    }


def _call_diag_tool_with_confirm(
    client: BridgeClient,
    mcp: McpHttpClient,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    allow_session: bool,
) -> dict[str, Any]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(mcp.call_tool, tool_name, arguments)
        client.wait_for_modal(ui_id="dialog.can_confirm", timeout=15.0)
        btn_id = (
            "dialog.can_confirm.approve_session_btn"
            if allow_session
            else "dialog.can_confirm.approve_once_btn"
        )
        assert client.get_widget_info({"ui_id": btn_id}).get("enabled") is True
        client.click({"ui_id": btn_id})
        client.wait_for_no_modal(timeout=15.0)
        return _parse_mcp_json(future.result(timeout=20.0))


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    args: list[str],
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    env = {key: val for key, val in os.environ.items() if not key.upper().startswith("NULZ_")}
    env["PYTHONUNBUFFERED"] = "1"
    existing_py = env.get("PYTHONPATH", "")
    existing_parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    py_parts = list(dict.fromkeys([str(studio_dir), str(REPO_ROOT), *existing_parts]))
    env["PYTHONPATH"] = os.pathsep.join(py_parts)
    proc = subprocess.run(
        [str(studio_python), "-c", script, *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}).\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_RESULT_MARKER):
            parsed = json.loads(line[len(_RESULT_MARKER) :])
            assert isinstance(parsed, dict)
            return parsed
    raise AssertionError(f"Missing {_RESULT_MARKER} line in stdout:\n{proc.stdout}\n{proc.stderr}")


def test_vq_rom_defs_editing_checksums_and_axis_bindings(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    jk08a_bytes = build_vq_synthetic_rom("JK08A")
    me3b_bytes = build_vq_synthetic_rom("1ME3B")
    assert len(jk08a_bytes) == SH7058_ROM_SIZE
    assert len(me3b_bytes) == SH7059_ROM_SIZE

    jk08a_path = tmp_path / "jk08a.bin"
    me3b_path = tmp_path / "1me3b.bin"
    export_path = tmp_path / "jk08a_edited.bin"
    jk08a_path.write_bytes(jk08a_bytes)
    me3b_path.write_bytes(me3b_bytes)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    host_info = client.get_plugin_host_info()
    axis_rules = set(host_info["registries"]["axis_bindings"])
    assert set(_EXPECTED_QH0_AXIS_RULES) <= axis_rules

    open_res = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk08a_path)})
    )
    assert open_res["rom_id"] == "JK08A"

    info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info["loaded"] is True
    assert info["xmlid"] == "JK08A"
    cs = info["checksums"]
    assert isinstance(cs, dict)
    assert cs["all_ok"] is True
    assert cs["layout_key"] == "sh7058_7mfkavn86"
    domain_map = {str(d["key"]): bool(d["ok"]) for d in cs["domains"]}
    assert set(domain_map) >= _JK08A_EXPECTED_CHECKSUM_KEYS
    assert all(domain_map.values())

    rev0 = int(info["revision"])
    edit_2d = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _JK08A_2D_TABLE_ID,
                "op": "set_cells",
                "expected_revision": rev0,
                "rationale": "E2E VQ 2D edit",
                "updates": [{"row": 0, "col": 0, "value": 850}],
            },
        )
    )
    rev1 = int(edit_2d["revision"])
    assert rev1 > rev0

    edit_3d = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _JK08A_3D_TABLE_ID,
                "op": "set_cells",
                "expected_revision": rev1,
                "rationale": "E2E VQ 3D edit",
                "updates": [{"row": 0, "col": 0, "value": 5.0}],
            },
        )
    )
    assert int(edit_3d["revision"]) > rev1

    export_res = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(export_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E VQ SH7058 checksum export",
            },
        )
    )
    assert export_res["exported"] is True
    assert export_res["checksums_recalculated"] is True
    assert export_res["checksums"]["valid"] is True

    exported = export_path.read_bytes()
    assert len(exported) == SH7058_ROM_SIZE
    assert exported[_JK08A_2D_ADDR : _JK08A_2D_ADDR + 2] == struct.pack(">H", 850)
    assert (
        exported[_JK08A_2D_ADDR : _JK08A_2D_ADDR + 2]
        != jk08a_bytes[_JK08A_2D_ADDR : _JK08A_2D_ADDR + 2]
    )
    assert exported[_JK08A_3D_ADDR] == 138
    assert exported[_JK08A_3D_ADDR] != jk08a_bytes[_JK08A_3D_ADDR]

    jk_cs = verify_vq_rom_checksums(exported, "JK08A")
    assert jk_cs.valid is True, f"Exported JK08A checksums invalid: {jk_cs.mismatches!r}"
    assert {d.key for d in jk_cs.domains} == _JK08A_EXPECTED_CHECKSUM_KEYS

    flow_qty_corr = _parse_mcp_json(
        mcp.call_tool(
            "correlate_replay_with_rom_table",
            {"table_id": _JK08A_FLOW_QTY_TABLE_ID, "target_channels": ["rpm"]},
        )
    )
    assert flow_qty_corr["axes"]["x_channel"] == "alpha_n_flow"

    flow_pot_corr = _parse_mcp_json(
        mcp.call_tool(
            "correlate_replay_with_rom_table",
            {"table_id": _JK08A_FLOW_POT_TABLE_ID, "target_channels": ["rpm"]},
        )
    )
    assert flow_pot_corr["axes"]["x_channel"] == "request_flow"

    me3b_open = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(me3b_path)})
    )
    assert me3b_open["rom_id"] == "1ME3B"

    me3b_info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert me3b_info["loaded"] is True
    assert me3b_info["xmlid"] == "1ME3B"
    me3b_cs = me3b_info["checksums"]
    assert isinstance(me3b_cs, dict)
    assert me3b_cs["all_ok"] is True
    assert me3b_cs["layout_key"] == "sh7059_1me3b"
    me3b_domain_map = {str(d["key"]): bool(d["ok"]) for d in me3b_cs["domains"]}
    assert set(me3b_domain_map) >= _ME3B_EXPECTED_CHECKSUM_KEYS
    assert all(me3b_domain_map.values())


def test_vq_diagnostics_ecm_tcm_can_and_tcm_kline(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    _vq_ecu: VirtualHitachiServer,  # noqa: PT019
) -> None:
    with VirtualEcuControlClient(_vq_ecu.host, _vq_ecu.port) as ctrl:
        ctrl.set_dtcs(
            ecm_dtcs=[0x0300],
            tcm_can_dtcs=[0x1757],
            tcm_kline_dtcs=[0x1757],
            require_fb_for_clear=True,
        )

    addr = f"{_vq_ecu.host}:{_vq_ecu.port}"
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

    targets_payload = _parse_mcp_json(mcp.call_tool("list_diagnostic_targets"))
    target_ids = {str(item["target_id"]) for item in targets_payload["targets"]}
    assert set(_EXPECTED_DIAG_TARGETS) <= target_ids

    ecm_read = _call_diag_tool_with_confirm(
        client,
        mcp,
        "read_dtcs",
        {"target_id": "nissan.vq.ecm", "rationale": "Read ECM DTCs"},
        allow_session=True,
    )
    assert ecm_read["approved"] is True
    ecm_dtcs = ecm_read["dtcs"]
    p0300 = next((d for d in ecm_dtcs if d.get("code") == "P0300"), None)
    assert p0300 is not None, f"Expected P0300 on ECM: {ecm_read!r}"
    assert str(p0300.get("description") or "").strip()

    ecm_clear = _call_diag_tool_with_confirm(
        client,
        mcp,
        "clear_dtcs",
        {"target_id": "nissan.vq.ecm", "rationale": "Clear ECM DTCs via 10 FB fallback"},
        allow_session=False,
    )
    assert ecm_clear["approved"] is True
    assert ecm_clear["cleared"] is True

    ecm_after = _parse_mcp_json(
        mcp.call_tool(
            "read_dtcs",
            {"target_id": "nissan.vq.ecm", "rationale": "Confirm ECM DTCs cleared"},
        )
    )
    assert ecm_after["dtcs"] == []

    tcm_read = _call_diag_tool_with_confirm(
        client,
        mcp,
        "read_dtcs",
        {"target_id": "nissan.vq.tcm_can", "rationale": "Read TCM CAN DTCs"},
        allow_session=True,
    )
    assert tcm_read["approved"] is True
    p1757 = next((d for d in tcm_read["dtcs"] if d.get("code") == "P1757"), None)
    assert p1757 is not None, f"Expected P1757 on TCM CAN: {tcm_read!r}"
    assert "Front Brake Solenoid" in str(p1757.get("description") or "")

    tcm_clear = _call_diag_tool_with_confirm(
        client,
        mcp,
        "clear_dtcs",
        {"target_id": "nissan.vq.tcm_can", "rationale": "Clear TCM CAN DTCs"},
        allow_session=False,
    )
    assert tcm_clear["approved"] is True
    assert tcm_clear["cleared"] is True

    tcm_after = _parse_mcp_json(
        mcp.call_tool(
            "read_dtcs",
            {"target_id": "nissan.vq.tcm_can", "rationale": "Confirm TCM CAN DTCs cleared"},
        )
    )
    assert tcm_after["dtcs"] == []

    session.stop(force=True)

    kline_session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR, vq_plugin_dir),
        extra_enabled_plugins=(_ECU_PACK_ID, _VQ_PLUGIN_ID),
        extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
        settings_overrides=_virtual_kline_settings(addr),
    )
    kline_client = kline_session.client
    kline_mcp = kline_session.mcp_http()
    kline_mcp.initialize()

    kline_targets_payload = _parse_mcp_json(kline_mcp.call_tool("list_diagnostic_targets"))
    kline_target = next(
        (
            item
            for item in kline_targets_payload["targets"]
            if item.get("target_id") == "nissan.vq.tcm_kline"
        ),
        None,
    )
    assert kline_target is not None, f"Missing nissan.vq.tcm_kline: {kline_targets_payload!r}"
    assert kline_target["compatible"] is True
    assert kline_target["supports_freeze_frame"] is True

    with VirtualEcuControlClient(_vq_ecu.host, _vq_ecu.port) as ctrl:
        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            freeze_frame={
                "dtc_raw": 0x1757,
                "vss_kmh": 52.0,
                "input_rpm": 1600.0,
                "engine_rpm": 2048.0,
                "accel_eighths": 4.0,
                "gear_ratio": 1.5,
                "atf_temp_1_c": 84.0,
                "atf_temp_2_c": 82.0,
                "tc_slip_rpm": -16.0,
                "atf_pres_sw_raw": 0x05,
            },
        )

    kline_read = _call_diag_tool_with_confirm(
        kline_client,
        kline_mcp,
        "read_dtcs",
        {"target_id": "nissan.vq.tcm_kline", "rationale": "Read TCM K-Line DTCs"},
        allow_session=False,
    )
    assert kline_read["approved"] is True
    assert kline_read["protocol_id"] == "nissan-tcm-kline"
    assert any(d.get("code") == "P1757" for d in kline_read["dtcs"])

    kline_ff = _call_diag_tool_with_confirm(
        kline_client,
        kline_mcp,
        "read_freeze_frame",
        {"target_id": "nissan.vq.tcm_kline", "rationale": "Read TCM K-Line freeze frame"},
        allow_session=False,
    )
    assert kline_ff["approved"] is True
    assert kline_ff["protocol_id"] == "nissan-tcm-kline"
    assert kline_ff["dtc_code"] == "P1757"
    ff_by_name = {f["name"]: f["value"] for f in kline_ff["fields"]}
    assert ff_by_name["Vehicle Speed"] == pytest.approx(52.0, abs=0.5)
    assert ff_by_name["ATF Temp 1"] == pytest.approx(84.0, abs=0.5)

    kline_clear = _call_diag_tool_with_confirm(
        kline_client,
        kline_mcp,
        "clear_dtcs",
        {"target_id": "nissan.vq.tcm_kline", "rationale": "Clear TCM K-Line DTCs"},
        allow_session=False,
    )
    assert kline_clear["approved"] is True
    assert kline_clear["cleared"] is True

    with VirtualEcuControlClient(_vq_ecu.host, _vq_ecu.port) as ctrl:
        kline_stats = ctrl.get_stats()
    assert "A200" in kline_stats["tcm_kline_pdu_log"]
    assert "22130A0401" in kline_stats["tcm_kline_pdu_log"]
    assert "2213060401" in kline_stats["tcm_kline_pdu_log"]
    assert kline_stats["tcm_kline_sid14_levels"][-1] == 2

    kline_after = _call_diag_tool_with_confirm(
        kline_client,
        kline_mcp,
        "read_dtcs",
        {"target_id": "nissan.vq.tcm_kline", "rationale": "Confirm TCM K-Line DTCs cleared"},
        allow_session=False,
    )
    assert kline_after["approved"] is True
    assert kline_after["dtcs"] == []


def test_vq_tcm_kline_ddl2_polling_freeze_frame_and_service_actions(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    _vq_ecu: VirtualHitachiServer,  # noqa: PT019
) -> None:
    if studio_bin is not None:
        pytest.skip("Direct NissanTcmKlineSession / ServiceActionProvider probe requires source")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    addr = f"{_vq_ecu.host}:{_vq_ecu.port}"
    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _TCM_KLINE_PROBE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
        timeout=90.0,
    )

    assert probe["proto_caps"] == {
        "live_polling": True,
        "fast_poll": True,
        "read_dtc": True,
        "clear_dtc": True,
        "read_ecu_info": True,
        "read_memory": True,
        "work_support": True,
    }
    assert probe["target_supports_freeze_frame"] is True
    assert probe["target_supports_live_polling"] is True
    assert probe["total_service_actions"] == 34
    assert probe["tcm_action_ids"] == [
        "nissan.vq.tcm.ws.adaptation_reset",
        "nissan.vq.tcm.ws.factory_init",
    ]
    assert probe["available_param_count"] == 96
    assert probe["channel_def_count"] == 96
    assert probe["discovered_param_count"] == 96
    assert probe["has_blob_lids"] is False
    assert probe["chan_defs_has_blob_lids"] is False
    assert len(probe["default_poll_keys"]) == 18
    assert probe["supported_did_count"] == 96
    assert probe["supported_lid_count"] == 12

    ecu_info = probe["ecu_info"]
    assert ecu_info["part_number"] == "JK04C"
    assert ecu_info["cal_id"] == "RX2339"
    assert ecu_info["extra"]["ddl2_id_80"] == "01 08"
    assert ecu_info["extra"]["bosch_cal_id"] == "149149C3333"
    assert ecu_info["extra"]["bosch_reprog_counter"] == "2"
    assert "2183" not in probe["ecu_info_pdus"]
    assert "3E" in probe["tp_pdus"]

    assert any(pdu.startswith("AC81") for pdu in probe["ac_pdus"])
    assert "21810401" in probe["ac_pdus"]
    assert len(probe["sample_ac"]) == 18
    assert probe["sample_ac"]["tcm:atf_temp_1"] == pytest.approx(84.0, abs=0.5)
    assert probe["sample_ac"]["tcm:target_gear_ratio"] == pytest.approx(1.53, abs=0.01)

    assert any(pdu.startswith("AC81") for pdu in probe["fb22_pdus"])
    assert any(pdu.startswith("22") and pdu.endswith("0401") for pdu in probe["fb22_pdus"])
    assert len(probe["sample_22"]) == 18
    assert probe["sample_22"]["tcm:atf_temp_1"] == pytest.approx(84.0, abs=0.5)
    assert probe["sample_22"]["tcm:target_gear_ratio"] == pytest.approx(1.53, abs=0.01)

    assert any(pdu.startswith("2CF0") for pdu in probe["p2c_pdus"])
    assert "21F0" in probe["p2c_pdus"]
    assert len(probe["sample_2c"]) == 18

    assert probe["a2_pdus"] == ["A200"]
    assert probe["dtcs_a2"] == [{"code": "P1757", "status_byte": None}]

    assert "12010401" in probe["ff12_pdus"]
    assert probe["ff_sid12"]["dtc_code"] == "P1757"
    assert probe["ff_sid12"]["fields"]["Vehicle Speed"] == pytest.approx(48.0, abs=0.5)
    assert probe["ff_sid12"]["fields"]["TC Slip Speed"] == pytest.approx(-20.0, abs=1.0)

    assert "12010401" in probe["ff22_pdus"]
    assert "2214010401" in probe["ff22_pdus"]
    assert "2215010401" in probe["ff22_pdus"]
    assert probe["ff_sid22"] == probe["ff_sid12"]

    assert "reverse" in probe["clear_refused_msg"].lower()
    assert probe["refused_sid14_levels"] == []
    assert probe["clear_ok"] is True
    assert probe["clear_ok_levels"] == [2]
    assert "22130A0401" in probe["clear_ok_pdus"]
    assert "2213060401" in probe["clear_ok_pdus"]

    assert len(probe["pre_unmet"]) == 5
    assert all(item["blocking"] is True for item in probe["pre_unmet"])
    assert any(item["passed"] is False for item in probe["pre_unmet"])

    assert len(probe["pre_l11_ok"]) == 5
    assert all(item["passed"] is True and item["blocking"] is True for item in probe["pre_l11_ok"])
    l12_fail_by_id = {item["id"]: item["passed"] for item in probe["pre_l12_brake_fail"]}
    assert l12_fail_by_id["tcm_brake_depressed"] is False
    assert probe["res_l11"]["status"] == "completed"
    assert probe["res_l11"]["values"]["reset_level"] == 11
    assert len(probe["res_l11"]["values"]["cleared_nvm_blocks"]) == 13
    assert probe["l11_levels"] == [11]
    assert "AC8102130A021306021304" in probe["l11_pdus"]
    assert probe["l11_pdus"][-2:] == ["21810401", "14FF00"]

    assert len(probe["pre_l12_ok"]) == 5
    assert all(item["passed"] is True and item["blocking"] is True for item in probe["pre_l12_ok"])
    l11_fail_by_id = {item["id"]: item["passed"] for item in probe["pre_l11_brake_fail"]}
    assert l11_fail_by_id["tcm_brake_released"] is False
    assert probe["res_l12"]["status"] == "completed"
    assert probe["res_l12"]["values"]["reset_level"] == 12
    assert len(probe["res_l12"]["values"]["cleared_nvm_blocks"]) == 14
    assert "0x0C" in probe["res_l12"]["values"]["cleared_nvm_blocks"]
    assert probe["l12_levels"] == [12]


def test_vq_flashers_hitachi_can_and_tcm_mpc555(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    _vq_ecu: VirtualHitachiServer,  # noqa: PT019
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        reason = (
            "VQ flasher FlashStateMachine harness requires source checkout "
            "(virtual transports are gated by FlashDialog supported_transports)"
        )
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    stock_rom = build_vq_synthetic_rom("JK08A")
    mod_buf = bytearray(stock_rom)
    for offset in range(16):
        mod_buf[_JK08A_3D_ADDR + offset] = (140 + offset) & 0xFF
    mod_rom = recalculate_vq_rom_checksums(mod_buf, "JK08A")
    assert (
        mod_rom[_JK08A_3D_ADDR : _JK08A_3D_ADDR + 16]
        != stock_rom[_JK08A_3D_ADDR : _JK08A_3D_ADDR + 16]
    )
    assert mod_rom[CAL_END:] == stock_rom[CAL_END:]

    stock_path = tmp_path / "stock_jk08a.bin"
    mod_path = tmp_path / "mod_jk08a.bin"
    readback_path = tmp_path / "readback_jk08a.bin"
    tcm_dump_path = tmp_path / "tcm_mpc555_dump.bin"
    backup_dir = tmp_path / "backups"
    stock_path.write_bytes(stock_rom)
    mod_path.write_bytes(mod_rom)

    addr = f"{_vq_ecu.host}:{_vq_ecu.port}"
    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _FLASHERS_PROBE_SCRIPT,
        [
            str(vq_plugin_dir / _VQ_PLUGIN_ID),
            str(_ECU_PACK_PLUGIN_DIR),
            addr,
            str(stock_path),
            str(mod_path),
            str(_JK08A_3D_ADDR),
            str(readback_path),
            str(tcm_dump_path),
            str(backup_dir),
        ],
        timeout=180.0,
    )

    ident = probe["hitachi_ident"]
    assert "JK08A" in str(ident["ecu_id"])
    assert ident["mcu"] == "SH7058"
    assert ident["rom_size"] == SH7058_ROM_SIZE
    assert ident["protocol"] == "hitachi-can-native"
    assert ident["in_bootloader"] is False
    assert ident["extra"].get("cal_id") == "7MFKAVN86"

    unconfirmed = probe["unconfirmed"]
    assert unconfirmed["ok"] is False
    assert unconfirmed["preflight_passed"] is False
    assert unconfirmed["ecu_corrupted_possible"] is False

    low_vbat = probe["low_vbat"]
    assert low_vbat["ok"] is False
    assert low_vbat["preflight_passed"] is False
    assert low_vbat["ecu_corrupted_possible"] is False
    assert "battery_voltage" in low_vbat["blocking_codes"]

    rpm_guard = probe["rpm_guard"]
    assert rpm_guard["ok"] is False
    assert rpm_guard["ecu_corrupted_possible"] is False
    assert "running" in f"{rpm_guard['error']} {rpm_guard['detail']}".lower()

    write_info = probe["write"]
    assert write_info["ok"] is True, f"Hitachi cal_only write failed: {write_info!r}"
    assert write_info["state"] == "complete"
    assert write_info["bytes_transferred"] == CAL_END - CAL_START
    assert write_info["ecu_corrupted_possible"] is False

    expected_hex = mod_rom[_JK08A_3D_ADDR : _JK08A_3D_ADDR + 16].hex().upper()
    assert probe["flash_slice_hex"] == expected_hex

    hitachi_read = probe["hitachi_read"]
    assert hitachi_read["ok"] is True
    assert hitachi_read["state"] == "complete"
    assert readback_path.read_bytes() == mod_rom

    tcm_caps = probe["tcm_caps"]
    assert tcm_caps["supports_read"] is True
    assert tcm_caps["supports_verify"] is True
    assert tcm_caps["supports_write"] is True
    assert tcm_caps["supports_block_write"] is True
    assert tcm_caps["supports_recovery"] is True
    assert tcm_caps["supports_reboot"] is True
    assert tcm_caps["self_verifying_write"] is True
    assert tcm_caps["write_hardware_qualified"] is False
    assert tcm_caps["read_only_default"] is True
    assert tcm_caps["block_size"] == 0x8000
    assert tcm_caps["erase_blocks"] == [[i * 0x8000, (i + 1) * 0x8000] for i in range(14)]
    assert tcm_caps["protected_prefix_bytes"] == 0x10000
    assert tcm_caps["cal_region_range"] == [0x060000, 0x070000]

    assert probe["tcm_read_baud_options"] == [10_400, 38_400, 62_500, 100_000, 125_000]
    assert probe["tcm_rejected_read_bauds"] == [57_600, 115_200]
    assert probe["tcm_rejected_write_bauds"] == [57_600, 115_200]

    tcm_ident = probe["tcm_ident"]
    assert tcm_ident["ecu_id"] == "JK04C"
    assert tcm_ident["rom_id"] == "JK04C_RX2339"
    assert tcm_ident["mcu"] == "MPC555"
    assert tcm_ident["rom_size"] == MPC555_ROM_SIZE
    assert tcm_ident["extra"].get("cal_header") == "DAC14933"

    tcm_write_unq = probe["tcm_write_unqualified"]
    assert tcm_write_unq["ok"] is False
    assert tcm_write_unq["preflight_passed"] is False
    assert tcm_write_unq["ecu_corrupted_possible"] is False
    assert tcm_write_unq["blocking_codes"] == ["hardware_qualification"]

    tcm_write_bad = probe["tcm_write_bad_img"]
    assert tcm_write_bad["ok"] is False
    assert tcm_write_bad["preflight_passed"] is False
    assert tcm_write_bad["ecu_corrupted_possible"] is False
    assert "provider_write_capable" not in tcm_write_bad["blocking_codes"]
    assert "checksum_valid" in tcm_write_bad["blocking_codes"]

    tcm_read = probe["tcm_read"]
    assert tcm_read["ok"] is True
    assert tcm_read["state"] == "complete"
    assert probe["tcm_sram_len"] == 0x6800
    tcm_bytes = tcm_dump_path.read_bytes()
    assert len(tcm_bytes) == MPC555_ROM_SIZE
    tcm_cs = verify_tcm_mpc555_checksums(tcm_bytes)
    assert tcm_cs.valid is True, f"TCM MPC555 checksums invalid: {tcm_cs.mismatches!r}"
    assert len(tcm_cs.domains) == 22
    assert probe["tcm_plugin_cs"] == {
        "valid": True,
        "provider_id": "bosch-mpc555",
        "domain_count": 22,
    }
    assert probe["tcm_matched_xmlid"] == "JK04C"


def test_vq_mcp_knowledge_base_tools(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    stub_repo = tmp_path / "vq_mcp_repo"
    (stub_repo / "tools" / "kb").mkdir(parents=True)
    consult_script = stub_repo / "tools" / "consult_kb.py"
    consult_script.write_text(
        "import sys\n"
        "argv = sys.argv[1:]\n"
        "joined = ' '.join(argv)\n"
        "if argv[:1] == ['dtc'] and 'P0300' in argv:\n"
        "    print(f'CONSULT-III Plus ({joined}): P0300 Random Misfire Detected')\n"
        "else:\n"
        "    print(f'CONSULT-III Plus ({joined})')\n",
        encoding="utf-8",
    )
    if sys.platform != "win32":
        kb_bin = stub_repo / ".venv" / "bin" / "kb"
        kb_bin.parent.mkdir(parents=True)
        kb_bin.write_text("#!/bin/sh\nprintf 'VQ KB stub: %s\\n' \"$*\"\n", encoding="utf-8")
        kb_bin.chmod(0o755)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        extra_env={"NULZ_VQ_REPO_ROOT": str(stub_repo)},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    health = mcp.health()
    extra_servers = health.get("extraServers", [])
    assert "vq_kb" in extra_servers
    assert "vq_consult" in extra_servers

    host_info = client.get_plugin_host_info()
    mcp_extra = host_info["mcp_extra_servers"]
    assert set(mcp_extra["vq_kb"]) == _EXPECTED_KB_TOOLS
    assert set(mcp_extra["vq_consult"]) == _EXPECTED_CONSULT_TOOLS
    prompt_fragments = host_info["mcp_prompt_fragments"]
    assert isinstance(prompt_fragments, list) and any(
        "VQ" in str(frag) for frag in prompt_fragments
    )

    if sys.platform != "win32":
        kb_resp = client.invoke_plugin_mcp_tool("vq_kb", "kb_brief", timeout=15.0)
        kb_payload = _parse_mcp_json(kb_resp["response"]["result"])
        assert kb_payload["ok"] is True
        assert "brief" in str(kb_payload["output"])

    consult_resp = client.invoke_plugin_mcp_tool(
        "vq_consult",
        "consult_dtc",
        {"query": "P0300"},
        timeout=30.0,
    )
    consult_payload = _parse_mcp_json(consult_resp["response"]["result"])
    assert consult_payload["ok"] is True
    consult_out = str(consult_payload["output"])
    assert "dtc P0300 --family 1" in consult_out
    assert "P0300" in consult_out
