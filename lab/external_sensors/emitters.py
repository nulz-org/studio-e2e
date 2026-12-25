"""Wire-level encoders and live virtual emitters for external auxiliary sensors."""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import socket
import struct
import sys
import threading
from typing import TYPE_CHECKING, Literal, Self

if sys.platform != "win32":
    import termios

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

UdpPayloadFormat = Literal["wrapped", "flat", "kv"]


def _validate_hz(hz: float) -> float:
    rate = float(hz)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"hz must be a positive finite number, got {hz!r}")
    return rate


def encode_aem_xseries_can_frame(  # noqa: PLR0913
    lambda_val: float,
    o2_pct: float = 0.0,
    vbat_v: float = 13.8,
    *,
    valid: bool = True,
    fault: bool = False,
    can_id: int = 0x180,
) -> tuple[int, bytes]:
    """Encode an 8-byte big-endian AEMnet X-Series (30-0300) wideband CAN frame."""
    lam_raw = max(0, min(0xFFFF, round(float(lambda_val) / 0.0001)))
    o2_raw = max(-0x8000, min(0x7FFF, round(float(o2_pct) / 0.001)))
    vbat_raw = max(0, min(0xFF, round(float(vbat_v) / 0.1)))
    status_byte = 0x80 if valid else 0x00
    fault_byte = 0x40 if fault else 0x00
    payload = struct.pack(">HhBBBB", lam_raw, o2_raw, vbat_raw, 0x00, status_byte, fault_byte)
    return int(can_id), payload


def encode_aem_uego_serial_line(afr: float) -> bytes:
    """Encode one AEM UEGO ASCII serial AFR measurement line."""
    return f"{float(afr):.2f}\r\n".encode("ascii")


def encode_innovate_mts_packet(
    lambda_val: float,
    *,
    status: int = 0,
    af_mult: float = 14.7,
) -> bytes:
    """Encode one 6-byte Innovate MTS / ISP2 wideband O2 packet (word_count=2)."""
    status_bits = int(status) & 0x07
    af_mult_raw = max(0, min(0xFF, round(float(af_mult) * 10.0)))
    raw_lambda = max(0, min(0x1FFF, round(float(lambda_val) * 1000.0 - 500.0)))
    d0 = 0x42 | (status_bits << 2) | ((af_mult_raw >> 7) & 0x01)
    d1 = af_mult_raw & 0x7F
    d2 = (raw_lambda >> 7) & 0x3F
    d3 = raw_lambda & 0x7F
    return bytes((0xA2, 0x82, d0, d1, d2, d3))


def encode_nmea_sentence(body: str) -> bytes:
    """Frame an NMEA 0183 sentence body with XOR checksum and CRLF terminator."""
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}\r\n".encode("ascii")


def _format_nmea_coord(deg_val: float, *, is_lat: bool) -> tuple[str, str]:
    val = float(deg_val)
    abs_val = abs(val)
    deg = int(abs_val)
    minutes = (abs_val - deg) * 60.0
    if round(minutes, 4) >= 60.0:
        deg += 1
        minutes = 0.0
    if is_lat:
        return f"{deg:02d}{minutes:07.4f}", ("N" if val >= 0.0 else "S")
    return f"{deg:03d}{minutes:07.4f}", ("E" if val >= 0.0 else "W")


def encode_nmea_rmc(
    lat_deg: float,
    lon_deg: float,
    speed_knots: float,
    course_deg: float,
    *,
    active: bool = True,
) -> bytes:
    """Encode an NMEA 0183 GPRMC sentence."""
    lat_str, lat_hemi = _format_nmea_coord(lat_deg, is_lat=True)
    lon_str, lon_hemi = _format_nmea_coord(lon_deg, is_lat=False)
    status = "A" if active else "V"
    body = (
        f"GPRMC,123519,{status},{lat_str},{lat_hemi},{lon_str},{lon_hemi},"
        f"{float(speed_knots):.2f},{float(course_deg):.2f},230394,,"
    )
    return encode_nmea_sentence(body)


def encode_nmea_gga(
    lat_deg: float,
    lon_deg: float,
    alt_m: float,
    *,
    sats: int = 9,
    fix_quality: int = 1,
) -> bytes:
    """Encode an NMEA 0183 GPGGA sentence."""
    lat_str, lat_hemi = _format_nmea_coord(lat_deg, is_lat=True)
    lon_str, lon_hemi = _format_nmea_coord(lon_deg, is_lat=False)
    body = (
        f"GPGGA,123519,{lat_str},{lat_hemi},{lon_str},{lon_hemi},"
        f"{int(fix_quality)},{int(sats):02d},0.9,{float(alt_m):.1f},M,0.0,M,,"
    )
    return encode_nmea_sentence(body)


class UdpJsonSensorEmitter:
    """Background UDP emitter sending JSON or key=value external sensor datagrams."""

    def __init__(
        self,
        host: str,
        port: int,
        values: Mapping[str, float] | None = None,
        *,
        hz: float = 10.0,
        payload_format: UdpPayloadFormat = "wrapped",
    ) -> None:
        if payload_format not in ("wrapped", "flat", "kv"):
            raise ValueError(f"unsupported payload_format: {payload_format!r}")
        self.host = str(host)
        self.port = int(port)
        self.hz = _validate_hz(hz)
        self.payload_format = payload_format
        self._lock = threading.Lock()
        self._values: dict[str, float] = (
            {str(k): float(v) for k, v in values.items()} if values is not None else {}
        )
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def update_values(self, values: Mapping[str, float]) -> None:
        """Merge updated channel values in a thread-safe manner."""
        with self._lock:
            for key, value in values.items():
                self._values[str(key)] = float(value)

    def _encode_payload(self, values: Mapping[str, float]) -> bytes:
        if self.payload_format == "wrapped":
            return json.dumps({"values": dict(values)}).encode("utf-8")
        if self.payload_format == "flat":
            return json.dumps(dict(values)).encode("utf-8")
        return ",".join(f"{key}={value}" for key, value in values.items()).encode("utf-8")

    def send_once(self, values: Mapping[str, float] | None = None) -> None:
        """Send one UDP datagram immediately using provided or current values."""
        if values is None:
            with self._lock:
                snapshot = dict(self._values)
        else:
            snapshot = {str(key): float(value) for key, value in values.items()}
        if not snapshot:
            return
        payload = self._encode_payload(snapshot)
        sock = self._sock
        if sock is not None:
            sock.sendto(payload, (self.host, self.port))
            return
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tmp_sock:
            tmp_sock.sendto(payload, (self.host, self.port))

    def _run(self) -> None:
        interval = 1.0 / self.hz
        while not self._stop.is_set():
            with contextlib.suppress(OSError):
                self.send_once()
            self._stop.wait(interval)

    def __enter__(self) -> Self:
        self._stop.clear()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        thread = threading.Thread(
            target=self._run,
            name="e2e-udp-sensor-emitter",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=2.0)
        sock = self._sock
        self._sock = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()


def _configure_raw_pty_fd(fd: int) -> None:
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError, termios.error):
        attrs = termios.tcgetattr(fd)
        attrs[0] &= ~(
            termios.IGNBRK
            | termios.BRKINT
            | termios.PARMRK
            | termios.ISTRIP
            | termios.INLCR
            | termios.IGNCR
            | termios.ICRNL
            | termios.IXON
        )
        attrs[1] &= ~termios.OPOST
        attrs[2] &= ~(termios.CSIZE | termios.PARENB)
        attrs[2] |= termios.CS8
        attrs[3] &= ~(
            termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN
        )
        termios.tcsetattr(fd, termios.TCSANOW, attrs)


class PtySerialEmitter:
    """POSIX PTY-backed serial emitter writing periodic frames for E2E tests."""

    def __init__(
        self,
        payload_factory: Callable[[], bytes],
        *,
        hz: float = 10.0,
    ) -> None:
        self._payload_factory = payload_factory
        self.hz = _validate_hz(hz)
        self._master_fd: int | None = None
        self._slave_fd: int | None = None
        self._slave_path = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if sys.platform == "win32":
            raise NotImplementedError("PtySerialEmitter is only supported on POSIX platforms")

    @property
    def slave_path(self) -> str:
        """Return the slave PTY device path while the emitter is open."""
        return self._slave_path

    def _run(self) -> None:
        interval = 1.0 / self.hz
        while not self._stop.is_set():
            fd = self._master_fd
            if fd is None:
                break
            payload = self._payload_factory()
            if payload:
                try:
                    os.write(fd, payload)
                except BlockingIOError:
                    pass
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EIO):
                        break
            self._stop.wait(interval)

    def __enter__(self) -> Self:
        if sys.platform == "win32":
            raise NotImplementedError("PtySerialEmitter is only supported on POSIX platforms")
        master_fd, slave_fd = os.openpty()
        try:
            _configure_raw_pty_fd(master_fd)
            _configure_raw_pty_fd(slave_fd)
            os.set_blocking(master_fd, False)
            slave_path = os.ttyname(slave_fd)
        except Exception:
            for fd in (master_fd, slave_fd):
                with contextlib.suppress(OSError):
                    os.close(fd)
            raise
        self._master_fd = master_fd
        self._slave_fd = slave_fd
        self._slave_path = slave_path
        self._stop.clear()
        thread = threading.Thread(
            target=self._run,
            name="e2e-pty-serial-emitter",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=2.0)
        for attr in ("_master_fd", "_slave_fd"):
            fd = getattr(self, attr)
            setattr(self, attr, None)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._slave_path = ""
