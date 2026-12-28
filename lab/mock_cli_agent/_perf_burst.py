"""High-frequency Markdown, thinking, and tool-activity streaming burst generator."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

PERF_STREAM_BURST_TRIGGER = "E2E_PERF_STREAM_BURST"
PERF_BURST_START_MARKER = "PERF_STREAM_BURST_START"
PERF_BURST_END_MARKER = "PERF_STREAM_BURST_END"

_BURST_SPEC_RE = re.compile(r"\bE2E_PERF_STREAM_BURST(?:=([A-Za-z0-9_=.,-]+))?\b")
_DEFAULT_TEXT_CHUNKS = 600
_DEFAULT_THINKING_CHUNKS = 120
_DEFAULT_TABLE_ROWS = 14
_DEFAULT_DELAY_MS = 2.0


@dataclass(frozen=True)
class PerfBurstSpec:
    """Parameters controlling a deterministic streaming burst in ``mock_cli``."""

    text_chunks: int = _DEFAULT_TEXT_CHUNKS
    thinking_chunks: int = _DEFAULT_THINKING_CHUNKS
    table_rows: int = _DEFAULT_TABLE_ROWS
    delay_ms: float = _DEFAULT_DELAY_MS


def parse_perf_burst_spec(user_text: str) -> PerfBurstSpec | None:
    """Parse ``E2E_PERF_STREAM_BURST`` and optional ``k=v`` overrides from prompt text."""
    match = _BURST_SPEC_RE.search(user_text)
    if match is None:
        return None
    raw_opts = match.group(1) or ""
    text_chunks = _DEFAULT_TEXT_CHUNKS
    thinking_chunks = _DEFAULT_THINKING_CHUNKS
    table_rows = _DEFAULT_TABLE_ROWS
    delay_ms = _DEFAULT_DELAY_MS
    for token in raw_opts.split(","):
        cleaned = token.strip()
        if not cleaned or "=" not in cleaned:
            continue
        key, val = cleaned.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        try:
            if key in {"chunks", "text_chunks"}:
                text_chunks = max(100, min(2000, int(val)))
            elif key in {"thinking", "thinking_chunks"}:
                thinking_chunks = max(20, min(500, int(val)))
            elif key in {"rows", "table_rows"}:
                table_rows = max(4, min(60, int(val)))
            elif key == "delay_ms":
                delay_ms = max(0.0, min(50.0, float(val)))
        except ValueError:
            continue
    return PerfBurstSpec(
        text_chunks=text_chunks,
        thinking_chunks=thinking_chunks,
        table_rows=table_rows,
        delay_ms=delay_ms,
    )


def _split_into_target_chunks(text: str, target_chunks: int) -> list[str]:
    if not text:
        return []
    count = max(1, int(target_chunks))
    if len(text) <= count:
        return list(text)
    chunks: list[str] = []
    total = len(text)
    for idx in range(count):
        start = (idx * total) // count
        end = ((idx + 1) * total) // count
        if end > start:
            chunks.append(text[start:end])
    return chunks


def build_perf_burst_payload(spec: PerfBurstSpec) -> tuple[list[str], list[str], str]:
    """Build deterministic ``(thinking_chunks, text_chunks, full_text)`` for ``spec``."""
    thinking_lines = [
        (
            f"Evaluating telemetry pass {idx:03d}: "
            "checking RPM, load, ignition, and fuel trim curves.\n"
        )
        for idx in range(1, 25)
    ]
    thinking_chunks = _split_into_target_chunks("".join(thinking_lines), spec.thinking_chunks)

    table_lines = [
        f"{PERF_BURST_START_MARKER}\n\n",
        "### High-Frequency Telemetry Calibration Summary\n\n",
        "| Channel | Min | Avg | Max | Unit | Source | Status | Diagnostic Note |\n",
        "| --- | ---: | ---: | ---: | --- | --- | --- | --- |\n",
    ]
    for row in range(1, spec.table_rows + 1):
        rpm_avg = 1800 + row * 260
        load_avg = 24.0 + row * 4.5
        afr_avg = 14.7 - row * 0.14
        table_lines.append(
            f"| perf_ch_{row:02d} | {rpm_avg - 400} | {rpm_avg} | {rpm_avg + 550} | "
            f"RPM | CAN-0x20{(row - 1) % 4} | OK | "
            f"load={load_avg:.1f}% afr={afr_avg:.2f} cell_ref=R{row:02d}C{(row % 8) + 1} |\n"
        )
    table_lines.append("\n### Follow-up Calibration Findings\n\n")
    table_lines.extend(
        f"- Finding {idx:02d}: Steady-state fueling band `{idx:02d}` remains within "
        f"`+/-1.5%` closed-loop tolerance across wide-table sweep segment {idx:02d}.\n"
        for idx in range(1, 13)
    )
    table_lines.append(
        f"\n{PERF_BURST_END_MARKER} chunks={spec.text_chunks} rows={spec.table_rows}\n"
    )
    full_text = "".join(table_lines)
    text_chunks = _split_into_target_chunks(full_text, spec.text_chunks)
    return thinking_chunks, text_chunks, full_text


def _pace_sleep(delay_s: float) -> None:
    if delay_s > 0.0:
        time.sleep(delay_s)


def run_perf_burst(  # noqa: PLR0913
    user_text: str,
    *,
    mcp_url: str,
    bearer_token: str,
    call_tool: Callable[..., tuple[dict[str, Any] | None, str]],
    on_thinking: Callable[[str], None] | None,
    on_text: Callable[[str], None] | None,
) -> str | None:
    """Execute the high-frequency streaming burst trigger if present in ``user_text``."""
    spec = parse_perf_burst_spec(user_text)
    if spec is None:
        return None
    thinking_chunks, text_chunks, full_text = build_perf_burst_payload(spec)
    delay_s = spec.delay_ms / 1000.0

    mid_think = len(thinking_chunks) // 2
    if on_thinking is not None:
        for chunk in thinking_chunks[:mid_think]:
            on_thinking(chunk)
            _pace_sleep(delay_s)

    if mcp_url and bearer_token:
        call_tool("get_dashboard_state", {"section": "connection"})

    if on_thinking is not None:
        for chunk in thinking_chunks[mid_think:]:
            on_thinking(chunk)
            _pace_sleep(delay_s)

    if mcp_url and bearer_token:
        call_tool("get_live_snapshot", {"channels": ["engine_rpm", "coolant_temp_c"]})

    if on_text is not None:
        for chunk in text_chunks:
            on_text(chunk)
            _pace_sleep(delay_s)
    return full_text


__all__ = [
    "PERF_BURST_END_MARKER",
    "PERF_BURST_START_MARKER",
    "PERF_STREAM_BURST_TRIGGER",
    "PerfBurstSpec",
    "build_perf_burst_payload",
    "parse_perf_burst_spec",
    "run_perf_burst",
]
