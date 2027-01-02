"""End-to-end integration tests for the real ``nulz.vq`` SDK 1.6 ROM Builder and Flasher.

Covers ``studio-e2e#52``, ``vq#437``, ``vq#438``, ``vq#428``, and ``vq#429``:
- Isolated API 1.6 ZIP loading, sharded patch-pack metadata (33+ layouts), SH7059
  ``coherent_snapshot_call`` / ``coherent_snapshot`` bindings (16 layouts), and
  ``hardware_verified_features`` flags.
- ``VqRomBuilderProvider`` inspect/plan/build, ``FeatureOptionsPanel`` option contracts,
  clean-defaults rebuild, stockless rollback-to-stock, ``superseded`` upgrade
  (``1A33C -> 1A44H``), fail-closed rejections (``6GG0C``, synthetic donor, checksum,
  Flash/RAM budget overflow and fragmentation), and ``VqLiveTuningManager`` fail-closed
  ``LTCF`` / multi-anchor ``VQBH`` resolution.
- ``HitachiCanFlashProvider.evaluate_write_constraints()``, live ``VirtualHitachiServer``
  Service ``0x23`` ``VQBH`` and reverse legacy non-VQBH probes, ``cal_only (34 81)`` vs
  ``Full Write (34 82)``, and post-readback TOCTOU guards.
- 8 SH7059 layouts (``1bu4a``, ``1ww3b``, ``1mh2a``, ``1nk6a``, ``1my2a``, ``6ga0b``,
  ``6gc0b``, ``6ge0c``) and 2 tight SH7058 layouts (``jk71b``, ``jk75c``).
- Live ``RomBuilderDialog`` GUI flow with the real ``nulz.vq`` plugin.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import _run_studio_python_json
from plugin_suites.vq.virtual_hitachi_ecu import VirtualHitachiVqCore
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    CAL_END,
    CAL_START,
    LOW_ROM_END,
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from plugin_suites._conformance.packaging import ResolvedPluginPackage

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_VQ_BUILDER_ID = "nulz.vq.rom_builder"
_ECU_PACK_PLUGIN_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"

_SH7059_ALL_16_LAYOUTS: tuple[str, ...] = (
    "1bu4a",
    "1ek7a",
    "1me3b",
    "1mh2a",
    "1my2a",
    "1nd",
    "1nk6a",
    "1pn5a",
    "1ww3b",
    "3wj0c",
    "6ga0b",
    "6gc0b",
    "6ge0c",
    "6wa0b",
    "ey00e",
    "jl26b",
)
_SH7059_COHERENT_CALL_BOUNDS = (0x02B6E0, 0x034600)
_SH7059_COHERENT_SYM_BOUNDS = (0x021218, 0x02137C)

_VQ428_EIGHT_LAYOUTS: tuple[tuple[str, str, bool], ...] = (
    ("1bu4a", "1BU4A", False),
    ("1ww3b", "1WW3B", False),
    ("1mh2a", "1MH2A", False),
    ("1nk6a", "1NK6A", False),
    ("1my2a", "1MY2A", False),
    ("6ga0b", "6GA0B", True),
    ("6gc0b", "6GC0B", True),
    ("6ge0c", "6GE0C", True),
)

_REQUIRED_LAYOUT_IDS: frozenset[str] = frozenset(
    {"7mfk", "1me3b", "jk78c", "jk71b", "jk75c", *_SH7059_ALL_16_LAYOUTS}
)
_HW_VERIFIED_7MFK: frozenset[str] = frozenset(
    {"map_switching", "launch_control", "can_telemetry", "rotational_idle", "live_tuning"}
)
_HW_VERIFIED_1ME3B: frozenset[str] = frozenset({"map_switching", "can_telemetry", "live_tuning"})
_TIGHT_SH7058_LAYOUTS: tuple[tuple[str, str], ...] = (("jk71b", "JK71B"), ("jk75c", "JK75C"))
_VQBH_SLOT_SIZE = 0x180


def _skip_if_studio_bin(studio_bin: Path | None, reason: str) -> None:
    if studio_bin is not None:
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _resolve_vq_rom_images_dir(request: pytest.FixtureRequest) -> Path:
    raw_vq_dir = request.config.getoption("--vq-dir")
    candidates: list[Path] = []
    if raw_vq_dir is not None and str(raw_vq_dir).strip():
        candidates.append(Path(str(raw_vq_dir)).expanduser().resolve() / "rom-images")
    candidates.append((REPO_ROOT.parent / "vq" / "rom-images").resolve())
    for cand in candidates:
        if cand.is_dir():
            return cand
    reason = "Real VQ stock ROM binaries (rom-images/) unavailable; pass --vq-dir"
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    raise AssertionError("unreachable")


def _stock_rom_path(rom_images_dir: Path, rom_id: str) -> Path:
    matches = sorted(rom_images_dir.glob(f"*-{rom_id.upper()}/*.bin"))
    assert matches, f"Missing stock ROM binary for {rom_id} under {rom_images_dir}"
    return matches[0]


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 20.0,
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


def _is_widget_visible(client: BridgeClient, ui_id: str) -> bool:
    res = client.query({"ui_id": ui_id, "visible_only": False}, limit=1)
    matches = res.get("matches")
    return bool(isinstance(matches, list) and matches and matches[0].get("visible"))


def _start_vq_server(cal_id: str, rom_bytes: bytes) -> VirtualHitachiServer:
    core = VirtualHitachiVqCore(cal_id=cal_id)
    core.state.rom = bytearray(rom_bytes)
    core.state.rpm = 0.0
    core.state.vbat_v = 13.4
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, core=core)
    server.start()
    return server


_HOST_HELPER_PREAMBLE = r"""
import importlib, json, struct, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk import RomBuilderRequest, TransportConfig
from nulz_studio_sdk.host_discovery import load_dir_plugin
from nulz_studio_sdk.protocols import IsoTpRequestClient


def _make_host(vq_dir, ecu_pack_dir=None):
    host = create_plugin_host(
        include_dbc=False, include_flashers=False, include_subaru=False, include_entry_points=False
    )
    vq_rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
    assert vq_rec.state == "loaded", f"nulz.vq failed: {vq_rec.state} {vq_rec.error}"
    if ecu_pack_dir is not None:
        ecu_rec = load_dir_plugin(
            host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
        )
        assert ecu_rec.state == "loaded", f"ecu pack failed: {ecu_rec.state} {ecu_rec.error}"
    return host


def _req(feats=(), **kw):
    return RomBuilderRequest(selected_features=tuple(feats), **kw)


def _can_cfg(addr):
    return TransportConfig(
        provider_id="e2e-virtual-can", interface="virtual-can",
        channel=addr, bitrate=500000, listen_only=False,
    )


class _DirectPduTransport:
    def __init__(self, can_conn):
        self._client = IsoTpRequestClient(can_conn, tx_id=0x7E0, rx_id=0x7E8)

    def request(self, pdu, *, timeout_s=2.0):
        return bytes(self._client.request(pdu, timeout_s=timeout_s))

    def flush(self):
        fn = getattr(self._client.connection, "flush", None)
        if callable(fn):
            fn()


def _catch(fn, exc_cls):
    try:
        fn()
    except exc_cls as exc:
        return type(exc).__name__, str(exc)
    return "", ""
"""


_ZIP_LOAD_AND_PATCH_PACK_PROBE = r"""
import importlib, json, sys
from pathlib import Path

zip_path, vq_dir = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
vq_repo_raw, sh7059_layouts = sys.argv[3].strip(), json.loads(sys.argv[4])
if vq_repo_raw:
    vq_repo = Path(vq_repo_raw).resolve()
    sys.path[:] = [
        e for e in sys.path
        if not e or (Path(e).resolve() != vq_repo and vq_repo not in Path(e).resolve().parents)
    ]

from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk import RomBuilderProvider
from nulz_studio_sdk.host_discovery import load_dir_plugin, load_zip_plugin

zip_host = create_plugin_host(
    include_dbc=False, include_flashers=False, include_subaru=False, include_entry_points=False
)
zrec = load_zip_plugin(zip_host, zip_path, disabled=frozenset())
assert zrec.state == "loaded", f"ZIP load failed: {zrec.state} {zrec.error}"
zbuilder = zip_host.rom_builders.get("nulz.vq.rom_builder")
assert zbuilder is not None
zcaps = zbuilder.capabilities()
zip_info = {
    "api_version": str(zrec.manifest.api_version),
    "has_rom_builder_cap": "rom_builder" in zrec.manifest.capabilities,
    "is_protocol_instance": isinstance(zbuilder, RomBuilderProvider),
    "provider_id": str(zbuilder.provider_id),
    "display_name": str(zbuilder.display_name),
    "caps": {
        "plan": bool(zcaps.supports_plan), "build": bool(zcaps.supports_build),
        "rebuild": bool(zcaps.supports_rebuild), "rollback": bool(zcaps.supports_rollback_to_stock),
        "superseded": bool(zcaps.supports_superseded_upgrade),
        "options": bool(zcaps.supports_feature_options),
        "transfer": bool(zcaps.supports_patch_settings_transfer),
    },
    "match_kinds": sorted(zcaps.supported_match_kinds),
    "unloaded": bool(zip_host.unload_plugin("nulz.vq")),
    "builder_after_unload": zip_host.rom_builders.get("nulz.vq.rom_builder") is None,
}

dir_host = create_plugin_host(
    include_dbc=False, include_flashers=False, include_subaru=False, include_entry_points=False
)
drec = load_dir_plugin(dir_host, vq_dir, disabled=frozenset())
assert drec.state == "loaded", f"dir load failed: {drec.state} {drec.error}"
pkg_name = type(dir_host.rom_builders.get("nulz.vq.rom_builder")).__module__.rsplit(".", 1)[0]
dp = importlib.import_module(f"{pkg_name}.data_pack").load_data_pack(vq_dir / "data")
layouts = dp.load_patch_pack_index()["layouts"]

sh7059_bindings = {}
for lid in sh7059_layouts:
    rs = dp.load_patch_pack_shard(lid)["runtime_spec"]
    if "can_hooks" in rs:
        ce = rs["can_hooks"]["coherent_snapshot_call"]
        ca, cs = int(ce["address"]), int(ce["stock"])
        sa = int(rs["can_symbols"]["coherent_snapshot"])
    else:
        bs = rs["build_spec"]
        ct_hooks = bs["static_hooks"]["can_telemetry"]
        hp = next(s.split("|") for s in ct_hooks if s.startswith("coherent_snapshot_call|"))
        ca, cs, sa = int(hp[1], 16), int(hp[2], 16), int(bs["base_symbols"]["CAN_MAIN_STOCK"])
    sh7059_bindings[lid] = {"call_addr": ca, "call_stock": cs, "sym_addr": sa}

hw_verified = {
    lid: list(layouts[lid].get("hardware_verified_features") or ())
    for lid in ("7mfk", "1me3b")
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "zip": zip_info,
    "layout_count": len(layouts),
    "layout_ids": sorted(layouts),
    "sh7059_bindings": sh7059_bindings,
    "hw_verified": hw_verified,
    "repo_modules_loaded": [m for m in ("patches", "romcore") if m in sys.modules],
}))
"""


def test_vq_api_v16_zip_loading_patch_pack_and_sh7059_coherent_snapshot_bindings(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_package: ResolvedPluginPackage,
    vq_plugin_dir: Path,
) -> None:
    """Verify API 1.6 ZIP loading, patch-pack layouts, and vq#438 SH7059 bindings."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct PluginHost ZIP and patch-pack inspection requires studio_python",
    )

    repo_arg = str(vq_plugin_package.repo_dir) if vq_plugin_package.repo_dir is not None else ""
    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _ZIP_LOAD_AND_PATCH_PACK_PROBE,
        [
            str(vq_plugin_package.zip_path),
            str(vq_plugin_dir / _VQ_PLUGIN_ID),
            repo_arg,
            json.dumps(list(_SH7059_ALL_16_LAYOUTS)),
        ],
        timeout=90.0,
    )

    z = data["zip"]
    assert z["api_version"] == "1.6"
    assert z["has_rom_builder_cap"] is True and z["is_protocol_instance"] is True
    assert z["provider_id"] == _VQ_BUILDER_ID and "Nissan VQ" in z["display_name"]
    assert z["caps"] == {
        "plan": True,
        "build": True,
        "rebuild": True,
        "rollback": True,
        "superseded": True,
        "options": True,
        "transfer": False,
    }
    assert z["match_kinds"] == ["calibration_variant", "known_stock", "patched", "superseded"]
    assert z["unloaded"] is True and z["builder_after_unload"] is True
    assert data["repo_modules_loaded"] == []
    assert data["layout_count"] >= 33
    assert set(data["layout_ids"]) >= _REQUIRED_LAYOUT_IDS

    call_lo, call_hi = _SH7059_COHERENT_CALL_BOUNDS
    sym_lo, sym_hi = _SH7059_COHERENT_SYM_BOUNDS
    bindings = data["sh7059_bindings"]
    assert set(bindings) == set(_SH7059_ALL_16_LAYOUTS)
    for lid in _SH7059_ALL_16_LAYOUTS:
        entry = bindings[lid]
        assert call_lo <= entry["call_addr"] <= call_hi, (lid, hex(entry["call_addr"]))
        assert sym_lo <= entry["sym_addr"] <= sym_hi, (lid, hex(entry["sym_addr"]))
        assert entry["call_stock"] == entry["sym_addr"], (lid, entry)

    hw = data["hw_verified"]
    assert set(hw["7mfk"]) >= _HW_VERIFIED_7MFK
    assert set(hw["1me3b"]) >= _HW_VERIFIED_1ME3B


_BUILDER_WORKFLOWS_BODY = r"""
from collections.abc import Mapping
from nulz_studio_sdk import (
    LiveTuningError, RomBuilderChecksumError, RomBuilderFeatureSelectionError,
    RomBuilderSupersededConfirmationError, RomBuilderTargetBaseImageError,
    RomBuilderUnsupportedImageError,
)

vq_dir = Path(sys.argv[1])
imgs = {k: Path(v).read_bytes() for k, v in json.loads(sys.argv[2]).items()}
host = _make_host(vq_dir)
builder = host.rom_builders.get("nulz.vq.rom_builder")
hitachi = host.flash_providers.get("hitachi.can_native")
resolver = host.rom_image_resolvers.get("nulz.vq.rom_resolver")
lt_prov = host.live_tuning_providers.get("vq.ramtune_v1")
lt_mod = importlib.import_module(type(lt_prov).__module__)
ltp = lt_mod._import_live_tuning_protocol()

jk08a, me3b, jk78c = imgs["JK08A"], imgs["1ME3B"], imgs["JK78C"]
rom_6gg0c, rom_1pn5a, rom_1pn5b, rom_1a44h = (
    imgs["6GG0C"], imgs["1PN5A"], imgs["1PN5B"], imgs["1A44H"],
)

# 1. 7mfk (JK08A) and 1me3b (1ME3B): inspect, options, precedence, build, rebuild, rollback.
insp_7mfk, insp_1me3b = builder.inspect(jk08a), builder.inspect(me3b)
plan_7mfk_empty = builder.plan(jk08a, _req())
_ct_lt_f = ("can_telemetry", "live_tuning")
_lt_o = lambda n: {"live_tuning": {"lt_pool_size": n}}
plan_7mfk_lt4k_ct = builder.plan(jk08a, _req(_ct_lt_f, feature_options=_lt_o(4096)))
plan_7mfk_lt4608_ct = builder.plan(jk08a, _req(_ct_lt_f, feature_options=_lt_o(4608)))
plan_1me3b_empty = builder.plan(me3b, _req())
lt_opt_1me3b = next(
    o for o in insp_1me3b.feature_by_id("live_tuning").options if o.option_id == "lt_pool_size"
)
max_lt_1me3b = max(int(ch.value) for ch in lt_opt_1me3b.choices)
plan_1me3b_max_lt = builder.plan(
    me3b, _req(("live_tuning",), feature_options={"live_tuning": {"lt_pool_size": max_lt_1me3b}})
)
lt_opt_spec = next(
    o for o in insp_7mfk.feature_by_id("live_tuning").options if o.option_id == "lt_pool_size"
)
lt_choices_ok = all(
    builder.plan(
        jk08a, _req(("live_tuning",), feature_options={"live_tuning": {"lt_pool_size": ch.value}})
    ).valid
    for ch in lt_opt_spec.choices
)

dual_can_ids, built_by_rom, reinsp_by_rom, rollback_exact = {}, {}, {}, {}
for label, raw in (("JK08A", jk08a), ("1ME3B", me3b)):
    req = _req(
        ("map_switching", "can_telemetry", "live_tuning"),
        feature_options={
            "can_telemetry": {"base_can_id": 0x6A0},
            "live_tuning": {"base_can_id": 0x6F0, "lt_pool_size": 0},
        },
    )
    assert builder.plan(raw, req).valid is True
    res = builder.build(raw, req)
    assert res.checksum_report is not None and res.checksum_report.valid is True
    dual_can_ids[label] = int(res.manifest["base_can_id"])
    built_by_rom[label] = res
    reinsp = builder.inspect(res.rom_bytes)
    reinsp_by_rom[label] = {
        "supported": bool(reinsp.supported), "match_kind": str(reinsp.match_kind),
        "can_rebuild_in_place": bool(reinsp.can_rebuild_in_place),
        "installed": sorted(reinsp.installed_features),
    }
    rb = builder.build(res.rom_bytes, _req())
    rollback_exact[label] = {
        "action_kind": str(rb.action_kind),
        "byte_identical": rb.rom_bytes == raw,
    }

# Clean-defaults rebuild resets mutated CAN_CFG/MS_SLOTS and rejects calibration_mode="preserve".
jk_fresh = builder.build(jk08a, _req(("map_switching", "can_telemetry")))
mut = bytearray(jk_fresh.rom_bytes)
mut[int(jk_fresh.manifest["sections"]["CAN_CFG"]["base"]) + 3] = 0x01
mut[int(jk_fresh.manifest["sections"]["MS_SLOTS"]["base"])] ^= 0xFF
mut_bytes = bytes(mut)
req_preserve = _req(("map_switching", "can_telemetry"), calibration_mode="preserve")
preserve_plan = builder.plan(mut_bytes, req_preserve)
preserve_exc, _ = _catch(
    lambda: builder.build(mut_bytes, req_preserve), RomBuilderFeatureSelectionError
)
rebuilt_clean = builder.build(
    mut_bytes, _req(("map_switching", "can_telemetry"), calibration_mode="clean_defaults")
)

# 2. Superseded upgrade (1A33C -> 1A44H).
sup_buf = bytearray(rom_1a44h)
sup_buf[:0x8200] = rom_1pn5b[:0x8200]
sup_buf[0x8204:0x820F] = b"11A33C00000"
sup_buf[0x820F:0x821A] = b"11A33C00000"
sup_buf[0x40000] ^= 0x5A
sup_src = bytes(sup_buf)

insp_sup = builder.inspect(sup_src)
plan_sup_missing = builder.plan(
    sup_src, _req(("map_switching",), calibration_mode="discard_source")
)
missing_tb_exc, _ = _catch(
    lambda: builder.build(
        sup_src,
        _req(("map_switching",), calibration_mode="discard_source", confirm_superseded=True),
    ),
    RomBuilderTargetBaseImageError,
)
bad_tb_cs = bytearray(rom_1a44h)
bad_tb_cs[0x009000:0x009002] = b"\xde\xad"
req_bad_tb = _req(
    ("map_switching",),
    calibration_mode="discard_source", confirm_superseded=True, target_base_image=bytes(bad_tb_cs),
)
plan_sup_bad_tb = builder.plan(sup_src, req_bad_tb)
bad_tb_exc, _ = _catch(lambda: builder.build(sup_src, req_bad_tb), RomBuilderTargetBaseImageError)
unconfirmed_exc, _ = _catch(
    lambda: builder.build(
        sup_src,
        _req(
            ("map_switching",),
            calibration_mode="discard_source", confirm_superseded=False,
            target_base_image=rom_1a44h,
        ),
    ),
    RomBuilderSupersededConfirmationError,
)
upgraded = builder.build(
    sup_src,
    _req(
        ("map_switching", "can_telemetry"),
        calibration_mode="discard_source", confirm_superseded=True, target_base_image=rom_1a44h,
    ),
)

# 3. Fail-closed rejections: 6GG0C, synthetic donor, checksum, Flash/RAM overflow & fragmentation.
insp_6gg = builder.inspect(rom_6gg0c)
build_6gg_exc, _ = _catch(
    lambda: builder.build(rom_6gg0c, _req(("map_switching",))), RomBuilderUnsupportedImageError
)
_, wc_6gg_err = _catch(lambda: hitachi.evaluate_write_constraints(rom_6gg0c), ValueError)

synth_donor = rom_1pn5a[:0x8200] + me3b[0x8200:]
insp_synth = builder.inspect(synth_donor)
_, wc_synth_err = _catch(lambda: hitachi.evaluate_write_constraints(synth_donor), ValueError)

bad_cs_jk = bytearray(jk08a)
bad_cs_jk[0x009000] ^= 0x55
plan_bad_cs = builder.plan(bytes(bad_cs_jk), _req())
bad_cs_exc, _ = _catch(lambda: builder.build(bytes(bad_cs_jk), _req()), RomBuilderChecksumError)

def _erased_runs(img, win):
    spans, cur = [], win.start
    for ex in sorted(win.excluded_ranges, key=lambda r: (r.start, r.end)):
        if cur < ex.start:
            spans.append((cur, ex.start))
        cur = max(cur, ex.end)
    if cur < win.end:
        spans.append((cur, win.end))
    runs = []
    for slo, shi in spans:
        pos = slo
        while (idx := img.find(b"\xff", pos, shi)) >= 0:
            end = idx + 1
            while end < shi and img[end] == 0xFF:
                end += 1
            runs.append((idx, end))
            pos = end
    return runs


def _dirty_erased_bytes(buf, runs, target_bytes):
    rem = target_bytes
    for lo, hi in runs:
        if rem <= 0:
            break
        take = min(hi - lo, rem)
        buf[lo : lo + take] = b"\xaa" * take
        rem -= take
    assert rem == 0, f"insufficient erased bytes to dirty {target_bytes} B (rem={rem})"


insp_jk78 = builder.inspect(jk78c)
assert insp_jk78 is not None and insp_jk78.supported
cal_win_jk78 = next(w for w in insp_jk78.flash_windows if w.in_cal_region and w.audited)
ordered_wins_jk78 = [
    cal_win_jk78,
    *(w for w in insp_jk78.flash_windows if w.audited and w.window_id != cal_win_jk78.window_id),
]
erased_runs_jk78 = [r for w in ordered_wins_jk78 for r in _erased_runs(jk78c, w)]
total_avail_jk78 = sum(hi - lo for lo, hi in erased_runs_jk78)
plan_jk78_ms = builder.plan(jk78c, _req(("map_switching",)))
plan_jk78_both = builder.plan(jk78c, _req(("map_switching", "can_telemetry")))
assert plan_jk78_ms.valid and plan_jk78_both.valid

used_ms_jk78 = int(plan_jk78_ms.flash_budget.used_bytes)
used_both_jk78 = int(plan_jk78_both.flash_budget.used_bytes)

dirty_ovf = bytearray(jk78c)
_dirty_erased_bytes(dirty_ovf, erased_runs_jk78, max(1, total_avail_jk78 - used_both_jk78 + 512))
plan_jk78_ovf = builder.plan(bytes(dirty_ovf), _req(("map_switching", "can_telemetry")))

ms_grp_bytes = {}
for sp in plan_jk78_ms.flash_budget.allocations:
    gkey = sp.atomic_group or sp.label
    ms_grp_bytes[gkey] = ms_grp_bytes.get(gkey, 0) + sp.size
max_ms_grp = max(ms_grp_bytes.values())
frag_step = max(256, max_ms_grp // 2)
dirty_frag = bytearray(jk78c)
for lo, hi in erased_runs_jk78:
    if hi - lo < max_ms_grp:
        continue
    pos = lo + frag_step
    while pos < hi:
        fence_end = min(hi, pos + 16)
        dirty_frag[pos:fence_end] = b"\xaa" * (fence_end - pos)
        pos = fence_end + frag_step
plan_jk78_frag = builder.plan(bytes(dirty_frag), _req())
jk78_frag_ms = plan_jk78_frag.feature_fit_hints["map_switching"]
dirty_neg = bytearray(jk78c)
_dirty_erased_bytes(dirty_neg, erased_runs_jk78, max(1, total_avail_jk78 - used_ms_jk78 + 512))
plan_jk78_neg = builder.plan(bytes(dirty_neg), _req())
plan_ram_ovf = builder.plan(
    jk08a, _req(("live_tuning",), feature_options={"live_tuning": {"lt_pool_size": 32768}})
)

# 4. Multi-anchor VQBH resolution (7mfk 0x0E1A00 + 1me3b 0x17FE00) and fail-closed LTCF.
multi_anchor = {}
for label, exp_anchor in (("JK08A", 0x0E1A00), ("1ME3B", 0x17FE00)):
    bres = built_by_rom[label]
    rimg = resolver.resolve_image(bres.rom_bytes)
    added_ids = {t["id"] if isinstance(t, Mapping) else t.id for t in rimg.overlay.added_tables}
    ltm = rimg.overlay.live_tuning
    multi_anchor[label] = {
        "anchor_matches": int(bres.manifest["header_anchor_addr"]) == exp_anchor,
        "match_kind": str(rimg.match_kind),
        "has_can_cfg_tables": (
            "patch:can_telemetry:enabled" in added_ids
            and "patch:can_telemetry:tick_divisor" in added_ids
        ),
        "lt_cfg_match": (
            int(ltm.protocol_meta["config_addr"])
            == int(bres.manifest["sections"]["LT_CFG"]["base"])
        ),
        "lt_pool_match": (
            int(ltm.protocol_meta["pool_base"]) == int(bres.manifest["lt_pool_ram_base"])
            and int(ltm.protocol_meta["pool_size"]) == int(bres.manifest["lt_pool_size"])
        ),
    }

jk_lt_res = built_by_rom["JK08A"]
jk_lt_meta = jk_lt_res.resolution.overlay.live_tuning
lt_cfg_base = int(jk_lt_res.manifest["sections"]["LT_CFG"]["base"])
corrupt_ltcf = bytearray(jk_lt_res.rom_bytes)
corrupt_ltcf[lt_cfg_base : lt_cfg_base + 4] = b"\xff\xff\xff\xff"


class _DummySession:
    def __init__(self, img):
        self.stock_bytes, self.working = img, bytearray(img)
        self.working_bytes = self.working
        self.definition = type(
            "Def",
            (),
            {
                "rom_id": type("Id", (), {"xmlid": "JK08A"})(),
                "live_tuning": jk_lt_meta,
                "tables": (),
            },
        )()
    def add_transaction_listener(self, _cb): return None
    def remove_transaction_listener(self, _cb): return None


class _DummyTransport:
    def default_session_key_for_fingerprint(self, fp): return fp
    def close(self): return None
    def hello(self, page):
        if page == 0:
            return ltp.HelloPage0(
                protocol_version=ltp.PROTOCOL_VERSION,
                pool_size=int(jk_lt_meta.protocol_meta["pool_size"]),
                locked=False, stream_active=False, resp_overrun=False, active_count=0,
            )
        if page == 1:
            return ltp.HelloPage1(build_fingerprint=0x374D464B)
        return ltp.HelloPage2(max_slots=16, scalar_count=7, cap_flags=0x0007)


mgr = lt_mod.VqLiveTuningManager(_DummySession(bytes(corrupt_ltcf)), _DummyTransport())
_, ltcf_err = _catch(mgr.arm, LiveTuningError)

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "hw_7mfk": {f.feature_id: bool(f.hardware_verified) for f in insp_7mfk.features},
    "hw_1me3b": {f.feature_id: bool(f.hardware_verified) for f in insp_1me3b.features},
    "windows_443": {
        "7mfk_flash_w": len(insp_7mfk.flash_windows), "7mfk_ram_w": len(insp_7mfk.ram_windows),
        "7mfk_empty_flash_total": int(plan_7mfk_empty.flash_budget.total_bytes),
        "7mfk_empty_flash_gap": int(plan_7mfk_empty.flash_budget.largest_free_gap_bytes),
        "7mfk_empty_ram_total": int(plan_7mfk_empty.ram_budget.total_bytes),
        "7mfk_empty_ram_gap": int(plan_7mfk_empty.ram_budget.largest_free_gap_bytes),
        "7mfk_lt4k_ct_valid": bool(plan_7mfk_lt4k_ct.valid),
        "7mfk_lt4k_ct_ram_fits": bool(plan_7mfk_lt4k_ct.ram_budget.fits),
        "7mfk_lt4k_ct_ram_ovf": int(plan_7mfk_lt4k_ct.ram_budget.overflow_bytes),
        "7mfk_frag_ct_valid": bool(plan_7mfk_lt4608_ct.valid),
        "7mfk_frag_ct_ram_fits": bool(plan_7mfk_lt4608_ct.ram_budget.fits),
        "7mfk_frag_ct_ram_frag": bool(plan_7mfk_lt4608_ct.ram_budget.fragmentation_blocked),
        "7mfk_frag_ct_ram_used": int(plan_7mfk_lt4608_ct.ram_budget.used_bytes),
        "7mfk_frag_ct_ram_ovf": int(plan_7mfk_lt4608_ct.ram_budget.overflow_bytes),
        "7mfk_frag_ct_codes": [d.code for d in plan_7mfk_lt4608_ct.errors],
        "1me3b_flash_w": len(insp_1me3b.flash_windows), "1me3b_ram_w": len(insp_1me3b.ram_windows),
        "1me3b_empty_flash_total": int(plan_1me3b_empty.flash_budget.total_bytes),
        "1me3b_empty_ram_total": int(plan_1me3b_empty.ram_budget.total_bytes),
        "1me3b_max_lt_choice": max_lt_1me3b, "1me3b_max_lt_valid": bool(plan_1me3b_max_lt.valid),
        "1me3b_auto_lt_pool": int(built_by_rom["1ME3B"].manifest["lt_pool_size"]),
    },
    "lt_opt": {
        "kind": str(lt_opt_spec.kind), "default": lt_opt_spec.default,
        "choices": [ch.value for ch in lt_opt_spec.choices], "all_valid": lt_choices_ok,
    },
    "dual_can_ids": dual_can_ids, "reinsp": reinsp_by_rom, "rollback": rollback_exact,
    "clean_rebuild": {
        "preserve_plan_valid": bool(preserve_plan.valid), "preserve_build_exc": preserve_exc,
        "rebuilt_action": str(rebuilt_clean.action_kind),
        "rebuilt_matches_fresh": rebuilt_clean.rom_bytes == jk_fresh.rom_bytes,
    },
    "superseded": {
        "supported": bool(insp_sup.supported),
        "requires_target_base": bool(insp_sup.requires_target_base_image),
        "source": str(insp_sup.supersession.source), "target": str(insp_sup.supersession.target),
        "splice_offset": int(insp_sup.supersession.splice_offset),
        "missing_valid": bool(plan_sup_missing.valid), "missing_tb_exc": missing_tb_exc,
        "missing_preview_flash": int(plan_sup_missing.flash_budget.used_bytes),
        "missing_preview_ram": int(plan_sup_missing.ram_budget.used_bytes),
        "missing_ct_hint_fits": bool(plan_sup_missing.feature_fit_hints["can_telemetry"].fits),
        "bad_tb_valid": bool(plan_sup_bad_tb.valid),
        "bad_tb_codes": [d.code for d in plan_sup_bad_tb.errors],
        "bad_tb_exc": bad_tb_exc, "unconfirmed_exc": unconfirmed_exc,
        "upgraded_action": str(upgraded.action_kind),
        "upgraded_bl_preserved": upgraded.rom_bytes[:0x8200] == sup_src[:0x8200],
        "upgraded_requires_full": bool(upgraded.write_constraints.requires_full_write),
        "upgraded_cs_valid": bool(upgraded.checksum_report and upgraded.checksum_report.valid),
        "upgraded_filename": str(upgraded.suggested_filename),
    },
    "rejections": {
        "6gg_supported": bool(insp_6gg and insp_6gg.supported),
        "6gg_codes": [d.code for d in insp_6gg.errors] if insp_6gg else [],
        "6gg_build_exc": build_6gg_exc, "6gg_wc_err": wc_6gg_err,
        "synth_supported": bool(insp_synth and insp_synth.supported),
        "synth_codes": [d.code for d in insp_synth.errors] if insp_synth else [],
        "synth_wc_err": wc_synth_err,
        "bad_cs_action": str(plan_bad_cs.action_kind), "bad_cs_valid": bool(plan_bad_cs.valid),
        "bad_cs_codes": [d.code for d in plan_bad_cs.errors], "bad_cs_exc": bad_cs_exc,
        "jk78_ovf_valid": bool(plan_jk78_ovf.valid),
        "jk78_ovf_codes": [d.code for d in plan_jk78_ovf.errors],
        "jk78_ovf_fits": bool(plan_jk78_ovf.flash_budget.fits),
        "jk78_ovf_bytes": int(plan_jk78_ovf.flash_budget.overflow_bytes),
        "jk78_frag_fits": bool(jk78_frag_ms.fits),
        "jk78_frag_blocked": bool(jk78_frag_ms.fragmentation_blocked),
        "jk78_neg_fits": bool(plan_jk78_neg.feature_fit_hints["map_switching"].fits),
        "jk78_neg_ovf": int(plan_jk78_neg.feature_fit_hints["map_switching"].overflow_flash_bytes),
        "ram_ovf_valid": bool(plan_ram_ovf.valid),
        "ram_ovf_codes": [d.code for d in plan_ram_ovf.errors],
        "ram_ovf_fits": bool(plan_ram_ovf.ram_budget.fits),
        "ram_ovf_bytes": int(plan_ram_ovf.ram_budget.overflow_bytes),
    },
    "multi_anchor": multi_anchor,
    "ltcf_err": ltcf_err,
}))
"""


def test_vq_rom_builder_inspect_plan_build_options_superseded_rollback_and_rejections(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify full VqRomBuilderProvider lifecycle, superseded upgrades, rejections, and LTCF."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct VqRomBuilderProvider contract probe requires studio_python",
    )
    rom_images = _resolve_vq_rom_images_dir(request)
    rom_paths = {
        rid: str(_stock_rom_path(rom_images, rid))
        for rid in ("JK08A", "1ME3B", "JK78C", "6GG0C", "1PN5A", "1PN5B", "1A44H")
    }

    data = _run_studio_python_json(
        studio_dir,
        studio_python,
        _HOST_HELPER_PREAMBLE + _BUILDER_WORKFLOWS_BODY,
        [str(vq_plugin_dir / _VQ_PLUGIN_ID), json.dumps(rom_paths)],
        timeout=180.0,
    )

    assert {fid for fid, flag in data["hw_7mfk"].items() if flag} >= _HW_VERIFIED_7MFK
    assert {fid for fid, flag in data["hw_1me3b"].items() if flag} >= _HW_VERIFIED_1ME3B

    w443 = data["windows_443"]
    assert w443["7mfk_flash_w"] == 1 and w443["7mfk_ram_w"] == 2
    assert w443["7mfk_empty_flash_total"] >= 180_000
    assert 0 < w443["7mfk_empty_flash_gap"] < w443["7mfk_empty_flash_total"]
    assert w443["7mfk_empty_ram_total"] >= 5_888
    assert 0 < w443["7mfk_empty_ram_gap"] < w443["7mfk_empty_ram_total"]
    assert w443["7mfk_lt4k_ct_valid"] is True and w443["7mfk_lt4k_ct_ram_fits"] is True
    assert w443["7mfk_lt4k_ct_ram_ovf"] == 0
    assert w443["7mfk_frag_ct_valid"] is False and w443["7mfk_frag_ct_ram_fits"] is False
    assert w443["7mfk_frag_ct_ram_frag"] is True and w443["7mfk_frag_ct_ram_ovf"] == 0
    assert w443["7mfk_frag_ct_ram_used"] <= w443["7mfk_empty_ram_total"]
    assert "budget_exceeded" in w443["7mfk_frag_ct_codes"]
    assert w443["1me3b_flash_w"] == 1 and w443["1me3b_ram_w"] == 1
    assert w443["1me3b_empty_flash_total"] >= 280_000
    assert w443["1me3b_empty_ram_total"] >= 25_600
    assert w443["1me3b_max_lt_choice"] >= 25_216 and w443["1me3b_max_lt_valid"] is True
    assert w443["1me3b_auto_lt_pool"] >= 16_384

    opt = data["lt_opt"]
    assert opt["kind"] == "choice" and opt["default"] == 0 and len(opt["choices"]) >= 3
    assert all(val == 0 or (isinstance(val, int) and val >= 256) for val in opt["choices"])
    assert opt["all_valid"] is True

    assert data["dual_can_ids"] == {"JK08A": 0x6A0, "1ME3B": 0x6A0}
    for label in ("JK08A", "1ME3B"):
        assert data["reinsp"][label] == {
            "supported": True,
            "match_kind": "patched",
            "can_rebuild_in_place": True,
            "installed": ["can_telemetry", "live_tuning", "map_switching"],
        }
        assert data["rollback"][label] == {
            "action_kind": "rollback_to_stock",
            "byte_identical": True,
        }

    assert data["clean_rebuild"] == {
        "preserve_plan_valid": False,
        "preserve_build_exc": "RomBuilderFeatureSelectionError",
        "rebuilt_action": "rebuild",
        "rebuilt_matches_fresh": True,
    }

    sup = data["superseded"]
    assert sup["supported"] is True and sup["requires_target_base"] is True
    assert sup["source"] == "1A33C" and sup["target"] == "1A44H"
    assert sup["splice_offset"] == LOW_ROM_END
    assert sup["missing_valid"] is False
    assert sup["missing_preview_flash"] > 0 and sup["missing_preview_ram"] > 0
    assert sup["missing_ct_hint_fits"] is True
    assert sup["missing_tb_exc"] == "RomBuilderTargetBaseImageError"
    assert sup["bad_tb_valid"] is False and "invalid_target_base_image" in sup["bad_tb_codes"]
    assert sup["bad_tb_exc"] == "RomBuilderTargetBaseImageError"
    assert sup["unconfirmed_exc"] == "RomBuilderSupersededConfirmationError"
    assert sup["upgraded_action"] == "superseded_upgrade"
    assert sup["upgraded_bl_preserved"] is True and sup["upgraded_requires_full"] is True
    assert sup["upgraded_cs_valid"] is True and "1A33C_to_1A44H" in sup["upgraded_filename"]

    rej = data["rejections"]
    assert rej["6gg_supported"] is False and "unqualified_1ux0e_image" in rej["6gg_codes"]
    assert rej["6gg_build_exc"] == "RomBuilderUnsupportedImageError"
    assert "unqualified_1ux0e_image" in rej["6gg_wc_err"]
    assert rej["synth_supported"] is False and "synthetic_donor_prefix" in rej["synth_codes"]
    assert "synthetic donor" in rej["synth_wc_err"].lower()
    assert rej["bad_cs_action"] == "noop" and rej["bad_cs_valid"] is False
    assert "checksum_failed" in rej["bad_cs_codes"]
    assert rej["bad_cs_exc"] == "RomBuilderChecksumError"
    assert rej["jk78_ovf_valid"] is False and "budget_exceeded" in rej["jk78_ovf_codes"]
    assert rej["jk78_ovf_fits"] is False and rej["jk78_ovf_bytes"] > 0
    assert rej["jk78_frag_fits"] is False and rej["jk78_frag_blocked"] is True
    assert rej["jk78_neg_fits"] is False and rej["jk78_neg_ovf"] > 0
    assert rej["ram_ovf_valid"] is False and "budget_exceeded" in rej["ram_ovf_codes"]
    assert rej["ram_ovf_fits"] is False and rej["ram_ovf_bytes"] > 0

    for label in ("JK08A", "1ME3B"):
        assert data["multi_anchor"][label] == {
            "anchor_matches": True,
            "match_kind": "patched",
            "has_can_cfg_tables": True,
            "lt_cfg_match": True,
            "lt_pool_match": True,
        }
    assert "Missing or corrupt LTCF" in data["ltcf_err"]


_FLASH_CONSTRAINTS_AND_PROBES_BODY = r"""
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.flashing.engine import FlashStateMachine
from nulz.flashing.types import FlashPolicy
from nulz.rom.defs import load_definition_pack

vq_dir, ecu_pack_dir, cfg = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
host = _make_host(vq_dir, ecu_pack_dir)
builder = host.rom_builders.get("nulz.vq.rom_builder")
hitachi = host.flash_providers.get("hitachi.can_native")
can_prov = host.transports.get("e2e-virtual-can")
cs_prov = next(p for p in host.checksums.providers() if p.provider_id == "hitachi-sh705x")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

pkg_name = importlib.import_module(type(hitachi).__module__).__package__
hf_mod = importlib.import_module(f"{pkg_name}.hitachi_flasher")
vqbh = importlib.import_module(f"{pkg_name}.vq_rom_builder.vqbh")
pp_idx = importlib.import_module(f"{pkg_name}.data_pack").load_data_pack(
    vq_dir / "data"
).load_patch_pack_index()


def _read_vqbh_23(can_conn, anchor, rom_size, read_len=0x180):
    tp = _DirectPduTransport(can_conn)
    assert tp.request(b"\x10\xfb")[:2] == b"\x50\xfb"
    buf = bytearray(b"\xff" * rom_size)
    for off in range(0, read_len, 0x30):
        chunk = min(0x30, read_len - off)
        resp = tp.request(struct.pack(">BIH", 0x23, anchor + off, chunk))
        assert resp[0] == 0x63 and len(resp) == 1 + chunk, resp.hex()
        buf[anchor + off : anchor + off + chunk] = resp[1:]
    tp.request(b"\x10\x81")
    return vqbh.parse_vqbh(bytes(buf), anchor)


def _stage_diff(ctrl, cur_rom, target_rom):
    for off in range(0, len(target_rom), 4096):
        end = min(off + 4096, len(target_rom))
        if cur_rom[off:end] != target_rom[off:end]:
            ctrl.command("patch_flash_bytes", addr=off, data_hex=target_rom[off:end].hex())
            cur_rom[off:end] = target_rom[off:end]


def _stamp_legacy_ms(buf, layout_entry):
    secs = layout_entry["sections"]
    for clause in layout_entry["legacy_probes"]["map_switching"]["all_of"]:
        if "address" in clause:
            addr, payload = int(clause["address"]), bytes.fromhex(clause["any_of"][0])
        else:
            addr = int(secs[clause["section_id"]]["base"]) + int(clause.get("offset", 0))
            payload = bytes.fromhex(clause["hex"])
        buf[addr : addr + len(payload)] = payload


def _probe_cal(hf, target, base):
    return bool(
        hf.probe_cal_only_eligible(
            target,
            baseline_image=base,
            vqbh_anchors=hitachi._vqbh_anchors_for_image(target),
            legacy_probe_addrs=hitachi._legacy_probe_addrs_for_image(target),
        )
    )


policy = FlashPolicy(
    read_only=False, dry_run=False, allow_unqualified_write=True, allow_rom_id_mismatch=False,
    require_checksum=True, require_rom_id_match=True, require_size_match=True,
    require_readback_backup=False, verify_after_write=False,
    require_confirmation_token=False, min_battery_voltage=11.8,
)
machine = FlashStateMachine(checksum_registry=host.checksums)


def _fsm_write(conn, img, rdef, *, mode="full", ref=None):
    return machine.write_rom(
        hitachi, conn, img, rom_definition=rdef, policy=policy, confirmed=True,
        mode=mode, reference_image=ref,
    )


# 1. 7mfk (JK08A): full write -> 0x23 VQBH probe -> cal-only 34 81 edit -> reverse legacy probe.
jk_stock = Path(cfg["JK08A"]["path"]).read_bytes()
jk_def = pack.match_image(jk_stock)
jk_built = builder.build(jk_stock, _req(("map_switching", "can_telemetry")))
jk_patched, jk_anchor = jk_built.rom_bytes, int(jk_built.manifest["header_anchor_addr"])
jk_cal_buf = bytearray(jk_patched)
jk_cal_buf[0x009000] ^= 0x11
jk_cal_edit = cs_prov.recalculate(bytes(jk_cal_buf), jk_def)
jk_cal_wc = hitachi.evaluate_write_constraints(jk_cal_edit, reference_image=jk_patched)

with (
    VirtualEcuControlClient.from_addr(cfg["JK08A"]["addr"]) as ctrl_jk,
    can_prov.open(_can_cfg(cfg["JK08A"]["addr"])) as conn_jk,
):
    jk_full = _fsm_write(conn_jk, jk_patched, jk_def, mode="full")
    jk_hdr_live = _read_vqbh_23(conn_jk, jk_anchor, len(jk_stock))
    jk_hf = hf_mod.HitachiCanFlasher(_DirectPduTransport(conn_jk))
    jk_stock_probe = _probe_cal(jk_hf, jk_stock, jk_stock)
    jk_cal_probe = _probe_cal(jk_hf, jk_cal_edit, jk_patched)
    jk_cal_write = _fsm_write(conn_jk, jk_cal_edit, jk_def, mode="block", ref=jk_patched)
    legacy_jk = bytearray(jk_stock)
    _stamp_legacy_ms(legacy_jk, pp_idx["layouts"]["7mfk"])
    _stage_diff(ctrl_jk, bytearray(jk_cal_edit), bytes(legacy_jk))
    jk_legacy_probe = _probe_cal(jk_hf, jk_stock, jk_stock)

# 2. 1me3b (1ME3B, 1.5 MiB): full write -> 0x23 VQBH probe -> cal-only allowed.
me_stock = Path(cfg["1ME3B"]["path"]).read_bytes()
me_def = pack.match_image(me_stock)
me_built = builder.build(me_stock, _req(("map_switching", "can_telemetry", "live_tuning")))
me_patched, me_anchor = me_built.rom_bytes, int(me_built.manifest["header_anchor_addr"])
me_cal_buf = bytearray(me_patched)
me_cal_buf[0x009000] ^= 0x22
me_cal_wc = hitachi.evaluate_write_constraints(
    cs_prov.recalculate(bytes(me_cal_buf), me_def), reference_image=me_patched
)
with can_prov.open(_can_cfg(cfg["1ME3B"]["addr"])) as conn_me:
    me_full = _fsm_write(conn_me, me_patched, me_def, mode="full")
    me_hdr_live = _read_vqbh_23(conn_me, me_anchor, len(me_stock))

# 3. 2-window jk78c (JK78C): blocked 34 81, allowed 34 82, TOCTOU, and legacy non-VQBH probe.
jk78_stock = Path(cfg["JK78C"]["path"]).read_bytes()
jk78_def = pack.match_image(jk78_stock)
jk78_built = builder.build(jk78_stock, _req(("map_switching", "can_telemetry")))
jk78_patched, jk78_anchor = jk78_built.rom_bytes, int(jk78_built.manifest["header_anchor_addr"])
jk78_wc = hitachi.evaluate_write_constraints(jk78_patched)
jk78_toctou_wc = hitachi.evaluate_write_constraints(jk78_stock, reference_image=jk78_patched)
legacy_78_buf = bytearray(jk78_stock)
_stamp_legacy_ms(legacy_78_buf, pp_idx["layouts"]["jk78c"])
legacy_78 = bytes(legacy_78_buf)
jk78_legacy_wc = hitachi.evaluate_write_constraints(legacy_78)

with (
    VirtualEcuControlClient.from_addr(cfg["JK78C"]["addr"]) as ctrl_78,
    can_prov.open(_can_cfg(cfg["JK78C"]["addr"])) as conn_78,
):
    jk78_fsm_blk = _fsm_write(conn_78, jk78_patched, jk78_def, mode="block", ref=jk78_stock)
    jk78_hf = hf_mod.HitachiCanFlasher(_DirectPduTransport(conn_78))
    _, jk78_cal_err = _catch(
        lambda: jk78_hf.write_calibrations(
            jk78_patched, reference_image=jk78_stock,
            vqbh_anchors=hitachi._vqbh_anchors_for_image(jk78_patched),
        ),
        hf_mod.FlashSafetyViolationError,
    )
    jk78_full = _fsm_write(conn_78, jk78_patched, jk78_def, mode="full")
    jk78_hdr_live = _read_vqbh_23(conn_78, jk78_anchor, len(jk78_stock))
    _stage_diff(ctrl_78, bytearray(jk78_patched), legacy_78)
    jk78_legacy_probe = _probe_cal(jk78_hf, jk78_stock, jk78_stock)

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "jk08a": {
        "full_ok": bool(jk_full.ok), "full_bytes": int(jk_full.bytes_transferred),
        "live_layout": str(jk_hdr_live.code_layout_id),
        "live_features": sorted(vqbh.features_from_mask(jk_hdr_live.features_mask)),
        "stock_vs_patched_probe": jk_stock_probe,
        "cal_wc_requires_full": bool(jk_cal_wc.requires_full_write),
        "cal_wc_blocked_len": len(jk_cal_wc.cal_only_blocked_windows),
        "cal_edit_probe": jk_cal_probe,
        "cal_write_ok": bool(jk_cal_write.ok),
        "cal_write_bytes": int(jk_cal_write.bytes_transferred),
        "legacy_probe": jk_legacy_probe,
    },
    "me3b": {
        "full_ok": bool(me_full.ok), "full_bytes": int(me_full.bytes_transferred),
        "live_layout": str(me_hdr_live.code_layout_id),
        "live_features": sorted(vqbh.features_from_mask(me_hdr_live.features_mask)),
        "cal_wc_requires_full": bool(me_cal_wc.requires_full_write),
    },
    "jk78c": {
        "wc_requires_full": bool(jk78_wc.requires_full_write),
        "wc_blocked_count": len(jk78_wc.cal_only_blocked_windows),
        "wc_blocks_cal": bool(jk78_wc.blocks_cal_region((0x008200, 0x020000))),
        "toctou_requires_full": bool(jk78_toctou_wc.requires_full_write),
        "toctou_blocked_count": len(jk78_toctou_wc.cal_only_blocked_windows),
        "fsm_blk_ok": bool(jk78_fsm_blk.ok),
        "fsm_blk_codes": [c.code for c in jk78_fsm_blk.preflight.blocking_failures],
        "direct_cal_err": jk78_cal_err,
        "full_ok": bool(jk78_full.ok), "full_bytes": int(jk78_full.bytes_transferred),
        "live_layout": str(jk78_hdr_live.code_layout_id),
        "live_features": sorted(vqbh.features_from_mask(jk78_hdr_live.features_mask)),
        "legacy_wc_requires_full": bool(jk78_legacy_wc.requires_full_write),
        "legacy_wc_blocked_count": len(jk78_legacy_wc.cal_only_blocked_windows),
        "legacy_probe": jk78_legacy_probe,
    },
}))
"""


def test_vq_rom_builder_virtual_hitachi_flash_constraints_vqbh_and_legacy_probes(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify VqRomBuilder + HitachiCanFlashProvider against live VirtualHitachiServer."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct HitachiCanFlashProvider + VirtualHitachiServer probe requires studio_python",
    )
    rom_images = _resolve_vq_rom_images_dir(request)
    jk_path = _stock_rom_path(rom_images, "JK08A")
    me_path = _stock_rom_path(rom_images, "1ME3B")
    jk78_path = _stock_rom_path(rom_images, "JK78C")

    srv_jk = _start_vq_server("JK08A", jk_path.read_bytes())
    srv_me = _start_vq_server("1ME3B", me_path.read_bytes())
    srv_78 = _start_vq_server("JK78C", jk78_path.read_bytes())
    try:
        cfg = {
            "JK08A": {"addr": f"{srv_jk.host}:{srv_jk.port}", "path": str(jk_path)},
            "1ME3B": {"addr": f"{srv_me.host}:{srv_me.port}", "path": str(me_path)},
            "JK78C": {"addr": f"{srv_78.host}:{srv_78.port}", "path": str(jk78_path)},
        }
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _HOST_HELPER_PREAMBLE + _FLASH_CONSTRAINTS_AND_PROBES_BODY,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), json.dumps(cfg)],
            timeout=240.0,
        )
    finally:
        srv_jk.stop()
        srv_me.stop()
        srv_78.stop()

    jk = data["jk08a"]
    assert jk["full_ok"] is True and jk["full_bytes"] == SH7058_ROM_SIZE - LOW_ROM_END
    assert jk["live_layout"] == "7mfk"
    assert jk["live_features"] == ["can_telemetry", "map_switching"]
    assert jk["stock_vs_patched_probe"] is False
    assert jk["cal_wc_requires_full"] is False and jk["cal_wc_blocked_len"] == 0
    assert jk["cal_edit_probe"] is True
    assert jk["cal_write_ok"] is True and jk["cal_write_bytes"] == CAL_END - CAL_START
    assert jk["legacy_probe"] is False

    me = data["me3b"]
    assert me["full_ok"] is True and me["full_bytes"] == SH7059_ROM_SIZE - LOW_ROM_END
    assert me["live_layout"] == "1me3b"
    assert me["live_features"] == ["can_telemetry", "live_tuning", "map_switching"]
    assert me["cal_wc_requires_full"] is False

    j78 = data["jk78c"]
    assert j78["wc_requires_full"] is True and j78["wc_blocked_count"] >= 1
    assert j78["wc_blocks_cal"] is True
    assert j78["toctou_requires_full"] is True and j78["toctou_blocked_count"] >= 1
    assert j78["fsm_blk_ok"] is False and "write_mode" in j78["fsm_blk_codes"]
    assert "34 81" in j78["direct_cal_err"] and "34 82" in j78["direct_cal_err"]
    assert j78["full_ok"] is True and j78["full_bytes"] == SH7058_ROM_SIZE - LOW_ROM_END
    assert j78["live_layout"] == "jk78c"
    assert j78["live_features"] == ["can_telemetry", "map_switching"]
    assert j78["legacy_wc_requires_full"] is True and j78["legacy_wc_blocked_count"] >= 1
    assert j78["legacy_probe"] is False


_EIGHT_SH7059_AND_TIGHT_SH7058_BODY = r"""
from lab.virtual_ecu.client import VirtualEcuControlClient
from nulz.rom.defs import load_definition_pack
from nulz.rom.overlays import materialize_rom_overlay

vq_dir, ecu_pack_dir, cfg = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
host = _make_host(vq_dir, ecu_pack_dir)
builder = host.rom_builders.get("nulz.vq.rom_builder")
hitachi = host.flash_providers.get("hitachi.can_native")
can_prov = host.transports.get("e2e-virtual-can")
cs_prov = next(p for p in host.checksums.providers() if p.provider_id == "hitachi-sh705x")
pack = load_definition_pack(host.bundled_rom_definition_paths()[0])

pkg_name = type(builder).__module__.rsplit(".", 1)[0]
dp = importlib.import_module(f"{pkg_name}.data_pack").load_data_pack(vq_dir / "data")
pp_idx = dp.load_patch_pack_index()
vqbh = importlib.import_module(f"{pkg_name}.vq_rom_builder.vqbh")
hf_mod = importlib.import_module(f"{pkg_name}.hitachi_flasher")
bl_1pn5b = Path(cfg["bl_1pn5b"]).read_bytes()[:0x8200]
req_ms_ct = _req(("map_switching", "can_telemetry"))

# 1. vq#428: 8 SH7059 layouts (1bu4a, 1ww3b, 1mh2a, 1nk6a, 1my2a, 6ga0b, 6gc0b, 6ge0c).
eight_out = {}
for item in cfg["eight"]:
    lid, rid, needs_bl = item["layout_id"], item["rom_id"], bool(item["needs_bl"])
    raw = Path(item["path"]).read_bytes()
    rom_def, shard = pack.by_id(rid), dp.load_patch_pack_shard(lid)
    assert rom_def is not None and shard is not None

    raw_donor_rejected = False
    if needs_bl:
        ri = builder.inspect(raw)
        raw_donor_rejected = bool(
            ri and not ri.supported and any(d.code == "synthetic_donor_prefix" for d in ri.errors)
        )
        stock_img = bl_1pn5b + raw[0x8200:]
    else:
        stock_img = raw

    plan = builder.plan(stock_img, req_ms_ct)
    assert plan.valid is True, f"{lid}/{rid} plan failed: {plan.diagnostics}"
    built = builder.build(stock_img, req_ms_ct)
    mat_ids = {t.id for t in materialize_rom_overlay(rom_def, built.resolution).tables}
    rb = builder.build(built.rom_bytes, _req())
    eight_out[lid] = {
        "rom_id": rid, "raw_donor_rejected": raw_donor_rejected,
        "plan_valid": bool(plan.valid),
        "cs_valid": bool(cs_prov.verify(built.rom_bytes, rom_def).valid),
        "added_tables": len(built.resolution.overlay.added_tables),
        "map_slots_count": len(shard["overlay_descriptor"]["map_slots"]),
        "has_can_cfg_tables": (
            "patch:can_telemetry:enabled" in mat_ids
            and "patch:can_telemetry:tick_divisor" in mat_ids
        ),
        "rollback_identical": rb.rom_bytes == stock_img,
    }

# 2. vq#429: tight SH7058 layouts (jk71b, jk75c) - shard geometry, build, rollback, 34 81 vs 34 82.
tight_out = {}
for item in cfg["tight"]:
    lid, rid, addr = item["layout_id"], item["rom_id"], item["addr"]
    stock = Path(item["path"]).read_bytes()
    rom_def, shard = pack.by_id(rid), dp.load_patch_pack_shard(lid)
    anchor = int(pp_idx["layouts"][lid]["header_anchor_addr"])
    win_map = {w["name"]: [int(w["start"]), int(w["end"])] for w in shard["free_rom_windows"]}
    can_cfg_static = shard["overlay_descriptor"]["sections"]["CAN_CFG"]

    built = builder.build(stock, req_ms_ct)
    hdr = vqbh.parse_vqbh(built.rom_bytes, anchor)
    can_base = int(built.manifest["sections"]["CAN_CFG"]["base"])
    mat_ids = {t.id for t in materialize_rom_overlay(rom_def, built.resolution).tables}
    rb = builder.build(built.rom_bytes, _req())
    wc = hitachi.evaluate_write_constraints(built.rom_bytes)

    with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(_can_cfg(addr)) as conn:
        direct_hf = hf_mod.HitachiCanFlasher(_DirectPduTransport(conn))
        _, cal_err = _catch(
            lambda: direct_hf.write_calibrations(
                built.rom_bytes, reference_image=stock,
                vqbh_anchors=hitachi._vqbh_anchors_for_image(built.rom_bytes),
            ),
            hf_mod.FlashSafetyViolationError,
        )
        before_anchor = ctrl.command("read_flash_slice", addr=anchor, size=4)["data_hex"]
        full_res = hitachi.write_rom(conn, built.rom_bytes, confirmed=True)
        after_anchor = ctrl.command("read_flash_slice", addr=anchor, size=4)["data_hex"]

    tight_out[lid] = {
        "anchor": anchor,
        "static_can_cfg_base": int(can_cfg_static["base"]),
        "static_can_cfg_size": int(can_cfg_static["size"]),
        "windows": win_map,
        "vqbh_layout": str(hdr.code_layout_id),
        "vqbh_features": sorted(vqbh.features_from_mask(hdr.features_mask)),
        "vqbh_window_count": len(hdr.flash_windows),
        "built_can_magic_hex": built.rom_bytes[can_base : can_base + 3].hex().upper(),
        "built_can_id": struct.unpack_from(">H", built.rom_bytes, can_base + 8)[0],
        "cs_valid": bool(cs_prov.verify(built.rom_bytes, rom_def).valid),
        "has_can_cfg_tables": (
            "patch:can_telemetry:enabled" in mat_ids
            and "patch:can_telemetry:tick_divisor" in mat_ids
        ),
        "rollback_identical": rb.rom_bytes == stock,
        "wc_requires_full": bool(wc.requires_full_write),
        "wc_blocked_count": len(wc.cal_only_blocked_windows),
        "wc_hint": str(wc.flash_command_hint),
        "cal_err": cal_err, "before_anchor_hex": before_anchor,
        "full_ok": bool(full_res.ok), "full_bytes": int(full_res.bytes_transferred),
        "after_anchor_hex": after_anchor,
    }

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "total_layouts": len(pp_idx["layouts"]),
    "layout_ids": sorted(pp_idx["layouts"]),
    "eight": eight_out,
    "tight": tight_out,
}))
"""


def test_vq_sh7059_eight_layouts_and_sh7058_tight_jk71b_jk75c(
    request: pytest.FixtureRequest,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify vq#428 8 SH7059 layouts and vq#429 tight SH7058 jk71b/jk75c builds & flash."""
    _skip_if_studio_bin(
        studio_bin,
        "Direct SH7059/SH7058 builder and VirtualHitachiServer probe requires studio_python",
    )
    rom_images = _resolve_vq_rom_images_dir(request)
    jk71b_path = _stock_rom_path(rom_images, "JK71B")
    jk75c_path = _stock_rom_path(rom_images, "JK75C")
    bl_1pn5b_path = _stock_rom_path(rom_images, "1PN5B")

    srv_71b = _start_vq_server("JK08A", jk71b_path.read_bytes())
    srv_75c = _start_vq_server("JK08A", jk75c_path.read_bytes())
    try:
        cfg = {
            "bl_1pn5b": str(bl_1pn5b_path),
            "eight": [
                {
                    "layout_id": lid,
                    "rom_id": rid,
                    "needs_bl": needs_bl,
                    "path": str(_stock_rom_path(rom_images, rid)),
                }
                for lid, rid, needs_bl in _VQ428_EIGHT_LAYOUTS
            ],
            "tight": [
                {
                    "layout_id": "jk71b",
                    "rom_id": "JK71B",
                    "path": str(jk71b_path),
                    "addr": f"{srv_71b.host}:{srv_71b.port}",
                },
                {
                    "layout_id": "jk75c",
                    "rom_id": "JK75C",
                    "path": str(jk75c_path),
                    "addr": f"{srv_75c.host}:{srv_75c.port}",
                },
            ],
        }
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _HOST_HELPER_PREAMBLE + _EIGHT_SH7059_AND_TIGHT_SH7058_BODY,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), json.dumps(cfg)],
            timeout=240.0,
        )
    finally:
        srv_71b.stop()
        srv_75c.stop()

    assert data["total_layouts"] >= 33
    assert set(data["layout_ids"]) >= _REQUIRED_LAYOUT_IDS

    for lid, rid, needs_bl in _VQ428_EIGHT_LAYOUTS:
        row = data["eight"][lid]
        assert row["rom_id"] == rid and row["raw_donor_rejected"] is needs_bl
        assert row["plan_valid"] is True and row["cs_valid"] is True
        assert row["map_slots_count"] >= 50 and row["added_tables"] > row["map_slots_count"]
        assert row["has_can_cfg_tables"] is True and row["rollback_identical"] is True

    for lid, _rid in _TIGHT_SH7058_LAYOUTS:
        row = data["tight"][lid]
        cal_lo, cal_hi = row["windows"]["cal_envelope"]
        tail_lo, tail_hi = row["windows"]["verified_tail"]
        anchor = row["anchor"]
        can_cfg_base = row["static_can_cfg_base"]
        can_cfg_sz = row["static_can_cfg_size"]

        assert cal_lo < cal_hi and cal_lo < CAL_END and cal_hi > CAL_START
        assert CAL_END <= tail_lo < tail_hi <= SH7058_ROM_SIZE
        assert anchor % 4 == 0 and tail_lo <= anchor and anchor + _VQBH_SLOT_SIZE <= tail_hi
        assert can_cfg_sz == 16
        assert tail_lo <= can_cfg_base and can_cfg_base + can_cfg_sz <= tail_hi

        assert row["vqbh_layout"] == lid
        assert row["vqbh_features"] == ["can_telemetry", "map_switching"]
        assert row["vqbh_window_count"] >= 2
        assert row["built_can_magic_hex"] == "435403" and row["built_can_id"] == 0x6F0
        assert row["cs_valid"] is True and row["has_can_cfg_tables"] is True
        assert row["rollback_identical"] is True

        assert row["wc_requires_full"] is True and row["wc_blocked_count"] >= 1
        assert "34 82" in row["wc_hint"]
        assert "34 81" in row["cal_err"] and "34 82" in row["cal_err"]
        assert row["before_anchor_hex"] == "FFFFFFFF"
        assert row["full_ok"] is True and row["full_bytes"] == SH7058_ROM_SIZE - LOW_ROM_END
        assert row["after_anchor_hex"] == "56514248"


def _browse_rom_in_builder(client: BridgeClient, rom_path: Path) -> None:
    client.click({"ui_id": "dialog.rom_builder.browse_source_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=rom_path, accept=True)
    client.wait_for_modal(ui_id="dialog.rom_builder")


def _assert_hw_untested_badge_matches(
    client: BridgeClient,
    feature_id: str,
    *,
    expect_untested: bool,
) -> None:
    ui_id = f"dialog.rom_builder.feature.{feature_id}.hw_untested_badge"
    if expect_untested:
        badge = client.get_widget_info({"ui_id": ui_id, "visible_only": False})
        assert badge.get("visible") is True and badge.get("text") == "HW Untested", (
            feature_id,
            badge,
        )
    else:
        assert not _is_widget_visible(client, ui_id), (
            f"Unexpected HW Untested badge for verified feature {feature_id}"
        )


def test_vq_rom_builder_live_ui_dialog_with_real_plugin(
    request: pytest.FixtureRequest,
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify live RomBuilderDialog UX with the real nulz.vq plugin and stock ROM binaries."""
    rom_images = _resolve_vq_rom_images_dir(request)
    patch_pack_index = json.loads(
        (vq_plugin_dir / _VQ_PLUGIN_ID / "data" / "patch-pack" / "index.json").read_text(
            encoding="utf-8"
        )
    )
    hw_verified_by_layout: dict[str, set[str]] = {
        lid: set(entry.get("hardware_verified_features") or ())
        for lid, entry in patch_pack_index["layouts"].items()
    }
    rom_6gg0c = tmp_path / "16GG0C-stock.bin"
    rom_1me3b = tmp_path / "11ME3B-stock.bin"
    rom_jk78c = tmp_path / "1JK78C-stock.bin"
    shutil.copy2(_stock_rom_path(rom_images, "6GG0C"), rom_6gg0c)
    shutil.copy2(_stock_rom_path(rom_images, "1ME3B"), rom_1me3b)
    shutil.copy2(_stock_rom_path(rom_images, "JK78C"), rom_jk78c)
    saved_1me3b = tmp_path / "1ME3B_custom_e2e.bin"

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    client = session.client
    try:
        # 1. Open Custom ROM Builder and verify nulz.vq provider is listed.
        client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_builder")
        combo_info = client.get_widget_info({"ui_id": "dialog.rom_builder.builder_combo"})
        assert "Nissan VQ" in str(combo_info.get("current_text", "")), combo_info

        # 2. Browse unqualified 6GG0C -> unsupported_card visible, Next disabled (fail-closed).
        _browse_rom_in_builder(client, rom_6gg0c)
        _wait_until(
            lambda: _is_widget_visible(client, "dialog.rom_builder.unsupported_card"),
            timeout=20.0,
            description="unsupported_card visible for 6GG0C",
        )
        detail_txt = str(
            client.get_widget_info({"ui_id": "dialog.rom_builder.unsupported_detail"}).get(
                "text", ""
            )
        ).lower()
        assert "6gg0c" in detail_txt or "1ux0e" in detail_txt or "unqualified" in detail_txt
        assert not bool(
            client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled")
        )

        # 3. Browse real 1ME3B -> supported, Step 2 HW badges & options, build & save 1.5 MiB .bin.
        _browse_rom_in_builder(client, rom_1me3b)
        _wait_until(
            lambda: (
                not _is_widget_visible(client, "dialog.rom_builder.unsupported_card")
                and bool(
                    client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled")
                )
            ),
            timeout=20.0,
            description="1ME3B inspection completed",
        )
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        client.wait_for({"ui_id": "dialog.rom_builder.feature.map_switching"}, timeout=15.0)

        verified_1me3b = hw_verified_by_layout["1me3b"]
        assert verified_1me3b >= _HW_VERIFIED_1ME3B
        for fid in ("map_switching", "can_telemetry", "live_tuning", "launch_control"):
            _assert_hw_untested_badge_matches(
                client,
                fid,
                expect_untested=fid not in verified_1me3b,
            )

        for fid in ("map_switching", "can_telemetry", "live_tuning"):
            client.click({"ui_id": f"dialog.rom_builder.feature.{fid}"})
            checked = client.get_widget_info({"ui_id": f"dialog.rom_builder.feature.{fid}"}).get(
                "checked"
            )
            assert checked is True, f"Failed to select feature {fid}"

        lt_pool_info = client.wait_for(
            {"ui_id": "dialog.rom_builder.option.live_tuning.lt_pool_size"}, timeout=10.0
        )
        assert lt_pool_info.get("class") == "QComboBox"
        assert int(lt_pool_info.get("count") or 0) >= 3
        can_id_info = client.wait_for(
            {"ui_id": "dialog.rom_builder.option.can_telemetry.base_can_id"}, timeout=10.0
        )
        assert int(can_id_info.get("value") or 0) == 0x6F0

        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.rom_builder.build_btn"}).get("enabled")
            ),
            timeout=20.0,
            description="1ME3B plan valid and build_btn enabled",
        )
        client.click({"ui_id": "dialog.rom_builder.build_btn"})
        _wait_until(
            lambda: (
                _is_widget_visible(client, "dialog.rom_builder.result_panel")
                and bool(
                    client.get_widget_info({"ui_id": "dialog.rom_builder.save_btn"}).get("enabled")
                )
            ),
            timeout=45.0,
            description="1ME3B build completed and result_panel visible",
        )

        client.set_text({"ui_id": "dialog.rom_builder.save_path_edit"}, str(saved_1me3b))
        client.click({"ui_id": "dialog.rom_builder.save_btn"})
        client.wait_for_no_modal(timeout=15.0)
        assert saved_1me3b.is_file()
        saved_bytes = saved_1me3b.read_bytes()
        assert len(saved_bytes) == SH7059_ROM_SIZE
        anchor_1me3b = int(patch_pack_index["layouts"]["1me3b"]["header_anchor_addr"])
        assert saved_bytes[anchor_1me3b : anchor_1me3b + 4] == b"VQBH"

        # 4. Re-open for JK78C -> HW badge parity & Full Flash Write Required banner.
        client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_builder")
        _browse_rom_in_builder(client, rom_jk78c)
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled")
            ),
            timeout=20.0,
            description="JK78C inspection completed",
        )
        client.click({"ui_id": "dialog.rom_builder.next_btn"})
        client.wait_for({"ui_id": "dialog.rom_builder.feature.map_switching"}, timeout=15.0)

        verified_jk78c = hw_verified_by_layout["jk78c"]
        _assert_hw_untested_badge_matches(
            client,
            "map_switching",
            expect_untested="map_switching" not in verified_jk78c,
        )

        client.click({"ui_id": "dialog.rom_builder.feature.map_switching"})
        _wait_until(
            lambda: _is_widget_visible(client, "dialog.rom_builder.write_constraints_banner"),
            timeout=20.0,
            description="JK78C write_constraints_banner visible",
        )
        banner_txt = str(
            client.get_widget_info({"ui_id": "dialog.rom_builder.write_constraints_banner"}).get(
                "text", ""
            )
        )
        assert "Full Flash Write Required" in banner_txt and "34 82" in banner_txt, banner_txt

        client.click({"ui_id": "dialog.rom_builder.cancel_btn"})
        client.wait_for_no_modal(timeout=10.0)
    finally:
        client.dismiss_all_dialogs()
