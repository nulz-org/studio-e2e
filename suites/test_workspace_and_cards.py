"""E2E tests for workspace tab lifecycle, widget editor modal, card hover handles, and collapse."""

from __future__ import annotations

import base64
import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.perf_client import PerfClient
from visual.comparator import analyze_render_sanity, load_rgb_image
from visual.scenes import VISUAL_SEEK_TIME_S, build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e


def _dismiss_active_modal_if_any(studio_session: StudioSession) -> None:
    state = studio_session.client.get_state()
    if state.get("active_modal") is not None:
        studio_session.client.dialog_action("reject")
        studio_session.client.wait_for_no_modal()


def test_workspace_tab_lifecycle_new_switch_and_delete(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    initial_state = client.get_state()
    initial_tabs = list(initial_state["tabs"])
    initial_count = len(initial_tabs)
    initial_tab_ids = {tab["id"] for tab in initial_tabs}
    original_active_id = initial_state["active_tab_id"]

    try:
        client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "E2E Temp Tab",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        after_create = client.wait_for_state(
            lambda s: len(s.get("tabs", ())) == initial_count + 1,
            description="new tab added to workspace",
        )
        new_tab = next(tab for tab in after_create["tabs"] if tab["id"] not in initial_tab_ids)
        assert after_create["active_tab_id"] == new_tab["id"]
        assert new_tab["name"] == "E2E Temp Tab"

        original_idx = next(
            idx for idx, tab in enumerate(after_create["tabs"]) if tab["id"] == original_active_id
        )
        new_idx = next(
            idx for idx, tab in enumerate(after_create["tabs"]) if tab["id"] == new_tab["id"]
        )

        client.click_tab({"ui_id": "tabs.qtabbar"}, index=original_idx)
        switched_back = client.wait_for_state(
            lambda s: s.get("active_tab_id") == original_active_id,
            description="switched back to original tab",
        )
        assert switched_back["active_tab_id"] == original_active_id

        client.click_tab({"ui_id": "tabs.qtabbar"}, index=new_idx)
        switched_new = client.wait_for_state(
            lambda s: s.get("active_tab_id") == new_tab["id"],
            description="switched to newly created tab",
        )
        assert switched_new["active_tab_id"] == new_tab["id"]

        client.click_tab(
            {"ui_id": "tabs.qtabbar"},
            index=new_idx,
            context_menu=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="tab context menu opened",
        )
        client.trigger_action(text="Delete Tab")
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="tab context menu closed after Delete Tab",
        )

        after_delete = client.wait_for_state(
            lambda s: len(s.get("tabs", ())) == initial_count,
            description="temporary tab deleted",
        )
        assert after_delete.get("active_popup") is None
        assert all(tab["id"] != new_tab["id"] for tab in after_delete["tabs"])
        # Deleting the last active tab activates its left neighbor (last remaining tab).
        assert after_delete["active_tab_id"] == initial_tabs[-1]["id"]
    finally:
        _dismiss_active_modal_if_any(studio_session)


def test_add_widget_modal_and_card_hover_resize_handles(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    before_ids = set(client.get_state()["widget_ids"])

    try:
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")

        client.wait_for({"ui_id": "dialog.widget_editor.type"})
        client.wait_for({"ui_id": "dialog.widget_editor.title"})
        client.wait_for({"ui_id": "dialog.widget_editor.save_btn"})

        client.select_combo({"ui_id": "dialog.widget_editor.type"}, text="Note")
        client.set_text({"ui_id": "dialog.widget_editor.title"}, "E2E Test Note")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        after_state = client.wait_for_state(
            lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
            description="new widget card added",
        )
        new_id = next(iter(set(after_state["widget_ids"]) - before_ids))

        card_loc = {"ui_id": f"card.{new_id}"}
        resize_br_loc = {"ui_id": f"card.{new_id}.resize.br"}
        collapse_loc = {"ui_id": f"card.{new_id}.collapse"}
        body_loc = {"ui_id": f"card.{new_id}.body"}

        client.wait_for(card_loc)
        title_info = client.get_widget_info({"ui_id": f"card.{new_id}.title"})
        assert title_info.get("text") == "E2E Test Note"

        client.hover(card_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info(resize_br_loc)["visible"] is True

        client.leave(card_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info({**resize_br_loc, "visible_only": False})["visible"] is False

        assert client.get_widget_info(body_loc)["visible"] is True
        client.click(collapse_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info({**body_loc, "visible_only": False})["visible"] is False

        client.click(collapse_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info(body_loc)["visible"] is True
    finally:
        _dismiss_active_modal_if_any(studio_session)


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            parsed = json.loads(item["text"])
            assert isinstance(parsed, dict)
            return parsed
    raise AssertionError(f"No JSON text content item in MCP result: {result!r}")


def _extract_mcp_image_bytes(result: dict[str, Any]) -> bytes:
    assert not result.get("isError"), f"MCP image tool returned error: {result!r}"
    for item in result.get("content", ()):
        if (
            isinstance(item, dict)
            and item.get("type") == "image"
            and isinstance(item.get("data"), str)
        ):
            return base64.b64decode(item["data"])
    raise AssertionError(f"Missing image content in capture_workbench_image result: {result!r}")


def _wait_paused_replay(mcp: Any, *, target_s: float, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        payload = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": "replay"}))
        replay = payload.get("replay")
        if isinstance(replay, dict):
            pos = replay.get("position_s")
            if (
                replay.get("active") is True
                and replay.get("phase") == "paused"
                and isinstance(pos, (int, float))
                and not isinstance(pos, bool)
                and abs(float(pos) - target_s) <= 0.2
            ):
                return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for paused replay at {target_s}s: {payload!r}")
        time.sleep(0.05)


def _build_paused_paint_workspace() -> dict[str, Any]:
    return {
        "version": 1,
        "active": "tab-overview",
        "tabs": [
            {
                "id": "tab-overview",
                "name": "Overview",
                "widgets": [
                    {
                        "id": "ov-rpm",
                        "type": "instrument",
                        "title": "OVERVIEW RPM",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 10,
                        "h": 5,
                        "options": {"face": "history"},
                    }
                ],
            },
            {
                "id": "tab-detail",
                "name": "Detail",
                "widgets": [
                    {
                        "id": "det-vss",
                        "type": "instrument",
                        "title": "SPEED",
                        "ids": ["vehicle_speed_kmh"],
                        "x": 0,
                        "y": 0,
                        "w": 8,
                        "h": 5,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "det-ect",
                        "type": "instrument",
                        "title": "COOLANT",
                        "ids": ["coolant_temp_c"],
                        "x": 8,
                        "y": 0,
                        "w": 8,
                        "h": 5,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "det-plot",
                        "type": "plot",
                        "title": "ENGINE TRACE",
                        "ids": ["engine_rpm", "afr"],
                        "x": 0,
                        "y": 5,
                        "w": 20,
                        "h": 11,
                        "options": {"panes": [["engine_rpm"], ["afr"]]},
                    },
                    {
                        "id": "det-below-fold",
                        "type": "instrument",
                        "title": "BELOW FOLD AFR",
                        "ids": ["afr"],
                        "x": 0,
                        "y": 48,
                        "w": 10,
                        "h": 5,
                        "options": {"face": "history"},
                    },
                ],
            },
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }


def test_paused_replay_immediate_paint_on_tab_switch_focus_units_theme_and_capture(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify immediate paused-replay painting across tab switch, focus, units, and theme."""
    replay_csv = tmp_path / "paused_paint_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "theme": "dark",
            "unit_system": "metric",
            "show_fps_overlay": False,
            "workspace": _build_paused_paint_workspace(),
        },
    )
    client = session.client
    perf = PerfClient(client)
    mcp = session.mcp_http()
    mcp.initialize()

    def _telemetry_maps() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        snap = perf.widget_snapshot(target="telemetry_widgets")["telemetry_widgets"]
        plots = {str(item["id"]): item for item in snap.get("time_plots", ())}
        sparks = {str(item["id"]): item for item in snap.get("sparklines", ())}
        return plots, sparks

    try:
        client.set_window_size(1280, 760)
        _parse_mcp_payload(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(replay_csv),
                    "paused": True,
                    "seek_s": VISUAL_SEEK_TIME_S,
                    "loop": False,
                },
            )
        )
        _wait_paused_replay(mcp, target_s=VISUAL_SEEK_TIME_S)

        # 1. Switch tab while replay is paused -> active cards and plot paint immediately
        # without waiting for the 250 ms idle _paint_timer; below-the-fold card stays unrendered.
        _parse_mcp_payload(
            mcp.call_tool("manage_tabs", {"action": "select", "tab_id": "tab-detail"})
        )
        plots_after_tab, sparks_after_tab = _telemetry_maps()
        det_plot = plots_after_tab["det-plot"]
        assert det_plot["visible"] is True and det_plot["in_viewport"] is True
        assert int(det_plot["pane_count"]) >= 1
        assert det_plot["traces_pixmap_ready"] is True
        assert det_plot["traces_t_end"] is not None

        det_vss = sparks_after_tab["det-vss"]
        assert det_vss["visible"] is True and det_vss["in_viewport"] is True
        assert int(det_vss["sparkline_points"]) > 0

        det_below_pre = sparks_after_tab["det-below-fold"]
        assert det_below_pre["in_viewport"] is False
        assert int(det_below_pre["sparkline_points"]) == 0

        vss_capture = mcp.call_tool(
            "capture_workbench_image",
            {"target": "widget", "widget_id": "det-vss"},
        )
        vss_metric_img = load_rgb_image(_extract_mcp_image_bytes(vss_capture))

        # 2. commit_workspace (MCP manage_widgets add) while paused paints new card immediately.
        added = _parse_mcp_payload(
            mcp.call_tool(
                "manage_widgets",
                {
                    "action": "add",
                    "tab_id": "tab-detail",
                    "type": "instrument",
                    "title": "ADDED BATTERY",
                    "ids": ["battery_v"],
                    "x": 16,
                    "y": 0,
                    "w": 8,
                    "h": 5,
                },
            )
        )
        added_id = str(added["widget_id"])
        _, sparks_after_add = _telemetry_maps()
        assert added_id in sparks_after_add
        assert sparks_after_add[added_id]["in_viewport"] is True
        assert int(sparks_after_add[added_id]["sparkline_points"]) > 0

        # 3. Unit system change while paused repaints visible speed card immediately.
        client.trigger_action(ui_id="menu.view.units.imperial")
        vss_imperial_cap = mcp.call_tool(
            "capture_workbench_image",
            {"target": "widget", "widget_id": "det-vss"},
        )
        vss_imperial_img = load_rgb_image(_extract_mcp_image_bytes(vss_imperial_cap))
        assert vss_imperial_img.tobytes() != vss_metric_img.tobytes(), (
            "Expected vehicle speed card pixels to update immediately on metric -> imperial switch"
        )

        # 4. focus_widget scrolls below-the-fold card into view and paints immediately while paused.
        _parse_mcp_payload(
            mcp.call_tool(
                "manage_widgets",
                {"action": "focus", "tab_id": "tab-detail", "widget_id": "det-below-fold"},
            )
        )
        _, sparks_after_focus = _telemetry_maps()
        det_below_post = sparks_after_focus["det-below-fold"]
        assert det_below_post["in_viewport"] is True
        assert int(det_below_post["sparkline_points"]) > 0

        # 5. Theme change while paused repaints active canvas immediately without resuming replay.
        dark_canvas_stats = analyze_render_sanity(
            load_rgb_image(
                _extract_mcp_image_bytes(
                    mcp.call_tool("capture_workbench_image", {"target": "canvas"})
                )
            )
        )
        _parse_mcp_payload(mcp.call_tool("update_ui_settings", {"theme": "day"}))
        day_canvas_stats = analyze_render_sanity(
            load_rgb_image(
                _extract_mcp_image_bytes(
                    mcp.call_tool("capture_workbench_image", {"target": "canvas"})
                )
            )
        )
        assert (day_canvas_stats.mean_luma - dark_canvas_stats.mean_luma) > 35.0, (
            f"Expected immediate day theme repaint on paused replay: "
            f"dark={dark_canvas_stats.mean_luma:.2f}, day={day_canvas_stats.mean_luma:.2f}"
        )

        # 6. Idle paint gating (_last_widget_paint_sig) prevents redundant repaints while paused.
        plots_idle_0, sparks_idle_0 = _telemetry_maps()
        time.sleep(0.6)
        plots_idle_1, sparks_idle_1 = _telemetry_maps()
        assert {
            wid: (p["canvas_now_mono"], p["traces_t_end"]) for wid, p in plots_idle_1.items()
        } == {wid: (p["canvas_now_mono"], p["traces_t_end"]) for wid, p in plots_idle_0.items()}
        assert {
            wid: (s["last_spark_at"], s["last_refresh_bucket"]) for wid, s in sparks_idle_1.items()
        } == {
            wid: (s["last_spark_at"], s["last_refresh_bucket"]) for wid, s in sparks_idle_0.items()
        }

        # Replay remains paused at the exact seek timestamp throughout.
        _wait_paused_replay(mcp, target_s=VISUAL_SEEK_TIME_S)
    finally:
        _dismiss_active_modal_if_any(session)
