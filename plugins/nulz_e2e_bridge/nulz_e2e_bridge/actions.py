"""JSON-RPC action handlers for the nulz E2E UI automation bridge."""

from __future__ import annotations

import base64
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, Qt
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
    _strip_mnemonic,
    dump_tree,
    find_action,
    find_widgets,
    rect_to_dict,
    resolve_widget,
    widget_info,
)

ActionHandler = Callable[[Any, dict[str, Any]], dict[str, Any]]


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


def _handle_get_state(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    del params
    geom = win.geometry()
    theme_obj = getattr(win, "theme", None)
    theme_name = str(getattr(theme_obj, "name", "")) if theme_obj is not None else ""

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
    matches = find_widgets(win, locator)
    return {"matches": [widget_info(w) for w in matches], "count": len(matches)}


def _handle_get_widget_info(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    return widget_info(widget)


def _handle_click(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    target = input_synth.click(
        widget,
        pos=params.get("pos"),
        button=str(params.get("button", "left")),
        modifiers=tuple(params.get("modifiers") or ()),
        resolve_child=bool(params.get("resolve_child", True)),
        splitter_handle_index=params.get("splitter_handle_index"),
    )
    return {"clicked": True, "widget": widget_info(target)}


def _handle_double_click(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    target = input_synth.double_click(
        widget,
        pos=params.get("pos"),
        button=str(params.get("button", "left")),
        modifiers=tuple(params.get("modifiers") or ()),
        resolve_child=bool(params.get("resolve_child", True)),
    )
    return {"double_clicked": True, "widget": widget_info(target)}


def _handle_right_click(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    target = input_synth.right_click(
        widget,
        pos=params.get("pos"),
        modifiers=tuple(params.get("modifiers") or ()),
        context_menu=bool(params.get("context_menu", True)),
        resolve_child=bool(params.get("resolve_child", True)),
    )
    return {"right_clicked": True, "widget": widget_info(target)}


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


def _handle_key_press(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    if "key" not in params:
        raise BridgeError("BAD_REQUEST", "key_press requires 'key'")
    widget = (
        resolve_widget(win, params["locator"])
        if params.get("locator") is not None
        else (QApplication.focusWidget() or win)
    )
    target = input_synth.key_press(
        str(params["key"]),
        modifiers=tuple(params.get("modifiers") or ()),
        widget=widget,
        text=str(params.get("text", "")),
    )
    return {"pressed": True, "widget": widget_info(target)}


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


def _select_qlist_item(widget: QListWidget, params: dict[str, Any]) -> dict[str, Any]:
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
    widget.setCurrentRow(row)
    if item is not None:
        widget.scrollToItem(item)
        if bool(params.get("double_click", False)):
            rect = widget.visualItemRect(item)
            if rect.isValid():
                center = rect.center()
                input_synth.double_click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )
            else:
                widget.itemDoubleClicked.emit(item)
        elif bool(params.get("click", False)):
            rect = widget.visualItemRect(item)
            if rect.isValid():
                center = rect.center()
                input_synth.click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )
    return {"index": row, "text": item.text() if item is not None else ""}


def _select_qtree_item(widget: QTreeWidget, params: dict[str, Any]) -> dict[str, Any]:
    col = int(params.get("column", 0))
    all_items = _iter_tree_items(widget)
    target: QTreeWidgetItem | None = None

    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    if params.get("user_data") is not None:
        wanted = params["user_data"]
        for item in all_items:
            if item.data(col, Qt.ItemDataRole.UserRole) == wanted:
                target = item
                break
    elif params.get("text") is not None:
        needle = str(params["text"])
        for item in all_items:
            if item.text(col) == needle:
                target = item
                break
    elif params.get("text_contains") is not None:
        needle = str(params["text_contains"]).lower()
        for item in all_items:
            if needle in item.text(col).lower():
                target = item
                break
    elif raw_idx is not None:
        idx = int(raw_idx)
        if 0 <= idx < len(all_items):
            target = all_items[idx]
    else:
        raise BridgeError(
            "BAD_REQUEST",
            "select_list_item on QTreeWidget requires user_data, text, text_contains, or index",
        )

    if target is None:
        raise BridgeError("NOT_FOUND", "matching tree item not found")

    if bool(params.get("expand", True)):
        parent = target.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()

    widget.setCurrentItem(target)
    widget.scrollToItem(target)
    if bool(params.get("double_click", False)):
        rect = widget.visualItemRect(target)
        if rect.isValid():
            center = rect.center()
            input_synth.double_click(
                widget.viewport(),
                pos={"x": center.x(), "y": center.y()},
                resolve_child=False,
            )
        else:
            widget.itemDoubleClicked.emit(target, col)
    elif bool(params.get("click", False)):
        rect = widget.visualItemRect(target)
        if rect.isValid():
            center = rect.center()
            input_synth.click(
                widget.viewport(),
                pos={"x": center.x(), "y": center.y()},
                resolve_child=False,
            )

    raw_data = target.data(col, Qt.ItemDataRole.UserRole)
    return {
        "text": target.text(col),
        "user_data": raw_data if isinstance(raw_data, (str, int, float, bool)) else None,
    }


def _select_qtable_row(widget: QTableWidget, params: dict[str, Any]) -> dict[str, Any]:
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

    widget.selectRow(row)
    widget.setCurrentCell(row, col)
    item = widget.item(row, col)
    if item is not None:
        widget.scrollToItem(item)
        rect = widget.visualItemRect(item)
        if rect.isValid():
            center = rect.center()
            if bool(params.get("double_click", False)):
                input_synth.double_click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )
            elif bool(params.get("click", False)):
                input_synth.click(
                    widget.viewport(),
                    pos={"x": center.x(), "y": center.y()},
                    resolve_child=False,
                )
    return {"row": row, "index": row, "text": item.text() if item is not None else ""}


def _handle_select_list_item(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    if isinstance(widget, QListWidget):
        return _select_qlist_item(widget, params)
    if isinstance(widget, QTreeWidget):
        return _select_qtree_item(widget, params)
    if isinstance(widget, QTableWidget):
        return _select_qtable_row(widget, params)
    raise BridgeError(
        "BAD_REQUEST",
        f"widget {type(widget).__name__} is not a QListWidget, QTableWidget, or QTreeWidget",
    )


def _handle_click_tab(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, _extract_locator(params))
    return input_synth.click_tab(
        widget,
        index=params.get("index"),
        text=params.get("text"),
        button=str(params.get("button", "left")),
        double_click_tab=bool(params.get("double_click", False)),
        context_menu=bool(params.get("context_menu", False)),
    )


def _handle_trigger_action(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    action = find_action(
        win,
        e2e_id=str(params["e2e_id"]) if params.get("e2e_id") is not None else None,
        action_key=str(params["action_key"]) if params.get("action_key") is not None else None,
        text=str(params["text"]) if params.get("text") is not None else None,
        strict=bool(params.get("strict", False)),
    )
    if not action.isEnabled() and not bool(params.get("force", False)):
        raise BridgeError("NOT_READY", f"action {action.text()!r} is disabled")
    action.trigger()
    return {
        "triggered": True,
        "text": action.text(),
        "e2e_id": str(action.property("e2e_id") or ""),
        "checked": bool(action.isChecked()) if action.isCheckable() else None,
    }


def _handle_drag_drop_mime(win: Any, params: dict[str, Any]) -> dict[str, Any]:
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
    return input_synth.drag_drop_mime(
        target,
        mime_data,
        pos=params.get("pos"),
        action=str(params.get("action", "copy")),
    )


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


def _handle_close_window(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    target = resolve_widget(win, params["locator"]) if params.get("locator") is not None else win
    closed = bool(target.close())
    return {"closed": closed, "widget": widget_info(target)}


def _handle_process_events(win: Any, params: dict[str, Any]) -> dict[str, Any]:
    del win
    rounds = max(1, min(100, int(params.get("rounds", 2))))
    for _ in range(rounds):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
    return {"processed": True, "rounds": rounds}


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


def _click_dialog_button(dlg: QWidget, button_name: str) -> dict[str, Any]:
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
                        btn.click()
                        return {"clicked": True, "button": btn.text(), "standard_button": name}

    # Fall back to matching visible button text (mnemonic-insensitive).
    for btn in _dialog_buttons(dlg):
        raw = btn.text()
        if raw.strip().lower() == needle or _strip_mnemonic(raw).strip().lower() == needle:
            btn.click()
            return {"clicked": True, "button": raw}

    available = [b.text() for b in _dialog_buttons(dlg)]
    raise BridgeError(
        "NOT_FOUND",
        f"dialog button {button_name!r} not found",
        {"available_buttons": available},
    )


def _handle_dialog_action(win: Any, params: dict[str, Any]) -> dict[str, Any]:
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
        if isinstance(dlg, QDialog):
            dlg.accept()
            return {"accepted": True}
        raise BridgeError("BAD_REQUEST", f"widget {type(dlg).__name__} is not a QDialog")
    if action == "reject":
        if isinstance(dlg, QDialog):
            dlg.reject()
            return {"rejected": True}
        raise BridgeError("BAD_REQUEST", f"widget {type(dlg).__name__} is not a QDialog")
    if action == "close":
        return {"closed": bool(dlg.close())}
    if action == "button":
        btn_name = str(params.get("button") or "")
        if not btn_name:
            raise BridgeError("BAD_REQUEST", "dialog_action 'button' requires 'button' name")
        return _click_dialog_button(dlg, btn_name)
    if action == "set_file":
        if not isinstance(dlg, QFileDialog):
            raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QFileDialog")
        raw_file = params.get("file_path", params.get("path"))
        if raw_file is None or not str(raw_file).strip():
            raise BridgeError(
                "BAD_REQUEST", "dialog_action 'set_file' requires 'file_path' or 'path'"
            )
        target_path = Path(str(raw_file)).expanduser().resolve()
        if target_path.is_dir():
            dlg.setDirectory(str(target_path))
        else:
            dlg.setDirectory(str(target_path.parent))
            dlg.selectFile(str(target_path))
        name_edit = dlg.findChild(QLineEdit, "fileNameEdit")
        if name_edit is not None:
            name_edit.setText(str(target_path))
        if bool(params.get("accept", True)):
            dlg.accept()
        return {"file_path": str(target_path), "accepted": bool(params.get("accept", True))}
    if action == "set_color":
        if not isinstance(dlg, QColorDialog):
            raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QColorDialog")
        raw_color = str(params.get("color") or "").strip()
        color = QColor(raw_color)
        if not color.isValid():
            raise BridgeError("BAD_REQUEST", f"invalid color value: {raw_color!r}")
        dlg.setCurrentColor(color)
        if bool(params.get("accept", False)):
            dlg.accept()
        return {"color": color.name(), "accepted": bool(params.get("accept", False))}

    raise BridgeError("BAD_REQUEST", f"unknown dialog_action: {action!r}")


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
    "close_window": _handle_close_window,
    "process_events": _handle_process_events,
    "dialog_action": _handle_dialog_action,
}
