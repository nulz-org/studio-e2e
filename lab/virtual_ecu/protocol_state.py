"""Mutable internal state shared across VirtualECU protocol handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .rom_fixture import SYNTH_ROM_ID, build_synthetic_rom_image

DEFAULT_VIN = "NULZE2EVIRTUAL001"
DEFAULT_CAL_ID = "E2ESYNTHCAL00001"
DEFAULT_CVN = b"\xde\xad\xbe\xef"
DEFAULT_PART_NUMBER = "NULZ-E2E-ECU"
DEFAULT_HW_NUMBER = "HW-REV1"
DEFAULT_SW_VERSION = SYNTH_ROM_ID
DEFAULT_SEED = b"\x11\x22\x33\x44"
SEED_KEY_XOR = 0xA5
EEPROM_BASE_ADDRESS = 0x00100000
EEPROM_SIZE = 256


def default_eeprom() -> bytes:
    """Return a deterministic 256-byte default Serial EEPROM image."""
    return bytes((idx * 3 + 0x5A) & 0xFF for idx in range(EEPROM_SIZE))


@dataclass
class TransferState:
    """Active ISO 14229-1 0x34/0x36/0x37 download transfer."""

    address: int
    total_size: int
    expected_bsc: int = 1
    buffer: bytearray = field(default_factory=bytearray)


@dataclass
class VirtualEcuState:
    """In-memory state for a single VirtualECU instance."""

    rom: bytearray = field(default_factory=lambda: bytearray(build_synthetic_rom_image()))
    eeprom: bytearray = field(default_factory=lambda: bytearray(default_eeprom()))
    sw_version: str = DEFAULT_SW_VERSION
    cal_id: str = DEFAULT_CAL_ID
    part_number: str = DEFAULT_PART_NUMBER
    hw_number: str = DEFAULT_HW_NUMBER
    vin: str = DEFAULT_VIN
    rpm: float = 2400.0
    coolant_c: float = 88.0
    throttle_pct: float = 35.0
    vbat_v: float = 13.4
    vss_kmh: float = 60.0
    timing_deg: float = 12.5
    iat_c: float = 28.0

    obd_confirmed_dtcs: list[int] = field(default_factory=lambda: [0x0300, 0x0171])
    obd_pending_dtcs: list[int] = field(default_factory=lambda: [0x0420])
    obd_permanent_dtcs: list[int] = field(default_factory=list)
    obd_freeze_frame_dtc: int | None = 0x0300
    obd_freeze_frame_rpm: float = 2650.0
    obd_freeze_frame_coolant_c: float = 92.0
    obd_freeze_frame_vss_kmh: float = 72.0
    obd_freeze_frame_throttle_pct: float = 42.0

    uds_dtcs: list[tuple[int, int]] = field(
        default_factory=lambda: [(0x030012, 0x09), (0x017100, 0x08)]
    )
    uds_dtc_snapshots: dict[int, tuple[float, float]] = field(default_factory=dict)
    ssm_dtc_active: bool = True
    ssm_memory: dict[int, int] = field(default_factory=dict)
    live_ram_patches: dict[int, int] = field(default_factory=dict)

    diagnostic_session: int = 0x01
    security_unlocked: bool = False
    transfer: TransferState | None = None
    dirty_regions: list[tuple[int, int]] = field(default_factory=list)
    ecu_corrupted: bool = False
    in_bootloader: bool = False

    fail_multi_pid: bool = False
    nrc78_remaining: dict[int, int] = field(default_factory=dict)
    uds_nrc_overrides: dict[int, int] = field(default_factory=dict)
    fail_transfer_block: int | None = None

    tx_log: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, int] = field(
        default_factory=lambda: {
            "can_rx_frames": 0,
            "can_tx_frames": 0,
            "kline_requests": 0,
            "obd2_requests": 0,
            "uds_requests": 0,
            "ssm_requests": 0,
            "live_tuning_requests": 0,
            "live_tuning_writes": 0,
            "live_tuning_reverts": 0,
            "listen_only_rejected": 0,
            "nrc78_emitted": 0,
            "flash_writes_committed": 0,
            "eeprom_writes": 0,
            "ecu_resets": 0,
        }
    )

    def reset_session(self) -> None:
        """Reset diagnostic session, security lock, and active transfer."""
        self.diagnostic_session = 0x01
        self.security_unlocked = False
        self.transfer = None

    def mark_region_written(self, start: int, length: int) -> None:
        """Remove byte range ``[start, start + length)`` from pending dirty regions."""
        if not self.dirty_regions:
            return
        w_end = start + length
        remaining: list[tuple[int, int]] = []
        for r_start, r_end in self.dirty_regions:
            if w_end <= r_start or start >= r_end:
                remaining.append((r_start, r_end))
            else:
                if r_start < start:
                    remaining.append((r_start, start))
                if w_end < r_end:
                    remaining.append((w_end, r_end))
        self.dirty_regions = remaining
        if not self.dirty_regions:
            self.ecu_corrupted = False
