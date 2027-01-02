"""Combo-box, item-view (list/tree/table), and tab-bar action handlers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import (
    QAbstractSlider,
    QComboBox,
    QDoubleSpinBox,
    QListWidget,
    QSpinBox,
    QTableWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from . import input_synth
from ._actions_common import ActionResult, DeferredAction, extract_locator
from .locators import (
    BridgeError,
    _is_alive,
    _strip_mnemonic,
    _widget_ui_id,
    optional_qt,
    resolve_widget,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# Contract: matches nulz.qt_ui.rom.tree_widgets.CMP_TAG_ROLE (UserRole + 5)
# and nulz.qt_ui.rom.dialogs_diff.DIFF_TAG_ROLE (UserRole + 1).
_ROM_CMP_TAG_ROLE = int(Qt.ItemDataRole.UserRole) + 5
_ROM_DIFF_TAG_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_ROM_DIFF_TABLE_UI_ID = "dialog.rom_diff.table"


@dataclass(frozen=True)
class _TreeQuery:
    col: int
    has_user_data: bool
    wanted_data: Any
    has_text: bool
    exact_text: str
    has_text_contains: bool
    contains_needle: str
    idx: int


def _resolve_combo_index(widget: QComboBox, params: dict[str, Any]) -> int:
    if params.get("index") is not None:
        idx = int(params["index"])
        if idx < 0 or idx >= widget.count():
            raise BridgeError(
                "NOT_FOUND", f"combo index {idx} out of range (count={widget.count()})"
            )
        return idx
    if params.get("text") is not None:
        needle = str(params["text"])
        for i in range(widget.count()):
            raw = widget.itemText(i)
            if raw == needle or _strip_mnemonic(raw) == needle:
                return i
        raise BridgeError("NOT_FOUND", f"combo item {needle!r} not found")
    if "data" in params:
        target_data = params["data"]
        for i in range(widget.count()):
            if widget.itemData(i) == target_data:
                return i
        raise BridgeError("NOT_FOUND", f"combo item with data {target_data!r} not found")
    raise BridgeError("BAD_REQUEST", "select_combo requires index, text, or data")


def handle_select_combo(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    if not isinstance(widget, QComboBox):
        raise BridgeError("BAD_REQUEST", f"widget {type(widget).__name__} is not a QComboBox")
    idx = _resolve_combo_index(widget, params)
    widget.setCurrentIndex(idx)
    if bool(params.get("emit_activated", True)):
        widget.activated.emit(idx)
        widget.textActivated.emit(widget.currentText())
    return {"index": widget.currentIndex(), "text": widget.currentText()}


def handle_set_value(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    widget = resolve_widget(win, extract_locator(params))
    raw_value = params.get("value")
    if (
        isinstance(raw_value, bool)
        or not isinstance(raw_value, (int, float))
        or not math.isfinite(float(raw_value))
    ):
        raise BridgeError("BAD_REQUEST", "set_value requires a finite numeric 'value'")
    if isinstance(widget, QSpinBox):
        widget.setValue(round(raw_value))
        return {"value": int(widget.value())}
    if isinstance(widget, QDoubleSpinBox):
        widget.setValue(float(raw_value))
        return {"value": float(widget.value())}
    if isinstance(widget, QAbstractSlider):
        widget.setValue(round(raw_value))
        return {"value": int(widget.value())}
    raise BridgeError(
        "BAD_REQUEST",
        f"widget {type(widget).__name__} does not support numeric set_value",
    )


def _iter_tree_items(tree: QTreeWidget) -> list[QTreeWidgetItem]:
    items: list[QTreeWidgetItem] = []

    def _visit(item: QTreeWidgetItem) -> None:
        items.append(item)
        for i in range(item.childCount()):
            child = optional_qt(item.child(i))
            if child is not None:
                _visit(child)

    for i in range(tree.topLevelItemCount()):
        top = optional_qt(tree.topLevelItem(i))
        if top is not None:
            _visit(top)
    return items


def _click_item_rect(
    viewport: QWidget,
    rect: QRect,
    *,
    do_double_click: bool,
    do_click: bool,
    do_right_click: bool = False,
) -> bool:
    if not rect.isValid():
        return False
    center = rect.center()
    pos = {"x": center.x(), "y": center.y()}
    if do_double_click:
        input_synth.double_click(viewport, pos=pos, resolve_child=False)
        return True
    if do_right_click:
        input_synth.right_click(viewport, pos=pos, resolve_child=False)
        return True
    if do_click:
        input_synth.click(viewport, pos=pos, resolve_child=False)
        return True
    return False


def _resolve_qlist_row(widget: QListWidget, params: dict[str, Any]) -> int:
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    if raw_idx is not None:
        row = int(raw_idx)
        if row < 0 or row >= widget.count():
            raise BridgeError("NOT_FOUND", f"list row {row} out of range (count={widget.count()})")
        return row
    if params.get("text") is not None:
        needle = str(params["text"])
        for i in range(widget.count()):
            item = optional_qt(widget.item(i))
            if item is not None and item.text() == needle:
                return i
        raise BridgeError("NOT_FOUND", f"list item {needle!r} not found")
    if params.get("text_contains") is not None:
        needle = str(params["text_contains"]).lower()
        for i in range(widget.count()):
            item = optional_qt(widget.item(i))
            if item is not None and needle in item.text().lower():
                return i
        raise BridgeError("NOT_FOUND", f"list item containing {needle!r} not found")
    raise BridgeError("BAD_REQUEST", "select_list_item requires index, text, or text_contains")


def _prepare_qlist_item(
    widget: QListWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    row = _resolve_qlist_row(widget, params)
    item = optional_qt(widget.item(row))
    item_text = item.text() if item is not None else ""
    do_double_click = bool(params.get("double_click", False))
    do_right_click = bool(params.get("right_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        cur_item = optional_qt(widget.item(row))
        widget.setCurrentRow(row)
        if cur_item is None:
            return
        widget.scrollToItem(cur_item)
        clicked = _click_item_rect(
            widget.viewport(),
            widget.visualItemRect(cur_item),
            do_double_click=do_double_click,
            do_click=do_click,
            do_right_click=do_right_click,
        )
        if do_double_click and not clicked:
            widget.itemDoubleClicked.emit(cur_item)

    return {"index": row, "text": item_text}, _dispatch


def _parse_tree_query(params: dict[str, Any]) -> _TreeQuery:
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    has_user_data = params.get("user_data") is not None
    has_text = params.get("text") is not None
    has_text_contains = params.get("text_contains") is not None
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
    return _TreeQuery(
        col=int(params.get("column", 0)),
        has_user_data=has_user_data,
        wanted_data=params.get("user_data"),
        has_text=has_text,
        exact_text=str(params["text"]) if has_text else "",
        has_text_contains=has_text_contains,
        contains_needle=str(params["text_contains"]).lower() if has_text_contains else "",
        idx=idx,
    )


def _find_tree_item(widget: QTreeWidget, query: _TreeQuery) -> QTreeWidgetItem | None:
    all_items = _iter_tree_items(widget)
    if query.has_user_data:
        return next(
            (
                i
                for i in all_items
                if i.data(query.col, Qt.ItemDataRole.UserRole) == query.wanted_data
            ),
            None,
        )
    if query.has_text:
        return next((i for i in all_items if i.text(query.col) == query.exact_text), None)
    if query.has_text_contains:
        return next(
            (i for i in all_items if query.contains_needle in i.text(query.col).lower()),
            None,
        )
    if 0 <= query.idx < len(all_items):
        return all_items[query.idx]
    return None


def _prepare_qtree_item(
    widget: QTreeWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    query = _parse_tree_query(params)
    initial = _find_tree_item(widget, query)
    if initial is None:
        raise BridgeError("NOT_FOUND", "matching tree item not found")

    item_text = initial.text(query.col)
    item_tooltip = initial.toolTip(query.col)
    raw_data = initial.data(query.col, Qt.ItemDataRole.UserRole)
    user_data = raw_data if isinstance(raw_data, (str, int, float, bool)) else None
    raw_cmp_tag = initial.data(query.col, _ROM_CMP_TAG_ROLE)
    cmp_tag = (
        [str(raw_cmp_tag[0]), str(raw_cmp_tag[1])]
        if isinstance(raw_cmp_tag, (tuple, list)) and len(raw_cmp_tag) == 2
        else None
    )
    do_expand = bool(params.get("expand", True))
    do_double_click = bool(params.get("double_click", False))
    do_right_click = bool(params.get("right_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        cur_target = _find_tree_item(widget, query)
        if cur_target is None:
            return
        if do_expand:
            parent = cur_target.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
        widget.setCurrentItem(cur_target)
        widget.scrollToItem(cur_target)
        clicked = _click_item_rect(
            widget.viewport(),
            widget.visualItemRect(cur_target),
            do_double_click=do_double_click,
            do_click=do_click,
            do_right_click=do_right_click,
        )
        if do_double_click and not clicked:
            widget.itemDoubleClicked.emit(cur_target, query.col)

    return {
        "text": item_text,
        "user_data": user_data,
        "tooltip": item_tooltip,
        "cmp_tag": cmp_tag,
    }, _dispatch


def _resolve_qtable_row(widget: QTableWidget, params: dict[str, Any], col: int) -> int:
    raw_idx = params.get("index") if params.get("index") is not None else params.get("row")
    if raw_idx is not None:
        row = int(raw_idx)
        if row < 0 or row >= widget.rowCount():
            raise BridgeError(
                "NOT_FOUND",
                f"table row {row} out of range (rowCount={widget.rowCount()})",
            )
        return row
    if params.get("text") is not None:
        needle = str(params["text"])
        for r in range(widget.rowCount()):
            item = widget.item(r, col)
            if item is not None and item.text() == needle:
                return r
        raise BridgeError("NOT_FOUND", f"table row {needle!r} not found")
    if params.get("text_contains") is not None:
        needle = str(params["text_contains"]).lower()
        for r in range(widget.rowCount()):
            item = widget.item(r, col)
            if item is not None and needle in item.text().lower():
                return r
        raise BridgeError("NOT_FOUND", f"table row containing {needle!r} not found")
    raise BridgeError("BAD_REQUEST", "select_list_item on QTableWidget requires row/index/text")


def _read_qtable_item_fields(widget: QTableWidget, row: int, col: int) -> dict[str, Any]:
    item = widget.item(row, col)
    item_text = item.text() if item is not None else ""
    item_tooltip = item.toolTip() if item is not None else ""
    raw_data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
    user_data = raw_data if isinstance(raw_data, (str, int, float, bool)) else None
    raw_diff_tag = (
        item.data(_ROM_DIFF_TAG_ROLE)
        if item is not None and _widget_ui_id(widget) == _ROM_DIFF_TABLE_UI_ID
        else None
    )
    diff_tag = str(raw_diff_tag) if isinstance(raw_diff_tag, str) and raw_diff_tag else None
    check_state: str | None = None
    if (
        item is not None
        and bool(item.flags() & Qt.ItemFlag.ItemIsUserCheckable)
        and item.data(Qt.ItemDataRole.CheckStateRole) is not None
    ):
        raw_cs = item.checkState()
        if raw_cs == Qt.CheckState.PartiallyChecked:
            check_state = "partially_checked"
        elif raw_cs == Qt.CheckState.Checked:
            check_state = "checked"
        else:
            check_state = "unchecked"
    return {
        "text": item_text,
        "tooltip": item_tooltip,
        "user_data": user_data,
        "diff_tag": diff_tag,
        "check_state": check_state,
    }


def _prepare_qtable_row(
    widget: QTableWidget,
    params: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[], None]]:
    col = int(params.get("column", 0))
    row = _resolve_qtable_row(widget, params, col)
    fields = _read_qtable_item_fields(widget, row, col)
    do_double_click = bool(params.get("double_click", False))
    do_right_click = bool(params.get("right_click", False))
    do_click = bool(params.get("click", False))

    def _dispatch() -> None:
        if not _is_alive(widget):
            return
        widget.selectRow(row)
        widget.setCurrentCell(row, col)
        cur_item = widget.item(row, col)
        if cur_item is None:
            return
        widget.scrollToItem(cur_item)
        _click_item_rect(
            widget.viewport(),
            widget.visualItemRect(cur_item),
            do_double_click=do_double_click,
            do_click=do_click,
            do_right_click=do_right_click,
        )

    return {
        "row": row,
        "index": row,
        "column": col,
        **fields,
    }, _dispatch


def handle_select_list_item(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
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
    if isinstance(widget, QTableWidget) and _is_alive(widget):
        row = int(result["row"])
        col = int(result["column"])
        if widget.item(row, col) is not None:
            result.update(_read_qtable_item_fields(widget, row, col))
    return result


def handle_click_tab(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    widget = resolve_widget(win, extract_locator(params))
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
