"""Out-of-process E2E coverage for ACP tool activities, mcp_only guard, and keepalive TTL."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    ACP_ASK_LIVE_MATCH_TRIGGER,
    ACP_MCP_ONLY_GUARD_TRIGGER,
    ACP_TOOL_ACTIVITIES_TRIGGER,
    create_mock_cli_wrapper,
)
from suites.test_ai_chat_advanced import (
    _dismiss_active_modal_if_any,
    _open_agent_chat_dock,
    _open_session_menu_action,
    _send_chat_prompt,
    _wait_for_turn_matching,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_BOILERPLATE_ALLOW_ALL = "Approved via session Allow All"


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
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


def _launch_acp_session(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    cli_tool_policy: str,
    mcp_scope: str = "inherit_harness",
) -> tuple[StudioSession, Path]:
    cli_log_path = tmp_path / f"mock_acp_{cli_tool_policy}.jsonl"
    wrapper = create_mock_cli_wrapper(tmp_path, name=f"mock-acp-{cli_tool_policy}")
    session = studio_launcher(
        demo=True,
        settings_overrides={
            "agent": {
                "engine": "cursor",
                "cli_paths": {"cursor": str(wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": cli_tool_policy,
                "mcp_scope": mcp_scope,
                "desktop_notifications": False,
            }
        },
        extra_env={_CLI_LOG_ENV: str(cli_log_path)},
    )
    return session, cli_log_path


def _load_assistant_message_from_chat_json(
    config_dir: Path,
    marker: str,
) -> dict[str, Any] | None:
    sessions_root = config_dir / "agent_sessions"
    if not sessions_root.is_dir():
        return None
    for chat_path in sessions_root.glob("*/chat.json"):
        try:
            doc = json.loads(chat_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        messages = doc.get("messages") if isinstance(doc, dict) else None
        if not isinstance(messages, list):
            continue
        for msg in reversed(messages):
            if (
                isinstance(msg, dict)
                and msg.get("role") == "assistant"
                and marker in str(msg.get("text") or "")
            ):
                return msg
    return None


if sys.platform == "win32":
    from ctypes import POINTER, WinDLL, byref, c_bool, c_uint32, c_void_p, get_last_error

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _ERROR_ACCESS_DENIED = 5
    _STILL_ACTIVE = 259
    _kernel32 = WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [c_uint32, c_bool, c_uint32]
    _kernel32.OpenProcess.restype = c_void_p
    _kernel32.GetExitCodeProcess.argtypes = [c_void_p, POINTER(c_uint32)]
    _kernel32.GetExitCodeProcess.restype = c_bool
    _kernel32.CloseHandle.argtypes = [c_void_p]
    _kernel32.CloseHandle.restype = c_bool


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return get_last_error() == _ERROR_ACCESS_DENIED
        try:
            exit_code = c_uint32(0)
            ok = bool(_kernel32.GetExitCodeProcess(handle, byref(exit_code)))
            return ok and int(exit_code.value) == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _step_label_pairs(client: Any) -> list[tuple[str, str]]:
    """Return ``(full_unelided_text, visible_text)`` pairs for rendered ``AgentStepToggleBtn``s."""
    matches = client.query(
        {
            "object_name": "AgentStepToggleBtn",
            "within": {"ui_id": "dock.agent_chat.feed_scroll"},
        },
        limit=50,
    ).get("matches", [])
    pairs: list[tuple[str, str]] = []
    for match in matches:
        if not isinstance(match, dict):
            continue
        vis = str(match.get("text") or "")
        full = str(match.get("tooltip") or vis)
        pairs.append((full, vis))
    return pairs


def test_acp_tool_activities_persist_render_dedup_and_delete_session_closes_engine(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify ACP tool_activity persistence, call_id UI matching, keepalive, and delete cleanup."""
    session, cli_log_path = _launch_acp_session(
        studio_launcher,
        tmp_path,
        cli_tool_policy="allow_all",
    )
    client = session.client

    try:
        _open_agent_chat_dock(session)

        # Turn 1: stream concurrent read_file, search_web, run_command, external MCP,
        # failed tool, deduplicated local MCP call, and allow_all permission.
        _send_chat_prompt(session, f"{ACP_TOOL_ACTIVITIES_TRIGGER} turn1")
        turn1 = _wait_for_turn_matching(session, cli_log_path, "turn1", timeout=25.0)
        assert "ACP_ACTIVITIES_DONE local_ok=True perm=allow" in str(turn1.get("reply") or "")
        pid_turn1 = int(turn1["pid"])
        assert pid_turn1 > 0

        # 1. Verify persisted chat.json contains tool_activities, tool parts, and call_id.
        assistant_msg: dict[str, Any] = {}

        def _chat_json_persisted() -> bool:
            nonlocal assistant_msg
            found = _load_assistant_message_from_chat_json(
                session.config_dir, "ACP_ACTIVITIES_DONE"
            )
            if found is None:
                return False
            assistant_msg = found
            return True

        _wait_until(
            _chat_json_persisted,
            timeout=10.0,
            description="chat.json persisted with ACP tool activities",
        )

        raw_chat_dump = json.dumps(assistant_msg)
        assert _BOILERPLATE_ALLOW_ALL not in raw_chat_dump

        activities = assistant_msg.get("tool_activities")
        assert isinstance(activities, list) and len(activities) >= 7
        by_call_id = {str(a.get("call_id") or ""): a for a in activities if a.get("call_id")}

        # Both concurrent read_file calls preserved distinctly with single-line labels.
        assert "tc-read-1" in by_call_id and "tc-read-2" in by_call_id
        assert by_call_id["tc-read-1"]["status"] == "done"
        assert by_call_id["tc-read-2"]["status"] == "done"
        assert int(by_call_id["tc-read-1"]["duration_ms"]) == 18
        assert int(by_call_id["tc-read-2"]["duration_ms"]) == 24
        assert "config-ok" in str(by_call_id["tc-read-1"].get("result_preview") or "")
        assert "notes-ok" in str(by_call_id["tc-read-2"].get("result_preview") or "")

        assert by_call_id["tc-search-1"]["status"] == "done"
        assert int(by_call_id["tc-search-1"]["duration_ms"]) == 42
        assert by_call_id["tc-cmd-1"]["status"] == "done"
        assert by_call_id["tc-ext-1"]["status"] == "done"
        assert "ext-kb-ok" in str(by_call_id["tc-ext-1"].get("result_preview") or "")

        assert by_call_id["tc-err-1"]["status"] == "error"
        assert "Simulated command failure" in str(by_call_id["tc-err-1"].get("error") or "")

        # Local dashboard MCP call deduplicated to exactly 1 completed record.
        local_mcp_acts = [a for a in activities if a.get("tool") == "get_dashboard_state"]
        assert len(local_mcp_acts) == 1, f"Expected deduplicated local MCP call: {local_mcp_acts!r}"
        assert local_mcp_acts[0]["status"] == "done"
        assert local_mcp_acts[0].get("call_id") == "tc-local-1"

        # All activity labels are single-line and persisted in parts[] as well.
        for act in activities:
            assert "\n" not in str(act.get("label") or "")
            assert "\r" not in str(act.get("label") or "")
            assert act.get("status") in {"done", "error"}

        tool_parts = [
            p
            for p in (assistant_msg.get("parts") or ())
            if isinstance(p, dict) and p.get("type") == "tool"
        ]
        assert len(tool_parts) == len(activities)

        # 2. Verify Qt _WorkGroupWidget / _WorkStepItem UI rendering and single-line labels.
        work_toggle = client.wait_for(
            {
                "object_name": "AgentWorkToggleBtn",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            },
            timeout=10.0,
        )
        assert work_toggle is not None
        client.click(
            {
                "object_name": "AgentWorkToggleBtn",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        )
        client.process_events(rounds=3)

        step_pairs = _step_label_pairs(client)
        step_full = [full for full, _vis in step_pairs]
        assert len(step_pairs) >= 7, f"Expected rendered work steps, got {step_pairs!r}"
        for full_text, vis_text in step_pairs:
            assert "\n" not in full_text and "\r" not in full_text
            assert "\n" not in vis_text and "\r" not in vis_text
            assert _BOILERPLATE_ALLOW_ALL not in full_text
            assert _BOILERPLATE_ALLOW_ALL not in vis_text
        assert all(not text.endswith("...") for text in step_full), (
            f"Dangling running step found: {step_full!r}"
        )
        assert any("error" in text.lower() for text in step_full)
        assert sum(1 for text in step_full if "read_file" in text.lower()) == 2
        assert sum(1 for text in step_full if "get_dashboard_state" in text.lower()) == 1

        # 3. Turn 2 reuses the same keepalive ACP subprocess (KEEPALIVE_TTL_S == 7200).
        _send_chat_prompt(session, "keepalive reuse check turn2")
        turn2 = _wait_for_turn_matching(session, cli_log_path, "turn2", timeout=20.0)
        assert int(turn2["pid"]) == pid_turn1
        assert _pid_is_alive(pid_turn1) is True

        # 4. Deleting the active session shuts down the running keepalive ACP subprocess.
        _open_session_menu_action(session, "Delete Current Session", async_dispatch=False)
        _wait_until(
            lambda: not _pid_is_alive(pid_turn1),
            timeout=10.0,
            description=f"keepalive ACP subprocess pid={pid_turn1} exited after session deletion",
        )
    finally:
        _dismiss_active_modal_if_any(session)

    # Verify AcpEngine keepalive TTL constant and ToolPermissionRequest.tool_call_id.
    if studio_bin is None:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
        existing_py = env.get("PYTHONPATH", "")
        parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
        script = """
import json
from nulz.agent.acp_engine import KEEPALIVE_TTL_S
from nulz.agent.engine import ToolPermissionRequest, parse_tool_permission_request

file_req = parse_tool_permission_request(
    tool_name="src/main.py",
    kind="read",
    title="src/main.py",
    tool_call_id="tc-file-1",
)
exec_req = parse_tool_permission_request(
    tool_name="bin/bash",
    kind="execute",
    title="bin/bash",
    tool_call_id="tc-exec-1",
)
direct = ToolPermissionRequest(
    tool_name="lookup", server_name="ext", is_mcp=True, tool_call_id="tc-9"
)
print(json.dumps({
    "keepalive_ttl_s": KEEPALIVE_TTL_S,
    "file_is_mcp": file_req.is_mcp,
    "file_call_id": file_req.tool_call_id,
    "exec_is_mcp": exec_req.is_mcp,
    "exec_call_id": exec_req.tool_call_id,
    "direct_dict_call_id": direct.to_dict()["tool_call_id"],
}))
"""
        proc = subprocess.run(
            [str(studio_python), "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
        meta = json.loads(proc.stdout.strip().splitlines()[-1])
        assert float(meta["keepalive_ttl_s"]) == 7200.0
        assert meta["file_is_mcp"] is False
        assert meta["file_call_id"] == "tc-file-1"
        assert meta["exec_is_mcp"] is False
        assert meta["exec_call_id"] == "tc-exec-1"
        assert meta["direct_dict_call_id"] == "tc-9"


def test_acp_mcp_only_guard_denies_file_and_exec_while_prompting_external_mcp(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify cli_tool_policy=mcp_only blocks file/exec slash paths but still prompts real MCP."""
    session, cli_log_path = _launch_acp_session(
        studio_launcher,
        tmp_path,
        cli_tool_policy="mcp_only",
        mcp_scope="inherit_harness",
    )
    client = session.client

    try:
        _open_agent_chat_dock(session)
        _send_chat_prompt(session, f"{ACP_MCP_ONLY_GUARD_TRIGGER} guard-check")

        # File path (src/main.py) and shell path (bin/bash) are auto-denied immediately without
        # prompting; the subsequent external MCP request (extkb/lookup) opens the permission card.
        client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
        client.click({"ui_id": "agent.card.tool_permission.allow_once_btn"})
        client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)

        turn = _wait_for_turn_matching(session, cli_log_path, "guard-check", timeout=20.0)
        reply = str(turn.get("reply") or "")
        assert "MCP_ONLY_GUARD file=deny exec=deny ext_mcp=allow" in reply, reply
    finally:
        _dismiss_active_modal_if_any(session)


def test_acp_live_call_id_matching_and_session_allow_all_no_boilerplate(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify live _WorkGroupWidget call_id matching on duplicate labels and Allow All cleanup."""
    session, cli_log_path = _launch_acp_session(
        studio_launcher,
        tmp_path,
        cli_tool_policy="ask",
        mcp_scope="inherit_harness",
    )
    client = session.client

    try:
        _open_agent_chat_dock(session)
        _send_chat_prompt(session, f"{ACP_ASK_LIVE_MATCH_TRIGGER} ask-live-check")

        # Gate 1: both duplicate-label read_file steps are running live mid-turn.
        client.wait_for(
            {
                "class_name": "WrappedTextBlock",
                "text_contains": "echo first",
                "within": {"ui_id": "agent.card.tool_permission"},
            },
            timeout=15.0,
        )
        client.wait_for(
            {
                "object_name": "AgentWorkToggleBtn",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            },
            timeout=10.0,
        )
        client.click(
            {
                "object_name": "AgentWorkToggleBtn",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        )
        client.process_events(rounds=3)

        live_gate1: list[tuple[str, str]] = []

        def _two_running_steps_visible() -> bool:
            nonlocal live_gate1
            live_gate1 = [
                pair
                for pair in _step_label_pairs(client)
                if "read_file" in pair[0].lower() and "shared.toml" in pair[0].lower()
            ]
            return len(live_gate1) == 2 and all(full.endswith("...") for full, _ in live_gate1)

        _wait_until(
            _two_running_steps_visible,
            timeout=10.0,
            description="two live running duplicate-label read_file steps rendered",
        )

        # Approve Gate 1 once -> mock CLI completes tc-same-1 (index 0, 18 ms) then opens Gate 2.
        client.click({"ui_id": "agent.card.tool_permission.allow_once_btn"})
        client.wait_for(
            {
                "class_name": "WrappedTextBlock",
                "text_contains": "echo second",
                "within": {"ui_id": "agent.card.tool_permission"},
            },
            timeout=15.0,
        )

        # While still mid-turn (before message_added rebuilds from parts), index 0 (tc-same-1)
        # must resolve to 18 ms while index 1 (tc-same-2) remains running ("..."), proving
        # call_id matching beat the reverse-order (tool, label) fallback.
        live_gate2: list[tuple[str, str]] = []

        def _first_step_resolved_live_by_call_id() -> bool:
            nonlocal live_gate2
            live_gate2 = [
                pair
                for pair in _step_label_pairs(client)
                if "read_file" in pair[0].lower() and "shared.toml" in pair[0].lower()
            ]
            return (
                len(live_gate2) == 2
                and not live_gate2[0][0].endswith("...")
                and "18 ms" in live_gate2[0][0]
                and live_gate2[1][0].endswith("...")
            )

        _wait_until(
            _first_step_resolved_live_by_call_id,
            timeout=10.0,
            description="live _WorkGroupWidget resolved step index 0 by call_id while index 1 runs",
        )

        # Click Allow All on Gate 2 -> activates allow_all_session in ToolPermissionGate so
        # Gate 3 is auto-approved with no permission card and without boilerplate activity text.
        client.click({"ui_id": "agent.card.tool_permission.allow_all_btn"})
        client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)

        turn = _wait_for_turn_matching(session, cli_log_path, "ask-live-check", timeout=20.0)
        reply = str(turn.get("reply") or "")
        assert "ACP_ASK_LIVE_MATCH_DONE p1=allow p2=allow p3=allow" in reply, reply

        assistant_msg: dict[str, Any] = {}

        def _ask_chat_persisted() -> bool:
            nonlocal assistant_msg
            found = _load_assistant_message_from_chat_json(
                session.config_dir, "ACP_ASK_LIVE_MATCH_DONE"
            )
            if found is None:
                return False
            assistant_msg = found
            return True

        _wait_until(
            _ask_chat_persisted,
            timeout=10.0,
            description="ask-live-check assistant message persisted to chat.json",
        )

        assert _BOILERPLATE_ALLOW_ALL not in json.dumps(assistant_msg)
        acts = assistant_msg.get("tool_activities")
        assert isinstance(acts, list)
        by_cid = {str(a.get("call_id") or ""): a for a in acts if a.get("call_id")}
        assert int(by_cid["tc-same-1"]["duration_ms"]) == 18
        assert "first-payload" in str(by_cid["tc-same-1"].get("result_preview") or "")
        assert int(by_cid["tc-same-2"]["duration_ms"]) == 24
        assert "second-payload" in str(by_cid["tc-same-2"].get("result_preview") or "")

        # Expand rebuilt work group and verify final order, durations, and zero boilerplate.
        client.click(
            {
                "object_name": "AgentWorkToggleBtn",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        )
        client.process_events(rounds=3)
        final_pairs = _step_label_pairs(client)
        assert len(final_pairs) >= 2
        for full_text, vis_text in final_pairs:
            assert "\n" not in full_text and "\r" not in full_text
            assert "\n" not in vis_text and "\r" not in vis_text
            assert _BOILERPLATE_ALLOW_ALL not in full_text
            assert _BOILERPLATE_ALLOW_ALL not in vis_text
            assert not full_text.endswith("...")
        read_steps = [
            full for full, _ in final_pairs if "read_file" in full.lower() and "shared.toml" in full
        ]
        assert len(read_steps) == 2
        assert "18 ms" in read_steps[0]
        assert "24 ms" in read_steps[1]
    finally:
        _dismiss_active_modal_if_any(session)
