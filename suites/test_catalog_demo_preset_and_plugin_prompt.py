"""E2E tests for source-owned channel catalog, 8-tab Demo Preset, and plugin preset prompt."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import write_mock_services_config
from suites.test_mcp_write_and_chat_tools import _tool_error_text
from suites.test_recording_replay_and_formats import (
    _MLG_F32,
    _MLG_FLOAT,
    _dismiss_active_modal_if_any,
    _wait_for_section,
    _wait_until,
    _write_mlvlg_v2,
)
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_mcp_json
from suites.test_settings_menus_and_dialogs_deep import (
    _assert_message_box_text,
    _has_action,
    _wait_for_toast,
)
from suites.test_virtuals_events_and_presets import _list_widget_texts

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_DEMO_PRESET_ID = "demo-preset"
_DEMO_TAB_NAMES: tuple[str, ...] = (
    "Overview",
    "Fuel",
    "Ignition & Knock",
    "Boost & VVT",
    "Transient & Idle",
    "Safety & Pressures",
    "Pull & Dyno",
    "Dynamics",
)
_DEMO_EXPECTED_WIDGET_COUNT = 104
_DEMO_EXPECTED_BASE_CHANNELS = 47
_DEMO_EXPECTED_VIRTUAL_KEYS: frozenset[str] = frozenset(
    {
        "fx:total_trim_pct",
        "fx:lambda_eq",
        "fx:lambda_error_pct",
        "fx:afr_error",
        "fx:manifold_gauge_kpa",
        "fx:boost_error_kpa",
        "fx:diff_fuel_pressure_kpa",
        "fx:rear_slip_pct",
    }
)
_REMOVED_LEGACY_CHANNELS: frozenset[str] = frozenset(
    {
        "zero_to_100_s",
        "hundred_to_200_s",
        "gps_lat",
        "gps_lon",
        "gps_status",
    }
)

_PACK_PLUGIN_ID = "nulz.e2e.catalog_pack"
_PACK_PRESET_ID = "e2e-catalog-pack-default"
_PACK_DEMO_SOURCE_ID = "e2e.catalog_pack.demo"
_PACK_TABS: tuple[str, ...] = ("Pack Primary", "Pack Aux")
_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_CATALOG_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"

_PACK_PLUGIN_SOURCE = '''"""Test-only plugin with default preset, CAN decoder, and demo source."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from nulz_studio_sdk import (
    PluginManifest,
    PresetProvider,
    SessionPreset,
    TabSpec,
    Workspace,
)


class _PackCanDecoder:
    decoder_id = "e2e.catalog_pack.can"
    display_name = "E2E Pack CAN"
    priority = 40

    def channel_defs(self) -> tuple[Any, ...]:
        return (
            SimpleNamespace(
                key="pack_boost_kpa",
                label="Pack Boost",
                unit="kPa",
                group="Pack CAN",
            ),
            SimpleNamespace(
                key="pack_afr",
                label="Pack AFR",
                unit="AFR",
                group="Pack CAN",
            ),
        )

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del can_id, data, is_extended_id, timestamp
        return None


class _PackDemoSource:
    source_id = "e2e.catalog_pack.demo"
    display_name = "E2E Pack Demo"
    mode = "snapshots"

    def reset(self, *, scenario: str | None = None) -> None:
        del scenario

    def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
        del elapsed_s, dt_s
        return {
            "pack_boost_kpa": 145.0,
            "pack_afr": 12.4,
        }


class _PackPresetProvider(PresetProvider):
    provider_id = "e2e.catalog_pack.presets"
    display_name = "E2E Pack Presets"
    default_preset_id = "e2e-catalog-pack-default"

    def presets(self) -> tuple[SessionPreset, ...]:
        ws = Workspace(
            active_tab_id="tab-pack-primary",
            tabs=(
                TabSpec(id="tab-pack-primary", name="Pack Primary", widgets=()),
                TabSpec(id="tab-pack-aux", name="Pack Aux", widgets=()),
            ),
        )
        return (
            SessionPreset(
                id="e2e-catalog-pack-default",
                name="Pack Layout",
                description="E2E pack default session preset.",
                workspace=ws,
            ),
        )


class E2ECatalogPackPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.catalog_pack",
        name="E2E Catalog Pack",
        version="0.1.0",
        api_version="1.0",
        description="Provides default preset, CAN decoder, and demo source for E2E tests.",
        capabilities=("preset", "can_decoder", "demo_source"),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_can_decoder(_PackCanDecoder())
        ctx.register_demo_source(_PackDemoSource())
        ctx.register_preset(_PackPresetProvider())


def create_plugin() -> E2ECatalogPackPlugin:
    return E2ECatalogPackPlugin()
'''

_COLLISION_PLUGIN_ID = "nulz.e2e.reserved_preset_id"
_COLLISION_PRESET_ID = "user-reserved-pack"
_COLLISION_PRESET_NAME = "Reserved Pack"
_COLLISION_PLUGIN_SOURCE = '''"""Test-only plugin with a preset ID colliding with user slugs."""

from __future__ import annotations

from typing import Any

from nulz_studio_sdk import (
    PluginManifest,
    PresetProvider,
    SessionPreset,
    TabSpec,
    Workspace,
)


class _CollisionPresetProvider(PresetProvider):
    provider_id = "e2e.reserved_preset_id.presets"
    display_name = "Reserved Preset"
    default_preset_id = ""

    def presets(self) -> tuple[SessionPreset, ...]:
        ws = Workspace(
            active_tab_id="tab-reserved",
            tabs=(TabSpec(id="tab-reserved", name="Reserved Tab", widgets=()),),
        )
        return (
            SessionPreset(
                id="user-reserved-pack",
                name="Reserved Pack",
                description="Plugin preset with ID matching user slug for 'Reserved Pack'.",
                workspace=ws,
            ),
        )


class E2EReservedPresetPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.reserved_preset_id",
        name="E2E Reserved Preset",
        version="0.1.0",
        api_version="1.0",
        description="Supplies a plugin preset with reserved user-* ID.",
        capabilities=("preset",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_preset(_CollisionPresetProvider())


def create_plugin() -> E2EReservedPresetPlugin:
    return E2EReservedPresetPlugin()
'''


def _write_catalog_pack_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_catalog_pack"
    pkg_dir = pack_dir / "e2e_catalog_pack"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_PACK_PLUGIN_ID}"\n'
        'name = "E2E Catalog Pack"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_catalog_pack:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["preset", "can_decoder", "demo_source"]\n'
        'description = "Provides default preset, CAN decoder, and demo source for E2E tests."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(_PACK_PLUGIN_SOURCE, encoding="utf-8", newline="\n")
    return plugin_root


def _write_collision_preset_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_reserved_preset_id"
    pkg_dir = pack_dir / "e2e_reserved_preset_id"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_COLLISION_PLUGIN_ID}"\n'
        'name = "E2E Reserved Preset"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_reserved_preset_id:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["preset"]\n'
        'description = "Supplies a plugin preset with reserved user-* ID."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(_COLLISION_PLUGIN_SOURCE, encoding="utf-8", newline="\n")
    return plugin_root


def _all_channels(mcp: McpHttpClient) -> list[dict[str, Any]]:
    payload = _parse_mcp_json(mcp.call_tool("list_channels", {"only_active": False}))
    batch = payload.get("channels")
    assert isinstance(batch, list), f"Unexpected list_channels payload: {payload!r}"
    return [row for row in batch if isinstance(row, dict)]


def _all_channel_keys(mcp: McpHttpClient) -> set[str]:
    return {str(ch.get("key") or "") for ch in _all_channels(mcp) if ch.get("key")}


def _tab_names(mcp: McpHttpClient) -> tuple[str, ...]:
    ws = _parse_mcp_json(mcp.call_tool("get_workspace", {})).get("workspace", {})
    tabs = ws.get("tabs", ())
    return tuple(str(tab.get("name")) for tab in tabs if isinstance(tab, dict))


def _wait_plugin_status(
    session: StudioSession,
    substring: str,
    *,
    timeout: float = 15.0,
) -> str:
    deadline = time.monotonic() + timeout
    last_text = ""
    while True:
        last_text = str(
            session.client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text") or ""
        )
        if substring in last_text:
            return last_text
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for plugin status {substring!r}; last={last_text!r}"
            )
        time.sleep(0.05)


def test_clean_startup_demo_preset_no_rom_tab_and_effective_workspace_isolation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_catalog_pack_plugin(tmp_path / "pack_plugins")
    session = studio_launcher(
        demo=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_PACK_PLUGIN_ID,),
        extra_args=("--demo-source", "universal"),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Clean startup stays on 8-tab Demo Preset even with a default-preset plugin and ROM plugin.
        ws = _parse_mcp_json(mcp.call_tool("get_workspace", {})).get("workspace", {})
        tabs = ws.get("tabs", ())
        assert tuple(str(t["name"]) for t in tabs) == _DEMO_TAB_NAMES
        assert "ROM Tuning" not in {str(t["name"]) for t in tabs}
        total_widgets = sum(len(t.get("widgets", ())) for t in tabs)
        assert total_widgets == _DEMO_EXPECTED_WIDGET_COUNT

        title = str(client.get_state().get("window_title") or "")
        assert title.startswith("Demo Preset")
        assert "Demo Preset*" not in title

        virtuals = _parse_mcp_json(mcp.call_tool("list_virtuals"))
        assert virtuals.get("count") == len(_DEMO_EXPECTED_VIRTUAL_KEYS)
        virtual_keys = {str(v.get("key")) for v in virtuals.get("virtuals", ())}
        assert virtual_keys == _DEMO_EXPECTED_VIRTUAL_KEYS

        channels = _all_channels(mcp)
        keys = {str(ch["key"]) for ch in channels}
        base_keys = {k for k in keys if not k.startswith("fx:")}
        assert len(base_keys) == _DEMO_EXPECTED_BASE_CHANNELS
        assert {"engine_rpm", "afr", "coolant_temp_c", "egt_cyl1_c", "wheel_speed_fl_kmh"} <= keys
        assert keys.isdisjoint(_REMOVED_LEGACY_CHANNELS)
        assert "pack_boost_kpa" not in keys

        # Removed restore_default surface in menu and MCP.
        assert _has_action(client, "menu.file.restore_default") is False
        restore_err = _tool_error_text(
            mcp.call_tool("manage_presets", {"action": "restore_default"})
        )
        assert "must be one of" in restore_err.lower(), (
            f"Expected invalid-action message for restore_default, got {restore_err!r}"
        )

        presets_doc = _parse_mcp_json(mcp.call_tool("manage_presets", {"action": "list"}))
        assert "builtin" not in presets_doc
        presets_by_id = {p["id"]: p for p in presets_doc["presets"]}
        assert presets_by_id[_DEMO_PRESET_ID]["builtin"] is True
        assert presets_by_id[_DEMO_PRESET_ID]["tabs"] == len(_DEMO_TAB_NAMES)
        assert presets_by_id[_PACK_PRESET_ID]["builtin"] is True
        assert presets_by_id[_PACK_PRESET_ID]["tabs"] == len(_PACK_TABS)

        # Applying plugin preset switches workspace + PrimarySource to scoped can_decoder.
        applied_pack = _parse_mcp_json(
            mcp.call_tool("manage_presets", {"action": "apply", "preset_id": _PACK_PRESET_ID})
        )
        assert applied_pack["preset_id"] == _PACK_PRESET_ID
        assert _tab_names(mcp) == _PACK_TABS
        _wait_until(
            lambda: (
                {"pack_boost_kpa", "pack_afr"} <= _all_channel_keys(mcp)
                and "egt_cyl1_c" not in _all_channel_keys(mcp)
            ),
            timeout=10.0,
            description="plugin preset switched catalog to scoped can_decoder",
        )

        # Applying demo-preset restores the 8 tabs and switches PrimarySource back to builtin_demo.
        applied_demo = _parse_mcp_json(
            mcp.call_tool("manage_presets", {"action": "apply", "preset_id": _DEMO_PRESET_ID})
        )
        assert applied_demo["preset_id"] == _DEMO_PRESET_ID
        assert _tab_names(mcp) == _DEMO_TAB_NAMES
        _wait_until(
            lambda: (
                "egt_cyl1_c" in _all_channel_keys(mcp)
                and "pack_boost_kpa" not in _all_channel_keys(mcp)
            ),
            timeout=10.0,
            description="demo-preset restored builtin_demo catalog",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_primary_source_isolation_and_self_contained_mlg_csv_replay(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_catalog_pack_plugin(tmp_path / "pack_plugins")
    custom_csv = tmp_path / "self_contained_replay.csv"
    custom_csv.write_text(
        "time_s,vehicle_speed_mph,custom_csv_sensor\n"
        "0.00,0.0,10.5\n"
        "0.50,35.0,11.2\n"
        "1.00,62.0,12.8\n",
        encoding="utf-8",
        newline="\n",
    )
    custom_mlg = _write_mlvlg_v2(
        tmp_path / "self_contained_replay.mlg",
        fields=(
            ("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),
            ("CustomMlgBoost", "kPa", "Custom MLG", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
            ("CustomMlgEgt", "C", "Custom MLG", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
        ),
        rows=[
            (0.0, (0.0, 105.0, 420.0)),
            (0.5, (0.5, 165.0, 610.0)),
            (1.0, (1.0, 195.0, 735.0)),
        ],
    )

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_PACK_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # Initial clean non-live state resolves to builtin_demo (47 demo channels).
        initial_keys = _all_channel_keys(mcp)
        assert {"engine_rpm", "egt_cyl1_c"} <= initial_keys
        assert "pack_boost_kpa" not in initial_keys

        # 1. Self-contained CSV replay isolates channel catalog from builtin_demo.
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {"action": "open", "path": str(custom_csv), "paused": True, "seek_s": 0.5},
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "CSV replay active")
        csv_keys = _all_channel_keys(mcp)
        assert any("custom_csv_sensor" in k for k in csv_keys), f"Missing CSV channel: {csv_keys!r}"
        assert "egt_cyl1_c" not in csv_keys
        assert "wheel_speed_fl_kmh" not in csv_keys

        # 2. Self-contained MLG replay isolates channel catalog from both builtin_demo and CSV.
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {"action": "open", "path": str(custom_mlg), "paused": True, "seek_s": 0.5},
            )
        )
        _wait_for_section(
            mcp,
            "replay",
            lambda r: r.get("active") is True and "self_contained_replay.mlg" in str(r.get("path")),
            "MLG replay active",
        )
        mlg_channels = _all_channels(mcp)
        mlg_keys = {str(ch["key"]) for ch in mlg_channels}
        mlg_labels = {str(ch.get("label") or "") for ch in mlg_channels}
        assert "CustomMlgBoost" in mlg_labels or any(
            "custommlgboost" in k.lower() for k in mlg_keys
        )
        assert "CustomMlgEgt" in mlg_labels or any("custommlgegt" in k.lower() for k in mlg_keys)
        assert "egt_cyl1_c" not in mlg_keys
        assert not any("custom_csv_sensor" in k for k in mlg_keys)

        # Closing replay restores the prior non-replay PrimarySource (builtin_demo).
        client.click({"ui_id": "shell.btn.replay"})
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is False, "MLG replay closed")
        _wait_until(
            lambda: (
                "egt_cyl1_c" in _all_channel_keys(mcp)
                and not any("custommlgboost" in k.lower() for k in _all_channel_keys(mcp))
            ),
            timeout=10.0,
            description="builtin_demo catalog restored after closing replay",
        )

        # 3. Switch PrimarySource to can_decoder via plugin preset, open MLG replay, then close.
        _parse_mcp_json(
            mcp.call_tool("manage_presets", {"action": "apply", "preset_id": _PACK_PRESET_ID})
        )
        _wait_until(
            lambda: (
                {"pack_boost_kpa", "pack_afr"} <= _all_channel_keys(mcp)
                and "egt_cyl1_c" not in _all_channel_keys(mcp)
            ),
            timeout=10.0,
            description="can_decoder primary source active",
        )
        _parse_mcp_json(
            mcp.call_tool(
                "control_replay",
                {"action": "open", "path": str(custom_mlg), "paused": True, "seek_s": 0.5},
            )
        )
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is True, "MLG replay over CAN")
        mlg_over_can_channels = _all_channels(mcp)
        mlg_over_can_keys = {str(ch["key"]) for ch in mlg_over_can_channels}
        mlg_over_can_labels = {str(ch.get("label") or "") for ch in mlg_over_can_channels}
        assert "CustomMlgBoost" in mlg_over_can_labels or any(
            "custommlgboost" in k.lower() for k in mlg_over_can_keys
        )
        assert "CustomMlgEgt" in mlg_over_can_labels or any(
            "custommlgegt" in k.lower() for k in mlg_over_can_keys
        )
        assert "pack_boost_kpa" not in mlg_over_can_keys
        assert "egt_cyl1_c" not in mlg_over_can_keys

        # Closing replay restores can_decoder (not builtin_demo).
        client.click({"ui_id": "shell.btn.replay"})
        _wait_for_section(mcp, "replay", lambda r: r.get("active") is False, "second replay closed")
        _wait_until(
            lambda: (
                {"pack_boost_kpa", "pack_afr"} <= _all_channel_keys(mcp)
                and "egt_cyl1_c" not in _all_channel_keys(mcp)
            ),
            timeout=10.0,
            description="can_decoder catalog restored after closing replay",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_presets_dialog_shell_save_and_mcp_id_collision_protection(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_collision_preset_plugin(tmp_path / "collision_plugins")
    spoofed_workspace: dict[str, Any] = {
        "version": 1,
        "active": "tab-spoof",
        "tabs": [{"id": "tab-spoof", "name": "Spoof Tab", "widgets": []}],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [],
    }
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_COLLISION_PLUGIN_ID,),
        settings_overrides={
            "presets": [
                {
                    "id": _DEMO_PRESET_ID,
                    "name": "Spoofed Demo",
                    "description": "Should be hidden by built-in deduplication",
                    "workspace": spoofed_workspace,
                },
                {
                    "id": _COLLISION_PRESET_ID,
                    "name": "Spoofed Pack",
                    "description": "Should be hidden by plugin deduplication",
                    "workspace": spoofed_workspace,
                },
            ],
        },
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    expected_collision_msg = (
        f'Session ID "{_COLLISION_PRESET_ID}" is reserved by a built-in or plugin preset.'
    )

    try:
        # 1. Shell Ctrl+S / Save Session on Demo Preset redirects to Save As (even with spoofed ID)
        #    and rejects a colliding name via toast.
        client.trigger_action(ui_id="menu.file.save_session", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            _COLLISION_PRESET_NAME,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()
        _wait_for_toast(client, expected_collision_msg)

        # 2. PresetsDialog shows Demo Preset first, hides spoofed IDs, and blocks colliding names.
        client.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.presets")
        rows = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert rows and "Demo Preset" in rows[0] and "[Built-in]" in rows[0]
        assert any(_COLLISION_PRESET_NAME in r and "[Built-in]" in r for r in rows)
        assert all("Spoofed Demo" not in r and "Spoofed Pack" not in r for r in rows)

        # Save Current... with a name whose slug matches a protected preset ID is rejected.
        client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            _COLLISION_PRESET_NAME,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")
        save_err_info = client.get_widget_info({"ui_id": "dialog.presets.error"})
        assert save_err_info.get("visible") is True
        assert expected_collision_msg in str(save_err_info.get("text") or "")

        # Save a valid user preset, then try renaming it to the colliding name.
        client.click({"ui_id": "dialog.presets.save_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "Editable Session",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")

        client.select_list_item({"ui_id": "dialog.presets.list"}, text_contains="Editable Session")
        client.click({"ui_id": "dialog.presets.rename_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            _COLLISION_PRESET_NAME,
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.presets")
        rename_err_info = client.get_widget_info({"ui_id": "dialog.presets.error"})
        assert rename_err_info.get("visible") is True
        assert expected_collision_msg in str(rename_err_info.get("text") or "")
        rows_after = _list_widget_texts(client, {"ui_id": "dialog.presets.list"})
        assert any("Editable Session" in r for r in rows_after)

        client.dialog_action("reject")
        client.wait_for_no_modal()

        # 3. MCP manage_presets rejects overwriting or deleting built-in / plugin presets.
        #    Saving by name without preset_id allocates a fresh preset-* ID without touching
        #    the plugin preset; deleting by name removes the user copy while deleting the
        #    remaining protected preset fails.
        saved_copy = _parse_mcp_json(
            mcp.call_tool("manage_presets", {"action": "save", "name": _COLLISION_PRESET_NAME})
        )
        assert saved_copy["preset_id"] != _COLLISION_PRESET_ID
        _parse_mcp_json(
            mcp.call_tool("manage_presets", {"action": "delete", "name": _COLLISION_PRESET_NAME})
        )
        for payload in (
            {"action": "save", "name": "Bad Demo", "preset_id": _DEMO_PRESET_ID},
            {"action": "save", "name": "Bad Pack", "preset_id": _COLLISION_PRESET_ID},
            {"action": "delete", "preset_id": _DEMO_PRESET_ID},
            {"action": "delete", "preset_id": _COLLISION_PRESET_ID},
            {"action": "delete", "name": "Demo Preset"},
            {"action": "delete", "name": _COLLISION_PRESET_NAME},
        ):
            err = _tool_error_text(mcp.call_tool("manage_presets", payload))
            assert "built-in" in err.lower(), (
                f"Expected built-in protection error for {payload!r}, got {err!r}"
            )
        after_guard = _parse_mcp_json(mcp.call_tool("manage_presets", {"action": "list"}))
        after_by_id = {p["id"]: p for p in after_guard["presets"]}
        assert _DEMO_PRESET_ID in after_by_id
        assert after_by_id[_DEMO_PRESET_ID]["name"] == "Demo Preset"
        assert after_by_id[_DEMO_PRESET_ID]["builtin"] is True
        assert _COLLISION_PRESET_ID in after_by_id
        assert after_by_id[_COLLISION_PRESET_ID]["name"] == _COLLISION_PRESET_NAME
        assert after_by_id[_COLLISION_PRESET_ID]["builtin"] is True
    finally:
        _dismiss_active_modal_if_any(session)


def test_plugin_activation_one_shot_preset_prompt_decline_no_reprompt_and_accept(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    plugin_root = _write_catalog_pack_plugin(tmp_path / "prompt_plugins")
    mock_cfg_path = write_mock_services_config(
        tmp_path / "mock_services.json",
        catalog={"entries": []},
    )
    mock_env = {_CATALOG_ENV: str(mock_cfg_path)}
    session1 = studio_launcher(
        demo=True,
        extra_plugin_dirs=(plugin_root, _LAB_PLUGINS_DIR),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env=mock_env,
    )
    client1 = session1.client
    mcp1 = session1.mcp_http()
    mcp1.initialize()

    def _toggle_pack_plugin(target_session: StudioSession, expected_status_substr: str) -> None:
        target_client = target_session.client
        target_client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        target_client.wait_for_modal(ui_id="dialog.plugins")
        target_client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_PACK_PLUGIN_ID,
            column=1,
        )
        target_client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_plugin_status(target_session, expected_status_substr)

    try:
        # Initial clean startup runs builtin universal demo on 8-tab Demo Preset.
        assert _tab_names(mcp1) == _DEMO_TAB_NAMES
        _wait_for_section(
            mcp1,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == "universal",
            "universal demo stream active",
        )

        # 1. Enable plugin via PluginManagerDialog -> close -> decline preset prompt.
        _toggle_pack_plugin(session1, f"Enabled plugin '{_PACK_PLUGIN_ID}'")
        client1.dialog_action("reject", async_dispatch=True)
        client1.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client1, "Pack Layout", required_buttons={"Yes", "No"})
        client1.dialog_action("button", button="No")
        client1.wait_for_no_modal()

        # Declining preserves Demo Preset, builtin_demo catalog, and universal Demo stream.
        assert _tab_names(mcp1) == _DEMO_TAB_NAMES
        conn_after_decline = _parse_mcp_json(
            mcp1.call_tool("get_dashboard_state", {"section": "connection"})
        ).get("connection", {})
        assert conn_after_decline.get("demo_source_id") == "universal"
        assert "egt_cyl1_c" in _all_channel_keys(mcp1)

        # 2. Reopening and closing PluginManagerDialog does NOT re-prompt for already-loaded plugin.
        client1.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.plugins")
        client1.dialog_action("reject")
        client1.wait_for_no_modal()
        client1.process_events(rounds=4, delay_ms=100)
        assert client1.get_state().get("active_modal") is None

        # Flush settings via clean shutdown before reading persisted settings.json.
        assert session1.stop(graceful=True, force=True) == 0
    finally:
        if session1.process.poll() is None:
            _dismiss_active_modal_if_any(session1)

    # 3. Cold restart with plugin already enabled does NOT prompt on startup.
    persisted_settings = json.loads(session1.settings_path.read_text(encoding="utf-8"))
    assert _PACK_PLUGIN_ID in persisted_settings.get("enabled_plugins", [])

    restart_case_dir = tmp_path / "case_restart"
    restart_overrides = json.loads(json.dumps(persisted_settings))
    restart_overrides["logs_dir"] = str(restart_case_dir / "logs")
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_case_dir,
        demo=True,
        settings_overrides=restart_overrides,
        extra_plugin_dirs=(plugin_root, _LAB_PLUGINS_DIR),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env=mock_env,
    )
    client2 = session2.client
    mcp2 = session2.mcp_http()
    mcp2.initialize()

    try:
        loaded_after_restart = client2.get_plugin_host_info()["loaded_plugin_ids"]
        assert _PACK_PLUGIN_ID in loaded_after_restart
        assert _MOCK_PLUGIN_ID in loaded_after_restart
        client2.process_events(rounds=4, delay_ms=100)
        assert client2.get_state().get("active_modal") is None
        assert _tab_names(mcp2) == _DEMO_TAB_NAMES

        # 4. Disable (no prompt), then re-enable and accept the prompt -> loads Pack Layout.
        _toggle_pack_plugin(session2, f"Disabled plugin '{_PACK_PLUGIN_ID}'")
        client2.dialog_action("reject")
        client2.wait_for_no_modal()
        client2.process_events(rounds=4, delay_ms=100)
        assert client2.get_state().get("active_modal") is None

        _toggle_pack_plugin(session2, f"Enabled plugin '{_PACK_PLUGIN_ID}'")
        client2.dialog_action("reject", async_dispatch=True)
        client2.wait_for_modal(class_name="QMessageBox")
        _assert_message_box_text(client2, "Pack Layout", required_buttons={"Yes", "No"})
        client2.dialog_action("button", button="Yes")
        client2.wait_for_no_modal()

        _wait_until(
            lambda: _tab_names(mcp2) == _PACK_TABS,
            timeout=10.0,
            description="Pack Layout tabs loaded after accepting plugin preset prompt",
        )
        assert str(client2.get_state().get("window_title") or "").startswith("Pack Layout")
        _wait_until(
            lambda: (
                {"pack_boost_kpa", "pack_afr"} <= _all_channel_keys(mcp2)
                and "egt_cyl1_c" not in _all_channel_keys(mcp2)
            ),
            timeout=10.0,
            description="Pack Layout switched PrimarySource to plugin can_decoder",
        )
        _wait_for_section(
            mcp2,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == _PACK_DEMO_SOURCE_ID,
            "active demo stream switched to plugin demo source after accepting preset",
        )
    finally:
        if session2.process.poll() is None:
            _dismiss_active_modal_if_any(session2)


def test_auto_demo_source_clean_boot_persistence_and_table_bars_polish(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify auto demo_source resolution, clean-boot Demo Preset persistence, and table/bars UI."""
    plugin_root = _write_catalog_pack_plugin(tmp_path / "auto_demo_plugins")
    case_dir = tmp_path / "case_clean_boot_auto"
    session1 = studio_launcher(
        case_dir=case_dir,
        demo=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_PACK_PLUGIN_ID,),
    )
    client1 = session1.client
    mcp1 = session1.mcp_http()
    mcp1.initialize()

    try:
        # 1. With plugin demo source installed, clean-boot demo_source="auto" picks "universal".
        _wait_for_section(
            mcp1,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == "universal",
            "auto demo_source resolved to universal on clean-boot Demo Preset",
        )
        ws = _parse_mcp_json(mcp1.call_tool("get_workspace", {})).get("workspace", {})
        tabs = ws.get("tabs", ())
        assert tuple(str(t["name"]) for t in tabs) == _DEMO_TAB_NAMES
        dynamics_tab = next(t for t in tabs if t["name"] == "Dynamics")
        dyn_g_bars = next(w for w in dynamics_tab["widgets"] if w["id"] == "dyn-g-bars")
        assert dyn_g_bars["options"].get("scaleMode") == "per-channel"
        assert dyn_g_bars["options"].get("orientation") == "horizontal"

        # All 8 fx:* virtuals produce finite numeric values with zero unknown channels.
        def _virtuals_populated() -> bool:
            snap = _parse_mcp_json(
                mcp1.call_tool(
                    "get_live_snapshot", {"channels": sorted(_DEMO_EXPECTED_VIRTUAL_KEYS)}
                )
            )
            vals = snap.get("values") or {}
            return all(
                isinstance(vals.get(k), (int, float)) and not isinstance(vals.get(k), bool)
                for k in _DEMO_EXPECTED_VIRTUAL_KEYS
            )

        _wait_until(_virtuals_populated, timeout=10.0, description="all 8 Demo Preset fx:* finite")

        # 2. Clean-boot preserves active_preset_id="demo-preset" across tab switches and Sessions.
        title_initial = str(client1.get_state().get("window_title") or "")
        assert title_initial.startswith("Demo Preset")
        assert "Demo Preset*" not in title_initial

        client1.click_tab({"ui_id": "tabs.qtabbar"}, index=_DEMO_TAB_NAMES.index("Boost & VVT"))
        client1.wait_for_state(
            lambda s: s.get("active_tab_id") == "tab-boost-vvt",
            description="switched to Boost & VVT tab",
        )
        boost_tables = client1.query({"class_name": "QTableWidget", "visible_only": True})[
            "matches"
        ]
        assert boost_tables, "Expected visible ChannelTableWidgetCard QTableWidget on Boost & VVT"
        for tbl in boost_tables:
            assert int(tbl.get("column_count", 0)) >= 2
            assert int(tbl.get("viewport_width", 0)) > 0
            assert sum(int(w) for w in tbl.get("column_widths", ())) <= (
                int(tbl["viewport_width"]) + 6
            )

        client1.click_tab({"ui_id": "tabs.qtabbar"}, index=_DEMO_TAB_NAMES.index("Dynamics"))
        client1.wait_for_state(
            lambda s: s.get("active_tab_id") == "tab-dynamics",
            description="switched to Dynamics tab",
        )
        title_after_tab = str(client1.get_state().get("window_title") or "")
        assert title_after_tab.startswith("Demo Preset")

        client1.trigger_action(ui_id="menu.file.presets", async_dispatch=True)
        client1.wait_for_modal(ui_id="dialog.presets")
        preset_rows = [
            client1.select_list_item({"ui_id": "dialog.presets.list"}, row=i, click=False)["text"]
            for i in range(int(client1.get_widget_info({"ui_id": "dialog.presets.list"})["count"]))
        ]
        assert any("\u25cf Demo Preset" in row for row in preset_rows), (
            f"Expected Demo Preset marked active in Sessions dialog, got {preset_rows!r}"
        )
        assert not any("\u25cf Pack Layout" in row for row in preset_rows), (
            f"Unexpected active marker on Pack Layout: {preset_rows!r}"
        )
        client1.dialog_action("reject")
        client1.wait_for_no_modal()

        assert session1.stop(graceful=True, force=True) == 0
    finally:
        if session1.process.poll() is None:
            _dismiss_active_modal_if_any(session1)

    persisted = json.loads(session1.settings_path.read_text(encoding="utf-8"))
    assert persisted.get("active_preset_id") == _DEMO_PRESET_ID
    assert persisted.get("active_preset_name") == "Demo Preset"

    # 3. Cold restart preserves Demo Preset identity and auto->universal resolution,
    #    while applying plugin preset switches auto to plugin demo source and back cleanly.
    restart_dir = tmp_path / "case_clean_boot_restart"
    restart_overrides = json.loads(json.dumps(persisted))
    restart_overrides["logs_dir"] = str(restart_dir / "logs")
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_dir,
        demo=True,
        settings_overrides=restart_overrides,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_PACK_PLUGIN_ID,),
    )
    client2 = session2.client
    mcp2 = session2.mcp_http()
    mcp2.initialize()
    try:
        assert str(client2.get_state().get("window_title") or "").startswith("Demo Preset")
        _wait_for_section(
            mcp2,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == "universal",
            "auto demo_source stays universal after cold restart on Demo Preset",
        )

        # Switching to plugin preset resolves auto demo_source to plugin's demo source.
        _parse_mcp_json(
            mcp2.call_tool("manage_presets", {"action": "apply", "preset_id": _PACK_PRESET_ID})
        )
        _wait_for_section(
            mcp2,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == _PACK_DEMO_SOURCE_ID,
            "auto demo_source resolves to plugin demo source on plugin preset",
        )

        # Switching back to demo-preset restores universal demo source.
        _parse_mcp_json(
            mcp2.call_tool("manage_presets", {"action": "apply", "preset_id": _DEMO_PRESET_ID})
        )
        _wait_for_section(
            mcp2,
            "connection",
            lambda c: c.get("mode") == "demo" and c.get("demo_source_id") == "universal",
            "auto demo_source returns to universal on Demo Preset",
        )
    finally:
        if session2.process.poll() is None:
            _dismiss_active_modal_if_any(session2)

    # 4. Direct widget layout invariants for ChannelTableWidgetCard & CombinedBarsWidgetCard.
    if studio_bin is None:
        import os
        import subprocess

        probe_script = r"""
import json, os
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtWidgets import QApplication
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.controller import DashboardController
from nulz.plugins.builtins import create_plugin_host
from nulz.qt_ui.grid import WidgetRenderContext
from nulz.qt_ui.theme import DARK_THEME
from nulz.qt_ui.widgets.bars import CombinedBarsWidgetCard
from nulz.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from nulz.qt_ui.widgets.channel_table_delegate import _clean_paired_label
from nulz.workspace import WidgetSpec

app = QApplication.instance() or QApplication([])
ctrl = DashboardController(plugin_host=create_plugin_host(include_entry_points=False))

# Paired label stripping of trailing " 0" / " 1" and "(Bank 1)" / "B1".
cleaned = {
    "zero": _clean_paired_label("O2 Sensor 0", "o2"),
    "one": _clean_paired_label("Knock Sensor 1", "knock"),
    "bank1": _clean_paired_label("AFR (Bank 1)", "afr"),
}

cat = ChannelCatalog(
    (
        ChannelSpec(
            key="mode_str", label="Status", unit="", group="Engine", digits=0, numeric=False
        ),
        ChannelSpec(key="lat_g", label="Lat G", unit="g", group="Dynamics", digits=2),
        ChannelSpec(key="slip_pct", label="Slip", unit="%", group="Dynamics", digits=1),
        ChannelSpec(key="vac_kpa", label="Vacuum", unit="kPa", group="Engine", digits=1),
    )
)
ctx = WidgetRenderContext(
    controller=ctrl,
    catalog=cat,
    theme=DARK_THEME,
    colors={},
    replay_active=False,
)

# ChannelTableWidgetCard expands Value column dynamically for long status strings
# and recovers cleanly when resized from narrow to wide.
tbl_spec = WidgetSpec(
    id="e2e-tbl",
    type="table",
    title="Status Table",
    ids=("mode_str",),
    x=0,
    y=0,
    w=8,
    h=6,
    options={"showHeader": True},
)
ctrl.model.set_value("mode_str", "OK")
short_card = ChannelTableWidgetCard(tbl_spec)
short_card.resize(460, 180)
short_card.show()
app.processEvents()
short_card.refresh(ctx)
app.processEvents()
short_val_w = short_card.table.columnWidth(1)
short_card.close()

ctrl.model.set_value("mode_str", "CLOSED_LOOP_ACTIVE_READY")
tbl_card = ChannelTableWidgetCard(tbl_spec)
tbl_card.resize(130, 180)
tbl_card.show()
app.processEvents()
tbl_card.refresh(ctx)
tbl_card.resize(460, 180)
app.processEvents()
long_val_w = tbl_card.table.columnWidth(1)
tbl_vp_w = tbl_card.table.viewport().width()
tbl_sum_w = sum(tbl_card.table.columnWidth(c) for c in range(tbl_card.table.columnCount()))
tbl_card.close()

# CombinedBarsWidgetCard: mixed-unit Per-ch omits misleading unit suffix, uniform preserves it,
# and small negative vacuum / G delta respects unit-aware min spans.
ctrl.model.set_value("lat_g", -0.15)
ctrl.model.set_value("slip_pct", -1.2)
ctrl.model.set_value("vac_kpa", -12.0)

mixed_spec = WidgetSpec(
    id="e2e-bars-mix",
    type="bars",
    title="Mixed",
    ids=("lat_g", "slip_pct"),
    x=0,
    y=0,
    w=10,
    h=5,
    options={"orientation": "horizontal", "scaleMode": "per-channel"},
)
mixed_card = CombinedBarsWidgetCard(mixed_spec)
mixed_card.resize(460, 180)
mixed_card.refresh(ctx)
mixed_label = mixed_card._canvas._format_scale_label((-1.2, 0.0))
g_bounds = mixed_card._canvas._per_channel_bounds(mixed_card._canvas._items[0])
slip_bounds = mixed_card._canvas._per_channel_bounds(mixed_card._canvas._items[1])
mixed_card.close()

uni_spec = WidgetSpec(
    id="e2e-bars-uni",
    type="bars",
    title="Uniform",
    ids=("vac_kpa",),
    x=0,
    y=0,
    w=10,
    h=5,
    options={"orientation": "horizontal", "scaleMode": "per-channel"},
)
uni_card = CombinedBarsWidgetCard(uni_spec)
uni_card.resize(460, 180)
uni_card.refresh(ctx)
uni_label = uni_card._canvas._format_scale_label((-12.0, 0.0))
vac_bounds = uni_card._canvas._per_channel_bounds(uni_card._canvas._items[0])
uni_card.close()

print(
    json.dumps(
        {
            "cleaned": cleaned,
            "short_val_w": short_val_w,
            "long_val_w": long_val_w,
            "tbl_vp_w": tbl_vp_w,
            "tbl_sum_w": tbl_sum_w,
            "mixed_label": mixed_label,
            "uni_label": uni_label,
            "g_bounds": list(g_bounds),
            "slip_bounds": list(slip_bounds),
            "vac_bounds": list(vac_bounds),
        }
    )
)
"""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
        existing_py = env.get("PYTHONPATH", "")
        py_parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *py_parts])
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [str(studio_python), "-c", probe_script],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        assert data["cleaned"] == {"zero": "O2 Sensor", "one": "Knock Sensor", "bank1": "AFR"}
        assert data["long_val_w"] > data["short_val_w"] + 40
        assert data["tbl_sum_w"] <= data["tbl_vp_w"] + 4
        assert data["mixed_label"] == "Per-ch"
        assert data["uni_label"] == "Per-ch kPa"
        assert data["g_bounds"] == [-1.0, 1.0]
        assert data["slip_bounds"] == [-10.0, 10.0]
        assert data["vac_bounds"] == [-100.0, 100.0]
