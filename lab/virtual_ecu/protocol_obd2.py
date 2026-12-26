"""SAE J1979 OBD-II request handler for VirtualECU."""

from __future__ import annotations

from .protocol_state import DEFAULT_CVN, VirtualEcuState

_SUPPORTED_MODE01_PIDS: frozenset[int] = frozenset(
    {0x04, 0x05, 0x0C, 0x0D, 0x0E, 0x0F, 0x11, 0x20, 0x40, 0x42}
)
_SUPPORTED_FF_PIDS: frozenset[int] = frozenset({0x05, 0x0C, 0x0D, 0x11})


def _clamp_u8(val: float) -> int:
    return max(0, min(0xFF, round(val)))


def _clamp_u16(val: float) -> int:
    return max(0, min(0xFFFF, round(val)))


def _bitmap_bytes(base_pid: int, supported: frozenset[int]) -> bytes:
    mask = 0
    for pid in range(base_pid + 1, base_pid + 33):
        if pid in supported:
            mask |= 1 << (32 - (pid - base_pid))
    return mask.to_bytes(4, "big")


def _encode_mode01_pid(state: VirtualEcuState, pid: int) -> bytes | None:
    if pid in (0x00, 0x20, 0x40):
        return _bitmap_bytes(pid, _SUPPORTED_MODE01_PIDS)
    encoders: dict[int, bytes] = {
        0x04: bytes((_clamp_u8(state.throttle_pct * 255.0 / 100.0),)),
        0x05: bytes((_clamp_u8(state.coolant_c + 40.0),)),
        0x0C: _clamp_u16(state.rpm * 4.0).to_bytes(2, "big"),
        0x0D: bytes((_clamp_u8(state.vss_kmh),)),
        0x0E: bytes((_clamp_u8((state.timing_deg + 64.0) * 2.0),)),
        0x0F: bytes((_clamp_u8(state.iat_c + 40.0),)),
        0x11: bytes((_clamp_u8(state.throttle_pct * 255.0 / 100.0),)),
        0x42: _clamp_u16(state.vbat_v * 1000.0).to_bytes(2, "big"),
    }
    return encoders.get(pid)


def _handle_mode01(state: VirtualEcuState, req: bytes) -> bytes:
    pids = req[1:7]
    if not pids:
        return b"\x7f\x01\x13"
    if state.fail_multi_pid and len(pids) > 1:
        return b"\x7f\x01\x13"
    body = bytearray(b"\x41")
    matched = 0
    for pid in pids:
        encoded = _encode_mode01_pid(state, pid)
        if encoded is not None:
            body.append(pid)
            body.extend(encoded)
            matched += 1
    if matched == 0:
        return b"\x7f\x01\x12"
    return bytes(body)


def _handle_mode02(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 3:
        return b"\x7f\x02\x13"
    pid, frame = req[1], req[2]
    if frame != 0:
        return bytes((0x42, 0x02, frame, 0x00, 0x00)) if pid == 0x02 else b"\x7f\x02\x12"
    if state.obd_freeze_frame_dtc is None:
        return b"\x42\x02\x00\x00\x00" if pid == 0x02 else b"\x7f\x02\x12"
    if pid == 0x02:
        return bytes((0x42, 0x02, 0x00)) + state.obd_freeze_frame_dtc.to_bytes(2, "big")
    if pid == 0x00:
        return bytes((0x42, 0x00, 0x00)) + _bitmap_bytes(0x00, _SUPPORTED_FF_PIDS)
    encoders: dict[int, bytes] = {
        0x05: bytes((_clamp_u8(state.obd_freeze_frame_coolant_c + 40.0),)),
        0x0C: _clamp_u16(state.obd_freeze_frame_rpm * 4.0).to_bytes(2, "big"),
        0x0D: bytes((_clamp_u8(state.obd_freeze_frame_vss_kmh),)),
        0x11: bytes((_clamp_u8(state.obd_freeze_frame_throttle_pct * 255.0 / 100.0),)),
    }
    encoded = encoders.get(pid)
    return b"\x7f\x02\x12" if encoded is None else bytes((0x42, pid, 0x00)) + encoded


def _encode_dtc_list(resp_sid: int, dtcs: list[int]) -> bytes:
    out = bytearray((resp_sid, len(dtcs) & 0xFF))
    for code in dtcs:
        out.extend((code & 0xFFFF).to_bytes(2, "big"))
    return bytes(out)


def _handle_mode04(state: VirtualEcuState) -> bytes:
    state.obd_confirmed_dtcs.clear()
    state.obd_pending_dtcs.clear()
    state.obd_freeze_frame_dtc = None
    return b"\x44"


def _handle_mode09(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x09\x13"
    pid = req[1]
    if pid == 0x02:
        return b"\x49\x02\x01" + state.vin.encode("ascii")
    if pid == 0x04:
        return b"\x49\x04\x01" + state.cal_id.encode("ascii")
    if pid == 0x06:
        return b"\x49\x06\x01" + DEFAULT_CVN
    return b"\x7f\x09\x12"


def handle_obd2_request(state: VirtualEcuState, req: bytes) -> bytes:
    """Dispatch an OBD-II Mode 01..0A payload and return the response payload."""
    mode = req[0]
    state.stats["obd2_requests"] += 1
    handlers = {
        0x01: lambda: _handle_mode01(state, req),
        0x02: lambda: _handle_mode02(state, req),
        0x03: lambda: _encode_dtc_list(0x43, state.obd_confirmed_dtcs),
        0x04: lambda: _handle_mode04(state),
        0x07: lambda: _encode_dtc_list(0x47, state.obd_pending_dtcs),
        0x09: lambda: _handle_mode09(state, req),
        0x0A: lambda: _encode_dtc_list(0x4A, state.obd_permanent_dtcs),
    }
    handler = handlers.get(mode)
    return handler() if handler is not None else bytes((0x7F, mode, 0x11))
