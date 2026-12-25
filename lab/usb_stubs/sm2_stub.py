"""In-process ``pyusb`` device stub for Scanmatik 2 / 2 Pro USB adapters."""

from __future__ import annotations

import array
import contextlib
import errno
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Self

from lab.virtual_ecu.client import VirtualEcuCanLink, VirtualEcuControlClient, VirtualEcuKlineLink

from .gs_usb_stub import (
    _ConfigDesc,
    _disconnect_error,
    _EndpointDesc,
    _InterfaceDesc,
    _parse_ecu_addr,
    _stmin_to_seconds,
)

if TYPE_CHECKING:
    from collections.abc import Callable

SM2_USB_VID, SM2_USB_PID = 0x20A2, 0x0001
SM2_EP_OUT, SM2_EP_IN = 0x02, 0x81

_USB_ENDPOINT_TYPE_BULK = 0x02
_DEFAULT_CHUNK_SIZE = 64

_HEADER_STRUCT = struct.Struct("<BHB")
_HEADER_SIZE, _HEADER_CHECKSUM_SEED, _MAX_PAYLOAD_SIZE = 4, 0x55, 0x100E

_FIFO_STATUS_STRUCT = struct.Struct("<10H")
_VOLTAGES_STRUCT = struct.Struct("<HH")
_CAN_HEADER_FIXED_STRUCT = struct.Struct("<BBBBIIBBHHH4s")
_CAN_FILTER_STRUCT = struct.Struct("<IIBBBBIIIIIBBBIIIIIBBBB")
_ISOTP_REQ_HEADER_STRUCT = struct.Struct("<BIBIBI")
_DEVICE_INFO_STRUCT = struct.Struct("<IIIIBB")

_CAN_PERIODIC_AREA_SIZE = 10 * 16
_CAN_FILTER_SIZE = _CAN_FILTER_STRUCT.size
_CFG0_GLOBAL_PREFIX_SIZE, _CFG0_SUART_OFFSET = 0x78, 0x11

_OP_KLINE_FIVE_BAUD_INIT, _OP_FAST_INIT, _OP_ISOTP_EXCHANGE = 0x04, 0x08, 0x0B
_OP_FAST_INIT_TIMED, _OP_CAN_SHUTTLE, _OP_SUART_SHUTTLE, _OP_READ_VOLTAGES = 0x10, 0x1C, 0x1D, 0x20
_OP_SET_CONFIG_0, _OP_SET_CONFIG_1, _OP_SET_CONFIG_2, _OP_CLEAR_FIFO_V2 = 0x50, 0x51, 0x52, 0x53
_OP_GET_DEVICE_INFO, _OP_ECHO, _OP_INIT_APP = 0x83, 0x86, 0x88
_OP_ASYNC_CONTINUE, _OP_ASYNC_POLL, _OP_ASYNC_EVENT = 0xFC, 0xFD, 0xFE

_STATUS_SUCCESS, _STATUS_INVALID_PARAMETER, _STATUS_UNSUCCESSFUL = 0x00, 0x01, 0x06
_STATUS_REQUEST_REJECTED, _STATUS_NO_RESPONSE, _STATUS_UNSUPPORTED = 0x08, 0x0B, 0x18

_CAN_ID_EXT_FLAG, _CAN_ID_SFF_MASK, _CAN_ID_EFF_MASK = 0x80000000, 0x000007FF, 0x1FFFFFFF
_FILTER_PASS, _FILTER_BLOCK, _FILTER_FLOW_CONTROL = 0, 1, 2
_FIFO_CLEAR_SUART_RX, _FIFO_CLEAR_CAN0_RX = 0x0002, 0x0020
_FIFO_CLEAR_CAN1_RX, _FIFO_CLEAR_CAN2_RX = 0x0080, 0x0200
_SUART_WORD_INTER_MSG_GAP, _SUART_WORD_DATA_BYTE = 0x1000, 0x8000
_PCI_SF, _PCI_FF, _PCI_CF, _PCI_FC = 0x0, 0x1, 0x2, 0x3
_FS_CTS, _FS_WAIT = 0x0, 0x1
_NRC_RESPONSE_PENDING = 0x78
_MAX_ISOTP_LEN = 4095


def _header_checksum(code: int, payload_len: int) -> int:
    return ((code & 0xFF) + (payload_len & 0xFF) + ((payload_len >> 8) & 0xFF) + 0x55) & 0xFF


def _encode_packet(code: int, payload: bytes = b"") -> bytes:
    op, length = code & 0xFF, len(payload)
    return _HEADER_STRUCT.pack(op, length, _header_checksum(op, length)) + payload


def _can_block_count(data_len: int) -> int:
    return ((int(data_len) + 7) >> 4) + 1


def _encode_can_record(arb_id: int, data: bytes, *, is_extended_id: bool) -> bytes:
    dlc = len(data)
    rec_len = _can_block_count(dlc) * 16
    wire_id = (arb_id & (_CAN_ID_EFF_MASK if is_extended_id else _CAN_ID_SFF_MASK)) | (
        _CAN_ID_EXT_FLAG if is_extended_id else 0
    )
    return struct.pack("<II", dlc & 0xFF, wire_id) + data + bytes(rec_len - 8 - dlc)


def _decode_can_records(buf: bytes, *, offset: int) -> list[tuple[int, bytes, bool]]:
    frames: list[tuple[int, bytes, bool]] = []
    pos, end = offset, len(buf)
    while end - pos >= 16:
        word0, wire_id = struct.unpack_from("<II", buf, pos)
        dlc = int(word0) & 0xFF
        rec_len = _can_block_count(dlc) * 16
        if dlc > 64 or pos + rec_len > end:
            break
        is_ext = bool(wire_id & _CAN_ID_EXT_FLAG)
        arb_id = int(wire_id) & (_CAN_ID_EFF_MASK if is_ext else _CAN_ID_SFF_MASK)
        frames.append((arb_id, bytes(buf[pos + 8 : pos + 8 + dlc]), is_ext))
        pos += rec_len
    return frames


def _append_kline_checksum(payload: bytes) -> bytes:
    return payload + bytes((sum(payload) & 0xFF,))


def _parse_serial_int(serial_number: str) -> int:
    cleaned = serial_number.strip()
    if cleaned.isdigit():
        return int(cleaned) & 0xFFFFFFFF
    with contextlib.suppress(ValueError):
        return int(cleaned, 16) & 0xFFFFFFFF
    return 100234


@dataclass(frozen=True)
class _CanFilterEntry:
    filter_type: int
    mask_id: int
    pattern_id: int
    is_extended_id: bool
    flow_control_id: int = 0
    pad_byte: int = 0x00


@dataclass
class _CanBusState:
    enabled: bool = False
    mode: int = 2
    listen_only: bool = False
    bitrate: int = 500_000
    tx_timeout_ms: int = 1000
    rx_timeout_ms: int = 1000
    filters: list[_CanFilterEntry] = field(default_factory=list)


def _parse_can_bus_block(raw: bytes) -> _CanBusState:
    if len(raw) < _CAN_HEADER_FIXED_STRUCT.size:
        return _CanBusState()
    en, mode, _mux, flags, br, _fd, n_flt, _r0, tx_to, rx_to, _ex, _pad = (
        _CAN_HEADER_FIXED_STRUCT.unpack_from(raw, 0)
    )
    filters: list[_CanFilterEntry] = []
    pos = _CAN_HEADER_FIXED_STRUCT.size + _CAN_PERIODIC_AREA_SIZE
    for _ in range(int(n_flt)):
        if pos + _CAN_FILTER_SIZE > len(raw):
            break
        f = _CAN_FILTER_STRUCT.unpack_from(raw, pos)
        is_ext = bool(int(f[1]) & _CAN_ID_EXT_FLAG)
        id_mask = _CAN_ID_EFF_MASK if is_ext else _CAN_ID_SFF_MASK
        filters.append(
            _CanFilterEntry(
                int(f[4]),
                int(f[0]) & id_mask,
                int(f[1]) & id_mask,
                is_ext,
                int(f[6]) & id_mask,
                int(f[22]) & 0xFF,
            )
        )
        pos += _CAN_FILTER_SIZE
    return _CanBusState(
        bool(en),
        int(mode),
        bool(flags & 0x01),
        int(br) or 500_000,
        max(100, int(tx_to) or 1000),
        max(100, int(rx_to) or 1000),
        filters,
    )


def _match_can_filters(
    bus: _CanBusState, can_id: int, *, is_extended_id: bool
) -> tuple[bool, _CanFilterEntry | None]:
    if not bus.filters:
        return True, None
    passed, fc_hit = False, None
    for flt in bus.filters:
        if flt.is_extended_id != is_extended_id:
            continue
        if (can_id & flt.mask_id) != (flt.pattern_id & flt.mask_id):
            continue
        if flt.filter_type == _FILTER_BLOCK:
            return False, None
        if flt.filter_type == _FILTER_FLOW_CONTROL:
            passed, fc_hit = True, flt
        elif flt.filter_type == _FILTER_PASS:
            passed = True
    return passed, fc_hit


class VirtualSm2UsbDevice:
    """``pyusb``-compatible Scanmatik 2 Pro USB stub backed by ``VirtualEcuServer``."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        ecu_addr: str | None = None,
        bus: int = 1,
        address: int = 3,
        serial_number: str = "A70001E2",
        product: str = "SM2-USB E2E Stub",
        manufacturer: str = "nulz-e2e",
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        connect_timeout_s: float = 5.0,
    ) -> None:
        self._host, self._port = _parse_ecu_addr(host, port, ecu_addr)
        self._connect_timeout_s = float(connect_timeout_s)
        self.idVendor, self.idProduct = SM2_USB_VID, SM2_USB_PID
        self.bus, self.address, self.iSerialNumber = int(bus), int(address), 0
        self.serial_number, self._serial_int = serial_number, _parse_serial_int(serial_number)
        self.product, self.manufacturer = product, manufacturer
        self.chunk_size = max(_HEADER_SIZE, int(chunk_size))
        eps = (
            _EndpointDesc(_USB_ENDPOINT_TYPE_BULK, SM2_EP_OUT, self.chunk_size),
            _EndpointDesc(_USB_ENDPOINT_TYPE_BULK, SM2_EP_IN, self.chunk_size),
        )
        self._config_desc = _ConfigDesc((_InterfaceDesc(0, eps),))

        self._cond = threading.Condition()
        self._control_lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = self._disconnected = False
        self._tx_buf = bytearray()
        self._pending_reads: deque[bytes] = deque()
        self._can_rx_queues: tuple[deque[tuple[int, bytes, bool]], ...] = (
            deque(maxlen=4096),
            deque(maxlen=4096),
            deque(maxlen=4096),
        )
        self._suart_rx_queue: deque[int] = deque(maxlen=16384)
        self._kline_tx_buf = bytearray()

        self._sync_isotp_active = self._sync_isotp_is_ext = False
        self._sync_isotp_rx_id = 0x7E8
        self._sync_isotp_fc_queue: deque[bytes] = deque(maxlen=256)
        self._sync_isotp_data_queue: deque[bytes] = deque(maxlen=1024)

        self._global_flags = self._vprog_mv = self._vprog_pin_mask = self._vgnd_pin_mask = 0
        self._kline_enabled, self._kline_baudrate = False, 10400
        self._can_buses = [_CanBusState(), _CanBusState(), _CanBusState()]
        self.kline_five_baud_reply = struct.pack("<IBBB", 10400, 0x08, 0x08, 1) + b"\xcc"
        self.kline_fast_init_reply = _append_kline_checksum(b"\x83\xf1\x10\xc1\xef\x8f")
        self.halt_clears = 0
        self.seen_opcodes: list[int] = []

        self._can_link: VirtualEcuCanLink | None = VirtualEcuCanLink(
            self._host, self._port, listen_only=False, timeout_s=self._connect_timeout_s
        )
        self._kline_link: VirtualEcuKlineLink | None = None
        self._control: VirtualEcuControlClient | None = None
        self._rx_thread: threading.Thread | None = threading.Thread(
            target=self._rx_loop, name="virtual-sm2-rx", daemon=True
        )
        self._rx_thread.start()

    def _check_alive(self) -> None:
        if self._disconnected or self._closed:
            raise _disconnect_error()

    def _dispatch_rx_frame(
        self, can_id: int, data: bytes, *, is_ext: bool
    ) -> list[tuple[int, bytes, bool]]:
        auto_fc: list[tuple[int, bytes, bool]] = []
        with self._cond:
            if self._disconnected or self._closed:
                return auto_fc
            if (
                self._sync_isotp_active
                and can_id == self._sync_isotp_rx_id
                and is_ext == self._sync_isotp_is_ext
                and data
            ):
                q = self._sync_isotp_fc_queue if (data[0] >> 4) == _PCI_FC else None
                (q if q is not None else self._sync_isotp_data_queue).append(data)
            for bus_idx, bus_cfg in enumerate(self._can_buses):
                if not bus_cfg.enabled:
                    continue
                ok, fc_hit = _match_can_filters(bus_cfg, can_id, is_extended_id=is_ext)
                if not ok:
                    continue
                need_fc = (
                    fc_hit is not None
                    and not bus_cfg.listen_only
                    and not self._sync_isotp_active
                    and bool(data)
                    and ((data[0] >> 4) & 0x0F) == _PCI_FF
                )
                if need_fc:
                    fc_data = bytes((0x30, 0x00, 0x00)) + bytes((fc_hit.pad_byte,)) * 5
                    auto_fc.append((fc_hit.flow_control_id, fc_data, fc_hit.is_extended_id))
                self._can_rx_queues[bus_idx].append((can_id, data, is_ext))
            self._cond.notify_all()
        return auto_fc

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                link = self._can_link
            if link is None:
                break
            item = link.recv_frame(timeout_s=0.05)
            if item is None:
                continue
            for fc_id, fc_data, fc_ext in self._dispatch_rx_frame(item[0], item[1], is_ext=item[2]):
                with contextlib.suppress(OSError):
                    link.send_frame(fc_id, fc_data, is_extended_id=fc_ext)

    def _fifo_status_bytes(self) -> bytes:
        q = self._can_rx_queues
        return _FIFO_STATUS_STRUCT.pack(
            128, len(q[0]), 128, len(q[1]), 128, len(q[2]), 512, len(self._suart_rx_queue), 64, 0
        )

    def _send_can_frame(
        self, link: VirtualEcuCanLink, arb_id: int, data: bytes, *, is_extended_id: bool
    ) -> None:
        try:
            link.send_frame(arb_id, data, is_extended_id=is_extended_id)
        except OSError as exc:
            with self._cond:
                if self._disconnected or self._closed or exc.errno is None:
                    raise _disconnect_error() from exc
            raise

    def _enqueue_reply(self, status: int, payload: bytes = b"") -> None:
        frame = _encode_packet(status, payload)
        for off in range(0, len(frame), self.chunk_size):
            self._pending_reads.append(frame[off : off + self.chunk_size])
        self._cond.notify_all()

    def _ensure_control(self) -> VirtualEcuControlClient:
        with self._cond:
            self._check_alive()
            if self._control is not None:
                return self._control
        return self._attach_control(
            VirtualEcuControlClient(self._host, self._port, timeout_s=self._connect_timeout_s)
        )

    def _attach_control(self, client: VirtualEcuControlClient) -> VirtualEcuControlClient:
        with self._cond:
            dead = self._closed or self._disconnected
            existing = self._control
            if not dead and existing is None:
                self._control = client
                return client
        with contextlib.suppress(OSError):
            client.close()
        if dead or existing is None:
            raise _disconnect_error()
        return existing

    def _ensure_kline_link(self) -> VirtualEcuKlineLink:
        with self._cond:
            self._check_alive()
            if self._kline_link is None:
                self._kline_link = VirtualEcuKlineLink(
                    self._host, self._port, timeout_s=self._connect_timeout_s
                )
            return self._kline_link

    def _cmd_get_device_info(self, _payload: bytes) -> tuple[int, bytes]:
        return _STATUS_SUCCESS, _DEVICE_INFO_STRUCT.pack(self._serial_int, 42, 0x0100, 0x1070, 2, 0)

    def _cmd_read_voltages(self, _payload: bytes) -> tuple[int, bytes]:
        with self._control_lock:
            try:
                vbatt_v = float(self._ensure_control().get_stats().get("vbat_v", 0.0))
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                with self._cond:
                    dead = self._closed or self._disconnected
                if dead or (isinstance(exc, OSError) and exc.errno == errno.ENODEV):
                    raise _disconnect_error() from exc
                return _STATUS_UNSUCCESSFUL, b""
        vbatt_mv = max(0, min(0xFFFF, round(vbatt_v * 1000.0)))
        with self._cond:
            vprog_mv = self._vprog_mv if self._vprog_pin_mask else 0
        return _STATUS_SUCCESS, _VOLTAGES_STRUCT.pack(vbatt_mv, vprog_mv)

    def _cmd_set_config_0(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < _CFG0_GLOBAL_PREFIX_SIZE:
            return _STATUS_INVALID_PARAMETER, b""
        with self._cond:
            self._global_flags = int(payload[1])
            self._vprog_mv, self._vprog_pin_mask, self._vgnd_pin_mask = struct.unpack_from(
                "<HHH", payload, 0x09
            )
            suart_en, suart_baud = struct.unpack_from("<BI", payload, _CFG0_SUART_OFFSET)
            self._kline_enabled = bool(suart_en)
            if suart_baud:
                self._kline_baudrate = int(suart_baud)
            self._can_buses[0] = _parse_can_bus_block(payload[_CFG0_GLOBAL_PREFIX_SIZE:])
        return _STATUS_SUCCESS, b""

    def _cmd_set_config_1(self, payload: bytes) -> tuple[int, bytes]:
        with self._cond:
            self._can_buses[1] = _parse_can_bus_block(payload)
        return _STATUS_SUCCESS, b""

    def _cmd_set_config_2(self, payload: bytes) -> tuple[int, bytes]:
        with self._cond:
            self._can_buses[2] = _parse_can_bus_block(payload)
            return _STATUS_SUCCESS, self._fifo_status_bytes()

    def _cmd_clear_fifo(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 2:
            return _STATUS_INVALID_PARAMETER, b""
        mask = int(struct.unpack_from("<H", payload, 0)[0])
        with self._cond:
            for bit, q in (
                (_FIFO_CLEAR_CAN0_RX, self._can_rx_queues[0]),
                (_FIFO_CLEAR_CAN1_RX, self._can_rx_queues[1]),
                (_FIFO_CLEAR_CAN2_RX, self._can_rx_queues[2]),
            ):
                if mask & bit:
                    q.clear()
            if mask & _FIFO_CLEAR_SUART_RX:
                self._suart_rx_queue.clear()
                self._kline_tx_buf.clear()
            return _STATUS_SUCCESS, struct.pack("<HH", 128, len(self._can_rx_queues[0]))

    def _cmd_can_shuttle(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 3:
            return _STATUS_INVALID_PARAMETER, b""
        bus_idx, max_rx = struct.unpack_from("<BH", payload, 0)
        if bus_idx not in (0, 1, 2):
            return _STATUS_INVALID_PARAMETER, b""
        tx_frames = _decode_can_records(payload, offset=3)
        with self._cond:
            self._check_alive()
            listen_only, link = self._can_buses[bus_idx].listen_only, self._can_link
        if tx_frames and listen_only:
            return _STATUS_REQUEST_REJECTED, b""
        if tx_frames:
            if link is None:
                raise _disconnect_error()
            for arb_id, data, is_ext in tx_frames:
                self._send_can_frame(link, arb_id, data, is_extended_id=is_ext)
        with self._cond:
            out = bytearray(self._fifo_status_bytes())
            q, count = self._can_rx_queues[bus_idx], 0
            while q and count < int(max_rx):
                arb_id, data, is_ext = q.popleft()
                out.extend(_encode_can_record(arb_id, data, is_extended_id=is_ext))
                count += 1
        return _STATUS_SUCCESS, bytes(out)

    def _wait_sync_isotp(self, q: deque[bytes], deadline: float) -> bytes | None:
        with self._cond:
            while not q:
                self._check_alive()
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                self._cond.wait(timeout=min(rem, 0.05))
            return q.popleft()

    def _sync_isotp_send(
        self,
        link: VirtualEcuCanLink,
        tx_id: int,
        pdu: bytes,
        deadline: float,
        *,
        is_ext: bool,
    ) -> bool:
        if len(pdu) <= 7:
            self._send_can_frame(
                link, tx_id, (bytes((len(pdu),)) + pdu).ljust(8, b"\x00"), is_extended_id=is_ext
            )
            return True
        total = len(pdu)
        ff = bytes(((_PCI_FF << 4) | ((total >> 8) & 0x0F), total & 0xFF)) + pdu[:6]
        self._send_can_frame(link, tx_id, ff, is_extended_id=is_ext)
        fc = self._wait_sync_isotp(self._sync_isotp_fc_queue, deadline)
        while fc is not None and len(fc) >= 3 and (fc[0] & 0x0F) == _FS_WAIT:
            fc = self._wait_sync_isotp(self._sync_isotp_fc_queue, deadline)
        if fc is None or len(fc) < 3 or (fc[0] & 0x0F) != _FS_CTS:
            return False
        bs, st_s, offset, seq, in_block = int(fc[1]), _stmin_to_seconds(int(fc[2])), 6, 1, 0
        while offset < total:
            if st_s > 0.0:
                time.sleep(st_s)
            chunk = pdu[offset : offset + 7]
            offset += len(chunk)
            cf = (bytes(((_PCI_CF << 4) | seq,)) + chunk).ljust(8, b"\x00")
            self._send_can_frame(link, tx_id, cf, is_extended_id=is_ext)
            seq, in_block = (seq + 1) & 0x0F, in_block + 1
            if offset < total and bs > 0 and in_block >= bs:
                in_block = 0
                fc = self._wait_sync_isotp(self._sync_isotp_fc_queue, deadline)
                if fc is None or len(fc) < 3 or (fc[0] & 0x0F) != _FS_CTS:
                    return False
        return True

    def _sync_isotp_recv_ff(
        self,
        link: VirtualEcuCanLink,
        tx_id: int,
        first_frame: bytes,
        deadline: float,
        *,
        is_ext: bool,
    ) -> bytes | None:
        total = ((first_frame[0] & 0x0F) << 8) | first_frame[1]
        if len(first_frame) < 8 or total < 8 or total > _MAX_ISOTP_LEN:
            return None
        buf = bytearray(first_frame[2:8])
        self._send_can_frame(
            link, tx_id, b"\x30\x00\x00\x00\x00\x00\x00\x00", is_extended_id=is_ext
        )
        expected_sn = 1
        while len(buf) < total:
            cf = self._wait_sync_isotp(self._sync_isotp_data_queue, deadline)
            bad = (
                cf is None
                or len(cf) < 2
                or ((cf[0] >> 4) & 0x0F) != _PCI_CF
                or (cf[0] & 0x0F) != expected_sn
            )
            if bad:
                return None
            take = min(total - len(buf), len(cf) - 1, 7)
            buf.extend(cf[1 : 1 + take])
            expected_sn = (expected_sn + 1) & 0x0F
        return bytes(buf[:total])

    def _sync_isotp_recv(
        self, link: VirtualEcuCanLink, tx_id: int, deadline: float, *, is_ext: bool
    ) -> bytes | None:
        while True:
            data = self._wait_sync_isotp(self._sync_isotp_data_queue, deadline)
            if data is None:
                return None
            if not data:
                continue
            pci = (data[0] >> 4) & 0x0F
            if pci == _PCI_SF:
                sf_len = data[0] & 0x0F
                return data[1 : 1 + sf_len] if 1 <= sf_len <= min(7, len(data) - 1) else None
            if pci == _PCI_FF:
                return self._sync_isotp_recv_ff(link, tx_id, data, deadline, is_ext=is_ext)

    def _cmd_isotp_exchange(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < _ISOTP_REQ_HEADER_STRUCT.size + 1:
            return _STATUS_INVALID_PARAMETER, b""
        flags, wire_tx, _tx_ea, wire_rx, rx_ea, _ = _ISOTP_REQ_HEADER_STRUCT.unpack_from(payload, 0)
        pdu = payload[_ISOTP_REQ_HEADER_STRUCT.size :]
        is_ext = bool(wire_tx & _CAN_ID_EXT_FLAG) or bool(wire_rx & _CAN_ID_EXT_FLAG)
        id_mask = _CAN_ID_EFF_MASK if is_ext else _CAN_ID_SFF_MASK
        tx_id, rx_id = int(wire_tx) & id_mask, int(wire_rx) & id_mask
        with self._cond:
            self._check_alive()
            if self._can_buses[0].listen_only:
                return _STATUS_REQUEST_REJECTED, b""
            link = self._can_link
            timeout_s = max(
                1.0,
                max(self._can_buses[0].tx_timeout_ms, self._can_buses[0].rx_timeout_ms) / 1000.0,
            )
            self._sync_isotp_active, self._sync_isotp_rx_id, self._sync_isotp_is_ext = (
                True,
                rx_id,
                is_ext,
            )
            self._sync_isotp_fc_queue.clear()
            self._sync_isotp_data_queue.clear()
        if link is None:
            raise _disconnect_error()
        try:
            deadline = time.monotonic() + timeout_s
            if not self._sync_isotp_send(link, tx_id, pdu, deadline, is_ext=is_ext):
                return _STATUS_NO_RESPONSE, b""
            if not (flags & 0x02):
                return _STATUS_SUCCESS, b""
            while True:
                resp = self._sync_isotp_recv(link, tx_id, deadline, is_ext=is_ext)
                if resp is None:
                    return _STATUS_NO_RESPONSE, b""
                if (
                    len(resp) >= 3
                    and resp[0] == 0x7F
                    and resp[1] == pdu[0]
                    and resp[2] == _NRC_RESPONSE_PENDING
                ):
                    deadline = time.monotonic() + timeout_s
                    continue
                wire_rx_out = rx_id | (_CAN_ID_EXT_FLAG if is_ext else 0)
                ea_out = rx_ea if (flags & 0x01) else 0
                return _STATUS_SUCCESS, struct.pack("<IB", wire_rx_out, ea_out) + resp
        finally:
            with self._cond:
                self._sync_isotp_active = False
                self._sync_isotp_fc_queue.clear()
                self._sync_isotp_data_queue.clear()

    def _forward_kline_packets(self, link: VirtualEcuKlineLink) -> None:
        while self._kline_tx_buf:
            if self._kline_tx_buf[0] != 0x80:
                pkt = bytes(self._kline_tx_buf)
                self._kline_tx_buf.clear()
            elif len(self._kline_tx_buf) >= 4:
                expected = 4 + self._kline_tx_buf[3] + 1
                if len(self._kline_tx_buf) < expected:
                    return
                pkt = bytes(self._kline_tx_buf[:expected])
                del self._kline_tx_buf[:expected]
            else:
                return
            with contextlib.suppress(OSError, TimeoutError):
                link.write_bytes(pkt)
                resp = link.read_bytes(65536)
                if resp:
                    with self._cond:
                        self._suart_rx_queue.extend(_SUART_WORD_DATA_BYTE | b for b in resp)
                        self._suart_rx_queue.append(_SUART_WORD_INTER_MSG_GAP)

    def _cmd_suart_shuttle(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) < 4:
            return _STATUS_INVALID_PARAMETER, b""
        _flags, _reserved, max_rx = struct.unpack_from("<BBH", payload, 0)
        tx_count = (len(payload) - 4) // 2
        if tx_count > 0:
            for w in struct.unpack_from(f"<{tx_count}H", payload, 4):
                if w & _SUART_WORD_DATA_BYTE:
                    self._kline_tx_buf.append(int(w) & 0xFF)
            if self._kline_tx_buf:
                self._forward_kline_packets(self._ensure_kline_link())
        rx_words: list[int] = []
        with self._cond:
            while self._suart_rx_queue and len(rx_words) < int(max_rx):
                rx_words.append(self._suart_rx_queue.popleft())
            out = bytearray(self._fifo_status_bytes())
        if rx_words:
            out.extend(struct.pack(f"<{len(rx_words)}H", *rx_words))
        return _STATUS_SUCCESS, bytes(out)

    def _handle_command(self, op: int, payload: bytes) -> tuple[int, bytes]:
        handlers: dict[int, Callable[[bytes], tuple[int, bytes]]] = {
            _OP_ECHO: lambda p: (_STATUS_SUCCESS, p),
            _OP_INIT_APP: lambda _p: (_STATUS_SUCCESS, b""),
            _OP_GET_DEVICE_INFO: self._cmd_get_device_info,
            _OP_READ_VOLTAGES: self._cmd_read_voltages,
            _OP_SET_CONFIG_0: self._cmd_set_config_0,
            _OP_SET_CONFIG_1: self._cmd_set_config_1,
            _OP_SET_CONFIG_2: self._cmd_set_config_2,
            _OP_CLEAR_FIFO_V2: self._cmd_clear_fifo,
            _OP_CAN_SHUTTLE: self._cmd_can_shuttle,
            _OP_ISOTP_EXCHANGE: self._cmd_isotp_exchange,
            _OP_SUART_SHUTTLE: self._cmd_suart_shuttle,
            _OP_KLINE_FIVE_BAUD_INIT: lambda _p: (_STATUS_SUCCESS, self.kline_five_baud_reply),
            _OP_FAST_INIT: lambda _p: (_STATUS_SUCCESS, self.kline_fast_init_reply),
            _OP_FAST_INIT_TIMED: lambda _p: (_STATUS_SUCCESS, self.kline_fast_init_reply),
        }
        handler = handlers.get(op)
        return (_STATUS_UNSUPPORTED, b"") if handler is None else handler(payload)

    def _drain_tx_buffer(self) -> None:
        while len(self._tx_buf) >= _HEADER_SIZE:
            raw_op, raw_len, raw_chk = _HEADER_STRUCT.unpack_from(self._tx_buf, 0)
            op, length = int(raw_op), int(raw_len)
            if int(raw_chk) != _header_checksum(op, length) or length > _MAX_PAYLOAD_SIZE:
                self._tx_buf.clear()
                return
            total = _HEADER_SIZE + length
            if len(self._tx_buf) < total:
                return
            payload = bytes(self._tx_buf[_HEADER_SIZE:total])
            del self._tx_buf[:total]
            self.seen_opcodes.append(op)
            if op == _OP_ASYNC_POLL:
                with self._cond:
                    self._enqueue_reply(_OP_ASYNC_EVENT, b"")
                continue
            if op == _OP_ASYNC_CONTINUE:
                continue
            status, resp_payload = self._handle_command(op, payload)
            with self._cond:
                self._check_alive()
                self._enqueue_reply(status, resp_payload)

    def write(
        self, endpoint: int, data: bytes | bytearray | memoryview, timeout: int | None = None
    ) -> int:
        del endpoint, timeout
        raw = bytes(data)
        with self._cond:
            self._check_alive()
        self._tx_buf.extend(raw)
        self._drain_tx_buffer()
        return len(raw)

    def read(
        self, endpoint: int, size_or_buffer: int, timeout: int | None = None
    ) -> array.array[int]:
        del endpoint
        cap = max(0, int(size_or_buffer))
        deadline = time.monotonic() + (1.0 if timeout is None else max(0.0, timeout / 1000.0))
        with self._cond:
            while not self._pending_reads:
                self._check_alive()
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise OSError(errno.ETIMEDOUT, "Operation timed out")
                self._cond.wait(timeout=min(rem, 0.05))
            self._check_alive()
            chunk = self._pending_reads.popleft()
            if len(chunk) > cap:
                self._pending_reads.appendleft(chunk[cap:])
                chunk = chunk[:cap]
            return array.array("B", chunk)

    def get_active_configuration(self) -> _ConfigDesc:
        with self._cond:
            self._check_alive()
        return self._config_desc

    def set_configuration(self, configuration: int | None = None) -> None:
        del configuration
        with self._cond:
            self._check_alive()

    def clear_halt(self, endpoint: int) -> None:
        del endpoint
        with self._cond:
            self._check_alive()
            self.halt_clears += 1

    def is_kernel_driver_active(self, interface: int) -> bool:
        del interface
        with self._cond:
            self._check_alive()
        return False

    def detach_kernel_driver(self, interface: int) -> None:
        del interface
        with self._cond:
            self._check_alive()

    def attach_kernel_driver(self, interface: int) -> None:
        del interface
        with self._cond:
            self._check_alive()

    def reset(self) -> None:
        with self._cond:
            self._check_alive()
            self._tx_buf.clear()
            self._pending_reads.clear()
            self._kline_tx_buf.clear()
            for q in self._can_rx_queues:
                q.clear()
            self._suart_rx_queue.clear()
            self._sync_isotp_active = False

    def _teardown(self, *, disconnected: bool) -> None:
        with self._cond:
            if disconnected:
                self._disconnected = True
            self._closed = True
            self._stop.set()
            can_link, self._can_link = self._can_link, None
            kline_link, self._kline_link = self._kline_link, None
            control, self._control = self._control, None
            rx_thread, self._rx_thread = self._rx_thread, None
            self._cond.notify_all()
        for res in (can_link, kline_link, control):
            if res is not None:
                with contextlib.suppress(OSError):
                    res.close()
        if rx_thread is not None and rx_thread is not threading.current_thread():
            rx_thread.join(timeout=2.0)

    def simulate_disconnect(self) -> None:
        """Close backing virtual links and fail subsequent USB I/O with ``ENODEV``."""
        self._teardown(disconnected=True)

    def close(self) -> None:
        """Close backing virtual links and stop the RX drain thread."""
        self._teardown(disconnected=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = ["SM2_EP_IN", "SM2_EP_OUT", "SM2_USB_PID", "SM2_USB_VID", "VirtualSm2UsbDevice"]
