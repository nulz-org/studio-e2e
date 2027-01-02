"""Synthetic SDK 1.6 ``RomBuilderProvider`` covering roomy, tight, and superseded layouts."""

from __future__ import annotations

from typing import Any

from nulz_studio_sdk import (
    FlashWriteConstraints,
    RomBuilderBudgetError,
    RomBuilderCancelCheck,
    RomBuilderCancelledError,
    RomBuilderCapabilities,
    RomBuilderDiagnostic,
    RomBuilderFeatureSelectionError,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderProgress,
    RomBuilderProgressCallback,
    RomBuilderRequest,
    RomBuilderResult,
    RomBuilderSourceMismatchError,
    RomBuilderSupersededConfirmationError,
    RomBuilderTargetBaseImageError,
    RomBuilderUnsupportedImageError,
    RomImageResolution,
)

from ._builder_layouts import (
    ROOMY_FLASH_WINDOWS,
    ROOMY_RAM_WINDOWS,
    SUPER_SUPERSESSION,
    SUPERSEDED_WRITE_CONSTRAINTS,
    TIGHT_FLASH_WINDOWS,
    TIGHT_RAM_WINDOWS,
    ParsedOptions,
    classify_action_kind,
    expand_feature_selection,
    parse_options,
    plan_roomy_budgets,
    plan_tight_budgets,
    roomy_features,
    tight_features,
)
from .images import (
    BASE_KIND_ROOMY,
    BASE_KIND_SUPERSEDED,
    BASE_KIND_TIGHT,
    CAL_REGION_START,
    FEATURE_BITS,
    ROM_SIZE,
    ROOMY_ROM_ID,
    ROOMY_STOCK_SHA256,
    SUPER_ROM_ID,
    TIGHT_ROM_ID,
    PatchHeader,
    apply_checksum,
    parse_patch_header,
    read_rom_id,
    rollback_to_stock_in_memory,
    sha256_hex,
    write_patch_header,
    write_roomy_feature_bytes,
    write_tight_feature_bytes,
)
from .rom_providers import CHECKSUM_LAYOUT_KEY, verify_rb_checksum

BUILDER_PROVIDER_ID = "nulz.e2e.rom_builder.provider"
_PATCH_FORMAT = "e2e-rb-v1"
_PACK_VERSION = "0.1.0"


def _emit_progress(
    on_progress: RomBuilderProgressCallback | None,
    progress: RomBuilderProgress,
) -> None:
    if on_progress is not None:
        on_progress(progress)


def _check_cancelled(is_cancelled: RomBuilderCancelCheck | None) -> None:
    if is_cancelled is not None and is_cancelled():
        raise RomBuilderCancelledError("ROM build cancelled.")


class E2ERomBuilderProvider:
    """Deterministic toolkit-free SDK 1.6 ``RomBuilderProvider`` for Studio E2E suites."""

    provider_id: str = BUILDER_PROVIDER_ID
    display_name: str = "E2E Synthetic ROM Builder"
    priority: int = 50

    def capabilities(self) -> RomBuilderCapabilities:
        return RomBuilderCapabilities(
            supports_plan=True,
            supports_build=True,
            supports_rebuild=True,
            supports_rollback_to_stock=True,
            supports_superseded_upgrade=True,
            supports_feature_options=True,
            supports_patch_settings_transfer=False,
            supported_match_kinds=(
                "known_stock",
                "calibration_variant",
                "patched",
                "superseded",
            ),
            notes="Deterministic synthetic SDK 1.6 ROM builder for Studio E2E verification.",
        )

    def inspect(
        self,
        image: bytes,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> RomBuilderInspection | None:
        del resolution, base_definition
        data = bytes(image)
        if not data:
            return None
        digest = sha256_hex(data)
        rom_id = read_rom_id(data)
        if len(data) != ROM_SIZE or rom_id not in {ROOMY_ROM_ID, TIGHT_ROM_ID, SUPER_ROM_ID}:
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=False,
                source_sha256=digest,
                image_size=len(data),
                rom_id=rom_id,
                unsupported_reason=(
                    f"ROM image {rom_id or '<unknown>'} ({len(data)} B) is not supported "
                    "by E2E Synthetic ROM Builder."
                ),
            )

        if rom_id == SUPER_ROM_ID:
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="superseded",
                    code_layout_id="e2e_rb_super",
                    checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                    base_xmlid=ROOMY_ROM_ID,
                    warnings=("Superseded ROM E2E_RB_SUPER requires upgrade to E2E_RB_ROOMY.",),
                ),
                source_sha256=digest,
                image_size=len(data),
                rom_id=SUPER_ROM_ID,
                code_layout_id="e2e_rb_super",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                features=roomy_features(frozenset()),
                flash_windows=ROOMY_FLASH_WINDOWS,
                ram_windows=ROOMY_RAM_WINDOWS,
                supersession=SUPER_SUPERSESSION,
                requires_target_base_image=True,
                can_rebuild_in_place=False,
                available_patch_pack_version=_PACK_VERSION,
                details={"expected_target_base_sha256": ROOMY_STOCK_SHA256},
            )

        header = parse_patch_header(data)
        installed = frozenset(header.enabled_features) if header is not None else frozenset()
        is_patched = bool(installed)
        is_roomy = rom_id == ROOMY_ROM_ID
        prefix = "e2e_rb_roomy" if is_roomy else "e2e_rb_tight"
        return RomBuilderInspection(
            provider_id=self.provider_id,
            supported=True,
            resolution=RomImageResolution(
                match_kind="patched" if is_patched else "known_stock",
                code_layout_id=f"{prefix}_patched" if is_patched else f"{prefix}_stock",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=rom_id,
            ),
            source_sha256=digest,
            image_size=len(data),
            rom_id=rom_id,
            code_layout_id=f"{prefix}_patched" if is_patched else f"{prefix}_stock",
            checksum_layout_id=CHECKSUM_LAYOUT_KEY,
            features=roomy_features(installed) if is_roomy else tight_features(installed),
            flash_windows=ROOMY_FLASH_WINDOWS if is_roomy else TIGHT_FLASH_WINDOWS,
            ram_windows=ROOMY_RAM_WINDOWS if is_roomy else TIGHT_RAM_WINDOWS,
            can_rebuild_in_place=is_patched,
            patch_format=_PATCH_FORMAT if is_patched else "",
            installed_patch_pack_version=_PACK_VERSION if is_patched else "",
            available_patch_pack_version=_PACK_VERSION,
        )

    def plan(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
    ) -> RomBuilderPlan:
        del resolution, base_definition
        data = bytes(image)
        insp = self.inspect(data)
        if insp is None or not insp.supported:
            raise RomBuilderUnsupportedImageError(
                insp.unsupported_reason if insp is not None else "Unsupported ROM image."
            )

        diagnostics: list[RomBuilderDiagnostic] = []
        actual_sha = sha256_hex(data)
        if request.expected_source_sha256 and request.expected_source_sha256 != actual_sha:
            diagnostics.append(
                RomBuilderDiagnostic(
                    code="source_mismatch",
                    severity="error",
                    message="Source ROM image SHA-256 does not match expected_source_sha256.",
                )
            )

        is_sup = insp.rom_id == SUPER_ROM_ID
        is_roomy_layout = insp.rom_id in {ROOMY_ROM_ID, SUPER_ROM_ID}
        installed = frozenset(insp.installed_features)
        effective, auto_deps, sel_diags = expand_feature_selection(
            insp.features, request.selected_features
        )
        diagnostics.extend(sel_diags)
        opts = parse_options(request.feature_options)

        if is_roomy_layout:
            flash_budget, ram_budget, hints = plan_roomy_budgets(effective, opts)
            write_constraints = (
                SUPERSEDED_WRITE_CONSTRAINTS
                if is_sup
                else FlashWriteConstraints(requires_full_write=False)
            )
        else:
            flash_budget, ram_budget, hints, write_constraints, tight_diags = plan_tight_budgets(
                effective
            )
            diagnostics.extend(tight_diags)

        req_sup_confirm = False
        req_target_base = False
        if is_sup:
            req_sup_confirm = not request.confirm_superseded
            if request.target_base_image is None:
                req_target_base = True
            elif sha256_hex(request.target_base_image) != ROOMY_STOCK_SHA256:
                req_target_base = True
                diagnostics.append(
                    RomBuilderDiagnostic(
                        code="invalid_target_base_image",
                        severity="error",
                        message=(
                            "Target base image SHA-256 does not match verified "
                            "E2E_RB_ROOMY stock ROM."
                        ),
                    )
                )

        action_kind = classify_action_kind(
            is_superseded=is_sup, installed=installed, effective=effective
        )
        added = tuple(f for f in effective if f not in installed)
        removed = tuple(f for f in insp.installed_features if f not in effective)
        kept = tuple(f for f in effective if f in installed)

        has_errors = any(d.severity == "error" for d in diagnostics)
        valid = (
            (not has_errors)
            and (not req_sup_confirm)
            and (not req_target_base)
            and flash_budget.fits
            and ram_budget.fits
            and action_kind != "noop"
        )
        return RomBuilderPlan(
            provider_id=self.provider_id,
            valid=valid,
            action_kind=action_kind,
            effective_features=effective,
            added_features=added,
            removed_features=removed,
            kept_features=kept,
            auto_enabled_dependencies=auto_deps,
            flash_budget=flash_budget,
            ram_budget=ram_budget,
            write_constraints=write_constraints,
            feature_fit_hints=hints,
            diagnostics=tuple(diagnostics),
            calibration_mode="discard_source" if is_sup else "clean_defaults",
            requires_superseded_confirmation=req_sup_confirm,
            requires_target_base_image=req_target_base,
        )

    def _validate_build_preconditions(
        self,
        data: bytes,
        request: RomBuilderRequest,
        plan: RomBuilderPlan,
    ) -> None:
        if request.expected_source_sha256 and request.expected_source_sha256 != sha256_hex(data):
            raise RomBuilderSourceMismatchError("Source image SHA-256 mismatch.")
        if plan.requires_target_base_image:
            raise RomBuilderTargetBaseImageError(
                "Verified E2E_RB_ROOMY target stock base image is required."
            )
        if plan.requires_superseded_confirmation:
            raise RomBuilderSupersededConfirmationError(
                "Superseded ROM upgrade requires explicit confirmation."
            )
        if any(d.code == "invalid_feature_selection" for d in plan.errors):
            raise RomBuilderFeatureSelectionError(plan.errors[0].message)
        if (plan.flash_budget is not None and not plan.flash_budget.fits) or (
            plan.ram_budget is not None and not plan.ram_budget.fits
        ):
            raise RomBuilderBudgetError(
                plan.errors[0].message if plan.errors else "Selected features exceed memory budget."
            )
        if not plan.valid:
            raise RomBuilderFeatureSelectionError("Build plan is not valid.")

    def build(  # noqa: PLR0913
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,  # noqa: ANN401
        on_progress: RomBuilderProgressCallback | None = None,
        is_cancelled: RomBuilderCancelCheck | None = None,
    ) -> RomBuilderResult:
        del resolution, base_definition
        data = bytes(image)
        _check_cancelled(is_cancelled)
        _emit_progress(
            on_progress,
            RomBuilderProgress(
                stage="plan",
                fraction=0.2,
                message="Validating layout and resource budgets...",
                step_index=1,
                step_total=3,
            ),
        )
        plan = self.plan(data, request)
        self._validate_build_preconditions(data, request, plan)
        _check_cancelled(is_cancelled)

        rom_id = read_rom_id(data)
        opts = parse_options(request.feature_options)
        effective_set = frozenset(plan.effective_features)

        _emit_progress(
            on_progress,
            RomBuilderProgress(
                stage="patch",
                fraction=0.65,
                message="Applying patch image layout...",
                step_index=2,
                step_total=3,
            ),
        )
        if plan.action_kind == "rollback_to_stock":
            out_bytes = rollback_to_stock_in_memory(data)
            target_xmlid = rom_id
            suggested_name = f"{target_xmlid}_stock.bin"
            res_match = RomImageResolution(
                match_kind="known_stock",
                code_layout_id=(
                    "e2e_rb_roomy_stock" if target_xmlid == ROOMY_ROM_ID else "e2e_rb_tight_stock"
                ),
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=target_xmlid,
            )
        else:
            out_bytes, target_xmlid, suggested_name, res_match = self._assemble_patched_image(
                data,
                rom_id=rom_id,
                request=request,
                plan=plan,
                effective_set=effective_set,
                opts=opts,
            )

        _check_cancelled(is_cancelled)
        _emit_progress(
            on_progress,
            RomBuilderProgress(
                stage="verify",
                fraction=1.0,
                message="Verifying checksums...",
                step_index=3,
                step_total=3,
            ),
        )
        cs_report = verify_rb_checksum(out_bytes)
        return RomBuilderResult(
            provider_id=self.provider_id,
            rom_bytes=out_bytes,
            action_kind=plan.action_kind,
            effective_features=plan.effective_features,
            checksum_report=cs_report,
            resolution=res_match,
            write_constraints=plan.write_constraints,
            flash_budget=plan.flash_budget,
            ram_budget=plan.ram_budget,
            suggested_filename=suggested_name,
            manifest={
                "target_rom_id": target_xmlid,
                "action_kind": plan.action_kind,
                "features": list(plan.effective_features),
                "base_can_id": opts.base_can_id,
                "lt_pool_size": opts.lt_pool_size,
                "tick_divisor": opts.tick_divisor,
                "scale_gain_x100": opts.scale_gain_x100,
                "enable_mspe": opts.enable_mspe,
            },
        )

    def _assemble_patched_image(  # noqa: PLR0913
        self,
        data: bytes,
        *,
        rom_id: str,
        request: RomBuilderRequest,
        plan: RomBuilderPlan,
        effective_set: frozenset[str],
        opts: ParsedOptions,
    ) -> tuple[bytes, str, str, RomImageResolution]:
        is_sup = rom_id == SUPER_ROM_ID
        if is_sup:
            target_base = request.target_base_image
            if target_base is None:
                raise RomBuilderTargetBaseImageError("Target base image missing.")
            buf = bytearray(data[:CAL_REGION_START] + target_base[CAL_REGION_START:])
            target_xmlid = ROOMY_ROM_ID
            base_kind = BASE_KIND_SUPERSEDED
        else:
            clean_base = (
                rollback_to_stock_in_memory(data) if parse_patch_header(data) is not None else data
            )
            buf = bytearray(clean_base)
            target_xmlid = rom_id
            base_kind = BASE_KIND_ROOMY if rom_id == ROOMY_ROM_ID else BASE_KIND_TIGHT

        if target_xmlid == ROOMY_ROM_ID:
            write_roomy_feature_bytes(
                buf,
                features=effective_set,
                base_can_id=opts.base_can_id,
                lt_pool_size=opts.lt_pool_size,
            )
        else:
            write_tight_feature_bytes(
                buf,
                features=effective_set,
                base_can_id=opts.base_can_id,
            )

        feat_mask = 0
        for fid in plan.effective_features:
            feat_mask |= FEATURE_BITS.get(fid, 0)

        in_cal = bool(
            plan.flash_budget is not None and plan.flash_budget.has_cal_region_allocations
        )
        if feat_mask != 0 or is_sup:
            write_patch_header(
                buf,
                PatchHeader(
                    base_kind=base_kind,
                    feature_mask=feat_mask,
                    in_cal_flag=in_cal,
                    superseded_flag=is_sup,
                    enable_mspe=opts.enable_mspe,
                    tick_divisor=opts.tick_divisor,
                    base_can_id=opts.base_can_id,
                    lt_pool_size=opts.lt_pool_size,
                    scale_gain_x100=opts.scale_gain_x100,
                ),
            )

        out_bytes = apply_checksum(buf)
        is_roomy = target_xmlid == ROOMY_ROM_ID
        prefix = "e2e_rb_roomy" if is_roomy else "e2e_rb_tight"
        if feat_mask != 0:
            res = RomImageResolution(
                match_kind="patched",
                code_layout_id=f"{prefix}_patched",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=target_xmlid,
            )
            suggested = f"{target_xmlid}_custom.bin"
        else:
            res = RomImageResolution(
                match_kind="known_stock",
                code_layout_id=f"{prefix}_stock",
                checksum_layout_id=CHECKSUM_LAYOUT_KEY,
                base_xmlid=target_xmlid,
            )
            suggested = f"{target_xmlid}_upgrade.bin"
        return out_bytes, target_xmlid, suggested, res


__all__ = [
    "BUILDER_PROVIDER_ID",
    "E2ERomBuilderProvider",
]
