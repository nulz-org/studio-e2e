"""Non-invasive read-only Qt performance probe and widget-identity RPC handlers."""

from __future__ import annotations

import contextlib
import hashlib
import time
import weakref
from array import array
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import QWidget

from ._perf_sys import (
    bytes_to_mb,
    compute_state_deltas,
    read_current_rss_bytes,
    read_process_cpu,
    safe_float,
    safe_int,
    snapshot_controller_state,
    summarize_lag_samples,
)
from .locators import BridgeError, _is_alive

if TYPE_CHECKING:
    from collections.abc import Sequence

_DEFAULT_INTERVAL_MS = 20
_MIN_INTERVAL_MS = 5
_MAX_INTERVAL_MS = 500
_MAX_LAG_SAMPLES = 50_000
_MAX_SEEN_SEG_REFS = 2_000
_RSS_SAMPLE_STRIDE = 10


def _cpp_ptr(obj: object) -> int:
    """Return the underlying C++ pointer address when available via shiboken6."""
    try:
        import shiboken6  # noqa: PLC0415

        if not isinstance(obj, shiboken6.Shiboken.Object):
            return 0
        ptrs = shiboken6.getCppPointer(obj)
        if ptrs:
            return int(ptrs[0])
    except Exception:  # noqa: BLE001
        return 0
    return 0


def _active_chat_parts(win: QWidget) -> tuple[object | None, QWidget | None, list[QWidget]]:
    agent_plugin = getattr(win, "agent_plugin", None)
    chat_dock = getattr(agent_plugin, "chat_dock", None)
    if chat_dock is None or (isinstance(chat_dock, QWidget) and not _is_alive(chat_dock)):
        return None, None, []
    bubble = getattr(chat_dock, "_active_text_bubble", None)
    if not isinstance(bubble, QWidget) or not _is_alive(bubble):
        return chat_dock, None, []
    raw_segments = getattr(bubble, "_segment_widgets", ()) or ()
    segments: list[QWidget] = [
        widget for widget in raw_segments if isinstance(widget, QWidget) and _is_alive(widget)
    ]
    return chat_dock, bubble, segments


def _snapshot_agent_chat(win: QWidget) -> dict[str, Any]:
    chat_dock, bubble, segments = _active_chat_parts(win)
    if chat_dock is None:
        return {"available": False}
    turn_widgets = [
        w
        for w in (getattr(chat_dock, "_active_turn_widgets", ()) or ())
        if isinstance(w, QWidget) and _is_alive(w)
    ]
    work_group = getattr(chat_dock, "_active_work_group", None)
    work_group_info: dict[str, Any] | None = None
    if isinstance(work_group, QWidget) and _is_alive(work_group):
        steps = getattr(work_group, "_steps", ()) or ()
        work_group_info = {
            "id": id(work_group),
            "cpp_ptr": _cpp_ptr(work_group),
            "step_count": len(steps),
        }

    bubble_info: dict[str, Any] | None = None
    if bubble is not None:
        browser = getattr(bubble, "browser", None)
        wide_tables = [
            w
            for w in (getattr(bubble, "_wide_table_widgets", ()) or ())
            if isinstance(w, QWidget) and _is_alive(w)
        ]
        bubble_info = {
            "id": id(bubble),
            "cpp_ptr": _cpp_ptr(bubble),
            "raw_text_len": len(str(getattr(bubble, "_text", "") or "")),
            "browser_id": id(browser)
            if isinstance(browser, QWidget) and _is_alive(browser)
            else None,
            "segment_count": len(segments),
            "wide_table_count": len(wide_tables),
            "segment_widgets": [
                {
                    "id": id(w),
                    "cpp_ptr": _cpp_ptr(w),
                    "class_name": type(w).__name__,
                    "object_name": str(w.objectName() or ""),
                }
                for w in segments
            ],
        }

    feed_views: list[dict[str, Any]] = []
    if isinstance(chat_dock, QWidget):
        for child in chat_dock.findChildren(QWidget):
            if not _is_alive(child):
                continue
            if child.objectName() == "AgentMarkdownView" or type(child).__name__ in {
                "_AutoHeightBrowser",
                "_HorizontalTableBrowser",
            }:
                feed_views.append(
                    {
                        "id": id(child),
                        "cpp_ptr": _cpp_ptr(child),
                        "class_name": type(child).__name__,
                        "object_name": str(child.objectName() or ""),
                    }
                )
    return {
        "available": True,
        "is_busy": bool(getattr(chat_dock, "_is_busy", False)),
        "active_turn_widget_count": len(turn_widgets),
        "active_work_group": work_group_info,
        "active_bubble": bubble_info,
        "feed_markdown_view_count": len(feed_views),
        "feed_markdown_views": feed_views,
    }


def _digest_identities(pairs: Sequence[tuple[str, int, int]]) -> str:
    hasher = hashlib.sha256()
    for key, py_id, ptr in pairs:
        hasher.update(f"{key}:{py_id}:{ptr}\n".encode())
    return hasher.hexdigest()[:16]


def _tree_item_is_visible(item: object) -> bool:
    cur: object = item
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        is_hidden = getattr(cur, "isHidden", None)
        if callable(is_hidden) and bool(is_hidden()):
            return False
        parent_fn = getattr(cur, "parent", None)
        cur = parent_fn() if callable(parent_fn) else None
    return True


def _snapshot_rom_tree(win: QWidget) -> dict[str, Any]:
    rom_plugin = getattr(win, "rom_plugin", None)
    dock = getattr(rom_plugin, "tree_dock", None)
    if not isinstance(dock, QWidget) or not _is_alive(dock):
        return {"available": False}
    search_input = getattr(dock, "search_input", None)
    tree = getattr(dock, "tree", None)
    table_items = getattr(dock, "_table_items", None)
    identities: list[tuple[str, int, int]] = []
    visible_count = 0
    if isinstance(table_items, dict):
        for tid in sorted(table_items):
            item = table_items[tid]
            identities.append((str(tid), id(item), _cpp_ptr(item)))
            if _tree_item_is_visible(item):
                visible_count += 1
    top_count = 0
    if tree is not None:
        top_count = int(tree.topLevelItemCount())
        for idx in range(min(top_count, 32)):
            top_item = tree.topLevelItem(idx)
            if top_item is not None:
                identities.append((f"__top_{idx}", id(top_item), _cpp_ptr(top_item)))
    return {
        "available": True,
        "visible": bool(dock.isVisible()),
        "search_text": str(search_input.text()) if search_input is not None else "",
        "top_level_count": top_count,
        "table_item_count": len(table_items) if isinstance(table_items, dict) else 0,
        "visible_count": visible_count,
        "signature": _digest_identities(identities),
        "optional_rebuild_count": safe_int(getattr(dock, "_rebuild_count", None)),
    }


def _snapshot_channel_catalog(win: QWidget) -> dict[str, Any]:
    dock = getattr(win, "channel_dock", None)
    if not isinstance(dock, QWidget) or not _is_alive(dock):
        return {"available": False}
    search_input = getattr(dock, "search_input", None)
    tree = getattr(dock, "tree", None)
    ch_items = getattr(dock, "_channel_items", None)
    identities: list[tuple[str, int, int]] = []
    visible_count = 0
    if isinstance(ch_items, dict):
        for key in sorted(ch_items):
            entry = ch_items[key]
            item = entry[0] if isinstance(entry, tuple) and entry else entry
            identities.append((str(key), id(item), _cpp_ptr(item)))
            if _tree_item_is_visible(item):
                visible_count += 1
    top_count = 0
    if tree is not None:
        top_count = int(tree.topLevelItemCount())
        for idx in range(min(top_count, 32)):
            top_item = tree.topLevelItem(idx)
            if top_item is not None:
                identities.append((f"__top_{idx}", id(top_item), _cpp_ptr(top_item)))
    return {
        "available": True,
        "visible": bool(dock.isVisible()),
        "search_text": str(search_input.text()) if search_input is not None else "",
        "top_level_count": top_count,
        "channel_item_count": len(ch_items) if isinstance(ch_items, dict) else 0,
        "visible_count": visible_count,
        "signature": _digest_identities(identities),
        "optional_rebuild_count": safe_int(getattr(dock, "_rebuild_count", None)),
    }


def _snapshot_rom_params(win: QWidget) -> dict[str, Any]:
    cards: list[dict[str, Any]] = []
    for child in win.findChildren(QWidget):
        if not _is_alive(child) or type(child).__name__ != "RomParamsWidgetCard":
            continue
        search_input = getattr(child, "search_input", None)
        row_frames = getattr(child, "_row_frames", None)
        identities: list[tuple[str, int, int]] = []
        visible_count = 0
        if isinstance(row_frames, dict):
            for tid in sorted(row_frames):
                frame = row_frames[tid]
                if isinstance(frame, QWidget) and _is_alive(frame):
                    identities.append((str(tid), id(frame), _cpp_ptr(frame)))
                    if not frame.isHidden():
                        visible_count += 1
        cards.append(
            {
                "id": id(child),
                "visible": bool(child.isVisible()),
                "search_text": str(search_input.text()) if search_input is not None else "",
                "row_frame_count": len(identities),
                "visible_count": visible_count,
                "signature": _digest_identities(identities),
                "optional_rebuild_count": safe_int(getattr(child, "_rebuild_count", None)),
            }
        )
    return {
        "available": bool(cards),
        "card_count": len(cards),
        "cards": cards,
    }


def _widget_card_id(widget: QWidget) -> str:
    spec = getattr(widget, "spec", None)
    raw_id = getattr(spec, "id", None)
    return str(raw_id) if raw_id else str(id(widget))


def _card_pending_deadline(widget: QWidget) -> float | None:
    pending_fn = getattr(widget, "pending_refresh_deadline", None)
    if not callable(pending_fn):
        return None
    with contextlib.suppress(Exception):
        return safe_float(pending_fn())
    return None


def _card_in_viewport(widget: QWidget) -> bool:
    parent = widget.parent()
    vis_fn = getattr(parent, "visible_viewport_rect", None)
    if not callable(vis_fn):
        return True
    with contextlib.suppress(Exception):
        vis_rect = vis_fn()
        if vis_rect is not None:
            return bool(widget.geometry().intersects(vis_rect))
    return True


def _snapshot_telemetry_widgets(win: QWidget) -> dict[str, Any]:
    time_plots: list[dict[str, Any]] = []
    sparklines: list[dict[str, Any]] = []
    scales: list[dict[str, Any]] = []
    channel_tables: list[dict[str, Any]] = []
    pending_deadline_cards = 0
    for child in win.findChildren(QWidget):
        if not _is_alive(child):
            continue
        cls_name = type(child).__name__
        visible = bool(child.isVisible())
        collapsed = bool(getattr(child, "is_collapsed", False))
        in_viewport = _card_in_viewport(child)
        active_visible = visible and not collapsed and in_viewport
        pending_deadline = _card_pending_deadline(child)
        if active_visible and pending_deadline is not None:
            pending_deadline_cards += 1
        if cls_name == "TimePlotWidgetCard":
            canvas = getattr(child, "_canvas", None)
            panes = getattr(canvas, "_panes", ()) or ()
            cached_win = getattr(child, "_cached_window", None)
            win_times = getattr(cached_win, "times", None)
            time_plots.append(
                {
                    "id": _widget_card_id(child),
                    "visible": visible,
                    "collapsed": collapsed,
                    "in_viewport": in_viewport,
                    "pane_count": len(panes) if isinstance(panes, (tuple, list)) else 0,
                    "traces_pixmap_ready": getattr(canvas, "_traces_pixmap", None) is not None,
                    "traces_t_end": safe_float(getattr(canvas, "_traces_t_end", None)),
                    "window_uses_array": isinstance(win_times, array),
                    "canvas_now_mono": safe_float(getattr(canvas, "_now_mono", None)),
                    "has_pending_deadline": pending_deadline is not None,
                }
            )
        elif cls_name == "NumberWidgetCard":
            spec = getattr(child, "spec", None)
            opts = getattr(spec, "options", None)
            show_spark = (
                opts.get("face", "history") != "plain" and bool(opts.get("sparkline", True))
                if isinstance(opts, dict)
                else True
            )
            if not show_spark:
                continue
            cached = getattr(child, "_cached_series", ())
            raw_vals = getattr(cached, "values", cached)
            points = len(raw_vals) if isinstance(raw_vals, (tuple, list, array)) else 0
            sparklines.append(
                {
                    "id": _widget_card_id(child),
                    "visible": visible,
                    "collapsed": collapsed,
                    "in_viewport": in_viewport,
                    "sparkline_points": points,
                    "last_spark_at": safe_float(getattr(child, "_last_spark_at", None)),
                    "last_refresh_bucket": safe_int(getattr(child, "_last_refresh_bucket", None)),
                    "has_pending_deadline": pending_deadline is not None,
                }
            )
        elif cls_name == "ScaleWidgetCard":
            scales.append(
                {
                    "id": _widget_card_id(child),
                    "visible": visible,
                    "collapsed": collapsed,
                    "in_viewport": in_viewport,
                    "last_refresh_bucket": safe_int(getattr(child, "_last_refresh_bucket", None)),
                    "has_pending_deadline": pending_deadline is not None,
                }
            )
        elif cls_name == "ChannelTableWidgetCard":
            channel_tables.append(
                {
                    "id": _widget_card_id(child),
                    "visible": visible,
                    "collapsed": collapsed,
                    "in_viewport": in_viewport,
                    "last_refresh_bucket": safe_int(getattr(child, "_last_refresh_bucket", None)),
                    "last_refresh_at": safe_float(getattr(child, "_last_refresh_at", None)),
                    "has_pending_deadline": pending_deadline is not None,
                }
            )
    return {
        "available": bool(time_plots or sparklines or scales or channel_tables),
        "time_plot_count": len(time_plots),
        "time_plots": time_plots,
        "sparkline_count": len(sparklines),
        "sparklines": sparklines,
        "scale_count": len(scales),
        "scales": scales,
        "channel_table_count": len(channel_tables),
        "channel_tables": channel_tables,
        "pending_deadline_cards": pending_deadline_cards,
    }


@dataclass
class _ChatWidgetTracker:
    ticks_with_segments: int = 0
    stable_growing_ticks: int = 0
    segment_widget_replacements: int = 0
    max_segment_count: int = 0
    unique_segment_widgets: int = 0
    _prev_bubble_ref: weakref.ref[QWidget] | None = None
    _prev_seg_refs: list[weakref.ref[QWidget]] = field(default_factory=list)
    _prev_text_len: int = 0
    _seen_seg_refs: list[weakref.ref[QWidget]] = field(default_factory=list)

    def _record_unique(self, widget: QWidget) -> None:
        alive_refs: list[weakref.ref[QWidget]] = []
        found = False
        for ref in self._seen_seg_refs:
            obj = ref()
            if obj is not None:
                alive_refs.append(ref)
                if obj is widget:
                    found = True
        self._seen_seg_refs = alive_refs
        if not found:
            self.unique_segment_widgets += 1
            if len(self._seen_seg_refs) < _MAX_SEEN_SEG_REFS:
                self._seen_seg_refs.append(weakref.ref(widget))

    def sample(self, win: QWidget) -> None:
        _dock, bubble, segments = _active_chat_parts(win)
        if bubble is None:
            return
        raw_text_len = len(str(getattr(bubble, "_text", "") or ""))
        same_bubble = self._prev_bubble_ref is not None and self._prev_bubble_ref() is bubble
        if segments:
            self.ticks_with_segments += 1
            self.max_segment_count = max(self.max_segment_count, len(segments))
            for seg in segments:
                self._record_unique(seg)
            if same_bubble and self._prev_seg_refs:
                overlap = min(len(self._prev_seg_refs), len(segments))
                replaced = any(
                    self._prev_seg_refs[idx]() is not segments[idx] for idx in range(overlap)
                )
                if replaced:
                    self.segment_widget_replacements += 1
                elif raw_text_len > self._prev_text_len:
                    self.stable_growing_ticks += 1
            self._prev_bubble_ref = weakref.ref(bubble)
            self._prev_seg_refs = [weakref.ref(seg) for seg in segments]
            self._prev_text_len = raw_text_len
        elif not same_bubble:
            self._prev_bubble_ref = weakref.ref(bubble)
            self._prev_seg_refs = []
            self._prev_text_len = raw_text_len

    def summary(self) -> dict[str, Any]:
        reused_in_place = (
            self.ticks_with_segments > 0
            and self.stable_growing_ticks > 0
            and self.segment_widget_replacements == 0
        )
        return {
            "ticks_with_segments": self.ticks_with_segments,
            "stable_growing_ticks": self.stable_growing_ticks,
            "segment_widget_replacements": self.segment_widget_replacements,
            "max_segment_count": self.max_segment_count,
            "unique_segment_widgets": self.unique_segment_widgets,
            "reused_in_place": reused_in_place,
        }


class _WindowPerfProbe:
    """GUI-thread QTimer heartbeat measuring event-loop lag, CPU time, and RSS."""

    def __init__(
        self,
        win: QWidget,
        *,
        interval_ms: int,
        track_chat_widgets: bool,
    ) -> None:
        self._win_ref: weakref.ref[QWidget] = weakref.ref(win)
        self.interval_ms = int(interval_ms)
        self.track_chat_widgets = bool(track_chat_widgets)
        self.start_mono = time.perf_counter()
        self.last_tick_mono = self.start_mono
        self.start_cpu_s, self.start_user_s, self.start_sys_s = read_process_cpu()
        self.start_rss_bytes = read_current_rss_bytes()
        self.peak_rss_bytes = self.start_rss_bytes
        self.baseline = snapshot_controller_state(win)
        self.lag_samples: list[float] = []
        self.max_gap_ms = 0.0
        self.stalls_gt_100ms = 0
        self.stalls_gt_250ms = 0
        self._tick_count = 0
        self.chat_tracker = _ChatWidgetTracker()

        self._timer = QTimer(win)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(self.interval_ms)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def _record_gap_ms(self, delta_ms: float) -> None:
        lag_ms = max(0.0, delta_ms - float(self.interval_ms))
        self.max_gap_ms = max(self.max_gap_ms, delta_ms)
        if lag_ms > 100.0:
            self.stalls_gt_100ms += 1
        if lag_ms > 250.0:
            self.stalls_gt_250ms += 1
        if len(self.lag_samples) < _MAX_LAG_SAMPLES:
            self.lag_samples.append(lag_ms)

    def _on_tick(self) -> None:
        now = time.perf_counter()
        delta_ms = max(0.0, (now - self.last_tick_mono) * 1000.0)
        self.last_tick_mono = now
        self._record_gap_ms(delta_ms)

        self._tick_count += 1
        if self._tick_count % _RSS_SAMPLE_STRIDE == 0:
            rss = read_current_rss_bytes()
            if rss is not None and (self.peak_rss_bytes is None or rss > self.peak_rss_bytes):
                self.peak_rss_bytes = rss

        if self.track_chat_widgets:
            win = self._win_ref()
            if win is not None and _is_alive(win):
                self.chat_tracker.sample(win)

    def stop(self) -> None:
        with contextlib.suppress(RuntimeError):
            if QThread.currentThread() is self._timer.thread():
                self._timer.stop()
            self._timer.deleteLater()

    def build_result(self, win: QWidget) -> dict[str, Any]:
        end_mono = time.perf_counter()
        tail_delta_ms = max(0.0, (end_mono - self.last_tick_mono) * 1000.0)
        if tail_delta_ms > float(self.interval_ms):
            self._record_gap_ms(tail_delta_ms)
            self.last_tick_mono = end_mono
        end_cpu_s, end_user_s, end_sys_s = read_process_cpu()
        end_rss_bytes = read_current_rss_bytes()
        if end_rss_bytes is not None and (
            self.peak_rss_bytes is None or end_rss_bytes > self.peak_rss_bytes
        ):
            self.peak_rss_bytes = end_rss_bytes

        elapsed_s = max(1e-6, end_mono - self.start_mono)
        cpu_ms = max(0.0, (end_cpu_s - self.start_cpu_s) * 1000.0)
        user_ms = max(0.0, (end_user_s - self.start_user_s) * 1000.0)
        sys_ms = max(0.0, (end_sys_s - self.start_sys_s) * 1000.0)
        final_state = snapshot_controller_state(win)

        rss_delta_mb: float | None = None
        if self.start_rss_bytes is not None and end_rss_bytes is not None:
            rss_delta_mb = round((end_rss_bytes - self.start_rss_bytes) / (1024.0 * 1024.0), 3)

        return {
            "elapsed_s": round(elapsed_s, 4),
            "interval_ms": self.interval_ms,
            "cpu_ms": round(cpu_ms, 3),
            "cpu_ms_per_s": round(cpu_ms / elapsed_s, 3),
            "cpu_user_ms_per_s": round(user_ms / elapsed_s, 3),
            "cpu_system_ms_per_s": round(sys_ms / elapsed_s, 3),
            "rss_start_bytes": self.start_rss_bytes,
            "rss_end_bytes": end_rss_bytes,
            "rss_peak_bytes": self.peak_rss_bytes,
            "rss_start_mb": bytes_to_mb(self.start_rss_bytes),
            "rss_end_mb": bytes_to_mb(end_rss_bytes),
            "rss_peak_mb": bytes_to_mb(self.peak_rss_bytes),
            "rss_delta_mb": rss_delta_mb,
            "event_loop_lag_ms": summarize_lag_samples(
                self.lag_samples,
                max_gap_ms=self.max_gap_ms,
                stalls_gt_100ms=self.stalls_gt_100ms,
                stalls_gt_250ms=self.stalls_gt_250ms,
            ),
            "baseline": self.baseline,
            "final": final_state,
            "deltas": compute_state_deltas(self.baseline, final_state),
            "chat_widgets": self.chat_tracker.summary() if self.track_chat_widgets else None,
        }


_ACTIVE_PROBES: weakref.WeakKeyDictionary[QWidget, _WindowPerfProbe] = weakref.WeakKeyDictionary()


def stop_perf_probe_for_window(win: QWidget) -> None:
    """Idempotently stop and discard any active perf probe attached to ``win``."""
    probe = _ACTIVE_PROBES.pop(win, None)
    if probe is not None:
        probe.stop()


def handle_perf_probe_start(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    raw_interval = params.get("interval_ms", _DEFAULT_INTERVAL_MS)
    if isinstance(raw_interval, bool) or not isinstance(raw_interval, (int, float)):
        raise BridgeError("BAD_REQUEST", "'interval_ms' must be a number")
    interval_ms = max(_MIN_INTERVAL_MS, min(_MAX_INTERVAL_MS, int(raw_interval)))
    track_chat = bool(params.get("track_chat_widgets", False))

    stop_perf_probe_for_window(win)
    probe = _WindowPerfProbe(win, interval_ms=interval_ms, track_chat_widgets=track_chat)
    _ACTIVE_PROBES[win] = probe
    return {
        "started": True,
        "interval_ms": probe.interval_ms,
        "track_chat_widgets": probe.track_chat_widgets,
        "rss_start_mb": bytes_to_mb(probe.start_rss_bytes),
        "baseline": probe.baseline,
    }


def handle_perf_probe_stop(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del params
    probe = _ACTIVE_PROBES.pop(win, None)
    if probe is None:
        raise BridgeError("NOT_READY", "no active performance probe to stop")
    probe.stop()
    return probe.build_result(win)


def handle_perf_probe_snapshot(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del params
    proc_s, user_s, sys_s = read_process_cpu()
    rss_bytes = read_current_rss_bytes()
    probe = _ACTIVE_PROBES.get(win)
    return {
        "monotonic_s": round(time.perf_counter(), 6),
        "cpu_time_s": round(proc_s, 6),
        "cpu_user_s": round(user_s, 6),
        "cpu_system_s": round(sys_s, 6),
        "rss_bytes": rss_bytes,
        "rss_mb": bytes_to_mb(rss_bytes),
        "probe_active": probe is not None,
        "probe_sample_count": len(probe.lag_samples) if probe is not None else 0,
        "controller": snapshot_controller_state(win),
    }


def handle_perf_widget_snapshot(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    target = str(params.get("target", "all") or "all").strip().lower()
    valid_targets = {
        "all",
        "agent_chat",
        "rom_tree",
        "channel_catalog",
        "rom_params",
        "telemetry_widgets",
    }
    if target not in valid_targets:
        raise BridgeError(
            "BAD_REQUEST",
            f"unknown perf widget target {target!r}; expected one of {sorted(valid_targets)}",
        )
    result: dict[str, Any] = {"target": target}
    if target in {"all", "agent_chat"}:
        result["agent_chat"] = _snapshot_agent_chat(win)
    if target in {"all", "rom_tree"}:
        result["rom_tree"] = _snapshot_rom_tree(win)
    if target in {"all", "channel_catalog"}:
        result["channel_catalog"] = _snapshot_channel_catalog(win)
    if target in {"all", "rom_params"}:
        result["rom_params"] = _snapshot_rom_params(win)
    if target in {"all", "telemetry_widgets"}:
        result["telemetry_widgets"] = _snapshot_telemetry_widgets(win)
    return result
