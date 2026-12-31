"""Live out-of-process E2E tests for cross-ROM and same-ROM compare workflows."""

from __future__ import annotations

import json
import math
import struct
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.bridge_client import BridgeError
from suites._search_helpers import commit_dock_search
from suites.test_rom_overlays_and_sdk_v15 import _BASE_XMLID as _OVL_BASE_XMLID
from suites.test_rom_overlays_and_sdk_v15 import _LAB_PLUGINS_DIR as _OVL_LAB_PLUGINS_DIR
from suites.test_rom_overlays_and_sdk_v15 import _OVERLAY_PLUGIN_ID as _OVL_PLUGIN_ID
from suites.test_rom_overlays_and_sdk_v15 import _build_overlay_fixture_images

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_ROM_SIZE = 0x400
_ID_ADDR = 0x0010
_ROM_A_ID = "E2E_CMP_A"
_ROM_B_ID = "E2E_CMP_B"


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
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
    timeout: float = 12.0,
    poll_interval: float = 0.08,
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


def _ensure_rom_tree_visible(client: BridgeClient) -> None:
    matches = client.query({"ui_id": "dock.rom_tree"}, limit=1).get("matches", [])
    if not matches:
        client.click({"ui_id": "dock.rail_tab.rom_tree"})
        client.wait_for({"ui_id": "dock.rom_tree"})


def _find_card_id(client: BridgeClient, title_contains: str) -> str:
    res = client.query({"ui_id_prefix": "card."}, limit=200)
    matches = res.get("matches", [])
    needle = title_contains.lower()
    for match in matches:
        uid = str(match.get("ui_id", ""))
        if uid.endswith(".title") and needle in str(match.get("text", "")).lower():
            return uid.removeprefix("card.").removesuffix(".title")
    raise AssertionError(f"Could not find card title containing {title_contains!r}: {matches!r}")


def _read_table(mcp: Any, table_id: str, *, mode: str = "current") -> list[list[float]]:
    payload = _parse_tool_payload(
        mcp.call_tool("read_rom_table", {"table_id": table_id, "mode": mode})
    )
    return [[float(v) for v in row] for row in payload["values"]]


def _wait_table_cell(
    mcp: Any,
    table_id: str,
    expected: float,
    *,
    row: int = 0,
    col: int = 0,
    tol: float = 0.05,
    description: str = "table cell value",
) -> None:
    _wait_until(
        lambda: math.isclose(_read_table(mcp, table_id)[row][col], expected, abs_tol=tol),
        timeout=10.0,
        description=description,
    )


def _select_view_mode_via_btn(client: BridgeClient, btn_ui_id: str, action_text: str) -> None:
    client.click({"ui_id": btn_ui_id}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description=f"view mode popup for {btn_ui_id}",
    )
    client.trigger_action(text=action_text)
    client.wait_for_state(
        lambda s: s.get("active_popup") is None,
        description=f"view mode popup closed after {action_text!r}",
    )


def _read_clipboard_via_search_box(client: BridgeClient) -> str:
    """Paste the current Qt clipboard into the ROM tree search box and return its text."""
    _ensure_rom_tree_visible(client)
    search_loc = {"ui_id": "dock.rom_tree.search"}
    client.set_text(search_loc, "")
    client.click(search_loc)
    client.key_press("v", modifiers=["ctrl"], locator=search_loc)
    client.process_events(rounds=2)
    pasted = str(client.get_widget_info(search_loc).get("text", ""))
    client.set_text(search_loc, "")
    client.process_events(rounds=2)
    return pasted


def _build_compare_fixture_pack() -> tuple[dict[str, Any], bytes, bytes]:
    def _rom_doc(
        xmlid: str,
        *,
        base_addr: int,
        big_expr: str,
        big_to_raw: str,
        ratio_unit: str,
        boost_unit: str,
        include_primary_only: bool,
    ) -> dict[str, Any]:
        tables: list[dict[str, Any]] = [
            {
                "id": f"{xmlid.lower()}_big_3d",
                "name": "Big Delta Map",
                "category": "Fuel",
                "type": "3D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 3,
                "size_y": 2,
                "address": base_addr + 0x00,
                "scaling": {
                    "units": "RPM",
                    "expression": big_expr,
                    "to_raw": big_to_raw,
                    "format": "0",
                    "fine": 50.0,
                    "coarse": 250.0,
                },
                "x_axis": {
                    "kind": "rom",
                    "address": base_addr + 0x20,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 3,
                    "name": "Engine RPM",
                    "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                },
                "y_axis": {
                    "kind": "rom",
                    "address": base_addr + 0x30,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 2,
                    "name": "Load",
                    "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
                },
            },
            {
                "id": f"{xmlid.lower()}_ratio_2d",
                "name": "Torque Ratio",
                "category": "Torque",
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 4,
                "size_y": 1,
                "address": base_addr + 0x40,
                "scaling": {
                    "units": ratio_unit,
                    "expression": "x*0.01",
                    "to_raw": "x*100",
                    "format": "0.00",
                    "fine": 0.05,
                    "coarse": 0.25,
                },
                "x_axis": {
                    "kind": "rom",
                    "address": base_addr + 0x50,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 4,
                    "name": "Engine RPM",
                    "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                },
            },
            {
                "id": f"{xmlid.lower()}_axis_only_2d",
                "name": "Axis Only Curve",
                "category": "Idle",
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 3,
                "size_y": 1,
                "address": base_addr + 0x60,
                "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                "x_axis": {
                    "kind": "rom",
                    "address": base_addr + 0x70,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 3,
                    "name": "Coolant",
                    "scaling": {"units": "C", "expression": "x", "to_raw": "x", "format": "0"},
                },
            },
            {
                "id": f"{xmlid.lower()}_rev_limit",
                "name": "Rev Limit",
                "category": "Limiters",
                "type": "1D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": base_addr + 0x80,
                "scaling": {
                    "units": "RPM",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                    "fine": 50.0,
                },
            },
            {
                "id": f"{xmlid.lower()}_identical",
                "name": "Identical Scalar",
                "category": "Limiters",
                "type": "1D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": base_addr + 0x84,
                "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
            },
            {
                "id": f"{xmlid.lower()}_cruise_sw",
                "name": "Cruise Switch",
                "category": "Switches",
                "type": "Switch",
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": base_addr + 0x88,
                "states": [
                    {"name": "Disabled", "data": "00"},
                    {"name": "Enabled", "data": "01"},
                ],
            },
            {
                "id": f"{xmlid.lower()}_dtc_mask",
                "name": "DTC Mask",
                "category": "Switches",
                "type": "BitwiseSwitch",
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": base_addr + 0x8C,
                "bits": [
                    {"name": "P0001", "position": 0},
                    {"name": "P0002", "position": 1},
                    {"name": "P0003", "position": 2},
                    {"name": "P0004", "position": 3},
                ],
            },
            {
                "id": f"{xmlid.lower()}_boost_incompat",
                "name": "Boost Target",
                "category": "Boost",
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 2,
                "size_y": 1,
                "address": base_addr + 0x98,
                "scaling": {
                    "units": boost_unit,
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
                "x_axis": {
                    "kind": "rom",
                    "address": base_addr + 0xA0,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 2,
                    "name": "Engine RPM",
                    "scaling": {
                        "units": "RPM",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                },
            },
        ]
        if include_primary_only:
            tables.append(
                {
                    "id": f"{xmlid.lower()}_primary_only",
                    "name": "Primary Only Scalar",
                    "category": "Limiters",
                    "type": "1D",
                    "storage_type": "uint16",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": base_addr + 0x90,
                    "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                }
            )
        return {
            "rom_id": {
                "xmlid": xmlid,
                "internal_id_address": _ID_ADDR,
                "internal_id_string": xmlid,
                "file_size": _ROM_SIZE,
                "endian": "big",
                "ecu_id": xmlid,
                "make": "Nulz",
                "model": "CompareFixture",
            },
            "tables": tables,
        }

    pack = {
        "schema_version": 1,
        "roms": [
            _rom_doc(
                _ROM_A_ID,
                base_addr=0x0100,
                big_expr="x",
                big_to_raw="x",
                ratio_unit="ratio",
                boost_unit="psi",
                include_primary_only=True,
            ),
            _rom_doc(
                _ROM_B_ID,
                base_addr=0x0240,
                big_expr="x*2",
                big_to_raw="x/2",
                ratio_unit="ratio [cand]",
                boost_unit="kPa",
                include_primary_only=False,
            ),
        ],
    }

    buf_a = bytearray(b"\xff" * _ROM_SIZE)
    buf_a[_ID_ADDR : _ID_ADDR + len(_ROM_A_ID)] = _ROM_A_ID.encode("ascii")
    # ROM A tables at base 0x0100.
    struct.pack_into(">6H", buf_a, 0x0100, 1000, 2000, 3000, 4000, 5000, 6000)
    struct.pack_into(">3H", buf_a, 0x0120, 1000, 3000, 5000)
    struct.pack_into(">2H", buf_a, 0x0130, 20, 80)
    struct.pack_into(">4H", buf_a, 0x0140, 100, 150, 200, 250)  # 1.00, 1.50, 2.00, 2.50
    struct.pack_into(">4H", buf_a, 0x0150, 1000, 2500, 4000, 6000)
    struct.pack_into(">3H", buf_a, 0x0160, 750, 850, 950)
    struct.pack_into(">3H", buf_a, 0x0170, 20, 60, 90)
    struct.pack_into(">H", buf_a, 0x0180, 6800)
    struct.pack_into(">H", buf_a, 0x0184, 5000)
    buf_a[0x0188] = 0x00  # Disabled
    buf_a[0x018C] = 0x03  # P0001 + P0002 ON
    struct.pack_into(">H", buf_a, 0x0190, 4200)
    struct.pack_into(">2H", buf_a, 0x0198, 12, 18)
    struct.pack_into(">2H", buf_a, 0x01A0, 2000, 4000)

    buf_b = bytearray(b"\xff" * _ROM_SIZE)
    buf_b[_ID_ADDR : _ID_ADDR + len(_ROM_B_ID)] = _ROM_B_ID.encode("ascii")
    # ROM B tables at relocated base 0x0240 with x*2 scaling on Big Delta Map.
    # Eng values: 2200, 2000, 3000, 4000, 5000, 7500 -> deltas -1200 and -1500.
    struct.pack_into(">6H", buf_b, 0x0240, 1100, 1000, 1500, 2000, 2500, 3750)
    struct.pack_into(">3H", buf_b, 0x0260, 1200, 3000, 5000)  # X[0] differs!
    struct.pack_into(">2H", buf_b, 0x0270, 20, 80)
    struct.pack_into(">4H", buf_b, 0x0280, 100, 175, 225, 250)  # 1.00, 1.75, 2.25, 2.50
    struct.pack_into(">4H", buf_b, 0x0290, 1000, 2500, 4000, 6000)
    struct.pack_into(">3H", buf_b, 0x02A0, 750, 850, 950)  # Same cells
    struct.pack_into(">3H", buf_b, 0x02B0, 25, 60, 95)  # X axis differs only!
    struct.pack_into(">H", buf_b, 0x02C0, 7200)  # +400 higher in B => delta -400
    struct.pack_into(">H", buf_b, 0x02C4, 5000)  # Identical
    buf_b[0x02C8] = 0x01  # Enabled
    buf_b[0x02CC] = 0x05  # P0001 + P0003 ON -> 2/4 bits differ (P0002, P0003)
    struct.pack_into(">2H", buf_b, 0x02D8, 80, 125)
    struct.pack_into(">2H", buf_b, 0x02E0, 2500, 4500)  # Incompatible psi vs kPa + different X

    return pack, bytes(buf_a), bytes(buf_b)


def test_cross_rom_compare_from_single_bin_tree_filters_and_diff_dialog(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    pack, raw_a, raw_b = _build_compare_fixture_pack()
    pack_path = tmp_path / "compare_pack.json"
    rom_a_path = tmp_path / "rom_a.bin"
    rom_b_path = tmp_path / "rom_b.bin"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    rom_a_path.write_bytes(raw_a)
    rom_b_path.write_bytes(raw_b)

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session, "menu.rom.load_defs", pack_path, toast_substring=pack_path.name
        )
        _open_file_via_menu(
            session, "menu.rom.open", rom_a_path, toast_substring=f"Loaded ROM {_ROM_A_ID}"
        )
        _ensure_rom_tree_visible(client)

        # Single-click Compare loads a DIFFERENT ROM ID .bin cleanly with auto-definition match.
        client.click({"ui_id": "dock.rom_tree.compare_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_b_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(session, f"Comparing {_ROM_A_ID} against {_ROM_B_ID}")

        info_txt = str(
            client.get_widget_info(
                {"ui_id": "dock.rom_tree.info_label", "visible_only": False}
            ).get("text", "")
        )
        assert _ROM_B_ID in info_txt
        assert "diff" in info_txt.lower()

        diff_btn_txt = str(
            client.get_widget_info({"ui_id": "dock.rom_tree.diff_btn", "visible_only": False}).get(
                "text", ""
            )
        )
        assert diff_btn_txt == "Diff (6)"

        # Compare-only tree filter hides identical tables and keeps differing ones.
        client.wait_for({"ui_id": "dock.rom_tree.compare_diff_only_btn"})
        client.click({"ui_id": "dock.rom_tree.compare_diff_only_btn"})
        client.process_events(rounds=3)
        with pytest.raises(BridgeError):
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains="Identical Scalar",
                click=False,
            )
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Torque Ratio",
            click=False,
        )
        client.click({"ui_id": "dock.rom_tree.compare_diff_only_btn"})
        client.process_events(rounds=3)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Identical Scalar",
            click=False,
        )

        # Verify exact cross-ROM diff via MCP (including [cand] unit, axis-only, and multi-bit).
        diff_doc = _parse_tool_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        by_name = {str(t["name"]): t for t in diff_doc["tables"]}
        assert set(by_name) == {
            "Big Delta Map",
            "Torque Ratio",
            "Axis Only Curve",
            "Rev Limit",
            "Cruise Switch",
            "DTC Mask",
        }
        assert by_name["Big Delta Map"]["changed_cells"] == 2
        assert by_name["Big Delta Map"]["changed_axes"] == ["x"]
        assert by_name["Torque Ratio"]["changed_cells"] == 2
        assert by_name["Axis Only Curve"]["changed_cells"] == 0
        assert by_name["Axis Only Curve"]["changed_axes"] == ["x"]
        assert by_name["DTC Mask"]["changed_cells"] == 2
        assert by_name["DTC Mask"]["total_cells"] == 4

        # Incompatible-unit table (Boost Target: psi vs kPa, even with differing X axis)
        # is excluded from diff summary and must not offer Copy Table From Compare ROM.
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Boost Target",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="tree context menu open for incompatible Boost Target",
        )
        with pytest.raises(BridgeError):
            client.trigger_action(text="Copy Table From Compare ROM")
        client.key_press("escape", locator={"class_name": "QMenu", "scope": "popup"})
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="tree context menu dismissed for Boost Target",
        )

        # Open RomDiffSummaryDialog: sorting, search filter, clean deltas, Copy From Compare, Jump.
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 6

        # Click "Table" column header to verify interactive sorting updates row ordering.
        first_before = str(
            client.select_list_item(
                {"ui_id": "dialog.rom_diff.table"}, row=0, column=0, click=False
            ).get("text", "")
        )
        hdr_loc = {
            "within": {"ui_id": "dialog.rom_diff.table"},
            "class_name": "QHeaderView",
            "index": 0,
        }
        client.click(hdr_loc, pos=(40, 10))
        client.process_events(rounds=3)
        first_asc = str(
            client.select_list_item(
                {"ui_id": "dialog.rom_diff.table"}, row=0, column=0, click=False
            ).get("text", "")
        )
        client.click(hdr_loc, pos=(40, 10))
        client.process_events(rounds=3)
        first_desc = str(
            client.select_list_item(
                {"ui_id": "dialog.rom_diff.table"}, row=0, column=0, click=False
            ).get("text", "")
        )
        assert first_asc != first_desc
        assert first_asc == "Axis Only Curve" or first_desc == "Axis Only Curve"
        assert first_before

        # Big Delta Map row shows -1500/-1200 without scientific notation.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "Big Delta")
        client.process_events(rounds=3)
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 1
        delta_cell = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"},
            row=0,
            column=4,
            click=False,
        )
        delta_txt = str(delta_cell.get("text", ""))
        assert "-1500" in delta_txt
        assert "e+" not in delta_txt.lower()

        # Filter to Torque Ratio and Copy From Compare directly from dialog.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "Torque Ratio")
        client.process_events(rounds=3)
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 1
        client.select_list_item({"ui_id": "dialog.rom_diff.table"}, row=0, click=True)
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_diff.copy_from_compare_btn"}).get(
                "enabled"
            )
            is True
        )
        client.click({"ui_id": "dialog.rom_diff.copy_from_compare_btn"})
        _wait_table_cell(
            mcp,
            f"{_ROM_A_ID.lower()}_ratio_2d",
            1.75,
            row=0,
            col=1,
            tol=0.01,
            description="Torque Ratio copied from compare ROM",
        )
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "")
        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 5,
            description="Torque Ratio removed from compare diff after copy",
        )

        # Open Table (jump_btn) closes RomDiffSummaryDialog and opens the target table card.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "Axis Only Curve")
        client.process_events(rounds=3)
        client.select_list_item({"ui_id": "dialog.rom_diff.table"}, row=0, click=True)
        client.click({"ui_id": "dialog.rom_diff.jump_btn"})
        client.wait_for_no_modal()
        assert _find_card_id(client, "Axis Only Curve")
    finally:
        _dismiss_active_modal_if_any(session)


def test_compare_view_toolbar_sync_edit_locks_and_params_card(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    pack, raw_a, raw_b = _build_compare_fixture_pack()
    pack_path = tmp_path / "compare_pack.json"
    rom_a_path = tmp_path / "rom_a.bin"
    rom_b_path = tmp_path / "rom_b.bin"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    rom_a_path.write_bytes(raw_a)
    rom_b_path.write_bytes(raw_b)

    big_3d_id = f"{_ROM_A_ID.lower()}_big_3d"
    ratio_2d_id = f"{_ROM_A_ID.lower()}_ratio_2d"

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session, "menu.rom.load_defs", pack_path, toast_substring=pack_path.name
        )
        _open_file_via_menu(
            session, "menu.rom.open", rom_a_path, toast_substring=f"Loaded ROM {_ROM_A_ID}"
        )
        _ensure_rom_tree_visible(client)

        # Open 3D card, 2D card, and full ROM Parameters card.
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Big Delta Map",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom3d.view_mode_btn"})

        _ensure_rom_tree_visible(client)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Torque Ratio",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom2d.view_mode_btn"})

        client.trigger_action(ui_id="menu.rom.params")
        client.wait_for({"ui_id": "romparams.view_mode_btn"})

        card_3d_id = _find_card_id(client, "Big Delta Map")
        card_2d_id = _find_card_id(client, "Torque Ratio")
        params_card_id = _find_card_id(client, "ROM Parameters")

        # Load Compare ROM via menu.rom.compare.
        _open_file_via_menu(
            session,
            "menu.rom.compare",
            rom_b_path,
            toast_substring=f"Comparing {_ROM_A_ID} against {_ROM_B_ID}",
        )

        # RomParamsWidgetCard shows compare filter button, inspector Compare/delta, and bit marker.
        client.wait_for({"ui_id": "romparams.cmp_diff_only_btn"})
        client.click({"ui_id": "romparams.cmp_diff_only_btn"})
        client.process_events(rounds=3)
        ident_matches = client.query(
            {
                "within": {"ui_id": f"card.{params_card_id}"},
                "class_name": "QLabel",
                "text": "Identical Scalar",
            },
            limit=1,
        ).get("matches", [])
        assert not ident_matches

        rev_edit_loc = {
            "within": {"ui_id": f"card.{params_card_id}"},
            "class_name": "QLineEdit",
            "text": "6800",
        }
        client.wait_for(rev_edit_loc)
        client.click(rev_edit_loc)
        _wait_until(
            lambda: (
                "compare 7200"
                in str(
                    client.get_widget_info({"ui_id": "romparams.inspector"}).get("text", "")
                ).lower()
            ),
            description="params inspector shows Compare 7200 for Rev Limit",
        )
        insp_txt = str(client.get_widget_info({"ui_id": "romparams.inspector"}).get("text", ""))
        assert "-400" in insp_txt

        # Differing BitwiseSwitch bit displays [Cmp: ...] annotation.
        bit_matches = client.query(
            {
                "within": {"ui_id": f"card.{params_card_id}"},
                "class_name": "ClickableBitLabel",
                "text_contains": "[Cmp:",
            },
            limit=5,
        ).get("matches", [])
        assert len(bit_matches) >= 2

        # Make a local edit to Rev Limit in Current view so per-row rev_btn and undo history exist.
        client.click(rev_edit_loc)
        client.key_press("up", locator=rev_edit_loc)
        _wait_table_cell(
            mcp,
            f"{_ROM_A_ID.lower()}_rev_limit",
            6850.0,
            tol=1.0,
            description="Rev Limit stepped up to 6850 in Current view",
        )
        rev_btns_current = [
            m
            for m in client.query(
                {
                    "within": {"ui_id": f"card.{params_card_id}"},
                    "class_name": "QToolButton",
                    "visible_only": True,
                },
                limit=20,
            ).get("matches", [])
            if "revert" in str(m.get("tooltip", "")).lower()
        ]
        assert len(rev_btns_current) == 1

        # Switch to Delta view via table canvas context menu -> synchronizes 2D and Params cards.
        client.right_click({"ui_id": "rom3d.table_canvas"}, async_dispatch=True)
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="table canvas context menu open for Compare View",
        )
        client.trigger_action(text="View: Delta")
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="table context menu closed after View: Delta",
        )
        for btn_id in ("rom3d.view_mode_btn", "rom2d.view_mode_btn", "romparams.view_mode_btn"):
            assert str(client.get_widget_info({"ui_id": btn_id}).get("text", "")) == "Delta"
        for cid in (card_3d_id, card_2d_id):
            client.wait_for(
                {
                    "within": {"ui_id": f"card.{cid}"},
                    "class_name": "QLabel",
                    "text": "DELTA",
                }
            )

        # Per-row revert button is hidden in Delta view, scalar displays "-350" and blocks edits.
        rev_btns_delta = [
            m
            for m in client.query(
                {
                    "within": {"ui_id": f"card.{params_card_id}"},
                    "class_name": "QToolButton",
                    "visible_only": True,
                },
                limit=20,
            ).get("matches", [])
            if "revert" in str(m.get("tooltip", "")).lower()
        ]
        assert not rev_btns_delta
        rev_delta_loc = {
            "within": {"ui_id": f"card.{params_card_id}"},
            "class_name": "QLineEdit",
            "text": "-350",
        }
        client.wait_for(rev_delta_loc)
        client.click(rev_delta_loc)
        client.key_press("up", locator=rev_delta_loc)
        client.key_press("return", locator=rev_delta_loc)
        client.process_events(rounds=3)
        assert math.isclose(
            _read_table(mcp, f"{_ROM_A_ID.lower()}_rev_limit")[0][0], 6850.0, abs_tol=1.0
        )

        # Uncheck Cmp filter on Params card to inspect Primary Only Scalar (unavailable in ROM B).
        client.click({"ui_id": "romparams.cmp_diff_only_btn"})
        client.process_events(rounds=3)
        client.set_text({"ui_id": "romparams.search"}, "Primary Only")
        client.process_events(rounds=3)
        _wait_until(
            lambda: (
                f"not present in {_ROM_B_ID.lower()}"
                in str(
                    client.get_widget_info({"ui_id": "romparams.inspector"}).get("text", "")
                ).lower()
            ),
            description="params inspector explains table is not present in compare ROM",
        )
        client.set_text({"ui_id": "romparams.search"}, "")
        client.process_events(rounds=3)

        # Editing, Ctrl+Z undo, and Axis Setup ROM edits are locked in Delta view.
        before_3d = _read_table(mcp, big_3d_id)[0][0]
        client.click({"ui_id": "rom3d.table_canvas"})
        for _ in range(4):
            client.key_press("up", locator={"ui_id": "rom3d.table_canvas"})
            client.key_press("left", locator={"ui_id": "rom3d.table_canvas"})
        client.key_press("equal", locator={"ui_id": "rom3d.table_canvas"})
        client.key_press("return", locator={"ui_id": "rom3d.table_canvas"})
        client.key_press("z", modifiers=["ctrl"], locator={"ui_id": "rom3d.table_canvas"})
        client.process_events(rounds=3)
        assert client.get_state().get("active_modal") is None
        assert math.isclose(_read_table(mcp, big_3d_id)[0][0], before_3d, abs_tol=1e-4)
        assert math.isclose(
            _read_table(mcp, f"{_ROM_A_ID.lower()}_rev_limit")[0][0], 6850.0, abs_tol=1.0
        )

        # Verify actual Delta values via Copy TSV on 3D table cell (0,0) -> "-1200".
        client.key_press("c", modifiers=["ctrl"], locator={"ui_id": "rom3d.table_canvas"})
        assert _read_clipboard_via_search_box(client) == "-1200"

        # Axis Setup opened via X in Delta view disables ROM breakpoint unlock checkbox.
        client.key_press("x", locator={"ui_id": "rom3d.table_canvas"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_axis")
        assert (
            client.get_widget_info(
                {"ui_id": "dialog.rom_axis.unlock_edit_check", "visible_only": False}
            ).get("enabled")
            is False
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        before_2d = _read_table(mcp, ratio_2d_id)[0][0]
        client.click({"ui_id": "rom2d.curve_canvas"})
        client.key_press("up", locator={"ui_id": "rom2d.curve_canvas"})
        client.key_press("equal", locator={"ui_id": "rom2d.curve_canvas"})
        client.key_press("z", modifiers=["ctrl"], locator={"ui_id": "rom2d.curve_canvas"})
        client.process_events(rounds=3)
        assert math.isclose(_read_table(mcp, ratio_2d_id)[0][0], before_2d, abs_tol=1e-4)
        assert math.isclose(
            _read_table(mcp, f"{_ROM_A_ID.lower()}_rev_limit")[0][0], 6850.0, abs_tol=1.0
        )

        # Switch 2D card to Table view and verify actual Delta TSV values.
        client.click({"ui_id": "rom2d.view_toggle_btn"})
        client.wait_for({"ui_id": "rom2d.table_canvas"})
        client.click({"ui_id": "rom2d.table_canvas"})
        client.key_press("a", modifiers=["ctrl"], locator={"ui_id": "rom2d.table_canvas"})
        client.key_press("c", modifiers=["ctrl"], locator={"ui_id": "rom2d.table_canvas"})
        assert _read_clipboard_via_search_box(client) == "0.00\t-0.25\t-0.25\t0.00"

        # Switch to Compare view via 2D toolbar button: verify actual Compare values + 3D surface.
        _select_view_mode_via_btn(client, "rom2d.view_mode_btn", "View: Compare ROM")
        for cid in (card_3d_id, card_2d_id):
            client.wait_for(
                {
                    "within": {"ui_id": f"card.{cid}"},
                    "class_name": "QLabel",
                    "text": "CMP",
                }
            )
        client.click({"ui_id": "rom2d.table_canvas"})
        client.key_press("a", modifiers=["ctrl"], locator={"ui_id": "rom2d.table_canvas"})
        client.key_press("c", modifiers=["ctrl"], locator={"ui_id": "rom2d.table_canvas"})
        assert _read_clipboard_via_search_box(client) == "1.00\t1.75\t2.25\t2.50"
        client.click({"ui_id": "rom2d.view_toggle_btn"})
        client.wait_for({"ui_id": "rom2d.curve_canvas"})

        client.click({"ui_id": "rom3d.surface_btn"})
        client.wait_for({"ui_id": "rom3d.surface_canvas"})
        client.process_events(rounds=3)
        client.click({"ui_id": "rom3d.surface_btn"})
        client.wait_for({"ui_id": "rom3d.table_canvas"})

        # Switch to % Diff via Params toolbar button.
        _select_view_mode_via_btn(client, "romparams.view_mode_btn", "View: % Diff")
        for cid in (card_3d_id, card_2d_id):
            client.wait_for(
                {
                    "within": {"ui_id": f"card.{cid}"},
                    "class_name": "QLabel",
                    "text": "%DIFF",
                }
            )

        # Return to Current view via 3D toolbar button -> rev_btn returns and Ctrl+Z/editing work.
        _select_view_mode_via_btn(client, "rom3d.view_mode_btn", "View: Current")
        client.wait_gone(
            {"within": {"ui_id": f"card.{card_3d_id}"}, "class_name": "QLabel", "text": "%DIFF"}
        )
        rev_btns_back = [
            m
            for m in client.query(
                {
                    "within": {"ui_id": f"card.{params_card_id}"},
                    "class_name": "QToolButton",
                    "visible_only": True,
                },
                limit=20,
            ).get("matches", [])
            if "revert" in str(m.get("tooltip", "")).lower()
        ]
        assert len(rev_btns_back) == 1
        client.click({"ui_id": "rom3d.table_canvas"})
        client.key_press("z", modifiers=["ctrl"], locator={"ui_id": "rom3d.table_canvas"})
        _wait_table_cell(
            mcp,
            f"{_ROM_A_ID.lower()}_rev_limit",
            6800.0,
            tol=1.0,
            description="Ctrl+Z restored Rev Limit in Current view",
        )
        for _ in range(4):
            client.key_press("up", locator={"ui_id": "rom3d.table_canvas"})
            client.key_press("left", locator={"ui_id": "rom3d.table_canvas"})
        client.key_press("equal", locator={"ui_id": "rom3d.table_canvas"})
        _wait_table_cell(
            mcp,
            big_3d_id,
            before_3d + 50.0,
            row=0,
            col=0,
            tol=1.0,
            description="editing restored in Current view",
        )

        # Clear Compare resets buttons and hides compare-only filters.
        client.trigger_action(ui_id="menu.rom.clear_compare")
        client.wait_gone({"ui_id": "dock.rom_tree.compare_diff_only_btn"})
        client.wait_gone({"ui_id": "romparams.cmp_diff_only_btn"})
        info_after = str(
            client.get_widget_info(
                {"ui_id": "dock.rom_tree.info_label", "visible_only": False}
            ).get("text", "")
        )
        assert "compare:" not in info_after.lower()

        # Verify against-combo switches cleanly between Compare ROM and Stock in RomDiffSummary.
        _open_file_via_menu(
            session,
            "menu.rom.compare",
            rom_b_path,
            toast_substring=f"Comparing {_ROM_A_ID} against {_ROM_B_ID}",
        )
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 6
        client.select_combo({"ui_id": "dialog.rom_diff.against"}, data="stock")
        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 1,
            description="switching RomDiffSummary against to Stock shows 1 locally edited table",
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)


def test_same_rom_compare_axis_only_bitwise_and_tree_copy_from_compare(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    pack, raw_a, _raw_b = _build_compare_fixture_pack()
    raw_a_mod = bytearray(raw_a)
    # Modify X axis on Axis Only Curve, 3 bits on DTC Mask, and Rev Limit (6800 -> 7400).
    struct.pack_into(">H", raw_a_mod, 0x0170, 30)
    struct.pack_into(">H", raw_a_mod, 0x0180, 7400)
    raw_a_mod[0x018C] = 0x0E  # 0x03 (bits 0,1) -> 0x0E (bits 1,2,3): 3 bits differ (0,2,3)

    pack_path = tmp_path / "compare_pack.json"
    rom_a_path = tmp_path / "rom_a.bin"
    rom_a_mod_path = tmp_path / "rom_a_tuned.bin"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    rom_a_path.write_bytes(raw_a)
    rom_a_mod_path.write_bytes(bytes(raw_a_mod))

    rev_id = f"{_ROM_A_ID.lower()}_rev_limit"

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session, "menu.rom.load_defs", pack_path, toast_substring=pack_path.name
        )
        _open_file_via_menu(
            session, "menu.rom.open", rom_a_path, toast_substring=f"Loaded ROM {_ROM_A_ID}"
        )
        _open_file_via_menu(
            session,
            "menu.rom.compare",
            rom_a_mod_path,
            toast_substring=f"Comparing {_ROM_A_ID} against {rom_a_mod_path.name}",
        )

        # Verify same-ROM compare diff includes axis-only and accurate multi-bit BitwiseSwitch.
        diff_doc = _parse_tool_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        by_name = {str(t["name"]): t for t in diff_doc["tables"]}
        assert by_name["Axis Only Curve"]["changed_cells"] == 0
        assert by_name["Axis Only Curve"]["changed_axes"] == ["x"]
        assert by_name["DTC Mask"]["changed_cells"] == 3
        assert by_name["DTC Mask"]["total_cells"] == 4
        assert by_name["Rev Limit"]["changed_cells"] == 1

        # Copy Table From Compare ROM via tree context menu (works for file-based compare too).
        _ensure_rom_tree_visible(client)
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "Rev Limit")
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Rev Limit",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="tree context menu open for Rev Limit",
        )
        client.trigger_action(text="Copy Table From Compare ROM")
        _wait_table_cell(
            mcp,
            rev_id,
            7400.0,
            tol=1.0,
            description="Rev Limit copied from file-based compare ROM",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_session_switching_compare_reset_titles_and_params_placeholder(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify active ROM session switches reset compare view, titles, and patch-only params."""
    imgs = _build_overlay_fixture_images(tmp_path)
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_OVL_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_OVL_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    def _card_title(card_id: str) -> str:
        return str(client.get_widget_info({"ui_id": f"card.{card_id}.title"}).get("text", ""))

    def _card_view_btn_text(card_id: str, btn_ui_id: str) -> str:
        matches = client.query(
            {"within": {"ui_id": f"card.{card_id}"}, "ui_id": btn_ui_id},
            limit=4,
        ).get("matches", [])
        assert matches, f"Missing {btn_ui_id!r} inside card.{card_id}"
        return str(matches[0].get("text", ""))

    def _card_labels(card_id: str) -> list[str]:
        matches = client.query(
            {"within": {"ui_id": f"card.{card_id}"}, "visible_only": False},
            limit=200,
        ).get("matches", [])
        return [str(m.get("text", "")) for m in matches if str(m.get("text", "")).strip()]

    try:
        # 1. Open Patched A + Compare Stock A, then open 3D (auto + custom title), 2D, and
        #    two RomParamsWidgetCards (all parameters + patch-only Launch Control category).
        _open_file_via_menu(
            session,
            "menu.rom.open",
            imgs["patched_a"],
            toast_substring=f"Loaded ROM {_OVL_BASE_XMLID}",
        )
        _open_file_via_menu(
            session,
            "menu.rom.compare",
            imgs["stock_a"],
            toast_substring=f"Comparing {_OVL_BASE_XMLID} against",
        )

        _ensure_rom_tree_visible(client)
        for title_needle in ("Map 1 - Main Timing", "Map 1 - Target Curve"):
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains=title_needle,
                double_click=True,
                expand=True,
            )
            _wait_until(
                lambda needle=title_needle: any(
                    str(m.get("ui_id", "")).endswith(".title") and needle in str(m.get("text", ""))
                    for m in client.query({"ui_id_prefix": "card."}, limit=200).get("matches", [])
                ),
                description=f"card opened for {title_needle!r}",
            )
        client.trigger_action(ui_id="menu.rom.params")
        client.wait_for({"ui_id": "romparams.view_mode_btn"})

        card3d_auto = _find_card_id(client, "Map 1 - Main Timing")
        card2d_auto = _find_card_id(client, "Map 1 - Target Curve")
        params_all = _find_card_id(client, "ROM Parameters")

        # Add a second 3D card with custom title and a patch-only RomParamsWidgetCard via MCP.
        ws = _parse_tool_payload(mcp.call_tool("get_workspace", {"active_only": True}))
        tab_id = str(ws["tab_id"])
        add_custom = _parse_tool_payload(
            mcp.call_tool(
                "manage_widgets",
                {
                    "action": "add",
                    "tab_id": tab_id,
                    "type": "rom3d",
                    "title": "Custom Ignition Title",
                    "options": {"table_id": "main_timing"},
                },
            )
        )
        card3d_custom = str(add_custom["widget_id"])
        add_patch_params = _parse_tool_payload(
            mcp.call_tool(
                "manage_widgets",
                {
                    "action": "add",
                    "tab_id": tab_id,
                    "type": "romparams",
                    "title": "Launch Control Params",
                    "options": {"category": "Launch Control"},
                },
            )
        )
        params_patch = str(add_patch_params["widget_id"])

        _wait_until(
            lambda: (
                _card_title(card3d_custom) == "Custom Ignition Title"
                and any("Launch Control RPM" in lbl for lbl in _card_labels(params_patch))
            ),
            description="custom 3D card and patch-only Launch Control params card rendered",
        )

        # Enter View: Delta on Patched + Compare and verify synced compare state.
        _select_view_mode_via_btn(client, "rom3d.view_mode_btn", "View: Delta")
        _wait_until(
            lambda: (
                "Delta" in _card_view_btn_text(card3d_auto, "rom3d.view_mode_btn")
                and "Delta" in _card_view_btn_text(card2d_auto, "rom2d.view_mode_btn")
                and "Delta" in _card_view_btn_text(params_all, "romparams.view_mode_btn")
                and "Delta" in _card_view_btn_text(params_patch, "romparams.view_mode_btn")
            ),
            description="all ROM cards entered Delta compare view",
        )

        # 2. Open Stock A as a second session while Patched is in Delta view:
        #    active session switches cleanly to Stock A, view_mode resets to Current,
        #    auto "Map 1 - " titles revert to stock names while custom title is preserved,
        #    and patch-only RomParamsWidgetCard displays "Table not in loaded ROM".
        _open_file_via_menu(
            session,
            "menu.rom.open",
            imgs["stock_a"],
            toast_substring=f"Loaded ROM {_OVL_BASE_XMLID}",
        )
        _wait_until(
            lambda: (
                Path(
                    str(_parse_tool_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["stock_a"].resolve()
                and "Table not in loaded ROM" in _card_labels(params_patch)
            ),
            description="Stock A active and patch-only params card shows missing placeholder",
        )
        assert _card_title(card3d_auto) == "Main Timing"
        assert _card_title(card2d_auto) == "Target Curve"
        assert _card_title(card3d_custom) == "Custom Ignition Title"
        assert _card_view_btn_text(card3d_auto, "rom3d.view_mode_btn") == "Cur"
        assert _card_view_btn_text(card2d_auto, "rom2d.view_mode_btn") == "Cur"
        assert _card_view_btn_text(params_all, "romparams.view_mode_btn") == "Cur"
        assert _card_view_btn_text(params_patch, "romparams.view_mode_btn") == "Cur"
        assert not any("Launch Control RPM" in lbl for lbl in _card_labels(params_all))

        # 3. Switch back to Patched A via rom_selector -> Map 1 auto titles and patch params return.
        _ensure_rom_tree_visible(client)
        assert client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 2
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=0)
        _wait_until(
            lambda: (
                Path(
                    str(_parse_tool_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["patched_a"].resolve()
                and _card_title(card3d_auto) == "Map 1 - Main Timing"
                and any("Launch Control RPM" in lbl for lbl in _card_labels(params_patch))
            ),
            description="switched back to Patched A with restored Map 1 titles and Launch Control",
        )
        assert _card_title(card2d_auto) == "Map 1 - Target Curve"
        assert _card_title(card3d_custom) == "Custom Ignition Title"
        assert "Table not in loaded ROM" not in _card_labels(params_patch)

        # 4. Switch Patched A (Compare ROM view) -> Stock A via rom_selector resets view cleanly.
        _select_view_mode_via_btn(client, "rom3d.view_mode_btn", "View: Compare ROM")
        _wait_until(
            lambda: _card_view_btn_text(params_all, "romparams.view_mode_btn") == "Cmp",
            description="cards switched to Compare ROM view",
        )
        _ensure_rom_tree_visible(client)
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=1)
        _wait_until(
            lambda: (
                Path(
                    str(_parse_tool_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["stock_a"].resolve()
                and _card_view_btn_text(params_all, "romparams.view_mode_btn") == "Cur"
                and "Table not in loaded ROM" in _card_labels(params_patch)
            ),
            description="switched Patched(Compare) -> Stock A cleanly in Current mode",
        )
        assert _card_title(card3d_auto) == "Main Timing"
        assert _card_title(card3d_custom) == "Custom Ignition Title"

        # 5. Switch back to Patched A, enter Delta view, and close active Patched ROM via button:
        #    falls back to Stock A cleanly without stale cards or view_mode drift.
        _ensure_rom_tree_visible(client)
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=0)
        _wait_until(
            lambda: _card_title(card3d_auto) == "Map 1 - Main Timing",
            description="returned to Patched A before closing it",
        )
        _select_view_mode_via_btn(client, "rom3d.view_mode_btn", "View: Delta")
        _wait_until(
            lambda: "Delta" in _card_view_btn_text(card3d_auto, "rom3d.view_mode_btn"),
            description="Patched A re-entered Delta view before close",
        )
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.close_rom_btn"})
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 1
                and Path(
                    str(_parse_tool_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["stock_a"].resolve()
                and "Table not in loaded ROM" in _card_labels(params_patch)
            ),
            description="closing active Patched ROM fell back cleanly to Stock A",
        )
        assert _card_title(card3d_auto) == "Main Timing"
        assert _card_title(card2d_auto) == "Target Curve"
        assert _card_title(card3d_custom) == "Custom Ignition Title"
        assert _card_view_btn_text(card3d_auto, "rom3d.view_mode_btn") == "Cur"
        assert _card_view_btn_text(card2d_auto, "rom2d.view_mode_btn") == "Cur"
        assert _card_view_btn_text(params_all, "romparams.view_mode_btn") == "Cur"
        assert _card_view_btn_text(params_patch, "romparams.view_mode_btn") == "Cur"
    finally:
        _dismiss_active_modal_if_any(session)
