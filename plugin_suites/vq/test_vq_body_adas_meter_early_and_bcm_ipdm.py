"""E2E tests for VQ 27 targets, meter_early, body/ADAS modules, and 23 BCM/IPDM Active Tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq import VQ_EXPECTED_DIAG_TARGETS, VirtualHitachiServer
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"


_BODY_ADAS_AND_METER_EARLY_PROBE_SCRIPT = r"""
import importlib
import json
import sys
from pathlib import Path

from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz_studio_sdk import (
    IsoTpTimeoutError,
    ProtocolError,
    TransportConfig,
)

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
host_addr, port_str = addr.rsplit(":", 1)
ctrl = VirtualEcuControlClient(host_addr, int(port_str))

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec_ecu = load_dir_plugin(
    host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
)
rec_vq = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec_ecu.state == "loaded", rec_ecu.error
assert rec_vq.state == "loaded", rec_vq.error

diag_ext = next(p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics")
targets = {t.target_id: t for t in diag_ext.diagnostic_targets()}
protocols = {p.protocol_id: p for p in host.protocols.providers()}
can_prov = next(p for p in host.transports.providers() if p.provider_id == "e2e-virtual-can")
kline_prov = next(p for p in host.transports.providers() if p.provider_id == "e2e-virtual-kline")
svc_prov = next(
    p for p in host.service_actions.providers() if p.provider_id == "nulz.vq.service_actions"
)
diag_mod = importlib.import_module(type(diag_ext).__module__)

def _open_can(tid):
    t = targets[tid]
    cfg = TransportConfig(
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        channel=addr,
        bitrate=500000,
        listen_only=False,
    )
    conn = can_prov.open(cfg)
    sess = protocols[t.protocol_id].create_session(conn, **dict(t.protocol_options))
    sess.open()
    return conn, sess

def _open_kline(tid):
    t = targets[tid]
    cfg = TransportConfig(
        provider_id="e2e-virtual-kline",
        interface="kline",
        channel=addr,
        bitrate=10400,
        listen_only=False,
    )
    conn = kline_prov.open(cfg)
    sess = protocols[t.protocol_id].create_session(conn, **dict(t.protocol_options))
    sess.open()
    return conn, sess

def _step(sess, aid, op, params=None):
    params = params or {}
    if op == "start":
        return svc_prov.start_action(sess, aid, params, confirmed=True)
    if op == "update":
        return svc_prov.update_action(sess, aid, params)
    if op == "poll":
        return svc_prov.poll_action(sess, aid)
    if op == "stop":
        return svc_prov.stop_action(sess, aid)
    raise ValueError(op)

out = {
    "target_ids": list(targets.keys()),
    "total_actions": len(svc_prov.actions()),
}

# 1. meter_early metadata + non-overriding alias DTC catalog + case-insensitive lookup.
me = targets["nissan.vq.meter_early"]
out["meter_early_meta"] = {
    "order": me.order,
    "protocol_id": me.protocol_id,
    "tx_id": me.protocol_options.get("tx_id"),
    "rx_id": me.protocol_options.get("rx_id"),
    "supports_live_polling": me.supports_live_polling,
}
alias_filled = diag_mod._expand_dtc_catalog_aliases(
    {"nissan.vq.meter": {"U1000": "CAN COMM CIRCUIT"}}
)
alias_preserved = diag_mod._expand_dtc_catalog_aliases(
    {
        "nissan.vq.meter": {"U1000": "CAN COMM CIRCUIT"},
        "nissan.vq.meter_early": {"U1000": "CUSTOM EARLY METER DESC"},
    }
)
out["alias_filled"] = alias_filled.get("nissan.vq.meter_early", {})
out["alias_preserved"] = alias_preserved.get("nissan.vq.meter_early", {})
meter_desc = diag_ext.dtc_descriptions_for_target("nissan.vq.meter")
meter_early_ci = diag_ext.dtc_descriptions_for_target("NISSAN.VQ.METER_EARLY")
out["meter_alias_equal"] = bool(meter_desc) and meter_desc == meter_early_ci

# 2. meter_early live 21 83 + DTC read/clear fallback; meter absent fail-fast.
with ctrl:
    ctrl.command(
        "set_module_dtcs",
        module="nissan.vq.meter_early",
        dtcs=[[0xD000, 0x60]],
        clear_reject_pdus={"14FF00": 0x12},
        clear_logs=True,
    )
    ctrl.command("set_chassis_state", module="nissan.vq.meter", absent=True, clear_logs=True)

conn, sess = _open_can("nissan.vq.meter_early")
try:
    info = sess.read_ecu_info()
    dtcs_before = [d.code for d in sess.read_dtcs()]
    sess.clear_dtcs()
    dtcs_after = [d.code for d in sess.read_dtcs()]
    out["meter_early_live"] = {
        "part_number": info.part_number,
        "ecu_id_2183_hex": info.extra.get("ecu_id_2183_hex", ""),
        "dtcs_before": dtcs_before,
        "dtcs_after": dtcs_after,
    }
finally:
    sess.close()
    conn.close()

conn, sess = _open_can("nissan.vq.meter")
try:
    meter_err = ""
    try:
        sess.read_dtcs()
    except (IsoTpTimeoutError, ProtocolError) as exc:
        meter_err = type(exc).__name__
    out["meter_absent_err"] = meter_err
finally:
    sess.close()
    conn.close()

# 3. HVAC: 21 83, Live Data, at.hvac_test, ws.temp_set_correct, ws.door_motor_reset (no-stop),
#    and variant guard without SID 0x3B {0x01..0x03}.
with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.hvac", clear_logs=True)
conn, sess = _open_can("nissan.vq.hvac")
try:
    hvac_info = sess.read_ecu_info()
    sess.discover_parameters()
    sess.select_parameters(["hvac:ambient_temp_c", "hvac:battery_v", "hvac:coolant_temp_c"])
    hvac_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    s_at = [
        _step(sess, "nissan.vq.hvac.at.hvac_test", "start", {"pattern": 2}).status,
        _step(sess, "nissan.vq.hvac.at.hvac_test", "stop").status,
    ]
    s_ws = _step(sess, "nissan.vq.hvac.ws.temp_set_correct", "start", {"offset_c": -1.5}).status
    s_rt = [
        _step(sess, "nissan.vq.hvac.ws.door_motor_reset", "start").status,
        _step(sess, "nissan.vq.hvac.ws.door_motor_reset", "stop").status,
    ]
finally:
    sess.close()
    conn.close()

with ctrl:
    hvac_pdus_after_nostop = list(ctrl.get_stats()["chassis_pdu_logs"]["hvac"])
    ctrl.command("set_chassis_state", module="nissan.vq.hvac", disabled_ws_lids=[1, 2, 3])
conn, sess = _open_can("nissan.vq.hvac")
try:
    hvac_guard_err = ""
    try:
        _step(sess, "nissan.vq.hvac.at.hvac_test", "start", {"pattern": 1})
    except ProtocolError as exc:
        hvac_guard_err = str(exc)
finally:
    sess.close()
    conn.close()
out["hvac"] = {
    "part_number": hvac_info.part_number,
    "vals": hvac_vals,
    "at": s_at,
    "ws": s_ws,
    "door_reset": s_rt,
    "sent_sid32": any(p.startswith("32") for p in hvac_pdus_after_nostop),
    "guard_err": hvac_guard_err,
}

# 4. TPMS: Live Data, SpecB warning_lamp + id_registration, SpecA guard + 32 01 11 fallback.
with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.tpms", spec_mode="spec_b", clear_logs=True)
conn, sess = _open_can("nissan.vq.tpms")
try:
    sess.discover_parameters()
    sess.select_parameters(["tpms:pressure_fl_kpa", "tpms:sensor_id_fl", "tpms:tpms_enabled"])
    tpms_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    tpms_at_b = [
        _step(sess, "nissan.vq.tpms.at.warning_lamp", "start", {"enabled": True}).status,
        _step(sess, "nissan.vq.tpms.at.warning_lamp", "stop").status,
    ]
    tpms_reg_b = [
        _step(sess, "nissan.vq.tpms.ws.id_registration", "start").status,
        _step(sess, "nissan.vq.tpms.ws.id_registration", "poll").status,
    ]
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.tpms",
        spec_mode="spec_a",
        reject_stop_trailer=True,
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.tpms")
try:
    tpms_guard_err = ""
    try:
        _step(sess, "nissan.vq.tpms.at.warning_lamp", "start", {"enabled": True})
    except ProtocolError as exc:
        tpms_guard_err = str(exc)
    tpms_reg_a = [
        _step(sess, "nissan.vq.tpms.ws.id_registration", "start").status,
        _step(sess, "nissan.vq.tpms.ws.id_registration", "stop").status,
    ]
finally:
    sess.close()
    conn.close()
with ctrl:
    tpms_spec_a_pdus = list(ctrl.get_stats()["chassis_pdu_logs"]["tpms"])
out["tpms"] = {
    "vals": tpms_vals,
    "at_b": tpms_at_b,
    "reg_b": tpms_reg_b,
    "guard_err": tpms_guard_err,
    "reg_a": tpms_reg_a,
    "spec_a_stop_fallback": "320111" in tpms_spec_a_pdus,
}

# 5. Auto Drive Positioner (UDS-only 10 C0->10 03, Live Data, IO, 3B, UDS 31 0402, DID gate).
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.auto_drive_pos",
        uds_only=True,
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.auto_drive_pos")
try:
    sess.discover_parameters()
    sess.select_parameters(["adp:front_slide_learnt", "adp:easy_exit_seat", "adp:supply_v"])
    adp_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    adp_io = [
        _step(sess, "nissan.vq.adp.at.seat_slide", "start", {"direction": 1}).status,
        _step(sess, "nissan.vq.adp.at.seat_slide", "stop").status,
    ]
    adp_ws = _step(sess, "nissan.vq.adp.ws.seat_slide_volume", "start", {"level": 2}).status
    adp_uds = [
        _step(sess, "nissan.vq.adp.ws.end_stop_learning", "start").status,
        _step(sess, "nissan.vq.adp.ws.end_stop_learning", "poll").status,
    ]
finally:
    sess.close()
    conn.close()

with ctrl:
    adp_pdus = list(ctrl.get_stats()["chassis_pdu_logs"]["auto_drive_pos"])
    ctrl.command("set_chassis_state", module="nissan.vq.auto_drive_pos", omit_dids=[0x0140])
conn, sess = _open_can("nissan.vq.auto_drive_pos")
try:
    adp_gate_err = ""
    try:
        _step(sess, "nissan.vq.adp.ws.end_stop_learning", "start")
    except ProtocolError as exc:
        adp_gate_err = str(exc)
finally:
    sess.close()
    conn.close()
out["adp"] = {
    "vals": adp_vals,
    "io": adp_io,
    "ws": adp_ws,
    "uds": adp_uds,
    "used_uds_1003": "1003" in adp_pdus,
    "sent_uds_3101": "31010402" in adp_pdus,
    "gate_err": adp_gate_err,
}

# 6. I-Key: Live Data, antenna echo stop (30 03 11 03), buzzer no-trailer fallback, variant guard.
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.ikey",
        reject_stop_trailer=False,
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.ikey")
try:
    sess.discover_parameters()
    sess.select_parameters(["ikey:handsfree_lock_unlock", "ikey:handsfree_eng_start"])
    ikey_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    ikey_ant = [
        _step(sess, "nissan.vq.ikey.at.antenna", "start", {"antenna": 3}).status,
        _step(sess, "nissan.vq.ikey.at.antenna", "stop").status,
    ]
    with ctrl:
        ctrl.command("set_chassis_state", module="nissan.vq.ikey", reject_stop_trailer=True)
    ikey_buz = [
        _step(sess, "nissan.vq.ikey.at.outside_buzzer", "start", {"enabled": True}).status,
        _step(sess, "nissan.vq.ikey.at.outside_buzzer", "stop").status,
    ]
finally:
    sess.close()
    conn.close()
with ctrl:
    ikey_pdus = list(ctrl.get_stats()["chassis_pdu_logs"]["ikey"])
    ctrl.command("set_chassis_state", module="nissan.vq.ikey", disabled_lids=[0x02])
conn, sess = _open_can("nissan.vq.ikey")
try:
    ikey_guard_err = ""
    try:
        _step(sess, "nissan.vq.ikey.at.antenna", "start", {"antenna": 1})
    except ProtocolError as exc:
        ikey_guard_err = str(exc)
finally:
    sess.close()
    conn.close()
out["ikey"] = {
    "vals": ikey_vals,
    "ant": ikey_ant,
    "buz": ikey_buz,
    "ant_stop_echo": "30031103" in ikey_pdus,
    "buz_no_trailer_fallback": "300411" in ikey_pdus,
    "guard_err": ikey_guard_err,
}

# 7. AFS (Live Data + dual_adjust SpecB and SpecA) + Sonar Live Data + AVM absent fail-fast.
with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.afs", spec_mode="spec_b", clear_logs=True)
    ctrl.command("set_chassis_state", module="nissan.vq.avm", absent=True, clear_logs=True)
conn, sess = _open_can("nissan.vq.afs")
try:
    sess.discover_parameters()
    sess.select_parameters(["afs:steering_angle_deg", "afs:headlamp_on"])
    afs_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    afs_b = [
        _step(sess, "nissan.vq.afs.ws.st_angle_adjust", "start").status,
        _step(sess, "nissan.vq.afs.ws.st_angle_adjust", "poll").status,
    ]
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.afs", spec_mode="spec_a", clear_logs=True)
conn, sess = _open_can("nissan.vq.afs")
try:
    afs_a = [
        _step(sess, "nissan.vq.afs.ws.st_angle_adjust", "start").status,
        _step(sess, "nissan.vq.afs.ws.st_angle_adjust", "poll").status,
    ]
finally:
    sess.close()
    conn.close()

conn, sess = _open_can("nissan.vq.sonar")
try:
    sess.discover_parameters()
    sess.select_parameters(["sonar:rear_min_dist_cm", "sonar:front_min_dist_cm"])
    sonar_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
finally:
    sess.close()
    conn.close()

conn, sess = _open_can("nissan.vq.avm")
try:
    avm_err = ""
    try:
        sess.read_dtcs()
    except (IsoTpTimeoutError, ProtocolError) as exc:
        avm_err = type(exc).__name__
finally:
    sess.close()
    conn.close()

out["afs_sonar_avm"] = {
    "afs_vals": afs_vals,
    "afs_b": afs_b,
    "afs_a": afs_a,
    "sonar_vals": sonar_vals,
    "avm_err": avm_err,
}

# 8. K-Line Headlamp Levelizer (0x71): Live Data, at.lamp_test, ws.sensor_initialise
#    ev=518 (DID 0x1103) + ev=519 fallback (LID 0x03) + fail-closed + absent fail-fast.
with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.headlamp_levelizer", clear_logs=True)
conn, sess = _open_kline("nissan.vq.headlamp_levelizer")
try:
    sess.discover_parameters()
    sess.select_parameters(["hll:sensor_customize_mode", "hll:sensor_init_status"])
    hll_vals = {k: round(float(v), 2) for k, v in sess.poll_once().values.items()}
    hll_at = [
        _step(sess, "nissan.vq.hll.at.lamp_test", "start", {"position": 2}).status,
        _step(sess, "nissan.vq.hll.at.lamp_test", "stop").status,
    ]
    hll_ws_518 = _step(sess, "nissan.vq.hll.ws.sensor_initialise", "start").status
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.headlamp_levelizer",
        omit_dids=[0x1103],
        clear_logs=True,
    )
conn, sess = _open_kline("nissan.vq.headlamp_levelizer")
try:
    hll_ws_519 = _step(sess, "nissan.vq.hll.ws.sensor_initialise", "start").status
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.headlamp_levelizer",
        omit_dids=[0x1103],
        disabled_read_lids=[0x03],
    )
conn, sess = _open_kline("nissan.vq.headlamp_levelizer")
try:
    hll_gate_err = ""
    try:
        _step(sess, "nissan.vq.hll.ws.sensor_initialise", "start")
    except ProtocolError as exc:
        hll_gate_err = str(exc)
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.headlamp_levelizer", absent=True)
conn, sess = _open_kline("nissan.vq.headlamp_levelizer")
try:
    hll_absent_err = ""
    try:
        sess.read_dtcs()
    except ProtocolError as exc:
        hll_absent_err = type(exc).__name__
finally:
    sess.close()
    conn.close()

out["hll"] = {
    "vals": hll_vals,
    "at": hll_at,
    "ws_518": hll_ws_518,
    "ws_519": hll_ws_519,
    "gate_err": hll_gate_err,
    "absent_err": hll_absent_err,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(out))
"""


_BCM_IPDM_PROBE_SCRIPT = r"""
import json
import sys
from pathlib import Path

from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz_studio_sdk import ProtocolError, TransportConfig

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
host_addr, port_str = addr.rsplit(":", 1)
ctrl = VirtualEcuControlClient(host_addr, int(port_str))

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(
    host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
).state == "loaded"
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"

diag_ext = next(p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics")
targets = {t.target_id: t for t in diag_ext.diagnostic_targets()}
protocols = {p.protocol_id: p for p in host.protocols.providers()}
can_prov = next(p for p in host.transports.providers() if p.provider_id == "e2e-virtual-can")
svc_prov = next(
    p for p in host.service_actions.providers() if p.provider_id == "nulz.vq.service_actions"
)

def _open_can(tid):
    t = targets[tid]
    cfg = TransportConfig(
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        channel=addr,
        bitrate=500000,
        listen_only=False,
    )
    conn = can_prov.open(cfg)
    sess = protocols[t.protocol_id].create_session(conn, **dict(t.protocol_options))
    sess.open()
    return conn, sess

def _expect_proto_err(fn):
    try:
        fn()
    except ProtocolError as exc:
        return str(exc)
    return ""

actions = svc_prov.actions()
bcm_ids = sorted(a.action_id for a in actions if a.target_id == "nissan.vq.bcm")
ipdm_ids = sorted(a.action_id for a in actions if a.target_id == "nissan.vq.ipdm")
out = {"bcm_count": len(bcm_ids), "ipdm_count": len(ipdm_ids), "total_actions": len(actions)}

# 1. Exact (tx_id, rx_id) isolation across ECM, BCM, IPDM, Meter, Meter-Early.
iso_errs = {}
with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.meter", clear_logs=True)
    ctrl.command("set_chassis_state", module="nissan.vq.meter_early", clear_logs=True)

for sess_tid, aid, key in (
    ("nissan.vq.ecm", "nissan.vq.bcm.at.head_lamp", "bcm_on_ecm"),
    ("nissan.vq.ipdm", "nissan.vq.bcm.at.head_lamp", "bcm_on_ipdm"),
    ("nissan.vq.meter", "nissan.vq.bcm.at.head_lamp", "bcm_on_meter"),
    ("nissan.vq.meter_early", "nissan.vq.bcm.at.head_lamp", "bcm_on_meter_early"),
    ("nissan.vq.bcm", "nissan.vq.ipdm.at.ac_compressor", "ipdm_on_bcm"),
    ("nissan.vq.meter_early", "nissan.vq.ipdm.at.ac_compressor", "ipdm_on_meter_early"),
    ("nissan.vq.bcm", "nissan.vq.at.cooling_fan", "ecm_on_bcm"),
    ("nissan.vq.ipdm", "nissan.vq.at.cooling_fan", "ecm_on_ipdm"),
):
    conn, sess = _open_can(sess_tid)
    try:
        iso_errs[key] = _expect_proto_err(
            lambda s=sess, a=aid: svc_prov.start_action(s, a, {"enabled": True}, confirmed=True)
        )
    finally:
        sess.close()
        conn.close()

with ctrl:
    stats_iso = ctrl.get_stats()
    meter_tx_during_iso = list(stats_iso["chassis_pdu_logs"]["meter"])
    meter_early_tx_during_iso = list(stats_iso["chassis_pdu_logs"]["meter_early"])

# Meter / meter_early normal diagnostics unaffected after rejected active test attempts.
conn, sess = _open_can("nissan.vq.meter_early")
try:
    me_part_ok = sess.read_ecu_info().part_number
finally:
    sess.close()
    conn.close()

out["isolation"] = {
    "errors": iso_errs,
    "meter_zero_frames": meter_tx_during_iso == [],
    "meter_early_zero_frames": meter_early_tx_during_iso == [],
    "meter_early_part_after": me_part_ok,
}

# 2. BCM V36 284B2-JK00A: 4 banks (no 30 80), start/update/exclusivity/update-before-start,
#    3 stop dialects (spec_b, spec_a_no_trailer, short_term_off) + S3 NRC 0x80 recovery.
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.bcm",
        bcm_ipdm_profile="v36_284b2",
        stop_dialect="spec_b",
        enforce_c0_nrc80=True,
        s3_nrc80_once=True,
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.bcm")
try:
    upd_before_err = _expect_proto_err(
        lambda: svc_prov.update_action(sess, "nissan.vq.bcm.at.head_lamp", {"enabled": False})
    )
    r_start = svc_prov.start_action(
        sess, "nissan.vq.bcm.at.head_lamp", {"enabled": True}, confirmed=True
    )
    excl_err = _expect_proto_err(
        lambda: svc_prov.start_action(
            sess, "nissan.vq.bcm.at.tail_lamp", {"enabled": True}, confirmed=True
        )
    )
    r_upd = svc_prov.update_action(sess, "nissan.vq.bcm.at.head_lamp", {"enabled": False})
    # Inject S3 NRC 0x80 while 0x3B is active and run a non-stopping SID 0x30 query to verify
    # session re-entry (10 C0) preserves active IOLIDs before stop_action sends 30 3B 11 00.
    with ctrl:
        ctrl.command("set_chassis_state", module="nissan.vq.bcm", s3_nrc80_once=True)
    bm_after_s3 = sess.nissan_query_io_bitmap()
    active_after_s3_query = sorted(sess.nissan_active_io_lids())
    r_stop_b = svc_prov.stop_action(sess, "nissan.vq.bcm.at.head_lamp")
    active_after_b = sorted(sess.nissan_active_io_lids())
finally:
    sess.close()
    conn.close()
with ctrl:
    bcm_pdus_b = list(ctrl.get_stats()["chassis_pdu_logs"]["bcm"])

# SpecA no-trailer stop fallback (30 3B 11 00 -> NRC 13 -> 30 3B 11).
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.bcm",
        stop_dialect="spec_a_no_trailer",
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.bcm")
try:
    svc_prov.start_action(sess, "nissan.vq.bcm.at.head_lamp", {"enabled": True}, confirmed=True)
    r_stop_a = svc_prov.stop_action(sess, "nissan.vq.bcm.at.head_lamp")
    active_after_a = sorted(sess.nissan_active_io_lids())
finally:
    sess.close()
    conn.close()
with ctrl:
    bcm_pdus_a = list(ctrl.get_stats()["chassis_pdu_logs"]["bcm"])

# Short-term OFF stop fallback (30 3B 11 00 -> 12, 30 3B 11 -> 12, 30 3B 20 00 -> OK, cleared).
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.bcm",
        stop_dialect="short_term_off",
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.bcm")
try:
    svc_prov.start_action(sess, "nissan.vq.bcm.at.head_lamp", {"enabled": True}, confirmed=True)
    r_stop_off = svc_prov.stop_action(sess, "nissan.vq.bcm.at.head_lamp")
    active_after_off = sorted(sess.nissan_active_io_lids())
finally:
    sess.close()
    conn.close()
with ctrl:
    bcm_pdus_off = list(ctrl.get_stats()["chassis_pdu_logs"]["bcm"])

# Renault/Cabrio BCM signature fail-closed (0x01 conflict).
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.bcm",
        bcm_ipdm_profile="renault_conflict",
        stop_dialect="spec_b",
    )
conn, sess = _open_can("nissan.vq.bcm")
try:
    bcm_renault_err = _expect_proto_err(
        lambda: svc_prov.start_action(
            sess, "nissan.vq.bcm.at.head_lamp", {"enabled": True}, confirmed=True
        )
    )
finally:
    sess.close()
    conn.close()

out["bcm"] = {
    "upd_before_err": upd_before_err,
    "start": r_start.status,
    "excl_err": excl_err,
    "upd": r_upd.status,
    "bm_after_s3_has_0x0b": 0x0B in bm_after_s3,
    "active_after_s3_query": active_after_s3_query,
    "stop_b": r_stop_b.status,
    "stop_b_used_trailer": "303B1100" in bcm_pdus_b,
    "active_after_b": active_after_b,
    "queried_3080": "3080" in bcm_pdus_b,
    "reopened_10c0_count": bcm_pdus_b.count("10C0"),
    "stop_a": r_stop_a.status,
    "active_after_a": active_after_a,
    "stop_a_used_no_trailer": "303B11" in bcm_pdus_a,
    "stop_off": r_stop_off.status,
    "active_after_off": active_after_off,
    "stop_off_used_2000": "303B2000" in bcm_pdus_off,
    "renault_err": bcm_renault_err,
}

# 3. IPDM E/R: JA000 (0x0A OK, 0x03/0x04/0x07 fail-closed), FM ev=34 (all 4 OK),
#    post_fm_conflict + continuation fail-closed.
with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.ipdm",
        bcm_ipdm_profile="v36_ja000",
        stop_dialect="short_term_off",
        force_bitmap_continuation=False,
        clear_logs=True,
    )
conn, sess = _open_can("nissan.vq.ipdm")
try:
    ipdm_ac = [
        svc_prov.start_action(
            sess, "nissan.vq.ipdm.at.ac_compressor", {"enabled": True}, confirmed=True
        ).status,
        svc_prov.stop_action(sess, "nissan.vq.ipdm.at.ac_compressor").status,
    ]
    ipdm_ja_blocked = {
        aid: _expect_proto_err(
            lambda a=aid: svc_prov.start_action(sess, a, {"enabled": True}, confirmed=True)
        )
        for aid in (
            "nissan.vq.ipdm.at.tail_lamp",
            "nissan.vq.ipdm.at.front_fog_lamp",
            "nissan.vq.ipdm.at.rear_defogger",
        )
    }
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.ipdm", bcm_ipdm_profile="fm_ev34")
conn, sess = _open_can("nissan.vq.ipdm")
try:
    ipdm_ev34_ok = {}
    for aid in ipdm_ids:
        st1 = svc_prov.start_action(sess, aid, {"enabled": True}, confirmed=True).status
        st2 = svc_prov.stop_action(sess, aid).status
        ipdm_ev34_ok[aid] = [st1, st2]
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command("set_chassis_state", module="nissan.vq.ipdm", bcm_ipdm_profile="post_fm_conflict")
conn, sess = _open_can("nissan.vq.ipdm")
try:
    ipdm_conflict_err = _expect_proto_err(
        lambda: svc_prov.start_action(
            sess, "nissan.vq.ipdm.at.ac_compressor", {"enabled": True}, confirmed=True
        )
    )
finally:
    sess.close()
    conn.close()

with ctrl:
    ctrl.command(
        "set_chassis_state",
        module="nissan.vq.ipdm",
        bcm_ipdm_profile="v36_ja000",
        force_bitmap_continuation=True,
    )
conn, sess = _open_can("nissan.vq.ipdm")
try:
    ipdm_cont_err = _expect_proto_err(
        lambda: svc_prov.start_action(
            sess, "nissan.vq.ipdm.at.ac_compressor", {"enabled": True}, confirmed=True
        )
    )
finally:
    sess.close()
    conn.close()

out["ipdm"] = {
    "ac": ipdm_ac,
    "ja_blocked": ipdm_ja_blocked,
    "ev34_ok": ipdm_ev34_ok,
    "conflict_err": ipdm_conflict_err,
    "cont_err": ipdm_cont_err,
}

# 4. Clear DTCs regression on BCM (0x745/0x765) and IPDM (0x74D/0x76D): 14 FF 00 -> 14 FF FF.
clear_reg = {}
for tid, mod_key, dtc in (
    ("nissan.vq.bcm", "bcm", 0xA192),
    ("nissan.vq.ipdm", "ipdm", 0xA553),
):
    with ctrl:
        ctrl.command(
            "set_module_dtcs",
            module=tid,
            dtcs=[[dtc, 0x60]],
            clear_reject_pdus={"14FF00": 0x12},
            clear_logs=True,
        )
    conn, sess = _open_can(tid)
    try:
        before = [d.code for d in sess.read_dtcs()]
        sess.clear_dtcs()
        after = [d.code for d in sess.read_dtcs()]
    finally:
        sess.close()
        conn.close()
    with ctrl:
        clog = list(ctrl.get_stats()["module_clear_pdu_logs"][mod_key])
    clear_reg[mod_key] = {"before": before, "after": after, "clear_log": clog}

out["clear_dtcs"] = clear_reg
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(out))
"""


def test_vq_27_targets_meter_early_body_adas_live_data_and_actions(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify 27 targets, meter_early alias/21 83, body/ADAS CAN+K-Line Live Data and actions."""
    if studio_bin is not None:
        msg = "Direct VQ diagnostic/service-action probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _BODY_ADAS_AND_METER_EARLY_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_DIR), addr],
            timeout=90.0,
        )
        assert data["target_ids"] == list(VQ_EXPECTED_DIAG_TARGETS)
        assert len(data["target_ids"]) == 27
        assert data["total_actions"] == 89
        assert not any("srs" in tid or "airbag" in tid for tid in data["target_ids"])

        assert data["meter_early_meta"] == {
            "order": 36,
            "protocol_id": "nissan_ncs",
            "tx_id": 0x75B,
            "rx_id": 0x77B,
            "supports_live_polling": False,
        }
        assert data["alias_filled"] == {"U1000": "CAN COMM CIRCUIT"}
        assert data["alias_preserved"] == {"U1000": "CUSTOM EARLY METER DESC"}
        assert data["meter_alias_equal"] is True
        assert data["meter_early_live"]["part_number"] == "27760-JK100"
        assert data["meter_early_live"]["dtcs_before"] == ["U1000"]
        assert data["meter_early_live"]["dtcs_after"] == []
        assert data["meter_absent_err"] in {"IsoTpTimeoutError", "ProtocolError"}

        hvac = data["hvac"]
        assert hvac["part_number"] == "27760-JK00A"
        assert hvac["vals"]["hvac:ambient_temp_c"] == pytest.approx(24.0, abs=0.1)
        assert hvac["vals"]["hvac:battery_v"] == pytest.approx(13.8, abs=0.1)
        assert hvac["at"] == ["running", "stopped"]
        assert hvac["ws"] == "completed"
        assert hvac["door_reset"] == ["running", "stopped"]
        assert hvac["sent_sid32"] is False
        assert "0x3B" in hvac["guard_err"]

        tpms = data["tpms"]
        assert tpms["vals"]["tpms:pressure_fl_kpa"] == pytest.approx(232.2, abs=0.2)
        assert tpms["at_b"] == ["running", "stopped"]
        assert tpms["reg_b"] == ["running", "completed"]
        assert "SpecB" in tpms["guard_err"]
        assert tpms["reg_a"] == ["running", "stopped"]
        assert tpms["spec_a_stop_fallback"] is True

        adp = data["adp"]
        assert adp["vals"]["adp:front_slide_learnt"] == 1.0
        assert adp["vals"]["adp:easy_exit_seat"] == 1.0
        assert adp["io"] == ["running", "stopped"]
        assert adp["ws"] == "completed"
        assert adp["uds"] == ["running", "completed"]
        assert adp["used_uds_1003"] is True
        assert adp["sent_uds_3101"] is True
        assert "0x0140" in adp["gate_err"] or "DID" in adp["gate_err"]

        ikey = data["ikey"]
        assert ikey["vals"]["ikey:handsfree_lock_unlock"] == 1.0
        assert ikey["ant"] == ["running", "stopped"]
        assert ikey["buz"] == ["running", "stopped"]
        assert ikey["ant_stop_echo"] is True
        assert ikey["buz_no_trailer_fallback"] is True
        assert "0x02" in ikey["guard_err"]

        asa = data["afs_sonar_avm"]
        assert asa["afs_vals"]["afs:steering_angle_deg"] == pytest.approx(15.0, abs=0.2)
        assert asa["afs_b"] == ["running", "completed"]
        assert asa["afs_a"] == ["running", "completed"]
        assert asa["sonar_vals"]["sonar:rear_min_dist_cm"] == pytest.approx(45.0, abs=0.1)
        assert asa["sonar_vals"]["sonar:front_min_dist_cm"] == pytest.approx(120.0, abs=0.1)
        assert asa["avm_err"] in {"IsoTpTimeoutError", "ProtocolError"}

        hll = data["hll"]
        assert hll["vals"]["hll:sensor_customize_mode"] == 1.0
        assert hll["vals"]["hll:sensor_init_status"] == 2.0
        assert hll["at"] == ["running", "stopped"]
        assert hll["ws_518"] == "completed"
        assert hll["ws_519"] == "completed"
        assert "0x1103" in hll["gate_err"]
        assert hll["absent_err"] in {"KwpKlineTimeoutError", "ProtocolError"}
    finally:
        server.stop()


def test_vq_bcm_ipdm_23_active_tests_isolation_fallbacks_s3_and_clear_dtcs(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify 19 BCM + 4 IPDM SID 0x30 tests, CAN ID isolation, FM gates, fallbacks, and S3."""
    if studio_bin is not None:
        msg = "Direct BCM/IPDM service-action probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _BCM_IPDM_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_DIR), addr],
            timeout=90.0,
        )
        assert data["bcm_count"] == 19
        assert data["ipdm_count"] == 4
        assert data["total_actions"] == 89

        iso = data["isolation"]
        for key, err in iso["errors"].items():
            assert "mismatch" in err.lower(), f"Expected CAN ID mismatch for {key}: {err!r}"
        assert iso["meter_zero_frames"] is True
        assert iso["meter_early_zero_frames"] is True
        assert iso["meter_early_part_after"] == "27760-JK100"

        bcm = data["bcm"]
        assert "before start" in bcm["upd_before_err"].lower()
        assert bcm["start"] == "running"
        assert "conflicts with active" in bcm["excl_err"].lower()
        assert bcm["upd"] == "running"
        assert bcm["bm_after_s3_has_0x0b"] is True
        assert bcm["active_after_s3_query"] == [0x3B]
        assert bcm["stop_b"] == "stopped"
        assert bcm["stop_b_used_trailer"] is True
        assert bcm["active_after_b"] == []
        assert bcm["queried_3080"] is False
        assert bcm["reopened_10c0_count"] >= 3
        assert bcm["stop_a"] == "stopped"
        assert bcm["active_after_a"] == []
        assert bcm["stop_a_used_no_trailer"] is True
        assert bcm["stop_off"] == "stopped"
        assert bcm["active_after_off"] == []
        assert bcm["stop_off_used_2000"] is True
        assert "signature" in bcm["renault_err"].lower()

        ipdm = data["ipdm"]
        assert ipdm["ac"] == ["running", "stopped"]
        for aid, err in ipdm["ja_blocked"].items():
            assert "not advertised" in err.lower(), (aid, err)
        assert len(ipdm["ev34_ok"]) == 4
        assert all(v == ["running", "stopped"] for v in ipdm["ev34_ok"].values())
        assert "signature" in ipdm["conflict_err"].lower()
        assert ipdm["cont_err"] != ""

        clear_dtcs = data["clear_dtcs"]
        assert clear_dtcs["bcm"] == {
            "before": ["B2192"],
            "after": [],
            "clear_log": ["14FF00", "14FFFF"],
        }
        assert clear_dtcs["ipdm"] == {
            "before": ["B2553"],
            "after": [],
            "clear_log": ["14FF00", "14FFFF"],
        }
    finally:
        server.stop()
