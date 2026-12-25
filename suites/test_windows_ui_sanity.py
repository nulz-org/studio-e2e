"""Windows UI Automation sanity check for nulz studio via pywinauto."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.windows_ui,
    pytest.mark.skipif(
        sys.platform != "win32",
        reason="Windows UI Automation sanity check requires win32",
    ),
]


def _menu_bars_diagnostic(window: Any) -> list[tuple[str, str]] | str:
    try:
        return [
            (elem.window_text(), elem.class_name())
            for elem in window.children()
            if getattr(getattr(elem, "element_info", None), "control_type", None) == "MenuBar"
        ]
    except Exception as diag_exc:  # noqa: BLE001
        return f"<unavailable: {diag_exc!r}>"


def verify_qt_menu_bar(window: Any, *, timeout: float = 5.0) -> Any:
    menu_bar = window.child_window(control_type="MenuBar", class_name="QMenuBar")
    if not menu_bar.exists(timeout=timeout):
        menu_bars_diag = _menu_bars_diagnostic(window)
        raise AssertionError(
            f"Qt QMenuBar did not appear within {timeout}s on window "
            f"{window.window_text()!r} (menu_bars={menu_bars_diag!r})"
        )
    if len(menu_bar.children()) == 0:
        raise AssertionError(f"Qt QMenuBar on window {window.window_text()!r} has no child items")
    return menu_bar


def verify_main_window_and_menu_bar(
    desktop: Any,
    *,
    target_pid: int,
    launcher_pid: int,
    window_timeout: float = 15.0,
    menu_timeout: float = 5.0,
) -> tuple[Any, Any]:
    window = desktop.window(process=target_pid, title_re=".*nulz.*")
    try:
        window.wait("visible", timeout=window_timeout)
    except Exception as exc:
        try:
            windows_diag: list[tuple[str, str, bool]] | str = [
                (win.window_text(), win.class_name(), win.is_visible())
                for win in desktop.windows(process=target_pid)
            ]
        except Exception as diag_exc:  # noqa: BLE001
            windows_diag = f"<unavailable: {diag_exc!r}>"
        raise AssertionError(
            f"Main window did not become visible (target_pid={target_pid}, "
            f"launcher_pid={launcher_pid}, windows={windows_diag!r})"
        ) from exc

    assert "nulz" in window.window_text().lower()
    menu_bar = verify_qt_menu_bar(window, timeout=menu_timeout)
    return window, menu_bar


def test_windows_uia_main_window_and_menu_bar_sanity(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    pywinauto = pytest.importorskip("pywinauto")
    session = studio_launcher(demo=True)

    raw_pid = session.handshake.get("pid")
    target_pid = (
        raw_pid
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0
        else session.process.pid
    )

    desktop = pywinauto.Desktop(backend="uia")
    verify_main_window_and_menu_bar(
        desktop,
        target_pid=target_pid,
        launcher_pid=session.process.pid,
    )
