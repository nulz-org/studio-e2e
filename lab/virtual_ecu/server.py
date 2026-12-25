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


@dataclass
class _ClientConn:
    sock: socket.socket
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    listen_only: bool = False
    subscribed_can: bool = False
    closed: bool = False

    def send(self, payload: dict[str, Any]) -> bool:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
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


_TELEMETRY_FIELDS: tuple[str, ...] = (
    "rpm",
    "coolant_c",
    "throttle_pct",
    "vbat_v",
    "vss_kmh",
    "timing_deg",
    "iat_c",
)


def _apply_telemetry_cmd(core: VirtualEcuCore, msg: dict[str, Any]) -> dict[str, Any]:
    st = core.state
    for field_name in _TELEMETRY_FIELDS:
        if field_name in msg and msg[field_name] is not None:
            setattr(st, field_name, float(msg[field_name]))
    return {"ok": True, "cmd": "set_telemetry"}


def _apply_fault_cmd(core: VirtualEcuCore, msg: dict[str, Any]) -> dict[str, Any]:
    st = core.state
    if msg.get("clear_nrc78"):
        st.nrc78_remaining.clear()
    if "nrc78_sid" in msg and msg["nrc78_sid"] is not None:
        sid = int(msg["nrc78_sid"]) & 0xFF
        count = max(0, int(msg.get("nrc78_count", 1)))
        if count == 0:
            st.nrc78_remaining.pop(sid, None)
        else:
            st.nrc78_remaining[sid] = count
    if "fail_transfer_block" in msg:
        raw_blk = msg["fail_transfer_block"]
        st.fail_transfer_block = None if raw_blk is None else int(raw_blk) & 0xFF
    if "ecu_corrupted" in msg and msg["ecu_corrupted"] is not None:
        st.ecu_corrupted = bool(msg["ecu_corrupted"])
    return {"ok": True, "cmd": "set_fault"}


def _apply_dtcs_cmd(core: VirtualEcuCore, msg: dict[str, Any]) -> dict[str, Any]:
    st = core.state
    if "confirmed" in msg and msg["confirmed"] is not None:
        st.obd_confirmed_dtcs = [int(x) & 0xFFFF for x in msg["confirmed"]]
    if "pending" in msg and msg["pending"] is not None:
        st.obd_pending_dtcs = [int(x) & 0xFFFF for x in msg["pending"]]
    if "permanent" in msg and msg["permanent"] is not None:
        st.obd_permanent_dtcs = [int(x) & 0xFFFF for x in msg["permanent"]]
    if "uds" in msg and msg["uds"] is not None:
        st.uds_dtcs = [(int(pair[0]) & 0xFFFFFF, int(pair[1]) & 0xFF) for pair in msg["uds"]]
    if "ssm_active" in msg and msg["ssm_active"] is not None:
        st.ssm_dtc_active = bool(msg["ssm_active"])
    if "freeze_frame_dtc" in msg:
        ff = msg["freeze_frame_dtc"]
        st.obd_freeze_frame_dtc = None if ff is None else int(ff) & 0xFFFF
    return {"ok": True, "cmd": "set_dtcs"}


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


class VirtualEcuServer:
    """Multi-client TCP JSON-lines server wrapping ``VirtualEcuCore``."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        broadcast_hz: float = 20.0,
    ) -> None:
        self.host = host
        self.requested_port = int(port)
        self.broadcast_hz = max(0.0, float(broadcast_hz))
        self.core = VirtualEcuCore()
        self._lock = threading.RLock()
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
        with self._clients_lock:
            targets = [c for c in self._clients if c.subscribed_can and not c.closed]
        dead = [client for client in targets if not client.send(payload)]
        if dead:
            with self._clients_lock:
                for client in dead:
                    if client in self._clients:
                        self._clients.remove(client)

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
        next_at = time.monotonic()
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now < next_at:
                self._stop_event.wait(min(next_at - now, 0.05))
                continue
            next_at = now + interval
            with self._lock:
                can_id, data = self.core.broadcast_frame()
            self._broadcast_can_frame(_frame_message(can_id, data, timestamp=now))

    def _handle_control(self, msg: dict[str, Any]) -> dict[str, Any]:
        cmd = str(msg.get("cmd") or "").strip().lower()
        handlers = {
            "ping": lambda: {"ok": True, "cmd": "ping"},
            "get_stats": lambda: {"ok": True, **self.core.snapshot()},
            "set_vbat": lambda: self._cmd_set_vbat(msg),
            "set_telemetry": lambda: _apply_telemetry_cmd(self.core, msg),
            "set_fault": lambda: _apply_fault_cmd(self.core, msg),
            "set_dtcs": lambda: _apply_dtcs_cmd(self.core, msg),
            "clear_tx_log": self._cmd_clear_tx_log,
            "inject_frame": lambda: self._cmd_inject_frame(msg),
            "reset": self._cmd_reset,
        }
        handler = handlers.get(cmd)
        if handler is None:
            return {"ok": False, "error": f"unknown control cmd: {cmd!r}"}
        with self._lock:
            try:
                return handler()
            except (KeyError, ValueError, TypeError) as exc:
                return {"ok": False, "error": str(exc)}

    def _cmd_set_vbat(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.core.state.vbat_v = float(msg["voltage"])
        return {"ok": True, "vbat_v": self.core.state.vbat_v}

    def _cmd_clear_tx_log(self) -> dict[str, Any]:
        self.core.state.tx_log.clear()
        return {"ok": True, "cmd": "clear_tx_log"}

    def _cmd_inject_frame(self, msg: dict[str, Any]) -> dict[str, Any]:
        data = bytes.fromhex(str(msg["data_hex"]))
        payload = _frame_message(
            int(msg["can_id"]),
            data,
            is_extended_id=bool(msg.get("is_extended_id", False)),
        )
        self._broadcast_can_frame(payload)
        return {"ok": True, "cmd": "inject_frame"}

    def _cmd_reset(self) -> dict[str, Any]:
        self.core.reset()
        return {"ok": True, "cmd": "reset"}

    def _handle_can_tx(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        if client.listen_only:
            with self._lock:
                self.core.state.stats["listen_only_rejected"] += 1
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
            responses = self.core.handle_can_frame(
                can_id,
                data,
                is_extended_id=is_extended_id,
                is_remote_frame=is_remote_frame,
            )
        for rx_id, rx_data, is_ext in responses:
            self._broadcast_can_frame(_frame_message(rx_id, rx_data, is_extended_id=is_ext))

    def _handle_kline_tx(self, client: _ClientConn, msg: dict[str, Any]) -> None:
        try:
            raw = bytes.fromhex(str(msg.get("data_hex", "")))
            with self._lock:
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
        client.send({"type": "subscribed", "listen_only": client.listen_only})

    def _handle_vbat_read(self, client: _ClientConn) -> None:
        with self._lock:
            voltage = float(self.core.state.vbat_v)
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
    args = parser.parse_args(argv)

    server = VirtualEcuServer(
        host=args.host,
        port=args.port,
        broadcast_hz=args.broadcast_hz,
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
