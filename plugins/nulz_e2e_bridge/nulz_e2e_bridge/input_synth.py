"""Pure Qt event synthesis using QApplication.sendEvent (zero PySide6.QtTest dependency)."""

from __future__ import annotations

from ._input_extra import (
    click_tab,
    drag_drop_mime,
    key_press,
    mouse_drag,
    prepare_click_tab,
    prepare_drag_drop_mime,
    prepare_key_press,
    resolve_focus_target,
    type_text,
)
from ._input_pointer import (
    click,
    double_click,
    hover,
    leave,
    parse_drop_action,
    parse_modifiers,
    parse_mouse_button,
    parse_pos,
    prepare_click,
    prepare_double_click,
    prepare_right_click,
    resolve_event_target,
    right_click,
)

__all__ = [
    "click",
    "click_tab",
    "double_click",
    "drag_drop_mime",
    "hover",
    "key_press",
    "leave",
    "mouse_drag",
    "parse_drop_action",
    "parse_modifiers",
    "parse_mouse_button",
    "parse_pos",
    "prepare_click",
    "prepare_click_tab",
    "prepare_double_click",
    "prepare_drag_drop_mime",
    "prepare_key_press",
    "prepare_right_click",
    "resolve_event_target",
    "resolve_focus_target",
    "right_click",
    "type_text",
]
