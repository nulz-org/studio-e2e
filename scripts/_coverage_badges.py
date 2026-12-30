"""Shields.io endpoint badge generation from nulz studio coverage reports."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from scripts._coverage_report import FullReport

BADGE_SCHEMA_VERSION = 1
BADGE_CACHE_SECONDS = 300
SNAPSHOT_BADGE_FILE = "snapshot.json"

# Columns: output filename, coverage.json group key, metric key, and Shields.io label.
METRIC_BADGE_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("total.json", "total", "raw", "coverage (total)"),
    ("runtime-only.json", "total", "runtime_only", "coverage (runtime)"),
    ("studio-self.json", "studio_self", "raw", "studio self (unit+qt)"),
    ("e2e-suites.json", "e2e_suites", "raw", "e2e suites"),
    ("e2e-plugins.json", "e2e_plugins", "raw", "e2e plugins"),
    ("e2e-all.json", "e2e_all", "raw", "e2e all"),
)

_COLOR_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (85.0, "brightgreen"),
    (75.0, "green"),
    (65.0, "yellowgreen"),
    (50.0, "yellow"),
    (35.0, "orange"),
)


def coverage_badge_color(percent: float | None) -> str:
    """Return a Shields.io color token for ``percent``."""
    if percent is None:
        return "lightgrey"
    for threshold, color in _COLOR_THRESHOLDS:
        if percent >= threshold:
            return color
    return "red"


def _fmt_percent(percent: float | None) -> str:
    return "n/a" if percent is None else f"{percent:.1f}%"


def _extract_percent(metric: object) -> float | None:
    if not isinstance(metric, dict):
        return None
    covered = metric.get("covered_lines")
    stmts = metric.get("num_statements")
    if (
        isinstance(covered, int)
        and not isinstance(covered, bool)
        and isinstance(stmts, int)
        and not isinstance(stmts, bool)
    ):
        return (float(covered) / float(stmts)) * 100.0 if stmts > 0 else 0.0
    raw_pct = metric.get("percent_covered")
    if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool):
        return float(raw_pct)
    return None


def _short_sha(sha: object) -> str:
    if not isinstance(sha, str) or not sha.strip():
        return "unknown"
    return sha.strip()[:12]


def _snapshot_message(studio_sha: object, generated_at_utc: object) -> str:
    short = _short_sha(studio_sha)
    if isinstance(generated_at_utc, str) and "T" in generated_at_utc:
        date_part = generated_at_utc.split("T", 1)[0].strip()
        if date_part:
            return f"{short} ({date_part})"
    return short


def _make_badge(label: str, message: str, color: str) -> dict[str, Any]:
    return {
        "schemaVersion": BADGE_SCHEMA_VERSION,
        "label": label,
        "message": message,
        "color": color,
        "cacheSeconds": BADGE_CACHE_SECONDS,
    }


def build_badges_from_json(coverage_data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Build Shields.io endpoint JSON payloads from a parsed ``coverage.json`` mapping."""
    raw_groups = coverage_data.get("groups")
    groups: Mapping[str, Any] = raw_groups if isinstance(raw_groups, dict) else {}

    badges: dict[str, dict[str, Any]] = {}
    for filename, group_key, metric_key, label in METRIC_BADGE_SPECS:
        group_entry = groups.get(group_key)
        metric = group_entry.get(metric_key) if isinstance(group_entry, dict) else None
        percent = _extract_percent(metric)
        badges[filename] = _make_badge(label, _fmt_percent(percent), coverage_badge_color(percent))

    badges[SNAPSHOT_BADGE_FILE] = _make_badge(
        "studio snapshot",
        _snapshot_message(coverage_data.get("studio_sha"), coverage_data.get("generated_at_utc")),
        "blue",
    )
    return badges


def build_badges_from_report(report: FullReport) -> dict[str, dict[str, Any]]:
    """Build Shields.io endpoint JSON payloads directly from a ``FullReport``."""
    badges: dict[str, dict[str, Any]] = {}
    for filename, group_key, metric_key, label in METRIC_BADGE_SPECS:
        grp = report.groups.get(group_key)
        stats = None if grp is None else (grp.raw if metric_key == "raw" else grp.runtime_only)
        percent = None if stats is None else stats.percent
        badges[filename] = _make_badge(label, _fmt_percent(percent), coverage_badge_color(percent))

    badges[SNAPSHOT_BADGE_FILE] = _make_badge(
        "studio snapshot",
        _snapshot_message(report.studio_sha, report.generated_at_utc),
        "blue",
    )
    return badges


def write_coverage_badges(
    badges_dir: Path,
    badges: Mapping[str, Mapping[str, Any]],
) -> list[Path]:
    """Write badge JSON files into ``badges_dir`` and return sorted written paths."""
    target_dir = badges_dir.expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename in sorted(badges):
        dest = target_dir / filename
        dest.write_text(json.dumps(badges[filename], indent=2) + "\n", encoding="utf-8")
        written.append(dest)
    return written
