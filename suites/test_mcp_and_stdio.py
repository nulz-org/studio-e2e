"""E2E tests for nulz studio Streamable HTTP MCP server and --mcp-stdio proxy."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from harness.mcp_client import McpStdioClient

if TYPE_CHECKING:
    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def test_http_mcp_health_initialize_and_workspace_tools(
    studio_session: StudioSession,
) -> None:
    state = studio_session.client.get_state()
    assert state["mcp_running"] is True
    assert isinstance(state["mcp_port"], int) and state["mcp_port"] > 0

    mcp = studio_session.mcp_http()

    unauth_health = mcp.health(authenticated=False)
    assert unauth_health["status"] == "ok"
    assert "url" not in unauth_health

    auth_health = mcp.health(authenticated=True)
    assert auth_health["status"] == "ok"
    assert auth_health["tools"] > 0
    if isinstance(state.get("mcp_url"), str) and state["mcp_url"]:
        assert auth_health["url"].rstrip("/") == state["mcp_url"].rstrip("/")

    init_res = mcp.initialize()
    assert "protocolVersion" in init_res
    assert "serverInfo" in init_res

    tools = mcp.list_tools()
    tool_names = {tool["name"] for tool in tools if isinstance(tool.get("name"), str)}
    assert {
        "get_dashboard_state",
        "get_workspace",
        "list_channels",
        "get_protocol_info",
    } <= tool_names

    ws_state = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "workspace"}))
    assert ws_state["section"] == "workspace"
    assert ws_state["workspace"]["active_tab_id"] == state["active_tab_id"]

    ws_full = _parse_tool_payload(mcp.call_tool("get_workspace"))
    assert ws_full["workspace"]["active"] == state["active_tab_id"]


def test_mcp_stdio_proxy_end_to_end(studio_session: StudioSession) -> None:
    live_state = studio_session.client.get_state()

    with McpStdioClient(
        studio_session.mcp_stdio_command(),
        env=studio_session.env,
    ) as stdio:
        init_res = stdio.initialize()
        assert "protocolVersion" in init_res
        assert "serverInfo" in init_res

        tools = stdio.list_tools()
        tool_names = {tool["name"] for tool in tools if isinstance(tool.get("name"), str)}
        assert {"get_dashboard_state", "get_workspace"} <= tool_names

        ws_state = _parse_tool_payload(
            stdio.call_tool("get_dashboard_state", {"section": "workspace"})
        )
        assert ws_state["section"] == "workspace"
        assert ws_state["workspace"]["active_tab_id"] == live_state["active_tab_id"]
        assert {tab["id"] for tab in ws_state["workspace"]["tabs"]} == {
            tab["id"] for tab in live_state["tabs"]
        }
