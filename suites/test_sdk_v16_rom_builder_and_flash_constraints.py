"""E2E tests for Studio SDK 1.6 (RomBuilderProvider, FlashWriteConstraints) and RomSession/Flash."""

from __future__ import annotations

import json
import os
import subprocess
import time
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import (
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from plugin_suites._conformance._checks import (
    assert_loaded_plugin_conformance,
    assert_unloaded_plugin_cleanup,
)
from plugin_suites._conformance.manifest import PluginManifestEntry

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e]

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_ROM_OVERLAY_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_rom_overlay"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_FLASH_PROVIDER_ID = "e2e.uds_flash"
_BUILDER_PLUGIN_ID = "e2e.zip.v16.builder"
_BUILDER_PROVIDER_ID = "e2e.zip.v16.rom_builder"
_RESOLVER_PLUGIN_ID = "e2e.zip.v16.flash_resolver"
_RESOLVER_ID = "e2e.zip.v16.flash_8k_resolver"
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_CALVAR_ECU_ID = "E2E_CALVAR8K"
_SUPER_ECU_ID = "E2E_SUPERS8K"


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


def _run_studio_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    args: list[str],
    *,
    timeout: float = 90.0,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    py_entries = [str(sdk_src)] if sdk_src.is_dir() else []
    py_entries.extend([str(studio_dir), str(REPO_ROOT), *parts])
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    proc = subprocess.run(
        [str(studio_python), "-c", script, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _write_zip(dest: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED) as archive:
        for rel_path, content in files.items():
            zinfo = zipfile.ZipInfo(filename=rel_path, date_time=_FIXED_ZIP_TIME)
            zinfo.external_attr = 0o100644 << 16
            archive.writestr(zinfo, content)
    return dest


def _build_rom_builder_plugin_zip(dest: Path, *, plugin_id: str, api_version: str) -> Path:
    manifest_toml = f"""[plugin]
id = "{plugin_id}"
name = "E2E SDK 1.6 ROM Builder"
version = "1.0.0"
api_version = "{api_version}"
entrypoint = "plugin:V16BuilderPlugin"
default_enabled = false
capabilities = ["rom_builder"]
description = "Synthetic SDK 1.6 RomBuilderProvider plugin for E2E verification."
"""
    plugin_py = f"""from nulz_studio_sdk import (
    PluginManifest,
    RomBuilderCapabilities,
    RomBuilderInspection,
)


class _ZipBuilder:
    provider_id = "{_BUILDER_PROVIDER_ID}"
    display_name = "E2E Zip ROM Builder"
    priority = 50

    def capabilities(self):
        return RomBuilderCapabilities(
            provider_id=self.provider_id,
            display_name=self.display_name,
        )

    def inspect(self, image, /, *, resolution=None, base_definition=None):
        del resolution, base_definition
        return RomBuilderInspection(
            provider_id=self.provider_id,
            supported=bool(image),
            rom_id="E2E_ZIP",
        )

    def plan(self, image, request, /, *, resolution=None, base_definition=None):
        del image, request, resolution, base_definition
        raise NotImplementedError

    def build(
        self,
        image,
        request,
        /,
        *,
        resolution=None,
        base_definition=None,
        on_progress=None,
        is_cancelled=None,
    ):
        del image, request, resolution, base_definition, on_progress, is_cancelled
        raise NotImplementedError


class V16BuilderPlugin:
    manifest = PluginManifest(
        plugin_id="{plugin_id}",
        name="E2E SDK 1.6 ROM Builder",
        version="1.0.0",
        api_version="{api_version}",
        capabilities=("rom_builder",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx):
        ctx.register_rom_builder(_ZipBuilder())

    def register_ui(self, ctx):
        del ctx
"""
    return _write_zip(
        dest,
        {
            "plugin.toml": manifest_toml.encode("utf-8"),
            "plugin.py": plugin_py.encode("utf-8"),
        },
    )


def _build_8k_flash_resolver_plugin_dir(plugin_root: Path) -> Path:
    """Create synthetic dir plugin resolving 8 KiB non-stock calibration_variant and superseded."""
    pkg = plugin_root / _RESOLVER_PLUGIN_ID
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "plugin.toml").write_text(
        f"""[plugin]
id = "{_RESOLVER_PLUGIN_ID}"
name = "E2E 8K Flash Resolver"
version = "1.0.0"
api_version = "1.5"
entrypoint = "plugin:FlashResolver8kPlugin"
default_enabled = true
capabilities = ["rom_image_resolver"]
description = "Resolves synthetic 8 KiB calibration_variant and superseded ROM images."
""",
        encoding="utf-8",
    )
    (pkg / "plugin.py").write_text(
        f"""from nulz_studio_sdk import PluginManifest, RomImageResolution


class _Flash8kResolver:
    resolver_id = "{_RESOLVER_ID}"
    display_name = "E2E 8K Resolver"
    priority = 10

    def resolve_image(self, image, /, *, base_definition=None, pack=None):
        del base_definition, pack
        if len(image) != 0x2000:
            return None
        tag = bytes(image[0x0010:0x001C])
        if tag == b"{_CALVAR_ECU_ID}":
            return RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="e2e_8k_calvar",
                checksum_layout_id="e2e_synth",
                base_xmlid="E2E_SYNTH_8K",
            )
        if tag == b"{_SUPER_ECU_ID}":
            return RomImageResolution(
                match_kind="superseded",
                code_layout_id="e2e_8k_super",
                checksum_layout_id="e2e_synth",
                base_xmlid="E2E_SYNTH_8K",
                warnings=("Superseded 8K synthetic image",),
            )
        return None


class FlashResolver8kPlugin:
    manifest = PluginManifest(
        plugin_id="{_RESOLVER_PLUGIN_ID}",
        name="E2E 8K Flash Resolver",
        version="1.0.0",
        api_version="1.5",
        capabilities=("rom_image_resolver",),
        builtin=False,
        source="external",
        default_enabled=True,
    )

    def register_core(self, ctx):
        ctx.register_rom_image_resolver(_Flash8kResolver())

    def register_ui(self, ctx):
        del ctx
""",
        encoding="utf-8",
    )
    return plugin_root


def _build_8k_nonstock_image(tag_id: str, *, rev_limit: int = 7350) -> bytes:
    """Build an 8 KiB image with a 12-byte non-stock embedded ID at 0x0010 and valid sum16."""
    buf = bytearray(build_synthetic_rom_image())
    raw_tag = tag_id.encode("ascii")
    assert len(raw_tag) == 12
    buf[0x0010:0x001C] = raw_tag
    packed = rev_limit.to_bytes(2, "big")
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")
    return bytes(buf)


_SDK_V16_CONTRACT_PROBE = r"""
import hashlib
import json
import sys
from pathlib import Path

import nulz.flashing as n_flash
import nulz.plugins as n_plug
import nulz.plugins.sdk as n_sdk
import nulz.rom as n_rom
import nulz_studio_sdk as sdk
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    SDK_VERSION,
    FlashWriteConstraints,
    PluginHost,
    ProtectedWriteWindow,
    ResourceBudgetSummary,
    RomBuilderCapabilities,
    RomBuilderDiagnostic,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderRegistry,
    RomBuilderRequest,
    RomBuilderResult,
    RomBuilderUnsupportedImageError,
    expected_confirmation_token,
    verify_plugin_contract,
)

valid_zip = Path(sys.argv[1])
bad_v15_zip = Path(sys.argv[2])

class _UnsupportedHighPri:
    provider_id = "p.high"
    display_name = "High Pri"
    priority = 10

    def capabilities(self):
        return RomBuilderCapabilities(provider_id=self.provider_id, display_name=self.display_name)

    def inspect(self, image, /, *, resolution=None, base_definition=None):
        del image, resolution, base_definition
        return RomBuilderInspection(
            provider_id=self.provider_id,
            supported=False,
            unsupported_reason="fallback-diag",
        )

    def plan(self, image, request, /, *, resolution=None, base_definition=None):
        del image, request, resolution, base_definition
        raise NotImplementedError

    def build(
        self,
        image,
        request,
        /,
        *,
        resolution=None,
        base_definition=None,
        on_progress=None,
        is_cancelled=None,
    ):
        del image, request, resolution, base_definition, on_progress, is_cancelled
        raise NotImplementedError


class _SupportedLowPri(_UnsupportedHighPri):
    provider_id = "p.low"
    display_name = "Low Pri"
    priority = 50

    def inspect(self, image, /, *, resolution=None, base_definition=None):
        del resolution, base_definition
        return RomBuilderInspection(
            provider_id=self.provider_id, supported=(image == b"OK"), rom_id="E2E_OK"
        )


class _MismatchId(_UnsupportedHighPri):
    provider_id = "p.mismatch"
    priority = 5

    def inspect(self, image, /, *, resolution=None, base_definition=None):
        del image, resolution, base_definition
        return RomBuilderInspection(provider_id="p.other", supported=True)


reg = RomBuilderRegistry()
reg.register(_SupportedLowPri())
reg.register(_UnsupportedHighPri())
hit_sup = reg.inspect_with_provider(b"OK")
hit_fb = reg.inspect_with_provider(b"NO")

reg_bad = RomBuilderRegistry([_MismatchId()])
mismatch_err = ""
try:
    reg_bad.inspect(b"OK", provider_id="p.mismatch")
except ValueError as exc:
    mismatch_err = str(exc)

missing_err = ""
try:
    reg.plan("p.missing", b"OK", RomBuilderRequest())
except RomBuilderUnsupportedImageError as exc:
    missing_err = exc.code

# Model validations: invalid RomBuilderPlan (valid=True with error) and RomBuilderResult sha256.
plan_err = ""
try:
    RomBuilderPlan(
        provider_id="p.low",
        valid=True,
        diagnostics=(RomBuilderDiagnostic(severity="error", code="boom", message="bad"),),
    )
except ValueError as exc:
    plan_err = str(exc)

res_ok = RomBuilderResult(
    provider_id="p.low",
    rom_bytes=b"BUILT",
    suggested_filename="custom_1me3b.bin",
)
bad_name_err = ""
try:
    RomBuilderResult(provider_id="p.low", rom_bytes=b"X", suggested_filename="../escape.bin")
except ValueError as exc:
    bad_name_err = str(exc)

# FlashWriteConstraints + ProtectedWriteWindow + 3-part supersession token.
win = ProtectedWriteWindow(0x100, 0x200, label="boot", reason="protected")
cons = FlashWriteConstraints(
    requires_full_write=False,
    full_write_reason="protected window",
    cal_only_blocked_windows=(win,),
)
tok_3part = expected_confirmation_token(
    "OLD_ID", "deadbeef12345678", supersession_pair=("OLD_ID", "NEW_ID")
)

# verify_plugin_contract API 1.5 rejection vs API 1.6 acceptance + unload cleanup.
rep_bad = verify_plugin_contract(bad_v15_zip)
rep_ok = verify_plugin_contract(valid_zip)
host = PluginHost()
host.load_core(
    include_entry_points=False,
    plugin_dirs=(valid_zip.parent,),
    enabled_ids=("e2e.zip.v16.builder",),
)
loaded_b = [p.provider_id for p in host.rom_builders.providers()]
unloaded = host.unload_plugin("e2e.zip.v16.builder")
after_b = [p.provider_id for p in host.rom_builders.providers()]

print(json.dumps({
    "sdk_version": SDK_VERSION,
    "api_version": PLUGIN_API_VERSION,
    "reexports_ok": (
        n_flash.FlashWriteConstraints is FlashWriteConstraints
        and n_flash.ProtectedWriteWindow is ProtectedWriteWindow
        and n_rom.RomBuilderRegistry is RomBuilderRegistry
        and n_plug.RomBuilderProvider is sdk.RomBuilderProvider
        and n_sdk.CAPABILITY_MIN_API_VERSIONS.get("rom_builder") == "1.6"
    ),
    "sup_provider": hit_sup[0].provider_id if hit_sup else None,
    "fb_provider": hit_fb[0].provider_id if hit_fb else None,
    "fb_supported": hit_fb[1].supported if hit_fb else None,
    "mismatch_err": bool(mismatch_err),
    "missing_code": missing_err,
    "plan_err": bool(plan_err),
    "res_sha_ok": res_ok.sha256 == hashlib.sha256(b"BUILT").hexdigest(),
    "bad_name_err": bool(bad_name_err),
    "budget_ok": (
        ResourceBudgetSummary(space="flash", total_bytes=1024, used_bytes=256, fits=True)
        .free_bytes
        == 768
    ),
    "blocks_overlap": cons.blocks_range(0x180, 0x300),
    "blocks_disjoint": cons.blocks_range(0x200, 0x300),
    "tok_3part": tok_3part,
    "rep_bad_passed": rep_bad.passed,
    "rep_bad_codes": [i.code for i in rep_bad.errors],
    "rep_ok_passed": rep_ok.passed,
    "loaded_b": loaded_b,
    "unloaded": unloaded,
    "after_b": after_b,
}))
"""


_OPEN_BYTES_PROBE = r"""
import json
import struct
import sys
from pathlib import Path

from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz.rom import RomSupersession, materialize_rom_overlay
from nulz.rom.defs import load_definition_pack
from nulz.rom.manager import RomSessionManager

ovl_dir = Path(sys.argv[1])
tmp_dir = Path(sys.argv[2])

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(
    host, ovl_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.rom_overlay"})
)
assert rec.state == "loaded", rec.error
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

def _make_ovl_img(tag):
    buf = bytearray(0x200)
    buf[0x10:0x1C] = b"E2E_OVL_BASE"
    buf[0x20:0x28] = tag
    struct.pack_into(">4H", buf, 0x40, 1000, 2000, 3000, 4000)
    struct.pack_into(">2H", buf, 0x48, 25, 75)
    struct.pack_into(">H", buf, 0x60, 6800)
    return bytes(buf)

mgr = RomSessionManager(
    checksum_registry=host.checksums,
    resolver_registry=host.rom_image_resolvers,
    overlay_registry=host.rom_overlay_providers,
)

# 1. Patched image via open_bytes(suggested_save_path=...)
sug = tmp_dir / "custom_build_out.bin"
sid_pat, sess_pat = mgr.open_bytes(
    _make_ovl_img(b"OVLPAT_A"),
    pack,
    suggested_save_path=sug,
)
entry_pat = mgr.entry(sid_pat)
initial_state = {
    "match_kind": sess_pat.resolution.match_kind if sess_pat.resolution else None,
    "never_saved": sess_pat.never_saved,
    "is_dirty": sess_pat.is_dirty,
    "source_path": sess_pat.source_path,
    "suggested_name": sess_pat.suggested_save_path.name if sess_pat.suggested_save_path else None,
    "label": entry_pat.label,
    "mod_bytes": sess_pat.modified_byte_count(),
    "in_dirty_sessions": any(e.session_id == sid_pat for e in mgr.dirty_sessions()),
}

# Edit + undo keeps is_dirty=True while modified_byte_count returns to 0.
orig_val = sess_pat.read_cell("rev_limit", 0, 0)
sess_pat.write_table_cells("rev_limit", {(0, 0): orig_val + 100.0})
sess_pat.undo()
after_undo = {
    "mod_bytes": sess_pat.modified_byte_count(),
    "is_dirty": sess_pat.is_dirty,
    "never_saved": sess_pat.never_saved,
}

# save() rejects with ValueError; export_file() preserves never_saved=True and source_path=None.
save_err = ""
try:
    sess_pat.save()
except ValueError as exc:
    save_err = str(exc)

exp_path = tmp_dir / "exported_copy.bin"
sess_pat.export_file(exp_path)
after_export = {
    "exp_exists": exp_path.is_file(),
    "never_saved": sess_pat.never_saved,
    "source_path": sess_pat.source_path,
}

# save_as() binds source_path and clears never_saved/is_dirty.
saved_path = tmp_dir / "saved_final.bin"
sess_pat.save_as(saved_path)
after_save_as = {
    "saved_exists": saved_path.is_file(),
    "source_matches": sess_pat.source_path == saved_path.resolve(),
    "never_saved": sess_pat.never_saved,
    "is_dirty": sess_pat.is_dirty,
}

# 2. Calibration variant + stock via open_bytes + mark_saved().
_sid_cv, sess_cv = mgr.open_bytes(_make_ovl_img(b"OVLCALVR"), pack)
_sid_st, sess_st = mgr.open_bytes(_make_ovl_img(b"OVLSTOCK"), pack)
cv_kind = sess_cv.resolution.match_kind if sess_cv.resolution else None
st_kind = sess_st.resolution.match_kind if sess_st.resolution else None
sess_st.mark_saved()

print(json.dumps({
    "initial": initial_state,
    "after_undo": after_undo,
    "save_err": save_err,
    "after_export": after_export,
    "after_save_as": after_save_as,
    "cv_kind": cv_kind,
    "st_kind": st_kind,
    "st_after_mark_saved": (sess_st.never_saved, sess_st.is_dirty),
}))
"""


_FLASHER_CONSTRAINTS_TOCTOU_PROBE = r"""
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

from lab.virtual_ecu.rom_fixture import (
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.flashing.engine import FlashPolicy, FlashStateMachine
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz.rom import RomSupersession, materialize_rom_overlay
from nulz.rom.defs import load_definition_pack
from nulz_studio_sdk import (
    FlashWriteConstraints,
    ProtectedWriteWindow,
    RomImageResolution,
    TransportConfig,
    expected_confirmation_token,
)

ecu_pack_dir = Path(sys.argv[1])
addr = sys.argv[2]
backup_dir = Path(sys.argv[3])
backup_dir.mkdir(parents=True, exist_ok=True)
host_addr, port_str = addr.rsplit(":", 1)
ctrl = VirtualEcuControlClient(host_addr, int(port_str))

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(
    host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
)
assert rec.state == "loaded", rec.error

can_prov = next(p for p in host.transports.providers() if p.provider_id == "e2e-virtual-can")
base_flash = host.flash_providers.get("e2e.uds_flash")
assert base_flash is not None
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])
rom_def = pack.by_id("E2E_SYNTH_8K")
assert rom_def is not None

def _build_img(tag_id, *, rev_limit=7250, block1_marker=None):
    buf = bytearray(build_synthetic_rom_image())
    if tag_id is not None:
        buf[0x0010:0x001C] = tag_id.encode("ascii")
    packed = rev_limit.to_bytes(2, "big")
    buf[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2] = packed
    buf[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2] = packed
    if block1_marker is not None:
        buf[0x1100] = block1_marker & 0xFF
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")
    return bytes(buf)

class _ConstrainedFlashProvider(type(base_flash)):
    def __init__(self):
        super().__init__()
        self.constraint_fn = None
        self.force_no_cal_range = False
        self.erase_calls = 0

    def capabilities(self):
        caps = super().capabilities()
        if self.force_no_cal_range:
            return replace(caps, cal_region_range=None)
        return caps

    def evaluate_write_constraints(
        self, image, *, reference_image=None, resolution=None, rom_definition=None
    ):
        if self.constraint_fn is None:
            return None
        return self.constraint_fn(image, reference_image, resolution, rom_definition)

    def write_blocks(self, connection, image, blocks, *, confirmed=False, on_progress=None):
        self.erase_calls += 1
        return super().write_blocks(
            connection, image, blocks, confirmed=confirmed, on_progress=on_progress
        )

def _open_conn():
    return can_prov.open(
        TransportConfig(
            provider_id="e2e-virtual-can",
            interface="virtual-can",
            channel=addr,
            bitrate=500000,
            listen_only=False,
        )
    )

def _token(ecu_id, img, *, sup=None, op="write"):
    import hashlib
    return expected_confirmation_token(
        ecu_id, hashlib.sha256(img).hexdigest(), operation=op, supersession_pair=sup
    )

def _blk_codes(res):
    return [c.code for c in res.preflight.blocking_failures] if res.preflight else []

def _live_policy(**kw):
    return FlashPolicy(read_only=False, dry_run=False, backup_dir=backup_dir, **kw)

def _run_write(
    prov, img, *, ecu_id, mode="block", resolution=None, policy=None,
    reference_image=None, sup=None, supersessions=None, op="write", rdef=None,
):
    eff_def = rom_def if rdef is None else rdef
    eff_pol = _live_policy() if policy is None else policy
    conn = _open_conn()
    try:
        sm = FlashStateMachine(checksum_registry=host.checksums)
        tok = _token(ecu_id, img, sup=sup, op=op)
        if op == "recovery":
            return sm.recover_ecu(
                prov,
                conn,
                img,
                rom_definition=eff_def,
                policy=eff_pol,
                confirmed=True,
                confirm_token=tok,
            )
        return sm.write_rom(
            prov,
            conn,
            img,
            rom_definition=eff_def,
            resolution=resolution,
            policy=eff_pol,
            confirmed=True,
            confirm_token=tok,
            mode=mode,
            reference_image=reference_image,
            supersessions=supersessions,
        )
    finally:
        conn.close()

out = {}
prov = _ConstrainedFlashProvider()

# 1. Non-stock calibration_variant: fail-closed without resolution or donor ECU; pass on match.
calvar_img = _build_img("E2E_CALVAR8K", rev_limit=7300)
calvar_res = RomImageResolution(
    match_kind="calibration_variant",
    code_layout_id="e2e_8k_calvar",
    checksum_layout_id="e2e_synth",
    base_xmlid="E2E_SYNTH_8K",
)
calvar_def = materialize_rom_overlay(rom_def, calvar_res)
with ctrl:
    ctrl.set_identity(sw_version="E2E_CALVAR8K")
r_no_res = _run_write(prov, calvar_img, ecu_id="E2E_CALVAR8K", resolution=None, rdef=calvar_def)
with ctrl:
    ctrl.set_identity(sw_version="E2E_SYNTH_8K")
r_donor_ecu = _run_write(
    prov, calvar_img, ecu_id="E2E_SYNTH_8K", resolution=calvar_res, rdef=calvar_def
)
with ctrl:
    ctrl.set_identity(sw_version="E2E_CALVAR8K")
r_calvar_ok = _run_write(
    prov, calvar_img, ecu_id="E2E_CALVAR8K", resolution=calvar_res, rdef=calvar_def
)
out["calvar"] = {
    "no_res_ok": r_no_res.ok,
    "no_res_codes": _blk_codes(r_no_res),
    "donor_ecu_ok": r_donor_ecu.ok,
    "donor_ecu_codes": _blk_codes(r_donor_ecu),
    "ok": r_calvar_ok.ok,
}

# 2. FlashWriteConstraints: planned-blocks guard, requires_full_write, and fail-closed exception.
with ctrl:
    ctrl.reset()
    ctrl.set_identity(sw_version="E2E_SYNTH_8K")
stock_mod = _build_img(None, rev_limit=7400, block1_marker=0x5A)

# Planned-blocks guard when cal_region_range is None: block 1 overlaps [0x1000, 0x1200).
prov.force_no_cal_range = True
prov.erase_calls = 0
prov.constraint_fn = lambda _i, _r, _res, _d: FlashWriteConstraints(
    requires_full_write=False,
    full_write_reason="block1 protected",
    cal_only_blocked_windows=(ProtectedWriteWindow(0x1000, 0x1200, label="blk1_guard"),),
)
r_planned_blk = _run_write(prov, stock_mod, ecu_id="E2E_SYNTH_8K", mode="block")
planned_erase_calls = prov.erase_calls
prov.force_no_cal_range = False

prov.constraint_fn = lambda _i, _r, _res, _d: FlashWriteConstraints(
    requires_full_write=True, full_write_reason="layout migration"
)
r_req_full_blk = _run_write(prov, stock_mod, ecu_id="E2E_SYNTH_8K", mode="block")
r_req_full_ok = _run_write(prov, stock_mod, ecu_id="E2E_SYNTH_8K", mode="full")

# Exception from evaluate_write_constraints blocks even mode="full" (fail-closed).
def _boom(_i, _r, _res, _d):
    raise RuntimeError("constraint probe failure")
prov.constraint_fn = _boom
r_exc_full = _run_write(prov, stock_mod, ecu_id="E2E_SYNTH_8K", mode="full")
out["constraints"] = {
    "req_full_blk_ok": r_req_full_blk.ok,
    "req_full_blk_codes": _blk_codes(r_req_full_blk),
    "req_full_ok": r_req_full_ok.ok,
    "planned_blk_ok": r_planned_blk.ok,
    "planned_blk_state": r_planned_blk.state,
    "planned_blk_codes": _blk_codes(r_planned_blk),
    "planned_erase_calls": planned_erase_calls,
    "planned_corrupted": r_planned_blk.ecu_corrupted_possible,
    "exc_full_ok": r_exc_full.ok,
    "exc_full_codes": _blk_codes(r_exc_full),
}

# 3. Post-readback TOCTOU: explicitly seed live ECU with 0x5A, pass clean reference_image=0x00.
ecu_live_5a = _build_img(None, rev_limit=7450, block1_marker=0x5A)
prov.constraint_fn = None
r_seed = _run_write(prov, ecu_live_5a, ecu_id="E2E_SYNTH_8K", mode="full")
assert r_seed.ok, r_seed.error
clean_ref = _build_img(None, rev_limit=7450, block1_marker=0x00)
target_toctou = _build_img(None, rev_limit=7500, block1_marker=0x00)
prov.erase_calls = 0
toctou_ref_markers = []
def _toctou_fn(_img, ref_img, _res, _def):
    toctou_ref_markers.append(None if ref_img is None else ref_img[0x1100])
    if ref_img is not None and ref_img[0x1100] == 0x5A:
        return FlashWriteConstraints(requires_full_write=True, full_write_reason="live ECU changed")
    return FlashWriteConstraints(requires_full_write=False)

prov.constraint_fn = _toctou_fn
r_toctou_blk = _run_write(
    prov, target_toctou, ecu_id="E2E_SYNTH_8K", mode="block", reference_image=clean_ref
)
toctou_erase_calls = prov.erase_calls
r_toctou_full = _run_write(
    prov, target_toctou, ecu_id="E2E_SYNTH_8K", mode="full", reference_image=clean_ref
)
out["toctou"] = {
    "blk_ok": r_toctou_blk.ok,
    "blk_state": r_toctou_blk.state,
    "blk_corrupted": r_toctou_blk.ecu_corrupted_possible,
    "blk_blocks_written": list(r_toctou_blk.blocks_written),
    "blk_erase_calls": toctou_erase_calls,
    "blk_backup_exists": bool(
        r_toctou_blk.backup_path and Path(r_toctou_blk.backup_path).is_file()
    ),
    "blk_ref_markers": toctou_ref_markers[:2],
    "full_ok": r_toctou_full.ok,
}

# 4. Opt-in bind_supersession_in_token=True (E2E_KNOWN_PREV_8K -> E2E_SYNTH_8K) & recovery bypass.
sup_entry = RomSupersession(
    source="E2E_KNOWN_PREV_8K",
    target="E2E_SYNTH_8K",
    kind="factory-update",
    requires_full_write=True,
)
supersessions = {sup_entry.source: sup_entry}
with ctrl:
    ctrl.set_identity(sw_version="E2E_KNOWN_PREV_8K")
prov.constraint_fn = None
img_def_2part = _build_img(None, rev_limit=7550, block1_marker=0x00)
img_3part = _build_img(None, rev_limit=7600, block1_marker=0x00)
img_recovery = _build_img(None, rev_limit=7650, block1_marker=0x00)
pol_default = _live_policy(allow_rom_id_mismatch=True, bind_supersession_in_token=False)
r_default_2part = _run_write(
    prov,
    img_def_2part,
    ecu_id="E2E_KNOWN_PREV_8K",
    mode="full",
    policy=pol_default,
    sup=None,
    supersessions=supersessions,
)
pol_bind = _live_policy(allow_rom_id_mismatch=True, bind_supersession_in_token=True)
r_2part = _run_write(
    prov,
    img_3part,
    ecu_id="E2E_KNOWN_PREV_8K",
    mode="full",
    policy=pol_bind,
    sup=None,
    supersessions=supersessions,
)
r_3part = _run_write(
    prov,
    img_3part,
    ecu_id="E2E_KNOWN_PREV_8K",
    mode="full",
    policy=pol_bind,
    sup=sup_entry,
    supersessions=supersessions,
)
# Recovery bypasses both constraint exceptions and supersession token binding.
prov.constraint_fn = _boom
r_recovery = _run_write(
    prov,
    img_recovery,
    ecu_id="E2E_KNOWN_PREV_8K",
    policy=pol_bind,
    sup=None,
    supersessions=supersessions,
    op="recovery",
)
out["supersession_token"] = {
    "default_two_part_ok": r_default_2part.ok,
    "default_two_part_blocks": list(r_default_2part.blocks_written),
    "two_part_ok": r_2part.ok,
    "two_part_codes": _blk_codes(r_2part),
    "three_part_ok": r_3part.ok,
    "three_part_blocks": list(r_3part.blocks_written),
    "recovery_ok": r_recovery.ok,
    "recovery_blocks": list(r_recovery.blocks_written),
}

print(json.dumps(out))
"""


def test_sdk_v16_rom_builder_contracts_verify_and_live_ui_zip_lifecycle(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify SDK 1.6 RomBuilder contracts, verify_plugin_contract, and live UI ZIP lifecycle."""
    valid_zip = _build_rom_builder_plugin_zip(
        tmp_path / "builder-v16.zip",
        plugin_id=_BUILDER_PLUGIN_ID,
        api_version="1.6",
    )
    bad_v15_zip = _build_rom_builder_plugin_zip(
        tmp_path / "builder-bad-v15.zip",
        plugin_id="e2e.zip.v15.bad_builder",
        api_version="1.5",
    )

    if studio_bin is None:
        data = _run_studio_json(
            studio_dir,
            studio_python,
            _SDK_V16_CONTRACT_PROBE,
            [str(valid_zip), str(bad_v15_zip)],
        )
        sdk_ver = tuple(int(p) for p in str(data["sdk_version"]).split(".")[:3])
        assert sdk_ver >= (1, 6, 0), data["sdk_version"]
        api_ver = tuple(int(p) for p in str(data["api_version"]).split(".")[:2])
        assert api_ver >= (1, 6), data["api_version"]
        assert data["reexports_ok"] is True
        assert data["sup_provider"] == "p.low"
        assert data["fb_provider"] == "p.high"
        assert data["fb_supported"] is False
        assert data["mismatch_err"] is True
        assert data["missing_code"] == "unsupported_image"
        assert data["plan_err"] is True
        assert data["res_sha_ok"] is True
        assert data["bad_name_err"] is True
        assert data["budget_ok"] is True
        assert data["blocks_overlap"] is True
        assert data["blocks_disjoint"] is False
        assert data["tok_3part"] == "FLASH-OLD_ID->NEW_ID-DEADBEEF"
        assert data["rep_bad_passed"] is False
        assert "capability_api_version_mismatch" in data["rep_bad_codes"]
        assert data["rep_ok_passed"] is True
        assert data["loaded_b"] == [_BUILDER_PROVIDER_ID]
        assert data["unloaded"] is True
        assert data["after_b"] == []

    # Live Studio UI: install SDK 1.6 rom_builder ZIP via PluginManagerDialog, verify & remove.
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    try:
        client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=valid_zip, accept=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_until(
            lambda: (
                "Installed and loaded"
                in str(client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", ""))
            ),
            timeout=15.0,
            description="SDK 1.6 rom_builder zip installed",
        )
        entry = PluginManifestEntry(
            plugin_id=_BUILDER_PLUGIN_ID,
            name="E2E SDK 1.6 ROM Builder",
            github_repo="nulz-org/e2e-v16-builder",
            asset_prefix="builder-",
            asset_suffix=".zip",
            api_version="1.6",
            default_enabled=False,
            requires_restart_on_toggle=False,
            suite_path="suites",
            local_checkout_dirname="",
            build_module="",
            build_pythonpath="",
            expected_capabilities=("rom_builder",),
            expected_rom_builders=(_BUILDER_PROVIDER_ID,),
        )
        assert_loaded_plugin_conformance(
            entry,
            client.get_plugin_host_info(),
            check_mcp_extra_servers=False,
        )

        # Uninstall via UI and verify clean rom_builders registry rollback.
        client.select_list_item({"ui_id": "dialog.plugins.table"}, text="E2E SDK 1.6 ROM Builder")
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.plugins.remove_btn"}).get("enabled")
            ),
            timeout=5.0,
            description="remove_btn enabled for SDK 1.6 builder plugin",
        )
        client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_until(
            lambda: (
                _BUILDER_PLUGIN_ID
                not in (client.get_plugin_host_info().get("loaded_plugin_ids") or ())
            ),
            timeout=15.0,
            description="SDK 1.6 builder plugin unloaded",
        )
        assert_unloaded_plugin_cleanup(entry, client.get_plugin_host_info())
    finally:
        client.dismiss_all_dialogs()


def test_rom_session_open_bytes_never_saved_and_save_as_lifecycle(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify RomSession.from_bytes and RomSessionManager.open_bytes never_saved semantics."""
    if studio_bin is not None:
        msg = "Direct RomSessionManager.open_bytes probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    data = _run_studio_json(
        studio_dir,
        studio_python,
        _OPEN_BYTES_PROBE,
        [str(_ROM_OVERLAY_DIR), str(tmp_path)],
    )
    assert data["initial"] == {
        "match_kind": "patched",
        "never_saved": True,
        "is_dirty": True,
        "source_path": None,
        "suggested_name": "custom_build_out.bin",
        "label": "custom_build_out.bin",
        "mod_bytes": 0,
        "in_dirty_sessions": True,
    }
    assert data["after_undo"] == {"mod_bytes": 0, "is_dirty": True, "never_saved": True}
    assert "no source path" in data["save_err"].lower()
    assert data["after_export"] == {"exp_exists": True, "never_saved": True, "source_path": None}
    assert data["after_save_as"] == {
        "saved_exists": True,
        "source_matches": True,
        "never_saved": False,
        "is_dirty": False,
    }
    assert data["cv_kind"] == "calibration_variant"
    assert data["st_kind"] == "known_stock"
    assert data["st_after_mark_saved"] == [False, False]


def _confirm_mode_entries(client: BridgeClient) -> list[str]:
    info = client.get_widget_info({"ui_id": "dialog.flash_confirm.mode"})
    count = int(info.get("count") or 0)
    entries: list[str] = []
    for idx in range(count):
        res = client.select_combo({"ui_id": "dialog.flash_confirm.mode"}, index=idx)
        entries.append(str(res.get("text", "")))
    if count > 0:
        client.select_combo({"ui_id": "dialog.flash_confirm.mode"}, index=0)
    return entries


def test_flash_dialog_live_ui_resolver_lookup_and_superseded_mode_lock(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify FlashDialog resolves non-stock images via resolver and locks superseded to full."""
    resolver_root = _build_8k_flash_resolver_plugin_dir(tmp_path / "extra_plugins")
    calvar_rom = tmp_path / "calvar_8k.bin"
    super_rom = tmp_path / "superseded_8k.bin"
    calvar_rom.write_bytes(_build_8k_nonstock_image(_CALVAR_ECU_ID, rev_limit=7350))
    super_rom.write_bytes(_build_8k_nonstock_image(_SUPER_ECU_ID, rev_limit=7450))

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_identity(sw_version=_CALVAR_ECU_ID)
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR, resolver_root),
            extra_enabled_plugins=(_ECU_PACK_ID, _RESOLVER_PLUGIN_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        client = session.client
        try:
            client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.select_combo({"ui_id": "dialog.flash.provider"}, data=_FLASH_PROVIDER_ID)
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.identify_btn"}).get("enabled")
                ),
                timeout=10.0,
                description="FlashDialog identify_btn enabled",
            )
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_until(
                lambda: (
                    _CALVAR_ECU_ID
                    in str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))
                ),
                timeout=15.0,
                description="FlashDialog identified calibration_variant ECU ID",
            )
            # Read live ECU baseline so diff-based block write mode is enabled for calvar.
            readback_path = tmp_path / "ecu_readback.bin"
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=readback_path, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: (
                    readback_path.is_file()
                    and bool(
                        client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")
                    )
                ),
                timeout=25.0,
                description="FlashDialog readback completed",
            )

            # 1. Load non-stock calibration_variant via Browse -> resolver finds base definition,
            #    local ROM ID audit matches embedded ID, and block write succeeds cleanly.
            client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=calvar_rom, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.write_btn"}).get("enabled")
                ),
                timeout=10.0,
                description="write_btn enabled for calibration_variant image",
            )
            log_off = len(
                str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))
            )
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            cv_modes = _confirm_mode_entries(client)
            assert len(cv_modes) >= 2, f"Expected block + full options for calvar: {cv_modes!r}"
            first_mode = cv_modes[0].lower()
            assert "full" not in first_mode and (
                "changed" in first_mode or "block" in first_mode
            ), f"Expected diff/block default mode for calvar, got {cv_modes!r}"
            client.click({"ui_id": "dialog.flash_confirm.confirm_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: (
                    "ecu write complete"
                    in str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))[
                        log_off:
                    ].lower()
                    and bool(
                        client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")
                    )
                ),
                timeout=25.0,
                description="calibration_variant write completed",
            )

            # 2. Load superseded image -> confirmation dialog restricts write modes to full only.
            ctrl.set_identity(sw_version=_SUPER_ECU_ID)
            client.click({"ui_id": "dialog.flash.identify_btn"})
            _wait_until(
                lambda: (
                    _SUPER_ECU_ID
                    in str(client.get_widget_info({"ui_id": "dialog.flash.log"}).get("text", ""))
                ),
                timeout=15.0,
                description="FlashDialog identified superseded ECU ID",
            )
            client.click({"ui_id": "dialog.flash.browse_image_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=super_rom, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.click({"ui_id": "dialog.flash.write_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash_confirm")
            super_modes = _confirm_mode_entries(client)
            assert len(super_modes) == 1 and "full" in super_modes[0].lower(), super_modes
            labels = [
                str(m.get("text", ""))
                for m in client.query({"class_name": "QLabel", "scope": "modal"}, limit=50).get(
                    "matches", []
                )
            ]
            assert any(
                "superseded rom image requires full flash write" in t.lower() for t in labels
            ), labels
            client.click({"ui_id": "dialog.flash_confirm.cancel_btn"})
            client.wait_for_modal(ui_id="dialog.flash")
        finally:
            client.dismiss_all_dialogs()


def test_flash_state_machine_write_constraints_toctou_and_supersession_token(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify FlashStateMachine write constraints, post-readback TOCTOU, and 3-part tokens."""
    if studio_bin is not None:
        msg = "Direct FlashStateMachine probe requires studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu:
        data = _run_studio_json(
            studio_dir,
            studio_python,
            _FLASHER_CONSTRAINTS_TOCTOU_PROBE,
            [str(_ECU_PACK_DIR), ecu.address, str(tmp_path / "backups")],
            timeout=90.0,
        )

    cv = data["calvar"]
    assert cv["no_res_ok"] is False and "rom_id_match" in cv["no_res_codes"]
    assert cv["donor_ecu_ok"] is False and "rom_id_match" in cv["donor_ecu_codes"]
    assert cv["ok"] is True

    cs = data["constraints"]
    assert cs["req_full_blk_ok"] is False and "write_mode" in cs["req_full_blk_codes"]
    assert cs["req_full_ok"] is True
    assert cs["planned_blk_ok"] is False
    assert cs["planned_blk_state"] == "error"
    assert "write_mode" in cs["planned_blk_codes"]
    assert cs["planned_erase_calls"] == 0
    assert cs["planned_corrupted"] is False
    assert cs["exc_full_ok"] is False and "write_constraints" in cs["exc_full_codes"]

    tc = data["toctou"]
    assert tc == {
        "blk_ok": False,
        "blk_state": "error",
        "blk_corrupted": False,
        "blk_blocks_written": [],
        "blk_erase_calls": 0,
        "blk_backup_exists": True,
        "blk_ref_markers": [0x00, 0x5A],
        "full_ok": True,
    }

    st = data["supersession_token"]
    assert st["default_two_part_ok"] is True and len(st["default_two_part_blocks"]) > 0
    assert st["two_part_ok"] is False and "operator_confirmation" in st["two_part_codes"]
    assert st["three_part_ok"] is True and len(st["three_part_blocks"]) > 0
    assert st["recovery_ok"] is True and len(st["recovery_blocks"]) > 0
