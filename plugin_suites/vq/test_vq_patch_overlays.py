"""E2E tests for nulz.vq v1.14.0 stock rom-defs and VqRomDefinitionOverlayProvider."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import tomllib
from typing import TYPE_CHECKING, Any

import pytest

from plugin_suites.vq import assert_vq_version_at_least
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import (
    _parse_mcp_json,
    _run_studio_python_json,
)
from plugin_suites.vq.vq_rom_fixture import (
    SH7058_ROM_SIZE,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
    verify_vq_rom_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_VQ_OVERLAY_PROVIDER_ID = "nulz.vq.patch_overlays"
_BASELINE_OVERLAY_LAYOUTS: frozenset[str] = frozenset(
    {"7mfk", "1me3b", "1ek7a", "1nd", "jk00c", "jk00d", "jk78c"}
)

# JK08A (7mfk, SH7058 1 MiB) stock and patch overlay probe addresses.
_JK08A_FUEL_COMP_ID = "0x0A29A:Fuel Compensation - Main"
_JK08A_FUEL_COMP_ADDR = 0x0A29A
_JK08A_SLOT2_FUEL_COMP_ID = "patch:map_switching:slot2:0x0A29A:Fuel Compensation - Main"
_JK08A_SLOT2_FUEL_COMP_ADDR = 0x0D2400 + 3328  # MS_SLOTS + 0x0D00 = 0x0D3100
_JK08A_SELECTOR_HOOK_ADDR = 0x0CE8DC
_JK08A_SELECTOR_HOOK_DIRECT = 0x000D2108
_JK08A_SELECTOR_HOOK_CHAINED = 0x000D3880
_JK08A_MS_CFG_ADDR = 0x0D6800
_JK08A_MS_PE_ADDR = 0x0D7200
_JK08A_LC_CFG_ADDR = 0x0D6320
_JK08A_RI_CFG_ADDR = 0x0D8000
_JK08A_LT_CFG_ADDR = 0x0DBF00
_LTCF_FP = 0x374D464B

# 1ME3B (1me3b, SH7059 1.5 MiB) patch overlay probe addresses.
_ME3B_SELECTOR_HOOK_ADDR = 0x1344C8
_ME3B_SELECTOR_HOOK_TARGET = 0x0013B108
_ME3B_MS_CFG_ADDR = 0x13F000
_ME3B_MS_PE_ADDR = 0x13F800
_ME3B_LT_CFG_ADDR = 0x142300

_MSCF_CANCEL_HOLD_ID = "patch:map_switching:mscf:cancel_hold_ticks"
_MSPE_WRITE_DELAY_ID = "patch:map_switching:mspe:write_delay_ticks"
_LC_STAT_MASK_ID = "patch:launch_control:stationary_enable_mask"
_LC_COOLANT_MIN_ID = "patch:launch_control:coolant_min"
_RI_ENABLE_MASK_ID = "patch:rotational_idle:enable_mask"
_RI_MAP1_RPM_ID = "patch:rotational_idle:map_1_target_rpm_native"


def _call_mcp_json_full(
    mcp: McpHttpClient,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call an MCP tool and transparently reassemble paginated ``ReadResults`` payloads."""
    doc = _parse_mcp_json(mcp.call_tool(tool_name, arguments or {}))
    if not (isinstance(doc.get("text"), str) and "revision" in doc and "nextOffset" in doc):
        return doc
    chunks = [doc["text"]]
    cur = doc
    for _ in range(64):
        nxt = cur.get("next")
        if not isinstance(nxt, dict):
            break
        nxt_tool = str(nxt.get("tool") or tool_name)
        nxt_args = nxt.get("arguments")
        cur = _parse_mcp_json(
            mcp.call_tool(nxt_tool, dict(nxt_args) if isinstance(nxt_args, dict) else {})
        )
        assert isinstance(cur.get("text"), str), cur
        chunks.append(cur["text"])
    parsed = json.loads("".join(chunks))
    assert isinstance(parsed, dict)
    return parsed


def _parse_mcp_allowed_windows(live_doc: dict[str, Any]) -> list[tuple[int, int]]:
    return [
        (int(str(w["start"]), 16), int(str(w["end"]), 16))
        for w in (live_doc.get("allowed_windows") or ())
    ]


def _parse_mcp_direct_scalar_ids(live_doc: dict[str, Any]) -> list[int]:
    meta = live_doc.get("protocol_meta") or {}
    return sorted(int(s["scalar_id"]) for s in (meta.get("direct_scalars") or ()))


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _ensure_rom_tree_visible(client: BridgeClient) -> None:
    matches = client.query({"ui_id": "dock.rom_tree"}, limit=1).get("matches", [])
    if not matches:
        client.click({"ui_id": "dock.rail_tab.rom_tree"})
        client.wait_for({"ui_id": "dock.rom_tree"})


def _build_jk08a_rom(
    *,
    mscf: bool = False,
    chained_hook: bool = False,
    mspe: bool = False,
    lc: bool = False,
    ri: bool = False,
    ltcf: bool = False,
    slot2_cell0_raw: int = 128,
) -> bytes:
    """Build a valid JK08A ROM with selectable binary patch signatures and seeded tables."""
    buf = bytearray(build_vq_synthetic_rom("JK08A"))
    # Neutral 100.0% (raw=128, x*0.78125) baseline for stock Fuel Compensation - Main (16x16).
    buf[_JK08A_FUEL_COMP_ADDR : _JK08A_FUEL_COMP_ADDR + 256] = bytes([128]) * 256

    if mscf:
        hook_val = _JK08A_SELECTOR_HOOK_CHAINED if chained_hook else _JK08A_SELECTOR_HOOK_DIRECT
        struct.pack_into(">I", buf, _JK08A_SELECTOR_HOOK_ADDR, hook_val)
        buf[_JK08A_MS_CFG_ADDR : _JK08A_MS_CFG_ADDR + 0x20] = b"\x00" * 0x20
        buf[_JK08A_MS_CFG_ADDR : _JK08A_MS_CFG_ADDR + 5] = b"MSCF\x02"
        buf[_JK08A_MS_CFG_ADDR + 5] = 0x03  # flags
        buf[_JK08A_MS_CFG_ADDR + 6] = 10  # cancel_hold_ticks -> 512.0 ms
        struct.pack_into(">I", buf, _JK08A_MS_CFG_ADDR + 0x1C, 0xA55A5AA5)

        buf[_JK08A_SLOT2_FUEL_COMP_ADDR : _JK08A_SLOT2_FUEL_COMP_ADDR + 256] = bytes([128]) * 256
        buf[_JK08A_SLOT2_FUEL_COMP_ADDR] = slot2_cell0_raw & 0xFF

    if mspe:
        buf[_JK08A_MS_PE_ADDR : _JK08A_MS_PE_ADDR + 0x10] = b"\x00" * 0x10
        buf[_JK08A_MS_PE_ADDR : _JK08A_MS_PE_ADDR + 5] = b"MSPE\x01"
        buf[_JK08A_MS_PE_ADDR + 5] = 0x01  # flags
        struct.pack_into(">H", buf, _JK08A_MS_PE_ADDR + 6, 25)  # write_delay_ticks -> 256.0 ms
        struct.pack_into(">I", buf, _JK08A_MS_PE_ADDR + 0x0C, 0x5AA5A55A)

    if lc:
        buf[_JK08A_LC_CFG_ADDR : _JK08A_LC_CFG_ADDR + 0x6E] = b"\x00" * 0x6E
        buf[_JK08A_LC_CFG_ADDR : _JK08A_LC_CFG_ADDR + 5] = b"LCCF\x01"
        buf[_JK08A_LC_CFG_ADDR + 5] = 0x05  # stationary_enable_mask (Maps 1 & 3)
        buf[_JK08A_LC_CFG_ADDR + 7] = 160  # coolant_min -> 60.0 degC
        struct.pack_into(">H", buf, _JK08A_LC_CFG_ADDR + 0x2E, 0xA55A)
        struct.pack_into(">H", buf, _JK08A_LC_CFG_ADDR + 0x6C, 0xA55A)

    if ri:
        buf[_JK08A_RI_CFG_ADDR : _JK08A_RI_CFG_ADDR + 0x30] = b"\x00" * 0x30
        buf[_JK08A_RI_CFG_ADDR : _JK08A_RI_CFG_ADDR + 5] = b"RICF\x02"
        buf[_JK08A_RI_CFG_ADDR + 5] = 0x01  # enable_mask (Map 1)
        struct.pack_into(">H", buf, _JK08A_RI_CFG_ADDR + 0x0C, 0xA55A)
        struct.pack_into(">H", buf, _JK08A_RI_CFG_ADDR + 16, 72)  # map_1_target_rpm -> 900 RPM
        struct.pack_into(">H", buf, _JK08A_RI_CFG_ADDR + 0x2E, 0xA55A)

    if ltcf:
        buf[_JK08A_LT_CFG_ADDR : _JK08A_LT_CFG_ADDR + 0x80] = b"\x00" * 0x80
        buf[_JK08A_LT_CFG_ADDR : _JK08A_LT_CFG_ADDR + 4] = b"LTCF"
        struct.pack_into(">I", buf, _JK08A_LT_CFG_ADDR + 0x0C, _LTCF_FP)
        buf[_JK08A_LT_CFG_ADDR + 0x14 : _JK08A_LT_CFG_ADDR + 0x18] = b"LT01"

    return recalculate_vq_rom_checksums(buf, "JK08A")


def _build_1me3b_rom(*, mscf: bool = False, mspe: bool = False, ltcf: bool = False) -> bytes:
    """Build a valid 1ME3B (SH7059 1.5 MiB) ROM with optional MSCF/MSPE/LTCF headers."""
    buf = bytearray(build_vq_synthetic_rom("1ME3B"))
    if mscf:
        struct.pack_into(">I", buf, _ME3B_SELECTOR_HOOK_ADDR, _ME3B_SELECTOR_HOOK_TARGET)
        buf[_ME3B_MS_CFG_ADDR : _ME3B_MS_CFG_ADDR + 0x20] = b"\x00" * 0x20
        buf[_ME3B_MS_CFG_ADDR : _ME3B_MS_CFG_ADDR + 5] = b"MSCF\x02"
        struct.pack_into(">I", buf, _ME3B_MS_CFG_ADDR + 0x1C, 0xA55A5AA5)
    if mspe:
        buf[_ME3B_MS_PE_ADDR : _ME3B_MS_PE_ADDR + 0x10] = b"\x00" * 0x10
        buf[_ME3B_MS_PE_ADDR : _ME3B_MS_PE_ADDR + 5] = b"MSPE\x01"
        struct.pack_into(">I", buf, _ME3B_MS_PE_ADDR + 0x0C, 0x5AA5A55A)
    if ltcf:
        buf[_ME3B_LT_CFG_ADDR : _ME3B_LT_CFG_ADDR + 0x80] = b"\x00" * 0x80
        buf[_ME3B_LT_CFG_ADDR : _ME3B_LT_CFG_ADDR + 4] = b"LTCF"
        struct.pack_into(">I", buf, _ME3B_LT_CFG_ADDR + 0x0C, _LTCF_FP)
        buf[_ME3B_LT_CFG_ADDR + 0x14 : _ME3B_LT_CFG_ADDR + 0x18] = b"LT01"
    return recalculate_vq_rom_checksums(buf, "1ME3B")


_OVERLAY_PROVIDER_PROBE_SCRIPT = r"""
import hashlib
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image

vq_dir = Path(sys.argv[1])
jk_lt_only = Path(sys.argv[2]).read_bytes()
jk_ms_lt = Path(sys.argv[3]).read_bytes()
me3b_lt_only = Path(sys.argv[4]).read_bytes()
me3b_ms_lt = Path(sys.argv[5]).read_bytes()
jk04c_bytes = Path(sys.argv[6]).read_bytes()

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", f"nulz.vq failed: {rec.state} {rec.error}"

overlay_prov = host.rom_overlay_providers.get("nulz.vq.patch_overlays")
assert overlay_prov is not None, "nulz.vq.patch_overlays provider not registered"
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])


def _count_live_axes(image: bytes) -> int:
    base, res = resolve_rom_image(image, pack, overlay_registry=host.rom_overlay_providers)
    assert base is not None
    mat = materialize_rom_overlay(base, res)
    return sum(
        (1 if (t.x_axis is not None and t.x_axis.live_tuning is not None) else 0)
        + (1 if (t.y_axis is not None and t.y_axis.live_tuning is not None) else 0)
        for t in mat.tables
    )


# Truncated patched JK08A (active MSCF+MSPE+LTCF signatures) must fail closed to known_stock.
jk_base = pack.match_image(jk_ms_lt)
assert jk_base is not None
trunc_res = overlay_prov.resolve_overlay(jk_ms_lt[:-16], jk_base)

# Non-overlay ROM (JK04C TCM) must return None from VqRomDefinitionOverlayProvider.
tcm_base = pack.match_image(jk04c_bytes)
assert tcm_base is not None
tcm_res = overlay_prov.resolve_overlay(jk04c_bytes, tcm_base)

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "plugin_version": str(rec.manifest.version),
            "api_version": str(rec.manifest.api_version),
            "jk_lt_only_axes": _count_live_axes(jk_lt_only),
            "jk_ms_lt_axes": _count_live_axes(jk_ms_lt),
            "me3b_lt_only_axes": _count_live_axes(me3b_lt_only),
            "me3b_ms_lt_axes": _count_live_axes(me3b_ms_lt),
            "trunc_match_kind": trunc_res.match_kind if trunc_res is not None else None,
            "trunc_has_overlay": (trunc_res.overlay is not None) if trunc_res is not None else None,
            "trunc_warnings": list(trunc_res.warnings) if trunc_res is not None else [],
            "tcm_res_is_none": tcm_res is None,
        }
    )
)
"""


def test_vq_patch_overlays_stock_vs_patched_mcp_compare_and_ui(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify VqRomDefinitionOverlayProvider across JK08A, 1ME3B, JK04C, compare, edit, and UI."""
    jk_stock_path = tmp_path / "jk08a_stock.bin"
    jk_lt_only_path = tmp_path / "jk08a_lt_only.bin"
    jk_ms_only_path = tmp_path / "jk08a_ms_only.bin"
    jk_full_path = tmp_path / "jk08a_full_patched.bin"
    me3b_stock_path = tmp_path / "1me3b_stock.bin"
    me3b_lt_only_path = tmp_path / "1me3b_lt_only.bin"
    me3b_ms_lt_path = tmp_path / "1me3b_ms_lt.bin"
    jk04c_path = tmp_path / "jk04c_tcm.bin"

    jk_stock_path.write_bytes(_build_jk08a_rom())
    jk_lt_only_path.write_bytes(_build_jk08a_rom(ltcf=True))
    jk_ms_only_path.write_bytes(_build_jk08a_rom(mscf=True, slot2_cell0_raw=136))
    jk_full_path.write_bytes(
        _build_jk08a_rom(
            mscf=True,
            chained_hook=True,
            mspe=True,
            lc=True,
            ri=True,
            ltcf=True,
            slot2_cell0_raw=136,
        )
    )
    me3b_stock_path.write_bytes(_build_1me3b_rom())
    me3b_lt_only_path.write_bytes(_build_1me3b_rom(ltcf=True))
    me3b_ms_lt_path.write_bytes(_build_1me3b_rom(mscf=True, mspe=True, ltcf=True))
    jk04c_path.write_bytes(build_tcm_mpc555_synthetic_rom("JK04C"))

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        host_info = client.get_plugin_host_info()
        vq_rec = next(
            (
                rec
                for rec in (host_info.get("plugins") or ())
                if isinstance(rec, dict) and rec.get("plugin_id") == _VQ_PLUGIN_ID
            ),
            None,
        )
        assert vq_rec is not None and vq_rec.get("state") == "loaded"
        assert vq_rec.get("ui_loaded") is True
        assert vq_rec.get("api_version") == "1.6"
        assert_vq_version_at_least(vq_rec.get("version"), (1, 14, 0))
        assert _VQ_OVERLAY_PROVIDER_ID in (
            (host_info.get("registries") or {}).get("rom_overlay_providers") or ()
        )

        # 1. Stock JK08A: known_stock, canonical names, no patch tables, live tuning OFF.
        open_stock = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk_stock_path)})
        )
        assert open_stock["rom_id"] == "JK08A"
        assert open_stock["match_kind"] == "known_stock"
        assert open_stock["detected_features"] == []

        info_stock = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        jk_stock_tables = int(info_stock["tables_count"])
        assert jk_stock_tables >= 167
        assert info_stock["live_tuning"]["supported"] is False
        assert info_stock["live_tuning"]["provider_available"] is False
        assert info_stock["live_tuning"]["live_tunable_tables"] == 0
        assert (
            client.get_widget_info({"ui_id": "rom.pill.live", "visible_only": False})["visible"]
            is False
        )

        stock_tables = _call_mcp_json_full(mcp, "list_rom_tables", {})["tables"]
        stock_by_id = {t["id"]: t for t in stock_tables}
        assert stock_by_id[_JK08A_FUEL_COMP_ID]["name"] == "Fuel Compensation - Main"
        assert not any(str(t["id"]).startswith("patch:") for t in stock_tables)
        assert not any(str(t["name"]).startswith("Map 1 - ") for t in stock_tables)

        # 2. LT-only JK08A: live_tuning detected, strict LT-only gating, no Map 1 rename.
        open_lt = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk_lt_only_path)})
        )
        assert open_lt["match_kind"] == "patched"
        assert open_lt["code_layout_id"] == "7mfk"
        assert open_lt["checksum_layout_id"] == "sh7058_7mfkavn86"
        assert {f["id"] for f in open_lt["detected_features"]} == {"live_tuning"}

        info_lt = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        assert info_lt["tables_count"] == jk_stock_tables
        lt_only_meta = info_lt["live_tuning"]
        assert lt_only_meta["supported"] is True
        assert lt_only_meta["provider_available"] is True
        assert lt_only_meta["live_tunable_tables"] == 29
        assert _parse_mcp_allowed_windows(lt_only_meta) == [(0x8200, 0x20000)]
        assert "ms_limiter_shadow" not in (lt_only_meta.get("capabilities") or ())
        assert int(lt_only_meta["protocol_meta"]["config_addr"]) == _JK08A_LT_CFG_ADDR
        assert _parse_mcp_direct_scalar_ids(lt_only_meta) == [0, 1, 2, 3, 4, 5, 6]
        client.wait_for({"ui_id": "rom.pill.live"})

        lt_tables = {t["id"]: t for t in _call_mcp_json_full(mcp, "list_rom_tables", {})["tables"]}
        assert lt_tables[_JK08A_FUEL_COMP_ID]["name"] == "Fuel Compensation - Main"

        # 3. MS-only JK08A (MSCF without MSPE/LTCF): Map 1 rename + 56 slot + 11 MSCF, live OFF.
        open_ms = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk_ms_only_path)})
        )
        assert open_ms["match_kind"] == "patched"
        ms_feats = {f["id"]: f for f in open_ms["detected_features"]}
        assert set(ms_feats) == {"map_switching"}
        assert ms_feats["map_switching"]["details"] == {"layout_id": "7mfk", "mspe": False}

        info_ms = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        assert info_ms["tables_count"] == jk_stock_tables + 56 + 11
        assert info_ms["live_tuning"]["supported"] is False
        assert (
            client.get_widget_info({"ui_id": "rom.pill.live", "visible_only": False})["visible"]
            is False
        )

        ms_only_tables = _call_mcp_json_full(
            mcp, "list_rom_tables", {"feature_id": "map_switching"}
        )["tables"]
        assert len(ms_only_tables) == 56 + 11
        assert not any(str(t["id"]).startswith("patch:map_switching:mspe:") for t in ms_only_tables)

        # 4. Full Patched JK08A (chained hook + MSCF + MSPE + LC + RI + LTCF).
        open_full = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk_full_path)})
        )
        assert open_full["match_kind"] == "patched"
        full_feats = {f["id"]: f for f in open_full["detected_features"]}
        assert set(full_feats) == {
            "map_switching",
            "launch_control",
            "rotational_idle",
            "live_tuning",
        }
        assert full_feats["map_switching"]["details"] == {"layout_id": "7mfk", "mspe": True}

        info_full = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        assert info_full["tables_count"] == jk_stock_tables + 145
        ms_lt_meta = info_full["live_tuning"]
        assert ms_lt_meta["supported"] is True
        assert ms_lt_meta["provider_available"] is True
        assert ms_lt_meta["live_tunable_tables"] == 87
        ms_lt_windows = _parse_mcp_allowed_windows(ms_lt_meta)
        # 1 base calibration window [0x8200, 0x20000] + 4 MS_SLOTS windows = 5 total.
        assert len(ms_lt_windows) == 5
        assert (0x8200, 0x20000) in ms_lt_windows
        assert "ms_limiter_shadow" in (ms_lt_meta.get("capabilities") or ())
        assert _parse_mcp_direct_scalar_ids(ms_lt_meta) == [0, 1, 2, 3, 4, 5, 6, 7, 8]
        client.wait_for({"ui_id": "rom.pill.live"})

        all_full = {t["id"]: t for t in _call_mcp_json_full(mcp, "list_rom_tables", {})["tables"]}
        assert all_full[_JK08A_FUEL_COMP_ID]["name"] == "Map 1 - Fuel Compensation - Main"
        assert all_full[_JK08A_SLOT2_FUEL_COMP_ID]["compare_base_table_id"] == _JK08A_FUEL_COMP_ID
        assert all_full[_JK08A_SLOT2_FUEL_COMP_ID]["feature_id"] == "map_switching"

        assert (
            len(
                _call_mcp_json_full(mcp, "list_rom_tables", {"feature_id": "map_switching"})[
                    "tables"
                ]
            )
            == 56 + 11 + 4
        )
        assert (
            len(
                _call_mcp_json_full(mcp, "list_rom_tables", {"feature_id": "launch_control"})[
                    "tables"
                ]
            )
            == 55
        )
        assert (
            len(
                _call_mcp_json_full(mcp, "list_rom_tables", {"feature_id": "rotational_idle"})[
                    "tables"
                ]
            )
            == 19
        )

        # Read real values from MSCF, MSPE, LC, and RI tables through MCP.
        mscf_doc = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _MSCF_CANCEL_HOLD_ID})
        )
        assert math.isclose(float(mscf_doc["values"][0][0]), 512.0, abs_tol=0.5)
        mspe_doc = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _MSPE_WRITE_DELAY_ID})
        )
        assert math.isclose(float(mspe_doc["values"][0][0]), 256.0, abs_tol=0.5)
        lc_doc = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": _LC_COOLANT_MIN_ID}))
        assert math.isclose(float(lc_doc["values"][0][0]), 60.0, abs_tol=0.2)
        ri_doc = _parse_mcp_json(mcp.call_tool("read_rom_table", {"table_id": _RI_MAP1_RPM_ID}))
        assert math.isclose(float(ri_doc["values"][0][0]), 900.0, abs_tol=1.0)

        # 5. Compare Full Patched vs Stock: 56 Map 2..5 fallbacks + 89 patch-only N/A + Qt UI.
        _parse_mcp_json(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(jk_stock_path)}
            )
        )
        diff_vs_stock = _call_mcp_json_full(mcp, "get_rom_diff", {"against": "compare"})
        assert diff_vs_stock["compare_match_kind"] == "known_stock"
        cf_stock = diff_vs_stock["compare_features"]
        assert cf_stock["differs"] is True
        assert cf_stock["shared_ids"] == []
        assert cf_stock["fallback_tables_count"] == 56
        assert diff_vs_stock["unavailable_table_count"] == 89

        diff_by_id = {t["table_id"]: t for t in diff_vs_stock["tables"]}
        assert diff_by_id[_JK08A_SLOT2_FUEL_COMP_ID]["via_base_fallback"] is True
        assert diff_by_id[_JK08A_SLOT2_FUEL_COMP_ID]["compare_table_id"] == _JK08A_FUEL_COMP_ID

        slot2_delta = _parse_mcp_json(
            mcp.call_tool(
                "read_rom_table",
                {"table_id": _JK08A_SLOT2_FUEL_COMP_ID, "mode": "delta_compare"},
            )
        )
        assert slot2_delta["via_base_fallback"] is True
        assert slot2_delta["compare_table_id"] == _JK08A_FUEL_COMP_ID
        assert math.isclose(float(slot2_delta["values"][0][0]), 6.25, abs_tol=0.05)

        lc_cur = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _LC_STAT_MASK_ID, "mode": "current"})
        )
        assert lc_cur["compare_status"]["available"] is False
        assert "Launch Control" in str(lc_cur["compare_status"]["reason"])

        # Qt UI: RomInfoDialog, RomCalibrationTreeDock delegate pills, and RomDiffSummaryDialog.
        client.trigger_action(ui_id="menu.rom.info", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_info")
        assert client.get_widget_info({"ui_id": "dialog.rom_info.match_kind"})["text"] == "Patched"
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_info.layouts"})["text"]
            == "7mfk / sh7058_7mfkavn86"
        )
        feats_widget = client.get_widget_info({"ui_id": "dialog.rom_info.detected_features"})
        for label in (
            "Map Switching (5-Slot)",
            "Launch Control (LCCF v1)",
            "Rotational Idle (RICF v2)",
            "Dynamic RamTune (LTCF v1)",
        ):
            assert label in str(feats_widget["text"]), feats_widget["text"]
        assert _VQ_OVERLAY_PROVIDER_ID in str(feats_widget.get("tooltip", ""))
        client.dialog_action("accept")
        client.wait_for_no_modal()

        _ensure_rom_tree_visible(client)
        slot2_item = client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text="Map 2 - Fuel Compensation - Main",
            click=False,
            expand=True,
        )
        assert slot2_item["cmp_tag"] == ["\u03941 \u21b3", "fallback"]
        assert "vs Stock base" in str(slot2_item.get("tooltip", ""))

        ri_item = client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text="Rotational Idle Enable by Map",
            click=False,
            expand=True,
        )
        assert ri_item["cmp_tag"] == ["N/A", "na"]

        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        feat_banner = client.get_widget_info({"ui_id": "dialog.rom_diff.feature_summary"})
        assert feat_banner["visible"] is True
        assert (
            feat_banner["text"] == "Features: +Map Switching (5-Slot), +Launch Control (LCCF v1), "
            "+Rotational Idle (RICF v2) (+1) (vs Stock)"
        )
        assert "Dynamic RamTune (LTCF v1)" in str(feat_banner.get("tooltip", ""))
        diff_tbl_info = client.get_widget_info({"ui_id": "dialog.rom_diff.table"})
        assert diff_tbl_info["sorting_enabled"] is True
        assert diff_tbl_info["sort_indicator_shown"] is True
        assert diff_tbl_info["sort_indicator_section"] == 3
        assert diff_tbl_info["sort_indicator_order"] == "descending"
        assert diff_tbl_info["word_wrap"] is False
        assert diff_tbl_info["text_elide_mode"] == "elide_right"
        slot2_diff_row = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"},
            text="Map 2 - Fuel Compensation - Main",
            column=0,
            click=False,
        )
        assert slot2_diff_row["diff_tag"] == "\u21b3"
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # 6. Compare Full Patched vs MS-only (mspe=False): Map 2..5 match directly, 78 N/A.
        _parse_mcp_json(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(jk_ms_only_path)}
            )
        )
        diff_vs_ms = _call_mcp_json_full(mcp, "get_rom_diff", {"against": "compare"})
        assert diff_vs_ms["compare_match_kind"] == "patched"
        cf_ms = diff_vs_ms["compare_features"]
        assert cf_ms["shared_ids"] == ["map_switching"]
        assert cf_ms["fallback_tables_count"] == 0
        # 4 MSPE (sub_feature mismatch) + 55 LC + 19 RI = 78 unavailable tables.
        assert diff_vs_ms["unavailable_table_count"] == 4 + 55 + 19
        unavail_ms_ids = {u["table_id"] for u in diff_vs_ms["unavailable_tables"]}
        assert _MSPE_WRITE_DELAY_ID in unavail_ms_ids
        assert _LC_STAT_MASK_ID in unavail_ms_ids
        assert _RI_ENABLE_MASK_ID in unavail_ms_ids
        assert _MSCF_CANCEL_HOLD_ID not in unavail_ms_ids

        # 7. Write/export/checksum roundtrip on overlay tables (MS_CFG + MS_SLOTS) and reload.
        rev0 = int(_parse_mcp_json(mcp.call_tool("get_rom_info", {}))["revision"])
        edit_mscf = _parse_mcp_json(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": _MSCF_CANCEL_HOLD_ID,
                    "op": "set_cells",
                    "expected_revision": rev0,
                    "rationale": "E2E overlay MS_CFG write",
                    "updates": [{"row": 0, "col": 0, "value": 768.0}],
                },
            )
        )
        rev1 = int(edit_mscf["revision"])
        assert rev1 > rev0
        edit_slot2 = _parse_mcp_json(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": _JK08A_SLOT2_FUEL_COMP_ID,
                    "op": "set_cells",
                    "expected_revision": rev1,
                    "rationale": "E2E overlay MS_SLOTS write",
                    "updates": [{"row": 0, "col": 1, "value": 109.375}],
                },
            )
        )
        assert int(edit_slot2["revision"]) > rev1

        exported_path = tmp_path / "jk08a_full_edited.bin"
        export_res = _parse_mcp_json(
            mcp.call_tool(
                "export_rom_bin",
                {
                    "output_path": str(exported_path),
                    "recalculate_checksums": True,
                    "overwrite": True,
                    "rationale": "E2E overlay export checksum verification",
                },
            )
        )
        assert export_res["exported"] is True
        assert export_res["checksums_recalculated"] is True
        assert export_res["checksums"]["valid"] is True

        exported_bytes = exported_path.read_bytes()
        assert len(exported_bytes) == SH7058_ROM_SIZE
        assert exported_bytes[_JK08A_MS_CFG_ADDR + 6] == 15
        assert exported_bytes[_JK08A_SLOT2_FUEL_COMP_ADDR + 1] == 140
        cs_report = verify_vq_rom_checksums(exported_bytes, "JK08A")
        assert cs_report.valid is True, (
            f"Overlay export checksums invalid: {cs_report.mismatches!r}"
        )

        reopen_edited = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(exported_path)})
        )
        assert reopen_edited["match_kind"] == "patched"
        assert {f["id"] for f in reopen_edited["detected_features"]} == {
            "map_switching",
            "launch_control",
            "rotational_idle",
            "live_tuning",
        }
        mscf_reloaded = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _MSCF_CANCEL_HOLD_ID})
        )
        assert math.isclose(float(mscf_reloaded["values"][0][0]), 768.0, abs_tol=0.5)
        slot2_reloaded = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _JK08A_SLOT2_FUEL_COMP_ID})
        )
        assert math.isclose(float(slot2_reloaded["values"][0][1]), 109.375, abs_tol=0.1)

        # 8. 1ME3B (SH7059 1.5 MiB) live Studio+MCP gating matrix (runs under --studio-bin too).
        open_me3b_stk = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(me3b_stock_path)})
        )
        assert open_me3b_stk["rom_id"] == "1ME3B"
        assert open_me3b_stk["match_kind"] == "known_stock"
        assert open_me3b_stk["detected_features"] == []
        info_me3b_stk = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        me3b_stock_tables = int(info_me3b_stk["tables_count"])
        assert me3b_stock_tables >= 312
        assert info_me3b_stk["live_tuning"]["supported"] is False

        open_me3b_lt = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(me3b_lt_only_path)})
        )
        assert open_me3b_lt["match_kind"] == "patched"
        assert open_me3b_lt["code_layout_id"] == "1me3b"
        assert {f["id"] for f in open_me3b_lt["detected_features"]} == {"live_tuning"}
        info_me3b_lt = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        assert info_me3b_lt["tables_count"] == me3b_stock_tables
        me3b_lt_meta = info_me3b_lt["live_tuning"]
        assert me3b_lt_meta["supported"] is True
        assert me3b_lt_meta["live_tunable_tables"] == 165
        assert int(me3b_lt_meta["protocol_meta"]["config_addr"]) == _ME3B_LT_CFG_ADDR
        assert "ms_limiter_shadow" not in (me3b_lt_meta.get("capabilities") or ())

        open_me3b_ms_lt = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(me3b_ms_lt_path)})
        )
        assert open_me3b_ms_lt["match_kind"] == "patched"
        me3b_feats = {f["id"]: f for f in open_me3b_ms_lt["detected_features"]}
        assert set(me3b_feats) == {"map_switching", "live_tuning"}
        assert me3b_feats["map_switching"]["details"] == {"layout_id": "1me3b", "mspe": True}
        info_me3b_ms_lt = _parse_mcp_json(mcp.call_tool("get_rom_info", {}))
        assert info_me3b_ms_lt["tables_count"] == me3b_stock_tables + 87
        me3b_ms_lt_meta = info_me3b_ms_lt["live_tuning"]
        assert me3b_ms_lt_meta["supported"] is True
        assert me3b_ms_lt_meta["live_tunable_tables"] == 240
        assert "ms_limiter_shadow" in (me3b_ms_lt_meta.get("capabilities") or ())

        # 8B. Reverse compare (Stock JK08A primary vs Full Patched JK08A compare, both 7mfk):
        #     address_space_aligned is True and compare MS_SLOTS overlay bytes are mapped (not
        #     reported as false unmapped_changed_bytes).
        _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk_stock_path)})
        )
        _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "load_compare", "path": str(jk_full_path)})
        )
        rev_bytes = _call_mcp_json_full(
            mcp,
            "diff_rom_bytes",
            {
                "against": "compare",
                "unmapped_only": True,
                "start_address": "0x0D2400",
                "end_address": "0x0D3528",
            },
        )
        assert rev_bytes["cross_rom"] is False
        assert rev_bytes["address_space_aligned"] is True
        assert rev_bytes["unmapped_changed_bytes"] == 0
        assert rev_bytes["mapped_changed_bytes"] >= 256
        assert rev_bytes["total_changed_bytes"] >= 256

        # 9. Non-overlay ROM (JK04C TCM) resolves cleanly as known_stock without features.
        open_tcm = _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk04c_path)})
        )
        assert open_tcm["rom_id"] == "JK04C"
        assert open_tcm["match_kind"] == "known_stock"
        assert open_tcm["detected_features"] == []
    finally:
        _dismiss_active_modal_if_any(session)


def test_vq_patch_overlays_bundled_pack_invariants(vq_plugin_dir: Path) -> None:
    """Verify bundled stock-only rom-defs shards and sharded data/patch-pack/ invariants."""
    vq_root = vq_plugin_dir / _VQ_PLUGIN_ID

    pack_toml = tomllib.loads((vq_root / "data" / "pack.toml").read_text(encoding="utf-8"))
    assert pack_toml["pack"]["patch_pack"] == "patch-pack"
    assert pack_toml["pack"]["assets"]["patch_pack"] == "patch-pack"
    assert "patch_overlays" not in pack_toml["pack"]
    assert not (vq_root / "data" / "patch-overlays").exists()
    assert not (vq_root / "data" / "patch-pack.json").exists()

    patch_pack_dir = vq_root / "data" / "patch-pack"
    patch_pack = json.loads((patch_pack_dir / "index.json").read_text(encoding="utf-8"))
    assert patch_pack["schema_version"] == 1
    assert patch_pack["pack_format"] == "patch-pack-sharded-v1"
    layouts = patch_pack["layouts"]
    assert isinstance(layouts, dict) and len(layouts) >= 33
    assert set(layouts) >= _BASELINE_OVERLAY_LAYOUTS
    assert len(patch_pack.get("deferred_layouts") or ()) >= 1
    actual_pp_jsons = {p.name for p in patch_pack_dir.glob("*.json")}
    expected_pp_jsons = {"index.json", *(f"{lid}.json" for lid in layouts)}
    assert actual_pp_jsons == expected_pp_jsons

    # Archetype templates (>= 69) and zero default_dependencies across all 5 features (vq#412).
    templates = patch_pack["archetype_templates"]["templates"]
    assert isinstance(templates, dict) and len(templates) >= 69
    default_deps = patch_pack["feature_graph"]["default_dependencies"]
    assert default_deps == {
        "can_telemetry": [],
        "launch_control": [],
        "live_tuning": [],
        "map_switching": [],
        "rotational_idle": [],
    }

    ov_doc = patch_pack["overlay_descriptors"]
    assert "layouts" not in ov_doc
    ov_features = set(ov_doc["features"])
    assert {
        "map_switching",
        "launch_control",
        "can_telemetry",
        "rotational_idle",
        "live_tuning",
    } <= ov_features
    shared_tables = ov_doc["shared_tables"]
    assert isinstance(shared_tables, list) and len(shared_tables) >= 91
    shared_by_id: dict[str, dict[str, Any]] = {}
    for tbl in shared_tables:
        tid = str(tbl["id"])
        sec_id = tbl.get("section_id")
        off = tbl.get("offset")
        assert tbl.get("feature_id") in ov_features, tbl
        assert isinstance(sec_id, str) and bool(sec_id), tbl
        assert isinstance(off, int) and not isinstance(off, bool) and off >= 0, tbl
        shared_by_id[tid] = tbl
    assert shared_by_id["patch:can_telemetry:enabled"]["section_id"] == "CAN_CFG"
    assert shared_by_id["patch:can_telemetry:enabled"]["offset"] == 3
    assert shared_by_id["patch:can_telemetry:tick_divisor"]["section_id"] == "CAN_CFG"
    assert shared_by_id["patch:can_telemetry:tick_divisor"]["offset"] == 6

    ready_layouts: list[str] = []
    ready_roms = 0
    planned_layouts: list[str] = []
    planned_roms = 0
    standalone_lt_layouts: list[str] = []
    icc_only_map: dict[str, list[str]] = {}
    checked_shared_pairs = 0
    for lid, lay in layouts.items():
        anchor = lay.get("header_anchor_addr")
        flash_size = int(lay["flash_size"])
        assert (
            isinstance(anchor, int)
            and not isinstance(anchor, bool)
            and anchor >= 0x020000
            and anchor + 0x180 <= flash_size
        ), f"Invalid header_anchor_addr in patch-pack/index.json for {lid!r}: {lay!r}"
        cs_map = lay.get("checksum_layout_by_rom")
        assert isinstance(cs_map, dict) and set(cs_map) == set(lay["roms"])
        assert lay.get("file") == f"{lid}.json"
        assert isinstance(lay.get("shard_sha256"), str) and len(lay["shard_sha256"]) == 64

        shard_path = patch_pack_dir / str(lay["file"])
        shard_doc = json.loads(shard_path.read_text(encoding="utf-8"))
        canon_sha = hashlib.sha256(
            json.dumps(shard_doc, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode(
                "utf-8"
            )
        ).hexdigest()
        assert lay["shard_sha256"] == canon_sha, f"shard_sha256 mismatch for {lid!r}"
        assert shard_doc["schema_version"] == 1
        assert shard_doc["pack_format"] == "patch-pack-shard-v1"
        assert shard_doc["layout_id"] == lid
        icc_roms = shard_doc.get("can_telemetry_only_roms") or []
        if icc_roms:
            icc_only_map[lid] = list(icc_roms)

        if lay.get("status") == "ready":
            ready_layouts.append(lid)
            ready_roms += len(lay["roms"])
            if bool((shard_doc.get("runtime_spec") or {}).get("live_tuning_standalone_can")):
                standalone_lt_layouts.append(lid)
            ov_lay = shard_doc["overlay_descriptor"]
            sections = ov_lay.get("sections")
            assert isinstance(sections, dict)
            assert {"MS_SLOTS", "MS_SLOTS_ALT", "MS_CFG", "CAN_CFG"} <= set(sections)
            assert lay.get("sections") == sections
            if lid == "1me3b":
                assert "MS_SLOTS_IGN_STATE" in sections
            for sec_id, sec_meta in sections.items():
                base = sec_meta.get("base")
                size = sec_meta.get("size")
                assert (
                    isinstance(base, int)
                    and not isinstance(base, bool)
                    and isinstance(size, int)
                    and not isinstance(size, bool)
                    and base >= 0x8200
                    and size > 0
                    and base + size <= flash_size
                ), (lid, sec_id, sec_meta)
            for slot in ov_lay.get("map_slots") or ():
                parts = slot.split("|") if isinstance(slot, str) else slot
                assert len(parts) in (5, 6), (lid, slot)
                slot_id, sec_id = str(parts[0]), str(parts[3])
                tbl_off = int(parts[4], 16) if isinstance(slot, str) else parts[4]
                assert sec_id in sections, (lid, slot_id)
                assert (
                    isinstance(tbl_off, int)
                    and not isinstance(tbl_off, bool)
                    and 0 <= tbl_off < int(sections[sec_id]["size"])
                ), (lid, slot_id, tbl_off, sections[sec_id])
            for tbl in shared_tables:
                sec_id = str(tbl["section_id"])
                if sec_id in sections:
                    tbl_off = int(tbl["offset"])
                    assert 0 <= tbl_off < int(sections[sec_id]["size"]), (
                        lid,
                        tbl["id"],
                        sec_id,
                        tbl_off,
                        sections[sec_id],
                    )
                    checked_shared_pairs += 1
        else:
            planned_layouts.append(lid)
            planned_roms += len(lay["roms"])

    assert len(ready_layouts) >= 23 and ready_roms >= 150
    assert len(ready_layouts) + len(planned_layouts) == len(layouts)
    assert ready_roms + planned_roms >= 181
    assert "1me3b" in standalone_lt_layouts
    for icc_lid, expected_roms in {
        "1bf0a": {"1BF2A"},
        "1ca4a": {"1CA5A", "1CJ1A"},
        "1cj1b": {"1CJ1B"},
    }.items():
        assert expected_roms <= set(icc_only_map.get(icc_lid, ())), (icc_lid, icc_only_map)
    assert checked_shared_pairs >= len(ready_layouts)

    rom_defs_dir = vq_root / "data" / "rom-defs"
    rom_index = json.loads((rom_defs_dir / "index.json").read_text(encoding="utf-8"))
    assert rom_index["pack_format"] == "sharded-v1"
    rom_shards = sorted(rom_defs_dir.glob("*.romdef.json"))
    assert len(rom_shards) >= 35

    total_roms = 0
    for shard_path in rom_shards:
        shard_doc: dict[str, Any] = json.loads(shard_path.read_text(encoding="utf-8"))
        for rom_doc in shard_doc.get("roms") or ():
            total_roms += 1
            assert rom_doc.get("live_tuning") is None, f"Stock ROM has live_tuning: {rom_doc}"
            for tbl_doc in rom_doc.get("tables") or ():
                tid = str(tbl_doc.get("id") or "")
                tname = str(tbl_doc.get("name") or "")
                assert not tid.startswith("patch:"), (
                    f"Patch table in stock shard {shard_path}: {tid}"
                )
                assert not tname.startswith(
                    ("Map 1 - ", "Map 2 - ", "Map 3 - ", "Map 4 - ", "Map 5 - ")
                ), f"Map-prefixed table in stock shard {shard_path}: {tname}"
                assert tbl_doc.get("live_tuning") is None
                for ax_key in ("x_axis", "y_axis"):
                    ax = tbl_doc.get(ax_key)
                    if isinstance(ax, dict):
                        assert ax.get("live_tuning") is None
    assert total_roms >= 189


def test_vq_patch_overlays_provider_axis_gating_and_truncation(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify per-axis live-tuning gating, truncated patched fail-closed, and TCM None return."""
    if studio_bin is not None:
        msg = "Direct VqRomDefinitionOverlayProvider probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    vq_root = vq_plugin_dir / _VQ_PLUGIN_ID
    jk_lt_p = tmp_path / "jk_lt.bin"
    jk_ms_lt_p = tmp_path / "jk_ms_lt.bin"
    me3b_lt_p = tmp_path / "me3b_lt.bin"
    me3b_ms_lt_p = tmp_path / "me3b_ms_lt.bin"
    jk04c_p = tmp_path / "jk04c.bin"

    jk_lt_p.write_bytes(_build_jk08a_rom(ltcf=True))
    jk_ms_lt_p.write_bytes(_build_jk08a_rom(mscf=True, mspe=True, ltcf=True))
    me3b_lt_p.write_bytes(_build_1me3b_rom(ltcf=True))
    me3b_ms_lt_p.write_bytes(_build_1me3b_rom(mscf=True, mspe=True, ltcf=True))
    jk04c_p.write_bytes(build_tcm_mpc555_synthetic_rom("JK04C"))

    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _OVERLAY_PROVIDER_PROBE_SCRIPT,
        [
            str(vq_root),
            str(jk_lt_p),
            str(jk_ms_lt_p),
            str(me3b_lt_p),
            str(me3b_ms_lt_p),
            str(jk04c_p),
        ],
        timeout=60.0,
    )
    assert probe["api_version"] == "1.6"
    assert_vq_version_at_least(probe["plugin_version"], (1, 14, 0))

    assert probe["jk_lt_only_axes"] == 26
    assert probe["jk_ms_lt_axes"] == 58
    assert probe["me3b_lt_only_axes"] == 190
    assert probe["me3b_ms_lt_axes"] == 251

    assert probe["trunc_match_kind"] == "known_stock"
    assert probe["trunc_has_overlay"] is False
    assert any("flash size" in str(w).lower() for w in probe["trunc_warnings"]), probe[
        "trunc_warnings"
    ]
    assert probe["tcm_res_is_none"] is True


_VQBH_V2_OVERLAY_PROBE_SCRIPT = r"""
import importlib
import hashlib
import json
import sys
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack

vq_dir = Path(sys.argv[1])
stock_path = Path(sys.argv[2])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", f"nulz.vq failed: {rec.state} {rec.error}"

ov_prov = host.rom_overlay_providers.get("nulz.vq.patch_overlays")
assert ov_prov is not None, "nulz.vq.patch_overlays not registered"
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

stock_raw = stock_path.read_bytes()
base_def = pack.match_image(stock_raw)
assert base_def is not None and base_def.rom_id.xmlid == "JK08A"

ov_mod = importlib.import_module(type(ov_prov).__module__)
vqbh = importlib.import_module(f"{ov_mod.__package__}.vq_rom_builder.vqbh")
alloc = importlib.import_module(f"{ov_mod.__package__}.vq_rom_builder.allocator")
patch_pack_index = json.loads(
    (vq_dir / "data" / "patch-pack" / "index.json").read_text(encoding="utf-8")
)
ov_7mfk = json.loads(
    (vq_dir / "data" / "patch-pack" / "7mfk.json").read_text(encoding="utf-8")
)["overlay_descriptor"]
shared_tables = patch_pack_index["overlay_descriptors"]["shared_tables"]
default_anchor = 0x0E1A00

# 1. Relocated VQBH v2 (MS + MSPE + LT, NO legacy MSCF/LTCF markers at canonical addresses).
reloc_secs = {
    "MS_SLOTS": (0x0E4000, int(ov_7mfk["sections"]["MS_SLOTS"]["size"])),
    "MS_SLOTS_ALT": (0x0E6000, int(ov_7mfk["sections"]["MS_SLOTS_ALT"]["size"])),
    "MS_CFG": (0x0E7000, int(ov_7mfk["sections"]["MS_CFG"]["size"])),
    "MS_PE": (0x0E7200, int(ov_7mfk["sections"]["MS_PE"]["size"])),
    "LT_CFG": (0x0E7400, int(ov_7mfk["sections"]["LT_CFG"]["size"])),
}
reloc_pool_base = 0xFFFF6600
reloc_pool_size = 2560
reloc_base_can_id = 0x6E0
hdr_reloc = vqbh.VqBuildHeader(
    code_layout_id="7mfk",
    checksum_layout_id="sh7058_7mfkavn86",
    features_mask=vqbh.mask_from_features(["map_switching", "live_tuning", "mspe"]),
    base_xmlid="JK08A",
    sections=tuple(
        vqbh.SectionEntry(sec_id, addr, size) for sec_id, (addr, size) in reloc_secs.items()
    ),
    lt_pool_ram_base=reloc_pool_base,
    lt_pool_size=reloc_pool_size,
    base_can_id=reloc_base_can_id,
    flash_windows=(alloc.AddressInterval(0x0E4000, 0x0E8000, "upper_code"),),
    anchor_addr=default_anchor,
)
blob_reloc = vqbh.encode_vqbh(hdr_reloc)
img_reloc = bytearray(stock_raw)
img_reloc[default_anchor : default_anchor + len(blob_reloc)] = blob_reloc
res_reloc = ov_prov.resolve_overlay(bytes(img_reloc), base_def)
assert res_reloc is not None and res_reloc.overlay is not None

added_addrs = {t.id: t.address for t in res_reloc.overlay.added_tables}
expected_reloc_ok = True
for raw_tbl in shared_tables:
    if raw_tbl["feature_id"] not in ("map_switching", "live_tuning"):
        continue
    tid = str(raw_tbl["id"])
    sec_id = str(raw_tbl["section_id"])
    if added_addrs.get(tid) != reloc_secs[sec_id][0] + int(raw_tbl["offset"]):
        expected_reloc_ok = False
        break
if expected_reloc_ok:
    for slot in ov_7mfk["map_slots"]:
        parts = slot.split("|") if isinstance(slot, str) else slot
        tid, sec_id = str(parts[0]), str(parts[3])
        off = int(parts[4], 16) if isinstance(slot, str) else int(parts[4])
        if added_addrs.get(tid) != reloc_secs[sec_id][0] + off:
            expected_reloc_ok = False
            break

lt_pm = dict(res_reloc.overlay.live_tuning.protocol_meta) if res_reloc.overlay.live_tuning else {}
reloc_allowed_windows = (
    [[int(lo), int(hi)] for lo, hi in res_reloc.overlay.live_tuning.allowed_windows]
    if res_reloc.overlay.live_tuning is not None
    else []
)
reloc_ms_feat = next(
    (f for f in res_reloc.overlay.detected_features if f.id == "map_switching"), None
)
reloc_ms_details = dict(reloc_ms_feat.details) if reloc_ms_feat is not None else {}

# 2. Custom anchor via resolve_overlay_at_anchor (while default resolve_overlay ignores it).
custom_anchor = 0x0F4000
hdr_custom = vqbh.VqBuildHeader(
    code_layout_id="7mfk",
    checksum_layout_id="sh7058_7mfkavn86",
    features_mask=vqbh.mask_from_features(["can_telemetry"]),
    base_xmlid="JK08A",
    sections=(vqbh.SectionEntry("CAN_CFG", 0x0F4800, 16),),
    base_can_id=0x6F0,
    anchor_addr=custom_anchor,
)
blob_can = vqbh.encode_vqbh(hdr_custom)
img_can = bytearray(stock_raw)
img_can[custom_anchor : custom_anchor + len(blob_can)] = blob_can
res_can = ov_prov.resolve_overlay_at_anchor(bytes(img_can), base_def, anchor_addr=custom_anchor)
assert res_can is not None
res_can_default = ov_prov.resolve_overlay(bytes(img_can), base_def)
assert res_can_default is not None

# 3. Corrupt VQBH CRC32 fails closed even when legacy MSCF markers are present.
img_corrupt = bytearray(img_reloc)
img_corrupt[0x0CE8DC:0x0CE8E0] = bytes.fromhex("000d2108")
img_corrupt[0x0D6800:0x0D6805] = b"MSCF\x02"
img_corrupt[0x0D681C:0x0D6820] = bytes.fromhex("a55a5aa5")
img_corrupt[default_anchor + len(blob_reloc) - 1] ^= 0xFF
res_corrupt = ov_prov.resolve_overlay(bytes(img_corrupt), base_def)
assert res_corrupt is not None

# 4. Valid VQBH claiming wrong layout_id fails closed without legacy fallback.
hdr_wrong = vqbh.VqBuildHeader(
    code_layout_id="jk00c",
    checksum_layout_id="sh7058_jk00c",
    features_mask=vqbh.mask_from_features(["map_switching"]),
    anchor_addr=default_anchor,
)
blob_wrong = vqbh.encode_vqbh(hdr_wrong)
img_wrong = bytearray(img_corrupt)
img_wrong[default_anchor : default_anchor + vqbh.VQBH_SLOT_SIZE] = b"\xff" * vqbh.VQBH_SLOT_SIZE
img_wrong[default_anchor : default_anchor + len(blob_wrong)] = blob_wrong
res_wrong = ov_prov.resolve_overlay(bytes(img_wrong), base_def)
assert res_wrong is not None

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "reloc_match_kind": res_reloc.match_kind,
            "reloc_patch_format": res_reloc.details.get("patch_format"),
            "reloc_features": list(res_reloc.details.get("features") or ()),
            "reloc_addrs_ok": expected_reloc_ok,
            "reloc_added_count": len(added_addrs),
            "reloc_lt_pool_base": lt_pm.get("pool_base"),
            "reloc_lt_pool_size": lt_pm.get("pool_size"),
            "reloc_lt_config_addr": lt_pm.get("config_addr"),
            "reloc_lt_base_can_id": lt_pm.get("base_can_id"),
            "reloc_allowed_windows": reloc_allowed_windows,
            "reloc_ms_details": reloc_ms_details,
            "can_match_kind": res_can.match_kind,
            "can_has_overlay": res_can.overlay is not None,
            "can_table_addrs": (
                {t.id: int(t.address) for t in res_can.overlay.added_tables}
                if res_can.overlay is not None
                else {}
            ),
            "can_patch_format": res_can.details.get("patch_format"),
            "can_vqbh_features": list(
                (res_can.details.get("vq_build_header") or {}).get("features") or ()
            ),
            "can_default_match_kind": res_can_default.match_kind,
            "can_default_has_overlay": res_can_default.overlay is not None,
            "corrupt_match_kind": res_corrupt.match_kind,
            "corrupt_has_overlay": res_corrupt.overlay is not None,
            "corrupt_patch_format": res_corrupt.details.get("patch_format"),
            "corrupt_warnings": list(res_corrupt.warnings),
            "wrong_has_overlay": res_wrong.overlay is not None,
            "wrong_patch_format": res_wrong.details.get("patch_format"),
            "wrong_warnings": list(res_wrong.warnings),
        }
    )
)
"""


def test_vq_vqbh_v2_relocated_overlay_can_only_and_corrupt_fail_closed(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify VQBH v2 relocated overlay sections, CAN-only header, and corrupt fail-closed."""
    if studio_bin is not None:
        msg = "Direct VQBH v2 overlay provider probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    stock_path = tmp_path / "jk08a_stock_vqbh_v2.bin"
    stock_path.write_bytes(_build_jk08a_rom())

    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _VQBH_V2_OVERLAY_PROBE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(stock_path)],
        timeout=60.0,
    )
    assert probe["reloc_match_kind"] == "patched"
    assert probe["reloc_patch_format"] == "vq_build_header"
    assert set(probe["reloc_features"]) == {"map_switching", "live_tuning"}
    assert probe["reloc_addrs_ok"] is True
    assert probe["reloc_added_count"] >= 60
    assert probe["reloc_lt_pool_base"] == 0xFFFF6600
    assert probe["reloc_lt_pool_size"] == 2560
    assert probe["reloc_lt_config_addr"] == 0x0E7400
    assert probe["reloc_lt_base_can_id"] == 0x6E0
    assert probe["reloc_allowed_windows"] == [
        [0x8200, 0x20000],
        [0x0E4000, 0x0E4080],
        [0x0E4100, 0x0E5100],
        [0x0E6000, 0x0E6080],
        [0x0E6100, 0x0E6140],
    ]
    assert probe["reloc_ms_details"].get("mspe") is True

    assert probe["can_match_kind"] == "patched"
    assert probe["can_has_overlay"] is True
    assert probe["can_table_addrs"] == {
        "patch:can_telemetry:enabled": 0x0F4803,
        "patch:can_telemetry:tick_divisor": 0x0F4806,
    }
    assert probe["can_patch_format"] == "vq_build_header"
    assert probe["can_vqbh_features"] == ["can_telemetry"]
    assert probe["can_default_match_kind"] == "known_stock"
    assert probe["can_default_has_overlay"] is False

    assert probe["corrupt_match_kind"] == "patched"
    assert probe["corrupt_has_overlay"] is False
    assert probe["corrupt_patch_format"] == "corrupt_vq_build_header"
    assert any("Corrupt or mismatched VQBH" in str(w) for w in probe["corrupt_warnings"])

    assert probe["wrong_has_overlay"] is False
    assert probe["wrong_patch_format"] == "corrupt_vq_build_header"
    assert any("jk00c" in str(w) for w in probe["wrong_warnings"])
