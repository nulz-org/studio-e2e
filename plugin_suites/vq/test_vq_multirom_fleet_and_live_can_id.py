"""E2E tests for VQ MultiROM fleet (14 ROMs), lazy patch-pack shards, stamping, and base_can_id."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tomllib
import zipfile
from typing import TYPE_CHECKING

import pytest

from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json
from plugin_suites.vq.vq_rom_fixture import build_vq_synthetic_rom

if TYPE_CHECKING:
    from pathlib import Path

    from plugin_suites._conformance.packaging import ResolvedPluginPackage

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"


_LAZY_SHARDS_AND_PER_ROM_CHECKSUM_SCRIPT = r"""
import hashlib
import importlib
import json
import os
import shutil
import sys
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin, load_zip_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image

vq_dir = Path(sys.argv[1])
stock_jk_path = Path(sys.argv[2])
work_dir = Path(sys.argv[3])
stamped_zip_path = Path(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None

out = {}

# 1. If a stamped ZIP was built (checkout mode), load it via load_zip_plugin and check version.
if stamped_zip_path is not None:
    zh = create_plugin_host(
        include_dbc=False,
        include_flashers=False,
        include_subaru=False,
        include_entry_points=False,
    )
    zrec = load_zip_plugin(zh, stamped_zip_path, disabled=frozenset())
    assert zrec.state == "loaded", f"Stamped ZIP load failed: {zrec.error}"
    zprov = zh.rom_overlay_providers.get("nulz.vq.patch_overlays")
    assert zprov is not None
    zpkg = importlib.import_module(type(zprov).__module__.rsplit(".", 1)[0] + ".plugin")
    out["stamped_runtime_version"] = str(zrec.manifest.version)
    out["stamped_module_version"] = str(getattr(zpkg, "VQ_PLUGIN_VERSION", ""))
    zh.unload_plugin("nulz.vq")

# 2. Lazy patch-pack shard reading: 0 shard reads on stock ROM, 1 matched shard read on patched ROM.
host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", rec.error

res_prov = host.rom_image_resolvers.get("nulz.vq.rom_resolver")
ov_prov = host.rom_overlay_providers.get("nulz.vq.patch_overlays")
assert res_prov is not None and ov_prov is not None
pkg_name = type(ov_prov).__module__.rsplit(".", 1)[0]
dp_mod = importlib.import_module(f"{pkg_name}.data_pack")
vqbh = importlib.import_module(f"{pkg_name}.vq_rom_builder.vqbh")
err_mod = importlib.import_module(f"{pkg_name}.vq_rom_builder.errors")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

pp_reads = []
full_pp_reads = []
rom_def_reads = []
orig_pp = dp_mod.VqDataPack.load_patch_pack_shard
orig_full_pp = dp_mod.VqDataPack.load_patch_pack
orig_rd = dp_mod.VqDataPack.load_rom_def_entry

def _spy_pp(self, layout_id, *, index_doc=None):
    pp_reads.append(str(layout_id))
    return orig_pp(self, layout_id, index_doc=index_doc)

def _spy_full_pp(self):
    full_pp_reads.append("load_patch_pack")
    return orig_full_pp(self)

def _spy_rd(self, xmlid):
    rom_def_reads.append(str(xmlid))
    return orig_rd(self, xmlid)

dp_mod.VqDataPack.load_patch_pack_shard = _spy_pp
dp_mod.VqDataPack.load_patch_pack = _spy_full_pp
dp_mod.VqDataPack.load_rom_def_entry = _spy_rd
try:
    # Fresh overlay provider instance ensures clean shard cache for spy verification.
    ov_mod = importlib.import_module(type(ov_prov).__module__)
    fresh_ov = ov_mod.VqRomDefinitionOverlayProvider(
        data_pack=dp_mod.load_data_pack(vq_dir / "data")
    )
    stock_raw = stock_jk_path.read_bytes()
    base_jk = pack.match_image(stock_raw)
    assert base_jk is not None and base_jk.rom_id.xmlid == "JK08A"

    # Stock ROM: 0 patch-pack shard reads, 0 eager full reads, 0 rom-def reads.
    r_stock = fresh_ov.resolve_overlay(stock_raw, base_jk)
    assert r_stock is not None and r_stock.match_kind == "known_stock" and r_stock.overlay is None
    out["stock_pp_reads"] = list(pp_reads)
    out["stock_full_pp_reads"] = list(full_pp_reads)
    out["stock_rom_def_reads"] = list(rom_def_reads)

    # Patched VQBH v2 JK08A: exactly 1 lazy shard read ["7mfk"], cached on repeat.
    shard_7mfk = json.loads(
        (vq_dir / "data" / "patch-pack" / "7mfk.json").read_text(encoding="utf-8")
    )
    secs_7mfk = shard_7mfk["overlay_descriptor"]["sections"]
    can_s = secs_7mfk["CAN_CFG"]
    hdr_jk = vqbh.VqBuildHeader(
        code_layout_id="7mfk",
        checksum_layout_id="sh7058_7mfkavn86",
        features_mask=vqbh.mask_from_features(["can_telemetry"]),
        base_xmlid="JK08A",
        sections=(vqbh.SectionEntry("CAN_CFG", int(can_s["base"]), int(can_s["size"])),),
        base_can_id=0x6F0,
        anchor_addr=0x0E1A00,
    )
    patched_jk = bytearray(stock_raw)
    blob = vqbh.encode_vqbh(hdr_jk)
    patched_jk[0x0E1A00 : 0x0E1A00 + len(blob)] = blob
    r_pat1 = fresh_ov.resolve_overlay(bytes(patched_jk), base_jk)
    assert r_pat1 is not None and r_pat1.match_kind == "patched" and r_pat1.overlay is not None
    out["patched_pp_reads_first"] = list(pp_reads)
    out["patched_full_pp_reads"] = list(full_pp_reads)
    r_pat2 = fresh_ov.resolve_overlay(bytes(patched_jk), base_jk)
    assert r_pat2 is not None and r_pat2.match_kind == "patched"
    out["patched_pp_reads_repeat"] = list(pp_reads)
finally:
    dp_mod.VqDataPack.load_patch_pack_shard = orig_pp
    dp_mod.VqDataPack.load_patch_pack = orig_full_pp
    dp_mod.VqDataPack.load_rom_def_entry = orig_rd

# 3. Tamper detection: flipping a byte in 7mfk.json fails closed with shard_sha256 mismatch.
tamper_data = work_dir / "tamper_data"
shutil.copytree(vq_dir / "data", tamper_data)
shard_p = tamper_data / "patch-pack" / "7mfk.json"
shard_doc = json.loads(shard_p.read_text(encoding="utf-8"))
shard_doc["generated_by"] = "tampered-e2e"
shard_p.write_text(json.dumps(shard_doc), encoding="utf-8")
tamper_dp = dp_mod.load_data_pack(tamper_data)
tamper_err = ""
try:
    tamper_dp.load_patch_pack_shard("7mfk")
except err_mod.RomBuilderError as exc:
    tamper_err = str(exc)
out["tamper_err"] = tamper_err

# 4. Per-ROM VQBH checksum resolution on 1pn5a: 1PP9A (sh7059_1pp9a) OK vs sh7059_1pn5a mismatch.
custom_data = work_dir / "custom_1pn5a_data"
shutil.copytree(vq_dir / "data", custom_data)
rom_1pp9a = bytearray(b"\xff" * 0x180000)
rom_1pp9a[0x8000] = 0xF0
rom_1pp9a[0x8080] = 0xF0
rom_1pp9a[len(rom_1pp9a) - 0x7C : len(rom_1pp9a) - 0x78] = b"NHU\xf9"
id_bytes = b"11PP9A00000"
rom_1pp9a[0x8204 : 0x8204 + len(id_bytes)] = id_bytes
rom_1pp9a[0x820F : 0x820F + len(id_bytes)] = id_bytes
res_mod = importlib.import_module(type(res_prov).__module__)
id_mod = importlib.import_module(f"{pkg_name}.vq_rom_builder.identify")
orig_cat = res_prov._ensure_catalog()
lay_1pn5a = orig_cat.code_layouts["1pn5a"]
code_fp = id_mod.compute_code_fingerprint(bytes(rom_1pp9a), lay_1pn5a.fingerprint_spec)
low_fp = id_mod.compute_low_rom_fingerprint(bytes(rom_1pp9a), lay_1pn5a.fingerprint_spec)

rom_idx_p = custom_data / "rom-defs" / "index.json"
rom_idx = json.loads(rom_idx_p.read_text(encoding="utf-8"))
for cl in rom_idx["code_layouts"]:
    if cl["code_layout_id"] == "1pn5a":
        cl["code_fingerprint_sha256"] = code_fp
        cl["low_rom_fingerprint_sha256"] = low_fp
rom_idx_p.write_text(json.dumps(rom_idx), encoding="utf-8")

pp_idx_p = custom_data / "patch-pack" / "index.json"
pp_idx = json.loads(pp_idx_p.read_text(encoding="utf-8"))
pp_idx["layouts"]["1pn5a"]["fingerprint"]["code_fingerprint_sha256"] = code_fp
pp_idx["layouts"]["1pn5a"]["fingerprint"]["low_rom_fingerprint_sha256"] = low_fp
pp_idx_p.write_text(json.dumps(pp_idx), encoding="utf-8")

shard_1pn5a = json.loads((custom_data / "patch-pack" / "1pn5a.json").read_text(encoding="utf-8"))
can_sec = shard_1pn5a["overlay_descriptor"]["sections"]["CAN_CFG"]
anchor_1pn5a = int(pp_idx["layouts"]["1pn5a"]["header_anchor_addr"])

def _embed_1pp9a(cs_layout_id):
    img = bytearray(rom_1pp9a)
    hdr = vqbh.VqBuildHeader(
        code_layout_id="1pn5a",
        checksum_layout_id=cs_layout_id,
        features_mask=vqbh.mask_from_features(["can_telemetry"]),
        base_xmlid="1PP9A",
        sections=(vqbh.SectionEntry("CAN_CFG", int(can_sec["base"]), int(can_sec["size"])),),
        base_can_id=0x6F0,
        anchor_addr=anchor_1pn5a,
    )
    b = vqbh.encode_vqbh(hdr)
    img[anchor_1pn5a : anchor_1pn5a + len(b)] = b
    return bytes(img)

custom_dp = dp_mod.load_data_pack(custom_data)
custom_res = res_mod.VqRomImageResolver(data_pack=custom_dp)
img_ok = _embed_1pp9a("sh7059_1pp9a")
img_bad = _embed_1pp9a("sh7059_1pn5a")
r_ok = custom_res.resolve_image(img_ok)
r_bad = custom_res.resolve_image(img_bad)
cat = custom_res._ensure_catalog()
diag_bad = id_mod.classify_rom_image(img_bad, cat)
out["per_rom_1pp9a"] = {
    "ok_match_kind": r_ok.match_kind if r_ok else None,
    "ok_base_xmlid": r_ok.base_xmlid if r_ok else None,
    "ok_cs_layout": r_ok.checksum_layout_id if r_ok else None,
    "bad_is_none": r_bad is None,
    "bad_reject_reason": diag_bad.reject_reason,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(out))
"""


_FLEET_14_ROMS_PROBE_SCRIPT = r"""
import importlib
import json
import struct
import sys
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image

vq_dir = Path(sys.argv[1])
host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", rec.error

ov_prov = host.rom_overlay_providers.get("nulz.vq.patch_overlays")
cs_prov = next(p for p in host.checksums.providers() if p.provider_id == "hitachi-sh705x")
assert ov_prov is not None and cs_prov is not None
pkg_name = type(ov_prov).__module__.rsplit(".", 1)[0]
vqbh = importlib.import_module(f"{pkg_name}.vq_rom_builder.vqbh")
mb_mod = importlib.import_module(f"{pkg_name}.vq_rom_builder.mailbox")
fg_mod = importlib.import_module(f"{pkg_name}.vq_rom_builder.feature_graph")
err_mod = importlib.import_module(f"{pkg_name}.vq_rom_builder.errors")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

pp_dir = vq_dir / "data" / "patch-pack"
pp_idx = json.loads((pp_dir / "index.json").read_text(encoding="utf-8"))
by_xmlid = {d.rom_id.xmlid: d for d in pack.roms}
layout_by_rom = {}
for lid, lay in pp_idx["layouts"].items():
    for rid in lay["roms"]:
        layout_by_rom[rid] = (lid, lay)

def _build_stock(rom_def):
    size = int(rom_def.rom_id.file_size)
    buf = bytearray(b"\xff" * size)
    buf[0x8000] = 0xF0
    buf[0x8080] = 0xF0
    buf[size - 0x7C : size - 0x78] = b"NHU\xf9"
    tag = f"1{rom_def.rom_id.xmlid}00000".encode("ascii")
    buf[0x8204 : 0x8204 + len(tag)] = tag
    buf[0x820F : 0x820F + len(tag)] = tag
    if size == 0x180000:
        # Seed valid SH7059 boot_sum16 before full domain recalculation.
        boot_sum = sum(struct.unpack_from(">12287H", buf, 0)) & 0xFFFF
        struct.pack_into(">H", buf, 0x5FFE, boot_sum)
    recal = cs_prov.recalculate(bytes(buf), rom_def)
    return bytes(recal)

def _build_vqbh_ms_ct(
    stock_raw, rom_def, lid, lay, shard_doc, *, include_lt=False, base_can_id=0x6F0
):
    ov_lay = shard_doc["overlay_descriptor"]
    secs_map = ov_lay["sections"]
    want_secs = ["MS_SLOTS", "MS_SLOTS_ALT", "MS_CFG", "MS_PE", "CAN_CFG"]
    for extra in ("MS_SLOTS_CVTC", "MS_SLOTS_IGN_STATE"):
        if extra in secs_map:
            want_secs.append(extra)
    feats = ["map_switching", "can_telemetry", "mspe"]
    lt_pool_base = 0
    lt_pool_size = 0
    if include_lt:
        feats.append("live_tuning")
        want_secs.append("LT_CFG")
        lt_pool_base = 0xFFFF1180
        lt_pool_size = 16384
    entries = tuple(
        vqbh.SectionEntry(s, int(secs_map[s]["base"]), int(secs_map[s]["size"]))
        for s in want_secs
        if s in secs_map
    )
    anchor = int(lay["header_anchor_addr"])
    cs_id = str(lay["checksum_layout_by_rom"][rom_def.rom_id.xmlid])
    hdr = vqbh.VqBuildHeader(
        code_layout_id=lid,
        checksum_layout_id=cs_id,
        features_mask=vqbh.mask_from_features(feats),
        base_xmlid=rom_def.rom_id.xmlid,
        sections=entries,
        lt_pool_ram_base=lt_pool_base,
        lt_pool_size=lt_pool_size,
        base_can_id=base_can_id,
        anchor_addr=anchor,
    )
    img = bytearray(stock_raw)
    blob = vqbh.encode_vqbh(hdr)
    img[anchor : anchor + len(blob)] = blob
    return bytes(cs_prov.recalculate(bytes(img), rom_def))

sample_roms = [
    "1NB0A",
    "1CJ1B",
    "1NH0C",
    "1UV1B",
    "1ME3B",
    "1PN5A",
    "1PP9A",
    "JL20A",
    "EY00E",
    "JL26B",
    "3WJ0C",
    "3WJ5C",
    "6WA0B",
    "6WA5B",
]
shard_cache = {}
fleet_out = {}
for xmlid in sample_roms:
    rom_def = by_xmlid[xmlid]
    lid, lay = layout_by_rom[xmlid]
    if lid not in shard_cache:
        shard_cache[lid] = json.loads((pp_dir / f"{lid}.json").read_text(encoding="utf-8"))
    shard_doc = shard_cache[lid]
    stock_raw = _build_stock(rom_def)
    stock_cs_ok = cs_prov.verify(stock_raw, rom_def).valid
    base_s, res_s = resolve_rom_image(stock_raw, pack, overlay_registry=host.rom_overlay_providers)
    assert base_s is not None and base_s.rom_id.xmlid == xmlid

    pat_raw = _build_vqbh_ms_ct(stock_raw, rom_def, lid, lay, shard_doc, include_lt=False)
    pat_cs_ok = cs_prov.verify(pat_raw, rom_def).valid
    base_p, res_p = resolve_rom_image(pat_raw, pack, overlay_registry=host.rom_overlay_providers)
    assert base_p is not None and res_p is not None and res_p.overlay is not None
    mat_p = materialize_rom_overlay(base_p, res_p)
    mat_ids = {t.id for t in mat_p.tables}
    ov_desc = shard_doc["overlay_descriptor"]
    ov_secs = ov_desc["sections"]
    shared_ms_ct_count = sum(
        1
        for tbl in pp_idx["overlay_descriptors"]["shared_tables"]
        if tbl.get("feature_id") in {"map_switching", "can_telemetry"}
        and tbl.get("section_id") in ov_secs
    )
    assert shared_ms_ct_count >= 17, (xmlid, shared_ms_ct_count)
    fleet_out[xmlid] = {
        "layout_id": lid,
        "checksum_layout_id": res_p.checksum_layout_id,
        "stock_cs_ok": stock_cs_ok,
        "stock_match_kind": res_s.match_kind if res_s else None,
        "pat_cs_ok": pat_cs_ok,
        "pat_match_kind": res_p.match_kind,
        "features": sorted(f.id for f in res_p.overlay.detected_features),
        "stock_tables": len(rom_def.tables),
        "added_tables": len(res_p.overlay.added_tables),
        "expected_added": len(ov_desc["map_slots"]) + shared_ms_ct_count,
        "has_can_cfg_tables": (
            "patch:can_telemetry:enabled" in mat_ids
            and "patch:can_telemetry:tick_divisor" in mat_ids
        ),
        "live_tuning_supported": mat_p.live_tuning is not None,
    }

# 1ME3B MS+CT+LT matrix comparison (with custom base_can_id=0x6A0).
me_def = by_xmlid["1ME3B"]
me_lid, me_lay = layout_by_rom["1ME3B"]
me_stock = _build_stock(me_def)
me_ms_ct_lt = _build_vqbh_ms_ct(
    me_stock, me_def, me_lid, me_lay, shard_cache[me_lid], include_lt=True, base_can_id=0x6A0
)
me_base, me_res = resolve_rom_image(me_ms_ct_lt, pack, overlay_registry=host.rom_overlay_providers)
assert me_base is not None and me_res is not None and me_res.overlay is not None
me_mat = materialize_rom_overlay(me_base, me_res)
me_sess = RomSession(me_mat, me_ms_ct_lt, resolution=me_res)
can_en_tbl = me_mat.table_by_id("patch:can_telemetry:enabled")
can_tick_tbl = me_mat.table_by_id("patch:can_telemetry:tick_divisor")
can_en_raw = me_sess.read_table_raw_bytes("patch:can_telemetry:enabled")
can_tick_mat = me_sess.read_table_matrix("patch:can_telemetry:tick_divisor")
lt_meta = me_mat.live_tuning
me3b_lt_out = {
    "features": sorted(f.id for f in me_res.overlay.detected_features),
    "live_tuning_supported": lt_meta is not None,
    "base_can_id": lt_meta.protocol_meta.get("base_can_id") if lt_meta else None,
    "live_tables": sum(1 for t in me_mat.tables if t.live_tuning is not None),
    "live_axes": sum(
        (1 if t.x_axis is not None and t.x_axis.live_tuning is not None else 0)
        + (1 if t.y_axis is not None and t.y_axis.live_tuning is not None else 0)
        for t in me_mat.tables
    ),
    "direct_scalars": (
        len(lt_meta.protocol_meta.get("direct_scalars") or ()) if lt_meta else 0
    ),
    "has_ms_limiter_shadow": "ms_limiter_shadow" in (lt_meta.capabilities if lt_meta else ()),
    "standalone_can": bool(shard_cache["1me3b"]["runtime_spec"]["live_tuning_standalone_can"]),
    "can_en_states": [
        (s.name, s.data.hex()) for s in (can_en_tbl.states if can_en_tbl else ())
    ],
    "can_en_raw_len": len(can_en_raw),
    "can_tick_has_val": len(can_tick_mat) == 1 and len(can_tick_mat[0]) == 1,
    "can_tick_scaling_expr": (
        can_tick_tbl.scaling.expression if can_tick_tbl and can_tick_tbl.scaling else ""
    ),
}

# 1CJ1B zero-table-free ICC mailbox policy: can_telemetry OK on MB31/MB0, live_tuning disallowed.
cj_shard = shard_cache["1cj1b"]
mb_doc = cj_shard["hcan1_mailbox_table"]
spec_cj = mb_mod.Hcan1MailboxTableSpec(
    mailbox_table_start=int(mb_doc["mailbox_table_start"]),
    mailbox_record_count=int(mb_doc["mailbox_record_count"]),
    valid_tx_types=tuple(int(x) for x in mb_doc["valid_tx_types"]),
    off_table_mb31_available=bool(mb_doc.get("off_table_mb31_available", False)),
)
cj_buf = bytearray(b"\xff" * 0x100000)
# Populate all 30 records with active stock CAN IDs (0x100..0x11D -> >I word).
tx_type = spec_cj.valid_tx_types[0]
for idx in range(spec_cj.mailbox_record_count):
    off = spec_cj.mailbox_table_start + idx * 4
    cid = 0x100 + idx
    struct.pack_into(">I", cj_buf, off, (tx_type << 24) | (8 << 16) | (cid << 5))
alloc_ct = mb_mod.allocate_mailboxes(
    bytes(cj_buf),
    spec_cj,
    base_can_id=0x6F0,
    allow_off_table_mb31_mb0_fallback=True,
    require_table_tx=False,
    for_live_tuning=False,
)
lt_reject_err = ""
try:
    mb_mod.allocate_mailboxes(
        bytes(cj_buf),
        spec_cj,
        base_can_id=0x6F0,
        allow_off_table_mb31_mb0_fallback=True,
        require_table_tx=False,
        for_live_tuning=True,
    )
except err_mod.MailboxAllocationError as exc:
    lt_reject_err = str(exc)

# Independent feature subsets with empty default_dependencies (vq#412).
default_deps = pp_idx["feature_graph"]["default_dependencies"]
feat_caps = {
    fid: fg_mod.FeatureCapability(feature_id=fid, supported=True, requires=tuple(reqs))
    for fid, reqs in default_deps.items()
}
subsets = {
    "ct_only": list(fg_mod.resolve_feature_subset(["can_telemetry"], feat_caps)),
    "lt_only": list(fg_mod.resolve_feature_subset(["live_tuning"], feat_caps)),
    "ms_ct": list(fg_mod.resolve_feature_subset(["map_switching", "can_telemetry"], feat_caps)),
    "ms_ct_lt": list(
        fg_mod.resolve_feature_subset(
            ["map_switching", "can_telemetry", "live_tuning"], feat_caps
        )
    ),
}

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "fleet": fleet_out,
            "me3b_lt": me3b_lt_out,
            "cj1b_icc": {
                "tx_mailbox": alloc_ct.tx_mailbox,
                "rx_mailbox": alloc_ct.rx_mailbox,
                "txcr_write_prohibited": alloc_ct.txcr_write_prohibited,
                "live_tuning_allowed": alloc_ct.live_tuning_allowed,
                "lt_reject_err": lt_reject_err,
            },
            "subsets": subsets,
        }
    )
)
"""


_BASE_CAN_ID_INHERITANCE_SCRIPT = r"""
import importlib
import json
import struct
import sys
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image
from plugin_suites.vq.virtual_hitachi_ramtune import VirtualHitachiRamTune

vq_dir = Path(sys.argv[1])
stock_jk_path = Path(sys.argv[2])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", rec.error

lt_prov = host.live_tuning_providers.get("vq.ramtune_v1")
ov_prov = host.rom_overlay_providers.get("nulz.vq.patch_overlays")
assert lt_prov is not None and ov_prov is not None
pkg_name = type(ov_prov).__module__.rsplit(".", 1)[0]
vqbh = importlib.import_module(f"{pkg_name}.vq_rom_builder.vqbh")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

# Build JK08A VQBH v2 with live_tuning + custom base_can_id=0x6A0 (TX=0x6AF, RX=0x6AE).
stock_raw = stock_jk_path.read_bytes()
shard_7mfk = json.loads((vq_dir / "data" / "patch-pack" / "7mfk.json").read_text(encoding="utf-8"))
secs = shard_7mfk["overlay_descriptor"]["sections"]
hdr = vqbh.VqBuildHeader(
    code_layout_id="7mfk",
    checksum_layout_id="sh7058_7mfkavn86",
    features_mask=vqbh.mask_from_features(["map_switching", "live_tuning", "mspe"]),
    base_xmlid="JK08A",
    sections=tuple(
        vqbh.SectionEntry(s, int(secs[s]["base"]), int(secs[s]["size"]))
        for s in ("MS_SLOTS", "MS_SLOTS_ALT", "MS_CFG", "MS_PE", "LT_CFG")
    ),
    lt_pool_ram_base=0xFFFF6600,
    lt_pool_size=2560,
    base_can_id=0x6A0,
    anchor_addr=0x0E1A00,
)
img = bytearray(stock_raw)
ltcf_addr = int(secs["LT_CFG"]["base"])
img[ltcf_addr : ltcf_addr + 0x18] = b"\x00" * 0x18
img[ltcf_addr : ltcf_addr + 4] = b"LTCF"
struct.pack_into(">I", img, ltcf_addr + 0x0C, 0x374D464B)
img[ltcf_addr + 0x14 : ltcf_addr + 0x18] = b"LT01"
blob = vqbh.encode_vqbh(hdr)
img[0x0E1A00 : 0x0E1A00 + len(blob)] = blob
base_def, res = resolve_rom_image(bytes(img), pack, overlay_registry=host.rom_overlay_providers)
assert base_def is not None and res is not None and res.overlay is not None
mat_def = materialize_rom_overlay(base_def, res)
session = RomSession(mat_def, bytes(img), resolution=res)

class _LoopbackController:
    def __init__(self, expected_tx, expected_rx, ramtune):
        self.model = SimpleNamespace(can_id=0x6C0)
        self.control_active = True
        self._listeners = {}
        self._expected_tx = expected_tx
        self._expected_rx = expected_rx
        self._ramtune = ramtune
        self.sent_ids = []

    def add_can_rx_listener(self, arb_id, cb):
        self._listeners[arb_id] = cb

    def remove_can_rx_listener(self, arb_id, cb):
        self._listeners.pop(arb_id, None)

    def add_bus_lifecycle_listener(self, cb):
        del cb

    def remove_bus_lifecycle_listener(self, cb):
        del cb

    def send_can_frame(self, arb_id, data, **_kwargs):
        self.sent_ids.append(arb_id)
        if arb_id == self._expected_tx:
            reply = self._ramtune.handle_frame(bytes(data))
            if reply is not None:
                cb = self._listeners.get(self._expected_rx)
                if cb is not None:
                    cb(self._expected_rx, reply)
        return True

ramtune = VirtualHitachiRamTune(
    "JK08A",
    bytearray(img),
    pool_base=0xFFFF6600,
    pool_size=2560,
    ltcf_config_addr=int(secs["LT_CFG"]["base"]),
)
ctrl_6a0 = _LoopbackController(0x6AF, 0x6AE, ramtune)
mgr_6a0 = lt_prov.create_manager(session, ctrl_6a0)
arm_status = mgr_6a0.arm()
inherited_info = {
    "pm_base_can_id": mat_def.live_tuning.protocol_meta.get("base_can_id"),
    "base_can_id": mgr_6a0.provider.base_can_id,
    "tx_arb_id": mgr_6a0.provider.tx_arb_id,
    "rx_arb_id": mgr_6a0.provider.rx_arb_id,
    "armed": arm_status.armed,
    "sent_ids": sorted(set(ctrl_6a0.sent_ids)),
}
mgr_6a0.close()

# Explicit base_can_id overrides protocol_meta["base_can_id"].
mgr_explicit = lt_prov.create_manager(session, ctrl_6a0, base_can_id=0x6B0)
explicit_base = (
    mgr_explicit.provider.base_can_id,
    mgr_explicit.provider.tx_arb_id,
    mgr_explicit.provider.rx_arb_id,
)
mgr_explicit.close()

# Explicit transport overrides both base_can_id and protocol_meta.
sentinel_transport = SimpleNamespace(
    base_can_id=0x620,
    tx_arb_id=0x62F,
    rx_arb_id=0x62E,
    close=lambda: None,
)
mgr_custom_tr = lt_prov.create_manager(
    session, ctrl_6a0, transport=sentinel_transport, base_can_id=0x6B0
)
custom_tr_same = mgr_custom_tr.provider is sentinel_transport
mgr_custom_tr.close()

# Boundary values: 0x001 and 0x6F0 accepted.
mgr_lo = lt_prov.create_manager(session, ctrl_6a0, base_can_id=0x001)
bounds_lo = (mgr_lo.provider.base_can_id, mgr_lo.provider.tx_arb_id, mgr_lo.provider.rx_arb_id)
mgr_lo.close()
mgr_hi = lt_prov.create_manager(session, ctrl_6a0, base_can_id=0x6F0)
bounds_hi = (mgr_hi.provider.base_can_id, mgr_hi.provider.tx_arb_id, mgr_hi.provider.rx_arb_id)
mgr_hi.close()

def _stub_session(protocol_meta, raw=stock_raw):
    return SimpleNamespace(
        definition=SimpleNamespace(
            live_tuning=SimpleNamespace(protocol_meta=protocol_meta),
            tables=(),
        ),
        stock_bytes=bytes(raw),
        working=bytearray(raw),
        add_transaction_listener=lambda _cb: None,
        remove_transaction_listener=lambda _cb: None,
    )

# Non-int / <=0 protocol_meta["base_can_id"] falls back to default 0x6F0 on non-VQBH images,
# and inherits VQBH base_can_id (0x6A0) on VQBH-stamped images (vq#437).
fallback_results = {}
for label, bad_pm_val in (
    ("none", None),
    ("zero", 0),
    ("negative", -1),
    ("bool_true", True),
    ("str", "0x6A0"),
):
    sess_fb = _stub_session({"base_can_id": bad_pm_val}, raw=stock_raw)
    m = lt_prov.create_manager(sess_fb, ctrl_6a0)
    fallback_results[label] = m.provider.base_can_id
    m.close()
sess_vqbh_fb = _stub_session({"base_can_id": None}, raw=img)
m_vqbh_fb = lt_prov.create_manager(sess_vqbh_fb, ctrl_6a0)
fallback_results["vqbh_none"] = m_vqbh_fb.provider.base_can_id
m_vqbh_fb.close()

# Out-of-range base_can_id=0x6F1 -> ValueError; explicit 0/0x6F1 -> ValueError; True -> TypeError.
def _exc_name(fn):
    try:
        fn()
    except Exception as exc:
        return type(exc).__name__
    return ""

sess_oob = _stub_session({"base_can_id": 0x6F1})
sess_oob_proxy = _stub_session(MappingProxyType({"base_can_id": 0x6F1}))
errors = {
    "pm_0x6f1": _exc_name(lambda: lt_prov.create_manager(sess_oob, ctrl_6a0)),
    "pm_proxy_0x6f1": _exc_name(lambda: lt_prov.create_manager(sess_oob_proxy, ctrl_6a0)),
    "explicit_0": _exc_name(lambda: lt_prov.create_manager(session, ctrl_6a0, base_can_id=0)),
    "explicit_0x6f1": _exc_name(
        lambda: lt_prov.create_manager(session, ctrl_6a0, base_can_id=0x6F1)
    ),
    "explicit_bool": _exc_name(lambda: lt_prov.create_manager(session, ctrl_6a0, base_can_id=True)),
}

print(
    "__NULZ_VQ_E2E_JSON__:"
    + json.dumps(
        {
            "inherited": inherited_info,
            "explicit_base": list(explicit_base),
            "custom_tr_same": custom_tr_same,
            "bounds_lo": list(bounds_lo),
            "bounds_hi": list(bounds_hi),
            "fallbacks": fallback_results,
            "errors": errors,
        }
    )
)
"""


def test_vq_dev_version_stamping_sharded_lazy_loading_and_per_rom_checksum(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    vq_plugin_package: ResolvedPluginPackage,
    tmp_path: Path,
) -> None:
    """Verify vq#424 --version stamping, vq#420 lazy shard reads & tamper check, and 1PP9A VQBH."""
    stamped_zip_arg = ""
    if vq_plugin_package.source_kind == "checkout":
        assert vq_plugin_package.zip_path.name == "nulz-plugin-vq-v0.0.0.zip"
        assert vq_plugin_package.version == "0.0.0"

        vq_repo = vq_plugin_package.repo_dir
        assert vq_repo is not None
        out_dir = tmp_path / "stamped_out"
        env = dict(os.environ)
        romcore = str(vq_repo / "tools" / "romcore" / "src")
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join([romcore, prev_pp]) if prev_pp else romcore
        stamp_ver = "1.24.0-rc.1"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "tools.nulz_vq_plugin.build_plugin_zip",
                "--output",
                str(out_dir),
                "--version",
                stamp_ver,
            ],
            cwd=str(vq_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        assert proc.returncode == 0, f"build_plugin_zip --version failed:\n{proc.stderr}"
        stamped_zip = out_dir / f"nulz-plugin-vq-v{stamp_ver}.zip"
        assert stamped_zip.is_file()
        sums_text = (out_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
        actual_sha = hashlib.sha256(stamped_zip.read_bytes()).hexdigest()
        assert f"{actual_sha}  {stamped_zip.name}" in sums_text
        with zipfile.ZipFile(stamped_zip, "r") as zf:
            pt = tomllib.loads(zf.read("plugin.toml").decode("utf-8"))["plugin"]
            pk = tomllib.loads(zf.read("data/pack.toml").decode("utf-8"))["pack"]
            assert pt["version"] == stamp_ver
            assert pk["version"] == stamp_ver
        stamped_zip_arg = str(stamped_zip)

    if studio_bin is not None:
        if stamped_zip_arg:
            return
        msg = "Direct VQ data_pack/resolver probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    stock_jk = tmp_path / "jk08a_stock.bin"
    stock_jk.write_bytes(build_vq_synthetic_rom("JK08A"))
    work_dir = tmp_path / "lazy_work"
    work_dir.mkdir()

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _LAZY_SHARDS_AND_PER_ROM_CHECKSUM_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(stock_jk), str(work_dir), stamped_zip_arg],
        timeout=90.0,
    )
    if stamped_zip_arg:
        assert data["stamped_runtime_version"] == "1.24.0-rc.1"
        assert data["stamped_module_version"] == "1.24.0-rc.1"

    assert data["stock_pp_reads"] == []
    assert data["stock_full_pp_reads"] == []
    assert data["stock_rom_def_reads"] == []
    assert data["patched_pp_reads_first"] == ["7mfk"]
    assert data["patched_full_pp_reads"] == []
    assert data["patched_pp_reads_repeat"] == ["7mfk"]
    assert "shard_sha256" in data["tamper_err"]

    pr = data["per_rom_1pp9a"]
    assert pr == {
        "ok_match_kind": "patched",
        "ok_base_xmlid": "1PP9A",
        "ok_cs_layout": "sh7059_1pp9a",
        "bad_is_none": True,
        "bad_reject_reason": "vqbh_checksum_layout_mismatch",
    }


def test_vq_multirom_fleet_14_roms_1cj1b_icc_and_1me3b_modes(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify 14 MultiROM fleet ROMs, 1CJ1B ICC mailbox policy, 1ME3B LT mode, and subsets."""
    if studio_bin is not None:
        msg = "Direct MultiROM fleet probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _FLEET_14_ROMS_PROBE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID)],
        timeout=120.0,
    )
    fleet = data["fleet"]
    expected_cs = {
        "1NB0A": ("1nb0a", "sh7058_1nb0a"),
        "1CJ1B": ("1cj1b", "sh7058_1cj0c"),
        "1NH0C": ("1nh0c", "sh7058_1nh0c"),
        "1UV1B": ("1nh0c", "sh7058_1nh0c"),
        "1ME3B": ("1me3b", "sh7059_1me3b"),
        "1PN5A": ("1pn5a", "sh7059_1pn5a"),
        "1PP9A": ("1pn5a", "sh7059_1pp9a"),
        "JL20A": ("jl20a", "sh7058_7mfkatn841"),
        "EY00E": ("ey00e", "sh7059_ey00e"),
        "JL26B": ("jl26b", "sh7059_jl26b"),
        "3WJ0C": ("3wj0c", "sh7059_3wj0c"),
        "3WJ5C": ("3wj0c", "sh7059_3wj0c"),
        "6WA0B": ("6wa0b", "sh7059_6wa0b"),
        "6WA5B": ("6wa0b", "sh7059_6wa0b"),
    }
    assert set(fleet) == set(expected_cs)
    for xmlid, (exp_lid, exp_cs) in expected_cs.items():
        row = fleet[xmlid]
        assert row["layout_id"] == exp_lid, (xmlid, row)
        assert row["checksum_layout_id"] == exp_cs, (xmlid, row)
        assert row["stock_cs_ok"] is True, (xmlid, row)
        assert row["stock_match_kind"] == "known_stock", (xmlid, row)
        assert row["pat_cs_ok"] is True, (xmlid, row)
        assert row["pat_match_kind"] == "patched", (xmlid, row)
        assert row["features"] == ["can_telemetry", "map_switching"], (xmlid, row)
        assert row["added_tables"] == row["expected_added"], (xmlid, row)
        assert row["has_can_cfg_tables"] is True, (xmlid, row)
        assert row["live_tuning_supported"] is False, (xmlid, row)

    # Sibling inheritance parity checks (1UV1B<-1NH0C, 1PP9A<-1PN5A, 3WJ5C<-3WJ0C, 6WA5B<-6WA0B).
    for sib, base in (
        ("1UV1B", "1NH0C"),
        ("1PP9A", "1PN5A"),
        ("3WJ5C", "3WJ0C"),
        ("6WA5B", "6WA0B"),
    ):
        assert fleet[sib]["stock_tables"] == fleet[base]["stock_tables"]
        assert fleet[sib]["added_tables"] == fleet[base]["added_tables"]

    me_lt = data["me3b_lt"]
    assert me_lt["features"] == ["can_telemetry", "live_tuning", "map_switching"]
    assert me_lt["live_tuning_supported"] is True
    assert me_lt["base_can_id"] == 0x6A0
    assert me_lt["live_tables"] == 240
    assert me_lt["live_axes"] == 251
    assert me_lt["direct_scalars"] == 10
    assert me_lt["has_ms_limiter_shadow"] is True
    assert me_lt["standalone_can"] is True
    assert len(me_lt["can_en_states"]) == 2
    assert all(hex_data for _name, hex_data in me_lt["can_en_states"])
    assert me_lt["can_en_raw_len"] == 1
    assert me_lt["can_tick_has_val"] is True
    assert me_lt["can_tick_scaling_expr"] == "x"

    cj = data["cj1b_icc"]
    assert cj["tx_mailbox"] == 31
    assert cj["rx_mailbox"] == 0
    assert cj["txcr_write_prohibited"] is True
    assert cj["live_tuning_allowed"] is False
    assert "live_tuning" in cj["lt_reject_err"].lower()

    assert data["subsets"] == {
        "ct_only": ["can_telemetry"],
        "lt_only": ["live_tuning"],
        "ms_ct": ["map_switching", "can_telemetry"],
        "ms_ct_lt": ["map_switching", "can_telemetry", "live_tuning"],
    }


def test_vq_live_tuning_base_can_id_inheritance_precedence_and_bounds(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify vq#412 protocol_meta['base_can_id'] inheritance, wire arm, precedence, and bounds."""
    if studio_bin is not None:
        msg = "Direct VqLiveTuningProvider probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    stock_jk = tmp_path / "jk08a_lt.bin"
    stock_jk.write_bytes(build_vq_synthetic_rom("JK08A"))

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _BASE_CAN_ID_INHERITANCE_SCRIPT,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(stock_jk)],
        timeout=90.0,
    )
    inh = data["inherited"]
    assert inh == {
        "pm_base_can_id": 0x6A0,
        "base_can_id": 0x6A0,
        "tx_arb_id": 0x6AF,
        "rx_arb_id": 0x6AE,
        "armed": True,
        "sent_ids": [0x6AF],
    }
    assert data["explicit_base"] == [0x6B0, 0x6BF, 0x6BE]
    assert data["custom_tr_same"] is True
    assert data["bounds_lo"] == [0x001, 0x010, 0x00F]
    assert data["bounds_hi"] == [0x6F0, 0x6FF, 0x6FE]
    assert data["fallbacks"] == {
        "none": 0x6F0,
        "zero": 0x6F0,
        "negative": 0x6F0,
        "bool_true": 0x6F0,
        "str": 0x6F0,
        "vqbh_none": 0x6A0,
    }
    assert data["errors"] == {
        "pm_0x6f1": "ValueError",
        "pm_proxy_0x6f1": "ValueError",
        "explicit_0": "ValueError",
        "explicit_0x6f1": "ValueError",
        "explicit_bool": "TypeError",
    }
