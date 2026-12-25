"""Stdlib-only deterministic mock CLI agent for Claude, Codex, and ACP E2E tests."""

from __future__ import annotations

import shlex
import shutil
import sys
from pathlib import Path

from ._win32_build import (
    WIN32_LAUNCHER_C,
    ensure_win32_launcher_exe,
    format_launch_file,
)
from .mcp_http import format_mcp_directive

MOCK_CLI_SCRIPT: Path = Path(__file__).resolve().with_name("mock_cli.py")


def create_mock_cli_wrapper(
    dest_dir: Path,
    *,
    name: str = "nulz-mock-cli",
    python_executable: str | Path | None = None,
    platform_name: str | None = None,
    prefer_native_exe: bool = True,
) -> Path:
    """Create a platform-appropriate wrapper binary or script without a ``.py`` suffix.

    Avoids ``.py`` so ``nulz.agent.cli_discovery.build_cli_command()`` invokes the
    wrapper directly rather than prepending the SUT's own ``sys.executable`` (which
    points to a frozen binary under ``--studio-bin``). On Windows, uses a native
    ``.exe`` launcher with a sibling UTF-8 ``.launch`` file so ``CreateProcessW``
    preserves multi-line arguments and shell metacharacters without ``cmd.exe``
    unless ``prefer_native_exe=False``.
    """
    py_exe = str(sys.executable if python_executable is None else python_executable)
    target_platform = sys.platform if platform_name is None else platform_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = name
    lower_stem = stem.lower()
    for suffix in (".py", ".cmd", ".exe"):
        if lower_stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if target_platform.startswith("win"):
        if prefer_native_exe and sys.platform == "win32":
            launcher_exe = ensure_win32_launcher_exe()
            wrapper = dest_dir / f"{stem}.exe"
            shutil.copy2(launcher_exe, wrapper)
            launch_file = dest_dir / f"{stem}.launch"
            launch_file.write_bytes(format_launch_file(py_exe, MOCK_CLI_SCRIPT).encode("utf-8"))
            return wrapper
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


__all__ = [
    "MOCK_CLI_SCRIPT",
    "WIN32_LAUNCHER_C",
    "create_mock_cli_wrapper",
    "format_mcp_directive",
]
