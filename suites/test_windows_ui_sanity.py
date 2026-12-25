"""Windows UI Automation sanity check for nulz studio via pywinauto."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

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
    window = desktop.window(process=target_pid, title_re=".*nulz.*")
    try:
        window.wait("visible", timeout=15.0)
    except Exception as exc:
        try:
            windows_diag = [
                (win.window_text(), win.class_name(), win.is_visible())
                for win in desktop.windows(process=target_pid)
            ]
        except Exception as diag_exc:  # noqa: BLE001
            windows_diag = f"<unavailable: {diag_exc!r}>"
        raise AssertionError(
            f"Main window did not become visible (target_pid={target_pid}, "
            f"launcher_pid={session.process.pid}, windows={windows_diag!r})"
        ) from exc

    assert "nulz" in window.window_text().lower()

    menu_bar = window.child_window(control_type="MenuBar")
    assert menu_bar.exists(timeout=5.0)
    assert len(menu_bar.children()) > 0
