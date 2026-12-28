"""Toolkit-free performance RPC client, latency helpers, and stdlib MLG inspector."""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path


class _RpcClient(Protocol):
    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]: ...


_T = TypeVar("_T")

_MLG_MAGIC = b"MLVLG\x00"
_MLG_VERSION = 2
_MLG_HEADER_SIZE = 24
_MLG_FIELD_SIZE = 89
_MLG_MARKER_SIZE = 50
_MLG_FIELD_TYPE_SIZES: dict[int, int] = {
    0: 1,  # U08
    1: 1,  # S08
    2: 2,  # U16
    3: 2,  # S16
    4: 4,  # U32
    5: 4,  # S32
    6: 8,  # S64
    7: 4,  # F32
}


def percentile(values: Sequence[float], quantile: float) -> float:
    """Return the linear-interpolated percentile for ``quantile`` in ``[0.0, 1.0]``."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = max(0.0, min(1.0, float(quantile))) * (len(ordered) - 1)
    lo = int(pos)
    hi = min(len(ordered) - 1, lo + 1)
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


@dataclass(frozen=True)
class LatencySummary:
    """Summary percentiles in milliseconds for a sequence of timed user actions."""

    count: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float
    mean_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "min_ms": self.min_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "max_ms": self.max_ms,
            "mean_ms": self.mean_ms,
        }


def summarize_latencies(samples_ms: Sequence[float]) -> LatencySummary:
    """Compute min/p50/p95/max/mean latency statistics in milliseconds."""
    if not samples_ms:
        return LatencySummary(
            count=0,
            min_ms=0.0,
            p50_ms=0.0,
            p95_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
        )
    ordered = sorted(float(v) for v in samples_ms)
    return LatencySummary(
        count=len(ordered),
        min_ms=round(ordered[0], 3),
        p50_ms=round(percentile(ordered, 0.50), 3),
        p95_ms=round(percentile(ordered, 0.95), 3),
        max_ms=round(ordered[-1], 3),
        mean_ms=round(sum(ordered) / len(ordered), 3),
    )


def measure_action_ms(fn: Callable[[], _T]) -> tuple[_T, float]:
    """Execute ``fn`` and return ``(result, wall_elapsed_ms)``."""
    t0 = time.perf_counter()
    res = fn()
    return res, (time.perf_counter() - t0) * 1000.0


@dataclass(frozen=True)
class EventLoopLagSummary:
    """Event-loop scheduling lag summary reported by the bridge QTimer heartbeat."""

    count: int
    p50: float
    p95: float
    p99: float
    max: float
    mean: float
    max_gap_ms: float
    stalls_gt_100ms: int
    stalls_gt_250ms: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EventLoopLagSummary:
        return cls(
            count=int(data.get("count", 0)),
            p50=float(data.get("p50", 0.0)),
            p95=float(data.get("p95", 0.0)),
            p99=float(data.get("p99", 0.0)),
            max=float(data.get("max", 0.0)),
            mean=float(data.get("mean", 0.0)),
            max_gap_ms=float(data.get("max_gap_ms", 0.0)),
            stalls_gt_100ms=int(data.get("stalls_gt_100ms", 0)),
            stalls_gt_250ms=int(data.get("stalls_gt_250ms", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "p50": self.p50,
            "p95": self.p95,
            "p99": self.p99,
            "max": self.max,
            "mean": self.mean,
            "max_gap_ms": self.max_gap_ms,
            "stalls_gt_100ms": self.stalls_gt_100ms,
            "stalls_gt_250ms": self.stalls_gt_250ms,
        }


@dataclass(frozen=True)
class PerfProbeResult:
    """Structured measurement returned by ``perf_probe_stop``."""

    elapsed_s: float
    interval_ms: int
    cpu_ms: float
    cpu_ms_per_s: float
    cpu_user_ms_per_s: float
    cpu_system_ms_per_s: float
    rss_start_mb: float | None
    rss_end_mb: float | None
    rss_peak_mb: float | None
    rss_delta_mb: float | None
    lag: EventLoopLagSummary
    baseline: dict[str, Any]
    final: dict[str, Any]
    deltas: dict[str, int | None]
    chat_widgets: dict[str, Any] | None
    raw: dict[str, Any]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PerfProbeResult:
        raw_lag = payload.get("event_loop_lag_ms")
        lag = EventLoopLagSummary.from_dict(raw_lag if isinstance(raw_lag, dict) else {})
        raw_baseline = payload.get("baseline")
        raw_final = payload.get("final")
        raw_deltas = payload.get("deltas")
        raw_chat = payload.get("chat_widgets")
        return cls(
            elapsed_s=float(payload.get("elapsed_s", 0.0)),
            interval_ms=int(payload.get("interval_ms", 20)),
            cpu_ms=float(payload.get("cpu_ms", 0.0)),
            cpu_ms_per_s=float(payload.get("cpu_ms_per_s", 0.0)),
            cpu_user_ms_per_s=float(payload.get("cpu_user_ms_per_s", 0.0)),
            cpu_system_ms_per_s=float(payload.get("cpu_system_ms_per_s", 0.0)),
            rss_start_mb=_opt_float(payload.get("rss_start_mb")),
            rss_end_mb=_opt_float(payload.get("rss_end_mb")),
            rss_peak_mb=_opt_float(payload.get("rss_peak_mb")),
            rss_delta_mb=_opt_float(payload.get("rss_delta_mb")),
            lag=lag,
            baseline=dict(raw_baseline) if isinstance(raw_baseline, dict) else {},
            final=dict(raw_final) if isinstance(raw_final, dict) else {},
            deltas={
                str(k): (v if isinstance(v, int) and not isinstance(v, bool) else None)
                for k, v in (raw_deltas.items() if isinstance(raw_deltas, dict) else ())
            },
            chat_widgets=dict(raw_chat) if isinstance(raw_chat, dict) else None,
            raw=dict(payload),
        )


def _opt_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class PerfClient:
    """Typed toolkit-free wrapper around bridge performance probe RPC methods."""

    def __init__(self, client: _RpcClient) -> None:
        self._client = client

    def probe_start(
        self,
        *,
        interval_ms: int = 20,
        track_chat_widgets: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._client.call(
            "perf_probe_start",
            {
                "interval_ms": int(interval_ms),
                "track_chat_widgets": bool(track_chat_widgets),
            },
            timeout=timeout,
        )

    def probe_stop(self, *, timeout: float | None = None) -> PerfProbeResult:
        raw = self._client.call("perf_probe_stop", {}, timeout=timeout)
        return PerfProbeResult.from_dict(raw)

    def probe_snapshot(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self._client.call("perf_probe_snapshot", {}, timeout=timeout)

    def widget_snapshot(
        self,
        *,
        target: str = "all",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._client.call("perf_widget_snapshot", {"target": str(target)}, timeout=timeout)

    def measure_window(
        self,
        duration_s: float,
        *,
        interval_ms: int = 20,
        track_chat_widgets: bool = False,
    ) -> PerfProbeResult:
        """Start the probe, sleep ``duration_s`` seconds, and stop the probe cleanly."""
        self.probe_start(interval_ms=interval_ms, track_chat_widgets=track_chat_widgets)
        try:
            time.sleep(max(0.05, float(duration_s)))
        finally:
            result = self.probe_stop()
        return result


@dataclass(frozen=True)
class MlgFileMetrics:
    """Structural metrics extracted directly from an MLVLG v2 file on disk."""

    path: str
    file_size_bytes: int
    field_count: int
    record_length: int
    field_names: tuple[str, ...]
    watch_field_count: int
    data_records: int
    marker_records: int
    first_elapsed_s: float | None
    last_elapsed_s: float | None
    elapsed_span_s: float
    row_rate_hz: float
    truncated_tail: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "file_size_bytes": self.file_size_bytes,
            "field_count": self.field_count,
            "record_length": self.record_length,
            "watch_field_count": self.watch_field_count,
            "data_records": self.data_records,
            "marker_records": self.marker_records,
            "first_elapsed_s": self.first_elapsed_s,
            "last_elapsed_s": self.last_elapsed_s,
            "elapsed_span_s": self.elapsed_span_s,
            "row_rate_hz": self.row_rate_hz,
            "truncated_tail": self.truncated_tail,
        }


def _parse_mlg_descriptors(
    descriptors: bytes,
    field_count: int,
) -> tuple[tuple[str, ...], int, int | None, int | None]:
    names: list[str] = []
    offset = 0
    elapsed_offset: int | None = None
    elapsed_type: int | None = None
    for idx in range(field_count):
        base = idx * _MLG_FIELD_SIZE
        field_type = descriptors[base]
        size = _MLG_FIELD_TYPE_SIZES.get(field_type)
        if size is None:
            raise ValueError(f"Unsupported MLG field type {field_type} at index {idx}")
        raw_name = descriptors[base + 1 : base + 35]
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", "replace")
        names.append(name)
        if name.lower() == "elapsed" and elapsed_offset is None:
            elapsed_offset = offset
            elapsed_type = field_type
        offset += size
    return tuple(names), offset, elapsed_offset, elapsed_type


def _decode_elapsed_field(payload: bytes, offset: int | None, field_type: int | None) -> float:
    if offset is None or field_type is None:
        return 0.0
    if field_type == 7:
        return float(struct.unpack_from(">f", payload, offset)[0])
    if field_type == 4:
        return float(struct.unpack_from(">I", payload, offset)[0])
    return 0.0


def _parse_mlg_header(
    raw_bytes: bytes, path: Path
) -> tuple[int, int, int, tuple[str, ...], int | None, int | None]:
    if len(raw_bytes) < _MLG_HEADER_SIZE:
        raise ValueError(f"Truncated MLG header in {path} ({len(raw_bytes)} bytes)")
    (
        magic,
        version,
        _timestamp,
        info_data_start,
        data_begin,
        declared_rec_len,
        field_count,
    ) = struct.unpack_from(">6sHIIIHH", raw_bytes, 0)
    if magic != _MLG_MAGIC:
        raise ValueError(f"Invalid MLG magic in {path}: {magic!r}")
    if version != _MLG_VERSION:
        raise ValueError(f"Unsupported MLG version in {path}: {version}")
    if info_data_start != 0:
        raise ValueError(f"Unexpected MLG info_data_start in {path}: {info_data_start}")
    expected_begin = _MLG_HEADER_SIZE + field_count * _MLG_FIELD_SIZE
    if data_begin != expected_begin or len(raw_bytes) < expected_begin:
        raise ValueError(
            f"Invalid MLG data_begin={data_begin} (expected {expected_begin}) in {path}"
        )

    descriptors = raw_bytes[_MLG_HEADER_SIZE:expected_begin]
    field_names, computed_rec_len, elapsed_off, elapsed_type = _parse_mlg_descriptors(
        descriptors, field_count
    )
    if computed_rec_len != declared_rec_len:
        raise ValueError(
            f"MLG record_length mismatch in {path}: "
            f"declared={declared_rec_len}, computed={computed_rec_len}"
        )
    return data_begin, declared_rec_len, field_count, field_names, elapsed_off, elapsed_type


def _scan_mlg_blocks(
    raw_bytes: bytes,
    *,
    data_begin: int,
    declared_rec_len: int,
    elapsed_off: int | None,
    elapsed_type: int | None,
) -> tuple[int, int, float | None, float | None, bool]:
    pos = data_begin
    total_len = len(raw_bytes)
    data_records = 0
    marker_records = 0
    first_elapsed: float | None = None
    last_elapsed: float | None = None
    truncated_tail = False

    while pos < total_len:
        if pos + 4 > total_len:
            truncated_tail = True
            break
        block_type = raw_bytes[pos]
        pos += 4
        if block_type == 0:
            if pos + declared_rec_len + 1 > total_len:
                truncated_tail = True
                break
            payload = raw_bytes[pos : pos + declared_rec_len]
            if (sum(payload) & 0xFF) != raw_bytes[pos + declared_rec_len]:
                truncated_tail = True
                break
            pos += declared_rec_len + 1
            data_records += 1
            if elapsed_off is not None:
                val = _decode_elapsed_field(payload, elapsed_off, elapsed_type)
                if first_elapsed is None:
                    first_elapsed = val
                last_elapsed = val
        elif block_type == 1:
            if pos + _MLG_MARKER_SIZE > total_len:
                truncated_tail = True
                break
            pos += _MLG_MARKER_SIZE
            marker_records += 1
        else:
            truncated_tail = True
            break

    return data_records, marker_records, first_elapsed, last_elapsed, truncated_tail


def inspect_mlg_file(path: Path) -> MlgFileMetrics:
    """Parse an MLVLG v2 file using only Python stdlib and return structural metrics."""
    raw_bytes = path.read_bytes()
    (
        data_begin,
        declared_rec_len,
        field_count,
        field_names,
        elapsed_off,
        elapsed_type,
    ) = _parse_mlg_header(raw_bytes, path)
    (
        data_records,
        marker_records,
        first_elapsed,
        last_elapsed,
        truncated_tail,
    ) = _scan_mlg_blocks(
        raw_bytes,
        data_begin=data_begin,
        declared_rec_len=declared_rec_len,
        elapsed_off=elapsed_off,
        elapsed_type=elapsed_type,
    )

    watch_field_count = sum(1 for name in field_names if name.lower().startswith("watch:"))
    elapsed_span = (
        max(0.0, last_elapsed - first_elapsed)
        if first_elapsed is not None and last_elapsed is not None
        else 0.0
    )
    if data_records >= 2 and elapsed_span > 1e-6:
        row_rate_hz = (data_records - 1) / elapsed_span
    elif data_records == 1 and elapsed_span > 1e-6:
        row_rate_hz = 1.0 / elapsed_span
    else:
        row_rate_hz = 0.0

    return MlgFileMetrics(
        path=str(path),
        file_size_bytes=len(raw_bytes),
        field_count=field_count,
        record_length=declared_rec_len,
        field_names=field_names,
        watch_field_count=watch_field_count,
        data_records=data_records,
        marker_records=marker_records,
        first_elapsed_s=round(first_elapsed, 4) if first_elapsed is not None else None,
        last_elapsed_s=round(last_elapsed, 4) if last_elapsed is not None else None,
        elapsed_span_s=round(elapsed_span, 4),
        row_rate_hz=round(row_rate_hz, 3),
        truncated_tail=truncated_tail,
    )


__all__ = [
    "EventLoopLagSummary",
    "LatencySummary",
    "MlgFileMetrics",
    "PerfClient",
    "PerfProbeResult",
    "inspect_mlg_file",
    "measure_action_ms",
    "percentile",
    "summarize_latencies",
]
