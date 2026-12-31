"""Pure-stdlib ``vq.ramtune_v1`` (``0x6FF`` -> ``0x6FE``) simulator core.

Matches the SH-2E Dynamic RamTune wire specification across opcodes ``0x20..0x2C``
for both ``JK08A`` (SH7058, compat ``JK78C``) and ``1ME3B`` (SH7059).
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, replace
from typing import Any

RAMTUNE_RESPONSE_OFFSET = 0x0E
RAMTUNE_CONTROL_OFFSET = 0x0F
RAMTUNE_PROTOCOL_VERSION = 1

MAX_SLOTS, MAX_SLOT_LENGTH, STAGING_SIZE = 16, 1024, 64
SCALAR_SHADOW_SIZE, REDIRECT_TABLE_SIZE, REDIRECT_META_SIZE = 64, 128, 64
MS_LIMITER_SHADOW_SIZE, SLOT_NONE, SCALAR_REVERT_ALL = 44, 0xFF, 0xFF
MAP_FLAG_COPY_FLASH, MAP_FLAG_AXIS_U8_MONO, MAP_FLAG_AXIS_U16_MONO = 0x01, 0x02, 0x04
MAP_FLAG_VALID_MASK, _AXIS_MONO_MASK = 0x07, 0x06
CAP_MSCF_PRESENT, CAP_DUAL_MAF, CAP_AXIS_MONO_CHECK = 0x0001, 0x0002, 0x0004
UNLOCK_MODE_UNLOCK, UNLOCK_MODE_LOCK_KEEP_RAM = 0, 1
STREAM_MODE_STAGING, STREAM_MODE_INACTIVE_POOL = 0, 1
COMMIT_MODE_STAGING, COMMIT_MODE_PING_PONG, COMMIT_MODE_VERIFY_ONLY = 0, 1, 2
READ_REGION_POOL, READ_REGION_SCALARS, READ_REGION_MS_LIMITERS, READ_REGION_REDIRECT_TABLE = (
    0,
    1,
    2,
    3,
)
OP_HELLO, OP_UNLOCK, OP_REVERT_ALL, OP_MAP_PREP, OP_MAP_COMMIT = 0x20, 0x21, 0x22, 0x23, 0x24
OP_UNMAP, OP_WRITE_SMALL, OP_STREAM_SET, OP_STREAM_DATA = 0x25, 0x26, 0x27, 0x28
OP_STREAM_COMMIT, OP_SCALAR_SET, OP_SCALAR_REVERT, OP_READ, OP_MAX_NAMESPACE = (
    0x29,
    0x2A,
    0x2B,
    0x2C,
    0x2F,
)
ST_OK, ST_ERR_CRC, ST_ERR_OPCODE, ST_ERR_LOCKED, ST_ERR_ARG = 0, 1, 2, 3, 4
ST_ERR_BOUNDS, ST_ERR_SLOT_STATE, ST_ERR_SEQ, ST_ERR_STREAM_CRC, ST_ERR_UNAVAILABLE = 5, 6, 7, 8, 9
LTCF_MAGIC, LTCF_INTEGRITY, _ZERO4 = b"LTCF", b"LT01", b"\x00\x00\x00\x00"


def crc16_ccitt_false_update(crc: int, data: bytes | bytearray | memoryview) -> int:
    """Incrementally update a CRC-16/CCITT-FALSE accumulator (poly ``0x1021``)."""
    value = crc & 0xFFFF
    for byte in bytes(data):
        value ^= byte << 8
        for _ in range(8):
            value = ((value << 1) ^ 0x1021) & 0xFFFF if value & 0x8000 else (value << 1) & 0xFFFF
    return value


def crc16_ccitt_false(data: bytes | bytearray | memoryview) -> int:
    """Compute CRC-16/CCITT-FALSE (poly ``0x1021``, init ``0xFFFF``)."""
    return crc16_ccitt_false_update(0xFFFF, data)


def derive_ramtune_session_key(fingerprint: int) -> int:
    """Derive the deterministic non-zero 32-bit session key from a build fingerprint."""
    digest = hashlib.sha256(
        b"VQ-LIVE-TUNING-KEY-V1:" + struct.pack(">I", fingerprint & 0xFFFFFFFF)
    ).digest()
    key = int.from_bytes(digest[:4], "big")
    return key if key != 0 else 0xA55A5AA5


def encode_ramtune_request(opcode: int, args: bytes = b"\x00\x00\x00\x00\x00") -> bytes:
    """Encode an 8-byte ``vq.ramtune_v1`` request frame."""
    body = bytes((opcode & 0xFF,)) + bytes(args).ljust(5, b"\x00")[:5]
    return body + crc16_ccitt_false(body).to_bytes(2, "big")


def encode_ramtune_response(opcode: int, status: int, data: bytes = _ZERO4) -> bytes:
    """Encode an 8-byte ``vq.ramtune_v1`` response frame."""
    body = bytes(((opcode & 0x7F) | 0x80, status & 0xFF)) + bytes(data).ljust(4, b"\x00")[:4]
    return body + crc16_ccitt_false(body).to_bytes(2, "big")


def decode_ramtune_frame(frame: bytes) -> tuple[int, bytes, bool]:
    """Decode an 8-byte ``vq.ramtune_v1`` request frame into ``(opcode, args5, crc_ok)``."""
    raw = bytes(frame)
    crc_ok = len(raw) == 8 and crc16_ccitt_false(raw[:6]) == int.from_bytes(raw[6:8], "big")
    return raw[0], raw[1:6], crc_ok


@dataclass(frozen=True)
class _ScalarSpec:
    scalar_id: int
    rom_addr: int
    shadow_off: int
    width: int
    total_bytes: int
    allowed_sub_offs: tuple[int, ...]
    reject_zero: bool = False


@dataclass(frozen=True)
class _RamTuneProfile:
    rom_family: str
    pool_base: int
    pool_size: int
    ltcf_config_addr: int
    default_fingerprint: int
    allowed_windows: tuple[tuple[int, int], ...]
    direct_scalars: tuple[_ScalarSpec, ...]
    ms_throttle_shadow_off: int
    has_curve_scalar: bool


def _make_direct_scalars(addrs: tuple[int, ...]) -> tuple[_ScalarSpec, ...]:
    defs = (
        (0, 0x00, 2, 2, (0,), True),
        (1, 0x02, 1, 1, (0,), True),
        (2, 0x04, 2, 2, (0,), True),
        (3, 0x06, 1, 1, (0,), False),
        (4, 0x07, 1, 1, (0,), False),
        (5, 0x08, 2, 2, (0,), False),
        (6, 0x0A, 2, 8, (0, 2, 4, 6), False),
    )
    return tuple(
        _ScalarSpec(sid, addr, soff, w, tot, subs, rz)
        for addr, (sid, soff, w, tot, subs, rz) in zip(addrs, defs, strict=True)
    )


_JK08A_PROFILE = _RamTuneProfile(
    "JK08A",
    0xFFFF6400,
    3008,
    0x000DBF00,
    0x374D464B,
    (
        (0x00008200, 0x00020000),
        (0x000D2400, 0x000D2480),
        (0x000D2500, 0x000D3500),
        (0x000D3F80, 0x000D4000),
        (0x000D4080, 0x000D40C0),
    ),
    _make_direct_scalars((0x9284, 0x8A27, 0x9534, 0x8C9E, 0x84F6, 0x94E8, 0x91DA)),
    0x10,
    False,
)

_ME3B_PROFILE = _RamTuneProfile(
    "1ME3B",
    0xFFFF1180,
    16384,
    0x00142300,
    0x314D4533,
    (
        (0x00008200, 0x00020000),
        (0x0013B400, 0x0013B480),
        (0x0013B500, 0x0013C520),
        (0x0013CF80, 0x0013D000),
        (0x0013D080, 0x0013D0C0),
        (0x0013E180, 0x0013E580),
    ),
    _make_direct_scalars((0x9170, 0x8965, 0x94D4, 0x8B79, 0x8493, 0x9492, 0x9096)),
    0x28,
    True,
)


def _ranges_overlap(a_off: int, a_len: int, b_off: int, b_len: int) -> bool:
    return a_off < (b_off + b_len) and b_off < (a_off + a_len)


def _check_axis_monotonic(data: bytes | bytearray, flags: int) -> bool:
    if flags & MAP_FLAG_AXIS_U8_MONO:
        return len(data) >= 2 and all(data[i] <= data[i + 1] for i in range(len(data) - 1))
    if flags & MAP_FLAG_AXIS_U16_MONO:
        if len(data) < 4 or (len(data) & 1) != 0:
            return False
        values = struct.unpack(f">{len(data) // 2}H", data)
        return all(values[i] <= values[i + 1] for i in range(len(values) - 1))
    return True


def _extract_ltcf_fingerprint(rom: bytes | bytearray, config_addr: int) -> int | None:
    if config_addr < 0 or len(rom) < config_addr + 0x18:
        return None
    if rom[config_addr : config_addr + 4] != LTCF_MAGIC:
        return None
    if rom[config_addr + 0x14 : config_addr + 0x18] != LTCF_INTEGRITY:
        return None
    (fp,) = struct.unpack_from(">I", rom, config_addr + 0x0C)
    return int(fp) if fp != 0 else None


class VirtualHitachiRamTune:
    """Stateful ``vq.ramtune_v1`` emulator attached to a ``VirtualHitachiVqCore`` ROM."""

    def __init__(
        self,
        cal_id: str,
        rom: bytearray,
        *,
        mscf_present: bool = True,
        pool_base: int | None = None,
        pool_size: int | None = None,
        ltcf_config_addr: int | None = None,
    ) -> None:
        key = cal_id.strip().upper()
        base_profile = _ME3B_PROFILE if key == "1ME3B" else _JK08A_PROFILE
        self.profile = replace(
            base_profile,
            pool_base=base_profile.pool_base if pool_base is None else int(pool_base),
            pool_size=base_profile.pool_size if pool_size is None else int(pool_size),
            ltcf_config_addr=(
                base_profile.ltcf_config_addr if ltcf_config_addr is None else int(ltcf_config_addr)
            ),
        )
        self._rom = rom
        self._direct_by_id = {spec.scalar_id: spec for spec in self.profile.direct_scalars}
        self.mscf_present = bool(mscf_present)
        self.dual_maf = True
        self.axis_mono_check = True
        self.active_map_slot = 0
        self._fingerprint_override: int | None = None
        self._session_key_override: int | None = None

        self.corrupt_next_resp_crc = False
        self.read_xor_mask = 0

        self.ms_fuel_cut_tables = tuple(
            struct.pack(">4H", 7000 + i * 100, 7100 + i * 100, 7200 + i * 100, 7300 + i * 100)
            for i in range(5)
        )
        self.ms_fuel_cut_caps = tuple(
            struct.pack(">2H", 7000 + i * 100, 7200 + i * 100) for i in range(5)
        )
        self.ms_fuel_cut_curves = tuple(
            struct.pack(">16H", *(6500 + i * 50 + j * 10 for j in range(16))) for i in range(5)
        )
        self.ms_fuel_cut_stock_tail, self.ms_throttle_stock_cluster = (
            b"\xaa\xbb\xcc\xdd",
            bytes(range(0x10, 0x10 + 28)),
        )
        self.ms_throttle_values = tuple(6800 + i * 100 for i in range(5))
        self.pool, self.scalar_shadow = bytearray(self.profile.pool_size), bytearray(64)
        self.redirect_table, self.redirect_meta = bytearray(128), bytearray(64)
        self.staging, self.ms_limiter_shadow = bytearray(64), bytearray(44)
        self.throttle_runtime_mirror = bytearray(2)
        self.locked, self.active_count, self.resp_overrun, self.ops_count = True, 0, False, 0
        self.prep_valid, self.prep_slot, self.prep_rom_addr, self.prep_flags = False, 0, 0, 0
        self.stream_active, self.stream_mode, self.stream_pool_off = False, 0, 0
        self.stream_length, self.stream_pos, self.stream_seq, self.stream_crc = 0, 0, 0, 0xFFFF
        self.reset_ram()

    def attach_rom(self, rom: bytearray) -> None:
        """Bind a new ROM bytearray (e.g., on simulator reset) and clear volatile RAM."""
        self._rom = rom
        self.reset_ram()

    @property
    def build_fingerprint(self) -> int:
        if self._fingerprint_override is not None:
            return self._fingerprint_override
        embedded = _extract_ltcf_fingerprint(self._rom, self.profile.ltcf_config_addr)
        return embedded if embedded is not None else self.profile.default_fingerprint

    @property
    def session_key(self) -> int:
        if self._session_key_override is not None:
            return self._session_key_override
        return derive_ramtune_session_key(self.build_fingerprint)

    @property
    def cap_flags(self) -> int:
        flags = 0
        if self.mscf_present:
            flags |= CAP_MSCF_PRESENT
        if self.dual_maf:
            flags |= CAP_DUAL_MAF
        if self.axis_mono_check:
            flags |= CAP_AXIS_MONO_CHECK
        return flags

    @property
    def pool_bytes_used(self) -> int:
        return sum(length for _slot, _rom_addr, _off, length, _flags in self._active_slots())

    def reset_ram(self) -> None:
        """Wipe live RAM pool, redirect table, and staging; reload shadows from Flash."""
        for buf in (
            self.pool,
            self.scalar_shadow,
            self.redirect_table,
            self.redirect_meta,
            self.staging,
        ):
            buf[:] = b"\x00" * len(buf)
        self.locked, self.active_count, self.resp_overrun = True, 0, False
        self.prep_valid, self.prep_slot, self.prep_rom_addr, self.prep_flags = False, 0, 0, 0
        self.stream_active, self.stream_mode, self.stream_pool_off = False, 0, 0
        self.stream_length, self.stream_pos, self.stream_seq, self.stream_crc = 0, 0, 0, 0xFFFF
        self._restore_all_direct_scalars()
        if self.mscf_present:
            self.limiter_commit(self.active_map_slot)

    def _restore_direct_scalar(self, scalar_id: int) -> None:
        spec = self._direct_by_id[scalar_id]
        end = spec.rom_addr + spec.total_bytes
        raw = (
            bytes(self._rom[spec.rom_addr : end])
            if end <= len(self._rom)
            else b"\x00" * (spec.total_bytes)
        )
        self.scalar_shadow[spec.shadow_off : spec.shadow_off + spec.total_bytes] = raw

    def _restore_all_direct_scalars(self) -> None:
        for sid in self._direct_by_id:
            self._restore_direct_scalar(sid)

    def limiter_commit(self, slot: int | None = None) -> int:
        raw = self.active_map_slot if slot is None else slot
        idx = raw & 0xFF
        normalized = idx if idx < 5 else 0
        throttle_bytes = struct.pack(">H", self.ms_throttle_values[normalized])
        if self.profile.has_curve_scalar:
            self.ms_limiter_shadow[0:4] = self.ms_fuel_cut_caps[normalized]
            self.ms_limiter_shadow[4:36] = self.ms_fuel_cut_curves[normalized]
            self.ms_limiter_shadow[40:42] = throttle_bytes
        else:
            self.ms_limiter_shadow[0:8] = self.ms_fuel_cut_tables[normalized]
            self.ms_limiter_shadow[8:12] = self.ms_fuel_cut_stock_tail
            self.ms_limiter_shadow[16:44] = self.ms_throttle_stock_cluster
            self.ms_limiter_shadow[24:26] = throttle_bytes
            self.throttle_runtime_mirror[0:2] = throttle_bytes
        self.active_map_slot = normalized
        return normalized

    def slot_info(self, slot: int) -> tuple[int, int, int, int, int]:
        rom_addr, ram_addr = struct.unpack_from(">II", self.redirect_table, slot * 8)
        length, flags, gen = struct.unpack_from(">HBB", self.redirect_meta, slot * 4)
        return rom_addr, ram_addr, length, flags, gen

    def _active_slots(self) -> list[tuple[int, int, int, int, int]]:
        out: list[tuple[int, int, int, int, int]] = []
        for slot in range(MAX_SLOTS):
            rom_addr, ram_addr, length, flags, _gen = self.slot_info(slot)
            if rom_addr != 0:
                out.append((slot, rom_addr, ram_addr - self.profile.pool_base, length, flags))
        return out

    def _overlaps_active_slot(self, pool_off: int, length: int) -> bool:
        return any(
            _ranges_overlap(pool_off, length, s_off, s_len)
            for _slot, _rom, s_off, s_len, _flags in self._active_slots()
        )

    def _within_allowed_window(self, rom_addr: int, length: int) -> bool:
        end = rom_addr + length
        return any(lo <= rom_addr and end <= hi for lo, hi in self.profile.allowed_windows)

    def lookup_redirect(self, rom_addr: int) -> int:
        """Return redirected RAM address for ``rom_addr``, or ``rom_addr`` if unmapped."""
        for slot in range(MAX_SLOTS):
            entry_rom, entry_ram = struct.unpack_from(">II", self.redirect_table, slot * 8)
            if entry_rom != 0 and entry_rom == rom_addr:
                return entry_ram
        return rom_addr

    def configure(self, msg: dict[str, Any]) -> None:
        """Apply control-channel overrides for ``vq.ramtune_v1`` testing."""
        if msg.get("mscf_present") is not None:
            self.mscf_present = bool(msg["mscf_present"])
            if self.mscf_present:
                self.limiter_commit(self.active_map_slot)
        if msg.get("active_map_slot") is not None:
            slot = int(msg["active_map_slot"])
            self.active_map_slot = slot if 0 <= slot < 5 else 0
            if self.mscf_present:
                self.limiter_commit(self.active_map_slot)
        if "build_fingerprint" in msg:
            fp = msg["build_fingerprint"]
            self._fingerprint_override = None if fp is None else (int(fp) & 0xFFFFFFFF)
        if "session_key" in msg:
            key = msg["session_key"]
            self._session_key_override = None if key is None else (int(key) & 0xFFFFFFFF)
        if msg.get("corrupt_next_resp_crc") is not None:
            self.corrupt_next_resp_crc = bool(msg["corrupt_next_resp_crc"])
        if msg.get("read_xor_mask") is not None:
            self.read_xor_mask = int(msg["read_xor_mask"]) & 0xFF
        if msg.get("force_unlock") is not None:
            self.locked = not bool(msg["force_unlock"])

    def handle_frame(self, frame: bytes) -> bytes:
        """Handle one 8-byte ``0x6FF`` request and return an 8-byte ``0x6FE`` response."""
        self.ops_count += 1
        if len(frame) != 8:
            return encode_ramtune_response(0x20, ST_ERR_ARG)
        opcode, args, crc_ok = decode_ramtune_frame(frame)
        if not crc_ok:
            return self._finish_response(opcode & 0x7F, ST_ERR_CRC, _ZERO4)
        if not (OP_HELLO <= opcode <= OP_READ):
            return self._finish_response(opcode & 0x7F, ST_ERR_OPCODE, _ZERO4)
        status, data = self._dispatch(opcode, args)
        return self._finish_response(opcode, status, data)

    def _finish_response(self, opcode: int, status: int, data: bytes) -> bytes:
        resp = encode_ramtune_response(opcode, status, data)
        if self.corrupt_next_resp_crc:
            self.corrupt_next_resp_crc = False
            bad = bytearray(resp)
            bad[-1] ^= 0xFF
            return bytes(bad)
        return resp

    def _dispatch(self, opcode: int, args: bytes) -> tuple[int, bytes]:
        if opcode == OP_HELLO:
            return self._handle_hello(args)
        if opcode == OP_UNLOCK:
            return self._handle_unlock(args)
        if opcode == OP_READ:
            return self._handle_read(args)
        if self.locked:
            return ST_ERR_LOCKED, _ZERO4
        handlers = {
            OP_REVERT_ALL: self._handle_revert_all,
            OP_MAP_PREP: self._handle_map_prep,
            OP_MAP_COMMIT: self._handle_map_commit,
            OP_UNMAP: self._handle_unmap,
            OP_WRITE_SMALL: self._handle_write_small,
            OP_STREAM_SET: self._handle_stream_set,
            OP_STREAM_DATA: self._handle_stream_data,
            OP_STREAM_COMMIT: self._handle_stream_commit,
            OP_SCALAR_SET: self._handle_scalar_set,
            OP_SCALAR_REVERT: self._handle_scalar_revert,
        }
        handler = handlers.get(opcode)
        return (ST_ERR_OPCODE, _ZERO4) if handler is None else handler(args)

    def _handle_hello(self, args: bytes) -> tuple[int, bytes]:
        if any(args[1:5]) or args[0] not in (0, 1, 2):
            return ST_ERR_ARG, _ZERO4
        if args[0] == 0:
            st_b = (
                (self.active_count & 0x1F)
                | (0x80 * self.locked)
                | (0x40 * self.stream_active)
                | (0x20 * self.resp_overrun)
            )
            return ST_OK, struct.pack(
                ">BHB", RAMTUNE_PROTOCOL_VERSION, self.profile.pool_size, st_b
            )
        if args[0] == 1:
            return ST_OK, struct.pack(">I", self.build_fingerprint)
        return ST_OK, struct.pack(
            ">BBH", MAX_SLOTS, len(self.profile.direct_scalars), self.cap_flags
        )

    def _handle_unlock(self, args: bytes) -> tuple[int, bytes]:
        self.prep_valid = False
        self.stream_active = False
        key, mode = struct.unpack(">IB", args)
        if mode not in (UNLOCK_MODE_UNLOCK, UNLOCK_MODE_LOCK_KEEP_RAM):
            self.locked = True
            return ST_ERR_ARG, _ZERO4
        if key != self.session_key:
            self.locked = True
            return ST_ERR_LOCKED, _ZERO4
        self.locked = mode == UNLOCK_MODE_LOCK_KEEP_RAM
        return ST_OK, _ZERO4

    def _handle_revert_all(self, args: bytes) -> tuple[int, bytes]:
        if any(args):
            return ST_ERR_ARG, _ZERO4
        self.reset_ram()
        return ST_OK, _ZERO4

    def _handle_map_prep(self, args: bytes) -> tuple[int, bytes]:
        self.stream_active = False
        self.prep_valid = False
        slot = args[0]
        rom_addr = (args[1] << 16) | (args[2] << 8) | args[3]
        flags = args[4]
        if slot >= MAX_SLOTS:
            return ST_ERR_BOUNDS, _ZERO4
        if (
            (flags & ~MAP_FLAG_VALID_MASK) != 0
            or ((flags & MAP_FLAG_AXIS_U8_MONO) and (flags & MAP_FLAG_AXIS_U16_MONO))
            or rom_addr == 0
        ):
            return ST_ERR_ARG, _ZERO4
        existing_rom, _ram, _ln, _fl, _gen = self.slot_info(slot)
        if existing_rom != 0 or any(
            a_rom == rom_addr for _s, a_rom, _o, _l, _f in self._active_slots()
        ):
            return ST_ERR_SLOT_STATE, _ZERO4
        self.prep_valid = True
        self.prep_slot = slot
        self.prep_rom_addr = rom_addr
        self.prep_flags = flags
        return ST_OK, _ZERO4

    def _handle_map_commit(self, args: bytes) -> tuple[int, bytes]:
        self.stream_active = False
        slot, pool_off, length = struct.unpack(">BHH", args)
        prep_ok, rom_addr, flags = (
            self.prep_valid and self.prep_slot == slot,
            self.prep_rom_addr,
            self.prep_flags,
        )
        self.prep_valid = False
        err: int | None = None
        if not prep_ok:
            err = ST_ERR_SLOT_STATE
        elif slot >= MAX_SLOTS:
            err = ST_ERR_BOUNDS
        if err is not None:
            return err, _ZERO4
        existing_rom, _ram, _ln, _fl, old_gen = self.slot_info(slot)
        if existing_rom != 0:
            err = ST_ERR_SLOT_STATE
        elif (
            not (1 <= length <= MAX_SLOT_LENGTH)
            or pool_off + length > self.profile.pool_size
            or not self._within_allowed_window(rom_addr, length)
            or self._overlaps_active_slot(pool_off, length)
        ):
            err = ST_ERR_BOUNDS
        elif (
            (pool_off & 3) != 0
            or ((flags & MAP_FLAG_AXIS_U8_MONO) and length < 2)
            or ((flags & MAP_FLAG_AXIS_U16_MONO) and (length < 4 or (length & 1) != 0))
            or (
                not (flags & MAP_FLAG_COPY_FLASH)
                and (flags & _AXIS_MONO_MASK)
                and not _check_axis_monotonic(self.pool[pool_off : pool_off + length], flags)
            )
        ):
            err = ST_ERR_ARG
        if err is not None:
            return err, _ZERO4
        if flags & MAP_FLAG_COPY_FLASH:
            self.pool[pool_off : pool_off + length] = self._rom[rom_addr : rom_addr + length]
        struct.pack_into(
            ">II", self.redirect_table, slot * 8, rom_addr, self.profile.pool_base + pool_off
        )
        struct.pack_into(">HBB", self.redirect_meta, slot * 4, length, flags, (old_gen + 1) & 0xFF)
        self.active_count += 1
        return ST_OK, _ZERO4

    def _handle_unmap(self, args: bytes) -> tuple[int, bytes]:
        self.stream_active = False
        slot = args[0]
        if any(args[1:5]):
            return ST_ERR_ARG, _ZERO4
        if slot >= MAX_SLOTS:
            return ST_ERR_BOUNDS, _ZERO4
        existing_rom, _ram, _ln, _fl, _gen = self.slot_info(slot)
        if existing_rom == 0:
            return ST_ERR_SLOT_STATE, _ZERO4
        self.redirect_table[slot * 8 : slot * 8 + 8] = b"\x00" * 8
        self.redirect_meta[slot * 4 : slot * 4 + 3] = b"\x00\x00\x00"
        self.active_count -= 1
        return ST_OK, _ZERO4

    def _handle_write_small(self, args: bytes) -> tuple[int, bytes]:
        self.stream_active = False
        hdr, seq, val0, val1 = struct.unpack(">HBBB", args)
        pool_off = hdr >> 1
        width = 2 if (hdr & 1) else 1
        if width == 1 and val1 != 0:
            return ST_ERR_ARG, _ZERO4
        if width == 2 and (pool_off & 1) != 0:
            return ST_ERR_ARG, _ZERO4
        if pool_off + width > self.profile.pool_size:
            return ST_ERR_BOUNDS, _ZERO4
        if any(
            (s_flags & _AXIS_MONO_MASK) and _ranges_overlap(pool_off, width, s_off, s_len)
            for _slot, _rom, s_off, s_len, s_flags in self._active_slots()
        ):
            return ST_ERR_ARG, _ZERO4
        self.pool[pool_off] = val0
        if width == 2:
            self.pool[pool_off + 1] = val1
        return ST_OK, bytes((seq, 0, 0, 0))

    def _handle_stream_set(self, args: bytes) -> tuple[int, bytes]:
        self.stream_active = False
        pool_off, length, mode = struct.unpack(">HHB", args)
        if mode == STREAM_MODE_STAGING:
            if not (1 <= length <= STAGING_SIZE) or pool_off + length > self.profile.pool_size:
                return ST_ERR_BOUNDS, _ZERO4
        elif mode == STREAM_MODE_INACTIVE_POOL:
            if not (1 <= length <= MAX_SLOT_LENGTH):
                return ST_ERR_BOUNDS, _ZERO4
            if (pool_off & 3) != 0:
                return ST_ERR_ARG, _ZERO4
            if pool_off + length > self.profile.pool_size or self._overlaps_active_slot(
                pool_off, length
            ):
                return ST_ERR_BOUNDS, _ZERO4
        else:
            return ST_ERR_ARG, _ZERO4
        self.stream_active, self.stream_mode, self.stream_pool_off = True, mode, pool_off
        self.stream_length, self.stream_pos, self.stream_seq, self.stream_crc = length, 0, 0, 0xFFFF
        return ST_OK, _ZERO4

    def _handle_stream_data(self, args: bytes) -> tuple[int, bytes]:
        if not self.stream_active:
            return ST_ERR_SLOT_STATE, _ZERO4
        seq, chunk, remaining = args[0], args[1:5], self.stream_length - self.stream_pos
        if remaining <= 0:
            return ST_ERR_BOUNDS, _ZERO4
        if seq != self.stream_seq:
            return ST_ERR_SEQ, _ZERO4
        count = min(4, remaining)
        if any(chunk[count:4]):
            return ST_ERR_ARG, _ZERO4
        buf, dst = (
            (self.staging, self.stream_pos)
            if self.stream_mode == STREAM_MODE_STAGING
            else (self.pool, self.stream_pool_off + self.stream_pos)
        )
        buf[dst : dst + count] = chunk[:count]
        self.stream_crc = crc16_ccitt_false_update(self.stream_crc, chunk[:count])
        self.stream_pos += count
        self.stream_seq = (self.stream_seq + 1) & 0xFF
        return ST_OK, bytes((seq, 0, 0, 0))

    def _commit_staging(self, slot: int) -> int:
        err: int | None = ST_ERR_ARG if self.stream_mode != STREAM_MODE_STAGING else None
        if err is None and slot == SLOT_NONE:
            if self._overlaps_active_slot(self.stream_pool_off, self.stream_length):
                err = ST_ERR_BOUNDS
        elif err is None and slot >= MAX_SLOTS:
            err = ST_ERR_BOUNDS
        elif err is None:
            s_rom, s_ram, s_len, s_flags, _gen = self.slot_info(slot)
            s_off = s_ram - self.profile.pool_base
            if s_rom == 0:
                err = ST_ERR_SLOT_STATE
            elif self.stream_pool_off < s_off or (self.stream_pool_off + self.stream_length) > (
                s_off + s_len
            ):
                err = ST_ERR_BOUNDS
            elif (s_flags & _AXIS_MONO_MASK) and (
                self.stream_pool_off != s_off
                or self.stream_length != s_len
                or not _check_axis_monotonic(self.staging[: self.stream_length], s_flags)
            ):
                err = ST_ERR_ARG
        if err is not None:
            return err
        self.pool[self.stream_pool_off : self.stream_pool_off + self.stream_length] = self.staging[
            : self.stream_length
        ]
        return ST_OK

    def _commit_ping_pong(self, slot: int) -> int:
        if self.stream_mode != STREAM_MODE_INACTIVE_POOL:
            return ST_ERR_ARG
        if slot >= MAX_SLOTS:
            return ST_ERR_BOUNDS
        s_rom, _s_ram, s_len, s_flags, old_gen = self.slot_info(slot)
        if s_rom == 0:
            return ST_ERR_SLOT_STATE
        if self.stream_length != s_len:
            return ST_ERR_ARG
        if (s_flags & _AXIS_MONO_MASK) and not _check_axis_monotonic(
            self.pool[self.stream_pool_off : self.stream_pool_off + self.stream_length], s_flags
        ):
            return ST_ERR_ARG
        new_ram = self.profile.pool_base + self.stream_pool_off
        struct.pack_into(">II", self.redirect_table, slot * 8, s_rom, new_ram)
        self.redirect_meta[slot * 4 + 3] = (old_gen + 1) & 0xFF
        return ST_OK

    def _handle_stream_commit(self, args: bytes) -> tuple[int, bytes]:
        if not self.stream_active:
            return ST_ERR_SLOT_STATE, _ZERO4
        crc16, slot, mode, pad = struct.unpack(">HBBB", args)
        self.stream_active = False
        st = ST_ERR_ARG
        if pad == 0 and self.stream_pos != self.stream_length:
            st = ST_ERR_BOUNDS
        elif pad == 0 and self.stream_crc != crc16:
            st = ST_ERR_STREAM_CRC
        elif pad == 0 and mode == COMMIT_MODE_STAGING:
            st = self._commit_staging(slot)
        elif pad == 0 and mode == COMMIT_MODE_PING_PONG:
            st = self._commit_ping_pong(slot)
        elif (
            pad == 0
            and mode == COMMIT_MODE_VERIFY_ONLY
            and self.stream_mode == STREAM_MODE_INACTIVE_POOL
            and slot == SLOT_NONE
        ):
            st = ST_OK
        return st, _ZERO4

    def _set_mscf_scalar(
        self, scalar_id: int, sub_off: int, val0: int, val1: int, width: int
    ) -> int:
        if not self.mscf_present:
            return ST_ERR_UNAVAILABLE
        if width != 2:
            return ST_ERR_ARG
        dst: int | None = None
        if self.profile.has_curve_scalar:
            if scalar_id == 7 and sub_off in (0, 2):
                dst = sub_off
            elif scalar_id == 8 and sub_off == 0:
                dst = self.profile.ms_throttle_shadow_off
            elif scalar_id == 9 and sub_off < 32 and (sub_off & 1) == 0:
                dst = 4 + sub_off
        elif scalar_id == 7 and sub_off in (0, 2, 4, 6):
            dst = sub_off
        elif scalar_id == 8 and sub_off == 8:
            dst = self.profile.ms_throttle_shadow_off + sub_off
            self.throttle_runtime_mirror[0:2] = bytes((val0, val1))
        if dst is None:
            return ST_ERR_ARG
        self.ms_limiter_shadow[dst : dst + 2] = bytes((val0, val1))
        return ST_OK

    def _handle_scalar_set(self, args: bytes) -> tuple[int, bytes]:
        scalar_id, sub_off, val0, val1, width_seq = struct.unpack(">BBBBB", args)
        width = 2 if (width_seq & 0x80) else 1
        seq = width_seq & 0x7F
        if width == 1 and val1 != 0:
            return ST_ERR_ARG, _ZERO4
        spec = self._direct_by_id.get(scalar_id)
        if spec is not None:
            value = ((val0 << 8) | val1) if width == 2 else val0
            if width != spec.width or sub_off not in spec.allowed_sub_offs:
                return ST_ERR_ARG, _ZERO4
            if spec.reject_zero and value == 0:
                return ST_ERR_ARG, _ZERO4
            dst = spec.shadow_off + sub_off
            self.scalar_shadow[dst] = val0
            if width == 2:
                self.scalar_shadow[dst + 1] = val1
            return ST_OK, bytes((seq, 0, 0, 0))
        if scalar_id in (7, 8) or (scalar_id == 9 and self.profile.has_curve_scalar):
            st = self._set_mscf_scalar(scalar_id, sub_off, val0, val1, width)
            return (st, bytes((seq, 0, 0, 0)) if st == ST_OK else _ZERO4)
        return ST_ERR_ARG, _ZERO4

    def _handle_scalar_revert(self, args: bytes) -> tuple[int, bytes]:
        scalar_id = args[0]
        if any(args[1:5]):
            return ST_ERR_ARG, _ZERO4
        if scalar_id in self._direct_by_id:
            self._restore_direct_scalar(scalar_id)
            return ST_OK, _ZERO4
        if scalar_id == SCALAR_REVERT_ALL:
            self._restore_all_direct_scalars()
            if self.mscf_present:
                self.limiter_commit(self.active_map_slot)
            return ST_OK, _ZERO4
        if scalar_id not in (7, 8) and not (scalar_id == 9 and self.profile.has_curve_scalar):
            return ST_ERR_ARG, _ZERO4
        if not self.mscf_present:
            return ST_ERR_UNAVAILABLE, _ZERO4
        slot = self.active_map_slot if 0 <= self.active_map_slot < 5 else 0
        if scalar_id == 7:
            dst, src = (
                (0, self.ms_fuel_cut_caps[slot])
                if self.profile.has_curve_scalar
                else (0, self.ms_fuel_cut_tables[slot])
            )
            self.ms_limiter_shadow[dst : dst + len(src)] = src
        elif scalar_id == 8:
            tb = struct.pack(">H", self.ms_throttle_values[slot])
            dst = 40 if self.profile.has_curve_scalar else 24
            self.ms_limiter_shadow[dst : dst + 2] = tb
            if not self.profile.has_curve_scalar:
                self.throttle_runtime_mirror[0:2] = tb
        else:
            self.ms_limiter_shadow[4:36] = self.ms_fuel_cut_curves[slot]
        return ST_OK, _ZERO4

    def _handle_read(self, args: bytes) -> tuple[int, bytes]:
        region, offset, length, _seq = struct.unpack(">BHBB", args)
        if not (1 <= length <= 4):
            return ST_ERR_ARG, _ZERO4
        regions: dict[int, bytes | bytearray] = {
            READ_REGION_POOL: self.pool,
            READ_REGION_SCALARS: self.scalar_shadow,
            READ_REGION_REDIRECT_TABLE: bytes(self.redirect_table) + bytes(self.redirect_meta),
        }
        if region == READ_REGION_MS_LIMITERS:
            if not self.mscf_present:
                return ST_ERR_UNAVAILABLE, _ZERO4
            buf: bytes | bytearray = self.ms_limiter_shadow
        elif region in regions:
            buf = regions[region]
        else:
            return ST_ERR_ARG, _ZERO4
        if offset + length > len(buf):
            return ST_ERR_BOUNDS, _ZERO4
        return ST_OK, bytes(b ^ self.read_xor_mask for b in buf[offset : offset + length]).ljust(
            4, b"\x00"
        )


__all__ = [
    "OP_HELLO",
    "OP_MAX_NAMESPACE",
    "RAMTUNE_CONTROL_OFFSET",
    "RAMTUNE_RESPONSE_OFFSET",
    "VirtualHitachiRamTune",
    "crc16_ccitt_false",
    "crc16_ccitt_false_update",
    "decode_ramtune_frame",
    "derive_ramtune_session_key",
    "encode_ramtune_request",
    "encode_ramtune_response",
]
