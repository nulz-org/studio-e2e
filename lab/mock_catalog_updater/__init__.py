"""Stdlib-only scenario builders for mock PluginCatalogService and UpdateService E2E tests."""

from __future__ import annotations

from .builders import (
    build_catalog_scenario,
    build_dummy_macos_app_bundle,
    build_macos_app_zip_updater_scenario,
    build_sample_plugin_zip,
    build_sha256sums_text,
    build_updater_scenario,
    install_sample_plugin_dir,
    write_mock_services_config,
)

__all__ = [
    "build_catalog_scenario",
    "build_dummy_macos_app_bundle",
    "build_macos_app_zip_updater_scenario",
    "build_sample_plugin_zip",
    "build_sha256sums_text",
    "build_updater_scenario",
    "install_sample_plugin_dir",
    "write_mock_services_config",
]
