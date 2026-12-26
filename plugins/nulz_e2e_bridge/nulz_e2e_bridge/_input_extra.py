"""Keyboard, drag-and-drop, mouse drag, and tab-bar event synthesis."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QByteArray, QEvent, QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QLineEdit,
    QPlainTextEdit,
    QTabBar,
    QTabWidget,
    QTextEdit,
    QWidget,
)

from ._input_pointer import (
    MouseEventSpec,
    apply_click_focus,
    map_into_viewport,
    parse_drop_action,
    parse_modifiers,
    parse_mouse_button,
    parse_pos,
    prepare_click,
    prepare_double_click,
    prepare_right_click,
    resolve_event_target,
    send_mouse_event,
)
from .locators import BridgeError, _is_alive, _strip_mnemonic

if TYPE_CHECKING:
    from collections.abc import Callable

_SPECIAL_KEYS: dict[str, tuple[Qt.Key, str]] = {
    "return": (Qt.Key.Key_Return, "\r"),
    "enter": (Qt.Key.Key_Enter, "\r"),
    "escape": (Qt.Key.Key_Escape, ""),
    "esc": (Qt.Key.Key_Escape, ""),
    "tab": (Qt.Key.Key_Tab, "\t"),
    "backtab": (Qt.Key.Key_Backtab, ""),
    "space": (Qt.Key.Key_Space, " "),
    "backspace": (Qt.Key.Key_Backspace, "\b"),
    "delete": (Qt.Key.Key_Delete, ""),
    "del": (Qt.Key.Key_Delete, ""),
    "insert": (Qt.Key.Key_Insert, ""),
    "ins": (Qt.Key.Key_Insert, ""),
    "up": (Qt.Key.Key_Up, ""),
    "down": (Qt.Key.Key_Down, ""),
    "left": (Qt.Key.Key_Left, ""),
    "right": (Qt.Key.Key_Right, ""),
    "home": (Qt.Key.Key_Home, ""),
    "end": (Qt.Key.Key_End, ""),
    "pageup": (Qt.Key.Key_PageUp, ""),
    "pgup": (Qt.Key.Key_PageUp, ""),
    "pagedown": (Qt.Key.Key_PageDown, ""),
    "pgdn": (Qt.Key.Key_PageDown, ""),
    "f1": (Qt.Key.Key_F1, ""),
    "f2": (Qt.Key.Key_F2, ""),
    "f3": (Qt.Key.Key_F3, ""),
    "f4": (Qt.Key.Key_F4, ""),
    "f5": (Qt.Key.Key_F5, ""),
    "f6": (Qt.Key.Key_F6, ""),
    "f7": (Qt.Key.Key_F7, ""),
    "f8": (Qt.Key.Key_F8, ""),
    "f9": (Qt.Key.Key_F9, ""),
    "f10": (Qt.Key.Key_F10, ""),
    "f11": (Qt.Key.Key_F11, ""),
    "f12": (Qt.Key.Key_F12, ""),
    "plus": (Qt.Key.Key_Plus, "+"),
    "minus": (Qt.Key.Key_Minus, "-"),
    "comma": (Qt.Key.Key_Comma, ","),
    "period": (Qt.Key.Key_Period, "."),
    "slash": (Qt.Key.Key_Slash, "/"),
    "backslash": (Qt.Key.Key_Backslash, "\\"),
    "equal": (Qt.Key.Key_Equal, "="),
}


def _resolve_key(key: str, text: str) -> tuple[int, str]:
    raw = str(key)
    special = _SPECIAL_KEYS.get(raw.strip().lower())
    if special is not None:
        qt_key, default_txt = special
        return int(qt_key.value), text or default_txt
    if len(raw) == 1:
        ch = raw
        if ch == "\n":
            return int(Qt.Key.Key_Return.value), text or "\r"
        if ch == "\t":
            return int(Qt.Key.Key_Tab.value), text or "\t"
        key_code = ord(ch.upper()) if ch.isascii() and ch.isprintable() else 0
        return key_code, text or ch
    raise BridgeError("BAD_REQUEST", f"unknown key name: {key!r}")


def resolve_focus_target(fallback: QWidget | None = None) -> QWidget | None:
    """Resolve the active keyboard target, preferring an open modal over stale main-window focus."""
    focused = QApplication.focusWidget()
    modal = QApplication.activeModalWidget()
    if modal is not None and _is_alive(modal):
        if (
            focused is not None
            and _is_alive(focused)
            and (focused is modal or modal.isAncestorOf(focused))
        ):
            return focused
        modal_focus = modal.focusWidget()
        if _is_alive(modal_focus):
            return modal_focus
        return modal
    if focused is not None and _is_alive(focused):
        return focused
    if fallback is not None and _is_alive(fallback):
        return fallback
    return None


def prepare_key_press(
    key: str,
    *,
    modifiers: list[str] | tuple[str, ...] = (),
    widget: QWidget | None = None,
    text: str = "",
) -> tuple[QWidget, Callable[[], None]]:
    target = widget if widget is not None else resolve_focus_target()
    if target is None:
        raise BridgeError("NOT_FOUND", "no focused widget available for key_press")
    mods = parse_modifiers(modifiers)
    key_code, eff_text = _resolve_key(key, text)

    def _dispatch() -> None:
        if not _is_alive(target):
            return
        if QApplication.activeWindow() is None:
            target.window().activateWindow()
            QApplication.processEvents()
            if not _is_alive(target):
                return
        press_ev = QKeyEvent(QEvent.Type.KeyPress, key_code, mods, eff_text)
        QApplication.sendEvent(target, press_ev)
        if _is_alive(target):
            release_ev = QKeyEvent(QEvent.Type.KeyRelease, key_code, mods, eff_text)
            QApplication.sendEvent(target, release_ev)

    return target, _dispatch


def key_press(
    key: str,
    *,
    modifiers: list[str] | tuple[str, ...] = (),
    widget: QWidget | None = None,
    text: str = "",
) -> QWidget:
    target, dispatch = prepare_key_press(key, modifiers=modifiers, widget=widget, text=text)
    dispatch()
    return target


def type_text(
    text: str,
    *,
    widget: QWidget | None = None,
    clear: bool = False,
) -> QWidget:
    target = widget if widget is not None else resolve_focus_target()
    if target is None:
        raise BridgeError("NOT_FOUND", "no focused widget available for type_text")
    target.setFocus(Qt.FocusReason.MouseFocusReason)
    if clear:
        if isinstance(target, (QLineEdit, QPlainTextEdit, QTextEdit)):
            target.clear()
        else:
            key_press("A", modifiers=("Ctrl",), widget=target)
            key_press("Backspace", widget=target)
    for ch in str(text):
        key_press(ch, widget=target, text="" if ch == "\n" else ch)
    return target


def _build_mime_data(mime_data: dict[str, Any]) -> QMimeData:
    if not isinstance(mime_data, dict):
        raise BridgeError("BAD_REQUEST", "mime_data must be a JSON object")
    mime = QMimeData()
    for key, val in mime_data.items():
        mime_type = str(key)
        raw = val if isinstance(val, bytes) else str(val).encode("utf-8")
        mime.setData(mime_type, QByteArray(raw))
        if mime_type == "text/plain":
            mime.setText(raw.decode("utf-8", "replace"))
    return mime


def _dnd_result(
    target_name: str,
    *,
    enter: bool = False,
    move: bool = False,
    drop: bool = False,
) -> dict[str, Any]:
    return {
        "enter_accepted": enter,
        "move_accepted": move,
        "drop_accepted": drop,
        "target": target_name,
    }


def _dispatch_drag_drop(
    eff_target: QWidget,
    local_pt: QPoint,
    drop_action: Qt.DropAction,
    mime: QMimeData,
) -> dict[str, Any]:
    target_name = type(eff_target).__name__
    if not _is_alive(eff_target):
        return _dnd_result(target_name)
    btns = Qt.MouseButton.LeftButton
    mods = Qt.KeyboardModifier.NoModifier

    enter_ev = QDragEnterEvent(local_pt, drop_action, mime, btns, mods)
    QApplication.sendEvent(eff_target, enter_ev)
    if not enter_ev.isAccepted():
        return _dnd_result(target_name)
    if not _is_alive(eff_target):
        return _dnd_result(target_name, enter=True)

    move_ev = QDragMoveEvent(local_pt, drop_action, mime, btns, mods)
    QApplication.sendEvent(eff_target, move_ev)
    if not move_ev.isAccepted():
        if _is_alive(eff_target):
            QApplication.sendEvent(eff_target, QDragLeaveEvent())
        return _dnd_result(target_name, enter=True)
    if not _is_alive(eff_target):
        return _dnd_result(target_name, enter=True, move=True)

    drop_ev = QDropEvent(QPointF(local_pt), drop_action, mime, btns, mods)
    QApplication.sendEvent(eff_target, drop_ev)
    return _dnd_result(target_name, enter=True, move=True, drop=bool(drop_ev.isAccepted()))


def prepare_drag_drop_mime(
    target: QWidget,
    mime_data: dict[str, Any],
    *,
    pos: object = None,
    action: str = "copy",
) -> tuple[QWidget, Callable[[], dict[str, Any]]]:
    drop_action = parse_drop_action(action)
    mime = _build_mime_data(mime_data)
    eff_target, local_pt = map_into_viewport(target, parse_pos(target, pos))
    return eff_target, lambda: _dispatch_drag_drop(eff_target, local_pt, drop_action, mime)


def drag_drop_mime(
    target: QWidget,
    mime_data: dict[str, Any],
    *,
    pos: object = None,
    action: str = "copy",
) -> dict[str, Any]:
    _eff_target, dispatch = prepare_drag_drop_mime(target, mime_data, pos=pos, action=action)
    return dispatch()


def mouse_drag(  # noqa: PLR0913 - preserve public keyword-argument signature
    source: QWidget,
    *,
    source_pos: object = None,
    dx: float = 0.0,
    dy: float = 0.0,
    target: QWidget | None = None,
    target_pos: object = None,
    steps: int = 8,
    button: str = "left",
    splitter_handle_index: int | None = None,
) -> dict[str, Any]:
    btn = parse_mouse_button(button)
    mods = Qt.KeyboardModifier.NoModifier
    eff_source, start_local, start_global = resolve_event_target(
        source,
        source_pos,
        resolve_child=False,
        splitter_handle_index=splitter_handle_index,
    )
    if target is not None:
        _eff_target, _t_local, end_global = resolve_event_target(
            target, target_pos, resolve_child=False
        )
    else:
        end_global = QPoint(
            start_global.x() + round(float(dx)),
            start_global.y() + round(float(dy)),
        )

    apply_click_focus(eff_source)
    send_mouse_event(
        eff_source,
        QEvent.Type.MouseButtonPress,
        MouseEventSpec(start_local, start_global, btn, btn, mods),
    )
    total_steps = max(1, int(steps))
    for i in range(1, total_steps + 1):
        frac = i / total_steps
        gx = round(start_global.x() + (end_global.x() - start_global.x()) * frac)
        gy = round(start_global.y() + (end_global.y() - start_global.y()) * frac)
        cur_global = QPoint(gx, gy)
        cur_local = eff_source.mapFromGlobal(cur_global)
        send_mouse_event(
            eff_source,
            QEvent.Type.MouseMove,
            MouseEventSpec(cur_local, cur_global, Qt.MouseButton.NoButton, btn, mods),
        )

    end_local = eff_source.mapFromGlobal(end_global)
    send_mouse_event(
        eff_source,
        QEvent.Type.MouseButtonRelease,
        MouseEventSpec(end_local, end_global, btn, Qt.MouseButton.NoButton, mods),
    )
    return {
        "start_global": {"x": start_global.x(), "y": start_global.y()},
        "end_global": {"x": end_global.x(), "y": end_global.y()},
        "steps": total_steps,
    }


def _resolve_tabbar(widget: QWidget) -> QTabBar:
    if isinstance(widget, QTabBar):
        return widget
    if isinstance(widget, QTabWidget):
        return widget.tabBar()
    inner = getattr(widget, "qtabbar", None)
    if isinstance(inner, QTabBar):
        return inner
    raise BridgeError(
        "BAD_REQUEST", f"widget {type(widget).__name__} is not a QTabBar or QTabWidget"
    )


def _resolve_tab_index(tabbar: QTabBar, *, index: int | None, text: str | None) -> int:
    if index is not None:
        if isinstance(index, bool) or not isinstance(index, int):
            raise BridgeError("BAD_REQUEST", f"tab index must be an integer, got {index!r}")
        if index < 0 or index >= tabbar.count():
            raise BridgeError(
                "NOT_FOUND",
                f"tab index {index} out of range (count={tabbar.count()})",
            )
        return index
    if text is not None:
        needle = str(text)
        for i in range(tabbar.count()):
            raw = tabbar.tabText(i)
            if raw == needle or _strip_mnemonic(raw) == needle:
                return i
        raise BridgeError("NOT_FOUND", f"tab with text {needle!r} not found")
    raise BridgeError("BAD_REQUEST", "click_tab requires index or text")


def prepare_click_tab(  # noqa: PLR0913 - preserve public keyword-argument signature
    widget: QWidget,
    *,
    index: int | None = None,
    text: str | None = None,
    button: str = "left",
    double_click_tab: bool = False,
    context_menu: bool = False,
) -> tuple[dict[str, Any], Callable[[], None]]:
    parse_mouse_button(button)
    tabbar = _resolve_tabbar(widget)
    idx = _resolve_tab_index(tabbar, index=index, text=text)
    tab_text = tabbar.tabText(idx)
    center = tabbar.tabRect(idx).center()
    pos = {"x": center.x(), "y": center.y()}
    if double_click_tab:
        _target, dispatch = prepare_double_click(
            tabbar, pos=pos, button=button, resolve_child=False
        )
    elif button.strip().lower() == "right" or context_menu:
        _target, dispatch = prepare_right_click(
            tabbar, pos=pos, context_menu=True, resolve_child=False
        )
    else:
        _target, dispatch = prepare_click(tabbar, pos=pos, button=button, resolve_child=False)
    return {"index": idx, "text": tab_text}, dispatch


def click_tab(  # noqa: PLR0913 - preserve public keyword-argument signature
    widget: QWidget,
    *,
    index: int | None = None,
    text: str | None = None,
    button: str = "left",
    double_click_tab: bool = False,
    context_menu: bool = False,
) -> dict[str, Any]:
    result, dispatch = prepare_click_tab(
        widget,
        index=index,
        text=text,
        button=button,
        double_click_tab=double_click_tab,
        context_menu=context_menu,
    )
    dispatch()
    return result
