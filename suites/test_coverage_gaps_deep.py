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
import re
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
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import build_sample_plugin_zip
from lab.mock_cli_agent import (
    SLOW_TURN_TRIGGER,
    create_mock_cli_wrapper,
    ensure_win32_launcher_exe,
    format_launch_file,
)
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import SYNTH_ROM_ID, build_synthetic_rom_image

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_ANALYTICS_UNSET_ENV: tuple[str, ...] = ("CI", "PYTEST_CURRENT_TEST", "DO_NOT_TRACK")
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"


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


# ---------------------------------------------------------------------------
# 4. Analytics accuracy: ROM edits/flush/export, MCP batches, DTC, plugins, agent, locale
# ---------------------------------------------------------------------------


def _post_raw_mcp_json(
    session: StudioSession,
    payload: object,
) -> tuple[int, object | None]:
    runtime_doc = json.loads((session.config_dir / "mcp-runtime.json").read_text(encoding="utf-8"))
    auth_doc = json.loads((session.config_dir / "mcp-auth.json").read_text(encoding="utf-8"))
    base_url = str(runtime_doc["url"]).strip().rstrip("/")
    if base_url.endswith("/mcp"):
        base_url = base_url[:-4].rstrip("/")
    url = f"{base_url}/mcp"
    assert urlsplit(url).scheme in {"http", "https"}, f"Unexpected MCP URL: {url!r}"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "MCP-Protocol-Version": "2025-06-18",
        "Authorization": f"Bearer {str(auth_doc['token']).strip()}",
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = Request(url, data=body, method="POST", headers=headers)  # noqa: S310
    with urlopen(req, timeout=10.0) as resp:  # noqa: S310
        raw = resp.read()
        parsed = json.loads(raw.decode("utf-8")) if raw.strip() else None
        return int(resp.status), parsed


_ERROR_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,47}$")
_LOCALE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,3}$")


def _exercise_local_plugin_install_and_update(
    client: BridgeClient,
    plugin_zip_v1: Path,
    plugin_zip_v2: Path,
) -> None:
    """Install a local plugin ZIP and overwrite-update it through PluginManagerDialog."""
    client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.plugins")
    client.wait_for({"ui_id": "dialog.plugins.install_zip_btn"})

    def _plugin_status_text() -> str:
        return str(client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", ""))

    client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=plugin_zip_v1, accept=True)
    client.wait_for_modal(ui_id="dialog.plugins")
    _wait_until(
        lambda: (
            "installed and loaded" in _plugin_status_text().lower()
            and "1.0.0" in _plugin_status_text()
        ),
        timeout=15.0,
        description="local plugin ZIP v1 installed and loaded",
    )

    client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=plugin_zip_v2, accept=True)
    client.wait_for_modal(class_name="QMessageBox")
    client.dialog_action("button", button="Yes")
    client.wait_for_modal(ui_id="dialog.plugins")
    _wait_until(
        lambda: (
            "installed and loaded" in _plugin_status_text().lower()
            and "2.0.0" in _plugin_status_text()
        ),
        timeout=15.0,
        description="local plugin ZIP v2 overwrite-updated and loaded",
    )

    client.dialog_action("reject")
    client.wait_for_no_modal()


def _exercise_dtc_scan_and_single_clears(
    client: BridgeClient,
    ctrl: Any,
) -> None:
    """Run live multi-module scan, single-module scan/clear OK, and single-module clear fail."""
    client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
    client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

    # Scan All (All Compatible Modules): ECM + TCM + BCM.
    client.click({"ui_id": "dialog.dtc.read_btn"})
    _wait_until(
        lambda: (
            bool(client.get_widget_info({"ui_id": "dialog.dtc.read_btn"}).get("enabled"))
            and int(client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"]) >= 4
        ),
        timeout=12.0,
        description="DTC Scan All populated rows across compatible modules",
    )

    # Single module read + clear OK on E2E Virtual ECU (UDS).
    client.select_combo({"ui_id": "dialog.dtc.session"}, text="E2E Virtual ECU (UDS)")
    client.click({"ui_id": "dialog.dtc.read_btn"})
    _wait_until(
        lambda: (
            bool(client.get_widget_info({"ui_id": "dialog.dtc.read_btn"}).get("enabled"))
            and int(client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"]) >= 1
        ),
        timeout=12.0,
        description="single-module ECM DTC read completed",
    )
    client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QMessageBox")
    client.dialog_action("button", button="Yes")
    client.wait_for_no_modal()
    client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
    _wait_until(
        lambda: (
            bool(client.get_widget_info({"ui_id": "dialog.dtc.clear_btn"}).get("enabled"))
            and ctrl.get_stats()["dtcs"]["uds"] == []
        ),
        timeout=12.0,
        description="single-module ECM DTC clear succeeded",
    )

    # Single module clear failure (NRC 0x22 -> conditions_not_met) on E2E Virtual BCM (UDS).
    client.select_combo({"ui_id": "dialog.dtc.session"}, text="E2E Virtual BCM (UDS)")
    client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
    client.wait_for_modal(class_name="QMessageBox")
    client.dialog_action("button", button="Yes")
    client.wait_for_no_modal()
    client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

    def _dtc_status_lower() -> str:
        return str(client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")).lower()

    _wait_until(
        lambda: (
            bool(client.get_widget_info({"ui_id": "dialog.dtc.clear_btn"}).get("enabled"))
            and any(
                tok in _dtc_status_lower() for tok in ("failed", "22", "precondition", "condition")
            )
        ),
        timeout=12.0,
        description="single-module BCM DTC clear failed with NRC 0x22",
    )

    client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
    client.wait_for_dialog_closed(ui_id="dialog.dtc")


def _exercise_missing_cli_agent_error_turn(session: StudioSession) -> None:
    """Send a chat turn against a missing CLI binary to emit agent_turn_finished error."""
    _toggle_agent_chat_dock(session, want_visible=True)
    session.client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "Check analytics error turn")
    session.client.click({"ui_id": "dock.agent_chat.send_btn"})

    def _error_bubble_visible() -> bool:
        matches = session.client.query(
            {
                "object_name": "AgentMarkdownView",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        ).get("matches", [])
        return any(
            "not found" in str(m.get("text") or "").lower() for m in matches if isinstance(m, dict)
        )

    _wait_until(
        lambda: _error_bubble_visible() and _is_chat_idle(session),
        timeout=15.0,
        description="agent chat error turn finished for missing CLI binary",
    )


def _assert_analytics_events_clean_and_normalized(
    events: list[dict[str, Any]],
    *,
    forbidden_tokens: tuple[str, ...],
) -> None:
    app_started_list = [
        ev.get("properties", {}) for ev in events if ev.get("event") == "app_started"
    ]
    assert len(app_started_list) == 1, f"Expected 1 app_started event: {events!r}"
    loc = str(app_started_list[0].get("locale") or "")
    assert loc, f"Missing locale in app_started: {app_started_list[0]!r}"
    assert loc.lower() not in {"c", "posix", "utf-8", "utf8"}, f"Unnormalized locale: {loc!r}"
    assert "." not in loc and "@" not in loc, f"Locale kept encoding/modifier: {loc!r}"
    assert loc == "unknown" or _LOCALE_TAG_RE.fullmatch(loc) is not None, (
        f"Unexpected locale format: {loc!r}"
    )
    if sys.platform in {"darwin", "win32"}:
        assert loc != "unknown", f"Expected resolved OS locale on {sys.platform}, got 'unknown'"

    for ev in events:
        props = ev.get("properties")
        assert isinstance(props, dict), f"Event missing properties dict: {ev!r}"
        assert props.get("$geoip_disable") is True, f"GeoIP not disabled: {ev!r}"
        if "error_kind" in props:
            ek = props["error_kind"]
            assert isinstance(ek, str) and _ERROR_KIND_RE.fullmatch(ek) is not None, (
                f"Invalid non-closed error_kind={ek!r} in {ev.get('event')!r}"
            )
        serialized = json.dumps(ev, ensure_ascii=False)
        for token in forbidden_tokens:
            assert token not in serialized, f"Leaked {token!r} in {ev.get('event')!r}"


def test_analytics_accuracy_rom_edit_flush_export_mcp_dtc_plugin_agent_and_locale(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify live out-of-process PostHog accuracy across ROM, MCP, plugins, DTC, agent, locale."""
    rom_path = tmp_path / "analytics_synth.bin"
    export_copy_path = tmp_path / "analytics_export_copy.bin"
    rom_path.write_bytes(build_synthetic_rom_image())

    plugin_zip_v1, _ = build_sample_plugin_zip(
        tmp_path / "analytics_local_plugin_v1.zip",
        plugin_id="e2e.sample.analytics_local",
        name="E2E Analytics Local Plugin",
        version="1.0.0",
        marker_value="v1",
    )
    plugin_zip_v2, _ = build_sample_plugin_zip(
        tmp_path / "analytics_local_plugin_v2.zip",
        plugin_id="e2e.sample.analytics_local",
        name="E2E Analytics Local Plugin",
        version="2.0.0",
        marker_value="v2",
    )
    missing_claude_bin = tmp_path / "missing_secret_claude_bin"

    capture = _PostHogCaptureServer()
    capture.start()
    try:
        telemetry_env = {
            "NULZ_TELEMETRY": "1",
            "NULZ_TELEMETRY_HOST": capture.url,
            "NULZ_TELEMETRY_PUBLIC_API_KEY": "phc_e2e_test_key",
        }
        case_dir = tmp_path / "analytics_accuracy_live"
        with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
            session = studio_launcher(
                case_dir=case_dir,
                demo=False,
                no_auto_connect=True,
                extra_plugin_dirs=(_ECU_PACK_DIR,),
                extra_enabled_plugins=(_ECU_PACK_ID,),
                unset_env=_ANALYTICS_UNSET_ENV,
                extra_env={
                    **telemetry_env,
                    "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                    "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
                    "NULZ_E2E_CLEARABLE_TCM": "1",
                    "NULZ_E2E_CLEARABLE_BCM": "1",
                    "NULZ_E2E_BCM_CLEAR_FAIL": "1",
                },
                settings_overrides={
                    "connection": {
                        "provider_id": "e2e-virtual-can",
                        "interface": "virtual-can",
                        "channel": ecu.address,
                        "bitrate": 500_000,
                        "listen_only": False,
                    },
                    "agent": {
                        "engine": "claude",
                        "mcp_auto_start": True,
                        "mcp_port": 0,
                        "cli_tool_policy": "allow_all",
                        "desktop_notifications": False,
                        "cli_paths": {"claude": str(missing_claude_bin)},
                    },
                },
            )
            client = session.client
            mcp = session.mcp_http()
            mcp.initialize()
            try:
                # 1. Open synthetic ROM via UI and mount Primary Fuel Map (3D table with mirror).
                client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
                client.wait_for_modal(class_name="QFileDialog")
                client.dialog_action("set_file", file_path=rom_path, accept=True)
                client.wait_for_no_modal()
                client.wait_for_state(
                    lambda s: any(
                        f"Loaded ROM {SYNTH_ROM_ID}" in str(t.get("text", ""))
                        for t in s.get("toasts", ())
                    ),
                    description=f"toast confirming {SYNTH_ROM_ID} loaded",
                )
                client.select_list_item(
                    {"ui_id": "dock.rom_tree.tree"},
                    text_contains="Primary Fuel Map",
                    double_click=True,
                    expand=True,
                )
                client.wait_for({"ui_id": "rom3d.table_canvas"})

                # Edit 2 primary cells (table has mirror -> cells_count must remain 2, not 4).
                info_res = mcp.call_tool("get_rom_info")
                info_doc = json.loads(info_res["content"][0]["text"])
                rev0 = int(info_doc["revision"])
                edit_res = mcp.call_tool(
                    "edit_rom_cells",
                    {
                        "table_id": "fuel_main",
                        "op": "set_cells",
                        "expected_revision": rev0,
                        "rationale": "E2E analytics edit",
                        "updates": [
                            {"row": 0, "col": 0, "value": 13.5},
                            {"row": 0, "col": 1, "value": 13.2},
                        ],
                    },
                )
                assert not edit_res.get("isError")

                # Change display scaling (AFR -> Raw -> AFR); must NOT emit rom_table_edited.
                unit_btn = {"object_name": "RomUnitBtn"}
                assert str(client.get_widget_info(unit_btn).get("text", "")) == "AFR"
                client.click(unit_btn, async_dispatch=True)
                client.wait_for_state(lambda s: s.get("active_popup") is not None)
                client.trigger_action(text="Raw (unscaled)")
                _wait_until(
                    lambda: str(client.get_widget_info(unit_btn).get("text", "")).lower() == "raw",
                    description="ROM display scaling switched to Raw",
                )
                client.click(unit_btn, async_dispatch=True)
                client.wait_for_state(lambda s: s.get("active_popup") is not None)
                client.trigger_action(text="AFR")
                _wait_until(
                    lambda: str(client.get_widget_info(unit_btn).get("text", "")) == "AFR",
                    description="ROM display scaling restored to AFR",
                )

                # ROM -> Export Copy (.bin)... must emit rom_saved.
                client.trigger_action(ui_id="menu.rom.export", async_dispatch=True)
                client.wait_for_modal(class_name="QFileDialog")
                client.dialog_action("set_file", file_path=export_copy_path, accept=True)
                client.wait_for_no_modal()
                _wait_until(export_copy_path.is_file, description="Export Copy written to disk")

                # 2. Live MCP checks: built-in tool, notification (no id), batch + error_kind.
                st_ok, resp_ok = _post_raw_mcp_json(
                    session,
                    {
                        "jsonrpc": "2.0",
                        "id": 901,
                        "method": "tools/call",
                        "params": {
                            "name": "get_dashboard_state",
                            "arguments": {"section": "connection"},
                        },
                    },
                )
                assert st_ok == HTTPStatus.OK and isinstance(resp_ok, dict)

                st_notif, resp_notif = _post_raw_mcp_json(
                    session,
                    {
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "params": {
                            "name": "get_dashboard_state",
                            "arguments": {"section": "summary"},
                        },
                    },
                )
                assert st_notif == HTTPStatus.ACCEPTED and resp_notif is None

                st_batch, resp_batch = _post_raw_mcp_json(
                    session,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 902,
                            "method": "tools/call",
                            "params": {
                                "name": "get_dashboard_state",
                                "arguments": {"section": "rom"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "tools/call",
                            "params": {
                                "name": "get_dashboard_state",
                                "arguments": {"section": "health"},
                            },
                        },
                        {"jsonrpc": "2.0", "id": 903, "method": "ping", "params": {}},
                        {
                            "jsonrpc": "2.0",
                            "id": 904,
                            "method": "tools/call",
                            "params": {
                                "name": "read_rom_table",
                                "arguments": {"table_id": "nonexistent_table_xyz"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 905,
                            "method": "tools/call",
                            "params": {"name": "e2e_unknown_tool", "arguments": {}},
                        },
                    ],
                )
                assert st_batch == HTTPStatus.OK and isinstance(resp_batch, list)
                assert len(resp_batch) == 4

                # 3. Live local plugin install + overwrite update via PluginManagerDialog.
                _exercise_local_plugin_install_and_update(client, plugin_zip_v1, plugin_zip_v2)

                # 4. Live DTC scan (all + single) and single-module clear (ok + NRC 0x22 fail).
                _exercise_dtc_scan_and_single_clears(client, ctrl)

                # 5. Live agent turn error with missing CLI binary.
                _exercise_missing_cli_agent_error_turn(session)
            finally:
                _dismiss_active_modal_if_any(session)
            assert session.stop(graceful=True, force=True) == 0

        _wait_until(
            lambda: any(ev.get("event") == "app_closed" for ev in capture.snapshot_events()),
            timeout=10.0,
            description="live analytics accuracy session flushed through app_closed",
        )
        events = capture.snapshot_events()

        # ROM table edit coalescing + pre-close flush order.
        rom_edit_indices = [
            idx for idx, ev in enumerate(events) if ev.get("event") == "rom_table_edited"
        ]
        app_closed_indices = [
            idx for idx, ev in enumerate(events) if ev.get("event") == "app_closed"
        ]
        assert len(app_closed_indices) == 1
        assert len(rom_edit_indices) == 1, f"Expected 1 rom_table_edited event: {events!r}"
        assert rom_edit_indices[0] < app_closed_indices[0], (
            f"rom_table_edited ({rom_edit_indices[0]}) was not flushed before "
            f"app_closed ({app_closed_indices[0]})"
        )
        edit_props = events[rom_edit_indices[0]].get("properties", {})
        assert edit_props.get("widget_type") == "rom3d"
        assert edit_props.get("op") == "cell_edit"
        assert edit_props.get("cells_count") == 2

        # Export Copy -> rom_saved.
        rom_saved_events = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "rom_saved"
        ]
        assert len(rom_saved_events) == 1, f"Expected 1 rom_saved from Export Copy: {events!r}"
        assert rom_saved_events[0].get("def_format") == "nulz-json"
        assert rom_saved_events[0].get("checksum_recalculated") is True
        assert rom_saved_events[0].get("tables_modified_count") == 1

        # MCP built-in tracking, notification skipping, and structured error_kind.
        mcp_events = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "mcp_tool_called"
        ]
        dash_state_calls = [p for p in mcp_events if p.get("tool_name") == "get_dashboard_state"]
        assert len(dash_state_calls) == 2, (
            f"Expected 2 get_dashboard_state events (2 notifications skipped): {mcp_events!r}"
        )
        assert all(p.get("outcome") == "ok" for p in dash_state_calls)
        assert any(
            p.get("tool_name") == "read_rom_table"
            and p.get("outcome") == "error"
            and p.get("error_kind") == "not_found"
            for p in mcp_events
        ), f"Expected read_rom_table error_kind='not_found': {mcp_events!r}"
        assert any(
            p.get("tool_name") == "plugin_tool"
            and p.get("outcome") == "error"
            and p.get("error_kind") == "unknown_tool"
            for p in mcp_events
        ), f"Expected unknown tool error_kind='unknown_tool': {mcp_events!r}"

        # Live plugin_action: local install + local overwrite update.
        plugin_events = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "plugin_action"
        ]
        assert any(
            p.get("action") == "install"
            and p.get("source") == "local"
            and p.get("plugin_id") == "custom"
            and p.get("outcome") == "ok"
            for p in plugin_events
        ), f"Expected local plugin install ok event: {plugin_events!r}"
        assert any(
            p.get("action") == "update"
            and p.get("source") == "local"
            and p.get("plugin_id") == "custom"
            and p.get("outcome") == "ok"
            for p in plugin_events
        ), f"Expected local plugin update ok event: {plugin_events!r}"

        # Live DTC scan (all + single) and single-module clear (ok + conditions_not_met).
        dtc_scans = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "dtc_scan_completed"
        ]
        assert any(
            p.get("scope") == "all"
            and p.get("outcome") == "ok"
            and int(p.get("dtcs_found_count", 0)) >= 4
            for p in dtc_scans
        ), f"Expected Scan All dtc_scan_completed ok event: {dtc_scans!r}"
        assert any(
            p.get("scope") == "single"
            and p.get("outcome") == "ok"
            and int(p.get("dtcs_found_count", 0)) >= 1
            for p in dtc_scans
        ), f"Expected single-module dtc_scan_completed ok event: {dtc_scans!r}"

        dtc_clears = [ev.get("properties", {}) for ev in events if ev.get("event") == "dtc_cleared"]
        assert any(p.get("scope") == "single" and p.get("outcome") == "ok" for p in dtc_clears), (
            f"Expected single-module dtc_cleared ok event: {dtc_clears!r}"
        )
        assert any(
            p.get("scope") == "single"
            and p.get("outcome") == "failed"
            and p.get("error_kind") == "conditions_not_met"
            for p in dtc_clears
        ), f"Expected single-module dtc_cleared failed conditions_not_met event: {dtc_clears!r}"

        # Live agent_turn_finished on missing CLI binary error.
        agent_sent = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "agent_turn_sent"
        ]
        assert any(p.get("engine") == "claude" for p in agent_sent), (
            f"Expected agent_turn_sent for claude: {agent_sent!r}"
        )
        agent_finished = [
            ev.get("properties", {}) for ev in events if ev.get("event") == "agent_turn_finished"
        ]
        assert any(
            p.get("engine") == "claude"
            and p.get("outcome") == "error"
            and p.get("error_kind") == "binary_not_found"
            for p in agent_finished
        ), f"Expected agent_turn_finished error binary_not_found: {agent_finished!r}"

        # Normalized locale + closed non-PII error_kind + zero PII/path leaks across ALL events.
        forbidden = tuple(
            dict.fromkeys(
                [
                    *[
                        variant
                        for path in (session.home_dir, case_dir, tmp_path)
                        for raw in (str(path),)
                        for variant in (raw, json.dumps(raw)[1:-1], path.as_posix())
                        if variant
                    ],
                    "missing_secret_claude_bin",
                    "analytics_synth.bin",
                    "analytics_export_copy.bin",
                    "e2e.sample.analytics_local",
                ]
            )
        )
        _assert_analytics_events_clean_and_normalized(events, forbidden_tokens=forbidden)
    finally:
        capture.stop()
