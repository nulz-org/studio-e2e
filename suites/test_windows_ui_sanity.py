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

    desktop = pywinauto.Desktop(backend="uia")
    window = desktop.window(process=session.process.pid)
    window.wait("visible", timeout=15.0)

    assert "nulz" in window.window_text().lower()

    menu_bar = window.child_window(control_type="MenuBar")
    assert menu_bar.exists(timeout=5.0)
    assert len(menu_bar.children()) > 0
