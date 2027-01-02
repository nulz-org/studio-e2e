"""Deterministic 64 KiB synthetic ROM images and patch header helpers for E2E tests."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

ROM_SIZE = 0x10000
CAL_REGION_START = 0x2000
CAL_REGION_END = 0x6000
CODE_REGION_START = 0x6000
CODE_REGION_END = 0x10000

CHECKSUM_ADDR = 0x2000
CHECKSUM_START = 0x2002
CHECKSUM_END = ROM_SIZE

ROM_ID_ADDR = 0x2004
ROM_ID_LEN = 12
ROM_ID_MAX_LEN = 32

ROOMY_ROM_ID = "E2E_RB_ROOMY"
TIGHT_ROM_ID = "E2E_RB_TIGHT"
SUPER_ROM_ID = "E2E_RB_SUPER"
UNSUPPORTED_ROM_ID = "E2E_RB_UNSUP"

V17_ROM_ID = "E2E_RB_V17"
V17_FALLBACK_ROM_ID = "E2E_RB_V17_FALLBACK"
V17_CALVAR_ROM_ID = "E2E_RB_V17_CALVAR"
V17_SUPER_ROM_ID = "E2E_RB_V17_SUPER"
V17_ROM_IDS: frozenset[str] = frozenset(
    {V17_ROM_ID, V17_FALLBACK_ROM_ID, V17_CALVAR_ROM_ID, V17_SUPER_ROM_ID}
)

SUPER_BOOT_MAGIC = b"BOOT_SUPER"
ROOMY_BOOT_MAGIC = b"BOOT_ROOMY"
TIGHT_BOOT_MAGIC = b"BOOT_TIGHT"
V17_BOOT_MAGIC = b"BOOT_V17__"
V17_FALLBACK_BOOT_MAGIC = b"BOOT_V17FB"
V17_CALVAR_BOOT_MAGIC = b"BOOT_V17CV"
V17_SUPER_BOOT_MAGIC = b"BOOT_V17SP"

RPM_AXIS_ADDR = 0x2100
LOAD_AXIS_ADDR = 0x2110
FUEL_TARGET_ADDR = 0x2120
REV_LIMIT_ADDR = 0x2160
BOOST_TARGET_ADDR = 0x2170

TIGHT_CAL_WIN_START = 0x4000
TIGHT_CAL_WIN_END = 0x5400
TIGHT_CAL_EXCL_START = 0x4A00
TIGHT_CAL_EXCL_END = 0x4C00
TIGHT_TAIL_WIN_START = 0xE000
TIGHT_TAIL_WIN_END = 0xEC00

ROOMY_CODE_UPPER_START = 0x8000
ROOMY_CODE_UPPER_END = 0xC000
ROOMY_CODE_TAIL_START = 0xC000
ROOMY_CODE_TAIL_END = 0xF000

# Overlay table addresses inside allocated feature flash windows.
ROOMY_MAP_SLOT_COUNT_ADDR = 0x8100
ROOMY_ALT_FUEL_ADDR = 0x8120
ROOMY_CAN_ENABLED_ADDR = 0xA000
ROOMY_CAN_BASE_ID_ADDR = 0xA002
ROOMY_LT_POOL_SIZE_ADDR = 0xC000
ROOMY_LAUNCH_RPM_ADDR = 0xD000
ROOMY_ECO_REV_CAP_ADDR = 0xD400

TIGHT_MAP_SLOT_COUNT_ADDR = 0x4100
TIGHT_CAN_ENABLED_ADDR = 0xE100
TIGHT_CAN_BASE_ID_ADDR = 0xE102

HEADER_ADDR = 0xF800
HEADER_MAGIC = b"E2RB"
HEADER_VERSION = 1
_HEADER_STRUCT = struct.Struct(">4sBBHBBHHH")
HEADER_SIZE = _HEADER_STRUCT.size

BASE_KIND_ROOMY = 1
BASE_KIND_TIGHT = 2
BASE_KIND_SUPERSEDED = 3
BASE_KIND_V17 = 4
BASE_KIND_V17_FALLBACK = 5
BASE_KIND_V17_CALVAR = 6
BASE_KIND_V17_SUPERSEDED = 7

FEAT_BIT_MAP_SWITCHING = 1 << 0
FEAT_BIT_CAN_TELEMETRY = 1 << 1
FEAT_BIT_LIVE_TUNING = 1 << 2
FEAT_BIT_LAUNCH_CONTROL = 1 << 3
FEAT_BIT_ECO_MODE = 1 << 4
FEAT_BIT_HEAVY_ATOMIC = 1 << 5
FEAT_BIT_BIG_OVERFLOW = 1 << 6

FEATURE_BITS: dict[str, int] = {
    "map_switching": FEAT_BIT_MAP_SWITCHING,
    "can_telemetry": FEAT_BIT_CAN_TELEMETRY,
    "live_tuning": FEAT_BIT_LIVE_TUNING,
    "launch_control": FEAT_BIT_LAUNCH_CONTROL,
    "eco_mode": FEAT_BIT_ECO_MODE,
    "heavy_atomic": FEAT_BIT_HEAVY_ATOMIC,
    "big_overflow_feature": FEAT_BIT_BIG_OVERFLOW,
}

FLAG_IN_CAL = 1 << 0
FLAG_SUPERSEDED = 1 << 1
FLAG_ENABLE_MSPE = 1 << 2

DEFAULT_BASE_CAN_ID = 0x6F0
DEFAULT_LT_POOL_SIZE = 1024
DEFAULT_TICK_DIVISOR = 1
DEFAULT_SCALE_GAIN_X100 = 100

_DEFAULT_FUEL_CELLS: tuple[int, ...] = (
    1470,
    1450,
    1420,
    1380,
    1440,
    1400,
    1340,
    1290,
    1380,
    1320,
    1250,
    1200,
    1300,
    1240,
    1180,
    1150,
)
_DEFAULT_BOOST_CELLS: tuple[int, ...] = (1200, 1550, 1850, 1750)


@dataclass(frozen=True)
class PatchHeader:
    """Deterministic binary metadata embedded at ``0xF800`` in built synthetic ROM images."""

    base_kind: int
    feature_mask: int
    in_cal_flag: bool
    superseded_flag: bool
    enable_mspe: bool
    tick_divisor: int
    base_can_id: int
    lt_pool_size: int
    scale_gain_x100: int

    @property
    def enabled_features(self) -> tuple[str, ...]:
        return tuple(fid for fid, bit in FEATURE_BITS.items() if (self.feature_mask & bit) != 0)


def sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def compute_sum16_be(
    data: bytes | bytearray,
    start: int = CHECKSUM_START,
    end: int = CHECKSUM_END,
) -> int:
    """Compute big-endian 16-bit word sum over half-open ``[start, end)``."""
    count = (end - start) // 2
    words = struct.unpack_from(f">{count}H", data, start)
    return int(sum(int(w) for w in words)) & 0xFFFF


def read_stored_checksum(data: bytes | bytearray) -> int:
    return int(struct.unpack_from(">H", data, CHECKSUM_ADDR)[0])


def apply_checksum(buf: bytearray) -> bytes:
    """Recalculate and store the big-endian SUM16 checksum at ``0x2000``."""
    calc = compute_sum16_be(buf, CHECKSUM_START, CHECKSUM_END)
    struct.pack_into(">H", buf, CHECKSUM_ADDR, calc)
    return bytes(buf)


def read_rom_id(image: bytes | bytearray) -> str:
    """Read the ASCII internal ROM identifier at ``0x2004`` (up to ``ROM_ID_MAX_LEN`` bytes)."""
    if len(image) < ROM_ID_ADDR + ROM_ID_LEN:
        return ""
    end_limit = min(len(image), ROM_ID_ADDR + ROM_ID_MAX_LEN)
    chars = bytearray()
    for byte in image[ROM_ID_ADDR:end_limit]:
        if 0x20 <= byte <= 0x7E:
            chars.append(byte)
        else:
            break
    return bytes(chars).decode("ascii").rstrip(" ")


def parse_patch_header(image: bytes | bytearray) -> PatchHeader | None:
    """Parse the embedded patch header at ``0xF800``, or return ``None`` if absent."""
    if len(image) < HEADER_ADDR + HEADER_SIZE:
        return None
    magic, version, base_kind, feat_mask, flags, tick_div, can_id, pool_sz, gain_x100 = (
        _HEADER_STRUCT.unpack_from(image, HEADER_ADDR)
    )
    if magic != HEADER_MAGIC or version != HEADER_VERSION:
        return None
    return PatchHeader(
        base_kind=int(base_kind),
        feature_mask=int(feat_mask),
        in_cal_flag=bool(flags & FLAG_IN_CAL),
        superseded_flag=bool(flags & FLAG_SUPERSEDED),
        enable_mspe=bool(flags & FLAG_ENABLE_MSPE),
        tick_divisor=int(tick_div),
        base_can_id=int(can_id),
        lt_pool_size=int(pool_sz),
        scale_gain_x100=int(gain_x100),
    )


def write_patch_header(buf: bytearray, header: PatchHeader) -> None:
    """Write ``header`` into ``buf`` at ``0xF800``."""
    flags = 0
    if header.in_cal_flag:
        flags |= FLAG_IN_CAL
    if header.superseded_flag:
        flags |= FLAG_SUPERSEDED
    if header.enable_mspe:
        flags |= FLAG_ENABLE_MSPE
    _HEADER_STRUCT.pack_into(
        buf,
        HEADER_ADDR,
        HEADER_MAGIC,
        HEADER_VERSION,
        header.base_kind & 0xFF,
        header.feature_mask & 0xFFFF,
        flags & 0xFF,
        header.tick_divisor & 0xFF,
        header.base_can_id & 0xFFFF,
        header.lt_pool_size & 0xFFFF,
        header.scale_gain_x100 & 0xFFFF,
    )


def is_superseded_image(image: bytes | bytearray) -> bool:
    """Return True if ``image`` is an un-upgraded superseded ROM or superseded splice."""
    if len(image) != ROM_SIZE:
        return False
    if read_rom_id(image) in {SUPER_ROM_ID, V17_SUPER_ROM_ID}:
        return True
    if bytes(image[: len(SUPER_BOOT_MAGIC)]) in {SUPER_BOOT_MAGIC, V17_SUPER_BOOT_MAGIC}:
        return True
    header = parse_patch_header(image)
    return header is not None and header.superseded_flag


def is_cal_window_occupied(image: bytes | bytearray) -> bool:
    """Return True if ``image`` contains patch code placed inside the calibration region."""
    if len(image) != ROM_SIZE:
        return False
    header = parse_patch_header(image)
    return header is not None and header.in_cal_flag


def _populate_common_tables(buf: bytearray, *, rom_id: str, rev_limit: int) -> None:
    encoded = rom_id.encode("ascii")
    if not (1 <= len(encoded) <= ROM_ID_MAX_LEN):
        raise ValueError(
            f"synthetic ROM ID must be 1..{ROM_ID_MAX_LEN} ASCII bytes, got {rom_id!r}"
        )
    buf[ROM_ID_ADDR : ROM_ID_ADDR + len(encoded)] = encoded
    struct.pack_into(">4H", buf, RPM_AXIS_ADDR, 1000, 2500, 4500, 6500)
    struct.pack_into(">4H", buf, LOAD_AXIS_ADDR, 20, 45, 70, 95)
    struct.pack_into(">16H", buf, FUEL_TARGET_ADDR, *_DEFAULT_FUEL_CELLS)
    struct.pack_into(">H", buf, REV_LIMIT_ADDR, rev_limit)
    struct.pack_into(">4H", buf, BOOST_TARGET_ADDR, *_DEFAULT_BOOST_CELLS)


def build_roomy_stock_rom() -> bytes:
    """Build deterministic 64 KiB stock ROM with roomy Flash/RAM patch windows."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    buf[0x0000:CAL_REGION_START] = b"\x11" * CAL_REGION_START
    buf[0x0000 : len(ROOMY_BOOT_MAGIC)] = ROOMY_BOOT_MAGIC
    _populate_common_tables(buf, rom_id=ROOMY_ROM_ID, rev_limit=6800)
    return apply_checksum(buf)


def build_tight_stock_rom() -> bytes:
    """Build deterministic 64 KiB stock ROM with tight fragmented Flash windows."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    buf[0x0000:CAL_REGION_START] = b"\x22" * CAL_REGION_START
    buf[0x0000 : len(TIGHT_BOOT_MAGIC)] = TIGHT_BOOT_MAGIC
    _populate_common_tables(buf, rom_id=TIGHT_ROM_ID, rev_limit=6600)
    buf[TIGHT_CAL_EXCL_START:TIGHT_CAL_EXCL_END] = b"\x33" * (
        TIGHT_CAL_EXCL_END - TIGHT_CAL_EXCL_START
    )
    return apply_checksum(buf)


def build_superseded_source_rom() -> bytes:
    """Build deterministic 64 KiB superseded source ROM with unique low-ROM bootloader."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    boot = bytearray(((idx * 37 + 0x5A) & 0xFF) for idx in range(CAL_REGION_START))
    boot[: len(SUPER_BOOT_MAGIC)] = SUPER_BOOT_MAGIC
    buf[0x0000:CAL_REGION_START] = boot
    _populate_common_tables(buf, rom_id=SUPER_ROM_ID, rev_limit=6400)
    return apply_checksum(buf)


def build_unsupported_rom() -> bytes:
    """Build deterministic 64 KiB unrecognized ROM image for fail-closed unsupported checks."""
    buf = bytearray(b"\xee" * ROM_SIZE)
    buf[ROM_ID_ADDR : ROM_ID_ADDR + ROM_ID_LEN] = UNSUPPORTED_ROM_ID.encode("ascii")
    return apply_checksum(buf)


def build_v17_stock_rom() -> bytes:
    """Build deterministic 64 KiB SDK 1.7 stock ROM with full vehicle metadata & Auto options."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    buf[0x0000:CAL_REGION_START] = b"\x41" * CAL_REGION_START
    buf[0x0000 : len(V17_BOOT_MAGIC)] = V17_BOOT_MAGIC
    _populate_common_tables(buf, rom_id=V17_ROM_ID, rev_limit=7000)
    return apply_checksum(buf)


def build_v17_fallback_rom() -> bytes:
    """Build deterministic 64 KiB SDK 1.7 stock ROM exercising base_definition.rom_id fallback."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    buf[0x0000:CAL_REGION_START] = b"\x42" * CAL_REGION_START
    buf[0x0000 : len(V17_FALLBACK_BOOT_MAGIC)] = V17_FALLBACK_BOOT_MAGIC
    _populate_common_tables(buf, rom_id=V17_FALLBACK_ROM_ID, rev_limit=6900)
    return apply_checksum(buf)


def build_v17_calvar_rom() -> bytes:
    """Build deterministic 64 KiB SDK 1.7 calibration_variant ROM for family_only fallback."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    buf[0x0000:CAL_REGION_START] = b"\x43" * CAL_REGION_START
    buf[0x0000 : len(V17_CALVAR_BOOT_MAGIC)] = V17_CALVAR_BOOT_MAGIC
    _populate_common_tables(buf, rom_id=V17_CALVAR_ROM_ID, rev_limit=6700)
    return apply_checksum(buf)


def build_v17_superseded_rom() -> bytes:
    """Build deterministic 64 KiB SDK 1.7 superseded ROM upgrading to ``E2E_RB_V17``."""
    buf = bytearray(b"\xff" * ROM_SIZE)
    boot = bytearray(((idx * 41 + 0x6B) & 0xFF) for idx in range(CAL_REGION_START))
    boot[: len(V17_SUPER_BOOT_MAGIC)] = V17_SUPER_BOOT_MAGIC
    buf[0x0000:CAL_REGION_START] = boot
    _populate_common_tables(buf, rom_id=V17_SUPER_ROM_ID, rev_limit=6500)
    return apply_checksum(buf)


def write_roomy_feature_bytes(
    buf: bytearray,
    *,
    features: frozenset[str],
    base_can_id: int,
    lt_pool_size: int,
) -> None:
    """Populate deterministic patch code and overlay table defaults in roomy flash windows."""
    if "map_switching" in features:
        buf[0x8000:0x8800] = b"\x51" * 0x800
        buf[ROOMY_MAP_SLOT_COUNT_ADDR] = 2
        struct.pack_into(">16H", buf, ROOMY_ALT_FUEL_ADDR, *(v - 30 for v in _DEFAULT_FUEL_CELLS))
    if "can_telemetry" in features:
        buf[0xA000:0xAC00] = b"\x52" * 0xC00
        buf[ROOMY_CAN_ENABLED_ADDR] = 0x01
        struct.pack_into(">H", buf, ROOMY_CAN_BASE_ID_ADDR, base_can_id & 0xFFFF)
    if "live_tuning" in features:
        buf[0xC000:0xC800] = b"\x53" * 0x800
        struct.pack_into(">H", buf, ROOMY_LT_POOL_SIZE_ADDR, lt_pool_size & 0xFFFF)
    if "launch_control" in features:
        buf[0xD000:0xD400] = b"\x54" * 0x400
        struct.pack_into(">H", buf, ROOMY_LAUNCH_RPM_ADDR, 4200)
    if "eco_mode" in features:
        buf[0xD400:0xD800] = b"\x55" * 0x400
        struct.pack_into(">H", buf, ROOMY_ECO_REV_CAP_ADDR, 4500)


def write_tight_feature_bytes(
    buf: bytearray,
    *,
    features: frozenset[str],
    base_can_id: int,
) -> None:
    """Populate deterministic patch code and overlay table defaults in tight flash windows."""
    if "map_switching" in features:
        buf[0x4000:0x4900] = b"\x61" * 0x900
        buf[TIGHT_MAP_SLOT_COUNT_ADDR] = 2
    if "can_telemetry" in features:
        buf[0xE000:0xE800] = b"\x62" * 0x800
        buf[TIGHT_CAN_ENABLED_ADDR] = 0x01
        struct.pack_into(">H", buf, TIGHT_CAN_BASE_ID_ADDR, base_can_id & 0xFFFF)


def rollback_to_stock_in_memory(image: bytes | bytearray) -> bytes:
    """Roll back a built synthetic image to exact stock bytes without external stock files."""
    if len(image) != ROM_SIZE:
        raise ValueError(f"expected {ROM_SIZE}-byte ROM image, got {len(image)}")
    rom_id = read_rom_id(image)
    buf = bytearray(image)
    if rom_id in {ROOMY_ROM_ID, V17_ROM_ID, V17_FALLBACK_ROM_ID, V17_CALVAR_ROM_ID}:
        buf[ROOMY_CODE_UPPER_START:ROOMY_CODE_UPPER_END] = b"\xff" * (
            ROOMY_CODE_UPPER_END - ROOMY_CODE_UPPER_START
        )
        buf[ROOMY_CODE_TAIL_START:ROOMY_CODE_TAIL_END] = b"\xff" * (
            ROOMY_CODE_TAIL_END - ROOMY_CODE_TAIL_START
        )
    elif rom_id == TIGHT_ROM_ID:
        buf[TIGHT_CAL_WIN_START:TIGHT_CAL_EXCL_START] = b"\xff" * (
            TIGHT_CAL_EXCL_START - TIGHT_CAL_WIN_START
        )
        buf[TIGHT_CAL_EXCL_END:TIGHT_CAL_WIN_END] = b"\xff" * (
            TIGHT_CAL_WIN_END - TIGHT_CAL_EXCL_END
        )
        buf[TIGHT_TAIL_WIN_START:TIGHT_TAIL_WIN_END] = b"\xff" * (
            TIGHT_TAIL_WIN_END - TIGHT_TAIL_WIN_START
        )
    else:
        raise ValueError(f"cannot roll back unsupported ROM ID {rom_id!r}")
    buf[HEADER_ADDR : HEADER_ADDR + HEADER_SIZE] = b"\xff" * HEADER_SIZE
    return apply_checksum(buf)


ROOMY_STOCK_SHA256 = sha256_hex(build_roomy_stock_rom())
TIGHT_STOCK_SHA256 = sha256_hex(build_tight_stock_rom())
V17_STOCK_SHA256 = sha256_hex(build_v17_stock_rom())

__all__ = [
    "BASE_KIND_ROOMY",
    "BASE_KIND_SUPERSEDED",
    "BASE_KIND_TIGHT",
    "BASE_KIND_V17",
    "BASE_KIND_V17_CALVAR",
    "BASE_KIND_V17_FALLBACK",
    "BASE_KIND_V17_SUPERSEDED",
    "CAL_REGION_END",
    "CAL_REGION_START",
    "CHECKSUM_ADDR",
    "CHECKSUM_END",
    "CHECKSUM_START",
    "CODE_REGION_END",
    "CODE_REGION_START",
    "DEFAULT_BASE_CAN_ID",
    "DEFAULT_LT_POOL_SIZE",
    "DEFAULT_SCALE_GAIN_X100",
    "DEFAULT_TICK_DIVISOR",
    "FEATURE_BITS",
    "HEADER_ADDR",
    "HEADER_SIZE",
    "ROM_ID_ADDR",
    "ROM_ID_LEN",
    "ROM_ID_MAX_LEN",
    "ROM_SIZE",
    "ROOMY_ALT_FUEL_ADDR",
    "ROOMY_CAN_BASE_ID_ADDR",
    "ROOMY_CAN_ENABLED_ADDR",
    "ROOMY_ECO_REV_CAP_ADDR",
    "ROOMY_LAUNCH_RPM_ADDR",
    "ROOMY_LT_POOL_SIZE_ADDR",
    "ROOMY_MAP_SLOT_COUNT_ADDR",
    "ROOMY_ROM_ID",
    "ROOMY_STOCK_SHA256",
    "SUPER_ROM_ID",
    "TIGHT_CAN_BASE_ID_ADDR",
    "TIGHT_CAN_ENABLED_ADDR",
    "TIGHT_MAP_SLOT_COUNT_ADDR",
    "TIGHT_ROM_ID",
    "TIGHT_STOCK_SHA256",
    "UNSUPPORTED_ROM_ID",
    "V17_CALVAR_ROM_ID",
    "V17_FALLBACK_ROM_ID",
    "V17_ROM_ID",
    "V17_ROM_IDS",
    "V17_STOCK_SHA256",
    "V17_SUPER_ROM_ID",
    "PatchHeader",
    "apply_checksum",
    "build_roomy_stock_rom",
    "build_superseded_source_rom",
    "build_tight_stock_rom",
    "build_unsupported_rom",
    "build_v17_calvar_rom",
    "build_v17_fallback_rom",
    "build_v17_stock_rom",
    "build_v17_superseded_rom",
    "compute_sum16_be",
    "is_cal_window_occupied",
    "is_superseded_image",
    "parse_patch_header",
    "read_rom_id",
    "read_stored_checksum",
    "rollback_to_stock_in_memory",
    "sha256_hex",
    "write_patch_header",
    "write_roomy_feature_bytes",
    "write_tight_feature_bytes",
]
