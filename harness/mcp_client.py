"""Toolkit-free Streamable HTTP and stdio MCP clients for nulz studio E2E tests."""

from __future__ import annotations

import contextlib
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Self
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

MCP_RUNTIME_FILE_NAME = "mcp-runtime.json"
MCP_AUTH_FILE_NAME = "mcp-auth.json"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"


class McpError(RuntimeError):
    """Error raised when an MCP HTTP or stdio request fails."""

    def __init__(
        self,
        message: str,
        *,
        code: int | str | None = None,
        status: int | None = None,
        data: object = None,
    ) -> None:
        self.code = code
        self.status = status
        self.data = data
        super().__init__(message)


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _normalize_base_url(raw_url: str) -> str:
    base = raw_url.strip().rstrip("/")
    if base.endswith("/mcp"):
        base = base[:-4].rstrip("/")
    return base


def _validate_http_url(url: str) -> str:
    scheme = urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise McpError(f"Unsupported MCP URL scheme {scheme!r} in {url!r}")
    return url


class McpHttpClient:
    """Direct loopback client for nulz studio's Streamable HTTP MCP server."""

    def __init__(  # noqa: PLR0913
        self,
        config_dir: Path,
        *,
        url: str | None = None,
        token: str | None = None,
        timeout: float = 10.0,
        discovery_timeout: float = 10.0,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    ) -> None:
        self.config_dir = Path(config_dir)
        self._explicit_url = _normalize_base_url(url) if url is not None else None
        self._explicit_token = token
        self.timeout = float(timeout)
        self.discovery_timeout = float(discovery_timeout)
        self.protocol_version = protocol_version
        self._lock = threading.Lock()
        self._seq = 0

    def _next_id(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _resolve_base_url(self) -> str:
        if self._explicit_url is not None:
            return self._explicit_url
        deadline = time.monotonic() + self.discovery_timeout
        runtime_path = self.config_dir / MCP_RUNTIME_FILE_NAME
        while True:
            doc = _read_json_file(runtime_path)
            raw_url = doc.get("url") if doc is not None else None
            if isinstance(raw_url, str) and raw_url.strip():
                return _normalize_base_url(raw_url)
            if time.monotonic() >= deadline:
                raise McpError(
                    f"Timed out after {self.discovery_timeout:.2f}s waiting for {runtime_path}"
                )
            time.sleep(0.05)

    def _resolve_token(self) -> str:
        if self._explicit_token is not None:
            return self._explicit_token
        deadline = time.monotonic() + self.discovery_timeout
        auth_path = self.config_dir / MCP_AUTH_FILE_NAME
        while True:
            doc = _read_json_file(auth_path)
            raw_token: object = doc.get("token") if doc is not None else None
            if isinstance(raw_token, str):
                stripped = raw_token.strip()
                if stripped:
                    return stripped
            if time.monotonic() >= deadline:
                raise McpError(
                    f"Timed out after {self.discovery_timeout:.2f}s waiting for {auth_path}"
                )
            time.sleep(0.05)

    def health(self, *, authenticated: bool = True) -> dict[str, Any]:
        base_url = self._resolve_base_url()
        headers: dict[str, str] = {"Accept": "application/json"}
        if authenticated:
            token = self._resolve_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        url = _validate_http_url(f"{base_url}/health")
        req = Request(url, method="GET", headers=headers)  # noqa: S310
        try:
            with urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                body = resp.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise McpError(
                f"MCP /health returned HTTP {exc.code}: {detail or exc.reason}",
                status=exc.code,
            ) from exc
        except URLError as exc:
            raise McpError(f"MCP /health connection failed: {exc.reason}") from exc
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise McpError(f"Invalid JSON from MCP /health: {exc}") from exc
        if not isinstance(parsed, dict):
            raise McpError(f"Expected object from MCP /health, got {type(parsed).__name__}")
        return parsed

    def call_rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        base_url = self._resolve_base_url()
        token = self._resolve_token()
        req_id = self._next_id()
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": {} if params is None else dict(params),
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": self.protocol_version,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = _validate_http_url(f"{base_url}/mcp")
        req = Request(url, data=body, method="POST", headers=headers)  # noqa: S310
        try:
            with urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise McpError(
                f"MCP POST /mcp returned HTTP {exc.code}: {detail or exc.reason}",
                status=exc.code,
            ) from exc
        except URLError as exc:
            raise McpError(f"MCP POST /mcp connection failed: {exc.reason}") from exc

        if not raw.strip():
            return {}
        try:
            response = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise McpError(f"Invalid JSON response from MCP /mcp: {exc}") from exc
        return _extract_jsonrpc_result(response, method=method)

    def initialize(
        self,
        *,
        client_name: str = "nulz-e2e",
        client_version: str = "0.1.0",
    ) -> dict[str, Any]:
        return self.call_rpc(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": client_version},
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        result = self.call_rpc("tools/list")
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise McpError(f"Expected tools list from tools/list, got {result!r}")
        return [item for item in tools if isinstance(item, dict)]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.call_rpc(
            "tools/call",
            {
                "name": name,
                "arguments": {} if arguments is None else dict(arguments),
            },
        )


class McpStdioClient:
    """Line-delimited JSON-RPC client for ``nulz --mcp-stdio`` subprocesses."""

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout: float = 10.0,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    ) -> None:
        self.command = list(command)
        self.env = dict(env) if env is not None else None
        self.cwd = Path(cwd) if cwd is not None else None
        self.timeout = float(timeout)
        self.protocol_version = protocol_version
        self._process: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._seq_lock = threading.Lock()
        self._seq = 0

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def _next_id(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _stderr_tail(self, limit: int = 40) -> str:
        with self._stderr_lock:
            tail = self._stderr_lines[-limit:]
        return "".join(tail).strip()

    def start(self) -> None:
        if self._process is not None:
            return
        self._stdout_queue = queue.Queue()
        with self._stderr_lock:
            self._stderr_lines = []
        proc = subprocess.Popen(  # noqa: S603
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=self.env,
            cwd=str(self.cwd) if self.cwd is not None else None,
        )
        stdout = proc.stdout
        stderr = proc.stderr
        if stdout is None or stderr is None:
            proc.kill()
            proc.wait(timeout=3.0)
            raise RuntimeError("Failed to capture stdout/stderr pipes for MCP subprocess")
        self._process = proc

        def _read_stdout() -> None:
            try:
                for line in stdout:
                    self._stdout_queue.put(line)
            finally:
                self._stdout_queue.put(None)

        def _read_stderr() -> None:
            for line in stderr:
                with self._stderr_lock:
                    self._stderr_lines.append(line)
                    if len(self._stderr_lines) > 200:
                        del self._stderr_lines[:-200]

        self._stdout_thread = threading.Thread(
            target=_read_stdout, daemon=True, name="mcp-stdio-stdout"
        )
        self._stderr_thread = threading.Thread(
            target=_read_stderr, daemon=True, name="mcp-stdio-stderr"
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def close(self) -> None:
        proc = self._process
        self._process = None
        if proc is None:
            return
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=1.0)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _read_next_stdout_line(
        self,
        proc: subprocess.Popen[str],
        method: str,
        deadline: float,
    ) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise McpError(
                f"Timed out waiting for --mcp-stdio response to {method!r}; "
                f"stderr={self._stderr_tail()}"
            )
        try:
            raw_line = self._stdout_queue.get(timeout=remaining)
        except queue.Empty as exc:
            raise McpError(
                f"Timed out waiting for --mcp-stdio response to {method!r}; "
                f"stderr={self._stderr_tail()}"
            ) from exc
        if raw_line is None:
            code = proc.poll()
            raise McpError(
                f"--mcp-stdio exited before replying to {method!r} (returncode={code}); "
                f"stderr={self._stderr_tail()}"
            )
        return raw_line

    @staticmethod
    def _parse_matching_response(
        stripped: str,
        *,
        method: str,
        req_id: int,
    ) -> dict[str, Any] | None:
        try:
            response = json.loads(stripped)
        except ValueError as exc:
            raise McpError(
                f"Invalid JSON from --mcp-stdio for {method!r}: {exc}; line={stripped!r}"
            ) from exc
        if isinstance(response, dict):
            if "id" not in response:
                return None
            resp_id = response["id"]
            if resp_id is None and "error" not in response:
                return None
            if resp_id is not None and resp_id != req_id:
                return None
        return _extract_jsonrpc_result(response, method=method)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.stdin is None:
            raise McpError("McpStdioClient is not started")
        req_id = self._next_id()
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": {} if params is None else dict(params),
        }
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except OSError as exc:
            raise McpError(
                f"Failed writing to --mcp-stdio stdin: {exc}; stderr={self._stderr_tail()}"
            ) from exc

        deadline = time.monotonic() + (self.timeout if timeout is None else float(timeout))
        while True:
            stripped = self._read_next_stdout_line(proc, method, deadline).strip()
            if not stripped:
                continue
            result = self._parse_matching_response(stripped, method=method, req_id=req_id)
            if result is not None:
                return result

    def initialize(
        self,
        *,
        client_name: str = "nulz-e2e-stdio",
        client_version: str = "0.1.0",
    ) -> dict[str, Any]:
        return self.request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": client_version},
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        result = self.request("tools/list")
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise McpError(f"Expected tools list from tools/list, got {result!r}")
        return [item for item in tools if isinstance(item, dict)]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request(
            "tools/call",
            {
                "name": name,
                "arguments": {} if arguments is None else dict(arguments),
            },
        )


def _extract_jsonrpc_result(response: object, *, method: str) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise McpError(f"Expected JSON-RPC object for {method!r}, got {type(response).__name__}")
    if "error" in response:
        err = response["error"]
        if isinstance(err, dict):
            raise McpError(
                f"MCP {method!r} error ({err.get('code')}): {err.get('message')}",
                code=err.get("code"),
                data=err.get("data"),
            )
        raise McpError(f"MCP {method!r} error: {err!r}")
    result = response.get("result")
    if result is None:
        return {}
    if isinstance(result, dict):
        return result
    return {"value": result}
