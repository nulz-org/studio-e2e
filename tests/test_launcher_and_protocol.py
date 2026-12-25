"""Unit tests for isolated launcher helpers, BridgeClient, and McpHttpClient."""

from __future__ import annotations

import base64
import json
import os
import socketserver
import sys
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from harness.app_launcher import (
    BRIDGE_PLUGIN_DIR,
    BRIDGE_PLUGIN_ID,
    HANDSHAKE_ENV,
    NON_NATIVE_DIALOGS_ENV,
    LaunchConfig,
    build_isolated_env,
    build_isolated_settings,
    build_launch_command,
)
from harness.bridge_client import DEFAULT_TAB_BAR_LOCATOR, BridgeClient, BridgeError
from harness.mcp_client import McpError, McpHttpClient, McpStdioClient


class _MockBridgeServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        self.rpc_handler = handler
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _MockBridgeHandler)


class _MockBridgeHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        req = json.loads(raw.decode("utf-8"))
        server = self.server
        assert isinstance(server, _MockBridgeServer)
        with server.lock:
            server.requests.append(req)
        resp = server.rpc_handler(req)
        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
        self.wfile.flush()


def _start_mock_bridge(
    handler: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[_MockBridgeServer, threading.Thread]:
    server = _MockBridgeServer(handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server: socketserver.BaseServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def test_build_isolated_settings_defaults_and_deep_merge(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    defaults = build_isolated_settings(logs_dir)
    assert defaults == {
        "version": 2,
        "auto_check_updates": False,
        "auto_connect": False,
        "logs_dir": str(logs_dir),
        "agent": {
            "mcp_auto_start": True,
            "mcp_port": 0,
            "desktop_notifications": False,
        },
    }

    overrides: dict[str, Any] = {
        "theme": "day",
        "agent": {"mcp_auto_start": False},
    }
    merged = build_isolated_settings(logs_dir, overrides)
    assert merged["theme"] == "day"
    assert merged["agent"] == {
        "mcp_auto_start": False,
        "mcp_port": 0,
        "desktop_notifications": False,
    }
    assert overrides == {"theme": "day", "agent": {"mcp_auto_start": False}}
    assert defaults["agent"]["mcp_auto_start"] is True


def test_build_isolated_env_isolates_paths_and_flags(tmp_path: Path) -> None:
    case_dir = tmp_path / "case"
    handshake = case_dir / "handshake.json"
    studio_dir = tmp_path / "studio"
    other_py = tmp_path / "other"

    base_env = {
        "PATH": "/usr/bin",
        "PYTHONPATH": str(other_py),
        "NULZ_MCP_URL": "http://127.0.0.1:47821",
        "NULZ_MCP_TOKEN": "should-not-leak",
        "NULZ_ROM_DEFS_PATH": "/host/rom/defs",
        "NULZ_VERSION": "9.9.9",
        "NULZ_E2E_WAIT_PLUGINS": "1",
        NON_NATIVE_DIALOGS_ENV: "1",
    }

    env = build_isolated_env(
        case_dir,
        handshake,
        non_native_dialogs=True,
        qpa_platform="offscreen",
        studio_dir=studio_dir,
        extra_env={"CUSTOM_FLAG": "yes", "NULZ_E2E_WAIT_PLUGINS": "0"},
        base_env=base_env,
    )
    assert env["HOME"] == str(case_dir / "home")
    assert env["USERPROFILE"] == str(case_dir / "home")
    assert env["XDG_CONFIG_HOME"] == str(case_dir / "config")
    assert env["XDG_CACHE_HOME"] == str(case_dir / "cache")
    assert env["XDG_DATA_HOME"] == str(case_dir / "data")
    assert env["APPDATA"] == str(case_dir / "appdata")
    assert env["LOCALAPPDATA"] == str(case_dir / "localappdata")
    assert env[HANDSHAKE_ENV] == str(handshake)
    assert env[NON_NATIVE_DIALOGS_ENV] == "1"
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["CUSTOM_FLAG"] == "yes"
    assert env["NULZ_E2E_WAIT_PLUGINS"] == "0"
    assert env["PYTHONPATH"] == f"{studio_dir}{os.pathsep}{other_py}"
    assert "NULZ_MCP_URL" not in env
    assert "NULZ_MCP_TOKEN" not in env
    assert "NULZ_ROM_DEFS_PATH" not in env
    assert "NULZ_VERSION" not in env

    native_env = build_isolated_env(
        case_dir,
        handshake,
        non_native_dialogs=False,
        qpa_platform=None,
        studio_dir=None,
        base_env=base_env,
    )
    assert NON_NATIVE_DIALOGS_ENV not in native_env
    assert "NULZ_E2E_WAIT_PLUGINS" not in native_env
    assert "NULZ_ROM_DEFS_PATH" not in native_env
    assert "NULZ_VERSION" not in native_env
    assert "QT_QPA_PLATFORM" not in native_env


def test_build_launch_command_source_binary_and_omit_log_file(tmp_path: Path) -> None:
    case_dir = tmp_path / "case"
    settings_path = case_dir / "config" / "settings.json"
    log_file = case_dir / "studio.log"
    extra_dir = tmp_path / "extra-plugins"

    source_cfg = LaunchConfig(
        case_dir=case_dir,
        studio_python=Path("/opt/py/bin/python"),
        demo=True,
        no_auto_connect=True,
        pass_log_file=True,
        extra_plugin_dirs=(extra_dir,),
        extra_enabled_plugins=("example.extra",),
        extra_args=("--replay-loop",),
    )
    cmd = build_launch_command(source_cfg, settings_path, log_file)
    assert cmd == [
        "/opt/py/bin/python",
        "-m",
        "nulz",
        "--settings",
        str(settings_path),
        "--log-file",
        str(log_file),
        "--demo",
        "--no-auto-connect",
        "--plugin-dir",
        str(BRIDGE_PLUGIN_DIR),
        "--enable-plugin",
        BRIDGE_PLUGIN_ID,
        "--plugin-dir",
        str(extra_dir),
        "--enable-plugin",
        "example.extra",
        "--replay-loop",
    ]

    bin_cfg = LaunchConfig(
        case_dir=case_dir,
        studio_bin=Path("/Applications/nulz.app/Contents/MacOS/nulz"),
        demo=False,
        no_auto_connect=False,
        pass_log_file=False,
    )
    bin_cmd = build_launch_command(bin_cfg, settings_path, log_file)
    assert bin_cmd == [
        "/Applications/nulz.app/Contents/MacOS/nulz",
        "--settings",
        str(settings_path),
        "--plugin-dir",
        str(BRIDGE_PLUGIN_DIR),
        "--enable-plugin",
        BRIDGE_PLUGIN_ID,
    ]
    assert "--log-file" not in bin_cmd
    assert "--demo" not in bin_cmd
    assert "--no-auto-connect" not in bin_cmd


def test_bridge_client_rpc_success_error_and_async_dispatch(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake"

    def _handler(req: dict[str, Any]) -> dict[str, Any]:
        if req["token"] != "secret-token":
            return {
                "id": req["id"],
                "ok": False,
                "error": {"code": "unauthorized", "message": "bad token", "details": {}},
            }
        method = req["method"]
        if method == "ping":
            return {"id": req["id"], "ok": True, "result": {"pong": True}}
        if method == "boom":
            return {
                "id": req["id"],
                "ok": False,
                "error": {
                    "code": "not_found",
                    "message": "widget missing",
                    "details": {"locator": {"e2e_id": "missing"}},
                },
            }
        if method == "screenshot":
            return {
                "id": req["id"],
                "ok": True,
                "result": {"png_base64": base64.b64encode(png_bytes).decode("ascii")},
            }
        return {"id": req["id"], "ok": True, "result": {"echo": req["params"]}}

    server, thread = _start_mock_bridge(_handler)
    try:
        host, port = server.server_address
        client = BridgeClient(str(host), int(port), "secret-token", timeout=5.0)
        assert client.ping() == {"pong": True}

        res = client.click(
            {"e2e_id": "shell.btn.channels"},
            pos=(12, 34),
            modifiers=("ctrl",),
            splitter_handle_index=1,
            async_dispatch=True,
        )
        assert res["echo"]["pos"] == [12, 34]
        assert res["echo"]["modifiers"] == ["ctrl"]
        assert res["echo"]["splitter_handle_index"] == 1

        tab_res = client.click_tab(text="Log", async_dispatch=True)
        assert tab_res["echo"]["locator"] == DEFAULT_TAB_BAR_LOCATOR
        assert tab_res["echo"]["text"] == "Log"

        dbc_path = tmp_path / "sample.dbc"
        dlg_res = client.dialog_action(
            "set_file",
            button="Open",
            file_path=dbc_path,
            color="#ff2288",
            accept=True,
            locator={"e2e_id": "dialog.file"},
            async_dispatch=True,
        )
        assert dlg_res["echo"] == {
            "action": "set_file",
            "button": "Open",
            "file_path": str(dbc_path),
            "color": "#ff2288",
            "accept": True,
            "locator": {"e2e_id": "dialog.file"},
        }

        list_res = client.select_list_item(
            {"e2e_id": "dialog.channels.tree"},
            text_contains="RPM",
            user_data="eng.rpm",
            column=2,
            double_click=True,
            expand=False,
            async_dispatch=True,
        )
        assert list_res["echo"] == {
            "locator": {"e2e_id": "dialog.channels.tree"},
            "column": 2,
            "click": True,
            "double_click": True,
            "expand": False,
            "text_contains": "RPM",
            "user_data": "eng.rpm",
        }

        combo_res = client.select_combo(
            {"e2e_id": "combo"},
            data=None,
            emit_activated=False,
        )
        assert combo_res["echo"] == {
            "locator": {"e2e_id": "combo"},
            "emit_activated": False,
            "data": None,
        }

        drag_res = client.mouse_drag(
            {"e2e_id": "split.main"},
            dx=24,
            dy=-4,
            splitter_handle_index=1,
        )
        assert drag_res["echo"]["splitter_handle_index"] == 1
        assert drag_res["echo"]["dx"] == 24
        assert drag_res["echo"]["dy"] == -4

        act_res = client.trigger_action(e2e_id="menu.file.save", strict=True, force=True)
        assert act_res["echo"] == {
            "e2e_id": "menu.file.save",
            "strict": True,
            "force": True,
        }

        close_res = client.close_window(force=True, async_dispatch=True)
        assert close_res["echo"] == {"force": True}

        size_res = client.set_window_size(1440, 900, x=10, y=20)
        assert size_res["echo"] == {"width": 1440, "height": 900, "x": 10, "y": 20}

        size_min_res = client.set_window_size(1280, 720)
        assert size_min_res["echo"] == {"width": 1280, "height": 720}

        clear_res = client.clear_focus()
        assert clear_res["echo"] == {}

        shot_path = tmp_path / "shots" / "cap.png"
        client.screenshot(output_path=shot_path)
        assert shot_path.read_bytes() == png_bytes

        with pytest.raises(BridgeError) as exc_info:
            client.call("boom")
        assert exc_info.value.code == "not_found"
        assert exc_info.value.message == "widget missing"
        assert exc_info.value.details == {"locator": {"e2e_id": "missing"}}

        with server.lock:
            click_req = next(r for r in server.requests if r["method"] == "click")
            assert click_req["async_dispatch"] is True
            assert click_req["token"] == "secret-token"
            assert click_req["timeout_s"] == 5.0
            tab_req = next(r for r in server.requests if r["method"] == "click_tab")
            assert tab_req["async_dispatch"] is True
            assert tab_req["timeout_s"] == 5.0
            dlg_req = next(r for r in server.requests if r["method"] == "dialog_action")
            assert dlg_req["async_dispatch"] is True
            assert dlg_req["timeout_s"] == 5.0
            list_req = next(r for r in server.requests if r["method"] == "select_list_item")
            assert list_req["async_dispatch"] is True
            close_req = next(r for r in server.requests if r["method"] == "close_window")
            assert close_req["async_dispatch"] is True
            assert close_req["timeout_s"] == 5.0
            size_reqs = [r for r in server.requests if r["method"] == "set_window_size"]
            assert [r["params"] for r in size_reqs] == [
                {"width": 1440, "height": 900, "x": 10, "y": 20},
                {"width": 1280, "height": 720},
            ]
            clear_req = next(r for r in server.requests if r["method"] == "clear_focus")
            assert clear_req["params"] == {}
            assert all(r["timeout_s"] == 5.0 for r in server.requests)

        with pytest.raises(ValueError, match="text, index, or data"):
            client.select_combo({"e2e_id": "combo"})
        with pytest.raises(ValueError, match="text, text_contains, row, or user_data"):
            client.select_list_item({"e2e_id": "list"})
        with pytest.raises(ValueError, match="e2e_id, action_key, or text"):
            client.trigger_action()

        bad_client = BridgeClient(str(host), int(port), "wrong-token", timeout=5.0)
        with pytest.raises(BridgeError) as auth_err:
            bad_client.ping()
        assert auth_err.value.code == "unauthorized"
    finally:
        _stop_server(server, thread)


def test_bridge_client_resolves_relative_paths_against_client_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nrelative"
    monkeypatch.chdir(tmp_path)

    def _handler(req: dict[str, Any]) -> dict[str, Any]:
        if req["method"] == "screenshot":
            return {
                "id": req["id"],
                "ok": True,
                "result": {"png_base64": base64.b64encode(png_bytes).decode("ascii")},
            }
        return {"id": req["id"], "ok": True, "result": {"echo": req["params"]}}

    server, thread = _start_mock_bridge(_handler)
    try:
        host, port = server.server_address
        client = BridgeClient(str(host), int(port), "secret-token", timeout=5.0)

        client.screenshot(output_path="rel_shots/cap.png")
        client.dialog_action("set_file", file_path="rel_data/sample.dbc")

        expected_shot = os.path.abspath("rel_shots/cap.png")
        expected_file = os.path.abspath("rel_data/sample.dbc")

        with server.lock:
            shot_req = next(r for r in server.requests if r["method"] == "screenshot")
            dlg_req = next(r for r in server.requests if r["method"] == "dialog_action")

        assert os.path.isabs(shot_req["params"]["output_path"])
        assert shot_req["params"]["output_path"] == expected_shot
        assert os.path.isabs(dlg_req["params"]["file_path"])
        assert dlg_req["params"]["file_path"] == expected_file
        assert (tmp_path / "rel_shots" / "cap.png").read_bytes() == png_bytes
    finally:
        _stop_server(server, thread)


def test_bridge_client_wait_helpers() -> None:
    counters = {"appear": 0, "gone": 0, "modal": 0}

    def _handler(req: dict[str, Any]) -> dict[str, Any]:
        method = req["method"]
        params = req["params"]
        if method == "query":
            e2e_id = params["locator"].get("e2e_id")
            if e2e_id == "will.appear":
                counters["appear"] += 1
                matches = [{"e2e_id": "will.appear"}] if counters["appear"] >= 3 else []
                return {"id": req["id"], "ok": True, "result": {"matches": matches}}
            if e2e_id == "will.disappear":
                counters["gone"] += 1
                matches = [{"e2e_id": "will.disappear"}] if counters["gone"] < 3 else []
                return {"id": req["id"], "ok": True, "result": {"matches": matches}}
            if e2e_id == "stuck":
                return {"id": req["id"], "ok": True, "result": {"matches": [{"e2e_id": "stuck"}]}}
            return {"id": req["id"], "ok": True, "result": {"matches": []}}
        if method == "get_state":
            counters["modal"] += 1
            modal = (
                {"e2e_id": "dialog.settings", "class_name": "SettingsDialog"}
                if counters["modal"] == 2
                else None
            )
            return {"id": req["id"], "ok": True, "result": {"active_modal": modal}}
        return {"id": req["id"], "ok": True, "result": {}}

    server, thread = _start_mock_bridge(_handler)
    try:
        host, port = server.server_address
        client = BridgeClient(str(host), int(port), "tok", timeout=5.0)

        match = client.wait_for({"e2e_id": "will.appear"}, timeout=2.0, poll_interval=0.01)
        assert match == {"e2e_id": "will.appear"}

        client.wait_gone({"e2e_id": "will.disappear"}, timeout=2.0, poll_interval=0.01)

        modal = client.wait_for_modal(e2e_id="dialog.settings", timeout=2.0)
        assert modal["class_name"] == "SettingsDialog"
        client.wait_for_no_modal(timeout=2.0)

        with pytest.raises(TimeoutError, match=r"never\.there"):
            client.wait_for({"e2e_id": "never.there"}, timeout=0.08, poll_interval=0.02)

        with pytest.raises(TimeoutError, match="stuck"):
            client.wait_gone({"e2e_id": "stuck"}, timeout=0.08, poll_interval=0.02)
    finally:
        _stop_server(server, thread)


def test_mcp_http_client_and_stdio_client(tmp_path: Path) -> None:
    expected_token = "mcp-test-bearer-token-123456"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _write(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path != "/health":
                self._write(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            authed = self.headers.get("Authorization") == f"Bearer {expected_token}"
            body: dict[str, Any] = {"status": "ok"}
            if authed:
                body["tools"] = 1
            self._write(HTTPStatus.OK, body)

        def do_POST(self) -> None:
            if self.path != "/mcp":
                self._write(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                self._write(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            method = req["method"]
            if method == "initialize":
                self._write(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {"protocolVersion": req["params"]["protocolVersion"]},
                    },
                )
            elif method == "tools/list":
                self._write(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {"tools": [{"name": "ping_tool"}]},
                    },
                )
            elif method == "tools/call":
                self._write(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "content": [{"type": "text", "text": "ok"}],
                            "isError": False,
                        },
                    },
                )
            else:
                self._write(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "error": {"code": -32601, "message": f"unknown {method}"},
                    },
                )

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = httpd.server_address
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "mcp-runtime.json").write_text(
            json.dumps({"url": f"http://{host}:{port}"}), encoding="utf-8"
        )
        (config_dir / "mcp-auth.json").write_text(
            json.dumps({"token": expected_token}), encoding="utf-8"
        )

        client = McpHttpClient(config_dir, timeout=5.0)
        assert client.health(authenticated=False) == {"status": "ok"}
        assert client.health(authenticated=True) == {"status": "ok", "tools": 1}
        assert client.initialize()["protocolVersion"] == "2025-06-18"
        assert client.list_tools() == [{"name": "ping_tool"}]
        assert client.call_tool("ping_tool", {"x": 1})["isError"] is False

        with pytest.raises(McpError) as rpc_err:
            client.call_rpc("does/not/exist")
        assert rpc_err.value.code == -32601

        unauth_client = McpHttpClient(config_dir, token="bad", timeout=5.0)
        with pytest.raises(McpError) as http_err:
            unauth_client.list_tools()
        assert http_err.value.status == 401
    finally:
        _stop_server(httpd, thread)

    fake_stdio = tmp_path / "fake_stdio.py"
    fake_stdio.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    resp = {'jsonrpc': '2.0', 'id': msg['id'], 'result': {'echo': msg['method']}}",
                "    sys.stdout.write(json.dumps(resp) + '\\n')",
                "    sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with McpStdioClient([sys.executable, str(fake_stdio)], timeout=5.0) as proc:
        assert proc.initialize() == {"echo": "initialize"}
        t0 = time.monotonic()
        assert proc.request("ping") == {"echo": "ping"}
        assert time.monotonic() - t0 < 3.0


def test_mcp_stdio_skips_notifications_and_raises_null_id_error(tmp_path: Path) -> None:
    fake_notif = tmp_path / "fake_stdio_notif.py"
    fake_notif.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    notif = {'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'info'}}",
                "    null_frame = {'jsonrpc': '2.0', 'id': None, 'result': {'ignored': True}}",
                "    resp = {'jsonrpc': '2.0', 'id': msg['id'], 'result': {'echo': msg['method']}}",
                "    for frame in (notif, null_frame, resp):",
                "        sys.stdout.write(json.dumps(frame) + '\\n')",
                "    sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with McpStdioClient([sys.executable, str(fake_notif)], timeout=5.0) as proc:
        assert proc.request("ping") == {"echo": "ping"}

    fake_err = tmp_path / "fake_stdio_err.py"
    fake_err.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    _ = json.loads(line)",
                "    resp = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}",
                "    sys.stdout.write(json.dumps(resp) + '\\n')",
                "    sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with McpStdioClient([sys.executable, str(fake_err)], timeout=5.0) as proc:
        with pytest.raises(McpError, match="Parse error") as err_info:
            proc.request("ping")
        assert err_info.value.code == -32700
