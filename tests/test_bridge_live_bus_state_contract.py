"""Contract tests for live-bus and retiring-worker fields in bridge get_state."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_get_state_reports_retiring_live_workers_and_live_bus_active_with_fallbacks(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = r"""
import json
import os
from types import SimpleNamespace

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QMainWindow

from nulz_e2e_bridge.actions import dispatch_action


class _FakeWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.controller = None
        self._safety_fn = None
        self._live_fn = None

    def install_safety_state(self):
        if self._safety_fn is None:
            raise AttributeError("no safety state")
        return self._safety_fn()

    def _has_active_live_bus(self) -> bool:
        if self._live_fn is None:
            raise AttributeError("no live bus hook")
        return bool(self._live_fn())


class _LegacyLiveBusOnlyWindow(QMainWindow):
    def __init__(self, active: bool) -> None:
        super().__init__()
        self.controller = None
        self._active = active

    def _has_active_live_bus(self) -> bool:
        return self._active


def main() -> None:
    app = QApplication.instance() or QApplication([])
    plain = QMainWindow()
    plain_state = dispatch_action("get_state", plain, {})
    assert plain_state["retiring_live_workers"] == 0, plain_state
    assert plain_state["live_bus_active"] is False, plain_state

    # Legacy window with _has_active_live_bus() and no install_safety_state attribute.
    legacy_busy = _LegacyLiveBusOnlyWindow(active=True)
    legacy_busy_state = dispatch_action("get_state", legacy_busy, {})
    assert legacy_busy_state["retiring_live_workers"] == 0, legacy_busy_state
    assert legacy_busy_state["live_bus_active"] is True, legacy_busy_state

    legacy_idle = _LegacyLiveBusOnlyWindow(active=False)
    legacy_idle_state = dispatch_action("get_state", legacy_idle, {})
    assert legacy_idle_state["retiring_live_workers"] == 0, legacy_idle_state
    assert legacy_idle_state["live_bus_active"] is False, legacy_idle_state

    win = _FakeWindow()
    workers: list[object] = [object()]
    live_flag = {"connected": True}
    healthy_safety = lambda: SimpleNamespace(live_connected=live_flag["connected"])
    win.controller = SimpleNamespace(active_retiring_live_workers=lambda: tuple(workers))
    win._safety_fn = healthy_safety

    # 1. Active retiring worker + install_safety_state().live_connected=True.
    s1 = dispatch_action("get_state", win, {})
    assert s1["retiring_live_workers"] == 1, s1
    assert s1["live_bus_active"] is True, s1

    # 2. Worker retired, live_connected still True (e.g. active CAN/protocol/bus_exclusive).
    workers.clear()
    s2 = dispatch_action("get_state", win, {})
    assert s2["retiring_live_workers"] == 0, s2
    assert s2["live_bus_active"] is True, s2

    # 3. Fully idle after disconnect and worker retirement.
    live_flag["connected"] = False
    s3 = dispatch_action("get_state", win, {})
    assert s3["retiring_live_workers"] == 0, s3
    assert s3["live_bus_active"] is False, s3

    # 4. Retiring workers present even if safety state reports False -> live_bus_active stays True.
    workers.extend([object(), object()])
    s4 = dispatch_action("get_state", win, {})
    assert s4["retiring_live_workers"] == 2, s4
    assert s4["live_bus_active"] is True, s4

    # 5. install_safety_state raises RuntimeError -> graceful fallback to _has_active_live_bus().
    workers.clear()

    def _broken_safety():
        raise RuntimeError("partially torn down")

    win._safety_fn = _broken_safety
    win._live_fn = lambda: True
    s5 = dispatch_action("get_state", win, {})
    assert s5["retiring_live_workers"] == 0, s5
    assert s5["live_bus_active"] is True, s5

    win._live_fn = lambda: False
    s6 = dispatch_action("get_state", win, {})
    assert s6["retiring_live_workers"] == 0, s6
    assert s6["live_bus_active"] is False, s6

    # 5b. Retiring worker stays active in fallback path even when _has_active_live_bus() is False.
    workers.append(object())
    s6b = dispatch_action("get_state", win, {})
    assert s6b["retiring_live_workers"] == 1, s6b
    assert s6b["live_bus_active"] is True, s6b
    workers.clear()

    # 5c. install_safety_state returning None / missing live_connected / live_connected=None
    #     falls through to _has_active_live_bus().
    win._live_fn = lambda: True
    for partial_safety in (
        lambda: None,
        lambda: SimpleNamespace(),
        lambda: SimpleNamespace(live_connected=None),
    ):
        win._safety_fn = partial_safety
        sp = dispatch_action("get_state", win, {})
        assert sp["retiring_live_workers"] == 0, sp
        assert sp["live_bus_active"] is True, sp

    # 6. Restore healthy safety state (idle) before verifying broken active_retiring_live_workers.
    win._safety_fn = healthy_safety
    win._live_fn = lambda: False
    win.controller = SimpleNamespace(active_retiring_live_workers=lambda: "not-a-worker-list")
    s7 = dispatch_action("get_state", win, {})
    assert s7["retiring_live_workers"] == 0, s7
    assert s7["live_bus_active"] is False, s7

    def _broken_retiring():
        raise RuntimeError("controller shutting down")

    win.controller = SimpleNamespace(active_retiring_live_workers=_broken_retiring)
    s8 = dispatch_action("get_state", win, {})
    assert s8["retiring_live_workers"] == 0, s8
    assert s8["live_bus_active"] is False, s8

    plain.close()
    legacy_busy.close()
    legacy_idle.close()
    win.close()
    app.processEvents()
    print(json.dumps({"ok": True}))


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
        f"Live bus state contract subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {"ok": True}
