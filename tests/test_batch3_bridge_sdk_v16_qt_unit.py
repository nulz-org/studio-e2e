"""Qt bridge unit test for SDK 1.6 rom_builders registry reporting."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_bridge_rom_builders_registry_qt(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    """Verify nulz_e2e_bridge reports registries['rom_builders'] on SDK 1.6 and legacy hosts."""
    if studio_bin is not None or not studio_dir.is_dir() or not studio_python.is_file():
        msg = "Qt bridge rom_builders probe requires studio_dir and studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    script = r"""import json
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QMainWindow
from nulz_e2e_bridge._actions_plugins import handle_get_plugin_host_info
from nulz_studio_sdk import PluginHost, RomBuilderCapabilities


class _EmptyReg:
    def providers(self):
        return ()

    def all(self):
        return ()

    def all_presets(self):
        return ()

    def diagnostic_targets(self):
        return ()


class _LegacyMockHost:
    protocols = _EmptyReg()
    can_decoders = _EmptyReg()
    demo_sources = _EmptyReg()
    dynamic_watch = _EmptyReg()
    rom_formats = _EmptyReg()
    checksums = _EmptyReg()
    diagnostics = _EmptyReg()
    presets = _EmptyReg()
    dyno_presets = _EmptyReg()
    event_rules = _EmptyReg()
    axis_bindings = _EmptyReg()
    flash_providers = _EmptyReg()
    live_tuning_providers = _EmptyReg()
    mcp_extensions = _EmptyReg()

    def rom_definition_source_count(self):
        return 0

    def bundled_rom_definition_paths(self):
        return ()

    def loaded_plugin_ids(self):
        return ()

    def statuses(self):
        return ()


class _DummyBuilder:
    provider_id = "unit.test.builder"
    display_name = "Unit Builder"
    priority = 50

    def capabilities(self):
        return RomBuilderCapabilities(provider_id=self.provider_id, display_name=self.display_name)

    def inspect(self, image, /, *, resolution=None, base_definition=None):
        del image, resolution, base_definition
        return None

    def plan(self, image, request, /, *, resolution=None, base_definition=None):
        del image, request, resolution, base_definition
        raise NotImplementedError

    def build(
        self,
        image,
        request,
        /,
        *,
        resolution=None,
        base_definition=None,
        on_progress=None,
        is_cancelled=None,
    ):
        del image, request, resolution, base_definition, on_progress, is_cancelled
        raise NotImplementedError


class _MockController:
    def __init__(self, host):
        self.plugin_host = host


app = QApplication.instance() or QApplication([])
win = QMainWindow()
real_host = PluginHost()
real_host.rom_builders.register(_DummyBuilder())
win.controller = _MockController(real_host)
real_info = handle_get_plugin_host_info(win, {})

win.controller = _MockController(_LegacyMockHost())
legacy_info = handle_get_plugin_host_info(win, {})

print(json.dumps({
    "real_builders": real_info["registries"]["rom_builders"],
    "legacy_builders": legacy_info["registries"]["rom_builders"],
}))
"""
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    py_entries = [str(sdk_src)] if sdk_src.is_dir() else []
    py_entries.extend(
        [str(studio_dir), str(BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"), str(REPO_ROOT), *parts]
    )
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["real_builders"] == ["unit.test.builder"]
    assert data["legacy_builders"] == []


def test_bridge_set_value_stacked_widget_and_custom_text_contract_qt(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    """Verify set_value validation, QStackedWidget selection info, and custom text() fallback."""
    if studio_bin is not None or not studio_dir.is_dir() or not studio_python.is_file():
        msg = "Qt bridge contract probe requires studio_dir and studio_python"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    script = r"""import json
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDoubleSpinBox,
    QLabel,
    QMainWindow,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from nulz_e2e_bridge._actions_items import handle_set_value
from nulz_e2e_bridge.locators import BridgeError, widget_info


class _CustomBadge(QWidget):
    def __init__(self, label, parent=None):
        super().__init__(parent)
        self._label = label

    def text(self):
        return self._label


class _RuntimeErrorBadge(QWidget):
    def text(self):
        raise RuntimeError("deleted C++ object")


class _ArgTextWidget(QWidget):
    def text(self, required_arg):
        return str(required_arg)


app = QApplication.instance() or QApplication([])
win = QMainWindow()
central = QWidget(win)
lay = QVBoxLayout(central)
win.setCentralWidget(central)

spin = QSpinBox(central)
spin.setRange(0, 1000)
spin.setValue(42)
spin.setProperty("ui_id", "test.spin")
lay.addWidget(spin)

dspin = QDoubleSpinBox(central)
dspin.setRange(0.0, 10.0)
dspin.setDecimals(2)
dspin.setValue(1.0)
dspin.setProperty("ui_id", "test.dspin")
lay.addWidget(dspin)

slider = QSlider(Qt.Orientation.Horizontal, central)
slider.setRange(0, 100)
slider.setValue(10)
slider.setProperty("ui_id", "test.slider")
lay.addWidget(slider)

lbl = QLabel("plain", central)
lbl.setProperty("ui_id", "test.label")
lay.addWidget(lbl)

stack = QStackedWidget(central)
stack.addWidget(QWidget())
stack.addWidget(QWidget())
stack.addWidget(QWidget())
stack.setCurrentIndex(1)
stack.setProperty("ui_id", "test.stack")
lay.addWidget(stack)

badge = _CustomBadge("HW Untested", central)
err_badge = _RuntimeErrorBadge(central)
arg_badge = _ArgTextWidget(central)
lay.addWidget(badge)
lay.addWidget(err_badge)
lay.addWidget(arg_badge)

win.show()
app.processEvents()

spin_res = handle_set_value(win, {"locator": {"ui_id": "test.spin"}, "value": 777})
dspin_res = handle_set_value(win, {"locator": {"ui_id": "test.dspin"}, "value": 2.75})
slider_res = handle_set_value(win, {"locator": {"ui_id": "test.slider"}, "value": 65})

def _err_code(params):
    try:
        handle_set_value(win, params)
    except BridgeError as exc:
        return exc.code
    return "NO_ERROR"

bad_codes = {
    "bool": _err_code({"locator": {"ui_id": "test.spin"}, "value": True}),
    "nan": _err_code({"locator": {"ui_id": "test.dspin"}, "value": float("nan")}),
    "inf": _err_code({"locator": {"ui_id": "test.dspin"}, "value": float("inf")}),
    "neg_inf": _err_code({"locator": {"ui_id": "test.dspin"}, "value": float("-inf")}),
    "str": _err_code({"locator": {"ui_id": "test.spin"}, "value": "123"}),
    "unsupported": _err_code({"locator": {"ui_id": "test.label"}, "value": 5}),
}

stack_before = widget_info(stack)
stack.setCurrentIndex(2)
stack_after = widget_info(stack)

print(json.dumps({
    "spin_res": spin_res,
    "dspin_res": dspin_res,
    "slider_res": slider_res,
    "bad_codes": bad_codes,
    "stack_before": [stack_before["current_index"], stack_before["count"]],
    "stack_after": [stack_after["current_index"], stack_after["count"]],
    "badge_text": widget_info(badge)["text"],
    "err_badge_text": widget_info(err_badge)["text"],
    "arg_badge_text": widget_info(arg_badge)["text"],
    "spin_text": widget_info(spin)["text"],
    "spin_value": widget_info(spin)["value"],
}))
"""
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    py_entries = [str(sdk_src)] if sdk_src.is_dir() else []
    py_entries.extend(
        [str(studio_dir), str(BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"), str(REPO_ROOT), *parts]
    )
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["spin_res"] == {"value": 777}
    assert data["dspin_res"] == {"value": 2.75}
    assert data["slider_res"] == {"value": 65}
    assert data["bad_codes"] == {
        "bool": "BAD_REQUEST",
        "nan": "BAD_REQUEST",
        "inf": "BAD_REQUEST",
        "neg_inf": "BAD_REQUEST",
        "str": "BAD_REQUEST",
        "unsupported": "BAD_REQUEST",
    }
    assert data["stack_before"] == [1, 3]
    assert data["stack_after"] == [2, 3]
    assert data["badge_text"] == "HW Untested"
    assert data["err_badge_text"] == ""
    assert data["arg_badge_text"] == ""
    assert data["spin_text"] == ""
    assert data["spin_value"] == 777
