"""E2E tests for MCP HTTP security, agent grants, read-only turns, CAN tools, and freeze frames."""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import shlex
import socket
import sys
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent._win32_build import ensure_win32_launcher_exe, format_launch_file
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_NO_HW_LO_PLUGIN_ID = "nulz.e2e.no_hw_listen_only"
_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"
_FLASH_DELAY_ENV = "NULZ_E2E_FLASH_DELAY_MS"
_PROBE_STATE_ENV = "NULZ_E2E_PROBE_STATE"
_PROBE_RELEASE_ENV = "NULZ_E2E_PROBE_RELEASE"
_MAX_BODY_BYTES = 10 * 1024 * 1024
_VIN_ASCII = "NULZE2EVIRTUAL001"

_NO_HW_LO_PLUGIN_SOURCE = '''"""Test-only transport plugin without hardware listen-only support."""

from __future__ import annotations

from nulz_studio_sdk import (
    DiscoveredDevice,
    PluginManifest,
    TransportCapabilities,
    TransportConfig,
    TransportError,
    TransportProvider,
)


class _NoHwListenOnlyTransport(TransportProvider):
    provider_id = "e2e-no-hw-lo"
    display_name = "E2E No-HW-ListenOnly Transport"
    kind = "can"
    capabilities = TransportCapabilities(can_frames=True, raw_tx=True, listen_only=False)

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("virtual",)

    def discover(self) -> list[DiscoveredDevice]:
        return []

    def open(self, config: TransportConfig) -> object:
        del config
        raise TransportError("e2e-no-hw-lo does not open real hardware")


class _NoHwListenOnlyPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.no_hw_listen_only",
        name="E2E No-HW Listen-Only Probe",
        version="0.1.0",
        api_version="1.0",
        description="Test-only transport lacking hardware listen-only support.",
        capabilities=("transport",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: object) -> None:
        ctx.register_transport(_NoHwListenOnlyTransport())  # type: ignore[attr-defined]


def create_plugin() -> _NoHwListenOnlyPlugin:
    return _NoHwListenOnlyPlugin()
'''

_PROBE_CLI_SCRIPT = """#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _arg_value(argv: list[str], flag: str) -> str:
    prefix = f"{flag}="
    for idx, tok in enumerate(argv):
        if tok == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if tok.startswith(prefix):
            return tok[len(prefix) :]
    return ""


def _emit(payload: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\\n")
    sys.stdout.flush()


def _load_mcp(argv: list[str]) -> tuple[str, str]:
    raw_path = _arg_value(argv, "--mcp-config")
    cfg = Path(raw_path) if raw_path else None
    doc = json.loads(cfg.read_text(encoding="utf-8")) if cfg and cfg.is_file() else {}
    srv = (doc.get("mcpServers") or {}).get("nulz") if isinstance(doc, dict) else None
    if not isinstance(srv, dict):
        return "", ""
    hdrs = srv.get("headers") if isinstance(srv.get("headers"), dict) else {}
    auth = str(hdrs.get("Authorization") or "").strip()
    parts = auth.split(None, 1)
    token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
    return str(srv.get("url") or "").strip(), token


def main() -> int:
    argv = sys.argv[1:]
    url, token = _load_mcp(argv)
    state_path = Path(os.environ["NULZ_E2E_PROBE_STATE"])
    release_path = Path(os.environ["NULZ_E2E_PROBE_RELEASE"])
    sid = "probe-claude-1"
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mtype = msg.get("type")
        if mtype == "control_request":
            req = msg.get("request") or {}
            subtype = str(req.get("subtype") or "")
            if subtype == "initialize":
                body: dict[str, object] = {"capabilities": {}}
            elif subtype == "supported_models":
                body = {
                    "models": [
                        {
                            "value": "probe-1",
                            "displayName": "Probe 1",
                            "contextWindow": 128000,
                            "supportedEfforts": ["low"],
                        }
                    ]
                }
            else:
                return 0
            _emit(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": msg.get("request_id"),
                        "response": body,
                    },
                }
            )
            continue
        if mtype != "user":
            continue
        raw_msg = msg.get("message")
        content = str(raw_msg.get("content") if isinstance(raw_msg, dict) else "")
        if "Generate a concise 2-5 word" in content or not url:
            _emit(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": sid,
                    "result": "Probe Title",
                    "usage": {"input_tokens": 10, "output_tokens": 5, "context_window": 128000},
                }
            )
            continue
        if not release_path.exists():
            rec = {"url": url, "token": token, "ts": time.time(), "prompt": content}
            tmp = state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec), encoding="utf-8")
            tmp.replace(state_path)
            deadline = time.monotonic() + 20.0
            while not release_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
        reply = "PROBE_TURN_DONE"
        _emit(
            {
                "type": "stream_event",
                "session_id": sid,
                "event": {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": reply},
                },
            }
        )
        _emit(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": sid,
                "result": reply,
                "usage": {"input_tokens": 20, "output_tokens": 10, "context_window": 128000},
            }
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _write_probe_cli_wrapper(dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    script_path = dest_dir / "probe_cli.py"
    script_path.write_text(_PROBE_CLI_SCRIPT, encoding="utf-8", newline="\n")
    py_exe = sys.executable
    if sys.platform == "win32":
        launcher_exe = ensure_win32_launcher_exe()
        wrapper = dest_dir / "probe-claude.exe"
        wrapper.write_bytes(launcher_exe.read_bytes())
        launch_file = dest_dir / "probe-claude.launch"
        launch_file.write_bytes(format_launch_file(py_exe, script_path).encode("utf-8"))
        return wrapper
    wrapper = dest_dir / "probe-claude"
    wrapper.write_text(
        f'#!/bin/sh\nexec {shlex.quote(py_exe)} {shlex.quote(str(script_path))} "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    wrapper.chmod(0o755)
    return wrapper


def _write_no_hw_lo_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_no_hw_lo"
    pkg_dir = pack_dir / "e2e_no_hw_lo"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_NO_HW_LO_PLUGIN_ID}"\n'
        'name = "E2E No-HW Listen-Only Probe"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_no_hw_lo:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["transport"]\n'
        'description = "Test-only transport without hardware listen-only support."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(_NO_HW_LO_PLUGIN_SOURCE, encoding="utf-8", newline="\n")
    return plugin_root


def _read_auth_token(config_dir: Path) -> str:
    doc = json.loads((config_dir / "mcp-auth.json").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    token = doc.get("token")
    assert isinstance(token, str)
    return str(token).strip()


def _raw_http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _raw_http_post_no_content_length(
    base_url: str,
    path: str,
    token: str,
    *,
    timeout: float = 5.0,
) -> int:
    parsed = urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    req = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Authorization: Bearer {token}\r\n"
        "Content-Type: application/json\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(req)
        data = b""
        while b"\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    first_line = data.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    parts = first_line.split()
    assert len(parts) >= 2 and parts[1].isdigit(), f"Unexpected HTTP status line: {first_line!r}"
    return int(parts[1])


def _rpc_post(
    endpoint_url: str,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    req_id: int = 1,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(
        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        separators=(",", ":"),
    ).encode("utf-8")
    status, _hdrs, raw = _raw_http_request(
        endpoint_url,
        "POST",
        urlsplit(endpoint_url).path,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        },
        body=body,
    )
    return status, json.loads(raw.decode("utf-8"))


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


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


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


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _call_with_can_confirm(
    mcp: McpHttpClient,
    client: BridgeClient,
    tool: str,
    arguments: dict[str, Any],
    *,
    button_ui_id: str,
) -> dict[str, Any]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(mcp.call_tool, tool, arguments)
        deadline = time.monotonic() + 15.0
        while True:
            if future.done():
                raise AssertionError(
                    f"{tool} completed without opening dialog.can_confirm: {future.result()!r}"
                )
            modal = client.get_state().get("active_modal")
            if isinstance(modal, dict) and modal.get("ui_id") == "dialog.can_confirm":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for dialog.can_confirm during {tool}; last_modal={modal!r}"
                )
            time.sleep(0.05)
        if button_ui_id == "dialog.can_confirm.approve_session_btn":
            btn_info = client.get_widget_info({"ui_id": button_ui_id})
            assert btn_info.get("enabled") is True, (
                f"Expected session grant button enabled: {btn_info!r}"
            )
        client.click({"ui_id": button_ui_id})
        client.wait_for_no_modal(timeout=10.0)
        return future.result(timeout=20.0)


def test_http_mcp_security_auth_errors_and_token_rotation(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True, no_auto_connect=True)
    client = session.client
    try:
        state = client.wait_for_state(
            lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
            timeout=15.0,
            description="MCP server ready",
        )
        base_url = str(state["mcp_url"]).rstrip("/")
        base_url = base_url.removesuffix("/mcp")
        valid_token = _read_auth_token(session.config_dir)
        auth_hdr = {"Authorization": f"Bearer {valid_token}"}
        rpc_ping = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'

        # 401 on missing or wrong bearer token across /mcp and /agent-mcp/dashboard
        for path in ("/mcp", "/agent-mcp/dashboard"):
            for method in ("POST", "GET", "DELETE"):
                body = rpc_ping if method == "POST" else None
                for bad_hdrs in (
                    {"Content-Type": "application/json", "Content-Length": str(len(rpc_ping))}
                    if method == "POST"
                    else {},
                    {
                        "Authorization": "Bearer wrong-token-value",
                        **(
                            {
                                "Content-Type": "application/json",
                                "Content-Length": str(len(rpc_ping)),
                            }
                            if method == "POST"
                            else {}
                        ),
                    },
                ):
                    st, _h, _raw = _raw_http_request(
                        base_url, method, path, headers=bad_hdrs, body=body
                    )
                    assert st == 401, (
                        f"Expected 401 for {method} {path} hdrs={bad_hdrs!r}, got {st}"
                    )

        # 405 on GET /mcp, 204 on DELETE /mcp
        st_get, hdrs_get, _raw = _raw_http_request(base_url, "GET", "/mcp", headers=auth_hdr)
        assert st_get == 405
        assert "POST" in hdrs_get.get("allow", "") and "DELETE" in hdrs_get.get("allow", "")

        st_del, _hdrs_del, _raw = _raw_http_request(base_url, "DELETE", "/mcp", headers=auth_hdr)
        assert st_del == 204

        # 411 when Content-Length header is omitted
        st_411 = _raw_http_post_no_content_length(base_url, "/mcp", valid_token)
        assert st_411 == 411

        # 413 when declared payload exceeds MAX_BODY_BYTES (server checks length before reading)
        st_413, _h, _raw = _raw_http_request(
            base_url,
            "POST",
            "/mcp",
            headers={
                **auth_hdr,
                "Content-Type": "application/json",
                "Content-Length": str(_MAX_BODY_BYTES + 1),
            },
            body=b"",
        )
        assert st_413 == 413

        # 400 on invalid JSON and on non-standard JSON constants (NaN / Infinity)
        for bad_body in (
            b"{not valid json",
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":Infinity}}',
        ):
            st_400, _h, raw_400 = _raw_http_request(
                base_url,
                "POST",
                "/mcp",
                headers={
                    **auth_hdr,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(bad_body)),
                },
                body=bad_body,
            )
            assert st_400 == 400, f"Expected 400 for body={bad_body!r}, got {st_400}"
            parsed_err = json.loads(raw_400.decode("utf-8"))
            assert parsed_err["error"]["code"] == -32700

        # Token rotation via ExternalAgentDialog
        _open_agent_chat_dock(session)
        client.click({"ui_id": "dock.agent_chat.mcp_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.external_agent")

        # Declining rotation keeps the original token valid
        client.click({"ui_id": "dialog.external_agent.rotate_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="No")
        client.wait_for_modal(ui_id="dialog.external_agent")
        assert _read_auth_token(session.config_dir) == valid_token

        # Confirming rotation invalidates the old token immediately and writes a new one
        client.click({"ui_id": "dialog.external_agent.rotate_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.external_agent")

        new_token = _read_auth_token(session.config_dir)
        assert new_token != valid_token
        assert (session.config_dir / "mcp-runtime.json").is_file()

        st_old, _old_body = _rpc_post(f"{base_url}/mcp", valid_token, "ping")
        assert st_old == 401

        st_new, new_body = _rpc_post(f"{base_url}/mcp", new_token, "ping")
        assert st_new == 200
        assert "result" in new_body

        st_health, _h, raw_health = _raw_http_request(
            base_url,
            "GET",
            "/health",
            headers={"Authorization": f"Bearer {new_token}"},
        )
        assert st_health == 200
        assert json.loads(raw_health.decode("utf-8"))["tools"] > 0

        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)


def test_agent_mcp_grant_lifecycle_and_read_only_enforcement(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    probe_state = tmp_path / "probe_state.json"
    probe_release = tmp_path / "probe_release.flag"
    wrapper = _write_probe_cli_wrapper(tmp_path / "bin")
    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        settings_overrides={
            "agent": {
                "engine": "claude",
                "cli_paths": {"claude": str(wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": False,
            }
        },
        extra_env={
            _PROBE_STATE_ENV: str(probe_state),
            _PROBE_RELEASE_ENV: str(probe_release),
        },
    )
    client = session.client
    try:
        _open_agent_chat_dock(session)

        # Turn 1: standard read-write turn held open while probing /agent-mcp/*
        client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "probe active grant")
        client.click({"ui_id": "dock.agent_chat.send_btn"})
        _wait_until(probe_state.is_file, timeout=15.0, description="probe CLI wrote grant info")
        info = json.loads(probe_state.read_text(encoding="utf-8"))
        dash_url = str(info["url"])
        grant_token = str(info["token"])
        base_url = dash_url.rsplit("/agent-mcp/", 1)[0]
        grant_hdr = {"Authorization": f"Bearer {grant_token}"}

        assert dash_url.endswith("/agent-mcp/dashboard")

        # 404 on unknown server name, 405 on GET, 204 on DELETE, 200 on active tools/call
        st_404_get, _h, _raw = _raw_http_request(
            base_url, "GET", "/agent-mcp/nonexistent_server", headers=grant_hdr
        )
        assert st_404_get == 404

        st_404_post, _body = _rpc_post(
            f"{base_url}/agent-mcp/nonexistent_server", grant_token, "ping"
        )
        assert st_404_post == 404

        st_405, hdrs_405, _raw = _raw_http_request(
            base_url, "GET", "/agent-mcp/dashboard", headers=grant_hdr
        )
        assert st_405 == 405
        assert "POST" in hdrs_405.get("allow", "") and "DELETE" in hdrs_405.get("allow", "")

        st_active, active_res = _rpc_post(
            dash_url,
            grant_token,
            "tools/call",
            {"name": "get_dashboard_state", "arguments": {"section": "summary"}},
        )
        assert st_active == 200
        _parse_tool_payload(active_res["result"])

        st_del, _h, _raw = _raw_http_request(
            base_url, "DELETE", "/agent-mcp/dashboard", headers=grant_hdr
        )
        assert st_del == 204

        # Release Turn 1 and wait for grant deactivation (grants.is_active == False)
        probe_release.write_text("ok\n", encoding="utf-8")
        _wait_until(lambda: _is_chat_idle(session), timeout=15.0, description="Turn 1 finished")

        # 403 when no agent turn grant is active
        st_403, _body_403 = _rpc_post(
            dash_url,
            grant_token,
            "tools/call",
            {"name": "get_dashboard_state", "arguments": {"section": "summary"}},
        )
        assert st_403 == 403

        # Turn 2: /debug read-only turn blocks mutating tools on /agent-mcp/dashboard
        probe_state.unlink(missing_ok=True)
        probe_release.unlink(missing_ok=True)
        client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "/debug probe read only")
        client.click({"ui_id": "dock.agent_chat.send_btn"})
        _wait_until(probe_state.is_file, timeout=15.0, description="probe CLI entered /debug turn")
        ro_info = json.loads(probe_state.read_text(encoding="utf-8"))
        ro_url = str(ro_info["url"])
        ro_token = str(ro_info["token"])

        st_list, list_res = _rpc_post(ro_url, ro_token, "tools/list")
        assert st_list == 200
        listed_names = {t["name"] for t in list_res["result"]["tools"]}
        assert "get_dashboard_state" in listed_names
        assert "manage_tabs" not in listed_names

        st_write, write_res = _rpc_post(
            ro_url,
            ro_token,
            "tools/call",
            {"name": "manage_tabs", "arguments": {"action": "create", "name": "BlockedTab"}},
        )
        assert st_write == 200
        err_text = _tool_error_text(write_res["result"])
        assert "read-only" in err_text.lower()

        st_read, read_res = _rpc_post(
            ro_url,
            ro_token,
            "tools/call",
            {"name": "get_dashboard_state", "arguments": {"section": "connection"}},
        )
        assert st_read == 200
        assert _parse_tool_payload(read_res["result"])["section"] == "connection"

        probe_release.write_text("ok\n", encoding="utf-8")
        _wait_until(
            lambda: _is_chat_idle(session), timeout=15.0, description="/debug turn finished"
        )
    finally:
        probe_release.write_text("ok\n", encoding="utf-8")
        _dismiss_active_modal_if_any(session)


def test_can_mcp_tools_connection_monitor_tx_isotp_and_diagnostics(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    no_hw_lo_dir = _write_no_hw_lo_plugin(tmp_path / "plugins")
    flash_readback = tmp_path / "flash_guard_read.bin"

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR, no_hw_lo_dir),
            extra_enabled_plugins=(_ECU_PACK_ID, _NO_HW_LO_PLUGIN_ID),
            extra_env={
                _ECU_ADDR_ENV: ecu.address,
                _FLASH_DELAY_ENV: "80",
            },
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500_000,
                    "listen_only": True,
                }
            },
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            # 1. discover_can_adapters
            disc = _parse_tool_payload(mcp.call_tool("discover_can_adapters"))
            assert disc["action"] == "discover_adapters"
            provider_ids = {p["provider_id"] for p in disc["providers"]}
            assert "e2e-virtual-can" in provider_ids
            assert any(
                d["provider_id"] == "e2e-virtual-can" and d["channel"] == ecu.address
                for d in disc["devices"]
            )

            # 2. control_can_connection: hardware_listen_only=False forces confirmation even when
            # listen_only=True.
            denied_hw_lo = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "control_can_connection",
                    {
                        "action": "connect",
                        "provider": "e2e-no-hw-lo",
                        "interface": "virtual",
                        "channel": "v0",
                        "listen_only": True,
                        "rationale": "Verify non-HW listen-only confirmation gate",
                    },
                    button_ui_id="dialog.can_confirm.deny_btn",
                )
            )
            assert denied_hw_lo["approved"] is False
            assert denied_hw_lo["hardware_listen_only"] is False

            # 3. Passive listen_only=True connect succeeds directly without modal
            conn_lo = _parse_tool_payload(
                mcp.call_tool(
                    "control_can_connection",
                    {
                        "action": "connect",
                        "provider": "e2e-virtual-can",
                        "interface": "virtual-can",
                        "channel": ecu.address,
                        "listen_only": True,
                    },
                )
            )
            assert conn_lo["ok"] is True
            assert conn_lo["listen_only"] is True
            assert conn_lo["hardware_listen_only"] is True

            status_lo = _parse_tool_payload(
                mcp.call_tool("control_can_connection", {"action": "status"})
            )
            assert status_lo["connected"] is True
            assert status_lo["listen_only"] is True
            assert status_lo["control_active"] is False

            # 4. monitor_can_bus: wait, frames, summary on live VirtualECU broadcasts (0x200)
            waited = _parse_tool_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {
                        "mode": "wait",
                        "can_ids": ["0x200"],
                        "direction": "rx",
                        "max_frames": 2,
                        "timeout_s": 5.0,
                    },
                )
            )
            assert waited["matched_count"] >= 1
            assert all(f["can_id_hex"].upper() == "0X200" for f in waited["frames"])

            snap = _parse_tool_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {
                        "mode": "frames",
                        "can_ids": [0x200],
                        "direction": "rx",
                        "max_frames": 10,
                    },
                )
            )
            assert snap["matched_count"] >= 1
            assert all(f["dir"] == "rx" for f in snap["frames"])

            summary = _parse_tool_payload(
                mcp.call_tool("monitor_can_bus", {"mode": "summary", "window_s": 5.0})
            )
            assert any(row["can_id_hex"].upper() == "0X200" for row in summary["ids"])

            # 5. Active ACK reconnect: deny first, then approve once (session grant disabled)
            reconn_deny = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "control_can_connection",
                    {
                        "action": "reconnect",
                        "listen_only": False,
                        "rationale": "Deny active ACK reconnect test",
                    },
                    button_ui_id="dialog.can_confirm.deny_btn",
                )
            )
            assert reconn_deny["approved"] is False

            reconn_ok = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "control_can_connection",
                    {
                        "action": "reconnect",
                        "listen_only": False,
                        "rationale": "Approve active ACK reconnect for TX/ISO-TP test",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert reconn_ok["approved"] is True
            assert reconn_ok["ok"] is True
            assert reconn_ok["listen_only"] is False

            # 6. send_can_frames with expect_response (OBD-II single frame + ISO-TP VIN)
            with ecu.control_client() as ctrl:
                ctrl.clear_tx_log()

            obd_res = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x7E0", "data_hex": "02 01 0C 00 00 00 00 00"}],
                        "rationale": "Read OBD-II RPM and grant 0x7E0 in session",
                        "expect_response": {
                            "can_ids": ["0x7E8"],
                            "timeout_ms": 2000,
                            "max_frames": 4,
                        },
                    },
                    button_ui_id="dialog.can_confirm.approve_session_btn",
                )
            )
            assert obd_res["transmitted"] is True
            assert obd_res["response"]["count"] >= 1
            assert obd_res["response"]["timed_out"] is False
            assert "41 0C" in obd_res["response"]["frames"][0]["data_hex"].upper()

            # Reuses session grant on 0x7E0 for multi-frame ISO-TP VIN read (09 02)
            vin_res = _parse_tool_payload(
                mcp.call_tool(
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x7E0", "data_hex": "02 09 02 00 00 00 00 00"}],
                        "rationale": "Read multi-frame VIN via ISO-TP",
                        "expect_response": {
                            "can_ids": ["0x7E8"],
                            "timeout_ms": 2500,
                            "max_frames": 8,
                            "isotp_reassemble": True,
                            "flow_control_tx_id": "0x7E0",
                        },
                    },
                )
            )
            assert vin_res["used_session_grant"] is True
            isotp = vin_res["response"]["isotp"]
            assert isotp["complete"] is True
            assert isotp["flow_control_sent"] is True
            payload_bytes = bytes.fromhex(isotp["payload_hex"])
            assert _VIN_ASCII.encode("ascii") in payload_bytes

            # Confirm TX direction is captured in monitor_can_bus
            tx_mon = _parse_tool_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {"mode": "frames", "direction": "tx", "can_ids": ["0x7E0"], "max_frames": 10},
                )
            )
            assert tx_mon["matched_count"] >= 2
            assert all(f["dir"] == "tx" for f in tx_mon["frames"])

            # Extended frame, remote frame, and delay_ms
            with ecu.control_client() as ctrl:
                ctrl.clear_tx_log()
            ext_rtr_res = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [
                            {
                                "can_id": "0x18DAF110",
                                "data_hex": "DE AD BE EF",
                                "is_extended_id": True,
                            },
                            {
                                "can_id": "0x322",
                                "is_remote_frame": True,
                                "delay_ms": 25,
                            },
                        ],
                        "rationale": "Verify extended, remote frame, and delay_ms",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert ext_rtr_res["transmitted"] is True
            assert ext_rtr_res["queued_frames"] == 2

            with ecu.control_client() as ctrl:
                _wait_until(
                    lambda: len(ctrl.get_stats()["tx_log"]) >= 2,
                    timeout=5.0,
                    description="VirtualECU received extended and remote frames",
                )
                tx_log = ctrl.get_stats()["tx_log"]
            assert any(
                int(entry["can_id"]) == 0x18DAF110 and entry["is_extended_id"] is True
                for entry in tx_log
            )
            assert any(
                int(entry["can_id"]) == 0x322 and entry["is_remote_frame"] is True
                for entry in tx_log
            )

            # 7. Session TX grants reset on reconnect AND on disconnect
            status_granted = _parse_tool_payload(
                mcp.call_tool("control_can_connection", {"action": "status"})
            )
            assert "0x7E0" in status_granted["granted_tx_ids"]

            reconn_reset = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "control_can_connection",
                    {
                        "action": "reconnect",
                        "listen_only": False,
                        "rationale": "Verify reconnect revokes TX grants",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert "0x7E0" in reconn_reset["revoked_tx_grants"]
            status_after_reconn = _parse_tool_payload(
                mcp.call_tool("control_can_connection", {"action": "status"})
            )
            assert status_after_reconn["granted_tx_ids"] == []

            # Re-grant 0x321 and verify disconnect revokes it
            _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x321", "data_hex": "01020304"}],
                        "rationale": "Grant 0x321 before disconnect check",
                    },
                    button_ui_id="dialog.can_confirm.approve_session_btn",
                )
            )
            disc_res = _parse_tool_payload(
                mcp.call_tool("control_can_connection", {"action": "disconnect"})
            )
            assert disc_res["connected"] is False
            assert "0x321" in disc_res["revoked_tx_grants"]

            # Wait for previous live CAN worker to finish retiring before diagnostic probes.
            _wait_until(
                lambda: (
                    not bool(
                        _parse_tool_payload(mcp.call_tool("list_diagnostic_targets"))["adapter"][
                            "live_bus_busy"
                        ]
                    )
                ),
                timeout=10.0,
                description="adapter idle after disconnect",
            )

            # 8. read_freeze_frame against VirtualECU (OBD-II and UDS)
            obd_ff = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "read_freeze_frame",
                    {
                        "target_id": "core.obd2.standard",
                        "frame_number": 0,
                        "rationale": "Read OBD-II freeze frame snapshot",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert obd_ff["approved"] is True
            assert obd_ff["dtc_code"] == "P0300"
            assert len(obd_ff["fields"]) >= 2

            uds_ff = _parse_tool_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "read_freeze_frame",
                    {
                        "target_id": "e2e.uds.ecu",
                        "dtc_code": "P0300-12",
                        "frame_number": 0,
                        "rationale": "Read UDS freeze frame snapshot",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert uds_ff["approved"] is True
            assert uds_ff["dtc_code"] == "P0300-12"
            assert len(uds_ff["fields"]) >= 1

            # 9. send_can_frames blocked while ECU flashing is active
            client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.select_combo({"ui_id": "dialog.flash.provider"}, data="e2e.uds_flash")
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.read_btn"}).get("enabled")
                ),
                timeout=10.0,
                description="FlashDialog read_btn enabled",
            )
            client.click({"ui_id": "dialog.flash.read_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=flash_readback, accept=True)
            client.wait_for_modal(ui_id="dialog.flash")
            _wait_until(
                lambda: (
                    not bool(
                        client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")
                    )
                ),
                timeout=5.0,
                description="ECU flash read active (close button disabled)",
            )

            blocked_res = mcp.call_tool(
                "send_can_frames",
                {
                    "frames": [{"can_id": "0x321", "data_hex": "0102"}],
                    "rationale": "Should be blocked during active flash",
                },
            )
            assert "flashing is active" in _tool_error_text(blocked_res).lower()

            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.flash.close_btn"}).get("enabled")
                ),
                timeout=20.0,
                description="ECU flash read finished",
            )
            client.click({"ui_id": "dialog.flash.close_btn"})
            client.wait_for_no_modal()
        finally:
            _dismiss_active_modal_if_any(session)
