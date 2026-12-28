"""Loopback newline-delimited JSON-RPC server with Qt main-thread dispatch and delayed handshake."""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
import socketserver
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

from . import PLUGIN_ID
from ._actions_perf import stop_perf_probe_for_window
from ._actions_plugins import execute_plugin_mcp_call, resolve_plugin_mcp_call
from .actions import ACTIONS, ActionResult, DeferredAction, dispatch_action
from .locators import BridgeError

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
HANDSHAKE_ENV = "NULZ_E2E_HANDSHAKE_FILE"
WAIT_PLUGINS_ENV = "NULZ_E2E_WAIT_PLUGINS"
MAX_LINE_BYTES = 16 * 1024 * 1024
DEFAULT_TIMEOUT_S = 30.0
READY_RETRY_INTERVAL_MS = 15
MAX_READY_RETRIES = 200


@dataclass(frozen=True)
class _ParsedRequest:
    req_id: object
    method: str
    params: dict[str, Any]
    async_dispatch: bool
    timeout_s: float


class _CallState:
    """Thread-safe completion holder decoupled from QEvent C++ lifetime."""

    def __init__(self, fn: Callable[[], ActionResult]) -> None:
        self.fn = fn
        self.done = threading.Event()
        self._lock = threading.Lock()
        self.result: dict[str, Any] | None = None
        self.error: BridgeError | None = None
        self.deferred_trigger: Callable[[], object] | None = None

    def finish(
        self,
        *,
        result: dict[str, Any] | None = None,
        error: BridgeError | None = None,
        deferred_trigger: Callable[[], object] | None = None,
    ) -> bool:
        with self._lock:
            if self.done.is_set():
                return False
            self.result = result
            self.error = error
            self.deferred_trigger = deferred_trigger
            self.done.set()
            return True


class _CallEvent(QEvent):
    """Custom QEvent dispatching an RPC handler onto the Qt GUI thread."""

    EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, state: _CallState) -> None:
        super().__init__(self.EVENT_TYPE)
        self.state = state


class _DeferredEvent(QEvent):
    """Custom QEvent executing a post-response deferred action on the Qt GUI thread."""

    EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, trigger: Callable[[], object]) -> None:
        super().__init__(self.EVENT_TYPE)
        self.trigger = trigger


class _MainThreadInvoker(QObject):
    """GUI-thread receiver executing posted RPC events even inside nested modal loops."""

    def customEvent(self, event: QEvent) -> None:
        if isinstance(event, _DeferredEvent):
            try:
                event.trigger()
            except Exception:
                _LOGGER.exception("Unhandled error during deferred RPC action")
            return
        if not isinstance(event, _CallEvent):
            super().customEvent(event)
            return
        state = event.state
        if state.done.is_set():
            return

        try:
            res = state.fn()
        except BridgeError as exc:
            state.finish(error=exc)
            return
        except Exception as exc:  # noqa: BLE001 - report handler crashes as RPC errors
            state.finish(
                error=BridgeError(
                    "INTERNAL_ERROR",
                    str(exc),
                    {"traceback": traceback.format_exc(limit=12)},
                )
            )
            return

        if isinstance(res, DeferredAction):
            state.finish(result=res.result, deferred_trigger=res.trigger)
            return

        state.finish(result=res)


class _ShowReadyWatcher(QObject):
    """Watches for the first window show event and delays handshake until plugins initialize."""

    def __init__(self, controller: BridgeServerController) -> None:
        super().__init__(controller.window)
        self._controller = controller
        self._scheduled = False
        self._retries = 0

    def trigger(self) -> None:
        if self._scheduled or self._controller.stopped:
            return
        self._scheduled = True
        QTimer.singleShot(0, self._check_ready)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self._controller.window
            and event.type() == QEvent.Type.Show
            and not self._scheduled
        ):
            self.trigger()
        return False

    def _check_ready(self) -> None:
        if self._controller.stopped:
            return
        win = self._controller.window
        if getattr(win, "closed", False):
            return
        if os.environ.get(WAIT_PLUGINS_ENV) != "0":
            rom_ready = getattr(win, "rom_plugin", None) is not None
            agent_ready = getattr(win, "agent_plugin", None) is not None
            if not (rom_ready and agent_ready):
                self._retries += 1
                if self._retries <= MAX_READY_RETRIES:
                    QTimer.singleShot(READY_RETRY_INTERVAL_MS, self._check_ready)
                    return
                _LOGGER.error(
                    "Timed out waiting for rom_plugin/agent_plugin initialization "
                    "(rom_ready=%s, agent_ready=%s); handshake will not be written",
                    rom_ready,
                    agent_ready,
                )
                return
        # Final singleShot(0) guarantees app.exec() is actively spinning before signaling ready.
        QTimer.singleShot(0, self._controller.write_handshake)


class _BridgeTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[socketserver.StreamRequestHandler],
        controller: BridgeServerController,
    ) -> None:
        self.controller = controller
        super().__init__(server_address, handler_cls)


def _error_response(
    req_id: object,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": req_id,
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
        },
    }


def _parse_dispatch_options(
    req_id: object, payload: dict[str, Any]
) -> tuple[dict[str, Any], bool, float] | dict[str, Any]:
    params = payload.get("params", {})
    if not isinstance(params, dict):
        return _error_response(req_id, "BAD_REQUEST", "'params' must be a JSON object")

    async_dispatch = payload.get("async_dispatch", False)
    if not isinstance(async_dispatch, bool):
        return _error_response(req_id, "BAD_REQUEST", "'async_dispatch' must be a boolean")

    raw_timeout = payload.get("timeout_s", DEFAULT_TIMEOUT_S)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        return _error_response(req_id, "BAD_REQUEST", "'timeout_s' must be a number")
    return params, async_dispatch, max(0.1, float(raw_timeout))


def _parse_request(payload: object, expected_token: str) -> _ParsedRequest | dict[str, Any]:
    if not isinstance(payload, dict):
        return _error_response(None, "BAD_REQUEST", "request must be a JSON object")

    req_id = payload.get("id")
    raw_token = payload.get("token")
    if not isinstance(raw_token, str) or not hmac.compare_digest(raw_token, expected_token):
        return _error_response(req_id, "UNAUTHORIZED", "invalid or missing auth token")

    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return _error_response(req_id, "BAD_REQUEST", "request requires non-empty string 'method'")

    options = _parse_dispatch_options(req_id, payload)
    if isinstance(options, dict):
        return options
    params, async_dispatch, timeout_s = options

    if method not in ACTIONS:
        return _error_response(req_id, "UNKNOWN_METHOD", f"unknown RPC method: {method!r}")

    return _ParsedRequest(
        req_id=req_id,
        method=method,
        params=params,
        async_dispatch=async_dispatch,
        timeout_s=timeout_s,
    )


def _process_request(
    controller: BridgeServerController,
    payload: object,
    *,
    _deferred_sink: list[Callable[[], object]] | None = None,
) -> dict[str, Any]:
    parsed = _parse_request(payload, controller.token)
    if isinstance(parsed, dict):
        return parsed

    try:
        if parsed.method == "invoke_plugin_mcp_tool":
            resolved: list[tuple[str, str, dict[str, Any], Any]] = []

            def _resolve_mcp_call() -> dict[str, Any]:
                resolved.append(resolve_plugin_mcp_call(controller.window, parsed.params))
                return {}

            controller.invoke_on_main_thread(
                _resolve_mcp_call,
                async_dispatch=parsed.async_dispatch,
                timeout_s=parsed.timeout_s,
                _deferred_sink=_deferred_sink,
            )
            server_name, tool_name, arguments, handler = resolved[0]
            result = execute_plugin_mcp_call(server_name, tool_name, arguments, handler)
        else:
            result = controller.invoke_on_main_thread(
                lambda: dispatch_action(
                    parsed.method,
                    controller.window,
                    parsed.params,
                    async_dispatch=parsed.async_dispatch,
                ),
                async_dispatch=parsed.async_dispatch,
                timeout_s=parsed.timeout_s,
                _deferred_sink=_deferred_sink,
            )
    except BridgeError as exc:
        return _error_response(parsed.req_id, exc.code, exc.message, exc.details)
    except Exception as exc:  # noqa: BLE001 - report dispatch failures as RPC errors
        return _error_response(parsed.req_id, "INTERNAL_ERROR", str(exc))

    return {"id": parsed.req_id, "ok": True, "result": result}


def _handle_line(
    controller: BridgeServerController,
    raw_line: bytes,
    deferred_sink: list[Callable[[], object]],
) -> dict[str, Any]:
    if len(raw_line) > MAX_LINE_BYTES:
        return _error_response(None, "BAD_REQUEST", "request line exceeds maximum length")
    try:
        payload = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _error_response(None, "BAD_REQUEST", f"invalid JSON request: {exc}")
    return _process_request(controller, payload, _deferred_sink=deferred_sink)


class _BridgeRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server = self.server
        if not isinstance(server, _BridgeTCPServer):
            return
        controller = server.controller
        while not controller.stopped:
            try:
                raw_line = self.rfile.readline(MAX_LINE_BYTES + 1)
            except OSError:
                break
            if not raw_line:
                break
            if len(raw_line) <= MAX_LINE_BYTES and not raw_line.strip():
                continue
            deferred_sink: list[Callable[[], object]] = []
            resp = _handle_line(controller, raw_line, deferred_sink)
            encoded = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            try:
                self.wfile.write(encoded)
                self.wfile.flush()
            except OSError:
                break
            for trigger in deferred_sink:
                controller.post_deferred(trigger)


class BridgeServerController:
    """Owns the loopback TCP RPC server, Qt main-thread invoker, and handshake lifecycle."""

    def __init__(self, window: QWidget) -> None:
        self.window = window
        self.token = secrets.token_urlsafe(24)
        self.port = 0
        self._lock = threading.Lock()
        self._stopped = False
        self._handshake_written = False
        self._pending_calls: set[_CallState] = set()
        self._server: _BridgeTCPServer | None = None
        self._thread: threading.Thread | None = None
        self._invoker = _MainThreadInvoker(window)
        self._watcher = _ShowReadyWatcher(self)

    @property
    def stopped(self) -> bool:
        return self._stopped

    def start(self) -> None:
        """Bind loopback server in a daemon thread and watch for main window show event."""
        with self._lock:
            if self._server is not None or self._stopped:
                return
            server = _BridgeTCPServer(("127.0.0.1", 0), _BridgeRequestHandler, self)
            self.port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
                name="nulz-e2e-bridge-rpc",
            )
            self._server = server
            self._thread = thread
            thread.start()

        self.window.installEventFilter(self._watcher)
        if self.window.isVisible():
            self._watcher.trigger()

    def post_deferred(self, trigger: Callable[[], object]) -> None:
        """Queue a post-response deferred action onto the Qt GUI thread."""
        with self._lock:
            if self._stopped:
                return
            app = QApplication.instance()
            if app is None:
                return
            with contextlib.suppress(RuntimeError):
                QApplication.postEvent(self._invoker, _DeferredEvent(trigger))

    def invoke_on_main_thread(
        self,
        fn: Callable[[], ActionResult],
        *,
        async_dispatch: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        _deferred_sink: list[Callable[[], object]] | None = None,
    ) -> dict[str, Any]:
        del async_dispatch
        state = _CallState(fn)
        event = _CallEvent(state)
        with self._lock:
            if self._stopped:
                raise BridgeError("NOT_READY", "bridge server is shutting down")
            app = QApplication.instance()
            if app is None:
                raise BridgeError("NOT_READY", "QApplication instance is not active")
            self._pending_calls.add(state)
            try:
                QApplication.postEvent(self._invoker, event)
            except RuntimeError as exc:
                self._pending_calls.discard(state)
                raise BridgeError("NOT_READY", f"failed to post RPC event: {exc}") from exc

        try:
            if not state.done.wait(timeout=timeout_s):
                state.finish(
                    error=BridgeError("TIMEOUT", f"RPC action timed out after {timeout_s:.1f}s")
                )
        finally:
            with self._lock:
                self._pending_calls.discard(state)

        if state.error is not None:
            raise state.error
        if state.deferred_trigger is not None:
            if _deferred_sink is not None:
                _deferred_sink.append(state.deferred_trigger)
            else:
                self.post_deferred(state.deferred_trigger)
        return state.result if state.result is not None else {}

    def write_handshake(self) -> None:
        """Atomically write the bridge connection descriptor to NULZ_E2E_HANDSHAKE_FILE."""
        with self._lock:
            if self._stopped or self._handshake_written:
                return
            self._handshake_written = True

        raw_path = os.environ.get(HANDSHAKE_ENV, "").strip()
        if not raw_path:
            return
        dest = Path(raw_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / f"{dest.name}.tmp.{os.getpid()}"
        payload = {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "plugin_id": PLUGIN_ID,
            "qpa_platform": QGuiApplication.platformName(),
            "window_title": str(self.window.windowTitle()),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(dest)

    def stop(self) -> None:
        """Idempotently remove event filters and shut down the loopback TCP server."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            pending = list(self._pending_calls)
            self._pending_calls.clear()
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        for state in pending:
            state.finish(error=BridgeError("NOT_READY", "bridge server stopped"))

        with contextlib.suppress(RuntimeError):
            stop_perf_probe_for_window(self.window)

        with contextlib.suppress(RuntimeError):
            self.window.removeEventFilter(self._watcher)

        if server is not None:
            with contextlib.suppress(OSError):
                server.shutdown()
            with contextlib.suppress(OSError):
                server.server_close()

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
