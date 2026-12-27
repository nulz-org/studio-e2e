"""Isolated subprocess launcher and lifecycle manager for nulz studio E2E runs."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self, TextIO

from harness.bridge_client import BridgeClient
from harness.mcp_client import McpHttpClient

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_PLUGIN_DIR = REPO_ROOT / "plugins"
BRIDGE_PLUGIN_ID = "nulz.e2e.bridge"
HANDSHAKE_ENV = "NULZ_E2E_HANDSHAKE_FILE"


@dataclass(frozen=True)
class LaunchConfig:
    """Configuration for launching one isolated nulz studio process."""

    case_dir: Path
    studio_dir: Path | None = None
    studio_python: Path | None = None
    studio_bin: Path | None = None
    demo: bool = True
    no_auto_connect: bool = True
    pass_log_file: bool = True
    qpa_platform: str | None = None
    settings_overrides: dict[str, Any] = field(default_factory=dict)
    extra_plugin_dirs: tuple[Path, ...] = ()
    extra_enabled_plugins: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()
    extra_env: dict[str, str] = field(default_factory=dict)
    unset_env: tuple[str, ...] = ()
    startup_timeout: float = 30.0
    shutdown_timeout: float = 15.0


def _deep_merge(target: dict[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in overrides.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            _deep_merge(existing, value)
        elif isinstance(value, Mapping):
            target[key] = _deep_merge({}, value)
        else:
            target[key] = value
    return target


def build_isolated_settings(
    logs_dir: Path,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a valid v2 settings document with isolated paths and safe defaults."""
    settings: dict[str, Any] = {
        "version": 2,
        "auto_check_updates": False,
        "auto_connect": False,
        "logs_dir": str(logs_dir),
        "agent": {
            "mcp_auto_start": True,
            "mcp_port": 0,
            "desktop_notifications": False,
        },
    }
    if overrides is not None:
        _deep_merge(settings, overrides)
    return settings


def build_isolated_env(  # noqa: PLR0913
    case_dir: Path,
    handshake_file: Path,
    *,
    qpa_platform: str | None = None,
    studio_dir: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    unset_env: Iterable[str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an OS environment redirecting all per-user directories into ``case_dir``."""
    env = {
        key: value
        for key, value in (os.environ if base_env is None else base_env).items()
        if not key.upper().startswith("NULZ_")
    }
    home_dir = case_dir / "home"
    env.update(
        {
            "HOME": str(home_dir),
            "USERPROFILE": str(home_dir),
            "XDG_CONFIG_HOME": str(case_dir / "config"),
            "XDG_CACHE_HOME": str(case_dir / "cache"),
            "XDG_DATA_HOME": str(case_dir / "data"),
            "APPDATA": str(case_dir / "appdata"),
            "LOCALAPPDATA": str(case_dir / "localappdata"),
            HANDSHAKE_ENV: str(handshake_file),
            "PYTHONUNBUFFERED": "1",
        }
    )

    if qpa_platform is not None:
        env["QT_QPA_PLATFORM"] = qpa_platform

    if studio_dir is not None:
        studio_str = str(studio_dir)
        existing_py = env.get("PYTHONPATH", "")
        parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        if not parts or parts[0] != studio_str:
            parts = [studio_str, *[p for p in parts if p != studio_str]]
        env["PYTHONPATH"] = os.pathsep.join(parts)

    if unset_env is not None:
        unset_upper = {key.upper() for key in unset_env if key}
        if unset_upper:
            env = {key: value for key, value in env.items() if key.upper() not in unset_upper}

    if extra_env is not None:
        env.update(extra_env)
    return env


def build_launch_command(
    config: LaunchConfig,
    settings_path: Path,
    log_file: Path,
) -> list[str]:
    """Build the argv for launching nulz studio from source or a packaged binary."""
    if config.studio_bin is not None:
        cmd = [str(config.studio_bin)]
    else:
        py_exec = str(config.studio_python) if config.studio_python is not None else sys.executable
        cmd = [py_exec, "-m", "nulz"]

    cmd.extend(["--settings", str(settings_path)])
    if config.pass_log_file:
        cmd.extend(["--log-file", str(log_file)])
    if config.demo:
        cmd.append("--demo")
    if config.no_auto_connect:
        cmd.append("--no-auto-connect")

    cmd.extend(["--plugin-dir", str(BRIDGE_PLUGIN_DIR)])
    cmd.extend(["--enable-plugin", BRIDGE_PLUGIN_ID])
    for plugin_dir in config.extra_plugin_dirs:
        cmd.extend(["--plugin-dir", str(plugin_dir)])
    for plugin_id in config.extra_enabled_plugins:
        cmd.extend(["--enable-plugin", plugin_id])
    cmd.extend(config.extra_args)
    return cmd


def _tail_text(path: Path, max_lines: int = 80) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def _format_diagnostics(
    stdout_path: Path,
    stderr_path: Path,
    expected_log_file: Path,
) -> str:
    sections: list[str] = []
    for label, path in (
        ("stdout", stdout_path),
        ("stderr", stderr_path),
        ("log", expected_log_file),
    ):
        tail = _tail_text(path)
        if tail:
            sections.append(f"--- {label} ({path}) ---\n{tail}")
    return "\n".join(sections) if sections else "<no output captured>"


def _read_handshake(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        doc = json.loads(raw) if raw.strip() else None
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    port = doc.get("port")
    token = doc.get("token")
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or port <= 0
        or not isinstance(token, str)
        or not token
    ):
        return None
    return doc


def _close_stream(stream: TextIO | None) -> None:
    if stream is not None:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


class StudioSession:
    """Running isolated nulz studio process paired with its BridgeClient."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        config: LaunchConfig,
        case_dir: Path,
        home_dir: Path,
        config_dir: Path,
        logs_dir: Path,
        settings_path: Path,
        log_file: Path,
        handshake_file: Path,
        handshake: dict[str, Any],
        process: subprocess.Popen[bytes] | subprocess.Popen[str],
        client: BridgeClient,
        stdout_path: Path,
        stderr_path: Path,
        env: dict[str, str],
        stdout_fh: TextIO | None = None,
        stderr_fh: TextIO | None = None,
    ) -> None:
        self.config = config
        self.case_dir = case_dir
        self.home_dir = home_dir
        self.config_dir = config_dir
        self.logs_dir = logs_dir
        self.settings_path = settings_path
        self.log_file = log_file
        self.expected_log_file = (
            log_file if config.pass_log_file else settings_path.with_name("nulz.log")
        )
        self.handshake_file = handshake_file
        self.handshake = handshake
        self.process = process
        self.client = client
        self.stdout_path = stdout_path
        self.stderr_path = stderr_path
        self.env = env
        self.exit_code: int | None = None
        self._stdout_fh = stdout_fh
        self._stderr_fh = stderr_fh
        self._stopped = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.stop(force=True)

    def mcp_http(self, *, timeout: float = 10.0) -> McpHttpClient:
        """Return an HTTP MCP client targeting this session's isolated config directory."""
        return McpHttpClient(self.config_dir, timeout=timeout)

    def mcp_stdio_command(self) -> list[str]:
        """Build argv for invoking ``--mcp-stdio`` against this session's config directory."""
        if self.config.studio_bin is not None:
            cmd = [str(self.config.studio_bin)]
        else:
            py_exec = (
                str(self.config.studio_python)
                if self.config.studio_python is not None
                else sys.executable
            )
            cmd = [py_exec, "-m", "nulz"]
        cmd.extend(["--mcp-stdio", "--settings", str(self.settings_path)])
        return cmd

    def _close_handles(self) -> None:
        _close_stream(self._stdout_fh)
        _close_stream(self._stderr_fh)
        self._stdout_fh = None
        self._stderr_fh = None

    def stop(self, *, graceful: bool = True, force: bool = False) -> int:
        """Stop the studio subprocess gracefully, falling back to terminate/kill."""
        if self._stopped and self.exit_code is not None:
            return self.exit_code

        polled = self.process.poll()
        if polled is not None:
            self.exit_code = polled
            self._close_handles()
            self._stopped = True
            return polled

        if graceful:
            with contextlib.suppress(Exception):
                self.client.close_window(
                    force=force,
                    timeout=min(5.0, self.config.shutdown_timeout),
                )
            try:
                self.exit_code = self.process.wait(timeout=self.config.shutdown_timeout)
            except subprocess.TimeoutExpired:
                pass
            else:
                self._close_handles()
                self._stopped = True
                return self.exit_code

        self.process.terminate()
        try:
            self.exit_code = self.process.wait(timeout=min(5.0, self.config.shutdown_timeout))
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.exit_code = self.process.wait(timeout=5.0)
        self._close_handles()
        self._stopped = True
        return self.exit_code

    def collect_failure_artifacts(self, dest_dir: Path) -> list[Path]:
        """Capture screenshot, widget tree, state JSON, and logs into ``dest_dir``."""
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []

        if self.process.poll() is None:
            shot_path = dest_dir / "screenshot.png"
            with contextlib.suppress(Exception):
                self.client.screenshot(output_path=shot_path)
                if shot_path.exists():
                    saved.append(shot_path)

            tree_path = dest_dir / "widget_tree.json"
            with contextlib.suppress(Exception):
                tree = self.client.dump_tree(include_actions=True)
                tree_path.write_text(
                    json.dumps(tree, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                saved.append(tree_path)

            state_path = dest_dir / "state.json"
            with contextlib.suppress(Exception):
                state = self.client.get_state()
                state_path.write_text(
                    json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                saved.append(state_path)

        for src in (self.stdout_path, self.stderr_path, self.expected_log_file):
            if src.exists():
                dst = dest_dir / src.name
                with contextlib.suppress(OSError):
                    shutil.copy2(src, dst)
                    saved.append(dst)

        if self.handshake_file.exists():
            dst = dest_dir / "handshake.json"
            redacted = dict(self.handshake)
            if "token" in redacted:
                redacted["token"] = "<redacted>"  # noqa: S105
            with contextlib.suppress(OSError):
                dst.write_text(
                    json.dumps(redacted, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                saved.append(dst)

        return saved


@dataclass(frozen=True)
class _LaunchContext:
    case_dir: Path
    home_dir: Path
    config_dir: Path
    logs_dir: Path
    settings_path: Path
    log_file: Path
    expected_log_file: Path
    handshake_file: Path
    stdout_path: Path
    stderr_path: Path


def _prepare_launch_context(config: LaunchConfig) -> _LaunchContext:
    case_dir = Path(config.case_dir).resolve()
    home_dir = case_dir / "home"
    config_dir = case_dir / "config"
    logs_dir = case_dir / "logs"
    for directory in (
        case_dir,
        home_dir,
        config_dir,
        case_dir / "cache",
        case_dir / "data",
        case_dir / "appdata",
        case_dir / "localappdata",
        logs_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    settings_path = config_dir / "settings.json"
    settings_doc = build_isolated_settings(logs_dir, config.settings_overrides)
    settings_path.write_text(
        json.dumps(settings_doc, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    log_file = case_dir / "studio.log"
    expected_log_file = log_file if config.pass_log_file else settings_path.with_name("nulz.log")
    handshake_file = case_dir / "bridge-handshake.json"
    with contextlib.suppress(OSError):
        handshake_file.unlink()

    return _LaunchContext(
        case_dir=case_dir,
        home_dir=home_dir,
        config_dir=config_dir,
        logs_dir=logs_dir,
        settings_path=settings_path,
        log_file=log_file,
        expected_log_file=expected_log_file,
        handshake_file=handshake_file,
        stdout_path=case_dir / "stdout.log",
        stderr_path=case_dir / "stderr.log",
    )


@dataclass(frozen=True)
class _RunningStartup:
    proc: subprocess.Popen[bytes]
    stdout_fh: TextIO
    stderr_fh: TextIO

    def abort(self, *, terminate: bool) -> None:
        if terminate and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3.0)
        _close_stream(self.stdout_fh)
        _close_stream(self.stderr_fh)


def _wait_for_handshake(
    proc: subprocess.Popen[bytes],
    ctx: _LaunchContext,
    deadline: float,
) -> tuple[dict[str, Any] | None, int | None]:
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            return None, exit_code
        handshake = _read_handshake(ctx.handshake_file)
        if handshake is not None:
            return handshake, None
        time.sleep(0.05)
    return None, proc.poll()


def _wait_for_bridge_ping(
    proc: subprocess.Popen[bytes],
    client: BridgeClient,
    deadline: float,
) -> tuple[Exception | None, int | None]:
    last_ping_error: Exception | None = None
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            return last_ping_error, exit_code
        try:
            client.ping()
        except (OSError, RuntimeError) as exc:
            last_ping_error = exc
            time.sleep(0.05)
        else:
            return None, None
    exit_code = proc.poll()
    if exit_code is None and last_ping_error is None:
        last_ping_error = TimeoutError("Bridge ping deadline expired before attempting ping")
    return last_ping_error, exit_code


def _await_bridge_ready(
    startup: _RunningStartup,
    ctx: _LaunchContext,
    cmd: list[str],
    startup_timeout: float,
) -> tuple[dict[str, Any], BridgeClient]:
    deadline = time.monotonic() + startup_timeout
    handshake, exit_code = _wait_for_handshake(startup.proc, ctx, deadline)
    if exit_code is not None:
        startup.abort(terminate=False)
        diag = _format_diagnostics(ctx.stdout_path, ctx.stderr_path, ctx.expected_log_file)
        raise RuntimeError(
            f"nulz studio exited prematurely (code={exit_code}) before writing handshake "
            f"file {ctx.handshake_file}.\nCommand: {cmd!r}\n{diag}"
        )
    if handshake is None:
        startup.abort(terminate=True)
        diag = _format_diagnostics(ctx.stdout_path, ctx.stderr_path, ctx.expected_log_file)
        raise TimeoutError(
            f"Timed out after {startup_timeout:.2f}s waiting for bridge handshake file "
            f"{ctx.handshake_file}.\nCommand: {cmd!r}\n{diag}"
        )

    host = str(handshake.get("host") or "127.0.0.1")
    port = int(handshake["port"])
    token = str(handshake["token"])
    client = BridgeClient(host, port, token)

    ping_deadline = max(deadline, time.monotonic() + 5.0)
    last_ping_error, exit_code = _wait_for_bridge_ping(startup.proc, client, ping_deadline)
    if exit_code is not None:
        startup.abort(terminate=False)
        diag = _format_diagnostics(ctx.stdout_path, ctx.stderr_path, ctx.expected_log_file)
        raise RuntimeError(
            f"nulz studio exited (code={exit_code}) before responding to bridge ping.\n{diag}"
        )
    if last_ping_error is not None:
        startup.abort(terminate=True)
        diag = _format_diagnostics(ctx.stdout_path, ctx.stderr_path, ctx.expected_log_file)
        raise RuntimeError(
            f"Bridge server at {host}:{port} failed initial ping: {last_ping_error}\n{diag}"
        )

    return handshake, client


def launch_studio(config: LaunchConfig) -> StudioSession:
    """Create an isolated environment, launch nulz studio, and wait for bridge readiness."""
    ctx = _prepare_launch_context(config)
    env = build_isolated_env(
        ctx.case_dir,
        ctx.handshake_file,
        qpa_platform=config.qpa_platform,
        studio_dir=config.studio_dir,
        extra_env=config.extra_env,
        unset_env=config.unset_env,
    )
    cmd = build_launch_command(config, ctx.settings_path, ctx.log_file)

    stdout_fh = ctx.stdout_path.open("w", encoding="utf-8")
    stderr_fh = ctx.stderr_path.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdout=stdout_fh,
            stderr=stderr_fh,
            env=env,
            cwd=str(ctx.case_dir),
        )
    except BaseException:
        _close_stream(stdout_fh)
        _close_stream(stderr_fh)
        raise

    startup = _RunningStartup(proc=proc, stdout_fh=stdout_fh, stderr_fh=stderr_fh)
    try:
        handshake, client = _await_bridge_ready(startup, ctx, cmd, config.startup_timeout)
    except BaseException:
        startup.abort(terminate=True)
        raise

    return StudioSession(
        config=config,
        case_dir=ctx.case_dir,
        home_dir=ctx.home_dir,
        config_dir=ctx.config_dir,
        logs_dir=ctx.logs_dir,
        settings_path=ctx.settings_path,
        log_file=ctx.log_file,
        handshake_file=ctx.handshake_file,
        handshake=handshake,
        process=proc,
        client=client,
        stdout_path=ctx.stdout_path,
        stderr_path=ctx.stderr_path,
        env=env,
        stdout_fh=stdout_fh,
        stderr_fh=stderr_fh,
    )
