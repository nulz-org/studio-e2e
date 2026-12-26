"""Live E2E tests for AI chat slash commands, recovery, queue, agreements, and feed UX."""

from __future__ import annotations

import io
import json
import tarfile
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    ECHO_AGREEMENTS_TRIGGER,
    ERROR_TURN_TRIGGER,
    NEAR_LIMIT_TRIGGER,
    QUESTION_MULTI_TRIGGER,
    READ_ATTACHMENT_TRIGGER,
    RECOVERABLE_THREAD_ERR_TRIGGER,
    SLOW_TURN_TRIGGER,
    WIDE_TABLE_DEEPLINKS_TRIGGER,
    WORK_STEPS_TRIGGER,
    create_mock_cli_wrapper,
)
from lab.virtual_ecu.rom_fixture import build_synthetic_rom_image
from visual.scenes import build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_ID = "nulz.e2e.ecu_pack"
_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"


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


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _launch_agent_session(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    case_dir: Path | None = None,
    engine: str = "claude",
    cli_log_path: Path | None = None,
    wrapper_path: Path | None = None,
    extra_agent_settings: dict[str, Any] | None = None,
    extra_plugin_dirs: tuple[Path, ...] = (),
    extra_enabled_plugins: tuple[str, ...] = (),
    demo: bool = True,
) -> tuple[StudioSession, Path]:
    log_path = cli_log_path if cli_log_path is not None else tmp_path / f"mock_cli_{engine}.jsonl"
    binary = (
        wrapper_path
        if wrapper_path is not None
        else create_mock_cli_wrapper(tmp_path, name=f"mock-cli-{engine}")
    )
    agent_cfg: dict[str, Any] = {
        "engine": engine,
        "cli_paths": {engine: str(binary)},
        "mcp_auto_start": True,
        "mcp_port": 0,
        "cli_tool_policy": "allow_all",
        "desktop_notifications": False,
    }
    if extra_agent_settings is not None:
        agent_cfg.update(extra_agent_settings)
    kwargs: dict[str, Any] = {
        "demo": demo,
        "no_auto_connect": True,
        "extra_plugin_dirs": extra_plugin_dirs,
        "extra_enabled_plugins": extra_enabled_plugins,
        "extra_env": {_CLI_LOG_ENV: str(log_path)},
        "settings_overrides": {"agent": agent_cfg},
    }
    if case_dir is not None:
        kwargs["case_dir"] = case_dir
    return studio_launcher(**kwargs), log_path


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
    _wait_until(
        lambda: not _is_chat_idle(session),
        timeout=timeout,
        description="chat dock busy",
    )


def _wait_for_chat_idle(session: StudioSession, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: _is_chat_idle(session),
        timeout=timeout,
        description="chat dock idle",
    )


def _wait_for_turn_matching(
    session: StudioSession,
    cli_log_path: Path,
    prompt_marker: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        records = _read_mcp_turn_records(cli_log_path)
        matches = [rec for rec in records if prompt_marker in str(rec.get("prompt") or "")]
        if matches and _is_chat_idle(session):
            return matches[-1]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for turn {prompt_marker!r}; "
                f"idle={_is_chat_idle(session)}, logged={len(records)}"
            )
        time.sleep(0.05)


def _feed_markdown_texts(session: StudioSession) -> list[str]:
    res = session.client.query(
        {
            "object_name": "AgentMarkdownView",
            "within": {"ui_id": "dock.agent_chat.feed_scroll"},
        }
    )
    return [str(m.get("text") or "") for m in res.get("matches", []) if isinstance(m, dict)]


def _wait_for_feed_marker(
    session: StudioSession,
    marker: str,
    *,
    timeout: float = 15.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    last_texts: list[str] = []
    while True:
        last_texts = _feed_markdown_texts(session)
        if any(marker in text for text in last_texts):
            return last_texts
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {marker!r} in chat feed; "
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


def _session_metadata_files(session: StudioSession) -> list[Path]:
    sessions_root = session.config_dir / "agent_sessions"
    if not sessions_root.is_dir():
        return []
    return sorted(sessions_root.glob("*/session.json"))


def _read_session_metadata(session: StudioSession, *, title: str | None = None) -> dict[str, Any]:
    docs: list[dict[str, Any]] = []
    for path in _session_metadata_files(session):
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            docs.append(parsed)
    if title is not None:
        for doc in docs:
            if doc.get("title") == title:
                return doc
        raise AssertionError(f"No session metadata with title {title!r}: {docs!r}")
    if not docs:
        return {}
    docs.sort(key=lambda d: float(d.get("updated_at") or 0.0), reverse=True)
    return docs[0]


def _write_traversal_tar(dest: Path) -> Path:
    with tarfile.open(dest, mode="w:gz") as tar:
        payload = b"evil-payload\n"
        info = tarfile.TarInfo(name="../../evil.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return dest


def test_slash_commands_compact_auto_compact_debug_selfcheck_and_unknown(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        extra_agent_settings={"auto_compact": True},
    )
    client = session.client
    _open_agent_chat_dock(session)

    # Establish a thread first so /compact and auto_compact have a live thread_id
    _send_chat_prompt(session, "Initial baseline turn")
    _wait_for_turn_matching(session, cli_log_path, "Initial baseline turn")

    # 1. /compact slash command
    _send_chat_prompt(session, "/compact")
    _wait_until(
        lambda: int(_read_session_metadata(session).get("compaction_count", 0)) >= 1,
        timeout=15.0,
        description="compaction_count incremented by /compact",
    )
    _wait_for_chat_idle(session)

    # 2. Compact button click
    client.click({"ui_id": "dock.agent_chat.compact_btn"})
    _wait_until(
        lambda: int(_read_session_metadata(session).get("compaction_count", 0)) >= 2,
        timeout=15.0,
        description="compaction_count incremented by compact_btn",
    )
    _wait_for_chat_idle(session)

    # 3. auto_compact triggered after E2E_NEAR_LIMIT pushes usage >= 80%
    _send_chat_prompt(session, f"{NEAR_LIMIT_TRIGGER} push context")
    _wait_for_turn_matching(session, cli_log_path, f"{NEAR_LIMIT_TRIGGER} push context")
    _wait_until(
        lambda: bool(_read_session_metadata(session).get("context_usage", {}).get("near_limit")),
        description="context_usage marked near_limit",
    )
    _send_chat_prompt(session, "Follow up triggers auto compact")
    _wait_for_turn_matching(session, cli_log_path, "Follow up triggers auto compact")
    _wait_until(
        lambda: int(_read_session_metadata(session).get("compaction_count", 0)) >= 3,
        timeout=15.0,
        description="compaction_count incremented by auto_compact",
    )

    # 4. /debug runs an isolated read-only turn
    _send_chat_prompt(session, "/debug inspect live state")
    dbg_turn = _wait_for_turn_matching(session, cli_log_path, "inspect live state")
    dbg_argv = [str(tok) for tok in dbg_turn.get("argv", ())]
    assert "--disallowedTools" in dbg_argv
    assert "--resume" not in dbg_argv

    # 5. /selfcheck and /selfcheck full
    _send_chat_prompt(session, "/selfcheck")
    _wait_for_feed_marker(session, "Self-Check (quick): PASS", timeout=20.0)
    _wait_for_chat_idle(session)

    _send_chat_prompt(session, "/selfcheck full")
    texts = _wait_for_feed_marker(session, "Self-Check (full): PASS", timeout=20.0)
    assert any("cli_compact" in t for t in texts)
    _wait_for_chat_idle(session)

    # 6. Unknown slash command emits error and preserves user draft
    bad_cmd = "/nonexistent_cmd_e2e"
    _send_chat_prompt(session, bad_cmd)
    _wait_for_feed_marker(session, f"Unknown slash command {bad_cmd!r}")
    draft_info = client.get_widget_info({"ui_id": "dock.agent_chat.prompt_edit"})
    assert draft_info.get("text") == bad_cmd


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_thread_recovery_on_recoverable_error(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    engine: str,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine=engine)
    _open_agent_chat_dock(session)

    _send_chat_prompt(session, "Establish session thread")
    _wait_for_turn_matching(session, cli_log_path, "Establish session thread")

    _send_chat_prompt(session, RECOVERABLE_THREAD_ERR_TRIGGER)
    recovered = _wait_for_turn_matching(session, cli_log_path, RECOVERABLE_THREAD_ERR_TRIGGER)
    assert "RECOVERED_THREAD_OK" in str(recovered.get("reply") or "")
    _wait_for_feed_marker(session, "RECOVERED_THREAD_OK")


def test_queue_pause_on_error_resume_and_clear(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    _open_agent_chat_dock(session)

    # Cycle 1: slow -> error -> follow-up pauses queue, Resume drains follow-up
    _send_chat_prompt(session, f"{SLOW_TURN_TRIGGER}=1.8 cycle one slow")
    _wait_for_chat_busy(session)

    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, f"{ERROR_TURN_TRIGGER} cycle one")
    client.wait_for({"ui_id": "dock.agent_chat.queue_send_btn"})
    client.click({"ui_id": "dock.agent_chat.queue_send_btn"})

    follow_one = "cycle_one_follow_up"
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, follow_one)
    client.wait_for({"ui_id": "dock.agent_chat.queue_send_btn"})
    client.click({"ui_id": "dock.agent_chat.queue_send_btn"})

    _wait_until(
        lambda: (
            client.get_widget_info({"ui_id": "dock.agent_chat.queue_bar", "visible_only": False})[
                "visible"
            ]
            and any(
                "(paused)" in str(m.get("text") or "")
                for m in client.query(
                    {"class_name": "QLabel", "within": {"ui_id": "dock.agent_chat.queue_bar"}}
                ).get("matches", [])
                if isinstance(m, dict)
            )
        ),
        timeout=20.0,
        description="queue bar visible and paused after E2E_ERROR_TURN",
    )
    assert not any(
        follow_one in str(r.get("prompt") or "") for r in _read_mcp_turn_records(cli_log_path)
    )

    client.click(
        {
            "class_name": "QPushButton",
            "text": "Resume",
            "within": {"ui_id": "dock.agent_chat.queue_bar"},
        }
    )
    _wait_for_turn_matching(session, cli_log_path, follow_one, timeout=20.0)
    _wait_for_feed_marker(session, follow_one)
    assert (
        client.get_widget_info({"ui_id": "dock.agent_chat.queue_bar", "visible_only": False})[
            "visible"
        ]
        is False
    )

    # Cycle 2: slow -> error -> discarded follow-up, Clear empties paused queue
    _send_chat_prompt(session, f"{SLOW_TURN_TRIGGER}=1.8 cycle two slow")
    _wait_for_chat_busy(session)

    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, f"{ERROR_TURN_TRIGGER} cycle two")
    client.wait_for({"ui_id": "dock.agent_chat.queue_send_btn"})
    client.click({"ui_id": "dock.agent_chat.queue_send_btn"})

    discarded = "cycle_two_discarded"
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, discarded)
    client.wait_for({"ui_id": "dock.agent_chat.queue_send_btn"})
    client.click({"ui_id": "dock.agent_chat.queue_send_btn"})

    _wait_until(
        lambda: any(
            "(paused)" in str(m.get("text") or "")
            for m in client.query(
                {"class_name": "QLabel", "within": {"ui_id": "dock.agent_chat.queue_bar"}}
            ).get("matches", [])
            if isinstance(m, dict)
        ),
        timeout=20.0,
        description="queue bar paused in cycle two",
    )
    client.click(
        {
            "class_name": "QPushButton",
            "text": "Clear",
            "within": {"ui_id": "dock.agent_chat.queue_bar"},
        }
    )
    _wait_until(
        lambda: (
            not bool(
                client.get_widget_info(
                    {"ui_id": "dock.agent_chat.queue_bar", "visible_only": False}
                )["visible"]
            )
        ),
        description="queue bar hidden after Clear",
    )
    assert not any(
        discarded in str(r.get("prompt") or "") for r in _read_mcp_turn_records(cli_log_path)
    )


def test_agreements_full_lifecycle_and_cold_restart(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_agreements"
    wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude")
    log1 = tmp_path / "agr_run1.jsonl"
    log2 = tmp_path / "agr_run2.jsonl"

    session1, _ = _launch_agent_session(
        studio_launcher,
        tmp_path,
        case_dir=case_dir,
        cli_log_path=log1,
        wrapper_path=wrapper,
    )
    client1 = session1.client

    try:
        _open_agent_chat_dock(session1)
        _open_session_menu_action(session1, "Session Agreements...", async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.agreements")
        client1.set_text({"ui_id": "dialog.agreements.title"}, "Boost Ceiling")
        client1.set_text({"ui_id": "dialog.agreements.detail"}, "Do not exceed 18 psi.")
        client1.click({"ui_id": "dialog.agreements.save_btn"})
        _wait_until(
            lambda: int(client1.get_widget_info({"ui_id": "dialog.agreements.list"})["count"]) == 1,
            description="agreement added",
        )
        client1.click({"ui_id": "dialog.agreements.close_btn"})
        client1.wait_for_no_modal()

        agr_btn = client1.wait_for({"ui_id": "dock.agent_chat.agreements_btn"})
        assert agr_btn.get("text") == "Agreements (1)"

        _send_chat_prompt(session1, ECHO_AGREEMENTS_TRIGGER)
        echo1 = _wait_for_turn_matching(session1, log1, ECHO_AGREEMENTS_TRIGGER)
        reply1 = str(echo1.get("reply") or "")
        assert "AGREEMENTS_FOUND=1" in reply1
        assert "Boost Ceiling" in reply1
        assert "Do not exceed 18 psi." in reply1

        _send_chat_prompt(session1, "/compact")
        _wait_until(
            lambda: int(_read_session_metadata(session1).get("compaction_count", 0)) >= 1,
            timeout=15.0,
            description="compaction completed before restart",
        )
    finally:
        _dismiss_active_modal_if_any(session1)
    session1.stop(graceful=True)

    # Cold restart with the same case_dir
    session2, _ = _launch_agent_session(
        studio_launcher,
        tmp_path,
        case_dir=case_dir,
        cli_log_path=log2,
        wrapper_path=wrapper,
    )
    client2 = session2.client

    try:
        _open_agent_chat_dock(session2)
        agr_btn2 = client2.wait_for({"ui_id": "dock.agent_chat.agreements_btn"})
        assert agr_btn2.get("text") == "Agreements (1)"

        _send_chat_prompt(session2, ECHO_AGREEMENTS_TRIGGER)
        echo2 = _wait_for_turn_matching(session2, log2, ECHO_AGREEMENTS_TRIGGER)
        reply2 = str(echo2.get("reply") or "")
        assert "AGREEMENTS_FOUND=1" in reply2
        assert "Do not exceed 18 psi." in reply2

        # Edit agreement detail
        client2.click({"ui_id": "dock.agent_chat.agreements_btn"}, async_dispatch=True)
        client2.wait_for_modal(ui_id="dialog.agreements")
        client2.set_text({"ui_id": "dialog.agreements.detail"}, "Limit boost to 16 psi.")
        client2.click({"ui_id": "dialog.agreements.save_btn"})
        client2.click({"ui_id": "dialog.agreements.close_btn"})
        client2.wait_for_no_modal()

        _send_chat_prompt(session2, f"{ECHO_AGREEMENTS_TRIGGER} edited")
        echo_edit = _wait_for_turn_matching(session2, log2, f"{ECHO_AGREEMENTS_TRIGGER} edited")
        assert "Limit boost to 16 psi." in str(echo_edit.get("reply") or "")

        # Deactivate (revoke) agreement
        client2.click({"ui_id": "dock.agent_chat.agreements_btn"}, async_dispatch=True)
        client2.wait_for_modal(ui_id="dialog.agreements")
        client2.click({"ui_id": "dialog.agreements.active_check"})
        client2.click({"ui_id": "dialog.agreements.save_btn"})
        client2.click({"ui_id": "dialog.agreements.close_btn"})
        client2.wait_for_no_modal()
        assert (
            client2.get_widget_info({"ui_id": "dock.agent_chat.agreements_btn"})["text"]
            == "Agreements (0/1)"
        )

        _send_chat_prompt(session2, f"{ECHO_AGREEMENTS_TRIGGER} revoked")
        echo_revoked = _wait_for_turn_matching(session2, log2, f"{ECHO_AGREEMENTS_TRIGGER} revoked")
        assert "AGREEMENTS_FOUND=0" in str(echo_revoked.get("reply") or "")

        # Delete agreement
        client2.click({"ui_id": "dock.agent_chat.agreements_btn"}, async_dispatch=True)
        client2.wait_for_modal(ui_id="dialog.agreements")
        client2.click({"ui_id": "dialog.agreements.delete_btn"})
        _wait_until(
            lambda: int(client2.get_widget_info({"ui_id": "dialog.agreements.list"})["count"]) == 0,
            description="agreement deleted",
        )
        client2.click({"ui_id": "dialog.agreements.close_btn"})
        client2.wait_for_no_modal()
        assert (
            client2.get_widget_info(
                {"ui_id": "dock.agent_chat.agreements_btn", "visible_only": False}
            )["visible"]
            is False
        )
    finally:
        _dismiss_active_modal_if_any(session2)


def test_sessions_auto_title_user_lock_bad_import_delete_and_cold_restart(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_sessions"
    wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude")
    log1 = tmp_path / "sess_run1.jsonl"
    log2 = tmp_path / "sess_run2.jsonl"
    corrupt_archive = tmp_path / "corrupt_session.tar.gz"
    corrupt_archive.write_bytes(b"not-a-valid-tar-gzip")
    traversal_archive = _write_traversal_tar(tmp_path / "traversal_session.tar.gz")

    session1, _ = _launch_agent_session(
        studio_launcher,
        tmp_path,
        case_dir=case_dir,
        cli_log_path=log1,
        wrapper_path=wrapper,
    )
    client1 = session1.client

    try:
        _open_agent_chat_dock(session1)
        marker = "Analyze idle AFR stability"
        _send_chat_prompt(session1, marker)
        _wait_for_turn_matching(session1, log1, marker)

        # Wait for the post-turn automatic background title before exercising manual Auto-Title.
        _wait_until(
            lambda: (
                client1.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
                != "New Session"
                and _read_session_metadata(session1).get("title_source") == "auto_model"
            ),
            timeout=15.0,
            description="initial background auto-title completed",
        )

        # Explicitly verify "Auto-Title Session" replaces an existing manual title and completes
        # before locking the final manual title.
        temp_title = "Pre Auto-Title Temp"
        _open_session_menu_action(session1, "Rename Session...", async_dispatch=True)
        client1.wait_for_modal(class_name="QInputDialog")
        client1.type_text(
            temp_title,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client1.dialog_action("accept")
        client1.wait_for_no_modal()
        assert _read_session_metadata(session1, title=temp_title)["title_source"] == "user"

        _open_session_menu_action(session1, "Auto-Title Session", async_dispatch=False)
        _wait_until(
            lambda: (
                client1.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
                not in {"New Session", temp_title}
                and _read_session_metadata(session1).get("title_source") == "auto_model"
            ),
            timeout=15.0,
            description="explicit Auto-Title Session replaced temporary title",
        )

        # Manual rename sets title_source="user", locking automatic background titling
        locked_title = "Manual Locked Title"
        _open_session_menu_action(session1, "Rename Session...", async_dispatch=True)
        client1.wait_for_modal(class_name="QInputDialog")
        client1.type_text(
            locked_title,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client1.dialog_action("accept")
        client1.wait_for_no_modal()
        meta_locked = _read_session_metadata(session1, title=locked_title)
        assert meta_locked["title_source"] == "user"

        _send_chat_prompt(session1, "Second substantive turn about spark timing")
        _wait_for_turn_matching(session1, log1, "Second substantive turn about spark timing")
        time.sleep(0.3)
        assert _read_session_metadata(session1, title=locked_title)["title_source"] == "user"
        assert (
            client1.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
            == locked_title
        )

        # Reject corrupt and path-traversal .tar.gz archives safely
        count_before = int(
            client1.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"]
        )
        for bad_archive in (corrupt_archive, traversal_archive):
            _open_session_menu_action(session1, "Import Session (.tar.gz)...", async_dispatch=True)
            client1.wait_for_modal(class_name="QFileDialog")
            client1.dialog_action("set_file", file_path=bad_archive, accept=True)
            client1.wait_for_no_modal()
            client1.wait_for_state(
                lambda s: any(
                    "Import failed:" in str(t.get("text", "")) for t in s.get("toasts", ())
                ),
                timeout=10.0,
                description=f"import failed toast for {bad_archive.name}",
            )
            assert (
                int(client1.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
                == count_before
            )
        assert not (session1.config_dir / "evil.txt").exists()
        assert not (tmp_path / "evil.txt").exists()
    finally:
        _dismiss_active_modal_if_any(session1)
    session1.stop(graceful=True)

    # Cold restart: verify locked session title and history persist, then delete current session
    session2, _ = _launch_agent_session(
        studio_launcher,
        tmp_path,
        case_dir=case_dir,
        cli_log_path=log2,
        wrapper_path=wrapper,
    )
    client2 = session2.client

    try:
        _open_agent_chat_dock(session2)
        assert (
            client2.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
            == locked_title
        )
        _wait_for_feed_marker(session2, "Analyze idle AFR stability")

        # Create a second session, then delete current session
        client2.click({"ui_id": "dock.agent_chat.new_session_btn"})
        _wait_until(
            lambda: (
                int(client2.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
                == 2
            ),
            description="second session created after restart",
        )
        _open_session_menu_action(session2, "Delete Current Session", async_dispatch=False)
        _wait_until(
            lambda: (
                int(client2.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
                == 1
            ),
            description="current session deleted",
        )
        assert (
            client2.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["current_text"]
            == locked_title
        )
    finally:
        _dismiss_active_modal_if_any(session2)


def test_scroll_latest_work_steps_and_multi_question_cards(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client
    _open_agent_chat_dock(session)

    # 1. Work group + thinking + ok step + error step
    _send_chat_prompt(session, WORK_STEPS_TRIGGER)
    _wait_for_turn_matching(session, cli_log_path, WORK_STEPS_TRIGGER)
    _wait_for_feed_marker(session, "WORK_STEPS_OK")

    work_toggle = {
        "object_name": "AgentWorkToggleBtn",
        "within": {"ui_id": "dock.agent_chat.feed_scroll"},
    }
    client.wait_for(work_toggle)
    client.click(work_toggle)
    step_loc = {
        "object_name": "AgentStepToggleBtn",
        "within": {"ui_id": "dock.agent_chat.feed_scroll"},
    }
    _wait_until(
        lambda: int(client.query(step_loc).get("count", 0)) >= 3,
        description="work steps expanded showing thinking, ok, and error steps",
    )
    step_matches = client.query(step_loc).get("matches", [])
    step_texts = [
        str(m.get("tooltip") or m.get("text") or "") for m in step_matches if isinstance(m, dict)
    ]
    assert any("Thinking" in t for t in step_texts)
    assert any("get_dashboard_state" in t for t in step_texts)
    assert any("error" in t.lower() for t in step_texts)

    # Expand one step detail, then collapse the work group
    err_idx = next(i for i, t in enumerate(step_texts) if "error" in t.lower())
    client.click({**step_loc, "index": err_idx})
    client.click(work_toggle)

    # 2. Multi-select QuestionCard with custom input + persistence across session switch
    _send_chat_prompt(session, f"{QUESTION_MULTI_TRIGGER} submit")
    client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
    for label in ("RPM", "AFR"):
        client.click(
            {
                "class_name": "QCheckBox",
                "within": {"ui_id": "agent.card.question"},
                "properties": {"opt_label": label},
            }
        )
    client.set_text(
        {
            "object_name": "AgentQuestionCustomInput",
            "within": {"ui_id": "agent.card.question"},
        },
        "OilTemp",
    )
    client.click({"ui_id": "agent.card.question.submit_btn"})
    client.wait_gone({"ui_id": "agent.card.question"})
    multi_turn = _wait_for_turn_matching(session, cli_log_path, f"{QUESTION_MULTI_TRIGGER} submit")
    parsed_ans = json.loads(str(multi_turn.get("question_answer") or ""))
    assert parsed_ans.get("cancelled") is False
    assert parsed_ans.get("answers", {}).get("channels") == ["RPM", "AFR", "OilTemp"]

    qa_card_loc = {
        "object_name": "AgentQuestionSummaryCard",
        "within": {"ui_id": "dock.agent_chat.feed_scroll"},
    }
    client.wait_for(qa_card_loc)
    _wait_for_feed_marker(session, "RPM, AFR, OilTemp")

    first_session_box: list[str] = []

    def _has_first_session_id() -> bool:
        sid = str(_read_session_metadata(session).get("id") or "")
        if sid:
            first_session_box[:] = [sid]
            return True
        return False

    _wait_until(_has_first_session_id, description="first session id persisted")
    first_session_id = first_session_box[0]

    client.click({"ui_id": "dock.agent_chat.new_session_btn"})
    _wait_until(
        lambda: (
            int(client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"]) == 2
        ),
        description="switched to second session",
    )
    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=first_session_id)
    client.wait_for(qa_card_loc)
    _wait_for_feed_marker(session, "RPM, AFR, OilTemp")

    # 3. QuestionCard cancel flow
    _send_chat_prompt(session, f"{QUESTION_MULTI_TRIGGER} cancel")
    client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
    client.click({"ui_id": "agent.card.question.cancel_btn"})
    client.wait_gone({"ui_id": "agent.card.question"})
    cancel_turn = _wait_for_turn_matching(session, cli_log_path, f"{QUESTION_MULTI_TRIGGER} cancel")
    assert "QUESTION_CANCELLED" in str(cancel_turn.get("reply") or "")
    _wait_for_feed_marker(session, "(cancelled)")

    # 4. Scroll-to-latest floating button
    for idx in range(5):
        long_prompt = f"scroll filler turn {idx} " + ("telemetry_line " * 16)
        _send_chat_prompt(session, long_prompt)
        _wait_for_turn_matching(session, cli_log_path, f"scroll filler turn {idx}")

    scroll_loc = {"ui_id": "dock.agent_chat.feed_scroll"}
    _wait_until(
        lambda: int(client.scroll_widget(scroll_loc, to_bottom=True)["vertical_max"]) > 80,
        description="chat feed scrollable",
    )
    top_state = client.scroll_widget(scroll_loc, to_top=True)
    assert int(top_state["vertical"]) == int(top_state["vertical_min"])
    client.wait_for({"ui_id": "dock.agent_chat.scroll_latest_btn", "visible_only": True})
    client.click({"ui_id": "dock.agent_chat.scroll_latest_btn"})
    _wait_until(
        lambda: (
            int(client.scroll_widget(scroll_loc)["vertical"])
            >= int(client.scroll_widget(scroll_loc)["vertical_max"]) - 48
        ),
        description="scroll_latest_btn jumps back to bottom",
    )
    assert (
        client.get_widget_info(
            {"ui_id": "dock.agent_chat.scroll_latest_btn", "visible_only": False}
        )["visible"]
        is False
    )


def test_markdown_wide_table_deeplinks_and_quick_attachments(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "synth_8k.bin"
    rom_path.write_bytes(build_synthetic_rom_image())
    csv_path = build_deterministic_replay_csv(tmp_path / "sample_pull.csv")

    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        demo=False,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_ECU_PACK_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Load ROM and replay CSV so deeplinks and quick-attach buttons have live targets
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for({"ui_id": "dock.rom_tree"})

        client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=csv_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for({"ui_id": "replay.bar", "visible_only": True})

        _open_agent_chat_dock(session)
        _send_chat_prompt(session, WIDE_TABLE_DEEPLINKS_TRIGGER)
        _wait_for_turn_matching(session, cli_log_path, WIDE_TABLE_DEEPLINKS_TRIGGER)
        _wait_for_feed_marker(session, "WIDE_TABLE_DEEPLINKS_OK")

        # Wide table renders in a horizontally scrollable _HorizontalTableBrowser
        wide_browser_loc = {
            "class_name": "_HorizontalTableBrowser",
            "within": {"ui_id": "dock.agent_chat.feed_scroll"},
        }
        client.wait_for(wide_browser_loc)
        table_scroll = client.scroll_widget(wide_browser_loc)
        assert int(table_scroll["horizontal_max"]) > 0

        # Activate rom:// and replay:// deeplinks
        link_browser_loc = {
            "object_name": "AgentMarkdownView",
            "text_contains": "Primary Fuel Map",
            "within": {"ui_id": "dock.agent_chat.feed_scroll"},
        }
        client.activate_link(link_browser_loc, href="rom:?id=fuel_main")
        client.wait_for({"ui_id": "rom3d.table_canvas"}, timeout=10.0)

        client.activate_link(link_browser_loc, href="replay:?t=14.82")
        _wait_until(
            lambda: (
                abs(
                    float(
                        _parse_mcp_payload(
                            mcp.call_tool("get_dashboard_state", {"section": "replay"})
                        )["replay"]["position_s"]
                    )
                    - 14.82
                )
                <= 0.15
            ),
            description="replay seeked to 14.82s via deeplink",
        )

        # Quick attachment buttons: Replay, ROM, and Shot
        client.click({"ui_id": "dock.agent_chat.add_replay_btn"})
        client.click({"ui_id": "dock.agent_chat.add_rom_btn"})
        client.click({"ui_id": "dock.agent_chat.add_shot_btn"})
        for chip_prefix in ("Replay", "ROM:", "Screenshot ("):
            client.wait_for(
                {
                    "class_name": "QPushButton",
                    "text_contains": chip_prefix,
                    "within": {"ui_id": "dock.agent_chat"},
                },
                timeout=10.0,
            )

        # Agent reads screenshot attachment asset via read_chat_attachment
        _send_chat_prompt(session, READ_ATTACHMENT_TRIGGER)
        att_turn = _wait_for_turn_matching(session, cli_log_path, READ_ATTACHMENT_TRIGGER)
        reply = str(att_turn.get("reply") or "")
        assert "ATTACHMENT_READ=" in reply
        assert "asset_id" in reply
        mcp_tools = [str(c.get("tool") or "") for c in att_turn.get("mcp_calls", ())]
        assert "read_chat_attachment" in mcp_tools

        # Verify standalone Replay quick attachment is also readable via MCP
        client.click({"ui_id": "dock.agent_chat.add_replay_btn"})
        _send_chat_prompt(session, f"{READ_ATTACHMENT_TRIGGER} replay_only")
        replay_turn = _wait_for_turn_matching(
            session, cli_log_path, f"{READ_ATTACHMENT_TRIGGER} replay_only"
        )
        assert "ATTACHMENT_READ=" in str(replay_turn.get("reply") or "")
        assert "Replay" in str(replay_turn.get("reply") or "")
    finally:
        _dismiss_active_modal_if_any(session)
