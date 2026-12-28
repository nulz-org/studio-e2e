"""Deterministic 1 MiB synthetic ROM binary and large JSON definition fixture."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

from lab.virtual_ecu.rom_fixture import compute_sum16_be

if TYPE_CHECKING:
    from pathlib import Path

PERF_ROM_ID = "E2E_PERF_1M"
PERF_ROM_SIZE = 0x100000  # 1 MiB
PERF_ROM_ID_ADDR = 0x0010
PERF_CHECKSUM_FIELD_ADDR = PERF_ROM_SIZE - 2

_RPM_AXIS_ADDR = 0x0100
_LOAD_AXIS_ADDR = 0x0140
_TABLE_3D_BASE = 0x0400
_TABLE_3D_MIRROR_BASE = 0x10400
_TABLE_2D_BASE = 0x20400
_TABLE_1D_BASE = 0x24000
_BITWISE_BASE = 0x26000

_NUM_3D_TABLES = 42
_NUM_2D_TABLES = 40
_NUM_1D_TABLES = 40
_NUM_BITWISE_TABLES = 18  # 18 * 8 bits = 144 bitwise/DTC entries

_CATEGORIES_3D: tuple[str, ...] = (
    "Fuel",
    "Ignition",
    "Boost",
    "Cam Timing",
    "Torque",
    "Airflow",
)
_GENERAL_DTC_CODES: tuple[str, ...] = (
    "P0101 MAF Range",
    "P0134 O2 Sensor B1S1",
    "P0171 System Too Lean B1",
    "P0300 Random Misfire",
    "P0327 Knock Sensor Low",
    "P0340 Camshaft Position Sensor",
    "P0401 EGR Flow Insufficient",
    "P0455 EVAP Gross Leak",
)
_CATALYST_DTC_CODES: tuple[str, ...] = (
    "P0101 MAF Range",
    "P0134 O2 Sensor B1S1",
    "P0171 System Too Lean B1",
    "P0300 Random Misfire",
    "P0327 Knock Sensor Low",
    "P0420 Catalyst Efficiency B1",
    "P0430 Catalyst Efficiency B2",
    "P0455 EVAP Gross Leak",
)
_CATALYST_BANK_INDICES: frozenset[int] = frozenset({2, 7, 13})


def build_perf_1mb_rom_image() -> bytes:
    """Build a deterministic 1 MiB synthetic ROM with valid sum16 checksum."""
    buf = bytearray(b"\xff" * PERF_ROM_SIZE)
    id_bytes = PERF_ROM_ID.encode("ascii")
    buf[PERF_ROM_ID_ADDR : PERF_ROM_ID_ADDR + len(id_bytes)] = id_bytes

    rpm_axis = struct.pack(">16H", *(600 + idx * 450 for idx in range(16)))
    load_axis = struct.pack(">16H", *(100 + idx * 60 for idx in range(16)))
    buf[_RPM_AXIS_ADDR : _RPM_AXIS_ADDR + 32] = rpm_axis
    buf[_LOAD_AXIS_ADDR : _LOAD_AXIS_ADDR + 32] = load_axis

    for tbl_idx in range(_NUM_3D_TABLES):
        addr = _TABLE_3D_BASE + tbl_idx * 512
        mirror = _TABLE_3D_MIRROR_BASE + tbl_idx * 512
        cells = [
            1200 + ((tbl_idx * 17 + r * 23 + c * 11) % 600) for r in range(16) for c in range(16)
        ]
        packed = struct.pack(">256H", *cells)
        buf[addr : addr + 512] = packed
        buf[mirror : mirror + 512] = packed

    for tbl_idx in range(_NUM_2D_TABLES):
        addr = _TABLE_2D_BASE + tbl_idx * 32
        vals = [1000 + tbl_idx * 10 + i * 25 for i in range(16)]
        buf[addr : addr + 32] = struct.pack(">16H", *vals)

    for tbl_idx in range(_NUM_1D_TABLES):
        addr = _TABLE_1D_BASE + tbl_idx * 4
        struct.pack_into(">H", buf, addr, 6200 + tbl_idx * 15)

    for tbl_idx in range(_NUM_BITWISE_TABLES):
        buf[_BITWISE_BASE + tbl_idx] = 0xAA ^ (tbl_idx & 0xFF)

    checksum = compute_sum16_be(buf, 0x0000, PERF_CHECKSUM_FIELD_ADDR)
    struct.pack_into(">H", buf, PERF_CHECKSUM_FIELD_ADDR, checksum)
    return bytes(buf)


def build_perf_1mb_rom_defs() -> dict[str, Any]:
    """Build a JSON definition pack for ``E2E_PERF_1M`` with 140 tables and 144 DTC bits."""
    tables: list[dict[str, Any]] = []
    rpm_axis_def = {
        "kind": "rom",
        "address": _RPM_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 16,
        "name": "Engine RPM",
        "channel_key": "engine_rpm",
        "semantics": ["rpm"],
        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
    }
    load_axis_def = {
        "kind": "rom",
        "address": _LOAD_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 16,
        "name": "Engine Load",
        "channel_key": "engine_load_pct",
        "semantics": ["load"],
        "scaling": {"units": "%", "expression": "x*0.1", "to_raw": "x*10", "format": "0.0"},
    }

    for idx in range(_NUM_3D_TABLES):
        cat = _CATEGORIES_3D[idx % len(_CATEGORIES_3D)]
        tables.append(
            {
                "id": f"perf_3d_{idx:02d}",
                "name": f"{cat} Map 3D {idx + 1:02d}",
                "category": cat,
                "type": "3D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 16,
                "size_y": 16,
                "address": _TABLE_3D_BASE + idx * 512,
                "mirrors": [_TABLE_3D_MIRROR_BASE + idx * 512],
                "scaling": {
                    "units": "AFR" if cat == "Fuel" else "deg",
                    "expression": "x*0.01",
                    "to_raw": "x*100",
                    "format": "0.00",
                    "fine": 0.1,
                    "coarse": 0.5,
                },
                "x_axis": rpm_axis_def,
                "y_axis": load_axis_def,
            }
        )

    for idx in range(_NUM_2D_TABLES):
        cat = _CATEGORIES_3D[idx % len(_CATEGORIES_3D)]
        tables.append(
            {
                "id": f"perf_2d_{idx:02d}",
                "name": f"{cat} Curve 2D {idx + 1:02d}",
                "category": cat,
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 16,
                "size_y": 1,
                "address": _TABLE_2D_BASE + idx * 32,
                "scaling": {
                    "units": "kPa",
                    "expression": "x*0.1",
                    "to_raw": "x*10",
                    "format": "0.0",
                    "fine": 1.0,
                    "coarse": 5.0,
                },
                "x_axis": rpm_axis_def,
            }
        )

    tables.extend(
        {
            "id": f"perf_1d_{idx:02d}",
            "name": f"Limiter Scalar {idx + 1:02d}",
            "category": "Limiters",
            "type": "1D",
            "storage_type": "uint16",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "address": _TABLE_1D_BASE + idx * 4,
            "scaling": {
                "units": "RPM",
                "expression": "x",
                "to_raw": "x",
                "format": "0",
                "fine": 25.0,
                "coarse": 100.0,
            },
        }
        for idx in range(_NUM_1D_TABLES)
    )

    for idx in range(_NUM_BITWISE_TABLES):
        addr = _BITWISE_BASE + idx
        bank_codes = _CATALYST_DTC_CODES if idx in _CATALYST_BANK_INDICES else _GENERAL_DTC_CODES
        bits = [
            {
                "name": f"DTC {idx + 1:02d}.{bit} {bank_codes[bit]}",
                "position": bit,
                "address": addr,
                "description": (
                    f"Monitor enable flag for {bank_codes[bit]} bank group {idx + 1:02d}"
                ),
            }
            for bit in range(8)
        ]
        tables.append(
            {
                "id": f"perf_dtc_bank_{idx:02d}",
                "name": f"Diagnostic Monitor Bank {idx + 1:02d}",
                "category": "Diagnostics / DTC",
                "description": "Bitwise DTC monitor flags for performance regression fixture",
                "type": "BitwiseSwitch",
                "storage_type": "uint8",
                "size_x": 1,
                "size_y": 1,
                "address": addr,
                "bits": bits,
            }
        )

    return {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": PERF_ROM_ID,
                    "internal_id_address": PERF_ROM_ID_ADDR,
                    "internal_id_string": PERF_ROM_ID,
                    "file_size": PERF_ROM_SIZE,
                    "endian": "big",
                    "checksum_module": "e2e_synth",
                    "ecu_id": PERF_ROM_ID,
                    "make": "Nulz",
                    "model": "PerfBench1M",
                },
                "checksum_layout": {
                    "key": "e2e_perf_1m_sum16",
                    "rom_size": PERF_ROM_SIZE,
                    "recalculation_order": ["main_sum16"],
                    "sum16": [
                        {
                            "key": "main_sum16",
                            "field": PERF_CHECKSUM_FIELD_ADDR,
                            "start": 0,
                            "end": PERF_CHECKSUM_FIELD_ADDR,
                        }
                    ],
                },
                "tables": tables,
            }
        ],
    }


def write_perf_1mb_rom_fixture(dest_dir: Path) -> tuple[Path, Path]:
    """Write ``perf_1m.bin`` and ``perf_1m_defs.json`` into ``dest_dir``."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    rom_path = dest_dir / "perf_1m.bin"
    defs_path = dest_dir / "perf_1m_defs.json"
    rom_path.write_bytes(build_perf_1mb_rom_image())
    defs_path.write_text(
        json.dumps(build_perf_1mb_rom_defs(), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return rom_path, defs_path
