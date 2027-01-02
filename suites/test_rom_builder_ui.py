"""Out-of-process GUI E2E suite for Core Studio Custom ROM Builder (SDK 1.6)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.plugins.nulz_e2e_rom_builder.nulz_e2e_rom_builder.images import (
    CAL_REGION_START,
    ROOMY_ROM_ID,
    TIGHT_ROM_ID,
    build_roomy_stock_rom,
    build_superseded_source_rom,
    build_tight_stock_rom,
    build_unsupported_rom,
    parse_patch_header,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e]

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_RB_PLUGIN_ID = "nulz.e2e.rom_builder"
_RB_FLASH_PROVIDER_ID = "e2e.rb.flash"
_RB_FLASH_ECU_ENV = "NULZ_E2E_RB_FLASH_ECU_PATH"


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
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


def _dismiss_modals(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _find_window_action(client: BridgeClient, ui_id: str) -> dict[str, Any]:
    tree = client.dump_tree(scope="window", max_depth=6, visible_only=False, include_actions=True)
    found: dict[str, Any] | None = None

    def _walk(node: object) -> None:
        nonlocal found
        if found is not None:
            return
        if isinstance(node, dict):
            raw_actions = node.get("actions")
            if isinstance(raw_actions, list):
                for act in raw_actions:
                    if isinstance(act, dict) and act.get("ui_id") == ui_id:
                        found = act
                        return
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(tree)
    assert found is not None, f"Action with ui_id={ui_id!r} not found in main window tree"
    return found


def _open_rom_builder_from_menu(client: BridgeClient) -> None:
    client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _browse_file_in_builder(
    client: BridgeClient,
    btn_ui_id: str,
    file_path: Path,
) -> None:
    client.click({"ui_id": btn_ui_id}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _wait_widget_visible(
    client: BridgeClient,
    ui_id: str,
    *,
    visible: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("visible")) is visible

    _wait_until(_check, timeout=timeout, description=f"{ui_id} visible={visible}")
    return last


def _wait_widget_enabled(
    client: BridgeClient,
    ui_id: str,
    *,
    enabled: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("enabled")) is enabled

    _wait_until(_check, timeout=timeout, description=f"{ui_id} enabled={enabled}")
    return last


def _wait_widget_text(
    client: BridgeClient,
    ui_id: str,
    expected_substring: str,
    *,
    exact: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        txt = str(last.get("text", ""))
        return (txt == expected_substring) if exact else (expected_substring in txt)

    _wait_until(
        _check,
        timeout=timeout,
        description=f"{ui_id} text {'==' if exact else 'contains'} {expected_substring!r}",
    )
    return last


def _wait_checkbox_state(
    client: BridgeClient,
    ui_id: str,
    *,
    checked: bool,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        return bool(last.get("checked")) is checked

    _wait_until(_check, timeout=timeout, description=f"{ui_id} checked={checked}")
    return last


def _flash_log_text(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))


def _wait_flash_idle(client: BridgeClient, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")),
        timeout=timeout,
        description="FlashDialog operation to finish",
    )


def _wait_flash_log(
    client: BridgeClient,
    *substrings: str,
    start_offset: int = 0,
    timeout: float = 15.0,
) -> str:
    last_slice = ""

    def _matches() -> bool:
        nonlocal last_slice
        last_slice = _flash_log_text(client)[start_offset:]
        return all(sub in last_slice for sub in substrings)

    _wait_until(
        _matches,
        timeout=timeout,
        description=f"FlashDialog log containing {substrings!r}",
    )
    _wait_flash_idle(client, timeout=timeout)
    return last_slice


def _run_flash_read(client: BridgeClient, readback_path: Path) -> None:
    offset = len(_flash_log_text(client))
    client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=readback_path, accept=True)
    client.wait_for_modal(ui_id="dialog.flash")
    _wait_flash_log(client, "ROM read complete", start_offset=offset)


def _assert_confirm_mode_locked_full(client: BridgeClient) -> None:
    mode_info = client.get_widget_info({"ui_id": "dialog.flash_confirm.mode"})
    assert mode_info.get("enabled") is False, f"Expected locked Full Flash mode: {mode_info!r}"
    items = mode_info.get("items")
    assert isinstance(items, list) and len(items) == 1, f"Unexpected mode options: {items!r}"
    assert items[0].get("data") == "full", f"Expected data='full', got {items[0]!r}"


def test_rom_builder_provider_gating_and_menu_availability(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify ROM Builder menu item and FlashDialog button hide without a registered provider."""
    # 1. Without nulz.e2e.rom_builder loaded: both entry points stay hidden.
    session_off = studio_launcher(demo=False, no_auto_connect=True)
    client_off = session_off.client
    try:
        menu_act = _find_window_action(client_off, "menu.rom.builder")
        assert menu_act.get("visible") is False, f"Expected hidden menu.rom.builder: {menu_act!r}"
        assert menu_act.get("enabled") is False, f"Expected disabled menu.rom.builder: {menu_act!r}"

        client_off.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
        client_off.wait_for_modal(ui_id="dialog.flash")
        btn_info = client_off.get_widget_info(
            {"ui_id": "dialog.flash.btn.builder", "visible_only": False}
        )
        assert btn_info.get("visible") is False, f"Expected hidden builder btn: {btn_info!r}"
        client_off.click({"ui_id": "dialog.flash.close_btn"})
        client_off.wait_for_no_modal()
    finally:
        _dismiss_modals(session_off)
    session_off.stop(graceful=True, force=True)

    # 2. With nulz.e2e.rom_builder enabled: both entry points become visible and enabled.
    session_on = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client_on = session_on.client
    try:
        menu_act = _find_window_action(client_on, "menu.rom.builder")
        assert menu_act.get("visible") is True, f"Expected visible menu.rom.builder: {menu_act!r}"
        assert menu_act.get("enabled") is True, f"Expected enabled menu.rom.builder: {menu_act!r}"

        client_on.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
        client_on.wait_for_modal(ui_id="dialog.flash")
        btn_info = client_on.get_widget_info({"ui_id": "dialog.flash.btn.builder"})
        assert btn_info.get("visible") is True
        assert btn_info.get("enabled") is True
        client_on.click({"ui_id": "dialog.flash.close_btn"})
        client_on.wait_for_no_modal()
    finally:
        _dismiss_modals(session_on)


def test_rom_builder_roomy_build_open_in_editor_compare_dirty_and_overwrite(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Drive full roomy build, options, budgets, overwrite prompt, editor open, compare & guards."""
    roomy_path = tmp_path / "roomy_stock.bin"
    roomy_path.write_bytes(build_roomy_stock_rom())
    existing_out = tmp_path / "existing_output.bin"
    existing_out.write_bytes(b"PREEXISTING_ROM_DATA")
    suggested_out = tmp_path / "custom_roomy_suggested.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Step 1: Browse roomy_stock.bin and verify source details.
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", roomy_path)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        details = _wait_widget_visible(client, "dialog.rom_builder.source_details", visible=True)
        details_text = str(details.get("text", ""))
        assert ROOMY_ROM_ID in details_text
        assert "Known Stock" in details_text
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        # Step 2: Badges, transitive requires, conflicts, and FeatureOptionsPanel.
        hw_badge = _wait_widget_visible(
            client, "dialog.rom_builder.feature.launch_control.hw_untested_badge", visible=True
        )
        assert hw_badge.get("text") == "HW Untested"

        # Checking launch_control auto-checks map_switching and disables conflicting eco_mode.
        client.click({"ui_id": "dialog.rom_builder.feature.launch_control"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.map_switching", checked=True)
        _wait_widget_enabled(client, "dialog.rom_builder.feature.eco_mode", enabled=False)
        conflict_badge = _wait_widget_visible(
            client, "dialog.rom_builder.feature.eco_mode.conflict_badge", visible=True
        )
        assert "Conflicts:" in str(conflict_badge.get("text", ""))
        assert "Launch Control" in str(conflict_badge.get("text", ""))

        # Uncheck launch_control -> eco_mode re-enabled and conflict badge hides.
        client.click({"ui_id": "dialog.rom_builder.feature.launch_control"})
        _wait_widget_enabled(client, "dialog.rom_builder.feature.eco_mode", enabled=True)
        _wait_widget_visible(
            client, "dialog.rom_builder.feature.eco_mode.conflict_badge", visible=False
        )

        # Check live_tuning (auto-checks can_telemetry) and map_switching.
        client.click({"ui_id": "dialog.rom_builder.feature.live_tuning"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)
        client.click({"ui_id": "dialog.rom_builder.feature.map_switching"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.map_switching", checked=True)

        # Drive all four FeatureOptionsPanel control kinds: bool, int, choice, float.
        mspe_loc = {"ui_id": "dialog.rom_builder.option.map_switching.enable_mspe"}
        _wait_widget_visible(client, mspe_loc["ui_id"], visible=True)
        assert client.get_widget_info(mspe_loc).get("checked") is True
        client.click(mspe_loc)
        _wait_checkbox_state(client, mspe_loc["ui_id"], checked=False)

        can_id_loc = {"ui_id": "dialog.rom_builder.option.can_telemetry.base_can_id"}
        client.set_value(can_id_loc, 0x6A0)
        assert client.get_widget_info(can_id_loc).get("value") == 0x6A0

        tick_loc = {"ui_id": "dialog.rom_builder.option.can_telemetry.tick_divisor"}
        client.select_combo(tick_loc, text="50 Hz")
        assert client.get_widget_info(tick_loc).get("current_text") == "50 Hz"

        gain_loc = {"ui_id": "dialog.rom_builder.option.can_telemetry.scale_gain"}
        client.set_value(gain_loc, 1.5)
        assert client.get_widget_info(gain_loc).get("value") == pytest.approx(1.5, abs=1e-3)

        pool_loc = {"ui_id": "dialog.rom_builder.option.live_tuning.lt_pool_size"}
        client.select_combo(pool_loc, text="2 KiB")
        assert client.get_widget_info(pool_loc).get("current_text") == "2 KiB"

        # Verify Flash/RAM budgets, dynamic RAM pool badge, and Unaudited RAM chip.
        _wait_widget_text(client, "dialog.rom_builder.budget.flash.status", "Fits", exact=True)
        _wait_widget_text(client, "dialog.rom_builder.budget.ram.status", "Fits", exact=True)
        pool_badge = _wait_widget_text(
            client, "dialog.rom_builder.budget.ram.pool_badge", "2 KiB", exact=False
        )
        assert pool_badge.get("visible") is True
        unaudited = _wait_widget_visible(
            client, "dialog.rom_builder.budget.window.ram_aux.unaudited_chip", visible=True
        )
        assert unaudited.get("text") == "Unaudited RAM"

        # Step 3: Build, verify result panel, test overwrite cancel, then open in ROM Editor.
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)
        summary = client.get_widget_info({"ui_id": "dialog.rom_builder.result_summary"})
        summary_txt = str(summary.get("text", ""))
        assert "Checksums: OK" in summary_txt
        assert "3 features" in summary_txt

        # Overwrite confirmation guard: decline overwrite and verify existing file untouched.
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(existing_out))
        client.click({"ui_id": "dialog.rom_builder.save_btn"}, async_dispatch=True)
        overwrite_box = client.wait_for_modal(class_name="QMessageBox")
        assert "overwrite" in str(overwrite_box.get("text", "")).lower()
        client.dialog_action("button", button="No")
        client.wait_for_modal(ui_id="dialog.rom_builder")
        assert existing_out.read_bytes() == b"PREEXISTING_ROM_DATA"

        # Set deterministic suggested save path and open in ROM Editor.
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(suggested_out))
        client.click({"ui_id": "dialog.rom_builder.open_in_editor_btn"})
        client.wait_for_no_modal()

        # Verify ROM Editor opened unsaved built ROM with overlay tables and options.
        client.wait_for({"ui_id": "dock.rom_tree"})
        info_lbl = _wait_widget_text(
            client, "dock.rom_tree.info_label", "Unsaved built ROM", exact=False
        )
        assert suggested_out.name in str(info_lbl.get("text", ""))
        pill_txt = str(client.get_widget_info({"ui_id": "rom.pill.status"}).get("text", ""))
        assert ROOMY_ROM_ID in pill_txt, pill_txt
        assert "*unsaved" in pill_txt or (
            pill_txt.endswith("\u2026") and "\u00b7 *u" in pill_txt
        ), f"Expected unsaved indicator in rom.pill.status, got {pill_txt!r}"
        toggle_txt = str(
            client.get_widget_info({"ui_id": "rom.btn.toggle", "visible_only": False}).get(
                "text", ""
            )
        )
        assert toggle_txt == "ROM *", f"Expected dirty ROM dock toggle, got {toggle_txt!r}"

        rom_info = _parse_mcp_payload(mcp.call_tool("get_rom_info"))
        assert rom_info["loaded"] is True
        assert rom_info["xmlid"] == ROOMY_ROM_ID
        tables_res = _parse_mcp_payload(mcp.call_tool("list_rom_tables"))
        table_ids = {t["id"] for t in tables_res["tables"]}
        assert {
            "fuel_target",
            "rev_limit",
            "patch:map_switching:slot_count",
            "patch:can_telemetry:enabled",
            "patch:can_telemetry:base_can_id",
            "patch:live_tuning:pool_size",
        } <= table_ids

        can_id_tbl = _parse_mcp_payload(
            mcp.call_tool("read_rom_table", {"table_id": "patch:can_telemetry:base_can_id"})
        )
        assert round(float(can_id_tbl["values"][0][0])) == 0x6A0
        pool_tbl = _parse_mcp_payload(
            mcp.call_tool("read_rom_table", {"table_id": "patch:live_tuning:pool_size"})
        )
        assert round(float(pool_tbl["values"][0][0])) == 2048

        # Compare ROM against roomy_stock.bin.
        client.trigger_action(ui_id="menu.rom.compare", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=roomy_path, accept=True)
        client.wait_for_no_modal()
        _wait_widget_text(client, "dock.rom_tree.info_label", "Compare:", exact=False)

        # Edit a table and open Custom ROM Builder -> verify dirty_source_notice banner.
        rev_before = int(_parse_mcp_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_mcp_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "rev_limit",
                    "op": "set_cells",
                    "expected_revision": rev_before,
                    "rationale": "E2E dirty source check",
                    "updates": [{"row": 0, "col": 0, "value": 7100.0}],
                },
            )
        )
        _open_rom_builder_from_menu(client)
        dirty_banner = _wait_widget_visible(
            client, "dialog.rom_builder.dirty_source_notice", visible=True
        )
        assert "unsaved" in str(dirty_banner.get("text", "")).lower()
        assert client.get_widget_info({"ui_id": "dialog.rom_builder.source_path"}).get("text") == ""
        client.click({"ui_id": "dialog.rom_builder.cancel_btn"})
        client.wait_for_no_modal()

        # Verify Save As dialog pre-fills suggested_save_path.
        client.trigger_action(ui_id="menu.rom.save_as", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        fname_edit = client.get_widget_info({"object_name": "fileNameEdit", "scope": "modal"})
        assert suggested_out.name in str(fname_edit.get("text", ""))
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Verify close-guard prompt for unsaved built ROM (Cancel keeps open, Discard closes).
        client.trigger_action(ui_id="menu.rom.close", async_dispatch=True)
        close_box = client.wait_for_modal(class_name="QMessageBox")
        assert "unsaved" in str(close_box.get("text", "")).lower()
        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()
        assert _parse_mcp_payload(mcp.call_tool("get_rom_info"))["loaded"] is True

        client.close_window(force=False, async_dispatch=True)
        win_guard = client.wait_for_modal(class_name="QMessageBox")
        assert "unsaved" in str(win_guard.get("text", "")).lower()
        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()

        # Save the built ROM via Save As and verify all modified options propagated to binary.
        client.trigger_action(ui_id="menu.rom.save_as", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=suggested_out, accept=True)
        client.wait_for_no_modal()
        _wait_until(suggested_out.is_file, description="saved roomy ROM file on disk")
        saved_hdr = parse_patch_header(suggested_out.read_bytes())
        assert saved_hdr is not None
        assert saved_hdr.enable_mspe is False
        assert saved_hdr.base_can_id == 0x6A0
        assert saved_hdr.tick_divisor == 2
        assert saved_hdr.scale_gain_x100 == 150
        assert saved_hdr.lt_pool_size == 2048

        # Re-dirty and verify Discard closes the ROM cleanly.
        rev_after_save = int(_parse_mcp_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_mcp_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "rev_limit",
                    "op": "set_cells",
                    "expected_revision": rev_after_save,
                    "rationale": "E2E post-save close discard check",
                    "updates": [{"row": 0, "col": 0, "value": 7150.0}],
                },
            )
        )
        client.trigger_action(ui_id="menu.rom.close", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Discard")
        client.wait_for_no_modal()
        assert _parse_mcp_payload(mcp.call_tool("get_rom_info"))["loaded"] is False
    finally:
        _dismiss_modals(session)


def test_rom_builder_tight_fragmentation_unsupported_rebuild_and_rollback(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify unsupported card, tight fragmentation block, cal constraints, and exact rollback."""
    tight_stock_bytes = build_tight_stock_rom()
    tight_path = tmp_path / "tight_stock.bin"
    tight_path.write_bytes(tight_stock_bytes)
    unsup_path = tmp_path / "unsupported.bin"
    unsup_path.write_bytes(build_unsupported_rom())
    tight_patched_path = tmp_path / "tight_patched.bin"
    tight_rebuilt_path = tmp_path / "tight_rebuilt.bin"
    tight_rolled_back_path = tmp_path / "tight_rolled_back.bin"
    tight_rolled_back_path.write_bytes(b"OVERWRITE_ME")

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client = session.client

    try:
        _open_rom_builder_from_menu(client)

        # Unsupported ROM shows unsupported_card and disables Next.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", unsup_path)
        _wait_widget_visible(client, "dialog.rom_builder.unsupported_card", visible=True)
        assert client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled") is (
            False
        )

        # Tight stock ROM: Step 2 fragmentation fit hint + fragmentation block.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", tight_path)
        _wait_widget_visible(client, "dialog.rom_builder.unsupported_card", visible=False)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        fit_hint = _wait_widget_visible(
            client, "dialog.rom_builder.feature.heavy_atomic.fit_hint", visible=True
        )
        assert fit_hint.get("text") == "Won't fit"
        client.click({"ui_id": "dialog.rom_builder.feature.heavy_atomic.fit_hint"})
        fit_detail = _wait_widget_visible(
            client, "dialog.rom_builder.feature.heavy_atomic.fit_hint_detail", visible=True
        )
        detail_txt = str(fit_detail.get("text", ""))
        assert "3,584" in detail_txt
        assert "3,072" in detail_txt

        # Select heavy_atomic -> Fragmentation Blocked banner, status, and disabled build button.
        client.click({"ui_id": "dialog.rom_builder.feature.heavy_atomic"})
        _wait_widget_visible(
            client, "dialog.rom_builder.budget.flash.fragmentation_banner", visible=True
        )
        _wait_widget_text(
            client,
            "dialog.rom_builder.budget.flash.status",
            "Fragmentation Blocked",
            exact=True,
        )
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=False)

        # Uncheck heavy_atomic, select map_switching (cal window -> Full Write banner), and build.
        client.click({"ui_id": "dialog.rom_builder.feature.heavy_atomic"})
        client.click({"ui_id": "dialog.rom_builder.feature.map_switching"})
        wc_banner = _wait_widget_visible(
            client, "dialog.rom_builder.write_constraints_banner", visible=True
        )
        assert "Full Flash Write Required" in str(wc_banner.get("text", ""))
        _wait_widget_text(client, "dialog.rom_builder.budget.flash.status", "Fits", exact=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)

        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(tight_patched_path))
        client.click({"ui_id": "dialog.rom_builder.save_btn"})
        client.wait_for_no_modal()
        assert tight_patched_path.is_file()
        patched_hdr = parse_patch_header(tight_patched_path.read_bytes())
        assert patched_hdr is not None and patched_hdr.in_cal_flag is True

        # Re-open tight_patched.bin -> clean_defaults_notice + clean-defaults rebuild.
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", tight_patched_path)
        _wait_widget_visible(client, "dialog.rom_builder.clean_defaults_notice", visible=True)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)
        _wait_checkbox_state(client, "dialog.rom_builder.feature.map_switching", checked=True)

        # Add can_telemetry alongside map_switching -> Rebuild Custom ROM (action_kind="rebuild").
        client.click({"ui_id": "dialog.rom_builder.feature.can_telemetry"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)
        _wait_widget_text(client, "dialog.rom_builder.build_btn", "Rebuild Custom ROM", exact=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(tight_rebuilt_path))
        client.click({"ui_id": "dialog.rom_builder.save_btn"})
        client.wait_for_no_modal()
        assert tight_rebuilt_path.is_file()
        rebuilt_hdr = parse_patch_header(tight_rebuilt_path.read_bytes())
        assert rebuilt_hdr is not None
        assert set(rebuilt_hdr.enabled_features) == {"map_switching", "can_telemetry"}
        assert rebuilt_hdr.in_cal_flag is True

        # Re-open tight_rebuilt.bin -> uncheck all features -> stockless rollback to stock.
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", tight_rebuilt_path)
        _wait_widget_visible(client, "dialog.rom_builder.clean_defaults_notice", visible=True)
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)
        _wait_checkbox_state(client, "dialog.rom_builder.feature.map_switching", checked=True)
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)

        client.click({"ui_id": "dialog.rom_builder.feature.map_switching"})
        client.click({"ui_id": "dialog.rom_builder.feature.can_telemetry"})
        _wait_widget_text(client, "dialog.rom_builder.build_btn", "Rollback to Stock", exact=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)

        # Save over pre-existing file and accept overwrite confirmation.
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(tight_rolled_back_path))
        client.click({"ui_id": "dialog.rom_builder.save_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_no_modal()

        assert tight_rolled_back_path.read_bytes() == tight_stock_bytes
    finally:
        _dismiss_modals(session)


def test_rom_builder_flash_dialog_readback_mandatory_save_write_constraints_and_unwind(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify FlashDialog readback -> builder -> mandatory save -> Full Write lock -> unwind."""
    tight_stock_bytes = build_tight_stock_rom()
    ecu_bin_path = tmp_path / "ecu_flash.bin"
    ecu_bin_path.write_bytes(tight_stock_bytes)
    last_write_meta = Path(f"{ecu_bin_path}.last_write.json")

    tight_stock_file = tmp_path / "tight_stock.bin"
    tight_stock_file.write_bytes(tight_stock_bytes)
    readback_1 = tmp_path / "readback_1.bin"
    readback_2 = tmp_path / "readback_2.bin"
    built_for_flash = tmp_path / "tight_built_for_flash.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
        extra_env={_RB_FLASH_ECU_ENV: str(ecu_bin_path)},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Open FlashDialog, select synthetic flasher, and read current ECU ROM.
        client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.flash")
        client.select_combo({"ui_id": "dialog.flash.provider"}, data=_RB_FLASH_PROVIDER_ID)
        _wait_widget_enabled(client, "dialog.flash.read_btn", enabled=True)
        _run_flash_read(client, readback_1)
        assert readback_1.read_bytes() == tight_stock_bytes

        # Launch Customize ROM... from FlashDialog (auto-loads ECU readback), build map_switching.
        client.click({"ui_id": "dialog.flash.btn.builder"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_builder")
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        client.click({"ui_id": "dialog.rom_builder.feature.map_switching"})
        _wait_widget_visible(client, "dialog.rom_builder.write_constraints_banner", visible=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)

        # Use in Flasher requires mandatory .bin save on disk: empty path warns and stays open.
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, "")
        client.click({"ui_id": "dialog.rom_builder.use_in_flasher_btn"}, async_dispatch=True)
        warn_box = client.wait_for_modal(class_name="QMessageBox")
        warn_title = str(warn_box.get("title") or warn_box.get("window_title") or "")
        warn_text = str(warn_box.get("text", ""))
        assert "Save Path Required" in warn_title or "Specify an output .bin file path" in (
            warn_text
        ), warn_box
        client.dialog_action("button", button="OK")
        client.wait_for_modal(ui_id="dialog.rom_builder")
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)
        assert not built_for_flash.exists()

        # Set a valid save path and complete Use in Flasher.
        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(built_for_flash))
        client.click({"ui_id": "dialog.rom_builder.use_in_flasher_btn"})
        client.wait_for_modal(ui_id="dialog.flash")
        assert built_for_flash.is_file()
        built_bytes = built_for_flash.read_bytes()

        # Verify Full Write Only chip and locked Full Flash confirm dialog.
        chip = _wait_widget_visible(
            client, "dialog.flash.image_match.constraint_chip", visible=True
        )
        assert "Full Write Only" in str(chip.get("text", ""))

        offset = len(_flash_log_text(client))
        client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.flash_confirm")
        _assert_confirm_mode_locked_full(client)
        client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
        client.wait_for_modal(ui_id="dialog.flash")
        _wait_flash_log(client, "ECU write complete", start_offset=offset)

        meta = json.loads(last_write_meta.read_text(encoding="utf-8"))
        assert meta["mode"] == "full"
        assert meta["size"] == len(built_bytes)
        assert ecu_bin_path.read_bytes() == built_bytes

        # Post-readback live ECU detection: ECU holds tight_patched, browsing tight_stock still
        # blocks cal-only writes because live ECU cal window is occupied.
        _run_flash_read(client, readback_2)
        assert readback_2.read_bytes() == built_bytes

        client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=tight_stock_file, accept=True)
        client.wait_for_modal(ui_id="dialog.flash")

        chip_after = _wait_widget_visible(
            client, "dialog.flash.image_match.constraint_chip", visible=True
        )
        assert "Full Write Only" in str(chip_after.get("text", ""))

        client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.flash_confirm")
        _assert_confirm_mode_locked_full(client)
        client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
        client.wait_for_modal(ui_id="dialog.flash")

        # FlashDialog -> Customize ROM... -> Open in ROM Editor cleanly unwinds BOTH modals.
        client.click({"ui_id": "dialog.flash.btn.builder"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_builder")
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        client.click({"ui_id": "dialog.rom_builder.feature.can_telemetry"})
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)

        client.click({"ui_id": "dialog.rom_builder.open_in_editor_btn"})
        client.wait_for_no_modal()
        assert client.get_state().get("open_dialogs") == []

        client.wait_for({"ui_id": "dock.rom_tree"})
        badge = client.get_widget_info(
            {"ui_id": "dock.rom_tree.rom_id_badge", "visible_only": False}
        )
        assert badge.get("text") == TIGHT_ROM_ID
        _wait_widget_text(client, "dock.rom_tree.info_label", "Unsaved built ROM", exact=False)
        rom_info = _parse_mcp_payload(mcp.call_tool("get_rom_info"))
        assert rom_info["loaded"] is True
        assert rom_info["xmlid"] == TIGHT_ROM_ID
        tables = _parse_mcp_payload(mcp.call_tool("list_rom_tables"))["tables"]
        assert any(t["id"] == "patch:can_telemetry:enabled" for t in tables)
    finally:
        _dismiss_modals(session)


def test_rom_builder_superseded_two_stage_confirmation_and_live_edit_guard(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify two-stage superseded target-base gate, bootloader splice, and Live Edit guard."""
    sup_bytes = build_superseded_source_rom()
    roomy_bytes = build_roomy_stock_rom()
    tight_bytes = build_tight_stock_rom()

    sup_path = tmp_path / "superseded_src.bin"
    sup_path.write_bytes(sup_bytes)
    roomy_path = tmp_path / "roomy_stock.bin"
    roomy_path.write_bytes(roomy_bytes)
    tight_path = tmp_path / "tight_stock.bin"
    tight_path.write_bytes(tight_bytes)
    upgraded_path = tmp_path / "upgraded_roomy.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_RB_PLUGIN_ID,),
    )
    client = session.client

    try:
        # 1. Superseded two-stage confirmation flow.
        _open_rom_builder_from_menu(client)
        _browse_file_in_builder(client, "dialog.rom_builder.browse_source_btn", sup_path)
        _wait_widget_visible(client, "dialog.rom_builder.superseded_card", visible=True)
        assert client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled") is (
            False
        )

        # Browse WRONG target base image -> status error, Next remains disabled.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_target_base_btn", tight_path)
        bad_status = _wait_widget_text(
            client, "dialog.rom_builder.target_base_status", "mismatch", exact=False
        )
        assert bad_status.get("properties", {}).get("role") == "error"
        assert client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled") is (
            False
        )

        # Browse VALID target base image -> status ok, Next STILL disabled until checkbox checked.
        _browse_file_in_builder(client, "dialog.rom_builder.browse_target_base_btn", roomy_path)
        ok_status = _wait_widget_text(
            client, "dialog.rom_builder.target_base_status", "Verified", exact=False
        )
        assert ok_status.get("properties", {}).get("role") == "ok"
        assert client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled") is (
            False
        )

        # Confirm superseded checkbox -> Next becomes enabled.
        client.click({"ui_id": "dialog.rom_builder.superseded_confirm_check"})
        _wait_widget_enabled(client, "dialog.rom_builder.next_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.page.features", visible=True)

        # Enable live_tuning (auto-checks can_telemetry) so built image also exercises Live Edit.
        client.click({"ui_id": "dialog.rom_builder.feature.live_tuning"})
        _wait_checkbox_state(client, "dialog.rom_builder.feature.can_telemetry", checked=True)
        _wait_widget_enabled(client, "dialog.rom_builder.build_btn", enabled=True)
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_widget_visible(client, "dialog.rom_builder.result_panel", visible=True)

        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(upgraded_path))
        client.click({"ui_id": "dialog.rom_builder.save_btn"})
        client.wait_for_no_modal()

        upgraded_bytes = upgraded_path.read_bytes()
        assert upgraded_bytes[:CAL_REGION_START] == sup_bytes[:CAL_REGION_START]
        assert upgraded_bytes[:CAL_REGION_START] != roomy_bytes[:CAL_REGION_START]
        assert upgraded_bytes[0x2004:0x2010] == ROOMY_ROM_ID.encode("ascii")
        assert upgraded_bytes[0x2100:0x2180] == roomy_bytes[0x2100:0x2180]

        # 2. Live Edit guard: open patched roomy ROM, arm Live Edit, test Cancel vs Disarm.
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=upgraded_path, accept=True)
        client.wait_for_no_modal()

        _wait_widget_visible(client, "rom.pill.live", visible=True)
        client.trigger_action(ui_id="menu.rom.live.toggle_arm")
        _wait_widget_text(client, "rom.pill.live", "Live \u00b7", exact=False)

        # Trigger Custom ROM Builder while armed -> Live Edit disarm prompt appears; Cancel blocks.
        client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
        disarm_box = client.wait_for_modal(class_name="QMessageBox")
        assert "Disable Live Edit" in str(disarm_box.get("text", ""))
        client.dialog_action("button", button="Cancel")
        client.wait_for_no_modal()
        client.process_events(rounds=4, delay_ms=50)
        assert client.get_state().get("active_modal") is None
        assert "Live \u00b7" in str(client.get_widget_info({"ui_id": "rom.pill.live"}).get("text"))

        # Trigger Custom ROM Builder again -> accept disarm -> Live Edit disarms & builder opens.
        client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Revert ECU back to Flash", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_builder")
        _wait_widget_text(client, "rom.pill.live", "Live", exact=True)

        client.click({"ui_id": "dialog.rom_builder.cancel_btn"})
        client.wait_for_no_modal()
    finally:
        _dismiss_modals(session)
