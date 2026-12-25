"""Toolkit-free visual regression comparison, reporting, and scene helpers."""

from __future__ import annotations

from visual.comparator import (
    CompareThresholds,
    ComparisonResult,
    MaskRect,
    RenderStats,
    analyze_render_sanity,
    compare_images,
    load_rgb_image,
    mask_from_widget_info,
)
from visual.report import (
    VisualReportEntry,
    write_index_report,
    write_scene_report,
)
from visual.scenes import (
    DYNAMIC_MASK_E2E_IDS,
    VISUAL_PROFILES,
    VISUAL_SEEK_TIME_S,
    VISUAL_STUDIO_VERSION,
    VISUAL_WINDOW_HEIGHT,
    VISUAL_WINDOW_WIDTH,
    VisualProfile,
    build_deterministic_replay_csv,
    build_visual_settings_overrides,
    build_visual_workspace,
    golden_path,
    write_golden_manifest,
)

__all__ = [
    "DYNAMIC_MASK_E2E_IDS",
    "VISUAL_PROFILES",
    "VISUAL_SEEK_TIME_S",
    "VISUAL_STUDIO_VERSION",
    "VISUAL_WINDOW_HEIGHT",
    "VISUAL_WINDOW_WIDTH",
    "CompareThresholds",
    "ComparisonResult",
    "MaskRect",
    "RenderStats",
    "VisualProfile",
    "VisualReportEntry",
    "analyze_render_sanity",
    "build_deterministic_replay_csv",
    "build_visual_settings_overrides",
    "build_visual_workspace",
    "compare_images",
    "golden_path",
    "load_rgb_image",
    "mask_from_widget_info",
    "write_golden_manifest",
    "write_index_report",
    "write_scene_report",
]
