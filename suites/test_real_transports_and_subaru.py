"""Live E2E tests for real transports (J2534, gs_usb, sm2, slcan, vcan0) and Subaru."""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.client import VirtualEcuCanLink
from lab.virtual_ecu.protocol_state import DEFAULT_VIN
from lab.virtual_ecu.rom_fixture import encode_dbc_telemetry_frame

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_HW_STUBS_ID = "nulz.e2e.hw_stubs"
_HW_STUBS_ENV = "NULZ_E2E_HW_STUBS_CONFIG"
_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"
_J2534_BRIDGE_ENV = "NULZ_J2534_BRIDGE_X86"

_DBC_CHANNELS: dict[str, str] = {
    "engine_rpm": "dbc:telemetryframe.engine_rpm",
    "coolant_temp": "dbc:telemetryframe.coolant_temp",
    "throttle_pos": "dbc:telemetryframe.throttle_pos",
    "battery_voltage": "dbc:telemetryframe.battery_voltage",
}
_DBC_TOLERANCES: dict[str, float] = {
    "engine_rpm": 1.0,
    "coolant_temp": 1.0,
    "throttle_pos": 0.6,
    "battery_voltage": 0.05,
}
_SUBARU_32BIT_MAGIC = 0x5AA5A55A


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
    poll_interval: float = 0.1,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _load_dbc_via_ui(session: StudioSession, dbc_path: Path) -> None:
    client = session.client
    client.trigger_action(ui_id="menu.dbc.load_file", async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=dbc_path, accept=True)
    client.wait_for_no_modal()
    expected_toast = f"Loaded DBC {dbc_path.name}"
    client.wait_for_state(
        lambda s: any(expected_toast in str(t.get("text", "")) for t in s.get("toasts", ())),
        description=f"toast confirming {dbc_path.name} loaded",
    )


def _wait_for_dbc_values(
    mcp: McpHttpClient,
    expected: dict[str, float],
    *,
    timeout: float = 12.0,
    on_poll: Callable[[], None] | None = None,
    context_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    channel_keys = list(_DBC_CHANNELS.values())
    last_values: dict[str, Any] = {}

    def _matches() -> bool:
        nonlocal last_values
        if on_poll is not None:
            on_poll()
        snap = _parse_tool_payload(mcp.call_tool("get_live_snapshot", {"channels": channel_keys}))
        raw_vals = snap.get("values")
        if not isinstance(raw_vals, dict):
            last_values = {}
            return False
        last_values = raw_vals
        for logical, target in expected.items():
            val = raw_vals.get(_DBC_CHANNELS[logical])
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return False
            if not math.isclose(float(val), target, abs_tol=_DBC_TOLERANCES[logical]):
                return False
        return True

    try:
        _wait_until(
            _matches,
            timeout=timeout,
            poll_interval=0.1,
            description=f"DBC telemetry matching {expected!r}",
        )
    except TimeoutError as exc:
        extra = f"; {context_fn()}" if context_fn is not None else ""
        raise AssertionError(
            f"Timed out waiting for DBC values {expected!r}; last={last_values!r}{extra}"
        ) from exc
    return last_values


def _skip(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    raise AssertionError(reason)


def _wait_for_live_provider(
    mcp: McpHttpClient,
    expected_provider: str,
    *,
    skip_on_missing_markers: tuple[str, ...] = (),
    timeout: float = 12.0,
) -> dict[str, Any]:
    last_conn: dict[str, Any] = {}
    deadline = time.monotonic() + timeout
    while True:
        payload = _parse_tool_payload(
            mcp.call_tool("get_dashboard_state", {"section": "connection"})
        )
        conn = payload.get("connection")
        if isinstance(conn, dict):
            last_conn = conn
            if conn.get("mode") == "live" and conn.get("transport_provider") == expected_provider:
                return conn
            detail = " ".join(
                str(conn.get(k, "") or "") for k in ("source_detail", "detail", "error")
            ).lower()
            if skip_on_missing_markers and any(m in detail for m in skip_on_missing_markers):
                _skip(f"{expected_provider} driver unavailable in studio runtime: {detail}")
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"Timed out waiting for live connection via {expected_provider!r}; "
                f"last_conn={last_conn!r}"
            )
        time.sleep(0.1)


def _python_has_modules(
    python_exe: Path,
    module_names: tuple[str, ...],
) -> bool:
    if not python_exe.is_file():
        return False
    check_expr = "; ".join(f"import {name}" for name in module_names)
    res = subprocess.run(
        [str(python_exe), "-c", check_expr],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    return res.returncode == 0


def _run_studio_python_json(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    extra_env: dict[str, str] | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    if extra_env is not None:
        env.update(extra_env)
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def _resolve_windows_mock_passthru_dll() -> Path | None:
    env_dll = os.environ.get("NULZ_E2E_MOCK_PASSTHRU_DLL", "").strip()
    if env_dll:
        cand = Path(env_dll).resolve()
        return cand if cand.is_file() else None
    if sys.platform != "win32":
        return None
    import winreg

    for key_name in ("NulzE2EMockPassThru", "VirtualECU Mock PassThru"):
        subkey = rf"SOFTWARE\PassThruSupport.04.04\{key_name}"
        try:
            with winreg.OpenKeyEx(
                winreg.HKEY_LOCAL_MACHINE,
                subkey,
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
            ) as key:
                value, _ = winreg.QueryValueEx(key, "FunctionLibrary")
        except OSError:
            continue
        if isinstance(value, str) and value.strip():
            cand = Path(value.strip()).resolve()
            if cand.is_file():
                return cand
    return None


def _build_subaru32_rom_and_xml(tmp_path: Path) -> tuple[Path, Path, bytes]:
    buf = bytearray(0x40)
    buf[0x10:0x17] = b"SUB32E2"
    struct.pack_into(">HH", buf, 0x20, 1200, 1400)
    sum32 = sum(struct.unpack_from(">I", buf, off)[0] for off in range(0, 0x3C, 4)) & 0xFFFFFFFF
    struct.pack_into(">I", buf, 0x3C, (_SUBARU_32BIT_MAGIC - sum32) & 0xFFFFFFFF)

    rom_path = tmp_path / "subaru_synth_32bit.bin"
    rom_path.write_bytes(buf)
    xml_text = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<roms>\n"
        "  <rom>\n"
        "    <romid>\n"
        "      <xmlid>SUB32E2</xmlid>\n"
        "      <internalidaddress>10</internalidaddress>\n"
        "      <internalidstring>SUB32E2</internalidstring>\n"
        "      <ecuid>SUB32E2</ecuid>\n"
        "      <filesize>64</filesize>\n"
        "      <endian>big</endian>\n"
        "      <checksummodule>subarudbw</checksummodule>\n"
        "    </romid>\n"
        '    <checksum type="subarudbw" start="0x00" end="0x3F" sumloc="0x3C"/>\n'
        '    <table name="Idle Target" category="Idle" type="2D" '
        'storageaddress="0x20" storagetype="uint16" endian="big" sizex="2">\n'
        '      <scaling units="RPM" expression="x" to_byte="x" format="0"/>\n'
        '      <table type="Static X Axis" name="ECT" sizex="2">\n'
        "        <data>40</data><data>80</data>\n"
        "      </table>\n"
        "    </table>\n"
        "  </rom>\n"
        "</roms>\n"
    )
    xml_path = tmp_path / "subaru_synth_defs.xml"
    xml_path.write_text(xml_text, encoding="utf-8")
    return rom_path, xml_path, bytes(buf)


def _minimal_logger_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<logger version="1.0">\n'
        "  <protocols>\n"
        '    <protocol id="SSM">\n'
        "      <parameters>\n"
        '        <parameter id="P8" name="Engine Coolant Temp" ecubyteindex="8" ecubit="0">\n'
        "          <address>000008</address>\n"
        '          <conversions><conversion units="C" expr="x-40" format="0"/></conversions>\n'
        "        </parameter>\n"
        '        <parameter id="P11" name="Engine Speed" ecubyteindex="8" ecubit="1">\n'
        '          <address length="2">00000E</address>\n'
        '          <conversions><conversion units="rpm" expr="x/4" format="0"/></conversions>\n'
        "        </parameter>\n"
        '        <parameter id="P9" name="Vehicle Speed" ecubyteindex="8" ecubit="2">\n'
        "          <address>000010</address>\n"
        '          <conversions><conversion units="km/h" expr="x" format="0"/></conversions>\n'
        "        </parameter>\n"
        '        <parameter id="P13" name="Throttle Opening" ecubyteindex="8" ecubit="3">\n'
        "          <address>000015</address>\n"
        '          <conversions><conversion units="%" expr="x/2.55" format="0.0"/></conversions>\n'
        "        </parameter>\n"
        "      </parameters>\n"
        "      <ecuparams/>\n"
        "      <switches/>\n"
        "      <dtcodes>\n"
        '        <dtcode id="P0300" name="P0300" tmpaddr="000060" memaddr="000060" bit="6"/>\n'
        "      </dtcodes>\n"
        "    </protocol>\n"
        "  </protocols>\n"
        "</logger>\n"
    )


def _check_vcan0_up() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    net_dir = Path("/sys/class/net/vcan0")
    if not net_dir.is_dir():
        return False
    try:
        operstate = (net_dir / "operstate").read_text(encoding="utf-8").strip().lower()
    except OSError:
        return False
    return operstate in {"up", "unknown"}


class _SlcanPtyBridge:
    """POSIX PTY bridge translating VirtualECU CAN frames into SLCAN ASCII lines."""

    _master_fd: int
    _slave_fd: int
    slave_path: str
    _link: VirtualEcuCanLink
    _stop: threading.Event
    _opened: threading.Event
    _write_lock: threading.Lock
    _cmd_thread: threading.Thread
    _tx_thread: threading.Thread

    def __init__(self, host: str, port: int) -> None:
        if sys.platform == "win32":
            raise RuntimeError("POSIX PTY SLCAN bridge is unavailable on win32")
        import fcntl
        import pty
        import tty

        self._master_fd, self._slave_fd = pty.openpty()
        tty.setraw(self._master_fd)
        tty.setraw(self._slave_fd)
        flags = fcntl.fcntl(self._master_fd, fcntl.F_GETFL)
        fcntl.fcntl(self._master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.slave_path: str = os.ttyname(self._slave_fd)
        self._link = VirtualEcuCanLink(host, port, listen_only=True)
        self._stop = threading.Event()
        self._opened = threading.Event()
        self._write_lock = threading.Lock()
        self._cmd_thread = threading.Thread(target=self._serve_commands, daemon=True)
        self._tx_thread = threading.Thread(target=self._forward_frames, daemon=True)

    def start(self) -> None:
        self._cmd_thread.start()
        self._tx_thread.start()

    def _write_reply(self, reply: bytes) -> bool:
        with self._write_lock:
            try:
                _, writable, _ = select.select([], [self._master_fd], [], 0.2)
                if not writable:
                    return True
                os.write(self._master_fd, reply)
            except BlockingIOError:
                return True
            except OSError as exc:
                return exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}
            return True

    def _serve_commands(self) -> None:
        buf = bytearray()
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([self._master_fd], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(self._master_fd, 256)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    continue
                break
            if not chunk:
                break
            buf.extend(chunk)
            while b"\r" in buf:
                pos = buf.index(b"\r")
                cmd = bytes(buf[:pos])
                del buf[: pos + 1]
                if cmd and cmd[:1] in {b"C", b"O", b"L", b"S", b"Z", b"F", b"V", b"N"}:
                    if cmd[:1] in {b"O", b"L"}:
                        self._opened.set()
                    elif cmd[:1] == b"C":
                        self._opened.clear()
                    reply = b"V1013\r" if cmd[:1] == b"V" else b"\r"
                    if not self._write_reply(reply):
                        return

    def _forward_frames(self) -> None:
        while not self._stop.is_set():
            frame = self._link.recv_frame(timeout_s=0.1)
            if frame is None or not self._opened.is_set():
                continue
            can_id, data, is_extended_id, _ts = frame
            if is_extended_id:
                continue
            line = f"t{can_id:03X}{len(data)}{data.hex().upper()}\r".encode("ascii")
            with self._write_lock:
                try:
                    os.write(self._master_fd, line)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                        continue
                    break

    def close(self) -> None:
        self._stop.set()
        self._opened.clear()
        self._link.close()
        self._cmd_thread.join(timeout=2.0)
        self._tx_thread.join(timeout=2.0)
        for fd in (self._master_fd, self._slave_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


class _VcanSender:
    """Background raw AF_CAN sender emitting synthetic DBC TelemetryFrames on vcan0."""

    def __init__(self, interface: str = "vcan0") -> None:
        af_can = getattr(socket, "AF_CAN", None)
        can_raw = getattr(socket, "CAN_RAW", None)
        if af_can is None or can_raw is None:
            raise RuntimeError("AF_CAN raw sockets are unavailable on this platform")
        sock = socket.socket(af_can, socket.SOCK_RAW, can_raw)
        sock.bind((interface,))
        self._sock = sock
        self._interface = interface
        self._lock = threading.Lock()
        self._values = (2400.0, 88.0, 35.0, 13.4)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.sent_count = 0
        self.error: Exception | None = None

    def set_values(
        self,
        *,
        rpm: float,
        coolant_c: float,
        throttle_pct: float,
        vbat_v: float,
    ) -> None:
        with self._lock:
            self._values = (rpm, coolant_c, throttle_pct, vbat_v)

    def check_healthy(self) -> None:
        if self.error is not None:
            raise RuntimeError(
                f"_VcanSender failed on {self._interface!r} after {self.sent_count} frame(s): "
                f"{self.error}"
            ) from self.error

    def stats_text(self) -> str:
        return (
            f"vcan_sender(iface={self._interface!r}, sent={self.sent_count}, error={self.error!r})"
        )

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                rpm, coolant_c, throttle_pct, vbat_v = self._values
            can_id, data = encode_dbc_telemetry_frame(rpm, coolant_c, throttle_pct, vbat_v)
            frame = struct.pack("=IB3x8s", can_id, len(data), data.ljust(8, b"\x00"))
            try:
                sent = self._sock.send(frame)
            except OSError as exc:
                self.error = exc
                break
            if sent != len(frame):
                self.error = OSError(f"short CAN send on {self._interface!r}: {sent}/{len(frame)}")
                break
            self.sent_count += 1
            self._stop.wait(0.04)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()


_J2534_BRIDGE_EXE = "nulz-j2534-x86.exe"
_J2534_PROTO_ISO15765 = 6
_J2534_FILTER_FLOW_CONTROL = 3
_J2534_FLAG_ISO15765_FRAME_PAD = 0x40
_J2534_ERR_BUFFER_EMPTY = 0x10
_RPC_OP_LOAD_DLL = 0x01
_RPC_OP_OPEN = 0x02
_RPC_OP_CLOSE = 0x03
_RPC_OP_CONNECT = 0x04
_RPC_OP_DISCONNECT = 0x05
_RPC_OP_READ_MSGS = 0x06
_RPC_OP_WRITE_MSGS = 0x07
_RPC_OP_START_MSG_FILTER = 0x08
_RPC_OP_SHUTDOWN = 0x0F


def _resolve_j2534_bridge_exe(studio_dir: Path, studio_bin: Path | None) -> Path | None:
    env_override = os.environ.get(_J2534_BRIDGE_ENV, "").strip()
    if env_override:
        cand = Path(env_override).resolve()
        if cand.is_file():
            return cand
    candidates: list[Path] = []
    if studio_bin is not None:
        exe_dir = studio_bin.parent
        candidates.append(exe_dir / "_internal" / "nulz" / "transport" / _J2534_BRIDGE_EXE)
        candidates.append(exe_dir / _J2534_BRIDGE_EXE)
    candidates.append(studio_dir / "tmp" / _J2534_BRIDGE_EXE)
    candidates.append(studio_dir / "nulz" / "transport" / "j2534_bridge" / _J2534_BRIDGE_EXE)
    candidates.append(studio_dir / "nulz" / "transport" / _J2534_BRIDGE_EXE)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _bridge_read_exact(proc: subprocess.Popen[bytes], n: int) -> bytes:
    assert proc.stdout is not None
    buf = bytearray()
    while len(buf) < n:
        chunk = proc.stdout.read(n - len(buf))
        if not chunk:
            raise RuntimeError(f"32-bit J2534 bridge terminated unexpectedly (rc={proc.poll()})")
        buf.extend(chunk)
    return bytes(buf)


def _bridge_rpc(
    proc: subprocess.Popen[bytes], opcode: int, payload: bytes = b""
) -> tuple[int, bytes]:
    assert proc.stdin is not None
    req = bytes((opcode & 0xFF,)) + payload
    proc.stdin.write(struct.pack("<I", len(req)) + req)
    proc.stdin.flush()
    (resp_len,) = struct.unpack("<I", _bridge_read_exact(proc, 4))
    assert 4 <= resp_len <= 64 * 1024, f"invalid bridge response length: {resp_len}"
    resp = _bridge_read_exact(proc, resp_len)
    (status,) = struct.unpack_from("<i", resp, 0)
    return int(status), resp[4:]


def _encode_j2534_rpc_msg(proto_id: int, data: bytes, *, tx_flags: int = 0) -> bytes:
    hdr = struct.pack("<6I", proto_id, 0, tx_flags, 0, 0, len(data))
    return hdr + data


def _verify_j2534_bridge_iso15765_uds(bridge_exe: Path, dll_path: Path, ecu_addr: str) -> None:
    """Exercise hardware J2534_PROTOCOL_ISO15765 (6) directly through nulz-j2534-x86.exe."""
    bridge_env = {**os.environ, _ECU_ADDR_ENV: ecu_addr}
    proc = subprocess.Popen(
        [str(bridge_exe)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=bridge_env,
        bufsize=0,
    )
    handles: dict[str, int] = {}
    try:
        dll_bytes = str(dll_path).encode("utf-8")
        st, _ = _bridge_rpc(proc, _RPC_OP_LOAD_DLL, struct.pack("<I", len(dll_bytes)) + dll_bytes)
        assert st == 0, f"OP_LOAD_DLL failed: status={st}"
        st, body = _bridge_rpc(proc, _RPC_OP_OPEN, b"\x00")
        assert st == 0, f"OP_OPEN failed: status={st}"
        (dev_id,) = struct.unpack_from("<I", body, 0)
        handles["dev_id"] = dev_id
        st, body = _bridge_rpc(
            proc, _RPC_OP_CONNECT, struct.pack("<4I", dev_id, _J2534_PROTO_ISO15765, 0, 500_000)
        )
        assert st == 0, f"OP_CONNECT(ISO15765) failed: status={st}"
        (ch_id,) = struct.unpack_from("<I", body, 0)
        handles["ch_id"] = ch_id
        mask_m = _encode_j2534_rpc_msg(_J2534_PROTO_ISO15765, struct.pack(">I", 0xFFFFFFFF))
        pat_m = _encode_j2534_rpc_msg(_J2534_PROTO_ISO15765, struct.pack(">I", 0x000007E8))
        fc_m = _encode_j2534_rpc_msg(_J2534_PROTO_ISO15765, struct.pack(">I", 0x000007E0))
        flt = struct.pack("<2I", ch_id, _J2534_FILTER_FLOW_CONTROL)
        st, _ = _bridge_rpc(
            proc,
            _RPC_OP_START_MSG_FILTER,
            flt + b"\x01" + mask_m + b"\x01" + pat_m + b"\x01" + fc_m,
        )
        assert st == 0, f"OP_START_MSG_FILTER(FLOW_CONTROL) failed: status={st}"
        tx_msg = _encode_j2534_rpc_msg(
            _J2534_PROTO_ISO15765,
            struct.pack(">I", 0x7E0) + b"\x22\xf1\x90",
            tx_flags=_J2534_FLAG_ISO15765_FRAME_PAD,
        )
        st, body = _bridge_rpc(
            proc, _RPC_OP_WRITE_MSGS, struct.pack("<3I", ch_id, 2000, 1) + tx_msg
        )
        assert st == 0, f"OP_WRITE_MSGS(ISO15765 UDS 0x22 F1 90) failed: status={st}"
        assert struct.unpack_from("<I", body, 0)[0] == 1
        expected_pdu = b"\x62\xf1\x90" + DEFAULT_VIN.encode("ascii")
        deadline, got_pdu = time.monotonic() + 5.0, None
        while time.monotonic() < deadline and got_pdu is None:
            st, body = _bridge_rpc(proc, _RPC_OP_READ_MSGS, struct.pack("<3I", ch_id, 4, 500))
            if st == _J2534_ERR_BUFFER_EMPTY:
                continue
            assert st == 0, f"OP_READ_MSGS(ISO15765) failed: status={st}"
            (count,) = struct.unpack_from("<I", body, 0)
            offset = 4
            for _ in range(count):
                proto, _, _, _, _, size = struct.unpack_from("<6I", body, offset)
                offset += 24
                msg_data = body[offset : offset + size]
                offset += size
                assert proto == _J2534_PROTO_ISO15765, f"expected ISO15765 (6), got {proto}"
                if len(msg_data) >= 4 and struct.unpack_from(">I", msg_data, 0)[0] == 0x7E8:
                    got_pdu = msg_data[4:]
                    break
        assert got_pdu == expected_pdu, f"expected VIN PDU {expected_pdu!r}, got {got_pdu!r}"
    finally:
        with contextlib.suppress(Exception):
            if "ch_id" in handles:
                _bridge_rpc(proc, _RPC_OP_DISCONNECT, struct.pack("<I", handles["ch_id"]))
        with contextlib.suppress(Exception):
            if "dev_id" in handles:
                _bridge_rpc(proc, _RPC_OP_CLOSE, struct.pack("<I", handles["dev_id"]))
        with contextlib.suppress(Exception):
            _bridge_rpc(proc, _RPC_OP_SHUTDOWN)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)


def _verify_j2534_can_and_iso15765(
    studio_launcher: Callable[..., StudioSession],
    dll_path: Path,
    bridge_exe: Path,
    dbc_path: Path,
) -> None:
    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        extra_env = {_ECU_ADDR_ENV: ecu.address}
        bridge_override = os.environ.get(_J2534_BRIDGE_ENV, "").strip()
        if bridge_override:
            extra_env[_J2534_BRIDGE_ENV] = bridge_override

        # 1. Raw CAN telemetry + DTC Manager read/clear through live studio over J2534.
        can_session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_env=extra_env,
            settings_overrides={
                "connection": {
                    "provider_id": "j2534",
                    "interface": "can",
                    "channel": str(dll_path),
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        _load_dbc_via_ui(can_session, dbc_path)
        can_session.client.click({"ui_id": "shell.btn.connect"})
        can_mcp = can_session.mcp_http()
        can_mcp.initialize()
        _wait_for_live_provider(can_mcp, "j2534")
        _wait_for_dbc_values(
            can_mcp,
            {
                "engine_rpm": 2400.0,
                "coolant_temp": 88.0,
                "throttle_pos": 35.0,
                "battery_voltage": 13.4,
            },
        )
        ctrl.set_telemetry(rpm=4100.0, coolant_c=95.0, throttle_pct=64.0, vbat_v=14.1)
        _wait_for_dbc_values(
            can_mcp,
            {
                "engine_rpm": 4100.0,
                "coolant_temp": 95.0,
                "throttle_pos": 64.0,
                "battery_voltage": 14.1,
            },
        )
        can_session.stop(force=True)

        dtc_session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_env=extra_env,
            settings_overrides={
                "connection": {
                    "provider_id": "j2534",
                    "interface": "can",
                    "channel": str(dll_path),
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        try:
            dtc_client = dtc_session.client
            dtc_client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            dtc_client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            dtc_client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: dtc_client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] >= 2,
                description="J2534 CAN DTC table populated",
            )
            dtc_client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            dtc_client.wait_for_modal(class_name="QMessageBox")
            dtc_client.dialog_action("button", button="Yes")
            dtc_client.wait_for_no_modal()
            dtc_client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            _wait_until(
                lambda: (
                    ctrl.get_stats()["dtcs"]["confirmed"] == []
                    and ctrl.get_stats()["dtcs"]["pending"] == []
                ),
                description="VirtualECU DTCs cleared via J2534 CAN",
            )
            dtc_client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            dtc_client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(dtc_session)
            dtc_session.stop(force=True)

        # 2. Hardware J2534_PROTOCOL_ISO15765 (6) multi-frame UDS VIN via 32-bit bridge RPC.
        _verify_j2534_bridge_iso15765_uds(bridge_exe, dll_path, ecu.address)


def test_live_studio_windows_j2534_can_and_iso15765(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if sys.platform != "win32":
        _skip("J2534 PassThru DLLs require Windows (win32)")
    dll_path = _resolve_windows_mock_passthru_dll()
    if dll_path is None:
        _skip("mock_passthru_x86.dll is not set or registered under WOW6432Node")
    bridge_exe = _resolve_j2534_bridge_exe(studio_dir, studio_bin)
    assert bridge_exe is not None, f"32-bit {_J2534_BRIDGE_EXE} not found for J2534 E2E"
    dbc_path = tmp_path / "j2534_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    _verify_j2534_can_and_iso15765(studio_launcher, dll_path, bridge_exe, dbc_path)


@pytest.mark.parametrize(
    ("provider_id", "driver_module"),
    [
        ("gs_usb", "nulz_gsusb"),
        ("sm2", "nulz_sm2"),
    ],
)
def test_live_studio_usb_stubs_stream_dbc_telemetry(
    provider_id: str,
    driver_module: str,
    studio_launcher: Callable[..., StudioSession],
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is None and not _python_has_modules(studio_python, (driver_module,)):
        _skip(f"{driver_module} not installed in studio_python ({studio_python})")

    dbc_path = tmp_path / f"{provider_id}_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    cfg_path = tmp_path / f"{provider_id}_hw_stubs.json"

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        cfg_path.write_text(
            json.dumps({"ecu_addr": ecu.address, "providers": [provider_id]}),
            encoding="utf-8",
        )
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_HW_STUBS_ID,),
            extra_env={
                _HW_STUBS_ENV: str(cfg_path),
                _ECU_ADDR_ENV: ecu.address,
            },
            settings_overrides={
                "connection": {
                    "provider_id": provider_id,
                    "interface": "can",
                    "channel": "0",
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        host_info = session.client.get_plugin_host_info()
        hw_rec = next(
            (p for p in host_info["plugins"] if p["plugin_id"] == _HW_STUBS_ID),
            None,
        )
        assert hw_rec is not None, host_info["plugins"]
        assert hw_rec["state"] == "loaded", hw_rec
        assert hw_rec["ui_loaded"] is True, hw_rec
        assert hw_rec["ui_error"] == "", hw_rec
        _load_dbc_via_ui(session, dbc_path)
        session.client.click({"ui_id": "shell.btn.connect"})
        mcp = session.mcp_http()
        mcp.initialize()
        _wait_for_live_provider(
            mcp,
            provider_id,
            skip_on_missing_markers=("is not installed", "libusb"),
        )
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 2400.0,
                "coolant_temp": 88.0,
                "throttle_pos": 35.0,
                "battery_voltage": 13.4,
            },
        )
        ctrl.set_telemetry(rpm=4350.0, coolant_c=97.0, throttle_pct=70.0, vbat_v=14.2)
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 4350.0,
                "coolant_temp": 97.0,
                "throttle_pos": 70.0,
                "battery_voltage": 14.2,
            },
        )


def test_live_studio_subaru_plugin_checksums_and_obd2_dtcs(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path, xml_path, orig_rom = _build_subaru32_rom_and_xml(tmp_path)
    export_path = tmp_path / "subaru_synth_exported.bin"

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={_ECU_ADDR_ENV: ecu.address},
            settings_overrides={
                "enabled_plugins": ["subaru"],
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                },
            },
        )
        client = session.client
        host_info = client.get_plugin_host_info()
        assert "subaru" in host_info["loaded_plugin_ids"]
        regs = host_info["registries"]
        assert "ssm" in regs["protocols"]
        assert "subaru-32bit-denso" in regs["checksums"]
        assert "subaru-16bit" in regs["checksums"]
        assert "subaru.diagnostics" in regs["diagnostics"]
        assert "subaru_wrx_5mt" in regs["dyno_presets"]

        mcp = session.mcp_http()
        mcp.initialize()
        opened = _parse_tool_payload(
            mcp.call_tool(
                "open_rom_session",
                {"action": "open", "path": str(rom_path), "defs_path": str(xml_path)},
            )
        )
        assert opened["rom_id"] == "SUB32E2"

        info = _parse_tool_payload(mcp.call_tool("get_rom_info"))
        assert info["checksums"]["all_ok"] is True
        assert info["checksums"]["layout_key"] == "SUB32E2:subaru-32bit-denso"

        tables_payload = _parse_tool_payload(mcp.call_tool("list_rom_tables"))
        idle_tbl = next(t for t in tables_payload["tables"] if t["name"] == "Idle Target")
        _parse_tool_payload(
            mcp.call_tool(
                "edit_rom_cells",
                {
                    "table_id": idle_tbl["id"],
                    "op": "set_cells",
                    "expected_revision": int(info["revision"]),
                    "rationale": "E2E Subaru 32-bit checksum edit",
                    "updates": [{"row": 0, "col": 0, "value": 1350}],
                },
            )
        )
        export_res = _parse_tool_payload(
            mcp.call_tool(
                "export_rom_bin",
                {
                    "output_path": str(export_path),
                    "recalculate_checksums": True,
                    "overwrite": True,
                    "rationale": "E2E Subaru checksum recalculation",
                },
            )
        )
        assert export_res["exported"] is True
        assert export_res["checksums_recalculated"] is True
        exported = export_path.read_bytes()
        assert exported != orig_rom
        assert struct.unpack_from(">H", exported, 0x20)[0] == 1350
        sum32 = sum(struct.unpack_from(">I", exported, off)[0] for off in range(0, 0x3C, 4))
        stored_cs = struct.unpack_from(">I", exported, 0x3C)[0]
        assert (sum32 + stored_cs) & 0xFFFFFFFF == _SUBARU_32BIT_MAGIC

        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] >= 2,
                description="OBD-II DTC table populated with subaru plugin enabled",
            )
            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)


def test_obd2_and_subaru_ssm2_logger_xml_polling(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        _skip("Controller logger.xml and direct SSM2/OBD-II polling requires source checkout")

    logger_path = tmp_path / "logger_e2e.xml"
    logger_path.write_text(_minimal_logger_xml(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(rpm=3200.0, coolant_c=91.0, throttle_pct=48.0, vbat_v=13.9, vss_kmh=84.0)
        script = f"""
import json
from pathlib import Path
from nulz.controller import DashboardController
from nulz.plugins.builtins import create_plugin_host
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.ssm import SsmProtocol
from nulz.transport.base import TransportConfig

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_LAB_PLUGINS_DIR)!r})
logger_path = Path({str(logger_path)!r})

host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=("subaru", {_ECU_PACK_ID!r}),
)
ctrl = DashboardController(plugin_host=host)
defn = ctrl.load_logger_xml(logger_path, ecu_id="E2E5594E01")
channel_keys = sorted(ch.key for ch in ctrl.protocol_channels())
assert "ssm:P8" in channel_keys and "ssm:P11" in channel_keys

can_prov = host.transports.get("e2e-virtual-can")
kline_prov = host.transports.get("e2e-virtual-kline")

with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr)) as can_conn:
    obd = Obd2Protocol().create_session(can_conn)
    obd.open()
    try:
        obd.select_parameters(["obd:rpm", "obd:ect", "obd:vss", "obd:vbat"])
        obd_sample = obd.poll_once(timeout_s=2.0)
        obd_dtcs = [d.code for d in obd.read_dtcs(include_pending=True, include_permanent=False)]
    finally:
        obd.close()

    ssm_can = SsmProtocol().create_session(can_conn, transport_mode="can", logger_def=defn)
    ssm_can.open()
    try:
        can_init = ssm_can.ecu_init(timeout_s=2.0)
        ssm_can.select_parameters(["ssm:P8", "ssm:P11", "ssm:P9", "ssm:P13"])
        can_sample = ssm_can.poll_once(timeout_s=2.0)
        can_dtcs = [d.code for d in ssm_can.read_dtcs(timeout_s=2.0)]
    finally:
        ssm_can.close()

with kline_prov.open(TransportConfig(interface="kline", channel=ecu_addr)) as kline_conn:
    ssm_kline = SsmProtocol().create_session(kline_conn, transport_mode="kline", logger_def=defn)
    ssm_kline.open()
    try:
        kline_init = ssm_kline.ecu_init(timeout_s=2.0)
        ssm_kline.select_parameters(["ssm:P8", "ssm:P11", "ssm:P9", "ssm:P13"])
        kline_sample = ssm_kline.poll_once(timeout_s=2.0)
        cleared = ssm_kline.clear_dtcs(timeout_s=2.0)
        after_dtcs = [d.code for d in ssm_kline.read_dtcs(timeout_s=2.0)]
    finally:
        ssm_kline.close()

print(json.dumps({{
    "channel_keys": channel_keys,
    "obd_values": dict(obd_sample.values),
    "obd_dtcs": obd_dtcs,
    "can_ecu_id": can_init.ecu_id,
    "can_init_resp_byte": can_init.raw[0],
    "can_values": dict(can_sample.values),
    "can_dtcs": can_dtcs,
    "kline_ecu_id": kline_init.ecu_id,
    "kline_init_resp_byte": kline_init.raw[0],
    "kline_values": dict(kline_sample.values),
    "kline_cleared": cleared,
    "kline_after_dtcs": after_dtcs,
}}))
"""
        data = _run_studio_python_json(studio_dir, studio_python, script)

    assert abs(data["obd_values"]["obd:rpm"] - 3200.0) <= 1.0
    assert abs(data["obd_values"]["obd:ect"] - 91.0) <= 1.0
    assert abs(data["obd_values"]["obd:vss"] - 84.0) <= 1.0
    assert abs(data["obd_values"]["obd:vbat"] - 13.9) <= 0.05
    assert "P0300" in data["obd_dtcs"]

    assert data["can_ecu_id"] == "E2E5594E01"
    assert data["can_init_resp_byte"] == 0xEA
    assert abs(data["can_values"]["ssm:P11"] - 3200.0) <= 1.0
    assert abs(data["can_values"]["ssm:P8"] - 91.0) <= 1.0
    assert abs(data["can_values"]["ssm:P9"] - 84.0) <= 1.0
    assert abs(data["can_values"]["ssm:P13"] - 48.0) <= 1.0
    assert "P0300" in data["can_dtcs"]

    assert data["kline_ecu_id"] == "E2E5594E01"
    assert data["kline_init_resp_byte"] == 0xFF
    assert abs(data["kline_values"]["ssm:P11"] - 3200.0) <= 1.0
    assert abs(data["kline_values"]["ssm:P8"] - 91.0) <= 1.0
    assert data["kline_cleared"] is True
    assert data["kline_after_dtcs"] == []


def _official_romraider_logger_xml_bytes() -> bytes:
    return (
        b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\r\n'
        b'<!DOCTYPE logger SYSTEM "logger.dtd"[]>\r\n'
        b'<logger version="370">\r\n'
        b"  <protocols>\r\n"
        b'    <protocol id="SSM">\r\n'
        b"      <parameters>\r\n"
        b'        <parameter id="P2" name="Coolant Temperature" ecubyteindex="8" ecubit="6" '
        b'target="1">\r\n'
        b"          <address>0x000008</address>\r\n"
        b"          <conversions>\r\n"
        b'            <conversion units="Degrees C" expr="x-40" format="0" />\r\n'
        b'            <conversion units="Degrees F" expr="32+9*(x-40)/5" format="0" />\r\n'
        b"          </conversions>\r\n"
        b"        </parameter>\r\n"
        b'        <parameter id="P7" name="Manifold Absolute Pressure" ecubyteindex="8" '
        b'ecubit="1" target="1">\r\n'
        b"          <address>0x00000D</address>\r\n"
        b"          <conversions>\r\n"
        b'            <conversion units="kPa" expr="x" format="0" />\r\n'
        b'            <conversion units="bar" expr="x/100" format="0.000" />\r\n'
        b'            <conversion units="psi" expr="x*37/255" format="0.00" />\r\n'
        b"          </conversions>\r\n"
        b"        </parameter>\r\n"
        b'        <parameter id="P24" name="Atmospheric Pressure" ecubyteindex="8" '
        b'ecubit="0" target="1">\r\n'
        b"          <address>0x000023</address>\r\n"
        b"          <conversions>\r\n"
        b'            <conversion units="kPa" expr="x" format="0" />\r\n'
        b'            <conversion units="bar" expr="x/100" format="0.000" />\r\n'
        b'            <conversion units="psi" expr="x*37/255" format="0.00" />\r\n'
        b"          </conversions>\r\n"
        b"        </parameter>\r\n"
        b'        <parameter id="P25" name="Manifold Relative Pressure" ecubyteindex="9" '
        b'ecubit="7" target="1">\r\n'
        b"          <address>0x000024</address>\r\n"
        b"          <conversions>\r\n"
        b'            <conversion units="kPa" expr="x-128" format="0" />\r\n'
        b'            <conversion units="bar" expr="(x-128)/100" format="0.000" />\r\n'
        b'            <conversion units="psi" expr="(x-128)*37/255" format="0.00" />\r\n'
        b'            <conversion units="hPa" expr="(x-128)*10" format="0" />\r\n'
        b"          </conversions>\r\n"
        b"        </parameter>\r\n"
        b"      </parameters>\r\n"
        b"      <switches>\r\n"
        b'        <switch id="S1" name="AT Vehicle ID" byte="0x000061" bit="6" '
        b'ecubyteindex="10" target="1" />\r\n'
        b'        <switch id="S2" name="Bit Zero Switch" byte="0x000061" bit="0" '
        b'ecubyteindex="10" target="1" />\r\n'
        b'        <switch id="S99" name="Unsupported Bit5" byte="0x000070" bit="5" '
        b'ecubyteindex="10" target="1" />\r\n'
        b'        <switch id="S100" name="Out Of Range Cap" byte="0x000071" bit="3" '
        b'ecubyteindex="40" target="1" />\r\n'
        b'        <switch id="S10" name="Explicit EcuBit" byte="0x000061" bit="7" '
        b'ecubyteindex="10" ecubit="4" target="1" />\r\n'
        b'        <switch id="S101" name="Unfiltered Switch" byte="0x000061" bit="2" '
        b'target="1" />\r\n'
        b"      </switches>\r\n"
        b"    </protocol>\r\n"
        b"  </protocols>\r\n"
        b"</logger>\r\n"
    )


def _seed_ssm_memory_over_can(host: str, port: int, writes: dict[int, int]) -> None:
    with VirtualEcuCanLink(host, port) as link:
        for addr, val in writes.items():
            payload = bytes((0xB8, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, val))
            frame = bytes((len(payload),)) + payload
            link.send_frame(0x7E0, frame.ljust(8, b"\x00"))
            deadline = time.monotonic() + 2.0
            got_ack = False
            while time.monotonic() < deadline:
                rx = link.recv_frame(timeout_s=0.1)
                if rx is not None and rx[0] == 0x7E8 and rx[1][1:3] == bytes((0xF8, val)):
                    got_ack = True
                    break
            assert got_ack, f"SSM2 0xB8 seed write to 0x{addr:06X} timed out"


def test_ssm2_can_0xaa_fallback_and_romraider_logger_xml(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        _skip("SSM2 CAN init/fallback and RomRaider logger XML check requires source checkout")

    logger_path = tmp_path / "logger_STD_EN_v370.xml"
    logger_path.write_bytes(_official_romraider_logger_xml_bytes())
    xxe_path = tmp_path / "logger_xxe.xml"
    xxe_path.write_bytes(
        b'<!DOCTYPE logger [<!ENTITY xxe "bad">]><logger><protocols>&xxe;</protocols></logger>'
    )

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu, ecu.control_client() as ctrl:
        ctrl.set_telemetry(coolant_c=85.0)
        _seed_ssm_memory_over_can(
            ecu.host,
            ecu.port,
            {
                0x00000D: 151,  # P7 MAP: 151 kPa absolute
                0x000023: 101,  # P24 Baro: 101 kPa absolute
                0x000024: 178,  # P25 MRP: 178 - 128 = +50 kPa(g)
                0x000061: 0x41,  # S1 (bit 6)=1, S2 (bit 0)=1, S10 (bit 7)=0, S101 (bit 2)=0
            },
        )
        ctrl.clear_tx_log()

        script = f"""
import json
from pathlib import Path
from nulz import units as dashboard_units
from nulz.controller import DashboardController
from nulz.plugins.builtins import create_plugin_host
from nulz.protocols.logger_xml import RomRaiderLoggerXmlProvider
from nulz.protocols.ssm import SsmProtocol
from nulz.transport.base import TransportConfig
from lab.virtual_ecu.client import VirtualEcuControlClient

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_LAB_PLUGINS_DIR)!r})
logger_path = Path({str(logger_path)!r})
xxe_path = Path({str(xxe_path)!r})

provider = RomRaiderLoggerXmlProvider()
xxe_rejected = False
try:
    provider.load_file(xxe_path)
except ValueError:
    xxe_rejected = True

host = create_plugin_host(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=("subaru", {_ECU_PACK_ID!r}),
)
dash = DashboardController(plugin_host=host)
defn = dash.load_logger_xml(logger_path, ecu_id="E2E5594E01")
p7_units = [c.units for c in defn.param_by_id("P7").conversions]
p24_units = [c.units for c in defn.param_by_id("P24").conversions]
p25_units = [c.units for c in defn.param_by_id("P25").conversions]
p2_units = [c.units for c in defn.param_by_id("P2").conversions]

disp_f, conv_f = dashboard_units.resolve_display_unit("Degrees C", unit_system="imperial")
unit_checks = {{
    "norm_c": dashboard_units.normalize_unit_key("Degrees C"),
    "norm_f": dashboard_units.normalize_unit_key("Degrees F"),
    "conv_85c_to_f": dashboard_units.convert_value(85.0, "Degrees C", "Degrees F"),
    "disp_imperial_unit": disp_f,
    "disp_imperial_85c": conv_f.apply(85.0) if conv_f is not None else None,
}}

can_prov = host.transports.get("e2e-virtual-can")
with can_prov.open(TransportConfig(interface="virtual-can", channel=ecu_addr)) as can_conn:
    ssm_can = SsmProtocol().create_session(can_conn, transport_mode="can", logger_def=defn)
    ssm_can.open()
    try:
        happy_init = ssm_can.ecu_init(timeout_s=2.0)
        avail_keys = sorted(p.key for p in ssm_can.available_parameters())
        ssm_can.select_parameters(
            ["ssm:P2", "ssm:P7", "ssm:P24", "ssm:P25", "ssm:S1", "ssm:S2", "ssm:S10"]
        )
        sample = ssm_can.poll_once(timeout_s=2.0)
    finally:
        ssm_can.close()

    with VirtualEcuControlClient.from_addr(ecu_addr) as vctrl:
        happy_tx = [
            row["data_hex"]
            for row in vctrl.get_stats()["tx_log"]
            if row["can_id"] == 0x7E0
        ]
        fallbacks = {{}}
        for nrc in (0x11, 0x12):
            vctrl.set_nrc_override(sid=0xAA, nrc=nrc)
            vctrl.clear_tx_log()
            fb_sess = SsmProtocol().create_session(can_conn, transport_mode="can", logger_def=defn)
            fb_sess.open()
            try:
                fb_init = fb_sess.ecu_init(timeout_s=2.0)
            finally:
                fb_sess.close()
            fb_tx = [
                row["data_hex"]
                for row in vctrl.get_stats()["tx_log"]
                if row["can_id"] == 0x7E0
            ]
            fallbacks[f"0x{{nrc:02x}}"] = {{
                "resp_byte": fb_init.raw[0],
                "ecu_id": fb_init.ecu_id,
                "tx_hex": fb_tx,
            }}
        vctrl.set_nrc_override(sid=0xAA, nrc=None)

print(json.dumps({{
    "version": defn.version,
    "xxe_rejected": xxe_rejected,
    "p7_units": p7_units,
    "p24_units": p24_units,
    "p25_units": p25_units,
    "p2_units": p2_units,
    "unit_checks": unit_checks,
    "happy_resp_byte": happy_init.raw[0],
    "happy_ecu_id": happy_init.ecu_id,
    "happy_tx": happy_tx,
    "avail_keys": avail_keys,
    "sample": dict(sample.values),
    "fallbacks": fallbacks,
}}))
"""
        data = _run_studio_python_json(studio_dir, studio_python, script)

    assert data["version"] == "370"
    assert data["xxe_rejected"] is True
    assert data["p7_units"] == ["kPa", "bar", "psi"]
    assert data["p24_units"] == ["kPa", "bar", "psi"]
    assert data["p25_units"] == ["kPa(g)", "bar(g)", "psi(g)", "hPa"]
    assert data["p2_units"] == ["Degrees C", "Degrees F"]
    assert data["unit_checks"]["norm_c"] == "degc"
    assert data["unit_checks"]["norm_f"] == "degf"
    assert data["unit_checks"]["conv_85c_to_f"] == pytest.approx(185.0, abs=0.05)
    assert data["unit_checks"]["disp_imperial_unit"] == "degF"
    assert data["unit_checks"]["disp_imperial_85c"] == pytest.approx(185.0, abs=0.05)

    assert data["happy_resp_byte"] == 0xEA
    assert data["happy_ecu_id"] == "E2E5594E01"
    assert any(hx.startswith("01AA") for hx in data["happy_tx"])
    assert not any(hx.startswith("01BF") for hx in data["happy_tx"])

    assert data["avail_keys"] == [
        "ssm:P2",
        "ssm:P24",
        "ssm:P25",
        "ssm:P7",
        "ssm:S1",
        "ssm:S10",
        "ssm:S101",
        "ssm:S2",
    ]
    assert data["sample"]["ssm:P2"] == pytest.approx(85.0, abs=0.5)
    assert data["sample"]["ssm:P7"] == pytest.approx(151.0, abs=0.5)
    assert data["sample"]["ssm:P24"] == pytest.approx(101.0, abs=0.5)
    assert data["sample"]["ssm:P25"] == pytest.approx(50.0, abs=0.5)
    assert data["sample"]["ssm:S1"] == pytest.approx(1.0)
    assert data["sample"]["ssm:S2"] == pytest.approx(1.0)
    assert data["sample"]["ssm:S10"] == pytest.approx(0.0)

    for nrc_key in ("0x11", "0x12"):
        fb = data["fallbacks"][nrc_key]
        assert fb["resp_byte"] == 0xFF
        assert fb["ecu_id"] == "E2E5594E01"
        ssm_cmds = [hx[:4] for hx in fb["tx_hex"] if not hx.startswith("30")]
        assert ssm_cmds == ["01AA", "01BF"], f"Unexpected fallback TX sequence for {nrc_key}: {fb}"
        assert any(hx.startswith("30") for hx in fb["tx_hex"]), (
            f"Expected ISO-TP Flow Control for multi-frame 0xFF reply ({nrc_key}): {fb}"
        )


def test_live_studio_python_can_slcan_pty(
    studio_launcher: Callable[..., StudioSession],
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if sys.platform == "win32":
        _skip("POSIX PTY SLCAN test is not supported on win32")
    if studio_bin is None and not _python_has_modules(studio_python, ("can", "serial")):
        _skip(f"python-can and pyserial are required in studio_python ({studio_python})")

    dbc_path = tmp_path / "slcan_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        bridge = _SlcanPtyBridge(ecu.host, ecu.port)
        bridge.start()
        try:
            session = studio_launcher(
                demo=False,
                no_auto_connect=True,
                settings_overrides={
                    "connection": {
                        "provider_id": "python-can",
                        "interface": "slcan",
                        "channel": bridge.slave_path,
                        "bitrate": 500000,
                        "listen_only": True,
                    }
                },
            )
            _load_dbc_via_ui(session, dbc_path)
            session.client.click({"ui_id": "shell.btn.connect"})
            mcp = session.mcp_http()
            mcp.initialize()
            _wait_for_live_provider(
                mcp,
                "python-can",
                skip_on_missing_markers=("python-can is not installed", "pyserial"),
            )
            _wait_for_dbc_values(
                mcp,
                {
                    "engine_rpm": 2400.0,
                    "coolant_temp": 88.0,
                    "throttle_pos": 35.0,
                    "battery_voltage": 13.4,
                },
            )
            ctrl.set_telemetry(rpm=3900.0, coolant_c=94.0, throttle_pct=55.0, vbat_v=14.2)
            _wait_for_dbc_values(
                mcp,
                {
                    "engine_rpm": 3900.0,
                    "coolant_temp": 94.0,
                    "throttle_pos": 55.0,
                    "battery_voltage": 14.2,
                },
            )
        finally:
            bridge.close()


def test_live_studio_python_can_socketcan_vcan0(
    studio_launcher: Callable[..., StudioSession],
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if not _check_vcan0_up():
        _skip("Linux vcan0 interface is not present or not UP")
    if studio_bin is None and not _python_has_modules(studio_python, ("can",)):
        _skip(f"python-can is not installed in studio_python ({studio_python})")

    dbc_path = tmp_path / "vcan0_synth.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")

    sender = _VcanSender("vcan0")
    sender.start()
    try:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            settings_overrides={
                "connection": {
                    "provider_id": "python-can",
                    "interface": "socketcan",
                    "channel": "vcan0",
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        _load_dbc_via_ui(session, dbc_path)
        session.client.click({"ui_id": "shell.btn.connect"})
        mcp = session.mcp_http()
        mcp.initialize()
        _wait_for_live_provider(
            mcp,
            "python-can",
            skip_on_missing_markers=("python-can is not installed",),
        )
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 2400.0,
                "coolant_temp": 88.0,
                "throttle_pos": 35.0,
                "battery_voltage": 13.4,
            },
            on_poll=sender.check_healthy,
            context_fn=sender.stats_text,
        )
        sender.set_values(rpm=4600.0, coolant_c=96.0, throttle_pct=78.0, vbat_v=14.0)
        _wait_for_dbc_values(
            mcp,
            {
                "engine_rpm": 4600.0,
                "coolant_temp": 96.0,
                "throttle_pos": 78.0,
                "battery_voltage": 14.0,
            },
            on_poll=sender.check_healthy,
            context_fn=sender.stats_text,
        )
    finally:
        sender.close()
