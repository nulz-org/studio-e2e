"""Deep E2E tests for widgets, grid canvas, tabs, docks, footer, replay bar, and audio safety."""

from __future__ import annotations

import base64
import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.rom_fixture import build_synthetic_rom_image
from suites._search_helpers import commit_dock_search
from visual.comparator import analyze_render_sanity
from visual.scenes import VISUAL_SEEK_TIME_S, build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_CHANNEL_MIME_TYPE = "application/x-nulz-channel-key"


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
    session.client.dismiss_all_dialogs()


def _wait_for_toast(client: BridgeClient, substring: str, *, timeout: float = 10.0) -> str:
    needle = substring.lower()
    matched = ""

    def _check(state: dict[str, Any]) -> bool:
        nonlocal matched
        for toast in state.get("toasts", ()):
            text = str(toast.get("text", ""))
            if needle in text.lower():
                matched = text
                return True
        return False

    client.wait_for_state(_check, timeout=timeout, description=f"toast containing {substring!r}")
    return matched


def _get_section(mcp: McpHttpClient, section: str) -> dict[str, Any]:
    payload = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": section}))
    raw = payload.get(section)
    return raw if isinstance(raw, dict) else {}


def _wait_for_section(
    mcp: McpHttpClient,
    section: str,
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
    *,
    timeout: float = 12.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = _get_section(mcp, section)
        return predicate(last)

    try:
        _wait_until(_check, timeout=timeout, poll_interval=0.05, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_{section}={last!r}") from exc
    return last


def _workspace_widgets(mcp: McpHttpClient) -> dict[str, dict[str, Any]]:
    ws = _parse_mcp_json(mcp.call_tool("get_workspace"))["workspace"]
    active_id = ws.get("active")
    tabs = ws.get("tabs", [])
    active_tab = next((t for t in tabs if t.get("id") == active_id), tabs[0] if tabs else None)
    if not isinstance(active_tab, dict):
        return {}
    return {
        str(w["id"]): w for w in active_tab.get("widgets", ()) if isinstance(w, dict) and "id" in w
    }


def _open_card_menu(client: BridgeClient, widget_id: str) -> None:
    client.hover({"ui_id": f"card.{widget_id}"})
    client.process_events(rounds=2)
    client.click({"ui_id": f"card.{widget_id}.menu"}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description=f"context menu opened for card.{widget_id}",
    )


def _trigger_card_menu_item(client: BridgeClient, widget_id: str, text: str) -> None:
    _open_card_menu(client, widget_id)
    client.trigger_action(text=text)
    client.wait_for_state(
        lambda s: s.get("active_popup") is None,
        description=f"context menu closed after {text!r}",
    )


def _assert_rendered_non_uniform(client: BridgeClient, widget_id: str) -> None:
    shot = client.screenshot(locator={"ui_id": f"card.{widget_id}"})
    encoded = shot.get("png_b64") or shot.get("data_b64")
    assert isinstance(encoded, str) and encoded
    stats = analyze_render_sanity(base64.b64decode(encoded))
    assert stats.width > 0 and stats.height > 0
    assert stats.unique_colors > 12, f"card.{widget_id} appears uniform: {stats!r}"
    assert stats.non_uniform is True


def _create_tab(client: BridgeClient, name: str) -> str:
    before_ids = {str(tab["id"]) for tab in client.get_state().get("tabs", ())}
    client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QInputDialog")
    client.type_text(name, locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True)
    client.dialog_action("accept")
    client.wait_for_no_modal()
    after = client.wait_for_state(
        lambda s: any(str(tab.get("id")) not in before_ids for tab in s.get("tabs", ())),
        description=f"tab {name!r} created",
    )
    created = next(tab for tab in after["tabs"] if str(tab["id"]) not in before_ids)
    return str(created["id"])


def _write_ramp_csv(dest: Path, *, idle_only: bool = False) -> Path:
    """Write a deterministic ramp (0->140 km/h) or idle-only CSV for timers and dyno tests."""
    lines = ["time_s,engine_rpm,vehicle_speed_kmh,throttle_pct,engine_load_pct"]
    if idle_only:
        for idx in range(60):
            t = round(idx * 0.1, 2)
            lines.append(f"{t:.2f},850.0,0.0,2.0,18.0")
    else:
        for idx in range(130):
            t = round(idx * 0.1, 2)
            if t < 1.5:
                rpm, spd, tps, load = 900.0, 0.0, 2.0, 18.0
            elif t <= 9.5:
                u = (t - 1.5) / 8.0
                spd = 140.0 * u
                rpm = 1800.0 + 4800.0 * u
                tps = 99.0
                load = 90.0 + 9.0 * u
            else:
                rpm, spd, tps, load = 6400.0, 140.0, 99.0, 95.0
            lines.append(f"{t:.2f},{rpm:.1f},{spd:.1f},{tps:.1f},{load:.1f}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dest


def _read_settings_json(settings_path: Path) -> dict[str, Any]:
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_time_plot_bars_table_and_type_switch_interactions(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "rich_widgets.csv")
    ws = {
        "version": 1,
        "active": "tab-rich",
        "tabs": [
            {
                "id": "tab-rich",
                "name": "Rich Widgets",
                "widgets": [
                    {
                        "id": "w-plot",
                        "type": "plot",
                        "title": "Plot Card",
                        "ids": ["engine_rpm", "coolant_temp_c", "throttle_pct"],
                        "x": 0,
                        "y": 0,
                        "w": 16,
                        "h": 12,
                        "options": {"panes": [["engine_rpm", "coolant_temp_c", "throttle_pct"]]},
                    },
                    {
                        "id": "w-bars",
                        "type": "bars",
                        "title": "Bars Card",
                        "ids": ["stft_pct", "ltft_pct", "coolant_temp_c"],
                        "x": 16,
                        "y": 0,
                        "w": 12,
                        "h": 12,
                        "options": {
                            "orientation": "vertical",
                            "scaleMode": "auto",
                            "alerts": [{"channel": "coolant_temp_c", "op": ">", "value": "100"}],
                        },
                    },
                    {
                        "id": "w-tbl",
                        "type": "table",
                        "title": "Table Card",
                        "ids": ["stft_pct", "ltft_pct", "engine_rpm"],
                        "x": 0,
                        "y": 12,
                        "w": 18,
                        "h": 10,
                        "options": {},
                    },
                    {
                        "id": "w-num",
                        "type": "instrument",
                        "title": "Plain RPM",
                        "ids": ["engine_rpm"],
                        "x": 18,
                        "y": 12,
                        "w": 10,
                        "h": 10,
                        "options": {"face": "plain", "sparkline": False},
                    },
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": ws},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        client.set_window_size(1440, 900, x=0, y=0)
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
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("active") is True and r.get("phase") == "paused",
            "replay paused at WOT pull",
        )
        client.process_events(rounds=5, delay_ms=250)

        # TimePlotWidgetCard context menu options + legend click + sub-pane DnD.
        _trigger_card_menu_item(client, "w-plot", "Separate all panes")
        _wait_until(
            lambda: len(_workspace_widgets(mcp)["w-plot"]["options"]["panes"]) == 3,
            description="plot separated into 3 panes",
        )
        _trigger_card_menu_item(client, "w-plot", "Combine all panes")
        _wait_until(
            lambda: len(_workspace_widgets(mcp)["w-plot"]["options"]["panes"]) == 1,
            description="plot combined into 1 pane",
        )
        _trigger_card_menu_item(client, "w-plot", "Group by unit")
        _wait_until(
            lambda: len(_workspace_widgets(mcp)["w-plot"]["options"]["panes"]) == 3,
            description="plot grouped by unit",
        )
        _trigger_card_menu_item(client, "w-plot", "Y-Axis: Dual-Y")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-plot"]["options"].get("yMode") == "dual",
            description="plot yMode set to dual",
        )
        _trigger_card_menu_item(client, "w-plot", "Y-Axis: Normalized 0-100%")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-plot"]["options"].get("yMode") == "normalized",
            description="plot yMode set to normalized",
        )

        plot_canvas_loc = {
            "class_name": "_TimePlotCanvas",
            "within": {"ui_id": "card.w-plot.body"},
        }
        # Click legend label in top-left of plot canvas -> opens ColorPickerDialog.
        client.click(plot_canvas_loc, pos=(92, 12), async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.color_picker")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # CombinedBarsWidgetCard: alert active at 12.5s, orientation/scale toggles, negative values.
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "card.w-bars"})["properties"].get("alert")
                == "true"
            ),
            description="bars alert outline active at coolant > 100",
        )
        _trigger_card_menu_item(client, "w-bars", "Horizontal bars")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-bars"]["options"].get("orientation") == "horizontal",
            description="bars switched to horizontal",
        )
        _trigger_card_menu_item(client, "w-bars", "Vertical columns")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-bars"]["options"].get("orientation") == "vertical",
            description="bars switched to vertical",
        )
        _trigger_card_menu_item(client, "w-bars", "Scale: Fixed min / max")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-bars"]["options"].get("scaleMode") == "fixed",
            description="bars switched to fixed scale",
        )
        _trigger_card_menu_item(client, "w-bars", "Scale: Per channel")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-bars"]["options"].get("scaleMode") == "per-channel",
            description="bars switched to per-channel scale",
        )
        _trigger_card_menu_item(client, "w-bars", "Scale: Shared auto")
        _parse_mcp_json(mcp.call_tool("control_replay", {"action": "seek", "position_s": 3.5}))
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", 0.0)) - 3.5) <= 0.3,
            "seek to negative stft_pct timestamp",
        )
        client.process_events(rounds=4, delay_ms=200)
        _assert_rendered_non_uniform(client, "w-bars")

        # ChannelTableWidgetCard context menu toggles.
        for label, opt_key in (
            ("Pair B1 / B2", "paired"),
            ("Min / Max", "extrema"),
            ("Mean", "mean"),
            ("History sparkline", "history"),
        ):
            _trigger_card_menu_item(client, "w-tbl", label)
            _wait_until(
                lambda k=opt_key: bool(_workspace_widgets(mcp)["w-tbl"]["options"].get(k)),
                description=f"table option {opt_key} enabled",
            )
        _assert_rendered_non_uniform(client, "w-tbl")

        # NumberWidgetCard <-> ScaleWidgetCard type switch.
        _trigger_card_menu_item(client, "w-num", "Scale bar")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-num"]["type"] == "scale",
            description="number switched to scale",
        )
        assert _workspace_widgets(mcp)["w-num"]["options"].get("face") == "scale"

        _trigger_card_menu_item(client, "w-num", "Number + trend")
        _wait_until(
            lambda: _workspace_widgets(mcp)["w-num"]["type"] == "instrument",
            description="scale switched back to number",
        )
        assert _workspace_widgets(mcp)["w-num"]["options"].get("face") == "history"
    finally:
        _dismiss_active_modal_if_any(session)


def test_number_widget_plain_face_preserved(studio_launcher: Callable[..., StudioSession]) -> None:
    ws = {
        "version": 1,
        "active": "tab-plain",
        "tabs": [
            {
                "id": "tab-plain",
                "name": "Plain",
                "widgets": [
                    {
                        "id": "w-plain",
                        "type": "instrument",
                        "title": "Plain RPM",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 10,
                        "h": 8,
                        "options": {"face": "plain", "sparkline": False},
                    }
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(demo=True, settings_overrides={"workspace": ws})
    mcp = session.mcp_http()
    mcp.initialize()
    assert _workspace_widgets(mcp)["w-plain"]["options"].get("face") == "plain"


def test_time_plot_subpane_channel_drop(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    ws = {
        "version": 1,
        "active": "tab-dnd",
        "tabs": [
            {
                "id": "tab-dnd",
                "name": "Plot DnD",
                "widgets": [
                    {
                        "id": "w-plot",
                        "type": "plot",
                        "title": "Plot Card",
                        "ids": ["engine_rpm", "coolant_temp_c"],
                        "x": 0,
                        "y": 0,
                        "w": 16,
                        "h": 12,
                        "options": {"panes": [["engine_rpm"], ["coolant_temp_c"]]},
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
        client.set_window_size(1440, 900, x=0, y=0)
        plot_geom = client.get_widget_info({"ui_id": "card.w-plot"})["geometry"]
        res = client.drag_drop_mime(
            {"ui_id": "card.w-plot"},
            {_CHANNEL_MIME_TYPE: "afr", "text/plain": "afr"},
            pos=(int(plot_geom["w"]) // 2, int(plot_geom["h"]) * 3 // 4),
            action="copy",
        )
        assert res.get("drop_accepted") is True
        _wait_until(
            lambda: "afr" in _workspace_widgets(mcp)["w-plot"].get("ids", ()),
            timeout=3.0,
            description="afr dropped onto plot sub-pane",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_note_widget_tasks_deeplinks_ctrl_enter_and_image(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "note_synth.bin"
    rom_path.write_bytes(build_synthetic_rom_image())
    replay_csv = build_deterministic_replay_csv(tmp_path / "note_replay.csv")
    png_path = tmp_path / "inline_note.png"
    Image.new("RGBA", (32, 24), (255, 160, 20, 255)).save(png_path, format="PNG")

    markdown = (
        "- [ ] First check\n"
        "- [x] Second check\n\n"
        "[Fuel Map](rom://fuel_main)\n\n"
        "[Peak Pull](replay://12.5)\n"
    )
    ws = {
        "version": 1,
        "active": "tab-note",
        "tabs": [
            {
                "id": "tab-note",
                "name": "Notes",
                "widgets": [
                    {
                        "id": "w-note",
                        "type": "note",
                        "title": "Tune Log",
                        "ids": [],
                        "x": 0,
                        "y": 0,
                        "w": 14,
                        "h": 14,
                        "options": {"markdown": markdown, "images": []},
                    }
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
        settings_overrides={"workspace": ws},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(client, "Loaded ROM")

        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(replay_csv),
                    "paused": True,
                    "seek_s": 2.0,
                    "loop": False,
                },
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "replay active")

        note_view_loc = {
            "object_name": "NoteMarkdownView",
            "within": {"ui_id": "card.w-note.body"},
        }
        note_editor_loc = {
            "object_name": "NoteMarkdownEditor",
            "within": {"ui_id": "card.w-note.body"},
        }
        client.wait_for(note_view_loc)

        # Task checkbox toggle via activate_link.
        client.activate_link(note_view_loc, href="note-task:0")
        _wait_until(
            lambda: (
                "- [x] First check"
                in str(_workspace_widgets(mcp)["w-note"]["options"].get("markdown", ""))
            ),
            description="note checklist item 0 toggled to checked",
        )

        # replay:// deeplink seek via activate_link.
        client.activate_link(note_view_loc, text_contains="Peak Pull")
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", 0.0)) - 12.5) <= 0.4,
            "replay:// deeplink sought replay to 12.5s",
        )

        # rom:// deeplink opens fuel_main map widget.
        before_ids = set(client.get_state()["widget_ids"])
        client.activate_link(note_view_loc, text_contains="Fuel Map")
        client.wait_for_state(
            lambda s: len(set(s.get("widget_ids", ())) - before_ids) >= 1,
            description="rom:// deeplink opened ROM widget",
        )
        ws_after_rom = _workspace_widgets(mcp)
        assert any(
            w.get("type") in ("rom3d", "rom2d")
            and w.get("options", {}).get("table_id") == "fuel_main"
            for w in ws_after_rom.values()
        )

        # Edit mode finish with Ctrl+Enter.
        client.double_click(note_view_loc)
        client.wait_for(note_editor_loc)
        client.type_text("Updated via Ctrl+Enter", locator=note_editor_loc, clear=True)
        client.key_press("return", modifiers=("Ctrl",), locator=note_editor_loc)
        client.wait_for(note_view_loc)
        assert "Updated via Ctrl+Enter" in str(
            _workspace_widgets(mcp)["w-note"]["options"].get("markdown", "")
        )

        # Header image insert button (_img_btn is created after _collapse_btn and _menu_btn).
        header_loc = {"ui_id": "card.w-note.header"}
        img_btn_loc = {"class_name": "QToolButton", "index": 2, "within": header_loc}
        client.click(img_btn_loc, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=png_path, accept=True)
        client.wait_for_no_modal()
        _wait_until(
            lambda: len(_workspace_widgets(mcp)["w-note"]["options"].get("images", ())) == 1,
            description="note image inserted via header button",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_accel_timers_real_run_and_road_dyno_states(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    idle_csv = _write_ramp_csv(tmp_path / "idle_only.csv", idle_only=True)
    ramp_csv = _write_ramp_csv(tmp_path / "ramp_0_140.csv", idle_only=False)
    ws = {
        "version": 1,
        "active": "tab-perf",
        "tabs": [
            {
                "id": "tab-perf",
                "name": "Performance",
                "widgets": [
                    {
                        "id": "w-timers",
                        "type": "timers",
                        "title": "Timers",
                        "ids": [],
                        "x": 0,
                        "y": 0,
                        "w": 14,
                        "h": 10,
                        "options": {"ranges": [{"from": 0, "to": 100}, {"from": 60, "to": 120}]},
                    },
                    {
                        "id": "w-dyno",
                        "type": "road_dyno",
                        "title": "Dyno",
                        "ids": [],
                        "x": 14,
                        "y": 0,
                        "w": 14,
                        "h": 12,
                        "options": {},
                    },
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"workspace": ws},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Idle-only CSV verifies RoadDyno "waiting for pull" empty state.
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(idle_csv),
                    "paused": True,
                    "seek_s": 2.0,
                    "loop": False,
                },
            )
        )
        dyno_summary_loc = {"class_name": "QLabel", "within": {"ui_id": "card.w-dyno.body"}}
        _wait_until(
            lambda: (
                "waiting for pull"
                in str(client.get_widget_info(dyno_summary_loc).get("text", "")).lower()
            ),
            description="road dyno shows waiting for pull empty state",
        )

        # Open ramp CSV paused at 0s -> verify 0-100 is ARMED.
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {
                    "action": "open",
                    "path": str(ramp_csv),
                    "paused": True,
                    "seek_s": 0.5,
                    "loop": False,
                },
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("name") == ramp_csv.name, "ramp loaded")
        timers_body = {"ui_id": "card.w-timers.body"}
        client.wait_for({"class_name": "QLabel", "text": "ARMED", "within": timers_body})

        # Play through ramp at 8x speed so 0-100 completes quickly.
        client.select_combo({"ui_id": "replay.speed"}, text="8x")
        client.click({"ui_id": "replay.play"})
        _wait_until(
            lambda: any(
                run.get("name") == "0-100" and run.get("last_s") is not None
                for run in _parse_mcp_json(mcp.call_tool("get_acceleration_runs")).get("runs", ())
            ),
            timeout=15.0,
            description="0-100 acceleration run completed during replay",
        )
        runs_doc = _parse_mcp_json(mcp.call_tool("get_acceleration_runs"))
        run_0_100 = next(r for r in runs_doc["runs"] if r.get("name") == "0-100")
        assert float(run_0_100["last_s"]) > 0.0
        assert float(run_0_100["best_s"]) > 0.0
        last_txt = f"{float(run_0_100['last_s']):.2f} s"
        best_txt = f"{float(run_0_100['best_s']):.2f} s"
        client.wait_for({"class_name": "QLabel", "text_contains": last_txt, "within": timers_body})
        last_lbl = client.get_widget_info(
            {"class_name": "QLabel", "text_contains": last_txt, "within": timers_body}
        )
        assert "--" not in str(last_lbl.get("text", ""))
        client.wait_for({"class_name": "QLabel", "text_contains": best_txt, "within": timers_body})

        # Road Dyno computes pull, pins baseline, toggles metric <-> imperial.
        _wait_until(
            lambda: (
                "kW" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Peak: --" not in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno computed pull in metric units",
        )
        client.click(
            {
                "class_name": "QPushButton",
                "text": "Pin Base",
                "within": {"ui_id": "card.w-dyno.body"},
            }
        )
        _wait_until(
            lambda: (
                "(+" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                or "(-" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno displays pinned baseline delta",
        )
        client.trigger_action(ui_id="menu.view.units.imperial")
        _wait_until(
            lambda: (
                "hp" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "lb-ft" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "kW" not in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno switched to imperial units",
        )
        client.trigger_action(ui_id="menu.view.units.metric")
        _wait_until(
            lambda: (
                "kW" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
                and "Nm" in str(client.get_widget_info(dyno_summary_loc).get("text", ""))
            ),
            description="road dyno switched back to metric units",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_grid_canvas_cards_tabs_and_empty_states(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    long_md = "\n".join(f"Line {i}: telemetry scroll isolation note." for i in range(1, 50))
    ws = {
        "version": 1,
        "active": "tab-grid",
        "tabs": [
            {
                "id": "tab-grid",
                "name": "Grid Ops",
                "widgets": [
                    {
                        "id": "w-a",
                        "type": "instrument",
                        "title": "Card A",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 10,
                        "h": 6,
                        "options": {},
                    },
                    {
                        "id": "w-b",
                        "type": "instrument",
                        "title": "Card B",
                        "ids": ["throttle_pct"],
                        "x": 10,
                        "y": 0,
                        "w": 10,
                        "h": 6,
                        "options": {},
                    },
                    {
                        "id": "w-scroll-note",
                        "type": "note",
                        "title": "Scroll Note",
                        "ids": [],
                        "x": 0,
                        "y": 8,
                        "w": 16,
                        "h": 6,
                        "options": {"markdown": long_md, "images": []},
                    },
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
        client.set_window_size(1440, 900, x=0, y=0)
        client.process_events(rounds=3)

        # Mouse drag move card A down into open space.
        before_a = _workspace_widgets(mcp)["w-a"]
        client.mouse_drag(
            {"ui_id": "card.w-a.header"},
            source_pos=(60, 10),
            dx=0,
            dy=360,
            steps=10,
        )
        _wait_until(
            lambda: int(_workspace_widgets(mcp)["w-a"]["y"]) > int(before_a["y"]),
            description="card A dragged down",
        )

        # Swap card A onto center of card B.
        before_swap_a = _workspace_widgets(mcp)["w-a"]
        before_swap_b = _workspace_widgets(mcp)["w-b"]
        client.mouse_drag(
            {"ui_id": "card.w-a.header"},
            source_pos=(60, 10),
            target_locator={"ui_id": "card.w-b"},
            steps=12,
        )
        _wait_for_toast(client, "Swapped")
        after_swap_a = _workspace_widgets(mcp)["w-a"]
        after_swap_b = _workspace_widgets(mcp)["w-b"]
        assert (after_swap_a["x"], after_swap_a["y"]) == (before_swap_b["x"], before_swap_b["y"])
        assert (after_swap_b["x"], after_swap_b["y"]) == (before_swap_a["x"], before_swap_a["y"])

        # Edge/corner resize card B via bottom-right handle.
        client.hover({"ui_id": "card.w-b"})
        client.process_events(rounds=2)
        w_before = int(_workspace_widgets(mcp)["w-b"]["w"])
        h_before = int(_workspace_widgets(mcp)["w-b"]["h"])
        client.mouse_drag({"ui_id": "card.w-b.resize.br"}, dx=110, dy=80, steps=8)
        _wait_until(
            lambda: (
                int(_workspace_widgets(mcp)["w-b"]["w"]) > w_before
                or int(_workspace_widgets(mcp)["w-b"]["h"]) > h_before
            ),
            description="card B resized via bottom-right handle",
        )

        # Keyboard move (Arrow) and resize (Shift+Arrow).
        client.click({"ui_id": "card.w-a.header"}, pos=(40, 10))
        x_key_before = int(_workspace_widgets(mcp)["w-a"]["x"])
        client.key_press("right", locator={"ui_id": "workspace.canvas"})
        _wait_until(
            lambda: int(_workspace_widgets(mcp)["w-a"]["x"]) != x_key_before,
            description="keyboard arrow moved selected card",
        )
        w_key_before = int(_workspace_widgets(mcp)["w-a"]["w"])
        client.key_press("right", modifiers=("Shift",), locator={"ui_id": "workspace.canvas"})
        _wait_until(
            lambda: int(_workspace_widgets(mcp)["w-a"]["w"]) != w_key_before,
            description="Shift+Arrow resized selected card",
        )

        # Double-click header collapse/expand.
        client.double_click({"ui_id": "card.w-a.header"}, pos=(40, 10))
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "card.w-a.body", "visible_only": False})["visible"]
                is False
            ),
            description="double-click header collapsed card",
        )
        client.double_click({"ui_id": "card.w-a.header"}, pos=(40, 10))
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "card.w-a.body", "visible_only": False})["visible"]
                is True
            ),
            description="double-click header expanded card",
        )

        # Card context menu Duplicate & Remove.
        before_dup = set(client.get_state()["widget_ids"])
        _trigger_card_menu_item(client, "w-a", "Duplicate")
        after_dup = client.wait_for_state(
            lambda s: len(s.get("widget_ids", ())) == len(before_dup) + 1,
            description="card duplicated from context menu",
        )
        dup_id = next(iter(set(after_dup["widget_ids"]) - before_dup))
        _open_card_menu(client, dup_id)
        client.trigger_action(text="Remove", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: dup_id not in s.get("widget_ids", ()),
            description="duplicate removed from context menu",
        )

        # Empty canvas context menu Add Widget...
        canvas_geom = client.get_widget_info({"ui_id": "workspace.canvas"})["geometry"]
        client.right_click(
            {"ui_id": "workspace.canvas"},
            pos=(int(canvas_geom["w"]) - 80, int(canvas_geom["h"]) - 80),
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="empty canvas context menu opened",
        )
        client.trigger_action(text="Add Widget...", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Wheel scroll isolation on Note card.
        note_view_loc = {
            "object_name": "NoteMarkdownView",
            "within": {"ui_id": "card.w-scroll-note.body"},
        }
        client.scroll_widget({"ui_id": "workspace.scroll"}, to_top=True)
        ws_scroll_before = client.scroll_widget({"ui_id": "workspace.scroll"})["vertical"]
        note_scroll_before = client.scroll_widget(note_view_loc, to_top=True)
        assert note_scroll_before["vertical_max"] > 0
        wheel_res = client.wheel(note_view_loc, angle_delta_y=-240)
        assert wheel_res["scroll"]["vertical"] > note_scroll_before["vertical"]
        ws_scroll_after = client.scroll_widget({"ui_id": "workspace.scroll"})["vertical"]
        assert ws_scroll_after == ws_scroll_before

        # WorkspaceTabBar: '&' escaping, rename, duplicate, drag-reorder, empty states.
        amp_id = _create_tab(client, "Fuel & Timing")
        tabs_info = client.get_widget_info({"ui_id": "tabs.qtabbar"})
        assert "&&" in str(tabs_info.get("current_text", ""))
        amp_tab = next(t for t in client.get_state()["tabs"] if t["id"] == amp_id)
        assert amp_tab["name"] == "Fuel & Timing"

        # Empty tab banner & add button visible.
        client.wait_for({"ui_id": "workspace.empty_tab.banner", "visible_only": True})
        client.wait_for({"ui_id": "workspace.empty_tab.add_btn", "visible_only": True})

        # Rename & duplicate tab via context menu.
        client.click_tab({"ui_id": "tabs.qtabbar"}, index=1, context_menu=True, async_dispatch=True)
        client.wait_for_state(lambda s: s.get("active_popup") is not None, description="tab menu")
        client.trigger_action(text="Rename Tab...", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "Air & Fuel",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(t["name"] == "Air & Fuel" for t in s["tabs"]),
            description="tab renamed with ampersand",
        )

        client.click_tab({"ui_id": "tabs.qtabbar"}, index=1, context_menu=True, async_dispatch=True)
        client.wait_for_state(lambda s: s.get("active_popup") is not None, description="tab menu")
        client.trigger_action(text="Duplicate Tab")
        client.wait_for_state(
            lambda s: any(t["name"] == "Air & Fuel Copy" for t in s["tabs"]),
            description="tab duplicated",
        )

        # Drag-reorder tabs: drag tab 1 past tab 0.
        order_before = [t["name"] for t in client.get_state()["tabs"]]
        client.mouse_drag(
            {"ui_id": "tabs.qtabbar"},
            source_pos=(135, 12),
            dx=-115,
            dy=0,
            steps=10,
        )
        _wait_until(
            lambda: [t["name"] for t in client.get_state()["tabs"]] != order_before,
            description="tab drag-reordered",
        )

        # Close all tabs -> workspace.empty.state visible.
        while client.get_state()["tabs"]:
            client.click_tab(
                {"ui_id": "tabs.qtabbar"},
                index=0,
                context_menu=True,
                async_dispatch=True,
            )
            client.wait_for_state(
                lambda s: s.get("active_popup") is not None,
                description="tab context menu for close",
            )
            client.trigger_action(text="Delete Tab", async_dispatch=True)
            time.sleep(0.05)
            modal = client.get_state().get("active_modal")
            if isinstance(modal, dict) and modal.get("class") == "QMessageBox":
                client.dialog_action("button", button="Yes")
                client.wait_for_no_modal()
            client.wait_for_state(
                lambda s: s.get("active_popup") is None,
                description="tab context menu closed",
            )
        client.wait_for({"ui_id": "workspace.empty.state", "visible_only": True})
    finally:
        _dismiss_active_modal_if_any(session)


def test_docks_footer_replay_bar_and_audio_notifier(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "bar_pins.csv")
    session1 = studio_launcher(demo=True)
    client = session1.client
    mcp = session1.mcp_http()
    mcp.initialize()

    try:
        client.set_window_size(1440, 900, x=0, y=0)

        # ChannelCatalogDock: search, double-click add, virtuals_btn, overlay resize, outside click.
        client.click({"ui_id": "dock.rail_tab.channels"})
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]),
            description="channels overlay opened",
        )
        commit_dock_search(client, {"ui_id": "dock.channels.search"}, "engine_rpm")

        before_widgets = set(client.get_state()["widget_ids"])
        client.select_list_item(
            {"ui_id": "dock.channels.tree"},
            text_contains="Engine speed",
            double_click=True,
        )
        client.wait_for_state(
            lambda s: len(set(s.get("widget_ids", ())) - before_widgets) == 1,
            description="double-clicking channel tree item added widget",
        )

        client.click({"ui_id": "dock.channels.virtuals_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.virtuals")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        panel_w_before = int(client.get_widget_info({"ui_id": "dock.panel.left"})["geometry"]["w"])
        client.mouse_drag(
            {"ui_id": "dock.panel.left.resize_handle"},
            dx=70,
            dy=0,
            steps=8,
        )
        _wait_until(
            lambda: (
                int(client.get_widget_info({"ui_id": "dock.panel.left"})["geometry"]["w"])
                > panel_w_before
            ),
            description="unpinned left overlay resized wider",
        )

        # Clicking outside unpinned overlay auto-dismisses it.
        client.click({"ui_id": "workspace.canvas"}, pos=(900, 450), resolve_child=False)
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]) is False,
            description="clicking canvas dismissed unpinned overlay",
        )

        # Pin, move side via context menu, and reset_docks.
        client.click({"ui_id": "dock.rail_tab.channels"})
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["visible"]),
            description="channels reopened",
        )
        client.click({"ui_id": "dock.panel.left.pin"})
        client.wait_for_state(
            lambda s: bool(s["dock_states"]["channels"]["pinned"]) is True,
            description="left sidebar pinned",
        )
        client.right_click({"ui_id": "dock.rail_tab.channels"}, async_dispatch=True)
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="rail tab context menu opened",
        )
        client.trigger_action(text="Move to Right Sidebar")
        client.wait_for_state(
            lambda s: s["dock_states"]["channels"]["side"] == "right",
            description="channels moved to right sidebar",
        )
        client.trigger_action(ui_id="menu.view.reset_docks")
        client.wait_for_state(
            lambda s: (
                s["dock_states"]["channels"]["side"] == "left"
                and bool(s["dock_states"]["channels"]["pinned"]) is False
                and bool(s["dock_states"]["channels"]["visible"]) is False
            ),
            description="reset_docks restored channels dock",
        )

        # ProtocolFooter: health toggle + meta opens ProtocolInfoDialog.
        client.click({"ui_id": "status.health_toggle"})
        client.wait_for({"ui_id": "status.health_row", "visible_only": True})
        client.click({"ui_id": "status.health_toggle"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "status.health_row", "visible_only": False})[
                    "visible"
                ]
                is False
            ),
            description="health row collapsed",
        )
        client.click({"ui_id": "status.meta"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.protocol_info")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Audio cue headless safety: connect/disconnect, record, marker, stop.
        client.click({"ui_id": "shell.btn.connect"})
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") != "demo", "disconnected")
        client.click({"ui_id": "shell.btn.connect"})
        _wait_for_section(mcp, "connection", lambda c: c.get("mode") == "demo", "reconnected")
        _wait_until(
            lambda: bool(client.get_widget_info({"ui_id": "shell.btn.record"}).get("enabled")),
            description="record action enabled after reconnect",
        )
        client.trigger_action(ui_id="menu.rec.toggle")
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is True, "rec started")
        _wait_until(
            lambda: bool(client.get_widget_info({"ui_id": "shell.btn.mark"}).get("enabled")),
            description="mark action enabled while recording",
        )
        client.trigger_action(ui_id="menu.rec.mark")
        client.trigger_action(ui_id="menu.rec.toggle")
        _wait_for_section(mcp, "recording", lambda r: r.get("recording") is False, "rec stopped")

        # Save custom sound_scheme and sound_overrides in SettingsDialog.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.select_combo({"ui_id": "dialog.settings.sound_scheme"}, data="synth")
        client.click({"ui_id": "dialog.settings.configure_sounds_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.sound_overrides")
        client.select_combo({"class_name": "QComboBox", "scope": "modal", "index": 0}, data="off")
        client.select_combo({"class_name": "QComboBox", "scope": "modal", "index": 6}, data="synth")
        client.dialog_action("button", button="OK")
        client.wait_for_no_modal()
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        # ReplayTransportBar: empty state, replay.open, replay.events, scrubber pin click.
        client.trigger_action(ui_id="menu.rec.replay")
        client.wait_for({"ui_id": "replay.bar", "visible_only": True})
        assert client.get_widget_info({"ui_id": "replay.open"})["text"] == "Open Recording..."
        assert "No recording loaded" in str(
            client.get_widget_info({"ui_id": "replay.file"}).get("text", "")
        )
        client.click({"ui_id": "replay.open"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=replay_csv, accept=True)
        client.wait_for_no_modal()
        loaded = _wait_for_section(
            mcp, "replay", lambda r: r.get("active") is True, "replay opened via replay.open"
        )
        duration_s = float(loaded["duration_s"])

        client.wait_for({"ui_id": "replay.events", "visible_only": True})
        client.click({"ui_id": "replay.events"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.events")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _parse_mcp_json(
            mcp.call_tool("manage_markers", {"action": "add", "time_s": 10.0, "label": "Pin Jump"})
        )
        _parse_mcp_json(mcp.call_tool("control_replay", {"action": "seek", "position_s": 2.0}))
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", 0.0)) - 2.0) <= 0.4,
            "paused at 2.0s before pin click",
        )
        client.process_events(rounds=3)
        scrubber_geom = client.get_widget_info({"ui_id": "replay.scrubber"})["geometry"]
        sw, sh = int(scrubber_geom["w"]), int(scrubber_geom["h"])
        pin_x = round(4.0 + (10.0 / duration_s) * max(1.0, sw - 8.0))
        client.click({"ui_id": "replay.scrubber"}, pos=(pin_x, sh // 2), resolve_child=False)
        _wait_for_section(
            mcp,
            "replay",
            lambda r: abs(float(r.get("position_s", 0.0)) - 10.0) <= 0.6,
            "scrubber pin click jumped to 10.0s marker",
        )

        # Verify no OS audio or notification errors were logged.
        app_log = session1.expected_log_file.read_text(encoding="utf-8", errors="replace").lower()
        assert "traceback" not in app_log
        assert "afplay" not in app_log
        assert session1.stop(graceful=True, force=True) == 0
    finally:
        _dismiss_active_modal_if_any(session1)

    persisted = _read_settings_json(session1.settings_path)
    assert persisted["sound_scheme"] == "synth"
    assert persisted["sound_overrides"] == {"connect": "off", "marker": "synth"}

    restart_dir = tmp_path / "audio_restart"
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
    try:
        reopened = _read_settings_json(session2.settings_path)
        assert reopened["sound_scheme"] == "synth"
        assert reopened["sound_overrides"] == {"connect": "off", "marker": "synth"}
        session2.client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        session2.client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        session2.client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        assert (
            session2.client.get_widget_info({"ui_id": "dialog.settings.sound_scheme"})[
                "current_text"
            ]
            == "Synthesized tones"
        )
        session2.client.click(
            {"ui_id": "dialog.settings.configure_sounds_btn"},
            async_dispatch=True,
        )
        session2.client.wait_for_modal(ui_id="dialog.sound_overrides")
        assert (
            session2.client.get_widget_info(
                {"class_name": "QComboBox", "scope": "modal", "index": 0}
            )["current_text"]
            == "Off (Muted)"
        )
        assert (
            session2.client.get_widget_info(
                {"class_name": "QComboBox", "scope": "modal", "index": 6}
            )["current_text"]
            == "Synthesized tone"
        )
        session2.client.dialog_action("reject")
        session2.client.wait_for_no_modal()
        session2.client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        session2.client.dialog_action("reject", locator={"ui_id": "dialog.settings"})
        session2.client.wait_for_dialog_closed(ui_id="dialog.settings")
    finally:
        _dismiss_active_modal_if_any(session2)
