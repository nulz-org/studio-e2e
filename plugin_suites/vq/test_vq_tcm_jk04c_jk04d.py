"""E2E tests for RE5R05A Bosch MPC555 TCM (JK04C/JK04D) ROMs, checksums, and K-Line gating."""

from __future__ import annotations

import json
import struct
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import (
    _call_diag_tool_with_confirm,
    _parse_mcp_json,
    _run_studio_python_json,
    _virtual_kline_settings,
)
from plugin_suites.vq.test_vq_telemetry_presets_events import _wait_for_live_values, _wait_until
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    MPC555_BOOT_END,
    MPC555_INTERNAL_ID_ADDR,
    MPC555_ROM_SIZE,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    verify_tcm_mpc555_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_DIR = _ECU_PACK_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

_TCM_MIN_TABLE_COUNT = 118
_TCM_MIN_COBB_COUNT = 98
_TCM_MIN_DAC_COUNT = 20
_TCM_MIN_TYPE_COUNTS = {"1D": 47, "2D": 49, "3D": 20, "Switch": 2}
_TCM_EXPECTED_DOMAIN_COUNT = 22
_MIN_SHARD_COUNT = 35
_MIN_ROM_COUNT = 189

_TCM_CAN_TELEM_SWITCH_ID = "0x54EC5:TCM Engineering CAN Telemetry (0x25D / 0x25E) Switch"
_TCM_CAN_TELEM_SWITCH_ADDR = 0x054EC5
_TCM_CAVITATION_SWITCH_ID = "0x57072:TCM Pump Cavitation Line-Pressure Ceiling Switch"
_TCM_CAVITATION_SWITCH_ADDR = 0x057072
_TCM_VSS_FACTOR_1D_ID = "0x54F34:TCM Output-Shaft to Vehicle Speed Conversion Factor"
_TCM_VSS_FACTOR_1D_ADDR = 0x054F34
_TCM_SHIFT_PHASE_3D_ID = "0x558DC:TCM Shift Phase Matrix - Oncoming Normal D"
_TCM_SHIFT_PHASE_3D_ADDR = 0x0558DC
_TCM_PCB_OVERTEMP_DAC_2D_ID = "0x602C8:TCM PCB Over-Temperature vs Battery Voltage Derating"
_TCM_PCB_OVERTEMP_DAC_2D_ADDR = 0x0602C8
_COBB_BLOCK_CRC_OFFSET = 0x05FF7C
_DAC_BLOCK_CRC_OFFSET = 0x06FFFC


_PACK_AND_BOSCH_CHECKSUM_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz_studio_sdk import ChecksumError

vq_dir = Path(sys.argv[1])
jk04c_bytes = Path(sys.argv[2]).read_bytes()
jk04d_bytes = Path(sys.argv[3]).read_bytes()
jk08a_bytes = Path(sys.argv[4]).read_bytes()

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"

rom_paths = host.bundled_rom_definition_paths()
assert rom_paths, "nulz.vq registered no bundled ROM definition paths"
rom_defs_root = rom_paths[0]
index_doc = json.loads((rom_defs_root / "index.json").read_text(encoding="utf-8"))
shards = index_doc["shards"]
index_roms = [r for s in shards for r in s["roms"]]
jk04c_shard = next((s for s in shards if s["file"] == "jk04c.romdef.json"), None)

pack = load_definition_pack(rom_defs_root)
jk04c_def = pack.match_image(jk04c_bytes)
jk04d_def = pack.match_image(jk04d_bytes)
jk08a_def = pack.match_image(jk08a_bytes)
assert jk04c_def is not None and jk04d_def is not None and jk08a_def is not None

bosch = next((p for p in host.checksums.providers() if p.provider_id == "bosch-mpc555"), None)
tcm_flasher = host.flash_providers.get("nissan.tcm.re5r05a_mpc555")
assert bosch is not None and tcm_flasher is not None

rep_c = bosch.verify(jk04c_bytes, jk04c_def)
rep_d = bosch.verify(jk04d_bytes, jk04d_def)
flash_rep_c = tcm_flasher.verify_image_checksums(jk04c_bytes)
flash_rep_d = tcm_flasher.verify_image_checksums(jk04d_bytes)

# Repair a corrupted DAC end descriptor CRC (recomputed before full-block CRC).
desc_dirty = bytearray(jk04c_bytes)
desc_dirty[0x06FFFA] ^= 0xFF
desc_repaired_ok = bosch.recalculate(desc_dirty, jk04c_def) == jk04c_bytes

def _expect_checksum_error(buf, defn):
    try:
        bosch.recalculate(buf, defn)
    except ChecksumError as exc:
        return str(exc)
    return ""

err_size = _expect_checksum_error(jk04c_bytes[:0x60000], jk04c_def)

bad_sentinel = bytearray(jk04c_bytes)
bad_sentinel[0x060000] = 0xAA
err_sentinel = _expect_checksum_error(bad_sentinel, jk04c_def)

bad_peer = bytearray(jk04c_bytes)
bad_peer[0x060088:0x06008C] = b"\x00\x00\x00\x00"
err_peer = _expect_checksum_error(bad_peer, jk04c_def)

bad_ref = bytearray(jk04c_bytes)
bad_ref[0x060080:0x060088] = b"DAC99999"
bad_ref[0x06FFEC:0x06FFF4] = b"DAC99999"
err_ref = _expect_checksum_error(bad_ref, jk04c_def)

bad_boot = bytearray(jk04c_bytes)
bad_boot[0x002000] ^= 0x55
err_boot = _expect_checksum_error(bad_boot, jk04c_def)

payload = {
    "pack_format": index_doc.get("pack_format"),
    "shard_count": len(shards),
    "index_rom_count": len(index_roms),
    "loaded_rom_count": len(pack.roms),
    "jk04c_shard_roms": None if jk04c_shard is None else list(jk04c_shard["roms"]),
    "jk04c_xmlid": jk04c_def.rom_id.xmlid,
    "jk04d_xmlid": jk04d_def.rom_id.xmlid,
    "jk04c_checksum_module": jk04c_def.rom_id.checksum_module,
    "jk04d_checksum_module": jk04d_def.rom_id.checksum_module,
    "jk04c_table_count": len(jk04c_def.tables),
    "jk04d_table_count": len(jk04d_def.tables),
    "tables_identical": [t.id for t in jk04c_def.tables] == [t.id for t in jk04d_def.tables],
    "can_handle_c": bool(bosch.can_handle(jk04c_def)),
    "can_handle_d": bool(bosch.can_handle(jk04d_def)),
    "can_handle_jk08a": bool(bosch.can_handle(jk08a_def)),
    "verify_c": {
        "valid": bool(rep_c.valid),
        "layout_key": rep_c.layout_key,
        "provider_id": rep_c.provider_id,
        "domain_count": len(rep_c.domains),
    },
    "verify_d": {
        "valid": bool(rep_d.valid),
        "layout_key": rep_d.layout_key,
        "provider_id": rep_d.provider_id,
        "domain_count": len(rep_d.domains),
    },
    "flash_verify_c_ok": bool(flash_rep_c.valid and len(flash_rep_c.domains) == 22),
    "flash_verify_d_ok": bool(flash_rep_d.valid and len(flash_rep_d.domains) == 22),
    "desc_repaired_ok": bool(desc_repaired_ok),
    "errors": {
        "size": err_size,
        "sentinel": err_sentinel,
        "peer": err_peer,
        "ref_tag": err_ref,
        "bootloader": err_boot,
    },
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


_TCM_KLINE_SIBLING_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

kline_prov = host.transports.get("e2e-virtual-kline")
tcm_proto = host.protocols.get("nissan-tcm-kline")
tcm_flash = host.flash_providers.get("nissan.tcm.re5r05a_mpc555")
assert kline_prov is not None and tcm_proto is not None and tcm_flash is not None

kline_cfg = TransportConfig(
    provider_id="e2e-virtual-kline",
    interface="kline",
    channel=addr,
    bitrate=10400,
    listen_only=False,
)

cases = [
    ("jk04c_verified", "JK04C", "RX2339"),
    ("jk04d_verified", "JK04D", "RX2502"),
    ("cross_jk04d_rx2339", "JK04D", "RX2339"),
    ("cross_jk04c_rx2502", "JK04C", "RX2502"),
    ("unknown_jk05a", "JK05A", "RX9999"),
]
results = {}

with VirtualEcuControlClient.from_addr(addr) as ctrl, kline_prov.open(kline_cfg) as conn:
    for label, hw_id, cal_id in cases:
        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            hw_id=hw_id,
            cal_id=cal_id,
            allow_0xac=False,
            allow_0x2c=True,
            dids={"0x1101": "4B", "0x1107": "28"},  # vss_at=75 km/h, engine_speed=1280 RPM
        )
        sess = tcm_proto.create_session(conn, fast_poll_mode="auto")
        sess.open()
        try:
            info = sess.read_ecu_info()
            ctrl.command("set_tcm_kline_state", clear_logs=True)
            sess.select_parameters(("tcm:vss_at", "tcm:engine_speed"))
            sample = sess.poll_once()
            pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
        finally:
            sess.close()
        results[label] = {
            "part_number": info.part_number,
            "cal_id": info.cal_id,
            "values": dict(sample.values),
            "pdus": pdus,
        }

    # Verify NissanTcmFlashProvider.identify_ecu() on JK04D / RX2502.
    ctrl.command(
        "set_tcm_kline_state",
        clear_logs=True,
        hw_id="JK04D",
        cal_id="RX2502",
        tcm_rom_variant="JK04D",
    )
    jk04d_ident = tcm_flash.identify_ecu(conn)

payload = {
    "cases": results,
    "jk04d_flash_ident": {
        "ecu_id": jk04d_ident.ecu_id,
        "rom_id": jk04d_ident.rom_id,
        "mcu": jk04d_ident.mcu,
        "rom_size": jk04d_ident.rom_size,
        "extra": dict(jk04d_ident.extra),
    },
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def _call_mcp_read_all(
    mcp: McpHttpClient,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    page = _parse_mcp_json(mcp.call_tool(tool_name, arguments or {}))
    if "text" not in page or "nextOffset" not in page:
        return page
    chunks = [str(page["text"])]
    cursor = page
    while cursor.get("nextOffset") is not None:
        nxt = cursor["next"]
        cursor = _parse_mcp_json(mcp.call_tool(nxt["tool"], nxt["arguments"]))
        chunks.append(str(cursor["text"]))
    parsed = json.loads("".join(chunks))
    assert isinstance(parsed, dict)
    return parsed


def _extract_mcp_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP error response, got: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty error content: {result!r}"
    return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))


def _connection_mode(mcp: McpHttpClient) -> str:
    state = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
    return str(state.get("connection", {}).get("mode", ""))


def _wait_kline_disconnected(
    mcp: McpHttpClient,
    *,
    timeout: float = 10.0,
    description: str,
) -> None:
    _wait_until(
        lambda: (
            _connection_mode(mcp) != "protocol"
            and not bool(
                _parse_mcp_json(mcp.call_tool("list_diagnostic_targets"))["adapter"][
                    "live_bus_busy"
                ]
            )
        ),
        timeout=timeout,
        description=description,
    )


def test_vq_tcm_jk04c_and_jk04d_rom_session_and_bosch_checksums(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    jk04c_stock = build_tcm_mpc555_synthetic_rom("JK04C")
    jk04d_stock = build_tcm_mpc555_synthetic_rom("JK04D")
    assert len(jk04c_stock) == MPC555_ROM_SIZE
    assert len(jk04d_stock) == MPC555_ROM_SIZE

    jk04c_path = tmp_path / "jk04c_stock.bin"
    jk04d_path = tmp_path / "jk04d_stock.bin"
    jk04c_export_path = tmp_path / "jk04c_edited.bin"
    jk04d_export_path = tmp_path / "jk04d_edited.bin"
    jk04c_path.write_bytes(jk04c_stock)
    jk04d_path.write_bytes(jk04d_stock)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    host_info = client.get_plugin_host_info()
    checksum_ids = set(host_info["registries"]["checksums"])
    assert {"hitachi-sh705x", "nissan-std", "bosch-mpc555"} <= checksum_ids

    # 1. Open JK04C ROM session: verify partition-tagged tables and 22 Bosch MPC555 domains.
    open_c = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk04c_path)})
    )
    assert open_c["rom_id"] == "JK04C"
    assert open_c["memmodel"] == "MPC555"
    jk04c_table_count = int(open_c["table_count"])
    assert jk04c_table_count >= _TCM_MIN_TABLE_COUNT

    info_c = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info_c["loaded"] is True
    assert info_c["xmlid"] == "JK04C"
    cs_c = info_c["checksums"]
    assert isinstance(cs_c, dict)
    assert cs_c["all_ok"] is True
    assert cs_c["layout_key"] == "JK04C:bosch-mpc555"
    assert len(cs_c["domains"]) == _TCM_EXPECTED_DOMAIN_COUNT
    assert all(bool(d["ok"]) for d in cs_c["domains"])

    tables_c = _call_mcp_read_all(mcp, "list_rom_tables")
    assert int(tables_c["count"]) == jk04c_table_count
    c_rows = tables_c["tables"]
    assert len(c_rows) == jk04c_table_count
    cobb_rows = [r for r in c_rows if str(r["category"]).startswith("TCM [COBB0202] / ")]
    dac_rows = [r for r in c_rows if str(r["category"]).startswith("TCM [DAC14933] / ")]
    assert len(cobb_rows) >= _TCM_MIN_COBB_COUNT
    assert len(dac_rows) >= _TCM_MIN_DAC_COUNT
    assert len(cobb_rows) + len(dac_rows) == len(c_rows)
    type_counts = Counter(str(r["type"]) for r in c_rows)
    assert set(type_counts) >= set(_TCM_MIN_TYPE_COUNTS)
    for table_type, min_count in _TCM_MIN_TYPE_COUNTS.items():
        assert type_counts[table_type] >= min_count, (table_type, type_counts)

    # 2. Edit Switch, 1D, 3D (COBB0202) and 2D (DAC14933), check mismatches, export with recalc.
    rev = int(info_c["revision"])
    sw_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _TCM_CAN_TELEM_SWITCH_ID,
                "op": "set_switch",
                "state_name": "Enabled (100 Hz Live CAN 0x25D/0x25E)",
                "expected_revision": rev,
                "rationale": "E2E JK04C COBB0202 Switch toggle",
            },
        )
    )
    rev = int(sw_edit["revision"])

    scalar_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _TCM_VSS_FACTOR_1D_ID,
                "op": "set_cells",
                "expected_revision": rev,
                "rationale": "E2E JK04C COBB0202 1D scalar edit",
                "updates": [{"row": 0, "col": 0, "value": 3135}],
            },
        )
    )
    rev = int(scalar_edit["revision"])

    dac_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _TCM_PCB_OVERTEMP_DAC_2D_ID,
                "op": "set_cells",
                "expected_revision": rev,
                "rationale": "E2E JK04C DAC14933 2D edit",
                "updates": [{"row": 0, "col": 0, "value": 112}],
            },
        )
    )
    rev = int(dac_edit["revision"])

    map3d_edit = _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _TCM_SHIFT_PHASE_3D_ID,
                "op": "set_cells",
                "expected_revision": rev,
                "rationale": "E2E JK04C COBB0202 3D edit",
                "updates": [{"row": 0, "col": 1, "value": 30}],
            },
        )
    )
    assert int(map3d_edit["revision"]) > rev

    dirty_info = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    dirty_cs = dirty_info["checksums"]
    assert dirty_cs["all_ok"] is False
    bad_keys = {str(d["key"]) for d in dirty_cs["domains"] if not bool(d["ok"])}
    assert bad_keys == {"cobb_block_crc", "dac_block_crc"}

    export_c = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(jk04c_export_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E JK04C Bosch MPC555 checksum export",
            },
        )
    )
    assert export_c["exported"] is True
    assert export_c["checksums_recalculated"] is True
    assert export_c["checksums"]["valid"] is True

    exported_c = jk04c_export_path.read_bytes()
    assert len(exported_c) == MPC555_ROM_SIZE
    assert exported_c[:MPC555_BOOT_END] == jk04c_stock[:MPC555_BOOT_END]
    assert exported_c[_TCM_CAN_TELEM_SWITCH_ADDR] == 0x00
    assert struct.unpack_from(">H", exported_c, _TCM_VSS_FACTOR_1D_ADDR)[0] == 3135
    assert struct.unpack_from(">H", exported_c, _TCM_PCB_OVERTEMP_DAC_2D_ADDR)[0] == 152
    assert struct.unpack_from(">H", exported_c, _TCM_SHIFT_PHASE_3D_ADDR + 2)[0] == 30
    assert (
        exported_c[_COBB_BLOCK_CRC_OFFSET : _COBB_BLOCK_CRC_OFFSET + 2]
        != jk04c_stock[_COBB_BLOCK_CRC_OFFSET : _COBB_BLOCK_CRC_OFFSET + 2]
    )
    assert (
        exported_c[_DAC_BLOCK_CRC_OFFSET : _DAC_BLOCK_CRC_OFFSET + 2]
        != jk04c_stock[_DAC_BLOCK_CRC_OFFSET : _DAC_BLOCK_CRC_OFFSET + 2]
    )
    cs_verify_c = verify_tcm_mpc555_checksums(exported_c)
    assert cs_verify_c.valid is True, f"Exported JK04C invalid: {cs_verify_c.mismatches!r}"
    assert len(cs_verify_c.domains) == _TCM_EXPECTED_DOMAIN_COUNT

    # 3. Open exact-code sibling JK04D (inherits_tables_from JK04C) and export COBB0202 edit.
    open_d = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk04d_path)})
    )
    assert open_d["rom_id"] == "JK04D"
    assert open_d["memmodel"] == "MPC555"
    assert int(open_d["table_count"]) == jk04c_table_count

    info_d = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info_d["loaded"] is True
    assert info_d["xmlid"] == "JK04D"
    cs_d = info_d["checksums"]
    assert cs_d["all_ok"] is True
    assert cs_d["layout_key"] == "JK04D:bosch-mpc555"
    assert len(cs_d["domains"]) == _TCM_EXPECTED_DOMAIN_COUNT
    assert all(bool(d["ok"]) for d in cs_d["domains"])

    tables_d = _call_mcp_read_all(mcp, "list_rom_tables")
    assert [(r["id"], r["category"]) for r in tables_d["tables"]] == [
        (r["id"], r["category"]) for r in c_rows
    ]

    _parse_mcp_json(
        mcp.call_tool(
            "edit_rom_cells",
            {
                "table_id": _TCM_CAVITATION_SWITCH_ID,
                "op": "set_switch",
                "state_name": "Disabled",
                "expected_revision": int(info_d["revision"]),
                "rationale": "E2E JK04D COBB0202 Switch toggle",
            },
        )
    )
    export_d = _parse_mcp_json(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(jk04d_export_path),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E JK04D Bosch MPC555 checksum export",
            },
        )
    )
    assert export_d["exported"] is True
    assert export_d["checksums_recalculated"] is True
    assert export_d["checksums"]["valid"] is True

    exported_d = jk04d_export_path.read_bytes()
    assert len(exported_d) == MPC555_ROM_SIZE
    assert exported_d[:MPC555_BOOT_END] == jk04d_stock[:MPC555_BOOT_END]
    assert exported_d[MPC555_INTERNAL_ID_ADDR : MPC555_INTERNAL_ID_ADDR + 11] == b"JK04DRX2502"
    assert exported_d[_TCM_CAVITATION_SWITCH_ADDR : _TCM_CAVITATION_SWITCH_ADDR + 2] == b"\x00\x00"
    assert (
        exported_d[_COBB_BLOCK_CRC_OFFSET : _COBB_BLOCK_CRC_OFFSET + 2]
        != jk04d_stock[_COBB_BLOCK_CRC_OFFSET : _COBB_BLOCK_CRC_OFFSET + 2]
    )
    assert (
        exported_d[_DAC_BLOCK_CRC_OFFSET : _DAC_BLOCK_CRC_OFFSET + 2]
        == jk04d_stock[_DAC_BLOCK_CRC_OFFSET : _DAC_BLOCK_CRC_OFFSET + 2]
    )
    cs_verify_d = verify_tcm_mpc555_checksums(exported_d)
    assert cs_verify_d.valid is True, f"Exported JK04D invalid: {cs_verify_d.mismatches!r}"

    # 4. End-to-end fail-closed Bosch MPC555 export guardrails through Studio export_rom_bin.
    bad_boot = bytearray(jk04c_stock)
    bad_boot[0x002000] ^= 0x55
    bad_boot_path = tmp_path / "jk04c_bad_boot.bin"
    bad_boot_export = tmp_path / "jk04c_bad_boot_out.bin"
    bad_boot_path.write_bytes(bad_boot)

    open_bad_boot = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(bad_boot_path)})
    )
    assert open_bad_boot["rom_id"] == "JK04C"
    info_bad_boot = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info_bad_boot["checksums"]["all_ok"] is False
    boot_bad_keys = {
        str(d["key"]) for d in info_bad_boot["checksums"]["domains"] if not bool(d["ok"])
    }
    assert "bb_block_crc" in boot_bad_keys

    boot_err_text = _extract_mcp_error_text(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(bad_boot_export),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E fail-closed bootloader export guard",
            },
        )
    )
    assert "bb_block_crc" in boot_err_text
    assert not bad_boot_export.exists()

    bad_sentinel = bytearray(jk04c_stock)
    bad_sentinel[0x060000] = 0xAA
    bad_sentinel_path = tmp_path / "jk04c_bad_sentinel.bin"
    bad_sentinel_export = tmp_path / "jk04c_bad_sentinel_out.bin"
    bad_sentinel_path.write_bytes(bad_sentinel)

    open_bad_sentinel = _parse_mcp_json(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(bad_sentinel_path)})
    )
    assert open_bad_sentinel["rom_id"] == "JK04C"
    info_bad_sentinel = _parse_mcp_json(mcp.call_tool("get_rom_info"))
    assert info_bad_sentinel["checksums"]["all_ok"] is False
    sentinel_bad_keys = {
        str(d["key"]) for d in info_bad_sentinel["checksums"]["domains"] if not bool(d["ok"])
    }
    assert "dac_commit_zero" in sentinel_bad_keys

    sentinel_err_text = _extract_mcp_error_text(
        mcp.call_tool(
            "export_rom_bin",
            {
                "output_path": str(bad_sentinel_export),
                "recalculate_checksums": True,
                "overwrite": True,
                "rationale": "E2E fail-closed commit sentinel export guard",
            },
        )
    )
    assert "dac_commit_zero" in sentinel_err_text
    assert not bad_sentinel_export.exists()


def test_vq_tcm_sharded_pack_and_bosch_checksum_guardrails(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        pytest.skip("Direct BoschMpc555ChecksumProvider / sharded pack probe requires source")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    jk04c_bytes = build_tcm_mpc555_synthetic_rom("JK04C")
    jk04d_bytes = build_tcm_mpc555_synthetic_rom("JK04D")
    jk08a_bytes = build_vq_synthetic_rom("JK08A")

    c_path = tmp_path / "jk04c.bin"
    d_path = tmp_path / "jk04d.bin"
    e_path = tmp_path / "jk08a.bin"
    c_path.write_bytes(jk04c_bytes)
    d_path.write_bytes(jk04d_bytes)
    e_path.write_bytes(jk08a_bytes)

    probe = _run_studio_python_json(
        studio_dir,
        studio_python,
        _PACK_AND_BOSCH_CHECKSUM_PROBE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(c_path), str(d_path), str(e_path)],
        timeout=90.0,
    )

    assert probe["pack_format"] == "sharded-v1"
    assert probe["shard_count"] >= _MIN_SHARD_COUNT
    assert probe["index_rom_count"] >= _MIN_ROM_COUNT
    assert probe["loaded_rom_count"] == probe["index_rom_count"]
    assert isinstance(probe["jk04c_shard_roms"], list)
    assert {"JK04C", "JK04D"} <= set(probe["jk04c_shard_roms"])
    assert probe["jk04c_xmlid"] == "JK04C"
    assert probe["jk04d_xmlid"] == "JK04D"
    assert probe["jk04c_checksum_module"] == "bosch-mpc555"
    assert probe["jk04d_checksum_module"] == "bosch-mpc555"
    assert probe["jk04c_table_count"] >= _TCM_MIN_TABLE_COUNT
    assert probe["jk04d_table_count"] == probe["jk04c_table_count"]
    assert probe["tables_identical"] is True

    assert probe["can_handle_c"] is True
    assert probe["can_handle_d"] is True
    assert probe["can_handle_jk08a"] is False
    assert probe["verify_c"] == {
        "valid": True,
        "layout_key": "JK04C:bosch-mpc555",
        "provider_id": "bosch-mpc555",
        "domain_count": _TCM_EXPECTED_DOMAIN_COUNT,
    }
    assert probe["verify_d"] == {
        "valid": True,
        "layout_key": "JK04D:bosch-mpc555",
        "provider_id": "bosch-mpc555",
        "domain_count": _TCM_EXPECTED_DOMAIN_COUNT,
    }
    assert probe["flash_verify_c_ok"] is True
    assert probe["flash_verify_d_ok"] is True
    assert probe["desc_repaired_ok"] is True

    errors = probe["errors"]
    assert "expected 458752 bytes" in errors["size"]
    assert "commit sentinel dac_commit_zero" in errors["sentinel"]
    assert "block descriptor pair dac" in errors["peer"]
    assert "block descriptor pair dac" in errors["ref_tag"]
    assert "protected bootloader domain bb_block_crc" in errors["bootloader"]


def test_vq_tcm_kline_jk04d_verified_sram_0x2c_gating_and_flasher_id(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"

        if studio_bin is None:
            probe = _run_studio_python_json(
                studio_dir,
                studio_python,
                _TCM_KLINE_SIBLING_PROBE_SCRIPT,
                [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
                timeout=90.0,
            )
            cases = probe["cases"]
            for verified_key, exp_hw, exp_cal in (
                ("jk04c_verified", "JK04C", "RX2339"),
                ("jk04d_verified", "JK04D", "RX2502"),
            ):
                entry = cases[verified_key]
                assert entry["part_number"] == exp_hw
                assert entry["cal_id"] == exp_cal
                assert entry["values"] == {"tcm:vss_at": 75.0, "tcm:engine_speed": 1280.0}
                assert any(pdu.startswith("2CF0") for pdu in entry["pdus"]), entry
                assert "21F0" in entry["pdus"], entry

            for unverified_key in ("cross_jk04d_rx2339", "cross_jk04c_rx2502", "unknown_jk05a"):
                entry = cases[unverified_key]
                assert entry["values"] == {"tcm:vss_at": 75.0, "tcm:engine_speed": 1280.0}
                assert not any(pdu.startswith("2C") for pdu in entry["pdus"]), entry
                assert "21F0" not in entry["pdus"], entry
                assert "2211010401" in entry["pdus"], entry
                assert "2211070401" in entry["pdus"], entry

            ident = probe["jk04d_flash_ident"]
            assert ident["ecu_id"] == "JK04D"
            assert ident["rom_id"] == "JK04D_RX2502"
            assert ident["mcu"] == "MPC555"
            assert ident["rom_size"] == MPC555_ROM_SIZE
            assert ident["extra"].get("cal_header") == "DAC14933"

        # Out-of-process Studio live K-Line polling (works in both source and --studio-bin):
        # 1) Verified sibling (JK04D, RX2502) unlocks Bosch SID 0x2C / 0x21 0xF0 polling.
        # 2) Cross-paired (JK04D, RX2339) fails closed to individual SID 0x22 polling.
        proto_settings = _virtual_kline_settings(addr)
        proto_settings["connection"]["connect_mode"] = "protocol"
        proto_settings["connection"]["connect_target_id"] = "nissan.vq.tcm_kline"

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_tcm_kline_state",
                clear_logs=True,
                hw_id="JK04D",
                cal_id="RX2502",
                tcm_rom_variant="JK04D",
                allow_0xa2=True,
                allow_0xac=False,
                allow_0x2c=True,
                dids={"0x1101": "4B", "0x1107": "28"},  # vss_at=75 km/h, engine_speed=1280 RPM
            )

            kline_session = studio_launcher(
                demo=False,
                no_auto_connect=True,
                extra_plugin_dirs=(_ECU_PACK_DIR, vq_plugin_dir),
                extra_enabled_plugins=(_ECU_PACK_ID, _VQ_PLUGIN_ID),
                extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
                settings_overrides=proto_settings,
            )
            kline_client = kline_session.client
            kline_mcp = kline_session.mcp_http()
            kline_mcp.initialize()

            kline_client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: _connection_mode(kline_mcp) == "protocol",
                timeout=12.0,
                description="Studio enters protocol mode for nissan.vq.tcm_kline (JK04D/RX2502)",
            )
            _wait_for_live_values(
                kline_mcp,
                {"tcm:vss_at": (75.0, 0.5), "tcm:engine_speed": (1280.0, 1.0)},
                timeout=12.0,
            )
            kline_client.click({"ui_id": "shell.btn.connect"})
            _wait_kline_disconnected(
                kline_mcp,
                timeout=10.0,
                description="nissan.vq.tcm_kline disconnected and worker retired (JK04D/RX2502)",
            )
            jk04d_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
            assert "1A81" in jk04d_pdus, jk04d_pdus
            assert "1A84" in jk04d_pdus, jk04d_pdus
            assert any(pdu.startswith("2CF0") for pdu in jk04d_pdus), jk04d_pdus
            assert "21F0" in jk04d_pdus, jk04d_pdus

            # Negative case: cross-paired (JK04D, RX2339) must NOT issue 0x2C or 0x21 0xF0.
            ctrl.command(
                "set_tcm_kline_state",
                clear_logs=True,
                hw_id="JK04D",
                cal_id="RX2339",
                allow_0xac=False,
                allow_0x2c=True,
                dids={"0x1101": "50", "0x1107": "32"},  # vss_at=80 km/h, engine_speed=1600 RPM
            )
            kline_client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: _connection_mode(kline_mcp) == "protocol",
                timeout=12.0,
                description="Studio enters protocol mode for cross-paired JK04D/RX2339",
            )
            _wait_for_live_values(
                kline_mcp,
                {"tcm:vss_at": (80.0, 0.5), "tcm:engine_speed": (1600.0, 1.0)},
                timeout=12.0,
            )
            kline_client.click({"ui_id": "shell.btn.connect"})
            _wait_kline_disconnected(
                kline_mcp,
                timeout=10.0,
                description="nissan.vq.tcm_kline disconnected and worker retired (JK04D/RX2339)",
            )
            cross_pdus = ctrl.get_stats()["tcm_kline_pdu_log"]
            assert "1A81" in cross_pdus, cross_pdus
            assert "1A84" in cross_pdus, cross_pdus
            assert not any(pdu.startswith("2C") for pdu in cross_pdus), cross_pdus
            assert "21F0" not in cross_pdus, cross_pdus
            assert "2211010401" in cross_pdus, cross_pdus
            assert "2211070401" in cross_pdus, cross_pdus

            # One-shot K-Line DTC read against JK04D / RX2502 while disconnected.
            ctrl.command(
                "set_tcm_kline_state",
                clear_logs=True,
                hw_id="JK04D",
                cal_id="RX2502",
                allow_0xa2=True,
            )
            ctrl.set_dtcs(tcm_kline_dtcs=[[0x1757, 0x60]])
            kline_read = _call_diag_tool_with_confirm(
                kline_client,
                kline_mcp,
                "read_dtcs",
                {"target_id": "nissan.vq.tcm_kline", "rationale": "Read JK04D TCM K-Line DTCs"},
                allow_session=False,
            )
            assert kline_read["approved"] is True
            assert kline_read["protocol_id"] == "nissan-tcm-kline"
            assert any(d.get("code") == "P1757" for d in kline_read["dtcs"])
    finally:
        server.stop()


_TCM_FLASHER_FSM_PROBE_SCRIPT = r"""
import hashlib, json, sys
from pathlib import Path
from nulz.flashing.engine import FlashStateMachine
from nulz.flashing.types import FlashPolicy, expected_confirmation_token
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]
jk04c_stock = Path(sys.argv[4]).read_bytes()
backup_dir = Path(sys.argv[5])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
ecu_rec = load_dir_plugin(
    host,
    ecu_pack_dir,
    disabled=frozenset(),
    enabled=frozenset({"nulz.e2e.ecu_pack"}),
)
assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"

pack = load_definition_pack(host.bundled_rom_definition_paths()[0])
jk04c_def = pack.match_image(jk04c_stock)
assert jk04c_def is not None, "Bundled ROM defs failed to match JK04C"

bosch = next((p for p in host.checksums.providers() if p.provider_id == "bosch-mpc555"), None)
kline_prov = host.transports.get("e2e-virtual-kline")
tcm = host.flash_providers.get("nissan.tcm.re5r05a_mpc555")
assert bosch is not None and kline_prov is not None and tcm is not None

tcm.set_read_baudrate(125_000)
tcm.set_write_baudrate(125_000)

dac_dirty = bytearray(jk04c_stock)
dac_dirty[0x0602C8] ^= 0x05
dac_tuned = bosch.recalculate(dac_dirty, jk04c_def)

cobb_dirty = bytearray(dac_tuned)
cobb_dirty[0x054EC5] ^= 0x01
cobb_tuned = bosch.recalculate(cobb_dirty, jk04c_def)

abort_dirty = bytearray(cobb_tuned)
abort_dirty[0x0602C8] ^= 0x09
dac_abort = bosch.recalculate(abort_dirty, jk04c_def)

stock_sha = hashlib.sha256(jk04c_stock).hexdigest()
boot_sha = hashlib.sha256(jk04c_stock[:0x10000]).hexdigest()
dac_sha = hashlib.sha256(dac_tuned).hexdigest()
cobb_sha = hashlib.sha256(cobb_tuned).hexdigest()

kline_cfg = TransportConfig(
    provider_id="e2e-virtual-kline",
    interface="kline",
    channel=addr,
    bitrate=10400,
    listen_only=False,
)
machine = FlashStateMachine(checksum_registry=host.checksums)
pol_block = FlashPolicy(
    read_only=False,
    dry_run=False,
    allow_unqualified_write=True,
    require_checksum=True,
    require_rom_id_match=True,
    require_size_match=True,
    require_readback_backup=False,
    verify_after_write=False,
    require_confirmation_token=True,
    min_battery_voltage=11.5,
)
pol_block_backup = FlashPolicy(
    read_only=False,
    dry_run=False,
    allow_unqualified_write=True,
    require_checksum=True,
    require_rom_id_match=True,
    require_size_match=True,
    require_readback_backup=True,
    verify_after_write=False,
    require_confirmation_token=True,
    min_battery_voltage=11.5,
    backup_dir=backup_dir,
)
pol_recover = FlashPolicy(
    read_only=False,
    dry_run=False,
    allow_unqualified_write=True,
    require_checksum=True,
    require_rom_id_match=True,
    require_size_match=True,
    require_readback_backup=False,
    verify_after_write=True,
    require_confirmation_token=True,
    min_battery_voltage=11.5,
)


def _summary(outcome):
    return {
        "ok": bool(outcome.ok),
        "state": str(outcome.state),
        "bytes_transferred": int(outcome.bytes_transferred),
        "ecu_corrupted_possible": bool(outcome.ecu_corrupted_possible),
        "blocks_written": list(outcome.blocks_written),
        "detail": str(outcome.detail),
        "error": str(outcome.error),
    }


with VirtualEcuControlClient.from_addr(addr) as ctrl, kline_prov.open(kline_cfg) as kline_conn:
    ctrl.command("set_vbat", voltage=12.6)
    ctrl.command(
        "set_tcm_kline_state",
        pcb_temp_c=35.0,
        atf_temp_1_c=35.0,
        atf_temp_2_c=35.0,
        engine_rpm=0.0,
        battery_voltage_v=12.6,
        erase_pending_polls=0,
        sum16_pending_polls=0,
    )
    ident0 = tcm.identify_ecu(kline_conn)

    # 1. DAC14933 block write via FlashStateMachine (prime_reference + write_blocks + 125k 0x06).
    ctrl.command("set_tcm_kline_state", clear_logs=True)
    tok_dac = expected_confirmation_token(ident0.display_id, dac_sha)
    dac_out = machine.write_rom(
        tcm,
        kline_conn,
        dac_tuned,
        rom_definition=jk04c_def,
        policy=pol_block,
        confirmed=True,
        confirm_token=tok_dac,
        mode="block",
        reference_image=jk04c_stock,
    )
    st_dac = ctrl.get_stats()
    dac_state = {
        "outcome": _summary(dac_out),
        "flash_matches": st_dac["tcm_rom_sha256"] == dac_sha,
        "in_bootloader": bool(st_dac["tcm_in_bootloader"]),
        "erase_history": st_dac["tcm_erase_history"],
        "download_history": st_dac["tcm_download_history"],
        "baud_125k_used": (
            125_000 in st_dac["tcm_baud_history"]
            and "10850601E848" in st_dac["tcm_kline_pdu_log"]
        ),
        "flash_read_count": int(st_dac["tcm_flash_read_count"]),
    }

    # 2. COBB0202 block write with require_readback_backup=True (read_rom -> _last_read ->
    #    write_blocks) promotes cleanly to 384 KiB non-BL commit-last write.
    ctrl.command("set_tcm_kline_state", clear_logs=True)
    tok_cobb = expected_confirmation_token(ident0.display_id, cobb_sha)
    cobb_out = machine.write_rom(
        tcm,
        kline_conn,
        cobb_tuned,
        rom_definition=jk04c_def,
        policy=pol_block_backup,
        confirmed=True,
        confirm_token=tok_cobb,
        mode="block",
    )
    st_cobb = ctrl.get_stats()
    cobb_backup_path = cobb_out.backup_path
    cobb_state = {
        "outcome": _summary(cobb_out),
        "backup_path": "" if cobb_backup_path is None else str(cobb_backup_path),
        "backup_matches_pre_write": (
            cobb_backup_path is not None and cobb_backup_path.read_bytes() == dac_tuned
        ),
        "flash_read_count": int(st_cobb["tcm_flash_read_count"]),
        "flash_matches": st_cobb["tcm_rom_sha256"] == cobb_sha,
        "boot_untouched": st_cobb["tcm_boot_sha256"] == boot_sha,
        "in_bootloader": bool(st_cobb["tcm_in_bootloader"]),
        "erase_history": st_cobb["tcm_erase_history"],
        "download_history": st_cobb["tcm_download_history"],
    }

    # 3. Running engine preflight guard fails closed BEFORE sending SID 0x10 0x85.
    ctrl.command("set_tcm_kline_state", clear_logs=True, engine_rpm=900.0)
    koeo_out = machine.write_rom(
        tcm,
        kline_conn,
        dac_tuned,
        rom_definition=jk04c_def,
        policy=pol_block,
        confirmed=True,
        confirm_token=tok_dac,
        mode="block",
        reference_image=cobb_tuned,
    )
    st_koeo = ctrl.get_stats()
    koeo_state = {
        "outcome": _summary(koeo_out),
        "sent_10_85": any(p.startswith("1085") for p in st_koeo["tcm_kline_pdu_log"]),
        "erase_history": st_koeo["tcm_erase_history"],
        "flash_unchanged": st_koeo["tcm_rom_sha256"] == cobb_sha,
    }
    ctrl.command("set_tcm_kline_state", engine_rpm=0.0)

    # 4. Mid-transfer abort leaves commit sentinel erased -> resident BL -> recover_ecu + verify.
    ctrl.command("set_tcm_kline_state", abort_after_transfer_chunks=5)
    abort_sha = hashlib.sha256(dac_abort).hexdigest()
    tok_abort = expected_confirmation_token(ident0.display_id, abort_sha)
    abort_out = machine.write_rom(
        tcm,
        kline_conn,
        dac_abort,
        rom_definition=jk04c_def,
        policy=pol_block,
        confirmed=True,
        confirm_token=tok_abort,
        mode="block",
        reference_image=cobb_tuned,
    )
    sentinel_hex = ctrl.command("read_tcm_flash_slice", addr=0x060000, size=64)["data_hex"]
    sentinel_erased = sentinel_hex == ("FF" * 64)
    ctrl.command("set_tcm_kline_state", power_cycle=True, abort_after_transfer_chunks=None)
    bl_ident = tcm.identify_ecu(kline_conn)

    bl_token = expected_confirmation_token(
        bl_ident.display_id,
        stock_sha,
        operation="recovery",
    )
    rec_out = machine.recover_ecu(
        tcm,
        kline_conn,
        jk04c_stock,
        rom_definition=jk04c_def,
        policy=pol_recover,
        confirmed=True,
        confirm_token=bl_token,
    )
    assert rec_out.ok, f"FlashStateMachine.recover_ecu failed: {rec_out!r}"
    st_rec = ctrl.get_stats()
    recovery_state = {
        "abort_outcome": _summary(abort_out),
        "sentinel_erased": sentinel_erased,
        "bl_ident": {
            "ecu_id": bl_ident.ecu_id,
            "in_bootloader": bool(bl_ident.in_bootloader),
            "bootloader_hw": bl_ident.extra.get("bootloader_hw", ""),
        },
        "recover_outcome": _summary(rec_out),
        "flash_restored": st_rec["tcm_rom_sha256"] == stock_sha,
        "in_bootloader_after": bool(st_rec["tcm_in_bootloader"]),
    }

    # 5. Direct read_sram() (26 KiB) and reboot_ecu() (SID 0x11 0x01) on recovered Application TCM.
    ctrl.command(
        "set_tcm_kline_state",
        sram={
            "0x3F9800": b"GS19_E2E_SRAM_OK".hex().upper(),
            "0x3FFFF8": b"TAIL_555".hex().upper(),
        },
    )
    sram_bytes = tcm.read_sram(kline_conn)
    reboot_res = tcm.reboot_ecu(kline_conn)
    st_reboot = ctrl.get_stats()

payload = {
    "dac": dac_state,
    "cobb": cobb_state,
    "koeo": koeo_state,
    "recovery": recovery_state,
    "sram": {
        "length": len(sram_bytes),
        "head": sram_bytes[:16].decode("ascii", errors="replace"),
        "tail": sram_bytes[-8:].decode("ascii", errors="replace"),
    },
    "reboot": {
        "ok": bool(reboot_res.ok),
        "ecu_modified": bool(reboot_res.ecu_modified),
        "detail": str(reboot_res.detail),
        "in_bootloader": bool(st_reboot["tcm_in_bootloader"]),
    },
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def test_vq_tcm_mpc555_flash_state_machine_write_recovery_and_reboot(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify FlashStateMachine <-> NissanTcmFlashProvider flows over e2e-virtual-kline."""
    if studio_bin is not None:
        reason = (
            "Direct FlashStateMachine <-> NissanTcmFlashProvider probe requires source checkout"
        )
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    jk04c_stock = build_tcm_mpc555_synthetic_rom("JK04C")
    stock_path = tmp_path / "jk04c_stock_fsm.bin"
    backup_dir = tmp_path / "tcm_backups"
    backup_dir.mkdir()
    stock_path.write_bytes(jk04c_stock)

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _TCM_FLASHER_FSM_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                addr,
                str(stock_path),
                str(backup_dir),
            ],
            timeout=180.0,
        )
    finally:
        server.stop()

    dac = probe["dac"]
    assert dac["outcome"]["ok"] is True, dac
    assert dac["outcome"]["state"] == "complete"
    assert dac["outcome"]["ecu_corrupted_possible"] is False
    assert dac["outcome"]["blocks_written"] == [12, 13]
    assert dac["flash_matches"] is True
    assert dac["in_bootloader"] is False
    assert dac["erase_history"] == [[0x060000, 0x06FFFF]]
    assert dac["download_history"] == [[0x060080, 65_408, 0], [0x060000, 64, 0]]
    assert dac["baud_125k_used"] is True
    assert dac["flash_read_count"] <= 4

    cobb = probe["cobb"]
    assert cobb["outcome"]["ok"] is True, cobb
    assert cobb["outcome"]["state"] == "complete"
    assert cobb["outcome"]["ecu_corrupted_possible"] is False
    assert cobb["backup_path"]
    assert Path(cobb["backup_path"]).is_file()
    assert cobb["backup_matches_pre_write"] is True
    assert 7_000 <= cobb["flash_read_count"] <= 8_000
    assert cobb["flash_matches"] is True
    assert cobb["boot_untouched"] is True
    assert cobb["in_bootloader"] is False
    assert cobb["erase_history"] == [[0x010000, 0x06FFFF]]
    assert cobb["download_history"] == [
        [0x010080, 327_424, 0],
        [0x060080, 65_408, 0],
        [0x060000, 64, 0],
        [0x05FF80, 64, 0],
        [0x010000, 64, 0],
    ]

    koeo = probe["koeo"]
    assert koeo["outcome"]["ok"] is False
    assert koeo["outcome"]["ecu_corrupted_possible"] is False
    assert "engine must be off" in f"{koeo['outcome']['error']} {koeo['outcome']['detail']}".lower()
    assert koeo["sent_10_85"] is False
    assert koeo["erase_history"] == []
    assert koeo["flash_unchanged"] is True

    rec = probe["recovery"]
    assert rec["abort_outcome"]["ok"] is False
    assert rec["abort_outcome"]["ecu_corrupted_possible"] is True
    assert rec["sentinel_erased"] is True
    assert rec["bl_ident"]["in_bootloader"] is True
    assert rec["bl_ident"]["ecu_id"] == "BB020209"
    assert rec["bl_ident"]["bootloader_hw"] == "BOSCH GS19 MPC555 CC_OFF"
    assert rec["recover_outcome"]["ok"] is True, rec
    assert rec["recover_outcome"]["state"] == "complete"
    assert rec["recover_outcome"]["ecu_corrupted_possible"] is False
    assert rec["flash_restored"] is True
    assert rec["in_bootloader_after"] is False

    assert probe["sram"] == {
        "length": 0x6800,
        "head": "GS19_E2E_SRAM_OK",
        "tail": "TAIL_555",
    }
    assert probe["reboot"]["ok"] is True
    assert probe["reboot"]["ecu_modified"] is False
    assert probe["reboot"]["in_bootloader"] is False
    assert "SID 0x11 0x01" in probe["reboot"]["detail"]


_TCM_KLINE_TIMEOUT_FLOOR_AND_3E_PROBE_SCRIPT = r"""
import importlib, json, sys, time
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

kline_prov = host.transports.get("e2e-virtual-kline")
tcm_proto = host.protocols.get("nissan-tcm-kline")
assert kline_prov is not None and tcm_proto is not None

tcm_mod = importlib.import_module(type(tcm_proto).__module__)
kwp_mod = importlib.import_module(f"{tcm_mod.__package__}.kwp2000_kline")
KwpKlineTimeoutError = kwp_mod.KwpKlineTimeoutError
kline_wire_timeout_floor = kwp_mod.kline_wire_timeout_floor


class _DelayedKlineConn:
    def __init__(self, inner):
        self._inner = inner
        self.delay_s = 0.0
        self._ready_at = 0.0
        self.delayed_slices = 0
        self.config = inner.config

    @property
    def is_open(self):
        return self._inner.is_open

    def open(self):
        return self._inner.open()

    def close(self):
        return self._inner.close()

    def write_bytes(self, data, *, strip_echo=True):
        self._ready_at = (time.monotonic() + self.delay_s) if self.delay_s > 0.0 else 0.0
        return self._inner.write_bytes(data, strip_echo=strip_echo)

    def read_bytes(self, size, timeout_s=0.2):
        now = time.monotonic()
        if self._ready_at > now:
            req_t = max(0.0, float(timeout_s))
            wait_s = min(req_t, self._ready_at - now)
            time.sleep(wait_s)
            self.delayed_slices += 1
            if time.monotonic() < self._ready_at:
                return b""
            rem = max(0.05, req_t - wait_s)
            return self._inner.read_bytes(size, timeout_s=rem)
        return self._inner.read_bytes(size, timeout_s=timeout_s)

    def flush(self):
        return self._inner.flush()

    def fast_init(self, request=None):
        return self._inner.fast_init(request=request)

    def set_baudrate(self, baudrate):
        return self._inner.set_baudrate(baudrate)


kline_cfg = TransportConfig(
    provider_id="e2e-virtual-kline",
    interface="kline",
    channel=addr,
    bitrate=10400,
    listen_only=False,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, kline_prov.open(kline_cfg) as raw_conn:
    spy = _DelayedKlineConn(raw_conn)

    # 1. Cold poll_once(timeout_s=0.35) with 0.45s wire delay: fails if floor < 0.45s.
    ctrl.command(
        "set_tcm_kline_state",
        clear_logs=True,
        hw_id="JK04C",
        cal_id="RX2339",
        allow_0xac=True,
        allow_0x2c=True,
        drop_0xac=False,
        allow_0x3e=True,
        dids={"0x1101": "4B", "0x1107": "28"},
    )
    sess = tcm_proto.create_session(spy, fast_poll_mode="auto", timeout_s=1.2)
    sess.open()
    try:
        sess.select_parameters(("tcm:vss_at", "tcm:engine_speed"))
        spy.delay_s = 0.45
        t_cold = time.monotonic()
        sample_cold = sess.poll_once(timeout_s=0.35)
        cold_elapsed_s = time.monotonic() - t_cold
        spy.delay_s = 0.0
        cold_pdus = list(ctrl.get_stats()["tcm_kline_pdu_log"])
        cold_delayed_slices = spy.delayed_slices
        wire_floor_2b = kline_wire_timeout_floor(2, baudrate=10400)

        # 2. Drop 0xAC/0x21 monitor while SID 0x3E stays live -> probes 3E, skips 0x81, falls back.
        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            drop_0xac=True,
            allow_0x3e=True,
        )
        sample_fb = sess.poll_once(timeout_s=0.35)
        fb_pdus = list(ctrl.get_stats()["tcm_kline_pdu_log"])
    finally:
        sess.close()

    # 3. Drop both 0xAC and SID 0x3E (dead link) -> raises KwpKlineTimeoutError & invalidates,
    #    then recovers cleanly with fresh 0x81 once link returns.
    ctrl.command(
        "set_tcm_kline_state",
        clear_logs=True,
        drop_0xac=True,
        allow_0x3e=False,
    )
    sess_dead = tcm_proto.create_session(spy, fast_poll_mode="auto", timeout_s=0.8)
    sess_dead.open()
    dead_timed_out = False
    try:
        sess_dead.select_parameters(("tcm:vss_at", "tcm:engine_speed"))
        try:
            sess_dead.poll_once(timeout_s=0.35)
        except KwpKlineTimeoutError:
            dead_timed_out = True
        dead_pdus = list(ctrl.get_stats()["tcm_kline_pdu_log"])

        ctrl.command(
            "set_tcm_kline_state",
            clear_logs=True,
            drop_0xac=False,
            allow_0x3e=True,
        )
        sample_rec = sess_dead.poll_once(timeout_s=0.35)
        rec_pdus = list(ctrl.get_stats()["tcm_kline_pdu_log"])
    finally:
        sess_dead.close()

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "cold_values": dict(sample_cold.values),
            "cold_pdus": cold_pdus,
            "cold_elapsed_s": cold_elapsed_s,
            "cold_delayed_slices": cold_delayed_slices,
            "wire_floor_2b": wire_floor_2b,
            "fb_values": dict(sample_fb.values),
            "fb_pdus": fb_pdus,
            "dead_timed_out": dead_timed_out,
            "dead_pdus": dead_pdus,
            "rec_values": dict(sample_rec.values),
            "rec_pdus": rec_pdus,
        }
    )
)
"""


def test_vq_tcm_kline_poll_timeout_floor_and_sid3e_liveness_probe(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify nissan-tcm-kline KWP2000 timeout floor and SID 0x3E liveness fallback/invalidation."""
    if studio_bin is not None:
        reason = "Direct nissan-tcm-kline KWP2000 timeout-floor probe requires studio_python"
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _TCM_KLINE_TIMEOUT_FLOOR_AND_3E_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                f"{server.host}:{server.port}",
            ],
            timeout=90.0,
        )
    finally:
        server.stop()

    assert probe["cold_values"]["tcm:vss_at"] == pytest.approx(75.0, abs=0.5)
    assert probe["cold_values"]["tcm:engine_speed"] == pytest.approx(1280.0, abs=1.0)
    assert probe["cold_pdus"][0] == "81"
    assert probe["wire_floor_2b"] >= 0.70
    assert probe["cold_delayed_slices"] >= 2 and probe["cold_elapsed_s"] >= 0.45

    # Responsive link on 0xAC/0x21 timeout: probes SID 0x3E, skips 0x81, falls back to 2C/22.
    assert "3E" in probe["fb_pdus"], probe["fb_pdus"]
    assert "81" not in probe["fb_pdus"], probe["fb_pdus"]
    assert any(pdu.startswith(("2C", "22")) for pdu in probe["fb_pdus"]), probe["fb_pdus"]
    assert probe["fb_values"]["tcm:vss_at"] == pytest.approx(75.0, abs=0.5)
    assert probe["fb_values"]["tcm:engine_speed"] == pytest.approx(1280.0, abs=1.0)

    # Dead link (both 0xAC and 0x3E silent): raises KwpKlineTimeoutError and re-inits on recovery.
    assert probe["dead_timed_out"] is True
    assert "3E" in probe["dead_pdus"], probe["dead_pdus"]
    assert probe["rec_pdus"][0] == "81", probe["rec_pdus"]
    assert probe["rec_values"]["tcm:vss_at"] == pytest.approx(75.0, abs=0.5)
