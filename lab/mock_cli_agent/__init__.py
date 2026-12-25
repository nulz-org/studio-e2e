"""Stdlib-only deterministic mock CLI agent for Claude, Codex, and ACP E2E tests."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

from .mcp_http import format_mcp_directive

MOCK_CLI_SCRIPT: Path = Path(__file__).resolve().with_name("mock_cli.py")


def create_mock_cli_wrapper(
    dest_dir: Path,
    *,
    name: str = "nulz-mock-cli",
    python_executable: str | Path | None = None,
    platform_name: str | None = None,
) -> Path:
    """Create a platform-appropriate wrapper script without a ``.py`` suffix.

    Avoids ``.py`` so ``nulz.agent.cli_discovery.build_cli_command()`` invokes the
    wrapper directly rather than prepending the SUT's own ``sys.executable`` (which
    points to a frozen binary under ``--studio-bin``).
    """
    py_exe = str(sys.executable if python_executable is None else python_executable)
    target_platform = sys.platform if platform_name is None else platform_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = name[:-3] if name.lower().endswith(".py") else name
    if target_platform.startswith("win"):
        if stem.lower().endswith(".cmd"):
            stem = stem[:-4]
        wrapper = dest_dir / f"{stem}.cmd"
        content = f'@echo off\r\n"{py_exe}" "{MOCK_CLI_SCRIPT}" %*\r\n'
        wrapper.write_bytes(content.encode("utf-8"))
        return wrapper

    wrapper = dest_dir / stem
    content = f'#!/bin/sh\nexec {shlex.quote(py_exe)} {shlex.quote(str(MOCK_CLI_SCRIPT))} "$@"\n'
    wrapper.write_bytes(content.encode("utf-8"))
    if sys.platform != "win32":
        wrapper.chmod(0o755)
    return wrapper


__all__ = ["MOCK_CLI_SCRIPT", "create_mock_cli_wrapper", "format_mcp_directive"]
