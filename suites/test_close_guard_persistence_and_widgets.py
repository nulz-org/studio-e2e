"""E2E tests for close guards, workspace/unit persistence, and interactive QPainter widgets."""

from __future__ import annotations

import base64
import json
import math
import struct
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    SYNTH_ROM_SIZE,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from visual.comparator import analyze_render_sanity
from visual.scenes import VISUAL_SEEK_TIME_S, build_deterministic_replay_csv, build_visual_workspace

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_REPLAY_SEEK_TOLERANCE_S = 0.15


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _wait_for_toast(session: StudioSession, substring: str, *, timeout: float = 10.0) -> None:
    session.client.wait_for_state(
        lambda s: any(substring in str(t.get("text", "")) for t in s.get("toasts", ())),
        timeout=timeout,
        description=f"toast containing {substring!r}",
    )


def _open_file_via_menu(
    session: StudioSession,
    menu_ui_id: str,
    file_path: Path,
    *,
    toast_substring: str | None = None,
) -> None:
    client = session.client
    client.trigger_action(ui_id=menu_ui_id, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_no_modal()
    if toast_substring is not None:
        _wait_for_toast(session, toast_substring)


def _modal_button_labels(client: BridgeClient) -> set[str]:
    info = client.dialog_action("info")
    buttons = info.get("buttons")
    assert isinstance(buttons, list)
    return {
        str(btn.get("text", "")).replace("&", "").strip()
        for btn in buttons
        if isinstance(btn, dict)
    }


def _assert_message_box(
    client: BridgeClient,
    modal: dict[str, Any],
    expected_title: str,
    *,
    text_contains: str | None = None,
) -> None:
    """Verify QMessageBox identity across OSes (Qt leaves windowTitle empty on macOS per HIG)."""
    title = str(modal.get("title", ""))
    if sys.platform == "darwin":
        assert title in {"", expected_title}
    else:
        assert title == expected_title
    if text_contains is not None:
        info = client.dialog_action("info")
        combined = " ".join(
            str(info.get(key, "") or "") for key in ("title", "text", "informative_text")
        )
        if text_contains.lower() not in combined.lower():
            labels = client.query({"class_name": "QLabel", "scope": "modal"}).get("matches", [])
            label_text = " ".join(
                str(match.get("text", "") or "") for match in labels if isinstance(match, dict)
            )
            combined = f"{combined} {label_text}"
        assert text_contains.lower() in combined.lower(), (
            f"Expected {text_contains!r} in QMessageBox text, got {combined!r}"
        )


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


def _get_action_checked(client: BridgeClient, ui_id: str) -> bool:
    tree = client.dump_tree(include_actions=True)
    action = _find_action_in_tree(tree, ui_id)
    assert action is not None, f"Action {ui_id!r} not found in dump_tree(include_actions=True)"
    return bool(action.get("checked"))


def _read_settings_json(settings_path: Path) -> dict[str, Any]:
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _workspace_tab_names(settings_doc: dict[str, Any]) -> set[str]:
    workspace = settings_doc.get("workspace")
    if not isinstance(workspace, dict):
        return set()
    tabs = workspace.get("tabs")
    if not isinstance(tabs, list):
        return set()
    return {str(tab.get("name", "")) for tab in tabs if isinstance(tab, dict)}


def _create_tab(client: BridgeClient, name: str) -> str:
    before_ids = {str(tab["id"]) for tab in client.get_state().get("tabs", ())}
    client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QInputDialog")
    client.type_text(
        name,
        locator={"class_name": "QLineEdit", "scope": "modal"},
        clear=True,
    )
    client.dialog_action("accept")
    client.wait_for_no_modal()
    after = client.wait_for_state(
        lambda s: any(str(tab.get("id")) not in before_ids for tab in s.get("tabs", ())),
        description=f"new tab {name!r} created",
    )
    new_tab = next(tab for tab in after["tabs"] if str(tab["id"]) not in before_ids)
    assert new_tab["name"] == name
    return str(new_tab["id"])


def _select_tab_by_name(client: BridgeClient, name: str) -> str:
    state = client.get_state()
    tabs = list(state.get("tabs", ()))
    idx, tab = next((i, t) for i, t in enumerate(tabs) if t.get("name") == name)
    tab_id = str(tab["id"])
    if state.get("active_tab_id") != tab_id:
        client.click_tab({"ui_id": "tabs.qtabbar"}, index=idx)
        client.wait_for_state(
            lambda s: s.get("active_tab_id") == tab_id,
            description=f"active tab switched to {name!r}",
        )
    return tab_id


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


def _open_settings_unit_system(client: BridgeClient, target_unit: str) -> str:
    client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.settings")
    client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
    unit_combo_loc = {"ui_id": "dialog.settings.unit_system"}
    client.wait_for(unit_combo_loc)
    before_text = str(client.get_widget_info(unit_combo_loc).get("current_text", ""))
    client.select_combo(unit_combo_loc, data=target_unit)
    client.click({"ui_id": "dialog.settings.apply_btn"})
    client.wait_for_no_modal()
    return before_text


def _add_widget_via_editor(
    client: BridgeClient,
    *,
    type_label: str,
    title: str,
    channels: Sequence[str] = (),
    configure: Callable[[BridgeClient], object] | None = None,
) -> str:
    before_ids = set(client.get_state().get("widget_ids", ()))
    client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.widget_editor")

    client.select_combo({"ui_id": "dialog.widget_editor.type"}, text=type_label)
    client.set_text({"ui_id": "dialog.widget_editor.title"}, title)
    client.process_events(rounds=2)

    selected_loc = {"ui_id": "dialog.widget_editor.selected_list"}
    avail_loc = {"ui_id": "dialog.widget_editor.avail_list"}
    for channel_key in channels:
        before_count = int(client.get_widget_info(selected_loc).get("count") or 0)
        client.set_text({"ui_id": "dialog.widget_editor.search"}, channel_key)
        _wait_until(
            lambda: int(client.get_widget_info(avail_loc).get("count") or 0) >= 1,
            description=f"channel {channel_key!r} appears in avail_list",
        )
        client.select_list_item(avail_loc, row=0, double_click=True)
        _wait_until(
            lambda prev=before_count: (
                int(client.get_widget_info(selected_loc).get("count") or 0) == prev + 1
            ),
            description=f"channel {channel_key!r} added to selected_list",
        )

    if configure is not None:
        configure(client)

    client.click({"ui_id": "dialog.widget_editor.save_btn"})
    client.wait_for_no_modal()
    after_state = client.wait_for_state(
        lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
        description=f"widget {title!r} ({type_label}) created",
    )
    new_id = next(iter(set(after_state["widget_ids"]) - before_ids))
    client.wait_for({"ui_id": f"card.{new_id}"})
    # Compact cards (instrument/Number, scale/Scale) uppercase their title in WidgetCardBase.
    expected_title = title.upper() if type_label in {"Number", "Scale"} else title
    assert client.get_widget_info({"ui_id": f"card.{new_id}.title"}).get("text") == expected_title
    return str(new_id)


def _assert_widget_rendered_non_uniform(client: BridgeClient, widget_id: str) -> None:
    card_loc = {"ui_id": f"card.{widget_id}"}
    info = client.get_widget_info(card_loc)
    geom = info.get("geometry")
    assert isinstance(geom, dict)
    assert int(geom.get("w", 0)) > 0
    assert int(geom.get("h", 0)) > 0

    shot = client.screenshot(locator=card_loc)
    assert int(shot.get("width", 0)) > 0
    assert int(shot.get("height", 0)) > 0
    encoded = shot.get("png_b64") or shot.get("data_b64")
    assert isinstance(encoded, str) and encoded, f"Missing PNG bytes for card.{widget_id}"
    stats = analyze_render_sanity(base64.b64decode(encoded))
    assert stats.width > 0
    assert stats.height > 0
    assert stats.unique_colors > 16, f"Widget card.{widget_id} looks uniform: {stats!r}"
    assert stats.non_uniform is True, f"Widget card.{widget_id} failed non-uniform check: {stats!r}"


def _open_and_dirty_synthetic_rom(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    edited_val: float,
) -> tuple[StudioSession, Any, Path]:
    rom_path = tmp_path / "synth_8k.bin"
    rom_path.write_bytes(build_synthetic_rom_image())
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    _open_file_via_menu(
        session,
        "menu.rom.open",
        rom_path,
        toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
    )
    info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info["loaded"] is True
    assert info["xmlid"] == SYNTH_ROM_ID
    rev_before = int(info["revision"])

    initial_tbl = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
    assert math.isclose(float(initial_tbl["values"][0][0]), 14.7, abs_tol=1e-4)

    _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": "fuel_main",
                "op": "set_cells",
                "expected_revision": rev_before,
                "rationale": "E2E close-guard dirty ROM test",
                "updates": [{"row": 0, "col": 0, "value": edited_val}],
            },
        )
    )
    dirty_info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert dirty_info["is_dirty"] is True
    return session, mcp, rom_path


def test_close_guard_dirty_workspace_cancel_and_discard(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True)
    client = session.client

    try:
        _create_tab(client, "Dirty Close Tab")

        client.close_window(force=False, async_dispatch=True)
        modal = client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(client, modal, "Unsaved Session Changes", text_contains="unsaved")
        buttons = _modal_button_labels(client)
        assert {"Save as New...", "Discard Changes", "Cancel"} <= buttons

        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()
        assert session.process.poll() is None
        assert client.ping().get("pong") is True
        assert any(
            tab.get("name") == "Dirty Close Tab" for tab in client.get_state().get("tabs", ())
        )

        client.close_window(force=False, async_dispatch=True)
        modal_again = client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(client, modal_again, "Unsaved Session Changes", text_contains="unsaved")

        client.dialog_action("button", button="Discard Changes", async_dispatch=True)
        exit_code = session.process.wait(timeout=session.config.shutdown_timeout)
        assert exit_code == 0

        persisted = _read_settings_json(session.settings_path)
        assert "Dirty Close Tab" not in _workspace_tab_names(persisted)
    finally:
        _dismiss_active_modal_if_any(session)


def test_close_guard_dirty_rom_cancel_and_discard(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    original_bytes = build_synthetic_rom_image()
    session, mcp, rom_path = _open_and_dirty_synthetic_rom(
        studio_launcher,
        tmp_path,
        edited_val=13.25,
    )
    client = session.client

    try:
        client.close_window(force=False, async_dispatch=True)
        modal = client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(client, modal, "Unsaved ROM Changes", text_contains="unsaved")
        buttons = _modal_button_labels(client)
        assert {"Save", "Discard", "Cancel"} <= buttons

        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()
        assert session.process.poll() is None
        assert client.ping().get("pong") is True
        assert _parse_mcp_json(mcp.call_tool("get_rom_info"))["is_dirty"] is True

        client.close_window(force=False, async_dispatch=True)
        modal_again = client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(client, modal_again, "Unsaved ROM Changes", text_contains="unsaved")

        client.dialog_action("button", button="Discard", async_dispatch=True)
        exit_code = session.process.wait(timeout=session.config.shutdown_timeout)
        assert exit_code == 0
        assert rom_path.read_bytes() == original_bytes
    finally:
        _dismiss_active_modal_if_any(session)


def test_close_guard_dirty_rom_save_persists_changes(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    edited_val = 13.5
    session, _mcp, rom_path = _open_and_dirty_synthetic_rom(
        studio_launcher,
        tmp_path,
        edited_val=edited_val,
    )
    client = session.client

    try:
        client.close_window(force=False, async_dispatch=True)
        modal = client.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(client, modal, "Unsaved ROM Changes", text_contains="unsaved")
        assert "Save" in _modal_button_labels(client)

        client.dialog_action("button", button="Save", async_dispatch=True)
        exit_code = session.process.wait(timeout=session.config.shutdown_timeout)
        assert exit_code == 0

        saved_bytes = rom_path.read_bytes()
        assert len(saved_bytes) == SYNTH_ROM_SIZE
        expected_cell = struct.pack(">H", round(edited_val * 100))
        assert saved_bytes[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] == expected_cell
        assert saved_bytes[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] == expected_cell

        stored_sum16 = int.from_bytes(
            saved_bytes[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
            "big",
        )
        computed_sum16 = compute_sum16_be(saved_bytes, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
        assert stored_sum16 == computed_sum16
    finally:
        _dismiss_active_modal_if_any(session)


def test_workspace_file_unit_system_and_cold_restart_persistence(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "persist_replay.csv")
    saved_ws_path = tmp_path / "saved_ws.json"

    session1 = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": build_visual_workspace()},
    )
    client1 = session1.client
    try:
        client1.set_window_size(1440, 900, x=0, y=0)
        mcp1 = session1.mcp_http()
        mcp1.initialize()
        _parse_mcp_json(
            mcp1.call_tool(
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
        _wait_for_paused_replay(mcp1, target_s=VISUAL_SEEK_TIME_S)

        dyno_summary_loc = {
            "class_name": "QLabel",
            "within": {"ui_id": "card.vis-dyno.body"},
        }
        _wait_until(
            lambda: (
                "kW" in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Nm" in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno summary shows metric kW and Nm units",
        )

        _create_tab(client1, "Persist Tab")
        _add_widget_via_editor(
            client1,
            type_label="Note",
            title="Persist Note",
            configure=lambda c: c.type_text(
                "Cold restart note content",
                locator={"class_name": "QPlainTextEdit", "scope": "modal"},
                clear=True,
            ),
        )

        client1.trigger_action(ui_id="menu.file.save_session_as", async_dispatch=True)
        client1.wait_for_modal(class_name="QInputDialog")
        client1.type_text(
            "E2E Persist Session",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client1.dialog_action("accept")
        client1.wait_for_no_modal()
        _wait_for_toast(session1, "Saved session")

        client1.trigger_action(ui_id="menu.file.export_session", async_dispatch=True)
        client1.wait_for_modal(class_name="QFileDialog")
        client1.dialog_action("set_file", file_path=saved_ws_path, accept=True)
        client1.wait_for_no_modal()
        _wait_until(saved_ws_path.is_file, description="saved_ws.json written to disk")

        exported_ws = json.loads(saved_ws_path.read_text(encoding="utf-8"))
        assert any(tab.get("name") == "Persist Tab" for tab in exported_ws.get("tabs", ()))

        before_unit_text = _open_settings_unit_system(client1, "imperial")
        assert "Metric" in before_unit_text

        _wait_until(
            lambda: _read_settings_json(session1.settings_path).get("unit_system") == "imperial",
            description="unit_system=imperial written to settings.json",
        )
        assert _get_action_checked(client1, "menu.view.units.imperial") is True
        assert _get_action_checked(client1, "menu.view.units.metric") is False

        _select_tab_by_name(client1, "Visual Baseline")
        _wait_until(
            lambda: (
                "hp" in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
                and "lb-ft" in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
                and "kW" not in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Nm" not in str(client1.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno summary switched to imperial hp and lb-ft",
        )

        exit_code1 = session1.stop(graceful=True, force=False)
        assert exit_code1 == 0
    finally:
        _dismiss_active_modal_if_any(session1)

    persisted_settings = _read_settings_json(session1.settings_path)
    assert persisted_settings.get("unit_system") == "imperial"
    assert persisted_settings.get("active_preset_name") == "E2E Persist Session"
    assert "Persist Tab" in _workspace_tab_names(persisted_settings)

    restart_case_dir = tmp_path / "case_restart"
    restart_overrides = json.loads(json.dumps(persisted_settings))
    restart_overrides["logs_dir"] = str(restart_case_dir / "logs")
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_case_dir,
        demo=False,
        no_auto_connect=True,
        settings_overrides=restart_overrides,
    )
    client2 = session2.client
    try:
        assert _read_settings_json(session2.settings_path).get("unit_system") == "imperial"
        assert _get_action_checked(client2, "menu.view.units.imperial") is True
        assert _get_action_checked(client2, "menu.view.units.metric") is False

        _select_tab_by_name(client2, "Persist Tab")
        note_ids = client2.get_state().get("widget_ids", [])
        assert len(note_ids) == 1
        assert client2.get_widget_info({"ui_id": f"card.{note_ids[0]}.title"}).get("text") == (
            "Persist Note"
        )

        after_unit_text = _open_settings_unit_system(client2, "metric")
        assert "Imperial" in after_unit_text
        _wait_until(
            lambda: _read_settings_json(session2.settings_path).get("unit_system") == "metric",
            description="unit_system restored to metric in settings.json",
        )
        assert _get_action_checked(client2, "menu.view.units.metric") is True
        assert _get_action_checked(client2, "menu.view.units.imperial") is False

        exit_code2 = session2.stop(graceful=True, force=False)
        assert exit_code2 == 0
    finally:
        _dismiss_active_modal_if_any(session2)

    session3 = studio_launcher(demo=True)
    client3 = session3.client
    try:
        assert all(tab.get("name") != "Persist Tab" for tab in client3.get_state().get("tabs", ()))
        client3.trigger_action(ui_id="menu.file.import_session", async_dispatch=True)
        client3.wait_for_modal(class_name="QFileDialog")
        client3.dialog_action("set_file", file_path=saved_ws_path, accept=True)
        confirm = client3.wait_for_modal(class_name="QMessageBox")
        _assert_message_box(
            client3,
            confirm,
            "Import Session",
            text_contains="replace the current workspace",
        )
        client3.dialog_action("button", button="Yes")
        client3.wait_for_no_modal()

        client3.wait_for_state(
            lambda s: any(tab.get("name") == "Persist Tab" for tab in s.get("tabs", ())),
            description="imported Persist Tab appears in workspace",
        )
        _select_tab_by_name(client3, "Persist Tab")
        imported_ids = client3.get_state().get("widget_ids", [])
        assert len(imported_ids) == 1
        assert client3.get_widget_info({"ui_id": f"card.{imported_ids[0]}.title"}).get("text") == (
            "Persist Note"
        )

        exit_code3 = session3.stop(graceful=True, force=False)
        assert exit_code3 == 0
    finally:
        _dismiss_active_modal_if_any(session3)


def test_interactive_qpainter_widgets_editor_and_card_controls(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "wot_pull.csv")
    empty_ws = {
        "version": 1,
        "active": "tab-widgets",
        "tabs": [{"id": "tab-widgets", "name": "Widgets E2E", "widgets": []}],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": empty_ws},
    )
    client = session.client
    try:
        client.set_window_size(1440, 900, x=0, y=0)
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

        num_id = _add_widget_via_editor(
            client,
            type_label="Number",
            title="E2E Number",
            channels=("engine_rpm",),
        )
        scale_id = _add_widget_via_editor(
            client,
            type_label="Scale",
            title="E2E Scale",
            channels=("throttle_pct",),
        )
        plot_id = _add_widget_via_editor(
            client,
            type_label="Time plot",
            title="E2E Plot",
            channels=("engine_rpm", "throttle_pct"),
            configure=lambda c: c.click(
                {"class_name": "QPushButton", "text": "1 Pane", "scope": "modal"}
            ),
        )
        bars_id = _add_widget_via_editor(
            client,
            type_label="Combined bars",
            title="E2E Bars",
            channels=("stft_pct", "ltft_pct", "battery_v"),
        )
        table_id = _add_widget_via_editor(
            client,
            type_label="Channel table",
            title="E2E Table",
            channels=("engine_rpm", "vehicle_speed_kmh", "afr", "coolant_temp_c"),
        )
        dyno_id = _add_widget_via_editor(
            client,
            type_label="Road Dyno",
            title="E2E Dyno",
        )
        timers_id = _add_widget_via_editor(
            client,
            type_label="Accel timers",
            title="E2E Timers",
            configure=lambda c: c.click(
                {"class_name": "QPushButton", "text": "+ 60-120", "scope": "modal"}
            ),
        )
        note_id = _add_widget_via_editor(
            client,
            type_label="Note",
            title="E2E Note",
            configure=lambda c: c.type_text(
                "Initial editor note",
                locator={"class_name": "QPlainTextEdit", "scope": "modal"},
                clear=True,
            ),
        )

        client.process_events(rounds=4, delay_ms=500)

        for wid in (num_id, scale_id, plot_id, bars_id, table_id, dyno_id, timers_id, note_id):
            _assert_widget_rendered_non_uniform(client, wid)

        # Note inline editor interaction and persistence into workspace spec.
        note_view_loc = {
            "object_name": "NoteMarkdownView",
            "within": {"ui_id": f"card.{note_id}.body"},
        }
        note_editor_loc = {
            "object_name": "NoteMarkdownEditor",
            "within": {"ui_id": f"card.{note_id}.body"},
        }
        client.double_click(note_view_loc)
        client.wait_for(note_editor_loc)
        client.type_text(
            "# Pull Notes\nBoost steady at 1.2 bar",
            locator=note_editor_loc,
            clear=True,
        )
        client.key_press("escape", locator=note_editor_loc)
        client.wait_for(note_view_loc)
        note_text = str(client.get_widget_info(note_view_loc).get("text", ""))
        assert "Pull Notes" in note_text
        assert "Boost steady at 1.2 bar" in note_text

        ws_payload = _parse_mcp_json(mcp.call_tool("get_workspace"))
        ws_widgets = ws_payload["workspace"]["tabs"][0]["widgets"]
        note_spec = next(w for w in ws_widgets if w["id"] == note_id)
        assert "Pull Notes" in str(note_spec["options"].get("markdown", ""))
        assert "Boost steady at 1.2 bar" in str(note_spec["options"].get("markdown", ""))

        # Accel timers card speed readout, custom preset row, and Reset button.
        timers_speed_loc = {
            "class_name": "QLabel",
            "text_contains": "VEHICLE SPEED",
            "within": {"ui_id": f"card.{timers_id}.body"},
        }
        _wait_until(
            lambda: "km/h" in str(client.get_widget_info(timers_speed_loc).get("text", "")),
            description="accel timers displays speed readout in km/h",
        )
        client.wait_for(
            {
                "class_name": "QLabel",
                "text_contains": "60-120 km/h",
                "within": {"ui_id": f"card.{timers_id}.body"},
            }
        )
        client.click(
            {
                "class_name": "QPushButton",
                "text": "Reset",
                "within": {"ui_id": f"card.{timers_id}.body"},
            }
        )
        client.process_events(rounds=2)
        _parse_mcp_json(mcp.call_tool("get_acceleration_runs"))

        # Time plot hover, drag, and click-to-seek interactions.
        plot_canvas_loc = {
            "class_name": "_TimePlotCanvas",
            "within": {"ui_id": f"card.{plot_id}.body"},
        }
        plot_geom = client.get_widget_info(plot_canvas_loc)["geometry"]
        pw = int(plot_geom["w"])
        ph = int(plot_geom["h"])
        assert pw > 120 and ph > 80

        replay_before = _parse_mcp_json(
            mcp.call_tool("get_dashboard_state", {"section": "replay"})
        )["replay"]
        before_pos = float(replay_before["position_s"])

        client.hover(plot_canvas_loc, pos=(pw // 2, ph // 2))
        client.process_events(rounds=2)
        client.mouse_drag(
            plot_canvas_loc,
            source_pos=(pw // 3, ph // 2),
            dx=max(20, pw // 4),
            dy=0,
            steps=6,
        )
        client.process_events(rounds=2)
        client.leave(plot_canvas_loc)
        client.click(plot_canvas_loc, pos=(max(80, int(pw * 0.30)), ph // 2))

        _wait_until(
            lambda: (
                abs(
                    float(
                        _parse_mcp_json(
                            mcp.call_tool("get_dashboard_state", {"section": "replay"})
                        )["replay"]["position_s"]
                    )
                    - before_pos
                )
                > 0.5
            ),
            description="clicking time plot seeks replay cursor",
        )
        _assert_widget_rendered_non_uniform(client, plot_id)

        # Road Dyno WOT pull computation, baseline Pin/Clear, and preset switch.
        dyno_summary_loc = {
            "class_name": "QLabel",
            "within": {"ui_id": f"card.{dyno_id}.body"},
        }
        _wait_until(
            lambda: (
                "kW" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Nm" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Peak: --" not in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno computes WOT pull peak metrics",
        )
        client.click(
            {
                "class_name": "QPushButton",
                "text": "Pin Base",
                "within": {"ui_id": f"card.{dyno_id}.body"},
            }
        )
        _wait_until(
            lambda: (
                "(+" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                or "(-" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno displays pinned baseline delta",
        )

        dyno_preset_loc = {
            "class_name": "QComboBox",
            "within": {"ui_id": f"card.{dyno_id}.body"},
        }
        combo_info = client.get_widget_info(dyno_preset_loc)
        preset_count = int(combo_info.get("count") or 0)
        assert preset_count >= 2
        next_idx = (int(combo_info.get("current_index") or 0) + 1) % preset_count
        client.select_combo(dyno_preset_loc, index=next_idx)
        client.process_events(rounds=3)
        after_preset_text = str(client.get_widget_info(dyno_summary_loc).get("text", ""))
        assert "kW" in after_preset_text and "Nm" in after_preset_text

        client.click(
            {
                "class_name": "QPushButton",
                "text": "Clear",
                "within": {"ui_id": f"card.{dyno_id}.body"},
            }
        )
        _wait_until(
            lambda: (
                "(+" not in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "(-" not in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno clears pinned baseline delta",
        )
        _assert_widget_rendered_non_uniform(client, dyno_id)

        # Channel table populated rows: value cell is non-modal; col 0 opens ColorPickerDialog.
        table_loc = {
            "class_name": "QTableWidget",
            "within": {"ui_id": f"card.{table_id}.body"},
        }
        _wait_until(
            lambda: int(client.get_widget_info(table_loc).get("count") or 0) == 4,
            description="channel table populates all 4 configured rows",
        )
        client.select_list_item(table_loc, row=0, column=1, click=True)
        client.process_events(rounds=2)
        assert client.get_state().get("active_modal") is None

        client.select_list_item(table_loc, row=0, column=0, click=True, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.color_picker")
        client.dialog_action("reject")
        client.wait_for_no_modal()
        assert client.ping().get("pong") is True
        _assert_widget_rendered_non_uniform(client, table_id)
    finally:
        _dismiss_active_modal_if_any(session)
