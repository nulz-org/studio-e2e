"""Runtime contract tests exercising BridgeClient against the live Qt bridge plugin offscreen."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT


def test_bridge_runtime_contract_offscreen(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    bridge_client_path = REPO_ROOT / "harness" / "bridge_client.py"

    script = r"""
import ast
import json
import os
import sys
import threading
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QEvent, QPoint, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QMainWindow,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from harness.bridge_client import BridgeClient, BridgeError as ClientBridgeError
from nulz_e2e_bridge import input_synth
from nulz_e2e_bridge.actions import ACTIONS
from nulz_e2e_bridge.locators import BridgeError as ServerBridgeError, resolve_widget
from nulz_e2e_bridge.rpc_server import BridgeServerController, _process_request


def collect_client_rpc_methods(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    methods: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "call"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            methods.add(node.args[0].value)
    return methods


def run_with_qt_loop(app: QApplication, fn, *, timeout_s: float = 5.0):
    box = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout_s
    while not done.is_set():
        app.processEvents()
        time.sleep(0.005)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"run_with_qt_loop timed out after {timeout_s:.1f}s")
    thread.join(timeout=1.0)
    if "error" in box:
        raise box["error"]
    return box.get("result")


class DragProbeWidget(QWidget):
    def __init__(self, *, accept_enter: bool, accept_move: bool) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.resize(120, 80)
        self._accept_enter = accept_enter
        self._accept_move = accept_move
        self.enter_count = 0
        self.move_count = 0
        self.leave_count = 0
        self.drop_count = 0

    def dragEnterEvent(self, event) -> None:
        self.enter_count += 1
        if self._accept_enter:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        self.move_count += 1
        if self._accept_move:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.leave_count += 1
        event.accept()

    def dropEvent(self, event) -> None:
        self.drop_count += 1
        event.acceptProposedAction()


class EventProbeWidget(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.resize(80, 40)
        self.events: list[QEvent.Type] = []

    def event(self, ev: QEvent) -> bool:
        self.events.append(ev.type())
        return super().event(ev)


def main() -> None:
    bridge_client_path = Path(sys.argv[1])
    app = QApplication.instance() or QApplication([])

    win = QMainWindow()
    central = QWidget(win)
    layout = QVBoxLayout(central)
    win.setCentralWidget(central)

    # Cards with duplicate button e2e_id for `within` locator testing.
    card_a = QFrame(central)
    card_a.setProperty("e2e_id", "card.a")
    card_a_layout = QVBoxLayout(card_a)
    btn_a = QPushButton("Surface", card_a)
    btn_a.setObjectName("btn_a")
    btn_a.setProperty("e2e_id", "rom3d.surface_btn")
    card_a_layout.addWidget(btn_a)
    layout.addWidget(card_a)

    card_b = QFrame(central)
    card_b.setProperty("e2e_id", "card.b")
    card_b_layout = QVBoxLayout(card_b)
    btn_b = QPushButton("Surface", card_b)
    btn_b.setObjectName("btn_b")
    btn_b.setProperty("e2e_id", "rom3d.surface_btn")
    card_b_layout.addWidget(btn_b)
    layout.addWidget(card_b)

    # Toasts with dynamic `toast_key` property for `within` + `properties` testing.
    toast_1 = QFrame(central)
    toast_1.setProperty("e2e_id", "toast.item")
    toast_1.setProperty("toast_key", "k1")
    toast_1_layout = QVBoxLayout(toast_1)
    toast_act_1 = QPushButton("Retry", toast_1)
    toast_act_1.setObjectName("toast_act_1")
    toast_act_1.setProperty("e2e_id", "toast.action")
    toast_1_layout.addWidget(toast_act_1)
    layout.addWidget(toast_1)

    toast_2 = QFrame(central)
    toast_2.setProperty("e2e_id", "toast.item")
    toast_2.setProperty("toast_key", "k2")
    toast_2_layout = QVBoxLayout(toast_2)
    toast_act_2 = QPushButton("Retry", toast_2)
    toast_act_2.setObjectName("toast_act_2")
    toast_act_2.setProperty("e2e_id", "toast.action")
    toast_2_layout.addWidget(toast_act_2)
    layout.addWidget(toast_2)

    disabled_act = QAction("Disabled Action", win)
    disabled_act.setProperty("e2e_id", "act.disabled")
    disabled_act.setEnabled(False)
    win.addAction(disabled_act)

    win.resize(640, 480)
    win.show()
    app.processEvents()

    controller = BridgeServerController(win)
    controller.start()
    client = BridgeClient("127.0.0.1", controller.port, controller.token, timeout=5.0)
    results: dict[str, object] = {}

    try:
        # 1. Contract parity: all client RPC methods exist in ACTIONS and timeout_s is accepted.
        client_methods = collect_client_rpc_methods(bridge_client_path)
        missing_methods = sorted(client_methods - set(ACTIONS.keys()))
        assert client_methods, "expected non-empty BridgeClient RPC method set"
        assert missing_methods == [], f"Missing server ACTIONS: {missing_methods}"
        proc_resp = run_with_qt_loop(
            app,
            lambda: _process_request(
                controller,
                {
                    "id": 1,
                    "token": controller.token,
                    "method": "ping",
                    "params": {},
                    "timeout_s": 2.5,
                },
            ),
        )
        assert proc_resp["ok"] is True, f"_process_request failed: {proc_resp}"
        results["parity_count"] = len(client_methods)

        # 2. query respects limit=1.
        q_res = run_with_qt_loop(
            app,
            lambda: client.query({"class_name": "QPushButton"}, limit=1),
        )
        assert len(q_res["matches"]) == 1, q_res
        assert q_res["count"] >= 2, q_res
        assert q_res["truncated"] is True, q_res

        # 3. process_events(rounds=2, delay_ms=30) runs 10ms QTimer and returns delay_ms == 30.
        timer_fired: list[bool] = []
        QTimer.singleShot(10, lambda: timer_fired.append(True))
        pe_res = run_with_qt_loop(
            app,
            lambda: client.process_events(rounds=2, delay_ms=30),
        )
        assert pe_res["delay_ms"] == 30, pe_res
        assert timer_fired == [True], "expected 10ms timer to fire during process_events"

        # 4. within + properties locators.
        card_b_btn = run_with_qt_loop(
            app,
            lambda: client.get_widget_info(
                {"e2e_id": "rom3d.surface_btn", "within": {"e2e_id": "card.b"}}
            ),
        )
        assert card_b_btn["object_name"] == "btn_b", card_b_btn

        toast_k2_btn = run_with_qt_loop(
            app,
            lambda: client.get_widget_info(
                {
                    "e2e_id": "toast.action",
                    "within": {"e2e_id": "toast.item", "properties": {"toast_key": "k2"}},
                }
            ),
        )
        assert toast_k2_btn["object_name"] == "toast_act_2", toast_k2_btn

        # 5. resolve_widget with strict=True and index=None raises AMBIGUOUS; index=0 succeeds.
        ambig_code = None
        try:
            resolve_widget(win, {"class_name": "QPushButton", "strict": True, "index": None})
        except ServerBridgeError as exc:
            ambig_code = exc.code
        assert ambig_code == "AMBIGUOUS", f"expected AMBIGUOUS, got {ambig_code!r}"
        resolved_first = resolve_widget(
            win, {"class_name": "QPushButton", "strict": True, "index": 0}
        )
        assert isinstance(resolved_first, QPushButton)

        # 6. async_dispatch=True surfaces NOT_FOUND and NOT_READY synchronously.
        not_found_code = None
        try:
            run_with_qt_loop(
                app,
                lambda: client.click({"e2e_id": "does.not.exist"}, async_dispatch=True),
            )
        except ClientBridgeError as exc:
            not_found_code = exc.code
        assert not_found_code == "NOT_FOUND", f"expected NOT_FOUND, got {not_found_code!r}"

        not_ready_code = None
        try:
            run_with_qt_loop(
                app,
                lambda: client.trigger_action(e2e_id="act.disabled", async_dispatch=True),
            )
        except ClientBridgeError as exc:
            not_ready_code = exc.code
        assert not_ready_code == "NOT_READY", f"expected NOT_READY, got {not_ready_code!r}"

        # 8. drag_drop_mime rejection semantics.
        reject_enter = DragProbeWidget(accept_enter=False, accept_move=False)
        reject_enter.show()
        enter_res = input_synth.drag_drop_mime(reject_enter, {"text/plain": "payload"})
        assert enter_res["enter_accepted"] is False, enter_res
        assert reject_enter.move_count == 0
        assert reject_enter.drop_count == 0

        reject_move = DragProbeWidget(accept_enter=True, accept_move=False)
        reject_move.show()
        move_res = input_synth.drag_drop_mime(reject_move, {"text/plain": "payload"})
        assert move_res["move_accepted"] is False, move_res
        assert reject_move.leave_count == 1
        assert reject_move.drop_count == 0

        # 9. hover(w1) followed by hover(w2) delivers Leave to w1.
        probe_1 = EventProbeWidget()
        probe_2 = EventProbeWidget()
        probe_1.show()
        probe_2.show()
        app.processEvents()
        input_synth.hover(probe_1)
        input_synth.hover(probe_2)
        assert QEvent.Type.Leave in probe_1.events, f"missing Leave in {probe_1.events}"

        # 10. trigger_action on an action inside an active popup QMenu running in menu.exec().
        popup_menu = QMenu(win)
        popup_fired: list[bool] = []
        popup_act = popup_menu.addAction("Popup Action")
        popup_act.triggered.connect(lambda: popup_fired.append(True))

        popup_error: dict[str, BaseException] = {}
        popup_state: dict[str, object] = {}

        def _drive_popup() -> None:
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    state = client.get_state()
                    if state.get("active_popup") is not None:
                        break
                    time.sleep(0.01)
                else:
                    raise TimeoutError("popup menu never became active")
                popup_state["trigger"] = client.trigger_action(text="Popup Action")
            except BaseException as exc:
                popup_error["error"] = exc

        safety_timer = QTimer(win)
        safety_timer.setSingleShot(True)
        safety_timer.timeout.connect(popup_menu.close)
        safety_timer.start(3000)

        popup_thread = threading.Thread(target=_drive_popup, daemon=True)
        popup_thread.start()
        popup_menu.exec(win.mapToGlobal(QPoint(20, 20)))
        safety_timer.stop()
        popup_thread.join(timeout=2.0)

        assert "error" not in popup_error, f"popup driver failed: {popup_error.get('error')!r}"
        assert popup_fired == [True], "expected popup menu action slot to fire"
        assert QApplication.activePopupWidget() is None
        assert not popup_menu.isVisible()
    finally:
        controller.stop()

    # 7. stop() immediately wakes a blocked invoke_on_main_thread call with NOT_READY.
    blocked_ctrl = BridgeServerController(win)
    blocked_ctrl.start()
    blocked_outcome: dict[str, object] = {}
    started_ev = threading.Event()

    def _blocked_call() -> None:
        t0 = time.monotonic()
        started_ev.set()
        try:
            blocked_ctrl.invoke_on_main_thread(lambda: {"ok": True}, timeout_s=30.0)
        except ServerBridgeError as exc:
            blocked_outcome["code"] = exc.code
            blocked_outcome["elapsed"] = time.monotonic() - t0
        except BaseException as exc:
            blocked_outcome["error"] = repr(exc)
            blocked_outcome["elapsed"] = time.monotonic() - t0

    waiter = threading.Thread(target=_blocked_call, daemon=True)
    waiter.start()
    started_ev.wait(timeout=1.0)
    time.sleep(0.05)
    blocked_ctrl.stop()
    waiter.join(timeout=3.0)
    assert not waiter.is_alive(), "invoke_on_main_thread did not wake up after stop()"
    assert blocked_outcome.get("code") == "NOT_READY", blocked_outcome
    assert float(blocked_outcome["elapsed"]) < 2.0, blocked_outcome

    print(json.dumps({"ok": True, "parity_count": results["parity_count"]}))


if __name__ == "__main__":
    main()
"""

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(plugin_root), str(studio_dir), *parts])
    env["QT_QPA_PLATFORM"] = "offscreen"

    proc = subprocess.run(
        [str(studio_python), "-c", script, str(bridge_client_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Bridge runtime contract subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON summary line on stdout, got:\n{proc.stdout}"
    data = json.loads(lines[-1])
    assert data["ok"] is True
    assert data["parity_count"] >= 20
