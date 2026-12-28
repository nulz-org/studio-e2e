"""Out-of-process E2E coverage for host CAN Tx TRC recording, replay raw bus, and SDK 1.4."""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import (
    VirtualEcuProcess,
    build_synthetic_dbc_text,
    encode_dbc_telemetry_frame,
)
from suites.test_recording_replay_and_formats import (
    _TRC_DECODER_PLUGIN_ID,
    _dismiss_active_modal_if_any,
    _load_dbc_via_ui,
    _open_replay_via_ui,
    _parse_mcp_payload,
    _pause_replay_via_ui,
    _virtual_can_settings,
    _wait_for_section,
    _wait_for_snapshot_values,
    _wait_record_action_enabled,
    _wait_until,
    _write_trc_decoder_plugin,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"

_TRC_ROW_RE = re.compile(
    r"^\s*(\d+)\)\s+(\d+(?:\.\d+)?)\s+(Rx|Tx)\s+([0-9A-Fa-f]{4}|[0-9A-Fa-f]{8})\s+(\d+)\s+(.*)$"
)


def _skip(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    raise AssertionError(reason)


def _call_with_can_confirm(
    mcp: McpHttpClient,
    client: BridgeClient,
    tool: str,
    arguments: dict[str, Any],
    *,
    button_ui_id: str,
) -> dict[str, Any]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(mcp.call_tool, tool, arguments)
        deadline = time.monotonic() + 15.0
        while True:
            if future.done():
                raise AssertionError(
                    f"{tool} completed without opening dialog.can_confirm: {future.result()!r}"
                )
            modal = client.get_state().get("active_modal")
            if isinstance(modal, dict) and modal.get("ui_id") == "dialog.can_confirm":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for dialog.can_confirm during {tool}; last_modal={modal!r}"
                )
            time.sleep(0.05)
        if button_ui_id == "dialog.can_confirm.approve_session_btn":
            btn_info = client.get_widget_info({"ui_id": button_ui_id})
            assert btn_info.get("enabled") is True, (
                f"Expected session grant button enabled: {btn_info!r}"
            )
        client.click({"ui_id": button_ui_id})
        client.wait_for_no_modal(timeout=10.0)
        return future.result(timeout=20.0)


def _parse_trc_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="ascii").splitlines():
        m = _TRC_ROW_RE.match(line)
        if not m:
            continue
        num, off_ms, direction, id_tok, dlc_s, payload_s = m.groups()
        rows.append(
            {
                "num": int(num),
                "offset_ms": float(off_ms),
                "dir": direction,
                "id_tok": id_tok.upper(),
                "can_id": int(id_tok, 16),
                "extended": len(id_tok) == 8,
                "dlc": int(dlc_s),
                "payload": payload_s.strip().upper(),
                "rtr": payload_s.strip().upper() == "RTR",
            }
        )
    return rows


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def test_live_paired_trc_records_host_tx_filters_model_and_replays_in_memory(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Record live host CAN Tx (UDS/ISO-TP, Live Tuning, extended, RTR, spoofed 0x200) to .trc."""
    plugin_root = _write_trc_decoder_plugin(tmp_path / "plugins")
    dbc_path = tmp_path / "tx_trc_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    excerpt_trc = tmp_path / "tx_excerpt.trc"

    _spoof_id, spoof_payload = encode_dbc_telemetry_frame(
        rpm=7900.0,
        coolant_c=118.0,
        throttle_pct=99.0,
        vbat_v=11.1,
    )
    spoof_hex = spoof_payload.hex(" ").upper()

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR, plugin_root),
            extra_enabled_plugins=(_ECU_PACK_ID, _TRC_DECODER_PLUGIN_ID),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _load_dbc_via_ui(session, dbc_path)
            client.click({"ui_id": "shell.btn.connect"})
            _wait_for_section(
                mcp,
                "connection",
                lambda c: (
                    c.get("mode") == "live"
                    and c.get("source_state") == "connected"
                    and c.get("transport_provider") == "e2e-virtual-can"
                    and c.get("control_active") is True
                    and "active/ACK" in str(c.get("source_detail", ""))
                ),
                "active non-listen-only VirtualECU connection",
            )
            _wait_for_snapshot_values(
                mcp,
                {_DBC_RPM_KEY: 2400.0},
                tolerances={_DBC_RPM_KEY: 1.0},
            )

            # Enable paired .trc recording and start live recording.
            client.trigger_action(ui_id="menu.rec.trc")
            _wait_for_section(
                mcp, "recording", lambda r: r.get("record_trc") is True, "record_trc enabled"
            )
            _wait_record_action_enabled(client)
            client.trigger_action(ui_id="menu.rec.toggle")
            started_rec = _wait_for_section(
                mcp,
                "recording",
                lambda r: r.get("recording") is True and isinstance(r.get("trc_path"), str),
                "paired MLG+TRC recording started",
            )
            trc_path = Path(str(started_rec["trc_path"]))
            time.sleep(0.2)

            # 1) Single-frame OBD-II request on 0x7E0 -> 0x7E8 response (grant 0x7E0 for session).
            obd_res = _parse_mcp_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x7E0", "data_hex": "02 01 0C 00 00 00 00 00"}],
                        "rationale": "Record OBD-II Tx/Rx in paired TRC",
                        "expect_response": {
                            "can_ids": ["0x7E8"],
                            "timeout_ms": 2000,
                            "max_frames": 4,
                        },
                    },
                    button_ui_id="dialog.can_confirm.approve_session_btn",
                )
            )
            assert obd_res["transmitted"] is True
            assert obd_res["response"]["count"] >= 1

            # 2) Multi-frame ISO-TP VIN read (0x7E0 request + 0x7E0 FC + 0x7E8 FF/CF).
            vin_res = _parse_mcp_payload(
                mcp.call_tool(
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x7E0", "data_hex": "02 09 02 00 00 00 00 00"}],
                        "rationale": "Record multi-frame ISO-TP Tx/FC/Rx in paired TRC",
                        "expect_response": {
                            "can_ids": ["0x7E8"],
                            "timeout_ms": 2500,
                            "max_frames": 8,
                            "isotp_reassemble": True,
                            "flow_control_tx_id": "0x7E0",
                        },
                    },
                )
            )
            assert vin_res["response"]["isotp"]["complete"] is True
            assert vin_res["response"]["isotp"]["flow_control_sent"] is True

            # 3) Live Tuning ping 0x7A0 -> 0x7A8 response.
            lt_res = _parse_mcp_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [{"can_id": "0x7A0", "data_hex": "01 01 00 00 00 00 00 00"}],
                        "rationale": "Record Live Tuning ping Tx/Rx in paired TRC",
                        "expect_response": {
                            "can_ids": ["0x7A8"],
                            "timeout_ms": 2000,
                            "max_frames": 2,
                        },
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert lt_res["transmitted"] is True
            assert lt_res["response"]["count"] >= 1

            # 4) Extended Tx, RTR Tx with explicit DLC=4, and spoofed Tx/RTR on telemetry ID 0x200.
            mixed_res = _parse_mcp_payload(
                _call_with_can_confirm(
                    mcp,
                    client,
                    "send_can_frames",
                    {
                        "frames": [
                            {
                                "can_id": "0x18DAF110",
                                "data_hex": "DE AD BE EF",
                                "is_extended_id": True,
                            },
                            {
                                "can_id": "0x321",
                                "data_hex": "00 00 00 00",
                                "is_remote_frame": True,
                            },
                            {
                                "can_id": "0x200",
                                "data_hex": spoof_hex,
                            },
                            {
                                "can_id": "0x200",
                                "data_hex": "00 00 00 00 00 00 00 00",
                                "is_remote_frame": True,
                            },
                        ],
                        "rationale": "Record extended, RTR DLC=4, and spoofed 0x200 Tx/RTR frames",
                    },
                    button_ui_id="dialog.can_confirm.approve_once_btn",
                )
            )
            assert mixed_res["transmitted"] is True
            time.sleep(0.25)

            # Live TelemetryModel must remain on real Rx 2400 RPM (ignoring spoofed Tx/RTR 0x200).
            live_snap = _parse_mcp_payload(
                mcp.call_tool("get_live_snapshot", {"channels": [_DBC_RPM_KEY]})
            )
            assert float(live_snap["values"][_DBC_RPM_KEY]) == pytest.approx(2400.0, abs=1.0)

            # Stop recording and verify paired .trc contents on disk.
            _wait_record_action_enabled(client)
            client.trigger_action(ui_id="menu.rec.toggle")
            _wait_for_section(
                mcp,
                "recording",
                lambda r: (
                    r.get("recording") is False
                    and "mlg: saved" in str(r.get("record_status", "")).lower()
                    and "trc: saved" in str(r.get("raw_record_status", "")).lower()
                ),
                "paired MLG+TRC recording finalized",
            )
            assert trc_path.is_file(), f"Expected finalized paired .trc at {trc_path}"

            rows = _parse_trc_rows(trc_path)
            assert len(rows) >= 12
            offsets = [r["offset_ms"] for r in rows]
            assert offsets == sorted(offsets), "TRC offsets must be monotonically non-decreasing"

            tx_rows = [r for r in rows if r["dir"] == "Tx"]
            rx_rows = [r for r in rows if r["dir"] == "Rx"]
            assert any(r["can_id"] == 0x200 for r in rx_rows)
            assert any(r["can_id"] == 0x7E0 for r in tx_rows)
            assert any(r["can_id"] == 0x7E0 and r["payload"].startswith("30 ") for r in tx_rows)
            assert any(r["can_id"] == 0x7E8 for r in rx_rows)
            assert any(r["can_id"] == 0x7A0 for r in tx_rows)
            assert any(r["can_id"] == 0x7A8 for r in rx_rows)
            assert any(
                r["can_id"] == 0x18DAF110 and r["extended"] and r["payload"] == "DE AD BE EF"
                for r in tx_rows
            )
            assert any(r["can_id"] == 0x321 and r["rtr"] and r["dlc"] == 4 for r in tx_rows)
            assert any(
                r["can_id"] == 0x200 and not r["rtr"] and r["payload"] == spoof_hex for r in tx_rows
            )
            assert any(r["can_id"] == 0x200 and r["rtr"] and r["dlc"] == 8 for r in tx_rows)

            # Causal order: first Tx 0x7E0 precedes first Rx 0x7E8; Tx 0x7A0 precedes Rx 0x7A8.
            first_tx_7e0 = next(
                idx for idx, r in enumerate(rows) if r["dir"] == "Tx" and r["can_id"] == 0x7E0
            )
            first_rx_7e8 = next(
                idx for idx, r in enumerate(rows) if r["dir"] == "Rx" and r["can_id"] == 0x7E8
            )
            first_tx_7a0 = next(
                idx for idx, r in enumerate(rows) if r["dir"] == "Tx" and r["can_id"] == 0x7A0
            )
            first_rx_7a8 = next(
                idx for idx, r in enumerate(rows) if r["dir"] == "Rx" and r["can_id"] == 0x7A8
            )
            assert first_tx_7e0 < first_rx_7e8
            assert first_tx_7a0 < first_rx_7a8

            # Reload .trc into Replay and verify monitor_can_bus + Tx/RTR model filtering.
            loaded = _open_replay_via_ui(session, mcp, trc_path, expected_kind="TRC")
            assert float(loaded["duration_s"]) > 0.0
            _pause_replay_via_ui(client, mcp)

            # Full replay stats must exclude spoofed Tx 0x200 (7900 RPM) and RTR 0x200.
            stats_doc = _parse_mcp_payload(
                mcp.call_tool("compute_channel_stats", {"channels": ["engine_rpm"]})
            )
            rpm_stats = stats_doc["stats"]["engine_rpm"]
            assert int(rpm_stats["count"]) >= 4
            assert float(rpm_stats["min"]) == pytest.approx(2400.0, abs=1.0)
            assert float(rpm_stats["max"]) == pytest.approx(2400.0, abs=1.0)

            # Query replay raw bus (served from in-memory FrameTimeline) with direction/RTR/seq.
            tx_query = _parse_mcp_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {"mode": "frames", "direction": "tx", "max_frames": 50},
                )
            )
            assert tx_query["source"] == "replay"
            assert tx_query["matched_count"] == len(tx_rows)
            assert all(item["dir"] == "tx" for item in tx_query["frames"])
            assert tx_query["oldest_seq"] == 1
            assert tx_query["latest_seq"] == len(rows)

            rtr_321 = next(
                (f for f in tx_query["frames"] if int(f["can_id"]) == 0x321),
                None,
            )
            assert rtr_321 is not None
            assert rtr_321["rtr"] is True
            assert int(rtr_321["dlc"]) == 4

            ext_frame = next(
                (f for f in tx_query["frames"] if int(f["can_id"]) == 0x18DAF110),
                None,
            )
            assert ext_frame is not None
            assert ext_frame["extended"] is True

            # Bounded window query checks consistent 1-based seq / oldest_seq / latest_seq
            # and stays well below MCP READ_RESULT_LIMIT even on slow CI runners.
            first_ms = rows[0]["offset_ms"]
            start_idx = next(
                (
                    i
                    for i in range(max(1, len(rows) // 3), len(rows) - 1)
                    if rows[i]["offset_ms"] > first_ms
                ),
                len(rows) // 2,
            )
            end_idx = min(len(rows) - 1, start_idx + 12)
            while (
                end_idx + 1 < len(rows)
                and rows[end_idx]["offset_ms"] <= rows[start_idx]["offset_ms"]
            ):
                end_idx += 1
            t_start_win = rows[start_idx]["offset_ms"] / 1000.0
            t_end_win = rows[end_idx]["offset_ms"] / 1000.0
            win_frames = _parse_mcp_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {
                        "mode": "frames",
                        "t_start": t_start_win,
                        "t_end": t_end_win,
                        "max_frames": 100,
                    },
                )
            )
            win_summary = _parse_mcp_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {"mode": "summary", "t_start": t_start_win, "t_end": t_end_win},
                )
            )
            assert win_frames["truncated"] is False
            assert len(win_frames["frames"]) >= 2, (
                f"Expected >=2 frames in [{t_start_win}, {t_end_win}]: {win_frames!r}"
            )
            assert int(win_frames["oldest_seq"]) == int(win_frames["frames"][0]["seq"])
            assert int(win_frames["oldest_seq"]) > 1
            assert int(win_frames["latest_seq"]) == int(win_frames["frames"][-1]["seq"])
            assert int(win_summary["latest_seq"]) == int(win_frames["latest_seq"])

            # since_seq pagination returns strictly later seq values without duplicates.
            first_win_seq = int(win_frames["oldest_seq"])
            paged = _parse_mcp_payload(
                mcp.call_tool(
                    "monitor_can_bus",
                    {
                        "mode": "frames",
                        "t_start": t_start_win,
                        "t_end": t_end_win,
                        "since_seq": first_win_seq,
                        "max_frames": 100,
                    },
                )
            )
            assert paged["frames"]
            assert all(int(f["seq"]) > first_win_seq for f in paged["frames"])

            # Export full TRC excerpt and verify Tx + RTR rows survive round-trip.
            client.click({"ui_id": "replay.export"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.export_loop")
            client.click({"ui_id": "dialog.export_loop.trc_radio"})
            client.set_text({"ui_id": "dialog.export_loop.path"}, str(excerpt_trc))
            client.click({"ui_id": "dialog.export_loop.export_btn"})
            client.wait_for_no_modal()
            _wait_until(
                lambda: excerpt_trc.is_file() and excerpt_trc.stat().st_size > 100,
                timeout=10.0,
                description="TRC excerpt exported",
            )
            excerpt_rows = _parse_trc_rows(excerpt_trc)
            assert any(r["dir"] == "Tx" and r["can_id"] == 0x7E0 for r in excerpt_rows)
            assert any(
                r["dir"] == "Tx" and r["can_id"] == 0x321 and r["rtr"] and r["dlc"] == 4
                for r in excerpt_rows
            )
        finally:
            _dismiss_active_modal_if_any(session)


def test_sdk_v14_calibration_followup_tx_causal_order_and_in_memory_replay_query(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify SDK 1.4 FrameRecord.is_tx, calibration follow-up Tx order, and in-memory query."""
    if studio_bin is not None:
        _skip(
            "Controller SDK 1.4, calibration follow-up, and in-memory replay check "
            "requires source checkout"
        )

    out_dir = tmp_path / "cal_tx_run"
    out_dir.mkdir(parents=True, exist_ok=True)
    _spoof_id, spoof_payload = encode_dbc_telemetry_frame(
        rpm=7900.0,
        coolant_c=118.0,
        throttle_pct=99.0,
        vbat_v=11.1,
    )
    _real_id, real_payload = encode_dbc_telemetry_frame(
        rpm=2400.0,
        coolant_c=88.0,
        throttle_pct=35.0,
        vbat_v=13.4,
    )

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ecu_ctrl:
        # Force OBD-II Mode 09 -> NRC 0x11 so IDENTIFY_ECU exercises full UDS 0x22 F189
        # fallback + multi-frame ISO-TP Flow Control follow-up against VirtualECU.
        ecu_ctrl.set_nrc_override(sid=0x09, nrc=0x11)

        script = f"""
import json
import struct
import time
from pathlib import Path
from unittest import mock

import nulz_studio_sdk
from nulz import controller as dashboard_controller
from nulz import raw_bus, replay, settings, sources
from nulz.formats import trc
from nulz.inbox import Inbox
from nulz.model import TelemetryModel
from nulz.plugins.builtins import create_plugin_host
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    SDK_VERSION,
    FrameRecord,
    is_api_compatible,
    parse_api_version,
)

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_ECU_PACK_DIR)!r})
out_dir = Path({str(out_dir)!r})
real_payload = bytes.fromhex({real_payload.hex()!r})
spoof_payload = bytes.fromhex({spoof_payload.hex()!r})

# 1) SDK >= 1.4.0 contract: FrameRecord.is_tx defaults to False and supports True.
fr_rx = FrameRecord(0x200, real_payload, timestamp=1.0, received_monotonic=1.0)
fr_tx = FrameRecord(0x200, spoof_payload, timestamp=1.1, received_monotonic=1.1, is_tx=True)
fr_rtr = FrameRecord(
    0x200, b"", timestamp=1.2, received_monotonic=1.2, is_remote_frame=True, dlc=8, is_tx=True
)
assert nulz_studio_sdk.__version__ == SDK_VERSION
assert PLUGIN_API_VERSION == ".".join(SDK_VERSION.split(".", 2)[:2])
assert parse_api_version(PLUGIN_API_VERSION) >= (1, 4), PLUGIN_API_VERSION
assert is_api_compatible("1.4", PLUGIN_API_VERSION)
assert fr_rx.is_tx is False
assert fr_tx.is_tx is True

# 2) TelemetryModel.ingest_frame() ignores Tx and RTR frames without corrupting channels.
class _Decoder:
    decoder_id = "unit.test.200"
    display_name = "Test 0x200"
    priority = 50
    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return not is_extended_id and can_id == 0x200
    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ):
        del timestamp
        if is_extended_id or can_id != 0x200:
            return None
        raw_rpm = struct.unpack_from("<H", data, 0)[0]
        return {{"engine_rpm": raw_rpm * 0.25}}

model = TelemetryModel(can_decoders=_Decoder())
ingested_rx = model.ingest_frame(fr_rx, now=1.0)
ingested_tx = model.ingest_frame(fr_tx, now=1.1)
ingested_rtr = model.ingest_frame(fr_rtr, now=1.2)
model_rpm = model.value("engine_rpm")

# 3) Live DashboardController recording all host Tx categories + IDENTIFY_ECU follow-up.
host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({_ECU_PACK_ID!r},),
)
ctrl = dashboard_controller.DashboardController(
    settings=settings.Settings(record_trc=True),
    inbox=Inbox(),
    plugin_host=host,
)
rx_listener_ids: list[int] = []
ctrl.add_can_rx_listener(None, lambda cid, _data: rx_listener_ids.append(int(cid)))

try:
    mlg_path = out_dir / "host_tx.mlg"
    trc_path = mlg_path.with_suffix(".trc")
    ok_start = ctrl.start_pcan(
        ecu_addr,
        provider_id="e2e-virtual-can",
        interface="virtual-can",
        listen_only=False,
    )
    assert ok_start, "start_pcan failed for e2e-virtual-can"
    deadline = time.monotonic() + 5.0
    while ctrl.source_state != "connected" and time.monotonic() < deadline:
        ctrl.pump()
        time.sleep(0.01)
    assert ctrl.source_state == "connected", ctrl.source_state
    assert ctrl.start_recording(mlg_path)

    # Live Tuning (0x7A0 -> 0x7A8)
    assert ctrl.send_can_frame(
        0x7A0, bytes.fromhex("01 01 00 00 00 00 00 00"), command="live_tuning"
    )
    # Dynamic Watch batch (0x6FF)
    assert ctrl.send_can_batch(
        0x6FF,
        (
            bytes.fromhex("20 01 02 03 04 05 06 07"),
            bytes.fromhex("21 01 02 03 04 05 06 07"),
        ),
        command="dynamic_watch",
    )
    early_end = time.monotonic() + 5.0
    while time.monotonic() < early_end:
        ctrl.pump()
        early_frames = ctrl.raw_bus_monitor.snapshot_frames(limit=200)["frames"]
        has_7a0 = any(int(f["can_id"]) == 0x7A0 and f["dir"] == "tx" for f in early_frames)
        has_7a8 = any(int(f["can_id"]) == 0x7A8 and f["dir"] == "rx" for f in early_frames)
        count_6ff = sum(
            1 for f in early_frames if int(f["can_id"]) == 0x6FF and f["dir"] == "tx"
        )
        if has_7a0 and has_7a8 and count_6ff >= 2:
            break
        time.sleep(0.01)
    # Sleep past Windows time.monotonic() tick granularity (~15.6 ms) so later frames
    # have strictly larger timestamps than timeline.times[0].
    time.sleep(0.05)
    # raw_tx: standard, extended, RTR with DLC=4, and spoofed 0x200
    ok_raw, _detail, _req_id = ctrl.submit_raw_can_frames(
        [
            (0x745, bytes.fromhex("03 22 F1 89 00 00 00 00"), False, False, 0.0),
            (0x18DAF110, bytes.fromhex("02 10 03"), True, False, 0.0),
            (0x321, b"\\x00\\x00\\x00\\x00", False, True, 0.0),
            (0x200, spoof_payload, False, False, 0.0),
        ]
    )
    assert ok_raw
    # ECU identification: 0x7E0 02 09 04 -> 7F 09 11 -> UDS 22 F1 89 -> FF -> FC -> CF1 -> CF2
    assert ctrl.send_can_frame(0x7E0, sources.CALIBRATION_REQUEST, command=sources.IDENTIFY_ECU)

    wait_end = time.monotonic() + 5.0
    while time.monotonic() < wait_end:
        ctrl.pump()
        snap_frames = ctrl.raw_bus_monitor.snapshot_frames(limit=200)["frames"]
        cal_frames = [f for f in snap_frames if int(f["can_id"]) in (0x7E0, 0x7E8)]
        if len(cal_frames) >= 7 and any(int(f["can_id"]) == 0x7A8 for f in snap_frames):
            break
        time.sleep(0.01)

    ctrl.stop_recording()
    ctrl.stop_source()
    assert ctrl.drain_until_idle(timeout=5.0)

    trace = trc.load_trace(trc_path)
    cal_trc = [
        (f.direction, f.can_id, f.data.hex().upper(), f.offset_ms)
        for f in trace.frames
        if f.can_id in (0x7E0, 0x7E8)
    ]
    all_tx = [
        (f.can_id, f.extended, f.remote, f.dlc)
        for f in trace.frames
        if f.direction == "Tx"
    ]
    all_offsets = [f.offset_ms for f in trace.frames]

    # 4) Load FrameTimeline, delete backing .trc from disk, and query purely in-memory.
    timeline = replay.load_timeline(trc_path)
    assert isinstance(timeline, replay.FrameTimeline)
    replayed_items = [timeline.item(idx) for idx in range(len(timeline))]
    trc_path.unlink()
    assert not trc_path.exists()

    with mock.patch(
        "nulz.formats.trc.iter_records",
        side_effect=AssertionError("in-memory FrameTimeline query must not read disk"),
    ):
        q_all = raw_bus.query_replay_raw_bus(timeline, mode="frames", limit=200)
        q_tx = raw_bus.query_replay_raw_bus(timeline, mode="frames", direction="tx", limit=200)
        t0 = float(timeline.times[0])
        win_idx = next(
            (i for i in range(1, len(timeline.times)) if float(timeline.times[i]) > t0),
            len(timeline) // 2,
        )
        t_mid = float(timeline.times[win_idx])
        q_win = raw_bus.query_replay_raw_bus(timeline, mode="frames", t_start=t_mid, limit=200)
        q_win_sum = raw_bus.query_replay_raw_bus(timeline, mode="summary", t_start=t_mid)

    print(json.dumps({{
        "sdk_version": SDK_VERSION,
        "plugin_api_version": PLUGIN_API_VERSION,
        "ingested_rx": ingested_rx,
        "ingested_tx": ingested_tx,
        "ingested_rtr": ingested_rtr,
        "model_rpm": model_rpm,
        "rx_listener_ids": sorted(set(rx_listener_ids)),
        "cal_trc": cal_trc,
        "all_tx": all_tx,
        "offsets_sorted": all_offsets == sorted(all_offsets),
        "timeline_len": len(timeline),
        "replayed_rtr_321": [
            (fr.is_tx, fr.is_remote_frame, fr.dlc)
            for fr in replayed_items
            if fr.arbitration_id == 0x321
        ],
        "q_all_seq_bounds": [q_all["oldest_seq"], q_all["latest_seq"], q_all["matched_count"]],
        "q_tx_count": q_tx["matched_count"],
        "q_tx_rtr_321": [
            (f["dir"], f["rtr"], f["dlc"])
            for f in q_tx["frames"]
            if int(f["can_id"]) == 0x321
        ],
        "q_win_oldest_seq": q_win["oldest_seq"],
        "q_win_first_frame_seq": q_win["frames"][0]["seq"],
        "q_win_latest_seq": q_win["latest_seq"],
        "q_win_last_frame_seq": q_win["frames"][-1]["seq"],
        "q_win_sum_latest_seq": q_win_sum["latest_seq"],
    }}))
finally:
    ctrl.close(timeout=5.0)
"""
        data = _run_studio_python_json(studio_dir, studio_python, script)

    assert data["plugin_api_version"] == ".".join(data["sdk_version"].split(".", 2)[:2])
    assert tuple(int(p) for p in data["plugin_api_version"].split(".")) >= (1, 4)
    assert data["ingested_rx"] is True
    assert data["ingested_tx"] is False
    assert data["ingested_rtr"] is False
    assert math.isclose(float(data["model_rpm"]), 2400.0, abs_tol=0.5)

    # Host Tx IDs must never leak into CAN RX listeners.
    for tx_only_id in (0x7E0, 0x7A0, 0x6FF, 0x745, 0x18DAF110, 0x321):
        assert tx_only_id not in data["rx_listener_ids"]
    assert 0x7A8 in data["rx_listener_ids"]
    assert 0x7E8 in data["rx_listener_ids"]

    assert data["offsets_sorted"] is True
    # Causal 7-frame ECU identification exchange in paired .trc:
    # Tx 02 09 04 -> Rx 03 7F 09 11 -> Tx 03 22 F1 89 -> Rx 10 0F 62 F1 89
    # -> Tx 30 00 00 -> Rx 21 -> Rx 22
    cal = data["cal_trc"]
    assert len(cal) >= 7, f"Expected full 7-frame calibration fallback exchange, got {cal!r}"
    assert [row[:2] for row in cal[:7]] == [
        ["Tx", 0x7E0],
        ["Rx", 0x7E8],
        ["Tx", 0x7E0],
        ["Rx", 0x7E8],
        ["Tx", 0x7E0],
        ["Rx", 0x7E8],
        ["Rx", 0x7E8],
    ]
    assert cal[0][2].startswith("020904")
    assert cal[1][2].startswith("037F0911")
    assert cal[2][2].startswith("0322F189")
    assert cal[3][2].startswith("100F62F189")
    assert cal[4][2].startswith("300000")
    assert cal[5][2].startswith("21")
    assert cal[6][2].startswith("22")
    cal_offsets = [float(row[3]) for row in cal[:7]]
    assert cal_offsets == sorted(cal_offsets)

    all_tx = [tuple(item) for item in data["all_tx"]]
    assert (0x7A0, False, False, 8) in all_tx
    assert all_tx.count((0x6FF, False, False, 8)) == 2
    assert (0x745, False, False, 8) in all_tx
    assert (0x18DAF110, True, False, 3) in all_tx
    assert (0x321, False, True, 4) in all_tx
    assert (0x200, False, False, 8) in all_tx

    assert data["replayed_rtr_321"] == [[True, True, 4]]
    assert data["q_all_seq_bounds"] == [1, data["timeline_len"], data["timeline_len"]]
    assert data["q_tx_count"] == len(all_tx)
    assert data["q_tx_rtr_321"] == [["tx", True, 4]]
    assert data["q_win_oldest_seq"] == data["q_win_first_frame_seq"] > 1
    assert data["q_win_latest_seq"] == data["q_win_last_frame_seq"]
    assert data["q_win_sum_latest_seq"] == data["q_win_latest_seq"]
