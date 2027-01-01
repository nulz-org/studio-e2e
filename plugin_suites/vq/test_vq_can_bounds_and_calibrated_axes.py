"""E2E tests for nulz.vq v1.13.2 CAN base_can_id bounds and calibrated stock ROM axes."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

import pytest

from lab.virtual_ecu.client import VirtualEcuControlClient
from plugin_suites.vq import assert_vq_version_at_least
from plugin_suites.vq.test_vq_stock_can_diag_and_mcp_deep import (
    _connect_live_virtual_can,
    _parse_mcp_json,
    _run_studio_python_json,
    _wait_for_live_values,
    _wait_until,
)
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.vq_rom_fixture import (
    build_vq_synthetic_rom,
    recalculate_vq_rom_checksums,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = [pytest.mark.e2e, pytest.mark.plugin, pytest.mark.plugin_vq]

_VQ_PLUGIN_ID = "nulz.vq"
_VQ_TELEMETRY_PROTOCOL_ID = "vq-telemetry-v3"
_VQ_CAN_DECODER_ID = "nulz.vq.can_v3"
_ECM_MEMMODELS = frozenset({"SH7058", "SH7059"})

_JK08A_THROTTLE_UPPER_BOUND_ID = "0x12DAA:Throttle Target - Upper Bound vs RPM"
_JK08A_THROTTLE_UPPER_BOUND_X_ADDR = 77210
_JK08A_THROTTLE_UPPER_BOUND_X_MIRROR = 77218
_JK08A_TRANSIENT_DECEL_GAIN_ID = "0x12176:Transient Fuel - Deceleration Negative Term Gain"
_JK08A_CVTC_COLD_IDLE_BLEND_ID = "0x122F2:Intake CVTC - Cold Idle Blend Coefficient"

_VQ_CAN_BOUNDS_PROBE_SCRIPT = r"""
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
assert rec.state == "loaded", f"nulz.vq failed to load: {rec.state} {rec.error}"

proto = host.protocols.get("vq-telemetry-v3")
dec = host.can_decoders.get("nulz.vq.can_v3")
assert proto is not None, "vq-telemetry-v3 protocol provider not registered"
assert dec is not None, "nulz.vq.can_v3 CAN decoder not registered"

def _assert_raises(exc_type, fn, match=None):
    try:
        fn()
    except exc_type as exc:
        if match is not None and match not in str(exc):
            raise AssertionError(f"Expected {match!r} in {exc!r}") from exc
        return
    raise AssertionError(f"Expected {exc_type.__name__} to be raised")

meta = dict(proto.metadata())
assert int(meta["default_can_id"]) == 0x6F0
assert int(meta["live_tuning_response_offset"]) == 0x0E
assert int(meta["control_offset"]) == 0x0F
assert dec.base_can_id == 0x6F0

# 1. Out-of-range ints raise ValueError on public decoder and protocol surfaces without mutation.
rng_msg = "0x001..0x6F0"
for bad_id in (0x000, -1, 0x6F1, 0x700, 0x7F0, 0x800):
    _assert_raises(ValueError, lambda b=bad_id: setattr(dec, "base_can_id", b), rng_msg)
    assert dec.base_can_id == 0x6F0
    _assert_raises(ValueError, lambda b=bad_id: proto.create_session(None, can_id=b), rng_msg)

# 2. Non-int types (bool/float/str) raise TypeError without mutating decoder state.
for bad_typed in (True, False, 1776.0, 1776.9, "1776", "0x6F0"):
    _assert_raises(TypeError, lambda v=bad_typed: setattr(dec, "base_can_id", v))
    assert dec.base_can_id == 0x6F0
    _assert_raises(TypeError, lambda v=bad_typed: proto.create_session(None, can_id=v))

# 3. Valid bounds (0x001, 0x6A0, 0x6F0), None default, and unchanged 0x6F0..0x6FF wire decoding.
for ok_id in (0x001, 0x6A0, 0x6F0):
    dec.base_can_id = ok_id
    assert dec.base_can_id == ok_id
    sess = proto.create_session(None, can_id=ok_id)
    assert sess.can_id == ok_id
assert proto.create_session(None, can_id=None).can_id == 0x6F0
assert dec.base_can_id == 0x6F0

decoded_6f0 = dec.decode_frame(0x6F0, struct.pack(">BHBBbh", 1, 4096, 48, 95, 15, 0))
assert isinstance(decoded_6f0, dict) and "normalized_load" in decoded_6f0

print("__NULZ_VQ_E2E_JSON__:" + json.dumps({
    "plugin_version": str(rec.manifest.version),
    "decoded_load": float(decoded_6f0["normalized_load"]),
    "default_can_id": int(meta["default_can_id"]),
    "control_offset": int(meta["control_offset"]),
}))
"""


def _build_jk08a_rom_with_calibrated_axes() -> bytes:
    buf = bytearray(build_vq_synthetic_rom("JK08A"))
    # Throttle Upper Bound RPM X-axis (uint8, x*25): [40..180 step 20] -> [1000..4500 RPM step 500].
    rpm_raw = bytes((40, 60, 80, 100, 120, 140, 160, 180))
    for base in (_JK08A_THROTTLE_UPPER_BOUND_X_ADDR, _JK08A_THROTTLE_UPPER_BOUND_X_MIRROR):
        buf[base : base + len(rpm_raw)] = rpm_raw
    return recalculate_vq_rom_checksums(buf, "JK08A")


def test_vq_v132_strict_base_can_id_bounds_and_wire_invariants(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    vq_plugin_dir: Path,
) -> None:
    """Verify nulz.vq v1.13.2 metadata in StudioSession and public PluginHost base_can_id bounds."""
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(vq_plugin_dir,),
        extra_enabled_plugins=(_VQ_PLUGIN_ID,),
    )
    host_info = session.client.get_plugin_host_info()
    plugins = host_info.get("plugins") or ()
    vq_record = next(
        (rec for rec in plugins if isinstance(rec, dict) and rec.get("plugin_id") == _VQ_PLUGIN_ID),
        None,
    )
    assert vq_record is not None, f"Missing {_VQ_PLUGIN_ID} in plugin host info: {host_info!r}"
    assert vq_record.get("state") == "loaded"
    assert vq_record.get("ui_loaded") is True
    assert_vq_version_at_least(vq_record.get("version"), (1, 13, 2))
    registries = host_info.get("registries") or {}
    assert _VQ_TELEMETRY_PROTOCOL_ID in (registries.get("protocols") or ())
    assert _VQ_CAN_DECODER_ID in (registries.get("can_decoders") or ())

    if studio_bin is None:
        vq_root = vq_plugin_dir / _VQ_PLUGIN_ID
        probe = _run_studio_python_json(
            studio_dir,
            studio_python,
            _VQ_CAN_BOUNDS_PROBE_SCRIPT,
            [str(vq_root)],
            timeout=60.0,
        )
        assert_vq_version_at_least(probe["plugin_version"], (1, 13, 2))
        assert math.isclose(float(probe["decoded_load"]), 37.5, abs_tol=0.1)
        assert probe["default_can_id"] == 0x6F0
        assert probe["control_offset"] == 0x0F


def test_vq_v132_calibrated_axes_across_34_shards_and_live_jk08a_overlay(
    studio_launcher: Callable[..., StudioSession],
    vq_plugin_dir: Path,
    tmp_path: Path,
) -> None:
    """Verify nulz.vq v1.13.2 calibrated axis scaling/geometry on 34 shards and live JK08A ROM."""
    vq_root = vq_plugin_dir / _VQ_PLUGIN_ID
    romdef_files = sorted(vq_root.rglob("*.romdef.json"))
    assert len(romdef_files) >= 34

    expected_load_steps = [0.0, 12.5, 25.0, 37.5, 50.0, 62.5, 75.0, 87.5]
    expected_coolant_16 = [float(-40 + idx * 10) for idx in range(16)]

    ecm_shards_checked = 0
    upper_bound_shards = 0
    decel_gain_shards = 0
    hr_cvtc_blend_shards = 0
    decel_channel_by_rom: dict[str, str | None] = {}

    for shard_path in romdef_files:
        shard_doc = json.loads(shard_path.read_text(encoding="utf-8"))
        roms = shard_doc.get("roms") or ()
        ecm_base_roms = [
            rom_doc
            for rom_doc in roms
            if (rom_doc.get("rom_id") or {}).get("memmodel") in _ECM_MEMMODELS
            and (bool(rom_doc.get("tables")) or not rom_doc.get("inherits_tables_from"))
        ]
        if not ecm_base_roms:
            continue

        ecm_shards_checked += 1
        shard_has_ub = False
        shard_has_decel = False
        shard_has_blend = False

        for rom_doc in ecm_base_roms:
            tables = rom_doc.get("tables") or ()
            xmlid = str((rom_doc.get("rom_id") or {}).get("xmlid") or "")
            by_name = {str(t.get("name") or ""): t for t in tables}

            ub = by_name["Throttle Target - Upper Bound vs RPM"]
            ub_x = ub["x_axis"]
            assert ub_x["scaling"]["expression"] == "x*25", f"{xmlid}: {ub_x!r}"
            assert ub_x["scaling"]["to_raw"] == "x/25", f"{xmlid}: {ub_x!r}"
            assert ub_x["channel_key"] == "stock_rpm", f"{xmlid}: {ub_x!r}"
            shard_has_ub = True

            decel = by_name["Transient Fuel - Deceleration Negative Term Gain"]
            decel_x = decel["x_axis"]
            assert decel_x["kind"] == "static", f"{xmlid}: {decel_x!r}"
            assert decel_x["name"] == "Normalized Engine Load Index (8-Point)", f"{xmlid}"
            assert [float(v) for v in decel_x["static_values"]] == expected_load_steps
            assert decel_x["scaling"]["units"] == "%"
            assert decel_x["scaling"]["format"] == "0.0"
            decel_channel_by_rom[xmlid] = decel_x.get("channel_key")
            shard_has_decel = True

            if "Intake CVTC - Cold Idle Blend Coefficient" in by_name:
                blend = by_name["Intake CVTC - Cold Idle Blend Coefficient"]
                blend_x = blend["x_axis"]
                assert int(blend["size_x"]) == 16, f"{xmlid}: {blend!r}"
                assert blend_x["name"] == "Coolant Temperature Index (16-Point)"
                assert [float(v) for v in blend_x["static_values"]] == expected_coolant_16
                assert blend_x["scaling"]["units"] == "degC"
                assert blend_x["channel_key"] == "coolant_551_c"
                shard_has_blend = True

        upper_bound_shards += int(shard_has_ub)
        decel_gain_shards += int(shard_has_decel)
        hr_cvtc_blend_shards += int(shard_has_blend)

    assert ecm_shards_checked >= 34
    assert upper_bound_shards >= 34
    assert decel_gain_shards >= 34
    assert hr_cvtc_blend_shards >= 14
    assert decel_channel_by_rom["JK08A"] == "normalized_load"
    assert decel_channel_by_rom["1EK7A"] == "normalized_load"
    assert decel_channel_by_rom["6GG0C"] is None
    assert sum(1 for v in decel_channel_by_rom.values() if v == "normalized_load") >= 23

    # Live JK08A ROM + VirtualHitachiServer with stock CAN + VQ telemetry v3 stream (0x6F0).
    jk08a_path = tmp_path / "jk08a_v132_axes.bin"
    jk08a_path.write_bytes(_build_jk08a_rom_with_calibrated_axes())

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=25.0, cal_id="JK08A")
    server.start()
    try:
        with VirtualEcuControlClient(server.host, server.port) as ctrl:
            ctrl.command("set_stream_state", vq_stream_enabled=True)
            ctrl.command(
                "set_vq_state",
                rpm=2500.0,
                load_pct=37.5,
                coolant_c=90.0,
            )

        _session, mcp = _connect_live_virtual_can(studio_launcher, vq_plugin_dir, server)
        _wait_for_live_values(
            mcp,
            {
                "stock_rpm": (2500.0, 50.0),
                "normalized_load": (37.5, 1.0),
                "coolant_551_c": (90.0, 1.0),
            },
            timeout=12.0,
        )
        _parse_mcp_json(
            mcp.call_tool("open_rom_session", {"action": "open", "path": str(jk08a_path)})
        )

        # Verify MCP read_rom_table scaling, geometry, and channel_key for all 3 tables.
        ub_tbl = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _JK08A_THROTTLE_UPPER_BOUND_ID})
        )
        assert ub_tbl["x_axis"]["channel_key"] == "stock_rpm"
        assert [float(v) for v in ub_tbl["x_axis"]["values"]] == [
            1000.0,
            1500.0,
            2000.0,
            2500.0,
            3000.0,
            3500.0,
            4000.0,
            4500.0,
        ]

        decel_tbl = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _JK08A_TRANSIENT_DECEL_GAIN_ID})
        )
        assert decel_tbl["x_axis"]["channel_key"] == "normalized_load"
        assert decel_tbl["x_axis"]["unit"] == "%"
        assert [float(v) for v in decel_tbl["x_axis"]["values"]] == expected_load_steps

        blend_tbl = _parse_mcp_json(
            mcp.call_tool("read_rom_table", {"table_id": _JK08A_CVTC_COLD_IDLE_BLEND_ID})
        )
        assert int(blend_tbl["table"]["cols"]) == 16
        assert blend_tbl["x_axis"]["channel_key"] == "coolant_551_c"
        assert blend_tbl["x_axis"]["unit"] == "degC"
        assert [float(v) for v in blend_tbl["x_axis"]["values"]] == expected_coolant_16

        # Watch all 3 tables without bind_axes -> auto-binding positions live cursors accurately.
        for tid in (
            _JK08A_THROTTLE_UPPER_BOUND_ID,
            _JK08A_TRANSIENT_DECEL_GAIN_ID,
            _JK08A_CVTC_COLD_IDLE_BLEND_ID,
        ):
            _parse_mcp_json(
                mcp.call_tool("configure_rom_tracker", {"action": "watch", "table_id": tid})
            )

        def _cursor_matches(table_id: str, *, expected_fx: float, expected_channel: str) -> bool:
            st = _parse_mcp_json(mcp.call_tool("get_rom_tracker_state", {"table_id": table_id}))
            cur = st.get("cursor")
            if not isinstance(cur, dict):
                return False
            if st["binding"]["x_channel"] != expected_channel:
                return False
            raw_fx = cur.get("fx")
            return isinstance(raw_fx, (int, float)) and math.isclose(
                float(raw_fx), expected_fx, abs_tol=0.15
            )

        # 2500 RPM on [1000..4500 step 500] (x*25) -> fx == 3.0.
        _wait_until(
            lambda: _cursor_matches(
                _JK08A_THROTTLE_UPPER_BOUND_ID,
                expected_fx=3.0,
                expected_channel="stock_rpm",
            ),
            timeout=10.0,
            description="Throttle Upper Bound live cursor targets 2500 RPM on x*25 axis",
        )
        # 37.5% normalized_load on [0..87.5 step 12.5] -> fx == 3.0.
        _wait_until(
            lambda: _cursor_matches(
                _JK08A_TRANSIENT_DECEL_GAIN_ID,
                expected_fx=3.0,
                expected_channel="normalized_load",
            ),
            timeout=10.0,
            description="Transient Fuel Decel Gain live cursor targets 37.5% normalized_load",
        )
        # 90 degC coolant on 16-pt [-40..110 step 10] -> fx == 13.0.
        _wait_until(
            lambda: _cursor_matches(
                _JK08A_CVTC_COLD_IDLE_BLEND_ID,
                expected_fx=13.0,
                expected_channel="coolant_551_c",
            ),
            timeout=10.0,
            description="Intake CVTC Cold Idle Blend live cursor targets 90 degC on 16-pt axis",
        )
    finally:
        server.stop()
