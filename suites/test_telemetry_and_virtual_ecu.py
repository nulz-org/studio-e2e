"""Live out-of-process E2E tests for DBC telemetry, passive CAN, and DTC Manager."""

from __future__ import annotations

import json
import math
import socket
import textwrap
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from suites.test_coverage_gaps_deep import (
    _ANALYTICS_UNSET_ENV,
    _PostHogCaptureServer,
    _run_studio_python_json,
)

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
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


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
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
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
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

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

            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)


def _reserve_refused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_connection_state(mcp: McpHttpClient) -> dict[str, Any]:
    conn = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "connection"})).get(
        "connection"
    )
    return conn if isinstance(conn, dict) else {}


def test_source_lifecycle_zero_phantom_disconnects_and_protocol_tracking(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify source lifecycle analytics, zero phantom disconnects, and protocol tracking."""
    replay_csv = tmp_path / "lifecycle_replay.csv"
    replay_csv.write_text(
        "time_s,engine_rpm\n0.0,1000.0\n0.5,1800.0\n1.0,2600.0\n",
        encoding="utf-8",
    )
    closed_port = _reserve_refused_port()

    capture = _PostHogCaptureServer()
    capture.start()
    try:
        telemetry_env = {
            "NULZ_TELEMETRY": "1",
            "NULZ_TELEMETRY_HOST": capture.url,
            "NULZ_TELEMETRY_PUBLIC_API_KEY": "phc_e2e_test_key",
        }

        # Phase 1: Failed connect -> adapter switch -> Replay open+close -> shutdown.
        # Must emit source_connect_failed + replay_opened and ZERO phantom source_disconnected.
        session1 = studio_launcher(
            case_dir=tmp_path / "lifecycle_phase1",
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            unset_env=_ANALYTICS_UNSET_ENV,
            extra_env=telemetry_env,
            settings_overrides=_virtual_can_settings(
                f"127.0.0.1:{closed_port}",
                listen_only=False,
            ),
        )
        try:
            c1 = session1.client
            mcp1 = session1.mcp_http()
            mcp1.initialize()

            c1.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _get_connection_state(mcp1).get("source_state") == "error"
                    and c1.get_state().get("live_bus_active") is False
                    and c1.get_state().get("retiring_live_workers") == 0
                ),
                timeout=10.0,
                description="failed connect transitions cleanly to error with no live worker",
            )

            # Switch adapter in Connection Settings after the failed attempt.
            c1.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
            c1.wait_for_dialog(ui_id="dialog.settings", modal=False)
            c1.select_combo({"ui_id": "dialog.settings.provider"}, data="python-can")
            c1.set_text({"ui_id": "dialog.settings.channel"}, "PCAN_USBBUS1")
            c1.click({"ui_id": "dialog.settings.apply_btn"})
            c1.wait_for_dialog_closed(ui_id="dialog.settings")

            # Open and close Replay cleanly via MCP + toolbar toggle.
            _parse_tool_payload(
                mcp1.call_tool(
                    "control_replay",
                    {"action": "open", "path": str(replay_csv), "paused": True},
                )
            )
            _wait_until(
                lambda: _get_connection_state(mcp1).get("mode") == "replay",
                timeout=10.0,
                description="replay mode active",
            )
            c1.click({"ui_id": "shell.btn.replay"})
            _wait_until(
                lambda: _get_connection_state(mcp1).get("mode") == "idle",
                timeout=10.0,
                description="replay closed back to idle",
            )
        finally:
            _dismiss_active_modal_if_any(session1)
        assert session1.stop(graceful=True, force=True) == 0

        _wait_until(
            lambda: any(ev.get("event") == "app_closed" for ev in capture.snapshot_events()),
            timeout=10.0,
            description="Phase 1 PostHog batch flushed through app_closed",
        )
        phase1_events = capture.snapshot_events()
        phase1_count = len(phase1_events)

        p1_connect_started = [
            ev.get("properties", {})
            for ev in phase1_events
            if ev.get("event") == "source_connect_started"
        ]
        p1_connect_failed = [
            ev.get("properties", {})
            for ev in phase1_events
            if ev.get("event") == "source_connect_failed"
        ]
        p1_disconnected = [
            ev.get("properties", {})
            for ev in phase1_events
            if ev.get("event") == "source_disconnected"
        ]
        p1_replay_opened = [
            ev.get("properties", {}) for ev in phase1_events if ev.get("event") == "replay_opened"
        ]

        assert len(p1_connect_started) == 1, f"Unexpected connect_started: {p1_connect_started!r}"
        assert len(p1_connect_failed) == 1, f"Unexpected connect_failed: {p1_connect_failed!r}"
        err_kind_1 = str(p1_connect_failed[0].get("error_kind") or "")
        assert err_kind_1 and err_kind_1 != "none", p1_connect_failed[0]
        assert len(p1_replay_opened) == 1, f"Expected replay_opened once: {p1_replay_opened!r}"
        assert p1_disconnected == [], (
            f"Phantom source_disconnected emitted in Phase 1: {p1_disconnected!r}"
        )

        # Phase 2: Live OBD-II protocol connect -> clean user disconnect -> reconnect ->
        # VirtualEcuProcess runtime drop. Verify accurate protocol ("obd2", not "custom"),
        # reason="user" vs reason="error" with error_kind, and zero retiring workers.
        ecu = VirtualEcuProcess(broadcast_hz=10.0)
        ecu.start()
        try:
            session2 = studio_launcher(
                case_dir=tmp_path / "lifecycle_phase2",
                demo=False,
                no_auto_connect=True,
                extra_plugin_dirs=(_ECU_PACK_DIR,),
                extra_enabled_plugins=(_ECU_PACK_ID,),
                unset_env=_ANALYTICS_UNSET_ENV,
                extra_env={**telemetry_env, "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
                settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
            )
            try:
                c2 = session2.client
                mcp2 = session2.mcp_http()
                mcp2.initialize()

                # Connect OBD-II live polling and verify clean user disconnect.
                c2.trigger_action(text="OBD-II Standard (Engine)")
                _wait_until(
                    lambda: (
                        _get_connection_state(mcp2).get("mode") == "protocol"
                        and _get_connection_state(mcp2).get("source_state") == "connected"
                    ),
                    timeout=12.0,
                    description="OBD-II live polling connected",
                )
                c2.click({"ui_id": "shell.btn.connect"})
                _wait_until(
                    lambda: (
                        _get_connection_state(mcp2).get("mode") == "idle"
                        and c2.get_state().get("live_bus_active") is False
                        and c2.get_state().get("retiring_live_workers") == 0
                    ),
                    timeout=10.0,
                    description="OBD-II live polling disconnected cleanly by user",
                )

                # Reconnect OBD-II live polling, then stop VirtualEcuProcess to force runtime drop.
                c2.trigger_action(text="OBD-II Standard (Engine)")
                _wait_until(
                    lambda: (
                        _get_connection_state(mcp2).get("mode") == "protocol"
                        and _get_connection_state(mcp2).get("source_state") == "connected"
                    ),
                    timeout=12.0,
                    description="OBD-II live polling reconnected before ECU drop",
                )
                ecu.stop()
                _wait_until(
                    lambda: (
                        _get_connection_state(mcp2).get("source_state") == "error"
                        and c2.get_state().get("live_bus_active") is False
                        and c2.get_state().get("retiring_live_workers") == 0
                    ),
                    timeout=15.0,
                    description="runtime ECU drop transitions to error with zero retiring workers",
                )
            finally:
                _dismiss_active_modal_if_any(session2)
            assert session2.stop(graceful=True, force=True) == 0
        finally:
            ecu.stop()

        _wait_until(
            lambda: any(
                ev.get("event") == "app_closed" for ev in capture.snapshot_events()[phase1_count:]
            ),
            timeout=10.0,
            description="Phase 2 PostHog batch flushed through app_closed",
        )
        phase2_events = capture.snapshot_events()[phase1_count:]

        p2_failed = [
            ev.get("properties", {})
            for ev in phase2_events
            if ev.get("event") == "source_connect_failed"
        ]
        p2_connected = [
            ev.get("properties", {})
            for ev in phase2_events
            if ev.get("event") == "source_connected"
        ]
        p2_disconnected = [
            ev.get("properties", {})
            for ev in phase2_events
            if ev.get("event") == "source_disconnected"
        ]

        assert p2_failed == [], f"Runtime drop misclassified as connect_failed: {p2_failed!r}"
        assert len(p2_connected) == 2, f"Expected 2 source_connected events: {p2_connected!r}"
        assert all(p.get("protocol") == "obd2" for p in p2_connected), p2_connected
        assert len(p2_disconnected) == 2, (
            f"Expected exactly 2 source_disconnected events (user + error): {p2_disconnected!r}"
        )
        assert p2_disconnected[0].get("protocol") == "obd2"
        assert p2_disconnected[0].get("reason") == "user"
        assert "error_kind" not in p2_disconnected[0]
        assert p2_disconnected[1].get("protocol") == "obd2"
        assert p2_disconnected[1].get("reason") == "error"
        assert str(p2_disconnected[1].get("error_kind") or "").strip() != ""
    finally:
        capture.stop()

    if studio_bin is not None:
        return

    # Lightweight headless probe verifying clear_source_worker_handles() and official_provider_ids.
    probe_dir = tmp_path / "probe_ctrl"
    probe_dir.mkdir(parents=True, exist_ok=True)
    script = textwrap.dedent(
        f"""\
        import json
        import time
        from pathlib import Path

        from nulz import analytics, controller
        from nulz.inbox import WorkerExited
        from nulz.sources import SourceStatus
        from nulz.transport.base import (
            TransportCapabilities,
            TransportConfig,
            TransportError,
            TransportProvider,
        )

        class _FailingProvider(TransportProvider):
            provider_id = "sm2"
            display_name = "SM2 Failing"
            capabilities = TransportCapabilities(can_frames=True)

            def supported_interfaces(self):
                return ("can",)

            def live_can_interfaces(self):
                return ("can",)

            def default_config(self):
                return TransportConfig(provider_id="sm2", interface="can", channel="SM2:0")

            def open(self, config):
                raise TransportError("no scanmatik device found")

        class _DummyThread:
            def start(self):
                pass

            def is_alive(self):
                return True

        probe_settings = Path({str(probe_dir)!r}) / "settings.json"
        ctrl = controller.DashboardController(settings_path=probe_settings)
        try:
            ctrl.transport_registry.register(_FailingProvider())
            ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can")
            for _ in range(200):
                ctrl.pump()
                if ctrl.source_state == "error":
                    break
                time.sleep(0.01)
            ctrl.pump()
            after_fail = {{
                "worker_none": ctrl.worker is None,
                "control_requests_none": ctrl.control_requests is None,
                "stop_event_none": ctrl.stop_event is None,
                "port_none": ctrl.active_source_port is None,
            }}

            ctrl.thread_factory = lambda **_kw: _DummyThread()
            ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can")
            port = ctrl.active_source_port
            assert port is not None
            port.post(SourceStatus("connected", "sm2:can:SM2:0", at=1.0))
            ctrl.pump()
            port.post(WorkerExited(at=2.0, detail="OSError: read failed", error_kind="io_error"))
            ctrl.pump()
            after_exit = {{
                "worker_none": ctrl.worker is None,
                "control_requests_none": ctrl.control_requests is None,
                "stop_event_none": ctrl.stop_event is None,
                "port_none": ctrl.active_source_port is None,
            }}
        finally:
            ctrl.request_close()
            ctrl.wait_background(2.0)

        official = sorted(analytics.official_provider_ids())
        sanitized = {{
            pid: analytics.sanitize_provider_id(pid)
            for pid in ("obd2", "uds", "ssm", "dbc-can", "universal", "vendor.third_party")
        }}
        print(json.dumps({{
            "after_fail": after_fail,
            "after_exit": after_exit,
            "official": official,
            "sanitized": sanitized,
        }}))
        """
    )
    probe = _run_studio_python_json(studio_dir, studio_python, script)
    assert probe["after_fail"] == {
        "worker_none": True,
        "control_requests_none": True,
        "stop_event_none": True,
        "port_none": True,
    }
    assert probe["after_exit"] == {
        "worker_none": True,
        "control_requests_none": True,
        "stop_event_none": True,
        "port_none": True,
    }
    assert {"obd2", "uds", "ssm", "dbc-can", "universal"} <= set(probe["official"])
    assert probe["sanitized"] == {
        "obd2": "obd2",
        "uds": "uds",
        "ssm": "ssm",
        "dbc-can": "dbc-can",
        "universal": "universal",
        "vendor.third_party": "custom",
    }
