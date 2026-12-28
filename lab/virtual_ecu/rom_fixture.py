"""Deterministic 8 KiB synthetic ROM image, XML definition, and DBC fixture."""

from __future__ import annotations

import math
import struct

SYNTH_ROM_ID = "E2E_SYNTH_8K"
SYNTH_ROM_SIZE = 0x2000
SYNTH_ROM_ID_ADDR = 0x0010
SYNTH_CHECKSUM_FIELD_ADDR = 0x1FFE

RPM_AXIS_ADDR = 0x0120
THROTTLE_AXIS_ADDR = 0x0140
FUEL_MAIN_ADDR = 0x0200
FUEL_MAIN_MIRROR_ADDR = 0x0300
BOOST_TARGET_ADDR = 0x0240
BOOST_TARGET_MIRROR_ADDR = 0x0340
REV_LIMIT_ADDR = 0x0260
REV_LIMIT_MIRROR_ADDR = 0x0360
LAUNCH_ENABLE_ADDR = 0x0270
FEATURE_FLAGS_ADDR = 0x0274

DBC_TELEMETRY_CAN_ID = 0x200
PERF_TELEMETRY_CAN_IDS: tuple[int, ...] = (0x200, 0x201, 0x202, 0x203)

_RPM_BREAKPOINTS: tuple[int, ...] = (1000, 2500, 4000, 6000)
_THROTTLE_BREAKPOINTS_RAW: tuple[int, ...] = (100, 350, 700, 1000)
_FUEL_MAIN_RAW: tuple[int, ...] = (
    1470,
    1450,
    1420,
    1380,
    1440,
    1400,
    1350,
    1300,
    1360,
    1300,
    1240,
    1180,
    1280,
    1220,
    1160,
    1120,
)
_BOOST_TARGET_RAW: tuple[int, ...] = (1000, 1350, 1800, 1650)
_REV_LIMIT_RAW = 6800


def compute_sum16_be(data: bytes | bytearray, start: int = 0x0000, end: int = 0x1FFE) -> int:
    """Compute big-endian 16-bit word sum over ``[start, end)`` matching ``checksum_core``."""
    total = 0
    for offset in range(start, end, 2):
        total = (total + int.from_bytes(data[offset : offset + 2], "big")) & 0xFFFF
    return total


def _write_u16_seq(buf: bytearray, address: int, values: tuple[int, ...]) -> None:
    packed = struct.pack(f">{len(values)}H", *values)
    buf[address : address + len(packed)] = packed


def build_synthetic_rom_image() -> bytes:
    """Build a deterministic 8 KiB synthetic ROM image with valid sum16 checksum."""
    buf = bytearray(b"\xff" * SYNTH_ROM_SIZE)
    id_bytes = SYNTH_ROM_ID.encode("ascii")
    buf[SYNTH_ROM_ID_ADDR : SYNTH_ROM_ID_ADDR + len(id_bytes)] = id_bytes

    _write_u16_seq(buf, RPM_AXIS_ADDR, _RPM_BREAKPOINTS)
    _write_u16_seq(buf, THROTTLE_AXIS_ADDR, _THROTTLE_BREAKPOINTS_RAW)

    _write_u16_seq(buf, FUEL_MAIN_ADDR, _FUEL_MAIN_RAW)
    _write_u16_seq(buf, FUEL_MAIN_MIRROR_ADDR, _FUEL_MAIN_RAW)

    _write_u16_seq(buf, BOOST_TARGET_ADDR, _BOOST_TARGET_RAW)
    _write_u16_seq(buf, BOOST_TARGET_MIRROR_ADDR, _BOOST_TARGET_RAW)

    _write_u16_seq(buf, REV_LIMIT_ADDR, (_REV_LIMIT_RAW,))
    _write_u16_seq(buf, REV_LIMIT_MIRROR_ADDR, (_REV_LIMIT_RAW,))

    buf[LAUNCH_ENABLE_ADDR] = 0x00
    buf[FEATURE_FLAGS_ADDR] = 0x01

    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


def build_synthetic_romraider_xml() -> str:
    """Return a minimal valid RomRaider XML definition matching ``E2E_SYNTH_8K``."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<roms>\n"
        "  <rom>\n"
        "    <romid>\n"
        f"      <xmlid>{SYNTH_ROM_ID}</xmlid>\n"
        f"      <internalidaddress>{SYNTH_ROM_ID_ADDR:X}</internalidaddress>\n"
        f"      <internalidstring>{SYNTH_ROM_ID}</internalidstring>\n"
        f"      <ecuid>{SYNTH_ROM_ID}</ecuid>\n"
        "      <make>Nulz</make>\n"
        "      <model>VirtualECU</model>\n"
        "      <endian>big</endian>\n"
        f"      <filesize>{SYNTH_ROM_SIZE}</filesize>\n"
        "      <checksummodule>e2e_synth</checksummodule>\n"
        "    </romid>\n"
        '    <table name="Rev Limit" category="Limiters" type="1D" '
        f'storageaddress="0x{REV_LIMIT_ADDR:04X}" storagetype="uint16" '
        'endian="big" sizex="1" sizey="1">\n'
        '      <scaling units="RPM" expression="x" to_byte="x" format="0" '
        'fineincrement="50" coarseincrement="250" />\n'
        "    </table>\n"
        '    <table name="Target Boost" category="Boost" type="2D" '
        f'storageaddress="0x{BOOST_TARGET_ADDR:04X}" storagetype="uint16" '
        'endian="big" sizex="4">\n'
        '      <scaling units="kPa" expression="x*0.1" to_byte="x*10" format="0.0" '
        'fineincrement="1" coarseincrement="5" />\n'
        '      <table name="Engine RPM" type="X Axis" '
        f'storageaddress="0x{RPM_AXIS_ADDR:04X}" storagetype="uint16" '
        'endian="big" sizex="4">\n'
        '        <scaling units="RPM" expression="x" to_byte="x" format="0" />\n'
        "      </table>\n"
        "    </table>\n"
        "  </rom>\n"
        "</roms>\n"
    )


def build_synthetic_dbc_text() -> str:
    """Return a Vector DBC definition for CAN ID ``0x200`` telemetry broadcasts."""
    return (
        'VERSION ""\n'
        "\n"
        "NS_ :\n"
        "\tNS_DESC_\n"
        "\tCM_\n"
        "\tBA_DEF_\n"
        "\tBA_\n"
        "\tVAL_\n"
        "\tCAT_DEF_\n"
        "\tCAT_\n"
        "\tFILTER\n"
        "\tBA_DEF_DEF_\n"
        "\tEV_DATA_\n"
        "\tENVVAR_DATA_\n"
        "\tSGTYPE_\n"
        "\tSGTYPE_VAL_\n"
        "\tSIG_TYPE_REF_\n"
        "\tVAL_TABLE_\n"
        "\tSIG_GROUP_\n"
        "\tSIG_VALTYPE_\n"
        "\tSIG_MUL_VALTYPE_\n"
        "\tBO_TX_BU_\n"
        "\tBO_TX_SG_\n"
        "\tSG_MUL_VAL_\n"
        "\n"
        "BS_:\n"
        "\n"
        "BU_: ECU\n"
        "\n"
        f"BO_ {DBC_TELEMETRY_CAN_ID} TelemetryFrame: 8 ECU\n"
        ' SG_ engine_rpm : 0|16@1+ (0.25,0) [0|16383.75] "rpm" Vector__XXX\n'
        ' SG_ coolant_temp : 16|8@1+ (1,-40) [-40|215] "C" Vector__XXX\n'
        ' SG_ throttle_pos : 24|8@1+ (0.5,0) [0|100] "%" Vector__XXX\n'
        ' SG_ battery_voltage : 32|16@1+ (0.001,0) [0|65.535] "V" Vector__XXX\n'
    )


def encode_dbc_telemetry_frame(
    rpm: float = 2400.0,
    coolant_c: float = 88.0,
    throttle_pct: float = 35.0,
    vbat_v: float = 13.4,
) -> tuple[int, bytes]:
    """Encode telemetry values into an 8-byte little-endian frame for CAN ID ``0x200``."""
    raw_rpm = max(0, min(0xFFFF, round(rpm / 0.25)))
    raw_ect = max(0, min(0xFF, round(coolant_c + 40.0)))
    raw_tps = max(0, min(0xFF, round(throttle_pct / 0.5)))
    raw_vbat = max(0, min(0xFFFF, round(vbat_v / 0.001)))
    payload = struct.pack("<HBBHH", raw_rpm, raw_ect, raw_tps, raw_vbat, 0)
    return DBC_TELEMETRY_CAN_ID, payload


def encode_perf_telemetry_frames(
    tick: int,
    *,
    rpm: float = 2400.0,
    coolant_c: float = 88.0,
    throttle_pct: float = 35.0,
    vbat_v: float = 13.4,
) -> list[tuple[int, bytes]]:
    """Encode a 4-frame modulated telemetry cycle across CAN IDs ``0x200..0x203``."""
    phase = float(tick) * 0.05
    wave = math.sin(phase)
    wave2 = math.cos(phase * 0.7)

    mod_rpm = max(650.0, min(7800.0, rpm + 950.0 * wave))
    mod_ect = max(60.0, min(115.0, coolant_c + 2.5 * wave2))
    mod_tps = max(0.0, min(100.0, throttle_pct + 22.0 * wave))
    mod_vbat = max(11.5, min(15.0, vbat_v + 0.18 * wave2))

    vss_kmh = max(0.0, min(260.0, 62.0 + 38.0 * wave))
    load_pct = max(0.0, min(100.0, 48.0 + 30.0 * wave))
    afr = max(10.0, min(20.0, 14.2 - 1.4 * wave))
    timing_deg = max(-10.0, min(45.0, 18.0 + 8.0 * wave2))

    manifold_kpa = max(15.0, min(250.0, 78.0 + 36.0 * wave))
    iat_c = max(-20.0, min(90.0, 32.0 + 4.0 * wave2))
    oil_c = max(40.0, min(140.0, 92.0 + 3.0 * wave2))
    stft_pct = max(-25.0, min(25.0, 2.8 * wave))

    ltft_pct = max(-25.0, min(25.0, -1.1 + 0.4 * wave2))
    maf_gs = max(0.0, min(400.0, 42.0 + 28.0 * wave))
    boost_kpa = max(-100.0, min(200.0, manifold_kpa - 101.3))
    fuel_press_kpa = max(100.0, min(700.0, 350.0 + 20.0 * wave2))

    frame_200 = encode_dbc_telemetry_frame(
        rpm=mod_rpm,
        coolant_c=mod_ect,
        throttle_pct=mod_tps,
        vbat_v=mod_vbat,
    )
    frame_201 = (
        0x201,
        struct.pack(
            "<HHHH",
            max(0, min(0xFFFF, round(vss_kmh * 100.0))),
            max(0, min(0xFFFF, round(load_pct * 100.0))),
            max(0, min(0xFFFF, round(afr * 1000.0))),
            max(0, min(0xFFFF, round((timing_deg + 40.0) * 100.0))),
        ),
    )
    frame_202 = (
        0x202,
        struct.pack(
            "<HBBhH",
            max(0, min(0xFFFF, round(manifold_kpa * 100.0))),
            max(0, min(0xFF, round(iat_c + 40.0))),
            max(0, min(0xFF, round(oil_c + 40.0))),
            max(-32768, min(32767, round(stft_pct * 100.0))),
            tick & 0xFFFF,
        ),
    )
    frame_203 = (
        0x203,
        struct.pack(
            "<hHhH",
            max(-32768, min(32767, round(ltft_pct * 100.0))),
            max(0, min(0xFFFF, round(maf_gs * 100.0))),
            max(-32768, min(32767, round(boost_kpa * 100.0))),
            max(0, min(0xFFFF, round(fuel_press_kpa * 10.0))),
        ),
    )
    return [frame_200, frame_201, frame_202, frame_203]
