"""JSON-RPC action handlers for the nulz E2E UI automation bridge."""

from __future__ import annotations

import base64
import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QEventLoop, QIODevice, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLineEdit,
    QListWidget,
    QMenu,
    QPlainTextEdit,
    QTableWidget,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from . import input_synth
from .locators import (
    BridgeError,
    _is_alive,
    _strip_mnemonic,
    dump_tree,
    find_action_with_origin,
    find_widgets,
    rect_to_dict,
    resolve_widget,
    widget_info,
)


class DeferredAction:
    """Result payload paired with a GUI-thread callable to run after the RPC reply."""

    def __init__(self, result: dict[str, Any], trigger: Callable[[], None]) -> None:
        self.result = result
        self.trigger = trigger


ActionResult = dict[str, Any] | DeferredAction
ActionHandler = Callable[..., ActionResult]

_ASYNC_METHODS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "click_tab",
        "key_press",
        "select_list_item",
        "dialog_action",
        "drag_drop_mime",
        "trigger_action",
        "close_window",
    }
)


def _extract_locator(params: dict[str, Any], key: str = "locator") -> dict[str, Any]:
    raw = params.get(key)
    if raw is None:
        if key == "locator":
            return {
                k: v
                for k, v in params.items()
                if k
                in {
                    "e2e_id",
                    "e2e_id_prefix",
                    "object_name",
                    "class_name",
                    "text",
                    "text_contains",
                    "scope",
                    "visible_only",
                    "index",
                    "strict",
                    "within",
                    "properties",
                }
            }
        raise BridgeError("BAD_REQUEST", f"missing required parameter {key!r}")
    if not isinstance(raw, dict):
        raise BridgeError("BAD_REQUEST", f"{key!r} must be a JSON object")
    return raw


def _collect_toasts(win: Any) -> list[dict[str, str]]:
    toasts_widget = getattr(win, "toasts", None)
    entries = getattr(toasts_widget, "_entries", None)
    if not entries:
        return []
    result: list[dict[str, str]] = []
    for entry in entries:
        try:
            frame = entry[0]
            lbl = entry[1]
            raw_key = frame.property("toast_key")
            result.append(
                {
                    "text": str(lbl.text()),
                    "toast_key": str(raw_key) if raw_key is not None else "",
                }
            )
        except (IndexError, RuntimeError):
            continue
    return result


def _handle_ping(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    del params
    return {
        "pong": True,
        "pid": os.getpid(),
        "protocol_version": 1,
        "window_title": str(win.windowTitle()),
    }


def _window_dpr(win: Any) -> float:
    dpr_fn = getattr(win, "devicePixelRatioF", None)
    if callable(dpr_fn):
        with contextlib.suppress(RuntimeError, TypeError, ValueError):
            raw = dpr_fn()
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return float(raw)
    return 1.0


def _handle_get_state(win: Any, params: dict[str, Any]) -> dict[str, Any]:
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

    ws = getattr(win, "workspace", None)
    active_tab_id = getattr(ws, "active_tab_id", None) if ws is not None else None
    tabs: list[dict[str, Any]] = []
    widget_ids: list[str] = []
    if ws is not None:
        for tab in getattr(ws, "tabs", ()):
            tab_widgets = getattr(tab, "widgets", ())
            tabs.append({"id": tab.id, "name": tab.name, "widget_count": len(tab_widgets)})
        active_tab = getattr(ws, "active_tab", None)
        if active_tab is not None:
            widget_ids = [w.id for w in getattr(active_tab, "widgets", ())]

    dock_host = getattr(win, "dock_host", None)
    dock_states: dict[str, dict[str, Any]] = {}
    dock_hover_open = False
    if dock_host is not None:
        dock_hover_open = bool(getattr(dock_host, "_hover_open", False))
        for dock_id in dock_host.all_dock_ids():
            dock_states[dock_id] = {
                "visible": bool(dock_host.is_dock_visible(dock_id)),
                "side": str(dock_host.dock_side(dock_id)),
                "pinned": bool(dock_host.is_dock_pinned(dock_id)),
            }

    rom_plugin = getattr(win, "rom_plugin", None)
    agent_plugin = getattr(win, "agent_plugin", None)
    mcp_server = getattr(agent_plugin, "server", None) if agent_plugin is not None else None
    mcp_running = bool(getattr(mcp_server, "running", False)) if mcp_server is not None else False
    mcp_url = getattr(mcp_server, "base_url", None) if mcp_running else None
    mcp_port = getattr(mcp_server, "port", None) if mcp_running else None

    fps_overlay = getattr(win, "fps_overlay", None)
    fps_visible = bool(fps_overlay.isVisible()) if fps_overlay is not None else False

    return {
        "window_title": str(win.windowTitle()),
        "window_visible": bool(win.isVisible()),
        "geometry": rect_to_dict(geom.x(), geom.y(), geom.width(), geom.height()),
        "dpr": _window_dpr(win),
        "ui_scale": ui_scale,
        "theme": theme_name,
        "active_modal": widget_info(modal) if modal is not None else None,
        "active_popup": widget_info(popup) if popup is not None else None,
        "active_tab_id": active_tab_id,
        "tabs": tabs,
        "widget_ids": widget_ids,
        "dock_states": dock_states,
        "dock_hover_open": dock_hover_open,
        "rom_plugin_ready": rom_plugin is not None,
        "agent_plugin_ready": agent_plugin is not None,
        "mcp_running": mcp_running,
        "mcp_url": mcp_url,
        "mcp_port": mcp_port,
        "toasts": _collect_toasts(win),
        "fps_overlay_visible": fps_visible,
    }


def _handle_dump_tree(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    return dump_tree(
        win,
        scope=str(params.get("scope", "all")),
        max_depth=int(params.get("max_depth", 12)),
        visible_only=bool(params.get("visible_only", False)),
        include_actions=bool(params.get("include_actions", False)),
    )


def _handle_query(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    locator = _extract_locator(params)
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


def _handle_get_widget_info(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    return widget_info(widget)


def _handle_click(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, _extract_locator(params))
    target, dispatch = input_synth.prepare_click(
        widget,
        pos=params.get("pos"),
        button=str(params.get("button", "left")),
        modifiers=tuple(params.get("modifiers") or ()),
        resolve_child=bool(params.get("resolve_child", True)),
        splitter_handle_index=params.get("splitter_handle_index"),
    )
    info = widget_info(target)
    if async_dispatch:
        return DeferredAction({"dispatched": True, "clicked": True, "widget": info}, dispatch)
    dispatch()
    return {"clicked": True, "widget": widget_info(target) if _is_alive(target) else info}


def _handle_double_click(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, _extract_locator(params))
    target, dispatch = input_synth.prepare_double_click(
        widget,
        pos=params.get("pos"),
        button=str(params.get("button", "left")),
        modifiers=tuple(params.get("modifiers") or ()),
        resolve_child=bool(params.get("resolve_child", True)),
    )
    info = widget_info(target)
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, "double_clicked": True, "widget": info}, dispatch
        )
    dispatch()
    return {"double_clicked": True, "widget": widget_info(target) if _is_alive(target) else info}


def _handle_right_click(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, _extract_locator(params))
    target, dispatch = input_synth.prepare_right_click(
        widget,
        pos=params.get("pos"),
        modifiers=tuple(params.get("modifiers") or ()),
        context_menu=bool(params.get("context_menu", True)),
        resolve_child=bool(params.get("resolve_child", True)),
    )
    info = widget_info(target)
    if async_dispatch:
        return DeferredAction({"dispatched": True, "right_clicked": True, "widget": info}, dispatch)
    dispatch()
    return {"right_clicked": True, "widget": widget_info(target) if _is_alive(target) else info}


def _handle_hover(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    target = input_synth.hover(
        widget,
        pos=params.get("pos"),
        resolve_child=bool(params.get("resolve_child", False)),
    )
    return {"hovered": True, "widget": widget_info(target)}


def _handle_leave(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, params["locator"]) if "locator" in params else None
    left = input_synth.leave(widget)
    return {"left": left is not None}


def _handle_key_press(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    if "key" not in params:
        raise BridgeError("BAD_REQUEST", "key_press requires 'key'")
    widget = (
        resolve_widget(win, params["locator"])
        if params.get("locator") is not None
        else (QApplication.focusWidget() or win)
    )
    target, dispatch = input_synth.prepare_key_press(
        str(params["key"]),
        modifiers=tuple(params.get("modifiers") or ()),
        widget=widget,
        text=str(params.get("text", "")),
    )
    info = widget_info(target)
    if async_dispatch:
        return DeferredAction({"dispatched": True, "pressed": True, "widget": info}, dispatch)
    dispatch()
    return {"pressed": True, "widget": widget_info(target) if _is_alive(target) else info}


def _handle_type_text(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    if "text" not in params:
        raise BridgeError("BAD_REQUEST", "type_text requires 'text'")
    widget = (
        resolve_widget(win, params["locator"])
        if params.get("locator") is not None
        else QApplication.focusWidget()
    )
    target = input_synth.type_text(
        str(params["text"]),
        widget=widget,
        clear=bool(params.get("clear", False)),
    )
    return {"typed": True, "widget": widget_info(target)}


def _handle_set_text(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    if "text" not in params:
        raise BridgeError("BAD_REQUEST", "set_text requires 'text'")
    widget = resolve_widget(win, _extract_locator(params))
    value = str(params["text"])
    if isinstance(widget, QLineEdit):
        widget.setFocus(Qt.FocusReason.MouseFocusReason)
        widget.setText(value)
        return {"text": widget.text(), "widget": widget_info(widget)}
    if isinstance(widget, (QPlainTextEdit, QTextEdit)):
        widget.setFocus(Qt.FocusReason.MouseFocusReason)
        widget.setPlainText(value)
        return {"text": widget.toPlainText(), "widget": widget_info(widget)}
    if isinstance(widget, QComboBox) and widget.isEditable():
        widget.setFocus(Qt.FocusReason.MouseFocusReason)
        widget.setEditText(value)
        return {"text": widget.currentText(), "widget": widget_info(widget)}
    raise BridgeError("BAD_REQUEST", f"widget {type(widget).__name__} does not support set_text")


def _handle_select_combo(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    if not isinstance(widget, QComboBox):
        raise BridgeError("BAD_REQUEST", f"widget {type(widget).__name__} is not a QComboBox")
    idx = -1
    if params.get("index") is not None:
        idx = int(params["index"])
        if idx < 0 or idx >= widget.count():
            raise BridgeError(
                "NOT_FOUND", f"combo index {idx} out of range (count={widget.count()})"
            )
    elif params.get("text") is not None:
        needle = str(params["text"])
        for i in range(widget.count()):
            raw = widget.itemText(i)
            if raw == needle or _strip_mnemonic(raw) == needle:
                idx = i
                break
        if idx < 0:
            raise BridgeError("NOT_FOUND", f"combo item {needle!r} not found")
    elif "data" in params:
        target_data = params["data"]
        for i in range(widget.count()):
            if widget.itemData(i) == target_data:
                idx = i
                break
        if idx < 0:
            raise BridgeError("NOT_FOUND", f"combo item with data {target_data!r} not found")
    else:
        raise BridgeError("BAD_REQUEST", "select_combo requires index, text, or data")

    widget.setCurrentIndex(idx)
    if bool(params.get("emit_activated", True)):
        widget.activated.emit(idx)
        widget.textActivated.emit(widget.currentText())
    return {"index": widget.currentIndex(), "text": widget.currentText()}


def _iter_tree_items(tree: QTreeWidget) -> list[QTreeWidgetItem]:
    items: list[QTreeWidgetItem] = []

    def _visit(item: QTreeWidgetItem) -> None:
        items.append(item)
        for i in range(item.childCount()):
            child = item.child(i)
            if child is not None:
                _visit(child)

    for i in range(tree.topLevelItemCount()):
        top = tree.topLevelItem(i)
        if top is not None:
            _visit(top)
    return items


def _prepare_qlist_item(
    widget: QListWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    row = -1
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    if raw_idx is not None:
        row = int(raw_idx)
        if row < 0 or row >= widget.count():
            raise BridgeError("NOT_FOUND", f"list row {row} out of range (count={widget.count()})")
    elif params.get("text") is not None:
        needle = str(params["text"])
        for i in range(widget.count()):
            item = widget.item(i)
            if item is not None and item.text() == needle:
                row = i
                break
        if row < 0:
            raise BridgeError("NOT_FOUND", f"list item {needle!r} not found")
    elif params.get("text_contains") is not None:
        needle = str(params["text_contains"]).lower()
        for i in range(widget.count()):
            item = widget.item(i)
            if item is not None and needle in item.text().lower():
                row = i
                break
        if row < 0:
            raise BridgeError("NOT_FOUND", f"list item containing {needle!r} not found")
    else:
        raise BridgeError("BAD_REQUEST", "select_list_item requires index, text, or text_contains")

    item = widget.item(row)
    item_text = item.text() if item is not None else ""
    do_double_click = bool(params.get("double_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        cur_item = widget.item(row)
        widget.setCurrentRow(row)
        if cur_item is not None:
            widget.scrollToItem(cur_item)
            if do_double_click:
                rect = widget.visualItemRect(cur_item)
                if rect.isValid():
                    center = rect.center()
                    input_synth.double_click(
                        widget.viewport(),
                        pos={"x": center.x(), "y": center.y()},
                        resolve_child=False,
                    )
                else:
                    widget.itemDoubleClicked.emit(cur_item)
            elif do_click:
                rect = widget.visualItemRect(cur_item)
                if rect.isValid():
                    center = rect.center()
                    input_synth.click(
                        widget.viewport(),
                        pos={"x": center.x(), "y": center.y()},
                        resolve_child=False,
                    )

    return {"index": row, "text": item_text}, _dispatch


def _prepare_qtree_item(
    widget: QTreeWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    col = int(params.get("column", 0))
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    has_user_data = params.get("user_data") is not None
    wanted_data = params.get("user_data")
    has_text = params.get("text") is not None
    exact_text = str(params["text"]) if has_text else ""
    has_text_contains = params.get("text_contains") is not None
    contains_needle = str(params["text_contains"]).lower() if has_text_contains else ""

    if not (has_user_data or has_text or has_text_contains or raw_idx is not None):
        raise BridgeError(
            "BAD_REQUEST",
            "select_list_item on QTreeWidget requires user_data, text, text_contains, or index",
        )

    idx = (
        int(raw_idx)
        if (raw_idx is not None and not (has_user_data or has_text or has_text_contains))
        else -1
    )

    def _find_target() -> QTreeWidgetItem | None:
        all_items = _iter_tree_items(widget)
        if has_user_data:
            for item in all_items:
                if item.data(col, Qt.ItemDataRole.UserRole) == wanted_data:
                    return item
            return None
        if has_text:
            for item in all_items:
                if item.text(col) == exact_text:
                    return item
            return None
        if has_text_contains:
            for item in all_items:
                if contains_needle in item.text(col).lower():
                    return item
            return None
        if 0 <= idx < len(all_items):
            return all_items[idx]
        return None

    initial = _find_target()
    if initial is None:
        raise BridgeError("NOT_FOUND", "matching tree item not found")

    item_text = initial.text(col)
    raw_data = initial.data(col, Qt.ItemDataRole.UserRole)
    user_data = raw_data if isinstance(raw_data, (str, int, float, bool)) else None
    do_expand = bool(params.get("expand", True))
    do_double_click = bool(params.get("double_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        cur_target = _find_target()
        if cur_target is None:
            return
        if do_expand:
            parent = cur_target.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
        widget.setCurrentItem(cur_target)
        widget.scrollToItem(cur_target)
        if do_double_click:
            rect = widget.visualItemRect(cur_target)
            if rect.isValid():
                center = rect.center()
                input_synth.double_click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )
            else:
                widget.itemDoubleClicked.emit(cur_target, col)
        elif do_click:
            rect = widget.visualItemRect(cur_target)
            if rect.isValid():
                center = rect.center()
                input_synth.click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )

    return {"text": item_text, "user_data": user_data}, _dispatch


def _prepare_qtable_row(
    widget: QTableWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    col = int(params.get("column", 0))
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    row = -1
    if raw_idx is not None:
        row = int(raw_idx)
        if row < 0 or row >= widget.rowCount():
            raise BridgeError(
                "NOT_FOUND",
                f"table row {row} out of range (rowCount={widget.rowCount()})",
            )
    elif params.get("text") is not None:
        needle = str(params["text"])
        for r in range(widget.rowCount()):
            item = widget.item(r, col)
            if item is not None and item.text() == needle:
                row = r
                break
        if row < 0:
            raise BridgeError("NOT_FOUND", f"table row {needle!r} not found")
    elif params.get("text_contains") is not None:
        needle = str(params["text_contains"]).lower()
        for r in range(widget.rowCount()):
            item = widget.item(r, col)
            if item is not None and needle in item.text().lower():
                row = r
                break
        if row < 0:
            raise BridgeError("NOT_FOUND", f"table row containing {needle!r} not found")
    else:
        raise BridgeError("BAD_REQUEST", "select_list_item on QTableWidget requires row/index/text")

    item = widget.item(row, col)
    item_text = item.text() if item is not None else ""
    do_double_click = bool(params.get("double_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        widget.selectRow(row)
        widget.setCurrentCell(row, col)
        cur_item = widget.item(row, col)
        if cur_item is not None:
            widget.scrollToItem(cur_item)
            rect = widget.visualItemRect(cur_item)
            if rect.isValid():
                center = rect.center()
                if do_double_click:
                    input_synth.double_click(
                        widget.viewport(),
                        pos={"x": center.x(), "y": center.y()},
                        resolve_child=False,
                    )
                elif do_click:
                    input_synth.click(
                        widget.viewport(),
                        pos={"x": center.x(), "y": center.y()},
                        resolve_child=False,
                    )

    return {"row": row, "index": row, "text": item_text}, _dispatch


def _handle_select_list_item(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, _extract_locator(params))
    if isinstance(widget, QListWidget):
        result, dispatch = _prepare_qlist_item(widget, params)
    elif isinstance(widget, QTreeWidget):
        result, dispatch = _prepare_qtree_item(widget, params)
    elif isinstance(widget, QTableWidget):
        result, dispatch = _prepare_qtable_row(widget, params)
    else:
        raise BridgeError(
            "BAD_REQUEST",
            f"widget {type(widget).__name__} is not a QListWidget, QTableWidget, or QTreeWidget",
        )
    if async_dispatch:
        return DeferredAction({"dispatched": True, **result}, dispatch)
    dispatch()
    return result


def _handle_click_tab(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, _extract_locator(params))
    result, dispatch = input_synth.prepare_click_tab(
        widget,
        index=params.get("index"),
        text=params.get("text"),
        button=str(params.get("button", "left")),
        double_click_tab=bool(params.get("double_click", False)),
        context_menu=bool(params.get("context_menu", False)),
    )
    if async_dispatch:
        return DeferredAction({"dispatched": True, **result}, dispatch)
    dispatch()
    return result


def _close_popup_chain(popup: QMenu | None) -> None:
    cur: QWidget | None = popup
    seen: set[int] = set()
    while isinstance(cur, QMenu) and _is_alive(cur) and id(cur) not in seen:
        seen.add(id(cur))
        parent: QWidget | None = None
        with contextlib.suppress(RuntimeError):
            parent = cur.parentWidget()
        with contextlib.suppress(RuntimeError):
            cur.close()
        cur = parent

    active_popup = QApplication.activePopupWidget()
    if isinstance(active_popup, QMenu) and _is_alive(active_popup):
        with contextlib.suppress(RuntimeError):
            active_popup.close()


def _handle_trigger_action(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    action, popup = find_action_with_origin(
        win,
        e2e_id=str(params["e2e_id"]) if params.get("e2e_id") is not None else None,
        action_key=str(params["action_key"]) if params.get("action_key") is not None else None,
        text=str(params["text"]) if params.get("text") is not None else None,
        strict=bool(params.get("strict", False)),
    )
    if not action.isEnabled() and not bool(params.get("force", False)):
        raise BridgeError("NOT_READY", f"action {action.text()!r} is disabled")

    action_text = action.text()
    action_e2e = str(action.property("e2e_id") or "")
    checkable = bool(action.isCheckable())
    is_submenu = action.menu() is not None

    def _do_trigger() -> None:
        if popup is not None and not is_submenu:
            _close_popup_chain(popup)
        if _is_alive(action):
            action.trigger()

    if async_dispatch:
        return DeferredAction(
            {
                "dispatched": True,
                "triggered": True,
                "text": action_text,
                "e2e_id": action_e2e,
            },
            _do_trigger,
        )

    _do_trigger()
    checked = bool(action.isChecked()) if checkable and _is_alive(action) else None
    return {
        "triggered": True,
        "text": action_text,
        "e2e_id": action_e2e,
        "checked": checked,
    }


def _handle_drag_drop_mime(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    if "target_locator" in params:
        target_loc = _extract_locator(params, "target_locator")
    elif "target" in params:
        target_loc = _extract_locator(params, "target")
    else:
        target_loc = _extract_locator(params)
    target = resolve_widget(win, target_loc)
    mime_data = params.get("mime_data")
    if not isinstance(mime_data, dict):
        raise BridgeError("BAD_REQUEST", "drag_drop_mime requires 'mime_data' object")
    eff_target, dispatch = input_synth.prepare_drag_drop_mime(
        target,
        mime_data,
        pos=params.get("pos"),
        action=str(params.get("action", "copy")),
    )
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, "target": type(eff_target).__name__},
            lambda: dispatch(),
        )
    return dispatch()


def _handle_mouse_drag(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    src_key = "source_locator" if "source_locator" in params else "source"
    source = resolve_widget(win, _extract_locator(params, src_key))
    raw_target = params.get("target_locator")
    if raw_target is None:
        raw_target = params.get("target")
    target = resolve_widget(win, raw_target) if raw_target is not None else None
    return input_synth.mouse_drag(
        source,
        source_pos=params.get("source_pos"),
        dx=float(params.get("dx", 0.0)),
        dy=float(params.get("dy", 0.0)),
        target=target,
        target_pos=params.get("target_pos"),
        steps=int(params.get("steps", 8)),
        button=str(params.get("button", "left")),
        splitter_handle_index=params.get("splitter_handle_index"),
    )


def _handle_screenshot(win: Any, params: dict[str, Any]) -> dict[str, Any]:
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


def _close_active_popups_and_modals() -> None:
    for _ in range(10):
        popup = QApplication.activePopupWidget()
        modal = QApplication.activeModalWidget()
        popup_alive = popup is not None and _is_alive(popup)
        modal_alive = modal is not None and _is_alive(modal)
        if not popup_alive and not modal_alive:
            break
        if popup_alive and popup is not None:
            with contextlib.suppress(RuntimeError):
                popup.close()
        if modal_alive and modal is not None:
            with contextlib.suppress(RuntimeError):
                if isinstance(modal, QDialog):
                    modal.reject()
                else:
                    modal.close()
        QApplication.processEvents()


def _handle_close_window(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    force = bool(params.get("force", False))
    target = resolve_widget(win, params["locator"]) if params.get("locator") is not None else win
    info = widget_info(target)

    if force:

        def _force_close() -> None:
            _close_active_popups_and_modals()
            if target is win:
                shutdown_fn = getattr(win, "shutdown", None)
                if callable(shutdown_fn):
                    shutdown_fn()
                if _is_alive(win):
                    with contextlib.suppress(RuntimeError):
                        win.close()
                app = QApplication.instance()
                if app is not None:
                    app.quit()
            elif _is_alive(target) and target.isVisible():
                with contextlib.suppress(RuntimeError):
                    if isinstance(target, QDialog):
                        target.reject()
                    else:
                        target.close()

        return DeferredAction({"closed": True, "forced": True, "widget": info}, _force_close)

    if target is win or async_dispatch:

        def _deferred_close() -> None:
            if _is_alive(target):
                with contextlib.suppress(RuntimeError):
                    target.close()

        payload: dict[str, Any] = {"closed": True, "forced": False, "widget": info}
        if async_dispatch:
            payload["dispatched"] = True
        return DeferredAction(payload, _deferred_close)

    closed = bool(target.close())
    return {"closed": closed, "forced": False, "widget": info}


def _handle_set_window_size(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    width = params.get("width")
    height = params.get("height")
    if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
        raise BridgeError(
            "BAD_REQUEST",
            f"set_window_size 'width' must be a positive integer, got {width!r}",
        )
    if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
        raise BridgeError(
            "BAD_REQUEST",
            f"set_window_size 'height' must be a positive integer, got {height!r}",
        )
    x = params.get("x")
    y = params.get("y")
    if x is not None and (isinstance(x, bool) or not isinstance(x, int)):
        raise BridgeError(
            "BAD_REQUEST",
            f"set_window_size 'x' must be an integer, got {x!r}",
        )
    if y is not None and (isinstance(y, bool) or not isinstance(y, int)):
        raise BridgeError(
            "BAD_REQUEST",
            f"set_window_size 'y' must be an integer, got {y!r}",
        )
    if x is not None and y is not None:
        win.move(x, y)
    win.resize(width, height)
    for _ in range(2):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
    geom = win.geometry()
    return {
        "geometry": rect_to_dict(geom.x(), geom.y(), geom.width(), geom.height()),
        "dpr": _window_dpr(win),
    }


def _handle_clear_focus(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    del win, params
    focused = QApplication.focusWidget()
    if focused is not None and _is_alive(focused):
        previous_class = type(focused).__name__
        focused.clearFocus()
        return {"cleared": True, "previous_class": previous_class}
    return {"cleared": False, "previous_class": None}


def _handle_process_events(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    del win
    rounds = max(1, min(100, int(params.get("rounds", 2))))
    delay_ms = params.get("delay_ms", 0)
    if (
        isinstance(delay_ms, bool)
        or not isinstance(delay_ms, int)
        or delay_ms < 0
        or delay_ms > 10000
    ):
        raise BridgeError(
            "BAD_REQUEST",
            f"process_events 'delay_ms' must be an integer between 0 and 10000, got {delay_ms!r}",
        )
    if delay_ms > 0:
        loop = QEventLoop()
        QTimer.singleShot(delay_ms, loop.quit)
        loop.exec()
    for _ in range(rounds):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
    return {"processed": True, "rounds": rounds, "delay_ms": delay_ms}


def _dialog_buttons(dlg: QWidget) -> list[QAbstractButton]:
    buttons: list[QAbstractButton] = []
    seen: set[int] = set()
    for btn in dlg.findChildren(QAbstractButton):
        if id(btn) not in seen and btn.isVisible():
            seen.add(id(btn))
            buttons.append(btn)
    if not buttons:
        for btn in dlg.findChildren(QAbstractButton):
            if id(btn) not in seen:
                seen.add(id(btn))
                buttons.append(btn)
    return buttons


def _resolve_dialog_button(
    dlg: QWidget, button_name: str
) -> tuple[QAbstractButton, dict[str, Any]]:
    needle = button_name.strip().lower()
    # First check QDialogButtonBox StandardButton enums.
    std_enum = getattr(QDialogButtonBox, "StandardButton", None)
    if std_enum is not None:
        for box in dlg.findChildren(QDialogButtonBox):
            for name in dir(std_enum):
                if name.startswith("_") or name.lower() != needle:
                    continue
                std_val = getattr(std_enum, name)
                if isinstance(std_val, std_enum):
                    btn = box.button(std_val)
                    if btn is not None:
                        return btn, {
                            "clicked": True,
                            "button": btn.text(),
                            "standard_button": name,
                        }

    # Fall back to matching visible button text (mnemonic-insensitive).
    for btn in _dialog_buttons(dlg):
        raw = btn.text()
        if raw.strip().lower() == needle or _strip_mnemonic(raw).strip().lower() == needle:
            return btn, {"clicked": True, "button": raw}

    available = [b.text() for b in _dialog_buttons(dlg)]
    raise BridgeError(
        "NOT_FOUND",
        f"dialog button {button_name!r} not found",
        {"available_buttons": available},
    )


def _apply_file_dialog_path(
    dlg: QFileDialog,
    target_path: Path,
    *,
    is_dir_mode: bool,
    do_accept: bool,
) -> None:
    if not _is_alive(dlg):
        return
    name_edit = dlg.findChild(QLineEdit, "fileNameEdit")
    if is_dir_mode:
        dlg.setDirectory(str(target_path))
        if name_edit is not None:
            name_edit.setText("")
    else:
        dlg.setDirectory(str(target_path.parent))
        dlg.selectFile(str(target_path))
        if name_edit is not None:
            name_edit.setText(target_path.name)
    if do_accept and _is_alive(dlg):
        dlg.accept()


def _handle_dialog_action(
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    if params.get("locator") is not None:
        dlg = resolve_widget(win, params["locator"])
    else:
        modal = QApplication.activeModalWidget()
        if modal is None:
            raise BridgeError("NOT_FOUND", "no active modal dialog")
        dlg = modal

    action = str(params.get("action", "")).strip().lower()
    if not action:
        if params.get("button") is not None:
            action = "button"
        elif params.get("file_path") is not None or params.get("path") is not None:
            action = "set_file"
        elif params.get("color") is not None:
            action = "set_color"
        else:
            action = "info"

    if action == "info":
        return {
            "dialog": widget_info(dlg),
            "buttons": [
                {"text": b.text(), "e2e_id": str(b.property("e2e_id") or "")}
                for b in _dialog_buttons(dlg)
            ],
        }
    if action == "accept":
        if not isinstance(dlg, QDialog):
            raise BridgeError("BAD_REQUEST", f"widget {type(dlg).__name__} is not a QDialog")
        if async_dispatch:
            return DeferredAction(
                {"dispatched": True, "accepted": True},
                lambda: dlg.accept() if _is_alive(dlg) else None,
            )
        dlg.accept()
        return {"accepted": True}
    if action == "reject":
        if not isinstance(dlg, QDialog):
            raise BridgeError("BAD_REQUEST", f"widget {type(dlg).__name__} is not a QDialog")
        if async_dispatch:
            return DeferredAction(
                {"dispatched": True, "rejected": True},
                lambda: dlg.reject() if _is_alive(dlg) else None,
            )
        dlg.reject()
        return {"rejected": True}
    if action == "close":
        if async_dispatch:
            return DeferredAction(
                {"dispatched": True, "closed": True},
                lambda: dlg.close() if _is_alive(dlg) else None,
            )
        return {"closed": bool(dlg.close())}
    if action == "button":
        btn_name = str(params.get("button") or "")
        if not btn_name:
            raise BridgeError("BAD_REQUEST", "dialog_action 'button' requires 'button' name")
        btn, result = _resolve_dialog_button(dlg, btn_name)
        if async_dispatch:
            return DeferredAction(
                {"dispatched": True, **result},
                lambda: btn.click() if _is_alive(btn) else None,
            )
        btn.click()
        return result
    if action == "set_file":
        if not isinstance(dlg, QFileDialog):
            raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QFileDialog")
        raw_file = params.get("file_path", params.get("path"))
        if raw_file is None or not str(raw_file).strip():
            raise BridgeError(
                "BAD_REQUEST", "dialog_action 'set_file' requires 'file_path' or 'path'"
            )
        target_path = Path(str(raw_file)).expanduser().resolve()
        file_mode = dlg.fileMode()
        dirs_only = bool(dlg.testOption(QFileDialog.Option.ShowDirsOnly))
        is_dir_mode = dirs_only or file_mode == QFileDialog.FileMode.Directory
        if is_dir_mode:
            if not target_path.exists():
                raise BridgeError("NOT_FOUND", f"directory does not exist: {target_path}")
            if not target_path.is_dir():
                raise BridgeError(
                    "BAD_REQUEST",
                    f"QFileDialog directory mode requires a directory, got: {target_path}",
                )
        elif file_mode in (QFileDialog.FileMode.ExistingFile, QFileDialog.FileMode.ExistingFiles):
            if not target_path.exists():
                raise BridgeError("NOT_FOUND", f"file does not exist: {target_path}")
            if not target_path.is_file():
                raise BridgeError(
                    "BAD_REQUEST",
                    f"QFileDialog existing-file mode requires a regular file, got: {target_path}",
                )
        else:
            if not target_path.parent.exists():
                raise BridgeError(
                    "NOT_FOUND", f"parent directory does not exist: {target_path.parent}"
                )
            if not target_path.parent.is_dir() or target_path.is_dir():
                raise BridgeError(
                    "BAD_REQUEST", f"invalid file path for QFileDialog: {target_path}"
                )

        do_accept = bool(params.get("accept", True))
        result = {"file_path": str(target_path), "accepted": do_accept}
        if async_dispatch:
            return DeferredAction(
                {"dispatched": True, **result},
                lambda: _apply_file_dialog_path(
                    dlg,
                    target_path,
                    is_dir_mode=is_dir_mode,
                    do_accept=do_accept,
                ),
            )
        _apply_file_dialog_path(
            dlg,
            target_path,
            is_dir_mode=is_dir_mode,
            do_accept=do_accept,
        )
        if do_accept:
            if not _is_alive(dlg) or dlg.result() != int(QDialog.DialogCode.Accepted):
                raise BridgeError("NOT_READY", f"QFileDialog rejected path: {target_path}")
            selected = dlg.selectedFiles()
            actual_path = (
                str(Path(selected[0]).expanduser().resolve()) if selected else str(target_path)
            )
            return {"file_path": actual_path, "accepted": True}
        return result
    if action == "set_color":
        if not isinstance(dlg, QColorDialog):
            raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QColorDialog")
        raw_color = str(params.get("color") or "").strip()
        color = QColor(raw_color)
        if not color.isValid():
            raise BridgeError("BAD_REQUEST", f"invalid color value: {raw_color!r}")
        do_accept = bool(params.get("accept", False))
        result = {"color": color.name(), "accepted": do_accept}

        def _apply_color() -> None:
            if not _is_alive(dlg):
                return
            dlg.setCurrentColor(color)
            if do_accept and _is_alive(dlg):
                dlg.accept()

        if async_dispatch:
            return DeferredAction({"dispatched": True, **result}, _apply_color)
        _apply_color()
        return result

    raise BridgeError("BAD_REQUEST", f"unknown dialog_action: {action!r}")


def dispatch_action(
    method: str,
    win: Any,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    """Dispatch an RPC action by method name, supporting two-phase async execution."""
    handler = ACTIONS.get(method)
    if handler is None:
        raise BridgeError("UNKNOWN_METHOD", f"unknown RPC method: {method!r}")
    if method in _ASYNC_METHODS:
        return handler(win, params, async_dispatch=async_dispatch)
    return handler(win, params)


ACTIONS: dict[str, ActionHandler] = {
    "ping": _handle_ping,
    "get_state": _handle_get_state,
    "dump_tree": _handle_dump_tree,
    "query": _handle_query,
    "get_widget_info": _handle_get_widget_info,
    "click": _handle_click,
    "double_click": _handle_double_click,
    "right_click": _handle_right_click,
    "hover": _handle_hover,
    "leave": _handle_leave,
    "key_press": _handle_key_press,
    "type_text": _handle_type_text,
    "set_text": _handle_set_text,
    "select_combo": _handle_select_combo,
    "select_list_item": _handle_select_list_item,
    "click_tab": _handle_click_tab,
    "trigger_action": _handle_trigger_action,
    "drag_drop_mime": _handle_drag_drop_mime,
    "mouse_drag": _handle_mouse_drag,
    "screenshot": _handle_screenshot,
    "set_window_size": _handle_set_window_size,
    "clear_focus": _handle_clear_focus,
    "close_window": _handle_close_window,
    "process_events": _handle_process_events,
    "dialog_action": _handle_dialog_action,
}
