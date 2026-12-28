"""Opt-in CAN frame decoder provider for high-rate performance benchmarks."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

ENABLE_CAN_DECODER_ENV = "NULZ_E2E_ENABLE_CAN_DECODER"
PERF_CAN_DECODER_ID = "e2e.perf_can"
_HANDLED_CAN_IDS: frozenset[int] = frozenset({0x200, 0x201, 0x202, 0x203})


@dataclass(frozen=True)
class _PerfChannelDef:
    key: str
    label: str
    group: str
    unit: str
    digits: int = 2
    numeric: bool = True
    description: str = ""


_PERF_CHANNEL_DEFS: tuple[_PerfChannelDef, ...] = (
    _PerfChannelDef("engine_rpm", "Engine RPM", "Engine", "RPM", digits=0),
    _PerfChannelDef("coolant_temp_c", "Coolant Temp", "Temperatures", "C", digits=1),
    _PerfChannelDef("throttle_pct", "Throttle", "Engine", "%", digits=1),
    _PerfChannelDef("battery_v", "Battery Voltage", "Electrical", "V", digits=2),
    _PerfChannelDef("vehicle_speed_kmh", "Vehicle Speed", "Chassis", "km/h", digits=1),
    _PerfChannelDef("engine_load_pct", "Engine Load", "Engine", "%", digits=1),
    _PerfChannelDef("afr", "Air-Fuel Ratio", "Fuel", "AFR", digits=2),
    _PerfChannelDef("ignition_timing_deg", "Ignition Timing", "Ignition", "deg", digits=1),
    _PerfChannelDef("manifold_kpa", "Manifold Pressure", "Airflow", "kPa", digits=1),
    _PerfChannelDef("intake_air_temp_c", "Intake Air Temp", "Temperatures", "C", digits=1),
    _PerfChannelDef("oil_temp_c", "Oil Temp", "Temperatures", "C", digits=1),
    _PerfChannelDef("stft_pct", "Short-Term Fuel Trim", "Fuel", "%", digits=1),
    _PerfChannelDef("ltft_pct", "Long-Term Fuel Trim", "Fuel", "%", digits=1),
    _PerfChannelDef("maf_gs", "Mass Air Flow", "Airflow", "g/s", digits=2),
    _PerfChannelDef("boost_kpa", "Boost Pressure", "Airflow", "kPa", digits=1),
    _PerfChannelDef("fuel_pressure_kpa", "Fuel Pressure", "Fuel", "kPa", digits=1),
)


class E2EPerfCanDecoder:
    """Opt-in ``CanFrameDecoderProvider`` decoding VirtualECU ``0x200..0x203`` frames."""

    decoder_id: str = PERF_CAN_DECODER_ID
    display_name: str = "E2E Perf CAN Telemetry Decoder"
    priority: int = 50

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return not is_extended_id and int(can_id) in _HANDLED_CAN_IDS

    def channel_defs(self) -> tuple[_PerfChannelDef, ...]:
        return _PERF_CHANNEL_DEFS

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, Any] | None:
        del timestamp
        if is_extended_id or len(data) < 6:
            return None
        cid = int(can_id)
        if cid == 0x200:
            raw_rpm, raw_ect, raw_tps, raw_vbat = struct.unpack_from("<HBBH", data, 0)
            return {
                "engine_rpm": raw_rpm * 0.25,
                "coolant_temp_c": raw_ect - 40.0,
                "throttle_pct": raw_tps * 0.5,
                "battery_v": raw_vbat * 0.001,
            }
        if cid == 0x201 and len(data) >= 8:
            raw_vss, raw_load, raw_afr, raw_ign = struct.unpack_from("<HHHH", data, 0)
            return {
                "vehicle_speed_kmh": raw_vss * 0.01,
                "engine_load_pct": raw_load * 0.01,
                "afr": raw_afr * 0.001,
                "ignition_timing_deg": (raw_ign * 0.01) - 40.0,
            }
        if cid == 0x202 and len(data) >= 6:
            raw_map, raw_iat, raw_oil, raw_stft = struct.unpack_from("<HBBh", data, 0)
            return {
                "manifold_kpa": raw_map * 0.01,
                "intake_air_temp_c": raw_iat - 40.0,
                "oil_temp_c": raw_oil - 40.0,
                "stft_pct": raw_stft * 0.01,
            }
        if cid == 0x203 and len(data) >= 8:
            raw_ltft, raw_maf, raw_boost, raw_fp = struct.unpack_from("<hHhH", data, 0)
            return {
                "ltft_pct": raw_ltft * 0.01,
                "maf_gs": raw_maf * 0.01,
                "boost_kpa": raw_boost * 0.01,
                "fuel_pressure_kpa": raw_fp * 0.1,
            }
        return None


__all__ = ["ENABLE_CAN_DECODER_ENV", "PERF_CAN_DECODER_ID", "E2EPerfCanDecoder"]
