"""Self-contained TCP JSON-lines CAN and K-Line transports for VirtualECU."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import socket
import threading
import time
from typing import Any

from nulz_studio_sdk import (
    DiscoveredDevice,
    FrameRecord,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
)

VIRTUAL_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"
VIRTUAL_CAN_PROVIDER_ID = "e2e-virtual-can"
VIRTUAL_KLINE_PROVIDER_ID = "e2e-virtual-kline"
_RX_WAKE = object()


def _parse_host_port(raw_addr: str) -> tuple[str, int]:
    text = raw_addr.strip()
    host, sep, port_str = text.rpartition(":")
    if not sep or not host or not port_str:
        raise TransportError(f"invalid VirtualECU address {raw_addr!r}; expected host:port")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise TransportError(f"invalid VirtualECU port in {raw_addr!r}") from exc
    if not (1 <= port <= 65535):
        raise TransportError(f"VirtualECU port out of range: {port}")
    return host.strip("[]"), port


def _resolve_target_addr(config: TransportConfig) -> tuple[str, int]:
    channel = str(config.channel or "").strip()
    if ":" in channel:
        return _parse_host_port(channel)
    env_addr = os.environ.get(VIRTUAL_ECU_ADDR_ENV, "").strip()
    if env_addr:
        return _parse_host_port(env_addr)
    raise TransportError(
        f"VirtualECU address not configured; set channel='host:port' or {VIRTUAL_ECU_ADDR_ENV}"
    )


class _TcpJsonLines:
    def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout_s)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock.settimeout(0.25)
        self._send_lock = threading.Lock()
        self._buf = bytearray()
        self._closed = False
        self.eof = False

    def send(self, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            if self._closed:
                raise TransportError("VirtualECU connection is closed")
            try:
                self._sock.sendall(raw)
            except OSError as exc:
                raise TransportError(f"VirtualECU send failed: {exc}") from exc

    def recv_json(self, timeout_s: float = 1.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._buf[:nl]).strip()
                del self._buf[: nl + 1]
                if not line:
                    continue
                obj = json.loads(line.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise TransportError("expected JSON object from VirtualECU server")
                return obj
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return None
            self._sock.settimeout(min(remaining, 0.2))
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                continue
            except OSError as exc:
                self.eof = True
                raise TransportError(f"VirtualECU receive failed: {exc}") from exc
            if not chunk:
                self.eof = True
                return None
            self._buf.extend(chunk)

    def close(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()


class VirtualCanConnection(TransportConnection):
    """CAN frame connection speaking TCP JSON-lines to VirtualECU."""

    supports_non_intrusive_vbatt = True

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        self._state_lock = threading.Lock()
        self._fatal_error: TransportError | None = None
        self._link: _TcpJsonLines | None = None
        self._rx_queue: queue.Queue[FrameRecord | object] = queue.Queue()
        self._vbat_lock = threading.Lock()
        self._vbat_event = threading.Event()
        self._vbat_value: float | None = None
        self._sub_event = threading.Event()
        self._stop_event = threading.Event()
        self._reader_thread: threading.Thread | None = None

    def _check_rx_state(self) -> None:
        with self._state_lock:
            fatal = self._fatal_error
            is_open = self._open
        if fatal is not None:
            raise fatal
        if not is_open:
            raise TransportError("VirtualCAN connection is closed")

    def _record_fatal(self, message: str) -> None:
        if self._stop_event.is_set():
            return
        with self._state_lock:
            if self._fatal_error is None:
                self._fatal_error = TransportError(message)
        self._vbat_value = None
        self._vbat_event.set()
        self._sub_event.set()
        self._rx_queue.put(_RX_WAKE)

    def _is_active(self) -> bool:
        with self._state_lock:
            return self._open and self._fatal_error is None

    def _install_link(self, link: _TcpJsonLines, thread: threading.Thread) -> bool:
        with self._state_lock:
            if self._open:
                return False
            self._link = link
            self._fatal_error = None
            self._reader_thread = thread
            return True

    def _finalize_open(self, link: _TcpJsonLines) -> TransportError | None:
        with self._state_lock:
            if self._fatal_error is not None:
                return self._fatal_error
            if self._link is not link:
                return TransportError("VirtualCAN connection was closed during open")
            self._open = True
            return None

    def _await_subscribe(self, link: _TcpJsonLines) -> None:
        link.send({"type": "can_subscribe", "listen_only": bool(self.config.listen_only)})
        if not self._sub_event.wait(timeout=5.0):
            raise TransportError("VirtualECU CAN subscribe handshake timed out")
        with self._state_lock:
            fatal = self._fatal_error
        if fatal is not None:
            raise fatal

    def open(self) -> None:
        with self._state_lock:
            if self._open:
                return
        host, port = _resolve_target_addr(self.config)
        try:
            link = _TcpJsonLines(host, port)
        except OSError as exc:
            raise TransportError(f"failed to connect to VirtualECU {host}:{port}: {exc}") from exc
        self.flush()
        self._stop_event.clear()
        self._sub_event.clear()
        self._vbat_event.clear()
        self._vbat_value = None
        thread = threading.Thread(target=self._read_loop, daemon=True)
        if not self._install_link(link, thread):
            link.close()
            return
        thread.start()
        try:
            self._await_subscribe(link)
        except BaseException:
            self.close()
            raise
        err = self._finalize_open(link)
        if err is not None:
            self.close()
            raise err

    def _handle_message(self, msg: dict[str, Any]) -> bool:
        mtype = msg.get("type")
        if mtype == "can_frame":
            try:
                data = bytes.fromhex(str(msg["data_hex"]))
                now = time.monotonic()
                rec = FrameRecord(
                    arbitration_id=int(msg["can_id"]),
                    data=data,
                    timestamp=float(msg.get("timestamp", now)),
                    received_monotonic=now,
                    is_extended_id=bool(msg.get("is_extended_id", False)),
                    dlc=len(data),
                )
            except (KeyError, ValueError, TypeError) as exc:
                self._record_fatal(f"VirtualECU CAN malformed frame: {exc}")
                return False
            self._rx_queue.put(rec)
        elif mtype == "vbat":
            try:
                self._vbat_value = float(msg["voltage"])
            except (KeyError, ValueError, TypeError) as exc:
                self._record_fatal(f"VirtualECU CAN malformed vbat payload: {exc}")
                return False
            self._vbat_event.set()
        elif mtype == "subscribed":
            self._sub_event.set()
        return True

    def _read_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._state_lock:
                link = self._link
            if link is None or link.eof:
                self._record_fatal("VirtualECU CAN connection closed unexpectedly (EOF)")
                break
            try:
                msg = link.recv_json(timeout_s=0.2)
            except (TransportError, ValueError, OSError) as exc:
                self._record_fatal(f"VirtualECU CAN receive failed: {exc}")
                break
            if msg is None:
                continue
            if not self._handle_message(msg):
                break

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        self._check_rx_state()
        try:
            item = (
                self._rx_queue.get_nowait()
                if timeout_s <= 0.0
                else self._rx_queue.get(timeout=timeout_s)
            )
        except queue.Empty:
            self._check_rx_state()
            return None
        if item is _RX_WAKE or not isinstance(item, FrameRecord):
            self._check_rx_state()
            return None
        return item

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del timeout_s
        with self._state_lock:
            fatal = self._fatal_error
            is_open = self._open
            link = self._link
        if fatal is not None:
            raise fatal
        if not is_open or link is None:
            raise TransportError("VirtualCAN connection is closed")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        link.send(
            {
                "type": "can_tx",
                "can_id": int(can_id),
                "data_hex": bytes(data).hex().upper(),
                "is_extended_id": bool(is_extended_id),
                "is_remote_frame": bool(is_remote_frame),
            }
        )

    def read_battery_voltage(self) -> float | None:
        with self._state_lock:
            if not self._open or self._link is None or self._fatal_error is not None:
                return None
            link = self._link
        with self._vbat_lock:
            self._vbat_event.clear()
            self._vbat_value = None
            try:
                link.send({"type": "vbat_read"})
            except TransportError:
                return None
            if not self._vbat_event.wait(timeout=2.0):
                return None
            if not self._is_active():
                return None
            return self._vbat_value

    def flush(self) -> None:
        while True:
            try:
                self._rx_queue.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        with self._state_lock:
            self._open = False
            link = self._link
            self._link = None
            thread = self._reader_thread
            self._reader_thread = None
        self._stop_event.set()
        self._vbat_value = None
        self._vbat_event.set()
        self._sub_event.set()
        self._rx_queue.put(_RX_WAKE)
        if link is not None:
            link.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


class VirtualKlineConnection(TransportConnection):
    """K-Line byte-stream connection speaking TCP JSON-lines to VirtualECU."""

    supports_non_intrusive_vbatt = True

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        self._link: _TcpJsonLines | None = None
        self._rx_buf = bytearray()
        self._io_lock = threading.Lock()
        self._baudrate = int(config.bitrate)

    def open(self) -> None:
        if self._open:
            return
        host, port = _resolve_target_addr(self.config)
        try:
            self._link = _TcpJsonLines(host, port)
        except OSError as exc:
            raise TransportError(f"failed to connect to VirtualECU {host}:{port}: {exc}") from exc
        self._baudrate = int(self.config.bitrate)
        self._open = True

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        raw = bytes(data)
        with self._io_lock:
            if not self._open or self._link is None:
                raise TransportError("VirtualKline connection is closed")
            if self.config.listen_only:
                raise TransportError("cannot transmit in listen-only mode")
            self._link.send({"type": "kline_tx", "data_hex": raw.hex().upper()})
            resp = self._link.recv_json(timeout_s=2.0)
            if resp is None:
                raise TransportError("VirtualECU K-Line response timed out")
            if resp.get("type") == "error":
                raise TransportError(str(resp.get("error", "VirtualECU K-Line error")))
            if not strip_echo:
                self._rx_buf.extend(raw)
            self._rx_buf.extend(bytes.fromhex(str(resp.get("data_hex", ""))))
            return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        with self._io_lock:
            if not self._open:
                raise TransportError("VirtualKline connection is closed")
            n = max(0, int(size))
            out = bytes(self._rx_buf[:n])
            del self._rx_buf[:n]
            return out

    def flush(self) -> None:
        with self._io_lock:
            self._rx_buf.clear()

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if not self._open or self._link is None:
            raise TransportError("VirtualKline connection is closed")
        if self.config.listen_only:
            raise TransportError("cannot run K-Line fast_init in listen-only mode")
        if request is None or len(request) == 0:
            return None
        self.write_bytes(bytes(request), strip_echo=True)
        return self.read_bytes(4096)

    def set_baudrate(self, baudrate: int) -> None:
        if isinstance(baudrate, bool):
            raise TypeError("baudrate must be a positive integer")
        baud = int(baudrate)
        if baud <= 0:
            raise ValueError(f"baudrate must be positive, got {baud}")
        with self._io_lock:
            if not self._open or self._link is None:
                raise TransportError("VirtualKline connection is closed")
            self._link.send({"type": "kline_set_baudrate", "baudrate": baud})
            resp = self._link.recv_json(timeout_s=2.0)
            if resp is None:
                raise TransportError("VirtualECU kline_set_baudrate timed out")
            if resp.get("type") == "error":
                raise TransportError(str(resp.get("error", "VirtualECU kline_set_baudrate error")))
            if resp.get("type") != "kline_baudrate":
                raise TransportError(
                    f"unexpected VirtualECU kline_set_baudrate response: {resp.get('type')!r}"
                )
            raw_baud = resp.get("baudrate", baud)
            if isinstance(raw_baud, bool) or not isinstance(raw_baud, int) or raw_baud <= 0:
                raise TransportError(f"invalid VirtualECU kline_baudrate payload: {raw_baud!r}")
            self._baudrate = raw_baud

    @property
    def baudrate(self) -> int:
        return self._baudrate

    def read_battery_voltage(self) -> float | None:
        with self._io_lock:
            if not self._open or self._link is None:
                return None
            self._link.send({"type": "vbat_read"})
            resp = self._link.recv_json(timeout_s=2.0)
            if resp is None or resp.get("type") != "vbat":
                return None
            return float(resp["voltage"])

    def close(self) -> None:
        self._open = False
        with self._io_lock:
            link = self._link
            self._link = None
            self._rx_buf.clear()
        if link is not None:
            link.close()


class VirtualCanTransportProvider(TransportProvider):
    """TransportProvider for the out-of-process VirtualECU CAN bus."""

    provider_id = VIRTUAL_CAN_PROVIDER_ID
    display_name = "E2E Virtual ECU (CAN)"
    kind = "can"
    capabilities = TransportCapabilities(can_frames=True, raw_tx=True, listen_only=True)

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("virtual-can",)

    def discover(self) -> list[DiscoveredDevice]:
        env_addr = os.environ.get(VIRTUAL_ECU_ADDR_ENV, "").strip()
        if not env_addr:
            return []
        return [
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="virtual-can",
                channel=env_addr,
                label=f"VirtualECU CAN ({env_addr})",
                protocol_hint="can",
            )
        ]

    def open(self, config: TransportConfig) -> VirtualCanConnection:
        conn = VirtualCanConnection(config)
        conn.open()
        return conn


class VirtualKlineTransportProvider(TransportProvider):
    """TransportProvider for the out-of-process VirtualECU K-Line bus."""

    provider_id = VIRTUAL_KLINE_PROVIDER_ID
    display_name = "E2E Virtual ECU (K-Line)"
    kind = "kline"
    capabilities = TransportCapabilities(kline_bytes=True, listen_only=True)

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("kline", "ssm")

    def discover(self) -> list[DiscoveredDevice]:
        env_addr = os.environ.get(VIRTUAL_ECU_ADDR_ENV, "").strip()
        if not env_addr:
            return []
        return [
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="kline",
                channel=env_addr,
                label=f"VirtualECU K-Line ({env_addr})",
                protocol_hint="kline",
            )
        ]

    def open(self, config: TransportConfig) -> VirtualKlineConnection:
        conn = VirtualKlineConnection(config)
        conn.open()
        return conn
