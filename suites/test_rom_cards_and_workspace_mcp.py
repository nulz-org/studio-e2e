"""Live E2E tests for ROM card option persistence, discrete 2D defaults, and workspace MCP."""

from __future__ import annotations

import json
import struct
import time
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_ROM_ID = "E2E_ROMCARD_8K"
_ROM_SIZE = 0x2000
_ROM_ID_ADDR = 0x0010
_RPM_AXIS_ADDR = 0x0120
_LOAD_AXIS_ADDR = 0x0140
_IGN_3D_ADDR = 0x0200
_BOOST_2D_ADDR = 0x0240
_GEAR_2D_ADDR = 0x0260


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP error result, got: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content
    return str(content[0].get("text") or "")


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for {description}")
        time.sleep(interval)


def _build_rom_card_options_fixture() -> tuple[dict[str, Any], bytes]:
    buf = bytearray(b"\xff" * _ROM_SIZE)
    id_bytes = _ROM_ID.encode("ascii")
    buf[_ROM_ID_ADDR : _ROM_ID_ADDR + len(id_bytes)] = id_bytes

    struct.pack_into(">4H", buf, _RPM_AXIS_ADDR, 1000, 2500, 4000, 6000)
    struct.pack_into(">4H", buf, _LOAD_AXIS_ADDR, 25, 50, 75, 100)
    struct.pack_into(
        ">16H",
        buf,
        _IGN_3D_ADDR,
        20,
        24,
        28,
        32,
        18,
        22,
        26,
        30,
        16,
        20,
        24,
        28,
        14,
        18,
        22,
        26,
    )
    struct.pack_into(">4H", buf, _BOOST_2D_ADDR, 1000, 1350, 1750, 1600)
    struct.pack_into(">4H", buf, _GEAR_2D_ADDR, 1200, 1500, 1700, 1800)

    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": _ROM_ID,
                    "internal_id_address": _ROM_ID_ADDR,
                    "internal_id_string": _ROM_ID,
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                    "ecu_id": _ROM_ID,
                    "make": "Nulz",
                    "model": "CardOptions",
                },
                "tables": [
                    {
                        "id": "ign_3d",
                        "name": "Ignition Map 3D",
                        "category": "Ignition",
                        "type": "3D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "address": _IGN_3D_ADDR,
                        "scaling": {
                            "units": "deg",
                            "expression": "x*0.5",
                            "to_raw": "x*2",
                            "format": "0.0",
                            "fine": 0.5,
                            "coarse": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "address": _RPM_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Engine RPM",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "address": _LOAD_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Engine Load",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "boost_2d",
                        "name": "Target Boost 2D",
                        "category": "Boost",
                        "type": "2D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "address": _BOOST_2D_ADDR,
                        "scaling": {
                            "units": "kPa",
                            "expression": "x*0.1",
                            "to_raw": "x*10",
                            "format": "0.0",
                            "fine": 1.0,
                            "coarse": 5.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "address": _RPM_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Engine RPM",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "gear_2d",
                        "name": "Gear Boost Limit 2D",
                        "category": "Boost",
                        "type": "2D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "address": _GEAR_2D_ADDR,
                        "scaling": {
                            "units": "kPa",
                            "expression": "x*0.1",
                            "to_raw": "x*10",
                            "format": "0.0",
                            "fine": 1.0,
                            "coarse": 5.0,
                        },
                        "x_axis": {
                            "kind": "static",
                            "address": None,
                            "storage_type": None,
                            "endian": "big",
                            "length": 4,
                            "name": "Gear",
                            "static_values": ["1st", "2nd", "3rd", "4th"],
                            "scaling": {
                                "units": "",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                ],
            }
        ],
    }
    return pack_doc, bytes(buf)


def _find_widget(ws_payload: dict[str, Any], tab_id: str, widget_id: str) -> dict[str, Any]:
    tabs = ws_payload["workspace"]["tabs"]
    tab = next(t for t in tabs if t["id"] == tab_id)
    return next(w for w in tab["widgets"] if w["id"] == widget_id)


def _wait_for_widget_options(
    mcp: Any,
    tab_id: str,
    widget_id: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    description: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    last_opts: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last_opts
        ws = _parse_tool_payload(mcp.call_tool("get_workspace", {"tab_id": tab_id}))
        widget = _find_widget(ws, tab_id, widget_id)
        raw_opts = widget.get("options")
        last_opts = dict(raw_opts) if isinstance(raw_opts, dict) else {}
        return predicate(last_opts)

    try:
        _wait_until(_check, timeout=timeout, description=description)
    except TimeoutError as exc:
        raise TimeoutError(f"{exc}; last_options={last_opts!r}") from exc
    return last_opts


def test_rom_cards_display_options_discrete_2d_live_sync_and_widget_editor_fallback(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify ROM 2D/3D display option sync, discrete 2D Table default, and offline editor."""
    pack_doc, rom_bytes = _build_rom_card_options_fixture()
    pack_path = tmp_path / "rom_card_options.romdef.json"
    rom_path = tmp_path / "rom_card_options.bin"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")
    rom_path.write_bytes(rom_bytes)

    session1 = studio_launcher(demo=False, no_auto_connect=True)
    client1 = session1.client
    mcp1 = session1.mcp_http()
    mcp1.initialize()

    # 1. Open ROM and verify list_rom_tables exposes x_axis_discrete / x_axis_kind / x_axis_unit.
    _parse_tool_payload(
        mcp1.call_tool(
            "open_rom_session",
            {"action": "open", "path": str(rom_path), "defs_path": str(pack_path)},
        )
    )
    listed = _parse_tool_payload(mcp1.call_tool("list_rom_tables"))
    by_id = {str(t["id"]): t for t in listed["tables"]}

    assert by_id["gear_2d"]["x_axis_discrete"] is True
    assert by_id["gear_2d"]["x_axis_kind"] == "static"
    assert by_id["gear_2d"]["x_axis_unit"] == ""

    assert by_id["boost_2d"]["x_axis_discrete"] is False
    assert by_id["boost_2d"]["x_axis_kind"] == "rom"
    assert by_id["boost_2d"]["x_axis_unit"] == "RPM"

    assert by_id["ign_3d"]["x_axis_discrete"] is False
    assert by_id["ign_3d"]["x_axis_kind"] == "rom"
    assert by_id["ign_3d"]["x_axis_unit"] == "RPM"

    # 2. Add discrete 2D, continuous 2D (both unset display_mode), and configured 3D ROM cards.
    tab_id = str(
        _parse_tool_payload(mcp1.call_tool("manage_tabs", {"action": "create", "name": "ROM UI"}))[
            "tab_id"
        ]
    )
    batch_res = _parse_tool_payload(
        mcp1.call_tool(
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab_id,
                "strict_position": True,
                "operations": [
                    {
                        "action": "add",
                        "type": "rom2d",
                        "title": "Discrete Gear 2D",
                        "x": 0,
                        "y": 0,
                        "w": 12,
                        "h": 7,
                        "options": {"table_id": "gear_2d"},
                    },
                    {
                        "action": "add",
                        "type": "rom2d",
                        "title": "Continuous Boost 2D",
                        "x": 12,
                        "y": 0,
                        "w": 12,
                        "h": 7,
                        "options": {"table_id": "boost_2d"},
                    },
                    {
                        "action": "add",
                        "type": "rom3d",
                        "title": "Ignition 3D",
                        "x": 0,
                        "y": 7,
                        "w": 14,
                        "h": 10,
                        "options": {
                            "table_id": "ign_3d",
                            "display_mode": "surface",
                            "heatmap": False,
                            "crosshair": False,
                            "trail": False,
                            "cell_overlay": "avg",
                            "fit_to_card": True,
                        },
                    },
                ],
            },
        )
    )
    gear_wid, boost_wid, ign_wid = (str(item["widget_id"]) for item in batch_res["results"])
    for wid in (gear_wid, boost_wid, ign_wid):
        client1.wait_for({"ui_id": f"card.{wid}", "visible_only": True})

    gear_card = {"ui_id": f"card.{gear_wid}"}
    boost_card = {"ui_id": f"card.{boost_wid}"}
    ign_card = {"ui_id": f"card.{ign_wid}"}

    # Discrete string-labeled 2D axis defaults to Table; continuous 2D defaults to Curve.
    gear_toggle = client1.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": gear_card})
    assert gear_toggle["checked"] is True
    assert gear_toggle["text"] == "Curve"
    assert (
        client1.get_widget_info(
            {"ui_id": "rom2d.table_canvas", "within": gear_card, "visible_only": False}
        )["visible"]
        is True
    )
    assert (
        client1.get_widget_info(
            {"ui_id": "rom2d.fit_btn", "within": gear_card, "visible_only": False}
        )["visible"]
        is True
    )

    boost_toggle = client1.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": boost_card})
    assert boost_toggle["checked"] is False
    assert boost_toggle["text"] == "Table"
    assert (
        client1.get_widget_info(
            {"ui_id": "rom2d.curve_canvas", "within": boost_card, "visible_only": False}
        )["visible"]
        is True
    )
    assert (
        client1.get_widget_info(
            {"ui_id": "rom2d.fit_btn", "within": boost_card, "visible_only": False}
        )["visible"]
        is False
    )

    # 3D card applied all persisted display options from MCP add.
    assert (
        client1.get_widget_info({"ui_id": "rom3d.surface_btn", "within": ign_card})["checked"]
        is True
    )
    assert (
        client1.get_widget_info(
            {"ui_id": "rom3d.surface_canvas", "within": ign_card, "visible_only": False}
        )["visible"]
        is True
    )
    assert (
        client1.get_widget_info({"ui_id": "rom3d.heat_btn", "within": ign_card})["checked"] is False
    )
    assert (
        client1.get_widget_info({"ui_id": "rom3d.cross_btn", "within": ign_card})["checked"]
        is False
    )
    assert (
        client1.get_widget_info({"ui_id": "rom3d.trail_btn", "within": ign_card})["checked"]
        is False
    )
    assert (
        client1.get_widget_info({"ui_id": "rom3d.hits_btn", "within": ign_card})["text"]
        == "Log Avg"
    )

    # 3. UI toolbar toggles persist options back into workspace state.
    client1.click({"ui_id": "rom2d.view_toggle_btn", "within": boost_card})
    client1.click({"ui_id": "rom2d.live_btn", "within": boost_card})
    client1.wait_for({"ui_id": "rom2d.fit_btn", "within": boost_card, "visible_only": True})
    client1.click({"ui_id": "rom2d.fit_btn", "within": boost_card})
    boost_opts = _wait_for_widget_options(
        mcp1,
        tab_id,
        boost_wid,
        lambda o: (
            o.get("display_mode") == "table"
            and o.get("crosshair") is False
            and o.get("fit_to_card") is True
        ),
        description="Rom2D toolbar toggles persisted to workspace",
    )
    assert boost_opts["table_id"] == "boost_2d"

    client1.click({"ui_id": "rom3d.surface_btn", "within": ign_card})
    client1.click({"ui_id": "rom3d.heat_btn", "within": ign_card})
    client1.click({"ui_id": "rom3d.hits_btn", "within": ign_card})
    ign_opts = _wait_for_widget_options(
        mcp1,
        tab_id,
        ign_wid,
        lambda o: (
            o.get("display_mode") == "table"
            and o.get("heatmap") is True
            and o.get("cell_overlay") == "off"
        ),
        description="Rom3D toolbar toggles persisted to workspace",
    )
    assert ign_opts["fit_to_card"] is True
    assert (
        client1.get_widget_info({"ui_id": "rom3d.hits_btn", "within": ign_card})["text"]
        == "Hits:Off"
    )

    # 4. MCP manage_widgets(update) live-syncs Qt UI cards immediately, including display_mode=None.
    _parse_tool_payload(
        mcp1.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_id,
                "widget_id": gear_wid,
                "options": {"display_mode": "curve", "crosshair": False},
            },
        )
    )
    _wait_until(
        lambda: (
            client1.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": gear_card})[
                "checked"
            ]
            is False
            and client1.get_widget_info({"ui_id": "rom2d.live_btn", "within": gear_card})["checked"]
            is False
        ),
        description="gear_2d card live-synced to curve + crosshair=False via MCP",
    )

    # Reset display_mode=None on both 2D cards: discrete -> Table, continuous -> Curve.
    _parse_tool_payload(
        mcp1.call_tool(
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab_id,
                "operations": [
                    {
                        "action": "update",
                        "widget_id": gear_wid,
                        "options": {"display_mode": None, "fit_to_card": True},
                    },
                    {
                        "action": "update",
                        "widget_id": boost_wid,
                        "options": {"display_mode": None},
                    },
                    {
                        "action": "update",
                        "widget_id": ign_wid,
                        "options": {
                            "display_mode": "table",
                            "heatmap": False,
                            "crosshair": True,
                            "trail": True,
                            "cell_overlay": "hits",
                            "fit_to_card": False,
                        },
                    },
                ],
            },
        )
    )
    _wait_until(
        lambda: (
            client1.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": gear_card})[
                "checked"
            ]
            is True
            and client1.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": boost_card})[
                "checked"
            ]
            is False
            and client1.get_widget_info({"ui_id": "rom3d.cross_btn", "within": ign_card})["checked"]
            is True
            and client1.get_widget_info({"ui_id": "rom3d.trail_btn", "within": ign_card})["checked"]
            is True
            and client1.get_widget_info({"ui_id": "rom3d.heat_btn", "within": ign_card})["checked"]
            is False
            and client1.get_widget_info({"ui_id": "rom3d.hits_btn", "within": ign_card})["text"]
            == "Hits"
            and client1.get_widget_info({"ui_id": "rom3d.fit_btn", "within": ign_card})["checked"]
            is False
        ),
        description="ROM cards live-synced after MCP display_mode reset and Rom3D update",
    )

    # Persist non-default options on gear_2d and ign_3d before cold restart to verify preservation.
    _parse_tool_payload(
        mcp1.call_tool(
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab_id,
                "operations": [
                    {
                        "action": "update",
                        "widget_id": gear_wid,
                        "options": {
                            "display_mode": "table",
                            "crosshair": False,
                            "fit_to_card": True,
                        },
                    },
                    {
                        "action": "update",
                        "widget_id": ign_wid,
                        "options": {
                            "display_mode": "surface",
                            "heatmap": False,
                            "crosshair": False,
                            "trail": False,
                            "cell_overlay": "avg",
                            "fit_to_card": True,
                        },
                    },
                ],
            },
        )
    )
    ws_before_restart = _parse_tool_payload(mcp1.call_tool("get_workspace", {"tab_id": tab_id}))
    assert "display_mode" not in _find_widget(ws_before_restart, tab_id, boost_wid)["options"]

    settings_path1 = session1.settings_path
    assert session1.stop(graceful=True, force=True) == 0
    persisted1 = json.loads(settings_path1.read_text(encoding="utf-8"))

    # 5. Cold restart without an open ROM -> verify non-default options survive and
    # WidgetEditorDialog preserves offline table_id ("gear_2d (not in open ROM)") on Save.
    restart_dir = tmp_path / "restart_offline_rom_cards"
    restart_overrides = json.loads(json.dumps(persisted1))
    restart_overrides["logs_dir"] = str(restart_dir / "logs")
    restart_overrides["last_rom_path"] = ""
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_dir,
        demo=False,
        no_auto_connect=True,
        settings_overrides=restart_overrides,
    )
    client2 = session2.client
    mcp2 = session2.mcp_http()
    mcp2.initialize()

    assert _parse_tool_payload(mcp2.call_tool("get_rom_info"))["loaded"] is False

    ws2 = _parse_tool_payload(mcp2.call_tool("get_workspace", {"tab_id": tab_id}))
    gear_after_restart = _find_widget(ws2, tab_id, gear_wid)
    assert gear_after_restart["options"]["table_id"] == "gear_2d"
    assert gear_after_restart["options"]["display_mode"] == "table"
    assert gear_after_restart["options"]["crosshair"] is False
    assert gear_after_restart["options"]["fit_to_card"] is True

    ign_after_restart = _find_widget(ws2, tab_id, ign_wid)
    assert ign_after_restart["options"]["display_mode"] == "surface"
    assert ign_after_restart["options"]["heatmap"] is False
    assert ign_after_restart["options"]["crosshair"] is False
    assert ign_after_restart["options"]["trail"] is False
    assert ign_after_restart["options"]["cell_overlay"] == "avg"
    assert ign_after_restart["options"]["fit_to_card"] is True

    # Verify live Qt toolbar state matches persisted non-default options with no ROM open.
    client2.wait_for({"ui_id": f"card.{gear_wid}", "visible_only": True})
    client2.wait_for({"ui_id": f"card.{ign_wid}", "visible_only": True})
    assert (
        client2.get_widget_info({"ui_id": "rom2d.view_toggle_btn", "within": gear_card})["checked"]
        is True
    )
    assert (
        client2.get_widget_info({"ui_id": "rom2d.live_btn", "within": gear_card})["checked"]
        is False
    )
    assert (
        client2.get_widget_info({"ui_id": "rom2d.fit_btn", "within": gear_card})["checked"] is True
    )
    assert (
        client2.get_widget_info({"ui_id": "rom3d.surface_btn", "within": ign_card})["checked"]
        is True
    )
    assert (
        client2.get_widget_info({"ui_id": "rom3d.heat_btn", "within": ign_card})["checked"] is False
    )
    assert (
        client2.get_widget_info({"ui_id": "rom3d.cross_btn", "within": ign_card})["checked"]
        is False
    )
    assert (
        client2.get_widget_info({"ui_id": "rom3d.trail_btn", "within": ign_card})["checked"]
        is False
    )
    assert (
        client2.get_widget_info({"ui_id": "rom3d.hits_btn", "within": ign_card})["text"]
        == "Log Avg"
    )
    ign_fit_info = client2.get_widget_info(
        {"ui_id": "rom3d.fit_btn", "within": ign_card, "visible_only": False}
    )
    assert ign_fit_info["checked"] is True
    assert ign_fit_info["visible"] is False

    # Open WidgetEditorDialog for gear_2d via card menu while no ROM is open.
    client2.wait_for({"ui_id": f"card.{gear_wid}.menu", "visible_only": True})
    client2.click({"ui_id": f"card.{gear_wid}.menu"}, async_dispatch=True)
    client2.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description="ROM card menu opened",
    )
    client2.trigger_action(text="Widget Settings...", async_dispatch=True)
    client2.wait_for_modal(ui_id="dialog.widget_editor")

    rom_combo = client2.get_widget_info(
        {
            "class_name": "QComboBox",
            "within": {"ui_id": "dialog.widget_editor.options_stack"},
            "visible_only": True,
        }
    )
    assert rom_combo["current_text"] == "gear_2d (not in open ROM)"

    client2.set_text({"ui_id": "dialog.widget_editor.title"}, "Gear Offline Preserved")
    client2.click({"ui_id": "dialog.widget_editor.save_btn"})
    client2.wait_for_no_modal()

    ws2_saved = _parse_tool_payload(mcp2.call_tool("get_workspace", {"tab_id": tab_id}))
    gear_saved = _find_widget(ws2_saved, tab_id, gear_wid)
    assert gear_saved["title"] == "Gear Offline Preserved"
    assert gear_saved["options"]["table_id"] == "gear_2d"
    assert gear_saved["options"]["display_mode"] == "table"
    assert gear_saved["options"]["crosshair"] is False
    assert gear_saved["options"]["fit_to_card"] is True


def test_mcp_workspace_scoping_strict_position_replace_layout_and_validation(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify get_workspace scoping, widget_catalog hints, strict_position, and replace_layout."""
    session = studio_launcher(demo=True, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    # 1. Full get_workspace exposes widget_catalog min/sizing_hint and dynamic grid bounds.
    full_ws = _parse_tool_payload(mcp.call_tool("get_workspace"))
    assert full_ws["grid_min_cols"] == 28
    assert full_ws["grid_max_cols"] >= 112
    assert isinstance(full_ws["tab_grid_cols"], dict)
    catalog = {entry["type"]: entry for entry in full_ws["widget_catalog"]}
    for rom_type, exp_min in (("rom2d", [6, 5]), ("rom3d", [8, 6]), ("romparams", [6, 5])):
        assert catalog[rom_type]["min"] == exp_min
        assert isinstance(catalog[rom_type].get("sizing_hint"), str)
        assert catalog[rom_type]["sizing_hint"].strip()
    assert "display_mode" in catalog["rom2d"]["options"]
    assert "cell_overlay" in catalog["rom3d"]["options"]

    # 2. Scoped get_workspace (active_only / tab_id) and error contracts.
    tab_a = str(
        _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "create", "name": "ScopeA"}))[
            "tab_id"
        ]
    )
    tab_b = str(
        _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "create", "name": "ScopeB"}))[
            "tab_id"
        ]
    )
    _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": tab_b}))

    active_scoped = _parse_tool_payload(mcp.call_tool("get_workspace", {"active_only": True}))
    assert active_scoped["scoped"] is True
    assert active_scoped["tab_id"] == tab_b
    assert active_scoped["tabs_count"] >= 3
    assert [t["id"] for t in active_scoped["workspace"]["tabs"]] == [tab_b]
    assert "widget_catalog" not in active_scoped
    assert "presets" not in active_scoped

    tab_a_scoped = _parse_tool_payload(mcp.call_tool("get_workspace", {"tab_id": tab_a}))
    assert tab_a_scoped["scoped"] is True
    assert tab_a_scoped["tab_id"] == tab_a
    assert [t["id"] for t in tab_a_scoped["workspace"]["tabs"]] == [tab_a]

    both_err = _tool_error_text(
        mcp.call_tool("get_workspace", {"tab_id": tab_a, "active_only": True})
    )
    assert "either tab_id or active_only" in both_err.lower()

    unknown_ws_err = _tool_error_text(
        mcp.call_tool("get_workspace", {"tab_id": "tab-does-not-exist"})
    )
    assert "unknown tab_id" in unknown_ws_err.lower()

    unknown_mut_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {"action": "add", "tab_id": "tab-does-not-exist", "type": "note"},
        )
    )
    assert "unknown tab_id" in unknown_mut_err.lower()

    # 3. rect feedback on add/update/duplicate, strict_position collision rejection, and batch swap.
    add_res = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab_a,
                "type": "rom3d",
                "title": "Strict3D",
                "x": 0,
                "y": 0,
                "w": 10,
                "h": 6,
                "strict_position": True,
                "options": {
                    "table_id": "ign_3d",
                    "display_mode": "surface",
                    "heatmap": False,
                    "trail": False,
                    "cell_overlay": "avg",
                },
            },
        )
    )
    w1 = str(add_res["widget_id"])
    assert add_res["rect"] == {"x": 0, "y": 0, "w": 10, "h": 6}

    upd_res = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_a,
                "widget_id": w1,
                "x": 2,
                "y": 1,
                "w": 10,
                "h": 6,
            },
        )
    )
    assert upd_res["rect"] == {"x": 2, "y": 1, "w": 10, "h": 6}

    dup_res = _parse_tool_payload(
        mcp.call_tool("manage_widgets", {"action": "duplicate", "tab_id": tab_a, "widget_id": w1})
    )
    w_dup = str(dup_res["widget_id"])
    assert isinstance(dup_res.get("rect"), dict)
    assert set(dup_res["rect"]) == {"x", "y", "w", "h"}
    assert dup_res["rect"]["w"] == 10 and dup_res["rect"]["h"] == 6

    # strict_position requires explicit x/y and rejects overlaps without silent relocation.
    no_xy_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab_a,
                "type": "note",
                "strict_position": True,
            },
        )
    )
    assert "explicit integer" in no_xy_err.lower()

    overlap_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab_a,
                "type": "note",
                "x": 4,
                "y": 2,
                "w": 6,
                "h": 5,
                "strict_position": True,
            },
        )
    )
    assert "overlap" in overlap_err.lower()

    # Invalid ROM card options are rejected cleanly.
    bad_mode_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_a,
                "widget_id": w1,
                "options": {"display_mode": "wireframe"},
            },
        )
    )
    assert "display_mode" in bad_mode_err

    bad_bool_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_a,
                "widget_id": w1,
                "options": {"crosshair": "yes"},
            },
        )
    )
    assert "boolean" in bad_bool_err.lower()

    # Cross-type update rom3d -> rom2d keeps table_id and strips rom3d-only options.
    _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_a,
                "widget_id": w1,
                "type": "rom2d",
                "options": {"display_mode": "table"},
            },
        )
    )
    w1_after_xtype = _find_widget(
        _parse_tool_payload(mcp.call_tool("get_workspace", {"tab_id": tab_a})),
        tab_a,
        w1,
    )
    assert w1_after_xtype["type"] == "rom2d"
    assert w1_after_xtype["options"]["table_id"] == "ign_3d"
    assert w1_after_xtype["options"]["display_mode"] == "table"
    for stripped in ("heatmap", "trail", "cell_overlay"):
        assert stripped not in w1_after_xtype["options"]

    # strict_position=True batch performs end-of-batch collision check (allows vacate + occupy).
    batch_swap = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab_a,
                "strict_position": True,
                "operations": [
                    {"action": "remove", "widget_id": w_dup},
                    {"action": "update", "widget_id": w1, "x": 12, "y": 1, "w": 10, "h": 6},
                    {
                        "action": "add",
                        "type": "note",
                        "title": "ClaimedOldSlot",
                        "x": 2,
                        "y": 1,
                        "w": 10,
                        "h": 6,
                        "options": {"markdown": "end-of-batch verified"},
                    },
                ],
            },
        )
    )
    assert batch_swap["count"] == 3
    w_claimed = str(batch_swap["results"][2]["widget_id"])
    assert batch_swap["results"][2]["rect"] == {"x": 2, "y": 1, "w": 10, "h": 6}

    # 4. Atomic replace_layout: preserve + update existing, create new (>28 cols), remove rest.
    rep_res = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "replace_layout",
                "tab_id": tab_a,
                "widgets": [
                    {
                        "widget_id": w1,
                        "title": "PreservedRom2D",
                        "x": 0,
                        "y": 0,
                        "w": 12,
                        "h": 6,
                    },
                    {
                        "type": "note",
                        "title": "WideGridNote",
                        "x": 28,
                        "y": 0,
                        "w": 8,
                        "h": 6,
                        "options": {"markdown": "dynamic grid width"},
                    },
                ],
            },
        )
    )
    assert rep_res["action"] == "replace_layout"
    assert rep_res["count"] == 2
    assert rep_res["grid_cols"] == 36
    assert rep_res["removed_widget_ids"] == [w_claimed]
    assert rep_res["widgets"][0]["widget_id"] == w1
    assert rep_res["widgets"][0]["preserved"] is True
    assert rep_res["widgets"][0]["rect"] == {"x": 0, "y": 0, "w": 12, "h": 6}
    assert rep_res["widgets"][1]["preserved"] is False
    assert rep_res["widgets"][1]["rect"] == {"x": 28, "y": 0, "w": 8, "h": 6}
    w_wide = str(rep_res["widgets"][1]["widget_id"])

    # Overlapping or duplicate widget_id in replace_layout fails atomically without mutating tab.
    rep_overlap_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "replace_layout",
                "tab_id": tab_a,
                "widgets": [
                    {"widget_id": w1, "x": 0, "y": 0, "w": 10, "h": 6},
                    {"type": "note", "x": 5, "y": 2, "w": 8, "h": 5},
                ],
            },
        )
    )
    assert "overlap" in rep_overlap_err.lower()

    rep_dup_err = _tool_error_text(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "replace_layout",
                "tab_id": tab_a,
                "widgets": [
                    {"widget_id": w1, "x": 0, "y": 0, "w": 8, "h": 5},
                    {"widget_id": w1, "x": 10, "y": 0, "w": 8, "h": 5},
                ],
            },
        )
    )
    assert "duplicate widget_id" in rep_dup_err.lower()

    ws_final = _parse_tool_payload(mcp.call_tool("get_workspace", {"tab_id": tab_a}))
    final_ids = [w["id"] for w in ws_final["workspace"]["tabs"][0]["widgets"]]
    assert final_ids == [w1, w_wide]
    assert ws_final["grid_cols"] == 36

    # 5. Switch to tab_a and verify live Qt cards reflect cross-type rebuild and replace_layout.
    _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": tab_a}))
    client = session.client
    w1_card = {"ui_id": f"card.{w1}"}
    client.wait_for({"ui_id": f"card.{w1}", "visible_only": True})
    client.wait_for({"ui_id": "rom2d.view_toggle_btn", "within": w1_card, "visible_only": True})
    assert (
        client.query({"ui_id": "rom3d.surface_btn", "within": w1_card, "visible_only": False}).get(
            "matches"
        )
        == []
    )
    client.wait_for({"ui_id": f"card.{w_wide}", "visible_only": True})
    client.wait_gone({"ui_id": f"card.{w_claimed}", "visible_only": False})
