"""Pointer parsing, target resolution, mouse click, and hover synthesis."""

from __future__ import annotations

import contextlib
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QEnterEvent, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QCheckBox,
    QComboBox,
    QLineEdit,
    QMenu,
    QRadioButton,
    QSplitter,
    QSplitterHandle,
    QStyle,
    QStyleOptionButton,
    QTabBar,
    QWidget,
)

from .locators import BridgeError, _is_alive, optional_qt

if TYPE_CHECKING:
    from collections.abc import Callable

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

_hovered_refs: list[weakref.ReferenceType[QWidget]] = []


@dataclass(frozen=True)
class MouseEventSpec:
    """Parameters for dispatching a synthesized QMouseEvent."""

    local_pt: QPoint
    global_pt: QPoint
    button: Qt.MouseButton
    buttons: Qt.MouseButton
    modifiers: Qt.KeyboardModifier


def parse_modifiers(modifiers: list[str] | tuple[str, ...] | None) -> Qt.KeyboardModifier:
    flags = Qt.KeyboardModifier.NoModifier
    if modifiers is None or not modifiers:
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


def _coord_to_int(value: object, pos: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise BridgeError("BAD_REQUEST", f"invalid pos value: {pos!r}")
    return round(float(value))


def parse_pos(widget: QWidget, pos: object) -> QPoint:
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
        return QPoint(_coord_to_int(pos["x"], pos), _coord_to_int(pos["y"], pos))
    if isinstance(pos, (list, tuple)) and len(pos) == 2:
        return QPoint(_coord_to_int(pos[0], pos), _coord_to_int(pos[1], pos))
    raise BridgeError("BAD_REQUEST", f"invalid pos value: {pos!r}")


def _is_no_descend(widget: QWidget) -> bool:
    return isinstance(widget, _NO_DESCEND_TYPES) or type(widget).__name__ == "_EdgeResizeHandle"


def _map_from_widget(dest: QWidget, src: QWidget, point: QPoint) -> QPoint:
    return dest.mapFrom(src, point)


def _map_to_global(widget: QWidget, point: QPoint) -> QPoint:
    return widget.mapToGlobal(point)


def map_into_viewport(target: QWidget, local_pt: QPoint) -> tuple[QWidget, QPoint]:
    if isinstance(target, QAbstractScrollArea):
        viewport = optional_qt(target.viewport())
        if viewport is not None:
            vp_pt = _map_from_widget(viewport, target, local_pt)
            if viewport.rect().contains(vp_pt):
                return viewport, vp_pt
    return target, local_pt


def resolve_event_target(
    widget: QWidget,
    pos: object = None,
    *,
    resolve_child: bool = True,
    splitter_handle_index: int | None = None,
) -> tuple[QWidget, QPoint, QPoint]:
    """Resolve the receiving widget and its local/global coordinates."""
    target = widget
    if isinstance(widget, QSplitter) and splitter_handle_index is not None:
        handle = optional_qt(widget.handle(int(splitter_handle_index)))
        if handle is None:
            raise BridgeError(
                "NOT_FOUND",
                f"QSplitter has no handle at index {splitter_handle_index}",
            )
        local_pt = parse_pos(handle, pos)
        return handle, local_pt, _map_to_global(handle, local_pt)

    local_pt = parse_pos(target, pos)
    if isinstance(target, QAbstractScrollArea):
        target, local_pt = map_into_viewport(target, local_pt)
    elif resolve_child and not _is_no_descend(target):
        for _ in range(12):
            child = optional_qt(target.childAt(local_pt))
            if child is None or child is target or not child.isVisible() or not child.isEnabled():
                break
            local_pt = _map_from_widget(child, target, local_pt)
            target = child
            if isinstance(target, QAbstractScrollArea):
                target, local_pt = map_into_viewport(target, local_pt)
                break
            if _is_no_descend(target):
                break

    return target, local_pt, _map_to_global(target, local_pt)


def apply_click_focus(target: QWidget) -> None:
    policy = target.focusPolicy()
    if policy.value & Qt.FocusPolicy.ClickFocus.value:
        target.setFocus(Qt.FocusReason.MouseFocusReason)


def send_mouse_event(
    target: QWidget,
    event_type: QEvent.Type,
    spec: MouseEventSpec,
) -> bool:
    ev = QMouseEvent(
        event_type,
        QPointF(spec.local_pt),
        QPointF(spec.global_pt),
        spec.button,
        spec.buttons,
        spec.modifiers,
    )
    return bool(QApplication.sendEvent(target, ev))


def prepare_click(  # noqa: PLR0913 - preserve public keyword-argument signature
    widget: QWidget,
    *,
    pos: object = None,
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
        apply_click_focus(target)
        if not _is_alive(target):
            return
        send_mouse_event(
            target,
            QEvent.Type.MouseButtonPress,
            MouseEventSpec(local_pt, global_pt, btn, btn, mods),
        )
        if _is_alive(target):
            send_mouse_event(
                target,
                QEvent.Type.MouseButtonRelease,
                MouseEventSpec(local_pt, global_pt, btn, Qt.MouseButton.NoButton, mods),
            )

    return target, _dispatch


def click(  # noqa: PLR0913 - preserve public keyword-argument signature
    widget: QWidget,
    *,
    pos: object = None,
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
    pos: object = None,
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
        apply_click_focus(target)
        for ev_type, buttons in (
            (QEvent.Type.MouseButtonPress, btn),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
            (QEvent.Type.MouseButtonDblClick, btn),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
        ):
            if not _is_alive(target):
                return
            send_mouse_event(
                target,
                ev_type,
                MouseEventSpec(local_pt, global_pt, btn, buttons, mods),
            )

    return target, _dispatch


def double_click(
    widget: QWidget,
    *,
    pos: object = None,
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
    pos: object = None,
    modifiers: list[str] | tuple[str, ...] = (),
    context_menu: bool = True,
    resolve_child: bool = True,
) -> tuple[QWidget, Callable[[], None]]:
    mods = parse_modifiers(modifiers)
    target, local_pt, global_pt = resolve_event_target(widget, pos, resolve_child=resolve_child)

    def _dispatch() -> None:
        if not _is_alive(target):
            return
        apply_click_focus(target)
        if not _is_alive(target):
            return
        send_mouse_event(
            target,
            QEvent.Type.MouseButtonPress,
            MouseEventSpec(
                local_pt,
                global_pt,
                Qt.MouseButton.RightButton,
                Qt.MouseButton.RightButton,
                mods,
            ),
        )
        if not _is_alive(target):
            return
        send_mouse_event(
            target,
            QEvent.Type.MouseButtonRelease,
            MouseEventSpec(
                local_pt,
                global_pt,
                Qt.MouseButton.RightButton,
                Qt.MouseButton.NoButton,
                mods,
            ),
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
    pos: object = None,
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


def _live_hovered() -> list[QWidget]:
    return [w for ref in _hovered_refs if (w := ref()) is not None and _is_alive(w)]


def _set_hovered(widgets: list[QWidget]) -> None:
    _hovered_refs[:] = [weakref.ref(w) for w in widgets if _is_alive(w)]


def _send_leave_events(widgets: list[QWidget]) -> None:
    for cur in reversed(widgets):
        if _is_alive(cur):
            with contextlib.suppress(RuntimeError):
                QApplication.sendEvent(cur, QEvent(QEvent.Type.Leave))


def _is_self_or_ancestor(candidate: QWidget, widget: QWidget) -> bool:
    if candidate is widget:
        return True
    with contextlib.suppress(RuntimeError):
        return bool(_is_alive(widget) and candidate.isAncestorOf(widget))
    return False


def hover(widget: QWidget, *, pos: object = None, resolve_child: bool = False) -> QWidget:
    target, local_pt, global_pt = resolve_event_target(widget, pos, resolve_child=resolve_child)
    kept_rev: list[QWidget] = []
    for prev in reversed(_live_hovered()):
        if not _is_alive(prev):
            continue
        if _is_self_or_ancestor(prev, target):
            kept_rev.append(prev)
        else:
            with contextlib.suppress(RuntimeError):
                QApplication.sendEvent(prev, QEvent(QEvent.Type.Leave))
    kept = list(reversed(kept_rev))
    if not _is_alive(target):
        _set_hovered(kept)
        return target
    if not any(w is target for w in kept):
        win = target.window()
        scene_pt = target.mapTo(win, local_pt)
        enter_ev = QEnterEvent(QPointF(local_pt), QPointF(scene_pt), QPointF(global_pt))
        QApplication.sendEvent(target, enter_ev)
        if _is_alive(target):
            kept.append(target)
    if _is_alive(target):
        send_mouse_event(
            target,
            QEvent.Type.MouseMove,
            MouseEventSpec(
                local_pt,
                global_pt,
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )
    _set_hovered(kept)
    return target


def leave(widget: QWidget | None = None) -> QWidget | None:
    live = _live_hovered()
    if widget is None:
        _hovered_refs.clear()
        deepest = live[-1] if live else None
        _send_leave_events(live)
        return deepest if _is_alive(deepest) else None

    to_leave: list[QWidget] = []
    remaining: list[QWidget] = []
    for cur in live:
        if _is_self_or_ancestor(widget, cur):
            to_leave.append(cur)
        else:
            remaining.append(cur)
    _set_hovered(remaining)
    _send_leave_events(to_leave)
    if not any(cur is widget for cur in to_leave):
        try:
            QApplication.sendEvent(widget, QEvent(QEvent.Type.Leave))
        except RuntimeError:
            return None
    return widget if _is_alive(widget) else None
