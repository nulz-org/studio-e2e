"""E2E tests for DockHost toggling, hover-open rails, synthetic MIME DnD, and Xvfb pointer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_DOCK_MIME_TYPE = "application/x-nulz-dock-id"
_CHANNEL_MIME_TYPE = "application/x-nulz-channel-key"
_DOCK_BUTTONS: tuple[tuple[str, str], ...] = (
    ("channels", "dock.rail_tab.channels"),
    ("rom_tree", "dock.rail_tab.rom_tree"),
    ("agent_chat", "dock.rail_tab.agent_chat"),
)


def _parse_mcp_json_content(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _pick_demo_channel_key(studio_session: StudioSession) -> str:
    mcp = studio_session.mcp_http()
    mcp.initialize()
    payload = _parse_mcp_json_content(mcp.call_tool("list_channels", {"only_active": False}))
    channels = payload.get("channels")
    if isinstance(channels, list) and channels:
        keys: list[str] = []
        for item in channels:
            if isinstance(item, dict):
                key = item.get("key")
                if isinstance(key, str) and key:
                    keys.append(key)
        if "engine_rpm" in keys:
            return "engine_rpm"
        if keys:
            return keys[0]
    return "engine_rpm"


def test_dock_toggles_and_hover_open_rail_tab(studio_session: StudioSession) -> None:
    client = studio_session.client
    state = client.get_state()
    dock_states = state["dock_states"]

    for dock_id, btn_ui_id in _DOCK_BUTTONS:
        assert dock_id in dock_states
        initial_vis = bool(dock_states[dock_id]["visible"])

        client.click({"ui_id": btn_ui_id})
        toggled = client.wait_for_state(
            lambda s, did=dock_id, want=not initial_vis: (
                bool(s["dock_states"][did]["visible"]) is want
            ),
            description=f"dock {dock_id!r} toggled to {not initial_vis}",
        )
        assert bool(toggled["dock_states"][dock_id]["visible"]) is (not initial_vis)

        client.click({"ui_id": btn_ui_id})
        restored = client.wait_for_state(
            lambda s, did=dock_id, want=initial_vis: bool(s["dock_states"][did]["visible"]) is want,
            description=f"dock {dock_id!r} restored to {initial_vis}",
        )
        assert bool(restored["dock_states"][dock_id]["visible"]) is initial_vis

    cur_state = client.get_state()
    initial_hover_open = bool(cur_state["dock_hover_open"])
    channels_info = cur_state["dock_states"]["channels"]
    assert channels_info["pinned"] is False

    try:
        if channels_info["visible"]:
            client.click({"ui_id": "dock.rail_tab.channels"})
            client.wait_for_state(
                lambda s: not bool(s["dock_states"]["channels"]["visible"]),
                description="channels dock hidden before hover-open check",
            )

        if not initial_hover_open:
            client.trigger_action(ui_id="menu.view.dock_hover_open")
            client.wait_for_state(
                lambda s: bool(s.get("dock_hover_open")),
                description="dock_hover_open enabled",
            )

        client.hover({"ui_id": "dock.rail_tab.channels"})
        hovered = client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]),
            description="channels dock opened on rail tab hover",
        )
        assert hovered["dock_states"]["channels"]["visible"] is True
    finally:
        client.leave({"ui_id": "dock.rail_tab.channels"})
        if client.get_state()["dock_states"]["channels"]["visible"]:
            client.click({"ui_id": "dock.rail_tab.channels"})
            client.wait_for_state(
                lambda s: not bool(s["dock_states"]["channels"]["visible"]),
                description="channels dock hidden after hover-open check",
            )
        if bool(client.get_state()["dock_hover_open"]) is not initial_hover_open:
            client.trigger_action(ui_id="menu.view.dock_hover_open")
            client.wait_for_state(
                lambda s: bool(s.get("dock_hover_open")) is initial_hover_open,
                description="dock_hover_open restored",
            )


def test_synthetic_dock_mime_drop_moves_dock_between_sides(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    dock_id = "channels"
    initial_side = str(client.get_state()["dock_states"][dock_id]["side"])
    other_side = "right" if initial_side == "left" else "left"

    client.drag_drop_mime(
        {"ui_id": f"dock.rail.{other_side}", "visible_only": False},
        {_DOCK_MIME_TYPE: dock_id},
        action="move",
    )
    moved = client.wait_for_state(
        lambda s: s["dock_states"][dock_id]["side"] == other_side,
        description=f"{dock_id} moved to {other_side} side",
    )
    assert moved["dock_states"][dock_id]["side"] == other_side

    client.drag_drop_mime(
        {"ui_id": f"dock.rail.{initial_side}", "visible_only": False},
        {_DOCK_MIME_TYPE: dock_id},
        action="move",
    )
    moved_back = client.wait_for_state(
        lambda s: s["dock_states"][dock_id]["side"] == initial_side,
        description=f"{dock_id} moved back to {initial_side} side",
    )
    assert moved_back["dock_states"][dock_id]["side"] == initial_side


def test_synthetic_channel_mime_drop_on_workspace_canvas(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    channel_key = _pick_demo_channel_key(studio_session)
    before_ids = set(client.get_state()["widget_ids"])

    client.drag_drop_mime(
        {"ui_id": "workspace.canvas"},
        {_CHANNEL_MIME_TYPE: channel_key, "text/plain": channel_key},
        action="copy",
    )
    after_state = client.wait_for_state(
        lambda s: len(s.get("widget_ids", ())) == len(before_ids) + 1,
        description=f"channel {channel_key!r} drop created new widget",
    )
    new_ids = set(after_state["widget_ids"]) - before_ids
    assert len(new_ids) == 1
    new_id = next(iter(new_ids))
    client.wait_for({"ui_id": f"card.{new_id}"})


@pytest.mark.xvfb_xdotool
@pytest.mark.skipif(
    shutil.which("xdotool") is None or not os.environ.get("DISPLAY", ""),
    reason="Requires Xvfb + xdotool",
)
def test_xvfb_xdotool_pointer_sanity(studio_session: StudioSession) -> None:
    client = studio_session.client
    state = client.get_state()
    geom = state["geometry"]
    target_x = int(geom["x"]) + int(geom["w"]) // 2
    target_y = int(geom["y"]) + int(geom["h"]) // 2

    subprocess.run(
        ["xdotool", "mousemove", "--sync", str(target_x), str(target_y)],
        check=True,
    )
    location = subprocess.run(
        ["xdotool", "getmouselocation", "--shell"],
        check=True,
        capture_output=True,
        text=True,
    )
    coords = dict(line.split("=", 1) for line in location.stdout.splitlines() if "=" in line)
    assert abs(int(coords["X"]) - target_x) <= 2
    assert abs(int(coords["Y"]) - target_y) <= 2
    assert client.ping().get("ok", True)
