"""Universal plugin conformance manifest, packaging, and lifecycle runner."""

from __future__ import annotations

from plugin_suites._conformance.manifest import (
    DEFAULT_MANIFEST_PATH,
    PluginManifestEntry,
    PluginSuiteManifest,
    load_plugin_manifest,
)
from plugin_suites._conformance.packaging import (
    ResolvedPluginPackage,
    build_catalog_scenario_from_package,
    build_rolling_update_zip,
    build_synthetic_conformance_plugin,
    is_prerelease_version,
    package_plugin_dir_to_zip,
    read_plugin_override_id,
    read_plugin_zip_manifest,
    resolve_plugin_package,
)
from plugin_suites._conformance.runner import (
    run_plugin_conformance_suite,
    run_studio_contract_verification,
)

__all__ = [
    "DEFAULT_MANIFEST_PATH",
    "PluginManifestEntry",
    "PluginSuiteManifest",
    "ResolvedPluginPackage",
    "build_catalog_scenario_from_package",
    "build_rolling_update_zip",
    "build_synthetic_conformance_plugin",
    "is_prerelease_version",
    "load_plugin_manifest",
    "package_plugin_dir_to_zip",
    "read_plugin_override_id",
    "read_plugin_zip_manifest",
    "resolve_plugin_package",
    "run_plugin_conformance_suite",
    "run_studio_contract_verification",
]
