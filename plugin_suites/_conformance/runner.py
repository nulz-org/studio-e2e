"""Universal out-of-process Plugin API v1 conformance verification runner."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lab.mock_catalog_updater import write_mock_services_config
from plugin_suites._conformance._checks import (
    CATALOG_ENV,
    LAB_PLUGINS_DIR,
    MOCK_PLUGIN_ID,
    assert_loaded_plugin_conformance,
    assert_unloaded_plugin_cleanup,
    bump_minor_semver,
    cold_restart_session,
    dismiss_active_modal_if_any,
    find_plugin_record,
    open_plugins_dialog,
    read_install_meta,
    read_settings_json,
    select_catalog_plugin,
    select_installed_plugin,
    wait_for_enabled,
    wait_for_status,
)
from plugin_suites._conformance.packaging import (
    ResolvedPluginPackage,
    build_catalog_scenario_from_package,
    build_rolling_update_zip,
    is_prerelease_version,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from harness.app_launcher import StudioSession
    from plugin_suites._conformance.manifest import PluginManifestEntry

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


def _write_mock_config(config_path: Path, scenario: dict[str, Any]) -> None:
    write_mock_services_config(config_path, catalog=scenario)


def _step_reject_corrupt_sha256(session: StudioSession, entry: PluginManifestEntry) -> None:
    open_plugins_dialog(session)
    select_catalog_plugin(session, entry.plugin_id)
    session.client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
    status = wait_for_status(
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
    check_mcp_extra_servers: bool = False,
) -> Path:
    v1_scenario = build_catalog_scenario_from_package(
        entry,
        pkg,
        scenario_dir,
        release_tag=release_tag,
        corrupt_sha256=False,
    )
    _write_mock_config(config_path, v1_scenario)
    select_catalog_plugin(session, entry.plugin_id)
    session.client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
    status = wait_for_status(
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
    meta = read_install_meta(installed_dir)
    if str(meta.get("sha256") or "").lower() != str(v1_scenario["sha256"]).lower():
        raise AssertionError(f"Install metadata sha256 mismatch: {meta!r}")
    if str(meta.get("release_tag") or "") != release_tag:
        raise AssertionError(f"Install metadata release_tag mismatch: {meta!r}")

    select_installed_plugin(session, entry.plugin_id)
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
    # Studio's _reload_plugins_live() does not call reload_plugin_servers(), so
    # mcp_extra_servers is verified after cold restarts (install, update, uninstall).
    assert_loaded_plugin_conformance(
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
    open_plugins_dialog(session)
    select_installed_plugin(session, entry.plugin_id)
    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for disable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    wait_for_status(
        session,
        lambda text: f"Disabled plugin '{entry.plugin_id}'" in text,
        description=f"disable confirmation for {entry.plugin_id}",
    )
    settings_doc = read_settings_json(session.settings_path)
    disabled_list = [str(pid).strip().lower() for pid in settings_doc.get("disabled_plugins", ())]
    if entry.plugin_id not in disabled_list:
        raise AssertionError(f"Expected {entry.plugin_id!r} in disabled_plugins: {disabled_list}")
    dismiss_active_modal_if_any(session)

    session = cold_restart_session(session, studio_launcher=studio_launcher, merged_env=merged_env)
    disabled_info = session.client.get_plugin_host_info()
    disabled_rec = find_plugin_record(disabled_info, entry.plugin_id)
    if disabled_rec.get("state") != "disabled":
        raise AssertionError(f"Expected {entry.plugin_id!r} disabled, got {disabled_rec!r}")
    loaded_after_disable = [
        str(pid).strip().lower() for pid in disabled_info.get("loaded_plugin_ids", ())
    ]
    if entry.plugin_id in loaded_after_disable:
        raise AssertionError(f"Disabled plugin {entry.plugin_id!r} still in loaded_plugin_ids")
    assert_unloaded_plugin_cleanup(
        entry,
        disabled_info,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )

    open_plugins_dialog(session)
    select_installed_plugin(session, entry.plugin_id)
    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for re-enable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    wait_for_status(
        session,
        lambda text: f"Enabled plugin '{entry.plugin_id}'" in text,
        description=f"re-enable confirmation for {entry.plugin_id}",
    )
    assert_loaded_plugin_conformance(
        entry,
        session.client.get_plugin_host_info(),
        check_mcp_extra_servers=False,
    )
    return session


def _apply_catalog_update(
    session: StudioSession,
    entry: PluginManifestEntry,
    updated_pkg: ResolvedPluginPackage,
    config_path: Path,
    scenario_dir: Path,
    installed_dir: Path,
    *,
    release_tag: str,
    marker_name: str,
    marker_text: str,
    check_mcp_extra_servers: bool,
) -> None:
    scenario = build_catalog_scenario_from_package(
        entry,
        updated_pkg,
        scenario_dir,
        release_tag=release_tag,
        corrupt_sha256=False,
    )
    _write_mock_config(config_path, scenario)

    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.check_updates_btn"},
        description="check updates button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.check_updates_btn"})
    update_status = wait_for_status(
        session,
        lambda text: "Updates available" in text,
        description=f"update available status for {release_tag}",
    )
    if entry.plugin_id not in update_status:
        raise AssertionError(f"Expected {entry.plugin_id!r} in update status: {update_status!r}")

    select_installed_plugin(session, entry.plugin_id)
    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.update_selected_btn"},
        description="update selected button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.update_selected_btn"})
    updated_status = wait_for_status(
        session,
        lambda text: "Updated and reloaded" in text and entry.plugin_id in text,
        description=f"update completion for {entry.plugin_id} ({release_tag})",
    )
    if f"v{updated_pkg.version}" not in updated_status:
        raise AssertionError(f"Expected v{updated_pkg.version} in status: {updated_status!r}")
    meta = read_install_meta(installed_dir)
    if str(meta.get("sha256") or "").lower() != updated_pkg.sha256.lower():
        raise AssertionError(f"Updated .install-meta.json sha256 mismatch: {meta!r}")
    if str(meta.get("release_tag") or "") != release_tag:
        raise AssertionError(f"Updated .install-meta.json release_tag mismatch: {meta!r}")
    if str(meta.get("version") or "") != updated_pkg.version:
        raise AssertionError(f"Updated .install-meta.json version mismatch: {meta!r}")
    marker_path = installed_dir / marker_name
    if not marker_path.is_file():
        raise AssertionError(f"Missing update marker file: {marker_path}")
    actual_marker = marker_path.read_text(encoding="utf-8")
    if actual_marker != marker_text:
        raise AssertionError(f"Unexpected update marker text in {marker_path}: {actual_marker!r}")
    assert_loaded_plugin_conformance(
        entry,
        session.client.get_plugin_host_info(),
        check_mcp_extra_servers=check_mcp_extra_servers,
    )


def _step_rolling_update(
    session: StudioSession,
    entry: PluginManifestEntry,
    pkg: ResolvedPluginPackage,
    config_path: Path,
    work_dir: Path,
    installed_dir: Path,
    *,
    check_mcp_extra_servers: bool = False,
) -> tuple[ResolvedPluginPackage, str]:
    # Avoid prerelease hyphen suffixes so PluginCatalog accepts the tag with
    # include_prereleases=False while still detecting a rolling same-SemVer update.
    rolling_tag = f"rolling-2-v{pkg.version}"
    rolling_pkg = build_rolling_update_zip(pkg.zip_path, work_dir / "rolling_pkg")
    if rolling_pkg.sha256 == pkg.sha256:
        raise AssertionError("Rolling update package must have a distinct SHA-256 digest")
    _apply_catalog_update(
        session,
        entry,
        rolling_pkg,
        config_path,
        work_dir / "catalog_rolling",
        installed_dir,
        release_tag=rolling_tag,
        marker_name="CONFORMANCE_ROLLING_BUILD.txt",
        marker_text="rolling-2",
        check_mcp_extra_servers=check_mcp_extra_servers,
    )
    return rolling_pkg, rolling_tag


def _step_semver_upgrade(
    session: StudioSession,
    entry: PluginManifestEntry,
    base_pkg: ResolvedPluginPackage,
    config_path: Path,
    work_dir: Path,
    installed_dir: Path,
    *,
    check_mcp_extra_servers: bool = False,
) -> tuple[ResolvedPluginPackage, str]:
    next_version = bump_minor_semver(base_pkg.version)
    semver_tag = f"v{next_version}"
    semver_pkg = build_rolling_update_zip(
        base_pkg.zip_path,
        work_dir / "semver_pkg",
        marker_name="CONFORMANCE_SEMVER_BUILD.txt",
        marker_text="semver-2",
        new_version=next_version,
    )
    if semver_pkg.sha256 == base_pkg.sha256:
        raise AssertionError("SemVer upgrade package must have a distinct SHA-256 digest")
    _apply_catalog_update(
        session,
        entry,
        semver_pkg,
        config_path,
        work_dir / "catalog_semver",
        installed_dir,
        release_tag=semver_tag,
        marker_name="CONFORMANCE_SEMVER_BUILD.txt",
        marker_text="semver-2",
        check_mcp_extra_servers=check_mcp_extra_servers,
    )
    return semver_pkg, semver_tag


def _step_uninstall(
    session: StudioSession,
    entry: PluginManifestEntry,
    installed_dir: Path,
    *,
    check_mcp_extra_servers: bool = False,
) -> None:
    select_installed_plugin(session, entry.plugin_id)
    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.remove_btn"},
        description="uninstall button enabled",
    )
    session.client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
    session.client.wait_for_modal(class_name="QMessageBox")
    session.client.dialog_action("button", button="Yes")
    session.client.wait_for_modal(ui_id="dialog.plugins")
    wait_for_status(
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
    assert_unloaded_plugin_cleanup(
        entry,
        uninstall_host_info,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )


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
    check_semver_upgrade: bool = False,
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
    merged_env[CATALOG_ENV] = str(config_path)

    initial_settings: dict[str, Any] = (
        {"update_channel": "prerelease"} if is_prerelease_version(pkg.version) else {}
    )
    session = studio_launcher(
        demo=True,
        settings_overrides=initial_settings,
        extra_plugin_dirs=(LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(MOCK_PLUGIN_ID,),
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
        check_mcp_extra_servers=check_mcp_extra_servers,
    )
    dismiss_active_modal_if_any(session)

    session = cold_restart_session(
        session,
        studio_launcher=studio_launcher,
        merged_env=merged_env,
    )
    host_info = session.client.get_plugin_host_info()
    assert_loaded_plugin_conformance(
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
        check_mcp_extra_servers=False,
    )
    semver_version: str | None = None
    semver_tag: str | None = None
    semver_sha256: str | None = None
    if check_semver_upgrade:
        semver_pkg, semver_tag = _step_semver_upgrade(
            session,
            entry,
            rolling_pkg,
            config_path,
            work_dir,
            installed_dir,
            check_mcp_extra_servers=False,
        )
        semver_version = semver_pkg.version
        semver_sha256 = semver_pkg.sha256

    if check_mcp_extra_servers:
        dismiss_active_modal_if_any(session)
        session = cold_restart_session(
            session,
            studio_launcher=studio_launcher,
            merged_env=merged_env,
        )
        assert_loaded_plugin_conformance(
            entry,
            session.client.get_plugin_host_info(),
            check_mcp_extra_servers=True,
        )
        open_plugins_dialog(session)

    _step_uninstall(
        session,
        entry,
        installed_dir,
        check_mcp_extra_servers=False,
    )
    dismiss_active_modal_if_any(session)

    session = cold_restart_session(
        session,
        studio_launcher=studio_launcher,
        merged_env=merged_env,
    )
    post_uninstall_info = session.client.get_plugin_host_info()
    loaded_after_restart = [
        str(pid).strip().lower() for pid in post_uninstall_info.get("loaded_plugin_ids", ())
    ]
    if entry.plugin_id in loaded_after_restart:
        raise AssertionError(
            f"Uninstalled plugin {entry.plugin_id!r} reloaded after cold restart: "
            f"{loaded_after_restart}"
        )
    assert_unloaded_plugin_cleanup(
        entry,
        post_uninstall_info,
        check_mcp_extra_servers=check_mcp_extra_servers,
    )

    return {
        "plugin_id": entry.plugin_id,
        "version": pkg.version,
        "release_tag": initial_tag,
        "rolling_tag": rolling_tag,
        "sha256": pkg.sha256,
        "rolling_sha256": rolling_pkg.sha256,
        "semver_version": semver_version,
        "semver_tag": semver_tag,
        "semver_sha256": semver_sha256,
        "contract_report": contract_report,
        "host_info": host_info,
    }


__all__ = [
    "run_plugin_conformance_suite",
    "run_studio_contract_verification",
]
