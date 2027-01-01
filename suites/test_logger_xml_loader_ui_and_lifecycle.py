"""E2E tests for universal RomRaider logger.xml loader UI, autoload, units, and SSM filtering."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess
from suites.test_recording_replay_and_formats import _dismiss_active_modal_if_any, _wait_until
from suites.test_recording_replay_and_formats import _parse_mcp_payload as _parse_mcp_json
from suites.test_settings_menus_and_dialogs_deep import (
    _get_action_state,
    _read_settings_json,
    _wait_for_toast,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_SETTINGS_MIN_HEIGHT = 560

_LOGGER_XML_V1 = """<?xml version="1.0" encoding="UTF-8"?>
<logger version="370">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P8" name="Engine Speed" desc="Engine RPM" ecubyteindex="8" ecubit="5"
                   target="1">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="rpm" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" desc="Vehicle speed" ecubyteindex="8" ecubit="4"
                   target="1">
          <address length="1">0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0.0" />
            <conversion units="mph" expr="x*0.621371192" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P29" name="Fuel Economy" desc="Fuel economy" ecubyteindex="8" ecubit="7"
                   target="1">
          <address length="1">0x000029</address>
          <conversions>
            <conversion units="L/100km" expr="x/10" format="0.0" />
            <conversion units="mpg" expr="x/5" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Capability Param" desc="Bit 5 of cap[10] is 0"
                   ecubyteindex="10" ecubit="5" target="1">
          <address length="1">0x000070</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
      </parameters>
      <switches>
        <switch id="S1" name="AT Vehicle ID" desc="Auto transmission"
                byte="0x000061" bit="6" ecubyteindex="10" target="1" />
      </switches>
      <ecuparams>
        <ecuparam id="E1" name="Matched ECU Param" desc="Matches VirtualECU E2E5594E01">
          <ecu id="E2E5594E01">
            <address length="1">0x000008</address>
          </ecu>
          <conversions>
            <conversion units="C" expr="x-40" format="0.0" />
            <conversion units="F" expr="32+9*(x-40)/5" format="0.0" />
          </conversions>
        </ecuparam>
        <ecuparam id="E99" name="Other ECU Only" desc="Different ECU ID">
          <ecu id="DEADBEEF01">
            <address length="2">0xFF7000</address>
          </ecu>
          <conversions>
            <conversion units="g/s" expr="x*0.01" format="0.00" />
          </conversions>
        </ecuparam>
      </ecuparams>
      <dtcodes>
        <dtcode id="D1" name="P0011 Intake Camshaft Position Timing"
                tmpaddr="0x00008E" memaddr="0x000090" bit="7" />
      </dtcodes>
    </protocol>
  </protocols>
</logger>
"""

_LOGGER_XML_V2 = """<?xml version="1.0" encoding="UTF-8"?>
<logger version="371">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P2" name="Coolant Temperature" desc="Coolant temp"
                   ecubyteindex="8" ecubit="7" target="1">
          <address length="1">0x000008</address>
          <conversions>
            <conversion units="C" expr="x-40" format="0.0" />
            <conversion units="F" expr="32+9*(x-40)/5" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P13" name="Throttle Opening Angle" desc="TPS"
                   ecubyteindex="8" ecubit="2" target="1">
          <address length="1">0x000015</address>
          <conversions>
            <conversion units="%" expr="x*100/255" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Capability Param" desc="Bit 5 of cap[10] is 0"
                   ecubyteindex="10" ecubit="5" target="1">
          <address length="1">0x000070</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""


def _ssm_channels_by_key(
    mcp: McpHttpClient,
    *,
    only_active: bool = False,
) -> dict[str, dict[str, Any]]:
    payload = _parse_mcp_json(
        mcp.call_tool("list_channels", {"search": "ssm:", "only_active": only_active})
    )
    rows = payload.get("channels")
    assert isinstance(rows, list), f"Unexpected list_channels payload: {payload!r}"
    return {
        str(row["key"]): row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("key"), str)
    }


def _connection_mode(mcp: McpHttpClient) -> str:
    state = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
    return str(state.get("connection", {}).get("mode", ""))


def _wait_bus_not_busy(mcp: McpHttpClient, *, timeout: float = 10.0) -> None:
    _wait_until(
        lambda: (
            _connection_mode(mcp) != "protocol"
            and not bool(
                _parse_mcp_json(mcp.call_tool("list_diagnostic_targets"))["adapter"][
                    "live_bus_busy"
                ]
            )
        ),
        timeout=timeout,
        description="SSM protocol disconnected and live_bus_busy=False",
    )


def _wait_for_ssm_live_values(
    mcp: McpHttpClient,
    expected: dict[str, tuple[float, float]],
    *,
    timeout: float = 12.0,
) -> dict[str, dict[str, Any]]:
    last: dict[str, dict[str, Any]] = {}

    def _matches() -> bool:
        nonlocal last
        last = _ssm_channels_by_key(mcp, only_active=True)
        for key, (target, tol) in expected.items():
            row = last.get(key)
            if row is None:
                return False
            val = row.get("value")
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False
            if not math.isclose(float(val), target, abs_tol=tol):
                return False
        return True

    _wait_until(
        _matches,
        timeout=timeout,
        description=f"SSM live values {expected!r} (last={last!r})",
    )
    return last


def _settings_footer_error_text(client: BridgeClient) -> str:
    """Return text of the visible SettingsDialog footer error label, excluding inline status."""
    matches = client.query(
        {
            "class_name": "QLabel",
            "properties": {"role": "error"},
            "within": {"ui_id": "dialog.settings"},
            "visible_only": True,
        }
    )["matches"]
    footer = [m for m in matches if m.get("ui_id") != "dialog.settings.logger_xml_status"]
    assert len(footer) == 1, f"Expected single visible SettingsDialog footer error, got {matches!r}"
    return str(footer[0].get("text", ""))


def test_logger_xml_settings_telemetry_ui_persistence_autoload_and_clear(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify Settings -> Telemetry Logger Definitions UI, persistence, autoload, and Clear."""
    defs_dir = tmp_path / "romraider_defs"
    defs_dir.mkdir(parents=True, exist_ok=True)
    valid_xml = defs_dir / "logger_STD_EN.xml"
    valid_xml.write_text(_LOGGER_XML_V1, encoding="utf-8")
    broken_xml = defs_dir / "broken_logger.xml"
    broken_xml.write_text("<logger><broken>", encoding="utf-8")
    missing_xml = defs_dir / "missing_logger.xml"

    # Session 1: Neutral core Studio (no Subaru/VQ plugins), unmodified invalid Connection
    # (j2534 with empty channel) must NOT block saving Telemetry logger.xml + unit_system.
    session1 = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "theme": "dark",
            "unit_system": "metric",
            "logger_xml_path": "",
            "connection": {
                "provider_id": "j2534",
                "interface": "can",
                "channel": "",
                "bitrate": 500000,
                "listen_only": False,
            },
        },
    )
    client1 = session1.client
    mcp1 = session1.mcp_http()
    mcp1.initialize()
    try:
        assert "ssm:P8" not in _ssm_channels_by_key(mcp1)

        client1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client1.wait_for_dialog(ui_id="dialog.settings", modal=False)
        dlg_geom = client1.get_widget_info({"ui_id": "dialog.settings"})["geometry"]
        assert int(dlg_geom["h"]) >= _SETTINGS_MIN_HEIGHT

        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        path_loc = {"ui_id": "dialog.settings.logger_xml_path"}
        browse_loc = {"ui_id": "dialog.settings.browse_logger_xml_btn"}
        clear_loc = {"ui_id": "dialog.settings.clear_logger_xml_btn"}
        status_loc = {"ui_id": "dialog.settings.logger_xml_status"}

        client1.wait_for({**path_loc, "visible_only": True})
        client1.wait_for({**browse_loc, "visible_only": True})
        client1.wait_for({**clear_loc, "visible_only": True})
        client1.wait_for({**status_loc, "visible_only": True})

        assert client1.get_widget_info(path_loc)["text"] == ""
        assert client1.get_widget_info(browse_loc)["enabled"] is True
        assert client1.get_widget_info(clear_loc)["enabled"] is False
        init_status = client1.get_widget_info(status_loc)
        assert "not configured" in str(init_status["text"]).lower()
        assert init_status["properties"].get("role") == "muted"

        # Missing file fails inline validation on Apply without closing SettingsDialog.
        client1.set_text(path_loc, str(missing_xml))
        client1.process_events(rounds=2)
        missing_status = client1.get_widget_info(status_loc)
        assert "file not found" in str(missing_status["text"]).lower()
        assert missing_status["properties"].get("role") == "error"
        client1.click({"ui_id": "dialog.settings.apply_btn"})
        client1.process_events(rounds=3)
        assert any(
            d.get("ui_id") == "dialog.settings" for d in client1.get_state().get("open_dialogs", [])
        )
        assert "romraider logger.xml file not found" in _settings_footer_error_text(client1).lower()

        # Corrupt XML fails inline validation on Apply without closing SettingsDialog.
        client1.set_text(path_loc, str(broken_xml))
        client1.process_events(rounds=2)
        client1.click({"ui_id": "dialog.settings.apply_btn"})
        client1.process_events(rounds=3)
        assert any(
            d.get("ui_id") == "dialog.settings" for d in client1.get_state().get("open_dialogs", [])
        )
        assert "invalid" in _settings_footer_error_text(client1).lower()

        # Browse... selects valid logger.xml through non-native QFileDialog.
        client1.set_text(path_loc, "")
        client1.click(browse_loc, async_dispatch=True)
        client1.wait_for_modal(class_name="QFileDialog")
        client1.dialog_action("set_file", file_path=valid_xml, accept=True)
        client1.wait_for_no_modal()
        client1.wait_for_dialog(ui_id="dialog.settings", modal=False)

        staged_path = client1.get_widget_info(path_loc)
        assert staged_path["text"] == str(valid_xml)
        assert staged_path["tooltip"] == str(valid_xml)
        assert client1.get_widget_info(clear_loc)["enabled"] is True
        assert "apply to load" in str(client1.get_widget_info(status_loc)["text"]).lower()

        # Simultaneous unit_system switch to imperial + Apply while Telemetry tab is active
        # (and Connection remains unmodified invalid j2534/empty channel).
        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client1.select_combo({"ui_id": "dialog.settings.unit_system"}, data="imperial")
        client1.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        client1.click({"ui_id": "dialog.settings.apply_btn"})
        client1.wait_for_dialog_closed(ui_id="dialog.settings")

        toast = _wait_for_toast(client1, valid_xml.name)
        assert "4 params, 2 extended, 1 switch, 1 DTC" in toast

        channels1 = _ssm_channels_by_key(mcp1)
        assert {"ssm:P8", "ssm:P9", "ssm:P29", "ssm:P99", "ssm:S1"} <= set(channels1)
        assert "ssm:E1" not in channels1
        assert "ssm:E99" not in channels1
        assert channels1["ssm:P9"].get("unit") == "mph"
        assert channels1["ssm:P29"].get("unit") == "mpg"

        assert session1.stop(graceful=True, force=False) == 0
    finally:
        if session1.process.poll() is None:
            _dismiss_active_modal_if_any(session1)

    persisted1 = _read_settings_json(session1.settings_path)
    assert persisted1["logger_xml_path"] == str(valid_xml)
    assert persisted1["unit_system"] == "imperial"
    assert (persisted1.get("last_dirs") or {}).get("defs") == str(defs_dir)
    conn1 = persisted1.get("connection") or {}
    assert conn1.get("provider_id") == "j2534"
    assert conn1.get("interface") == "can"
    assert conn1.get("channel") == ""

    # Session 2: Cold restart autoloads persisted logger_xml_path in imperial units,
    # displays loaded summary on Settings -> Telemetry, and unloads cleanly via Clear.
    restart_dir = tmp_path / "restart_autoload"
    restart_overrides = json.loads(json.dumps(persisted1))
    restart_overrides["logs_dir"] = str(restart_dir / "logs")
    if isinstance(restart_overrides.get("agent"), dict):
        restart_overrides["agent"]["mcp_port"] = 0

    session2 = studio_launcher(
        case_dir=restart_dir,
        demo=False,
        no_auto_connect=True,
        settings_overrides=restart_overrides,
    )
    client2 = session2.client
    mcp2 = session2.mcp_http()
    mcp2.initialize()
    try:
        channels2 = _ssm_channels_by_key(mcp2)
        assert {"ssm:P8", "ssm:P9", "ssm:P29", "ssm:P99", "ssm:S1"} <= set(channels2)
        assert channels2["ssm:P9"].get("unit") == "mph"
        assert channels2["ssm:P29"].get("unit") == "mpg"

        client2.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client2.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client2.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        path_loc = {"ui_id": "dialog.settings.logger_xml_path"}
        clear_loc = {"ui_id": "dialog.settings.clear_logger_xml_btn"}
        status_loc = {"ui_id": "dialog.settings.logger_xml_status"}

        assert client2.get_widget_info(path_loc)["text"] == str(valid_xml)
        assert client2.get_widget_info(clear_loc)["enabled"] is True
        loaded_status = client2.get_widget_info(status_loc)
        assert loaded_status["properties"].get("role") == "ok"
        assert "4 params, 2 extended, 1 switch, 1 DTC" in str(loaded_status["text"])

        client2.click(clear_loc)
        client2.process_events(rounds=2)
        assert client2.get_widget_info(path_loc)["text"] == ""
        assert client2.get_widget_info(clear_loc)["enabled"] is False
        clear_status = client2.get_widget_info(status_loc)
        assert clear_status["properties"].get("role") == "warn"
        assert "cleared on apply" in str(clear_status["text"]).lower()

        client2.click({"ui_id": "dialog.settings.apply_btn"})
        client2.wait_for_dialog_closed(ui_id="dialog.settings")
        _wait_for_toast(client2, "Cleared RomRaider logger.xml")
        assert _ssm_channels_by_key(mcp2) == {}

        assert session2.stop(graceful=True, force=False) == 0
    finally:
        if session2.process.poll() is None:
            _dismiss_active_modal_if_any(session2)

    persisted2 = _read_settings_json(session2.settings_path)
    assert persisted2["logger_xml_path"] == ""

    # Session 3: Missing persisted logger_xml_path records a non-fatal startup warning
    # (surfaced in Settings -> Telemetry and application log) and does NOT block
    # unrelated Settings Apply (theme change on Appearance).
    session3 = studio_launcher(
        case_dir=tmp_path / "missing_autoload",
        demo=False,
        no_auto_connect=True,
        settings_overrides={
            "theme": "dark",
            "logger_xml_path": str(missing_xml),
        },
    )
    client3 = session3.client
    try:
        client3.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client3.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client3.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
        err_status = client3.get_widget_info({"ui_id": "dialog.settings.logger_xml_status"})
        assert err_status["properties"].get("role") == "error"
        assert "load error" in str(err_status["text"]).lower()

        client3.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client3.click({"ui_id": "dialog.settings.day_radio"})
        client3.click({"ui_id": "dialog.settings.apply_btn"})
        client3.wait_for_dialog_closed(ui_id="dialog.settings")
        client3.wait_for_state(
            lambda s: s.get("theme") == "day",
            description="theme switched to day despite unchanged missing logger_xml_path",
        )
        assert session3.stop(graceful=True, force=False) == 0
    finally:
        if session3.process.poll() is None:
            _dismiss_active_modal_if_any(session3)

    log3 = session3.expected_log_file.read_text(encoding="utf-8", errors="replace")
    assert "RomRaider logger.xml not found" in log3
    assert missing_xml.name in log3

    persisted3 = _read_settings_json(session3.settings_path)
    assert persisted3["theme"] == "day"
    assert persisted3["logger_xml_path"] == str(missing_xml)


def test_tools_menu_load_logger_xml_error_preservation_and_unit_reprojection(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify Tools -> Load RomRaider logger.xml..., error preservation, and unit reprojection."""
    defs_dir = tmp_path / "tools_defs"
    defs_dir.mkdir(parents=True, exist_ok=True)
    valid_xml = defs_dir / "logger_METRIC_EN.xml"
    valid_xml.write_text(_LOGGER_XML_V1, encoding="utf-8")
    broken_xml = defs_dir / "invalid_logger.xml"
    broken_xml.write_text("<not-logger/>", encoding="utf-8")

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        settings_overrides={"unit_system": "metric", "logger_xml_path": ""},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    try:
        act = _get_action_state(client, "menu.tools.load_logger_xml")
        assert act["text"] == "Load RomRaider logger.xml..."
        assert act["enabled"] is True

        # Load valid XML through Tools menu -> non-native QFileDialog.
        client.trigger_action(ui_id="menu.tools.load_logger_xml", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=valid_xml, accept=True)
        client.wait_for_no_modal()

        toast_ok = _wait_for_toast(client, valid_xml.name)
        assert "4 params, 2 extended, 1 switch, 1 DTC" in toast_ok

        metric_chs = _ssm_channels_by_key(mcp)
        assert metric_chs["ssm:P9"].get("unit") == "km/h"
        assert metric_chs["ssm:P29"].get("unit") == "L/100km"
        assert "ssm:S1" in metric_chs

        saved_valid = _read_settings_json(session.settings_path)
        assert saved_valid["logger_xml_path"] == str(valid_xml)
        assert (saved_valid.get("last_dirs") or {}).get("defs") == str(defs_dir)

        # Selecting an invalid XML surfaces an error toast without overwriting valid path or defs.
        client.trigger_action(ui_id="menu.tools.load_logger_xml", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=broken_xml, accept=True)
        client.wait_for_no_modal()
        _wait_for_toast(client, "Failed to load RomRaider logger.xml")

        saved_after_err = _read_settings_json(session.settings_path)
        assert saved_after_err["logger_xml_path"] == str(valid_xml)
        assert "ssm:P8" in _ssm_channels_by_key(mcp)

        # Switching unit_system in Settings -> Appearance re-projects offline logger.xml units.
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.settings", modal=False)
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.select_combo({"ui_id": "dialog.settings.unit_system"}, data="imperial")
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_dialog_closed(ui_id="dialog.settings")

        _wait_until(
            lambda: (
                _ssm_channels_by_key(mcp).get("ssm:P9", {}).get("unit") == "mph"
                and _ssm_channels_by_key(mcp).get("ssm:P29", {}).get("unit") == "mpg"
            ),
            timeout=8.0,
            description="offline logger.xml channels re-projected to imperial units",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_ssm_live_vs_offline_logger_xml_filtering_and_hot_reload(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify offline-vs-live SSM2 logger.xml filtering, live hot-reload, and live Clear."""
    xml_v1 = tmp_path / "ssm_v1.xml"
    xml_v2 = tmp_path / "ssm_v2.xml"
    xml_v2_offline = tmp_path / "ssm_v2_offline.xml"
    xml_v1.write_text(_LOGGER_XML_V1, encoding="utf-8")
    xml_v2.write_text(_LOGGER_XML_V2, encoding="utf-8")
    xml_v2_offline.write_text(_LOGGER_XML_V2, encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(
            rpm=2800.0,
            coolant_c=88.0,
            throttle_pct=42.0,
            vbat_v=13.9,
            vss_kmh=72.0,
        )
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=("subaru", _ECU_PACK_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides={
                "unit_system": "metric",
                "logger_xml_path": str(xml_v1),
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                    "connect_mode": "protocol",
                    "connect_target_id": "subaru.ssm.ecu",
                },
            },
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()
        try:
            # 1. Offline (disconnected): unfiltered logger.xml includes unsupported P99 and S1
            #    while ECU-specific extended params (E1/E99) wait for live ECU ID discovery.
            offline_chs = _ssm_channels_by_key(mcp)
            assert {"ssm:P8", "ssm:P9", "ssm:P29", "ssm:P99", "ssm:S1"} <= set(offline_chs)
            assert "ssm:E1" not in offline_chs
            assert "ssm:E99" not in offline_chs

            # 2. Connect live SSM2: initialized live session excludes unfiltered offline defs
            #    (P99 unsupported bit and E99 mismatched ECU ID), unlocks matched E1,
            #    and streams live ECU values.
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: _connection_mode(mcp) == "protocol",
                timeout=12.0,
                description="Studio enters protocol mode for subaru.ssm.ecu",
            )
            _wait_for_ssm_live_values(
                mcp,
                {"ssm:P8": (2800.0, 15.0), "ssm:P9": (72.0, 1.0)},
                timeout=12.0,
            )
            live_v1_chs = _ssm_channels_by_key(mcp)
            assert {"ssm:P8", "ssm:P9", "ssm:P29", "ssm:S1", "ssm:E1"} <= set(live_v1_chs)
            assert live_v1_chs["ssm:E1"].get("unit") == "C"
            assert "ssm:P99" not in live_v1_chs
            assert "ssm:E99" not in live_v1_chs

            # 3. Hot-reload logger_v2.xml while live SSM2 session is active:
            #    reconciles SsmSession.set_logger_def(), drops v1 channels without stale leaks,
            #    keeps P99 filtered out, and streams P2/P13 live values.
            client.trigger_action(ui_id="menu.tools.load_logger_xml", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=xml_v2, accept=True)
            client.wait_for_no_modal()
            _wait_for_toast(client, xml_v2.name)

            _wait_for_ssm_live_values(
                mcp,
                {"ssm:P2": (88.0, 1.0), "ssm:P13": (42.0, 1.0)},
                timeout=12.0,
            )
            live_v2_chs = _ssm_channels_by_key(mcp)
            assert {"ssm:P2", "ssm:P13"} <= set(live_v2_chs)
            assert "ssm:P99" not in live_v2_chs
            assert not ({"ssm:P8", "ssm:P9", "ssm:P29", "ssm:E1"} & set(live_v2_chs))
            active_v2_chs = _ssm_channels_by_key(mcp, only_active=True)
            assert not ({"ssm:P8", "ssm:P9", "ssm:P29"} & set(active_v2_chs))

            # 4. Clear logger.xml from Settings -> Telemetry while live SSM2 session is active.
            client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.settings", modal=False)
            client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Telemetry")
            client.click({"ui_id": "dialog.settings.clear_logger_xml_btn"})
            client.click({"ui_id": "dialog.settings.apply_btn"})
            client.wait_for_dialog_closed(ui_id="dialog.settings")
            _wait_for_toast(client, "Cleared RomRaider logger.xml")

            _wait_until(
                lambda: _ssm_channels_by_key(mcp) == {},
                timeout=8.0,
                description="live SSM channels cleared after Settings Clear",
            )
            assert _ssm_channels_by_key(mcp, only_active=True) == {}
            assert _read_settings_json(session.settings_path)["logger_xml_path"] == ""
            assert _connection_mode(mcp) == "protocol"

            # 5. Disconnect and verify offline logger.xml browsing exposes P99 again.
            client.click({"ui_id": "shell.btn.connect"})
            _wait_bus_not_busy(mcp)

            client.trigger_action(ui_id="menu.tools.load_logger_xml", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=xml_v2_offline, accept=True)
            client.wait_for_no_modal()
            _wait_for_toast(client, xml_v2_offline.name)

            reopened_offline = _ssm_channels_by_key(mcp)
            assert {"ssm:P2", "ssm:P13", "ssm:P99"} <= set(reopened_offline)
        finally:
            _dismiss_active_modal_if_any(session)
