"""E2E tests for VQ Layer-0 verify_rom_image preflight, SM2 raw-CAN guard, and EEPROM probe logs.

Covers:
- ``vq#446``: Layer-0 ``verify_rom_image`` packaging, stdlib-only isolated import,
  ``runtime32`` / VQBH rollback / feature record / ``6GG0C`` / synthetic donor-prefix
  preflight guards, and ``prepare_write_plan`` reference alignment.
- ``vq#441``: ``HitachiCanFlashProvider`` raw-CAN SM2 fail-closed guard and
  ``preferred_transport_config("sm2", channel)``.
- ``vq#452``: EEPROM RAM-kernel probe ``PING 0xA0`` ``DEBUG`` logging without spurious
  ``WARNING`` records while preserving real operational ``WARNING`` logs on commit errors.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq._vq_rom_builder_helpers import (
    _resolve_vq_rom_images_dir,
    _stock_rom_path,
)
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json
from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import SH7058_ROM_SIZE, build_vq_synthetic_rom

if TYPE_CHECKING:
    from plugin_suites._conformance.packaging import ResolvedPluginPackage

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_PLUGIN_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_STDLIB_PROBE_MARKER = "__NULZ_VQ_LAYER0_STDLIB_JSON__:"

_REQUIRED_LAYER0_FILES: tuple[str, ...] = (
    "flashers_hitachi_verify.py",
    "vq_rom_builder/checksums.py",
    "vq_rom_builder/verify.py",
    "vq_rom_builder/_verify_compat.py",
    "vq_rom_builder/_verify_features.py",
    "vq_rom_builder/_patch_pack_build_validate.py",
    "vq_rom_builder/_vqbh_rollback.py",
    "vq_rom_builder/codecs.py",
    "vq_rom_builder/spec_loader.py",
)

_EXCLUDED_CLI_AND_DEVKIT_FILES: tuple[str, ...] = (
    "vq_rom_builder/__main__.py",
    "vq_rom_builder/_cli_common.py",
    "vq_rom_builder/_cli_ops.py",
    "vq_rom_builder/_cli_devkit.py",
    "vq_rom_builder/elf_parser.py",
    "vq_rom_builder/asm_prep.py",
    "vq_rom_builder/archetypes.py",
    "hitachi_flasher/__main__.py",
    "hitachi_flasher/cli.py",
    "hitachi_flasher/_cli_commands.py",
    "hitachi_flasher/_cli_transport.py",
    "hitachi_flasher/candlelight_isotp.py",
)

_PROBE_BOOTSTRAP = r"""
import importlib
import json
import sys
from pathlib import Path

from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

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

can_prov = host.transports.get("e2e-virtual-can")
hitachi = host.flash_providers.get("hitachi.can_native")
assert can_prov is not None and hitachi is not None

flash_mod = importlib.import_module(type(hitachi).__module__)
pkg = flash_mod.__package__
hf_mod = importlib.import_module(f"{pkg}.hitachi_flasher")
can_cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)
"""

_ISOLATED_STDLIB_LAYER0_PROBE = r"""
import importlib
import json
import pathlib
import sys

plugin_root = pathlib.Path(sys.argv[1])
jk08a_path = pathlib.Path(sys.argv[2])
sys.path.insert(0, str(plugin_root))

cs_mod = importlib.import_module("vq_rom_builder.checksums")
verify_mod = importlib.import_module("vq_rom_builder.verify")
compat_mod = importlib.import_module("vq_rom_builder._verify_compat")
features_mod = importlib.import_module("vq_rom_builder._verify_features")

patch_pack_dir = plugin_root / "data" / "patch-pack"
index_doc = json.loads((patch_pack_dir / "index.json").read_text(encoding="utf-8"))
jk08a_bytes = jk08a_path.read_bytes()

cs_res = cs_mod.verify_checksum_layout(
    jk08a_bytes,
    "sh7058_7mfkavn86",
    index_doc["checksum_schemas"],
)
verify_rep = verify_mod.verify_rom_image(jk08a_bytes, patch_pack=patch_pack_dir)

allowed_roots = (
    sys.stdlib_module_names
    | set(sys.builtin_module_names)
    | {"vq_rom_builder", "__main__"}
)
non_stdlib_roots = sorted(
    {name.split(".", 1)[0] for name in sys.modules} - allowed_roots
)

print(
    "__NULZ_VQ_LAYER0_STDLIB_JSON__:"
    + json.dumps(
        {
            "non_stdlib_roots": non_stdlib_roots,
            "checksum_valid": bool(cs_res.valid),
            "checksum_domain_count": len(cs_res.domains),
            "verify_ok": bool(verify_rep.ok),
            "verify_status": str(verify_rep.status),
            "verify_rom_id": str(verify_rep.rom_id),
            "verify_code_layout_id": str(verify_rep.code_layout_id),
            "verify_checksum_layout_id": str(verify_rep.checksum_layout_id),
            "verify_errors": [e.code for e in verify_rep.errors],
            "compat_callable": callable(getattr(compat_mod, "check_reference_and_mode", None)),
            "features_callable": callable(getattr(features_mod, "validate_feature_records", None)),
        }
    )
)
"""


def _skip_if_studio_bin(studio_bin: Path | None, reason: str) -> None:
    if studio_bin is not None:
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _assert_checksum_schemas_valid(index_doc: dict[str, Any]) -> None:
    schemas = index_doc["checksum_schemas"]
    assert len(schemas) >= 36
    referenced_schemas: set[str] = set()
    for entry in index_doc["layouts"].values():
        if entry.get("status") != "ready":
            continue
        default_id = entry.get("checksum_layout_id")
        if default_id:
            referenced_schemas.add(str(default_id))
        for rom_schema_id in (entry.get("checksum_layout_by_rom") or {}).values():
            referenced_schemas.add(str(rom_schema_id))
    assert referenced_schemas, "Expected ready layouts to reference checksum schemas"
    missing_schemas = sorted(referenced_schemas - set(schemas))
    assert not missing_schemas, f"Missing checksum schemas for ready layouts: {missing_schemas}"


def test_vq_zip_bundles_layer0_verify_and_excludes_cli_modules(
    request: pytest.FixtureRequest,
    vq_plugin_package: ResolvedPluginPackage,
    vq_plugin_dir: Path,
) -> None:
    """Verify Layer-0 verify/checksums bundling, CLI exclusions, and isolated stdlib execution."""
    zip_path = vq_plugin_package.zip_path
    plugin_root = vq_plugin_dir / _VQ_PLUGIN_ID

    with zipfile.ZipFile(zip_path, "r") as zf:
        zip_names = set(zf.namelist())
        plugin_meta = tomllib.loads(zf.read("plugin.toml").decode("utf-8"))["plugin"]
        assert plugin_meta["id"] == _VQ_PLUGIN_ID
        assert plugin_meta["api_version"] == "1.6"
        assert {"flash", "rom_builder"} <= set(plugin_meta["capabilities"])

        missing_in_zip = [f for f in _REQUIRED_LAYER0_FILES if f not in zip_names]
        assert not missing_in_zip, f"Missing Layer-0 files in {zip_path}: {missing_in_zip}"

        leaked_in_zip = [f for f in _EXCLUDED_CLI_AND_DEVKIT_FILES if f in zip_names]
        assert not leaked_in_zip, (
            f"Excluded CLI/devkit files present in {zip_path}: {leaked_in_zip}"
        )

        index_doc = json.loads(zf.read("data/patch-pack/index.json").decode("utf-8"))
        _assert_checksum_schemas_valid(index_doc)

    extracted_meta = tomllib.loads((plugin_root / "plugin.toml").read_text(encoding="utf-8"))[
        "plugin"
    ]
    assert extracted_meta["id"] == _VQ_PLUGIN_ID
    assert extracted_meta["api_version"] == "1.6"
    assert {"flash", "rom_builder"} <= set(extracted_meta["capabilities"])

    missing_on_disk = [f for f in _REQUIRED_LAYER0_FILES if not (plugin_root / f).is_file()]
    assert not missing_on_disk, f"Missing extracted Layer-0 files: {missing_on_disk}"

    leaked_on_disk = [f for f in _EXCLUDED_CLI_AND_DEVKIT_FILES if (plugin_root / f).exists()]
    assert not leaked_on_disk, f"Excluded CLI/devkit files present on disk: {leaked_on_disk}"

    disk_index = json.loads(
        (plugin_root / "data" / "patch-pack" / "index.json").read_text(encoding="utf-8")
    )
    _assert_checksum_schemas_valid(disk_index)

    rom_images_dir = _resolve_vq_rom_images_dir(request)
    jk08a_path = _stock_rom_path(rom_images_dir, "JK08A")

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            _ISOLATED_STDLIB_LAYER0_PROBE,
            str(plugin_root),
            str(jk08a_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Isolated stdlib Layer-0 probe failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    payload: dict[str, Any] | None = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_STDLIB_PROBE_MARKER):
            payload = json.loads(line[len(_STDLIB_PROBE_MARKER) :])
            break
    assert isinstance(payload, dict), f"Missing {_STDLIB_PROBE_MARKER} in stdout:\n{proc.stdout}"
    assert payload["non_stdlib_roots"] == []
    assert payload["checksum_valid"] is True
    assert payload["checksum_domain_count"] >= 4
    assert payload["verify_ok"] is True
    assert payload["verify_status"] == "stock"
    assert payload["verify_rom_id"] == "JK08A"
    assert payload["verify_code_layout_id"] == "7mfk"
    assert payload["verify_checksum_layout_id"] == "sh7058_7mfkavn86"
    assert payload["verify_errors"] == []
    assert payload["compat_callable"] is True
    assert payload["features_callable"] is True


_VERIFY_PREFLIGHT_PROBE_SCRIPT = (
    _PROBE_BOOTSTRAP
    + r"""
import copy
import hashlib
import struct
from nulz_studio_sdk import RomBuilderRequest

rom_paths = json.loads(sys.argv[4])
work_dir = Path(sys.argv[5])
work_dir.mkdir(parents=True, exist_ok=True)

builder = host.rom_builders.get("nulz.vq.rom_builder")
assert builder is not None

dp_mod = importlib.import_module(f"{pkg}.data_pack")
cs_mod = importlib.import_module(f"{pkg}.vq_rom_builder.checksums")
verify_mod = importlib.import_module(f"{pkg}.vq_rom_builder.verify")
vf_mod = importlib.import_module(f"{pkg}.vq_rom_builder._verify_features")

roms = {rid: Path(path).read_bytes() for rid, path in rom_paths.items()}
jk_stock, me3b_stock, jk78_stock = roms["JK08A"], roms["1ME3B"], roms["JK78C"]
rom_6gg, rom_1pn5b, rom_1a44h = roms["6GG0C"], roms["1PN5B"], roms["1A44H"]

idx = hitachi._data_pack.load_patch_pack_index()
assert idx is not None
schemas = idx["checksum_schemas"]
cs_7mfk = str(idx["layouts"]["7mfk"]["checksum_layout_by_rom"]["JK08A"])
anchor_7mfk = int(idx["layouts"]["7mfk"]["header_anchor_addr"])
shard_7mfk = hitachi._data_pack.load_patch_pack_shard("7mfk", index_doc=idx)
assert shard_7mfk is not None


def _recalc_dual_sum16(buf: bytearray) -> bytes:
    rep = hf_mod.verify_dual_sum16(buf)
    struct.pack_into(">H", buf, 0x8200, rep.cal_calculated)
    struct.pack_into(">H", buf, 0x20000, rep.code_calculated)
    return bytes(buf)


def _recalc_7mfk(buf: bytearray | bytes) -> bytes:
    return cs_mod.recalculate_checksum_layout(bytes(buf), cs_7mfk, schemas)


def _capture_verify_error(provider, image: bytes, **kwargs) -> str:
    try:
        provider.verify_target_image(image, **kwargs)
    except hf_mod.FlashSafetyViolationError as exc:
        return str(exc)
    raise AssertionError(f"Expected FlashSafetyViolationError for kwargs={kwargs!r}")


def _flash_summary(res) -> dict[str, object]:
    return {
        "ok": bool(res.ok),
        "ecu_modified": res.ecu_modified,
        "bytes_transferred": int(res.bytes_transferred),
        "detail": str(res.detail),
    }


built = builder.build(
    jk_stock,
    RomBuilderRequest(
        selected_features=("map_switching", "launch_control", "can_telemetry", "live_tuning")
    ),
)
jk_patched = bytes(built.rom_bytes)
clean_rep = hitachi.verify_target_image(jk_patched, mode="full")
assert clean_rep is not None and clean_rep.ok is True and clean_rep.rollback_verified is True
vqbh = clean_rep.vqbh
assert vqbh is not None

# 1. Corrupt runtime32 with valid dual-SUM16 on JK08A + unknown_code_fingerprint 1ME3B.
rt32_field = int(schemas[cs_7mfk]["runtime32"][0]["sum_field"])
bad_rt32_buf = bytearray(jk_stock)
bad_rt32_buf[rt32_field] ^= 0xFF
bad_rt32 = _recalc_dual_sum16(bad_rt32_buf)
bad_rt32_dual_ok = bool(hf_mod.verify_dual_sum16(bad_rt32).ok)

tampered_1me3b_buf = bytearray(me3b_stock)
tampered_1me3b_buf[0x20100] ^= 0x01
tampered_1me3b = _recalc_dual_sum16(tampered_1me3b_buf)
unknown_1me3b_err = _capture_verify_error(hitachi, tampered_1me3b, mode="full")
unknown_1me3b_direct = verify_mod.verify_rom_image(
    tampered_1me3b,
    patch_pack=idx,
    shard_loader=hitachi._verify_ctx.load_shard,
    supersessions_doc=hitachi._verify_ctx.get_supersessions(),
    rom_defs_index=hitachi._verify_ctx.get_rom_defs_index(),
)
unknown_1me3b_rt32_err = [
    f.code
    for f in unknown_1me3b_direct.errors
    if f.code == "checksum_domain_invalid" and f.details.get("kind") == "runtime32"
]

# 2. VQBH v2 unjournaled code mutation with recalculated checksums -> vqbh_rollback_failed.
bad_rb_buf = bytearray(jk_patched)
bad_rb_buf[0x00030000] ^= 0x5A
bad_rb = _recalc_7mfk(bad_rb_buf)
vqbh_rb_verify_err = _capture_verify_error(hitachi, bad_rb, mode="full")

# 3. Feature record tamper checks via verify_target_image (recalculated checksums).
lc_sec = vqbh.section_by_id["LC_CFG"]
can_sec = vqbh.section_by_id["CAN_CFG"]
lt_sec = vqbh.section_by_id["LT_CFG"]

bad_lccf_buf = bytearray(jk_patched)
bad_lccf_buf[lc_sec.end - 1] ^= 0xFF
lc_cfg_invalid_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_lccf_buf), mode="full")

enabled_lc_buf = bytearray(jk_patched)
enabled_lc_buf[lc_sec.flash_addr + 5] = 0x02
enabled_lc = _recalc_7mfk(enabled_lc_buf)
enabled_lc_with_hold_ok = bool(hitachi.verify_target_image(enabled_lc, mode="full").ok)

no_hold_dir = work_dir / "no_hold_pack"
(no_hold_dir / "patch-pack").mkdir(parents=True, exist_ok=True)
no_hold_shard = copy.deepcopy(shard_7mfk)
no_hold_shard["runtime_spec"]["build_spec"]["lc_eff_curve"]["hold_actuator"] = False
no_hold_canon = json.dumps(
    no_hold_shard, separators=(",", ":"), sort_keys=True, ensure_ascii=True
)
no_hold_idx = copy.deepcopy(idx)
no_hold_idx["layouts"] = {"7mfk": copy.deepcopy(idx["layouts"]["7mfk"])}
no_hold_idx["layouts"]["7mfk"]["shard_sha256"] = hashlib.sha256(
    no_hold_canon.encode("utf-8")
).hexdigest()
(no_hold_dir / "patch-pack" / "index.json").write_text(
    json.dumps(no_hold_idx), encoding="utf-8"
)
(no_hold_dir / "patch-pack" / str(no_hold_idx["layouts"]["7mfk"]["file"])).write_text(
    no_hold_canon, encoding="utf-8"
)
no_hold_provider = flash_mod.HitachiCanFlashProvider(
    data_pack=dp_mod.load_data_pack(no_hold_dir)
)
lc_no_hold_err = _capture_verify_error(no_hold_provider, enabled_lc, mode="full")
lc_no_hold_disabled_ok = bool(no_hold_provider.verify_target_image(jk_patched, mode="full").ok)

vqbh_secs = {s.section_id: (s.flash_addr, s.size) for s in vqbh.sections}
vqbh_fw = tuple((w.start, w.end) for w in vqbh.flash_windows)
eff_loc = vf_mod._locate_lc_eff(
    lc_cfg_addr=lc_sec.flash_addr,
    lc_cfg_size=lc_sec.size,
    vqbh_sections=vqbh_secs,
    vqbh_flash_windows=vqbh_fw,
    lc_eff_curve=shard_7mfk["runtime_spec"]["build_spec"]["lc_eff_curve"],
    is_vqbh=True,
)
assert eff_loc is not None
bad_eff_buf = bytearray(jk_patched)
bad_eff_buf[eff_loc[0] + 4] ^= 0x01
lc_eff_mismatch_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_eff_buf), mode="full")

misfire_buf = bytearray(jk_patched)
misfire_buf[0x00008C2E] = 1
lc_misfire_err = _capture_verify_error(hitachi, _recalc_7mfk(misfire_buf), mode="full")

bad_can_buf = bytearray(jk_patched)
bad_can_buf[can_sec.flash_addr + 10] ^= 0xFF
can_cfg_invalid_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_can_buf), mode="full")

bad_can_id_buf = bytearray(jk_patched)
alt_can_id = 0x6E0 if vqbh.base_can_id != 0x6E0 else 0x6D0
struct.pack_into(">H", bad_can_id_buf, can_sec.flash_addr + 8, alt_can_id)
can_base_id_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_can_id_buf), mode="full")

bad_lt_buf = bytearray(jk_patched)
bad_lt_buf[lt_sec.flash_addr : lt_sec.flash_addr + 4] = b"BAD!"
ltcf_invalid_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_lt_buf), mode="full")

bad_lt_pool_buf = bytearray(jk_patched)
alt_pool = 0x0400 if vqbh.lt_pool_size != 0x0400 else 0x0500
struct.pack_into(">H", bad_lt_pool_buf, lt_sec.flash_addr + 8, alt_pool)
ltcf_pool_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_lt_pool_buf), mode="full")

bad_lt_mscf_buf = bytearray(jk_patched)
orig_caps = struct.unpack_from(">H", bad_lt_mscf_buf, lt_sec.flash_addr + 10)[0]
struct.pack_into(">H", bad_lt_mscf_buf, lt_sec.flash_addr + 10, orig_caps ^ 0x0001)
ltcf_mscf_err = _capture_verify_error(hitachi, _recalc_7mfk(bad_lt_mscf_buf), mode="full")

# 4. Unqualified 6GG0C / 1UX0E guards.
gg_constraints_err = ""
try:
    hitachi.evaluate_write_constraints(rom_6gg)
except ValueError as exc:
    gg_constraints_err = str(exc)
gg_verify_err = _capture_verify_error(hitachi, rom_6gg, mode="full")

# 5. Synthetic donor-prefix (1A44H + 1PN5B[:0x8200] reference) and reference VQBH guards.
real_1a44h = rom_1pn5b[:0x8200] + rom_1a44h[0x8200:]
donor_no_ref_verify_err = _capture_verify_error(hitachi, rom_1a44h, mode="full")
donor_no_ref_constraints_err = ""
try:
    hitachi.evaluate_write_constraints(rom_1a44h)
except ValueError as exc:
    donor_no_ref_constraints_err = str(exc)

donor_same_layout_rep = hitachi.verify_target_image(
    rom_1a44h, reference_image=real_1a44h, mode="full"
)
donor_same_layout_constraints = hitachi.evaluate_write_constraints(
    rom_1a44h, reference_image=real_1a44h
)

donor_cross_stock_err = _capture_verify_error(
    hitachi, rom_1a44h, reference_image=me3b_stock, mode="full"
)
donor_vqbh_7mfk = rom_1a44h[:0x8200] + jk_patched[0x8200:]
donor_cross_vqbh_err = _capture_verify_error(
    hitachi, donor_vqbh_7mfk, reference_image=jk78_stock, mode="full"
)
donor_rebadged_buf = bytearray(rom_1a44h[:0x8200] + jk78_stock[0x8200:])
donor_rebadged_buf[0x8204:0x820F] = b"1ZZ99Z00000"
donor_rebadged_buf[0x820F:0x821A] = b"1ZZ99Z00000"
donor_cross_rebadged_err = _capture_verify_error(
    hitachi, _recalc_dual_sum16(donor_rebadged_buf), reference_image=jk_stock, mode="full"
)

donor_ref_full_err = _capture_verify_error(
    hitachi, real_1a44h, reference_image=rom_1a44h, mode="full"
)
donor_1me3b = rom_1a44h[:0x8200] + me3b_stock[0x8200:]
donor_ref_cal_err = _capture_verify_error(
    hitachi, me3b_stock, reference_image=donor_1me3b, mode="cal_only"
)

bad_ref_vqbh_buf = bytearray(jk_patched)
bad_ref_vqbh_buf[anchor_7mfk + 8] ^= 0xFF
bad_ref_vqbh = _recalc_7mfk(bad_ref_vqbh_buf)
ref_vqbh_cal_err = _capture_verify_error(
    hitachi, jk_stock, reference_image=bad_ref_vqbh, mode="cal_only"
)
ref_vqbh_full_rep = hitachi.verify_target_image(
    jk_stock, reference_image=bad_ref_vqbh, mode="full"
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(can_cfg) as conn:
    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    rt32_slice_before = ctrl.command("read_flash_slice", addr=rt32_field, size=4)["data_hex"]

    rt32_write = hitachi.write_rom(conn, bad_rt32, confirmed=True)
    rt32_blocks = hitachi.write_blocks(conn, bad_rt32, [8], confirmed=True)
    rt32_recover = hitachi.recover_ecu(conn, bad_rt32, confirmed=True)
    rb_write = hitachi.write_rom(conn, bad_rb, confirmed=True)
    gg_write = hitachi.write_rom(conn, rom_6gg, confirmed=True)
    gg_recover = hitachi.recover_ecu(conn, rom_6gg, confirmed=True)
    donor_recover = hitachi.recover_ecu(conn, rom_1a44h, confirmed=True)

    # Reference alignment (24d58ff56): write_rom(auto_cal_only=False, baseline_image=...) and
    # write_blocks(..., non-cal) after prime_reference(...) pass reference_image=None to plan.
    plan_refs: list[bool] = []
    orig_prepare = hitachi.prepare_write_plan

    def _spy_prepare(image, *, reference_image=None, **kwargs):
        plan_refs.append(reference_image is not None)
        return orig_prepare(image, reference_image=reference_image, **kwargs)

    hitachi._last_read = None
    hitachi.prepare_write_plan = _spy_prepare
    try:
        align_write_rom = hitachi.write_rom(
            conn, rom_1a44h, confirmed=True, auto_cal_only=False, baseline_image=real_1a44h
        )
        hitachi.prime_reference(conn, real_1a44h)
        # In AUTO 4 KiB block mode, cal blocks are 8..31; block 32 (0x20000) is non-cal.
        align_write_blocks = hitachi.write_blocks(conn, rom_1a44h, [32], confirmed=True)
    finally:
        hitachi.prepare_write_plan = orig_prepare

    rt32_slice_after = ctrl.command("read_flash_slice", addr=rt32_field, size=4)["data_hex"]
    ecu_stats = ctrl.get_stats()

payload = {
    "bad_rt32_dual_ok": bad_rt32_dual_ok,
    "rt32_write": _flash_summary(rt32_write),
    "rt32_blocks": _flash_summary(rt32_blocks),
    "rt32_recover": _flash_summary(rt32_recover),
    "rt32_slice_unchanged": rt32_slice_before == rt32_slice_after,
    "blocks_programmed": int(ecu_stats["stats"]["blocks_programmed"]),
    "unknown_1me3b_err": unknown_1me3b_err,
    "unknown_1me3b_status": str(unknown_1me3b_direct.status),
    "unknown_1me3b_rt32_err": unknown_1me3b_rt32_err,
    "vqbh_rb_verify_err": vqbh_rb_verify_err,
    "rb_write": _flash_summary(rb_write),
    "lc_cfg_invalid_err": lc_cfg_invalid_err,
    "enabled_lc_with_hold_ok": enabled_lc_with_hold_ok,
    "lc_no_hold_err": lc_no_hold_err,
    "lc_no_hold_disabled_ok": lc_no_hold_disabled_ok,
    "lc_eff_mismatch_err": lc_eff_mismatch_err,
    "lc_misfire_err": lc_misfire_err,
    "can_cfg_invalid_err": can_cfg_invalid_err,
    "can_base_id_err": can_base_id_err,
    "ltcf_invalid_err": ltcf_invalid_err,
    "ltcf_pool_err": ltcf_pool_err,
    "ltcf_mscf_err": ltcf_mscf_err,
    "gg_constraints_err": gg_constraints_err,
    "gg_verify_err": gg_verify_err,
    "gg_write": _flash_summary(gg_write),
    "gg_recover": _flash_summary(gg_recover),
    "donor_no_ref_verify_err": donor_no_ref_verify_err,
    "donor_no_ref_constraints_err": donor_no_ref_constraints_err,
    "donor_recover": _flash_summary(donor_recover),
    "donor_same_layout_ok": bool(donor_same_layout_rep.ok),
    "donor_same_layout_id": str(donor_same_layout_rep.code_layout_id),
    "donor_same_layout_requires_full": bool(donor_same_layout_constraints.requires_full_write),
    "donor_cross_stock_err": donor_cross_stock_err,
    "donor_cross_vqbh_err": donor_cross_vqbh_err,
    "donor_cross_rebadged_err": donor_cross_rebadged_err,
    "donor_ref_full_err": donor_ref_full_err,
    "donor_ref_cal_err": donor_ref_cal_err,
    "ref_vqbh_cal_err": ref_vqbh_cal_err,
    "ref_vqbh_full_ok": bool(ref_vqbh_full_rep.ok),
    "ref_vqbh_full_requires_full": bool(ref_vqbh_full_rep.requires_full_write),
    "ref_vqbh_full_warnings": [w.code for w in ref_vqbh_full_rep.warnings],
    "plan_refs": plan_refs,
    "align_write_rom": _flash_summary(align_write_rom),
    "align_write_blocks": _flash_summary(align_write_blocks),
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""
)


def test_vq_hitachi_verify_rom_image_preflight_and_donor_splice_guards(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify Layer-0 preflight blocks runtime32, VQBH, feature, 6GG0C, and donor defects."""
    _skip_if_studio_bin(
        studio_bin,
        "VQ flasher verify_rom_image preflight test requires source checkout",
    )

    rom_images_dir = _resolve_vq_rom_images_dir(request)
    rom_paths = {
        rid: str(_stock_rom_path(rom_images_dir, rid))
        for rid in ("JK08A", "1ME3B", "JK78C", "6GG0C", "1PN5B", "1A44H")
    }
    jk_stock = Path(rom_paths["JK08A"]).read_bytes()

    core = VirtualHitachiVqCore(cal_id="JK08A")
    core.state.rom = bytearray(jk_stock)
    core.state.rpm = 0.0
    core.state.vbat_v = 13.4
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, core=core)
    server.start()
    try:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _VERIFY_PREFLIGHT_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                f"{server.host}:{server.port}",
                json.dumps(rom_paths),
                str(tmp_path / "verify_work"),
            ],
            timeout=180.0,
        )
    finally:
        server.stop()

    assert probe["bad_rt32_dual_ok"] is True
    for key in ("rt32_write", "rt32_blocks", "rt32_recover"):
        res = probe[key]
        assert res["ok"] is False, f"{key} should fail closed: {res!r}"
        assert res["ecu_modified"] is False, f"{key} must not modify ECU: {res!r}"
        assert "checksum_domain_invalid" in res["detail"], res["detail"]
    assert probe["rt32_slice_unchanged"] is True
    assert probe["blocks_programmed"] == 0

    assert "checksum_domain_invalid" in probe["unknown_1me3b_err"]
    assert probe["unknown_1me3b_status"] == "unsupported"
    assert probe["unknown_1me3b_rt32_err"] == ["checksum_domain_invalid"]

    assert "vqbh_rollback_failed" in probe["vqbh_rb_verify_err"]
    assert probe["rb_write"]["ok"] is False
    assert probe["rb_write"]["ecu_modified"] is False
    assert "vqbh_rollback_failed" in probe["rb_write"]["detail"]

    assert "lc_cfg_invalid" in probe["lc_cfg_invalid_err"]
    assert probe["enabled_lc_with_hold_ok"] is True
    assert "lc_no_hold_actuator" in probe["lc_no_hold_err"]
    assert probe["lc_no_hold_disabled_ok"] is True
    assert "lc_efficiency_mismatch" in probe["lc_eff_mismatch_err"]
    assert "lc_misfire_marker_collision" in probe["lc_misfire_err"]
    assert "can_cfg_invalid" in probe["can_cfg_invalid_err"]
    assert "can_cfg_base_id_mismatch" in probe["can_base_id_err"]
    assert "ltcf_invalid" in probe["ltcf_invalid_err"]
    assert "ltcf_pool_size_mismatch" in probe["ltcf_pool_err"]
    assert "ltcf_mscf_flag_mismatch" in probe["ltcf_mscf_err"]

    assert "unqualified_1ux0e_image" in probe["gg_constraints_err"]
    assert "unqualified_1ux0e_image" in probe["gg_verify_err"]
    for key in ("gg_write", "gg_recover"):
        res = probe[key]
        assert res["ok"] is False, res
        assert res["ecu_modified"] is False, res
        assert "1ux0e" in res["detail"].lower() or "unqualified_1ux0e_image" in res["detail"]

    assert "synthetic_donor_prefix" in probe["donor_no_ref_verify_err"]
    assert "synthetic donor-prefix" in probe["donor_no_ref_constraints_err"].lower()
    assert probe["donor_recover"]["ok"] is False
    assert probe["donor_recover"]["ecu_modified"] is False
    assert "synthetic" in probe["donor_recover"]["detail"].lower()

    assert probe["donor_same_layout_ok"] is True
    assert probe["donor_same_layout_id"] == "jl26b"
    assert probe["donor_same_layout_requires_full"] is True

    assert "reference_layout_mismatch" in probe["donor_cross_stock_err"]
    assert "reference_layout_mismatch" in probe["donor_cross_vqbh_err"]
    assert "reference_layout_mismatch" in probe["donor_cross_rebadged_err"]

    assert "reference_synthetic_donor_prefix" in probe["donor_ref_full_err"]
    assert "reference_synthetic_donor_prefix" in probe["donor_ref_cal_err"]

    assert "cal_only_blocked_by_reference_vqbh" in probe["ref_vqbh_cal_err"]
    assert probe["ref_vqbh_full_ok"] is True
    assert probe["ref_vqbh_full_requires_full"] is True
    assert "reference_vqbh_invalid" in probe["ref_vqbh_full_warnings"]

    assert probe["plan_refs"] == [False, False]
    for key in ("align_write_rom", "align_write_blocks"):
        res = probe[key]
        assert res["ok"] is False, res
        assert res["ecu_modified"] is False, res
        assert "synthetic" in res["detail"].lower(), res["detail"]


_SM2_GUARD_PROBE_SCRIPT = (
    _PROBE_BOOTSTRAP
    + r"""
from nulz_studio_sdk import IsoTpRequestClient, ProtocolError, TransportConnection

stock_rom = Path(sys.argv[4]).read_bytes()
pref_sm2 = hitachi.preferred_transport_config("sm2", " SM2-USB ")
pref_pcan = hitachi.preferred_transport_config("python-can", "pcan0")
expected_tx, expected_rx = int(hitachi.config.tx_id), int(hitachi.config.rx_id)


class _ForwardingConn(TransportConnection):
    def __init__(self, inner, cfg: TransportConfig, *, hw_pdu: int | None) -> None:
        super().__init__(cfg)
        self._inner = inner
        self._hw_pdu = hw_pdu
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        return self._hw_pdu

    def flush(self) -> None:
        self._inner.flush()

    def send_frame(self, *args, **kwargs):
        return self._inner.send_frame(*args, **kwargs)

    def recv_frame(self, *args, **kwargs):
        return self._inner.recv_frame(*args, **kwargs)


class Sm2Connection(_ForwardingConn):
    pass


class _ProviderSm2Conn(_ForwardingConn):
    pass


def _capture_protocol_error(fn) -> str:
    try:
        fn()
    except ProtocolError as exc:
        return str(exc)
    raise AssertionError("Expected ProtocolError")


def _res_dict(res) -> dict[str, object]:
    return {"ok": bool(res.ok), "ecu_modified": res.ecu_modified, "detail": str(res.detail)}


def _check_raw_guard(target) -> dict[str, object]:
    build_errs, open_priv_errs, open_pub_errs = {}, {}, {}
    for op in (None, "read", "write", "recover"):
        key = "default" if op is None else op
        build_errs[key] = _capture_protocol_error(
            lambda o=op: hitachi._build_flasher(target, hf_mod, operation=o)
        )
        open_priv_errs[key] = _capture_protocol_error(
            lambda o=op: hitachi._open_flasher(target, operation=o).__enter__()
        )
        open_pub_errs[key] = _capture_protocol_error(
            lambda o=op: hitachi.open_flasher(target, operation=o).__enter__()
        )
    return {
        "build_errs": build_errs,
        "open_priv_errs": open_priv_errs,
        "open_pub_errs": open_pub_errs,
        "read_rom_err": _capture_protocol_error(lambda: hitachi.read_rom(target)),
        "verify_rom_err": _capture_protocol_error(lambda: hitachi.verify_rom(target, stock_rom)),
        "read_eep_err": _capture_protocol_error(lambda: hitachi.read_eeprom(target)),
        "write_rom": _res_dict(hitachi.write_rom(target, stock_rom, confirmed=True)),
        "write_blocks": _res_dict(hitachi.write_blocks(target, stock_rom, [8], confirmed=True)),
        "recover_ecu": _res_dict(hitachi.recover_ecu(target, stock_rom, confirmed=True)),
        "write_eeprom": _res_dict(hitachi.write_eeprom(target, b"\xff" * 4096, confirmed=True)),
    }


with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(can_cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)
    eep_before = ctrl.command("read_eeprom_slice", addr=0, size=64)["data_hex"]

    raw_sm2_cls = Sm2Connection(
        can_conn,
        TransportConfig(
            provider_id="e2e-virtual-can", interface="can", protocol="can", channel="SM2-USB"
        ),
        hw_pdu=None,
    )
    raw_sm2_pid = _ProviderSm2Conn(
        can_conn,
        TransportConfig(provider_id="sm2", interface="can", protocol="can", channel="SM2-USB"),
        hw_pdu=None,
    )
    hw_sm2 = Sm2Connection(
        can_conn,
        TransportConfig(
            provider_id="sm2", interface="iso15765", protocol="iso15765", channel="SM2-USB"
        ),
        hw_pdu=4095,
    )
    sw_isotp_over_hw_sm2 = IsoTpRequestClient(hw_sm2, use_hardware_isotp=False)

    guards = {
        "sm2_cls": _check_raw_guard(raw_sm2_cls),
        "sm2_pid": _check_raw_guard(raw_sm2_pid),
        "sw_isotp_hw_sm2": _check_raw_guard(sw_isotp_over_hw_sm2),
    }

    live_ops = {}
    for label, target in (("sm2_cls", raw_sm2_cls), ("sm2_pid", raw_sm2_pid)):
        ident = hitachi.identify_ecu(target)
        reboot = hitachi.reboot_ecu(target)
        live_ops[label] = {
            "rom_id": str(ident.rom_id),
            "rom_size": int(ident.rom_size),
            "in_bootloader": bool(ident.in_bootloader),
            "reboot_ok": bool(reboot.ok),
            "reboot_modified": reboot.ecu_modified,
            "reboot_detail": str(reboot.detail),
        }

    hw_sm2_allowed, vcan_allowed = {}, {}
    for op in (None, "read", "write", "recover"):
        key = "default" if op is None else op
        f_hw = hitachi._build_flasher(hw_sm2, hf_mod, operation=op)
        hw_sm2_allowed[key] = (
            isinstance(f_hw, hf_mod.HitachiCanFlasher)
            and getattr(getattr(f_hw.transport, "info", None), "max_pdu_size", None) == 4095
        )
        vcan_allowed[key] = isinstance(
            hitachi._build_flasher(can_conn, hf_mod, operation=op), hf_mod.HitachiCanFlasher
        )

    vcan_eep = hitachi.read_eeprom(can_conn, use_ram_kernel=True, auto_reboot=True)
    eep_after = ctrl.command("read_eeprom_slice", addr=0, size=64)["data_hex"]

payload = {
    "pref_sm2": None
    if pref_sm2 is None
    else {
        "provider_id": pref_sm2.provider_id,
        "channel": pref_sm2.channel,
        "interface": pref_sm2.interface,
        "protocol": pref_sm2.protocol,
        "bitrate": pref_sm2.bitrate,
        "listen_only": pref_sm2.listen_only,
        "options": dict(pref_sm2.options),
    },
    "expected_tx": expected_tx,
    "expected_rx": expected_rx,
    "pref_pcan_is_none": pref_pcan is None,
    "guards": guards,
    "live_ops": live_ops,
    "hw_sm2_allowed": hw_sm2_allowed,
    "vcan_allowed": vcan_allowed,
    "vcan_eep_len": len(vcan_eep),
    "eep_unchanged": eep_before == eep_after,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""
)


def test_vq_hitachi_sm2_raw_can_fail_closed_guard_and_preferred_config(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify raw-CAN SM2 guard fails closed on bulk ops while permitting identify/reboot."""
    _skip_if_studio_bin(
        studio_bin,
        "VQ flasher SM2 raw-CAN guard test requires source checkout",
    )

    stock_rom = build_vq_synthetic_rom("JK08A")
    stock_path = tmp_path / "jk08a_synth.bin"
    stock_path.write_bytes(stock_rom)

    core = VirtualHitachiVqCore(cal_id="JK08A", enable_10fa=True)
    core.state.rom = bytearray(stock_rom)
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, core=core)
    server.start()
    try:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _SM2_GUARD_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                f"{server.host}:{server.port}",
                str(stock_path),
            ],
            timeout=120.0,
        )
    finally:
        server.stop()

    assert probe["pref_sm2"] == {
        "provider_id": "sm2",
        "channel": "SM2-USB",
        "interface": "iso15765",
        "protocol": "iso15765",
        "bitrate": 500_000,
        "listen_only": False,
        "options": {
            "isotp_tx_id": probe["expected_tx"],
            "isotp_rx_id": probe["expected_rx"],
        },
    }
    assert probe["pref_pcan_is_none"] is True

    required_hint = 'preferred_transport_config("sm2", channel)'
    required_iface = 'interface="iso15765"'
    for variant, report in probe["guards"].items():
        for group_key in ("build_errs", "open_priv_errs", "open_pub_errs"):
            for op_key, msg in report[group_key].items():
                assert required_hint in msg and required_iface in msg, (
                    f"{variant}.{group_key}.{op_key}: {msg!r}"
                )
        for op_key in ("read_rom_err", "verify_rom_err", "read_eep_err"):
            msg = report[op_key]
            assert required_hint in msg and required_iface in msg, f"{variant}.{op_key}: {msg!r}"
        for op_key in ("write_rom", "write_blocks", "recover_ecu"):
            res = report[op_key]
            assert res["ok"] is False, f"{variant}.{op_key}: {res!r}"
            assert res["ecu_modified"] is False, f"{variant}.{op_key}: {res!r}"
            assert required_hint in res["detail"], f"{variant}.{op_key}: {res!r}"
        eep_res = report["write_eeprom"]
        assert eep_res["ok"] is False, f"{variant}.write_eeprom: {eep_res!r}"
        assert eep_res["ecu_modified"] is not True, f"{variant}.write_eeprom: {eep_res!r}"
        assert required_hint in eep_res["detail"], f"{variant}.write_eeprom: {eep_res!r}"

    for label in ("sm2_cls", "sm2_pid"):
        op = probe["live_ops"][label]
        assert op["rom_id"] == "JK08A"
        assert op["rom_size"] == SH7058_ROM_SIZE
        assert op["in_bootloader"] is False
        assert op["reboot_ok"] is True
        assert op["reboot_modified"] is False

    assert all(probe["hw_sm2_allowed"].values()), probe["hw_sm2_allowed"]
    assert all(probe["vcan_allowed"].values()), probe["vcan_allowed"]
    assert probe["vcan_eep_len"] == 4096
    assert probe["eep_unchanged"] is True


_EEPROM_LOG_PROBE_SCRIPT = (
    _PROBE_BOOTSTRAP
    + r"""
import logging

eep_proto_mod = importlib.import_module(f"{pkg}.hitachi_flasher.eep_kernel_protocol")
eep_ops_mod = importlib.import_module(f"{pkg}.hitachi_flasher.eep_kernel_ops")


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((int(record.levelno), record.getMessage()))

    def clear(self) -> None:
        self.records.clear()


eep_logger = logging.getLogger("hitachi_flasher.eep_kernel")
hf_root_logger = logging.getLogger("hitachi_flasher")
nulz_logger = logging.getLogger("nulz.flasher")

eep_handler = _CaptureHandler()
nulz_handler = _CaptureHandler()
eep_logger.setLevel(logging.DEBUG)
hf_root_logger.setLevel(logging.DEBUG)
nulz_logger.setLevel(logging.DEBUG)
eep_logger.addHandler(eep_handler)
nulz_logger.addHandler(nulz_handler)


def _clear_logs() -> None:
    eep_handler.clear()
    nulz_handler.clear()


def _snapshot_logs() -> dict[str, object]:
    return {
        "eep_warnings": [m for lvl, m in eep_handler.records if lvl >= logging.WARNING],
        "nulz_warnings": [m for lvl, m in nulz_handler.records if lvl >= logging.WARNING],
        "eep_debug": [m for lvl, m in eep_handler.records if lvl == logging.DEBUG],
        "nulz_debug": [m for lvl, m in nulz_handler.records if lvl == logging.DEBUG],
    }


class _StaticNrcTransport:
    def __init__(self, cmd: int, nrc_code: int) -> None:
        self._resp = bytes((0x7F, cmd & 0xFF, nrc_code & 0xFF))

    def flush(self) -> None:
        pass

    def request(self, pdu: bytes, *, timeout_s: float = 2.0) -> bytes:
        del pdu, timeout_s
        return self._resp


try:
    with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(can_cfg) as conn:
        ctrl.command("set_vq_state", rpm=0.0, vbat_v=13.4)

        _clear_logs()
        eep_orig = hitachi.read_eeprom(conn)
        read_logs = _snapshot_logs()

        _clear_logs()
        reboot_res = hitachi.reboot_ecu(conn)
        reboot_logs = _snapshot_logs()

        direct_nrc_results = {}
        for nrc_code in (0x80, 0x11):
            tr = _StaticNrcTransport(0xA0, nrc_code)
            client = eep_proto_mod.EepKernelClient(tr, clock=lambda: 0.0)
            flasher = hf_mod.HitachiCanFlasher(tr, clock=lambda: 0.0, sleep=lambda _s: None)

            _clear_logs()
            quiet_err = None
            try:
                client.ping(quiet=True)
            except eep_proto_mod.EepKernelNrcError as exc:
                quiet_err = {"cmd": exc.cmd, "err_code": exc.err_code}
            quiet_logs = _snapshot_logs()

            _clear_logs()
            loud_err = None
            try:
                client.ping()
            except eep_proto_mod.EepKernelNrcError as exc:
                loud_err = {"cmd": exc.cmd, "err_code": exc.err_code}
            loud_logs = _snapshot_logs()

            _clear_logs()
            probe_ret = eep_ops_mod._probe_active_ram_kernel(flasher, lambda: 0.0)
            probe_logs = _snapshot_logs()

            _clear_logs()
            eep_ops_mod._recover_ambiguous_upload_error(
                flasher, hf_mod.FlashProtocolError("dropped 71 82 frame"), lambda: 0.0
            )
            recover_logs = _snapshot_logs()

            direct_nrc_results[f"0x{nrc_code:02x}"] = {
                "quiet_err": quiet_err,
                "quiet_logs": quiet_logs,
                "loud_err": loud_err,
                "loud_logs": loud_logs,
                "probe_ret_is_none": probe_ret is None,
                "probe_logs": probe_logs,
                "recover_logs": recover_logs,
            }

        _clear_logs()
        ctrl.command("set_fault", eep_fail_commit_at=0x0020)
        modified_eep = bytearray(eep_orig)
        modified_eep[0x0020] ^= 0x5A
        try:
            fail_write = hitachi.write_eeprom(conn, bytes(modified_eep), confirmed=True)
        finally:
            ctrl.command("set_fault", eep_fail_commit_at=None)
        fault_logs = _snapshot_logs()
finally:
    eep_logger.removeHandler(eep_handler)
    nulz_logger.removeHandler(nulz_handler)

payload = {
    "eep_orig_len": len(eep_orig),
    "read_logs": read_logs,
    "reboot_ok": bool(reboot_res.ok),
    "reboot_logs": reboot_logs,
    "direct_nrc_results": direct_nrc_results,
    "fail_write": {"ok": bool(fail_write.ok), "detail": str(fail_write.detail)},
    "fault_logs": fault_logs,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""
)


def test_vq_eeprom_probe_ping_debug_logging_and_real_warning_preservation(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify probe PING 0xA0 logs at DEBUG (no WARNING) while commit NRC 0x0C emits WARNING."""
    _skip_if_studio_bin(
        studio_bin,
        "VQ EEPROM probe PING logging test requires source checkout",
    )

    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=0.0,
        cal_id="JK08A",
        enable_10fa=True,
    )
    server.start()
    try:
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _EEPROM_LOG_PROBE_SCRIPT,
            [
                str(vq_plugin_dir / _VQ_PLUGIN_ID),
                str(_ECU_PACK_PLUGIN_DIR),
                f"{server.host}:{server.port}",
            ],
            timeout=120.0,
        )
    finally:
        server.stop()

    assert probe["eep_orig_len"] == 4096
    assert probe["read_logs"]["eep_warnings"] == []
    assert probe["read_logs"]["nulz_warnings"] == []
    assert any("7fa011" in msg for msg in probe["read_logs"]["eep_debug"])
    assert any("7fa011" in msg for msg in probe["read_logs"]["nulz_debug"])

    assert probe["reboot_ok"] is True
    assert probe["reboot_logs"]["eep_warnings"] == []
    assert probe["reboot_logs"]["nulz_warnings"] == []
    assert any("7fa011" in msg for msg in probe["reboot_logs"]["eep_debug"])
    assert any("7fa011" in msg for msg in probe["reboot_logs"]["nulz_debug"])

    for nrc_code in (0x80, 0x11):
        entry = probe["direct_nrc_results"][f"0x{nrc_code:02x}"]
        expected_pdu = f"7fa0{nrc_code:02x}"

        assert entry["quiet_err"] == {"cmd": 0xA0, "err_code": nrc_code}
        assert entry["quiet_logs"]["eep_warnings"] == []
        assert entry["quiet_logs"]["nulz_warnings"] == []
        assert any(expected_pdu in msg for msg in entry["quiet_logs"]["eep_debug"])

        assert entry["loud_err"] == {"cmd": 0xA0, "err_code": nrc_code}
        assert any(expected_pdu in msg for msg in entry["loud_logs"]["eep_warnings"])
        assert any(expected_pdu in msg for msg in entry["loud_logs"]["nulz_warnings"])

        assert entry["probe_ret_is_none"] is True
        assert entry["probe_logs"]["eep_warnings"] == []
        assert entry["probe_logs"]["nulz_warnings"] == []
        assert any(expected_pdu in msg for msg in entry["probe_logs"]["eep_debug"])

        assert entry["recover_logs"]["eep_warnings"] == []
        assert entry["recover_logs"]["nulz_warnings"] == []
        assert any(expected_pdu in msg for msg in entry["recover_logs"]["eep_debug"])

    assert probe["fail_write"]["ok"] is False
    assert "VERIFY" in probe["fail_write"]["detail"]
    assert "0x0C" in probe["fail_write"]["detail"]
    assert any(
        "VERIFY" in msg and "7fa60c" in msg for msg in probe["fault_logs"]["eep_warnings"]
    ), probe["fault_logs"]
    assert any(
        "VERIFY" in msg and "7fa60c" in msg for msg in probe["fault_logs"]["nulz_warnings"]
    ), probe["fault_logs"]
