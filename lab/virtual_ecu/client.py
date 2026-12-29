"""Subprocess manager and TCP JSON-lines client helpers for VirtualECU."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from collections.abc import Sequence


def _parse_addr(addr: str) -> tuple[str, int]:
    host, sep, port_str = addr.rpartition(":")
    if not sep or not host or not port_str:
        raise ValueError(f"invalid VirtualECU address {addr!r}; expected host:port")
    return host.strip("[]"), int(port_str)


class _JsonLineSocket:
    def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout_s)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock.settimeout(0.5)
        self._send_lock = threading.Lock()
        self._buf = bytearray()
        self._closed = False
        self.eof = False

    def send(self, msg: dict[str, Any]) -> None:
        raw = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            if self._closed:
                raise OSError("VirtualECU socket is closed")
            self._sock.sendall(raw)

    def recv_json(self, timeout_s: float = 2.0) -> dict[str, Any] | None:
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
                    raise ValueError("expected JSON object from VirtualECU server")
                return obj
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return None
            self._sock.settimeout(min(remaining, 0.25))
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                continue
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


class VirtualEcuControlClient:
    """Synchronous control client for ``VirtualEcuServer``."""

    def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
        self._host = host
        self._port = int(port)
        self._timeout_s = float(timeout_s)
        self._link: _JsonLineSocket | None = None

    @classmethod
    def from_addr(cls, addr: str, *, timeout_s: float = 5.0) -> VirtualEcuControlClient:
        host, port = _parse_addr(addr)
        return cls(host, port, timeout_s=timeout_s)

    def _ensure(self) -> _JsonLineSocket:
        if self._link is None:
            self._link = _JsonLineSocket(self._host, self._port, timeout_s=self._timeout_s)
        return self._link

    def command(self, cmd: str, **params: Any) -> dict[str, Any]:  # noqa: ANN401
        link = self._ensure()
        link.send({"type": "control", "cmd": cmd, **params})
        resp = link.recv_json(timeout_s=self._timeout_s)
        if resp is None:
            if link.eof:
                raise ConnectionError(
                    f"VirtualECU closed connection during control command {cmd!r}"
                )
            raise TimeoutError(f"VirtualECU control command {cmd!r} timed out")
        if not resp.get("ok", False):
            raise RuntimeError(f"VirtualECU control command {cmd!r} failed: {resp}")
        return resp

    def ping(self) -> dict[str, Any]:
        return self.command("ping")

    def get_stats(self) -> dict[str, Any]:
        return self.command("get_stats")

    def set_vbat(self, voltage: float) -> dict[str, Any]:
        return self.command("set_vbat", voltage=float(voltage))

    def set_telemetry(self, **values: float) -> dict[str, Any]:
        return self.command("set_telemetry", **values)

    def set_fault(self, **params: Any) -> dict[str, Any]:  # noqa: ANN401
        return self.command("set_fault", **params)

    def set_dtcs(self, **params: Any) -> dict[str, Any]:  # noqa: ANN401
        return self.command("set_dtcs", **params)

    def set_permanent_dtcs(self, dtcs: Sequence[int]) -> dict[str, Any]:
        return self.command("set_permanent_dtcs", dtcs=[int(code) for code in dtcs])

    def set_uds_dtcs(
        self,
        dtcs: Sequence[tuple[int, int] | list[int] | dict[str, Any]],
        *,
        snapshots: dict[str, dict[str, float]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"dtcs": list(dtcs)}
        if snapshots is not None:
            payload["snapshots"] = dict(snapshots)
        return self.command("set_uds_dtcs", **payload)

    def set_nrc_override(self, sid: int, nrc: int | None) -> dict[str, Any]:
        return self.command("set_nrc_override", sid=int(sid), nrc=None if nrc is None else int(nrc))

    def set_nrc78(self, count: int, *, sid: int = 0x22) -> dict[str, Any]:
        return self.command("set_nrc78", sid=int(sid), count=int(count))

    def drop_data_clients(self) -> dict[str, Any]:
        return self.command("drop_data_clients")

    def set_broadcast_paused(self, *, paused: bool) -> dict[str, Any]:
        return self.command("set_broadcast_paused", paused=bool(paused))

    def set_identity(self, **values: str) -> dict[str, Any]:
        return self.command("set_identity", **values)

    def clear_tx_log(self) -> dict[str, Any]:
        return self.command("clear_tx_log")

    def inject_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
    ) -> dict[str, Any]:
        return self.command(
            "inject_frame",
            can_id=int(can_id),
            data_hex=bytes(data).hex().upper(),
            is_extended_id=bool(is_extended_id),
        )

    def reset(self) -> dict[str, Any]:
        return self.command("reset")

    def close(self) -> None:
        if self._link is not None:
            self._link.close()
            self._link = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class VirtualEcuCanLink:
    """Streaming CAN client connected to ``VirtualEcuServer``."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        listen_only: bool = False,
        timeout_s: float = 5.0,
    ) -> None:
        self.listen_only = bool(listen_only)
        self._link = _JsonLineSocket(host, port, timeout_s=timeout_s)
        self._frames: queue.Queue[dict[str, Any]] = queue.Queue()
        self._vbat_event = threading.Event()
        self._vbat_value: float | None = None
        self._vbat_lock = threading.Lock()
        self._stop = threading.Event()
        self._sub_event = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._link.send({"type": "can_subscribe", "listen_only": self.listen_only})
        if not self._sub_event.wait(timeout=timeout_s):
            self.close()
            raise TimeoutError("VirtualECU CAN subscribe handshake timed out")

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            if self._link.eof:
                break
            try:
                msg = self._link.recv_json(timeout_s=0.25)
            except (OSError, ValueError):
                break
            if msg is None:
                continue
            mtype = msg.get("type")
            if mtype == "can_frame":
                self._frames.put(msg)
            elif mtype == "vbat":
                self._vbat_value = float(msg["voltage"])
                self._vbat_event.set()
            elif mtype == "subscribed":
                self._sub_event.set()

    def recv_frame(self, timeout_s: float = 0.2) -> tuple[int, bytes, bool, float] | None:
        try:
            msg = (
                self._frames.get_nowait()
                if timeout_s <= 0.0
                else self._frames.get(timeout=timeout_s)
            )
        except queue.Empty:
            return None
        return (
            int(msg["can_id"]),
            bytes.fromhex(str(msg["data_hex"])),
            bool(msg.get("is_extended_id", False)),
            float(msg.get("timestamp", time.monotonic())),
        )

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
    ) -> None:
        if self.listen_only:
            raise OSError("cannot transmit in listen-only mode")
        self._link.send(
            {
                "type": "can_tx",
                "can_id": int(can_id),
                "data_hex": bytes(data).hex().upper(),
                "is_extended_id": bool(is_extended_id),
                "is_remote_frame": bool(is_remote_frame),
            }
        )

    def read_battery_voltage(self, timeout_s: float = 2.0) -> float:
        with self._vbat_lock:
            self._vbat_event.clear()
            self._vbat_value = None
            self._link.send({"type": "vbat_read"})
            if not self._vbat_event.wait(timeout=timeout_s) or self._vbat_value is None:
                raise TimeoutError("VirtualECU vbat_read timed out")
            return self._vbat_value

    def flush(self) -> None:
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        self._stop.set()
        self._link.close()
        self._reader.join(timeout=2.0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class VirtualEcuKlineLink:
    """Byte-stream K-Line client connected to ``VirtualEcuServer``."""

    def __init__(self, host: str, port: int, *, timeout_s: float = 5.0) -> None:
        self._link = _JsonLineSocket(host, port, timeout_s=timeout_s)
        self._rx = bytearray()
        self._timeout_s = float(timeout_s)

    def write_bytes(self, data: bytes) -> int:
        raw = bytes(data)
        self._link.send({"type": "kline_tx", "data_hex": raw.hex().upper()})
        resp = self._link.recv_json(timeout_s=self._timeout_s)
        if resp is None:
            raise TimeoutError("VirtualECU kline_tx timed out")
        if resp.get("type") == "error":
            raise OSError(str(resp.get("error", "kline error")))
        self._rx.extend(bytes.fromhex(str(resp.get("data_hex", ""))))
        return len(raw)

    def read_bytes(self, size: int) -> bytes:
        n = max(0, int(size))
        chunk = bytes(self._rx[:n])
        del self._rx[:n]
        return chunk

    def set_baudrate(self, baudrate: int) -> int:
        if isinstance(baudrate, bool):
            raise TypeError("baudrate must be a positive integer")
        baud = int(baudrate)
        if baud <= 0:
            raise ValueError(f"baudrate must be positive, got {baud}")
        self._link.send({"type": "kline_set_baudrate", "baudrate": baud})
        resp = self._link.recv_json(timeout_s=self._timeout_s)
        if resp is None:
            raise TimeoutError("VirtualECU kline_set_baudrate timed out")
        if resp.get("type") == "error":
            raise OSError(str(resp.get("error", "kline_set_baudrate error")))
        if resp.get("type") != "kline_baudrate":
            raise OSError(f"unexpected kline_set_baudrate response: {resp.get('type')!r}")
        raw_baud = resp.get("baudrate", baud)
        if isinstance(raw_baud, bool) or not isinstance(raw_baud, int) or raw_baud <= 0:
            raise OSError(f"invalid kline_baudrate payload: {raw_baud!r}")
        return raw_baud

    def flush(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        self._link.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class VirtualEcuProcess:
    """Context manager launching ``python -m lab.virtual_ecu.server`` out of process."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        broadcast_hz: float = 20.0,
        broadcast_batch_size: int = 1,
        startup_timeout_s: float = 10.0,
        repo_root: Path | None = None,
        server_module: str = "lab.virtual_ecu.server",
        extra_args: Sequence[str] = (),
    ) -> None:
        self.host = host
        self.requested_port = int(port)
        self.broadcast_hz = float(broadcast_hz)
        self.broadcast_batch_size = max(1, int(broadcast_batch_size))
        self.startup_timeout_s = float(startup_timeout_s)
        self.repo_root = (
            Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
        )
        self._server_module = str(server_module)
        self._extra_args = tuple(str(arg) for arg in extra_args)
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._bound_host: str = host
        self._bound_port: int = 0

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def address(self) -> str:
        return f"{self._bound_host}:{self._bound_port}"

    def control_client(self) -> VirtualEcuControlClient:
        return VirtualEcuControlClient(self._bound_host, self._bound_port)

    def _wait_ready_file(self, proc: subprocess.Popen[str], ready_file: Path) -> dict[str, Any]:
        deadline = time.monotonic() + self.startup_timeout_s
        while not ready_file.is_file():
            if proc.poll() is not None:
                stderr = proc.stderr.read() if proc.stderr is not None else ""
                raise RuntimeError(f"VirtualECU server exited early ({proc.returncode}): {stderr}")
            if time.monotonic() >= deadline:
                raise TimeoutError("VirtualECU server did not write ready file in time")
            time.sleep(0.05)
        info = json.loads(ready_file.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            raise ValueError("VirtualECU ready file did not contain a JSON object")
        return info

    def start(self) -> Self:
        if self._proc is not None:
            return self
        self._temp_dir = tempfile.TemporaryDirectory(prefix="nulz_virtual_ecu_")
        ready_file = Path(self._temp_dir.name) / "ready.json"
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{self.repo_root}{os.pathsep}{existing_pp}" if existing_pp else str(self.repo_root)
        )
        cmd = [
            sys.executable,
            "-m",
            self._server_module,
            "--host",
            self.host,
            "--port",
            str(self.requested_port),
            "--ready-file",
            str(ready_file),
            "--broadcast-hz",
            str(self.broadcast_hz),
            *(
                ("--broadcast-batch-size", str(self.broadcast_batch_size))
                if self.broadcast_batch_size > 1
                else ()
            ),
            *self._extra_args,
        ]
        try:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=str(self.repo_root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self._proc = proc
            info = self._wait_ready_file(proc, ready_file)
            self._bound_host = str(info["host"])
            self._bound_port = int(info["port"])
        except BaseException:
            self.stop()
            raise
        return self

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()
