"""Standalone virtual Hitachi SH7058/SH7059 ECM + Nissan RE5R05A MPC555 TCM simulator.

Provides VQ CAN v3 broadcast telemetry (``0x6F0..0x6F8``), stock Nissan CAN frames,
ECM Nissan NCS / UDS + Hitachi low-ROM bootloader on ``0x7E0``/``0x7E8``, TCM CAN on
``0x7E1``/``0x7E9``, and TCM Bosch MPC555 K-Line KWP2000 (``0x18``/``0xF1``).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

from lab.virtual_ecu.isotp import IsoTpEcuLink

from .vq_rom_fixture import (
    CAL_END,
    CODE_START,
    EMBEDDED_ROM_ID_START,
    FEISTEL_KEY_OFFSET,
    LOW_ROM_END,
    SEC27_A_OFFSET,
    TAIL_MAGIC_FROM_END,
    TRANSFER_BLOCK_SIZE,
    VQ_CHECKSUM_LAYOUTS,
    build_tcm_mpc555_synthetic_rom,
    build_vq_synthetic_rom,
    derive_key_27,
    extract_ners_slot_c,
    feistel_decrypt,
    has_valid_boot_header_flags,
    has_valid_tail_magic,
    verify_crc16_f0b8,
    verify_dual_sum16,
)

ECM_TX_CAN_ID, ECM_RX_CAN_ID = 0x7E0, 0x7E8
TCM_TX_CAN_ID, TCM_RX_CAN_ID = 0x7E1, 0x7E9
VQ_TELEMETRY_BASE_CAN_ID = 0x6F0
VQ_TELEMETRY_PROTOCOL_VERSION = 3
VQ_TELEMETRY_SCHEMA_CRC16 = 0x94E7
TCM_KLINE_TARGET_ADDR, TCM_KLINE_SOURCE_ADDR = 0x18, 0xF1

_EEPROM_BASE_SH7058, _EEPROM_BASE_SH7059, _EEPROM_SIZE = 0xFFFE0000, 0xFFF50000, 0x1000
_DEFAULT_SEED = b"\x58\xf6\x05\x8c"
_DEFAULT_VIN = b"JN1CV64E88M000001"
_DEFAULT_TCM_PART = b"31036JK00A"
_DEFAULT_TCM_IDS: dict[int, bytes] = {
    0x80: _DEFAULT_TCM_PART,
    0x81: b"31036-JK00A",
    0x84: b"JK00A001",
}
_DEFAULT_TCM_NISSAN_ID = b"RE5R05A-MPC555"
_SELECTOR_TO_GEAR: dict[int, int] = {0x80: 1, 0x88: 2, 0x90: 3, 0x98: 4, 0xA0: 5}
_FLOAT_FIELDS: frozenset[str] = frozenset(
    {"rpm", "vbat_v", "coolant_c", "iat_c", "vehicle_speed_kmh", "maf_total_gs", "bfs_ms"}
) | frozenset(
    {"load_pct", "throttle_pct", "final_timing_deg", "afr_b1", "afr_b2", "knock_retard_deg"}
)
_INT_FIELDS: frozenset[str] = frozenset(
    {"alpha_n_flow", "request_flow", "active_map_index", "knock_count", "launch_phase", "gear_raw"}
)


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def _normalize_dtcs(items: object) -> list[tuple[int, int]]:
    if not isinstance(items, (list, tuple)):
        raise ValueError("DTC list must be a list or tuple")
    out: list[tuple[int, int]] = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool):
            out.append((item & 0xFFFF, 0x60))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((int(item[0]) & 0xFFFF, int(item[1]) & 0xFF))
        else:
            raise ValueError(f"invalid DTC entry: {item!r}")
    return out


def _encode_kwp_dtcs(dtcs: list[tuple[int, int]]) -> bytes:
    buf = bytearray((len(dtcs) & 0xFF,))
    for code, status in dtcs:
        buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
    return bytes(buf)


def _kwp_checksum(raw_no_cs: bytes) -> int:
    return sum(raw_no_cs) & 0xFF


def _encode_kwp_frame(payload: bytes, *, target: int, source: int) -> bytes:
    n = len(payload)
    hdr = (
        bytes((0x80 | n, target & 0xFF, source & 0xFF))
        if n <= 63
        else bytes((0x80, target & 0xFF, source & 0xFF, n & 0xFF))
    )
    body = hdr + payload
    return body + bytes((_kwp_checksum(body),))


def _decode_kwp_frame(raw: bytes) -> tuple[int | None, int | None, bytes] | None:
    result: tuple[int | None, int | None, bytes] | None = None
    if len(raw) >= 3:
        fmt, mode = raw[0], raw[0] & 0xC0
        idx = 3 if mode in (0x80, 0xC0) else 1
        if mode in (0x00, 0x80, 0xC0) and len(raw) >= idx + 2:
            target, source = (raw[1], raw[2]) if idx == 3 else (None, None)
            length = fmt & 0x3F
            if length == 0:
                length = raw[idx]
                idx += 1
            end = idx + length
            if length > 0 and len(raw) == end + 1 and raw[end] == _kwp_checksum(raw[:end]):
                result = (target, source, bytes(raw[idx:end]))
    return result


def _build_cal_id_record(cal_id: str) -> bytes:
    case_id = VQ_CHECKSUM_LAYOUTS[cal_id.strip().upper()].case_id.ljust(9, b"\x00")[:9]
    return bytes.fromhex("313233343501410604") + case_id + bytes.fromhex("000000000080")


def _new_stats() -> dict[str, int]:
    return {
        "can_rx_frames": 0,
        "can_tx_frames": 0,
        "kline_requests": 0,
        "broadcast_ticks": 0,
        "blocks_programmed": 0,
        "wdt_resets": 0,
        "dtc_clears": 0,
        "nrc_emitted": 0,
    }


@dataclass
class VirtualHitachiVqState:
    """Mutable telemetry, diagnostic, security, and memory state for VQ simulation."""

    cal_id: str = "JK08A"
    rom: bytearray = field(default_factory=lambda: bytearray(build_vq_synthetic_rom("JK08A")))
    eeprom: bytearray = field(default_factory=lambda: bytearray(b"\xaa" * _EEPROM_SIZE))
    tcm_rom: bytearray = field(default_factory=lambda: bytearray(build_tcm_mpc555_synthetic_rom()))
    vin: bytes = _DEFAULT_VIN
    tcm_part_number: bytes = _DEFAULT_TCM_PART
    seed_fixed: bytes = _DEFAULT_SEED
    seq8: int = 0
    rpm: float = 850.0
    vbat_v: float = 13.8
    coolant_c: float = 86.0
    iat_c: float = 28.0
    vehicle_speed_kmh: float = 0.0
    maf_total_gs: float = 4.2
    bfs_ms: float = 2.4
    load_pct: float = 28.0
    throttle_pct: float = 6.0
    final_timing_deg: float = 15.0
    afr_b1: float = 14.7
    afr_b2: float = 14.7
    alpha_n_flow: int = 32
    request_flow: int = 4096
    active_map_index: int = 0
    knock_count: int = 0
    knock_retard_deg: float = 0.0
    knock_high_det: bool = False
    launch_phase: int = 0
    gear_raw: int = 0x20
    ecm_dtcs: list[tuple[int, int]] = field(default_factory=list)
    tcm_can_dtcs: list[tuple[int, int]] = field(default_factory=list)
    tcm_kline_dtcs: list[tuple[int, int]] = field(default_factory=list)
    require_fb_for_clear: bool = False
    fail_crc_once: bool = False
    fail_verify: bool = False
    fail_verify_once: bool = False
    drop_74_02_once: bool = False
    ecm_session: int = 0x81
    in_bootloader: bool = False
    sec_unlocked_ners: bool = False
    pending_seed_sub: int | None = None
    erase_mode: int | None = None
    erase_complete_mask: int = 0
    last_write_addr: int | None = None
    sum16_verified: bool = False
    sum16_status: int = 0x00
    history_writes: list[bytes] = field(default_factory=list)
    tcm_can_session: int = 0x81
    tcm_kline_session: int = 0x81
    stats: dict[str, int] = field(default_factory=_new_stats)


def _encode_vq_frames(st: VirtualHitachiVqState) -> list[tuple[int, bytes]]:
    st.seq8 = (st.seq8 + 1) & 0xFF
    b, pack = VQ_TELEMETRY_BASE_CAN_ID, struct.pack
    rpm_raw = _clamp(st.rpm * 8.0, 0, 0xFFFE)
    vss_raw = _clamp(st.vehicle_speed_kmh * 100.0, 0, 0xFFFE)
    whl_raw = _clamp(st.vehicle_speed_kmh * 200.0, 0, 0xFFFE)
    gear = _SELECTOR_TO_GEAR.get(st.gear_raw, 1)
    app_raw = _clamp(st.throttle_pct * 8.0, 0, 1023)
    mil = 0x20 if st.ecm_dtcs else 0
    stft_zero = 25600  # (0.0 + 100.0) * 256
    cvtc_in, cvtc_ex = 148, 128  # 10.0 degCA and 0.0 degCA
    return [
        (
            b,
            pack(
                ">BHBBbh",
                st.seq8,
                _clamp(st.bfs_ms * 2048.0, 0, 0xFFFF),
                _clamp(st.load_pct / 0.78125, 0, 0xFF),
                _clamp(110.0 - st.final_timing_deg, 0, 0xFF),
                _clamp(st.final_timing_deg, -128, 127),
                _clamp(st.knock_retard_deg * 256.0, -32768, 32767),
            ),
        ),
        (
            b + 1,
            pack(
                ">HHBBBB",
                _clamp(st.maf_total_gs * 100.0, 0, 0xFFFF),
                _clamp(st.throttle_pct / 0.030773387235753676, 0, 0xFFFF),
                _clamp(st.throttle_pct / 0.39215686274509803, 0, 0xFF),
                0,
                _clamp(st.knock_count, 0, 0xFF),
                0x03 if st.knock_count > 0 else 0,
            ),
        ),
        (
            b + 2,
            pack(
                ">HHHBB",
                280,
                280,
                _clamp(st.request_flow, 0, 0xFFFF),
                0x40 if st.knock_high_det else 0,
                _clamp(st.launch_phase, 0, 0xFF),
            ),
        ),
        (
            b + 3,
            pack(
                ">HHHBB",
                _clamp(st.afr_b1 * 500.0, 0, 0xFFFF),
                _clamp(st.afr_b2 * 500.0, 0, 0xFFFF),
                16384,
                _clamp(st.alpha_n_flow, 0, 0xFF),
                _clamp(st.active_map_index, 0, 4),
            ),
        ),
        (b + 4, pack(">hhhh", 120, 118, 122, 119)),
        (b + 5, bytes((cvtc_in, cvtc_in, cvtc_in, 0x40, 0x40, cvtc_ex, cvtc_ex, cvtc_ex))),
        (b + 6, pack(">HHhh", 210, 210, stft_zero, stft_zero)),
        (
            b + 7,
            pack(
                ">BBBBhh",
                _clamp(st.iat_c + 50.0, 0, 0xFF),
                _clamp(st.coolant_c + 54.0, 0, 0xFF),
                _clamp(st.vbat_v / 0.08, 0, 0xFF),
                0,
                stft_zero,
                stft_zero,
            ),
        ),
        (b + 8, pack(">BH5x", VQ_TELEMETRY_PROTOCOL_VERSION, VQ_TELEMETRY_SCHEMA_CRC16)),
        (0x180, pack(">H3xHB", rpm_raw, (app_raw << 6) & 0xFFFF, 0)),
        (0x280, pack(">IHH", 0, vss_raw, 0)),
        (0x284, pack(">HHHH", whl_raw, whl_raw, vss_raw, 0)),
        (0x285, pack(">HHHH", whl_raw, whl_raw, 0, 0)),
        (0x421, bytes((st.gear_raw & 0xFF, 0, 0, 0, 0, 0, 0, 0))),
        (0x551, bytes((_clamp(st.coolant_c + 40.0, 0, 0xFF), 0, 0, mil, 0, 0x02, 0, 0))),
        (0x174, bytes((0, 0, 0, ((gear & 0x0F) << 4) | (gear & 0x0F), 0, 0, 0, 0))),
    ]


class VirtualHitachiVqCore:
    """Toolkit-free, stdlib-only simulator core for VQ ECM + TCM CAN and K-Line."""

    def __init__(self, *, cal_id: str = "JK08A") -> None:
        self._default_cal_id = cal_id.strip().upper()
        if self._default_cal_id not in VQ_CHECKSUM_LAYOUTS:
            supported = ", ".join(sorted(VQ_CHECKSUM_LAYOUTS))
            raise ValueError(f"unsupported cal_id {cal_id!r}; expected one of: {supported}")
        self._ecm_isotp = IsoTpEcuLink()
        self._tcm_isotp = IsoTpEcuLink()
        self.state = VirtualHitachiVqState(
            cal_id=self._default_cal_id,
            rom=bytearray(build_vq_synthetic_rom(self._default_cal_id)),
        )

    @property
    def vbat_v(self) -> float:
        return self.state.vbat_v

    @vbat_v.setter
    def vbat_v(self, value: float) -> None:
        self.state.vbat_v = float(value)

    def reset(self) -> None:
        """Reset ECM/TCM ROM, telemetry, DTCs, faults, and ISO-TP links."""
        self.state = VirtualHitachiVqState(
            cal_id=self._default_cal_id,
            rom=bytearray(build_vq_synthetic_rom(self._default_cal_id)),
        )
        self._ecm_isotp.reset()
        self._tcm_isotp.reset()

    def _power_on_reset(self) -> None:
        st = self.state
        st.stats["wdt_resets"] += 1
        st.ecm_session, st.sec_unlocked_ners, st.pending_seed_sub = 0x81, False, None
        st.erase_mode, st.erase_complete_mask, st.last_write_addr = None, 0, None
        st.sum16_verified, st.sum16_status = False, 0x00
        boot_ok = has_valid_boot_header_flags(st.rom)
        tail_ok = has_valid_tail_magic(st.rom)
        tail_erased = (st.rom[len(st.rom) - 0x80] & 1) != 0
        st.in_bootloader = not (boot_ok and (tail_ok or not tail_erased))

    def broadcast_frames(self) -> list[tuple[int, bytes]]:
        """Return VQ CAN v3 (``0x6F0..0x6F8``) and stock Nissan CAN broadcast frames."""
        self.state.stats["broadcast_ticks"] += 1
        return _encode_vq_frames(self.state)

    def _nrc(self, sid: int, nrc: int) -> bytes:
        self.state.stats["nrc_emitted"] += 1
        return bytes((0x7F, sid & 0xFF, nrc & 0xFF))

    @staticmethod
    def _tester_present(pdu: bytes) -> bytes | None:
        return (
            None
            if len(pdu) >= 2 and pdu[1] == 0x02
            else bytes((0x7E, pdu[1] if len(pdu) >= 2 else 0x01))
        )

    def _read_dtcs(self, dtcs: list[tuple[int, int]], pdu: bytes, min_len: int) -> bytes:
        valid = len(pdu) == 3 if min_len == 3 else len(pdu) >= min_len
        return (
            bytes((pdu[0] + 0x40,)) + _encode_kwp_dtcs(dtcs) if valid else self._nrc(pdu[0], 0x11)
        )

    def _clear_dtcs(self, dtcs: list[tuple[int, int]], pdu: bytes) -> bytes:
        if len(pdu) not in (3, 4):
            return self._nrc(0x14, 0x11)
        dtcs.clear()
        self.state.stats["dtc_clears"] += 1
        return b"\x54" + pdu[1:]

    def handle_can_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
    ) -> list[tuple[int, bytes]]:
        """Handle one tester CAN frame for ECM (``0x7E0``) or TCM (``0x7E1``)."""
        self.state.stats["can_rx_frames"] += 1
        if is_extended_id or is_remote_frame:
            return []
        route = {
            ECM_TX_CAN_ID: (self._ecm_isotp, ECM_RX_CAN_ID, self._dispatch_ecm_pdu),
            TCM_TX_CAN_ID: (self._tcm_isotp, TCM_RX_CAN_ID, self._dispatch_tcm_can_pdu),
        }.get(can_id)
        if route is None:
            return []
        link, resp_id, dispatcher = route
        emit_now, completed = link.feed_can_frame(data)
        out: list[tuple[int, bytes]] = [(resp_id, frame) for frame in emit_now]
        if completed is not None:
            resp_pdu = dispatcher(completed)
            if resp_pdu is not None:
                out.extend((resp_id, frame) for frame in link.start_response(resp_pdu))
        self.state.stats["can_tx_frames"] += len(out)
        return out

    def _dispatch_ecm_pdu(self, pdu: bytes) -> bytes | None:
        if not pdu:
            return None
        return (
            self._dispatch_ecm_bl(pdu) if self.state.in_bootloader else self._dispatch_ecm_app(pdu)
        )

    def _dispatch_ecm_app(self, pdu: bytes) -> bytes | None:
        sid, st = pdu[0], self.state
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2:
            resp = self._handle_ecm_app_session(pdu[1])
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and len(pdu) == 2:
            resp = self._handle_ecm_21(pdu[1])
        elif sid == 0x22 and len(pdu) == 3:
            resp = self._handle_ecm_22((pdu[1] << 8) | pdu[2])
        elif sid == 0x23 and len(pdu) == 7:
            resp = self._handle_ecm_23(pdu)
        elif sid == 0x17:
            resp = self._read_dtcs(st.ecm_dtcs, pdu, 3)
        elif sid == 0x18:
            resp = self._read_dtcs(st.ecm_dtcs, pdu, 4)
        elif sid == 0x14 and len(pdu) in (3, 4):
            resp = (
                self._nrc(0x14, 0x22)
                if st.require_fb_for_clear and st.ecm_session != 0xFB
                else self._clear_dtcs(st.ecm_dtcs, pdu)
            )
        return self._nrc(sid, 0x11) if resp is None else resp

    def _dispatch_ecm_bl(self, pdu: bytes) -> bytes | None:
        sid = pdu[0]
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2:
            resp = self._handle_bl_session(pdu[1])
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and len(pdu) == 2 and pdu[1] in (0xF1, 0xFF):
            resp = bytes((0x61, pdu[1])) + bytes(self.state.rom[0x6F18 : 0x6F18 + 24])
        elif sid == 0x27:
            resp = self._handle_bl_security(pdu)
        elif sid == 0x31 and len(pdu) >= 3:
            resp = self._handle_bl_routine(pdu)
        elif sid == 0x34 and len(pdu) >= 8:
            return self._handle_bl_download(pdu)
        return self._nrc(sid, 0x11) if resp is None else resp

    def _handle_ecm_app_session(self, sub: int) -> bytes:
        st = self.state
        if sub == 0xFA:
            return self._nrc(0x10, 0x11)
        if sub == 0x85:
            st.ecm_session, st.in_bootloader = 0x85, True
            st.sec_unlocked_ners, st.pending_seed_sub = False, None
            st.erase_mode, st.erase_complete_mask = None, 0
            st.last_write_addr, st.sum16_verified = None, False
            return b"\x50\x85"
        if sub in (0x81, 0xC0, 0xFB):
            st.ecm_session = sub
            return bytes((0x50, sub))
        return self._nrc(0x10, 0x12)

    def _active_ecu_part_and_cal_id(self) -> tuple[bytes, str]:
        embedded = bytes(self.state.rom[EMBEDDED_ROM_ID_START : EMBEDDED_ROM_ID_START + 6])
        for cal_id, layout in VQ_CHECKSUM_LAYOUTS.items():
            if embedded == layout.ecu_id:
                return layout.ecu_id + b"00000", cal_id
        layout = VQ_CHECKSUM_LAYOUTS[self.state.cal_id.strip().upper()]
        return layout.ecu_id + b"00000", self.state.cal_id

    def _handle_ecm_21(self, lid: int) -> bytes:
        part, active_cal = self._active_ecu_part_and_cal_id()
        f1 = bytes(self.state.rom[0x6F18 : 0x6F18 + 24])
        cal_rec = _build_cal_id_record(active_cal)
        table = {
            0x10: b"\x61\x10" + part,
            0x81: b"\x61\x81" + (b"\x00" * 19),
            0xFE: b"\x61\xfe" + cal_rec,
            0xF0: b"\x61\xf0" + cal_rec,
            0x83: b"\x61\x83" + part[1:6].ljust(24, b"\x00"),
            0xF1: b"\x61\xf1" + f1,
            0xFF: b"\x61\xff" + f1,
        }
        return table.get(lid, self._nrc(0x21, 0x12))

    def _handle_ecm_22(self, did: int) -> bytes:
        st = self.state
        table = {
            0x1201: struct.pack(">BBBH", 0x62, 0x12, 0x01, _clamp(st.rpm / 12.5, 0, 0xFFFF)),
            0x1101: bytes((0x62, 0x11, 0x01, _clamp(st.coolant_c + 50.0, 0, 0xFF))),
            0x1102: bytes((0x62, 0x11, 0x02, _clamp(st.vehicle_speed_kmh / 2.0, 0, 0xFF))),
            0x1103: bytes((0x62, 0x11, 0x03, _clamp(st.vbat_v / 0.08, 0, 0xFF))),
            0x1106: bytes((0x62, 0x11, 0x06, _clamp(st.iat_c + 50.0, 0, 0xFF))),
            0x1209: struct.pack(
                ">BBBH", 0x62, 0x12, 0x09, _clamp(st.maf_total_gs * 100.0, 0, 0xFFFF)
            ),
            0xF190: b"\x62\xf1\x90" + st.vin[:17].ljust(17, b" "),
        }
        return table.get(did, self._nrc(0x22, 0x31))

    def _handle_ecm_23(self, pdu: bytes) -> bytes:
        if self.state.ecm_session != 0xFB:
            return self._nrc(0x23, 0x22)
        addr, length = struct.unpack_from(">IH", pdu, 1)
        if not (1 <= length <= 0x3F):
            return self._nrc(0x23, 0x12)
        rom = self.state.rom
        if addr + length <= len(rom):
            return b"\x63" + bytes(rom[addr : addr + length])
        eep_base = _EEPROM_BASE_SH7059 if len(rom) >= 0x180000 else _EEPROM_BASE_SH7058
        if eep_base <= addr and addr + length <= eep_base + len(self.state.eeprom):
            return b"\x63" + bytes(self.state.eeprom[addr - eep_base : addr - eep_base + length])
        return self._nrc(0x23, 0x22)

    def _handle_bl_session(self, sub: int) -> bytes:
        if sub == 0xFA:
            return self._nrc(0x10, 0x11)
        if sub not in (0x81, 0x85, 0xC0, 0xFB):
            return self._nrc(0x10, 0x12)
        if self.state.ecm_session == 0x85 and sub != 0x85:
            self._power_on_reset()
        else:
            self.state.ecm_session = sub
            if sub == 0x85:
                self.state.sec_unlocked_ners, self.state.pending_seed_sub = False, None
        return bytes((0x50, sub))

    def _handle_bl_security(self, pdu: bytes) -> bytes:
        st = self.state
        if st.ecm_session != 0x85:
            return self._nrc(0x27, 0x12)
        if len(pdu) == 2 and pdu[1] == 0x81:
            st.pending_seed_sub = 0x81
            return b"\x67\x81" + st.seed_fixed
        if len(pdu) == 6 and pdu[1] == 0x82:
            if st.pending_seed_sub != 0x81:
                return self._nrc(0x27, 0x24)
            c_val = extract_ners_slot_c(st.rom)
            a_val = struct.unpack_from(">H", st.rom, SEC27_A_OFFSET)[0]
            if c_val != 0xFFFF and pdu[2:6] != derive_key_27(st.seed_fixed, a=a_val, c=c_val):
                return self._nrc(0x27, 0x35)
            st.sec_unlocked_ners = True
            return b"\x67\x82"
        return self._nrc(0x27, 0x12)

    def _handle_bl_routine(self, pdu: bytes) -> bytes:
        st = self.state
        if pdu[1] == 0x81 and len(pdu) == 5 and pdu[2] in (0x81, 0x82) and pdu[3:5] == b"\xf0\x5a":
            if not st.sec_unlocked_ners:
                return self._nrc(0x31, 0x33)
            st.erase_mode, st.last_write_addr, st.sum16_verified = pdu[2], None, False
            end = CAL_END if pdu[2] == 0x81 else len(st.rom)
            st.rom[LOW_ROM_END:end] = b"\xff" * (end - LOW_ROM_END)
            return b"\x71\x81\x01"
        if pdu[1] == 0x81 and len(pdu) == 3 and pdu[2] == 0x01:
            st.erase_complete_mask = 0x10 if st.erase_mode == 0x81 else 0x08
            return b"\x71\x81\x02"
        if pdu[1] == 0x82 and pdu[2] == 0x00:
            if st.fail_verify or st.fail_verify_once:
                st.fail_verify_once, st.sum16_status = False, 0x04
            else:
                st.sum16_status = verify_dual_sum16(st.rom).status_byte
            return b"\x71\x82\x01"
        if pdu[1] == 0x82 and pdu[2] == 0x01:
            if st.sum16_status == 0x02:
                st.sum16_verified = True
            return bytes((0x71, 0x82, st.sum16_status or 0x08))
        return self._nrc(0x31, 0x12)

    def _apply_bl_34_flash(self, sub: int, addr: int, dlen: int, payload: bytes) -> bytes | None:
        st = self.state
        req_mask = 0x10 if sub == 0x81 else 0x08
        max_end = CAL_END if sub == 0x81 else len(st.rom)
        if not (st.erase_complete_mask & req_mask):
            return self._nrc(0x34, 0x22)
        if dlen != TRANSFER_BLOCK_SIZE or addr < LOW_ROM_END or addr + dlen > max_end:
            return self._nrc(0x34, 0x12)
        if st.last_write_addr is not None and addr == st.last_write_addr:
            return b"\x74\x02"
        expected_ok = (
            (addr & 0xFF) in (0x00, 0x80)
            if st.last_write_addr is None
            else (addr - st.last_write_addr == TRANSFER_BLOCK_SIZE)
        )
        if not expected_ok:
            return self._nrc(0x34, 0x12)
        key32 = struct.unpack_from(">I", st.rom, FEISTEL_KEY_OFFSET)[0]
        st.rom[addr : addr + dlen] = feistel_decrypt(payload, key32)
        st.last_write_addr = addr
        st.stats["blocks_programmed"] += 1
        if st.drop_74_02_once:
            st.drop_74_02_once = False
            return None
        return b"\x74\x02"

    def _handle_bl_download(self, pdu: bytes) -> bytes | None:
        st = self.state
        if not st.sec_unlocked_ners:
            return self._nrc(0x34, 0x33)
        if st.fail_crc_once:
            st.fail_crc_once = False
            return b"\x74\x0a"
        if not verify_crc16_f0b8(pdu):
            return b"\x74\x0a"
        sub, addr, dlen = pdu[1], (pdu[2] << 16) | (pdu[3] << 8) | pdu[4], pdu[5]
        resp: bytes | None = self._nrc(0x34, 0x12)
        if len(pdu) == 6 + dlen + 2:
            payload = pdu[6 : 6 + dlen]
            if sub == 0x83:
                if st.sum16_verified and addr == 0 and dlen == 48:
                    st.history_writes.append(payload)
                    resp = b"\x74\x02"
                else:
                    resp = self._nrc(0x34, 0x22)
            elif sub in (0x81, 0x82):
                resp = self._apply_bl_34_flash(sub, addr, dlen, payload)
        return resp

    def _dispatch_tcm_can_pdu(self, pdu: bytes) -> bytes | None:
        if not pdu:
            return None
        sid, st = pdu[0], self.state
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2 and pdu[1] in (0x81, 0xC0, 0xFB):
            st.tcm_can_session = pdu[1]
            resp = bytes((0x50, pdu[1]))
        elif sid == 0x3E:
            return self._tester_present(pdu)
        elif sid == 0x21 and pdu == b"\x21\x10":
            resp = b"\x61\x10" + st.tcm_part_number
        elif sid == 0x17:
            resp = self._read_dtcs(st.tcm_can_dtcs, pdu, 3)
        elif sid == 0x18:
            resp = self._read_dtcs(st.tcm_can_dtcs, pdu, 4)
        elif sid == 0x14:
            resp = self._clear_dtcs(st.tcm_can_dtcs, pdu)
        return self._nrc(sid, 0x11) if resp is None else resp

    def handle_kline_bytes(self, raw: bytes) -> bytes:
        """Decode one KWP2000 K-Line request for TCM ``0x18`` and return an encoded reply."""
        self.state.stats["kline_requests"] += 1
        parsed = _decode_kwp_frame(bytes(raw))
        if parsed is None or (parsed[0] is not None and parsed[0] != TCM_KLINE_TARGET_ADDR):
            return b""
        reply_dst = TCM_KLINE_SOURCE_ADDR if parsed[1] is None else parsed[1]
        resp_pdu = self._dispatch_tcm_kline_pdu(parsed[2])
        return (
            b""
            if resp_pdu is None
            else _encode_kwp_frame(resp_pdu, target=reply_dst, source=TCM_KLINE_TARGET_ADDR)
        )

    def _kline_mem_or_id(self, pdu: bytes) -> bytes:
        sid = pdu[0]
        if sid == 0x1A:
            payload = _DEFAULT_TCM_IDS.get(pdu[1]) if len(pdu) == 2 else None
            return bytes((0x5A, pdu[1])) + payload if payload is not None else self._nrc(0x1A, 0x12)
        if len(pdu) != 5:
            return self._nrc(0x23, 0x11)
        addr, length = (pdu[1] << 16) | (pdu[2] << 8) | pdu[3], pdu[4]
        if length == 0 or addr + length > len(self.state.tcm_rom):
            return self._nrc(0x23, 0x31)
        return b"\x63" + bytes(self.state.tcm_rom[addr : addr + length])

    def _dispatch_tcm_kline_pdu(self, pdu: bytes) -> bytes | None:
        if not pdu:
            return None
        sid, st = pdu[0], self.state
        fixed = {0x81: b"\xc1\xe9\x8f", 0x82: b"\xc2", 0x3E: b"\x7e"}
        if sid in fixed:
            st.tcm_kline_session = 0x81 if sid in (0x81, 0x82) else st.tcm_kline_session
            return fixed[sid]
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) >= 2:
            st.tcm_kline_session = pdu[1]
            resp = b"\x50" + pdu[1:]
        elif sid == 0x83:
            resp = b"\xc3" + pdu[1:]
        elif sid in (0x1A, 0x23):
            resp = self._kline_mem_or_id(pdu)
        elif sid == 0x21 and pdu == b"\x21\x83":
            resp = b"\x61\x83" + _DEFAULT_TCM_NISSAN_ID
        elif sid in (0x17, 0x18):
            resp = self._read_dtcs(st.tcm_kline_dtcs, pdu, 3 if sid == 0x17 else 4)
        elif sid == 0x14:
            resp = self._clear_dtcs(st.tcm_kline_dtcs, pdu)
        return self._nrc(sid, 0x11) if resp is None else resp

    def handle_control(self, cmd: str, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Apply VQ-specific control commands; return ``None`` if unrecognized."""
        handlers = {
            "set_vq_state": self._cmd_set_vq_state,
            "set_vbat": self._cmd_set_vbat,
            "set_dtcs": self._cmd_set_dtcs,
            "set_fault": self._cmd_set_fault,
            "read_flash_slice": self._cmd_read_flash_slice,
            "patch_flash_bytes": self._cmd_patch_flash_bytes,
            "set_bootloader_mode": self._cmd_set_bootloader_mode,
            "get_stats": lambda _m: {"ok": True, **self.snapshot()},
        }
        handler = handlers.get(cmd.strip().lower())
        return None if handler is None else handler(msg)

    def _cmd_set_vq_state(self, msg: dict[str, Any]) -> dict[str, Any]:
        st = self.state
        for key in _FLOAT_FIELDS:
            if msg.get(key) is not None:
                setattr(st, key, float(msg[key]))
        for key in _INT_FIELDS:
            if msg.get(key) is not None:
                setattr(st, key, int(msg[key]))
        if msg.get("selected_map") is not None:
            selected = int(msg["selected_map"])
            if not (1 <= selected <= 5):
                raise ValueError(f"selected_map must be in 1..5, got {selected}")
            st.active_map_index = selected - 1
        if msg.get("knock_high_det") is not None:
            st.knock_high_det = bool(msg["knock_high_det"])
        return {"ok": True, "cmd": "set_vq_state"}

    def _cmd_set_vbat(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.state.vbat_v = float(msg["voltage"] if "voltage" in msg else msg["vbat_v"])
        return {"ok": True, "vbat_v": self.state.vbat_v}

    def _cmd_set_dtcs(self, msg: dict[str, Any]) -> dict[str, Any]:
        for key in ("ecm_dtcs", "tcm_can_dtcs", "tcm_kline_dtcs"):
            if msg.get(key) is not None:
                setattr(self.state, key, _normalize_dtcs(msg[key]))
        if msg.get("require_fb_for_clear") is not None:
            self.state.require_fb_for_clear = bool(msg["require_fb_for_clear"])
        return {"ok": True, "cmd": "set_dtcs"}

    def _cmd_set_fault(self, msg: dict[str, Any]) -> dict[str, Any]:
        for flag in ("fail_crc_once", "fail_verify", "fail_verify_once", "drop_74_02_once"):
            if msg.get(flag) is not None:
                setattr(self.state, flag, bool(msg[flag]))
        return {"ok": True, "cmd": "set_fault"}

    def _cmd_read_flash_slice(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr, size = int(msg["addr"]), int(msg["size"])
        if addr < 0 or size < 0 or addr + size > len(self.state.rom):
            raise ValueError(f"flash slice [0x{addr:X}, 0x{addr + size:X}) out of bounds")
        chunk = bytes(self.state.rom[addr : addr + size])
        return {"ok": True, "addr": addr, "size": size, "data_hex": chunk.hex().upper()}

    def _cmd_patch_flash_bytes(self, msg: dict[str, Any]) -> dict[str, Any]:
        addr = int(msg["addr"])
        data = bytes.fromhex(str(msg["data_hex"]))
        if addr < 0 or addr + len(data) > len(self.state.rom):
            raise ValueError(f"flash patch [0x{addr:X}, 0x{addr + len(data):X}) out of bounds")
        self.state.rom[addr : addr + len(data)] = data
        comp_addr = msg.get("compensate_sum16_b_addr")
        if comp_addr is not None:
            c_addr = int(comp_addr)
            if c_addr < CODE_START + 2 or c_addr + 2 > len(self.state.rom) or (c_addr % 2) != 0:
                raise ValueError(f"invalid compensate_sum16_b_addr: 0x{c_addr:X}")
            status = verify_dual_sum16(self.state.rom)
            diff_u16 = (status.code_stored - status.code_calculated) & 0xFFFF
            orig_word = struct.unpack_from(">H", self.state.rom, c_addr)[0]
            struct.pack_into(">H", self.state.rom, c_addr, (orig_word + diff_u16) & 0xFFFF)
        elif msg.get("recalc_sum16_b"):
            struct.pack_into(
                ">H", self.state.rom, CODE_START, verify_dual_sum16(self.state.rom).code_calculated
            )
        return {"ok": True, "addr": addr, "size": len(data)}

    def _cmd_set_bootloader_mode(self, msg: dict[str, Any]) -> dict[str, Any]:
        st = self.state
        in_bl = bool(msg.get("in_bootloader", True))
        if in_bl:
            tail_off = len(st.rom) - TAIL_MAGIC_FROM_END
            st.rom[tail_off : tail_off + 4] = b"\xff\xff\xff\xff"
            st.rom[len(st.rom) - 0x80] = 0xFF
            self._power_on_reset()
        else:
            st.in_bootloader = False
        return {"ok": True, "in_bootloader": st.in_bootloader}

    def snapshot(self) -> dict[str, Any]:
        """Return diagnostic summary of the simulated ECM and TCM state."""
        st = self.state
        return {
            "vbat_v": st.vbat_v,
            "cal_id": st.cal_id,
            "session": st.ecm_session,
            "bootloader_mode": st.in_bootloader,
            "rom_size": len(st.rom),
            "ecm_dtc_count": len(st.ecm_dtcs),
            "tcm_can_dtc_count": len(st.tcm_can_dtcs),
            "tcm_kline_dtc_count": len(st.tcm_kline_dtcs),
            "stats": dict(st.stats),
        }


__all__ = [
    "ECM_RX_CAN_ID",
    "ECM_TX_CAN_ID",
    "TCM_KLINE_SOURCE_ADDR",
    "TCM_KLINE_TARGET_ADDR",
    "TCM_RX_CAN_ID",
    "TCM_TX_CAN_ID",
    "VQ_TELEMETRY_BASE_CAN_ID",
    "VQ_TELEMETRY_PROTOCOL_VERSION",
    "VQ_TELEMETRY_SCHEMA_CRC16",
    "VirtualHitachiVqCore",
    "VirtualHitachiVqState",
]
