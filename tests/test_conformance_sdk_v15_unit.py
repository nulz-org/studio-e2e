"""Standalone unit tests for SDK 1.5 conformance manifest and registry checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from plugin_suites._conformance._checks import (
    assert_loaded_plugin_conformance,
    assert_unloaded_plugin_cleanup,
    registry_checks,
)
from plugin_suites._conformance.manifest import load_plugin_manifest

if TYPE_CHECKING:
    from pathlib import Path


def _write_sdk_v15_manifest(path: Path) -> Path:
    path.write_text(
        """schema_version = 1

[plugins."e2e.sample.overlay"]
plugin_id = "e2e.sample.overlay"
name = "Sample Overlay Plugin"
github_repo = "nulz-org/sample-overlay"
asset_prefix = "sample-overlay-"
asset_suffix = ".zip"
api_version = "1.5"
default_enabled = false
requires_restart_on_toggle = false
suite_path = "plugin_suites/sample"
local_checkout_dirname = "sample"
build_module = ""
build_pythonpath = ""
expected_capabilities = ["rom_image_resolver", "rom_overlay_provider"]
expected_rom_image_resolvers = ["sample.resolver"]
expected_rom_overlay_providers = ["sample.overlay"]
""",
        encoding="utf-8",
    )
    return path


def test_conformance_manifest_and_checks_support_sdk_v15_rom_registries(tmp_path: Path) -> None:
    manifest = load_plugin_manifest(_write_sdk_v15_manifest(tmp_path / "manifest.toml"))
    entry = manifest.get("e2e.sample.overlay")
    assert entry.api_version == "1.5"
    assert entry.expected_rom_image_resolvers == ("sample.resolver",)
    assert entry.expected_rom_overlay_providers == ("sample.overlay",)

    checks_map = dict(registry_checks(entry))
    assert checks_map["rom_image_resolvers"] == ("sample.resolver",)
    assert checks_map["rom_overlay_providers"] == ("sample.overlay",)

    loaded_host_info = {
        "loaded_plugin_ids": ["e2e.sample.overlay"],
        "plugins": [
            {
                "plugin_id": "e2e.sample.overlay",
                "api_version": "1.5",
                "state": "loaded",
                "ui_loaded": True,
                "error": "",
                "ui_error": "",
                "owned_capabilities": ["rom_image_resolver", "rom_overlay_provider"],
            }
        ],
        "registries": {
            "rom_image_resolvers": ["sample.resolver"],
            "rom_overlay_providers": ["sample.overlay"],
        },
    }
    rec = assert_loaded_plugin_conformance(
        entry,
        loaded_host_info,
        check_mcp_extra_servers=False,
    )
    assert rec["plugin_id"] == "e2e.sample.overlay"

    mismatched_api_info = {
        **loaded_host_info,
        "plugins": [{**loaded_host_info["plugins"][0], "api_version": "1.3"}],
    }
    with pytest.raises(AssertionError, match="api_version='1.5', got '1.3'"):
        assert_loaded_plugin_conformance(
            entry,
            mismatched_api_info,
            check_mcp_extra_servers=False,
        )

    with pytest.raises(AssertionError, match="Stale registries.rom_image_resolvers"):
        assert_unloaded_plugin_cleanup(entry, loaded_host_info)

    clean_host_info = {
        "loaded_plugin_ids": [],
        "plugins": [],
        "registries": {
            "rom_image_resolvers": [],
            "rom_overlay_providers": [],
        },
    }
    assert_unloaded_plugin_cleanup(entry, clean_host_info)
