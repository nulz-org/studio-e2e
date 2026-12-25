"""In-process ``pyusb`` device stub for ``gs_usb`` / ``candleLight`` adapters."""

from __future__ import annotations

import array
import contextlib
import errno
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Self

from lab.virtual_ecu.client import VirtualEcuCanLink

GS_USB_VID, GS_USB_PID = 0x1D50, 0x606F
GS_USB_EP_IN, GS_USB_EP_OUT = 0x81, 0x02

_USB_REQ_VENDOR_IFACE_OUT, _USB_REQ_VENDOR_IFACE_IN = 0x41, 0xC1
_USB_ENDPOINT_TYPE_BULK = 0x02

_BREQ_HOST_FORMAT, _BREQ_BITTIMING, _BREQ_MODE, _BREQ_BT_CONST = 0x00, 0x01, 0x02, 0x04
_BREQ_ISOTP_INFO, _BREQ_ISOTP_CONFIG, _BREQ_ISOTP_RESET = 0x50, 0x51, 0x52

_GS_CAN_MODE_RESET, _GS_CAN_MODE_START = 0, 1
_GS_CAN_FEATURE_LISTEN_ONLY = 1 << 0
_GS_CAN_FEATURE_HW_TIMESTAMP = 1 << 4
_GS_CAN_FEATURE_BATCH_RX = 1 << 24

_GS_USB_NONE_ECHO_ID = 0xFFFFFFFF
_CAN_EFF_FLAG, _CAN_RTR_FLAG, _CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
_CAN_EFF_MASK, _CAN_SFF_MASK = 0x1FFFFFFF, 0x000007FF

_GS_ISOTP_MAGIC, _GS_ISOTP_PROTOCOL_VER, _GS_ISOTP_PKT_MAGIC = b"ISOT", 1, b"IT"
_GS_ISOTP_FEAT_HW_FILTER, _GS_ISOTP_FEAT_NRC78, _GS_ISOTP_FEAT_EXTENDED = 1 << 0, 1 << 1, 1 << 2
_GS_ISOTP_CFG_ENABLE, _GS_ISOTP_CFG_EXTENDED_ID = 1 << 0, 1 << 1
_GS_ISOTP_CFG_PAD_ENABLE, _GS_ISOTP_CFG_HANDLE_NRC78 = 1 << 2, 1 << 4

_CMD_REQUEST, _CMD_SEND_ONLY, _CMD_RECV_ONLY, _CMD_FLUSH = 1, 2, 3, 4
_OK, _ERR_TIMEOUT, _ERR_N_BS, _ERR_N_CR = 0, 1, 2, 3
_ERR_OVERFLOW, _ERR_SEQ, _ERR_WFT, _ERR_BAD_FRAME = 4, 5, 6, 7
_ERR_BAD_ARG, _ERR_PENDING_MAX, _ERR_CANCELLED = 9, 10, 11

_HOST_FORMAT_STRUCT = struct.Struct("<I")
_BITTIMING_STRUCT = struct.Struct("<5I")
_MODE_STRUCT = struct.Struct("<II")
_BT_CONST_STRUCT = struct.Struct("<10I")
_FRAME_NO_TS_STRUCT = struct.Struct("<IIBBBB8s")
_FRAME_TS_STRUCT = struct.Struct("<IIBBBB8sI")
_ISOTP_INFO_STRUCT = struct.Struct("<4sHHIBBH")
_ISOTP_CONFIG_STRUCT = struct.Struct("<IIIBBBBHHHH")
_ISOTP_HDR_STRUCT = struct.Struct("<2sBBHH")

_DEFAULT_CAN_FEATURES = (
    _GS_CAN_FEATURE_LISTEN_ONLY | _GS_CAN_FEATURE_HW_TIMESTAMP | _GS_CAN_FEATURE_BATCH_RX
)
_DEFAULT_ISOTP_FEATURES = _GS_ISOTP_FEAT_HW_FILTER | _GS_ISOTP_FEAT_NRC78 | _GS_ISOTP_FEAT_EXTENDED
_DEFAULT_CLOCK_HZ = 48_000_000
_MAX_ISOTP_LEN = 4095
_PCI_SF, _PCI_FF, _PCI_CF, _PCI_FC = 0x0, 0x1, 0x2, 0x3
_FS_CTS, _FS_WAIT, _FS_OVERFLOW = 0x0, 0x1, 0x2
_NRC_RESPONSE_PENDING = 0x78


def _parse_ecu_addr(host: str | None, port: int | None, ecu_addr: str | None) -> tuple[str, int]:
    if ecu_addr is not None:
        raw_host, sep, raw_port = ecu_addr.rpartition(":")
        if not sep or not raw_host or not raw_port:
            raise ValueError(f"invalid ecu_addr {ecu_addr!r}; expected host:port")
        return raw_host.strip("[]"), int(raw_port)
    if host is not None and port is not None:
        return str(host), int(port)
    raise ValueError("provide either ecu_addr='host:port' or both host and port")


def _stmin_to_seconds(st_min: int) -> float:
    if 0x00 <= st_min <= 0x7F:
        return st_min / 1000.0
    if 0xF1 <= st_min <= 0xF9:
        return (st_min - 0xF0) / 10_000.0
    return 0.0


def _disconnect_error() -> OSError:
    return OSError(errno.ENODEV, "No such device")


@dataclass(frozen=True)
class _EndpointDesc:
    bmAttributes: int  # noqa: N815
    bEndpointAddress: int  # noqa: N815
    wMaxPacketSize: int  # noqa: N815


class _InterfaceDesc:
    def __init__(self, number: int, endpoints: tuple[_EndpointDesc, ...]) -> None:
        self.bInterfaceNumber = number
        self._endpoints = endpoints

    def __iter__(self) -> object:
        return iter(self._endpoints)


class _ConfigDesc:
    def __init__(self, interfaces: tuple[_InterfaceDesc, ...]) -> None:
        self._interfaces = interfaces

    def __iter__(self) -> object:
        return iter(self._interfaces)


@dataclass
class _IsoTpConfig:
    active: bool = False
    tx_id: int = 0x7E0
    rx_id: int = 0x7E8
    is_extended_id: bool = False
    pad_enable: bool = True
    pad_byte: int = 0x00
    handle_nrc78: bool = True
    rx_block_size: int = 0
    rx_st_min: int = 0
    max_wft: int = 10
    n_bs_ms: int = 1000
    n_cr_ms: int = 1000
    pending_ms: int = 5000
    max_pending_ms: int = 30000


class VirtualGsUsbDevice:
    """``pyusb``-compatible ``gs_usb`` / ``candleLight`` stub backed by ``VirtualEcuCanLink``."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        ecu_addr: str | None = None,
        bus: int = 1,
        address: int = 2,
        serial_number: str = "NULZ-E2E-GSUSB-01",
        product: str = "candleLight E2E Stub",
        manufacturer: str = "nulz-e2e",
        can_features: int = _DEFAULT_CAN_FEATURES,
        enable_hw_isotp: bool = True,
        isotp_features: int = _DEFAULT_ISOTP_FEATURES,
        max_pdu_size: int = 512,
        usb_mps: int = 32,
        connect_timeout_s: float = 5.0,
    ) -> None:
        self._host, self._port = _parse_ecu_addr(host, port, ecu_addr)
        self._connect_timeout_s = float(connect_timeout_s)
        self.idVendor, self.idProduct = GS_USB_VID, GS_USB_PID
        self.bus, self.address = int(bus), int(address)
        self.serial_number, self.product, self.manufacturer = serial_number, product, manufacturer
        self.default_timeout = 1000
        self.can_features, self.enable_hw_isotp = int(can_features), bool(enable_hw_isotp)
        self.isotp_features, self.max_pdu_size, self.usb_mps = (
            int(isotp_features),
            int(max_pdu_size),
            int(usb_mps),
        )
        eps = (
            _EndpointDesc(_USB_ENDPOINT_TYPE_BULK, GS_USB_EP_IN, 64),
            _EndpointDesc(_USB_ENDPOINT_TYPE_BULK, GS_USB_EP_OUT, 64),
        )
        self._config_desc = _ConfigDesc((_InterfaceDesc(0, eps),))

        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._closed = self._disconnected = self._started = False
        self._listen_only = self._hw_timestamps = self._batch_rx = False
        self._device_flags = 0
        self._host_format = 0x0000BEEF
        self._bittiming: tuple[int, int, int, int, int] = (1, 12, 2, 2, 6)
        self._start_mono = time.monotonic()

        self._isotp = _IsoTpConfig()
        self._isotp_reset_gen = 0
        self._can_rx_queue: deque[bytes] = deque(maxlen=4096)
        self._isotp_resp_queue: deque[bytes] = deque()
        self._isotp_fc_queue: deque[bytes] = deque(maxlen=1024)
        self._isotp_data_queue: deque[bytes] = deque(maxlen=1024)
        self.ctrl_log: list[int] = []
        self.mode_log: list[tuple[int, int]] = []
        self.isotp_cfg_log: list[tuple[int, int, int]] = []

        self._link: VirtualEcuCanLink | None = VirtualEcuCanLink(
            self._host, self._port, listen_only=False, timeout_s=self._connect_timeout_s
        )
        self._rx_thread: threading.Thread | None = threading.Thread(
            target=self._rx_loop, name="virtual-gs-usb-rx", daemon=True
        )
        self._rx_thread.start()

    @property
    def isotp_active(self) -> bool:
        with self._cond:
            return self._isotp.active

    @property
    def listen_only(self) -> bool:
        with self._cond:
            return self._listen_only

    def _check_alive(self) -> None:
        if self._disconnected or self._closed:
            raise _disconnect_error()

    def _pack_frame(  # noqa: PLR0913
        self,
        echo_id: int,
        raw_id: int,
        dlc: int,
        payload: bytes,
        *,
        channel: int = 0,
        flags: int = 0,
        hw_ts: bool,
    ) -> bytes:
        padded = payload[:8].ljust(8, b"\x00")
        if hw_ts:
            ts_us = int((time.monotonic() - self._start_mono) * 1_000_000.0) & 0xFFFFFFFF
            return _FRAME_TS_STRUCT.pack(echo_id, raw_id, dlc, channel, flags, 0, padded, ts_us)
        return _FRAME_NO_TS_STRUCT.pack(echo_id, raw_id, dlc, channel, flags, 0, padded)

    def _route_rx_frame(self, can_id: int, data: bytes, *, is_ext: bool) -> None:
        with self._cond:
            if self._disconnected or self._closed or not self._started:
                return
            if self._isotp.active:
                match = can_id == self._isotp.rx_id and is_ext == self._isotp.is_extended_id
                if match and data:
                    target = self._isotp_fc_queue if (data[0] >> 4) == _PCI_FC else None
                    (target if target is not None else self._isotp_data_queue).append(data)
                    self._cond.notify_all()
                return
            raw_id = (can_id & (_CAN_EFF_MASK if is_ext else _CAN_SFF_MASK)) | (
                _CAN_EFF_FLAG if is_ext else 0
            )
            wire = self._pack_frame(
                _GS_USB_NONE_ECHO_ID,
                raw_id,
                min(len(data), 8),
                data,
                hw_ts=self._hw_timestamps,
            )
            self._can_rx_queue.append(wire)
            self._cond.notify_all()

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                while (
                    self._link is None
                    and not self._stop.is_set()
                    and not self._disconnected
                    and not self._closed
                ):
                    self._cond.wait(timeout=0.05)
                if self._stop.is_set() or self._disconnected or self._closed:
                    break
                link = self._link
            if link is None:
                continue
            item = link.recv_frame(timeout_s=0.05)
            if item is not None:
                self._route_rx_frame(item[0], item[1], is_ext=item[2])

    def _reconnect_link_if_needed(self, *, listen_only: bool) -> None:
        with self._cond:
            cur = self._link
            if cur is not None and cur.listen_only == listen_only:
                return
            self._link = None
        if cur is not None:
            cur.close()
        new_link = VirtualEcuCanLink(
            self._host, self._port, listen_only=listen_only, timeout_s=self._connect_timeout_s
        )
        with self._cond:
            if self._disconnected or self._closed:
                new_link.close()
                raise _disconnect_error()
            self._link = new_link
            self._cond.notify_all()

    def _reset_isotp_state_locked(self) -> None:
        self._isotp.active = False
        self._isotp_reset_gen += 1
        self._isotp_resp_queue.clear()
        self._isotp_fc_queue.clear()
        self._isotp_data_queue.clear()
        self._cond.notify_all()

    def _handle_mode_req(self, raw: bytes) -> int:
        mode, req_flags = _MODE_STRUCT.unpack(raw)
        self.mode_log.append((int(mode), int(req_flags)))
        if mode == _GS_CAN_MODE_RESET:
            with self._cond:
                self._started = self._listen_only = self._hw_timestamps = self._batch_rx = False
                self._device_flags = 0
                self._can_rx_queue.clear()
                self._reset_isotp_state_locked()
            return len(raw)
        if mode == _GS_CAN_MODE_START:
            eff_flags = int(req_flags) & self.can_features
            listen_only = bool(eff_flags & _GS_CAN_FEATURE_LISTEN_ONLY)
            self._reconnect_link_if_needed(listen_only=listen_only)
            with self._cond:
                self._started, self._device_flags, self._listen_only = True, eff_flags, listen_only
                self._hw_timestamps = bool(eff_flags & _GS_CAN_FEATURE_HW_TIMESTAMP)
                self._batch_rx = bool(eff_flags & _GS_CAN_FEATURE_BATCH_RX)
                self._start_mono = time.monotonic()
                self._can_rx_queue.clear()
                self._cond.notify_all()
        return len(raw)

    def _handle_isotp_info(self) -> array.array[int]:
        if not self.enable_hw_isotp:
            raise OSError(errno.EPIPE, "USB pipe stall")
        with self._cond:
            active = int(self._isotp.active)
        raw = _ISOTP_INFO_STRUCT.pack(
            _GS_ISOTP_MAGIC,
            _GS_ISOTP_PROTOCOL_VER,
            self.max_pdu_size,
            self.isotp_features,
            active,
            self.usb_mps,
            0,
        )
        return array.array("B", raw)

    def _handle_isotp_config(self, raw: bytes) -> int:
        if not self.enable_hw_isotp:
            raise OSError(errno.EPIPE, "USB pipe stall")
        tx_id, rx_id, flags, pad_b, rx_bs, rx_st, max_wft, n_bs, n_cr, p_ms, max_p = (
            _ISOTP_CONFIG_STRUCT.unpack(raw)
        )
        self.isotp_cfg_log.append((int(tx_id), int(rx_id), int(flags)))
        with self._cond:
            self._isotp_reset_gen += 1
            self._isotp_resp_queue.clear()
            self._isotp_fc_queue.clear()
            self._isotp_data_queue.clear()
            if flags & _GS_ISOTP_CFG_ENABLE:
                self._isotp = _IsoTpConfig(
                    active=True,
                    tx_id=int(tx_id),
                    rx_id=int(rx_id),
                    is_extended_id=bool(flags & _GS_ISOTP_CFG_EXTENDED_ID),
                    pad_enable=bool(flags & _GS_ISOTP_CFG_PAD_ENABLE),
                    pad_byte=int(pad_b) & 0xFF,
                    handle_nrc78=bool(flags & _GS_ISOTP_CFG_HANDLE_NRC78),
                    rx_block_size=int(rx_bs) & 0xFF,
                    rx_st_min=int(rx_st) & 0xFF,
                    max_wft=int(max_wft) & 0xFF,
                    n_bs_ms=int(n_bs) or 1000,
                    n_cr_ms=int(n_cr) or 1000,
                    pending_ms=int(p_ms) or 5000,
                    max_pending_ms=int(max_p) or 30000,
                )
            else:
                self._isotp.active = False
                self._can_rx_queue.clear()
            self._cond.notify_all()
        return len(raw)

    def _handle_isotp_reset(self, raw: bytes) -> int:
        if not self.enable_hw_isotp:
            raise OSError(errno.EPIPE, "USB pipe stall")
        with self._cond:
            self._isotp_reset_gen += 1
            self._isotp_resp_queue.clear()
            self._isotp_fc_queue.clear()
            self._isotp_data_queue.clear()
            self._cond.notify_all()
        return len(raw)

    def _handle_ctrl_out(self, b_request: int, raw: bytes) -> int:
        if b_request == _BREQ_HOST_FORMAT and len(raw) == _HOST_FORMAT_STRUCT.size:
            self._host_format = int(_HOST_FORMAT_STRUCT.unpack(raw)[0])
        elif b_request == _BREQ_BITTIMING and len(raw) == _BITTIMING_STRUCT.size:
            v = _BITTIMING_STRUCT.unpack(raw)
            self._bittiming = (int(v[0]), int(v[1]), int(v[2]), int(v[3]), int(v[4]))
        elif b_request == _BREQ_MODE and len(raw) == _MODE_STRUCT.size:
            return self._handle_mode_req(raw)
        elif b_request == _BREQ_ISOTP_CONFIG and len(raw) == _ISOTP_CONFIG_STRUCT.size:
            return self._handle_isotp_config(raw)
        elif b_request == _BREQ_ISOTP_RESET:
            return self._handle_isotp_reset(raw)
        return len(raw)

    def ctrl_transfer(  # noqa: PLR0913, PLR0917
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int = 0,
        w_index: int = 0,
        data_or_w_length: bytes | bytearray | int | None = None,
        timeout: int | None = None,
    ) -> int | array.array[int]:
        del w_value, w_index, timeout
        with self._cond:
            self._check_alive()
            self.ctrl_log.append(int(b_request))
        if bm_request_type == _USB_REQ_VENDOR_IFACE_IN:
            if b_request == _BREQ_BT_CONST:
                bt = _BT_CONST_STRUCT.pack(
                    self.can_features, _DEFAULT_CLOCK_HZ, 1, 16, 1, 8, 4, 1, 1024, 1
                )
                return array.array("B", bt)
            if b_request == _BREQ_ISOTP_INFO:
                return self._handle_isotp_info()
            size = int(data_or_w_length) if isinstance(data_or_w_length, int) else 0
            return array.array("B", bytes(size))
        raw = bytes(data_or_w_length) if isinstance(data_or_w_length, (bytes, bytearray)) else b""
        if bm_request_type == _USB_REQ_VENDOR_IFACE_OUT:
            return self._handle_ctrl_out(b_request, raw)
        return len(raw)

    @staticmethod
    def _pad_isotp(frame: bytes, cfg: _IsoTpConfig) -> bytes:
        if cfg.pad_enable and len(frame) < 8:
            return frame + bytes((cfg.pad_byte,)) * (8 - len(frame))
        return frame

    def _wait_isotp_frame(
        self, q: deque[bytes], deadline: float, reset_gen: int
    ) -> tuple[str, bytes]:
        with self._cond:
            while not q:
                self._check_alive()
                if self._isotp_reset_gen != reset_gen or not self._isotp.active:
                    return "cancelled", b""
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return "timeout", b""
                self._cond.wait(timeout=min(rem, 0.05))
            return "ok", q.popleft()

    def _send_can_frame(
        self,
        link: VirtualEcuCanLink,
        arb_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
    ) -> None:
        try:
            link.send_frame(
                arb_id,
                data,
                is_extended_id=is_extended_id,
                is_remote_frame=is_remote_frame,
            )
        except OSError as exc:
            with self._cond:
                if self._disconnected or self._closed or exc.errno is None:
                    raise _disconnect_error() from exc
            raise

    def _send_isotp_can(self, cfg: _IsoTpConfig, data: bytes) -> None:
        with self._cond:
            self._check_alive()
            if self._listen_only:
                raise OSError(errno.EPERM, "cannot transmit in listen-only mode")
            link = self._link
        if link is None:
            raise _disconnect_error()
        self._send_can_frame(link, cfg.tx_id, data, is_extended_id=cfg.is_extended_id)

    def _await_fc(
        self, cfg: _IsoTpConfig, reset_gen: int, overall_deadline: float
    ) -> tuple[int, int, float]:
        wft = 0
        while True:
            fc_dl = min(overall_deadline, time.monotonic() + (cfg.n_bs_ms / 1000.0))
            state, fc = self._wait_isotp_frame(self._isotp_fc_queue, fc_dl, reset_gen)
            if state == "cancelled":
                return _ERR_CANCELLED, 0, 0.0
            if state == "timeout" or len(fc) < 3:
                return _ERR_N_BS, 0, 0.0
            fs = fc[0] & 0x0F
            if fs == _FS_WAIT:
                wft += 1
                if cfg.max_wft and wft > cfg.max_wft:
                    return _ERR_WFT, 0, 0.0
                continue
            if fs == _FS_OVERFLOW:
                return _ERR_OVERFLOW, 0, 0.0
            if fs != _FS_CTS:
                return _ERR_BAD_FRAME, 0, 0.0
            return _OK, int(fc[1]), _stmin_to_seconds(int(fc[2]))

    def _isotp_send_pdu(
        self, cfg: _IsoTpConfig, pdu: bytes, reset_gen: int, deadline: float
    ) -> int:
        if not pdu or len(pdu) > min(self.max_pdu_size, _MAX_ISOTP_LEN):
            return _ERR_BAD_ARG
        with self._cond:
            self._isotp_fc_queue.clear()
        if len(pdu) <= 7:
            self._send_isotp_can(cfg, self._pad_isotp(bytes((len(pdu),)) + pdu, cfg))
            return _OK
        total = len(pdu)
        self._send_isotp_can(
            cfg, bytes(((_PCI_FF << 4) | ((total >> 8) & 0x0F), total & 0xFF)) + pdu[:6]
        )
        status, block_size, st_min_s = self._await_fc(cfg, reset_gen, deadline)
        offset, seq, in_block = 6, 1, 0
        while status == _OK and offset < total:
            if st_min_s > 0.0:
                time.sleep(st_min_s)
            chunk = pdu[offset : offset + 7]
            offset += len(chunk)
            self._send_isotp_can(cfg, self._pad_isotp(bytes(((_PCI_CF << 4) | seq,)) + chunk, cfg))
            seq = (seq + 1) & 0x0F
            in_block += 1
            if offset < total and block_size > 0 and in_block >= block_size:
                in_block = 0
                status, block_size, st_min_s = self._await_fc(cfg, reset_gen, deadline)
        return status

    def _isotp_recv_cf_loop(
        self, cfg: _IsoTpConfig, first_frame: bytes, reset_gen: int, deadline: float
    ) -> tuple[int, bytes]:
        total = ((first_frame[0] & 0x0F) << 8) | first_frame[1]
        if total < 8 or total > _MAX_ISOTP_LEN:
            return _ERR_BAD_FRAME, b""
        if total > self.max_pdu_size:
            return _ERR_OVERFLOW, b""
        buf = bytearray(first_frame[2:8])
        fc = self._pad_isotp(bytes((0x30, cfg.rx_block_size, cfg.rx_st_min, 0, 0, 0, 0, 0)), cfg)
        self._send_isotp_can(cfg, fc)
        expected_sn, err = 1, _OK
        while len(buf) < total and err == _OK:
            cf_dl = min(deadline, time.monotonic() + (cfg.n_cr_ms / 1000.0))
            state, cf = self._wait_isotp_frame(self._isotp_data_queue, cf_dl, reset_gen)
            if state == "cancelled":
                err = _ERR_CANCELLED
            elif state == "timeout":
                err = _ERR_N_CR
            elif not cf or ((cf[0] >> 4) & 0x0F) != _PCI_CF:
                err = _ERR_BAD_FRAME
            elif (cf[0] & 0x0F) != expected_sn:
                err = _ERR_SEQ
            else:
                take = min(total - len(buf), len(cf) - 1, 7)
                buf.extend(cf[1 : 1 + take])
                expected_sn = (expected_sn + 1) & 0x0F
        return (err, bytes(buf[:total])) if err == _OK else (err, b"")

    def _isotp_recv_pdu(
        self, cfg: _IsoTpConfig, reset_gen: int, deadline: float
    ) -> tuple[int, bytes]:
        while True:
            state, data = self._wait_isotp_frame(self._isotp_data_queue, deadline, reset_gen)
            if state != "ok":
                return (_ERR_CANCELLED if state == "cancelled" else _ERR_TIMEOUT), b""
            if not data:
                continue
            pci = (data[0] >> 4) & 0x0F
            if pci == _PCI_SF:
                sf_len = data[0] & 0x0F
                if 1 <= sf_len <= 7 and sf_len <= len(data) - 1:
                    return _OK, data[1 : 1 + sf_len]
                return _ERR_BAD_FRAME, b""
            if pci == _PCI_FF:
                if len(data) < 8:
                    return _ERR_BAD_FRAME, b""
                return self._isotp_recv_cf_loop(cfg, data, reset_gen, deadline)

    def _isotp_request(
        self, cfg: _IsoTpConfig, pdu: bytes, reset_gen: int, start: float, deadline: float
    ) -> tuple[int, bytes]:
        with self._cond:
            self._isotp_data_queue.clear()
        tx_status = self._isotp_send_pdu(cfg, pdu, reset_gen, deadline)
        if tx_status != _OK:
            return tx_status, b""
        req_sid = pdu[0]
        pending_dl = start + (cfg.max_pending_ms / 1000.0)
        while True:
            rx_status, resp = self._isotp_recv_pdu(cfg, reset_gen, deadline)
            is_nrc78 = (
                rx_status == _OK
                and cfg.handle_nrc78
                and len(resp) >= 3
                and resp[0] == 0x7F
                and resp[1] == req_sid
                and resp[2] == _NRC_RESPONSE_PENDING
            )
            if not is_nrc78:
                return rx_status, resp if rx_status == _OK else b""
            now = time.monotonic()
            if now >= pending_dl:
                return _ERR_PENDING_MAX, b""
            deadline = min(pending_dl, now + (cfg.pending_ms / 1000.0))

    def _handle_isotp_write(self, raw: bytes) -> int:
        if len(raw) < _ISOTP_HDR_STRUCT.size:
            raise OSError(errno.EINVAL, "short candleLight ISO-TP request")
        _magic, seq, cmd, tx_len, timeout_ms = _ISOTP_HDR_STRUCT.unpack_from(raw, 0)
        pdu = raw[_ISOTP_HDR_STRUCT.size : _ISOTP_HDR_STRUCT.size + tx_len]
        start = time.monotonic()
        deadline = start + max(0.05, float(timeout_ms) / 1000.0)
        with self._cond:
            cfg, reset_gen = self._isotp, self._isotp_reset_gen
        if cmd == _CMD_FLUSH:
            with self._cond:
                self._isotp_fc_queue.clear()
                self._isotp_data_queue.clear()
                self._isotp_resp_queue.clear()
            status, resp_pdu = _OK, b""
        elif cmd == _CMD_SEND_ONLY:
            with self._cond:
                self._isotp_data_queue.clear()
            status, resp_pdu = self._isotp_send_pdu(cfg, pdu, reset_gen, deadline), b""
        elif cmd == _CMD_RECV_ONLY:
            status, resp_pdu = self._isotp_recv_pdu(cfg, reset_gen, deadline)
        elif cmd == _CMD_REQUEST:
            status, resp_pdu = self._isotp_request(cfg, pdu, reset_gen, start, deadline)
        else:
            status, resp_pdu = _ERR_BAD_ARG, b""
        elapsed_100us = max(0, min(0xFFFF, round((time.monotonic() - start) * 10_000.0)))
        hdr = _ISOTP_HDR_STRUCT.pack(_GS_ISOTP_PKT_MAGIC, seq, status, len(resp_pdu), elapsed_100us)
        with self._cond:
            self._check_alive()
            self._isotp_resp_queue.append(hdr + resp_pdu)
            self._cond.notify_all()
        return len(raw)

    def _write_raw_can(self, raw: bytes) -> int:
        with self._cond:
            self._check_alive()
            if self._listen_only:
                raise OSError(errno.EPERM, "cannot transmit in listen-only mode")
            hw_ts, link = self._hw_timestamps, self._link
        if link is None:
            raise _disconnect_error()
        st = _FRAME_TS_STRUCT if hw_ts else _FRAME_NO_TS_STRUCT
        for off in range(0, len(raw) - st.size + 1, st.size):
            unpacked = st.unpack_from(raw, off)
            echo_id, raw_id, dlc, ch, flags, raw_data = (
                int(unpacked[0]),
                int(unpacked[1]),
                int(unpacked[2]),
                int(unpacked[3]),
                int(unpacked[4]),
                unpacked[6],
            )
            is_ext, is_rtr, is_err = (
                bool(raw_id & _CAN_EFF_FLAG),
                bool(raw_id & _CAN_RTR_FLAG),
                bool(raw_id & _CAN_ERR_FLAG),
            )
            arb_id = raw_id & (_CAN_EFF_MASK if is_ext else _CAN_SFF_MASK)
            eff_dlc = min(dlc, 8)
            payload = raw_data[:eff_dlc]
            if not is_err:
                self._send_can_frame(
                    link, arb_id, payload, is_extended_id=is_ext, is_remote_frame=is_rtr
                )
            echo = self._pack_frame(
                echo_id, raw_id, eff_dlc, payload, channel=ch, flags=flags, hw_ts=hw_ts
            )
            with self._cond:
                self._can_rx_queue.append(echo)
                self._cond.notify_all()
        return len(raw)

    def write(
        self, endpoint: int, data: bytes | bytearray | memoryview, timeout: int | None = None
    ) -> int:
        del endpoint, timeout
        raw = bytes(data)
        with self._cond:
            self._check_alive()
            isotp_on = self._isotp.active
        if isotp_on and raw[:2] == _GS_ISOTP_PKT_MAGIC:
            return self._handle_isotp_write(raw)
        return self._write_raw_can(raw)

    def read(
        self, endpoint: int, size_or_buffer: int, timeout: int | None = None
    ) -> array.array[int]:
        del endpoint
        cap = max(0, int(size_or_buffer))
        deadline = time.monotonic() + (1.0 if timeout is None else max(0.0, timeout / 1000.0))
        with self._cond:
            while True:
                self._check_alive()
                if self._isotp.active and self._isotp_resp_queue:
                    pkt = self._isotp_resp_queue.popleft()
                    return array.array("B", pkt[:cap] if cap else pkt)
                if not self._isotp.active and self._can_rx_queue:
                    if not self._batch_rx:
                        return array.array("B", self._can_rx_queue.popleft())
                    out = bytearray()
                    while self._can_rx_queue and (
                        not out or len(out) + len(self._can_rx_queue[0]) <= cap
                    ):
                        out.extend(self._can_rx_queue.popleft())
                    return array.array("B", out)
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise OSError(errno.ETIMEDOUT, "Operation timed out")
                self._cond.wait(timeout=min(rem, 0.05))

    def get_active_configuration(self) -> _ConfigDesc:
        with self._cond:
            self._check_alive()
        return self._config_desc

    def set_configuration(self, configuration: int | None = None) -> None:
        del configuration
        with self._cond:
            self._check_alive()

    def set_interface_altsetting(self, interface: int = 0, alternate_setting: int = 0) -> None:
        del interface, alternate_setting
        with self._cond:
            self._check_alive()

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
            self._started = self._listen_only = False
            self._device_flags = 0
            self._can_rx_queue.clear()
            self._reset_isotp_state_locked()

    def _teardown(self, *, disconnected: bool) -> None:
        with self._cond:
            if disconnected:
                self._disconnected = True
            self._closed = True
            self._stop.set()
            link, self._link = self._link, None
            rx_thread, self._rx_thread = self._rx_thread, None
            self._isotp_reset_gen += 1
            self._cond.notify_all()
        if link is not None:
            with contextlib.suppress(OSError):
                link.close()
        if rx_thread is not None and rx_thread is not threading.current_thread():
            rx_thread.join(timeout=2.0)

    def simulate_disconnect(self) -> None:
        """Close the backing virtual link and fail subsequent USB I/O with ``ENODEV``."""
        self._teardown(disconnected=True)

    def close(self) -> None:
        """Close the backing virtual link and stop the RX drain thread."""
        self._teardown(disconnected=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = ["GS_USB_EP_IN", "GS_USB_EP_OUT", "GS_USB_PID", "GS_USB_VID", "VirtualGsUsbDevice"]
