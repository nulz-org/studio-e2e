"""Live out-of-process Plugin API v1 conformance test suite."""

from __future__ import annotations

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

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_conformance]

_MANIFEST = load_plugin_manifest()
_REGISTERED_ENTRIES = tuple(_MANIFEST.plugins.values())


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
    )
    assert result["plugin_id"] == entry.plugin_id
    assert result["version"] == pkg.version
    assert result["rolling_sha256"] != result["sha256"]
    if studio_bin is None:
        assert result["contract_report"] is not None
        assert result["contract_report"]["passed"] is True
    else:
        assert result["contract_report"] is None


@pytest.mark.parametrize(
    "entry",
    _REGISTERED_ENTRIES,
    ids=[entry.plugin_id for entry in _REGISTERED_ENTRIES],
)
def test_registered_plugin_conformance(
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
