"""Window lifecycle, event-loop pumping, focus, and modal dialog action handlers."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLineEdit,
    QMenu,
    QWidget,
)

from ._actions_common import ActionResult, DeferredAction, window_dpr
from .locators import (
    BridgeError,
    _is_alive,
    _strip_mnemonic,
    optional_qt,
    qt_identity,
    rect_to_dict,
    resolve_widget,
    widget_info,
)


def close_popup_chain(popup: QMenu | None) -> None:
    cur: QWidget | None = popup
    seen: set[int] = set()
    visited: list[QWidget] = []
    while isinstance(cur, QMenu) and _is_alive(cur):
        cid = qt_identity(cur)
        if cid in seen:
            break
        seen.add(cid)
        visited.append(cur)
        parent: QWidget | None = None
        with contextlib.suppress(RuntimeError):
            parent = cur.parentWidget()
        with contextlib.suppress(RuntimeError):
            cur.close()
        cur = parent
    del visited

    active_popup = QApplication.activePopupWidget()
    if isinstance(active_popup, QMenu) and _is_alive(active_popup):
        with contextlib.suppress(RuntimeError):
            active_popup.close()


def _close_active_popups_and_modals() -> int:
    closed_count = 0
    for _ in range(10):
        popup = QApplication.activePopupWidget()
        modal = QApplication.activeModalWidget()
        closed_any = False
        if popup is not None and _is_alive(popup):
            with contextlib.suppress(RuntimeError):
                popup.close()
            closed_count += 1
            closed_any = True
        if modal is not None and _is_alive(modal):
            with contextlib.suppress(RuntimeError):
                if isinstance(modal, QDialog):
                    modal.reject()
                else:
                    modal.close()
            closed_count += 1
            closed_any = True
        if not closed_any:
            for top in QApplication.topLevelWidgets():
                if isinstance(top, QDialog) and _is_alive(top) and top.isVisible():
                    with contextlib.suppress(RuntimeError):
                        top.reject()
                    closed_count += 1
                    closed_any = True
        if not closed_any:
            break
        QApplication.processEvents()
    return closed_count


def _force_close_target(win: QWidget, target: QWidget) -> None:
    _close_active_popups_and_modals()
    if target is win:
        shutdown_fn = getattr(win, "shutdown", None)
        try:
            if callable(shutdown_fn):
                shutdown_fn()
        finally:
            _close_active_popups_and_modals()
            if _is_alive(win):
                with contextlib.suppress(RuntimeError):
                    win.close()
            app = QApplication.instance()
            if app is not None:
                app.quit()
        return
    if _is_alive(target) and target.isVisible():
        with contextlib.suppress(RuntimeError):
            if isinstance(target, QDialog):
                target.reject()
            else:
                target.close()


def _safe_close_target(target: QWidget) -> None:
    if _is_alive(target):
        with contextlib.suppress(RuntimeError):
            target.close()


def handle_close_window(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    force = bool(params.get("force", False))
    target = resolve_widget(win, params["locator"]) if params.get("locator") is not None else win
    info = widget_info(target)
    if force:
        return DeferredAction(
            {"closed": True, "forced": True, "widget": info},
            lambda: _force_close_target(win, target),
        )
    if target is win or async_dispatch:
        payload: dict[str, Any] = {"closed": True, "forced": False, "widget": info}
        if async_dispatch:
            payload["dispatched"] = True
        return DeferredAction(payload, lambda: _safe_close_target(target))
    return {"closed": bool(target.close()), "forced": False, "widget": info}


def _require_int(params: dict[str, Any], name: str, *, positive: bool = False) -> int:
    val = params.get(name)
    if isinstance(val, bool) or not isinstance(val, int) or (positive and val <= 0):
        qualifier = "a positive integer" if positive else "an integer"
        raise BridgeError(
            "BAD_REQUEST", f"set_window_size {name!r} must be {qualifier}, got {val!r}"
        )
    return val


def handle_set_window_size(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    width = _require_int(params, "width", positive=True)
    height = _require_int(params, "height", positive=True)
    x = _require_int(params, "x") if params.get("x") is not None else None
    y = _require_int(params, "y") if params.get("y") is not None else None
    if x is not None and y is not None:
        win.move(x, y)
    win.resize(width, height)
    for _ in range(2):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
    geom = win.geometry()
    return {
        "geometry": rect_to_dict(geom.x(), geom.y(), geom.width(), geom.height()),
        "dpr": window_dpr(win),
    }


def handle_clear_focus(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del win, params
    focused = QApplication.focusWidget()
    if focused is not None and _is_alive(focused):
        previous_class = type(focused).__name__
        focused.clearFocus()
        return {"cleared": True, "previous_class": previous_class}
    return {"cleared": False, "previous_class": None}


def handle_process_events(win: QWidget, params: dict[str, Any]) -> dict[str, Any]:
    del win
    rounds = max(1, min(100, int(params.get("rounds", 2))))
    delay_ms = params.get("delay_ms", 0)
    if (
        isinstance(delay_ms, bool)
        or not isinstance(delay_ms, int)
        or delay_ms < 0
        or delay_ms > 10000
    ):
        raise BridgeError(
            "BAD_REQUEST",
            f"process_events 'delay_ms' must be an integer between 0 and 10000, got {delay_ms!r}",
        )
    if delay_ms > 0:
        loop = QEventLoop()
        QTimer.singleShot(delay_ms, loop.quit)
        loop.exec()
    for _ in range(rounds):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, 0)
    return {"processed": True, "rounds": rounds, "delay_ms": delay_ms}


def _dialog_buttons(dlg: QWidget) -> list[QAbstractButton]:
    buttons: list[QAbstractButton] = []
    seen: set[int] = set()
    for btn in dlg.findChildren(QAbstractButton):
        if not btn.isVisible():
            continue
        bid = qt_identity(btn)
        if bid not in seen:
            seen.add(bid)
            buttons.append(btn)
    if not buttons:
        for btn in dlg.findChildren(QAbstractButton):
            bid = qt_identity(btn)
            if bid not in seen:
                seen.add(bid)
                buttons.append(btn)
    return buttons


def _resolve_dialog_button(
    dlg: QWidget, button_name: str
) -> tuple[QAbstractButton, dict[str, Any]]:
    needle = button_name.strip().lower()
    std_enum = getattr(QDialogButtonBox, "StandardButton", None)
    if std_enum is not None:
        for box in dlg.findChildren(QDialogButtonBox):
            for name in dir(std_enum):
                if name.startswith("_") or name.lower() != needle:
                    continue
                std_val = getattr(std_enum, name)
                if isinstance(std_val, std_enum):
                    btn = optional_qt(box.button(std_val))
                    if btn is not None:
                        return btn, {
                            "clicked": True,
                            "button": btn.text(),
                            "standard_button": name,
                        }

    for btn in _dialog_buttons(dlg):
        raw = btn.text()
        if raw.strip().lower() == needle or _strip_mnemonic(raw).strip().lower() == needle:
            return btn, {"clicked": True, "button": raw}

    available = [b.text() for b in _dialog_buttons(dlg)]
    raise BridgeError(
        "NOT_FOUND",
        f"dialog button {button_name!r} not found",
        {"available_buttons": available},
    )


def _apply_file_dialog_path(
    dlg: QFileDialog,
    target_path: Path,
    *,
    is_dir_mode: bool,
    do_accept: bool,
) -> None:
    if not _is_alive(dlg):
        return
    name_edit = dlg.findChild(QLineEdit, "fileNameEdit")
    if is_dir_mode:
        dlg.setDirectory(str(target_path))
        if name_edit is not None:
            name_edit.setText("")
    else:
        dlg.setDirectory(str(target_path.parent))
        dlg.selectFile(str(target_path))
        if name_edit is not None:
            name_edit.setText(target_path.name)
    if do_accept and _is_alive(dlg):
        dlg.accept()


def _validate_file_dialog_target(dlg: QFileDialog, target_path: Path) -> bool:
    file_mode = dlg.fileMode()
    dirs_only = bool(dlg.testOption(QFileDialog.Option.ShowDirsOnly))
    is_dir_mode = dirs_only or file_mode == QFileDialog.FileMode.Directory
    if is_dir_mode:
        if not target_path.exists():
            raise BridgeError("NOT_FOUND", f"directory does not exist: {target_path}")
        if not target_path.is_dir():
            raise BridgeError(
                "BAD_REQUEST",
                f"QFileDialog directory mode requires a directory, got: {target_path}",
            )
        return True
    if file_mode in (QFileDialog.FileMode.ExistingFile, QFileDialog.FileMode.ExistingFiles):
        if not target_path.exists():
            raise BridgeError("NOT_FOUND", f"file does not exist: {target_path}")
        if not target_path.is_file():
            raise BridgeError(
                "BAD_REQUEST",
                f"QFileDialog existing-file mode requires a regular file, got: {target_path}",
            )
        return False
    if not target_path.parent.exists():
        raise BridgeError("NOT_FOUND", f"parent directory does not exist: {target_path.parent}")
    if not target_path.parent.is_dir() or target_path.is_dir():
        raise BridgeError("BAD_REQUEST", f"invalid file path for QFileDialog: {target_path}")
    return False


def _handle_dialog_set_file(
    dlg: QWidget, params: dict[str, Any], *, async_dispatch: bool
) -> ActionResult:
    if not isinstance(dlg, QFileDialog):
        raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QFileDialog")
    raw_file = params.get("file_path", params.get("path"))
    if raw_file is None or not str(raw_file).strip():
        raise BridgeError("BAD_REQUEST", "dialog_action 'set_file' requires 'file_path' or 'path'")
    target_path = Path(str(raw_file)).expanduser().resolve()
    is_dir_mode = _validate_file_dialog_target(dlg, target_path)
    do_accept = bool(params.get("accept", True))
    result = {"file_path": str(target_path), "accepted": do_accept}
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, **result},
            lambda: _apply_file_dialog_path(
                dlg, target_path, is_dir_mode=is_dir_mode, do_accept=do_accept
            ),
        )
    _apply_file_dialog_path(dlg, target_path, is_dir_mode=is_dir_mode, do_accept=do_accept)
    if do_accept:
        if not _is_alive(dlg) or dlg.result() != int(QDialog.DialogCode.Accepted):
            raise BridgeError("NOT_READY", f"QFileDialog rejected path: {target_path}")
        selected = dlg.selectedFiles()
        actual_path = (
            str(Path(selected[0]).expanduser().resolve()) if selected else str(target_path)
        )
        return {"file_path": actual_path, "accepted": True}
    return result


def _handle_dialog_set_color(
    dlg: QWidget, params: dict[str, Any], *, async_dispatch: bool
) -> ActionResult:
    if not isinstance(dlg, QColorDialog):
        raise BridgeError("BAD_REQUEST", f"dialog {type(dlg).__name__} is not a QColorDialog")
    raw_color = str(params.get("color") or "").strip()
    color = QColor(raw_color)
    if not color.isValid():
        raise BridgeError("BAD_REQUEST", f"invalid color value: {raw_color!r}")
    do_accept = bool(params.get("accept", False))
    result = {"color": color.name(), "accepted": do_accept}

    def _apply_color() -> None:
        if not _is_alive(dlg):
            return
        dlg.setCurrentColor(color)
        if do_accept and _is_alive(dlg):
            dlg.accept()

    if async_dispatch:
        return DeferredAction({"dispatched": True, **result}, _apply_color)
    _apply_color()
    return result


def _handle_dialog_button(
    dlg: QWidget, params: dict[str, Any], *, async_dispatch: bool
) -> ActionResult:
    btn_name = str(params.get("button") or "")
    if not btn_name:
        raise BridgeError("BAD_REQUEST", "dialog_action 'button' requires 'button' name")
    btn, result = _resolve_dialog_button(dlg, btn_name)
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, **result},
            lambda: btn.click() if _is_alive(btn) else None,
        )
    btn.click()
    return result


def _infer_dialog_action(params: dict[str, Any]) -> str:
    action = str(params.get("action", "")).strip().lower()
    if action:
        return action
    if params.get("button") is not None:
        return "button"
    if params.get("file_path") is not None or params.get("path") is not None:
        return "set_file"
    if params.get("color") is not None:
        return "set_color"
    return "info"


def _handle_dialog_accept_reject(
    dlg: QWidget, action: str, *, async_dispatch: bool
) -> ActionResult:
    if not isinstance(dlg, QDialog):
        raise BridgeError("BAD_REQUEST", f"widget {type(dlg).__name__} is not a QDialog")
    key = "accepted" if action == "accept" else "rejected"
    fn = dlg.accept if action == "accept" else dlg.reject
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, key: True},
            lambda: fn() if _is_alive(dlg) else None,
        )
    fn()
    return {key: True}


def _handle_dialog_close(dlg: QWidget, *, async_dispatch: bool) -> ActionResult:
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, "closed": True},
            lambda: dlg.close() if _is_alive(dlg) else False,
        )
    return {"closed": bool(dlg.close())}


def _handle_dialog_info(dlg: QWidget) -> dict[str, Any]:
    return {
        "dialog": widget_info(dlg),
        "buttons": [
            {"text": b.text(), "ui_id": str(b.property("ui_id") or "")}
            for b in _dialog_buttons(dlg)
        ],
    }


def _handle_dialog_reject_all(*, async_dispatch: bool) -> ActionResult:
    if async_dispatch:
        return DeferredAction(
            {"dispatched": True, "action": "reject_all"},
            lambda: {"closed": _close_active_popups_and_modals()},
        )
    return {"action": "reject_all", "closed": _close_active_popups_and_modals()}


def handle_dialog_action(
    win: QWidget,
    params: dict[str, Any],
    *,
    async_dispatch: bool = False,
) -> ActionResult:
    action = _infer_dialog_action(params)
    if action == "reject_all":
        return _handle_dialog_reject_all(async_dispatch=async_dispatch)

    if params.get("locator") is not None:
        dlg = resolve_widget(win, params["locator"])
    else:
        modal = QApplication.activeModalWidget()
        if modal is None:
            raise BridgeError("NOT_FOUND", "no active modal dialog")
        dlg = modal

    handlers: dict[str, Callable[[], ActionResult]] = {
        "info": lambda: _handle_dialog_info(dlg),
        "accept": lambda: _handle_dialog_accept_reject(
            dlg, "accept", async_dispatch=async_dispatch
        ),
        "reject": lambda: _handle_dialog_accept_reject(
            dlg, "reject", async_dispatch=async_dispatch
        ),
        "close": lambda: _handle_dialog_close(dlg, async_dispatch=async_dispatch),
        "button": lambda: _handle_dialog_button(dlg, params, async_dispatch=async_dispatch),
        "set_file": lambda: _handle_dialog_set_file(dlg, params, async_dispatch=async_dispatch),
        "set_color": lambda: _handle_dialog_set_color(dlg, params, async_dispatch=async_dispatch),
    }
    handler = handlers.get(action)
    if handler is None:
        raise BridgeError("BAD_REQUEST", f"unknown dialog_action: {action!r}")
    return handler()
