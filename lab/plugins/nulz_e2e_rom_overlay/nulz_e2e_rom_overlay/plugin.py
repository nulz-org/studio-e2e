"""Plugin API v1.5 entrypoint for ``nulz.e2e.rom_overlay``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk import PluginManifest

from .providers import (
    E2EOverlayLiveTuningProvider,
    E2ERomImageResolver,
    E2ERomOverlayProvider,
)

if TYPE_CHECKING:
    from nulz_studio_sdk import PluginContext

PLUGIN_ID = "nulz.e2e.rom_overlay"
PLUGIN_NAME = "nulz E2E ROM Overlay Pack"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.5"


class E2ERomOverlayPlugin:
    """Toolkit-free external SDK 1.5 plugin for ROM image resolution and overlay testing."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Toolkit-free SDK 1.5 ROM image resolver and additive overlay test pack "
            "for nulz studio E2E."
        ),
        capabilities=(
            "rom_definition_source",
            "rom_image_resolver",
            "rom_overlay_provider",
            "live_tuning",
        ),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: PluginContext) -> None:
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
        ctx.register_rom_image_resolver(E2ERomImageResolver())
        ctx.register_rom_overlay_provider(E2ERomOverlayProvider())
        ctx.register_live_tuning(E2EOverlayLiveTuningProvider())


def create_plugin() -> E2ERomOverlayPlugin:
    return E2ERomOverlayPlugin()
