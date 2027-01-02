"""Shared visual regression scene capture, golden update, and comparison helpers."""

from __future__ import annotations

import base64
import hashlib
from typing import TYPE_CHECKING, Any

from visual.comparator import (
    CompareThresholds,
    MaskRect,
    analyze_render_sanity,
    compare_images,
    load_rgb_image,
    mask_from_widget_info,
)
from visual.report import VisualReportEntry, write_index_report, write_scene_report
from visual.scenes import (
    DYNAMIC_MASK_UI_IDS,
    VisualProfile,
    golden_path,
    write_golden_manifest,
)

if TYPE_CHECKING:
    from pathlib import Path

    from PIL import Image

    from harness.bridge_client import BridgeClient

WINDOW_ROOT_LOCATOR: dict[str, str] = {"ui_id": "shell.window"}
MIN_EDGE_DENSITY = 0.005
FULL_WINDOW_SIZE_TOLERANCE_FRAC = 0.05
STRICT_WINDOW_SIZE_TOLERANCE_PX = 2
WINDOW_CAPTURE_TOLERANCE_PX = 2


def collect_dynamic_masks(
    client: BridgeClient,
    root_locator: dict[str, Any],
    dpr: float,
) -> list[MaskRect]:
    root_info = client.get_widget_info(root_locator)
    masks: list[MaskRect] = []
    for ui_id in DYNAMIC_MASK_UI_IDS:
        res = client.query({"ui_id": ui_id, "visible_only": True})
        matches = res.get("matches")
        if not isinstance(matches, list):
            continue
        for match in matches:
            if isinstance(match, dict) and match.get("visible"):
                mask = mask_from_widget_info(
                    match,
                    root_info,
                    dpr=dpr,
                    padding=2,
                    label=ui_id,
                )
                if mask is not None:
                    masks.append(mask)
    return masks


def capture_png(
    client: BridgeClient,
    locator: dict[str, Any] | None = None,
    *,
    rounds: int = 2,
    delay_ms: int = 50,
) -> tuple[bytes, dict[str, Any]]:
    client.clear_focus()
    client.process_events(rounds=rounds, delay_ms=delay_ms)
    shot = client.screenshot(locator=locator)
    encoded = shot.get("png_b64") or shot.get("data_b64")
    if not isinstance(encoded, str) or not encoded:
        raise AssertionError(f"Bridge screenshot did not return PNG payload: {shot!r}")
    return base64.b64decode(encoded), shot


def check_scene_dimensions(
    client: BridgeClient,
    profile: VisualProfile,
    scene: str,
    actual_img: Image.Image,
    locator: dict[str, Any] | None,
    dpr: float,
    *,
    visual_mode: str,
    expected_size: tuple[int, int] | None = None,
) -> tuple[tuple[int, int], list[str]]:
    target_locator = WINDOW_ROOT_LOCATOR if locator is None else locator
    geom = client.get_widget_info(target_locator)["geometry"]
    logical_w = int(geom["w"])
    logical_h = int(geom["h"])
    errors: list[str] = []

    if locator is None:
        exp_logical_w, exp_logical_h = (
            (profile.window_width, profile.window_height)
            if expected_size is None
            else expected_size
        )
        if visual_mode in ("compare", "update"):
            tol_w = STRICT_WINDOW_SIZE_TOLERANCE_PX
            tol_h = STRICT_WINDOW_SIZE_TOLERANCE_PX
        else:
            tol_w = max(
                STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(exp_logical_w * FULL_WINDOW_SIZE_TOLERANCE_FRAC),
            )
            tol_h = max(
                STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(exp_logical_h * FULL_WINDOW_SIZE_TOLERANCE_FRAC),
            )
        if abs(logical_w - exp_logical_w) > tol_w:
            errors.append(
                f"{profile.name}/{scene}: logical width {logical_w} outside expected "
                f"{exp_logical_w} +/- {tol_w} (mode={visual_mode})"
            )
        if abs(logical_h - exp_logical_h) > tol_h:
            errors.append(
                f"{profile.name}/{scene}: logical height {logical_h} outside expected "
                f"{exp_logical_h} +/- {tol_h} (mode={visual_mode})"
            )

    expected_w = round(logical_w * dpr)
    expected_h = round(logical_h * dpr)
    if abs(actual_img.width - expected_w) > WINDOW_CAPTURE_TOLERANCE_PX:
        errors.append(
            f"{profile.name}/{scene}: width {actual_img.width} != expected {expected_w} "
            f"(logical_w={logical_w}, dpr={dpr})"
        )
    if abs(actual_img.height - expected_h) > WINDOW_CAPTURE_TOLERANCE_PX:
        errors.append(
            f"{profile.name}/{scene}: height {actual_img.height} != expected {expected_h} "
            f"(logical_h={logical_h}, dpr={dpr})"
        )
    return (logical_w, logical_h), errors


def update_scene_golden(
    *,
    goldens_dir: Path,
    profile: VisualProfile,
    scene: str,
    png_bytes: bytes,
    actual_img: Image.Image,
    dpr: float,
) -> Path:
    target = golden_path(goldens_dir, profile.name, scene)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(png_bytes)
    write_golden_manifest(
        goldens_dir,
        profile,
        {
            scene: {
                "file": target.name,
                "sha256": hashlib.sha256(png_bytes).hexdigest(),
                "width": actual_img.width,
                "height": actual_img.height,
                "dpr": dpr,
            }
        },
        merge_existing=True,
    )
    return target


def evaluate_visual_scene(
    *,
    client: BridgeClient,
    profile: VisualProfile,
    scene: str,
    locator: dict[str, Any] | None,
    visual_mode: str,
    goldens_dir: Path,
    report_dir: Path,
    visual_always_report: bool,
    recorded_entries: list[VisualReportEntry],
    failures: list[str] | None = None,
    expected_size: tuple[int, int] | None = None,
    collect_masks: bool = True,
    capture_rounds: int = 2,
    capture_delay_ms: int = 50,
) -> tuple[Any, Image.Image, list[MaskRect], float, tuple[int, int]]:
    png_bytes, shot = capture_png(
        client,
        locator=locator,
        rounds=capture_rounds,
        delay_ms=capture_delay_ms,
    )
    dpr = float(shot.get("dpr") or 1.0)
    actual_img = load_rgb_image(png_bytes)

    logical_size, precheck_errors = check_scene_dimensions(
        client,
        profile,
        scene,
        actual_img,
        locator,
        dpr,
        visual_mode=visual_mode,
        expected_size=expected_size,
    )
    stats = analyze_render_sanity(actual_img)
    if stats.non_uniform is not True:
        precheck_errors.append(f"{profile.name}/{scene}: rendered image is uniform: {stats!r}")
    if stats.edge_density <= MIN_EDGE_DENSITY:
        precheck_errors.append(
            f"{profile.name}/{scene}: edge_density {stats.edge_density:.5f} <= {MIN_EDGE_DENSITY}"
        )

    root_locator = WINDOW_ROOT_LOCATOR if locator is None else locator
    masks = collect_dynamic_masks(client, root_locator, dpr) if collect_masks else []
    if precheck_errors:
        msg = "; ".join(precheck_errors)
        entry = VisualReportEntry(
            profile=profile.name,
            scene=scene,
            status="failed",
            dpr=dpr,
            logical_size=logical_size,
            render_stats=stats,
            actual_image=actual_img,
            notes=msg,
            has_report=True,
        )
        write_scene_report(report_dir, entry)
        recorded_entries.append(entry)
        if failures is None:
            raise AssertionError(msg)
        failures.append(msg)
        return stats, actual_img, masks, dpr, logical_size

    if visual_mode == "sanity":
        entry = VisualReportEntry(
            profile=profile.name,
            scene=scene,
            status="sanity",
            dpr=dpr,
            logical_size=logical_size,
            render_stats=stats,
            actual_image=actual_img,
            has_report=visual_always_report,
        )
        recorded_entries.append(entry)
        if visual_always_report:
            write_scene_report(report_dir, entry)
        return stats, actual_img, masks, dpr, logical_size

    if visual_mode == "update":
        update_scene_golden(
            goldens_dir=goldens_dir,
            profile=profile,
            scene=scene,
            png_bytes=png_bytes,
            actual_img=actual_img,
            dpr=dpr,
        )
        entry = VisualReportEntry(
            profile=profile.name,
            scene=scene,
            status="updated",
            dpr=dpr,
            logical_size=logical_size,
            render_stats=stats,
            actual_image=actual_img,
            has_report=visual_always_report,
        )
        recorded_entries.append(entry)
        if visual_always_report:
            write_scene_report(report_dir, entry)
        return stats, actual_img, masks, dpr, logical_size

    if visual_mode != "compare":
        raise AssertionError(f"Unsupported visual_mode: {visual_mode!r}")

    target_golden = golden_path(goldens_dir, profile.name, scene)
    if not target_golden.is_file():
        msg = (
            f"Missing golden image {target_golden} for {profile.name}/{scene}. "
            "Run `make docker-visual-update-goldens` to generate reference baselines."
        )
        entry = VisualReportEntry(
            profile=profile.name,
            scene=scene,
            status="failed",
            dpr=dpr,
            logical_size=logical_size,
            render_stats=stats,
            actual_image=actual_img,
            notes=msg,
            has_report=True,
        )
        write_scene_report(report_dir, entry)
        recorded_entries.append(entry)
        if failures is None:
            raise AssertionError(msg)
        failures.append(msg)
        return stats, actual_img, masks, dpr, logical_size

    golden_img = load_rgb_image(target_golden)
    result, diff_img, masked_img = compare_images(
        golden_img,
        actual_img,
        masks=masks,
        thresholds=CompareThresholds(),
    )
    entry = VisualReportEntry(
        profile=profile.name,
        scene=scene,
        status="passed" if result.passed else "failed",
        dpr=dpr,
        logical_size=logical_size,
        comparison=result,
        render_stats=stats,
        expected_image=golden_img,
        actual_image=actual_img,
        diff_image=diff_img,
        masked_image=masked_img,
        has_report=not result.passed or visual_always_report,
    )
    recorded_entries.append(entry)
    report_file: Path | None = None
    if not result.passed or visual_always_report:
        report_file = write_scene_report(report_dir, entry)
    if not result.passed:
        msg = (
            f"Visual diff failed for {profile.name}/{scene}: "
            f"ssim={result.ssim:.6f}, changed_pixel_ratio={result.changed_pixel_ratio:.6f}, "
            f"changed_pixels={result.changed_pixels}, report={report_file}"
        )
        if failures is None:
            raise AssertionError(msg)
        failures.append(msg)
    return stats, actual_img, masks, dpr, logical_size


def flush_index_report(report_dir: Path, recorded_entries: list[VisualReportEntry]) -> None:
    if recorded_entries:
        write_index_report(report_dir, recorded_entries, merge_existing=True)
