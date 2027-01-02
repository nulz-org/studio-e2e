"""Unit tests for the toolkit-free visual regression engine."""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from visual import (
    DYNAMIC_MASK_UI_IDS,
    VISUAL_PROFILES,
    VISUAL_SEEK_TIME_S,
    VISUAL_STUDIO_VERSION,
    VISUAL_WINDOW_HEIGHT,
    VISUAL_WINDOW_WIDTH,
    CompareThresholds,
    MaskRect,
    VisualReportEntry,
    analyze_render_sanity,
    build_deterministic_replay_csv,
    build_visual_settings_overrides,
    build_visual_workspace,
    compare_images,
    golden_path,
    load_rgb_image,
    mask_from_widget_info,
    write_golden_manifest,
    write_index_report,
    write_scene_report,
)


def _draw_textured_frame(bg: tuple[int, int, int], fg: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (240, 160), bg)
    draw = ImageDraw.Draw(image)
    for x in range(10, 230, 18):
        draw.line([(x, 12), (x, 148)], fill=fg, width=2)
    for idx in range(18):
        shade = (
            (bg[0] + idx * 7) % 256,
            (bg[1] + idx * 11) % 256,
            (bg[2] + idx * 13) % 256,
        )
        draw.rectangle([16 + idx * 11, 24, 24 + idx * 11, 136], fill=shade, outline=fg)
    return image


def test_compare_identical_images_passes_exact() -> None:
    frame = _draw_textured_frame((20, 24, 34), (90, 180, 240))
    buf = io.BytesIO()
    frame.save(buf, format="PNG")

    result, diff_img, masked_img = compare_images(frame, buf.getvalue())

    assert result.passed is True
    assert result.ssim == 1.0
    assert result.changed_pixel_ratio == 0.0
    assert result.changed_pixels == 0
    assert result.unmasked_pixels == frame.width * frame.height
    assert result.total_pixels == frame.width * frame.height
    assert result.max_channel_diff == 0
    assert result.size_mismatch is False
    assert result.reason == "OK"
    assert diff_img.size == frame.size
    assert masked_img.size == frame.size


def test_load_rgb_image_composites_rgba_onto_black(tmp_path: Path) -> None:
    rgba = Image.new("RGBA", (16, 16), (200, 100, 50, 0))
    draw = ImageDraw.Draw(rgba)
    draw.rectangle([4, 4, 11, 11], fill=(200, 100, 50, 255))
    path = tmp_path / "alpha.png"
    rgba.save(path)

    loaded_from_path = load_rgb_image(path)
    loaded_from_img = load_rgb_image(rgba)

    assert loaded_from_path.mode == "RGB"
    assert loaded_from_img.mode == "RGB"
    assert loaded_from_path.getpixel((0, 0)) == (0, 0, 0)
    assert loaded_from_path.getpixel((6, 6)) == (200, 100, 50)
    assert loaded_from_img.getpixel((0, 0)) == (0, 0, 0)
    assert loaded_from_img.getpixel((6, 6)) == (200, 100, 50)


def test_compare_tolerance_within_vs_above() -> None:
    base = _draw_textured_frame((24, 28, 38), (120, 160, 210))
    within = base.copy()
    above = base.copy()
    w_px = within.load()
    a_px = above.load()
    assert w_px is not None and a_px is not None

    for y in range(20, 140):
        for x in range(20, 220):
            pixel = base.getpixel((x, y))
            assert isinstance(pixel, tuple) and len(pixel) == 3
            r, g, b = pixel
            w_px[x, y] = (min(255, r + 3), g, b)
            a_px[x, y] = (min(255, r + 24), g, b)

    thresholds = CompareThresholds(min_ssim=0.95, max_changed_ratio=0.005, channel_tolerance=4)
    res_within, _, _ = compare_images(base, within, thresholds=thresholds)
    res_above, _, _ = compare_images(base, above, thresholds=thresholds)

    assert res_within.passed is True
    assert res_within.changed_pixels == 0
    assert res_within.max_channel_diff == 3

    assert res_above.passed is False
    assert res_above.changed_pixels > 0
    assert res_above.max_channel_diff == 24
    assert "changed pixel ratio" in res_above.reason


def test_compare_dynamic_region_masking() -> None:
    expected = _draw_textured_frame((18, 22, 30), (100, 180, 220))
    actual_inside = expected.copy()
    ImageDraw.Draw(actual_inside).rectangle([10, 10, 69, 49], fill=(255, 0, 255))

    mask = MaskRect(x=10, y=10, w=60, h=40, label="shell.clock.group")
    res_masked, diff_img, overlay_img = compare_images(expected, actual_inside, masks=(mask,))

    assert res_masked.passed is True
    assert res_masked.changed_pixels == 0
    assert res_masked.ssim == 1.0
    assert res_masked.unmasked_pixels == expected.width * expected.height - (60 * 40)
    assert res_masked.masks == (mask,)
    assert diff_img.size == expected.size
    assert overlay_img.size == expected.size

    actual_outside = expected.copy()
    ImageDraw.Draw(actual_outside).rectangle([100, 80, 160, 130], fill=(255, 255, 0))
    res_outside, _, _ = compare_images(expected, actual_outside, masks=(mask,))

    assert res_outside.passed is False
    assert res_outside.changed_pixels > 0


def test_mask_from_widget_info_and_clipping() -> None:
    root = {"global_geometry": {"x": 100, "y": 50, "w": 400, "h": 300}, "visible": True}
    widget = {"global_geometry": {"x": 120, "y": 70, "w": 80, "h": 24}, "visible": True}
    hidden = {"global_geometry": {"x": 120, "y": 70, "w": 80, "h": 24}, "visible": False}
    missing = {"visible": True}

    mask_1x = mask_from_widget_info(widget, root, dpr=1.0, padding=2, label="clock")
    mask_2x = mask_from_widget_info(widget, root, dpr=2.0, padding=2, label="clock")

    assert mask_1x == MaskRect(x=18, y=18, w=84, h=28, label="clock")
    assert mask_2x == MaskRect(x=36, y=36, w=168, h=56, label="clock")
    assert mask_from_widget_info(hidden, root) is None
    assert mask_from_widget_info(missing, root) is None
    assert mask_from_widget_info(widget, {}) is None

    clipped = MaskRect(x=-5, y=10, w=25, h=50, label="edge").clipped(15, 40)
    assert clipped == MaskRect(x=0, y=10, w=15, h=30, label="edge")
    assert MaskRect(x=20, y=0, w=10, h=10).clipped(15, 40) is None


def test_compare_size_mismatch() -> None:
    exp = Image.new("RGB", (100, 80), (10, 20, 30))
    act = Image.new("RGB", (120, 60), (10, 20, 30))

    result, diff_img, masked_img = compare_images(exp, act)

    assert result.passed is False
    assert result.size_mismatch is True
    assert result.ssim == 0.0
    assert result.changed_pixel_ratio == 1.0
    assert result.max_channel_diff == 255
    assert result.expected_size == (100, 80)
    assert result.actual_size == (120, 60)
    assert "Size mismatch" in result.reason
    assert diff_img.size == (228, 80)
    assert masked_img.size == (120, 60)


def test_analyze_render_sanity_uniform_vs_dark_and_day() -> None:
    solid = Image.new("RGB", (120, 80), (15, 18, 24))
    dark = _draw_textured_frame((18, 22, 30), (140, 180, 220))
    day = _draw_textured_frame((235, 240, 246), (40, 50, 70))

    solid_stats = analyze_render_sanity(solid)
    dark_stats = analyze_render_sanity(dark)
    day_stats = analyze_render_sanity(day)

    assert solid_stats.non_uniform is False
    assert solid_stats.unique_colors == 1
    assert solid_stats.edge_density == 0.0

    assert dark_stats.non_uniform is True
    assert day_stats.non_uniform is True
    assert day_stats.mean_luma - dark_stats.mean_luma > 40.0
    assert dark_stats.edge_density > 0.0
    assert day_stats.edge_density > 0.0


def test_report_generation_and_escaping(tmp_path: Path) -> None:
    expected = _draw_textured_frame((20, 24, 34), (90, 180, 240))
    actual = expected.copy()
    ImageDraw.Draw(actual).rectangle([20, 20, 70, 60], fill=(240, 40, 40))
    mask = MaskRect(x=0, y=0, w=20, h=12, label="<script>alert(1)</script>")
    cmp_res, diff_img, masked_img = compare_images(expected, actual, masks=(mask,))
    stats = analyze_render_sanity(actual)

    entry = VisualReportEntry(
        profile="dark_1x",
        scene='overview <unsafe>&"quote"',
        status="failed",
        dpr=1.0,
        logical_size=(VISUAL_WINDOW_WIDTH, VISUAL_WINDOW_HEIGHT),
        comparison=cmp_res,
        render_stats=stats,
        expected_image=expected,
        actual_image=actual,
        diff_image=diff_img,
        masked_image=masked_img,
        notes="Check <b>tag</b> & 'quotes'",
    )
    scene_html_path = write_scene_report(tmp_path, entry)
    index_html_path = write_index_report(tmp_path, [entry])

    assert scene_html_path.is_file()
    assert index_html_path.is_file()
    scene_dir = scene_html_path.parent
    for name in ("expected.png", "actual.png", "diff.png", "masked.png"):
        assert (scene_dir / name).is_file()

    scene_html = scene_html_path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in scene_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in scene_html
    assert "&lt;unsafe&gt;&amp;&quot;quote&quot;" in scene_html
    assert "&lt;b&gt;tag&lt;/b&gt;" in scene_html
    assert "swipe-slider" in scene_html

    index_html = index_html_path.read_text(encoding="utf-8")
    rel_link = f"{scene_dir.name}/report.html"
    assert rel_link in index_html
    assert "Visual Regression Report" in index_html
    assert "&lt;unsafe&gt;&amp;&quot;quote&quot;" in index_html


def test_deterministic_replay_csv(tmp_path: Path) -> None:
    csv_a = build_deterministic_replay_csv(tmp_path / "a.csv")
    csv_b = build_deterministic_replay_csv(tmp_path / "b.csv")

    bytes_a = csv_a.read_bytes()
    bytes_b = csv_b.read_bytes()
    assert bytes_a == bytes_b
    assert b"\r\n" not in bytes_a

    with csv_a.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 200
    assert list(rows[0].keys()) == [
        "time_s",
        "engine_rpm",
        "vehicle_speed_kmh",
        "throttle_pct",
        "engine_load_pct",
        "ignition_timing_deg",
        "afr",
        "coolant_temp_c",
        "intake_air_temp_c",
        "oil_temp_c",
        "stft_pct",
        "ltft_pct",
        "manifold_kpa",
        "battery_v",
    ]
    times = [float(row["time_s"]) for row in rows]
    assert times[0] == 0.0
    assert times[-1] == 19.9
    assert all(times[i] < times[i + 1] for i in range(len(times) - 1))

    wot_rows = [row for row in rows if float(row["throttle_pct"]) > 90.0]
    assert len(wot_rows) >= 90
    rpm_span = float(wot_rows[-1]["engine_rpm"]) - float(wot_rows[0]["engine_rpm"])
    assert rpm_span > 300.0
    speed_span = float(wot_rows[-1]["vehicle_speed_kmh"]) - float(wot_rows[0]["vehicle_speed_kmh"])
    assert speed_span > 80.0

    seek_row = next(row for row in rows if float(row["time_s"]) == VISUAL_SEEK_TIME_S)
    assert float(seek_row["coolant_temp_c"]) > 100.0
    assert float(seek_row["engine_rpm"]) > 6200.0


def test_workspace_settings_and_golden_manifest(tmp_path: Path) -> None:
    assert VISUAL_STUDIO_VERSION == "0.0.0-e2e"
    assert set(VISUAL_PROFILES) == {"dark_1x", "day_1x", "dark_2x", "dark_ui_scale_125"}
    assert VISUAL_PROFILES["dark_2x"].xvfb_geometry == "3200x2000x24"
    assert "shell.clock.group" in DYNAMIC_MASK_UI_IDS

    ws = build_visual_workspace()
    assert ws["version"] == 1
    assert ws["active"] == "tab-visual"
    assert ws["colorMode"] == "significant"
    assert ws["colors"] == {}
    assert ws["virtuals"] == []
    assert len(ws["tabs"]) == 1
    widgets = ws["tabs"][0]["widgets"]
    assert {w["id"] for w in widgets} == {
        "vis-rpm",
        "vis-vss",
        "vis-afr",
        "vis-ect",
        "vis-plot",
        "vis-dyno",
        "vis-bars",
        "vis-table",
    }

    # Verify widgets are disjoint and fill the 28 x 26 grid.
    occupied: set[tuple[int, int]] = set()
    for widget in widgets:
        x, y, w, h = widget["x"], widget["y"], widget["w"], widget["h"]
        assert x >= 0 and y >= 0 and w > 0 and h > 0
        assert x + w <= 28
        assert y + h <= 26
        for gx in range(x, x + w):
            for gy in range(y, y + h):
                assert (gx, gy) not in occupied
                occupied.add((gx, gy))
    assert max(w["y"] + w["h"] for w in widgets) == 26
    rpm_widget = next(w for w in widgets if w["id"] == "vis-rpm")
    assert rpm_widget["options"]["min"] == 0
    assert rpm_widget["options"]["max"] == 8000

    # Mutating returned workspace must not affect subsequent calls.
    ws["tabs"][0]["name"] = "Mutated"
    assert build_visual_workspace()["tabs"][0]["name"] == "Visual Baseline"

    profile = VISUAL_PROFILES["dark_2x"]
    overrides = build_visual_settings_overrides(profile)
    assert overrides["theme"] == "dark"
    assert overrides["ui_scale"] == 1.0
    assert overrides["show_fps_overlay"] is False
    assert overrides["window_geometry"] == ""
    assert overrides["window_state"] == ""
    assert overrides["dock_layout_state"] == ""
    assert overrides["last_rom_path"] == ""
    assert overrides["workspace"]["active"] == "tab-visual"

    assert golden_path(tmp_path, "dark_2x", "overview") == tmp_path / "dark_2x" / "overview.png"
    manifest_path = write_golden_manifest(
        tmp_path,
        profile,
        {"overview": {"sha256": "abc123", "dpr": 2.0, "size": [2880, 1800]}},
    )
    assert manifest_path == tmp_path / "dark_2x" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["profile"]["name"] == "dark_2x"
    assert manifest["profile"]["qt_scale_factor"] == 2
    assert manifest["scenes"]["overview"]["sha256"] == "abc123"

    write_golden_manifest(
        tmp_path,
        profile,
        {"second_scene": {"sha256": "def456", "dpr": 2.0}},
        merge_existing=True,
    )
    merged = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(merged["scenes"]) == {"overview", "second_scene"}
    assert merged["scenes"]["overview"]["sha256"] == "abc123"
    assert merged["scenes"]["second_scene"]["sha256"] == "def456"


def test_write_index_report_merges_across_phases(tmp_path: Path) -> None:
    report_dir = tmp_path / "merged-report"
    img = _draw_textured_frame((20, 24, 34), (90, 180, 240))
    stats = analyze_render_sanity(img)

    entry_1x = VisualReportEntry(
        profile="dark_1x",
        scene="main_replay_stopped",
        status="passed",
        dpr=1.0,
        logical_size=(1440, 900),
        render_stats=stats,
        actual_image=img,
    )
    entry_2x = VisualReportEntry(
        profile="dark_2x",
        scene="main_replay_stopped",
        status="sanity",
        dpr=2.0,
        logical_size=(1440, 900),
        render_stats=stats,
        actual_image=img,
    )

    write_scene_report(report_dir, entry_1x)
    write_index_report(report_dir, [entry_1x])
    write_scene_report(report_dir, entry_2x)
    index_path = write_index_report(report_dir, [entry_2x])

    index_html = index_path.read_text(encoding="utf-8")
    assert "dark_1x / main_replay_stopped" in index_html
    assert "dark_2x / main_replay_stopped" in index_html
    assert "Total scenes: 2" in index_html


def test_compare_fully_masked_fails() -> None:
    expected = Image.new("RGB", (64, 48), (10, 10, 10))
    actual = Image.new("RGB", (64, 48), (250, 250, 250))
    full_mask = MaskRect(x=0, y=0, w=64, h=48, label="full")

    result, _, _ = compare_images(expected, actual, masks=(full_mask,))

    assert result.passed is False
    assert result.ssim == 0.0
    assert result.changed_pixel_ratio == 0.0
    assert result.unmasked_pixels == 0
    assert "masked" in result.reason.lower()


def test_compare_partial_mask_does_not_inflate_ssim() -> None:
    expected = Image.new("RGB", (64, 64), (100, 100, 100))
    draw_exp = ImageDraw.Draw(expected)
    for x in range(0, 20, 4):
        draw_exp.rectangle([x, 0, x + 1, 19], fill=(20, 20, 20))
        draw_exp.rectangle([x + 2, 0, x + 3, 19], fill=(200, 200, 200))

    actual = expected.copy()
    ImageDraw.Draw(actual).rectangle([0, 0, 19, 19], fill=(120, 120, 120))

    # Mask ~90% of the 64x64 frame, leaving only the 20x20 top-left corner unmasked.
    masks = (
        MaskRect(x=20, y=0, w=44, h=64, label="right"),
        MaskRect(x=0, y=20, w=20, h=44, label="bottom"),
    )
    result, _, _ = compare_images(expected, actual, masks=masks)

    assert result.passed is False
    assert result.unmasked_pixels == 20 * 20
    assert result.ssim < 0.85


def test_default_thresholds_catch_60x60_defect_on_1440x900() -> None:
    yy, xx = np.indices((900, 1440))
    base = np.empty((900, 1440, 3), dtype=np.uint8)
    base[..., 0] = (xx * 3 + yy * 5) % 256
    base[..., 1] = (xx * 7 + yy * 2) % 256
    base[..., 2] = (xx * 11 + yy * 3) % 256
    mutated = base.copy()
    patch = mutated[420:480, 690:750]
    mutated[420:480, 690:750] = np.where(patch < 128, 255, 0).astype(np.uint8)

    thresholds = CompareThresholds()
    result, _, _ = compare_images(
        Image.fromarray(base, mode="RGB"),
        Image.fromarray(mutated, mode="RGB"),
        thresholds=thresholds,
    )

    assert result.passed is False
    assert result.changed_pixel_ratio > thresholds.max_changed_ratio


def test_write_index_report_without_scene_html_renders_plain_label(tmp_path: Path) -> None:
    report_dir = tmp_path / "index-only"
    img = _draw_textured_frame((20, 24, 34), (90, 180, 240))
    stats = analyze_render_sanity(img)
    entry = VisualReportEntry(
        profile="dark_1x",
        scene="main_replay_stopped",
        status="passed",
        dpr=1.0,
        logical_size=(1440, 900),
        render_stats=stats,
        actual_image=img,
    )

    index_path = write_index_report(report_dir, [entry])

    index_html = index_path.read_text(encoding="utf-8")
    index_rows = json.loads((report_dir / "index.json").read_text(encoding="utf-8"))
    assert len(index_rows) == 1
    assert index_rows[0]["status"] == "passed"
    assert index_rows[0]["rel_href"] == ""
    assert '<div class="label">Passed</div><div class="value">1</div>' in index_html
    assert "<span>dark_1x / main_replay_stopped</span>" in index_html
    assert "report.html" not in index_html


def test_write_index_report_clears_stale_failed_report_on_pass(tmp_path: Path) -> None:
    report_dir = tmp_path / "stale-cleanup"
    img = _draw_textured_frame((20, 24, 34), (90, 180, 240))
    stats = analyze_render_sanity(img)

    failed_entry = VisualReportEntry(
        profile="dark_2x",
        scene="main_replay_stopped",
        status="failed",
        dpr=2.0,
        logical_size=(1440, 900),
        render_stats=stats,
        actual_image=img,
        notes="previous failure",
        has_report=True,
    )
    failed_report_path = write_scene_report(report_dir, failed_entry)
    failed_index_path = write_index_report(report_dir, [failed_entry])
    scene_dir = failed_report_path.parent
    assert failed_report_path.is_file()
    failed_index_html = failed_index_path.read_text(encoding="utf-8")
    assert f"{scene_dir.name}/report.html" in failed_index_html
    assert '<div class="label">Failed</div><div class="value">1</div>' in failed_index_html

    passed_entry = VisualReportEntry(
        profile="dark_2x",
        scene="main_replay_stopped",
        status="passed",
        dpr=2.0,
        logical_size=(1440, 900),
        render_stats=stats,
        actual_image=img,
        has_report=False,
    )
    index_path = write_index_report(report_dir, [passed_entry], merge_existing=True)

    assert not scene_dir.exists()
    assert not failed_report_path.exists()
    index_rows = json.loads((report_dir / "index.json").read_text(encoding="utf-8"))
    assert len(index_rows) == 1
    assert index_rows[0]["status"] == "passed"
    assert index_rows[0]["rel_href"] == ""
    index_html = index_path.read_text(encoding="utf-8")
    assert "<span>dark_2x / main_replay_stopped</span>" in index_html
    assert "report.html" not in index_html
    assert '<div class="label">Passed</div><div class="value">1</div>' in index_html
    assert '<div class="label">Failed</div><div class="value">0</div>' in index_html


def test_docker_visual_files_are_valid_and_complete() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "Dockerfile.e2e-visual").read_text(encoding="utf-8")
    for token in (
        "FROM ubuntu:24.04",
        "xvfb",
        "openbox",
        "fonts-liberation",
        "fonts-dejavu-core",
        "libxcb-cursor0",
        "libxkbcommon-x11-0",
        "ENV PYTHON_VERSION=",
        "UV_PROJECT_ENVIRONMENT=/opt/nulz-e2e-venv",
        "uv sync --frozen --no-dev --no-install-project",
        "/tmp/.X11-unix",  # noqa: S108
        "NULZ_E2E_VISUAL_DOCKER=1",
        "/etc/fonts/local.conf",
    ):
        assert token in dockerfile, f"Missing {token!r} in Dockerfile.e2e-visual"

    local_conf_path = repo_root / "docker" / "local.conf"
    tree = ET.parse(local_conf_path)  # noqa: S314
    assert tree.getroot().tag == "fontconfig"
    local_conf_text = local_conf_path.read_text(encoding="utf-8")
    assert "Liberation Sans" in local_conf_text
    assert "DejaVu Sans Mono" in local_conf_text

    run_script = repo_root / "docker" / "run-visual.sh"
    script_text = run_script.read_text(encoding="utf-8")
    assert "1600x1000x24" in script_text
    assert "3200x2000x24" in script_text
    assert "2880x1800x24" not in script_text
    for token in (
        "window id #",
        "wm_ready",
        "visual_hidpi",
        "--visual-append-report",
        "--frozen",
        "--no-sync",
    ):
        assert token in script_text, f"Missing {token!r} in docker/run-visual.sh"
    if sys.platform != "win32":
        proc = subprocess.run(
            ["bash", "-n", str(run_script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"

    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    for token in ("DOCKER_PLATFORM ?= linux/amd64", "--platform", "--user"):
        assert token in makefile, f"Missing {token!r} in Makefile"
