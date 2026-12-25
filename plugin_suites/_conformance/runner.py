"""Universal out-of-process Plugin API v1 conformance verification runner."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import write_mock_services_config
from plugin_suites._conformance.packaging import (
    ResolvedPluginPackage,
    build_catalog_scenario_from_package,
    build_rolling_update_zip,
    is_prerelease_version,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from harness.app_launcher import StudioSession
    from plugin_suites._conformance.manifest import PluginManifestEntry

_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_CATALOG_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_INSTALL_META_FILENAME = ".install-meta.json"

_CONTRACT_CHECK_SCRIPT = """
import json
import sys
from pathlib import Path
from nulz_studio_sdk import verify_plugin_contract

zip_path = Path(sys.argv[1])
report = verify_plugin_contract(zip_path)
payload = {
    "plugin_id": report.plugin_id,
    "passed": bool(report.passed),
    "ok": bool(report.passed),
    "errors": [
        {"code": i.code, "message": i.message}
        for i in report.errors
    ],
    "warnings": [
        {"code": i.code, "message": i.message}
        for i in report.warnings
    ],
    "owned_capabilities": {
        k: list(v) for k, v in sorted(report.owned_capabilities.items())
    },
}
print(json.dumps(payload))
"""


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _wait_for_status(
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


def _wait_for_enabled(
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


def _open_plugins_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.plugins")
    session.client.wait_for({"ui_id": "dialog.plugins.tabs"})
    session.client.wait_for({"ui_id": "dialog.plugins.table"})


def _select_catalog_plugin(session: StudioSession, plugin_id: str) -> None:
    session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
    session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
    session.client.select_list_item(
        {"ui_id": "dialog.plugins.catalog_table"},
        text=plugin_id,
        column=1,
    )
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.install_catalog_btn"},
        description=f"catalog install button enabled for {plugin_id}",
    )


def _select_installed_plugin(session: StudioSession, plugin_id: str) -> None:
    session.client.select_list_item(
        {"ui_id": "dialog.plugins.table"},
        text=plugin_id,
        column=1,
    )


def _read_install_meta(installed_dir: Path) -> dict[str, Any]:
    meta_path = installed_dir / _INSTALL_META_FILENAME
    if not meta_path.is_file():
        raise AssertionError(f"Missing install metadata: {meta_path}")
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"Invalid install metadata JSON: {meta_path}")
    return raw


def _read_settings_json(settings_path: Path) -> dict[str, Any]:
    raw = json.loads(settings_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"Invalid settings JSON: {settings_path}")
    return raw


def _find_plugin_record(host_info: Mapping[str, Any], plugin_id: str) -> dict[str, Any]:
    target = plugin_id.strip().lower()
    raw_plugins = host_info.get("plugins")
    if not isinstance(raw_plugins, list):
        raise AssertionError(f"Expected plugins list in get_plugin_host_info(), got {host_info!r}")
    for rec in raw_plugins:
        if isinstance(rec, dict) and str(rec.get("plugin_id") or "").strip().lower() == target:
            return rec
    raise AssertionError(f"Plugin {plugin_id!r} not found in get_plugin_host_info()['plugins']")


def _cold_restart_session(
    session: StudioSession,
    *,
    studio_launcher: Callable[..., StudioSession],
    merged_env: dict[str, str],
) -> StudioSession:
    case_dir = session.case_dir
    persisted_settings = _read_settings_json(session.settings_path)
    session.stop(force=True)
    return studio_launcher(
        case_dir=case_dir,
        demo=True,
        settings_overrides=persisted_settings,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env=merged_env,
    )


def _assert_missing_items(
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


def _assert_unexpected_items(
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


def _registry_checks(entry: PluginManifestEntry) -> tuple[tuple[str, tuple[str, ...]], ...]:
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
        ("mcp_extensions", entry.expected_mcp_extensions),
    )


def _assert_unloaded_plugin_cleanup(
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
    for reg_key, forbidden_items in _registry_checks(entry):
        if forbidden_items:
            _assert_unexpected_items(
                f"registries.{reg_key}",
                forbidden_items,
                registries.get(reg_key, ()),
            )

    if check_mcp_extra_servers and entry.expected_mcp_extra_servers:
        extra_servers = host_info.get("mcp_extra_servers")
        if not isinstance(extra_servers, dict):
            raise AssertionError("Expected mcp_extra_servers dict in get_plugin_host_info()")
        _assert_unexpected_items(
            "mcp_extra_servers",
            entry.expected_mcp_extra_servers,
            extra_servers,
        )


def _assert_loaded_plugin_conformance(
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
    rec = _find_plugin_record(host_info, entry.plugin_id)
    if rec.get("state") != "loaded":
        raise AssertionError(
            f"Expected {entry.plugin_id!r} state='loaded', got {rec.get('state')!r}"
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
    _assert_missing_items(
        f"{entry.plugin_id} owned_capabilities",
        entry.expected_capabilities,
        owned if isinstance(owned, (list, dict)) else (),
    )

    registries = host_info.get("registries")
    if not isinstance(registries, dict):
        raise AssertionError(
            f"Expected registries dict in get_plugin_host_info(), got {type(registries)!r}"
        )
    for reg_key, expected_items in _registry_checks(entry):
        if expected_items:
            _assert_missing_items(
                f"registries.{reg_key}", expected_items, registries.get(reg_key, ())
            )

    if check_mcp_extra_servers and entry.expected_mcp_extra_servers:
        extra_servers = host_info.get("mcp_extra_servers")
        if not isinstance(extra_servers, dict):
            raise AssertionError("Expected mcp_extra_servers dict in get_plugin_host_info()")
        _assert_missing_items("mcp_extra_servers", entry.expected_mcp_extra_servers, extra_servers)
    return rec


def _write_mock_config(
    config_path: Path,
    scenario: dict[str, Any],
) -> None:
    write_mock_services_config(config_path, catalog=scenario)


def _step_reject_corrupt_sha256(
    session: StudioSession,
    entry: PluginManifestEntry,
) -> None:
    _open_plugins_dialog(session)
    _select_catalog_plugin(session, entry.plugin_id)
    session.client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
    status = _wait_for_status(
        session,
        lambda text: "Catalog install failed" in text,
        description="corrupt SHA-256 catalog install failure status",
    )
    if "sha-256" not in status.lower():
        raise AssertionError(f"Expected SHA-256 failure detail in status, got {status!r}")
    modal = session.client.wait_for_modal(class_name="QMessageBox")
    if modal.get("class") != "QMessageBox":
        raise AssertionError(f"Expected QMessageBox after corrupt SHA-256 failure, got {modal!r}")
    session.client.dialog_action("accept")
    session.client.wait_for_modal(ui_id="dialog.plugins")
    installed_dir = session.config_dir / "plugins" / entry.plugin_id
    if installed_dir.exists():
        raise AssertionError(f"Corrupt SHA-256 install must not create {installed_dir}")


def _step_install_and_verify(
    session: StudioSession,
    entry: PluginManifestEntry,
    pkg: ResolvedPluginPackage,
    config_path: Path,
    scenario_dir: Path,
    *,
    release_tag: str,
) -> Path:
    v1_scenario = build_catalog_scenario_from_package(
        entry,
        pkg,
        scenario_dir,
        release_tag=release_tag,
        corrupt_sha256=False,
    )
    _write_mock_config(config_path, v1_scenario)
    _select_catalog_plugin(session, entry.plugin_id)
    session.client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
    status = _wait_for_status(
        session,
        lambda text: "Installed and enabled" in text and f"v{pkg.version}" in text,
        description=f"catalog install completion for {entry.plugin_id} v{pkg.version}",
    )
    tab_idx = session.client.get_widget_info({"ui_id": "dialog.plugins.tabs"})["current_index"]
    if tab_idx != 0:
        raise AssertionError(f"Expected Installed tab active, got index={tab_idx} ({status!r})")
    installed_dir = session.config_dir / "plugins" / entry.plugin_id
    if not installed_dir.is_dir():
        raise AssertionError(f"Missing installed dir: {installed_dir}")
    meta = _read_install_meta(installed_dir)
    if str(meta.get("sha256") or "").lower() != str(v1_scenario["sha256"]).lower():
        raise AssertionError(f"Install metadata sha256 mismatch: {meta!r}")
    if str(meta.get("release_tag") or "") != release_tag:
        raise AssertionError(f"Install metadata release_tag mismatch: {meta!r}")

    _select_installed_plugin(session, entry.plugin_id)
    details = str(
        session.client.get_widget_info({"ui_id": "dialog.plugins.details"}).get("text") or ""
    )
    if "State: loaded" not in details:
        raise AssertionError(
            f"Expected 'State: loaded' in Plugin Manager details for {entry.plugin_id}, "
            f"got {details!r}"
        )
    if "Core error:" in details or "UI error:" in details:
        raise AssertionError(
            f"Unexpected core/UI error in Plugin Manager details for {entry.plugin_id}: {details!r}"
        )
    _assert_loaded_plugin_conformance(
        entry,
        session.client.get_plugin_host_info(),
        check_mcp_extra_servers=False,
    )
    return installed_dir


def _step_disable_restart_enable(
    session: StudioSession,
    entry: PluginManifestEntry,
    *,
    studio_launcher: Callable[..., StudioSession],
    merged_env: dict[str, str],
    check_mcp_extra_servers: bool = False,
) -> StudioSession:
    _open_plugins_dialog(session)
    _select_installed_plugin(session, entry.plugin_id)
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for disable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    _wait_for_status(
        session,
        lambda text: f"Disabled plugin '{entry.plugin_id}'" in text,
        description=f"disable confirmation for {entry.plugin_id}",
    )
    settings_doc = _read_settings_json(session.settings_path)
    disabled_list = [str(pid).strip().lower() for pid in settings_doc.get("disabled_plugins", ())]
    if entry.plugin_id not in disabled_list:
        raise AssertionError(f"Expected {entry.plugin_id!r} in disabled_plugins: {disabled_list}")
    _dismiss_active_modal_if_any(session)

    session = _cold_restart_session(session, studio_launcher=studio_launcher, merged_env=merged_env)
    disabled_info = session.client.get_plugin_host_info()
    disabled_rec = _find_plugin_record(disabled_info, entry.plugin_id)
    if disabled_rec.get("state") != "disabled":
        raise AssertionError(f"Expected {entry.plugin_id!r} disabled, got {disabled_rec!r}")
    loaded_after_disable = [
        str(pid).strip().lower() for pid in disabled_info.get("loaded_plugin_ids", ())
    ]
    if entry.plugin_id in loaded_after_disable:
        raise AssertionError(f"Disabled plugin {entry.plugin_id!r} still in loaded_plugin_ids")
    _assert_unloaded_plugin_cleanup(
        entry,
        disabled_info,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )

    _open_plugins_dialog(session)
    _select_installed_plugin(session, entry.plugin_id)
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for re-enable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    _wait_for_status(
        session,
        lambda text: f"Enabled plugin '{entry.plugin_id}'" in text,
        description=f"re-enable confirmation for {entry.plugin_id}",
    )
    reenabled_rec = _find_plugin_record(session.client.get_plugin_host_info(), entry.plugin_id)
    if reenabled_rec.get("state") != "loaded":
        raise AssertionError(f"Expected {entry.plugin_id!r} loaded, got {reenabled_rec!r}")
    if str(reenabled_rec.get("error") or "") != "":
        raise AssertionError(f"Unexpected error after re-enable: {reenabled_rec.get('error')!r}")
    return session


def _step_rolling_update(
    session: StudioSession,
    entry: PluginManifestEntry,
    pkg: ResolvedPluginPackage,
    config_path: Path,
    work_dir: Path,
    installed_dir: Path,
) -> tuple[ResolvedPluginPackage, str]:
    # Avoid prerelease hyphen suffixes so PluginCatalog accepts the tag with
    # include_prereleases=False while still detecting a rolling same-SemVer update.
    rolling_tag = f"rolling-2-v{pkg.version}"
    rolling_pkg = build_rolling_update_zip(pkg.zip_path, work_dir / "rolling_pkg")
    if rolling_pkg.sha256 == pkg.sha256:
        raise AssertionError("Rolling update package must have a distinct SHA-256 digest")
    rolling_scenario = build_catalog_scenario_from_package(
        entry,
        rolling_pkg,
        work_dir / "catalog_rolling",
        release_tag=rolling_tag,
        corrupt_sha256=False,
    )
    _write_mock_config(config_path, rolling_scenario)

    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.check_updates_btn"},
        description="check updates button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.check_updates_btn"})
    update_status = _wait_for_status(
        session,
        lambda text: "Updates available" in text,
        description="rolling update available status",
    )
    if entry.plugin_id not in update_status:
        raise AssertionError(f"Expected {entry.plugin_id!r} in update status: {update_status!r}")

    _select_installed_plugin(session, entry.plugin_id)
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.update_selected_btn"},
        description="update selected button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.update_selected_btn"})
    updated_status = _wait_for_status(
        session,
        lambda text: "Updated and reloaded" in text and entry.plugin_id in text,
        description=f"rolling update completion for {entry.plugin_id}",
    )
    if f"v{rolling_pkg.version}" not in updated_status:
        raise AssertionError(f"Expected v{rolling_pkg.version} in status: {updated_status!r}")
    meta = _read_install_meta(installed_dir)
    if str(meta.get("sha256") or "").lower() != rolling_pkg.sha256.lower():
        raise AssertionError(f"Updated .install-meta.json sha256 mismatch: {meta!r}")
    if str(meta.get("release_tag") or "") != rolling_tag:
        raise AssertionError(f"Updated .install-meta.json release_tag mismatch: {meta!r}")
    if str(meta.get("version") or "") != rolling_pkg.version:
        raise AssertionError(f"Updated .install-meta.json version mismatch: {meta!r}")
    rolling_marker = installed_dir / "CONFORMANCE_ROLLING_BUILD.txt"
    if not rolling_marker.is_file():
        raise AssertionError(f"Missing rolling update marker file: {rolling_marker}")
    marker_text = rolling_marker.read_text(encoding="utf-8")
    if marker_text != "rolling-2":
        raise AssertionError(
            f"Unexpected rolling update marker text in {rolling_marker}: {marker_text!r}"
        )
    _assert_loaded_plugin_conformance(
        entry,
        session.client.get_plugin_host_info(),
        check_mcp_extra_servers=False,
    )
    return rolling_pkg, rolling_tag


def _step_uninstall(
    session: StudioSession, entry: PluginManifestEntry, installed_dir: Path
) -> None:
    _select_installed_plugin(session, entry.plugin_id)
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.remove_btn"},
        description="uninstall button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
    session.client.wait_for_modal(class_name="QMessageBox")
    session.client.dialog_action("button", button="Yes")
    session.client.wait_for_modal(ui_id="dialog.plugins")
    _wait_for_status(
        session,
        lambda text: f"Uninstalled plugin '{entry.plugin_id}'" in text,
        description=f"uninstall confirmation for {entry.plugin_id}",
    )
    if installed_dir.exists():
        raise AssertionError(f"Plugin directory still present after uninstall: {installed_dir}")
    uninstall_host_info = session.client.get_plugin_host_info()
    loaded_after_remove = [
        str(pid).strip().lower() for pid in uninstall_host_info.get("loaded_plugin_ids", ())
    ]
    if entry.plugin_id in loaded_after_remove:
        raise AssertionError(f"Uninstalled plugin {entry.plugin_id!r} still in loaded_plugin_ids")
    _assert_unloaded_plugin_cleanup(entry, uninstall_host_info, check_mcp_extra_servers=False)


def run_studio_contract_verification(
    zip_path: Path,
    *,
    studio_dir: Path,
    studio_python: Path,
) -> dict[str, Any]:
    """Run ``nulz_studio_sdk.verify_plugin_contract()`` in a toolkit-free subprocess."""
    target_zip = Path(zip_path).resolve()
    if not target_zip.is_file():
        raise AssertionError(f"Plugin archive not found: {target_zip}")
    env = dict(os.environ)
    studio_str = str(Path(studio_dir).resolve())
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{studio_str}{os.pathsep}{existing_py}" if existing_py else studio_str
    proc = subprocess.run(
        [str(studio_python), "-c", _CONTRACT_CHECK_SCRIPT, str(target_zip)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"verify_plugin_contract subprocess failed (rc={proc.returncode}).\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"verify_plugin_contract produced no JSON output; stderr={proc.stderr}")
    report: dict[str, Any] = json.loads(lines[-1])
    errors = report.get("errors", [])
    leaked = [
        err for err in errors if isinstance(err, dict) and err.get("code") == "leaked_registrations"
    ]
    if not (bool(report.get("passed")) and not errors and not leaked):
        raise AssertionError(
            f"Plugin contract verification failed for {target_zip.name}: {report!r}"
        )
    return report


def run_plugin_conformance_suite(
    entry: PluginManifestEntry,
    pkg: ResolvedPluginPackage,
    *,
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    studio_dir: Path | None = None,
    studio_python: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    check_mcp_extra_servers: bool = False,
) -> dict[str, Any]:
    """Execute the full out-of-process Plugin API v1 conformance lifecycle for ``entry``."""
    work_dir = Path(tmp_path).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    contract_report: dict[str, Any] | None = None
    if studio_dir is not None and studio_python is not None and Path(studio_dir).is_dir():
        contract_report = run_studio_contract_verification(
            pkg.zip_path,
            studio_dir=studio_dir,
            studio_python=studio_python,
        )

    config_path = work_dir / "mock_services.json"
    initial_tag = f"v{pkg.version}"
    bad_scenario = build_catalog_scenario_from_package(
        entry,
        pkg,
        work_dir / "catalog_bad",
        release_tag=initial_tag,
        corrupt_sha256=True,
    )
    _write_mock_config(config_path, bad_scenario)
    merged_env = dict(extra_env or {})
    merged_env[_CATALOG_ENV] = str(config_path)

    initial_settings: dict[str, Any] = (
        {"update_channel": "prerelease"} if is_prerelease_version(pkg.version) else {}
    )
    session = studio_launcher(
        demo=True,
        settings_overrides=initial_settings,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env=merged_env,
    )
    _step_reject_corrupt_sha256(session, entry)
    installed_dir = _step_install_and_verify(
        session,
        entry,
        pkg,
        config_path,
        work_dir / "catalog_v1",
        release_tag=initial_tag,
    )
    _dismiss_active_modal_if_any(session)

    session = _cold_restart_session(
        session,
        studio_launcher=studio_launcher,
        merged_env=merged_env,
    )
    host_info = session.client.get_plugin_host_info()
    _assert_loaded_plugin_conformance(
        entry,
        host_info,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )

    session = _step_disable_restart_enable(
        session,
        entry,
        studio_launcher=studio_launcher,
        merged_env=merged_env,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )
    rolling_pkg, rolling_tag = _step_rolling_update(
        session,
        entry,
        pkg,
        config_path,
        work_dir,
        installed_dir,
    )
    _step_uninstall(session, entry, installed_dir)
    _dismiss_active_modal_if_any(session)

    return {
        "plugin_id": entry.plugin_id,
        "version": pkg.version,
        "release_tag": initial_tag,
        "rolling_tag": rolling_tag,
        "sha256": pkg.sha256,
        "rolling_sha256": rolling_pkg.sha256,
        "contract_report": contract_report,
        "host_info": host_info,
    }


__all__ = [
    "run_plugin_conformance_suite",
    "run_studio_contract_verification",
]
