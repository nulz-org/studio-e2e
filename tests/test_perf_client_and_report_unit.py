"""Standalone unit tests for harness perf client, reporter, MLG parser, and _perf_sys."""

from __future__ import annotations

import ast
import importlib.util
import json
import struct
import sys
from array import array
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

import pytest

from harness.app_launcher import REPO_ROOT
from harness.perf_client import (
    PerfClient,
    inspect_mlg_file,
    measure_action_ms,
    percentile,
    summarize_latencies,
)
from harness.perf_report import (
    JSON_REPORT_NAME,
    MARKDOWN_REPORT_NAME,
    PerfCheck,
    PerfScenarioRecorder,
    PerfScenarioResult,
    aggregate_status,
    enforce_scenario_checks,
    evaluate_check,
    write_perf_report,
)
from lab.virtual_ecu.rom_fixture import compute_sum16_be
from perf_suites._helpers import (
    build_dense_perf_workspace,
    evaluate_drop_counters,
    evaluate_filter_coalescing,
    is_recording_finalized,
    select_worst_lag_dict,
)
from perf_suites.core._rom_perf_fixture import (
    PERF_CHECKSUM_FIELD_ADDR,
    PERF_ROM_ID,
    PERF_ROM_SIZE,
    write_perf_1mb_rom_fixture,
)


def _encode_mlg_field(name: str, field_type: int, *, units: str = "", category: str = "") -> bytes:
    name_b = name.encode("ascii")[:33].ljust(34, b"\x00")
    units_b = units.encode("ascii")[:9].ljust(10, b"\x00")
    cat_b = category.encode("ascii")[:33].ljust(34, b"\x00")
    return (
        struct.pack(">B", field_type)
        + name_b
        + units_b
        + struct.pack(">Bffb", 0, 1.0, 0.0, 2)
        + cat_b
    )


def _write_test_mlg(
    path: Path,
    field_specs: list[tuple[str, int]],
    rows: list[tuple[float, list[int | float]]],
    *,
    markers: Sequence[tuple[float, str]] = (),
    truncate_tail: bool = False,
) -> Path:
    fmt_map = {4: "I", 7: "f"}
    rec_struct = struct.Struct(">" + "".join(fmt_map[ft] for _, ft in field_specs))
    data_begin = 24 + len(field_specs) * 89
    chunks = [
        struct.pack(
            ">6sHIIIHH",
            b"MLVLG",
            2,
            1_767_225_600,
            0,
            data_begin,
            rec_struct.size,
            len(field_specs),
        )
    ]
    for name, ft in field_specs:
        chunks.append(_encode_mlg_field(name, ft))

    counter = 0
    for elapsed_s, values in rows:
        ticks = round(elapsed_s * 100_000) & 0xFFFF
        payload = rec_struct.pack(*values)
        chunks.append(
            bytes((0, counter & 0xFF))
            + struct.pack(">H", ticks)
            + payload
            + bytes((sum(payload) & 0xFF,))
        )
        counter += 1
    for elapsed_s, msg in markers:
        ticks = round(elapsed_s * 100_000) & 0xFFFF
        raw_msg = msg.encode("ascii")[:49].ljust(50, b"\x00")
        chunks.append(bytes((1, counter & 0xFF)) + struct.pack(">H", ticks) + raw_msg)
        counter += 1
    raw = b"".join(chunks)
    if truncate_tail:
        raw += b"\x00\x01\x02"
    path.write_bytes(raw)
    return path


class _FakeBridgeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        async_dispatch: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del async_dispatch
        self.calls.append((method, dict(params or {}), timeout))
        if method == "perf_probe_start":
            return {"started": True, "interval_ms": (params or {}).get("interval_ms", 20)}
        if method == "perf_probe_stop":
            return {
                "elapsed_s": 2.5,
                "interval_ms": 20,
                "cpu_ms": 250.0,
                "cpu_ms_per_s": 100.0,
                "cpu_user_ms_per_s": 80.0,
                "cpu_system_ms_per_s": 20.0,
                "rss_start_mb": 110.0,
                "rss_end_mb": 115.5,
                "rss_peak_mb": 118.0,
                "rss_delta_mb": 5.5,
                "event_loop_lag_ms": {
                    "count": 120,
                    "p50": 1.2,
                    "p95": 4.8,
                    "p99": 9.1,
                    "max": 18.4,
                    "mean": 2.1,
                    "max_gap_ms": 38.4,
                    "stalls_gt_100ms": 0,
                    "stalls_gt_250ms": 0,
                },
                "baseline": {"source_drops": 0},
                "final": {"source_drops": 0},
                "deltas": {"frame_limit_drops": 0, "completed_groups": 500},
                "chat_widgets": {"ticks_with_segments": 10, "segment_widget_replacements": 0},
            }
        if method == "perf_probe_snapshot":
            return {"rss_mb": 112.0, "probe_active": True}
        if method == "perf_widget_snapshot":
            return {"target": (params or {}).get("target", "all"), "rom_tree": {"available": True}}
        raise AssertionError(f"Unexpected method: {method}")


def test_perf_client_wrappers_and_latency_helpers() -> None:
    fake = _FakeBridgeClient()
    perf = PerfClient(fake)

    start = perf.probe_start(interval_ms=25, track_chat_widgets=True)
    assert start["started"] is True
    snap = perf.probe_snapshot()
    assert snap["probe_active"] is True
    wsnap = perf.widget_snapshot(target="rom_tree")
    assert wsnap["target"] == "rom_tree"
    result = perf.probe_stop()

    assert result.elapsed_s == 2.5
    assert result.cpu_ms_per_s == 100.0
    assert result.rss_end_mb == 115.5
    assert result.lag.p95 == 4.8
    assert result.lag.max == 18.4
    assert result.deltas["completed_groups"] == 500
    assert result.chat_widgets is not None
    assert result.chat_widgets["segment_widget_replacements"] == 0
    assert [c[0] for c in fake.calls] == [
        "perf_probe_start",
        "perf_probe_snapshot",
        "perf_widget_snapshot",
        "perf_probe_stop",
    ]

    val, elapsed_ms = measure_action_ms(lambda: 42)
    assert val == 42
    assert elapsed_ms >= 0.0

    assert percentile([], 0.5) == 0.0
    assert percentile([7.5], 0.95) == 7.5
    lat = summarize_latencies([10.0, 20.0, 30.0, 40.0, 50.0])
    assert lat.count == 5
    assert lat.min_ms == 10.0
    assert lat.p50_ms == 30.0
    assert lat.max_ms == 50.0
    assert lat.mean_ms == 30.0


def test_inspect_mlg_file_metrics_and_watch_field_detection(tmp_path: Path) -> None:
    fields = [
        ("Date", 4),
        ("Elapsed", 7),
        ("engine_rpm", 7),
        ("watch:ram_001", 7),
        ("watch:ram_002", 7),
    ]
    rows = [
        (0.0, [1_767_225_600, 0.0, 1200.0, 1.0, 2.0]),
        (0.02, [1_767_225_600, 0.02, 1400.0, 1.1, 2.1]),
        (0.04, [1_767_225_600, 0.04, 1600.0, 1.2, 2.2]),
        (0.06, [1_767_225_600, 0.06, 1800.0, 1.3, 2.3]),
        (0.08, [1_767_225_600, 0.08, 2000.0, 1.4, 2.4]),
        (0.10, [1_767_225_600, 0.10, 2200.0, 1.5, 2.5]),
    ]
    mlg_path = _write_test_mlg(
        tmp_path / "sample.mlg",
        fields,
        rows,
        markers=[(0.05, "Marker 1")],
    )
    metrics = inspect_mlg_file(mlg_path)
    assert metrics.field_count == 5
    assert metrics.watch_field_count == 2
    assert metrics.data_records == 6
    assert metrics.marker_records == 1
    assert metrics.elapsed_span_s == pytest.approx(0.10, abs=1e-3)
    assert metrics.row_rate_hz == pytest.approx(50.0, abs=0.5)
    assert metrics.truncated_tail is False

    trunc_path = _write_test_mlg(tmp_path / "trunc.mlg", fields, rows[:2], truncate_tail=True)
    trunc_metrics = inspect_mlg_file(trunc_path)
    assert trunc_metrics.data_records == 2
    assert trunc_metrics.truncated_tail is True


def test_perf_report_observe_enforce_and_multi_suite_merge(tmp_path: Path) -> None:
    report_dir = tmp_path / "perf"

    # Observe mode records fail_if_enforced without raising.
    obs_rec = PerfScenarioRecorder(mode="observe", report_dir=report_dir, qpa_platform="offscreen")
    chk_fail_obs = obs_rec.check(
        "mlg_row_rate_bounded",
        passed=False,
        actual=1800.0,
        threshold="<= 100 Hz",
        unit="Hz",
        issue_ref="nulz-org/studio#88",
    )
    chk_warn = obs_rec.check(
        "soft_budget",
        passed=False,
        actual=420.0,
        threshold="< 300 ms/s",
        warn_only=True,
        kind="guardrail",
        unit="ms/s",
    )
    assert chk_fail_obs.status == "fail_if_enforced"
    assert chk_fail_obs.gate == "observe"
    assert chk_warn.status == "warn"
    assert chk_warn.gate == "warn"
    assert aggregate_status((chk_warn, chk_fail_obs)) == "fail_if_enforced"

    res_core = obs_rec.record(
        scenario_id="core.can_stream_recording_on",
        suite="core",
        title="Core CAN recording",
        duration_s=5.2,
        metrics={
            "telemetry_frame_hz": 2000.0,
            "mlg_row_rate_hz": 1800.0,
            "cpu_ms_per_s": 310.0,
            "rss_end_mb": 140.0,
            "event_loop_lag_ms": {"p50": 1.1, "p95": 6.2, "max": 22.0},
        },
        checks=(chk_fail_obs, chk_warn),
        issues=("nulz-org/studio#88",),
    )
    assert res_core.status == "fail_if_enforced"

    # Append a VQ scenario into the same report directory -> combined JSON + Markdown.
    vq_chk = evaluate_check(
        "mlg_no_inactive_watch_explosion",
        passed=True,
        actual=62,
        threshold="<= 200 fields",
        mode="observe",
        unit="fields",
        issue_ref="nulz-org/vq#342",
    )
    res_vq = PerfScenarioResult(
        scenario_id="vq.can_v3_stream_mlg",
        suite="vq",
        title="VQ CAN v3 stream",
        mode="observe",
        status="pass",
        duration_s=5.1,
        metrics={"mlg_field_count": 62, "cpu_ms_per_s": 180.0, "rss_end_mb": 152.0},
        checks=(vq_chk,),
        issues=("nulz-org/vq#342",),
    )
    json_path, md_path = write_perf_report(report_dir, (res_vq,), merge_existing=True)
    assert json_path.name == JSON_REPORT_NAME
    assert md_path.name == MARKDOWN_REPORT_NAME

    doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert doc["summary"]["total_scenarios"] == 2
    assert {s["scenario_id"] for s in doc["scenarios"]} == {
        "core.can_stream_recording_on",
        "vq.can_v3_stream_mlg",
    }
    md_text = md_path.read_text(encoding="utf-8")
    assert "core.can_stream_recording_on" in md_text
    assert "vq.can_v3_stream_mlg" in md_text
    assert "fail_if_enforced" in md_text
    assert "| Gate |" in md_text
    assert "nulz-org/vq#342" in md_text

    # Legacy JSON without an explicit gate field derives gate safely from status.
    legacy_obs = PerfCheck.from_dict(
        {"name": "legacy", "status": "fail_if_enforced", "actual": 1, "threshold": "== 0"}
    )
    legacy_warn = PerfCheck.from_dict(
        {"name": "legacy_w", "status": "warn", "actual": 1, "threshold": "< 1"}
    )
    legacy_pass = PerfCheck.from_dict(
        {"name": "legacy_p", "status": "pass", "actual": 0, "threshold": "== 0"}
    )
    assert legacy_obs.gate == "observe"
    assert legacy_warn.gate == "warn"
    assert legacy_pass.gate == "enforce"

    # Enforce mode persists report and raises AssertionError on failing promoted invariant,
    # while keeping explicitly staged (enforced=False) checks in observe/fail_if_enforced.
    enf_rec = PerfScenarioRecorder(mode="enforce", report_dir=tmp_path / "perf-enforce")
    staged_chk = enf_rec.check(
        "rom_tree_filter_rebuild_coalescing",
        passed=False,
        actual=8,
        threshold="<= 2 / 8 chars",
        enforced=False,
        issue_ref="nulz-org/studio#95",
    )
    assert staged_chk.gate == "observe"
    assert staged_chk.status == "fail_if_enforced"
    staged_res = enf_rec.record(
        scenario_id="core.rom_editor_1mb",
        suite="core",
        title="Staged ROM editor scenario",
        duration_s=2.0,
        metrics={},
        checks=(staged_chk,),
    )
    assert staged_res.status == "fail_if_enforced"

    fail_chk = enf_rec.check(
        "segment_widgets_reused_in_place",
        passed=False,
        actual=42,
        threshold="== 0 replacements",
        issue_ref="nulz-org/studio#96",
    )
    assert fail_chk.gate == "enforce"
    assert fail_chk.status == "fail"
    with pytest.raises(AssertionError, match="segment_widgets_reused_in_place"):
        enf_rec.record(
            scenario_id="core.agent_chat_burst",
            suite="core",
            title="Agent chat burst",
            duration_s=3.0,
            metrics={},
            checks=(fail_chk,),
        )
    assert (tmp_path / "perf-enforce" / JSON_REPORT_NAME).is_file()
    enforce_scenario_checks(res_vq)  # Observe mode does not raise

    # Deferred enforcement persists all multi-phase scenarios before failing together.
    def_dir = tmp_path / "perf-deferred"
    def_rec = PerfScenarioRecorder(mode="enforce", report_dir=def_dir)
    fail_a = def_rec.check("phase_a_check", passed=False, actual=1, threshold="== 0")
    fail_b = def_rec.check("phase_b_check", passed=False, actual=2, threshold="== 0")
    res_a = def_rec.record(
        scenario_id="core.phase_a",
        suite="core",
        title="Phase A",
        duration_s=1.0,
        metrics={},
        checks=(fail_a,),
        enforce=False,
    )
    res_b = def_rec.record(
        scenario_id="core.phase_b",
        suite="core",
        title="Phase B",
        duration_s=1.0,
        metrics={},
        checks=(fail_b,),
        enforce=False,
    )
    def_doc = json.loads((def_dir / JSON_REPORT_NAME).read_text(encoding="utf-8"))
    assert {s["scenario_id"] for s in def_doc["scenarios"]} == {"core.phase_a", "core.phase_b"}
    with pytest.raises(AssertionError) as exc_info:
        def_rec.enforce_results((res_a, res_b))
    assert "core.phase_a" in str(exc_info.value)
    assert "core.phase_b" in str(exc_info.value)


def test_bridge_perf_sys_is_toolkit_free_and_cross_platform() -> None:
    perf_sys_path = REPO_ROOT / "plugins" / "nulz_e2e_bridge" / "nulz_e2e_bridge" / "_perf_sys.py"
    tree = ast.parse(perf_sys_path.read_text(encoding="utf-8"), filename=str(perf_sys_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"PySide6", "shiboken6", "PySide6QtAds", "resource"}), (
        f"Forbidden import in _perf_sys.py: {sorted(imported)}"
    )

    spec = importlib.util.spec_from_file_location("_test_perf_sys", perf_sys_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rss = mod.read_current_rss_bytes()
    if sys.platform.startswith(("linux", "darwin", "win32")):
        assert isinstance(rss, int) and rss > 0
    proc_s, user_s, sys_s = mod.read_process_cpu()
    assert proc_s >= 0.0 and user_s >= 0.0 and sys_s >= 0.0

    fake_stats = SimpleNamespace(
        pending_frames=3,
        pending_reliable=0,
        frame_limit_drops=1,
        sealed_frame_drops=0,
        last_sequence=100,
        port_frame_limit_drops=1,
    )
    fake_win = SimpleNamespace(
        controller=SimpleNamespace(
            source_state="connected",
            source_drops=1,
            stale_discards=0,
            data_epoch=2,
            active_source_port=object(),
            _snapshot_listeners=[],
            inbox=SimpleNamespace(try_stats=lambda _p=None: fake_stats),
            history=SimpleNamespace(
                version=42,
                earliest_time=1.0,
                latest_time=31.0,
                window_seconds=30.0,
                _times=array("d", [1.0, 31.0]),
            ),
            clock=SimpleNamespace(monotonic=lambda: 100.0),
            model=SimpleNamespace(
                stats=lambda _now: SimpleNamespace(
                    snapshot_hz=120.0,
                    telemetry_frame_hz=2000.0,
                    completed_groups=500,
                    error_frames=0,
                    malformed_frames=0,
                    schema_mismatches=0,
                    last_snapshot_age=0.01,
                )
            ),
            recorder=SimpleNamespace(_abort_requested=True, _abort_reason="backlog"),
            record_status="MLG incomplete: backlog",
            raw_record_status="TRC: 1000 frames",
            _last_recording_elapsed=4.5,
            _mlg_bindings=(
                SimpleNamespace(key="engine_rpm", name="engine_rpm"),
                SimpleNamespace(key="watch:foo", name="watch:foo"),
            ),
        )
    )
    snap = mod.snapshot_controller_state(fake_win)
    assert snap["snapshot_listener_count"] == 0
    assert snap["inbox"]["frame_limit_drops"] == 1
    assert snap["history"]["span_s"] == 30.0
    assert snap["history"]["uses_array_storage"] is True
    assert snap["model"]["telemetry_frame_hz"] == 2000.0
    assert snap["recording"]["aborted"] is True
    assert snap["recording"]["raw_aborted"] is False
    assert snap["recording"]["mlg_binding_count"] == 2
    assert snap["recording"]["mlg_watch_binding_count"] == 1

    # Retry transient try_stats() contention and flag raw TRC incomplete errors.
    attempts = {"count": 0}

    def _flaky_try_stats(_p=None):
        attempts["count"] += 1
        return None if attempts["count"] < 3 else fake_stats

    fake_win.controller.inbox = SimpleNamespace(try_stats=_flaky_try_stats)
    fake_win.controller.recorder = None
    fake_win.controller.record_status = "MLG: saved run.mlg, 100 snapshots"
    fake_win.controller.raw_record_status = "TRC incomplete: run.trc: raw log backlog exhausted"
    snap_retry = mod.snapshot_controller_state(fake_win)
    assert attempts["count"] == 3
    assert snap_retry["inbox"]["busy"] is False
    assert snap_retry["inbox"]["frame_limit_drops"] == 1
    assert snap_retry["recording"]["raw_aborted"] is True
    assert snap_retry["recording"]["aborted"] is True

    fake_win.controller.inbox = SimpleNamespace(try_stats=lambda _p=None: None)
    snap_busy = mod.snapshot_controller_state(fake_win)
    assert snap_busy["inbox"] == {"busy": True}


def test_perf_suite_helpers_drop_recording_filter_and_lag_selection() -> None:
    ok, actual, detail, inbox_d, src_d = evaluate_drop_counters(
        {"frame_limit_drops": 0, "source_drops": 0}
    )
    assert ok is True and actual == 0 and inbox_d == 0 and src_d == 0 and "inbox=0" in detail

    ok_miss, actual_miss, detail_miss, inbox_m, src_m = evaluate_drop_counters(
        {"frame_limit_drops": None, "source_drops": 0}
    )
    assert ok_miss is False and actual_miss == "unavailable"
    assert inbox_m is None and src_m == 0 and "frame_limit_drops=None" in detail_miss

    assert (
        is_recording_finalized(
            {
                "recording": False,
                "record_status": "MLG: saved a.mlg",
                "raw_record_status": "TRC: saving a.trc",
            },
            expect_trc=True,
        )
        is False
    )
    assert (
        is_recording_finalized(
            {
                "recording": False,
                "record_status": "MLG: saved a.mlg",
                "raw_record_status": "TRC: saved a.trc, 100 frames",
            },
            expect_trc=True,
        )
        is True
    )
    assert (
        is_recording_finalized(
            {
                "recording": False,
                "record_status": "MLG: saved a.mlg",
                "raw_record_status": "TRC incomplete: a.trc: backlog",
            },
            expect_trc=True,
        )
        is True
    )

    in_place_ok, in_place_detail = evaluate_filter_coalescing(
        {
            "query": "catalyst",
            "final_search_text": "catalyst",
            "initial_count": 18,
            "final_count": 18,
            "initial_visible_count": 18,
            "final_visible_count": 3,
            "intermediate_rebuilds": 0,
            "settled_rebuild": False,
        },
        max_intermediate_rebuilds=0,
        require_in_place=True,
    )
    assert in_place_ok is True
    assert "visible=18->3" in in_place_detail
    assert "settled_rebuild=False" in in_place_detail

    settled_rebuild_fail, _ = evaluate_filter_coalescing(
        {
            "query": "catalyst",
            "final_search_text": "catalyst",
            "initial_count": 18,
            "final_count": 3,
            "initial_visible_count": 18,
            "final_visible_count": 3,
            "intermediate_rebuilds": 0,
            "settled_rebuild": True,
        },
        max_intermediate_rebuilds=0,
        require_in_place=True,
    )
    assert settled_rebuild_fail is False

    rebuilt_count_fail, _ = evaluate_filter_coalescing(
        {
            "query": "catalyst",
            "final_search_text": "catalyst",
            "initial_count": 18,
            "final_count": 3,
            "initial_visible_count": 18,
            "final_visible_count": 3,
            "intermediate_rebuilds": 0,
            "settled_rebuild": False,
        },
        max_intermediate_rebuilds=0,
        require_in_place=True,
    )
    assert rebuilt_count_fail is False

    debounced_rebuild_ok, _ = evaluate_filter_coalescing(
        {
            "query": "ignition",
            "final_search_text": "ignition",
            "initial_count": 140,
            "final_count": 14,
            "initial_visible_count": 140,
            "final_visible_count": 14,
            "intermediate_rebuilds": 0,
            "settled_rebuild": True,
        },
        max_intermediate_rebuilds=2,
        require_in_place=False,
    )
    assert debounced_rebuild_ok is True

    no_filter_ok, _ = evaluate_filter_coalescing(
        {
            "query": "catalyst",
            "final_search_text": "catalyst",
            "initial_count": 18,
            "final_count": 18,
            "initial_visible_count": 18,
            "final_visible_count": 18,
            "intermediate_rebuilds": 0,
        },
        max_intermediate_rebuilds=2,
    )
    assert no_filter_ok is False

    drift_ok, _ = evaluate_filter_coalescing(
        {
            "query": "catalyst",
            "final_search_text": "catalyst",
            "initial_count": 0,
            "final_count": 0,
            "initial_visible_count": 0,
            "final_visible_count": 0,
            "intermediate_rebuilds": 0,
        },
        max_intermediate_rebuilds=2,
    )
    assert drift_ok is False

    worst = select_worst_lag_dict(
        {"p50": 1.0, "p95": 5.0, "max": 200.0},
        {"p50": 2.0, "p95": 15.0, "max": 1731.5},
        {"p50": 1.5, "p95": 8.0, "max": 450.0},
    )
    assert worst["max"] == 1731.5 and worst["p95"] == 15.0


def test_dense_workspace_and_1mb_rom_fixture_validity(tmp_path: Path) -> None:
    ws = build_dense_perf_workspace()
    widgets = ws["tabs"][0]["widgets"]
    assert len(widgets) == 12
    assert len(ws["virtuals"]) == 3
    for i, a in enumerate(widgets):
        assert a["x"] >= 0
        assert a["x"] + a["w"] <= 28
        assert a["h"] >= 3
        for b in widgets[i + 1 :]:
            overlaps = (
                a["x"] < b["x"] + b["w"]
                and b["x"] < a["x"] + a["w"]
                and a["y"] < b["y"] + b["h"]
                and b["y"] < a["y"] + a["h"]
            )
            assert not overlaps, f"Overlapping widgets: {a['id']} vs {b['id']}"

    rom_path, defs_path = write_perf_1mb_rom_fixture(tmp_path / "rom_fixture")
    rom_bytes = rom_path.read_bytes()
    assert len(rom_bytes) == PERF_ROM_SIZE
    stored = int.from_bytes(
        rom_bytes[PERF_CHECKSUM_FIELD_ADDR : PERF_CHECKSUM_FIELD_ADDR + 2], "big"
    )
    assert stored == compute_sum16_be(rom_bytes, 0, PERF_CHECKSUM_FIELD_ADDR)

    defs_doc = json.loads(defs_path.read_text(encoding="utf-8"))
    rom_def = defs_doc["roms"][0]
    assert rom_def["rom_id"]["xmlid"] == PERF_ROM_ID
    tables = rom_def["tables"]
    assert len(tables) == 140
    bitwise_tables = [t for t in tables if t["type"] == "BitwiseSwitch"]
    assert len(bitwise_tables) == 18
    total_bits = sum(len(t.get("bits", ())) for t in bitwise_tables)
    assert total_bits == 144
    catalyst_banks = sum(
        1
        for tbl in bitwise_tables
        if any("catalyst" in str(bit.get("name", "")).lower() for bit in tbl.get("bits", ()))
    )
    assert catalyst_banks == 3
