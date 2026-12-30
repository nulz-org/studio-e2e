"""Contract tests for forced window teardown order and exception safety in nulz_e2e_bridge."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_force_close_target_modal_order_and_shutdown_exception_safety(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = r"""
import json
import os
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow

from nulz_e2e_bridge.actions import dispatch_action


def main() -> None:
    app = QApplication.instance() or QApplication([])

    # Case 1: Active modal QDialog.exec() is rejected while window state is still alive,
    # shutdown() runs before dlg.exec() unwinds so post-exec prompts see win.closed == True,
    # and win.close() + app.quit() complete teardown.
    events: list[tuple[str, bool]] = []
    quit_calls: list[str] = []

    class _ManagedWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.closed = False
            self.closed_flag = False

        def shutdown(self) -> None:
            self.closed = True
            events.append(("shutdown", self.closed))

        def closeEvent(self, event) -> None:
            self.closed_flag = True
            events.append(("win_close", self.closed))
            super().closeEvent(event)

    class _ProbeDialog(QDialog):
        def __init__(self, parent: _ManagedWindow) -> None:
            super().__init__(parent)
            self._win = parent

        def reject(self) -> None:
            events.append(("modal_reject", self._win.closed))
            super().reject()

    win1 = _ManagedWindow()
    win1.show()
    app.processEvents()

    dlg1 = _ProbeDialog(win1)
    post_exec_prompt_opened: list[bool] = []

    def _trigger_force_close() -> None:
        deferred = dispatch_action("close_window", win1, {"force": True})
        assert hasattr(deferred, "trigger"), deferred
        with patch.object(app, "quit", side_effect=lambda: quit_calls.append("case1")):
            deferred.trigger()

    QTimer.singleShot(0, _trigger_force_close)
    code = dlg1.exec()
    if not win1.closed:
        post_exec_prompt_opened.append(True)

    assert code == QDialog.DialogCode.Rejected, code
    assert events == [
        ("modal_reject", False),
        ("shutdown", True),
        ("win_close", True),
    ], events
    assert post_exec_prompt_opened == [], post_exec_prompt_opened
    assert win1.closed is True
    assert win1.closed_flag is True
    assert quit_calls == ["case1"], quit_calls

    # Case 2: If shutdown() raises after opening a late modal, the finally block still closes
    # the modal, closes the window, and invokes app.quit().
    late_events: list[str] = []

    class _LateModal(QDialog):
        def reject(self) -> None:
            late_events.append("late_modal_reject")
            super().reject()

    class _FailingShutdownWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.closed_flag = False
            self.late_modal: _LateModal | None = None

        def shutdown(self) -> None:
            late_events.append("shutdown_raise")
            self.late_modal = _LateModal(self)
            self.late_modal.setModal(True)
            self.late_modal.show()
            app.processEvents()
            raise RuntimeError("shutdown boom")

        def closeEvent(self, event) -> None:
            self.closed_flag = True
            late_events.append("win_close")
            super().closeEvent(event)

    win2 = _FailingShutdownWindow()
    win2.show()
    app.processEvents()

    deferred2 = dispatch_action("close_window", win2, {"force": True})
    assert hasattr(deferred2, "trigger"), deferred2
    raised = False
    with patch.object(app, "quit", side_effect=lambda: quit_calls.append("case2")):
        try:
            deferred2.trigger()
        except RuntimeError as exc:
            assert "shutdown boom" in str(exc), exc
            raised = True

    assert raised is True, "expected shutdown RuntimeError to propagate"
    assert win2.late_modal is not None and not win2.late_modal.isVisible()
    assert win2.closed_flag is True
    assert late_events == ["shutdown_raise", "late_modal_reject", "win_close"], late_events
    assert quit_calls == ["case1", "case2"], quit_calls

    print(json.dumps({"ok": True, "events": events, "late_events": late_events}))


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
        f"Force close contract subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok"] is True
