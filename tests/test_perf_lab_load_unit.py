"""Standalone unit tests for high-rate VirtualECU CAN batching and mock CLI burst streaming."""

from __future__ import annotations

import json
import subprocess
import sys
import time

from lab.mock_cli_agent import (
    MOCK_CLI_SCRIPT,
    PERF_BURST_END_MARKER,
    PERF_BURST_START_MARKER,
    PERF_STREAM_BURST_TRIGGER,
)
from lab.mock_cli_agent._perf_burst import build_perf_burst_payload, parse_perf_burst_spec
from lab.virtual_ecu import PERF_TELEMETRY_CAN_IDS, VirtualEcuCanLink
from lab.virtual_ecu.client import VirtualEcuControlClient
from lab.virtual_ecu.server import VirtualEcuServer


def test_virtual_ecu_high_rate_deadline_batching_sustains_throughput() -> None:
    server = VirtualEcuServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=100.0,
        broadcast_batch_size=20,
    )
    server.start()
    try:
        with VirtualEcuCanLink(server.host, server.port, listen_only=True) as link:
            # Wait briefly for stream warmup before timing window.
            first = link.recv_frame(timeout_s=2.0)
            assert first is not None
            seen_ids: set[int] = {first[0]}
            count = 0
            t0 = time.monotonic()
            deadline = t0 + 0.5
            while time.monotonic() < deadline:
                frame = link.recv_frame(timeout_s=0.05)
                if frame is not None:
                    count += 1
                    seen_ids.add(frame[0])
            elapsed = max(0.05, time.monotonic() - t0)
            rate_hz = count / elapsed
            assert rate_hz >= 1200.0, f"Expected >= 1200 fps sustained, got {rate_hz:.1f} fps"
            assert set(PERF_TELEMETRY_CAN_IDS) <= seen_ids, f"Missing perf CAN IDs: {seen_ids!r}"
    finally:
        server.stop()


def test_virtual_ecu_default_batch_size_preserves_single_dbc_frame() -> None:
    server = VirtualEcuServer(host="127.0.0.1", port=0, broadcast_hz=50.0, broadcast_batch_size=1)
    server.start()
    try:
        with VirtualEcuCanLink(server.host, server.port, listen_only=True) as link:
            frame = link.recv_frame(timeout_s=2.0)
            assert frame is not None
            assert frame[0] == 0x200
            assert len(frame[1]) == 8
    finally:
        server.stop()


def test_virtual_ecu_broadcast_pause_and_resume() -> None:
    server = VirtualEcuServer(host="127.0.0.1", port=0, broadcast_hz=50.0, broadcast_batch_size=1)
    server.start()
    try:
        with (
            VirtualEcuControlClient(server.host, server.port) as ctrl,
            VirtualEcuCanLink(server.host, server.port, listen_only=True) as link,
        ):
            assert link.recv_frame(timeout_s=2.0) is not None
            resp = ctrl.set_broadcast_paused(paused=True)
            assert resp["paused"] is True
            # Drain any frames already queued before pause took effect.
            while link.recv_frame(timeout_s=0.1) is not None:
                pass
            assert link.recv_frame(timeout_s=0.25) is None
            resp_resume = ctrl.set_broadcast_paused(paused=False)
            assert resp_resume["paused"] is False
            assert link.recv_frame(timeout_s=2.0) is not None
    finally:
        server.stop()


def test_mock_cli_perf_burst_spec_and_claude_stream_parity() -> None:
    spec = parse_perf_burst_spec(
        f"Run {PERF_STREAM_BURST_TRIGGER}=chunks=180,thinking=40,rows=8,delay_ms=0"
    )
    assert spec is not None
    assert spec.text_chunks == 180
    assert spec.thinking_chunks == 40
    assert spec.table_rows == 8
    assert spec.delay_ms == 0.0

    thinking_chunks, text_chunks, full_text = build_perf_burst_payload(spec)
    assert len(thinking_chunks) == 40
    assert len(text_chunks) == 180
    assert "".join(text_chunks) == full_text
    assert PERF_BURST_START_MARKER in full_text
    assert PERF_BURST_END_MARKER in full_text
    assert "| Channel | Min | Avg | Max | Unit | Source | Status | Diagnostic Note |" in full_text

    prompt = f"Benchmark {PERF_STREAM_BURST_TRIGGER}=chunks=150,thinking=30,rows=6,delay_ms=0"
    stdin_payload = (
        json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(MOCK_CLI_SCRIPT),
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ],
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, f"mock_cli failed: {proc.stderr}"
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    thinking_deltas: list[str] = []
    text_deltas: list[str] = []
    result_text = ""
    for ev in events:
        if ev.get("type") == "stream_event":
            delta = (ev.get("event") or {}).get("delta") or {}
            if delta.get("type") == "thinking_delta":
                thinking_deltas.append(str(delta.get("thinking") or ""))
            elif delta.get("type") == "text_delta":
                text_deltas.append(str(delta.get("text") or ""))
        elif ev.get("type") == "result":
            result_text = str(ev.get("result") or "")

    assert len(thinking_deltas) == 30
    assert len(text_deltas) == 150
    streamed = "".join(text_deltas)
    assert streamed == result_text
    assert PERF_BURST_START_MARKER in streamed
    assert f"{PERF_BURST_END_MARKER} chunks=150 rows=6" in streamed
