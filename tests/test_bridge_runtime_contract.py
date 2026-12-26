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
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QScrollBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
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

    # Cards with duplicate button ui_id and toasts with dynamic toast_key for within/properties.
    for tag in ("a", "b"):
        card = QFrame(central)
        card.setProperty("ui_id", f"card.{tag}")
        btn = QPushButton("Surface", card)
        btn.setObjectName(f"btn_{tag}")
        btn.setProperty("ui_id", "rom3d.surface_btn")
        QVBoxLayout(card).addWidget(btn)
        layout.addWidget(card)
    for idx in (1, 2):
        toast = QFrame(central)
        toast.setProperty("ui_id", "toast.item")
        toast.setProperty("toast_key", f"k{idx}")
        tbtn = QPushButton("Retry", toast)
        tbtn.setObjectName(f"toast_act_{idx}")
        tbtn.setProperty("ui_id", "toast.action")
        QVBoxLayout(toast).addWidget(tbtn)
        layout.addWidget(toast)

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
    line_edit.setToolTip("Full tooltip text")
    layout.addWidget(line_edit)

    def _expect_err(exc_cls, expected_code: str, fn, label: str = ""):
        try:
            fn()
        except exc_cls as exc:
            assert exc.code == expected_code, (
                f"expected {expected_code!r}{f' for {label}' if label else ''}, got {exc.code!r}"
            )
            return exc
        raise AssertionError(
            f"expected {expected_code!r}{f' for {label}' if label else ''}, got no error"
        )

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
        q_res = run_with_qt_loop(app, lambda: client.query({"class_name": "QPushButton"}, limit=1))
        assert len(q_res["matches"]) == 1, q_res
        assert q_res["count"] >= 2, q_res
        assert q_res["truncated"] is True, q_res

        # 3. process_events(rounds=2, delay_ms=30) runs 10ms QTimer and returns delay_ms == 30.
        timer_fired: list[bool] = []
        QTimer.singleShot(10, lambda: timer_fired.append(True))
        pe_res = run_with_qt_loop(app, lambda: client.process_events(rounds=2, delay_ms=30))
        assert pe_res["delay_ms"] == 30, pe_res
        assert timer_fired == [True], "expected 10ms timer to fire during process_events"

        # 4. within + properties locators.
        card_b_loc = {"ui_id": "rom3d.surface_btn", "within": {"ui_id": "card.b"}}
        card_b_btn = run_with_qt_loop(app, lambda: client.get_widget_info(card_b_loc))
        assert card_b_btn["object_name"] == "btn_b", card_b_btn
        toast_loc = {
            "ui_id": "toast.action",
            "within": {"ui_id": "toast.item", "properties": {"toast_key": "k2"}},
        }
        toast_k2_btn = run_with_qt_loop(app, lambda: client.get_widget_info(toast_loc))
        assert toast_k2_btn["object_name"] == "toast_act_2", toast_k2_btn

        # 5. resolve_widget with strict=True and index=None raises AMBIGUOUS; index=0 succeeds.
        _expect_err(
            ServerBridgeError,
            "AMBIGUOUS",
            lambda: resolve_widget(
                win, {"class_name": "QPushButton", "strict": True, "index": None}
            ),
        )
        resolved_first = resolve_widget(
            win, {"class_name": "QPushButton", "strict": True, "index": 0}
        )
        assert isinstance(resolved_first, QPushButton)

        # 6. async_dispatch=True surfaces NOT_FOUND and NOT_READY synchronously.
        _expect_err(
            ClientBridgeError,
            "NOT_FOUND",
            lambda: run_with_qt_loop(
                app, lambda: client.click({"ui_id": "does.not.exist"}, async_dispatch=True)
            ),
        )
        _expect_err(
            ClientBridgeError,
            "NOT_READY",
            lambda: run_with_qt_loop(
                app, lambda: client.trigger_action(ui_id="act.disabled", async_dispatch=True)
            ),
        )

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
        tabs_info = run_with_qt_loop(app, lambda: client.get_widget_info({"ui_id": "test.tabs"}))
        assert tabs_info["current_index"] == 0, tabs_info
        assert tabs_info["current_text"] == "Installed", tabs_info
        assert tabs_info["count"] == 2, tabs_info

        run_with_qt_loop(app, lambda: client.click_tab({"ui_id": "test.tabs"}, text="Catalog"))
        tabs_after = run_with_qt_loop(app, lambda: client.get_widget_info({"ui_id": "test.tabs"}))
        assert tabs_after["current_index"] == 1, tabs_after
        assert tabs_after["current_text"] == "Catalog", tabs_after

        table_info = run_with_qt_loop(app, lambda: client.get_widget_info({"ui_id": "test.table"}))
        assert table_info["current_index"] == 1, table_info
        assert table_info["count"] == 2, table_info

        # 12. QFileDialog set_file validation and accept checks across modes.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp_dir = Path(tmp_name)
            existing_file = tmp_dir / "existing.dbc"
            existing_file.write_text('VERSION ""\n', encoding="utf-8")
            sub_dir = tmp_dir / "sub_dir"
            sub_dir.mkdir()

            def _set_file(dlg_id: str, path: Path) -> dict[str, object]:
                return run_with_qt_loop(
                    app,
                    lambda: client.dialog_action(
                        "set_file", file_path=path, accept=True, locator={"ui_id": dlg_id}
                    ),
                )

            def _dlg_case(dlg_id, mode, accept_mode, dirs_only, bad_cases, ok_path):
                dlg = QFileDialog(win)
                dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
                dlg.setFileMode(mode)
                if accept_mode is not None:
                    dlg.setAcceptMode(accept_mode)
                if dirs_only:
                    dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
                dlg.setProperty("ui_id", dlg_id)
                dlg.open()
                app.processEvents()
                try:
                    for bad_path, code in bad_cases:
                        _expect_err(
                            ClientBridgeError,
                            code,
                            lambda p=bad_path: _set_file(dlg_id, p),
                            str(bad_path),
                        )
                    res = _set_file(dlg_id, ok_path)
                    assert res["accepted"] is True, res
                    assert Path(res["file_path"]).resolve() == ok_path.resolve()
                    if mode == QFileDialog.FileMode.ExistingFile:
                        assert dlg.result() == QDialog.DialogCode.Accepted
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    app.processEvents()

            _dlg_case(
                "test.file_dlg.existing",
                QFileDialog.FileMode.ExistingFile,
                None,
                False,
                [(tmp_dir / "missing.dbc", "NOT_FOUND")],
                existing_file,
            )
            _dlg_case(
                "test.file_dlg.save",
                QFileDialog.FileMode.AnyFile,
                QFileDialog.AcceptMode.AcceptSave,
                False,
                [(tmp_dir / "no_such_dir" / "out.bin", "NOT_FOUND")],
                sub_dir / "out.bin",
            )
            _dlg_case(
                "test.file_dlg.dir",
                QFileDialog.FileMode.Directory,
                None,
                True,
                [(existing_file, "BAD_REQUEST"), (tmp_dir / "no_such_dir", "NOT_FOUND")],
                sub_dir,
            )

        # 12b. widget_info tooltip + select_list_item(right_click=True) on QTreeWidget.
        le_info = run_with_qt_loop(app, lambda: client.get_widget_info({"ui_id": "test.line_edit"}))
        assert le_info["tooltip"] == "Full tooltip text", le_info
        btn_info = run_with_qt_loop(app, lambda: client.get_widget_info({"object_name": "btn_a"}))
        assert btn_info["tooltip"] == "", btn_info
        ctx_points: list[QPoint] = []
        tloc = {"ui_id": "test.tree"}
        tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree.customContextMenuRequested.connect(lambda pt: ctx_points.append(pt))
        run_with_qt_loop(
            app, lambda: client.select_list_item(tloc, text="Item A", right_click=True)
        )
        assert len(ctx_points) == 1, ctx_points
        rc_async = run_with_qt_loop(
            app,
            lambda: client.select_list_item(
                tloc, text="Item A", right_click=True, async_dispatch=True
            ),
        )
        assert rc_async["dispatched"] is True, rc_async
        dl_ctx = time.monotonic() + 2.0
        while len(ctx_points) < 2 and time.monotonic() < dl_ctx:
            app.processEvents()
            time.sleep(0.005)
        assert len(ctx_points) == 2, ctx_points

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
            _expect_err(
                ClientBridgeError,
                "BAD_REQUEST",
                lambda p=bad_params: run_with_qt_loop(
                    app, lambda p=p: client.call("set_window_size", p)
                ),
                str(bad_params),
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

        # 13c. Scroll, wheel, text selection, activate_link, and widget_info scroll fields.
        def _rpc(fn):
            return run_with_qt_loop(app, fn)

        scroll_win = QWidget()
        s_lay = QVBoxLayout(scroll_win)
        notes = QTextBrowser(scroll_win)
        notes.setProperty("ui_id", "test.notes")
        notes.setOpenLinks(False)
        notes.setOpenExternalLinks(False)
        notes.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)
        notes.setFixedSize(180, 70)
        wide = "".join(f"<p>Note line {i} extra wide text pad.</p>" for i in range(25))
        notes.setHtml(
            "<p>Intro line with extra horizontal padding text for scroll testing.</p>"
            '<p><a href="note-task:0">Task 0</a> <a href="rom:?id=FuelMap"><b>Fuel</b> Map</a> '
            f'<a href="replay:?t=12.5">Jump 12.5</a></p>{wide}'
        )
        plain = QPlainTextEdit("alpha\nbeta\ngamma", scroll_win)
        plain.setProperty("ui_id", "test.plain")
        wrap_frame = QFrame(scroll_win)
        wrap_frame.setProperty("ui_id", "test.scroll_wrap")
        inner_scroll = QScrollArea(wrap_frame)
        inner_scroll.setFixedSize(160, 60)
        inner_body = QWidget()
        inner_body.setFixedSize(320, 400)
        inner_scroll.setWidget(inner_body)
        QVBoxLayout(wrap_frame).addWidget(inner_scroll)
        vbar_only = QScrollBar(Qt.Orientation.Vertical, scroll_win)
        vbar_only.setProperty("ui_id", "test.vbar_only")
        vbar_only.setRange(0, 100)
        wheel_seen: list[tuple[int, int, int]] = []

        class _WheelProbe(QWidget):
            def wheelEvent(self, ev) -> None:
                ad = ev.angleDelta()
                wheel_seen.append((ad.x(), ad.y(), int(ev.modifiers().value)))
                ev.accept()

        wheel_probe = _WheelProbe(scroll_win)
        wheel_probe.setProperty("ui_id", "test.wheel_probe")
        wheel_probe.setFixedSize(80, 40)
        for w in (notes, plain, wrap_frame, vbar_only, wheel_probe):
            s_lay.addWidget(w)
        clicked_links: list[str] = []
        notes.anchorClicked.connect(lambda url: clicked_links.append(url.toString()))
        scroll_win.show()
        app.processEvents()
        try:
            ui = {"ui_id": "test.notes"}
            assert "vertical_scroll" not in _rpc(
                lambda: client.get_widget_info({"object_name": "btn_a"})
            )
            ni = _rpc(lambda: client.get_widget_info(ui))
            s_keys = (
                "vertical_scroll",
                "vertical_scroll_max",
                "horizontal_scroll",
                "horizontal_scroll_max",
            )
            assert all(isinstance(ni.get(k), int) for k in s_keys), ni
            assert ni["vertical_scroll_max"] > 0 and ni["horizontal_scroll_max"] > 0

            sc_bot = _rpc(lambda: client.scroll_widget(ui, to_bottom=True))
            assert sc_bot["vertical"] == sc_bot["vertical_max"] > 0
            assert sc_bot["vertical_page_step"] > 0
            sc_pos = _rpc(lambda: client.scroll_widget(ui, vertical=25, horizontal=15))
            assert (sc_pos["vertical"], sc_pos["horizontal"]) == (25, 15), sc_pos
            assert _rpc(lambda: client.scroll_widget(ui, to_top=True))["vertical"] == 0
            sc_w = _rpc(
                lambda: client.scroll_widget(
                    {"ui_id": "test.scroll_wrap"}, vertical=40, horizontal=20
                )
            )
            assert (sc_w["vertical"], sc_w["horizontal"]) == (40, 20), sc_w
            sc_b = _rpc(lambda: client.scroll_widget({"ui_id": "test.vbar_only"}, vertical=33))
            assert sc_b["vertical"] == 33 and sc_b["horizontal_max"] == 0, sc_b
            for bad_sc in (
                {"locator": {"object_name": "btn_a"}},
                {"locator": ui, "to_bottom": True, "to_top": True},
                {"locator": ui, "vertical": 10, "to_bottom": True},
                {"locator": ui, "vertical": True},
                {"locator": {"ui_id": "test.vbar_only"}, "horizontal": 5},
            ):
                _expect_err(
                    ClientBridgeError,
                    "BAD_REQUEST",
                    lambda p=bad_sc: _rpc(lambda p=p: client.call("scroll_widget", p)),
                    str(bad_sc),
                )

            wh_n = _rpc(lambda: client.wheel(ui, angle_delta_y=-240))
            assert wh_n["accepted"] is True and wh_n["scroll"]["vertical"] > 0, wh_n
            wh_p = _rpc(
                lambda: client.wheel(
                    {"ui_id": "test.wheel_probe"},
                    angle_delta_y=-120,
                    angle_delta_x=60,
                    x=10,
                    y=10,
                    modifiers=("Shift",),
                    use_viewport=False,
                )
            )
            assert wh_p["accepted"] is True and wh_p["target_class"] == "_WheelProbe", wh_p
            assert wheel_seen == [(60, -120, int(Qt.KeyboardModifier.ShiftModifier.value))]
            _expect_err(
                ClientBridgeError,
                "BAD_REQUEST",
                lambda: _rpc(lambda: client.wheel(ui, modifiers=("Bogus",))),
            )

            assert _rpc(lambda: client.set_text_selection(ui, 0, 5)) == {
                "selected_text": "Intro",
                "start": 0,
                "end": 5,
                "cursor_position": 5,
            }
            got_n = _rpc(lambda: client.get_text_selection(ui))
            assert got_n["has_selection"] is True and got_n["selected_text"] == "Intro"
            pl, le = {"ui_id": "test.plain"}, {"ui_id": "test.line_edit"}
            assert _rpc(lambda: client.set_text_selection(pl, 0, 10))["selected_text"] == (
                "alpha\nbeta"
            )
            sel_bk = _rpc(lambda: client.set_text_selection(pl, 10, 6))
            assert sel_bk["selected_text"] == "beta" and sel_bk["cursor_position"] == 6
            assert _rpc(lambda: client.set_text_selection(le, 0, 5))["selected_text"] == "focus"
            _rpc(lambda: client.set_text_selection(le, 3, 3))
            assert _rpc(lambda: client.get_text_selection(le)) == {
                "selected_text": "",
                "start": 3,
                "end": 3,
                "cursor_position": 3,
                "has_selection": False,
            }
            for bad_sel in (
                {"locator": {"object_name": "btn_a"}, "start": 0, "end": 1},
                {"locator": le, "start": -1, "end": 2},
                {"locator": le, "start": 0, "end": 999},
                {"locator": pl, "start": 0, "end": 999},
            ):
                _expect_err(
                    ClientBridgeError,
                    "BAD_REQUEST",
                    lambda p=bad_sel: _rpc(lambda p=p: client.call("set_text_selection", p)),
                    str(bad_sel),
                )

            ln1 = _rpc(lambda: client.activate_link(ui, text_contains="Fuel Map"))
            assert ln1 == {"activated": True, "href": "rom:?id=FuelMap", "text": "Fuel Map"}
            assert _rpc(lambda: client.activate_link(ui, href="note-task:0"))["href"] == (
                "note-task:0"
            )
            ln3 = _rpc(lambda: client.activate_link(ui, href="replay:?t=12.5", async_dispatch=True))
            assert ln3["dispatched"] is True and ln3["href"] == "replay:?t=12.5"
            _rpc(lambda: client.process_events(rounds=2))
            ln4 = _rpc(lambda: client.activate_link(ui, href="custom://x", require_present=False))
            assert ln4["href"] == "custom://x"
            assert clicked_links == ["rom:?id=FuelMap", "note-task:0", "replay:?t=12.5", "custom://x"]
            nf = _expect_err(
                ClientBridgeError,
                "NOT_FOUND",
                lambda: _rpc(lambda: client.activate_link(ui, href="missing://x")),
            )
            assert len(nf.details.get("available_links", [])) == 3, nf.details
            _expect_err(
                ClientBridgeError,
                "BAD_REQUEST",
                lambda: _rpc(lambda: client.activate_link({"object_name": "btn_a"}, href="x://y")),
            )
            _expect_err(
                ClientBridgeError,
                "BAD_REQUEST",
                lambda: _rpc(lambda: client.call("activate_link", {"locator": ui})),
            )
        finally:
            scroll_win.close()
            scroll_win.deleteLater()
            app.processEvents()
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
    def _run_close_case(*, with_shutdown: bool, force: bool) -> None:
        cw = ClosingWindow(with_shutdown=with_shutdown)
        cw.resize(200, 120)
        cw.show()
        app.processEvents()
        cc = BridgeServerController(cw)
        cw.ctrl = cc
        cc.start()
        try:
            cl = BridgeClient("127.0.0.1", cc.port, cc.token, timeout=5.0)
            res = run_with_qt_loop(app, lambda: cl.close_window(force=force))
            assert res.get("closed") is True, res
            dl = time.monotonic() + 1.0
            while time.monotonic() < dl and not (cw.closed_flag and cc.stopped):
                app.processEvents()
                QApplication.sendPostedEvents(None, 0)
                time.sleep(0.005)
            assert cw.closed_flag is True and cc.stopped is True
            if with_shutdown:
                assert cw.closed is True
        finally:
            cc.stop()

    _run_close_case(with_shutdown=False, force=False)
    _run_close_case(with_shutdown=True, force=True)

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

        def override_services(self, *, dialogs=None, plugin_catalog=None, updates=None):
            layer = {
                k: v
                for k, v in (
                    ("dialogs", dialogs),
                    ("plugin_catalog", plugin_catalog),
                    ("updates", updates),
                )
                if v is not None
            }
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
                self._service_layers = [(i, d) for i, d in self._service_layers if i != layer_id]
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

        def override_services(self, *, dialogs=None, plugin_catalog=None, updates=None):
            kwargs = {
                k: v
                for k, v in (
                    ("dialogs", dialogs),
                    ("plugin_catalog", plugin_catalog),
                    ("updates", updates),
                )
                if v is not None
            }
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
        aa_no_native = Qt.ApplicationAttribute.AA_DontUseNativeDialogs

        def _assert_no_native(expected: bool) -> None:
            assert QCoreApplication.testAttribute(aa_no_native) is expected

        def _assert_mock_dialogs(w: QMainWindow) -> None:
            assert isinstance(w.services.dialogs, DialogService) and not w.services.dialogs.native

        # 15a. ctx.override_services + ctx.register_shutdown_listener path.
        lw = _LayeredServiceWindow()
        for prop_name in ("services", "base_services"):
            try:
                setattr(lw, prop_name, lw.base_services)
            except AttributeError:
                pass
            else:
                raise AssertionError(f"Expected {prop_name} to be a read-only property")
        lw_init, lc, plugin = lw.services, _PluginCtx(lw), E2EBridgePlugin()
        plugin.register_ui(lc)
        _assert_no_native(True)
        assert lw.configure_calls == 0
        assert len(lc.override_calls) == 1 and set(lc.override_calls[0]) == {"dialogs"}
        assert len(lw.override_calls) == 1 and set(lw.override_calls[0]) == {"dialogs"}
        assert len(lc.shutdown_registrations) == 1 and len(lw.shutdown_listeners) == 1
        _assert_mock_dialogs(lw)
        assert lw.services.plugin_catalog is lw_init.plugin_catalog
        assert lw.services.updates is lw_init.updates and lw.base_services is lw_init

        plugin.register_ui(lc)
        _assert_no_native(True)
        assert lw.configure_calls == 0 and lw.undo_calls == 1
        assert len(lc.override_calls) == 2 and len(lw.override_calls) == 2
        assert len(lc.shutdown_registrations) == 2 and len(lw.shutdown_listeners) == 1
        _assert_mock_dialogs(lw)

        undo_sib = lw.override_services(plugin_catalog=sibling_catalog, updates=sibling_updates)
        lw_cleanup = lc.cleanups[-1]
        lw_cleanup()
        _assert_no_native(False)
        assert lw.configure_calls == 0 and lw.undo_calls == 2 and not lw.shutdown_listeners
        assert lw.services.dialogs is lw_init.dialogs and lw.services.dialogs.native
        assert lw.services.plugin_catalog is sibling_catalog
        assert lw.services.updates is sibling_updates

        lw_cleanup()
        lc.rollback()
        assert lw.undo_calls == 2 and lw.configure_calls == 0 and not lw.shutdown_listeners
        undo_sib()
        assert lw.services.plugin_catalog is lw_init.plugin_catalog
        assert lw.services.updates is lw_init.updates

        plugin.register_ui(lc)
        _assert_no_native(True)
        assert len(lw.shutdown_listeners) == 1
        svc_before, undo_before = lw.services, lw.undo_calls
        lw.closed = True
        lc.rollback()
        _assert_no_native(False)
        assert lw.undo_calls == undo_before and lw.services is svc_before
        assert not lw.shutdown_listeners

        # 15b. Fallback path when ctx lacks override_services and register_shutdown_listener.
        fw = _LayeredServiceWindow()
        fw_init, fw_ctx, fw_plugin = fw.services, _FallbackPluginCtx(fw), E2EBridgePlugin()
        fw_plugin.register_ui(fw_ctx)
        _assert_no_native(True)
        assert fw.configure_calls == 0 and len(fw.override_calls) == 1
        assert len(fw.shutdown_listeners) == 1 and len(fw_ctx.cleanups) == 1
        _assert_mock_dialogs(fw)
        fw_plugin.register_ui(fw_ctx)
        assert fw.undo_calls == 1 and len(fw.override_calls) == 2
        assert len(fw.shutdown_listeners) == 1 and len(fw_ctx.cleanups) == 2
        fw_ctx.cleanups[-1]()
        _assert_no_native(False)
        assert fw.undo_calls == 2 and not fw.shutdown_listeners
        assert fw.services.dialogs is fw_init.dialogs and fw.services.dialogs.native

        # 15c. Legacy configure_services window fallback path.
        lg = _LegacyServiceWindow()
        lg_init, lg_ctx, lg_plugin = lg.services, _FallbackPluginCtx(lg), E2EBridgePlugin()
        lg_plugin.register_ui(lg_ctx)
        _assert_no_native(True)
        _assert_mock_dialogs(lg)
        assert len(lg_ctx.cleanups) == 1
        lg.configure_services(
            lg.services.with_overrides(plugin_catalog=sibling_catalog, updates=sibling_updates)
        )
        lg_cleanup = lg_ctx.cleanups[-1]
        lg_cleanup()
        _assert_no_native(False)
        assert lg.services.dialogs is lg_init.dialogs and lg.services.dialogs.native
        assert lg.services.plugin_catalog is sibling_catalog
        assert lg.services.updates is sibling_updates
        lg_calls = lg.configure_calls
        lg_cleanup()
        assert lg.configure_calls == lg_calls
        lg_plugin.register_ui(lg_ctx)
        _assert_no_native(True)
        lg_calls_closed = lg.configure_calls
        lg.closed = True
        lg_ctx.cleanups[-1]()
        _assert_no_native(False)
        assert lg.configure_calls == lg_calls_closed

        lg2 = _LegacyServiceWindow()
        ov_ctx = _OverrideOnlyCtx(lg2)
        E2EBridgePlugin().register_ui(ov_ctx)
        assert ov_ctx.override_calls == 0 and lg2.configure_calls == 1
        _assert_mock_dialogs(lg2)
        ov_ctx.cleanups[-1]()
        _assert_no_native(False)
        assert lg2.configure_calls == 2 and lg2.services.dialogs.native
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

    _expect_err(
        ServerBridgeError,
        "BAD_REQUEST",
        lambda: dispatch_action(
            "attach_external_sensor",
            fake_win,
            {"interface": "udp_json", "channel": "udp://127.0.0.1:0", "sensor_id": "   "},
        ),
    )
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
        _expect_err(
            ServerBridgeError,
            "NOT_READY",
            lambda m=method_name, p=method_params: dispatch_action(m, empty_win, p),
            method_name,
        )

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
        _expect_err(
            ServerBridgeError,
            "BAD_REQUEST",
            lambda p=bad_params: dispatch_action("invoke_plugin_mcp_tool", plugin_win, p),
            str(bad_params),
        )

    _expect_err(
        ServerBridgeError,
        "NOT_FOUND",
        lambda: dispatch_action(
            "invoke_plugin_mcp_tool", plugin_win, {"server_name": "missing", "tool_name": "a_tool"}
        ),
    )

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
