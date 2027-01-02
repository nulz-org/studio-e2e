"""E2E coverage for plugin hot-reload lifecycle and modeless operational dialogs."""

from __future__ import annotations

import json
import textwrap
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.bridge_client import BridgeError
from lab.mock_catalog_updater import (
    build_multi_release_updater_scenario,
    write_mock_services_config,
)
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = Path(__file__).resolve().parents[1] / "lab" / "plugins"
_ECU_PACK_DIR = _LAB_PLUGINS_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_MOCK_SERVICES_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_HOT_PLUGIN_ID = "e2e.hotreload.probe"
_HOT_TOOL_NAME = "e2e_hotreload_ping"
_HOT_TRANSPORT_ID = "e2e-hotreload-bus"
_HOT_ROM_SIZE = 4096
_HOT_ROM_MAGIC = b"E2EHOT15"


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"Unexpected MCP error: {result!r}"
    text = str((result.get("content") or [{}])[0].get("text") or "{}")
    data = json.loads(text)
    assert isinstance(data, dict), data
    return data


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
    poll_interval: float = 0.05,
    description: str,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_all_dialogs(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _build_hot_rom_bytes() -> bytes:
    buf = bytearray(_HOT_ROM_SIZE)
    buf[0:8] = _HOT_ROM_MAGIC
    buf[0x100] = 42
    buf[0x101] = 44
    buf[0x102] = 46
    buf[0x103] = 48
    return bytes(buf)


def _install_hotreload_plugin(plugins_root: Path) -> Path:
    pkg_dir = plugins_root / _HOT_PLUGIN_ID
    pkg_dir.mkdir(parents=True, exist_ok=True)
    rom_def_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "E2EHOT15",
                    "internal_id_address": 0,
                    "internal_id_string": "E2EHOT15",
                    "file_size": _HOT_ROM_SIZE,
                    "endian": "big",
                    "ecu_id": "E2EHOT15",
                    "make": "Nulz",
                    "model": "HotReload",
                },
                "tables": [
                    {
                        "id": "hot_fuel_trim",
                        "name": "Hot Reload Fuel Trim",
                        "category": "Fuel",
                        "type": "2D",
                        "storage_type": "uint8",
                        "endian": "big",
                        "address": 0x0100,
                        "size_x": 4,
                        "scaling": {
                            "units": "%",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "static",
                            "length": 4,
                            "name": "RPM",
                            "static_values": [1000.0, 2000.0, 3000.0, 4000.0],
                            "scaling": {
                                "units": "rpm",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    }
                ],
            }
        ],
    }
    (pkg_dir / "rom-defs.json").write_text(
        json.dumps(rom_def_doc, indent=2),
        encoding="utf-8",
    )
    (pkg_dir / "plugin.toml").write_text(
        textwrap.dedent(
            f"""\
            [plugin]
            id = "{_HOT_PLUGIN_ID}"
            name = "E2E Hot-Reload Probe"
            version = "1.0.0"
            api_version = "1.5"
            entrypoint = "plugin:HotReloadProbePlugin"
            default_enabled = true
            capabilities = ["mcp_extension", "rom_definition_source", "transport"]
            """
        ),
        encoding="utf-8",
    )
    (pkg_dir / "plugin.py").write_text(
        textwrap.dedent(
            f"""\
            from __future__ import annotations

            from pathlib import Path
            from typing import Any

            from nulz_studio_sdk import (
                DiscoveredDevice,
                McpExtensionProvider,
                PluginContext,
                PluginManifest,
                ToolSpec,
                TransportCapabilities,
                TransportConfig,
                TransportError,
                TransportProvider,
            )


            class _HotMcpExt(McpExtensionProvider):
                extension_id = "e2e.hotreload.mcp"
                display_name = "E2E Hot-Reload MCP"

                def register_tools(self, registry: Any, bridge: Any) -> None:
                    del bridge
                    registry.register(
                        ToolSpec(
                            name="{_HOT_TOOL_NAME}",
                            description="Hot-reload probe tool.",
                            input_schema={{"type": "object", "properties": {{}}}},
                            handler=lambda _args: {{"ok": True, "source": "{_HOT_PLUGIN_ID}"}},
                            read_only=True,
                        )
                    )


            class _HotTransport(TransportProvider):
                provider_id = "{_HOT_TRANSPORT_ID}"
                display_name = "E2E Hot-Reload Bus"
                kind = "can"
                capabilities = TransportCapabilities(can_frames=True, listen_only=True)

                def supported_interfaces(self) -> tuple[str, ...]:
                    return ("hot-can",)

                def discover(self) -> list[DiscoveredDevice]:
                    return []

                def open(self, config: TransportConfig) -> Any:
                    del config
                    raise TransportError("hot-reload probe transport is synthetic")


            class HotReloadProbePlugin:
                manifest = PluginManifest(
                    plugin_id="{_HOT_PLUGIN_ID}",
                    name="E2E Hot-Reload Probe",
                    version="1.0.0",
                    api_version="1.5",
                    capabilities=("mcp_extension", "rom_definition_source", "transport"),
                    builtin=False,
                    source="external",
                    default_enabled=True,
                )

                def register_core(self, ctx: PluginContext) -> None:
                    ctx.register_mcp_extension(_HotMcpExt())
                    ctx.register_transport(_HotTransport())
                    ctx.register_rom_definition_source(
                        Path(__file__).resolve().parent / "rom-defs.json"
                    )
            """
        ),
        encoding="utf-8",
    )
    return pkg_dir


def _tool_names(mcp: Any) -> set[str]:
    tools = mcp.list_tools()
    return {str(t.get("name", "")) for t in tools if isinstance(t, dict)}


def _modal_text_combined(client: BridgeClient) -> str:
    info = client.dialog_action("info")
    parts = [str(info.get("dialog", {}).get("text", "") or "")]
    parts.extend(
        str(lbl.get("text", "") or "")
        for lbl in client.query({"class_name": "QLabel", "scope": "modal"}).get("matches", [])
        if isinstance(lbl, dict)
    )
    return " ".join(parts)


def test_plugin_hot_reload_defs_mcp_transport_and_dirty_rom_blockers(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify plugin-managed ROM defs, live MCP/transport reload, and dirty-ROM safety blocks."""
    case_dir = tmp_path / "case_hotreload"
    plugins_dir = case_dir / "config" / "plugins"
    pkg_dir = _install_hotreload_plugin(plugins_dir)
    hot_def_path = pkg_dir / "rom-defs.json"

    user_def_path = tmp_path / "user_priority_defs.json"
    user_def_path.write_text(json.dumps({"schema_version": 1, "roms": []}), encoding="utf-8")

    hot_rom_path = tmp_path / "hot_probe.bin"
    hot_rom_path.write_bytes(_build_hot_rom_bytes())

    # Seed settings with legacy plugin def path in definition_sources and plugin transport active.
    session = studio_launcher(
        case_dir=case_dir,
        demo=False,
        no_auto_connect=True,
        extra_enabled_plugins=(_HOT_PLUGIN_ID,),
        settings_overrides={
            "definition_sources": [str(hot_def_path), str(user_def_path)],
            "connection": {
                "provider_id": _HOT_TRANSPORT_ID,
                "interface": "hot-can",
                "channel": "hot0",
                "bitrate": 500000,
                "listen_only": True,
            },
        },
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        # 1. Legacy plugin rom-def path migrated out of settings.definition_sources,
        #    while DefinitionManagerDialog shows user row above read-only plugin row.
        persisted_after_boot = json.loads(session.settings_path.read_text(encoding="utf-8"))
        saved_sources = persisted_after_boot.get("definition_sources", [])
        saved_paths = [
            str(item.get("path") if isinstance(item, dict) else item) for item in saved_sources
        ]
        assert str(hot_def_path) not in saved_paths
        assert str(user_def_path) in saved_paths

        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        table_info = client.get_widget_info({"ui_id": "dialog.rom_defs.table"})
        assert int(table_info["count"]) >= 2

        row0 = client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=0, column=0)
        assert row0["check_state"] in ("checked", "unchecked")
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.remove_btn"})["enabled"] is True
        move_down = client.get_widget_info({"ui_id": "dialog.rom_defs.move_down_btn"})
        # Transitional studio#203 dual-compat: require enabled=True unconditionally after merge.
        allows_plugin_reorder = bool(move_down["enabled"])
        move_down_tip = str(move_down.get("tooltip", "")).lower()
        if allows_plugin_reorder:
            assert "priority over plugin-managed" not in move_down_tip
        else:
            assert "priority over plugin-managed" in move_down_tip

        row1 = client.select_list_item({"ui_id": "dialog.rom_defs.table"}, row=1, column=0)
        assert row1["check_state"] is None
        assert "managed by plugin" in str(row1.get("tooltip", "")).lower()
        row1_move_up = client.get_widget_info({"ui_id": "dialog.rom_defs.move_up_btn"})
        assert row1_move_up["enabled"] is allows_plugin_reorder
        if allows_plugin_reorder:
            assert "managed by plugin" not in str(row1_move_up.get("tooltip", "")).lower()
        expected_row1_down = allows_plugin_reorder and int(table_info["count"]) > 2
        assert (
            client.get_widget_info({"ui_id": "dialog.rom_defs.move_down_btn"})["enabled"]
            is expected_row1_down
        )
        assert client.get_widget_info({"ui_id": "dialog.rom_defs.remove_btn"})["enabled"] is False
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # 2. Plugin MCP tool is live on boot.
        assert _HOT_TOOL_NAME in _tool_names(mcp)
        ping_res = _parse_mcp_json(mcp.call_tool(_HOT_TOOL_NAME))
        assert ping_res == {"ok": True, "source": _HOT_PLUGIN_ID}

        # 3. Open matching ROM (clean, unmodified) via UI -> matched by plugin def,
        #    and plugin transport is active before hot-disable.
        conn_before_disable = _parse_mcp_json(
            mcp.call_tool("get_dashboard_state", {"section": "connection"})
        ).get("connection", {})
        assert conn_before_disable.get("transport_provider") == _HOT_TRANSPORT_ID, (
            conn_before_disable
        )

        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=hot_rom_path, accept=True)
        client.wait_for_no_modal()
        _wait_until(
            lambda: _parse_mcp_json(mcp.call_tool("get_rom_info")).get("loaded") is True,
            description="hot-reload ROM loaded",
        )
        rom_before = _parse_mcp_json(mcp.call_tool("get_rom_info"))
        assert rom_before["xmlid"] == "E2EHOT15"

        # 4. Disable plugin live via PluginManagerDialog -> MCP tool disappears immediately,
        #    builtin tools stay intact, ROM rebinds cleanly with fallback warning, and stale
        #    transport resets back to python-can with channel cleared.
        client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"}, text_contains=_HOT_PLUGIN_ID, column=1
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_until(
            lambda: _HOT_TOOL_NAME not in _tool_names(mcp),
            timeout=10.0,
            description="plugin MCP tool unregistered on live disable",
        )
        assert "get_dashboard_state" in _tool_names(mcp)

        conn_after_disable = _parse_mcp_json(
            mcp.call_tool("get_dashboard_state", {"section": "connection"})
        ).get("connection", {})
        assert conn_after_disable.get("transport_provider") == "python-can", conn_after_disable
        assert conn_after_disable.get("channel") is None, conn_after_disable
        _wait_until(
            lambda: any(
                "no longer in active definition" in str(w).lower()
                for w in _parse_mcp_json(mcp.call_tool("get_rom_info")).get("warnings", ())
            ),
            timeout=10.0,
            description="ROM rebind warning surfaced while plugin disabled",
        )

        # Re-enable plugin live -> MCP tool returns, ROM rebinds to E2EHOT15, warning clears.
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"}, text_contains=_HOT_PLUGIN_ID, column=1
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_until(
            lambda: _HOT_TOOL_NAME in _tool_names(mcp),
            timeout=10.0,
            description="plugin MCP tool re-registered on live re-enable",
        )
        _wait_until(
            lambda: (
                (info := _parse_mcp_json(mcp.call_tool("get_rom_info"))).get("xmlid") == "E2EHOT15"
                and not any(
                    "no longer in active definition" in str(w).lower()
                    for w in info.get("warnings", ())
                )
            ),
            timeout=10.0,
            description="open ROM rebound to E2EHOT15 and rebind warning cleared after re-enable",
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # 5. Edit ROM table cell via UI (making ROM dirty) -> PluginManagerDialog blocks
        #    disable and uninstall while keeping the plugin active and on disk.
        if not client.query({"ui_id": "dock.rom_tree"}, limit=1).get("matches"):
            client.click({"ui_id": "dock.rail_tab.rom_tree"})
            client.wait_for({"ui_id": "dock.rom_tree"})
        client.select_list_item(
            {"ui_id": "dock.rom_tree.tree"},
            text_contains="Hot Reload Fuel Trim",
            double_click=True,
            expand=True,
        )
        client.wait_for({"ui_id": "rom2d.curve_canvas"})
        client.click({"ui_id": "rom2d.view_toggle_btn"})
        client.wait_for({"ui_id": "rom2d.table_canvas"})
        client.click({"ui_id": "rom2d.table_canvas"})
        for _ in range(4):
            client.key_press("left", locator={"ui_id": "rom2d.table_canvas"})
        client.key_press("equal", locator={"ui_id": "rom2d.table_canvas"})
        _wait_until(
            lambda: bool(_parse_mcp_json(mcp.call_tool("get_rom_info")).get("modified_tables")),
            timeout=10.0,
            description="hot-reload ROM marked dirty after table cell edit",
        )

        client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"}, text_contains=_HOT_PLUGIN_ID, column=1
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        block_msg = _modal_text_combined(client)
        assert (
            "unsaved" in block_msg.lower()
            or "dirty" in block_msg.lower()
            or "rom" in block_msg.lower()
        ), block_msg
        client.dialog_action("button", button="OK")
        client.wait_for_modal(ui_id="dialog.plugins")
        assert (
            "cannot disable"
            in str(
                client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", "")
            ).lower()
        )
        assert _HOT_TOOL_NAME in _tool_names(mcp)

        client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        uninstall_msg = _modal_text_combined(client)
        assert "rom" in uninstall_msg.lower() or "unsaved" in uninstall_msg.lower(), uninstall_msg
        client.dialog_action("button", button="OK")
        client.wait_for_modal(ui_id="dialog.plugins")
        assert (
            "cannot uninstall"
            in str(
                client.get_widget_info({"ui_id": "dialog.plugins.status"}).get("text", "")
            ).lower()
        )
        assert pkg_dir.is_dir()
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_all_dialogs(session)


def test_modeless_operational_dialogs_singleton_modal_fallback_sync_and_bus_guards(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify all 5 modeless dialogs, singleton raise, modal fallback, live sync, bus guard."""
    updater_cfg = build_multi_release_updater_scenario(
        tmp_path / "updater_modeless",
        current_version="1.0.0",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
    )
    config_path = tmp_path / "mock_services.json"
    write_mock_services_config(config_path, updater=updater_cfg)

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID, _MOCK_PLUGIN_ID),
            extra_env={
                _MOCK_SERVICES_ENV: str(config_path),
                "NULZ_VERSION": "1.0.0",
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
                "NULZ_E2E_TCM_READ_DELAY_MS": "6000",
            },
            settings_overrides={
                "theme": "dark",
                "auto_check_updates": False,
                "update_channel": "stable",
                "update_channel_explicit": True,
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                },
            },
        )
        client = session.client
        try:
            # 1. All 5 operational dialogs open as modeless singletons; main window stays usable.
            modeless_actions = (
                ("menu.conn.settings", "dialog.settings"),
                ("menu.tools.dtc_manager", "dialog.dtc"),
                ("menu.tools.ecu_tools", "dialog.ecu_tools"),
                ("menu.tools.service_functions", "dialog.service_functions"),
                ("menu.app.check_updates", "dialog.update"),
            )
            for action_uid, dlg_uid in modeless_actions:
                client.trigger_action(ui_id=action_uid, async_dispatch=True)
                dlg = client.wait_for_dialog(ui_id=dlg_uid, modal=False)
                assert dlg["modal"] is False
                assert client.get_state().get("active_modal") is None
                # Re-triggering raises existing singleton without creating a second instance.
                client.trigger_action(ui_id=action_uid, async_dispatch=True)
                client.process_events(rounds=3)
                matches = [
                    d
                    for d in client.get_state().get("open_dialogs", [])
                    if isinstance(d, dict) and d.get("ui_id") == dlg_uid
                ]
                assert len(matches) == 1, f"Expected singleton {dlg_uid}, got {matches!r}"

            # 2. Bidirectional update preference sync between open UpdateDialog and SettingsDialog.
            client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Updates")
            assert (
                client.get_widget_info({"ui_id": "dialog.settings.auto_update_check"})["checked"]
                is False
            )
            client.click({"ui_id": "dialog.update.auto_check"})
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.settings.auto_update_check"})[
                        "checked"
                    ]
                ),
                description="SettingsDialog auto_update_check synced live from UpdateDialog",
            )
            # Reverse direction: SettingsDialog Apply reopens idle UpdateDialog with new prefs.
            client.click({"ui_id": "dialog.settings.auto_update_check"})
            client.click({"ui_id": "dialog.settings.apply_btn"})
            client.wait_for_dialog_closed(ui_id="dialog.settings")
            client.wait_for_dialog(ui_id="dialog.update", modal=False)
            _wait_until(
                lambda: (
                    client.get_widget_info({"ui_id": "dialog.update.auto_check"})["checked"]
                    is False
                ),
                description="UpdateDialog auto_check synced from SettingsDialog Apply",
            )
            # Re-open SettingsDialog and close Update/EcuTools/ServiceFunctions for step 3.
            client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.settings", modal=False)
            for uid in ("dialog.update", "dialog.ecu_tools", "dialog.service_functions"):
                client.dialog_action("reject", locator={"ui_id": uid})
                client.wait_for_dialog_closed(ui_id=uid)

            # 3. bus_exclusive_active guard during active DTC scan blocks Settings Apply and Flash.
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: (
                    "cancel"
                    in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.read_btn"}).get("text", "")
                    ).lower()
                ),
                timeout=6.0,
                description="DTC Scan All running with bus_exclusive_active held",
            )
            client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
            client.click({"ui_id": "dialog.settings.fps_check"})
            client.click({"ui_id": "dialog.settings.apply_btn"})
            client.process_events(rounds=3)
            # SettingsDialog remains open and shows bus-busy error.
            assert any(
                d.get("ui_id") == "dialog.settings"
                for d in client.get_state().get("open_dialogs", [])
            )
            err_labels = client.query(
                {
                    "class_name": "QLabel",
                    "properties": {"role": "error"},
                    "within": {"ui_id": "dialog.settings"},
                    "visible_only": True,
                }
            ).get("matches", [])
            err_text = " ".join(str(lbl.get("text", "")) for lbl in err_labels).lower()
            assert "exclusive bus" in err_text, f"Expected bus_exclusive error text: {err_labels!r}"

            # Triggering Flasher while bus_exclusive_active is held is blocked either by menu
            # sync disabling menu.tools.flasher or by open_flash_dialog()'s entry guard.
            flasher_err: BridgeError | None = None
            try:
                client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
            except BridgeError as exc:
                flasher_err = exc
            if flasher_err is not None:
                assert (
                    flasher_err.code == "NOT_READY" and "disabled" in flasher_err.message.lower()
                ), flasher_err
            client.process_events(rounds=3)
            state_during_scan = client.get_state()
            assert state_during_scan.get("active_modal") is None, state_during_scan
            assert not any(
                d.get("ui_id") == "dialog.flash"
                for d in state_during_scan.get("open_dialogs", [])
                if isinstance(d, dict)
            ), state_during_scan

            # Wait for DTC scan to finish -> bus_exclusive_active releases -> Settings Apply works.
            _wait_until(
                lambda: (
                    "cancel"
                    not in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.read_btn"}).get("text", "")
                    ).lower()
                ),
                timeout=12.0,
                description="DTC scan completed and released bus_exclusive_active",
            )
            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
            client.click({"ui_id": "dialog.settings.apply_btn"})
            client.wait_for_dialog_closed(ui_id="dialog.settings")

            # 4. Modal fallback: open modeless SettingsDialog, then modal FlashDialog ->
            #    clicking FlashDialog Settings replaces modeless Settings with modal Settings.
            client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.settings", modal=False)
            client.trigger_action(ui_id="menu.tools.flasher", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.flash")
            client.click({"ui_id": "dialog.flash.settings_btn"}, async_dispatch=True)
            modal_settings = client.wait_for_modal(ui_id="dialog.settings")
            assert modal_settings.get("modal") is True
            client.dialog_action("reject")
            client.wait_for_modal(ui_id="dialog.flash")
            client.dialog_action("reject")
            client.wait_for_no_modal()
            client.wait_for_dialog_closed(ui_id="dialog.settings")
        finally:
            _dismiss_all_dialogs(session)
