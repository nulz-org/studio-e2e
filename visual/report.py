"""Self-contained HTML report generator for visual regression runs."""

from __future__ import annotations

import html
import json
import re
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from PIL import Image

    from visual.comparator import ComparisonResult, RenderStats

_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")

_BASE_CSS = """
:root {
  color-scheme: dark;
  --bg: #0b0f17;
  --panel: #131a26;
  --border: #243044;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --pass: #22c55e;
  --fail: #ef4444;
  --updated: #38bdf8;
  --sanity: #a855f7;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px;
  font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.45;
}
h1, h2, h3 { margin: 0 0 12px 0; font-weight: 600; }
a { color: #38bdf8; text-decoration: none; }
a:hover { text-decoration: underline; }
.header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 20px;
}
.badge {
  display: inline-block;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  border: 1px solid transparent;
}
.badge-passed { color: #bbf7d0; background: #14532d; border-color: var(--pass); }
.badge-failed { color: #fecaca; background: #7f1d1d; border-color: var(--fail); }
.badge-updated { color: #bae6fd; background: #0c4a6e; border-color: var(--updated); }
.badge-sanity { color: #e9d5ff; background: #581c87; border-color: var(--sanity); }
.card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin-bottom: 20px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th, td {
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th { color: var(--muted); font-weight: 600; }
.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 12px;
  margin-bottom: 20px;
}
.summary-tile {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
}
.summary-tile .label { color: var(--muted); font-size: 12px; }
.summary-tile .value { font-size: 24px; font-weight: 700; margin-top: 4px; }
.image-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 16px;
}
.image-box figure {
  margin: 0;
  background: #070a10;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
}
.image-box figcaption {
  padding: 8px 12px;
  font-size: 12px;
  color: var(--muted);
  border-bottom: 1px solid var(--border);
}
.image-box img {
  display: block;
  width: 100%;
  height: auto;
}
.swipe-wrap {
  position: relative;
  width: 100%;
  max-width: 1440px;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
  background: #070a10;
}
.swipe-wrap img {
  display: block;
  width: 100%;
  height: auto;
  user-select: none;
}
.swipe-top {
  position: absolute;
  inset: 0;
  clip-path: inset(0 50% 0 0);
}
.swipe-divider {
  position: absolute;
  top: 0;
  bottom: 0;
  left: 50%;
  width: 2px;
  background: #38bdf8;
  pointer-events: none;
}
.swipe-controls {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 10px;
  color: var(--muted);
  font-size: 12px;
}
.swipe-controls input[type="range"] {
  flex: 1;
}
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.muted { color: var(--muted); }
ul.masks { margin: 0; padding-left: 18px; }
"""

_SWIPE_JS = """
(function() {
  var slider = document.getElementById("swipe-slider");
  var topImg = document.getElementById("swipe-expected");
  var divider = document.getElementById("swipe-divider");
  var readout = document.getElementById("swipe-readout");
  if (!slider || !topImg || !divider || !readout) {
    return;
  }
  function update() {
    var pct = Math.max(0, Math.min(100, Number(slider.value)));
    topImg.style.clipPath = "inset(0 " + (100 - pct) + "% 0 0)";
    divider.style.left = pct + "%";
    readout.textContent = pct + "% expected / " + (100 - pct) + "% actual";
  }
  slider.addEventListener("input", update);
  update();
})();
"""


@dataclass
class VisualReportEntry:
    """Data bundle rendered into a per-scene HTML report and index row."""

    profile: str
    scene: str
    status: str
    dpr: float
    logical_size: tuple[int, int]
    comparison: ComparisonResult | None = None
    render_stats: RenderStats | None = None
    expected_image: Image.Image | None = None
    actual_image: Image.Image | None = None
    diff_image: Image.Image | None = None
    masked_image: Image.Image | None = None
    notes: str = ""
    has_report: bool | None = None


def _safe_slug(value: str) -> str:
    cleaned = _SLUG_RE.sub("_", value).strip("_")
    return cleaned or "item"


def _scene_dir_name(entry: VisualReportEntry) -> str:
    return f"{_safe_slug(entry.profile)}__{_safe_slug(entry.scene)}"


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _badge_html(status: str) -> str:
    normalized = status.strip().lower()
    css_class = normalized if normalized in ("passed", "failed", "updated", "sanity") else "sanity"
    return f'<span class="badge badge-{css_class}">{_esc(status)}</span>'


def _save_image_if_present(image: Image.Image | None, path: Path) -> str | None:
    if image is None:
        return None
    image.save(path, format="PNG")
    return path.name


def _render_metrics_rows(entry: VisualReportEntry) -> list[str]:
    rows = [
        f"<tr><th>Status</th><td>{_badge_html(entry.status)}</td></tr>",
        f'<tr><th>Profile</th><td class="mono">{_esc(entry.profile)}</td></tr>',
        f'<tr><th>Scene</th><td class="mono">{_esc(entry.scene)}</td></tr>',
        f'<tr><th>DPR</th><td class="mono">{entry.dpr:.2f}</td></tr>',
        (
            "<tr><th>Logical Size</th>"
            f'<td class="mono">{entry.logical_size[0]} x {entry.logical_size[1]}</td></tr>'
        ),
    ]
    if entry.notes:
        rows.append(f"<tr><th>Notes</th><td>{_esc(entry.notes)}</td></tr>")

    cmp_res = entry.comparison
    if cmp_res is not None:
        mask_items = "".join(
            (
                '<li><span class="mono">'
                f"({m.x}, {m.y}, {m.w}, {m.h})"
                "</span>" + (f" - {_esc(m.label)}" if m.label else "") + "</li>"
            )
            for m in cmp_res.masks
        )
        masks_html = f'<ul class="masks">{mask_items}</ul>' if mask_items else "None"
        rows.extend(
            [
                f"<tr><th>Comparison Reason</th><td>{_esc(cmp_res.reason)}</td></tr>",
                f'<tr><th>SSIM</th><td class="mono">{cmp_res.ssim:.6f}</td></tr>',
                (
                    "<tr><th>Changed Ratio</th>"
                    f'<td class="mono">{cmp_res.changed_pixel_ratio * 100.0:.4f}%</td></tr>'
                ),
                (
                    "<tr><th>Changed / Unmasked / Total Pixels</th>"
                    f'<td class="mono">{cmp_res.changed_pixels} / {cmp_res.unmasked_pixels} / '
                    f"{cmp_res.total_pixels}</td></tr>"
                ),
                (
                    "<tr><th>Max Channel Diff</th>"
                    f'<td class="mono">{cmp_res.max_channel_diff}</td></tr>'
                ),
                (
                    "<tr><th>Expected Size</th>"
                    f'<td class="mono">{cmp_res.expected_size[0]} x {cmp_res.expected_size[1]}'
                    "</td></tr>"
                ),
                (
                    "<tr><th>Actual Size</th>"
                    f'<td class="mono">{cmp_res.actual_size[0]} x {cmp_res.actual_size[1]}'
                    "</td></tr>"
                ),
                (
                    "<tr><th>Size Mismatch</th>"
                    f'<td class="mono">{"yes" if cmp_res.size_mismatch else "no"}</td></tr>'
                ),
                (
                    "<tr><th>Thresholds</th>"
                    f'<td class="mono">min_ssim={cmp_res.thresholds.min_ssim:.4f}, '
                    f"max_changed_ratio={cmp_res.thresholds.max_changed_ratio:.4f}, "
                    f"channel_tolerance={cmp_res.thresholds.channel_tolerance}</td></tr>"
                ),
                f"<tr><th>Applied Masks ({len(cmp_res.masks)})</th><td>{masks_html}</td></tr>",
            ]
        )

    stats = entry.render_stats
    if stats is not None:
        rows.extend(
            [
                (
                    "<tr><th>Frame Size</th>"
                    f'<td class="mono">{stats.width} x {stats.height}</td></tr>'
                ),
                f'<tr><th>Mean Luma</th><td class="mono">{stats.mean_luma:.2f}</td></tr>',
                f'<tr><th>Std Luma</th><td class="mono">{stats.std_luma:.2f}</td></tr>',
                f'<tr><th>Unique Colors</th><td class="mono">{stats.unique_colors}</td></tr>',
                (
                    "<tr><th>Edge Density</th>"
                    f'<td class="mono">{stats.edge_density * 100.0:.2f}%</td></tr>'
                ),
                (
                    "<tr><th>Non-Uniform</th>"
                    f'<td class="mono">{"yes" if stats.non_uniform else "no"}</td></tr>'
                ),
            ]
        )
    return rows


def _render_swipe_section(expected_file: str | None, actual_file: str | None) -> str:
    if expected_file is None or actual_file is None or not expected_file or not actual_file:
        return ""
    return f"""
<section class="card">
  <h2>Expected vs Actual Swipe</h2>
  <div class="swipe-wrap">
    <img src="{_esc(actual_file)}" alt="Actual capture">
    <img id="swipe-expected" class="swipe-top" src="{_esc(expected_file)}" alt="Expected baseline">
    <div id="swipe-divider" class="swipe-divider"></div>
  </div>
  <div class="swipe-controls">
    <span>Expected</span>
    <input
      id="swipe-slider"
      type="range"
      min="0"
      max="100"
      value="50"
      aria-label="Swipe comparison"
    >
    <span>Actual</span>
    <span id="swipe-readout" class="mono">50% expected / 50% actual</span>
  </div>
</section>
<script>{_SWIPE_JS}</script>
"""


def write_scene_report(report_dir: Path, entry: VisualReportEntry) -> Path:
    """Write PNG artifacts and a self-contained HTML report for a single scene."""
    scene_dir = report_dir / _scene_dir_name(entry)
    scene_dir.mkdir(parents=True, exist_ok=True)

    expected_file = _save_image_if_present(entry.expected_image, scene_dir / "expected.png")
    actual_file = _save_image_if_present(entry.actual_image, scene_dir / "actual.png")
    diff_file = _save_image_if_present(entry.diff_image, scene_dir / "diff.png")
    masked_file = _save_image_if_present(entry.masked_image, scene_dir / "masked.png")

    images = [
        ("Expected Baseline", expected_file),
        ("Actual Capture", actual_file),
        ("Diff Heatmap", diff_file),
        ("Masked Overlay", masked_file),
    ]
    image_boxes = "".join(
        (
            '<div class="image-box"><figure>'
            f"<figcaption>{_esc(title)}</figcaption>"
            f'<img src="{_esc(filename)}" alt="{_esc(title)}">'
            "</figure></div>"
        )
        for title, filename in images
        if filename is not None
    )
    images_section = (
        '<section class="card"><h2>Images</h2>'
        f'<div class="image-grid">{image_boxes}</div></section>'
        if image_boxes
        else ""
    )
    swipe_section = _render_swipe_section(expected_file, actual_file)
    metrics_html = "\n".join(_render_metrics_rows(entry))

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{_esc(entry.profile)} / {_esc(entry.scene)} - Visual Report</title>
  <style>{_BASE_CSS}</style>
</head>
<body>
  <div class="header">
    <h1>{_esc(entry.profile)} / {_esc(entry.scene)}</h1>
    {_badge_html(entry.status)}
    <a href="../index.html">Back to index</a>
  </div>
  <section class="card">
    <h2>Metrics</h2>
    <table>
      <tbody>
        {metrics_html}
      </tbody>
    </table>
  </section>
  {swipe_section}
  {images_section}
</body>
</html>
"""
    report_path = scene_dir / "report.html"
    report_path.write_text(doc, encoding="utf-8", newline="\n")
    return report_path


def _serialize_index_row(
    entry: VisualReportEntry,
    *,
    has_report: bool = True,
) -> dict[str, Any]:
    cmp_res = entry.comparison
    stats = entry.render_stats
    ssim_text = f"{cmp_res.ssim:.6f}" if cmp_res is not None else "-"
    changed_text = f"{cmp_res.changed_pixel_ratio * 100.0:.4f}%" if cmp_res is not None else "-"
    luma_text = f"{stats.mean_luma:.1f} / {stats.std_luma:.1f}" if stats is not None else "-"
    if stats is not None:
        size_text = f"{stats.width} x {stats.height}"
    elif cmp_res is not None:
        size_text = f"{cmp_res.actual_size[0]} x {cmp_res.actual_size[1]}"
    else:
        size_text = f"{entry.logical_size[0]} x {entry.logical_size[1]}"
    return {
        "key": f"{entry.profile}/{entry.scene}",
        "profile": entry.profile,
        "scene": entry.scene,
        "rel_href": quote(f"{_scene_dir_name(entry)}/report.html", safe="/") if has_report else "",
        "status": entry.status,
        "ssim_text": ssim_text,
        "changed_text": changed_text,
        "luma_text": luma_text,
        "size_text": size_text,
        "dpr": float(entry.dpr),
        "notes": entry.notes,
    }


def _load_existing_index_rows(index_json_path: Path) -> dict[str, dict[str, Any]]:
    if not index_json_path.is_file():
        return {}
    try:
        existing = json.loads(index_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(existing, list):
        return {}
    return {
        item["key"]: item
        for item in existing
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }


def _resolve_entry_has_report(report_dir: Path, entry: VisualReportEntry) -> bool:
    scene_dir = report_dir / _scene_dir_name(entry)
    report_file = scene_dir / "report.html"
    if entry.has_report is False:
        if scene_dir.is_dir() and not scene_dir.is_symlink() and report_file.is_file():
            shutil.rmtree(scene_dir)
        return False
    return report_file.is_file()


def _count_statuses(rows_data: Sequence[dict[str, Any]]) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "updated": 0, "sanity": 0}
    for row in rows_data:
        key = str(row.get("status", "")).strip().lower()
        if key in counts:
            counts[key] += 1
    return counts


def _render_index_row_html(row: dict[str, Any]) -> str:
    rel_href = str(row.get("rel_href") or "").strip()
    label = f"{_esc(row['profile'])} / {_esc(row['scene'])}"
    link_html = f'<a href="{_esc(rel_href)}">{label}</a>' if rel_href else f"<span>{label}</span>"
    return (
        "<tr>"
        f"<td>{link_html}</td>"
        f"<td>{_badge_html(str(row['status']))}</td>"
        f'<td class="mono">{_esc(row["ssim_text"])}</td>'
        f'<td class="mono">{_esc(row["changed_text"])}</td>'
        f'<td class="mono">{_esc(row["luma_text"])}</td>'
        f'<td class="mono">{_esc(row["size_text"])}</td>'
        f'<td class="mono">{float(row["dpr"]):.2f}</td>'
        f"<td>{_esc(row['notes'])}</td>"
        "</tr>"
    )


def write_index_report(
    report_dir: Path,
    entries: Sequence[VisualReportEntry],
    *,
    merge_existing: bool = True,
) -> Path:
    """Write an index HTML summary linking to all scene reports.

    When ``merge_existing`` is True (default), previously recorded scenes in
    ``report_dir/index.json`` are preserved and updated by ``(profile, scene)``
    so multi-phase runs (e.g. 1x and 2x Xvfb displays) share one unified index.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    index_json_path = report_dir / "index.json"
    merged = _load_existing_index_rows(index_json_path) if merge_existing else {}

    for entry in entries:
        has_report = _resolve_entry_has_report(report_dir, entry)
        row = _serialize_index_row(entry, has_report=has_report)
        merged[row["key"]] = row

    rows_data = list(merged.values())
    index_json_path.write_text(
        json.dumps(rows_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    counts = _count_statuses(rows_data)
    table_rows = [_render_index_row_html(row) for row in rows_data]
    rows_html = (
        "\n".join(table_rows)
        if table_rows
        else '<tr><td colspan="8" class="muted">No scenes recorded.</td></tr>'
    )
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Visual Regression Report Index</title>
  <style>{_BASE_CSS}</style>
</head>
<body>
  <div class="header">
    <h1>Visual Regression Report</h1>
    <span class="muted">Total scenes: {len(rows_data)}</span>
  </div>
  <div class="summary-grid">
    <div class="summary-tile">
      <div class="label">Passed</div><div class="value">{counts["passed"]}</div>
    </div>
    <div class="summary-tile">
      <div class="label">Failed</div><div class="value">{counts["failed"]}</div>
    </div>
    <div class="summary-tile">
      <div class="label">Updated</div><div class="value">{counts["updated"]}</div>
    </div>
    <div class="summary-tile">
      <div class="label">Sanity</div><div class="value">{counts["sanity"]}</div>
    </div>
  </div>
  <section class="card">
    <table>
      <thead>
        <tr>
          <th>Profile / Scene</th>
          <th>Status</th>
          <th>SSIM</th>
          <th>Changed %</th>
          <th>Luma (mean / std)</th>
          <th>Size</th>
          <th>DPR</th>
          <th>Notes</th>
        </tr>
      </thead>
      <tbody>
        {rows_html}
      </tbody>
    </table>
  </section>
</body>
</html>
"""
    index_path = report_dir / "index.html"
    index_path.write_text(doc, encoding="utf-8", newline="\n")
    return index_path


__all__ = [
    "VisualReportEntry",
    "write_index_report",
    "write_scene_report",
]
