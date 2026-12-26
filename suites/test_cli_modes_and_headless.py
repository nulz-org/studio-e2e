"""Out-of-process E2E tests for nulz CLI modes, --mcp-stdio errors, benchmark, and launcher."""

from __future__ import annotations

import contextlib
import http.server
import json
import math
import os
import re
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT, build_isolated_env
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"

# MLVLG v2 wire constants (big-endian format specification Rev. 0.94).
_MLG_FORMAT_VERSION = 2
_MLG_HEADER_SIZE = 24
_MLG_FIELD_SIZE = 89
_MLG_NAME_SIZE = 34
_MLG_UNITS_SIZE = 10
_MLG_CATEGORY_SIZE = 34
_MLG_MARKER_SIZE = 50
_MLG_TICKS_PER_SECOND = 100_000
_MLG_U32 = 4
_MLG_F32 = 7
_MLG_FLOAT = 0
_MLG_DATE = 3
_MLG_FIELD_SIZES: dict[int, int] = {
    0: 1,
    1: 1,
    2: 2,
    3: 2,
    4: 4,
    5: 4,
    6: 8,
    7: 4,
}
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")


def _prepare_case_dir(case_dir: Path) -> Path:
    resolved = case_dir.resolve()
    for sub in ("home", "config", "cache", "data", "appdata", "localappdata", "logs"):
        (resolved / sub).mkdir(parents=True, exist_ok=True)
    return resolved


def _run_cli(
    args: list[str] | tuple[str, ...],
    *,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    case_dir: Path,
    extra_env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    prepared = _prepare_case_dir(case_dir)
    env = build_isolated_env(
        prepared,
        prepared / "bridge-handshake.json",
        studio_dir=studio_dir if studio_bin is None else None,
        extra_env=extra_env,
    )
    if studio_bin is not None:
        cmd = [str(studio_bin), *args]
        cwd = prepared
    else:
        cmd = [str(studio_python), "-m", "nulz", *args]
        cwd = studio_dir
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _run_source_python(
    args: list[str] | tuple[str, ...],
    *,
    studio_dir: Path,
    studio_python: Path,
    case_dir: Path,
    extra_env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    prepared = _prepare_case_dir(case_dir)
    env = build_isolated_env(
        prepared,
        prepared / "bridge-handshake.json",
        studio_dir=studio_dir,
        extra_env=extra_env,
    )
    return subprocess.run(
        [str(studio_python), *args],
        cwd=str(studio_dir),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _encode_mlg_text(value: str, size: int) -> bytes:
    raw = value.encode("ascii")
    assert len(raw) < size
    return raw + bytes(size - len(raw))


def _encode_mlg_field(
    name: str,
    units: str,
    category: str,
    field_type: int,
    display_style: int,
    digits: int,
) -> bytes:
    return (
        struct.pack(">B", field_type)
        + _encode_mlg_text(name, _MLG_NAME_SIZE)
        + _encode_mlg_text(units, _MLG_UNITS_SIZE)
        + struct.pack(">Bffb", display_style, 1.0, 0.0, digits)
        + _encode_mlg_text(category, _MLG_CATEGORY_SIZE)
    )


def _build_synthetic_mlg(
    path: Path,
    *,
    record_count: int = 10,
    dt_s: float = 0.05,
    start_ts: int = 1_765_000_000,
    corrupt_tail: bytes = b"",
) -> Path:
    fields = (
        _encode_mlg_field("Date", "s", "Time", _MLG_U32, _MLG_DATE, 0),
        _encode_mlg_field("Elapsed", "s", "Time", _MLG_F32, _MLG_FLOAT, 3),
        _encode_mlg_field("RPM", "rpm", "Engine", _MLG_F32, _MLG_FLOAT, 1),
    )
    assert all(len(field) == _MLG_FIELD_SIZE for field in fields)
    record_len = 4 + 4 + 4
    data_begin = _MLG_HEADER_SIZE + len(fields) * _MLG_FIELD_SIZE
    header = struct.pack(
        ">6sHIIIHH",
        b"MLVLG",
        _MLG_FORMAT_VERSION,
        start_ts,
        0,
        data_begin,
        record_len,
        len(fields),
    )
    chunks = [header, *fields]
    for idx in range(record_count):
        elapsed = idx * dt_s
        ticks = round(elapsed * _MLG_TICKS_PER_SECOND) & 0xFFFF
        payload = struct.pack(">Iff", start_ts + int(elapsed), elapsed, 1500.0 + idx * 100.0)
        crc = sum(payload) & 0xFF
        chunks.append(
            b"\x00" + bytes((idx % 256,)) + struct.pack(">H", ticks) + payload + bytes((crc,))
        )
    if corrupt_tail:
        chunks.append(corrupt_tail)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(chunks))
    return path


def _encode_mlg_data_block(counter: int, elapsed_s: float, rpm: float, start_ts: int) -> bytes:
    ticks = round(elapsed_s * _MLG_TICKS_PER_SECOND) & 0xFFFF
    payload = struct.pack(">Iff", start_ts + int(elapsed_s), elapsed_s, rpm)
    crc = sum(payload) & 0xFF
    return b"\x00" + bytes((counter % 256,)) + struct.pack(">H", ticks) + payload + bytes((crc,))


def _validate_mlg_strict(path: Path) -> tuple[int, int, int]:
    """Validate an MLVLG v2 file strictly and return ``(fields, data_records, marker_records)``."""
    raw = path.read_bytes()
    assert len(raw) >= _MLG_HEADER_SIZE, f"{path}: truncated header"
    sig, version, _ts, info_start, data_begin, record_len, field_count = struct.unpack_from(
        ">6sHIIIHH", raw, 0
    )
    assert sig == b"MLVLG\x00", f"{path}: invalid signature {sig!r}"
    assert version == _MLG_FORMAT_VERSION, f"{path}: unexpected version {version}"
    assert info_start == 0, f"{path}: unexpected info_data_start {info_start}"
    expected_begin = _MLG_HEADER_SIZE + field_count * _MLG_FIELD_SIZE
    assert data_begin == expected_begin, f"{path}: bad data_begin {data_begin}"
    assert len(raw) >= expected_begin, f"{path}: truncated field descriptors"
    actual_rec_len = 0
    for idx in range(field_count):
        field_type = raw[_MLG_HEADER_SIZE + idx * _MLG_FIELD_SIZE]
        assert field_type in _MLG_FIELD_SIZES, f"{path}: invalid field type {field_type}"
        actual_rec_len += _MLG_FIELD_SIZES[field_type]
    assert record_len == actual_rec_len, f"{path}: record_len mismatch"

    offset = expected_begin
    data_records = 0
    marker_records = 0
    counter = 0
    while offset < len(raw):
        assert offset + 4 <= len(raw), f"{path}: truncated block header at {offset}"
        block_type = raw[offset]
        assert raw[offset + 1] == counter % 256, f"{path}: bad counter at block {counter}"
        offset += 4
        if block_type == 0:
            assert offset + record_len + 1 <= len(raw), f"{path}: truncated data block"
            payload = raw[offset : offset + record_len]
            crc = raw[offset + record_len]
            assert (sum(payload) & 0xFF) == crc, f"{path}: CRC mismatch at record {data_records}"
            offset += record_len + 1
            data_records += 1
        elif block_type == 1:
            assert offset + _MLG_MARKER_SIZE <= len(raw), f"{path}: truncated marker block"
            offset += _MLG_MARKER_SIZE
            marker_records += 1
        else:
            raise AssertionError(f"{path}: unexpected block type {block_type}")
        counter += 1
    assert offset == len(raw)
    return field_count, data_records, marker_records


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
    timeout: float = 10.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _write_mcp_discovery(config_dir: Path, *, url: str, token: str) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    settings_path = config_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"version": 2, "auto_check_updates": False}, indent=2) + "\n",
        encoding="utf-8",
    )
    (config_dir / "mcp-runtime.json").write_text(
        json.dumps({"version": "1.0.0", "url": url, "pid": os.getpid()}, indent=2) + "\n",
        encoding="utf-8",
    )
    (config_dir / "mcp-auth.json").write_text(
        json.dumps({"version": 1, "token": token}, indent=2) + "\n",
        encoding="utf-8",
    )
    return settings_path


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _mock_http_mcp_server(
    *,
    status_code: int = 200,
    error_body: str = '{"error":"unauthorized"}',
) -> Generator[str, None, None]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            if status_code != 200:
                payload = error_body.encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            req = json.loads(raw_body.decode("utf-8"))
            resp = {
                "jsonrpc": "2.0",
                "id": req.get("id") if isinstance(req, dict) else None,
                "result": {"ok": True},
            }
            payload = json.dumps(resp, separators=(",", ":")).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="mock-mcp-http")
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 1. --version, --smoke-test, --expect-qpa, --pcan-driver-check
# ---------------------------------------------------------------------------


def test_cli_version(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    proc = _run_cli(
        ["--version"],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / "case",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert _VERSION_RE.search(proc.stdout), f"Expected version string, got {proc.stdout!r}"


def test_cli_smoke_test_offscreen_passes(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    proc = _run_cli(
        ["--smoke-test", "--expect-qpa", "offscreen"],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / "case",
        extra_env={"QT_QPA_PLATFORM": "offscreen"},
        timeout=60.0,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"


def test_cli_smoke_test_expect_qpa_mismatch_fails(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    proc = _run_cli(
        ["--smoke-test", "--expect-qpa", "definitely_not_a_real_qpa"],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / "case",
        extra_env={"QT_QPA_PLATFORM": "offscreen"},
        timeout=60.0,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, f"Expected non-zero exit for QPA mismatch; output={combined!r}"
    assert "definitely_not_a_real_qpa" in combined
    assert "offscreen" in combined


def test_cli_pcan_driver_check(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case"
    settings_path = case_dir / "config" / "settings.json"
    proc = _run_cli(
        ["--pcan-driver-check", "--settings", str(settings_path)],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=case_dir,
    )
    assert not settings_path.with_name("nulz.log").exists()
    if proc.returncode == 0:
        assert "Traceback" not in proc.stderr
    else:
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        assert combined.strip(), "Expected diagnostic output when --pcan-driver-check fails"
        assert any(
            marker in combined
            for marker in ("can", "pcan", "pcbusb", "modulenotfounderror", "oserror")
        ), f"Unexpected --pcan-driver-check error: {proc.stderr!r}"

    if studio_bin is None:
        stub_code = (
            "import sys, types\n"
            "from nulz import cli\n"
            "class FakePCANBasic:\n"
            "    def __init__(self):\n"
            "        print('fake-pcan-ok')\n"
            "pkg = types.ModuleType('can')\n"
            "ifaces = types.ModuleType('can.interfaces')\n"
            "pcan = types.ModuleType('can.interfaces.pcan')\n"
            "basic = types.ModuleType('can.interfaces.pcan.basic')\n"
            "basic.PCANBasic = FakePCANBasic\n"
            "sys.modules.update({'can': pkg, 'can.interfaces': ifaces, "
            "'can.interfaces.pcan': pcan, 'can.interfaces.pcan.basic': basic})\n"
            "raise SystemExit(cli.main(['--pcan-driver-check'], "
            "launch=lambda _p: (_ for _ in ()).throw(AssertionError('GUI launched'))))\n"
        )
        stub_proc = _run_source_python(
            ["-c", stub_code],
            studio_dir=studio_dir,
            studio_python=studio_python,
            case_dir=tmp_path / "stub_case",
        )
        assert stub_proc.returncode == 0, f"stderr={stub_proc.stderr!r}"
        assert "fake-pcan-ok" in stub_proc.stdout


# ---------------------------------------------------------------------------
# 2. --recover-recording and --recovery-output
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tail_kind", "expected_discarded"),
    [
        ("truncated_header", 5),
        ("bad_crc", 17),
    ],
)
def test_cli_recover_recording_preserves_source_and_writes_valid_mlg(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
    tail_kind: str,
    expected_discarded: int,
) -> None:
    record_count = 10
    if tail_kind == "truncated_header":
        corrupt_tail = b"\x00\x0a\x00\x12\x34"
    else:
        good_block = bytearray(_encode_mlg_data_block(record_count, 0.5, 2500.0, 1_765_000_000))
        good_block[-1] ^= 0xFF
        corrupt_tail = bytes(good_block)
    assert len(corrupt_tail) == expected_discarded

    src = _build_synthetic_mlg(
        tmp_path / f"interrupted_{tail_kind}.mlg",
        record_count=record_count,
        corrupt_tail=corrupt_tail,
    )
    original_bytes = src.read_bytes()
    dst = tmp_path / f"recovered_{tail_kind}.mlg"

    proc = _run_cli(
        [
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(dst),
            "--no-log-file",
        ],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / f"case_{tail_kind}",
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    assert f"Recovered prefix: {record_count} valid records" in proc.stdout
    assert f"{expected_discarded} damaged trailing bytes excluded" in proc.stdout
    assert src.read_bytes() == original_bytes
    assert dst.is_file()
    assert dst.stat().st_size == len(original_bytes) - expected_discarded

    fields, data_records, marker_records = _validate_mlg_strict(dst)
    assert fields == 3
    assert data_records == record_count
    assert marker_records == 0

    if studio_bin is None:
        check_code = (
            "from pathlib import Path\n"
            "from nulz import replay\n"
            f"tl = replay.load_timeline(Path({str(dst)!r}))\n"
            "assert tl.kind == 'MLG', tl.kind\n"
            f"assert len(tl) == {record_count}, len(tl)\n"
        )
        load_proc = _run_source_python(
            ["-c", check_code],
            studio_dir=studio_dir,
            studio_python=studio_python,
            case_dir=tmp_path / f"load_{tail_kind}",
        )
        assert load_proc.returncode == 0, f"stderr={load_proc.stderr!r}"


@pytest.mark.parametrize(
    ("mode", "expected_fragment"),
    [
        ("only_source", "required together"),
        ("only_output", "required together"),
        ("with_demo", "cannot be combined"),
        ("with_replay", "cannot be combined"),
        ("missing_source", "not found"),
        ("same_path", "distinct"),
        ("existing_output", "already exists"),
    ],
)
def test_cli_recover_recording_validation_errors(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
    mode: str,
    expected_fragment: str,
) -> None:
    src = _build_synthetic_mlg(tmp_path / "src.mlg", record_count=4)
    dst = tmp_path / "dst.mlg"
    if mode == "existing_output":
        dst.write_bytes(b"already-here")

    argv_map: dict[str, list[str]] = {
        "only_source": ["--recover-recording", str(src), "--no-log-file"],
        "only_output": ["--recovery-output", str(dst), "--no-log-file"],
        "with_demo": [
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(dst),
            "--demo",
            "--no-log-file",
        ],
        "with_replay": [
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(dst),
            "--replay",
            str(src),
            "--no-log-file",
        ],
        "missing_source": [
            "--recover-recording",
            str(tmp_path / "missing.mlg"),
            "--recovery-output",
            str(dst),
            "--no-log-file",
        ],
        "same_path": [
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(src),
            "--no-log-file",
        ],
        "existing_output": [
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(dst),
            "--no-log-file",
        ],
    }
    proc = _run_cli(
        argv_map[mode],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / f"case_{mode}",
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, f"Expected error for {mode}; output={combined!r}"
    assert expected_fragment.lower() in combined.lower(), combined


# ---------------------------------------------------------------------------
# 3. CLI validation errors (exclusive modes and numeric bounds)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "expected_fragment"),
    [
        ("mcp_with_demo", "--mcp-stdio cannot be combined"),
        ("mcp_with_replay", "--mcp-stdio cannot be combined"),
        ("mcp_with_recover", "--mcp-stdio cannot be combined"),
        ("bitrate_zero", "bitrate must be positive"),
        ("bitrate_negative", "bitrate must be positive"),
        ("speed_zero", "replay speed must be positive"),
        ("speed_negative", "replay speed must be positive"),
        ("speed_nan", "replay speed must be positive"),
        ("speed_inf", "replay speed must be positive"),
    ],
)
def test_cli_validation_errors(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
    kind: str,
    expected_fragment: str,
) -> None:
    src = tmp_path / "dummy.mlg"
    dst = tmp_path / "out.mlg"
    argv_map: dict[str, list[str]] = {
        "mcp_with_demo": ["--mcp-stdio", "--demo"],
        "mcp_with_replay": ["--mcp-stdio", "--replay", str(src)],
        "mcp_with_recover": [
            "--mcp-stdio",
            "--recover-recording",
            str(src),
            "--recovery-output",
            str(dst),
        ],
        "bitrate_zero": ["--bitrate", "0", "--no-log-file"],
        "bitrate_negative": ["--bitrate", "-500", "--no-log-file"],
        "speed_zero": ["--replay-speed", "0", "--no-log-file"],
        "speed_negative": ["--replay-speed", "-1", "--no-log-file"],
        "speed_nan": ["--replay-speed", "nan", "--no-log-file"],
        "speed_inf": ["--replay-speed", "inf", "--no-log-file"],
    }
    proc = _run_cli(
        argv_map[kind],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=tmp_path / f"case_{kind}",
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, f"Expected non-zero exit for {kind}; output={combined!r}"
    assert expected_fragment.lower() in combined.lower(), combined


# ---------------------------------------------------------------------------
# 4. Live app launch with CLI flags
# ---------------------------------------------------------------------------


def test_live_launch_with_replay_speed_and_loop(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    mlg_path = _build_synthetic_mlg(tmp_path / "cli_replay.mlg", record_count=25, dt_s=0.05)
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_args=(
            "--replay",
            str(mlg_path),
            "--replay-speed",
            "2.0",
            "--replay-loop",
        ),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    last_replay: dict[str, Any] = {}

    def _replay_ready() -> bool:
        nonlocal last_replay
        payload = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "replay"}))
        rep = payload.get("replay")
        if isinstance(rep, dict):
            last_replay = rep
            return bool(rep.get("active") is True)
        return False

    _wait_until(_replay_ready, timeout=10.0, description="CLI --replay active")
    assert Path(str(last_replay["path"])).resolve() == mlg_path.resolve()
    assert last_replay["name"] == mlg_path.name
    assert last_replay["kind"] == "MLG"
    assert math.isclose(float(last_replay["speed"]), 2.0, abs_tol=1e-6)
    assert last_replay["loop"] is True

    conn = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "connection"}))[
        "connection"
    ]
    assert conn["mode"] == "replay"


def test_live_launch_demo_record_and_no_log_file(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "cli_recorded.mlg"
    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        pass_log_file=False,
        extra_args=(
            "--record",
            str(record_path),
            "--no-log-file",
        ),
    )
    mcp = session.mcp_http()
    mcp.initialize()

    last_rec: dict[str, Any] = {}

    def _recording_active() -> bool:
        nonlocal last_rec
        payload = _parse_tool_payload(
            mcp.call_tool("get_dashboard_state", {"section": "recording"})
        )
        rec = payload.get("recording")
        if isinstance(rec, dict):
            last_rec = rec
            return bool(rec.get("recording") is True)
        return False

    _wait_until(_recording_active, timeout=10.0, description="CLI --record active")
    assert Path(str(last_rec["mlg_path"])).resolve() == record_path.resolve()

    conn = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "connection"}))[
        "connection"
    ]
    assert conn["mode"] == "demo"

    def _has_snapshots() -> bool:
        health = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "health"}))[
            "health"
        ]
        return int(health.get("completed_groups", 0)) >= 3

    _wait_until(_has_snapshots, timeout=10.0, description="demo snapshots recorded")

    assert not session.log_file.exists()
    assert not session.settings_path.with_name("nulz.log").exists()
    assert not session.settings_path.with_name("flasher.log").exists()
    assert list(session.logs_dir.glob("*.log")) == []

    session.stop(graceful=True)
    assert not session.settings_path.with_name("nulz.log").exists()
    assert record_path.is_file(), f"Expected finalized MLG recording at {record_path}"
    fields, data_records, _markers = _validate_mlg_strict(record_path)
    assert fields >= 3
    assert data_records >= 1


def test_live_launch_disable_plugin_flag(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(
        demo=True,
        extra_args=("--disable-plugin", "dbc_can"),
    )
    info = session.client.get_plugin_host_info()
    assert "dbc_can" not in info["loaded_plugin_ids"]
    assert "dbc-can" not in info["registries"]["protocols"]

    records = [p for p in info["plugins"] if p.get("plugin_id") == "dbc_can"]
    assert records, f"Expected dbc_can record in plugin host info: {info['plugins']!r}"
    assert records[0]["state"] == "disabled"

    mcp = session.mcp_http()
    mcp.initialize()
    conn = _parse_tool_payload(mcp.call_tool("get_dashboard_state", {"section": "connection"}))[
        "connection"
    ]
    assert "dbc_can" not in conn["loaded_plugins"]


def test_live_launch_transport_protocol_channel_bitrate_listen_only_flags(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    with VirtualEcuProcess(broadcast_hz=20.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=False,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={"NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address},
            settings_overrides={
                "auto_connect": True,
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": "127.0.0.1:1",
                    "bitrate": 500000,
                    "listen_only": False,
                },
            },
            extra_args=(
                "--transport",
                "e2e-virtual-can",
                "--protocol",
                "obd2",
                "--channel",
                ecu.address,
                "--bitrate",
                "250000",
                "--listen-only",
                "--no-reset-channel",
            ),
        )
        mcp = session.mcp_http()
        mcp.initialize()

        last_conn: dict[str, Any] = {}

        def _connected() -> bool:
            nonlocal last_conn
            payload = _parse_tool_payload(
                mcp.call_tool("get_dashboard_state", {"section": "connection"})
            )
            conn = payload.get("connection")
            if isinstance(conn, dict):
                last_conn = conn
                return bool(
                    conn.get("mode") == "live"
                    and conn.get("transport_provider") == "e2e-virtual-can"
                )
            return False

        _wait_until(_connected, timeout=10.0, description="auto-connect via CLI transport flags")
        assert last_conn["channel"] == ecu.address
        assert last_conn["bitrate"] == 250000
        assert last_conn["control_active"] is False

        can_status = _parse_tool_payload(
            mcp.call_tool("control_can_connection", {"action": "status"})
        )
        assert can_status["provider"] == "e2e-virtual-can"
        assert can_status["channel"] == ecu.address
        assert can_status["bitrate"] == 250000
        assert can_status["listen_only"] is True
        assert can_status["control_active"] is False

        time.sleep(0.25)
        ecu_stats = ctrl.get_stats()
        assert ecu_stats["stats"]["can_rx_frames"] == 0
        assert ecu_stats["tx_log"] == []

    if studio_bin is None:
        verify_code = (
            "from nulz import cli\n"
            "p_mac = cli.parse_cli(['--no-log-file'], platform='darwin')\n"
            "p_lin = cli.parse_cli(['--no-log-file'], platform='linux')\n"
            "p_win = cli.parse_cli(['--no-log-file'], platform='win32')\n"
            "assert p_mac.reset_channel is True\n"
            "assert p_lin.reset_channel is False\n"
            "assert p_win.reset_channel is False\n"
            "p_ovr = cli.parse_cli([\n"
            "    '--transport', 'e2e-virtual-can',\n"
            "    '--protocol', 'OBD2',\n"
            "    '--channel', '127.0.0.1:9000',\n"
            "    '--bitrate', '250000',\n"
            "    '--listen-only',\n"
            "    '--no-reset-channel',\n"
            "    '--no-log-file',\n"
            "], platform='darwin')\n"
            "assert p_ovr.transport == 'e2e-virtual-can'\n"
            "assert p_ovr.protocol == 'obd2'\n"
            "assert p_ovr.channel == '127.0.0.1:9000'\n"
            "assert p_ovr.bitrate == 250000\n"
            "assert p_ovr.listen_only is True\n"
            "assert p_ovr.reset_channel is False\n"
            "p_rst = cli.parse_cli(['--reset-channel', '--no-log-file'], platform='linux')\n"
            "assert p_rst.reset_channel is True\n"
        )
        proc = _run_source_python(
            ["-c", verify_code],
            studio_dir=studio_dir,
            studio_python=studio_python,
            case_dir=tmp_path / "parse_check",
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"


# ---------------------------------------------------------------------------
# 5. --mcp-stdio negative paths
# ---------------------------------------------------------------------------


def test_mcp_stdio_missing_runtime_file_exits_nonzero(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    case_dir = _prepare_case_dir(tmp_path / "case")
    settings_path = case_dir / "config" / "settings.json"
    settings_path.write_text('{"version": 2}\n', encoding="utf-8")

    proc = _run_cli(
        ["--mcp-stdio", "--settings", str(settings_path)],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=case_dir,
        stdin_text="",
    )
    combined = f"{proc.stdout}\n{proc.stderr}".lower()
    assert proc.returncode != 0, f"Expected failure without mcp-runtime.json; output={combined!r}"
    assert "not running" in combined


def test_mcp_stdio_http_401_returns_jsonrpc_minus_32000(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    case_dir = _prepare_case_dir(tmp_path / "case")
    with _mock_http_mcp_server(status_code=401, error_body='{"error":"invalid token"}') as url:
        settings_path = _write_mcp_discovery(
            case_dir / "config",
            url=url,
            token="bad-token-0123456789abcdef",  # noqa: S106
        )
        request_line = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}})
        proc = _run_cli(
            ["--mcp-stdio", "--settings", str(settings_path)],
            studio_dir=studio_dir,
            studio_python=studio_python,
            studio_bin=studio_bin,
            case_dir=case_dir,
            stdin_text=request_line + "\n",
        )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"Expected 1 JSON-RPC response, got {lines!r}"
    resp = json.loads(lines[0])
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 7
    assert resp["error"]["code"] == -32000
    assert "401" in resp["error"]["message"]


def test_mcp_stdio_unreachable_port_returns_jsonrpc_minus_32001(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    case_dir = _prepare_case_dir(tmp_path / "case")
    dead_port = _unused_loopback_port()
    settings_path = _write_mcp_discovery(
        case_dir / "config",
        url=f"http://127.0.0.1:{dead_port}",
        token="dummy-token-0123456789abcdef",  # noqa: S106
    )
    request_line = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}})
    proc = _run_cli(
        ["--mcp-stdio", "--settings", str(settings_path)],
        studio_dir=studio_dir,
        studio_python=studio_python,
        studio_bin=studio_bin,
        case_dir=case_dir,
        stdin_text=request_line + "\n",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"Expected 1 JSON-RPC response, got {lines!r}"
    resp = json.loads(lines[0])
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 9
    assert resp["error"]["code"] == -32001
    assert "cannot connect" in resp["error"]["message"].lower()


def test_mcp_stdio_malformed_json_returns_minus_32700_and_stays_alive(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    case_dir = _prepare_case_dir(tmp_path / "case")
    with _mock_http_mcp_server(status_code=200) as url:
        settings_path = _write_mcp_discovery(
            case_dir / "config",
            url=url,
            token="valid-token-0123456789abcdef",  # noqa: S106
        )
        valid_line = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "ping", "params": {}})
        stdin_payload = "{not valid json\n" + valid_line + "\n"
        proc = _run_cli(
            ["--mcp-stdio", "--settings", str(settings_path)],
            studio_dir=studio_dir,
            studio_python=studio_python,
            studio_bin=studio_bin,
            case_dir=case_dir,
            stdin_text=stdin_payload,
        )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 2, f"Expected 2 JSON-RPC responses, got {lines!r}"

    parse_err = json.loads(lines[0])
    assert parse_err["jsonrpc"] == "2.0"
    assert parse_err["id"] is None
    assert parse_err["error"]["code"] == -32700
    assert "parse error" in parse_err["error"]["message"].lower()

    followup = json.loads(lines[1])
    assert followup["jsonrpc"] == "2.0"
    assert followup["id"] == 42
    assert followup["result"] == {"ok": True}


# ---------------------------------------------------------------------------
# 6. nulz.benchmark and nulz.windows_launcher (source mode)
# ---------------------------------------------------------------------------


def test_benchmark_module_synthetic_and_replay_json(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        msg = "nulz.benchmark is a source-only module"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    synth_proc = _run_source_python(
        ["-m", "nulz.benchmark", "--snapshots", "120", "--trc-frames", "200", "--json"],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "bench_synth",
        timeout=60.0,
    )
    assert synth_proc.returncode == 0, f"stderr={synth_proc.stderr!r}"
    synth_data = json.loads(synth_proc.stdout)
    assert isinstance(synth_data.get("peak_rss_mb"), (int, float))
    assert synth_data["peak_rss_mb"] >= 0.0
    loads = synth_data["loads"]
    assert isinstance(loads, list) and len(loads) == 2
    expected_keys = {
        "kind",
        "size_mb",
        "items",
        "read_s",
        "checkpoints_s",
        "analysis_s",
        "total_s",
    }
    by_kind = {item["kind"]: item for item in loads}
    assert set(by_kind) == {"MLG", "TRC"}
    for metrics in loads:
        assert expected_keys <= set(metrics)
        assert metrics["size_mb"] > 0.0
        assert metrics["items"] > 0
        assert metrics["read_s"] >= 0.0
        assert metrics["total_s"] >= 0.0
    assert by_kind["MLG"]["items"] == 120
    assert by_kind["TRC"]["items"] == 200

    replay_mlg = _build_synthetic_mlg(tmp_path / "bench_input.mlg", record_count=12)
    replay_proc = _run_source_python(
        ["-m", "nulz.benchmark", "--replay", str(replay_mlg), "--json"],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "bench_replay",
        timeout=60.0,
    )
    assert replay_proc.returncode == 0, f"stderr={replay_proc.stderr!r}"
    replay_data = json.loads(replay_proc.stdout)
    assert len(replay_data["loads"]) == 1
    assert replay_data["loads"][0]["kind"] == "MLG"
    assert replay_data["loads"][0]["items"] == 12


def test_windows_launcher_run_supervised_subprocess(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        msg = "nulz.windows_launcher is a source-only module"
        pytest.skip(msg)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    log_ok = tmp_path / "ok" / "startup.log"
    ok_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from nulz import windows_launcher as wl\n"
        "dialogs = []\n"
        "wl.child_command = lambda _argv, executable=None: "
        "[sys.executable, '-c', \"print('hello-supervised')\"]\n"
        f"rc = wl.run_supervised([], cwd=Path({str(tmp_path)!r}), "
        "dialog=lambda t, m: dialogs.append((t, m)))\n"
        "assert rc == 0, rc\n"
        "assert dialogs == [], dialogs\n"
    )
    ok_proc = _run_source_python(
        ["-c", ok_script],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "case_ok",
        extra_env={"NULZ_STARTUP_LOG": str(log_ok)},
    )
    assert ok_proc.returncode == 0, f"stderr={ok_proc.stderr!r}"
    ok_log_text = log_ok.read_text(encoding="utf-8")
    assert "command:" in ok_log_text
    assert "hello-supervised" in ok_log_text

    log_fail = tmp_path / "fail" / "startup.log"
    fail_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from nulz import windows_launcher as wl\n"
        "dialogs = []\n"
        "wl.child_command = lambda _argv, executable=None: "
        "[sys.executable, '-c', "
        "\"import sys; print('boom-line', file=sys.stderr); raise SystemExit(7)\"]\n"
        f"rc = wl.run_supervised([], cwd=Path({str(tmp_path)!r}), "
        "dialog=lambda t, m: dialogs.append((t, m)))\n"
        "assert rc == 7, rc\n"
        "assert len(dialogs) == 1, dialogs\n"
        "title, msg = dialogs[0]\n"
        "assert 'Startup Error' in title, title\n"
        "assert 'exited with code 7' in msg, msg\n"
        "assert 'boom-line' in msg, msg\n"
        "assert wl.format_exit_code(-1073741515) == '-1073741515 (0xC0000135)'\n"
    )
    fail_proc = _run_source_python(
        ["-c", fail_script],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "case_fail",
        extra_env={"NULZ_STARTUP_LOG": str(log_fail)},
    )
    assert fail_proc.returncode == 0, f"stderr={fail_proc.stderr!r}"
    fail_log_text = log_fail.read_text(encoding="utf-8")
    assert "boom-line" in fail_log_text
    assert "exit_code: 7" in fail_log_text

    log_nt = tmp_path / "ntstatus" / "startup.log"
    nt_script = (
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from nulz import windows_launcher as wl\n"
        "dialogs = []\n"
        f"rc = wl.run_supervised([], cwd=Path({str(tmp_path)!r}), "
        "runner=lambda *_a, **_kw: SimpleNamespace(returncode=0xC0000135), "
        "dialog=lambda t, m: dialogs.append((t, m)))\n"
        "assert rc == 0xC0000135, rc\n"
        "assert len(dialogs) == 1\n"
        "assert '0xC0000135' in dialogs[0][1], dialogs[0][1]\n"
    )
    nt_proc = _run_source_python(
        ["-c", nt_script],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "case_nt",
        extra_env={"NULZ_STARTUP_LOG": str(log_nt)},
    )
    assert nt_proc.returncode == 0, f"stderr={nt_proc.stderr!r}"
    assert "0xC0000135" in log_nt.read_text(encoding="utf-8")

    log_spawn = tmp_path / "spawn" / "startup.log"
    missing_exe = str(tmp_path / "missing_python_executable")
    spawn_script = (
        "from pathlib import Path\n"
        "from nulz import windows_launcher as wl\n"
        "dialogs = []\n"
        f"rc = wl.run_supervised([], cwd=Path({str(tmp_path)!r}), "
        f"executable={missing_exe!r}, "
        "dialog=lambda t, m: dialogs.append((t, m)))\n"
        "assert rc == 1, rc\n"
        "assert len(dialogs) == 1\n"
        "assert 'could not start' in dialogs[0][1], dialogs[0][1]\n"
    )
    spawn_proc = _run_source_python(
        ["-c", spawn_script],
        studio_dir=studio_dir,
        studio_python=studio_python,
        case_dir=tmp_path / "case_spawn",
        extra_env={"NULZ_STARTUP_LOG": str(log_spawn)},
    )
    assert spawn_proc.returncode == 0, f"stderr={spawn_proc.stderr!r}"
    assert "spawn_error:" in log_spawn.read_text(encoding="utf-8")
