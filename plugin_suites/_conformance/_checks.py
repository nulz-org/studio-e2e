"""Shared UI interaction and registry assertion helpers for Plugin API v1 conformance."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from harness.app_launcher import REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from plugin_suites._conformance.manifest import PluginManifestEntry

MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
CATALOG_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
INSTALL_META_FILENAME = ".install-meta.json"


def dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def wait_for_status(
    session: StudioSession,
    predicate: Callable[[str], bool],
    *,
    description: str,
    timeout: float = 20.0,
) -> str:
    deadline = time.monotonic() + timeout
    last_text = ""
    while True:
        info = session.client.get_widget_info({"ui_id": "dialog.plugins.status"})
        last_text = str(info.get("text") or "")
        if predicate(last_text):
            return last_text
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; "
                f"last dialog.plugins.status={last_text!r}"
            )
        time.sleep(0.05)


def wait_for_enabled(
    session: StudioSession,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_info: dict[str, Any] = {}
    while True:
        last_info = session.client.get_widget_info(locator)
        if bool(last_info.get("visible")) and bool(last_info.get("enabled")):
            return last_info
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; last_info={last_info!r}"
            )
        time.sleep(0.05)


def open_plugins_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.plugins")
    session.client.wait_for({"ui_id": "dialog.plugins.tabs"})
    session.client.wait_for({"ui_id": "dialog.plugins.table"})


def select_catalog_plugin(session: StudioSession, plugin_id: str) -> None:
    session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
    session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
    session.client.select_list_item(
        {"ui_id": "dialog.plugins.catalog_table"},
        text=plugin_id,
        column=1,
    )
    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.install_catalog_btn"},
        description=f"catalog install button enabled for {plugin_id}",
    )


def select_installed_plugin(session: StudioSession, plugin_id: str) -> None:
    session.client.select_list_item(
        {"ui_id": "dialog.plugins.table"},
        text=plugin_id,
        column=1,
    )


def read_install_meta(installed_dir: Path) -> dict[str, Any]:
    meta_path = installed_dir / INSTALL_META_FILENAME
    if not meta_path.is_file():
        raise AssertionError(f"Missing install metadata: {meta_path}")
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"Invalid install metadata JSON: {meta_path}")
    return raw


def read_settings_json(settings_path: Path) -> dict[str, Any]:
    raw = json.loads(settings_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"Invalid settings JSON: {settings_path}")
    return raw


def find_plugin_record(host_info: Mapping[str, Any], plugin_id: str) -> dict[str, Any]:
    target = plugin_id.strip().lower()
    raw_plugins = host_info.get("plugins")
    if not isinstance(raw_plugins, list):
        raise AssertionError(f"Expected plugins list in get_plugin_host_info(), got {host_info!r}")
    for rec in raw_plugins:
        if isinstance(rec, dict) and str(rec.get("plugin_id") or "").strip().lower() == target:
            return rec
    raise AssertionError(f"Plugin {plugin_id!r} not found in get_plugin_host_info()['plugins']")


def cold_restart_session(
    session: StudioSession,
    *,
    studio_launcher: Callable[..., StudioSession],
    merged_env: dict[str, str],
) -> StudioSession:
    case_dir = session.case_dir
    persisted_settings = read_settings_json(session.settings_path)
    session.stop(force=True)
    return studio_launcher(
        case_dir=case_dir,
        demo=True,
        settings_overrides=persisted_settings,
        extra_plugin_dirs=(LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(MOCK_PLUGIN_ID,),
        extra_env=merged_env,
    )


def assert_missing_items(
    label: str,
    expected: Sequence[str],
    actual: Sequence[str] | Mapping[str, Any],
) -> None:
    if not expected:
        return
    actual_set = {str(item) for item in actual}
    missing = [item for item in expected if item not in actual_set]
    if missing:
        raise AssertionError(f"Missing {label}: {missing} (actual={sorted(actual_set)})")


def assert_unexpected_items(
    label: str,
    forbidden: Sequence[str],
    actual: Sequence[str] | Mapping[str, Any],
) -> None:
    if not forbidden:
        return
    actual_set = {str(item) for item in actual}
    present = [item for item in forbidden if item in actual_set]
    if present:
        raise AssertionError(
            f"Stale {label} still registered after unload: {present} (actual={sorted(actual_set)})"
        )


def registry_checks(entry: PluginManifestEntry) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return (
        ("protocols", entry.expected_protocols),
        ("can_decoders", entry.expected_can_decoders),
        ("demo_sources", entry.expected_demo_sources),
        ("checksums", entry.expected_checksums),
        ("flash_providers", entry.expected_flashers),
        ("live_tuning_providers", entry.expected_live_tuning),
        ("presets", entry.expected_presets),
        ("dyno_presets", entry.expected_dyno_presets),
        ("event_rules", entry.expected_event_rules),
        ("diagnostic_targets", entry.expected_diagnostic_targets),
        ("rom_image_resolvers", entry.expected_rom_image_resolvers),
        ("rom_overlay_providers", entry.expected_rom_overlay_providers),
        ("rom_builders", entry.expected_rom_builders),
        ("mcp_extensions", entry.expected_mcp_extensions),
    )


def assert_unloaded_plugin_cleanup(
    entry: PluginManifestEntry,
    host_info: Mapping[str, Any],
    *,
    check_mcp_extra_servers: bool = False,
) -> None:
    registries = host_info.get("registries")
    if not isinstance(registries, dict):
        raise AssertionError(
            f"Expected registries dict in get_plugin_host_info(), got {type(registries)!r}"
        )
    for reg_key, forbidden_items in registry_checks(entry):
        if forbidden_items:
            assert_unexpected_items(
                f"registries.{reg_key}",
                forbidden_items,
                registries.get(reg_key, ()),
            )

    if check_mcp_extra_servers and entry.expected_mcp_extra_servers:
        extra_servers = host_info.get("mcp_extra_servers")
        if not isinstance(extra_servers, dict):
            raise AssertionError("Expected mcp_extra_servers dict in get_plugin_host_info()")
        assert_unexpected_items(
            "mcp_extra_servers",
            entry.expected_mcp_extra_servers,
            extra_servers,
        )


def assert_loaded_plugin_conformance(
    entry: PluginManifestEntry,
    host_info: Mapping[str, Any],
    *,
    check_mcp_extra_servers: bool,
) -> dict[str, Any]:
    loaded_ids = [str(pid).strip().lower() for pid in host_info.get("loaded_plugin_ids", ())]
    if entry.plugin_id not in loaded_ids:
        raise AssertionError(
            f"Plugin {entry.plugin_id!r} absent from loaded_plugin_ids: {loaded_ids}"
        )
    rec = find_plugin_record(host_info, entry.plugin_id)
    if rec.get("state") != "loaded":
        raise AssertionError(
            f"Expected {entry.plugin_id!r} state='loaded', got {rec.get('state')!r}"
        )
    actual_api = str(rec.get("api_version") or "")
    if actual_api != entry.api_version:
        raise AssertionError(
            f"Expected {entry.plugin_id!r} api_version={entry.api_version!r}, got {actual_api!r}"
        )
    if rec.get("ui_loaded") is not True:
        raise AssertionError(
            f"Expected {entry.plugin_id!r} ui_loaded=True, got {rec.get('ui_loaded')!r}"
        )
    if str(rec.get("error") or "") != "":
        raise AssertionError(f"Unexpected core error for {entry.plugin_id!r}: {rec.get('error')!r}")
    if str(rec.get("ui_error") or "") != "":
        raise AssertionError(
            f"Unexpected UI error for {entry.plugin_id!r}: {rec.get('ui_error')!r}"
        )

    owned = rec.get("owned_capabilities")
    assert_missing_items(
        f"{entry.plugin_id} owned_capabilities",
        entry.expected_capabilities,
        owned if isinstance(owned, (list, dict)) else (),
    )

    registries = host_info.get("registries")
    if not isinstance(registries, dict):
        raise AssertionError(
            f"Expected registries dict in get_plugin_host_info(), got {type(registries)!r}"
        )
    for reg_key, expected_items in registry_checks(entry):
        if expected_items:
            assert_missing_items(
                f"registries.{reg_key}", expected_items, registries.get(reg_key, ())
            )

    if check_mcp_extra_servers and entry.expected_mcp_extra_servers:
        extra_servers = host_info.get("mcp_extra_servers")
        if not isinstance(extra_servers, dict):
            raise AssertionError("Expected mcp_extra_servers dict in get_plugin_host_info()")
        assert_missing_items("mcp_extra_servers", entry.expected_mcp_extra_servers, extra_servers)
    return rec


def bump_minor_semver(version: str) -> str:
    """Increment the minor component of a ``major.minor.patch`` SemVer string."""
    core = version.strip().lstrip("v").split("+", 1)[0].split("-", 1)[0]
    parts = core.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Cannot bump minor SemVer for version {version!r}")
    return f"{int(parts[0])}.{int(parts[1]) + 1}.0"
