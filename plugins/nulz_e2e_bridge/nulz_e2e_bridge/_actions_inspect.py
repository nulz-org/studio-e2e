"""Read-only inspection and screenshot action handlers for the E2E bridge."""

from __future__ import annotations

import base64
import contextlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from ._actions_common import collect_toasts, extract_locator, window_dpr
from .locators import (
    BridgeError,
    _is_alive,
    dump_tree,
    find_widgets,
    qt_identity,
    rect_to_dict,
    resolve_widget,
    widget_info,
)


def handle_ping(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del params
    return {
        "pong": True,
        "pid": os.getpid(),
        "protocol_version": 1,
        "window_title": str(win.windowTitle()),
    }


def _workspace_state(win: QWidget) -> tuple[object | None, list[dict[str, Any]], list[str]]:
    ws = getattr(win, "workspace", None)
    if ws is None:
        return None, [], []
    active_tab_id = getattr(ws, "active_tab_id", None)
    tabs = [
        {"id": tab.id, "name": tab.name, "widget_count": len(getattr(tab, "widgets", ()))}
        for tab in getattr(ws, "tabs", ())
    ]
    active_tab = getattr(ws, "active_tab", None)
    widget_ids = (
        [w.id for w in getattr(active_tab, "widgets", ())] if active_tab is not None else []
    )
    return active_tab_id, tabs, widget_ids


def _dock_state(win: QWidget) -> tuple[dict[str, dict[str, Any]], bool]:
    dock_host = getattr(win, "dock_host", None)
    if dock_host is None:
        return {}, False
    dock_hover_open = bool(getattr(dock_host, "_hover_open", False))
    dock_states = {
        dock_id: {
            "visible": bool(dock_host.is_dock_visible(dock_id)),
            "side": str(dock_host.dock_side(dock_id)),
            "pinned": bool(dock_host.is_dock_pinned(dock_id)),
        }
        for dock_id in dock_host.all_dock_ids()
    }
    return dock_states, dock_hover_open


def _plugin_state(win: QWidget) -> dict[str, Any]:
    rom_plugin = getattr(win, "rom_plugin", None)
    agent_plugin = getattr(win, "agent_plugin", None)
    mcp_server = getattr(agent_plugin, "server", None) if agent_plugin is not None else None
    mcp_running = bool(getattr(mcp_server, "running", False)) if mcp_server is not None else False
    return {
        "rom_plugin_ready": rom_plugin is not None,
        "agent_plugin_ready": agent_plugin is not None,
        "mcp_running": mcp_running,
        "mcp_url": getattr(mcp_server, "base_url", None) if mcp_running else None,
        "mcp_port": getattr(mcp_server, "port", None) if mcp_running else None,
    }


_MISSING = object()


def _live_bus_state(win: QWidget) -> dict[str, Any]:
    ctrl = getattr(win, "controller", None)
    retiring_fn = getattr(ctrl, "active_retiring_live_workers", None)
    retiring_count = 0
    if callable(retiring_fn):
        with contextlib.suppress(AttributeError, RuntimeError, TypeError):
            retiring = retiring_fn()
            if isinstance(retiring, Iterable) and not isinstance(retiring, (str, bytes)):
                retiring_count = sum(1 for _ in retiring)

    live_bus_active = retiring_count > 0
    safety_fn = getattr(win, "install_safety_state", None)
    if callable(safety_fn):
        with contextlib.suppress(AttributeError, RuntimeError, TypeError):
            safety = safety_fn()
            live_connected = getattr(safety, "live_connected", _MISSING)
            if live_connected is not _MISSING and live_connected is not None:
                return {
                    "retiring_live_workers": retiring_count,
                    "live_bus_active": bool(live_connected) or live_bus_active,
                }

    has_live_fn = getattr(win, "_has_active_live_bus", None)
    if callable(has_live_fn):
        with contextlib.suppress(AttributeError, RuntimeError, TypeError):
            live_bus_active = bool(has_live_fn()) or live_bus_active

    return {
        "retiring_live_workers": retiring_count,
        "live_bus_active": live_bus_active,
    }


def _open_dialogs() -> list[dict[str, Any]]:
    dialogs: list[dict[str, Any]] = []
    seen: set[int] = set()
    candidates: list[QWidget | None] = [
        QApplication.activeModalWidget(),
        QApplication.activeWindow(),
        *QApplication.topLevelWidgets(),
    ]
    for widget in candidates:
        if not isinstance(widget, QDialog) or not _is_alive(widget) or not widget.isVisible():
            continue
        wid = qt_identity(widget)
        if wid in seen:
            continue
        seen.add(wid)
        dialogs.append(widget_info(widget))
    return dialogs


def handle_get_state(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del params
    geom = win.geometry()
    theme_obj = getattr(win, "theme", None)
    theme_name = str(getattr(theme_obj, "name", "")) if theme_obj is not None else ""
    raw_ui_scale = getattr(
        getattr(getattr(win, "controller", None), "settings", None),
        "ui_scale",
        None,
    )
    ui_scale = (
        float(raw_ui_scale)
        if isinstance(raw_ui_scale, (int, float)) and not isinstance(raw_ui_scale, bool)
        else None
    )
    modal = QApplication.activeModalWidget()
    popup = QApplication.activePopupWidget()
    active_tab_id, tabs, widget_ids = _workspace_state(win)
    dock_states, dock_hover_open = _dock_state(win)
    fps_overlay = getattr(win, "fps_overlay", None)

    return {
        "window_title": str(win.windowTitle()),
        "window_visible": bool(win.isVisible()),
        "geometry": rect_to_dict(geom.x(), geom.y(), geom.width(), geom.height()),
        "dpr": window_dpr(win),
        "ui_scale": ui_scale,
        "theme": theme_name,
        "active_modal": widget_info(modal) if modal is not None else None,
        "active_popup": widget_info(popup) if popup is not None else None,
        "open_dialogs": _open_dialogs(),
        "active_tab_id": active_tab_id,
        "tabs": tabs,
        "widget_ids": widget_ids,
        "dock_states": dock_states,
        "dock_hover_open": dock_hover_open,
        **_plugin_state(win),
        **_live_bus_state(win),
        "toasts": collect_toasts(win),
        "fps_overlay_visible": bool(fps_overlay.isVisible()) if fps_overlay is not None else False,
    }


def handle_dump_tree(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    return dump_tree(
        win,
        scope=str(params.get("scope", "all")),
        max_depth=int(params.get("max_depth", 12)),
        visible_only=bool(params.get("visible_only", False)),
        include_actions=bool(params.get("include_actions", False)),
    )


def handle_query(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    locator = extract_locator(params)
    limit = params.get("limit")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise BridgeError("BAD_REQUEST", f"query 'limit' must be a positive integer, got {limit!r}")
    matches = find_widgets(win, locator)
    sliced = matches[:limit] if limit is not None else matches
    return {
        "matches": [widget_info(w) for w in sliced],
        "count": len(matches),
        "truncated": len(matches) > len(sliced),
    }


def handle_get_widget_info(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    return widget_info(resolve_widget(win, extract_locator(params)))


def handle_screenshot(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    target = resolve_widget(win, params["locator"]) if params.get("locator") is not None else win
    pixmap = target.grab()
    dpr = float(pixmap.devicePixelRatio())
    raw_path = params.get("output_path")
    if raw_path is None:
        raw_path = params.get("path")
    if raw_path is not None and str(raw_path).strip():
        out_path = Path(str(raw_path)).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if not pixmap.save(str(out_path), "PNG"):
            raise BridgeError("INTERNAL_ERROR", f"failed to save screenshot to {out_path}")
        return {
            "width": int(pixmap.width()),
            "height": int(pixmap.height()),
            "dpr": dpr,
            "path": str(out_path),
            "saved_path": str(out_path),
            "png_b64": None,
        }

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = pixmap.save(buf, "PNG")
    buf.close()
    if not ok:
        raise BridgeError("INTERNAL_ERROR", "failed to encode screenshot PNG")
    data_b64 = base64.b64encode(bytes(buf.data().data())).decode("ascii")
    return {
        "width": int(pixmap.width()),
        "height": int(pixmap.height()),
        "dpr": dpr,
        "path": None,
        "saved_path": None,
        "png_b64": data_b64,
        "data_b64": data_b64,
    }
