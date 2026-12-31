"""Silicon-accurate Nissan RE5R05A Bosch MPC555 (``31000-JK04C``) TCM K-Line simulator.

Implements KWP2000 / DDL2 K-Line services on target ``0x18`` / tester ``0xF1``:
- ``SID 0xA2 0x00`` (2B/DTC without status byte) + legacy ``SID 0x17``/``0x18`` fallback
- ``SID 0x22`` data DIDs (5B DDL2 ``04/06 01``) and 8 support bitmap banks (bare 3B)
- ``SID 0xAC 0x81..0x83`` + ``SID 0x21 0x81..0x83 04 01`` dynamic monitor list
- ``SID 0x2C 0xF0`` + ``SID 0x21 0xF0`` Bosch dynamic memory slice polling
- ``SID 0x21`` support bitmaps (5 banks) and NVM/variant blob LIDs (``0x30..0x38``)
- ``SID 0x1A`` Nissan (``0x80/0x81/0x84``, no echo) & Bosch (``0x89..0x9D``, with echo)
- ``SID 0x12 0x01 0x04 0x01`` freeze-frame readout over ``0xAC`` monitor entries
- ``SID 0x23`` 3-byte MPC555 Flash + SRAM reads, ``SID 0x14`` Level 2/11/12 tracking,
  and ``SID 0x3E`` TesterPresent keepalive.
"""

from __future__ import annotations

import struct
from typing import Any

from .virtual_hitachi_tcm_bl import (
    AN50_SRAM_PCB_TEMP_C_P40,
    AN50_SRAM_PCB_TEMP_MV,
    TCM_KLINE_INIT_BAUDRATE,
    an50_raw_to_celsius,
    celsius_to_an50_raw,
    dispatch_tcm_bootloader_pdu,
    handle_tcm_bl_sid1a,
    handle_tcm_sid10,
    handle_tcm_sid11,
    power_cycle_tcm,
    sync_tcm_an50_sram,
)
from .vq_rom_fixture import MPC555_ROM_SIZE, build_tcm_mpc555_synthetic_rom

TCM_FLASH_START = 0x000000
TCM_FLASH_END = 0x06FFFF
TCM_SRAM_START = 0x3F9800
TCM_SRAM_END = 0x3FFFFF

TCM_DID_SUPPORT_BITMAPS: tuple[int, ...] = (
    0x1100,
    0x1120,
    0x1200,
    0x1220,
    0x1300,
    0x1320,
    0x1400,
    0x1500,
)
TCM_LID_SUPPORT_BITMAPS: tuple[int, ...] = (0x00, 0x20, 0x40, 0x60, 0x80)
TCM_SUPPORTED_LIDS: frozenset[int] = frozenset(
    {0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38, 0x81, 0x82, 0x83}
)

_TCM_NISSAN_1A: dict[int, bytes] = {
    0x80: b"\x5a\x01\x08",
}
_TCM_BOSCH_1A: dict[int, bytes] = {
    0x89: b"\x5a\x89BOSCH-HW1",
    0x92: b"\x5a\x92SUPP-HW-01",
    0x94: b"\x5a\x94SW-JK04C01",
    0x95: b"\x5a\x95149149C3333",
    0x9A: b"\x5a\x9a\x02",
    0x9D: b"\x5a\x9d\x20\x06\x12\x27",
}
_TCM_BLOB_LIDS: dict[int, bytes] = {
    0x30: bytes.fromhex("4A 4B 30 34 43 00"),
    0x31: bytes(range(16)),
    0x32: bytes(range(16, 32)),
    0x33: bytes(range(32, 48)),
    0x34: bytes(35),
    0x35: bytes(35),
    0x36: bytes(35),
    0x37: bytes(16),
    0x38: bytes(16),
}

_PDU_LOG_MAX = 4096


def _build_tcm_did_layout() -> dict[int, tuple[int, int, int]]:
    """Return ``did -> (ram_address, length, wire_length)`` for all 96 JK04C data DIDs."""
    layout: dict[int, tuple[int, int, int]] = {}
    for did in range(0x1101, 0x1120):
        layout[did] = (0x3FA69D + (did - 0x1101), 1, 1)
    for did in range(0x1121, 0x112F):
        layout[did] = (0x3FA6BD + (did - 0x1121), 1, 1)
    layout[0x113B] = (0x3FA6D7, 1, 1)
    layout[0x113C] = (0x3FA6D8, 1, 1)
    for did in range(0x1201, 0x1208):
        layout[did] = (0x3FA6FE + 2 * (did - 0x1201), 2, 2)
    for did in range(0x122F, 0x123B):
        layout[did] = (0x3FA75A + 2 * (did - 0x122F), 2, 2)
    for did in range(0x1301, 0x130C):
        layout[did] = (0x3FA77D + (did - 0x1301), 1, 2)
    layout[0x130D] = (0x3FA789, 1, 2)
    for did in (0x130F, 0x1310, 0x1311):
        layout[did] = (0x3FA78B + (did - 0x130F), 1, 2)
    for did in range(0x1321, 0x1325):
        layout[did] = (0x3FA79D + (did - 0x1321), 1, 2)
    for did in range(0x1401, 0x140B):
        layout[did] = (0x3FA6DD + (did - 0x1401), 1, 1)
    layout[0x1501] = (0x3FA7BD, 1, 2)
    return layout


TCM_KLINE_DID_LAYOUT: dict[int, tuple[int, int, int]] = _build_tcm_did_layout()


def build_initial_tcm_kline_sram() -> dict[int, int]:
    """Seed safe KOEO / P-N / closed-throttle / brake-released JK04C TCM SRAM defaults."""
    sram: dict[int, int] = {}
    defaults: dict[int, bytes] = {
        0x1101: b"\x00",  # vss_at = 0 km/h
        0x1102: b"\x00",  # vss_mtr = 0 km/h
        0x1103: b"\x00",  # output_rev = 0 RPM
        0x1104: b"\x00",  # input_speed = 0 RPM
        0x1107: b"\x00",  # engine_speed = 0 RPM (KOEO)
        0x110B: bytes((120,)),  # atf_temp_1 = 80 C
        0x110C: bytes((118,)),  # atf_temp_2 = 78 C
        0x110F: bytes((170,)),  # battery_voltage = 13.60 V
        0x111C: bytes((64,)),  # gear_ratio = 1.000
        0x1124: bytes((200,)),  # target_gear_ratio = 1.000 (0.005/LSB)
        0x1125: bytes((0,)),  # engine_torque = 0 Nm
        0x1129: bytes((0,)),  # target_pres_tcc = 0 kPa
        0x112A: bytes((35,)),  # target_pres_lp = 350 kPa
        0x113C: b"\x00",  # vehicle_speed = 0 km/h
        0x1304: b"\x00",  # BRAKE_SW=0, DS=0
        0x1305: b"\x01",  # silicon b0=CLSD_THL_POS=1
        0x1306: b"\x40",  # CLSD_THL_POS=1 (b6), W/O_THL_POS=0 (b7)
        0x130A: b"\x84",  # selector = P/N (0x84)
        0x130B: b"\x04",  # gear = 4
        0x130D: b"\x04",  # next_gear = 4
    }
    for did, raw in defaults.items():
        ram_addr, expected_len, _wire_len = TCM_KLINE_DID_LAYOUT[did]
        assert len(raw) == expected_len
        for off, byte in enumerate(raw):
            sram[ram_addr + off] = byte
    an50_raw = celsius_to_an50_raw(35.0)
    an50_mv = round(an50_raw * 5000.0 / 1023.0)
    sram[AN50_SRAM_PCB_TEMP_MV] = (an50_mv >> 8) & 0xFF
    sram[AN50_SRAM_PCB_TEMP_MV + 1] = an50_mv & 0xFF
    sram[AN50_SRAM_PCB_TEMP_C_P40] = max(0, min(255, round(an50_raw_to_celsius(an50_raw)) + 40))
    return sram


def _kline_nrc(st: Any, sid: int, nrc: int) -> bytes:
    st.stats["nrc_emitted"] += 1
    return bytes((0x7F, sid & 0xFF, nrc & 0xFF))


def _encode_support_bitmap(base: int, supported: frozenset[int] | set[int]) -> bytes:
    word = 0
    for offset in range(1, 32):
        if (base + offset) in supported:
            word |= 1 << (32 - offset)
    if any(item > base + 31 for item in supported):
        word |= 1
    return struct.pack(">I", word)


def _read_tcm_did_wire_bytes(st: Any, did: int) -> bytes | None:
    spec = TCM_KLINE_DID_LAYOUT.get(did)
    if spec is None:
        return None
    ram_addr, length, wire_length = spec
    raw = bytes(st.tcm_kline_sram.get(ram_addr + i, 0) & 0xFF for i in range(length))
    if wire_length == 2 and length == 1:
        mask = 0x3F if did == 0x1501 else 0xFF
        return raw + bytes((mask,))
    return raw


def _read_tcm_mem(st: Any, addr: int, length: int) -> bytes | None:
    if length <= 0:
        return None
    end = addr + length - 1
    if addr >= TCM_FLASH_START and end <= min(TCM_FLASH_END, len(st.tcm_rom) - 1):
        return bytes(st.tcm_rom[addr : addr + length])
    if addr >= TCM_SRAM_START and end <= TCM_SRAM_END:
        return bytes(st.tcm_kline_sram.get(addr + i, 0) & 0xFF for i in range(length))
    return None


def _handle_tcm_sid1a(st: Any, pdu: bytes) -> bytes:
    if len(pdu) != 2:
        return _kline_nrc(st, 0x1A, 0x13)
    sub = pdu[1]
    if sub == 0x81:
        hw_id = str(getattr(st, "tcm_kline_hw_id", "JK04C"))
        return b"\x5a\x00" + hw_id.encode("ascii")
    if sub == 0x84:
        cal_id = str(getattr(st, "tcm_kline_cal_id", "RX2339"))
        return b"\x5a" + cal_id.encode("ascii")
    if sub in _TCM_NISSAN_1A:
        return _TCM_NISSAN_1A[sub]
    if sub in _TCM_BOSCH_1A:
        return _TCM_BOSCH_1A[sub]
    return _kline_nrc(st, 0x1A, 0x12)


def _handle_tcm_sid23(st: Any, pdu: bytes) -> bytes:
    if len(pdu) != 5:
        return _kline_nrc(st, 0x23, 0x13)
    addr = (pdu[1] << 16) | (pdu[2] << 8) | pdu[3]
    length = pdu[4]
    data = _read_tcm_mem(st, addr, length)
    if data is not None:
        if addr < MPC555_ROM_SIZE:
            st.tcm_bl.flash_read_count += 1
        return b"\x63" + data
    return _kline_nrc(st, 0x23, 0x31)


def _handle_tcm_sid22(st: Any, pdu: bytes) -> bytes:
    if len(pdu) < 3:
        return _kline_nrc(st, 0x22, 0x13)
    did = (pdu[1] << 8) | pdu[2]
    if (pdu[2] & 0x1F) == 0:
        if len(pdu) != 3:
            return _kline_nrc(st, 0x22, 0x13)
        if did not in TCM_DID_SUPPORT_BITMAPS:
            return _kline_nrc(st, 0x22, 0x31)
        same_group = {d for d in TCM_KLINE_DID_LAYOUT if (d & 0xFF00) == (did & 0xFF00)}
        return bytes((0x62, pdu[1], pdu[2])) + _encode_support_bitmap(did, same_group)
    if len(pdu) != 5 or pdu[3] not in (0x04, 0x06):
        return _kline_nrc(st, 0x22, 0x13)
    wire = _read_tcm_did_wire_bytes(st, did)
    return bytes((0x62, pdu[1], pdu[2])) + wire if wire is not None else _kline_nrc(st, 0x22, 0x31)


def _handle_tcm_sid2c(st: Any, pdu: bytes) -> bytes:
    if not st.tcm_kline_allow_0x2c:
        return _kline_nrc(st, 0x2C, 0x11)
    if len(pdu) < 3 or pdu[1] != 0xF0:
        return _kline_nrc(st, 0x2C, 0x12)
    if pdu[2] == 0x04:
        st.tcm_kline_dynamic_2c_spans.clear()
        return b"\x6c\xf0"
    rest = pdu[2:]
    if len(rest) % 6 != 0:
        return _kline_nrc(st, 0x2C, 0x13)
    spans: list[tuple[int, int]] = []
    total = 0
    for off in range(0, len(rest), 6):
        mode, _pos, sz, a2, a1, a0 = rest[off : off + 6]
        addr = (a2 << 16) | (a1 << 8) | a0
        total += sz
        if (
            mode != 0x03
            or sz == 0
            or total > 62
            or len(spans) >= 20
            or _read_tcm_mem(st, addr, sz) is None
        ):
            return _kline_nrc(st, 0x2C, 0x31)
        spans.append((addr, sz))
    st.tcm_kline_dynamic_2c_spans = spans
    return b"\x6c\xf0"


def _handle_tcm_sidac(st: Any, pdu: bytes) -> bytes | None:
    if getattr(st, "tcm_kline_drop_0xac", False):
        return None
    if not st.tcm_kline_allow_0xac:
        return _kline_nrc(st, 0xAC, 0x11)
    if len(pdu) < 2 or pdu[1] not in (0x81, 0x82, 0x83):
        return _kline_nrc(st, 0xAC, 0x12)
    lid = pdu[1]
    parsed: list[tuple[str, int]] = []
    pos = 2
    while pos < len(pdu):
        tag = pdu[pos]
        if tag == 0x02 and pos + 3 <= len(pdu):
            parsed.append(("did", (pdu[pos + 1] << 8) | pdu[pos + 2]))
            pos += 3
        elif tag == 0x01 and pos + 2 <= len(pdu):
            parsed.append(("lid", pdu[pos + 1]))
            pos += 2
        elif tag == 0x83 and pos + 5 <= len(pdu):
            parsed.append(("addr", struct.unpack_from(">I", pdu, pos + 1)[0]))
            pos += 5
        else:
            return _kline_nrc(st, 0xAC, 0x13)
    if lid == 0x81:
        st.tcm_kline_monitor_entries = parsed
    else:
        st.tcm_kline_monitor_entries.extend(parsed)
    return bytes((0xEC, lid))


def _handle_tcm_sid21_monitor(st: Any, lid: int) -> bytes | None:
    if getattr(st, "tcm_kline_drop_0xac", False):
        return None
    if not st.tcm_kline_allow_0xac:
        return _kline_nrc(st, 0x21, 0x11)
    if not st.tcm_kline_monitor_entries:
        return _kline_nrc(st, 0x21, 0x22)
    buf = bytearray((0x61, lid))
    for kind, ident in st.tcm_kline_monitor_entries:
        if kind == "did":
            wire = _read_tcm_did_wire_bytes(st, ident)
            if wire is None:
                return _kline_nrc(st, 0x21, 0x31)
            buf.extend(wire)
        elif kind == "lid":
            buf.extend(_TCM_BLOB_LIDS.get(ident, b""))
        else:
            chunk = _read_tcm_mem(st, ident, 1)
            if chunk is None:
                return _kline_nrc(st, 0x21, 0x31)
            buf.extend(chunk)
    return bytes(buf)


def _handle_tcm_sid21_f0(st: Any, pdu: bytes) -> bytes:
    if not st.tcm_kline_allow_0x2c:
        return _kline_nrc(st, 0x21, 0x11)
    if len(pdu) != 2 or not st.tcm_kline_dynamic_2c_spans:
        return _kline_nrc(st, 0x21, 0x22)
    buf = bytearray((0x61, 0xF0))
    for addr, sz in st.tcm_kline_dynamic_2c_spans:
        chunk = _read_tcm_mem(st, addr, sz)
        if chunk is None:
            return _kline_nrc(st, 0x21, 0x31)
        buf.extend(chunk)
    return bytes(buf)


def _handle_tcm_sid21(st: Any, pdu: bytes) -> bytes | None:
    if len(pdu) < 2:
        return _kline_nrc(st, 0x21, 0x13)
    lid = pdu[1]
    if lid == 0xF0:
        return _handle_tcm_sid21_f0(st, pdu)
    if (lid & 0x1F) == 0:
        return (
            bytes((0x61, lid)) + _encode_support_bitmap(lid, TCM_SUPPORTED_LIDS)
            if len(pdu) == 2 and lid in TCM_LID_SUPPORT_BITMAPS
            else _kline_nrc(st, 0x21, 0x13)
        )
    if len(pdu) != 4 or pdu[2] not in (0x04, 0x06):
        return _kline_nrc(st, 0x21, 0x13)
    if lid in (0x81, 0x82, 0x83):
        return _handle_tcm_sid21_monitor(st, lid)
    return (
        bytes((0x61, lid)) + _TCM_BLOB_LIDS[lid]
        if lid in _TCM_BLOB_LIDS
        else _kline_nrc(st, 0x21, 0x31)
    )


def _handle_tcm_sid12(st: Any, pdu: bytes) -> bytes:
    if not st.tcm_kline_allow_0x12:
        return _kline_nrc(st, 0x12, 0x11)
    if len(pdu) != 4 or pdu[1] != 0x01 or pdu[2] not in (0x04, 0x06):
        return _kline_nrc(st, 0x12, 0x12)
    buf = bytearray((0x52, 0x01))
    for kind, ident in st.tcm_kline_monitor_entries:
        if kind == "did" and (ident & 0xFE00) == 0x1400:
            wire = _read_tcm_did_wire_bytes(st, ident)
            if wire is not None:
                buf.extend(wire)
    buf.extend(pdu[2:4])
    return bytes(buf)


def _handle_tcm_sida2(st: Any, pdu: bytes) -> bytes:
    if not st.tcm_kline_allow_0xa2:
        return _kline_nrc(st, 0xA2, 0x11)
    if pdu != b"\xa2\x00":
        return _kline_nrc(st, 0xA2, 0x12)
    buf = bytearray((0xE2, len(st.tcm_kline_dtcs) & 0xFF))
    for code, _status in st.tcm_kline_dtcs:
        buf.extend(((code >> 8) & 0xFF, code & 0xFF))
    return bytes(buf)


def _handle_tcm_sid14(st: Any, pdu: bytes) -> bytes:
    if len(pdu) not in (3, 4):
        return _kline_nrc(st, 0x14, 0x13)
    sel = st.tcm_kline_sram.get(TCM_KLINE_DID_LAYOUT[0x130A][0], 0x84)
    thl = st.tcm_kline_sram.get(TCM_KLINE_DID_LAYOUT[0x1306][0], 0x40)
    ctl = st.tcm_kline_sram.get(TCM_KLINE_DID_LAYOUT[0x1304][0], 0x00)
    wot = bool(thl & 0x80)
    clsd = bool(thl & 0x40)
    brk = bool(ctl & 0x08)
    level = (12 if brk else 11) if (sel == 0x8C and (wot or not clsd)) else 2
    st.tcm_kline_sid14_levels.append(level)
    st.tcm_kline_dtcs.clear()
    st.stats["dtc_clears"] += 1
    return b"\x54" + pdu[1:]


def _record_tcm_pdu(st: Any, pdu: bytes) -> None:
    if pdu[0] in (0x23, 0x36):
        return
    log = st.tcm_kline_pdu_log
    if len(log) >= _PDU_LOG_MAX:
        del log[: len(log) - _PDU_LOG_MAX + 1]
    log.append(pdu.hex().upper())


def _handle_tcm_legacy_dtc(st: Any, pdu: bytes) -> bytes:
    sid = pdu[0]
    if not (len(pdu) == 3 if sid == 0x17 else len(pdu) >= 4):
        return _kline_nrc(st, sid, 0x13)
    buf = bytearray((len(st.tcm_kline_dtcs) & 0xFF,))
    for code, status in st.tcm_kline_dtcs:
        buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
    return bytes((sid + 0x40,)) + bytes(buf)


def _handle_tcm_session_or_comm(st: Any, pdu: bytes) -> bytes | None:
    sid = pdu[0]
    bl = st.tcm_bl
    resp: bytes | None = None
    if sid == 0x81:
        bl.comm_active = True
        st.tcm_kline_session = 0x81
        st.tcm_kline_monitor_entries.clear()
        st.tcm_kline_dynamic_2c_spans.clear()
        resp = b"\xc1\xdf\x8f" if bl.in_bootloader else b"\xc1\xe9\x8f"
    elif sid == 0x82:
        bl.comm_active = False
        st.tcm_kline_session = 0x81
        bl.ecu_baudrate = TCM_KLINE_INIT_BAUDRATE
        st.tcm_kline_monitor_entries.clear()
        st.tcm_kline_dynamic_2c_spans.clear()
        resp = b"\xc2"
    elif sid == 0x3E:
        resp = b"\x7e" if getattr(st, "tcm_kline_allow_0x3e", True) else b""
    elif sid == 0x10:
        resp = handle_tcm_sid10(st, pdu)
    elif sid == 0x11:
        resp = handle_tcm_sid11(st, pdu)
    elif sid == 0x83:
        resp = b"\xc3" + pdu[1:]
    return resp


_TCM_SID_DISPATCH = {
    0x12: _handle_tcm_sid12,
    0x14: _handle_tcm_sid14,
    0x17: _handle_tcm_legacy_dtc,
    0x18: _handle_tcm_legacy_dtc,
    0x1A: _handle_tcm_sid1a,
    0x21: _handle_tcm_sid21,
    0x22: _handle_tcm_sid22,
    0x23: _handle_tcm_sid23,
    0x2C: _handle_tcm_sid2c,
    0xA2: _handle_tcm_sida2,
    0xAC: _handle_tcm_sidac,
}


def dispatch_tcm_kline_pdu(st: Any, pdu: bytes) -> bytes | None:
    """Dispatch one RE5R05A ``31000-JK04C`` K-Line KWP2000 / DDL2 request PDU."""
    if not pdu:
        return None
    if st.tcm_bl.host_baudrate != st.tcm_bl.ecu_baudrate:
        return None
    _record_tcm_pdu(st, pdu)
    sid = pdu[0]
    comm_resp = _handle_tcm_session_or_comm(st, pdu)
    if comm_resp is not None:
        return None if comm_resp == b"" else comm_resp
    if st.tcm_bl.in_bootloader:
        if sid == 0x1A:
            return handle_tcm_bl_sid1a(st, pdu)
        return dispatch_tcm_bootloader_pdu(st, pdu)
    handler = _TCM_SID_DISPATCH.get(sid)
    return handler(st, pdu) if handler is not None else _kline_nrc(st, sid, 0x11)


def _set_tcm_did_bytes(st: Any, did: int, raw: bytes) -> None:
    spec = TCM_KLINE_DID_LAYOUT.get(did)
    if spec is None:
        raise ValueError(f"unsupported TCM K-Line DID: 0x{did:04X}")
    ram_addr, length, _wire_len = spec
    if len(raw) != length:
        raise ValueError(f"TCM DID 0x{did:04X} expects {length} byte(s), got {len(raw)}")
    for off, byte in enumerate(raw):
        st.tcm_kline_sram[ram_addr + off] = byte


def _clamp_u8(val: float) -> int:
    return max(0, min(255, round(val)))


def _clamp_s8(val: float) -> int:
    return max(-128, min(127, round(val))) & 0xFF


def _apply_tcm_bl_patch(st: Any, msg: dict[str, Any]) -> None:
    bl = st.tcm_bl
    if msg.get("tcm_rom_hex") is not None:
        raw_rom = bytes.fromhex(str(msg["tcm_rom_hex"]))
        if len(raw_rom) != MPC555_ROM_SIZE:
            raise ValueError(f"tcm_rom_hex must be {MPC555_ROM_SIZE} bytes, got {len(raw_rom)}")
        st.tcm_rom = bytearray(raw_rom)
    if msg.get("pcb_temp_c") is not None:
        bl.an50_raw = celsius_to_an50_raw(float(msg["pcb_temp_c"]))
        sync_tcm_an50_sram(st)
    if msg.get("atf_temp_1_c") is not None:
        _set_tcm_did_bytes(st, 0x110B, bytes((_clamp_u8(float(msg["atf_temp_1_c"]) + 40.0),)))
    if msg.get("atf_temp_2_c") is not None:
        _set_tcm_did_bytes(st, 0x110C, bytes((_clamp_u8(float(msg["atf_temp_2_c"]) + 40.0),)))
    if msg.get("engine_rpm") is not None:
        _set_tcm_did_bytes(st, 0x1107, bytes((_clamp_u8(float(msg["engine_rpm"]) / 32.0),)))
    if msg.get("battery_voltage_v") is not None:
        _set_tcm_did_bytes(st, 0x110F, bytes((_clamp_u8(float(msg["battery_voltage_v"]) / 0.08),)))
    for key in ("erase_pending_polls", "sum16_pending_polls"):
        if msg.get(key) is not None:
            setattr(bl, key, max(0, int(msg[key])))
    for key in ("vpp_present", "inject_sum16_mismatch"):
        if msg.get(key) is not None:
            setattr(bl, key, bool(msg[key]))
    for key in ("abort_after_transfer_chunks", "inject_transfer_nrc"):
        if key in msg:
            raw = msg[key]
            setattr(bl, key, None if raw is None else int(raw))
    if msg.get("in_bootloader") is not None:
        bl.in_bootloader = bool(msg["in_bootloader"])
    if msg.get("power_cycle"):
        power_cycle_tcm(st)


def apply_tcm_kline_state_patch(st: Any, msg: dict[str, Any]) -> dict[str, Any]:
    """Apply control-channel updates to TCM K-Line SRAM DIDs, IDs, freeze-frame, and flags."""
    for flag in ("allow_0xa2", "allow_0xac", "allow_0x2c", "allow_0x12", "drop_0xac", "allow_0x3e"):
        if msg.get(flag) is not None:
            setattr(st, f"tcm_kline_{flag}", bool(msg[flag]))
    if msg.get("hw_id") is not None:
        st.tcm_kline_hw_id = str(msg["hw_id"])
    if msg.get("cal_id") is not None:
        st.tcm_kline_cal_id = str(msg["cal_id"])
    if msg.get("tcm_rom_variant") is not None:
        st.tcm_rom = bytearray(build_tcm_mpc555_synthetic_rom(str(msg["tcm_rom_variant"])))
    if msg.get("clear_logs"):
        st.tcm_kline_pdu_log.clear()
        st.tcm_kline_sid14_levels.clear()
        st.tcm_bl.erase_history.clear()
        st.tcm_bl.download_history.clear()
        st.tcm_bl.flash_read_count = 0
        st.tcm_bl.baud_history = [st.tcm_bl.ecu_baudrate]
    raw_dids = msg.get("dids")
    if isinstance(raw_dids, dict):
        for raw_key, raw_hex in raw_dids.items():
            did = int(raw_key, 0) if isinstance(raw_key, str) else int(raw_key)
            _set_tcm_did_bytes(st, did, bytes.fromhex(str(raw_hex)))
    raw_sram = msg.get("sram")
    if isinstance(raw_sram, dict):
        for raw_key, raw_hex in raw_sram.items():
            addr = int(raw_key, 0) if isinstance(raw_key, str) else int(raw_key)
            for off, byte in enumerate(bytes.fromhex(str(raw_hex))):
                st.tcm_kline_sram[addr + off] = byte
    _apply_tcm_bl_patch(st, msg)
    if "freeze_frame" in msg:
        ff = msg["freeze_frame"]
        if ff is None:
            for did in (*range(0x1401, 0x140B), 0x1501):
                _set_tcm_did_bytes(st, did, b"\x00")
        elif isinstance(ff, dict):
            dtc = int(ff.get("dtc_raw", 0))
            _set_tcm_did_bytes(st, 0x1401, bytes(((dtc >> 8) & 0xFF,)))
            _set_tcm_did_bytes(st, 0x1402, bytes((dtc & 0xFF,)))
            _set_tcm_did_bytes(st, 0x1403, bytes((_clamp_u8(float(ff.get("vss_kmh", 0.0))),)))
            _set_tcm_did_bytes(
                st, 0x1404, bytes((_clamp_u8(float(ff.get("input_rpm", 0.0)) / 32.0),))
            )
            _set_tcm_did_bytes(
                st, 0x1405, bytes((_clamp_u8(float(ff.get("engine_rpm", 0.0)) / 32.0),))
            )
            _set_tcm_did_bytes(
                st, 0x1406, bytes((_clamp_u8(float(ff.get("accel_eighths", 0.0)) * 255.0 / 8.0),))
            )
            _set_tcm_did_bytes(
                st, 0x1407, bytes((_clamp_u8(float(ff.get("gear_ratio", 0.0)) * 64.0),))
            )
            _set_tcm_did_bytes(
                st, 0x1408, bytes((_clamp_u8(float(ff.get("atf_temp_1_c", -40.0)) + 40.0),))
            )
            _set_tcm_did_bytes(
                st, 0x1409, bytes((_clamp_u8(float(ff.get("atf_temp_2_c", -40.0)) + 40.0),))
            )
            _set_tcm_did_bytes(
                st, 0x140A, bytes((_clamp_s8(float(ff.get("tc_slip_rpm", 0.0)) / 2.0),))
            )
            _set_tcm_did_bytes(st, 0x1501, bytes((int(ff.get("atf_pres_sw_raw", 0)) & 0x3F,)))
    return {
        "ok": True,
        "cmd": "set_tcm_kline_state",
        "hw_id": st.tcm_kline_hw_id,
        "cal_id": st.tcm_kline_cal_id,
        "allow_0xa2": st.tcm_kline_allow_0xa2,
        "allow_0xac": st.tcm_kline_allow_0xac,
        "allow_0x2c": st.tcm_kline_allow_0x2c,
        "allow_0x12": st.tcm_kline_allow_0x12,
        "drop_0xac": st.tcm_kline_drop_0xac,
        "allow_0x3e": st.tcm_kline_allow_0x3e,
        "in_bootloader": st.tcm_bl.in_bootloader,
    }


__all__ = [
    "TCM_DID_SUPPORT_BITMAPS",
    "TCM_FLASH_END",
    "TCM_FLASH_START",
    "TCM_KLINE_DID_LAYOUT",
    "TCM_LID_SUPPORT_BITMAPS",
    "TCM_SRAM_END",
    "TCM_SRAM_START",
    "TCM_SUPPORTED_LIDS",
    "apply_tcm_kline_state_patch",
    "build_initial_tcm_kline_sram",
    "dispatch_tcm_kline_pdu",
]
