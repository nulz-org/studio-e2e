"""E2E tests for SSM2 lifecycle caching/retry/dedup (#110) and <depends> / E32->P200 (#111)."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuCanLink, VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import (
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID_ADDR,
    SYNTH_ROM_SIZE,
    compute_sum16_be,
)
from suites.test_coverage_gaps_deep import _dismiss_active_modal_if_any
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_tool_payload

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

_SSM2_DEPENDS_LOGGER_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger version="370">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P3" name="A/F Correction #1" ecubyteindex="8" ecubit="7" target="1">
          <address>0x000009</address>
          <conversions>
            <conversion units="%" expr="(x-128)*100/128" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P7" name="Manifold Absolute Pressure" ecubyteindex="8" ecubit="6" target="1">
          <address>0x00000D</address>
          <conversions>
            <conversion units="kPa" expr="x" format="0" />
            <conversion units="bar" expr="x/100" format="0.000" />
            <conversion units="psi" expr="x*37/255" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P8" name="Engine Speed" ecubyteindex="8" ecubit="5" target="1">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="rpm" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" ecubyteindex="8" ecubit="4" target="1">
          <address>0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0" />
            <conversion units="mph" expr="x*0.621371192" format="0" />
          </conversions>
        </parameter>
        <parameter id="P10" name="Ignition Total Timing" ecubyteindex="8" ecubit="3" target="1">
          <address>0x000011</address>
          <conversions>
            <conversion units="deg" expr="(x-128)/2" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P12" name="Mass Airflow" ecubyteindex="8" ecubit="2" target="1">
          <address length="2">0x000013</address>
          <conversions>
            <conversion units="g/s" expr="x/100" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P21" name="Fuel Injector #1 Pulse Width"
                   ecubyteindex="8" ecubit="1" target="1">
          <address>0x000020</address>
          <conversions>
            <conversion units="ms" expr="x*256/1000" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P24" name="Atmospheric Pressure" ecubyteindex="8" ecubit="0" target="1">
          <address>0x000023</address>
          <conversions>
            <conversion units="kPa" expr="x" format="0" />
            <conversion units="bar" expr="x/100" format="0.000" />
            <conversion units="psi" expr="x*37/255" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P58" name="A/F Sensor #1" ecubyteindex="9" ecubit="7" target="1">
          <address>0x000046</address>
          <conversions>
            <conversion units="Lambda" expr="x/128" format="0.00" />
            <conversion units="AFR" expr="x/128*14.7" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Capability Param"
                   ecubyteindex="10" ecubit="5" target="1">
          <address>0x000070</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
        <parameter id="P101" name="Unfiltered Generic Param" target="1">
          <address>0x000026</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
        <parameter id="P200" name="Engine Load (Calculated)" target="1">
          <depends>
            <ref parameter="P8" />
            <ref parameter="P12" />
          </depends>
          <conversions>
            <conversion units="g/rev" expr="(P12*60)/P8" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P201" name="Injector Duty Cycle" target="1">
          <depends>
            <ref parameter="P8" />
            <ref parameter="P21" />
          </depends>
          <conversions>
            <conversion units="%" expr="(P8*P21)/1200" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P202" name="Manifold Relative Pressure (Corrected)" target="1">
          <depends>
            <ref parameter="P7" />
            <ref parameter="P24" />
          </depends>
          <conversions>
            <conversion units="bar(g)" expr="[P7:bar]-[P24:bar]" format="0.000" />
            <conversion units="psi(g)" expr="[P7:psi]-[P24:psi]" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P203" name="Fuel Consumption (Est.)" target="1">
          <depends>
            <ref parameter="P9" />
            <ref parameter="P12" />
            <ref parameter="P58" />
          </depends>
          <conversions>
            <conversion units="l/100km"
                        expr="(3600/[P9:km/h])*((P12/[P58:AFR])/761)*100" format="0.00" />
            <conversion units="km/l"
                        expr="([P9:km/h]/3600)/((P12/[P58:AFR])/761)" format="0.00" />
            <conversion units="mpg (US)"
                        expr="([P9:mph]/3600)/((P12/[P58:AFR])/2880)" format="0.00" />
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""


def _skip(reason: str) -> None:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    assert proc.returncode == 0, (
        f"studio_python script failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON stdout line, got empty stdout; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def _seed_ssm_memory_over_can(host: str, port: int, writes: dict[int, int]) -> None:
    with VirtualEcuCanLink(host, port) as link:
        for addr, val in writes.items():
            payload = bytes((0xB8, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, val))
            frame = bytes((len(payload),)) + payload
            link.send_frame(0x7E0, frame.ljust(8, b"\x00"))
            deadline = time.monotonic() + 2.0
            got_ack = False
            while time.monotonic() < deadline:
                rx = link.recv_frame(timeout_s=0.1)
                if rx is not None and rx[0] == 0x7E8 and rx[1][1:3] == bytes((0xF8, val)):
                    got_ack = True
                    break
            assert got_ack, f"SSM2 0xB8 seed write to 0x{addr:06X} timed out"


def test_ssm2_init_cache_capability_filter_ltv_auto_init_and_poll_retry_dedup(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify studio#110: ecu_init cache, capability gate, NRC 0x7F, LTV auto-init, poll retry."""
    if studio_bin is not None:
        _skip("Direct SSM2 session lifecycle, poll loop, and ToastStack checks require source")

    logger_path = tmp_path / "ssm2_lifecycle_logger.xml"
    logger_path.write_bytes(_SSM2_DEPENDS_LOGGER_XML)

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(rpm=3000.0, coolant_c=88.0, throttle_pct=35.0, vbat_v=14.0, vss_kmh=90.0)
        _seed_ssm_memory_over_can(
            ecu.host,
            ecu.port,
            {
                0x000009: 132,  # P3 A/F Correction #1 (+3.125%)
                0x000011: 168,  # P10 Ignition Total Timing (+20.0 deg)
                0x000026: 0x2A,  # P101 unfiltered generic
            },
        )
        ctrl.clear_tx_log()

        script = f"""
import json, time
from pathlib import Path
from PySide6.QtWidgets import QApplication, QWidget
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.controller import DashboardController
from nulz.diagnostics import EcuToolsProvider
from nulz.plugins.builtins import create_plugin_host
from nulz.protocols import NegativeResponseError
from nulz.protocols.ssm import SsmProtocol
from nulz.qt_ui._shell_runtime import _notice_toast_key
from nulz.qt_ui.chrome import ToastStack
from nulz.transport.base import TransportConfig
from nulz_studio_sdk import DiagnosticTargetSpec

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_LAB_PLUGINS_DIR)!r})
logger_path = Path({str(logger_path)!r})

host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=("subaru", {_ECU_PACK_ID!r}),
)
dash = DashboardController(plugin_host=host)
defn = dash.load_logger_xml(logger_path, ecu_id="E2E5594E01")
offline_keys = sorted(ch.key for ch in dash.protocol_channels())
can_prov = host.transports.get("e2e-virtual-can")

cfg = TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=False)
with can_prov.open(cfg) as conn:
    # 1. Pre-init capability gate + cached ecu_init() reused by discover_parameters().
    ssm = SsmProtocol().create_session(conn, transport_mode="can", logger_def=defn)
    ssm.open()
    try:
        pre_init_avail = sorted(p.key for p in ssm.available_parameters())
        pre_init_defaults = list(ssm.default_poll_keys())

        with VirtualEcuControlClient.from_addr(ecu_addr) as vctrl:
            vctrl.clear_tx_log()
            init_info = ssm.ecu_init(timeout_s=2.0)
            discovered = sorted(p.key for p in ssm.discover_parameters())
            tx_after_discover = [
                row["data_hex"]
                for row in vctrl.get_stats()["tx_log"]
                if row["can_id"] == 0x7E0
            ]
            aa_requests = [h for h in tx_after_discover if h.lower().startswith("01aa")]
            post_init_defaults = list(ssm.default_poll_keys())

            # 2. 0x7F NRC parsed as NegativeResponseError in read_addresses().
            vctrl.set_nrc_override(sid=0xA8, nrc=0x22)
            nrc_code = None
            try:
                ssm.read_addresses([0x00000E], timeout_s=2.0)
            except NegativeResponseError as exc:
                nrc_code = exc.nrc
            finally:
                vctrl.set_nrc_override(sid=0xA8, nrc=None)
    finally:
        ssm.close()

    # 3. On-demand SSM2 LTV auto-initializes an uninitialized SsmSession with logger_def.
    ltv_ssm = SsmProtocol().create_session(conn, transport_mode="can", logger_def=defn)
    ltv_ssm.open()
    try:
        ltv_snap = EcuToolsProvider(ltv_ssm).read_learning_table_values(timeout_s=2.0)
        ltv_has_init = ltv_ssm.init_info is not None
        ltv_summary = {{fld.label: float(fld.value) for fld in ltv_snap.summary_fields}}
    finally:
        ltv_ssm.close()

# 4. Real DashboardController.start_protocol_target lifecycle:
#    4a. Mandatory ecu_init failure (requires_init_discovery) escalates error with zero 0xA8 reads.
#    4b. Normal start caches single 0xAA init and filters capabilities into model.protocol_values.
#    4c. Transient NRC 0x21 on 0xA8 flows worker -> Inbox -> _handle_protocol_notice_envelope
#        -> _emit_notice -> drain_notices() -> ToastStack dedup and recovers live polling.
app = QApplication.instance() or QApplication([])
parent_win = QWidget()
parent_win.resize(640, 480)
toasts = ToastStack(parent_win)
target = DiagnosticTargetSpec(
    target_id="subaru.ssm.can",
    name="Subaru SSM2 CAN",
    protocol_id="ssm",
    transport_hint="can",
    protocol_options={{"transport_mode": "can"}},
    supports_live_polling=True,
)

def _is_isotp_sid(hex_str: str, sid_hex: str) -> bool:
    lo = hex_str.lower()
    if len(lo) >= 4 and lo[0] == "0":
        return lo[2:4] == sid_hex
    if len(lo) >= 6 and lo[0] == "1":
        return lo[4:6] == sid_hex
    return False


with VirtualEcuControlClient.from_addr(ecu_addr) as vctrl:
    # 4a. Failed mandatory ecu_init must escalate error and never issue wildcard 0xA8 polls.
    vctrl.set_nrc_override(sid=0xAA, nrc=0x22)
    vctrl.clear_tx_log()
    init_fail_started = dash.start_protocol_target(
        target,
        channel=ecu_addr,
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        poll_interval_s=0.04,
    )
    init_fail_notices = []
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            dash.pump()
            init_fail_notices.extend(dash.drain_notices())
            if dash.source_state == "error":
                break
            time.sleep(0.02)
        init_fail_state = dash.source_state
        init_fail_tx = [
            row["data_hex"]
            for row in vctrl.get_stats()["tx_log"]
            if row["can_id"] == 0x7E0
        ]
        init_fail_a8_count = sum(1 for h in init_fail_tx if _is_isotp_sid(h, "a8"))
    finally:
        dash.stop_source()
        vctrl.set_nrc_override(sid=0xAA, nrc=None)
        dash.drain_notices()

    # 4b & 4c. Live start -> single 0xAA -> NRC 0x21 retry + real ToastStack dedup + recovery.
    vctrl.clear_tx_log()
    live_started = dash.start_protocol_target(
        target,
        channel=ecu_addr,
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        poll_interval_s=0.04,
    )
    live_notices = []
    toast_counts = []
    toast_keys = []
    origin_instance_is_int = []
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            dash.pump()
            dash.drain_notices()
            if dash.source_state == "connected" and "ssm:P8" in dash.model.protocol_values:
                break
            time.sleep(0.02)
        live_connected_state = dash.source_state
        live_proto_keys = sorted(dash.model.protocol_values.keys())
        tx_live_init = [
            row["data_hex"]
            for row in vctrl.get_stats()["tx_log"]
            if row["can_id"] == 0x7E0
        ]
        live_aa_count = sum(1 for h in tx_live_init if h.lower().startswith("01aa"))

        # Inject transient retryable NRC 0x21 on 0xA8 and observe real controller notice pipeline.
        vctrl.clear_tx_log()
        vctrl.set_nrc_override(sid=0xA8, nrc=0x21)
        got_warning = False
        cleared_nrc = False
        got_recovery = False
        retry_a8_count = 0
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            dash.pump()
            for notice in dash.drain_notices():
                if notice.kind != "protocol":
                    continue
                tkey = _notice_toast_key(notice)
                live_notices.append((notice.severity, notice.detail, tkey))
                toast_keys.append(tkey)
                origin_instance_is_int.append(
                    notice.origin is not None and isinstance(notice.origin.instance_id, int)
                )
                toasts.push(notice.detail, toast_key=tkey)
                toast_counts.append(len(toasts._entries))
                if notice.severity == "warning":
                    got_warning = True
                elif notice.severity == "info" and "recovered" in notice.detail.lower():
                    got_recovery = True
            if got_warning and not cleared_nrc:
                tx_retry = [
                    row["data_hex"]
                    for row in vctrl.get_stats()["tx_log"]
                    if row["can_id"] == 0x7E0
                ]
                retry_a8_count = sum(1 for h in tx_retry if _is_isotp_sid(h, "a8"))
                if retry_a8_count >= 2:
                    vctrl.set_nrc_override(sid=0xA8, nrc=None)
                    cleared_nrc = True
            if got_recovery:
                break
            time.sleep(0.02)

        # Verify live polling continues producing samples after recovery.
        pre_rev = dash.model.mutation_rev
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and dash.model.mutation_rev <= pre_rev:
            dash.pump()
            time.sleep(0.02)
        post_recovery_advanced = dash.model.mutation_rev > pre_rev
        post_recovery_state = dash.source_state
        last_toast_text = toasts._entries[-1][1].text() if toasts._entries else ""
    finally:
        vctrl.set_nrc_override(sid=0xA8, nrc=None)
        dash.stop_source()

print(json.dumps({{
    "offline_has_p8": "ssm:P8" in offline_keys,
    "offline_has_p99": "ssm:P99" in offline_keys,
    "pre_init_avail": pre_init_avail,
    "pre_init_defaults": pre_init_defaults,
    "init_ecu_id": init_info.ecu_id,
    "aa_count": len(aa_requests),
    "discovered": discovered,
    "post_init_defaults": post_init_defaults,
    "nrc_code": nrc_code,
    "ltv_protocol": ltv_snap.protocol_id,
    "ltv_ecu_id": ltv_snap.ecu_id,
    "ltv_has_init": ltv_has_init,
    "ltv_summary": ltv_summary,
    "init_fail_started": init_fail_started,
    "init_fail_state": init_fail_state,
    "init_fail_error_notices": [
        n.detail for n in init_fail_notices if n.kind == "protocol" and n.severity == "error"
    ],
    "init_fail_a8_count": init_fail_a8_count,
    "live_started": live_started,
    "live_connected_state": live_connected_state,
    "live_proto_keys": live_proto_keys,
    "live_aa_count": live_aa_count,
    "retry_a8_count": retry_a8_count,
    "live_notices": live_notices,
    "toast_counts": toast_counts,
    "toast_keys": toast_keys,
    "origin_instance_is_int": origin_instance_is_int,
    "post_recovery_advanced": post_recovery_advanced,
    "post_recovery_state": post_recovery_state,
    "last_toast_text": last_toast_text,
}}))
"""
        data = _run_studio_python_json(studio_dir, studio_python, script)

    assert data["offline_has_p8"] is True and data["offline_has_p99"] is True
    assert "ssm:P8" not in data["pre_init_avail"]
    assert "ssm:P101" in data["pre_init_avail"]
    assert data["pre_init_defaults"] == []
    assert data["init_ecu_id"] == "E2E5594E01"
    assert data["aa_count"] == 1
    assert "ssm:P8" in data["discovered"]
    assert "ssm:P99" not in data["discovered"]
    assert "ssm:P8" in data["post_init_defaults"]
    assert data["nrc_code"] == 0x22
    assert data["ltv_protocol"] == "ssm"
    assert data["ltv_ecu_id"] == "E2E5594E01"
    assert data["ltv_has_init"] is True
    assert math.isclose(float(data["ltv_summary"]["A/F Correction #1"]), 3.125, abs_tol=0.05)
    assert math.isclose(float(data["ltv_summary"]["Ignition Total Timing"]), 20.0, abs_tol=0.2)

    assert data["init_fail_started"] is True
    assert data["init_fail_state"] == "error"
    assert data["init_fail_error_notices"], "Expected protocol error notice on failed ecu_init"
    assert data["init_fail_a8_count"] == 0, "Wildcard 0xA8 poll must not run after failed ecu_init"

    assert data["live_started"] is True
    assert data["live_connected_state"] == "connected"
    assert data["live_aa_count"] == 1
    assert "ssm:P8" in data["live_proto_keys"]
    assert "ssm:P99" not in data["live_proto_keys"]
    assert data["retry_a8_count"] >= 2
    severities = [entry[0] for entry in data["live_notices"]]
    assert "warning" in severities and "info" in severities
    assert all(data["origin_instance_is_int"]) and len(data["origin_instance_is_int"]) >= 2
    assert len(set(data["toast_keys"])) == 1
    assert str(data["toast_keys"][0]).startswith("protocol:protocol:")
    assert data["toast_counts"] and max(data["toast_counts"]) == 1
    assert "recovered" in str(data["last_toast_text"]).lower()
    assert data["post_recovery_state"] == "connected"
    assert data["post_recovery_advanced"] is True


def _build_e32_rom_and_xml(tmp_path: Path) -> tuple[Path, Path]:
    """Build a synthetic ROM + RomRaider XML with a 3D map whose X axis uses logparam E32."""
    rom_id = "E2E_SUB_E32"
    x_addr = 0x0100
    y_addr = 0x0120
    data_addr = 0x0200

    buf = bytearray(b"\xff" * SYNTH_ROM_SIZE)
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(rom_id)] = rom_id.encode("ascii")
    # X axis (E32 Engine Load g/rev): 0.50, 1.00, 1.50, 2.00 (uint16 / 100)
    struct.pack_into(">4H", buf, x_addr, 50, 100, 150, 200)
    # Y axis (P8 Engine Speed rpm): 1000, 2000, 3000, 4000
    struct.pack_into(">4H", buf, y_addr, 1000, 2000, 3000, 4000)
    # 4x4 target AFR map (14.70 down to 11.70)
    cells = [1470 - r * 50 - c * 40 for r in range(4) for c in range(4)]
    struct.pack_into(">16H", buf, data_addr, *cells)
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    struct.pack_into(">H", buf, SYNTH_CHECKSUM_FIELD_ADDR, cs)

    rom_path = tmp_path / "e32_rom_8k.bin"
    rom_path.write_bytes(bytes(buf))

    xml_path = tmp_path / "e32_rom_defs.xml"
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>{rom_id}</xmlid>
      <internalidaddress>0x{SYNTH_ROM_ID_ADDR:X}</internalidaddress>
      <internalidstring>{rom_id}</internalidstring>
      <ecuid>{rom_id}</ecuid>
      <make>Subaru</make>
      <endian>big</endian>
      <filesize>{SYNTH_ROM_SIZE}</filesize>
    </romid>
    <table name="Primary Open Loop Fueling" category="Fueling" type="3D"
           storageaddress="0x{data_addr:X}" storagetype="uint16" endian="big" sizex="4" sizey="4">
      <scaling units="AFR" expression="x*0.01" to_byte="x*100" format="0.00" />
      <table name="Engine Load" type="X Axis" storageaddress="0x{x_addr:X}"
             storagetype="uint16" endian="big" sizex="4" logparam="E32">
        <scaling units="g/rev" expression="x*0.01" to_byte="x*100" format="0.00" />
      </table>
      <table name="Engine Speed" type="Y Axis" storageaddress="0x{y_addr:X}"
             storagetype="uint16" endian="big" sizey="4" logparam="P8">
        <scaling units="rpm" expression="x" to_byte="x" format="0" />
      </table>
    </table>
  </rom>
</roms>
""",
        encoding="utf-8",
    )
    return rom_path, xml_path


def _write_mlg_log(
    path: Path,
    fields: list[tuple[str, str]],
    rows: list[tuple[float, list[float]]],
) -> Path:
    """Write a compact MLVLG v2 binary log preserving exact channel keys."""
    field_specs: list[tuple[str, int, str]] = [("Date", 4, "s"), ("Elapsed", 7, "s")]
    field_specs.extend((name, 7, unit) for name, unit in fields)
    fmt_map = {4: "I", 7: "f"}
    rec_struct = struct.Struct(">" + "".join(fmt_map[ft] for _, ft, _ in field_specs))
    data_begin = 24 + len(field_specs) * 89
    chunks = [
        struct.pack(
            ">6sHIIIHH",
            b"MLVLG",
            2,
            1_767_225_600,
            0,
            data_begin,
            rec_struct.size,
            len(field_specs),
        )
    ]
    for name, ft, unit in field_specs:
        name_b = name.encode("ascii")[:33].ljust(34, b"\x00")
        unit_b = unit.encode("ascii")[:9].ljust(10, b"\x00")
        cat_b = b"SSM".ljust(34, b"\x00")
        chunks.append(
            struct.pack(">B", ft) + name_b + unit_b + struct.pack(">Bffb", 0, 1.0, 0.0, 2) + cat_b
        )
    for idx, (elapsed_s, vals) in enumerate(rows):
        ticks = round(elapsed_s * 100_000) & 0xFFFF
        payload = rec_struct.pack(1_767_225_600, float(elapsed_s), *(float(v) for v in vals))
        chunks.append(
            bytes((0, idx & 0xFF))
            + struct.pack(">H", ticks)
            + payload
            + bytes((sum(payload) & 0xFF,))
        )
    path.write_bytes(b"".join(chunks))
    sidecar = path.with_suffix(".channels.json")
    sidecar.write_text(
        json.dumps({"channels": {name: name for name, _ in fields}}, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _open_replay_and_wait(mcp: Any, log_path: Path) -> None:
    _parse_tool_payload(
        mcp.call_tool(
            "control_replay",
            {"action": "open", "path": str(log_path), "paused": True, "seek_s": 1.0},
        )
    )
    deadline = time.monotonic() + 10.0
    while True:
        rstate = _parse_tool_payload(
            mcp.call_tool("get_dashboard_state", {"section": "replay"})
        ).get("replay", {})
        if (
            isinstance(rstate, dict)
            and rstate.get("active") is True
            and rstate.get("phase") == "paused"
            and float(rstate.get("duration_s") or 0.0) >= 2.0
        ):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for replay log load: {rstate!r}")
        time.sleep(0.05)


def test_ssm2_depends_computed_params_fuel_units_and_e32_p200_correlation(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify studio#111: SSM2 <depends> P200..P203, fuel units, and E32 -> P200 correlation."""
    logger_path = tmp_path / "ssm2_depends_logger.xml"
    logger_path.write_bytes(_SSM2_DEPENDS_LOGGER_XML)

    # Part 1: Live VirtualECU SSM2 CAN <depends> evaluation, auto-subscribe, div-by-zero, units.
    if studio_bin is None:
        with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
            # RPM=3000 (P8), VSS=100 km/h (P9), MAF=30.00 g/s (P12 -> P200 = 0.60 g/rev),
            # P7 MAP=150 kPa (1.50 bar), P24 Baro=100 kPa (1.00 bar) -> P202 = 0.50 bar(g),
            # P21 IPW=0x28 (40*256/1000 = 10.24 ms) -> P201 = (3000*10.24)/1200 = 25.6%,
            # P58 Lambda=128 -> AFR=14.70 -> P203 metric l/100km & imperial mpg (US).
            ctrl.set_telemetry(
                rpm=3000.0, coolant_c=88.0, throttle_pct=40.0, vbat_v=14.0, vss_kmh=100.0
            )
            _seed_ssm_memory_over_can(
                ecu.host,
                ecu.port,
                {
                    0x00000D: 150,  # P7 MAP
                    0x000013: 0x0B,  # P12 MAF hi (3000 -> 30.00 g/s)
                    0x000014: 0xB8,  # P12 MAF lo
                    0x000020: 40,  # P21 IPW (10.24 ms)
                    0x000023: 100,  # P24 Baro
                    0x000046: 128,  # P58 AFR (14.70)
                },
            )
            script = f"""
import json
from pathlib import Path
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz import units as u
from nulz.controller import DashboardController
from nulz.plugins.builtins import create_plugin_host
from nulz.protocols.ssm import SsmProtocol
from nulz.rom import RomLiveTracker
from nulz.transport.base import TransportConfig

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_LAB_PLUGINS_DIR)!r})
logger_path = Path({str(logger_path)!r})

host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=("subaru", {_ECU_PACK_ID!r}),
)
dash = DashboardController(plugin_host=host)
defn = dash.load_logger_xml(logger_path, ecu_id="E2E5594E01")
can_prov = host.transports.get("e2e-virtual-can")

cfg = TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=False)
with can_prov.open(cfg) as conn:
    ssm_metric = SsmProtocol().create_session(
        conn, transport_mode="can", logger_def=defn, unit_system="metric"
    )
    ssm_metric.open()
    try:
        ssm_metric.discover_parameters()
        defaults = list(ssm_metric.default_poll_keys())
        # Select ONLY computed <depends> params -> base P* addresses must auto-subscribe.
        ssm_metric.select_parameters(["ssm:P200", "ssm:P201", "ssm:P202", "ssm:P203"])
        metric_sample = ssm_metric.poll_once(timeout_s=2.0)
        metric_p203_unit = next(
            p.unit for p in ssm_metric.available_parameters() if p.key == "ssm:P203"
        )

        # Set RPM=0 and VSS=0 -> division-by-zero must not raise or emit NaN/inf.
        with VirtualEcuControlClient.from_addr(ecu_addr) as vctrl:
            vctrl.set_telemetry(rpm=0.0, vss_kmh=0.0)
        zero_sample = ssm_metric.poll_once(timeout_s=2.0)
        with VirtualEcuControlClient.from_addr(ecu_addr) as vctrl:
            vctrl.set_telemetry(rpm=3000.0, vss_kmh=100.0)
    finally:
        ssm_metric.close()

    ssm_imp = SsmProtocol().create_session(
        conn, transport_mode="can", logger_def=defn, unit_system="imperial"
    )
    ssm_imp.open()
    try:
        ssm_imp.discover_parameters()
        ssm_imp.select_parameters(["ssm:P203"])
        imp_sample = ssm_imp.poll_once(timeout_s=2.0)
        imp_p203_unit = next(
            p.unit for p in ssm_imp.available_parameters() if p.key == "ssm:P203"
        )
    finally:
        ssm_imp.close()

print(json.dumps({{
    "defaults": defaults,
    "metric_values": dict(metric_sample.values),
    "metric_logparams": dict(metric_sample.logparam_values),
    "metric_p203_unit": metric_p203_unit,
    "zero_values": dict(zero_sample.values),
    "imp_values": dict(imp_sample.values),
    "imp_p203_unit": imp_p203_unit,
    "unit_flags": {{
        "l_100km_metric": u.is_metric_unit("l/100km"),
        "km_l_metric": u.is_metric_unit("km/l"),
        "mpg_imperial": u.is_imperial_unit("mpg"),
        "mpg_us_imperial": u.is_imperial_unit("mpg (US)"),
    }},
    "fallback_e32": list(RomLiveTracker.channel_fallback_candidates("E32")),
    "fallback_ssm_e32": list(RomLiveTracker.channel_fallback_candidates("ssm:E32")),
    "fallback_other": list(RomLiveTracker.channel_fallback_candidates("E40")),
}}))
"""
            data = _run_studio_python_json(studio_dir, studio_python, script)

        assert "ssm:P200" in data["defaults"]
        mvals = data["metric_values"]
        assert set(mvals) == {"ssm:P200", "ssm:P201", "ssm:P202", "ssm:P203"}
        assert math.isclose(float(mvals["ssm:P200"]), 0.60, abs_tol=0.02)
        assert math.isclose(float(mvals["ssm:P201"]), 25.60, abs_tol=0.1)
        assert math.isclose(float(mvals["ssm:P202"]), 0.50, abs_tol=0.02)
        expected_l_100km = (3600.0 / 100.0) * ((30.0 / 14.7) / 761.0) * 100.0
        assert math.isclose(float(mvals["ssm:P203"]), expected_l_100km, abs_tol=0.15)
        assert data["metric_p203_unit"] == "l/100km"
        mlp = data["metric_logparams"]
        assert set(mlp) == {"P200", "P201", "P202", "P203"}
        assert math.isclose(float(mlp["P200"]), float(mvals["ssm:P200"]), abs_tol=1e-6)
        assert math.isclose(float(mlp["P201"]), float(mvals["ssm:P201"]), abs_tol=1e-6)
        assert math.isclose(float(mlp["P202"]), float(mvals["ssm:P202"]), abs_tol=1e-6)
        assert math.isclose(float(mlp["P203"]), float(mvals["ssm:P203"]), abs_tol=1e-6)

        # Div-by-zero guard: P200 (div by P8=0) and P203 (div by P9=0) omitted, P201/P202 preserved.
        zvals = data["zero_values"]
        assert set(zvals) == {"ssm:P201", "ssm:P202"}
        assert math.isclose(float(zvals["ssm:P201"]), 0.0, abs_tol=0.05)
        assert math.isclose(float(zvals["ssm:P202"]), 0.50, abs_tol=0.02)
        assert all(math.isfinite(float(v)) for v in zvals.values())

        expected_mpg_us = ((100.0 * 0.621371192) / 3600.0) / ((30.0 / 14.7) / 2880.0)
        assert data["imp_p203_unit"] == "mpg (US)"
        assert set(data["imp_values"]) == {"ssm:P203"}
        assert math.isclose(float(data["imp_values"]["ssm:P203"]), expected_mpg_us, abs_tol=0.2)
        assert data["unit_flags"] == {
            "l_100km_metric": True,
            "km_l_metric": True,
            "mpg_imperial": True,
            "mpg_us_imperial": True,
        }
        assert data["fallback_e32"] == ["E32", "P200"]
        assert data["fallback_ssm_e32"] == ["ssm:E32", "ssm:P200", "P200"]
        assert data["fallback_other"] == ["E40"]

    # Part 2: Out-of-process Studio + MCP correlate_replay_with_rom_table E32 -> P200 fallback.
    rom_path, xml_path = _build_e32_rom_and_xml(tmp_path)
    p200_mlg = _write_mlg_log(
        tmp_path / "e32_p200_fallback.mlg",
        [("P8", "rpm"), ("P200", "g/rev"), ("afr", "AFR")],
        [
            (
                idx * 0.1,
                [
                    2000.0 if idx < 12 else 3000.0,
                    1.00 if idx < 12 else 1.50,
                    13.80 if idx < 12 else 12.60,
                ],
            )
            for idx in range(25)
        ],
    )
    e32_mlg = _write_mlg_log(
        tmp_path / "e32_preferred.mlg",
        [("P8", "rpm"), ("P200", "g/rev"), ("E32", "g/rev"), ("afr", "AFR")],
        [(idx * 0.1, [2000.0, 2.00, 0.50, 14.20]) for idx in range(25)],
    )

    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()
    try:
        _parse_tool_payload(
            mcp.call_tool(
                "open_rom_session",
                {"action": "open", "path": str(rom_path), "defs_path": str(xml_path)},
            )
        )
        tables = _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        tbl_id = str(tables[0]["id"])

        # 2a. Log without E32 resolves X axis via narrow E32 -> P200 fallback.
        _open_replay_and_wait(mcp, p200_mlg)
        corr = _parse_tool_payload(
            mcp.call_tool(
                "correlate_replay_with_rom_table",
                {"table_id": tbl_id, "target_channels": ["afr"]},
            )
        )
        assert int(corr["samples_matched"]) >= 20, f"Unexpected correlation payload: {corr!r}"
        assert corr["axes"]["x_channel"] in {"P200", "ssm:P200"}
        assert corr["axes"]["y_channel"] in {"P8", "ssm:P8"}
        assert int(corr["hit_cells_count"]) >= 2
        assert int(corr["hits"][1][1]) >= 10, (
            f"Expected >=10 hits at (2000rpm, 1.00g/rev): {corr!r}"
        )
        assert int(corr["hits"][2][2]) >= 10, (
            f"Expected >=10 hits at (3000rpm, 1.50g/rev): {corr!r}"
        )
        total_hits = sum(sum(int(c) for c in row) for row in corr["hits"])
        assert total_hits >= 20

        # 2b. When E32 is present alongside P200, E32 takes priority over P200.
        _open_replay_and_wait(mcp, e32_mlg)
        corr_e32 = _parse_tool_payload(
            mcp.call_tool(
                "correlate_replay_with_rom_table",
                {"table_id": tbl_id, "target_channels": ["afr"]},
            )
        )
        assert int(corr_e32["samples_matched"]) >= 20, f"Unexpected E32 payload: {corr_e32!r}"
        assert corr_e32["axes"]["x_channel"] == "E32"
        assert int(corr_e32["hits"][1][0]) >= 20
    finally:
        _dismiss_active_modal_if_any(session)
