"""External opt-in Plugin API v1.0 test pack for VirtualECU integration."""

from __future__ import annotations

from .plugin import (
    PLUGIN_API_VERSION,
    PLUGIN_ID,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    E2EVirtualEcuPlugin,
    create_plugin,
)

__all__ = [
    "PLUGIN_API_VERSION",
    "PLUGIN_ID",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "E2EVirtualEcuPlugin",
    "create_plugin",
]
