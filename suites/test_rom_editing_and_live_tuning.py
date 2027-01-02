"""Live out-of-process E2E tests for ROM editing, XML defs, live tuning, and tracker."""

from __future__ import annotations

import base64
import io
import json
import math
import struct
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from PIL import Image

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    SYNTH_ROM_SIZE,
    build_synthetic_rom_image,
    build_synthetic_romraider_xml,
    compute_sum16_be,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"
_DBC_TPS_KEY = "dbc:telemetryframe.throttle_pos"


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
    timeout: float = 10.0,
    poll_interval: float = 0.1,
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


def _virtual_can_settings(addr: str, *, listen_only: bool) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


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


def test_native_json_rom_editing_mirrors_checksums_undo_redo_and_export(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "synth_8k.bin"
    export_path = tmp_path / "exported.bin"
    rom_path.write_bytes(build_synthetic_rom_image())

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )

        client.wait_for({"ui_id": "dock.rom_tree"})
        badge = client.get_widget_info(
            {"ui_id": "dock.rom_tree.rom_id_badge", "visible_only": False}
        )
        assert badge.get("text") == SYNTH_ROM_ID
        pill_status = str(client.get_widget_info({"ui_id": "rom.pill.status"}).get("text", ""))
        assert SYNTH_ROM_ID in pill_status

        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Primary Fuel Map",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom3d.table_canvas"})

        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Target Boost",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom2d.curve_canvas"})

        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Rev Limit",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "romparams.inspector"})

        info = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert info["loaded"] is True
        assert info["xmlid"] == SYNTH_ROM_ID
        rev_before = int(info["revision"])

        initial_tbl = _parse_tool_payload(
            mcp.call_tool("read_rom_table", {"table_id": "fuel_main"})
        )
        initial_val = float(initial_tbl["values"][0][0])
        assert math.isclose(initial_val, 14.7, abs_tol=1e-4)

        edited_val = 13.25
        edit_res = _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "fuel_main",
                    "op": "set_cells",
                    "expected_revision": rev_before,
                    "rationale": "E2E test cell edit",
                    "updates": [{"row": 0, "col": 0, "value": edited_val}],
                },
            )
        )
        assert int(edit_res["revision"]) > rev_before

        diff = _parse_tool_payload(mcp.call_tool("get_rom_diff", {"against": "stock"}))
        assert diff["changed_tables"] >= 1
        assert any(t["table_id"] == "fuel_main" for t in diff["tables"])

        after_edit = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
        assert math.isclose(float(after_edit["values"][0][0]), edited_val, abs_tol=1e-4)

        client.trigger_action(ui_id="menu.rom.undo")
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                        "values"
                    ][0][0]
                ),
                initial_val,
                abs_tol=1e-4,
            ),
            description="undo restores fuel_main[0][0]",
        )

        client.trigger_action(ui_id="menu.rom.redo")
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                        "values"
                    ][0][0]
                ),
                edited_val,
                abs_tol=1e-4,
            ),
            description="redo re-applies fuel_main[0][0]",
        )

        client.trigger_action(ui_id="menu.rom.info", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_info")
        mirror_txt = str(
            client.get_widget_info({"ui_id": "dialog.rom_info.mirror_status"}).get("text", "")
        )
        assert "match primary" in mirror_txt.lower()
        assert "warning" not in mirror_txt.lower()

        cs_txt = str(client.get_widget_info({"ui_id": "dialog.rom_info.cs_status"}).get("text", ""))
        assert "e2e synthetic sum16 checksum" in cs_txt.lower()
        assert "e2e_synth_sum16" in cs_txt.lower()
        assert client.get_widget_info({"ui_id": "dialog.rom_info.cs_table"})["count"] >= 1

        client.dialog_action("reject")
        client.wait_for_no_modal()

        _open_file_via_menu(
            session,
            "menu.rom.export",
            export_path,
            toast_substring="Exported verified ROM",
        )
        _wait_until(export_path.is_file, description="exported.bin written to disk")

        exported = export_path.read_bytes()
        assert len(exported) == SYNTH_ROM_SIZE
        expected_cell_bytes = struct.pack(">H", round(edited_val * 100))
        assert exported[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] == expected_cell_bytes
        assert exported[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] == expected_cell_bytes

        stored_sum16 = int.from_bytes(
            exported[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
            "big",
        )
        computed_sum16 = compute_sum16_be(exported, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
        assert stored_sum16 == computed_sum16
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_save_as_switches_session_export_copy_detached_and_path_collision(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify dock Save As session switching, detached Export Copy, and path collision modal."""
    rom_a_path = tmp_path / "rom_a.bin"
    rom_b_path = tmp_path / "rom_b.bin"
    rom_copy_path = tmp_path / "rom_copy.bin"
    rom_c_path = tmp_path / "rom_c.bin"

    orig_bytes = build_synthetic_rom_image()
    rom_a_path.write_bytes(orig_bytes)

    # Distinct stock bytes in rom_c so collision overwrite vs cancel is verifiable on disk.
    rom_c_buf = bytearray(orig_bytes)
    struct.pack_into(">H", rom_c_buf, FUEL_MAIN_ADDR, 1111)
    struct.pack_into(">H", rom_c_buf, FUEL_MAIN_MIRROR_ADDR, 1111)
    cs_c = compute_sum16_be(rom_c_buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    struct.pack_into(">H", rom_c_buf, SYNTH_CHECKSUM_FIELD_ADDR, cs_c)
    rom_c_orig = bytes(rom_c_buf)
    rom_c_path.write_bytes(rom_c_orig)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_a_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        client.wait_for({"ui_id": "dock.rom_tree"})
        export_btn_info = client.get_widget_info({"ui_id": "dock.rom_tree.export_btn"})
        assert export_btn_info.get("text") == "Save As"

        initial_cell = float(
            _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                "values"
            ][0][0]
        )
        edited_val = round(initial_cell + 0.5, 2)
        rev0 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "fuel_main",
                    "op": "set_cells",
                    "expected_revision": rev0,
                    "rationale": "E2E Save As session switch check",
                    "updates": [{"row": 0, "col": 0, "value": edited_val}],
                },
            )
        )

        def _assert_saved_rom_bytes(path: Path, expected_cell: float) -> bytes:
            raw = path.read_bytes()
            assert len(raw) == SYNTH_ROM_SIZE
            expected_bytes = struct.pack(">H", round(expected_cell * 100))
            assert raw[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] == expected_bytes
            assert raw[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] == expected_bytes
            assert int.from_bytes(
                raw[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2], "big"
            ) == compute_sum16_be(raw, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
            return raw

        # 1. Dock Save As writes rom_b.bin, clears dirty state, and switches session in place.
        client.click({"ui_id": "dock.rom_tree.export_btn"}, async_dispatch=True)
        save_modal = client.wait_for_modal(class_name="QFileDialog")
        assert save_modal.get("title") == "Save ROM As (.bin)"
        client.dialog_action("set_file", file_path=rom_b_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(session, f"Saved verified ROM · {rom_b_path.name}")
        _wait_until(rom_b_path.is_file, description="rom_b.bin written by Save As")

        info_after_save_as = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert Path(str(info_after_save_as["source_path"])).resolve() == rom_b_path.resolve()
        assert info_after_save_as.get("is_dirty") is False
        assert rom_a_path.read_bytes() == orig_bytes
        saved_b = _assert_saved_rom_bytes(rom_b_path, edited_val)

        # Undo history and stock baseline remain intact after Save As.
        client.trigger_action(ui_id="menu.rom.undo")
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                        "values"
                    ][0][0]
                ),
                initial_cell,
                abs_tol=1e-4,
            ),
            description="undo restores stock baseline after Save As",
        )
        client.trigger_action(ui_id="menu.rom.redo")
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                        "values"
                    ][0][0]
                ),
                edited_val,
                abs_tol=1e-4,
            ),
            description="redo restores edited cell after Save As",
        )

        # 2. Apply a new dirty edit, then Export Copy (.bin)... writes detached copy,
        # preserves dirty state and active session path, and leaves rom_b.bin untouched.
        copy_val = round(edited_val + 0.5, 2)
        rev_before_copy = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "fuel_main",
                    "op": "set_cells",
                    "expected_revision": rev_before_copy,
                    "rationale": "E2E Export Copy dirty-state check",
                    "updates": [{"row": 0, "col": 0, "value": copy_val}],
                },
            )
        )
        assert _parse_tool_payload(mcp.call_tool("get_rom_info")).get("is_dirty") is True

        client.trigger_action(ui_id="menu.rom.export", async_dispatch=True)
        export_modal = client.wait_for_modal(class_name="QFileDialog")
        assert export_modal.get("title") == "Export ROM Copy (.bin)"
        client.dialog_action("set_file", file_path=rom_copy_path, accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(session, "Exported verified ROM")
        _wait_until(rom_copy_path.is_file, description="rom_copy.bin written by Export Copy")

        info_after_export = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert Path(str(info_after_export["source_path"])).resolve() == rom_b_path.resolve()
        assert info_after_export.get("is_dirty") is True
        _assert_saved_rom_bytes(rom_copy_path, copy_val)
        assert rom_b_path.read_bytes() == saved_b

        # 3. Open rom_c.bin as second session and compare against it -> collision modal on Save As.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_c_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 2,
            description="two ROM sessions open before Save As collision",
        )
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=0)
        _wait_until(
            lambda: (
                Path(
                    str(_parse_tool_payload(mcp.call_tool("get_rom_info"))["source_path"])
                ).resolve()
                == rom_b_path.resolve()
            ),
            description="switched active session back to rom_b.bin",
        )
        client.trigger_action(ui_id="menu.rom.compare_open", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.dialog_action("accept")
        client.wait_for_no_modal()
        _wait_until(
            lambda: (
                _parse_tool_payload(mcp.call_tool("get_rom_info")).get("compare_loaded") is True
            ),
            description="Compare Against Open ROM active before collision Save As",
        )

        def _save_as_onto_existing_to_collision(target_path: Path) -> dict[str, Any]:
            client.click({"ui_id": "dock.rom_tree.export_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action(
                "set_file", file_path=target_path, accept=True, async_dispatch=True
            )
            msg_box = client.wait_for_modal(class_name="QMessageBox")
            # Non-native QFileDialog first prompts for file overwrite ("Yes"/"No") before
            # RomWorkbenchPlugin opens the "Target ROM Already Open" collision dialog.
            dlg_info = client.dialog_action("info")
            btn_labels = {
                str(b.get("text", "")).replace("&", "").strip().lower()
                for b in dlg_info.get("buttons", [])
            }
            if "yes" in btn_labels and not any("overwrite" in lbl for lbl in btn_labels):
                client.dialog_action("button", button="Yes")
                client.wait_for_state(
                    lambda s: (
                        isinstance(s.get("active_modal"), dict)
                        and s["active_modal"].get("class") == "QMessageBox"
                        and "already open" in str(s["active_modal"].get("text", "")).lower()
                    ),
                    timeout=10.0,
                    description=(
                        "Target ROM Already Open collision dialog after file overwrite confirm"
                    ),
                )
                msg_box = dict(client.get_state()["active_modal"])
            assert "already open" in str(msg_box.get("text", "")).lower()
            if sys.platform != "darwin":
                assert msg_box.get("title") == "Target ROM Already Open"
            return msg_box

        # 3a. Cancel collision preserves both sessions, compare link, and rom_c.bin on disk.
        _save_as_onto_existing_to_collision(rom_c_path)
        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()

        assert client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 2
        info_after_cancel = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert Path(str(info_after_cancel["source_path"])).resolve() == rom_b_path.resolve()
        assert info_after_cancel.get("compare_loaded") is True
        assert rom_c_path.read_bytes() == rom_c_orig

        # 3b. Overwrite and Close Other closes conflicting session, clears compare, and switches.
        _save_as_onto_existing_to_collision(rom_c_path)
        client.dialog_action("button", button="Overwrite and Close Other")
        client.wait_for_no_modal()
        _wait_for_toast(session, f"Saved verified ROM · {rom_c_path.name}")

        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 1,
            description="conflicting ROM session closed after collision overwrite",
        )
        info_after_overwrite = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert Path(str(info_after_overwrite["source_path"])).resolve() == rom_c_path.resolve()
        assert info_after_overwrite.get("compare_loaded") is False
        assert info_after_overwrite.get("is_dirty") is False
        _assert_saved_rom_bytes(rom_c_path, copy_val)
        assert rom_b_path.read_bytes() == saved_b
    finally:
        _dismiss_active_modal_if_any(session)


def test_romraider_xml_definition_loading(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    xml_path = tmp_path / "synth_rr.xml"
    rom_path = tmp_path / "synth_8k.bin"
    xml_path.write_text(build_synthetic_romraider_xml(), encoding="utf-8")
    rom_path.write_bytes(build_synthetic_rom_image())

    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session,
            "menu.rom.load_defs",
            xml_path,
            toast_substring=xml_path.name,
        )
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )

        info = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert info["loaded"] is True
        assert info["xmlid"] == SYNTH_ROM_ID

        tables_payload = _parse_tool_payload(mcp.call_tool("list_rom_tables"))
        table_names = {str(item["name"]) for item in tables_payload["tables"]}
        assert {"Rev Limit", "Target Boost"} <= table_names
    finally:
        _dismiss_active_modal_if_any(session)


def test_live_tuning_arm_edit_verify_revert_and_rom_tracker(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_dbc.dbc"
    rom_path = tmp_path / "synth_8k.bin"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    rom_path.write_bytes(build_synthetic_rom_image())

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _open_file_via_menu(
                session,
                "menu.dbc.load_file",
                dbc_path,
                toast_substring=f"Loaded DBC {dbc_path.name}",
            )
            client.click({"ui_id": "shell.btn.connect"})

            _wait_until(
                lambda: isinstance(
                    _parse_tool_payload(
                        mcp.call_tool(
                            "get_live_snapshot",
                            {"channels": [_DBC_RPM_KEY, _DBC_TPS_KEY]},
                        )
                    )["values"].get(_DBC_RPM_KEY),
                    (int, float),
                ),
                timeout=10.0,
                description="live DBC RPM telemetry received",
            )

            _open_file_via_menu(
                session,
                "menu.rom.open",
                rom_path,
                toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
            )

            _parse_tool_payload(
                mcp.call_tool(
                    "configure_rom_tracker",
                    {"action": "watch", "table_id": "fuel_main"},
                )
            )
            _parse_tool_payload(
                mcp.call_tool(
                    "configure_rom_tracker",
                    {
                        "action": "bind_axes",
                        "table_id": "fuel_main",
                        "x_channel": _DBC_RPM_KEY,
                        "y_channel": _DBC_TPS_KEY,
                    },
                )
            )

            tracker_state: dict[str, Any] = {}

            def _tracker_has_hits() -> bool:
                nonlocal tracker_state
                tracker_state = _parse_tool_payload(
                    mcp.call_tool("get_rom_tracker_state", {"table_id": "fuel_main"})
                )
                cursor = tracker_state.get("cursor")
                max_hits = tracker_state.get("max_hits")
                return (
                    isinstance(cursor, dict)
                    and isinstance(cursor.get("fx"), (int, float))
                    and isinstance(cursor.get("fy"), (int, float))
                    and isinstance(max_hits, int)
                    and max_hits > 0
                )

            _wait_until(
                _tracker_has_hits,
                timeout=10.0,
                description="RomLiveTracker records live coordinates and hit counts",
            )
            assert tracker_state["watched"] is True

            pill_before = str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
            assert pill_before == "Live"

            client.trigger_action(ui_id="menu.rom.live.toggle_arm")
            _wait_for_toast(session, "Live Edit enabled")
            _wait_until(
                lambda: (
                    "RAM" in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
                    or "0 B"
                    in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
                    or "0/"
                    in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
                ),
                timeout=10.0,
                description="live status pill reflects armed state",
            )

            rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": rev,
                        "rationale": "E2E live-tuning edit",
                        "updates": [{"row": 0, "col": 0, "value": 13.5}],
                    },
                )
            )

            with ecu.control_client() as ctrl:
                snap_after_edit = ctrl.get_stats()
                tx_log = snap_after_edit["tx_log"]
                stats_after_edit = snap_after_edit["stats"]
                assert any(entry.get("can_id") == 0x7A0 for entry in tx_log)
                reqs_after_edit = int(stats_after_edit["live_tuning_requests"])
                assert reqs_after_edit >= 2
                assert int(stats_after_edit["live_tuning_writes"]) >= 1
                assert int(snap_after_edit["live_ram_patch_count"]) >= 2

                client.trigger_action(ui_id="menu.rom.live.verify")
                _wait_for_toast(session, "ECU RAM readback verified OK")
                pill_after_edit = str(
                    client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", "")
                )
                assert "diverged" not in pill_after_edit.lower()

                snap_after_verify = ctrl.get_stats()
                assert int(snap_after_verify["stats"]["live_tuning_requests"]) > reqs_after_edit

                client.trigger_action(ui_id="menu.rom.live.revert_all")
                _wait_for_toast(session, "Reverted all live edits in ECU RAM")
                _wait_until(
                    lambda: (
                        "0 B"
                        in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
                        or "0/"
                        in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", ""))
                    ),
                    timeout=10.0,
                    description="live status pill shows zero patched bytes after revert",
                )

                snap_after_revert = ctrl.get_stats()
                assert int(snap_after_revert["live_ram_patch_count"]) == 0
                assert int(snap_after_revert["stats"]["live_tuning_reverts"]) >= 1

            client.trigger_action(ui_id="menu.rom.live.toggle_arm", async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action(
                "button",
                button="Keep changes active in RAM (until ignition off)",
            )
            client.wait_for_no_modal()
            _wait_for_toast(session, "Live Edit disabled")
        finally:
            _dismiss_active_modal_if_any(session)


def _build_flash_only_live_fixture() -> tuple[dict[str, Any], bytes]:
    """Build a synthetic ROM with live-tunable 3D fuel map (flash-only X axis) and flash-only 2D."""
    rom_id = "E2E_FLSH_8K"
    buf = bytearray(build_synthetic_rom_image())
    id_bytes = rom_id.encode("ascii")
    buf[0x0010 : 0x0010 + len(id_bytes)] = id_bytes
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")

    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": rom_id,
                    "internal_id_address": 0x0010,
                    "internal_id_string": rom_id,
                    "file_size": SYNTH_ROM_SIZE,
                    "endian": "big",
                    "checksum_module": "e2e_synth",
                    "ecu_id": rom_id,
                    "make": "Nulz",
                    "model": "VirtualECU",
                },
                "checksum_layout": {
                    "key": "e2e_synth_sum16",
                    "rom_size": SYNTH_ROM_SIZE,
                    "recalculation_order": ["main_sum16"],
                    "sum16": [
                        {
                            "key": "main_sum16",
                            "field": SYNTH_CHECKSUM_FIELD_ADDR,
                            "start": 0,
                            "end": SYNTH_CHECKSUM_FIELD_ADDR,
                        }
                    ],
                },
                "live_tuning": {
                    "protocol": "e2e-live",
                    "allowed_windows": [[0x0200, 0x0240], [0x0300, 0x0340]],
                    "capabilities": ["ram_patch", "readback_verify", "revert"],
                    "bus_coexistence": "shared_can_control",
                },
                "tables": [
                    {
                        "id": "fuel_main",
                        "name": "Primary Fuel Map",
                        "category": "Fuel",
                        "type": "3D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "address": FUEL_MAIN_ADDR,
                        "mirrors": [FUEL_MAIN_MIRROR_ADDR],
                        "scaling": {
                            "units": "AFR",
                            "expression": "x*0.01",
                            "to_raw": "x*100",
                            "format": "0.00",
                            "fine": 0.1,
                            "coarse": 0.5,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "address": 0x0120,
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
                            "address": 0x0140,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Throttle",
                            "scaling": {
                                "units": "%",
                                "expression": "x*0.1",
                                "to_raw": "x*10",
                                "format": "0.0",
                            },
                        },
                        "live_tuning": {"live_tunable": True, "mode": "ram_patch"},
                    },
                    {
                        "id": "boost_flash_only",
                        "name": "Target Boost (Flash-Only)",
                        "category": "Boost",
                        "type": "2D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "address": 0x0240,
                        "mirrors": [0x0340],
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
                            "address": 0x0120,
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
                ],
            }
        ],
    }
    return pack_doc, bytes(buf)


def _extract_flash_only_toasts(state: dict[str, Any]) -> list[dict[str, Any]]:
    toasts = state.get("toasts") or []
    return [
        t
        for t in toasts
        if isinstance(t, dict) and str(t.get("toast_key") or "") == "rom.live.flash_only"
    ]


def _flash_only_toasts(session: StudioSession) -> list[dict[str, Any]]:
    return _extract_flash_only_toasts(session.client.get_state())


def _has_amber_pixels(session: StudioSession, locator: dict[str, Any]) -> bool:
    shot = session.client.screenshot(locator=locator)
    encoded = shot.get("png_b64") or shot.get("data_b64")
    assert isinstance(encoded, str) and encoded, f"Expected PNG screenshot payload: {shot!r}"
    img = Image.open(io.BytesIO(base64.b64decode(encoded))).convert("RGB")
    arr = np.asarray(img, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    # Both Dark (#ffc34c) and Day (#854d00) theme.amber satisfy R > G > B and R - B >= 60.
    amber_mask = (r > g) & (g > b) & ((r - b) >= 60)
    return int(np.count_nonzero(amber_mask)) >= 8


def test_live_tuning_flash_only_badge_amber_and_nonblocking_toast(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify LOCAL ONLY amber badge and rom.live.flash_only toast on flash-only edits."""
    pack_doc, rom_bytes = _build_flash_only_live_fixture()
    pack_path = tmp_path / "flash_only_live.romdef.json"
    rom_path = tmp_path / "flash_only_live.bin"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")
    rom_path.write_bytes(rom_bytes)

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _parse_tool_payload(
                        mcp.call_tool("get_dashboard_state", {"section": "connection"})
                    )["connection"].get("control_active")
                    is True
                ),
                timeout=10.0,
                description="active/ACK VirtualECU connection ready",
            )

            _parse_tool_payload(
                mcp.call_tool(
                    "open_rom_session",
                    {"action": "open", "path": str(rom_path), "defs_path": str(pack_path)},
                )
            )
            tab_id = str(
                _parse_tool_payload(
                    mcp.call_tool("manage_tabs", {"action": "create", "name": "LiveFlashOnly"})
                )["tab_id"]
            )
            card_res = _parse_tool_payload(
                mcp.call_tool(
                    "manage_widgets",
                    {
                        "action": "add",
                        "tab_id": tab_id,
                        "type": "rom2d",
                        "title": "Flash-Only Boost",
                        "x": 0,
                        "y": 0,
                        "w": 14,
                        "h": 8,
                        "options": {"table_id": "boost_flash_only"},
                    },
                )
            )
            card_wid = str(card_res["widget_id"])
            card_loc = {"ui_id": f"card.{card_wid}"}
            client.wait_for(card_loc)

            client.trigger_action(ui_id="menu.rom.live.toggle_arm")
            _wait_for_toast(session, "Live Edit enabled")

            badge_loc = {
                "object_name": "RomLiveSyncBadge",
                "within": card_loc,
                "visible_only": True,
            }
            client.wait_for(badge_loc, timeout=8.0)
            assert client.get_widget_info(badge_loc)["text"] == "FLASH-ONLY"
            assert _flash_only_toasts(session) == []

            # 1. Edit flash-only 2D table while armed -> amber LOCAL ONLY + non-blocking toast.
            orig_val = float(
                _parse_tool_payload(
                    mcp.call_tool("read_rom_table", {"table_id": "boost_flash_only"})
                )["values"][0][0]
            )
            rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "boost_flash_only",
                        "op": "set_cells",
                        "expected_revision": rev,
                        "rationale": "E2E flash-only table edit while armed",
                        "updates": [{"row": 0, "col": 0, "value": orig_val + 10.0}],
                    },
                )
            )

            st_toast = client.wait_for_state(
                lambda s: len(_extract_flash_only_toasts(s)) == 1,
                timeout=8.0,
                description="rom.live.flash_only toast surfaced",
            )
            assert st_toast.get("active_modal") is None
            toast_text = str(_extract_flash_only_toasts(st_toast)[0].get("text") or "")
            assert "Target Boost (Flash-Only) is flash-only" in toast_text
            assert "local ROM buffer only" in toast_text

            # Repeated edit to the same flash-only table within the 5s window deduplicates toasts.
            rev2 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "boost_flash_only",
                        "op": "set_cells",
                        "expected_revision": rev2,
                        "rationale": "E2E repeat flash-only edit dedup",
                        "updates": [{"row": 0, "col": 1, "value": 145.0}],
                    },
                )
            )
            client.process_events(rounds=3, delay_ms=100)
            assert len(_flash_only_toasts(session)) == 1

            _wait_until(
                lambda: client.get_widget_info(badge_loc)["text"] == "LOCAL ONLY",
                timeout=8.0,
                description="RomLiveSyncBadge switches to LOCAL ONLY",
            )
            badge_info = client.get_widget_info(badge_loc)
            badge_tip = str(badge_info.get("tooltip") or "").lower()
            assert "edited locally in rom buffer only" in badge_tip
            assert _has_amber_pixels(session, badge_loc), (
                "Expected LOCAL ONLY badge to render with amber accent color"
            )

            pill_tip = str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("tooltip") or "")
            assert "last error:" not in pill_tip.lower()

            with ecu.control_client() as ctrl:
                assert int(ctrl.get_stats()["live_ram_patch_count"]) == 0

            # Confirm the flash-only toast is still active before reverting so dismissal is real.
            assert len(_flash_only_toasts(session)) == 1

            # 2. Reverting flash-only table back to stock restores FLASH-ONLY and dismisses toast.
            rev3 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "boost_flash_only",
                        "op": "set_cells",
                        "expected_revision": rev3,
                        "rationale": "E2E restore flash-only cells to stock",
                        "updates": [
                            {"row": 0, "col": 0, "value": orig_val},
                            {"row": 0, "col": 1, "value": 135.0},
                        ],
                    },
                )
            )
            _wait_until(
                lambda: (
                    client.get_widget_info(badge_loc)["text"] == "FLASH-ONLY"
                    and not _flash_only_toasts(session)
                ),
                timeout=8.0,
                description="flash-only badge restored and rom.live.flash_only toast dismissed",
            )

            # 3. Edit flash-only X axis on a live-tunable 3D table -> axis-specific toast.
            rev4 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "edit_axis",
                        "axis": "x",
                        "expected_revision": rev4,
                        "rationale": "E2E flash-only axis edit on live-tunable table",
                        "updates": [{"index": 0, "value": 1050.0}],
                    },
                )
            )
            st_axis = client.wait_for_state(
                lambda s: any(
                    "Engine RPM axis" in str(t.get("text") or "")
                    for t in _extract_flash_only_toasts(s)
                ),
                timeout=8.0,
                description="axis-specific rom.live.flash_only toast surfaced",
            )
            axis_toasts = _extract_flash_only_toasts(st_axis)
            assert len(axis_toasts) == 1
            axis_toast = str(axis_toasts[0].get("text") or "")
            assert "Primary Fuel Map (Engine RPM axis) is flash-only" in axis_toast

            # Confirm the toast is still active before disarming so dismissal is verified directly.
            assert len(_flash_only_toasts(session)) == 1

            # Disarming Live Edit prompts for confirmation and dismisses active flash-only toast.
            client.trigger_action(ui_id="menu.rom.live.toggle_arm", async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action(
                "button",
                button="Keep changes active in RAM (until ignition off)",
            )
            client.wait_for_no_modal()
            _wait_for_toast(session, "Live Edit disabled")
            _wait_until(
                lambda: not _flash_only_toasts(session),
                timeout=8.0,
                description="rom.live.flash_only toast dismissed on disarm",
            )
        finally:
            _dismiss_active_modal_if_any(session)


def test_rom_tree_save_button_states_and_inplace_save(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify dock.rom_tree.save_btn disabled/clean/dirty states, tooltip, and in-place save."""
    rom_path = tmp_path / "inplace_save_target.bin"
    orig_bytes = build_synthetic_rom_image()
    rom_path.write_bytes(orig_bytes)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        if not client.query({"ui_id": "dock.rom_tree"}, limit=1).get("matches"):
            client.click({"ui_id": "dock.rail_tab.rom_tree"})
            client.wait_for({"ui_id": "dock.rom_tree"})

        # 1. No ROM loaded: Save button disabled, text "Save", tooltip clarifies Ctrl+S scope.
        save_empty = client.get_widget_info({"ui_id": "dock.rom_tree.save_btn"})
        assert save_empty.get("enabled") is False, save_empty
        assert save_empty.get("text") == "Save", save_empty
        assert "Ctrl+S saves Workspace Session" in str(save_empty.get("tooltip", "")), save_empty

        # 2. Clean ROM loaded: enabled, text "Save", tooltip shows filename and Ctrl+S note.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dock.rom_tree.save_btn"}).get("enabled")
            ),
            timeout=10.0,
            description="dock.rom_tree.save_btn enabled after loading ROM",
        )
        save_clean = client.get_widget_info({"ui_id": "dock.rom_tree.save_btn"})
        assert save_clean.get("text") == "Save", save_clean
        clean_tip = str(save_clean.get("tooltip", ""))
        assert rom_path.name in clean_tip, clean_tip
        assert "Ctrl+S saves Workspace Session" in clean_tip, clean_tip

        # 3. Modify a cell -> Save button reflects dirty state ("Save*"), disk file unchanged.
        rev0 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
        edited_val = 13.50
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "fuel_main",
                    "op": "set_cells",
                    "expected_revision": rev0,
                    "rationale": "E2E dock.rom_tree.save_btn dirty check",
                    "updates": [{"row": 0, "col": 0, "value": edited_val}],
                },
            )
        )
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dock.rom_tree.save_btn"}).get("text") == "Save*"
            ),
            timeout=8.0,
            description="dock.rom_tree.save_btn text updated to 'Save*'",
        )
        assert _parse_tool_payload(mcp.call_tool("get_rom_info")).get("is_dirty") is True
        assert rom_path.read_bytes() == orig_bytes

        # 4. Clicking dock.rom_tree.save_btn saves in-place, clears dirty state, restores "Save".
        client.click({"ui_id": "dock.rom_tree.save_btn"})
        _wait_for_toast(session, f"Saved verified ROM \u00b7 {rom_path.name}")
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dock.rom_tree.save_btn"}).get("text") == "Save"
            ),
            timeout=8.0,
            description="dock.rom_tree.save_btn restored to 'Save' after in-place save",
        )
        assert _parse_tool_payload(mcp.call_tool("get_rom_info")).get("is_dirty") is False

        saved = rom_path.read_bytes()
        assert len(saved) == SYNTH_ROM_SIZE
        expected_bytes = struct.pack(">H", round(edited_val * 100))
        assert saved[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] == expected_bytes
        assert saved[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] == expected_bytes
        assert int.from_bytes(
            saved[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
            "big",
        ) == compute_sum16_be(saved, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    finally:
        _dismiss_active_modal_if_any(session)
