"""Live E2E visual regression scenes for Custom ROM Builder (SDK 1.6)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.plugins.nulz_e2e_rom_builder.nulz_e2e_rom_builder.images import (
    build_roomy_stock_rom,
    build_tight_stock_rom,
)
from suites._visual_helpers import capture_png, evaluate_visual_scene, flush_index_report
from visual.comparator import CompareThresholds, compare_images, load_rgb_image
from visual.scenes import (
    VISUAL_PROFILES,
    VISUAL_STUDIO_VERSION,
    VisualProfile,
    build_visual_settings_overrides,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from visual.report import VisualReportEntry

pytestmark = [pytest.mark.e2e, pytest.mark.visual]

_ROM_BUILDER_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ROM_BUILDER_PLUGIN_ID = "nulz.e2e.rom_builder"
_DIALOG_LOCATOR: dict[str, str] = {"ui_id": "dialog.rom_builder"}
_PROFILES: tuple[str, ...] = ("dark_1x", "day_1x", "dark_ui_scale_125")
_CAPTURE_ROUNDS = 6
_CAPTURE_DELAY_MS = 350


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 15.0,
    description: str,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout_s:.1f}s waiting for {description}")
        time.sleep(0.05)


def _launch_rom_builder_visual_session(
    studio_launcher: Callable[..., StudioSession],
    profile: VisualProfile,
) -> StudioSession:
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ROM_BUILDER_PLUGINS_DIR,),
        extra_enabled_plugins=(_ROM_BUILDER_PLUGIN_ID,),
        settings_overrides=build_visual_settings_overrides(profile),
        extra_env={
            "NULZ_VERSION": VISUAL_STUDIO_VERSION,
            "QT_SCALE_FACTOR": str(profile.qt_scale_factor),
        },
    )
    session.client.set_window_size(profile.window_width, profile.window_height, x=0, y=0)
    session.client.clear_focus()
    session.client.process_events(rounds=4, delay_ms=250)
    return session


def _browse_source_rom(client: BridgeClient, rom_path: Path) -> None:
    client.wait_for({"ui_id": "dialog.rom_builder.browse_source_btn", "visible_only": True})
    client.click({"ui_id": "dialog.rom_builder.browse_source_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog", timeout=10.0)
    client.dialog_action("set_file", file_path=str(rom_path), accept=True)
    client.wait_for_modal(ui_id="dialog.rom_builder", timeout=10.0)
    _wait_until(
        lambda: bool(
            client.get_widget_info({"ui_id": "dialog.rom_builder.next_btn"}).get("enabled")
        ),
        timeout_s=15.0,
        description=f"source ROM inspection ready for {rom_path.name}",
    )


def _advance_to_features_step(client: BridgeClient, expected_feature_ui_id: str) -> None:
    client.click({"ui_id": "dialog.rom_builder.next_btn"})
    client.wait_for({"ui_id": expected_feature_ui_id, "visible_only": True}, timeout=10.0)


def _ensure_checked(client: BridgeClient, ui_id: str) -> None:
    loc = {"ui_id": ui_id}
    info = client.get_widget_info(loc)
    if not bool(info.get("checked")):
        client.click(loc)
        _wait_until(
            lambda: bool(client.get_widget_info(loc).get("checked")),
            timeout_s=10.0,
            description=f"{ui_id} checked",
        )


def test_visual_rom_builder_dialog_roomy_and_tight_profiles(
    studio_launcher: Callable[..., StudioSession],
    visual_mode: str,
    visual_goldens_dir: Path,
    visual_report_dir: Path,
    visual_always_report: bool,
    tmp_path: Path,
) -> None:
    """Verify RomBuilderDialog budget and fragmentation visual scenes across 3 profiles."""
    rom_dir = tmp_path / "roms"
    rom_dir.mkdir(parents=True, exist_ok=True)
    roomy_path = rom_dir / "roomy_stock.bin"
    tight_path = rom_dir / "tight_stock.bin"
    roomy_path.write_bytes(build_roomy_stock_rom())
    tight_path.write_bytes(build_tight_stock_rom())

    recorded_entries: list[VisualReportEntry] = []
    failures: list[str] = []
    roomy_stats: dict[str, Any] = {}
    tight_stats: dict[str, Any] = {}
    roomy_sizes: dict[str, tuple[int, int]] = {}

    try:
        for idx, profile_name in enumerate(_PROFILES):
            profile = VISUAL_PROFILES[profile_name]
            session = _launch_rom_builder_visual_session(studio_launcher, profile)
            client = session.client

            if profile_name == "dark_ui_scale_125":
                assert client.get_state().get("ui_scale") == pytest.approx(1.25, abs=0.01)

            client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.rom_builder", timeout=15.0)

            # Scene 1: Roomy multi-window Flash/RAM layout with options, pool, and pills.
            _browse_source_rom(client, roomy_path)
            _advance_to_features_step(client, "dialog.rom_builder.feature.live_tuning")
            _ensure_checked(client, "dialog.rom_builder.feature.launch_control")
            _ensure_checked(client, "dialog.rom_builder.feature.live_tuning")

            def _roomy_settled(c: BridgeClient = client) -> bool:
                flash_txt = str(
                    c.get_widget_info({"ui_id": "dialog.rom_builder.budget.flash.status"}).get(
                        "text", ""
                    )
                ).strip()
                ram_txt = str(
                    c.get_widget_info({"ui_id": "dialog.rom_builder.budget.ram.status"}).get(
                        "text", ""
                    )
                ).strip()
                pool_vis = bool(
                    c.get_widget_info({"ui_id": "dialog.rom_builder.budget.ram.pool_badge"}).get(
                        "visible"
                    )
                )
                return flash_txt == "Fits" and ram_txt == "Fits" and pool_vis

            _wait_until(
                _roomy_settled,
                timeout_s=15.0,
                description=f"{profile_name} roomy budget settled",
            )

            stats_roomy, img_roomy, _, _, size_roomy = evaluate_visual_scene(
                client=client,
                profile=profile,
                scene="rom_builder_roomy_budget",
                locator=_DIALOG_LOCATOR,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
                collect_masks=False,
                capture_rounds=_CAPTURE_ROUNDS,
                capture_delay_ms=_CAPTURE_DELAY_MS,
            )
            roomy_stats[profile_name] = stats_roomy
            roomy_sizes[profile_name] = size_roomy

            if profile_name == "dark_1x":
                cap2_bytes, _ = capture_png(
                    client,
                    locator=_DIALOG_LOCATOR,
                    rounds=_CAPTURE_ROUNDS,
                    delay_ms=_CAPTURE_DELAY_MS,
                )
                det_res, _, _ = compare_images(
                    img_roomy,
                    load_rgb_image(cap2_bytes),
                    masks=(),
                    thresholds=CompareThresholds(),
                )
                assert det_res.passed is True, f"Determinism check failed: {det_res!r}"
                assert det_res.ssim >= 0.999
                assert det_res.changed_pixel_ratio <= 0.001

            client.dialog_action("reject", locator=_DIALOG_LOCATOR)
            client.wait_for_no_modal(timeout=10.0)

            # Scene 2: Fresh dialog on tight layout (cal-window warning + fragmentation).
            client.trigger_action(ui_id="menu.rom.builder", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.rom_builder", timeout=15.0)
            _browse_source_rom(client, tight_path)
            _advance_to_features_step(client, "dialog.rom_builder.feature.heavy_atomic")
            _ensure_checked(client, "dialog.rom_builder.feature.map_switching")
            _ensure_checked(client, "dialog.rom_builder.feature.heavy_atomic")

            def _tight_settled(c: BridgeClient = client) -> bool:
                flash_txt = str(
                    c.get_widget_info({"ui_id": "dialog.rom_builder.budget.flash.status"}).get(
                        "text", ""
                    )
                ).strip()
                frag_vis = bool(
                    c.get_widget_info(
                        {"ui_id": "dialog.rom_builder.budget.flash.fragmentation_banner"}
                    ).get("visible")
                )
                wc_vis = bool(
                    c.get_widget_info({"ui_id": "dialog.rom_builder.write_constraints_banner"}).get(
                        "visible"
                    )
                )
                return flash_txt == "Fragmentation Blocked" and frag_vis and wc_vis

            _wait_until(
                _tight_settled,
                timeout_s=15.0,
                description=f"{profile_name} tight fragmentation settled",
            )

            stats_tight, _, _, _, _ = evaluate_visual_scene(
                client=client,
                profile=profile,
                scene="rom_builder_tight_fragmentation",
                locator=_DIALOG_LOCATOR,
                visual_mode=visual_mode,
                goldens_dir=visual_goldens_dir,
                report_dir=visual_report_dir,
                visual_always_report=visual_always_report,
                recorded_entries=recorded_entries,
                failures=failures,
                collect_masks=False,
                capture_rounds=_CAPTURE_ROUNDS,
                capture_delay_ms=_CAPTURE_DELAY_MS,
            )
            tight_stats[profile_name] = stats_tight

            client.dialog_action("reject", locator=_DIALOG_LOCATOR)
            client.wait_for_no_modal(timeout=10.0)
            if idx < len(_PROFILES) - 1:
                session.stop(force=True)

        assert (roomy_stats["day_1x"].mean_luma - roomy_stats["dark_1x"].mean_luma) > 35.0
        assert (tight_stats["day_1x"].mean_luma - tight_stats["dark_1x"].mean_luma) > 35.0
        assert roomy_sizes["dark_ui_scale_125"][0] >= roomy_sizes["dark_1x"][0]
        assert not failures, "\n".join(failures)
    finally:
        flush_index_report(visual_report_dir, recorded_entries)
