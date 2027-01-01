"""E2E coverage for nulz.vq v1.10.0 (API v1.3): stream UI, NCS ECM live polling, and Watch v2."""

from __future__ import annotations

import json
import re
import sys
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq.test_vq_rom_diagnostics_flash_mcp import (
    _parse_mcp_json,
    _run_studio_python_json,
    _virtual_can_settings,
)
from plugin_suites.vq.test_vq_telemetry_presets_events import _wait_for_live_values, _wait_until
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_DIR = _ECU_PACK_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_AUDIO_SPY_ID = "e2e.vq_audio_spy"
_AUDIO_SPY_ENV = "NULZ_E2E_VQ_AUDIO_AUDIT"
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")

_AUDIO_SPY_SOURCE = '''"""API v1.3 spy plugin recording window.audio.play() cues to JSONL."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from nulz_studio_sdk import PluginManifest

_LOCK = threading.Lock()


def _write_cue(cue: str) -> None:
    raw = os.environ.get("NULZ_E2E_VQ_AUDIO_AUDIT", "").strip()
    if not raw:
        return
    path = Path(raw)
    line = json.dumps({"cue": cue, "ts": time.monotonic()}, separators=(",", ":")) + "\\n"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()


class VqAudioSpyPlugin:
    manifest = PluginManifest(
        plugin_id="e2e.vq_audio_spy",
        name="E2E VQ Audio Spy",
        version="1.0.0",
        api_version="1.3",
        description="Records audio cue names played through window.audio.play().",
        capabilities=(),
        default_enabled=True,
    )

    def register_core(self, ctx: Any) -> None:
        del ctx

    def register_ui(self, ctx: Any) -> None:
        audio = getattr(ctx.window, "audio", None)
        orig_play = getattr(audio, "play", None) if audio is not None else None
        if audio is None or not callable(orig_play):
            return

        def _spy_play(cue: str, **kwargs: Any) -> bool:
            _write_cue(str(cue))
            return bool(orig_play(cue, **kwargs))

        audio.play = _spy_play

        def _cleanup() -> None:
            audio.play = orig_play

        ctx.add_cleanup(_cleanup)


def create_plugin() -> VqAudioSpyPlugin:
    return VqAudioSpyPlugin()
'''


def _write_audio_spy_plugin(root: Path) -> Path:
    plugin_dir = root / _AUDIO_SPY_ID
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_AUDIO_SPY_ID}"\n'
        'name = "E2E VQ Audio Spy"\n'
        'version = "1.0.0"\n'
        'api_version = "1.3"\n'
        'entrypoint = "plugin:create_plugin"\n'
        "capabilities = []\n"
        "default_enabled = true\n"
        "requires_restart_on_toggle = false\n",
        encoding="utf-8",
    )
    (plugin_dir / "plugin.py").write_text(_AUDIO_SPY_SOURCE, encoding="utf-8")
    return root


def _read_audio_cues(path: Path) -> list[str]:
    if not path.is_file():
        return []
    cues: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        item = json.loads(line)
        cues.append(str(item["cue"]))
    return cues


def _collect_actions_by_key(client: BridgeClient) -> dict[str, dict[str, Any]]:
    tree = client.dump_tree(scope="window", max_depth=12, include_actions=True)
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
        client.key_press(
            "Escape",
            locator={"object_name": "VqStreamMenu", "scope": "popup"},
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            timeout=5.0,
            description="VqStreamMenu popup closed",
        )


def _assert_no_raw_hex(text: str) -> None:
    assert _HEX_RE.search(text) is None, f"Unexpected raw hex leaked into UI text: {text!r}"


def _assert_autostart_confirm_modal(modal: dict[str, Any], action_verb: str) -> None:
    """Verify Autostart EEPROM confirmation QMessageBox across OSes (macOS HIG omits title)."""
    expected_title = f"{action_verb} VQ Telemetry Autostart"
    title = str(modal.get("title", ""))
    if sys.platform == "darwin":
        assert title in {"", expected_title}
    else:
        assert expected_title in title
    text = str(modal.get("text", ""))
    assert f"{action_verb} automatic telemetry streaming" in text
    assert "EEPROM" in text


def test_vq_stream_toolbar_popup_ecu_menu_and_audio_cues(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify PluginToolBar_vq, VqStreamPillBtn, VqStreamMenu/Checkbox, ECU menu, and audio cues."""
    spy_root = _write_audio_spy_plugin(tmp_path / "spy_plugins")
    audio_audit = tmp_path / "audio_cues.jsonl"

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=20.0, cal_id="JK08A")
    server.start()
    addr = f"{server.host}:{server.port}"
    try:
        # Part A: Disconnected -> Read-Only (listen_only=True) with live 0x6F0..0x6F8 broadcast.
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_stream_state",
                vq_stream_enabled=True,
                vq_autostart_enabled=False,
                vq_autostart_saved=True,
                clear_stream_log=True,
            )

        ro_session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(vq_plugin_dir, _ECU_PACK_DIR, spy_root),
            extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID, _AUDIO_SPY_ID),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": addr,
                _AUDIO_SPY_ENV: str(audio_audit),
            },
            settings_overrides=_virtual_can_settings(addr, listen_only=True),
        )
        try:
            ro_client = ro_session.client
            ro_mcp = ro_session.mcp_http()
            ro_mcp.initialize()

            tb_info = ro_client.wait_for({"object_name": "PluginToolBar_vq", "visible_only": True})
            assert tb_info["ui_id"] == "shell.toolbar.plugin.vq"

            pill_disc = ro_client.wait_for({"object_name": "VqStreamPillBtn", "visible_only": True})
            assert pill_disc["enabled"] is False
            assert pill_disc["text"] == "Stream"
            _assert_no_raw_hex(str(pill_disc["tooltip"]))

            disc_actions = _collect_actions_by_key(ro_client)
            for key in (
                "vq.telemetry.start",
                "vq.telemetry.stop",
                "vq.telemetry.autostart_on",
                "vq.telemetry.autostart_off",
            ):
                assert key in disc_actions, f"Missing ECU submenu action {key!r}"
                assert disc_actions[key]["enabled"] is False

            # Connect in listen_only=True -> live 0x6F0..0x6F8 puts split button into Read-Only.
            ro_client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _parse_mcp_json(
                        ro_mcp.call_tool("get_dashboard_state", {"section": "connection"})
                    )
                    .get("connection", {})
                    .get("mode")
                    == "live"
                ),
                timeout=10.0,
                description="listen-only live connection",
            )
            _wait_until(
                lambda: (
                    ro_client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text")
                    == "Read-Only"
                ),
                timeout=8.0,
                description="VqStreamPillBtn enters Read-Only on listen-only stream",
            )
            pill_ro = ro_client.get_widget_info({"object_name": "VqStreamPillBtn"})
            assert pill_ro["enabled"] is False
            assert "Read-Only" in str(pill_ro["tooltip"])
            assert "Listen-Only" in str(pill_ro["tooltip"])
            _assert_no_raw_hex(str(pill_ro["tooltip"]))

            ro_actions = _collect_actions_by_key(ro_client)
            for key in (
                "vq.telemetry.start",
                "vq.telemetry.stop",
                "vq.telemetry.autostart_on",
                "vq.telemetry.autostart_off",
            ):
                assert ro_actions[key]["enabled"] is False
        finally:
            ro_session.stop(force=True)

        # Part B: Active TX (listen_only=False) starting with stream OFF -> full UI lifecycle.
        if audio_audit.exists():
            audio_audit.unlink()
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_stream_state",
                vq_stream_enabled=False,
                vq_autostart_enabled=False,
                vq_autostart_saved=True,
                clear_stream_log=True,
            )

        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(vq_plugin_dir, _ECU_PACK_DIR, spy_root),
            extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID, _AUDIO_SPY_ID),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": addr,
                _AUDIO_SPY_ENV: str(audio_audit),
            },
            settings_overrides=_virtual_can_settings(addr, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            client.click({"ui_id": "shell.btn.connect"})
            _wait_until(
                lambda: (
                    _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
                    .get("connection", {})
                    .get("control_active")
                    is True
                ),
                timeout=10.0,
                description="active TX VirtualHitachi connection",
            )
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("enabled")
                ),
                timeout=8.0,
                description="VqStreamPillBtn enabled in active TX mode",
            )

            pill_off = client.get_widget_info({"object_name": "VqStreamPillBtn"})
            assert pill_off["text"] == "Stream"
            _assert_no_raw_hex(str(pill_off["tooltip"]))

            acts_off = _collect_actions_by_key(client)
            assert acts_off["vq.telemetry.start"]["enabled"] is True
            assert acts_off["vq.telemetry.stop"]["enabled"] is False
            assert acts_off["vq.telemetry.autostart_on"]["enabled"] is True
            assert acts_off["vq.telemetry.autostart_off"]["enabled"] is True

            # 1. Popup with stream OFF -> PartiallyChecked ("Unknown (stream OFF)").
            cb_off = _open_stream_popup(client)
            assert cb_off["enabled"] is True
            assert cb_off["check_state"] == "partially_checked"
            assert "Unknown (stream OFF)" in str(cb_off["tooltip"])
            _close_stream_popup(client)

            # 2. Click main half of split VqStreamPillBtn -> Start Stream (0x6FF 01...4BB0).
            geom = pill_off["geometry"]
            client.click(
                {"object_name": "VqStreamPillBtn"},
                pos=(max(8, (int(geom["w"]) - 18) // 2), max(4, int(geom["h"]) // 2)),
            )
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text") == "Stop"
                ),
                timeout=8.0,
                description="VqStreamPillBtn switches to Stop after stream starts",
            )
            stats_started = ctrl.get_stats()
            assert stats_started["vq_stream_enabled"] is True
            assert [row["payload_hex"] for row in stats_started["stream_cmd_log"]] == [
                "0100000000004BB0"
            ]
            _wait_until(
                lambda: "stream_start" in _read_audio_cues(audio_audit),
                timeout=5.0,
                description="stream_start audio cue played",
            )

            acts_on = _collect_actions_by_key(client)
            assert acts_on["vq.telemetry.start"]["enabled"] is False
            assert acts_on["vq.telemetry.stop"]["enabled"] is True

            # Wait for status frame 0x6F8 so autostart_enabled transitions from Unknown to Off.
            _wait_until(
                lambda: (
                    "Autostart on Key-On: Off"
                    in str(
                        client.get_widget_info({"object_name": "VqStreamPillBtn"}).get(
                            "tooltip", ""
                        )
                    )
                ),
                timeout=8.0,
                description="VqStreamPillBtn tooltip reflects 0x6F8 Autostart Off",
            )

            # 3. Popup with stream ON & autostart OFF -> Unchecked; cancel EEPROM confirm -> no TX.
            cb_unchecked = _open_stream_popup(client)
            assert cb_unchecked["check_state"] == "unchecked"
            assert "Autostart on Key-On: Off" in str(cb_unchecked["tooltip"])

            client.click(
                {"object_name": "VqAutostartCheckbox", "scope": "popup"},
                async_dispatch=True,
            )
            modal_cancel = client.wait_for_modal(class_name="QMessageBox")
            _assert_autostart_confirm_modal(modal_cancel, "Enable")
            client.dialog_action("button", button="No")
            client.wait_for_no_modal()
            assert len(ctrl.get_stats()["stream_cmd_log"]) == 1
            assert ctrl.get_stats()["vq_autostart_enabled"] is False

            # 4. Confirm EEPROM dialog -> 0x6FF 0301...6AA1 -> Checked + Saved.
            cb_again = _open_stream_popup(client)
            assert cb_again["check_state"] == "unchecked"
            client.click(
                {"object_name": "VqAutostartCheckbox", "scope": "popup"},
                async_dispatch=True,
            )
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()

            _wait_until(
                lambda: (
                    "Autostart on Key-On: Saved"
                    in str(
                        client.get_widget_info({"object_name": "VqStreamPillBtn"}).get(
                            "tooltip", ""
                        )
                    )
                ),
                timeout=8.0,
                description="VqStreamPillBtn tooltip reflects Autostart Saved",
            )
            cb_checked = _open_stream_popup(client)
            assert cb_checked["check_state"] == "checked"
            assert "Autostart on Key-On: Saved" in str(cb_checked["tooltip"])
            _close_stream_popup(client)

            # 5. Disable Autostart via ECU -> VQ CAN Telemetry submenu + EEPROM confirmation.
            client.trigger_action(action_key="vq.telemetry.autostart_off", async_dispatch=True)
            modal_dis = client.wait_for_modal(class_name="QMessageBox")
            _assert_autostart_confirm_modal(modal_dis, "Disable")
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()

            _wait_until(
                lambda: (
                    "Autostart on Key-On: Off"
                    in str(
                        client.get_widget_info({"object_name": "VqStreamPillBtn"}).get(
                            "tooltip", ""
                        )
                    )
                ),
                timeout=8.0,
                description="VqStreamPillBtn tooltip reflects Autostart Off",
            )
            cb_reunchecked = _open_stream_popup(client)
            assert cb_reunchecked["check_state"] == "unchecked"
            _close_stream_popup(client)

            # 6. Stop Stream via ECU submenu -> freshness timeout returns to Stream + stream_stop.
            client.trigger_action(action_key="vq.telemetry.stop")
            _wait_until(
                lambda: ctrl.get_stats()["vq_stream_enabled"] is False,
                timeout=5.0,
                description="simulator received 0x6FF Stop command",
            )
            _wait_until(
                lambda: (
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("text")
                    == "Stream"
                ),
                timeout=8.0,
                description="VqStreamPillBtn returns to Stream after 2s freshness timeout",
            )
            _wait_until(
                lambda: "stream_stop" in _read_audio_cues(audio_audit),
                timeout=5.0,
                description="stream_stop audio cue played",
            )

            cb_back_partial = _open_stream_popup(client)
            assert cb_back_partial["check_state"] == "partially_checked"
            _close_stream_popup(client)

            acts_final = _collect_actions_by_key(client)
            assert acts_final["vq.telemetry.start"]["enabled"] is True
            assert acts_final["vq.telemetry.stop"]["enabled"] is False

            final_log = [row["payload_hex"] for row in ctrl.get_stats()["stream_cmd_log"]]
            assert final_log == [
                "0100000000004BB0",
                "0301000000006AA1",
                "030000000000C0F0",
                "0200000000008550",
            ]
            cues = _read_audio_cues(audio_audit)
            assert cues.index("stream_start") < cues.index("stream_stop")
    finally:
        server.stop()


def test_vq_ecm_protocol_mode_live_polling_and_stream_pill_gating(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
) -> None:
    """Verify out-of-process nissan.vq.ecm protocol live polling and VqStreamPillBtn gating."""
    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    addr = f"{server.host}:{server.port}"
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command(
                "set_vq_state",
                rpm=2650.0,
                coolant_c=89.0,
                vbat_v=14.0,
                maf_total_gs=19.25,
                load_pct=45.0,
            )
            ctrl.command(
                "set_ncs_state",
                nats_locked=False,
                enforce_c0_nrc80=True,
                jdm_unadvertised_dids=True,
            )

        proto_settings = _virtual_can_settings(addr, listen_only=False)
        proto_settings["connection"]["connect_mode"] = "protocol"
        proto_settings["connection"]["connect_target_id"] = "nissan.vq.ecm"

        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(vq_plugin_dir, _ECU_PACK_DIR),
            extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": addr},
            settings_overrides=proto_settings,
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        client.click({"ui_id": "shell.btn.connect"})
        _wait_until(
            lambda: (
                _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
                .get("connection", {})
                .get("mode")
                == "protocol"
            ),
            timeout=12.0,
            description="Studio enters protocol mode for nissan.vq.ecm",
        )

        # Live Nissan NCS polling (including JDM unadvertised 0x1209/0x1117) populates ncs:* values.
        _wait_for_live_values(
            mcp,
            {
                "ncs:rpm": (2650.0, 15.0),
                "ncs:coolant": (89.0, 1.0),
                "ncs:maf_total": (19.25, 0.2),
                "ncs:calculated_load": (45.0, 1.0),
            },
            timeout=12.0,
        )

        # Stream toolbar controls must remain fail-closed in protocol mode.
        _wait_until(
            lambda: (
                "Switch connection to Raw CAN"
                in str(
                    client.get_widget_info({"object_name": "VqStreamPillBtn"}).get("tooltip", "")
                )
            ),
            timeout=8.0,
            description="VqStreamPillBtn tooltip explains Raw CAN requirement in protocol mode",
        )
        pill_proto = client.get_widget_info({"object_name": "VqStreamPillBtn"})
        assert pill_proto["enabled"] is False
        assert pill_proto["text"] == "Stream"
        _assert_no_raw_hex(str(pill_proto["tooltip"]))

        proto_actions = _collect_actions_by_key(client)
        for key in (
            "vq.telemetry.start",
            "vq.telemetry.stop",
            "vq.telemetry.autostart_on",
            "vq.telemetry.autostart_off",
        ):
            assert proto_actions[key]["enabled"] is False
    finally:
        server.stop()


_NCS_ECM_PROBE_SCRIPT = r"""
import json, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz_studio_sdk import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

can_prov = host.transports.get("e2e-virtual-can")
ncs_proto = host.protocols.get("nissan_ncs")
diag_ext = next(
    (p for p in host.diagnostics.providers() if p.provider_id == "nulz.vq.diagnostics"),
    None,
)
assert can_prov is not None and ncs_proto is not None and diag_ext is not None

targets_live_polling = {
    t.target_id: bool(t.supports_live_polling) for t in diag_ext.diagnostic_targets()
}
reset_modes = [list(item) for item in ncs_proto.supported_reset_modes()]

cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    ctrl.command(
        "set_vq_state",
        rpm=2200.0,
        coolant_c=88.0,
        vbat_v=14.0,
        maf_total_gs=18.5,
        load_pct=42.0,
        stft_b1=3.0,
        stft_b2=-2.0,
        ltft_b1=1.0,
        ltft_b2=-1.0,
        exhaust_cvtc_b1=12.0,
        exhaust_cvtc_b2=12.5,
        exhaust_cvtc_target=15.0,
    )
    ctrl.command(
        "set_ncs_state",
        nats_locked=False,
        enforce_c0_nrc80=True,
        jdm_unadvertised_dids=True,
        ltv_af_adj_b1=0.02,
        ltv_af_adj_b2=-0.01,
        ws_ign_timing_offset=2,
        ws_idle_rpm_offset=25.0,
    )
    ctrl.set_dtcs(ecm_dtcs=[[0x0300, 0x60]])

    # Session 1: default_poll_keys (38), direct poll + unsupported DID cache + S3 NRC 0x80 +
    # cooperative stop + VIN CRC-16/X-25 + probe_capabilities + LTV + reset.
    sess = ncs_proto.create_session(can_conn, tester_present_interval_s=30.0)
    sess.open()
    try:
        polls_watch_flag = bool(getattr(sess, "_polls_dynamic_watch_in_poll_once", False))
        ram_win_explicit_default = bool(getattr(sess, "_ram_window_explicit", True))
        default_keys = list(sess.default_poll_keys())

        # Direct poll with one unsupported DID (0x118A) -> caches unsupported DID.
        sess.select_parameters(
            [
                "ncs:rpm",
                "ncs:coolant",
                "ncs:maf_total",
                "ncs:calculated_load",
                "ncs:etc_stuck_count_b1",
            ]
        )
        sess.fast_poll_mode = "direct"
        sample_direct = sess.poll_once(timeout_s=2.0)
        unsupported_cached = 0x118A in sess._unsupported_dids

        # S3 timeout -> NRC 0x80 -> single-retry recovery re-enters 0xC0.
        ctrl.command("simulate_s3_timeout")
        sample_direct_s3 = sess.poll_once(timeout_s=2.0)
        session_after_direct_s3 = ctrl.get_stats()["session"]

        # Cooperative stop_event exits poll_once immediately with empty values.
        sess.request_stop()
        sample_stopped = sess.poll_once(timeout_s=2.0)
        sess.clear_stop()

        # discover_parameters() succeeds under NATS lock and recovers from S3 NRC 0x80.
        ctrl.command("set_ncs_state", nats_locked=True)
        ctrl.command("simulate_s3_timeout")
        discovered = sess.discover_parameters(timeout_s=2.0)
        discovered_keys = sorted(p.key for p in discovered)
        filtered_defaults = list(sess.default_poll_keys())
        caps_locked = dict(sess.probe_capabilities(timeout_s=2.0))

        # Unlock NATS, trigger S3 timeout, verify probe_capabilities() recovers all rows.
        ctrl.command("set_ncs_state", nats_locked=False)
        ctrl.command("simulate_s3_timeout")
        caps_unlocked = dict(sess.probe_capabilities(timeout_s=2.0))

        # VIN CRC-16/X-25: unprogrammed blank slots (0x00, 0xFF, 0x20+0000/FFFF),
        # corrupted blank slot, programmed valid OK, and corrupted CRC MISMATCH.
        ctrl.command("set_ncs_state", vin_record_hex="00" * 19)
        info_blank_00 = sess.read_ecu_info(timeout_s=2.0)
        ctrl.command("set_ncs_state", vin_record_hex="FF" * 19)
        info_blank_ff = sess.read_ecu_info(timeout_s=2.0)
        ctrl.command("set_ncs_state", vin_record_hex=("20" * 17) + "0000")
        info_blank_sp_00 = sess.read_ecu_info(timeout_s=2.0)
        ctrl.command("set_ncs_state", vin_record_hex=("20" * 17) + "FFFF")
        info_blank_sp_ff = sess.read_ecu_info(timeout_s=2.0)
        ctrl.command("set_ncs_state", vin_record_hex=("00" * 17) + "1234")
        info_blank_corrupt = sess.read_ecu_info(timeout_s=2.0)

        sess.nissan_write_vin("JN1BV7AR7EM680111")
        info_ok = sess.read_ecu_info(timeout_s=2.0)
        ctrl.command("set_ncs_state", corrupt_vin_crc=True)
        info_bad = sess.read_ecu_info(timeout_s=2.0)

        # Resilient LTV with S3 timeout recovery.
        ctrl.command("simulate_s3_timeout")
        ltv = sess.read_learning_table_values(timeout_s=2.0)

        # perform_ecu_reset(mode="learned") clears ECM DTCs via 0x14 FF 00.
        dtcs_before_reset = int(ctrl.get_stats()["ecm_dtc_count"])
        reset_msg = sess.perform_ecu_reset(mode="learned", timeout_s=2.0)
        dtcs_after_reset = int(ctrl.get_stats()["ecm_dtc_count"])
    finally:
        sess.close()

    # Session 2: DDDI failure cleanup + per-signature tracking + S3 NRC 0x80 DDDI recovery.
    sess2 = ncs_proto.create_session(can_conn, tester_present_interval_s=30.0)
    sess2.open()
    try:
        sess2.select_parameters(["ncs:rpm", "ncs:coolant", "ncs:etc_stuck_count_b1"])
        sess2.fast_poll_mode = "auto"
        # Cycle 1: 0x118A causes DDDI 21 E0 NRC -> cleans up LID, does NOT poison _dddi_supported,
        # falls back to direct and caches 0x118A in _unsupported_dids.
        dddi_cycle1 = sess2.poll_once(timeout_s=2.0)
        lid_after_c1 = sess2._nissan_active_lid
        ecu_lid_after_c1 = bool(ctrl.get_stats()["ncs_dyn_lid_active"])
        dddi_sup_after_c1 = sess2._dddi_supported
        unsupported_after_c1 = 0x118A in sess2._unsupported_dids

        # Cycle 2: 0x118A trimmed -> DDDI succeeds and sets _dddi_supported=True.
        dddi_cycle2 = sess2.poll_once(timeout_s=2.0)
        dddi_sup_after_c2 = sess2._dddi_supported
        ecu_lid_after_c2 = bool(ctrl.get_stats()["ncs_dyn_lid_active"])

        # Explicit fast_poll_mode="dddi" recovers from S3 NRC 0x80.
        sess2.select_parameters(["ncs:rpm", "ncs:coolant"])
        sess2.fast_poll_mode = "dddi"
        ctrl.command("simulate_s3_timeout")
        dddi_after_s3 = sess2.poll_once(timeout_s=2.0)
        session_after_dddi_s3 = ctrl.get_stats()["session"]
    finally:
        sess2.close()

payload = {
    "targets_live_polling": targets_live_polling,
    "reset_modes": reset_modes,
    "polls_watch_flag": polls_watch_flag,
    "ram_win_explicit_default": ram_win_explicit_default,
    "default_keys": default_keys,
    "sample_direct": dict(sample_direct.values),
    "sample_direct_logparams": dict(sample_direct.logparam_values),
    "unsupported_cached": unsupported_cached,
    "sample_direct_s3": dict(sample_direct_s3.values),
    "session_after_direct_s3": session_after_direct_s3,
    "sample_stopped": dict(sample_stopped.values),
    "discovered_keys": discovered_keys,
    "filtered_defaults": filtered_defaults,
    "caps_locked": caps_locked,
    "caps_unlocked": caps_unlocked,
    "info_blank_00_crc": info_blank_00.extra.get("VIN CRC-16/X-25", ""),
    "info_blank_ff_crc": info_blank_ff.extra.get("VIN CRC-16/X-25", ""),
    "info_blank_sp_00_crc": info_blank_sp_00.extra.get("VIN CRC-16/X-25", ""),
    "info_blank_sp_ff_crc": info_blank_sp_ff.extra.get("VIN CRC-16/X-25", ""),
    "info_blank_corrupt_crc": info_blank_corrupt.extra.get("VIN CRC-16/X-25", ""),
    "info_ok_vin": info_ok.vin,
    "info_ok_crc": info_ok.extra.get("VIN CRC-16/X-25", ""),
    "info_bad_crc": info_bad.extra.get("VIN CRC-16/X-25", ""),
    "ltv": ltv,
    "dtcs_before_reset": dtcs_before_reset,
    "dtcs_after_reset": dtcs_after_reset,
    "reset_msg": reset_msg,
    "dddi_cycle1": dict(dddi_cycle1.values),
    "lid_after_c1": lid_after_c1,
    "ecu_lid_after_c1": ecu_lid_after_c1,
    "dddi_sup_after_c1": dddi_sup_after_c1,
    "unsupported_after_c1": unsupported_after_c1,
    "dddi_cycle2": dict(dddi_cycle2.values),
    "dddi_sup_after_c2": dddi_sup_after_c2,
    "ecu_lid_after_c2": ecu_lid_after_c2,
    "dddi_after_s3": dict(dddi_after_s3.values),
    "session_after_dddi_s3": session_after_dddi_s3,
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def test_vq_ecm_ncs_live_polling_s3_recovery_ltv_vin_crc_and_capabilities(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify nissan.vq.ecm live polling, discovery, S3 NRC 0x80 recovery, VIN CRC, caps, LTV."""
    if studio_bin is not None:
        pytest.skip("Direct NissanNcsSession E2E probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _NCS_ECM_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
            timeout=90.0,
        )
    finally:
        server.stop()

    t_live = data["targets_live_polling"]
    for live_tid in (
        "nissan.vq.ecm",
        "nissan.vq.awd",
        "nissan.vq.abs",
        "nissan.vq.tcm_kline",
        "nissan.vq.awd_kline",
        "nissan.vq.abs_kline",
        "nissan.vq.hvac",
        "nissan.vq.tpms",
        "nissan.vq.auto_drive_pos",
        "nissan.vq.ikey",
        "nissan.vq.afs",
        "nissan.vq.headlamp_levelizer",
        "nissan.vq.sonar",
    ):
        assert t_live[live_tid] is True, f"Expected supports_live_polling=True on {live_tid}"
    for non_poll_tid in (
        "nissan.vq.tcm_can",
        "nissan.vq.meter",
        "nissan.vq.meter_early",
        "nissan.vq.bcm",
        "nissan.vq.ipdm",
        "nissan.vq.4was_main",
        "nissan.vq.4was_front",
        "nissan.vq.eps",
        "nissan.vq.avm",
        "nissan.vq.multi_av",
        "nissan.vq.icc",
        "nissan.vq.laser_radar",
        "nissan.vq.precrash_seatbelt",
        "nissan.vq.convertible_roof",
    ):
        assert t_live[non_poll_tid] is False, (
            f"Expected supports_live_polling=False on {non_poll_tid}"
        )

    assert data["reset_modes"] == [["learned", "Clear DTCs / Diagnostic Memory"]]
    assert data["polls_watch_flag"] is True
    assert data["ram_win_explicit_default"] is False

    assert len(data["default_keys"]) == 38
    for expected_key in (
        "ncs:rpm",
        "ncs:coolant",
        "ncs:exhaust_cvtc_target",
        "ncs:maf_total",
        "ncs:calculated_load",
        "ncs:mil_distance",
    ):
        assert expected_key in data["default_keys"]

    assert data["sample_direct"]["ncs:rpm"] == pytest.approx(2200.0, abs=15.0)
    assert data["sample_direct"]["ncs:coolant"] == pytest.approx(88.0, abs=1.0)
    assert data["sample_direct"]["ncs:maf_total"] == pytest.approx(18.5, abs=0.2)
    assert data["sample_direct"]["ncs:calculated_load"] == pytest.approx(42.0, abs=1.0)
    assert data["sample_direct_logparams"]["P8"] == pytest.approx(2200.0, abs=15.0)
    assert data["unsupported_cached"] is True

    assert data["session_after_direct_s3"] == 0xC0
    assert data["sample_direct_s3"]["ncs:rpm"] == pytest.approx(2200.0, abs=15.0)
    assert data["sample_stopped"] == {}

    # Discovery includes JDM unadvertised DIDs even while NATS-locked and filters out unsupported.
    for unadv_key in (
        "ncs:exhaust_cvtc_target",
        "ncs:maf_total",
        "ncs:calculated_load",
        "ncs:mil_distance",
    ):
        assert unadv_key in data["discovered_keys"]
    assert "ncs:etc_stuck_count_b1" not in data["discovered_keys"]
    assert len(data["filtered_defaults"]) == 38

    assert data["caps_locked"]["NATS Gate"] == "Locked (NRC 0x22)"
    caps = data["caps_unlocked"]
    assert caps["NATS Gate"] == "Unlocked"
    for did_hex in ("0x1117", "0x1166", "0x1203", "0x1209"):
        assert did_hex in caps["Unadvertised DIDs Probed"], caps
    assert "0x05" in caps["Active Tests (0x30)"]
    assert "0x01" in caps["Routines Start (0x31)"]
    assert "0x01" in caps["Routines Stop (0x32)"]
    assert "4 LIDs" in caps["Work Support (0x3B)"]

    assert data["info_blank_00_crc"] == "Not programmed"
    assert data["info_blank_ff_crc"] == "Not programmed"
    assert data["info_blank_sp_00_crc"] == "Not programmed"
    assert data["info_blank_sp_ff_crc"] == "Not programmed"
    assert data["info_blank_corrupt_crc"] == "0x3412 (MISMATCH)"
    assert data["info_ok_vin"] == "JN1BV7AR7EM680111"
    assert "(OK)" in data["info_ok_crc"]
    assert "(MISMATCH)" in data["info_bad_crc"]

    ltv = data["ltv"]
    assert ltv["protocol_id"] == "nissan_ncs"
    assert ltv["note"] == ""
    band_labels = {row["band_label"] for row in ltv["af_bands"]}
    assert band_labels == {
        "Short-Term Fuel Trim Bank 1",
        "Short-Term Fuel Trim Bank 2",
        "Long-Term Fuel Trim Bank 1",
        "Long-Term Fuel Trim Bank 2",
    }
    summary_labels = {row["label"] for row in ltv["summary_fields"]}
    assert {
        "A/F Sensor Adjustment Bank 1",
        "Work Support Ignition Timing Offset",
        "Work Support Target Idle RPM Offset",
        "Coolant Temperature",
        "Battery Voltage",
    }.issubset(summary_labels)

    assert data["dtcs_before_reset"] == 1
    assert data["dtcs_after_reset"] == 0
    assert "0x14" in str(data["reset_msg"])

    # DDDI failure cleanup + per-signature recovery + S3 NRC 0x80 recovery.
    assert data["dddi_cycle1"]["ncs:rpm"] == pytest.approx(2200.0, abs=15.0)
    assert data["lid_after_c1"] is None
    assert data["ecu_lid_after_c1"] is False
    assert data["dddi_sup_after_c1"] is not False
    assert data["unsupported_after_c1"] is True

    assert data["dddi_cycle2"]["ncs:rpm"] == pytest.approx(2200.0, abs=15.0)
    assert data["dddi_sup_after_c2"] is True
    assert data["ecu_lid_after_c2"] is True
    assert data["session_after_dddi_s3"] == 0xC0
    assert data["dddi_after_s3"]["ncs:rpm"] == pytest.approx(2200.0, abs=15.0)


_WATCH_V2_PROBE_SCRIPT = r"""
import json, sys, time
from pathlib import Path
from nulz import controller as dashboard_controller
from nulz import settings as dashboard_settings
from nulz.inbox import Inbox
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin
from nulz.telemetry._watch_helpers import ControllerCanWatchConnection
from nulz_studio_sdk import TransportConfig
from nulz_telemetry import ChannelDef, DynamicBinding, DynamicSignalDef, EnumCodec
from lab.virtual_ecu.client import VirtualEcuControlClient

vq_dir = Path(sys.argv[1])
ecu_pack_dir = Path(sys.argv[2])
addr = sys.argv[3]

host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
assert load_dir_plugin(host, vq_dir, disabled=frozenset()).state == "loaded"
assert (
    load_dir_plugin(
        host,
        ecu_pack_dir,
        disabled=frozenset(),
        enabled=frozenset({"nulz.e2e.ecu_pack"}),
    ).state
    == "loaded"
)

can_prov = host.transports.get("e2e-virtual-can")
ncs_proto = host.protocols.get("nissan_ncs")
watch_v3 = host.dynamic_watch.get("vq.watch_v3")
ncs_watch = host.dynamic_watch.get("nissan.ncs_0x2c")
assert can_prov is not None and ncs_proto is not None
assert watch_v3 is not None and ncs_watch is not None

# 1. Dynamic Watch v2 provider metadata, 9 profiles, and 11-char Hitachi ID normalization.
ncs_profiles = [
    {
        "profile_id": p.profile_id,
        "display_name": p.display_name,
        "ecu_identity": dict(p.ecu_identity),
    }
    for p in ncs_watch.list_ecu_profiles()
]
v3_profiles = [p.profile_id for p in watch_v3.list_ecu_profiles()]

eleven_char_probes = [
    ("7mfk", {"part_number": "1JK08A00000", "mcu": "SH7058"}),
    ("jk00c", {"ecu_id": "1JK00C00000", "mcu": "SH7058"}),
    ("jk00d", {"part_number": "1JK00D00000"}),
    ("jk71b", {"ecu_id": "1JK71B00000"}),
    ("jk75c", {"part_number": "1JK75C00000"}),
    ("jk78c", {"ecu_id": "1JK78C00000"}),
    ("1nd", {"part_number": "11ND0A00000", "mcu": "SH7059"}),
    ("1me3b", {"ecu_id": "11ME3B00000", "mcu": "SH7059"}),
    ("1ek7a", {"rom_id": "23710-1EK7A", "mcu": "SH7059"}),
]
norm_results = {}
for expected_layout, ident in eleven_char_probes:
    cat = ncs_watch.catalog_for(ident)
    norm_results[expected_layout] = None if cat is None else cat.catalog_id
mcu_mismatch_7mfk = ncs_watch.catalog_for({"layout": "7mfk", "mcu": "SH7059"}) is None
mcu_mismatch_1me3b = ncs_watch.catalog_for({"part_number": "11ME3B00000", "mcu": "SH7058"}) is None

# 2. Real DashboardController + ControllerCanWatchConnection 0.025s paced send_can_batch,
#    live 0x6F8 echo confirmation revision bump, 0x6F9 model decoding, and clear/disconnect.
cat_7mfk = watch_v3.catalog_for({"part_number": "1JK08A00000", "mcu": "SH7058"})
assert cat_7mfk is not None
v3_sh7059_rejected = watch_v3.catalog_for({"part_number": "11ME3B00000", "mcu": "SH7059"}) is None
by_key_7mfk = {sig.channel.key: sig for sig in cat_7mfk.signals}
plan_v3 = watch_v3.plan(
    [by_key_7mfk["alpha_n_flow"], by_key_7mfk["calculated_load"]],
    divider=2,
)

with VirtualEcuControlClient.from_addr(addr) as ctrl:
    ctrl.command("set_stream_state", vq_stream_enabled=True, clear_stream_log=True)
    ctrl.command("set_ram_bytes", addr=0xFFFF1170, data_hex="4D")
    ctrl.command("set_ram_bytes", addr=0xFFFF413E, data_hex="80")

    dc = dashboard_controller.DashboardController(
        settings=dashboard_settings.Settings(),
        inbox=Inbox(),
        plugin_host=host,
    )
    try:
        assert dc.start_pcan(
            addr,
            provider_id="e2e-virtual-can",
            interface="virtual-can",
            listen_only=False,
        )
        conn_end = time.monotonic() + 5.0
        while dc.source_state != "connected" and time.monotonic() < conn_end:
            dc.pump()
            time.sleep(0.01)
        assert dc.source_state == "connected", dc.source_state

        watch_conn = ControllerCanWatchConnection(dc)
        st_v3 = watch_v3.apply(watch_conn, plan_v3)
        rev_after_apply = watch_v3.revision

        wait_end = time.monotonic() + 5.0
        while time.monotonic() < wait_end:
            dc.pump()
            st_now = watch_v3.status()
            if (
                st_now.confirmed
                and "watch:alpha_n_flow" in dc.model.values
                and "watch:calculated_load" in dc.model.values
            ):
                break
            time.sleep(0.01)

        v3_confirmed_after_echo = watch_v3.status().confirmed
        rev_after_echo = watch_v3.revision
        v3_model_values = {
            "alpha_n_flow": dc.model.values.get("watch:alpha_n_flow"),
            "calculated_load": dc.model.values.get("watch:calculated_load"),
        }
        v3_cmd_log = ctrl.get_stats()["watch_cmd_log"]

        watch_v3.clear(watch_conn)
        clear_end = time.monotonic() + 5.0
        while time.monotonic() < clear_end:
            dc.pump()
            if not ctrl.get_stats()["watch_active"]:
                break
            time.sleep(0.01)
        v3_ecu_cleared = not ctrl.get_stats()["watch_active"]

        dc.stop_source()
        assert dc.drain_until_idle(timeout=5.0)
    finally:
        dc.close(timeout=5.0)

    rev_before_disc = watch_v3.revision
    watch_v3.on_bus_disconnected()
    v3_after_disc = (
        watch_v3.status().active,
        watch_v3.status().confirmed,
        watch_v3.revision > rev_before_disc,
    )

    # Disable broadcast stream before direct ISO-TP NCS session tests.
    ctrl.command("set_stream_state", vq_stream_enabled=False)

# 3. Live SH7059 1ME3B session: DDDI / 0x2C / 0x23_fb watch isolation + enum codec + S3 loss.
cfg = TransportConfig(
    provider_id="e2e-virtual-can",
    interface="virtual-can",
    channel=addr,
    bitrate=500000,
    listen_only=False,
)
with VirtualEcuControlClient.from_addr(addr) as ctrl, can_prov.open(cfg) as can_conn:
    ctrl.command("set_vq_state", rpm=2500.0, coolant_c=90.0)
    ctrl.command("set_ncs_state", nats_locked=False, enforce_c0_nrc80=True)
    ctrl.command("set_ram_bytes", addr=0xFFFE8079, data_hex="8C")  # 140 - 50 = 90 C
    ctrl.command("set_ram_bytes", addr=0xFFFE81D7, data_hex="02")

    sent_0x2c_frames = []
    orig_send = can_conn.send_frame

    def _spy_send(can_id, data, **kwargs):
        raw = bytes(data)
        if int(can_id) == 0x7E0 and len(raw) >= 2 and raw[1] == 0x2C:
            sent_0x2c_frames.append(raw.hex().upper())
        return orig_send(can_id, data, **kwargs)

    can_conn.send_frame = _spy_send

    sess = ncs_proto.create_session(can_conn, tester_present_interval_s=30.0)
    sess.open()
    try:
        cat_1me3b = ncs_watch.catalog_for({"part_number": "11ME3B00000"})
        assert cat_1me3b is not None
        ect_sig = cat_1me3b.get("coolant")
        assert ect_sig is not None
        enum_sig = DynamicSignalDef(
            channel=ChannelDef(key="mode_enum", label="Mode", unit="", group="Test", kind="enum"),
            codec=EnumCodec(values=((2, "ACTIVE"),), default="RAW"),
            binding=DynamicBinding(kind="ram", address=0xFFFE81D7, width=1),
            origin="ecu_ram_sid22",
        )
        plan_1me3b = ncs_watch.plan(
            [ect_sig, enum_sig], ecu_identity={"ecu_id": "11ME3B00000", "mcu": "SH7059"}
        )
        st_0x2c = ncs_watch.apply(sess, plan_1me3b)
        sess.set_dynamic_watch_provider(ncs_watch)
        sess.select_parameters(["ncs:rpm", "ncs:coolant"])
        sess.fast_poll_mode = "auto"

        # Active 0x2C coexists with poll_once(fast_poll_mode="auto") without DDDI clobbering 0xE0.
        sample_coexist = sess.poll_once(timeout_s=2.0)
        lid_coexist = sess._nissan_active_lid

        # ECU clears dynamic LID -> read_sample stays in mode="0x2c" (no silent 0x23_fb).
        rev_before_loss = ncs_watch.revision
        ctrl.command("clear_ncs_dyn_lids")
        lost_read = ncs_watch.read_sample(sess)
        mode_after_loss = ncs_watch.mode
        conf_after_loss = ncs_watch.status().confirmed
        rev_after_loss = ncs_watch.revision

        # Re-apply 0x2C, trigger S3 timeout -> poll_once recovers 0xC0, watch becomes unconfirmed,
        # subsequent poll_once uses DDDI cleanly without polluting watch:*, and clear() spares DDDI.
        ncs_watch.apply(sess, plan_1me3b)
        ctrl.command("simulate_s3_timeout")
        sess.poll_once(timeout_s=2.0)
        conf_after_s3 = ncs_watch.status().confirmed
        sample_dddi_after_s3 = sess.poll_once(timeout_s=2.0)
        dddi_lid_before_clear = sess._nissan_active_lid
        ncs_watch.clear(sess)
        dddi_lid_after_clear = sess._nissan_active_lid

        # Explicit apply() under NATS lock selects 0x23_fb; 3 poll_once cycles send ZERO 0x2C TX.
        ctrl.command("set_ncs_state", nats_locked=True)
        st_fb = ncs_watch.apply(sess, plan_1me3b, allow_bench_fallback=True)
        fb_mode = ncs_watch.mode
        sent_0x2c_frames.clear()
        fb_samples = [dict(sess.poll_once(timeout_s=2.0).values) for _ in range(3)]
        fb_0x2c_tx_count = len(sent_0x2c_frames)

        rev_before_disc = ncs_watch.revision
        ncs_watch.on_bus_disconnected()
        st_disc = ncs_watch.status()
        ncs_after_disc = (st_disc.active, st_disc.confirmed, ncs_watch.revision)
    finally:
        sess.close()

payload = {
    "ncs_transport_mode": ncs_watch.transport_mode,
    "ncs_protocol_ids": list(ncs_watch.protocol_ids),
    "v3_transport_mode": watch_v3.transport_mode,
    "v3_protocol_ids": list(watch_v3.protocol_ids),
    "ncs_profiles": ncs_profiles,
    "v3_profiles": v3_profiles,
    "norm_results": norm_results,
    "mcu_mismatch_7mfk": mcu_mismatch_7mfk,
    "mcu_mismatch_1me3b": mcu_mismatch_1me3b,
    "v3_sh7059_rejected": v3_sh7059_rejected,
    "v3_apply_status": [st_v3.active, st_v3.confirmed],
    "v3_cmd_log": v3_cmd_log,
    "v3_rev_echo": [rev_after_apply, rev_after_echo, v3_confirmed_after_echo],
    "v3_model_values": v3_model_values,
    "v3_ecu_cleared": v3_ecu_cleared,
    "v3_after_disc": list(v3_after_disc),
    "st_0x2c": [st_0x2c.active, st_0x2c.confirmed],
    "sample_coexist": dict(sample_coexist.values),
    "lid_coexist": lid_coexist,
    "lost_read": lost_read,
    "mode_after_loss": mode_after_loss,
    "conf_after_loss": conf_after_loss,
    "rev_loss_bumped": rev_after_loss > rev_before_loss,
    "conf_after_s3": conf_after_s3,
    "sample_dddi_after_s3": dict(sample_dddi_after_s3.values),
    "dddi_lid_preserved": (
        dddi_lid_before_clear is not None and dddi_lid_after_clear == dddi_lid_before_clear
    ),
    "st_fb": [st_fb.active, st_fb.confirmed],
    "fb_mode": fb_mode,
    "fb_samples": fb_samples,
    "fb_0x2c_tx_count": fb_0x2c_tx_count,
    "ncs_disc_reset": [
        ncs_after_disc[0],
        ncs_after_disc[1],
        ncs_after_disc[2] > rev_before_disc,
    ],
}
print("__NULZ_VQ_E2E_JSON__:" + json.dumps(payload))
"""


def test_vq_dynamic_watch_v2_isolation_profiles_and_paced_batch(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify Dynamic Watch v2 9-profile ID normalization, paced batch, and DDDI/0x2C/0x23_fb."""
    if studio_bin is not None:
        pytest.skip("Dynamic Watch v2 provider isolation probe requires source checkout")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=20.0, cal_id="1ME3B")
    server.start()
    try:
        addr = f"{server.host}:{server.port}"
        data = _run_studio_python_json(
            studio_dir,
            studio_python,
            _WATCH_V2_PROBE_SCRIPT,
            [str(vq_plugin_dir / _VQ_PLUGIN_ID), str(_ECU_PACK_PLUGIN_DIR), addr],
            timeout=90.0,
        )
    finally:
        server.stop()

    assert data["ncs_transport_mode"] == "protocol"
    assert data["ncs_protocol_ids"] == ["nissan_ncs"]
    assert data["v3_transport_mode"] == "can"
    assert data["v3_protocol_ids"] == []
    assert data["v3_profiles"] == ["7mfk"]

    profile_ids = [p["profile_id"] for p in data["ncs_profiles"]]
    assert profile_ids == [
        "7mfk",
        "jk00c",
        "jk00d",
        "jk71b",
        "jk75c",
        "jk78c",
        "1nd",
        "1me3b",
        "1ek7a",
    ]
    for layout in profile_ids:
        expected_cat = "vq.7mfk" if layout == "7mfk" else f"vq.ncs.{layout}"
        assert data["norm_results"][layout] in (expected_cat, f"vq.ncs.{layout}"), (
            f"11-char normalization failed for {layout}: {data['norm_results']!r}"
        )
    assert data["mcu_mismatch_7mfk"] is True
    assert data["mcu_mismatch_1me3b"] is True
    assert data["v3_sh7059_rejected"] is True

    assert data["v3_apply_status"] == [True, False]
    cmd_log = data["v3_cmd_log"]
    assert [row["opcode"] for row in cmd_log] == [0x11, 0x11, 0x12]
    # Real DashboardController ControlPacing enforces 0.025s spacing across the 3-frame batch.
    assert float(cmd_log[1]["ts"]) - float(cmd_log[0]["ts"]) >= 0.020
    assert float(cmd_log[2]["ts"]) - float(cmd_log[1]["ts"]) >= 0.020
    assert data["v3_rev_echo"][2] is True
    assert data["v3_rev_echo"][1] > data["v3_rev_echo"][0]
    assert data["v3_model_values"]["alpha_n_flow"] == pytest.approx(77.0, abs=0.5)
    assert data["v3_model_values"]["calculated_load"] == pytest.approx(
        128.0 * 100.0 / 255.0, abs=0.5
    )
    assert data["v3_ecu_cleared"] is True
    assert data["v3_after_disc"] == [False, False, True]

    assert data["st_0x2c"] == [True, True]
    assert data["sample_coexist"]["ncs:rpm"] == pytest.approx(2500.0, abs=15.0)
    assert data["sample_coexist"]["watch:coolant"] == pytest.approx(90.0, abs=1.0)
    assert data["sample_coexist"]["watch:mode_enum"] == "ACTIVE"
    assert data["lid_coexist"] == 0xE0

    assert data["lost_read"] == {}
    assert data["mode_after_loss"] == "0x2c"
    assert data["conf_after_loss"] is False
    assert data["rev_loss_bumped"] is True

    assert data["conf_after_s3"] is False
    assert data["sample_dddi_after_s3"]["ncs:rpm"] == pytest.approx(2500.0, abs=15.0)
    assert "watch:coolant" not in data["sample_dddi_after_s3"]
    assert data["dddi_lid_preserved"] is True

    assert data["st_fb"] == [True, True]
    assert data["fb_mode"] == "0x23_fb"
    assert data["fb_0x2c_tx_count"] == 0
    for sample in data["fb_samples"]:
        assert sample["watch:coolant"] == pytest.approx(90.0, abs=1.0)
        assert sample["watch:mode_enum"] == "ACTIVE"
    assert data["ncs_disc_reset"] == [False, False, True]
