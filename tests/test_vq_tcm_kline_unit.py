"""Standalone unit tests for the RE5R05A ``31000-JK04C`` TCM K-Line KWP2000/DDL2 simulator."""

from __future__ import annotations

import struct

from lab.virtual_ecu.client import VirtualEcuControlClient, VirtualEcuKlineLink
from plugin_suites.vq.virtual_hitachi_ecu import (
    TCM_KLINE_SOURCE_ADDR,
    TCM_KLINE_TARGET_ADDR,
)
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer
from plugin_suites.vq.virtual_hitachi_tcm import (
    TCM_DID_SUPPORT_BITMAPS,
    TCM_KLINE_DID_LAYOUT,
    TCM_LID_SUPPORT_BITMAPS,
)
from plugin_suites.vq.virtual_hitachi_watch import decode_kwp_frame, encode_kwp_frame


def _kline_xchg(link: VirtualEcuKlineLink, payload: bytes) -> bytes:
    req = encode_kwp_frame(
        payload,
        target=TCM_KLINE_TARGET_ADDR,
        source=TCM_KLINE_SOURCE_ADDR,
    )
    link.write_bytes(req)
    parsed = decode_kwp_frame(link.read_bytes(512))
    assert parsed is not None
    dst, src, pdu = parsed
    assert dst == TCM_KLINE_SOURCE_ADDR
    assert src == TCM_KLINE_TARGET_ADDR
    return pdu


def test_virtual_tcm_kline_ddl2_services_bitmaps_and_sid14_levels() -> None:
    assert len(TCM_KLINE_DID_LAYOUT) == 96

    server = VirtualHitachiServer(host="127.0.0.1", port=0, broadcast_hz=0.0, cal_id="JK08A")
    server.start()
    try:
        with (
            VirtualEcuControlClient(server.host, server.port) as ctrl,
            VirtualEcuKlineLink(server.host, server.port) as kline,
        ):
            # StartCommunication + TesterPresent keepalive.
            assert _kline_xchg(kline, b"\x81") == b"\xc1\xe9\x8f"
            assert _kline_xchg(kline, b"\x3e") == b"\x7e"

            # SID 0x1A Nissan (no echo) and Bosch (echo sub-ID); bare 21 83 rejected with NRC 0x13.
            assert _kline_xchg(kline, b"\x1a\x80") == b"\x5a\x01\x08"
            assert _kline_xchg(kline, b"\x1a\x81") == b"\x5a\x00JK04C"
            assert _kline_xchg(kline, b"\x1a\x84") == b"\x5aRX2339"
            assert _kline_xchg(kline, b"\x1a\x89") == b"\x5a\x89BOSCH-HW1"
            assert _kline_xchg(kline, b"\x1a\x95") == b"\x5a\x95149149C3333"
            assert _kline_xchg(kline, b"\x1a\x9a") == b"\x5a\x9a\x02"
            assert _kline_xchg(kline, b"\x21\x83") == b"\x7f\x21\x13"

            # SID 0xA2 0x00 (2B/DTC without status byte) + allow_0xa2=False NRC 0x11.
            ctrl.set_dtcs(tcm_kline_dtcs=[[0x1757, 0x60], [0x0720, 0x20]])
            assert _kline_xchg(kline, b"\xa2\x00") == b"\xe2\x02\x17\x57\x07\x20"
            ctrl.command("set_tcm_kline_state", allow_0xa2=False)
            assert _kline_xchg(kline, b"\xa2\x00") == b"\x7f\xa2\x11"
            assert _kline_xchg(kline, b"\x18\x00\xff\x00") == b"\x58\x02\x17\x57\x60\x07\x20\x20"
            ctrl.command("set_tcm_kline_state", allow_0xa2=True)

            # SID 0x22 bare 3B support bitmaps + 5B data DIDs + SID 0x21 bare 2B bitmaps.
            for base_did in TCM_DID_SUPPORT_BITMAPS:
                resp = _kline_xchg(kline, bytes((0x22, (base_did >> 8) & 0xFF, base_did & 0xFF)))
                assert resp[:3] == bytes((0x62, (base_did >> 8) & 0xFF, base_did & 0xFF))
                assert len(resp) == 7
            for base_lid in TCM_LID_SUPPORT_BITMAPS:
                resp = _kline_xchg(kline, bytes((0x21, base_lid)))
                assert resp[:2] == bytes((0x61, base_lid))
                assert len(resp) == 6

            assert _kline_xchg(kline, b"\x22\x13\x0a\x04\x01") == b"\x62\x13\x0a\x84\xff"
            assert _kline_xchg(kline, b"\x22\x13\x06\x04\x01") == b"\x62\x13\x06\x40\xff"
            assert _kline_xchg(kline, b"\x22\x13\x0a") == b"\x7f\x22\x13"

            # SID 0xAC 0x81 + 21 81 04 01 monitor list and NRC 0x11 degradation.
            ac_req = b"\xac\x81\x02\x13\x0a\x02\x13\x06\x02\x13\x04"
            assert _kline_xchg(kline, ac_req) == b"\xec\x81"
            assert _kline_xchg(kline, b"\x21\x81\x04\x01") == b"\x61\x81\x84\xff\x40\xff\x00\xff"
            ctrl.command("set_tcm_kline_state", allow_0xac=False)
            assert _kline_xchg(kline, ac_req) == b"\x7f\xac\x11"
            ctrl.command("set_tcm_kline_state", allow_0xac=True)

            # SID 0x2C 0xF0 + 21 0xF0 over MPC555 SRAM and SID 0x23 SRAM read.
            assert _kline_xchg(kline, b"\x2c\xf0\x04") == b"\x6c\xf0"
            assert _kline_xchg(kline, b"\x2c\xf0\x03\x01\x01\x3f\xa7\x86") == b"\x6c\xf0"
            assert _kline_xchg(kline, b"\x21\xf0") == b"\x61\xf0\x84"
            assert _kline_xchg(kline, b"\x23\x3f\xa7\x86\x01") == b"\x63\x84"

            # Re-initializing with SID 0x81 (without 0x82) clears 0xAC and 0x2C dynamic lists.
            assert _kline_xchg(kline, b"\x81") == b"\xc1\xe9\x8f"
            assert _kline_xchg(kline, b"\x21\x81\x04\x01") == b"\x7f\x21\x22"
            assert _kline_xchg(kline, b"\x21\xf0") == b"\x7f\x21\x22"

            # SID 0x12 0x01 0x04 0x01 freeze frame + allow_0x12=False NRC 0x11.
            ctrl.command(
                "set_tcm_kline_state",
                freeze_frame={
                    "dtc_raw": 0x1757,
                    "vss_kmh": 48.0,
                    "input_rpm": 1600.0,
                    "engine_rpm": 2048.0,
                    "accel_eighths": 4.0,
                    "gear_ratio": 1.5,
                    "atf_temp_1_c": 82.0,
                    "atf_temp_2_c": 80.0,
                    "tc_slip_rpm": -20.0,
                    "atf_pres_sw_raw": 0x05,
                },
            )
            ff_dids = (*range(0x1401, 0x140B), 0x1501)
            ff_ac = bytearray(b"\xac\x81")
            for did in ff_dids:
                ff_ac.extend((0x02, (did >> 8) & 0xFF, did & 0xFF))
            assert _kline_xchg(kline, bytes(ff_ac)) == b"\xec\x81"
            ff_resp = _kline_xchg(kline, b"\x12\x01\x04\x01")
            assert ff_resp[:2] == b"\x52\x01"
            assert struct.unpack_from(">H", ff_resp, 2)[0] == 0x1757
            assert ff_resp[12:14] == b"\x05\x3f"
            ctrl.command("set_tcm_kline_state", allow_0x12=False)
            assert _kline_xchg(kline, b"\x12\x01\x04\x01") == b"\x7f\x12\x11"
            assert _kline_xchg(kline, b"\x22\x15\x01\x04\x01") == b"\x62\x15\x01\x05\x3f"

            # SID 0x14 records Level 2 (P/N), Level 11 (R + WOT + brake=0), Level 12 (+ brake=1).
            assert _kline_xchg(kline, b"\x14\xff\x00") == b"\x54\xff\x00"
            ctrl.command(
                "set_tcm_kline_state",
                dids={"0x130A": "8C", "0x1306": "80", "0x1304": "00"},
            )
            assert _kline_xchg(kline, b"\x14\xff\x00") == b"\x54\xff\x00"
            ctrl.command("set_tcm_kline_state", dids={"0x1304": "08"})
            assert _kline_xchg(kline, b"\x14\xff\x00") == b"\x54\xff\x00"
            stats = ctrl.get_stats()
            assert stats["tcm_kline_sid14_levels"] == [2, 11, 12]
    finally:
        server.stop()
