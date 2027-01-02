"""Plugin API v1.6 entrypoint for ``nulz.e2e.rom_builder``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk import PluginManifest

from .builder_provider import E2ERomBuilderProvider
from .flash_provider import E2ERomBuilderFlashProvider
from .live_tuning_provider import E2ERomBuilderLiveTuningProvider
from .rom_providers import (
    E2ERomBuilderChecksumProvider,
    E2ERomBuilderImageResolver,
    E2ERomBuilderOverlayProvider,
)

if TYPE_CHECKING:
    from nulz_studio_sdk import PluginContext

PLUGIN_ID = "nulz.e2e.rom_builder"
PLUGIN_NAME = "nulz E2E ROM Builder Pack"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.6"


class E2ERomBuilderPlugin:
    """Toolkit-free SDK 1.6 test plugin for Custom ROM Builder and Flasher E2E suites."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Toolkit-free SDK 1.6 synthetic ROM Builder, Flasher, Checksum, Resolver, "
            "Overlay, and Live Tuning test pack for nulz studio E2E."
        ),
        capabilities=(
            "rom_definition_source",
            "rom_image_resolver",
            "rom_overlay_provider",
            "rom_builder",
            "checksum",
            "flash",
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
        ctx.register_rom_image_resolver(E2ERomBuilderImageResolver())
        ctx.register_rom_overlay_provider(E2ERomBuilderOverlayProvider())
        ctx.register_rom_builder(E2ERomBuilderProvider())
        ctx.register_checksum(E2ERomBuilderChecksumProvider())
        ctx.register_flash(E2ERomBuilderFlashProvider())
        ctx.register_live_tuning(E2ERomBuilderLiveTuningProvider())


def create_plugin() -> E2ERomBuilderPlugin:
    return E2ERomBuilderPlugin()


__all__ = [
    "PLUGIN_API_VERSION",
    "PLUGIN_ID",
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "E2ERomBuilderPlugin",
    "create_plugin",
]
