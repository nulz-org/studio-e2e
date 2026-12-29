"""Out-of-process TCP JSON-lines VirtualECU server."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .protocol import VirtualEcuCore


def _parse_positive_baudrate(raw: object) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise TypeError("baudrate must be a positive integer")
    baudrate = int(raw)
    if baudrate <= 0:
        raise ValueError(f"baudrate must be positive, got {baudrate}")
    return baudrate


@dataclass
class _ClientConn:
    sock: socket.socket
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    listen_only: bool = False
    subscribed_can: bool = False
    used_data: bool = False
    closed: bool = False
    kline_baudrate: int | None = None

    def send(self, payload: dict[str, Any]) -> bool:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        return self.send_raw(raw)

    def send_raw(self, raw: bytes) -> bool:
        with self.send_lock:
            if self.closed:
                return False
            try:
                self.sock.sendall(raw)
            except OSError:
                self.closed = True
                return False
        return True

    def close(self) -> None:
        with self.send_lock:
            if self.closed:
                return
            self.closed = True
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self.sock.close()


def _frame_message(
    can_id: int,
    data: bytes,
    *,
    is_extended_id: bool = False,
    timestamp: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "can_frame",
        "can_id": int(can_id),
        "data_hex": bytes(data).hex().upper(),
        "is_extended_id": bool(is_extended_id),
        "timestamp": time.monotonic() if timestamp is None else float(timestamp),
    }


def _normalize_can_frames(
    frames: Any,  # noqa: ANN401
    *,
    source: str,
) -> list[tuple[int, bytes, bool]]:
    normalized: list[tuple[int, bytes, bool]] = []
    for frame in frames:
        if len(frame) == 2:
            can_id, data = frame
            normalized.append((int(can_id), bytes(data), False))
        elif len(frame) == 3:
            can_id, data, is_ext = frame
            normalized.append((int(can_id), bytes(data), bool(is_ext)))
        else:
            raise ValueError(f"{source} entries must have 2 or 3 elements, got {len(frame)}")
    return normalized


def _collect_broadcast_frames(
    core: Any,  # noqa: ANN401
    batch_size: int = 1,
) -> list[tuple[int, bytes, bool]]:
    broadcast_frames_fn = getattr(core, "broadcast_frames", None)
    if callable(broadcast_frames_fn):
        frames: list[tuple[int, bytes, bool]] = []
        for _ in range(max(1, int(batch_size))):
            frames.extend(_normalize_can_frames(broadcast_frames_fn(), source="broadcast_frames()"))
        return frames
    if batch_size > 1:
        broadcast_batch_fn = getattr(core, "broadcast_batch", None)
        if callable(broadcast_batch_fn):
            return _normalize_can_frames(
                broadcast_batch_fn(int(batch_size)),
                source="broadcast_batch()",
            )
        return [
            (int(can_id), bytes(data), False)
            for _ in range(int(batch_size))
            for can_id, data in (core.broadcast_frame(),)
        ]
    can_id, data = core.broadcast_frame()
    return [(int(can_id), bytes(data), False)]


class VirtualEcuServer:
    """Multi-client TCP JSON-lines server wrapping a VirtualECU core."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        broadcast_hz: float = 20.0,
        broadcast_batch_size: int = 1,
        core: Any = None,  # noqa: ANN401
    ) -> None:
        self.host = host
        self.requested_port = int(port)
        self.broadcast_hz = max(0.0, float(broadcast_hz))
        self.broadcast_batch_size = max(1, int(broadcast_batch_size))
        self.core: Any = VirtualEcuCore() if core is None else core
        self._lock = threading.RLock()
        self._broadcast_paused = False
        self._clients: list[_ClientConn] = []
        self._clients_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self._bound_port: int = 0
        self._accept_thread: threading.Thread | None = None
        self._broadcast_thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        return (self.host, self._bound_port)

    @property
    def port(self) -> int:
        return self._bound_port

    def start(self) -> None:
        """Bind listening socket and start accept and broadcast threads."""
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.requested_port))
        sock.listen(16)
        sock.settimeout(0.2)
        self._sock = sock
        self._bound_port = int(sock.getsockname()[1])
        self._stop_event.clear()

        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        if self.broadcast_hz > 0.0:
            self._broadcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True)
            self._broadcast_thread.start()

    def stop(self) -> None:
        """Stop all threads and close listening and client sockets."""
        self._stop_event.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            client.close()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None
        if self._broadcast_thread is not None:
            self._broadcast_thread.join(timeout=2.0)
            self._broadcast_thread = None

    def _broadcast_can_frame(self, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._broadcast_raw_bytes(raw)

    def _broadcast_raw_bytes(self, raw: bytes) -> None:
        with self._clients_lock:
            targets = [c for c in self._clients if c.subscribed_can and not c.closed]
        if not targets:
            return
        dead = [client for client in targets if not client.send_raw(raw)]
        if dead:
            with self._clients_lock:
                for client in dead:
                    if client in self._clients:
                        self._clients.remove(client)

    def _broadcast_can_batch(
        self,
        frames: list[tuple[int, bytes, bool]],
        *,
        timestamp: float,
    ) -> None:
        if not frames:
            return
        with self._clients_lock:
            has_targets = any(c.subscribed_can and not c.closed for c in self._clients)
        if not has_targets:
            return
        lines = [
            json.dumps(
                _frame_message(can_id, data, is_extended_id=is_ext, timestamp=timestamp),
                separators=(",", ":"),
            )
            for can_id, data, is_ext in frames
        ]
        self._broadcast_raw_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, _addr = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(0.5)
            client = _ClientConn(sock=conn)
            with self._clients_lock:
                self._clients.append(client)
            threading.Thread(target=self._client_loop, args=(client,), daemon=True).start()

    def _broadcast_loop(self) -> None:
        interval = 1.0 / self.broadcast_hz
        max_catchup_ticks = max(1, min(64, int(self.broadcast_hz * 0.1) + 1))
        next_at = time.monotonic()
        while not self._stop_event.is_set():
            with self._lock:
                paused = self._broadcast_paused
            if paused:
                self._stop_event.wait(0.05)
                next_at = time.monotonic()
                continue
            now = time.monotonic()
            if now < next_at:
                self._stop_event.wait(min(next_at - now, 0.05))
                continue
            ticks = 0
            while now >= next_at and ticks < max_catchup_ticks:
                next_at += interval
                ticks += 1
            if now - next_at > interval * max_catchup_ticks:
                next_at = now + interval
            batch: list[tuple[int, bytes, bool]] = []
            with self._lock:
                for _ in range(ticks):
                    batch.extend(_collect_broadcast_frames(self.core, self.broadcast_batch_size))
            self._broadcast_can_batch(batch, timestamp=now)

    def _handle_control(self, msg: dict[str, Any]) -> dict[str, Any]:
        cmd = str(msg.get("cmd") or "").strip().lower()
        handlers = {
            "ping": lambda: {"ok": True, "cmd": "ping"},
            "get_stats": lambda: {"ok": True, **self.core.snapshot()},
            "inject_frame": lambda: self._cmd_inject_frame(msg),
            "set_broadcast_paused": lambda: self._cmd_set_broadcast_paused(msg),
            "drop_data_clients": lambda: self._cmd_drop_data_clients(cmd),
            "disconnect_clients": lambda: self._cmd_drop_data_clients(cmd),
            "reset": self._cmd_reset,
        }
        with self._lock:
            try:
                custom_handler = getattr(self.core, "handle_control", None)
                if callable(custom_handler):
                    custom = custom_handler(cmd, msg)
                    if custom is not None:
                        return custom
                handler = handlers.get(cmd)
                if handler is None:
                    return {"ok": False, "error": f"unknown control cmd: {cmd!r}"}
                return handler()
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)}

    def _cmd_inject_frame(self, msg: dict[str, Any]) -> dict[str, Any]:
        data = bytes.fromhex(str(msg["data_hex"]))
        payload = _frame_message(
            int(msg["can_id"]),
            data,
            is_extended_id=bool(msg.get("is_extended_id", False)),
        )
        self._broadcast_can_frame(payload)
        return {"ok": True, "cmd": "inject_frame"}

    def _cmd_drop_data_clients(self, cmd: str) -> dict[str, Any]:
        with self._clients_lock:
            to_drop = [c for c in self._clients if c.used_data or c.subscribed_can]
            for client in to_drop:
                self._clients.remove(client)
        for client in to_drop:
            client.close()
        return {"ok": True, "cmd": cmd, "dropped": len(to_drop)}

    def _cmd_set_broadcast_paused(self, msg: dict[str, Any]) -> dict[str, Any]:
        self._broadcast_paused = bool(msg.get("paused", False))
        return {"ok": True, "cmd": "set_broadcast_paused", "paused": self._broadcast_paused}

    def _cmd_reset(self) -> dict[str, Any]:
        self.core.reset()
        return {"ok": True, "cmd": "reset"}

    def _handle_can_tx(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        client.used_data = True
        if client.listen_only:
            with self._lock:
                stats = getattr(getattr(self.core, "state", None), "stats", None)
                if isinstance(stats, dict) and "listen_only_rejected" in stats:
                    stats["listen_only_rejected"] += 1
            client.send({"type": "error", "error": "cannot transmit in listen-only mode"})
            return
        try:
            can_id = int(msg["can_id"])
            data = bytes.fromhex(str(msg.get("data_hex", "")))
            is_extended_id = bool(msg.get("is_extended_id", False))
            is_remote_frame = bool(msg.get("is_remote_frame", False))
        except (KeyError, ValueError, TypeError) as exc:
            client.send({"type": "error", "error": str(exc)})
            return
        with self._lock:
            responses = _normalize_can_frames(
                self.core.handle_can_frame(
                    can_id,
                    data,
                    is_extended_id=is_extended_id,
                    is_remote_frame=is_remote_frame,
                ),
                source="handle_can_frame()",
            )
        for rx_id, rx_data, is_ext in responses:
            self._broadcast_can_frame(_frame_message(rx_id, rx_data, is_extended_id=is_ext))

    def _handle_kline_set_baudrate(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        client.used_data = True
        try:
            baudrate = _parse_positive_baudrate(msg["baudrate"])
            with self._lock:
                setter = getattr(self.core, "handle_kline_set_baudrate", None)
                if callable(setter):
                    setter(baudrate)
                client.kline_baudrate = baudrate
        except (KeyError, ValueError, TypeError) as exc:
            client.send({"type": "error", "error": str(exc)})
            return
        client.send({"type": "kline_baudrate", "baudrate": baudrate})

    def _handle_kline_tx(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        client.used_data = True
        try:
            raw = bytes.fromhex(str(msg.get("data_hex", "")))
            with self._lock:
                setter = getattr(self.core, "handle_kline_set_baudrate", None)
                if callable(setter):
                    effective_baud = client.kline_baudrate
                    if effective_baud is None:
                        default_baud = getattr(self.core, "default_kline_baudrate", None)
                        if isinstance(default_baud, int) and not isinstance(default_baud, bool):
                            effective_baud = default_baud
                    if effective_baud is not None:
                        setter(effective_baud)
                resp = self.core.handle_kline_bytes(raw)
        except (KeyError, ValueError, TypeError) as exc:
            client.send({"type": "error", "error": str(exc)})
            return
        client.send({"type": "kline_rx", "data_hex": resp.hex().upper()})

    def _handle_message(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "").strip().lower()
        handlers = {
            "control": lambda: client.send(self._handle_control(msg)),
            "can_subscribe": lambda: self._handle_can_subscribe(client, msg),
            "vbat_read": lambda: self._handle_vbat_read(client),
            "can_tx": lambda: self._handle_can_tx(client, msg),
            "kline_set_baudrate": lambda: self._handle_kline_set_baudrate(client, msg),
            "kline_tx": lambda: self._handle_kline_tx(client, msg),
        }
        handler = handlers.get(mtype)
        if handler is None:
            client.send({"type": "error", "error": f"unknown message type: {mtype!r}"})
            return
        handler()

    @staticmethod
    def _handle_can_subscribe(client: _ClientConn, msg: dict[str, Any]) -> None:
        client.listen_only = bool(msg.get("listen_only", False))
        client.subscribed_can = True
        client.used_data = True
        client.send({"type": "subscribed", "listen_only": client.listen_only})

    def _handle_vbat_read(self, client: _ClientConn) -> None:
        with self._lock:
            voltage = float(
                getattr(
                    self.core,
                    "vbat_v",
                    getattr(getattr(self.core, "state", None), "vbat_v", 12.6),
                )
            )
        client.send({"type": "vbat", "voltage": voltage})

    def _process_client_buffer(self, client: _ClientConn, buf: bytearray) -> None:
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                return
            line = bytes(buf[:nl]).strip()
            del buf[: nl + 1]
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                client.send({"type": "error", "error": f"invalid json: {exc}"})
                continue
            if not isinstance(msg, dict):
                client.send({"type": "error", "error": "expected JSON object"})
                continue
            self._handle_message(client, msg)

    def _client_loop(self, client: _ClientConn) -> None:
        buf = bytearray()
        try:
            while not self._stop_event.is_set() and not client.closed:
                try:
                    chunk = client.sock.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                self._process_client_buffer(client, buf)
        finally:
            client.close()
            with self._clients_lock:
                if client in self._clients:
                    self._clients.remove(client)


def _write_ready_file(ready_file: Path, host: str, port: int) -> None:
    ready_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ready_file.with_suffix(f"{ready_file.suffix}.tmp")
    payload = json.dumps({"host": host, "port": port, "pid": os.getpid()})
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(ready_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Out-of-process VirtualECU TCP JSON-lines server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--broadcast-hz", type=float, default=20.0)
    parser.add_argument("--broadcast-batch-size", type=int, default=1)
    args = parser.parse_args(argv)

    server = VirtualEcuServer(
        host=args.host,
        port=args.port,
        broadcast_hz=args.broadcast_hz,
        broadcast_batch_size=args.broadcast_batch_size,
    )
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    server.start()
    try:
        if args.ready_file is not None:
            _write_ready_file(args.ready_file, server.host, server.port)
        while not stop_event.wait(0.2):
            pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
