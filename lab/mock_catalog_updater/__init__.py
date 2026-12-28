"""Stdlib-only scenario builders for mock PluginCatalogService and UpdateService E2E tests."""

from __future__ import annotations

from .builders import (
    build_broken_plugin_zip,
    build_catalog_scenario,
    build_dummy_macos_app_bundle,
    build_incompatible_catalog_entry,
    build_incompatible_catalog_scenario,
    build_invalid_plugin_zip,
    build_long_notes_updater_scenario,
    build_long_release_notes_markdown,
    build_macos_app_zip_updater_scenario,
    build_multi_release_catalog_scenario,
    build_multi_release_updater_scenario,
    build_release_compat_catalog_scenario,
    build_sample_plugin_zip,
    build_sha256sums_text,
    build_updater_scenario,
    install_sample_plugin_dir,
    write_mock_services_config,
)

__all__ = [
    "build_broken_plugin_zip",
    "build_catalog_scenario",
    "build_dummy_macos_app_bundle",
    "build_incompatible_catalog_entry",
    "build_incompatible_catalog_scenario",
    "build_invalid_plugin_zip",
    "build_long_notes_updater_scenario",
    "build_long_release_notes_markdown",
    "build_macos_app_zip_updater_scenario",
    "build_multi_release_catalog_scenario",
    "build_multi_release_updater_scenario",
    "build_release_compat_catalog_scenario",
    "build_sample_plugin_zip",
    "build_sha256sums_text",
    "build_updater_scenario",
    "install_sample_plugin_dir",
    "write_mock_services_config",
]
