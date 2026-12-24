"""Plugin API v1 entrypoint for the nulz E2E UI automation bridge.

This module stays strictly toolkit-free at import time so ``PluginHost.load_core()``
and ``verify_plugin_contract()`` succeed without PySide6 installed.
"""

from __future__ import annotations

from typing import Any

from nulz.plugins.api import PluginManifest

from . import PLUGIN_API_VERSION, PLUGIN_ID, PLUGIN_NAME, PLUGIN_VERSION


class E2EBridgePlugin:
    """External opt-in workbench plugin exposing a loopback JSON-RPC bridge."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description="Out-of-process JSON-RPC UI automation bridge for nulz studio E2E testing.",
        default_enabled=False,
        requires_restart_on_toggle=True,
    )

    def __init__(self) -> None:
        self._controller: Any | None = None

    def register_core(self, ctx: Any) -> None:
        """No-op core hook keeping core plugin loading strictly toolkit-free."""
        del ctx

    def register_ui(self, ctx: Any) -> None:
        """Start the loopback RPC server and delay handshake until window and plugins settle."""
        if self._controller is not None:
            self._controller.stop()
            self._controller = None

        from .rpc_server import BridgeServerController

        window = ctx.window
        controller = BridgeServerController(window)
        self._controller = controller
        controller.start()

        reg_shutdown = getattr(window, "register_shutdown_listener", None)
        if callable(reg_shutdown):
            reg_shutdown(controller.stop)

        add_cleanup = getattr(ctx, "add_cleanup", None)
        if callable(add_cleanup):
            add_cleanup(controller.stop)


def create_plugin() -> E2EBridgePlugin:
    """PluginHost entrypoint factory."""
    return E2EBridgePlugin()
