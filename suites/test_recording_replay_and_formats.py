"""Out-of-process E2E tests for live recording, replay transport, loop export, and log formats."""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import struct
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import (
    VirtualEcuProcess,
    build_synthetic_dbc_text,
    encode_dbc_telemetry_frame,
)
from visual.scenes import build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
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

_TRC_DATA_ROW_RE = re.compile(
    r"^\s*\d+\)\s+\d+(?:\.\d+)?\s+Rx\s+0200\s+8(?:\s+[0-9A-Fa-f]{2}){8}\s*$"
)

# MLVLG v2 wire constants (big-endian format specification Rev. 0.94).
_MLG_FORMAT_VERSION = 2
_MLG_HEADER_SIZE = 24
_MLG_FIELD_SIZE = 89
_MLG_NAME_SIZE = 34
_MLG_UNITS_SIZE = 10
_MLG_CATEGORY_SIZE = 34
_MLG_MARKER_SIZE = 50
_MLG_TICKS_PER_SECOND = 100_000
_MLG_U32 = 4
_MLG_F32 = 7
_MLG_FLOAT = 0
_MLG_DATE = 3

_TRC_DECODER_PLUGIN_ID = "nulz.e2e.trc_decoder"
_TRC_DECODER_PLUGIN_SOURCE = '''"""Test-only CAN decoder plugin for TRC replay E2E checks."""

from __future__ import annotations

import struct
from typing import Any

from nulz_studio_sdk import PluginManifest

_TELEMETRY_CAN_ID = 0x200


class _TrcTelemetryDecoder:
    decoder_id = "e2e.trc_decoder"
    display_name = "E2E TRC Telemetry Decoder"
    priority = 50

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return not is_extended_id and int(can_id) == _TELEMETRY_CAN_ID

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del timestamp
        if is_extended_id or int(can_id) != _TELEMETRY_CAN_ID or len(data) < 6:
            return None
        raw_rpm, raw_ect, raw_tps, raw_vbat = struct.unpack_from("<HBBH", data, 0)
        return {
            "engine_rpm": raw_rpm * 0.25,
            "coolant_temp_c": raw_ect - 40.0,
            "throttle_pct": raw_tps * 0.5,
            "battery_v": raw_vbat * 0.001,
        }


class E2ETrcDecoderPlugin:
    manifest = PluginManifest(
        plugin_id="nulz.e2e.trc_decoder",
        name="E2E TRC Frame Decoder",
        version="0.1.0",
        api_version="1.0",
        description="Test-only CAN frame decoder for TRC replay verification.",
        capabilities=("can_decoder",),
        builtin=False,
        source="external",
        default_enabled=False,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_can_decoder(_TrcTelemetryDecoder())


def create_plugin() -> E2ETrcDecoderPlugin:
    return E2ETrcDecoderPlugin()
'''


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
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
    poll_interval: float = 0.05,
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


def _same_dir(left: Path, right: Path) -> bool:
    return os.path.realpath(left) == os.path.realpath(right)


def _get_section(mcp: McpHttpClient, section: str) -> dict[str, Any]:
    payload = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": section}))
    raw = payload.get(section)
    return raw if isinstance(raw, dict) else {}


def _wait_for_section(
    mcp: McpHttpClient,
    section: str,
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
    timeout: float = 12.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = _get_section(mcp, section)
        return predicate(last)

    try:
        _wait_until(_check, timeout=timeout, poll_interval=0.05, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_{section}={last!r}") from exc
    return last


def _wait_for_snapshot_values(
    mcp: McpHttpClient,
    expected: dict[str, float],
    *,
    tolerances: dict[str, float],
    timeout: float = 10.0,
) -> dict[str, Any]:
    keys = list(expected.keys())
    last_values: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last_values
        snap = _parse_mcp_payload(mcp.call_tool("get_live_snapshot", {"channels": keys}))
        vals = snap.get("values")
        if not isinstance(vals, dict):
            last_values = {}
            return False
        last_values = vals
        for key, target in expected.items():
            raw = vals.get(key)
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                return False
            if not math.isclose(float(raw), target, abs_tol=tolerances[key]):
                return False
        return True

    try:
        _wait_until(
            _check,
            timeout=timeout,
            poll_interval=0.1,
            description=f"snapshot values matching {expected!r}",
        )
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out waiting for snapshot values {expected!r}; last={last_values!r}"
        ) from exc
    return last_values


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


def _open_replay_via_ui(
    session: StudioSession,
    mcp: McpHttpClient,
    file_path: Path,
    *,
    expected_kind: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    client = session.client
    client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_no_modal()
    loaded = _wait_for_section(
        mcp,
        "replay",
        lambda r: (
            r.get("active") is True
            and r.get("kind") == expected_kind
            and r.get("name") == file_path.name
        ),
        f"replay loaded {file_path.name} ({expected_kind})",
        timeout=timeout,
    )
    client.wait_for({"ui_id": "replay.bar", "visible_only": True}, timeout=timeout)
    client.wait_for({"ui_id": "replay.play", "visible_only": True}, timeout=timeout)
    _wait_until(
        lambda: file_path.name in _widget_text(client, "replay.file"),
        timeout=timeout,
        description=f"replay.file shows {file_path.name}",
    )
    return loaded


def _assert_export_loop_radios(
    client: BridgeClient,
    *,
    mlg_enabled: bool,
    trc_enabled: bool,
) -> None:
    csv_radio = client.get_widget_info({"ui_id": "dialog.export_loop.csv_radio"})
    mlg_radio = client.get_widget_info({"ui_id": "dialog.export_loop.mlg_radio"})
    trc_radio = client.get_widget_info({"ui_id": "dialog.export_loop.trc_radio"})
    assert csv_radio.get("enabled") is True
    assert csv_radio.get("checked") is True
    assert mlg_radio.get("enabled") is mlg_enabled
    assert trc_radio.get("enabled") is trc_enabled


def _widget_text(client: BridgeClient, ui_id: str, field: str = "text") -> str:
    return str(client.get_widget_info({"ui_id": ui_id}).get(field, ""))


def _wait_record_action_enabled(client: BridgeClient, *, timeout: float = 10.0) -> None:
    # shell.btn.record shares window.act_record with menu.rec.toggle; updated on _paint_tick().
    _wait_until(
        lambda: bool(client.get_widget_info({"ui_id": "shell.btn.record"}).get("enabled")),
        timeout=timeout,
        description="menu.rec.toggle / shell.btn.record enabled",
    )


def _pause_replay_via_ui(client: BridgeClient, mcp: McpHttpClient) -> dict[str, Any]:
    current = _get_section(mcp, "replay")
    if current.get("phase") != "paused":
        client.wait_for({"ui_id": "replay.play", "visible_only": True})
        client.click({"ui_id": "replay.play"})
    return _wait_for_section(
        mcp, "replay", lambda r: r.get("active") is True and r.get("phase") == "paused", "paused"
    )


def _encode_mlg_text(text: str, size: int) -> bytes:
    raw = text.encode("ascii")
    assert len(raw) < size, f"MLG text field exceeds {size - 1} bytes: {text!r}"
    return raw + bytes(size - len(raw))


def _encode_mlg_field(
    name: str,
    *,
    units: str = "",
    category: str = "",
    field_type: int = _MLG_F32,
    display_style: int = _MLG_FLOAT,
    scale: float = 1.0,
    transform: float = 0.0,
    digits: int = 2,
) -> bytes:
    encoded = b"".join(
        (
            struct.pack(">B", field_type),
            _encode_mlg_text(name, _MLG_NAME_SIZE),
            _encode_mlg_text(units, _MLG_UNITS_SIZE),
            struct.pack(">Bffb", display_style, scale, transform, digits),
            _encode_mlg_text(category, _MLG_CATEGORY_SIZE),
        )
    )
    assert len(encoded) == _MLG_FIELD_SIZE
    return encoded


def _write_mlvlg_v2(
    dest: Path,
    *,
    fields: Sequence[tuple[str, str, str, int, int, float, float, int]],
    rows: Sequence[tuple[float, Sequence[int | float]]],
    markers: Sequence[tuple[float, str]] = (),
    start_timestamp: int = 1_767_225_600,
) -> Path:
    fmt_map = {_MLG_U32: "I", _MLG_F32: "f"}
    record_struct = struct.Struct(">" + "".join(fmt_map[f[3]] for f in fields))
    data_begin = _MLG_HEADER_SIZE + len(fields) * _MLG_FIELD_SIZE
    chunks = [
        struct.pack(
            ">6sHIIIHH",
            b"MLVLG",
            _MLG_FORMAT_VERSION,
            start_timestamp,
            0,
            data_begin,
            record_struct.size,
            len(fields),
        )
    ]
    for name, units, category, ftype, style, scale, transform, digits in fields:
        chunks.append(
            _encode_mlg_field(
                name,
                units=units,
                category=category,
                field_type=ftype,
                display_style=style,
                scale=scale,
                transform=transform,
                digits=digits,
            )
        )
    events: list[tuple[float, int, object]] = [(t, 0, vals) for t, vals in rows]
    events.extend((t, 1, msg) for t, msg in markers)
    events.sort(key=lambda item: (item[0], item[1]))
    for counter, (elapsed_s, kind, payload) in enumerate(events):
        ticks = round(elapsed_s * _MLG_TICKS_PER_SECOND) & 0xFFFF
        prefix = bytes((kind, counter & 0xFF)) + struct.pack(">H", ticks)
        if kind == 0:
            assert isinstance(payload, (list, tuple))
            packed = record_struct.pack(*payload)
            chunks.append(prefix + packed + bytes((sum(packed) & 0xFF,)))
        else:
            msg_raw = str(payload).encode("ascii")[: _MLG_MARKER_SIZE - 1]
            chunks.append(prefix + msg_raw + bytes(_MLG_MARKER_SIZE - len(msg_raw)))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"".join(chunks))
    return dest


def _write_pcan_trc_v1_1(
    dest: Path,
    frames: Sequence[tuple[float, int, bytes]],
    *,
    start_epoch: float = 1_767_225_600.0,
) -> Path:
    local = dt.datetime.fromtimestamp(start_epoch, tz=dt.UTC).astimezone()
    local_naive = local.replace(tzinfo=None)
    ole_epoch = dt.datetime(1899, 12, 30, tzinfo=dt.UTC).replace(tzinfo=None)
    ole_days = (local_naive - ole_epoch).total_seconds() / 86400.0
    lines = [
        ";$FILEVERSION=1.1",
        f";$STARTTIME={ole_days:.12f}",
        f"; Start time: {local_naive.isoformat(timespec='microseconds')} (local time)",
        f"; Unix start seconds: {start_epoch:.9f}",
        "; Number) Offset(ms) Type ID DLC Data",
    ]
    for index, (elapsed_s, can_id, data) in enumerate(frames, start=1):
        hex_data = data.hex(" ").upper()
        lines.append(f"{index:8d}) {elapsed_s * 1000.0:.6f} Rx {can_id:04X} {len(data)} {hex_data}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return dest


def _write_trc_decoder_plugin(plugin_root: Path) -> Path:
    pack_dir = plugin_root / "nulz_e2e_trc_decoder"
    pkg_dir = pack_dir / "e2e_trc_decoder"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_TRC_DECODER_PLUGIN_ID}"\n'
        'name = "E2E TRC Frame Decoder"\n'
        'version = "0.1.0"\n'
        'api_version = "1.0"\n'
        'entrypoint = "e2e_trc_decoder:create_plugin"\n'
        "default_enabled = false\n"
        'capabilities = ["can_decoder"]\n'
        'description = "Test-only CAN frame decoder for TRC replay verification."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(
        _TRC_DECODER_PLUGIN_SOURCE,
        encoding="utf-8",
        newline="\n",
    )
    return plugin_root


def test_live_recording_mlg_trc_csv_and_reload_into_replay(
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

        try:
            _load_dbc_via_ui(session, dbc_path)
            client.click({"ui_id": "shell.btn.connect"})

            mcp = session.mcp_http()
            mcp.initialize()

            _wait_until(
                lambda: (
                    _get_section(mcp, "connection").get("mode") == "live"
                    and _get_section(mcp, "connection").get("transport_provider")
                    == "e2e-virtual-can"
                ),
                timeout=10.0,
                description="live VirtualECU connection",
            )
            dbc_tols = {_DBC_CHANNELS["engine_rpm"]: 1.0, _DBC_CHANNELS["coolant_temp"]: 1.0}
            _wait_for_snapshot_values(
                mcp,
                {_DBC_CHANNELS["engine_rpm"]: 2400.0, _DBC_CHANNELS["coolant_temp"]: 88.0},
                tolerances=dbc_tols,
            )

            # Part A: Enable paired raw TRC capture and record MLG + TRC via menu.rec.toggle.
            initial_rec = _get_section(mcp, "recording")
            assert initial_rec.get("record_trc") is False

            client.trigger_action(ui_id="menu.rec.trc")
            _wait_for_section(
                mcp, "recording", lambda r: r.get("record_trc") is True, "record_trc enabled"
            )

            _wait_record_action_enabled(client)
            client.trigger_action(ui_id="menu.rec.toggle")
            started_rec = _wait_for_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is True
                    and isinstance(r.get("mlg_path"), str)
                    and isinstance(r.get("trc_path"), str)
                ),
                "paired MLG+TRC recording started",
            )
            mlg_path = Path(str(started_rec["mlg_path"]))
            trc_path = Path(str(started_rec["trc_path"]))
            assert _same_dir(mlg_path.parent, session.logs_dir)
            assert _same_dir(trc_path.parent, session.logs_dir)
            assert client.wait_for({"ui_id": "shell.badge.trc", "visible_only": True})

            ctrl.set_telemetry(rpm=4200.0, coolant_c=95.0, throttle_pct=65.0, vbat_v=14.0)
            _wait_for_snapshot_values(
                mcp,
                {_DBC_CHANNELS["engine_rpm"]: 4200.0, _DBC_CHANNELS["coolant_temp"]: 95.0},
                tolerances=dbc_tols,
            )
            time.sleep(0.35)

            _wait_record_action_enabled(client)
            client.trigger_action(ui_id="menu.rec.toggle")
            _wait_for_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is False
                    and "mlg: saved" in str(r.get("record_status", "")).lower()
                ),
                "paired MLG+TRC recording saved",
            )
            _wait_until(
                lambda: (
                    mlg_path.is_file()
                    and mlg_path.stat().st_size > _MLG_HEADER_SIZE
                    and trc_path.is_file()
                    and any(
                        _TRC_DATA_ROW_RE.match(line)
                        for line in trc_path.read_text(encoding="ascii").splitlines()
                    )
                ),
                timeout=10.0,
                description="MLG and TRC files flushed with valid data",
            )
            assert mlg_path.read_bytes()[:6] == b"MLVLG\x00"
            trc_lines = trc_path.read_text(encoding="ascii").splitlines()
            assert trc_lines[0] == ";$FILEVERSION=1.1"
            assert sum(1 for line in trc_lines if _TRC_DATA_ROW_RE.match(line)) >= 3

            # Part B: Disable TRC pairing and record a live CSV log via menu.rec.csv.
            client.trigger_action(ui_id="menu.rec.trc")
            _wait_for_section(
                mcp, "recording", lambda r: r.get("record_trc") is False, "record_trc disabled"
            )

            csv_path = session.logs_dir / "live_capture.csv"
            client.trigger_action(ui_id="menu.rec.csv", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=csv_path, accept=True)
            client.wait_for_no_modal()

            _wait_for_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is True
                    and str(r.get("record_status", "")).startswith("CSV: recording ")
                ),
                "live CSV recording started",
            )
            time.sleep(0.6)

            _wait_record_action_enabled(client)
            client.trigger_action(ui_id="menu.rec.toggle")
            _wait_for_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is False
                    and "csv: saved" in str(r.get("record_status", "")).lower()
                ),
                "live CSV recording saved",
            )
            assert csv_path.is_file()
            with csv_path.open("r", encoding="utf-8", newline="") as fh:
                parsed_rows = list(csv.reader(fh))
            assert len(parsed_rows) >= 3, f"Expected header + >=2 data rows, got {parsed_rows!r}"
            header = parsed_rows[0]
            assert header[0] == "time_s"
            # CsvLogRecorder uses "<label> (<unit>)" headers ("engine rpm (rpm)" for DBC).
            rpm_cols = [
                idx
                for idx, name in enumerate(header)
                if name.strip().lower().startswith("engine rpm") or "engine_rpm" in name.lower()
            ]
            assert rpm_cols, f"Recorded CSV header missing engine rpm column: {header!r}"
            rpm_idx = rpm_cols[0]
            rpm_values = [float(r[rpm_idx]) for r in parsed_rows[1:] if r[rpm_idx].strip()]
            assert rpm_values, "Recorded CSV contained no numeric engine rpm values"
            assert all(math.isclose(val, 4200.0, abs_tol=2.0) for val in rpm_values)

            # Part C: Reload the recorded CSV, TRC, and MLG into Replay via menu.file.open.
            csv_replay = _open_replay_via_ui(session, mcp, csv_path, expected_kind="CSV")
            assert float(csv_replay["duration_s"]) > 0.0
            _pause_replay_via_ui(client, mcp)
            channels_doc = _parse_mcp_payload(
                mcp.call_tool("list_channels", {"search": "engine_rpm"})
            )
            channel_rows = channels_doc.get("channels", [])
            assert isinstance(channel_rows, list) and channel_rows
            rpm_keys = [
                str(row["key"])
                for row in channel_rows
                if isinstance(row, dict)
                and isinstance(row.get("value"), (int, float))
                and not isinstance(row.get("value"), bool)
            ]
            assert rpm_keys, f"No active engine_rpm channel after CSV reload: {channel_rows!r}"
            dbc_rpm = _DBC_CHANNELS["engine_rpm"]
            target_key = dbc_rpm if dbc_rpm in rpm_keys else rpm_keys[0]
            snap = _parse_mcp_payload(
                mcp.call_tool("get_live_snapshot", {"channels": [target_key]})
            )
            assert snap.get("mode") == "replay"
            assert float(snap["values"][target_key]) == pytest.approx(4200.0, abs=2.0)

            trc_replay = _open_replay_via_ui(session, mcp, trc_path, expected_kind="TRC")
            assert float(trc_replay["duration_s"]) > 0.0
            assert trc_path.name in _widget_text(client, "replay.file")

            mlg_replay = _open_replay_via_ui(session, mcp, mlg_path, expected_kind="MLG")
            assert float(mlg_replay["duration_s"]) > 0.0
            assert mlg_path.name in _widget_text(client, "replay.file")
        finally:
            _dismiss_active_modal_if_any(session)


def test_replay_transport_bar_and_export_loop_dialog(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "transport_demo.csv")
    export_path = tmp_path / "loop_excerpt.csv"

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        loaded = _open_replay_via_ui(session, mcp, replay_csv, expected_kind="CSV")
        duration_s = float(loaded["duration_s"])
        assert duration_s == pytest.approx(19.9, abs=0.05)

        client.wait_for({"ui_id": "replay.bar", "visible_only": True})
        assert replay_csv.name in _widget_text(client, "replay.file")
        assert "/ 0:19.9" in _widget_text(client, "replay.time")

        # Verify play/pause toggling.
        _wait_for_section(mcp, "replay", lambda r: r.get("phase") == "playing", "auto-play")
        paused = _pause_replay_via_ui(client, mcp)
        paused_pos = float(paused["position_s"])
        time.sleep(0.35)
        still_paused = _get_section(mcp, "replay")
        assert still_paused.get("phase") == "paused"
        assert abs(float(still_paused["position_s"]) - paused_pos) <= 0.02

        client.click({"ui_id": "replay.play"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: (
                r.get("phase") == "playing" and float(r.get("position_s", 0.0)) > paused_pos + 0.15
            ),
            "replay cursor advances while playing",
        )

        # Verify playback speed selector.
        assert _widget_text(client, "replay.speed", "current_text") == "1x"
        client.select_combo({"ui_id": "replay.speed"}, text="4x")
        fast_state = _wait_for_section(
            mcp,
            "replay",
            lambda r: math.isclose(float(r.get("speed", 0.0)), 4.0, abs_tol=0.01),
            "replay speed set to 4x",
        )
        fast_start = float(fast_state["position_s"])
        _wait_for_section(
            mcp,
            "replay",
            lambda r: float(r.get("position_s", 0.0)) >= fast_start + 0.6,
            "replay advances at 4x speed",
        )
        assert _widget_text(client, "replay.speed", "current_text") == "4x"
        client.select_combo({"ui_id": "replay.speed"}, text="1x")
        _wait_for_section(
            mcp,
            "replay",
            lambda r: math.isclose(float(r.get("speed", 0.0)), 1.0, abs_tol=0.01),
            "replay speed restored to 1x",
        )

        # Pause and verify seeking via scrubber click and mouse_drag.
        _pause_replay_via_ui(client, mcp)
        scrubber_geom = client.get_widget_info({"ui_id": "replay.scrubber"})["geometry"]
        scrub_w, scrub_y = int(scrubber_geom["w"]), int(scrubber_geom["h"]) // 2

        client.click(
            {"ui_id": "replay.scrubber"}, pos=(round(scrub_w * 0.25), scrub_y), resolve_child=False
        )
        _wait_for_section(
            mcp,
            "replay",
            lambda r: 3.5 <= float(r.get("position_s", -1.0)) <= 6.5,
            "scrubber click seeks near 25%",
        )

        client.mouse_drag(
            {"ui_id": "replay.scrubber"},
            source_pos=(round(scrub_w * 0.25), scrub_y),
            dx=round(scrub_w * 0.45),
            dy=0,
            steps=10,
        )
        _wait_for_section(
            mcp,
            "replay",
            lambda r: 11.5 <= float(r.get("position_s", -1.0)) <= 16.5,
            "scrubber drag seeks near 70%",
        )

        # Select loop A/B range and toggle looping.
        client.click(
            {"ui_id": "replay.scrubber"}, pos=(round(scrub_w * 0.20), scrub_y), resolve_child=False
        )
        in_seek = _wait_for_section(
            mcp,
            "replay",
            lambda r: 2.5 <= float(r.get("position_s", -1.0)) <= 5.5,
            "seek to loop IN position near 20%",
        )
        in_pos = float(in_seek["position_s"])
        client.click({"ui_id": "replay.in"})
        _wait_for_section(
            mcp,
            "replay",
            lambda r: (
                isinstance(r.get("loop_in_s"), (int, float))
                and abs(float(r["loop_in_s"]) - in_pos) <= 0.15
            ),
            "loop IN point set",
        )

        client.click(
            {"ui_id": "replay.scrubber"}, pos=(round(scrub_w * 0.50), scrub_y), resolve_child=False
        )
        out_seek = _wait_for_section(
            mcp,
            "replay",
            lambda r: 8.0 <= float(r.get("position_s", -1.0)) <= 12.0,
            "seek to loop OUT position near 50%",
        )
        out_pos = float(out_seek["position_s"])
        assert out_pos > in_pos + 2.0
        client.click({"ui_id": "replay.out"})
        loop_bounds = _wait_for_section(
            mcp,
            "replay",
            lambda r: (
                isinstance(r.get("loop_out_s"), (int, float))
                and abs(float(r["loop_out_s"]) - out_pos) <= 0.15
            ),
            "loop OUT point set",
        )
        region_info = client.wait_for({"ui_id": "replay.region", "visible_only": True})
        assert "-" in str(region_info.get("text", ""))

        initial_loop = bool(loop_bounds.get("loop"))
        client.click({"ui_id": "replay.loop"})
        _wait_for_section(
            mcp, "replay", lambda r: bool(r.get("loop")) is (not initial_loop), "loop toggled"
        )
        if initial_loop:
            client.click({"ui_id": "replay.loop"})
            _wait_for_section(
                mcp, "replay", lambda r: bool(r.get("loop")) is True, "loop re-enabled"
            )
        else:
            # Enabling loop while paused at loop_out wraps the cursor back to loop_in.
            _wait_for_section(
                mcp,
                "replay",
                lambda r: abs(float(r.get("position_s", -1.0)) - in_pos) <= 0.3,
                "loop enable wraps cursor to loop IN",
            )

        # Open ExportLoopDialog, verify format radios for CSV source, and export bounded subset.
        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        _assert_export_loop_radios(client, mlg_enabled=False, trc_enabled=False)

        client.set_text({"ui_id": "dialog.export_loop.path"}, str(export_path))
        client.click({"ui_id": "dialog.export_loop.export_btn"})
        client.wait_for_no_modal()

        expected_note = f"saved {export_path.name}"
        _wait_until(
            lambda: (
                export_path.is_file()
                and export_path.stat().st_size > 0
                and expected_note in _widget_text(client, "replay.file")
            ),
            timeout=10.0,
            description=f"loop export finished ({export_path.name})",
        )

        with export_path.open("r", encoding="utf-8", newline="") as fh:
            exported_rows = list(csv.reader(fh))
        assert len(exported_rows) >= 2
        header = exported_rows[0]
        assert header[0] == "time_s"
        data_rows = exported_rows[1:]
        assert 1 <= len(data_rows) < 200
        assert float(data_rows[0][0]) == pytest.approx(0.0, abs=0.01)
        exported_span = float(data_rows[-1][0])
        assert exported_span == pytest.approx(out_pos - in_pos, abs=0.5)
    finally:
        _dismiss_active_modal_if_any(session)


def test_mlg_format_loader_via_ui_and_channels(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    fields = (
        ("Date", "s", "Time", _MLG_U32, _MLG_DATE, 1.0, 0.0, 0),
        ("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),
        ("engine_rpm", "RPM", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 0),
        ("coolant_temp_c", "degC", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
        ("throttle_pct", "%", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
        ("battery_v", "V", "Electrical", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 2),
        # Raw 240.0 with transform=100.0 and scale=0.5 decodes to (240 + 100) * 0.5 = 170.0.
        ("MLG Custom Boost", "kPa", "MLG Test", _MLG_F32, _MLG_FLOAT, 0.5, 100.0, 1),
    )
    rows = [
        (
            round(idx * 0.1, 3),
            (
                1_767_225_600 + int(idx * 0.1),
                round(idx * 0.1, 3),
                3250.0,
                91.5,
                48.0,
                13.85,
                240.0,
            ),
        )
        for idx in range(40)
    ]
    mlg_path = _write_mlvlg_v2(
        tmp_path / "synthetic_drive.mlg",
        fields=fields,
        rows=rows,
        markers=((1.5, "Peak Boost"),),
    )

    session = studio_launcher(demo=False, no_auto_connect=True)
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        loaded = _open_replay_via_ui(session, mcp, mlg_path, expected_kind="MLG")
        assert float(loaded["duration_s"]) == pytest.approx(3.9, abs=0.05)
        assert int(loaded.get("events_count", 0)) >= 1
        _pause_replay_via_ui(client, mcp)

        channels_doc = _parse_mcp_payload(mcp.call_tool("list_channels", {}))
        channel_keys = {
            str(item["key"])
            for item in channels_doc.get("channels", [])
            if isinstance(item, dict) and item.get("key")
        }
        expected_keys = {
            "engine_rpm",
            "coolant_temp_c",
            "throttle_pct",
            "battery_v",
            "mlg_custom_boost",
        }
        assert expected_keys.issubset(channel_keys), (
            f"Missing MLG channels: {sorted(expected_keys - channel_keys)}"
        )

        snap = _parse_mcp_payload(
            mcp.call_tool("get_live_snapshot", {"channels": sorted(expected_keys)})
        )
        assert snap.get("mode") == "replay"
        vals = snap["values"]
        assert float(vals["engine_rpm"]) == pytest.approx(3250.0, abs=0.5)
        assert float(vals["coolant_temp_c"]) == pytest.approx(91.5, abs=0.2)
        assert float(vals["throttle_pct"]) == pytest.approx(48.0, abs=0.2)
        assert float(vals["battery_v"]) == pytest.approx(13.85, abs=0.05)
        assert float(vals["mlg_custom_boost"]) == pytest.approx(170.0, abs=0.2)

        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        _assert_export_loop_radios(client, mlg_enabled=True, trc_enabled=False)
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)


def test_trc_format_loader_and_can_decoder_replay(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    # DbcCanPlugin registers only a live CAN tap, not a replay can_decoder provider.
    # Register a test-local Plugin API v1.0 can_decoder to verify TRC replay decoding.
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    dbc_path = tmp_path / "synth_dbc.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=3100.0,
        coolant_c=92.0,
        throttle_pct=55.0,
        vbat_v=13.7,
    )
    frames = [(round(idx * 0.1, 3), can_id, payload) for idx in range(41)]
    trc_path = _write_pcan_trc_v1_1(tmp_path / "synthetic_can.trc", frames)

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(plugin_root,),
        extra_enabled_plugins=(_TRC_DECODER_PLUGIN_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _load_dbc_via_ui(session, dbc_path)
        loaded = _open_replay_via_ui(session, mcp, trc_path, expected_kind="TRC")
        assert float(loaded["duration_s"]) == pytest.approx(4.0, abs=0.05)
        _pause_replay_via_ui(client, mcp)

        expected_values = {
            "engine_rpm": 3100.0,
            "coolant_temp_c": 92.0,
            "throttle_pct": 55.0,
            "battery_v": 13.7,
        }
        snap = _parse_mcp_payload(
            mcp.call_tool("get_live_snapshot", {"channels": list(expected_values)})
        )
        assert snap.get("mode") == "replay"
        vals = snap["values"]
        assert float(vals["engine_rpm"]) == pytest.approx(3100.0, abs=0.5)
        assert float(vals["coolant_temp_c"]) == pytest.approx(92.0, abs=1.0)
        assert float(vals["throttle_pct"]) == pytest.approx(55.0, abs=0.6)
        assert float(vals["battery_v"]) == pytest.approx(13.7, abs=0.05)

        client.click({"ui_id": "replay.export"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.export_loop")
        _assert_export_loop_radios(client, mlg_enabled=False, trc_enabled=True)
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)
