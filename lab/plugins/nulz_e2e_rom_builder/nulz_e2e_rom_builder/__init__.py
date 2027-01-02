"""Synthetic SDK 1.6 ROM Builder, Flasher, Overlay, and Live Tuning lab plugin package."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .images import (
    CAL_REGION_END,
    CAL_REGION_START,
    CODE_REGION_END,
    CODE_REGION_START,
    ROM_SIZE,
    ROOMY_ROM_ID,
    SUPER_ROM_ID,
    TIGHT_ROM_ID,
    UNSUPPORTED_ROM_ID,
    PatchHeader,
    build_roomy_stock_rom,
    build_superseded_source_rom,
    build_tight_stock_rom,
    build_unsupported_rom,
    compute_sum16_be,
    parse_patch_header,
    read_rom_id,
)

if TYPE_CHECKING:
    from .plugin import E2ERomBuilderPlugin, create_plugin


def __getattr__(name: str) -> Any:  # noqa: ANN401
    if name in {"E2ERomBuilderPlugin", "create_plugin"}:
        from . import plugin  # noqa: PLC0415

        return getattr(plugin, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CAL_REGION_END",
    "CAL_REGION_START",
    "CODE_REGION_END",
    "CODE_REGION_START",
    "ROM_SIZE",
    "ROOMY_ROM_ID",
    "SUPER_ROM_ID",
    "TIGHT_ROM_ID",
    "UNSUPPORTED_ROM_ID",
    "E2ERomBuilderPlugin",
    "PatchHeader",
    "build_roomy_stock_rom",
    "build_superseded_source_rom",
    "build_tight_stock_rom",
    "build_unsupported_rom",
    "compute_sum16_be",
    "create_plugin",
    "parse_patch_header",
    "read_rom_id",
]
