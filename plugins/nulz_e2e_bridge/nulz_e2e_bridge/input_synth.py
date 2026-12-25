"""Pure Qt event synthesis using QApplication.sendEvent (zero PySide6.QtTest dependency)."""

from __future__ import annotations

import contextlib
import weakref
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QByteArray, QEvent, QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import (
    QContextMenuEvent,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QEnterEvent,
    QKeyEvent,
    QMouseEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QCheckBox,
    QComboBox,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QRadioButton,
    QSplitter,
    QSplitterHandle,
    QStyle,
    QStyleOptionButton,
    QTabBar,
    QTabWidget,
    QTextEdit,
    QWidget,
)

from .locators import BridgeError, _is_alive, _strip_mnemonic

_NO_DESCEND_TYPES = (
    QAbstractButton,
    QLineEdit,
    QComboBox,
    QCheckBox,
    QRadioButton,
    QTabBar,
    QSplitterHandle,
    QMenu,
)

_MOUSE_BUTTONS: dict[str, Qt.MouseButton] = {
    "left": Qt.MouseButton.LeftButton,
    "right": Qt.MouseButton.RightButton,
    "middle": Qt.MouseButton.MiddleButton,
}

_DROP_ACTIONS: dict[str, Qt.DropAction] = {
    "copy": Qt.DropAction.CopyAction,
    "move": Qt.DropAction.MoveAction,
    "link": Qt.DropAction.LinkAction,
}

_MODIFIER_MAP: dict[str, Qt.KeyboardModifier] = {
    "ctrl": Qt.KeyboardModifier.ControlModifier,
    "control": Qt.KeyboardModifier.ControlModifier,
    "shift": Qt.KeyboardModifier.ShiftModifier,
    "alt": Qt.KeyboardModifier.AltModifier,
    "option": Qt.KeyboardModifier.AltModifier,
    "meta": Qt.KeyboardModifier.MetaModifier,
    "cmd": Qt.KeyboardModifier.MetaModifier,
    "command": Qt.KeyboardModifier.MetaModifier,
    "super": Qt.KeyboardModifier.MetaModifier,
}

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

_hovered_refs: list[weakref.ReferenceType[QWidget]] = []


def parse_modifiers(modifiers: list[str] | tuple[str, ...] | None) -> Qt.KeyboardModifier:
    flags = Qt.KeyboardModifier.NoModifier
    if not modifiers:
        return flags
    for raw in modifiers:
        token = str(raw).strip().lower()
        if not token:
            continue
        mod = _MODIFIER_MAP.get(token)
        if mod is None:
            raise BridgeError("BAD_REQUEST", f"unknown keyboard modifier: {raw!r}")
        flags |= mod
    return flags


def parse_mouse_button(button: str) -> Qt.MouseButton:
    btn = _MOUSE_BUTTONS.get(str(button or "left").strip().lower())
    if btn is None:
        raise BridgeError("BAD_REQUEST", f"unknown mouse button: {button!r}")
    return btn


def parse_drop_action(action: str) -> Qt.DropAction:
    act = _DROP_ACTIONS.get(str(action or "copy").strip().lower())
    if act is None:
        raise BridgeError("BAD_REQUEST", f"unknown drop action: {action!r}")
    return act


def parse_pos(widget: QWidget, pos: Any) -> QPoint:
    if pos is None:
        if isinstance(widget, (QCheckBox, QRadioButton)):
            opt = QStyleOptionButton()
            widget.initStyleOption(opt)
            sub_elem = (
                QStyle.SubElement.SE_CheckBoxClickRect
                if isinstance(widget, QCheckBox)
                else QStyle.SubElement.SE_RadioButtonClickRect
            )
            hit_rect = widget.style().subElementRect(sub_elem, opt, widget)
            if hit_rect.isValid() and not hit_rect.isEmpty():
                return hit_rect.center()
        rect = widget.rect()
        return rect.center() if rect.isValid() and not rect.isEmpty() else QPoint(0, 0)
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        return QPoint(round(float(pos["x"])), round(float(pos["y"])))
    if isinstance(pos, (list, tuple)) and len(pos) == 2:
        return QPoint(round(float(pos[0])), round(float(pos[1])))
    raise BridgeError("BAD_REQUEST", f"invalid pos value: {pos!r}")


def _is_no_descend(widget: QWidget) -> bool:
    return isinstance(widget, _NO_DESCEND_TYPES) or type(widget).__name__ == "_EdgeResizeHandle"


def resolve_event_target(
    widget: QWidget,
    pos: Any = None,
    *,
    resolve_child: bool = True,
    splitter_handle_index: int | None = None,
) -> tuple[QWidget, QPoint, QPoint]:
    """Resolve the receiving widget and its local/global coordinates."""
    target = widget
    if isinstance(widget, QSplitter) and splitter_handle_index is not None:
        handle = widget.handle(int(splitter_handle_index))
        if handle is None:
            raise BridgeError(
                "NOT_FOUND",
                f"QSplitter has no handle at index {splitter_handle_index}",
            )
        target = handle
        local_pt = parse_pos(target, pos)
        return target, local_pt, target.mapToGlobal(local_pt)

    local_pt = parse_pos(target, pos)

    if isinstance(target, QAbstractScrollArea):
        viewport = target.viewport()
        if viewport is not None:
            vp_pt = viewport.mapFrom(target, local_pt)
            if viewport.rect().contains(vp_pt):
                target = viewport
                local_pt = vp_pt
    elif resolve_child and not _is_no_descend(target):
        for _ in range(12):
            child = target.childAt(local_pt)
            if child is None or child is target or not child.isVisible() or not child.isEnabled():
                break
            local_pt = child.mapFrom(target, local_pt)
            target = child
            if isinstance(target, QAbstractScrollArea):
                viewport = target.viewport()
                if viewport is not None:
                    vp_pt = viewport.mapFrom(target, local_pt)
                    if viewport.rect().contains(vp_pt):
                        target = viewport
                        local_pt = vp_pt
                break
            if _is_no_descend(target):
                break

    return target, local_pt, target.mapToGlobal(local_pt)


def _apply_click_focus(target: QWidget) -> None:
    policy = target.focusPolicy()
    if policy.value & Qt.FocusPolicy.ClickFocus.value:
        target.setFocus(Qt.FocusReason.MouseFocusReason)


def _send_mouse_event(
    target: QWidget,
    event_type: QEvent.Type,
    local_pt: QPoint,
    global_pt: QPoint,
    button: Qt.MouseButton,
    buttons: Qt.MouseButton,
    modifiers: Qt.KeyboardModifier,
) -> bool:
    ev = QMouseEvent(
        event_type,
        QPointF(local_pt),
        QPointF(global_pt),
        button,
        buttons,
        modifiers,
    )
    return bool(QApplication.sendEvent(target, ev))


def prepare_click(
    widget: QWidget,
    *,
    pos: Any = None,
    button: str = "left",
    modifiers: list[str] | tuple[str, ...] = (),
    resolve_child: bool = True,
    splitter_handle_index: int | None = None,
) -> tuple[QWidget, Callable[[], None]]:
    btn = parse_mouse_button(button)
    mods = parse_modifiers(modifiers)
    target, local_pt, global_pt = resolve_event_target(
        widget,
        pos,
        resolve_child=resolve_child,
        splitter_handle_index=splitter_handle_index,
    )

    def _dispatch() -> None:
        if not _is_alive(target):
            return
        _apply_click_focus(target)
        if not _is_alive(target):
            return
        _send_mouse_event(target, QEvent.Type.MouseButtonPress, local_pt, global_pt, btn, btn, mods)
        if _is_alive(target):
            _send_mouse_event(
                target,
                QEvent.Type.MouseButtonRelease,
                local_pt,
                global_pt,
                btn,
                Qt.MouseButton.NoButton,
                mods,
            )

    return target, _dispatch


def click(
    widget: QWidget,
    *,
    pos: Any = None,
    button: str = "left",
    modifiers: list[str] | tuple[str, ...] = (),
    resolve_child: bool = True,
    splitter_handle_index: int | None = None,
) -> QWidget:
    target, dispatch = prepare_click(
        widget,
        pos=pos,
        button=button,
        modifiers=modifiers,
        resolve_child=resolve_child,
        splitter_handle_index=splitter_handle_index,
    )
    dispatch()
    return target


def prepare_double_click(
    widget: QWidget,
    *,
    pos: Any = None,
    button: str = "left",
    modifiers: list[str] | tuple[str, ...] = (),
    resolve_child: bool = True,
) -> tuple[QWidget, Callable[[], None]]:
    btn = parse_mouse_button(button)
    mods = parse_modifiers(modifiers)
    target, local_pt, global_pt = resolve_event_target(widget, pos, resolve_child=resolve_child)

    def _dispatch() -> None:
        if not _is_alive(target):
            return
        _apply_click_focus(target)
        for ev_type, buttons in (
            (QEvent.Type.MouseButtonPress, btn),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
            (QEvent.Type.MouseButtonDblClick, btn),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
        ):
            if not _is_alive(target):
                return
            _send_mouse_event(target, ev_type, local_pt, global_pt, btn, buttons, mods)

    return target, _dispatch


def double_click(
    widget: QWidget,
    *,
    pos: Any = None,
    button: str = "left",
    modifiers: list[str] | tuple[str, ...] = (),
    resolve_child: bool = True,
) -> QWidget:
    target, dispatch = prepare_double_click(
        widget,
        pos=pos,
        button=button,
        modifiers=modifiers,
        resolve_child=resolve_child,
    )
    dispatch()
    return target


def prepare_right_click(
    widget: QWidget,
    *,
    pos: Any = None,
    modifiers: list[str] | tuple[str, ...] = (),
    context_menu: bool = True,
    resolve_child: bool = True,
) -> tuple[QWidget, Callable[[], None]]:
    mods = parse_modifiers(modifiers)
    target, local_pt, global_pt = resolve_event_target(widget, pos, resolve_child=resolve_child)

    def _dispatch() -> None:
        if not _is_alive(target):
            return
        _apply_click_focus(target)
        if not _is_alive(target):
            return
        _send_mouse_event(
            target,
            QEvent.Type.MouseButtonPress,
            local_pt,
            global_pt,
            Qt.MouseButton.RightButton,
            Qt.MouseButton.RightButton,
            mods,
        )
        if not _is_alive(target):
            return
        _send_mouse_event(
            target,
            QEvent.Type.MouseButtonRelease,
            local_pt,
            global_pt,
            Qt.MouseButton.RightButton,
            Qt.MouseButton.NoButton,
            mods,
        )
        if context_menu and _is_alive(target):
            # Qt converts QContextMenuEvent into customContextMenuRequested automatically
            # when contextMenuPolicy is CustomContextMenu, and invokes contextMenuEvent otherwise.
            ctx_ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local_pt, global_pt, mods)
            QApplication.sendEvent(target, ctx_ev)

    return target, _dispatch


def right_click(
    widget: QWidget,
    *,
    pos: Any = None,
    modifiers: list[str] | tuple[str, ...] = (),
    context_menu: bool = True,
    resolve_child: bool = True,
) -> QWidget:
    target, dispatch = prepare_right_click(
        widget,
        pos=pos,
        modifiers=modifiers,
        context_menu=context_menu,
        resolve_child=resolve_child,
    )
    dispatch()
    return target


def hover(widget: QWidget, *, pos: Any = None, resolve_child: bool = False) -> QWidget:
    global _hovered_refs
    target, local_pt, global_pt = resolve_event_target(widget, pos, resolve_child=resolve_child)
    live_prev = [w for ref in _hovered_refs if (w := ref()) is not None and _is_alive(w)]
    kept_rev: list[QWidget] = []
    for prev in reversed(live_prev):
        if not _is_alive(prev):
            continue
        keep = False
        if prev is target:
            keep = True
        else:
            with contextlib.suppress(RuntimeError):
                keep = bool(_is_alive(target) and prev.isAncestorOf(target))
        if keep:
            kept_rev.append(prev)
        else:
            with contextlib.suppress(RuntimeError):
                QApplication.sendEvent(prev, QEvent(QEvent.Type.Leave))
    kept = list(reversed(kept_rev))
    if not _is_alive(target):
        _hovered_refs = [weakref.ref(w) for w in kept if _is_alive(w)]
        return target
    if not any(w is target for w in kept):
        win = target.window()
        scene_pt = target.mapTo(win, local_pt) if win is not None else local_pt
        enter_ev = QEnterEvent(QPointF(local_pt), QPointF(scene_pt), QPointF(global_pt))
        QApplication.sendEvent(target, enter_ev)
        if _is_alive(target):
            kept.append(target)
    if _is_alive(target):
        _send_mouse_event(
            target,
            QEvent.Type.MouseMove,
            local_pt,
            global_pt,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    _hovered_refs = [weakref.ref(w) for w in kept if _is_alive(w)]
    return target


def leave(widget: QWidget | None = None) -> QWidget | None:
    global _hovered_refs
    live = [w for ref in _hovered_refs if (w := ref()) is not None and _is_alive(w)]
    if widget is None:
        _hovered_refs = []
        deepest = live[-1] if live else None
        for cur in reversed(live):
            if _is_alive(cur):
                with contextlib.suppress(RuntimeError):
                    QApplication.sendEvent(cur, QEvent(QEvent.Type.Leave))
        return deepest if _is_alive(deepest) else None

    to_leave: list[QWidget] = []
    remaining: list[QWidget] = []
    for cur in live:
        match = False
        if cur is widget:
            match = True
        else:
            with contextlib.suppress(RuntimeError):
                match = bool(_is_alive(widget) and widget.isAncestorOf(cur))
        if match:
            to_leave.append(cur)
        else:
            remaining.append(cur)
    _hovered_refs = [weakref.ref(w) for w in remaining if _is_alive(w)]
    for cur in reversed(to_leave):
        if _is_alive(cur):
            with contextlib.suppress(RuntimeError):
                QApplication.sendEvent(cur, QEvent(QEvent.Type.Leave))
    if not any(cur is widget for cur in to_leave):
        try:
            QApplication.sendEvent(widget, QEvent(QEvent.Type.Leave))
        except RuntimeError:
            return None
    return widget if _is_alive(widget) else None


def _resolve_key(key: str, text: str) -> tuple[int, str]:
    raw = str(key)
    special = _SPECIAL_KEYS.get(raw.strip().lower())
    if special is not None:
        qt_key, default_txt = special
        return int(qt_key.value), text if text else default_txt
    if len(raw) == 1:
        ch = raw
        if ch == "\n":
            return int(Qt.Key.Key_Return.value), text if text else "\r"
        if ch == "\t":
            return int(Qt.Key.Key_Tab.value), text if text else "\t"
        key_code = ord(ch.upper()) if ch.isascii() and ch.isprintable() else 0
        return key_code, text if text else ch
    raise BridgeError("BAD_REQUEST", f"unknown key name: {key!r}")


def prepare_key_press(
    key: str,
    *,
    modifiers: list[str] | tuple[str, ...] = (),
    widget: QWidget | None = None,
    text: str = "",
) -> tuple[QWidget, Callable[[], None]]:
    target = widget if widget is not None else QApplication.focusWidget()
    if target is None:
        raise BridgeError("NOT_FOUND", "no focused widget available for key_press")
    mods = parse_modifiers(modifiers)
    key_code, eff_text = _resolve_key(key, text)

    def _dispatch() -> None:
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
    target = widget if widget is not None else QApplication.focusWidget()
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


def prepare_drag_drop_mime(
    target: QWidget,
    mime_data: dict[str, Any],
    *,
    pos: Any = None,
    action: str = "copy",
) -> tuple[QWidget, Callable[[], dict[str, Any]]]:
    if not isinstance(mime_data, dict):
        raise BridgeError("BAD_REQUEST", "mime_data must be a JSON object")
    drop_action = parse_drop_action(action)
    mime = QMimeData()
    for key, val in mime_data.items():
        mime_type = str(key)
        raw = val if isinstance(val, bytes) else str(val).encode("utf-8")
        mime.setData(mime_type, QByteArray(raw))
        if mime_type == "text/plain":
            mime.setText(raw.decode("utf-8", "replace"))

    eff_target = target
    local_pt = parse_pos(eff_target, pos)
    if isinstance(eff_target, QAbstractScrollArea):
        viewport = eff_target.viewport()
        if viewport is not None:
            vp_pt = viewport.mapFrom(eff_target, local_pt)
            if viewport.rect().contains(vp_pt):
                eff_target = viewport
                local_pt = vp_pt

    target_name = type(eff_target).__name__

    def _dispatch() -> dict[str, Any]:
        if not _is_alive(eff_target):
            return {
                "enter_accepted": False,
                "move_accepted": False,
                "drop_accepted": False,
                "target": target_name,
            }
        btns = Qt.MouseButton.LeftButton
        mods = Qt.KeyboardModifier.NoModifier

        enter_ev = QDragEnterEvent(local_pt, drop_action, mime, btns, mods)
        QApplication.sendEvent(eff_target, enter_ev)
        if not enter_ev.isAccepted():
            return {
                "enter_accepted": False,
                "move_accepted": False,
                "drop_accepted": False,
                "target": target_name,
            }

        if not _is_alive(eff_target):
            return {
                "enter_accepted": True,
                "move_accepted": False,
                "drop_accepted": False,
                "target": target_name,
            }
        move_ev = QDragMoveEvent(local_pt, drop_action, mime, btns, mods)
        QApplication.sendEvent(eff_target, move_ev)
        if not move_ev.isAccepted():
            if _is_alive(eff_target):
                QApplication.sendEvent(eff_target, QDragLeaveEvent())
            return {
                "enter_accepted": True,
                "move_accepted": False,
                "drop_accepted": False,
                "target": target_name,
            }

        if not _is_alive(eff_target):
            return {
                "enter_accepted": True,
                "move_accepted": True,
                "drop_accepted": False,
                "target": target_name,
            }
        drop_ev = QDropEvent(QPointF(local_pt), drop_action, mime, btns, mods)
        QApplication.sendEvent(eff_target, drop_ev)
        return {
            "enter_accepted": True,
            "move_accepted": True,
            "drop_accepted": bool(drop_ev.isAccepted()),
            "target": target_name,
        }

    return eff_target, _dispatch


def drag_drop_mime(
    target: QWidget,
    mime_data: dict[str, Any],
    *,
    pos: Any = None,
    action: str = "copy",
) -> dict[str, Any]:
    _eff_target, dispatch = prepare_drag_drop_mime(target, mime_data, pos=pos, action=action)
    return dispatch()


def mouse_drag(
    source: QWidget,
    *,
    source_pos: Any = None,
    dx: float = 0.0,
    dy: float = 0.0,
    target: QWidget | None = None,
    target_pos: Any = None,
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

    _apply_click_focus(eff_source)
    _send_mouse_event(
        eff_source,
        QEvent.Type.MouseButtonPress,
        start_local,
        start_global,
        btn,
        btn,
        mods,
    )
    total_steps = max(1, int(steps))
    for i in range(1, total_steps + 1):
        frac = i / total_steps
        gx = round(start_global.x() + (end_global.x() - start_global.x()) * frac)
        gy = round(start_global.y() + (end_global.y() - start_global.y()) * frac)
        cur_global = QPoint(gx, gy)
        cur_local = eff_source.mapFromGlobal(cur_global)
        _send_mouse_event(
            eff_source,
            QEvent.Type.MouseMove,
            cur_local,
            cur_global,
            Qt.MouseButton.NoButton,
            btn,
            mods,
        )

    end_local = eff_source.mapFromGlobal(end_global)
    _send_mouse_event(
        eff_source,
        QEvent.Type.MouseButtonRelease,
        end_local,
        end_global,
        btn,
        Qt.MouseButton.NoButton,
        mods,
    )
    return {
        "start_global": {"x": start_global.x(), "y": start_global.y()},
        "end_global": {"x": end_global.x(), "y": end_global.y()},
        "steps": total_steps,
    }


def prepare_click_tab(
    widget: QWidget,
    *,
    index: int | None = None,
    text: str | None = None,
    button: str = "left",
    double_click_tab: bool = False,
    context_menu: bool = False,
) -> tuple[dict[str, Any], Callable[[], None]]:
    parse_mouse_button(button)
    tabbar: QTabBar | None = None
    if isinstance(widget, QTabBar):
        tabbar = widget
    elif isinstance(widget, QTabWidget):
        tabbar = widget.tabBar()
    else:
        inner = getattr(widget, "qtabbar", None)
        if isinstance(inner, QTabBar):
            tabbar = inner
    if tabbar is None:
        raise BridgeError(
            "BAD_REQUEST", f"widget {type(widget).__name__} is not a QTabBar or QTabWidget"
        )

    if index is not None:
        if isinstance(index, bool) or not isinstance(index, int):
            raise BridgeError("BAD_REQUEST", f"tab index must be an integer, got {index!r}")
        idx = index
        if idx < 0 or idx >= tabbar.count():
            raise BridgeError(
                "NOT_FOUND",
                f"tab index {idx} out of range (count={tabbar.count()})",
            )
    elif text is not None:
        needle = str(text)
        idx = -1
        for i in range(tabbar.count()):
            raw = tabbar.tabText(i)
            if raw == needle or _strip_mnemonic(raw) == needle:
                idx = i
                break
        if idx < 0:
            raise BridgeError("NOT_FOUND", f"tab with text {needle!r} not found")
    else:
        raise BridgeError("BAD_REQUEST", "click_tab requires index or text")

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


def click_tab(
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
