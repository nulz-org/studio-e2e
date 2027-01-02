"""Checksum, image resolver, and overlay providers for ``nulz.e2e.rom_builder``."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    ChecksumDomainStatus,
    ChecksumError,
    ChecksumReport,
    LiveTuningTableMeta,
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
    RomLiveTuningMeta,
)

from .images import (
    CHECKSUM_ADDR,
    CHECKSUM_END,
    CHECKSUM_START,
    LOAD_AXIS_ADDR,
    ROM_ID_ADDR,
    ROM_SIZE,
    ROOMY_ALT_FUEL_ADDR,
    ROOMY_CAN_BASE_ID_ADDR,
    ROOMY_CAN_ENABLED_ADDR,
    ROOMY_ECO_REV_CAP_ADDR,
    ROOMY_LAUNCH_RPM_ADDR,
    ROOMY_LT_POOL_SIZE_ADDR,
    ROOMY_MAP_SLOT_COUNT_ADDR,
    ROOMY_ROM_ID,
    RPM_AXIS_ADDR,
    SUPER_ROM_ID,
    TIGHT_CAN_BASE_ID_ADDR,
    TIGHT_CAN_ENABLED_ADDR,
    TIGHT_MAP_SLOT_COUNT_ADDR,
    TIGHT_ROM_ID,
    V17_CALVAR_ROM_ID,
    V17_FALLBACK_ROM_ID,
    V17_ROM_ID,
    V17_ROM_IDS,
    V17_SUPER_ROM_ID,
    apply_checksum,
    compute_sum16_be,
    parse_patch_header,
    read_rom_id,
    read_stored_checksum,
)
from .live_tuning_provider import LIVE_PROTOCOL

if TYPE_CHECKING:
    from collections.abc import Mapping

CHECKSUM_PROVIDER_ID = "e2e.rb.sum16"
CHECKSUM_LAYOUT_KEY = "e2e_rb_sum16"
RESOLVER_ID = "e2e.rb.resolver"
OVERLAY_PROVIDER_ID = "e2e.rb.overlays"

_FEATURE_LABELS: dict[str, str] = {
    "map_switching": "Map Switching",
    "can_telemetry": "CAN Telemetry",
    "live_tuning": "Live Tuning",
    "launch_control": "Launch Control",
    "eco_mode": "Eco Map Lock",
}

_ROOMY_LAYOUT_XMLIDS: frozenset[str] = frozenset({ROOMY_ROM_ID, *V17_ROM_IDS})


@dataclass(frozen=True)
class E2ERomIdMeta:
    """Toolkit-free ``RomIdMetadataProtocol`` descriptor for synthetic SDK 1.7 ROM variants."""

    xmlid: str
    internal_id_address: int = ROM_ID_ADDR
    internal_id_string: str = ""
    file_size: int = ROM_SIZE
    checksum_module: str = CHECKSUM_LAYOUT_KEY
    ecu_id: str = ""
    case_id: str = ""
    make: str = ""
    model: str = ""
    submodel: str = ""
    trim: str = ""
    family: str = ""
    market: str = ""
    year: str = ""
    engine: str = ""
    transmission: str = ""
    transmission_gears: str = ""
    drivetrain: str = ""
    cruise: str = ""
    memmodel: str = ""
    factory_options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class E2ESyntheticRomDef:
    """Minimal definition wrapper providing rich ``rom_id`` metadata for SDK 1.7 fallback tests."""

    rom_id: E2ERomIdMeta


_V17_FALLBACK_ROM_DEF = E2ESyntheticRomDef(
    rom_id=E2ERomIdMeta(
        xmlid=V17_FALLBACK_ROM_ID,
        internal_id_string=V17_FALLBACK_ROM_ID,
        ecu_id="E2E_V17_FB_ECU",
        case_id="CASE-V17-FB",
        make="Nulz",
        model="Fallback Coupe",
        submodel="GT",
        trim="Sport",
        year="2012",
        market="USDM",
        family="Nulz V6 Platform",
        engine="3.5L DOHC V6",
        transmission="AT",
        transmission_gears="7AT",
        drivetrain="AWD",
        cruise="Standard",
        memmodel="E2E_MCU59",
        factory_options=MappingProxyType({"vdc": True}),
    )
)

_V17_CALVAR_DONOR_ROM_DEF = E2ESyntheticRomDef(
    rom_id=E2ERomIdMeta(
        xmlid=V17_ROM_ID,
        internal_id_string=V17_ROM_ID,
        ecu_id="DONOR_ECU_99",
        case_id="CASE-DONOR-99",
        make="DonorMake",
        model="DonorSedan",
        submodel="DonorSub",
        trim="DonorTrim",
        year="2014",
        market="JDM",
        family="Nulz V6 Base Family",
        engine="3.8L Donor V6",
        transmission="6MT",
        transmission_gears="6MT",
        drivetrain="RWD",
        cruise="Donor Cruise",
        memmodel="E2E_MCU58",
        factory_options=MappingProxyType({"donor_flag": True}),
    )
)


def v17_base_definition_for(rom_id: str) -> E2ESyntheticRomDef | None:
    """Return rich synthetic ``RomIdDef`` metadata wrapper for SDK 1.7 fallback/calvar variants."""
    if rom_id == V17_FALLBACK_ROM_ID:
        return _V17_FALLBACK_ROM_DEF
    if rom_id == V17_CALVAR_ROM_ID:
        return _V17_CALVAR_DONOR_ROM_DEF
    return None


def _rpm_axis() -> dict[str, Any]:
    return {
        "kind": "rom",
        "address": RPM_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 4,
        "name": "Engine RPM",
        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _load_axis() -> dict[str, Any]:
    return {
        "kind": "rom",
        "address": LOAD_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 4,
        "name": "Load",
        "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _build_overlay_tables(
    *,
    rom_id: str,
    features: tuple[str, ...],
) -> tuple[OverlayTableSpec, ...]:
    is_roomy = rom_id in _ROOMY_LAYOUT_XMLIDS
    tables: list[OverlayTableSpec] = []
    if "map_switching" in features:
        slot_addr = ROOMY_MAP_SLOT_COUNT_ADDR if is_roomy else TIGHT_MAP_SLOT_COUNT_ADDR
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:map_switching:slot_count",
                    "name": "Map Switching Slot Count",
                    "category": "Patch: Map Switching",
                    "type": "1D",
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": slot_addr,
                    "scaling": {
                        "units": "slots",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                },
                feature_id="map_switching",
            )
        )
        if is_roomy:
            tables.append(
                OverlayTableSpec.from_dict(
                    {
                        "id": "patch:map_switching:alt_fuel_target",
                        "name": "Map 2 - Fuel Target",
                        "category": "Fuel",
                        "type": "3D",
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "address": ROOMY_ALT_FUEL_ADDR,
                        "scaling": {
                            "units": "AFR",
                            "expression": "x*0.01",
                            "to_raw": "x*100",
                            "format": "0.00",
                            "fine": 0.1,
                            "coarse": 0.5,
                        },
                        "x_axis": _rpm_axis(),
                        "y_axis": _load_axis(),
                    },
                    feature_id="map_switching",
                    compare_base_table_id="fuel_target",
                )
            )
    if "can_telemetry" in features:
        en_addr = ROOMY_CAN_ENABLED_ADDR if is_roomy else TIGHT_CAN_ENABLED_ADDR
        cid_addr = ROOMY_CAN_BASE_ID_ADDR if is_roomy else TIGHT_CAN_BASE_ID_ADDR
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:can_telemetry:enabled",
                    "name": "CAN Telemetry Enable",
                    "category": "Patch: CAN Telemetry",
                    "type": "Switch",
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": en_addr,
                    "states": [
                        {"name": "Disabled", "data": "00"},
                        {"name": "Enabled", "data": "01"},
                    ],
                },
                feature_id="can_telemetry",
            )
        )
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:can_telemetry:base_can_id",
                    "name": "CAN Telemetry Base ID",
                    "category": "Patch: CAN Telemetry",
                    "type": "1D",
                    "storage_type": "uint16",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": cid_addr,
                    "scaling": {"units": "id", "expression": "x", "to_raw": "x", "format": "0"},
                },
                feature_id="can_telemetry",
            )
        )
    if "live_tuning" in features and is_roomy:
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:live_tuning:pool_size",
                    "name": "Live Tuning Pool Size",
                    "category": "Patch: Live Tuning",
                    "type": "1D",
                    "storage_type": "uint16",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": ROOMY_LT_POOL_SIZE_ADDR,
                    "scaling": {"units": "B", "expression": "x", "to_raw": "x", "format": "0"},
                },
                feature_id="live_tuning",
            )
        )
    if "launch_control" in features and is_roomy:
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:launch_control:launch_rpm",
                    "name": "Launch Control RPM",
                    "category": "Patch: Launch Control",
                    "type": "1D",
                    "storage_type": "uint16",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": ROOMY_LAUNCH_RPM_ADDR,
                    "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                },
                feature_id="launch_control",
            )
        )
    if "eco_mode" in features and is_roomy:
        tables.append(
            OverlayTableSpec.from_dict(
                {
                    "id": "patch:eco_mode:rev_cap",
                    "name": "Eco Map Rev Cap",
                    "category": "Patch: Eco Mode",
                    "type": "1D",
                    "storage_type": "uint16",
                    "endian": "big",
                    "size_x": 1,
                    "size_y": 1,
                    "address": ROOMY_ECO_REV_CAP_ADDR,
                    "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                },
                feature_id="eco_mode",
            )
        )
    return tuple(tables)


def verify_rb_checksum(image: bytes | bytearray) -> ChecksumReport:
    """Verify SUM16 checksum at ``0x2000`` over ``[0x2002..0x10000)``."""
    if len(image) != ROM_SIZE:
        raise ChecksumError(f"expected {ROM_SIZE}-byte ROM image, got {len(image)}")
    stored = read_stored_checksum(image)
    calc = compute_sum16_be(image, CHECKSUM_START, CHECKSUM_END)
    return ChecksumReport(
        layout_key=CHECKSUM_LAYOUT_KEY,
        domains=(
            ChecksumDomainStatus(
                key="main_sum16",
                kind="sum16",
                field=CHECKSUM_ADDR,
                stored=stored,
                calculated=calc,
            ),
        ),
        provider_id=CHECKSUM_PROVIDER_ID,
    )


class E2ERomBuilderChecksumProvider:
    """Toolkit-free SUM16 checksum provider for 64 KiB synthetic ROM Builder images."""

    provider_id: str = CHECKSUM_PROVIDER_ID
    display_name: str = "E2E ROM Builder Sum16 Checksum"
    aliases: tuple[str, ...] = (CHECKSUM_LAYOUT_KEY,)

    def can_handle(self, definition: Any) -> bool:  # noqa: ANN401
        rom_id = getattr(definition, "rom_id", None)
        module = str(getattr(rom_id, "checksum_module", "") or "").strip().lower()
        xmlid = str(getattr(rom_id, "xmlid", "") or "").strip().upper()
        return module == CHECKSUM_LAYOUT_KEY or xmlid in {ROOMY_ROM_ID, TIGHT_ROM_ID, *V17_ROM_IDS}

    def verify(self, image: bytes | bytearray, definition: Any) -> ChecksumReport:  # noqa: ANN401
        del definition
        return verify_rb_checksum(image)

    def recalculate(self, image: bytes | bytearray, definition: Any) -> bytes:  # noqa: ANN401
        del definition
        if len(image) != ROM_SIZE:
            raise ChecksumError(f"expected {ROM_SIZE}-byte ROM image, got {len(image)}")
        return apply_checksum(bytearray(image))


def _resolve_v17_image(rom_id: str, image: bytes) -> RomImageResolution:
    if rom_id == V17_SUPER_ROM_ID:
        return RomImageResolution(
            match_kind="superseded",
            code_layout_id="e2e_rb_v17_super",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            base_xmlid=V17_ROM_ID,
            warnings=("Superseded factory image E2E_RB_V17_SUPER",),
        )
    if rom_id == V17_CALVAR_ROM_ID:
        header = parse_patch_header(image)
        is_patched = header is not None and header.feature_mask != 0
        return RomImageResolution(
            match_kind="patched" if is_patched else "calibration_variant",
            code_layout_id="e2e_rb_v17_calvar_patched" if is_patched else "e2e_rb_v17_calvar",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            base_xmlid=V17_ROM_ID,
        )
    header = parse_patch_header(image)
    prefix = "e2e_rb_v17" if rom_id == V17_ROM_ID else "e2e_rb_v17_fallback"
    is_patched = header is not None and header.feature_mask != 0
    return RomImageResolution(
        match_kind="patched" if is_patched else "known_stock",
        code_layout_id=f"{prefix}_patched" if is_patched else f"{prefix}_stock",
        checksum_layout_id=CHECKSUM_LAYOUT_KEY,
        base_xmlid=rom_id,
    )


class E2ERomBuilderImageResolver:
    """Resolves synthetic 64 KiB ROM Builder images into match kinds and layouts."""

    resolver_id: str = RESOLVER_ID
    display_name: str = "E2E ROM Builder Image Resolver"
    priority: int = 50

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,  # noqa: ANN401
        pack: Any = None,  # noqa: ANN401
    ) -> RomImageResolution | None:
        del base_definition, pack
        if len(image) != ROM_SIZE:
            return None
        rom_id = read_rom_id(image)
        if rom_id == SUPER_ROM_ID:
            return RomImageResolution(
                match_kind="superseded",
                code_layout_id="e2e_rb_super",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=ROOMY_ROM_ID,
                warnings=("Superseded factory image E2E_RB_SUPER",),
            )
        if rom_id in V17_ROM_IDS:
            return _resolve_v17_image(rom_id, image)
        if rom_id not in {ROOMY_ROM_ID, TIGHT_ROM_ID}:
            return None
        header = parse_patch_header(image)
        prefix = "e2e_rb_roomy" if rom_id == ROOMY_ROM_ID else "e2e_rb_tight"
        is_patched = header is not None and header.feature_mask != 0
        return RomImageResolution(
            match_kind="patched" if is_patched else "known_stock",
            code_layout_id=f"{prefix}_patched" if is_patched else f"{prefix}_stock",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            base_xmlid=rom_id,
        )


class E2ERomBuilderOverlayProvider:
    """Attaches overlay tables, detected features, and live-tuning metadata to patched ROMs."""

    provider_id: str = OVERLAY_PROVIDER_ID
    display_name: str = "E2E ROM Builder Overlay Provider"
    priority: int = 50

    def resolve_overlay(
        self,
        image: bytes,
        base_definition: Any,  # noqa: ANN401
        /,
    ) -> RomDefinitionOverlay | None:
        if len(image) != ROM_SIZE:
            return None
        rom_id_obj = getattr(base_definition, "rom_id", None)
        xmlid = str(getattr(rom_id_obj, "xmlid", "") or "").strip().upper()
        if xmlid not in {TIGHT_ROM_ID, *_ROOMY_LAYOUT_XMLIDS}:
            return None
        header = parse_patch_header(image)
        if header is None or header.feature_mask == 0:
            return None
        features = header.enabled_features
        detected = tuple(
            RomFeatureInfo(
                id=fid,
                label=_FEATURE_LABELS.get(fid, fid),
                source=OVERLAY_PROVIDER_ID,
            )
            for fid in features
        )
        added_tables = _build_overlay_tables(rom_id=xmlid, features=features)
        has_lt = xmlid in _ROOMY_LAYOUT_XMLIDS and "live_tuning" in features
        live_meta = (
            RomLiveTuningMeta(
                protocol=LIVE_PROTOCOL,
                allowed_windows=((0x2100, 0x2200),),
                capabilities=frozenset({"ram_patch"}),
            )
            if has_lt
            else None
        )
        table_live = (
            {
                "fuel_target": LiveTuningTableMeta(live_tunable=True, mode="ram_patch"),
                "rev_limit": LiveTuningTableMeta(live_tunable=True, mode="ram_patch"),
            }
            if has_lt
            else {}
        )
        return RomDefinitionOverlay(
            detected_features=detected,
            added_tables=added_tables,
            live_tuning=live_meta,
            table_live_tuning=table_live,
        )


__all__ = [
    "CHECKSUM_LAYOUT_KEY",
    "CHECKSUM_PROVIDER_ID",
    "OVERLAY_PROVIDER_ID",
    "RESOLVER_ID",
    "E2ERomBuilderChecksumProvider",
    "E2ERomBuilderImageResolver",
    "E2ERomBuilderOverlayProvider",
    "E2ERomIdMeta",
    "E2ESyntheticRomDef",
    "v17_base_definition_for",
    "verify_rb_checksum",
]
