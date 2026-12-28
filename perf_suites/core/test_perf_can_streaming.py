"""Core E2E performance scenarios for high-rate CAN streaming and 30s TimePlot scroll."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.perf_client import PerfClient, inspect_mlg_file
from lab.virtual_ecu import VirtualEcuProcess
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
_PROBE_WINDOW_S = 5.0
_SCROLL_PROBE_WINDOW_S = 6.0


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
                    "gui_freeze_ceiling",
                    passed=probe_off.lag.max < _FREEZE_CEILING_MS,
                    actual=probe_off.lag.max,
                    threshold=f"< {_FREEZE_CEILING_MS:.0f} ms",
                    kind="guardrail",
                    unit="ms",
                    issue_ref="nulz-org/studio#94",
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
                        probe_rec.lag.max < _FREEZE_CEILING_MS
                        and probe_rec.lag.stalls_gt_250ms == 0
                    ),
                    actual=probe_rec.lag.max,
                    threshold=f"< {_FREEZE_CEILING_MS:.0f} ms & 0 stalls > 250 ms",
                    kind="guardrail",
                    unit="ms",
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
            probe_scroll = perf.measure_window(_SCROLL_PROBE_WINDOW_S, interval_ms=20)
            dur_scroll = time.perf_counter() - t0_scroll

            final_hist = _as_dict(probe_scroll.final.get("history"))
            hist_span_s = float(final_hist.get("span_s") or 0.0)
            hist_len = int(final_hist.get("length") or 0)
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

            checks_scroll = [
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
                        probe_scroll.lag.max < _FREEZE_CEILING_MS and probe_scroll.lag.p95 < 150.0
                    ),
                    actual=probe_scroll.lag.p95,
                    threshold=f"p95 < 150 ms & max < {_FREEZE_CEILING_MS:.0f} ms",
                    kind="guardrail",
                    unit="ms",
                    detail=f"max={probe_scroll.lag.max:.1f} ms",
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
                        "history_version_delta": hist_ver_delta,
                        "inbox_frame_limit_drops": inbox_drops_scroll,
                        "source_drops": source_drops_scroll,
                        "cpu_ms": probe_scroll.cpu_ms,
                        "cpu_ms_per_s": probe_scroll.cpu_ms_per_s,
                        "rss_end_mb": probe_scroll.rss_end_mb,
                        "rss_peak_mb": probe_scroll.rss_peak_mb,
                        "event_loop_lag_ms": probe_scroll.lag.to_dict(),
                    },
                    checks=checks_scroll,
                    issues=("nulz-org/studio#94",),
                    enforce=False,
                )
            )
            assert get_mcp_section(mcp, "connection").get("mode") == "live"
            perf_recorder.enforce_results(recorded_results)
        finally:
            dismiss_active_modal_if_any(session)
