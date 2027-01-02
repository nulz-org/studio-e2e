"""End-to-end hardening and Live Tuning fleet tests for the real ``nulz.vq`` plugin.

Covers ``vq#447`` and ``vq#448``:
- All 8 Custom ROM Builder QA hardening invariants and SDK 1.7 budget/option invariants:
  error subclass mapping (``RomBuilderUnsupportedImageError`` vs rollback/checksum),
  early protected low-ROM checksum checks (``boot_sum16`` at ``0x5FFE``), tight-RAM
  ``auto_size_lt_ram_groups()`` handling across all plugin call sites,
  ``prefer_code_region=True`` preserving ``cal_only (34 81)`` on tight SH7058 layouts,
  ``LTCF.allowed_windows`` byte-for-byte parity and overlap merging, ``NonErasedFlashError``
  vs true fragmentation diagnostics, ``VQBH.patch_pack_version`` stamping, and
  ``auto_label`` / dynamic ``effective_feature_options`` across fixed and auto-sized layouts.
- Live Tuning ``LTCF v1`` fleet metadata invariants (33+ layouts / 181+ ROMs), real builds +
  checksums + ``LTCF`` + overlay + ``VqLiveTuningManager`` verification across VHR/HR/tight
  archetypes, fail-closed blocking of all 4 zero-table-free ICC ROMs vs non-ICC siblings,
  and guarded legacy scalar fallback across allowlist vs non-allowlist ROMs.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from plugin_suites.vq._vq_rom_builder_helpers import (
    _HOST_HELPER_PREAMBLE,
    _VQ_PLUGIN_ID,
    _resolve_vq_rom_images_dir,
    _skip_if_studio_bin,
    _stock_rom_path,
)
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_QA_HARDENING_ROMS: tuple[str, ...] = (
    "JK08A",
    "1ME3B",
    "JK71B",
    "JK75C",
    "JK78C",
    "1MY2A",
    "1ND0A",
    "1EK7A",
    "1BA0A",
)

_FLEET_ROMS: tuple[str, ...] = (
    "JK08A",
    "1ND0A",
    "1EK7A",
    "1BA0A",
    "JK78C",
    "1BF2A",
    "1CA5A",
    "1CJ1A",
    "1CJ1B",
    "1BF0A",
    "1CA4A",
)

_ICC_ROMS: tuple[str, ...] = ("1BF2A", "1CA5A", "1CJ1A", "1CJ1B")
_ICC_MB_UNAVAILABLE_REASON = (
    "ROM has zero free HCAN1 mailbox table slots; Live Tuning is unavailable "
    "(CAN Telemetry uses off-table MB31/MB0)."
)
_ICC_1CJ1B_UNAVAILABLE_REASON = "Not ported for layout '1cj1b'."


_QA_HARDENING_BODY = r"""
from dataclasses import replace
from nulz_studio_sdk import (
    RomBuilderBudgetError,
    RomBuilderChecksumError,
    RomBuilderDiagnostic,
    RomBuilderPlan,
    RomBuilderRollbackError,
    RomBuilderUnsupportedImageError,
)

vq_dir = Path(sys.argv[1])
imgs = {k: Path(v).read_bytes() for k, v in json.loads(sys.argv[2]).items()}
host = _make_host(vq_dir)
builder = host.rom_builders.get("nulz.vq.rom_builder")
hitachi = host.flash_providers.get("hitachi.can_native")
pkg_name = type(builder).__module__.rsplit(".", 1)[0]
dp = importlib.import_module(f"{pkg_name}.data_pack").load_data_pack(vq_dir / "data")
rb_budget = importlib.import_module(f"{pkg_name}.rom_builder_budget")
rb_exec = importlib.import_module(f"{pkg_name}.rom_builder_exec")
rb_ops = importlib.import_module(f"{pkg_name}.rom_builder_ops")
vqrb = rb_exec.import_vq_rom_builder()

idx = dp.load_patch_pack_index()
bundle = vqrb.extract_template_bundle(idx)
recalc = vqrb.make_checksum_recalculator(idx["checksum_schemas"])
jk08a, me3b = imgs["JK08A"], imgs["1ME3B"]
jk71b, jk75c, jk78c, my2a = imgs["JK71B"], imgs["JK75C"], imgs["JK78C"], imgs["1MY2A"]

# 1. RomBuilderUnsupportedImageError mapping vs rollback/checksum subclasses.
unknown_checks = []
for raw in (b"\xab" * 0x100000, b"\xcd" * 0x180000):
    ui = builder.inspect(raw)
    uexc, _ = _catch(
        lambda r=raw: builder.build(r, _req(("map_switching",))), RomBuilderUnsupportedImageError
    )
    unknown_checks.append({
        "supported": bool(ui and ui.supported),
        "codes": [d.code for d in ui.errors] if ui else [],
        "build_exc": uexc,
    })

jk_ct = builder.build(jk08a, _req(("can_telemetry",)))
anc_jk = int(jk_ct.manifest["header_anchor_addr"])
wrong_anc = bytearray(jk_ct.rom_bytes)
hdr_blob = bytes(wrong_anc[anc_jk : anc_jk + 0x180])
wrong_anc[anc_jk : anc_jk + 0x180] = b"\xff" * 0x180
wrong_anc[0x0FFE00 : 0x0FFE00 + 0x180] = hdr_blob
wrong_anc_bytes = bytes(wrong_anc)
insp_anc = builder.inspect(wrong_anc_bytes)
anc_exc, _ = _catch(
    lambda: builder.build(wrong_anc_bytes, _req(("can_telemetry",))),
    RomBuilderUnsupportedImageError,
)

future_plan = RomBuilderPlan(
    provider_id=builder.provider_id,
    valid=False,
    action_kind="build",
    diagnostics=(
        RomBuilderDiagnostic(
            code="future_custom_excluded_reason",
            severity="error",
            message="future_custom_excluded_reason",
        ),
    ),
    details={"inspection_supported": False},
)
future_exc, _ = _catch(
    lambda: rb_exec.raise_for_invalid_plan(future_plan), RomBuilderUnsupportedImageError
)

dedicated_excs = {}
for code, exc_cls in (
    ("rollback_failed", RomBuilderRollbackError),
    ("checksum_failed", RomBuilderChecksumError),
):
    dp_plan = RomBuilderPlan(
        provider_id=builder.provider_id,
        valid=False,
        action_kind="build",
        diagnostics=(RomBuilderDiagnostic(code=code, severity="error", message=code),),
        details={"inspection_supported": False},
    )
    ename, _ = _catch(lambda p=dp_plan: rb_exec.raise_for_invalid_plan(p), exc_cls)
    dedicated_excs[code] = ename

# 2. Early protected checksum check (boot_sum16 at 0x5FFE on 1ME3B).
m1_schema = idx["checksum_schemas"][idx["layouts"]["1me3b"]["checksum_layout_id"]]
m1_fields = {str(d["key"]): int(d["field"]) for d in m1_schema["sum16"]}
bad_boot = bytearray(me3b)
bad_boot[0x5FFE] ^= 0xFF
bad_boot_bytes = bytes(bad_boot)
p_bad_boot = builder.plan(bad_boot_bytes, _req(("can_telemetry",)))
bad_boot_exc, bad_boot_msg = _catch(
    lambda: builder.build(bad_boot_bytes, _req(("can_telemetry",))), RomBuilderChecksumError
)

patched_m1 = builder.build(me3b, _req(("can_telemetry",)))
patched_bad_boot = bytearray(patched_m1.rom_bytes)
patched_bad_boot[0x5FFE] ^= 0xFF
patched_bad_boot_bytes = bytes(patched_bad_boot)
p_rb_bad_boot = builder.plan(patched_bad_boot_bytes, _req())
rb_bad_boot_exc, rb_bad_boot_msg = _catch(
    lambda: builder.build(patched_bad_boot_bytes, _req()), RomBuilderChecksumError
)

writable_cs_ok = {}
for label, off in (("sum16_a", 0x8200), ("vector_sum16", 0x6EFE)):
    buf = bytearray(me3b)
    buf[off] ^= 0xFF
    raw_mut = bytes(buf)
    pm = builder.plan(raw_mut, _req(("can_telemetry",)))
    bm = builder.build(raw_mut, _req(("can_telemetry",)))
    writable_cs_ok[label] = {
        "plan_valid": bool(pm.valid),
        "cs_valid": bool(bm.checksum_report and bm.checksum_report.valid),
    }

# 3. Tight-RAM auto_size_lt_ram_groups() -> AllocationError and plugin call-site handling.
shard_7mfk = dp.load_patch_pack_shard("7mfk", index_doc=idx)
base_spec_7 = vqrb.build_layout_spec_from_patch_pack("7mfk", idx, shard_7mfk)
tight_spec = replace(
    base_spec_7,
    lt_pool_size=0,
    ram_windows=(vqrb.MemoryWindow("primary", 0xFFFFB000, 0xFFFFB380, verified=True),),
)
tiny_spec = replace(
    base_spec_7,
    lt_pool_size=0,
    ram_windows=(vqrb.MemoryWindow("primary", 0xFFFFB000, 0xFFFFB200, verified=True),),
)
all_ram_4 = tuple(
    g
    for fid in ("map_switching", "launch_control", "can_telemetry", "live_tuning")
    for g in tight_spec.ram_groups_by_feature.get(fid, ())
)
tight_auto_exc, _ = _catch(
    lambda: vqrb.auto_size_lt_ram_groups(tight_spec, all_ram_4), vqrb.AllocationError
)
tiny_auto_exc, _ = _catch(
    lambda: vqrb.auto_size_lt_ram_groups(tiny_spec, tiny_spec.ram_groups_by_feature["live_tuning"]),
    vqrb.AllocationError,
)
tiny_max_pool = int(rb_budget._lt_pool_max_for_spec(tiny_spec, vqrb))

insp_jk = builder.inspect(jk08a)
f_wins_t = rb_budget.build_window_specs(tight_spec, space="flash")
r_wins_t = rb_budget.build_window_specs(tight_spec, space="ram")
empty_f_t = rb_budget.build_empty_budget_summary(f_wins_t, space="flash")
empty_r_t = rb_budget.build_empty_budget_summary(r_wins_t, space="ram")

tight_hints = rb_budget.compute_feature_fit_hints(
    base_image=jk08a,
    spec=tight_spec,
    vqrb=vqrb,
    feature_specs=insp_jk.features,
    effective_features=("map_switching", "launch_control", "can_telemetry"),
    enable_mspe=True,
    lt_pool_size=None,
    can_telemetry_only_rom=False,
)
_pf_t, pr_t, _ph_t = rb_ops._preview_superseded_budgets_and_hints(
    spec=tight_spec,
    f_wins=f_wins_t,
    r_wins=r_wins_t,
    empty_f=empty_f_t,
    empty_r=empty_r_t,
    insp=insp_jk,
    effective=("map_switching", "launch_control", "can_telemetry", "live_tuning"),
    enable_mspe=True,
    lt_pool_size=None,
    is_can_only_rom=False,
    vqrb=vqrb,
)
sdk_tight_plan, _ = rb_ops.plan_layout_build(
    provider_id=builder.provider_id,
    raw=jk08a,
    request=_req(("map_switching", "launch_control", "can_telemetry", "live_tuning")),
    insp=insp_jk,
    vqrb=vqrb,
    index_doc=idx,
    bundle=bundle,
    layout_bundle=(shard_7mfk, tight_spec, f_wins_t, r_wins_t),
)
tight_plan_exc, _ = _catch(
    lambda: rb_exec.raise_for_invalid_plan(sdk_tight_plan), RomBuilderBudgetError
)

# 4. prefer_code_region=True on standalone can_telemetry for JK71B, JK75C, JK78C.
prefer_code_out = {}
for lid, rid in (("jk71b", "JK71B"), ("jk75c", "JK75C"), ("jk78c", "JK78C")):
    raw = imgs[rid]
    sh_p = dp.load_patch_pack_shard(lid, index_doc=idx)
    sp_p = vqrb.build_layout_spec_from_patch_pack(lid, idx, sh_p)
    pl = builder.plan(raw, _req(("can_telemetry",)))
    bl = builder.build(raw, _req(("can_telemetry",)))
    cal_edit = bytearray(bl.rom_bytes)
    cal_edit[0x009000] ^= 0x01
    wc = hitachi.evaluate_write_constraints(bytes(cal_edit), reference_image=bl.rom_bytes)
    ct_fg = sp_p.flash_groups_by_feature["can_telemetry"]
    prefer_code_out[rid] = {
        "prefer_flag": all(g.prefer_code_region for g in ct_fg),
        "plan_valid": bool(pl.valid),
        "alloc_count": len(pl.flash_budget.allocations),
        "all_ge_0x20000": all(sp.start >= 0x20000 for sp in pl.flash_budget.allocations),
        "plan_blocked_cal": len(pl.write_constraints.cal_only_blocked_windows),
        "manifest_cal_windows": [list(w) for w in bl.manifest["cal_region_windows"]],
        "cal_edit_requires_full": bool(wc.requires_full_write),
        "cal_edit_blocked": len(wc.cal_only_blocked_windows),
    }

# 5. LTCF.allowed_windows byte-for-byte parity with overlay on JK08A, 1ME3B, JK78C.
ltcf_parity = {}
built_for_ver = {}
for rid in ("JK08A", "1ME3B", "JK78C"):
    bl = builder.build(imgs[rid], _req(("map_switching", "live_tuning")))
    built_for_ver[rid] = bl
    lt_base = int(bl.manifest["sections"]["LT_CFG"]["base"])
    ltcf = vqrb.decode_ltcf_config(bl.rom_bytes[lt_base : lt_base + 128])
    ov_wins = tuple(bl.resolution.overlay.live_tuning.allowed_windows)
    ms_base = int(bl.manifest["sections"]["MS_SLOTS"]["base"])
    ms_size = int(bl.manifest["sections"]["MS_SLOTS"]["size"])
    ltcf_parity[rid] = {
        "ltcf_windows": [list(w) for w in ltcf.allowed_windows],
        "overlay_windows": [list(w) for w in ov_wins],
        "pad_excluded": not any(lo <= ms_base + 0x80 < hi for lo, hi in ltcf.allowed_windows),
        "tail_excluded": not any(
            lo <= ms_base + ms_size - 2 < hi for lo, hi in ltcf.allowed_windows
        ),
    }

# 6. NonErasedFlashError diagnostic vs true fragmentation.
raw_dirty = bytearray(b"\xff" * 0x100000)
raw_dirty[0x0D2100:0x0D2104] = b"\x00\x00\x00\x00"
direct_non_erased_exc, direct_non_erased_msg = _catch(
    lambda: vqrb.pack_groups(
        (vqrb.AtomicGroup("g", (vqrb.AllocationUnit("u", 0x200),)),),
        (vqrb.MemoryWindow("main", 0x0D2100, 0x0D4000),),
        space="flash",
        flash_size=0x100000,
        image=bytes(raw_dirty),
    ),
    vqrb.NonErasedFlashError,
)

jk71_dirty = bytearray(jk71b)
jk71_dirty[0x01CCB0:0x01CCB4] = b"\x00\x00\x00\x00"
jk71_poison = recalc(bytes(jk71_dirty), idx["layouts"]["jk71b"]["checksum_layout_id"])
p_jk71_ne = builder.plan(jk71_poison, _req(("map_switching", "can_telemetry")))
p_jk71_hints = builder.plan(jk71_poison, _req())
ms_hint_ne = p_jk71_hints.feature_fit_hints["map_switching"]

jk78_dirty = bytearray(jk78c)
for off in (0x01D6AC, 0x01EF10):
    jk78_dirty[off : off + 4] = b"\x00\x00\x00\x00"
jk78_frag = recalc(bytes(jk78_dirty), idx["layouts"]["jk78c"]["checksum_layout_id"])
p_jk78_frag = builder.plan(jk78_frag, _req(("map_switching",)))
p_jk78_frag_hints = builder.plan(jk78_frag, _req())
ms_hint_frag = p_jk78_frag_hints.feature_fit_hints["map_switching"]

# 7. VQBH.patch_pack_version == index_doc["pack_version"] == built.manifest["patch_pack_version"].
pack_ver_checks = {}
for rid in ("JK08A", "1ME3B"):
    bl = built_for_ver[rid]
    hdr = vqrb.parse_vqbh(bl.rom_bytes, int(bl.manifest["header_anchor_addr"]))
    pack_ver_checks[rid] = {
        "vqbh": str(hdr.patch_pack_version),
        "manifest": str(bl.manifest["patch_pack_version"]),
    }

# 8. auto_label across fixed vs auto-sized layouts and dynamic effective_feature_options on 1MY2A.
auto_labels = {}
has_sdk17_auto = False
my2a_lt_pool_max = 0
for rid in ("JK08A", "1ME3B", "1MY2A", "1ND0A", "1EK7A", "1BA0A", "JK78C"):
    ins = builder.inspect(imgs[rid])
    lt_opts = ins.feature_by_id("live_tuning").options
    popt = next(o for o in lt_opts if o.option_id == "lt_pool_size")
    has_sdk17_auto = hasattr(popt, "auto_label")
    auto_labels[str(ins.code_layout_id)] = getattr(popt, "auto_label", None)
    if rid == "1MY2A":
        my2a_lt_pool_max = int(popt.max_value)

def _plan_eff_row(plan):
    return {
        "valid": bool(plan.valid),
        "pool": int(plan.details["lt_pool_size"]),
        "eff": _eff_opts(plan),
    }

p_my_lt = builder.plan(my2a, _req(("live_tuning",)))
p_my_ct_lt = builder.plan(
    my2a,
    _req(("can_telemetry", "live_tuning"), feature_options={"live_tuning": {"lt_pool_size": None}}),
)
p_my_ms_ct_lt = builder.plan(
    my2a,
    _req(
        ("map_switching", "can_telemetry", "live_tuning"),
        feature_options={"live_tuning": {"lt_pool_size": 0}},
    ),
)
p_my_ct = builder.plan(my2a, _req(("can_telemetry",)))

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "unsupported_map": {
        "unknown": unknown_checks,
        "wrong_anchor": {
            "supported": bool(insp_anc and insp_anc.supported),
            "codes": [d.code for d in insp_anc.errors] if insp_anc else [],
            "build_exc": anc_exc,
        },
        "future_exc": future_exc,
        "dedicated_excs": dedicated_excs,
    },
    "boot_sum16": {
        "fields": m1_fields,
        "plan_valid": bool(p_bad_boot.valid),
        "plan_errors": [[d.code, d.message] for d in p_bad_boot.errors],
        "build_exc": bad_boot_exc, "build_msg": bad_boot_msg,
        "rb_action": str(p_rb_bad_boot.action_kind),
        "rb_valid": bool(p_rb_bad_boot.valid),
        "rb_errors": [[d.code, d.message] for d in p_rb_bad_boot.errors],
        "rb_exc": rb_bad_boot_exc, "rb_msg": rb_bad_boot_msg,
        "writable_ok": writable_cs_ok,
    },
    "tight_ram": {
        "tight_auto_exc": tight_auto_exc,
        "tiny_auto_exc": tiny_auto_exc,
        "tiny_max_pool": tiny_max_pool,
        "hint_fits": bool(tight_hints["live_tuning"].fits),
        "hint_ovf_ram": int(tight_hints["live_tuning"].overflow_ram_bytes),
        "preview_fits": bool(pr_t.fits),
        "preview_ovf": int(pr_t.overflow_bytes),
        "plan_valid": bool(sdk_tight_plan.valid),
        "plan_codes": [d.code for d in sdk_tight_plan.errors],
        "plan_ram_fits": bool(sdk_tight_plan.ram_budget.fits),
        "plan_ram_ovf": int(sdk_tight_plan.ram_budget.overflow_bytes),
        "plan_exc": tight_plan_exc,
    },
    "prefer_code": prefer_code_out,
    "ltcf_parity": ltcf_parity,
    "non_erased_vs_frag": {
        "direct_exc": direct_non_erased_exc, "direct_msg": direct_non_erased_msg,
        "jk71_valid": bool(p_jk71_ne.valid),
        "jk71_codes": [d.code for d in p_jk71_ne.errors],
        "jk71_fits": bool(p_jk71_ne.flash_budget.fits),
        "jk71_ovf": int(p_jk71_ne.flash_budget.overflow_bytes),
        "jk71_frag": bool(p_jk71_ne.flash_budget.fragmentation_blocked),
        "jk71_notes": str(p_jk71_ne.flash_budget.notes),
        "jk71_hint_fits": bool(ms_hint_ne.fits),
        "jk71_hint_ovf": int(ms_hint_ne.overflow_flash_bytes),
        "jk71_hint_frag": bool(ms_hint_ne.fragmentation_blocked),
        "jk71_hint_reason": str(ms_hint_ne.reason),
        "jk78_valid": bool(p_jk78_frag.valid),
        "jk78_ovf": int(p_jk78_frag.flash_budget.overflow_bytes),
        "jk78_frag": bool(p_jk78_frag.flash_budget.fragmentation_blocked),
        "jk78_hint_fits": bool(ms_hint_frag.fits),
        "jk78_hint_ovf": int(ms_hint_frag.overflow_flash_bytes),
        "jk78_hint_frag": bool(ms_hint_frag.fragmentation_blocked),
    },
    "pack_version": {"index": str(idx["pack_version"]), "builds": pack_ver_checks},
    "auto_and_effective": {
        "has_sdk17_auto": has_sdk17_auto,
        "auto_labels": auto_labels,
        "my2a_lt_pool_max": my2a_lt_pool_max,
        "my2a_lt": _plan_eff_row(p_my_lt),
        "my2a_ct_lt": _plan_eff_row(p_my_ct_lt),
        "my2a_ms_ct_lt": _plan_eff_row(p_my_ms_ct_lt),
        "my2a_ct": _plan_eff_row(p_my_ct),
    },
}))
"""


def test_vq_rom_builder_qa_hardening_and_sdk_v17_budget_invariants(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify all 8 vq#447 ROM Builder QA hardening and SDK 1.7 budget/option invariants."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct VqRomBuilderProvider QA hardening probe requires studio_python",
    )
    rom_images = _resolve_vq_rom_images_dir(request)
    rom_paths = {rid: str(_stock_rom_path(rom_images, rid)) for rid in _QA_HARDENING_ROMS}

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _HOST_HELPER_PREAMBLE + _QA_HARDENING_BODY,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), json.dumps(rom_paths)],
        timeout=180.0,
    )

    # 1. RomBuilderUnsupportedImageError mapping vs rollback/checksum subclasses.
    um = data["unsupported_map"]
    for row in um["unknown"]:
        assert row["supported"] is False and "unknown_code_fingerprint" in row["codes"]
        assert row["build_exc"] == "RomBuilderUnsupportedImageError"
    assert um["wrong_anchor"]["supported"] is False
    assert "vqbh_anchor_mismatch" in um["wrong_anchor"]["codes"]
    assert um["wrong_anchor"]["build_exc"] == "RomBuilderUnsupportedImageError"
    assert um["future_exc"] == "RomBuilderUnsupportedImageError"
    assert um["dedicated_excs"] == {
        "rollback_failed": "RomBuilderRollbackError",
        "checksum_failed": "RomBuilderChecksumError",
    }

    # 2. Early protected checksum check (boot_sum16 at 0x5FFE on 1ME3B).
    bs = data["boot_sum16"]
    assert bs["fields"]["boot_sum16"] == 0x5FFE
    assert bs["fields"]["vector_sum16"] == 0x6EFE
    assert bs["fields"]["sum16_a"] == 0x8200
    assert bs["plan_valid"] is False
    assert any(code == "checksum_failed" and "boot_sum16" in msg for code, msg in bs["plan_errors"])
    assert bs["build_exc"] == "RomBuilderChecksumError" and "boot_sum16" in bs["build_msg"]
    assert bs["rb_action"] == "rollback_to_stock" and bs["rb_valid"] is False
    assert any(code == "checksum_failed" and "boot_sum16" in msg for code, msg in bs["rb_errors"])
    assert bs["rb_exc"] == "RomBuilderChecksumError" and "boot_sum16" in bs["rb_msg"]
    assert bs["writable_ok"] == {
        "sum16_a": {"plan_valid": True, "cs_valid": True},
        "vector_sum16": {"plan_valid": True, "cs_valid": True},
    }

    # 3. Tight-RAM auto_size_lt_ram_groups() -> AllocationError & plugin graceful handling.
    tr = data["tight_ram"]
    assert tr["tight_auto_exc"] == "AllocationError"
    assert tr["tiny_auto_exc"] == "AllocationError"
    assert tr["tiny_max_pool"] == 256
    assert tr["hint_fits"] is False and tr["hint_ovf_ram"] > 0
    assert tr["preview_fits"] is False and tr["preview_ovf"] > 0
    assert tr["plan_valid"] is False and "budget_exceeded" in tr["plan_codes"]
    assert tr["plan_ram_fits"] is False and tr["plan_ram_ovf"] > 0
    assert tr["plan_exc"] == "RomBuilderBudgetError"

    # 4. prefer_code_region=True on standalone can_telemetry for JK71B, JK75C, JK78C.
    for rid in ("JK71B", "JK75C", "JK78C"):
        pc = data["prefer_code"][rid]
        assert pc["prefer_flag"] is True
        assert pc["plan_valid"] is True and pc["alloc_count"] > 0
        assert pc["all_ge_0x20000"] is True and pc["plan_blocked_cal"] == 0
        assert pc["manifest_cal_windows"] == []
        assert pc["cal_edit_requires_full"] is False and pc["cal_edit_blocked"] == 0

    # 5. LTCF.allowed_windows byte-for-byte parity with overlay.
    lp = data["ltcf_parity"]
    for rid, exp_len in (("JK08A", 5), ("1ME3B", 6)):
        assert len(lp[rid]["ltcf_windows"]) == exp_len
        assert lp[rid]["ltcf_windows"] == lp[rid]["overlay_windows"]
        assert lp[rid]["pad_excluded"] is True and lp[rid]["tail_excluded"] is True
    assert lp["JK78C"]["ltcf_windows"] == [[0x8200, 0x20000]]
    assert lp["JK78C"]["overlay_windows"] == [[0x8200, 0x20000]]

    # 6. NonErasedFlashError diagnostic vs true fragmentation.
    ne = data["non_erased_vs_frag"]
    assert ne["direct_exc"] == "NonErasedFlashError" and "non-0xFF" in ne["direct_msg"]
    assert ne["jk71_valid"] is False and "budget_exceeded" in ne["jk71_codes"]
    assert ne["jk71_fits"] is False and ne["jk71_ovf"] == 0 and ne["jk71_frag"] is False
    assert "non-0xFF" in ne["jk71_notes"]
    assert ne["jk71_hint_fits"] is False and ne["jk71_hint_ovf"] == 0
    assert ne["jk71_hint_frag"] is False and "non-0xFF" in ne["jk71_hint_reason"]
    assert ne["jk78_valid"] is False and ne["jk78_ovf"] == 0 and ne["jk78_frag"] is True
    assert ne["jk78_hint_fits"] is False and ne["jk78_hint_ovf"] == 0
    assert ne["jk78_hint_frag"] is True

    # 7. VQBH.patch_pack_version == index_doc["pack_version"] == manifest["patch_pack_version"].
    pv = data["pack_version"]
    assert pv["index"].startswith("v1-") and len(pv["index"]) > 3
    for rid in ("JK08A", "1ME3B"):
        assert pv["builds"][rid]["vqbh"] == pv["index"]
        assert pv["builds"][rid]["manifest"] == pv["index"]

    # 8. auto_label & dynamic effective_feature_options on 1MY2A.
    ae = data["auto_and_effective"]
    if ae["has_sdk17_auto"]:
        assert ae["auto_labels"] == {
            "7mfk": "Auto (Layout Default: 3008 B)",
            "1me3b": "Auto (Layout Default: 16384 B)",
            "1my2a": "Auto (Maximum Fit)",
            "1nd": "Auto (Maximum Fit)",
            "1ek7a": "Auto (Maximum Fit)",
            "1ba0a": "Auto (Maximum Fit)",
            "jk78c": "Auto (Maximum Fit)",
        }
    my2a_max = int(ae["my2a_lt_pool_max"])
    lt_row, ct_lt_row, ms_ct_lt_row = ae["my2a_lt"], ae["my2a_ct_lt"], ae["my2a_ms_ct_lt"]
    for row in (lt_row, ct_lt_row, ms_ct_lt_row):
        assert row["valid"] is True
        assert row["pool"] % 64 == 0
        if row["eff"] is not None:
            assert row["eff"] == {"live_tuning": {"lt_pool_size": row["pool"]}}
    lt_pool, ct_lt_pool, ms_ct_lt_pool = lt_row["pool"], ct_lt_row["pool"], ms_ct_lt_row["pool"]
    assert lt_pool == my2a_max
    assert lt_pool > ct_lt_pool > ms_ct_lt_pool >= 256
    assert ae["my2a_ct"]["valid"] is True and ae["my2a_ct"]["pool"] == 0
    if ae["my2a_ct"]["eff"] is not None:
        assert ae["my2a_ct"]["eff"] == {}


_LIVE_TUNING_FLEET_BODY = r"""
from dataclasses import replace
from nulz.rom.defs import load_definition_pack
from nulz.rom.overlays import materialize_rom_overlay
from nulz_studio_sdk import (
    LiveTuningRomMeta,
    RomBuilderBudgetError,
    RomBuilderFeatureSelectionError,
)

vq_dir = Path(sys.argv[1])
imgs = {k: Path(v).read_bytes() for k, v in json.loads(sys.argv[2]).items()}
host = _make_host(vq_dir)
builder = host.rom_builders.get("nulz.vq.rom_builder")
lt_prov = host.live_tuning_providers.get("vq.ramtune_v1")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

pkg_name = type(builder).__module__.rsplit(".", 1)[0]
dp = importlib.import_module(f"{pkg_name}.data_pack").load_data_pack(vq_dir / "data")
rb_exec = importlib.import_module(f"{pkg_name}.rom_builder_exec")
vqrb = rb_exec.import_vq_rom_builder()
lt_mod = importlib.import_module(type(lt_prov).__module__)
ltp = lt_mod._import_live_tuning_protocol()

idx = dp.load_patch_pack_index()
rd_idx = dp.load_rom_defs_index()

# 1. Fleet metadata invariants across all patch-pack layouts and ROMs.
layouts_doc = idx["layouts"]
all_pp_roms = sorted({str(r).upper() for e in layouts_doc.values() for r in e["roms"]})
lt_supported_layouts = sorted(
    lid for lid, e in layouts_doc.items() if "live_tuning" in (e.get("supported_features") or ())
)
non_lt_layouts = sorted(
    lid
    for lid, e in layouts_doc.items()
    if "live_tuning" not in (e.get("supported_features") or ())
)
all_ready_and_supported_roms = sorted(
    {
        str(r).upper()
        for e in layouts_doc.values()
        if e.get("status") == "ready" and "live_tuning" in (e.get("supported_features") or ())
        for r in e["roms"]
    }
)
entry_6gg0c = next(
    item for item in rd_idx["code_layouts"] if item.get("code_layout_id") == "6gg0c"
)
deferred_6gg0c_roms = sorted(str(r).upper() for r in entry_6gg0c["roms"])
supported_ecus = list(lt_mod.VQ_LIVE_TUNING_SUPPORTED_ECUS)

bad_map_slots = []
for lid in sorted(layouts_doc):
    sh = dp.load_patch_pack_shard(lid, index_doc=idx)
    slots = sh["overlay_descriptor"]["map_slots"]
    if not slots or not all(isinstance(s, str) and "|" in s for s in slots):
        bad_map_slots.append(lid)


class _DummySession:
    def __init__(self, definition, image):
        self.definition = definition
        self.stock_bytes = bytes(image)
        self.working = bytearray(image)
        self.working_bytes = self.working

    def add_transaction_listener(self, _cb):
        return None

    def remove_transaction_listener(self, _cb):
        return None


class _SimLtTransport:
    def __init__(self, rom_bytes, cfg_addr, rom_def):
        self.cfg = vqrb.decode_ltcf_config(rom_bytes[cfg_addr : cfg_addr + 128])
        self.locked = True
        self.pool = bytearray(self.cfg.pool_size)
        self.scalar_shadow = bytearray(64)
        self.ms_limiter_shadow = bytearray(44)
        self.redirect_table = bytearray(ltp.MAX_SLOTS * 12)
        pm = rom_def.live_tuning.protocol_meta if rom_def.live_tuning is not None else {}
        direct_scalars = pm.get("direct_scalars") or ()
        for item in direct_scalars:
            if item.get("requires_mscf") or item.get("rom_addr") is None:
                continue
            soff = int(item["shadow_off"])
            tlen = int(item.get("total_bytes") or item["width"])
            raddr = int(item["rom_addr"])
            self.scalar_shadow[soff : soff + tlen] = rom_bytes[raddr : raddr + tlen]
        map0_by_sid = {}
        for tbl in rom_def.tables:
            meta = getattr(tbl, "live_tuning", None)
            if meta is None:
                continue
            tpm = meta.protocol_meta or {}
            csel = meta.context_selector or {}
            if tpm.get("capability") == "ms_limiter_shadow" and csel.get("active_map_slot") == 0:
                if tpm.get("scalar_id") is not None:
                    map0_by_sid[int(tpm["scalar_id"])] = tbl
        for item in direct_scalars:
            if not item.get("requires_mscf"):
                continue
            tbl = map0_by_sid.get(int(item["scalar_id"]))
            if tbl is None or tbl.address is None:
                continue
            base_sub = int((tbl.live_tuning.protocol_meta or {}).get("sub_off") or 0)
            soff, width = int(item["shadow_off"]), int(item["width"])
            for sub_off in item.get("allowed_sub_offs") or (0,):
                rel, boff = int(sub_off) - base_sub, soff + int(sub_off)
                if rel >= 0 and rel + width <= tbl.byte_length and boff + width <= 44:
                    self.ms_limiter_shadow[boff : boff + width] = rom_bytes[
                        tbl.address + rel : tbl.address + rel + width
                    ]

    def hello(self, page):
        if page == 0:
            return ltp.HelloPage0(
                protocol_version=self.cfg.protocol_version,
                pool_size=self.cfg.pool_size,
                locked=self.locked,
                stream_active=False,
                resp_overrun=False,
                active_count=0,
            )
        if page == 1:
            return ltp.HelloPage1(build_fingerprint=self.cfg.build_fingerprint)
        return ltp.HelloPage2(
            max_slots=self.cfg.max_slots,
            scalar_count=self.cfg.scalar_count,
            cap_flags=self.cfg.cap_flags,
        )

    def unlock(self, key, mode=ltp.UNLOCK_MODE_UNLOCK):
        if key != self.cfg.session_key:
            return int(ltp.Status.ERR_ARG)
        self.locked = mode != ltp.UNLOCK_MODE_UNLOCK
        return int(ltp.Status.OK)

    def discover_slots(self):
        return []

    def read_bytes(self, region, offset, length):
        if region == ltp.READ_REGION_POOL:
            return bytes(self.pool[offset : offset + length])
        if region == ltp.READ_REGION_SCALARS:
            return bytes(self.scalar_shadow[offset : offset + length])
        if region == ltp.READ_REGION_MS_LIMITERS:
            return bytes(self.ms_limiter_shadow[offset : offset + length])
        if region == ltp.READ_REGION_REDIRECT_TABLE:
            return bytes(self.redirect_table[offset : offset + length])
        raise ValueError(f"unsupported region {region}")

    def default_session_key_for_fingerprint(self, fp):
        return lt_mod.default_session_key_for_fingerprint(fp)


def _verify_lt_build(rid, features):
    raw = imgs[rid]
    built = builder.build(raw, _req(features))
    lt_addr = int(built.manifest["sections"]["LT_CFG"]["base"])
    ltcf = vqrb.decode_ltcf_config(built.rom_bytes[lt_addr : lt_addr + 128])
    ov_lt = built.resolution.overlay.live_tuning
    mat_def = materialize_rom_overlay(pack.by_id(rid), built.resolution)
    tp = _SimLtTransport(built.rom_bytes, lt_addr, mat_def)
    sess = _DummySession(mat_def, built.rom_bytes)
    mgr = lt_prov.create_manager(sess, object(), transport=tp, initial_active_map_slot=0)
    non_overlapping = all(
        a.rom_addr + a.byte_length <= b.rom_addr
        for a, b in zip(mgr._sorted_regions, mgr._sorted_regions[1:], strict=False)
    )
    st = mgr.arm()
    scalar_ids = [int(s["scalar_id"]) for s in ov_lt.protocol_meta["direct_scalars"]]
    pool_ok = int(mgr.pool_size) == int(ltcf.pool_size) == int(built.manifest["lt_pool_size"])
    return (
        {
            "cs_valid": bool(built.checksum_report and built.checksum_report.valid),
            "cap_flags": int(ltcf.cap_flags),
            "ltcf_windows": [list(w) for w in ltcf.allowed_windows],
            "overlay_windows": [list(w) for w in ov_lt.allowed_windows],
            "direct_scalar_ids": scalar_ids,
            "supports_rom": bool(lt_prov.supports_rom(mat_def)),
            "non_overlapping": bool(non_overlapping and len(mgr._sorted_regions) > 0),
            "armed": bool(st.armed and st.connected and not st.ram_diverged),
            "pool_match": pool_ok,
        },
        built,
        mat_def,
        tp,
        mgr,
    )


# 2. Real builds + LTCF + overlay + VqLiveTuningManager across representative archetypes.
res_1nd_lt, built_1nd_lt, mat_1nd_lt, tp_1nd_lt, mgr_1nd_lt = _verify_lt_build(
    "1ND0A", ("live_tuning",)
)
res_1nd_all, _, _, _, _ = _verify_lt_build(
    "1ND0A", ("map_switching", "can_telemetry", "live_tuning")
)
res_1ek_lt, _, _, _, _ = _verify_lt_build("1EK7A", ("live_tuning",))
res_1ba_all, _, _, _, _ = _verify_lt_build(
    "1BA0A", ("map_switching", "can_telemetry", "live_tuning")
)
res_jk78_ms_lt, _, _, _, _ = _verify_lt_build("JK78C", ("map_switching", "live_tuning"))

jk78_all_req = _req(("map_switching", "can_telemetry", "live_tuning"))
p_jk78_all = builder.plan(imgs["JK78C"], jk78_all_req)
jk78_all_exc, _ = _catch(lambda: builder.build(imgs["JK78C"], jk78_all_req), RomBuilderBudgetError)

# 3. ICC blocking on 1BF2A, 1CA5A, 1CJ1A, 1CJ1B vs non-ICC siblings 1BF0A, 1CA4A.
icc_out = {}
for rid in ("1BF2A", "1CA5A", "1CJ1A", "1CJ1B"):
    raw = imgs[rid]
    ins = builder.inspect(raw)
    lt_feat = ins.feature_by_id("live_tuning")
    ct_plan = builder.plan(raw, _req(("can_telemetry",)))
    ct_built = builder.build(raw, _req(("can_telemetry",)))
    fail_rows = {}
    for label, feats in (("lt", ("live_tuning",)), ("ct_lt", ("can_telemetry", "live_tuning"))):
        req_f = _req(feats)
        pf = builder.plan(raw, req_f)
        ef, _ = _catch(
            lambda r=raw, q=req_f: builder.build(r, q), RomBuilderFeatureSelectionError
        )
        fail_rows[label] = {
            "valid": bool(pf.valid),
            "codes": [d.code for d in pf.errors],
            "build_exc": ef,
        }
    sh_icc = dp.load_patch_pack_shard(ins.code_layout_id, index_doc=idx)
    spec_icc = vqrb.build_layout_spec_from_patch_pack(ins.code_layout_id, idx, sh_icc)
    mb_exc, _ = _catch(
        lambda r=raw, s=spec_icc: vqrb.allocate_mailboxes(
            r,
            s.hcan1_mailbox_table,
            allow_off_table_mb31_mb0_fallback=True,
            for_live_tuning=True,
        ),
        vqrb.MailboxAllocationError,
    )
    icc_out[rid] = {
        "ct_plan_valid": bool(ct_plan.valid),
        "ct_cs_valid": bool(ct_built.checksum_report and ct_built.checksum_report.valid),
        "ct_tx_mb": int(ct_built.manifest["tx_mailbox"]),
        "ct_rx_mb": int(ct_built.manifest["rx_mailbox"]),
        "lt_available": bool(lt_feat.available),
        "lt_reason": str(lt_feat.unavailable_reason),
        "fails": fail_rows,
        "supports_rom": bool(lt_prov.supports_rom(pack.by_id(rid))),
        "mb_lt_exc": mb_exc,
    }

non_icc_siblings = {}
for rid in ("1BF0A", "1CA4A"):
    ins = builder.inspect(imgs[rid])
    lt_feat = ins.feature_by_id("live_tuning")
    non_icc_siblings[rid] = {
        "lt_available": bool(lt_feat.available),
        "lt_reason": str(lt_feat.unavailable_reason),
    }

# 4. Guarded legacy scalar fallback in VqLiveTuningManager (allowlist JK08A vs non-allowlist 1ND0A).
res_jk08a_lt, built_jk08a_lt, mat_jk08a_lt, tp_jk08a_lt, mgr_jk08a_lt = _verify_lt_build(
    "JK08A", ("live_tuning",)
)


def _mgr_with_empty_direct_scalars(mat_def, rom_bytes, transport):
    empty_pm = dict(mat_def.live_tuning.protocol_meta)
    empty_pm["direct_scalars"] = []
    empty_def = replace(
        mat_def,
        live_tuning=LiveTuningRomMeta(
            protocol=mat_def.live_tuning.protocol,
            protocol_meta=empty_pm,
        ),
    )
    return lt_mod.VqLiveTuningManager(
        _DummySession(empty_def, rom_bytes), transport, initial_active_map_slot=0
    )


empty_mgr_1nd = _mgr_with_empty_direct_scalars(mat_1nd_lt, built_1nd_lt.rom_bytes, tp_1nd_lt)
empty_mgr_jk08a = _mgr_with_empty_direct_scalars(
    mat_jk08a_lt, built_jk08a_lt.rom_bytes, tp_jk08a_lt
)

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "fleet_meta": {
        "layout_count": len(layouts_doc),
        "rom_count": len(all_pp_roms),
        "all_pp_roms": all_pp_roms,
        "all_ready_and_supported_roms": all_ready_and_supported_roms,
        "lt_layout_count": len(lt_supported_layouts),
        "non_lt_layouts": non_lt_layouts,
        "supported_ecus": supported_ecus,
        "deferred_6gg0c_roms": deferred_6gg0c_roms,
        "bad_map_slots": bad_map_slots,
    },
    "archetypes": {
        "1ND0A_lt": res_1nd_lt,
        "1ND0A_all": res_1nd_all,
        "1EK7A_lt": res_1ek_lt,
        "1BA0A_all": res_1ba_all,
        "JK78C_ms_lt": res_jk78_ms_lt,
        "JK78C_all": {
            "valid": bool(p_jk78_all.valid),
            "codes": [d.code for d in p_jk78_all.errors],
            "flash_fits": bool(p_jk78_all.flash_budget.fits),
            "flash_ovf": int(p_jk78_all.flash_budget.overflow_bytes),
            "build_exc": jk78_all_exc,
        },
    },
    "icc": icc_out,
    "non_icc_siblings": non_icc_siblings,
    "no_legacy_fallback": {
        "jk08a_lt_cs_valid": bool(res_jk08a_lt["cs_valid"]),
        "jk08a_lt_armed": bool(res_jk08a_lt["armed"]),
        "jk08a_lt_direct_scalar_ids": res_jk08a_lt["direct_scalar_ids"],
        "jk08a_lt_only_s0": mgr_jk08a_lt._scalar_spec(0) is not None,
        "jk08a_lt_only_s7": mgr_jk08a_lt._scalar_spec(7) is None,
        "jk08a_lt_only_s8": mgr_jk08a_lt._scalar_spec(8) is None,
        "jk08a_lt_only_s9": mgr_jk08a_lt._scalar_spec(9) is None,
        "jk08a_is_mscf_7": bool(mgr_jk08a_lt._is_mscf_scalar_id(7)),
        "jk08a_is_mscf_8": bool(mgr_jk08a_lt._is_mscf_scalar_id(8)),
        "jk08a_empty_all_count": len(empty_mgr_jk08a._all_scalar_specs()),
        "jk08a_empty_s0_present": empty_mgr_jk08a._scalar_spec(0) is not None,
        "jk08a_empty_s7_present": empty_mgr_jk08a._scalar_spec(7) is not None,
        "jk08a_empty_s8_present": empty_mgr_jk08a._scalar_spec(8) is not None,
        "lt_only_s0": mgr_1nd_lt._scalar_spec(0) is not None,
        "lt_only_s7": mgr_1nd_lt._scalar_spec(7) is None,
        "lt_only_s8": mgr_1nd_lt._scalar_spec(8) is None,
        "lt_only_s9": mgr_1nd_lt._scalar_spec(9) is None,
        "is_mscf_7": bool(mgr_1nd_lt._is_mscf_scalar_id(7)),
        "is_mscf_8": bool(mgr_1nd_lt._is_mscf_scalar_id(8)),
        "empty_all_is_empty": empty_mgr_1nd._all_scalar_specs() == (),
        "empty_all_count": len(empty_mgr_1nd._all_scalar_specs()),
        "empty_s0_none": empty_mgr_1nd._scalar_spec(0) is None,
    },
}))
"""


def test_vq_live_tuning_fleet_ltcf_v1_icc_blocking_and_no_legacy_scalar_fallback(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify vq#448 LTCF v1 fleet invariants, archetype builds, ICC blocking, and no fallback."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct VqLiveTuningManager and fleet patch-pack probe requires studio_python",
    )
    rom_images = _resolve_vq_rom_images_dir(request)
    rom_paths = {rid: str(_stock_rom_path(rom_images, rid)) for rid in _FLEET_ROMS}

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _HOST_HELPER_PREAMBLE + _LIVE_TUNING_FLEET_BODY,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), json.dumps(rom_paths)],
        timeout=180.0,
    )

    # 1. Fleet metadata invariants: monotonic floors and exact set relations across the fleet.
    fm = data["fleet_meta"]
    assert fm["layout_count"] >= 33 and fm["rom_count"] >= 181
    non_lt_layouts = fm["non_lt_layouts"]
    assert "1cj1b" in non_lt_layouts
    assert fm["lt_layout_count"] >= 32
    assert fm["lt_layout_count"] == fm["layout_count"] - len(non_lt_layouts)
    supported_ecus = fm["supported_ecus"]
    assert len(supported_ecus) >= 177
    assert supported_ecus == sorted(set(supported_ecus))
    icc_set = set(_ICC_ROMS)
    deferred_6gg = set(fm["deferred_6gg0c_roms"])
    assert len(deferred_6gg) >= 6
    assert set(supported_ecus) == set(fm["all_ready_and_supported_roms"]) - icc_set
    assert icc_set.isdisjoint(supported_ecus)
    assert deferred_6gg.isdisjoint(supported_ecus)
    assert fm["bad_map_slots"] == []

    # 2. Real builds + checksums + LTCF + overlay + VqLiveTuningManager across archetypes.
    arch = data["archetypes"]
    for key in ("1ND0A_lt", "1ND0A_all", "1EK7A_lt", "1BA0A_all", "JK78C_ms_lt"):
        row = arch[key]
        assert row["cs_valid"] is True and row["supports_rom"] is True
        assert row["non_overlapping"] is True and row["armed"] is True and row["pool_match"] is True
        assert row["ltcf_windows"] == row["overlay_windows"]

    assert arch["1ND0A_lt"]["cap_flags"] == 0x6
    assert arch["1ND0A_lt"]["ltcf_windows"] == [[0x8200, 0x20000]]
    assert arch["1ND0A_lt"]["direct_scalar_ids"] == list(range(7))

    assert arch["1ND0A_all"]["cap_flags"] == 0x7
    assert len(arch["1ND0A_all"]["ltcf_windows"]) == 6
    assert arch["1ND0A_all"]["direct_scalar_ids"] == list(range(10))

    assert arch["1EK7A_lt"]["cap_flags"] == 0x6
    assert arch["1EK7A_lt"]["ltcf_windows"] == [[0x8200, 0x20000]]
    assert arch["1EK7A_lt"]["direct_scalar_ids"] == list(range(7))

    assert arch["1BA0A_all"]["cap_flags"] == 0x7
    assert len(arch["1BA0A_all"]["ltcf_windows"]) == 6
    assert arch["1BA0A_all"]["direct_scalar_ids"] == list(range(9))

    assert arch["JK78C_ms_lt"]["ltcf_windows"] == [[0x8200, 0x20000]]
    j78_all = arch["JK78C_all"]
    assert j78_all["valid"] is False and "budget_exceeded" in j78_all["codes"]
    assert j78_all["flash_fits"] is False and j78_all["flash_ovf"] > 0
    assert j78_all["build_exc"] == "RomBuilderBudgetError"

    # 3. Blocking live_tuning on all 4 ICC ROMs vs non-ICC siblings.
    expected_reasons = {
        "1BF2A": _ICC_MB_UNAVAILABLE_REASON,
        "1CA5A": _ICC_MB_UNAVAILABLE_REASON,
        "1CJ1A": _ICC_MB_UNAVAILABLE_REASON,
        "1CJ1B": _ICC_1CJ1B_UNAVAILABLE_REASON,
    }
    for rid in _ICC_ROMS:
        row = data["icc"][rid]
        assert row["ct_plan_valid"] is True and row["ct_cs_valid"] is True
        assert row["ct_tx_mb"] == 31 and row["ct_rx_mb"] == 0
        assert row["lt_available"] is False and row["lt_reason"] == expected_reasons[rid]
        for label in ("lt", "ct_lt"):
            fr = row["fails"][label]
            assert fr["valid"] is False and "invalid_feature_selection" in fr["codes"]
            assert fr["build_exc"] == "RomBuilderFeatureSelectionError"
        assert row["supports_rom"] is False
        assert row["mb_lt_exc"] == "MailboxAllocationError"

    for rid in ("1BF0A", "1CA4A"):
        assert data["non_icc_siblings"][rid] == {"lt_available": True, "lt_reason": ""}

    # 4. Guarded legacy scalar fallback in VqLiveTuningManager (allowlist JK08A vs 1ND0A).
    nlf = data["no_legacy_fallback"]
    assert nlf["jk08a_lt_cs_valid"] is True and nlf["jk08a_lt_armed"] is True
    assert nlf["jk08a_lt_direct_scalar_ids"] == list(range(7))
    assert nlf["jk08a_lt_only_s0"] is True
    assert nlf["jk08a_lt_only_s7"] is True
    assert nlf["jk08a_lt_only_s8"] is True
    assert nlf["jk08a_lt_only_s9"] is True
    assert nlf["jk08a_is_mscf_7"] is True and nlf["jk08a_is_mscf_8"] is True
    assert nlf["jk08a_empty_all_count"] > 0
    assert nlf["jk08a_empty_s0_present"] is True
    assert nlf["jk08a_empty_s7_present"] is True and nlf["jk08a_empty_s8_present"] is True
    assert nlf["lt_only_s0"] is True
    assert nlf["lt_only_s7"] is True and nlf["lt_only_s8"] is True and nlf["lt_only_s9"] is True
    assert nlf["is_mscf_7"] is True and nlf["is_mscf_8"] is True
    assert nlf["empty_all_is_empty"] is True and nlf["empty_all_count"] == 0
    assert nlf["empty_s0_none"] is True
