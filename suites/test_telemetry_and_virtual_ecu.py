"""Live out-of-process E2E tests for DBC telemetry, passive CAN, and DTC Manager."""

from __future__ import annotations

import json
import math
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

_DBC_CHANNELS: dict[str, str] = {
    "engine_rpm": "dbc:telemetryframe.engine_rpm",
    "coolant_temp": "dbc:telemetryframe.coolant_temp",
    "throttle_pos": "dbc:telemetryframe.throttle_pos",
    "battery_voltage": "dbc:telemetryframe.battery_voltage",
}


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    poll_interval: float = 0.1,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _virtual_can_settings(addr: str, *, listen_only: bool) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


def _load_dbc_via_ui(session: StudioSession, dbc_path: Path) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.dbc.load_file", async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=dbc_path, accept=True)
    client.wait_for_no_modal()
    expected_toast = f"Loaded DBC {dbc_path.name}"
    client.wait_for_state(
        lambda s: any(expected_toast in str(t.get("text", "")) for t in s.get("toasts", ())),
        description=f"toast confirming {dbc_path.name} loaded",
    )


def _wait_for_dbc_values(
    mcp: McpHttpClient,
    expected: dict[str, float],
    *,
    tolerances: dict[str, float],
    timeout: float = 10.0,
) -> dict[str, Any]:
    channel_keys = list(_DBC_CHANNELS.values())
    last_values: dict[str, Any] = {}

    def _matches() -> bool:
        nonlocal last_values
        snap = _parse_tool_payload(mcp.call_tool("get_live_snapshot", {"channels": channel_keys}))
        raw_vals = snap.get("values")
        if not isinstance(raw_vals, dict):
            last_values = {}
            return False
        last_values = raw_vals
        for logical, target in expected.items():
            key = _DBC_CHANNELS[logical]
            val = raw_vals.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False
            if not math.isclose(float(val), target, abs_tol=tolerances[logical]):
                return False
        return True

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"DBC telemetry matching {expected!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for DBC values {expected!r}; last={last_values!r}"
        ) from exc
    return last_values


def test_live_dbc_telemetry_and_passive_can_zero_tx(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_dbc.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client

        _load_dbc_via_ui(session, dbc_path)
        client.click({"ui_id": "shell.btn.connect"})

        mcp = session.mcp_http()
        mcp.initialize()

        def _is_connected_passive() -> bool:
            conn = _parse_tool_payload(
                mcp.call_tool("get_dashboard_state", {"section": "connection"})
            ).get("connection")
            if not isinstance(conn, dict):
                return False
            return bool(
                conn.get("mode") == "live"
                and conn.get("transport_provider") == "e2e-virtual-can"
                and conn.get("control_active") is False
            )

        _wait_until(
            _is_connected_passive,
            timeout=10.0,
            description="live passive VirtualECU connection",
        )

        tolerances = {
            "engine_rpm": 1.0,
            "coolant_temp": 1.0,
            "throttle_pos": 0.6,
            "battery_voltage": 0.05,
        }
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 2400.0,
                "coolant_temp": 88.0,
                "throttle_pos": 35.0,
                "battery_voltage": 13.4,
            },
            tolerances=tolerances,
        )

        tree_query = client.query({"ui_id": "dock.channels.tree"}, limit=1)
        tree_matches = tree_query.get("matches", [])
        if not tree_matches or not tree_matches[0].get("visible"):
            client.trigger_action(ui_id="menu.ch.catalog")
        tree_info = client.wait_for({"ui_id": "dock.channels.tree"})
        assert tree_info.get("visible") is True
        assert client.get_widget_info({"ui_id": "dock.channels.tree"})["count"] >= 1

        ctrl.set_telemetry(
            rpm=4800.0,
            coolant_c=96.0,
            throttle_pct=72.5,
            vbat_v=14.1,
        )
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 4800.0,
                "coolant_temp": 96.0,
                "throttle_pos": 72.5,
                "battery_voltage": 14.1,
            },
            tolerances=tolerances,
        )

        snapshot = ctrl.get_stats()
        stats = snapshot["stats"]
        assert stats["can_rx_frames"] == 0, f"Passive CAN unexpectedly transmitted: {stats!r}"
        assert snapshot["tx_log"] == [], f"Passive CAN recorded TX frames: {snapshot['tx_log']!r}"


def test_dtc_manager_read_freeze_frame_and_clear_against_virtual_ecu(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client

        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.dtc")
            combo_info = client.get_widget_info({"ui_id": "dialog.dtc.session"})
            assert combo_info["count"] >= 2
            assert "OBD-II" in str(combo_info.get("current_text", ""))

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] >= 2,
                timeout=10.0,
                description="DTC table populated with >= 2 rows",
            )
            status_after_read = str(
                client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
            )
            assert "error" not in status_after_read.lower()
            assert "read" in status_after_read.lower()

            client.click({"ui_id": "dialog.dtc.freeze_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.ff_table"})["count"] >= 1,
                timeout=10.0,
                description="freeze frame table populated",
            )

            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Yes")
            client.wait_for_modal(ui_id="dialog.dtc")

            _wait_until(
                lambda: (
                    ctrl.get_stats()["dtcs"]["confirmed"] == []
                    and ctrl.get_stats()["dtcs"]["pending"] == []
                ),
                timeout=10.0,
                description="VirtualECU OBD DTCs cleared",
            )
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 0,
                timeout=10.0,
                description="DTC table cleared after clear action",
            )
            status_after_clear = str(
                client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
            )
            assert "cleared" in status_after_clear.lower()

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: (
                    "no dtcs stored"
                    in str(
                        client.get_widget_info({"ui_id": "dialog.dtc.status"}).get("text", "")
                    ).lower()
                ),
                timeout=10.0,
                description="re-read confirms no DTCs stored",
            )
            assert client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 0

            client.dialog_action("reject")
            client.wait_for_no_modal()
        finally:
            _dismiss_active_modal_if_any(session)
