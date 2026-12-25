"""Contract tests for Phase 5 platform stubs (J2534, gs_usb, sm2, External Sensors)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.j2534_mock import build_mock_passthru
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.protocol_state import DEFAULT_VIN, SEED_KEY_XOR
from lab.virtual_ecu.rom_fixture import build_synthetic_rom_image

if TYPE_CHECKING:
    from collections.abc import Mapping


def _run_studio_python(
    python_exe: Path,
    studio_dir: Path,
    script: str,
    *,
    extra_env: Mapping[str, str] | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    if extra_env is not None:
        env.update(extra_env)

    proc = subprocess.run(
        [str(python_exe), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio subprocess failed (code={proc.returncode}, python={python_exe}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    raw = proc.stdout.strip()
    assert raw, f"expected JSON output from studio subprocess; stderr:\n{proc.stderr}"
    return json.loads(raw.splitlines()[-1])


def _assert_no_qt_imports(payload: Mapping[str, Any]) -> None:
    assert payload["pyside6_imported"] is False
    assert payload["shiboken6_imported"] is False


def _find_usb_driver_python(studio_dir: Path, studio_python: Path) -> Path | None:
    venv_python = (
        studio_dir / ".venv" / "Scripts" / "python.exe"
        if sys.platform == "win32"
        else studio_dir / ".venv" / "bin" / "python"
    )
    seen: set[str] = set()
    probe = (
        "import importlib.util, sys; "
        "ok = importlib.util.find_spec('nulz_gsusb') is not None "
        "and importlib.util.find_spec('nulz_sm2') is not None; "
        "sys.exit(0 if ok else 1)"
    )
    for cand in (studio_python, venv_python):
        if not cand.is_file():
            continue
        key = os.path.normcase(str(cand.parent.resolve() / cand.name))
        if key in seen:
            continue
        seen.add(key)
        res = subprocess.run(
            [str(cand), "-c", probe],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if res.returncode == 0:
            return cand
    return None


def _mock_passthru_output_path(tmp_path: Path) -> Path:
    if sys.platform == "win32":
        suffix = ".dll"
    elif sys.platform == "darwin":
        suffix = ".dylib"
    else:
        suffix = ".so"
    return tmp_path / f"mock_passthru{suffix}"


def _resolve_j2534_library(tmp_path: Path) -> tuple[Path, bool]:
    env_dll = os.environ.get("NULZ_E2E_MOCK_PASSTHRU_DLL", "").strip()
    if sys.platform == "win32" and env_dll:
        dll_path = Path(env_dll).resolve()
        assert dll_path.is_file(), f"NULZ_E2E_MOCK_PASSTHRU_DLL does not exist: {dll_path}"
        return dll_path, True
    out_path = _mock_passthru_output_path(tmp_path)
    try:
        built = build_mock_passthru(out_path, target="auto")
    except RuntimeError as exc:
        msg = str(exc)
        if "No POSIX C compiler found" in msg or "No 32-bit Windows C compiler found" in msg:
            pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
        raise
    return built, False


def test_j2534_transport_against_compiled_mock_passthru_and_virtual_ecu(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    lib_path, use_registry_discovery = _resolve_j2534_library(tmp_path)
    mem_addr = 0x00000100
    mem_size = 128
    write_addr = 0x00001800
    expected_mem = build_synthetic_rom_image()[mem_addr : mem_addr + mem_size]
    write_payload = bytes((i * 7 + 3) & 0xFF for i in range(128))
    target_vbat = 13.65
    target_rpm = 3150.0

    with VirtualEcuProcess(broadcast_hz=0.0) as proc:
        with proc.control_client() as ctrl:
            ctrl.set_vbat(target_vbat)
            ctrl.set_telemetry(rpm=target_rpm)

        script = f"""
import json, sys
from pathlib import Path
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.ssm import SsmProtocol
from nulz.protocols.uds import UdsProtocol
from nulz.transport.base import TransportConfig
from nulz.transport.j2534 import J2534Transport

expected_lib = Path({str(lib_path)!r}).resolve()
use_discovery = {use_registry_discovery!r}
seed_key_xor = {SEED_KEY_XOR!r}
mem_addr = {mem_addr!r}
mem_size = {mem_size!r}
write_addr = {write_addr!r}
write_payload = bytes.fromhex({write_payload.hex()!r})

transport = J2534Transport()
discovered_labels = []
channel_path = str(expected_lib)
if use_discovery:
    discovered = transport.discover()
    discovered_labels = [d.channel for d in discovered]
    matches = [
        d for d in discovered
        if Path(d.channel).resolve() == expected_lib
    ]
    assert matches, (
        f"Expected {{expected_lib}} via HKLM WOW6432Node discovery, got {{discovered_labels}}"
    )
    channel_path = matches[0].channel

# 1. Raw CAN mode: VBATT + OBD-II RPM + multi-frame VIN
can_conn = transport.open(
    TransportConfig(
        provider_id="j2534",
        interface="can",
        channel=channel_path,
        bitrate=500_000,
    )
)
try:
    can_vbatt = can_conn.read_battery_voltage()
    obd = Obd2Protocol().create_session(can_conn)
    obd.open()
    try:
        obd.select_parameters(["obd:rpm"])
        obd_sample = obd.poll_once(timeout_s=2.0)
        obd_info = obd.read_ecu_info(timeout_s=2.0)
    finally:
        obd.close()
finally:
    can_conn.close()

# 2. ISO15765 mode (hardware ISO-TP): UDS 0x22 VIN, 0x23 128B read, 0x10/0x27/0x34/0x36/0x37 write
isotp_conn = transport.open(
    TransportConfig(
        provider_id="j2534",
        interface="iso15765",
        channel=channel_path,
        bitrate=500_000,
    )
)
try:
    uds = UdsProtocol().create_session(isotp_conn, use_hardware_isotp=True)
    uds.open()
    try:
        uds_info = uds.read_ecu_info(timeout_s=2.0)
        mem_read = uds.read_memory_by_address(mem_addr, mem_size, timeout_s=2.0)
        sess_body = uds.start_diagnostic_session(0x02, timeout_s=2.0)
        seed_body = uds.uds_request(0x27, b"\\x01", timeout_s=2.0)
        key = bytes(b ^ seed_key_xor for b in seed_body[1:])
        unlock_body = uds.uds_request(0x27, b"\\x02" + key, timeout_s=2.0)
        dl_req = (
            b"\\x00\\x44"
            + write_addr.to_bytes(4, "big")
            + len(write_payload).to_bytes(4, "big")
        )
        dl_body = uds.uds_request(0x34, dl_req, timeout_s=2.0)
        td_body = uds.uds_request(0x36, b"\\x01" + write_payload, timeout_s=2.0)
        exit_body = uds.uds_request(0x37, b"", timeout_s=2.0)
        mem_after_write = uds.read_memory_by_address(write_addr, len(write_payload), timeout_s=2.0)
    finally:
        uds.close()
finally:
    isotp_conn.close()

# 3. ISO9141 mode: SSM2 0xBF ECU Init
kline_conn = transport.open(
    TransportConfig(
        provider_id="j2534",
        interface="iso9141",
        channel=channel_path,
        bitrate=4800,
    )
)
try:
    ssm = SsmProtocol().create_session(kline_conn, transport_mode="kline")
    ssm.open()
    try:
        ssm_init = ssm.ecu_init(timeout_s=2.0)
    finally:
        ssm.close()
finally:
    kline_conn.close()

payload = {{
    "discovered_labels": discovered_labels,
    "can_vbatt": can_vbatt,
    "obd_rpm": obd_sample.values["obd:rpm"],
    "obd_vin": obd_info.vin,
    "uds_vin": uds_info.vin,
    "mem_read_hex": mem_read.hex(),
    "sess_sub": sess_body[0],
    "unlock_sub": unlock_body[0],
    "dl_len_fmt": dl_body[0],
    "td_bsc": td_body[0],
    "exit_len": len(exit_body),
    "mem_after_write_hex": mem_after_write.hex(),
    "ssm_resp_first_byte": ssm_init.raw[0],
    "ssm_ecu_id": ssm_init.ecu_id,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""
        data = _run_studio_python(
            studio_python,
            studio_dir,
            script,
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": proc.address},
        )
        with proc.control_client() as ctrl:
            stats = ctrl.get_stats()["stats"]

    assert abs(data["can_vbatt"] - target_vbat) < 0.05
    assert abs(data["obd_rpm"] - target_rpm) <= 1.0
    assert data["obd_vin"] == DEFAULT_VIN
    assert data["uds_vin"] == DEFAULT_VIN
    assert bytes.fromhex(data["mem_read_hex"]) == expected_mem
    assert data["sess_sub"] == 0x02
    assert data["unlock_sub"] == 0x02
    assert data["dl_len_fmt"] == 0x20
    assert data["td_bsc"] == 0x01
    assert data["exit_len"] == 0
    assert bytes.fromhex(data["mem_after_write_hex"]) == write_payload
    assert stats["flash_writes_committed"] == 1
    assert data["ssm_resp_first_byte"] == 0xFF
    assert data["ssm_ecu_id"] == "E2E5594E01"
    _assert_no_qt_imports(data)


def test_external_sensor_parsers_and_udp_transport_against_studio(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    script = """
import json, math, sys, time
from lab.external_sensors.emitters import (
    UdpJsonSensorEmitter,
    encode_aem_uego_serial_line,
    encode_aem_xseries_can_frame,
    encode_innovate_mts_packet,
    encode_nmea_gga,
    encode_nmea_rmc,
)
from nulz.model import FrameRecord
from nulz.transport.base import TransportConfig
from nulz.transport.external_sensors import (
    AemUegoSerialParser,
    AemXSeriesCanParser,
    ExternalSensorTransport,
    InnovateMtsParser,
    NmeaGpsParser,
)

uego = AemUegoSerialParser()
uego_samples = uego.feed_bytes(encode_aem_uego_serial_line(12.34), now=1.0)
assert len(uego_samples) == 1
uego_vals = uego_samples[0].values

mts = InnovateMtsParser()
mts_ok = mts.feed_bytes(encode_innovate_mts_packet(0.85, status=0, af_mult=14.7), now=2.0)
mts_fault = mts.feed_bytes(encode_innovate_mts_packet(0.85, status=2, af_mult=14.7), now=2.1)
assert len(mts_ok) == 1 and len(mts_fault) == 1

gps = NmeaGpsParser()
gps_stream = (
    encode_nmea_rmc(37.7749, -122.4194, 54.0, 180.5, active=True)
    + encode_nmea_gga(37.7749, -122.4194, 123.4, sats=11, fix_quality=1)
    + encode_nmea_rmc(37.7749, -122.4194, 0.0, 0.0, active=False)
)
gps_samples = gps.feed_bytes(gps_stream, now=3.0)
assert len(gps_samples) == 3

xseries = AemXSeriesCanParser()
ok_id, ok_data = encode_aem_xseries_can_frame(
    0.88, o2_pct=2.5, vbat_v=14.1, valid=True, fault=False
)
bad_id, bad_data = encode_aem_xseries_can_frame(
    0.88, o2_pct=2.5, vbat_v=13.9, valid=True, fault=True
)
xs_ok = xseries.feed_can_frame(
    FrameRecord(
        arbitration_id=ok_id,
        data=ok_data,
        timestamp=4.0,
        received_monotonic=4.0,
        is_extended_id=True,
    )
)
xs_fault = xseries.feed_can_frame(
    FrameRecord(
        arbitration_id=bad_id,
        data=bad_data,
        timestamp=4.1,
        received_monotonic=4.1,
        is_extended_id=True,
    )
)
assert len(xs_ok) == 1 and len(xs_fault) == 1

conn = ExternalSensorTransport().open(
    TransportConfig(
        provider_id="external-sensor",
        interface="udp_json",
        channel="127.0.0.1:0",
    )
)
udp_vals = {}
try:
    port = conn.bound_port
    assert port is not None and port > 0
    expected_udp = {"wb_afr": 12.65, "oil_press_kpa": 415.2}
    with UdpJsonSensorEmitter("127.0.0.1", port, expected_udp, hz=25.0) as emitter:
        emitter.send_once()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            for sample in conn.poll_samples(timeout_s=0.1):
                udp_vals.update(sample.values)
            if "ext:wb_afr" in udp_vals and "ext:oil_press_kpa" in udp_vals:
                break
finally:
    conn.close()

payload = {
    "uego_afr": uego_vals["ext:wb_afr"],
    "uego_lambda": uego_vals["ext:wb_lambda"],
    "mts_ok_status": mts_ok[0].values["ext:wb_status"],
    "mts_ok_lambda": mts_ok[0].values["ext:wb_lambda"],
    "mts_ok_afr": mts_ok[0].values["ext:wb_afr"],
    "mts_fault_status": mts_fault[0].values["ext:wb_status"],
    "mts_fault_lambda_nan": math.isnan(mts_fault[0].values["ext:wb_lambda"]),
    "mts_fault_afr_nan": math.isnan(mts_fault[0].values["ext:wb_afr"]),
    "gps_rmc": gps_samples[0].values,
    "gps_gga": gps_samples[1].values,
    "gps_inactive_fix": gps_samples[2].values["ext:gps_fix"],
    "gps_inactive_lat_nan": math.isnan(gps_samples[2].values["ext:gps_lat"]),
    "xs_ok": xs_ok[0].values,
    "xs_fault_lambda_nan": math.isnan(xs_fault[0].values["ext:wb_lambda"]),
    "xs_fault_afr_nan": math.isnan(xs_fault[0].values["ext:wb_afr"]),
    "xs_fault_o2_nan": math.isnan(xs_fault[0].values["ext:wb_o2_pct"]),
    "xs_fault_vbat": xs_fault[0].values["ext:wb_vbat"],
    "udp_vals": udp_vals,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}
print(json.dumps(payload))
"""
    data = _run_studio_python(studio_python, studio_dir, script)

    assert data["uego_afr"] == 12.34
    assert data["uego_lambda"] == round(12.34 / 14.7, 4)

    assert data["mts_ok_status"] == 0.0
    assert data["mts_ok_lambda"] == 0.85
    assert data["mts_ok_afr"] == round(0.85 * 14.7, 3)
    assert data["mts_fault_status"] == 2.0
    assert data["mts_fault_lambda_nan"] is True
    assert data["mts_fault_afr_nan"] is True

    rmc = data["gps_rmc"]
    gga = data["gps_gga"]
    assert rmc["ext:gps_fix"] == 1.0
    assert abs(rmc["ext:gps_lat"] - 37.7749) < 1e-4
    assert abs(rmc["ext:gps_lon"] - (-122.4194)) < 1e-4
    assert abs(rmc["ext:gps_speed_kmh"] - 54.0 * 1.852) < 1e-2
    assert rmc["ext:gps_course_deg"] == 180.5
    assert gga["ext:gps_fix"] == 1.0
    assert abs(gga["ext:gps_lat"] - 37.7749) < 1e-4
    assert abs(gga["ext:gps_lon"] - (-122.4194)) < 1e-4
    assert gga["ext:gps_alt_m"] == 123.4
    assert gga["ext:gps_sats"] == 11.0
    assert data["gps_inactive_fix"] == 0.0
    assert data["gps_inactive_lat_nan"] is True

    xs_ok = data["xs_ok"]
    assert xs_ok["ext:wb_lambda"] == 0.88
    assert xs_ok["ext:wb_afr"] == round(0.88 * 14.7, 3)
    assert xs_ok["ext:wb_o2_pct"] == 2.5
    assert xs_ok["ext:wb_vbat"] == 14.1
    assert data["xs_fault_lambda_nan"] is True
    assert data["xs_fault_afr_nan"] is True
    assert data["xs_fault_o2_nan"] is True
    assert data["xs_fault_vbat"] == 13.9

    assert data["udp_vals"]["ext:wb_afr"] == 12.65
    assert data["udp_vals"]["ext:oil_press_kpa"] == 415.2
    _assert_no_qt_imports(data)


def test_usb_stubs_with_real_gs_usb_and_sm2_drivers_against_virtual_ecu(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    usb_python = _find_usb_driver_python(studio_dir, studio_python)
    if usb_python is None:
        reason = "nulz_gsusb / nulz_sm2 not installed in studio python environments"
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    mem_addr = 0x00000100
    mem_size = 128
    expected_mem = build_synthetic_rom_image()[mem_addr : mem_addr + mem_size]
    gs_rpm = 2850.0
    sm2_vbat = 13.85
    sm2_rpm = 3325.0

    with VirtualEcuProcess(broadcast_hz=0.0) as proc:
        script = f"""
import json, sys
import nulz_sm2
from lab.usb_stubs.gs_usb_stub import VirtualGsUsbDevice
from lab.usb_stubs.sm2_stub import VirtualSm2UsbDevice
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.ssm import SsmProtocol
from nulz.protocols.uds import UdsProtocol
from nulz.transport.base import TransportConfig, TransportError
from nulz.transport.gs_usb import GsUsbTransport, NativeGsUsbBus
from nulz.transport.sm2 import Sm2Transport

ecu_addr = {proc.address!r}
mem_addr = {mem_addr!r}
mem_size = {mem_size!r}
gs_rpm = {gs_rpm!r}
sm2_vbat = {sm2_vbat!r}
sm2_rpm = {sm2_rpm!r}

ctrl = VirtualEcuControlClient.from_addr(ecu_addr)
try:
    # 1. gs_usb normal mode: real NativeGsUsbBus + CandleLightIsoTpTransport + NRC 0x78
    ctrl.reset()
    ctrl.set_telemetry(rpm=gs_rpm)
    ctrl.set_fault(nrc78_sid=0x09, nrc78_count=2)
    gs_holder = {{}}

    def gs_bus_factory(**kwargs):
        dev = VirtualGsUsbDevice(ecu_addr=ecu_addr, enable_hw_isotp=True)
        gs_holder["dev"] = dev
        return NativeGsUsbBus(device=dev, release_fn=dev.close, **kwargs)

    gs_conn = GsUsbTransport(bus_factory=gs_bus_factory).open(
        TransportConfig(
            provider_id="gs_usb",
            interface="can",
            channel="0",
            bitrate=500_000,
            listen_only=False,
        )
    )
    try:
        gs_atomic_isotp = gs_conn.prefers_atomic_isotp_request
        nrc_before_gs = ctrl.get_stats()["stats"]["nrc78_emitted"]
        obd = Obd2Protocol().create_session(gs_conn)
        obd.open()
        try:
            obd.select_parameters(["obd:rpm"])
            gs_sample = obd.poll_once(timeout_s=2.0)
            gs_info = obd.read_ecu_info(timeout_s=2.0)
        finally:
            obd.close()
        nrc_after_gs = ctrl.get_stats()["stats"]["nrc78_emitted"]

        gs_holder["dev"].simulate_disconnect()
        gs_recv_failed = False
        try:
            gs_conn.recv_frame(timeout_s=0.1)
        except TransportError:
            gs_recv_failed = True
        gs_send_failed = False
        try:
            gs_conn.send_frame(0x123, b"\\x01\\x02")
        except TransportError:
            gs_send_failed = True
    finally:
        gs_conn.close()

    # 2. gs_usb listen-only mode rejects TX with TransportError
    gs_lo_holder = {{}}

    def gs_lo_bus_factory(**kwargs):
        dev = VirtualGsUsbDevice(ecu_addr=ecu_addr, enable_hw_isotp=True)
        gs_lo_holder["dev"] = dev
        return NativeGsUsbBus(device=dev, release_fn=dev.close, **kwargs)

    gs_lo_conn = GsUsbTransport(bus_factory=gs_lo_bus_factory).open(
        TransportConfig(
            provider_id="gs_usb",
            interface="can",
            channel="0",
            bitrate=500_000,
            listen_only=True,
        )
    )
    try:
        gs_lo_flag = gs_lo_holder["dev"].listen_only
        gs_lo_tx_rejected = False
        try:
            gs_lo_conn.send_frame(0x7E0, b"\\x02\\x01\\x0c\\x00\\x00\\x00\\x00\\x00")
        except TransportError:
            gs_lo_tx_rejected = True
    finally:
        gs_lo_conn.close()

    # 3. sm2 CAN, ISO15765 (with NRC 0x78), ISO9141, and disconnect handling
    sm2_holder = {{}}

    def sm2_device_factory(_open_kwargs):
        dev = VirtualSm2UsbDevice(ecu_addr=ecu_addr)
        sm2_holder["dev"] = dev
        usb_tx = nulz_sm2.Sm2UsbTransport(
            dev,
            chunk_size=dev.chunk_size,
            owns_device=True,
            close_device=dev.close,
        )
        return nulz_sm2.Sm2Device(usb_tx, auto_init=True)

    sm2_provider = Sm2Transport(device_factory=sm2_device_factory)

    ctrl.reset()
    ctrl.set_vbat(sm2_vbat)
    ctrl.set_telemetry(rpm=sm2_rpm)
    sm2_can = sm2_provider.open(
        TransportConfig(
            provider_id="sm2",
            interface="can",
            channel="0",
            bitrate=500_000,
        )
    )
    try:
        sm2_vbatt_read = sm2_can.read_battery_voltage()
        obd_sm2 = Obd2Protocol().create_session(sm2_can)
        obd_sm2.open()
        try:
            obd_sm2.select_parameters(["obd:rpm"])
            sm2_obd_sample = obd_sm2.poll_once(timeout_s=2.0)
        finally:
            obd_sm2.close()
    finally:
        sm2_can.close()

    ctrl.set_fault(nrc78_sid=0x23, nrc78_count=1)
    sm2_isotp = sm2_provider.open(
        TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            bitrate=500_000,
        )
    )
    try:
        nrc_before_sm2 = ctrl.get_stats()["stats"]["nrc78_emitted"]
        uds_sm2 = UdsProtocol().create_session(sm2_isotp)
        uds_sm2.open()
        try:
            sm2_uds_info = uds_sm2.read_ecu_info(timeout_s=2.0)
            sm2_mem = uds_sm2.read_memory_by_address(mem_addr, mem_size, timeout_s=2.0)
        finally:
            uds_sm2.close()
        nrc_after_sm2 = ctrl.get_stats()["stats"]["nrc78_emitted"]

        sm2_holder["dev"].simulate_disconnect()
        sm2_disconnect_raised = False
        try:
            sm2_isotp.read_battery_voltage()
        except TransportError:
            sm2_disconnect_raised = True
    finally:
        sm2_isotp.close()

    sm2_kline = sm2_provider.open(
        TransportConfig(
            provider_id="sm2",
            interface="iso9141",
            channel="0",
            bitrate=4800,
            options={{"no_checksum": True}},
        )
    )
    try:
        ssm_sm2 = SsmProtocol().create_session(sm2_kline, transport_mode="kline")
        ssm_sm2.open()
        try:
            sm2_ssm_init = ssm_sm2.ecu_init(timeout_s=2.0)
        finally:
            ssm_sm2.close()
    finally:
        sm2_kline.close()
finally:
    ctrl.close()

payload = {{
    "gs_atomic_isotp": gs_atomic_isotp,
    "gs_rpm": gs_sample.values["obd:rpm"],
    "gs_vin": gs_info.vin,
    "gs_nrc78_delta": nrc_after_gs - nrc_before_gs,
    "gs_recv_failed": gs_recv_failed,
    "gs_send_failed": gs_send_failed,
    "gs_lo_flag": gs_lo_flag,
    "gs_lo_tx_rejected": gs_lo_tx_rejected,
    "sm2_vbatt": sm2_vbatt_read,
    "sm2_rpm": sm2_obd_sample.values["obd:rpm"],
    "sm2_uds_vin": sm2_uds_info.vin,
    "sm2_mem_hex": sm2_mem.hex(),
    "sm2_nrc78_delta": nrc_after_sm2 - nrc_before_sm2,
    "sm2_disconnect_raised": sm2_disconnect_raised,
    "sm2_ssm_first_byte": sm2_ssm_init.raw[0],
    "sm2_ssm_ecu_id": sm2_ssm_init.ecu_id,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
    "shiboken6_imported": any(k == "shiboken6" or k.startswith("shiboken6.") for k in sys.modules),
}}
print(json.dumps(payload))
"""
        data = _run_studio_python(usb_python, studio_dir, script)

    assert data["gs_atomic_isotp"] is True
    assert abs(data["gs_rpm"] - gs_rpm) <= 1.0
    assert data["gs_vin"] == DEFAULT_VIN
    assert data["gs_nrc78_delta"] == 2
    assert data["gs_recv_failed"] is True
    assert data["gs_send_failed"] is True
    assert data["gs_lo_flag"] is True
    assert data["gs_lo_tx_rejected"] is True

    assert abs(data["sm2_vbatt"] - sm2_vbat) < 0.05
    assert abs(data["sm2_rpm"] - sm2_rpm) <= 1.0
    assert data["sm2_uds_vin"] == DEFAULT_VIN
    assert bytes.fromhex(data["sm2_mem_hex"]) == expected_mem
    assert data["sm2_nrc78_delta"] == 1
    assert data["sm2_disconnect_raised"] is True
    assert data["sm2_ssm_first_byte"] == 0xFF
    assert data["sm2_ssm_ecu_id"] == "E2E5594E01"
    _assert_no_qt_imports(data)
