"""Live out-of-process E2E tests for ROM UI dialogs and FlashDialog EEPROM/cross-flash."""

from __future__ import annotations

import json
import math
import struct
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.protocol_state import EEPROM_SIZE
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites._search_helpers import commit_dock_search

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_FLASH_PROVIDER_ID = "e2e.uds_flash"
_CROSS_FLASH_ECU_ID = "E2E_LEGACY_8K"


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
    timeout: float = 15.0,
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


def _virtual_can_settings(addr: str, *, listen_only: bool = False) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


def _build_modified_rom_image(
    *,
    rev_limit: int = 7200,
    fuel_0_0_raw: int | None = None,
    corrupt_checksum: bool = False,
) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    packed_limit = struct.pack(">H", rev_limit)
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed_limit
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed_limit
    if fuel_0_0_raw is not None:
        packed_fuel = struct.pack(">H", fuel_0_0_raw)
        buf[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] = packed_fuel
        buf[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] = packed_fuel
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    if corrupt_checksum:
        checksum ^= 0xFFFF
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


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


def _flash_log_text(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))


def _wait_for_flash_idle(client: BridgeClient, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")),
        timeout=timeout,
        description="FlashDialog operation to finish (close button re-enabled)",
    )


def _wait_for_flash_log(
    client: BridgeClient,
    *substrings: str,
    start_offset: int = 0,
    case_sensitive: bool = True,
    timeout: float = 20.0,
) -> str:
    last_slice = ""

    def _matches() -> bool:
        nonlocal last_slice
        full = _flash_log_text(client)
        last_slice = full[start_offset:]
        haystack = last_slice if case_sensitive else last_slice.lower()
        needles = substrings if case_sensitive else tuple(s.lower() for s in substrings)
        return all(needle in haystack for needle in needles)

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"FlashDialog log containing {substrings!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for FlashDialog log {substrings!r}; log_slice={last_slice!r}"
        ) from exc
    _wait_for_flash_idle(client, timeout=timeout)
    return last_slice


def _open_flash_dialog(session: StudioSession) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.flash")
    client.select_combo({"ui_id": "dialog.flash.provider"}, data=_FLASH_PROVIDER_ID)
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")),
        timeout=10.0,
        description="FlashDialog identify button enabled for E2E UDS flasher",
    )


def _wait_table_cell(
    mcp: Any,
    table_id: str,
    expected: float,
    *,
    row: int = 0,
    col: int = 0,
    tol: float = 1e-2,
    description: str = "table cell update",
) -> None:
    _wait_until(
        lambda: math.isclose(
            float(
                _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": table_id}))[
                    "values"
                ][row][col]
            ),
            expected,
            abs_tol=tol,
        ),
        timeout=10.0,
        description=description,
    )


def test_rom_ui_tree_canvas_axis_props_diff_defs_compare_and_help(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    stock_rom_path = tmp_path / "synth_8k_stock.bin"
    cmp_rom_path = tmp_path / "synth_8k_compare.bin"
    stock_rom_path.write_bytes(build_synthetic_rom_image())
    cmp_rom_path.write_bytes(_build_modified_rom_image(rev_limit=7200, fuel_0_0_raw=1300))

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
            stock_rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        client.wait_for({"ui_id": "dock.rom_tree"})

        # Search in ROM calibration tree, then clear search.
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "Primary Fuel")
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Primary Fuel Map",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom3d.table_canvas"})

        _ensure_rom_tree_visible(client)
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "")
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Target Boost",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom2d.curve_canvas"})

        _ensure_rom_tree_visible(client)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Rev Limit",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "romparams.inspector"})

        # Direct keyboard editing on 3D table canvas (select [0][0], nudge, math dialog).
        client.click({"ui_id": "rom3d.table_canvas"})
        for _ in range(4):
            client.key_press("up", locator={"ui_id": "rom3d.table_canvas"})
            client.key_press("left", locator={"ui_id": "rom3d.table_canvas"})
        client.key_press("equal", locator={"ui_id": "rom3d.table_canvas"})
        _wait_table_cell(mcp, "fuel_main", 14.8, description="fuel_main[0][0] nudged up via '='")
        diff_btn_txt = str(
            client.get_widget_info({"ui_id": "dock.rom_tree.diff_btn", "visible_only": False}).get(
                "text", ""
            )
        )
        assert diff_btn_txt != "Diff (0)"

        client.key_press("minus", locator={"ui_id": "rom3d.table_canvas"})
        _wait_table_cell(mcp, "fuel_main", 14.7, description="fuel_main[0][0] nudged down via '-'")

        client.key_press("return", locator={"ui_id": "rom3d.table_canvas"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_math")
        client.set_text({"ui_id": "dialog.rom_math.expr"}, "=13.50")
        assert client.get_widget_info({"ui_id": "dialog.rom_math.ok_btn"}).get("enabled") is True
        client.click({"ui_id": "dialog.rom_math.ok_btn"})
        client.wait_for_no_modal()
        _wait_table_cell(mcp, "fuel_main", 13.5, description="fuel_main[0][0] set via rom_math")

        # Direct keyboard editing on 2D table canvas (select [0][0], nudge).
        client.click({"ui_id": "rom2d.view_toggle_btn"})
        client.wait_for({"ui_id": "rom2d.table_canvas"})
        client.click({"ui_id": "rom2d.table_canvas"})
        for _ in range(4):
            client.key_press("left", locator={"ui_id": "rom2d.table_canvas"})
        client.key_press("equal", locator={"ui_id": "rom2d.table_canvas"})
        _wait_table_cell(
            mcp,
            "boost_target",
            101.0,
            description="boost_target[0][0] nudged up via '='",
        )

        # Edit scalar parameter in ROM Parameters card.
        params_card_id = _find_card_id(client, "Limiters")
        client.set_text({"ui_id": "romparams.search"}, "Rev Limit")
        rev_edit_loc = {
            "within": {"ui_id": f"card.{params_card_id}"},
            "class_name": "QLineEdit",
            "text": "6800",
        }
        client.wait_for(rev_edit_loc)
        client.click(rev_edit_loc)
        client.type_text("7000", locator=rev_edit_loc, clear=True)
        rev_edit_after_loc = {
            "within": {"ui_id": f"card.{params_card_id}"},
            "class_name": "QLineEdit",
            "text": "7000",
        }
        client.key_press("return", locator=rev_edit_after_loc)
        _wait_table_cell(mcp, "rev_limit", 7000.0, tol=1.0, description="rev_limit edited to 7000")

        # Table help popover (?) display and dismissal.
        fuel_card_id = _find_card_id(client, "Primary Fuel Map")
        help_btn_loc = {
            "within": {"ui_id": f"card.{fuel_card_id}"},
            "object_name": "HelpBadgeBtn",
            "text": "?",
        }
        client.click(help_btn_loc)
        client.wait_for_state(
            lambda s: (
                isinstance(s.get("active_popup"), dict)
                and s["active_popup"].get("object_name") == "RomHelpPopover"
            ),
            description="RomHelpPopover visible after clicking '?' button",
        )
        client.key_press("escape", locator={"object_name": "RomHelpPopover", "scope": "popup"})
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="RomHelpPopover dismissed via Escape",
        )

        # Axis Setup dialog: switch to ROM Breakpoints, unlock, edit X[0], apply via OK button.
        client.key_press("x", locator={"ui_id": "rom3d.table_canvas"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_axis")
        client.click_tab({"ui_id": "dialog.rom_axis.tabs"}, text="ROM Breakpoints")
        client.click({"ui_id": "dialog.rom_axis.unlock_edit_check"})
        client.select_list_item(
            {"ui_id": "dialog.rom_axis.x_table"},
            row=0,
            column=1,
            double_click=True,
        )
        client.type_text("1050", clear=True)
        client.key_press("return")
        client.process_events(rounds=3)
        client.dialog_action("button", button="Ok")
        client.wait_for_no_modal()
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))[
                        "x_axis"
                    ]["values"][0]
                ),
                1050.0,
                abs_tol=1.0,
            ),
            timeout=10.0,
            description="fuel_main X axis breakpoint 0 updated to 1050",
        )

        # Table Properties & Raw Hex dialog from card menu.
        client.click({"ui_id": f"card.{fuel_card_id}.menu"}, async_dispatch=True)
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="Primary Fuel Map card menu popup",
        )
        client.trigger_action(text="Table Properties & Raw Hex...", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_table_props")
        client.click_tab({"class_name": "QTabWidget", "scope": "modal"}, text="Raw Hex")
        client.wait_for({"ui_id": "dialog.rom_table_props.hex_view"})
        assert client.get_widget_info({"ui_id": "dialog.rom_table_props.region"})["count"] >= 2
        assert client.get_widget_info({"ui_id": "dialog.rom_table_props.source"})["count"] >= 2
        hex_text = str(
            client.get_widget_info({"ui_id": "dialog.rom_table_props.hex_view"}).get("text", "")
        )
        assert "0x000200" in hex_text
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Modified-only toggle in tree dock.
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.modified_only_btn"})
        client.process_events(rounds=3)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Primary Fuel Map",
            click=True,
        )
        client.click({"ui_id": "dock.rom_tree.modified_only_btn"})

        # Diff dialog: inspect rows, jump to table, revert one table, revert all.
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] >= 3
        client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"},
            text_contains="Primary Fuel Map",
            click=True,
        )
        client.click({"ui_id": "dialog.rom_diff.jump_btn"})
        client.wait_for_no_modal()

        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"},
            text_contains="Target Boost",
            click=True,
        )
        client.click({"ui_id": "dialog.rom_diff.revert_table_btn"})
        _wait_table_cell(mcp, "boost_target", 100.0, description="boost_target reverted to stock")

        client.click({"ui_id": "dialog.rom_diff.revert_all_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.rom_diff")
        _wait_until(
            lambda: (
                "0 modified table(s)"
                in str(client.get_widget_info({"ui_id": "dialog.rom_diff.summary"}).get("text", ""))
            ),
            timeout=10.0,
            description="rom_diff summary shows 0 modified tables after revert all",
        )
        _wait_table_cell(mcp, "fuel_main", 14.7, description="fuel_main reverted to stock")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # ROM Definition Manager dialog.
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.defs_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.table"})["count"] >= 1
        defs_summary = str(
            client.get_widget_info({"ui_id": "dialog.rom_defs.summary"}).get("text", "")
        )
        assert "matchable rom(s)" in defs_summary.lower()
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Load Compare ROM and inspect comparison diff.
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.compare_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=cmp_rom_path, accept=True)
        client.wait_for_no_modal()
        _wait_until(
            lambda: (
                cmp_rom_path.name
                in str(
                    client.get_widget_info(
                        {"ui_id": "dock.rom_tree.info_label", "visible_only": False}
                    ).get("text", "")
                )
            ),
            timeout=10.0,
            description=f"tree dock info label lists compare ROM {cmp_rom_path.name}",
        )

        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        against_txt = str(
            client.get_widget_info({"ui_id": "dialog.rom_diff.against"}).get("current_text", "")
        )
        assert cmp_rom_path.name in against_txt
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] >= 2
        cmp_summary = str(
            client.get_widget_info({"ui_id": "dialog.rom_diff.summary"}).get("text", "")
        )
        assert "modified table(s)" in cmp_summary.lower()
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)


def test_flash_dialog_eeprom_reboot_compare_checksums_and_cross_flash(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    stock_rom_path = tmp_path / "synth_8k_stock.bin"
    bad_cs_rom_path = tmp_path / "synth_8k_bad_cs.bin"
    eep_dump_path = tmp_path / "eeprom_dump.bin"
    eep_mod_path = tmp_path / "eeprom_mod.bin"
    eep_backup_path = tmp_path / "eeprom_backup.bin"

    stock_rom_path.write_bytes(build_synthetic_rom_image())
    bad_cs_rom_path.write_bytes(_build_modified_rom_image(rev_limit=7300, corrupt_checksum=True))

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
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
            # Open ROM and apply one edit so FlashDialog View Diff is enabled.
            _open_file_via_menu(
                session,
                "menu.rom.open",
                stock_rom_path,
                toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
            )
            rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": rev,
                        "rationale": "E2E diff check before flash",
                        "updates": [{"row": 0, "col": 0, "value": 13.5}],
                    },
                )
            )

            _open_flash_dialog(session)
            for btn_id in (
                "dialog.flash.view_diff_btn",
                "dialog.flash.compare_btn",
                "dialog.flash.read_eeprom_btn",
                "dialog.flash.write_eeprom_btn",
                "dialog.flash.reboot_ecu_btn",
            ):
                assert client.get_widget_info({"ui_id": btn_id}).get("enabled") is True

            # View Diff opens RomDiffSummaryDialog for active ROM edits.
            client.click({"ui_id": "dialog.flash.view_diff_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.rom_diff")
            assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] >= 1
            client.dialog_action("reject")
            client.wait_for_modal(ui_id="dialog.flash")

            # Identify ECU.
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(client, "ECU identified", SYNTH_ROM_ID, start_offset=offset)

            # Compare ECU against edited active ROM.
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.compare_btn"})
            _wait_for_flash_log(client, "Compare:", "Differing bytes:", start_offset=offset)

            # Read 256 B Serial EEPROM dump.
            original_eeprom = bytes.fromhex(ctrl.get_stats()["eeprom_hex"])
            assert len(original_eeprom) == EEPROM_SIZE

            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.read_eeprom_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=eep_dump_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "EEPROM read complete", start_offset=offset)
            assert eep_dump_path.read_bytes() == original_eeprom

            # Mutate bytes, write EEPROM via EepromWriteConfirmDialog with explicit backup path.
            mutated = bytearray(original_eeprom)
            mutated[0] ^= 0xFF
            mutated[37] = (mutated[37] + 17) & 0xFF
            mutated[255] ^= 0x5A
            eep_mod_path.write_bytes(mutated)

            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_eeprom_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=eep_mod_path, accept=True)
            client.wait_for_modal(ui_id="dialog.eeprom_confirm")
            client.set_text({"ui_id": "dialog.eeprom_confirm.backup_path"}, str(eep_backup_path))
            assert (
                client.get_widget_info({"ui_id": "dialog.eeprom_confirm.confirm_btn"}).get(
                    "enabled"
                )
                is True
            )
            client.click({"ui_id": "dialog.eeprom_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(client, "EEPROM write complete", start_offset=offset)

            assert eep_backup_path.read_bytes() == original_eeprom
            snap_after_eep = ctrl.get_stats()
            assert bytes.fromhex(snap_after_eep["eeprom_hex"]) == bytes(mutated)
            assert int(snap_after_eep["stats"]["eeprom_writes"]) >= 1

            # Explicit ECU reboot.
            resets_before = int(snap_after_eep["stats"]["ecu_resets"])
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.reboot_ecu_btn"})
            _wait_for_flash_log(
                client,
                "ECU rebooted into application mode",
                start_offset=offset,
            )
            assert int(ctrl.get_stats()["stats"]["ecu_resets"]) > resets_before

            # Load image with corrupted checksum and repair via Recalculate Checksums button.
            client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=bad_cs_rom_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.wait_for({"ui_id": "dialog.flash.fix_checksums_btn"})
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.fix_checksums_btn"})
            _wait_for_flash_log(
                client,
                "Checksums recalculated in memory",
                start_offset=offset,
            )

            # Advisory cross-flash confirmation when ECU reports a different ROM ID.
            ctrl.set_identity(sw_version=_CROSS_FLASH_ECU_ID)
            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_for_flash_log(
                client,
                "ECU identified",
                _CROSS_FLASH_ECU_ID,
                start_offset=offset,
            )

            offset = len(_flash_log_text(client))
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            confirm_modal = client.wait_for_modal(ui_id="dialog.flash_confirm")
            assert "cross-flash" in str(confirm_modal.get("title", "")).lower()
            cf_labels = client.query(
                {"class_name": "QLabel", "text_contains": _CROSS_FLASH_ECU_ID, "scope": "modal"}
            ).get("matches", [])
            assert any(SYNTH_ROM_ID in str(lbl.get("text", "")) for lbl in cf_labels), cf_labels
            assert (
                client.get_widget_info({"ui_id": "dialog.flash_confirm.confirm_btn"}).get("enabled")
                is True
            )
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_for_flash_log(
                client,
                "ECU write complete",
                "Cross-flash complete",
                start_offset=offset,
            )

            snap_final = ctrl.get_stats()
            assert int(snap_final["stats"]["flash_writes_committed"]) >= 1
            assert snap_final["ecu_corrupted"] is False

            _wait_for_flash_idle(client)
            client.click({"ui_id": "dialog.flash.close_btn"})
            client.wait_for_no_modal()
        finally:
            _dismiss_active_modal_if_any(session)
