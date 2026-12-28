"""Core E2E performance scenario for AI Agent Chat high-frequency streaming burst."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.perf_client import PerfClient
from lab.mock_cli_agent import (
    PERF_BURST_END_MARKER,
    PERF_BURST_START_MARKER,
    PERF_STREAM_BURST_TRIGGER,
    create_mock_cli_wrapper,
)
from perf_suites._helpers import dismiss_active_modal_if_any, wait_until

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.perf_report import PerfScenarioRecorder

pytestmark = pytest.mark.perf

_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_BURST_TEXT_CHUNKS = 600
_BURST_THINKING_CHUNKS = 120
_BURST_TABLE_ROWS = 14
_BURST_DELAY_MS = 2
_FREEZE_CEILING_MS = 500.0


def _read_mcp_turn_records(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if not raw.endswith("\n"):
        raw = raw.rsplit("\n", 1)[0] if "\n" in raw else ""
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            continue
        if isinstance(parsed, dict) and str(parsed.get("mcp_url") or "").strip():
            records.append(parsed)
    return records


def _open_agent_chat_dock(session: StudioSession) -> None:
    client = session.client
    state = client.wait_for_state(
        lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
        timeout=15.0,
        description="agent plugin and MCP server ready",
    )
    dock_states = state.get("dock_states")
    visible = bool(
        isinstance(dock_states, dict)
        and isinstance(dock_states.get("agent_chat"), dict)
        and dock_states["agent_chat"].get("visible")
    )
    if not visible:
        toggle_query = client.query({"ui_id": "agent.btn.toggle"}, limit=1)
        if int(toggle_query.get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: bool(
                isinstance(s.get("dock_states"), dict)
                and isinstance(s["dock_states"].get("agent_chat"), dict)
                and s["dock_states"]["agent_chat"].get("visible")
            ),
            timeout=10.0,
            description="agent_chat dock visible",
        )
    client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
    client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _collect_feed_text(session: StudioSession) -> str:
    texts: list[str] = []
    for locator in (
        {"object_name": "AgentMarkdownView", "within": {"ui_id": "dock.agent_chat.feed_scroll"}},
        {
            "class_name": "_HorizontalTableBrowser",
            "within": {"ui_id": "dock.agent_chat.feed_scroll"},
        },
    ):
        res = session.client.query(locator)
        for match in res.get("matches", ()):
            if isinstance(match, dict):
                txt = str(match.get("text") or "")
                if txt:
                    texts.append(txt)
    return "\n".join(texts)


def test_perf_agent_chat_streaming_burst(
    studio_launcher: Callable[..., StudioSession],
    perf_recorder: PerfScenarioRecorder,
    tmp_path: Path,
) -> None:
    """Stream 600+ thinking/text chunks with wide tables and verify widget reuse & parity."""
    cli_log_path = tmp_path / "mock_cli_perf_burst.jsonl"
    mock_cli = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude-perf")
    session = studio_launcher(
        demo=True,
        settings_overrides={
            "show_fps_overlay": False,
            "agent": {
                "engine": "claude",
                "cli_paths": {"claude": str(mock_cli)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": False,
            },
        },
        extra_env={_CLI_LOG_ENV: str(cli_log_path)},
    )
    client = session.client
    perf = PerfClient(client)

    try:
        client.set_window_size(1440, 900)
        _open_agent_chat_dock(session)

        prompt = (
            f"Run high-frequency streaming perf check: {PERF_STREAM_BURST_TRIGGER}="
            f"chunks={_BURST_TEXT_CHUNKS},thinking={_BURST_THINKING_CHUNKS},"
            f"rows={_BURST_TABLE_ROWS},delay_ms={_BURST_DELAY_MS}"
        )
        t0 = time.perf_counter()
        perf.probe_start(interval_ms=20, track_chat_widgets=True)
        try:
            client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, prompt)
            client.click({"ui_id": "dock.agent_chat.send_btn"})
            wait_until(
                lambda: len(_read_mcp_turn_records(cli_log_path)) >= 1 and _is_chat_idle(session),
                timeout=45.0,
                poll_interval=0.05,
                description="streaming burst turn completed",
            )
            client.process_events(rounds=4)
        finally:
            probe = perf.probe_stop()
        duration_s = time.perf_counter() - t0

        turn_record = _read_mcp_turn_records(cli_log_path)[0]
        mcp_calls = turn_record.get("mcp_calls") or []
        assert len(mcp_calls) >= 2, f"Expected interleaved MCP tool_activity calls: {mcp_calls!r}"

        expected_end_marker = (
            f"{PERF_BURST_END_MARKER} chunks={_BURST_TEXT_CHUNKS} rows={_BURST_TABLE_ROWS}"
        )
        wait_until(
            lambda: (
                PERF_BURST_START_MARKER in _collect_feed_text(session)
                and expected_end_marker in _collect_feed_text(session)
            ),
            timeout=10.0,
            description="rendered burst markers in AgentChatDock feed",
        )
        feed_text = _collect_feed_text(session)
        parity_tokens = (
            PERF_BURST_START_MARKER,
            "perf_ch_01",
            f"perf_ch_{_BURST_TABLE_ROWS:02d}",
            "Finding 12",
            expected_end_marker,
        )
        missing_tokens = [tok for tok in parity_tokens if tok not in feed_text]
        assert not missing_tokens, f"Missing rendered content parity tokens: {missing_tokens!r}"

        chat_stats = probe.chat_widgets or {}
        ticks_with_segments = int(chat_stats.get("ticks_with_segments") or 0)
        stable_growing_ticks = int(chat_stats.get("stable_growing_ticks") or 0)
        replacements = int(chat_stats.get("segment_widget_replacements") or 0)
        unique_seg_widgets = int(chat_stats.get("unique_segment_widgets") or 0)
        max_seg_count = int(chat_stats.get("max_segment_count") or 0)

        # Segment widget reuse and freeze ceiling remain in observe until studio#96 lands.
        checks = [
            perf_recorder.check(
                "rendered_content_parity",
                passed=not missing_tokens,
                actual=len(parity_tokens) - len(missing_tokens),
                threshold=f"== {len(parity_tokens)} markers",
                issue_ref="nulz-org/studio#96",
            ),
            perf_recorder.check(
                "segment_widgets_reused_in_place",
                passed=(
                    ticks_with_segments >= 2 and stable_growing_ticks >= 1 and replacements == 0
                ),
                actual=replacements,
                threshold="== 0 replacements (observed >= 2 segment ticks, >= 1 growing tick)",
                enforced=False,
                unit="replacements",
                detail=(
                    f"ticks_with_segments={ticks_with_segments}, "
                    f"stable_growing_ticks={stable_growing_ticks}, "
                    f"unique_widgets={unique_seg_widgets}, max_segments={max_seg_count}"
                ),
                issue_ref="nulz-org/studio#96",
            ),
            perf_recorder.check(
                "gui_freeze_ceiling",
                passed=probe.lag.max < _FREEZE_CEILING_MS,
                actual=probe.lag.max,
                threshold=f"< {_FREEZE_CEILING_MS:.0f} ms",
                kind="guardrail",
                enforced=False,
                unit="ms",
                issue_ref="nulz-org/studio#96",
            ),
        ]
        perf_recorder.record(
            scenario_id="core.agent_chat_burst",
            suite="core",
            title="AI Agent Chat high-frequency Markdown + thinking streaming burst",
            duration_s=duration_s,
            metrics={
                "text_chunks": _BURST_TEXT_CHUNKS,
                "thinking_chunks": _BURST_THINKING_CHUNKS,
                "table_rows": _BURST_TABLE_ROWS,
                "mcp_tool_calls": len(mcp_calls),
                "ticks_with_segments": ticks_with_segments,
                "stable_growing_ticks": stable_growing_ticks,
                "segment_widget_replacements": replacements,
                "unique_segment_widgets": unique_seg_widgets,
                "max_segment_count": max_seg_count,
                "cpu_ms": probe.cpu_ms,
                "cpu_ms_per_s": probe.cpu_ms_per_s,
                "rss_end_mb": probe.rss_end_mb,
                "rss_peak_mb": probe.rss_peak_mb,
                "event_loop_lag_ms": probe.lag.to_dict(),
            },
            checks=checks,
            issues=("nulz-org/studio#96",),
        )
    finally:
        dismiss_active_modal_if_any(session)
