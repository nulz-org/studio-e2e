"""E2E tests for cold startup, isolation, theme/FPS toggles, screenshots, and widget tree."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_REQUIRED_SHELL_IDS = frozenset(
    {
        "shell.window",
        "menu.bar",
        "dock.host",
        "workspace.canvas",
        "tabs.bar",
        "status.bar",
    }
)


def _collect_ui_ids(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        ui_id = node.get("ui_id")
        if isinstance(ui_id, str) and ui_id:
            found.add(ui_id)
        for value in node.values():
            found.update(_collect_ui_ids(value))
    elif isinstance(node, list):
        for item in node:
            found.update(_collect_ui_ids(item))
    return found


def test_cold_start_delayed_handshake_and_isolated_log_beside_settings(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True, pass_log_file=False)
    try:
        case_dir = session.case_dir.resolve()
        default_log = session.settings_path.with_name("nulz.log")

        assert session.handshake.get("protocol_version") == 1
        assert session.expected_log_file == default_log
        assert not session.log_file.exists()
        assert default_log.is_file()
        assert default_log.stat().st_size > 0

        for path in (
            session.home_dir,
            session.config_dir,
            session.logs_dir,
            session.settings_path,
            session.handshake_file,
            default_log,
        ):
            assert path.resolve().is_relative_to(case_dir), (
                f"Expected {path} to stay inside isolated case_dir {case_dir}"
            )

        state = session.client.get_state()
        assert state["rom_plugin_ready"] is True
        assert state["agent_plugin_ready"] is True
        assert state["window_visible"] is True

        exit_code = session.stop(graceful=True)
        assert exit_code == 0
    finally:
        session.stop(graceful=True, force=True)


def test_theme_toggle_fps_overlay_and_screenshot(
    studio_session: StudioSession,
    tmp_path: Path,
) -> None:
    client = studio_session.client

    initial_state = client.get_state()
    assert initial_state["theme"] == "dark"

    client.trigger_action(ui_id="menu.view.theme")
    day_state = client.wait_for_state(
        lambda s: s.get("theme") == "day",
        description="theme switched to day",
    )
    assert day_state["theme"] == "day"

    client.trigger_action(ui_id="menu.view.theme")
    dark_state = client.wait_for_state(
        lambda s: s.get("theme") == "dark",
        description="theme restored to dark",
    )
    assert dark_state["theme"] == "dark"

    initial_fps = bool(dark_state["fps_overlay_visible"])
    client.trigger_action(ui_id="menu.view.fps_overlay")
    toggled_fps_state = client.wait_for_state(
        lambda s: bool(s.get("fps_overlay_visible")) is (not initial_fps),
        description="FPS overlay toggled",
    )
    assert bool(toggled_fps_state["fps_overlay_visible"]) is (not initial_fps)

    client.trigger_action(ui_id="menu.view.fps_overlay")
    restored_fps_state = client.wait_for_state(
        lambda s: bool(s.get("fps_overlay_visible")) is initial_fps,
        description="FPS overlay restored",
    )
    assert bool(restored_fps_state["fps_overlay_visible"]) is initial_fps

    shot_path = tmp_path / "shell.png"
    shot = client.screenshot(output_path=shot_path)
    assert shot["width"] > 100
    assert shot["height"] > 100

    encoded = shot.get("png_b64") or shot.get("png_base64")
    if isinstance(encoded, str) and encoded:
        png_bytes = base64.b64decode(encoded)
    else:
        assert shot_path.is_file()
        png_bytes = shot_path.read_bytes()

    assert png_bytes.startswith(_PNG_SIGNATURE)
    assert len(png_bytes) > 100


def test_dump_tree_and_menubar_actions(studio_session: StudioSession) -> None:
    tree = studio_session.client.dump_tree(include_actions=True)
    ids = _collect_ui_ids(tree)

    missing = sorted(_REQUIRED_SHELL_IDS - ids)
    assert missing == [], f"Missing shell ui_ids in dump_tree(): {missing}"

    menu_actions = {eid for eid in ids if eid.startswith("menu.") and eid != "menu.bar"}
    assert menu_actions, "Expected menubar action ui_ids when include_actions=True"
