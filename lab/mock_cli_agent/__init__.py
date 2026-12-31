"""Stdlib-only deterministic mock CLI agent for Claude, Codex, and ACP E2E tests."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from pathlib import Path

from ._acp_triggers import (
    ACP_ASK_LIVE_MATCH_TRIGGER,
    ACP_MCP_ONLY_GUARD_TRIGGER,
    ACP_TOOL_ACTIVITIES_TRIGGER,
)
from ._perf_burst import (
    PERF_BURST_END_MARKER,
    PERF_BURST_START_MARKER,
    PERF_STREAM_BURST_TRIGGER,
)
from ._triggers import (
    GATE_DIR_ENV,
    GATE_FILE_TRIGGER,
    GATE_TIMEOUT_ENV,
    PARTIAL_TEXT_TRIGGER,
)
from ._win32_build import (
    WIN32_LAUNCHER_C,
    ensure_win32_launcher_exe,
    format_launch_file,
)
from .mcp_http import format_mcp_directive
from .mock_cli import (
    CAN_TX_DANGEROUS_TRIGGER,
    CODEX_PERMISSION_TRIGGER,
    ECHO_AGREEMENTS_TRIGGER,
    ERROR_TURN_TRIGGER,
    NEAR_LIMIT_TRIGGER,
    PERMISSION_TRIGGER,
    QUESTION_LONG_TRIGGER,
    QUESTION_MULTI_TRIGGER,
    QUESTION_TRIGGER,
    READ_ATTACHMENT_TRIGGER,
    RECOVERABLE_THREAD_ERR_TRIGGER,
    SLOW_TURN_TRIGGER,
    WIDE_TABLE_DEEPLINKS_TRIGGER,
    WORK_STEPS_TRIGGER,
)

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


def create_mock_node_cmd_shim(
    dest_dir: Path,
    *,
    name: str = "claude.cmd",
    python_executable: str | Path | None = None,
) -> Path:
    """Create an npm-style ``.cmd`` shim invoking ``node`` on a JS launcher for ``mock_cli.py``.

    The generated batch wrapper matches the ``cmd-shim`` structure unwrapped by
    ``nulz.agent.cli_windows.unwrap_windows_node_cmd_shim()`` without environment
    mutations, so multi-line arguments survive via direct ``node.exe`` execution.
    """
    py_exe = str(sys.executable if python_executable is None else python_executable)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = name
    lower_stem = stem.lower()
    for suffix in (".cmd", ".bat"):
        if lower_stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    pkg_dir = f"mock-{stem}"
    script_dir = dest_dir / "node_modules" / pkg_dir
    script_dir.mkdir(parents=True, exist_ok=True)
    js_script = script_dir / "cli.js"
    js_body = (
        '"use strict";\n'
        'const { spawn } = require("node:child_process");\n'
        f"const pyExe = {json.dumps(py_exe)};\n"
        f"const mockCli = {json.dumps(str(MOCK_CLI_SCRIPT))};\n"
        "const child = spawn(pyExe, [mockCli, ...process.argv.slice(2)], {\n"
        '  stdio: "inherit",\n'
        "  windowsHide: true,\n"
        "});\n"
        'child.on("error", (err) => {\n'
        '  process.stderr.write(String(err) + "\\n");\n'
        "  process.exit(1);\n"
        "});\n"
        'child.on("exit", (code, signal) => {\n'
        "  if (signal) {\n"
        "    process.kill(process.pid, signal);\n"
        "    return;\n"
        "  }\n"
        "  process.exit(code === null ? 1 : code);\n"
        "});\n"
    )
    js_script.write_bytes(js_body.encode("utf-8"))

    wrapper = dest_dir / f"{stem}.cmd"
    rel_script = f"node_modules\\{pkg_dir}\\cli.js"
    exec_line = (
        'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
        f'"%dp0%\\{rel_script}" %*'
    )
    cmd_lines = (
        "@ECHO off",
        "GOTO start",
        ":find_dp0",
        "SET dp0=%~dp0",
        "EXIT /b",
        ":start",
        "SETLOCAL",
        "CALL :find_dp0",
        "",
        'IF EXIST "%dp0%\\node.exe" (',
        '  SET "_prog=%dp0%\\node.exe"',
        ") ELSE (",
        '  SET "_prog=node"',
        "  SET PATHEXT=%PATHEXT:;.JS;=;%",
        ")",
        "",
        exec_line,
        "",
    )
    wrapper.write_bytes("\r\n".join(cmd_lines).encode("utf-8"))
    return wrapper


__all__ = [
    "ACP_ASK_LIVE_MATCH_TRIGGER",
    "ACP_MCP_ONLY_GUARD_TRIGGER",
    "ACP_TOOL_ACTIVITIES_TRIGGER",
    "CAN_TX_DANGEROUS_TRIGGER",
    "CODEX_PERMISSION_TRIGGER",
    "ECHO_AGREEMENTS_TRIGGER",
    "ERROR_TURN_TRIGGER",
    "GATE_DIR_ENV",
    "GATE_FILE_TRIGGER",
    "GATE_TIMEOUT_ENV",
    "MOCK_CLI_SCRIPT",
    "NEAR_LIMIT_TRIGGER",
    "PARTIAL_TEXT_TRIGGER",
    "PERF_BURST_END_MARKER",
    "PERF_BURST_START_MARKER",
    "PERF_STREAM_BURST_TRIGGER",
    "PERMISSION_TRIGGER",
    "QUESTION_LONG_TRIGGER",
    "QUESTION_MULTI_TRIGGER",
    "QUESTION_TRIGGER",
    "READ_ATTACHMENT_TRIGGER",
    "RECOVERABLE_THREAD_ERR_TRIGGER",
    "SLOW_TURN_TRIGGER",
    "WIDE_TABLE_DEEPLINKS_TRIGGER",
    "WIN32_LAUNCHER_C",
    "WORK_STEPS_TRIGGER",
    "create_mock_cli_wrapper",
    "create_mock_node_cmd_shim",
    "format_mcp_directive",
]
