"""ISO 14229-1 UDS request handler for VirtualECU."""

from __future__ import annotations

import struct

from .protocol_state import (
    DEFAULT_SEED,
    EEPROM_BASE_ADDRESS,
    SEED_KEY_XOR,
    TransferState,
    VirtualEcuState,
)


def _read_did_bytes(state: VirtualEcuState, did: int) -> bytes | None:
    if did == 0xF186:
        return bytes((0x02 if state.in_bootloader else state.diagnostic_session,))
    values = {
        0xF181: state.cal_id,
        0xF187: state.part_number,
        0xF189: state.sw_version,
        0xF190: state.vin,
        0xF191: state.hw_number,
        0xF195: state.sw_version,
    }
    text = values.get(did)
    return text.encode("ascii") if text is not None else None


def _decode_addr_len(alfid: int, raw: bytes) -> tuple[int, int] | None:
    addr_len = alfid & 0x0F
    size_len = (alfid >> 4) & 0x0F
    if not (1 <= addr_len <= 4) or not (1 <= size_len <= 4):
        return None
    if len(raw) < addr_len + size_len:
        return None
    addr = int.from_bytes(raw[:addr_len], "big")
    size = int.from_bytes(raw[addr_len : addr_len + size_len], "big")
    return addr, size


def _handle_diag_session(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x10\x13"
    sub = req[1]
    if sub not in (0x01, 0x02, 0x03):
        return b"\x7f\x10\x12"
    state.diagnostic_session = sub
    state.security_unlocked = False
    state.transfer = None
    return bytes((0x50, sub, 0x00, 0x32, 0x01, 0xF4))


def _handle_ecu_reset(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x11\x13"
    sub = req[1]
    if sub != 0x01:
        return b"\x7f\x11\x12"
    state.reset_session()
    state.live_ram_patches.clear()
    state.stats["ecu_resets"] += 1
    return b"\x51\x01"


def _handle_clear_dtc(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) != 4:
        return b"\x7f\x14\x13"
    if req[1:4] != b"\xff\xff\xff":
        return b"\x7f\x14\x31"
    state.uds_dtcs.clear()
    return b"\x54"


def _handle_read_dtc_by_mask(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 3:
        return b"\x7f\x19\x13"
    mask = req[2]
    out = bytearray((0x59, 0x02, 0xFF))
    for dtc24, status in state.uds_dtcs:
        if status & mask:
            out.extend(dtc24.to_bytes(3, "big"))
            out.append(status)
    return bytes(out)


def _handle_read_dtc_snapshot(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 6:
        return b"\x7f\x19\x13"
    dtc24 = int.from_bytes(req[2:5], "big")
    match = next(((d, s) for d, s in state.uds_dtcs if d == dtc24), None)
    if match is None:
        return b"\x7f\x19\x31"
    snap_rpm, snap_ect = state.uds_dtc_snapshots.get(
        dtc24,
        (state.obd_freeze_frame_rpm, state.obd_freeze_frame_coolant_c),
    )
    rpm_raw = max(0, min(0xFFFF, round(snap_rpm * 4.0)))
    ect_raw = max(0, min(0xFF, round(snap_ect + 40.0)))
    return (
        bytes((0x59, 0x04))
        + dtc24.to_bytes(3, "big")
        + bytes((match[1], 0x01, 0x01))
        + struct.pack(">HB", rpm_raw, ect_raw)
    )


def _handle_read_dtc(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x19\x13"
    sub = req[1]
    if sub == 0x02:
        return _handle_read_dtc_by_mask(state, req)
    if sub == 0x04:
        return _handle_read_dtc_snapshot(state, req)
    return b"\x7f\x19\x12"


def _handle_read_did(state: VirtualEcuState, req: bytes) -> bytes:
    body = req[1:]
    if not body or len(body) % 2 != 0:
        return b"\x7f\x22\x13"
    out = bytearray((0x62,))
    for idx in range(0, len(body), 2):
        did = struct.unpack(">H", body[idx : idx + 2])[0]
        val = _read_did_bytes(state, did)
        if val is None:
            return b"\x7f\x22\x31"
        out.extend(body[idx : idx + 2])
        out.extend(val)
    return bytes(out)


def _handle_read_mem(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 4:
        return b"\x7f\x23\x13"
    decoded = _decode_addr_len(req[1], req[2:])
    if decoded is None:
        return b"\x7f\x23\x13"
    addr, size = decoded
    if size <= 0:
        return b"\x7f\x23\x31"
    eep_end = EEPROM_BASE_ADDRESS + len(state.eeprom)
    if addr >= EEPROM_BASE_ADDRESS and addr + size <= eep_end:
        rel = addr - EEPROM_BASE_ADDRESS
        return bytes((0x63,)) + bytes(state.eeprom[rel : rel + size])
    if addr + size > len(state.rom):
        return b"\x7f\x23\x31"
    return bytes((0x63,)) + bytes(state.rom[addr : addr + size])


def _handle_write_mem(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 5:
        return b"\x7f\x3d\x13"
    if not state.security_unlocked:
        return b"\x7f\x3d\x33"
    alfid = req[1]
    addr_len = alfid & 0x0F
    size_len = (alfid >> 4) & 0x0F
    decoded = _decode_addr_len(alfid, req[2:])
    if decoded is None:
        return b"\x7f\x3d\x13"
    addr, size = decoded
    data_off = 2 + addr_len + size_len
    payload = req[data_off:]
    if size <= 0 or len(payload) != size:
        return b"\x7f\x3d\x13"
    eep_end = EEPROM_BASE_ADDRESS + len(state.eeprom)
    if addr < EEPROM_BASE_ADDRESS or addr + size > eep_end:
        return b"\x7f\x3d\x31"
    rel = addr - EEPROM_BASE_ADDRESS
    state.eeprom[rel : rel + size] = payload
    state.stats["eeprom_writes"] += 1
    return bytes((0x7D, alfid)) + req[2:data_off]


def _handle_security_access(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x27\x13"
    sub = req[1]
    if sub == 0x01:
        return b"\x67\x01" + DEFAULT_SEED
    if sub == 0x02:
        expected = bytes(b ^ SEED_KEY_XOR for b in DEFAULT_SEED)
        if req[2:] == expected:
            state.security_unlocked = True
            return b"\x67\x02"
        return b"\x7f\x27\x35"
    return b"\x7f\x27\x12"


def _handle_erase_memory(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) >= 12:
        addr = int.from_bytes(req[4:8], "big")
        size = int.from_bytes(req[8:12], "big")
        if size <= 0 or addr + size > len(state.rom):
            return b"\x7f\x31\x31"
        state.dirty_regions.append((addr, addr + size))
    else:
        state.dirty_regions.append((0, len(state.rom)))
    state.ecu_corrupted = True
    return b"\x71\x01\xff\x00\x00"


def _handle_routine_control(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 4:
        return b"\x7f\x31\x13"
    if req[1] != 0x01:
        return b"\x7f\x31\x12"
    if not state.security_unlocked:
        return b"\x7f\x31\x33"
    rid = struct.unpack(">H", req[2:4])[0]
    if rid == 0xFF00:
        return _handle_erase_memory(state, req)
    if rid == 0xFF01:
        status = 0x01 if (state.ecu_corrupted or state.dirty_regions) else 0x00
        return bytes((0x71, 0x01, 0xFF, 0x01, status))
    return b"\x7f\x31\x31"


def _handle_request_download(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 5:
        return b"\x7f\x34\x13"
    if not state.security_unlocked:
        return b"\x7f\x34\x33"
    decoded = _decode_addr_len(req[2], req[3:])
    if decoded is None:
        return b"\x7f\x34\x13"
    addr, size = decoded
    if size <= 0 or addr + size > len(state.rom):
        return b"\x7f\x34\x31"
    state.transfer = TransferState(address=addr, total_size=size, expected_bsc=1)
    # 0x20: 2-byte maxNumberOfBlockLength = 0x0402 (1026 bytes -> 1024 data bytes).
    return b"\x74\x20\x04\x02"


def _handle_transfer_data(state: VirtualEcuState, req: bytes) -> bytes:
    if len(req) < 2:
        return b"\x7f\x36\x13"
    transfer = state.transfer
    if transfer is None:
        return b"\x7f\x36\x24"
    bsc = req[1]
    if bsc != transfer.expected_bsc:
        return b"\x7f\x36\x73"
    if state.fail_transfer_block is not None and bsc == state.fail_transfer_block:
        state.transfer = None
        state.ecu_corrupted = True
        return b"\x7f\x36\x72"
    chunk = req[2:]
    if len(transfer.buffer) + len(chunk) > transfer.total_size:
        return b"\x7f\x36\x31"
    transfer.buffer.extend(chunk)
    transfer.expected_bsc = (transfer.expected_bsc + 1) & 0xFF
    return bytes((0x76, bsc))


def _handle_transfer_exit(state: VirtualEcuState) -> bytes:
    transfer = state.transfer
    if transfer is None:
        return b"\x7f\x37\x24"
    if len(transfer.buffer) != transfer.total_size:
        state.transfer = None
        return b"\x7f\x37\x24"
    end = transfer.address + len(transfer.buffer)
    state.rom[transfer.address : end] = transfer.buffer
    state.mark_region_written(transfer.address, len(transfer.buffer))
    state.transfer = None
    state.stats["flash_writes_committed"] += 1
    return b"\x77"


def _handle_tester_present(req: bytes) -> bytes | None:
    if len(req) < 2:
        return b"\x7f\x3e\x13"
    sub = req[1]
    if sub == 0x80:
        return None
    if sub == 0x00:
        return b"\x7e\x00"
    return b"\x7f\x3e\x12"


def handle_uds_request(state: VirtualEcuState, req: bytes) -> bytes | None:
    """Dispatch an ISO 14229-1 UDS request payload; returns ``None`` if suppressed."""
    sid = req[0]
    state.stats["uds_requests"] += 1
    handlers = {
        0x10: lambda: _handle_diag_session(state, req),
        0x11: lambda: _handle_ecu_reset(state, req),
        0x14: lambda: _handle_clear_dtc(state, req),
        0x19: lambda: _handle_read_dtc(state, req),
        0x22: lambda: _handle_read_did(state, req),
        0x23: lambda: _handle_read_mem(state, req),
        0x27: lambda: _handle_security_access(state, req),
        0x31: lambda: _handle_routine_control(state, req),
        0x34: lambda: _handle_request_download(state, req),
        0x36: lambda: _handle_transfer_data(state, req),
        0x37: lambda: _handle_transfer_exit(state),
        0x3D: lambda: _handle_write_mem(state, req),
        0x3E: lambda: _handle_tester_present(req),
    }
    handler = handlers.get(sid)
    return handler() if handler is not None else bytes((0x7F, sid, 0x11))
