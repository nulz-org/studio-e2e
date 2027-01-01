"""Stdlib virtual CAN body/ADAS, early Meter, BCM/IPDM SID 0x30, and HLL K-Line handlers."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

from .virtual_hitachi_ncs import encode_support_bitmap_bank

METER_EARLY_TX_CAN_ID, METER_EARLY_RX_CAN_ID = 0x75B, 0x77B
HVAC_TX_CAN_ID, HVAC_RX_CAN_ID = 0x744, 0x764
TPMS_TX_CAN_ID, TPMS_RX_CAN_ID = 0x758, 0x778
AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID = 0x74F, 0x76F
IKEY_TX_CAN_ID, IKEY_RX_CAN_ID = 0x74C, 0x76C
AFS_TX_CAN_ID, AFS_RX_CAN_ID = 0x75C, 0x77C
SONAR_TX_CAN_ID, SONAR_RX_CAN_ID = 0x74E, 0x76E
AVM_TX_CAN_ID, AVM_RX_CAN_ID = 0x775, 0x776
MULTI_AV_TX_CAN_ID, MULTI_AV_RX_CAN_ID = 0x747, 0x767
ICC_TX_CAN_ID, ICC_RX_CAN_ID = 0x75D, 0x77D
LASER_RADAR_TX_CAN_ID, LASER_RADAR_RX_CAN_ID = 0x723, 0x735
PRECRASH_SEATBELT_TX_CAN_ID, PRECRASH_SEATBELT_RX_CAN_ID = 0x754, 0x774
CONVERTIBLE_ROOF_TX_CAN_ID, CONVERTIBLE_ROOF_RX_CAN_ID = 0x74B, 0x76B

HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR = 0x71

_ROUTINE_IN_PROGRESS = 0x01
_ROUTINE_COMPLETE = 0x02

# Live V36 284B2-JK00A BCM captured 4-bank SID 0x30 bitmaps (bank 0x60 terminal, bit0=0).
_BCM_V36_BANKS: dict[int, bytes] = {
    0x00: bytes.fromhex("45E68A51"),
    0x20: bytes.fromhex("D4328269"),
    0x40: bytes.fromhex("280FE001"),
    0x60: bytes.fromhex("000003FA"),
}
_BCM_V36_LIDS: frozenset[int] = frozenset(
    {
        0x02,
        0x06,
        0x08,
        0x09,
        0x0A,
        0x0B,
        0x0E,
        0x0F,
        0x11,
        0x15,
        0x17,
        0x1A,
        0x1C,
        0x21,
        0x22,
        0x24,
        0x26,
        0x2B,
        0x2C,
        0x2F,
        0x31,
        0x37,
        0x3A,
        0x3B,
        0x3D,
        0x43,
        0x45,
        0x4D,
        0x4E,
        0x4F,
        0x50,
        0x51,
        0x52,
        0x53,
        0x77,
        0x78,
        0x79,
        0x7A,
        0x7B,
        0x7C,
        0x7D,
        0x7F,
    }
)
# Live V36 JA000 IPDM E/R bank 0x00 = 89 D2 00 00 (terminal): 0x01,0x05,0x08,0x09,0x0A,0x0C,0x0F.
_IPDM_JA000_LIDS: frozenset[int] = frozenset({0x01, 0x05, 0x08, 0x09, 0x0A, 0x0C, 0x0F})
_IPDM_FM_EV34_LIDS: frozenset[int] = _IPDM_JA000_LIDS | frozenset({0x03, 0x04, 0x07})

BODY_EXTRA_DIAG_MODULES: dict[str, tuple[int, int, bytes]] = {
    "meter_early": (METER_EARLY_TX_CAN_ID, METER_EARLY_RX_CAN_ID, b"24810JK100"),
    "hvac": (HVAC_TX_CAN_ID, HVAC_RX_CAN_ID, b"27760JK00A"),
    "tpms": (TPMS_TX_CAN_ID, TPMS_RX_CAN_ID, b"284B1TP00A"),
    "auto_drive_pos": (AUTO_DRIVE_POS_TX_CAN_ID, AUTO_DRIVE_POS_RX_CAN_ID, b"28565JK00A"),
    "ikey": (IKEY_TX_CAN_ID, IKEY_RX_CAN_ID, b"285E3JK00A"),
    "afs": (AFS_TX_CAN_ID, AFS_RX_CAN_ID, b"26055JK00A"),
    "sonar": (SONAR_TX_CAN_ID, SONAR_RX_CAN_ID, b"25990JK00A"),
    "avm": (AVM_TX_CAN_ID, AVM_RX_CAN_ID, b"284A1JK00A"),
    "multi_av": (MULTI_AV_TX_CAN_ID, MULTI_AV_RX_CAN_ID, b"25915JK00A"),
    "icc": (ICC_TX_CAN_ID, ICC_RX_CAN_ID, b"28437JK00A"),
    "laser_radar": (LASER_RADAR_TX_CAN_ID, LASER_RADAR_RX_CAN_ID, b"28438JK00A"),
    "precrash_seatbelt": (PRECRASH_SEATBELT_TX_CAN_ID, PRECRASH_SEATBELT_RX_CAN_ID, b"28590JK00A"),
    "convertible_roof": (CONVERTIBLE_ROOF_TX_CAN_ID, CONVERTIBLE_ROOF_RX_CAN_ID, b"28585JK00A"),
}

BODY_MODULE_ALIASES: dict[str, str] = {
    "meter_early": "meter_early",
    "nissan.vq.meter_early": "meter_early",
    "hvac": "hvac",
    "nissan.vq.hvac": "hvac",
    "tpms": "tpms",
    "nissan.vq.tpms": "tpms",
    "auto_drive_pos": "auto_drive_pos",
    "nissan.vq.auto_drive_pos": "auto_drive_pos",
    "ikey": "ikey",
    "nissan.vq.ikey": "ikey",
    "afs": "afs",
    "nissan.vq.afs": "afs",
    "headlamp_levelizer": "headlamp_levelizer",
    "nissan.vq.headlamp_levelizer": "headlamp_levelizer",
    "sonar": "sonar",
    "nissan.vq.sonar": "sonar",
    "avm": "avm",
    "nissan.vq.avm": "avm",
    "multi_av": "multi_av",
    "nissan.vq.multi_av": "multi_av",
    "icc": "icc",
    "nissan.vq.icc": "icc",
    "laser_radar": "laser_radar",
    "nissan.vq.laser_radar": "laser_radar",
    "precrash_seatbelt": "precrash_seatbelt",
    "nissan.vq.precrash_seatbelt": "precrash_seatbelt",
    "convertible_roof": "convertible_roof",
    "nissan.vq.convertible_roof": "convertible_roof",
}

DEFAULT_ECU_ID_2183: dict[str, bytes] = {
    "meter_early": b"\x00\x0127760-JK100\x00",
    "bcm": b"\x00\x01284B2-JK00A\x00",
    "ipdm": b"\x00\x01284B7-JA000\x00",
    "hvac": b"\x00\x0127760-JK00A\x00",
    "tpms": b"\x00\x01284B1-TP00A\x00",
    "auto_drive_pos": b"\x00\x0128565-JK00A\x00",
    "ikey": b"\x00\x01285E3-JK00A\x00",
    "afs": b"\x00\x0126055-JK00A\x00",
    "sonar": b"\x00\x0125990-JK00A\x00",
    "avm": b"\x00\x01284A1-JK00A\x00",
    "multi_av": b"\x00\x0125915-JK00A\x00",
    "icc": b"\x00\x0128437-JK00A\x00",
    "laser_radar": b"\x00\x0128438-JK00A\x00",
    "precrash_seatbelt": b"\x00\x0128590-JK00A\x00",
    "convertible_roof": b"\x00\x0128585-JK00A\x00",
}

_HVAC_DIDS: dict[int, bytes] = {
    0x4008: bytes((64,)),  # 24 degC
    0x400D: bytes((62,)),  # 22 degC
    0x400F: bytes((46,)),  # 6 degC
    0x4014: bytes((50,)),  # 50 %
    0x4015: bytes((1,)),  # compressor_req = 1
    0xD001: bytes((138,)),  # 13.8 V
    0xF467: bytes((128,)),  # 88 degC
}

_TPMS_DIDS: dict[int, bytes] = {
    0x0200: struct.pack(">H", 6000),  # 60.00 km/h
    0x0201: bytes((135,)),  # 232.2 kPa
    0x0202: bytes((136,)),  # 233.92 kPa
    0x0203: bytes((134,)),  # 230.48 kPa
    0x0204: bytes((135,)),  # 232.2 kPa
    0x0224: bytes((58,)),  # 28 degC
    0x1510: bytes.fromhex("112233445566778899AABBCCDDEEFF00"),
    0x1608: bytes((1,)),
}

_ADP_DIDS: dict[int, bytes] = {
    0x0140: bytes((1,)),
    0x0141: bytes((1,)),
    0x0501: bytes((0x80,)),  # bit7 = 1
    0x0502: bytes((0x80,)),  # bit7 = 1
    0xF100: bytes((230,)),  # 13.80 V
    0xF102: struct.pack(">H", 0),
}

_IKEY_DIDS: dict[int, bytes] = {
    0x1210: bytes((1,)),
    0x1217: bytes((1,)),
    0x1401: bytes((1,)),
    0x1402: bytes((1,)),
    0x1404: bytes((1,)),
}

_AFS_DIDS: dict[int, bytes] = {
    0x1100: bytes((1,)),
    0xA000: struct.pack(">H", 4500),  # 45.00 km/h
    0xA002: bytes((1,)),
    0xA003: struct.pack(">H", 10950),  # +15.0 deg
    0xA100: struct.pack(">H", 32050),  # +5.0 deg
    0xA101: struct.pack(">H", 32050),  # +5.0 deg
    0xA102: struct.pack(">H", 32050),
    0xA103: struct.pack(">H", 32050),
}

_SONAR_DIDS: dict[int, bytes] = {
    0x2008: bytes((2,)),
    0x2031: bytes((138,)),  # 13.8 V
    0x2032: bytes((80,)),  # 8.0 V
    0x2033: bytes((1,)),
    0x2035: bytes((45,)),  # 45 cm
    0x2036: bytes((120,)),  # 120 cm
    0x2042: bytes((1,)),
}

HLL_KLINE_DIDS: dict[int, bytes] = {
    0x1101: bytes((1,)),
    0x1103: bytes((2,)),
}


@dataclass(frozen=True)
class _BodyCanSpec:
    dids: dict[int, bytes]
    io_lids: frozenset[int]
    routine_rids: frozenset[int]
    ws_lids: frozenset[int]
    has_sid32: bool = True
    uds_routine_rids: frozenset[int] = frozenset()


_BODY_CAN_SPECS: dict[str, _BodyCanSpec] = {
    "hvac": _BodyCanSpec(
        dids=_HVAC_DIDS,
        io_lids=frozenset({0x01, 0x02}),
        routine_rids=frozenset({0x03}),
        ws_lids=frozenset({0x01, 0x02, 0x03}),
        has_sid32=False,
    ),
    "tpms": _BodyCanSpec(
        dids=_TPMS_DIDS,
        io_lids=frozenset({0x03, 0x05}),
        routine_rids=frozenset({0x11}),
        ws_lids=frozenset(),
    ),
    "auto_drive_pos": _BodyCanSpec(
        dids=_ADP_DIDS,
        io_lids=frozenset({0x01, 0x02, 0x03, 0x04, 0x05, 0x06}),
        routine_rids=frozenset(),
        ws_lids=frozenset({0x01, 0x02, 0x03}),
        uds_routine_rids=frozenset({0x0402}),
    ),
    "ikey": _BodyCanSpec(
        dids=_IKEY_DIDS,
        io_lids=frozenset({0x02, 0x03, 0x04, 0x05, 0x06, 0x0C, 0x10}),
        routine_rids=frozenset(),
        ws_lids=frozenset(),
    ),
    "afs": _BodyCanSpec(
        dids=_AFS_DIDS,
        io_lids=frozenset({0x10, 0x11, 0x12}),
        routine_rids=frozenset({0x02, 0x03}),
        ws_lids=frozenset(),
    ),
    "sonar": _BodyCanSpec(
        dids=_SONAR_DIDS,
        io_lids=frozenset(),
        routine_rids=frozenset(),
        ws_lids=frozenset(),
    ),
    "avm": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
    "multi_av": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
    "icc": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
    "laser_radar": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
    "precrash_seatbelt": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
    "convertible_roof": _BodyCanSpec(
        dids={}, io_lids=frozenset(), routine_rids=frozenset(), ws_lids=frozenset()
    ),
}


def _bcm_ipdm_supported_lids(mod: Any) -> set[int]:
    if mod.name == "bcm":
        profile = mod.bcm_ipdm_profile or "v36_284b2"
        base = set(_BCM_V36_LIDS)
        if profile == "renault_conflict":
            base.add(0x01)
        elif profile == "missing_sig":
            base.discard(0x45)
        return base - set(mod.disabled_lids)
    profile = mod.bcm_ipdm_profile or "v36_ja000"
    if profile == "fm_ev34":
        base = set(_IPDM_FM_EV34_LIDS)
    elif profile == "post_fm_conflict":
        base = set(_IPDM_JA000_LIDS) | {0x06}
    elif profile == "high_lid_conflict":
        base = set(_IPDM_JA000_LIDS) | {0x21}
    else:
        base = set(_IPDM_JA000_LIDS)
    return base - set(mod.disabled_lids)


def _handle_bcm_ipdm_sid30(mod: Any, pdu: bytes) -> bytes:
    if mod.s3_nrc80_once:
        mod.s3_nrc80_once = False
        mod.session = 0x81
        return b"\x7f\x30\x80"
    if mod.enforce_c0_nrc80 and mod.session not in (0xC0, 0xFB):
        return b"\x7f\x30\x80"
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60, 0x80):
        return _handle_bcm_ipdm_bitmap(mod, pdu[1])
    if len(pdu) < 3:
        return b"\x7f\x30\x13"
    lid, opt = pdu[1], pdu[2]
    if lid not in _bcm_ipdm_supported_lids(mod):
        return b"\x7f\x30\x31"
    resp = b"\x7f\x30\x12"
    if opt == 0x11:
        dialect = mod.stop_dialect or "spec_b"
        if dialect == "spec_b":
            resp = b"\x70" + pdu[1:] if len(pdu) == 4 and pdu[3] == 0x00 else b"\x7f\x30\x13"
        elif dialect == "spec_a_no_trailer":
            resp = b"\x7f\x30\x13" if len(pdu) > 3 else b"\x70" + pdu[1:]
    elif opt == 0x20 and len(pdu) == 4:
        resp = b"\x70" + pdu[1:]
    return resp


def _handle_bcm_ipdm_bitmap(mod: Any, base: int) -> bytes:
    if mod.reject_bitmap_bank0 and base == 0x00:
        return b"\x7f\x30\x11"
    if base == 0x80:
        return b"\x7f\x30\x12"
    if (
        mod.name == "bcm"
        and (mod.bcm_ipdm_profile or "v36_284b2") == "v36_284b2"
        and not mod.disabled_lids
    ):
        return bytes((0x70, base)) + _BCM_V36_BANKS[base]
    lids = _bcm_ipdm_supported_lids(mod)
    has_next = any(item > base + 31 for item in lids) or (
        mod.force_bitmap_continuation and base == 0x00
    )
    return bytes((0x70, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)


def _body_io_lids(mod: Any, spec: _BodyCanSpec) -> set[int]:
    lids = set(spec.io_lids)
    if mod.name == "afs" and mod.spec_mode == "spec_a":
        lids |= {0x01, 0x13}
    return lids - set(mod.disabled_lids)


def _body_routine_rids(mod: Any, spec: _BodyCanSpec) -> set[int]:
    rids: set[int]
    if mod.name == "tpms":
        rids = {0x01} if mod.spec_mode == "spec_a" else {0x11}
    elif mod.name == "afs":
        rids = set() if mod.spec_mode == "spec_a" else {0x02, 0x03}
    else:
        rids = set(spec.routine_rids)
    return {rid for rid in rids if rid not in mod.disabled_rids}


def _handle_body_sid30(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    lids = _body_io_lids(mod, spec)
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        if mod.reject_bitmap_bank0 and pdu[1] == 0x00:
            return b"\x7f\x30\x11"
        base = pdu[1]
        has_next = any(item > base + 31 for item in lids)
        return bytes((0x70, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)
    lid = pdu[1]
    if lid not in lids:
        return b"\x7f\x30\x31"
    if len(pdu) >= 3 and pdu[2] == 0x11 and mod.reject_stop_trailer and len(pdu) > 3:
        return b"\x7f\x30\x13"
    # AFS SpecA dual-adjust uses SID 0x30 0x01 / 0x13 with sub=0x00/0x01/0x11.
    resp = b"\x70" + pdu[1:]
    if mod.name == "afs" and lid in (0x01, 0x13) and len(pdu) >= 3:
        if pdu[2] == 0x00:
            mod.active_routines.add(lid)
            resp = bytes((0x70, lid, _ROUTINE_IN_PROGRESS))
        elif pdu[2] == 0x01:
            mod.active_routines.discard(lid)
            resp = bytes((0x70, lid, _ROUTINE_COMPLETE))
        elif pdu[2] == 0x11:
            mod.active_routines.discard(lid)
            resp = bytes((0x70, lid, 0x00))
    return resp


def _handle_body_uds_sid31(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    sub = pdu[1]
    rid16 = (pdu[2] << 8) | pdu[3]
    if rid16 not in spec.uds_routine_rids or rid16 in mod.disabled_rids:
        return b"\x7f\x31\x31"
    if sub == 0x01:
        mod.active_uds_routines.add(rid16)
        return bytes((0x71, 0x01, pdu[2], pdu[3], _ROUTINE_IN_PROGRESS))
    if sub == 0x03:
        mod.active_uds_routines.discard(rid16)
        return bytes((0x71, 0x03, pdu[2], pdu[3], _ROUTINE_COMPLETE))
    mod.active_uds_routines.discard(rid16)
    return bytes((0x71, 0x02, pdu[2], pdu[3], 0x00))


def _handle_body_sid31(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    if spec.uds_routine_rids and len(pdu) >= 4 and pdu[1] in (0x01, 0x02, 0x03):
        return _handle_body_uds_sid31(mod, spec, pdu)
    rids = _body_routine_rids(mod, spec)
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        if mod.reject_bitmap_bank0 and pdu[1] == 0x00:
            return b"\x7f\x31\x11"
        base = pdu[1]
        has_next = any(item > base + 31 for item in rids)
        return bytes((0x71, base)) + encode_support_bitmap_bank(base, rids, has_next=has_next)
    rid = pdu[1]
    if rid not in rids:
        return b"\x7f\x31\x31"
    sub = pdu[2] if len(pdu) >= 3 else 0x00
    resp = b"\x71" + pdu[1:]
    if sub == 0x00:
        mod.active_routines.add(rid)
        resp = bytes((0x71, rid, _ROUTINE_IN_PROGRESS))
    elif sub == 0x01:
        mod.active_routines.discard(rid)
        resp = bytes((0x71, rid, _ROUTINE_COMPLETE))
    return resp


def _handle_body_sid32(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    if not spec.has_sid32:
        return b"\x7f\x32\x11"
    rids = _body_routine_rids(mod, spec)
    rid = pdu[1]
    if rid not in rids:
        return b"\x7f\x32\x31"
    if mod.reject_stop_trailer and len(pdu) >= 3 and pdu[2] == 0x00:
        return b"\x7f\x32\x12"
    mod.active_routines.discard(rid)
    return bytes((0x72, rid, 0x00))


def _handle_body_sid3b(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    lids = set(spec.ws_lids) - set(mod.disabled_ws_lids)
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        if mod.reject_bitmap_bank0 and pdu[1] == 0x00:
            return b"\x7f\x3b\x11"
        base = pdu[1]
        has_next = any(item > base + 31 for item in lids)
        return bytes((0x7B, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)
    lid = pdu[1]
    if lid not in lids:
        return b"\x7f\x3b\x31"
    return b"\x7b" + pdu[1:]


def _handle_body_sid22(mod: Any, spec: _BodyCanSpec, pdu: bytes) -> bytes:
    did = (pdu[1] << 8) | pdu[2]
    if did in mod.omit_dids:
        return b"\x7f\x22\x31"
    raw = spec.dids.get(did)
    return bytes((0x62, pdu[1], pdu[2])) + raw if raw is not None else b"\x7f\x22\x31"


def handle_can_body_and_bcm_ipdm(mod: Any, pdu: bytes) -> bytes | None:
    """Handle ``21 83``, BCM/IPDM SID ``0x30``, and CAN body/ADAS diagnostic extensions."""
    if not pdu:
        return None
    sid = pdu[0]
    if sid == 0x21 and pdu == b"\x21\x83":
        raw_2183 = mod.ecu_id_2183 or DEFAULT_ECU_ID_2183.get(mod.name)
        return None if raw_2183 is None else b"\x61\x83" + raw_2183
    if mod.name in ("bcm", "ipdm") and sid == 0x30 and len(pdu) >= 2:
        return _handle_bcm_ipdm_sid30(mod, pdu)
    spec = _BODY_CAN_SPECS.get(mod.name)
    if spec is None:
        return None
    resp: bytes | None = None
    if sid == 0x22 and len(pdu) == 3:
        resp = _handle_body_sid22(mod, spec, pdu)
    elif sid == 0x30 and len(pdu) >= 2:
        resp = _handle_body_sid30(mod, spec, pdu)
    elif sid == 0x31 and len(pdu) >= 2:
        resp = _handle_body_sid31(mod, spec, pdu)
    elif sid == 0x32 and len(pdu) >= 2:
        resp = _handle_body_sid32(mod, spec, pdu)
    elif sid == 0x3B and len(pdu) >= 2:
        resp = _handle_body_sid3b(mod, spec, pdu)
    return resp


__all__ = [
    "AFS_RX_CAN_ID",
    "AFS_TX_CAN_ID",
    "AUTO_DRIVE_POS_RX_CAN_ID",
    "AUTO_DRIVE_POS_TX_CAN_ID",
    "AVM_RX_CAN_ID",
    "AVM_TX_CAN_ID",
    "BODY_EXTRA_DIAG_MODULES",
    "BODY_MODULE_ALIASES",
    "CONVERTIBLE_ROOF_RX_CAN_ID",
    "CONVERTIBLE_ROOF_TX_CAN_ID",
    "DEFAULT_ECU_ID_2183",
    "HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR",
    "HLL_KLINE_DIDS",
    "HVAC_RX_CAN_ID",
    "HVAC_TX_CAN_ID",
    "ICC_RX_CAN_ID",
    "ICC_TX_CAN_ID",
    "IKEY_RX_CAN_ID",
    "IKEY_TX_CAN_ID",
    "LASER_RADAR_RX_CAN_ID",
    "LASER_RADAR_TX_CAN_ID",
    "METER_EARLY_RX_CAN_ID",
    "METER_EARLY_TX_CAN_ID",
    "MULTI_AV_RX_CAN_ID",
    "MULTI_AV_TX_CAN_ID",
    "PRECRASH_SEATBELT_RX_CAN_ID",
    "PRECRASH_SEATBELT_TX_CAN_ID",
    "SONAR_RX_CAN_ID",
    "SONAR_TX_CAN_ID",
    "TPMS_RX_CAN_ID",
    "TPMS_TX_CAN_ID",
    "handle_can_body_and_bcm_ipdm",
]
