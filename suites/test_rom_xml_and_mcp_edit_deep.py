"""Deep E2E tests for multi-level RomRaider XML inheritance and MCP ROM editing."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.rom_fixture import (
    BOOST_TARGET_ADDR,
    FEATURE_FLAGS_ADDR,
    FUEL_MAIN_ADDR,
    LAUNCH_ENABLE_ADDR,
    REV_LIMIT_ADDR,
    RPM_AXIS_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    SYNTH_ROM_ID_ADDR,
    SYNTH_ROM_SIZE,
    THROTTLE_AXIS_ADDR,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites.test_coverage_gaps_deep import _dismiss_active_modal_if_any
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_tool_payload

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DEFS_JSON = (
    REPO_ROOT
    / "lab"
    / "plugins"
    / "nulz_e2e_ecu_pack"
    / "nulz_e2e_ecu_pack"
    / "fixtures"
    / "rom-defs.json"
)


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP tool error, got {result!r}"
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return json.dumps(result)


# ---------------------------------------------------------------------------
# 1. RomRaider XML multi-level inheritance & merge
# ---------------------------------------------------------------------------


def _build_rom_with_custom_id(rom_id: str) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    id_bytes = rom_id.encode("ascii")
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + 16] = b"\xff" * 16
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(id_bytes)] = id_bytes
    buf[LAUNCH_ENABLE_ADDR] = 0x02
    buf[FEATURE_FLAGS_ADDR] = 0x05
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")
    return bytes(buf)


def _write_multilevel_romraider_pack(defs_dir: Path, child_rom_id: str) -> None:
    defs_dir.mkdir(parents=True, exist_ok=True)
    (defs_dir / "00_grandparent.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="raw16_be" storagetype="uint16" endian="big" expression="x" to_byte="x" format="0" />
  <scalingbase name="afr_base" base="raw16_be" units="AFR" toexpr="x*0.01" frexpr="x*100" format="0.00" fineincrement="0.05" coarseincrement="0.5" />
  <scalingbase name="kpa_base" base="raw16_be" units="kPa" toexpr="x*0.1" to_raw="x*10" format="0.0" />
  <rom>
    <romid><xmlid>E2E_MERGE_GP</xmlid><make>Nulz</make><endian>big</endian><filesize>{SYNTH_ROM_SIZE}</filesize></romid>
    <table name="GP Scalar Limit" category="Limiters" type="1D" storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" endian="big" sizex="1" sizey="1">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
    <table name="Merged Fuel Map" category="Base Fuel" type="3D" storageaddress="0x{FUEL_MAIN_ADDR:04X}" storagetype="uint16" endian="big" sizex="4" sizey="4">
      <scaling units="raw" expression="x" to_byte="x" format="0" />
      <table name="Engine RPM" type="X Axis" storageaddress="0x{RPM_AXIS_ADDR:04X}" storagetype="uint16" sizex="4">
        <scaling units="RPM" expression="x" to_byte="x" format="0" />
      </table>
      <table name="Throttle" type="Y Axis" storageaddress="0x{THROTTLE_AXIS_ADDR:04X}" storagetype="uint16" sizey="4">
        <scaling units="%" expression="x*0.1" to_byte="x*10" format="0.0" />
      </table>
    </table>
    <table name="Dual Bank Trim" category="Fueling" type="1D" storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" sizex="1">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
    <table name="Dual Bank Trim" category="Fueling" type="1D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizex="1">
      <scaling units="raw" expression="x" to_byte="x" format="0" />
    </table>
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    (defs_dir / "01_parent.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom base="E2E_MERGE_GP">
    <romid><xmlid>E2E_MERGE_PARENT</xmlid></romid>
    <table name="Merged Fuel Map" category="Fueling">
      <description>Parent refined fuel table</description>
      <scaling base="afr_base" />
    </table>
    <table name="Merged Boost Curve" category="Boost" type="2D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizey="2">
      <scaling base="kpa_base" />
      <table name="Static RPM" type="Static Y Axis" sizey="2"><data>1000</data><data>2000</data></table>
    </table>
    <table name="Merged Launch Switch" category="Switches" type="Switch" storageaddress="0x{LAUNCH_ENABLE_ADDR:04X}" storagetype="uint8">
      <state name="Off" data="00" /><state name="On" data="01" />
    </table>
    <table name="Merged Feature Bits" category="Switches" type="BitwiseSwitch" storageaddress="0x{FEATURE_FLAGS_ADDR:04X}" storagetype="uint8">
      <bit name="FlagA" position="0" /><bit name="FlagB" position="1" />
    </table>
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    # Child declares <offset>0x0100</offset> (subtracted from child-declared addresses).
    (defs_dir / "02_child.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom base="E2E_MERGE_PARENT">
    <romid>
      <xmlid>{child_rom_id}</xmlid>
      <internalidaddress>0x{SYNTH_ROM_ID_ADDR + 0x0100:04X}</internalidaddress>
      <internalidstring>{child_rom_id}</internalidstring>
      <ecuid>{child_rom_id}</ecuid>
      <offset>0x0100</offset>
      <filesize>{SYNTH_ROM_SIZE}</filesize>
    </romid>
    <table name="Merged Fuel Map" storageaddress="0x0400">
      <scaling units="Lambda" expression="x/1470.0" to_byte="x*1470.0" format="0.000" />
      <table name="Engine RPM" type="X Axis">
        <scaling units="RPM" expression="x" to_byte="x" format="0" fineincrement="25" />
      </table>
    </table>
    <table name="Merged Boost Curve" storageaddress="0x{BOOST_TARGET_ADDR + 0x0100:04X}" sizey="4">
      <table name="Engine RPM" type="Y Axis" storageaddress="0x{RPM_AXIS_ADDR + 0x0100:04X}" storagetype="uint16" sizey="4">
        <scaling units="RPM" expression="x" to_byte="x" format="0" />
      </table>
    </table>
    <table name="Merged Launch Switch">
      <state name="On" data="02" /><state name="Race" data="03" />
    </table>
    <table name="Merged Feature Bits">
      <bit name="LaunchBit" position="0" /><bit name="FlatFootBit" position="2" />
    </table>
    <table name="Dual Bank Trim" storageaddress="0x{REV_LIMIT_ADDR + 0x0100:04X}" />
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    # Unknown base in same folder verifies per-ROM error isolation during multi-file load.
    (defs_dir / "03_isolated_unknown_base.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<roms><rom base="MISSING_BASE_XYZ"><romid><xmlid>ORPHAN</xmlid></romid></rom></roms>\n',
        encoding="utf-8",
    )


def test_romraider_xml_multilevel_inheritance_scaling_axes_and_edit_export(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify multi-file RomRaider inheritance, scalingbase, axis/switch/bit merge, and export."""
    child_rom_id = "E2E_MERGE_CHILD"
    defs_dir = tmp_path / "romraider_merge_defs"
    _write_multilevel_romraider_pack(defs_dir, child_rom_id)
    cyclic_xml = tmp_path / "cyclic_rom.xml"
    cyclic_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<roms>\n'
        '  <rom base="CYCLE_B"><romid><xmlid>CYCLE_A</xmlid></romid></rom>\n'
        '  <rom base="CYCLE_A"><romid><xmlid>CYCLE_B</xmlid></romid></rom>\n'
        "</roms>\n",
        encoding="utf-8",
    )

    rom_path = tmp_path / "merged_child_8k.bin"
    rom_path.write_bytes(_build_rom_with_custom_id(child_rom_id))
    export_path = tmp_path / "merged_child_exported.bin"

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Cyclic inheritance safety error is rejected cleanly by load_defs.
        cyc_err = _tool_error_text(
            mcp.call_tool("open_rom_session", {"action": "load_defs", "path": str(cyclic_xml)})
        ).lower()
        assert "cyclic" in cyc_err

        # Load multi-file folder through Definition Manager UI dialog.
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        client.click({"ui_id": "dialog.rom_defs.add_folder_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=defs_dir, accept=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.table"})["count"] == 1
        client.dialog_action("accept")
        client.wait_for_no_modal()

        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(
                f"Loaded ROM {child_rom_id}" in str(t.get("text", "")) for t in s.get("toasts", ())
            ),
            timeout=12.0,
            description="toast confirming merged child ROM loaded",
        )

        tables_list = _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        by_name: dict[str, list[dict[str, Any]]] = {}
        for tbl in tables_list:
            by_name.setdefault(str(tbl["name"]), []).append(tbl)
        assert {
            "GP Scalar Limit",
            "Merged Fuel Map",
            "Merged Boost Curve",
            "Merged Launch Switch",
            "Merged Feature Bits",
        } <= set(by_name)
        assert len(by_name.get("Dual Bank Trim", [])) == 2

        fuel_id = str(by_name["Merged Fuel Map"][0]["id"])
        fuel_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": fuel_id}))
        assert fuel_data["table"]["category"] == "Fueling"
        assert fuel_data["table"]["unit"] == "AFR"
        assert fuel_data["table"]["description"] == "Parent refined fuel table"
        assert fuel_data["table"]["address"] == "0x300"
        assert fuel_data["table"]["rows"] == 4 and fuel_data["table"]["cols"] == 4
        assert math.isclose(float(fuel_data["values"][0][0]), 14.70, abs_tol=1e-2)

        # Boost curve axis was promoted from static 2-element to dynamic 4-element ROM axis.
        boost_id = str(by_name["Merged Boost Curve"][0]["id"])
        boost_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": boost_id}))
        ax_key = "y" if boost_data["y_axis"]["values"] else "x"
        assert [round(float(v)) for v in boost_data[f"{ax_key}_axis"]["values"]] == [
            1000,
            2500,
            4000,
            6000,
        ]
        _edit_rom(mcp, boost_id, "edit_axis", axis=ax_key, updates=[{"index": 0, "value": 1100}])

        sw_id = str(by_name["Merged Launch Switch"][0]["id"])
        sw_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": sw_id}))
        assert sw_data["state"] == "On"
        assert sw_data["available_states"] == ["Off", "On", "Race"]

        bit_id = str(by_name["Merged Feature Bits"][0]["id"])
        bit_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": bit_id}))
        assert bit_data["bits"] == {"LaunchBit": True, "FlagB": False, "FlatFootBit": True}

        _edit_rom(mcp, fuel_id, "set_cells", updates=[{"row": 0, "col": 0, "value": 12.34}])
        _edit_rom(mcp, sw_id, "set_switch", state_name="Race")
        _edit_rom(mcp, bit_id, "set_bitwise", bit_name="FlagB", enabled=True)

        export_res = _parse_tool_payload(
            mcp.call_tool(
                "export_rom_bin",
                {
                    "output_path": str(export_path),
                    "recalculate_checksums": False,
                    "overwrite": True,
                    "rationale": "Export merged RomRaider child ROM",
                },
            )
        )
        assert export_res["exported"] is True
        exported = export_path.read_bytes()
        assert struct.unpack_from(">H", exported, 0x0300)[0] == 1234
        assert struct.unpack_from(">H", exported, RPM_AXIS_ADDR)[0] == 1100
        assert exported[LAUNCH_ENABLE_ADDR] == 0x03
        assert exported[FEATURE_FLAGS_ADDR] == 0x07
    finally:
        _dismiss_active_modal_if_any(session)


# ---------------------------------------------------------------------------
# 2. Exhaustive MCP edit_rom_cells operations & error guards
# ---------------------------------------------------------------------------


def _rom_rev(mcp: McpHttpClient) -> int:
    return int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])


def _read_vals(mcp: McpHttpClient, table_id: str) -> list[list[float]]:
    tbl = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": table_id}))
    return [[float(v) for v in row] for row in tbl["values"]]


def _edit_rom(
    mcp: McpHttpClient,
    table_id: str,
    op: str,
    *,
    rationale: str = "E2E ROM edit",
    **kwargs: Any,
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "table_id": table_id,
        "op": op,
        "expected_revision": _rom_rev(mcp),
        "rationale": rationale,
        **kwargs,
    }
    return _parse_tool_payload(mcp.call_tool("edit_rom_cells", args))


def test_mcp_edit_rom_cells_all_operations_and_error_guards(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Exercise all 14 edit_rom_cells ops, dry_run, history, and every validation guard."""
    rom_path = tmp_path / "edit_ops_8k.bin"
    rom_path.write_bytes(build_synthetic_rom_image())

    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    # Guard 0: No ROM loaded yet.
    no_rom_args = {
        "table_id": "fuel_main",
        "op": "fill",
        "expected_revision": 0,
        "rationale": "No ROM guard",
        "cells": [[0, 0]],
        "value": 14.0,
    }
    assert "no rom" in _tool_error_text(mcp.call_tool("edit_rom_cells", no_rom_args)).lower()

    open_args = {"action": "open", "path": str(rom_path), "defs_path": str(_ECU_PACK_DEFS_JSON)}
    assert _parse_tool_payload(mcp.call_tool("open_rom_session", open_args))["rom_id"] == (
        SYNTH_ROM_ID
    )

    # 1. dry_run=True preview leaves revision and values untouched.
    rev0, before_00 = _rom_rev(mcp), _read_vals(mcp, "fuel_main")[0][0]
    dry = _edit_rom(
        mcp, "fuel_main", "set_cells", dry_run=True, updates=[{"row": 0, "col": 0, "value": 11.5}]
    )
    assert dry["dry_run"] is True and dry["applied"] is False and dry["target_cells"] == 1
    assert _rom_rev(mcp) == rev0 and math.isclose(
        _read_vals(mcp, "fuel_main")[0][0], before_00, abs_tol=1e-4
    )

    # 2. set_cells on 3D, 2D, and 1D scalar tables.
    corners = [
        {"row": r, "col": c, "value": v}
        for r, c, v in ((0, 0, 10.0), (0, 3, 16.0), (3, 0, 12.0), (3, 3, 18.0))
    ]
    res_set = _edit_rom(mcp, "fuel_main", "set_cells", updates=corners)
    assert res_set["applied"] is True and res_set["in_memory_only"] is True
    _edit_rom(mcp, "boost_target", "set_cells", updates=[{"row": 0, "col": 2, "value": 195.0}])
    assert math.isclose(_read_vals(mcp, "boost_target")[0][2], 195.0, abs_tol=0.1)
    _edit_rom(mcp, "rev_limit", "set_cells", updates=[{"row": 0, "col": 0, "value": 7400}])
    assert math.isclose(_read_vals(mcp, "rev_limit")[0][0], 7400.0, abs_tol=0.5)

    # 3. fill, 4. nudge (fine & coarse), 5. pclink_math.
    _edit_rom(mcp, "fuel_main", "fill", cells=[[1, 0], [1, 1], [1, 2], [1, 3]], value=13.0)
    assert all(math.isclose(v, 13.0, abs_tol=1e-2) for v in _read_vals(mcp, "fuel_main")[1])
    _edit_rom(mcp, "fuel_main", "nudge", cells=[[1, 0], [1, 1]], steps=2, coarse=False)
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 13.2, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "nudge", cells=[[1, 0]], steps=-1, coarse=True)
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 12.7, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "pclink_math", cells=[[1, 0]], expression="+0.3")
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 13.0, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "pclink_math", cells=[[1, 0]], expression="-10%r")
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 11.7, abs_tol=0.05)

    # 6. Spatial ops: interpolate_h/v/2d, extrapolate_h/v, smooth.
    _edit_rom(mcp, "fuel_main", "interpolate_h", cells=[[0, 0], [0, 1], [0, 2], [0, 3]])
    row0 = _read_vals(mcp, "fuel_main")[0]
    assert row0[0] < row0[1] < row0[2] < row0[3]
    _edit_rom(mcp, "fuel_main", "interpolate_v", cells=[[0, 0], [1, 0], [2, 0], [3, 0]])
    col0 = [r[0] for r in _read_vals(mcp, "fuel_main")]
    assert col0[0] < col0[1] < col0[2] < col0[3]
    all_4x4 = [[r, c] for r in range(4) for c in range(4)]
    _edit_rom(mcp, "fuel_main", "interpolate_2d", cells=all_4x4)
    g2d = _read_vals(mcp, "fuel_main")
    assert g2d[0][0] < g2d[1][1] < g2d[2][2] < g2d[3][3]
    _edit_rom(mcp, "fuel_main", "extrapolate_h", cells=[[2, 0], [2, 1], [2, 2], [2, 3]])
    _edit_rom(mcp, "fuel_main", "extrapolate_v", cells=[[0, 2], [1, 2], [2, 2], [3, 2]])
    _edit_rom(mcp, "fuel_main", "set_cells", updates=[{"row": 1, "col": 1, "value": 25.0}])
    _edit_rom(mcp, "fuel_main", "smooth", cells=all_4x4)
    assert _read_vals(mcp, "fuel_main")[1][1] < 24.0

    # 7. edit_axis (x, y) + interpolate_axis (x).
    ax_upd = [{"index": 0, "value": 1200}, {"index": 3, "value": 7200}]
    _edit_rom(mcp, "fuel_main", "edit_axis", axis="x", updates=ax_upd)
    _edit_rom(mcp, "fuel_main", "interpolate_axis", axis="x", indices=[0, 1, 2, 3])
    _edit_rom(mcp, "fuel_main", "edit_axis", axis="y", updates=[{"index": 0, "value": 15.0}])
    fuel_ax = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
    assert [round(float(v)) for v in fuel_ax["x_axis"]["values"]] == [1200, 3200, 5200, 7200]
    assert math.isclose(float(fuel_ax["y_axis"]["values"][0]), 15.0, abs_tol=0.1)

    # 8. set_switch, set_bitwise + 9. undo / redo / revert_all.
    _edit_rom(mcp, "launch_enable", "set_switch", state_name="Enabled")
    assert (
        _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "launch_enable"}))["state"]
        == "Enabled"
    )
    _edit_rom(mcp, "feature_flags", "set_bitwise", bit_name="AutoBlip", enabled=True)
    bits_r = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "feature_flags"}))
    assert bits_r["bits"] == {"FlatFootShift": True, "AutoBlip": True}
    assert _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "undo"}))["changed"]
    assert not _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "feature_flags"}))[
        "bits"
    ]["AutoBlip"]
    assert _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "redo"}))["changed"]
    rev_all = _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "revert_all"}))
    assert rev_all["total_modified_cells"] == 0

    # 10. Exhaustive negative / validation error guards.
    cur_rev = _rom_rev(mcp)

    def _expect_err(substr: str, **overrides: Any) -> None:
        args: dict[str, Any] = {
            "table_id": "fuel_main",
            "op": "fill",
            "expected_revision": cur_rev,
            "rationale": "guard",
            **overrides,
        }
        err = _tool_error_text(mcp.call_tool("edit_rom_cells", args)).lower()
        assert substr in err, f"Expected {substr!r} in {err!r} for {args!r}"

    u1, c0 = [{"row": 0, "col": 0, "value": 1}], [[0, 0]]
    ff, le = "feature_flags", "launch_enable"
    for sub, kw in (
        ("table_id", {"table_id": ""}),
        ("rationale", {"rationale": ""}),
        ("expected_revision", {"expected_revision": True}),
        ("op must be", {"op": "bogus_op"}),
        ("revision conflict", {"expected_revision": cur_rev + 99, "cells": c0, "value": 14}),
        ("unknown rom table_id", {"table_id": "missing", "cells": c0, "value": 14.0}),
        ("out of bounds", {"op": "set_cells", "updates": [{"row": 9, "col": 0, "value": 12.0}]}),
        ("zero", {"op": "pclink_math", "cells": c0, "expression": "/0"}),
        ("value is required", {"cells": c0}),
        ("axis must be", {"op": "edit_axis", "axis": "z", "updates": [{"index": 0, "value": 1}]}),
        ("out of range", {"op": "edit_axis", "axis": "x", "updates": [{"index": 99, "value": 1}]}),
        ("at least 3", {"op": "interpolate_axis", "axis": "x", "indices": [0, 1]}),
        ("set_switch", {"table_id": le, "op": "set_cells", "updates": u1}),
        ("set_bitwise", {"table_id": ff, "cells": c0, "value": 1}),
        ("unknown switch state", {"table_id": le, "op": "set_switch", "state_name": "X"}),
        ("boolean", {"table_id": ff, "op": "set_bitwise", "bit_name": "AutoBlip", "enabled": 1}),
        (
            "unknown bit",
            {"table_id": ff, "op": "set_bitwise", "bit_name": "NoBit", "enabled": True},
        ),
    ):
        _expect_err(sub, **kw)

    # 11. Read-only scaling (no to_byte inverse) and non-editable static axis guards.
    ro_rom_id = "E2E_RO_GUARD"
    ro_rom_path, ro_xml_path = tmp_path / "ro_guard_8k.bin", tmp_path / "ro_guard.xml"
    ro_rom_path.write_bytes(_build_rom_with_custom_id(ro_rom_id))
    ro_xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms><rom>
  <romid><xmlid>{ro_rom_id}</xmlid><internalidaddress>0x{SYNTH_ROM_ID_ADDR:04X}</internalidaddress>
    <internalidstring>{ro_rom_id}</internalidstring><filesize>{SYNTH_ROM_SIZE}</filesize><endian>big</endian></romid>
  <table name="ReadOnly Table" category="Test" type="2D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizey="4">
    <scaling units="kPa" expression="x*0.1" format="0.0" />
    <table name="Static Axis" type="Static Y Axis" sizey="4"><data>1</data><data>2</data><data>3</data><data>4</data></table>
  </table>
</rom></roms>
""",  # noqa: E501
        encoding="utf-8",
    )
    ro_open = {"action": "open", "path": str(ro_rom_path), "defs_path": str(ro_xml_path)}
    _parse_tool_payload(mcp.call_tool("open_rom_session", ro_open))
    ro_tbl_id = str(_parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"][0]["id"])
    cur_rev = _rom_rev(mcp)
    _expect_err("read-only", table_id=ro_tbl_id, op="set_cells", updates=u1)
    _expect_err(
        "not editable",
        table_id=ro_tbl_id,
        op="edit_axis",
        axis="y",
        updates=[{"index": 0, "value": 5}],
    )


# ---------------------------------------------------------------------------
# 3. Subaru 32-bit Denso Checksum Fix synthesis & exclusion (studio#108)
# ---------------------------------------------------------------------------


def _build_subaru_512k_checksum_fix_rom_and_xml(tmp_path: Path) -> tuple[Path, Path, int, int]:
    """Build a 512 KiB Subaru 32-bit Denso ROM + RomRaider XML using Checksum Fix switch."""
    rom_size = 0x80000
    internal_id = b"A2WC522N"
    internal_id_addr = 0x2004
    table_addr = 0x7FB80
    rev_limit_addr = 0x2200
    region_start, region_end_incl = 0x2000, 0x23FF
    subaru_magic = 0x5AA5A55A

    buf = bytearray(rom_size)
    buf[internal_id_addr : internal_id_addr + len(internal_id)] = internal_id
    struct.pack_into(">H", buf, rev_limit_addr, 6800)

    # Compute valid 32-bit Denso checksum for [region_start..region_end_incl].
    word_sum = 0
    for off in range(region_start, region_end_incl + 1, 4):
        word_sum = (word_sum + struct.unpack_from(">I", buf, off)[0]) & 0xFFFFFFFF
    stored_cs = (subaru_magic - word_sum) & 0xFFFFFFFF

    # 2 descriptor entries (24 bytes): 1 active region + 1 terminator.
    struct.pack_into(">III", buf, table_addr, region_start, region_end_incl, stored_cs)
    struct.pack_into(">III", buf, table_addr + 12, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)

    rom_path = tmp_path / "subaru_512k_csfix.bin"
    rom_path.write_bytes(bytes(buf))

    state_hex = " ".join(["00"] * 24)
    xml_path = tmp_path / "subaru_512k_csfix.xml"
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>SUB32BASE</xmlid>
      <make>Subaru</make>
      <memmodel>SH7055</memmodel>
      <filesize>512kb</filesize>
    </romid>
    <table type="Switch" name="Checksum Fix" category="Checksum Fix" sizey="1">
      <state name="enabled" data="{state_hex}" />
      <state name="disabled" data="{state_hex}" />
    </table>
    <table type="1D" name="Rev Limit" category="Fuel" storagetype="uint16">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
  </rom>
  <rom base="SUB32BASE">
    <romid>
      <xmlid>A2WC522N</xmlid>
      <internalidaddress>0x{internal_id_addr:X}</internalidaddress>
      <internalidstring>A2WC522N</internalidstring>
      <ecuid>A2WC522N</ecuid>
    </romid>
    <table name="Checksum Fix" storageaddress="0x{table_addr:X}" />
    <table name="Rev Limit" storageaddress="0x{rev_limit_addr:X}" />
  </rom>
</roms>
""",
        encoding="utf-8",
    )
    return rom_path, xml_path, table_addr, rev_limit_addr


def test_subaru_32bit_checksum_fix_synthesis_exclusion_and_offsets(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify Subaru Checksum Fix synthesis, Switch exclusion, recalc on export, and offsets."""
    rom_path, xml_path, table_addr, rev_limit_addr = _build_subaru_512k_checksum_fix_rom_and_xml(
        tmp_path
    )
    export_path = tmp_path / "subaru_512k_exported.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_enabled_plugins=("subaru",),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _parse_tool_payload(
            mcp.call_tool(
                "open_rom_session",
                {"action": "open", "path": str(rom_path), "defs_path": str(xml_path)},
            )
        )
        info = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert info["loaded"] is True
        assert info["xmlid"] == "A2WC522N"

        tables_payload = _parse_tool_payload(mcp.call_tool("list_rom_tables"))
        table_names = [str(item["name"]) for item in tables_payload["tables"]]
        assert "Rev Limit" in table_names
        assert "Checksum Fix" not in table_names

        assert info["checksum_provider"]["id"] == "subaru-32bit-denso"
        assert info["checksums"]["all_ok"] is True

        rev_tbl = next(t for t in tables_payload["tables"] if t["name"] == "Rev Limit")
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": str(rev_tbl["id"]),
                    "op": "set_cells",
                    "expected_revision": int(info["revision"]),
                    "rationale": "E2E Subaru 32-bit checksum recalculation test",
                    "updates": [{"row": 0, "col": 0, "value": 7100}],
                },
            )
        )
        _parse_tool_payload(
            mcp.call_tool("export_rom_bin", {"output_path": str(export_path), "overwrite": True})
        )
        exported = export_path.read_bytes()
        assert struct.unpack_from(">H", exported, rev_limit_addr)[0] == 7100
        word_sum = 0
        for off in range(0x2000, 0x2400, 4):
            word_sum = (word_sum + struct.unpack_from(">I", exported, off)[0]) & 0xFFFFFFFF
        stored_cs = struct.unpack_from(">I", exported, table_addr + 8)[0]
        assert ((word_sum + stored_cs) & 0xFFFFFFFF) == 0x5AA5A55A
    finally:
        _dismiss_active_modal_if_any(session)

    if studio_bin is None:
        script = f"""
import json
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.rom import RomSession
from nulz.rom.romraider_xml import parse_romraider_xml

pack = parse_romraider_xml(Path({str(xml_path)!r}).read_text(encoding="utf-8"))
rdef = pack.by_id("A2WC522N")
assert rdef is not None
host = create_plugin_host(include_entry_points=False, enabled_ids=("subaru",))
sess = RomSession(rdef, Path({str(rom_path)!r}).read_bytes(), checksum_registry=host.checksums)
offs = sorted(sess.checksum_offsets())
print(json.dumps({{"min": offs[0], "max": offs[-1], "count": len(offs)}}))
"""
        env = dict(os.environ)
        parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), *parts])
        proc = subprocess.run(
            [str(studio_python), "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
        cs_offs = json.loads(proc.stdout.strip().splitlines()[-1])
        assert cs_offs["min"] == table_addr
        assert cs_offs["max"] == table_addr + 23
        assert cs_offs["count"] == 24
