"""Standalone virtual Hitachi SH7058/SH7059 + MPC555 TCM simulator for VQ E2E suites."""

from __future__ import annotations

import re

from .virtual_hitachi_ecu import (
    ECM_RX_CAN_ID,
    ECM_TX_CAN_ID,
    TCM_KLINE_SOURCE_ADDR,
    TCM_KLINE_TARGET_ADDR,
    TCM_RX_CAN_ID,
    TCM_TX_CAN_ID,
    VQ_TELEMETRY_BASE_CAN_ID,
    VQ_TELEMETRY_PROTOCOL_VERSION,
    VQ_TELEMETRY_SCHEMA_CRC16,
    VirtualHitachiVqCore,
    VirtualHitachiVqState,
)
from .virtual_hitachi_server import VirtualHitachiServer
from .vq_rom_fixture import (
    MPC555_BLOCK_DESCRIPTOR_OFFSETS,
    MPC555_BOOT_END,
    MPC555_ROM_SIZE,
    SH7058_ROM_SIZE,
    SH7059_ROM_SIZE,
    TAIL_MAGIC,
    append_crc16_f0b8,
    bosch_mpc555_region_sums,
    bosch_mpc555_sum16,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    crc16_ccitt_reflected,
    crc16_xmodem,
    derive_key_27,
    feistel_decrypt,
    feistel_encrypt,
    recalculate_tcm_mpc555_checksums,
    recalculate_vq_rom_checksums,
    verify_crc16_f0b8,
    verify_dual_sum16,
    verify_tcm_mpc555_checksums,
    verify_vq_rom_checksums,
)

VQ_EXPECTED_DIAG_TARGETS: tuple[str, ...] = (
    "nissan.vq.ecm",
    "nissan.vq.tcm_can",
    "nissan.vq.awd",
    "nissan.vq.abs",
    "nissan.vq.meter",
    "nissan.vq.meter_early",
    "nissan.vq.bcm",
    "nissan.vq.ipdm",
    "nissan.vq.tcm_kline",
    "nissan.vq.awd_kline",
    "nissan.vq.abs_kline",
    "nissan.vq.4was_main",
    "nissan.vq.4was_front",
    "nissan.vq.eps",
    "nissan.vq.hvac",
    "nissan.vq.tpms",
    "nissan.vq.auto_drive_pos",
    "nissan.vq.ikey",
    "nissan.vq.afs",
    "nissan.vq.headlamp_levelizer",
    "nissan.vq.sonar",
    "nissan.vq.avm",
    "nissan.vq.multi_av",
    "nissan.vq.icc",
    "nissan.vq.laser_radar",
    "nissan.vq.precrash_seatbelt",
    "nissan.vq.convertible_roof",
)

_VQ_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(?P<pre>(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?$"
)


def assert_vq_version_at_least(raw: object, minimum: tuple[int, int, int]) -> None:
    """Validate nulz.vq SemVer 2.0.0: accept tag-driven dev '0.0.0' or release >= minimum."""
    assert isinstance(raw, str), f"Expected str nulz.vq SemVer, got {raw!r}"
    match = _VQ_SEMVER_RE.fullmatch(raw)
    assert match is not None, f"Expected valid nulz.vq SemVer, got {raw!r}"
    core = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if core == (0, 0, 0):
        assert raw == "0.0.0", f"Unexpected dev placeholder version: {raw!r}"
        return
    pre = match.group("pre")
    assert core > minimum or (core == minimum and pre is None), (
        f"Expected nulz.vq >= {'.'.join(map(str, minimum))}, got {raw!r}"
    )


__all__ = [
    "ECM_RX_CAN_ID",
    "ECM_TX_CAN_ID",
    "MPC555_BLOCK_DESCRIPTOR_OFFSETS",
    "MPC555_BOOT_END",
    "MPC555_ROM_SIZE",
    "SH7058_ROM_SIZE",
    "SH7059_ROM_SIZE",
    "TAIL_MAGIC",
    "TCM_KLINE_SOURCE_ADDR",
    "TCM_KLINE_TARGET_ADDR",
    "TCM_RX_CAN_ID",
    "TCM_TX_CAN_ID",
    "VQ_EXPECTED_DIAG_TARGETS",
    "VQ_TELEMETRY_BASE_CAN_ID",
    "VQ_TELEMETRY_PROTOCOL_VERSION",
    "VQ_TELEMETRY_SCHEMA_CRC16",
    "VirtualHitachiServer",
    "VirtualHitachiVqCore",
    "VirtualHitachiVqState",
    "append_crc16_f0b8",
    "assert_vq_version_at_least",
    "bosch_mpc555_region_sums",
    "bosch_mpc555_sum16",
    "build_tcm_mpc555_synthetic_rom",
    "build_vq_synthetic_rom",
    "crc16_ccitt_reflected",
    "crc16_xmodem",
    "derive_key_27",
    "feistel_decrypt",
    "feistel_encrypt",
    "recalculate_tcm_mpc555_checksums",
    "recalculate_vq_rom_checksums",
    "verify_crc16_f0b8",
    "verify_dual_sum16",
    "verify_tcm_mpc555_checksums",
    "verify_vq_rom_checksums",
]
