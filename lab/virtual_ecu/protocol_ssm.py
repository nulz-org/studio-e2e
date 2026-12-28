"""Subaru Select Monitor 2 (SSM2) CAN and K-Line handler for VirtualECU."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .protocol_state import VirtualEcuState

SSM_HEADER_BYTE = 0x80
SSM_ECU_DST = 0x10
SSM_TESTER_SRC = 0xF0

# 3B SSM ID + 5B ECU ID ("E2E5594E01") + capability bytes:
# cap[8]=0xFF (P2, P7, P8, P9, P11, P13, P24), cap[9]=0x8F (bit7=P25 + low bits),
# cap[10]=0x51 (bits 6/4/0 enabled for S1/S10/S2; bit 5=0 for S99).
_SSM_INIT_BODY = b"\xa1\xb2\xc3\xe2\xe5\x59\x4e\x01\xff\x8f\x51\x00\x00\x00\x00\x01"
_SSM_INIT_RESPONSE = b"\xff" + _SSM_INIT_BODY
_SSM_CAN_INIT_RESPONSE = b"\xea" + _SSM_INIT_BODY


def _clamp_u8(val: float) -> int:
    return max(0, min(0xFF, round(val)))


def _clamp_u16(val: float) -> int:
    return max(0, min(0xFFFF, round(val)))


def _read_ssm_byte(state: VirtualEcuState, addr: int) -> int:
    rpm_raw = _clamp_u16(state.rpm * 4.0)
    fixed: dict[int, int] = {
        0x000008: _clamp_u8(state.coolant_c + 40.0),
        0x00000E: (rpm_raw >> 8) & 0xFF,
        0x00000F: rpm_raw & 0xFF,
        0x000010: _clamp_u8(state.vss_kmh),
        0x000015: _clamp_u8(state.throttle_pct * 2.55),
        0x00001C: _clamp_u8(state.vbat_v / 0.08),
        0x000060: 0x40 if state.ssm_dtc_active else 0x00,
    }
    if addr in fixed:
        return fixed[addr]
    if addr in state.ssm_memory:
        return state.ssm_memory[addr]
    if 0 <= addr < len(state.rom):
        return state.rom[addr]
    return 0x00


def _handle_read_addrs(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 5 or req[1] != 0x00 or (len(req) - 2) % 3 != 0:
        return b"\x7f\xa8\x13"
    out = bytearray((0xE8,))
    for idx in range(2, len(req), 3):
        addr = int.from_bytes(req[idx : idx + 3], "big")
        out.append(_read_ssm_byte(state, addr))
    return bytes(out)


def _handle_read_block(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) != 6 or req[1] != 0x00:
        return b"\x7f\xa0\x13"
    addr = int.from_bytes(req[2:5], "big")
    length = req[5] + 1
    out = bytearray((0xE0,))
    for offset in range(length):
        cur = addr + offset
        if cur in state.ssm_memory:
            out.append(state.ssm_memory[cur])
        elif 0 <= cur < len(state.rom):
            out.append(state.rom[cur])
        else:
            out.append(0x00)
    return bytes(out)


def _handle_write_addr(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) != 5:
        return b"\x7f\xb8\x13"
    addr = int.from_bytes(req[1:4], "big")
    val = req[4]
    if addr == 0x000060 and val == 0x40:
        state.ssm_dtc_active = False
    else:
        state.ssm_memory[addr] = val
    return bytes((0xF8, val))


def handle_ssm_payload(
    state: VirtualEcuState,
    req: bytes,
    *,
    allow_can_init: bool = False,
) -> bytes:
    """Dispatch a raw SSM2 command payload (shared by CAN ISO-TP and K-Line)."""
    cmd = req[0]
    state.stats["ssm_requests"] += 1
    if cmd == 0xAA:
        return _SSM_CAN_INIT_RESPONSE if allow_can_init else bytes((0x7F, cmd, 0x11))
    handlers = {
        0xBF: lambda: _SSM_INIT_RESPONSE,
        0xA8: lambda: _handle_read_addrs(state, req),
        0xA0: lambda: _handle_read_block(state, req),
        0xB8: lambda: _handle_write_addr(state, req),
    }
    handler = handlers.get(cmd)
    return handler() if handler is not None else bytes((0x7F, cmd, 0x11))


def encode_ssm_kline_packet(
    payload: bytes,
    *,
    dst: int = SSM_TESTER_SRC,
    src: int = SSM_ECU_DST,
) -> bytes:
    """Wrap an SSM2 payload in K-Line framing with 8-bit additive checksum."""
    hdr = bytes((SSM_HEADER_BYTE, dst & 0xFF, src & 0xFF, len(payload) & 0xFF))
    body = hdr + bytes(payload)
    return body + bytes((sum(body) & 0xFF,))


def decode_ssm_kline_packet(raw: bytes) -> tuple[int, int, bytes]:
    """Validate and decode an SSM2 K-Line packet into ``(dst, src, payload)``."""
    if len(raw) < 6:
        raise ValueError(f"SSM2 K-Line packet too short ({len(raw)} bytes)")
    if raw[0] != SSM_HEADER_BYTE:
        raise ValueError(f"invalid SSM2 header byte 0x{raw[0]:02X}")
    dst, src, plen = raw[1], raw[2], raw[3]
    total = 4 + plen + 1
    if plen < 1 or len(raw) != total:
        raise ValueError(f"SSM2 K-Line packet length mismatch (expected {total}, got {len(raw)})")
    expected_cs = sum(raw[: total - 1]) & 0xFF
    if raw[total - 1] != expected_cs:
        raise ValueError(
            f"SSM2 K-Line checksum mismatch (expected 0x{expected_cs:02X}, got 0x{raw[-1]:02X})"
        )
    return dst, src, bytes(raw[4 : 4 + plen])
