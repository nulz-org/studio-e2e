"""Unified VirtualECU protocol core combining ISO-TP, OBD-II, UDS, and SSM2."""

from __future__ import annotations

import time
from typing import Any

from .isotp import IsoTpEcuLink
from .protocol_obd2 import handle_obd2_request
from .protocol_ssm import (
    SSM_ECU_DST,
    SSM_TESTER_SRC,
    decode_ssm_kline_packet,
    encode_ssm_kline_packet,
    handle_ssm_payload,
)
from .protocol_state import VirtualEcuState
from .protocol_uds import handle_uds_request
from .rom_fixture import encode_dbc_telemetry_frame

OBD2_FUNCTIONAL_TX_ID = 0x7DF
ECU_REQUEST_CAN_ID = 0x7E0
ECU_RESPONSE_CAN_ID = 0x7E8
LIVE_TUNING_TX_CAN_ID = 0x7A0
LIVE_TUNING_RX_CAN_ID = 0x7A8

_LIVE_FRAME_LEN = 8
_LIVE_OP_PING = 0x01
_LIVE_OP_WRITE_RAM = 0x02
_LIVE_OP_READ_RAM = 0x03
_LIVE_OP_REVERT_ALL = 0x04
_LIVE_OP_UNMAP_RANGE = 0x05
_LIVE_MAX_CHUNK = 3
_LIVE_STATUS_OK = 0x00
_LIVE_STATUS_RANGE_ERR = 0x01
_LIVE_STATUS_LEN_ERR = 0x02
_LIVE_STATUS_UNSUPPORTED = 0x11
_LIVE_STATUS_INVALID_FORMAT = 0x13


def _live_ping(state: VirtualEcuState, seq: int, _raw: bytes) -> bytes:
    count = len(state.live_ram_patches)
    return bytes((0x81, seq, _LIVE_STATUS_OK, (count >> 8) & 0xFF, count & 0xFF, 0, 0, 0))


def _live_write_ram(state: VirtualEcuState, seq: int, raw: bytes) -> bytes:
    addr_hi, addr_lo, length = raw[2], raw[3], raw[4]
    addr = (addr_hi << 8) | addr_lo
    if not (1 <= length <= _LIVE_MAX_CHUNK):
        status = _LIVE_STATUS_LEN_ERR
    elif addr + length > len(state.rom):
        status = _LIVE_STATUS_RANGE_ERR
    else:
        for i in range(length):
            state.live_ram_patches[addr + i] = raw[5 + i]
        state.stats["live_tuning_writes"] += 1
        status = _LIVE_STATUS_OK
    return bytes((0x82, seq, status, addr_hi, addr_lo, length, 0, 0))


def _live_read_ram(state: VirtualEcuState, seq: int, raw: bytes) -> bytes:
    addr_hi, addr_lo, length = raw[2], raw[3], raw[4]
    addr = (addr_hi << 8) | addr_lo
    out_bytes = [0, 0, 0]
    if not (1 <= length <= _LIVE_MAX_CHUNK):
        status = _LIVE_STATUS_LEN_ERR
    elif addr + length > len(state.rom):
        status = _LIVE_STATUS_RANGE_ERR
    else:
        for i in range(length):
            out_bytes[i] = state.live_ram_patches.get(addr + i, state.rom[addr + i])
        status = _LIVE_STATUS_OK
    return bytes((0x83, seq, status, addr_hi, addr_lo, *out_bytes))


def _live_revert_all(state: VirtualEcuState, seq: int, _raw: bytes) -> bytes:
    cleared = len(state.live_ram_patches)
    state.live_ram_patches.clear()
    state.stats["live_tuning_reverts"] += 1
    return bytes((0x84, seq, _LIVE_STATUS_OK, (cleared >> 8) & 0xFF, cleared & 0xFF, 0, 0, 0))


def _live_unmap_range(state: VirtualEcuState, seq: int, raw: bytes) -> bytes:
    addr = (raw[2] << 8) | raw[3]
    length = (raw[4] << 8) | raw[5]
    if length == 0 or addr + length > len(state.rom):
        return bytes((0x85, seq, _LIVE_STATUS_RANGE_ERR, 0, 0, 0, 0, 0))
    cleared = sum(
        1 for key in range(addr, addr + length) if state.live_ram_patches.pop(key, None) is not None
    )
    return bytes((0x85, seq, _LIVE_STATUS_OK, (cleared >> 8) & 0xFF, cleared & 0xFF, 0, 0, 0))


_LIVE_HANDLERS = {
    _LIVE_OP_PING: _live_ping,
    _LIVE_OP_WRITE_RAM: _live_write_ram,
    _LIVE_OP_READ_RAM: _live_read_ram,
    _LIVE_OP_REVERT_ALL: _live_revert_all,
    _LIVE_OP_UNMAP_RANGE: _live_unmap_range,
}

_OBD2_SIDS = frozenset({0x01, 0x02, 0x03, 0x04, 0x07, 0x09, 0x0A})
_UDS_SIDS = frozenset(
    {0x10, 0x11, 0x14, 0x19, 0x22, 0x23, 0x27, 0x31, 0x34, 0x36, 0x37, 0x3D, 0x3E}
)
_SSM_SIDS = frozenset({0xA0, 0xA8, 0xB8, 0xBF})

_TELEMETRY_FIELDS: tuple[str, ...] = (
    "rpm",
    "coolant_c",
    "throttle_pct",
    "vbat_v",
    "vss_kmh",
    "timing_deg",
    "iat_c",
)


def _apply_telemetry_cmd(state: VirtualEcuState, msg: dict[str, Any]) -> dict[str, Any]:
    for field_name in _TELEMETRY_FIELDS:
        if field_name in msg and msg[field_name] is not None:
            setattr(state, field_name, float(msg[field_name]))
    return {"ok": True, "cmd": "set_telemetry"}


def _apply_fault_cmd(state: VirtualEcuState, msg: dict[str, Any]) -> dict[str, Any]:
    if msg.get("clear_nrc78"):
        state.nrc78_remaining.clear()
    if "nrc78_sid" in msg and msg["nrc78_sid"] is not None:
        sid = int(msg["nrc78_sid"]) & 0xFF
        count = max(0, int(msg.get("nrc78_count", 1)))
        if count == 0:
            state.nrc78_remaining.pop(sid, None)
        else:
            state.nrc78_remaining[sid] = count
    if "fail_transfer_block" in msg:
        raw_blk = msg["fail_transfer_block"]
        state.fail_transfer_block = None if raw_blk is None else int(raw_blk) & 0xFF
    if "ecu_corrupted" in msg and msg["ecu_corrupted"] is not None:
        state.ecu_corrupted = bool(msg["ecu_corrupted"])
    return {"ok": True, "cmd": "set_fault"}


_IDENTITY_FIELDS: tuple[str, ...] = (
    "sw_version",
    "cal_id",
    "part_number",
    "hw_number",
    "vin",
)


def _apply_identity_cmd(state: VirtualEcuState, msg: dict[str, Any]) -> dict[str, Any]:
    for field_name in _IDENTITY_FIELDS:
        if field_name in msg and msg[field_name] is not None:
            setattr(state, field_name, str(msg[field_name]))
    return {"ok": True, "cmd": "set_identity"}


def _apply_dtcs_cmd(state: VirtualEcuState, msg: dict[str, Any]) -> dict[str, Any]:
    if "confirmed" in msg and msg["confirmed"] is not None:
        state.obd_confirmed_dtcs = [int(x) & 0xFFFF for x in msg["confirmed"]]
    if "pending" in msg and msg["pending"] is not None:
        state.obd_pending_dtcs = [int(x) & 0xFFFF for x in msg["pending"]]
    if "permanent" in msg and msg["permanent"] is not None:
        state.obd_permanent_dtcs = [int(x) & 0xFFFF for x in msg["permanent"]]
    if "uds" in msg and msg["uds"] is not None:
        state.uds_dtcs = [(int(pair[0]) & 0xFFFFFF, int(pair[1]) & 0xFF) for pair in msg["uds"]]
    if "ssm_active" in msg and msg["ssm_active"] is not None:
        state.ssm_dtc_active = bool(msg["ssm_active"])
    if "freeze_frame_dtc" in msg:
        ff = msg["freeze_frame_dtc"]
        state.obd_freeze_frame_dtc = None if ff is None else int(ff) & 0xFFFF
    return {"ok": True, "cmd": "set_dtcs"}


class VirtualEcuCore:
    """Toolkit-free, stdlib-only VirtualECU simulator state machine."""

    def __init__(self) -> None:
        self.state = VirtualEcuState()
        self.isotp = IsoTpEcuLink()

    def reset(self) -> None:
        """Reset ROM image, telemetry, DTCs, faults, logs, and ISO-TP state."""
        self.state = VirtualEcuState()
        self.isotp.reset()

    def broadcast_frame(self) -> tuple[int, bytes]:
        """Encode the periodic CAN ID ``0x200`` DBC telemetry frame."""
        return encode_dbc_telemetry_frame(
            rpm=self.state.rpm,
            coolant_c=self.state.coolant_c,
            throttle_pct=self.state.throttle_pct,
            vbat_v=self.state.vbat_v,
        )

    def _dispatch_payload(self, req: bytes, *, allow_uds_and_ssm: bool) -> list[bytes]:
        if not req:
            return []
        sid = req[0]
        responses: list[bytes] = []

        rem = self.state.nrc78_remaining.get(sid, 0)
        if rem > 0:
            self.state.nrc78_remaining[sid] = rem - 1
            if self.state.nrc78_remaining[sid] <= 0:
                self.state.nrc78_remaining.pop(sid, None)
            self.state.stats["nrc78_emitted"] += 1
            responses.append(bytes((0x7F, sid, 0x78)))

        real_resp: bytes | None = None
        if sid in _OBD2_SIDS:
            real_resp = handle_obd2_request(self.state, req)
        elif allow_uds_and_ssm and sid in _UDS_SIDS:
            real_resp = handle_uds_request(self.state, req)
        elif allow_uds_and_ssm and sid in _SSM_SIDS:
            real_resp = handle_ssm_payload(self.state, req)
        elif allow_uds_and_ssm:
            real_resp = bytes((0x7F, sid, 0x11))

        if real_resp is not None:
            responses.append(real_resp)
        return responses

    def _handle_live_tuning_frame(self, data: bytes) -> bytes:
        raw = bytes(data)
        if len(raw) != _LIVE_FRAME_LEN:
            return bytes((0xFF, 0x00, _LIVE_STATUS_INVALID_FORMAT, 0, 0, 0, 0, 0))
        self.state.stats["live_tuning_requests"] += 1
        opcode, seq = raw[0], raw[1]
        handler = _LIVE_HANDLERS.get(opcode)
        if handler is None:
            return bytes((0xFF, seq, _LIVE_STATUS_UNSUPPORTED, 0, 0, 0, 0, 0))
        return handler(self.state, seq, raw)

    def handle_can_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timestamp: float | None = None,
    ) -> list[tuple[int, bytes, bool]]:
        """Process an incoming tester CAN frame and return ECU response CAN frames."""
        ts = time.monotonic() if timestamp is None else float(timestamp)
        self.state.stats["can_rx_frames"] += 1
        self.state.tx_log.append(
            {
                "can_id": int(can_id),
                "data_hex": bytes(data).hex().upper(),
                "is_extended_id": bool(is_extended_id),
                "is_remote_frame": bool(is_remote_frame),
                "timestamp": ts,
            }
        )
        if is_extended_id or is_remote_frame:
            return []
        if can_id == LIVE_TUNING_TX_CAN_ID:
            resp = self._handle_live_tuning_frame(data)
            self.state.stats["can_tx_frames"] += 1
            return [(LIVE_TUNING_RX_CAN_ID, resp, False)]
        if can_id not in (OBD2_FUNCTIONAL_TX_ID, ECU_REQUEST_CAN_ID):
            return []

        emit_now, completed_req = self.isotp.feed_can_frame(data)
        out: list[tuple[int, bytes, bool]] = [(ECU_RESPONSE_CAN_ID, f, False) for f in emit_now]

        if completed_req is not None:
            allow_uds_and_ssm = can_id == ECU_REQUEST_CAN_ID
            for payload in self._dispatch_payload(
                completed_req, allow_uds_and_ssm=allow_uds_and_ssm
            ):
                out.extend(
                    (ECU_RESPONSE_CAN_ID, frame, False)
                    for frame in self.isotp.start_response(payload)
                )

        self.state.stats["can_tx_frames"] += len(out)
        return out

    def handle_kline_bytes(self, raw: bytes) -> bytes:
        """Process one SSM2 K-Line request packet and return the framed K-Line response."""
        self.state.stats["kline_requests"] += 1
        dst, src, payload = decode_ssm_kline_packet(raw)
        if dst != SSM_ECU_DST or src != SSM_TESTER_SRC:
            return b""
        resp_payload = handle_ssm_payload(self.state, payload)
        return encode_ssm_kline_packet(resp_payload, dst=SSM_TESTER_SRC, src=SSM_ECU_DST)

    def handle_control(self, cmd: str, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Handle VirtualEcuCore-specific control commands, returning None if unhandled."""
        if cmd == "set_vbat":
            self.state.vbat_v = float(msg["voltage"])
            return {"ok": True, "vbat_v": self.state.vbat_v}
        if cmd == "clear_tx_log":
            self.state.tx_log.clear()
            return {"ok": True, "cmd": "clear_tx_log"}
        handlers = {
            "set_telemetry": _apply_telemetry_cmd,
            "set_fault": _apply_fault_cmd,
            "set_dtcs": _apply_dtcs_cmd,
            "set_identity": _apply_identity_cmd,
        }
        handler = handlers.get(cmd)
        return handler(self.state, msg) if handler is not None else None

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of current VirtualECU state."""
        return {
            "stats": dict(self.state.stats),
            "tx_log": list(self.state.tx_log),
            "ecu_corrupted": self.state.ecu_corrupted,
            "vbat_v": self.state.vbat_v,
            "session": self.state.diagnostic_session,
            "security_unlocked": self.state.security_unlocked,
            "nrc78_remaining": {str(k): v for k, v in self.state.nrc78_remaining.items()},
            "fail_transfer_block": self.state.fail_transfer_block,
            "live_ram_patches": {
                f"0x{k:04X}": v for k, v in sorted(self.state.live_ram_patches.items())
            },
            "live_ram_patch_count": len(self.state.live_ram_patches),
            "eeprom_hex": bytes(self.state.eeprom).hex().upper(),
            "identity": {
                "sw_version": self.state.sw_version,
                "cal_id": self.state.cal_id,
                "part_number": self.state.part_number,
                "hw_number": self.state.hw_number,
                "vin": self.state.vin,
            },
            "dtcs": {
                "confirmed": list(self.state.obd_confirmed_dtcs),
                "pending": list(self.state.obd_pending_dtcs),
                "permanent": list(self.state.obd_permanent_dtcs),
                "uds": [[code, status] for code, status in self.state.uds_dtcs],
                "ssm_active": self.state.ssm_dtc_active,
            },
        }
