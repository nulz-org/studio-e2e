"""Live E2E tests for advanced AI Chat Dock flows, agent dialogs, and Windows .cmd shims."""

from __future__ import annotations

import json
import shutil
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from lab.mock_cli_agent import (
    create_mock_cli_wrapper,
    create_mock_node_cmd_shim,
    format_mcp_directive,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_SYS_PROMPT_SPECIAL_CHARS = ("\n", "&", "|", "<", ">", '"')


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if not raw.endswith("\n"):
        raw = raw.rsplit("\n", 1)[0] if "\n" in raw else ""
    if not raw:
        return []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    records: list[dict[str, Any]] = []
    last_index = len(lines) - 1
    for idx, line in enumerate(lines):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            if idx == last_index:
                continue
            raise
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _read_mcp_turn_records(path: Path) -> list[dict[str, Any]]:
    return [
        record
        for record in _read_jsonl(path)
        if isinstance(record.get("mcp_url"), str) and record["mcp_url"].strip()
    ]


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _launch_agent_session(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    engine: str = "claude",
    cli_tool_policy: str = "allow_all",
    wrapper_path: Path | None = None,
) -> tuple[StudioSession, Path]:
    cli_log_path = tmp_path / f"mock_cli_{engine}.jsonl"
    binary_path = (
        wrapper_path
        if wrapper_path is not None
        else create_mock_cli_wrapper(tmp_path, name=f"mock-cli-{engine}")
    )
    session = studio_launcher(
        demo=True,
        settings_overrides={
            "agent": {
                "engine": engine,
                "cli_paths": {engine: str(binary_path)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": cli_tool_policy,
                "desktop_notifications": False,
            }
        },
        extra_env={_CLI_LOG_ENV: str(cli_log_path)},
    )
    return session, cli_log_path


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


def _send_chat_prompt(session: StudioSession, prompt: str) -> None:
    session.client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, prompt)
    session.client.click({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _wait_for_chat_busy(session: StudioSession, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if not _is_chat_idle(session):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for chat dock busy state")
        time.sleep(0.05)


def _wait_for_chat_idle(session: StudioSession, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if _is_chat_idle(session):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for chat dock idle state")
        time.sleep(0.05)


def _wait_for_turn_matching(
    session: StudioSession,
    cli_log_path: Path,
    prompt_marker: str,
    *,
    timeout: float = 20.0,
    include_cancelled: bool = False,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        records = _read_mcp_turn_records(cli_log_path)
        matches = [
            rec
            for rec in records
            if prompt_marker in str(rec.get("prompt") or "")
            and (include_cancelled or not rec.get("cancelled"))
        ]
        if matches and _is_chat_idle(session):
            return matches[-1]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for turn {prompt_marker!r}; "
                f"idle={_is_chat_idle(session)}, records={len(records)}"
            )
        time.sleep(0.05)


def _wait_for_feed_marker(
    session: StudioSession,
    marker: str,
    *,
    timeout: float = 10.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    last_texts: list[str] = []
    while True:
        res = session.client.query(
            {
                "object_name": "AgentMarkdownView",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        )
        matches = res.get("matches", [])
        last_texts = [str(m.get("text") or "") for m in matches if isinstance(m, dict)]
        if any(marker in text for text in last_texts):
            return last_texts
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {marker!r} in AgentChatDock feed; "
                f"bubbles={last_texts!r}"
            )
        time.sleep(0.05)


def _open_session_menu_action(
    session: StudioSession,
    action_text: str,
    *,
    async_dispatch: bool = True,
) -> None:
    client = session.client
    client.click({"ui_id": "dock.agent_chat.session_menu_btn"}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        timeout=10.0,
        description="agent session menu popup opened",
    )
    client.trigger_action(text=action_text, async_dispatch=async_dispatch)


def _arg_value(argv: list[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, token in enumerate(argv):
        if token == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if token.startswith(prefix):
            return token[len(prefix) :]
    return ""


def test_question_card_select_and_submit(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    _open_agent_chat_dock(session)

    _send_chat_prompt(session, "E2E_ASK_QUESTION pick calibration strategy")
    client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
    beta_radio = {
        "class_name": "QRadioButton",
        "within": {"ui_id": "agent.card.question"},
        "properties": {"opt_label": "Option Beta"},
    }
    client.wait_for(beta_radio, timeout=10.0)
    client.click(beta_radio)
    client.wait_for({"ui_id": "agent.card.question.submit_btn"})
    client.click({"ui_id": "agent.card.question.submit_btn"})
    client.wait_gone({"ui_id": "agent.card.question"}, timeout=10.0)

    turn_record = _wait_for_turn_matching(session, cli_log_path, "E2E_ASK_QUESTION")
    raw_answer = str(turn_record.get("question_answer") or "")
    parsed = json.loads(raw_answer)
    assert parsed.get("cancelled") is False
    assert parsed.get("answers", {}).get("choice") == "Option Beta"
    assert "Option Beta" in str(turn_record.get("reply") or "")
    _wait_for_feed_marker(session, "Option Beta")


def test_question_card_long_wrapped_text_no_clipping_or_footer_overlap(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify QuestionCard wraps long prompt/options without clipping or footer overlap."""
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    client.set_window_size(1100, 720)
    _open_agent_chat_dock(session)

    _send_chat_prompt(session, "E2E_ASK_QUESTION_LONG review wrapped calibration options")
    client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
    client.wait_for({"ui_id": "agent.card.question.submit_btn"}, timeout=10.0)
    client.wait_for({"ui_id": "agent.card.question.cancel_btn"}, timeout=10.0)
    client.process_events(rounds=4, delay_ms=100)

    def _assert_question_card_layout(stage: str) -> None:
        card_g = client.get_widget_info({"ui_id": "agent.card.question"})["global_geometry"]
        title_g = client.get_widget_info(
            {
                "class_name": "QLabel",
                "within": {"ui_id": "agent.card.question"},
                "text_contains": "Long Wrapped Calibration Review",
            }
        )["global_geometry"]
        scroll_g = client.get_widget_info(
            {"class_name": "QScrollArea", "within": {"ui_id": "agent.card.question"}}
        )["global_geometry"]
        submit_g = client.get_widget_info({"ui_id": "agent.card.question.submit_btn"})[
            "global_geometry"
        ]
        cancel_g = client.get_widget_info({"ui_id": "agent.card.question.cancel_btn"})[
            "global_geometry"
        ]
        option_rows = client.query(
            {"object_name": "AgentQuestionOptionRow", "within": {"ui_id": "agent.card.question"}},
            limit=20,
        ).get("matches", [])

        assert card_g["h"] >= 140, f"[{stage}] QuestionCard collapsed: {card_g!r}"
        assert 48 <= scroll_g["h"] <= 262, (
            f"[{stage}] QuestionCard scroll area outside MAX_QUESTION_BODY_HEIGHT: {scroll_g!r}"
        )
        assert scroll_g["y"] >= title_g["y"] + title_g["h"] - 2, (
            f"[{stage}] Header overlaps scroll area: title={title_g!r}, scroll={scroll_g!r}"
        )
        assert len(option_rows) == 4, (
            f"[{stage}] Expected 4 wrapped option rows, got {len(option_rows)}"
        )

        # Verify each long option description wraps onto multiple lines inside its option row.
        option_desc_fragments = (
            "Retain richer open-loop fueling targets",
            "Smooth primary ignition advance",
            "Add progressive coolant and intake-air",
            "Leave all ROM calibration maps unchanged",
        )
        for fragment in option_desc_fragments:
            desc_info = client.get_widget_info(
                {
                    "class_name": "QLabel",
                    "within": {"ui_id": "agent.card.question"},
                    "text_contains": fragment,
                }
            )
            desc_g = desc_info["global_geometry"]
            assert desc_g["h"] >= 24, (
                f"[{stage}] Option description did not wrap onto multiple lines: "
                f"{fragment!r} -> {desc_g!r}"
            )
            matching_rows = [
                row
                for row in option_rows
                if row["global_geometry"]["y"] - 2 <= desc_g["y"]
                and desc_g["y"] + desc_g["h"]
                <= row["global_geometry"]["y"] + row["global_geometry"]["h"] + 2
            ]
            assert matching_rows, (
                f"[{stage}] Option description clipped outside row bounds: "
                f"desc={desc_g!r}, rows={[r['global_geometry'] for r in option_rows]!r}"
            )

        # Footer buttons must sit below the scroll body and stay inside card bounds (global coords).
        scroll_bottom = scroll_g["y"] + scroll_g["h"]
        card_bottom = card_g["y"] + card_g["h"]
        assert submit_g["y"] >= scroll_bottom - 2, (
            f"[{stage}] Submit overlaps scroll area: submit={submit_g!r}, scroll={scroll_g!r}"
        )
        assert cancel_g["y"] >= scroll_bottom - 2, (
            f"[{stage}] Cancel overlaps scroll area: cancel={cancel_g!r}, scroll={scroll_g!r}"
        )
        assert submit_g["y"] + submit_g["h"] <= card_bottom + 2, (
            f"[{stage}] Submit button clipped outside card: submit={submit_g!r}, card={card_g!r}"
        )
        assert cancel_g["y"] + cancel_g["h"] <= card_bottom + 2, (
            f"[{stage}] Cancel button clipped outside card: cancel={cancel_g!r}, card={card_g!r}"
        )

    _assert_question_card_layout("initial_1100x720")

    # Narrow/shorten window to force re-wrapping and MAX_QUESTION_BODY_HEIGHT scroll clamping.
    client.set_window_size(820, 560)
    client.process_events(rounds=4, delay_ms=120)
    _assert_question_card_layout("resized_820x560")

    # Selecting an option and submitting resolves cleanly with the chosen label.
    chosen_radio = {
        "class_name": "QRadioButton",
        "within": {"ui_id": "agent.card.question"},
        "properties": {"opt_label": "Balanced Street Calibration"},
    }
    client.wait_for(chosen_radio, timeout=10.0)
    client.click(chosen_radio)
    client.click({"ui_id": "agent.card.question.submit_btn"})
    client.wait_gone({"ui_id": "agent.card.question"}, timeout=10.0)

    turn_record = _wait_for_turn_matching(session, cli_log_path, "E2E_ASK_QUESTION_LONG")
    parsed = json.loads(str(turn_record.get("question_answer") or "{}"))
    assert parsed.get("cancelled") is False
    assert parsed.get("answers", {}).get("strategy") == "Balanced Street Calibration"
    _wait_for_feed_marker(session, "Balanced Street Calibration")


@pytest.mark.parametrize("engine", ["claude", "antigravity"])
def test_tool_permission_card_deny_and_approve(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    engine: str,
) -> None:
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine=engine,
        cli_tool_policy="ask",
    )
    client = session.client
    _open_agent_chat_dock(session)

    # Step 1: Deny
    _send_chat_prompt(session, "E2E_TOOL_PERMISSION deny check")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.wait_for({"ui_id": "agent.card.tool_permission.deny_btn"})
    client.click({"ui_id": "agent.card.tool_permission.deny_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    deny_turn = _wait_for_turn_matching(session, cli_log_path, "E2E_TOOL_PERMISSION deny check")
    assert deny_turn.get("permission_decision") == "deny"
    assert "PERMISSION_DECISION=deny" in str(deny_turn.get("reply") or "")

    # Step 2: Allow Once
    _send_chat_prompt(session, "E2E_TOOL_PERMISSION approve check")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.wait_for({"ui_id": "agent.card.tool_permission.allow_once_btn"})
    client.click({"ui_id": "agent.card.tool_permission.allow_once_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    allow_turn = _wait_for_turn_matching(session, cli_log_path, "E2E_TOOL_PERMISSION approve check")
    assert allow_turn.get("permission_decision") == "allow"
    assert "PERMISSION_DECISION=allow" in str(allow_turn.get("reply") or "")


def test_chat_queue_and_turn_cancellation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    _open_agent_chat_dock(session)

    # Queue follow-up while a slow turn is running
    slow_marker = "E2E_SLOW_TURN=2.5 first slow turn"
    queued_marker = "queued follow-up turn"
    _send_chat_prompt(session, slow_marker)
    _wait_for_chat_busy(session)

    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, queued_marker)
    client.wait_for({"ui_id": "dock.agent_chat.queue_send_btn"}, timeout=5.0)
    client.click({"ui_id": "dock.agent_chat.queue_send_btn"})
    client.wait_for({"ui_id": "dock.agent_chat.queue_bar"}, timeout=5.0)

    _wait_for_turn_matching(session, cli_log_path, slow_marker, timeout=20.0)
    _wait_for_turn_matching(session, cli_log_path, queued_marker, timeout=20.0)
    queue_info = client.get_widget_info(
        {"ui_id": "dock.agent_chat.queue_bar", "visible_only": False}
    )
    assert queue_info["visible"] is False

    records = _read_mcp_turn_records(cli_log_path)
    slow_idx = next(i for i, r in enumerate(records) if slow_marker in str(r.get("prompt") or ""))
    queued_idx = next(
        i for i, r in enumerate(records) if queued_marker in str(r.get("prompt") or "")
    )
    assert slow_idx < queued_idx
    _wait_for_feed_marker(session, queued_marker)
    _wait_for_chat_idle(session, timeout=10.0)

    # Cancel an active slow turn via the Stop button and verify recovery
    _send_chat_prompt(session, "E2E_SLOW_TURN=10.0 cancellable turn")
    _wait_for_chat_busy(session)
    client.click({"ui_id": "dock.agent_chat.send_btn"})
    _wait_for_chat_idle(session, timeout=8.0)

    recovery_marker = "post-cancel recovery turn"
    _send_chat_prompt(session, recovery_marker)
    recovery_turn = _wait_for_turn_matching(session, cli_log_path, recovery_marker, timeout=15.0)
    assert recovery_marker in str(recovery_turn.get("reply") or "")
    _wait_for_feed_marker(session, recovery_marker)


def test_chat_file_attachment_and_element_picker(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    sample_file = tmp_path / "sample_notes.txt"
    sample_file.write_text("E2E_ATTACHMENT_BODY_123\n", encoding="utf-8")

    try:
        _open_agent_chat_dock(session)

        # Attach a local file via non-native QFileDialog
        client.click({"ui_id": "dock.agent_chat.add_file_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=sample_file, accept=True)
        client.wait_for_no_modal()

        client.wait_for(
            {
                "class_name": "QPushButton",
                "text_contains": "sample_notes.txt",
                "within": {"ui_id": "dock.agent_chat"},
            },
            timeout=10.0,
        )
        _send_chat_prompt(session, "Inspect attached file")
        file_turn = _wait_for_turn_matching(session, cli_log_path, "Inspect attached file")
        file_prompt = str(file_turn.get("prompt") or "")
        assert "sample_notes.txt" in file_prompt
        assert "read_chat_attachment" in file_prompt

        # Create a clean tab so the new Note card is placed at (0, 0) inside the viewport
        initial_tab_ids = {tab["id"] for tab in client.get_state()["tabs"]}
        client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "PickTab",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(
                tab["id"] not in initial_tab_ids and tab.get("id") == s.get("active_tab_id")
                for tab in s.get("tabs", ())
            ),
            timeout=10.0,
            description="clean picker tab active",
        )

        before_ids = set(client.get_state()["widget_ids"])
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")
        client.select_combo({"ui_id": "dialog.widget_editor.type"}, text="Note")
        client.set_text({"ui_id": "dialog.widget_editor.title"}, "PickNote")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        after_state = client.wait_for_state(
            lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
            timeout=10.0,
            description="picker target widget card created",
        )
        card_id = next(iter(set(after_state["widget_ids"]) - before_ids))
        title_loc = {"ui_id": f"card.{card_id}.title"}
        client.wait_for(title_loc)

        # Re-open and pin agent_chat so it stays visible and does not overlay (0, 0).
        _open_agent_chat_dock(session)
        agent_dock_state = client.get_state()["dock_states"]["agent_chat"]
        if not agent_dock_state.get("pinned"):
            side = str(agent_dock_state.get("side") or "left")
            client.click({"ui_id": f"dock.panel.{side}.pin"})
            client.wait_for_state(
                lambda s: bool(
                    s["dock_states"]["agent_chat"].get("pinned")
                    and s["dock_states"]["agent_chat"].get("visible")
                ),
                timeout=10.0,
                description="agent_chat dock pinned",
            )
        client.wait_for({"ui_id": "dock.agent_chat.pick_btn"})
        client.process_events(rounds=2)

        title_geom = client.get_widget_info(title_loc)["global_geometry"]
        dock_geom = client.get_widget_info({"ui_id": "dock.agent_chat"})["global_geometry"]
        win_geom = client.get_state()["geometry"]
        cx = int(title_geom["x"]) + int(title_geom["w"]) // 2
        cy = int(title_geom["y"]) + int(title_geom["h"]) // 2
        assert int(win_geom["x"]) <= cx < int(win_geom["x"]) + int(win_geom["w"]) and int(
            win_geom["y"]
        ) <= cy < int(win_geom["y"]) + int(win_geom["h"]), (
            f"card title center ({cx}, {cy}) outside window {win_geom!r}"
        )
        inside_dock = int(dock_geom["x"]) <= cx < int(dock_geom["x"]) + int(dock_geom["w"]) and int(
            dock_geom["y"]
        ) <= cy < int(dock_geom["y"]) + int(dock_geom["h"])
        assert not inside_dock, (
            f"card title center ({cx}, {cy}) occluded by agent_chat dock {dock_geom!r}"
        )

        client.click({"ui_id": "dock.agent_chat.pick_btn"})
        client.wait_for_state(
            lambda s: any(
                "Pick Element active" in str(toast.get("text", "")) for toast in s.get("toasts", ())
            ),
            timeout=10.0,
            description="element picker activated",
        )
        # Click without hovering first so QToolTip/resize handles cannot intercept widgetAt().
        client.click(title_loc)

        client.wait_for_state(
            lambda s: any(
                "Attached to AI Chat" in str(toast.get("text", "")) for toast in s.get("toasts", ())
            ),
            timeout=10.0,
            description="element picker attached widget toast",
        )
        client.wait_for(
            {
                "class_name": "QPushButton",
                "text_contains": "Widget:",
                "within": {"ui_id": "dock.agent_chat"},
            },
            timeout=10.0,
        )
        _send_chat_prompt(session, "Inspect picked widget")
        pick_turn = _wait_for_turn_matching(session, cli_log_path, "Inspect picked widget")
        pick_prompt = str(pick_turn.get("prompt") or "")
        assert "PickNote" in pick_prompt
        assert card_id in pick_prompt
    finally:
        _dismiss_active_modal_if_any(session)


def test_session_store_new_switch_export_and_import(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    archive_path = tmp_path / "exported_session.tar.gz"

    try:
        _open_agent_chat_dock(session)
        initial_count = int(
            client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"]
        )

        # Complete and rename Session 1
        marker_one = "E2E_SESSION_ONE_MARKER"
        _send_chat_prompt(session, marker_one)
        _wait_for_turn_matching(session, cli_log_path, marker_one)
        _wait_for_feed_marker(session, marker_one)

        _open_session_menu_action(session, "Rename Session...", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "E2E Session One",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda _s: (
                client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
                == "E2E Session One"
            ),
            timeout=10.0,
            description="session one renamed",
        )

        # Create Session 2 and complete a distinct turn
        client.click({"ui_id": "dock.agent_chat.new_session_btn"})
        client.wait_for_state(
            lambda _s: (
                int(client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
                == initial_count + 1
            ),
            timeout=10.0,
            description="session two created",
        )
        marker_two = "E2E_SESSION_TWO_MARKER"
        _send_chat_prompt(session, marker_two)
        _wait_for_turn_matching(session, cli_log_path, marker_two)
        _wait_for_feed_marker(session, marker_two)

        _open_session_menu_action(session, "Rename Session...", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "E2E Session Two",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        # Switch back to Session 1 and verify its history
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, text="E2E Session One")
        _wait_for_feed_marker(session, marker_one)

        # Export Session 1 via non-native QFileDialog
        _open_session_menu_action(session, "Export Session (.tar.gz)...", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=archive_path, accept=True)
        client.wait_for_no_modal()
        deadline = time.monotonic() + 10.0
        while not (archive_path.is_file() and archive_path.stat().st_size > 0):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Exported session archive was not written: {archive_path}")
            time.sleep(0.05)

        # Switch to Session 2, import the exported archive, and verify restored history
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, text="E2E Session Two")
        _wait_for_feed_marker(session, marker_two)

        _open_session_menu_action(session, "Import Session (.tar.gz)...", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=archive_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda _s: (
                int(client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
                == initial_count + 2
            ),
            timeout=10.0,
            description="imported session added to combo",
        )
        client.wait_for_state(
            lambda s: any(
                "Imported chat session" in str(toast.get("text", ""))
                for toast in s.get("toasts", ())
            ),
            timeout=10.0,
            description="import toast shown",
        )
        _wait_for_feed_marker(session, marker_one)
    finally:
        _dismiss_active_modal_if_any(session)


def test_agent_dialogs_settings_external_and_agreements(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, _cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client

    try:
        _open_agent_chat_dock(session)

        # AgentSettingsDialog
        client.click({"ui_id": "dock.agent_chat.engine_badge_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.agent_settings")
        for suffix in (
            "engine",
            "binary",
            "model",
            "effort",
            "mcp_scope",
            "tool_policy",
            "rom_policy",
            "mcp_auto_start",
            "mcp_port",
            "repo_root",
            "save_btn",
            "cancel_btn",
        ):
            client.wait_for({"ui_id": f"dialog.agent_settings.{suffix}"})
        client.click({"ui_id": "dialog.agent_settings.save_btn"})
        client.wait_for_no_modal()

        # ExternalAgentDialog
        client.click({"ui_id": "dock.agent_chat.mcp_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.external_agent")
        status_text = str(client.get_widget_info({"ui_id": "dialog.external_agent.status"})["text"])
        assert "MCP Running" in status_text

        client.select_combo({"ui_id": "dialog.external_agent.transport"}, data="http")
        http_snippet = str(
            client.get_widget_info({"ui_id": "dialog.external_agent.snippet"})["text"]
        )
        assert "http://127.0.0.1:" in http_snippet

        client.select_combo({"ui_id": "dialog.external_agent.transport"}, data="stdio")
        stdio_snippet = str(
            client.get_widget_info({"ui_id": "dialog.external_agent.snippet"})["text"]
        )
        assert "--mcp-stdio" in stdio_snippet

        client.dialog_action("reject")
        client.wait_for_no_modal()

        # AgreementsDialog
        _open_session_menu_action(session, "Session Agreements...", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.agreements")
        for suffix in (
            "list",
            "new_btn",
            "delete_btn",
            "title",
            "detail",
            "active_check",
            "save_btn",
            "close_btn",
        ):
            client.wait_for({"ui_id": f"dialog.agreements.{suffix}"})

        client.set_text({"ui_id": "dialog.agreements.title"}, "Keep RPM safe")
        client.set_text({"ui_id": "dialog.agreements.detail"}, "Do not exceed 6500 rpm.")
        client.click({"ui_id": "dialog.agreements.save_btn"})
        client.wait_for_state(
            lambda _s: (
                int(client.get_widget_info({"ui_id": "dialog.agreements.list"})["count"]) >= 1
            ),
            timeout=10.0,
            description="agreement saved in list",
        )
        client.click({"ui_id": "dialog.agreements.close_btn"})
        client.wait_for_no_modal()

        agreements_btn = client.wait_for({"ui_id": "dock.agent_chat.agreements_btn"}, timeout=10.0)
        assert agreements_btn.get("text") == "Agreements (1)"
    finally:
        _dismiss_active_modal_if_any(session)


def _skip(reason: str) -> None:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def test_windows_claude_cmd_node_shim_round_trip(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    if sys.platform != "win32":
        _skip("Windows .cmd node shim unwrapping only applies on win32")
    if shutil.which("node") is None:
        _skip("node.exe not available on PATH")

    shim_path = create_mock_node_cmd_shim(tmp_path / "npm_bin", name="claude.cmd")
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        wrapper_path=shim_path,
    )
    _open_agent_chat_dock(session)

    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    _send_chat_prompt(session, f"Verify Windows node shim: {directive}")

    turn_record = _wait_for_turn_matching(session, cli_log_path, "Verify Windows node shim:")
    assert "MOCK_CLAUDE_OK" in str(turn_record.get("reply") or "")
    _wait_for_feed_marker(session, "MOCK_CLAUDE_OK")

    argv = [str(tok) for tok in turn_record.get("argv", ())]
    sys_prompt = _arg_value(argv, "--append-system-prompt")
    assert sys_prompt, f"Missing --append-system-prompt in argv: {argv!r}"
    for ch in _SYS_PROMPT_SPECIAL_CHARS:
        assert ch in sys_prompt, f"Expected {ch!r} preserved in --append-system-prompt"

    mcp_calls = turn_record.get("mcp_calls")
    assert isinstance(mcp_calls, list) and len(mcp_calls) == 1
    assert mcp_calls[0]["ok"] is True
    response = mcp_calls[0]["response"]["result"]["content"][0]["text"]
    payload = json.loads(response)
    assert payload.get("connection", {}).get("mode") == "demo"
