"""Live E2E visual regression and render sanity suite for nulz studio."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from PIL import Image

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
    VISUAL_PROFILES,
    VISUAL_SEEK_TIME_S,
    VISUAL_STUDIO_VERSION,
    VisualProfile,
    build_deterministic_replay_csv,
    build_visual_settings_overrides,
    golden_path,
    write_golden_manifest,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e, pytest.mark.visual]

_WINDOW_ROOT_LOCATOR: dict[str, str] = {"ui_id": "shell.window"}
_CANVAS_LOCATOR: dict[str, str] = {"ui_id": "workspace.canvas"}
_CHROME_BAR_UI_IDS: tuple[str, ...] = ("tabs.bar", "status.bar", "shell.toolbar.main")
_REPLAY_SEEK_TOLERANCE_S = 0.15
_MIN_EDGE_DENSITY = 0.005
_FULL_WINDOW_SIZE_TOLERANCE_FRAC = 0.05
_STRICT_WINDOW_SIZE_TOLERANCE_PX = 2
_WINDOW_CAPTURE_TOLERANCE_PX = 2
_XDPYINFO_DIMENSIONS_RE = re.compile(r"dimensions:\s+(\d+)x(\d+)\s+pixels")


def _query_x11_screen_size() -> tuple[int, int] | None:
    try:
        proc = subprocess.run(
            ["xdpyinfo"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = _XDPYINFO_DIMENSIONS_RE.search(proc.stdout)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_for_paused_replay(
    mcp: Any,
    *,
    target_s: float,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_replay: dict[str, Any] = {}
    while True:
        payload = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "replay"}))
        replay = payload.get("replay")
        if isinstance(replay, dict):
            last_replay = replay
            pos = replay.get("position_s")
            if (
                replay.get("active") is True
                and replay.get("phase") == "paused"
                and isinstance(pos, (int, float))
                and not isinstance(pos, bool)
                and abs(float(pos) - target_s) <= _REPLAY_SEEK_TOLERANCE_S
            ):
                return replay
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout_s:.1f}s waiting for paused replay at "
                f"{target_s:.2f}s; last_replay={last_replay!r}"
            )
        time.sleep(0.05)


def _launch_visual_profile(
    studio_launcher: Callable[..., StudioSession],
    profile: VisualProfile,
    replay_csv: Path,
) -> StudioSession:
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides=build_visual_settings_overrides(profile),
        extra_env={
            "NULZ_VERSION": VISUAL_STUDIO_VERSION,
            "QT_SCALE_FACTOR": str(profile.qt_scale_factor),
        },
    )
    session.client.set_window_size(profile.window_width, profile.window_height, x=0, y=0)

    mcp = session.mcp_http()
    mcp.initialize()
    _parse_mcp_json(
        mcp.call_tool(
            "control_replay",
            {
                "action": "open",
                "path": str(replay_csv),
                "paused": True,
                "seek_s": VISUAL_SEEK_TIME_S,
                "loop": False,
            },
        )
    )
    _wait_for_paused_replay(mcp, target_s=VISUAL_SEEK_TIME_S)

    session.client.clear_focus()
    session.client.process_events(rounds=4, delay_ms=350)
    return session


def _ensure_channels_dock_open(client: BridgeClient) -> None:
    state = client.get_state()
    channels_state = state.get("dock_states", {}).get("channels")
    assert isinstance(channels_state, dict), f"Missing channels dock in dock_states: {state!r}"
    if not bool(channels_state.get("visible")):
        client.click({"ui_id": "dock.rail_tab.channels"})
        client.wait_for_state(
            lambda s: bool(s.get("dock_states", {}).get("channels", {}).get("visible")),
            description="channels dock opened",
        )
    client.clear_focus()
    client.process_events(rounds=4, delay_ms=600)


def _collect_dynamic_masks(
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


def _capture_png(
    client: BridgeClient,
    locator: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    client.clear_focus()
    client.process_events(rounds=2, delay_ms=50)
    shot = client.screenshot(locator=locator)
    encoded = shot.get("png_b64") or shot.get("data_b64")
    if not isinstance(encoded, str) or not encoded:
        raise AssertionError(f"Bridge screenshot did not return PNG payload: {shot!r}")
    return base64.b64decode(encoded), shot


def _check_dimensions(
    client: BridgeClient,
    profile: VisualProfile,
    scene: str,
    actual_img: Image.Image,
    locator: dict[str, Any] | None,
    dpr: float,
    *,
    visual_mode: str,
) -> tuple[tuple[int, int], list[str]]:
    target_locator = _WINDOW_ROOT_LOCATOR if locator is None else locator
    geom = client.get_widget_info(target_locator)["geometry"]
    logical_w = int(geom["w"])
    logical_h = int(geom["h"])
    errors: list[str] = []

    if locator is None:
        if visual_mode in ("compare", "update"):
            tol_w = _STRICT_WINDOW_SIZE_TOLERANCE_PX
            tol_h = _STRICT_WINDOW_SIZE_TOLERANCE_PX
        else:
            tol_w = max(
                _STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(profile.window_width * _FULL_WINDOW_SIZE_TOLERANCE_FRAC),
            )
            tol_h = max(
                _STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(profile.window_height * _FULL_WINDOW_SIZE_TOLERANCE_FRAC),
            )
        if abs(logical_w - profile.window_width) > tol_w:
            errors.append(
                f"{profile.name}/{scene}: logical width {logical_w} outside expected "
                f"{profile.window_width} +/- {tol_w} (mode={visual_mode})"
            )
        if abs(logical_h - profile.window_height) > tol_h:
            errors.append(
                f"{profile.name}/{scene}: logical height {logical_h} outside expected "
                f"{profile.window_height} +/- {tol_h} (mode={visual_mode})"
            )

    expected_w = round(logical_w * dpr)
    expected_h = round(logical_h * dpr)
    if abs(actual_img.width - expected_w) > _WINDOW_CAPTURE_TOLERANCE_PX:
        errors.append(
            f"{profile.name}/{scene}: width {actual_img.width} != expected {expected_w} "
            f"(logical_w={logical_w}, dpr={dpr})"
        )
    if abs(actual_img.height - expected_h) > _WINDOW_CAPTURE_TOLERANCE_PX:
        errors.append(
            f"{profile.name}/{scene}: height {actual_img.height} != expected {expected_h} "
            f"(logical_h={logical_h}, dpr={dpr})"
        )
    return (logical_w, logical_h), errors


def _load_existing_manifest_scenes(
    goldens_dir: Path, profile_name: str
) -> dict[str, dict[str, Any]]:
    manifest_file = goldens_dir / profile_name / "manifest.json"
    if not manifest_file.is_file():
        return {}
    try:
        doc = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    scenes = doc.get("scenes") if isinstance(doc, dict) else None
    if not isinstance(scenes, dict):
        return {}
    return {str(k): dict(v) for k, v in scenes.items() if isinstance(v, dict)}


def _update_golden(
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

    scenes = _load_existing_manifest_scenes(goldens_dir, profile.name)
    scenes[scene] = {
        "file": target.name,
        "sha256": hashlib.sha256(png_bytes).hexdigest(),
        "width": actual_img.width,
        "height": actual_img.height,
        "dpr": dpr,
    }
    write_golden_manifest(goldens_dir, profile, scenes)
    return target


def _evaluate_scene(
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
) -> tuple[Any, Image.Image, list[MaskRect], float]:
    png_bytes, shot = _capture_png(client, locator=locator)
    dpr = float(shot.get("dpr") or 1.0)
    actual_img = load_rgb_image(png_bytes)

    logical_size, precheck_errors = _check_dimensions(
        client,
        profile,
        scene,
        actual_img,
        locator,
        dpr,
        visual_mode=visual_mode,
    )
    stats = analyze_render_sanity(actual_img)
    if stats.non_uniform is not True:
        precheck_errors.append(f"{profile.name}/{scene}: rendered image is uniform: {stats!r}")
    if stats.edge_density <= _MIN_EDGE_DENSITY:
        precheck_errors.append(
            f"{profile.name}/{scene}: edge_density {stats.edge_density:.5f} <= {_MIN_EDGE_DENSITY}"
        )

    root_locator = _WINDOW_ROOT_LOCATOR if locator is None else locator
    masks = _collect_dynamic_masks(client, root_locator, dpr)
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
        return stats, actual_img, masks, dpr

    target_golden = golden_path(goldens_dir, profile.name, scene)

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
        return stats, actual_img, masks, dpr

    if visual_mode == "update":
        _update_golden(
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
        return stats, actual_img, masks, dpr

    if visual_mode != "compare":
        raise AssertionError(f"Unsupported visual_mode: {visual_mode!r}")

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
        return stats, actual_img, masks, dpr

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
    return stats, actual_img, masks, dpr


def _pick_unmasked_block(
    width: int,
    height: int,
    masks: list[MaskRect],
    *,
    block_size: int = 60,
) -> tuple[int, int]:
    def _overlaps(x0: int, y0: int) -> bool:
        x1 = x0 + block_size
        y1 = y0 + block_size
        for mask in masks:
            mx0 = int(mask.x)
            my0 = int(mask.y)
            mx1 = mx0 + int(mask.w)
            my1 = my0 + int(mask.h)
            if x0 < mx1 and x1 > mx0 and y0 < my1 and y1 > my0:
                return True
        return False

    center_x = max(0, (width - block_size) // 2)
    center_y = max(0, (height - block_size) // 2)
    if not _overlaps(center_x, center_y):
        return center_x, center_y

    for y0 in range(0, max(1, height - block_size + 1), 20):
        for x0 in range(0, max(1, width - block_size + 1), 20):
            if not _overlaps(x0, y0):
                return x0, y0
    raise AssertionError(
        f"Could not locate an unmasked {block_size}x{block_size} region in {width}x{height}"
    )


def _flush_index_report(report_dir: Path, recorded_entries: list[VisualReportEntry]) -> None:
    if recorded_entries:
        write_index_report(report_dir, recorded_entries)


def test_visual_dark_1x_and_day_1x_baselines(
    studio_launcher: Callable[..., StudioSession],
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []
    main_stats: dict[str, Any] = {}
    canvas_stats: dict[str, Any] = {}

    try:
        for profile_name in ("dark_1x", "day_1x"):
            profile = VISUAL_PROFILES[profile_name]
            session = _launch_visual_profile(studio_launcher, profile, replay_csv)
            stats_main, img_main, masks_main, _ = _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="main_replay_stopped",
                locator=None,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            main_stats[profile_name] = stats_main

            if profile_name == "dark_1x":
                cap2_bytes, _ = _capture_png(session.client, locator=None)
                cap2_img = load_rgb_image(cap2_bytes)
                det_result, _, _ = compare_images(
                    img_main,
                    cap2_img,
                    masks=masks_main,
                    thresholds=CompareThresholds(),
                )
                assert det_result.passed is True, f"Determinism check failed: {det_result!r}"
                assert det_result.ssim >= 0.999, (
                    f"Expected ssim >= 0.999, got {det_result.ssim:.6f}"
                )
                assert det_result.changed_pixel_ratio <= 0.001, (
                    "Expected changed_pixel_ratio <= 0.001, "
                    f"got {det_result.changed_pixel_ratio:.6f}"
                )

            stats_canvas, _, _, _ = _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="workspace_canvas",
                locator=_CANVAS_LOCATOR,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            canvas_stats[profile_name] = stats_canvas

            _ensure_channels_dock_open(session.client)
            _evaluate_scene(
                client=session.client,
                profile=profile,
                scene="channels_dock_open",
                locator=None,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
            )
            if profile_name == "dark_1x":
                session.stop(force=True)

        assert (main_stats["day_1x"].mean_luma - main_stats["dark_1x"].mean_luma) > 35.0, (
            f"day_1x main_replay_stopped mean_luma ({main_stats['day_1x'].mean_luma:.2f}) "
            f"not substantially brighter than dark_1x ({main_stats['dark_1x'].mean_luma:.2f})"
        )
        assert (canvas_stats["day_1x"].mean_luma - canvas_stats["dark_1x"].mean_luma) > 35.0, (
            f"day_1x workspace_canvas mean_luma ({canvas_stats['day_1x'].mean_luma:.2f}) "
            f"not substantially brighter than dark_1x ({canvas_stats['dark_1x'].mean_luma:.2f})"
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


@pytest.mark.visual_hidpi
def test_visual_dark_2x_hidpi(
    studio_launcher: Callable[..., StudioSession],
    qpa_platform: str | None,
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    profile = VISUAL_PROFILES["dark_2x"]
    is_x11_backend = qpa_platform == "xcb" or (
        qpa_platform is None and bool(os.environ.get("DISPLAY"))
    )
    if visual_mode == "sanity" and is_x11_backend:
        screen_size = _query_x11_screen_size()
        required_w = profile.window_width * profile.qt_scale_factor
        required_h = profile.window_height * profile.qt_scale_factor
        if screen_size is not None and (screen_size[0] < required_w or screen_size[1] < required_h):
            skip_reason = (
                f"X11 screen {screen_size[0]}x{screen_size[1]} is smaller than required HiDPI "
                f"window {required_w}x{required_h}; run with 3200x2000x24 Xvfb geometry or "
                '-m "not visual_hidpi".'
            )
            pytest.skip(skip_reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    session = _launch_visual_profile(studio_launcher, profile, replay_csv)
    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []

    try:
        state = session.client.get_state()
        state_dpr = float(state.get("dpr") or 1.0)
        assert state_dpr >= 2.0, f"Expected HiDPI state dpr >= 2.0, got {state_dpr!r}"

        _, img_main, _, shot_dpr = _evaluate_scene(
            client=session.client,
            profile=profile,
            scene="main_replay_stopped",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert shot_dpr >= 2.0, f"Expected HiDPI screenshot dpr >= 2.0, got {shot_dpr!r}"
        if visual_mode in ("compare", "update"):
            expected_w = round(profile.window_width * shot_dpr)
            expected_h = round(profile.window_height * shot_dpr)
            strict_px_tol = max(
                _STRICT_WINDOW_SIZE_TOLERANCE_PX,
                round(_STRICT_WINDOW_SIZE_TOLERANCE_PX * shot_dpr),
            )
            assert abs(img_main.width - expected_w) <= strict_px_tol, (
                f"Expected HiDPI width {expected_w} +/- {strict_px_tol}, "
                f"got {img_main.width} (dpr={shot_dpr})"
            )
            assert abs(img_main.height - expected_h) <= strict_px_tol, (
                f"Expected HiDPI height {expected_h} +/- {strict_px_tol}, "
                f"got {img_main.height} (dpr={shot_dpr})"
            )
        else:
            assert img_main.width >= round(profile.window_width * shot_dpr * 0.95)
            assert img_main.height >= round(profile.window_height * shot_dpr * 0.95)

        _evaluate_scene(
            client=session.client,
            profile=profile,
            scene="workspace_canvas",
            locator=_CANVAS_LOCATOR,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


def test_visual_ui_scale_125(
    studio_launcher: Callable[..., StudioSession],
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    base_profile = VISUAL_PROFILES["dark_1x"]
    scaled_profile = VISUAL_PROFILES["dark_ui_scale_125"]

    base_session = _launch_visual_profile(studio_launcher, base_profile, replay_csv)
    base_heights = {
        uid: int(base_session.client.get_widget_info({"ui_id": uid})["geometry"]["h"])
        for uid in _CHROME_BAR_UI_IDS
    }
    base_session.stop(force=True)

    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []
    scaled_session = _launch_visual_profile(studio_launcher, scaled_profile, replay_csv)

    try:
        scaled_state = scaled_session.client.get_state()
        assert scaled_state.get("ui_scale") == pytest.approx(1.25, abs=0.01)

        scaled_heights = {
            uid: int(scaled_session.client.get_widget_info({"ui_id": uid})["geometry"]["h"])
            for uid in _CHROME_BAR_UI_IDS
        }
        grown_bars = [uid for uid in _CHROME_BAR_UI_IDS if scaled_heights[uid] > base_heights[uid]]
        assert len(grown_bars) >= 2, (
            f"Expected at least two chrome bars to grow at ui_scale=1.25; "
            f"base={base_heights!r}, scaled={scaled_heights!r}"
        )
        sum_100 = sum(base_heights.values())
        sum_125 = sum(scaled_heights.values())
        assert sum_125 > sum_100 * 1.12, (
            f"Expected total chrome height at 1.25 ({sum_125}) > 1.12 * baseline ({sum_100})"
        )

        _evaluate_scene(
            client=scaled_session.client,
            profile=scaled_profile,
            scene="main_replay_stopped",
            locator=None,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        _evaluate_scene(
            client=scaled_session.client,
            profile=scaled_profile,
            scene="workspace_canvas",
            locator=_CANVAS_LOCATOR,
            visual_mode=visual_mode,
            goldens_dir=visual_goldens_dir,
            report_dir=visual_report_dir,
            visual_always_report=visual_always_report,
            recorded_entries=recorded_entries,
            failures=failures,
        )
        assert not failures, "\n".join(failures)
    finally:
        _flush_index_report(visual_report_dir, recorded_entries)


def test_visual_compare_and_html_diff_report_end_to_end(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = tmp_path / "deterministic_replay.csv"
    build_deterministic_replay_csv(replay_csv)

    profile = VISUAL_PROFILES["dark_1x"]
    session = _launch_visual_profile(studio_launcher, profile, replay_csv)

    goldens_dir = tmp_path / "goldens"
    report_dir = tmp_path / "report"
    scene = "workspace_canvas"
    golden_file = golden_path(goldens_dir, profile.name, scene)
    golden_file.parent.mkdir(parents=True, exist_ok=True)

    cap1_bytes, shot1 = _capture_png(session.client, locator=_CANVAS_LOCATOR)
    golden_file.write_bytes(cap1_bytes)
    golden_img = load_rgb_image(golden_file)
    dpr = float(shot1.get("dpr") or 1.0)
    canvas_geom = session.client.get_widget_info(_CANVAS_LOCATOR)["geometry"]
    logical_size = (int(canvas_geom["w"]), int(canvas_geom["h"]))
    masks = _collect_dynamic_masks(session.client, _CANVAS_LOCATOR, dpr)

    cap2_bytes, _ = _capture_png(session.client, locator=_CANVAS_LOCATOR)
    cap2_img = load_rgb_image(cap2_bytes)

    pass_result, _, _ = compare_images(
        golden_img,
        cap2_img,
        masks=masks,
        thresholds=CompareThresholds(),
    )
    assert pass_result.passed is True, f"Live canvas re-capture failed: {pass_result!r}"
    assert pass_result.ssim >= 0.999

    block_size = 60
    x0, y0 = _pick_unmasked_block(golden_img.width, golden_img.height, masks, block_size=block_size)
    arr = np.asarray(golden_img, dtype=np.uint8).copy()
    patch = arr[y0 : y0 + block_size, x0 : x0 + block_size]
    arr[y0 : y0 + block_size, x0 : x0 + block_size] = np.where(patch < 128, 255, 0).astype(np.uint8)
    Image.fromarray(arr, mode="RGB").save(golden_file, format="PNG")
    mutated_img = load_rgb_image(golden_file)

    fail_result, diff_img, masked_img = compare_images(
        mutated_img,
        cap2_img,
        masks=masks,
        thresholds=CompareThresholds(),
    )
    assert fail_result.passed is False
    assert fail_result.changed_pixels >= block_size * block_size

    entry = VisualReportEntry(
        profile=profile.name,
        scene=scene,
        status="failed",
        dpr=dpr,
        logical_size=logical_size,
        comparison=fail_result,
        render_stats=analyze_render_sanity(cap2_img),
        expected_image=mutated_img,
        actual_image=cap2_img,
        diff_image=diff_img,
        masked_image=masked_img,
    )
    scene_report_path = write_scene_report(report_dir, entry)
    index_path = write_index_report(report_dir, [entry])

    scene_dir = scene_report_path.parent
    for expected_file in (
        scene_dir / "report.html",
        index_path,
        scene_dir / "diff.png",
        scene_dir / "expected.png",
        scene_dir / "actual.png",
        scene_dir / "masked.png",
    ):
        assert expected_file.is_file(), f"Missing report artifact: {expected_file}"

    report_html = (scene_dir / "report.html").read_text(encoding="utf-8")
    index_html = index_path.read_text(encoding="utf-8")
    assert f"{fail_result.ssim:.6f}" in report_html
    assert str(fail_result.changed_pixels) in report_html
    assert profile.name in index_html and scene in index_html
