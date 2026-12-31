"""Prompt trigger constants, context extractors, and MCP trigger helpers for mock_cli."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lab.mock_cli_agent import mcp_http
from lab.mock_cli_agent._perf_burst import run_perf_burst

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

TRACE_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
DASHBOARD_MCP_NAME = "nulz"
QUESTION_TRIGGER = "E2E_ASK_QUESTION"
QUESTION_MULTI_TRIGGER = "E2E_ASK_QUESTION_MULTI"
QUESTION_LONG_TRIGGER = "E2E_ASK_QUESTION_LONG"
PERMISSION_TRIGGER = "E2E_TOOL_PERMISSION"
CODEX_PERMISSION_TRIGGER = "E2E_CODEX_PERMISSION"
CAN_TX_DANGEROUS_TRIGGER = "E2E_CAN_TX_DANGEROUS"
READ_ATTACHMENT_TRIGGER = "E2E_READ_ATTACHMENT"
RECOVERABLE_THREAD_ERR_TRIGGER = "E2E_RECOVERABLE_THREAD_ERR"
WORK_STEPS_TRIGGER = "E2E_WORK_STEPS"
WIDE_TABLE_DEEPLINKS_TRIGGER = "E2E_WIDE_TABLE_DEEPLINKS"
NEAR_LIMIT_TRIGGER = "E2E_NEAR_LIMIT"
ERROR_TURN_TRIGGER = "E2E_ERROR_TURN"
ECHO_AGREEMENTS_TRIGGER = "E2E_ECHO_AGREEMENTS"
SLOW_TURN_TRIGGER = "E2E_SLOW_TURN"
GATE_FILE_TRIGGER = "E2E_GATE_FILE"
GATE_DIR_ENV = "NULZ_E2E_GATE_DIR"
GATE_TIMEOUT_ENV = "NULZ_E2E_GATE_TIMEOUT_S"
DEFAULT_GATE_TIMEOUT_S = 120.0
PARTIAL_TEXT_TRIGGER = "E2E_PARTIAL_TEXT"
QUESTION_SINGLE_RE = re.compile(r"\bE2E_ASK_QUESTION\b")
QUESTION_MULTI_RE = re.compile(r"\bE2E_ASK_QUESTION_MULTI\b")
QUESTION_LONG_RE = re.compile(r"\bE2E_ASK_QUESTION_LONG\b")
_SLOW_TURN_RE = re.compile(r"\bE2E_SLOW_TURN(?:=([0-9]+(?:\.[0-9]+)?))?\b")
_GATE_FILE_RE = re.compile(r'\bE2E_GATE_FILE=(?:"([^"]+)"|([^\s]+))')
_PARTIAL_TEXT_RE = re.compile(r"\bE2E_PARTIAL_TEXT=([^\s]+)")
_ATTACHMENT_ID_RE = re.compile(r"\batt[-_][A-Za-z0-9]+\b")
_AUTO_TITLE_MARKERS = (
    "Generate a concise 2-5 word",
    "Current session title:",
    "You produce short 2-5 word",
)
_Q_OPTS = (
    {"label": "Option Alpha", "description": "Conservative baseline"},
    {"label": "Option Beta", "description": "Balanced response"},
)
QUESTION_SPEC: dict[str, Any] = {
    "title": "E2E Question",
    "questions": [
        {"header": "choice", "question": "Select calibration strategy", "options": list(_Q_OPTS)}
    ],
}
MULTI_QUESTION_SPEC: dict[str, Any] = {
    "title": "E2E Multi Question",
    "questions": [
        {
            "header": "channels",
            "question": "Select channels to log",
            "multi_select": True,
            "allow_custom": True,
            "options": [
                {"label": "RPM", "description": "Engine speed"},
                {"label": "AFR", "description": "Air-fuel ratio"},
                {"label": "Boost", "description": "Manifold pressure"},
            ],
        }
    ],
}
LONG_QUESTION_SPEC: dict[str, Any] = {
    "title": "Long Wrapped Calibration Review",
    "questions": [
        {
            "header": "strategy",
            "question": (
                "Which closed-loop fueling, knock-retard recovery, and boost-target "
                "compensation strategy should be applied across high-load transitional "
                "cells when intake air temperatures exceed 45 C on 98 RON fuel?"
            ),
            "allow_custom": True,
            "options": [
                {
                    "label": "Conservative Safety Margin",
                    "description": (
                        "Retain richer open-loop fueling targets and pull 2.0 degrees of "
                        "advance above 1.2 bar manifold relative pressure whenever knock "
                        "correction drops below zero during consecutive pulls."
                    ),
                },
                {
                    "label": "Balanced Street Calibration",
                    "description": (
                        "Smooth primary ignition advance across mid-range load columns "
                        "while keeping closed-loop short-term fuel trims tightly bounded "
                        "within +/-3% under steady cruise and transient tip-in."
                    ),
                },
                {
                    "label": "Track Thermal Guard",
                    "description": (
                        "Add progressive coolant and intake-air temperature compensations "
                        "that taper wastegate duty cycle smoothly after sustained laps."
                    ),
                },
                {
                    "label": "Diagnostics Logging Only",
                    "description": (
                        "Leave all ROM calibration maps unchanged and capture another high-"
                        "resolution telemetry pass across all load and RPM breakpoints."
                    ),
                },
            ],
        }
    ],
}
WIDE_TABLE_DEEPLINKS_MD = (
    "WIDE_TABLE_DEEPLINKS_OK\n"
    "See [Primary Fuel Map](rom://fuel_main) and [14.82s](replay://14.82).\n\n"
    "| Channel | Min | Avg | Max | Unit | Source | Status | Note |\n"
    "| --- | ---: | ---: | ---: | --- | --- | --- | --- |\n"
    "| engine_rpm | 850 | 2400 | 6200 | RPM | OBD2 | OK | Steady cruise |\n"
    "| coolant_temp | 82 | 88 | 94 | C | OBD2 | OK | Normal band |\n"
)


def arg_value(argv: Sequence[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, token in enumerate(argv):
        if token == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if token.startswith(prefix):
            return token[len(prefix) :]
    return ""


def load_claude_mcp(argv: Sequence[str]) -> tuple[str, str]:
    raw_path = arg_value(argv, "--mcp-config")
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


def load_codex_mcp() -> tuple[str, str]:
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


def extract_acp_mcp(raw_servers: object) -> tuple[str, str]:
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


def workbench_context_text(prompt: str) -> str:
    start_tag = "<workbench_context>"
    end_tag = "</workbench_context>"
    start_idx = prompt.find(start_tag)
    end_idx = prompt.rfind(end_tag)
    if start_idx < 0 or end_idx < start_idx:
        return ""
    return prompt[start_idx + len(start_tag) : end_idx].strip()


def user_prompt_text(prompt: str) -> str:
    marker = "</workbench_context>"
    idx = prompt.rfind(marker)
    return prompt[idx + len(marker) :].strip() if idx >= 0 else prompt


def is_auto_title_prompt(prompt: str, *, mcp_url: str = "") -> bool:
    if mcp_url:
        return False
    stripped = prompt.lstrip()
    return any(stripped.startswith(marker) for marker in _AUTO_TITLE_MARKERS)


def parse_slow_turn_seconds(prompt: str, *, mcp_url: str = "") -> float | None:
    if is_auto_title_prompt(prompt, mcp_url=mcp_url):
        return None
    match = _SLOW_TURN_RE.search(user_prompt_text(prompt))
    if match is None:
        return None
    return max(0.1, min(10.0, float(match.group(1) or 2.5)))


def extract_attachment_id(prompt: str) -> str:
    user_match = _ATTACHMENT_ID_RE.search(user_prompt_text(prompt))
    if user_match is not None:
        return user_match.group(0)
    ctx_text = workbench_context_text(prompt)
    fallback_id = ""
    for line in ctx_text.splitlines():
        cleaned = line.strip()
        if not cleaned.startswith("- {"):
            continue
        try:
            obj = json.loads(cleaned[2:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            raw_id = obj.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                cleaned_id = str(raw_id).strip()
                if obj.get("asset_id"):
                    return cleaned_id
                if not fallback_id:
                    fallback_id = cleaned_id
    if fallback_id:
        return fallback_id
    ctx_match = _ATTACHMENT_ID_RE.search(ctx_text)
    return ctx_match.group(0) if ctx_match is not None else ""


def extract_agreements(prompt: str) -> list[str]:
    ctx_text = workbench_context_text(prompt)
    if not ctx_text:
        return []
    marker = "Active session agreements (survive compaction):"
    found: list[str] = []
    collecting = False
    for line in ctx_text.splitlines():
        stripped = line.strip()
        if not collecting:
            if stripped == marker:
                collecting = True
            continue
        if stripped.startswith("- ["):
            found.append(stripped)
        elif stripped:
            break
    return found


def recoverable_marker_path(engine: str, thread_id: str) -> Path:
    raw_log = os.environ.get(TRACE_LOG_ENV, "").strip()
    if raw_log:
        base_dir = Path(raw_log).resolve().parent
        scope = str(Path(raw_log).resolve())
    else:
        base_dir = Path(tempfile.gettempdir()) / "nulz-e2e-mock-cli-recoverable"
        scope = f"ppid:{os.getppid()}"
    base_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{scope}|{engine}|{thread_id}".encode()).hexdigest()[:16]
    return base_dir / f".recovered-{digest}.flag"


def parse_mcp_text_payload(resp: Mapping[str, Any]) -> str:
    content = resp.get("result", {}).get("content", [])
    text = (
        content[0].get("text")
        if isinstance(content, list) and content and isinstance(content[0], dict)
        else None
    )
    if isinstance(text, str) and text.strip():
        return str(text).strip()
    return json.dumps(resp, ensure_ascii=False, separators=(",", ":"))


def run_question_trigger(
    prompt: str,
    *,
    mcp_url: str,
    bearer_token: str,
    call_tool: Callable[..., tuple[dict[str, Any] | None, str]],
) -> str:
    user_text = user_prompt_text(prompt)
    is_long = QUESTION_LONG_RE.search(user_text) is not None
    is_multi = QUESTION_MULTI_RE.search(user_text) is not None
    is_single = QUESTION_SINGLE_RE.search(user_text) is not None
    if (
        not (is_long or is_multi or is_single)
        or is_auto_title_prompt(prompt, mcp_url=mcp_url)
        or not mcp_url
        or not bearer_token
    ):
        return ""
    spec = LONG_QUESTION_SPEC if is_long else (MULTI_QUESTION_SPEC if is_multi else QUESTION_SPEC)
    args = dict(spec)
    resp, err = call_tool("ask_user_question", args, timeout_s=60.0)
    if resp is None:
        return json.dumps({"error": err}, separators=(",", ":"))
    text = parse_mcp_text_payload(resp)
    if is_multi:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("cancelled") is True:
            return "QUESTION_CANCELLED"
    return text


def run_can_tx_dangerous_trigger(
    user_text: str,
    *,
    mcp_url: str,
    bearer_token: str,
    call_tool: Callable[..., tuple[dict[str, Any] | None, str]],
) -> str | None:
    if CAN_TX_DANGEROUS_TRIGGER not in user_text or not mcp_url or not bearer_token:
        return None
    args: dict[str, Any] = {
        "frames": [{"can_id": 0x7E0, "data_hex": "02 11 01", "is_extended_id": False}],
        "rationale": "E2E dangerous UDS ECU Reset confirmation test",
    }
    resp, err = call_tool("send_can_frames", args, timeout_s=60.0)
    outcome = (
        json.dumps({"error": err}, separators=(",", ":"))
        if resp is None
        else parse_mcp_text_payload(resp)
    )
    return f"CAN_TX_RESULT={outcome}"


def run_read_attachment_trigger(
    prompt: str,
    user_text: str,
    *,
    mcp_url: str,
    bearer_token: str,
    call_tool: Callable[..., tuple[dict[str, Any] | None, str]],
) -> str | None:
    if READ_ATTACHMENT_TRIGGER not in user_text or not mcp_url or not bearer_token:
        return None
    att_id = extract_attachment_id(prompt)
    if not att_id:
        return 'ATTACHMENT_READ={"error":"no attachment id found"}'
    resp, err = call_tool("read_chat_attachment", {"attachment_id": att_id})
    if resp is None:
        return f"ATTACHMENT_READ={json.dumps({'error': err}, separators=(',', ':'))}"
    raw_text = parse_mcp_text_payload(resp)
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        summary = {
            key: parsed[key]
            for key in ("attachment_id", "asset_id", "label", "total_chars", "content", "error")
            if key in parsed
        }
        encoded = (
            json.dumps(summary, ensure_ascii=False, separators=(",", ":")) if summary else raw_text
        )
        return f"ATTACHMENT_READ={encoded}"
    return f"ATTACHMENT_READ={raw_text}"


@dataclass
class TurnCtx:
    """Per-turn state for MCP directives, interactive triggers, replies, and trace logs."""

    engine: str
    argv: Sequence[str]
    mcp_url: str
    bearer_token: str
    prompt: str
    prefix: str
    record_fn: Callable[[Mapping[str, Any]], None]
    mcp_calls: list[dict[str, Any]] = field(init=False)
    question_answer: str = ""
    permission_decision: str = ""
    extra_lines: list[str] = field(default_factory=list)
    near_limit: bool = False
    error_message: str = ""
    recoverable_error: bool = False
    streamed_text: str = ""

    def __post_init__(self) -> None:
        self.mcp_calls = mcp_http.execute_mcp_directives(
            self.prompt, mcp_url=self.mcp_url, bearer_token=self.bearer_token
        )

    def _call_tool(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        timeout_s: float = 30.0,
    ) -> tuple[dict[str, Any] | None, str]:
        args = dict(arguments)
        try:
            resp = mcp_http.call_mcp_tool(
                self.mcp_url,
                self.bearer_token,
                tool,
                args,
                timeout_s=timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            self.mcp_calls.append({"tool": tool, "arguments": args, "ok": False, "error": str(exc)})
            return None, str(exc)
        ok = "error" not in resp and not bool(resp.get("result", {}).get("isError"))
        self.mcp_calls.append({"tool": tool, "arguments": args, "ok": ok, "response": resp})
        return resp, ""

    def _run_question(self) -> None:
        self.question_answer = run_question_trigger(
            self.prompt,
            mcp_url=self.mcp_url,
            bearer_token=self.bearer_token,
            call_tool=self._call_tool,
        )

    def _run_can_tx_dangerous(self, user_text: str) -> None:
        line = run_can_tx_dangerous_trigger(
            user_text,
            mcp_url=self.mcp_url,
            bearer_token=self.bearer_token,
            call_tool=self._call_tool,
        )
        if line is not None:
            self.extra_lines.append(line)

    def _run_read_attachment(self, user_text: str) -> None:
        line = run_read_attachment_trigger(
            self.prompt,
            user_text,
            mcp_url=self.mcp_url,
            bearer_token=self.bearer_token,
            call_tool=self._call_tool,
        )
        if line is not None:
            self.extra_lines.append(line)

    def _run_work_steps(
        self,
        user_text: str,
        on_thinking: Callable[[str], None] | None,
    ) -> None:
        if WORK_STEPS_TRIGGER not in user_text:
            return
        if on_thinking is not None:
            on_thinking("Analyzing workbench state and telemetry...")
        if self.mcp_url and self.bearer_token:
            self._call_tool("get_dashboard_state", {"section": "connection"})
            self._call_tool("read_chat_attachment", {"attachment_id": "att-e2e-missing"})
        self.extra_lines.append("WORK_STEPS_OK")

    def _run_recoverable_thread_err(
        self,
        user_text: str,
        *,
        is_resumed: bool,
        thread_id: str,
    ) -> bool:
        if RECOVERABLE_THREAD_ERR_TRIGGER not in user_text:
            return False
        if is_resumed and thread_id:
            marker = recoverable_marker_path(self.engine, thread_id)
            if not marker.exists():
                marker.write_text(f"{self.engine}:{thread_id}\n", encoding="utf-8")
                prefix = "thread not found" if self.engine == "codex" else "session not found"
                self.error_message = f"{prefix}: {thread_id}"
                self.recoverable_error = True
                return True
        self.extra_lines.append("RECOVERED_THREAD_OK")
        return False

    def _run_static_triggers(self, user_text: str) -> None:
        if WIDE_TABLE_DEEPLINKS_TRIGGER in user_text:
            self.extra_lines.append(WIDE_TABLE_DEEPLINKS_MD)
        if NEAR_LIMIT_TRIGGER in user_text:
            self.near_limit = True
            self.extra_lines.append("NEAR_LIMIT_OK")
        if ECHO_AGREEMENTS_TRIGGER in user_text:
            agreements = extract_agreements(self.prompt)
            self.extra_lines.append(f"AGREEMENTS_FOUND={len(agreements)}")
            self.extra_lines.extend(agreements)

    def _run_permission_trigger(
        self,
        user_text: str,
        request_permission: Callable[[], str],
    ) -> bool:
        want_codex_perm = CODEX_PERMISSION_TRIGGER in user_text and self.engine == "codex"
        if PERMISSION_TRIGGER not in user_text and not want_codex_perm:
            return False
        self.permission_decision = request_permission()
        if self.permission_decision == "interrupted":
            self.record(cancelled=True)
            return True
        if want_codex_perm:
            self.extra_lines.append(
                "CODEX_APPROVED" if self.permission_decision == "allow" else "CODEX_DENIED"
            )
        return False

    @staticmethod
    def _resolve_gate_path(raw: str) -> Path:
        candidate = Path(raw)
        if not candidate.is_absolute():
            gate_dir = os.environ.get(GATE_DIR_ENV, "").strip()
            if gate_dir:
                return Path(gate_dir) / candidate
        return candidate

    @staticmethod
    def _parse_gate_timeout_s() -> float:
        raw = os.environ.get(GATE_TIMEOUT_ENV, "").strip()
        if not raw:
            return DEFAULT_GATE_TIMEOUT_S
        try:
            val = float(raw)
        except ValueError:
            return DEFAULT_GATE_TIMEOUT_S
        return val if val > 0.0 else DEFAULT_GATE_TIMEOUT_S

    def _run_gate_file_trigger(
        self,
        user_text: str,
        io: Any,  # noqa: ANN401
        *,
        on_cancel: Callable[[dict[str, Any]], bool],
        on_thinking: Callable[[str], None] | None,
        on_text: Callable[[str], None] | None,
    ) -> bool:
        gate_match = _GATE_FILE_RE.search(user_text)
        if gate_match is None:
            return False
        raw_gate = gate_match.group(1) if gate_match.group(1) is not None else gate_match.group(2)
        gate_path = self._resolve_gate_path(raw_gate)
        if on_thinking is not None:
            on_thinking(f"Waiting on gate {gate_path.name}...")
        partial_match = _PARTIAL_TEXT_RE.search(user_text)
        if partial_match is not None and on_text is not None:
            on_text(f"{partial_match.group(1)}\n")
        deadline = time.monotonic() + self._parse_gate_timeout_s()
        while not gate_path.exists() and time.monotonic() < deadline:
            if io.wait_slow_turn(0.05, on_cancel):
                self.record(cancelled=True)
                return True
        if not gate_path.exists():
            self.error_message = f"E2E_GATE_FILE timed out waiting for {gate_path}"
            self.recoverable_error = False
            self.record(error=self.error_message)
            return False
        self.extra_lines.append("GATE_RELEASED")
        return False

    def _run_early_exit_triggers(
        self,
        user_text: str,
        *,
        is_resumed: bool,
        thread_id: str,
        on_thinking: Callable[[str], None] | None,
        on_text: Callable[[str], None] | None,
    ) -> bool:
        if ERROR_TURN_TRIGGER in user_text:
            self.error_message = "E2E_ERROR_TURN: simulated non-recoverable engine failure"
            self.recoverable_error = False
            self.record(error=self.error_message)
            return True
        if self._run_recoverable_thread_err(user_text, is_resumed=is_resumed, thread_id=thread_id):
            self.record(error=self.error_message)
            return True
        burst_text = run_perf_burst(
            user_text,
            mcp_url=self.mcp_url,
            bearer_token=self.bearer_token,
            call_tool=self._call_tool,
            on_thinking=on_thinking,
            on_text=on_text,
        )
        if burst_text is not None:
            self.streamed_text = burst_text
            return True
        return False

    def run_triggers(  # noqa: PLR0913
        self,
        io: Any,  # noqa: ANN401
        *,
        request_permission: Callable[[], str],
        on_cancel: Callable[[dict[str, Any]], bool],
        on_slow_start: Callable[[], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        on_text: Callable[[str], None] | None = None,
        is_resumed: bool = False,
        thread_id: str = "",
    ) -> bool:
        """Execute prompt triggers; return True when the turn was cancelled/interrupted."""
        if is_auto_title_prompt(self.prompt, mcp_url=self.mcp_url):
            return False
        user_text = user_prompt_text(self.prompt)
        if self._run_early_exit_triggers(
            user_text,
            is_resumed=is_resumed,
            thread_id=thread_id,
            on_thinking=on_thinking,
            on_text=on_text,
        ):
            return False
        self._run_work_steps(user_text, on_thinking)
        self._run_question()
        self._run_can_tx_dangerous(user_text)
        self._run_read_attachment(user_text)
        if self._run_permission_trigger(user_text, request_permission):
            return True
        if self._run_gate_file_trigger(
            user_text,
            io,
            on_cancel=on_cancel,
            on_thinking=on_thinking,
            on_text=on_text,
        ):
            return True
        if not self.error_message:
            self._run_static_triggers(user_text)
            slow_s = parse_slow_turn_seconds(self.prompt, mcp_url=self.mcp_url)
            if slow_s is not None:
                if on_slow_start is not None:
                    on_slow_start()
                if io.wait_slow_turn(slow_s, on_cancel):
                    self.record(cancelled=True)
                    return True
        return False

    def format_reply(self) -> str:
        user_text = user_prompt_text(self.prompt).strip()
        first_line = user_text.splitlines()[0][:120] if user_text else "empty"
        reply = f"{self.prefix}: {first_line}"
        if self.question_answer:
            reply = f"{reply}\nQUESTION_ANSWER={self.question_answer}"
        if self.permission_decision:
            reply = f"{reply}\nPERMISSION_DECISION={self.permission_decision}"
        for line in self.extra_lines:
            reply = f"{reply}\n{line}"
        if self.mcp_calls:
            encoded = json.dumps(self.mcp_calls, ensure_ascii=False, separators=(",", ":"))
            reply = f"{reply}\nMCP_RESULTS={encoded}"
        return reply

    def finish_reply(self, on_text: Callable[[str], None]) -> str:
        """Record the turn reply and emit text delta unless already streamed."""
        if self.streamed_text:
            self.record(reply=self.streamed_text)
            return self.streamed_text
        full_text = self.format_reply()
        self.record(reply=full_text)
        on_text(full_text)
        return full_text

    def record(self, *, reply: str = "", cancelled: bool = False, error: str = "") -> None:
        trace: dict[str, Any] = {
            "engine": self.engine,
            "pid": os.getpid(),
            "argv": list(self.argv),
            "mcp_url": self.mcp_url,
            "prompt": self.prompt,
            "mcp_calls": self.mcp_calls,
        }
        if error:
            trace["error"] = error
        elif cancelled:
            trace["cancelled"] = True
        else:
            trace["reply"] = reply
        if self.question_answer:
            trace["question_answer"] = self.question_answer
        if self.permission_decision and self.permission_decision != "interrupted":
            trace["permission_decision"] = self.permission_decision
        self.record_fn(trace)
