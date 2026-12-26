"""Contract tests ensuring plugins/nulz_e2e_bridge complies with Plugin API v1."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, BRIDGE_PLUGIN_ID

if TYPE_CHECKING:
    from pathlib import Path


def test_plugins_directory_layout_and_no_symlinks() -> None:
    assert BRIDGE_PLUGIN_DIR.is_dir(), f"Missing plugins directory: {BRIDGE_PLUGIN_DIR}"
    top_entries = sorted(p.name for p in BRIDGE_PLUGIN_DIR.iterdir())
    assert top_entries == ["nulz_e2e_bridge"], (
        f"Expected plugins/ to contain only 'nulz_e2e_bridge', found {top_entries}"
    )

    symlinks = [str(path) for path in BRIDGE_PLUGIN_DIR.rglob("*") if path.is_symlink()]
    assert not symlinks, f"Symlinks are forbidden under plugins/: {symlinks}"
    assert not BRIDGE_PLUGIN_DIR.is_symlink()

    plugin_dir = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    assert (plugin_dir / "plugin.toml").is_file(), "Missing plugins/nulz_e2e_bridge/plugin.toml"


def test_bridge_plugin_contract_and_toolkit_free_core_load(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_dir = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = "\n".join(
        [
            "import json, sys",
            "from pathlib import Path",
            "from nulz_studio_sdk import PluginHost, verify_plugin_contract",
            f"plugins_dir = Path({str(BRIDGE_PLUGIN_DIR)!r})",
            f"plugin_dir = Path({str(plugin_dir)!r})",
            f"plugin_id = {BRIDGE_PLUGIN_ID!r}",
            "report = verify_plugin_contract(plugin_dir)",
            "host_default = PluginHost()",
            (
                "recs_default = host_default.load_core("
                "include_entry_points=False, plugin_dirs=(plugins_dir,), enabled_ids=())"
            ),
            "host_enabled = PluginHost()",
            (
                "recs_enabled = host_enabled.load_core("
                "include_entry_points=False, plugin_dirs=(plugins_dir,), enabled_ids=(plugin_id,))"
            ),
            "unloaded = host_enabled.unload_plugin(plugin_id)",
            "payload = {",
            "    'passed': report.passed,",
            "    'plugin_id': report.plugin_id,",
            "    'errors': [{'code': i.code, 'message': i.message} for i in report.errors],",
            "    'warnings': [{'code': i.code, 'message': i.message} for i in report.warnings],",
            "    'default_states': {r.plugin_id: r.state for r in recs_default},",
            "    'enabled_states': {r.plugin_id: r.state for r in recs_enabled},",
            "    'enabled_errors': {r.plugin_id: r.error for r in recs_enabled if r.error},",
            "    'unloaded': unloaded,",
            (
                "    'pyside6_imported': any("
                "k == 'PySide6' or k.startswith('PySide6.') for k in sys.modules),"
            ),
            "}",
            "print(json.dumps(payload))",
        ]
    )

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), *parts])

    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Contract check subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip())
    assert data["passed"] is True, f"verify_plugin_contract failed: {data['errors']}"
    assert data["errors"] == []
    assert data["plugin_id"] == BRIDGE_PLUGIN_ID
    assert data["default_states"].get(BRIDGE_PLUGIN_ID) == "disabled", (
        f"Expected default_enabled=false (disabled state), got {data['default_states']}"
    )
    assert data["enabled_states"].get(BRIDGE_PLUGIN_ID) == "loaded", (
        f"Expected loaded state when enabled, got {data['enabled_states']} "
        f"(errors={data['enabled_errors']})"
    )
    assert data["unloaded"] is True
    assert data["pyside6_imported"] is False


def test_bridge_widget_text_prefers_full_text_on_elided_button(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    plugin_root = BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"
    script = """
import json
from PySide6.QtWidgets import QApplication, QPushButton
from nulz_e2e_bridge.locators import widget_info

app = QApplication.instance() or QApplication([])

class _ElidedStubButton(QPushButton):
    def fullText(self) -> str:
        return "Diff (6)"

btn = _ElidedStubButton("Diff (…")
plain = QPushButton("Plain Label")
print(json.dumps({
    "elided": widget_info(btn)["text"],
    "plain": widget_info(plain)["text"],
}))
"""
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    py_parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(plugin_root), str(studio_dir), *py_parts])
    env["QT_QPA_PLATFORM"] = "offscreen"

    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Elided button text subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip())
    assert data == {"elided": "Diff (6)", "plain": "Plain Label"}
