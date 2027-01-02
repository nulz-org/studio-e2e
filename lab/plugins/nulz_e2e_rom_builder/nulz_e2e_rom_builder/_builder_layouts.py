"""Layout descriptors, feature catalogs, and budget planners for ``nulz.e2e.rom_builder``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    ExcludedAddressRange,
    FlashWriteConstraints,
    MemoryAllocationSpan,
    MemoryWindowSpec,
    ProtectedWriteWindow,
    ResourceBudgetSummary,
    RomBuilderActionKind,
    RomBuilderDiagnostic,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureOptionChoice,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
    RomSupersession,
)

from .images import (
    CAL_REGION_START,
    DEFAULT_BASE_CAN_ID,
    DEFAULT_LT_POOL_SIZE,
    DEFAULT_SCALE_GAIN_X100,
    DEFAULT_TICK_DIVISOR,
    ROM_SIZE,
    ROOMY_ROM_ID,
    SUPER_ROM_ID,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

HEAVY_ATOMIC_BYTES = 3584

ROOMY_FLASH_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="code_upper",
        start=0x8000,
        end=0xC000,
        label="Code Upper",
        space="flash",
        in_cal_region=False,
        audited=True,
    ),
    MemoryWindowSpec(
        window_id="code_tail",
        start=0xC000,
        end=0xF000,
        label="Code Tail",
        space="flash",
        in_cal_region=False,
        audited=True,
    ),
)

ROOMY_RAM_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="ram_main",
        start=0xFFFF1000,
        end=0xFFFF3000,
        label="RAM Main",
        space="ram",
        in_cal_region=False,
        audited=True,
        excluded_ranges=(ExcludedAddressRange(0xFFFF1800, 0xFFFF1A00, "Stack guard"),),
    ),
    MemoryWindowSpec(
        window_id="ram_aux",
        start=0xFFFF4000,
        end=0xFFFF5000,
        label="RAM Aux",
        space="ram",
        in_cal_region=False,
        audited=False,
    ),
)

TIGHT_FLASH_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="cal_window",
        start=0x4000,
        end=0x5400,
        label="Cal Window",
        space="flash",
        in_cal_region=True,
        audited=True,
        excluded_ranges=(ExcludedAddressRange(0x4A00, 0x4C00, "Stock calibration table"),),
    ),
    MemoryWindowSpec(
        window_id="tail_window",
        start=0xE000,
        end=0xEC00,
        label="Tail Window",
        space="flash",
        in_cal_region=False,
        audited=True,
    ),
)

TIGHT_RAM_WINDOWS: tuple[MemoryWindowSpec, ...] = (
    MemoryWindowSpec(
        window_id="ram_tight",
        start=0xFFFF6400,
        end=0xFFFF7000,
        label="RAM Tight",
        space="ram",
        in_cal_region=False,
        audited=True,
        excluded_ranges=(ExcludedAddressRange(0xFFFF6800, 0xFFFF6900, "Debug monitor"),),
    ),
)

_CAL_BLOCKED_WINDOW = ProtectedWriteWindow(
    0x4000,
    0x4900,
    label="cal_window",
    reason="Patch code in calibration region",
)
CAL_FULL_WRITE_CONSTRAINTS = FlashWriteConstraints(
    requires_full_write=True,
    full_write_reason=(
        "Patch occupies calibration window 0x4000..0x4900; "
        "cal-only write would erase executable patch code."
    ),
    cal_only_blocked_windows=(_CAL_BLOCKED_WINDOW,),
    flash_command_hint="Full Write",
)
SUPERSEDED_WRITE_CONSTRAINTS = FlashWriteConstraints(
    requires_full_write=True,
    full_write_reason="Superseded factory upgrade requires Full Write.",
    flash_command_hint="Full Write",
)
SUPER_SUPERSESSION = RomSupersession(
    source=SUPER_ROM_ID,
    target=ROOMY_ROM_ID,
    kind="factory-update",
    mcu="E2E_SH",
    flash_size=ROM_SIZE,
    splice_offset=CAL_REGION_START,
    requires_full_write=True,
    trim_scope="E2E Synthetic Superseded Trim",
    notes="Preserves source bootloader [0x0000..0x2000) and upgrades to E2E_RB_ROOMY.",
)


@dataclass(frozen=True)
class ParsedOptions:
    """Normalized feature options extracted from a ``RomBuilderRequest``."""

    enable_mspe: bool = True
    base_can_id: int = DEFAULT_BASE_CAN_ID
    tick_divisor: int = DEFAULT_TICK_DIVISOR
    scale_gain_x100: int = DEFAULT_SCALE_GAIN_X100
    lt_pool_size: int = DEFAULT_LT_POOL_SIZE


def roomy_features(installed: frozenset[str]) -> tuple[RomBuilderFeatureSpec, ...]:
    return (
        RomBuilderFeatureSpec(
            feature_id="map_switching",
            label="Map Switching",
            category="Core",
            description="Dual calibration slots with optional persistent slot selection.",
            installed="map_switching" in installed,
            estimated_flash_bytes=2048,
            estimated_ram_bytes=128,
            hardware_verified=True,
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="enable_mspe",
                    label="Persist Active Map",
                    kind="bool",
                    default=True,
                    description="Persist active map slot across ignition cycles.",
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="can_telemetry",
            label="CAN Telemetry",
            category="Telemetry",
            description="Broadcast configurable custom CAN telemetry frames.",
            installed="can_telemetry" in installed,
            estimated_flash_bytes=3072,
            estimated_ram_bytes=256,
            hardware_verified=True,
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="base_can_id",
                    label="Base CAN ID",
                    kind="int",
                    default=DEFAULT_BASE_CAN_ID,
                    min_value=0x600,
                    max_value=0x7DF,
                    step=16,
                    description="Base 11-bit arbitration ID for telemetry broadcast.",
                ),
                RomBuilderFeatureOptionSpec(
                    option_id="tick_divisor",
                    label="Tick Rate",
                    kind="choice",
                    default=DEFAULT_TICK_DIVISOR,
                    choices=(
                        RomBuilderFeatureOptionChoice(1, "100 Hz"),
                        RomBuilderFeatureOptionChoice(2, "50 Hz"),
                        RomBuilderFeatureOptionChoice(4, "25 Hz"),
                    ),
                    description="Telemetry frame broadcast rate.",
                ),
                RomBuilderFeatureOptionSpec(
                    option_id="scale_gain",
                    label="Scale Gain",
                    kind="float",
                    default=1.0,
                    min_value=0.5,
                    max_value=2.0,
                    step=0.25,
                    description="Output scaling gain multiplier.",
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="live_tuning",
            label="Live Tuning",
            category="Tuning",
            description="Dynamic ECU RAM overlay pool for real-time calibration edits.",
            requires=("can_telemetry",),
            installed="live_tuning" in installed,
            estimated_flash_bytes=2048,
            estimated_ram_bytes=1152,
            hardware_verified=True,
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="lt_pool_size",
                    label="RAM Pool Size",
                    kind="choice",
                    default=DEFAULT_LT_POOL_SIZE,
                    choices=(
                        RomBuilderFeatureOptionChoice(512, "512 B"),
                        RomBuilderFeatureOptionChoice(1024, "1 KiB"),
                        RomBuilderFeatureOptionChoice(2048, "2 KiB"),
                    ),
                    description="Dynamic RAM pool capacity for live table overlays.",
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="launch_control",
            label="Launch Control",
            category="Motorsport",
            description="Two-step launch rev limiter requiring Map Switching.",
            requires=("map_switching",),
            installed="launch_control" in installed,
            estimated_flash_bytes=1024,
            estimated_ram_bytes=64,
            hardware_verified=False,
        ),
        RomBuilderFeatureSpec(
            feature_id="eco_mode",
            label="Eco Map Lock",
            category="Economy",
            description="Low-RPM economy limiter mutually exclusive with Launch Control.",
            conflicts_with=("launch_control",),
            installed="eco_mode" in installed,
            estimated_flash_bytes=1024,
            estimated_ram_bytes=64,
            hardware_verified=True,
        ),
    )


def tight_features(installed: frozenset[str]) -> tuple[RomBuilderFeatureSpec, ...]:
    return (
        RomBuilderFeatureSpec(
            feature_id="map_switching",
            label="Map Switching",
            category="Core",
            description="Occupies calibration window 0x4000..0x4900 (requires Full Write).",
            installed="map_switching" in installed,
            estimated_flash_bytes=2304,
            estimated_ram_bytes=128,
            hardware_verified=False,
        ),
        RomBuilderFeatureSpec(
            feature_id="can_telemetry",
            label="CAN Telemetry",
            category="Telemetry",
            description="Fits in tail window 0xE000..0xE800 (calibration-only safe).",
            installed="can_telemetry" in installed,
            estimated_flash_bytes=2048,
            estimated_ram_bytes=192,
            hardware_verified=True,
        ),
        RomBuilderFeatureSpec(
            feature_id="heavy_atomic",
            label="High-Rate Logger Block",
            category="Telemetry",
            description="Requires a single contiguous 3,584 B Flash block.",
            installed="heavy_atomic" in installed,
            estimated_flash_bytes=HEAVY_ATOMIC_BYTES,
            estimated_ram_bytes=256,
            hardware_verified=False,
        ),
    )


def largest_free_gap(
    windows: tuple[MemoryWindowSpec, ...],
    allocations: tuple[MemoryAllocationSpan, ...],
) -> int:
    best = 0
    for win in windows:
        occupied: list[tuple[int, int]] = [(ex.start, ex.end) for ex in win.excluded_ranges]
        occupied.extend((a.start, a.end) for a in allocations if a.window_id == win.window_id)
        occupied.sort()
        cursor = win.start
        for start, end in occupied:
            if start > cursor:
                best = max(best, start - cursor)
            cursor = max(cursor, end)
        if cursor < win.end:
            best = max(best, win.end - cursor)
    return best


def parse_options(raw_options: Mapping[str, Mapping[str, Any]]) -> ParsedOptions:
    ms_opts = raw_options.get("map_switching", {})
    can_opts = raw_options.get("can_telemetry", {})
    lt_opts = raw_options.get("live_tuning", {})

    enable_mspe = bool(ms_opts.get("enable_mspe", True))
    raw_can_id = can_opts.get("base_can_id", DEFAULT_BASE_CAN_ID)
    base_can_id = int(raw_can_id) if isinstance(raw_can_id, (int, float)) else DEFAULT_BASE_CAN_ID
    base_can_id = max(0x600, min(0x7DF, base_can_id))

    raw_div = can_opts.get("tick_divisor", DEFAULT_TICK_DIVISOR)
    tick_divisor = int(raw_div) if isinstance(raw_div, (int, float)) else DEFAULT_TICK_DIVISOR
    if tick_divisor not in {1, 2, 4}:
        tick_divisor = DEFAULT_TICK_DIVISOR

    raw_gain = can_opts.get("scale_gain", 1.0)
    gain_f = float(raw_gain) if isinstance(raw_gain, (int, float)) else 1.0
    scale_gain_x100 = max(50, min(200, round(gain_f * 100.0)))

    raw_pool = lt_opts.get("lt_pool_size", DEFAULT_LT_POOL_SIZE)
    lt_pool_size = int(raw_pool) if isinstance(raw_pool, (int, float)) else DEFAULT_LT_POOL_SIZE
    if lt_pool_size not in {512, 1024, 2048}:
        lt_pool_size = DEFAULT_LT_POOL_SIZE

    return ParsedOptions(
        enable_mspe=enable_mspe,
        base_can_id=base_can_id,
        tick_divisor=tick_divisor,
        scale_gain_x100=scale_gain_x100,
        lt_pool_size=lt_pool_size,
    )


def expand_feature_selection(
    specs: tuple[RomBuilderFeatureSpec, ...],
    selected: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], list[RomBuilderDiagnostic]]:
    spec_map = {s.feature_id: s for s in specs}
    order = [s.feature_id for s in specs]
    diagnostics: list[RomBuilderDiagnostic] = []

    unknown = [fid for fid in selected if fid not in spec_map]
    if unknown:
        diagnostics.append(
            RomBuilderDiagnostic(
                code="invalid_feature_selection",
                severity="error",
                message=f"Unknown feature(s): {', '.join(unknown)}.",
            )
        )

    eff_set = {fid for fid in selected if fid in spec_map}
    auto_deps: set[str] = set()
    stack = list(eff_set)
    while stack:
        cur = stack.pop()
        for dep in spec_map[cur].requires:
            if dep in spec_map and dep not in eff_set:
                eff_set.add(dep)
                auto_deps.add(dep)
                stack.append(dep)

    diagnostics.extend(
        RomBuilderDiagnostic(
            code="invalid_feature_selection",
            severity="error",
            feature_id=fid,
            message=f"Feature {spec_map[fid].label} conflicts with {spec_map[conflict].label}.",
        )
        for fid in order
        if fid in eff_set
        for conflict in spec_map[fid].conflicts_with
        if conflict in eff_set
    )

    effective = tuple(fid for fid in order if fid in eff_set)
    auto_ordered = tuple(fid for fid in order if fid in auto_deps)
    return effective, auto_ordered, diagnostics


def plan_roomy_budgets(
    effective: tuple[str, ...],
    opts: ParsedOptions,
) -> tuple[
    ResourceBudgetSummary,
    ResourceBudgetSummary,
    dict[str, RomBuilderFeatureFitHint],
]:
    flash_allocs: list[MemoryAllocationSpan] = []
    ram_allocs: list[MemoryAllocationSpan] = []
    flash_by_feat: dict[str, int] = {}
    ram_by_feat: dict[str, int] = {}

    if "map_switching" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("code_upper", 0x8000, 0x8800, "map_switching", "Map Switching")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_main", 0xFFFF1000, 0xFFFF1080, "map_switching", "Map Switching", kind="ram"
            )
        )
        flash_by_feat["map_switching"] = 0x800
        ram_by_feat["map_switching"] = 0x80

    if "can_telemetry" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("code_upper", 0xA000, 0xAC00, "can_telemetry", "CAN Telemetry")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_main", 0xFFFF1100, 0xFFFF1200, "can_telemetry", "CAN Telemetry", kind="ram"
            )
        )
        flash_by_feat["can_telemetry"] = 0xC00
        ram_by_feat["can_telemetry"] = 0x100

    if "live_tuning" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("code_tail", 0xC000, 0xC800, "live_tuning", "Live Tuning")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_main", 0xFFFF1200, 0xFFFF1280, "live_tuning", "Live State", kind="ram_state"
            )
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_main",
                0xFFFF1A00,
                0xFFFF1A00 + opts.lt_pool_size,
                "live_tuning",
                "Live Tuning Pool",
                kind="ram_pool",
            )
        )
        flash_by_feat["live_tuning"] = 0x800
        ram_by_feat["live_tuning"] = 0x80 + opts.lt_pool_size

    if "launch_control" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("code_tail", 0xD000, 0xD400, "launch_control", "Launch Control")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_aux", 0xFFFF4000, 0xFFFF4040, "launch_control", "Launch Control", kind="ram"
            )
        )
        flash_by_feat["launch_control"] = 0x400
        ram_by_feat["launch_control"] = 0x40

    if "eco_mode" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("code_tail", 0xD400, 0xD800, "eco_mode", "Eco Map Lock")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_main", 0xFFFF1300, 0xFFFF1340, "eco_mode", "Eco Map Lock", kind="ram"
            )
        )
        flash_by_feat["eco_mode"] = 0x400
        ram_by_feat["eco_mode"] = 0x40

    flash_tuple = tuple(flash_allocs)
    ram_tuple = tuple(ram_allocs)
    flash_budget = ResourceBudgetSummary(
        space="flash",
        windows=ROOMY_FLASH_WINDOWS,
        allocations=flash_tuple,
        fits=True,
        largest_free_gap_bytes=largest_free_gap(ROOMY_FLASH_WINDOWS, flash_tuple),
        by_feature_bytes=flash_by_feat,
    )
    ram_budget = ResourceBudgetSummary(
        space="ram",
        windows=ROOMY_RAM_WINDOWS,
        allocations=ram_tuple,
        fits=True,
        largest_free_gap_bytes=largest_free_gap(ROOMY_RAM_WINDOWS, ram_tuple),
        by_feature_bytes=ram_by_feat,
    )
    hints = {
        spec.feature_id: RomBuilderFeatureFitHint(
            feature_id=spec.feature_id,
            fits=True,
            required_flash_bytes=spec.estimated_flash_bytes,
            required_ram_bytes=spec.estimated_ram_bytes,
        )
        for spec in roomy_features(frozenset())
        if spec.feature_id not in effective
    }
    return flash_budget, ram_budget, hints


def plan_tight_budgets(
    effective: tuple[str, ...],
) -> tuple[
    ResourceBudgetSummary,
    ResourceBudgetSummary,
    dict[str, RomBuilderFeatureFitHint],
    FlashWriteConstraints,
    list[RomBuilderDiagnostic],
]:
    flash_allocs: list[MemoryAllocationSpan] = []
    ram_allocs: list[MemoryAllocationSpan] = []
    flash_by_feat: dict[str, int] = {}
    ram_by_feat: dict[str, int] = {}
    diagnostics: list[RomBuilderDiagnostic] = []

    if "map_switching" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("cal_window", 0x4000, 0x4900, "map_switching", "Map Switching")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_tight", 0xFFFF6400, 0xFFFF6480, "map_switching", "Map Switching", kind="ram"
            )
        )
        flash_by_feat["map_switching"] = 0x900
        ram_by_feat["map_switching"] = 0x80

    if "can_telemetry" in effective:
        flash_allocs.append(
            MemoryAllocationSpan("tail_window", 0xE000, 0xE800, "can_telemetry", "CAN Telemetry")
        )
        ram_allocs.append(
            MemoryAllocationSpan(
                "ram_tight", 0xFFFF6500, 0xFFFF65C0, "can_telemetry", "CAN Telemetry", kind="ram"
            )
        )
        flash_by_feat["can_telemetry"] = 0x800
        ram_by_feat["can_telemetry"] = 0xC0

    flash_tuple = tuple(flash_allocs)
    ram_tuple = tuple(ram_allocs)
    gap = largest_free_gap(TIGHT_FLASH_WINDOWS, flash_tuple)

    if "heavy_atomic" in effective:
        diagnostics.append(
            RomBuilderDiagnostic(
                code="budget_exceeded",
                severity="error",
                feature_id="heavy_atomic",
                message=(
                    f"Needs {HEAVY_ATOMIC_BYTES:,} B contiguous Flash; "
                    f"largest free gap is {gap:,} B."
                ),
            )
        )
        flash_budget = ResourceBudgetSummary(
            space="flash",
            windows=TIGHT_FLASH_WINDOWS,
            allocations=flash_tuple,
            fits=False,
            overflow_bytes=0,
            fragmentation_blocked=True,
            largest_free_gap_bytes=gap,
            unplaced_unit_label="heavy_atomic_blob",
            unplaced_unit_bytes=HEAVY_ATOMIC_BYTES,
            by_feature_bytes=flash_by_feat,
        )
    else:
        flash_budget = ResourceBudgetSummary(
            space="flash",
            windows=TIGHT_FLASH_WINDOWS,
            allocations=flash_tuple,
            fits=True,
            largest_free_gap_bytes=gap,
            by_feature_bytes=flash_by_feat,
        )

    ram_budget = ResourceBudgetSummary(
        space="ram",
        windows=TIGHT_RAM_WINDOWS,
        allocations=ram_tuple,
        fits=True,
        largest_free_gap_bytes=largest_free_gap(TIGHT_RAM_WINDOWS, ram_tuple),
        by_feature_bytes=ram_by_feat,
    )

    hints: dict[str, RomBuilderFeatureFitHint] = {}
    for spec in tight_features(frozenset()):
        if spec.feature_id in effective:
            continue
        if spec.feature_id == "heavy_atomic":
            hints["heavy_atomic"] = RomBuilderFeatureFitHint(
                feature_id="heavy_atomic",
                fits=False,
                fragmentation_blocked=True,
                required_flash_bytes=HEAVY_ATOMIC_BYTES,
                required_ram_bytes=spec.estimated_ram_bytes,
                reason=(
                    f"Needs {HEAVY_ATOMIC_BYTES:,} B contiguous Flash; "
                    f"largest free gap is {gap:,} B"
                ),
            )
        else:
            hints[spec.feature_id] = RomBuilderFeatureFitHint(
                feature_id=spec.feature_id,
                fits=True,
                required_flash_bytes=spec.estimated_flash_bytes,
                required_ram_bytes=spec.estimated_ram_bytes,
            )

    wc = (
        CAL_FULL_WRITE_CONSTRAINTS
        if "map_switching" in effective
        else FlashWriteConstraints(requires_full_write=False)
    )
    return flash_budget, ram_budget, hints, wc, diagnostics


def classify_action_kind(
    *,
    is_superseded: bool,
    installed: frozenset[str],
    effective: tuple[str, ...],
) -> RomBuilderActionKind:
    if is_superseded:
        return "superseded_upgrade"
    if installed:
        return "rollback_to_stock" if not effective else "rebuild"
    return "build" if effective else "noop"


__all__ = [
    "CAL_FULL_WRITE_CONSTRAINTS",
    "HEAVY_ATOMIC_BYTES",
    "ROOMY_FLASH_WINDOWS",
    "ROOMY_RAM_WINDOWS",
    "SUPERSEDED_WRITE_CONSTRAINTS",
    "SUPER_SUPERSESSION",
    "TIGHT_FLASH_WINDOWS",
    "TIGHT_RAM_WINDOWS",
    "ParsedOptions",
    "classify_action_kind",
    "expand_feature_selection",
    "largest_free_gap",
    "parse_options",
    "plan_roomy_budgets",
    "plan_tight_budgets",
    "roomy_features",
    "tight_features",
]
