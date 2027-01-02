"""JSON-RPC action handlers for the nulz E2E UI automation bridge."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget

from . import input_synth
from ._actions_common import ActionHandler, ActionResult, DeferredAction, extract_locator
from ._actions_dialog import (
    close_popup_chain,
    handle_clear_focus,
    handle_close_window,
    handle_dialog_action,
    handle_process_events,
    handle_set_window_size,
)
from ._actions_inspect import (
    handle_dump_tree,
    handle_get_state,
    handle_get_widget_info,
    handle_ping,
    handle_query,
    handle_screenshot,
)
from ._actions_items import (
    handle_click_tab,
    handle_select_combo,
    handle_select_list_item,
    handle_set_value,
)
from ._actions_perf import (
    handle_perf_probe_snapshot,
    handle_perf_probe_start,
    handle_perf_probe_stop,
    handle_perf_widget_snapshot,
)
from ._actions_plugins import handle_get_plugin_host_info, handle_invoke_plugin_mcp_tool
from ._actions_scroll import (
    handle_activate_link,
    handle_get_text_selection,
    handle_scroll_widget,
    handle_set_text_selection,
    handle_wheel,
)
from ._actions_sensors import handle_attach_external_sensor, handle_detach_external_sensor
from .locators import BridgeError, _is_alive, find_action_with_origin, resolve_widget, widget_info

__all__ = ["ACTIONS", "ActionHandler", "ActionResult", "DeferredAction", "dispatch_action"]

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
        "activate_link",
        "close_window",
    }
)


def _handle_click(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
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
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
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
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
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


def _handle_hover(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    target = input_synth.hover(
        widget,
        pos=params.get("pos"),
        resolve_child=bool(params.get("resolve_child", False)),
    )
    return {"hovered": True, "widget": widget_info(target)}


def _handle_leave(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, params["locator"]) if "locator" in params else None
    left = input_synth.leave(widget)
    return {"left": left is not None}


def _handle_key_press(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    if "key" not in params:
        raise BridgeError("BAD_REQUEST", "key_press requires 'key'")
    widget = (
        resolve_widget(win, params["locator"])
        if params.get("locator") is not None
        else input_synth.resolve_focus_target(win)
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


def _handle_type_text(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    if "text" not in params:
        raise BridgeError("BAD_REQUEST", "type_text requires 'text'")
    widget = resolve_widget(win, params["locator"]) if params.get("locator") is not None else None
    target = input_synth.type_text(
        str(params["text"]),
        widget=widget,
        clear=bool(params.get("clear", False)),
    )
    return {"typed": True, "widget": widget_info(target)}


def _handle_set_text(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    if "text" not in params:
        raise BridgeError("BAD_REQUEST", "set_text requires 'text'")
    widget = resolve_widget(win, extract_locator(params))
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


def _handle_trigger_action(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    action, popup = find_action_with_origin(
        win,
        ui_id=str(params["ui_id"]) if params.get("ui_id") is not None else None,
        action_key=str(params["action_key"]) if params.get("action_key") is not None else None,
        text=str(params["text"]) if params.get("text") is not None else None,
        strict=bool(params.get("strict", False)),
    )
    if not action.isEnabled() and not bool(params.get("force", False)):
        raise BridgeError("NOT_READY", f"action {action.text()!r} is disabled")

    action_text = action.text()
    action_ui_id = str(action.property("ui_id") or "")
    checkable = bool(action.isCheckable())
    is_submenu = action.menu() is not None

    def _do_trigger() -> None:
        if popup is not None and not is_submenu:
            close_popup_chain(popup)
        if _is_alive(action):
            action.trigger()

    if async_dispatch:
        return DeferredAction(
            {
                "dispatched": True,
                "triggered": True,
                "text": action_text,
                "ui_id": action_ui_id,
            },
            _do_trigger,
        )

    _do_trigger()
    checked = bool(action.isChecked()) if checkable and _is_alive(action) else None
    return {
        "triggered": True,
        "text": action_text,
        "ui_id": action_ui_id,
        "checked": checked,
    }


def _handle_drag_drop_mime(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    if "target_locator" in params:
        target_loc = extract_locator(params, "target_locator")
    elif "target" in params:
        target_loc = extract_locator(params, "target")
    else:
        target_loc = extract_locator(params)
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
            dispatch,
        )
    return dispatch()


def _handle_mouse_drag(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    src_key = "source_locator" if "source_locator" in params else "source"
    source = resolve_widget(win, extract_locator(params, src_key))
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


def dispatch_action(
    method: str,
    win: QWidget,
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
    "ping": handle_ping,
    "get_state": handle_get_state,
    "dump_tree": handle_dump_tree,
    "query": handle_query,
    "get_widget_info": handle_get_widget_info,
    "click": _handle_click,
    "double_click": _handle_double_click,
    "right_click": _handle_right_click,
    "hover": _handle_hover,
    "leave": _handle_leave,
    "key_press": _handle_key_press,
    "type_text": _handle_type_text,
    "set_text": _handle_set_text,
    "set_value": handle_set_value,
    "select_combo": handle_select_combo,
    "select_list_item": handle_select_list_item,
    "click_tab": handle_click_tab,
    "trigger_action": _handle_trigger_action,
    "drag_drop_mime": _handle_drag_drop_mime,
    "mouse_drag": _handle_mouse_drag,
    "screenshot": handle_screenshot,
    "set_window_size": handle_set_window_size,
    "clear_focus": handle_clear_focus,
    "close_window": handle_close_window,
    "process_events": handle_process_events,
    "dialog_action": handle_dialog_action,
    "attach_external_sensor": handle_attach_external_sensor,
    "detach_external_sensor": handle_detach_external_sensor,
    "get_plugin_host_info": handle_get_plugin_host_info,
    "invoke_plugin_mcp_tool": handle_invoke_plugin_mcp_tool,
    "scroll_widget": handle_scroll_widget,
    "wheel": handle_wheel,
    "set_text_selection": handle_set_text_selection,
    "get_text_selection": handle_get_text_selection,
    "activate_link": handle_activate_link,
    "perf_probe_start": handle_perf_probe_start,
    "perf_probe_stop": handle_perf_probe_stop,
    "perf_probe_snapshot": handle_perf_probe_snapshot,
    "perf_widget_snapshot": handle_perf_widget_snapshot,
}
