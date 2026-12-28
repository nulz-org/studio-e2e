"""Plugin API v1.1 entrypoint for ``nulz.e2e.ecu_pack``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk import AxisBindingRule, PluginManifest

from ._can_decoder import ENABLE_CAN_DECODER_ENV, E2EPerfCanDecoder
from ._service_actions import E2EServiceActionProvider
from .providers import (
    E2EDiagnosticsExtension,
    E2ELiveTuningProvider,
    E2ESynthChecksumProvider,
    E2EUdsFlashProvider,
)
from .transports import VirtualCanTransportProvider, VirtualKlineTransportProvider

if TYPE_CHECKING:
    from nulz_studio_sdk import PluginContext

PLUGIN_ID = "nulz.e2e.ecu_pack"
PLUGIN_NAME = "nulz E2E Virtual ECU Pack"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.1"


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


def _extract_target_dtc_catalog(raw: object) -> dict[str, dict[str, str]] | None:
    if not isinstance(raw, Mapping):
        return None
    raw_targets = raw.get("targets")
    if not isinstance(raw_targets, Mapping):
        return None
    parsed: dict[str, dict[str, str]] = {}
    for tid, entries in raw_targets.items():
        if isinstance(entries, Mapping):
            parsed[str(tid)] = {str(code): str(desc) for code, desc in entries.items()}
    return parsed or None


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
            "service_action",
        ),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def __init__(self, *, enable_can_decoder: bool | None = None) -> None:
        self.loaded_data_pack_keys: tuple[str, ...] = ()
        self._enable_can_decoder = enable_can_decoder

    def _should_register_can_decoder(self) -> bool:
        if self._enable_can_decoder is not None:
            return bool(self._enable_can_decoder)
        raw = os.environ.get(ENABLE_CAN_DECODER_ENV, "").strip().lower()
        return raw in {"1", "true", "yes"}

    def register_core(self, ctx: PluginContext) -> None:
        pack = ctx.data_pack()
        target_catalog: dict[str, dict[str, str]] | None = None
        if pack is not None:
            self.loaded_data_pack_keys = pack.asset_keys()
            if pack.has_asset("dtc_catalog"):
                target_catalog = _extract_target_dtc_catalog(pack.read_asset_json("dtc_catalog"))

        ctx.register_transport(VirtualCanTransportProvider())
        ctx.register_transport(VirtualKlineTransportProvider())
        if self._should_register_can_decoder():
            ctx.register_can_decoder(E2EPerfCanDecoder())
        ctx.register_checksum(E2ESynthChecksumProvider())
        ctx.register_diagnostics(E2EDiagnosticsExtension(target_catalog=target_catalog))
        ctx.register_service_action(E2EServiceActionProvider())
        ctx.register_flash(E2EUdsFlashProvider())
        ctx.register_live_tuning(E2ELiveTuningProvider())
        rom_defs_path = Path(__file__).resolve().parent / "fixtures" / "rom-defs.json"
        source_path = Path(ctx.source_path) if ctx.source_path else None
        if (
            source_path is not None
            and source_path.is_file()
            and source_path.suffix.lower() == ".zip"
        ):
            ctx.register_rom_definition_source(source_path)
        elif rom_defs_path.is_file():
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
