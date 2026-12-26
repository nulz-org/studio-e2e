"""Pure-stdlib Hitachi ``10 FA`` ST M95320 EEPROM RAM-kernel and RIPEMD-160 verifier.

Implements the exact ``0xA0..0xA9`` ISO-TP SF/MF command set on ``0x7E0`` / ``0x7E8``
along with the ``0xFFFF8500..0xFFFFBD00`` RIPEMD-160 image verification contract.
"""

from __future__ import annotations

import struct
from typing import Any

from lab.virtual_ecu.isotp import IsoTpEcuLink

from .vq_rom_fixture import (
    CAL_END,
    FEISTEL_KEY_OFFSET,
    LOW_ROM_END,
    SEC27_A_OFFSET,
    SEC27_FA_SLOT_OFFSET,
    TRANSFER_BLOCK_SIZE,
    crc16_ccitt_reflected,
    derive_key_27,
    extract_ners_slot_c,
    feistel_decrypt,
    verify_crc16_f0b8,
    verify_dual_sum16,
)

RAM_KERNEL_BASE = 0xFFFF8500
RAM_KERNEL_END = 0xFFFFBD00
RAM_KERNEL_MAX_SIZE = RAM_KERNEL_END - RAM_KERNEL_BASE
RAM_KERNEL_ENTRY_VECTOR_OFFSET = 0xFC

EEP_TOTAL_SIZE = 4096
EEP_PAGE_SIZE = 32
EEP_READ_CHUNK_MAX = 5
EEP_MEM_READ_MAX = 496
EEP_MEM_MAX_END = 0x00180000

EEP_CMD_PING = 0xA0
EEP_CMD_READ_SR = 0xA1
EEP_CMD_READ_CHUNK = 0xA2
EEP_CMD_CRC16_RANGE = 0xA3
EEP_CMD_ARM_WRITE = 0xA4
EEP_CMD_STAGE_PAGE = 0xA5
EEP_CMD_COMMIT_PAGE = 0xA6
EEP_CMD_REBOOT = 0xA7
EEP_CMD_READ_MEM = 0xA8
EEP_CMD_CRC16_MEM = 0xA9

EEP_RESP_OFFSET = 0x40
EEP_RESP_NRC = 0x7F
EEP_FLAG_MEM_READ_MF = 0x04

_RMD_R1 = bytes.fromhex(
    "000102030405060708090a0b0c0d0e0f07040d010a060f030c000905020e0b08030a0e04090f0801"
    "020700060d0b050c01090b0a00080c040d03070f0e05060204000509070c020a0e0103080b060f0d"
)
_RMD_R2 = bytes.fromhex(
    "050e070009020b040d060f08010a030c060b0307000d050a0e0f080c040901020f050103070e0609"
    "0b080c020a00040d08060401030b0f00050c020d09070a0e0c0f0a040105080706020d0e0003090b"
)
_RMD_S1 = bytes.fromhex(
    "0b0e0f0c050807090b0d0e0f060709080706080d0b09070f070c0f090b070d0c0b0d06070e090d0f"
    "0e080d06050c07050b0c0e0f0e0f0908090e05060806050c090f050b06080d0c050c0d0e0b080506"
)
_RMD_S2 = bytes.fromhex(
    "0809090b0d0f0f050707080b0e0e0c06090d0f070c08090b07070c07060f0d0b09070f0b0806060e"
    "0c0d050e0d0d07050f05080b0e0e060e06090c090c050f0808050c090c050e06080d06050f0d0b0b"
)
_RMD_K1 = (0x00000000, 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xA953FD4E)
_RMD_K2 = (0x50A28BE6, 0x5C4DD124, 0x6D703EF3, 0x7A6D76E9, 0x00000000)


def _rol32(x: int, n: int) -> int:
    x &= 0xFFFFFFFF
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _rmd_f(j: int, x: int, y: int, z: int) -> int:
    if j < 16:
        return x ^ y ^ z
    if j < 32:
        return (x & y) | ((~x & 0xFFFFFFFF) & z)
    if j < 48:
        return (x | (~y & 0xFFFFFFFF)) ^ z
    if j < 64:
        return (x & z) | (y & (~z & 0xFFFFFFFF))
    return x ^ (y | (~z & 0xFFFFFFFF))


def ripemd160(data: bytes | bytearray) -> bytes:
    """Compute standard 20-byte unkeyed RIPEMD-160 digest."""
    msg = bytearray(data)
    bit_len = len(msg) * 8
    msg.append(0x80)
    while (len(msg) % 64) != 56:
        msg.append(0x00)
    msg.extend(struct.pack("<Q", bit_len))
    h0, h1, h2, h3, h4 = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0
    for off in range(0, len(msg), 64):
        x = struct.unpack_from("<16I", msg, off)
        al, bl, cl, dl, el = h0, h1, h2, h3, h4
        ar, br, cr, dr, er = h0, h1, h2, h3, h4
        for j in range(80):
            rnd = j // 16
            t = (
                _rol32(al + _rmd_f(j, bl, cl, dl) + x[_RMD_R1[j]] + _RMD_K1[rnd], _RMD_S1[j]) + el
            ) & 0xFFFFFFFF
            al, el, dl, cl, bl = el, dl, _rol32(cl, 10), bl, t
            t = (
                _rol32(ar + _rmd_f(79 - j, br, cr, dr) + x[_RMD_R2[j]] + _RMD_K2[rnd], _RMD_S2[j])
                + er
            ) & 0xFFFFFFFF
            ar, er, dr, cr, br = er, dr, _rol32(cr, 10), br, t
        h0, h1, h2, h3, h4 = (
            (h1 + cl + dr) & 0xFFFFFFFF,
            (h2 + dl + er) & 0xFFFFFFFF,
            (h3 + el + ar) & 0xFFFFFFFF,
            (h4 + al + br) & 0xFFFFFFFF,
            (h0 + bl + cr) & 0xFFFFFFFF,
        )
    return struct.pack("<5I", h0, h1, h2, h3, h4)


def build_ram_kernel_image(payload_from_base: bytes | bytearray) -> bytes:
    """Wrap a ``0xFFFF8500`` RAM-kernel body with BE length header and RIPEMD-160 trailer."""
    body = bytearray(payload_from_base)
    if len(body) < RAM_KERNEL_ENTRY_VECTOR_OFFSET + 4:
        raise ValueError(
            f"RAM-kernel body must be >= 0x{RAM_KERNEL_ENTRY_VECTOR_OFFSET + 4:X} bytes"
        )
    if len(body) + 20 > RAM_KERNEL_MAX_SIZE:
        raise ValueError("RAM-kernel image + RIPEMD-160 exceeds 14 KiB window")
    struct.pack_into(">I", body, 0, len(body))
    return bytes(body) + ripemd160(body)


def verify_ram_kernel_image(image: bytes | bytearray) -> tuple[bool, int]:
    """Verify a ``0xFFFF8500`` RAM-kernel image's length header and RIPEMD-160 trailer."""
    if len(image) < RAM_KERNEL_ENTRY_VECTOR_OFFSET + 4 + 20:
        return False, 0
    declared_len = struct.unpack_from(">I", image, 0)[0]
    if declared_len < RAM_KERNEL_ENTRY_VECTOR_OFFSET + 4 or declared_len + 20 > len(image):
        return False, 0
    expected = bytes(image[declared_len : declared_len + 20])
    entry = struct.unpack_from(">I", image, RAM_KERNEL_ENTRY_VECTOR_OFFSET)[0]
    return ripemd160(image[:declared_len]) == expected, entry


def build_initial_eeprom(size: int = EEP_TOTAL_SIZE) -> bytearray:
    """Build deterministic 4 KiB ST M95320 EEPROM contents."""
    return bytearray((i * 19 + 7) & 0xFF for i in range(size))


def compute_commit_crc16(addr: int, data: bytes | bytearray) -> int:
    """Compute reflected CRC-16-CCITT checked by ``COMMIT_PAGE`` (``0xA6``)."""
    payload = bytes(((addr >> 8) & 0xFF, addr & 0xFF, len(data) & 0xFF)) + bytes(data)
    return crc16_ccitt_reflected(payload)


class VirtualEepKernel:
    """Stateful ISO-TP SF/MF emulator for the running ST M95320 / flash RAM-kernel."""

    def __init__(self, eeprom: bytearray, flash: bytearray) -> None:
        self.eeprom = eeprom
        self.flash = flash
        self.link = IsoTpEcuLink()
        self.write_armed = False
        self.staged = [False] * EEP_PAGE_SIZE
        self.page_buf = bytearray(EEP_PAGE_SIZE)
        self.rebooted = False
        self.bp = 0
        self.advertise_mem_read_mf = True
        self.drop_next_read = 0
        self.drop_next_mem_read = 0
        self.corrupt_next_crc = False
        self.corrupt_next_mem_crc = False
        self.fail_commit_at: int | None = None
        self.commits: list[int] = []

    def reset_session(self) -> None:
        self.link.reset()
        self.write_armed = False
        self.staged = [False] * EEP_PAGE_SIZE
        self.rebooted = False

    def handle_can_frame(self, data: bytes, rx_id: int) -> list[tuple[int, bytes]]:
        """Handle one tester CAN frame on ``0x7E0`` and return reply frames on ``0x7E8``."""
        emit_now, completed = self.link.feed_can_frame(data)
        out: list[tuple[int, bytes]] = [(rx_id, frame) for frame in emit_now]
        if completed is not None:
            resp = self.dispatch_pdu(completed)
            if resp is not None:
                out.extend((rx_id, frame) for frame in self.link.start_response(resp))
        return out

    @staticmethod
    def _nrc(cmd: int, err: int) -> bytes:
        return bytes((EEP_RESP_NRC, cmd & 0xFF, err & 0xFF))

    def dispatch_pdu(self, pdu: bytes) -> bytes | None:
        """Execute one ``0xA0..0xA9`` RAM-kernel command PDU."""
        if not pdu:
            return None
        cmd = pdu[0]
        handlers = {
            EEP_CMD_PING: self._cmd_ping,
            EEP_CMD_READ_SR: self._cmd_read_sr,
            EEP_CMD_READ_CHUNK: self._cmd_read_chunk,
            EEP_CMD_CRC16_RANGE: self._cmd_crc16_range,
            EEP_CMD_ARM_WRITE: self._cmd_arm_write,
            EEP_CMD_STAGE_PAGE: self._cmd_stage_page,
            EEP_CMD_COMMIT_PAGE: self._cmd_commit_page,
            EEP_CMD_REBOOT: self._cmd_reboot,
            EEP_CMD_READ_MEM: self._cmd_read_mem,
            EEP_CMD_CRC16_MEM: self._cmd_crc16_mem,
        }
        handler = handlers.get(cmd)
        return self._nrc(cmd, 0x01) if handler is None else handler(cmd, pdu)

    def _cmd_ping(self, cmd: int, _d: bytes) -> bytes:
        flags = 0x02 | (0x01 if self.write_armed else 0x00)
        if self.advertise_mem_read_mf:
            flags |= EEP_FLAG_MEM_READ_MF
        ver = 0x11 if self.advertise_mem_read_mf else 0x10
        return bytes((cmd | EEP_RESP_OFFSET, 0, ord("E"), ord("E"), ord("P"), ver, flags))

    def _cmd_read_sr(self, cmd: int, _d: bytes) -> bytes:
        sr = (self.bp & 3) << 2
        return bytes((cmd | EEP_RESP_OFFSET, 0, sr, 0x00, 0x15, 0x84))

    def _cmd_read_chunk(self, cmd: int, d: bytes) -> bytes | None:
        if self.drop_next_read > 0:
            self.drop_next_read -= 1
            return None
        if len(d) < 4:
            return self._nrc(cmd, 0x02)
        length, addr = d[1], (d[2] << 8) | d[3]
        if not (1 <= length <= EEP_READ_CHUNK_MAX) or addr + length > len(self.eeprom):
            return self._nrc(cmd, 0x02)
        return bytes((cmd | EEP_RESP_OFFSET, length)) + bytes(self.eeprom[addr : addr + length])

    def _cmd_crc16_range(self, cmd: int, d: bytes) -> bytes:
        if len(d) < 5:
            return self._nrc(cmd, 0x02)
        addr, length = (d[1] << 8) | d[2], (d[3] << 8) | d[4]
        if length == 0 or addr + length > len(self.eeprom):
            return self._nrc(cmd, 0x02)
        crc = crc16_ccitt_reflected(self.eeprom[addr : addr + length])
        if self.corrupt_next_crc:
            self.corrupt_next_crc = False
            crc ^= 0xFFFF
        return struct.pack(">BBH", cmd | EEP_RESP_OFFSET, 0, crc)

    def _cmd_arm_write(self, cmd: int, d: bytes) -> bytes:
        if len(d) >= 2 and d[1] == 0:
            self.write_armed = False
            self.staged = [False] * EEP_PAGE_SIZE
            return bytes((cmd | EEP_RESP_OFFSET, 0, 0))
        if len(d) == 7 and d[1] == 1 and d[2:7] == b"WREN\x5a":
            self.write_armed = True
            self.staged = [False] * EEP_PAGE_SIZE
            return bytes((cmd | EEP_RESP_OFFSET, 0, 1))
        self.write_armed = False
        return self._nrc(cmd, 0x04)

    def _cmd_stage_page(self, cmd: int, d: bytes) -> bytes:
        if not self.write_armed:
            return self._nrc(cmd, 0x03)
        if len(d) < 4:
            return self._nrc(cmd, 0x02)
        off, length = d[1], d[2]
        if not (1 <= length <= 4) or len(d) < 3 + length or off + length > EEP_PAGE_SIZE:
            return self._nrc(cmd, 0x02)
        for i in range(length):
            self.page_buf[off + i] = d[3 + i]
            self.staged[off + i] = True
        return bytes((cmd | EEP_RESP_OFFSET, 0, off, length))

    def _cmd_commit_page(self, cmd: int, d: bytes) -> bytes:
        err: int | None = None
        if not self.write_armed:
            err = 0x03
        elif len(d) < 6:
            err = 0x02
        if err is not None:
            return self._nrc(cmd, err)
        length, addr, want_crc = d[1], (d[2] << 8) | d[3], (d[4] << 8) | d[5]
        if (
            not (1 <= length <= EEP_PAGE_SIZE)
            or (addr & 0x1F) + length > EEP_PAGE_SIZE
            or addr + length > len(self.eeprom)
        ):
            err = 0x02
        elif not all(self.staged[:length]):
            err = 0x05
        elif compute_commit_crc16(addr, self.page_buf[:length]) != want_crc:
            err = 0x06
        elif self.fail_commit_at == addr:
            err = 0x0C
        if err is not None:
            return self._nrc(cmd, err)
        self.eeprom[addr : addr + length] = self.page_buf[:length]
        self.staged = [False] * EEP_PAGE_SIZE
        self.commits.append(addr)
        return bytes((cmd | EEP_RESP_OFFSET, 0, d[2], d[3], length, 0))

    def _cmd_read_mem(self, cmd: int, d: bytes) -> bytes | None:
        if self.drop_next_mem_read > 0:
            self.drop_next_mem_read -= 1
            return None
        if len(d) < 6:
            return self._nrc(cmd, 0x02)
        addr = (d[1] << 16) | (d[2] << 8) | d[3]
        length = (d[4] << 8) | d[5]
        if (
            not (1 <= length <= EEP_MEM_READ_MAX)
            or addr + length > EEP_MEM_MAX_END
            or addr + length > len(self.flash)
        ):
            return self._nrc(cmd, 0x02)
        return bytes((cmd | EEP_RESP_OFFSET, 0)) + bytes(self.flash[addr : addr + length])

    def _cmd_crc16_mem(self, cmd: int, d: bytes) -> bytes:
        if len(d) < 7:
            return self._nrc(cmd, 0x02)
        addr = (d[1] << 16) | (d[2] << 8) | d[3]
        length = (d[4] << 16) | (d[5] << 8) | d[6]
        if length == 0 or addr + length > EEP_MEM_MAX_END or addr + length > len(self.flash):
            return self._nrc(cmd, 0x02)
        crc = crc16_ccitt_reflected(self.flash[addr : addr + length])
        if self.corrupt_next_mem_crc:
            self.corrupt_next_mem_crc = False
            crc ^= 0xFFFF
        return struct.pack(">BBH", cmd | EEP_RESP_OFFSET, 0, crc)

    def _cmd_reboot(self, cmd: int, d: bytes) -> bytes:
        if len(d) < 3 or d[1:3] != b"\x5a\xa5":
            return self._nrc(cmd, 0x04)
        self.write_armed = False
        self.rebooted = True
        return bytes((cmd | EEP_RESP_OFFSET, 0))


def _bl_nrc(st: Any, sid: int, nrc: int) -> bytes:
    st.stats["nrc_emitted"] += 1
    return bytes((0x7F, sid & 0xFF, nrc & 0xFF))


def handle_bl_session(core: Any, sub: int) -> bytes:
    st = core.state
    if sub == 0xFA and not st.enable_10fa:
        return _bl_nrc(st, 0x10, 0x11)
    if sub not in (0x81, 0x85, 0xC0, 0xFA, 0xFB):
        return _bl_nrc(st, 0x10, 0x12)
    if st.ecm_session in (0x85, 0xFA) and sub != st.ecm_session:
        core._power_on_reset()
    else:
        st.ecm_session = sub
        if sub in (0x85, 0xFA):
            st.sec_unlocked_ners, st.sec_unlocked_fa, st.pending_seed_sub = False, False, None
    return bytes((0x50, sub))


def handle_bl_security(st: Any, pdu: bytes) -> bytes:
    resp: bytes | None = None
    if len(pdu) == 2 and pdu[1] in (0x81, 0xFA):
        if st.ecm_session != (0x85 if pdu[1] == 0x81 else 0xFA):
            resp = _bl_nrc(st, 0x27, 0x12)
        else:
            st.pending_seed_sub = pdu[1]
            resp = bytes((0x67, pdu[1])) + bytes(st.seed_fixed)
    elif len(pdu) == 6 and pdu[1] in (0x82, 0xFB):
        sub = pdu[1]
        if st.ecm_session != (0x85 if sub == 0x82 else 0xFA):
            resp = _bl_nrc(st, 0x27, 0x12)
        elif st.pending_seed_sub != (0x81 if sub == 0x82 else 0xFA):
            resp = _bl_nrc(st, 0x27, 0x24)
        else:
            c_val = (
                extract_ners_slot_c(st.rom)
                if sub == 0x82
                else struct.unpack_from(">H", st.rom, SEC27_FA_SLOT_OFFSET)[0]
            )
            a_val = struct.unpack_from(">H", st.rom, SEC27_A_OFFSET)[0]
            if c_val != 0xFFFF and pdu[2:6] != derive_key_27(st.seed_fixed, a=a_val, c=c_val):
                resp = _bl_nrc(st, 0x27, 0x35)
            else:
                if sub == 0x82:
                    st.sec_unlocked_ners = True
                else:
                    st.sec_unlocked_fa = True
                resp = bytes((0x67, sub))
    return _bl_nrc(st, 0x27, 0x12) if resp is None else resp


def handle_bl_routine(core: Any, pdu: bytes) -> bytes:
    st = core.state
    resp: bytes | None = None
    if st.ecm_session == 0xFA and pdu[1] == 0x82:
        if pdu[2] == 0x00:
            ok, entry = verify_ram_kernel_image(st.ram_kernel)
            st.ram_kernel_status = 0x02 if ok else 0x08
            st.launched_ram_kernel_entry = entry if ok else None
            resp = b"\x71\x82\x01"
        elif pdu[2] == 0x01:
            if st.ram_kernel_status == 0x02 and st.launched_ram_kernel_entry is not None:
                core.eep_kernel.reset_session()
                core._eep_kernel_active = True
            resp = bytes((0x71, 0x82, st.ram_kernel_status or 0x08))
    elif pdu[1] == 0x81 and len(pdu) == 5 and pdu[2] in (0x81, 0x82) and pdu[3:5] == b"\xf0\x5a":
        if not st.sec_unlocked_ners:
            resp = _bl_nrc(st, 0x31, 0x33)
        else:
            st.erase_mode, st.last_write_addr, st.sum16_verified = pdu[2], None, False
            end = CAL_END if pdu[2] == 0x81 else len(st.rom)
            st.rom[LOW_ROM_END:end] = b"\xff" * (end - LOW_ROM_END)
            resp = b"\x71\x81\x01"
    elif pdu[1] == 0x81 and len(pdu) == 3 and pdu[2] == 0x01:
        st.erase_complete_mask = 0x10 if st.erase_mode == 0x81 else 0x08
        resp = b"\x71\x81\x02"
    elif pdu[1] == 0x82 and pdu[2] == 0x00:
        if st.fail_verify or st.fail_verify_once:
            st.fail_verify_once, st.sum16_status = False, 0x04
        else:
            st.sum16_status = verify_dual_sum16(st.rom).status_byte
        resp = b"\x71\x82\x01"
    elif pdu[1] == 0x82 and pdu[2] == 0x01:
        if st.sum16_status == 0x02:
            st.sum16_verified = True
        resp = bytes((0x71, 0x82, st.sum16_status or 0x08))
    return _bl_nrc(st, 0x31, 0x12) if resp is None else resp


def _apply_bl_34_flash(st: Any, sub: int, addr: int, dlen: int, payload: bytes) -> bytes | None:
    req_mask, max_end = (0x10, CAL_END) if sub == 0x81 else (0x08, len(st.rom))
    if not (st.erase_complete_mask & req_mask):
        return _bl_nrc(st, 0x34, 0x22)
    if dlen != TRANSFER_BLOCK_SIZE or addr < LOW_ROM_END or addr + dlen > max_end:
        return _bl_nrc(st, 0x34, 0x12)
    if st.last_write_addr is not None and addr == st.last_write_addr:
        return b"\x74\x02"
    ok = (
        (addr & 0xFF) in (0x00, 0x80)
        if st.last_write_addr is None
        else (addr - st.last_write_addr == TRANSFER_BLOCK_SIZE)
    )
    if not ok:
        return _bl_nrc(st, 0x34, 0x12)
    key32 = struct.unpack_from(">I", st.rom, FEISTEL_KEY_OFFSET)[0]
    st.rom[addr : addr + dlen] = feistel_decrypt(payload, key32)
    st.last_write_addr = addr
    st.stats["blocks_programmed"] += 1
    if st.drop_74_02_once:
        st.drop_74_02_once = False
        return None
    return b"\x74\x02"


def _handle_bl_34_ram_kernel(st: Any, pdu: bytes) -> bytes:
    if not st.sec_unlocked_fa:
        return _bl_nrc(st, 0x34, 0x33)
    if not verify_crc16_f0b8(pdu):
        return b"\x74\x0a"
    addr = 0xFF000000 | (pdu[2] << 16) | (pdu[3] << 8) | pdu[4]
    dlen = pdu[5]
    if len(pdu) != 6 + dlen + 2 or addr < RAM_KERNEL_BASE or addr + dlen > RAM_KERNEL_END:
        return _bl_nrc(st, 0x34, 0x12)
    st.ram_kernel[addr - RAM_KERNEL_BASE : addr - RAM_KERNEL_BASE + dlen] = pdu[6 : 6 + dlen]
    return b"\x74\x02"


def handle_bl_download(st: Any, pdu: bytes) -> bytes | None:
    sub = pdu[1]
    if st.ecm_session == 0xFA and sub == 0x80:
        return _handle_bl_34_ram_kernel(st, pdu)
    resp: bytes | None = None
    if not st.sec_unlocked_ners:
        resp = _bl_nrc(st, 0x34, 0x33)
    elif st.fail_crc_once:
        st.fail_crc_once = False
        resp = b"\x74\x0a"
    elif not verify_crc16_f0b8(pdu):
        resp = b"\x74\x0a"
    else:
        addr, dlen = (pdu[2] << 16) | (pdu[3] << 8) | pdu[4], pdu[5]
        if len(pdu) != 6 + dlen + 2:
            resp = _bl_nrc(st, 0x34, 0x12)
        elif sub == 0x83:
            if st.sum16_verified and addr == 0 and dlen == 48:
                st.history_writes.append(pdu[6 : 6 + dlen])
                resp = b"\x74\x02"
            else:
                resp = _bl_nrc(st, 0x34, 0x22)
        elif sub in (0x81, 0x82):
            return _apply_bl_34_flash(st, sub, addr, dlen, pdu[6 : 6 + dlen])
    return _bl_nrc(st, 0x34, 0x12) if resp is None else resp


def _clamp_u(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def build_ecm_did_payload(st: Any, part: bytes, active_cal: str, did: int) -> bytes | None:
    """Encode a Nissan NCS ``0x22`` DID payload from ``VirtualHitachiVqState``."""
    table: dict[int, bytes] = {
        0x1101: bytes((_clamp_u(st.coolant_c + 50.0, 0, 0xFF),)),
        0x1102: bytes((_clamp_u(st.vehicle_speed_kmh / 2.0, 0, 0xFF),)),
        0x1103: bytes((_clamp_u(st.vbat_v / 0.08, 0, 0xFF),)),
        0x1106: bytes((_clamp_u(st.iat_c + 50.0, 0, 0xFF),)),
        0x110A: bytes((_clamp_u(110.0 - st.final_timing_deg, 0, 0xFF),)),
        0x1123: bytes((_clamp_u(st.stft_b1 + 100.0, 0, 0xFF),)),
        0x1124: bytes((_clamp_u(st.stft_b2 + 100.0, 0, 0xFF),)),
        0x1125: bytes((_clamp_u(st.ltft_b1 + 100.0, 0, 0xFF),)),
        0x1126: bytes((_clamp_u(st.ltft_b2 + 100.0, 0, 0xFF),)),
        0x1164: bytes((_clamp_u((st.exhaust_cvtc_b1 + 64.0) / 0.5, 0, 0xFF),)),
        0x1165: bytes((_clamp_u((st.exhaust_cvtc_b2 + 64.0) / 0.5, 0, 0xFF),)),
        0x1166: bytes((_clamp_u((st.exhaust_cvtc_target + 64.0) / 0.5, 0, 0xFF),)),
        0x1201: struct.pack(">H", _clamp_u(st.rpm / 12.5, 0, 0xFFFF)),
        0x1209: struct.pack(">H", _clamp_u(st.maf_total_gs * 100.0, 0, 0xFFFF)),
        0x122F: struct.pack(">H", _clamp_u(st.exhaust_vtc_duty_b1 * 1024.0 / 100.0, 0, 0xFFFF)),
        0x1230: struct.pack(">H", _clamp_u(st.exhaust_vtc_duty_b2 * 1024.0 / 100.0, 0, 0xFFFF)),
        0xF181: active_cal.encode("ascii"),
        0xF187: part,
        0xF190: st.vin[:17].ljust(17, b" "),
        0xF191: b"HW-SH705X-01",
        0xF195: b"SW-VQHR-001",
    }
    return table.get(did)


def handle_ecm_23_read(st: Any, pdu: bytes) -> bytes:
    """Handle SID ``0x23`` memory reads across ROM, EEPROM mirror, and on-chip RAM."""
    if st.ecm_session != 0xFB:
        return _bl_nrc(st, 0x23, 0x22)
    addr, length = struct.unpack_from(">IH", pdu, 1)
    rom = st.rom
    eep_base = 0xFFF50000 if len(rom) >= 0x180000 else 0xFFFE0000
    ram_lo = 0xFFFE8000 if len(rom) >= 0x180000 else 0xFFFF0000
    resp: bytes | None = None
    if not (1 <= length <= 0x3F):
        resp = _bl_nrc(st, 0x23, 0x12)
    elif addr + length <= len(rom):
        resp = b"\x63" + bytes(rom[addr : addr + length])
    elif eep_base <= addr and addr + length <= eep_base + len(st.eeprom):
        rem = (
            st._eeprom_pending_polls.get(addr, st.eeprom_nrc23_polls)
            if st.eeprom_nrc23_polls > 0
            else 0
        )
        if rem > 0:
            st._eeprom_pending_polls[addr] = rem - 1
            resp = _bl_nrc(st, 0x23, 0x23)
        else:
            st._eeprom_pending_polls.pop(addr, None)
            resp = b"\x63" + bytes(st.eeprom[addr - eep_base : addr - eep_base + length])
    elif ram_lo <= addr and addr + length - 1 <= 0xFFFFBFFF:
        resp = b"\x63" + bytes(st.ram_mem.get(addr + i, 0) & 0xFF for i in range(length))
    return _bl_nrc(st, 0x23, 0x22) if resp is None else resp


def patch_flash_bytes(rom: bytearray, msg: dict[str, Any], code_start: int) -> dict[str, Any]:
    """Patch ROM bytes and optionally compensate or recalculate ``SUM16_B``."""
    addr, data = int(msg["addr"]), bytes.fromhex(str(msg["data_hex"]))
    if addr < 0 or addr + len(data) > len(rom):
        raise ValueError(f"flash patch [0x{addr:X}, 0x{addr + len(data):X}) out of bounds")
    rom[addr : addr + len(data)] = data
    comp_addr = msg.get("compensate_sum16_b_addr")
    if comp_addr is not None:
        c_addr = int(comp_addr)
        if c_addr < code_start + 2 or c_addr + 2 > len(rom) or (c_addr % 2) != 0:
            raise ValueError(f"invalid compensate_sum16_b_addr: 0x{c_addr:X}")
        st = verify_dual_sum16(rom)
        diff_u16 = (st.code_stored - st.code_calculated) & 0xFFFF
        orig_word = struct.unpack_from(">H", rom, c_addr)[0]
        struct.pack_into(">H", rom, c_addr, (orig_word + diff_u16) & 0xFFFF)
    elif msg.get("recalc_sum16_b"):
        struct.pack_into(">H", rom, code_start, verify_dual_sum16(rom).code_calculated)
    return {"ok": True, "addr": addr, "size": len(data)}


_DEFAULT_TCM_IDS: dict[int, bytes] = {
    0x80: b"31036JK00A",
    0x81: b"31036-JK00A",
    0x84: b"JK00A001",
}
_DEFAULT_TCM_NISSAN_ID = b"RE5R05A-MPC555"


def build_ecm_21_response(st: Any, lid: int, part: bytes, cal_rec: bytes) -> bytes:
    f1 = bytes(st.rom[0x6F18 : 0x6F18 + 24])
    table = {
        0x10: b"\x61\x10" + part,
        0x81: b"\x61\x81" + (b"\x00" * 19),
        0xFE: b"\x61\xfe" + cal_rec,
        0xF0: b"\x61\xf0" + cal_rec,
        0x83: b"\x61\x83" + part[1:6].ljust(24, b"\x00"),
        0xF1: b"\x61\xf1" + f1,
        0xFF: b"\x61\xff" + f1,
    }
    return table[lid] if lid in table else _bl_nrc(st, 0x21, 0x12)


def _tcm_kline_id_or_mem(st: Any, pdu: bytes) -> bytes:
    if pdu[0] == 0x1A:
        payload = _DEFAULT_TCM_IDS.get(pdu[1]) if len(pdu) == 2 else None
        return bytes((0x5A, pdu[1])) + payload if payload is not None else _bl_nrc(st, 0x1A, 0x12)
    if len(pdu) != 5:
        return _bl_nrc(st, 0x23, 0x11)
    addr, length = (pdu[1] << 16) | (pdu[2] << 8) | pdu[3], pdu[4]
    if length == 0 or addr + length > len(st.tcm_rom):
        return _bl_nrc(st, 0x23, 0x31)
    return b"\x63" + bytes(st.tcm_rom[addr : addr + length])


def dispatch_tcm_kline_pdu(st: Any, pdu: bytes) -> bytes | None:
    if not pdu:
        return None
    sid = pdu[0]
    fixed = {0x81: b"\xc1\xe9\x8f", 0x82: b"\xc2", 0x3E: b"\x7e"}
    if sid in fixed:
        st.tcm_kline_session = 0x81 if sid in (0x81, 0x82) else st.tcm_kline_session
        return fixed[sid]
    resp: bytes | None = None
    if sid == 0x10 and len(pdu) >= 2:
        st.tcm_kline_session = pdu[1]
        resp = b"\x50" + pdu[1:]
    elif sid == 0x83:
        resp = b"\xc3" + pdu[1:]
    elif sid in (0x1A, 0x23):
        resp = _tcm_kline_id_or_mem(st, pdu)
    elif sid == 0x21 and pdu == b"\x21\x83":
        resp = b"\x61\x83" + _DEFAULT_TCM_NISSAN_ID
    elif sid in (0x17, 0x18):
        if len(pdu) == 3 if sid == 0x17 else len(pdu) >= 4:
            buf = bytearray((len(st.tcm_kline_dtcs) & 0xFF,))
            for code, status in st.tcm_kline_dtcs:
                buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
            resp = bytes((sid + 0x40,)) + bytes(buf)
    elif sid == 0x14 and len(pdu) in (3, 4):
        st.tcm_kline_dtcs.clear()
        st.stats["dtc_clears"] += 1
        resp = b"\x54" + pdu[1:]
    return _bl_nrc(st, sid, 0x11) if resp is None else resp


__all__ = [
    "EEP_CMD_ARM_WRITE",
    "EEP_CMD_COMMIT_PAGE",
    "EEP_CMD_CRC16_MEM",
    "EEP_CMD_CRC16_RANGE",
    "EEP_CMD_PING",
    "EEP_CMD_READ_CHUNK",
    "EEP_CMD_READ_MEM",
    "EEP_CMD_READ_SR",
    "EEP_CMD_REBOOT",
    "EEP_CMD_STAGE_PAGE",
    "EEP_PAGE_SIZE",
    "EEP_TOTAL_SIZE",
    "RAM_KERNEL_BASE",
    "RAM_KERNEL_END",
    "RAM_KERNEL_ENTRY_VECTOR_OFFSET",
    "RAM_KERNEL_MAX_SIZE",
    "VirtualEepKernel",
    "build_initial_eeprom",
    "build_ram_kernel_image",
    "compute_commit_crc16",
    "ripemd160",
    "verify_ram_kernel_image",
]
