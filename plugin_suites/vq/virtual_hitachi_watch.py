"""Stdlib helpers for ``vq.watch_v3``, ``nissan.ncs_0x2c``/``0xac``, stock CAN, chassis ECUs."""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lab.virtual_ecu.isotp import IsoTpEcuLink

from .virtual_hitachi_body import (
    BODY_EXTRA_DIAG_MODULES,
    BODY_MODULE_ALIASES,
    handle_can_body_and_bcm_ipdm,
)
from .virtual_hitachi_ramtune import crc16_ccitt_false

if TYPE_CHECKING:
    from collections.abc import Callable

WATCH_OPCODE_CLEAR = 0x10
WATCH_OPCODE_SLOT = 0x11
WATCH_OPCODE_COMMIT = 0x12
WATCH_FRAME_OFFSET = 0x09

NCS_DYNAMIC_LID_MIN = 0xE0
NCS_DYNAMIC_LID_MAX = 0xEF
NCS_DYNAMIC_LID_MAX_BYTES = 62

VQ_STOCK_CAN_IDS: tuple[int, ...] = (
    0x002,
    0x160,
    0x174,
    0x176,
    0x177,
    0x180,
    0x182,
    0x1A5,
    0x1F9,
    0x239,
    0x245,
    0x280,
    0x284,
    0x285,
    0x2A0,
    0x2B4,
    0x2DE,
    0x354,
    0x35D,
    0x421,
    0x551,
    0x560,
    0x5C5,
)

_WHEEL_SPEED_FACTOR = 0.00512

EXTRA_DIAG_MODULES: dict[str, tuple[int, int, bytes]] = {
    "awd": (0x748, 0x768, b"41650JK00A"),
    "abs": (0x740, 0x760, b"47660JK00A"),
    "meter": (0x743, 0x763, b"24810JK00A"),
    "bcm": (0x745, 0x765, b"284B1JK00A"),
    "ipdm": (0x74D, 0x76D, b"284B7JK00A"),
    "4was_main": (0x753, 0x773, b"47940JK00A"),
    "4was_front": (0x701, 0x721, b"47945JK00A"),
    "eps": (0x742, 0x762, b"28500JK00A"),
    **BODY_EXTRA_DIAG_MODULES,
}

_SELECTOR_TO_GEAR: dict[int, int] = {
    8: 1,
    9: 2,
    10: 3,
    11: 4,
    16: 1,
    17: 2,
    18: 3,
    19: 4,
    20: 5,
}
MODULE_ALIASES: dict[str, str] = {
    "awd": "awd",
    "nissan.vq.awd": "awd",
    "abs": "abs",
    "nissan.vq.abs": "abs",
    "meter": "meter",
    "nissan.vq.meter": "meter",
    "bcm": "bcm",
    "nissan.vq.bcm": "bcm",
    "ipdm": "ipdm",
    "nissan.vq.ipdm": "ipdm",
    "4was_main": "4was_main",
    "nissan.vq.4was_main": "4was_main",
    "4was_front": "4was_front",
    "nissan.vq.4was_front": "4was_front",
    "eps": "eps",
    "nissan.vq.eps": "eps",
    "awd_kline": "awd_kline",
    "nissan.vq.awd_kline": "awd_kline",
    "abs_kline": "abs_kline",
    "nissan.vq.abs_kline": "abs_kline",
    "ecm": "ecm",
    "nissan.vq.ecm": "ecm",
    "tcm_can": "tcm_can",
    "nissan.vq.tcm_can": "tcm_can",
    "tcm_kline": "tcm_kline",
    "nissan.vq.tcm_kline": "tcm_kline",
    **BODY_MODULE_ALIASES,
}
_FLOAT_FIELDS: frozenset[str] = frozenset(
    {
        "rpm",
        "vbat_v",
        "coolant_c",
        "iat_c",
        "atf_temp_c",
        "vehicle_speed_kmh",
        "maf_total_gs",
        "bfs_ms",
        "load_pct",
        "throttle_pct",
        "final_timing_deg",
        "afr_b1",
        "afr_b2",
        "knock_retard_deg",
        "can_limited_request",
        "can_parallel_torque",
        "tcm_word_a",
        "tcm_word_b",
        "can_actual_torque",
        "can_request",
        "steering_angle_deg",
        "lateral_g",
        "yaw_rate_deg_s",
        "wheel_speed_fl_kmh",
        "wheel_speed_fr_kmh",
        "wheel_speed_rl_kmh",
        "wheel_speed_rr_kmh",
        "stft_b1",
        "stft_b2",
        "ltft_b1",
        "ltft_b2",
        "exhaust_cvtc_b1",
        "exhaust_cvtc_b2",
        "exhaust_cvtc_target",
        "exhaust_vtc_duty_b1",
        "exhaust_vtc_duty_b2",
    }
)
_NULLABLE_FLOAT_FIELDS: frozenset[str] = frozenset({"tcm_word_a"})
_INT_FIELDS: frozenset[str] = frozenset(
    {
        "alpha_n_flow",
        "request_flow",
        "active_map_index",
        "knock_count",
        "launch_phase",
        "gear_raw",
        "steering_rate_raw",
        "app_160_status_b4",
        "ecm_160_status_b6",
        "tcm_target_gear",
        "tcm_gear",
        "tcm_status",
        "tcm_174_alive",
        "tcm_drive_load",
        "tcm_output_speed",
        "tcm_turbine_speed",
        "tcm_176_alive",
        "tcm_gear_phase",
        "tcm_reduction",
        "tcm_shift_raw",
        "ecm_180_torque_ctrl_status",
        "throttle_monitor_182",
        "awd_clutch_cmd_raw",
        "ascd_button",
        "brake_pressure_raw",
        "vdc_status_raw",
        "dashboard_state",
        "tcm_diag_mux_tag",
        "tcm_diag_mux_data",
        "odometer_km",
    }
)
_BOOL_FIELDS: frozenset[str] = frozenset(
    {
        "knock_high_det",
        "at_check_lamp",
        "atf_warn_lamp",
        "od_off_lamp",
        "wot_160",
        "app_fault_160",
        "closed_throttle_160",
        "torque_cut_enable_160",
        "tcm_shift_flag",
        "ecm_182_engine_running",
        "ecm_182_shift_tcc_inhibit",
        "cold_fast_idle_garage_gate",
        "attesa_snow_lock",
        "ecm_1f9_status",
        "tcs_gear_keep",
        "vdc_tcs_active_b3",
        "vdc_tcs_active_b5",
        "tcs_signal_1",
        "tcs_signal_2",
        "manual_mode_sw",
        "non_manual_mode_sw",
        "lever_upshift_sw",
        "lever_downshift_sw",
        "paddle_upshift_sw",
        "paddle_downshift_sw",
        "powershift_sw",
        "od_cancel_sw",
        "first_pos_sw",
        "abs_active",
        "brake_switch",
        "bcm_brake_switch",
        "mil_on_551",
        "parking_brake",
    }
)


def clamp(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def _clamp(value: float, low: int, high: int) -> int:
    return clamp(value, low, high)


def normalize_dtcs(items: object) -> list[tuple[int, int]]:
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


def encode_kwp_dtcs(dtcs: list[tuple[int, int]]) -> bytes:
    buf = bytearray((len(dtcs) & 0xFF,))
    for code, status in dtcs:
        buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
    return bytes(buf)


def encode_kwp_frame(payload: bytes, *, target: int, source: int) -> bytes:
    n = len(payload)
    hdr = (
        bytes((0x80 | n, target & 0xFF, source & 0xFF))
        if n <= 63
        else bytes((0x80, target & 0xFF, source & 0xFF, n & 0xFF))
    )
    body = hdr + payload
    return body + bytes((sum(body) & 0xFF,))


def decode_kwp_frame(raw: bytes) -> tuple[int | None, int | None, bytes] | None:
    if len(raw) < 3:
        return None
    fmt, mode = raw[0], raw[0] & 0xC0
    idx = 3 if mode in (0x80, 0xC0) else 1
    if mode not in (0x00, 0x80, 0xC0) or len(raw) < idx + 2:
        return None
    target, source = (raw[1], raw[2]) if idx == 3 else (None, None)
    length = fmt & 0x3F
    if length == 0:
        length = raw[idx]
        idx += 1
    end = idx + length
    if length > 0 and len(raw) == end + 1 and raw[end] == (sum(raw[:end]) & 0xFF):
        return (target, source, bytes(raw[idx:end]))
    return None


def apply_vq_state_patch(st: Any, msg: dict[str, Any]) -> None:
    for key in _FLOAT_FIELDS:
        if msg.get(key) is not None:
            setattr(st, key, float(msg[key]))
        elif key in msg and key in _NULLABLE_FLOAT_FIELDS:
            setattr(st, key, None)
    for key in _INT_FIELDS:
        if msg.get(key) is not None:
            setattr(st, key, int(msg[key]))
    for key in _BOOL_FIELDS:
        if key in msg and msg[key] is not None:
            setattr(st, key, bool(msg[key]))
    if msg.get("selected_map") is not None:
        selected = int(msg["selected_map"])
        if not (1 <= selected <= 5):
            raise ValueError(f"selected_map must be in 1..5, got {selected}")
        st.active_map_index = selected - 1


def _pack_msb0(buf: bytearray, bit_offset: int, bit_length: int, value: int) -> None:
    """Pack an unsigned integer using ``nulz_telemetry`` ``msb0`` bit numbering."""
    masked = int(value) & ((1 << bit_length) - 1)
    for idx in range(bit_length):
        bit = (masked >> (bit_length - 1 - idx)) & 1
        pos = bit_offset + idx
        byte_idx = pos >> 3
        bit_in_byte = 7 - (pos & 7)
        if bit:
            buf[byte_idx] |= 1 << bit_in_byte
        else:
            buf[byte_idx] &= ~(1 << bit_in_byte)


def _encode_torque_nm(
    value: float | None,
    *,
    inactive_raw: int = 0xFFF,
    max_valid_raw: int = 0xFFE,
) -> int:
    """Encode signed torque in Nm to 12-bit stock CAN word (0.5 Nm/LSB, -400.0 Nm offset)."""
    if value is None:
        return inactive_raw
    return _clamp((float(value) + 400.0) * 2.0, 0, max_valid_raw)


def encode_watch_control_frame(opcode: int, args: tuple[int, ...] = ()) -> bytes:
    """Encode an 8-byte ``0x6FF`` Dynamic Watch control frame with CRC-16/CCITT-FALSE."""
    padded = (*args, 0, 0, 0, 0, 0)[:5]
    body = bytes((opcode & 0xFF, *(a & 0xFF for a in padded)))
    return body + crc16_ccitt_false(body).to_bytes(2, "big")


@dataclass
class VirtualWatchV3:
    """Stateful ``vq.watch_v3`` controller for ``0x6FF`` -> ``0x6F8`` echo + ``0x6F9`` stream."""

    generation: int = 0
    group_count: int = 0
    divider_pow2: int = 0
    cmd_status: int = 0
    _err_count: int = 0
    cmd_log: list[dict[str, Any]] = field(default_factory=list)
    _staged_slots: dict[tuple[int, int], tuple[int, int, int]] = field(default_factory=dict)
    _active_groups: list[list[tuple[int, int]]] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.generation > 0 and bool(self._active_groups)

    @property
    def watch_state_byte(self) -> int:
        if not self.active:
            return 0
        return (((self.group_count - 1) & 0x03) << 6) | (self.generation & 0x3F)

    def clear(self) -> None:
        self.generation = 0
        self.group_count = 0
        self.divider_pow2 = 0
        self._staged_slots.clear()
        self._active_groups.clear()

    def _record_error(self, code: int) -> None:
        self._err_count = (self._err_count + 1) & 0x0F
        self.cmd_status = (self._err_count << 4) | (code & 0x0F)

    def record_external_error(self, code: int) -> None:
        """Record a stream-control error code into the shared ``0x6F8`` ``cmd_status`` byte."""
        self._record_error(code)

    def handle_control_frame(self, data: bytes) -> bool:
        """Process one 8-byte ``0x6FF`` watch opcode (``0x10..0x12``)."""
        if len(data) != 8:
            self._record_error(1)
            return False
        want_crc = int.from_bytes(data[6:8], "big")
        if crc16_ccitt_false(data[:6]) != want_crc:
            self._record_error(1)
            return False
        opcode = data[0]
        if opcode == WATCH_OPCODE_CLEAR:
            self.clear()
            self.cmd_status = 0
            self.cmd_log.append(
                {"ts": time.monotonic(), "opcode": opcode, "payload_hex": data.hex().upper()}
            )
            return True
        if opcode == WATCH_OPCODE_SLOT:
            ok = self._handle_slot(data[1:6])
            if ok:
                self.cmd_log.append(
                    {"ts": time.monotonic(), "opcode": opcode, "payload_hex": data.hex().upper()}
                )
            return ok
        if opcode == WATCH_OPCODE_COMMIT:
            ok = self._handle_commit(data[1:6])
            if ok:
                self.cmd_log.append(
                    {"ts": time.monotonic(), "opcode": opcode, "payload_hex": data.hex().upper()}
                )
            return ok
        self._record_error(2)
        return False

    def _handle_slot(self, args: bytes) -> bool:
        gen, desc = args[0] & 0x3F, args[1]
        grp = (desc >> 6) & 0x03
        slot = (desc >> 3) & 0x07
        width = desc & 0x07
        addr24 = (args[2] << 16) | (args[3] << 8) | args[4]
        addr = 0xFF000000 | addr24
        if not (1 <= gen <= 63) or width not in (1, 2, 4) or slot >= 7:
            self._record_error(4)
            return False
        self._staged_slots[(grp, slot)] = (gen, addr, width)
        self.cmd_status = 0
        return True

    def _handle_commit(self, args: bytes) -> bool:
        gen, rate_grp, n0_n1, n2_n3, _pad = args
        gen &= 0x3F
        div_pow2 = (rate_grp >> 4) & 0x03
        grp_count = rate_grp & 0x0F
        counts = ((n0_n1 >> 4) & 0x0F, n0_n1 & 0x0F, (n2_n3 >> 4) & 0x0F, n2_n3 & 0x0F)
        if not (1 <= gen <= 63) or not (1 <= grp_count <= 4):
            self._record_error(4)
            return False
        groups: list[list[tuple[int, int]]] = []
        for grp_idx in range(grp_count):
            cnt = counts[grp_idx]
            if not (1 <= cnt <= 7):
                self._record_error(4)
                return False
            entries: list[tuple[int, int]] = []
            total = 0
            for slot_idx in range(cnt):
                item = self._staged_slots.get((grp_idx, slot_idx))
                if item is None or item[0] != gen:
                    self._record_error(6)
                    return False
                entries.append((item[1], item[2]))
                total += item[2]
            if total > 7:
                self._record_error(5)
                return False
            groups.append(entries)
        self.generation = gen
        self.group_count = grp_count
        self.divider_pow2 = div_pow2
        self._active_groups = groups
        self._staged_slots.clear()
        self.cmd_status = 0
        return True

    def emit_watch_frames(
        self,
        base_can_id: int,
        ram_mem: dict[int, int],
    ) -> list[tuple[int, bytes]]:
        """Encode one 8-byte ``base + 0x09`` frame per active watch group."""
        if not self.active:
            return []
        out: list[tuple[int, bytes]] = []
        can_id = base_can_id + WATCH_FRAME_OFFSET
        for grp_idx, entries in enumerate(self._active_groups):
            payload = bytearray(8)
            payload[0] = ((grp_idx & 0x03) << 6) | (self.generation & 0x3F)
            pos = 1
            for addr, width in entries:
                for off in range(width):
                    payload[pos] = ram_mem.get(addr + off, 0) & 0xFF
                    pos += 1
            out.append((can_id, bytes(payload)))
        return out


@dataclass
class VirtualNcsDynamicLid:
    """Stateful Nissan NCS ``0x2C`` and ``0xAC`` Dynamic LID table (max 62 B)."""

    _defs: dict[int, list[tuple[str, int, int]]] = field(default_factory=dict)

    def clear(self) -> None:
        self._defs.clear()

    def has_lid(self, lid: int) -> bool:
        return lid in self._defs

    def handle_0x2c(self, pdu: bytes) -> bytes:
        """Handle a ``0x2C`` PDU and return either ``0x6C <lid>`` or NRC ``0x7F 0x2C <nrc>``."""
        if len(pdu) < 3 or not (NCS_DYNAMIC_LID_MIN <= pdu[1] <= NCS_DYNAMIC_LID_MAX):
            return b"\x7f\x2c\x12"
        lid = pdu[1]
        if len(pdu) == 3 and pdu[2] == 0x04:
            self._defs.pop(lid, None)
            return bytes((0x6C, lid))
        entries, err = self._parse_0x2c_entries(pdu[2:])
        if err is not None:
            return err
        self._defs[lid] = entries
        return bytes((0x6C, lid))

    def handle_0xac(self, pdu: bytes) -> bytes:
        """Handle a ``0xAC`` PDU and return either ``0xEC <lid>`` or NRC ``0x7F 0xAC <nrc>``."""
        if len(pdu) < 7 or (len(pdu) - 2) % 5 != 0:
            return b"\x7f\xac\x12"
        lid = pdu[1]
        body = pdu[2:]
        count = len(body) // 5
        if count > NCS_DYNAMIC_LID_MAX_BYTES:
            return b"\x7f\xac\x31"
        entries: list[tuple[str, int, int]] = []
        for idx in range(count):
            pos = idx * 5
            if body[pos] != 0x83:
                return b"\x7f\xac\x12"
            addr = struct.unpack_from(">I", body, pos + 1)[0]
            entries.append(("ram", addr, 1))
        self._defs[lid] = entries
        return bytes((0xEC, lid))

    def _parse_0x2c_entries(self, body: bytes) -> tuple[list[tuple[str, int, int]], bytes | None]:
        entries: list[tuple[str, int, int]] = []
        pos = 0
        err: bytes | None = None
        while pos < len(body) and err is None:
            mode = body[pos]
            if mode == 0x01 and pos + 5 <= len(body):
                prev = self._defs.get(body[pos + 3])
                if prev is None:
                    err = b"\x7f\x2c\x22"
                else:
                    entries.extend(prev)
                    pos += 5
            elif mode == 0x02 and pos + 6 <= len(body):
                size, did = body[pos + 2], (body[pos + 3] << 8) | body[pos + 4]
                if ((did >> 8) & 0xFF) not in (0x11, 0x12, 0x13, 0x15) or size <= 0:
                    err = b"\x7f\x2c\x31"
                else:
                    entries.append(("did", did, size))
                    pos += 6
            elif mode == 0x03 and pos + 7 <= len(body):
                size, addr = body[pos + 2], struct.unpack_from(">I", body, pos + 3)[0]
                if size <= 0:
                    err = b"\x7f\x2c\x31"
                else:
                    entries.append(("ram", addr, size))
                    pos += 7
            else:
                err = b"\x7f\x2c\x12"
        if err is None and (
            not entries or sum(sz for _k, _r, sz in entries) > NCS_DYNAMIC_LID_MAX_BYTES
        ):
            err = b"\x7f\x2c\x31"
        return entries, err

    def read_lid(
        self,
        lid: int,
        ram_mem: dict[int, int],
        read_did_bytes: Callable[[int], bytes | None],
    ) -> bytes | None:
        """Assemble the raw payload for ``21 <lid>`` across ``0xE0..0xEF``."""
        entries = self._defs.get(lid)
        if entries is None:
            return None
        buf = bytearray()
        for kind, ref, size in entries:
            if kind == "ram":
                buf.extend(ram_mem.get(ref + off, 0) & 0xFF for off in range(size))
            else:
                raw = read_did_bytes(ref)
                if raw is None:
                    return None
                buf.extend(raw[:size].ljust(size, b"\x00"))
        return bytes(buf)


@dataclass
class VirtualDiagModule:
    """ISO-TP KWP2000 diagnostic module for CAN chassis and body ECUs."""

    name: str
    tx_id: int
    rx_id: int
    part_number: bytes
    session: int = 0x81
    absent: bool = False
    uds_only: bool = False
    reject_bitmap_bank0: bool = False
    eps_spec_mode: str = "spec_b"
    spec_mode: str = "spec_b"
    bcm_ipdm_profile: str = ""
    stop_dialect: str = "spec_b"
    reject_stop_trailer: bool = False
    s3_nrc80_once: bool = False
    enforce_c0_nrc80: bool = False
    force_bitmap_continuation: bool = False
    ecu_id_2183: bytes = b""
    disabled_lids: set[int] = field(default_factory=set)
    disabled_rids: set[int] = field(default_factory=set)
    disabled_ws_lids: set[int] = field(default_factory=set)
    omit_dids: set[int] = field(default_factory=set)
    active_routines: set[int] = field(default_factory=set)
    active_uds_routines: set[int] = field(default_factory=set)
    dtcs: list[tuple[int, int]] = field(default_factory=list)
    freeze_frame: dict[int, bytes] = field(default_factory=dict)
    clear_reject_pdus: dict[bytes, int] = field(default_factory=dict)
    clear_pdu_log: list[str] = field(default_factory=list)
    pdu_log: list[str] = field(default_factory=list)
    link: IsoTpEcuLink = field(default_factory=IsoTpEcuLink)

    def reset(self) -> None:
        self.session = 0x81
        self.absent = False
        self.uds_only = False
        self.reject_bitmap_bank0 = False
        self.eps_spec_mode = "spec_b"
        self.spec_mode = "spec_b"
        self.bcm_ipdm_profile = ""
        self.stop_dialect = "spec_b"
        self.reject_stop_trailer = False
        self.s3_nrc80_once = False
        self.enforce_c0_nrc80 = False
        self.force_bitmap_continuation = False
        self.ecu_id_2183 = b""
        self.disabled_lids.clear()
        self.disabled_rids.clear()
        self.disabled_ws_lids.clear()
        self.omit_dids.clear()
        self.active_routines.clear()
        self.active_uds_routines.clear()
        self.dtcs.clear()
        self.freeze_frame.clear()
        self.clear_reject_pdus.clear()
        self.clear_pdu_log.clear()
        self.pdu_log.clear()
        self.link.reset()

    def handle_pdu(self, pdu: bytes, on_clear: Callable[[], None]) -> bytes | None:
        from .virtual_hitachi_chassis import handle_can_chassis_extension

        if self.absent or not pdu:
            return None
        self.pdu_log.append(pdu.hex().upper())
        sid = pdu[0]
        resp: bytes | None = None
        if sid == 0x10 and len(pdu) == 2:
            sub = pdu[1]
            if self.uds_only:
                if sub in (0x01, 0x03):
                    self.session = sub
                    resp = bytes((0x50, sub))
                else:
                    resp = b"\x7f\x10\x12"
            elif sub in (0x81, 0xC0, 0xFB, 0x01, 0x03):
                self.session = sub
                resp = bytes((0x50, sub))
        elif sid == 0x3E:
            if len(pdu) >= 2 and pdu[1] in (0x02, 0x80):
                return None
            return bytes((0x7E, pdu[1] if len(pdu) >= 2 else 0x01))
        elif sid == 0x21 and pdu == b"\x21\x10":
            resp = b"\x7f\x21\x12" if self.name == "meter_early" else b"\x61\x10" + self.part_number
        elif sid in (0x17, 0x18) and (len(pdu) == 3 if sid == 0x17 else len(pdu) >= 4):
            buf = bytearray((len(self.dtcs) & 0xFF,))
            for code, status in self.dtcs:
                buf.extend(((code >> 8) & 0xFF, code & 0xFF, status & 0xFF))
            resp = bytes((sid + 0x40,)) + bytes(buf)
        elif sid == 0x19 and len(pdu) >= 3 and pdu[1] == 0x02:
            buf = bytearray((0x59, 0x02, 0xFF))
            for code, status in self.dtcs:
                buf.extend(((code >> 8) & 0xFF, code & 0xFF, 0x00, status & 0xFF))
            resp = bytes(buf)
        elif sid == 0x12 and len(pdu) >= 3:
            ff_no, pid = pdu[1], pdu[2]
            data = self.freeze_frame.get(pid)
            if data is None and self.dtcs:
                data = struct.pack(">HBB", self.dtcs[0][0], 0x40, 0x80)
            resp = b"\x7f\x12\x22" if data is None else bytes((0x52, ff_no, pid)) + data
        elif sid == 0x14 and len(pdu) in (3, 4):
            self.clear_pdu_log.append(pdu.hex().upper())
            reject_nrc = self.clear_reject_pdus.get(pdu)
            if reject_nrc is not None:
                resp = bytes((0x7F, 0x14, reject_nrc & 0xFF))
            else:
                self.dtcs.clear()
                self.freeze_frame.clear()
                on_clear()
                resp = b"\x54" + pdu[1:]
        else:
            resp = handle_can_chassis_extension(self, pdu)
            if resp is None:
                resp = handle_can_body_and_bcm_ipdm(self, pdu)
        return bytes((0x7F, sid, 0x11)) if resp is None else resp


def encode_stock_can_frames(st: Any) -> list[tuple[int, bytes]]:
    """Emit all 23 standard ``VQ_STOCK_CAN_IDS`` frames matching ``vq-telemetry-def.json``."""
    pack = struct.pack
    rpm_raw = _clamp(st.rpm * 8.0, 0, 0xFFFE)
    vss_raw = _clamp(st.vehicle_speed_kmh * 100.0, 0, 0xFFFE)
    ws_fl = st.vehicle_speed_kmh if st.wheel_speed_fl_kmh is None else st.wheel_speed_fl_kmh
    ws_fr = st.vehicle_speed_kmh if st.wheel_speed_fr_kmh is None else st.wheel_speed_fr_kmh
    ws_rl = st.vehicle_speed_kmh if st.wheel_speed_rl_kmh is None else st.wheel_speed_rl_kmh
    ws_rr = st.vehicle_speed_kmh if st.wheel_speed_rr_kmh is None else st.wheel_speed_rr_kmh
    app_raw = _clamp(st.throttle_pct * 8.0, 0, 1023)
    gear = _SELECTOR_TO_GEAR.get(st.gear_raw, 1) if st.tcm_gear is None else int(st.tcm_gear)
    tgt_gear = gear if st.tcm_target_gear is None else int(st.tcm_target_gear)
    mil_active = bool(st.ecm_dtcs) if st.mil_on_551 is None else bool(st.mil_on_551)
    mil_byte = 0x20 if mil_active else 0x00
    wot_160 = st.throttle_pct >= 90.0 if st.wot_160 is None else bool(st.wot_160)
    closed_160 = (
        st.throttle_pct <= 0.5 if st.closed_throttle_160 is None else bool(st.closed_throttle_160)
    )
    non_manual = (
        not st.manual_mode_sw if st.non_manual_mode_sw is None else bool(st.non_manual_mode_sw)
    )
    bcm_brake = st.brake_switch if st.bcm_brake_switch is None else bool(st.bcm_brake_switch)

    b160 = bytearray(8)
    _pack_msb0(b160, 0, 12, _encode_torque_nm(st.can_limited_request))
    _pack_msb0(b160, 12, 12, _encode_torque_nm(st.can_parallel_torque))
    _pack_msb0(b160, 24, 10, app_raw)
    _pack_msb0(b160, 34, 1, 1 if wot_160 else 0)
    _pack_msb0(b160, 35, 1, 1 if st.app_fault_160 else 0)
    _pack_msb0(b160, 36, 1, 1 if closed_160 else 0)
    _pack_msb0(b160, 38, 2, st.app_160_status_b4 & 0x03)
    _pack_msb0(b160, 40, 10, 1023 - app_raw)
    _pack_msb0(b160, 51, 1, 1 if st.torque_cut_enable_160 else 0)
    _pack_msb0(b160, 52, 4, st.ecm_160_status_b6 & 0x0F)

    b174 = bytearray(8)
    _pack_msb0(
        b174,
        0,
        12,
        _encode_torque_nm(st.tcm_word_a, inactive_raw=0xFFE, max_valid_raw=0xFFD),
    )
    _pack_msb0(b174, 12, 12, _encode_torque_nm(st.tcm_word_b))
    _pack_msb0(b174, 24, 4, tgt_gear & 0x0F)
    _pack_msb0(b174, 28, 4, gear & 0x0F)
    _pack_msb0(b174, 32, 3, st.tcm_status & 0x07)
    _pack_msb0(b174, 36, 4, st.tcm_174_alive & 0x0F)
    _pack_msb0(b174, 40, 2, st.tcm_drive_load & 0x03)

    b176 = bytearray(
        pack(
            ">HH4x",
            _clamp(st.tcm_output_speed, 0, 0xFFFF),
            _clamp(st.tcm_turbine_speed, 0, 0xFFFF),
        )
    )
    _pack_msb0(b176, 52, 4, st.tcm_176_alive & 0x0F)

    b180 = bytearray(8)
    b180[0:2] = pack(">H", rpm_raw)
    _pack_msb0(b180, 16, 12, _encode_torque_nm(st.can_actual_torque))
    _pack_msb0(b180, 28, 12, _encode_torque_nm(st.can_request))
    _pack_msb0(b180, 40, 10, app_raw)
    _pack_msb0(b180, 56, 3, st.ecm_180_torque_ctrl_status & 0x07)

    b182 = bytearray(8)
    _pack_msb0(b182, 8, 1, 1 if st.ecm_182_engine_running else 0)
    b182[4] = st.throttle_monitor_182 & 0xFF
    _pack_msb0(b182, 43, 1, 1 if st.ecm_182_shift_tcc_inhibit else 0)
    _pack_msb0(b182, 50, 1, 1 if st.cold_fast_idle_garage_gate else 0)

    b1a5 = bytearray(8)
    b1a5[2] = st.awd_clutch_cmd_raw & 0xFF
    _pack_msb0(b1a5, 26, 2, 3 if st.attesa_snow_lock else 0)

    b1f9 = bytearray(8)
    _pack_msb0(b1f9, 4, 1, 1 if st.ecm_1f9_status else 0)
    b1f9[2:4] = pack(">H", rpm_raw)

    b245 = bytearray(8)
    _pack_msb0(b245, 27, 2, 0 if st.tcs_gear_keep else 3)
    _pack_msb0(b245, 30, 1, 1 if st.vdc_tcs_active_b3 else 0)
    _pack_msb0(b245, 41, 1, 1 if st.vdc_tcs_active_b5 else 0)
    _pack_msb0(b245, 45, 1, 1 if st.tcs_signal_2 else 0)
    _pack_msb0(b245, 46, 1, 1 if st.tcs_signal_1 else 0)

    b2de = bytearray(8)
    _pack_msb0(b2de, 7, 1, 1 if st.manual_mode_sw else 0)
    _pack_msb0(b2de, 6, 1, 1 if non_manual else 0)
    _pack_msb0(b2de, 5, 1, 1 if st.lever_upshift_sw else 0)
    _pack_msb0(b2de, 4, 1, 1 if st.lever_downshift_sw else 0)
    _pack_msb0(b2de, 3, 1, 1 if st.paddle_upshift_sw else 0)
    _pack_msb0(b2de, 2, 1, 1 if st.paddle_downshift_sw else 0)
    _pack_msb0(b2de, 13, 1, 1 if st.powershift_sw else 0)
    _pack_msb0(b2de, 10, 1, 1 if st.od_cancel_sw else 0)
    _pack_msb0(b2de, 9, 1, 1 if st.first_pos_sw else 0)

    b354 = bytearray(8)
    b354[5] = st.vdc_status_raw & 0xFF
    _pack_msb0(b354, 49, 1, 1 if st.abs_active else 0)
    _pack_msb0(b354, 51, 1, 1 if st.brake_switch else 0)

    b35d = bytearray(8)
    _pack_msb0(b35d, 34, 2, 1 if bcm_brake else 0)

    b421 = bytearray(8)
    _pack_msb0(b421, 0, 5, st.gear_raw & 0x1F)
    _pack_msb0(b421, 5, 1, 1 if st.at_check_lamp else 0)
    _pack_msb0(b421, 6, 1, 1 if st.atf_warn_lamp else 0)
    _pack_msb0(b421, 7, 1, 1 if st.od_off_lamp else 0)

    b560 = bytearray(8)
    b560[0] = _clamp(st.atf_temp_c + 40.0, 0, 0xFF)
    b560[1] = st.tcm_diag_mux_tag & 0xFF
    b560[2] = st.tcm_diag_mux_data & 0xFF

    b5c5 = bytearray(8)
    b5c5[0] = 0x44 if st.parking_brake else 0x40
    b5c5[1:4] = (st.odometer_km & 0xFFFFFF).to_bytes(3, "big")

    lat_raw = _clamp((163.835 - st.lateral_g) / 0.005, 0, 0xFFFF)
    yaw_raw = _clamp((6553.4 - st.yaw_rate_deg_s) / 0.2, 0, 0xFFFF)
    steer_raw = _clamp(st.steering_angle_deg / 0.1, -32768, 32767)
    shift_b5 = ((1 if st.tcm_shift_flag else 0) << 7) | ((st.tcm_shift_raw & 0x0F) << 3)

    return [
        (0x002, pack("<hB5x", steer_raw, st.steering_rate_raw & 0xFF)),
        (0x160, bytes(b160)),
        (0x174, bytes(b174)),
        (0x176, bytes(b176)),
        (
            0x177,
            bytes((0, 0, st.tcm_gear_phase & 0x07, 0, st.tcm_reduction & 0xFF, shift_b5, 0, 0)),
        ),
        (0x180, bytes(b180)),
        (0x182, bytes(b182)),
        (0x1A5, bytes(b1a5)),
        (0x1F9, bytes(b1f9)),
        (0x239, bytes((0, 0, 0, st.ascd_button & 0xFF, 0, 0, 0, 0))),
        (0x245, bytes(b245)),
        (0x280, pack(">IHH", 0, vss_raw, 0)),
        (
            0x284,
            pack(
                ">HHHH",
                _clamp(ws_fr / _WHEEL_SPEED_FACTOR, 0, 0xFFFE),
                _clamp(ws_fl / _WHEEL_SPEED_FACTOR, 0, 0xFFFE),
                vss_raw,
                0,
            ),
        ),
        (
            0x285,
            pack(
                ">HHHH",
                _clamp(ws_rr / _WHEEL_SPEED_FACTOR, 0, 0xFFFE),
                _clamp(ws_rl / _WHEEL_SPEED_FACTOR, 0, 0xFFFE),
                0,
                0,
            ),
        ),
        (0x2A0, pack(">BHH3x", 0, lat_raw, yaw_raw)),
        (0x2B4, pack(">H6x", _clamp(st.brake_pressure_raw, 0, 0xFFFF))),
        (0x2DE, bytes(b2de)),
        (0x354, bytes(b354)),
        (0x35D, bytes(b35d)),
        (0x421, bytes(b421)),
        (
            0x551,
            bytes(
                (
                    _clamp(st.coolant_c + 40.0, 0, 0xFF),
                    0,
                    0,
                    mil_byte,
                    0,
                    st.dashboard_state & 0xFF,
                    0,
                    0,
                )
            ),
        ),
        (0x560, bytes(b560)),
        (0x5C5, bytes(b5c5)),
    ]


def encode_vq_v3_frames(
    st: Any,
    watch: VirtualWatchV3,
    *,
    base_can_id: int,
    protocol_version: int,
    schema_crc16: int,
) -> list[tuple[int, bytes]]:
    """Encode ``0x6F0..0x6F8``, 23 stock Nissan CAN frames, and active ``0x6F9`` watch frames."""
    if not getattr(st, "vq_stream_enabled", True):
        return encode_stock_can_frames(st)
    st.seq8 = (st.seq8 + 1) & 0xFF
    b, pack = base_can_id, struct.pack
    stft_zero, cvtc_in = 25600, 148
    cvtc_ex_tgt = clamp((st.exhaust_cvtc_target + 64.0) / 0.5, 0, 0xFF)
    cvtc_ex_b1 = clamp((st.exhaust_cvtc_b1 + 64.0) / 0.5, 0, 0xFF)
    cvtc_ex_b2 = clamp((st.exhaust_cvtc_b2 + 64.0) / 0.5, 0, 0xFF)
    telemetry_status = (0x10 if getattr(st, "vq_autostart_enabled", False) else 0x00) | (
        0x20 if getattr(st, "vq_autostart_saved", False) else 0x00
    )
    frames: list[tuple[int, bytes]] = [
        (
            b,
            pack(
                ">BHBBbh",
                st.seq8,
                clamp(st.bfs_ms * 2048.0, 0, 0xFFFF),
                clamp(st.load_pct / 0.78125, 0, 0xFF),
                clamp(110.0 - st.final_timing_deg, 0, 0xFF),
                clamp(st.final_timing_deg, -128, 127),
                clamp(st.knock_retard_deg * 256.0, -32768, 32767),
            ),
        ),
        (
            b + 1,
            pack(
                ">HHBBBB",
                clamp(st.maf_total_gs * 100.0, 0, 0xFFFF),
                clamp(st.throttle_pct / 0.030773387235753676, 0, 0xFFFF),
                clamp(st.throttle_pct / 0.39215686274509803, 0, 0xFF),
                0,
                clamp(st.knock_count, 0, 0xFF),
                0x03 if st.knock_count > 0 else 0,
            ),
        ),
        (
            b + 2,
            pack(
                ">HHHBB",
                280,
                280,
                clamp(st.request_flow, 0, 0xFFFF),
                0x40 if st.knock_high_det else 0,
                clamp(st.launch_phase, 0, 0xFF),
            ),
        ),
        (
            b + 3,
            pack(
                ">HHHBB",
                clamp(st.afr_b1 * 500.0, 0, 0xFFFF),
                clamp(st.afr_b2 * 500.0, 0, 0xFFFF),
                16384,
                clamp(st.alpha_n_flow, 0, 0xFF),
                clamp(st.active_map_index, 0, 4),
            ),
        ),
        (b + 4, pack(">hhhh", 120, 118, 122, 119)),
        (
            b + 5,
            bytes((cvtc_in, cvtc_in, cvtc_in, 0x40, 0x40, cvtc_ex_tgt, cvtc_ex_b1, cvtc_ex_b2)),
        ),
        (b + 6, pack(">HHhh", 210, 210, stft_zero, stft_zero)),
        (
            b + 7,
            pack(
                ">BBBBhh",
                clamp(st.iat_c + 50.0, 0, 0xFF),
                clamp(st.coolant_c + 54.0, 0, 0xFF),
                clamp(st.vbat_v / 0.08, 0, 0xFF),
                0,
                stft_zero,
                stft_zero,
            ),
        ),
        (
            b + 8,
            pack(
                ">BHB2xBB",
                protocol_version,
                schema_crc16,
                telemetry_status,
                watch.watch_state_byte,
                watch.cmd_status & 0xFF,
            ),
        ),
    ]
    frames.extend(encode_stock_can_frames(st))
    frames.extend(watch.emit_watch_frames(b, st.ram_mem))
    return frames


__all__ = [
    "EXTRA_DIAG_MODULES",
    "NCS_DYNAMIC_LID_MAX",
    "NCS_DYNAMIC_LID_MAX_BYTES",
    "NCS_DYNAMIC_LID_MIN",
    "VQ_STOCK_CAN_IDS",
    "WATCH_FRAME_OFFSET",
    "WATCH_OPCODE_CLEAR",
    "WATCH_OPCODE_COMMIT",
    "WATCH_OPCODE_SLOT",
    "VirtualDiagModule",
    "VirtualNcsDynamicLid",
    "VirtualWatchV3",
    "encode_stock_can_frames",
    "encode_watch_control_frame",
]
