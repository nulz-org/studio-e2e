"""ACP v1 tool-activity and mcp_only permission-guard triggers for ``mock_cli.py``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from lab.mock_cli_agent import mcp_http

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

ACP_TOOL_ACTIVITIES_TRIGGER = "E2E_ACP_TOOL_ACTIVITIES"
ACP_MCP_ONLY_GUARD_TRIGGER = "E2E_ACP_MCP_ONLY_GUARD"
ACP_ASK_LIVE_MATCH_TRIGGER = "E2E_ACP_ASK_LIVE_MATCH"


def _send_acp_permission(
    io: Any,  # noqa: ANN401
    *,
    emit_json: Callable[[Mapping[str, Any]], None],
    req_id: int,
    session_id: str,
    tool_call: Mapping[str, Any],
) -> str:
    emit_json(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": dict(tool_call),
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once", "name": "Allow Once"},
                    {"optionId": "reject_once", "kind": "reject_once", "name": "Deny"},
                ],
            },
        }
    )

    def _extract(msg: dict[str, Any]) -> str | None:
        if msg.get("method") is not None or msg.get("id") != req_id:
            return None
        raw_res = msg.get("result")
        res = raw_res if isinstance(raw_res, dict) else {}
        raw_outcome = res.get("outcome")
        outcome = raw_outcome if isinstance(raw_outcome, dict) else {}
        return "allow" if "allow" in str(outcome.get("optionId") or "").lower() else "deny"

    return str(
        io.await_response(
            extract=_extract,
            on_other=lambda m: m.get("method") == "session/cancel",
        )
    )


def _run_tool_activities_scenario(  # noqa: PLR0913
    *,
    sid: str,
    mcp_url: str,
    bearer_token: str,
    io: Any,  # noqa: ANN401
    emit_json: Callable[[Mapping[str, Any]], None],
    rpc_notify: Callable[[str, Mapping[str, Any]], None],
    extra_lines: list[str],
) -> bool:
    def _update(payload: Mapping[str, Any]) -> None:
        rpc_notify("session/update", {"sessionId": sid, "update": dict(payload)})

    # 1. Two concurrent read_file calls resolved out of order (verifies call_id matching
    #    and single-line label sanitization).
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-read-1",
            "toolName": "read_file",
            "kind": "read",
            "title": "Read file\nconfig.toml",
            "rawInput": {"path": "config.toml"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-read-2",
            "toolName": "read_file",
            "kind": "read",
            "title": "Read notes.md",
            "rawInput": {"path": "notes.md"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-read-2",
            "status": "completed",
            "durationMs": 24,
            "rawOutput": {"text": "notes-ok"},
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-read-1",
            "status": "completed",
            "durationMs": 18,
            "rawOutput": {"text": "config-ok"},
        }
    )

    # 2. Web search, command execution, external MCP, and failed tool call.
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-search-1",
            "toolName": "search_web",
            "kind": "search",
            "rawInput": {"query": "VQ35HR cam phasing"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-search-1",
            "status": "completed",
            "durationMs": 42,
            "rawOutput": {"hits": 3},
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-cmd-1",
            "toolName": "run_command",
            "kind": "execute",
            "rawInput": {"command": "echo line1\nline2"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-cmd-1",
            "status": "completed",
            "durationMs": 12,
            "rawOutput": "line1",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-ext-1",
            "toolName": "mcp__extkb__lookup",
            "serverName": "extkb",
            "rawInput": {"topic": "knock"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-ext-1",
            "status": "completed",
            "durationMs": 31,
            "rawOutput": {"summary": "ext-kb-ok"},
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-err-1",
            "toolName": "run_command",
            "kind": "execute",
            "rawInput": {"command": "false"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-err-1",
            "status": "failed",
            "durationMs": 9,
            "error": "Simulated command failure",
        }
    )

    # 3. Local dashboard MCP call paired with ACP tool_call/update for deduplication check.
    #    Issue a synchronous permission round-trip right after tool_call(in_progress) so
    #    _read_stdout processes tc-local-1 before the HTTP MCP call hits mark_local_mcp_completed.
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-local-1",
            "toolName": "mcp__nulz__get_dashboard_state",
            "serverName": "nulz",
            "rawInput": {"section": "summary"},
            "status": "in_progress",
        }
    )
    barrier_res = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9100,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-local-sync-barrier",
            "name": "run_command",
            "kind": "execute",
            "title": "Sync local MCP barrier",
            "rawInput": {"command": "true"},
        },
    )
    if barrier_res == "interrupted":
        return True
    local_ok = False
    if mcp_url and bearer_token:
        try:
            mcp_http.call_mcp_tool(
                mcp_url,
                bearer_token,
                "get_dashboard_state",
                {"section": "summary"},
            )
            local_ok = True
        except Exception:  # noqa: BLE001
            local_ok = False
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-local-1",
            "status": "completed",
            "durationMs": 15,
            "rawOutput": {"ok": local_ok},
        }
    )

    # 4. Auto-approved permission under allow_all must not emit boilerplate activity text.
    perm_res = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9101,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-perm-auto",
            "name": "run_command",
            "kind": "execute",
            "title": "Run status check",
            "rawInput": {"command": "echo auto-allowed"},
        },
    )
    if perm_res == "interrupted":
        return True
    extra_lines.append(f"ACP_ACTIVITIES_DONE local_ok={local_ok} perm={perm_res}")
    return False


def _run_mcp_only_guard_scenario(
    *,
    sid: str,
    io: Any,  # noqa: ANN401
    emit_json: Callable[[Mapping[str, Any]], None],
    extra_lines: list[str],
) -> bool:
    file_dec = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9201,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-file-deny",
            "name": "src/main.py",
            "kind": "read",
            "title": "src/main.py",
            "rawInput": {"path": "src/main.py"},
        },
    )
    if file_dec == "interrupted":
        return True
    exec_dec = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9202,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-exec-deny",
            "name": "bin/bash",
            "kind": "execute",
            "title": "bin/bash",
            "rawInput": {"command": "echo forbidden"},
        },
    )
    if exec_dec == "interrupted":
        return True
    ext_dec = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9203,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-ext-mcp",
            "name": "extkb/lookup",
            "serverName": "extkb",
            "kind": "other",
            "title": "extkb/lookup",
            "rawInput": {"topic": "timing"},
        },
    )
    if ext_dec == "interrupted":
        return True
    extra_lines.append(f"MCP_ONLY_GUARD file={file_dec} exec={exec_dec} ext_mcp={ext_dec}")
    return False


def _run_ask_live_match_scenario(
    *,
    sid: str,
    io: Any,  # noqa: ANN401
    emit_json: Callable[[Mapping[str, Any]], None],
    rpc_notify: Callable[[str, Mapping[str, Any]], None],
    extra_lines: list[str],
) -> bool:
    def _update(payload: Mapping[str, Any]) -> None:
        rpc_notify("session/update", {"sessionId": sid, "update": dict(payload)})

    # Emit two concurrent read_file calls with identical (tool, label) and distinct call_ids.
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-same-1",
            "toolName": "read_file",
            "kind": "read",
            "title": "shared.toml",
            "rawInput": {"path": "shared.toml"},
            "status": "in_progress",
        }
    )
    _update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-same-2",
            "toolName": "read_file",
            "kind": "read",
            "title": "shared.toml",
            "rawInput": {"path": "shared.toml"},
            "status": "in_progress",
        }
    )

    # Gate 1: pause mid-turn so test inspects both live running steps before clicking Allow Once.
    p1 = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9301,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-ask-1",
            "name": "run_command",
            "kind": "execute",
            "title": "First ask check",
            "rawInput": {"command": "echo first"},
        },
    )
    if p1 == "interrupted":
        return True

    # Resolve the first call (index 0) while the second identical-label call (index 1) stays
    # running, distinguishing call_id matching from the reverse-order (tool, label) fallback.
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-same-1",
            "status": "completed",
            "durationMs": 18,
            "rawOutput": {"text": "first-payload"},
        }
    )

    # Gate 2: pause mid-turn so test verifies live call_id match on step 0, then clicks Allow All.
    p2 = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9302,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-ask-2",
            "name": "run_command",
            "kind": "execute",
            "title": "Second ask check",
            "rawInput": {"command": "echo second"},
        },
    )
    if p2 == "interrupted":
        return True

    # Complete the second call after Gate 2.
    _update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-same-2",
            "status": "completed",
            "durationMs": 24,
            "rawOutput": {"text": "second-payload"},
        }
    )

    # Gate 3: auto-approved via ToolPermissionGate session allow_all_session (no UI card).
    p3 = _send_acp_permission(
        io,
        emit_json=emit_json,
        req_id=9303,
        session_id=sid,
        tool_call={
            "toolCallId": "tc-ask-3",
            "name": "run_command",
            "kind": "execute",
            "title": "Third ask check",
            "rawInput": {"command": "echo third"},
        },
    )
    if p3 == "interrupted":
        return True

    extra_lines.append(f"ACP_ASK_LIVE_MATCH_DONE p1={p1} p2={p2} p3={p3}")
    return False


def run_acp_extra_triggers(  # noqa: PLR0913
    user_text: str,
    *,
    sid: str,
    mcp_url: str,
    bearer_token: str,
    io: Any,  # noqa: ANN401
    emit_json: Callable[[Mapping[str, Any]], None],
    rpc_notify: Callable[[str, Mapping[str, Any]], None],
    extra_lines: list[str],
) -> bool:
    """Execute ACP-specific E2E trigger scenarios; return True when cancelled."""
    if ACP_TOOL_ACTIVITIES_TRIGGER in user_text and _run_tool_activities_scenario(
        sid=sid,
        mcp_url=mcp_url,
        bearer_token=bearer_token,
        io=io,
        emit_json=emit_json,
        rpc_notify=rpc_notify,
        extra_lines=extra_lines,
    ):
        return True
    if ACP_ASK_LIVE_MATCH_TRIGGER in user_text and _run_ask_live_match_scenario(
        sid=sid,
        io=io,
        emit_json=emit_json,
        rpc_notify=rpc_notify,
        extra_lines=extra_lines,
    ):
        return True
    return bool(
        ACP_MCP_ONLY_GUARD_TRIGGER in user_text
        and _run_mcp_only_guard_scenario(
            sid=sid,
            io=io,
            emit_json=emit_json,
            extra_lines=extra_lines,
        )
    )
