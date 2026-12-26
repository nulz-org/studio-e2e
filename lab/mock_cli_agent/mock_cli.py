#!/usr/bin/env python3
"""Deterministic stdlib-only mock CLI agent supporting Claude, Codex, and ACP protocols."""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
import tomllib
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[2])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from lab.mock_cli_agent import mcp_http

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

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
QUESTION_TRIGGER = "E2E_ASK_QUESTION"
PERMISSION_TRIGGER = "E2E_TOOL_PERMISSION"
SLOW_TURN_TRIGGER = "E2E_SLOW_TURN"
_SLOW_TURN_RE = re.compile(r"\bE2E_SLOW_TURN(?:=([0-9]+(?:\.[0-9]+)?))?\b")
_AUTO_TITLE_MARKERS = (
    "Generate a concise 2-5 word",
    "Current session title:",
    "You produce short 2-5 word",
)
_Q_OPTS = (
    {"label": "Option Alpha", "description": "Conservative baseline"},
    {"label": "Option Beta", "description": "Balanced response"},
)
_QUESTION_SPEC: dict[str, Any] = {
    "title": "E2E Question",
    "questions": [
        {"header": "choice", "question": "Select calibration strategy", "options": list(_Q_OPTS)}
    ],
}


def _emit_json(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _rpc_result(req_id: object, result: Mapping[str, Any]) -> None:
    _emit_json({"jsonrpc": "2.0", "id": req_id, "result": dict(result)})


def _rpc_error(req_id: object, code: int, message: str) -> None:
    _emit_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _rpc_notify(method: str, params: Mapping[str, Any]) -> None:
    _emit_json({"jsonrpc": "2.0", "method": method, "params": dict(params)})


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


def _read_json_message(raw_line: str) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        parsed = json.loads(line)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _user_prompt_text(prompt: str) -> str:
    marker = "</workbench_context>"
    idx = prompt.rfind(marker)
    return prompt[idx + len(marker) :].strip() if idx >= 0 else prompt


def _is_auto_title_prompt(prompt: str, *, mcp_url: str = "") -> bool:
    if mcp_url:
        return False
    stripped = prompt.lstrip()
    return any(stripped.startswith(marker) for marker in _AUTO_TITLE_MARKERS)


def _parse_slow_turn_seconds(prompt: str, *, mcp_url: str = "") -> float | None:
    if _is_auto_title_prompt(prompt, mcp_url=mcp_url):
        return None
    match = _SLOW_TURN_RE.search(_user_prompt_text(prompt))
    if match is None:
        return None
    return max(0.1, min(10.0, float(match.group(1) or 2.5)))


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


class _TurnIO:
    """Line-buffered stdin reader supporting non-blocking waits across POSIX and Windows."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._pending: deque[dict[str, Any]] = deque()
        threading.Thread(target=self._reader, daemon=True, name="mock-cli-stdin").start()

    def _reader(self) -> None:
        try:
            for raw_line in sys.stdin:
                self._lines.put(raw_line)
        finally:
            self._lines.put(None)

    def next_message(self, *, timeout: float | None = None) -> tuple[dict[str, Any] | None, bool]:
        if self._pending:
            return self._pending.popleft(), False
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                raw = self._lines.get(timeout=rem) if rem is not None else self._lines.get()
            except queue.Empty:
                return None, False
            if raw is None:
                return None, True
            msg = _read_json_message(raw)
            if msg is not None:
                return msg, False

    def await_response(
        self,
        *,
        extract: Callable[[dict[str, Any]], str | None],
        on_other: Callable[[dict[str, Any]], bool],
        timeout_s: float = 60.0,
    ) -> str:
        deadline = time.monotonic() + timeout_s
        deferred: list[dict[str, Any]] = []
        try:
            while time.monotonic() < deadline:
                msg, eof = self.next_message(timeout=min(0.1, deadline - time.monotonic()))
                if eof:
                    return "interrupted"
                if msg is None:
                    continue
                value = extract(msg)
                if value is not None:
                    return value
                if on_other(msg):
                    return "interrupted"
                deferred.append(msg)
            return "deny"
        finally:
            self._pending.extend(deferred)

    def wait_slow_turn(self, seconds: float, on_other: Callable[[dict[str, Any]], bool]) -> bool:
        deadline = time.monotonic() + seconds
        deferred: list[dict[str, Any]] = []
        try:
            while (remaining := deadline - time.monotonic()) > 0.0:
                msg, eof = self.next_message(timeout=min(0.05, remaining))
                if eof:
                    return True
                if msg is None:
                    continue
                if on_other(msg):
                    return True
                deferred.append(msg)
            return False
        finally:
            self._pending.extend(deferred)


@dataclass
class _TurnCtx:
    """Per-turn state for MCP directives, interactive triggers, replies, and trace logs."""

    engine: str
    argv: Sequence[str]
    mcp_url: str
    bearer_token: str
    prompt: str
    prefix: str
    mcp_calls: list[dict[str, Any]] = field(init=False)
    question_answer: str = ""
    permission_decision: str = ""

    def __post_init__(self) -> None:
        self.mcp_calls = mcp_http.execute_mcp_directives(
            self.prompt, mcp_url=self.mcp_url, bearer_token=self.bearer_token
        )

    def _run_question(self) -> None:
        user_text = _user_prompt_text(self.prompt)
        if (
            QUESTION_TRIGGER not in user_text
            or _is_auto_title_prompt(self.prompt, mcp_url=self.mcp_url)
            or not self.mcp_url
            or not self.bearer_token
        ):
            return
        args = dict(_QUESTION_SPEC)
        try:
            resp = mcp_http.call_mcp_tool(
                self.mcp_url,
                self.bearer_token,
                "ask_user_question",
                args,
                timeout_s=60.0,
            )
        except Exception as exc:  # noqa: BLE001
            self.mcp_calls.append(
                {"tool": "ask_user_question", "arguments": args, "ok": False, "error": str(exc)}
            )
            self.question_answer = json.dumps({"error": str(exc)}, separators=(",", ":"))
            return
        self.mcp_calls.append(
            {
                "tool": "ask_user_question",
                "arguments": args,
                "ok": "error" not in resp,
                "response": resp,
            }
        )
        content = resp.get("result", {}).get("content", [])
        text = (
            content[0].get("text")
            if isinstance(content, list) and content and isinstance(content[0], dict)
            else None
        )
        self.question_answer = (
            text.strip()
            if isinstance(text, str) and text.strip()
            else json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
        )

    def run_triggers(
        self,
        io: _TurnIO,
        *,
        request_permission: Callable[[], str],
        on_cancel: Callable[[dict[str, Any]], bool],
        on_slow_start: Callable[[], None] | None = None,
    ) -> bool:
        """Execute prompt triggers; return True when the turn was cancelled/interrupted."""
        self._run_question()
        user_text = _user_prompt_text(self.prompt)
        if PERMISSION_TRIGGER in user_text and not _is_auto_title_prompt(
            self.prompt, mcp_url=self.mcp_url
        ):
            self.permission_decision = request_permission()
            if self.permission_decision == "interrupted":
                self.record(cancelled=True)
                return True
        slow_s = _parse_slow_turn_seconds(self.prompt, mcp_url=self.mcp_url)
        if slow_s is not None:
            if on_slow_start is not None:
                on_slow_start()
            if io.wait_slow_turn(slow_s, on_cancel):
                self.record(cancelled=True)
                return True
        return False

    def format_reply(self) -> str:
        user_text = _user_prompt_text(self.prompt).strip()
        first_line = user_text.splitlines()[0][:120] if user_text else "empty"
        reply = f"{self.prefix}: {first_line}"
        if self.question_answer:
            reply = f"{reply}\nQUESTION_ANSWER={self.question_answer}"
        if self.permission_decision:
            reply = f"{reply}\nPERMISSION_DECISION={self.permission_decision}"
        if self.mcp_calls:
            encoded = json.dumps(self.mcp_calls, ensure_ascii=False, separators=(",", ":"))
            reply = f"{reply}\nMCP_RESULTS={encoded}"
        return reply

    def record(self, *, reply: str = "", cancelled: bool = False) -> None:
        trace: dict[str, Any] = {
            "engine": self.engine,
            "argv": list(self.argv),
            "mcp_url": self.mcp_url,
            "prompt": self.prompt,
            "mcp_calls": self.mcp_calls,
        }
        trace["cancelled" if cancelled else "reply"] = True if cancelled else reply
        if self.question_answer:
            trace["question_answer"] = self.question_answer
        if self.permission_decision and self.permission_decision != "interrupted":
            trace["permission_decision"] = self.permission_decision
        _append_trace_log(trace)


def _load_claude_mcp(argv: Sequence[str]) -> tuple[str, str]:
    raw_path = _arg_value(argv, "--mcp-config")
    cfg = Path(raw_path) if raw_path else None
    try:
        doc = json.loads(cfg.read_text(encoding="utf-8")) if cfg and cfg.is_file() else {}
    except (OSError, ValueError):
        return "", ""
    srv = (doc.get("mcpServers") or {}).get(DASHBOARD_MCP_NAME) if isinstance(doc, dict) else None
    if not isinstance(srv, dict):
        return "", ""
    hdrs = srv.get("headers") if isinstance(srv.get("headers"), dict) else {}
    token = mcp_http.parse_bearer_header(str(hdrs.get("Authorization") or ""))
    return str(srv.get("url") or "").strip(), token


def _load_codex_mcp() -> tuple[str, str]:
    home = os.environ.get("CODEX_HOME", "").strip()
    cfg = Path(home) / "config.toml" if home else None
    try:
        doc = tomllib.loads(cfg.read_text(encoding="utf-8")) if cfg and cfg.is_file() else {}
    except (OSError, tomllib.TOMLDecodeError):
        return "", ""
    srv = (doc.get("mcp_servers") or {}).get(DASHBOARD_MCP_NAME)
    if not isinstance(srv, dict):
        return "", ""
    env_var = str(srv.get("bearer_token_env_var") or "").strip()
    return str(srv.get("url") or "").strip(), os.environ.get(env_var, "").strip() if env_var else ""


def _extract_acp_mcp(raw_servers: object) -> tuple[str, str]:
    items = raw_servers if isinstance(raw_servers, list) else ()
    for srv in items:
        if not isinstance(srv, dict) or srv.get("name") != DASHBOARD_MCP_NAME:
            continue
        hdrs = srv.get("headers")
        pairs = (
            [
                (str(h.get("name") or ""), str(h.get("value") or ""))
                for h in hdrs
                if isinstance(h, dict)
            ]
            if isinstance(hdrs, list)
            else [(str(k), str(v or "")) for k, v in hdrs.items()]
            if isinstance(hdrs, dict)
            else []
        )
        token = next(
            (mcp_http.parse_bearer_header(v) for k, v in pairs if k.lower() == "authorization"), ""
        )
        return str(srv.get("url") or "").strip(), token
    return "", ""


def _handle_claude_control_request(msg: Mapping[str, Any]) -> bool:
    req_id = msg.get("request_id")
    raw_req = msg.get("request")
    subtype = str(raw_req.get("subtype") or "") if isinstance(raw_req, dict) else ""
    if subtype == "initialize":
        resp_body: dict[str, Any] = {"capabilities": {}}
    elif subtype == "supported_models":
        resp_body = {
            "models": [
                {
                    "value": "claude-mock-1",
                    "displayName": "Claude Mock 1",
                    "contextWindow": 200000,
                    "supportedEfforts": ["low", "medium", "high"],
                }
            ]
        }
    else:
        return subtype == "interrupt"
    _emit_json(
        {
            "type": "control_response",
            "response": {"subtype": "success", "request_id": req_id, "response": resp_body},
        }
    )
    return False


def _claude_cancel(msg: Mapping[str, Any]) -> bool:
    return bool(msg.get("type") == "control_request" and _handle_claude_control_request(msg))


def _request_claude_permission(io: _TurnIO) -> str:
    _emit_json(
        {
            "type": "control_request",
            "request_id": "perm-1",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "Bash",
                "input": {"command": "echo e2e-permission-check"},
            },
        }
    )

    def _extract(msg: dict[str, Any]) -> str | None:
        raw_resp = msg.get("response") if msg.get("type") == "control_response" else None
        if not isinstance(raw_resp, dict) or raw_resp.get("request_id") != "perm-1":
            return None
        inner = raw_resp.get("response")
        return str((inner.get("behavior") if isinstance(inner, dict) else "deny") or "deny")

    return io.await_response(extract=_extract, on_other=_claude_cancel)


def _emit_claude_delta(sid: str, kind: str, field_name: str, text: str) -> None:
    delta = {"type": kind, field_name: text}
    event = {"type": "content_block_delta", "index": 0, "delta": delta}
    _emit_json({"type": "stream_event", "session_id": sid, "event": event})


def _run_claude(argv: Sequence[str]) -> int:
    mcp_url, bearer_token = _load_claude_mcp(argv)
    sid = _arg_value(argv, "--resume") or "claude-session-1"
    io = _TurnIO()
    while True:
        msg, eof = io.next_message()
        if eof or msg is None:
            return 0
        if msg.get("type") == "control_request":
            if _handle_claude_control_request(msg):
                return 0
            continue
        if msg.get("type") != "user":
            continue
        raw_msg = msg.get("message")
        prompt = _extract_text_content(raw_msg.get("content") if isinstance(raw_msg, dict) else "")
        ctx = _TurnCtx("claude", argv, mcp_url, bearer_token, prompt, "MOCK_CLAUDE_OK")
        if ctx.run_triggers(
            io,
            request_permission=lambda: _request_claude_permission(io),
            on_cancel=_claude_cancel,
            on_slow_start=lambda: _emit_claude_delta(
                sid, "thinking_delta", "thinking", "Working..."
            ),
        ):
            return 0
        full_text = ctx.format_reply()
        ctx.record(reply=full_text)
        _emit_claude_delta(sid, "text_delta", "text", full_text)
        usage = {"input_tokens": 120, "output_tokens": 45, "context_window": 200000}
        _emit_json(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": sid,
                "result": full_text,
                "usage": usage,
            }
        )


def _codex_on_interrupt(msg: dict[str, Any]) -> bool:
    if msg.get("method") == "turn/interrupt":
        _rpc_result(msg.get("id"), {})
        return True
    return False


def _request_codex_permission(io: _TurnIO, *, thread_id: str, turn_id: str) -> str:
    req_id = 9001
    _emit_json(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "toolName": "shell",
                "title": "Run shell command",
                "command": "echo e2e-permission-check",
            },
        }
    )

    def _extract(msg: dict[str, Any]) -> str | None:
        if msg.get("method") is not None or msg.get("id") != req_id:
            return None
        raw_res = msg.get("result")
        res = raw_res if isinstance(raw_res, dict) else {}
        ok = res.get("approved") is True or res.get("decision") == "accept"
        return "allow" if ok else "deny"

    return io.await_response(extract=_extract, on_other=_codex_on_interrupt)


_CODEX_MODELS = [
    {
        "id": "codex-mock-1",
        "displayName": "Codex Mock 1",
        "contextWindow": 128000,
        "supportedReasoningEfforts": ["low", "medium", "high"],
        "isDefault": True,
    }
]


def _codex_turn_done(thread_id: str, turn_id: str, status: str) -> None:
    turn = {"id": turn_id, "status": status}
    _rpc_notify(
        "turn/completed", {"threadId": thread_id, "turnId": turn_id, "status": status, "turn": turn}
    )


def _handle_codex_turn_start(
    argv: Sequence[str],
    req_id: object,
    params: Mapping[str, Any],
    state: dict[str, Any],
    io: _TurnIO,
) -> None:
    state["turn_counter"] = int(state["turn_counter"]) + 1
    thread_id = str(params.get("threadId") or state["thread_id"])
    turn_id = f"codex-turn-{state['turn_counter']}"
    _rpc_result(req_id, {"turn": {"id": turn_id, "status": "inProgress"}})
    mcp_url, bearer_token = _load_codex_mcp()
    prompt = _extract_text_content(params.get("input"))
    ctx = _TurnCtx("codex", argv, mcp_url, bearer_token, prompt, "MOCK_CODEX_OK")
    if ctx.run_triggers(
        io,
        request_permission=lambda: _request_codex_permission(
            io, thread_id=thread_id, turn_id=turn_id
        ),
        on_cancel=_codex_on_interrupt,
    ):
        _codex_turn_done(thread_id, turn_id, "interrupted")
        return
    full_text = ctx.format_reply()
    ctx.record(reply=full_text)
    _rpc_notify(
        "item/agentMessage/delta", {"threadId": thread_id, "turnId": turn_id, "delta": full_text}
    )
    last = {"inputTokens": 120, "outputTokens": 45, "totalTokens": 165}
    usage = {"last": last, "modelContextWindow": 128000}
    _rpc_notify(
        "thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": usage}
    )
    _codex_turn_done(thread_id, turn_id, "completed")


def _dispatch_codex(
    argv: Sequence[str], msg: Mapping[str, Any], state: dict[str, Any], io: _TurnIO
) -> None:
    method, req_id = str(msg.get("method") or ""), msg.get("id")
    params: Mapping[str, Any] = msg["params"] if isinstance(msg.get("params"), dict) else {}
    if method == "initialized":
        return
    static: dict[str, dict[str, Any]] = {
        "initialize": {"serverInfo": {"name": "codex-mock", "version": "1.0.0"}},
        "model/list": {"data": _CODEX_MODELS},
        "turn/interrupt": {},
    }
    if method in static:
        _rpc_result(req_id, static[method])
    elif method in {"thread/start", "thread/resume"}:
        default_tid = "codex-thread-1"
        state["thread_id"] = (
            default_tid if method == "thread/start" else str(params.get("threadId") or default_tid)
        )
        _rpc_result(req_id, {"thread": {"id": state["thread_id"]}})
    elif method == "turn/start":
        _handle_codex_turn_start(argv, req_id, params, state, io)
    elif method == "thread/compact/start":
        _rpc_result(req_id, {})
        _rpc_notify(
            "thread/compacted", {"threadId": str(params.get("threadId") or state["thread_id"])}
        )
    elif req_id is not None:
        _rpc_error(req_id, -32601, f"Unsupported mock Codex method: {method}")


def _run_codex(argv: Sequence[str]) -> int:
    state: dict[str, Any] = {"thread_id": "codex-thread-1", "turn_counter": 0}
    io = _TurnIO()
    while True:
        msg, eof = io.next_message()
        if eof or msg is None:
            return 0
        _dispatch_codex(argv, msg, state, io)


_ACP_MODELS = [{"value": "acp-mock-1", "name": "ACP Mock 1"}]
_ACP_CONFIG_OPTIONS = [
    {"id": "model", "name": "Model", "currentValue": "acp-mock-1", "options": _ACP_MODELS}
]


def _request_acp_permission(io: _TurnIO, *, session_id: str) -> str:
    req_id = 9001
    _emit_json(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {
                    "toolCallId": "tc-1",
                    "name": "shell_exec",
                    "title": "Run shell command",
                    "rawInput": {"command": "echo e2e-permission-check"},
                },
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

    return io.await_response(
        extract=_extract, on_other=lambda m: m.get("method") == "session/cancel"
    )


def _handle_acp_prompt(
    argv: Sequence[str],
    req_id: object,
    params: Mapping[str, Any],
    *,
    sessions_mcp: Mapping[str, tuple[str, str]],
    io: _TurnIO,
) -> None:
    sid = str(params.get("sessionId") or "")
    mcp_url, bearer_token = sessions_mcp.get(sid, ("", ""))
    ctx = _TurnCtx(
        "acp",
        argv,
        mcp_url,
        bearer_token,
        _extract_text_content(params.get("prompt")),
        "MOCK_ACP_OK",
    )
    if ctx.run_triggers(
        io,
        request_permission=lambda: _request_acp_permission(io, session_id=sid),
        on_cancel=lambda m: m.get("method") == "session/cancel",
    ):
        _rpc_result(req_id, {"stopReason": "cancelled"})
        return
    full_text = ctx.format_reply()
    ctx.record(reply=full_text)
    chunk = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": full_text}}
    _rpc_notify("session/update", {"sessionId": sid, "update": chunk})
    u = {
        "sessionUpdate": "usage_update",
        "used": 165,
        "size": 128000,
        "inputTokens": 120,
        "outputTokens": 45,
    }
    _rpc_notify("session/update", {"sessionId": sid, "update": u})
    _rpc_result(req_id, {"stopReason": "end_turn"})


def _run_acp(argv: Sequence[str]) -> int:
    sessions_mcp: dict[str, tuple[str, str]] = {}
    session_counter = 0
    io = _TurnIO()
    while True:
        msg, eof = io.next_message()
        if eof or msg is None:
            return 0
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
        elif method in {"session/new", "session/load"}:
            session_counter += method == "session/new"
            default_sid = f"acp-session-{session_counter}"
            sid = (
                default_sid
                if method == "session/new"
                else str(params.get("sessionId") or "acp-session-1")
            )
            sessions_mcp[sid] = _extract_acp_mcp(params.get("mcpServers"))
            _rpc_result(req_id, {"sessionId": sid, "configOptions": _ACP_CONFIG_OPTIONS})
        elif method == "session/set_config_option":
            _rpc_result(req_id, {})
        elif method == "session/prompt":
            _handle_acp_prompt(argv, req_id, params, sessions_mcp=sessions_mcp, io=io)
        elif req_id is not None:
            _rpc_error(req_id, -32601, f"Unsupported mock ACP method: {method}")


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
