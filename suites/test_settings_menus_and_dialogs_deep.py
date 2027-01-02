"""Deep E2E tests for SettingsDialog, menubar/shortcuts, colors dialog, and widget editor."""

from __future__ import annotations

import json
import math
import os
import subprocess
import textwrap
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image

from harness.app_launcher import REPO_ROOT
from suites.test_recording_replay_and_formats import (
    _dismiss_active_modal_if_any,
    _wait_for_section,
    _wait_until,
)
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_mcp_json
from suites.test_virtuals_events_and_presets import _create_tab
from visual.scenes import build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e


def _wait_for_toast(client: BridgeClient, substring: str, *, timeout: float = 10.0) -> str:
    needle = substring.lower()
    matched = ""

    def _matches(state: dict[str, Any]) -> bool:
        nonlocal matched
        for toast in state.get("toasts", ()):
            text = str(toast.get("text", ""))
            if needle in text.lower():
                matched = text
                return True
        return False

    client.wait_for_state(_matches, timeout=timeout, description=f"toast containing {substring!r}")
    return matched


def _read_settings_json(settings_path: Path) -> dict[str, Any]:
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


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


def _get_action_state(client: BridgeClient, ui_id: str) -> dict[str, Any]:
    action = _find_action_in_tree(client.dump_tree(include_actions=True), ui_id)
    assert action is not None, f"Action {ui_id!r} not found in dump_tree(include_actions=True)"
    return action


def _has_action(client: BridgeClient, ui_id: str) -> bool:
    return _find_action_in_tree(client.dump_tree(include_actions=True), ui_id) is not None


def _modal_button_labels(client: BridgeClient) -> set[str]:
    buttons = client.dialog_action("info").get("buttons")
    assert isinstance(buttons, list)
    return {str(b.get("text", "")).replace("&", "").strip() for b in buttons if isinstance(b, dict)}


def _assert_message_box_text(
    client: BridgeClient,
    expected_substring: str,
    *,
    required_buttons: set[str] | None = None,
) -> None:
    """Assert QMessageBox content via body text and buttons (never windowTitle on macOS)."""
    info = client.dialog_action("info")
    parts = [str(info.get(key, "") or "") for key in ("text", "informative_text")]
    labels = client.query({"class_name": "QLabel", "scope": "modal"}).get("matches", [])
    parts.extend(str(m.get("text", "") or "") for m in labels if isinstance(m, dict))
    combined = " ".join(parts)
    assert expected_substring.lower() in combined.lower(), (
        f"Expected {expected_substring!r} in QMessageBox body text, got {combined!r}"
    )
    if required_buttons is not None:
        actual = _modal_button_labels(client)
        assert required_buttons <= actual, (
            f"Expected buttons {required_buttons!r} in QMessageBox, got {actual!r}"
        )


def _set_spin_value(
    client: BridgeClient,
    container_locator: dict[str, Any],
    spin_class: str,
    spin_index: int,
    value: str,
) -> None:
    edit_loc = {
        "class_name": "QLineEdit",
        "index": spin_index,
        "within": {"class_name": spin_class, "within": container_locator},
    }
    client.type_text(value, locator=edit_loc, clear=True)
    # Press Tab (not Return) so focus-out commits the spinbox without activating Save.
    client.key_press("tab", locator=edit_loc)
    client.process_events(rounds=2)


def _table_cell_text(client: BridgeClient, table_ui_id: str, row: int, column: int) -> str:
    res = client.call(
        "select_list_item",
        {"locator": {"ui_id": table_ui_id}, "row": row, "column": column, "click": False},
    )
    return str(res.get("text", ""))


def _add_widget_via_editor(
    client: BridgeClient,
    *,
    type_data: str,
    title: str,
    channels: Sequence[str] = (),
    configure: Callable[[BridgeClient], object] | None = None,
) -> str:
    before_ids = set(client.get_state().get("widget_ids", ()))
    client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.widget_editor")
    client.select_combo({"ui_id": "dialog.widget_editor.type"}, data=type_data)
    client.set_text({"ui_id": "dialog.widget_editor.title"}, title)
    client.process_events(rounds=2)

    sel_loc = {"ui_id": "dialog.widget_editor.selected_list"}
    avail_loc = {"ui_id": "dialog.widget_editor.avail_list"}
    for key in channels:
        prev = int(client.get_widget_info(sel_loc).get("count") or 0)
        client.set_text({"ui_id": "dialog.widget_editor.search"}, key)
        _wait_until(
            lambda: int(client.get_widget_info(avail_loc).get("count") or 0) >= 1,
            description=f"{key!r} in avail_list",
        )
        client.select_list_item(avail_loc, row=0, double_click=True)
        _wait_until(
            lambda p=prev: int(client.get_widget_info(sel_loc).get("count") or 0) == p + 1,
            description=f"{key!r} moved to selected_list",
        )

    if configure is not None:
        configure(client)
    client.click({"ui_id": "dialog.widget_editor.save_btn"})
    client.wait_for_no_modal()
    after = client.wait_for_state(
        lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
        description=f"widget {title!r} created",
    )
    new_id = str(next(iter(set(after["widget_ids"]) - before_ids)))
    client.wait_for({"ui_id": f"card.{new_id}"})
    return new_id


def _open_widget_editor_for_card(client: BridgeClient, widget_id: str) -> None:
    client.hover({"ui_id": f"card.{widget_id}"})
    client.process_events(rounds=2)
    client.click({"ui_id": f"card.{widget_id}.menu"}, async_dispatch=True)
    client.wait_for_state(lambda s: s.get("active_popup") is not None, description="card menu")
    client.trigger_action(text="Widget Settings...", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.widget_editor")


def test_settings_dialog_appearance_recording_updates_advanced_and_restart(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    blocker_file = tmp_path / "not_a_directory.txt"
    blocker_file.write_text("file blocking mkdir", encoding="utf-8")
    err_lbl_loc = {
        "class_name": "QLabel",
        "properties": {"role": "error"},
        "within": {"ui_id": "dialog.settings"},
    }

    session1 = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "theme": "dark",
            "ui_scale": 1.0,
            "toolbar_button_style": "icon_text",
            "dock_hover_open": False,
            "sound_effects": True,
            "sound_scheme": "system",
            "sound_overrides": {},
            "skipped_version": "9.9.9",
            "update_channel": "stable",
            "update_channel_explicit": True,
            "auto_check_updates": True,
            "log_level": "info",
            "record_trc": False,
        },
    )
    client1 = session1.client
    try:
        # Live preview + Cancel rollback for theme and ui_scale.
        client1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client1.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        assert client1.get_widget_info({"ui_id": "dialog.settings.dark_radio"})["checked"] is True
        client1.click({"ui_id": "dialog.settings.day_radio"})
        client1.wait_for_state(lambda s: s.get("theme") == "day", description="day preview")
        client1.select_combo({"ui_id": "dialog.settings.ui_scale"}, data=1.25)
        client1.process_events(rounds=3)
        client1.click({"ui_id": "dialog.settings.cancel_btn"})
        client1.wait_for_dialog_closed(ui_id="dialog.settings")
        client1.wait_for_state(lambda s: s.get("theme") == "dark", description="Cancel rollback")
        after_cancel = _read_settings_json(session1.settings_path)
        assert after_cancel.get("theme", "dark") == "dark"
        assert math.isclose(float(after_cancel.get("ui_scale", 1.0)), 1.0, abs_tol=1e-3)

        # Edit Appearance, Recording, Updates, and Advanced pages and Apply.
        client1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client1.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client1.click({"ui_id": "dialog.settings.day_radio"})
        client1.select_combo({"ui_id": "dialog.settings.ui_scale"}, data=1.25)
        client1.select_combo({"ui_id": "dialog.settings.toolbar_style"}, data="icon_only")
        client1.click({"ui_id": "dialog.settings.dock_hover_check"})
        client1.select_combo({"ui_id": "dialog.settings.sound_scheme"}, data="synth")
        client1.click({"ui_id": "dialog.settings.configure_sounds_btn"}, async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.sound_overrides")
        client1.select_combo({"class_name": "QComboBox", "scope": "modal", "index": 0}, data="off")
        client1.dialog_action("button", button="OK")
        client1.wait_for_no_modal()
        client1.wait_for_dialog(ui_id="dialog.settings", modal=False)

        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Recording")
        client1.wait_for({"ui_id": "dialog.settings.logs_dir"})
        client1.click({"ui_id": "dialog.settings.trc_check"})
        client1.set_text({"ui_id": "dialog.settings.logs_dir"}, str(blocker_file))
        client1.click({"ui_id": "dialog.settings.open_recordings_dir_btn"})
        client1.process_events(rounds=2)
        assert (
            "cannot access folder"
            in str(client1.get_widget_info(err_lbl_loc).get("text", "")).lower()
        )
        client1.set_text({"ui_id": "dialog.settings.logs_dir"}, str(session1.logs_dir))

        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Updates")
        clear_btn_loc = {"ui_id": "dialog.settings.clear_skipped_btn", "visible_only": False}
        assert client1.get_widget_info(clear_btn_loc)["visible"] is True
        client1.select_combo({"ui_id": "dialog.settings.update_channel"}, data="prerelease")
        client1.click({"ui_id": "dialog.settings.auto_update_check"})
        client1.click({"ui_id": "dialog.settings.clear_skipped_btn"})
        _wait_until(
            lambda: client1.get_widget_info(clear_btn_loc)["visible"] is False,
            description="clear_skipped_btn hidden after Clear",
        )

        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Advanced")
        assert str(
            client1.get_widget_info({"ui_id": "dialog.settings.app_logs_dir"})["text"]
        ).strip()
        client1.select_combo({"ui_id": "dialog.settings.log_level"}, data="debug")
        client1.click({"ui_id": "dialog.settings.apply_btn"})
        client1.wait_for_dialog_closed(ui_id="dialog.settings")

        client1.wait_for_state(
            lambda s: s.get("theme") == "day" and bool(s.get("dock_hover_open")) is True,
            description="applied appearance and dock hover",
        )
        assert _get_action_state(client1, "menu.view.toolbar.icon_only")["checked"] is True
        assert _get_action_state(client1, "menu.view.toolbar.icon_text")["checked"] is False
        assert _get_action_state(client1, "menu.rec.trc")["checked"] is True

        client1.set_window_size(1320, 820, x=20, y=20)
        client1.click({"ui_id": "dock.rail_tab.channels"})
        client1.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]),
            description="channels dock opened",
        )
        assert session1.stop(graceful=True, force=False) == 0
    finally:
        if session1.process.poll() is None:
            _dismiss_active_modal_if_any(session1)

    persisted = _read_settings_json(session1.settings_path)
    assert persisted["theme"] == "day"
    assert math.isclose(float(persisted["ui_scale"]), 1.25, abs_tol=1e-3)
    assert persisted["toolbar_button_style"] == "icon_only"
    assert persisted["dock_hover_open"] is True
    assert persisted["sound_effects"] is True
    assert persisted["sound_scheme"] == "synth"
    assert persisted["sound_overrides"] == {"connect": "off"}
    assert persisted["log_level"] == "debug"
    assert persisted["update_channel"] == "prerelease"
    assert persisted["update_channel_explicit"] is True
    assert persisted["auto_check_updates"] is False
    assert persisted["skipped_version"] == ""
    assert persisted["record_trc"] is True
    assert str(persisted.get("window_geometry", "")).strip() != ""
    assert str(persisted.get("dock_layout_state", "")).strip() != ""

    log_text = session1.expected_log_file.read_text(encoding="utf-8", errors="replace")
    assert "application log level set to DEBUG" in log_text

    # Cold restart persistence verification.
    restart_dir = tmp_path / "restart_case"
    restart_overrides = json.loads(json.dumps(persisted))
    restart_overrides["logs_dir"] = str(restart_dir / "logs")
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_dir,
        demo=False,
        no_auto_connect=True,
        settings_overrides=restart_overrides,
    )
    client2 = session2.client
    try:
        st2 = client2.get_state()
        assert st2["theme"] == "day"
        assert math.isclose(float(st2["ui_scale"]), 1.25, abs_tol=1e-3)
        assert st2["dock_hover_open"] is True
        assert _get_action_state(client2, "menu.view.toolbar.icon_only")["checked"] is True

        client2.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client2.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        assert client2.get_widget_info({"ui_id": "dialog.settings.ui_scale"})["current_text"] == (
            "125%"
        )
        assert (
            client2.get_widget_info({"ui_id": "dialog.settings.toolbar_style"})["current_text"]
            == "Icons Only"
        )
        assert (
            client2.get_widget_info({"ui_id": "dialog.settings.sound_scheme"})["current_text"]
            == "Synthesized tones"
        )
        assert client2.get_widget_info({"ui_id": "dialog.settings.dock_hover_check"})["checked"]
        client2.click({"ui_id": "dialog.settings.configure_sounds_btn"}, async_dispatch=True)
        client2.wait_for_modal(ui_id="dialog.sound_overrides")
        assert (
            client2.get_widget_info({"class_name": "QComboBox", "scope": "modal", "index": 0})[
                "current_text"
            ]
            == "Off (Muted)"
        )
        client2.dialog_action("reject")
        client2.wait_for_no_modal()
        client2.wait_for_dialog(ui_id="dialog.settings", modal=False)

        client2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Updates")
        assert "Pre-releases" in str(
            client2.get_widget_info({"ui_id": "dialog.settings.update_channel"})["current_text"]
        )
        assert (
            client2.get_widget_info({"ui_id": "dialog.settings.auto_update_check"})["checked"]
            is False
        )
        assert (
            client2.get_widget_info(
                {"ui_id": "dialog.settings.clear_skipped_btn", "visible_only": False}
            )["visible"]
            is False
        )
        client2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Advanced")
        assert "Debug" in str(
            client2.get_widget_info({"ui_id": "dialog.settings.log_level"})["current_text"]
        )
        client2.dialog_action("reject", locator={"ui_id": "dialog.settings"})
        client2.wait_for_dialog_closed(ui_id="dialog.settings")
    finally:
        _dismiss_active_modal_if_any(session2)


def test_settings_dialog_connection_providers_scan_and_partial_apply(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    err_lbl_loc = {
        "class_name": "QLabel",
        "properties": {"role": "error"},
        "within": {"ui_id": "dialog.settings"},
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "show_fps_overlay": False,
            # Seed a configured non-j2534 adapter so empty-channel validation on j2534
            # exercises adapter validation rather than the unconfigured-adapter fast path.
            "connection": {
                "provider_id": "python-can",
                "interface": "pcan",
                "channel": "PCAN_USBBUS1",
            },
        },
    )
    client = session.client
    try:
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.click({"ui_id": "dialog.settings.fps_check"})

        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Connection")
        prov_loc = {"ui_id": "dialog.settings.provider"}
        iface_loc = {"ui_id": "dialog.settings.interface", "visible_only": False}
        br_loc = {"ui_id": "dialog.settings.bitrate", "visible_only": False}
        passive_loc = {"ui_id": "dialog.settings.passive_can_check", "visible_only": False}
        browse_loc = {"ui_id": "dialog.settings.browse_dll_btn", "visible_only": False}

        for pid, want in {
            "python-can": (True, True, True, False),
            "sm2": (False, True, True, False),
            "gs_usb": (False, True, True, False),
            "j2534": (False, True, True, True),
            "serial-kline": (False, False, False, False),
        }.items():
            client.select_combo(prov_loc, data=pid)
            client.process_events(rounds=3)
            got = (
                client.get_widget_info(iface_loc)["visible"],
                client.get_widget_info(br_loc)["visible"],
                client.get_widget_info(passive_loc)["visible"],
                client.get_widget_info(browse_loc)["visible"],
            )
            assert got == want, f"{pid}: expected {want}, got {got}"

        # Empty channel validation on j2534 with demo disabled + partial apply of FPS overlay.
        client.select_combo(prov_loc, data="j2534")
        client.process_events(rounds=2)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        client.process_events(rounds=2)
        if client.get_widget_info({"ui_id": "dialog.settings.demo_check"})["checked"]:
            client.click({"ui_id": "dialog.settings.source_can_radio"})
            client.process_events(rounds=2)
        assert client.get_widget_info({"ui_id": "dialog.settings.demo_check"})["checked"] is False
        client.wait_for({"ui_id": "dialog.settings.demo_source"})
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Connection")
        client.process_events(rounds=2)
        client.set_text({"ui_id": "dialog.settings.channel"}, "")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.process_events(rounds=3)
        assert any(
            d.get("ui_id") == "dialog.settings" for d in client.get_state().get("open_dialogs", [])
        )
        assert (
            "channel / dll path is required"
            in str(client.get_widget_info(err_lbl_loc).get("text", "")).lower()
        )
        client.wait_for_state(
            lambda s: bool(s.get("fps_overlay_visible")) is True,
            description="partial apply persisted fps_overlay",
        )

        # Invalid bitrate validation + adapter scan.
        client.select_combo(prov_loc, data="python-can")
        client.process_events(rounds=2)
        client.click({"ui_id": "dialog.settings.scan_adapters_btn"})
        client.process_events(rounds=3)
        client.wait_for({"ui_id": "dialog.settings.auto_connect_check"})
        client.set_text({"ui_id": "dialog.settings.bitrate"}, "999")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.process_events(rounds=3)
        assert any(
            d.get("ui_id") == "dialog.settings" for d in client.get_state().get("open_dialogs", [])
        )
        assert "bitrate" in str(client.get_widget_info(err_lbl_loc).get("text", "")).lower()
        client.click({"ui_id": "dialog.settings.cancel_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
    finally:
        _dismiss_active_modal_if_any(session)


def test_menubar_shortcuts_and_sync_transitions(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "shortcut_replay.csv")
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    replay_acts = (
        "menu.rec.play",
        "menu.rec.loop",
        "menu.rec.in",
        "menu.rec.out",
        "menu.file.export_loop",
    )

    try:
        assert _get_action_state(client, "menu.rec.mark")["enabled"] is False
        for act_id in replay_acts:
            assert _get_action_state(client, act_id)["enabled"] is False, act_id

        # conn.ack hidden on serial-kline (live_can_mode_selected=False).
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_combo({"ui_id": "dialog.settings.provider"}, data="serial-kline")
        client.set_text({"ui_id": "dialog.settings.channel"}, "COM99")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_until(
            lambda: _get_action_state(client, "menu.conn.ack")["visible"] is False,
            description="conn.ack hidden on serial-kline",
        )

        # Back to python-can -> conn.ack visible and toggleable.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_combo({"ui_id": "dialog.settings.provider"}, data="python-can")
        client.set_text({"ui_id": "dialog.settings.channel"}, "PCAN_USBBUS1")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_until(
            lambda: _get_action_state(client, "menu.conn.ack")["visible"] is True,
            description="conn.ack visible on python-can",
        )
        ack_before = bool(_get_action_state(client, "menu.conn.ack")["checked"])
        client.trigger_action(ui_id="menu.conn.ack")
        _wait_until(
            lambda: bool(_get_action_state(client, "menu.conn.ack")["checked"]) is (not ack_before),
            description="conn.ack toggled",
        )

        client.trigger_action(ui_id="menu.conn.demo")
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") == "demo", "demo started")
        if _has_action(client, "menu.conn.demo_source.universal"):
            client.trigger_action(ui_id="menu.conn.demo_source.universal")
            _wait_until(
                lambda: bool(
                    _get_action_state(client, "menu.conn.demo_source.universal")["checked"]
                ),
                description="universal demo source selected",
            )

        canvas_loc = {"ui_id": "workspace.canvas"}
        _wait_until(
            lambda: _get_action_state(client, "menu.rec.toggle")["enabled"] is True,
            description="rec.toggle enabled once demo stream ticks",
        )
        client.clear_focus()
        client.key_press("F9", locator=canvas_loc)
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is True, "F9 starts rec")
        _wait_until(
            lambda: _get_action_state(client, "menu.rec.mark")["enabled"] is True,
            description="rec.mark enabled while recording",
        )

        before_events = len(_parse_mcp_json(mcp.call_tool("list_events")).get("events", ()))
        client.key_press("M", locator=canvas_loc)
        _wait_until(
            lambda: (
                len(_parse_mcp_json(mcp.call_tool("list_events")).get("events", ())) > before_events
            ),
            description="M adds marker while recording",
        )
        client.key_press("F9", locator=canvas_loc)
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is False, "F9 stops rec")
        _wait_until(
            lambda: _get_action_state(client, "menu.rec.mark")["enabled"] is False,
            description="rec.mark disabled after recording",
        )

        client.key_press("F5", locator=canvas_loc)
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") != "demo", "F5 disconnects")
        client.key_press("F5", locator=canvas_loc)
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") == "demo", "F5 reconnects")

        ch_vis = bool(client.get_state()["dock_states"]["channels"]["visible"])
        client.key_press("K", modifiers=("Ctrl",), locator=canvas_loc)
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]) is (not ch_vis),
            description="Ctrl+K toggles catalog",
        )
        client.key_press("K", modifiers=("Ctrl",), locator=canvas_loc)
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]) is ch_vis,
            description="Ctrl+K restores catalog",
        )

        client.key_press("comma", modifiers=("Ctrl",), locator=canvas_loc, async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.dialog_action("reject", locator={"ui_id": "dialog.settings"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        client.key_press("A", modifiers=("Alt",), locator=canvas_loc, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.key_press("T", modifiers=("Ctrl",), locator=canvas_loc, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.key_press("S", modifiers=("Ctrl",), locator=canvas_loc, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.key_press(
            "V",
            modifiers=("Alt", "Shift"),
            locator=canvas_loc,
            async_dispatch=True,
        )
        client.wait_for_modal(ui_id="dialog.virtuals")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.key_press("R", modifiers=("Alt", "Shift"), locator=canvas_loc)
        client.wait_for({"ui_id": "replay.bar", "visible_only": True})

        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {"action": "open", "path": str(replay_csv), "paused": True, "seek_s": 4.0},
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "replay active")
        _wait_until(
            lambda: all(_get_action_state(client, a)["enabled"] is True for a in replay_acts),
            description="replay actions enabled",
        )
        assert _get_action_state(client, "menu.rec.mark")["enabled"] is False

        client.clear_focus()
        client.key_press("space", locator=canvas_loc)
        _wait_for_section(mcp, "replay", lambda r: r.get("phase") == "playing", "Space plays")
        client.key_press("space", locator=canvas_loc)
        _wait_for_section(mcp, "replay", lambda r: r.get("phase") == "paused", "Space pauses")
        client.key_press("I", locator=canvas_loc)
        _wait_for_section(mcp, "replay", lambda r: r.get("loop_in_s") is not None, "I sets IN")
        _parse_mcp_json(mcp.call_tool("control_replay", {"action": "seek", "position_s": 9.0}))
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", 0.0)) - 9.0) <= 0.4,
            "seek to 9s",
        )
        client.key_press("O", locator=canvas_loc)
        _wait_for_section(mcp, "replay", lambda r: r.get("loop_out_s") is not None, "O sets OUT")

        client.trigger_action(ui_id="menu.app.about", async_dispatch=True)
        # Support both the themed modal AboutDialog (dialog.about) and legacy QMessageBox.about().
        about_dialog_loc: dict[str, Any] = {"ui_id": "dialog.about", "visible_only": True}
        legacy_about_loc: dict[str, Any] = {"class_name": "QMessageBox", "visible_only": True}
        about_loc: dict[str, Any] = {}

        def _find_about_dialog() -> bool:
            nonlocal about_loc
            for candidate in (about_dialog_loc, legacy_about_loc):
                if client.query(candidate, limit=1).get("matches"):
                    about_loc = candidate
                    return True
            return False

        _wait_until(_find_about_dialog, description="About dialog visible")
        about_labels = client.query({"class_name": "QLabel", "within": about_loc}).get(
            "matches", []
        )
        about_text = " ".join(str(m.get("text", "") or "") for m in about_labels)
        assert "nulz studio" in about_text.lower(), about_text
        if about_loc == about_dialog_loc:
            assert str(
                client.get_widget_info({"ui_id": "dialog.about.version"}).get("text", "")
            ).startswith("v")
            for btn_id in (
                "dialog.about.donate_btn",
                "dialog.about.check_updates_btn",
                "dialog.about.copy_info_btn",
                "dialog.about.close_btn",
            ):
                assert client.get_widget_info({"ui_id": btn_id})["visible"] is True, btn_id
            client.click({"ui_id": "dialog.about.close_btn"})
            client.wait_for_no_modal()
            assert not client.query({"ui_id": "dialog.update"}, limit=1).get("matches")
            for help_act_id in ("menu.help.docs", "menu.help.github", "menu.help.donate"):
                assert _get_action_state(client, help_act_id)["enabled"] is True, help_act_id
        elif client.get_state().get("active_modal") is not None:
            client.dialog_action("accept")
            client.wait_for_no_modal()
        else:
            client.click({"class_name": "QPushButton", "text": "OK", "within": about_loc})
            _wait_until(
                lambda: not client.query(about_loc).get("matches"),
                description="non-modal About dialog closed",
            )

        client.trigger_action(ui_id="menu.view.toolbar.icon_only")
        _wait_until(
            lambda: _get_action_state(client, "menu.view.toolbar.icon_only")["checked"] is True,
            description="icon_only checked",
        )
        client.trigger_action(ui_id="menu.view.toolbar.icon_text")
        _wait_until(
            lambda: _get_action_state(client, "menu.view.toolbar.icon_text")["checked"] is True,
            description="icon_text checked",
        )

        client.trigger_action(ui_id="menu.view.health")
        client.wait_for({"ui_id": "status.health_row", "visible_only": True})
        client.trigger_action(ui_id="menu.view.health")
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "status.health_row", "visible_only": False})[
                    "visible"
                ]
                is False
            ),
            description="health row hidden",
        )
        client.trigger_action(ui_id="menu.view.reset_docks")
        _wait_for_toast(client, "reset panel and toolbar layout")

        assert _has_action(client, "menu.file.restore_default") is False

        _create_tab(client, "Temp Before Restore")
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains="Demo Preset")
        assert client.get_widget_info({"ui_id": "dialog.presets.rename_btn"})["enabled"] is False
        assert client.get_widget_info({"ui_id": "dialog.presets.delete_btn"})["enabled"] is False
        client.click({"ui_id": "dialog.presets.load_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client, "unsaved", required_buttons={"Cancel"})
        btn = "Discard Changes" if "Discard Changes" in _modal_button_labels(client) else "Yes"
        client.dialog_action("button", button=btn)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: (
                all(t.get("name") != "Temp Before Restore" for t in s.get("tabs", ()))
                and len(s.get("tabs", ())) == 8
            ),
            description="loading Demo Preset cleared temporary tab and restored 8 tabs",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_colors_dialog_and_picker_deep(studio_launcher: Callable[..., StudioSession]) -> None:
    err_lbl_loc = {"class_name": "QLabel", "properties": {"role": "error"}, "scope": "modal"}
    session = studio_launcher(demo=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    def _set_first_row_hex(hex_val: str) -> None:
        client.select_list_item({"ui_id": "dialog.colors.table"}, row=0)
        client.click(
            {"class_name": "QPushButton", "text": "Edit Color...", "scope": "modal"},
            async_dispatch=True,
        )
        client.wait_for_modal(ui_id="dialog.color_picker")
        client.set_text({"ui_id": "dialog.color_picker.hex"}, hex_val)
        client.click({"class_name": "QPushButton", "text": "Use Hex", "scope": "modal"})

    try:
        client.trigger_action(ui_id="menu.ch.colors", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.colors")
        for mode in ("all", "plots", "significant"):
            client.select_combo({"ui_id": "dialog.colors.mode"}, data=mode)
        client.select_combo({"ui_id": "dialog.colors.scope"}, data="all")
        client.set_text({"ui_id": "dialog.colors.search"}, "engine_rpm")
        _wait_until(
            lambda: int(client.get_widget_info({"ui_id": "dialog.colors.table"})["count"]) == 1,
            description="filtered to engine_rpm",
        )

        _set_first_row_hex("not-a-hex")
        client.process_events(rounds=2)
        assert "valid hex" in str(client.get_widget_info(err_lbl_loc).get("text", "")).lower()
        client.set_text({"ui_id": "dialog.color_picker.hex"}, "#12ab34")
        client.click({"class_name": "QPushButton", "text": "Use Hex", "scope": "modal"})
        client.wait_for_modal(ui_id="dialog.colors")
        assert "#12ab34" in _table_cell_text(client, "dialog.colors.table", 0, 2).lower()
        assert _table_cell_text(client, "dialog.colors.table", 0, 3) == "Custom"

        client.set_text({"ui_id": "dialog.colors.search"}, "")
        client.select_combo({"ui_id": "dialog.colors.scope"}, data="custom")
        _wait_until(
            lambda: int(client.get_widget_info({"ui_id": "dialog.colors.table"})["count"]) == 1,
            description="custom scope populated",
        )
        client.select_list_item({"ui_id": "dialog.colors.table"}, row=0)
        client.click({"class_name": "QPushButton", "text": "Reset Selected", "scope": "modal"})
        _wait_until(
            lambda: int(client.get_widget_info({"ui_id": "dialog.colors.table"})["count"]) == 0,
            description="reset selected cleared override",
        )

        client.select_combo({"ui_id": "dialog.colors.scope"}, data="all")
        client.set_text({"ui_id": "dialog.colors.search"}, "engine_rpm")
        _set_first_row_hex("#3399ff")
        client.wait_for_modal(ui_id="dialog.colors")
        client.click({"class_name": "QPushButton", "text": "Reset All Overrides", "scope": "modal"})
        assert _table_cell_text(client, "dialog.colors.table", 0, 3) == "Auto"

        _set_first_row_hex("#3399ff")
        client.wait_for_modal(ui_id="dialog.colors")
        client.click({"class_name": "QPushButton", "text": "Apply", "scope": "modal"})
        client.wait_for_no_modal()
        colors = _parse_mcp_json(mcp.call_tool("get_workspace"))["workspace"].get("colors", {})
        assert str(colors.get("engine_rpm", "")).lower() == "#3399ff"
    finally:
        _dismiss_active_modal_if_any(session)


def test_widget_editor_validation_and_all_types_deep(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    png_path = tmp_path / "note_sample.png"
    Image.new("RGBA", (32, 24), (40, 180, 240, 255)).save(png_path, format="PNG")
    err_lbl_loc = {"class_name": "QLabel", "properties": {"role": "error"}, "scope": "modal"}
    opts_loc = {"ui_id": "dialog.widget_editor.options_stack"}
    ws = {
        "version": 1,
        "active": "tab-ed",
        "tabs": [
            {
                "id": "tab-ed",
                "name": "Editor Deep",
                "widgets": [
                    {
                        "id": "w-custom-dyno",
                        "type": "road_dyno",
                        "title": "Custom Dyno",
                        "ids": [],
                        "x": 0,
                        "y": 0,
                        "w": 12,
                        "h": 8,
                        "options": {"name": "Custom Track Car", "mass_kg": 1550.0},
                    }
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(demo=True, settings_overrides={"workspace": ws})
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Road dyno __custom__ preset preservation.
        _open_widget_editor_for_card(client, "w-custom-dyno")
        dyno_info = client.get_widget_info({"class_name": "QComboBox", "within": opts_loc})
        assert "Custom Track Car" in str(dyno_info.get("current_text", ""))
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Empty channel list validation.
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")
        client.select_combo({"ui_id": "dialog.widget_editor.type"}, data="plot")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.process_events(rounds=2)
        assert (
            "select at least one channel"
            in str(client.get_widget_info(err_lbl_loc).get("text", "")).lower()
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Plot panes: Split, By Unit, + New Pane, dual Y-axis.
        def _cfg_plot(c: BridgeClient) -> None:
            c.click({"class_name": "QPushButton", "text": "Split", "within": opts_loc})
            c.click({"class_name": "QPushButton", "text": "By Unit", "within": opts_loc})
            c.select_combo({"class_name": "QComboBox", "index": 0, "within": opts_loc}, data="dual")
            pane_tbl = {"class_name": "QTableWidget", "within": opts_loc}
            c.select_combo({"class_name": "QComboBox", "index": 0, "within": pane_tbl}, data=-1)

        plot_id = _add_widget_via_editor(
            client,
            type_data="plot",
            title="Deep Plot",
            channels=("engine_rpm", "coolant_temp_c", "throttle_pct"),
            configure=_cfg_plot,
        )

        # Edit mode dup_btn & remove_btn.
        before_dup = set(client.get_state()["widget_ids"])
        _open_widget_editor_for_card(client, plot_id)
        client.click({"ui_id": "dialog.widget_editor.dup_btn"})
        client.wait_for_no_modal()
        after_dup = client.wait_for_state(
            lambda s: len(s.get("widget_ids", ())) == len(before_dup) + 1,
            description="plot duplicated",
        )
        dup_id = next(iter(set(after_dup["widget_ids"]) - before_dup))
        _open_widget_editor_for_card(client, dup_id)
        client.click({"ui_id": "dialog.widget_editor.remove_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: dup_id not in s.get("widget_ids", ()), description="dup removed"
        )

        # Bars horizontal + fixed min/max, then edit to per-channel.
        def _cfg_bars(c: BridgeClient) -> None:
            c.select_combo(
                {"class_name": "QComboBox", "index": 0, "within": opts_loc}, data="horizontal"
            )
            c.select_combo(
                {"class_name": "QComboBox", "index": 1, "within": opts_loc}, data="fixed"
            )
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 0, "-10")
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 1, "50")

        bars_id = _add_widget_via_editor(
            client,
            type_data="bars",
            title="Deep Bars",
            channels=("stft_pct", "ltft_pct"),
            configure=_cfg_bars,
        )

        def _cfg_scale(c: BridgeClient) -> None:
            c.set_text({"class_name": "QLineEdit", "index": 0, "within": opts_loc}, "0")
            c.set_text({"class_name": "QLineEdit", "index": 1, "within": opts_loc}, "7500")

        scale_id = _add_widget_via_editor(
            client,
            type_data="scale",
            title="Deep Scale",
            channels=("engine_rpm",),
            configure=_cfg_scale,
        )

        def _cfg_plain(c: BridgeClient) -> None:
            cb_loc = {"class_name": "QCheckBox", "within": opts_loc}
            if c.get_widget_info(cb_loc)["checked"]:
                c.click(cb_loc)

        plain_id = _add_widget_via_editor(
            client,
            type_data="instrument",
            title="Deep Plain",
            channels=("battery_v",),
            configure=_cfg_plain,
        )

        def _cfg_timers(c: BridgeClient) -> None:
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 0, "120")
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 1, "80")
            c.click({"class_name": "QPushButton", "text": "Add Interval", "within": opts_loc})
            c.process_events(rounds=2)
            assert (
                "exceed start speed" in str(c.get_widget_info(err_lbl_loc).get("text", "")).lower()
            )
            lst = {"class_name": "QListWidget", "within": opts_loc}
            cnt = int(c.get_widget_info(lst)["count"])
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 0, "50")
            _set_spin_value(c, opts_loc, "QDoubleSpinBox", 1, "100")
            c.click({"class_name": "QPushButton", "text": "Add Interval", "within": opts_loc})
            _wait_until(
                lambda: int(c.get_widget_info(lst)["count"]) == cnt + 1,
                description="valid interval added",
            )
            c.select_list_item(lst, row=cnt)
            c.click({"class_name": "QPushButton", "text": "Remove", "within": opts_loc})
            _wait_until(
                lambda: int(c.get_widget_info(lst)["count"]) == cnt,
                description="interval removed",
            )

        _add_widget_via_editor(
            client, type_data="timers", title="Deep Timers", configure=_cfg_timers
        )

        def _cfg_note(c: BridgeClient) -> None:
            c.click(
                {"class_name": "QPushButton", "text": "Add Image...", "within": opts_loc},
                async_dispatch=True,
            )
            c.wait_for_modal(class_name="QFileDialog")
            c.dialog_action("set_file", file_path=png_path, accept=True)
            c.wait_for_modal(ui_id="dialog.widget_editor")
            img_lst = {"class_name": "QListWidget", "within": opts_loc}
            _wait_until(
                lambda: int(c.get_widget_info(img_lst)["count"]) == 1,
                description="note image added",
            )

        note_id = _add_widget_via_editor(
            client, type_data="note", title="Deep Note", configure=_cfg_note
        )

        _open_widget_editor_for_card(client, bars_id)
        client.select_combo(
            {"class_name": "QComboBox", "index": 1, "within": opts_loc}, data="per-channel"
        )
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        ws_widgets = {
            w["id"]: w
            for w in _parse_mcp_json(mcp.call_tool("get_workspace"))["workspace"]["tabs"][0][
                "widgets"
            ]
        }
        assert ws_widgets[plot_id]["options"]["yMode"] == "dual"
        assert len(ws_widgets[plot_id]["options"]["panes"]) >= 2
        assert ws_widgets[bars_id]["options"]["orientation"] == "horizontal"
        assert ws_widgets[bars_id]["options"]["scaleMode"] == "per-channel"
        assert math.isclose(float(ws_widgets[scale_id]["options"]["min"]), 0.0)
        assert math.isclose(float(ws_widgets[scale_id]["options"]["max"]), 7500.0)
        assert ws_widgets[plain_id]["options"]["face"] == "plain"
        assert len(ws_widgets[note_id]["options"]["images"]) == 1
        assert "note-img://" in str(ws_widgets[note_id]["options"]["markdown"])
    finally:
        _dismiss_active_modal_if_any(session)


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    prefixes = [str(sdk_src)] if sdk_src.is_dir() else []
    prefixes.extend([str(studio_dir), str(REPO_ROOT)])
    env["PYTHONPATH"] = os.pathsep.join([*prefixes, *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def test_unconfigured_adapter_onboarding_ux_and_platform_defaults(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    """Verify unconfigured adapter UX in ProtocolFooter, Connect, ProtocolInfo, and Settings."""
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_args=("--transport", ""),
        settings_overrides={
            "show_fps_overlay": False,
            "connection": {
                "provider_id": "",
                "channel": "",
            },
        },
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    def _assert_unconfigured_persisted_and_live(*, expect_footer_visible: bool = True) -> None:
        persisted = _read_settings_json(session.settings_path)
        saved_conn = persisted.get("connection", {})
        assert saved_conn.get("provider_id", "") == "", saved_conn
        assert saved_conn.get("channel", "") == "", saved_conn
        conn_state = _parse_mcp_json(
            mcp.call_tool("get_dashboard_state", {"section": "connection"})
        ).get("connection", {})
        assert not str(conn_state.get("transport_provider") or "").strip(), conn_state
        assert conn_state.get("channel") is None, conn_state
        if expect_footer_visible:
            adapter_info = client.get_widget_info({"ui_id": "status.adapter"})
            assert adapter_info.get("visible") is True, adapter_info
            assert "No adapter" in str(adapter_info.get("text", "")), adapter_info

    try:
        # 1. Disconnected with unconfigured adapter: status.adapter shows "No adapter"
        #    and shell.btn.connect tooltip mentions "No adapter configured".
        _wait_until(
            lambda: bool(client.get_widget_info({"ui_id": "status.adapter"}).get("visible")),
            timeout=10.0,
            description="status.adapter visible when disconnected without adapter",
        )
        _assert_unconfigured_persisted_and_live()
        connect_tip = str(client.get_widget_info({"ui_id": "shell.btn.connect"}).get("tooltip", ""))
        assert "No adapter configured" in connect_tip, connect_tip

        # 2. Clicking status.adapter opens SettingsDialog directly on Connection section.
        client.click({"ui_id": "status.adapter"})
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.wait_for({"ui_id": "dialog.settings.provider", "visible_only": True})
        assert client.get_widget_info({"ui_id": "dialog.settings.provider"}).get("visible") is True
        client.click({"ui_id": "dialog.settings.cancel_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        # 3. Clicking shell.btn.connect shows setup toast and opens Settings -> Connection.
        client.click({"ui_id": "shell.btn.connect"})
        _wait_for_toast(client, "No vehicle adapter configured")
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.wait_for({"ui_id": "dialog.settings.provider", "visible_only": True})
        assert client.get_widget_info({"ui_id": "dialog.settings.provider"}).get("visible") is True
        client.click({"ui_id": "dialog.settings.cancel_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        # 4. ProtocolInfoDialog table reports "Not configured" for Transport adapter.
        client.click({"ui_id": "status.meta"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.protocol_info")
        client.wait_for({"ui_id": "dialog.protocol_info.table"})
        row_count = int(client.get_widget_info({"ui_id": "dialog.protocol_info.table"})["count"])
        proto_rows = {
            _table_cell_text(client, "dialog.protocol_info.table", row, 0): _table_cell_text(
                client, "dialog.protocol_info.table", row, 1
            )
            for row in range(row_count)
        }
        assert proto_rows.get("Transport adapter") == "Not configured", proto_rows
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # 5. Saving unrelated settings (Appearance) preserves unconfigured ("", "") adapter.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.click({"ui_id": "dialog.settings.fps_check"})
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_until(
            lambda: bool(_read_settings_json(session.settings_path).get("show_fps_overlay")),
            timeout=10.0,
            description="Appearance show_fps_overlay persisted",
        )
        _assert_unconfigured_persisted_and_live()

        # 6. Saving Telemetry settings (Demo on, then back to CAN) preserves ("", "") adapter.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        client.click({"ui_id": "dialog.settings.demo_check"})
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_until(
            lambda: (
                _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
                .get("connection", {})
                .get("mode")
                == "demo"
            ),
            timeout=10.0,
            description="dashboard connection reflects Demo mode after Telemetry apply",
        )
        _assert_unconfigured_persisted_and_live(expect_footer_visible=False)

        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        client.click({"ui_id": "dialog.settings.source_can_radio"})
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_until(
            lambda: (
                bool(
                    client.get_widget_info({"ui_id": "status.adapter", "visible_only": False}).get(
                        "visible"
                    )
                )
                and "No adapter"
                in str(
                    client.get_widget_info({"ui_id": "status.adapter", "visible_only": False}).get(
                        "text", ""
                    )
                )
            ),
            timeout=10.0,
            description="status.adapter restored to 'No adapter' after disabling Demo",
        )
        _assert_unconfigured_persisted_and_live()
    finally:
        if session.process.poll() is None:
            session.client.dismiss_all_dialogs()
    session.stop(graceful=True, force=True)

    # 7. Platform default transport/channel probe (source runs only).
    if studio_bin is not None:
        return
    probe_script = textwrap.dedent(
        """\
        import json
        from nulz.cli import default_transport_for_platform, parse_cli

        win_pair = list(default_transport_for_platform("win32"))
        linux_pair = list(default_transport_for_platform("linux"))
        darwin_pair = list(default_transport_for_platform("darwin"))
        win_plan = parse_cli(["--no-auto-connect", "--no-log-file"], platform="win32")
        linux_plan = parse_cli(["--no-auto-connect", "--no-log-file"], platform="linux")
        print(json.dumps({
            "win32": win_pair,
            "linux": linux_pair,
            "darwin": darwin_pair,
            "win_plan": [win_plan.transport, win_plan.channel],
            "linux_plan": [linux_plan.transport, linux_plan.channel],
        }))
        """
    )
    res = _run_studio_python_json(studio_dir, studio_python, probe_script)
    assert res["win32"] == ["", ""], res
    assert res["linux"] == ["python-can", "PCAN_USBBUS1"], res
    assert res["darwin"] == ["python-can", "PCAN_USBBUS1"], res
    assert res["win_plan"] == ["", ""], res
    assert res["linux_plan"] == ["python-can", "PCAN_USBBUS1"], res
