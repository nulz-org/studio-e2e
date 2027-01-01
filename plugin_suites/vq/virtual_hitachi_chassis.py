"""Stdlib virtual CAN and K-Line chassis ECU handlers for ``nulz.vq`` 1.20.0+ testing."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .virtual_hitachi_body import (
    HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR,
    HLL_KLINE_DIDS,
)
from .virtual_hitachi_ncs import encode_support_bitmap_bank

if TYPE_CHECKING:
    from collections.abc import Callable

AWD_TX_CAN_ID, AWD_RX_CAN_ID = 0x748, 0x768
FOUR_WAS_MAIN_TX_CAN_ID, FOUR_WAS_MAIN_RX_CAN_ID = 0x753, 0x773
FOUR_WAS_FRONT_TX_CAN_ID, FOUR_WAS_FRONT_RX_CAN_ID = 0x701, 0x721
EPS_TX_CAN_ID, EPS_RX_CAN_ID = 0x742, 0x762

AWD_KLINE_TARGET_ADDR = 0x22
ABS_KLINE_TARGET_ADDR = 0x28

_ROUTINE_IN_PROGRESS = 0x01
_ROUTINE_COMPLETE = 0x02

_AWD_CAN_DIDS: dict[int, bytes] = {
    0x1101: bytes((115,)),  # 13.80 V
    0x1102: bytes((50,)),  # 25.0 %
    0x1103: bytes((55,)),  # 1.10 A
    0x1201: struct.pack(">H", round(60.0 * 256)),
    0x1202: struct.pack(">H", round(60.5 * 256)),
    0x1203: struct.pack(">H", round(59.5 * 256)),
    0x1204: struct.pack(">H", round(60.0 * 256)),
    0x1205: struct.pack(">H", round(12.5 * 256)),
    0x1207: struct.pack(">H", round(15.0 * 256)),
    0x1304: bytes((0,)),
    0x130A: bytes((1,)),
}

_ABS_COMMON_DID_VALUES: dict[int, bytes] = {
    0x1101: bytes((0x01,)),
    0x1102: bytes((60,)),  # FL 60 km/h
    0x1103: bytes((61,)),  # FR 61 km/h
    0x1104: bytes((59,)),  # RL 59 km/h
    0x1105: bytes((60,)),  # RR 60 km/h
    0x1117: struct.pack(">b", 5),  # 0.95 m/s2
    0x111A: bytes((128,)),  # 0.00 G
    0x1208: struct.pack(">h", 150),  # 15.0 deg
    0x1209: struct.pack(">h", 20),  # 6.51 bar
    0x1210: struct.pack(">h", 10),  # 2.715 deg/s
    0x1303: bytes((0x02,)),  # stop_lamp_sw = 1
    0x1306: bytes((0x08,)),  # vdc_signal = 1
}

_ABS_CAN_DIDS: dict[int, bytes] = {
    **_ABS_COMMON_DID_VALUES,
    0x1216: struct.pack(">h", 18),
    0x1217: struct.pack(">h", 19),
    0x1218: struct.pack(">h", 14),
    0x1219: struct.pack(">h", 15),
}

_AWD_KLINE_DIDS: dict[int, bytes] = {
    0x1101: bytes((0x01,)),
    0x1106: bytes((115,)),
    0x1110: bytes((45,)),  # 0.90 A
    0x1202: struct.pack(">H", round(58.0 * 256)),
    0x1203: struct.pack(">H", round(58.5 * 256)),
    0x1204: struct.pack(">H", round(57.5 * 256)),
    0x1205: struct.pack(">H", round(58.0 * 256)),
    0x1206: struct.pack(">H", round(10.0 * 256)),
}


@dataclass(frozen=True)
class _CanModuleSpec:
    banks: tuple[int, ...]
    dids: dict[int, bytes]
    io_lids: frozenset[int]
    routine_rids: frozenset[int]


_CAN_MODULE_SPECS: dict[str, _CanModuleSpec] = {
    "awd": _CanModuleSpec(
        banks=(0x1100, 0x1200, 0x1300),
        dids=_AWD_CAN_DIDS,
        io_lids=frozenset({0x01}),
        routine_rids=frozenset({0x04}),
    ),
    "abs": _CanModuleSpec(
        banks=(0x1100, 0x1120, 0x1200, 0x1300),
        dids=_ABS_CAN_DIDS,
        io_lids=frozenset({0x16, 0x1C}),
        routine_rids=frozenset({0x23}),
    ),
    "tcm_can": _CanModuleSpec(
        banks=(),
        dids={},
        io_lids=frozenset(),
        routine_rids=frozenset({0x01}),
    ),
    "4was_main": _CanModuleSpec(
        banks=(),
        dids={},
        io_lids=frozenset({0x01}),
        routine_rids=frozenset(),
    ),
    "4was_front": _CanModuleSpec(
        banks=(),
        dids={},
        io_lids=frozenset(),
        routine_rids=frozenset(),
    ),
    "eps": _CanModuleSpec(
        banks=(),
        dids={},
        io_lids=frozenset({0x16}),
        routine_rids=frozenset({0x01}),
    ),
}


def _handle_can_sid22(mod: Any, spec: _CanModuleSpec, pdu: bytes) -> bytes:
    did = (pdu[1] << 8) | pdu[2]
    active_dids = {k: v for k, v in spec.dids.items() if k not in mod.omit_dids}
    if did in spec.banks:
        has_next = (did + 0x20) in spec.banks
        return bytes((0x62, pdu[1], pdu[2])) + encode_support_bitmap_bank(
            did, active_dids.keys(), has_next=has_next
        )
    raw = active_dids.get(did)
    return bytes((0x62, pdu[1], pdu[2])) + raw if raw is not None else b"\x7f\x22\x31"


def handle_can_chassis_extension(mod: Any, pdu: bytes) -> bytes | None:
    """Handle SID ``0x22``/``0x30``/``0x31``/``0x32`` extensions on CAN chassis modules."""
    spec = _CAN_MODULE_SPECS.get(mod.name)
    if spec is None or not pdu:
        return None
    sid = pdu[0]
    resp: bytes | None = None
    if sid == 0x22 and len(pdu) == 3:
        resp = _handle_can_sid22(mod, spec, pdu)
    elif sid == 0x30 and len(pdu) >= 2:
        resp = _handle_can_sid30(mod, spec, pdu)
    elif sid == 0x31 and len(pdu) >= 2:
        resp = _handle_can_sid31(mod, spec, pdu)
    elif sid == 0x32 and len(pdu) >= 2:
        resp = _handle_can_sid32(mod, spec, pdu)
    return resp


def _effective_io_lids(mod: Any, spec: _CanModuleSpec) -> set[int]:
    base: set[int] = (
        ({0x16} if mod.eps_spec_mode == "spec_b" else set())
        if mod.name == "eps"
        else set(spec.io_lids)
    )
    return {lid for lid in base if lid not in mod.disabled_lids}


def _effective_routine_rids(mod: Any, spec: _CanModuleSpec) -> set[int]:
    base: set[int] = (
        ({0x01} if mod.eps_spec_mode == "spec_a" else set())
        if mod.name == "eps"
        else set(spec.routine_rids)
    )
    return {rid for rid in base if rid not in mod.disabled_rids}


def _handle_can_sid30(mod: Any, spec: _CanModuleSpec, pdu: bytes) -> bytes:
    lids = _effective_io_lids(mod, spec)
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        if mod.reject_bitmap_bank0 and pdu[1] == 0x00:
            return b"\x7f\x30\x11"
        base = pdu[1]
        has_next = any(item > base + 31 for item in lids)
        return bytes((0x70, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)
    lid = pdu[1]
    if lid not in lids:
        return b"\x7f\x30\x31"
    if mod.name == "eps" and lid == 0x16 and len(pdu) >= 3:
        if pdu[2] == 0x00:
            mod.active_routines.add(0x16)
            return bytes((0x70, 0x16, _ROUTINE_IN_PROGRESS))
        if pdu[2] == 0x01:
            mod.active_routines.discard(0x16)
            return bytes((0x70, 0x16, _ROUTINE_COMPLETE))
    return b"\x70" + pdu[1:]


def _handle_can_sid31(mod: Any, spec: _CanModuleSpec, pdu: bytes) -> bytes:
    rids = _effective_routine_rids(mod, spec)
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
    if sub == 0x00:
        mod.active_routines.add(rid)
        return bytes((0x71, rid, _ROUTINE_IN_PROGRESS))
    if sub == 0x01:
        mod.active_routines.discard(rid)
        return bytes((0x71, rid, _ROUTINE_COMPLETE))
    return b"\x71" + pdu[1:]


def _handle_can_sid32(mod: Any, spec: _CanModuleSpec, pdu: bytes) -> bytes:
    rids = _effective_routine_rids(mod, spec)
    if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        base = pdu[1]
        has_next = any(item > base + 31 for item in rids)
        return bytes((0x72, base)) + encode_support_bitmap_bank(base, rids, has_next=has_next)
    rid = pdu[1]
    if rid not in rids:
        return b"\x7f\x32\x31"
    mod.active_routines.discard(rid)
    return bytes((0x72, rid, 0x00))


@dataclass
class VirtualKlineChassisModule:
    """Stateful K-Line PR_DDL2 chassis module (AWD ``0x22`` or ABS ``0x28``)."""

    name: str
    target_addr: int
    part_number: bytes
    bitmap_banks: tuple[int, ...]
    did_table: dict[int, bytes]
    io_lids: frozenset[int]
    write_lids: frozenset[int] = frozenset()
    read_lids: frozenset[int] = frozenset()
    absent: bool = False
    drop_0xac: bool = False
    reject_bitmap_bank0: bool = False
    disabled_lids: set[int] = field(default_factory=set)
    disabled_ws_lids: set[int] = field(default_factory=set)
    disabled_read_lids: set[int] = field(default_factory=set)
    omit_dids: set[int] = field(default_factory=set)
    dtcs: list[tuple[int, int]] = field(default_factory=list)
    clear_reject_pdus: dict[bytes, int] = field(default_factory=dict)
    monitor_dids: list[int] = field(default_factory=list)
    pdu_log: list[str] = field(default_factory=list)
    clear_pdu_log: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self.absent = False
        self.drop_0xac = False
        self.reject_bitmap_bank0 = False
        self.disabled_lids.clear()
        self.disabled_ws_lids.clear()
        self.disabled_read_lids.clear()
        self.omit_dids.clear()
        self.dtcs.clear()
        self.clear_reject_pdus.clear()
        self.monitor_dids.clear()
        self.pdu_log.clear()
        self.clear_pdu_log.clear()

    def handle_pdu(self, pdu: bytes, on_clear: Callable[[], None]) -> bytes | None:
        if self.absent or not pdu:
            return None
        self.pdu_log.append(pdu.hex().upper())
        sid = pdu[0]
        fixed = {0x81: b"\xc1\xef\x8f", 0x82: b"\xc2", 0x3E: b"\x7e"}
        if sid in fixed:
            return fixed[sid]
        if sid == 0xAC:
            return self._handle_sidac(pdu)
        if sid == 0x21 and len(pdu) >= 2 and pdu[1] == 0x81:
            return self._handle_sid21_81()
        if sid == 0x21 and len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60) and self.read_lids:
            return self._handle_sid21_bitmap(pdu[1])
        return self._handle_diag_pdu(sid, pdu, on_clear)

    def _handle_sid21_bitmap(self, base: int) -> bytes:
        if self.reject_bitmap_bank0 and base == 0x00:
            return b"\x7f\x21\x11"
        lids = set(self.read_lids) - set(self.disabled_read_lids)
        has_next = any(item > base + 31 for item in lids)
        return bytes((0x61, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)

    def _handle_diag_pdu(self, sid: int, pdu: bytes, on_clear: Callable[[], None]) -> bytes:
        resp: bytes | None = None
        if sid == 0x1A and len(pdu) >= 2:
            resp = b"\x5a\x81" + self.part_number if pdu[1] == 0x81 else bytes((0x5A, pdu[1], 1, 2))
        elif sid == 0xA3:
            buf = bytearray((len(self.dtcs) & 0xFF,))
            for code, status in self.dtcs:
                buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
            resp = b"\xe3" + bytes(buf)
        elif sid == 0x14 and len(pdu) in (3, 4):
            self.clear_pdu_log.append(pdu.hex().upper())
            rej = self.clear_reject_pdus.get(pdu)
            if rej is not None:
                resp = bytes((0x7F, 0x14, rej & 0xFF))
            else:
                self.dtcs.clear()
                on_clear()
                resp = b"\x54" + pdu[1:]
        elif sid == 0x22 and len(pdu) in (3, 5):
            resp = self._handle_sid22(pdu)
        elif sid == 0x30 and len(pdu) >= 2:
            resp = self._handle_sid30(pdu)
        elif sid == 0x3B and len(pdu) >= 2 and self.write_lids:
            resp = self._handle_sid3b(pdu)
        return bytes((0x7F, sid, 0x11)) if resp is None else resp

    def _active_dids(self) -> dict[int, bytes]:
        return {k: v for k, v in self.did_table.items() if k not in self.omit_dids}

    def _handle_sid22(self, pdu: bytes) -> bytes:
        did = (pdu[1] << 8) | pdu[2]
        active = self._active_dids()
        if len(pdu) == 3 and did in self.bitmap_banks:
            has_next = (did + 0x20) in self.bitmap_banks
            return bytes((0x62, pdu[1], pdu[2])) + encode_support_bitmap_bank(
                did, active.keys(), has_next=has_next
            )
        raw = active.get(did)
        if raw is None:
            return b"\x7f\x22\x31"
        return bytes((0x62, pdu[1], pdu[2])) + raw

    def _handle_sidac(self, pdu: bytes) -> bytes | None:
        if self.drop_0xac:
            return None
        if len(pdu) < 2 or pdu[1] != 0x81:
            return b"\x7f\xac\x12"
        dids: list[int] = []
        pos = 2
        while pos + 3 <= len(pdu):
            if pdu[pos] != 0x02:
                return b"\x7f\xac\x31"
            dids.append((pdu[pos + 1] << 8) | pdu[pos + 2])
            pos += 3
        self.monitor_dids = dids
        return b"\xec\x81"

    def _handle_sid21_81(self) -> bytes | None:
        if self.drop_0xac:
            return None
        if not self.monitor_dids:
            return b"\x7f\x21\x22"
        active = self._active_dids()
        buf = bytearray(b"\x61\x81")
        for did in self.monitor_dids:
            raw = active.get(did)
            if raw is None:
                return b"\x7f\x21\x31"
            buf.extend(raw)
        return bytes(buf)

    def _handle_sid30(self, pdu: bytes) -> bytes:
        lids = set(self.io_lids) - set(self.disabled_lids)
        if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
            if self.reject_bitmap_bank0 and pdu[1] == 0x00:
                return b"\x7f\x30\x11"
            base = pdu[1]
            has_next = any(item > base + 31 for item in lids)
            return bytes((0x70, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)
        if pdu[1] not in lids:
            return b"\x7f\x30\x31"
        return b"\x70" + pdu[1:]

    def _handle_sid3b(self, pdu: bytes) -> bytes:
        lids = set(self.write_lids) - set(self.disabled_ws_lids)
        if len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
            if self.reject_bitmap_bank0 and pdu[1] == 0x00:
                return b"\x7f\x3b\x11"
            base = pdu[1]
            has_next = any(item > base + 31 for item in lids)
            return bytes((0x7B, base)) + encode_support_bitmap_bank(base, lids, has_next=has_next)
        if pdu[1] not in lids:
            return b"\x7f\x3b\x31"
        return b"\x7b" + pdu[1:]


def build_kline_chassis_modules() -> dict[str, VirtualKlineChassisModule]:
    """Create default K-Line AWD (``0x22``), ABS (``0x28``), and HLL (``0x71``) modules."""
    return {
        "awd_kline": VirtualKlineChassisModule(
            name="awd_kline",
            target_addr=AWD_KLINE_TARGET_ADDR,
            part_number=b"41650JK500",
            bitmap_banks=(0x1100, 0x1200, 0x1300, 0x1600),
            did_table=dict(_AWD_KLINE_DIDS),
            io_lids=frozenset({0x01, 0x02}),
        ),
        "abs_kline": VirtualKlineChassisModule(
            name="abs_kline",
            target_addr=ABS_KLINE_TARGET_ADDR,
            part_number=b"47660JK500",
            bitmap_banks=(0x1100, 0x1120, 0x1200, 0x1300, 0x1600),
            did_table=dict(_ABS_COMMON_DID_VALUES),
            io_lids=frozenset({0x16, 0x1C, 0x1D, 0x1E}),
        ),
        "headlamp_levelizer": VirtualKlineChassisModule(
            name="headlamp_levelizer",
            target_addr=HEADLAMP_LEVELIZER_KLINE_TARGET_ADDR,
            part_number=b"53820JK00A",
            bitmap_banks=(0x1100,),
            did_table=dict(HLL_KLINE_DIDS),
            io_lids=frozenset({0x01}),
            write_lids=frozenset({0x01}),
            read_lids=frozenset({0x03}),
        ),
    }


__all__ = [
    "ABS_KLINE_TARGET_ADDR",
    "AWD_KLINE_TARGET_ADDR",
    "AWD_RX_CAN_ID",
    "AWD_TX_CAN_ID",
    "EPS_RX_CAN_ID",
    "EPS_TX_CAN_ID",
    "FOUR_WAS_FRONT_RX_CAN_ID",
    "FOUR_WAS_FRONT_TX_CAN_ID",
    "FOUR_WAS_MAIN_RX_CAN_ID",
    "FOUR_WAS_MAIN_TX_CAN_ID",
    "VirtualKlineChassisModule",
    "build_kline_chassis_modules",
    "handle_can_chassis_extension",
]
