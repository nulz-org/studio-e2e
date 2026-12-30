"""Regression tests for Qt/Shiboken object identity tracking in nulz_e2e_bridge."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_bridge_qt_identity_survives_temporary_shiboken_wrapper_gc(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = r"""
import gc
import json
import os
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz_e2e_bridge import locators
from nulz_e2e_bridge._actions_dialog import close_popup_chain
from nulz_e2e_bridge._actions_perf import _tree_item_is_visible
from nulz_e2e_bridge.actions import dispatch_action


def _build_unpinned_service_dialog() -> tuple[QDialog, QSpinBox]:
    dlg = QDialog()
    dlg.setProperty("ui_id", "dialog.service_functions")
    root = QVBoxLayout(dlg)
    # Seed several unpinned hidden C++-owned siblings before the visible subtree.
    for _ in range(8):
        hidden = QWidget(dlg)
        hidden.hide()
    splitter = QSplitter(dlg)
    detail_wrap = QWidget(dlg)
    detail_col = QVBoxLayout(detail_wrap)
    warning = QLabel("hidden warning", detail_wrap)
    warning.hide()
    detail_col.addWidget(warning)
    params_scroll = QScrollArea(detail_wrap)
    params_holder = QWidget(params_scroll)
    params_layout = QFormLayout(params_holder)
    spin = QSpinBox(dlg)
    spin.setRange(-200, 500)
    spin.setSingleStep(25)
    spin.setValue(150)
    params_layout.addRow("RPM Offset:", spin)
    params_scroll.setWidget(params_holder)
    detail_col.addWidget(params_scroll)
    splitter.addWidget(detail_wrap)
    root.addWidget(splitter)
    return dlg, spin


def _verify_walk_widgets(app: QApplication) -> dict[str, int]:
    dlg, spin = _build_unpinned_service_dialog()
    dlg.show()
    app.processEvents()
    gc.collect()

    locator = {
        "class_name": "QSpinBox",
        "within": {"ui_id": "dialog.service_functions"},
    }
    assert locators.cpp_ptr(dlg) != 0
    assert locators.qt_identity(dlg) == locators.cpp_ptr(dlg)

    for _ in range(150):
        found = locators.find_widgets(dlg, locator)
        assert len(found) == 1, f"Expected 1 QSpinBox with cpp_ptr identity, got {found!r}"
        assert found[0] is spin

    # Also verify pure-Python id() fallback path (when cpp_ptr returns 0) never collides.
    with patch.object(locators, "cpp_ptr", return_value=0):
        for _ in range(150):
            found = locators.find_widgets(dlg, locator)
            assert len(found) == 1, f"Expected 1 QSpinBox under id() fallback, got {found!r}"
            assert found[0] is spin

    kp = dispatch_action("key_press", dlg, {"key": "up", "locator": locator})
    assert kp["widget"]["value"] == 175, kp
    dlg.close()
    return {"spin_value_after_up": int(kp["widget"]["value"])}


def _verify_destroyed_qt_objects(app: QApplication) -> dict[str, bool]:
    # 1. Explicitly deleted QWidget via shiboken6.delete.
    w_del = QWidget()
    assert locators.cpp_ptr(w_del) != 0
    shiboken6.delete(w_del)
    assert locators.cpp_ptr(w_del) == 0
    assert locators.qt_identity(w_del) == id(w_del)

    # 2. QWidget destroyed via deleteLater + DeferredDelete.
    w_later = QWidget()
    assert locators.cpp_ptr(w_later) != 0
    w_later.deleteLater()
    QCoreApplication.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
    app.processEvents()
    assert locators.cpp_ptr(w_later) == 0
    assert locators.qt_identity(w_later) == id(w_later)

    # 3. QTreeWidgetItem invalidated by deleting its owning QTreeWidget.
    tree = QTreeWidget()
    item = QTreeWidgetItem(["Row"])
    tree.addTopLevelItem(item)
    assert locators.cpp_ptr(item) != 0
    shiboken6.delete(tree)
    assert locators.cpp_ptr(item) == 0
    assert locators.qt_identity(item) == id(item)

    # 4. QAction invalidated by deleting its owning QMenu (must not return dangling ptr).
    menu = QMenu("Temp")
    act = menu.addAction("Ping")
    assert locators.cpp_ptr(act) != 0
    shiboken6.delete(menu)
    assert locators.cpp_ptr(act) == 0
    assert locators.qt_identity(act) == id(act)

    # 5. _auto_scope_search / find_widgets tolerates a destroyed activePopupWidget.
    win = QMainWindow()
    btn = QPushButton("Alive", win)
    btn.setProperty("ui_id", "alive.btn")
    win.setCentralWidget(btn)
    win.show()
    app.processEvents()
    dead_popup = QWidget()
    shiboken6.delete(dead_popup)
    with patch.object(QApplication, "activePopupWidget", return_value=dead_popup):
        hits = locators.find_widgets(win, {"ui_id": "alive.btn"})
        assert len(hits) == 1 and hits[0] is btn
    win.close()
    return {"destroyed_qt_objects_safe": True}


def _verify_tree_item_visibility() -> dict[str, bool]:
    # Real QTreeWidget smoke check.
    tree = QTreeWidget()
    root_cat = QTreeWidgetItem(["Root"])
    tree.addTopLevelItem(root_cat)
    mid_cat = QTreeWidgetItem(["Mid"])
    root_cat.addChild(mid_cat)
    leaf = QTreeWidgetItem(["Leaf"])
    mid_cat.addChild(leaf)
    root_cat.setHidden(True)
    assert _tree_item_is_visible(leaf) is False
    root_cat.setHidden(False)
    assert _tree_item_is_visible(leaf) is True

    # Deterministic pure-Python check that ephemeral parent wrappers cannot trigger id() reuse
    # and cut off traversal before reaching a hidden root ancestor.
    class _EphemeralNode:
        __slots__ = ("depth", "hidden")

        def __init__(self, depth: int, *, hidden: bool = False) -> None:
            self.depth = depth
            self.hidden = hidden

        def isHidden(self) -> bool:
            return self.hidden

        def parent(self) -> object | None:
            if self.depth <= 0:
                return None
            return _EphemeralNode(self.depth - 1, hidden=(self.depth == 1))

    for _ in range(50):
        assert _tree_item_is_visible(_EphemeralNode(12)) is False
    return {"hidden_ancestor_detected": True}


def _verify_popup_chain_close(app: QApplication) -> dict[str, bool]:
    win = QMainWindow()
    win.show()
    root_menu = QMenu("Root", win)
    sub1 = QMenu("Sub1", root_menu)
    sub2 = QMenu("Sub2", sub1)
    root_menu.addMenu(sub1)
    sub1.addMenu(sub2)
    root_menu.show()
    sub1.show()
    sub2.show()
    app.processEvents()

    close_popup_chain(sub2)
    app.processEvents()
    assert not root_menu.isVisible()
    assert not sub1.isVisible()
    assert not sub2.isVisible()
    win.close()
    return {"popup_chain_closed": True}


def main() -> None:
    app = QApplication.instance() or QApplication([])
    res = {
        "ok": True,
        **_verify_walk_widgets(app),
        **_verify_destroyed_qt_objects(app),
        **_verify_tree_item_visibility(),
        **_verify_popup_chain_close(app),
    }
    print(json.dumps(res))


if __name__ == "__main__":
    main()
"""

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(plugin_root), str(studio_dir), *parts])
    env["QT_QPA_PLATFORM"] = "offscreen"

    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Bridge locator identity contract subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "ok": True,
        "spin_value_after_up": 175,
        "destroyed_qt_objects_safe": True,
        "hidden_ancestor_detected": True,
        "popup_chain_closed": True,
    }
