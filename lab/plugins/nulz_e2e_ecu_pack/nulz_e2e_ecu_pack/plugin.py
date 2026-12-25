"""Plugin API v1.0 entrypoint for ``nulz.e2e.ecu_pack``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from nulz.plugins.api import AxisBindingRule, PluginManifest

from .providers import (
    E2EDiagnosticsExtension,
    E2ELiveTuningProvider,
    E2ESynthChecksumProvider,
    E2EUdsFlashProvider,
)
from .transports import VirtualCanTransportProvider, VirtualKlineTransportProvider

if TYPE_CHECKING:
    from nulz.plugins.host import PluginContext

PLUGIN_ID = "nulz.e2e.ecu_pack"
PLUGIN_NAME = "nulz E2E Virtual ECU Pack"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.0"


def _match_rpm_axis(axis: object, scaling: object = None) -> bool:
    semantics = tuple(str(s).strip().lower() for s in (getattr(axis, "semantics", ()) or ()))
    if "rpm" in semantics:
        return True
    eff = getattr(axis, "scaling", None) or scaling
    units = str(getattr(eff, "units", "") or "").lower()
    return "rpm" in units


def _match_throttle_axis(axis: object, scaling: object = None) -> bool:
    del scaling
    semantics = tuple(str(s).strip().lower() for s in (getattr(axis, "semantics", ()) or ()))
    if "throttle" in semantics:
        return True
    name = str(getattr(axis, "name", "") or "").lower()
    return "throttle" in name


class E2EVirtualEcuPlugin:
    """Toolkit-free external plugin registering VirtualECU test capabilities."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description="Toolkit-free virtual ECU test pack for nulz studio E2E regression suites.",
        capabilities=(
            "transport",
            "checksum",
            "diagnostics",
            "flash",
            "live_tuning",
            "rom_definition_source",
            "axis_binding",
        ),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_transport(VirtualCanTransportProvider())
        ctx.register_transport(VirtualKlineTransportProvider())
        ctx.register_checksum(E2ESynthChecksumProvider())
        ctx.register_diagnostics(E2EDiagnosticsExtension())
        ctx.register_flash(E2EUdsFlashProvider())
        ctx.register_live_tuning(E2ELiveTuningProvider())
        rom_defs_path = Path(__file__).resolve().parent / "fixtures" / "rom-defs.json"
        ctx.register_rom_definition_source(rom_defs_path)
        ctx.register_axis_binding(
            AxisBindingRule(
                rule_id="e2e.axis.rpm",
                channel_key="engine_rpm",
                units_any=("rpm",),
                priority=50,
                match_fn=_match_rpm_axis,
            )
        )
        ctx.register_axis_binding(
            AxisBindingRule(
                rule_id="e2e.axis.throttle",
                channel_key="throttle_pos",
                units_any=("%", "tps"),
                priority=50,
                match_fn=_match_throttle_axis,
            )
        )


def create_plugin() -> E2EVirtualEcuPlugin:
    return E2EVirtualEcuPlugin()
