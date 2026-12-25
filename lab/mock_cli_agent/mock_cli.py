#!/usr/bin/env python3
"""Deterministic stdlib-only mock CLI agent supporting Claude, Codex, and ACP protocols."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[2])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from lab.mock_cli_agent import mcp_http

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

if sys.platform == "win32":
    import msvcrt

    @contextmanager
    def _trace_file_lock(lock_path: Path) -> Generator[None, None, None]:
        with lock_path.open("a+b") as lock_fh:
            lock_fh.seek(0, os.SEEK_END)
            if lock_fh.tell() == 0:
                lock_fh.write(b"\0")
                lock_fh.flush()
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    @contextmanager
    def _trace_file_lock(lock_path: Path) -> Generator[None, None, None]:
        with lock_path.open("a+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


TRACE_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
DASHBOARD_MCP_NAME = "nulz"


def _emit_json(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _arg_value(argv: Sequence[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, token in enumerate(argv):
        if token == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if token.startswith(prefix):
            return token[len(prefix) :]
    return ""


def _extract_text_content(raw: object) -> str:
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, list):
        return ""
    parts: list[str] = []
    for item in raw:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


def _format_reply(
    prefix: str,
    prompt: str,
    mcp_calls: list[dict[str, Any]],
) -> str:
    first_line = prompt.strip().splitlines()[0][:120] if prompt.strip() else "empty"
    reply = f"{prefix}: {first_line}"
    if mcp_calls:
        encoded = json.dumps(mcp_calls, ensure_ascii=False, separators=(",", ":"))
        reply = f"{reply}\nMCP_RESULTS={encoded}"
    return reply


def _append_trace_log(record: Mapping[str, Any]) -> None:
    raw_path = os.environ.get(TRACE_LOG_ENV, "").strip()
    if not raw_path:
        return
    log_path = Path(raw_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = log_path.with_name(f"{log_path.name}.lock")
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with _trace_file_lock(lock_path), log_path.open("ab") as fh:
        fh.write(payload)
        fh.flush()


def _load_claude_mcp(argv: Sequence[str]) -> tuple[str, str]:
    raw_path = _arg_value(argv, "--mcp-config")
    if not raw_path:
        return "", ""
    cfg_path = Path(raw_path)
    if not cfg_path.is_file():
        return "", ""
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    srv = servers.get(DASHBOARD_MCP_NAME) if isinstance(servers, dict) else None
    if not isinstance(srv, dict):
        return "", ""
    url = str(srv.get("url") or "").strip()
    headers = srv.get("headers")
    auth = str(headers.get("Authorization") or "") if isinstance(headers, dict) else ""
    return url, mcp_http.parse_bearer_header(auth)


def _load_codex_mcp() -> tuple[str, str]:
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    if not codex_home:
        return "", ""
    cfg_path = Path(codex_home) / "config.toml"
    if not cfg_path.is_file():
        return "", ""
    try:
        parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "", ""
    servers = parsed.get("mcp_servers")
    srv = servers.get(DASHBOARD_MCP_NAME) if isinstance(servers, dict) else None
    if not isinstance(srv, dict):
        return "", ""
    url = str(srv.get("url") or "").strip()
    token_env = str(srv.get("bearer_token_env_var") or "").strip()
    token = os.environ.get(token_env, "").strip() if token_env else ""
    return url, token


def _extract_acp_mcp(raw_servers: object) -> tuple[str, str]:
    if not isinstance(raw_servers, list):
        return "", ""
    for srv in raw_servers:
        if not isinstance(srv, dict) or srv.get("name") != DASHBOARD_MCP_NAME:
            continue
        url = str(srv.get("url") or "").strip()
        token = ""
        headers = srv.get("headers")
        if isinstance(headers, list):
            for hdr in headers:
                if isinstance(hdr, dict) and str(hdr.get("name") or "").lower() == "authorization":
                    token = mcp_http.parse_bearer_header(str(hdr.get("value") or ""))
                    break
        elif isinstance(headers, dict):
            for key, val in headers.items():
                if str(key).lower() == "authorization":
                    token = mcp_http.parse_bearer_header(str(val or ""))
                    break
        return url, token
    return "", ""


def _read_json_message(raw_line: str) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _handle_claude_control_request(msg: Mapping[str, Any]) -> bool:
    req_id = msg.get("request_id")
    raw_req = msg.get("request")
    req: Mapping[str, Any] = raw_req if isinstance(raw_req, dict) else {}
    subtype = str(req.get("subtype") or "")
    if subtype == "initialize":
        _emit_json(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": req_id,
                    "response": {"capabilities": {}},
                },
            }
        )
        return False
    if subtype == "supported_models":
        _emit_json(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": req_id,
                    "response": {
                        "models": [
                            {
                                "value": "claude-mock-1",
                                "displayName": "Claude Mock 1",
                                "contextWindow": 200000,
                                "supportedEfforts": ["low", "medium", "high"],
                            }
                        ]
                    },
                },
            }
        )
        return False
    return subtype == "interrupt"


def _run_claude(argv: Sequence[str]) -> int:
    mcp_url, bearer_token = _load_claude_mcp(argv)
    session_id = _arg_value(argv, "--resume") or "claude-session-1"
    for raw_line in sys.stdin:
        msg = _read_json_message(raw_line)
        if msg is None:
            continue
        msg_type = msg.get("type")
        if msg_type == "control_request":
            if _handle_claude_control_request(msg):
                return 0
            continue
        if msg_type != "user":
            continue
        raw_message = msg.get("message")
        content = raw_message.get("content") if isinstance(raw_message, dict) else ""
        prompt = _extract_text_content(content)
        mcp_calls = mcp_http.execute_mcp_directives(
            prompt,
            mcp_url=mcp_url,
            bearer_token=bearer_token,
        )
        full_text = _format_reply("MOCK_CLAUDE_OK", prompt, mcp_calls)
        _append_trace_log(
            {
                "engine": "claude",
                "argv": list(argv),
                "mcp_url": mcp_url,
                "prompt": prompt,
                "mcp_calls": mcp_calls,
                "reply": full_text,
            }
        )
        _emit_json(
            {
                "type": "stream_event",
                "session_id": session_id,
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": full_text},
                },
            }
        )
        _emit_json(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": session_id,
                "result": full_text,
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 45,
                    "context_window": 200000,
                },
            }
        )
    return 0


def _rpc_result(req_id: object, result: Mapping[str, Any]) -> None:
    _emit_json({"jsonrpc": "2.0", "id": req_id, "result": dict(result)})


def _rpc_error(req_id: object, code: int, message: str) -> None:
    _emit_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _rpc_notify(method: str, params: Mapping[str, Any]) -> None:
    _emit_json({"jsonrpc": "2.0", "method": method, "params": dict(params)})


def _handle_codex_turn_start(
    argv: Sequence[str],
    req_id: object,
    params: Mapping[str, Any],
    *,
    thread_id: str,
    turn_id: str,
) -> None:
    _rpc_result(req_id, {"turn": {"id": turn_id, "status": "inProgress"}})
    mcp_url, bearer_token = _load_codex_mcp()
    prompt = _extract_text_content(params.get("input"))
    mcp_calls = mcp_http.execute_mcp_directives(
        prompt,
        mcp_url=mcp_url,
        bearer_token=bearer_token,
    )
    full_text = _format_reply("MOCK_CODEX_OK", prompt, mcp_calls)
    _append_trace_log(
        {
            "engine": "codex",
            "argv": list(argv),
            "mcp_url": mcp_url,
            "prompt": prompt,
            "mcp_calls": mcp_calls,
            "reply": full_text,
        }
    )
    _rpc_notify(
        "item/agentMessage/delta",
        {"threadId": thread_id, "turnId": turn_id, "delta": full_text},
    )
    _rpc_notify(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {
                "last": {
                    "inputTokens": 120,
                    "outputTokens": 45,
                    "totalTokens": 165,
                },
                "modelContextWindow": 128000,
            },
        },
    )
    _rpc_notify(
        "turn/completed",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "status": "completed",
            "turn": {"id": turn_id, "status": "completed"},
        },
    )


def _dispatch_codex_message(
    argv: Sequence[str],
    msg: Mapping[str, Any],
    state: dict[str, Any],
) -> None:
    method = str(msg.get("method") or "")
    req_id = msg.get("id")
    raw_params = msg.get("params")
    params: Mapping[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    if method == "initialized":
        return
    if method == "initialize":
        _rpc_result(req_id, {"serverInfo": {"name": "codex-mock", "version": "1.0.0"}})
    elif method == "model/list":
        _rpc_result(
            req_id,
            {
                "data": [
                    {
                        "id": "codex-mock-1",
                        "displayName": "Codex Mock 1",
                        "contextWindow": 128000,
                        "supportedReasoningEfforts": ["low", "medium", "high"],
                        "isDefault": True,
                    }
                ]
            },
        )
    elif method == "thread/start":
        state["thread_id"] = "codex-thread-1"
        _rpc_result(req_id, {"thread": {"id": state["thread_id"]}})
    elif method == "thread/resume":
        state["thread_id"] = str(params.get("threadId") or "codex-thread-1")
        _rpc_result(req_id, {"thread": {"id": state["thread_id"]}})
    elif method == "turn/start":
        state["turn_counter"] = int(state["turn_counter"]) + 1
        tid = str(params.get("threadId") or state["thread_id"])
        _handle_codex_turn_start(
            argv,
            req_id,
            params,
            thread_id=tid,
            turn_id=f"codex-turn-{state['turn_counter']}",
        )
    elif method == "thread/compact/start":
        tid = str(params.get("threadId") or state["thread_id"])
        _rpc_result(req_id, {})
        _rpc_notify("thread/compacted", {"threadId": tid})
    elif method == "turn/interrupt":
        _rpc_result(req_id, {})
    elif req_id is not None:
        _rpc_error(req_id, -32601, f"Unsupported mock Codex method: {method}")


def _run_codex(argv: Sequence[str]) -> int:
    state: dict[str, Any] = {"thread_id": "codex-thread-1", "turn_counter": 0}
    for raw_line in sys.stdin:
        msg = _read_json_message(raw_line)
        if msg is not None:
            _dispatch_codex_message(argv, msg, state)
    return 0


def _acp_config_options() -> list[dict[str, Any]]:
    return [
        {
            "id": "model",
            "name": "Model",
            "currentValue": "acp-mock-1",
            "options": [{"value": "acp-mock-1", "name": "ACP Mock 1"}],
        }
    ]


def _handle_acp_prompt(
    argv: Sequence[str],
    req_id: object,
    params: Mapping[str, Any],
    sessions_mcp: Mapping[str, tuple[str, str]],
) -> None:
    sid = str(params.get("sessionId") or "")
    mcp_url, bearer_token = sessions_mcp.get(sid, ("", ""))
    prompt = _extract_text_content(params.get("prompt"))
    mcp_calls = mcp_http.execute_mcp_directives(
        prompt,
        mcp_url=mcp_url,
        bearer_token=bearer_token,
    )
    full_text = _format_reply("MOCK_ACP_OK", prompt, mcp_calls)
    _append_trace_log(
        {
            "engine": "acp",
            "argv": list(argv),
            "mcp_url": mcp_url,
            "prompt": prompt,
            "mcp_calls": mcp_calls,
            "reply": full_text,
        }
    )
    _rpc_notify(
        "session/update",
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": full_text},
            },
        },
    )
    _rpc_notify(
        "session/update",
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "usage_update",
                "used": 165,
                "size": 128000,
                "inputTokens": 120,
                "outputTokens": 45,
            },
        },
    )
    _rpc_result(req_id, {"stopReason": "end_turn"})


def _run_acp(argv: Sequence[str]) -> int:
    sessions_mcp: dict[str, tuple[str, str]] = {}
    session_counter = 0
    for raw_line in sys.stdin:
        msg = _read_json_message(raw_line)
        if msg is None:
            continue
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        raw_params = msg.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if method == "session/cancel":
            continue
        if method == "initialize":
            _rpc_result(
                req_id,
                {"protocolVersion": 1, "agentInfo": {"name": "acp-mock", "version": "1.0.0"}},
            )
        elif method == "session/new":
            session_counter += 1
            sid = f"acp-session-{session_counter}"
            sessions_mcp[sid] = _extract_acp_mcp(params.get("mcpServers"))
            _rpc_result(req_id, {"sessionId": sid, "configOptions": _acp_config_options()})
        elif method == "session/load":
            sid = str(params.get("sessionId") or "acp-session-1")
            sessions_mcp[sid] = _extract_acp_mcp(params.get("mcpServers"))
            _rpc_result(req_id, {"sessionId": sid, "configOptions": _acp_config_options()})
        elif method == "session/set_config_option":
            _rpc_result(req_id, {})
        elif method == "session/prompt":
            _handle_acp_prompt(argv, req_id, params, sessions_mcp)
        elif req_id is not None:
            _rpc_error(req_id, -32601, f"Unsupported mock ACP method: {method}")
    return 0


def detect_engine(argv: Sequence[str]) -> str:
    """Detect the requested agent wire protocol from CLI arguments."""
    if any(tok == "--input-format" or tok.startswith("--input-format=") for tok in argv):
        return "claude"
    if "app-server" in argv:
        return "codex"
    if "acp" in argv:
        return "acp"
    raise ValueError(f"mock_cli: unable to detect engine from argv: {list(argv)!r}")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    engine = detect_engine(args)
    if engine == "claude":
        return _run_claude(args)
    if engine == "codex":
        return _run_codex(args)
    return _run_acp(args)


if __name__ == "__main__":
    raise SystemExit(main())
