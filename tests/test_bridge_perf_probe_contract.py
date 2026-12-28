"""Runtime contract tests for bridge perf probe RPCs and opt-in ECU pack CAN decoder."""

from __future__ import annotations

import ast
import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

_PERF_CLIENT_PATH = REPO_ROOT / "harness" / "perf_client.py"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_DIR = _LAB_PLUGINS_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"


def test_bridge_perf_probe_runtime_contract_offscreen(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    # Static check: no resource or QtTest imports anywhere in bridge plugin.
    for py_file in sorted(plugin_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "resource", f"Unix-only import resource in {py_file}"
                    assert not alias.name.startswith("PySide6.QtTest"), f"QtTest in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert node.module != "resource", f"Unix-only import resource in {py_file}"
                assert not node.module.startswith("PySide6.QtTest"), f"QtTest in {py_file}"

    script = r"""import ast
import json
import os
import sys
import threading
import time
from array import array
from pathlib import Path
from types import SimpleNamespace

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QRect
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLineEdit,
    QMainWindow,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from harness.bridge_client import BridgeClient, BridgeError as ClientBridgeError
from harness.perf_client import PerfClient
from nulz_e2e_bridge._actions_perf import _WindowPerfProbe
from nulz_e2e_bridge.actions import ACTIONS
from nulz_e2e_bridge.rpc_server import BridgeServerController


def collect_perf_client_methods(path: Path) -> set[str]:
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


class _FakeBubble(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = "initial"
        self.browser = QWidget(self)
        self.browser.setObjectName("AgentMarkdownView")
        self._segment_widgets: list[QWidget] = [QWidget(self)]
        self._wide_table_widgets: list[QWidget] = list(self._segment_widgets)


class _FakeChatDock(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._is_busy = True
        self._active_text_bubble = _FakeBubble(self)
        self._active_turn_widgets = [self._active_text_bubble]
        self._active_work_group = None


class _FakeTreeDock(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.search_input = QLineEdit(self)
        self.tree = QTreeWidget(self)
        self._table_items: dict[str, QTreeWidgetItem] = {}
        self.group_item: QTreeWidgetItem | None = None
        self.rebuild()

    def rebuild(self) -> None:
        self.tree.clear()
        self._table_items.clear()
        group = QTreeWidgetItem(["Category"])
        self.tree.addTopLevelItem(group)
        self.group_item = group
        for idx in range(5):
            item = QTreeWidgetItem([f"Table {idx}"])
            group.addChild(item)
            self._table_items[f"t{idx}"] = item


class _FakeChannelDock(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.search_input = QLineEdit(self)
        self.tree = QTreeWidget(self)
        self._channel_items: dict[str, tuple[QTreeWidgetItem, object]] = {}
        self.group_item = QTreeWidgetItem(["Engine"])
        self.tree.addTopLevelItem(self.group_item)
        for idx in range(3):
            item = QTreeWidgetItem([f"ch_{idx}"])
            self.group_item.addChild(item)
            self._channel_items[f"ch_{idx}"] = (item, object())


class RomParamsWidgetCard(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.search_input = QLineEdit(self)
        self._row_frames: dict[str, QFrame] = {}
        self.rebuild()

    def rebuild(self) -> None:
        for old in self._row_frames.values():
            old.deleteLater()
        self._row_frames = {f"p{i}": QFrame(self) for i in range(4)}


class _FakeGridCanvas(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._viewport_rect: QRect | None = QRect(0, 0, 500, 300)

    def visible_viewport_rect(self) -> QRect | None:
        return self._viewport_rect


class TimePlotWidgetCard(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = SimpleNamespace(id="plot-1", options={})
        self.is_collapsed = False
        self._pending: float | None = None
        self._cached_window = SimpleNamespace(times=array("d", [0.0, 34.2]))
        self._canvas = SimpleNamespace(
            _panes=(("engine_rpm",), ("afr",)),
            _traces_pixmap=object(),
            _traces_t_end=34.2,
            _now_mono=12.5,
        )

    def pending_refresh_deadline(self) -> float | None:
        return self._pending


class NumberWidgetCard(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = SimpleNamespace(id="num-1", options={"face": "history"})
        self.is_collapsed = False
        self._cached_series = SimpleNamespace(values=array("d", [float(i) for i in range(24)]))
        self._last_spark_at = 12.0
        self._last_refresh_bucket = 400
        self._pending: float | None = 12.5

    def pending_refresh_deadline(self) -> float | None:
        return self._pending


class ScaleWidgetCard(QWidget):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        wid: str = "scale-1",
        collapsed: bool = False,
        pending: float | None = None,
    ) -> None:
        super().__init__(parent)
        self.spec = SimpleNamespace(id=wid, options={"face": "scale"})
        self.is_collapsed = collapsed
        self._last_refresh_bucket = 100
        self._pending = pending

    def pending_refresh_deadline(self) -> float | None:
        return self._pending


class ChannelTableWidgetCard(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = SimpleNamespace(id="table-1", options={})
        self.is_collapsed = False
        self._last_refresh_bucket = 75
        self._last_refresh_at = 15.2
        self._pending: float | None = None

    def pending_refresh_deadline(self) -> float | None:
        return self._pending


def main() -> None:
    perf_client_path = Path(sys.argv[1])
    client_methods = collect_perf_client_methods(perf_client_path)
    missing = sorted(client_methods - set(ACTIONS))
    assert missing == [], f"Missing perf ACTIONS: {missing}"
    assert len(client_methods) == 4

    app = QApplication.instance() or QApplication([])
    win = QMainWindow()
    central = QWidget(win)
    lay = QVBoxLayout(central)
    win.setCentralWidget(central)

    chat_dock = _FakeChatDock(central)
    tree_dock = _FakeTreeDock(central)
    channel_dock = _FakeChannelDock(central)
    params_card = RomParamsWidgetCard(central)
    grid_canvas = _FakeGridCanvas(central)
    time_plot_card = TimePlotWidgetCard(grid_canvas)
    time_plot_card.setGeometry(0, 0, 200, 100)
    number_card = NumberWidgetCard(grid_canvas)
    number_card.setGeometry(0, 100, 200, 100)
    scale_card = ScaleWidgetCard(grid_canvas, wid="scale-1")
    scale_card.setGeometry(200, 0, 200, 100)
    collapsed_scale = ScaleWidgetCard(
        grid_canvas, wid="scale-collapsed", collapsed=True, pending=12.5
    )
    collapsed_scale.setGeometry(0, 200, 200, 80)
    offscreen_scale = ScaleWidgetCard(
        grid_canvas, wid="scale-offscreen", collapsed=False, pending=12.5
    )
    offscreen_scale.setGeometry(0, 600, 200, 80)
    table_card = ChannelTableWidgetCard(grid_canvas)
    table_card.setGeometry(200, 100, 200, 100)
    lay.addWidget(chat_dock)
    lay.addWidget(tree_dock)
    lay.addWidget(channel_dock)
    lay.addWidget(params_card)
    lay.addWidget(grid_canvas)

    snapshot_listeners: list[object] = []
    fake_stats = SimpleNamespace(
        pending_frames=0,
        pending_reliable=0,
        frame_limit_drops=0,
        sealed_frame_drops=0,
        last_sequence=10,
        port_frame_limit_drops=0,
    )
    win.controller = SimpleNamespace(
        source_state="connected",
        source_drops=0,
        stale_discards=0,
        data_epoch=1,
        active_source_port=object(),
        _snapshot_listeners=snapshot_listeners,
        add_snapshot_listener=lambda _fn: (_ for _ in ()).throw(
            AssertionError("Bridge perf probe must never call add_snapshot_listener")
        ),
        inbox=SimpleNamespace(try_stats=lambda _p=None: fake_stats),
        history=SimpleNamespace(
            version=5,
            earliest_time=0.0,
            latest_time=10.0,
            window_seconds=30.0,
            _times=array("d", [0.0, 10.0]),
        ),
        clock=SimpleNamespace(monotonic=lambda: time.monotonic()),
        model=SimpleNamespace(
            stats=lambda _now: SimpleNamespace(
                snapshot_hz=100.0,
                telemetry_frame_hz=1500.0,
                completed_groups=20,
                error_frames=0,
                malformed_frames=0,
                schema_mismatches=0,
                last_snapshot_age=0.005,
            )
        ),
        recorder=None,
        record_status="MLG: idle",
        raw_record_status="TRC: off",
        _last_recording_elapsed=0.0,
        _mlg_bindings=(),
    )
    win.agent_plugin = SimpleNamespace(chat_dock=chat_dock)
    win.rom_plugin = SimpleNamespace(tree_dock=tree_dock)
    win.channel_dock = channel_dock
    win.resize(640, 480)
    win.show()
    app.processEvents()

    ctrl = BridgeServerController(win)
    ctrl.start()
    try:
        bc = BridgeClient("127.0.0.1", ctrl.port, ctrl.token, timeout=5.0)
        perf = PerfClient(bc)

        # 1. Reuse-in-place test: keep same segment widget while text grows + inject a 75 ms stall.
        start_res = run_with_qt_loop(
            app, lambda: perf.probe_start(interval_ms=15, track_chat_widgets=True)
        )
        assert start_res["started"] is True
        for step in range(8):
            chat_dock._active_text_bubble._text += f" chunk-{step}"
            app.processEvents()
            time.sleep(0.025)
        time.sleep(0.075)  # Simulated GUI stall -> event-loop lag should reflect >= 40 ms
        reuse_res = run_with_qt_loop(app, perf.probe_stop)
        assert reuse_res.lag.count >= 3
        assert reuse_res.lag.max >= 35.0, f"Expected stall captured in lag.max: {reuse_res.lag}"
        assert reuse_res.chat_widgets is not None
        assert reuse_res.chat_widgets["ticks_with_segments"] >= 2
        assert reuse_res.chat_widgets["stable_growing_ticks"] >= 1
        assert reuse_res.chat_widgets["segment_widget_replacements"] == 0
        assert reuse_res.chat_widgets["reused_in_place"] is True
        assert snapshot_listeners == []

        # 1b. Direct tail-freeze capture without any intermediate processEvents().
        direct_probe = _WindowPerfProbe(win, interval_ms=15, track_chat_widgets=False)
        time.sleep(0.075)
        direct_probe.stop()
        tail_payload = direct_probe.build_result(win)
        assert tail_payload["event_loop_lag_ms"]["count"] >= 1
        assert tail_payload["event_loop_lag_ms"]["max"] >= 40.0, tail_payload["event_loop_lag_ms"]
        assert tail_payload["event_loop_lag_ms"]["max_gap_ms"] >= 60.0

        # 1c. Static (non-growing) segments must not report reused_in_place=True.
        run_with_qt_loop(app, lambda: perf.probe_start(interval_ms=15, track_chat_widgets=True))
        for _ in range(4):
            app.processEvents()
            time.sleep(0.025)
        static_res = run_with_qt_loop(app, perf.probe_stop)
        assert static_res.chat_widgets is not None
        assert static_res.chat_widgets["ticks_with_segments"] >= 2
        assert static_res.chat_widgets["stable_growing_ticks"] == 0
        assert static_res.chat_widgets["reused_in_place"] is False

        # 2. Replacement detection test: replace segment widget mid-probe.
        run_with_qt_loop(app, lambda: perf.probe_start(interval_ms=15, track_chat_widgets=True))
        for step in range(6):
            old = chat_dock._active_text_bubble._segment_widgets[0]
            new_seg = QWidget(chat_dock._active_text_bubble)
            chat_dock._active_text_bubble._segment_widgets = [new_seg]
            chat_dock._active_text_bubble._wide_table_widgets = [new_seg]
            old.deleteLater()
            app.processEvents()
            time.sleep(0.025)
        repl_res = run_with_qt_loop(app, perf.probe_stop)
        assert repl_res.chat_widgets is not None
        assert repl_res.chat_widgets["segment_widget_replacements"] >= 1
        assert repl_res.chat_widgets["reused_in_place"] is False

        # 3. Double stop raises NOT_READY.
        try:
            run_with_qt_loop(app, perf.probe_stop)
        except ClientBridgeError as exc:
            assert exc.code == "NOT_READY", exc.code
        else:
            raise AssertionError("Expected NOT_READY when stopping inactive probe")

        # 4. Widget snapshot captures rom_tree, channel_catalog, rom_params visibility & rebuilds.
        ws1 = run_with_qt_loop(app, lambda: perf.widget_snapshot(target="all"))
        assert ws1["rom_tree"]["table_item_count"] == 5
        assert ws1["rom_tree"]["visible_count"] == 5
        assert ws1["channel_catalog"]["channel_item_count"] == 3
        assert ws1["channel_catalog"]["visible_count"] == 3
        assert ws1["rom_params"]["card_count"] == 1
        assert ws1["rom_params"]["cards"][0]["row_frame_count"] == 4
        assert ws1["rom_params"]["cards"][0]["visible_count"] == 4
        tw = ws1["telemetry_widgets"]
        assert tw["available"] is True
        assert tw["time_plot_count"] == 1
        assert tw["time_plots"][0]["traces_pixmap_ready"] is True
        assert tw["time_plots"][0]["traces_t_end"] == 34.2
        assert tw["time_plots"][0]["window_uses_array"] is True
        assert tw["time_plots"][0]["canvas_now_mono"] == 12.5
        assert "last_refresh_at" not in tw["time_plots"][0]
        assert tw["sparkline_count"] == 1
        assert tw["sparklines"][0]["sparkline_points"] == 24
        assert "sparkline_uses_array" not in tw["sparklines"][0]
        assert tw["scale_count"] == 3
        scales_by_id = {item["id"]: item for item in tw["scales"]}
        assert scales_by_id["scale-1"]["in_viewport"] is True
        assert scales_by_id["scale-1"]["collapsed"] is False
        assert scales_by_id["scale-1"]["last_refresh_bucket"] == 100
        assert scales_by_id["scale-collapsed"]["collapsed"] is True
        assert scales_by_id["scale-offscreen"]["in_viewport"] is False
        assert tw["channel_table_count"] == 1
        assert tw["channel_tables"][0]["last_refresh_bucket"] == 75
        assert tw["channel_tables"][0]["last_refresh_at"] == 15.2
        assert tw["pending_deadline_cards"] == 1
        number_card._pending = None
        tw_only = run_with_qt_loop(
            app, lambda: perf.widget_snapshot(target="telemetry_widgets")
        )["telemetry_widgets"]
        assert tw_only["pending_deadline_cards"] == 0

        # In-place hiding updates visible_count while keeping item/widget signatures stable.
        tree_dock._table_items["t0"].setHidden(True)
        tree_dock._table_items["t1"].setHidden(True)
        channel_dock.group_item.setHidden(True)
        params_card._row_frames["p0"].hide()
        params_card._row_frames["p1"].hide()
        ws_hidden = run_with_qt_loop(app, lambda: perf.widget_snapshot(target="all"))
        assert ws_hidden["rom_tree"]["visible_count"] == 3
        assert ws_hidden["rom_tree"]["signature"] == ws1["rom_tree"]["signature"]
        assert ws_hidden["channel_catalog"]["visible_count"] == 0
        assert ws_hidden["rom_params"]["cards"][0]["visible_count"] == 2
        assert (
            ws_hidden["rom_params"]["cards"][0]["signature"]
            == ws1["rom_params"]["cards"][0]["signature"]
        )

        tree_dock.rebuild()
        params_card.rebuild()
        ws2 = run_with_qt_loop(app, lambda: perf.widget_snapshot(target="all"))
        assert (
            ws2["rom_params"]["cards"][0]["signature"]
            != ws1["rom_params"]["cards"][0]["signature"]
        )
        assert ws2["rom_tree"]["signature"] != ws1["rom_tree"]["signature"]
    finally:
        ctrl.stop()

    print(json.dumps({"ok": True, "perf_methods": sorted(client_methods)}))


if __name__ == "__main__":
    main()
"""

    env = dict(os.environ)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(plugin_root), str(studio_dir), *parts])
    env["QT_QPA_PLATFORM"] = "offscreen"

    script_path = tmp_path / "run_bridge_perf_contract.py"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [str(studio_python), str(script_path), str(_PERF_CLIENT_PATH)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Bridge perf probe contract failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    data = json.loads(lines[-1])
    assert data["ok"] is True


def test_ecu_pack_opt_in_can_decoder_contract(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    can_decoder_src = _ECU_PACK_DIR / "nulz_e2e_ecu_pack" / "_can_decoder.py"
    decoder_tree = ast.parse(can_decoder_src.read_text(encoding="utf-8"), str(can_decoder_src))
    for node in ast.walk(decoder_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("nulz.", "PySide6")), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith(("nulz.", "PySide6")), node.module

    script = f"""
import importlib, json, os, sys
from pathlib import Path
from lab.virtual_ecu.rom_fixture import encode_perf_telemetry_frames
from nulz.rom.providers import default_format_registry
from nulz_studio_sdk import PluginHost, inspect_plugin_package, verify_plugin_contract

plugins_dir = Path({str(_LAB_PLUGINS_DIR)!r})
ecu_dir = Path({str(_ECU_PACK_DIR)!r})
pid = {_ECU_PACK_ID!r}

# 1. Default load (env unset) does not register CAN decoder.
os.environ.pop("NULZ_E2E_ENABLE_CAN_DECODER", None)
host_default = PluginHost(rom_formats=default_format_registry())
host_default.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,), enabled_ids=(pid,))
default_decoders = [p.decoder_id for p in host_default.can_decoders.providers()]
host_default.unload_plugin(pid)

# 2. Opted-in load registers e2e.perf_can and decodes 0x200..0x203 cleanly.
os.environ["NULZ_E2E_ENABLE_CAN_DECODER"] = "1"
_pkg_manifest, entrypoint = inspect_plugin_package(ecu_dir)
mod_name, attr_path = entrypoint.split(":", 1)
sys.path.insert(0, str(ecu_dir))
try:
    obj = importlib.import_module(mod_name)
    for attr in attr_path.split("."):
        obj = getattr(obj, attr)
    plugin_instance = obj() if callable(obj) else obj
finally:
    if str(ecu_dir) in sys.path:
        sys.path.remove(str(ecu_dir))
report = verify_plugin_contract(plugin_instance)
host_opt = PluginHost(rom_formats=default_format_registry())
host_opt.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,), enabled_ids=(pid,))
opt_decoders = [p.decoder_id for p in host_opt.can_decoders.providers()]
frames = encode_perf_telemetry_frames(5, rpm=3200.0, coolant_c=90.0, throttle_pct=45.0, vbat_v=13.9)
merged = {{}}
for can_id, data in frames:
    merged.update(host_opt.can_decoders.decode_frame(can_id, data))
unloaded = host_opt.unload_plugin(pid)
after_unload = [p.decoder_id for p in host_opt.can_decoders.providers()]

print(json.dumps({{
    "default_decoders": default_decoders,
    "opt_decoders": opt_decoders,
    "decoded_keys": sorted(merged),
    "verify_passed": report.passed,
    "verify_errors": [i.message for i in report.errors],
    "verify_warnings": [i.message for i in report.warnings],
    "unloaded": unloaded,
    "after_unload": after_unload,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    env = dict(os.environ)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Opt-in CAN decoder contract failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip())
    assert data["default_decoders"] == []
    assert data["opt_decoders"] == ["e2e.perf_can"]
    assert len(data["decoded_keys"]) == 16
    assert {"engine_rpm", "afr", "manifold_kpa", "fuel_pressure_kpa"} <= set(data["decoded_keys"])
    assert data["verify_passed"] is True, data["verify_errors"]
    assert data["verify_warnings"] == []
    assert data["unloaded"] is True
    assert data["after_unload"] == []
    assert data["pyside6_imported"] is False
