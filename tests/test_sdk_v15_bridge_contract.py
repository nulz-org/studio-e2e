"""Offscreen contract tests for SDK 1.5 bridge registry and ROM compare item helpers."""

from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING

from harness.app_launcher import BRIDGE_PLUGIN_DIR, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def test_bridge_sdk_v15_registries_tree_cmp_tag_table_meta_and_action_tooltip(
    studio_dir: Path,
    studio_python: Path,
) -> None:
    script = r"""import json
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.compare_ui import COMPARE_FALLBACK_SYMBOL
from nulz.qt_ui.rom.dialogs_diff import DIFF_TAG_ROLE
from nulz.qt_ui.rom.tree_widgets import CMP_TAG_ROLE
from nulz_e2e_bridge._actions_items import handle_select_list_item
from nulz_e2e_bridge._actions_plugins import handle_get_plugin_host_info
from nulz_e2e_bridge.locators import action_info, widget_info
from nulz_studio_sdk import PluginHost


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


class _DummyResolver:
    resolver_id = "unit.test.resolver"
    display_name = "Unit Resolver"

    def resolve_image(self, image, /, *, base_definition=None, pack=None):
        del image, base_definition, pack
        return None


class _DummyOverlay:
    provider_id = "unit.test.overlay"
    display_name = "Unit Overlay"

    def resolve_overlay(self, image, base_definition, /):
        del image, base_definition
        return None


class _MockController:
    def __init__(self, host):
        self.plugin_host = host


app = QApplication.instance() or QApplication([])
win = QMainWindow()
central = QWidget(win)
layout = QVBoxLayout(central)

tree = QTreeWidget(central)
tree.setProperty("ui_id", "unit.rom_tree")
item_fb = QTreeWidgetItem(["Map 2 - Main Timing"])
item_fb.setData(0, Qt.ItemDataRole.UserRole, "slot2_main_timing")
item_fb.setData(0, CMP_TAG_ROLE, (f"\u03942 {COMPARE_FALLBACK_SYMBOL}", "fallback"))
item_fb.setToolTip(0, "Compare ROM: vs Stock base (Main Timing)")
tree.addTopLevelItem(item_fb)

item_plain = QTreeWidgetItem(["Stock Table"])
item_plain.setData(0, Qt.ItemDataRole.UserRole, "stock_table")
tree.addTopLevelItem(item_plain)
layout.addWidget(tree)

table = QTableWidget(2, 2, central)
table.setProperty("ui_id", "dialog.rom_diff.table")
table.setWordWrap(False)
table.setTextElideMode(Qt.TextElideMode.ElideRight)
table.setSortingEnabled(True)
table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
cell0 = QTableWidgetItem("Map 2 - Main Timing")
cell0.setToolTip("Comparing against Stock base table (Main Timing)")
cell0.setData(Qt.ItemDataRole.UserRole, "slot2_main_timing")
cell0.setData(DIFF_TAG_ROLE, COMPARE_FALLBACK_SYMBOL)
table.setItem(0, 0, cell0)
table.setItem(0, 1, QTableWidgetItem("4"))
cell1 = QTableWidgetItem("Stock Table")
cell1.setData(Qt.ItemDataRole.UserRole, "stock_table")
table.setItem(1, 0, cell1)
table.setItem(1, 1, QTableWidgetItem("1"))
layout.addWidget(table)

other_table = QTableWidget(1, 2, central)
other_table.setProperty("ui_id", "unit.other_table")
other_table.setSortingEnabled(True)
other_table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
other_table.setSortingEnabled(False)
other_cell = QTableWidgetItem("Other Row")
other_cell.setData(DIFF_TAG_ROLE, "private-user-role-1")
other_table.setItem(0, 0, other_cell)
other_table.setItem(0, 1, QTableWidgetItem("9"))
layout.addWidget(other_table)

win.setCentralWidget(central)
win.resize(640, 480)
win.show()
app.processEvents()

real_host = PluginHost()
real_host.rom_image_resolvers.register(_DummyResolver())
real_host.rom_overlay_providers.register(_DummyOverlay())
win.controller = _MockController(real_host)
real_info = handle_get_plugin_host_info(win, {})

win.controller = _MockController(_LegacyMockHost())
legacy_info = handle_get_plugin_host_info(win, {})

tree_fb = handle_select_list_item(
    win, {"locator": {"ui_id": "unit.rom_tree"}, "text": "Map 2 - Main Timing"}
)
tree_plain = handle_select_list_item(
    win, {"locator": {"ui_id": "unit.rom_tree"}, "text": "Stock Table"}
)
table_row = handle_select_list_item(
    win,
    {"locator": {"ui_id": "dialog.rom_diff.table"}, "text": "Map 2 - Main Timing", "column": 0},
)
table_plain = handle_select_list_item(
    win, {"locator": {"ui_id": "dialog.rom_diff.table"}, "text": "Stock Table", "column": 0}
)
other_row = handle_select_list_item(
    win, {"locator": {"ui_id": "unit.other_table"}, "text": "Other Row", "column": 0}
)
table_widget_meta = widget_info(table)
other_widget_meta = widget_info(other_table)

act = QAction("Copy Table From Compare ROM (N/A)", win)
act.setEnabled(False)
act.setToolTip("Table belongs to Launch Control, which is not present in Compare ROM")
act_meta = action_info(act)

print(
    json.dumps(
        {
            "real_resolvers": real_info["registries"]["rom_image_resolvers"],
            "real_overlays": real_info["registries"]["rom_overlay_providers"],
            "legacy_resolvers": legacy_info["registries"]["rom_image_resolvers"],
            "legacy_overlays": legacy_info["registries"]["rom_overlay_providers"],
            "tree_fb": tree_fb,
            "tree_plain": tree_plain,
            "table_row": table_row,
            "table_plain": table_plain,
            "other_row": other_row,
            "table_widget_meta": table_widget_meta,
            "other_widget_meta": other_widget_meta,
            "act_meta": act_meta,
        }
    )
)
"""

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(studio_dir),
            str(BRIDGE_PLUGIN_DIR / "nulz_e2e_bridge"),
            str(REPO_ROOT),
            *parts,
        ]
    )
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    data = json.loads(proc.stdout.strip())
    assert data["real_resolvers"] == ["unit.test.resolver"]
    assert data["real_overlays"] == ["unit.test.overlay"]
    assert data["legacy_resolvers"] == []
    assert data["legacy_overlays"] == []
    assert data["tree_fb"]["cmp_tag"] == ["\u03942 \u21b3", "fallback"]
    assert "vs Stock base" in data["tree_fb"]["tooltip"]
    assert data["tree_plain"]["cmp_tag"] is None
    assert data["tree_plain"]["tooltip"] == ""
    assert data["table_row"]["text"] == "Map 2 - Main Timing"
    assert data["table_row"]["user_data"] == "slot2_main_timing"
    assert data["table_row"]["diff_tag"] == "\u21b3"
    assert "word_wrap" not in data["table_row"]
    assert "sort_indicator_section" not in data["table_row"]
    assert "Stock base table" in data["table_row"]["tooltip"]
    assert data["table_plain"]["diff_tag"] is None
    assert data["other_row"]["diff_tag"] is None

    tmeta = data["table_widget_meta"]
    assert tmeta["word_wrap"] is False
    assert tmeta["text_elide_mode"] == "elide_right"
    assert tmeta["sorting_enabled"] is True
    assert tmeta["sort_indicator_shown"] is True
    assert tmeta["sort_indicator_section"] == 1
    assert tmeta["sort_indicator_order"] == "descending"

    ometa = data["other_widget_meta"]
    assert ometa["sorting_enabled"] is False
    assert ometa["sort_indicator_shown"] is False
    assert ometa["sort_indicator_section"] == -1
    assert ometa["sort_indicator_order"] is None

    assert data["act_meta"]["enabled"] is False
    assert "Launch Control" in data["act_meta"]["tooltip"]
