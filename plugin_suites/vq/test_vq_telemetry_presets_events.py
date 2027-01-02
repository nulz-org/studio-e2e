"""End-to-end tests for VQ CAN v3 telemetry, event rules, presets, demo source, and rendering."""

from __future__ import annotations

import base64
import json
import math
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites._conformance.manifest import load_plugin_manifest
from visual.comparator import analyze_render_sanity, load_rgb_image

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient
    from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_VQ_PLUGIN_ID = "nulz.vq"
_VQ_CAN_DECODER_ID = "nulz.vq.can_v3"
_VQ_EVENT_RULES_ID = "nulz.vq.events"
_VQ_PRESET_ID = "vq-default-preset"
_VQ_LEGACY_PRESET_ID = "vq-hr-standard"
_VQ_PRESET_NAME = "VQ Default Preset"
_VQ_DEMO_SOURCE_ID = "nulz.vq.can_v3_demo"
_VQ_PROTOCOL_VERSION = 3.0
_VQ_SCHEMA_CRC16 = 0x94E7
_VQ_EXPECTED_SCHEMA_ROW = "v3 / 0x94E7 (ECU: v3 / 0x94E7)"
_VQ_DYNO_PRESET_IDS: tuple[str, ...] = ("vq25hr_v36_5at", "vq37vhr_370z_6mt")
_VQ_PRESET_TABS: tuple[str, ...] = (
    "Overview",
    "Fuel",
    "Ignition & Knock",
    "CVTC & Throttle",
    "Transmission & Torque",
    "Pull & Dyno",
    "Dynamics",
)

_WINDOW_ROOT_LOCATOR: dict[str, str] = {"ui_id": "shell.window"}
_CANVAS_LOCATOR: dict[str, str] = {"ui_id": "workspace.canvas"}
_PROTOCOL_INFO_TABLE_LOCATOR: dict[str, str] = {"ui_id": "dialog.protocol_info.table"}
_SIZE_TOLERANCE_PX = 2
_MIN_RENDER_EDGE_DENSITY = 0.005

_INITIAL_VQ_CHANNELS: dict[str, tuple[float, float]] = {
    "rpm": (850.0, 2.0),
    "vehicle_speed_kmh": (0.0, 0.5),
    "coolant": (86.0, 1.0),
    "bfs": (2.4, 0.02),
    "normalized_load": (28.0, 1.0),
    "final_timing": (15.0, 1.0),
    "maf_total": (4.2, 0.1),
    "measured_afr_b1": (14.7, 0.05),
    "selected_map": (1.0, 0.01),
    "alpha_n_flow": (32.0, 0.5),
    "request_flow": (4096.0, 1.0),
    "battery_voltage": (13.8, 0.1),
}

_DEMO_REQUIRED_CHANNELS: tuple[str, ...] = (
    "rpm",
    "maf_total",
    "bfs",
    "coolant",
    "vehicle_speed_kmh",
    "normalized_load",
    "final_timing",
    "battery_voltage",
    "wheel_speed_fl_kmh",
    "wheel_speed_fr_kmh",
    "wheel_speed_rl_kmh",
    "wheel_speed_rr_kmh",
    "awd_clutch_cmd_raw",
    "parking_brake",
    "odometer_km",
)


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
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


def _assert_vq_plugin_registered(host_info: dict[str, Any]) -> None:
    manifest_entry = load_plugin_manifest().get(_VQ_PLUGIN_ID)
    assert len(manifest_entry.expected_capabilities) == 21

    plugins = host_info.get("plugins")
    assert isinstance(plugins, list)
    vq_record = next(
        (rec for rec in plugins if isinstance(rec, dict) and rec.get("plugin_id") == _VQ_PLUGIN_ID),
        None,
    )
    assert vq_record is not None, f"Missing {_VQ_PLUGIN_ID} in plugin host info: {host_info!r}"
    assert vq_record.get("state") == "loaded", f"Unexpected VQ plugin state: {vq_record!r}"
    assert vq_record.get("ui_loaded") is True, f"VQ plugin UI failed to load: {vq_record!r}"

    declared_caps = set(vq_record.get("capabilities") or ())
    expected_caps = set(manifest_entry.expected_capabilities)
    missing_caps = sorted(expected_caps - declared_caps)
    assert not missing_caps, f"Missing declared VQ capabilities: {missing_caps!r}"

    registries = host_info.get("registries")
    assert isinstance(registries, dict)
    assert _VQ_CAN_DECODER_ID in (registries.get("can_decoders") or ())
    assert _VQ_EVENT_RULES_ID in (registries.get("event_rules") or ())
    assert _VQ_PRESET_ID in (registries.get("presets") or ())
    assert "nulz.vq.rom_builder" in (registries.get("rom_builders") or ())
    assert _VQ_LEGACY_PRESET_ID not in (registries.get("presets") or ())
    dyno_presets = set(registries.get("dyno_presets") or ())
    for dyno_id in _VQ_DYNO_PRESET_IDS:
        assert dyno_id in dyno_presets, f"Missing dyno preset {dyno_id!r} in {dyno_presets!r}"
    assert _VQ_DEMO_SOURCE_ID in (registries.get("demo_sources") or ())
    assert "nulz.vq.rom_resolver" in (registries.get("rom_image_resolvers") or ())
    assert "nulz.vq.patch_overlays" in (registries.get("rom_overlay_providers") or ())


def _wait_for_live_values(
    mcp: McpHttpClient,
    expected: dict[str, tuple[float, float]],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    channel_keys = list(expected)
    last_values: dict[str, Any] = {}

    def _matches() -> bool:
        nonlocal last_values
        snap = _parse_mcp_json(mcp.call_tool("get_live_snapshot", {"channels": channel_keys}))
        raw_vals = snap.get("values")
        if not isinstance(raw_vals, dict):
            last_values = {}
            return False
        last_values = raw_vals
        for key, (target, tol) in expected.items():
            val = raw_vals.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False
            if not math.isfinite(float(val)) or not math.isclose(float(val), target, abs_tol=tol):
                return False
        return True

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"live VQ telemetry matching {expected!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for VQ telemetry {expected!r}; last={last_values!r}"
        ) from exc
    return last_values


def _wait_for_protocol_v3_verified(
    mcp: McpHttpClient, *, timeout: float = 10.0
) -> tuple[dict[str, Any], dict[str, Any]]:
    last_snapshot: dict[str, Any] = {}
    last_info: dict[str, Any] = {}

    def _verified() -> bool:
        nonlocal last_snapshot, last_info
        last_snapshot = _parse_mcp_json(
            mcp.call_tool("get_live_snapshot", {"channels": ["protocol_version", "schema_crc16"]})
        )
        raw_vals = last_snapshot.get("values")
        if not isinstance(raw_vals, dict):
            return False
        raw_ver = raw_vals.get("protocol_version")
        raw_crc = raw_vals.get("schema_crc16")
        identity_ok = (
            isinstance(raw_ver, (int, float))
            and not isinstance(raw_ver, bool)
            and math.isfinite(float(raw_ver))
            and float(raw_ver) == _VQ_PROTOCOL_VERSION
            and isinstance(raw_crc, (int, float))
            and not isinstance(raw_crc, bool)
            and math.isfinite(float(raw_crc))
            and float(raw_crc) == float(_VQ_SCHEMA_CRC16)
        )
        if not identity_ok:
            return False

        last_info = _parse_mcp_json(mcp.call_tool("get_protocol_info", {}))
        loaded_plugins = last_info.get("loaded_plugins")
        demo_sources = last_info.get("demo_sources")
        if not isinstance(loaded_plugins, list) or not isinstance(demo_sources, list):
            return False
        demo_ids = {item.get("source_id") for item in demo_sources if isinstance(item, dict)}
        return _VQ_PLUGIN_ID in loaded_plugins and _VQ_DEMO_SOURCE_ID in demo_ids

    try:
        _wait_until(
            _verified,
            timeout=timeout,
            poll_interval=0.1,
            description=(
                f"VQ CAN v3 wire identity (v{int(_VQ_PROTOCOL_VERSION)} / "
                f"0x{_VQ_SCHEMA_CRC16:04X}) and plugin registration in get_protocol_info"
            ),
        )
    except TimeoutError as exc:
        raise AssertionError(
            "Timed out waiting for VQ CAN v3 wire identity "
            f"(protocol_version={_VQ_PROTOCOL_VERSION}, schema_crc16=0x{_VQ_SCHEMA_CRC16:04X}) "
            f"and {_VQ_PLUGIN_ID}/{_VQ_DEMO_SOURCE_ID} in get_protocol_info; "
            f"last_snapshot={last_snapshot!r}, last_info={last_info!r}"
        ) from exc
    return last_snapshot, last_info


def _assert_protocol_info_dialog_shows_vq(session: StudioSession) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.tools.protocol", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.protocol_info")
    try:
        client.wait_for(_PROTOCOL_INFO_TABLE_LOCATOR)
        plugin_row = client.select_list_item(
            _PROTOCOL_INFO_TABLE_LOCATOR,
            text="VQ Platform Plugin",
            column=0,
            click=False,
        )
        plugin_val = client.select_list_item(
            _PROTOCOL_INFO_TABLE_LOCATOR,
            row=int(plugin_row["row"]),
            column=1,
            click=False,
        )
        assert _VQ_PLUGIN_ID in str(plugin_val.get("text") or ""), (
            f"Unexpected VQ Platform Plugin row: {plugin_val!r}"
        )

        schema_row = client.select_list_item(
            _PROTOCOL_INFO_TABLE_LOCATOR,
            text="Telemetry v3 Schema",
            column=0,
            click=False,
        )
        schema_val = client.select_list_item(
            _PROTOCOL_INFO_TABLE_LOCATOR,
            row=int(schema_row["row"]),
            column=1,
            click=False,
        )
        assert schema_val.get("text") == _VQ_EXPECTED_SCHEMA_ROW, (
            f"Expected {_VQ_EXPECTED_SCHEMA_ROW!r}, got {schema_val!r}"
        )
    finally:
        client.dialog_action("reject")
        client.wait_for_no_modal()


def _wait_for_event(
    mcp: McpHttpClient,
    *,
    kind: str,
    expected_label: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last_events: list[dict[str, Any]] = []
    matched_event: dict[str, Any] | None = None

    def _present() -> bool:
        nonlocal last_events, matched_event
        payload = _parse_mcp_json(mcp.call_tool("list_events", {"kinds": [kind]}))
        events = payload.get("events")
        if not isinstance(events, list):
            last_events = []
            return False
        last_events = [ev for ev in events if isinstance(ev, dict)]
        for ev in last_events:
            if ev.get("kind") == kind and ev.get("label") == expected_label:
                matched_event = ev
                return True
        return False

    try:
        _wait_until(
            _present,
            timeout=timeout,
            poll_interval=0.1,
            description=f"event kind={kind!r} label={expected_label!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for event kind={kind!r} label={expected_label!r}; "
            f"last_events={last_events!r}"
        ) from exc
    assert matched_event is not None
    return matched_event


def _capture_and_check_render_sanity(
    session: StudioSession,
    *,
    locator: dict[str, str] | None,
    label: str,
    min_width: int,
    min_height: int,
) -> None:
    client = session.client
    target_locator = _WINDOW_ROOT_LOCATOR if locator is None else locator
    geom = client.get_widget_info(target_locator)["geometry"]
    logical_w = int(geom["w"])
    logical_h = int(geom["h"])
    assert logical_w > 0 and logical_h > 0, f"{label}: zero-size geometry {geom!r}"

    shot = client.screenshot(locator=locator)
    encoded = shot.get("png_b64") or shot.get("data_b64")
    assert isinstance(encoded, str) and encoded, f"{label}: empty screenshot payload {shot!r}"
    dpr = float(shot.get("dpr") or 1.0)
    image = load_rgb_image(base64.b64decode(encoded))

    expected_w = round(logical_w * dpr)
    expected_h = round(logical_h * dpr)
    assert abs(image.width - expected_w) <= _SIZE_TOLERANCE_PX, (
        f"{label}: width {image.width} != expected {expected_w} (dpr={dpr})"
    )
    assert abs(image.height - expected_h) <= _SIZE_TOLERANCE_PX, (
        f"{label}: height {image.height} != expected {expected_h} (dpr={dpr})"
    )

    stats = analyze_render_sanity(image)
    assert stats.width >= min_width and stats.height >= min_height, (
        f"{label}: unexpected dimensions {stats!r}"
    )
    assert stats.non_uniform is True, f"{label}: rendered frame is uniform: {stats!r}"
    assert stats.unique_colors >= 32, f"{label}: insufficient color diversity: {stats!r}"
    assert stats.std_luma >= 5.0, f"{label}: insufficient luminance stddev: {stats!r}"
    assert stats.edge_density > _MIN_RENDER_EDGE_DENSITY, (
        f"{label}: insufficient edge density: {stats!r}"
    )
    assert 1.0 < stats.mean_luma < 250.0, f"{label}: frame appears blank or saturated: {stats!r}"


def test_vq_live_can_v3_telemetry_and_event_rules(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    vq_ecu_server: VirtualHitachiServer,
) -> None:
    ecu_addr = f"{vq_ecu_server.host}:{vq_ecu_server.port}"
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir, _LAB_PLUGINS_DIR),
        extra_enabled_plugins=(_VQ_PLUGIN_ID, _ECU_PACK_ID),
        extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu_addr},
        settings_overrides=_virtual_can_settings(ecu_addr, listen_only=True),
    )
    client = session.client
    _assert_vq_plugin_registered(client.get_plugin_host_info())

    client.click({"ui_id": "shell.btn.connect"})

    mcp = session.mcp_http()
    mcp.initialize()

    def _is_live_connected() -> bool:
        conn = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"})).get(
            "connection"
        )
        if not isinstance(conn, dict):
            return False
        return bool(
            conn.get("mode") == "live" and conn.get("transport_provider") == "e2e-virtual-can"
        )

    _wait_until(
        _is_live_connected,
        timeout=10.0,
        description="live VirtualCAN connection to VirtualHitachiServer",
    )

    _wait_for_live_values(mcp, _INITIAL_VQ_CHANNELS)
    _wait_for_protocol_v3_verified(mcp)
    _assert_protocol_info_dialog_shows_vq(session)

    with VirtualEcuControlClient(vq_ecu_server.host, vq_ecu_server.port) as ctrl:
        ctrl.command("set_vq_state", selected_map=2)
        _wait_for_event(mcp, kind="MAP", expected_label="MAP 1 to MAP 2")

        ctrl.command(
            "set_vq_state",
            knock_count=3,
            knock_retard_deg=-4.5,
            knock_high_det=True,
        )
        _wait_for_event(mcp, kind="Knock", expected_label="Knock retard begins")

        ctrl.command("set_vq_state", launch_phase=1)
        _wait_for_event(mcp, kind="Launch Control", expected_label="Launch Control active")


def test_vq_demo_source_preset_and_visual_render_sanity(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
        extra_args=("--demo-source", _VQ_DEMO_SOURCE_ID),
    )
    client = session.client
    client.set_window_size(1600, 1000, x=0, y=0)

    mcp = session.mcp_http()
    mcp.initialize()

    def _is_vq_demo_active() -> bool:
        conn = _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"})).get(
            "connection"
        )
        if not isinstance(conn, dict):
            return False
        return bool(conn.get("mode") == "demo" and conn.get("demo_source_id") == _VQ_DEMO_SOURCE_ID)

    _wait_until(
        _is_vq_demo_active,
        timeout=10.0,
        description=f"demo source {_VQ_DEMO_SOURCE_ID!r} active",
    )

    presets_doc = _parse_mcp_json(mcp.call_tool("manage_presets", {"action": "list"}))
    assert "builtin" not in presets_doc, (
        f"Unexpected legacy top-level 'builtin' key in manage_presets list: {presets_doc!r}"
    )
    presets_list = presets_doc.get("presets")
    assert isinstance(presets_list, list)
    presets_by_id = {
        str(p.get("id")): p for p in presets_list if isinstance(p, dict) and p.get("id")
    }
    assert "demo-preset" in presets_by_id and presets_by_id["demo-preset"].get("builtin") is True
    assert presets_by_id["demo-preset"].get("tabs") == 8
    assert _VQ_LEGACY_PRESET_ID not in presets_by_id, (
        f"Legacy preset {_VQ_LEGACY_PRESET_ID!r} should not be registered: {presets_doc!r}"
    )
    vq_preset_entry = presets_by_id.get(_VQ_PRESET_ID)
    assert isinstance(vq_preset_entry, dict) and vq_preset_entry.get("builtin") is True, (
        f"Expected plugin preset {_VQ_PRESET_ID!r} with builtin=True, got {presets_doc!r}"
    )
    assert vq_preset_entry.get("name") == _VQ_PRESET_NAME
    assert vq_preset_entry.get("tabs") == len(_VQ_PRESET_TABS)

    # Clean startup does not silently hijack the workspace to the plugin default preset.
    initial_tabs = (
        _parse_mcp_json(mcp.call_tool("get_workspace", {})).get("workspace", {}).get("tabs", ())
    )
    assert len(initial_tabs) == 8

    applied = _parse_mcp_json(
        mcp.call_tool("manage_presets", {"action": "apply", "preset_id": _VQ_PRESET_ID})
    )
    assert applied.get("preset_id") == _VQ_PRESET_ID
    workspace_doc = _parse_mcp_json(mcp.call_tool("get_workspace", {}))
    workspace = workspace_doc.get("workspace", {})
    tabs = workspace.get("tabs", ())
    tab_names = tuple(str(tab.get("name")) for tab in tabs if isinstance(tab, dict))
    assert tab_names == _VQ_PRESET_TABS, f"Unexpected VQ preset tabs: {tab_names!r}"
    assert workspace.get("active") == "tab-overview", f"Unexpected active tab: {workspace!r}"
    assert all(isinstance(tab, dict) and bool(tab.get("widgets")) for tab in tabs), (
        f"Expected non-empty widgets on every VQ preset tab: {tabs!r}"
    )

    def _demo_channels_populated() -> bool:
        snap = _parse_mcp_json(
            mcp.call_tool("get_live_snapshot", {"channels": list(_DEMO_REQUIRED_CHANNELS)})
        )
        raw_vals = snap.get("values")
        if not isinstance(raw_vals, dict):
            return False
        return all(
            isinstance(raw_vals.get(ch), (int, float))
            and not isinstance(raw_vals.get(ch), bool)
            and math.isfinite(float(raw_vals[ch]))
            for ch in _DEMO_REQUIRED_CHANNELS
        )

    _wait_until(
        _demo_channels_populated,
        timeout=10.0,
        description="VQ demo channels populated",
    )
    demo_snap = _parse_mcp_json(
        mcp.call_tool(
            "get_live_snapshot",
            {
                "channels": [
                    "odometer_km",
                    "parking_brake",
                    "awd_clutch_cmd_raw",
                    "wheel_speed_fl_kmh",
                    "wheel_speed_fr_kmh",
                    "wheel_speed_rl_kmh",
                    "wheel_speed_rr_kmh",
                ]
            },
        )
    )["values"]
    assert float(demo_snap["odometer_km"]) == pytest.approx(128450.0, abs=1.0)
    assert float(demo_snap["parking_brake"]) in (0.0, 1.0)
    assert 0.0 <= float(demo_snap["awd_clutch_cmd_raw"]) <= 0x24
    _wait_for_protocol_v3_verified(mcp)

    # Verify demo 0x284/0x285 right-before-left encoding & VqCanFrameDecoder polarity end-to-end.
    if studio_bin is None:
        import os
        import subprocess

        probe_script = r"""
import json, struct, sys
from pathlib import Path
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.host_discovery import load_dir_plugin

vq_dir = Path(sys.argv[1])
host = create_plugin_host(
    include_dbc=False,
    include_flashers=False,
    include_subaru=False,
    include_entry_points=False,
)
rec = load_dir_plugin(host, vq_dir, disabled=frozenset())
assert rec.state == "loaded", f"nulz.vq failed: {rec.state} {rec.error}"
demo_src = host.demo_sources.get("nulz.vq.can_v3_demo")
dec = host.can_decoders.get("nulz.vq.can_v3")
assert demo_src is not None and dec is not None
demo_src.reset()
frames = [*demo_src.step(0.0, 0.02), *demo_src.step(21.0, 0.02)]
decoded = {}
raw_284 = b""
raw_285 = b""
for fr in frames:
    if fr.arbitration_id == 0x284:
        raw_284 = bytes(fr.data)
    elif fr.arbitration_id == 0x285:
        raw_285 = bytes(fr.data)
    decoded.update(dec.decode_frame(fr.arbitration_id, fr.data))
assert len(raw_284) >= 4 and len(raw_285) >= 4
fr_raw, fl_raw = struct.unpack_from(">HH", raw_284, 0)
rr_raw, rl_raw = struct.unpack_from(">HH", raw_285, 0)
print(
    json.dumps(
        {
            "fr_raw": fr_raw,
            "fl_raw": fl_raw,
            "rr_raw": rr_raw,
            "rl_raw": rl_raw,
            "steer": float(decoded["steering_angle_deg"]),
            "fl": float(decoded["wheel_speed_fl_kmh"]),
            "fr": float(decoded["wheel_speed_fr_kmh"]),
            "rl": float(decoded["wheel_speed_rl_kmh"]),
            "rr": float(decoded["wheel_speed_rr_kmh"]),
            "odo": float(decoded["odometer_km"]),
        }
    )
)
"""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
        existing_py = env.get("PYTHONPATH", "")
        py_parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), *py_parts])
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [str(studio_python), "-c", probe_script, str(vq_plugin_dir / _VQ_PLUGIN_ID)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        pol = json.loads(proc.stdout.strip().splitlines()[-1])
        assert pol["steer"] > 8.0, pol
        assert pol["fl_raw"] > pol["fr_raw"] and pol["rl_raw"] > pol["rr_raw"], pol
        assert pol["fl"] == pytest.approx(pol["fl_raw"] * 0.00512, abs=0.05)
        assert pol["fr"] == pytest.approx(pol["fr_raw"] * 0.00512, abs=0.05)
        assert pol["rl"] == pytest.approx(pol["rl_raw"] * 0.00512, abs=0.05)
        assert pol["rr"] == pytest.approx(pol["rr_raw"] * 0.00512, abs=0.05)
        assert pol["fl"] > pol["fr"] and pol["rl"] > pol["rr"], pol
        assert pol["odo"] == pytest.approx(128450.0, abs=1.0)

    client.clear_focus()
    client.process_events(rounds=4, delay_ms=400)

    _capture_and_check_render_sanity(
        session,
        locator=None,
        label="vq_demo_window",
        min_width=800,
        min_height=500,
    )
    _capture_and_check_render_sanity(
        session,
        locator=_CANVAS_LOCATOR,
        label="vq_demo_canvas",
        min_width=400,
        min_height=250,
    )
