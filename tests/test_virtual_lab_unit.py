"""Standalone unit tests for VirtualECU, mock CLI agent, and catalog/updater builders."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

import lab.virtual_ecu as virtual_ecu_module
from lab.mock_catalog_updater import (
    build_catalog_scenario,
    build_sample_plugin_zip,
    build_sha256sums_text,
    build_updater_scenario,
    write_mock_services_config,
)
from lab.mock_cli_agent import (
    MOCK_CLI_SCRIPT,
    WIN32_LAUNCHER_C,
    create_mock_cli_wrapper,
    format_mcp_directive,
)
from lab.mock_cli_agent import _win32_build as win32_launcher_build
from lab.mock_cli_agent.mock_cli import _append_trace_log, detect_engine
from lab.virtual_ecu import (
    DBC_TELEMETRY_CAN_ID,
    LIVE_TUNING_RX_CAN_ID,
    LIVE_TUNING_TX_CAN_ID,
    SYNTH_ROM_ID,
    SYNTH_ROM_SIZE,
    VirtualEcuCanLink,
    VirtualEcuControlClient,
    VirtualEcuCore,
    VirtualEcuKlineLink,
    VirtualEcuProcess,
    build_synthetic_dbc_text,
    build_synthetic_rom_image,
    build_synthetic_romraider_xml,
    encode_dbc_telemetry_frame,
)
from lab.virtual_ecu.protocol import ECU_REQUEST_CAN_ID, ECU_RESPONSE_CAN_ID
from lab.virtual_ecu.protocol_ssm import (
    SSM_ECU_DST,
    SSM_HEADER_BYTE,
    SSM_TESTER_SRC,
    decode_ssm_kline_packet,
    encode_ssm_kline_packet,
)
from lab.virtual_ecu.protocol_state import (
    DEFAULT_CAL_ID,
    DEFAULT_CVN,
    DEFAULT_HW_NUMBER,
    DEFAULT_PART_NUMBER,
    DEFAULT_SEED,
    DEFAULT_SW_VERSION,
    DEFAULT_VIN,
    SEED_KEY_XOR,
)
from lab.virtual_ecu.protocol_uds import _handle_erase_memory, handle_uds_request
from lab.virtual_ecu.rom_fixture import (
    BOOST_TARGET_ADDR,
    BOOST_TARGET_MIRROR_ADDR,
    FUEL_MAIN_ADDR,
    FUEL_MAIN_MIRROR_ADDR,
    REV_LIMIT_ADDR,
    REV_LIMIT_MIRROR_ADDR,
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID_ADDR,
    compute_sum16_be,
)
from lab.virtual_ecu.server import VirtualEcuServer
from suites.test_ai_chat_and_can_confirm import _read_jsonl
from suites.test_updater_flow import _resolve_downloaded_asset_from_cmd

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_FLOW_CONTROL_CTS = b"\x30\x00\x00\x00\x00\x00\x00\x00"


def _isotp_segment(payload: bytes) -> list[bytes]:
    if len(payload) <= 7:
        frame = bytes((len(payload),)) + payload
        return [frame + bytes(8 - len(frame))]
    total = len(payload)
    frames = [bytes((0x10 | ((total >> 8) & 0x0F), total & 0xFF)) + payload[:6]]
    offset = 6
    seq = 1
    while offset < total:
        chunk = payload[offset : offset + 7]
        offset += len(chunk)
        frame = bytes((0x20 | (seq & 0x0F),)) + chunk
        frames.append(frame + bytes(8 - len(frame)))
        seq = (seq + 1) & 0x0F
    return frames


def _send_isotp_request(
    link: VirtualEcuCanLink,
    tx_id: int,
    payload: bytes,
    *,
    rx_id: int = ECU_RESPONSE_CAN_ID,
    timeout_s: float = 2.0,
) -> list[bytes]:
    frames = _isotp_segment(payload)
    link.send_frame(tx_id, frames[0])
    if len(frames) == 1:
        return []
    deferred: list[bytes] = []
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError("timed out waiting for ISO-TP FlowControl CTS from VirtualECU")
        item = link.recv_frame(timeout_s=remaining)
        if item is None:
            continue
        can_id, data, _is_ext, _ts = item
        if can_id != rx_id or not data:
            continue
        pci = (data[0] >> 4) & 0x0F
        if pci == 0x3 and (data[0] & 0x0F) == 0x0:
            break
        deferred.append(data)
    for cf in frames[1:]:
        link.send_frame(tx_id, cf)
    return deferred


def _isotp_exchange(
    link: VirtualEcuCanLink,
    tx_id: int,
    payload: bytes,
    *,
    rx_id: int = ECU_RESPONSE_CAN_ID,
    timeout_s: float = 3.0,
) -> list[bytes]:
    link.flush()
    queued = _send_isotp_request(link, tx_id, payload, rx_id=rx_id, timeout_s=timeout_s)
    responses: list[bytes] = []
    rx_expected: int | None = None
    rx_buf = bytearray()
    rx_seq = 1
    deadline = time.monotonic() + timeout_s

    while True:
        if queued:
            data = queued.pop(0)
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError(f"timed out waiting for ISO-TP response to {payload.hex()}")
            item = link.recv_frame(timeout_s=remaining)
            if item is None:
                continue
            can_id, data, _is_ext, _ts = item
            if can_id != rx_id or not data:
                continue

        pci = (data[0] >> 4) & 0x0F
        completed: bytes | None = None
        if pci == 0x0:
            sf_len = data[0] & 0x0F
            completed = bytes(data[1 : 1 + sf_len])
        elif pci == 0x1:
            rx_expected = ((data[0] & 0x0F) << 8) | data[1]
            rx_buf = bytearray(data[2:8])
            rx_seq = 1
            link.send_frame(tx_id, _FLOW_CONTROL_CTS)
        elif pci == 0x2 and rx_expected is not None:
            assert (data[0] & 0x0F) == rx_seq
            take = min(rx_expected - len(rx_buf), 7)
            rx_buf.extend(data[1 : 1 + take])
            rx_seq = (rx_seq + 1) & 0x0F
            if len(rx_buf) >= rx_expected:
                completed = bytes(rx_buf[:rx_expected])
                rx_expected = None
                rx_buf.clear()

        if completed is not None:
            responses.append(completed)
            is_nrc78 = len(completed) == 3 and completed[0] == 0x7F and completed[2] == 0x78
            if not is_nrc78:
                return responses


def _decode_dbc_0x200(data: bytes) -> dict[str, float]:
    raw_rpm, raw_ect, raw_tps, raw_vbat, _reserved = struct.unpack("<HBBHH", data)
    return {
        "engine_rpm": raw_rpm * 0.25,
        "coolant_temp": raw_ect - 40.0,
        "throttle_pos": raw_tps * 0.5,
        "battery_voltage": raw_vbat * 0.001,
    }


def _wait_dbc_frame(
    link: VirtualEcuCanLink,
    *,
    timeout_s: float = 2.0,
    predicate: Any = None,
) -> dict[str, float]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        item = link.recv_frame(timeout_s=min(0.2, max(0.01, deadline - time.monotonic())))
        if item is None:
            continue
        can_id, data, is_ext, _ts = item
        if can_id != DBC_TELEMETRY_CAN_ID or is_ext:
            continue
        decoded = _decode_dbc_0x200(data)
        if predicate is None or predicate(decoded):
            return decoded
    raise TimeoutError("did not receive matching 0x200 DBC broadcast frame")


def _ssm_kline_exchange(link: VirtualEcuKlineLink, payload: bytes) -> bytes:
    link.flush()
    pkt = encode_ssm_kline_packet(payload, dst=SSM_ECU_DST, src=SSM_TESTER_SRC)
    written = link.write_bytes(pkt)
    assert written == len(pkt)
    hdr = link.read_bytes(4)
    assert len(hdr) == 4
    assert hdr[0] == SSM_HEADER_BYTE
    plen = hdr[3]
    tail = link.read_bytes(plen + 1)
    assert len(tail) == plen + 1
    dst, src, resp_payload = decode_ssm_kline_packet(hdr + tail)
    assert dst == SSM_TESTER_SRC
    assert src == SSM_ECU_DST
    return resp_payload


def _raw_tcp_json_exchange(
    host: str,
    port: int,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    responses: list[dict[str, Any]] = []
    with socket.create_connection((host, port), timeout=5.0) as sock:
        sock.settimeout(2.0)
        buf = bytearray()
        for msg in messages:
            raw = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
            sock.sendall(raw)
            while True:
                nl = buf.find(b"\n")
                if nl >= 0:
                    line = bytes(buf[:nl]).strip()
                    del buf[: nl + 1]
                    if not line:
                        continue
                    parsed = json.loads(line.decode("utf-8"))
                    assert isinstance(parsed, dict)
                    if parsed.get("type") == "can_frame":
                        continue
                    responses.append(parsed)
                    break
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError("VirtualECU server closed socket unexpectedly")
                buf.extend(chunk)
    return responses


@pytest.fixture(scope="module")
def ecu_process() -> Generator[VirtualEcuProcess, None, None]:
    with VirtualEcuProcess(broadcast_hz=50.0) as proc:
        yield proc


@pytest.fixture
def ecu(
    ecu_process: VirtualEcuProcess,
) -> Generator[tuple[VirtualEcuProcess, VirtualEcuControlClient], None, None]:
    with ecu_process.control_client() as ctrl:
        ctrl.reset()
        ctrl.clear_tx_log()
        yield ecu_process, ctrl


def test_virtual_ecu_dbc_broadcast_and_set_telemetry(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    assert proc.port > 0
    assert proc.address == f"{proc.host}:{proc.port}"
    assert ctrl.ping()["ok"] is True

    with VirtualEcuCanLink(proc.host, proc.port) as link:
        initial = _wait_dbc_frame(link)
        assert initial["engine_rpm"] == pytest.approx(2400.0)
        assert initial["coolant_temp"] == pytest.approx(88.0)
        assert initial["throttle_pos"] == pytest.approx(35.0)
        assert initial["battery_voltage"] == pytest.approx(13.4)

        ctrl.set_telemetry(
            rpm=5120.0,
            coolant_c=97.0,
            throttle_pct=78.5,
            vbat_v=14.1,
            vss_kmh=112.0,
            timing_deg=21.5,
            iat_c=34.0,
        )
        updated = _wait_dbc_frame(
            link,
            predicate=lambda d: abs(d["engine_rpm"] - 5120.0) < 0.5,
        )
        assert updated["coolant_temp"] == pytest.approx(97.0)
        assert updated["throttle_pos"] == pytest.approx(78.5)
        assert updated["battery_voltage"] == pytest.approx(14.1)


def test_virtual_ecu_listen_only_can_link(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port, listen_only=True) as link:
        decoded = _wait_dbc_frame(link)
        assert decoded["engine_rpm"] == pytest.approx(2400.0)
        with pytest.raises(OSError, match="listen-only"):
            link.send_frame(ECU_REQUEST_CAN_ID, b"\x02\x01\x0c\x00\x00\x00\x00\x00")

    raw_resps = _raw_tcp_json_exchange(
        proc.host,
        proc.port,
        [
            {"type": "can_subscribe", "listen_only": True},
            {
                "type": "can_tx",
                "can_id": ECU_REQUEST_CAN_ID,
                "data_hex": "02010C0000000000",
            },
        ],
    )
    assert raw_resps[0]["type"] == "subscribed"
    assert raw_resps[0]["listen_only"] is True
    assert raw_resps[1]["type"] == "error"
    assert "listen-only" in str(raw_resps[1]["error"])

    snap = ctrl.get_stats()
    assert snap["stats"]["can_rx_frames"] == 0
    assert snap["stats"]["listen_only_rejected"] == 1
    assert snap["tx_log"] == []


def test_virtual_ecu_obd2_modes(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port) as link:
        # Mode 01 support bitmaps (0x00, 0x20, 0x40)
        bm00 = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x00")[-1]
        assert bm00[:2] == b"\x41\x00"
        mask00 = int.from_bytes(bm00[2:6], "big")
        assert mask00 & (1 << (32 - 0x0C))
        assert mask00 & (1 << (32 - 0x20))

        bm20 = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x20")[-1]
        assert bm20[:2] == b"\x41\x20"
        assert int.from_bytes(bm20[2:6], "big") & (1 << (32 - 0x20))

        bm40 = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x40")[-1]
        assert bm40[:2] == b"\x41\x40"
        assert int.from_bytes(bm40[2:6], "big") & (1 << (32 - 0x02))

        # Mode 01 single-PID and multi-PID live values
        single = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x0c")[-1]
        assert single[:2] == b"\x41\x0c"
        assert int.from_bytes(single[2:4], "big") / 4.0 == pytest.approx(2400.0)

        multi = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x0c\x05\x11\x42")[-1]
        assert multi[0:2] == b"\x41\x0c"
        assert int.from_bytes(multi[2:4], "big") / 4.0 == pytest.approx(2400.0)
        assert multi[4] == 0x05
        assert multi[5] - 40 == 88
        assert multi[6] == 0x11
        assert multi[7] == round(35.0 * 255.0 / 100.0)
        assert multi[8] == 0x42
        assert int.from_bytes(multi[9:11], "big") == 13400

        unsupported = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x01\x55")[-1]
        assert unsupported == b"\x7f\x01\x12"

        # Mode 02 freeze frame DTC + PIDs
        ff_dtc = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x02\x02\x00")[-1]
        assert ff_dtc == b"\x42\x02\x00\x03\x00"
        ff_rpm = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x02\x0c\x00")[-1]
        assert ff_rpm[:3] == b"\x42\x0c\x00"
        assert int.from_bytes(ff_rpm[3:5], "big") / 4.0 == pytest.approx(2650.0)
        ff_ect = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x02\x05\x00")[-1]
        assert ff_ect == bytes((0x42, 0x05, 0x00, 92 + 40))

        # Mode 03, 07, 0A DTCs
        ctrl.set_dtcs(permanent=[0x0442])
        m03 = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x03")[-1]
        assert m03 == b"\x43\x02\x03\x00\x01\x71"
        m07 = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x07")[-1]
        assert m07 == b"\x47\x01\x04\x20"
        m0a = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x0a")[-1]
        assert m0a == b"\x4a\x01\x04\x42"

        # Mode 09 multi-frame VIN, CALID, CVN
        vin_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x09\x02")[-1]
        assert vin_resp == b"\x49\x02\x01" + DEFAULT_VIN.encode("ascii")
        assert len(vin_resp[3:]) == 17

        cal_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x09\x04")[-1]
        assert cal_resp == b"\x49\x04\x01" + DEFAULT_CAL_ID.encode("ascii")

        cvn_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x09\x06")[-1]
        assert cvn_resp == b"\x49\x06\x01" + DEFAULT_CVN

        # Mode 04 clear DTCs (confirmed, pending, freeze frame)
        clear_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x04")[-1]
        assert clear_resp == b"\x44"
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x03")[-1] == b"\x43\x00"
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x07")[-1] == b"\x47\x00"
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x02\x02\x00")[-1] == (
            b"\x42\x02\x00\x00\x00"
        )


def test_virtual_ecu_uds_services(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port) as link:
        # 0x10 diagnostic sessions
        for sess in (0x03, 0x02, 0x01):
            resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, bytes((0x10, sess)))[-1]
            assert resp[:2] == bytes((0x50, sess))
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x10\x09")[-1] == b"\x7f\x10\x12"

        # 0x22 DIDs
        expected_dids = {
            0xF190: DEFAULT_VIN.encode("ascii"),
            0xF187: DEFAULT_PART_NUMBER.encode("ascii"),
            0xF189: DEFAULT_SW_VERSION.encode("ascii"),
            0xF195: DEFAULT_SW_VERSION.encode("ascii"),
            0xF191: DEFAULT_HW_NUMBER.encode("ascii"),
            0xF181: DEFAULT_CAL_ID.encode("ascii"),
        }
        for did, expected_val in expected_dids.items():
            did_bytes = struct.pack(">H", did)
            resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22" + did_bytes)[-1]
            assert resp == b"\x62" + did_bytes + expected_val
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xff\xff")[-1] == b"\x7f\x22\x31"

        # 0x23 memory read
        mem_resp = _isotp_exchange(
            link,
            ECU_REQUEST_CAN_ID,
            bytes((0x23, 0x14)) + SYNTH_ROM_ID_ADDR.to_bytes(4, "big") + bytes((12,)),
        )[-1]
        assert mem_resp == b"\x63" + SYNTH_ROM_ID.encode("ascii")

        # 0x19 read DTCs and 0x14 clear
        dtc_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x19\x02\xff")[-1]
        assert dtc_resp[:3] == b"\x59\x02\xff"
        assert len(dtc_resp[3:]) == 8
        snap_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x19\x04\x03\x00\x12\xff")[-1]
        assert snap_resp[:5] == b"\x59\x04\x03\x00\x12"
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x14\xff\xff\xff")[-1] == b"\x54"
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x19\x02\xff")[-1] == b"\x59\x02\xff"

        # 0x31 rejected while security is locked
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x31\x01\xff\x01")[-1] == b"\x7f\x31\x33"

        # 0x27 security access (wrong key rejected, right key accepted)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x10\x02")[-1][:2] == b"\x50\x02"
        seed_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x27\x01")[-1]
        assert seed_resp == b"\x67\x01" + DEFAULT_SEED
        wrong_key = bytes(b ^ 0xFF for b in DEFAULT_SEED)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x27\x02" + wrong_key)[-1] == (
            b"\x7f\x27\x35"
        )
        right_key = bytes(b ^ SEED_KEY_XOR for b in DEFAULT_SEED)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x27\x02" + right_key)[-1] == b"\x67\x02"

        # 0x31 erase + check memory
        erase_req = b"\x31\x01\xff\x00" + (0).to_bytes(4, "big") + SYNTH_ROM_SIZE.to_bytes(4, "big")
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, erase_req)[-1] == b"\x71\x01\xff\x00\x00"
        assert ctrl.get_stats()["ecu_corrupted"] is True
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x31\x01\xff\x01")[-1] == (
            b"\x71\x01\xff\x01\x01"
        )

        # 0x34 / 0x36 / 0x37 full download
        new_rom = bytearray(build_synthetic_rom_image())
        struct.pack_into(">H", new_rom, REV_LIMIT_ADDR, 7100)
        struct.pack_into(">H", new_rom, REV_LIMIT_MIRROR_ADDR, 7100)
        cs = compute_sum16_be(new_rom, 0, SYNTH_CHECKSUM_FIELD_ADDR)
        new_rom[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = cs.to_bytes(2, "big")

        dl_req = b"\x34\x00\x44" + (0).to_bytes(4, "big") + SYNTH_ROM_SIZE.to_bytes(4, "big")
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, dl_req)[-1][:2] == b"\x74\x20"

        chunk_size = 512
        bsc = 1
        for off in range(0, SYNTH_ROM_SIZE, chunk_size):
            chunk = bytes(new_rom[off : off + chunk_size])
            td_resp = _isotp_exchange(link, ECU_REQUEST_CAN_ID, bytes((0x36, bsc)) + chunk)[-1]
            assert td_resp == bytes((0x76, bsc))
            bsc = (bsc + 1) & 0xFF
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x37")[-1] == b"\x77"
        assert ctrl.get_stats()["ecu_corrupted"] is False
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x31\x01\xff\x01")[-1] == (
            b"\x71\x01\xff\x01\x00"
        )

        verify_mem = _isotp_exchange(
            link,
            ECU_REQUEST_CAN_ID,
            bytes((0x23, 0x14)) + REV_LIMIT_ADDR.to_bytes(4, "big") + bytes((2,)),
        )[-1]
        assert verify_mem == b"\x63" + (7100).to_bytes(2, "big")

        # 0x11 hard reset clears diagnostic session and security unlock
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x11\x01")[-1] == b"\x51\x01"
        snap = ctrl.get_stats()
        assert snap["session"] == 0x01
        assert snap["security_unlocked"] is False


def test_virtual_ecu_fault_injection_and_vbat(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    with VirtualEcuCanLink(proc.host, proc.port) as link:
        # NRC 0x78 emitted once per request for N requests, then clean positive response
        ctrl.set_fault(nrc78_sid=0x22, nrc78_count=2)
        first = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x90")
        assert first[0] == b"\x7f\x22\x78"
        assert first[1] == b"\x62\xf1\x90" + DEFAULT_VIN.encode("ascii")

        second = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x90")
        assert second[0] == b"\x7f\x22\x78"
        assert second[1] == b"\x62\xf1\x90" + DEFAULT_VIN.encode("ascii")

        third = _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x22\xf1\x90")
        assert third == [b"\x62\xf1\x90" + DEFAULT_VIN.encode("ascii")]
        assert ctrl.get_stats()["stats"]["nrc78_emitted"] == 2

        # fail_transfer_block -> 7F 36 72 and ecu_corrupted == True
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x10\x02")[-1][:2] == b"\x50\x02"
        key = bytes(b ^ SEED_KEY_XOR for b in DEFAULT_SEED)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x27\x02" + key)[-1] == b"\x67\x02"
        dl_req = b"\x34\x00\x44" + (0).to_bytes(4, "big") + (16).to_bytes(4, "big")
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, dl_req)[-1][:2] == b"\x74\x20"

        ctrl.set_fault(fail_transfer_block=2)
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x36\x01" + b"\xaa" * 8)[-1] == (
            b"\x76\x01"
        )
        assert _isotp_exchange(link, ECU_REQUEST_CAN_ID, b"\x36\x02" + b"\xbb" * 8)[-1] == (
            b"\x7f\x36\x72"
        )
        assert ctrl.get_stats()["ecu_corrupted"] is True

        # set_vbat reflected by read_battery_voltage
        ctrl.set_vbat(10.9)
        assert link.read_battery_voltage() == pytest.approx(10.9)
        assert ctrl.get_stats()["vbat_v"] == pytest.approx(10.9)


def test_virtual_ecu_ssm2_can_and_kline(
    ecu: tuple[VirtualEcuProcess, VirtualEcuControlClient],
) -> None:
    proc, ctrl = ecu
    id_addr = SYNTH_ROM_ID_ADDR.to_bytes(3, "big")
    read_block_cmd = bytes((0xA0, 0x00)) + id_addr + bytes((11,))
    read_addrs_cmd = b"\xa8\x00\x00\x00\x08\x00\x00\x0e\x00\x00\x0f\x00\x00\x60"

    # SSM2 over CAN ISO-TP
    with VirtualEcuCanLink(proc.host, proc.port) as can_link:
        init_resp = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xbf")[-1]
        assert init_resp[0] == 0xFF
        assert len(init_resp) >= 9

        addr_resp = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, read_addrs_cmd)[-1]
        assert addr_resp[0] == 0xE8
        assert addr_resp[1] - 40 == 88
        assert int.from_bytes(addr_resp[2:4], "big") / 4.0 == pytest.approx(2400.0)
        assert addr_resp[4] == 0x40

        blk_resp = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, read_block_cmd)[-1]
        assert blk_resp == b"\xe0" + SYNTH_ROM_ID.encode("ascii")

        wr_mem = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xb8\x00\x20\x05\x5a")[-1]
        assert wr_mem == b"\xf8\x5a"
        rd_mem = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xa8\x00\x00\x20\x05")[-1]
        assert rd_mem == b"\xe8\x5a"

        wr_clr = _isotp_exchange(can_link, ECU_REQUEST_CAN_ID, b"\xb8\x00\x00\x60\x40")[-1]
        assert wr_clr == b"\xf8\x40"
        assert ctrl.get_stats()["dtcs"]["ssm_active"] is False

    # SSM2 over K-Line
    ctrl.reset()
    with VirtualEcuKlineLink(proc.host, proc.port) as kline_link:
        init_k = _ssm_kline_exchange(kline_link, b"\xbf")
        assert init_k[0] == 0xFF
        assert len(init_k) >= 9

        addr_k = _ssm_kline_exchange(kline_link, read_addrs_cmd)
        assert addr_k[0] == 0xE8
        assert addr_k[1] - 40 == 88
        assert addr_k[4] == 0x40

        blk_k = _ssm_kline_exchange(kline_link, read_block_cmd)
        assert blk_k == b"\xe0" + SYNTH_ROM_ID.encode("ascii")

        assert _ssm_kline_exchange(kline_link, b"\xb8\x00\x20\x06\x33") == b"\xf8\x33"
        assert _ssm_kline_exchange(kline_link, b"\xa8\x00\x00\x20\x06") == b"\xe8\x33"
        assert _ssm_kline_exchange(kline_link, b"\xb8\x00\x00\x60\x40") == b"\xf8\x40"
        assert ctrl.get_stats()["dtcs"]["ssm_active"] is False

        with pytest.raises(OSError, match="too short|invalid"):
            kline_link.write_bytes(b"\x01\x02")


def test_synthetic_rom_xml_and_dbc_fixtures() -> None:
    rom = build_synthetic_rom_image()
    assert len(rom) == SYNTH_ROM_SIZE == 8192
    assert rom[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(SYNTH_ROM_ID)] == (
        SYNTH_ROM_ID.encode("ascii")
    )

    stored_cs = int.from_bytes(
        rom[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2],
        "big",
    )
    assert stored_cs == compute_sum16_be(rom, 0, SYNTH_CHECKSUM_FIELD_ADDR)

    assert (
        rom[FUEL_MAIN_ADDR : FUEL_MAIN_ADDR + 32]
        == (rom[FUEL_MAIN_MIRROR_ADDR : FUEL_MAIN_MIRROR_ADDR + 32])
    )
    assert (
        rom[BOOST_TARGET_ADDR : BOOST_TARGET_ADDR + 8]
        == (rom[BOOST_TARGET_MIRROR_ADDR : BOOST_TARGET_MIRROR_ADDR + 8])
    )
    assert (
        rom[REV_LIMIT_ADDR : REV_LIMIT_ADDR + 2]
        == (rom[REV_LIMIT_MIRROR_ADDR : REV_LIMIT_MIRROR_ADDR + 2])
    )

    xml_text = build_synthetic_romraider_xml()
    root = ET.fromstring(xml_text)  # noqa: S314
    xmlid = root.findtext("./rom/romid/xmlid")
    filesize = root.findtext("./rom/romid/filesize")
    assert xmlid == SYNTH_ROM_ID
    assert filesize == str(SYNTH_ROM_SIZE)

    dbc_text = build_synthetic_dbc_text()
    assert f"BO_ {DBC_TELEMETRY_CAN_ID} TelemetryFrame: 8 ECU" in dbc_text
    for sig_name in ("engine_rpm", "coolant_temp", "throttle_pos", "battery_voltage"):
        assert f"SG_ {sig_name} :" in dbc_text

    can_id, payload = encode_dbc_telemetry_frame(
        rpm=3250.25,
        coolant_c=95.0,
        throttle_pct=62.5,
        vbat_v=12.75,
    )
    assert can_id == DBC_TELEMETRY_CAN_ID
    decoded = _decode_dbc_0x200(payload)
    assert decoded["engine_rpm"] == pytest.approx(3250.25)
    assert decoded["coolant_temp"] == pytest.approx(95.0)
    assert decoded["throttle_pos"] == pytest.approx(62.5)
    assert decoded["battery_voltage"] == pytest.approx(12.75)


class _MockMcpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _MockMcpHandler)

    def server_bind(self) -> None:
        # Skip HTTPServer.server_bind()'s socket.getfqdn() reverse-DNS lookup,
        # which can stall on macOS loopback/mDNS hosts.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[0], self.server_address[1]
        self.server_name = str(host)
        self.server_port = int(port)


class _MockMcpHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    def do_POST(self) -> None:
        srv = self.server
        assert isinstance(srv, _MockMcpServer)
        if self.path != "/agent-mcp/dashboard":
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {srv.expected_token}":
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.end_headers()
            return
        proto_ver = self.headers.get("MCP-Protocol-Version", "")
        if not proto_ver:
            self.send_response(HTTPStatus.BAD_REQUEST)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = str(body.get("method", ""))
        with srv.lock:
            srv.calls.append({"method": method, "protocol_version": proto_ver, "body": body})

        if method == "notifications/initialized":
            self.send_response(HTTPStatus.ACCEPTED)
            self.end_headers()
            return

        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": proto_ver,
                "serverInfo": {"name": "mock-dashboard", "version": "1.0.0"},
            }
        elif method == "tools/call":
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "tool": params.get("name"),
                                "arguments": params.get("arguments"),
                                "connected": True,
                            }
                        ),
                    }
                ]
            }
        else:
            self.send_response(HTTPStatus.BAD_REQUEST)
            self.end_headers()
            return

        resp_bytes = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode(
            "utf-8"
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.end_headers()
        self.wfile.write(resp_bytes)


def _run_mock_cli(
    argv: list[str],
    messages: list[dict[str, Any]],
    *,
    cwd: Path,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    stdin_text = "".join(json.dumps(m, separators=(",", ":")) + "\n" for m in messages)
    proc = subprocess.run(
        [sys.executable, str(MOCK_CLI_SCRIPT), *argv],
        input=stdin_text,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, f"mock_cli failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


@pytest.fixture
def mock_mcp_server() -> Generator[tuple[_MockMcpServer, str], None, None]:
    token = "secret-e2e-token-12345"  # noqa: S105
    srv = _MockMcpServer(expected_token=token)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = srv.server_address[0], srv.server_address[1]
        yield srv, f"http://{host}:{port}/agent-mcp/dashboard"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def test_mock_cli_claude_mode_from_external_cwd(
    tmp_path: Path,
    mock_mcp_server: tuple[_MockMcpServer, str],
) -> None:
    srv, mcp_url = mock_mcp_server
    trace_log = tmp_path / "claude-trace.jsonl"
    mcp_cfg = tmp_path / "claude-mcp.json"
    mcp_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "nulz": {
                        "url": mcp_url,
                        "headers": {"Authorization": f"Bearer {srv.expected_token}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    env = dict(os.environ)
    env["NULZ_E2E_MOCK_CLI_LOG"] = str(trace_log)
    env.pop("PYTHONPATH", None)

    events = _run_mock_cli(
        [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mcp-config",
            str(mcp_cfg),
        ],
        [
            {
                "type": "control_request",
                "request_id": "req-models",
                "request": {"subtype": "supported_models"},
            },
            {
                "type": "user",
                "message": {"role": "user", "content": f"Check state {directive}"},
            },
        ],
        cwd=tmp_path,
        env=env,
    )

    ctrl_resps = [e for e in events if e.get("type") == "control_response"]
    assert len(ctrl_resps) == 1
    models = ctrl_resps[0]["response"]["response"]["models"]
    assert models[0]["value"] == "claude-mock-1"

    deltas = [e for e in events if e.get("type") == "stream_event"]
    assert len(deltas) == 1
    delta_text = deltas[0]["event"]["delta"]["text"]
    assert "MOCK_CLAUDE_OK:" in delta_text
    assert "MCP_RESULTS=" in delta_text

    results = [e for e in events if e.get("type") == "result"]
    assert len(results) == 1
    assert results[0]["subtype"] == "success"
    assert results[0]["is_error"] is False

    logged = [json.loads(line) for line in trace_log.read_text(encoding="utf-8").splitlines()]
    assert len(logged) == 1
    assert logged[0]["engine"] == "claude"
    assert logged[0]["mcp_calls"][0]["ok"] is True
    assert [c["method"] for c in srv.calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]


def test_mock_cli_codex_mode_from_external_cwd(
    tmp_path: Path,
    mock_mcp_server: tuple[_MockMcpServer, str],
) -> None:
    srv, mcp_url = mock_mcp_server
    trace_log = tmp_path / "codex-trace.jsonl"
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        f'[mcp_servers.nulz]\nurl = "{mcp_url}"\nbearer_token_env_var = "NULZ_MCP_TOKEN_NULZ"\n',
        encoding="utf-8",
    )
    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    env = dict(os.environ)
    env["CODEX_HOME"] = str(codex_home)
    env["NULZ_MCP_TOKEN_NULZ"] = srv.expected_token
    env["NULZ_E2E_MOCK_CLI_LOG"] = str(trace_log)
    env.pop("PYTHONPATH", None)

    events = _run_mock_cli(
        ["app-server", "--listen", "stdio://"],
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "thread/start", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "turn/start",
                "params": {
                    "threadId": "codex-thread-1",
                    "input": [{"type": "text", "text": f"Check state {directive}"}],
                },
            },
        ],
        cwd=tmp_path,
        env=env,
    )

    model_resp = next(e for e in events if e.get("id") == 2)
    assert model_resp["result"]["data"][0]["id"] == "codex-mock-1"
    delta_evt = next(e for e in events if e.get("method") == "item/agentMessage/delta")
    assert "MOCK_CODEX_OK:" in delta_evt["params"]["delta"]
    assert "MCP_RESULTS=" in delta_evt["params"]["delta"]
    done_evt = next(e for e in events if e.get("method") == "turn/completed")
    assert done_evt["params"]["status"] == "completed"

    logged = [json.loads(line) for line in trace_log.read_text(encoding="utf-8").splitlines()]
    assert len(logged) == 1
    assert logged[0]["engine"] == "codex"
    assert logged[0]["mcp_calls"][0]["ok"] is True
    assert [c["method"] for c in srv.calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]


def test_mock_cli_acp_mode_from_external_cwd(
    tmp_path: Path,
    mock_mcp_server: tuple[_MockMcpServer, str],
) -> None:
    srv, mcp_url = mock_mcp_server
    trace_log = tmp_path / "acp-trace.jsonl"
    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    env = dict(os.environ)
    env["NULZ_E2E_MOCK_CLI_LOG"] = str(trace_log)
    env.pop("PYTHONPATH", None)

    events = _run_mock_cli(
        ["acp"],
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {
                    "mcpServers": [
                        {
                            "name": "nulz",
                            "url": mcp_url,
                            "headers": [
                                {
                                    "name": "Authorization",
                                    "value": f"Bearer {srv.expected_token}",
                                }
                            ],
                        }
                    ]
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": "acp-session-1",
                    "prompt": [{"type": "text", "text": f"Check state {directive}"}],
                },
            },
        ],
        cwd=tmp_path,
        env=env,
    )

    msg_evt = next(
        e
        for e in events
        if e.get("method") == "session/update"
        and e["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    )
    chunk_text = msg_evt["params"]["update"]["content"]["text"]
    assert "MOCK_ACP_OK:" in chunk_text
    assert "MCP_RESULTS=" in chunk_text

    prompt_resp = next(e for e in events if e.get("id") == 3)
    assert prompt_resp["result"]["stopReason"] == "end_turn"

    logged = [json.loads(line) for line in trace_log.read_text(encoding="utf-8").splitlines()]
    assert len(logged) == 1
    assert logged[0]["engine"] == "acp"
    assert logged[0]["mcp_calls"][0]["ok"] is True
    assert [c["method"] for c in srv.calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]


def test_build_sample_plugin_zip_and_sha256sums(tmp_path: Path) -> None:
    zip_path, real_sha = build_sample_plugin_zip(
        tmp_path / "sample.zip",
        plugin_id="e2e.sample.unit",
        version="1.2.3",
        marker_value="v2",
    )
    assert zip_path.is_file()
    computed = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
    assert real_sha == computed

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = sorted(zf.namelist())
        assert names == ["e2e_sample_unit/__init__.py", "plugin.toml"]
        toml_text = zf.read("plugin.toml").decode("utf-8")
        assert 'id = "e2e.sample.unit"' in toml_text
        assert 'version = "1.2.3"' in toml_text
        assert 'api_version = "1.0"' in toml_text
        init_text = zf.read("e2e_sample_unit/__init__.py").decode("utf-8")
        assert "class SampleCatalogPlugin:" in init_text
        assert '"e2e_v2": "rpm"' in init_text

    sums_text = build_sha256sums_text([("sample.zip", real_sha.upper())])
    assert sums_text == f"{real_sha}  sample.zip\n"


def test_build_catalog_scenario_valid_and_corrupt(tmp_path: Path) -> None:
    ok_cfg = build_catalog_scenario(tmp_path / "ok", version="1.0.0", release_tag="v1.0.0")
    assert ok_cfg["listed_sha256"] == ok_cfg["sha256"]
    ok_routes = ok_cfg["routes"]
    api_url = "https://api.github.com/repos/nulz-org/e2e-sample-plugin/releases?per_page=30"
    asset_url = (
        "https://github.com/nulz-org/e2e-sample-plugin/releases/download/"
        "v1.0.0/e2e-sample-catalog-1.0.0.zip"
    )
    sums_url = (
        "https://github.com/nulz-org/e2e-sample-plugin/releases/download/v1.0.0/SHA256SUMS.txt"
    )
    assert set(ok_routes) == {api_url, asset_url, sums_url}
    assert all(r["status"] == 200 for r in ok_routes.values())
    sums_ok = (tmp_path / "ok" / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert ok_cfg["sha256"] in sums_ok

    bad_cfg = build_catalog_scenario(
        tmp_path / "bad",
        version="1.0.0",
        release_tag="v1.0.0",
        corrupt_sha256=True,
    )
    assert bad_cfg["listed_sha256"] != bad_cfg["sha256"]
    sums_bad = (tmp_path / "bad" / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert bad_cfg["listed_sha256"] in sums_bad
    assert bad_cfg["sha256"] not in sums_bad


def test_build_updater_scenario_and_write_config(tmp_path: Path) -> None:
    ok_cfg = build_updater_scenario(
        tmp_path / "ok",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
    )
    assert ok_cfg["listed_sha256"] == ok_cfg["sha256"]
    api50 = "https://api.github.com/repos/nulz-org/studio/releases?per_page=50"
    api30 = "https://api.github.com/repos/nulz-org/studio/releases?per_page=30"
    asset_url = (
        "https://github.com/nulz-org/studio/releases/download/v2.0.0/nulz-v2.0.0-macos-arm64.dmg"
    )
    sums_url = "https://github.com/nulz-org/studio/releases/download/v2.0.0/SHA256SUMS.txt"
    assert set(ok_cfg["routes"]) == {api50, api30, asset_url, sums_url}
    assert all(r["status"] == 200 for r in ok_cfg["routes"].values())

    corrupt_cfg = build_updater_scenario(
        tmp_path / "corrupt",
        corrupt_sha256=True,
    )
    assert corrupt_cfg["listed_sha256"] != corrupt_cfg["sha256"]
    assert corrupt_cfg["listed_sha256"] in (tmp_path / "corrupt" / "SHA256SUMS.txt").read_text(
        encoding="utf-8"
    )

    fail_cfg = build_updater_scenario(
        tmp_path / "fail500",
        fail_api_http_status=500,
    )
    assert fail_cfg["routes"][api50]["status"] == 500
    assert fail_cfg["routes"][api30]["status"] == 500
    assert "500" in json.loads(fail_cfg["routes"][api50]["body"])["message"]

    cfg_path = write_mock_services_config(
        tmp_path / "cfg" / "services.json",
        catalog=build_catalog_scenario(tmp_path / "cat"),
        updater=ok_cfg,
    )
    assert cfg_path.is_file()
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["schema_version"] == 1
    assert parsed["catalog"]["entries"][0]["plugin_id"] == "e2e.sample.catalog"
    assert parsed["updater"]["platform_target"]["supported"] is True
    leftovers = list((tmp_path / "cfg").glob(".mock_services_*.tmp"))
    assert leftovers == []


def test_create_mock_cli_wrapper_platforms_and_exec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert WIN32_LAUNCHER_C.is_file()
    launcher_src = WIN32_LAUNCHER_C.read_text(encoding="utf-8")
    for token in (
        "GetCommandLineW",
        "CreateProcessW",
        "CreateJobObjectW",
        "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
        "AssignProcessToJobObject",
        "ResumeThread",
        ".launch",
    ):
        assert token in launcher_src

    py_posix = "/opt/my python/python3"
    posix = create_mock_cli_wrapper(
        tmp_path / "posix",
        name="mock-cli.py",
        python_executable=py_posix,
        platform_name="linux",
    )
    assert posix.name == "mock-cli"
    posix_text = posix.read_bytes().decode("utf-8")
    assert posix_text.startswith("#!/bin/sh\n")
    assert shlex.quote(py_posix) in posix_text
    assert shlex.quote(str(MOCK_CLI_SCRIPT)) in posix_text

    py_win = r"C:\Program Files\Python\python.exe"
    win = create_mock_cli_wrapper(
        tmp_path / "win",
        name="mock-cli.py",
        python_executable=py_win,
        platform_name="win32",
        prefer_native_exe=False,
    )
    assert win.name == "mock-cli.cmd"
    assert win.read_bytes() == f'@echo off\r\n"{py_win}" "{MOCK_CLI_SCRIPT}" %*\r\n'.encode()

    win_from_exe = create_mock_cli_wrapper(
        tmp_path / "win_exe_suffix",
        name="mock-cli.exe",
        python_executable=py_win,
        platform_name="win32",
        prefer_native_exe=False,
    )
    assert win_from_exe.name == "mock-cli.cmd"

    live = create_mock_cli_wrapper(tmp_path / "live", name="mock-cli-live")
    if sys.platform == "win32":
        assert live.suffix == ".exe"
        launch_file = live.with_suffix(".launch")
        assert launch_file.is_file()
        assert launch_file.read_bytes() == (f"{sys.executable}\n{MOCK_CLI_SCRIPT}\n").encode()

    trace_log = tmp_path / "live-trace.jsonl"
    monkeypatch.setenv("NULZ_E2E_MOCK_CLI_LOG", str(trace_log))
    system_prompt = '& | < > (test)\nLine 2 "quoted" %PATH%'
    stdin_msg = json.dumps({"type": "user", "message": {"role": "user", "content": "ping"}})
    proc = subprocess.run(
        [str(live), "--input-format=stream-json", "--append-system-prompt", system_prompt],
        input=stdin_msg + "\n",
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert any(
        e.get("type") == "stream_event" and "MOCK_CLAUDE_OK:" in e["event"]["delta"]["text"]
        for e in events
    )
    logged = _read_jsonl(trace_log)
    assert len(logged) == 1
    assert "--append-system-prompt" in logged[0]["argv"]
    idx = logged[0]["argv"].index("--append-system-prompt")
    assert logged[0]["argv"][idx + 1] == system_prompt


def test_win32_launcher_build_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(win32_launcher_build.has_win32_launcher_compiler(), bool)

    formatted = win32_launcher_build.format_launch_file(
        r"C:\Program Files\Python\python.exe",
        r"C:\work\mock_cli.py",
    )
    assert formatted == "C:\\Program Files\\Python\\python.exe\nC:\\work\\mock_cli.py\n"

    for bad_val in ("", "line1\nline2", "line1\rline2", "bad\x00path"):
        with pytest.raises(ValueError):
            win32_launcher_build.format_launch_file(bad_val, r"C:\work\mock_cli.py")
        with pytest.raises(ValueError):
            win32_launcher_build.format_launch_file(r"C:\Python\python.exe", bad_val)

    def _forbid_discovery(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("compiler discovery must not run when launcher cache is populated")

    monkeypatch.setattr("lab.mock_cli_agent.sys.platform", "win32")
    monkeypatch.setattr(win32_launcher_build, "_LAUNCHER_CACHE", {})
    monkeypatch.setattr(win32_launcher_build, "find_msvc_vcvars", _forbid_discovery)
    monkeypatch.setattr(win32_launcher_build, "find_mingw_gcc", _forbid_discovery)

    cache_tmp = tmp_path / "cached_tmp"
    cache_dir = cache_tmp / "nulz-e2e-mock-cli-launcher"
    cache_dir.mkdir(parents=True)
    digest = hashlib.sha256(WIN32_LAUNCHER_C.read_bytes()).hexdigest()[:16]
    arch = win32_launcher_build._sanitized_arch()
    pe64_blob = (
        b"MZ" + b"\x00" * 0x3A + struct.pack("<I", 0x40) + b"PE\x00\x00" + struct.pack("<H", 0x8664)
    )
    cached_exe = cache_dir / f"mock-cli-launcher-{digest}-{arch}.exe"
    cached_exe.write_bytes(pe64_blob)
    monkeypatch.setattr(win32_launcher_build.tempfile, "gettempdir", lambda: str(cache_tmp))

    native = create_mock_cli_wrapper(
        tmp_path / "native",
        name="mock-cli.cmd",
        python_executable=r"C:\Python\python.exe",
        platform_name="win32",
        prefer_native_exe=True,
    )
    assert native.name == "mock-cli.exe"
    assert native.read_bytes() == pe64_blob
    assert (
        native.with_suffix(".launch").read_bytes()
        == (f"C:\\Python\\python.exe\n{MOCK_CLI_SCRIPT}\n").encode()
    )

    monkeypatch.setattr(win32_launcher_build, "_LAUNCHER_CACHE", {})
    monkeypatch.setattr(win32_launcher_build, "find_msvc_vcvars", lambda _arch="any": None)
    monkeypatch.setattr(win32_launcher_build, "find_mingw_gcc", lambda _arch="any": None)
    monkeypatch.setattr(win32_launcher_build.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    with pytest.raises(RuntimeError, match="No Windows C compiler found"):
        create_mock_cli_wrapper(
            tmp_path / "missing_compiler",
            name="mock-cli.cmd",
            python_executable=r"C:\Python\python.exe",
            platform_name="win32",
            prefer_native_exe=True,
        )

    from lab import _win32_toolchain as win32_toolchain

    def _only_bare_gcc(name: str) -> str | None:
        if name in ("gcc", "gcc.exe"):
            return r"C:\msys64\usr\bin\gcc.exe"
        return None

    monkeypatch.setattr(win32_toolchain.shutil, "which", _only_bare_gcc)
    assert win32_toolchain.find_mingw_gcc("any") is None


def _live_tx(core: VirtualEcuCore, data: bytes) -> bytes:
    frames = core.handle_can_frame(LIVE_TUNING_TX_CAN_ID, data)
    assert len(frames) == 1
    rx_id, rx_data, is_ext = frames[0]
    assert rx_id == LIVE_TUNING_RX_CAN_ID
    assert is_ext is False
    return rx_data


def test_virtual_ecu_live_tuning_can_protocol() -> None:
    core = VirtualEcuCore()
    assert _live_tx(core, b"\x01\x01\x00\x00\x00\x00\x00\x00") == (
        b"\x81\x01\x00\x00\x00\x00\x00\x00"
    )

    addr = 0x0100
    hi, lo = (addr >> 8) & 0xFF, addr & 0xFF
    unpatched_third = core.state.rom[addr + 2]
    assert _live_tx(core, bytes((0x02, 0x02, hi, lo, 2, 0xAA, 0xBB, 0))) == (
        bytes((0x82, 0x02, 0x00, hi, lo, 2, 0, 0))
    )
    assert _live_tx(core, bytes((0x03, 0x03, hi, lo, 3, 0, 0, 0))) == (
        bytes((0x83, 0x03, 0x00, hi, lo, 0xAA, 0xBB, unpatched_third))
    )
    snap = core.snapshot()
    assert snap["live_ram_patch_count"] == 2
    assert snap["live_ram_patches"] == {"0x0100": 0xAA, "0x0101": 0xBB}

    # Invalid length (0 or 4), out-of-range address, non-8-byte frame, and unknown opcode
    for bad_len in (0, 4):
        assert _live_tx(core, bytes((0x02, 0x04, hi, lo, bad_len, 0, 0, 0)))[2] == 0x02
        assert _live_tx(core, bytes((0x03, 0x05, hi, lo, bad_len, 0, 0, 0)))[2] == 0x02
    oor_hi, oor_lo = (SYNTH_ROM_SIZE >> 8) & 0xFF, SYNTH_ROM_SIZE & 0xFF
    assert _live_tx(core, bytes((0x02, 0x06, oor_hi, oor_lo, 1, 0x55, 0, 0)))[2] == 0x01
    assert _live_tx(core, bytes((0x03, 0x07, oor_hi, oor_lo, 1, 0, 0, 0)))[2] == 0x01
    assert _live_tx(core, b"\x01\x08\x00") == b"\xff\x00\x13\x00\x00\x00\x00\x00"
    assert _live_tx(core, b"\x77\x09\x00\x00\x00\x00\x00\x00") == (
        b"\xff\x09\x11\x00\x00\x00\x00\x00"
    )

    # UNMAP_RANGE removes only the targeted range
    assert _live_tx(core, bytes((0x02, 0x0A, 0x01, 0x10, 1, 0xCC, 0, 0)))[2] == 0x00
    assert _live_tx(core, bytes((0x05, 0x0B, hi, lo, 0, 2, 0, 0))) == (
        b"\x85\x0b\x00\x00\x02\x00\x00\x00"
    )
    assert core.snapshot()["live_ram_patches"] == {"0x0110": 0xCC}

    # REVERT_ALL clears remaining patches and increments counter
    assert _live_tx(core, b"\x04\x0c\x00\x00\x00\x00\x00\x00") == (
        b"\x84\x0c\x00\x00\x01\x00\x00\x00"
    )
    snap_after_revert = core.snapshot()
    assert snap_after_revert["live_ram_patch_count"] == 0
    assert snap_after_revert["stats"]["live_tuning_reverts"] == 1

    # UDS 0x11 0x01 ECU Reset clears live RAM patches
    assert _live_tx(core, bytes((0x02, 0x0D, hi, lo, 1, 0xDD, 0, 0)))[2] == 0x00
    reset_frames = core.handle_can_frame(ECU_REQUEST_CAN_ID, b"\x02\x11\x01\x00\x00\x00\x00\x00")
    assert reset_frames == [(ECU_RESPONSE_CAN_ID, b"\x02\x51\x01\x00\x00\x00\x00\x00", False)]
    assert core.snapshot()["live_ram_patch_count"] == 0


def test_updater_resolve_asset_and_no_asset_suffixes(tmp_path: Path) -> None:
    asset_name = "nulz-v2.0.0-win-x64.zip"
    asset_path = tmp_path / asset_name
    asset_path.write_bytes(b"zip")

    assert (
        _resolve_downloaded_asset_from_cmd(["explorer.exe", f"/select,{asset_path}"], asset_name)
        == asset_path
    )
    assert (
        _resolve_downloaded_asset_from_cmd(
            ["explorer.exe", f'/SELECT,"{asset_path}"'],
            asset_name,
        )
        == asset_path
    )
    assert _resolve_downloaded_asset_from_cmd([str(asset_path)], asset_name) == asset_path
    assert _resolve_downloaded_asset_from_cmd([str(tmp_path)], asset_name) == asset_path
    with pytest.raises(AssertionError):
        _resolve_downloaded_asset_from_cmd(["explorer.exe", "/select,"], asset_name)
    with pytest.raises(AssertionError):
        _resolve_downloaded_asset_from_cmd(
            ["explorer.exe", f"/select,{tmp_path / 'missing.zip'}"],
            asset_name,
        )

    scenario = build_updater_scenario(tmp_path / "updater_cfg")
    assert "asset_suffixes" not in scenario["platform_target"]
    assert not hasattr(virtual_ecu_module, "build_synthetic_json_pack_dict")


def test_virtual_ecu_server_parse_errors_and_client_eof() -> None:
    server = VirtualEcuServer(broadcast_hz=0.0)
    server.start()
    try:
        resps = _raw_tcp_json_exchange(
            server.host,
            server.port,
            [
                {"type": "control", "cmd": "set_vbat"},
                {"type": "can_tx", "can_id": ECU_REQUEST_CAN_ID, "data_hex": "ZZ"},
                {"type": "can_tx", "data_hex": "02010C"},
                {"type": "kline_tx", "data_hex": "NOT_HEX"},
                {"type": "control", "cmd": "ping"},
            ],
        )
        assert resps[0]["ok"] is False
        assert resps[1]["type"] == "error"
        assert resps[2]["type"] == "error"
        assert resps[3]["type"] == "error"
        assert resps[4] == {"ok": True, "cmd": "ping"}

        client = VirtualEcuControlClient(server.host, server.port, timeout_s=2.0)
        try:
            assert client.ping()["ok"] is True
            server.stop()
            with pytest.raises(ConnectionError):
                client.command("ping")
        finally:
            client.close()
    finally:
        server.stop()


def test_uds_erase_size_zero_and_transfer_error_handling() -> None:
    core = VirtualEcuCore()
    st = core.state
    st.diagnostic_session = 0x02
    st.security_unlocked = True

    erase_zero = b"\x31\x01\xff\x00" + (0).to_bytes(4, "big") + (0).to_bytes(4, "big")
    assert _handle_erase_memory(st, erase_zero) == b"\x7f\x31\x31"
    assert st.dirty_regions == []
    assert st.ecu_corrupted is False

    dl_req = b"\x34\x00\x44" + (0x0100).to_bytes(4, "big") + (8).to_bytes(4, "big")
    assert handle_uds_request(st, dl_req) == b"\x74\x20\x04\x02"
    st.fail_transfer_block = 1
    assert handle_uds_request(st, b"\x36\x01" + b"\xaa" * 4) == b"\x7f\x36\x72"
    assert st.ecu_corrupted is True
    assert st.transfer is None
    assert handle_uds_request(st, b"\x37") == b"\x7f\x37\x24"

    st.fail_transfer_block = None
    st.ecu_corrupted = False
    original_slice = bytes(st.rom[0x0100:0x0108])
    assert handle_uds_request(st, dl_req) == b"\x74\x20\x04\x02"
    assert handle_uds_request(st, b"\x36\x01" + b"\x55" * 4) == b"\x76\x01"
    assert handle_uds_request(st, b"\x37") == b"\x7f\x37\x24"
    assert st.transfer is None
    assert bytes(st.rom[0x0100:0x0108]) == original_slice


def test_detect_engine_concurrent_trace_log_and_read_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert detect_engine(["--input-format=stream-json"]) == "claude"

    log_path = tmp_path / "concurrent.jsonl"
    monkeypatch.setenv("NULZ_E2E_MOCK_CLI_LOG", str(log_path))
    thread_count = 6
    per_thread = 15
    barrier = threading.Barrier(thread_count)
    errors: list[BaseException] = []

    def _writer(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(per_thread):
                _append_trace_log({"tid": tid, "idx": idx})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    records = _read_jsonl(log_path)
    assert len(records) == thread_count * per_thread
    assert {(r["tid"], r["idx"]) for r in records} == {
        (tid, idx) for tid in range(thread_count) for idx in range(per_thread)
    }

    partial_path = tmp_path / "partial.jsonl"
    partial_path.write_text('{"seq":1}\n{"seq":2}\n{"seq":3', encoding="utf-8")
    assert _read_jsonl(partial_path) == [{"seq": 1}, {"seq": 2}]
    only_partial = tmp_path / "only_partial.jsonl"
    only_partial.write_text('{"seq":1', encoding="utf-8")
    assert _read_jsonl(only_partial) == []
