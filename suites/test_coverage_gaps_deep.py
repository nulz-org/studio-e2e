"""Deep E2E regression tests covering Cursor ACP store.db, PostHog analytics, and notifications.

Covers:
1. Cursor ACP ``store.db`` context usage reader (protobuf blobs + WAL JSON messages).
2. PostHog analytics capture, PII/path/VIN scrubbing, crash.log pickup, and Advanced opt-out.
3. DesktopNotifier live dispatch and headless guard paths.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import os
import shlex
import shutil
import socketserver
import sqlite3
import struct
import subprocess
import sys
import textwrap
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    SLOW_TURN_TRIGGER,
    create_mock_cli_wrapper,
    ensure_win32_launcher_exe,
    format_launch_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_ANALYTICS_UNSET_ENV: tuple[str, ...] = ("CI", "PYTEST_CURRENT_TEST", "DO_NOT_TRACK")


# ---------------------------------------------------------------------------
# Shared E2E helpers
# ---------------------------------------------------------------------------


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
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


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _dock_visible(state: dict[str, Any], dock_id: str) -> bool:
    docks = state.get("dock_states")
    return bool(
        isinstance(docks, dict)
        and isinstance(docks.get(dock_id), dict)
        and docks[dock_id].get("visible")
    )


def _toggle_agent_chat_dock(session: StudioSession, *, want_visible: bool) -> None:
    client = session.client
    if want_visible:
        state = client.wait_for_state(
            lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
            timeout=15.0,
            description="agent plugin and MCP server ready",
        )
    else:
        state = client.get_state()
    if _dock_visible(state, "agent_chat") != want_visible:
        if int(client.query({"ui_id": "agent.btn.toggle"}, limit=1).get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: _dock_visible(s, "agent_chat") == want_visible,
            timeout=10.0,
            description=f"agent_chat dock visible={want_visible}",
        )
    if want_visible:
        client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
        client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(session: StudioSession) -> bool:
    props = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"}).get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _wrap_python_script_as_cli(dest_dir: Path, *, name: str, script_path: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        wrapper = dest_dir / f"{name}.exe"
        shutil.copy2(ensure_win32_launcher_exe(), wrapper)
        (dest_dir / f"{name}.launch").write_bytes(
            format_launch_file(sys.executable, script_path).encode("utf-8")
        )
        return wrapper
    wrapper = dest_dir / name
    body = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script_path))} "$@"\n'
    wrapper.write_bytes(body.encode("utf-8"))
    wrapper.chmod(0o755)
    return wrapper


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


# ---------------------------------------------------------------------------
# 1. Cursor store.db context usage (protobuf blobs + WAL JSON messages)
# ---------------------------------------------------------------------------


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    rem = int(value)
    while True:
        chunk = rem & 0x7F
        rem >>= 7
        out.append(chunk | 0x80 if rem else chunk)
        if not rem:
            return bytes(out)


def _seed_cursor_proto_store_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    inner = b"".join(
        _encode_varint((fn << 3) | 0) + _encode_varint(val)
        for fn, val in ((1, 24_000), (2, 6_000), (3, 10_000), (4, 200_000))
    )
    outer = (
        _encode_varint((9 << 3) | 1)
        + struct.pack("<Q", 1_767_225_600)
        + _encode_varint((10 << 3) | 5)
        + struct.pack("<I", 42)
        + _encode_varint((2 << 3) | 2)
        + _encode_varint(len(inner))
        + inner
    )
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO blobs (id, data) VALUES (?, ?)", ("b-empty", b""))
        conn.execute("INSERT INTO blobs (id, data) VALUES (?, ?)", ("b-usage", outer))
        conn.commit()
    finally:
        conn.close()


def _seed_cursor_wal_json_store_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "role": "assistant",
            "token_details": {
                "inputTokens": 55_000,
                "outputTokens": 5_000,
                "cachedTokens": 4_000,
                "contextWindow": 128_000,
            },
        }
    )
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, payload TEXT)")
        writer.execute("INSERT INTO messages (payload) VALUES (?)", ("not-json-row",))
        writer.execute("INSERT INTO messages (payload) VALUES (?)", (payload,))
        writer.commit()
        reader = sqlite3.connect(str(db_path), isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM messages").fetchall()
    finally:
        writer.close()
    return reader


def _create_cursor_no_usage_acp_cli(dest_dir: Path, *, session_ids: tuple[str, ...]) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    counter_path = dest_dir / "session_counter.txt"
    script_path = dest_dir / "cursor_acp_no_usage.py"
    script_path.write_text(
        textwrap.dedent(
            f"""\
            import json, pathlib, sys
            SIDS, COUNTER, auto_idx = {list(session_ids)!r}, pathlib.Path({str(counter_path)!r}), 0

            def next_user_sid():
                idx = int(COUNTER.read_text("utf-8").strip()) if COUNTER.is_file() else 0
                COUNTER.write_text(str(idx + 1), "utf-8")
                return SIDS[min(idx, len(SIDS) - 1)]

            def send(obj):
                sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
                sys.stdout.flush()

            for raw in sys.stdin:
                if not raw.strip():
                    continue
                msg = json.loads(raw)
                m, rid = str(msg.get("method") or ""), msg.get("id")
                p = msg.get("params") if isinstance(msg.get("params"), dict) else {{}}
                if m == "session/cancel":
                    continue
                if m == "initialize":
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1,
                        "agentInfo": {{"name": "cursor-no-usage", "version": "1.0"}}}}}})
                elif m == "cursor/list_available_models":
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"models": [
                        {{"id": "cursor-mock-1", "displayName": "Cursor Mock 1",
                          "contextWindow": 200000}}]}}}})
                elif m == "session/new":
                    mcps = p.get("mcpServers")
                    sid = next_user_sid() if (isinstance(mcps, list) and mcps) else f"auto-{{(auto_idx := auto_idx + 1)}}"
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"sessionId": sid,
                        "configOptions": [{{"id": "model", "name": "Model", "currentValue": "cursor-mock-1",
                            "options": [{{"value": "cursor-mock-1", "name": "Cursor Mock 1"}}]}}]}}}})
                elif m == "session/load":
                    send({{"jsonrpc": "2.0", "id": rid,
                           "result": {{"sessionId": str(p.get("sessionId") or SIDS[0])}}}})
                elif m == "session/set_config_option":
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
                elif m == "session/prompt":
                    sid = str(p.get("sessionId") or "")
                    txt = "Cursor Store Test" if sid.startswith("auto-") else f"OK {{sid}}"
                    send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
                        "sessionId": sid, "update": {{"sessionUpdate": "agent_message_chunk",
                        "content": {{"type": "text", "text": txt}}}}}}}})
                    send({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
                elif rid is not None:
                    send({{"jsonrpc": "2.0", "id": rid,
                           "error": {{"code": -32601, "message": f"Unsupported: {{m}}"}}}})
            """  # noqa: E501
        ),
        encoding="utf-8",
    )
    return _wrap_python_script_as_cli(
        dest_dir, name="mock-cursor-store-db", script_path=script_path
    )


def test_cursor_agent_store_db_protobuf_and_wal_json_context_usage(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Exercise Cursor ACP fallback context usage from protobuf and WAL JSON store.db."""
    sid_proto, sid_wal = "cursor-proto-sid-1", "cursor-wal-json-sid-2"
    case_dir = tmp_path / "cursor_store_case"
    home_dir = case_dir / "home"
    _seed_cursor_proto_store_db(home_dir / ".cursor" / "chats" / sid_proto / "store.db")
    wal_reader = _seed_cursor_wal_json_store_db(
        home_dir / ".cursor" / "agent" / "ws_hash_e2e" / sid_wal / "store.db"
    )
    try:
        cursor_bin = _create_cursor_no_usage_acp_cli(
            tmp_path / "cursor_bin",
            session_ids=(sid_proto, sid_wal),
        )
        session = studio_launcher(
            case_dir=case_dir,
            demo=True,
            no_auto_connect=True,
            settings_overrides={
                "agent": {
                    "engine": "cursor",
                    "mcp_auto_start": True,
                    "mcp_port": 0,
                    "cli_tool_policy": "allow_all",
                    "desktop_notifications": False,
                    "cli_paths": {"cursor": str(cursor_bin)},
                }
            },
        )
        client = session.client
        _toggle_agent_chat_dock(session, want_visible=True)

        def _ctx_label() -> str:
            return str(
                client.get_widget_info({"ui_id": "dock.agent_chat.context_label"}).get("text", "")
            )

        # Case A: Protobuf token_details in ~/.cursor/chats/<sid>/store.db (blobs).
        client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "Check protobuf store.db")
        client.click({"ui_id": "dock.agent_chat.send_btn"})
        _wait_until(
            lambda: _is_chat_idle(session) and "40.0k / 200k (20%)" in _ctx_label(),
            timeout=20.0,
            description="context_label showing 40.0k / 200k (20%) from protobuf store.db",
        )

        # Case B: WAL-mode JSON token_details in ~/.cursor/agent/<hash>/<sid>/store.db.
        client.click({"ui_id": "dock.agent_chat.new_session_btn"})
        _wait_until(lambda: "Context: --" in _ctx_label(), timeout=10.0, description="label reset")
        client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "Check WAL JSON store.db")
        client.click({"ui_id": "dock.agent_chat.send_btn"})
        _wait_until(
            lambda: _is_chat_idle(session) and "64.0k / 128k (50%)" in _ctx_label(),
            timeout=20.0,
            description="context_label showing 64.0k / 128k (50%) from WAL JSON store.db",
        )

        def _read_cursor_store_usages() -> dict[int, dict[str, Any]]:
            found: dict[int, dict[str, Any]] = {}
            sessions_dir = session.config_dir / "agent_sessions"
            if not sessions_dir.is_dir():
                return found
            for meta_file in sessions_dir.rglob("session.json"):
                with contextlib.suppress(OSError, ValueError):
                    doc = json.loads(meta_file.read_text(encoding="utf-8"))
                    cu = doc.get("context_usage") if isinstance(doc, dict) else None
                    if isinstance(cu, dict) and cu.get("source") == "cursor_store_db":
                        found[int(cu.get("used_tokens", 0))] = cu
            return found

        usages: dict[int, dict[str, Any]] = {}

        def _both_usages_persisted() -> bool:
            nonlocal usages
            usages = _read_cursor_store_usages()
            return {40_000, 64_000} <= usages.keys()

        _wait_until(
            _both_usages_persisted,
            timeout=10.0,
            description="persisted cursor_store_db context_usage in agent_sessions/*/session.json",
        )

        assert usages[40_000]["input_tokens"] == 24_000
        assert usages[40_000]["output_tokens"] == 6_000
        assert usages[40_000]["cached_tokens"] == 10_000
        assert usages[40_000]["window_tokens"] == 200_000
        assert usages[64_000]["input_tokens"] == 55_000
        assert usages[64_000]["output_tokens"] == 5_000
        assert usages[64_000]["cached_tokens"] == 4_000
        assert usages[64_000]["window_tokens"] == 128_000
    finally:
        with contextlib.suppress(sqlite3.Error):
            wal_reader.close()


# ---------------------------------------------------------------------------
# 2. PostHog Analytics capture server, scrubbing, crash.log, and Advanced opt-out
# ---------------------------------------------------------------------------


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[0], self.server_address[1]
        self.server_name, self.server_port = str(host), int(port)


class _PostHogCaptureServer:
    """Local HTTP capture sink decoding plain or gzip PostHog batch/capture requests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        sink = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                enc = (self.headers.get("Content-Encoding") or "").strip().lower()
                is_gz = enc == "gzip" or raw.startswith(b"\x1f\x8b")
                decoded = gzip.decompress(raw) if is_gz else raw
                payload = json.loads(decoded.decode("utf-8")) if decoded.strip() else {}
                batch: list[dict[str, Any]] = []
                if isinstance(payload, dict) and isinstance(payload.get("batch"), list):
                    batch = [item for item in payload["batch"] if isinstance(item, dict)]
                elif isinstance(payload, dict) and payload.get("event"):
                    batch = [payload]
                elif isinstance(payload, list):
                    batch = [item for item in payload if isinstance(item, dict)]
                with sink.lock:
                    sink.events.extend(batch)
                resp_obj = {
                    "status": 1,
                    "results": {
                        ev["uuid"]: {"result": "ok"}
                        for ev in batch
                        if isinstance(ev.get("uuid"), str) and ev["uuid"]
                    },
                }
                body = json.dumps(resp_obj, separators=(",", ":")).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = _LoopbackHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[0], self._httpd.server_address[1]
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)

    def snapshot_events(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.events)


def _trigger_ecu_tools_ltv_action(session: StudioSession) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
    client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)
    client.select_combo(
        {"ui_id": "dialog.ecu_tools.session"},
        text="Live / Replay Telemetry Model (read-only LTV)",
    )
    client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Learning Table Values")
    client.click({"ui_id": "dialog.ecu_tools.ltv_btn"})

    def _ltv_finished() -> bool:
        status = str(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
        ).lower()
        btn_enabled = bool(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.ltv_btn"}).get("enabled", False)
        )
        return btn_enabled and not status.startswith(("ready", "reading"))

    _wait_until(
        _ltv_finished,
        timeout=10.0,
        description="EcuToolsDialog read-only LTV refresh completed",
    )
    client.dialog_action("reject", locator={"ui_id": "dialog.ecu_tools"})
    client.wait_for_dialog_closed(ui_id="dialog.ecu_tools")


def _clone_persisted_settings(persisted: dict[str, Any], case_dir: Path) -> dict[str, Any]:
    cloned = json.loads(json.dumps(persisted))
    cloned["logs_dir"] = str(case_dir / "logs")
    if isinstance(cloned.get("agent"), dict):
        cloned["agent"]["mcp_port"] = 0
    return cloned


def test_posthog_analytics_capture_scrubbing_crash_log_and_advanced_opt_out(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify PostHog telemetry, path/VIN scrubbing, crash.log pickup, and Advanced opt-out."""
    capture = _PostHogCaptureServer()
    capture.start()
    try:
        telemetry_env = {
            "NULZ_TELEMETRY": "1",
            "NULZ_TELEMETRY_HOST": capture.url,
            "NULZ_TELEMETRY_PUBLIC_API_KEY": "phc_e2e_test_key",
        }
        fake_vin = "JF1VA2S60G9812345"

        def _launch_analytics(
            case_dir: Path,
            persisted: dict[str, Any] | None = None,
        ) -> StudioSession:
            kwargs: dict[str, Any] = {
                "case_dir": case_dir,
                "demo": True,
                "no_auto_connect": True,
                "unset_env": _ANALYTICS_UNSET_ENV,
                "extra_env": telemetry_env,
            }
            if persisted is not None:
                kwargs["settings_overrides"] = _clone_persisted_settings(persisted, case_dir)
            return studio_launcher(**kwargs)

        # Phase 1: Enabled telemetry + seeded crash.log with local paths and VIN.
        case1_dir = tmp_path / "analytics_case_1"
        case1_dir.mkdir(parents=True, exist_ok=True)
        crash_log_1 = case1_dir / "crash.log"
        leaked_home = str(case1_dir / "home" / "private_tunes" / "stage2.bin")
        crash_log_1.write_text(
            f'Fatal Python error: Segmentation fault\nFile "{leaked_home}", line 42 in load_rom\n'
            f"POSIX path /Users/secret_driver/tunes/my_rom.bin for VIN {fake_vin}\n"
            r"Win path C:\Users\SecretTuner\Documents\secret_cal.bin"
            "\n",
            encoding="utf-8",
        )
        session1 = _launch_analytics(case1_dir)
        try:
            _trigger_ecu_tools_ltv_action(session1)
            session1.client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            session1.client.wait_for_dialog(ui_id="dialog.settings", modal=False)
            session1.client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
            session1.client.click({"ui_id": "dialog.settings.fps_check"})
            session1.client.click({"ui_id": "dialog.settings.apply_btn"})
            session1.client.wait_for_dialog_closed(ui_id="dialog.settings")
        finally:
            _dismiss_active_modal_if_any(session1)
        assert session1.stop(graceful=True, force=True) == 0

        wanted = {"$exception", "app_started", "ecu_tools_action", "settings_changed", "app_closed"}
        _wait_until(
            lambda: wanted <= {str(ev.get("event") or "") for ev in capture.snapshot_events()},
            timeout=10.0,
            description="all Phase 1 PostHog events received",
        )
        phase1_events = capture.snapshot_events()
        assert not crash_log_1.exists()

        ecu_tools_events = [ev for ev in phase1_events if ev.get("event") == "ecu_tools_action"]
        assert any(
            isinstance(ev.get("properties"), dict)
            and ev["properties"].get("action") == "read_ltv"
            and ev["properties"].get("outcome") == "ok"
            for ev in ecu_tools_events
        ), f"Expected read-only LTV ecu_tools_action outcome='ok', got {ecu_tools_events!r}"

        exc_props = next(ev for ev in phase1_events if ev.get("event") == "$exception").get(
            "properties", {}
        )
        assert exc_props.get("source") == "faulthandler" and exc_props.get("handled") is False
        native_tb = str(exc_props.get("native_traceback") or "")
        assert "<path>" in native_tb and "<vin>" in native_tb
        assert any(
            isinstance(item, dict) and item.get("type") == "FatalNativeCrashError"
            for item in exc_props.get("$exception_list", [])
        )

        forbidden_paths = (session1.home_dir, case1_dir)
        forbidden = tuple(
            dict.fromkeys(
                [
                    *[
                        variant
                        for path in forbidden_paths
                        for raw in (str(path),)
                        for variant in (raw, json.dumps(raw)[1:-1], path.as_posix())
                        if variant
                    ],
                    "secret_driver",
                    "SecretTuner",
                    fake_vin,
                    "private_tunes",
                ]
            )
        )
        for ev in phase1_events:
            props = ev.get("properties")
            assert isinstance(props, dict)
            assert props.get("$geoip_disable") is True
            opts = ev.get("options")
            if isinstance(opts, dict):
                assert opts.get("process_person_profile") is False
            else:
                assert props.get("$process_person_profile") is not True
            serialized = json.dumps(ev, ensure_ascii=False)
            for token in forbidden:
                assert token not in serialized, f"Leaked {token!r} in {ev.get('event')!r}"

        persisted1 = json.loads(session1.settings_path.read_text(encoding="utf-8"))
        assert persisted1.get("telemetry_enabled") is True
        assert str(persisted1.get("telemetry_id") or "").strip() != ""
        phase1_count = len(capture.snapshot_events())

        # Phase 2: Opt out via Settings -> Advanced and verify no post-opt-out events arrive.
        session2 = _launch_analytics(tmp_path / "analytics_case_2", persisted1)
        try:
            c2 = session2.client
            c2.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            c2.wait_for_dialog(ui_id="dialog.settings", modal=False)
            c2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Advanced")
            chk = {"ui_id": "dialog.settings.telemetry_check"}
            assert c2.get_widget_info(chk).get("checked") is True
            c2.click(chk)
            assert c2.get_widget_info(chk).get("checked") is False
            c2.click({"ui_id": "dialog.settings.apply_btn"})
            c2.wait_for_dialog_closed(ui_id="dialog.settings")

            persisted2 = json.loads(session2.settings_path.read_text(encoding="utf-8"))
            assert persisted2.get("telemetry_enabled") is False
            _trigger_ecu_tools_ltv_action(session2)
        finally:
            _dismiss_active_modal_if_any(session2)
        assert session2.stop(graceful=True, force=True) == 0

        phase2_events = capture.snapshot_events()[phase1_count:]
        forbidden_post_optout = {"ecu_tools_action", "app_closed", "$exception", "settings_changed"}
        leaked_phase2 = [
            ev.get("event") for ev in phase2_events if ev.get("event") in forbidden_post_optout
        ]
        assert not leaked_phase2, f"Unexpected post-opt-out events in Phase 2: {leaked_phase2!r}"
        phase2_end_count = len(capture.snapshot_events())

        # Phase 3: Relaunch with persisted opt-out + seeded crash.log -> zero events sent.
        case3_dir = tmp_path / "analytics_case_3"
        case3_dir.mkdir(parents=True, exist_ok=True)
        (case3_dir / "crash.log").write_text("Fatal Python error: Segfault\n", encoding="utf-8")
        session3 = _launch_analytics(case3_dir, persisted2)
        try:
            _trigger_ecu_tools_ltv_action(session3)
        finally:
            _dismiss_active_modal_if_any(session3)
        assert session3.stop(graceful=True, force=True) == 0
        phase3_events = capture.snapshot_events()[phase2_end_count:]
        assert not phase3_events, f"Unexpected events after opted-out restart: {phase3_events!r}"
    finally:
        capture.stop()


# ---------------------------------------------------------------------------
# 3. DesktopNotifier
# ---------------------------------------------------------------------------


def test_desktop_notifications_live_dispatch_and_headless_guards(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Exercise DesktopNotifier in live app (notifications enabled) and guard/tray paths."""
    cli_log = tmp_path / "notif_cli.jsonl"
    mock_bin = create_mock_cli_wrapper(tmp_path / "notif_bin", name="mock-cli-notif")

    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        extra_env={_CLI_LOG_ENV: str(cli_log)},
        settings_overrides={
            "agent": {
                "engine": "claude",
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": True,
                "cli_paths": {"claude": str(mock_bin)},
            }
        },
    )
    client = session.client
    try:
        _toggle_agent_chat_dock(session, want_visible=True)
        client.set_text(
            {"ui_id": "dock.agent_chat.prompt_edit"},
            f"{SLOW_TURN_TRIGGER}=0.6 Desktop notification dispatch check",
        )
        client.click({"ui_id": "dock.agent_chat.send_btn"})
        _toggle_agent_chat_dock(session, want_visible=False)
        client.clear_focus()

        _wait_until(
            lambda: (
                cli_log.is_file()
                and "Desktop notification dispatch check" in cli_log.read_text(encoding="utf-8")
            ),
            timeout=15.0,
            description="mock CLI completed turn while chat dock hidden",
        )
        _toggle_agent_chat_dock(session, want_visible=True)
        _wait_until(
            lambda: _is_chat_idle(session),
            timeout=10.0,
            description="chat idle after desktop notification dispatch",
        )
    finally:
        _dismiss_active_modal_if_any(session)

    assert session.stop(graceful=True, force=True) == 0
    assert "Traceback" not in session.stderr_path.read_text(encoding="utf-8", errors="replace")

    if studio_bin is not None:
        return

    script = textwrap.dedent(
        """\
        import json, os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication, QMainWindow, QSystemTrayIcon
        from nulz.qt_ui import notifications as nm

        _app, win = QApplication.instance() or QApplication([]), QMainWindow()
        n, sent, clicked = nm.DesktopNotifier(win), [], []

        class _FakeTray:
            hidden = deleted = False
            def showMessage(self, t, b, i, ms): sent.append((t, b, i is not None, ms))
            def hide(self): self.hidden = True
            def deleteLater(self): self.deleted = True

        out = {
            "headless": nm._is_headless(), "sup_headless": n.notify("T", "B", enabled=True),
            "sup_disabled": n.notify("T", "B", enabled=False),
            "should_uncond": n.should_notify(only_when_inactive=False, is_surface_visible=True),
            "should_hidden": n.should_notify(only_when_inactive=True, is_surface_visible=False),
            "icon_ok": not n._app_icon().isNull(),
        }
        tray, orig = _FakeTray(), nm._is_headless
        nm._is_headless, n._tray = (lambda: False), tray
        try:
            out["dispatched"] = n.notify(
                "  " + ("T" * 140), "line1\\n   line2\\t" + ("B" * 260),
                enabled=True, only_when_inactive=False, on_click=lambda: clicked.append("ok"),
            )
            n._on_message_clicked()
            n._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
            n.shutdown()
        finally:
            nm._is_headless = orig
            win.close()

        out.update({
            "tlen": len(sent[0][0]) if sent else 0, "blen": len(sent[0][1]) if sent else 0,
            "bnl": ("\\n" in sent[0][1]) if sent else True,
            "clicked": clicked, "hidden": tray.hidden, "deleted": tray.deleted,
        })
        print(json.dumps(out))
        """
    )
    res = _run_studio_python_json(studio_dir, studio_python, script)
    assert res["headless"] is True and res["sup_headless"] is False and res["sup_disabled"] is False
    assert res["should_uncond"] is True and res["should_hidden"] is True and res["icon_ok"] is True
    assert res["dispatched"] is True and res["tlen"] == 100 and res["blen"] == 220
    assert res["bnl"] is False and res["clicked"] == ["ok"]
    assert res["hidden"] is True and res["deleted"] is True
