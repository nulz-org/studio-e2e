"""External sensor attach/detach RPC action handlers for the E2E bridge."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from .locators import BridgeError

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget


def _require_controller(win: QWidget) -> Any:  # noqa: ANN401
    ctrl = getattr(win, "controller", None)
    if ctrl is None:
        raise BridgeError("NOT_READY", "window controller is not available")
    return ctrl


def handle_attach_external_sensor(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    raw_interface = params.get("interface")
    if not isinstance(raw_interface, str) or not raw_interface.strip():
        raise BridgeError(
            "BAD_REQUEST",
            "attach_external_sensor requires a non-empty string 'interface'",
        )
    raw_options = params.get("options")
    if raw_options is not None and not isinstance(raw_options, dict):
        raise BridgeError("BAD_REQUEST", "attach_external_sensor 'options' must be a JSON object")
    raw_sensor_id = params.get("sensor_id")
    if raw_sensor_id is None:
        cleaned_sensor_id: str | None = None
    elif isinstance(raw_sensor_id, str) and raw_sensor_id.strip():
        cleaned_sensor_id = raw_sensor_id.strip()
    else:
        raise BridgeError(
            "BAD_REQUEST",
            "attach_external_sensor 'sensor_id' must be a non-empty string",
        )
    raw_bitrate = params.get("bitrate", 500_000)
    if isinstance(raw_bitrate, bool) or not isinstance(raw_bitrate, int):
        raise BridgeError("BAD_REQUEST", "attach_external_sensor 'bitrate' must be an integer")

    ctrl = _require_controller(win)
    from nulz.transport.base import TransportConfig  # noqa: PLC0415

    cfg = TransportConfig(
        provider_id="external-sensor",
        interface=raw_interface.strip(),
        channel=str(params.get("channel", "")),
        bitrate=raw_bitrate,
        listen_only=True,
        options=dict(raw_options) if isinstance(raw_options, dict) else {},
    )
    conn = ctrl.transport_registry.open(cfg)
    try:
        sensor_id = ctrl.attach_external_sensor(
            cfg,
            sensor_id=cleaned_sensor_id,
            connection=conn,
        )
    except Exception:
        with contextlib.suppress(Exception):
            conn.close()
        raise
    raw_port = getattr(conn, "bound_port", None)
    bound_port = raw_port if isinstance(raw_port, int) and not isinstance(raw_port, bool) else None
    return {
        "sensor_id": sensor_id,
        "bound_port": bound_port,
        "active_sensors": list(ctrl.active_external_sensors()),
    }


def handle_detach_external_sensor(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    raw_sensor_id = params.get("sensor_id")
    if not isinstance(raw_sensor_id, str) or not raw_sensor_id.strip():
        raise BridgeError(
            "BAD_REQUEST",
            "detach_external_sensor requires a non-empty string 'sensor_id'",
        )
    ctrl = _require_controller(win)
    removed = ctrl.detach_external_sensor(raw_sensor_id.strip())
    return {
        "detached": bool(removed),
        "active_sensors": list(ctrl.active_external_sensors()),
    }
