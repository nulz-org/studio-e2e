"""Toolkit-free cross-platform CPU, RSS, percentile, and controller snapshot helpers."""

from __future__ import annotations

import contextlib
import ctypes
import os
import sys
import time
from array import array
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

_MACH_TASK_BASIC_INFO = 20
_INBOX_TRY_STATS_ATTEMPTS = 5
_INBOX_TRY_STATS_SLEEP_S = 0.001


def _read_rss_linux() -> int | None:
    try:
        parts = Path("/proc/self/statm").read_text(encoding="ascii").split()
        if len(parts) < 2:
            return None
        resident_pages = int(parts[1])
        sysconf_fn = getattr(os, "sysconf", None)
        page_size = int(sysconf_fn("SC_PAGE_SIZE")) if callable(sysconf_fn) else 4096
        return max(0, resident_pages * page_size)
    except (OSError, ValueError):
        return None


def _read_rss_macos() -> int | None:
    try:

        class _TimeValue(ctypes.Structure):
            _fields_ = [("seconds", ctypes.c_int32), ("microseconds", ctypes.c_int32)]

        class _MachTaskBasicInfo(ctypes.Structure):
            _fields_ = [
                ("virtual_size", ctypes.c_uint64),
                ("resident_size", ctypes.c_uint64),
                ("resident_size_max", ctypes.c_uint64),
                ("user_time", _TimeValue),
                ("system_time", _TimeValue),
                ("policy", ctypes.c_int32),
                ("suspend_count", ctypes.c_int32),
            ]

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.mach_task_self.restype = ctypes.c_uint32
        libc.task_info.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        libc.task_info.restype = ctypes.c_int

        info = _MachTaskBasicInfo()
        count = ctypes.c_uint32(ctypes.sizeof(info) // 4)
        kr = int(
            libc.task_info(
                libc.mach_task_self(),
                _MACH_TASK_BASIC_INFO,
                ctypes.byref(info),
                ctypes.byref(count),
            )
        )
        return int(info.resident_size) if kr == 0 else None
    except (OSError, AttributeError, ValueError):
        return None


def _read_rss_windows() -> int | None:
    if sys.platform != "win32":
        return None
    try:

        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            ctypes.c_uint32,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = ctypes.c_int

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        ok = int(
            kernel32.K32GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(),
                ctypes.byref(counters),
                counters.cb,
            )
        )
        return int(counters.WorkingSetSize) if ok != 0 else None
    except (OSError, AttributeError, ValueError):
        return None


def read_current_rss_bytes() -> int | None:
    """Return current process RSS in bytes without importing Unix-only ``resource``."""
    if sys.platform.startswith("linux"):
        return _read_rss_linux()
    if sys.platform == "darwin":
        return _read_rss_macos()
    if sys.platform == "win32":
        return _read_rss_windows()
    return None


def bytes_to_mb(value: int | None) -> float | None:
    if value is None:
        return None
    return round(float(value) / (1024.0 * 1024.0), 3)


def read_process_cpu() -> tuple[float, float, float]:
    """Return ``(process_time_s, user_s, system_s)`` across Linux, macOS, and Windows."""
    proc_s = time.process_time()
    times = os.times()
    return proc_s, float(times.user), float(times.system)


def percentile(sorted_values: Sequence[float], quantile: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = max(0.0, min(1.0, quantile)) * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def summarize_lag_samples(
    samples: Sequence[float],
    *,
    max_gap_ms: float,
    stalls_gt_100ms: int,
    stalls_gt_250ms: int,
) -> dict[str, Any]:
    if not samples:
        return {
            "count": 0,
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
            "mean": 0.0,
            "max_gap_ms": round(max_gap_ms, 3),
            "stalls_gt_100ms": int(stalls_gt_100ms),
            "stalls_gt_250ms": int(stalls_gt_250ms),
        }
    ordered = sorted(samples)
    return {
        "count": len(ordered),
        "p50": round(percentile(ordered, 0.50), 3),
        "p95": round(percentile(ordered, 0.95), 3),
        "p99": round(percentile(ordered, 0.99), 3),
        "max": round(float(ordered[-1]), 3),
        "mean": round(sum(ordered) / len(ordered), 3),
        "max_gap_ms": round(max_gap_ms, 3),
        "stalls_gt_100ms": int(stalls_gt_100ms),
        "stalls_gt_250ms": int(stalls_gt_250ms),
    }


def safe_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def safe_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _snapshot_inbox(ctrl: object) -> dict[str, Any]:
    inbox = getattr(ctrl, "inbox", None)
    try_stats = getattr(inbox, "try_stats", None)
    if not callable(try_stats):
        return {}
    port = getattr(ctrl, "active_source_port", None)
    stats: object = None
    for attempt in range(_INBOX_TRY_STATS_ATTEMPTS):
        stats = try_stats(port) if port is not None else try_stats()
        if stats is not None:
            break
        if attempt + 1 < _INBOX_TRY_STATS_ATTEMPTS:
            time.sleep(_INBOX_TRY_STATS_SLEEP_S)
    if stats is None:
        return {"busy": True}
    return {
        "busy": False,
        "pending_frames": safe_int(getattr(stats, "pending_frames", None)),
        "pending_reliable": safe_int(getattr(stats, "pending_reliable", None)),
        "frame_limit_drops": safe_int(getattr(stats, "frame_limit_drops", None)),
        "sealed_frame_drops": safe_int(getattr(stats, "sealed_frame_drops", None)),
        "last_sequence": safe_int(getattr(stats, "last_sequence", None)),
        "port_frame_limit_drops": safe_int(getattr(stats, "port_frame_limit_drops", None)),
    }


def _snapshot_history(ctrl: object) -> dict[str, Any]:
    hist = getattr(ctrl, "history", None)
    if hist is None:
        return {}
    length: int | None = None
    with contextlib.suppress(TypeError):
        length = len(hist)
    earliest = safe_float(getattr(hist, "earliest_time", None))
    latest = safe_float(getattr(hist, "latest_time", None))
    span = (
        round(max(0.0, latest - earliest), 3)
        if earliest is not None and latest is not None
        else 0.0
    )
    raw_times = getattr(hist, "_times", None)
    uses_array_storage = isinstance(raw_times, array) if raw_times is not None else None
    return {
        "version": safe_int(getattr(hist, "version", None)),
        "length": length,
        "earliest_time": earliest,
        "latest_time": latest,
        "span_s": span,
        "window_seconds": safe_float(getattr(hist, "window_seconds", None)),
        "uses_array_storage": uses_array_storage,
    }


def _snapshot_model(ctrl: object) -> dict[str, Any]:
    model = getattr(ctrl, "model", None)
    stats_fn = getattr(model, "stats", None)
    if not callable(stats_fn):
        return {}
    clock = getattr(ctrl, "clock", None)
    mono_fn = getattr(clock, "monotonic", None)
    now = float(mono_fn()) if callable(mono_fn) else time.monotonic()
    stats = stats_fn(now)
    return {
        "snapshot_hz": safe_float(getattr(stats, "snapshot_hz", None)),
        "telemetry_frame_hz": safe_float(getattr(stats, "telemetry_frame_hz", None)),
        "completed_groups": safe_int(getattr(stats, "completed_groups", None)),
        "error_frames": safe_int(getattr(stats, "error_frames", None)),
        "malformed_frames": safe_int(getattr(stats, "malformed_frames", None)),
        "schema_mismatches": safe_int(getattr(stats, "schema_mismatches", None)),
        "last_snapshot_age": safe_float(getattr(stats, "last_snapshot_age", None)),
    }


def _snapshot_recording(ctrl: object) -> dict[str, Any]:
    recorder = getattr(ctrl, "recorder", None)
    record_status = str(getattr(ctrl, "record_status", "") or "")
    raw_record_status = str(getattr(ctrl, "raw_record_status", "") or "")
    abort_requested = bool(getattr(recorder, "_abort_requested", False))
    abort_reason = getattr(recorder, "_abort_reason", None)
    lower = record_status.lower()
    raw_lower = raw_record_status.lower()
    raw_aborted = "incomplete" in raw_lower or "backlog" in raw_lower or "error" in raw_lower
    aborted = (
        abort_requested
        or raw_aborted
        or "incomplete" in lower
        or "backlog" in lower
        or "mlg error" in lower
        or "recording error" in lower
    )
    bindings = getattr(ctrl, "_mlg_bindings", None)
    binding_count: int | None = None
    watch_binding_count: int | None = None
    if isinstance(bindings, (tuple, list)):
        binding_count = len(bindings)
        watch_binding_count = sum(
            1
            for item in bindings
            if str(getattr(item, "key", "") or "").startswith("watch:")
            or str(getattr(item, "name", "") or "").startswith("watch:")
        )
    return {
        "active": recorder is not None,
        "record_status": record_status,
        "raw_record_status": raw_record_status,
        "aborted": aborted,
        "raw_aborted": raw_aborted,
        "abort_reason": str(abort_reason) if abort_reason is not None else None,
        "last_elapsed": safe_float(getattr(ctrl, "_last_recording_elapsed", None)),
        "mlg_binding_count": binding_count,
        "mlg_watch_binding_count": watch_binding_count,
    }


def _snapshot_optional_counters(win: object, ctrl: object) -> dict[str, Any]:
    counters: dict[str, Any] = {}
    for prefix, owner in (("window", win), ("controller", ctrl)):
        if owner is None:
            continue
        for attr in ("perf_telemetry", "get_perf_counters", "perf_counters"):
            raw = getattr(owner, attr, None)
            if callable(raw):
                with contextlib.suppress(Exception):
                    raw = raw()
            if isinstance(raw, dict):
                counters[f"{prefix}.{attr}"] = {
                    str(k): v
                    for k, v in raw.items()
                    if isinstance(v, (int, float, str, bool)) or v is None
                }
    return counters


def snapshot_controller_state(win: object) -> dict[str, Any]:
    """Read existing observable controller, inbox, history, model, and recording state."""
    ctrl = getattr(win, "controller", None)
    if ctrl is None:
        return {}
    raw_listeners = getattr(ctrl, "_snapshot_listeners", None)
    listener_count = len(raw_listeners) if isinstance(raw_listeners, (list, tuple)) else None
    return {
        "source_state": str(getattr(ctrl, "source_state", "") or ""),
        "source_drops": safe_int(getattr(ctrl, "source_drops", None)),
        "stale_discards": safe_int(getattr(ctrl, "stale_discards", None)),
        "data_epoch": safe_int(getattr(ctrl, "data_epoch", None)),
        "snapshot_listener_count": listener_count,
        "inbox": _snapshot_inbox(ctrl),
        "history": _snapshot_history(ctrl),
        "model": _snapshot_model(ctrl),
        "recording": _snapshot_recording(ctrl),
        "optional_counters": _snapshot_optional_counters(win, ctrl),
    }


def _delta_int(start: object, end: object) -> int | None:
    if (
        isinstance(start, int)
        and not isinstance(start, bool)
        and isinstance(end, int)
        and not isinstance(end, bool)
    ):
        return end - start
    return None


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def compute_state_deltas(start: dict[str, Any], end: dict[str, Any]) -> dict[str, int | None]:
    s_inbox = _as_dict(start.get("inbox"))
    e_inbox = _as_dict(end.get("inbox"))
    s_model = _as_dict(start.get("model"))
    e_model = _as_dict(end.get("model"))
    s_hist = _as_dict(start.get("history"))
    e_hist = _as_dict(end.get("history"))
    return {
        "completed_groups": _delta_int(
            s_model.get("completed_groups"), e_model.get("completed_groups")
        ),
        "error_frames": _delta_int(s_model.get("error_frames"), e_model.get("error_frames")),
        "history_version": _delta_int(s_hist.get("version"), e_hist.get("version")),
        "frame_limit_drops": _delta_int(
            s_inbox.get("frame_limit_drops"), e_inbox.get("frame_limit_drops")
        ),
        "sealed_frame_drops": _delta_int(
            s_inbox.get("sealed_frame_drops"), e_inbox.get("sealed_frame_drops")
        ),
        "last_sequence": _delta_int(s_inbox.get("last_sequence"), e_inbox.get("last_sequence")),
        "source_drops": _delta_int(start.get("source_drops"), end.get("source_drops")),
    }
