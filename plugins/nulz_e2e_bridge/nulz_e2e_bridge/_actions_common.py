"""Shared action handler types and small helpers for the E2E bridge."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .locators import BridgeError

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

_LOCATOR_KEYS = frozenset(
    {
        "ui_id",
        "ui_id_prefix",
        "object_name",
        "class_name",
        "text",
        "text_contains",
        "scope",
        "visible_only",
        "index",
        "strict",
        "within",
        "properties",
    }
)


class DeferredAction:
    """Result payload paired with a GUI-thread callable to run after the RPC reply."""

    def __init__(self, result: dict[str, Any], trigger: Callable[[], object]) -> None:
        self.result = result
        self.trigger = trigger


ActionResult = dict[str, Any] | DeferredAction
ActionHandler = Callable[..., ActionResult]


def extract_locator(params: dict[str, Any], key: str = "locator") -> dict[str, Any]:
    raw = params.get(key)
    if raw is None:
        if key == "locator":
            return {k: v for k, v in params.items() if k in _LOCATOR_KEYS}
        raise BridgeError("BAD_REQUEST", f"missing required parameter {key!r}")
    if not isinstance(raw, dict):
        raise BridgeError("BAD_REQUEST", f"{key!r} must be a JSON object")
    return raw


def collect_toasts(win: QWidget) -> list[dict[str, str]]:
    toasts_widget = getattr(win, "toasts", None)
    entries = getattr(toasts_widget, "_entries", None)
    if not entries:
        return []
    result: list[dict[str, str]] = []
    for entry in entries:
        try:
            frame = entry[0]
            lbl = entry[1]
            raw_key = frame.property("toast_key")
            result.append(
                {
                    "text": str(lbl.text()),
                    "toast_key": str(raw_key) if raw_key is not None else "",
                }
            )
        except (IndexError, RuntimeError):
            continue
    return result


def window_dpr(win: QWidget) -> float:
    dpr_fn = getattr(win, "devicePixelRatioF", None)
    if callable(dpr_fn):
        with contextlib.suppress(RuntimeError, TypeError, ValueError):
            raw = dpr_fn()
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return float(raw)
    return 1.0
