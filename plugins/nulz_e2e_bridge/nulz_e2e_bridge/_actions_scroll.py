"""Scroll, wheel, text-selection, and QTextBrowser link action handlers."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QTextCursor, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QLineEdit,
    QPlainTextEdit,
    QScrollBar,
    QTextBrowser,
    QTextEdit,
    QWidget,
)

from . import input_synth
from ._actions_common import ActionResult, DeferredAction, extract_locator
from .locators import BridgeError, _is_alive, optional_qt, resolve_widget, widget_info


def _pump_events(rounds: int = 2) -> None:
    for _ in range(rounds):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)


def _require_opt_int(params: dict[str, Any], name: str, action: str) -> int | None:
    val = params.get(name)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise BridgeError("BAD_REQUEST", f"{action} {name!r} must be an integer, got {val!r}")
    return val


def _require_int(params: dict[str, Any], name: str, action: str) -> int:
    val = _require_opt_int(params, name, action)
    if val is None:
        raise BridgeError("BAD_REQUEST", f"{action} requires integer {name!r}")
    return val


def _resolve_scrollbars(widget: QWidget) -> tuple[QScrollBar | None, QScrollBar | None]:
    if isinstance(widget, QAbstractScrollArea):
        return (
            optional_qt(widget.verticalScrollBar()),
            optional_qt(widget.horizontalScrollBar()),
        )
    if isinstance(widget, QScrollBar):
        if widget.orientation() == Qt.Orientation.Vertical:
            return widget, None
        return None, widget
    area = optional_qt(widget.findChild(QAbstractScrollArea))
    if area is not None:
        return (
            optional_qt(area.verticalScrollBar()),
            optional_qt(area.horizontalScrollBar()),
        )
    vbar: QScrollBar | None = None
    hbar: QScrollBar | None = None
    for bar in widget.findChildren(QScrollBar):
        if not _is_alive(bar):
            continue
        if bar.orientation() == Qt.Orientation.Vertical and vbar is None:
            vbar = bar
        elif bar.orientation() == Qt.Orientation.Horizontal and hbar is None:
            hbar = bar
    return vbar, hbar


def _scroll_state(vbar: QScrollBar | None, hbar: QScrollBar | None) -> dict[str, int]:
    return {
        "vertical": int(vbar.value()) if vbar is not None else 0,
        "vertical_min": int(vbar.minimum()) if vbar is not None else 0,
        "vertical_max": int(vbar.maximum()) if vbar is not None else 0,
        "vertical_page_step": int(vbar.pageStep()) if vbar is not None else 0,
        "horizontal": int(hbar.value()) if hbar is not None else 0,
        "horizontal_min": int(hbar.minimum()) if hbar is not None else 0,
        "horizontal_max": int(hbar.maximum()) if hbar is not None else 0,
        "horizontal_page_step": int(hbar.pageStep()) if hbar is not None else 0,
    }


def _apply_vertical_scroll(
    widget: QWidget,
    vbar: QScrollBar | None,
    *,
    vertical: int | None,
    to_bottom: bool,
    to_top: bool,
) -> bool:
    if vertical is None and not to_bottom and not to_top:
        return False
    if vbar is None:
        raise BridgeError(
            "BAD_REQUEST", f"widget {type(widget).__name__} has no vertical scrollbar"
        )
    if to_bottom:
        vbar.setValue(vbar.maximum())
    elif to_top:
        vbar.setValue(vbar.minimum())
    elif vertical is not None:
        vbar.setValue(vertical)
    return True


def handle_scroll_widget(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    vbar, hbar = _resolve_scrollbars(widget)
    if vbar is None and hbar is None:
        raise BridgeError("BAD_REQUEST", f"widget {type(widget).__name__} is not scrollable")

    vertical = _require_opt_int(params, "vertical", "scroll_widget")
    horizontal = _require_opt_int(params, "horizontal", "scroll_widget")
    to_bottom = bool(params.get("to_bottom", False))
    to_top = bool(params.get("to_top", False))
    if to_bottom and to_top:
        raise BridgeError("BAD_REQUEST", "scroll_widget cannot set both 'to_bottom' and 'to_top'")
    if (to_bottom or to_top) and vertical is not None:
        raise BridgeError(
            "BAD_REQUEST",
            "scroll_widget cannot combine 'vertical' with 'to_bottom' or 'to_top'",
        )

    changed = _apply_vertical_scroll(
        widget, vbar, vertical=vertical, to_bottom=to_bottom, to_top=to_top
    )
    if horizontal is not None:
        if hbar is None:
            raise BridgeError(
                "BAD_REQUEST", f"widget {type(widget).__name__} has no horizontal scrollbar"
            )
        hbar.setValue(horizontal)
        changed = True
    if changed:
        _pump_events()
    return _scroll_state(vbar, hbar)


_SCROLL_PHASE_MAP: dict[str, Qt.ScrollPhase] = {
    "no_scroll": Qt.ScrollPhase.NoScrollPhase,
    "begin": Qt.ScrollPhase.ScrollBegin,
    "update": Qt.ScrollPhase.ScrollUpdate,
    "end": Qt.ScrollPhase.ScrollEnd,
    "momentum": Qt.ScrollPhase.ScrollMomentum,
}


def _parse_scroll_phase(raw_phase: object) -> tuple[str, Qt.ScrollPhase]:
    if raw_phase is None:
        return "no_scroll", Qt.ScrollPhase.NoScrollPhase
    if not isinstance(raw_phase, str):
        raise BridgeError("BAD_REQUEST", f"wheel 'phase' must be a string, got {raw_phase!r}")
    key = raw_phase.strip().lower()
    phase = _SCROLL_PHASE_MAP.get(key)
    if phase is None:
        raise BridgeError(
            "BAD_REQUEST",
            f"unknown wheel phase {raw_phase!r}; expected one of {sorted(_SCROLL_PHASE_MAP)}",
        )
    return key, phase


def handle_wheel(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    raw_dy = _require_opt_int(params, "angle_delta_y", "wheel")
    raw_dx = _require_opt_int(params, "angle_delta_x", "wheel")
    raw_px = _require_opt_int(params, "pixel_delta_x", "wheel")
    raw_py = _require_opt_int(params, "pixel_delta_y", "wheel")
    angle_delta_y = -120 if raw_dy is None else raw_dy
    angle_delta_x = 0 if raw_dx is None else raw_dx
    pixel_delta_x = 0 if raw_px is None else raw_px
    pixel_delta_y = 0 if raw_py is None else raw_py
    phase_name, scroll_phase = _parse_scroll_phase(params.get("phase"))
    x_opt = _require_opt_int(params, "x", "wheel")
    y_opt = _require_opt_int(params, "y", "wheel")
    raw_mods = params.get("modifiers")
    if raw_mods is not None and not isinstance(raw_mods, (list, tuple)):
        raise BridgeError("BAD_REQUEST", "wheel 'modifiers' must be a list of strings")
    mods = input_synth.parse_modifiers(tuple(raw_mods) if raw_mods is not None else ())
    use_viewport = bool(params.get("use_viewport", True))

    target = widget
    if isinstance(widget, QAbstractScrollArea) and use_viewport:
        vp = optional_qt(widget.viewport())
        if vp is not None:
            target = vp

    rect = target.rect()
    center = rect.center() if rect.isValid() and not rect.isEmpty() else QPoint(0, 0)
    local_pt = QPoint(
        center.x() if x_opt is None else x_opt,
        center.y() if y_opt is None else y_opt,
    )
    global_pt = target.mapToGlobal(local_pt)
    pre_info = widget_info(widget)
    target_class = type(target).__name__

    # Propagate ignored wheel events up the ancestor chain matching Qt's wheel delivery loop.
    accepted = False
    cursor: QWidget | None = target
    while cursor is not None and _is_alive(cursor):
        rel_pt = cursor.mapFromGlobal(global_pt)
        ev = QWheelEvent(
            QPointF(rel_pt),
            QPointF(global_pt),
            QPoint(pixel_delta_x, pixel_delta_y),
            QPoint(angle_delta_x, angle_delta_y),
            Qt.MouseButton.NoButton,
            mods,
            scroll_phase,
            False,  # noqa: FBT003 - Qt C++ constructor parameter
        )
        handled = QApplication.sendEvent(cursor, ev)
        if handled and ev.isAccepted():
            accepted = True
            break
        if cursor.isWindow():
            break
        cursor = optional_qt(cursor.parentWidget())
    _pump_events()

    scroll: dict[str, int] | None = None
    post_info = pre_info
    if _is_alive(widget):
        post_info = widget_info(widget)
        vbar, hbar = _resolve_scrollbars(widget)
        if vbar is not None or hbar is not None:
            scroll = _scroll_state(vbar, hbar)
    return {
        "accepted": accepted,
        "target_class": target_class,
        "angle_delta_x": angle_delta_x,
        "angle_delta_y": angle_delta_y,
        "pixel_delta_x": pixel_delta_x,
        "pixel_delta_y": pixel_delta_y,
        "phase": phase_name,
        "widget": post_info,
        "scroll": scroll,
    }


def _text_doc_end(widget: QTextEdit | QPlainTextEdit) -> int:
    cursor = widget.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    return int(cursor.position())


def _read_text_selection(widget: QWidget) -> dict[str, Any]:
    if isinstance(widget, QLineEdit):
        has_sel = bool(widget.hasSelectedText())
        cursor_pos = int(widget.cursorPosition())
        start = int(widget.selectionStart()) if has_sel else cursor_pos
        end = int(widget.selectionEnd()) if has_sel else cursor_pos
        return {
            "selected_text": widget.selectedText(),
            "start": start,
            "end": end,
            "cursor_position": cursor_pos,
            "has_selection": has_sel,
        }
    if isinstance(widget, (QTextEdit, QPlainTextEdit)):
        cursor = widget.textCursor()
        return {
            "selected_text": cursor.selectedText().replace("\u2029", "\n"),
            "start": int(cursor.selectionStart()),
            "end": int(cursor.selectionEnd()),
            "cursor_position": int(cursor.position()),
            "has_selection": bool(cursor.hasSelection()),
        }
    raise BridgeError(
        "BAD_REQUEST",
        f"widget {type(widget).__name__} does not support text selection",
    )


def handle_get_text_selection(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    return _read_text_selection(widget)


def handle_set_text_selection(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    start = _require_int(params, "start", "set_text_selection")
    end = _require_int(params, "end", "set_text_selection")
    if start < 0 or end < 0:
        raise BridgeError(
            "BAD_REQUEST",
            f"set_text_selection bounds must be non-negative, got start={start}, end={end}",
        )
    if isinstance(widget, QLineEdit):
        doc_end = len(widget.text())
        if start > doc_end or end > doc_end:
            raise BridgeError(
                "BAD_REQUEST",
                f"set_text_selection range ({start}, {end}) exceeds text length {doc_end}",
            )
        widget.setFocus(Qt.FocusReason.MouseFocusReason)
        if start == end:
            widget.setCursorPosition(start)
        else:
            widget.setSelection(start, end - start)
    elif isinstance(widget, (QTextEdit, QPlainTextEdit)):
        doc_end = _text_doc_end(widget)
        if start > doc_end or end > doc_end:
            raise BridgeError(
                "BAD_REQUEST",
                f"set_text_selection range ({start}, {end}) exceeds document end {doc_end}",
            )
        cursor = widget.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        widget.setTextCursor(cursor)
    else:
        raise BridgeError(
            "BAD_REQUEST",
            f"widget {type(widget).__name__} does not support text selection",
        )
    info = _read_text_selection(widget)
    return {
        "selected_text": info["selected_text"],
        "start": info["start"],
        "end": info["end"],
        "cursor_position": info["cursor_position"],
    }


def _collect_browser_links(browser: QTextBrowser) -> list[tuple[str, str]]:
    doc = browser.document()
    links: list[tuple[str, str]] = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        prev_href: str | None = None
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                fmt = frag.charFormat()
                if fmt.isAnchor():
                    anchor_href = str(fmt.anchorHref() or "")
                    anchor_text = frag.text()
                    if prev_href == anchor_href and links:
                        links[-1] = (anchor_href, links[-1][1] + anchor_text)
                    else:
                        links.append((anchor_href, anchor_text))
                    prev_href = anchor_href
                else:
                    prev_href = None
            it += 1
        block = block.next()
    return links


def handle_activate_link(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
    if not isinstance(widget, QTextBrowser):
        raise BridgeError("BAD_REQUEST", f"widget {type(widget).__name__} is not a QTextBrowser")
    raw_href = params.get("href")
    raw_text = params.get("text_contains")
    if raw_href is None and raw_text is None:
        raise BridgeError("BAD_REQUEST", "activate_link requires 'href' or 'text_contains'")
    href = None if raw_href is None else str(raw_href)
    text_contains = None if raw_text is None else str(raw_text)
    require_present = bool(params.get("require_present", True))
    raw_link_idx = _require_opt_int(params, "link_index", "activate_link")
    link_index = 0 if raw_link_idx is None else raw_link_idx

    links = _collect_browser_links(widget)
    needle = text_contains.lower() if text_contains is not None else None
    matches = [
        item
        for item in links
        if (href is None or item[0] == href) and (needle is None or needle in item[1].lower())
    ]

    if matches:
        if link_index < 0 or link_index >= len(matches):
            raise BridgeError(
                "NOT_FOUND",
                f"link_index {link_index} out of range for {len(matches)} matching link(s)",
                {"available_links": [{"href": h, "text": t} for h, t in links[:20]]},
            )
        target_href, target_text = matches[link_index]
    elif href is not None and text_contains is None and not require_present:
        target_href, target_text = href, ""
    else:
        raise BridgeError(
            "NOT_FOUND",
            "no matching link found in QTextBrowser",
            {
                "href": href,
                "text_contains": text_contains,
                "available_links": [{"href": h, "text": t} for h, t in links[:20]],
            },
        )

    def _do_activate() -> None:
        if _is_alive(widget):
            widget.anchorClicked.emit(QUrl(target_href))

    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, "activated": True, "href": target_href, "text": target_text},
            _do_activate,
        )
    _do_activate()
    return {"activated": True, "href": target_href, "text": target_text}
