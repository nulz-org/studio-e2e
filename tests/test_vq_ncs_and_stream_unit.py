"""Standalone unit tests for VirtualHitachiVqCore NCS bitmaps, VIN CRC-16, S3, and 0x6FF stream."""

from __future__ import annotations

from plugin_suites.vq.virtual_hitachi_ecu import (
    VQ_CTRL_TX_CAN_ID,
    VQ_TELEMETRY_BASE_CAN_ID,
    VirtualHitachiVqCore,
)
from plugin_suites.vq.virtual_hitachi_ncs import (
    JDM_UNADVERTISED_DIDS,
    build_vin_record_19,
    crc16_x25,
)

_STREAM_START = bytes.fromhex("0100000000004BB0")
_STREAM_STOP = bytes.fromhex("0200000000008550")
_AUTOSTART_ON = bytes.fromhex("0301000000006AA1")
_AUTOSTART_OFF = bytes.fromhex("030000000000C0F0")


def test_virtual_hitachi_stream_control_6ff_and_6f8_status_bits() -> None:
    core = VirtualHitachiVqCore(cal_id="JK08A")
    # Default: stream enabled, autostart=False, saved=False -> byte 3 = 0x00.
    frames0 = dict(core.broadcast_frames())
    assert VQ_TELEMETRY_BASE_CAN_ID + 8 in frames0
    assert frames0[VQ_TELEMETRY_BASE_CAN_ID + 8][3] == 0x00

    # Stop stream via 0x6FF -> 0x6F0..0x6F8 suppressed while 23 stock CAN frames remain.
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _STREAM_STOP)
    frames_off = dict(core.broadcast_frames())
    assert VQ_TELEMETRY_BASE_CAN_ID not in frames_off
    assert VQ_TELEMETRY_BASE_CAN_ID + 8 not in frames_off
    assert 0x180 in frames_off and 0x551 in frames_off and 0x5C5 in frames_off

    # Bad CRC increments cmd_status error counter and does not re-enable stream.
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, bytes.fromhex("0100000000000000"))
    assert core.state.vq_stream_enabled is False
    assert (core.watch.cmd_status & 0x0F) == 1

    # Start stream + enable autostart -> 0x6F8 byte 3 has 0x10 (enabled) | 0x20 (saved).
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _STREAM_START)
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _AUTOSTART_ON)
    frames_on = dict(core.broadcast_frames())
    assert frames_on[VQ_TELEMETRY_BASE_CAN_ID + 8][3] == 0x30
    assert frames_on[VQ_TELEMETRY_BASE_CAN_ID + 8][7] == 0x00

    # Disable autostart -> byte 3 = 0x20 (disabled, saved).
    core.handle_can_frame(VQ_CTRL_TX_CAN_ID, _AUTOSTART_OFF)
    frames_dis = dict(core.broadcast_frames())
    assert frames_dis[VQ_TELEMETRY_BASE_CAN_ID + 8][3] == 0x20
    assert [entry["payload_hex"] for entry in core.state.stream_cmd_log] == [
        _STREAM_STOP.hex().upper(),
        _STREAM_START.hex().upper(),
        _AUTOSTART_ON.hex().upper(),
        _AUTOSTART_OFF.hex().upper(),
    ]


def test_virtual_hitachi_ncs_bitmaps_vin_crc16_nats_and_s3_nrc80() -> None:
    core = VirtualHitachiVqCore(cal_id="JK08A")
    assert crc16_x25(b"123456789") == 0x906E
    assert core._dispatch_ecm_pdu(b"\x10\xc0") == b"\x50\xc0"

    # 1. SID 0x22 bitmaps hide JDM unadvertised DIDs while direct 0x22 reads succeed.
    bm_1100 = core._dispatch_ecm_pdu(b"\x22\x11\x00")
    bm_1200 = core._dispatch_ecm_pdu(b"\x22\x12\x00")
    assert bm_1100 is not None and bm_1100[:3] == b"\x62\x11\x00" and len(bm_1100) == 7
    assert bm_1200 is not None and bm_1200[:3] == b"\x62\x12\x00" and len(bm_1200) == 7
    # Unadvertised 0x1117 (bit 22 -> byte 2 bit 1 in 0x1100) is clear in bitmap, readable directly.
    assert (bm_1100[3 + 2] & (0x80 >> 6)) == 0
    for unadv_did in sorted(JDM_UNADVERTISED_DIDS):
        resp = core._dispatch_ecm_pdu(b"\x22" + unadv_did.to_bytes(2, "big"))
        assert resp is not None and resp[0] == 0x62
    # Excluded/unsupported 0x118A returns NRC 0x31.
    assert core._dispatch_ecm_pdu(b"\x22\x11\x8a") == b"\x7f\x22\x31"

    # 2. SID 0x30/0x31/0x32/0x3B bitmaps + NATS lock gating.
    for req, pos_sid in (
        (b"\x30\x00", 0x70),
        (b"\x31\x00", 0x71),
        (b"\x32\x00", 0x72),
        (b"\x3b\x00", 0x7B),
    ):
        resp = core._dispatch_ecm_pdu(req)
        assert resp is not None and resp[0] == pos_sid and len(resp) == 6

    core.handle_control("set_ncs_state", {"nats_locked": True})
    assert core._dispatch_ecm_pdu(b"\x30\x00") == b"\x7f\x30\x22"
    assert core._dispatch_ecm_pdu(b"\x3b\x00") == b"\x7f\x3b\x22"
    # SID 0x22 remains available while NATS-locked.
    resp_22 = core._dispatch_ecm_pdu(b"\x22\x12\x01")
    assert resp_22 is not None and resp_22[0] == 0x62
    core.handle_control("set_ncs_state", {"nats_locked": False})

    # 3. 3B 81 / 21 81 VIN CRC-16/X-25 blank slots, write, readback, and corruption control.
    for blank_hex in ("00" * 19, "FF" * 19, ("20" * 17) + "0000", ("20" * 17) + "FFFF"):
        core.handle_control("set_ncs_state", {"vin_record_hex": blank_hex})
        assert core._dispatch_ecm_pdu(b"\x21\x81") == b"\x61\x81" + bytes.fromhex(blank_hex)
    rec19 = bytes(build_vin_record_19(b"JN1BV7AR7EM680111"))
    assert core._dispatch_ecm_pdu(b"\x3b\x81" + rec19) == b"\x7b\x81"
    assert core._dispatch_ecm_pdu(b"\x21\x81") == b"\x61\x81" + rec19
    core.handle_control("set_ncs_state", {"corrupt_vin_crc": True})
    bad_rb = core._dispatch_ecm_pdu(b"\x21\x81")
    assert bad_rb is not None and bad_rb != b"\x61\x81" + rec19

    # 4. S3 timeout returns NRC 0x80 in 0x81, while both 0xC0 and 0xFB remain operational.
    core.handle_control("simulate_s3_timeout", {})
    assert core._dispatch_ecm_pdu(b"\x22\x12\x01") == b"\x7f\x22\x80"
    assert core._dispatch_ecm_pdu(b"\x30\x00") == b"\x7f\x30\x80"
    assert core._dispatch_ecm_pdu(b"\x21\x10") == b"\x7f\x21\x80"
    assert core._dispatch_ecm_pdu(b"\x3e\x01") == b"\x7f\x3e\x80"

    assert core._dispatch_ecm_pdu(b"\x10\xfb") == b"\x50\xfb"
    assert core._dispatch_ecm_pdu(b"\x3e\x01") == b"\x7e\x01"
    fb_did = core._dispatch_ecm_pdu(b"\x22\x12\x01")
    assert fb_did is not None and fb_did[0] == 0x62
    fb_id = core._dispatch_ecm_pdu(b"\x21\x10")
    assert fb_id is not None and fb_id[:2] == b"\x61\x10"

    core.handle_control("simulate_s3_timeout", {})
    assert core._dispatch_ecm_pdu(b"\x10\xc0") == b"\x50\xc0"
    ok_after = core._dispatch_ecm_pdu(b"\x22\x12\x01")
    assert ok_after is not None and ok_after[0] == 0x62


def test_virtual_hitachi_6f5_encodes_exhaust_cvtc_state() -> None:
    core = VirtualHitachiVqCore(cal_id="JK08A")
    default_frames = dict(core.broadcast_frames())
    assert default_frames[VQ_TELEMETRY_BASE_CAN_ID + 5][5:8] == bytes((128, 128, 128))

    core.handle_control(
        "set_vq_state",
        {
            "exhaust_cvtc_target": 12.5,
            "exhaust_cvtc_b1": 12.0,
            "exhaust_cvtc_b2": 9.5,
        },
    )
    patched_frames = dict(core.broadcast_frames())
    assert patched_frames[VQ_TELEMETRY_BASE_CAN_ID + 5][5:8] == bytes((153, 152, 147))


def test_virtual_hitachi_0x5c5_0x1a5_wheel_polarity_and_module_clear_policy() -> None:
    import struct

    from plugin_suites.vq.virtual_hitachi_ecu import VQ_STOCK_CAN_IDS

    core = VirtualHitachiVqCore(cal_id="JK08A")
    core.handle_control(
        "set_vq_state",
        {
            "awd_clutch_cmd_raw": 0x1C,
            "parking_brake": True,
            "odometer_km": 135790,
            "wheel_speed_fl_kmh": 82.0,
            "wheel_speed_fr_kmh": 80.0,
            "wheel_speed_rl_kmh": 83.0,
            "wheel_speed_rr_kmh": 81.0,
        },
    )
    frames = dict(core.emit_stock_can_frames())
    assert set(frames) == set(VQ_STOCK_CAN_IDS) and len(frames) == 23
    assert frames[0x1A5][2] == 0x1C
    assert frames[0x5C5][0] == 0x44
    assert int.from_bytes(frames[0x5C5][1:4], "big") == 135790

    # Right-before-left ordering at 0.00512 km/h/LSB.
    fr_raw, fl_raw = struct.unpack_from(">HH", frames[0x284], 0)
    rr_raw, rl_raw = struct.unpack_from(">HH", frames[0x285], 0)
    assert fr_raw == round(80.0 / 0.00512) and fl_raw == round(82.0 / 0.00512)
    assert rr_raw == round(81.0 / 0.00512) and rl_raw == round(83.0 / 0.00512)

    # Module clear rejection policy + PDU log for BCM/IPDM fallback verification.
    core.handle_control(
        "set_module_dtcs",
        {
            "module": "bcm",
            "dtcs": [(0xB260, 0x60)],
            "clear_reject_pdus": {"14FF00": 0x12},
            "clear_logs": True,
        },
    )
    bcm = core.modules["bcm"]
    assert bcm.handle_pdu(b"\x14\xff\x00", lambda: None) == b"\x7f\x14\x12"
    assert len(bcm.dtcs) == 1
    assert bcm.handle_pdu(b"\x14\xff\xff", lambda: None) == b"\x54\xff\xff"
    assert bcm.dtcs == []
    assert core.snapshot()["module_clear_pdu_logs"]["bcm"] == ["14FF00", "14FFFF"]
