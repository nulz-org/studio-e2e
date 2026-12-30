"""E2E tests covering MCP read/replay/recording/virtual/workspace/ROM/UI/chat tools."""

from __future__ import annotations

import base64
import csv
import datetime as dt
import json
import math
import struct
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import create_mock_cli_wrapper
from lab.virtual_ecu.rom_fixture import (
    FUEL_MAIN_MIRROR_ADDR,
    SYNTH_ROM_ID,
    build_synthetic_rom_image,
)
from visual.scenes import build_deterministic_replay_csv

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"

_MLG_FORMAT_VERSION = 2
_MLG_HEADER_SIZE = 24
_MLG_FIELD_SIZE = 89
_MLG_NAME_SIZE = 34
_MLG_UNITS_SIZE = 10
_MLG_CATEGORY_SIZE = 34
_MLG_TICKS_PER_SECOND = 100_000
_MLG_U32 = 4
_MLG_F32 = 7
_MLG_FLOAT = 0
_MLG_DATE = 3


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP tool error, got {result!r}"
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return json.dumps(result)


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


def _make_png_bytes(width: int = 8, height: int = 8) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + b"\x20\x80\xff" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        _PNG_SIG
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _encode_mlg_text(text: str, size: int) -> bytes:
    raw = text.encode("ascii")
    return raw + bytes(size - len(raw))


def _write_mlg_sample(dest: Path) -> Path:
    fields: tuple[tuple[str, str, str, int, int, float, float, int], ...] = (
        ("Date", "s", "Time", _MLG_U32, _MLG_DATE, 1.0, 0.0, 0),
        ("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 3),
        ("engine_rpm", "RPM", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 0),
        ("throttle_pct", "%", "Engine", _MLG_F32, _MLG_FLOAT, 1.0, 0.0, 1),
    )
    fmt_map = {_MLG_U32: "I", _MLG_F32: "f"}
    rec_struct = struct.Struct(">" + "".join(fmt_map[f[3]] for f in fields))
    data_begin = _MLG_HEADER_SIZE + len(fields) * _MLG_FIELD_SIZE
    chunks = [
        struct.pack(
            ">6sHIIIHH",
            b"MLVLG",
            _MLG_FORMAT_VERSION,
            1_767_225_600,
            0,
            data_begin,
            rec_struct.size,
            len(fields),
        )
    ]
    for name, units, category, ftype, style, scale, transform, digits in fields:
        chunks.append(
            b"".join(
                (
                    struct.pack(">B", ftype),
                    _encode_mlg_text(name, _MLG_NAME_SIZE),
                    _encode_mlg_text(units, _MLG_UNITS_SIZE),
                    struct.pack(">Bffb", style, scale, transform, digits),
                    _encode_mlg_text(category, _MLG_CATEGORY_SIZE),
                )
            )
        )
    for idx in range(30):
        t_s = round(idx * 0.1, 3)
        ticks = round(t_s * _MLG_TICKS_PER_SECOND) & 0xFFFF
        packed = rec_struct.pack(1_767_225_600 + int(t_s), t_s, 1500.0 + idx * 50.0, 20.0 + idx)
        chunks.append(
            bytes((0, idx & 0xFF))
            + struct.pack(">H", ticks)
            + packed
            + bytes((sum(packed) & 0xFF,))
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"".join(chunks))
    return dest


def _write_trc_sample(dest: Path) -> Path:
    start_epoch = 1_767_225_600.0
    local_naive = (
        dt.datetime.fromtimestamp(start_epoch, tz=dt.UTC).astimezone().replace(tzinfo=None)
    )
    ole_epoch = dt.datetime(1899, 12, 30, tzinfo=dt.UTC).replace(tzinfo=None)
    ole_days = (local_naive - ole_epoch).total_seconds() / 86400.0
    lines = [
        ";$FILEVERSION=1.1",
        f";$STARTTIME={ole_days:.12f}",
        f"; Start time: {local_naive.isoformat(timespec='microseconds')} (local time)",
        f"; Unix start seconds: {start_epoch:.9f}",
        "; Number) Offset(ms) Type ID DLC Data",
    ]
    for idx in range(1, 26):
        payload = struct.pack("<HBBHH", 4000 + idx * 100, 128, 70, 13700, 0)
        lines.append(f"{idx:8d}) {(idx - 1) * 100.0:.6f} Rx 0200 8 {payload.hex(' ').upper()}")
    dest.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return dest


def _write_candump_sample(dest: Path) -> Path:
    base_ts = 1_767_225_600.0
    lines: list[str] = []
    for idx in range(25):
        payload = struct.pack("<HBBHH", 4000 + idx * 80, 128, 60, 13600, 0)
        lines.append(f"({base_ts + idx * 0.1:.6f}) vcan0 200#{payload.hex().upper()}")
    dest.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return dest


def _open_agent_chat_dock(session: StudioSession) -> None:
    client = session.client
    state = client.wait_for_state(
        lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
        timeout=15.0,
        description="agent plugin and MCP server ready",
    )
    dock_states = state.get("dock_states")
    visible = bool(
        isinstance(dock_states, dict)
        and isinstance(dock_states.get("agent_chat"), dict)
        and dock_states["agent_chat"].get("visible")
    )
    if not visible:
        toggle_query = client.query({"ui_id": "agent.btn.toggle"}, limit=1)
        if int(toggle_query.get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: bool(
                isinstance(s.get("dock_states"), dict)
                and isinstance(s["dock_states"].get("agent_chat"), dict)
                and s["dock_states"]["agent_chat"].get("visible")
            ),
            timeout=10.0,
            description="agent_chat dock visible",
        )
    client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
    client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _read_mcp_turn_records(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            doc = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("mcp_url"), str) and doc["mcp_url"].strip():
            records.append(doc)
    return records


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _extract_latest_attachment_id(prompt: str, label_hint: str) -> str:
    start_tag = "<workbench_context>"
    end_tag = "</workbench_context>"
    s_idx = prompt.find(start_tag)
    e_idx = prompt.rfind(end_tag)
    ctx = prompt[s_idx + len(start_tag) : e_idx] if (s_idx >= 0 and e_idx > s_idx) else ""
    fallback = ""
    for line in ctx.splitlines():
        cleaned = line.strip()
        if not cleaned.startswith("- {"):
            continue
        try:
            obj = json.loads(cleaned[2:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            raw_id = obj.get("id")
            if isinstance(raw_id, str):
                blob = json.dumps(obj)
                if label_hint in blob:
                    return raw_id
                fallback = raw_id
    assert fallback, f"No attachment entry found in prompt context: {ctx!r}"
    return fallback


def _send_and_wait_turn(
    session: StudioSession,
    cli_log_path: Path,
    prompt_text: str,
) -> dict[str, Any]:
    client = session.client
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, prompt_text)
    client.click({"ui_id": "dock.agent_chat.send_btn"})
    deadline = time.monotonic() + 20.0
    while True:
        matches = [
            rec
            for rec in _read_mcp_turn_records(cli_log_path)
            if prompt_text in str(rec.get("prompt") or "")
        ]
        if matches and _is_chat_idle(session):
            return matches[-1]
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for chat turn {prompt_text!r}")
        time.sleep(0.05)


def test_mcp_state_slices_series_pagination_recording_replay_and_excerpts(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    replay_csv = build_deterministic_replay_csv(tmp_path / "mcp_replay.csv")
    replay_mlg = _write_mlg_sample(tmp_path / "mcp_replay.mlg")
    replay_trc = _write_trc_sample(tmp_path / "mcp_replay.trc")
    replay_candump = _write_candump_sample(tmp_path / "mcp_replay.log")

    session = studio_launcher(demo=True, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    # 1. All get_dashboard_state slices
    summary = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "summary"}))
    assert "connection" in summary and "health" in summary and "ui" in summary
    for single_slice in ("connection", "health", "replay", "recording", "rom", "workspace", "ui"):
        payload = _parse_tool_payload(
            mcp.call_tool("get_dashboard_state", {"section": single_slice})
        )
        assert payload["section"] == single_slice
        assert isinstance(payload[single_slice], dict)
    all_state = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "all"}))
    assert isinstance(all_state.get("settings"), dict)
    assert all_state["rom"]["loaded"] is False

    # 2. Live recording + live marker + list_recordings
    _wait_until(
        lambda: bool(
            _parse_tool_payload(mcp.call_tool("list_channels", {"only_active": True}))["channels"]
        ),
        timeout=10.0,
        description="demo telemetry populated active channels",
    )
    rec_status0 = _parse_tool_payload(mcp.call_tool("control_recording", {"action": "status"}))
    assert rec_status0["recording"] is False

    rec_start = _parse_tool_payload(
        mcp.call_tool("control_recording", {"action": "start", "filename_prefix": "mcp_cap"})
    )
    assert rec_start["recording"] is True
    mlg_path = Path(rec_start["mlg_path"])

    time.sleep(0.6)
    rec_status1 = _parse_tool_payload(mcp.call_tool("control_recording", {"action": "status"}))
    assert rec_status1["recording"] is True

    live_marker = _parse_tool_payload(
        mcp.call_tool("manage_markers", {"action": "add", "label": "LiveRecMark"})
    )
    assert live_marker["action"] == "add"
    assert live_marker["marker"]["label"] == "LiveRecMark"

    rec_stop = _parse_tool_payload(mcp.call_tool("control_recording", {"action": "stop"}))
    assert rec_stop["was_recording"] is True
    assert rec_stop["recording"] is False
    _wait_until(
        lambda: mlg_path.is_file() and mlg_path.stat().st_size > 0,
        timeout=10.0,
        description=f"AsyncMlgWriter flushed {mlg_path.name}",
    )

    recs = _parse_tool_payload(
        mcp.call_tool("list_recordings", {"directory": str(mlg_path.parent), "search": "mcp_cap"})
    )
    assert recs["count"] >= 1
    assert any(Path(r["path"]).name == mlg_path.name for r in recs["recordings"])

    # 3. Replay control (all 12 actions) + markers (add/batch/rename/remove/clear)
    opened_csv = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "open", "path": str(replay_csv), "paused": True})
    )
    assert opened_csv["kind"] == "CSV"
    assert opened_csv["playing"] is False

    played = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "play"}))
    assert played["playing"] is True
    paused = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "pause"}))
    assert paused["playing"] is False
    toggled = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "toggle_play"}))
    assert toggled["playing"] is True
    toggled_back = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "toggle_play"}))
    assert toggled_back["playing"] is False

    seeked = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "seek", "position_s": 5.0})
    )
    assert seeked["position_s"] == pytest.approx(5.0, abs=0.15)
    stepped = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "step", "delta_s": 1.0})
    )
    assert stepped["position_s"] > 5.0

    sped = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "set_speed", "speed": 2.0})
    )
    assert sped["speed"] == pytest.approx(2.0, abs=0.01)

    loop_in = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "set_loop_in", "position_s": 2.0})
    )
    assert loop_in["loop_in"] == pytest.approx(2.0, abs=0.05)
    loop_out = _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "set_loop_out", "position_s": 8.0})
    )
    assert loop_out["loop_out"] == pytest.approx(8.0, abs=0.05)
    loop_set = _parse_tool_payload(
        mcp.call_tool(
            "control_replay",
            {"action": "set_loop", "enabled": True, "loop_in": 3.0, "loop_out": 9.0},
        )
    )
    assert loop_set["loop"] is True
    assert loop_set["loop_in"] == pytest.approx(3.0, abs=0.05)
    assert loop_set["loop_out"] == pytest.approx(9.0, abs=0.05)

    reset_accel = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "reset_accel"}))
    assert reset_accel["ok"] is True

    # 4. query_series + ReadResults pagination + expected_revision conflict check
    csv_channels = [
        c["key"]
        for c in _parse_tool_payload(mcp.call_tool("list_channels", {}))["channels"]
        if isinstance(c, dict) and isinstance(c.get("key"), str)
    ]
    rpm_key = next(k for k in csv_channels if "rpm" in k.lower())

    full_series = _parse_tool_payload(
        mcp.call_tool("query_series", {"channels": [rpm_key], "use_loop": True, "max_points": 200})
    )
    assert full_series["source"] == "replay"
    assert full_series["raw_sample_count"] > 0

    page1 = _parse_tool_payload(
        mcp.call_tool(
            "query_series",
            {"channels": [rpm_key], "t_start": 0.0, "t_end": 19.0, "max_points": 200, "limit": 256},
        )
    )
    assert "revision" in page1 and "nextOffset" in page1 and "next" in page1
    chunks = [page1["text"]]
    cursor = page1
    while cursor.get("nextOffset") is not None:
        nxt = cursor["next"]
        cursor = _parse_tool_payload(mcp.call_tool(nxt["tool"], nxt["arguments"]))
        chunks.append(cursor["text"])
    rebuilt = json.loads("".join(chunks))
    assert rebuilt["returned_points"] > 0
    assert rpm_key in rebuilt["series"]

    bad_rev_res = mcp.call_tool(
        "query_series",
        {
            "channels": [rpm_key],
            "t_start": 0.0,
            "t_end": 19.0,
            "max_points": 200,
            "offset": 0,
            "limit": 256,
            "expected_revision": "0" * 64,
        },
    )
    assert "snapshot" in _tool_error_text(bad_rev_res).lower()

    # 5. compute_channel_stats with and without where predicate
    stats_all = _parse_tool_payload(
        mcp.call_tool(
            "compute_channel_stats",
            {"channels": [rpm_key], "t_start": 0.0, "t_end": 19.0},
        )
    )
    assert stats_all["matched_samples"] == stats_all["total_samples"] > 0
    mid_rpm = float(stats_all["stats"][rpm_key]["p50"])
    stats_filtered = _parse_tool_payload(
        mcp.call_tool(
            "compute_channel_stats",
            {
                "channels": [rpm_key],
                "t_start": 0.0,
                "t_end": 19.0,
                "where": [{"channel": rpm_key, "op": ">=", "value": mid_rpm}],
            },
        )
    )
    assert 0 < stats_filtered["matched_samples"] <= stats_all["total_samples"]
    assert float(stats_filtered["stats"][rpm_key]["min"]) >= mid_rpm - 1e-3

    # Clear loop after testing use_loop
    cleared = _parse_tool_payload(mcp.call_tool("control_replay", {"action": "clear_loop"}))
    assert cleared["loop"] is False and cleared["loop_in"] is None and cleared["loop_out"] is None

    # 6. manage_markers in replay: add (single + batch), rename, remove, clear
    m_single = _parse_tool_payload(
        mcp.call_tool("manage_markers", {"action": "add", "time_s": 4.0, "label": "SingleM"})
    )
    assert m_single["marker"]["label"] == "SingleM"
    m_batch = _parse_tool_payload(
        mcp.call_tool(
            "manage_markers",
            {
                "action": "add",
                "markers": [
                    {"time_s": 7.0, "label": "BatchA"},
                    {"time_s": 10.0, "label": "BatchB"},
                ],
            },
        )
    )
    assert m_batch["count"] == 2
    m_ren = _parse_tool_payload(
        mcp.call_tool(
            "manage_markers",
            {"action": "rename", "time_s": 4.0, "label": "SingleM", "new_label": "RenamedM"},
        )
    )
    assert m_ren["marker"]["label"] == "RenamedM"
    m_rem = _parse_tool_payload(
        mcp.call_tool("manage_markers", {"action": "remove", "time_s": 7.0, "label": "BatchA"})
    )
    assert m_rem["marker"]["label"] == "BatchA"
    m_clr = _parse_tool_payload(mcp.call_tool("manage_markers", {"action": "clear"}))
    assert m_clr["removed_count"] >= 2

    # 7. export_replay_excerpt in all 4 formats: csv, mlg, trc, candump
    csv_exp = _parse_tool_payload(
        mcp.call_tool(
            "export_replay_excerpt",
            {"format": "csv", "start": 1.0, "end": 5.0, "filename": "exp_csv"},
        )
    )
    csv_out = Path(csv_exp["output_path"])
    assert csv_out.is_file() and csv_out.stat().st_size > 0
    with csv_out.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) >= 2 and rows[0][0] == "time_s"

    _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "open", "path": str(replay_mlg), "paused": True})
    )
    mlg_exp = _parse_tool_payload(
        mcp.call_tool(
            "export_replay_excerpt",
            {"format": "mlg", "start": 0.2, "end": 1.8, "filename": "exp_mlg"},
        )
    )
    mlg_out = Path(mlg_exp["output_path"])
    assert mlg_out.is_file() and mlg_out.read_bytes().startswith(b"MLVLG")

    _parse_tool_payload(
        mcp.call_tool("control_replay", {"action": "open", "path": str(replay_trc), "paused": True})
    )
    trc_exp = _parse_tool_payload(
        mcp.call_tool(
            "export_replay_excerpt",
            {"format": "trc", "start": 0.2, "end": 1.5, "filename": "exp_trc"},
        )
    )
    trc_out = Path(trc_exp["output_path"])
    trc_text = trc_out.read_text(encoding="ascii")
    assert trc_text.startswith(";$FILEVERSION=") and " Rx 0200 8 " in trc_text

    _parse_tool_payload(
        mcp.call_tool(
            "control_replay", {"action": "open", "path": str(replay_candump), "paused": True}
        )
    )
    can_exp = _parse_tool_payload(
        mcp.call_tool(
            "export_replay_excerpt",
            {"format": "candump", "start": 0.2, "end": 1.5, "filename": "exp_candump"},
        )
    )
    can_out = Path(can_exp["output_path"])
    can_lines = [ln for ln in can_out.read_text(encoding="ascii").splitlines() if ln.strip()]
    assert len(can_lines) >= 2 and all("vcan0 200#" in ln for ln in can_lines)


def test_mcp_virtuals_rom_history_ui_settings_and_capture(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    diverged_rom = bytearray(build_synthetic_rom_image())
    diverged_rom[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 2] = struct.pack(">H", 1600)
    rom_path = tmp_path / "diverged_8k.bin"
    rom_path.write_bytes(bytes(diverged_rom))

    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    # Wait for live demo catalog
    active_keys: list[str] = []

    def _has_demo_channel() -> bool:
        nonlocal active_keys
        rows = _parse_tool_payload(mcp.call_tool("list_channels", {"only_active": True}))[
            "channels"
        ]
        active_keys = [
            r["key"] for r in rows if isinstance(r, dict) and isinstance(r.get("key"), str)
        ]
        return bool(active_keys)

    _wait_until(_has_demo_channel, timeout=10.0, description="demo active channels available")
    sample_ch = active_keys[0]

    # 1. validate_virtual_formula + manage_virtual + list_virtuals
    v_ok = _parse_tool_payload(
        mcp.call_tool("validate_virtual_formula", {"formula": f"{sample_ch} * 2", "alias": "dbl"})
    )
    assert v_ok["ok"] is True and sample_ch in v_ok["dependencies"]

    v_syn = _parse_tool_payload(
        mcp.call_tool("validate_virtual_formula", {"formula": f"{sample_ch} + * 2"})
    )
    assert v_syn["ok"] is False and v_syn["error"]

    v_missing = _parse_tool_payload(
        mcp.call_tool("validate_virtual_formula", {"formula": "nonexistent_channel_xyz + 1"})
    )
    assert v_missing["ok"] is False and v_missing["error"]

    v_cycle = _parse_tool_payload(
        mcp.call_tool(
            "validate_virtual_formula",
            {"formula": "fx:self_cycle + 1", "alias": "self_cycle"},
        )
    )
    assert v_cycle["ok"] is False and v_cycle["error"]

    created_v = _parse_tool_payload(
        mcp.call_tool(
            "manage_virtual",
            {
                "action": "create",
                "name": "Double Sample",
                "alias": "dbl_sample",
                "formula": f"{sample_ch} * 2",
                "unit": "u",
            },
        )
    )
    v_id = created_v["virtual"]["id"]
    v_list1 = _parse_tool_payload(mcp.call_tool("list_virtuals"))
    assert any(item["id"] == v_id for item in v_list1["virtuals"])

    _parse_tool_payload(
        mcp.call_tool(
            "manage_virtual",
            {
                "action": "update",
                "id": v_id,
                "formula": f"{sample_ch} * 3",
                "name": "Triple Sample",
            },
        )
    )
    v_list2 = _parse_tool_payload(mcp.call_tool("list_virtuals"))
    updated_v = next(item for item in v_list2["virtuals"] if item["id"] == v_id)
    assert updated_v["name"] == "Triple Sample" and "* 3" in updated_v["formula"]

    _parse_tool_payload(mcp.call_tool("manage_virtual", {"action": "delete", "id": v_id}))
    v_list3 = _parse_tool_payload(mcp.call_tool("list_virtuals"))
    assert all(item["id"] != v_id for item in v_list3["virtuals"])

    # 2. open_rom_session + open_rom_table + rom_history_action (all 7 actions)
    rom_opened = _parse_tool_payload(
        mcp.call_tool("open_rom_session", {"action": "open", "path": str(rom_path)})
    )
    assert rom_opened["rom_id"] == SYNTH_ROM_ID

    rom_w = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {"action": "open_rom_table", "table_id": "fuel_main", "select_cells": [[0, 0]]},
        )
    )
    rom_widget_id = rom_w["widget_id"]
    assert rom_w["table_id"] == "fuel_main" and rom_widget_id

    resync = _parse_tool_payload(
        mcp.call_tool("rom_history_action", {"action": "resync_mirrors", "table_id": "fuel_main"})
    )
    assert resync["changed"] is True
    assert resync["mirror_mismatches"] == 0

    def _set_cell(table_id: str, row: int, col: int, value: float) -> None:
        rev = int(_parse_tool_payload(mcp.call_tool("get_rom_info"))["revision"])
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": table_id,
                    "op": "set_cells",
                    "expected_revision": rev,
                    "rationale": f"MCP history edit {table_id}[{row},{col}]",
                    "updates": [{"row": row, "col": col, "value": value}],
                },
            )
        )

    def _cell_val(table_id: str, row: int, col: int) -> float:
        tbl = _parse_tool_payload(mcp.call_tool("read_rom_table", {"table_id": table_id}))
        return float(tbl["values"][row][col])

    orig_00 = _cell_val("fuel_main", 0, 0)
    orig_01 = _cell_val("fuel_main", 0, 1)

    _set_cell("fuel_main", 0, 0, 13.0)
    undo_res = _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "undo"}))
    assert undo_res["changed"] is True
    assert math.isclose(_cell_val("fuel_main", 0, 0), orig_00, abs_tol=1e-4)

    redo_res = _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "redo"}))
    assert redo_res["changed"] is True
    assert math.isclose(_cell_val("fuel_main", 0, 0), 13.0, abs_tol=1e-4)

    _set_cell("fuel_main", 0, 1, 13.1)
    short_undo = _parse_tool_payload(
        mcp.call_tool("rom_history_action", {"action": "undo_short_term", "table_id": "fuel_main"})
    )
    assert short_undo["changed"] is True
    assert math.isclose(_cell_val("fuel_main", 0, 0), orig_00, abs_tol=1e-4)
    assert math.isclose(_cell_val("fuel_main", 0, 1), orig_01, abs_tol=1e-4)

    _set_cell("fuel_main", 0, 0, 12.8)
    _set_cell("fuel_main", 0, 1, 12.9)
    rev_cells = _parse_tool_payload(
        mcp.call_tool(
            "rom_history_action",
            {"action": "revert_cells", "table_id": "fuel_main", "cells": [[0, 0]]},
        )
    )
    assert rev_cells["changed"] is True
    assert math.isclose(_cell_val("fuel_main", 0, 0), orig_00, abs_tol=1e-4)
    assert math.isclose(_cell_val("fuel_main", 0, 1), 12.9, abs_tol=1e-4)

    rev_tbl = _parse_tool_payload(
        mcp.call_tool("rom_history_action", {"action": "revert_table", "table_id": "fuel_main"})
    )
    assert rev_tbl["changed"] is True
    assert math.isclose(_cell_val("fuel_main", 0, 1), orig_01, abs_tol=1e-4)

    _set_cell("fuel_main", 0, 0, 12.5)
    _set_cell("boost_target", 0, 0, 120.0)
    rev_all = _parse_tool_payload(mcp.call_tool("rom_history_action", {"action": "revert_all"}))
    assert rev_all["changed"] is True
    assert rev_all["total_modified_cells"] == 0

    # 3. update_ui_settings: valid keys + FORBIDDEN_PERSISTED_KEYS rejection
    ui_upd = _parse_tool_payload(
        mcp.call_tool(
            "update_ui_settings",
            {
                "theme": "day",
                "ui_rate": 20,
                "show_fps_overlay": True,
                "health_footer_expanded": True,
                "agent": {"auto_compact": False},
            },
        )
    )
    assert ui_upd["updated"]["show_fps_overlay"] is True
    assert ui_upd["updated"]["ui_rate"] == 20
    _parse_tool_payload(mcp.call_tool("update_ui_settings", {"theme": "dark"}))

    for forbidden_key, forbidden_val in (
        ("channel", "can0"),
        ("bitrate", 500000),
        ("listen_only", False),
        ("provider", "python-can"),
        ("vprog", True),
    ):
        err_res = mcp.call_tool("update_ui_settings", {forbidden_key: forbidden_val})
        assert "forbidden" in _tool_error_text(err_res).lower()

    # 4. capture_workbench_image: window, canvas, widget, dock + save_artifact=True
    session.client.wait_for({"ui_id": "dock.rom_tree"})
    for target, extra in (
        ("window", {}),
        ("canvas", {}),
        ("widget", {"widget_id": rom_widget_id}),
        ("dock", {"dock_id": "rom_tree"}),
    ):
        res = mcp.call_tool(
            "capture_workbench_image",
            {"target": target, "save_artifact": True, **extra},
        )
        assert not res.get("isError"), f"capture_workbench_image({target}) failed: {res!r}"
        content = res["content"]
        img_block = next(b for b in content if b.get("type") == "image")
        meta_block = next(b for b in content if b.get("type") == "text")
        assert img_block["mimeType"] == "image/png"
        decoded = base64.b64decode(img_block["data"])
        assert decoded.startswith(_PNG_SIG)
        meta = json.loads(meta_block["text"])
        assert meta["width"] > 0 and meta["height"] > 0
        art_path = Path(meta["artifact_path"])
        assert art_path.is_file() and art_path.read_bytes().startswith(_PNG_SIG)


def test_mcp_tabs_widgets_and_presets_lifecycle(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(demo=True, no_auto_connect=True)
    mcp = session.mcp_http()
    mcp.initialize()

    # 1. manage_tabs: create, select, rename, duplicate, reorder, delete
    tab_a = _parse_tool_payload(
        mcp.call_tool("manage_tabs", {"action": "create", "name": "McpTabA"})
    )["tab_id"]
    _parse_tool_payload(
        mcp.call_tool("manage_tabs", {"action": "rename", "tab_id": tab_a, "name": "McpTabA2"})
    )
    tab_b = _parse_tool_payload(
        mcp.call_tool("manage_tabs", {"action": "duplicate", "tab_id": tab_a, "name": "McpTabB"})
    )["tab_id"]
    _parse_tool_payload(
        mcp.call_tool("manage_tabs", {"action": "reorder", "tab_id": tab_b, "target_index": 0})
    )
    _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "select", "tab_id": tab_a}))
    ws_after_tabs = _parse_tool_payload(mcp.call_tool("get_workspace"))["workspace"]
    assert ws_after_tabs["active"] == tab_a
    assert ws_after_tabs["tabs"][0]["id"] == tab_b

    # 2. manage_widgets: add, update, duplicate, focus, batch, remove
    w_add = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab_a,
                "type": "note",
                "title": "McpNote",
                "options": {"markdown": "hello **mcp**"},
            },
        )
    )
    w_id = w_add["widget_id"]
    _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab_a,
                "widget_id": w_id,
                "title": "McpNoteUpdated",
                "options": {"markdown": "updated"},
            },
        )
    )
    w_dup = _parse_tool_payload(
        mcp.call_tool("manage_widgets", {"action": "duplicate", "tab_id": tab_a, "widget_id": w_id})
    )["widget_id"]
    focused = _parse_tool_payload(
        mcp.call_tool("manage_widgets", {"action": "focus", "widget_id": w_id})
    )
    assert focused["focused"] is True
    batch = _parse_tool_payload(
        mcp.call_tool(
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab_a,
                "operations": [
                    {"action": "add", "type": "note", "title": "BatchNote"},
                    {"action": "update", "widget_id": w_dup, "title": "DupUpdated"},
                    {"action": "remove", "widget_id": w_dup},
                ],
            },
        )
    )
    assert batch["count"] == 3
    _parse_tool_payload(
        mcp.call_tool("manage_widgets", {"action": "remove", "tab_id": tab_a, "widget_id": w_id})
    )

    # 3. manage_presets: list, save, apply, delete (and built-in / removed-action guards)
    p_saved = _parse_tool_payload(
        mcp.call_tool(
            "manage_presets",
            {"action": "save", "name": "McpPreset", "description": "E2E preset"},
        )
    )
    p_id = p_saved["preset_id"]
    p_list = _parse_tool_payload(mcp.call_tool("manage_presets", {"action": "list"}))
    assert "builtin" not in p_list
    presets_by_id = {p["id"]: p for p in p_list["presets"]}
    assert p_id in presets_by_id and presets_by_id[p_id]["builtin"] is False
    assert "demo-preset" in presets_by_id
    assert presets_by_id["demo-preset"]["builtin"] is True
    assert presets_by_id["demo-preset"]["tabs"] == 8

    # Removed action and built-in protection return validation errors.
    restore_err = _tool_error_text(mcp.call_tool("manage_presets", {"action": "restore_default"}))
    assert "must be one of" in restore_err.lower(), restore_err
    overwrite_err = _tool_error_text(
        mcp.call_tool(
            "manage_presets",
            {"action": "save", "name": "Overwrite Demo", "preset_id": "demo-preset"},
        )
    )
    assert "built-in" in overwrite_err.lower(), overwrite_err
    delete_builtin_err = _tool_error_text(
        mcp.call_tool("manage_presets", {"action": "delete", "preset_id": "demo-preset"})
    )
    assert "built-in" in delete_builtin_err.lower(), delete_builtin_err

    _parse_tool_payload(mcp.call_tool("manage_tabs", {"action": "delete", "tab_id": tab_b}))
    p_applied = _parse_tool_payload(
        mcp.call_tool("manage_presets", {"action": "apply", "preset_id": p_id})
    )
    assert p_applied["preset_id"] == p_id
    assert any(
        t["id"] == tab_b
        for t in _parse_tool_payload(mcp.call_tool("get_workspace"))["workspace"]["tabs"]
    )
    _parse_tool_payload(mcp.call_tool("manage_presets", {"action": "delete", "preset_id": p_id}))
    p_demo = _parse_tool_payload(
        mcp.call_tool("manage_presets", {"action": "apply", "preset_id": "demo-preset"})
    )
    assert p_demo["preset_id"] == "demo-preset"
    demo_ws = _parse_tool_payload(mcp.call_tool("get_workspace"))["workspace"]
    assert len(demo_ws["tabs"]) == 8


def test_mcp_chat_tools_agreements_title_and_attachments(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    cli_log_path = tmp_path / "mock_cli_chat_tools.jsonl"
    wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude")

    long_text = "".join(f"LINE_{idx:03d}_PAYLOAD_0123456789ABCDEF\n" for idx in range(30))
    text_file = tmp_path / "long_notes.txt"
    text_file.write_text(long_text, encoding="utf-8", newline="\n")

    png_bytes = _make_png_bytes(8, 8)
    png_file = tmp_path / "sample_shot.png"
    png_file.write_bytes(png_bytes)

    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        settings_overrides={
            "agent": {
                "engine": "claude",
                "cli_paths": {"claude": str(wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": False,
            }
        },
        extra_env={_CLI_LOG_ENV: str(cli_log_path)},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_agent_chat_dock(session)

        # 1. manage_session_agreements: list, create, update, revoke
        ag0 = _parse_tool_payload(mcp.call_tool("manage_session_agreements", {"action": "list"}))
        assert ag0["agreements"] == []

        ag_created = _parse_tool_payload(
            mcp.call_tool(
                "manage_session_agreements",
                {
                    "action": "create",
                    "title": "AFR floor",
                    "detail": "Keep WOT AFR at or below 11.8.",
                },
            )
        )
        ag_id = ag_created["agreement"]["id"]

        ag1 = _parse_tool_payload(mcp.call_tool("manage_session_agreements", {"action": "list"}))
        assert any(a["id"] == ag_id for a in ag1["agreements"])

        ag_upd = _parse_tool_payload(
            mcp.call_tool(
                "manage_session_agreements",
                {"action": "update", "id": ag_id, "detail": "Keep WOT AFR <= 11.5."},
            )
        )
        assert ag_upd["agreement"]["detail"] == "Keep WOT AFR <= 11.5."

        ag_rev = _parse_tool_payload(
            mcp.call_tool("manage_session_agreements", {"action": "revoke", "id": ag_id})
        )
        assert ag_rev["agreement"]["status"] == "revoked"

        ag_active = _parse_tool_payload(
            mcp.call_tool("manage_session_agreements", {"action": "list"})
        )
        assert all(a["id"] != ag_id for a in ag_active["agreements"])
        ag_all = _parse_tool_payload(
            mcp.call_tool("manage_session_agreements", {"action": "list", "include_revoked": True})
        )
        assert any(a["id"] == ag_id and a["status"] == "revoked" for a in ag_all["agreements"])

        # 2. set_session_title + user_locked protection
        t1 = _parse_tool_payload(mcp.call_tool("set_session_title", {"title": "Fuel map review"}))
        assert t1["updated"] is True and t1["title"] == "Fuel map review"

        client.click({"ui_id": "dock.agent_chat.session_menu_btn"}, async_dispatch=True)
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            timeout=10.0,
            description="session menu opened",
        )
        client.trigger_action(text="Rename Session...", async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "Operator Locked Title",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        t_locked = _parse_tool_payload(
            mcp.call_tool("set_session_title", {"title": "Auto Override Attempt"})
        )
        assert t_locked["updated"] is False
        assert t_locked["reason"] == "user_locked"
        assert t_locked["title"] == "Operator Locked Title"

        # 3. read_chat_attachment: missing ID error
        missing_res = mcp.call_tool("read_chat_attachment", {"attachment_id": "att-does-not-exist"})
        assert "not found" in _tool_error_text(missing_res).lower()

        # 4. read_chat_attachment: paginated text file
        client.click({"ui_id": "dock.agent_chat.add_file_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=text_file, accept=True)
        client.wait_for_no_modal()
        txt_turn = _send_and_wait_turn(session, cli_log_path, "Attach text check")
        txt_att_id = _extract_latest_attachment_id(str(txt_turn["prompt"]), "long_notes.txt")

        p1 = _parse_tool_payload(
            mcp.call_tool(
                "read_chat_attachment",
                {"attachment_id": txt_att_id, "offset": 0, "limit": 256},
            )
        )
        assert p1["next_offset"] is not None
        collected = [p1["text"]]
        off = p1["next_offset"]
        while off is not None:
            pg = _parse_tool_payload(
                mcp.call_tool(
                    "read_chat_attachment",
                    {"attachment_id": txt_att_id, "offset": off, "limit": 256},
                )
            )
            collected.append(pg["text"])
            off = pg["next_offset"]
        assert "".join(collected) == long_text

        # 5. read_chat_attachment: image base64 block
        client.click({"ui_id": "dock.agent_chat.add_file_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=png_file, accept=True)
        client.wait_for_no_modal()
        img_turn = _send_and_wait_turn(session, cli_log_path, "Attach image check")
        img_att_id = _extract_latest_attachment_id(str(img_turn["prompt"]), "sample_shot.png")

        img_res = mcp.call_tool("read_chat_attachment", {"attachment_id": img_att_id})
        assert not img_res.get("isError"), f"Image read failed: {img_res!r}"
        img_block = next(b for b in img_res["content"] if b.get("type") == "image")
        assert img_block["mimeType"] == "image/png"
        assert base64.b64decode(img_block["data"]).startswith(_PNG_SIG)

        # 6. read_chat_attachment: UI element payload (create clean tab/note via UI)
        initial_tab_ids = {tab["id"] for tab in client.get_state()["tabs"]}
        client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "UiAttTab",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(
                tab["id"] not in initial_tab_ids and tab.get("id") == s.get("active_tab_id")
                for tab in s.get("tabs", ())
            ),
            timeout=10.0,
            description="clean UI attachment tab active",
        )
        before_ids = set(client.get_state()["widget_ids"])
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")
        client.select_combo({"ui_id": "dialog.widget_editor.type"}, text="Note")
        client.set_text({"ui_id": "dialog.widget_editor.title"}, "UiAttNote")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()
        after_state = client.wait_for_state(
            lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
            timeout=10.0,
            description="UiAttNote widget created",
        )
        note_id = next(iter(set(after_state["widget_ids"]) - before_ids))
        _open_agent_chat_dock(session)
        agent_dock_state = client.get_state()["dock_states"]["agent_chat"]
        if not agent_dock_state.get("pinned"):
            side = str(agent_dock_state.get("side") or "left")
            client.click({"ui_id": f"dock.panel.{side}.pin"})
            client.wait_for_state(
                lambda s: bool(
                    s["dock_states"]["agent_chat"].get("pinned")
                    and s["dock_states"]["agent_chat"].get("visible")
                ),
                timeout=10.0,
                description="agent_chat dock pinned",
            )
        title_loc = {"ui_id": f"card.{note_id}.title"}
        client.wait_for(title_loc)
        client.click({"ui_id": "dock.agent_chat.pick_btn"})
        client.wait_for_state(
            lambda s: any(
                "Pick Element active" in str(toast.get("text", "")) for toast in s.get("toasts", ())
            ),
            timeout=10.0,
            description="element picker active",
        )
        client.click(title_loc)
        client.wait_for_state(
            lambda s: any(
                "Attached to AI Chat" in str(toast.get("text", "")) for toast in s.get("toasts", ())
            ),
            timeout=10.0,
            description="element picker attached widget",
        )
        ui_turn = _send_and_wait_turn(session, cli_log_path, "Attach ui check")
        ui_att_id = _extract_latest_attachment_id(str(ui_turn["prompt"]), "UiAttNote")

        ui_att = _parse_tool_payload(
            mcp.call_tool("read_chat_attachment", {"attachment_id": ui_att_id})
        )
        assert ui_att["attachment_id"] == ui_att_id
        assert ui_att.get("kind")
        assert isinstance(ui_att.get("payload"), dict)
    finally:
        _dismiss_active_modal_if_any(session)
