"""Unit tests for Windows UIA sanity helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from suites.test_windows_ui_sanity import verify_main_window_and_menu_bar


class _FakeElementAmbiguousError(Exception):
    pass


@dataclass
class _FakeElementInfo:
    control_type: str


class _FakeElement:
    def __init__(
        self,
        *,
        text: str,
        class_name: str,
        control_type: str,
        children: list[_FakeElement] | None = None,
    ) -> None:
        self._text = text
        self._class_name = class_name
        self.element_info = _FakeElementInfo(control_type=control_type)
        self._children = list(children or ())
        self.exists_timeouts: list[float] = []

    def window_text(self) -> str:
        return self._text

    def class_name(self) -> str:
        return self._class_name

    def exists(self, timeout: float = 0.0) -> bool:
        self.exists_timeouts.append(timeout)
        return True

    def children(self) -> list[_FakeElement]:
        return list(self._children)


class _FakeMissingElement:
    def exists(self, timeout: float = 0.0) -> bool:
        del timeout
        return False

    def children(self) -> list[_FakeElement]:
        return []


class _FakeWindow:
    def __init__(self, title: str, menu_bars: list[_FakeElement]) -> None:
        self._title = title
        self._menu_bars = menu_bars
        self.wait_calls: list[tuple[str, float]] = []
        self.child_window_calls: list[dict[str, Any]] = []

    def wait(self, wait_for: str, timeout: float = 0.0) -> None:
        self.wait_calls.append((wait_for, timeout))

    def window_text(self) -> str:
        return self._title

    def class_name(self) -> str:
        return "DashboardMainWindow"

    def is_visible(self) -> bool:
        return True

    def children(self) -> list[_FakeElement]:
        return list(self._menu_bars)

    def child_window(self, **criteria: Any) -> _FakeElement | _FakeMissingElement:
        self.child_window_calls.append(dict(criteria))
        matches = [
            elem
            for elem in self._menu_bars
            if elem.element_info.control_type == criteria.get("control_type")
            and ("class_name" not in criteria or elem.class_name() == criteria["class_name"])
        ]
        if len(matches) > 1:
            raise _FakeElementAmbiguousError(
                f"There are {len(matches)} elements that match the criteria {criteria!r}"
            )
        if not matches:
            return _FakeMissingElement()
        return matches[0]


class _FakeDesktop:
    def __init__(self, window: _FakeWindow) -> None:
        self._window = window
        self.window_calls: list[dict[str, Any]] = []

    def window(self, **criteria: Any) -> _FakeWindow:
        self.window_calls.append(dict(criteria))
        return self._window

    def windows(self, **criteria: Any) -> list[_FakeWindow]:
        del criteria
        return [self._window]


def test_verify_main_window_disambiguates_qt_menubar_from_system_menubar() -> None:
    system_menu = _FakeElement(text="System", class_name="", control_type="MenuBar")
    file_item = _FakeElement(text="File", class_name="", control_type="MenuItem")
    qt_menu = _FakeElement(
        text="",
        class_name="QMenuBar",
        control_type="MenuBar",
        children=[file_item],
    )
    win = _FakeWindow("nulz studio v0.0.0", [system_menu, qt_menu])
    desktop = _FakeDesktop(win)

    found_window, found_menu = verify_main_window_and_menu_bar(
        desktop,
        target_pid=4242,
        launcher_pid=4200,
    )

    assert found_window is win
    assert found_menu is qt_menu
    assert desktop.window_calls == [{"process": 4242, "title_re": ".*nulz.*"}]
    assert win.wait_calls == [("visible", 15.0)]
    assert win.child_window_calls == [{"control_type": "MenuBar", "class_name": "QMenuBar"}]
    assert qt_menu.exists_timeouts == [5.0]


def test_verify_main_window_reports_missing_or_empty_qt_menubar() -> None:
    system_menu = _FakeElement(text="System", class_name="", control_type="MenuBar")
    missing_win = _FakeWindow("nulz studio v0.0.0", [system_menu])
    with pytest.raises(AssertionError, match=r"Qt QMenuBar did not appear.*System"):
        verify_main_window_and_menu_bar(
            _FakeDesktop(missing_win),
            target_pid=101,
            launcher_pid=100,
            menu_timeout=1.5,
        )

    empty_qt_menu = _FakeElement(text="", class_name="QMenuBar", control_type="MenuBar")
    empty_win = _FakeWindow("nulz studio v0.0.0", [system_menu, empty_qt_menu])
    with pytest.raises(AssertionError, match="has no child items"):
        verify_main_window_and_menu_bar(
            _FakeDesktop(empty_win),
            target_pid=101,
            launcher_pid=100,
        )
