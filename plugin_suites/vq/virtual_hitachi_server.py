"""Out-of-process TCP JSON-lines server hosting ``VirtualHitachiVqCore``."""

from __future__ import annotations

import argparse
import json
import os
import signal
import threading
from pathlib import Path

from lab.virtual_ecu.server import VirtualEcuServer

from .virtual_hitachi_ecu import VirtualHitachiVqCore


def _write_ready_file(ready_file: Path, host: str, port: int) -> None:
    ready_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ready_file.with_suffix(f"{ready_file.suffix}.tmp")
    payload = json.dumps({"host": host, "port": port, "pid": os.getpid()})
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(ready_file)


class VirtualHitachiServer(VirtualEcuServer):
    """Multi-client TCP JSON-lines server hosting ``VirtualHitachiVqCore``."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        broadcast_hz: float = 20.0,
        cal_id: str = "JK08A",
        core: VirtualHitachiVqCore | None = None,
    ) -> None:
        effective_core = core if core is not None else VirtualHitachiVqCore(cal_id=cal_id)
        super().__init__(
            host=host,
            port=port,
            broadcast_hz=broadcast_hz,
            core=effective_core,
        )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the out-of-process virtual Hitachi VQ server."""
    parser = argparse.ArgumentParser(description="Virtual Hitachi SH705x + MPC555 TCM TCP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--broadcast-hz", type=float, default=20.0)
    parser.add_argument("--cal-id", default="JK08A")
    parser.add_argument("--ready-file", type=Path, default=None)
    args = parser.parse_args(argv)

    server = VirtualHitachiServer(
        host=args.host,
        port=args.port,
        broadcast_hz=args.broadcast_hz,
        cal_id=args.cal_id,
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


__all__ = ["VirtualHitachiServer", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
