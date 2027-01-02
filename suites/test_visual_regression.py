"""Live E2E visual regression and render sanity suite for nulz studio."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from PIL import Image

from harness.bridge_client import BridgeError
from suites._visual_helpers import (
    STRICT_WINDOW_SIZE_TOLERANCE_PX as _STRICT_WINDOW_SIZE_TOLERANCE_PX,
)
from suites._visual_helpers import (
    capture_png as _capture_png,
)
from suites._visual_helpers import (
    collect_dynamic_masks as _collect_dynamic_masks,
)
from suites._visual_helpers import (
    evaluate_visual_scene,
)
from suites._visual_helpers import (
    flush_index_report as _flush_index_report,
)
from visual.comparator import (
    CompareThresholds,
    MaskRect,
    analyze_render_sanity,
    compare_images,
    load_rgb_image,
)
from visual.report import VisualReportEntry, write_index_report, write_scene_report
from visual.scenes import (
    VISUAL_PROFILES,
    VISUAL_SEEK_TIME_S,
    VISUAL_STUDIO_VERSION,
    VisualProfile,
    build_deterministic_replay_csv,
    build_visual_settings_overrides,
    golden_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e, pytest.mark.visual]

_CANVAS_LOCATOR: dict[str, str] = {"ui_id": "workspace.canvas"}
_SETTINGS_DIALOG_LOCATOR: dict[str, str] = {"ui_id": "dialog.settings"}
_CHROME_BAR_UI_IDS: tuple[str, ...] = ("tabs.bar", "status.bar", "shell.toolbar.main")
_REPLAY_SEEK_TOLERANCE_S = 0.15
_NARROW_VIEWPORT_SIZE: tuple[int, int] = (1024, 720)
_LOOP_IN_S = 4.0
_LOOP_OUT_S = 11.0
_SHOWCASE_NOTE_MARKDOWN = (
    "### WOT Pull Notes\n"
    "- Steady idle before 3.0 s\n"
    "- Clean pull from 4.0 s to 11.0 s\n"
    "- [x] Verify AFR target\n"
    "- [ ] Compare spark curve"
)
_XDPYINFO_DIMENSIONS_RE = re.compile(r"dimensions:\s+(\d+)x(\d+)\s+pixels")


def _query_x11_screen_size() -> tuple[int, int] | None:
    try:
        proc = subprocess.run(
            ["xdpyinfo"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = _XDPYINFO_DIMENSIONS_RE.search(proc.stdout)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_for_paused_replay(
    mcp: Any,
    *,
    target_s: float,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_replay: dict[str, Any] = {}
    while True:
        payload = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "replay"}))
        replay = payload.get("replay")
        if isinstance(replay, dict):
            last_replay = replay
            pos = replay.get("position_s")
            if (
                replay.get("active") is True
                and replay.get("phase") == "paused"
                and isinstance(pos, (int, float))
                and not isinstance(pos, bool)
                and abs(float(pos) - target_s) <= _REPLAY_SEEK_TOLERANCE_S
            ):
                return replay
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_s:.1f}s waiting for paused replay at "
                f"{target_s:.2f}s; last_replay={last_replay!r}"
            )
        time.sleep(0.05)


def _launch_visual_profile(
    studio_launcher: Callable[..., StudioSession],
    profile: VisualProfile,
    replay_csv: Path,
) -> StudioSession:
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides=build_visual_settings_overrides(profile),
        extra_env={
            "NULZ_VERSION": VISUAL_STUDIO_VERSION,
            "QT_SCALE_FACTOR": str(profile.qt_scale_factor),
        },
    )
    session.client.set_window_size(profile.window_width, profile.window_height, x=0, y=0)

    mcp = session.mcp_http()
    mcp.initialize()
    _parse_mcp_json(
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
    _wait_for_paused_replay(mcp, target_s=VISUAL_SEEK_TIME_S)

    session.client.clear_focus()
    session.client.process_events(rounds=4, delay_ms=350)
    return session


def _ensure_channels_dock_open(client: BridgeClient) -> None:
    state = client.get_state()
    channels_state = state.get("dock_states", {}).get("channels")
    assert isinstance(channels_state, dict), f"Missing channels dock in dock_states: {state!r}"
    if not bool(channels_state.get("visible")):
        client.click({"ui_id": "dock.rail_tab.channels"})
        client.wait_for_state(
            lambda s: bool(s.get("dock_states", {}).get("channels", {}).get("visible")),
            description="channels dock opened",
        )
    client.clear_focus()
    client.process_events(rounds=4, delay_ms=600)


def _ensure_channels_dock_closed(client: BridgeClient) -> None:
    state = client.get_state()
    channels_state = state.get("dock_states", {}).get("channels")
    if isinstance(channels_state, dict) and bool(channels_state.get("visible")):
        client.click({"ui_id": "dock.rail_tab.channels"})
        client.wait_for_state(
            lambda s: not bool(s.get("dock_states", {}).get("channels", {}).get("visible")),
            description="channels dock closed",
        )
    client.clear_focus()
    client.process_events(rounds=3, delay_ms=200)


def _find_action_in_tree(node: Any, ui_id: str) -> dict[str, Any] | None:
    if isinstance(node, dict):
        actions = node.get("actions")
        if isinstance(actions, list):
            for action in actions:
                if isinstance(action, dict) and action.get("ui_id") == ui_id:
                    return action
        for value in node.values():
            found = _find_action_in_tree(value, ui_id)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_action_in_tree(item, ui_id)
            if found is not None:
                return found
    return None


def _wait_for_action_checked(
    client: BridgeClient,
    ui_id: str,
    *,
    checked: bool = True,
    timeout_s: float = 5.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        action = _find_action_in_tree(client.dump_tree(include_actions=True), ui_id)
        if action is not None and bool(action.get("checked")) is checked:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_s:.1f}s waiting for action {ui_id!r} "
                f"checked={checked!r}; last_action={action!r}"
            )
        time.sleep(0.05)


def _select_tab_if_present(mcp: Any, tab_id: str) -> None:
    state = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "workspace"}))
    workspace = state.get("workspace")
    tabs = workspace.get("tabs") if isinstance(workspace, dict) else None
    if isinstance(tabs, list) and any(isinstance(t, dict) and t.get("id") == tab_id for t in tabs):
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": tab_id}))


def _reset_docks_cleanly(client: BridgeClient) -> None:
    client.trigger_action(ui_id="menu.view.reset_docks")
    client.wait_for_state(
        lambda s: (
            s.get("dock_states", {}).get("channels", {}).get("side") == "left"
            and not bool(s.get("dock_states", {}).get("channels", {}).get("pinned"))
            and not bool(s.get("dock_states", {}).get("channels", {}).get("visible"))
            and (
                "agent_chat" not in s.get("dock_states", {})
                or (
                    s.get("dock_states", {}).get("agent_chat", {}).get("side") == "left"
                    and not bool(s.get("dock_states", {}).get("agent_chat", {}).get("pinned"))
                    and not bool(s.get("dock_states", {}).get("agent_chat", {}).get("visible"))
                )
            )
        ),
        description="docks reset to defaults",
    )
    client.clear_focus()
    client.process_events(rounds=3, delay_ms=200)


def _dismiss_all_toasts(client: BridgeClient, *, max_clicks: int = 12) -> None:
    for _ in range(max_clicks):
        res = client.query({"ui_id": "toast.close", "visible_only": True}, limit=1)
        matches = res.get("matches")
        if not isinstance(matches, list) or not matches:
            break
        try:
            client.click({"ui_id": "toast.close", "visible_only": True, "index": 0})
        except BridgeError:
            # Toast auto-expired between query() and click().
            continue
        client.process_events(rounds=1, delay_ms=20)
    client.clear_focus()
    client.process_events(rounds=2, delay_ms=50)


def _set_health_row_expanded(client: BridgeClient, *, expanded: bool) -> None:
    info = client.get_widget_info({"ui_id": "status.health_row", "visible_only": False})
    if bool(info.get("visible")) is not expanded:
        client.click({"ui_id": "status.health_toggle"})
    deadline = time.monotonic() + 5.0
    while True:
        cur = client.get_widget_info({"ui_id": "status.health_row", "visible_only": False})
        if expanded:
            geom_h = int(cur.get("geometry", {}).get("h", 0))
            if bool(cur.get("visible")) and bool(str(cur.get("text", "")).strip()) and geom_h > 0:
                break
        elif not bool(cur.get("visible")):
            break
        if time.monotonic() >= deadline:
            state_label = "expand with populated text" if expanded else "collapse"
            raise TimeoutError(
                f"Timed out waiting for status.health_row to {state_label}; last={cur!r}"
            )
        time.sleep(0.05)
    client.clear_focus()
    client.process_events(rounds=4, delay_ms=250)


def _build_showcase_widget_ops() -> list[dict[str, Any]]:
    return [
        {
            "action": "add",
            "type": "plot",
            "title": "Telemetry & Loop",
            "ids": ["engine_rpm", "throttle_pct", "afr"],
            "x": 0,
            "y": 0,
            "w": 16,
            "h": 11,
            "options": {
                "yMode": "dual",
                "windowSeconds": 15.0,
                "panes": [["engine_rpm", "throttle_pct"], ["afr"]],
            },
        },
        {
            "action": "add",
            "type": "note",
            "title": "Session Notes",
            "ids": [],
            "x": 16,
            "y": 0,
            "w": 12,
            "h": 11,
            "options": {"markdown": _SHOWCASE_NOTE_MARKDOWN},
        },
        {
            "action": "add",
            "type": "bars",
            "title": "Trim & Supply Bars",
            "ids": ["stft_pct", "ltft_pct", "throttle_pct", "engine_load_pct"],
            "x": 0,
            "y": 11,
            "w": 9,
            "h": 10,
            "options": {"orientation": "vertical", "scaleMode": "per-channel"},
        },
        {
            "action": "add",
            "type": "table",
            "title": "Channel Stats",
            "ids": [
                "engine_rpm",
                "vehicle_speed_kmh",
                "afr",
                "coolant_temp_c",
                "battery_v",
            ],
            "x": 9,
            "y": 11,
            "w": 12,
            "h": 10,
            "options": {"extrema": True, "mean": True, "history": True},
        },
        {
            "action": "add",
            "type": "timers",
            "title": "Accel Timers",
            "ids": ["vehicle_speed_kmh"],
            "x": 21,
            "y": 11,
            "w": 7,
            "h": 10,
            "options": {
                "ranges": [
                    {"from": 0, "to": 100},
                    {"from": 60, "to": 120},
                    {"from": 100, "to": 150},
                ]
            },
        },
    ]


def _capture_extended_1x_scenes(
    *,
    session: StudioSession,
    profile: VisualProfile,
    visual_mode: str,
    goldens_dir: Path,
    report_dir: Path,
    visual_always_report: bool,
    recorded_entries: list[VisualReportEntry],
    failures: list[str],
) -> None:
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    def _eval(
        scene: str,
        locator: dict[str, Any] | None = None,
        *,
        expected_size: tuple[int, int] | None = None,
        collect_masks: bool = True,
    ) -> None:
        if locator is None:
            _dismiss_all_toasts(client)
        _evaluate_scene(
            client=client,
            profile=profile,
            scene=scene,
            locator=locator,
            visual_mode=visual_mode,
            goldens_dir=goldens_dir,
            report_dir=report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
            expected_size=expected_size,
            collect_masks=collect_masks,
        )

    _ensure_channels_dock_closed(client)

    # 1. SettingsDialog (Appearance and Telemetry pages; minHeight >= 560 with Logger Definitions).
    client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
    try:
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.wait_for({"ui_id": "dialog.settings.dark_radio", "visible_only": True})
        client.clear_focus()
        client.process_events(rounds=4, delay_ms=300)
        _eval("settings_dialog_appearance", _SETTINGS_DIALOG_LOCATOR, collect_masks=False)

        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        client.wait_for({"ui_id": "dialog.settings.logger_xml_path", "visible_only": True})
        client.wait_for({"ui_id": "dialog.settings.logger_xml_status", "visible_only": True})
        client.clear_focus()
        client.process_events(rounds=4, delay_ms=300)
        _eval("settings_dialog_telemetry", _SETTINGS_DIALOG_LOCATOR, collect_masks=False)
    finally:
        open_dlgs = client.get_state().get("open_dialogs", [])
        if any(isinstance(d, dict) and d.get("ui_id") == "dialog.settings" for d in open_dlgs):
            client.click({"ui_id": "dialog.settings.cancel_btn"})
            client.wait_for_dialog_closed(ui_id="dialog.settings")
        client.clear_focus()
        client.process_events(rounds=3, delay_ms=200)

    # 2. Empty tab state ("Add Widget..." banner).
    empty_tab_id = str(
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "create", "name": "Empty Tab"}))[
            "tab_id"
        ]
    )
    try:
        client.wait_for({"ui_id": "workspace.empty_tab.banner", "visible_only": True})
        client.wait_for({"ui_id": "workspace.empty_tab.add_btn", "visible_only": True})
        client.clear_focus()
        client.process_events(rounds=4, delay_ms=250)
        _eval("empty_tab_state", None)
    finally:
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "delete", "tab_id": empty_tab_id}))
        _select_tab_if_present(mcp, "tab-visual")
        client.clear_focus()
        client.process_events(rounds=3, delay_ms=200)

    # 3. Footer health row expanded.
    try:
        _set_health_row_expanded(client, expanded=True)
        _eval("footer_health_expanded", None)
    finally:
        _set_health_row_expanded(client, expanded=False)

    # 4. Left channels dock + right agent_chat dock pinned simultaneously.
    try:
        client.wait_for_state(
            lambda s: bool(s.get("agent_plugin_ready")),
            timeout=15.0,
            description="agent plugin ready",
        )
        _ensure_channels_dock_open(client)
        if not bool(client.get_state().get("dock_states", {}).get("channels", {}).get("pinned")):
            client.click({"ui_id": "dock.panel.left.pin"})
            client.wait_for_state(
                lambda s: bool(s.get("dock_states", {}).get("channels", {}).get("pinned")),
                description="channels dock pinned left",
            )

        agent_state = client.get_state().get("dock_states", {}).get("agent_chat", {})
        if agent_state.get("side") != "right":
            client.right_click({"ui_id": "dock.rail_tab.agent_chat"}, async_dispatch=True)
            client.wait_for_state(
                lambda s: s.get("active_popup") is not None,
                description="agent_chat rail tab context menu",
            )
            client.trigger_action(text="Move to Right Sidebar")
            client.wait_for_state(
                lambda s: s.get("dock_states", {}).get("agent_chat", {}).get("side") == "right",
                description="agent_chat moved to right sidebar",
            )
        if not bool(client.get_state().get("dock_states", {}).get("agent_chat", {}).get("visible")):
            client.click({"ui_id": "dock.rail_tab.agent_chat"})
            client.wait_for_state(
                lambda s: bool(s.get("dock_states", {}).get("agent_chat", {}).get("visible")),
                description="agent_chat dock visible on right",
            )
        if not bool(client.get_state().get("dock_states", {}).get("agent_chat", {}).get("pinned")):
            client.click({"ui_id": "dock.panel.right.pin"})
            client.wait_for_state(
                lambda s: bool(s.get("dock_states", {}).get("agent_chat", {}).get("pinned")),
                description="agent_chat dock pinned right",
            )
        client.wait_for({"ui_id": "dock.agent_chat.prompt_edit", "visible_only": True})
        client.clear_focus()
        client.process_events(rounds=5, delay_ms=450)
        _eval("docks_pinned_both", None)
    finally:
        _reset_docks_cleanly(client)

    # 5. Rich widget showcase tab (plot+loop, note, bars, table, timers).
    rich_tab_id = str(
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "create", "name": "Rich Widgets"}))[
            "tab_id"
        ]
    )
    try:
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "set_loop",
                    "enabled": True,
                    "loop_in": _LOOP_IN_S,
                    "loop_out": _LOOP_OUT_S,
                    "seek_to_start": False,
                },
            )
        )
        _parse_mcp_json(mcp.call_tool("control_replay", {"action": "reset_accel"}))
        _wait_for_paused_replay(mcp, target_s=VISUAL_SEEK_TIME_S)
        batch_res = _parse_mcp_json(
            mcp.call_tool(
                "manage_widgets",
                {
                    "action": "batch",
                    "tab_id": rich_tab_id,
                    "operations": _build_showcase_widget_ops(),
                },
            )
        )
        results = batch_res.get("results")
        assert isinstance(results, list) and len(results) == 5, f"Unexpected batch: {batch_res!r}"
        for item in results:
            client.wait_for({"ui_id": f"card.{item['widget_id']}", "visible_only": True})
        client.clear_focus()
        client.process_events(rounds=6, delay_ms=450)
        _eval("widgets_rich_showcase", _CANVAS_LOCATOR)
    finally:
        _parse_mcp_json(mcp.call_tool("control_replay", {"action": "clear_loop"}))
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "delete", "tab_id": rich_tab_id}))
        _select_tab_if_present(mcp, "tab-visual")
        client.clear_focus()
        client.process_events(rounds=3, delay_ms=200)

    # 6. Narrow viewport (1024x720) with icon-only toolbar.
    try:
        client.trigger_action(ui_id="menu.view.toolbar.icon_only")
        _wait_for_action_checked(client, "menu.view.toolbar.icon_only", checked=True)
        client.set_window_size(_NARROW_VIEWPORT_SIZE[0], _NARROW_VIEWPORT_SIZE[1], x=0, y=0)
        client.clear_focus()
        client.process_events(rounds=5, delay_ms=350)
        _eval("narrow_viewport_icon_only", None, expected_size=_NARROW_VIEWPORT_SIZE)
    finally:
        client.trigger_action(ui_id="menu.view.toolbar.icon_text")
        _wait_for_action_checked(client, "menu.view.toolbar.icon_text", checked=True)
        client.set_window_size(profile.window_width, profile.window_height, x=0, y=0)
        client.clear_focus()
        client.process_events(rounds=3, delay_ms=200)


def _evaluate_scene(
    *,
    client: BridgeClient,
    profile: VisualProfile,
    scene: str,
    locator: dict[str, Any] | None,
    visual_mode: str,
    goldens_dir: Path,
    report_dir: Path,
    visual_always_report: bool,
    recorded_entries: list[VisualReportEntry],
    failures: list[str] | None = None,
    expected_size: tuple[int, int] | None = None,
    collect_masks: bool = True,
) -> tuple[Any, Image.Image, list[MaskRect], float]:
    stats, actual_img, masks, dpr, _logical_size = evaluate_visual_scene(
        client=client,
        profile=profile,
        scene=scene,
        locator=locator,
        visual_mode=visual_mode,
        goldens_dir=goldens_dir,
        report_dir=report_dir,
        visual_always_report=visual_always_report,
        recorded_entries=recorded_entries,
        failures=failures,
        expected_size=expected_size,
        collect_masks=collect_masks,
    )
    return stats, actual_img, masks, dpr


def _pick_unmasked_block(
    width: int,
    height: int,
    masks: list[MaskRect],
    *,
    block_size: int = 60,
) -> tuple[int, int]:
    def _overlaps(x0: int, y0: int) -> bool:
        x1 = x0 + block_size
        y1 = y0 + block_size
        for mask in masks:
            mx0 = int(mask.x)
            my0 = int(mask.y)
            mx1 = mx0 + int(mask.w)
            my1 = my0 + int(mask.h)
            if x0 < mx1 and x1 > mx0 and y0 < my1 and y1 > my0:
                return True
        return False

    center_x = max(0, (width - block_size) // 2)
    center_y = max(0, (height - block_size) // 2)
    if not _overlaps(center_x, center_y):
        return center_x, center_y

    for y0 in range(0, max(1, height - block_size + 1), 20):
        for x0 in range(0, max(1, width - block_size + 1), 20):
            if not _overlaps(x0, y0):
                return x0, y0
    raise AssertionError(
        f"Could not locate an unmasked {block_size}x{block_size} region in {width}x{height}"
    )


def test_visual_dark_1x_and_day_1x_baselines(
    studio_launcher: Callable[..., StudioSession],
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []
    main_stats: dict[str, Any] = {}
    canvas_stats: dict[str, Any] = {}

    try:
        for profile_name in ("dark_1x", "day_1x"):
            profile = VISUAL_PROFILES[profile_name]
            session = _launch_visual_profile(studio_launcher, profile, replay_csv)
            stats_main, img_main, masks_main, _ = _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="main_replay_stopped",
                locator=None,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            main_stats[profile_name] = stats_main

            if profile_name == "dark_1x":
                cap2_bytes, _ = _capture_png(session.client, locator=None)
                cap2_img = load_rgb_image(cap2_bytes)
                det_result, _, _ = compare_images(
                    img_main,
                    cap2_img,
                    masks=masks_main,
                    thresholds=CompareThresholds(),
                )
                assert det_result.passed is True, f"Determinism check failed: {det_result!r}"
                assert det_result.ssim >= 0.999, (
                    f"Expected ssim >= 0.999, got {det_result.ssim:.6f}"
                )
                assert det_result.changed_pixel_ratio <= 0.001, (
                    "Expected changed_pixel_ratio <= 0.001, "
                    f"got {det_result.changed_pixel_ratio:.6f}"
                )

            stats_canvas, _, _, _ = _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="workspace_canvas",
                locator=_CANVAS_LOCATOR,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            canvas_stats[profile_name] = stats_canvas

            _ensure_channels_dock_open(session.client)
            _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="channels_dock_open",
                locator=None,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            _capture_extended_1x_scenes(
                session=session,
                profile=profile,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            if profile_name == "dark_1x":
                session.stop(force=True)

        assert (main_stats["day_1x"].mean_luma - main_stats["dark_1x"].mean_luma) > 35.0, (
            f"day_1x main_replay_stopped mean_luma ({main_stats['day_1x'].mean_luma:.2f}) "
            f"not substantially brighter than dark_1x ({main_stats['dark_1x'].mean_luma:.2f})"
        )
        assert (canvas_stats["day_1x"].mean_luma - canvas_stats["dark_1x"].mean_luma) > 35.0, (
            f"day_1x workspace_canvas mean_luma ({canvas_stats['day_1x'].mean_luma:.2f}) "
            f"not substantially brighter than dark_1x ({canvas_stats['dark_1x'].mean_luma:.2f})"
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


@pytest.mark.visual_hidpi
def test_visual_dark_2x_hidpi(
    studio_launcher: Callable[..., StudioSession],
    qpa_platform: str | None,
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    profile = VISUAL_PROFILES["dark_2x"]
    is_x11_backend = qpa_platform == "xcb" or (
        qpa_platform is None and bool(os.environ.get("DISPLAY"))
    )
    if visual_mode == "sanity" and is_x11_backend:
        screen_size = _query_x11_screen_size()
        required_w = profile.window_width * profile.qt_scale_factor
        required_h = profile.window_height * profile.qt_scale_factor
        if screen_size is not None and (screen_size[0] < required_w or screen_size[1] < required_h):
            skip_reason = (
                f"X11 screen {screen_size[0]}x{screen_size[1]} is smaller than required HiDPI "
                f"window {required_w}x{required_h}; run with 3200x2000x24 Xvfb geometry or "
                '-m "not visual_hidpi".'
            )
            pytest.skip(skip_reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    session = _launch_visual_profile(studio_launcher, profile, replay_csv)
    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []

    try:
        state = session.client.get_state()
        state_dpr = float(state.get("dpr") or 1.0)
        assert state_dpr >= 2.0, f"Expected HiDPI state dpr >= 2.0, got {state_dpr!r}"

        _, img_main, _, shot_dpr = _evaluate_scene(
            client=session.client,
            profile=profile,
            scene="main_replay_stopped",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert shot_dpr >= 2.0, f"Expected HiDPI screenshot dpr >= 2.0, got {shot_dpr!r}"
        if visual_mode in ("compare", "update"):
            expected_w = round(profile.window_width * shot_dpr)
            expected_h = round(profile.window_height * shot_dpr)
            strict_px_tol = max(
                _STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(_STRICT_WINDOW_SIZE_TOLERANCE_PX * shot_dpr),
            )
            assert abs(img_main.width - expected_w) <= strict_px_tol, (
                f"Expected HiDPI width {expected_w} +/- {strict_px_tol}, "
                f"got {img_main.width} (dpr={shot_dpr})"
            )
            assert abs(img_main.height - expected_h) <= strict_px_tol, (
                f"Expected HiDPI height {expected_h} +/- {strict_px_tol}, "
                f"got {img_main.height} (dpr={shot_dpr})"
            )
        else:
            assert img_main.width >= round(profile.window_width * shot_dpr * 0.95)
            assert img_main.height >= round(profile.window_height * shot_dpr * 0.95)

        _evaluate_scene(
            client=session.client,
            profile=profile,
            scene="workspace_canvas",
            locator=_CANVAS_LOCATOR,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        _ensure_channels_dock_open(session.client)
        _evaluate_scene(
            client=session.client,
            profile=profile,
            scene="channels_dock_open",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


def test_visual_ui_scale_125(
    studio_launcher: Callable[..., StudioSession],
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    base_profile = VISUAL_PROFILES["dark_1x"]
    scaled_profile = VISUAL_PROFILES["dark_ui_scale_125"]

    base_session = _launch_visual_profile(studio_launcher, base_profile, replay_csv)
    base_heights = {
        uid: int(base_session.client.get_widget_info({"ui_id": uid})["geometry"]["h"])
        for uid in _CHROME_BAR_UI_IDS
    }
    base_session.stop(force=True)

    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []
    scaled_session = _launch_visual_profile(studio_launcher, scaled_profile, replay_csv)

    try:
        scaled_state = scaled_session.client.get_state()
        assert scaled_state.get("ui_scale") == pytest.approx(1.25, abs=0.01)

        scaled_heights = {
            uid: int(scaled_session.client.get_widget_info({"ui_id": uid})["geometry"]["h"])
            for uid in _CHROME_BAR_UI_IDS
        }
        grown_bars = [uid for uid in _CHROME_BAR_UI_IDS if scaled_heights[uid] > base_heights[uid]]
        assert len(grown_bars) >= 2, (
            f"Expected at least two chrome bars to grow at ui_scale=1.25; "
            f"base={base_heights!r}, scaled={scaled_heights!r}"
        )
        sum_100 = sum(base_heights.values())
        sum_125 = sum(scaled_heights.values())
        assert sum_125 > sum_100 * 1.12, (
            f"Expected total chrome height at 1.25 ({sum_125}) > 1.12 * baseline ({sum_100})"
        )

        _evaluate_scene(
            client=scaled_session.client,
            profile=scaled_profile,
            scene="main_replay_stopped",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        _evaluate_scene(
            client=scaled_session.client,
            profile=scaled_profile,
            scene="workspace_canvas",
            locator=_CANVAS_LOCATOR,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        _ensure_channels_dock_open(scaled_session.client)
        _evaluate_scene(
            client=scaled_session.client,
            profile=scaled_profile,
            scene="channels_dock_open",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


def test_visual_compare_and_html_diff_report_end_to_end(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    profile = VISUAL_PROFILES["dark_1x"]
    session = _launch_visual_profile(studio_launcher, profile, replay_csv)

    goldens_dir = tmp_path / "goldens"
    report_dir = tmp_path / "report"
    scene = "workspace_canvas"
    golden_file = golden_path(goldens_dir, profile.name, scene)
    golden_file.parent.mkdir(parents=True, exist_ok=True)

    cap1_bytes, shot1 = _capture_png(session.client, locator=_CANVAS_LOCATOR)
    golden_file.write_bytes(cap1_bytes)
    golden_img = load_rgb_image(golden_file)
    dpr = float(shot1.get("dpr") or 1.0)
    canvas_geom = session.client.get_widget_info(_CANVAS_LOCATOR)["geometry"]
    logical_size = (int(canvas_geom["w"]), int(canvas_geom["h"]))
    masks = _collect_dynamic_masks(session.client, _CANVAS_LOCATOR, dpr)

    cap2_bytes, _ = _capture_png(session.client, locator=_CANVAS_LOCATOR)
    cap2_img = load_rgb_image(cap2_bytes)

    pass_result, _, _ = compare_images(
        golden_img,
        cap2_img,
        masks=masks,
        thresholds=CompareThresholds(),
    )
    assert pass_result.passed is True, f"Live canvas re-capture failed: {pass_result!r}"
    assert pass_result.ssim >= 0.999

    block_size = 60
    x0, y0 = _pick_unmasked_block(golden_img.width, golden_img.height, masks, block_size=block_size)
    arr = np.asarray(golden_img, dtype=np.uint8).copy()
    patch = arr[y0 : y0 + block_size, x0 : x0 + block_size]
    arr[y0 : y0 + block_size, x0 : x0 + block_size] = np.where(patch < 128, 255, 0).astype(np.uint8)
    Image.fromarray(arr, mode="RGB").save(golden_file, format="PNG")
    mutated_img = load_rgb_image(golden_file)

    fail_result, diff_img, masked_img = compare_images(
        mutated_img,
        cap2_img,
        masks=masks,
        thresholds=CompareThresholds(),
    )
    assert fail_result.passed is False
    assert fail_result.changed_pixels >= block_size * block_size

    entry = VisualReportEntry(
        profile=profile.name,
        scene=scene,
        status="failed",
        dpr=dpr,
        logical_size=logical_size,
        comparison=fail_result,
        render_stats=analyze_render_sanity(cap2_img),
        expected_image=mutated_img,
        actual_image=cap2_img,
        diff_image=diff_img,
        masked_image=masked_img,
    )
    scene_report_path = write_scene_report(report_dir, entry)
    index_path = write_index_report(report_dir, [entry])

    scene_dir = scene_report_path.parent
    for expected_file in (
        scene_dir / "report.html",
        index_path,
        scene_dir / "diff.png",
        scene_dir / "expected.png",
        scene_dir / "actual.png",
        scene_dir / "masked.png",
    ):
        assert expected_file.is_file(), f"Missing report artifact: {expected_file}"

    report_html = (scene_dir / "report.html").read_text(encoding="utf-8")
    index_html = index_path.read_text(encoding="utf-8")
    assert f"{fail_result.ssim:.6f}" in report_html
    assert str(fail_result.changed_pixels) in report_html
    assert profile.name in index_html and scene in index_html
