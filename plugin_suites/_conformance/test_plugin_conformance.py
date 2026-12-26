"""Live out-of-process Plugin API v1 conformance test suite."""

from __future__ import annotations

import os
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites._conformance import (
    PluginManifestEntry,
    build_synthetic_conformance_plugin,
    load_plugin_manifest,
    read_plugin_override_id,
    resolve_plugin_package,
    run_plugin_conformance_suite,
)
from plugin_suites._conformance._checks import (
    find_plugin_record,
    open_plugins_dialog,
    select_installed_plugin,
    wait_for_enabled,
    wait_for_status,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_conformance]

_MANIFEST = load_plugin_manifest()
_REGISTERED_ENTRIES = tuple(_MANIFEST.plugins.values())


def _extract_zip_with_opt_in_restart_flags(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            raw = archive.read(info)
            if info.filename == "plugin.toml":
                text = raw.decode("utf-8")
                text = text.replace("default_enabled = true", "default_enabled = false")
                text = text.replace(
                    "requires_restart_on_toggle = false",
                    "requires_restart_on_toggle = true",
                )
                raw = text.encode("utf-8")
            elif info.filename.endswith("/__init__.py"):
                text = raw.decode("utf-8")
                text = text.replace("default_enabled=True", "default_enabled=False")
                text = text.replace(
                    "requires_restart_on_toggle=False",
                    "requires_restart_on_toggle=True",
                )
                raw = text.encode("utf-8")
            target = dest_dir / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)


def test_synthetic_plugin_full_conformance_lifecycle(
    studio_launcher: Callable[..., Any],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    pkg = build_synthetic_conformance_plugin(tmp_path / "synthetic_pkg")
    entry = PluginManifestEntry(
        plugin_id=pkg.plugin_id,
        name="E2E Conformance Reference Plugin",
        github_repo="nulz-org/e2e-conformance-ref",
        asset_prefix="e2e-conformance-ref-",
        asset_suffix=".zip",
        api_version="1.0",
        default_enabled=True,
        requires_restart_on_toggle=False,
        suite_path="plugin_suites/_conformance",
        local_checkout_dirname="",
        build_module="",
        build_pythonpath="",
        expected_capabilities=("logparam_alias", "event_rule"),
        expected_event_rules=(f"{pkg.plugin_id}.events",),
    )

    result = run_plugin_conformance_suite(
        entry,
        pkg,
        studio_launcher=studio_launcher,
        tmp_path=tmp_path / "run",
        studio_dir=None if studio_bin is not None else studio_dir,
        studio_python=None if studio_bin is not None else studio_python,
        check_semver_upgrade=True,
    )
    assert result["plugin_id"] == entry.plugin_id
    assert result["version"] == pkg.version
    assert result["rolling_sha256"] != result["sha256"]
    assert result["semver_version"] == "1.1.0"
    assert result["semver_tag"] == "v1.1.0"
    assert result["semver_sha256"] != result["rolling_sha256"]
    if studio_bin is None:
        assert result["contract_report"] is not None
        assert result["contract_report"]["passed"] is True
    else:
        assert result["contract_report"] is None


def test_synthetic_opt_in_and_restart_on_toggle_conformance(
    studio_launcher: Callable[..., Any],
    tmp_path: Path,
) -> None:
    plugin_id = "e2e.conformance.optin"
    base_pkg = build_synthetic_conformance_plugin(
        tmp_path / "optin_pkg",
        plugin_id=plugin_id,
        version="1.0.0",
        extra_marker="optin",
    )
    plugins_root = tmp_path / "optin_plugins"
    _extract_zip_with_opt_in_restart_flags(base_pkg.zip_path, plugins_root / plugin_id)

    session = studio_launcher(
        demo=True,
        extra_plugin_dirs=(plugins_root,),
    )
    host_info = session.client.get_plugin_host_info()
    rec = find_plugin_record(host_info, plugin_id)
    assert rec["state"] == "disabled"
    assert rec["default_enabled"] is False
    assert plugin_id not in [str(pid).lower() for pid in host_info["loaded_plugin_ids"]]

    open_plugins_dialog(session)
    select_installed_plugin(session, plugin_id)
    details = str(
        session.client.get_widget_info({"ui_id": "dialog.plugins.details"}).get("text") or ""
    )
    assert "Activation: Opt-in (disabled by default)" in details
    assert "Toggle note: Restart recommended after enabling or disabling" in details

    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for opt-in plugin enable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    en_status = wait_for_status(
        session,
        lambda text: f"Enabled plugin '{plugin_id}'" in text,
        description="opt-in plugin enable confirmation",
    )
    assert "Restart recommended" in en_status
    en_rec = find_plugin_record(session.client.get_plugin_host_info(), plugin_id)
    assert en_rec["state"] == "loaded"

    wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.toggle_btn"},
        description="toggle button enabled for opt-in plugin disable",
    )
    session.client.click({"ui_id": "dialog.plugins.toggle_btn"})
    dis_status = wait_for_status(
        session,
        lambda text: f"Disabled plugin '{plugin_id}'" in text,
        description="opt-in plugin disable confirmation",
    )
    assert "Restart recommended" in dis_status
    dis_rec = find_plugin_record(session.client.get_plugin_host_info(), plugin_id)
    assert dis_rec["state"] == "disabled"


@pytest.mark.parametrize(
    "entry",
    _REGISTERED_ENTRIES,
    ids=[entry.plugin_id for entry in _REGISTERED_ENTRIES],
)
def test_registered_plugin_conformance(
    request: pytest.FixtureRequest,
    entry: PluginManifestEntry,
    plugin_id_filter: str | None,
    plugin_zip_override: Path | None,
    plugin_path_override: Path | None,
    vq_repo_dir: Path | None,
    studio_launcher: Callable[..., Any],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if plugin_id_filter is not None and plugin_id_filter.strip().lower() != entry.plugin_id:
        pytest.skip(f"Filtered out by --plugin-id={plugin_id_filter!r}")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    if plugin_id_filter is None and (
        plugin_zip_override is not None or plugin_path_override is not None
    ):
        override_id = read_plugin_override_id(
            plugin_zip=plugin_zip_override,
            plugin_path=plugin_path_override,
        )
        if override_id is not None and override_id != entry.plugin_id:
            msg = (
                f"Override package declares plugin_id={override_id!r}, skipping {entry.plugin_id!r}"
            )
            pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    raw_vq_opt = request.config.getoption("--vq-dir")
    explicit_vq = raw_vq_opt is not None and bool(str(raw_vq_opt).strip())
    checkout_dir: Path | None = None
    if entry.plugin_id == "nulz.vq" and vq_repo_dir is not None:
        checkout_dir = vq_repo_dir
    elif entry.local_checkout_dirname:
        candidate = REPO_ROOT.parent / entry.local_checkout_dirname
        if candidate.is_dir():
            checkout_dir = candidate.resolve()

    pkg = resolve_plugin_package(
        entry,
        tmp_path / "pkg",
        plugin_zip=plugin_zip_override,
        plugin_path=plugin_path_override,
        checkout_dir=checkout_dir,
    )
    if pkg is None:
        explicit_requested = (
            plugin_zip_override is not None
            or plugin_path_override is not None
            or (entry.plugin_id == "nulz.vq" and explicit_vq)
        )
        if explicit_requested or (bool(os.environ.get("CI")) and entry.plugin_id == "nulz.vq"):
            raise AssertionError(
                f"Plugin package for {entry.plugin_id!r} was expected but could not be resolved"
            )
        pytest.skip(f"Plugin package for {entry.plugin_id!r} not available locally")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    is_vq_checkout = entry.plugin_id == "nulz.vq" and checkout_dir is not None
    extra_env = {"NULZ_VQ_REPO_ROOT": str(checkout_dir)} if is_vq_checkout else None

    result = run_plugin_conformance_suite(
        entry,
        pkg,
        studio_launcher=studio_launcher,
        tmp_path=tmp_path / "run",
        studio_dir=None if studio_bin is not None else studio_dir,
        studio_python=None if studio_bin is not None else studio_python,
        extra_env=extra_env,
        check_mcp_extra_servers=is_vq_checkout,
    )
    assert result["plugin_id"] == entry.plugin_id
    assert result["version"] == pkg.version
    assert result["rolling_sha256"] != result["sha256"]
