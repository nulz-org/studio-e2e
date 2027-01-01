"""Live out-of-process E2E tests for SDK 1.5 ROM image resolvers, overlays, and compare UX."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites._conformance._checks import (
    assert_loaded_plugin_conformance,
    assert_unloaded_plugin_cleanup,
)
from plugin_suites._conformance.manifest import PluginManifestEntry

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_OVERLAY_PLUGIN_ID = "nulz.e2e.rom_overlay"
_RESOLVER_ID = "e2e.rom_overlay.resolver"
_OVERLAY_PROVIDER_ID = "e2e.rom_overlay.provider"
_LIVE_PROVIDER_ID = "e2e.rom_overlay.live"

_ROM_SIZE = 0x200
_ID_ADDR = 0x010
_TAG_ADDR = 0x020
_BASE_XMLID = "E2E_OVL_BASE"
_CALVAR_ID = "E2E_OVL_CV01"

_TAG_STOCK = b"OVLSTOCK"
_TAG_CALVAR = b"OVLCALVR"
_TAG_SUPERSEDED = b"OVLSUPER"
_TAG_PATCH_A = b"OVLPAT_A"
_TAG_PATCH_B = b"OVLPAT_B"
_TAG_PATCH_ALIGNED = b"OVLPAT_S"
_COMPARE_FALLBACK_SYMBOL = "\u21b3"

_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_ZIP_PLUGIN_ID = "e2e.zip.v15.sharded"
_ZIP_RESOLVER_ID = "e2e.zip.v15.resolver"
_ZIP_OVERLAY_ID = "e2e.zip.v15.overlay"


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _mcp_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP error, got: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected error content: {result!r}"
    return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
    poll_interval: float = 0.06,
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
    if session.process.poll() is not None:
        return
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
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


def _select_view_mode_via_btn(client: BridgeClient, btn_ui_id: str, action_text: str) -> None:
    client.click({"ui_id": btn_ui_id}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description=f"view mode popup for {btn_ui_id}",
    )
    client.trigger_action(text=action_text)
    client.wait_for_state(
        lambda s: s.get("active_popup") is None,
        description=f"view mode popup closed after {action_text!r}",
    )


def _modal_label_texts(session: StudioSession) -> list[str]:
    matches = session.client.query(
        {"class_name": "QLabel", "scope": "modal", "visible_only": False},
        limit=100,
    ).get("matches", [])
    return [str(m.get("text", "")) for m in matches if str(m.get("text", "")).strip()]


def _collect_popup_actions(client: BridgeClient) -> list[dict[str, Any]]:
    tree = client.dump_tree(scope="popup", include_actions=True, max_depth=8)
    actions: list[dict[str, Any]] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            raw_acts = node.get("actions")
            if isinstance(raw_acts, list):
                actions.extend(a for a in raw_acts if isinstance(a, dict))
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(tree)
    return actions


def _build_overlay_fixture_images(tmp_path: Path) -> dict[str, Path]:
    """Build deterministic 512-byte ROM binaries exercising every SDK 1.5 match_kind and layout."""

    def _make_base(
        *,
        internal_id: str,
        tag: bytes,
        timing_cells: tuple[int, ...],
        curve_cells: tuple[int, ...],
        rev_limit: int,
        mode_switch: int,
        unmapped_sentinel: int = 0xAA,
    ) -> bytearray:
        buf = bytearray(b"\xff" * _ROM_SIZE)
        id_bytes = internal_id.encode("ascii")
        buf[_ID_ADDR : _ID_ADDR + len(id_bytes)] = id_bytes
        buf[_TAG_ADDR : _TAG_ADDR + len(tag)] = tag
        struct.pack_into(">4H", buf, 0x040, 1000, 2500, 4000, 6000)
        struct.pack_into(">2H", buf, 0x048, 20, 80)
        struct.pack_into(">8H", buf, 0x050, *timing_cells)
        struct.pack_into(">4H", buf, 0x060, *curve_cells)
        struct.pack_into(">H", buf, 0x068, rev_limit)
        buf[0x06A] = mode_switch
        buf[0x1F0] = unmapped_sentinel
        return buf

    def _write_overlay_region(
        buf: bytearray,
        *,
        shift: int,
        slot2_timing: tuple[int, ...],
        slot2_curve: tuple[int, ...],
        slot2_rev: int,
        launch_rpm: int,
        launch_curve: tuple[int, ...],
        launch_switch: int,
    ) -> None:
        struct.pack_into(">8H", buf, 0x0A0 + shift, *slot2_timing)
        struct.pack_into(">4H", buf, 0x0B0 + shift, *slot2_curve)
        struct.pack_into(">H", buf, 0x0B8 + shift, slot2_rev)
        struct.pack_into(">H", buf, 0x0C0 + shift, launch_rpm)
        struct.pack_into(">4H", buf, 0x0C4 + shift, *launch_curve)
        buf[0x0CC + shift] = launch_switch

    # Raw timing raw=x*2 (10.0..24.0 deg -> 20..48); curve raw=x*10 (10.0..40.0% -> 100..400).
    stock_timing = (20, 24, 28, 32, 36, 40, 44, 48)
    stock_curve = (100, 200, 300, 400)

    stock_a = _make_base(
        internal_id=_BASE_XMLID,
        tag=_TAG_STOCK,
        timing_cells=stock_timing,
        curve_cells=stock_curve,
        rev_limit=6800,
        mode_switch=0x00,
        unmapped_sentinel=0x11,
    )
    stock_b = _make_base(
        internal_id=_BASE_XMLID,
        tag=_TAG_STOCK,
        timing_cells=(20, 24, 28, 34, 36, 40, 44, 48),
        curve_cells=stock_curve,
        rev_limit=7000,
        mode_switch=0x01,
        unmapped_sentinel=0x22,
    )
    calvar = _make_base(
        internal_id=_CALVAR_ID,
        tag=_TAG_CALVAR,
        timing_cells=stock_timing,
        curve_cells=stock_curve,
        rev_limit=6900,
        mode_switch=0x00,
        unmapped_sentinel=0x33,
    )
    superseded = _make_base(
        internal_id=_BASE_XMLID,
        tag=_TAG_SUPERSEDED,
        timing_cells=stock_timing,
        curve_cells=stock_curve,
        rev_limit=6700,
        mode_switch=0x00,
        unmapped_sentinel=0x44,
    )

    patched_a = _make_base(
        internal_id=_BASE_XMLID,
        tag=_TAG_PATCH_A,
        timing_cells=(22, 24, 28, 32, 36, 40, 44, 48),
        curve_cells=stock_curve,
        rev_limit=6800,
        mode_switch=0x00,
        unmapped_sentinel=0x55,
    )
    _write_overlay_region(
        patched_a,
        shift=0x00,
        # Differs from stock_timing at (0,0), (0,2), (0,3) -> 3 changed cells (> main_timing 1).
        slot2_timing=(26, 24, 30, 34, 36, 40, 44, 48),
        # Differs from stock_curve at index 1 -> 250 vs 200 (+5.0%).
        slot2_curve=(100, 250, 300, 400),
        slot2_rev=7200,
        launch_rpm=4200,
        launch_curve=(150, 250, 350, 450),
        launch_switch=0x01,
    )

    patched_b = _make_base(
        internal_id=_BASE_XMLID,
        tag=_TAG_PATCH_B,
        timing_cells=(22, 24, 28, 32, 36, 40, 44, 48),
        curve_cells=stock_curve,
        rev_limit=6800,
        mode_switch=0x00,
        unmapped_sentinel=0x66,
    )
    _write_overlay_region(
        patched_b,
        shift=0x80,
        # Relocated +0x80; differs from patched_a at cell (0,1) and launch_rpm.
        slot2_timing=(26, 30, 30, 34, 36, 40, 44, 48),
        slot2_curve=(100, 250, 300, 400),
        slot2_rev=7200,
        launch_rpm=4500,
        launch_curve=(150, 250, 350, 450),
        launch_switch=0x00,
    )

    patched_aligned = bytearray(patched_a)
    patched_aligned[_TAG_ADDR : _TAG_ADDR + len(_TAG_PATCH_ALIGNED)] = _TAG_PATCH_ALIGNED

    paths: dict[str, Path] = {}
    for name, payload in (
        ("stock_a", stock_a),
        ("stock_b", stock_b),
        ("calvar", calvar),
        ("superseded", superseded),
        ("patched_a", patched_a),
        ("patched_b", patched_b),
        ("patched_aligned", patched_aligned),
    ):
        p = tmp_path / f"{name}.bin"
        p.write_bytes(bytes(payload))
        paths[name] = p
    return paths


def _build_sharded_v15_plugin_zip(
    dest: Path,
    *,
    plugin_id: str,
    shard_count: int,
) -> Path:
    """Create a deterministic SDK 1.5 plugin zip with ``shard_count`` shard data files."""
    manifest_toml = f"""[plugin]
id = "{plugin_id}"
name = "E2E Sharded SDK 1.5 Plugin"
version = "1.0.0"
api_version = "1.5"
entrypoint = "plugin:ShardedV15Plugin"
default_enabled = false
capabilities = ["rom_image_resolver", "rom_overlay_provider"]
description = "Synthetic sharded SDK 1.5 zip fixture for member-limit and registry checks."
"""
    plugin_py = f"""from nulz_studio_sdk import PluginManifest


class _Resolver:
    resolver_id = "{_ZIP_RESOLVER_ID}"
    display_name = "Zip V15 Resolver"

    def resolve_image(self, image, /, *, base_definition=None, pack=None):
        del image, base_definition, pack
        return None


class _Overlay:
    provider_id = "{_ZIP_OVERLAY_ID}"
    display_name = "Zip V15 Overlay"

    def resolve_overlay(self, image, base_definition, /):
        del image, base_definition
        return None


class ShardedV15Plugin:
    manifest = PluginManifest(
        plugin_id="{plugin_id}",
        name="E2E Sharded SDK 1.5 Plugin",
        version="1.0.0",
        api_version="1.5",
        capabilities=("rom_image_resolver", "rom_overlay_provider"),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx):
        ctx.register_rom_image_resolver(_Resolver())
        ctx.register_rom_overlay_provider(_Overlay())

    def register_ui(self, ctx):
        del ctx
"""
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED) as archive:
        for rel_path, content in (
            ("plugin.toml", manifest_toml.encode("utf-8")),
            ("plugin.py", plugin_py.encode("utf-8")),
        ):
            zinfo = zipfile.ZipInfo(filename=rel_path, date_time=_FIXED_ZIP_TIME)
            zinfo.external_attr = 0o100644 << 16
            archive.writestr(zinfo, content)
        for idx in range(shard_count):
            zinfo = zipfile.ZipInfo(
                filename=f"shards/shard_{idx:04d}.json",
                date_time=_FIXED_ZIP_TIME,
            )
            zinfo.external_attr = 0o100644 << 16
            archive.writestr(zinfo, b"{}")
    return dest


def test_sdk_v15_contracts_zip_member_limit_and_live_tuning_gating(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify SDK 1.5 constants, strict LiveTuningRegistry.for_rom, and 4096-member zip limit."""
    # 600 shards exceeds the previous 512 cap while staying well within the 4096 cap.
    valid_zip = _build_sharded_v15_plugin_zip(
        tmp_path / "sharded-v15-600.zip",
        plugin_id=_ZIP_PLUGIN_ID,
        shard_count=600,
    )
    # 4095 shards + plugin.toml + plugin.py = 4097 members (> 4096 hard limit).
    oversized_zip = _build_sharded_v15_plugin_zip(
        tmp_path / "sharded-v15-4097.zip",
        plugin_id="e2e.zip.v15.oversized",
        shard_count=4095,
    )

    if studio_bin is None:
        script = f"""
import json
from pathlib import Path
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    SDK_VERSION,
    LiveTuningRegistry,
    PluginHost,
    is_api_compatible,
    verify_plugin_contract,
)
from nulz_studio_sdk.host_loader import _MAX_ZIP_MEMBERS
from nulz.rom.models import RomDefinition, RomIdDef


class _AlwaysTrueLiveProvider:
    provider_id = "unit.always_true_live"
    display_name = "Always True"

    def supports_rom(self, rom_def):
        del rom_def
        return True

    def create_manager(self, session, controller, **kwargs):
        del session, controller, kwargs
        raise NotImplementedError


reg = LiveTuningRegistry([_AlwaysTrueLiveProvider()])
stock_def = RomDefinition(
    rom_id=RomIdDef("STK_15", 0, "", file_size=64),
    checksum_layout=None,
    tables=(),
)
for_none = reg.for_rom(None)
for_stock = reg.for_rom(stock_def)

valid_report = verify_plugin_contract(Path({str(valid_zip)!r}))
oversized_report = verify_plugin_contract(Path({str(oversized_zip)!r}))

host = PluginHost()
host.load_core(
    include_entry_points=False,
    plugin_dirs=(Path({str(valid_zip.parent)!r}),),
    enabled_ids=({_ZIP_PLUGIN_ID!r},),
)
loaded_resolvers = [r.resolver_id for r in host.rom_image_resolvers.providers()]
loaded_overlays = [p.provider_id for p in host.rom_overlay_providers.providers()]
unloaded = host.unload_plugin({_ZIP_PLUGIN_ID!r})
after_resolvers = [r.resolver_id for r in host.rom_image_resolvers.providers()]
after_overlays = [p.provider_id for p in host.rom_overlay_providers.providers()]

print(json.dumps({{
    "sdk_version": SDK_VERSION,
    "api_version": PLUGIN_API_VERSION,
    "compat_15": is_api_compatible("1.5", PLUGIN_API_VERSION),
    "max_zip_members": _MAX_ZIP_MEMBERS,
    "for_none_len": len(for_none),
    "for_stock_len": len(for_stock),
    "valid_passed": valid_report.passed,
    "valid_errors": [i.message for i in valid_report.errors],
    "oversized_passed": oversized_report.passed,
    "oversized_errors": [i.message for i in oversized_report.errors],
    "loaded_resolvers": loaded_resolvers,
    "loaded_overlays": loaded_overlays,
    "unloaded": unloaded,
    "after_resolvers": after_resolvers,
    "after_overlays": after_overlays,
}}))
"""
        env = dict(os.environ)
        existing_py = env.get("PYTHONPATH", "")
        parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
        proc = subprocess.run(
            [str(studio_python), "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
        assert proc.returncode == 0, (
            f"studio_python failed (code={proc.returncode}):\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        data = json.loads(proc.stdout.strip())
        sdk_ver = tuple(int(part) for part in str(data["sdk_version"]).split(".")[:3])
        assert sdk_ver >= (1, 5, 1), data["sdk_version"]
        assert data["api_version"] == ".".join(str(data["sdk_version"]).split(".", 2)[:2])
        api_ver = tuple(int(part) for part in str(data["api_version"]).split(".")[:2])
        assert api_ver >= (1, 5), data["api_version"]
        assert data["compat_15"] is True
        assert data["max_zip_members"] == 4096
        assert data["for_none_len"] == 0
        assert data["for_stock_len"] == 0
        assert data["valid_passed"] is True, data["valid_errors"]
        assert data["oversized_passed"] is False
        assert any("4096" in msg or "entries" in msg.lower() for msg in data["oversized_errors"]), (
            data["oversized_errors"]
        )
        assert data["loaded_resolvers"] == [_ZIP_RESOLVER_ID]
        assert data["loaded_overlays"] == [_ZIP_OVERLAY_ID]
        assert data["unloaded"] is True
        assert data["after_resolvers"] == []
        assert data["after_overlays"] == []

    # Live Studio UI: install 600-shard SDK 1.5 zip, verify registries, uninstall, and reject 4097.
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    try:
        client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        client.wait_for({"ui_id": "dialog.plugins.install_zip_btn"})

        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=valid_zip, accept=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_until(
            lambda: (
                "Installed and loaded"
                in str(client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", ""))
            ),
            description="600-shard SDK 1.5 zip installed",
        )

        zip_entry = PluginManifestEntry(
            plugin_id=_ZIP_PLUGIN_ID,
            name="E2E Sharded SDK 1.5 Plugin",
            github_repo="nulz-org/e2e-zip-v15-sharded",
            asset_prefix="sharded-v15-",
            asset_suffix=".zip",
            api_version="1.5",
            default_enabled=False,
            requires_restart_on_toggle=False,
            suite_path="suites",
            local_checkout_dirname="",
            build_module="",
            build_pythonpath="",
            expected_capabilities=("rom_image_resolver", "rom_overlay_provider"),
            expected_rom_image_resolvers=(_ZIP_RESOLVER_ID,),
            expected_rom_overlay_providers=(_ZIP_OVERLAY_ID,),
        )
        host_info = client.get_plugin_host_info()
        assert_loaded_plugin_conformance(zip_entry, host_info, check_mcp_extra_servers=False)

        # Reject zip with 4097 entries fail-closed.
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=oversized_zip, accept=True)
        client.wait_for_modal(class_name="QMessageBox", timeout=15.0)
        msg_texts = _modal_label_texts(session)
        assert any(
            "4096" in t and ("too many" in t.lower() or "entries" in t.lower()) for t in msg_texts
        ), f"Expected zip member limit rejection message, got: {msg_texts!r}"
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.plugins")
        assert "e2e.zip.v15.oversized" not in client.get_plugin_host_info()["loaded_plugin_ids"]

        # Uninstall sharded zip plugin and verify clean rollback of both SDK 1.5 registries.
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_ZIP_PLUGIN_ID,
            column=1,
        )
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.plugins.remove_btn"}).get("enabled")
            ),
            description="remove_btn enabled for sharded SDK 1.5 plugin",
        )
        client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_until(
            lambda: (
                f"Uninstalled plugin '{_ZIP_PLUGIN_ID}'"
                in str(client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", ""))
            ),
            description="sharded SDK 1.5 plugin uninstalled",
        )

        after_info = client.get_plugin_host_info()
        assert_unloaded_plugin_cleanup(zip_entry, after_info)
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_overlay_resolution_live_gating_and_mcp_compare_matrix(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify match_kind resolution, overlay live-tuning gating, and 4-way MCP compare matrix."""
    imgs = _build_overlay_fixture_images(tmp_path)
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_OVERLAY_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        host_info = client.get_plugin_host_info()
        assert _RESOLVER_ID in host_info["registries"]["rom_image_resolvers"]
        assert _OVERLAY_PROVIDER_ID in host_info["registries"]["rom_overlay_providers"]
        assert _LIVE_PROVIDER_ID in host_info["registries"]["live_tuning_providers"]

        # 1. Stock image: known_stock, no detected features, strict live_tuning gate OFF.
        open_stock = _parse_mcp_payload(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(imgs["stock_a"])})
        )
        assert open_stock["match_kind"] == "known_stock"
        assert open_stock["code_layout_id"] == "e2e_layout_stock"
        assert open_stock["checksum_layout_id"] == "e2e_cs_std"
        assert open_stock["detected_features"] == []

        info_stock = _parse_mcp_payload(mcp.call_tool("get_rom_info", {}))
        assert info_stock["match_kind"] == "known_stock"
        assert info_stock["detected_features"] == []
        assert info_stock["live_tuning"]["supported"] is False
        assert info_stock["live_tuning"]["provider_available"] is False
        assert info_stock["live_tuning"]["live_tunable_tables"] == 0
        assert (
            client.get_widget_info({"ui_id": "rom.pill.live", "visible_only": False})["visible"]
            is False
        )

        # 2. Calibration variant resolved solely by RomImageResolver (internal ID not in pack).
        open_calvar = _parse_mcp_payload(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(imgs["calvar"])})
        )
        assert open_calvar["rom_id"] == _BASE_XMLID
        assert open_calvar["match_kind"] == "calibration_variant"
        assert open_calvar["code_layout_id"] == "e2e_layout_calvar"

        # 3. Superseded image: RomInfoDialog renders warn role on dialog.rom_info.match_kind.
        open_sup = _parse_mcp_payload(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(imgs["superseded"])})
        )
        assert open_sup["match_kind"] == "superseded"
        client.trigger_action(ui_id="menu.rom.info", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_info")
        mk_info = client.get_widget_info({"ui_id": "dialog.rom_info.match_kind"})
        assert mk_info["text"] == "Superseded"
        assert mk_info["properties"].get("role") == "warn"
        assert "superseded" in str(mk_info.get("tooltip", "")).lower()
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # 4. Patched A image: overlay adds 2 features, renames 3 tables, adds 6 tables, gates Live.
        open_pat = _parse_mcp_payload(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(imgs["patched_a"])})
        )
        assert open_pat["match_kind"] == "patched"
        assert open_pat["code_layout_id"] == "e2e_layout_patch_a"
        assert open_pat["checksum_layout_id"] == "e2e_cs_std"
        feat_map = {f["id"]: f for f in open_pat["detected_features"]}
        assert set(feat_map) == {"map_switching", "launch_control"}
        assert feat_map["map_switching"]["details"] == {"slots": 2}

        info_pat = _parse_mcp_payload(mcp.call_tool("get_rom_info", {}))
        assert info_pat["live_tuning"]["supported"] is True
        assert info_pat["live_tuning"]["provider_available"] is True
        assert info_pat["live_tuning"]["live_tunable_tables"] == 2
        client.wait_for({"ui_id": "rom.pill.live"})

        dash_rom = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": "rom"}))[
            "rom"
        ]
        assert dash_rom["match_kind"] == "patched"
        assert {f["id"] for f in dash_rom["detected_features"]} == {
            "map_switching",
            "launch_control",
        }

        all_tables = _parse_mcp_payload(mcp.call_tool("list_rom_tables", {}))
        assert all_tables["match_kind"] == "patched"
        t_by_id = {t["id"]: t for t in all_tables["tables"]}
        assert t_by_id["main_timing"]["name"] == "Map 1 - Main Timing"
        assert t_by_id["slot2_main_timing"]["feature_id"] == "map_switching"
        assert t_by_id["slot2_main_timing"]["compare_base_table_id"] == "main_timing"
        assert t_by_id["launch_rpm"]["feature_id"] == "launch_control"
        assert t_by_id["launch_rpm"]["compare_base_table_id"] is None

        ms_tables = _parse_mcp_payload(
            mcp.call_tool("list_rom_tables", {"feature_id": "map_switching"})
        )
        assert {t["id"] for t in ms_tables["tables"]} == {
            "slot2_main_timing",
            "slot2_curve",
            "slot2_rev_limit",
        }
        lc_tables = _parse_mcp_payload(
            mcp.call_tool("list_rom_tables", {"feature_id": "launch_control"})
        )
        assert {t["id"] for t in lc_tables["tables"]} == {
            "launch_rpm",
            "launch_curve",
            "launch_switch",
        }

        # 5A. Compare matrix: Patched A vs Stock A (fallback + N/A + overlay mapped bytes).
        _parse_mcp_payload(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(imgs["stock_a"])}
            )
        )
        info_p_vs_s = _parse_mcp_payload(mcp.call_tool("get_rom_info", {}))
        assert info_p_vs_s["compare_match_kind"] == "known_stock"
        assert info_p_vs_s["compare_detected_features"] == []
        dash_cmp_s = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": "rom"}))[
            "rom"
        ]
        assert dash_cmp_s["compare_loaded"] is True
        assert dash_cmp_s["compare_match_kind"] == "known_stock"
        assert dash_cmp_s["compare_detected_features"] == []

        diff_p_vs_s = _parse_mcp_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        assert diff_p_vs_s["compare_match_kind"] == "known_stock"
        assert diff_p_vs_s["compare_code_layout_id"] == "e2e_layout_stock"
        cf = diff_p_vs_s["compare_features"]
        assert cf["differs"] is True
        assert cf["shared_ids"] == []
        assert {f["id"] for f in cf["only_in_primary"]} == {"map_switching", "launch_control"}
        assert cf["only_in_compare"] == []
        assert cf["fallback_tables_count"] == 3
        assert diff_p_vs_s["unavailable_table_count"] == 3
        unavail_ids = {u["table_id"] for u in diff_p_vs_s["unavailable_tables"]}
        assert unavail_ids == {"launch_rpm", "launch_curve", "launch_switch"}

        diff_by_id = {t["table_id"]: t for t in diff_p_vs_s["tables"]}
        assert diff_by_id["slot2_main_timing"]["via_base_fallback"] is True
        assert diff_by_id["slot2_main_timing"]["compare_table_id"] == "main_timing"
        assert diff_by_id["slot2_main_timing"]["feature_id"] == "map_switching"
        assert diff_by_id["main_timing"]["via_base_fallback"] is False

        diff_summary_only = _parse_mcp_payload(
            mcp.call_tool("get_rom_diff", {"against": "compare", "summary_only": True})
        )
        assert diff_summary_only["unavailable_table_count"] == 3
        assert "unavailable_tables" not in diff_summary_only

        diff_lc_filtered = _parse_mcp_payload(
            mcp.call_tool("get_rom_diff", {"against": "compare", "category": "Launch Control"})
        )
        assert diff_lc_filtered["tables"] == []
        assert len(diff_lc_filtered["unavailable_tables"]) == 3

        # Fallback read_rom_table (compare + delta_compare).
        fb_delta = _parse_mcp_payload(
            mcp.call_tool(
                "read_rom_table",
                {"table_id": "slot2_main_timing", "mode": "delta_compare"},
            )
        )
        assert fb_delta["via_base_fallback"] is True
        assert fb_delta["compare_table_id"] == "main_timing"
        assert fb_delta["compare_status"]["available"] is True
        assert fb_delta["compare_status"]["via_base_fallback"] is True
        assert math.isclose(float(fb_delta["values"][0][0]), 3.0, abs_tol=0.01)

        # Patch-only numeric & Switch read_rom_table: current returns compare_status, compare fails.
        for patch_only_tid in ("launch_rpm", "launch_switch"):
            cur_doc = _parse_mcp_payload(
                mcp.call_tool("read_rom_table", {"table_id": patch_only_tid, "mode": "current"})
            )
            assert cur_doc["table"]["feature_id"] == "launch_control"
            assert cur_doc["compare_status"]["available"] is False
            assert "Launch Control" in str(cur_doc["compare_status"]["reason"])

            err_txt = _mcp_error_text(
                mcp.call_tool("read_rom_table", {"table_id": patch_only_tid, "mode": "compare"})
            )
            assert "Launch Control" in err_txt

        # diff_rom_bytes unmapped_only treats added overlay tables (0x0A0..0x0CC) as mapped.
        unmapped_bytes = _parse_mcp_payload(
            mcp.call_tool("diff_rom_bytes", {"against": "compare", "unmapped_only": True})
        )
        unmapped_ranges = [
            (int(str(r["start"]), 16), int(str(r["end"]), 16)) for r in unmapped_bytes["runs"]
        ]
        assert any(s <= 0x1F0 < e for s, e in unmapped_ranges), unmapped_ranges
        assert not any(s < 0x0D0 and e > 0x0A0 for s, e in unmapped_ranges), unmapped_ranges

        # 5B. Patched A vs Patched B (relocated +0x80): direct match, zero fallback / N/A.
        _parse_mcp_payload(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(imgs["patched_b"])}
            )
        )
        dash_cmp_b = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": "rom"}))[
            "rom"
        ]
        assert dash_cmp_b["compare_match_kind"] == "patched"
        assert {f["id"] for f in dash_cmp_b["compare_detected_features"]} == {
            "map_switching",
            "launch_control",
        }
        diff_p_vs_p = _parse_mcp_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        assert diff_p_vs_p["compare_match_kind"] == "patched"
        assert diff_p_vs_p["compare_code_layout_id"] == "e2e_layout_patch_b"
        assert diff_p_vs_p["compare_features"]["differs"] is False
        assert sorted(diff_p_vs_p["compare_features"]["shared_ids"]) == [
            "launch_control",
            "map_switching",
        ]
        assert diff_p_vs_p["compare_features"]["fallback_tables_count"] == 0
        assert diff_p_vs_p["unavailable_table_count"] == 0

        lc_delta = _parse_mcp_payload(
            mcp.call_tool("read_rom_table", {"table_id": "launch_rpm", "mode": "delta_compare"})
        )
        assert lc_delta["via_base_fallback"] is False
        assert math.isclose(float(lc_delta["values"][0][0]), -300.0, abs_tol=0.1)

        # 5C. Stock A vs Patched A: only_in_compare lists both features, base tables match cleanly.
        _parse_mcp_payload(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(imgs["stock_a"])})
        )
        _parse_mcp_payload(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(imgs["patched_a"])}
            )
        )
        diff_s_vs_p = _parse_mcp_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        assert diff_s_vs_p["compare_features"]["differs"] is True
        assert diff_s_vs_p["compare_features"]["only_in_primary"] == []
        assert {f["id"] for f in diff_s_vs_p["compare_features"]["only_in_compare"]} == {
            "map_switching",
            "launch_control",
        }
        assert diff_s_vs_p["unavailable_table_count"] == 0
        s_vs_p_ids = {t["table_id"]: t for t in diff_s_vs_p["tables"]}
        assert "main_timing" in s_vs_p_ids
        assert s_vs_p_ids["main_timing"]["compare_table_name"] == "Map 1 - Main Timing"

        # Same base_xmlid but distinct code_layout_id (e2e_layout_stock vs e2e_layout_patch_a):
        # cross_rom stays False while address_space_aligned is False, so compare overlay tables
        # are excluded from coverage attribution (0x0A0..0x0CC stay unmapped).
        s_vs_p_diff_bytes = _parse_mcp_payload(
            mcp.call_tool("diff_rom_bytes", {"against": "compare", "unmapped_only": True})
        )
        assert s_vs_p_diff_bytes["cross_rom"] is False
        assert s_vs_p_diff_bytes["address_space_aligned"] is False
        s_vs_p_unmapped_ranges = [
            (int(str(r["start"]), 16), int(str(r["end"]), 16)) for r in s_vs_p_diff_bytes["runs"]
        ]
        assert any(s <= 0x0A0 and e >= 0x0BA for s, e in s_vs_p_unmapped_ranges), (
            s_vs_p_unmapped_ranges
        )
        assert any(s <= 0x0C0 and e >= 0x0C2 for s, e in s_vs_p_unmapped_ranges), (
            s_vs_p_unmapped_ranges
        )
        assert any(s <= 0x0C4 and e >= 0x0CD for s, e in s_vs_p_unmapped_ranges), (
            s_vs_p_unmapped_ranges
        )
        s_vs_p_all_bytes = _parse_mcp_payload(
            mcp.call_tool("diff_rom_bytes", {"against": "compare", "unmapped_only": False})
        )
        assert s_vs_p_all_bytes["address_space_aligned"] is False
        s_vs_p_table_ids = {
            tid for run in s_vs_p_all_bytes["runs"] for tid in (run.get("table_ids") or ())
        }
        assert "slot2_main_timing" not in s_vs_p_table_ids
        assert "launch_rpm" not in s_vs_p_table_ids

        # Aligned reverse compare (Stock A vs Patched Aligned, both e2e_layout_stock):
        # address_space_aligned is True and compare overlay tables (0x0A0..0x0CC) are mapped
        # instead of inflating unmapped_changed_bytes.
        _parse_mcp_payload(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(imgs["patched_aligned"])}
            )
        )
        rev_aligned_unmapped = _parse_mcp_payload(
            mcp.call_tool("diff_rom_bytes", {"against": "compare", "unmapped_only": True})
        )
        assert rev_aligned_unmapped["cross_rom"] is False
        assert rev_aligned_unmapped["address_space_aligned"] is True
        rev_unmapped_ranges = [
            (int(str(r["start"]), 16), int(str(r["end"]), 16)) for r in rev_aligned_unmapped["runs"]
        ]
        assert any(s <= 0x1F0 < e for s, e in rev_unmapped_ranges), rev_unmapped_ranges
        assert not any(s < 0x0D0 and e > 0x0A0 for s, e in rev_unmapped_ranges), rev_unmapped_ranges
        rev_aligned_all = _parse_mcp_payload(
            mcp.call_tool("diff_rom_bytes", {"against": "compare", "unmapped_only": False})
        )
        assert rev_aligned_all["address_space_aligned"] is True
        rev_table_ids = {
            tid for run in rev_aligned_all["runs"] for tid in (run.get("table_ids") or ())
        }
        assert "slot2_main_timing" in rev_table_ids
        assert "launch_rpm" in rev_table_ids

        # 5D. Stock A vs Stock B: fast path, no feature differences, no unavailable tables.
        _parse_mcp_payload(
            mcp.call_tool(
                "open_rom_session", {"action": "load_compare", "path": str(imgs["stock_b"])}
            )
        )
        diff_s_vs_s = _parse_mcp_payload(mcp.call_tool("get_rom_diff", {"against": "compare"}))
        assert diff_s_vs_s["compare_features"]["differs"] is False
        assert diff_s_vs_s["unavailable_table_count"] == 0
        assert {t["table_id"] for t in diff_s_vs_s["tables"]} == {
            "main_timing",
            "rev_limit",
            "mode_switch",
        }
    finally:
        _dismiss_active_modal_if_any(session)


def test_rom_overlay_qt_ui_dialogs_tree_pills_cards_and_copy_workflows(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify RomInfoDialog, RomDiffSummaryDialog, tree delegate tags, cards, and fallback copy."""
    imgs = _build_overlay_fixture_images(tmp_path)
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_OVERLAY_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Open Patched A via menu and verify RomInfoDialog overlay metadata.
        _open_file_via_menu(
            session,
            "menu.rom.open",
            imgs["patched_a"],
            toast_substring=f"Loaded ROM {_BASE_XMLID}",
        )
        _ensure_rom_tree_visible(client)

        client.trigger_action(ui_id="menu.rom.info", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_info")
        assert client.get_widget_info({"ui_id": "dialog.rom_info.match_kind"})["text"] == "Patched"
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_info.layouts"})["text"]
            == "e2e_layout_patch_a / e2e_cs_std"
        )
        feats_info = client.get_widget_info({"ui_id": "dialog.rom_info.detected_features"})
        assert feats_info["text"] == "Map Switching, Launch Control"
        assert _OVERLAY_PROVIDER_ID in str(feats_info.get("tooltip", ""))
        assert "slots=2" in str(feats_info.get("tooltip", ""))
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # Load Stock A as Compare ROM via dock.rom_tree.compare_btn.
        client.click({"ui_id": "dock.rom_tree.compare_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=imgs["stock_a"], accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(
            session,
            f"Comparing {_BASE_XMLID} against {_BASE_XMLID} \u00b7 {imgs['stock_a'].name}",
        )

        # 1. Tree delegate CMP_TAG_ROLE pills & clean display text (no inline delta text).
        fb_tree = client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Map 2 - Main Timing",
            click=False,
            expand=True,
        )
        assert fb_tree["text"] == "Map 2 - Main Timing"
        assert fb_tree["cmp_tag"] == [f"\u03943 {_COMPARE_FALLBACK_SYMBOL}", "fallback"]
        assert "vs Stock base" in str(fb_tree.get("tooltip", ""))

        na_tree = client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Launch Control RPM",
            click=False,
            expand=True,
        )
        assert na_tree["text"] == "Launch Control RPM"
        assert na_tree["cmp_tag"] == ["N/A", "na"]
        assert "Compare ROM: N/A" in str(na_tree.get("tooltip", ""))

        # 2. Tree context menu: disabled N/A copy action with feature tooltip.
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Launch Control RPM",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="context menu open for Launch Control RPM",
        )
        popup_acts = _collect_popup_actions(client)
        na_copy = [a for a in popup_acts if "Copy Table From Compare ROM (N/A)" in str(a["text"])]
        assert len(na_copy) == 1, popup_acts
        assert na_copy[0]["enabled"] is False
        assert "Launch Control" in str(na_copy[0].get("tooltip", ""))
        client.key_press("escape", locator={"class_name": "QMenu", "scope": "popup"})
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="context menu closed for Launch Control RPM",
        )

        # 3. Tree context menu: Table Properties shows Overlay Feature + Compare Base Table.
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Map 2 - Main Timing",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="context menu open for Map 2 - Main Timing",
        )
        client.trigger_action(text="Table Properties & Raw Hex...", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_table_props")
        prop_labels = _modal_label_texts(session)
        assert "Map Switching (map_switching)" in prop_labels, prop_labels
        assert "main_timing" in prop_labels, prop_labels
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # 4. Tree context menu: Copy Table From Compare ROM (vs Stock) resets slot2_curve to stock.
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Map 2 - Target Curve",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="context menu open for Map 2 - Target Curve",
        )
        client.trigger_action(text="Copy Table From Compare ROM (vs Stock)")
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="context menu closed after fallback copy",
        )
        _wait_for_toast(session, "(Stock base)")
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_mcp_payload(
                        mcp.call_tool("read_rom_table", {"table_id": "slot2_curve"})
                    )["values"][0][1]
                ),
                20.0,
                abs_tol=0.05,
            ),
            description="slot2_curve copied from Stock base target_curve",
        )

        # 5. Open 3D fallback, 2D fallback, 2D patch-only, and ROM Parameters cards.
        for title_needle in (
            "Map 2 - Main Timing",
            "Map 2 - Target Curve",
            "Launch Control Ramp",
        ):
            _ensure_rom_tree_visible(client)
            client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains=title_needle,
                double_click=True,
                expand=True,
            )
            _wait_until(
                lambda needle=title_needle: any(
                    str(m.get("ui_id", "")).endswith(".title")
                    and needle.lower() in str(m.get("text", "")).lower()
                    for m in client.query({"ui_id_prefix": "card."}, limit=200).get("matches", [])
                ),
                description=f"ROM card opened for {title_needle!r}",
            )

        client.trigger_action(ui_id="menu.rom.params")
        client.wait_for({"ui_id": "romparams.view_mode_btn"})

        card_3d_id = _find_card_id(client, "Map 2 - Main Timing")
        card_2d_fb_id = _find_card_id(client, "Map 2 - Target Curve")
        card_2d_na_id = _find_card_id(client, "Launch Control Ramp")
        params_card_id = _find_card_id(client, "ROM Parameters")

        # Params card immediately renders compact fallback symbol and N/A in Current mode.
        param_badges = client.query(
            {
                "within": {"ui_id": f"card.{params_card_id}"},
                "object_name": "ParamCmpBadge",
                "visible_only": True,
            },
            limit=30,
        ).get("matches", [])
        badge_texts = [str(m.get("text", "")) for m in param_badges]
        assert any(t == "N/A" for t in badge_texts), badge_texts
        fb_cur_badges = [m for m in param_badges if _COMPARE_FALLBACK_SYMBOL in str(m.get("text"))]
        assert fb_cur_badges, badge_texts
        assert all("vs Stock" not in str(m.get("text", "")) for m in fb_cur_badges), badge_texts
        assert any("Stock base" in str(m.get("tooltip", "")) for m in fb_cur_badges), fb_cur_badges

        # Switch to Delta view mode via 3D card -> all cards sync to Delta compare badges.
        _select_view_mode_via_btn(client, "rom3d.view_mode_btn", "View: Delta")

        delta_param_badges = client.query(
            {
                "within": {"ui_id": f"card.{params_card_id}"},
                "object_name": "ParamCmpBadge",
                "visible_only": True,
            },
            limit=30,
        ).get("matches", [])
        delta_badge_texts = [str(m.get("text", "")) for m in delta_param_badges]
        assert any(t == "N/A" for t in delta_badge_texts), delta_badge_texts
        fb_delta_badges = [
            m
            for m in delta_param_badges
            if str(m.get("text", "")).startswith("Cur ")
            and str(m.get("text", "")).endswith(f" {_COMPARE_FALLBACK_SYMBOL}")
        ]
        assert fb_delta_badges, delta_badge_texts
        assert all("vs Stock" not in str(m.get("text", "")) for m in fb_delta_badges)
        assert any("Stock base" in str(m.get("tooltip", "")) for m in fb_delta_badges)

        fb_3d_pills = client.query(
            {"within": {"ui_id": f"card.{card_3d_id}"}, "class_name": "QLabel", "text": "DELTA"},
            limit=5,
        ).get("matches", [])
        assert fb_3d_pills, "Expected DELTA compare pill on 3D fallback card"
        assert "Stock base" in str(fb_3d_pills[0].get("tooltip", ""))

        cap_3d = client.query(
            {
                "within": {
                    "within": {"ui_id": f"card.{card_3d_id}"},
                    "object_name": "RomCaptionWrap",
                },
                "class_name": "QLabel",
                "text_contains": _COMPARE_FALLBACK_SYMBOL,
            },
            limit=5,
        ).get("matches", [])
        assert cap_3d, "Expected compact fallback symbol in 3D RomCaptionWrap caption"
        assert "vs Stock" not in str(cap_3d[0].get("text", ""))
        assert "Stock base" in str(cap_3d[0].get("tooltip", ""))

        fb_2d_pills = client.query(
            {"within": {"ui_id": f"card.{card_2d_fb_id}"}, "class_name": "QLabel", "text": "DELTA"},
            limit=5,
        ).get("matches", [])
        assert fb_2d_pills, "Expected DELTA compare pill on 2D fallback card"
        assert "Stock base" in str(fb_2d_pills[0].get("tooltip", ""))

        na_2d_pills = client.query(
            {
                "within": {"ui_id": f"card.{card_2d_na_id}"},
                "class_name": "QLabel",
                "text": "DELTA \u00b7 N/A",
            },
            limit=5,
        ).get("matches", [])
        assert na_2d_pills, "Expected 'DELTA · N/A' compare pill on 2D patch-only card"
        assert "Launch Control" in str(na_2d_pills[0].get("tooltip", ""))

        # 6. RomDiffSummaryDialog: feature summary, [vs Stock] row copy, N/A row disable, Stock tab.
        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")

        feat_sum = client.get_widget_info({"ui_id": "dialog.rom_diff.feature_summary"})
        assert feat_sum["visible"] is True
        assert feat_sum["text"] == "Features: +Map Switching, +Launch Control (vs Stock)"
        assert "fallback" in str(feat_sum.get("tooltip", "")).lower()
        assert "N/A" in str(
            client.get_widget_info({"ui_id": "dialog.rom_diff.summary"}).get("text", "")
        )

        # Default sort orders changed tables by Changed col 3 descending above N/A rows,
        # with elided single-line Table cells and DIFF_TAG_ROLE fallback pill.
        diff_tbl_info = client.get_widget_info({"ui_id": "dialog.rom_diff.table"})
        assert diff_tbl_info["sorting_enabled"] is True
        assert diff_tbl_info["sort_indicator_shown"] is True
        assert diff_tbl_info["sort_indicator_section"] == 3
        assert diff_tbl_info["sort_indicator_order"] == "descending"
        assert diff_tbl_info["word_wrap"] is False
        assert diff_tbl_info["text_elide_mode"] == "elide_right"

        diff_row_count = int(diff_tbl_info["count"])
        assert diff_row_count >= 5
        row_tids: dict[str, int] = {}
        row_changed_counts: dict[str, int] = {}
        ordered_numeric_counts: list[int] = []
        for r_idx in range(diff_row_count):
            meta = client.select_list_item(
                {"ui_id": "dialog.rom_diff.table"}, row=r_idx, column=0, click=False
            )
            tid = str(meta["user_data"])
            row_tids[tid] = r_idx
            col3_head = (
                str(
                    client.select_list_item(
                        {"ui_id": "dialog.rom_diff.table"}, row=r_idx, column=3, click=False
                    )["text"]
                )
                .split("/", 1)[0]
                .strip()
            )
            if col3_head.isdigit():
                cnt = int(col3_head)
                row_changed_counts[tid] = cnt
                ordered_numeric_counts.append(cnt)
        assert ordered_numeric_counts == sorted(ordered_numeric_counts, reverse=True)
        assert row_changed_counts["slot2_main_timing"] == 3
        assert row_changed_counts["main_timing"] == 1
        assert row_tids["slot2_main_timing"] < row_tids["main_timing"]
        assert max(
            row_tids["main_timing"],
            row_tids["slot2_main_timing"],
            row_tids["slot2_rev_limit"],
        ) < min(row_tids["launch_rpm"], row_tids["launch_curve"], row_tids["launch_switch"])
        main_row = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"}, row=row_tids["main_timing"], column=0, click=False
        )
        assert main_row["diff_tag"] is None

        # Search "n/a": Launch Control row disables Copy From Compare with reason tooltip.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "n/a")
        client.process_events(rounds=3)
        assert client.get_widget_info({"ui_id": "dialog.rom_diff.table"})["count"] == 3
        na_col3 = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"}, row=0, column=3, click=True
        )
        na_col4 = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"}, row=0, column=4, click=False
        )
        assert na_col3["text"] == "N/A"
        assert na_col4["text"] == "--"
        copy_btn_na = client.get_widget_info({"ui_id": "dialog.rom_diff.copy_from_compare_btn"})
        assert copy_btn_na["enabled"] is False
        assert "Launch Control" in str(copy_btn_na.get("tooltip", ""))

        # Search "[vs stock]" -> fallback rows keep clean text + DIFF_TAG_ROLE pill; copy works.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "[vs stock]")
        client.process_events(rounds=3)
        fb_row = client.select_list_item(
            {"ui_id": "dialog.rom_diff.table"},
            text_contains="Map 2 - Main Timing",
            column=0,
            click=True,
        )
        assert fb_row["text"] == "Map 2 - Main Timing"
        assert fb_row["diff_tag"] == _COMPARE_FALLBACK_SYMBOL
        assert "Stock base" in str(fb_row.get("tooltip", ""))
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_diff.copy_from_compare_btn"})["enabled"]
            is True
        )
        client.click({"ui_id": "dialog.rom_diff.copy_from_compare_btn"})
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_mcp_payload(
                        mcp.call_tool("read_rom_table", {"table_id": "slot2_main_timing"})
                    )["values"][0][0]
                ),
                10.0,
                abs_tol=0.05,
            ),
            description="slot2_main_timing copied from Stock base in RomDiffSummaryDialog",
        )

        # Switching Against combo to Stock hides dialog.rom_diff.feature_summary.
        client.set_text({"ui_id": "dialog.rom_diff.search"}, "")
        client.select_combo({"ui_id": "dialog.rom_diff.against"}, data="stock")
        client.process_events(rounds=3)
        assert (
            client.get_widget_info(
                {"ui_id": "dialog.rom_diff.feature_summary", "visible_only": False}
            )["visible"]
            is False
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # 7. Switch Compare ROM to relocated Patched B: feature summary hidden, direct match active.
        _open_file_via_menu(
            session,
            "menu.rom.compare",
            imgs["patched_b"],
            toast_substring=(
                f"Comparing {_BASE_XMLID} against {_BASE_XMLID} \u00b7 {imgs['patched_b'].name}"
            ),
        )
        _ensure_rom_tree_visible(client)
        lc_direct = client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Launch Control RPM",
            click=False,
            expand=True,
        )
        assert lc_direct["cmp_tag"] == ["\u03941", "cmp"]

        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        assert (
            client.get_widget_info(
                {"ui_id": "dialog.rom_diff.feature_summary", "visible_only": False}
            )["visible"]
            is False
        )
        assert "N/A" not in str(
            client.get_widget_info({"ui_id": "dialog.rom_diff.summary"}).get("text", "")
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # 8. Open Stock A as a second session: Compare Against Open ROM shows Stock vs banner,
        # and Copy Table From Open ROM performs Stock-base fallback copy into Patched A.
        _open_file_via_menu(session, "menu.rom.open", imgs["stock_a"])
        _ensure_rom_tree_visible(client)
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dock.rom_tree.rom_selector"})["count"] == 2
                and Path(
                    str(_parse_mcp_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["stock_a"].resolve()
            ),
            description="stock_a.bin opened as second ROM session",
        )

        client.trigger_action(ui_id="menu.rom.compare_open", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.dialog_action("accept")
        client.wait_for_no_modal()
        _wait_for_toast(
            session,
            f"Comparing {_BASE_XMLID} against {_BASE_XMLID} \u00b7 {imgs['patched_a'].name}",
        )

        _ensure_rom_tree_visible(client)
        client.click({"ui_id": "dock.rom_tree.diff_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_diff")
        stock_vs_feat = client.get_widget_info({"ui_id": "dialog.rom_diff.feature_summary"})
        assert stock_vs_feat["visible"] is True
        assert stock_vs_feat["text"] == "Features: Stock vs Map Switching, Launch Control"
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # Switch back to Patched A and copy slot2_rev_limit via Copy Table From Open ROM fallback.
        _ensure_rom_tree_visible(client)
        client.select_combo({"ui_id": "dock.rom_tree.rom_selector"}, index=0)
        _wait_until(
            lambda: (
                Path(
                    str(_parse_mcp_payload(mcp.call_tool("get_rom_info", {}))["source_path"])
                ).resolve()
                == imgs["patched_a"].resolve()
            ),
            description="active ROM switched back to patched_a.bin",
        )

        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Map 2 - Rev Limit",
            right_click=True,
            expand=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="context menu open for Map 2 - Rev Limit",
        )
        open_rom_label = f"{_BASE_XMLID} \u00b7 {imgs['stock_a'].name}"
        client.trigger_action(text=open_rom_label)
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="context menu closed after Copy Table From Open ROM",
        )
        _wait_for_toast(session, "Copied Map 2 - Rev Limit")
        rev_toasts = [
            str(t.get("text", ""))
            for t in client.get_state().get("toasts", ())
            if "Copied Map 2 - Rev Limit" in str(t.get("text", ""))
        ]
        assert any("(Stock base)" in t for t in rev_toasts), rev_toasts
        _wait_until(
            lambda: math.isclose(
                float(
                    _parse_mcp_payload(
                        mcp.call_tool("read_rom_table", {"table_id": "slot2_rev_limit"})
                    )["values"][0][0]
                ),
                6800.0,
                abs_tol=0.1,
            ),
            description="slot2_rev_limit copied from open stock_a.bin via Stock base fallback",
        )
    finally:
        _dismiss_active_modal_if_any(session)
