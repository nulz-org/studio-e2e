"""Runtime contract tests exercising BridgeClient against the live Qt bridge plugin offscreen."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_bridge_runtime_contract_offscreen(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    bridge_client_path = REPO_ROOT / "harness" / "bridge_client.py"

    script = r"""import ast
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from harness.bridge_client import BridgeClient, BridgeError as ClientBridgeError
from nulz.qt_ui.services import DialogService, QtDialogService, WorkbenchServices
from nulz_e2e_bridge import input_synth
from nulz_e2e_bridge.actions import ACTIONS, dispatch_action
from nulz_e2e_bridge.locators import BridgeError as ServerBridgeError, resolve_widget
from nulz_e2e_bridge.plugin import E2EBridgePlugin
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
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.resize(80, 40)
        self.events: list[QEvent.Type] = []

    def event(self, ev: QEvent) -> bool:
        self.events.append(ev.type())
        return super().event(ev)


class ClosingWindow(QMainWindow):
    def __init__(self, *, with_shutdown: bool = False) -> None:
        super().__init__()
        self.ctrl: BridgeServerController | None = None
        self.closed_flag = False
        self.closed = False
        if with_shutdown:
            self.shutdown = self._do_shutdown

    def _do_shutdown(self) -> None:
        self.closed = True
        if self.ctrl is not None:
            self.ctrl.stop()

    def closeEvent(self, event) -> None:
        self.closed_flag = True
        if self.ctrl is not None:
            self.ctrl.stop()
        super().closeEvent(event)


def main() -> None:
    bridge_client_path = Path(sys.argv[1])
    app = QApplication.instance() or QApplication([])

    win = QMainWindow()
    central = QWidget(win)
    layout = QVBoxLayout(central)
    win.setCentralWidget(central)

    # Cards with duplicate button ui_id for `within` locator testing.
    card_a = QFrame(central)
    card_a.setProperty("ui_id", "card.a")
    card_a_layout = QVBoxLayout(card_a)
    btn_a = QPushButton("Surface", card_a)
    btn_a.setObjectName("btn_a")
    btn_a.setProperty("ui_id", "rom3d.surface_btn")
    card_a_layout.addWidget(btn_a)
    layout.addWidget(card_a)

    card_b = QFrame(central)
    card_b.setProperty("ui_id", "card.b")
    card_b_layout = QVBoxLayout(card_b)
    btn_b = QPushButton("Surface", card_b)
    btn_b.setObjectName("btn_b")
    btn_b.setProperty("ui_id", "rom3d.surface_btn")
    card_b_layout.addWidget(btn_b)
    layout.addWidget(card_b)

    # Toasts with dynamic `toast_key` property for `within` + `properties` testing.
    toast_1 = QFrame(central)
    toast_1.setProperty("ui_id", "toast.item")
    toast_1.setProperty("toast_key", "k1")
    toast_1_layout = QVBoxLayout(toast_1)
    toast_act_1 = QPushButton("Retry", toast_1)
    toast_act_1.setObjectName("toast_act_1")
    toast_act_1.setProperty("ui_id", "toast.action")
    toast_1_layout.addWidget(toast_act_1)
    layout.addWidget(toast_1)

    toast_2 = QFrame(central)
    toast_2.setProperty("ui_id", "toast.item")
    toast_2.setProperty("toast_key", "k2")
    toast_2_layout = QVBoxLayout(toast_2)
    toast_act_2 = QPushButton("Retry", toast_2)
    toast_act_2.setObjectName("toast_act_2")
    toast_act_2.setProperty("ui_id", "toast.action")
    toast_2_layout.addWidget(toast_act_2)
    layout.addWidget(toast_2)

    tabs = QTabWidget(central)
    tabs.setProperty("ui_id", "test.tabs")
    tabs.addTab(QWidget(), "Installed")
    tabs.addTab(QWidget(), "Catalog")
    layout.addWidget(tabs)

    table = QTableWidget(2, 2, central)
    table.setProperty("ui_id", "test.table")
    for row in range(2):
        for col in range(2):
            table.setItem(row, col, QTableWidgetItem(f"r{row}c{col}"))
    table.selectRow(1)
    layout.addWidget(table)

    tree = QTreeWidget(central)
    tree.setProperty("ui_id", "test.tree")
    tree.setColumnCount(1)
    tree.addTopLevelItem(QTreeWidgetItem(["Item A"]))
    layout.addWidget(tree)

    line_edit = QLineEdit("focus target", central)
    line_edit.setProperty("ui_id", "test.line_edit")
    layout.addWidget(line_edit)

    disabled_act = QAction("Disabled Action", win)
    disabled_act.setProperty("ui_id", "act.disabled")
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
                {"ui_id": "rom3d.surface_btn", "within": {"ui_id": "card.b"}}
            ),
        )
        assert card_b_btn["object_name"] == "btn_b", card_b_btn

        toast_k2_btn = run_with_qt_loop(
            app,
            lambda: client.get_widget_info(
                {
                    "ui_id": "toast.action",
                    "within": {"ui_id": "toast.item", "properties": {"toast_key": "k2"}},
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
                lambda: client.click({"ui_id": "does.not.exist"}, async_dispatch=True),
            )
        except ClientBridgeError as exc:
            not_found_code = exc.code
        assert not_found_code == "NOT_FOUND", f"expected NOT_FOUND, got {not_found_code!r}"

        not_ready_code = None
        try:
            run_with_qt_loop(
                app,
                lambda: client.trigger_action(ui_id="act.disabled", async_dispatch=True),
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

        # 9b. hover(parent) -> hover(child) keeps parent entered; hover(other) leaves both.
        parent_probe = EventProbeWidget()
        parent_probe.resize(120, 80)
        child_probe = EventProbeWidget(parent_probe)
        child_probe.setGeometry(10, 10, 60, 30)
        other_probe = EventProbeWidget()
        parent_probe.show()
        other_probe.show()
        app.processEvents()
        input_synth.hover(parent_probe)
        assert QEvent.Type.Enter in parent_probe.events, parent_probe.events
        assert QEvent.Type.Leave not in parent_probe.events, parent_probe.events
        input_synth.hover(child_probe)
        assert QEvent.Type.Enter in child_probe.events, child_probe.events
        assert QEvent.Type.Leave not in parent_probe.events, parent_probe.events
        input_synth.hover(other_probe)
        assert QEvent.Type.Leave in child_probe.events, child_probe.events
        assert QEvent.Type.Leave in parent_probe.events, parent_probe.events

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

        # 11. QTabWidget and QTableWidget info and click_tab.
        tabs_info = run_with_qt_loop(
            app,
            lambda: client.get_widget_info({"ui_id": "test.tabs"}),
        )
        assert tabs_info["current_index"] == 0, tabs_info
        assert tabs_info["current_text"] == "Installed", tabs_info
        assert tabs_info["count"] == 2, tabs_info

        run_with_qt_loop(
            app,
            lambda: client.click_tab({"ui_id": "test.tabs"}, text="Catalog"),
        )
        tabs_after = run_with_qt_loop(
            app,
            lambda: client.get_widget_info({"ui_id": "test.tabs"}),
        )
        assert tabs_after["current_index"] == 1, tabs_after
        assert tabs_after["current_text"] == "Catalog", tabs_after

        table_info = run_with_qt_loop(
            app,
            lambda: client.get_widget_info({"ui_id": "test.table"}),
        )
        assert table_info["current_index"] == 1, table_info
        assert table_info["count"] == 2, table_info

        # 12. QFileDialog set_file validation and accept checks across modes.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp_dir = Path(tmp_name)
            existing_file = tmp_dir / "existing.dbc"
            existing_file.write_text('VERSION ""\n', encoding="utf-8")
            sub_dir = tmp_dir / "sub_dir"
            sub_dir.mkdir()

            def _assert_set_file_error(
                dlg_id: str,
                file_path: Path,
                expected_code: str,
            ) -> None:
                err_code = None
                try:
                    run_with_qt_loop(
                        app,
                        lambda: client.dialog_action(
                            "set_file",
                            file_path=file_path,
                            accept=True,
                            locator={"ui_id": dlg_id},
                        ),
                    )
                except ClientBridgeError as exc:
                    err_code = exc.code
                assert err_code == expected_code, (
                    f"expected {expected_code!r} for {file_path}, got {err_code!r}"
                )

            existing_dlg = QFileDialog(win)
            existing_dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            existing_dlg.setFileMode(QFileDialog.FileMode.ExistingFile)
            existing_dlg.setProperty("ui_id", "test.file_dlg.existing")
            existing_dlg.open()
            app.processEvents()
            try:
                _assert_set_file_error(
                    "test.file_dlg.existing",
                    tmp_dir / "missing.dbc",
                    "NOT_FOUND",
                )
                existing_res = run_with_qt_loop(
                    app,
                    lambda: client.dialog_action(
                        "set_file",
                        file_path=existing_file,
                        accept=True,
                        locator={"ui_id": "test.file_dlg.existing"},
                    ),
                )
                assert existing_res["accepted"] is True, existing_res
                assert Path(existing_res["file_path"]).resolve() == existing_file.resolve()
                assert existing_dlg.result() == QDialog.DialogCode.Accepted
            finally:
                existing_dlg.close()
                existing_dlg.deleteLater()
                app.processEvents()

            save_dlg = QFileDialog(win)
            save_dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            save_dlg.setFileMode(QFileDialog.FileMode.AnyFile)
            save_dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
            save_dlg.setProperty("ui_id", "test.file_dlg.save")
            save_dlg.open()
            app.processEvents()
            try:
                _assert_set_file_error(
                    "test.file_dlg.save",
                    tmp_dir / "no_such_dir" / "out.bin",
                    "NOT_FOUND",
                )
                save_target = sub_dir / "out.bin"
                save_res = run_with_qt_loop(
                    app,
                    lambda: client.dialog_action(
                        "set_file",
                        file_path=save_target,
                        accept=True,
                        locator={"ui_id": "test.file_dlg.save"},
                    ),
                )
                assert save_res["accepted"] is True, save_res
                assert Path(save_res["file_path"]).resolve() == save_target.resolve()
            finally:
                save_dlg.close()
                save_dlg.deleteLater()
                app.processEvents()

            dir_dlg = QFileDialog(win)
            dir_dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            dir_dlg.setFileMode(QFileDialog.FileMode.Directory)
            dir_dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
            dir_dlg.setProperty("ui_id", "test.file_dlg.dir")
            dir_dlg.open()
            app.processEvents()
            try:
                _assert_set_file_error(
                    "test.file_dlg.dir",
                    existing_file,
                    "BAD_REQUEST",
                )
                _assert_set_file_error(
                    "test.file_dlg.dir",
                    tmp_dir / "no_such_dir",
                    "NOT_FOUND",
                )
                dir_res = run_with_qt_loop(
                    app,
                    lambda: client.dialog_action(
                        "set_file",
                        file_path=sub_dir,
                        accept=True,
                        locator={"ui_id": "test.file_dlg.dir"},
                    ),
                )
                assert dir_res["accepted"] is True, dir_res
                assert Path(dir_res["file_path"]).resolve() == sub_dir.resolve()
            finally:
                dir_dlg.close()
                dir_dlg.deleteLater()
                app.processEvents()

        # 13. Deferred QTreeWidgetItem action survives tree.clear() without RuntimeError.
        deferred = dispatch_action(
            "select_list_item",
            win,
            {"locator": {"ui_id": "test.tree"}, "text": "Item A", "click": True},
            async_dispatch=True,
        )
        assert hasattr(deferred, "trigger"), f"expected DeferredAction, got {deferred!r}"
        tree.clear()
        deferred.trigger()

        # 13b. get_state includes dpr/ui_scale; set_window_size and clear_focus work live.
        win_state = run_with_qt_loop(app, lambda: client.get_state())
        assert isinstance(win_state["dpr"], (int, float)) and not isinstance(
            win_state["dpr"], bool
        ), win_state
        assert float(win_state["dpr"]) >= 1.0, win_state
        assert "ui_scale" in win_state, win_state

        resize_res = run_with_qt_loop(app, lambda: client.set_window_size(800, 600))
        assert resize_res["geometry"]["w"] == 800, resize_res
        assert resize_res["geometry"]["h"] == 600, resize_res
        assert float(resize_res["dpr"]) >= 1.0, resize_res
        assert win.width() == 800 and win.height() == 600

        for bad_params in (
            {"width": 0, "height": 600},
            {"width": True, "height": 600},
            {"width": 800, "height": -1},
            {"width": 800, "height": 600, "x": True},
        ):
            bad_code = None
            try:
                run_with_qt_loop(
                    app,
                    lambda p=bad_params: client.call("set_window_size", p),
                )
            except ClientBridgeError as exc:
                bad_code = exc.code
            assert bad_code == "BAD_REQUEST", (
                f"expected BAD_REQUEST for {bad_params}, got {bad_code!r}"
            )

        win.activateWindow()
        line_edit.setFocus()
        app.processEvents()
        QApplication.sendPostedEvents(None, 0)
        assert QApplication.focusWidget() is line_edit
        cleared = run_with_qt_loop(app, lambda: client.clear_focus())
        assert cleared == {"cleared": True, "previous_class": "QLineEdit"}, cleared
        assert QApplication.focusWidget() is None
        cleared_again = run_with_qt_loop(app, lambda: client.clear_focus())
        assert cleared_again == {"cleared": False, "previous_class": None}, cleared_again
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

    # 14. close_window returns closed=True when closeEvent / shutdown calls controller.stop().
    close_win_1 = ClosingWindow(with_shutdown=False)
    close_win_1.resize(200, 120)
    close_win_1.show()
    app.processEvents()
    close_ctrl_1 = BridgeServerController(close_win_1)
    close_win_1.ctrl = close_ctrl_1
    close_ctrl_1.start()
    try:
        close_client_1 = BridgeClient(
            "127.0.0.1", close_ctrl_1.port, close_ctrl_1.token, timeout=5.0
        )
        close_res_1 = run_with_qt_loop(
            app,
            lambda: close_client_1.close_window(force=False),
        )
        assert close_res_1.get("closed") is True, close_res_1
        deadline_1 = time.monotonic() + 1.0
        while time.monotonic() < deadline_1 and not (
            close_win_1.closed_flag and close_ctrl_1.stopped
        ):
            app.processEvents()
            QApplication.sendPostedEvents(None, 0)
            time.sleep(0.005)
        assert close_win_1.closed_flag is True
        assert close_ctrl_1.stopped is True
    finally:
        close_ctrl_1.stop()

    close_win_2 = ClosingWindow(with_shutdown=True)
    close_win_2.resize(200, 120)
    close_win_2.show()
    app.processEvents()
    close_ctrl_2 = BridgeServerController(close_win_2)
    close_win_2.ctrl = close_ctrl_2
    close_ctrl_2.start()
    try:
        close_client_2 = BridgeClient(
            "127.0.0.1", close_ctrl_2.port, close_ctrl_2.token, timeout=5.0
        )
        close_res_2 = run_with_qt_loop(
            app,
            lambda: close_client_2.close_window(force=True),
        )
        assert close_res_2.get("closed") is True, close_res_2
        deadline_2 = time.monotonic() + 1.0
        while time.monotonic() < deadline_2 and not (
            close_win_2.closed_flag and close_ctrl_2.stopped
        ):
            app.processEvents()
            QApplication.sendPostedEvents(None, 0)
            time.sleep(0.005)
        assert close_win_2.closed is True
        assert close_win_2.closed_flag is True
        assert close_ctrl_2.stopped is True
    finally:
        close_ctrl_2.stop()

    # 14b. Deferred non-force close_window suppresses RuntimeError from target.close().
    class _RuntimeErrorCloseWindow(QMainWindow):
        def close(self) -> bool:
            raise RuntimeError("Internal C++ object already deleted")

    err_close_win = _RuntimeErrorCloseWindow()
    deferred_close = dispatch_action(
        "close_window",
        err_close_win,
        {"force": False},
        async_dispatch=False,
    )
    assert hasattr(deferred_close, "trigger")
    deferred_close.trigger()

    # 15. E2EBridgePlugin.register_ui prefers ctx.override_services /
    # ctx.register_shutdown_listener, falls back cleanly to window methods and
    # configure_services, prevents listener leaks on repeated register_ui, and restores
    # AA_DontUseNativeDialogs idempotently.
    class _LayeredServiceWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self._base_services = WorkbenchServices(dialogs=QtDialogService(native=True))
            self._service_layers: list[tuple[int, dict[str, object]]] = []
            self._next_layer_id = 0
            self._services = self._base_services
            self.shutdown_listeners: list[object] = []
            self.override_calls: list[dict[str, object]] = []
            self.undo_calls = 0
            self.configure_calls = 0
            self.closed = False

        @property
        def base_services(self) -> WorkbenchServices:
            return self._base_services

        @property
        def services(self) -> WorkbenchServices:
            return self._services

        def _rebuild_services(self) -> None:
            merged = self._base_services
            for _, layer in self._service_layers:
                merged = merged.with_overrides(**layer)
            self._services = merged

        def register_shutdown_listener(self, cb) -> None:
            self.shutdown_listeners.append(cb)

        def unregister_shutdown_listener(self, cb) -> None:
            self.shutdown_listeners = [item for item in self.shutdown_listeners if item is not cb]

        def configure_services(self, services: WorkbenchServices) -> None:
            self.configure_calls += 1
            self._base_services = services
            self._rebuild_services()

        def override_services(
            self,
            *,
            dialogs=None,
            plugin_catalog=None,
            updates=None,
        ):
            layer: dict[str, object] = {}
            if dialogs is not None:
                layer["dialogs"] = dialogs
            if plugin_catalog is not None:
                layer["plugin_catalog"] = plugin_catalog
            if updates is not None:
                layer["updates"] = updates
            self.override_calls.append(dict(layer))
            layer_id = self._next_layer_id
            self._next_layer_id += 1
            self._service_layers.append((layer_id, layer))
            self._rebuild_services()
            removed = False

            def _undo() -> None:
                nonlocal removed
                self.undo_calls += 1
                if removed:
                    return
                removed = True
                self._service_layers = [
                    (lid, data) for lid, data in self._service_layers if lid != layer_id
                ]
                self._rebuild_services()

            return _undo

    class _LegacyServiceWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.services = WorkbenchServices(dialogs=QtDialogService(native=True))
            self.configure_calls = 0
            self.closed = False

        def configure_services(self, services: WorkbenchServices) -> None:
            self.configure_calls += 1
            self.services = services

    class _PluginCtx:
        def __init__(self, window: QMainWindow) -> None:
            self.window = window
            self.cleanups: list[object] = []
            self.override_calls: list[dict[str, object]] = []
            self.shutdown_registrations: list[object] = []

        def override_services(
            self,
            *,
            dialogs=None,
            plugin_catalog=None,
            updates=None,
        ):
            kwargs: dict[str, object] = {}
            if dialogs is not None:
                kwargs["dialogs"] = dialogs
            if plugin_catalog is not None:
                kwargs["plugin_catalog"] = plugin_catalog
            if updates is not None:
                kwargs["updates"] = updates
            self.override_calls.append(dict(kwargs))
            undo = self.window.override_services(**kwargs)
            done = False

            def _safe_undo() -> None:
                nonlocal done
                if done or getattr(self.window, "closed", False):
                    return
                done = True
                undo()

            self.cleanups.append(_safe_undo)
            return _safe_undo

        def register_shutdown_listener(self, fn) -> None:
            self.shutdown_registrations.append(fn)
            self.window.register_shutdown_listener(fn)
            self.cleanups.append(lambda: self.window.unregister_shutdown_listener(fn))

        def add_cleanup(self, cb) -> None:
            self.cleanups.append(cb)

        def rollback(self) -> None:
            pending = list(reversed(self.cleanups))
            self.cleanups.clear()
            for cb in pending:
                cb()

    class _FallbackPluginCtx:
        def __init__(self, window: QMainWindow) -> None:
            self.window = window
            self.cleanups: list[object] = []

        def add_cleanup(self, cb) -> None:
            self.cleanups.append(cb)

    class _OverrideOnlyCtx:
        def __init__(self, window: QMainWindow) -> None:
            self.window = window
            self.cleanups: list[object] = []
            self.override_calls = 0

        def override_services(self, **kwargs):
            del kwargs
            self.override_calls += 1
            raise AssertionError("ctx.override_services must not be called for legacy window")

        def add_cleanup(self, cb) -> None:
            self.cleanups.append(cb)

    saved_attr = bool(
        QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    )
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, False)
    try:
        sibling_catalog = object()
        sibling_updates = object()

        # 15a. ctx.override_services + ctx.register_shutdown_listener path.
        layered_win = _LayeredServiceWindow()
        for prop_name in ("services", "base_services"):
            try:
                setattr(layered_win, prop_name, layered_win.base_services)
            except AttributeError:
                pass
            else:
                raise AssertionError(f"Expected {prop_name} to be a read-only property")
        layered_initial = layered_win.services
        layered_ctx = _PluginCtx(layered_win)
        plugin = E2EBridgePlugin()
        plugin.register_ui(layered_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        assert layered_win.configure_calls == 0
        assert len(layered_ctx.override_calls) == 1
        assert set(layered_ctx.override_calls[0]) == {"dialogs"}
        assert len(layered_win.override_calls) == 1
        assert set(layered_win.override_calls[0]) == {"dialogs"}
        assert len(layered_ctx.shutdown_registrations) == 1
        assert len(layered_win.shutdown_listeners) == 1
        assert isinstance(layered_win.services.dialogs, DialogService)
        assert layered_win.services.dialogs.native is False
        assert layered_win.services.plugin_catalog is layered_initial.plugin_catalog
        assert layered_win.services.updates is layered_initial.updates
        assert layered_win.base_services is layered_initial

        # Re-registering without rollback restores prior state and leaks zero listeners.
        plugin.register_ui(layered_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        assert layered_win.configure_calls == 0
        assert len(layered_ctx.override_calls) == 2
        assert len(layered_win.override_calls) == 2
        assert layered_win.undo_calls == 1
        assert len(layered_ctx.shutdown_registrations) == 2
        assert len(layered_win.shutdown_listeners) == 1
        assert isinstance(layered_win.services.dialogs, DialogService)
        assert layered_win.services.dialogs.native is False

        # Sibling plugin overrides plugin_catalog/updates; bridge unloads first.
        undo_sibling = layered_win.override_services(
            plugin_catalog=sibling_catalog,
            updates=sibling_updates,
        )
        layered_cleanup = layered_ctx.cleanups[-1]
        layered_cleanup()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert layered_win.configure_calls == 0
        assert layered_win.undo_calls == 2
        assert len(layered_win.shutdown_listeners) == 0
        assert layered_win.services.dialogs is layered_initial.dialogs
        assert layered_win.services.dialogs.native is True
        assert layered_win.services.plugin_catalog is sibling_catalog
        assert layered_win.services.updates is sibling_updates

        # Idempotent cleanup and rollback.
        layered_cleanup()
        layered_ctx.rollback()
        assert layered_win.undo_calls == 2
        assert layered_win.configure_calls == 0
        assert len(layered_win.shutdown_listeners) == 0

        undo_sibling()
        assert layered_win.services.plugin_catalog is layered_initial.plugin_catalog
        assert layered_win.services.updates is layered_initial.updates

        # Closed window skips service undo while restoring Qt attribute and clearing listener.
        plugin.register_ui(layered_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        assert len(layered_win.shutdown_listeners) == 1
        services_before_closed = layered_win.services
        undo_before_closed = layered_win.undo_calls
        layered_win.closed = True
        layered_ctx.rollback()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert layered_win.undo_calls == undo_before_closed
        assert layered_win.services is services_before_closed
        assert len(layered_win.shutdown_listeners) == 0

        # 15b. Fallback path when ctx lacks override_services and register_shutdown_listener.
        fb_win = _LayeredServiceWindow()
        fb_initial = fb_win.services
        fb_ctx = _FallbackPluginCtx(fb_win)
        fb_plugin = E2EBridgePlugin()
        fb_plugin.register_ui(fb_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        assert fb_win.configure_calls == 0
        assert len(fb_win.override_calls) == 1
        assert len(fb_win.shutdown_listeners) == 1
        assert len(fb_ctx.cleanups) == 1
        assert isinstance(fb_win.services.dialogs, DialogService)
        assert fb_win.services.dialogs.native is False

        fb_plugin.register_ui(fb_ctx)
        assert fb_win.undo_calls == 1
        assert len(fb_win.override_calls) == 2
        assert len(fb_win.shutdown_listeners) == 1
        assert len(fb_ctx.cleanups) == 2

        fb_ctx.cleanups[-1]()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert fb_win.undo_calls == 2
        assert len(fb_win.shutdown_listeners) == 0
        assert fb_win.services.dialogs is fb_initial.dialogs
        assert fb_win.services.dialogs.native is True

        # 15c. Legacy configure_services window fallback path.
        legacy_win = _LegacyServiceWindow()
        legacy_initial = legacy_win.services
        legacy_ctx = _FallbackPluginCtx(legacy_win)
        legacy_plugin = E2EBridgePlugin()
        legacy_plugin.register_ui(legacy_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        assert isinstance(legacy_win.services.dialogs, DialogService)
        assert legacy_win.services.dialogs.native is False
        assert len(legacy_ctx.cleanups) == 1

        # Sibling plugin overrides plugin_catalog/updates via configure_services.
        legacy_win.configure_services(
            legacy_win.services.with_overrides(
                plugin_catalog=sibling_catalog,
                updates=sibling_updates,
            )
        )
        legacy_cleanup = legacy_ctx.cleanups[-1]
        legacy_cleanup()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert legacy_win.services.dialogs is legacy_initial.dialogs
        assert legacy_win.services.dialogs.native is True
        assert legacy_win.services.plugin_catalog is sibling_catalog
        assert legacy_win.services.updates is sibling_updates

        legacy_calls_after_cleanup = legacy_win.configure_calls
        legacy_cleanup()
        assert legacy_win.configure_calls == legacy_calls_after_cleanup

        # Closed legacy window skips configure_services while restoring the Qt attribute.
        legacy_plugin.register_ui(legacy_ctx)
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is True
        )
        legacy_calls_before_closed = legacy_win.configure_calls
        legacy_win.closed = True
        legacy_ctx.cleanups[-1]()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert legacy_win.configure_calls == legacy_calls_before_closed

        # Newer ctx with override_services wrapping legacy window falls back to configure_services.
        legacy_win_2 = _LegacyServiceWindow()
        override_only_ctx = _OverrideOnlyCtx(legacy_win_2)
        legacy_plugin_2 = E2EBridgePlugin()
        legacy_plugin_2.register_ui(override_only_ctx)
        assert override_only_ctx.override_calls == 0
        assert legacy_win_2.configure_calls == 1
        assert isinstance(legacy_win_2.services.dialogs, DialogService)
        assert legacy_win_2.services.dialogs.native is False
        override_only_ctx.cleanups[-1]()
        assert (
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs) is False
        )
        assert legacy_win_2.configure_calls == 2
        assert legacy_win_2.services.dialogs.native is True
    finally:
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, saved_attr)

    # 16. attach_external_sensor / detach_external_sensor rely only on public controller APIs.
    class _FakeSensorConnection:
        def __init__(self, bound_port: int = 43210) -> None:
            self.bound_port = bound_port
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeTransportRegistry:
        def __init__(self) -> None:
            self.open_calls = 0
            self.opened: list[_FakeSensorConnection] = []

        def open(self, cfg) -> _FakeSensorConnection:
            del cfg
            self.open_calls += 1
            conn = _FakeSensorConnection()
            self.opened.append(conn)
            return conn

    class _FakeSensorController:
        def __init__(self) -> None:
            self.transport_registry = _FakeTransportRegistry()
            self.active: list[str] = []
            self.attach_calls: list[tuple[object, str | None, object]] = []
            self.fail_attach: Exception | None = None

        def attach_external_sensor(
            self,
            cfg,
            *,
            sensor_id: str | None = None,
            connection=None,
        ) -> str:
            self.attach_calls.append((cfg, sensor_id, connection))
            if self.fail_attach is not None:
                raise self.fail_attach
            resolved = sensor_id if sensor_id is not None else f"auto-{len(self.active) + 1}"
            self.active.append(resolved)
            return resolved

        def active_external_sensors(self) -> list[str]:
            return list(self.active)

        def detach_external_sensor(self, sensor_id: str) -> bool:
            if sensor_id not in self.active:
                return False
            self.active.remove(sensor_id)
            return True

    fake_ctrl = _FakeSensorController()
    assert not hasattr(fake_ctrl, "_external_sensors")
    fake_win = QMainWindow()
    fake_win.controller = fake_ctrl

    bad_sensor_code = None
    try:
        dispatch_action(
            "attach_external_sensor",
            fake_win,
            {
                "interface": "udp_json",
                "channel": "udp://127.0.0.1:0",
                "sensor_id": "   ",
            },
        )
    except ServerBridgeError as exc:
        bad_sensor_code = exc.code
    assert bad_sensor_code == "BAD_REQUEST", f"expected BAD_REQUEST, got {bad_sensor_code!r}"
    assert fake_ctrl.transport_registry.open_calls == 0

    attach_res = dispatch_action(
        "attach_external_sensor",
        fake_win,
        {
            "interface": "udp_json",
            "channel": "udp://127.0.0.1:0",
            "sensor_id": " ext-wb ",
        },
    )
    assert attach_res == {
        "sensor_id": "ext-wb",
        "bound_port": 43210,
        "active_sensors": ["ext-wb"],
    }, attach_res
    assert fake_ctrl.transport_registry.open_calls == 1
    first_conn = fake_ctrl.transport_registry.opened[0]
    assert first_conn.closed is False
    recorded_cfg, recorded_id, recorded_conn = fake_ctrl.attach_calls[0]
    assert recorded_cfg.provider_id == "external-sensor"
    assert recorded_cfg.interface == "udp_json"
    assert recorded_cfg.channel == "udp://127.0.0.1:0"
    assert recorded_cfg.listen_only is True
    assert recorded_id == "ext-wb"
    assert recorded_conn is first_conn

    fake_ctrl.fail_attach = RuntimeError("boom")
    boom_exc = None
    try:
        dispatch_action(
            "attach_external_sensor",
            fake_win,
            {
                "interface": "udp_json",
                "channel": "udp://127.0.0.1:0",
                "sensor_id": "ext-fail",
            },
        )
    except RuntimeError as exc:
        boom_exc = exc
    assert boom_exc is not None and str(boom_exc) == "boom", f"unexpected error: {boom_exc!r}"
    assert fake_ctrl.transport_registry.open_calls == 2
    failed_conn = fake_ctrl.transport_registry.opened[1]
    assert failed_conn.closed is True
    assert fake_ctrl.active_external_sensors() == ["ext-wb"]
    fake_ctrl.fail_attach = None

    detach_res = dispatch_action(
        "detach_external_sensor",
        fake_win,
        {"sensor_id": " ext-wb "},
    )
    assert detach_res == {"detached": True, "active_sensors": []}, detach_res

    # 17. get_plugin_host_info / invoke_plugin_mcp_tool use public PluginHost and MCP APIs only.
    from types import SimpleNamespace

    empty_win = QMainWindow()
    for method_name, method_params in (
        ("get_plugin_host_info", {}),
        ("invoke_plugin_mcp_tool", {"server_name": "srv", "tool_name": "t"}),
    ):
        err_code = None
        try:
            dispatch_action(method_name, empty_win, method_params)
        except ServerBridgeError as exc:
            err_code = exc.code
        assert err_code == "NOT_READY", f"expected NOT_READY for {method_name}, got {err_code!r}"

    class _Reg:
        def __init__(self, items):
            self._items = list(items)

        def providers(self):
            return tuple(self._items)

        def all(self):
            return tuple(self._items)

        def diagnostic_targets(self):
            return (SimpleNamespace(target_id="tgt.b"), SimpleNamespace(target_id="tgt.a"))

    class _DynoReg:
        def preset_ids(self):
            return ("dyno.b", "dyno.a")

    class _FakeHost:
        protocols = _Reg(
            [SimpleNamespace(protocol_id="proto.b"), SimpleNamespace(protocol_id="proto.a")]
        )
        can_decoders = _Reg([SimpleNamespace(decoder_id="dec.1")])
        demo_sources = _Reg([SimpleNamespace(source_id="demo.1")])
        dynamic_watch = _Reg([SimpleNamespace(provider_id="dw.1")])
        rom_formats = _Reg([SimpleNamespace(format_id="fmt.1")])
        checksums = _Reg([SimpleNamespace(provider_id="chk.1")])
        diagnostics = _Reg([SimpleNamespace(provider_id="diag.1")])
        dyno_presets = _DynoReg()
        event_rules = _Reg([SimpleNamespace(provider_id="ev.1")])
        axis_bindings = _Reg([SimpleNamespace(rule_id="ax.2"), SimpleNamespace(rule_id="ax.1")])
        flash_providers = _Reg([SimpleNamespace(provider_id="fl.1")])
        live_tuning_providers = _Reg([SimpleNamespace(provider_id="lt.1")])
        mcp_extensions = _Reg([SimpleNamespace(extension_id="mcp.ext.1")])

        def loaded_plugin_ids(self):
            return ("sample.plugin",)

        def statuses(self):
            manifest = SimpleNamespace(
                name="Sample",
                version="1.2.3",
                api_version="1.0",
                capabilities=("protocol", "mcp"),
                default_enabled=True,
            )
            return (
                SimpleNamespace(
                    plugin_id="sample.plugin",
                    manifest=manifest,
                    state="loaded",
                    source="dir",
                    ui_loaded=True,
                    error="",
                    ui_error="",
                    owned_capabilities={"protocol": ("proto.a",), "can_decoder": ("dec.1",)},
                    source_path="",
                ),
            )

        def rom_definition_source_count(self):
            return 2

        def bundled_rom_definition_paths(self):
            return (Path("/tmp/a.json"), Path("/tmp/b.xml"))

    class _FakeMcpHandler:
        def __init__(self):
            self.calls = []

        def handle_payload(self, payload, *, read_only=False):
            self.calls.append((payload, read_only))
            if payload["method"] == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "z_tool"}, {"name": "a_tool"}]},
                }
            return {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }

    class _FakeRegistryMcpHandler:
        def __init__(self):
            self.calls = []
            self.registry = SimpleNamespace(
                list_specs=lambda: (SimpleNamespace(name="reg_z"), SimpleNamespace(name="reg_a"))
            )

        def handle_payload(self, payload, *, read_only=False):
            self.calls.append((payload, read_only))
            raise AssertionError("tools/list must not run when registry.list_specs is available")

    entered_ev = threading.Event()
    release_ev = threading.Event()
    block_info: dict[str, object] = {}

    class _BlockingMcpHandler:
        def handle_payload(self, payload, *, read_only=False):
            block_info["thread"] = threading.current_thread()
            block_info["payload"] = payload
            block_info["read_only"] = read_only
            entered_ev.set()
            assert release_ev.wait(timeout=5.0), "blocking MCP handler timed out"
            return {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"content": [{"text": "done"}]},
            }

    mcp_handler = _FakeMcpHandler()
    reg_handler = _FakeRegistryMcpHandler()
    blocking_handler = _BlockingMcpHandler()

    class _FakeMcpServer:
        def available_extra_servers(self):
            return ("extra_ro", "extra_reg")

        def resolve_agent_server(self, name):
            return {
                "extra_ro": mcp_handler,
                "extra_reg": reg_handler,
                "extra_block": blocking_handler,
            }.get(name)

        def system_prompt_fragments(self):
            return ("frag-1",)

    plugin_win = QMainWindow()
    plugin_win.controller = SimpleNamespace(
        plugin_host=_FakeHost(),
        all_presets=lambda: (SimpleNamespace(id="preset.b"), SimpleNamespace(id="preset.a")),
    )
    plugin_win.agent_plugin = SimpleNamespace(server=_FakeMcpServer())

    host_info = dispatch_action("get_plugin_host_info", plugin_win, {})
    assert host_info["loaded_plugin_ids"] == ["sample.plugin"], host_info
    assert host_info["plugins"][0]["owned_capabilities"] == ["can_decoder", "protocol"], host_info
    assert host_info["plugins"][0]["source_path"] is None, host_info
    assert host_info["registries"]["protocols"] == ["proto.a", "proto.b"], host_info
    assert host_info["registries"]["diagnostic_targets"] == ["tgt.a", "tgt.b"], host_info
    assert host_info["registries"]["presets"] == ["preset.a", "preset.b"], host_info
    assert host_info["registries"]["dyno_presets"] == ["dyno.a", "dyno.b"], host_info
    assert host_info["registries"]["axis_bindings"] == ["ax.1", "ax.2"], host_info
    assert host_info["registries"]["mcp_extensions"] == ["mcp.ext.1"], host_info
    assert host_info["registries"]["rom_definition_sources"] == 2, host_info
    expected_paths = [str(Path("/tmp/a.json")), str(Path("/tmp/b.xml"))]
    assert host_info["registries"]["rom_definition_paths"] == expected_paths
    assert host_info["mcp_extra_servers"] == {
        "extra_ro": ["a_tool", "z_tool"],
        "extra_reg": ["reg_a", "reg_z"],
    }, host_info
    assert host_info["mcp_prompt_fragments"] == ["frag-1"], host_info
    assert mcp_handler.calls[0][1] is True
    assert reg_handler.calls == []

    for bad_params in (
        {"server_name": "  ", "tool_name": "a_tool"},
        {"server_name": "extra_ro", "tool_name": ""},
        {"server_name": "extra_ro", "tool_name": "a_tool", "arguments": ["bad"]},
    ):
        err_code = None
        try:
            dispatch_action("invoke_plugin_mcp_tool", plugin_win, bad_params)
        except ServerBridgeError as exc:
            err_code = exc.code
        assert err_code == "BAD_REQUEST", f"expected BAD_REQUEST for {bad_params}, got {err_code!r}"

    nf_code = None
    try:
        dispatch_action(
            "invoke_plugin_mcp_tool",
            plugin_win,
            {"server_name": "missing", "tool_name": "a_tool"},
        )
    except ServerBridgeError as exc:
        nf_code = exc.code
    assert nf_code == "NOT_FOUND", f"expected NOT_FOUND, got {nf_code!r}"

    tool_res = dispatch_action(
        "invoke_plugin_mcp_tool",
        plugin_win,
        {"server_name": " extra_ro ", "tool_name": " a_tool ", "arguments": {"x": 1}},
    )
    assert tool_res["server_name"] == "extra_ro", tool_res
    assert tool_res["tool_name"] == "a_tool", tool_res
    assert tool_res["response"]["result"]["content"][0]["text"] == "ok", tool_res
    last_payload, last_ro = mcp_handler.calls[-1]
    assert last_ro is True
    assert last_payload["method"] == "tools/call"
    assert last_payload["params"] == {"name": "a_tool", "arguments": {"x": 1}}

    # Blocking plugin MCP tool runs off the Qt main thread while ping stays responsive.
    main_thread = threading.current_thread()
    mcp_ctrl = BridgeServerController(plugin_win)
    mcp_ctrl.start()
    try:
        mcp_client = BridgeClient("127.0.0.1", mcp_ctrl.port, mcp_ctrl.token, timeout=5.0)
        ping_client = BridgeClient("127.0.0.1", mcp_ctrl.port, mcp_ctrl.token, timeout=5.0)
        call_box: dict[str, object] = {}
        call_done = threading.Event()

        def _invoke_blocking() -> None:
            try:
                call_box["result"] = mcp_client.call(
                    "invoke_plugin_mcp_tool",
                    {"server_name": "extra_block", "tool_name": "slow_tool", "arguments": {"k": 2}},
                )
            except BaseException as exc:
                call_box["error"] = exc
            finally:
                call_done.set()

        invoker = threading.Thread(target=_invoke_blocking, daemon=True)
        invoker.start()
        deadline = time.monotonic() + 3.0
        while not entered_ev.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert entered_ev.is_set(), "blocking MCP handler was never entered"
        assert not call_done.is_set()
        assert block_info["thread"] is not main_thread
        ping_res = run_with_qt_loop(app, ping_client.ping, timeout_s=3.0)
        assert ping_res["pong"] is True, ping_res
        assert not call_done.is_set()
        release_ev.set()
        invoker.join(timeout=3.0)
        assert call_done.is_set() and "error" not in call_box, call_box
        assert block_info["read_only"] is True
        assert call_box["result"]["response"]["result"]["content"][0]["text"] == "done"
    finally:
        release_ev.set()
        mcp_ctrl.stop()

    print(json.dumps({"ok": True, "parity_count": results["parity_count"]}))


if __name__ == "__main__":
    main()
"""

    env = dict(os.environ)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(plugin_root), str(studio_dir), *parts])
    env["QT_QPA_PLATFORM"] = "offscreen"

    script_path = tmp_path / "run_bridge_runtime_contract.py"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [str(studio_python), str(script_path), str(bridge_client_path)],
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
