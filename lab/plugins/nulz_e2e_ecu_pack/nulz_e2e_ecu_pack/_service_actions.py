"""Plugin API v1.1 ServiceActionProvider for ``nulz.e2e.ecu_pack``."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    NegativeResponseError,
    ProtocolSession,
    ServiceActionError,
    ServiceActionParamChoice,
    ServiceActionParamSpec,
    ServiceActionPrecondition,
    ServiceActionPreconditionResult,
    ServiceActionProvider,
    ServiceActionResult,
    ServiceActionSpec,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "ACTION_FAULT_INJECTION",
    "ACTION_IDLE_RPM_TRIM",
    "ACTION_THROTTLE_RELEARN",
    "SERVICE_AUDIT_ENV_VAR",
    "E2EServiceActionProvider",
]

SERVICE_AUDIT_ENV_VAR = "NULZ_E2E_SERVICE_AUDIT_PATH"

ACTION_IDLE_RPM_TRIM = "e2e.idle_rpm_trim"
ACTION_THROTTLE_RELEARN = "e2e.throttle_relearn"
ACTION_FAULT_INJECTION = "e2e.fault_injection_routine"

_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"
_DBC_COOLANT_KEY = "dbc:telemetryframe.coolant_temp"
_MUTEX_IDLE_CONTROL = "idle_control"
_AUDIT_LOCK = threading.Lock()


def _append_audit_event(event: Mapping[str, Any]) -> None:
    raw_path = os.environ.get(SERVICE_AUDIT_ENV_VAR, "").strip()
    if not raw_path:
        return
    path = Path(raw_path)
    line = json.dumps(dict(event), sort_keys=True) + "\n"
    with _AUDIT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()


def _uds_start_session(session: ProtocolSession, sub_fn: int, timeout_s: float) -> str:
    start_fn = getattr(session, "start_diagnostic_session", None)
    if callable(start_fn):
        resp = start_fn(sub_fn, timeout_s=timeout_s)
        if isinstance(resp, (bytes, bytearray)):
            return bytes(resp).hex(" ").upper()
    return ""


def _uds_read_session_mode(session: ProtocolSession, timeout_s: float) -> str:
    read_did = getattr(session, "read_did", None)
    if callable(read_did):
        raw = read_did(0xF186, timeout_s=timeout_s)
        if isinstance(raw, (bytes, bytearray)) and raw:
            return f"0x{raw[0]:02X}"
    return "0x03"


def _uds_tester_present(session: ProtocolSession, timeout_s: float) -> None:
    tp_fn = getattr(session, "tester_present", None)
    if callable(tp_fn):
        tp_fn(suppress_response=False, timeout_s=timeout_s)


def _normalize_live_values(live_values: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(live_values)
    if _DBC_RPM_KEY not in normalized:
        for alias in ("engine_rpm", "rpm"):
            if alias in normalized and normalized[alias] is not None:
                normalized[_DBC_RPM_KEY] = normalized[alias]
                break
    if _DBC_COOLANT_KEY not in normalized:
        for alias in ("coolant_temp", "coolant_temp_c", "coolant"):
            if alias in normalized and normalized[alias] is not None:
                normalized[_DBC_COOLANT_KEY] = normalized[alias]
                break
    return normalized


def _build_action_specs() -> tuple[ServiceActionSpec, ...]:
    return (
        ServiceActionSpec(
            action_id=ACTION_IDLE_RPM_TRIM,
            name="Idle RPM Trim Override",
            category="active_test",
            target_id="e2e.uds.ecu",
            description=(
                "Safe active test adjusting target idle RPM trim with live updates, "
                "status polling, keepalive, and engine-state preconditions."
            ),
            group="Idle Control",
            mutex_group=_MUTEX_IDLE_CONTROL,
            parameters=(
                ServiceActionParamSpec(
                    name="rpm_offset",
                    label="RPM Offset",
                    kind="int",
                    default=150,
                    min_value=-200,
                    max_value=500,
                    step=25,
                    unit="RPM",
                    description="Target idle speed offset in RPM",
                ),
                ServiceActionParamSpec(
                    name="trim_gain",
                    label="Trim Gain",
                    kind="float",
                    default=1.0,
                    min_value=0.5,
                    max_value=2.0,
                    step=0.1,
                    unit="x",
                    description="Proportional idle trim multiplier",
                ),
            ),
            preconditions=(
                ServiceActionPrecondition(
                    precondition_id="rpm_max",
                    label="Engine Speed <= 3000 RPM",
                    description="Engine must be idling below 3000 RPM",
                    channel_key=_DBC_RPM_KEY,
                    max_value=3000.0,
                    blocking=True,
                ),
                ServiceActionPrecondition(
                    precondition_id="coolant_min",
                    label="Coolant Temp >= 60 C",
                    description="Engine coolant must be warmed up to at least 60 C",
                    channel_key=_DBC_COOLANT_KEY,
                    min_value=60.0,
                    blocking=True,
                ),
            ),
            requires_confirmation=False,
            commits_nvm=False,
            requires_keepalive=True,
            keepalive_interval_s=0.2,
            supports_update=True,
            supports_poll=True,
            poll_interval_s=0.6,
            timeout_s=3.0,
            order=10,
        ),
        ServiceActionSpec(
            action_id=ACTION_THROTTLE_RELEARN,
            name="Throttle Body Relearn",
            category="work_support",
            target_id="e2e.uds.ecu",
            description=(
                "Confirmed work-support routine storing learned electronic throttle endpoints "
                "in ECU NVM while sharing the idle_control mutex group."
            ),
            group="Idle Control",
            mutex_group=_MUTEX_IDLE_CONTROL,
            parameters=(
                ServiceActionParamSpec(
                    name="mode",
                    label="Calibration Mode",
                    kind="enum",
                    default="standard",
                    choices=(
                        ServiceActionParamChoice("standard", "Standard Relearn"),
                        ServiceActionParamChoice("full", "Full Calibration"),
                    ),
                    description="Throttle relearn procedure profile",
                ),
            ),
            preconditions=(
                ServiceActionPrecondition(
                    precondition_id="ign_on_eng_off",
                    label="Ignition ON, Engine OFF",
                    description="Confirm key ON with engine stopped before running relearn",
                    blocking=False,
                    manual=True,
                ),
            ),
            safety_warning=(
                "Engine must be OFF with ignition ON. "
                "Commits learned throttle endpoints to persistent ECU NVM."
            ),
            requires_confirmation=True,
            commits_nvm=True,
            requires_keepalive=True,
            keepalive_interval_s=0.25,
            supports_update=True,
            supports_poll=True,
            poll_interval_s=0.6,
            timeout_s=3.0,
            order=20,
        ),
        ServiceActionSpec(
            action_id=ACTION_FAULT_INJECTION,
            name="Fault Injection Routine",
            category="routine",
            target_id="e2e.uds.ecu",
            description=(
                "Deterministic routine exercising error handling, NRC 0x23 formatting, "
                "and guaranteed stop_action cleanup."
            ),
            group="Diagnostics",
            parameters=(
                ServiceActionParamSpec(
                    name="failure_mode",
                    label="Failure Mode",
                    kind="enum",
                    default="runtime_error",
                    choices=(
                        ServiceActionParamChoice("runtime_error", "Raise Runtime Error on Start"),
                        ServiceActionParamChoice("nrc23", "Simulate NRC 0x23 (Not Complete)"),
                        ServiceActionParamChoice("oneshot_ok", "Complete Immediately"),
                    ),
                    description="Select deterministic routine outcome",
                ),
            ),
            requires_confirmation=False,
            commits_nvm=False,
            requires_keepalive=False,
            supports_update=False,
            supports_poll=False,
            timeout_s=3.0,
            order=30,
        ),
    )


class E2EServiceActionProvider(ServiceActionProvider):
    """VirtualECU-backed ServiceActionProvider exercising all Plugin API v1.1 lifecycles."""

    provider_id = "e2e.service_actions"
    display_name = "E2E Virtual ECU Service Actions"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._specs = _build_action_specs()
        self._state: dict[str, dict[str, Any]] = {}
        self.stop_counts: dict[str, int] = {}
        self.keepalive_counts: dict[str, int] = {}

    def actions(self) -> Sequence[ServiceActionSpec]:
        return self._specs

    def check_preconditions(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        live_values: Mapping[str, Any] | None = None,
    ) -> tuple[ServiceActionPreconditionResult, ...]:
        normalized = _normalize_live_values(live_values or {})
        return super().check_preconditions(session, action_id, live_values=normalized)

    def start_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        confirmed: bool = False,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        eff_timeout = 2.0 if timeout_s is None else float(timeout_s)
        if action_id == ACTION_IDLE_RPM_TRIM:
            raw_hex = _uds_start_session(session, 0x03, eff_timeout)
            rpm_offset = int(params.get("rpm_offset", 150))
            trim_gain = float(params.get("trim_gain", 1.0))
            with self._lock:
                self._state[action_id] = {
                    "rpm_offset": rpm_offset,
                    "trim_gain": trim_gain,
                    "poll_count": 0,
                    "keepalive_count": 0,
                }
            values: dict[str, Any] = {
                "rpm_offset": rpm_offset,
                "trim_gain": trim_gain,
                "poll_count": 0,
                "keepalive_count": 0,
                "session_mode": "0x03",
                "state": "active",
            }
            _append_audit_event(
                {
                    "event": "start",
                    "action_id": action_id,
                    "params": dict(params),
                    "ts": time.monotonic(),
                }
            )
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message=f"Idle trim active ({rpm_offset:+d} RPM, gain {trim_gain:.1f}x)",
                values=values,
                raw_hex=raw_hex,
                completed=False,
            )

        if action_id == ACTION_THROTTLE_RELEARN:
            if not confirmed:
                raise ServiceActionError("Throttle Body Relearn requires confirmation")
            raw_hex = _uds_start_session(session, 0x03, eff_timeout)
            mode = str(params.get("mode", "standard"))
            with self._lock:
                self._state[action_id] = {
                    "mode": mode,
                    "poll_count": 0,
                    "keepalive_count": 0,
                }
            values = {
                "mode": mode,
                "poll_count": 0,
                "keepalive_count": 0,
                "nvm_staged": True,
                "session_mode": "0x03",
                "state": "learning",
            }
            _append_audit_event(
                {
                    "event": "start",
                    "action_id": action_id,
                    "params": dict(params),
                    "confirmed": confirmed,
                    "ts": time.monotonic(),
                }
            )
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message=f"Throttle relearn running ({mode})",
                values=values,
                raw_hex=raw_hex,
                completed=False,
            )

        if action_id == ACTION_FAULT_INJECTION:
            failure_mode = str(params.get("failure_mode", "runtime_error"))
            _append_audit_event(
                {
                    "event": "start",
                    "action_id": action_id,
                    "params": dict(params),
                    "ts": time.monotonic(),
                }
            )
            if failure_mode == "oneshot_ok":
                _uds_tester_present(session, eff_timeout)
                return ServiceActionResult(
                    action_id=action_id,
                    status="completed",
                    message="Fault injection routine completed",
                    values={"failure_mode": failure_mode, "outcome": "ok"},
                    completed=True,
                )
            _uds_start_session(session, 0x03, eff_timeout)
            if failure_mode == "nrc23":
                raise NegativeResponseError(0x31, 0x23, "simulated routine not complete")
            raise ServiceActionError("Simulated routine failure after start")

        raise ServiceActionError(f"Unknown E2E service action: {action_id!r}")

    def update_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        eff_timeout = 2.0 if timeout_s is None else float(timeout_s)
        _uds_tester_present(session, eff_timeout)
        with self._lock:
            state = self._state.get(action_id)
            if state is None:
                raise ServiceActionError(f"Service action {action_id!r} is not active")
            if action_id == ACTION_IDLE_RPM_TRIM:
                state["rpm_offset"] = int(params.get("rpm_offset", state["rpm_offset"]))
                state["trim_gain"] = float(params.get("trim_gain", state["trim_gain"]))
                values: dict[str, Any] = {
                    "rpm_offset": state["rpm_offset"],
                    "trim_gain": state["trim_gain"],
                    "poll_count": state["poll_count"],
                    "keepalive_count": state["keepalive_count"],
                    "session_mode": "0x03",
                    "state": "updated",
                }
                msg = (
                    f"Idle trim updated ({state['rpm_offset']:+d} RPM, "
                    f"gain {state['trim_gain']:.1f}x)"
                )
            elif action_id == ACTION_THROTTLE_RELEARN:
                state["mode"] = str(params.get("mode", state["mode"]))
                values = {
                    "mode": state["mode"],
                    "poll_count": state["poll_count"],
                    "keepalive_count": state["keepalive_count"],
                    "nvm_staged": True,
                    "session_mode": "0x03",
                    "state": "updated",
                }
                msg = f"Throttle relearn updated ({state['mode']})"
            else:
                raise ServiceActionError(f"Service action {action_id!r} does not support updates")
        _append_audit_event(
            {
                "event": "update",
                "action_id": action_id,
                "params": dict(params),
                "ts": time.monotonic(),
            }
        )
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message=msg,
            values=values,
            completed=False,
        )

    def poll_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        eff_timeout = 2.0 if timeout_s is None else float(timeout_s)
        session_mode = _uds_read_session_mode(session, eff_timeout)
        with self._lock:
            state = self._state.get(action_id)
            if state is None:
                raise ServiceActionError(f"Service action {action_id!r} is not active")
            state["poll_count"] = int(state.get("poll_count", 0)) + 1
            snapshot = dict(state)
        snapshot["session_mode"] = session_mode
        snapshot["state"] = "running"
        _append_audit_event(
            {
                "event": "poll",
                "action_id": action_id,
                "poll_count": snapshot["poll_count"],
                "session_mode": session_mode,
                "ts": time.monotonic(),
            }
        )
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message=f"Polled #{snapshot['poll_count']} (session {session_mode})",
            values=snapshot,
            completed=False,
        )

    def keepalive(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float = 0.5,
    ) -> None:
        super().keepalive(session, action_id, timeout_s=timeout_s)
        with self._lock:
            count = self.keepalive_counts.get(action_id, 0) + 1
            self.keepalive_counts[action_id] = count
            state = self._state.get(action_id)
            if state is not None:
                state["keepalive_count"] = count
        _append_audit_event(
            {
                "event": "keepalive",
                "action_id": action_id,
                "keepalive_count": count,
                "ts": time.monotonic(),
            }
        )

    def stop_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        eff_timeout = 1.5 if timeout_s is None else float(timeout_s)
        raw_hex = _uds_start_session(session, 0x01, eff_timeout)
        with self._lock:
            self._state.pop(action_id, None)
            stop_n = self.stop_counts.get(action_id, 0) + 1
            self.stop_counts[action_id] = stop_n
        _append_audit_event(
            {
                "event": "stop",
                "action_id": action_id,
                "stop_count": stop_n,
                "ts": time.monotonic(),
            }
        )
        return ServiceActionResult(
            action_id=action_id,
            status="stopped",
            message=f"Control returned to ECU (stop #{stop_n})",
            values={"stop_count": stop_n, "state": "stopped"},
            raw_hex=raw_hex,
            completed=True,
        )
