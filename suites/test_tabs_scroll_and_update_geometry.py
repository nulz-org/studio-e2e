"""E2E coverage for nested card wheel scroll handoff, WorkspaceTabBar, and UpdateDialog."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from lab.mock_catalog_updater import (
    build_multi_release_updater_scenario,
    write_mock_services_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = Path(__file__).resolve().parents[1] / "lab" / "plugins"
_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_MOCK_SERVICES_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"Unexpected MCP error: {result!r}"
    text = str((result.get("content") or [{}])[0].get("text") or "{}")
    data = json.loads(text)
    assert isinstance(data, dict), data
    return data


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    poll_interval: float = 0.05,
    description: str,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_all_dialogs(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _build_scroll_workspace() -> dict[str, Any]:
    long_md = "\n\n".join(
        f"Section {idx}: diagnostic scroll line with steady telemetry notes."
        for idx in range(1, 36)
    )
    return {
        "version": 1,
        "active": "tab-scroll",
        "tabs": [
            {
                "id": "tab-scroll",
                "name": "Scroll Handoff",
                "widgets": [
                    {
                        "id": "note-scroll",
                        "type": "note",
                        "title": "Scrollable Notes",
                        "ids": [],
                        "x": 0,
                        "y": 0,
                        "w": 12,
                        "h": 8,
                        "options": {"markdown": long_md},
                    },
                    {
                        "id": "bottom-anchor",
                        "type": "note",
                        "title": "Lower Anchor",
                        "ids": [],
                        "x": 0,
                        "y": 36,
                        "w": 12,
                        "h": 6,
                        "options": {"markdown": "Lower canvas anchor card."},
                    },
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }


def _build_five_tab_workspace() -> dict[str, Any]:
    tabs = [
        {
            "id": f"tab-{idx}",
            "name": f"Tab {label}",
            "widgets": [],
        }
        for idx, label in enumerate(("Alpha", "Beta", "Gamma", "Delta", "Epsilon"))
    ]
    return {
        "version": 1,
        "active": "tab-0",
        "tabs": tabs,
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }


def test_nested_card_wheel_scroll_boundary_handoff_and_overshoot_guard(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify nested NoteMarkdownView isolates wheel inside bounds and hands off cleanly."""
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": _build_scroll_workspace()},
    )
    client = session.client
    try:
        client.set_window_size(1200, 720)
        ws_scroll_loc = {"ui_id": "workspace.scroll"}
        note_loc = {
            "object_name": "NoteMarkdownView",
            "within": {"ui_id": "card.note-scroll"},
        }
        client.wait_for(ws_scroll_loc)
        client.wait_for(note_loc)
        client.scroll_widget(ws_scroll_loc, to_top=True)
        client.scroll_widget(note_loc, to_top=True)

        ws_info0 = client.get_widget_info(ws_scroll_loc)
        note_info0 = client.get_widget_info(note_loc)
        assert int(ws_info0["vertical_scroll_max"]) > 50, ws_info0
        assert int(note_info0["vertical_scroll_max"]) > 50, note_info0
        assert int(ws_info0["vertical_scroll"]) == 0
        assert int(note_info0["vertical_scroll"]) == 0

        # 1. Trackpad gesture starting inside card scrolls note only; workspace stays at top.
        client.wheel(note_loc, angle_delta_y=-120, pixel_delta_y=-40, phase="begin")
        after_begin_note = client.get_widget_info(note_loc)
        after_begin_ws = client.get_widget_info(ws_scroll_loc)
        assert int(after_begin_note["vertical_scroll"]) > 0
        assert int(after_begin_ws["vertical_scroll"]) == 0

        # 2. Continue same gesture to bottom boundary and keep sending update + momentum:
        #    inner gesture must absorb overshoot without scrolling WorkspaceScroll.
        for _ in range(30):
            info = client.get_widget_info(note_loc)
            if int(info["vertical_scroll"]) >= int(info["vertical_scroll_max"]):
                break
            client.wheel(note_loc, angle_delta_y=-240, pixel_delta_y=-90, phase="update")

        at_bottom = client.get_widget_info(note_loc)
        assert int(at_bottom["vertical_scroll"]) == int(at_bottom["vertical_scroll_max"])
        client.wheel(note_loc, angle_delta_y=-240, pixel_delta_y=-80, phase="update")
        client.wheel(note_loc, angle_delta_y=-240, pixel_delta_y=-80, phase="momentum")
        assert int(client.get_widget_info(ws_scroll_loc)["vertical_scroll"]) == 0

        # 3. End gesture, then start a fresh wheel gesture at the bottom boundary -> hands off
        #    to WorkspaceScroll cleanly.
        client.wheel(note_loc, angle_delta_y=0, pixel_delta_y=0, phase="end")
        client.wheel(note_loc, angle_delta_y=-240, phase="no_scroll")
        ws_after_handoff = client.get_widget_info(ws_scroll_loc)
        assert int(ws_after_handoff["vertical_scroll"]) > 0, (
            f"Expected WorkspaceScroll handoff at bottom boundary, got {ws_after_handoff!r}"
        )
    finally:
        _dismiss_all_dialogs(session)


def test_workspace_tab_bar_incremental_sync_drag_reorder_neighbor_and_mcp(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify WorkspaceTabBar scroll preservation, 3+ drag reorder, neighbor delete, MCP."""
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": _build_five_tab_workspace()},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    tabbar_loc = {"ui_id": "tabs.qtabbar"}

    try:
        client.set_window_size(1100, 760)
        client.wait_for(tabbar_loc)

        # 1. Single-gesture drag-reorder across 3+ positions (index 0 -> index 3+).
        tb0 = client.get_widget_info(tabbar_loc)
        assert tb0["tab_texts"] == [
            "Tab Alpha",
            "Tab Beta",
            "Tab Gamma",
            "Tab Delta",
            "Tab Epsilon",
        ]
        r0 = tb0["tab_rects"][0]
        r3 = tb0["tab_rects"][3]
        src_pos = (r0["x"] + r0["w"] // 2, r0["y"] + r0["h"] // 2)
        dst_pos = (r3["x"] + r3["w"] - 4, r3["y"] + r3["h"] // 2)
        client.mouse_drag(
            tabbar_loc,
            source_pos=src_pos,
            target_locator=tabbar_loc,
            target_pos=dst_pos,
            steps=18,
        )
        client.process_events(rounds=4)
        after_drag = client.get_state()["tabs"]
        drag_ids = [t["id"] for t in after_drag]
        assert drag_ids.index("tab-0") >= 3, (
            f"Expected single-gesture drag across 3+ slots, got {drag_ids!r}"
        )

        # 2. MCP manage_tabs reorder clamping + no-op reorder.
        clamp_high = _parse_mcp_json(
            mcp.call_tool(
                "manage_tabs",
                {"action": "reorder", "tab_id": "tab-0", "target_index": 999},
            )
        )
        assert clamp_high["index"] == 4
        assert [t["id"] for t in client.get_state()["tabs"]][-1] == "tab-0"

        clamp_low = _parse_mcp_json(
            mcp.call_tool(
                "manage_tabs",
                {"action": "reorder", "tab_id": "tab-0", "target_index": -5},
            )
        )
        assert clamp_low["index"] == 0
        assert next(t["id"] for t in client.get_state()["tabs"]) == "tab-0"

        noop_res = _parse_mcp_json(
            mcp.call_tool(
                "manage_tabs",
                {"action": "reorder", "tab_id": "tab-0", "target_index": 0},
            )
        )
        assert noop_res["index"] == 0

        # 3. Neighbor activation on active tab delete (middle tab -> right neighbor; last -> left).
        order_before = [t["id"] for t in client.get_state()["tabs"]]
        mid_id = order_before[2]
        expected_right_neighbor = order_before[3]
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": mid_id}))
        del_mid = _parse_mcp_json(
            mcp.call_tool("manage_tabs", {"action": "delete", "tab_id": mid_id})
        )
        assert del_mid["active_tab_id"] == expected_right_neighbor
        assert client.get_state()["active_tab_id"] == expected_right_neighbor

        order_after_mid = [t["id"] for t in client.get_state()["tabs"]]
        last_id = order_after_mid[-1]
        expected_left_neighbor = order_after_mid[-2]
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": last_id}))
        del_last = _parse_mcp_json(
            mcp.call_tool("manage_tabs", {"action": "delete", "tab_id": last_id})
        )
        assert del_last["active_tab_id"] == expected_left_neighbor
        assert client.get_state()["active_tab_id"] == expected_left_neighbor

        # 4. Overflow horizontal scroll preservation across incremental rename & non-active delete.
        client.set_window_size(900, 720)
        created_ids: list[str] = []
        for idx in range(1, 13):
            res = _parse_mcp_json(
                mcp.call_tool(
                    "manage_tabs",
                    {"action": "create", "name": f"Overflow Sector {idx:02d}"},
                )
            )
            created_ids.append(str(res["tab_id"]))
        last_created = created_ids[-1]
        _parse_mcp_json(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": last_created}))
        client.process_events(rounds=4)

        tb_overflow = client.get_widget_info(tabbar_loc)
        assert tb_overflow["scroll_buttons_visible"] is True, tb_overflow
        assert tb_overflow["tab_visible"][-1] is True
        first_x_before = int(tb_overflow["tab_rects"][0]["x"])
        assert first_x_before < 0, f"Expected left-scrolled tab bar, got {tb_overflow['tab_rects']}"

        # Rename active tab at the right edge -> scroll offset must remain scrolled right.
        _parse_mcp_json(
            mcp.call_tool(
                "manage_tabs",
                {"action": "rename", "tab_id": last_created, "name": "Overflow Sector 12B"},
            )
        )
        client.process_events(rounds=4)
        tb_after_rename = client.get_widget_info(tabbar_loc)
        assert tb_after_rename["tab_visible"][-1] is True
        assert int(tb_after_rename["tab_rects"][0]["x"]) < 0, (
            f"Tab bar snapped back to start after rename: {tb_after_rename['tab_rects'][:3]}"
        )

        # Delete a non-active tab while scrolled in overflow -> scroll offset stays scrolled right.
        _parse_mcp_json(
            mcp.call_tool(
                "manage_tabs",
                {"action": "delete", "tab_id": created_ids[-2]},
            )
        )
        client.process_events(rounds=4)
        tb_after_delete = client.get_widget_info(tabbar_loc)
        assert tb_after_delete["tab_visible"][-1] is True
        assert int(tb_after_delete["tab_rects"][0]["x"]) < 0, (
            f"Tab bar snapped back to start after non-active delete: "
            f"{tb_after_delete['tab_rects'][:3]}"
        )
    finally:
        _dismiss_all_dialogs(session)


def _assert_clamped_within_screen(client: BridgeClient, dlg_ui_id: str) -> dict[str, Any]:
    info = client.get_widget_info({"ui_id": dlg_ui_id})
    fg = info["frame_geometry"]
    ag = info["screen_available_geometry"]
    assert fg["x"] >= ag["x"] - 1, f"Dialog left outside screen: fg={fg}, ag={ag}"
    assert fg["y"] >= ag["y"] - 1, f"Dialog top outside screen: fg={fg}, ag={ag}"
    assert fg["x"] + fg["w"] <= ag["x"] + ag["w"] + 1, (
        f"Dialog right outside screen: fg={fg}, ag={ag}"
    )
    assert fg["y"] + fg["h"] <= ag["y"] + ag["h"] + 1, (
        f"Dialog bottom outside screen: fg={fg}, ag={ag}"
    )
    return info


def test_update_dialog_geometry_clamping_and_rc_prerelease_channel_rules(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify UpdateDialog 720x568 geometry clamping and RC prerelease auto-selection rules."""
    updater_cfg = build_multi_release_updater_scenario(
        tmp_path / "updater_rc",
        current_version="1.0.0-rc.28",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
    )
    config_path = tmp_path / "mock_services.json"
    write_mock_services_config(config_path, updater=updater_cfg)

    # 1. RC build with legacy "update_channel": "stable" (no update_channel_explicit) migrates
    #    to ("prerelease", False) and renders UpdateDialog clamped inside screen availableGeometry.
    rc_dir = tmp_path / "case_rc_auto"
    session1 = studio_launcher(
        case_dir=rc_dir,
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={
            _MOCK_SERVICES_ENV: str(config_path),
            "NULZ_VERSION": "1.0.0-rc.28",
        },
        settings_overrides={"update_channel": "stable"},
    )
    try:
        c1 = session1.client
        c1.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
        c1.wait_for_dialog(ui_id="dialog.update", modal=False)

        ch_info = c1.get_widget_info({"ui_id": "dialog.update.channel"})
        assert "Pre-release" in str(ch_info.get("current_text", "")), ch_info

        def _notes_ready(needle: str) -> bool:
            info = c1.get_widget_info({"ui_id": "dialog.update.notes", "visible_only": False})
            return bool(info.get("visible")) and needle in str(info.get("text", ""))

        _wait_until(
            lambda: _notes_ready("2.0.0-rc.1"),
            timeout=15.0,
            description="prerelease 2.0.0-rc.1 release notes loaded on RC build",
        )
        c1.process_events(rounds=4, delay_ms=100)

        dlg_info = _assert_clamped_within_screen(c1, "dialog.update")
        ag_w = int(dlg_info["screen_available_geometry"]["w"])
        ag_h = int(dlg_info["screen_available_geometry"]["h"])
        expected_min_w = min(700, ag_w)
        assert int(dlg_info["geometry"]["w"]) >= expected_min_w - 2, dlg_info
        assert int(dlg_info["geometry"]["h"]) >= min(480, ag_h - 40), dlg_info

        # Explicitly switch channel to Stable -> persists update_channel_explicit=True.
        c1.select_combo({"ui_id": "dialog.update.channel"}, data="stable")
        _wait_until(
            lambda: _notes_ready("1.5.0"),
            timeout=15.0,
            description="stable 1.5.0 release notes loaded after explicit switch",
        )
        _wait_until(
            lambda: (
                json.loads(session1.settings_path.read_text(encoding="utf-8")).get("update_channel")
                == "stable"
                and json.loads(session1.settings_path.read_text(encoding="utf-8")).get(
                    "update_channel_explicit"
                )
                is True
            ),
            timeout=10.0,
            description="explicit stable channel persisted to settings.json",
        )
        c1.dialog_action("reject", locator={"ui_id": "dialog.update"})
        c1.wait_for_dialog_closed(ui_id="dialog.update")
    finally:
        _dismiss_all_dialogs(session1)
    assert session1.stop(graceful=True, force=True) == 0

    # 2. Restart on RC build with explicit stable choice -> stays "stable".
    persisted_explicit = json.loads(session1.settings_path.read_text(encoding="utf-8"))
    rc_explicit_dir = tmp_path / "case_rc_explicit_stable"
    persisted_explicit["logs_dir"] = str(rc_explicit_dir / "logs")
    if isinstance(persisted_explicit.get("agent"), dict):
        persisted_explicit["agent"]["mcp_port"] = 0
    session2 = studio_launcher(
        case_dir=rc_explicit_dir,
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={
            _MOCK_SERVICES_ENV: str(config_path),
            "NULZ_VERSION": "1.0.0-rc.28",
        },
        settings_overrides=persisted_explicit,
    )
    try:
        c2 = session2.client
        c2.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
        c2.wait_for_dialog(ui_id="dialog.update", modal=False)
        assert "Stable" in str(
            c2.get_widget_info({"ui_id": "dialog.update.channel"}).get("current_text", "")
        )
        c2.dialog_action("reject", locator={"ui_id": "dialog.update"})
        c2.wait_for_dialog_closed(ui_id="dialog.update")
    finally:
        _dismiss_all_dialogs(session2)
    assert session2.stop(graceful=True, force=True) == 0

    # 3. Upgrade from RC to stable with update_channel_explicit=False -> returns to "stable".
    stable_updater = build_multi_release_updater_scenario(
        tmp_path / "updater_stable_release",
        current_version="1.0.0",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
    )
    stable_cfg = tmp_path / "mock_services_stable.json"
    write_mock_services_config(stable_cfg, updater=stable_updater)
    session3 = studio_launcher(
        case_dir=tmp_path / "case_stable_upgrade",
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={
            _MOCK_SERVICES_ENV: str(stable_cfg),
            "NULZ_VERSION": "1.0.0",
        },
        settings_overrides={
            "update_channel": "prerelease",
            "update_channel_explicit": False,
        },
    )
    try:
        c3 = session3.client
        c3.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
        c3.wait_for_dialog(ui_id="dialog.update", modal=False)
        assert "Stable" in str(
            c3.get_widget_info({"ui_id": "dialog.update.channel"}).get("current_text", "")
        )
        c3.dialog_action("reject", locator={"ui_id": "dialog.update"})
        c3.wait_for_dialog_closed(ui_id="dialog.update")
    finally:
        _dismiss_all_dialogs(session3)
