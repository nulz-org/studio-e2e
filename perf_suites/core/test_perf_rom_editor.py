"""Core E2E performance scenario for 1 MiB ROM editor edits, focus, and filter coalescing."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.perf_client import PerfClient, measure_action_ms, summarize_latencies
from perf_suites._helpers import (
    dismiss_active_modal_if_any,
    ensure_channel_catalog_visible,
    ensure_rom_tree_visible,
    evaluate_filter_coalescing,
    measure_rapid_filter_typing,
    open_file_via_menu,
    parse_mcp_payload,
    select_worst_lag_dict,
)
from perf_suites.core._rom_perf_fixture import PERF_ROM_ID, write_perf_1mb_rom_fixture

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.perf_report import PerfScenarioRecorder

pytestmark = pytest.mark.perf

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_SEQUENTIAL_EDITS = 20
_UNDO_REDO_STEPS = 10
_MAX_COALESCED_INTERMEDIATE_REBUILDS = 2
_ACTION_FREEZE_CEILING_MS = 2000.0
_LAG_FREEZE_CEILING_MS = 1000.0


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _extract_rom_tree_state(snap: dict[str, Any]) -> tuple[str, int, int, str, int | None]:
    sec = _as_dict(snap.get("rom_tree"))
    return (
        str(sec.get("signature") or ""),
        int(sec.get("table_item_count") or 0),
        int(sec.get("visible_count") or 0),
        str(sec.get("search_text") or ""),
        _opt_int(sec.get("optional_rebuild_count")),
    )


def _extract_channel_catalog_state(snap: dict[str, Any]) -> tuple[str, int, int, str, int | None]:
    sec = _as_dict(snap.get("channel_catalog"))
    return (
        str(sec.get("signature") or ""),
        int(sec.get("channel_item_count") or 0),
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


def test_perf_1mb_rom_editor_and_filter_coalescing(
    studio_launcher: Callable[..., StudioSession],
    perf_recorder: PerfScenarioRecorder,
    tmp_path: Path,
) -> None:
    """Measure 1 MiB ROM edits, Undo/Redo, table switching, and rapid filter typing."""
    rom_path, defs_path = write_perf_1mb_rom_fixture(tmp_path / "rom_1mb")
    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
        extra_env={"NULZ_E2E_ENABLE_CAN_DECODER": "1"},
        settings_overrides={"show_fps_overlay": False},
    )
    client = session.client
    perf = PerfClient(client)
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        client.set_window_size(1440, 900)
        t0_all = time.perf_counter()

        open_file_via_menu(
            session,
            "menu.rom.load_defs",
            defs_path,
            toast_substring=defs_path.name,
        )
        open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {PERF_ROM_ID}",
        )
        client.wait_for({"ui_id": "dock.rom_tree.tree"})

        # Open multiple 3D, 2D, and Diagnostics/DTC Params cards on the workspace tab.
        for label in (
            "Fuel Map 3D 01",
            "Ignition Map 3D 02",
            "Fuel Curve 2D 01",
            "Ignition Curve 2D 02",
            "Diagnostic Monitor Bank 01",
        ):
            ensure_rom_tree_visible(session)
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains=label,
                double_click=True,
                expand=True,
            )
            client.process_events(rounds=2)

        client.wait_for({"ui_id": "rom3d.table_canvas"})
        client.wait_for({"ui_id": "rom2d.curve_canvas"})
        client.wait_for({"ui_id": "romparams.search"})

        info_before = parse_mcp_payload(mcp.call_tool("get_rom_info"))
        assert info_before["loaded"] is True
        assert info_before["xmlid"] == PERF_ROM_ID
        rev_before = int(info_before["revision"])

        # ------------------------------------------------------------------
        # 1. 20 sequential cell edits + 10 Undo + 10 Redo
        # ------------------------------------------------------------------
        canvas_loc: dict[str, Any] = {"ui_id": "rom3d.table_canvas", "index": 0}
        client.click(canvas_loc)
        client.process_events(rounds=2)

        edit_latencies_ms: list[float] = []
        undo_redo_latencies_ms: list[float] = []
        perf.probe_start(interval_ms=20)
        try:
            for _ in range(_SEQUENTIAL_EDITS):
                _, ms = measure_action_ms(lambda: client.key_press("equal", locator=canvas_loc))
                edit_latencies_ms.append(ms)
            for _ in range(_UNDO_REDO_STEPS):
                _, ms = measure_action_ms(lambda: client.trigger_action(ui_id="menu.rom.undo"))
                undo_redo_latencies_ms.append(ms)
            for _ in range(_UNDO_REDO_STEPS):
                _, ms = measure_action_ms(lambda: client.trigger_action(ui_id="menu.rom.redo"))
                undo_redo_latencies_ms.append(ms)
            client.process_events(rounds=3)
        finally:
            edit_probe = perf.probe_stop()

        info_after = parse_mcp_payload(mcp.call_tool("get_rom_info"))
        rev_after = int(info_after["revision"])
        assert rev_after > rev_before, (
            f"Expected ROM revision to advance after edits: before={rev_before}, after={rev_after}"
        )

        # ------------------------------------------------------------------
        # 2. Opening / focusing additional tables
        # ------------------------------------------------------------------
        open_latencies_ms: list[float] = []
        for table_label in (
            "Boost Map 3D 03",
            "Cam Timing Map 3D 04",
            "Fuel Map 3D 01",
            "Boost Curve 2D 03",
            "Ignition Map 3D 02",
        ):
            ensure_rom_tree_visible(session)
            _, ms = measure_action_ms(
                lambda lbl=table_label: client.select_list_item(
                    {"ui_id": "dock.rom_tree.tree"},
                    text_contains=lbl,
                    double_click=True,
                    expand=True,
                )
            )
            open_latencies_ms.append(ms)
            client.process_events(rounds=2)

        # ------------------------------------------------------------------
        # 3. Rapid character-by-character filter typing & rebuild coalescing
        # ------------------------------------------------------------------
        ensure_rom_tree_visible(session)
        rom_tree_filter = measure_rapid_filter_typing(
            session,
            perf,
            search_locator={"ui_id": "dock.rom_tree.search"},
            target="rom_tree",
            extract_state=_extract_rom_tree_state,
            query_text="ignition",
        )
        client.set_text({"ui_id": "dock.rom_tree.search"}, "")
        client.process_events(rounds=2)

        ensure_channel_catalog_visible(session)
        catalog_filter = measure_rapid_filter_typing(
            session,
            perf,
            search_locator={"ui_id": "dock.channels.search"},
            target="channel_catalog",
            extract_state=_extract_channel_catalog_state,
            query_text="throttle",
        )
        client.set_text({"ui_id": "dock.channels.search"}, "")
        client.process_events(rounds=2)

        params_filter = measure_rapid_filter_typing(
            session,
            perf,
            search_locator={"ui_id": "romparams.search"},
            target="rom_params",
            extract_state=_extract_rom_params_state,
            query_text="catalyst",
        )

        duration_s = time.perf_counter() - t0_all
        edit_lat = summarize_latencies(edit_latencies_ms)
        undo_redo_lat = summarize_latencies(undo_redo_latencies_ms)
        open_lat = summarize_latencies(open_latencies_ms)

        max_action_ms = max(
            edit_lat.max_ms,
            undo_redo_lat.max_ms,
            open_lat.max_ms,
            float(rom_tree_filter["latency_ms"]["max_ms"]),
            float(catalog_filter["latency_ms"]["max_ms"]),
            float(params_filter["latency_ms"]["max_ms"]),
        )
        worst_lag = select_worst_lag_dict(
            edit_probe.lag.to_dict(),
            rom_tree_filter["event_loop_lag_ms"],
            catalog_filter["event_loop_lag_ms"],
            params_filter["event_loop_lag_ms"],
        )
        max_lag_ms = float(worst_lag.get("max") or 0.0)

        rom_tree_ok, rom_tree_detail = evaluate_filter_coalescing(
            rom_tree_filter,
            max_intermediate_rebuilds=_MAX_COALESCED_INTERMEDIATE_REBUILDS,
        )
        catalog_ok, catalog_detail = evaluate_filter_coalescing(
            catalog_filter,
            max_intermediate_rebuilds=_MAX_COALESCED_INTERMEDIATE_REBUILDS,
        )
        params_ok, params_detail = evaluate_filter_coalescing(
            params_filter,
            max_intermediate_rebuilds=_MAX_COALESCED_INTERMEDIATE_REBUILDS,
        )

        filter_threshold = (
            f"<= {_MAX_COALESCED_INTERMEDIATE_REBUILDS} / 8 chars & filter reduces rows"
        )
        # Pending upstream ROM editor / filter coalescing fixes (studio#95, studio#91).
        checks = [
            perf_recorder.check(
                "rom_tree_filter_rebuild_coalescing",
                passed=rom_tree_ok,
                actual=int(rom_tree_filter["intermediate_rebuilds"]),
                threshold=filter_threshold,
                enforced=False,
                unit="rebuilds",
                detail=rom_tree_detail,
                issue_ref="nulz-org/studio#95",
            ),
            perf_recorder.check(
                "channel_catalog_filter_rebuild_coalescing",
                passed=catalog_ok,
                actual=int(catalog_filter["intermediate_rebuilds"]),
                threshold=filter_threshold,
                enforced=False,
                unit="rebuilds",
                detail=catalog_detail,
                issue_ref="nulz-org/studio#95",
            ),
            perf_recorder.check(
                "rom_params_filter_rebuild_coalescing",
                passed=params_ok,
                actual=int(params_filter["intermediate_rebuilds"]),
                threshold=filter_threshold,
                enforced=False,
                unit="rebuilds",
                detail=params_detail,
                issue_ref="nulz-org/studio#91",
            ),
            perf_recorder.check(
                "rom_action_latency_freeze_ceiling",
                passed=max_action_ms < _ACTION_FREEZE_CEILING_MS,
                actual=round(max_action_ms, 2),
                threshold=f"< {_ACTION_FREEZE_CEILING_MS:.0f} ms",
                kind="guardrail",
                enforced=False,
                unit="ms",
                issue_ref="nulz-org/studio#95",
            ),
            perf_recorder.check(
                "gui_freeze_ceiling",
                passed=max_lag_ms < _LAG_FREEZE_CEILING_MS,
                actual=round(max_lag_ms, 2),
                threshold=f"< {_LAG_FREEZE_CEILING_MS:.0f} ms",
                kind="guardrail",
                enforced=False,
                unit="ms",
                issue_ref="nulz-org/studio#95",
            ),
        ]
        perf_recorder.record(
            scenario_id="core.rom_editor_1mb",
            suite="core",
            title="1 MiB ROM editor edits, Undo/Redo, table focus, and filter coalescing",
            duration_s=duration_s,
            metrics={
                "rom_size_bytes": rom_path.stat().st_size,
                "edit_latency_p50_ms": edit_lat.p50_ms,
                "edit_latency_p95_ms": edit_lat.p95_ms,
                "edit_latency_max_ms": edit_lat.max_ms,
                "undo_redo_latency_p95_ms": undo_redo_lat.p95_ms,
                "table_open_latency_p95_ms": open_lat.p95_ms,
                "edit_burst_cpu_ms": edit_probe.cpu_ms,
                "cpu_ms_per_s": edit_probe.cpu_ms_per_s,
                "rss_end_mb": edit_probe.rss_end_mb,
                "rss_peak_mb": edit_probe.rss_peak_mb,
                "edit_event_loop_lag_ms": edit_probe.lag.to_dict(),
                "event_loop_lag_ms": worst_lag,
                "filters": {
                    "rom_tree": rom_tree_filter,
                    "channel_catalog": catalog_filter,
                    "rom_params": params_filter,
                },
            },
            checks=checks,
            issues=("nulz-org/studio#95", "nulz-org/studio#91"),
        )
    finally:
        dismiss_active_modal_if_any(session)
