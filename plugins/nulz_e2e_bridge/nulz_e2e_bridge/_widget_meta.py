"""Widget-type metadata extraction helpers for ``locators.widget_info``."""

from __future__ import annotations

from typing import Any, TypeVar

from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QListWidget,
    QProgressBar,
    QStackedWidget,
    QTabBar,
    QTableWidget,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QWidget,
)

_T = TypeVar("_T")

_ELIDE_MODE_NAMES: dict[Qt.TextElideMode, str] = {
    Qt.TextElideMode.ElideLeft: "elide_left",
    Qt.TextElideMode.ElideRight: "elide_right",
    Qt.TextElideMode.ElideMiddle: "elide_middle",
    Qt.TextElideMode.ElideNone: "elide_none",
}


def optional_qt(value: _T | None) -> _T | None:
    """Widen PySide6 stubs that declare nullable Qt C++ pointers as non-optional."""
    return value


def widget_selection_info(widget: QWidget) -> tuple[str | None, int | None, int | None]:
    result: tuple[str | None, int | None, int | None] = (None, None, None)
    if isinstance(widget, QComboBox):
        result = (widget.currentText(), int(widget.currentIndex()), int(widget.count()))
    elif isinstance(widget, (QTabBar, QTabWidget)):
        idx = int(widget.currentIndex())
        result = (widget.tabText(idx) if idx >= 0 else "", idx, int(widget.count()))
    elif isinstance(widget, QStackedWidget):
        result = (None, int(widget.currentIndex()), int(widget.count()))
    elif isinstance(widget, QTableWidget):
        result = (None, int(widget.currentRow()), int(widget.rowCount()))
    elif isinstance(widget, QListWidget):
        result = (None, int(widget.currentRow()), int(widget.count()))
    elif isinstance(widget, QTreeWidget):
        result = (None, None, int(widget.topLevelItemCount()))
    return result


def widget_value(widget: QWidget) -> int | float | None:
    if not isinstance(widget, (QAbstractSpinBox, QAbstractSlider, QProgressBar)):
        return None
    val_fn = getattr(widget, "value", None)
    if not callable(val_fn):
        return None
    raw_val = val_fn()
    return raw_val if isinstance(raw_val, (int, float)) else None


def widget_scroll_info(widget: QWidget) -> dict[str, int]:
    if not isinstance(widget, QAbstractScrollArea):
        return {}
    vbar = optional_qt(widget.verticalScrollBar())
    hbar = optional_qt(widget.horizontalScrollBar())
    return {
        "vertical_scroll": int(vbar.value()) if vbar is not None else 0,
        "vertical_scroll_max": int(vbar.maximum()) if vbar is not None else 0,
        "horizontal_scroll": int(hbar.value()) if hbar is not None else 0,
        "horizontal_scroll_max": int(hbar.maximum()) if hbar is not None else 0,
    }


def widget_combo_info(widget: QWidget) -> dict[str, Any]:
    if not isinstance(widget, QComboBox):
        return {}
    items: list[dict[str, Any]] = []
    for idx in range(widget.count()):
        raw_data = widget.itemData(idx)
        data = raw_data if isinstance(raw_data, (str, int, float, bool)) else None
        raw_tip = widget.itemData(idx, Qt.ItemDataRole.ToolTipRole)
        items.append(
            {
                "index": idx,
                "text": widget.itemText(idx),
                "tooltip": str(raw_tip) if isinstance(raw_tip, str) else "",
                "has_icon": not widget.itemIcon(idx).isNull(),
                "data": data,
            }
        )
    return {"items": items}


def widget_table_info(widget: QWidget) -> dict[str, Any]:
    if not isinstance(widget, QTableWidget):
        return {}
    sorting_enabled = bool(widget.isSortingEnabled())
    hdr = optional_qt(widget.horizontalHeader())
    indicator_shown = bool(hdr.isSortIndicatorShown()) if hdr is not None else False
    if hdr is not None and (sorting_enabled or indicator_shown):
        sort_section = int(hdr.sortIndicatorSection())
        sort_order: str | None = (
            "descending"
            if hdr.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            else "ascending"
        )
    else:
        sort_section = -1
        sort_order = None
    col_count = int(widget.columnCount())
    col_widths = [int(widget.columnWidth(c)) for c in range(col_count)]
    col_headers: list[str] = []
    for c in range(col_count):
        h_item = optional_qt(widget.horizontalHeaderItem(c))
        col_headers.append(h_item.text() if h_item is not None else "")
    vp = optional_qt(widget.viewport())
    return {
        "word_wrap": bool(widget.wordWrap()),
        "text_elide_mode": _ELIDE_MODE_NAMES.get(
            widget.textElideMode(), str(widget.textElideMode())
        ),
        "sorting_enabled": sorting_enabled,
        "sort_indicator_shown": indicator_shown,
        "sort_indicator_section": sort_section,
        "sort_indicator_order": sort_order,
        "column_count": col_count,
        "column_widths": col_widths,
        "column_headers": col_headers,
        "viewport_width": int(vp.width()) if vp is not None else 0,
    }


def widget_tabbar_info(widget: QWidget) -> dict[str, Any]:
    if not isinstance(widget, QTabBar):
        return {}
    bar_rect = widget.rect()
    visible_scroll_btns = [
        btn for btn in widget.findChildren(QToolButton) if btn.isVisible() and btn.width() > 0
    ]
    limit_x = min(
        (int(btn.geometry().left()) for btn in visible_scroll_btns),
        default=int(bar_rect.width()),
    )
    visible_area = QRect(0, 0, max(0, limit_x), int(bar_rect.height()))
    tab_texts: list[str] = []
    tab_rects: list[dict[str, int]] = []
    tab_visible: list[bool] = []
    for idx in range(widget.count()):
        tab_texts.append(widget.tabText(idx))
        rect = widget.tabRect(idx)
        tab_rects.append(
            {
                "x": int(rect.x()),
                "y": int(rect.y()),
                "w": int(rect.width()),
                "h": int(rect.height()),
            }
        )
        tab_visible.append(bool(visible_area.intersects(rect) and rect.width() > 0))
    return {
        "tab_texts": tab_texts,
        "tab_rects": tab_rects,
        "tab_visible": tab_visible,
        "scroll_buttons_visible": bool(visible_scroll_btns),
    }


def widget_window_info(widget: QWidget) -> dict[str, Any]:
    if not widget.isWindow():
        return {}
    fg = widget.frameGeometry()
    info: dict[str, Any] = {
        "frame_geometry": {
            "x": int(fg.x()),
            "y": int(fg.y()),
            "w": int(fg.width()),
            "h": int(fg.height()),
        },
        "minimum_width": int(widget.minimumWidth()),
        "minimum_height": int(widget.minimumHeight()),
    }
    screen = optional_qt(widget.screen()) or optional_qt(QApplication.primaryScreen())
    if screen is not None:
        ag = screen.availableGeometry()
        info["screen_available_geometry"] = {
            "x": int(ag.x()),
            "y": int(ag.y()),
            "w": int(ag.width()),
            "h": int(ag.height()),
        }
    if isinstance(widget, QDialog):
        info["modal"] = bool(widget.isModal())
    return info


def widget_button_elision_info(widget: QWidget) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if isinstance(widget, QAbstractButton):
        info["has_icon"] = not widget.icon().isNull()
    displayed_fn = getattr(widget, "displayed_text", None)
    elided_fn = getattr(widget, "is_elided", None)
    if callable(displayed_fn) and callable(elided_fn):
        displayed = displayed_fn()
        elided = elided_fn()
        if isinstance(displayed, str) and isinstance(elided, bool):
            info["displayed_text"] = displayed
            info["is_elided"] = elided
    return info
