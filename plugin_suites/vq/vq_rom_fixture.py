"""Synthetic VQ SH7058/SH7059 and MPC555 TCM ROM builders, crypto, and checksum helpers.

Pure Python stdlib implementation with zero imports from ``nulz``, ``nulz.vq``, or Qt.
Algorithms and layout constants match the Hitachi SH7058/SH7059 low-ROM bootloader
and the Bosch MPC555 RE5R05A TCM descriptor layout.
"""

from __future__ import annotations

import binascii
import struct
import sys
from array import array
from dataclasses import dataclass
from functools import reduce
from operator import xor

LOW_ROM_END = 0x00008200
CAL_START = 0x00008200
CAL_END = 0x00020000
CODE_START = 0x00020000
EMBEDDED_ROM_ID_START = 0x00008204

FEISTEL_KEY_OFFSET = 0x00005FE0
SEC27_A_OFFSET = 0x00006F2E
SEC27_FA_SLOT_OFFSET = 0x00006080
SEC27_NERS_SLOT_OFFSETS: tuple[int, ...] = (0x00006280, 0x00006300, 0x00006380)
SEC27_DEFAULT_C = 0x6543
F1_RECORD_OFFSET = 0x00006F18
DEFAULT_F1_RECORD = bytes.fromhex("010203040544414243444e4f4445780000010110115cffff")

TAIL_MAGIC = b"\x4e\x48\x55\xf9"  # "NHU\xF9"
TAIL_MAGIC_FROM_END = 0x7C
CRC16_RESIDUAL = 0xF0B8
TRANSFER_BLOCK_SIZE = 0x80

SH7058_ROM_SIZE = 0x100000  # 1 MiB
SH7059_ROM_SIZE = 0x180000  # 1.5 MiB

MPC555_ROM_SIZE = 0x70000  # 448 KiB
MPC555_BOOT_END = 0x10000
MPC555_SENTINEL_SIZE = 64
MPC555_INTERNAL_ID_ADDR = 0x054EC8
_MPC555_DESC_PAD = 0xFFFF
_ASCII_PRINTABLE_MIN = 0x20
_ASCII_PRINTABLE_MAX = 0x7E
MPC555_BLOCK_DESCRIPTOR_OFFSETS: tuple[tuple[str, int], ...] = (
    ("code_start", 0x0107DC),
    ("code_end", 0x05FF6C),
    ("cal_start", 0x060080),
    ("cal_end", 0x06FFEC),
)
MPC555_TCM_VARIANTS: dict[str, bytes] = {
    "JK04C": b"JK04CRX2339",
    "JK04D": b"JK04DRX2502",
}


@dataclass(frozen=True)
class BoschSentinelSpec:
    """64-byte Bosch GS19 MPC555 erase/commit sentinel page."""

    key: str
    start: int
    fill_byte: int
    size: int = MPC555_SENTINEL_SIZE


@dataclass(frozen=True)
class BoschBlockSpec:
    """Paired Bosch GS19 MPC555 block descriptor pair and full-block CRC span."""

    key: str
    tag: bytes
    tag_prefix: bytes
    start_desc: int
    end_desc: int
    block_crc_start: int
    block_crc_field: int
    protected: bool = False
    ref_tag_addr: int | None = None


MPC555_COMMIT_SENTINELS: tuple[BoschSentinelSpec, ...] = (
    BoschSentinelSpec("cbbb_commit_zero", 0x010000, 0x00),
    BoschSentinelSpec("cbbb_commit_ff", 0x010040, 0xFF),
    BoschSentinelSpec("cobb_commit_zero", 0x05FF80, 0x00),
    BoschSentinelSpec("cobb_commit_ff", 0x05FFC0, 0xFF),
    BoschSentinelSpec("dac_commit_zero", 0x060000, 0x00),
    BoschSentinelSpec("dac_commit_ff", 0x060040, 0xFF),
)

MPC555_BLOCKS: tuple[BoschBlockSpec, ...] = (
    BoschBlockSpec(
        key="bb",
        tag=b"BB020209",
        tag_prefix=b"BB",
        start_desc=0x000108,
        end_desc=0x00FFEC,
        block_crc_start=0x000000,
        block_crc_field=0x00FFFC,
        protected=True,
        ref_tag_addr=None,
    ),
    BoschBlockSpec(
        key="cbbb",
        tag=b"CBBB0202",
        tag_prefix=b"CBBB",
        start_desc=0x010080,
        end_desc=0x0107C8,
        block_crc_start=0x010080,
        block_crc_field=0x0107D8,
        protected=False,
        ref_tag_addr=0x00FFE4,
    ),
    BoschBlockSpec(
        key="cobb",
        tag=b"COBB0202",
        tag_prefix=b"COBB",
        start_desc=0x0107DC,
        end_desc=0x05FF6C,
        block_crc_start=0x0107DC,
        block_crc_field=0x05FF7C,
        protected=False,
        ref_tag_addr=0x0105B8,
    ),
    BoschBlockSpec(
        key="dac",
        tag=b"DAC14933",
        tag_prefix=b"DAC",
        start_desc=0x060080,
        end_desc=0x06FFEC,
        block_crc_start=0x060080,
        block_crc_field=0x06FFFC,
        protected=False,
        ref_tag_addr=0x0105C0,
    ),
)

MPC555_SUM16_SPANS: dict[str, tuple[int, int]] = {
    "bb_body": (0x000000, 0x00FFFB),
    "cbbb_body": (0x010080, 0x0107D7),
    "cbbb_with_tail": (0x010080, 0x0107DB),
    "cobb_body": (0x0107DC, 0x05FF7B),
    "cobb_with_tail": (0x0107DC, 0x05FF7F),
    "dac_crc_range": (0x060080, 0x06FFFB),
    "dac_payload": (0x060080, 0x06FFFF),
    "dac_full_64k": (0x060000, 0x06FFFF),
    "non_bootloader": (0x010000, 0x06FFFF),
}


@dataclass(frozen=True)
class Sum16Domain:
    """Single 16-bit big-endian modular sum domain."""

    key: str
    field: int
    start: int
    end: int
    exclusions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Runtime32Domain:
    """Dual 32-bit big-endian XOR and modular sum domain."""

    key: str
    xor_field: int
    sum_field: int
    start: int
    end: int
    exclusions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class VqChecksumLayout:
    """Complete Hitachi SH705x checksum layout for one calibration family."""

    key: str
    rom_size: int
    ecu_id: bytes
    case_id: bytes
    sum16_domains: tuple[Sum16Domain, ...]
    runtime32_domains: tuple[Runtime32Domain, ...]
    recalculation_order: tuple[str, ...]


@dataclass(frozen=True)
class DualSum16Status:
    """Result of the low-ROM ``31 82`` dual-``SUM16`` verification."""

    cal_stored: int
    cal_calculated: int
    code_stored: int
    code_calculated: int

    @property
    def cal_ok(self) -> bool:
        return self.cal_stored == self.cal_calculated

    @property
    def code_ok(self) -> bool:
        return self.code_stored == self.code_calculated

    @property
    def ok(self) -> bool:
        return self.cal_ok and self.code_ok

    @property
    def status_byte(self) -> int:
        if not self.code_ok:
            return 0x08
        if not self.cal_ok:
            return 0x04
        return 0x02


@dataclass(frozen=True)
class ChecksumDomainResult:
    """Comparison of stored and calculated values for one checksum field."""

    key: str
    field: int
    stored: int
    calculated: int

    @property
    def ok(self) -> bool:
        return self.stored == self.calculated


@dataclass(frozen=True)
class ChecksumVerificationResult:
    """Aggregated verification result across all checksum domains."""

    layout_key: str
    domains: tuple[ChecksumDomainResult, ...]

    @property
    def valid(self) -> bool:
        return all(domain.ok for domain in self.domains)

    @property
    def mismatches(self) -> tuple[ChecksumDomainResult, ...]:
        return tuple(domain for domain in self.domains if not domain.ok)


VQ_CHECKSUM_LAYOUTS: dict[str, VqChecksumLayout] = {
    "JK08A": VqChecksumLayout(
        key="sh7058_7mfkavn86",
        rom_size=SH7058_ROM_SIZE,
        ecu_id=b"1JK08A",
        case_id=b"7MFKAVN86",
        sum16_domains=(
            Sum16Domain("sum16_a", field=0x008200, start=0x008202, end=0x020000),
            Sum16Domain("sum16_b", field=0x020000, start=0x020002, end=0x100000),
        ),
        runtime32_domains=(
            Runtime32Domain(
                "runtime_a",
                xor_field=0x0096D4,
                sum_field=0x0096DC,
                start=0x008204,
                end=0x100000,
                exclusions=frozenset({0x0096D4, 0x0096DC, 0x020000}),
            ),
            Runtime32Domain(
                "runtime_b",
                xor_field=0x020408,
                sum_field=0x020404,
                start=0x02040C,
                end=0x02259C,
            ),
        ),
        recalculation_order=("runtime_b", "runtime_a", "sum16_a", "sum16_b"),
    ),
    "JK78C": VqChecksumLayout(
        key="sh7058_jk78c",
        rom_size=SH7058_ROM_SIZE,
        ecu_id=b"1JK78C",
        case_id=b"JK78CCASE",
        sum16_domains=(
            Sum16Domain("sum16_a", field=0x008200, start=0x008202, end=0x020000),
            Sum16Domain("sum16_b", field=0x020000, start=0x020002, end=0x100000),
        ),
        runtime32_domains=(
            Runtime32Domain(
                "runtime_a",
                xor_field=0x0093D4,
                sum_field=0x0093DC,
                start=0x008204,
                end=0x100000,
                exclusions=frozenset({0x0093D4, 0x0093DC, 0x020000}),
            ),
            Runtime32Domain(
                "runtime_b",
                xor_field=0x020408,
                sum_field=0x020404,
                start=0x02040C,
                end=0x022604,
            ),
        ),
        recalculation_order=("runtime_b", "runtime_a", "sum16_a", "sum16_b"),
    ),
    "1ME3B": VqChecksumLayout(
        key="sh7059_1me3b",
        rom_size=SH7059_ROM_SIZE,
        ecu_id=b"11ME3B",
        case_id=b"9FZ3V5DD1",
        sum16_domains=(
            Sum16Domain("sum16_a", field=0x008200, start=0x008202, end=0x020000),
            Sum16Domain("sum16_b", field=0x020000, start=0x020002, end=0x180000),
            Sum16Domain("boot_sum16", field=0x005FFE, start=0x000000, end=0x005FFE),
            Sum16Domain(
                "vector_sum16",
                field=0x006EFE,
                start=0x006000,
                end=0x008200,
                exclusions=frozenset({0x006EFE}),
            ),
        ),
        runtime32_domains=(
            Runtime32Domain(
                "runtime_a",
                xor_field=0x0096F4,
                sum_field=0x0096FC,
                start=0x008200,
                end=0x180000,
                exclusions=frozenset({0x008200, 0x0096F4, 0x0096FC, 0x020000}),
            ),
            Runtime32Domain(
                "runtime_b",
                xor_field=0x020408,
                sum_field=0x020404,
                start=0x02040C,
                end=0x0229CC,
            ),
        ),
        recalculation_order=(
            "runtime_b",
            "runtime_a",
            "sum16_a",
            "sum16_b",
            "boot_sum16",
            "vector_sum16",
        ),
    ),
}


def _build_crc16_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
        table.append(crc & 0xFFFF)
    return tuple(table)


_CRC16_TABLE = _build_crc16_table()


def crc16_ccitt_reflected(data: bytes | bytearray | memoryview, *, init: int = 0xFFFF) -> int:
    """Compute raw reflected CRC-16-CCITT (poly ``0x8408``, init ``0xFFFF``)."""
    crc = init & 0xFFFF
    table = _CRC16_TABLE
    for byte in bytes(data):
        crc = (crc >> 8) ^ table[(crc ^ byte) & 0xFF]
    return int(crc) & 0xFFFF


def append_crc16_f0b8(pdu: bytes | bytearray) -> bytes:
    """Append little-endian inverted CRC-16 so ``verify_crc16_f0b8`` returns ``True``."""
    raw = bytes(pdu)
    fcs = (~crc16_ccitt_reflected(raw)) & 0xFFFF
    return raw + struct.pack("<H", fcs)


def verify_crc16_f0b8(pdu: bytes | bytearray) -> bool:
    """Return ``True`` when the PDU passes the reflected CRC-16 ``0xF0B8`` check."""
    return len(pdu) >= 3 and crc16_ccitt_reflected(pdu) == CRC16_RESIDUAL


def crc16_xmodem(data: bytes | bytearray | memoryview, *, init: int = 0x0000) -> int:
    """Compute big-endian CRC-16-XMODEM (poly ``0x1021``, init ``0x0000``)."""
    return binascii.crc_hqx(data, init & 0xFFFF) & 0xFFFF


def _sec27_f1(value: int) -> int:
    return (170 * (value & 0xFFFF)) % 30323


def _sec27_f2(value: int) -> int:
    return (171 * (value & 0xFFFF)) % 30269


def derive_key_27(
    seed: bytes | bytearray,
    *,
    a: int = 0xFFFF,
    c: int = SEC27_DEFAULT_C,
) -> bytes:
    """Derive the 4-byte Hitachi CAN SecurityAccess ``0x27`` key."""
    if len(seed) != 4:
        raise ValueError(f"0x27 seed must be exactly 4 bytes, got {len(seed)}")
    s_hi, s_lo = struct.unpack(">HH", seed)
    a16 = a & 0xFFFF
    c16 = c & 0xFFFF
    k_hi = crc16_ccitt_reflected(struct.pack(">HHH", _sec27_f1(s_hi), _sec27_f2(s_lo), c16))
    k_lo = crc16_ccitt_reflected(struct.pack(">HHH", a16, _sec27_f1(s_lo), _sec27_f2(c16)))
    return struct.pack(">HH", k_hi, k_lo)


def extract_ners_slot_c(rom: bytes | bytearray) -> int:
    """Walk NERS ``c`` slots at ``0x6280/0x6300/0x6380`` and stop at first ``0xFFFF``."""
    active = 0xFFFF
    for off in SEC27_NERS_SLOT_OFFSETS:
        if off + 2 <= len(rom):
            val = struct.unpack_from(">H", rom, off)[0]
            if val == 0xFFFF:
                break
            active = val
    return active


def extract_rom_security_params(rom: bytes | bytearray) -> tuple[int, int, int, int]:
    """Return ``(key32, a_6f2e, c_fa, c_ners)`` from a SH705x ROM image."""
    if len(rom) < 0x7000:
        raise ValueError(f"ROM too short for low-ROM security parameters ({len(rom)} bytes)")
    key32 = struct.unpack_from(">I", rom, FEISTEL_KEY_OFFSET)[0]
    a_val = struct.unpack_from(">H", rom, SEC27_A_OFFSET)[0]
    c_fa = struct.unpack_from(">H", rom, SEC27_FA_SLOT_OFFSET)[0]
    c_ners = extract_ners_slot_c(rom)
    return key32, a_val, c_fa, c_ners


def _feistel_f1(right: int, k_hi: int) -> int:
    x = (right + k_hi) & 0xFFFF
    shifted = x << 2
    return (shifted + (shifted >> 16) + x - 1) & 0xFFFF


def _feistel_f2(right: int, k_lo: int) -> int:
    x = (right + k_lo) & 0xFFFF
    shifted = x << 1
    y = (shifted + (shifted >> 16) + x - 1) & 0xFFFF
    rot = y << 4
    rol4 = (rot + (rot >> 16)) & 0xFFFF
    return (y ^ rol4) & 0xFFFF


def feistel_encrypt(data: bytes | bytearray, key32: int) -> bytes:
    """Encrypt 4-byte-aligned ROM payload with the 2-round Nissan Feistel cipher."""
    if len(data) % 4 != 0:
        raise ValueError(f"Feistel input must be 4-byte aligned, got {len(data)} bytes")
    k_hi = (key32 >> 16) & 0xFFFF
    k_lo = key32 & 0xFFFF
    out = bytearray(len(data))
    for off in range(0, len(data), 4):
        left, right = struct.unpack_from(">HH", data, off)
        left ^= _feistel_f1(right, k_hi)
        left, right = right, left
        left ^= _feistel_f2(right, k_lo)
        struct.pack_into(">HH", out, off, left, right)
    return bytes(out)


def feistel_decrypt(data: bytes | bytearray, key32: int) -> bytes:
    """Decrypt 4-byte-aligned ``34 81``/``34 82`` payload with the 2-round Feistel cipher."""
    if len(data) % 4 != 0:
        raise ValueError(f"Feistel input must be 4-byte aligned, got {len(data)} bytes")
    k_hi = (key32 >> 16) & 0xFFFF
    k_lo = key32 & 0xFFFF
    out = bytearray(len(data))
    for off in range(0, len(data), 4):
        left, right = struct.unpack_from(">HH", data, off)
        left ^= _feistel_f2(right, k_lo)
        left, right = right, left
        left ^= _feistel_f1(right, k_hi)
        struct.pack_into(">HH", out, off, left, right)
    return bytes(out)


def _sum_words_be(
    data: bytes | bytearray,
    start: int,
    end: int,
    width: int,
    exclusions: frozenset[int] = frozenset(),
) -> array[int]:
    if not (0 <= start <= end <= len(data)) or (end - start) % width != 0:
        raise ValueError(
            f"invalid checksum range [0x{start:X}, 0x{end:X}) for width {width} "
            f"and length 0x{len(data):X}"
        )
    buf = array("H" if width == 2 else "I")
    buf.frombytes(memoryview(data)[start:end])
    if sys.byteorder != "big":
        buf.byteswap()
    for offset in exclusions:
        if start <= offset < end and (offset - start) % width == 0:
            buf[(offset - start) // width] = 0
    return buf


def _calc_sum16(
    data: bytes | bytearray,
    start: int,
    end: int,
    exclusions: frozenset[int] = frozenset(),
) -> int:
    return int(sum(_sum_words_be(data, start, end, 2, exclusions))) & 0xFFFF


def _calc_runtime32(
    data: bytes | bytearray,
    start: int,
    end: int,
    exclusions: frozenset[int] = frozenset(),
) -> tuple[int, int]:
    buf = _sum_words_be(data, start, end, 4, exclusions)
    return int(reduce(xor, buf, 0)) & 0xFFFFFFFF, int(sum(buf)) & 0xFFFFFFFF


def verify_dual_sum16(rom: bytes | bytearray) -> DualSum16Status:
    """Verify the low-ROM ``31 82`` dual-``SUM16`` fields at ``0x8200`` and ``0x20000``."""
    if len(rom) <= CODE_START + 2 or len(rom) % 2 != 0:
        raise ValueError(f"ROM length 0x{len(rom):X} is invalid for dual-SUM16 verification")
    cal_stored = struct.unpack_from(">H", rom, CAL_START)[0]
    cal_calc = _calc_sum16(rom, CAL_START + 2, CAL_END)
    code_stored = struct.unpack_from(">H", rom, CODE_START)[0]
    code_calc = _calc_sum16(rom, CODE_START + 2, len(rom))
    return DualSum16Status(
        cal_stored=cal_stored,
        cal_calculated=cal_calc,
        code_stored=code_stored,
        code_calculated=code_calc,
    )


def has_valid_tail_magic(rom: bytes | bytearray) -> bool:
    """Return ``True`` if ``NHU\\xF9`` is present at ``len(rom) - 0x7C``."""
    if len(rom) < TAIL_MAGIC_FROM_END + 4:
        return False
    off = len(rom) - TAIL_MAGIC_FROM_END
    return bytes(rom[off : off + 4]) == TAIL_MAGIC


def has_valid_boot_header_flags(rom: bytes | bytearray) -> bool:
    """Return ``True`` if low-ROM boot flags at ``0x8000``/``0x8080`` pass."""
    if len(rom) <= 0x8080:
        return False
    merged = rom[0x8000] & (rom[0x8080] | 0xF0)
    return merged != 0xFF and merged >= 0xF0


def _resolve_layout(cal_id: str) -> VqChecksumLayout:
    key = cal_id.strip().upper()
    layout = VQ_CHECKSUM_LAYOUTS.get(key)
    if layout is None:
        supported = ", ".join(sorted(VQ_CHECKSUM_LAYOUTS))
        raise ValueError(f"unsupported VQ calibration ID {cal_id!r}; expected one of: {supported}")
    return layout


def verify_vq_rom_checksums(
    rom: bytes | bytearray,
    cal_id: str = "JK08A",
) -> ChecksumVerificationResult:
    """Verify every checksum domain for ``JK08A`` (SH7058) or ``1ME3B`` (SH7059)."""
    layout = _resolve_layout(cal_id)
    if len(rom) != layout.rom_size:
        raise ValueError(
            f"{layout.key}: expected ROM size 0x{layout.rom_size:X}, got 0x{len(rom):X}"
        )
    results: list[ChecksumDomainResult] = []
    for dom in layout.sum16_domains:
        stored = struct.unpack_from(">H", rom, dom.field)[0]
        calculated = _calc_sum16(rom, dom.start, dom.end, dom.exclusions)
        results.append(ChecksumDomainResult(dom.key, dom.field, stored, calculated))
    for rdom in layout.runtime32_domains:
        stored_sum = struct.unpack_from(">I", rom, rdom.sum_field)[0]
        stored_xor = struct.unpack_from(">I", rom, rdom.xor_field)[0]
        calc_xor, calc_sum = _calc_runtime32(rom, rdom.start, rdom.end, rdom.exclusions)
        results.append(
            ChecksumDomainResult(f"{rdom.key}_sum", rdom.sum_field, stored_sum, calc_sum)
        )
        results.append(
            ChecksumDomainResult(f"{rdom.key}_xor", rdom.xor_field, stored_xor, calc_xor)
        )
    return ChecksumVerificationResult(layout_key=layout.key, domains=tuple(results))


def recalculate_vq_rom_checksums(rom: bytes | bytearray, cal_id: str = "JK08A") -> bytes:
    """Recalculate all checksum domains in the canonical layout order and verify."""
    layout = _resolve_layout(cal_id)
    if len(rom) != layout.rom_size:
        raise ValueError(
            f"{layout.key}: expected ROM size 0x{layout.rom_size:X}, got 0x{len(rom):X}"
        )
    data = bytearray(rom)
    sum16_by_key = {dom.key: dom for dom in layout.sum16_domains}
    runtime32_by_key = {dom.key: dom for dom in layout.runtime32_domains}
    for key in layout.recalculation_order:
        if key in sum16_by_key:
            dom = sum16_by_key[key]
            struct.pack_into(
                ">H",
                data,
                dom.field,
                _calc_sum16(data, dom.start, dom.end, dom.exclusions),
            )
        else:
            rdom = runtime32_by_key[key]
            calc_xor, calc_sum = _calc_runtime32(data, rdom.start, rdom.end, rdom.exclusions)
            struct.pack_into(">I", data, rdom.sum_field, calc_sum)
            struct.pack_into(">I", data, rdom.xor_field, calc_xor)
    out = bytes(data)
    report = verify_vq_rom_checksums(out, cal_id)
    if not report.valid:
        bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches)
        raise ValueError(f"{layout.key}: recalculated ROM failed verification: {bad}")
    return out


def _populate_jk08a_tables(rom: bytearray) -> None:
    struct.pack_into(">HH", rom, 0x08FDC, 0x0320, 0x0280)
    for row in range(16):
        for col in range(16):
            rom[0x0A29A + row * 16 + col] = 128 + ((row + col) % 9) - 4
            rom[0x0B43A + row * 16 + col] = 128 + min(60, row * 2 + col * 2)
    torque_buf = bytearray(512)
    for idx in range(256):
        row, col = divmod(idx, 16)
        struct.pack_into(">H", torque_buf, idx * 2, 32768 + row * 120 + col * 180)
    rom[0x0E98E : 0x0E98E + 512] = torque_buf
    rom[0x175C8 : 0x175C8 + 512] = torque_buf
    load_u8 = bytes(16 + i * 12 for i in range(16))
    rpm_u8 = bytes(12 + i * 8 for i in range(16))
    for off in (0x11CF0, 0x11D0C, 0x18716, 0x12F3E):
        rom[off : off + 16] = rpm_u8
    for off in (0x11D4C, 0x12F1E):
        rom[off : off + 16] = load_u8
    qh0_u16 = struct.pack(">16H", *(1000 + i * 2500 for i in range(16)))
    rom[0x14114 : 0x14114 + 32] = qh0_u16
    rom[0x18AC6 : 0x18AC6 + 32] = qh0_u16


def build_vq_synthetic_rom(
    cal_id: str = "JK08A",
    *,
    key32: int = 0xCA908466,
    a_6f2e: int = 0xFFFF,
    c_fa: int = 0xFFFF,
    c_ners: int = 0xFFFF,
) -> bytes:
    """Build a valid synthetic ``JK08A`` (1 MiB) or ``1ME3B`` (1.5 MiB) ROM image."""
    layout = _resolve_layout(cal_id)
    rom = bytearray(b"\xff" * layout.rom_size)

    rom[0x8000], rom[0x8080] = 0xF0, 0xF0
    struct.pack_into(">I", rom, FEISTEL_KEY_OFFSET, key32 & 0xFFFFFFFF)
    struct.pack_into(">H", rom, SEC27_FA_SLOT_OFFSET, c_fa & 0xFFFF)
    struct.pack_into(">H", rom, SEC27_NERS_SLOT_OFFSETS[0], c_ners & 0xFFFF)
    for off in SEC27_NERS_SLOT_OFFSETS[1:]:
        struct.pack_into(">H", rom, off, 0xFFFF)
    f1_rec = bytearray(DEFAULT_F1_RECORD)
    struct.pack_into(">H", f1_rec, 22, a_6f2e & 0xFFFF)
    rom[F1_RECORD_OFFSET : F1_RECORD_OFFSET + len(f1_rec)] = f1_rec
    rom[EMBEDDED_ROM_ID_START : EMBEDDED_ROM_ID_START + len(layout.ecu_id)] = layout.ecu_id

    if cal_id.strip().upper() == "JK08A":
        _populate_jk08a_tables(rom)
    else:
        for off in range(0x08300, 0x09000, 4):
            struct.pack_into(">I", rom, off, (off * 2654435761) & 0xFFFFFFFF)
        for off in range(0x20010, 0x22000, 4):
            struct.pack_into(">I", rom, off, (off * 2246822519) & 0xFFFFFFFF)

    # Tail magic NHU\xF9 at ROM_END - 0x7C.
    tail_off = layout.rom_size - TAIL_MAGIC_FROM_END
    rom[tail_off : tail_off + 4] = TAIL_MAGIC

    return recalculate_vq_rom_checksums(rom, cal_id)


def bosch_mpc555_sum16(image: bytes | bytearray, start: int, end_inclusive: int) -> int:
    """Compute KWP2000 ``SID 0x31 0x01`` 16-bit byte sum over ``[start, end_inclusive]``."""
    length = len(image)
    if start < 0 or end_inclusive < start or end_inclusive >= length:
        raise ValueError(
            f"sum16 span [0x{start:06X}, 0x{end_inclusive:06X}] out of bounds for {length} B"
        )
    return sum(image[start : end_inclusive + 1]) & 0xFFFF


def bosch_mpc555_region_sums(image: bytes | bytearray) -> dict[str, int]:
    """Compute all canonical KWP2000 ``SID 0x31 0x01`` 16-bit sums for a 448 KiB TCM image."""
    if len(image) != MPC555_ROM_SIZE:
        raise ValueError(
            f"Bosch MPC555 TCM image size {len(image)} != expected {MPC555_ROM_SIZE} bytes"
        )
    return {
        key: bosch_mpc555_sum16(image, start, end_inclusive)
        for key, (start, end_inclusive) in MPC555_SUM16_SPANS.items()
    }


def _is_printable_ascii(raw: bytes) -> bool:
    return bool(raw) and all(_ASCII_PRINTABLE_MIN <= b <= _ASCII_PRINTABLE_MAX for b in raw)


def _check_mpc555_descriptor_link(raw: bytes, block: BoschBlockSpec) -> ChecksumDomainResult:
    start_tag = raw[block.start_desc : block.start_desc + 8]
    end_tag = raw[block.end_desc : block.end_desc + 8]
    start_peer, start_pad = struct.unpack_from(">IH", raw, block.start_desc + 8)
    end_peer, end_pad = struct.unpack_from(">IH", raw, block.end_desc + 8)
    ref_ok = (
        block.ref_tag_addr is None or start_tag == raw[block.ref_tag_addr : block.ref_tag_addr + 8]
    )
    link_ok = (
        start_tag == end_tag
        and _is_printable_ascii(start_tag)
        and start_tag.startswith(block.tag_prefix)
        and ref_ok
        and start_peer == block.end_desc
        and end_peer == block.start_desc
        and start_pad == _MPC555_DESC_PAD
        and end_pad == _MPC555_DESC_PAD
    )
    return ChecksumDomainResult(
        key=f"{block.key}_descriptor_link",
        field=block.start_desc,
        stored=1 if link_ok else 0,
        calculated=1,
    )


def verify_tcm_mpc555_checksums(
    image: bytes | bytearray,
    *,
    layout_key: str = "bosch_mpc555_re5r05a",
) -> ChecksumVerificationResult:
    """Verify all 22 Bosch GS19 MPC555 TCM domains (sentinels, links, desc CRCs, block CRCs)."""
    raw = bytes(image)
    if len(raw) != MPC555_ROM_SIZE:
        return ChecksumVerificationResult(
            layout_key=layout_key,
            domains=(ChecksumDomainResult("image_size", 0, len(raw), MPC555_ROM_SIZE),),
        )
    domains: list[ChecksumDomainResult] = [
        ChecksumDomainResult(
            key=spec.key,
            field=spec.start,
            stored=sum(1 for b in raw[spec.start : spec.start + spec.size] if b == spec.fill_byte),
            calculated=spec.size,
        )
        for spec in MPC555_COMMIT_SENTINELS
    ]
    for block in MPC555_BLOCKS:
        domains.append(_check_mpc555_descriptor_link(raw, block))
        for suffix, off in (("start", block.start_desc), ("end", block.end_desc)):
            domains.append(
                ChecksumDomainResult(
                    key=f"{block.key}_{suffix}",
                    field=off + 14,
                    stored=struct.unpack_from(">H", raw, off + 14)[0],
                    calculated=crc16_xmodem(raw[off : off + 14]),
                )
            )
        domains.append(
            ChecksumDomainResult(
                key=f"{block.key}_block_crc",
                field=block.block_crc_field,
                stored=struct.unpack_from(">H", raw, block.block_crc_field)[0],
                calculated=crc16_xmodem(raw[block.block_crc_start : block.block_crc_field]),
            )
        )
    return ChecksumVerificationResult(layout_key=layout_key, domains=tuple(domains))


def recalculate_tcm_mpc555_checksums(image: bytes | bytearray) -> bytes:
    """Recalculate mutable CBBB/COBB/DAC CRCs while enforcing sentinels, links, and read-only BB."""
    if len(image) != MPC555_ROM_SIZE:
        raise ValueError(f"expected {MPC555_ROM_SIZE} bytes, got {len(image)} bytes")
    data = bytearray(image)
    raw = bytes(data)
    for spec in MPC555_COMMIT_SENTINELS:
        chunk = raw[spec.start : spec.start + spec.size]
        if any(b != spec.fill_byte for b in chunk):
            raise ValueError(f"commit sentinel {spec.key} at 0x{spec.start:06X} is corrupted")
    for block in MPC555_BLOCKS:
        if not _check_mpc555_descriptor_link(raw, block).ok:
            raise ValueError(f"block descriptor pair {block.key} failed tag/peer validation")
        if block.protected:
            for off in (block.start_desc, block.end_desc):
                if struct.unpack_from(">H", raw, off + 14)[0] != crc16_xmodem(raw[off : off + 14]):
                    raise ValueError(f"protected bootloader descriptor at 0x{off:06X} is corrupted")
            if struct.unpack_from(">H", raw, block.block_crc_field)[0] != crc16_xmodem(
                raw[block.block_crc_start : block.block_crc_field]
            ):
                raise ValueError("protected bootloader block CRC is corrupted")
    for block in MPC555_BLOCKS:
        if block.protected:
            continue
        for off in (block.start_desc, block.end_desc):
            struct.pack_into(">H", data, off + 14, crc16_xmodem(memoryview(data)[off : off + 14]))
        block_crc = crc16_xmodem(memoryview(data)[block.block_crc_start : block.block_crc_field])
        struct.pack_into(">H", data, block.block_crc_field, block_crc)
    result = bytes(data)
    report = verify_tcm_mpc555_checksums(result)
    if not report.valid:
        bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in report.mismatches)
        raise ValueError(f"recalculated Bosch MPC555 TCM failed verification: {bad}")
    return result


def _populate_tcm_jk04c_tables(rom: bytearray, *, variant: str) -> None:
    """Seed representative COBB0202 and DAC14933 calibration bytes for JK04C/JK04D."""
    # Switches (COBB0202): stock states matching defs/rom-defs/jk04c.romdef.json.
    rom[0x054EC5] = 0x03  # TCM Engineering CAN Telemetry (0x25D / 0x25E) Switch: Muted (Stock)
    struct.pack_into(">H", rom, 0x057072, 0xFFFF)  # Pump Cavitation Switch: Enabled (Stock)

    # 1D scalar (COBB0202): TCM Output-Shaft to Vehicle Speed Conversion Factor.
    struct.pack_into(">H", rom, 0x054F34, 3129)

    # 2D table (COBB0202): TCM Manual-Range Steady Line-Pressure Floors (3 x uint16).
    struct.pack_into(">3H", rom, 0x056FD8, 3000, 3500, 4000)

    # 3D table (COBB0202): TCM Shift Phase Matrix - Oncoming Normal D (9 cols x 56 rows uint16).
    for row in range(56):
        row_base = 0x0558DC + row * 9 * 2
        struct.pack_into(">H", rom, row_base, 1024 + row * 4)
        for col in range(1, 9):
            struct.pack_into(">H", rom, row_base + col * 2, 20 + col * 5 + (row % 7))

    # Factory JK04C vs JK04D calibration curve delta region (Profile #8 at 0x058B54, 20 bytes).
    profile8 = bytes((0x10 + i * 2) if variant == "JK04C" else (0x20 + i * 3) for i in range(20))
    rom[0x058B54 : 0x058B54 + 20] = profile8

    # 2D table + ROM X-axis (DAC14933): TCM PCB Over-Temperature vs Battery Voltage Derating.
    struct.pack_into(">5H", rom, 0x0602BE, 10000, 11500, 13000, 14500, 16000)
    struct.pack_into(">5H", rom, 0x0602C8, 155, 150, 145, 140, 135)


def build_tcm_mpc555_synthetic_rom(variant: str = "JK04C") -> bytes:
    """Build a valid 448 KiB Bosch GS19 MPC555 TCM image (``JK04C`` or ``JK04D``)."""
    key = variant.strip().upper()
    internal_id = MPC555_TCM_VARIANTS.get(key)
    if internal_id is None:
        supported = ", ".join(sorted(MPC555_TCM_VARIANTS))
        raise ValueError(f"unsupported TCM variant {variant!r}; expected one of: {supported}")

    rom = bytearray(b"\xff" * MPC555_ROM_SIZE)

    # Deterministic non-trivial code/calibration fillers inside BB, CBBB, COBB, and DAC.
    for off in range(0x000200, 0x000400, 4):
        struct.pack_into(">I", rom, off, (off * 2654435761) & 0xFFFFFFFF)
    for off in range(0x010100, 0x010200, 4):
        struct.pack_into(">I", rom, off, (off * 2246822519) & 0xFFFFFFFF)

    # Commit sentinels (64-byte 0x00 / 0xFF boundary pages).
    for spec in MPC555_COMMIT_SENTINELS:
        rom[spec.start : spec.start + spec.size] = bytes((spec.fill_byte,)) * spec.size

    # Reference block tags checked by descriptor link validation.
    for block in MPC555_BLOCKS:
        if block.ref_tag_addr is not None:
            rom[block.ref_tag_addr : block.ref_tag_addr + 8] = block.tag

    # Paired start/end descriptors (8B ASCII tag + 4B peer + 0xFFFF + 2B CRC-16/XMODEM).
    for block in MPC555_BLOCKS:
        start_body = block.tag + struct.pack(">IH", block.end_desc, _MPC555_DESC_PAD)
        end_body = block.tag + struct.pack(">IH", block.start_desc, _MPC555_DESC_PAD)
        rom[block.start_desc : block.start_desc + 14] = start_body
        struct.pack_into(">H", rom, block.start_desc + 14, crc16_xmodem(start_body))
        rom[block.end_desc : block.end_desc + 14] = end_body
        struct.pack_into(">H", rom, block.end_desc + 14, crc16_xmodem(end_body))

    # Internal calibration ID string at 0x054EC8 and representative table data.
    rom[MPC555_INTERNAL_ID_ADDR : MPC555_INTERNAL_ID_ADDR + len(internal_id)] = internal_id
    _populate_tcm_jk04c_tables(rom, variant=key)

    # Seal protected BB full-block CRC first, then recalculate mutable CBBB/COBB/DAC blocks.
    bb = MPC555_BLOCKS[0]
    bb_crc = crc16_xmodem(memoryview(rom)[bb.block_crc_start : bb.block_crc_field])
    struct.pack_into(">H", rom, bb.block_crc_field, bb_crc)
    return recalculate_tcm_mpc555_checksums(rom)


@dataclass(frozen=True)
class XmlChecksumEntrySpec:
    """RomRaider-compatible XML ``<checksum>`` entry for ``NissanXmlChecksumProvider``."""

    type: str
    start: int
    end: int
    sum_loc: int
    xor_loc: int
    skip_loc: int | None = None


def _normalize_xml_end(start: int, end: int, width: int, img_len: int) -> int:
    if (end - start) > 0 and (end - start) % width == 0 and end <= img_len:
        return end
    if (end - start + 1) % width == 0 and (end + 1) <= img_len:
        return end + 1
    if width == 4 and (end - start + 2) % 4 == 0 and (end + 2) <= img_len:
        return end + 2
    raise ValueError(f"invalid XML checksum range [{start:#x}, {end:#x}] for length {img_len:#x}")


def _nissan_xml_entries(variant: str, rom_size: int) -> tuple[XmlChecksumEntrySpec, ...]:
    key = variant.strip().lower()
    if key in ("nissan-std", "std"):
        return (XmlChecksumEntrySpec("std", 0x000000, rom_size - 1, 0x0096DC, 0x0096D4),)
    if key in ("nissan-alt", "alt"):
        return (XmlChecksumEntrySpec("alt", 0x02040C, 0x02259A, 0x020404, 0x020408),)
    if key in ("nissan-alt2", "alt2"):
        skip = 0x10000 if rom_size == 0x80000 else 0x20000
        return (XmlChecksumEntrySpec("alt2", 0x008204, rom_size, 0x0096DC, 0x0096D4, skip),)
    raise ValueError(f"unsupported Nissan XML checksum variant {variant!r}")


def _nissan_xml_excl(cs: XmlChecksumEntrySpec, end_excl: int, rom_size: int) -> frozenset[int]:
    excl = {cs.sum_loc, cs.xor_loc}
    if cs.skip_loc is not None:
        excl.add(cs.skip_loc)
    sum16_b = 0x10000 if rom_size == 0x80000 else 0x20000
    if cs.type in ("alt2", "nissan-alt2") and cs.start in (0x8200, 0x8204):
        excl.update(a for a in (0x8200, sum16_b) if cs.start <= a < end_excl)
    return frozenset(excl)


def _run_nissan_xml_pass(
    data: bytes | bytearray,
    entries: tuple[XmlChecksumEntrySpec, ...],
    *,
    write: bool,
) -> tuple[bytes, tuple[ChecksumDomainResult, ...]]:
    buf = bytearray(data) if write else bytearray()
    target = buf if write else data
    img_len = len(target)
    domains: list[ChecksumDomainResult] = []
    add_sum16 = False
    sum16_b = 0x10000 if img_len == 0x80000 else 0x20000
    for idx, cs in enumerate(entries):
        key = f"{cs.type}_{idx}" if len(entries) > 1 else cs.type
        end_excl = _normalize_xml_end(cs.start, cs.end, 4, img_len)
        excl = _nissan_xml_excl(cs, end_excl, img_len)
        calc_xor, calc_sum = _calc_runtime32(target, cs.start, end_excl, excl)
        if write:
            struct.pack_into(">I", buf, cs.sum_loc, calc_sum)
            struct.pack_into(">I", buf, cs.xor_loc, calc_xor)
        else:
            s_val = struct.unpack_from(">I", target, cs.sum_loc)[0]
            x_val = struct.unpack_from(">I", target, cs.xor_loc)[0]
            domains.append(ChecksumDomainResult(f"{key}_sum", cs.sum_loc, s_val, calc_sum))
            domains.append(ChecksumDomainResult(f"{key}_xor", cs.xor_loc, x_val, calc_xor))
        if (
            cs.type in ("alt2", "nissan-alt2")
            and cs.start in (0x8200, 0x8204)
            and end_excl == img_len
        ):
            add_sum16 = True
    if add_sum16 and sum16_b + 2 <= img_len:
        for dkey, fld, st, en in (
            ("sum16_a", 0x8200, 0x8202, sum16_b),
            ("sum16_b", sum16_b, sum16_b + 2, img_len),
        ):
            calc = _calc_sum16(target, st, en)
            if write:
                struct.pack_into(">H", buf, fld, calc)
            else:
                domains.append(
                    ChecksumDomainResult(dkey, fld, struct.unpack_from(">H", target, fld)[0], calc)
                )
    return (bytes(buf) if write else bytes(data)), tuple(domains)


def recalculate_nissan_xml_checksums(
    rom: bytes | bytearray,
    entries: tuple[XmlChecksumEntrySpec, ...],
) -> bytes:
    """Recalculate ``nissan-std``, ``nissan-alt``, or ``nissan-alt2`` XML checksum fields."""
    return _run_nissan_xml_pass(rom, entries, write=True)[0]


def verify_nissan_xml_checksums(
    rom: bytes | bytearray,
    entries: tuple[XmlChecksumEntrySpec, ...],
) -> ChecksumVerificationResult:
    """Verify ``nissan-std``, ``nissan-alt``, or ``nissan-alt2`` XML checksum fields."""
    return ChecksumVerificationResult(
        "nissan_xml", _run_nissan_xml_pass(rom, entries, write=False)[1]
    )


def build_nissan_xml_checksum_fixture(
    variant: str = "nissan-std",
    *,
    rom_size: int = SH7058_ROM_SIZE,
    seed_pattern: int = 0x5A,
) -> tuple[bytes, tuple[XmlChecksumEntrySpec, ...]]:
    """Build synthetic ROM + XML entries for ``nissan-std``, ``nissan-alt``, or ``nissan-alt2``."""
    entries = _nissan_xml_entries(variant, rom_size)
    rom = bytearray(b"\xff" * rom_size)
    for off in range(0x08300, min(rom_size, 0x09600), 4):
        struct.pack_into(">I", rom, off, ((off * 2654435761) ^ (seed_pattern << 24)) & 0xFFFFFFFF)
    for off in range(0x20410, min(rom_size, 0x22580), 4):
        struct.pack_into(">I", rom, off, ((off * 2246822519) ^ (seed_pattern << 16)) & 0xFFFFFFFF)
    return recalculate_nissan_xml_checksums(rom, entries), entries


__all__ = [
    "CAL_END",
    "CAL_START",
    "CODE_START",
    "CRC16_RESIDUAL",
    "EMBEDDED_ROM_ID_START",
    "F1_RECORD_OFFSET",
    "FEISTEL_KEY_OFFSET",
    "LOW_ROM_END",
    "MPC555_BLOCKS",
    "MPC555_BLOCK_DESCRIPTOR_OFFSETS",
    "MPC555_BOOT_END",
    "MPC555_COMMIT_SENTINELS",
    "MPC555_INTERNAL_ID_ADDR",
    "MPC555_ROM_SIZE",
    "MPC555_SENTINEL_SIZE",
    "MPC555_SUM16_SPANS",
    "MPC555_TCM_VARIANTS",
    "SEC27_A_OFFSET",
    "SEC27_DEFAULT_C",
    "SEC27_FA_SLOT_OFFSET",
    "SEC27_NERS_SLOT_OFFSETS",
    "SH7058_ROM_SIZE",
    "SH7059_ROM_SIZE",
    "TAIL_MAGIC",
    "TAIL_MAGIC_FROM_END",
    "TRANSFER_BLOCK_SIZE",
    "VQ_CHECKSUM_LAYOUTS",
    "BoschBlockSpec",
    "BoschSentinelSpec",
    "ChecksumDomainResult",
    "ChecksumVerificationResult",
    "DualSum16Status",
    "Runtime32Domain",
    "Sum16Domain",
    "VqChecksumLayout",
    "XmlChecksumEntrySpec",
    "append_crc16_f0b8",
    "bosch_mpc555_region_sums",
    "bosch_mpc555_sum16",
    "build_nissan_xml_checksum_fixture",
    "build_tcm_mpc555_synthetic_rom",
    "build_vq_synthetic_rom",
    "crc16_ccitt_reflected",
    "crc16_xmodem",
    "derive_key_27",
    "extract_ners_slot_c",
    "extract_rom_security_params",
    "feistel_decrypt",
    "feistel_encrypt",
    "has_valid_boot_header_flags",
    "has_valid_tail_magic",
    "recalculate_nissan_xml_checksums",
    "recalculate_tcm_mpc555_checksums",
    "recalculate_vq_rom_checksums",
    "verify_crc16_f0b8",
    "verify_dual_sum16",
    "verify_nissan_xml_checksums",
    "verify_tcm_mpc555_checksums",
    "verify_vq_rom_checksums",
]
