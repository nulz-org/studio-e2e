"""VQ plugin E2E performance scenarios: CAN v3 streaming, MLG schema, and 1 MiB SH7058 ROM."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.perf_client import PerfClient, inspect_mlg_file, measure_action_ms, summarize_latencies
from perf_suites._helpers import (
    clear_search_filter,
    dismiss_active_modal_if_any,
    ensure_rom_tree_visible,
    evaluate_drop_counters,
    evaluate_filter_coalescing,
    is_recording_finalized,
    measure_rapid_filter_typing,
    open_file_via_menu,
    parse_mcp_payload,
    select_worst_lag_dict,
    virtual_can_settings,
    wait_for_mcp_section,
    wait_until,
)
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import build_vq_synthetic_rom

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.perf_report import PerfScenarioRecorder

pytestmark = [pytest.mark.plugin_vq, pytest.mark.perf]

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_VQ_PLUGIN_ID = "nulz.vq"
_VQ_PRESET_ID = "vq-default-preset"

# VirtualHitachiVqCore emits 32 CAN frames per tick (9 VQ v3 + 23 stock Nissan IDs).
# 75 Hz * 32 frames/tick = 2,400 CAN frames/s.
_VQ_BROADCAST_HZ = 75.0
_MIN_VQ_FRAME_HZ = 1200.0
_WARMUP_STABILIZE_S = 1.5
_MAX_MLG_FIELDS_WITHOUT_WATCH = 200
_MAX_BOUNDED_MLG_ROW_RATE_HZ = 105.0
_PROBE_WINDOW_S = 5.0
_FREEZE_CEILING_MS = 500.0
_LAG_P95_CEILING_MS = 150.0
_CPU_WARN_VQ_STREAM_MS_PER_S = 650.0
_ROM_ACTION_CEILING_MS = 2000.0
_ROM_LAG_CEILING_MS = 1000.0
_MAX_COALESCED_INTERMEDIATE_REBUILDS = 2

_JK08A_3D_PRIMARY_LABEL = "Intake CVTC Target - Main"
_JK08A_3D_SECONDARY_LABEL = "Fuel Compensation - Main"
_JK08A_2D_LABEL = "Accelerator Pedal High-State Hysteresis"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _is_vq_stream_active(snapshot: dict[str, Any]) -> bool:
    ctrl = _as_dict(snapshot.get("controller"))
    model = _as_dict(ctrl.get("model"))
    frame_hz = float(model.get("telemetry_frame_hz") or 0.0)
    completed_groups = int(model.get("completed_groups") or 0)
    return frame_hz > 0.0 and completed_groups > 0


def _wait_record_button_enabled(session: StudioSession, *, timeout: float = 10.0) -> None:
    wait_until(
        lambda: bool(session.client.get_widget_info({"ui_id": "shell.btn.record"}).get("enabled")),
        timeout=timeout,
        description="shell.btn.record enabled",
    )


def _extract_rom_tree_state(snap: dict[str, Any]) -> tuple[str, int, int, str, int | None]:
    sec = _as_dict(snap.get("rom_tree"))
    return (
        str(sec.get("signature") or ""),
        int(sec.get("table_item_count") or 0),
        int(sec.get("visible_count") or 0),
        str(sec.get("search_text") or ""),
        _opt_int(sec.get("optional_rebuild_count")),
    )


def _extract_rom_params_state(snap: dict[str, Any]) -> tuple[str, int, int, str, int | None]:
    sec = _as_dict(snap.get("rom_params"))
    raw_cards = sec.get("cards")
    cards: list[dict[str, Any]] = (
        [card for card in raw_cards if isinstance(card, dict)]
        if isinstance(raw_cards, list)
        else []
    )
    target = next(
        (card for card in cards if card.get("visible")),
        cards[0] if cards else {},
    )
    return (
        str(target.get("signature") or ""),
        int(target.get("row_frame_count") or 0),
        int(target.get("visible_count") or 0),
        str(target.get("search_text") or ""),
        _opt_int(target.get("optional_rebuild_count")),
    )


def test_perf_vq_high_rate_can_and_mlg_schema(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    perf_recorder: PerfScenarioRecorder,
) -> None:
    """Verify VQ high-rate CAN v3 streaming, MLG field count without watch:*, and row rate."""
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=_VQ_BROADCAST_HZ,
        cal_id="JK08A",
    )
    server.start()
    try:
        ecu_addr = f"{server.host}:{server.port}"
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR, vq_plugin_dir),
            extra_enabled_plugins=(_ECU_PACK_ID, _VQ_PLUGIN_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu_addr},
            settings_overrides=virtual_can_settings(ecu_addr, listen_only=True, record_trc=False),
        )
        client = session.client
        perf = PerfClient(client)
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            client.set_window_size(1440, 900)
            applied_vq = parse_mcp_payload(
                mcp.call_tool("manage_presets", {"action": "apply", "preset_id": _VQ_PRESET_ID})
            )
            assert applied_vq.get("preset_id") == _VQ_PRESET_ID
            client.click({"ui_id": "shell.btn.connect"})
            wait_for_mcp_section(
                mcp,
                "connection",
                lambda c: (
                    c.get("mode") == "live" and c.get("transport_provider") == "e2e-virtual-can"
                ),
                "live VQ VirtualHitachiServer connection",
                timeout=15.0,
            )
            wait_until(
                lambda: _is_vq_stream_active(perf.probe_snapshot()),
                timeout=15.0,
                poll_interval=0.2,
                description="VQ live CAN telemetry stream active",
            )
            time.sleep(_WARMUP_STABILIZE_S)

            client.trigger_action(ui_id="menu.rec.trc")
            wait_for_mcp_section(
                mcp, "recording", lambda r: r.get("record_trc") is True, "record_trc enabled"
            )
            _wait_record_button_enabled(session)

            t0 = time.perf_counter()
            client.trigger_action(ui_id="menu.rec.toggle")
            started_rec = wait_for_mcp_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is True
                    and isinstance(r.get("mlg_path"), str)
                    and bool(r.get("mlg_path"))
                ),
                "VQ paired MLG+TRC recording started",
            )
            mlg_path = Path(str(started_rec["mlg_path"]))
            trc_path = Path(str(started_rec["trc_path"])) if started_rec.get("trc_path") else None

            probe = perf.measure_window(_PROBE_WINDOW_S, interval_ms=20)
            rec_before_stop = _as_dict(probe.final.get("recording"))
            if bool(rec_before_stop.get("active")):
                _wait_record_button_enabled(session)
                client.trigger_action(ui_id="menu.rec.toggle")

            final_rec_sec = wait_for_mcp_section(
                mcp,
                "recording",
                lambda r: is_recording_finalized(r, expect_trc=True),
                "VQ paired MLG+TRC recording finalized or aborted",
                timeout=20.0,
            )
            duration_s = time.perf_counter() - t0
            final_snap = perf.probe_snapshot()
            final_rec_ctrl = (
                final_snap.get("controller", {}).get("recording", {})
                if isinstance(final_snap.get("controller"), dict)
                else {}
            )
            record_status = str(final_rec_sec.get("record_status") or "")
            raw_record_status = str(final_rec_sec.get("raw_record_status") or "")
            raw_aborted = (
                bool(rec_before_stop.get("raw_aborted"))
                or bool(final_rec_ctrl.get("raw_aborted"))
                or any(
                    tok in raw_record_status.lower() for tok in ("incomplete", "backlog", "error")
                )
            )
            recording_aborted = (
                bool(rec_before_stop.get("aborted"))
                or bool(final_rec_ctrl.get("aborted"))
                or raw_aborted
            )

            mlg = inspect_mlg_file(mlg_path) if mlg_path.is_file() else None
            mlg_fields = mlg.field_count if mlg is not None else 0
            mlg_watch_fields = mlg.watch_field_count if mlg is not None else 0
            mlg_row_rate = mlg.row_rate_hz if mlg is not None else 0.0
            mlg_records = mlg.data_records if mlg is not None else 0
            mlg_truncated_tail = mlg.truncated_tail if mlg is not None else None
            trc_saved = bool(
                trc_path is not None
                and trc_path.is_file()
                and trc_path.stat().st_size > 0
                and "saved" in raw_record_status.lower()
                and not raw_aborted
            )
            recording_failed = recording_aborted or not trc_saved

            final_model = probe.final.get("model") or {}
            frame_hz = float(final_model.get("telemetry_frame_hz") or 0.0)
            listener_count = _opt_int(probe.final.get("snapshot_listener_count"))
            (
                drops_ok,
                drops_actual,
                drops_detail,
                inbox_drops,
                source_drops,
            ) = evaluate_drop_counters(probe.deltas)

            checks = [
                perf_recorder.check(
                    "vq_sustained_can_frame_rate",
                    passed=frame_hz >= _MIN_VQ_FRAME_HZ,
                    actual=round(frame_hz, 1),
                    threshold=f">= {_MIN_VQ_FRAME_HZ:.0f} fps",
                    unit="fps",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "mlg_no_inactive_watch_explosion",
                    passed=(
                        mlg is not None
                        and mlg_watch_fields == 0
                        and mlg_fields <= _MAX_MLG_FIELDS_WITHOUT_WATCH
                    ),
                    actual=mlg_fields,
                    threshold=f"<= {_MAX_MLG_FIELDS_WITHOUT_WATCH} fields & 0 watch:*",
                    unit="fields",
                    detail=f"watch_fields={mlg_watch_fields}",
                    issue_ref="nulz-org/vq#342",
                ),
                perf_recorder.check(
                    "mlg_row_rate_bounded",
                    passed=(
                        mlg is not None
                        and not mlg.truncated_tail
                        and 0.0 < mlg_row_rate <= _MAX_BOUNDED_MLG_ROW_RATE_HZ
                    ),
                    actual=round(mlg_row_rate, 2),
                    threshold="<= 100 Hz (+5% margin) & complete MLG",
                    unit="Hz",
                    detail=(
                        f"records={mlg_records}, "
                        f"span={mlg.elapsed_span_s if mlg else 0.0}s, "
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
                    passed=drops_ok,
                    actual=drops_actual,
                    threshold="== 0 drops",
                    unit="frames",
                    detail=drops_detail,
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "snapshot_listeners_on_demand",
                    passed=listener_count == 0,
                    actual=listener_count if listener_count is not None else "unavailable",
                    threshold="== 0 active listeners (no ROM / Live Tuning)",
                    unit="listeners",
                    issue_ref="nulz-org/studio#97",
                ),
                perf_recorder.check(
                    "gui_freeze_ceiling",
                    passed=(
                        probe.lag.p95 < _LAG_P95_CEILING_MS and probe.lag.max < _FREEZE_CEILING_MS
                    ),
                    actual=probe.lag.max,
                    threshold=(
                        f"p95 < {_LAG_P95_CEILING_MS:.0f} ms & max < {_FREEZE_CEILING_MS:.0f} ms"
                    ),
                    kind="guardrail",
                    unit="ms",
                    detail=f"p95={probe.lag.p95:.2f} ms",
                    issue_ref="nulz-org/studio#88",
                ),
                perf_recorder.check(
                    "cpu_budget_warning",
                    passed=probe.cpu_ms_per_s < _CPU_WARN_VQ_STREAM_MS_PER_S,
                    actual=round(probe.cpu_ms_per_s, 1),
                    threshold=f"< {_CPU_WARN_VQ_STREAM_MS_PER_S:.0f} ms/s (soft)",
                    kind="guardrail",
                    warn_only=True,
                    unit="ms/s",
                    issue_ref="nulz-org/studio#97",
                ),
            ]
            perf_recorder.record(
                scenario_id="vq.can_v3_stream_mlg",
                suite="vq",
                title="VQ CAN v3 high-rate stream (2,400 fps) and MLG field/rate bounds",
                duration_s=duration_s,
                metrics={
                    "telemetry_frame_hz": round(frame_hz, 2),
                    "snapshot_listener_count": listener_count,
                    "mlg_field_count": mlg_fields,
                    "mlg_watch_field_count": mlg_watch_fields,
                    "mlg_row_rate_hz": mlg_row_rate,
                    "mlg_data_records": mlg_records,
                    "mlg_truncated_tail": mlg_truncated_tail,
                    "trc_saved": trc_saved,
                    "recording_aborted": recording_aborted,
                    "raw_recording_aborted": raw_aborted,
                    "record_status": record_status,
                    "raw_record_status": raw_record_status,
                    "inbox_frame_limit_drops": inbox_drops,
                    "source_drops": source_drops,
                    "cpu_ms": probe.cpu_ms,
                    "cpu_ms_per_s": probe.cpu_ms_per_s,
                    "rss_end_mb": probe.rss_end_mb,
                    "rss_peak_mb": probe.rss_peak_mb,
                    "event_loop_lag_ms": probe.lag.to_dict(),
                },
                checks=checks,
                issues=("nulz-org/vq#342", "nulz-org/studio#88", "nulz-org/studio#97"),
            )
        finally:
            dismiss_active_modal_if_any(session)
    finally:
        server.stop()


def test_perf_vq_1mb_sh7058_rom_editor(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    perf_recorder: PerfScenarioRecorder,
    tmp_path: Path,
) -> None:
    """Measure 1 MiB SH7058 (JK08A) ROM editing, Undo/Redo, and Diagnostics/DTC filter latency."""
    rom_path = tmp_path / "jk08a_1mb.bin"
    rom_path.write_bytes(build_vq_synthetic_rom("JK08A"))

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        settings_overrides={"show_fps_overlay": False},
    )
    client = session.client
    perf = PerfClient(client)
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        client.set_window_size(1440, 900)
        t0 = time.perf_counter()

        open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring="Loaded ROM JK08A",
        )
        client.wait_for({"ui_id": "dock.rom_tree.tree"})

        for table_label in (
            _JK08A_3D_PRIMARY_LABEL,
            _JK08A_3D_SECONDARY_LABEL,
            _JK08A_2D_LABEL,
        ):
            ensure_rom_tree_visible(session)
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains=table_label,
                double_click=True,
                expand=True,
            )
            client.process_events(rounds=2)

        client.trigger_action(action_key="rom.params")
        client.wait_for({"ui_id": "rom3d.table_canvas"})
        client.wait_for({"ui_id": "romparams.search"})

        info_before = parse_mcp_payload(mcp.call_tool("get_rom_info"))
        assert info_before["loaded"] is True
        assert info_before["xmlid"] == "JK08A"
        rev_before = int(info_before["revision"])

        canvas_loc: dict[str, Any] = {"ui_id": "rom3d.table_canvas", "index": 0}
        client.click(canvas_loc)
        client.process_events(rounds=2)

        edit_latencies_ms: list[float] = []
        undo_redo_latencies_ms: list[float] = []
        perf.probe_start(interval_ms=20)
        try:
            for _ in range(20):
                _, ms = measure_action_ms(lambda: client.key_press("equal", locator=canvas_loc))
                edit_latencies_ms.append(ms)
            for _ in range(10):
                _, ms = measure_action_ms(lambda: client.trigger_action(ui_id="menu.rom.undo"))
                undo_redo_latencies_ms.append(ms)
            for _ in range(10):
                _, ms = measure_action_ms(lambda: client.trigger_action(ui_id="menu.rom.redo"))
                undo_redo_latencies_ms.append(ms)
            client.process_events(rounds=3)
        finally:
            edit_probe = perf.probe_stop()

        info_after = parse_mcp_payload(mcp.call_tool("get_rom_info"))
        assert int(info_after["revision"]) > rev_before

        ensure_rom_tree_visible(session)
        rom_tree_filter = measure_rapid_filter_typing(
            session,
            perf,
            search_locator={"ui_id": "dock.rom_tree.search"},
            target="rom_tree",
            extract_state=_extract_rom_tree_state,
            query_text="ignition",
        )
        clear_search_filter(session, {"ui_id": "dock.rom_tree.search"})

        params_filter = measure_rapid_filter_typing(
            session,
            perf,
            search_locator={"ui_id": "romparams.search"},
            target="rom_params",
            extract_state=_extract_rom_params_state,
            query_text="catalyst",
        )

        duration_s = time.perf_counter() - t0
        edit_lat = summarize_latencies(edit_latencies_ms)
        undo_redo_lat = summarize_latencies(undo_redo_latencies_ms)
        max_action_ms = max(
            edit_lat.max_ms,
            undo_redo_lat.max_ms,
            float(rom_tree_filter["latency_ms"]["max_ms"]),
            float(params_filter["latency_ms"]["max_ms"]),
        )
        worst_lag = select_worst_lag_dict(
            edit_probe.lag.to_dict(),
            rom_tree_filter["event_loop_lag_ms"],
            params_filter["event_loop_lag_ms"],
        )
        max_lag_ms = float(worst_lag.get("max") or 0.0)

        rom_tree_ok, rom_tree_detail = evaluate_filter_coalescing(
            rom_tree_filter,
            max_intermediate_rebuilds=_MAX_COALESCED_INTERMEDIATE_REBUILDS,
        )
        params_ok, params_detail = evaluate_filter_coalescing(
            params_filter,
            max_intermediate_rebuilds=_MAX_COALESCED_INTERMEDIATE_REBUILDS,
        )

        filter_threshold = (
            f"<= {_MAX_COALESCED_INTERMEDIATE_REBUILDS} / 8 chars & filter reduces rows"
        )
        checks = [
            perf_recorder.check(
                "vq_rom_tree_filter_rebuild_coalescing",
                passed=rom_tree_ok,
                actual=int(rom_tree_filter["intermediate_rebuilds"]),
                threshold=filter_threshold,
                unit="rebuilds",
                detail=rom_tree_detail,
                issue_ref="nulz-org/studio#95",
            ),
            perf_recorder.check(
                "vq_rom_params_filter_rebuild_coalescing",
                passed=params_ok,
                actual=int(params_filter["intermediate_rebuilds"]),
                threshold=filter_threshold,
                unit="rebuilds",
                detail=params_detail,
                issue_ref="nulz-org/studio#91",
            ),
            perf_recorder.check(
                "vq_rom_action_latency_freeze_ceiling",
                passed=max_action_ms < _ROM_ACTION_CEILING_MS,
                actual=round(max_action_ms, 2),
                threshold=f"< {_ROM_ACTION_CEILING_MS:.0f} ms",
                kind="guardrail",
                unit="ms",
                issue_ref="nulz-org/studio#95",
            ),
            perf_recorder.check(
                "vq_gui_freeze_ceiling",
                passed=max_lag_ms < _ROM_LAG_CEILING_MS,
                actual=round(max_lag_ms, 2),
                threshold=f"< {_ROM_LAG_CEILING_MS:.0f} ms",
                kind="guardrail",
                unit="ms",
                issue_ref="nulz-org/studio#95",
            ),
        ]
        perf_recorder.record(
            scenario_id="vq.rom_1mb_sh7058",
            suite="vq",
            title="VQ 1 MiB SH7058 (JK08A) ROM edits and Diagnostics/DTC filter latency",
            duration_s=duration_s,
            metrics={
                "rom_size_bytes": rom_path.stat().st_size,
                "edit_latency_p50_ms": edit_lat.p50_ms,
                "edit_latency_p95_ms": edit_lat.p95_ms,
                "edit_latency_max_ms": edit_lat.max_ms,
                "undo_redo_latency_p95_ms": undo_redo_lat.p95_ms,
                "edit_burst_cpu_ms": edit_probe.cpu_ms,
                "cpu_ms_per_s": edit_probe.cpu_ms_per_s,
                "rss_end_mb": edit_probe.rss_end_mb,
                "rss_peak_mb": edit_probe.rss_peak_mb,
                "edit_event_loop_lag_ms": edit_probe.lag.to_dict(),
                "event_loop_lag_ms": worst_lag,
                "filters": {
                    "rom_tree": rom_tree_filter,
                    "rom_params": params_filter,
                },
            },
            checks=checks,
            issues=("nulz-org/studio#95", "nulz-org/studio#91"),
        )
    finally:
        dismiss_active_modal_if_any(session)
