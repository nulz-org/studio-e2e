"""Core E2E performance scenarios for high-rate CAN streaming and 30s TimePlot scroll."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.perf_client import PerfClient, inspect_mlg_file
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.client import VirtualEcuControlClient
from perf_suites._helpers import (
    build_dense_perf_workspace,
    dismiss_active_modal_if_any,
    evaluate_drop_counters,
    get_mcp_section,
    is_recording_finalized,
    virtual_can_settings,
    wait_for_mcp_section,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.perf_report import PerfScenarioRecorder, PerfScenarioResult

pytestmark = pytest.mark.perf

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_CAN_BROADCAST_HZ = 100.0
_CAN_BATCH_SIZE = 20  # 2,000 CAN frames/s across 0x200..0x203
_MIN_EXPECTED_FRAME_HZ = 1200.0
_WARMUP_STABILIZE_S = 1.5
_MAX_BOUNDED_MLG_ROW_RATE_HZ = 105.0  # <= 100 Hz cap + 5% measurement margin
_FREEZE_CEILING_MS = 500.0
_LAG_P95_CEILING_MS = 150.0
_IDLE_FREEZE_CEILING_MS = 250.0
_IDLE_LAG_P95_CEILING_MS = 50.0
_CPU_WARN_STREAM_MS_PER_S = 650.0
_CPU_WARN_RECORDING_MS_PER_S = 750.0
_CPU_WARN_IDLE_MS_PER_S = 150.0
_MIN_TIMEPLOT_SCROLL_ADVANCE_S = 3.0
_MIN_SPARKLINE_POINTS = 16
_MAX_SPARKLINE_DECIMATED_POINTS = 256
_PROBE_WINDOW_S = 5.0
_SCROLL_PROBE_WINDOW_S = 6.0
_IDLE_PAINT_SETTLE_S = 2.4
_IDLE_PROBE_WINDOW_S = 3.0


def _wait_record_button_enabled(session: StudioSession, *, timeout: float = 10.0) -> None:
    wait_until(
        lambda: bool(session.client.get_widget_info({"ui_id": "shell.btn.record"}).get("enabled")),
        timeout=timeout,
        description="shell.btn.record enabled",
    )


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_stream_active(snapshot: dict[str, Any]) -> bool:
    ctrl = _as_dict(snapshot.get("controller"))
    model = _as_dict(ctrl.get("model"))
    frame_hz = float(model.get("telemetry_frame_hz") or 0.0)
    completed_groups = int(model.get("completed_groups") or 0)
    return frame_hz > 0.0 and completed_groups > 0


def _extract_history_span(snapshot: dict[str, Any]) -> tuple[float, int]:
    ctrl = _as_dict(snapshot.get("controller"))
    hist = _as_dict(ctrl.get("history"))
    span_s = float(hist.get("span_s") or 0.0)
    length = int(hist.get("length") or 0)
    return span_s, length


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _index_visible_widgets(items: Any) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    if not isinstance(items, list):
        return indexed
    for item in items:
        if (
            isinstance(item, dict)
            and item.get("visible")
            and not item.get("collapsed", False)
            and item.get("in_viewport", True)
            and item.get("id")
        ):
            indexed[str(item["id"])] = item
    return indexed


def _summarize_telemetry_scroll(
    before_snap: dict[str, Any],
    after_snap: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    before_sec = _as_dict(before_snap.get("telemetry_widgets"))
    after_sec = _as_dict(after_snap.get("telemetry_widgets"))
    before_plots = _index_visible_widgets(before_sec.get("time_plots"))
    after_plots = _index_visible_widgets(after_sec.get("time_plots"))
    before_sparks = _index_visible_widgets(before_sec.get("sparklines"))
    after_sparks = _index_visible_widgets(after_sec.get("sparklines"))

    plot_advances: list[float] = []
    plots_ready = 0
    plots_array = 0
    for wid, a_plot in after_plots.items():
        t_after = _opt_float(a_plot.get("traces_t_end"))
        t_before = _opt_float(before_plots.get(wid, {}).get("traces_t_end"))
        if bool(a_plot.get("traces_pixmap_ready")):
            plots_ready += 1
        if bool(a_plot.get("window_uses_array")):
            plots_array += 1
        if t_after is not None and t_before is not None:
            plot_advances.append(round(t_after - t_before, 3))

    sparks_decimated = 0
    sparks_advanced = 0
    for wid, a_spark in after_sparks.items():
        pts = _opt_int(a_spark.get("sparkline_points")) or 0
        if _MIN_SPARKLINE_POINTS <= pts <= _MAX_SPARKLINE_DECIMATED_POINTS:
            sparks_decimated += 1
        s_after = _opt_float(a_spark.get("last_spark_at"))
        s_before = _opt_float(before_sparks.get(wid, {}).get("last_spark_at"))
        if (
            s_after is not None
            and s_before is not None
            and (s_after - s_before) >= _MIN_TIMEPLOT_SCROLL_ADVANCE_S
        ):
            sparks_advanced += 1

    min_advance = min(plot_advances) if plot_advances else 0.0
    passed = (
        len(after_plots) >= 2
        and plots_ready == len(after_plots)
        and len(plot_advances) == len(after_plots)
        and min_advance >= _MIN_TIMEPLOT_SCROLL_ADVANCE_S
        and len(after_sparks) >= 8
        and sparks_decimated == len(after_sparks)
        and sparks_advanced == len(after_sparks)
    )
    summary = {
        "visible_time_plots": len(after_plots),
        "plots_pixmap_ready": plots_ready,
        "plots_window_using_array": plots_array,
        "plot_t_end_advances_s": plot_advances,
        "min_plot_t_end_advance_s": min_advance,
        "visible_sparklines": len(after_sparks),
        "sparklines_decimated": sparks_decimated,
        "sparklines_advanced": sparks_advanced,
    }
    detail = (
        f"plots={plots_ready}/{len(after_plots)} (min_dt={min_advance:.2f}s, "
        f"array_diag={plots_array}/{len(after_plots)}), "
        f"sparklines={sparks_decimated}/{len(after_sparks)} "
        f"advanced={sparks_advanced}/{len(after_sparks)}"
    )
    return passed, detail, summary


def _summarize_idle_paint_gating(
    before_snap: dict[str, Any],
    after_snap: dict[str, Any],
) -> tuple[bool, int, str, dict[str, Any]]:
    before_sec = _as_dict(before_snap.get("telemetry_widgets"))
    after_sec = _as_dict(after_snap.get("telemetry_widgets"))
    before_plots = _index_visible_widgets(before_sec.get("time_plots"))
    after_plots = _index_visible_widgets(after_sec.get("time_plots"))
    before_sparks = _index_visible_widgets(before_sec.get("sparklines"))
    after_sparks = _index_visible_widgets(after_sec.get("sparklines"))
    before_scales = _index_visible_widgets(before_sec.get("scales"))
    after_scales = _index_visible_widgets(after_sec.get("scales"))
    before_tables = _index_visible_widgets(before_sec.get("channel_tables"))
    after_tables = _index_visible_widgets(after_sec.get("channel_tables"))

    plots_tracked = sum(
        1
        for wid, a_plot in after_plots.items()
        if _opt_float(a_plot.get("canvas_now_mono")) is not None
        and _opt_float(before_plots.get(wid, {}).get("canvas_now_mono")) is not None
    )
    sparks_tracked = sum(
        1
        for wid, a_spark in after_sparks.items()
        if (_opt_int(a_spark.get("last_refresh_bucket")) or -1) >= 0
        and (_opt_int(before_sparks.get(wid, {}).get("last_refresh_bucket")) or -1) >= 0
    )
    scales_tracked = sum(
        1
        for wid, a_scale in after_scales.items()
        if (_opt_int(a_scale.get("last_refresh_bucket")) or -1) >= 0
        and (_opt_int(before_scales.get(wid, {}).get("last_refresh_bucket")) or -1) >= 0
    )
    tables_tracked = sum(
        1
        for wid, a_table in after_tables.items()
        if (_opt_int(a_table.get("last_refresh_bucket")) or -1) >= 0
        and (_opt_int(before_tables.get(wid, {}).get("last_refresh_bucket")) or -1) >= 0
    )

    plot_refreshes = sum(
        1
        for wid, a_plot in after_plots.items()
        if a_plot.get("canvas_now_mono") != before_plots.get(wid, {}).get("canvas_now_mono")
        or a_plot.get("traces_t_end") != before_plots.get(wid, {}).get("traces_t_end")
    )
    spark_rebuilds = sum(
        1
        for wid, a_spark in after_sparks.items()
        if a_spark.get("last_spark_at") != before_sparks.get(wid, {}).get("last_spark_at")
    )
    spark_bucket_refreshes = sum(
        1
        for wid, a_spark in after_sparks.items()
        if a_spark.get("last_refresh_bucket")
        != before_sparks.get(wid, {}).get("last_refresh_bucket")
    )
    scale_bucket_refreshes = sum(
        1
        for wid, a_scale in after_scales.items()
        if a_scale.get("last_refresh_bucket")
        != before_scales.get(wid, {}).get("last_refresh_bucket")
    )
    table_refreshes = sum(
        1
        for wid, a_table in after_tables.items()
        if a_table.get("last_refresh_bucket")
        != before_tables.get(wid, {}).get("last_refresh_bucket")
        or a_table.get("last_refresh_at") != before_tables.get(wid, {}).get("last_refresh_at")
    )
    pending_before = int(before_sec.get("pending_deadline_cards") or 0)
    pending_after = int(after_sec.get("pending_deadline_cards") or 0)
    total_refreshes = (
        plot_refreshes
        + spark_rebuilds
        + spark_bucket_refreshes
        + scale_bucket_refreshes
        + table_refreshes
    )
    passed = (
        len(after_plots) >= 2
        and plots_tracked == len(after_plots)
        and len(after_sparks) >= 8
        and sparks_tracked == len(after_sparks)
        and len(after_scales) >= 1
        and scales_tracked == len(after_scales)
        and len(after_tables) >= 1
        and tables_tracked == len(after_tables)
        and total_refreshes == 0
        and pending_before == 0
        and pending_after == 0
    )
    summary = {
        "visible_time_plots": len(after_plots),
        "plots_tracked": plots_tracked,
        "visible_sparklines": len(after_sparks),
        "sparklines_tracked": sparks_tracked,
        "visible_scales": len(after_scales),
        "scales_tracked": scales_tracked,
        "visible_channel_tables": len(after_tables),
        "channel_tables_tracked": tables_tracked,
        "plot_refreshes": plot_refreshes,
        "sparkline_rebuilds": spark_rebuilds,
        "sparkline_bucket_refreshes": spark_bucket_refreshes,
        "scale_bucket_refreshes": scale_bucket_refreshes,
        "channel_table_refreshes": table_refreshes,
        "total_card_refreshes": total_refreshes,
        "pending_deadline_cards_before": pending_before,
        "pending_deadline_cards": pending_after,
    }
    detail = (
        f"plot_refreshes={plot_refreshes}, spark_rebuilds={spark_rebuilds}, "
        f"spark_buckets={spark_bucket_refreshes}, scale_buckets={scale_bucket_refreshes}, "
        f"table_refreshes={table_refreshes}, "
        f"pending_deadlines={pending_before}->{pending_after}"
    )
    return passed, total_refreshes, detail, summary


def _wait_live_stream_quiesced(perf: PerfClient, *, timeout: float = 5.0) -> None:
    prev_groups: int | None = None
    stable_ticks = 0

    def _is_quiesced() -> bool:
        nonlocal prev_groups, stable_ticks
        snap = perf.probe_snapshot()
        ctrl = _as_dict(snap.get("controller"))
        inbox = _as_dict(ctrl.get("inbox"))
        model = _as_dict(ctrl.get("model"))
        pending = _opt_int(inbox.get("pending_frames"))
        groups = _opt_int(model.get("completed_groups"))
        if pending != 0 or groups is None:
            stable_ticks = 0
            prev_groups = groups
            return False
        if groups == prev_groups:
            stable_ticks += 1
        else:
            stable_ticks = 0
            prev_groups = groups
        return stable_ticks >= 2

    wait_until(
        _is_quiesced,
        timeout=timeout,
        poll_interval=0.15,
        description="paused CAN inbox drained and completed_groups settled",
    )


def test_perf_high_rate_can_streaming_and_30s_timeplot_scroll(
    studio_launcher: Callable[..., StudioSession],
    perf_recorder: PerfScenarioRecorder,
) -> None:
    """Measure 2,000 fps CAN streaming (recording OFF/ON) and 30s TimePlot steady scroll."""
    workspace = build_dense_perf_workspace()
    with VirtualEcuProcess(
        broadcast_hz=_CAN_BROADCAST_HZ,
        broadcast_batch_size=_CAN_BATCH_SIZE,
    ) as ecu:
        settings = virtual_can_settings(ecu.address, listen_only=True, record_trc=False)
        settings["workspace"] = workspace
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_ENABLE_CAN_DECODER": "1",
            },
            settings_overrides=settings,
        )
        client = session.client
        perf = PerfClient(client)
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            client.set_window_size(1440, 900)
            client.click({"ui_id": "shell.btn.connect"})
            wait_for_mcp_section(
                mcp,
                "connection",
                lambda c: (
                    c.get("mode") == "live" and c.get("transport_provider") == "e2e-virtual-can"
                ),
                "live high-rate VirtualECU connection",
                timeout=15.0,
            )
            wait_until(
                lambda: _is_stream_active(perf.probe_snapshot()),
                timeout=15.0,
                poll_interval=0.2,
                description="live CAN telemetry stream active",
            )
            time.sleep(_WARMUP_STABILIZE_S)
            recorded_results: list[PerfScenarioResult] = []

            # ------------------------------------------------------------------
            # Phase 1: Recording OFF (dense dashboard + CanFrameDecoderRegistry)
            # ------------------------------------------------------------------
            t0_off = time.perf_counter()
            probe_off = perf.measure_window(_PROBE_WINDOW_S, interval_ms=20)
            dur_off = time.perf_counter() - t0_off
            final_model_off = probe_off.final.get("model") or {}
            frame_hz_off = float(final_model_off.get("telemetry_frame_hz") or 0.0)
            snap_hz_off = float(final_model_off.get("snapshot_hz") or 0.0)
            listener_count_off = _opt_int(probe_off.final.get("snapshot_listener_count"))
            (
                drops_ok_off,
                drops_actual_off,
                drops_detail_off,
                inbox_drops_off,
                source_drops_off,
            ) = evaluate_drop_counters(probe_off.deltas)

            checks_off = [
                perf_recorder.check(
                    "sustained_can_frame_rate",
                    passed=frame_hz_off >= _MIN_EXPECTED_FRAME_HZ,
                    actual=round(frame_hz_off, 1),
                    threshold=f">= {_MIN_EXPECTED_FRAME_HZ:.0f} fps",
                    unit="fps",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "inbox_zero_frame_drops",
                    passed=drops_ok_off,
                    actual=drops_actual_off,
                    threshold="== 0 drops",
                    unit="frames",
                    detail=drops_detail_off,
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "snapshot_listeners_on_demand",
                    passed=listener_count_off == 0,
                    actual=listener_count_off if listener_count_off is not None else "unavailable",
                    threshold="== 0 active listeners (no ROM / Live Tuning)",
                    unit="listeners",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "gui_freeze_ceiling",
                    passed=(
                        probe_off.lag.p95 < _LAG_P95_CEILING_MS
                        and probe_off.lag.max < _FREEZE_CEILING_MS
                    ),
                    actual=probe_off.lag.max,
                    threshold=(
                        f"p95 < {_LAG_P95_CEILING_MS:.0f} ms & max < {_FREEZE_CEILING_MS:.0f} ms"
                    ),
                    kind="guardrail",
                    unit="ms",
                    detail=f"p95={probe_off.lag.p95:.2f} ms",
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "cpu_budget_warning",
                    passed=probe_off.cpu_ms_per_s < _CPU_WARN_STREAM_MS_PER_S,
                    actual=round(probe_off.cpu_ms_per_s, 1),
                    threshold=f"< {_CPU_WARN_STREAM_MS_PER_S:.0f} ms/s (soft)",
                    kind="guardrail",
                    warn_only=True,
                    unit="ms/s",
                    issue_ref="nulz-org/studio#97",
                ),
            ]
            recorded_results.append(
                perf_recorder.record(
                    scenario_id="core.can_stream_recording_off",
                    suite="core",
                    title="High-rate CAN streaming (recording OFF, dense dashboard)",
                    duration_s=dur_off,
                    metrics={
                        "telemetry_frame_hz": round(frame_hz_off, 2),
                        "snapshot_hz": round(snap_hz_off, 2),
                        "completed_groups_delta": probe_off.deltas.get("completed_groups"),
                        "snapshot_listener_count": listener_count_off,
                        "inbox_frame_limit_drops": inbox_drops_off,
                        "source_drops": source_drops_off,
                        "cpu_ms": probe_off.cpu_ms,
                        "cpu_ms_per_s": probe_off.cpu_ms_per_s,
                        "rss_end_mb": probe_off.rss_end_mb,
                        "rss_peak_mb": probe_off.rss_peak_mb,
                        "event_loop_lag_ms": probe_off.lag.to_dict(),
                    },
                    checks=checks_off,
                    issues=("nulz-org/studio#97", "nulz-org/studio#94"),
                    enforce=False,
                )
            )

            # ------------------------------------------------------------------
            # Phase 2: Recording ON (.mlg + paired .trc)
            # ------------------------------------------------------------------
            client.trigger_action(ui_id="menu.rec.trc")
            wait_for_mcp_section(
                mcp,
                "recording",
                lambda r: r.get("record_trc") is True,
                "paired TRC recording enabled",
            )
            _wait_record_button_enabled(session)
            t0_rec = time.perf_counter()
            client.trigger_action(ui_id="menu.rec.toggle")
            started_rec = wait_for_mcp_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is True
                    and isinstance(r.get("mlg_path"), str)
                    and bool(r.get("mlg_path"))
                ),
                "paired MLG+TRC recording started",
            )
            mlg_path = Path(str(started_rec["mlg_path"]))
            trc_path = Path(str(started_rec["trc_path"])) if started_rec.get("trc_path") else None

            probe_rec = perf.measure_window(_PROBE_WINDOW_S, interval_ms=20)
            rec_state_before_stop = _as_dict(probe_rec.final.get("recording"))
            if bool(rec_state_before_stop.get("active")):
                _wait_record_button_enabled(session)
                client.trigger_action(ui_id="menu.rec.toggle")

            final_rec_sec = wait_for_mcp_section(
                mcp,
                "recording",
                lambda r: is_recording_finalized(r, expect_trc=True),
                "paired MLG+TRC recording finalized or aborted",
                timeout=20.0,
            )
            dur_rec = time.perf_counter() - t0_rec
            final_snap_rec = perf.probe_snapshot()
            final_rec_ctrl = (
                final_snap_rec.get("controller", {}).get("recording", {})
                if isinstance(final_snap_rec.get("controller"), dict)
                else {}
            )
            record_status = str(final_rec_sec.get("record_status") or "")
            raw_record_status = str(final_rec_sec.get("raw_record_status") or "")
            raw_aborted = (
                bool(rec_state_before_stop.get("raw_aborted"))
                or bool(final_rec_ctrl.get("raw_aborted"))
                or any(
                    tok in raw_record_status.lower() for tok in ("incomplete", "backlog", "error")
                )
            )
            recording_aborted = (
                bool(rec_state_before_stop.get("aborted"))
                or bool(final_rec_ctrl.get("aborted"))
                or raw_aborted
            )

            mlg_metrics = inspect_mlg_file(mlg_path) if mlg_path.is_file() else None
            mlg_row_rate = mlg_metrics.row_rate_hz if mlg_metrics is not None else 0.0
            mlg_records = mlg_metrics.data_records if mlg_metrics is not None else 0
            mlg_fields = mlg_metrics.field_count if mlg_metrics is not None else 0
            mlg_truncated_tail = mlg_metrics.truncated_tail if mlg_metrics is not None else None
            trc_saved = bool(
                trc_path is not None
                and trc_path.is_file()
                and trc_path.stat().st_size > 0
                and "saved" in raw_record_status.lower()
                and not raw_aborted
            )
            recording_failed = recording_aborted or not trc_saved

            final_model_rec = probe_rec.final.get("model") or {}
            frame_hz_rec = float(final_model_rec.get("telemetry_frame_hz") or 0.0)
            (
                drops_ok_rec,
                drops_actual_rec,
                drops_detail_rec,
                inbox_drops_rec,
                source_drops_rec,
            ) = evaluate_drop_counters(probe_rec.deltas)

            checks_rec = [
                perf_recorder.check(
                    "sustained_can_frame_rate",
                    passed=frame_hz_rec >= _MIN_EXPECTED_FRAME_HZ,
                    actual=round(frame_hz_rec, 1),
                    threshold=f">= {_MIN_EXPECTED_FRAME_HZ:.0f} fps",
                    unit="fps",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "mlg_row_rate_bounded",
                    passed=(
                        mlg_metrics is not None
                        and not mlg_metrics.truncated_tail
                        and 0.0 < mlg_row_rate <= _MAX_BOUNDED_MLG_ROW_RATE_HZ
                    ),
                    actual=round(mlg_row_rate, 2),
                    threshold="<= 100 Hz (+5% margin) & complete MLG",
                    unit="Hz",
                    detail=(
                        f"records={mlg_records}, "
                        f"span={mlg_metrics.elapsed_span_s if mlg_metrics else 0.0}s, "
                        f"truncated={mlg_truncated_tail}"
                    ),
                    issue_ref="nulz-org/studio#88",
                ),
                perf_recorder.check(
                    "recording_zero_backlog_aborts",
                    passed=not recording_failed,
                    actual=recording_failed,
                    threshold="false (MLG+TRC saved cleanly)",
                    detail=(
                        f"mlg={record_status!r}, trc={raw_record_status!r}, trc_saved={trc_saved}"
                    ),
                    issue_ref="nulz-org/studio#88",
                ),
                perf_recorder.check(
                    "inbox_zero_frame_drops",
                    passed=drops_ok_rec,
                    actual=drops_actual_rec,
                    threshold="== 0 drops",
                    unit="frames",
                    detail=drops_detail_rec,
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "gui_freeze_ceiling",
                    passed=(
                        probe_rec.lag.p95 < _LAG_P95_CEILING_MS
                        and probe_rec.lag.max < _FREEZE_CEILING_MS
                        and probe_rec.lag.stalls_gt_250ms == 0
                    ),
                    actual=probe_rec.lag.max,
                    threshold=(
                        f"p95 < {_LAG_P95_CEILING_MS:.0f} ms, "
                        f"max < {_FREEZE_CEILING_MS:.0f} ms & 0 stalls > 250 ms"
                    ),
                    kind="guardrail",
                    unit="ms",
                    detail=f"p95={probe_rec.lag.p95:.2f} ms",
                    issue_ref="nulz-org/studio#88",
                ),
                perf_recorder.check(
                    "cpu_budget_warning",
                    passed=probe_rec.cpu_ms_per_s < _CPU_WARN_RECORDING_MS_PER_S,
                    actual=round(probe_rec.cpu_ms_per_s, 1),
                    threshold=f"< {_CPU_WARN_RECORDING_MS_PER_S:.0f} ms/s (soft)",
                    kind="guardrail",
                    warn_only=True,
                    unit="ms/s",
                    issue_ref="nulz-org/studio#88",
                ),
            ]
            recorded_results.append(
                perf_recorder.record(
                    scenario_id="core.can_stream_recording_on",
                    suite="core",
                    title="High-rate CAN streaming (recording ON: MLG + TRC)",
                    duration_s=dur_rec,
                    metrics={
                        "telemetry_frame_hz": round(frame_hz_rec, 2),
                        "mlg_row_rate_hz": mlg_row_rate,
                        "mlg_data_records": mlg_records,
                        "mlg_field_count": mlg_fields,
                        "mlg_elapsed_span_s": (
                            mlg_metrics.elapsed_span_s if mlg_metrics is not None else 0.0
                        ),
                        "mlg_truncated_tail": mlg_truncated_tail,
                        "trc_saved": trc_saved,
                        "recording_aborted": recording_aborted,
                        "raw_recording_aborted": raw_aborted,
                        "record_status": record_status,
                        "raw_record_status": raw_record_status,
                        "inbox_frame_limit_drops": inbox_drops_rec,
                        "source_drops": source_drops_rec,
                        "cpu_ms": probe_rec.cpu_ms,
                        "cpu_ms_per_s": probe_rec.cpu_ms_per_s,
                        "rss_end_mb": probe_rec.rss_end_mb,
                        "rss_peak_mb": probe_rec.rss_peak_mb,
                        "event_loop_lag_ms": probe_rec.lag.to_dict(),
                    },
                    checks=checks_rec,
                    issues=("nulz-org/studio#88", "nulz-org/studio#97", "nulz-org/studio#94"),
                    enforce=False,
                )
            )

            # ------------------------------------------------------------------
            # Phase 3: Full 30-second live TimePlot / TimeSeriesBuffer scroll
            # ------------------------------------------------------------------
            t0_scroll = time.perf_counter()
            wait_until(
                lambda: _extract_history_span(perf.probe_snapshot())[0] >= 29.5,
                timeout=38.0,
                poll_interval=0.25,
                description="TimeSeriesBuffer 30-second window populated",
            )
            ws_scroll_before = perf.widget_snapshot(target="telemetry_widgets")
            probe_scroll = perf.measure_window(_SCROLL_PROBE_WINDOW_S, interval_ms=20)
            ws_scroll_after = perf.widget_snapshot(target="telemetry_widgets")
            dur_scroll = time.perf_counter() - t0_scroll

            final_hist = _as_dict(probe_scroll.final.get("history"))
            hist_span_s = float(final_hist.get("span_s") or 0.0)
            hist_len = int(final_hist.get("length") or 0)
            hist_uses_array = final_hist.get("uses_array_storage")
            hist_ver_delta = int(probe_scroll.deltas.get("history_version") or 0)
            (
                drops_ok_scroll,
                drops_actual_scroll,
                drops_detail_scroll,
                inbox_drops_scroll,
                source_drops_scroll,
            ) = evaluate_drop_counters(probe_scroll.deltas)
            final_model_scroll = probe_scroll.final.get("model") or {}
            frame_hz_scroll = float(final_model_scroll.get("telemetry_frame_hz") or 0.0)
            scroll_widgets_ok, scroll_widgets_detail, scroll_widgets_summary = (
                _summarize_telemetry_scroll(ws_scroll_before, ws_scroll_after)
            )

            checks_scroll = [
                perf_recorder.check(
                    "sustained_can_frame_rate",
                    passed=frame_hz_scroll >= _MIN_EXPECTED_FRAME_HZ,
                    actual=round(frame_hz_scroll, 1),
                    threshold=f">= {_MIN_EXPECTED_FRAME_HZ:.0f} fps",
                    unit="fps",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "history_full_30s_window_populated",
                    passed=hist_span_s >= 29.0 and hist_len >= 700,
                    actual=round(hist_span_s, 2),
                    threshold=">= 29.0 s & >= 700 samples",
                    unit="s",
                    detail=f"samples={hist_len}, version_delta={hist_ver_delta}",
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "history_array_storage_active",
                    passed=hist_uses_array is True,
                    actual=hist_uses_array if hist_uses_array is not None else "unavailable",
                    threshold="true (diagnostic: array('d') TimeSeriesBuffer)",
                    kind="metric",
                    enforced=False,
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "timeplot_and_sparklines_live_rendered",
                    passed=scroll_widgets_ok,
                    actual=scroll_widgets_summary["min_plot_t_end_advance_s"],
                    threshold=(
                        f">= 2 live plots advancing >= {_MIN_TIMEPLOT_SCROLL_ADVANCE_S:.1f} s & "
                        f">= 8 live decimated sparklines"
                    ),
                    unit="s",
                    detail=scroll_widgets_detail,
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "inbox_zero_frame_drops",
                    passed=drops_ok_scroll,
                    actual=drops_actual_scroll,
                    threshold="== 0 drops",
                    unit="frames",
                    detail=drops_detail_scroll,
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "gui_freeze_ceiling",
                    passed=(
                        probe_scroll.lag.max < _FREEZE_CEILING_MS
                        and probe_scroll.lag.p95 < _LAG_P95_CEILING_MS
                    ),
                    actual=probe_scroll.lag.p95,
                    threshold=(
                        f"p95 < {_LAG_P95_CEILING_MS:.0f} ms & max < {_FREEZE_CEILING_MS:.0f} ms"
                    ),
                    kind="guardrail",
                    unit="ms",
                    detail=f"max={probe_scroll.lag.max:.1f} ms",
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "cpu_budget_warning",
                    passed=probe_scroll.cpu_ms_per_s < _CPU_WARN_STREAM_MS_PER_S,
                    actual=round(probe_scroll.cpu_ms_per_s, 1),
                    threshold=f"< {_CPU_WARN_STREAM_MS_PER_S:.0f} ms/s (soft)",
                    kind="guardrail",
                    warn_only=True,
                    unit="ms/s",
                    issue_ref="nulz-org/studio#94",
                ),
            ]
            recorded_results.append(
                perf_recorder.record(
                    scenario_id="core.timeplot_30s_scroll",
                    suite="core",
                    title="Full 30-second live TimePlot / TimeSeriesBuffer scroll",
                    duration_s=dur_scroll,
                    metrics={
                        "telemetry_frame_hz": round(frame_hz_scroll, 2),
                        "history_span_s": round(hist_span_s, 3),
                        "history_length": hist_len,
                        "history_uses_array_storage": hist_uses_array,
                        "history_version_delta": hist_ver_delta,
                        "telemetry_widgets": scroll_widgets_summary,
                        "inbox_frame_limit_drops": inbox_drops_scroll,
                        "source_drops": source_drops_scroll,
                        "cpu_ms": probe_scroll.cpu_ms,
                        "cpu_ms_per_s": probe_scroll.cpu_ms_per_s,
                        "rss_end_mb": probe_scroll.rss_end_mb,
                        "rss_peak_mb": probe_scroll.rss_peak_mb,
                        "event_loop_lag_ms": probe_scroll.lag.to_dict(),
                    },
                    checks=checks_scroll,
                    issues=("nulz-org/studio#94", "nulz-org/studio#97"),
                    enforce=False,
                )
            )

            # ------------------------------------------------------------------
            # Phase 4: Connected live-idle _paint_tick gating (want_fast=True, 0 frames)
            # ------------------------------------------------------------------
            with VirtualEcuControlClient.from_addr(ecu.address) as ecu_ctrl:
                ecu_ctrl.set_broadcast_paused(paused=True)
            _wait_live_stream_quiesced(perf, timeout=5.0)
            time.sleep(_IDLE_PAINT_SETTLE_S)
            deadline_settle_timed_out = False
            try:
                wait_until(
                    lambda: (
                        int(
                            _as_dict(
                                perf.widget_snapshot(target="telemetry_widgets").get(
                                    "telemetry_widgets"
                                )
                            ).get("pending_deadline_cards")
                            or 0
                        )
                        == 0
                    ),
                    timeout=3.0,
                    poll_interval=0.1,
                    description="deferred card refresh deadlines settled while live-idle",
                )
            except TimeoutError:
                deadline_settle_timed_out = True
            t0_idle = time.perf_counter()
            ws_idle_before = perf.widget_snapshot(target="telemetry_widgets")
            probe_idle = perf.measure_window(_IDLE_PROBE_WINDOW_S, interval_ms=20)
            ws_idle_after = perf.widget_snapshot(target="telemetry_widgets")
            dur_idle = time.perf_counter() - t0_idle

            idle_hist_delta = int(probe_idle.deltas.get("history_version") or 0)
            idle_groups_delta = int(probe_idle.deltas.get("completed_groups") or 0)
            idle_live_connected = get_mcp_section(mcp, "connection").get("mode") == "live"
            idle_ok, idle_refreshes, idle_detail, idle_summary = _summarize_idle_paint_gating(
                ws_idle_before, ws_idle_after
            )
            idle_summary["deadline_settle_timed_out"] = deadline_settle_timed_out
            idle_gating_passed = (
                idle_live_connected and idle_hist_delta == 0 and idle_groups_delta == 0 and idle_ok
            )
            checks_idle = [
                perf_recorder.check(
                    "live_idle_paint_ticks_gated",
                    passed=idle_gating_passed,
                    actual=idle_refreshes,
                    threshold="== 0 card refreshes & 0 pending deadlines while live-idle",
                    unit="refreshes",
                    detail=(
                        f"{idle_detail}, settle_timeout={deadline_settle_timed_out}, "
                        f"live={idle_live_connected}, hist_delta={idle_hist_delta}, "
                        f"groups_delta={idle_groups_delta}"
                    ),
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "gui_freeze_ceiling",
                    passed=(
                        probe_idle.lag.p95 < _IDLE_LAG_P95_CEILING_MS
                        and probe_idle.lag.max < _IDLE_FREEZE_CEILING_MS
                    ),
                    actual=probe_idle.lag.max,
                    threshold=(
                        f"p95 < {_IDLE_LAG_P95_CEILING_MS:.0f} ms & "
                        f"max < {_IDLE_FREEZE_CEILING_MS:.0f} ms"
                    ),
                    kind="guardrail",
                    unit="ms",
                    detail=f"p95={probe_idle.lag.p95:.2f} ms",
                    issue_ref="nulz-org/studio#94",
                ),
                perf_recorder.check(
                    "cpu_budget_warning",
                    passed=probe_idle.cpu_ms_per_s < _CPU_WARN_IDLE_MS_PER_S,
                    actual=round(probe_idle.cpu_ms_per_s, 1),
                    threshold=f"< {_CPU_WARN_IDLE_MS_PER_S:.0f} ms/s (soft)",
                    kind="guardrail",
                    warn_only=True,
                    unit="ms/s",
                    issue_ref="nulz-org/studio#94",
                ),
            ]
            recorded_results.append(
                perf_recorder.record(
                    scenario_id="core.live_idle_paint_gating",
                    suite="core",
                    title="Connected live-idle paint tick gating (dense dashboard, 0 frames)",
                    duration_s=dur_idle,
                    metrics={
                        "live_connected": idle_live_connected,
                        "completed_groups_delta": idle_groups_delta,
                        "history_version_delta": idle_hist_delta,
                        "pending_deadline_cards": idle_summary["pending_deadline_cards"],
                        "deadline_settle_timed_out": deadline_settle_timed_out,
                        "telemetry_widgets": idle_summary,
                        "cpu_ms": probe_idle.cpu_ms,
                        "cpu_ms_per_s": probe_idle.cpu_ms_per_s,
                        "rss_end_mb": probe_idle.rss_end_mb,
                        "rss_peak_mb": probe_idle.rss_peak_mb,
                        "event_loop_lag_ms": probe_idle.lag.to_dict(),
                    },
                    checks=checks_idle,
                    issues=("nulz-org/studio#94",),
                    enforce=False,
                )
            )
            perf_recorder.enforce_results(recorded_results)
        finally:
            dismiss_active_modal_if_any(session)
