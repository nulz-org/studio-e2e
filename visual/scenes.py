"""Deterministic replay dataset, workspace layout, profiles, and golden helpers."""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

VISUAL_WINDOW_WIDTH = 1440
VISUAL_WINDOW_HEIGHT = 900
VISUAL_SEEK_TIME_S = 12.5
VISUAL_STUDIO_VERSION = "0.0.0-e2e"

DYNAMIC_MASK_UI_IDS: tuple[str, ...] = (
    "status.meta",
    "status.health_row",
    "status.fps_overlay",
    "shell.clock.group",
    "toast.stack",
    "replay.load_rail",
    "replay.load_eta",
)

_REPLAY_ROW_COUNT = 200
_REPLAY_STEP_S = 0.10
_REPLAY_HEADER = (
    "time_s,engine_rpm,vehicle_speed_kmh,throttle_pct,engine_load_pct,"
    "ignition_timing_deg,afr,coolant_temp_c,intake_air_temp_c,oil_temp_c,"
    "stft_pct,ltft_pct,manifold_kpa,battery_v"
)


@dataclass(frozen=True)
class VisualProfile:
    """Display, theme, and scale configuration for a visual regression profile."""

    name: str
    theme: str
    ui_scale: float
    qt_scale_factor: int
    window_width: int = VISUAL_WINDOW_WIDTH
    window_height: int = VISUAL_WINDOW_HEIGHT
    xvfb_geometry: str = "1600x1000x24"


VISUAL_PROFILES: dict[str, VisualProfile] = {
    "dark_1x": VisualProfile(
        name="dark_1x",
        theme="dark",
        ui_scale=1.0,
        qt_scale_factor=1,
        xvfb_geometry="1600x1000x24",
    ),
    "day_1x": VisualProfile(
        name="day_1x",
        theme="day",
        ui_scale=1.0,
        qt_scale_factor=1,
        xvfb_geometry="1600x1000x24",
    ),
    "dark_2x": VisualProfile(
        name="dark_2x",
        theme="dark",
        ui_scale=1.0,
        qt_scale_factor=2,
        xvfb_geometry="3200x2000x24",
    ),
    "dark_ui_scale_125": VisualProfile(
        name="dark_ui_scale_125",
        theme="dark",
        ui_scale=1.25,
        qt_scale_factor=1,
        xvfb_geometry="1600x1000x24",
    ),
}


def _replay_row(t: float) -> str:
    if t < 3.0:
        engine_rpm = 850.0 + 12.0 * math.sin(t * 2.1)
        vehicle_speed_kmh = 0.0
        throttle_pct = 2.0
        engine_load_pct = 18.0 + 0.8 * math.sin(t * 1.7)
        ignition_timing_deg = 12.0 + 0.5 * math.sin(t * 1.3)
        afr = 14.7 + 0.06 * math.sin(t * 2.3)
        coolant_temp_c = 88.0 + t
        intake_air_temp_c = 31.0 + 0.2 * t
        oil_temp_c = 84.0 + 0.4 * t
        stft_pct = 0.8 * math.sin(t * 1.9)
        ltft_pct = -1.2
        manifold_kpa = 32.0 + 0.5 * math.sin(t * 2.1)
        battery_v = 13.95 + 0.04 * math.cos(t * 1.5)
    elif t <= 13.0:
        u = (t - 3.0) / 10.0
        s = 1.28 * u - 0.28 * u * u
        engine_rpm = 2200.0 + 4600.0 * s
        vehicle_speed_kmh = 42.0 + 116.0 * s
        throttle_pct = 98.5
        engine_load_pct = 85.0 + 14.0 * s
        ignition_timing_deg = 16.0 + 8.0 * u
        afr = 12.6 - 0.7 * u
        coolant_temp_c = 91.0 + 13.5 * ((t - 3.0) / 9.5)
        intake_air_temp_c = 31.6 + 8.4 * u
        oil_temp_c = 85.2 + 12.8 * u
        stft_pct = -1.5 + 3.0 * u
        ltft_pct = -1.0
        manifold_kpa = 98.0 + 4.0 * math.sin(u * math.pi * 0.5)
        battery_v = 13.65 - 0.15 * u
    else:
        d = (t - 13.0) / 6.9
        engine_rpm = 6500.0 - 4700.0 * d
        vehicle_speed_kmh = 155.0 - 85.0 * d
        throttle_pct = 1.5
        engine_load_pct = 14.0 - 4.0 * d
        ignition_timing_deg = 28.0 - 12.0 * d
        afr = 15.2 - 0.5 * d
        coolant_temp_c = 104.0 - 8.0 * d
        intake_air_temp_c = 40.0 - 4.0 * d
        oil_temp_c = 98.0 - 3.5 * d
        stft_pct = 0.5 - 0.5 * d
        ltft_pct = -1.0
        manifold_kpa = 24.0 + 8.0 * d
        battery_v = 13.85 + 0.10 * d

    return (
        f"{t:.2f},{engine_rpm:.1f},{vehicle_speed_kmh:.1f},{throttle_pct:.1f},"
        f"{engine_load_pct:.1f},{ignition_timing_deg:.2f},{afr:.2f},{coolant_temp_c:.2f},"
        f"{intake_air_temp_c:.2f},{oil_temp_c:.2f},{stft_pct:.2f},{ltft_pct:.2f},"
        f"{manifold_kpa:.2f},{battery_v:.2f}"
    )


def build_deterministic_replay_csv(dest: Path) -> Path:
    """Write a deterministic 200-row telemetry CSV containing an idle, WOT pull, and decel."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = [_REPLAY_HEADER]
    for index in range(_REPLAY_ROW_COUNT):
        t = round(index * _REPLAY_STEP_S, 2)
        lines.append(_replay_row(t))
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dest


def build_visual_workspace() -> dict[str, Any]:
    """Return a valid v1 workspace spanning 28 x 26 grid cells with QPainter-rich widgets."""
    workspace: dict[str, Any] = {
        "version": 1,
        "active": "tab-visual",
        "tabs": [
            {
                "id": "tab-visual",
                "name": "Visual Baseline",
                "widgets": [
                    {
                        "id": "vis-rpm",
                        "type": "scale",
                        "title": "ENGINE SPEED",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 7,
                        "h": 4,
                        "options": {
                            "face": "scale",
                            "min": 0,
                            "max": 8000,
                            "alerts": [{"channel": "engine_rpm", "op": ">", "value": "6200"}],
                        },
                    },
                    {
                        "id": "vis-vss",
                        "type": "instrument",
                        "title": "VEHICLE SPEED",
                        "ids": ["vehicle_speed_kmh"],
                        "x": 7,
                        "y": 0,
                        "w": 7,
                        "h": 4,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "vis-afr",
                        "type": "instrument",
                        "title": "AFR",
                        "ids": ["afr"],
                        "x": 14,
                        "y": 0,
                        "w": 7,
                        "h": 4,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "vis-ect",
                        "type": "instrument",
                        "title": "COOLANT",
                        "ids": ["coolant_temp_c"],
                        "x": 21,
                        "y": 0,
                        "w": 7,
                        "h": 4,
                        "options": {
                            "face": "history",
                            "alerts": [{"channel": "coolant_temp_c", "op": ">", "value": "100"}],
                        },
                    },
                    {
                        "id": "vis-plot",
                        "type": "plot",
                        "title": "Engine Telemetry",
                        "ids": ["engine_rpm", "throttle_pct", "afr", "ignition_timing_deg"],
                        "x": 0,
                        "y": 4,
                        "w": 16,
                        "h": 12,
                        "options": {
                            "panes": [
                                ["engine_rpm", "throttle_pct"],
                                ["afr", "ignition_timing_deg"],
                            ]
                        },
                    },
                    {
                        "id": "vis-dyno",
                        "type": "road_dyno",
                        "title": "Road Dyno",
                        "ids": ["engine_rpm", "vehicle_speed_kmh", "throttle_pct"],
                        "x": 16,
                        "y": 4,
                        "w": 12,
                        "h": 12,
                        "options": {},
                    },
                    {
                        "id": "vis-bars",
                        "type": "bars",
                        "title": "Fuel & Manifold",
                        "ids": ["stft_pct", "ltft_pct", "manifold_kpa", "battery_v"],
                        "x": 0,
                        "y": 16,
                        "w": 14,
                        "h": 10,
                        "options": {"orientation": "horizontal", "scaleMode": "auto"},
                    },
                    {
                        "id": "vis-table",
                        "type": "table",
                        "title": "Key Channels",
                        "ids": [
                            "engine_rpm",
                            "vehicle_speed_kmh",
                            "afr",
                            "coolant_temp_c",
                            "battery_v",
                        ],
                        "x": 14,
                        "y": 16,
                        "w": 14,
                        "h": 10,
                        "options": {
                            "alerts": [{"channel": "coolant_temp_c", "op": ">", "value": "100"}]
                        },
                    },
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    return copy.deepcopy(workspace)


def build_visual_settings_overrides(profile: VisualProfile) -> dict[str, Any]:
    """Return deterministic app settings overrides for a visual regression profile."""
    return {
        "theme": profile.theme,
        "ui_scale": profile.ui_scale,
        "show_fps_overlay": False,
        "window_geometry": "",
        "window_state": "",
        "dock_layout_state": "",
        "last_rom_path": "",
        "workspace": build_visual_workspace(),
    }


def golden_path(goldens_dir: Path, profile: str, scene: str) -> Path:
    """Return the canonical baseline PNG path for a profile and scene name."""
    return goldens_dir / profile / f"{scene}.png"


def write_golden_manifest(
    goldens_dir: Path,
    profile: VisualProfile,
    scene_digests: Mapping[str, dict[str, Any]],
    *,
    merge_existing: bool = False,
) -> Path:
    """Write a sorted JSON manifest describing the golden PNGs for one profile."""
    profile_dir = goldens_dir / profile.name
    profile_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = profile_dir / "manifest.json"
    merged_scenes: dict[str, dict[str, Any]] = {}
    if merge_existing and manifest_path.is_file():
        try:
            existing_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing_doc = None
        existing_scenes = existing_doc.get("scenes") if isinstance(existing_doc, dict) else None
        if isinstance(existing_scenes, dict):
            merged_scenes = {
                str(k): dict(v) for k, v in existing_scenes.items() if isinstance(v, dict)
            }
    for name, meta in scene_digests.items():
        merged_scenes[str(name)] = dict(meta)
    payload = {
        "profile": {
            "name": profile.name,
            "theme": profile.theme,
            "ui_scale": profile.ui_scale,
            "qt_scale_factor": profile.qt_scale_factor,
            "window_width": profile.window_width,
            "window_height": profile.window_height,
            "xvfb_geometry": profile.xvfb_geometry,
        },
        "scenes": merged_scenes,
    }
    manifest_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_path


__all__ = [
    "DYNAMIC_MASK_UI_IDS",
    "VISUAL_PROFILES",
    "VISUAL_SEEK_TIME_S",
    "VISUAL_STUDIO_VERSION",
    "VISUAL_WINDOW_HEIGHT",
    "VISUAL_WINDOW_WIDTH",
    "VisualProfile",
    "build_deterministic_replay_csv",
    "build_visual_settings_overrides",
    "build_visual_workspace",
    "golden_path",
    "write_golden_manifest",
]
