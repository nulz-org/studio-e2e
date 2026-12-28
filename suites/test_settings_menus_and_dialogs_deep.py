"""Deep E2E tests for SettingsDialog, menubar/shortcuts, dialogs, and corrupt/extra log formats."""

from __future__ import annotations

import json
import math
import time
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image

from lab.virtual_ecu import encode_dbc_telemetry_frame
from suites.test_recording_replay_and_formats import (
    _MLG_DATE,
    _MLG_F32,
    _MLG_FLOAT,
    _MLG_HEADER_SIZE,
    _MLG_U32,
    _TRC_DECODER_PLUGIN_ID,
    _dismiss_active_modal_if_any,
    _open_replay_via_ui,
    _pause_replay_via_ui,
    _wait_for_section,
    _wait_until,
    _write_mlvlg_v2,
    _write_pcan_trc_v1_1,
    _write_trc_decoder_plugin,
)
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_mcp_json
from suites.test_virtuals_events_and_presets import _create_tab, _list_widget_texts
from visual.scenes import VISUAL_SEEK_TIME_S, build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_PRESET_PLUGIN_ID = "nulz.e2e.preset_provider"
_PRESET_PLUGIN_SOURCE = '''"""Test-only preset provider plugin for PresetsDialog E2E checks."""

from __future__ import annotations

from typing import Any

from nulz_studio_sdk import (
    PluginManifest,
    PresetProvider,
    SessionPreset,
    neutral_default_workspace,
)


class _E2EPresetProvider(PresetProvider):
    provider_id = "e2e.preset_provider"
    display_name = "E2E Presets"
    default_preset_id = ""

    def presets(self) -> tuple[SessionPreset, ...]:
        return (
            SessionPreset(
                id="e2e-builtin-overview",
                name="E2E Overview",
                description="Built-in preset for E2E verification.",
                workspace=neutral_default_workspace(),
            ),
        )


class E2EPresetPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.preset_provider",
        name="E2E Preset Provider",
        version="0.1.0",
        api_version="1.0",
        description="Supplies a built-in session preset for E2E tests.",
        capabilities=("preset",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_preset(_E2EPresetProvider())


def create_plugin() -> E2EPresetPlugin:
    return E2EPresetPlugin()
'''


def _write_preset_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_preset_provider"
    pkg_dir = pack_dir / "e2e_preset_provider"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_PRESET_PLUGIN_ID}"\n'
        'name = "E2E Preset Provider"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_preset_provider:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["preset"]\n'
        'description = "Supplies a built-in session preset for E2E tests."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(_PRESET_PLUGIN_SOURCE, encoding="utf-8", newline="\n")
    return plugin_root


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


def _seek_paused(mcp: McpHttpClient, target_s: float) -> None:
    _parse_mcp_json(mcp.call_tool("control_replay", {"action": "seek", "position_s": target_s}))
    _wait_for_section(
        mcp,
        "replay",
        lambda r: (
            r.get("phase") == "paused" and abs(float(r.get("position_s", -1.0)) - target_s) <= 0.25
        ),
        f"seek to {target_s:.1f}s settled",
    )


def test_settings_dialog_appearance_recording_updates_advanced_and_restart(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    blocker_file = tmp_path / "not_a_directory.txt"
    blocker_file.write_text("file blocking mkdir", encoding="utf-8")
    err_lbl_loc = {"class_name": "QLabel", "properties": {"role": "error"}, "scope": "modal"}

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
            "auto_check_updates": True,
            "log_level": "info",
            "record_trc": False,
        },
    )
    client1 = session1.client
    try:
        # Live preview + Cancel rollback for theme and ui_scale.
        client1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.settings")
        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        assert client1.get_widget_info({"ui_id": "dialog.settings.dark_radio"})["checked"] is True
        client1.click({"ui_id": "dialog.settings.day_radio"})
        client1.wait_for_state(lambda s: s.get("theme") == "day", description="day preview")
        client1.select_combo({"ui_id": "dialog.settings.ui_scale"}, data=1.25)
        client1.process_events(rounds=3)
        client1.click({"ui_id": "dialog.settings.cancel_btn"})
        client1.wait_for_no_modal()
        client1.wait_for_state(lambda s: s.get("theme") == "dark", description="Cancel rollback")
        after_cancel = _read_settings_json(session1.settings_path)
        assert after_cancel.get("theme", "dark") == "dark"
        assert math.isclose(float(after_cancel.get("ui_scale", 1.0)), 1.0, abs_tol=1e-3)

        # Edit Appearance, Recording, Updates, and Advanced pages and Apply.
        client1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.settings")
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
        client1.wait_for_modal(ui_id="dialog.settings")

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
        client1.wait_for_no_modal()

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
        client2.wait_for_modal(ui_id="dialog.settings")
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
        client2.wait_for_modal(ui_id="dialog.settings")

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
        client2.dialog_action("reject")
        client2.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session2)


def test_settings_dialog_connection_providers_scan_and_partial_apply(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    err_lbl_loc = {"class_name": "QLabel", "properties": {"role": "error"}, "scope": "modal"}
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"show_fps_overlay": False},
    )
    client = session.client
    try:
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")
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
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        if client.get_widget_info({"ui_id": "dialog.settings.demo_check"})["checked"]:
            client.click({"ui_id": "dialog.settings.source_can_radio"})
        client.wait_for({"ui_id": "dialog.settings.demo_source"})
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Connection")
        client.set_text({"ui_id": "dialog.settings.channel"}, "")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.process_events(rounds=3)
        assert client.get_state()["active_modal"]["ui_id"] == "dialog.settings"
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
        assert client.get_state()["active_modal"]["ui_id"] == "dialog.settings"
        assert "bitrate" in str(client.get_widget_info(err_lbl_loc).get("text", "")).lower()
        client.click({"ui_id": "dialog.settings.cancel_btn"})
        client.wait_for_no_modal()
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
        client.wait_for_modal(ui_id="dialog.settings")
        client.select_combo({"ui_id": "dialog.settings.provider"}, data="serial-kline")
        client.set_text({"ui_id": "dialog.settings.channel"}, "COM99")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_no_modal()
        _wait_until(
            lambda: _get_action_state(client, "menu.conn.ack")["visible"] is False,
            description="conn.ack hidden on serial-kline",
        )

        # Back to python-can -> conn.ack visible and toggleable.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")
        client.select_combo({"ui_id": "dialog.settings.provider"}, data="python-can")
        client.set_text({"ui_id": "dialog.settings.channel"}, "PCAN_USBBUS1")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_no_modal()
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
        client.wait_for_modal(ui_id="dialog.settings")
        client.dialog_action("reject")
        client.wait_for_no_modal()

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
        # QMessageBox.about() is non-modal on macOS and modal on Linux/Windows.
        about_loc = {"class_name": "QMessageBox", "visible_only": True}
        client.wait_for(about_loc)
        about_labels = client.query({"class_name": "QLabel", "within": about_loc}).get(
            "matches", []
        )
        about_text = " ".join(str(m.get("text", "") or "") for m in about_labels)
        assert "nulz studio" in about_text.lower(), about_text
        if client.get_state().get("active_modal") is not None:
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

        _create_tab(client, "Temp Before Restore")
        client.trigger_action(ui_id="menu.file.restore_default", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client, "restore", required_buttons={"Cancel"})
        btn = "Yes" if "Yes" in _modal_button_labels(client) else "Discard Changes"
        client.dialog_action("button", button=btn)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: all(t.get("name") != "Temp Before Restore" for t in s.get("tabs", ())),
            description="restore_default cleared temporary tab",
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


def test_export_loop_mlg_trc_and_validation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    mlg_fields = (
        ("Date", "s", "Time", _MLG_U32, _MLG_DATE, 1.0, 0.0, 0),
        ("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),
        ("engine_rpm", "RPM", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 0),
        ("coolant_temp_c", "degC", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
    )
    mlg_rows = [
        (
            round(i * 0.1, 3),
            (1_767_225_600 + int(i * 0.1), round(i * 0.1, 3), 2500.0 + i * 25.0, 90.0),
        )
        for i in range(51)
    ]
    src_mlg = _write_mlvlg_v2(
        tmp_path / "source_5s.mlg",
        fields=mlg_fields,
        rows=mlg_rows,
        markers=((2.5, "In Range Mark"), (4.8, "Out Mark")),
    )
    out_mlg = tmp_path / "excerpt_out.mlg"

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=3000.0, coolant_c=91.0, throttle_pct=50.0, vbat_v=13.8
    )
    src_trc = _write_pcan_trc_v1_1(
        tmp_path / "source_5s.trc",
        [(round(i * 0.1, 3), can_id, payload) for i in range(51)],
    )
    out_trc = tmp_path / "excerpt_out.trc"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_TRC_DECODER_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_replay_via_ui(session, mcp, src_mlg, expected_kind="MLG")
        _pause_replay_via_ui(client, mcp)
        _seek_paused(mcp, 1.5)
        client.click({"ui_id": "replay.in"})
        _seek_paused(mcp, 4.0)
        client.click({"ui_id": "replay.out"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("loop_in_s") is not None and r.get("loop_out_s") is not None,
            "MLG loop set",
        )

        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        client.set_text({"ui_id": "dialog.export_loop.path"}, "")
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.process_events(rounds=2)
        assert (
            "destination file path"
            in str(
                client.get_widget_info({"ui_id": "dialog.export_loop.error"}).get("text", "")
            ).lower()
        )

        client.click({"ui_id": "dialog.export_loop.mlg_radio"})
        client.set_text({"ui_id": "dialog.export_loop.path"}, str(out_mlg))
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.wait_for_no_modal()
        _wait_until(
            lambda: out_mlg.is_file() and out_mlg.stat().st_size > _MLG_HEADER_SIZE,
            description="MLG excerpt written",
        )

        reloaded_mlg = _open_replay_via_ui(session, mcp, out_mlg, expected_kind="MLG")
        assert 2.0 <= float(reloaded_mlg["duration_s"]) <= 2.7
        mlg_events = _parse_mcp_json(mcp.call_tool("list_events")).get("events", [])
        in_range = [e for e in mlg_events if e.get("label") == "In Range Mark"]
        assert in_range and 0.5 <= float(in_range[0]["time_s"]) <= 1.5
        assert all(e.get("label") != "Out Mark" for e in mlg_events)

        _open_replay_via_ui(session, mcp, src_trc, expected_kind="TRC")
        _pause_replay_via_ui(client, mcp)
        _seek_paused(mcp, 1.0)
        client.click({"ui_id": "replay.in"})
        _seek_paused(mcp, 3.5)
        client.click({"ui_id": "replay.out"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("loop_in_s") is not None and r.get("loop_out_s") is not None,
            "TRC loop set",
        )
        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        client.click({"ui_id": "dialog.export_loop.trc_radio"})
        client.set_text({"ui_id": "dialog.export_loop.path"}, str(out_trc))
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.wait_for_no_modal()
        _wait_until(
            lambda: out_trc.is_file() and out_trc.stat().st_size > 100,
            description="TRC excerpt written",
        )

        reloaded_trc = _open_replay_via_ui(session, mcp, out_trc, expected_kind="TRC")
        assert 2.0 <= float(reloaded_trc["duration_s"]) <= 2.7
        _pause_replay_via_ui(client, mcp)
        snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(snap["values"]["engine_rpm"]) == pytest.approx(3000.0, abs=1.0)
    finally:
        _dismiss_active_modal_if_any(session)


def test_events_presets_virtuals_and_protocol_info_deep(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "deep_dialogs.csv")
    bad_json = tmp_path / "invalid_session.json"
    bad_json.write_text("{not valid json", encoding="utf-8")

    preset_root = _write_preset_plugin(tmp_path / "preset_plugins")
    session = studio_launcher(
        demo=True,
        extra_plugin_dirs=(preset_root,),
        extra_enabled_plugins=(_PRESET_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # ProtocolInfoDialog -> Connection Settings... opens SettingsDialog on Connection page.
        client.trigger_action(ui_id="menu.tools.protocol", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.protocol_info")
        client.click({"ui_id": "dialog.protocol_info.settings_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")
        client.wait_for({"ui_id": "dialog.settings.provider", "visible_only": True})
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # EventsDialog in live mode without replay: seek_btn disabled.
        client.trigger_action(ui_id="menu.rec.events", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        assert client.get_widget_info({"ui_id": "dialog.events.seek_btn"})["enabled"] is False
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # PresetsDialog: built-in disables rename/delete, overwrite confirm, invalid JSON import.
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains="[Built-in]")
        assert client.get_widget_info({"ui_id": "dialog.presets.rename_btn"})["enabled"] is False
        assert client.get_widget_info({"ui_id": "dialog.presets.delete_btn"})["enabled"] is False

        for name in ("Preset A", "Preset B"):
            client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QInputDialog")
            client.type_text(
                name, locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True
            )
            client.dialog_action("accept")
            client.wait_for_modal(ui_id="dialog.presets")

        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains="Preset B")
        client.click({"ui_id": "dialog.presets.rename_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "Preset A", locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True
        )
        client.dialog_action("accept", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client, "already exists", required_buttons={"Yes", "No"})
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.presets")
        names_after = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert sum(1 for n in names_after if "Preset A" in n) == 1
        assert all("Preset B" not in n for n in names_after)

        client.click({"ui_id": "dialog.presets.import_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=bad_json, accept=True)
        client.wait_for_modal(ui_id="dialog.presets")
        assert (
            "invalid session json"
            in str(
                client.get_widget_info({"ui_id": "dialog.presets.error"}).get("text", "")
            ).lower()
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(replay_csv),
                    "paused": True,
                    "seek_s": VISUAL_SEEK_TIME_S,
                },
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "replay active")
        _parse_mcp_json(
            mcp.call_tool("manage_markers", {"action": "add", "time_s": 5.0, "label": "Dbl Seek"})
        )

        # EventsDialog: non-manual rename_btn disabled when present; double-click row seeks.
        client.trigger_action(ui_id="menu.rec.events", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        all_rows = int(client.get_widget_info({"ui_id": "dialog.events.table"})["count"])
        for row_idx in range(all_rows):
            if _table_cell_text(client, "dialog.events.table", row_idx, 1) != "Manual":
                client.select_list_item({"ui_id": "dialog.events.table"}, row=row_idx)
                assert (
                    client.get_widget_info({"ui_id": "dialog.events.rename_btn"})["enabled"]
                    is False
                )
                break
        client.select_combo({"ui_id": "dialog.events.filter"}, text="Manual")
        client.select_list_item(
            {"ui_id": "dialog.events.table"}, text="Dbl Seek", column=2, double_click=True
        )
        client.wait_for_no_modal()
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", -1.0)) - 5.0) <= 0.4,
            "double-click event row sought to 5.0s",
        )

        # VirtualsDialog: chained virtual, cycle detection, digits_spin preview, save empty.
        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        client.click({"ui_id": "dialog.virtuals.add_btn"})
        client.set_text({"ui_id": "dialog.virtuals.name"}, "Chain A")
        client.set_text({"ui_id": "dialog.virtuals.alias"}, "chain_a")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "rpm / 1000")
        _set_spin_value(client, {"ui_id": "dialog.virtuals"}, "QSpinBox", 0, "0")
        prev0 = str(client.get_widget_info({"ui_id": "dialog.virtuals.preview"}).get("text", ""))
        assert "." not in prev0.split("(", maxsplit=1)[0]
        _set_spin_value(client, {"ui_id": "dialog.virtuals"}, "QSpinBox", 0, "3")
        prev3 = str(client.get_widget_info({"ui_id": "dialog.virtuals.preview"}).get("text", ""))
        assert "." in prev3.split("(", maxsplit=1)[0]

        client.click({"ui_id": "dialog.virtuals.add_btn"})
        client.set_text({"ui_id": "dialog.virtuals.name"}, "Chain B")
        client.set_text({"ui_id": "dialog.virtuals.alias"}, "chain_b")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "chain_a * 2")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Valid formula"),
            description="chained virtual formula accepted",
        )
        client.select_list_item({"ui_id": "dialog.virtuals.list"}, text_contains="Chain A")
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "chain_b + 1")
        _wait_until(
            lambda: (
                "circular"
                in str(
                    client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
                ).lower()
            ),
            description="circular dependency detected",
        )
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "rpm / 1000")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Valid formula"),
            description="chain_a restored",
        )
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()

        snap = _parse_mcp_json(
            mcp.call_tool("get_live_snapshot", {"channels": ["fx:chain_a", "fx:chain_b"]})
        )
        assert float(snap["values"]["fx:chain_b"]) == pytest.approx(
            float(snap["values"]["fx:chain_a"]) * 2.0, abs=0.05
        )

        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        for _ in range(2):
            client.click({"ui_id": "dialog.virtuals.del_btn"})
            client.process_events(rounds=1)
        assert int(client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]) == 0
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()
        _wait_for_toast(client, "Updated virtual parameters (0)")
        assert _parse_mcp_json(mcp.call_tool("list_virtuals")).get("count") == 0
    finally:
        _dismiss_active_modal_if_any(session)


def test_corrupt_logs_recovery_candump_and_tsv(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    good_csv = build_deterministic_replay_csv(tmp_path / "valid_recovery.csv")

    bad_magic_mlg = tmp_path / "bad_magic.mlg"
    bad_magic_mlg.write_bytes(b"NOTMLG" + b"\x00" * 64)
    fields = (("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),)
    valid_bytes = _write_mlvlg_v2(
        tmp_path / "temp_valid.mlg", fields=fields, rows=[(0.0, (0.0,)), (0.1, (0.1,))]
    ).read_bytes()
    truncated_mlg = tmp_path / "truncated.mlg"
    truncated_mlg.write_bytes(valid_bytes[:-3])
    bad_crc_mlg = tmp_path / "bad_crc.mlg"
    crc_mut = bytearray(valid_bytes)
    crc_mut[-1] ^= 0xFF
    bad_crc_mlg.write_bytes(bytes(crc_mut))

    bad_trc = tmp_path / "bad_version.trc"
    bad_trc.write_text(";$FILEVERSION=2.0\n", encoding="ascii")
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("", encoding="utf-8")
    bad_csv = tmp_path / "garbage.csv"
    bad_csv.write_text("col_a,col_b\nfoo,bar\n", encoding="utf-8")

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=2800.0, coolant_c=89.0, throttle_pct=40.0, vbat_v=13.9
    )
    tail_trc = _write_pcan_trc_v1_1(
        tmp_path / "incomplete_tail.trc",
        [(round(i * 0.1, 3), can_id, payload) for i in range(10)],
    )
    with tail_trc.open("a", encoding="ascii") as fh:
        fh.write("      11) 1000.000000 Rx 0200 8 00 11")

    candump_log = tmp_path / "sample_candump.log"
    candump_hex = payload.hex().upper()
    candump_log.write_text(
        "\n".join(
            f"({1_767_225_600.0 + i * 0.1:.6f}) vcan0 {can_id:03X}#{candump_hex}" for i in range(25)
        )
        + "\n",
        encoding="ascii",
        newline="\n",
    )
    tsv_path = tmp_path / "sample_replay.tsv"
    tsv_path.write_text(
        "\n".join(
            [
                "time_s\tengine_rpm\tcoolant_temp_c\tthrottle_pct",
                *[f"{i * 0.1:.2f}\t{2100 + i * 10}\t92.5\t35.0" for i in range(20)],
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_TRC_DECODER_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        for bad_file in (bad_magic_mlg, truncated_mlg, bad_crc_mlg, bad_trc, empty_csv, bad_csv):
            client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=bad_file, accept=True)
            client.wait_for_no_modal()
            _wait_for_toast(client, "replay failed")
            _wait_for_section(
                mcp,
                "replay",
                lambda r: r.get("active") is False and r.get("loading") is not True,
                f"recovery after {bad_file.name}",
            )

        _open_replay_via_ui(session, mcp, good_csv, expected_kind="CSV")
        tail_state = _open_replay_via_ui(session, mcp, tail_trc, expected_kind="TRC")
        assert float(tail_state["duration_s"]) == pytest.approx(0.9, abs=0.1)

        cd_state = _open_replay_via_ui(session, mcp, candump_log, expected_kind="candump")
        assert float(cd_state["duration_s"]) == pytest.approx(2.4, abs=0.1)
        _pause_replay_via_ui(client, mcp)
        cd_snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(cd_snap["values"]["engine_rpm"]) == pytest.approx(2800.0, abs=1.0)

        tsv_state = _open_replay_via_ui(session, mcp, tsv_path, expected_kind="CSV")
        assert float(tsv_state["duration_s"]) == pytest.approx(1.9, abs=0.1)
        _pause_replay_via_ui(client, mcp)
        tsv_snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": ["engine_rpm"]}))
        assert float(tsv_snap["values"]["engine_rpm"]) >= 2100.0

        # Live .tsv recording via menu.rec.csv selecting TSV filter in QFileDialog.
        client.trigger_action(ui_id="menu.rec.replay")
        client.trigger_action(ui_id="menu.conn.demo")
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") == "demo", "demo active")
        tsv_rec_path = session.logs_dir / "live_capture.tsv"
        client.trigger_action(ui_id="menu.rec.csv", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.select_combo(
            {"object_name": "fileTypeCombo", "scope": "modal"}, text="TSV Logs (*.tsv)"
        )
        client.dialog_action("set_file", file_path=tsv_rec_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is True, "TSV rec started")
        time.sleep(0.5)
        client.trigger_action(ui_id="menu.rec.toggle")
        _wait_for_section(
            mcp, "recording", lambda r: r.get("recording") is False, "TSV rec stopped"
        )
        assert tsv_rec_path.is_file()
        assert "\t" in tsv_rec_path.read_text(encoding="utf-8").splitlines()[0]
    finally:
        _dismiss_active_modal_if_any(session)
