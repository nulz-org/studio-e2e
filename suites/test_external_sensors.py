"""Live out-of-process E2E tests for external auxiliary sensors."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.bridge_client import BridgeError
from lab.external_sensors import (
    PtySerialEmitter,
    UdpJsonSensorEmitter,
    encode_aem_uego_serial_line,
    encode_aem_xseries_can_frame,
    encode_innovate_mts_packet,
    encode_nmea_gga,
    encode_nmea_rmc,
)
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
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


def _snapshot_values(mcp: McpHttpClient, channels: list[str]) -> dict[str, Any]:
    snap = _parse_tool_payload(mcp.call_tool("get_live_snapshot", {"channels": channels}))
    raw_vals = snap.get("values")
    return raw_vals if isinstance(raw_vals, dict) else {}


def _is_close_number(val: object, target: float, abs_tol: float) -> bool:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return False
    return math.isclose(float(val), target, abs_tol=abs_tol)


def _is_missing_or_nonfinite(val: object) -> bool:
    if val is None:
        return True
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return not math.isfinite(float(val))
    return False


def _wait_for_channels(
    mcp: McpHttpClient,
    expected: dict[str, float],
    *,
    tolerances: dict[str, float],
    on_poll: Callable[[], object] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    channels = list(expected.keys())
    last_values: dict[str, Any] = {}

    def _matches() -> bool:
        nonlocal last_values
        if on_poll is not None:
            on_poll()
        last_values = _snapshot_values(mcp, channels)
        return all(
            _is_close_number(last_values.get(ch), target, tolerances[ch])
            for ch, target in expected.items()
        )

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"external sensor channels {expected!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for channels {expected!r}; last={last_values!r}"
        ) from exc
    return last_values


def _active_external_sensors(mcp: McpHttpClient) -> list[str]:
    info = _parse_tool_payload(mcp.call_tool("get_protocol_info", {}))
    raw = info.get("active_external_sensors")
    return [str(item) for item in raw] if isinstance(raw, list) else []


def test_udp_json_external_sensor_streams_and_detaches(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    attach = client.attach_external_sensor("udp_json", "127.0.0.1:0")
    sensor_id = str(attach["sensor_id"])
    bound_port = attach["bound_port"]
    assert isinstance(bound_port, int) and bound_port > 0
    assert sensor_id in attach["active_sensors"]

    with UdpJsonSensorEmitter(
        "127.0.0.1",
        bound_port,
        {"wb_afr": 12.6, "oil_press_kpa": 415.0},
        hz=20.0,
    ):
        _wait_until(
            lambda: sensor_id in _active_external_sensors(mcp),
            timeout=10.0,
            description=f"sensor {sensor_id!r} listed in get_protocol_info",
        )
        _wait_for_channels(
            mcp,
            {"ext:wb_afr": 12.6, "ext:oil_press_kpa": 415.0},
            tolerances={"ext:wb_afr": 0.05, "ext:oil_press_kpa": 0.5},
        )

    settings_path = session.config_dir / "settings.json"
    assert settings_path.is_file()
    settings_text = settings_path.read_text(encoding="utf-8")
    assert "external_sensors" not in settings_text

    detached = client.detach_external_sensor(sensor_id)
    assert detached["detached"] is True
    assert sensor_id not in detached["active_sensors"]
    _wait_until(
        lambda: sensor_id not in _active_external_sensors(mcp),
        timeout=10.0,
        description=f"sensor {sensor_id!r} removed from get_protocol_info",
    )


def test_aem_xseries_can_external_sensor_over_virtual_ecu(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        client.click({"ui_id": "shell.btn.connect"})

        mcp = session.mcp_http()
        mcp.initialize()

        def _is_connected() -> bool:
            conn = _parse_tool_payload(
                mcp.call_tool("get_dashboard_state", {"section": "connection"})
            ).get("connection")
            if not isinstance(conn, dict):
                return False
            return bool(
                conn.get("mode") == "live" and conn.get("transport_provider") == "e2e-virtual-can"
            )

        _wait_until(_is_connected, timeout=10.0, description="live VirtualECU connection")

        attach = client.attach_external_sensor("aem_xseries_can", "0x180")
        sensor_id = str(attach["sensor_id"])
        assert sensor_id in _active_external_sensors(mcp)

        try:
            valid_id, valid_payload = encode_aem_xseries_can_frame(0.8800, o2_pct=0.0, vbat_v=13.7)
            _wait_for_channels(
                mcp,
                {
                    "ext:wb_lambda": 0.88,
                    "ext:wb_afr": 12.936,
                    "ext:wb_vbat": 13.7,
                },
                tolerances={
                    "ext:wb_lambda": 0.002,
                    "ext:wb_afr": 0.02,
                    "ext:wb_vbat": 0.05,
                },
                on_poll=lambda: ctrl.inject_frame(valid_id, valid_payload, is_extended_id=True),
            )

            fault_id, fault_payload = encode_aem_xseries_can_frame(
                0.8800,
                o2_pct=0.0,
                vbat_v=13.5,
                valid=True,
                fault=True,
            )
            last_fault_vals: dict[str, Any] = {}

            def _fault_applied() -> bool:
                nonlocal last_fault_vals
                ctrl.inject_frame(fault_id, fault_payload, is_extended_id=True)
                last_fault_vals = _snapshot_values(
                    mcp,
                    ["ext:wb_lambda", "ext:wb_afr", "ext:wb_vbat"],
                )
                return bool(
                    _is_missing_or_nonfinite(last_fault_vals.get("ext:wb_lambda"))
                    and _is_missing_or_nonfinite(last_fault_vals.get("ext:wb_afr"))
                    and _is_close_number(last_fault_vals.get("ext:wb_vbat"), 13.5, 0.05)
                )

            try:
                _wait_until(
                    _fault_applied,
                    timeout=10.0,
                    poll_interval=0.1,
                    description="AEM X-Series fault frame clearing lambda/AFR",
                )
            except TimeoutError as exc:
                raise AssertionError(
                    f"Timed out waiting for AEM fault state; last={last_fault_vals!r}"
                ) from exc
        finally:
            client.detach_external_sensor(sensor_id)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="PTY serial external sensors require POSIX PTY support",
)
def test_pty_serial_external_sensors_when_pyserial_available(
    studio_launcher: Callable[..., StudioSession],
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    if studio_bin is None:
        probe = subprocess.run(
            [str(studio_python), "-c", "import serial"],
            capture_output=True,
            check=False,
            timeout=10.0,
        )
        if probe.returncode != 0:
            pytest.skip(f"pyserial is not installed in {studio_python}")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    session = studio_launcher(demo=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    with PtySerialEmitter(lambda: encode_aem_uego_serial_line(13.25), hz=20.0) as emitter:
        try:
            attach = client.attach_external_sensor(
                "aem_uego_serial",
                emitter.slave_path,
                bitrate=9600,
            )
        except BridgeError as exc:
            if studio_bin is not None and "pyserial is not installed" in str(exc).lower():
                pytest.skip(f"pyserial is not installed in packaged studio {studio_bin}")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
            raise
        sensor_id = str(attach["sensor_id"])
        try:
            _wait_for_channels(
                mcp,
                {"ext:wb_afr": 13.25, "ext:wb_lambda": 13.25 / 14.7},
                tolerances={"ext:wb_afr": 0.05, "ext:wb_lambda": 0.01},
            )
        finally:
            client.detach_external_sensor(sensor_id)

    with PtySerialEmitter(
        lambda: encode_innovate_mts_packet(0.85, status=0, af_mult=14.7),
        hz=20.0,
    ) as emitter:
        attach = client.attach_external_sensor(
            "innovate_mts",
            emitter.slave_path,
            bitrate=19200,
        )
        sensor_id = str(attach["sensor_id"])
        try:
            _wait_for_channels(
                mcp,
                {"ext:wb_lambda": 0.85, "ext:wb_afr": 0.85 * 14.7},
                tolerances={"ext:wb_lambda": 0.01, "ext:wb_afr": 0.05},
            )
        finally:
            client.detach_external_sensor(sensor_id)

    with PtySerialEmitter(
        lambda: (
            encode_nmea_rmc(37.7749, -122.4194, 54.0, 90.0)
            + encode_nmea_gga(37.7749, -122.4194, 120.5)
        ),
        hz=10.0,
    ) as emitter:
        attach = client.attach_external_sensor(
            "nmea_gps",
            emitter.slave_path,
            bitrate=9600,
        )
        sensor_id = str(attach["sensor_id"])
        try:
            _wait_for_channels(
                mcp,
                {"ext:gps_lat": 37.7749, "ext:gps_speed_kmh": 54.0 * 1.852},
                tolerances={"ext:gps_lat": 0.001, "ext:gps_speed_kmh": 0.2},
            )
        finally:
            client.detach_external_sensor(sensor_id)
