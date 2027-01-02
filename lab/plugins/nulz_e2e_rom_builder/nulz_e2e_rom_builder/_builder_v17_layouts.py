"""SDK 1.7 layout descriptors, metadata, Auto/hex/advanced options, and budget planners."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    FlashWriteConstraints,
    MemoryAllocationSpan,
    MemoryWindowSpec,
    ResourceBudgetSummary,
    RomBuilderDiagnostic,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
    RomBuilderInspection,
    RomFactoryConfigFlag,
    RomImageResolution,
    RomSupersession,
    RomVehicleMetadata,
)

from ._builder_layouts import largest_free_gap
from .images import (
    CAL_REGION_START,
    DEFAULT_BASE_CAN_ID,
    ROM_SIZE,
    V17_CALVAR_ROM_ID,
    V17_FALLBACK_ROM_ID,
    V17_ROM_ID,
    V17_STOCK_SHA256,
    V17_SUPER_ROM_ID,
    read_rom_id,
    sha256_hex,
)
from .rom_providers import CHECKSUM_LAYOUT_KEY, v17_base_definition_for

if TYPE_CHECKING:
    from collections.abc import Mapping

V17_LT_POOL_MIN = 256
V17_LT_POOL_MAX = 4096
V17_LT_POOL_STEP = 64
V17_LT_FIXED_RAM = 128
V17_CAN_TELEMETRY_RAM = 512
V17_RAM_TOTAL = V17_LT_FIXED_RAM + V17_LT_POOL_MAX  # 4,224 B -> 4,096 B solo, 3,584 B with CAN

V17_FLASH_LIVE_TUNING = 2048
V17_FLASH_CAN_TELEMETRY = 3072
V17_FLASH_BIG_OVERFLOW = 24576
V17_DEFAULT_TX_RATE_HZ = 50
V17_HIGH_TX_RATE_WARN_HZ = 150

V17_FLASH_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="v17_code_upper",
        start=0x8000,
        end=0xB000,
        label="Code Upper",
        space="flash",
        in_cal_region=False,
        audited=True,
    ),
    MemoryWindowSpec(
        window_id="v17_code_tail",
        start=0xC000,
        end=0xE000,
        label="Code Tail",
        space="flash",
        in_cal_region=False,
        audited=True,
    ),
)

V17_RAM_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="v17_ram_main",
        start=0xFFFF1000,
        end=0xFFFF1000 + V17_RAM_TOTAL,
        label="RAM Main",
        space="ram",
        in_cal_region=False,
        audited=True,
    ),
)

V17_VEHICLE_METADATA = RomVehicleMetadata(
    make="Nulz",
    model="Apex 370GT",
    submodel="Sport",
    trim="Touring",
    year="2011-2013",
    market="JDM",
    family="Nulz V6 Platform",
    engine="3.7L DOHC V6",
    transmission="7AT",
    drivetrain="4WD",
    mcu="E2E_MCU59",
    case_id="CASE-V17-01",
    ecu_id="ECU-V17-01",
)

V17_FACTORY_CONFIG_FLAGS: tuple[RomFactoryConfigFlag, ...] = (
    RomFactoryConfigFlag(
        key="vdc",
        label="VDC",
        value="Enabled",
        enabled=True,
        address=0x8A77,
        raw_value=0x8C,
    ),
    RomFactoryConfigFlag(
        key="knock_sensor",
        label="Knock Sensor",
        value="Dual-bank",
        address=0x8A7C,
        raw_value=0x08,
    ),
    RomFactoryConfigFlag(
        key="cruise",
        label="Cruise Control",
        value="Adaptive Radar",
        enabled=True,
        summary="Adaptive Cruise",
        address=0x8A62,
        raw_value=0x03,
    ),
    RomFactoryConfigFlag(
        key="transmission",
        label="Transmission",
        value="AT",
        summary="AT",
        address=0x8A7F,
        raw_value=0x14,
    ),
    RomFactoryConfigFlag(
        key="drivetrain",
        label="Drivetrain",
        value="4WD",
        summary="4WD",
        address=0x8A78,
        raw_value=0x04,
    ),
    RomFactoryConfigFlag(
        key="engine",
        label="Engine",
        value="3.7L DOHC V6",
        summary="3.7L DOHC V6",
        address=0x8A70,
        raw_value=0x37,
    ),
)

V17_SUPER_SOURCE_VEHICLE = RomVehicleMetadata(
    make="Nulz",
    model="Apex 350GT",
    trim="Base",
    year="2010",
    market="JDM",
    engine="3.5L DOHC V6",
    transmission="5AT",
    drivetrain="RWD",
    mcu="E2E_MCU59",
)

V17_SUPER_SOURCE_FLAGS: tuple[RomFactoryConfigFlag, ...] = (
    RomFactoryConfigFlag(
        key="transmission",
        label="Transmission",
        value="AT",
        summary="AT",
        address=0x8A7F,
        raw_value=0x10,
    ),
    RomFactoryConfigFlag(
        key="drivetrain",
        label="Drivetrain",
        value="RWD",
        summary="RWD",
        address=0x8A78,
        raw_value=0x02,
    ),
    RomFactoryConfigFlag(
        key="cruise",
        label="Cruise Control",
        value="Standard",
        enabled=True,
        summary="Standard Cruise",
        address=0x8A62,
        raw_value=0x01,
    ),
)

V17_SUPER_SUPERSESSION = RomSupersession(
    source=V17_SUPER_ROM_ID,
    target=V17_ROM_ID,
    kind="factory-update",
    mcu="E2E_MCU59",
    flash_size=ROM_SIZE,
    splice_offset=CAL_REGION_START,
    requires_full_write=True,
    trim_scope="E2E V17 Superseded Trim",
    notes="Preserves source bootloader [0x0000..0x2000) and upgrades to E2E_RB_V17.",
)

V17_SUPERSEDED_WRITE_CONSTRAINTS = FlashWriteConstraints(
    requires_full_write=True,
    full_write_reason="Superseded SDK 1.7 upgrade requires Full Write.",
    flash_command_hint="Full Write",
)


@dataclass(frozen=True)
class ParsedV17Options:
    """Normalized SDK 1.7 feature options extracted from a ``RomBuilderRequest``."""

    base_can_id: int = DEFAULT_BASE_CAN_ID
    tx_rate_hz: int = V17_DEFAULT_TX_RATE_HZ
    requested_lt_pool_size: int | None = None


def v17_features(
    installed: frozenset[str],
    *,
    single_advanced_option: bool = False,
    include_overflow_feature: bool = True,
) -> tuple[RomBuilderFeatureSpec, ...]:
    """Return SDK 1.7 feature specs exercising Auto slider, hex int, advanced, and overflow."""
    can_options: list[RomBuilderFeatureOptionSpec] = [
        RomBuilderFeatureOptionSpec(
            option_id="base_can_id",
            label="Base CAN ID",
            kind="int",
            default=DEFAULT_BASE_CAN_ID,
            min_value=0x001,
            max_value=0x6F0,
            step=1,
            display_format="hex",
            advanced=True,
            description="11-bit base CAN arbitration ID in hexadecimal.",
        ),
    ]
    if not single_advanced_option:
        can_options.append(
            RomBuilderFeatureOptionSpec(
                option_id="tx_rate_hz",
                label="TX Rate",
                kind="int",
                default=V17_DEFAULT_TX_RATE_HZ,
                min_value=10,
                max_value=200,
                step=10,
                unit="Hz",
                advanced=True,
                description="CAN telemetry broadcast rate in Hz.",
            )
        )

    specs: list[RomBuilderFeatureSpec] = [
        RomBuilderFeatureSpec(
            feature_id="live_tuning",
            label="Live Tuning",
            category="Tuning",
            description="Dynamic ECU RAM overlay pool with automatic maximum-fit sizing.",
            installed="live_tuning" in installed,
            estimated_flash_bytes=V17_FLASH_LIVE_TUNING,
            estimated_ram_bytes=V17_LT_FIXED_RAM,
            hardware_verified=True,
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="lt_pool_size",
                    label="RAM Pool Size",
                    kind="int",
                    default=None,
                    min_value=V17_LT_POOL_MIN,
                    max_value=V17_LT_POOL_MAX,
                    step=V17_LT_POOL_STEP,
                    unit="B",
                    auto_label="Auto (Maximum Fit)",
                    description="Dynamic RAM pool size in 64 B steps (Auto fits remaining RAM).",
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="can_telemetry",
            label="CAN Telemetry",
            category="Telemetry",
            description="Broadcast custom CAN telemetry frames with hexadecimal base ID.",
            installed="can_telemetry" in installed,
            estimated_flash_bytes=V17_FLASH_CAN_TELEMETRY,
            estimated_ram_bytes=V17_CAN_TELEMETRY_RAM,
            hardware_verified=True,
            options=tuple(can_options),
        ),
    ]
    if include_overflow_feature:
        specs.append(
            RomBuilderFeatureSpec(
                feature_id="big_overflow_feature",
                label="Oversized Flash Payload",
                category="Diagnostics",
                description="Synthetic 24 KiB Flash payload exceeding available Flash windows.",
                installed="big_overflow_feature" in installed,
                estimated_flash_bytes=V17_FLASH_BIG_OVERFLOW,
                estimated_ram_bytes=64,
                hardware_verified=False,
            )
        )
    return tuple(specs)


def parse_v17_options(raw_options: Mapping[str, Mapping[str, Any]]) -> ParsedV17Options:
    """Parse raw ``RomBuilderRequest.feature_options`` for SDK 1.7 synthetic layouts."""
    can_opts = raw_options.get("can_telemetry", {})
    lt_opts = raw_options.get("live_tuning", {})

    raw_can_id = can_opts.get("base_can_id", DEFAULT_BASE_CAN_ID)
    base_can_id = (
        int(raw_can_id)
        if isinstance(raw_can_id, int) and not isinstance(raw_can_id, bool)
        else DEFAULT_BASE_CAN_ID
    )
    base_can_id = max(0x001, min(0x6F0, base_can_id))

    raw_rate = can_opts.get("tx_rate_hz", V17_DEFAULT_TX_RATE_HZ)
    tx_rate_hz = (
        int(raw_rate)
        if isinstance(raw_rate, int) and not isinstance(raw_rate, bool)
        else V17_DEFAULT_TX_RATE_HZ
    )
    tx_rate_hz = max(10, min(200, tx_rate_hz))

    raw_pool = lt_opts.get("lt_pool_size")
    requested_pool: int | None = None
    if isinstance(raw_pool, int) and not isinstance(raw_pool, bool):
        clamped = max(V17_LT_POOL_MIN, min(V17_LT_POOL_MAX, raw_pool))
        requested_pool = ((clamped - V17_LT_POOL_MIN) // V17_LT_POOL_STEP) * V17_LT_POOL_STEP + (
            V17_LT_POOL_MIN
        )

    return ParsedV17Options(
        base_can_id=base_can_id,
        tx_rate_hz=tx_rate_hz,
        requested_lt_pool_size=requested_pool,
    )


def inspect_v17_image(
    provider_id: str,
    data: bytes,
    installed: frozenset[str],
    *,
    patch_format: str,
    pack_version: str,
) -> RomBuilderInspection:
    """Build ``RomBuilderInspection`` for all four SDK 1.7 synthetic ROM variants."""
    rom_id = read_rom_id(data)
    digest = sha256_hex(data)
    image_size = len(data)
    if rom_id == V17_SUPER_ROM_ID:
        return RomBuilderInspection(
            provider_id=provider_id,
            supported=True,
            resolution=RomImageResolution(
                match_kind="superseded",
                code_layout_id="e2e_rb_v17_super",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=V17_ROM_ID,
                warnings=("Superseded ROM E2E_RB_V17_SUPER requires upgrade to E2E_RB_V17.",),
            ),
            source_sha256=digest,
            image_size=image_size,
            rom_id=V17_SUPER_ROM_ID,
            code_layout_id="e2e_rb_v17_super",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            features=v17_features(frozenset()),
            flash_windows=V17_FLASH_WINDOWS,
            ram_windows=V17_RAM_WINDOWS,
            supersession=V17_SUPER_SUPERSESSION,
            requires_target_base_image=True,
            can_rebuild_in_place=False,
            available_patch_pack_version=pack_version,
            details={"expected_target_base_sha256": V17_STOCK_SHA256},
            vehicle=V17_SUPER_SOURCE_VEHICLE,
            factory_config=V17_SUPER_SOURCE_FLAGS,
            target_vehicle=V17_VEHICLE_METADATA,
            target_factory_config=V17_FACTORY_CONFIG_FLAGS,
        )

    is_patched = bool(installed)
    if rom_id == V17_CALVAR_ROM_ID:
        return RomBuilderInspection(
            provider_id=provider_id,
            supported=True,
            resolution=RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="e2e_rb_v17_calvar",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_definition=v17_base_definition_for(V17_CALVAR_ROM_ID),
                base_xmlid=V17_ROM_ID,
            ),
            source_sha256=digest,
            image_size=image_size,
            rom_id=V17_CALVAR_ROM_ID,
            code_layout_id="e2e_rb_v17_calvar",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            features=v17_features(installed, include_overflow_feature=False),
            flash_windows=V17_FLASH_WINDOWS,
            ram_windows=V17_RAM_WINDOWS,
            can_rebuild_in_place=is_patched,
            patch_format=patch_format if is_patched else "",
            installed_patch_pack_version=pack_version if is_patched else "",
            available_patch_pack_version=pack_version,
            vehicle=None,
            factory_config=(),
        )

    if rom_id == V17_FALLBACK_ROM_ID:
        layout = "e2e_rb_v17_fallback_patched" if is_patched else "e2e_rb_v17_fallback_stock"
        return RomBuilderInspection(
            provider_id=provider_id,
            supported=True,
            resolution=RomImageResolution(
                match_kind="patched" if is_patched else "known_stock",
                code_layout_id=layout,
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_definition=v17_base_definition_for(V17_FALLBACK_ROM_ID),
                base_xmlid=V17_FALLBACK_ROM_ID,
            ),
            source_sha256=digest,
            image_size=image_size,
            rom_id=V17_FALLBACK_ROM_ID,
            code_layout_id=layout,
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            features=v17_features(
                installed,
                single_advanced_option=True,
                include_overflow_feature=False,
            ),
            flash_windows=V17_FLASH_WINDOWS,
            ram_windows=V17_RAM_WINDOWS,
            can_rebuild_in_place=is_patched,
            patch_format=patch_format if is_patched else "",
            installed_patch_pack_version=pack_version if is_patched else "",
            available_patch_pack_version=pack_version,
            vehicle=None,
            factory_config=(),
        )

    layout = "e2e_rb_v17_patched" if is_patched else "e2e_rb_v17_stock"
    return RomBuilderInspection(
        provider_id=provider_id,
        supported=True,
        resolution=RomImageResolution(
            match_kind="patched" if is_patched else "known_stock",
            code_layout_id=layout,
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            base_xmlid=V17_ROM_ID,
        ),
        source_sha256=digest,
        image_size=image_size,
        rom_id=V17_ROM_ID,
        code_layout_id=layout,
        checksum_layout_id=CHECKSUM_LAYOUT_KEY,
        features=v17_features(installed),
        flash_windows=V17_FLASH_WINDOWS,
        ram_windows=V17_RAM_WINDOWS,
        can_rebuild_in_place=is_patched,
        patch_format=patch_format if is_patched else "",
        installed_patch_pack_version=pack_version if is_patched else "",
        available_patch_pack_version=pack_version,
        vehicle=V17_VEHICLE_METADATA,
        factory_config=V17_FACTORY_CONFIG_FLAGS,
    )


def _build_v17_fit_hints(
    rom_id: str,
    effective: tuple[str, ...],
    *,
    used_flash: int,
    total_flash_usable: int,
) -> dict[str, RomBuilderFeatureFitHint]:
    spec_list = v17_features(
        frozenset(),
        single_advanced_option=(rom_id == V17_FALLBACK_ROM_ID),
        include_overflow_feature=(rom_id in {V17_ROM_ID, V17_SUPER_ROM_ID}),
    )
    hints: dict[str, RomBuilderFeatureFitHint] = {}
    for spec in spec_list:
        if spec.feature_id in effective:
            continue
        if spec.feature_id == "big_overflow_feature":
            ovf = max(1, (used_flash + V17_FLASH_BIG_OVERFLOW) - total_flash_usable)
            hints["big_overflow_feature"] = RomBuilderFeatureFitHint(
                feature_id="big_overflow_feature",
                fits=False,
                required_flash_bytes=V17_FLASH_BIG_OVERFLOW,
                required_ram_bytes=spec.estimated_ram_bytes,
                overflow_flash_bytes=ovf,
                reason=f"Exceeds remaining Flash capacity by {ovf:,} B",
            )
        else:
            hints[spec.feature_id] = RomBuilderFeatureFitHint(
                feature_id=spec.feature_id,
                fits=True,
                required_flash_bytes=spec.estimated_flash_bytes,
                required_ram_bytes=spec.estimated_ram_bytes,
            )
    return hints


def _plan_v17_live_tuning(
    rom_id: str,
    opts: ParsedV17Options,
    *,
    ram_cursor: int,
    ram_end: int,
) -> tuple[
    MemoryAllocationSpan,
    list[MemoryAllocationSpan],
    int,
    bool,
    int,
    list[RomBuilderDiagnostic],
    dict[str, dict[str, Any]],
]:
    flash_span = MemoryAllocationSpan(
        "v17_code_tail",
        0xC000,
        0xC000 + V17_FLASH_LIVE_TUNING,
        "live_tuning",
        "Live Tuning",
    )
    ram_spans: list[MemoryAllocationSpan] = [
        MemoryAllocationSpan(
            "v17_ram_main",
            ram_cursor,
            ram_cursor + V17_LT_FIXED_RAM,
            "live_tuning",
            "Live State",
            kind="ram_state",
        )
    ]
    ram_cursor += V17_LT_FIXED_RAM
    avail_for_pool = max(0, ram_end - ram_cursor)
    auto_pool = min(
        V17_LT_POOL_MAX,
        max(V17_LT_POOL_MIN, (avail_for_pool // V17_LT_POOL_STEP) * V17_LT_POOL_STEP),
    )
    resolved_pool = (
        auto_pool if opts.requested_lt_pool_size is None else opts.requested_lt_pool_size
    )

    diags: list[RomBuilderDiagnostic] = []
    ram_fits = True
    ram_overflow = 0
    if ram_cursor + resolved_pool > ram_end:
        ram_fits = False
        ram_overflow = (ram_cursor + resolved_pool) - ram_end
        diags.append(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                feature_id="live_tuning",
                message=(
                    f"Live Tuning pool ({resolved_pool:,} B) exceeds remaining RAM "
                    f"by {ram_overflow:,} B."
                ),
            )
        )
        placed_pool = max(0, ram_end - ram_cursor)
    else:
        placed_pool = resolved_pool

    if placed_pool > 0:
        ram_spans.append(
            MemoryAllocationSpan(
                "v17_ram_main",
                ram_cursor,
                ram_cursor + placed_pool,
                "live_tuning",
                "Live Tuning Pool",
                kind="ram_pool",
            )
        )
    # E2E_RB_V17_FALLBACK intentionally omits effective_feature_options so
    # FeatureOptionsPanel exercises its dynamic ram_pool span sum fallback.
    eff_options: dict[str, dict[str, Any]] = (
        {} if rom_id == V17_FALLBACK_ROM_ID else {"live_tuning": {"lt_pool_size": resolved_pool}}
    )
    return (
        flash_span,
        ram_spans,
        V17_LT_FIXED_RAM + placed_pool,
        ram_fits,
        ram_overflow,
        diags,
        eff_options,
    )


def plan_v17_budgets(
    rom_id: str,
    effective: tuple[str, ...],
    opts: ParsedV17Options,
) -> tuple[
    ResourceBudgetSummary,
    ResourceBudgetSummary,
    dict[str, RomBuilderFeatureFitHint],
    FlashWriteConstraints,
    list[RomBuilderDiagnostic],
    dict[str, dict[str, Any]],
]:
    """Plan Flash/RAM budgets, overflow diagnostics, and effective options for SDK 1.7 ROMs."""
    flash_allocs: list[MemoryAllocationSpan] = []
    ram_allocs: list[MemoryAllocationSpan] = []
    flash_by_feat: dict[str, int] = {}
    ram_by_feat: dict[str, int] = {}
    diagnostics: list[RomBuilderDiagnostic] = []
    eff_options: dict[str, dict[str, Any]] = {}

    ram_cursor = V17_RAM_WINDOWS[0].start
    ram_end = V17_RAM_WINDOWS[0].end

    if "can_telemetry" in effective:
        flash_allocs.append(
            MemoryAllocationSpan(
                "v17_code_upper",
                0xA000,
                0xA000 + V17_FLASH_CAN_TELEMETRY,
                "can_telemetry",
                "CAN Telemetry",
            )
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "v17_ram_main",
                ram_cursor,
                ram_cursor + V17_CAN_TELEMETRY_RAM,
                "can_telemetry",
                "CAN Telemetry",
                kind="ram",
            )
        )
        ram_cursor += V17_CAN_TELEMETRY_RAM
        flash_by_feat["can_telemetry"] = V17_FLASH_CAN_TELEMETRY
        ram_by_feat["can_telemetry"] = V17_CAN_TELEMETRY_RAM
        if opts.tx_rate_hz >= V17_HIGH_TX_RATE_WARN_HZ:
            diagnostics.append(
                RomBuilderDiagnostic(
                    code="high_can_tx_rate",
                    severity="warning",
                    feature_id="can_telemetry",
                    message=(
                        f"High CAN telemetry TX rate ({opts.tx_rate_hz} Hz) may increase "
                        "CAN bus utilization."
                    ),
                )
            )

    ram_fits = True
    ram_overflow = 0
    if "live_tuning" in effective:
        lt_flash, lt_ram, lt_ram_total, ram_fits, ram_overflow, lt_diags, lt_eff = (
            _plan_v17_live_tuning(rom_id, opts, ram_cursor=ram_cursor, ram_end=ram_end)
        )
        flash_allocs.append(lt_flash)
        ram_allocs.extend(lt_ram)
        flash_by_feat["live_tuning"] = V17_FLASH_LIVE_TUNING
        ram_by_feat["live_tuning"] = lt_ram_total
        diagnostics.extend(lt_diags)
        eff_options.update(lt_eff)

    flash_tuple = tuple(flash_allocs)
    ram_tuple = tuple(ram_allocs)
    flash_gap = largest_free_gap(V17_FLASH_WINDOWS, flash_tuple)
    total_flash_usable = sum(w.usable_bytes for w in V17_FLASH_WINDOWS)
    used_flash = sum(a.size for a in flash_tuple)

    if "big_overflow_feature" in effective:
        overflow_bytes = max(1, (used_flash + V17_FLASH_BIG_OVERFLOW) - total_flash_usable)
        diagnostics.append(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                feature_id="big_overflow_feature",
                message=(
                    f"Oversized Flash Payload exceeds available Flash by {overflow_bytes:,} B."
                ),
            )
        )
        flash_budget = ResourceBudgetSummary(
            space="flash",
            windows=V17_FLASH_WINDOWS,
            allocations=flash_tuple,
            fits=False,
            overflow_bytes=overflow_bytes,
            fragmentation_blocked=False,
            largest_free_gap_bytes=flash_gap,
            unplaced_unit_label="Oversized Flash Payload",
            unplaced_unit_bytes=V17_FLASH_BIG_OVERFLOW,
            by_feature_bytes=flash_by_feat,
        )
    else:
        flash_budget = ResourceBudgetSummary(
            space="flash",
            windows=V17_FLASH_WINDOWS,
            allocations=flash_tuple,
            fits=True,
            largest_free_gap_bytes=flash_gap,
            by_feature_bytes=flash_by_feat,
        )

    ram_budget = ResourceBudgetSummary(
        space="ram",
        windows=V17_RAM_WINDOWS,
        allocations=ram_tuple,
        fits=ram_fits,
        overflow_bytes=ram_overflow,
        largest_free_gap_bytes=largest_free_gap(V17_RAM_WINDOWS, ram_tuple),
        by_feature_bytes=ram_by_feat,
    )
    hints = _build_v17_fit_hints(
        rom_id,
        effective,
        used_flash=used_flash,
        total_flash_usable=total_flash_usable,
    )
    write_constraints = (
        V17_SUPERSEDED_WRITE_CONSTRAINTS
        if rom_id == V17_SUPER_ROM_ID
        else FlashWriteConstraints(requires_full_write=False)
    )
    return flash_budget, ram_budget, hints, write_constraints, diagnostics, eff_options


__all__ = [
    "V17_CAN_TELEMETRY_RAM",
    "V17_DEFAULT_TX_RATE_HZ",
    "V17_FACTORY_CONFIG_FLAGS",
    "V17_FLASH_WINDOWS",
    "V17_HIGH_TX_RATE_WARN_HZ",
    "V17_LT_FIXED_RAM",
    "V17_LT_POOL_MAX",
    "V17_LT_POOL_MIN",
    "V17_LT_POOL_STEP",
    "V17_RAM_WINDOWS",
    "V17_SUPER_SOURCE_FLAGS",
    "V17_SUPER_SOURCE_VEHICLE",
    "V17_SUPER_SUPERSESSION",
    "V17_VEHICLE_METADATA",
    "ParsedV17Options",
    "inspect_v17_image",
    "parse_v17_options",
    "plan_v17_budgets",
    "v17_features",
]
