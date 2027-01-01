"""Read-only plugin host and MCP inspection RPC action handlers for the E2E bridge."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .locators import BridgeError

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget


def _extract_id(item: object, *attrs: str) -> str:
    for attr in attrs:
        value = getattr(item, attr, None)
        if value is not None and str(value):
            return str(value)
    return str(item)


def _serialize_plugin_record(rec: object) -> dict[str, Any]:
    manifest = getattr(rec, "manifest", None)
    raw_owned = getattr(rec, "owned_capabilities", None) or {}
    raw_caps = getattr(manifest, "capabilities", ()) if manifest is not None else ()
    raw_source_path = getattr(rec, "source_path", None)
    return {
        "plugin_id": str(getattr(rec, "plugin_id", "")),
        "name": str(getattr(manifest, "name", "")) if manifest is not None else "",
        "version": str(getattr(manifest, "version", "")) if manifest is not None else "",
        "api_version": str(getattr(manifest, "api_version", "")) if manifest is not None else "",
        "state": str(getattr(rec, "state", "")),
        "source": str(getattr(rec, "source", "")),
        "ui_loaded": bool(getattr(rec, "ui_loaded", False)),
        "error": str(getattr(rec, "error", "")),
        "ui_error": str(getattr(rec, "ui_error", "")),
        "capabilities": [str(cap) for cap in raw_caps],
        "owned_capabilities": sorted(str(key) for key in raw_owned),
        "default_enabled": (
            bool(getattr(manifest, "default_enabled", False)) if manifest is not None else False
        ),
        "source_path": str(raw_source_path) if raw_source_path else None,
    }


def _optional_provider_ids(host: Any, registry_attr: str, *id_attrs: str) -> list[str]:  # noqa: ANN401
    registry = getattr(host, registry_attr, None)
    providers_fn = getattr(registry, "providers", None)
    if not callable(providers_fn):
        return []
    return sorted(_extract_id(p, *id_attrs) for p in providers_fn())


def _collect_registries(ctrl: Any, host: Any) -> dict[str, Any]:  # noqa: ANN401
    all_presets_fn = getattr(ctrl, "all_presets", None)
    preset_items = all_presets_fn() if callable(all_presets_fn) else host.presets.all_presets()
    dyno_reg = host.dyno_presets
    preset_ids_fn = getattr(dyno_reg, "preset_ids", None)
    dyno_ids = (
        sorted(str(pid) for pid in preset_ids_fn())
        if callable(preset_ids_fn)
        else sorted(str(pid) for pid in dyno_reg.all())
    )
    return {
        "protocols": sorted(
            _extract_id(p, "protocol_id", "provider_id") for p in host.protocols.providers()
        ),
        "can_decoders": sorted(
            _extract_id(p, "decoder_id", "provider_id") for p in host.can_decoders.providers()
        ),
        "demo_sources": sorted(
            _extract_id(p, "source_id", "provider_id") for p in host.demo_sources.providers()
        ),
        "dynamic_watch": sorted(
            _extract_id(p, "provider_id") for p in host.dynamic_watch.providers()
        ),
        "rom_formats": sorted(
            _extract_id(p, "format_id", "provider_id") for p in host.rom_formats.providers()
        ),
        "rom_image_resolvers": _optional_provider_ids(
            host, "rom_image_resolvers", "resolver_id", "provider_id"
        ),
        "rom_overlay_providers": _optional_provider_ids(
            host, "rom_overlay_providers", "provider_id"
        ),
        "rom_builders": _optional_provider_ids(host, "rom_builders", "provider_id"),
        "rom_definition_sources": int(host.rom_definition_source_count()),
        "rom_definition_paths": [str(p) for p in host.bundled_rom_definition_paths()],
        "checksums": sorted(_extract_id(p, "provider_id") for p in host.checksums.providers()),
        "diagnostics": sorted(_extract_id(p, "provider_id") for p in host.diagnostics.providers()),
        "diagnostic_targets": sorted(
            _extract_id(t, "target_id") for t in host.diagnostics.diagnostic_targets()
        ),
        "presets": sorted(_extract_id(p, "id", "preset_id") for p in preset_items),
        "dyno_presets": dyno_ids,
        "event_rules": sorted(_extract_id(p, "provider_id") for p in host.event_rules.providers()),
        "axis_bindings": sorted(_extract_id(b, "rule_id", "id") for b in host.axis_bindings.all()),
        "flash_providers": sorted(
            _extract_id(p, "provider_id") for p in host.flash_providers.providers()
        ),
        "live_tuning_providers": sorted(
            _extract_id(p, "provider_id") for p in host.live_tuning_providers.providers()
        ),
        "mcp_extensions": sorted(
            _extract_id(p, "extension_id", "provider_id") for p in host.mcp_extensions.providers()
        ),
    }


def _list_handler_tool_names(handler: Any) -> list[str]:  # noqa: ANN401
    registry = getattr(handler, "registry", None)
    list_specs_fn = getattr(registry, "list_specs", None)
    if callable(list_specs_fn):
        names: list[str] = []
        for spec in list_specs_fn():
            spec_name = getattr(spec, "name", None)
            if spec_name is not None:
                names.append(str(spec_name))
        return sorted(names)
    resp = handler.handle_payload(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        read_only=True,
    )
    result_obj = resp.get("result") if isinstance(resp, dict) else None
    tools_raw = result_obj.get("tools") if isinstance(result_obj, dict) else None
    if not isinstance(tools_raw, list):
        return []
    return sorted(
        str(tool["name"]) for tool in tools_raw if isinstance(tool, dict) and "name" in tool
    )


def _collect_mcp_info(win: QWidget) -> tuple[dict[str, list[str]], list[str]]:
    mcp_server = getattr(getattr(win, "agent_plugin", None), "server", None)
    if mcp_server is None:
        return {}, []
    extra_servers: dict[str, list[str]] = {}
    list_servers_fn = getattr(mcp_server, "available_extra_servers", None)
    resolve_fn = getattr(mcp_server, "resolve_agent_server", None)
    if callable(list_servers_fn) and callable(resolve_fn):
        for server_name in list_servers_fn():
            handler = resolve_fn(server_name)
            if handler is None:
                continue
            extra_servers[str(server_name)] = _list_handler_tool_names(handler)
    fragments_fn = getattr(mcp_server, "system_prompt_fragments", None)
    prompt_fragments = [str(item) for item in fragments_fn()] if callable(fragments_fn) else []
    return extra_servers, prompt_fragments


def handle_get_plugin_host_info(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del params
    ctrl = getattr(win, "controller", None)
    host = getattr(ctrl, "plugin_host", None)
    if ctrl is None or host is None:
        raise BridgeError("NOT_READY", "window controller plugin_host is not available")
    extra_servers, prompt_fragments = _collect_mcp_info(win)
    return {
        "loaded_plugin_ids": [str(pid) for pid in host.loaded_plugin_ids()],
        "plugins": [_serialize_plugin_record(rec) for rec in host.statuses()],
        "registries": _collect_registries(ctrl, host),
        "mcp_extra_servers": extra_servers,
        "mcp_prompt_fragments": prompt_fragments,
    }


def resolve_plugin_mcp_call(
    win: QWidget, params: dict[str, Any]
) -> tuple[str, str, dict[str, Any], Any]:
    raw_server = params.get("server_name")
    if not isinstance(raw_server, str) or not raw_server.strip():
        raise BridgeError(
            "BAD_REQUEST",
            "invoke_plugin_mcp_tool requires a non-empty string 'server_name'",
        )
    raw_tool = params.get("tool_name")
    if not isinstance(raw_tool, str) or not raw_tool.strip():
        raise BridgeError(
            "BAD_REQUEST",
            "invoke_plugin_mcp_tool requires a non-empty string 'tool_name'",
        )
    raw_arguments = params.get("arguments")
    if raw_arguments is None:
        arguments: dict[str, Any] = {}
    elif isinstance(raw_arguments, dict):
        arguments = dict(raw_arguments)
    else:
        raise BridgeError(
            "BAD_REQUEST",
            "invoke_plugin_mcp_tool 'arguments' must be a JSON object",
        )
    mcp_server = getattr(getattr(win, "agent_plugin", None), "server", None)
    if mcp_server is None:
        raise BridgeError("NOT_READY", "MCP server is not available on window")
    server_name = raw_server.strip()
    tool_name = raw_tool.strip()
    handler = mcp_server.resolve_agent_server(server_name)
    if handler is None:
        raise BridgeError("NOT_FOUND", f"unknown MCP extra server {server_name!r}")
    return server_name, tool_name, arguments, handler


def execute_plugin_mcp_call(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    handler: Any,  # noqa: ANN401
) -> dict[str, Any]:
    response = handler.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        read_only=True,
    )
    return {
        "server_name": server_name,
        "tool_name": tool_name,
        "response": response,
    }


def handle_invoke_plugin_mcp_tool(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    server_name, tool_name, arguments, handler = resolve_plugin_mcp_call(win, params)
    return execute_plugin_mcp_call(server_name, tool_name, arguments, handler)
