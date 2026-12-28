"""Deep E2E regression tests covering high-priority studio modules and edge paths.

Covers:
1. Cursor ACP ``store.db`` context usage reader (protobuf blobs + WAL JSON messages).
2. PostHog analytics capture, PII/path/VIN scrubbing, crash.log pickup, and Advanced opt-out.
3. Multi-level RomRaider XML inheritance, scalingbase chains, axis/switch/bitwise merges.
4. Exhaustive MCP ``edit_rom_cells`` operations (all 14 ops, dry_run, history, error guards).
5. LTV diagnostics (live GUI replay + OBD-II/UDS/SSM2 VirtualECU) and DesktopNotifier paths.
"""

from __future__ import annotations

import contextlib
import csv
import gzip
import json
import math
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
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import (
    BOOST_TARGET_ADDR,
    FEATURE_FLAGS_ADDR,
    FUEL_MAIN_ADDR,
    LAUNCH_ENABLE_ADDR,
    REV_LIMIT_ADDR,
    RPM_AXIS_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    SYNTH_ROM_ID_ADDR,
    SYNTH_ROM_SIZE,
    THROTTLE_AXIS_ADDR,
    build_synthetic_rom_image,
    compute_sum16_be,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PKG_DIR = _LAB_PLUGINS_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_DEFS_JSON = _ECU_PACK_PKG_DIR / "nulz_e2e_ecu_pack" / "fixtures" / "rom-defs.json"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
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


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP tool error, got {result!r}"
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return json.dumps(result)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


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

        usages: dict[int, dict[str, Any]] = {}
        for meta_file in (session.config_dir / "agent_sessions").rglob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                doc = json.loads(meta_file.read_text(encoding="utf-8"))
                cu = doc.get("context_usage") if isinstance(doc, dict) else None
                if isinstance(cu, dict) and cu.get("source") == "cursor_store_db":
                    usages[int(cu.get("used_tokens", 0))] = cu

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
    # Rely on default index 0 (BUILTIN_OBD2_TARGET) so the on-demand worker emits
    # ecu_tools_action (outcome="failed") until nulz-org/studio#112 tracks read-only LTV.
    client = session.client
    client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.ecu_tools")
    client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Learning Table Values")
    client.click({"ui_id": "dialog.ecu_tools.ltv_btn"})

    def _ltv_finished() -> bool:
        status = str(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
        ).lower()
        btn = client.get_widget_info({"ui_id": "dialog.ecu_tools.ltv_btn"})
        return bool(btn.get("enabled", False)) and not status.startswith(("ready", "reading"))

    _wait_until(_ltv_finished, timeout=10.0, description="EcuToolsDialog LTV refresh completed")
    client.dialog_action("reject")
    client.wait_for_no_modal()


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
            session1.client.wait_for_modal(ui_id="dialog.settings")
            session1.client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
            session1.client.click({"ui_id": "dialog.settings.fps_check"})
            session1.client.click({"ui_id": "dialog.settings.apply_btn"})
            session1.client.wait_for_no_modal()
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
            c2.wait_for_modal(ui_id="dialog.settings")
            c2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Advanced")
            chk = {"ui_id": "dialog.settings.telemetry_check"}
            assert c2.get_widget_info(chk).get("checked") is True
            c2.click(chk)
            assert c2.get_widget_info(chk).get("checked") is False
            c2.click({"ui_id": "dialog.settings.apply_btn"})
            c2.wait_for_no_modal()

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
# 3. RomRaider XML multi-level inheritance & merge
# ---------------------------------------------------------------------------


def _build_rom_with_custom_id(rom_id: str) -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    id_bytes = rom_id.encode("ascii")
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + 16] = b"\xff" * 16
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(id_bytes)] = id_bytes
    buf[LAUNCH_ENABLE_ADDR] = 0x02
    buf[FEATURE_FLAGS_ADDR] = 0x05
    cs = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")
    return bytes(buf)


def _write_multilevel_romraider_pack(defs_dir: Path, child_rom_id: str) -> None:
    defs_dir.mkdir(parents=True, exist_ok=True)
    (defs_dir / "00_grandparent.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="raw16_be" storagetype="uint16" endian="big" expression="x" to_byte="x" format="0" />
  <scalingbase name="afr_base" base="raw16_be" units="AFR" toexpr="x*0.01" frexpr="x*100" format="0.00" fineincrement="0.05" coarseincrement="0.5" />
  <scalingbase name="kpa_base" base="raw16_be" units="kPa" toexpr="x*0.1" to_raw="x*10" format="0.0" />
  <rom>
    <romid><xmlid>E2E_MERGE_GP</xmlid><make>Nulz</make><endian>big</endian><filesize>{SYNTH_ROM_SIZE}</filesize></romid>
    <table name="GP Scalar Limit" category="Limiters" type="1D" storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" endian="big" sizex="1" sizey="1">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
    <table name="Merged Fuel Map" category="Base Fuel" type="3D" storageaddress="0x{FUEL_MAIN_ADDR:04X}" storagetype="uint16" endian="big" sizex="4" sizey="4">
      <scaling units="raw" expression="x" to_byte="x" format="0" />
      <table name="Engine RPM" type="X Axis" storageaddress="0x{RPM_AXIS_ADDR:04X}" storagetype="uint16" sizex="4">
        <scaling units="RPM" expression="x" to_byte="x" format="0" />
      </table>
      <table name="Throttle" type="Y Axis" storageaddress="0x{THROTTLE_AXIS_ADDR:04X}" storagetype="uint16" sizey="4">
        <scaling units="%" expression="x*0.1" to_byte="x*10" format="0.0" />
      </table>
    </table>
    <table name="Dual Bank Trim" category="Fueling" type="1D" storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" sizex="1">
      <scaling units="RPM" expression="x" to_byte="x" format="0" />
    </table>
    <table name="Dual Bank Trim" category="Fueling" type="1D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizex="1">
      <scaling units="raw" expression="x" to_byte="x" format="0" />
    </table>
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    (defs_dir / "01_parent.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom base="E2E_MERGE_GP">
    <romid><xmlid>E2E_MERGE_PARENT</xmlid></romid>
    <table name="Merged Fuel Map" category="Fueling">
      <description>Parent refined fuel table</description>
      <scaling base="afr_base" />
    </table>
    <table name="Merged Boost Curve" category="Boost" type="2D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizey="2">
      <scaling base="kpa_base" />
      <table name="Static RPM" type="Static Y Axis" sizey="2"><data>1000</data><data>2000</data></table>
    </table>
    <table name="Merged Launch Switch" category="Switches" type="Switch" storageaddress="0x{LAUNCH_ENABLE_ADDR:04X}" storagetype="uint8">
      <state name="Off" data="00" /><state name="On" data="01" />
    </table>
    <table name="Merged Feature Bits" category="Switches" type="BitwiseSwitch" storageaddress="0x{FEATURE_FLAGS_ADDR:04X}" storagetype="uint8">
      <bit name="FlagA" position="0" /><bit name="FlagB" position="1" />
    </table>
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    # Child declares <offset>0x0100</offset> (subtracted from child-declared addresses).
    (defs_dir / "02_child.xml").write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom base="E2E_MERGE_PARENT">
    <romid>
      <xmlid>{child_rom_id}</xmlid>
      <internalidaddress>0x{SYNTH_ROM_ID_ADDR + 0x0100:04X}</internalidaddress>
      <internalidstring>{child_rom_id}</internalidstring>
      <ecuid>{child_rom_id}</ecuid>
      <offset>0x0100</offset>
      <filesize>{SYNTH_ROM_SIZE}</filesize>
    </romid>
    <table name="Merged Fuel Map" storageaddress="0x0400">
      <scaling units="Lambda" expression="x/1470.0" to_byte="x*1470.0" format="0.000" />
      <table name="Engine RPM" type="X Axis">
        <scaling units="RPM" expression="x" to_byte="x" format="0" fineincrement="25" />
      </table>
    </table>
    <table name="Merged Boost Curve" storageaddress="0x{BOOST_TARGET_ADDR + 0x0100:04X}" sizey="4">
      <table name="Engine RPM" type="Y Axis" storageaddress="0x{RPM_AXIS_ADDR + 0x0100:04X}" storagetype="uint16" sizey="4">
        <scaling units="RPM" expression="x" to_byte="x" format="0" />
      </table>
    </table>
    <table name="Merged Launch Switch">
      <state name="On" data="02" /><state name="Race" data="03" />
    </table>
    <table name="Merged Feature Bits">
      <bit name="LaunchBit" position="0" /><bit name="FlatFootBit" position="2" />
    </table>
    <table name="Dual Bank Trim" storageaddress="0x{REV_LIMIT_ADDR + 0x0100:04X}" />
  </rom>
</roms>
""",  # noqa: E501
        encoding="utf-8",
    )

    # Unknown base in same folder verifies per-ROM error isolation during multi-file load.
    (defs_dir / "03_isolated_unknown_base.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<roms><rom base="MISSING_BASE_XYZ"><romid><xmlid>ORPHAN</xmlid></romid></rom></roms>\n',
        encoding="utf-8",
    )


def test_romraider_xml_multilevel_inheritance_scaling_axes_and_edit_export(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify multi-file RomRaider inheritance, scalingbase, axis/switch/bit merge, and export."""
    child_rom_id = "E2E_MERGE_CHILD"
    defs_dir = tmp_path / "romraider_merge_defs"
    _write_multilevel_romraider_pack(defs_dir, child_rom_id)
    cyclic_xml = tmp_path / "cyclic_rom.xml"
    cyclic_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<roms>\n'
        '  <rom base="CYCLE_B"><romid><xmlid>CYCLE_A</xmlid></romid></rom>\n'
        '  <rom base="CYCLE_A"><romid><xmlid>CYCLE_B</xmlid></romid></rom>\n'
        "</roms>\n",
        encoding="utf-8",
    )

    rom_path = tmp_path / "merged_child_8k.bin"
    rom_path.write_bytes(_build_rom_with_custom_id(child_rom_id))
    export_path = tmp_path / "merged_child_exported.bin"

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Cyclic inheritance safety error is rejected cleanly by load_defs.
        cyc_err = _tool_error_text(
            mcp.call_tool("open_rom_session", {"action": "load_defs", "path": str(cyclic_xml)})
        ).lower()
        assert "cyclic" in cyc_err

        # Load multi-file folder through Definition Manager UI dialog.
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        client.click({"ui_id": "dialog.rom_defs.add_folder_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=defs_dir, accept=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.table"})["count"] == 1
        client.dialog_action("accept")
        client.wait_for_no_modal()

        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(
                f"Loaded ROM {child_rom_id}" in str(t.get("text", "")) for t in s.get("toasts", ())
            ),
            timeout=12.0,
            description="toast confirming merged child ROM loaded",
        )

        tables_list = _parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"]
        by_name: dict[str, list[dict[str, Any]]] = {}
        for tbl in tables_list:
            by_name.setdefault(str(tbl["name"]), []).append(tbl)
        assert {
            "GP Scalar Limit",
            "Merged Fuel Map",
            "Merged Boost Curve",
            "Merged Launch Switch",
            "Merged Feature Bits",
        } <= set(by_name)
        assert len(by_name.get("Dual Bank Trim", [])) == 2

        fuel_id = str(by_name["Merged Fuel Map"][0]["id"])
        fuel_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": fuel_id}))
        assert fuel_data["table"]["category"] == "Fueling"
        assert fuel_data["table"]["unit"] == "AFR"
        assert fuel_data["table"]["description"] == "Parent refined fuel table"
        assert fuel_data["table"]["address"] == "0x300"
        assert fuel_data["table"]["rows"] == 4 and fuel_data["table"]["cols"] == 4
        assert math.isclose(float(fuel_data["values"][0][0]), 14.70, abs_tol=1e-2)

        # Boost curve axis was promoted from static 2-element to dynamic 4-element ROM axis.
        boost_id = str(by_name["Merged Boost Curve"][0]["id"])
        boost_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": boost_id}))
        ax_key = "y" if boost_data["y_axis"]["values"] else "x"
        assert [round(float(v)) for v in boost_data[f"{ax_key}_axis"]["values"]] == [
            1000,
            2500,
            4000,
            6000,
        ]
        _edit_rom(mcp, boost_id, "edit_axis", axis=ax_key, updates=[{"index": 0, "value": 1100}])

        sw_id = str(by_name["Merged Launch Switch"][0]["id"])
        sw_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": sw_id}))
        assert sw_data["state"] == "On"
        assert sw_data["available_states"] == ["Off", "On", "Race"]

        bit_id = str(by_name["Merged Feature Bits"][0]["id"])
        bit_data = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": bit_id}))
        assert bit_data["bits"] == {"LaunchBit": True, "FlagB": False, "FlatFootBit": True}

        _edit_rom(mcp, fuel_id, "set_cells", updates=[{"row": 0, "col": 0, "value": 12.34}])
        _edit_rom(mcp, sw_id, "set_switch", state_name="Race")
        _edit_rom(mcp, bit_id, "set_bitwise", bit_name="FlagB", enabled=True)

        export_res = _parse_tool_payload(
            mcp.call_tool(
                "export_rom_bin",
                {
                    "output_path": str(export_path),
                    "recalculate_checksums": False,
                    "overwrite": True,
                    "rationale": "Export merged RomRaider child ROM",
                },
            )
        )
        assert export_res["exported"] is True
        exported = export_path.read_bytes()
        assert struct.unpack_from(">H", exported, 0x0300)[0] == 1234
        assert struct.unpack_from(">H", exported, RPM_AXIS_ADDR)[0] == 1100
        assert exported[LAUNCH_ENABLE_ADDR] == 0x03
        assert exported[FEATURE_FLAGS_ADDR] == 0x07
    finally:
        _dismiss_active_modal_if_any(session)


# ---------------------------------------------------------------------------
# 4. Exhaustive MCP edit_rom_cells operations & error guards
# ---------------------------------------------------------------------------


def _rom_rev(mcp: McpHttpClient) -> int:
    return int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])


def _read_vals(mcp: McpHttpClient, table_id: str) -> list[list[float]]:
    tbl = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": table_id}))
    return [[float(v) for v in row] for row in tbl["values"]]


def _edit_rom(
    mcp: McpHttpClient,
    table_id: str,
    op: str,
    *,
    rationale: str = "E2E ROM edit",
    **kwargs: Any,
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "table_id": table_id,
        "op": op,
        "expected_revision": _rom_rev(mcp),
        "rationale": rationale,
        **kwargs,
    }
    return _parse_tool_payload(mcp.call_tool("edit_rom_cells", args))


def test_mcp_edit_rom_cells_all_operations_and_error_guards(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Exercise all 14 edit_rom_cells ops, dry_run, history, and every validation guard."""
    rom_path = tmp_path / "edit_ops_8k.bin"
    rom_path.write_bytes(build_synthetic_rom_image())

    session = studio_launcher(demo=False, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    # Guard 0: No ROM loaded yet.
    no_rom_args = {
        "table_id": "fuel_main",
        "op": "fill",
        "expected_revision": 0,
        "rationale": "No ROM guard",
        "cells": [[0, 0]],
        "value": 14.0,
    }
    assert "no rom" in _tool_error_text(mcp.call_tool("edit_rom_cells", no_rom_args)).lower()

    open_args = {"action": "open", "path": str(rom_path), "defs_path": str(_ECU_PACK_DEFS_JSON)}
    assert _parse_tool_payload(mcp.call_tool("open_rom_session", open_args))["rom_id"] == (
        SYNTH_ROM_ID
    )

    # 1. dry_run=True preview leaves revision and values untouched.
    rev0, before_00 = _rom_rev(mcp), _read_vals(mcp, "fuel_main")[0][0]
    dry = _edit_rom(
        mcp, "fuel_main", "set_cells", dry_run=True, updates=[{"row": 0, "col": 0, "value": 11.5}]
    )
    assert dry["dry_run"] is True and dry["applied"] is False and dry["target_cells"] == 1
    assert _rom_rev(mcp) == rev0 and math.isclose(
        _read_vals(mcp, "fuel_main")[0][0], before_00, abs_tol=1e-4
    )

    # 2. set_cells on 3D, 2D, and 1D scalar tables.
    corners = [
        {"row": r, "col": c, "value": v}
        for r, c, v in ((0, 0, 10.0), (0, 3, 16.0), (3, 0, 12.0), (3, 3, 18.0))
    ]
    res_set = _edit_rom(mcp, "fuel_main", "set_cells", updates=corners)
    assert res_set["applied"] is True and res_set["in_memory_only"] is True
    _edit_rom(mcp, "boost_target", "set_cells", updates=[{"row": 0, "col": 2, "value": 195.0}])
    assert math.isclose(_read_vals(mcp, "boost_target")[0][2], 195.0, abs_tol=0.1)
    _edit_rom(mcp, "rev_limit", "set_cells", updates=[{"row": 0, "col": 0, "value": 7400}])
    assert math.isclose(_read_vals(mcp, "rev_limit")[0][0], 7400.0, abs_tol=0.5)

    # 3. fill, 4. nudge (fine & coarse), 5. pclink_math.
    _edit_rom(mcp, "fuel_main", "fill", cells=[[1, 0], [1, 1], [1, 2], [1, 3]], value=13.0)
    assert all(math.isclose(v, 13.0, abs_tol=1e-2) for v in _read_vals(mcp, "fuel_main")[1])
    _edit_rom(mcp, "fuel_main", "nudge", cells=[[1, 0], [1, 1]], steps=2, coarse=False)
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 13.2, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "nudge", cells=[[1, 0]], steps=-1, coarse=True)
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 12.7, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "pclink_math", cells=[[1, 0]], expression="+0.3")
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 13.0, abs_tol=1e-2)
    _edit_rom(mcp, "fuel_main", "pclink_math", cells=[[1, 0]], expression="-10%r")
    assert math.isclose(_read_vals(mcp, "fuel_main")[1][0], 11.7, abs_tol=0.05)

    # 6. Spatial ops: interpolate_h/v/2d, extrapolate_h/v, smooth.
    _edit_rom(mcp, "fuel_main", "interpolate_h", cells=[[0, 0], [0, 1], [0, 2], [0, 3]])
    row0 = _read_vals(mcp, "fuel_main")[0]
    assert row0[0] < row0[1] < row0[2] < row0[3]
    _edit_rom(mcp, "fuel_main", "interpolate_v", cells=[[0, 0], [1, 0], [2, 0], [3, 0]])
    col0 = [r[0] for r in _read_vals(mcp, "fuel_main")]
    assert col0[0] < col0[1] < col0[2] < col0[3]
    all_4x4 = [[r, c] for r in range(4) for c in range(4)]
    _edit_rom(mcp, "fuel_main", "interpolate_2d", cells=all_4x4)
    g2d = _read_vals(mcp, "fuel_main")
    assert g2d[0][0] < g2d[1][1] < g2d[2][2] < g2d[3][3]
    _edit_rom(mcp, "fuel_main", "extrapolate_h", cells=[[2, 0], [2, 1], [2, 2], [2, 3]])
    _edit_rom(mcp, "fuel_main", "extrapolate_v", cells=[[0, 2], [1, 2], [2, 2], [3, 2]])
    _edit_rom(mcp, "fuel_main", "set_cells", updates=[{"row": 1, "col": 1, "value": 25.0}])
    _edit_rom(mcp, "fuel_main", "smooth", cells=all_4x4)
    assert _read_vals(mcp, "fuel_main")[1][1] < 24.0

    # 7. edit_axis (x, y) + interpolate_axis (x).
    ax_upd = [{"index": 0, "value": 1200}, {"index": 3, "value": 7200}]
    _edit_rom(mcp, "fuel_main", "edit_axis", axis="x", updates=ax_upd)
    _edit_rom(mcp, "fuel_main", "interpolate_axis", axis="x", indices=[0, 1, 2, 3])
    _edit_rom(mcp, "fuel_main", "edit_axis", axis="y", updates=[{"index": 0, "value": 15.0}])
    fuel_ax = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
    assert [round(float(v)) for v in fuel_ax["x_axis"]["values"]] == [1200, 3200, 5200, 7200]
    assert math.isclose(float(fuel_ax["y_axis"]["values"][0]), 15.0, abs_tol=0.1)

    # 8. set_switch, set_bitwise + 9. undo / redo / revert_all.
    _edit_rom(mcp, "launch_enable", "set_switch", state_name="Enabled")
    assert (
        _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "launch_enable"}))["state"]
        == "Enabled"
    )
    _edit_rom(mcp, "feature_flags", "set_bitwise", bit_name="AutoBlip", enabled=True)
    bits_r = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "feature_flags"}))
    assert bits_r["bits"] == {"FlatFootShift": True, "AutoBlip": True}
    assert _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "undo"}))["changed"]
    assert not _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": "feature_flags"}))[
        "bits"
    ]["AutoBlip"]
    assert _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "redo"}))["changed"]
    rev_all = _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "revert_all"}))
    assert rev_all["total_modified_cells"] == 0

    # 10. Exhaustive negative / validation error guards.
    cur_rev = _rom_rev(mcp)

    def _expect_err(substr: str, **overrides: Any) -> None:
        args: dict[str, Any] = {
            "table_id": "fuel_main",
            "op": "fill",
            "expected_revision": cur_rev,
            "rationale": "guard",
            **overrides,
        }
        err = _tool_error_text(mcp.call_tool("edit_rom_cells", args)).lower()
        assert substr in err, f"Expected {substr!r} in {err!r} for {args!r}"

    u1, c0 = [{"row": 0, "col": 0, "value": 1}], [[0, 0]]
    ff, le = "feature_flags", "launch_enable"
    for sub, kw in (
        ("table_id", {"table_id": ""}),
        ("rationale", {"rationale": ""}),
        ("expected_revision", {"expected_revision": True}),
        ("op must be", {"op": "bogus_op"}),
        ("revision conflict", {"expected_revision": cur_rev + 99, "cells": c0, "value": 14}),
        ("unknown rom table_id", {"table_id": "missing", "cells": c0, "value": 14.0}),
        ("out of bounds", {"op": "set_cells", "updates": [{"row": 9, "col": 0, "value": 12.0}]}),
        ("zero", {"op": "pclink_math", "cells": c0, "expression": "/0"}),
        ("value is required", {"cells": c0}),
        ("axis must be", {"op": "edit_axis", "axis": "z", "updates": [{"index": 0, "value": 1}]}),
        ("out of range", {"op": "edit_axis", "axis": "x", "updates": [{"index": 99, "value": 1}]}),
        ("at least 3", {"op": "interpolate_axis", "axis": "x", "indices": [0, 1]}),
        ("set_switch", {"table_id": le, "op": "set_cells", "updates": u1}),
        ("set_bitwise", {"table_id": ff, "cells": c0, "value": 1}),
        ("unknown switch state", {"table_id": le, "op": "set_switch", "state_name": "X"}),
        ("boolean", {"table_id": ff, "op": "set_bitwise", "bit_name": "AutoBlip", "enabled": 1}),
        (
            "unknown bit",
            {"table_id": ff, "op": "set_bitwise", "bit_name": "NoBit", "enabled": True},
        ),
    ):
        _expect_err(sub, **kw)

    # 11. Read-only scaling (no to_byte inverse) and non-editable static axis guards.
    ro_rom_id = "E2E_RO_GUARD"
    ro_rom_path, ro_xml_path = tmp_path / "ro_guard_8k.bin", tmp_path / "ro_guard.xml"
    ro_rom_path.write_bytes(_build_rom_with_custom_id(ro_rom_id))
    ro_xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms><rom>
  <romid><xmlid>{ro_rom_id}</xmlid><internalidaddress>0x{SYNTH_ROM_ID_ADDR:04X}</internalidaddress>
    <internalidstring>{ro_rom_id}</internalidstring><filesize>{SYNTH_ROM_SIZE}</filesize><endian>big</endian></romid>
  <table name="ReadOnly Table" category="Test" type="2D" storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" sizey="4">
    <scaling units="kPa" expression="x*0.1" format="0.0" />
    <table name="Static Axis" type="Static Y Axis" sizey="4"><data>1</data><data>2</data><data>3</data><data>4</data></table>
  </table>
</rom></roms>
""",  # noqa: E501
        encoding="utf-8",
    )
    ro_open = {"action": "open", "path": str(ro_rom_path), "defs_path": str(ro_xml_path)}
    _parse_tool_payload(mcp.call_tool("open_rom_session", ro_open))
    ro_tbl_id = str(_parse_tool_payload(mcp.call_tool("list_rom_tables"))["tables"][0]["id"])
    cur_rev = _rom_rev(mcp)
    _expect_err("read-only", table_id=ro_tbl_id, op="set_cells", updates=u1)
    _expect_err(
        "not editable",
        table_id=ro_tbl_id,
        op="edit_axis",
        axis="y",
        updates=[{"index": 0, "value": 5}],
    )


# ---------------------------------------------------------------------------
# 5. LTV Diagnostics & DesktopNotifier
# ---------------------------------------------------------------------------


def _write_ltv_trim_replay_csv(dest: Path) -> Path:
    fields = (
        "time_s",
        "engine_rpm",
        "stft_pct",
        "ltft_pct",
        "stft_b1",
        "ltft_b1",
        "ignition_timing_deg",
        "coolant_temp_c",
        "intake_air_temp_c",
    )
    with dest.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(fields)
        for idx in range(25):
            writer.writerow(
                (
                    f"{idx * 0.1:.2f}",
                    f"{2200 + idx * 40:.1f}",
                    f"{1.5 + idx * 0.05:.2f}",
                    "-2.35",
                    "1.25",
                    "-1.80",
                    "16.5",
                    "89.0",
                    "32.5",
                )
            )
    return dest


def test_ltv_diagnostics_replay_gui_and_virtual_ecu_protocols(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Exercise LTV snapshot in live EcuToolsDialog + OBD-II/UDS/SSM2 protocols on VirtualECU."""
    replay_csv = _write_ltv_trim_replay_csv(tmp_path / "ltv_trims_replay.csv")
    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    try:
        _parse_tool_payload(
            mcp.call_tool(
                "control_replay", {"action": "open", "path": str(replay_csv), "paused": True}
            )
        )
        _parse_tool_payload(mcp.call_tool("control_replay", {"action": "seek", "position_s": 1.0}))
        client.process_events(rounds=4)

        client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.ecu_tools")
        client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Learning Table Values")
        client.click({"ui_id": "dialog.ecu_tools.ltv_btn"})
        _wait_until(
            lambda: (
                int(client.get_widget_info({"ui_id": "dialog.ecu_tools.trims_table"})["count"]) >= 5
            ),
            timeout=10.0,
            description="EcuToolsDialog trims_table populated with replay learned trims",
        )
        status_text = str(
            client.get_widget_info({"ui_id": "dialog.ecu_tools.status"}).get("text", "")
        )
        assert "read from active live/replay telemetry model" in status_text.lower()
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)
    session.stop(graceful=True, force=True)

    if studio_bin is not None:
        return

    logger_xml = tmp_path / "ssm_ltv_logger.xml"
    logger_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<logger><protocols><protocol id="SSM"><parameters>
  <parameter id="P3" name="A/F Correction #1" desc="Short term trim">
    <address length="1">0x000009</address>
    <conversions><conversion units="%" expr="(x-128)*100/128" format="0.00" /></conversions>
  </parameter>
  <parameter id="P10" name="Ignition Total Timing" desc="Timing">
    <address length="1">0x000011</address>
    <conversions><conversion units="deg" expr="(x-128)/2" format="0.0" /></conversions>
  </parameter>
</parameters></protocol></protocols></logger>
""",
        encoding="utf-8",
    )

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(rpm=2800.0, coolant_c=88.0, throttle_pct=42.0, vbat_v=13.8, vss_kmh=70.0)
        script = textwrap.dedent(
            f"""\
            import json, os
            from pathlib import Path
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from PySide6.QtWidgets import QApplication
            from nulz._diagnostics_ltv import ConfirmationRequiredError, EcuToolsProvider, SsmLtvProfile
            from nulz.controller import DashboardController
            from nulz.plugins.builtins import create_plugin_host
            from nulz.protocols.base import ProtocolError
            from nulz.protocols.obd2 import Obd2Protocol
            from nulz.protocols.ssm import SsmProtocol
            from nulz.protocols.uds import UdsDidSpec, UdsProtocol
            from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
            from nulz.transport.base import TransportConfig

            ecu_addr = {ecu.address!r}
            host = create_plugin_host(
                include_entry_points=False,
                plugin_dirs=(Path({str(_LAB_PLUGINS_DIR)!r}),),
                enabled_ids=("subaru", {_ECU_PACK_ID!r}),
            )
            dash_ctrl = DashboardController(plugin_host=host)
            logger_def = dash_ctrl.load_logger_xml(Path({str(logger_xml)!r}), ecu_id="E2E5594E01")
            can_prov = host.transports.get("e2e-virtual-can")
            kline_prov = host.transports.get("e2e-virtual-kline")

            def _raises(exc_cls, fn):
                try:
                    fn()
                except exc_cls:
                    return True
                return False

            with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=False)) as can_conn:
                obd = Obd2Protocol().create_session(can_conn); obd.open()
                try:
                    op = EcuToolsProvider(obd)
                    obd_info = op.read_ecu_info(timeout_s=2.0)
                    obd_ltv = op.read_learning_table_values(timeout_s=2.0)
                    confirm_blocked = _raises(ConfirmationRequiredError, lambda: op.reset_ecu(mode="learned", confirmed=False))
                    hard_blocked = _raises(ProtocolError, lambda: op.reset_ecu(mode="hard", confirmed=True))
                    obd_reset_msg = op.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                finally:
                    obd.close()
                closed_blocked = _raises(ProtocolError, lambda: EcuToolsProvider(obd).read_learning_table_values())

                uds = UdsProtocol().create_session(can_conn, dids=[
                    UdsDidSpec(key="s", label="Active Trim Session", did=0xF186, length=1, logparam="P3"),
                    UdsDidSpec(key="k", label="Knock Trim Limit", ram_address=0x0260, length=2, scale=0.01),
                    UdsDidSpec(key="m", label="Unsupported Trim", did=0xEE99, length=1),
                ])
                uds.open()
                try:
                    up = EcuToolsProvider(uds)
                    uds_info, uds_ltv = up.read_ecu_info(timeout_s=2.0), up.read_learning_table_values(timeout_s=2.0)
                    uds_learned = up.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                    uds_hard = up.reset_ecu(mode="hard", confirmed=True, timeout_s=2.0)
                finally:
                    uds.close()

            with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)) as ro_conn:
                ro_obd = Obd2Protocol().create_session(ro_conn); ro_obd.open()
                try:
                    listen_only_blocked = _raises(ProtocolError, lambda: EcuToolsProvider(ro_obd).read_learning_table_values())
                finally:
                    ro_obd.close()

            with kline_prov.open(TransportConfig(interface="kline", channel=ecu_addr, listen_only=False)) as kl_conn:
                ssm = SsmProtocol().create_session(kl_conn, transport_mode="kline", logger_def=logger_def); ssm.open()
                try:
                    ssm.ecu_init(timeout_s=2.0)
                    ssm.write_address(0x000009, 132, timeout_s=2.0)
                    ssm.write_address(0x000011, 160, timeout_s=2.0)
                    for off, b in enumerate((128, 134, 122, 130)): ssm.write_address(0xFF1000 + off, b, timeout_s=2.0)
                    for off, b in enumerate((0xFC, 0x00, 0x02, 0xFA, 0xFE, 0x04)): ssm.write_address(0xFF1100 + off, b, timeout_s=2.0)
                    prof = SsmLtvProfile(
                        af_band_addresses=(
                            ("A/F Learning A", "0-5 g/s", 0xFF1000), ("A/F Learning B", "5-15 g/s", 0xFF1001),
                            ("A/F Learning C", "15-40 g/s", 0xFF1002), ("A/F Learning D", "40+ g/s", 0xFF1003),
                        ),
                        flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3,
                        flkc_x_breakpoints=(1.0, 1.5, 2.0), flkc_y_breakpoints=(2400.0, 4400.0),
                        flkc_scale=0.3515625, flkc_storage_type="int8",
                    )
                    sp = EcuToolsProvider(ssm)
                    ssm_ltv = sp.read_learning_table_values(ssm_profile=prof, timeout_s=2.0)
                    _app = QApplication.instance() or QApplication([])
                    dlg = EcuToolsDialog(dash_ctrl, session=ssm, ssm_profile=prof)
                    dlg_ok = dlg.refresh_ltv() is not None
                    trims_rows, grid_dims = dlg.trims_table.rowCount(), [dlg.grid_table.rowCount(), dlg.grid_table.columnCount()]
                    dlg.close()
                    bad_profs = (
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=1, flkc_cols=1, flkc_storage_type="bad"),
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3, flkc_x_breakpoints=(1.0,)),
                        SsmLtvProfile(flkc_address=0xFF1100, flkc_rows=2, flkc_cols=3, flkc_y_breakpoints=(2000.0,)),
                    )
                    bad_errs = sum(_raises(ValueError, lambda bp=bp: sp.read_learning_table_values(ssm_profile=bp, timeout_s=2.0)) for bp in bad_profs)
                    ssm_reset_msg = sp.reset_ecu(mode="learned", confirmed=True, timeout_s=2.0)
                finally:
                    ssm.close()

            print(json.dumps({{
                "obd_vin": obd_info.vin, "obd_ltv_fields": [f.label for f in obd_ltv.summary_fields],
                "confirm_blocked": confirm_blocked, "hard_blocked": hard_blocked,
                "closed_blocked": closed_blocked, "listen_only_blocked": listen_only_blocked,
                "obd_reset_msg": obd_reset_msg, "uds_vin": uds_info.vin,
                "uds_ltv_fields": {{f.label: f.value for f in uds_ltv.summary_fields}},
                "uds_learned": uds_learned, "uds_hard": uds_hard,
                "ssm_bands": [round(b.value, 2) for b in ssm_ltv.af_bands],
                "ssm_summary_count": len(ssm_ltv.summary_fields),
                "ssm_grid": [[round(v, 3) for v in r] for r in ssm_ltv.knock_grid.values],
                "dlg_ok": dlg_ok, "dlg_trims_rows": trims_rows, "dlg_grid_dims": grid_dims,
                "bad_errs": bad_errs, "ssm_reset_msg": ssm_reset_msg,
            }}))
            """  # noqa: E501
        )
        data = _run_studio_python_json(studio_dir, studio_python, script)
        stats = ctrl.get_stats()["stats"]

    assert data["obd_vin"] and len(data["obd_ltv_fields"]) >= 3
    assert data["confirm_blocked"] and data["hard_blocked"]
    assert data["closed_blocked"] and data["listen_only_blocked"]
    assert "Mode 04" in data["obd_reset_msg"]
    assert data["uds_vin"]
    assert data["uds_ltv_fields"]["Active Trim Session"] == pytest.approx(1.0, abs=0.01)
    assert data["uds_ltv_fields"]["Knock Trim Limit"] == pytest.approx(68.0, abs=0.1)
    assert "Unsupported Trim" not in data["uds_ltv_fields"]
    assert "0x14" in data["uds_learned"] and "0x11 0x01" in data["uds_hard"]
    assert stats["ecu_resets"] >= 1
    assert data["ssm_bands"] == [0.0, 4.69, -4.69, 1.56]
    assert data["ssm_summary_count"] >= 2
    assert data["ssm_grid"][0][0] == pytest.approx(-4 * 0.3515625, abs=1e-3)
    assert data["ssm_grid"][1][2] == pytest.approx(4 * 0.3515625, abs=1e-3)
    assert data["dlg_ok"] is True and data["dlg_trims_rows"] >= 6
    assert data["dlg_grid_dims"] == [2, 3] and data["bad_errs"] == 3
    assert "SSM2 ECU Reset" in data["ssm_reset_msg"]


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
