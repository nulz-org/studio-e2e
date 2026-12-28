"""Out-of-process VirtualECU simulator (pure Python stdlib, toolkit-free)."""

from __future__ import annotations

from .client import (
    VirtualEcuCanLink,
    VirtualEcuControlClient,
    VirtualEcuKlineLink,
    VirtualEcuProcess,
)
from .isotp import IsoTpEcuLink
from .protocol import LIVE_TUNING_RX_CAN_ID, LIVE_TUNING_TX_CAN_ID, VirtualEcuCore
from .rom_fixture import (
    DBC_TELEMETRY_CAN_ID,
    PERF_TELEMETRY_CAN_IDS,
    SYNTH_ROM_ID,
    SYNTH_ROM_SIZE,
    build_synthetic_dbc_text,
    build_synthetic_rom_image,
    build_synthetic_romraider_xml,
    encode_dbc_telemetry_frame,
    encode_perf_telemetry_frames,
)

__all__ = [
    "DBC_TELEMETRY_CAN_ID",
    "LIVE_TUNING_RX_CAN_ID",
    "LIVE_TUNING_TX_CAN_ID",
    "PERF_TELEMETRY_CAN_IDS",
    "SYNTH_ROM_ID",
    "SYNTH_ROM_SIZE",
    "IsoTpEcuLink",
    "VirtualEcuCanLink",
    "VirtualEcuControlClient",
    "VirtualEcuCore",
    "VirtualEcuKlineLink",
    "VirtualEcuProcess",
    "build_synthetic_dbc_text",
    "build_synthetic_rom_image",
    "build_synthetic_romraider_xml",
    "encode_dbc_telemetry_frame",
    "encode_perf_telemetry_frames",
]
