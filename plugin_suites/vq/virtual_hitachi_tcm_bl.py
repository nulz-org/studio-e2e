"""Stdlib Bosch GS19 MPC555 (``BB020209``) resident K-Line KWP2000 bootloader emulator.

Pure Python stdlib module with zero imports from ``nulz``, ``nulz.vq``, or Qt.
Models Application -> Bootloader ``10 85`` handoff, SCI1 ``+/-1.9%`` baudrate
validation and 4-byte ``0x06`` custom selectors, ``SID 0x27`` Level 1/2 LFSR
SecurityAccess, ``SID 0x31``/``0x33`` flash erase and ``SUM16`` verification,
``SID 0x34``/``0x36``/``0x37`` plain and Feistel ``0xB443F44C`` downloads,
AN50 thermal ``NRC 0x22`` / watchdog cutoffs, and ``SID 0x11 0x01`` boot checks.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

from .vq_rom_fixture import (
    MPC555_BLOCKS,
    MPC555_BOOT_END,
    MPC555_COMMIT_SENTINELS,
    MPC555_ROM_SIZE,
    bosch_mpc555_sum16,
    crc16_xmodem,
)

TCM_KLINE_INIT_BAUDRATE = 10_400

_MPC555_SCI_BASE_CLOCK_HZ = 1_000_000
_MPC555_SCI_MAX_BRR = 0x1FFF
_MPC555_BAUD_TOLERANCE_NUM = 19
_MPC555_BAUD_TOLERANCE_DEN = 1_000
_MPC555_BAUD_CUSTOM_24BIT_ID = 0x06
_MPC555_FORBIDDEN_BAUDRATES: frozenset[int] = frozenset({57_600, 115_200})

_SEC27_L1_SEED_SUB = 0x09
_SEC27_L1_KEY_SUB = 0x0A
_SEC27_L1_BASE_SHIFTS = 0x23
_SEC27_L1_POLY = 0x42145091

_SEC27_L2_SEED_SUB = 0x01
_SEC27_L2_KEY_SUB = 0x02
_SEC27_L2_POLY_BITS: tuple[int, ...] = (0, 1, 2, 9)
_SEC27_L2_SHIFT_BITS: tuple[int, ...] = (0, 15, 9, 1, 11, 2, 5)
_SEC27_L2_SHIFT_BIAS = 0x1F
_SEC27_L2_POLYS: tuple[int, ...] = (
    0x14FA3579,
    0x27CD3964,
    0x1777FE32,
    0x9931AF12,
    0x75DB3A49,
    0x19294CAA,
    0xFF18CD76,
    0x0788236D,
    0x5A6F7CBB,
    0x7A992254,
    0xADFD5414,
    0x343CFBCB,
    0xC2F51639,
    0x6A6D5813,
    0x3729FF68,
    0x22A2C751,
)

_FEISTEL_GS19_KEY = 0xB443F44C
_FEISTEL_GS19_KEY_HI = (_FEISTEL_GS19_KEY >> 16) & 0xFFFF
_FEISTEL_GS19_KEY_LO = _FEISTEL_GS19_KEY & 0xFFFF

AN50_NRC22_RAW_THRESHOLD = 0x028A
AN50_WDG_RAW_THRESHOLD = 0x039F
AN50_SRAM_PCB_TEMP_C_P40 = 0x003FA174
AN50_SRAM_PCB_TEMP_MV = 0x003FA27E

_BL_SID1A_IDS: dict[int, bytes] = {
    0x8A: b"BB020209",
    0x8B: b"BOSCH GS19 MPC555 CC_OFF",
    0x8C: b"BDM_RBWERK 1270H00114 000000000000000000000000",
}


def celsius_to_an50_raw(temp_c: float) -> int:
    """Convert PCB temperature in degC to 10-bit QADC64-B AN50 code (0..1023)."""
    mv = 1375.0 + float(temp_c) * 22.5
    return max(0, min(1023, round(mv * 1023.0 / 5000.0)))


def an50_raw_to_celsius(raw_10bit: int) -> float:
    """Convert 10-bit QADC64-B AN50 code to PCB temperature in degC."""
    mv = float(int(raw_10bit)) * 5000.0 / 1023.0
    return (mv - 1375.0) * 10.0 / 225.0


def decode_tcm_baud_selector(selector: bytes) -> int:
    """Decode a 1-byte or 4-byte ``0x06 + u24be`` SID 0x10 baud selector."""
    if len(selector) == 4 and selector[0] == _MPC555_BAUD_CUSTOM_24BIT_ID:
        return (selector[1] << 16) | (selector[2] << 8) | selector[3]
    if len(selector) != 1:
        return 0
    bid = selector[0]
    fixed = {1: 9_600, 2: 19_200, 3: 38_400, 4: 57_600, 5: 115_200}
    if bid in fixed:
        return fixed[bid]
    if bid == _MPC555_BAUD_CUSTOM_24BIT_ID:
        return 0
    return (1 << (bid >> 5)) * ((bid & 0x1F) + 0x20) * 200


def is_valid_tcm_baudrate(baudrate: int) -> bool:
    """Return True if ``baudrate`` passes the MPC555 SCI1 ``+/-1.9%`` BRR check."""
    baud = int(baudrate)
    if baud <= 0 or baud > 0xFFFFFF or baud in _MPC555_FORBIDDEN_BAUDRATES:
        return False
    sc1br = ((baud >> 1) + _MPC555_SCI_BASE_CLOCK_HZ) // baud
    if sc1br < 1 or sc1br > _MPC555_SCI_MAX_BRR:
        return False
    actual = _MPC555_SCI_BASE_CLOCK_HZ // sc1br
    return abs(actual - baud) * _MPC555_BAUD_TOLERANCE_DEN <= baud * _MPC555_BAUD_TOLERANCE_NUM


def _galois_lfsr32(seed_u32: int, shifts: int, poly: int) -> int:
    val = seed_u32 & 0xFFFFFFFF
    poly32 = poly & 0xFFFFFFFF
    for _ in range(shifts):
        shifted = (val << 1) & 0xFFFFFFFF
        val = (shifted ^ poly32) if (val & 0x80000000) else shifted
    return val


def _extract_msb_bits(value: int, positions: tuple[int, ...]) -> int:
    out = 0
    for pos in positions:
        out = (out << 1) | ((value >> pos) & 1)
    return out


def derive_tcm_key_level1(seed: bytes, *, extra: int = 0) -> bytes:
    """Derive Bosch GS19 Bootloader Level 1 (``27 09/0A``) 4-byte key."""
    seed_u32 = struct.unpack(">I", seed)[0]
    shifts = min(0xFF, _SEC27_L1_BASE_SHIFTS + (int(extra) & 0xFF))
    return struct.pack(">I", _galois_lfsr32(seed_u32, shifts, _SEC27_L1_POLY))


def derive_tcm_key_level2(seed: bytes) -> bytes:
    """Derive Bosch GS19 Bootloader Level 2 (``27 01/02``) 4-byte key."""
    seed_u32 = struct.unpack(">I", seed)[0]
    idx = _extract_msb_bits(seed_u32, _SEC27_L2_POLY_BITS)
    shifts = (_extract_msb_bits(seed_u32, _SEC27_L2_SHIFT_BITS) + _SEC27_L2_SHIFT_BIAS) & 0xFF
    return struct.pack(">I", _galois_lfsr32(seed_u32, shifts, _SEC27_L2_POLYS[idx]))


def _rol16(val: int, bits: int) -> int:
    v = val & 0xFFFF
    return ((v << bits) | (v >> (16 - bits))) & 0xFFFF


def feistel_decrypt_tcm_bytes(data: bytes) -> bytes:
    """Decrypt 4-byte-aligned Bosch GS19 ``SID 0x34`` ``fmt=0x02/0x03`` payload bytes."""
    out = bytearray(len(data))
    for off in range(0, len(data), 4):
        word = struct.unpack_from(">I", data, off)[0]
        hi = (word >> 16) & 0xFFFF
        lo = word & 0xFFFF
        s0 = (lo + _FEISTEL_GS19_KEY_LO) & 0xFFFF
        t1 = (s0 + _rol16(s0, 1) - 1) & 0xFFFF
        u1 = (hi ^ t1 ^ _rol16(t1, 4)) & 0xFFFF
        s1 = (u1 + _FEISTEL_GS19_KEY_HI) & 0xFFFF
        t2 = (s1 + _rol16(s1, 2) - 1) & 0xFFFF
        i2 = (lo ^ t2) & 0xFFFF
        struct.pack_into(">I", out, off, (i2 << 16) | u1)
    return bytes(out)


def check_tcm_boot_valid(rom: bytes | bytearray) -> bool:
    """Evaluate CBBB/COBB/DAC commit sentinels and descriptor CRCs for Application boot."""
    if len(rom) != MPC555_ROM_SIZE:
        return False
    for spec in MPC555_COMMIT_SENTINELS:
        if any(b != spec.fill_byte for b in rom[spec.start : spec.start + spec.size]):
            return False
    for block in MPC555_BLOCKS:
        if block.protected:
            continue
        s_tag = bytes(rom[block.start_desc : block.start_desc + 8])
        e_tag = bytes(rom[block.end_desc : block.end_desc + 8])
        s_peer, s_pad = struct.unpack_from(">IH", rom, block.start_desc + 8)
        e_peer, e_pad = struct.unpack_from(">IH", rom, block.end_desc + 8)
        if (
            s_tag != e_tag
            or s_peer != block.end_desc
            or e_peer != block.start_desc
            or s_pad != 0xFFFF
            or e_pad != 0xFFFF
            or (
                block.ref_tag_addr is not None
                and s_tag != bytes(rom[block.ref_tag_addr : block.ref_tag_addr + 8])
            )
        ):
            return False
        for off in (block.start_desc, block.end_desc):
            stored = struct.unpack_from(">H", rom, off + 14)[0]
            if stored != crc16_xmodem(rom[off : off + 14]):
                return False
    return True


@dataclass
class VirtualTcmBootloaderState:
    """Mutable Bosch GS19 MPC555 K-Line bootloader and flash-session state."""

    in_bootloader: bool = False
    comm_active: bool = False
    ecu_baudrate: int = TCM_KLINE_INIT_BAUDRATE
    host_baudrate: int = TCM_KLINE_INIT_BAUDRATE
    security_mask: int = 0x01
    pending_seed_sub: int | None = None
    pending_seed: bytes = b""
    pending_extra: int = 0
    sec27_fail_count: int = 0
    sec27_locked_until_reset: bool = False
    sec27_seed_counter: int = 0x12345678
    erase_pending_polls: int = 0
    sum16_pending_polls: int = 0
    erase_polls_remaining: int = 0
    erase_pending_error_nrc: int | None = None
    sum16_polls_remaining: int = 0
    sum16_match: bool | None = None
    dl_active: bool = False
    dl_addr: int = 0
    dl_remaining: int = 0
    dl_fmt: int = 0
    dl_chunks_seen: int = 0
    vpp_present: bool = True
    an50_raw: int = field(default_factory=lambda: celsius_to_an50_raw(35.0))
    abort_after_transfer_chunks: int | None = None
    inject_transfer_nrc: int | None = None
    inject_sum16_mismatch: bool = False
    flash_read_count: int = 0
    erase_history: list[list[int]] = field(default_factory=list)
    download_history: list[list[int]] = field(default_factory=list)
    baud_history: list[int] = field(default_factory=lambda: [TCM_KLINE_INIT_BAUDRATE])

    def reset_bl_session(self) -> None:
        self.security_mask = 0x01
        self.pending_seed_sub = None
        self.pending_seed = b""
        self.pending_extra = 0
        self.sec27_fail_count = 0
        self.sec27_locked_until_reset = False
        self.erase_polls_remaining = 0
        self.erase_pending_error_nrc = None
        self.sum16_polls_remaining = 0
        self.sum16_match = None
        self.dl_active = False
        self.dl_addr = 0
        self.dl_remaining = 0
        self.dl_fmt = 0
        self.dl_chunks_seen = 0


def _bl(st: Any) -> VirtualTcmBootloaderState:
    bl = st.tcm_bl
    assert isinstance(bl, VirtualTcmBootloaderState)
    return bl


def sync_tcm_an50_sram(st: Any) -> None:
    """Write current AN50 mV (u16be) and degC+40 (u8) into TCM SRAM."""
    raw = int(_bl(st).an50_raw)
    mv = max(0, min(65535, round(raw * 5000.0 / 1023.0)))
    st.tcm_kline_sram[AN50_SRAM_PCB_TEMP_MV] = (mv >> 8) & 0xFF
    st.tcm_kline_sram[AN50_SRAM_PCB_TEMP_MV + 1] = mv & 0xFF
    temp_c = round(an50_raw_to_celsius(raw))
    st.tcm_kline_sram[AN50_SRAM_PCB_TEMP_C_P40] = max(0, min(255, temp_c + 40))


def power_cycle_tcm(st: Any) -> None:
    """Reset TCM session/baud/bootloader state and evaluate Application boot validity."""
    bl = _bl(st)
    bl.comm_active = False
    st.tcm_kline_session = 0x81
    bl.ecu_baudrate = TCM_KLINE_INIT_BAUDRATE
    st.tcm_kline_monitor_entries.clear()
    st.tcm_kline_dynamic_2c_spans.clear()
    bl.reset_bl_session()
    bl.in_bootloader = not check_tcm_boot_valid(st.tcm_rom)


def enter_tcm_bootloader_from_app(st: Any) -> None:
    """Transition TCM from Application mode into resident ``BB020209`` bootloader."""
    bl = _bl(st)
    bl.in_bootloader = True
    bl.comm_active = False
    st.tcm_kline_session = 0x81
    bl.ecu_baudrate = TCM_KLINE_INIT_BAUDRATE
    bl.security_mask = 0x01
    bl.pending_seed_sub = None
    bl.dl_active = False
    if bl.an50_raw >= AN50_WDG_RAW_THRESHOLD:
        power_cycle_tcm(st)


def _nrc(st: Any, sid: int, nrc: int) -> bytes:
    st.stats["nrc_emitted"] += 1
    return bytes((0x7F, sid & 0xFF, nrc & 0xFF))


def _parse_sid10_baud(pdu: bytes) -> tuple[int | None, int | None]:
    if len(pdu) == 2:
        return None, None
    selector = pdu[2:]
    if len(selector) not in (1, 4):
        return None, 0x12
    decoded = decode_tcm_baud_selector(selector)
    if decoded <= 0 or not is_valid_tcm_baudrate(decoded):
        return None, 0x31
    return decoded, None


def _apply_session_baud(st: Any, pdu: bytes, sess: int, new_baud: int | None) -> bytes:
    bl = _bl(st)
    st.tcm_kline_session = sess
    if new_baud is not None:
        bl.ecu_baudrate = new_baud
        bl.baud_history.append(new_baud)
    return b"\x50" + pdu[1:]


def _handle_bl_sid10(st: Any, pdu: bytes, sess: int, new_baud: int | None) -> bytes:
    if sess not in (0x81, 0x84, 0x85):
        return _nrc(st, 0x10, 0x12)
    if sess in (0x84, 0x85) and st.tcm_bl.an50_raw >= AN50_NRC22_RAW_THRESHOLD:
        return _nrc(st, 0x10, 0x22)
    return _apply_session_baud(st, pdu, sess, new_baud)


def handle_tcm_sid10(st: Any, pdu: bytes) -> bytes:
    """Handle KWP2000 ``SID 0x10`` in both Application and resident Bootloader modes."""
    if len(pdu) < 2:
        return _nrc(st, 0x10, 0x12)
    sess = pdu[1]
    new_baud, err_nrc = _parse_sid10_baud(pdu)
    if err_nrc is not None:
        return _nrc(st, 0x10, err_nrc)
    if st.tcm_bl.in_bootloader:
        return _handle_bl_sid10(st, pdu, sess, new_baud)
    if sess == 0x85:
        enter_tcm_bootloader_from_app(st)
        return b"\x50\x85"
    return _apply_session_baud(st, pdu, sess, new_baud)


def handle_tcm_sid11(st: Any, pdu: bytes) -> bytes:
    """Handle KWP2000 ``SID 0x11 0x01`` hard ECU reset."""
    if pdu != b"\x11\x01":
        return _nrc(st, 0x11, 0x12)
    power_cycle_tcm(st)
    return b"\x51"


def handle_tcm_bl_sid1a(st: Any, pdu: bytes) -> bytes:
    """Handle resident Bootloader ``SID 0x1A`` (``0x8A``/``0x8B``/``0x8C``)."""
    if len(pdu) != 2:
        return _nrc(st, 0x1A, 0x12)
    txt = _BL_SID1A_IDS.get(pdu[1])
    return bytes((0x5A, pdu[1])) + txt if txt is not None else _nrc(st, 0x1A, 0x12)


def _handle_bl_sid27_seed(st: Any, pdu: bytes) -> bytes:
    bl = _bl(st)
    sub = pdu[1]
    if len(pdu) not in (2, 3):
        return _nrc(st, 0x27, 0x12)
    req_mask = 0x02 if sub == _SEC27_L1_SEED_SUB else 0x04
    if bl.security_mask & req_mask:
        return bytes((0x67, sub, 0x00, 0x00))
    bl.pending_seed_sub = sub
    bl.pending_extra = pdu[2] if len(pdu) == 3 else 0
    bl.sec27_seed_counter = (bl.sec27_seed_counter + 0x01010101) & 0xFFFFFFFF
    if bl.sec27_seed_counter in (0, 0xFFFFFFFF):
        bl.sec27_seed_counter = 0xA55A1234
    bl.pending_seed = struct.pack(">I", bl.sec27_seed_counter)
    return bytes((0x67, sub)) + bl.pending_seed


def _handle_bl_sid27_key(st: Any, pdu: bytes) -> bytes:
    bl = _bl(st)
    sub = pdu[1]
    if bl.pending_seed_sub is None or sub != bl.pending_seed_sub + 1 or len(pdu) != 6:
        return _nrc(st, 0x27, 0x12)
    if bl.sec27_locked_until_reset or bl.sec27_fail_count >= 10:
        return _nrc(st, 0x27, 0x36)
    expected = (
        derive_tcm_key_level1(bl.pending_seed, extra=bl.pending_extra)
        if bl.pending_seed_sub == _SEC27_L1_SEED_SUB
        else derive_tcm_key_level2(bl.pending_seed)
    )
    bl.pending_seed_sub = None
    if pdu[2:6] == expected:
        bl.security_mask |= 0x02 if sub == _SEC27_L1_KEY_SUB else 0x04
        return bytes((0x67, sub, 0x34))
    bl.sec27_fail_count += 1
    if bl.sec27_fail_count >= 10:
        bl.sec27_locked_until_reset = True
        return _nrc(st, 0x27, 0x36)
    return _nrc(st, 0x27, 0x35)


def _handle_bl_sid27(st: Any, pdu: bytes) -> bytes:
    if len(pdu) < 2:
        return _nrc(st, 0x27, 0x12)
    if pdu[1] in (_SEC27_L1_SEED_SUB, _SEC27_L2_SEED_SUB):
        return _handle_bl_sid27_seed(st, pdu)
    return _handle_bl_sid27_key(st, pdu)


def _require_prog_session(st: Any, sid: int) -> bytes | None:
    return None if st.tcm_kline_session in (0x84, 0x85) else _nrc(st, sid, 0x22)


def _handle_bl_sid31_sum16(st: Any, pdu: bytes) -> bytes:
    if len(pdu) != 10:
        return _nrc(st, 0x31, 0x12)
    start = (pdu[2] << 16) | (pdu[3] << 8) | pdu[4]
    end = (pdu[5] << 16) | (pdu[6] << 8) | pdu[7]
    expected_sum = (pdu[8] << 8) | pdu[9]
    if end < start or end >= MPC555_ROM_SIZE:
        return _nrc(st, 0x31, 0x31)
    bl = _bl(st)
    actual_sum = bosch_mpc555_sum16(st.tcm_rom, start, end)
    bl.sum16_match = (actual_sum == expected_sum) and (not bl.inject_sum16_mismatch)
    bl.sum16_polls_remaining = max(0, int(bl.sum16_pending_polls))
    return b"\x71\x01"


def _handle_bl_sid31_erase(st: Any, pdu: bytes) -> bytes:
    bl = _bl(st)
    if len(pdu) != 8:
        return _nrc(st, 0x31, 0x12)
    if (bl.security_mask & 0x06) == 0:
        return _nrc(st, 0x31, 0x33)
    start = (pdu[2] << 16) | (pdu[3] << 8) | pdu[4]
    end = (pdu[5] << 16) | (pdu[6] << 8) | pdu[7]
    if start < MPC555_BOOT_END:
        return _nrc(st, 0x31, 0x33)
    if end < start or end >= MPC555_ROM_SIZE or (start & 0x7FFF) != 0 or ((end + 1) & 0x7FFF) != 0:
        return _nrc(st, 0x31, 0x12)
    bl.erase_history.append([start, end])
    if not bl.vpp_present:
        bl.erase_pending_error_nrc = 0xFD
        bl.erase_polls_remaining = 0
    else:
        st.tcm_rom[start : end + 1] = b"\xff" * (end - start + 1)
        bl.erase_pending_error_nrc = None
        bl.erase_polls_remaining = max(0, int(bl.erase_pending_polls))
    return b"\x71\x02"


def _handle_bl_sid31(st: Any, pdu: bytes) -> bytes:
    err = _require_prog_session(st, 0x31)
    if err is not None:
        return err
    if len(pdu) < 2:
        return _nrc(st, 0x31, 0x12)
    if pdu[1] == 0x01:
        return _handle_bl_sid31_sum16(st, pdu)
    if pdu[1] == 0x02:
        return _handle_bl_sid31_erase(st, pdu)
    return _nrc(st, 0x31, 0x12)


def _handle_bl_sid33_sum16(st: Any) -> bytes:
    bl = _bl(st)
    if bl.sum16_match is None:
        return _nrc(st, 0x33, 0x22)
    if bl.sum16_polls_remaining > 0:
        bl.sum16_polls_remaining -= 1
        return _nrc(st, 0x33, 0x23)
    matched = bl.sum16_match
    bl.sum16_match = None
    return b"\x73\x01" if matched else _nrc(st, 0x33, 0xFA)


def _handle_bl_sid33_erase(st: Any) -> bytes:
    bl = _bl(st)
    if (bl.security_mask & 0x06) == 0:
        return _nrc(st, 0x33, 0x33)
    if bl.erase_pending_error_nrc is not None:
        nrc = bl.erase_pending_error_nrc
        bl.erase_pending_error_nrc = None
        return _nrc(st, 0x33, nrc)
    if bl.erase_polls_remaining > 0:
        bl.erase_polls_remaining -= 1
        return _nrc(st, 0x33, 0xFB)
    return b"\x73\x02"


def _handle_bl_sid33(st: Any, pdu: bytes) -> bytes:
    err = _require_prog_session(st, 0x33)
    if err is not None:
        return err
    if len(pdu) != 2:
        return _nrc(st, 0x33, 0x12)
    if pdu[1] == 0x01:
        return _handle_bl_sid33_sum16(st)
    if pdu[1] == 0x02:
        return _handle_bl_sid33_erase(st)
    return _nrc(st, 0x33, 0x12)


def _validate_sid34_request(bl: VirtualTcmBootloaderState, pdu: bytes) -> int | None:
    if bl.dl_active:
        return 0x40
    if len(pdu) != 8:
        return 0x12
    if (bl.security_mask & 0x06) == 0:
        return 0x33
    addr = (pdu[1] << 16) | (pdu[2] << 8) | pdu[3]
    fmt = pdu[4]
    size = (pdu[5] << 16) | (pdu[6] << 8) | pdu[7]
    if addr < MPC555_BOOT_END or size == 0 or addr + size > MPC555_ROM_SIZE:
        return 0x42
    return 0x22 if fmt >= 4 else None


def _handle_bl_sid34(st: Any, pdu: bytes) -> bytes:
    err = _require_prog_session(st, 0x34)
    if err is not None:
        return err
    bl = _bl(st)
    nrc = _validate_sid34_request(bl, pdu)
    if nrc is not None:
        return _nrc(st, 0x34, nrc)
    addr = (pdu[1] << 16) | (pdu[2] << 8) | pdu[3]
    fmt = pdu[4]
    size = (pdu[5] << 16) | (pdu[6] << 8) | pdu[7]
    bl.dl_active = True
    bl.dl_addr = addr
    bl.dl_remaining = size
    bl.dl_fmt = fmt
    bl.dl_chunks_seen = 0
    bl.download_history.append([addr, size, fmt])
    return b"\x74\xff"


def _validate_sid36_state(bl: VirtualTcmBootloaderState, chunk: bytes) -> int | None:
    if (bl.security_mask & 0x06) == 0:
        return 0x33
    if not bl.dl_active:
        return 0x22
    if bl.dl_remaining == 0:
        return 0x40
    if not chunk or len(chunk) > 0xFE:
        return 0xFE
    return 0x43 if len(chunk) > bl.dl_remaining else None


def _handle_bl_sid36(st: Any, pdu: bytes) -> bytes:
    err = _require_prog_session(st, 0x36)
    if err is not None:
        return err
    bl = _bl(st)
    chunk = pdu[1:]
    state_nrc = _validate_sid36_state(bl, chunk)
    if state_nrc is not None:
        return _nrc(st, 0x36, state_nrc)
    if bl.inject_transfer_nrc is not None:
        nrc = bl.inject_transfer_nrc
        bl.inject_transfer_nrc = None
        return _nrc(st, 0x36, nrc)
    if (
        not bl.vpp_present
        or (
            bl.abort_after_transfer_chunks is not None
            and bl.dl_chunks_seen >= bl.abort_after_transfer_chunks
        )
        or (bl.dl_fmt in (0x02, 0x03) and len(chunk) % 4 != 0)
    ):
        return _nrc(st, 0x36, 0xFE)
    plain = feistel_decrypt_tcm_bytes(chunk) if bl.dl_fmt in (0x02, 0x03) else chunk
    end = bl.dl_addr + len(plain)
    st.tcm_rom[bl.dl_addr : end] = plain
    bl.dl_addr = end
    bl.dl_remaining -= len(plain)
    bl.dl_chunks_seen += 1
    return b"\x76"


def _handle_bl_sid37(st: Any, pdu: bytes) -> bytes:
    err = _require_prog_session(st, 0x37)
    if err is not None:
        return err
    bl = _bl(st)
    if len(pdu) != 1:
        return _nrc(st, 0x37, 0x12)
    if not bl.dl_active:
        return _nrc(st, 0x37, 0x22)
    if (bl.security_mask & 0x06) == 0:
        return _nrc(st, 0x37, 0x33)
    bl.dl_active = False
    return b"\x77" if bl.vpp_present else _nrc(st, 0x37, 0xFE)


_BL_SID_DISPATCH = {
    0x27: _handle_bl_sid27,
    0x31: _handle_bl_sid31,
    0x33: _handle_bl_sid33,
    0x34: _handle_bl_sid34,
    0x36: _handle_bl_sid36,
    0x37: _handle_bl_sid37,
}


def dispatch_tcm_bootloader_pdu(st: Any, pdu: bytes) -> bytes:
    """Dispatch resident Bosch GS19 bootloader SIDs (all other SIDs return NRC 0x11)."""
    handler = _BL_SID_DISPATCH.get(pdu[0])
    return handler(st, pdu) if handler is not None else _nrc(st, pdu[0], 0x11)


__all__ = [
    "AN50_NRC22_RAW_THRESHOLD",
    "AN50_SRAM_PCB_TEMP_C_P40",
    "AN50_SRAM_PCB_TEMP_MV",
    "AN50_WDG_RAW_THRESHOLD",
    "TCM_KLINE_INIT_BAUDRATE",
    "VirtualTcmBootloaderState",
    "an50_raw_to_celsius",
    "celsius_to_an50_raw",
    "check_tcm_boot_valid",
    "decode_tcm_baud_selector",
    "derive_tcm_key_level1",
    "derive_tcm_key_level2",
    "dispatch_tcm_bootloader_pdu",
    "enter_tcm_bootloader_from_app",
    "feistel_decrypt_tcm_bytes",
    "handle_tcm_bl_sid1a",
    "handle_tcm_sid10",
    "handle_tcm_sid11",
    "is_valid_tcm_baudrate",
    "power_cycle_tcm",
    "sync_tcm_an50_sram",
]
