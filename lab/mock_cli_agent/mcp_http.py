"""Stdlib-only HTTP JSON-RPC helper for calling studio's /agent-mcp/dashboard endpoint."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_DIRECTIVE_PREFIX = "[MCP_CALL:"


@dataclass(frozen=True)
class McpDirective:
    """One parsed ``[MCP_CALL:<json>]`` directive extracted from a user prompt."""

    tool: str
    arguments: dict[str, Any]


def parse_bearer_header(header_value: str) -> str:
    """Extract the raw token from an ``Authorization: Bearer <token>`` header value."""
    cleaned = header_value.strip()
    if not cleaned:
        return ""
    parts = cleaned.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def format_mcp_directive(
    tool: str,
    arguments: Mapping[str, Any] | None = None,
) -> str:
    """Format a deterministic ``[MCP_CALL:<json>]`` directive understood by ``mock_cli.py``."""
    tool_name = tool.strip()
    if not tool_name:
        raise ValueError("tool name must be non-empty")
    payload: dict[str, Any] = {
        "tool": tool_name,
        "arguments": dict(arguments or {}),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{MCP_DIRECTIVE_PREFIX}{encoded}]"


def parse_mcp_directives(text: str) -> list[McpDirective]:
    """Extract all valid ``[MCP_CALL:<json>]`` directives from ``text`` in order."""
    directives: list[McpDirective] = []
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = text.find(MCP_DIRECTIVE_PREFIX, pos)
        if start < 0:
            break
        json_start = start + len(MCP_DIRECTIVE_PREFIX)
        try:
            obj, end_idx = decoder.raw_decode(text, json_start)
        except ValueError:
            pos = json_start
            continue
        if end_idx >= len(text) or text[end_idx] != "]":
            pos = json_start
            continue
        pos = end_idx + 1
        if not isinstance(obj, dict):
            continue
        tool = obj.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            continue
        raw_args = obj.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        directives.append(McpDirective(tool=tool.strip(), arguments=args))
    return directives


def _validate_endpoint_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"invalid MCP endpoint URL: {url!r}")
    return cleaned


def _post_jsonrpc(
    url: str,
    bearer_token: str,
    payload: Mapping[str, Any],
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any] | None:
    endpoint = _validate_endpoint_url(url)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {bearer_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            if resp.status in {202, 204}:
                return None
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"MCP HTTP {exc.code}: {detail or exc.reason}") from exc
    if not raw.strip():
        return None
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise RuntimeError("MCP response was not a JSON object")
    return decoded


def call_mcp_tool(
    url: str,
    bearer_token: str,
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Perform initialize, notifications/initialized, and tools/call against an MCP endpoint."""
    _post_jsonrpc(
        url,
        bearer_token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "nulz-mock-cli", "version": "1.0.0"},
            },
        },
        timeout_s=timeout_s,
    )
    _post_jsonrpc(
        url,
        bearer_token,
        {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
            "params": {},
        },
        timeout_s=timeout_s,
    )
    response = _post_jsonrpc(
        url,
        bearer_token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": tool,
                "arguments": dict(arguments or {}),
            },
        },
        timeout_s=timeout_s,
    )
    if response is None:
        raise RuntimeError(f"MCP tools/call for {tool!r} returned an empty response")
    return response


def execute_mcp_directives(
    text: str,
    *,
    mcp_url: str,
    bearer_token: str,
    timeout_s: float = 30.0,
) -> list[dict[str, Any]]:
    """Run every ``[MCP_CALL:<json>]`` directive found in ``text`` and collect outcomes."""
    directives = parse_mcp_directives(text)
    if not directives:
        return []
    results: list[dict[str, Any]] = []
    for item in directives:
        if not mcp_url or not bearer_token:
            results.append(
                {
                    "tool": item.tool,
                    "arguments": item.arguments,
                    "ok": False,
                    "error": "missing MCP endpoint URL or bearer token",
                }
            )
            continue
        try:
            response = call_mcp_tool(
                mcp_url,
                bearer_token,
                item.tool,
                item.arguments,
                timeout_s=timeout_s,
            )
        except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
            results.append(
                {
                    "tool": item.tool,
                    "arguments": item.arguments,
                    "ok": False,
                    "error": str(exc),
                }
            )
        else:
            results.append(
                {
                    "tool": item.tool,
                    "arguments": item.arguments,
                    "ok": "error" not in response,
                    "response": response,
                }
            )
    return results
