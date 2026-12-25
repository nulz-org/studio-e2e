"""Toolkit-free image comparison and render sanity checks for visual regression."""

from __future__ import annotations

import io
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
from skimage.metrics import structural_similarity

_MASK_COLOR = (56, 189, 248)  # #38bdf8 cyan
_MASK_FILL_ALPHA = 72
_SIZE_MISMATCH_BG = (160, 24, 24)
_SIZE_MISMATCH_GAP = 8
_NEUTRAL_SSIM_FILL = 128
_EDGE_GRADIENT_THRESHOLD = 12.0
_UNIQUE_COLOR_DOWNSAMPLE_PIXELS = 2_000_000


@dataclass(frozen=True)
class MaskRect:
    """Axis-aligned pixel rectangle excluded from visual comparison."""

    x: int
    y: int
    w: int
    h: int
    label: str = ""

    def clipped(self, width: int, height: int) -> MaskRect | None:
        """Clip this rectangle to [0, width) x [0, height), or return None if empty."""
        if width <= 0 or height <= 0:
            return None
        x0 = max(0, int(self.x))
        y0 = max(0, int(self.y))
        x1 = min(int(width), int(self.x) + int(self.w))
        y1 = min(int(height), int(self.y) + int(self.h))
        if x1 <= x0 or y1 <= y0:
            return None
        return MaskRect(x=x0, y=y0, w=x1 - x0, h=y1 - y0, label=self.label)


@dataclass(frozen=True)
class CompareThresholds:
    """Acceptance thresholds for perceptual and per-pixel image comparison."""

    min_ssim: float = 0.998
    max_changed_ratio: float = 0.0015
    channel_tolerance: int = 4


@dataclass(frozen=True)
class ComparisonResult:
    """Structured result of comparing a captured image against a baseline."""

    passed: bool
    ssim: float
    changed_pixel_ratio: float
    changed_pixels: int
    unmasked_pixels: int
    total_pixels: int
    max_channel_diff: int
    size_mismatch: bool
    expected_size: tuple[int, int]
    actual_size: tuple[int, int]
    masks: tuple[MaskRect, ...]
    thresholds: CompareThresholds
    reason: str


@dataclass(frozen=True)
class RenderStats:
    """Structural render sanity statistics derived from a captured RGB frame."""

    width: int
    height: int
    mean_luma: float
    std_luma: float
    unique_colors: int
    non_uniform: bool
    edge_density: float


def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image.copy()
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    return image.convert("RGB")


def load_rgb_image(source: Image.Image | Path | bytes) -> Image.Image:
    """Load a PIL image, file path, or raw encoded image bytes as an RGB image."""
    if isinstance(source, Image.Image):
        return _to_rgb(source)
    if isinstance(source, Path):
        with Image.open(source) as opened:
            opened.load()
            return _to_rgb(opened)
    if isinstance(source, bytes):
        with Image.open(io.BytesIO(source)) as opened:
            opened.load()
            return _to_rgb(opened)
    raise TypeError(f"Unsupported image source type: {type(source).__name__}")


def _extract_geometry(info: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    geom = info.get("global_geometry")
    if not isinstance(geom, Mapping):
        return None
    values: list[float] = []
    for key in ("x", "y", "w", "h"):
        raw = geom.get(key)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        val = float(raw)
        if not math.isfinite(val):
            return None
        values.append(val)
    return values[0], values[1], values[2], values[3]


def mask_from_widget_info(
    widget_info: Mapping[str, Any],
    root_info: Mapping[str, Any],
    *,
    dpr: float = 1.0,
    padding: int = 2,
    label: str = "",
) -> MaskRect | None:
    """Convert widget global geometry into a root-relative scaled MaskRect."""
    if widget_info.get("visible") is False:
        return None
    if not math.isfinite(dpr) or dpr <= 0.0:
        return None
    widget_geom = _extract_geometry(widget_info)
    root_geom = _extract_geometry(root_info)
    if widget_geom is None or root_geom is None:
        return None
    wx, wy, ww, wh = widget_geom
    rx, ry, _rw, _rh = root_geom
    if ww <= 0.0 or wh <= 0.0:
        return None
    pad = max(0, round(padding * dpr))
    x0 = round((wx - rx) * dpr) - pad
    y0 = round((wy - ry) * dpr) - pad
    x1 = round((wx - rx + ww) * dpr) + pad
    y1 = round((wy - ry + wh) * dpr) + pad
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return None
    return MaskRect(x=x0, y=y0, w=w, h=h, label=label)


def _build_size_mismatch_diff(expected: Image.Image, actual: Image.Image) -> Image.Image:
    width = expected.width + actual.width + _SIZE_MISMATCH_GAP
    height = max(expected.height, actual.height)
    canvas = Image.new("RGB", (width, height), _SIZE_MISMATCH_BG)
    canvas.paste(expected, (0, 0))
    canvas.paste(actual, (expected.width + _SIZE_MISMATCH_GAP, 0))
    return canvas


def _compute_ssim(
    exp_arr: np.ndarray,
    act_arr: np.ndarray,
    unmasked: np.ndarray,
    *,
    changed_pixels: int,
    max_channel_diff: int,
    unmasked_pixels: int,
) -> float:
    if unmasked_pixels == 0:
        return 0.0
    if max_channel_diff == 0:
        return 1.0
    height, width = unmasked.shape
    min_dim = min(height, width)
    if min_dim < 3:
        return 1.0 if changed_pixels == 0 else 0.0
    win_size = 7 if min_dim >= 7 else (min_dim if min_dim % 2 == 1 else min_dim - 1)
    exp_ssim = exp_arr.copy()
    act_ssim = act_arr.copy()
    exp_ssim[~unmasked] = _NEUTRAL_SSIM_FILL
    act_ssim[~unmasked] = _NEUTRAL_SSIM_FILL
    _, ssim_map = structural_similarity(
        exp_ssim,
        act_ssim,
        channel_axis=-1,
        data_range=255,
        win_size=win_size,
        full=True,
    )
    mean_ssim = float(np.asarray(ssim_map)[unmasked].mean())
    return float(max(-1.0, min(1.0, mean_ssim)))


def _build_diff_heatmap(
    act_arr: np.ndarray,
    abs_diff: np.ndarray,
    changed_mask: np.ndarray,
    masks: Sequence[MaskRect],
) -> Image.Image:
    heat = (act_arr.astype(np.float32) * 0.35).astype(np.uint8)
    if np.any(changed_mask):
        severity = np.clip(abs_diff[changed_mask].astype(np.float32) / 255.0, 0.0, 1.0)
        heat[changed_mask, 0] = 255
        heat[changed_mask, 1] = np.clip(48.0 + severity * 192.0, 0.0, 255.0).astype(np.uint8)
        heat[changed_mask, 2] = 16
    diff_img = Image.fromarray(heat, mode="RGB")
    if masks:
        draw = ImageDraw.Draw(diff_img)
        for rect in masks:
            draw.rectangle(
                [rect.x, rect.y, rect.x + rect.w - 1, rect.y + rect.h - 1],
                outline=_MASK_COLOR,
                width=1,
            )
    return diff_img


def _build_masked_overlay(act_img: Image.Image, masks: Sequence[MaskRect]) -> Image.Image:
    if not masks:
        return act_img.copy()
    base = act_img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    fill = (*_MASK_COLOR, _MASK_FILL_ALPHA)
    outline = (*_MASK_COLOR, 255)
    for rect in masks:
        draw.rectangle(
            [rect.x, rect.y, rect.x + rect.w - 1, rect.y + rect.h - 1],
            fill=fill,
            outline=outline,
            width=1,
        )
    return Image.alpha_composite(base, overlay).convert("RGB")


def compare_images(
    expected: Image.Image | Path | bytes,
    actual: Image.Image | Path | bytes,
    *,
    masks: Sequence[MaskRect] = (),
    thresholds: CompareThresholds = CompareThresholds(),
) -> tuple[ComparisonResult, Image.Image, Image.Image]:
    """Compare expected and actual images, returning metrics, diff heatmap, and mask overlay."""
    exp_img = load_rgb_image(expected)
    act_img = load_rgb_image(actual)

    if exp_img.size != act_img.size:
        total = max(exp_img.width * exp_img.height, act_img.width * act_img.height)
        result = ComparisonResult(
            passed=False,
            ssim=0.0,
            changed_pixel_ratio=1.0,
            changed_pixels=total,
            unmasked_pixels=total,
            total_pixels=total,
            max_channel_diff=255,
            size_mismatch=True,
            expected_size=exp_img.size,
            actual_size=act_img.size,
            masks=(),
            thresholds=thresholds,
            reason=f"Size mismatch: expected {exp_img.size}, actual {act_img.size}",
        )
        return result, _build_size_mismatch_diff(exp_img, act_img), act_img.copy()

    width, height = exp_img.size
    applied_masks = tuple(
        clipped for rect in masks if (clipped := rect.clipped(width, height)) is not None
    )

    unmasked = np.ones((height, width), dtype=bool)
    for rect in applied_masks:
        unmasked[rect.y : rect.y + rect.h, rect.x : rect.x + rect.w] = False

    exp_arr = np.asarray(exp_img, dtype=np.uint8)
    act_arr = np.asarray(act_img, dtype=np.uint8)
    abs_diff = np.max(np.abs(exp_arr.astype(np.int16) - act_arr.astype(np.int16)), axis=-1)
    changed_mask = (abs_diff > thresholds.channel_tolerance) & unmasked

    total_pixels = width * height
    unmasked_pixels = int(np.count_nonzero(unmasked))
    changed_pixels = int(np.count_nonzero(changed_mask))
    changed_pixel_ratio = (changed_pixels / unmasked_pixels) if unmasked_pixels > 0 else 0.0
    max_channel_diff = int(abs_diff[unmasked].max()) if unmasked_pixels > 0 else 0

    if unmasked_pixels == 0:
        ssim = 0.0
        passed = False
        reason = "All pixels are masked (unmasked_pixels == 0)"
    else:
        ssim = _compute_ssim(
            exp_arr,
            act_arr,
            unmasked,
            changed_pixels=changed_pixels,
            max_channel_diff=max_channel_diff,
            unmasked_pixels=unmasked_pixels,
        )

        ssim_ok = ssim >= thresholds.min_ssim
        ratio_ok = changed_pixel_ratio <= thresholds.max_changed_ratio
        passed = ssim_ok and ratio_ok
        if passed:
            reason = "OK"
        else:
            failures: list[str] = []
            if not ssim_ok:
                failures.append(f"SSIM {ssim:.6f} < {thresholds.min_ssim:.6f}")
            if not ratio_ok:
                failures.append(
                    f"changed pixel ratio {changed_pixel_ratio:.6f} > "
                    f"{thresholds.max_changed_ratio:.6f}"
                )
            reason = "; ".join(failures)

    result = ComparisonResult(
        passed=passed,
        ssim=ssim,
        changed_pixel_ratio=changed_pixel_ratio,
        changed_pixels=changed_pixels,
        unmasked_pixels=unmasked_pixels,
        total_pixels=total_pixels,
        max_channel_diff=max_channel_diff,
        size_mismatch=False,
        expected_size=exp_img.size,
        actual_size=act_img.size,
        masks=applied_masks,
        thresholds=thresholds,
        reason=reason,
    )
    diff_heatmap = _build_diff_heatmap(act_arr, abs_diff, changed_mask, applied_masks)
    masked_overlay = _build_masked_overlay(act_img, applied_masks)
    return result, diff_heatmap, masked_overlay


def analyze_render_sanity(image: Image.Image | Path | bytes) -> RenderStats:
    """Compute luma distribution, color diversity, and edge density sanity metrics."""
    rgb = load_rgb_image(image)
    arr = np.asarray(rgb, dtype=np.uint8)
    height, width = arr.shape[:2]
    total_pixels = width * height

    luma = (
        0.299 * arr[:, :, 0].astype(np.float64)
        + 0.587 * arr[:, :, 1].astype(np.float64)
        + 0.114 * arr[:, :, 2].astype(np.float64)
    )
    mean_luma = float(luma.mean()) if total_pixels > 0 else 0.0
    std_luma = float(luma.std()) if total_pixels > 0 else 0.0

    sample = arr[::2, ::2] if total_pixels > _UNIQUE_COLOR_DOWNSAMPLE_PIXELS else arr
    packed = (
        (sample[:, :, 0].astype(np.uint32) << 16)
        | (sample[:, :, 1].astype(np.uint32) << 8)
        | sample[:, :, 2].astype(np.uint32)
    )
    unique_colors = int(np.unique(packed).size)

    edge_mask = np.zeros((height, width), dtype=bool)
    if width > 1:
        edge_mask[:, :-1] |= np.abs(luma[:, 1:] - luma[:, :-1]) > _EDGE_GRADIENT_THRESHOLD
    if height > 1:
        edge_mask[:-1, :] |= np.abs(luma[1:, :] - luma[:-1, :]) > _EDGE_GRADIENT_THRESHOLD
    edge_density = float(np.count_nonzero(edge_mask) / total_pixels) if total_pixels > 0 else 0.0

    non_uniform = bool((std_luma > 3.0) and (unique_colors > 16))
    return RenderStats(
        width=width,
        height=height,
        mean_luma=mean_luma,
        std_luma=std_luma,
        unique_colors=unique_colors,
        non_uniform=non_uniform,
        edge_density=edge_density,
    )


__all__ = [
    "CompareThresholds",
    "ComparisonResult",
    "MaskRect",
    "RenderStats",
    "analyze_render_sanity",
    "compare_images",
    "load_rgb_image",
    "mask_from_widget_info",
]
