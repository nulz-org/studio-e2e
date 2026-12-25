"""Toolkit-free external plugin injecting file-backed mock catalog and update services."""

from __future__ import annotations

from .plugin import (
    CONFIG_ENV_VAR,
    PLUGIN_API_VERSION,
    PLUGIN_ID,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    E2EServicesMockPlugin,
    create_plugin,
)

__all__ = [
    "CONFIG_ENV_VAR",
    "PLUGIN_API_VERSION",
    "PLUGIN_ID",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "E2EServicesMockPlugin",
    "create_plugin",
]
