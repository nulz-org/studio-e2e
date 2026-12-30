"""Qt widget and QAction locator resolution, metadata serialization, and tree dumps."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, TypeVar

from PySide6.QtCore import QObject, QPoint, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QTabBar,
    QTableWidget,
    QTabWidget,
    QTextEdit,
    QTreeWidget,
    QWidget,
)

VALID_SCOPES = frozenset({"auto", "popup", "modal", "window", "all"})
MAX_WITHIN_DEPTH = 8
_T = TypeVar("_T")

_shiboken6: Any
try:
    import shiboken6 as _shiboken6
except ImportError:
    _shiboken6 = None


def cpp_ptr(obj: object) -> int:
    """Return the underlying C++ pointer address when available via shiboken6."""
    if _shiboken6 is None:
        return 0
    try:
        if not isinstance(obj, _shiboken6.Shiboken.Object) or not _shiboken6.isValid(obj):
            return 0
        ptrs = _shiboken6.getCppPointer(obj)
        return int(ptrs[0]) if ptrs else 0
    except Exception:  # noqa: BLE001
        return 0


def qt_identity(obj: object) -> int:
    """Return a wrapper-GC-safe identity key for a Qt/Shiboken object."""
    ptr = cpp_ptr(obj)
    return ptr if ptr != 0 else id(obj)


class BridgeError(Exception):
    """Structured JSON-RPC error returned by bridge handlers."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class _LocatorSpec:
    ui_id: str | None
    ui_id_prefix: str | None
    object_name: str | None
    class_name: str | None
    properties: dict[str, Any] | None
    text: str | None
    text_contains: str | None
    scope: str
    visible_only: bool


def optional_qt(value: _T | None) -> _T | None:
    """Widen PySide6 stubs that declare nullable Qt C++ pointers as non-optional."""
    return value


def _strip_mnemonic(text: str) -> str:
    return text.replace("&", "")


def _is_alive(obj: QObject | None) -> bool:
    if obj is None:
        return False
    try:
        obj.objectName()
    except RuntimeError:
        return False
    return True


def _widget_ui_id(widget: QObject) -> str:
    try:
        raw = widget.property("ui_id")
    except (RuntimeError, TypeError):
        return ""
    if raw is None:
        return ""
    return raw if isinstance(raw, str) else str(raw)


def _widget_text(widget: QWidget) -> str:
    if isinstance(widget, (QAbstractButton, QLabel, QLineEdit)):
        full_text_fn = getattr(widget, "fullText", None)
        if callable(full_text_fn):
            raw = full_text_fn()
            if isinstance(raw, str):
                return raw
        return widget.text()
    if isinstance(widget, QMessageBox):
        parts = [part for part in (widget.text(), widget.informativeText()) if part]
        return "\n".join(parts)
    if isinstance(widget, (QPlainTextEdit, QTextEdit)):
        return widget.toPlainText()
    return ""


def _widget_title(widget: QWidget) -> str:
    if isinstance(widget, (QGroupBox, QMenu)):
        return widget.title()
    if widget.isWindow():
        return widget.windowTitle()
    return ""


def _dynamic_properties(widget: QObject) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for raw_name in widget.dynamicPropertyNames():
        name = bytes(raw_name.data()).decode("utf-8", "ignore")
        if not name or name == "ui_id" or name.startswith("_q_"):
            continue
        try:
            val = widget.property(name)
        except (RuntimeError, TypeError):
            continue
        if isinstance(val, (bool, int, float, str)):
            props[name] = val
    return props


def rect_to_dict(x: int, y: int, w: int, h: int) -> dict[str, int]:
    return {"x": int(x), "y": int(y), "w": int(w), "h": int(h)}


def _widget_selection_info(widget: QWidget) -> tuple[str | None, int | None, int | None]:
    if isinstance(widget, QComboBox):
        return widget.currentText(), int(widget.currentIndex()), int(widget.count())
    if isinstance(widget, (QTabBar, QTabWidget)):
        idx = int(widget.currentIndex())
        return (widget.tabText(idx) if idx >= 0 else ""), idx, int(widget.count())
    if isinstance(widget, QTableWidget):
        return None, int(widget.currentRow()), int(widget.rowCount())
    if isinstance(widget, QListWidget):
        return None, int(widget.currentRow()), int(widget.count())
    if isinstance(widget, QTreeWidget):
        return None, None, int(widget.topLevelItemCount())
    return None, None, None


def _widget_value(widget: QWidget) -> int | float | None:
    if not isinstance(widget, (QAbstractSpinBox, QAbstractSlider, QProgressBar)):
        return None
    val_fn = getattr(widget, "value", None)
    if not callable(val_fn):
        return None
    raw_val = val_fn()
    return raw_val if isinstance(raw_val, (int, float)) else None


def _widget_scroll_info(widget: QWidget) -> dict[str, int]:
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


def widget_info(widget: QWidget) -> dict[str, Any]:
    """Serialize observable state and geometry of a QWidget."""
    geom = widget.geometry()
    if widget.isWindow():
        global_origin = geom.topLeft()
    else:
        try:
            global_origin = widget.mapToGlobal(QPoint(0, 0))
        except RuntimeError:
            global_origin = geom.topLeft()

    checkable = False
    checked: bool | None = None
    check_state: str | None = None
    if isinstance(widget, (QAbstractButton, QGroupBox)):
        checkable = bool(widget.isCheckable())
        if checkable:
            checked = bool(widget.isChecked())
    if isinstance(widget, QCheckBox):
        raw_state = widget.checkState()
        if raw_state == Qt.CheckState.PartiallyChecked:
            check_state = "partially_checked"
        elif raw_state == Qt.CheckState.Checked:
            check_state = "checked"
        else:
            check_state = "unchecked"

    current_text, current_index, count = _widget_selection_info(widget)
    return {
        "class": type(widget).__name__,
        "ui_id": _widget_ui_id(widget),
        "object_name": widget.objectName(),
        "visible": bool(widget.isVisible()),
        "enabled": bool(widget.isEnabled()),
        "text": _widget_text(widget),
        "title": _widget_title(widget),
        "tooltip": widget.toolTip(),
        "checked": checked,
        "check_state": check_state,
        "checkable": checkable,
        "current_text": current_text,
        "current_index": current_index,
        "count": count,
        "value": _widget_value(widget),
        "geometry": rect_to_dict(geom.x(), geom.y(), geom.width(), geom.height()),
        "global_geometry": rect_to_dict(
            global_origin.x(), global_origin.y(), geom.width(), geom.height()
        ),
        "properties": _dynamic_properties(widget),
        **_widget_scroll_info(widget),
    }


def action_info(action: QAction, *, action_key: str = "") -> dict[str, Any]:
    """Serialize a QAction entry for tree dumps and error diagnostics."""
    checkable = bool(action.isCheckable())
    return {
        "text": action.text(),
        "ui_id": _widget_ui_id(action),
        "object_name": action.objectName(),
        "action_key": action_key or str(action.property("action_id") or ""),
        "enabled": bool(action.isEnabled()),
        "visible": bool(action.isVisible()),
        "checkable": checkable,
        "checked": bool(action.isChecked()) if checkable else None,
        "separator": bool(action.isSeparator()),
        "tooltip": action.toolTip(),
    }


def _append_unique(items: list[QWidget], seen: set[int], widget: QWidget | None) -> None:
    if widget is None or not _is_alive(widget):
        return
    wid = qt_identity(widget)
    if wid in seen:
        return
    seen.add(wid)
    items.append(widget)


def _roots_for_scope(main_window: QWidget, scope: str) -> list[QWidget]:
    if scope not in VALID_SCOPES:
        raise BridgeError(
            "BAD_REQUEST",
            f"invalid scope {scope!r}; expected one of {sorted(VALID_SCOPES)}",
        )
    roots: list[QWidget] = []
    seen: set[int] = set()
    popup = QApplication.activePopupWidget()
    modal = QApplication.activeModalWidget()
    active_win = QApplication.activeWindow()

    if scope == "popup":
        _append_unique(roots, seen, popup)
        return roots
    if scope == "modal":
        _append_unique(roots, seen, modal)
        return roots
    if scope == "window":
        _append_unique(roots, seen, main_window)
        return roots
    if scope == "all":
        _append_unique(roots, seen, popup)
        _append_unique(roots, seen, modal)
        _append_unique(roots, seen, main_window)
        for top in QApplication.topLevelWidgets():
            _append_unique(roots, seen, top)
        return roots

    # Auto scope prioritizes popup, modal, active window, main window, then top-level widgets.
    _append_unique(roots, seen, popup)
    _append_unique(roots, seen, modal)
    _append_unique(roots, seen, active_win)
    _append_unique(roots, seen, main_window)
    for top in QApplication.topLevelWidgets():
        _append_unique(roots, seen, top)
    return roots


def _child_widgets(widget: QWidget) -> list[QWidget]:
    return [child for child in widget.children() if isinstance(child, QWidget)]


def _walk_widgets(
    root: QWidget,
    *,
    visible_only: bool,
    include_root: bool = True,
) -> list[QWidget]:
    collected: list[QWidget] = []
    seen: set[int] = set()
    if not _is_alive(root) or (visible_only and not root.isVisible()):
        return collected
    stack: deque[QWidget] = deque([root] if include_root else _child_widgets(root))
    if not include_root:
        seen.add(qt_identity(root))
    while stack:
        current = stack.popleft()
        if not _is_alive(current) or (visible_only and not current.isVisible()):
            continue
        wid = qt_identity(current)
        if wid in seen:
            continue
        seen.add(wid)
        collected.append(current)
        stack.extend(_child_widgets(current))
    return collected


def _widget_candidates_text(widget: QWidget) -> list[str]:
    values: list[str] = []
    txt = _widget_text(widget)
    if txt:
        values.append(txt)
    title = _widget_title(widget)
    if title and title not in values:
        values.append(title)
    return values


def _matches_class(widget: QWidget, class_name: str, *, allow_inherits: bool) -> bool:
    qt_class = widget.metaObject().className()
    py_class = type(widget).__name__
    exact = class_name in (py_class, qt_class)
    return exact or (allow_inherits and bool(widget.inherits(class_name)))


def _matches_properties(widget: QWidget, properties: dict[str, Any]) -> bool:
    for prop_name, expected in properties.items():
        try:
            if widget.property(str(prop_name)) != expected:
                return False
        except (RuntimeError, TypeError):
            return False
    return True


def _matches_text(widget: QWidget, spec: _LocatorSpec) -> bool:
    if spec.text is not None:
        candidates = _widget_candidates_text(widget)
        if not any(c == spec.text or _strip_mnemonic(c) == spec.text for c in candidates):
            return False
    if spec.text_contains is not None:
        needle = spec.text_contains.lower()
        candidates = _widget_candidates_text(widget)
        if not any(needle in c.lower() or needle in _strip_mnemonic(c).lower() for c in candidates):
            return False
    return True


def _matches_identity(widget: QWidget, spec: _LocatorSpec) -> bool:
    if spec.ui_id is not None and _widget_ui_id(widget) != spec.ui_id:
        return False
    if spec.ui_id_prefix is not None and not _widget_ui_id(widget).startswith(spec.ui_id_prefix):
        return False
    return spec.object_name is None or widget.objectName() == spec.object_name


def _matches_locator(widget: QWidget, spec: _LocatorSpec, *, allow_inherits: bool) -> bool:
    if spec.visible_only and not widget.isVisible():
        return False
    if not _matches_identity(widget, spec):
        return False
    if spec.class_name is not None and not _matches_class(
        widget, spec.class_name, allow_inherits=allow_inherits
    ):
        return False
    if spec.properties is not None and not _matches_properties(widget, spec.properties):
        return False
    return _matches_text(widget, spec)


def _search_roots(
    roots: list[QWidget],
    spec: _LocatorSpec,
    *,
    include_root: bool = True,
) -> list[QWidget]:
    for allow_inherits in (False, True) if spec.class_name is not None else (False,):
        matches: list[QWidget] = []
        seen: set[int] = set()
        for root in roots:
            for widget in _walk_widgets(
                root,
                visible_only=spec.visible_only,
                include_root=include_root,
            ):
                wid = qt_identity(widget)
                if wid in seen:
                    continue
                if _matches_locator(widget, spec, allow_inherits=allow_inherits):
                    seen.add(wid)
                    matches.append(widget)
        if matches:
            return matches
    return []


def _parse_locator_fields(locator: dict[str, Any]) -> _LocatorSpec:
    if not isinstance(locator, dict):
        raise BridgeError("BAD_REQUEST", "locator must be a JSON object")
    scope = str(locator.get("scope", "auto") or "auto").strip().lower()
    if scope not in VALID_SCOPES:
        raise BridgeError(
            "BAD_REQUEST",
            f"invalid scope {scope!r}; expected one of {sorted(VALID_SCOPES)}",
        )
    visible_only = bool(locator.get("visible_only", True))
    raw_props = locator.get("properties")
    properties: dict[str, Any] | None = None
    if raw_props is not None:
        if not isinstance(raw_props, dict):
            raise BridgeError("BAD_REQUEST", "locator 'properties' must be a JSON object")
        properties = raw_props

    def _opt_str(key: str) -> str | None:
        val = locator.get(key)
        return None if val is None else str(val)

    return _LocatorSpec(
        ui_id=_opt_str("ui_id"),
        ui_id_prefix=_opt_str("ui_id_prefix"),
        object_name=_opt_str("object_name"),
        class_name=_opt_str("class_name"),
        properties=properties,
        text=_opt_str("text"),
        text_contains=_opt_str("text_contains"),
        scope=scope,
        visible_only=visible_only,
    )


def _find_within_widgets(
    main_window: QWidget,
    within: object,
    spec: _LocatorSpec,
    *,
    depth: int,
) -> list[QWidget]:
    if not isinstance(within, dict):
        raise BridgeError("BAD_REQUEST", "locator 'within' must be a JSON object")
    parents = find_widgets(main_window, within, _depth=depth + 1)
    if not parents:
        return []
    within_index = within.get("index")
    if within.get("strict") and within_index is None and len(parents) > 1:
        raise BridgeError(
            "AMBIGUOUS",
            f"'within' locator matched {len(parents)} widgets",
            {"count": len(parents), "matches": [widget_info(w) for w in parents[:10]]},
        )
    if within_index is not None:
        if isinstance(within_index, bool) or not isinstance(within_index, int):
            raise BridgeError(
                "BAD_REQUEST",
                f"'within' locator index must be an integer, got {within_index!r}",
            )
        if within_index < 0 or within_index >= len(parents):
            return []
        parents = [parents[within_index]]
    return _search_roots(parents, spec, include_root=False)


def _auto_scope_search(main_window: QWidget, spec: _LocatorSpec) -> list[QWidget]:
    # Auto scope prefers active popup, then active modal, then remaining windows.
    popup = QApplication.activePopupWidget()
    if popup is not None and _is_alive(popup):
        hits = _search_roots([popup], spec)
        if hits:
            return hits

    modal = QApplication.activeModalWidget()
    if modal is not None and _is_alive(modal):
        hits = _search_roots([modal], spec)
        if hits:
            return hits

    fallback_roots: list[QWidget] = []
    seen: set[int] = set()
    if popup is not None and _is_alive(popup):
        seen.add(qt_identity(popup))
    if modal is not None and _is_alive(modal):
        seen.add(qt_identity(modal))
    _append_unique(fallback_roots, seen, QApplication.activeWindow())
    _append_unique(fallback_roots, seen, main_window)
    for top in QApplication.topLevelWidgets():
        _append_unique(fallback_roots, seen, top)
    return _search_roots(fallback_roots, spec)


def find_widgets(
    main_window: QWidget,
    locator: dict[str, Any],
    *,
    _depth: int = 0,
) -> list[QWidget]:
    """Return all widgets matching ``locator`` according to scope priority."""
    if _depth > MAX_WITHIN_DEPTH:
        raise BridgeError(
            "BAD_REQUEST",
            f"locator 'within' nesting exceeds maximum depth of {MAX_WITHIN_DEPTH}",
        )
    spec = _parse_locator_fields(locator)
    within = locator.get("within")
    if within is not None:
        return _find_within_widgets(main_window, within, spec, depth=_depth)
    if spec.scope != "auto":
        return _search_roots(_roots_for_scope(main_window, spec.scope), spec)
    return _auto_scope_search(main_window, spec)


def resolve_widget(main_window: QWidget, locator: dict[str, Any]) -> QWidget:
    """Resolve a single widget from ``locator``, defaulting to ``index=0``."""
    matches = find_widgets(main_window, locator)
    if not matches:
        raise BridgeError("NOT_FOUND", "no widget matched locator", {"locator": locator})

    if locator.get("strict") and locator.get("index") is None and len(matches) > 1:
        raise BridgeError(
            "AMBIGUOUS",
            f"locator matched {len(matches)} widgets",
            {"count": len(matches), "matches": [widget_info(w) for w in matches[:10]]},
        )

    raw_index = locator.get("index", 0)
    if raw_index is None:
        raw_index = 0
    if isinstance(raw_index, bool) or not isinstance(raw_index, int):
        raise BridgeError("BAD_REQUEST", f"locator index must be an integer, got {raw_index!r}")
    if raw_index < 0 or raw_index >= len(matches):
        raise BridgeError(
            "NOT_FOUND",
            f"locator matched {len(matches)} widget(s); index {raw_index} out of range",
            {"count": len(matches), "index": raw_index, "locator": locator},
        )
    return matches[raw_index]


def _serialize_node(
    widget: QWidget,
    *,
    depth: int,
    max_depth: int,
    visible_only: bool,
    include_actions: bool,
) -> dict[str, Any]:
    node = widget_info(widget)
    if include_actions:
        node["actions"] = [action_info(act) for act in widget.actions() if _is_alive(act)]
    children: list[dict[str, Any]] = []
    if depth < max_depth:
        for child in widget.children():
            if not isinstance(child, QWidget) or not _is_alive(child):
                continue
            if visible_only and not child.isVisible():
                continue
            children.append(
                _serialize_node(
                    child,
                    depth=depth + 1,
                    max_depth=max_depth,
                    visible_only=visible_only,
                    include_actions=include_actions,
                )
            )
    node["children"] = children
    return node


def dump_tree(
    main_window: QWidget,
    *,
    scope: str = "all",
    max_depth: int = 12,
    visible_only: bool = False,
    include_actions: bool = False,
) -> dict[str, Any]:
    """Dump the Qt widget tree for the requested scope."""
    norm_scope = str(scope or "all").strip().lower()
    depth_cap = max(0, min(64, int(max_depth)))
    roots = _roots_for_scope(main_window, norm_scope)
    serialized: list[dict[str, Any]] = []
    for root in roots:
        if visible_only and not root.isVisible():
            continue
        serialized.append(
            _serialize_node(
                root,
                depth=0,
                max_depth=depth_cap,
                visible_only=bool(visible_only),
                include_actions=bool(include_actions),
            )
        )
    return {"roots": serialized}


def _collect_menu_actions(menu: QMenu, out: list[tuple[QAction, str]], seen: set[int]) -> None:
    for act in menu.actions():
        if not _is_alive(act):
            continue
        aid = qt_identity(act)
        if aid not in seen:
            seen.add(aid)
            out.append((act, str(act.property("action_id") or "")))
        sub = act.menu()
        if isinstance(sub, QMenu):
            _collect_menu_actions(sub, out, seen)


def _collect_menubar_actions(menubar: QWidget) -> list[tuple[QAction, str]]:
    items: list[tuple[QAction, str]] = []
    seen: set[int] = set()
    for act in menubar.actions():
        if not _is_alive(act):
            continue
        aid = qt_identity(act)
        if aid not in seen:
            seen.add(aid)
            items.append((act, str(act.property("action_id") or "")))
        sub = act.menu()
        if isinstance(sub, QMenu):
            _collect_menu_actions(sub, items, seen)
    return items


def _collect_child_actions(main_window: QWidget) -> list[tuple[QAction, str]]:
    items: list[tuple[QAction, str]] = []
    seen: set[int] = set()
    tops: list[QWidget] = []
    seen_tops: set[int] = set()
    _append_unique(tops, seen_tops, main_window)
    for top in QApplication.topLevelWidgets():
        _append_unique(tops, seen_tops, top)
    for top in tops:
        for act in top.findChildren(QAction):
            if _is_alive(act):
                aid = qt_identity(act)
                if aid not in seen:
                    seen.add(aid)
                    items.append((act, str(act.property("action_id") or "")))
    return items


def _collect_action_tiers(
    main_window: QWidget,
) -> list[tuple[list[tuple[QAction, str]], QMenu | None]]:
    tiers: list[tuple[list[tuple[QAction, str]], QMenu | None]] = []

    popup = QApplication.activePopupWidget()
    if isinstance(popup, QMenu) and _is_alive(popup):
        popup_items: list[tuple[QAction, str]] = []
        _collect_menu_actions(popup, popup_items, set())
        tiers.append((popup_items, popup))

    menu_actions = getattr(main_window, "menu_actions", None)
    if isinstance(menu_actions, dict):
        dict_items: list[tuple[QAction, str]] = []
        seen_dict: set[int] = set()
        for key, act in menu_actions.items():
            if isinstance(act, QAction) and _is_alive(act):
                aid = qt_identity(act)
                if aid not in seen_dict:
                    seen_dict.add(aid)
                    dict_items.append((act, str(key)))
        tiers.append((dict_items, None))

    menubar_fn = getattr(main_window, "menuBar", None)
    menubar = menubar_fn() if callable(menubar_fn) else None
    if isinstance(menubar, QWidget) and _is_alive(menubar):
        tiers.append((_collect_menubar_actions(menubar), None))

    tiers.append((_collect_child_actions(main_window), None))
    return tiers


def _match_action(
    action: QAction,
    key: str,
    *,
    ui_id: str | None,
    action_key: str | None,
    text: str | None,
) -> bool:
    if text is not None and ui_id is None and action_key is None and action.isSeparator():
        return False
    if ui_id is not None and _widget_ui_id(action) != ui_id:
        return False
    if action_key is not None:
        prop_id = str(action.property("action_id") or "")
        act_ui_id = _widget_ui_id(action)
        if action_key not in (key, prop_id) and act_ui_id != f"menu.{action_key}":
            return False
    if text is not None:
        raw_txt = action.text()
        if raw_txt != text and _strip_mnemonic(raw_txt) != text:
            return False
    return True


def find_action_with_origin(
    main_window: QWidget,
    *,
    ui_id: str | None = None,
    action_key: str | None = None,
    text: str | None = None,
    strict: bool = False,
) -> tuple[QAction, QMenu | None]:
    """Resolve a QAction and return ``(action, popup_origin)`` if matched in a popup menu."""
    if ui_id is None and action_key is None and text is None:
        raise BridgeError("BAD_REQUEST", "trigger_action requires ui_id, action_key, or text")

    for tier, popup_origin in _collect_action_tiers(main_window):
        matches: list[tuple[QAction, str]] = []
        seen_match: set[int] = set()
        for act, key in tier:
            aid = qt_identity(act)
            if aid in seen_match:
                continue
            if _match_action(act, key, ui_id=ui_id, action_key=action_key, text=text):
                seen_match.add(aid)
                matches.append((act, key))
        if matches:
            if strict and len(matches) > 1:
                raise BridgeError(
                    "AMBIGUOUS",
                    f"action query matched {len(matches)} actions",
                    {"matches": [action_info(a, action_key=k) for a, k in matches[:10]]},
                )
            return matches[0][0], popup_origin

    raise BridgeError(
        "NOT_FOUND",
        "no matching QAction found",
        {"ui_id": ui_id, "action_key": action_key, "text": text},
    )


def find_action(
    main_window: QWidget,
    *,
    ui_id: str | None = None,
    action_key: str | None = None,
    text: str | None = None,
    strict: bool = False,
) -> QAction:
    """Resolve a QAction across popup menus, window.menu_actions, menubar, and top-level trees."""
    action, _origin = find_action_with_origin(
        main_window,
        ui_id=ui_id,
        action_key=action_key,
        text=text,
        strict=strict,
    )
    return action
