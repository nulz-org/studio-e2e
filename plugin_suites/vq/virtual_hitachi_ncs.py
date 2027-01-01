"""Stdlib Nissan NCS SID 0x22/0x30/0x31/0x32/0x3B, VIN CRC-16/X-25, and 0x6FF stream helpers."""

from __future__ import annotations

import struct
import time
from typing import TYPE_CHECKING, Any

from .virtual_hitachi_ramtune import crc16_ccitt_false

if TYPE_CHECKING:
    from collections.abc import Collection

STREAM_OPCODE_START = 0x01
STREAM_OPCODE_STOP = 0x02
STREAM_OPCODE_AUTOSTART = 0x03

# JDM 7mfk DIDs clear in 0x1100/0x1200 support bitmaps yet valid when polled directly.
JDM_UNADVERTISED_DIDS: frozenset[int] = frozenset({0x1166, 0x1209, 0x1117, 0x1203})

_DEFAULT_IO_CONTROL_LIDS: frozenset[int] = frozenset({0x05, 0x06, 0x0C, 0x4E, 0x61})
_DEFAULT_ROUTINE_START_RIDS: frozenset[int] = frozenset({0x01, 0x02})
_DEFAULT_ROUTINE_STOP_RIDS: frozenset[int] = frozenset({0x01, 0x02})
_DEFAULT_WORK_SUPPORT_LIDS: frozenset[int] = frozenset({0x01, 0x02, 0x03, 0x04})

_SID22_BITMAP_BASES: dict[int, tuple[int, bool]] = {
    0x1100: (0x1100, True),
    0x1120: (0x1120, True),
    0x1140: (0x1140, True),
    0x1160: (0x1160, True),
    0x1180: (0x1180, False),
    0x1200: (0x1200, True),
    0x1220: (0x1220, True),
    0x1240: (0x1240, False),
    0x1300: (0x1300, False),
    0x1500: (0x1500, False),
}


def crc16_x25(data: bytes | bytearray) -> int:
    """Compute reflected CRC-16/X-25 (poly 0x8408, init 0xFFFF, xorout 0xFFFF)."""
    value = 0xFFFF
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = ((value >> 1) ^ 0x8408) & 0xFFFF if (value & 1) else (value >> 1) & 0xFFFF
    return (~value) & 0xFFFF


def build_vin_record_19(vin: bytes) -> bytearray:
    """Build a 19-byte ``0x21 0x81`` VIN record (17B ASCII + 2B LE CRC-16/X-25)."""
    vin17 = bytes(vin[:17]).ljust(17, b" ")
    return bytearray(vin17 + crc16_x25(vin17).to_bytes(2, "little"))


def encode_support_bitmap_bank(
    base_id: int,
    supported_ids: Collection[int],
    *,
    has_next: bool = False,
) -> bytes:
    """Encode one 4-byte MSB-first Nissan support bitmap bank for ``base_id + 1..31``."""
    buf = bytearray(4)
    for item_id in supported_ids:
        offset = int(item_id) - int(base_id)
        if 1 <= offset <= 31:
            buf[(offset - 1) // 8] |= 0x80 >> ((offset - 1) % 8)
    if has_next:
        buf[3] |= 0x01
    return bytes(buf)


def _clamp_u(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def _clamp_s8(value: float) -> int:
    return max(-128, min(127, round(value)))


def _clamp_s16(value: float) -> int:
    return max(-32768, min(32767, round(value)))


def build_ecm_did_table(st: Any, part: bytes, active_cal: str) -> dict[int, bytes]:
    """Build full SID ``0x22`` DID payload map covering all 38 default poll keys + LTV/info."""
    return {
        # Primary 38-channel Nissan NCS default poll set.
        0x1201: struct.pack(">H", _clamp_u(st.rpm / 12.5, 0, 0xFFFF)),
        0x1101: bytes((_clamp_u(st.coolant_c + 50.0, 0, 0xFF),)),
        0x1102: bytes((_clamp_u(st.vehicle_speed_kmh / 2.0, 0, 0xFF),)),
        0x1103: bytes((_clamp_u(st.vbat_v / 0.08, 0, 0xFF),)),
        0x1106: bytes((_clamp_u(st.iat_c + 50.0, 0, 0xFF),)),
        0x110A: bytes((_clamp_u(110.0 - st.final_timing_deg, 0, 0xFF),)),
        0x1123: bytes((_clamp_u(st.stft_b1 + 100.0, 0, 0xFF),)),
        0x1124: bytes((_clamp_u(st.stft_b2 + 100.0, 0, 0xFF),)),
        0x1125: bytes((_clamp_u(st.ltft_b1 + 100.0, 0, 0xFF),)),
        0x1126: bytes((_clamp_u(st.ltft_b2 + 100.0, 0, 0xFF),)),
        0x1164: bytes((_clamp_u((st.exhaust_cvtc_b1 + 64.0) / 0.5, 0, 0xFF),)),
        0x1165: bytes((_clamp_u((st.exhaust_cvtc_b2 + 64.0) / 0.5, 0, 0xFF),)),
        0x1166: bytes((_clamp_u((st.exhaust_cvtc_target + 64.0) / 0.5, 0, 0xFF),)),
        0x1209: struct.pack(">H", _clamp_u(st.maf_total_gs * 100.0, 0, 0xFFFF)),
        0x122F: struct.pack(">H", _clamp_u(st.exhaust_vtc_duty_b1 * 1024.0 / 100.0, 0, 0xFFFF)),
        0x1230: struct.pack(">H", _clamp_u(st.exhaust_vtc_duty_b2 * 1024.0 / 100.0, 0, 0xFFFF)),
        0x1204: struct.pack(">H", _clamp_u(1.25 / 0.005, 0, 0xFFFF)),
        0x1205: struct.pack(">H", _clamp_u(1.26 / 0.005, 0, 0xFFFF)),
        0x1206: struct.pack(">H", _clamp_u(2.50 / 0.01, 0, 0xFFFF)),
        0x1207: struct.pack(">H", _clamp_u(2.52 / 0.01, 0, 0xFFFF)),
        0x1208: struct.pack(">H", _clamp_u(st.bfs_ms * 2048.0, 0, 0xFFFF)),
        0x120D: struct.pack(">H", _clamp_u(0.85 / 0.005, 0, 0xFFFF)),
        0x120E: struct.pack(">H", _clamp_u(0.42 / 0.005, 0, 0xFFFF)),
        0x120F: struct.pack(">H", _clamp_u(0.70 / 0.005, 0, 0xFFFF)),
        0x1210: struct.pack(">H", _clamp_u(4.30 / 0.005, 0, 0xFFFF)),
        0x124B: struct.pack(">H", _clamp_u(0.71 / 0.005, 0, 0xFFFF)),
        0x124C: struct.pack(">H", _clamp_u(4.29 / 0.005, 0, 0xFFFF)),
        0x1225: struct.pack(">H", _clamp_u(2.20 / 0.005, 0, 0xFFFF)),
        0x1226: struct.pack(">H", _clamp_u(2.21 / 0.005, 0, 0xFFFF)),
        0x111A: bytes((_clamp_u(0.65 / 0.01, 0, 0xFF),)),
        0x111B: bytes((_clamp_u(0.66 / 0.01, 0, 0xFF),)),
        0x111F: bytes((_clamp_u(92.0 + 50.0, 0, 0xFF),)),
        0x1111: bytes((_clamp_u(31.0 + 50.0, 0, 0xFF),)),
        0x1117: bytes((_clamp_u(st.load_pct * 256.0 / 100.0, 0, 0xFF),)),
        0x1138: bytes((_clamp_u(12.5 * 256.0 / 100.0, 0, 0xFF),)),
        0x1139: bytes((_clamp_u(12.5 * 256.0 / 100.0, 0, 0xFF),)),
        0x1178: bytes((_clamp_u(25.0, 0, 0xFF),)),
        0x1203: struct.pack(">H", _clamp_u(0.0, 0, 0xFFFF)),
        # LTV work-support / AF adjustment DIDs.
        0x112D: struct.pack(">b", _clamp_s8(st.ws_ign_timing_offset)),
        0x112E: struct.pack(">b", _clamp_s8(st.ws_idle_rpm_offset / 12.5)),
        0x1249: struct.pack(">h", _clamp_s16(st.ltv_af_adj_b1 / 0.002)),
        0x124A: struct.pack(">h", _clamp_s16(st.ltv_af_adj_b2 / 0.002)),
        # Standard UDS identification DIDs.
        0xF181: active_cal.encode("ascii"),
        0xF187: part,
        0xF190: st.vin[:17].ljust(17, b" "),
        0xF191: b"HW-SH705X-01",
        0xF195: b"SW-VQHR-001",
    }


def build_ecm_did_payload_full(st: Any, part: bytes, active_cal: str, did: int) -> bytes | None:
    """Resolve one SID ``0x22`` DID or support bitmap bank from ``VirtualHitachiVqState``."""
    table = build_ecm_did_table(st, part, active_cal)
    if did in _SID22_BITMAP_BASES:
        base_id, has_next = _SID22_BITMAP_BASES[did]
        advertised = set(table.keys())
        if st.jdm_unadvertised_dids:
            advertised.difference_update(JDM_UNADVERTISED_DIDS)
        return encode_support_bitmap_bank(base_id, advertised, has_next=has_next)
    return table.get(did)


def _apply_stream_toggle(st: Any, *, enabled: bool, delay_s: float) -> None:
    if delay_s > 0.0:
        st.vq_stream_pending_enabled = enabled
        st.vq_stream_pending_at = time.monotonic() + delay_s
    else:
        st.vq_stream_enabled = enabled
        st.vq_stream_pending_enabled = None


def handle_stream_control_6ff(st: Any, watch: Any, data: bytes) -> bool:
    """Handle ``0x6FF`` stream control opcodes ``0x01``/``0x02``/``0x03`` with CRC-16 check."""
    if len(data) != 8 or crc16_ccitt_false(data[:6]) != int.from_bytes(data[6:8], "big"):
        watch.record_external_error(1)
        return False
    op = data[0]
    st.stream_cmd_log.append(
        {"ts": time.monotonic(), "opcode": op, "arg0": data[1], "payload_hex": data.hex().upper()}
    )
    delay_s = float(getattr(st, "vq_stream_cmd_delay_s", 0.0) or 0.0)
    handled = True
    if op in (STREAM_OPCODE_START, STREAM_OPCODE_STOP):
        _apply_stream_toggle(st, enabled=(op == STREAM_OPCODE_START), delay_s=delay_s)
    elif op == STREAM_OPCODE_AUTOSTART and data[1] in (0x00, 0x01):
        enabled = data[1] == 0x01
        st.vq_autostart_enabled = enabled
        st.vq_autostart_saved = bool(st.vq_autostart_auto_save)
        if not enabled and int(getattr(st, "vq_session_override", 1)) == 0:
            st.vq_stream_enabled = False
            st.vq_stream_pending_enabled = None
    else:
        handled = False
    if handled:
        watch.cmd_status = 0
    else:
        watch.record_external_error(3)
    return handled


def handle_ecm_service_bitmap(st: Any, sid: int, pdu: bytes) -> bytes | None:
    """Handle SID ``0x30``/``0x31``/``0x32``/``0x3B`` capability bitmaps and ``3B 81`` VIN."""
    if sid == 0x30 and len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        base = pdu[1]
        has_next = base in (0x00, 0x20, 0x40)
        bm = encode_support_bitmap_bank(base, _DEFAULT_IO_CONTROL_LIDS, has_next=has_next)
        return bytes((0x70, base)) + bm
    if sid == 0x31 and pdu == b"\x31\x00":
        bm = encode_support_bitmap_bank(0x00, _DEFAULT_ROUTINE_START_RIDS, has_next=False)
        return b"\x71\x00" + bm
    if sid == 0x32 and pdu == b"\x32\x00":
        bm = encode_support_bitmap_bank(0x00, _DEFAULT_ROUTINE_STOP_RIDS, has_next=False)
        return b"\x72\x00" + bm
    if sid == 0x3B and len(pdu) == 2 and pdu[1] in (0x00, 0x20, 0x40, 0x60):
        base = pdu[1]
        bm = encode_support_bitmap_bank(base, _DEFAULT_WORK_SUPPORT_LIDS, has_next=False)
        return bytes((0x7B, base)) + bm
    if sid == 0x3B and len(pdu) == 21 and pdu[1] == 0x81:
        raw19 = bytes(pdu[2:21])
        st.vin_record_19 = bytearray(raw19)
        st.vin = raw19[:17]
        return b"\x7b\x81"
    return None


def apply_ncs_state_patch(st: Any, msg: dict[str, Any]) -> dict[str, Any]:
    """Apply ``set_ncs_state`` control message fields to ``VirtualHitachiVqState``."""
    if msg.get("nats_locked") is not None:
        st.nats_locked = bool(msg["nats_locked"])
    if msg.get("enforce_c0_nrc80") is not None:
        st.enforce_c0_nrc80 = bool(msg["enforce_c0_nrc80"])
    if msg.get("jdm_unadvertised_dids") is not None:
        st.jdm_unadvertised_dids = bool(msg["jdm_unadvertised_dids"])
    if msg.get("vin") is not None:
        vin_raw = str(msg["vin"]).strip().upper().encode("ascii")[:17].ljust(17, b" ")
        st.vin = vin_raw
        st.vin_record_19 = build_vin_record_19(vin_raw)
    if msg.get("vin_record_hex") is not None:
        rec = bytes.fromhex(str(msg["vin_record_hex"]))
        if len(rec) != 19:
            raise ValueError(f"vin_record_hex must be 19 bytes, got {len(rec)}")
        st.vin_record_19 = bytearray(rec)
        st.vin = rec[:17]
    if msg.get("corrupt_vin_crc"):
        st.vin_record_19[17] ^= 0xFF
    if msg.get("ltv_af_adj_b1") is not None:
        st.ltv_af_adj_b1 = float(msg["ltv_af_adj_b1"])
    if msg.get("ltv_af_adj_b2") is not None:
        st.ltv_af_adj_b2 = float(msg["ltv_af_adj_b2"])
    if msg.get("ws_ign_timing_offset") is not None:
        st.ws_ign_timing_offset = int(msg["ws_ign_timing_offset"])
    if msg.get("ws_idle_rpm_offset") is not None:
        st.ws_idle_rpm_offset = float(msg["ws_idle_rpm_offset"])
    return {
        "ok": True,
        "nats_locked": st.nats_locked,
        "enforce_c0_nrc80": st.enforce_c0_nrc80,
        "vin": st.vin.decode("ascii", errors="ignore").strip(),
    }


def apply_stream_state_patch(st: Any, msg: dict[str, Any]) -> dict[str, Any]:
    """Apply ``set_stream_state`` control message fields to ``VirtualHitachiVqState``."""
    if msg.get("vq_stream_enabled") is not None:
        st.vq_stream_enabled = bool(msg["vq_stream_enabled"])
        st.vq_stream_pending_enabled = None
    if msg.get("vq_autostart_enabled") is not None:
        st.vq_autostart_enabled = bool(msg["vq_autostart_enabled"])
    if msg.get("vq_autostart_saved") is not None:
        st.vq_autostart_saved = bool(msg["vq_autostart_saved"])
    if msg.get("vq_autostart_auto_save") is not None:
        st.vq_autostart_auto_save = bool(msg["vq_autostart_auto_save"])
    if msg.get("vq_session_override") is not None:
        st.vq_session_override = int(msg["vq_session_override"])
    if msg.get("vq_stream_cmd_delay_s") is not None:
        st.vq_stream_cmd_delay_s = max(0.0, float(msg["vq_stream_cmd_delay_s"]))
    if msg.get("clear_stream_log"):
        st.stream_cmd_log.clear()
    return {
        "ok": True,
        "vq_stream_enabled": st.vq_stream_enabled,
        "vq_autostart_enabled": st.vq_autostart_enabled,
        "vq_autostart_saved": st.vq_autostart_saved,
        "vq_session_override": st.vq_session_override,
    }


__all__ = [
    "JDM_UNADVERTISED_DIDS",
    "STREAM_OPCODE_AUTOSTART",
    "STREAM_OPCODE_START",
    "STREAM_OPCODE_STOP",
    "apply_ncs_state_patch",
    "apply_stream_state_patch",
    "build_ecm_did_payload_full",
    "build_ecm_did_table",
    "build_vin_record_19",
    "crc16_x25",
    "encode_support_bitmap_bank",
    "handle_ecm_service_bitmap",
    "handle_stream_control_6ff",
]
