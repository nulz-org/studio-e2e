"""Deep live E2E tests for ROM LiveTuningPopover, 3D/2D canvases, table ops, multi-ROM, and defs."""

from __future__ import annotations

import json
import math
import struct
import time
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.bridge_client import BridgeError
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.rom_fixture import (
    BOOST_TARGET_ADDR,
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    RPM_AXIS_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    SYNTH_ROM_ID_ADDR,
    SYNTH_ROM_SIZE,
    THROTTLE_AXIS_ADDR,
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


def _build_modified_rom(
    *,
    rev_limit: int = 6800,
    fuel_0_0_raw: int | None = None,
    mismatch_fuel_mirror: bool = False,
) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    packed_rev = struct.pack(">H", rev_limit)
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed_rev
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed_rev
    if fuel_0_0_raw is not None:
        packed_fuel = struct.pack(">H", fuel_0_0_raw)
        buf[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 2] = packed_fuel
        buf[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] = packed_fuel
    if mismatch_fuel_mirror:
        orig_mirror = int.from_bytes(
            buf[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2],
            "big",
        )
        buf[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] = (orig_mirror + 25).to_bytes(
            2, "big"
        )
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


def _build_custom_id_rom(xmlid: str) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    encoded = xmlid.encode("ascii")
    assert len(encoded) <= 16
    slot = encoded.ljust(16, b"\xff")
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + 16] = slot
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


def _build_single_table_json_pack(
    xmlid: str,
    *,
    table_id: str,
    table_name: str,
    address: int = BOOST_TARGET_ADDR,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": xmlid,
                    "internal_id_address": SYNTH_ROM_ID_ADDR,
                    "internal_id_string": xmlid,
                    "file_size": SYNTH_ROM_SIZE,
                    "endian": "big",
                    "ecu_id": xmlid,
                    "make": "Nulz",
                    "model": "ShardTest",
                },
                "tables": [
                    {
                        "id": table_id,
                        "name": table_name,
                        "category": "Boost",
                        "type": "2D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "address": address,
                        "scaling": {
                            "units": "kPa",
                            "expression": "x*0.1",
                            "to_raw": "x*10",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "address": RPM_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Engine RPM",
                            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x"},
                        },
                    }
                ],
            }
        ],
    }


def _build_userlevel_json_pack() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": SYNTH_ROM_ID,
                    "internal_id_address": SYNTH_ROM_ID_ADDR,
                    "internal_id_string": SYNTH_ROM_ID,
                    "file_size": SYNTH_ROM_SIZE,
                    "endian": "big",
                    "ecu_id": SYNTH_ROM_ID,
                    "make": "Nulz",
                    "model": "LevelTest",
                },
                "tables": [
                    {
                        "id": "rev_limit",
                        "name": "Rev Limit",
                        "category": "Limiters",
                        "type": "1D",
                        "userlevel": 1,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "address": REV_LIMIT_ADDR,
                        "mirrors": [REV_LIMIT_MIRROR_ADDR],
                        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x"},
                    },
                    {
                        "id": "adv_fuel",
                        "name": "Advanced Fuel Trim",
                        "category": "Debug Maps",
                        "type": "3D",
                        "userlevel": 4,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "address": FUEL_MAIN_ADDR,
                        "scaling": {
                            "units": "AFR",
                            "expression": "x*0.01",
                            "to_raw": "x*100",
                            "format": "0.00",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "address": RPM_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Engine RPM",
                            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x"},
                        },
                        "y_axis": {
                            "kind": "rom",
                            "address": THROTTLE_AXIS_ADDR,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "name": "Throttle",
                            "scaling": {"units": "%", "expression": "x*0.1", "to_raw": "x*10"},
                        },
                    },
                ],
            }
        ],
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


def _read_table(mcp: Any, table_id: str) -> list[list[float]]:
    payload = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": table_id}))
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


def _open_live_popover(client: BridgeClient) -> None:
    popup = client.get_state().get("active_popup")
    if isinstance(popup, dict) and popup.get("object_name") == "LiveTuningPopover":
        return
    client.click({"ui_id": "rom.pill.live"})
    client.wait_for_state(
        lambda s: (
            isinstance(s.get("active_popup"), dict)
            and s["active_popup"].get("object_name") == "LiveTuningPopover"
        ),
        description="LiveTuningPopover visible",
    )


def _popup_button_texts(client: BridgeClient) -> list[str]:
    matches = client.query(
        {"class_name": "QPushButton", "scope": "popup"},
        limit=40,
    ).get("matches", [])
    return [str(m.get("text", "")) for m in matches]


def _wait_popup_button(client: BridgeClient, text: str) -> None:
    _wait_until(
        lambda: text in _popup_button_texts(client),
        timeout=8.0,
        description=f"popover button {text!r} visible",
    )


def test_live_tuning_popover_enable_edit_unmap_verify_diverge_and_actions(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_dbc.dbc"
    rom_path = tmp_path / "synth_8k.bin"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    rom_path.write_bytes(build_synthetic_rom_image())

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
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
                description="live DBC RPM streaming before live tuning",
            )
            _open_file_via_menu(
                session,
                "menu.rom.open",
                rom_path,
                toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
            )

            # Open LiveTuningPopover from rom.pill.live and enable Live Edit.
            _open_live_popover(client)
            _wait_popup_button(client, "Enable Live Edit")
            client.click(
                {"class_name": "QPushButton", "text": "Enable Live Edit", "scope": "popup"}
            )
            _wait_for_toast(session, "Live Edit enabled")

            # Re-open/refresh popover to confirm armed actions.
            _open_live_popover(client)
            armed_btns = _popup_button_texts(client)
            assert "Disable Live Edit..." in armed_btns
            assert "Verify RAM Readback" in armed_btns
            assert "Commit Changes to Flash..." in armed_btns

            # Edit fuel_main while armed -> allocation row + pool_bar appear.
            rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": rev,
                        "rationale": "Popover allocation test",
                        "updates": [{"row": 0, "col": 0, "value": 13.4}],
                    },
                )
            )
            _wait_until(
                lambda: int(ctrl.get_stats()["live_ram_patch_count"]) >= 2,
                timeout=10.0,
                description="VirtualECU RAM patch applied",
            )

            # Close and re-open popover so allocation list and pool bar reflect new patch.
            client.key_press(
                "escape", locator={"object_name": "LiveTuningPopover", "scope": "popup"}
            )
            client.wait_for_state(
                lambda s: s.get("active_popup") is None,
                description="LiveTuningPopover closed",
            )
            # Clear plugin_live's 200ms hide-then-click debounce before re-opening.
            time.sleep(0.28)
            _open_live_popover(client)

            bars = client.query(
                {"class_name": "QProgressBar", "scope": "popup"},
                limit=5,
            ).get("matches", [])
            assert bars, "Expected pool_bar QProgressBar inside LiveTuningPopover"
            assert int(bars[0].get("value") or 0) >= 2

            alloc_labels = client.query(
                {"class_name": "QLabel", "text_contains": "Primary Fuel Map", "scope": "popup"},
                limit=5,
            ).get("matches", [])
            assert alloc_labels, "Expected active RAM allocation row for Primary Fuel Map"

            # Verify RAM Readback via popover button.
            client.click(
                {"class_name": "QPushButton", "text": "Verify RAM Readback", "scope": "popup"}
            )
            _wait_for_toast(session, "ECU RAM readback verified OK")

            # Per-table Unmap button removes both primary and mirror allocations from ECU RAM.
            patches_before_unmap = ctrl.get_stats()["live_ram_patches"]
            assert any(
                FUEL_MAIN_ADDR <= int(addr, 16) < FUEL_MAIN_ADDR + 32
                for addr in patches_before_unmap
            ), patches_before_unmap
            assert any(
                FUEL_MAIN_MIRROR_ADDR <= int(addr, 16) < FUEL_MAIN_MIRROR_ADDR + 32
                for addr in patches_before_unmap
            ), patches_before_unmap
            client.click({"class_name": "QPushButton", "text": "Unmap", "scope": "popup"})
            _wait_for_toast(session, "Unmapped ECU RAM allocation fuel_main")
            _wait_until(
                lambda: (
                    not any(
                        FUEL_MAIN_ADDR <= int(addr, 16) < FUEL_MAIN_ADDR + 32
                        or FUEL_MAIN_MIRROR_ADDR <= int(addr, 16) < FUEL_MAIN_MIRROR_ADDR + 32
                        for addr in ctrl.get_stats()["live_ram_patches"]
                    )
                ),
                timeout=10.0,
                description="VirtualECU primary and mirror RAM patches cleared after Unmap",
            )

            # Re-edit to populate RAM again, then drop clients to trigger Diverged state.
            rev2 = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
            _parse_tool_payload(
                mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": rev2,
                        "rationale": "Trigger diverged state test",
                        "updates": [{"row": 0, "col": 1, "value": 13.1}],
                    },
                )
            )
            _wait_until(
                lambda: int(ctrl.get_stats()["live_ram_patch_count"]) >= 2,
                timeout=10.0,
                description="Second RAM patch applied before disconnect",
            )

            client.key_press(
                "escape", locator={"object_name": "LiveTuningPopover", "scope": "popup"}
            )
            client.wait_for_state(lambda s: s.get("active_popup") is None)
            time.sleep(0.28)

            ctrl.drop_data_clients()
            _wait_until(
                lambda: (
                    "diverged"
                    in str(
                        client.get_widget_info({"ui_id": "rom.pill.live"}).get("text", "")
                    ).lower()
                    and (st := client.get_state())["retiring_live_workers"] == 0
                    and st["live_bus_active"] is False
                ),
                timeout=10.0,
                description=(
                    "rom.pill.live transitions to Diverged and live worker exits after bus drop"
                ),
            )

            # Reconnect transport and inspect popover recovery controls.
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _parse_tool_payload(
                        mcp.call_tool("get_dashboard_state", {"section": "connection"})
                    )["connection"].get("source_state")
                    == "connected"
                ),
                timeout=10.0,
                description="bus reconnected after drop",
            )

            _open_live_popover(client)
            hdr_labels = client.query(
                {"class_name": "QLabel", "text_contains": "Diverged", "scope": "popup"},
                limit=5,
            ).get("matches", [])
            assert hdr_labels, "Expected Diverged status header in LiveTuningPopover"

            # Verify RAM Readback clears diverged state or Commit/Disable controls are reachable.
            pop_btns = _popup_button_texts(client)
            assert "Verify RAM Readback" in pop_btns
            assert "Commit Changes to Flash..." in pop_btns
            assert "Disable Live Edit..." in pop_btns

            # "Revert ECU back to Flash" disarms Live Edit and reverts ECU RAM in one step.
            client.click(
                {"class_name": "QPushButton", "text": "Disable Live Edit...", "scope": "popup"},
                async_dispatch=True,
            )
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Revert ECU back to Flash")
            client.wait_for_no_modal()
            _wait_for_toast(session, "Live Edit disabled and ECU RAM reverted to Flash")
            _wait_until(
                lambda: int(ctrl.get_stats()["live_ram_patch_count"]) == 0,
                timeout=10.0,
                description="ECU RAM reverted after disable choice",
            )

            # Disarmed popover with no active ECU RAM state exposes only Enable Live Edit
            # and Reconnect Sync, hiding active-only RAM actions.
            _open_live_popover(client)
            off_btns = _popup_button_texts(client)
            assert "Enable Live Edit" in off_btns
            assert "Reconnect Sync" in off_btns
            assert "Revert RAM to Flash" not in off_btns
            assert "Commit Changes to Flash..." not in off_btns

            # Re-enable and verify the "Keep changes active in RAM" disable option as well.
            client.click(
                {"class_name": "QPushButton", "text": "Enable Live Edit", "scope": "popup"}
            )
            _wait_for_toast(session, "Live Edit enabled")

            _open_live_popover(client)
            client.click(
                {"class_name": "QPushButton", "text": "Disable Live Edit...", "scope": "popup"},
                async_dispatch=True,
            )
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action(
                "button",
                button="Keep changes active in RAM (until ignition off)",
            )
            client.wait_for_no_modal()
            _wait_for_toast(session, "Live Edit disabled")

            # RAM-active disarmed popover exposes Revert RAM to Flash and Commit Changes.
            _open_live_popover(client)
            keep_ram_btns = _popup_button_texts(client)
            assert "Enable Live Edit" in keep_ram_btns
            assert "Reconnect Sync" in keep_ram_btns
            assert "Revert RAM to Flash" in keep_ram_btns
            assert "Commit Changes to Flash..." in keep_ram_btns
            client.click({"class_name": "QPushButton", "text": "Reconnect Sync", "scope": "popup"})
            _wait_for_toast(session, "Discovered")
        finally:
            _dismiss_active_modal_if_any(session)


def test_3d_surface_and_2d_curve_direct_interactions(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "synth_8k.bin"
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
        # Open a clean tab so the 3D and 2D ROM cards fit inside the viewport rather than
        # stacking below the 14 widgets of Demo Preset's Overview tab.
        rom_tab_id = _parse_tool_payload(
            mcp.call_tool("manage_tabs", {"action": "create", "name": "ROM Direct"})
        )["tab_id"]
        _parse_tool_payload(
            mcp.call_tool("manage_tabs", {"action": "select", "tab_id": rom_tab_id})
        )

        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Primary Fuel Map",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom3d.table_canvas"})

        # Switch 3D ROM card to surface view and exercise orbit, projection, reset.
        client.click({"ui_id": "rom3d.surface_btn"})
        surf_info = client.wait_for({"ui_id": "rom3d.surface_canvas"})
        geom = surf_info["geometry"]
        w, h = int(geom["w"]), int(geom["h"])
        assert w > 80 and h > 80

        shot_initial = tmp_path / "surf_initial.png"
        shot_orbited = tmp_path / "surf_orbited.png"
        shot_persp = tmp_path / "surf_persp.png"
        shot_reset = tmp_path / "surf_reset.png"

        client.screenshot(locator={"ui_id": "rom3d.surface_canvas"}, output_path=shot_initial)
        client.mouse_drag(
            {"ui_id": "rom3d.surface_canvas"},
            source_pos=(int(w * 0.15), int(h * 0.55)),
            dx=90,
            dy=-35,
            steps=10,
        )
        client.process_events(rounds=4)
        client.screenshot(locator={"ui_id": "rom3d.surface_canvas"}, output_path=shot_orbited)
        assert shot_orbited.read_bytes() != shot_initial.read_bytes()

        assert client.get_widget_info({"ui_id": "rom3d.proj_btn"}).get("checked") is True
        client.click({"ui_id": "rom3d.proj_btn"})
        client.process_events(rounds=4)
        assert client.get_widget_info({"ui_id": "rom3d.proj_btn"}).get("checked") is False
        client.screenshot(locator={"ui_id": "rom3d.surface_canvas"}, output_path=shot_persp)
        assert shot_persp.read_bytes() != shot_orbited.read_bytes()

        client.click({"ui_id": "rom3d.reset_cam_btn"})
        client.process_events(rounds=4)
        client.screenshot(locator={"ui_id": "rom3d.surface_canvas"}, output_path=shot_reset)
        assert shot_reset.read_bytes() != shot_persp.read_bytes()

        # Toggle Edit mode via 'E' shortcut (and verify button checked state).
        client.key_press("e", locator={"ui_id": "rom3d.surface_canvas"})
        client.process_events(rounds=3)
        if client.get_widget_info({"ui_id": "rom3d.edit_mode_btn"}).get("checked") is not True:
            client.click({"ui_id": "rom3d.edit_mode_btn"})
        assert client.get_widget_info({"ui_id": "rom3d.edit_mode_btn"}).get("checked") is True

        # Z-drag a surface vertex using deterministic sweep around the projected surface center.
        orig_fuel = _read_table(mcp, "fuel_main")
        surface_edited = False
        for fx in (0.48, 0.54, 0.58, 0.62, 0.44, 0.66):
            for fy in (0.42, 0.48, 0.36, 0.54):
                client.mouse_drag(
                    {"ui_id": "rom3d.surface_canvas"},
                    source_pos=(int(w * fx), int(h * fy)),
                    dx=0,
                    dy=-48,
                    steps=8,
                )
                client.process_events(rounds=3)
                if _read_table(mcp, "fuel_main") != orig_fuel:
                    surface_edited = True
                    break
            if surface_edited:
                break
        assert surface_edited, "3D surface Z-drag did not modify any fuel_main cell"

        # Switch to 2D card and drag a curve point upward.
        _ensure_rom_tree_visible(client)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Target Boost",
            double_click=True,
            expand=True,
        )
        curve_info = client.wait_for({"ui_id": "rom2d.curve_canvas"})
        cg = curve_info["geometry"]
        cw, ch = int(cg["w"]), int(cg["h"])
        orig_boost = _read_table(mcp, "boost_target")
        curve_edited = False
        # Point 0 is at left edge of plot rect (~left_pad); point 1 at ~1/3 width; point 2 at ~2/3.
        for fx in (0.38, 0.66, 0.90, 0.16, 0.42, 0.62):
            for fy in (0.45, 0.30, 0.62, 0.78, 0.18, 0.55):
                client.mouse_drag(
                    {"ui_id": "rom2d.curve_canvas"},
                    source_pos=(int(cw * fx), int(ch * fy)),
                    dx=0,
                    dy=-40,
                    steps=8,
                )
                client.process_events(rounds=3)
                if _read_table(mcp, "boost_target") != orig_boost:
                    curve_edited = True
                    break
            if curve_edited:
                break
        assert curve_edited, "2D curve point drag did not modify any boost_target cell"

        # Toggle 2D live crosshair button.
        live_before = bool(client.get_widget_info({"ui_id": "rom2d.live_btn"}).get("checked"))
        client.click({"ui_id": "rom2d.live_btn"})
        client.process_events(rounds=2)
        assert bool(client.get_widget_info({"ui_id": "rom2d.live_btn"}).get("checked")) is (
            not live_before
        )
        client.click({"ui_id": "rom2d.live_btn"})
        client.process_events(rounds=2)
        assert (
            bool(client.get_widget_info({"ui_id": "rom2d.live_btn"}).get("checked")) is live_before
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_table_ops_selection_copy_paste_csv_units_and_view_modes(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    stock_path = tmp_path / "stock.bin"
    cmp_path = tmp_path / "compare.bin"
    csv_path = tmp_path / "fuel_main.csv"
    stock_path.write_bytes(build_synthetic_rom_image())
    cmp_path.write_bytes(_build_modified_rom(rev_limit=7200, fuel_0_0_raw=1300))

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
            stock_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        _open_file_via_menu(session, "menu.rom.compare", cmp_path)
        _ensure_rom_tree_visible(client)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Primary Fuel Map",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom3d.table_canvas"})
        fuel_card_id = _find_card_id(client, "Primary Fuel Map")

        # Seed corners via MCP so interpolation outcomes are deterministic.
        rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": "fuel_main",
                    "op": "set_cells",
                    "expected_revision": rev,
                    "rationale": "Seed corners for H/V/B/O tests",
                    "updates": [
                        {"row": 0, "col": 0, "value": 15.0},
                        {"row": 0, "col": 3, "value": 12.0},
                        {"row": 3, "col": 0, "value": 12.0},
                        {"row": 3, "col": 3, "value": 9.0},
                    ],
                },
            )
        )

        # Horizontal interpolation (H) on row 0 uses X breakpoints (1000, 2500, 4000, 6000):
        # [15.0, ?, ?, 12.0] -> [15.0, 14.10, 13.20, 12.0].
        tbl_loc = {"ui_id": "rom3d.table_canvas"}
        client.click(tbl_loc)
        for _ in range(4):
            client.key_press("up", locator=tbl_loc)
            client.key_press("left", locator=tbl_loc)
        for _ in range(3):
            client.key_press("right", modifiers=["shift"], locator=tbl_loc)
        client.key_press("h", locator=tbl_loc)
        _wait_table_cell(
            mcp, "fuel_main", 14.1, row=0, col=1, tol=0.05, description="H-interp (0,1)"
        )
        _wait_table_cell(
            mcp, "fuel_main", 13.2, row=0, col=2, tol=0.05, description="H-interp (0,2)"
        )

        # Vertical interpolation (V) on col 0 uses Y breakpoints (10, 35, 70, 100):
        # [15.0, ?, ?, 12.0] -> [15.0, 14.17, 13.00, 12.0].
        client.key_press("left", locator=tbl_loc)
        for _ in range(4):
            client.key_press("up", locator=tbl_loc)
            client.key_press("left", locator=tbl_loc)
        for _ in range(3):
            client.key_press("down", modifiers=["shift"], locator=tbl_loc)
        client.key_press("v", locator=tbl_loc)
        _wait_table_cell(
            mcp, "fuel_main", 14.17, row=1, col=0, tol=0.05, description="V-interp (1,0)"
        )
        _wait_table_cell(
            mcp, "fuel_main", 13.0, row=2, col=0, tol=0.05, description="V-interp (2,0)"
        )

        # 2D bilinear interpolation (B) and smoothing (O) on full 4x4 selection.
        client.key_press("a", modifiers=["ctrl"], locator=tbl_loc)
        client.key_press("b", locator=tbl_loc)
        _wait_table_cell(
            mcp, "fuel_main", 13.27, row=1, col=1, tol=0.1, description="B-interp (1,1)"
        )
        client.key_press("o", locator=tbl_loc)
        client.process_events(rounds=3)
        smoothed = _read_table(mcp, "fuel_main")
        assert all(math.isfinite(v) for row in smoothed for v in row)

        # Ctrl+C / Ctrl+V TSV copy-paste from row 0 cols 0..1 to row 2 cols 0..1.
        client.key_press("up", locator=tbl_loc)
        for _ in range(4):
            client.key_press("up", locator=tbl_loc)
            client.key_press("left", locator=tbl_loc)
        client.key_press("right", modifiers=["shift"], locator=tbl_loc)
        copied_a = _read_table(mcp, "fuel_main")[0][0]
        copied_b = _read_table(mcp, "fuel_main")[0][1]
        client.key_press("c", modifiers=["ctrl"], locator=tbl_loc)
        client.key_press("left", locator=tbl_loc)
        client.key_press("down", locator=tbl_loc)
        client.key_press("down", locator=tbl_loc)
        client.key_press("v", modifiers=["ctrl"], locator=tbl_loc)
        _wait_table_cell(mcp, "fuel_main", copied_a, row=2, col=0, description="TSV paste (2,0)")
        _wait_table_cell(mcp, "fuel_main", copied_b, row=2, col=1, description="TSV paste (2,1)")

        # Revert selection (U) across full 4x4 back to stock (14.7 at [0][0]).
        client.key_press("a", modifiers=["ctrl"], locator=tbl_loc)
        client.key_press("u", locator=tbl_loc)
        _wait_table_cell(mcp, "fuel_main", 14.7, row=0, col=0, tol=0.01, description="U revert")

        # Export Table CSV via table context menu.
        client.right_click(tbl_loc, async_dispatch=True)
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="table canvas context menu open",
        )
        client.trigger_action(text="Export Table CSV...", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=csv_path, accept=True)
        client.wait_for_no_modal()
        _wait_until(lambda: csv_path.is_file() and csv_path.stat().st_size > 10, description="CSV")
        csv_text = csv_path.read_text(encoding="utf-8")
        assert "14.7" in csv_text

        # Switch table and axis units via RomUnitBtn.
        unit_btn_loc = {"within": {"ui_id": f"card.{fuel_card_id}"}, "object_name": "RomUnitBtn"}
        assert str(client.get_widget_info(unit_btn_loc).get("text", "")) == "AFR"
        client.click(unit_btn_loc, async_dispatch=True)
        client.wait_for_state(lambda s: s.get("active_popup") is not None)
        client.trigger_action(text="Raw (unscaled)")
        _wait_until(
            lambda: str(client.get_widget_info(unit_btn_loc).get("text", "")).lower() == "raw",
            description="unit button switched to raw",
        )
        client.click(unit_btn_loc, async_dispatch=True)
        client.wait_for_state(lambda s: s.get("active_popup") is not None)
        client.trigger_action(text="AFR")
        _wait_until(
            lambda: str(client.get_widget_info(unit_btn_loc).get("text", "")) == "AFR",
            description="unit button restored to AFR",
        )

        # Switch compare view modes and check cmp_pill label.
        for menu_id, expected_pill in (
            ("menu.rom.view.compare", "CMP"),
            ("menu.rom.view.delta", "DELTA"),
            ("menu.rom.view.pct_diff", "%DIFF"),
        ):
            client.trigger_action(ui_id=menu_id)
            client.wait_for(
                {
                    "within": {"ui_id": f"card.{fuel_card_id}"},
                    "class_name": "QLabel",
                    "text": expected_pill,
                }
            )
        client.trigger_action(ui_id="menu.rom.view.current")
        client.wait_gone(
            {
                "within": {"ui_id": f"card.{fuel_card_id}"},
                "class_name": "QLabel",
                "text": "%DIFF",
            }
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_tree_advanced_multi_rom_pin_and_mirror_resync(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    def_path = tmp_path / "userlevel_defs.json"
    def_path.write_text(json.dumps(_build_userlevel_json_pack()), encoding="utf-8")

    rom_a_path = tmp_path / "rom_a.bin"
    rom_b_path = tmp_path / "rom_b.bin"
    rom_mismatch_path = tmp_path / "rom_mismatch.bin"
    rom_saved_path = tmp_path / "rom_resynced.bin"
    rom_a_path.write_bytes(build_synthetic_rom_image())
    rom_b_path.write_bytes(_build_modified_rom(rev_limit=7200))
    rom_mismatch_path.write_bytes(_build_modified_rom(mismatch_fuel_mirror=True))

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
        # Load custom JSON def with userlevel 1 and userlevel 4 tables.
        _open_file_via_menu(
            session,
            "menu.rom.load_defs",
            def_path,
            toast_substring=def_path.name,
        )
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_a_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        _ensure_rom_tree_visible(client)

        # User level filter L1 hides level-4 table; L5 shows it again.
        client.select_combo({"ui_id": "dock.rom_tree.user_level"}, data=1)
        client.process_events(rounds=3)
        with pytest.raises(BridgeError):
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains="Advanced Fuel Trim",
                click=False,
            )
        client.select_combo({"ui_id": "dock.rom_tree.user_level"}, data=5)
        client.process_events(rounds=3)
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Advanced Fuel Trim",
            click=False,
        )

        # Open a second ROM simultaneously and switch via rom_selector.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_b_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        sel_info = client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})
        assert sel_info["count"] == 2
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=0)
        _wait_table_cell(mcp, "rev_limit", 6800.0, tol=1.0, description="switched to rom_a")

        # Compare Against Open ROM...
        client.trigger_action(ui_id="menu.rom.compare_open", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.dialog_action("accept")
        client.wait_for_no_modal()
        _wait_until(
            lambda: (
                "compare:"
                in str(
                    client.get_widget_info(
                        {"ui_id": "dock.rom_tree.info_label", "visible_only": False}
                    ).get("text", "")
                ).lower()
            ),
            description="Compare Against Open ROM active",
        )

        # Tree context menu: filter so Rev Limit sits predictably as child row 1 under Limiters.
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "Rev Limit")
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Rev Limit",
            click=True,
            expand=True,
        )

        def _open_rev_tree_menu() -> None:
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains="Rev Limit",
                right_click=True,
                expand=True,
                async_dispatch=True,
            )
            client.wait_for_state(
                lambda s: s.get("active_popup") is not None,
                timeout=5.0,
                description="Rev Limit context menu opened",
            )

        _open_rev_tree_menu()
        client.trigger_action(text=f"Copy Address (0x{REV_LIMIT_ADDR:06X})")
        client.wait_for_state(lambda s: s.get("active_popup") is None)

        _open_rev_tree_menu()
        # Trigger the single open-ROM entry inside "Copy Table From Open ROM" submenu.
        popup_matches = client.query({"class_name": "QMenu", "scope": "popup"}, limit=1)
        assert popup_matches.get("matches")
        client.trigger_action(text=f"{SYNTH_ROM_ID} \u00b7 {rom_b_path.name}")
        _wait_table_cell(
            mcp,
            "rev_limit",
            7200.0,
            tol=1.0,
            description="Copy Table From Open ROM copied 7200",
        )

        _open_rev_tree_menu()
        client.trigger_action(text="Revert Table to Stock")
        _wait_table_cell(mcp, "rev_limit", 6800.0, tol=1.0, description="tree revert restored 6800")
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "")

        # Pin rom_tree dock.
        client.click({"ui_id": "dock.panel.left.pin"})
        pinned_state = client.wait_for_state(
            lambda s: bool(s["dock_states"]["rom_tree"]["pinned"]),
            description="rom_tree dock pinned",
        )
        assert pinned_state["dock_states"]["rom_tree"]["pinned"] is True
        client.click({"ui_id": "dock.panel.left.pin"})
        client.wait_for_state(
            lambda s: not bool(s["dock_states"]["rom_tree"]["pinned"]),
            description="rom_tree dock unpinned",
        )

        # Close one ROM via dock.rom_tree.close_rom_btn.
        client.click({"ui_id": "dock.rom_tree.close_rom_btn"})
        _wait_until(
            lambda: client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 1,
            description="one ROM closed via close_rom_btn",
        )

        # Plugin-managed ECU pack definition is now dynamically attached as read-only;
        # removing user row 0 restores the plugin default definition for the mirror parity test.
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_defs.add_default_btn"})["enabled"] is False
        )
        client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=0, click=True)
        client.click({"ui_id": "dialog.rom_defs.remove_btn"})
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # Load ROM with intentional mirror byte mismatch -> Inspect in ROM Info -> Resync.
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_mismatch_path, accept=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Inspect in ROM Info...")
        client.wait_for_modal(ui_id="dialog.rom_info")

        status_before = str(
            client.get_widget_info({"ui_id": "dialog.rom_info.mirror_status"}).get("text", "")
        )
        assert "differ" in status_before.lower() or "warning" in status_before.lower()
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_info.resync_mirrors_btn"}).get("enabled")
            is True
        )

        client.click({"ui_id": "dialog.rom_info.resync_mirrors_btn"})
        _wait_until(
            lambda: (
                "match primary"
                in str(
                    client.get_widget_info({"ui_id": "dialog.rom_info.mirror_status"}).get(
                        "text", ""
                    )
                ).lower()
            ),
            description="mirror parity restored after resync_mirrors_btn",
        )
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_info.resync_mirrors_btn"}).get("enabled")
            is False
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _open_file_via_menu(
            session,
            "menu.rom.export",
            rom_saved_path,
            toast_substring="Exported verified ROM",
        )
        exported = rom_saved_path.read_bytes()
        assert (
            exported[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 32]
            == exported[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 32]
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_definition_manager_sharded_dir_zip_inheritance_priority_and_invalid_xml(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    shard_rom_id = "E2E_SHARD_8K"
    inh_rom_id = "E2E_INH_8K"
    shard_rom_path = tmp_path / "shard_8k.bin"
    inh_rom_path = tmp_path / "inh_8k.bin"
    shard_rom_path.write_bytes(_build_custom_id_rom(shard_rom_id))
    inh_rom_path.write_bytes(_build_custom_id_rom(inh_rom_id))

    # Build sharded-v1 directory pack.
    sharded_dir = tmp_path / "sharded_dir"
    sharded_dir.mkdir()
    index_doc = {
        "schema_version": 1,
        "pack_format": "sharded-v1",
        "shards": [{"file": "shard_a.json", "roms": [shard_rom_id]}],
    }
    dir_shard = _build_single_table_json_pack(
        shard_rom_id,
        table_id="shard_dir_boost",
        table_name="Shard Dir Boost",
    )
    (sharded_dir / "index.json").write_text(json.dumps(index_doc), encoding="utf-8")
    (sharded_dir / "shard_a.json").write_text(json.dumps(dir_shard), encoding="utf-8")

    # Build sharded-v1 ZIP pack matching same ROM ID with a different table name.
    zip_path = tmp_path / "sharded_pack.zip"
    zip_shard = _build_single_table_json_pack(
        shard_rom_id,
        table_id="shard_zip_boost",
        table_name="Shard Zip Boost",
    )
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.json", json.dumps(index_doc))
        zf.writestr("shard_a.json", json.dumps(zip_shard))

    # Cross-file RomRaider XML inheritance pair.
    base_xml = tmp_path / "base_defs.xml"
    base_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<roms>\n"
        "  <rom>\n"
        "    <romid>\n"
        "      <xmlid>E2E_BASE_DEF</xmlid>\n"
        "      <internalidaddress>10</internalidaddress>\n"
        "      <internalidstring>E2E_BASE_DEF</internalidstring>\n"
        "      <make>Nulz</make>\n"
        "      <endian>big</endian>\n"
        f"      <filesize>{SYNTH_ROM_SIZE}</filesize>\n"
        "    </romid>\n"
        '    <table name="Base Limit" category="Limiters" type="1D" '
        f'storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" '
        'endian="big" sizex="1" sizey="1">\n'
        '      <scaling units="RPM" expression="x" to_byte="x" format="0" />\n'
        "    </table>\n"
        "  </rom>\n"
        "</roms>\n",
        encoding="utf-8",
    )
    child_xml = tmp_path / "child_defs.xml"
    child_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<roms>\n"
        '  <rom base="E2E_BASE_DEF">\n'
        "    <romid>\n"
        f"      <xmlid>{inh_rom_id}</xmlid>\n"
        "      <internalidaddress>10</internalidaddress>\n"
        f"      <internalidstring>{inh_rom_id}</internalidstring>\n"
        f"      <ecuid>{inh_rom_id}</ecuid>\n"
        f"      <filesize>{SYNTH_ROM_SIZE}</filesize>\n"
        "    </romid>\n"
        '    <table name="Child Boost" category="Boost" type="2D" '
        f'storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" '
        'endian="big" sizex="4">\n'
        '      <scaling units="kPa" expression="x*0.1" to_byte="x*10" format="0.0" />\n'
        "    </table>\n"
        "  </rom>\n"
        "</roms>\n",
        encoding="utf-8",
    )

    broken_xml = tmp_path / "broken.xml"
    broken_xml.write_text("<roms><unclosed", encoding="utf-8")
    dtd_xml = tmp_path / "dtd_attack.xml"
    dtd_xml.write_text('<!DOCTYPE roms [<!ENTITY xxe "bad">]><roms/>', encoding="utf-8")

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Open Definition Manager, add invalid XML & DTD XML -> error summary without crash.
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")

        for bad_file in (broken_xml, dtd_xml):
            client.click({"ui_id": "dialog.rom_defs.add_file_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=bad_file, accept=True)
            client.wait_for_modal(ui_id="dialog.rom_defs")

        err_summary = str(
            client.get_widget_info({"ui_id": "dialog.rom_defs.summary"}).get("text", "")
        )
        assert "2 source error(s)" in err_summary

        # Toggle enable/disable checkbox on first error row via Space key.
        client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=0, column=0, click=True)
        client.key_press("space", locator={"ui_id": "dialog.rom_defs.table"})
        _wait_until(
            lambda: (
                "1 source error(s)"
                in str(client.get_widget_info({"ui_id": "dialog.rom_defs.summary"}).get("text", ""))
            ),
            description="disabling broken XML row drops error count to 1",
        )

        # Remove both bad rows.
        for _ in range(2):
            client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=0, click=True)
            client.click({"ui_id": "dialog.rom_defs.remove_btn"})
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.table"})["count"] == 0

        # Add sharded directory, sharded zip, base XML, and child XML.
        client.click({"ui_id": "dialog.rom_defs.add_folder_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=sharded_dir, accept=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")

        for good_file in (zip_path, base_xml, child_xml):
            client.click({"ui_id": "dialog.rom_defs.add_file_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=good_file, accept=True)
            client.wait_for_modal(ui_id="dialog.rom_defs")

        assert client.get_widget_info({"ui_id": "dialog.rom_defs.table"})["count"] == 4
        # Move sharded_pack.zip (row 1) above sharded_dir (row 0) so ZIP wins priority.
        client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=1, click=True)
        client.click({"ui_id": "dialog.rom_defs.move_up_btn"})
        ok_summary = str(
            client.get_widget_info({"ui_id": "dialog.rom_defs.summary"}).get("text", "")
        )
        assert "error" not in ok_summary.lower()
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # Verify sharded ZIP won priority.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            shard_rom_path,
            toast_substring=f"Loaded ROM {shard_rom_id}",
        )
        tables_zip = {
            str(t["name"]) for t in _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        }
        assert "Shard Zip Boost" in tables_zip

        # Re-open Definition Manager and move sharded_dir (row 1) above zip (row 0).
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=0, click=True)
        client.click({"ui_id": "dialog.rom_defs.move_down_btn"})
        client.dialog_action("accept")
        client.wait_for_no_modal()

        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.close_rom_btn"})
        _open_file_via_menu(
            session,
            "menu.rom.open",
            shard_rom_path,
            toast_substring=f"Loaded ROM {shard_rom_id}",
        )
        tables_dir = {
            str(t["name"]) for t in _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        }
        assert "Shard Dir Boost" in tables_dir

        # Verify cross-file RomRaider XML inheritance resolves both base and child tables.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            inh_rom_path,
            toast_substring=f"Loaded ROM {inh_rom_id}",
        )
        tables_inh = {
            str(t["name"]) for t in _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        }
        assert {"Base Limit", "Child Boost"} <= tables_inh
    finally:
        _dismiss_active_modal_if_any(session)
