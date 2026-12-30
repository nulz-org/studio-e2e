"""Coverage data models, discovery, SHA validation, and report formatters."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts._coverage_ini import (
    DEFAULT_COVERAGE_VERSION,
    LAYERS,
    build_cov_ini,
    sanitize_token,
    validate_coverage_sqlite,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "AGGREGATE_SPECS",
    "DEFAULT_COVERAGE_VERSION",
    "LAYERS",
    "PACKAGING_ONLY_FILES",
    "README_END_MARKER",
    "README_START_MARKER",
    "CollectedInput",
    "CoverageStats",
    "FileCoverage",
    "FullReport",
    "GroupReport",
    "ReportConfig",
    "build_cov_ini",
    "check_sha_consistency",
    "classify_subsystem",
    "discover_inputs",
    "format_full_markdown",
    "format_readme_snippet",
    "format_step_summary",
    "normalize_reported_path",
    "parse_coverage_json",
    "report_to_json_dict",
    "sanitize_token",
    "sum_stats",
    "update_readme_file",
    "validate_coverage_sqlite",
    "write_report_outputs",
]

PACKAGING_ONLY_FILES: frozenset[str] = frozenset(
    {
        "nulz/package_macos.py",
        "nulz/package_windows.py",
        "nulz/package_locks.py",
        "nulz/_package_macos_validate.py",
        "nulz/_package_windows_validate.py",
        "nulz/transport/j2534_bridge/build.py",
    }
)
README_START_MARKER = "<!-- COVERAGE_SUMMARY_START -->"
README_END_MARKER = "<!-- COVERAGE_SUMMARY_END -->"

AGGREGATE_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("unit", "Unit (`tests/` + SDK)", ("unit",)),
    ("qt", "Qt (`qt_tests/`)", ("qt",)),
    ("studio_self", "Studio Self (`unit + qt`)", ("unit", "qt")),
    ("e2e_suites", "E2E Suites (`suites/`)", ("e2e",)),
    ("e2e_plugins", "E2E Plugins (`plugin_suites/`)", ("plugins",)),
    ("e2e_all", "E2E All (`e2e + plugins`)", ("e2e", "plugins")),
    ("total", "Total (`unit + qt + e2e + plugins`)", ("unit", "qt", "e2e", "plugins")),
)


@dataclass(frozen=True)
class CollectedInput:
    """One validated coverage dataset and its accompanying metadata."""

    coverage_path: Path
    layer: str
    label: str
    meta_path: Path | None = None
    platform: str = "unknown"
    python_version: str = "unknown"
    qpa_platform: str = ""
    timestamp_utc: str = ""
    studio_sha: str | None = None
    studio_e2e_sha: str | None = None
    vq_sha: str | None = None
    studio_dir: str | None = None
    plugin_dirs: dict[str, str] = field(default_factory=dict)
    valid_files: int = 1
    skipped_corrupt_files: int = 0
    pytest_exit_code: int | None = None


@dataclass(frozen=True)
class CoverageStats:
    """Line-level coverage totals."""

    covered: int
    statements: int
    missing: int
    excluded: int = 0

    @property
    def percent(self) -> float:
        return (self.covered / self.statements) * 100.0 if self.statements > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "covered_lines": self.covered,
            "num_statements": self.statements,
            "missing_lines": self.missing,
            "excluded_lines": self.excluded,
            "percent_covered": round(self.percent, 2),
        }


@dataclass(frozen=True)
class FileCoverage:
    """Normalized per-file coverage stats."""

    rel_path: str
    subsystem: str
    is_packaging: bool
    stats: CoverageStats


@dataclass(frozen=True)
class GroupReport:
    """Aggregated coverage stats for a logical group of layers."""

    key: str
    title: str
    layers: tuple[str, ...]
    inputs_count: int
    raw: CoverageStats
    runtime_only: CoverageStats
    files: dict[str, FileCoverage]


@dataclass(frozen=True)
class FullReport:
    """Complete multi-layer coverage report."""

    generated_at_utc: str
    studio_sha: str | None
    studio_e2e_sha: str | None
    vq_sha: str | None
    inputs: tuple[CollectedInput, ...]
    warnings: tuple[str, ...]
    groups: dict[str, GroupReport]


@dataclass(frozen=True)
class ReportConfig:
    """Options controlling report generation."""

    inputs: tuple[Path, ...]
    studio_dir: Path
    plugin_dirs: dict[str, Path] = field(default_factory=dict)
    report_python: Path = field(default_factory=lambda: Path(sys.executable))
    coverage_version: str = DEFAULT_COVERAGE_VERSION
    cache_dir: Path = field(default_factory=lambda: Path("tmp") / "cov-cache")
    json_out: Path | None = None
    html_dir: Path | None = None
    markdown_out: Path | None = None
    badges_dir: Path | None = None
    update_readme: Path | None = None
    github_step_summary: bool = False


def _infer_layer(name: str) -> str:
    lower = name.lower()
    for token, layer in (("unit", "unit"), ("qt", "qt"), ("plugin", "plugins")):
        if token in lower:
            return layer
    return "e2e"


def _opt_str(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    return str(val) if val else None


def _load_meta_input(meta_path: Path) -> tuple[CollectedInput | None, str | None]:
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"Failed to parse metadata file {meta_path}: {exc}"
    if not isinstance(raw, dict):
        return None, f"Metadata file {meta_path} does not contain a JSON object."

    stem = meta_path.name.removesuffix(".meta.json")
    label_hint = raw.get("label") or stem
    if "coverage_file" in raw:
        cov_name = raw["coverage_file"]
        if cov_name is None:
            return None, (
                f"Metadata {meta_path} explicitly recorded no coverage data "
                f"for {label_hint!r} (coverage_file=null)."
            )
        if not isinstance(cov_name, str) or not cov_name.strip():
            return None, f"Metadata {meta_path} has invalid coverage_file value: {cov_name!r}."
        cov_path = (meta_path.parent / cov_name).resolve()
    else:
        cov_path = (meta_path.parent / f"{stem}.coverage").resolve()

    if not validate_coverage_sqlite(cov_path):
        return None, f"No valid coverage data file found for {label_hint!r} ({cov_path})."

    layer = str(raw.get("layer") or _infer_layer(meta_path.name))
    raw_plugins = raw.get("plugin_dirs")
    pmap = {str(k): str(v) for k, v in raw_plugins.items()} if isinstance(raw_plugins, dict) else {}
    rc_val = raw.get("pytest_exit_code")
    return (
        CollectedInput(
            coverage_path=cov_path,
            layer=layer,
            label=str(raw.get("label") or layer),
            meta_path=meta_path.resolve(),
            platform=str(raw.get("platform") or "unknown"),
            python_version=str(raw.get("python_version") or "unknown"),
            qpa_platform=str(raw.get("qpa_platform") or ""),
            timestamp_utc=str(raw.get("timestamp_utc") or ""),
            studio_sha=_opt_str(raw, "studio_sha"),
            studio_e2e_sha=_opt_str(raw, "studio_e2e_sha"),
            vq_sha=_opt_str(raw, "vq_sha"),
            studio_dir=_opt_str(raw, "studio_dir"),
            plugin_dirs=pmap,
            valid_files=int(raw.get("valid_files") or 0),
            skipped_corrupt_files=int(raw.get("skipped_corrupt_files") or 0),
            pytest_exit_code=int(rc_val) if isinstance(rc_val, int) else None,
        ),
        None,
    )


def _scan_input_paths(input_paths: Sequence[Path]) -> tuple[list[Path], list[Path], list[str]]:
    meta_files: list[Path] = []
    cov_files: list[Path] = []
    warnings: list[str] = []
    for raw_path in input_paths:
        path = raw_path.expanduser().resolve()
        if not path.exists():
            warnings.append(f"Input path does not exist: {path}")
        elif path.is_dir():
            meta_files.extend(path.rglob("*.meta.json"))
            cov_files.extend(path.rglob("*.coverage"))
        elif path.name.endswith(".meta.json"):
            meta_files.append(path)
        elif path.suffix == ".coverage":
            cov_files.append(path)
            if (sibling := path.with_name(f"{path.stem}.meta.json")).is_file():
                meta_files.append(sibling)
    return sorted(set(meta_files)), sorted(set(cov_files)), warnings


def discover_inputs(input_paths: Sequence[Path]) -> tuple[list[CollectedInput], list[str]]:
    """Recursively discover ``*.meta.json`` and ``*.coverage`` inputs."""
    meta_files, cov_files, warnings = _scan_input_paths(input_paths)
    discovered: dict[Path, CollectedInput] = {}
    for meta_path in meta_files:
        item, err = _load_meta_input(meta_path)
        if err is not None:
            warnings.append(err)
        elif item is not None:
            discovered[item.coverage_path] = item

    for cov_path in cov_files:
        resolved = cov_path.resolve()
        if resolved in discovered:
            continue
        if resolved.with_name(f"{resolved.stem}.meta.json").is_file():
            continue
        if not validate_coverage_sqlite(resolved):
            warnings.append(f"Skipping unreadable or corrupt coverage file: {resolved}")
            continue
        discovered[resolved] = CollectedInput(
            coverage_path=resolved,
            layer=_infer_layer(resolved.stem),
            label=resolved.stem,
        )
    ordered = sorted(discovered.values(), key=lambda x: (x.layer, x.label, str(x.coverage_path)))
    return ordered, warnings


def check_sha_consistency(
    inputs: Sequence[CollectedInput],
    studio_head_sha: str | None = None,
) -> list[str]:
    """Warn if inputs were collected against different ``studio_sha`` commits."""
    warnings: list[str] = []
    by_sha: dict[str, list[str]] = {}
    for item in inputs:
        if item.studio_sha is not None and item.studio_sha:
            by_sha.setdefault(item.studio_sha, []).append(f"{item.label} ({item.layer})")

    if len(by_sha) > 1:
        parts = [f"{sha[:12]}: {', '.join(labels)}" for sha, labels in sorted(by_sha.items())]
        warnings.append(f"Combined coverage inputs disagree on studio_sha ({'; '.join(parts)}).")

    if studio_head_sha is not None and studio_head_sha and by_sha and studio_head_sha not in by_sha:
        collected = ", ".join(sha[:12] for sha in sorted(by_sha))
        warnings.append(
            f"Report studio_dir HEAD ({studio_head_sha[:12]}) differs from collected "
            f"studio_sha ({collected})."
        )

    warnings.extend(
        f"Input {item.label!r} ({item.layer}) skipped {item.skipped_corrupt_files} "
        "corrupt/empty .coverage shard(s)."
        for item in inputs
        if item.skipped_corrupt_files > 0
    )
    return warnings


def classify_subsystem(rel_path: str) -> str:
    """Map a normalized canonical relative path to a subsystem label."""
    if rel_path.startswith("plugin:"):
        return rel_path.split("/", 1)[0]
    if rel_path.startswith(("packages/nulz-studio-sdk/", "nulz_studio_sdk/")):
        return "nulz_studio_sdk"
    if rel_path.startswith("nulz/"):
        parts = rel_path.split("/")
        return "nulz (core)" if len(parts) == 2 else f"nulz/{parts[1]}"
    return rel_path.split("/", 1)[0]


def normalize_reported_path(
    raw_path: str,
    studio_dir: Path,
    plugin_dirs: Mapping[str, Path],
) -> str | None:
    """Normalize a coverage JSON path into canonical POSIX studio/plugin coordinates."""
    cand = Path(raw_path)
    resolved = cand.resolve() if cand.is_absolute() else (studio_dir / cand).resolve()
    try:
        rel = resolved.relative_to(studio_dir.resolve()).as_posix()
    except ValueError:
        for name, pdir in plugin_dirs.items():
            try:
                return f"plugin:{name}/{resolved.relative_to(pdir.resolve()).as_posix()}"
            except ValueError:
                continue
        return None
    if rel.startswith(("nulz/", "packages/nulz-studio-sdk/src/nulz_studio_sdk/")):
        return rel
    return None


def sum_stats(files: Sequence[FileCoverage]) -> CoverageStats:
    """Sum coverage stats across ``files``."""
    return CoverageStats(
        covered=sum(f.stats.covered for f in files),
        statements=sum(f.stats.statements for f in files),
        missing=sum(f.stats.missing for f in files),
        excluded=sum(f.stats.excluded for f in files),
    )


def parse_coverage_json(
    doc: Mapping[str, Any],
    studio_dir: Path,
    plugin_dirs: Mapping[str, Path],
) -> dict[str, FileCoverage]:
    """Parse ``coverage json`` payload into normalized ``FileCoverage`` records."""
    files_map: dict[str, FileCoverage] = {}
    for raw_key, entry in doc.get("files", {}).items():
        norm = normalize_reported_path(str(raw_key), studio_dir, plugin_dirs)
        if norm is None:
            continue
        summary = entry.get("summary", {})
        stats = CoverageStats(
            covered=int(summary.get("covered_lines", 0)),
            statements=int(summary.get("num_statements", 0)),
            missing=int(summary.get("missing_lines", 0)),
            excluded=int(summary.get("excluded_lines", 0)),
        )
        files_map[norm] = FileCoverage(
            rel_path=norm,
            subsystem=classify_subsystem(norm),
            is_packaging=norm in PACKAGING_ONLY_FILES,
            stats=stats,
        )
    return files_map


def _fmt_pct(stats: CoverageStats | None) -> str:
    return f"{stats.percent:.1f}%" if stats is not None and stats.statements > 0 else "-"


def _fmt_ratio(stats: CoverageStats | None) -> str:
    return f"{stats.covered:,} / {stats.statements:,}" if stats is not None else "-"


def _md_table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], *, right_from: int = 1
) -> list[str]:
    aligns = ["---" if i < right_from else "---:" for i in range(len(headers))]
    return [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(aligns) + " |",
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _bucket_rows(
    report: FullReport,
    *,
    group_keys: Sequence[str],
    name_key: str,
    only_plugins: bool = False,
) -> list[dict[str, Any]]:
    ref = report.groups.get("total") or next(iter(report.groups.values()), None)
    if ref is None:
        return []
    subs = sorted(
        {
            f.subsystem
            for f in ref.files.values()
            if not only_plugins or f.rel_path.startswith("plugin:")
        }
    )
    rows: list[dict[str, Any]] = []
    for sub in subs:
        ref_files = [f for f in ref.files.values() if f.subsystem == sub]
        group_map = {
            k: (
                sum_stats([f for f in g.files.values() if f.subsystem == sub])
                if (g := report.groups.get(k)) is not None
                else None
            )
            for k in group_keys
        }
        rows.append(
            {
                name_key: sub.removeprefix("plugin:") if only_plugins else sub,
                "files": len(ref_files),
                "statements": sum(f.stats.statements for f in ref_files),
                "groups": group_map,
            }
        )
    return rows


def _subsystem_rows(report: FullReport) -> list[dict[str, Any]]:
    return _bucket_rows(
        report,
        group_keys=("unit", "qt", "studio_self", "e2e_all", "total"),
        name_key="subsystem",
    )


def _plugin_rows(report: FullReport) -> list[dict[str, Any]]:
    return _bucket_rows(
        report,
        group_keys=("e2e_plugins", "e2e_all", "total"),
        name_key="plugin",
        only_plugins=True,
    )


def _lowest_files(primary: GroupReport | None, *, limit: int = 20) -> list[FileCoverage]:
    if primary is None:
        return []
    items = [
        f
        for f in primary.files.values()
        if not f.is_packaging and not f.rel_path.startswith("plugin:") and f.stats.statements > 0
    ]
    items.sort(key=lambda f: (f.stats.percent, -f.stats.missing, f.rel_path))
    return items[:limit]


def _lookup_stats(grp: GroupReport | None, rel_path: str) -> CoverageStats | None:
    return grp.files[rel_path].stats if grp is not None and rel_path in grp.files else None


def _short_sha(sha: str | None, fallback: str = "unknown") -> str:
    return sha[:12] if sha is not None and sha else fallback


def _lowest_section(
    heading: str,
    empty_msg: str,
    primary: GroupReport | None,
    extra_cols: Sequence[tuple[str, GroupReport | None]],
    primary_col: str,
) -> list[str]:
    lines = ["", heading, ""]
    if primary is None:
        return [*lines, empty_msg]
    headers = ("File", "Stmts", *(name for name, _ in extra_cols), primary_col)
    rows = [
        (
            f"`{f.rel_path}`",
            f"{f.stats.statements:,}",
            *(_fmt_pct(_lookup_stats(grp, f.rel_path)) for _, grp in extra_cols),
            _fmt_pct(f.stats),
        )
        for f in _lowest_files(primary)
    ]
    return [*lines, *_md_table(headers, rows)]


def _plugins_md_section(report: FullReport) -> list[str]:
    plugin_rows = _plugin_rows(report)
    if not plugin_rows:
        return []
    hdr = (
        "Plugin",
        "Files",
        "Stmts",
        "E2E Plugins %",
        "E2E All %",
        "Total Covered / Stmts",
        "Total %",
    )
    rows = [
        (
            f"`{r['plugin']}`",
            str(r["files"]),
            f"{r['statements']:,}",
            _fmt_pct(r["groups"]["e2e_plugins"]),
            _fmt_pct(r["groups"]["e2e_all"]),
            _fmt_ratio(r["groups"]["total"]),
            _fmt_pct(r["groups"]["total"]),
        )
        for r in plugin_rows
    ]
    return [
        "",
        "## External Plugins",
        "",
        *_md_table(hdr, rows),
        "",
        "External plugins are tracked separately and excluded from studio Totals above.",
    ]


def format_full_markdown(report: FullReport) -> str:
    """Render the full ``docs/coverage.md`` Markdown report."""
    lines = [
        "# nulz studio Coverage Report",
        "",
        f"- **Generated (UTC):** `{report.generated_at_utc}`",
        f"- **studio SHA:** `{_short_sha(report.studio_sha)}`",
        f"- **studio-e2e SHA:** `{_short_sha(report.studio_e2e_sha)}`",
        f"- **vq SHA:** `{_short_sha(report.vq_sha, 'n/a')}`",
        "",
    ]
    if report.warnings:
        lines.extend(["> [!WARNING]", *(f"> - {w}" for w in report.warnings), ""])

    tot_rows = [
        (
            title,
            _fmt_ratio(grp.raw if grp else None),
            _fmt_pct(grp.raw if grp else None),
            _fmt_ratio(grp.runtime_only if grp else None),
            _fmt_pct(grp.runtime_only if grp else None),
        )
        for key, title, _ in AGGREGATE_SPECS
        for grp in (report.groups.get(key),)
    ]
    excluded = ", ".join(f"`{p}`" for p in sorted(PACKAGING_ONLY_FILES))
    sub_cols = ("unit", "qt", "studio_self", "e2e_all", "total")
    sub_rows = [
        (
            f"`{r['subsystem']}`",
            str(r["files"]),
            f"{r['statements']:,}",
            *(_fmt_pct(r["groups"][k]) for k in sub_cols),
        )
        for r in _subsystem_rows(report)
    ]
    tot_hdr = (
        "Scope",
        "Raw Covered / Stmts",
        "Raw %",
        "Runtime-Only Covered / Stmts",
        "Runtime-Only %",
    )
    sub_hdr = (
        "Subsystem",
        "Files",
        "Stmts",
        "Unit %",
        "Qt %",
        "Studio Self %",
        "E2E All %",
        "Total %",
    )
    lines.extend(
        [
            "## Totals",
            "",
            *_md_table(tot_hdr, tot_rows),
            "",
            f"*Runtime-Only* excludes build and packaging-only scripts: {excluded}.",
            *_plugins_md_section(report),
            "",
            "## Subsystem Breakdown",
            "",
            *_md_table(sub_hdr, sub_rows),
        ]
    )

    e2e_grp = report.groups.get("e2e_all") or report.groups.get("e2e_suites")
    total_grp = report.groups.get("total")
    self_grp = report.groups.get("studio_self")
    lines.extend(
        _lowest_section(
            "## Lowest E2E Coverage Files (Runtime-Only)",
            "No E2E coverage inputs were included.",
            e2e_grp,
            (("Total %", total_grp),),
            "E2E %",
        )
    )
    lines.extend(
        _lowest_section(
            "## Lowest Total Coverage Files (Runtime-Only)",
            "No total coverage data available.",
            total_grp,
            (("Studio Self %", self_grp), ("E2E All %", e2e_grp)),
            "Total %",
        )
    )

    inp_hdr = (
        "Label",
        "Layer",
        "Platform",
        "Python",
        "QPA",
        "Valid Shards",
        "Skipped Corrupt",
        "Exit Code",
    )
    inp_rows = [
        (
            f"`{i.label}`",
            f"`{i.layer}`",
            f"`{i.platform}`",
            f"`{i.python_version}`",
            f"`{i.qpa_platform or '-'}`",
            str(i.valid_files),
            str(i.skipped_corrupt_files),
            str(i.pytest_exit_code) if i.pytest_exit_code is not None else "-",
        )
        for i in report.inputs
    ]
    lines.extend(["", "## Collected Inputs", "", *_md_table(inp_hdr, inp_rows, right_from=5)])
    return "\n".join(lines) + "\n"


def format_readme_snippet(report: FullReport) -> str:
    """Render compact coverage table for embedding between README markers."""
    studio_short = _short_sha(report.studio_sha)
    date_part = report.generated_at_utc.split("T", 1)[0]
    rows = [
        (title, _fmt_pct(grp.raw if grp else None), _fmt_pct(grp.runtime_only if grp else None))
        for key, title, _ in AGGREGATE_SPECS
        if key in {"studio_self", "e2e_suites", "e2e_plugins", "e2e_all", "total"}
        for grp in (report.groups.get(key),)
    ]
    return "\n".join(
        [
            f"Latest measured snapshot (`nulz-org/studio@{studio_short}`, {date_part}):",
            "",
            *_md_table(("Scope", "Raw", "Runtime-Only"), rows),
        ]
    )


def format_step_summary(report: FullReport) -> str:
    """Render concise Markdown summary for ``$GITHUB_STEP_SUMMARY``."""
    lines = ["### Coverage Summary", ""]
    if report.warnings:
        lines.extend(["> **Warnings:**", *(f"> - {w}" for w in report.warnings), ""])
    rows = [
        (title, _fmt_ratio(grp.raw), _fmt_pct(grp.raw), _fmt_pct(grp.runtime_only))
        for key, title, _ in AGGREGATE_SPECS
        if (grp := report.groups.get(key)) is not None
    ]
    lines.extend(_md_table(("Scope", "Raw Covered / Stmts", "Raw %", "Runtime-Only %"), rows))
    plugin_rows = _plugin_rows(report)
    if plugin_rows:
        p_rows = [
            (
                f"`{r['plugin']}`",
                _fmt_ratio(r["groups"]["total"]),
                _fmt_pct(r["groups"]["e2e_plugins"]),
                _fmt_pct(r["groups"]["total"]),
            )
            for r in plugin_rows
        ]
        lines.extend(
            [
                "",
                "#### External Plugins",
                "",
                *_md_table(("Plugin", "Total Covered / Stmts", "E2E Plugins %", "Total %"), p_rows),
            ]
        )
    lines.extend(["", f"Measured against `nulz-org/studio@{_short_sha(report.studio_sha)}`."])
    return "\n".join(lines) + "\n"


def update_readme_file(readme_path: Path, snippet: str) -> None:
    """Replace content strictly between coverage summary markers in ``readme_path``."""
    content = readme_path.read_text(encoding="utf-8")
    start_idx = content.find(README_START_MARKER)
    end_idx = content.find(README_END_MARKER)
    if start_idx < 0 or end_idx < start_idx:
        raise ValueError(
            f"Missing {README_START_MARKER} / {README_END_MARKER} markers in {readme_path}."
        )
    before = content[: start_idx + len(README_START_MARKER)]
    readme_path.write_text(f"{before}\n{snippet.strip()}\n{content[end_idx:]}", encoding="utf-8")


def _serialize_input(item: CollectedInput) -> dict[str, Any]:
    data = asdict(item)
    data["coverage_path"] = str(item.coverage_path)
    data["meta_path"] = str(item.meta_path) if item.meta_path is not None else None
    for omit_key in ("studio_dir", "plugin_dirs"):
        data.pop(omit_key, None)
    return data


def _serialize_group(grp: GroupReport) -> dict[str, Any]:
    return {
        "title": grp.title,
        "layers": list(grp.layers),
        "inputs_count": grp.inputs_count,
        "raw": grp.raw.to_dict(),
        "runtime_only": grp.runtime_only.to_dict(),
        "files": {
            rel: {"subsystem": f.subsystem, "is_packaging": f.is_packaging, **f.stats.to_dict()}
            for rel, f in sorted(grp.files.items())
        },
    }


def _serialize_bucket(row: Mapping[str, Any], name_key: str) -> dict[str, Any]:
    return {
        name_key: row[name_key],
        "files": row["files"],
        "statements": row["statements"],
        "groups": {k: (v.to_dict() if v is not None else None) for k, v in row["groups"].items()},
    }


def report_to_json_dict(report: FullReport) -> dict[str, Any]:
    """Convert ``FullReport`` to a JSON-serializable dictionary."""
    return {
        "generated_at_utc": report.generated_at_utc,
        "studio_sha": report.studio_sha,
        "studio_e2e_sha": report.studio_e2e_sha,
        "vq_sha": report.vq_sha,
        "warnings": list(report.warnings),
        "packaging_only_files": sorted(PACKAGING_ONLY_FILES),
        "inputs": [_serialize_input(i) for i in report.inputs],
        "groups": {k: _serialize_group(g) for k, g in report.groups.items()},
        "subsystems": [_serialize_bucket(r, "subsystem") for r in _subsystem_rows(report)],
        "plugins": [_serialize_bucket(r, "plugin") for r in _plugin_rows(report)],
    }


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_report_outputs(config: ReportConfig, report: FullReport) -> None:
    """Write all requested report output files and GitHub Step Summary."""
    if config.json_out is not None:
        _write_text(config.json_out, json.dumps(report_to_json_dict(report), indent=2) + "\n")
    if config.markdown_out is not None:
        _write_text(config.markdown_out, format_full_markdown(report))
    if config.update_readme is not None:
        update_readme_file(config.update_readme, format_readme_snippet(report))
    if config.github_step_summary and (sp := os.environ.get("GITHUB_STEP_SUMMARY", "").strip()):
        target = Path(sp)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write("\n" + format_step_summary(report))
