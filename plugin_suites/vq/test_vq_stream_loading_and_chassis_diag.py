"""Deep E2E tests for VQ stream loading/autostart persistence (vq#408) and chassis diag (vq#409)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins" / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"


def _virtual_can_settings(addr: str, *, listen_only: bool = False) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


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


def _collect_actions_by_key(client: BridgeClient) -> dict[str, dict[str, Any]]:
    tree = client.dump_tree(scope="window", include_actions=True, max_depth=8)
    found: dict[str, dict[str, Any]] = {}

    def _walk(node: dict[str, Any]) -> None:
        for act in node.get("actions", ()):
            if isinstance(act, dict):
                key = str(act.get("action_key") or "")
                if key:
                    found[key] = act
        for child in node.get("children", ()):
            if isinstance(child, dict):
                _walk(child)

    for root in tree.get("roots", ()):
        if isinstance(root, dict):
            _walk(root)
    return found


def _open_stream_popup(client: BridgeClient) -> dict[str, Any]:
    btn_info = client.get_widget_info({"object_name": "VqStreamPillBtn"})
    geom = btn_info["geometry"]
    client.click(
        {"object_name": "VqStreamPillBtn"},
        pos=(max(4, int(geom["w"]) - 6), max(4, int(geom["h"]) // 2)),
        async_dispatch=True,
    )
    client.wait_for_state(
        lambda s: (s.get("active_popup") or {}).get("object_name") == "VqStreamMenu",
        timeout=8.0,
        description="VqStreamMenu popup opened",
    )
    return client.get_widget_info({"object_name": "VqAutostartCheckbox", "scope": "popup"})


def _close_stream_popup(client: BridgeClient) -> None:
    if (client.get_state().get("active_popup") or {}).get("object_name") == "VqStreamMenu":
        client.key_press("Escape", locator={"object_name": "VqStreamMenu", "scope": "popup"})
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            timeout=5.0,
            description="VqStreamMenu popup closed",
        )


def _click_stream_primary(client: BridgeClient) -> None:
    geom = client.get_widget_info({"object_name": "VqStreamPillBtn"})["geometry"]
    client.click(
        {"object_name": "VqStreamPillBtn"},
        pos=(max(8, int(geom["w"]) // 3), max(4, int(geom["h"]) // 2)),
    )


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    args: list[str],
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script, *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python probe failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_vq_stream_pill_loading_states_and_autostart_off_persistence(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
) -> None:
    """Verify Starting.../Stopping... busy states and Autostart OFF persistence on stream stop."""
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=20.0, cal_id="JK08A")
    server.start()
    addr = f"{server.host}:{server.port}"
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_stream_state",
                vq_stream_enabled=False,
                vq_autostart_enabled=False,
                vq_autostart_saved=False,
                vq_autostart_auto_save=False,
                vq_session_override=1,
                vq_stream_cmd_delay_s=0.35,
                clear_stream_log=True,
            )

        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(vq_plugin_dir, _ECU_PACK_DIR),
            extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
            settings_overrides=_virtual_can_settings(addr, listen_only=False),
        )
        client = session.client
        try:
            client.wait_for({"object_name": "VqStreamPillBtn", "visible_only": True})
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                    is True
                ),
                timeout=12.0,
                description="VqStreamPillBtn enabled on live CAN connect",
            )
            assert client.get_widget_info({"object_name": "VqStreamPillBtn"})["text"] == "Stream"

            # 1. Start stream with 0.9s ECU delay -> enters disabled "Starting..." busy state,
            #    disables vq.telemetry.* actions, then settles to enabled "Stop" on first 0x6F0..8.
            _click_stream_primary(client)
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text")
                    == "Starting..."
                ),
                timeout=5.0,
                description="VqStreamPillBtn entered Starting... loading state",
            )
            starting_btn = client.get_widget_info({"object_name": "VqStreamPillBtn"})
            assert starting_btn["enabled"] is False
            busy_actions = _collect_actions_by_key(client)
            for key in (
                "vq.telemetry.start",
                "vq.telemetry.stop",
                "vq.telemetry.autostart_on",
                "vq.telemetry.autostart_off",
            ):
                assert busy_actions[key]["enabled"] is False, key

            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text") == "Stop"
                    and client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                    is True
                ),
                timeout=10.0,
                description="VqStreamPillBtn settled to Stop after stream frames arrived",
            )

            # 2. Stop stream (reset delay to 0.0s so freshness timeout settles cleanly inside
            #    the 3.0s pending budget) -> enters disabled "Stopping...", then settles to "Stream"
            #    without triggering a stop timeout error in the tooltip.
            with VirtualEcuControlClient(server.host, server.port) as ctrl:
                ctrl.command("set_stream_state", vq_stream_cmd_delay_s=0.0)
            _click_stream_primary(client)
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text")
                    == "Stopping..."
                ),
                timeout=5.0,
                description="VqStreamPillBtn entered Stopping... loading state",
            )
            assert client.get_widget_info({"object_name": "VqStreamPillBtn"})["enabled"] is False
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text")
                    == "Stream"
                    and client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                    is True
                ),
                timeout=10.0,
                description="VqStreamPillBtn settled back to Stream after stop",
            )
            stop_tooltip = str(
                client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("tooltip", "")
            ).lower()
            assert "timed out waiting for telemetry stream" not in stop_tooltip, stop_tooltip

            # 3. Autostart OFF under session_override == 0 stops streaming immediately before
            #    saved=1 arrives -> UI preserves Unchecked / Off / "Disabled (stream OFF)".
            with VirtualEcuControlClient(server.host, server.port) as ctrl:
                ctrl.command(
                    "set_stream_state",
                    vq_stream_enabled=True,
                    vq_autostart_enabled=True,
                    vq_autostart_saved=True,
                    vq_autostart_auto_save=False,
                    vq_session_override=0,
                    vq_stream_cmd_delay_s=0.0,
                    clear_stream_log=True,
                )

            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"})["text"] == "Stop"
                ),
                timeout=8.0,
                description="stream active under key-on autostart (session_override == 0)",
            )
            chk_before = _open_stream_popup(client)
            assert chk_before["check_state"] == "checked"
            client.click(
                {"object_name": "VqAutostartCheckbox", "scope": "popup"},
                async_dispatch=True,
            )
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()

            # Wait for stream freshness to expire after firmware halted TX on AUTOSTART_OFF.
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"})["text"] == "Stream"
                ),
                timeout=8.0,
                description="stream stopped after AUTOSTART_OFF under session_override == 0",
            )
            chk_after = _open_stream_popup(client)
            pill_tooltip = str(
                client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("tooltip", "")
            )
            assert chk_after["check_state"] == "unchecked", chk_after
            assert chk_after["text"] == "Autostart on Key-On", chk_after
            assert "autostart on key-on: off" in pill_tooltip.lower(), pill_tooltip
            _close_stream_popup(client)

            # Disconnect clears preserved Autostart OFF back to unknown (partially_checked).
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                    is False
                ),
                timeout=8.0,
                description="VqStreamPillBtn disabled after disconnect",
            )
            disc_tooltip = str(
                client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("tooltip", "")
            ).lower()
            assert "autostart on key-on: unknown" in disc_tooltip, disc_tooltip

            # Reconnect without stream frames -> checkbox is back to unknown (partially_checked).
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                    is True
                ),
                timeout=12.0,
                description="VqStreamPillBtn re-enabled after reconnect",
            )
            chk_reconnected = _open_stream_popup(client)
            assert chk_reconnected["check_state"] == "partially_checked", chk_reconnected
            _close_stream_popup(client)
        finally:
            if session.process.poll() is None:
                session.client.dismiss_all_dialogs()
    finally:
        server.stop()


_CHASSIS_E2E_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig

vq_dir, ecu_pack_dir, addr = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert load_dir_plugin(
    host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
).state == "loaded"

diag_ext = next(p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics")
svc_prov = host.service_actions.get("nulz.vq.service_actions")
targets = {t.target_id: t for t in diag_ext.diagnostic_targets()}
protocols = {p.protocol_id: p for p in host.protocols.providers()}
can_prov = host.transports.get("e2e-virtual-can")
kline_prov = host.transports.get("e2e-virtual-kline")
assert can_prov is not None and kline_prov is not None and svc_prov is not None

out = {
    "target_ids": sorted(targets),
    "chassis_protocol_ids": sorted(pid for pid in protocols if "chassis" in pid),
    "total_actions": len(svc_prov.actions()),
}

def _open_can(target_id):
    t = targets[target_id]
    p = protocols[t.protocol_id]
    cfg = TransportConfig(
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        channel=addr,
        bitrate=500000,
        listen_only=False,
    )
    conn = can_prov.open(cfg)
    sess = p.create_session(conn, **dict(t.protocol_options))
    sess.open()
    return conn, sess

def _open_kline(target_id):
    t = targets[target_id]
    p = protocols[t.protocol_id]
    cfg = TransportConfig(
        provider_id="e2e-virtual-kline",
        interface="kline",
        channel=addr,
        bitrate=10400,
        listen_only=False,
    )
    conn = kline_prov.open(cfg)
    sess = p.create_session(conn, **dict(t.protocol_options))
    sess.open()
    return conn, sess

def _run_step(sess, aid, op, params):
    if op == "start":
        return svc_prov.start_action(sess, aid, params, confirmed=True)
    if op == "update":
        return svc_prov.update_action(sess, aid, params)
    if op == "poll":
        return svc_prov.poll_action(sess, aid)
    if op == "stop":
        return svc_prov.stop_action(sess, aid)
    raise ValueError(op)

# 1. CAN chassis Live Data + DTC read/clear across AWD and ABS.
can_live = {}
for tid, want_keys in (
    ("nissan.vq.awd", ["awd:ets_solenoid_a", "awd:wheel_speed_fr_kmh", "awd:parking_brake_sw"]),
    (
        "nissan.vq.abs",
        [
            "abs:wheel_speed_fl_kmh",
            "abs:steering_angle_deg",
            "abs:brake_pressure_bar",
            "abs:stop_lamp_sw",
        ],
    ),
):
    conn, sess = _open_can(tid)
    try:
        params = sess.discover_parameters()
        sess.select_parameters(want_keys)
        vals = sess.poll_once().values
        dtcs_before = [d.code for d in sess.read_dtcs()]
        sess.clear_dtcs()
        dtcs_after = [d.code for d in sess.read_dtcs()]
        can_live[tid] = {
            "discovered": len(params),
            "vals": {k: round(float(v), 3) for k, v in vals.items()},
            "dtcs_before": dtcs_before,
            "dtcs_after": dtcs_after,
        }
    finally:
        sess.close()
        conn.close()
out["can_live"] = can_live

# 2. CAN chassis Service Actions: AWD, ABS, TCM 7AT, 4WAS, EPS SpecB.
svc_results = {}
can_action_runs = [
    (
        "nissan.vq.awd",
        "nissan.vq.awd.at.ets_solenoid",
        [("start", {"current_a": 1.2}), ("update", {"current_a": 1.6}), ("stop", {})],
    ),
    ("nissan.vq.awd", "nissan.vq.awd.ws.oil_deterioration_reset", [("start", {}), ("poll", {})]),
    ("nissan.vq.abs", "nissan.vq.abs.ws.st_angle_adjust", [("start", {})]),
    ("nissan.vq.abs", "nissan.vq.abs.ws.decel_g_cal", [("start", {})]),
    (
        "nissan.vq.abs",
        "nissan.vq.abs.ws.roller_bench_mode",
        [("start", {"activate": True}), ("poll", {})],
    ),
    (
        "nissan.vq.tcm_can",
        "nissan.vq.tcm_can.ws.g_sensor_calibration",
        [("start", {}), ("poll", {})],
    ),
    (
        "nissan.vq.4was_main",
        "nissan.vq.4was_main.at.self_diagnostic_mode",
        [("start", {}), ("stop", {})],
    ),
    ("nissan.vq.eps", "nissan.vq.eps.ws.st_angle_adjust", [("start", {}), ("poll", {})]),
]
for tid, aid, steps in can_action_runs:
    conn, sess = _open_can(tid)
    try:
        svc_results[aid] = [_run_step(sess, aid, op, params).status for op, params in steps]
    finally:
        sess.close()
        conn.close()
out["can_svc"] = svc_results

# 3. K-Line chassis Live Data (0xAC batch) + DTC read/clear + all 6 K-Line Service Actions.
kline_live = {}
kline_svc = {}
kline_action_runs = [
    (
        "nissan.vq.awd_kline",
        "nissan.vq.awd_kline.at.ets_solenoid",
        [("start", {"current_a": 1.0}), ("update", {"current_a": 1.5}), ("stop", {})],
    ),
    (
        "nissan.vq.awd_kline",
        "nissan.vq.awd_kline.ws.ets_air_bleeding",
        [("start", {}), ("stop", {})],
    ),
    (
        "nissan.vq.abs_kline",
        "nissan.vq.abs_kline.ws.st_angle_adjust",
        [("start", {}), ("stop", {})],
    ),
    ("nissan.vq.abs_kline", "nissan.vq.abs_kline.ws.decel_g_cal", [("start", {}), ("stop", {})]),
    ("nissan.vq.abs_kline", "nissan.vq.abs_kline.ws.side_g_cal", [("start", {}), ("stop", {})]),
    ("nissan.vq.abs_kline", "nissan.vq.abs_kline.ws.press_sen_cal", [("start", {}), ("stop", {})]),
]
for tid, want_keys in (
    ("nissan.vq.awd_kline", ["awd:ets_solenoid_a", "awd:wheel_speed_fr_kmh", "awd:ets_tets_kgm"]),
    (
        "nissan.vq.abs_kline",
        ["abs:wheel_speed_fl_kmh", "abs:brake_pressure_bar", "abs:stop_lamp_sw"],
    ),
):
    conn, sess = _open_kline(tid)
    try:
        params = sess.discover_parameters()
        sess.select_parameters(want_keys)
        vals = sess.poll_once().values
        dtcs_before = [d.code for d in sess.read_dtcs()]
        sess.clear_dtcs()
        dtcs_after = [d.code for d in sess.read_dtcs()]
        kline_live[tid] = {
            "discovered": len(params),
            "vals": {k: round(float(v), 3) for k, v in vals.items()},
            "dtcs_before": dtcs_before,
            "dtcs_after": dtcs_after,
        }
    finally:
        sess.close()
        conn.close()
for tid, aid, steps in kline_action_runs:
    conn, sess = _open_kline(tid)
    try:
        kline_svc[aid] = [_run_step(sess, aid, op, params).status for op, params in steps]
    finally:
        sess.close()
        conn.close()
out["kline_live"] = kline_live
out["kline_svc"] = kline_svc
print(json.dumps(out))
"""

_CHASSIS_EDGE_PROBE_SCRIPT = r"""
import json, sys, time
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import ProtocolError, TransportConfig
from nulz_studio_sdk.isotp_errors import IsoTpTimeoutError

vq_dir, ecu_pack_dir, addr = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert load_dir_plugin(
    host, ecu_pack_dir, disabled=frozenset(), enabled=frozenset({"nulz.e2e.ecu_pack"})
).state == "loaded"
diag_ext = next(p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics")
svc_prov = host.service_actions.get("nulz.vq.service_actions")
targets = {t.target_id: t for t in diag_ext.diagnostic_targets()}
protocols = {p.protocol_id: p for p in host.protocols.providers()}
can_prov = host.transports.get("e2e-virtual-can")
kline_prov = host.transports.get("e2e-virtual-kline")

def _open_can(tid):
    cfg = TransportConfig(
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        channel=addr,
        bitrate=500000,
        listen_only=False,
    )
    c = can_prov.open(cfg)
    s = protocols["nissan-chassis-can"].create_session(c, **dict(targets[tid].protocol_options))
    s.open()
    return c, s

def _open_kl(tid):
    cfg = TransportConfig(
        provider_id="e2e-virtual-kline",
        interface="kline",
        channel=addr,
        bitrate=10400,
        listen_only=False,
    )
    c = kline_prov.open(cfg)
    s = protocols["nissan-chassis-kline"].create_session(c, **dict(targets[tid].protocol_options))
    s.open()
    return c, s

out = {}

# 1. Fail-fast on absent CAN 4WAS Front (0x701/0x721) and absent K-Line ABS (0x28).
conn, sess = _open_can("nissan.vq.4was_front")
try:
    t0 = time.monotonic()
    err = ""
    cause_err = ""
    try:
        sess.read_dtcs()
    except ProtocolError as exc:
        err = type(exc).__name__
        cause_err = type(exc.__cause__).__name__ if exc.__cause__ is not None else ""
        assert isinstance(exc.__cause__, IsoTpTimeoutError), repr(exc.__cause__)
    out["can_absent_err"] = err
    out["can_absent_cause"] = cause_err
    out["can_absent_elapsed_s"] = round(time.monotonic() - t0, 3)
finally:
    sess.close()
    conn.close()

conn, sess = _open_kl("nissan.vq.abs_kline")
try:
    t0 = time.monotonic()
    err = ""
    try:
        sess.read_dtcs()
    except ProtocolError as exc:
        err = type(exc).__name__
    out["kline_absent_err"] = err
    out["kline_absent_elapsed_s"] = round(time.monotonic() - t0, 3)
finally:
    sess.close()
    conn.close()

# 2. Fail-closed bitmap gate on AWD CAN + NRC 0x11 bitmap bank 0 gate on ABS CAN
#    + K-Line required DID gate (0x1101 omitted).
conn, sess = _open_can("nissan.vq.awd")
try:
    err = ""
    try:
        svc_prov.start_action(
            sess, "nissan.vq.awd.at.ets_solenoid", {"current_a": 1.0}, confirmed=True
        )
    except ProtocolError as exc:
        err = str(exc)
    out["can_bitmap_gate_err"] = err
finally:
    sess.close()
    conn.close()

conn, sess = _open_can("nissan.vq.abs")
try:
    err = ""
    try:
        svc_prov.start_action(sess, "nissan.vq.abs.ws.st_angle_adjust", {}, confirmed=True)
    except ProtocolError as exc:
        err = str(exc)
    out["abs_bank0_nrc11_err"] = err
finally:
    sess.close()
    conn.close()

conn, sess = _open_kl("nissan.vq.awd_kline")
try:
    err = ""
    try:
        svc_prov.start_action(sess, "nissan.vq.awd_kline.ws.ets_air_bleeding", {}, confirmed=True)
    except ProtocolError as exc:
        err = str(exc)
    out["kline_did_gate_err"] = err
    # Also verify K-Line 0xAC drop falls back to single 0x22 polling.
    sess.select_parameters(["awd:ets_solenoid_a", "awd:ets_tets_kgm"])
    vals = sess.poll_once().values
    out["kline_fallback_vals"] = {k: round(float(v), 3) for k, v in vals.items()}
finally:
    sess.close()
    conn.close()

# 3. EPS SpecA (SID 0x31 RID 0x01) fallback when 0x30 LID 0x16 is not advertised.
conn, sess = _open_can("nissan.vq.eps")
try:
    r_start = svc_prov.start_action(sess, "nissan.vq.eps.ws.st_angle_adjust", {}, confirmed=True)
    r_poll = svc_prov.poll_action(sess, "nissan.vq.eps.ws.st_angle_adjust")
    out["eps_speca_wire_mode"] = (r_start.values or {}).get("wire_mode")
    out["eps_speca_statuses"] = [r_start.status, r_poll.status]
finally:
    sess.close()
    conn.close()

print(json.dumps(out))
"""


def test_vq_chassis_13_targets_live_data_14_service_actions_and_fail_fast(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify all 13 VQ targets, 4 chassis live data profiles, 14 actions, and fail-fast gates."""
    if studio_bin is not None:
        pytest.skip("Direct chassis protocol/service-action E2E probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    addr = f"{server.host}:{server.port}"
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command("set_chassis_state", module="nissan.vq.awd", dtcs=[[0x5802, 0x60]])
            ctrl.command("set_chassis_state", module="nissan.vq.abs", dtcs=[[0x5101, 0x60]])
            ctrl.command("set_chassis_state", module="nissan.vq.awd_kline", dtcs=[[0x5804, 0x60]])
            ctrl.command("set_chassis_state", module="nissan.vq.abs_kline", dtcs=[[0x5104, 0x60]])

        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _CHASSIS_E2E_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_DIR), addr],
        )

        assert len(data["target_ids"]) == 27
        assert "nissan.vq.meter_early" in data["target_ids"]
        assert not any("srs" in tid or "airbag" in tid for tid in data["target_ids"])
        assert data["chassis_protocol_ids"] == ["nissan-chassis-can", "nissan-chassis-kline"]
        assert data["total_actions"] == 89

        # Live Data values & DTC scan/clear verified across CAN AWD/ABS and K-Line AWD/ABS.
        awd_can = data["can_live"]["nissan.vq.awd"]
        assert awd_can["discovered"] >= 11
        assert awd_can["vals"]["awd:ets_solenoid_a"] == pytest.approx(1.10, abs=0.02)
        assert awd_can["vals"]["awd:wheel_speed_fr_kmh"] == pytest.approx(60.0, abs=0.1)
        assert awd_can["vals"]["awd:parking_brake_sw"] == 1.0
        assert awd_can["dtcs_before"] == ["C1802"]
        assert awd_can["dtcs_after"] == []

        abs_can = data["can_live"]["nissan.vq.abs"]
        assert abs_can["discovered"] >= 13
        assert abs_can["vals"]["abs:wheel_speed_fl_kmh"] == pytest.approx(60.0, abs=0.1)
        assert abs_can["vals"]["abs:steering_angle_deg"] == pytest.approx(15.0, abs=0.2)
        assert abs_can["vals"]["abs:brake_pressure_bar"] == pytest.approx(6.51, abs=0.05)
        assert abs_can["vals"]["abs:stop_lamp_sw"] == 1.0
        assert abs_can["dtcs_before"] == ["C1101"]
        assert abs_can["dtcs_after"] == []

        awd_kl = data["kline_live"]["nissan.vq.awd_kline"]
        assert awd_kl["vals"]["awd:ets_solenoid_a"] == pytest.approx(0.90, abs=0.02)
        assert awd_kl["vals"]["awd:ets_tets_kgm"] == pytest.approx(10.0, abs=0.1)
        assert awd_kl["dtcs_before"] == ["C1804"]
        assert awd_kl["dtcs_after"] == []

        abs_kl = data["kline_live"]["nissan.vq.abs_kline"]
        assert abs_kl["vals"]["abs:wheel_speed_fl_kmh"] == pytest.approx(60.0, abs=0.1)
        assert abs_kl["vals"]["abs:brake_pressure_bar"] == pytest.approx(6.51, abs=0.05)
        assert abs_kl["dtcs_before"] == ["C1104"]
        assert abs_kl["dtcs_after"] == []

        # All 14 chassis Service Actions executed cleanly (8 CAN + 6 K-Line).
        assert data["can_svc"] == {
            "nissan.vq.awd.at.ets_solenoid": ["running", "running", "stopped"],
            "nissan.vq.awd.ws.oil_deterioration_reset": ["running", "completed"],
            "nissan.vq.abs.ws.st_angle_adjust": ["completed"],
            "nissan.vq.abs.ws.decel_g_cal": ["completed"],
            "nissan.vq.abs.ws.roller_bench_mode": ["running", "completed"],
            "nissan.vq.tcm_can.ws.g_sensor_calibration": ["running", "completed"],
            "nissan.vq.4was_main.at.self_diagnostic_mode": ["running", "stopped"],
            "nissan.vq.eps.ws.st_angle_adjust": ["running", "completed"],
        }
        assert data["kline_svc"] == {
            "nissan.vq.awd_kline.at.ets_solenoid": ["running", "running", "stopped"],
            "nissan.vq.awd_kline.ws.ets_air_bleeding": ["running", "stopped"],
            "nissan.vq.abs_kline.ws.st_angle_adjust": ["running", "stopped"],
            "nissan.vq.abs_kline.ws.decel_g_cal": ["running", "stopped"],
            "nissan.vq.abs_kline.ws.side_g_cal": ["running", "stopped"],
            "nissan.vq.abs_kline.ws.press_sen_cal": ["running", "stopped"],
        }

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            pdu_logs = ctrl.get_stats()["chassis_pdu_logs"]
            assert "3001203C" in pdu_logs["awd"]
            assert "300111" in pdu_logs["awd"]
            assert "310400" in pdu_logs["awd"]
            assert "31230001" in pdu_logs["abs"]
            assert "310100" in pdu_logs["tcm_can"]
            assert "300120" in pdu_logs["4was_main"]
            assert "301600" in pdu_logs["eps"] and "301601" in pdu_logs["eps"]

            # Reconfigure for Part 2: absent modules (fail-fast), bitmap/DID fail-closed gates,
            # K-Line 0xAC drop fallback, and EPS SpecA (SID 0x31 RID 0x01).
            ctrl.command(
                "set_chassis_state", module="nissan.vq.4was_front", absent=True, clear_logs=True
            )
            ctrl.command(
                "set_chassis_state", module="nissan.vq.abs_kline", absent=True, clear_logs=True
            )
            ctrl.command(
                "set_chassis_state", module="nissan.vq.awd", disabled_lids=[0x01], clear_logs=True
            )
            ctrl.command(
                "set_chassis_state",
                module="nissan.vq.abs",
                reject_bitmap_bank0=True,
                clear_logs=True,
            )
            ctrl.command(
                "set_chassis_state",
                module="nissan.vq.awd_kline",
                omit_dids=[0x1101],
                drop_0xac=True,
                clear_logs=True,
            )
            ctrl.command(
                "set_chassis_state", module="nissan.vq.eps", eps_spec_mode="spec_a", clear_logs=True
            )

        edge = _run_studio_python_json(
            studio_dir,
            studio_python,
            _CHASSIS_EDGE_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_DIR), addr],
        )
        assert edge["can_absent_err"] == "ProtocolError", edge
        assert edge["can_absent_cause"] == "IsoTpTimeoutError", edge
        assert edge["can_absent_elapsed_s"] < 4.0, edge
        assert edge["kline_absent_err"] == "KwpKlineTimeoutError", edge
        assert edge["kline_absent_elapsed_s"] < 5.0, edge
        assert edge["can_bitmap_gate_err"] != ""
        assert edge["abs_bank0_nrc11_err"] != ""
        assert edge["kline_did_gate_err"] != ""
        assert edge["kline_fallback_vals"]["awd:ets_solenoid_a"] == pytest.approx(0.90, abs=0.02)
        assert edge["kline_fallback_vals"]["awd:ets_tets_kgm"] == pytest.approx(10.0, abs=0.1)
        assert edge["eps_speca_wire_mode"] == "sid31_rid01"
        assert edge["eps_speca_statuses"] == ["running", "completed"]

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            edge_logs = ctrl.get_stats()["chassis_pdu_logs"]
            # Fail-closed gates must NOT transmit actuation frames 30 01 20, 30 03, or 30 01 00 00.
            assert not any(p.startswith("300120") for p in edge_logs["awd"]), edge_logs["awd"]
            assert not any(p.startswith("3003") for p in edge_logs["abs"]), edge_logs["abs"]
            assert not any(p.startswith("300100") for p in edge_logs["awd_kline"]), edge_logs[
                "awd_kline"
            ]
            assert "310100" in edge_logs["eps"] and "310101" in edge_logs["eps"]
    finally:
        server.stop()
