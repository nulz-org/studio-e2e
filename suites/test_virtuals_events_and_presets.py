"""Out-of-process E2E tests for VirtualsDialog, EventsDialog, Alerts, Toasts, Sound, and Presets."""

from __future__ import annotations

import json
import math
import time
from typing import TYPE_CHECKING, Any

import pytest

from visual.scenes import build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_REPLAY_PULL_TIME_S = 12.5
_REPLAY_IDLE_TIME_S = 1.0
_REPLAY_START_TIME_S = 2.0
_REPLAY_SEEK_TOLERANCE_S = 0.5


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


def _dismiss_active_modal_if_any(client: BridgeClient) -> None:
    for _ in range(5):
        state = client.get_state()
        if state.get("active_modal") is None:
            return
        client.dialog_action("reject")
        client.process_events(rounds=3)
    client.wait_for_no_modal()


def _wait_for_paused_replay(
    mcp: McpHttpClient,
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


def _launch_with_replay(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    filename: str,
    seek_s: float,
) -> tuple[StudioSession, McpHttpClient]:
    replay_csv = tmp_path / filename
    build_deterministic_replay_csv(replay_csv)
    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()
    _parse_mcp_json(
        mcp.call_tool(
            "control_replay",
            {
                "action": "open",
                "path": str(replay_csv),
                "paused": True,
                "seek_s": seek_s,
                "loop": False,
            },
        )
    )
    _wait_for_paused_replay(mcp, target_s=seek_s)
    session.client.process_events(rounds=4)
    return session, mcp


def _snapshot_numeric(mcp: McpHttpClient, channels: list[str]) -> dict[str, float]:
    snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": channels}))
    values = snap.get("values")
    assert isinstance(values, dict), f"Missing values dict in snapshot: {snap!r}"
    out: dict[str, float] = {}
    for key in channels:
        val = values.get(key)
        assert isinstance(val, (int, float)) and not isinstance(val, bool), (
            f"Expected numeric value for {key!r}, got {val!r} in {values!r}"
        )
        out[key] = float(val)
    return out


def _wait_for_toast_containing(
    client: BridgeClient,
    substring: str,
    *,
    timeout: float = 10.0,
) -> None:
    client.wait_for_state(
        lambda s: any(substring in str(t.get("text", "")) for t in s.get("toasts", ())),
        timeout=timeout,
        description=f"toast containing {substring!r}",
    )


def _list_widget_texts(client: BridgeClient, locator: dict[str, Any]) -> list[str]:
    info = client.get_widget_info(locator)
    count = int(info.get("count") or 0)
    if count == 0:
        return []
    result = client.call("select_list_item", {"locator": locator, "row": 0, "click": False})
    texts = [str(result.get("text", ""))]
    for row in range(1, count):
        res = client.call("select_list_item", {"locator": locator, "row": row, "click": False})
        texts.append(str(res.get("text", "")))
    return texts


def _create_tab(client: BridgeClient, name: str) -> dict[str, Any]:
    before_ids = {tab["id"] for tab in client.get_state()["tabs"]}
    client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QInputDialog")
    client.type_text(name, locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True)
    client.dialog_action("accept")
    client.wait_for_no_modal()
    after = client.wait_for_state(
        lambda s: any(tab["id"] not in before_ids for tab in s.get("tabs", ())),
        description=f"tab {name!r} created",
    )
    created = next(tab for tab in after["tabs"] if tab["id"] not in before_ids)
    assert created["name"] == name
    return created


def _delete_tab_by_name(client: BridgeClient, name: str) -> None:
    tabs = list(client.get_state()["tabs"])
    idx = next(i for i, tab in enumerate(tabs) if tab["name"] == name)
    client.click_tab(
        {"ui_id": "tabs.qtabbar"},
        index=idx,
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
        description="tab context menu closed",
    )
    client.wait_for_state(
        lambda s: all(tab["name"] != name for tab in s.get("tabs", ())),
        description=f"tab {name!r} deleted",
    )


def _confirm_switch_modal_if_any(client: BridgeClient, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        modal = client.get_state().get("active_modal")
        if modal is None:
            return
        if modal.get("class") == "QMessageBox":
            info = client.dialog_action("info")
            buttons = [str(b.get("text", "")) for b in info.get("buttons", ())]
            for candidate in ("Discard Changes", "Yes"):
                if candidate in buttons:
                    client.dialog_action("button", button=candidate)
                    client.wait_for_no_modal()
                    return
            raise AssertionError(f"Unexpected QMessageBox buttons: {buttons!r}")
        time.sleep(0.05)
    client.wait_for_no_modal()


def _open_widget_editor_for_card(client: BridgeClient, widget_id: str) -> None:
    card_loc = {"ui_id": f"card.{widget_id}"}
    menu_loc = {"ui_id": f"card.{widget_id}.menu"}
    client.hover(card_loc)
    client.process_events(rounds=2)
    client.click(menu_loc, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description=f"context menu opened for card {widget_id}",
    )
    client.trigger_action(text="Widget Settings...", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.widget_editor")


def _table_cell_text(client: BridgeClient, table_ui_id: str, row: int, column: int) -> str:
    res = client.call(
        "select_list_item",
        {"locator": {"ui_id": table_ui_id}, "row": row, "column": column, "click": False},
    )
    return str(res.get("text", ""))


def test_virtuals_dialog_crud_chips_validation_and_mcp_eval(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, mcp = _launch_with_replay(
        studio_launcher,
        tmp_path,
        filename="virtuals_replay.csv",
        seek_s=_REPLAY_PULL_TIME_S,
    )
    client = session.client
    base_vals = _snapshot_numeric(mcp, ["engine_rpm", "vehicle_speed_kmh"])
    expected_val = abs(base_vals["engine_rpm"] - base_vals["vehicle_speed_kmh"] * 10.0)

    try:
        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        for ui_id in (
            "dialog.virtuals.list",
            "dialog.virtuals.add_btn",
            "dialog.virtuals.dup_btn",
            "dialog.virtuals.del_btn",
            "dialog.virtuals.name",
            "dialog.virtuals.alias",
            "dialog.virtuals.unit",
            "dialog.virtuals.digits",
            "dialog.virtuals.desc",
            "dialog.virtuals.channel_picker",
            "dialog.virtuals.insert_btn",
            "dialog.virtuals.formula",
            "dialog.virtuals.validation",
            "dialog.virtuals.preview",
            "dialog.virtuals.save_btn",
        ):
            client.wait_for({"ui_id": ui_id})

        initial_count = int(client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"])
        client.click({"ui_id": "dialog.virtuals.add_btn"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]
                == initial_count + 1
            ),
            description="virtual parameter row added",
        )

        client.set_text({"ui_id": "dialog.virtuals.name"}, "E2E Power Index")
        client.set_text({"ui_id": "dialog.virtuals.alias"}, "e2e_pwr_idx")
        client.set_text({"ui_id": "dialog.virtuals.unit"}, "idx")
        client.set_text({"ui_id": "dialog.virtuals.desc"}, "Synthetic E2E formula")

        # Invalid formula must report an error and prevent saving.
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "missing_channel + (")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Error:"),
            description="invalid formula error shown",
        )
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.process_events(rounds=3)
        assert client.get_state()["active_modal"]["ui_id"] == "dialog.virtuals"

        # Operator chip insertion.
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "")
        client.click({"class_name": "QPushButton", "text": "abs()", "scope": "modal"})
        client.process_events(rounds=2)
        assert "abs()" in str(
            client.get_widget_info({"ui_id": "dialog.virtuals.formula"}).get("text", "")
        )

        # Channel picker insertion using the explicit alias ('rpm' for engine_rpm).
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "")
        client.select_combo({"ui_id": "dialog.virtuals.channel_picker"}, data="rpm")
        client.click({"ui_id": "dialog.virtuals.insert_btn"})
        client.process_events(rounds=2)
        assert "rpm" in str(
            client.get_widget_info({"ui_id": "dialog.virtuals.formula"}).get("text", "")
        )

        # Final valid formula referencing replay channels.
        client.set_text({"ui_id": "dialog.virtuals.formula"}, "abs(rpm - vss * 10)")
        _wait_until(
            lambda: str(
                client.get_widget_info({"ui_id": "dialog.virtuals.validation"}).get("text", "")
            ).startswith("Valid formula"),
            description="valid formula status shown",
        )
        preview_txt = str(
            client.get_widget_info({"ui_id": "dialog.virtuals.preview"}).get("text", "")
        )
        assert "Live preview:" in preview_txt
        assert "idx" in preview_txt

        # Duplicate and delete duplicate.
        client.click({"ui_id": "dialog.virtuals.dup_btn"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]
                == initial_count + 2
            ),
            description="duplicate virtual parameter created",
        )
        dup_texts = _list_widget_texts(client, {"ui_id": "dialog.virtuals.list"})
        assert any("E2E Power Index Copy" in text for text in dup_texts), (
            f"Expected duplicate item: {dup_texts!r}"
        )

        client.select_list_item(
            {"ui_id": "dialog.virtuals.list"}, text_contains="E2E Power Index Copy"
        )
        client.click({"ui_id": "dialog.virtuals.del_btn"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"]
                == initial_count + 1
            ),
            description="duplicate virtual parameter deleted",
        )

        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()
        _wait_for_toast_containing(client, f"Updated virtual parameters ({initial_count + 1})")

        channels_payload = _parse_mcp_json(
            mcp.call_tool("list_channels", {"search": "e2e_pwr_idx", "include_virtual": True})
        )
        matched = [
            row
            for row in channels_payload.get("channels", ())
            if row.get("key") == "fx:e2e_pwr_idx"
        ]
        assert matched, f"Virtual channel fx:e2e_pwr_idx missing from {channels_payload!r}"
        assert matched[0].get("is_virtual") is True
        assert matched[0].get("unit") == "idx"
        assert isinstance(matched[0].get("value"), (int, float))
        assert math.isclose(float(matched[0]["value"]), expected_val, abs_tol=0.2)

        fx_vals = _snapshot_numeric(mcp, ["fx:e2e_pwr_idx"])
        assert math.isclose(fx_vals["fx:e2e_pwr_idx"], expected_val, abs_tol=0.2)

        # Reopen to confirm persistence, then delete and verify removal.
        client.trigger_action(ui_id="menu.ch.virtuals", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        assert (
            client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"] == initial_count + 1
        )
        client.select_list_item({"ui_id": "dialog.virtuals.list"}, text_contains="E2E Power Index")
        assert (
            client.get_widget_info({"ui_id": "dialog.virtuals.name"})["text"] == "E2E Power Index"
        )
        assert client.get_widget_info({"ui_id": "dialog.virtuals.alias"})["text"] == "e2e_pwr_idx"
        assert client.get_widget_info({"ui_id": "dialog.virtuals.unit"})["text"] == "idx"

        client.click({"ui_id": "dialog.virtuals.del_btn"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.virtuals.list"})["count"] == initial_count
            ),
            description="virtual parameter deleted on reopen",
        )
        client.click({"ui_id": "dialog.virtuals.save_btn"})
        client.wait_for_no_modal()
        _wait_for_toast_containing(client, f"Updated virtual parameters ({initial_count})")

        after_delete = _parse_mcp_json(
            mcp.call_tool("list_channels", {"search": "e2e_pwr_idx", "include_virtual": True})
        )
        assert all(row.get("key") != "fx:e2e_pwr_idx" for row in after_delete.get("channels", ()))
    finally:
        _dismiss_active_modal_if_any(client)


def test_widget_editor_range_and_any_all_alerts(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, mcp = _launch_with_replay(
        studio_launcher,
        tmp_path,
        filename="alerts_replay.csv",
        seek_s=_REPLAY_PULL_TIME_S,
    )
    client = session.client
    pull_vals = _snapshot_numeric(mcp, ["coolant_temp_c", "engine_rpm"])
    assert 100.0 <= pull_vals["coolant_temp_c"] <= 110.0
    assert pull_vals["engine_rpm"] < 7500.0

    before_ids = set(client.get_state()["widget_ids"])
    alerts_box = {"class_name": "QGroupBox", "text": "Alert Threshold Rules", "scope": "modal"}

    try:
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")

        client.select_combo({"ui_id": "dialog.widget_editor.type"}, data="table")
        client.set_text({"ui_id": "dialog.widget_editor.title"}, "E2E Alert Table")

        client.set_text({"ui_id": "dialog.widget_editor.search"}, "coolant_temp_c")
        client.process_events(rounds=1)
        client.select_list_item(
            {"ui_id": "dialog.widget_editor.avail_list"},
            text_contains="Coolant temperature",
            double_click=True,
        )
        client.set_text({"ui_id": "dialog.widget_editor.search"}, "engine_rpm")
        client.process_events(rounds=1)
        client.select_list_item(
            {"ui_id": "dialog.widget_editor.avail_list"},
            text_contains="Engine speed",
            double_click=True,
        )
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.widget_editor.selected_list"})["count"]
                == 2
            ),
            description="two channels added to table widget",
        )

        # Start in ALL (AND) mode so one matching rule and one non-matching rule do NOT alert.
        client.select_combo({"ui_id": "dialog.widget_editor.alert_mode"}, data="all")

        ch_combo = {"class_name": "QComboBox", "index": 1, "within": alerts_box}
        op_combo = {"class_name": "QComboBox", "index": 2, "within": alerts_box}
        val_min_edit = {"class_name": "QLineEdit", "index": 0, "within": alerts_box}
        val_max_edit = {
            "class_name": "QLineEdit",
            "index": 1,
            "within": alerts_box,
            "visible_only": False,
        }
        add_rule_btn = {"class_name": "QPushButton", "text": "Add Rule", "within": alerts_box}

        # Rule 1: range operator 'between' shows the max bound input.
        client.select_combo(ch_combo, data="coolant_temp_c")
        client.select_combo(op_combo, data="between")
        client.wait_for({"class_name": "QLineEdit", "index": 1, "within": alerts_box})
        client.set_text(val_min_edit, "100")
        client.set_text(val_max_edit, "110")
        client.click(add_rule_btn)

        # Rule 2: single-threshold '>' hides the max bound input.
        client.select_combo(ch_combo, data="engine_rpm")
        client.select_combo(op_combo, data=">")
        _wait_until(
            lambda: client.get_widget_info(val_max_edit)["visible"] is False,
            description="range max input hidden for '>' operator",
        )
        client.set_text(val_min_edit, "7500")
        client.click(add_rule_btn)

        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dialog.widget_editor.alerts_list"})["count"] == 2
            ),
            description="two alert rules added",
        )

        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        after_state = client.wait_for_state(
            lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
            description="alert table widget added",
        )
        widget_id = next(iter(set(after_state["widget_ids"]) - before_ids))
        card_loc = {"ui_id": f"card.{widget_id}"}
        client.wait_for(card_loc)
        client.process_events(rounds=5, delay_ms=150)

        # ALL mode: coolant is in [100, 110], RPM is below 7500 -> card must not alert.
        assert client.get_widget_info(card_loc)["properties"].get("alert") != "true"

        # Switch to ANY (OR) mode -> coolant rule alone triggers card alert.
        _open_widget_editor_for_card(client, widget_id)
        client.select_combo({"ui_id": "dialog.widget_editor.alert_mode"}, data="any")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        _wait_until(
            lambda: client.get_widget_info(card_loc)["properties"].get("alert") == "true",
            description="card alert active in ANY mode",
        )

        # Seek to idle (coolant < 100, RPM < 7500) -> alert clears.
        _parse_mcp_json(
            mcp.call_tool("control_replay", {"action": "seek", "position_s": _REPLAY_IDLE_TIME_S})
        )
        _wait_for_paused_replay(mcp, target_s=_REPLAY_IDLE_TIME_S)
        _wait_until(
            lambda: client.get_widget_info(card_loc)["properties"].get("alert") == "false",
            description="card alert cleared after seeking to idle",
        )
    finally:
        _dismiss_active_modal_if_any(client)


def test_events_dialog_filter_rename_and_seek(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, mcp = _launch_with_replay(
        studio_launcher,
        tmp_path,
        filename="events_replay.csv",
        seek_s=_REPLAY_START_TIME_S,
    )
    client = session.client
    _parse_mcp_json(
        mcp.call_tool(
            "manage_markers",
            {
                "action": "add",
                "time_s": _REPLAY_PULL_TIME_S,
                "label": "E2E Peak Pull",
            },
        )
    )

    try:
        client.trigger_action(ui_id="menu.rec.events", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        for ui_id in (
            "dialog.events.filter",
            "dialog.events.table",
            "dialog.events.seek_btn",
            "dialog.events.rename_btn",
        ):
            client.wait_for({"ui_id": ui_id})

        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dialog.events.table"})["count"] >= 1,
            description="events table populated",
        )

        client.select_combo({"ui_id": "dialog.events.filter"}, text="Alert")
        client.process_events(rounds=2)
        assert client.get_widget_info({"ui_id": "dialog.events.table"})["count"] == 0

        client.select_combo({"ui_id": "dialog.events.filter"}, text="Manual")
        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dialog.events.table"})["count"] >= 1,
            description="manual marker shown in filtered events table",
        )

        client.select_list_item(
            {"ui_id": "dialog.events.table"},
            text="E2E Peak Pull",
            column=2,
        )
        client.click({"ui_id": "dialog.events.rename_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "E2E Renamed Pull",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.events")

        _wait_until(
            lambda: any(
                _table_cell_text(client, "dialog.events.table", row, 2) == "E2E Renamed Pull"
                for row in range(client.get_widget_info({"ui_id": "dialog.events.table"})["count"])
            ),
            description="renamed marker displayed in events table",
        )

        events_payload = _parse_mcp_json(mcp.call_tool("list_events", {"kinds": ["Manual"]}))
        assert any(
            ev.get("label") == "E2E Renamed Pull" for ev in events_payload.get("events", ())
        ), f"Renamed marker missing from list_events: {events_payload!r}"

        client.select_list_item(
            {"ui_id": "dialog.events.table"},
            text="E2E Renamed Pull",
            column=2,
        )
        client.click({"ui_id": "dialog.events.seek_btn"})
        client.wait_for_no_modal()

        _wait_for_paused_replay(mcp, target_s=_REPLAY_PULL_TIME_S)
    finally:
        _dismiss_active_modal_if_any(client)


def test_toasts_action_close_and_sound_overrides(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "connection": {
                "provider_id": "nonexistent-e2e-provider",
                "interface": "none",
                "channel": "",
            }
        },
    )
    client = session.client

    try:
        # Trigger persistent connection failure toast with Settings... action button.
        client.click({"ui_id": "shell.btn.connect"})
        client.wait_for({"ui_id": "toast.item"})
        client.wait_for({"ui_id": "toast.action"})
        client.wait_for({"ui_id": "toast.close"})
        assert client.get_state().get("toasts"), "Expected active connection error toast"

        # Clicking toast.action opens SettingsDialog; ToastStack removes the toast
        # in the action handler's finally block once the modal dialog returns.
        client.click({"ui_id": "toast.action"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")

        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.wait_for({"ui_id": "dialog.settings.sound_check"})
        client.wait_for({"ui_id": "dialog.settings.sound_scheme"})
        client.wait_for({"ui_id": "dialog.settings.configure_sounds_btn"})

        if not client.get_widget_info({"ui_id": "dialog.settings.sound_check"})["checked"]:
            client.click({"ui_id": "dialog.settings.sound_check"})
        assert client.get_widget_info({"ui_id": "dialog.settings.sound_scheme"})["enabled"] is True
        assert (
            client.get_widget_info({"ui_id": "dialog.settings.configure_sounds_btn"})["enabled"]
            is True
        )

        # Toggling sound_check off disables dependent sound controls; turning back on re-enables.
        client.click({"ui_id": "dialog.settings.sound_check"})
        client.process_events(rounds=2)
        assert client.get_widget_info({"ui_id": "dialog.settings.sound_scheme"})["enabled"] is False
        assert (
            client.get_widget_info({"ui_id": "dialog.settings.configure_sounds_btn"})["enabled"]
            is False
        )
        client.click({"ui_id": "dialog.settings.sound_check"})
        client.process_events(rounds=2)
        assert client.get_widget_info({"ui_id": "dialog.settings.sound_scheme"})["enabled"] is True

        client.select_combo({"ui_id": "dialog.settings.sound_scheme"}, data="synth")
        client.click({"ui_id": "dialog.settings.configure_sounds_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.sound_overrides")

        client.select_combo({"class_name": "QComboBox", "scope": "modal", "index": 0}, data="off")
        client.dialog_action("button", button="Reset to Defaults")
        client.process_events(rounds=2)
        assert (
            client.get_widget_info({"class_name": "QComboBox", "scope": "modal", "index": 0})[
                "current_index"
            ]
            == 0
        )

        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.settings")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_no_modal()
        client.wait_gone({"ui_id": "toast.item"})

        # Trigger toast again and dismiss it explicitly via toast.close.
        client.click({"ui_id": "shell.btn.connect"})
        client.wait_for({"ui_id": "toast.item"})
        client.wait_for({"ui_id": "toast.close"})
        client.click({"ui_id": "toast.close"})
        client.wait_gone({"ui_id": "toast.item"})
        assert client.get_state().get("toasts") == []
    finally:
        _dismiss_active_modal_if_any(client)


def test_presets_dialog_save_rename_export_delete_import_and_load(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    tab_name = "E2E Preset Tab"
    saved_name = "E2E Saved Session"
    renamed_name = "E2E Renamed Session"
    reload_name = "E2E Reload Preset"
    export_path = tmp_path / "e2e_preset.json"

    try:
        _create_tab(client, tab_name)

        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        for ui_id in (
            "dialog.presets.list",
            "dialog.presets.load_btn",
            "dialog.presets.save_btn",
            "dialog.presets.rename_btn",
            "dialog.presets.delete_btn",
            "dialog.presets.import_btn",
            "dialog.presets.export_btn",
        ):
            client.wait_for({"ui_id": ui_id})

        # Save current workspace as a user preset.
        client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            saved_name,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")
        assert any(
            saved_name in text
            for text in _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        )

        # Rename the saved user preset.
        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains=saved_name)
        client.click({"ui_id": "dialog.presets.rename_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            renamed_name,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")
        list_after_rename = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert any(renamed_name in text for text in list_after_rename)
        assert all(saved_name not in text for text in list_after_rename)

        # Export the current workspace via non-native QFileDialog.
        client.click({"ui_id": "dialog.presets.export_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=export_path, accept=True)
        client.wait_for_modal(ui_id="dialog.presets")
        assert export_path.is_file()
        exported_doc = json.loads(export_path.read_text(encoding="utf-8"))
        assert any(tab.get("name") == tab_name for tab in exported_doc.get("tabs", ()))

        # Delete the renamed user preset (confirming QMessageBox).
        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains=renamed_name)
        client.click({"ui_id": "dialog.presets.delete_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.presets")
        assert all(
            renamed_name not in text
            for text in _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        )

        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Remove the unique tab so import must restore it.
        _delete_tab_by_name(client, tab_name)

        # Import back from exported JSON via non-native QFileDialog.
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        client.click({"ui_id": "dialog.presets.import_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=export_path, accept=True, async_dispatch=True)
        _confirm_switch_modal_if_any(client)

        client.wait_for_state(
            lambda s: any(tab["name"] == tab_name for tab in s.get("tabs", ())),
            description="tab restored after preset JSON import",
        )

        # Verify Load button restores a saved user preset as well.
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            reload_name,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _delete_tab_by_name(client, tab_name)

        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains=reload_name)
        client.click({"ui_id": "dialog.presets.load_btn"}, async_dispatch=True)
        _confirm_switch_modal_if_any(client)

        client.wait_for_state(
            lambda s: any(tab["name"] == tab_name for tab in s.get("tabs", ())),
            description="tab restored after loading saved user preset",
        )
    finally:
        _dismiss_active_modal_if_any(client)
