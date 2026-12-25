"""Regression tests for modal keyboard focus resolution in nulz_e2e_bridge."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_modal_focus_resolution_prefers_modal_over_stale_main_window_focus(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = r"""
import json
import os
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz_e2e_bridge import input_synth
from nulz_e2e_bridge.actions import dispatch_action


def main() -> None:
    app = QApplication.instance() or QApplication([])
    win = QMainWindow()
    central = QWidget(win)
    layout = QVBoxLayout(central)
    trigger_btn = QPushButton("New Tab", central)
    layout.addWidget(trigger_btn)
    win.setCentralWidget(central)
    win.show()
    trigger_btn.setFocus(Qt.FocusReason.MouseFocusReason)
    app.processEvents()

    dlg = QInputDialog(win)
    dlg.setWindowTitle("New Tab")
    dlg.setLabelText("Tab name:")
    dlg.setTextValue("Tab 4")

    observed: dict[str, object] = {}

    def _drive_modal() -> None:
        # Simulate X11/Openbox focus race where QApplication.focusWidget() still points
        # at the main window button even though QInputDialog is the active modal.
        with patch.object(QApplication, "focusWidget", return_value=trigger_btn):
            resolved = input_synth.resolve_focus_target(win)
            observed["resolved_class"] = type(resolved).__name__ if resolved is not None else None
            observed["resolved_is_line_edit"] = isinstance(resolved, QLineEdit)
            res = dispatch_action("type_text", win, {"text": "E2E Temp Tab", "clear": True})
            observed["typed_class"] = res["widget"]["class"]
            dispatch_action("key_press", win, {"key": "!"})
        dlg.accept()

    QTimer.singleShot(0, _drive_modal)
    code = dlg.exec()
    assert code == QInputDialog.DialogCode.Accepted
    assert observed["resolved_is_line_edit"] is True, observed
    assert observed["typed_class"] == "QLineEdit", observed
    assert dlg.textValue() == "E2E Temp Tab!", dlg.textValue()
    print(json.dumps({"ok": True, "text": dlg.textValue()}))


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
        f"Modal focus contract subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {"ok": True, "text": "E2E Temp Tab!"}
