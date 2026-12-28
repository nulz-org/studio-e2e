"""Toolkit-free JSON and Markdown performance regression report generator."""

from __future__ import annotations

import json
import platform
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

PerfMode = Literal["observe", "enforce"]
CheckKind = Literal["invariant", "guardrail", "metric"]
CheckGate = Literal["enforce", "observe", "warn"]
CheckStatus = Literal["pass", "warn", "fail_if_enforced", "fail"]

REPORT_SCHEMA_VERSION = 1
JSON_REPORT_NAME = "perf-report.json"
MARKDOWN_REPORT_NAME = "perf-report.md"

_STATUS_PRIORITY: dict[str, int] = {
    "pass": 0,
    "warn": 1,
    "fail_if_enforced": 2,
    "fail": 3,
}


@dataclass(frozen=True)
class PerfCheck:
    """Single deterministic invariant or runtime guardrail check result."""

    name: str
    kind: CheckKind
    status: CheckStatus
    actual: Any
    threshold: str
    gate: CheckGate = "enforce"
    unit: str = ""
    detail: str = ""
    issue_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "gate": self.gate,
            "status": self.status,
            "actual": self.actual,
            "threshold": self.threshold,
            "unit": self.unit,
            "detail": self.detail,
            "issue_ref": self.issue_ref,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PerfCheck:
        raw_kind = str(data.get("kind", "invariant"))
        kind: CheckKind = (
            raw_kind if raw_kind in ("invariant", "guardrail", "metric") else "invariant"
        )
        raw_status = str(data.get("status", "pass"))
        status: CheckStatus = (
            raw_status if raw_status in ("pass", "warn", "fail_if_enforced", "fail") else "warn"
        )
        raw_gate = data.get("gate")
        gate_str = str(raw_gate) if raw_gate is not None else ""
        gate: CheckGate
        if gate_str in ("enforce", "observe", "warn"):
            gate = gate_str
        elif status == "warn":
            gate = "warn"
        elif status == "fail_if_enforced":
            gate = "observe"
        else:
            gate = "enforce"
        return cls(
            name=str(data.get("name", "")),
            kind=kind,
            gate=gate,
            status=status,
            actual=data.get("actual"),
            threshold=str(data.get("threshold", "")),
            unit=str(data.get("unit", "")),
            detail=str(data.get("detail", "")),
            issue_ref=str(data.get("issue_ref", "")),
        )


def evaluate_check(  # noqa: PLR0913
    name: str,
    *,
    passed: bool,
    actual: Any,  # noqa: ANN401
    threshold: str,
    mode: PerfMode,
    kind: CheckKind = "invariant",
    warn_only: bool = False,
    enforced: bool = True,
    unit: str = "",
    detail: str = "",
    issue_ref: str = "",
) -> PerfCheck:
    """Build a ``PerfCheck`` applying ``observe`` vs ``enforce`` status semantics."""
    if warn_only:
        gate: CheckGate = "warn"
    elif mode == "enforce" and enforced:
        gate = "enforce"
    else:
        gate = "observe"

    if passed:
        status: CheckStatus = "pass"
    elif warn_only:
        status = "warn"
    elif mode == "enforce" and enforced:
        status = "fail"
    else:
        status = "fail_if_enforced"
    return PerfCheck(
        name=name,
        kind=kind,
        gate=gate,
        status=status,
        actual=actual,
        threshold=threshold,
        unit=unit,
        detail=detail,
        issue_ref=issue_ref,
    )


def aggregate_status(checks: Sequence[PerfCheck]) -> CheckStatus:
    """Return the highest-severity status across ``checks``."""
    best: CheckStatus = "pass"
    best_rank = 0
    for check in checks:
        rank = _STATUS_PRIORITY.get(check.status, 0)
        if rank > best_rank:
            best_rank = rank
            best = check.status
    return best


def current_platform_meta(*, qpa_platform: str | None = None) -> dict[str, Any]:
    """Return lightweight host metadata attached to recorded performance scenarios."""
    return {
        "os": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "sys_platform": sys.platform,
        "qpa_platform": qpa_platform or "",
        "recorded_at": datetime.now(tz=UTC).isoformat(timespec="seconds"),
    }


@dataclass(frozen=True)
class PerfScenarioResult:
    """Structured metrics and check outcomes for one E2E performance scenario."""

    scenario_id: str
    suite: str
    title: str
    mode: PerfMode
    status: CheckStatus
    duration_s: float
    metrics: dict[str, Any] = field(default_factory=dict)
    checks: tuple[PerfCheck, ...] = ()
    issues: tuple[str, ...] = ()
    notes: str = ""
    platform: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "suite": self.suite,
            "title": self.title,
            "mode": self.mode,
            "status": self.status,
            "duration_s": round(float(self.duration_s), 3),
            "metrics": dict(self.metrics),
            "checks": [check.to_dict() for check in self.checks],
            "issues": list(self.issues),
            "notes": self.notes,
            "platform": dict(self.platform),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PerfScenarioResult:
        raw_mode = str(data.get("mode", "observe"))
        mode: PerfMode = "enforce" if raw_mode == "enforce" else "observe"
        raw_status = str(data.get("status", "pass"))
        status: CheckStatus = (
            raw_status if raw_status in ("pass", "warn", "fail_if_enforced", "fail") else "warn"
        )
        raw_checks = data.get("checks")
        checks = (
            tuple(PerfCheck.from_dict(item) for item in raw_checks if isinstance(item, Mapping))
            if isinstance(raw_checks, list)
            else ()
        )
        raw_issues = data.get("issues")
        issues = (
            tuple(str(item) for item in raw_issues) if isinstance(raw_issues, (list, tuple)) else ()
        )
        raw_metrics = data.get("metrics")
        raw_plat = data.get("platform")
        return cls(
            scenario_id=str(data.get("scenario_id", "")),
            suite=str(data.get("suite", "")),
            title=str(data.get("title", "")),
            mode=mode,
            status=status,
            duration_s=float(data.get("duration_s", 0.0)),
            metrics=dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {},
            checks=checks,
            issues=issues,
            notes=str(data.get("notes", "")),
            platform=dict(raw_plat) if isinstance(raw_plat, Mapping) else {},
        )


def enforce_scenario_results(results: Sequence[PerfScenarioResult]) -> None:
    """Raise ``AssertionError`` if any ``enforce``-mode scenario has failing checks."""
    sections: list[str] = []
    for result in results:
        if result.mode != "enforce":
            continue
        failed = [check for check in result.checks if check.status == "fail"]
        if not failed:
            continue
        lines = [f"Performance scenario {result.scenario_id!r} failed in enforce mode:"]
        for check in failed:
            suffix = f" ({check.issue_ref})" if check.issue_ref else ""
            detail = f" - {check.detail}" if check.detail else ""
            lines.append(
                f"  - {check.name}: actual={check.actual!r} {check.unit} "
                f"(expected {check.threshold}){suffix}{detail}"
            )
        sections.append("\n".join(lines))
    if sections:
        raise AssertionError("\n".join(sections))


def enforce_scenario_checks(result: PerfScenarioResult) -> None:
    """Raise ``AssertionError`` in ``enforce`` mode if any check failed."""
    enforce_scenario_results((result,))


def _load_existing_scenarios(json_path: Path) -> dict[str, PerfScenarioResult]:
    if not json_path.is_file():
        return {}
    try:
        doc = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    raw_scenarios = doc.get("scenarios")
    if not isinstance(raw_scenarios, list):
        return {}
    loaded: dict[str, PerfScenarioResult] = {}
    for item in raw_scenarios:
        if isinstance(item, Mapping):
            parsed = PerfScenarioResult.from_dict(item)
            if parsed.scenario_id:
                loaded[parsed.scenario_id] = parsed
    return loaded


def _count_scenario_statuses(scenarios: Sequence[PerfScenarioResult]) -> dict[str, int]:
    counts = {"pass": 0, "warn": 0, "fail_if_enforced": 0, "fail": 0}
    for scenario in scenarios:
        if scenario.status in counts:
            counts[scenario.status] += 1
    return counts


def _count_check_statuses(scenarios: Sequence[PerfScenarioResult]) -> dict[str, int]:
    counts = {"pass": 0, "warn": 0, "fail_if_enforced": 0, "fail": 0}
    for scenario in scenarios:
        for check in scenario.checks:
            if check.status in counts:
                counts[check.status] += 1
    return counts


def _esc_md(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _fmt_num(value: object, *, decimals: int = 1, suffix: str = "") -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return f"{float(value):.{decimals}f}{suffix}"


def _format_lag_cell(metrics: Mapping[str, Any]) -> str:
    lag = metrics.get("event_loop_lag_ms")
    if not isinstance(lag, Mapping):
        return "-"
    p50 = _fmt_num(lag.get("p50"))
    p95 = _fmt_num(lag.get("p95"))
    mx = _fmt_num(lag.get("max"))
    return f"{p50} / {p95} / {mx}"


def _format_actual_value(check: PerfCheck) -> str:
    val = check.actual
    if isinstance(val, bool):
        text = "true" if val else "false"
    elif isinstance(val, float):
        text = f"{val:.2f}"
    else:
        text = str(val)
    return f"{text} {check.unit}".strip()


def _format_key_highlight(metrics: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if "telemetry_frame_hz" in metrics:
        parts.append(f"CAN {_fmt_num(metrics['telemetry_frame_hz'], decimals=0)} fps")
    if "mlg_row_rate_hz" in metrics:
        parts.append(f"MLG {_fmt_num(metrics['mlg_row_rate_hz'], decimals=1)} Hz")
    if "mlg_field_count" in metrics:
        parts.append(f"fields={metrics['mlg_field_count']}")
    if "edit_latency_p95_ms" in metrics:
        parts.append(f"edit p95={_fmt_num(metrics['edit_latency_p95_ms'], decimals=1)} ms")
    if "segment_widget_replacements" in metrics:
        parts.append(f"seg_repl={metrics['segment_widget_replacements']}")
    if "history_span_s" in metrics:
        parts.append(f"span={_fmt_num(metrics['history_span_s'], decimals=1)} s")
    return ", ".join(parts) if parts else "-"


def render_markdown_report(
    scenarios: Sequence[PerfScenarioResult],
    *,
    generated_at: str,
) -> str:
    """Render a concise GitHub-friendly Markdown performance summary."""
    sc_counts = _count_scenario_statuses(scenarios)
    chk_counts = _count_check_statuses(scenarios)
    modes = sorted({s.mode for s in scenarios})
    mode_label = ", ".join(modes) if modes else "observe"
    suites = sorted({s.suite for s in scenarios if s.suite})
    suite_label = ", ".join(suites) if suites else "-"

    lines = [
        "## Performance Regression Report",
        "",
        f"- Mode: `{mode_label}` | Suites: `{suite_label}` | Generated: `{generated_at}`",
        (
            f"- Scenarios ({len(scenarios)}): "
            f"`pass={sc_counts['pass']}`, `warn={sc_counts['warn']}`, "
            f"`fail_if_enforced={sc_counts['fail_if_enforced']}`, `fail={sc_counts['fail']}`"
        ),
        (
            f"- Checks ({sum(chk_counts.values())}): "
            f"`pass={chk_counts['pass']}`, `warn={chk_counts['warn']}`, "
            f"`fail_if_enforced={chk_counts['fail_if_enforced']}`, `fail={chk_counts['fail']}`"
        ),
        "",
        "### Scenario Summary",
        "",
        (
            "| Scenario | Suite | Status | Duration (s) | "
            "Lag p50/p95/max (ms) | CPU (ms/s) | RSS (MB) | Highlights |"
        ),
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    if not scenarios:
        lines.append("| _No scenarios recorded_ | - | - | - | - | - | - | - |")
    else:
        for sc in scenarios:
            rss_val = sc.metrics.get("rss_end_mb", sc.metrics.get("rss_peak_mb"))
            lines.append(
                "| "
                + " | ".join(
                    (
                        f"`{_esc_md(sc.scenario_id)}`",
                        _esc_md(sc.suite),
                        f"`{sc.status}`",
                        _fmt_num(sc.duration_s, decimals=2),
                        _esc_md(_format_lag_cell(sc.metrics)),
                        _fmt_num(sc.metrics.get("cpu_ms_per_s"), decimals=1),
                        _fmt_num(rss_val, decimals=1),
                        _esc_md(_format_key_highlight(sc.metrics)),
                    )
                )
                + " |"
            )

    lines.extend(
        [
            "",
            "### Invariants & Guardrails",
            "",
            "| Scenario | Check | Kind | Gate | Status | Actual | Threshold | Tracking |",
            "| --- | --- | --- | --- | --- | ---: | --- | --- |",
        ]
    )
    has_checks = False
    for sc in scenarios:
        for chk in sc.checks:
            has_checks = True
            lines.append(
                "| "
                + " | ".join(
                    (
                        f"`{_esc_md(sc.scenario_id)}`",
                        _esc_md(chk.name),
                        chk.kind,
                        f"`{chk.gate}`",
                        f"`{chk.status}`",
                        _esc_md(_format_actual_value(chk)),
                        _esc_md(chk.threshold),
                        _esc_md(chk.issue_ref or "-"),
                    )
                )
                + " |"
            )
    if not has_checks:
        lines.append("| _No checks recorded_ | - | - | - | - | - | - | - |")

    return "\n".join(lines) + "\n"


def write_perf_report(
    report_dir: Path,
    scenarios: Sequence[PerfScenarioResult],
    *,
    merge_existing: bool = True,
    json_filename: str = JSON_REPORT_NAME,
    markdown_filename: str = MARKDOWN_REPORT_NAME,
) -> tuple[Path, Path]:
    """Write combined JSON and Markdown performance reports to ``report_dir``."""
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / json_filename
    md_path = report_dir / markdown_filename

    merged = _load_existing_scenarios(json_path) if merge_existing else {}
    for scenario in scenarios:
        merged[scenario.scenario_id] = scenario

    ordered = sorted(merged.values(), key=lambda s: (s.suite, s.scenario_id))
    generated_at = datetime.now(tz=UTC).isoformat(timespec="seconds")
    payload: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": generated_at,
        "summary": {
            "total_scenarios": len(ordered),
            "scenario_statuses": _count_scenario_statuses(ordered),
            "check_statuses": _count_check_statuses(ordered),
        },
        "scenarios": [sc.to_dict() for sc in ordered],
    }
    json_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    md_path.write_text(
        render_markdown_report(ordered, generated_at=generated_at),
        encoding="utf-8",
        newline="\n",
    )
    return json_path, md_path


class PerfScenarioRecorder:
    """Convenience helper binding mode, report_dir, and host metadata for a test."""

    def __init__(
        self,
        *,
        mode: PerfMode,
        report_dir: Path,
        qpa_platform: str | None = None,
    ) -> None:
        self.mode: PerfMode = mode
        self.report_dir = report_dir
        self.qpa_platform = qpa_platform

    def check(  # noqa: PLR0913
        self,
        name: str,
        *,
        passed: bool,
        actual: Any,  # noqa: ANN401
        threshold: str,
        kind: CheckKind = "invariant",
        warn_only: bool = False,
        enforced: bool = True,
        unit: str = "",
        detail: str = "",
        issue_ref: str = "",
    ) -> PerfCheck:
        return evaluate_check(
            name,
            passed=passed,
            actual=actual,
            threshold=threshold,
            mode=self.mode,
            kind=kind,
            warn_only=warn_only,
            enforced=enforced,
            unit=unit,
            detail=detail,
            issue_ref=issue_ref,
        )

    def record(  # noqa: PLR0913
        self,
        *,
        scenario_id: str,
        suite: str,
        title: str,
        duration_s: float,
        metrics: Mapping[str, Any],
        checks: Sequence[PerfCheck],
        issues: Sequence[str] = (),
        notes: str = "",
        enforce: bool = True,
    ) -> PerfScenarioResult:
        """Persist scenario metrics to JSON/Markdown and optionally enforce gates."""
        check_tuple = tuple(checks)
        result = PerfScenarioResult(
            scenario_id=scenario_id,
            suite=suite,
            title=title,
            mode=self.mode,
            status=aggregate_status(check_tuple),
            duration_s=float(duration_s),
            metrics=dict(metrics),
            checks=check_tuple,
            issues=tuple(issues),
            notes=notes,
            platform=current_platform_meta(qpa_platform=self.qpa_platform),
        )
        write_perf_report(self.report_dir, (result,), merge_existing=True)
        if enforce:
            enforce_scenario_checks(result)
        return result

    def enforce_results(self, results: Sequence[PerfScenarioResult]) -> None:
        """Enforce checks across multiple previously recorded scenarios."""
        enforce_scenario_results(results)


__all__ = [
    "JSON_REPORT_NAME",
    "MARKDOWN_REPORT_NAME",
    "REPORT_SCHEMA_VERSION",
    "CheckGate",
    "CheckKind",
    "CheckStatus",
    "PerfCheck",
    "PerfMode",
    "PerfScenarioRecorder",
    "PerfScenarioResult",
    "aggregate_status",
    "current_platform_meta",
    "enforce_scenario_checks",
    "enforce_scenario_results",
    "evaluate_check",
    "render_markdown_report",
    "write_perf_report",
]
