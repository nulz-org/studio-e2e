"""Toolkit-free loopback JSON-RPC client for the nulz.e2e.bridge plugin."""

from __future__ import annotations

import base64
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

DEFAULT_TAB_BAR_LOCATOR: dict[str, str] = {"ui_id": "tabs.qtabbar"}
_UNSET: Any = object()


def _resolve_client_path(path: Path | str) -> Path:
    """Resolve relative paths against the client cwd while preserving symlinks."""
    return Path(os.path.abspath(Path(path).expanduser()))  # noqa: PTH100


class BridgeError(RuntimeError):
    """Structured error returned by the nulz.e2e.bridge TCP server."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details) if isinstance(details, dict) else {}
        super().__init__(f"[{self.code}] {self.message}")


class BridgeClient:
    """Newline-delimited JSON-RPC client talking to ``nulz_e2e_bridge`` over loopback TCP."""

    def __init__(
        self,
        host: str,
        port: int,
        token: str,
        *,
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._seq = 0

    def _next_id(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        async_dispatch: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send one JSON-RPC request over a fresh loopback TCP connection."""
        req_id = self._next_id()
        effective_timeout = self.timeout if timeout is None else float(timeout)
        payload = {
            "id": req_id,
            "token": self.token,
            "method": method,
            "params": {} if params is None else dict(params),
            "async_dispatch": bool(async_dispatch),
            "timeout_s": effective_timeout,
        }
        wire = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )

        with socket.create_connection((self.host, self.port), timeout=effective_timeout) as sock:
            sock.settimeout(effective_timeout + 1.0)
            sock.sendall(wire)
            raw_line = self._recv_line(sock)

        if not raw_line:
            raise BridgeError(
                "connection_closed",
                f"Bridge closed connection before replying to {method!r}",
            )
        try:
            response = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BridgeError(
                "invalid_response",
                f"Invalid JSON response for {method!r}: {exc}",
            ) from exc

        if not isinstance(response, dict):
            raise BridgeError(
                "invalid_response",
                f"Expected JSON object response for {method!r}, got {type(response).__name__}",
            )
        resp_id = response.get("id")
        if resp_id is not None and resp_id != req_id:
            raise BridgeError(
                "mismatched_id",
                f"Expected response id {req_id} for {method!r}, got {resp_id!r}",
            )
        if not response.get("ok"):
            err = response.get("error")
            if isinstance(err, dict):
                raise BridgeError(
                    str(err.get("code", "bridge_error")),
                    str(err.get("message", f"Request {method!r} failed")),
                    err.get("details") if isinstance(err.get("details"), dict) else None,
                )
            raise BridgeError("bridge_error", f"Request {method!r} failed: {response!r}")

        result = response.get("result")
        if result is None:
            return {}
        if isinstance(result, dict):
            return result
        return {"value": result}

    @staticmethod
    def _recv_line(sock: socket.socket) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            nl_index = chunk.find(b"\n")
            if nl_index != -1:
                chunks.append(chunk[:nl_index])
                break
            chunks.append(chunk)
        return b"".join(chunks).strip()

    @staticmethod
    def _matches_from_query(result: dict[str, Any]) -> list[dict[str, Any]]:
        matches = result.get("matches")
        if isinstance(matches, list):
            return [item for item in matches if isinstance(item, dict)]
        return []

    def _safe_state_summary(self) -> str:
        try:
            state = self.get_state()
        except (OSError, RuntimeError, ValueError) as exc:
            return f"<state unavailable: {exc}>"
        return json.dumps(state, ensure_ascii=False, sort_keys=True)

    # ------------------------------------------------------------------
    # Inspection & synchronization
    # ------------------------------------------------------------------

    def ping(self) -> dict[str, Any]:
        return self.call("ping")

    def get_state(self) -> dict[str, Any]:
        return self.call("get_state")

    def dump_tree(
        self,
        *,
        scope: str = "all",
        max_depth: int = 12,
        visible_only: bool = False,
        include_actions: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "dump_tree",
            {
                "scope": scope,
                "max_depth": int(max_depth),
                "visible_only": bool(visible_only),
                "include_actions": bool(include_actions),
            },
        )

    def query(self, locator: dict[str, Any], *, limit: int = 50) -> dict[str, Any]:
        return self.call("query", {"locator": dict(locator), "limit": int(limit)})

    def get_widget_info(self, locator: dict[str, Any]) -> dict[str, Any]:
        return self.call("get_widget_info", {"locator": dict(locator)})

    def wait_for(
        self,
        locator: dict[str, Any],
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.05,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + float(timeout)
        last_error: str | None = None
        while True:
            try:
                res = self.query(locator, limit=1)
                matches = self._matches_from_query(res)
                if matches:
                    return matches[0]
                last_error = None
            except BridgeError as exc:
                last_error = str(exc)
            if time.monotonic() >= deadline:
                detail = (
                    f"; last error: {last_error}" if last_error is not None and last_error else ""
                )
                raise TimeoutError(
                    f"Timed out after {timeout:.2f}s waiting for locator {locator!r}{detail}; "
                    f"state={self._safe_state_summary()}"
                )
            time.sleep(poll_interval)

    def wait_gone(
        self,
        locator: dict[str, Any],
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.05,
    ) -> None:
        deadline = time.monotonic() + float(timeout)
        last_matches: list[dict[str, Any]] = []
        while True:
            res = self.query(locator, limit=1)
            last_matches = self._matches_from_query(res)
            if not last_matches:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {timeout:.2f}s waiting for locator {locator!r} to disappear; "
                    f"still matched={last_matches!r}; state={self._safe_state_summary()}"
                )
            time.sleep(poll_interval)

    def wait_for_state(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.05,
        description: str = "state condition",
    ) -> dict[str, Any]:
        deadline = time.monotonic() + float(timeout)
        last_state: dict[str, Any] | None = None
        while True:
            state = self.get_state()
            last_state = state
            if predicate(state):
                return state
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {timeout:.2f}s waiting for {description}; "
                    f"last_state={last_state!r}"
                )
            time.sleep(poll_interval)

    def wait_for_modal(
        self,
        *,
        ui_id: str | None = None,
        class_name: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        def _matches(state: dict[str, Any]) -> bool:
            modal = state.get("active_modal")
            if not isinstance(modal, dict):
                return False
            if ui_id is not None and modal.get("ui_id") != ui_id:
                return False
            modal_cls = modal.get("class") or modal.get("class_name")
            return class_name is None or (isinstance(modal_cls, str) and modal_cls == class_name)

        desc_parts = ["active modal"]
        if ui_id is not None:
            desc_parts.append(f"ui_id={ui_id!r}")
        if class_name is not None:
            desc_parts.append(f"class_name={class_name!r}")
        state = self.wait_for_state(_matches, timeout=timeout, description=" ".join(desc_parts))
        return dict(state["active_modal"])

    def wait_for_no_modal(self, *, timeout: float = 10.0) -> None:
        self.wait_for_state(
            lambda state: state.get("active_modal") is None,
            timeout=timeout,
            description="no active modal",
        )

    # ------------------------------------------------------------------
    # Input & UI actions
    # ------------------------------------------------------------------

    def click(  # noqa: PLR0913
        self,
        locator: dict[str, Any],
        *,
        button: str = "left",
        pos: tuple[int, int] | None = None,
        modifiers: Sequence[str] = (),
        resolve_child: bool = True,
        splitter_handle_index: int | None = None,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(locator),
            "button": button,
            "modifiers": list(modifiers),
            "resolve_child": bool(resolve_child),
        }
        if pos is not None:
            params["pos"] = [int(pos[0]), int(pos[1])]
        if splitter_handle_index is not None:
            params["splitter_handle_index"] = int(splitter_handle_index)
        return self.call("click", params, async_dispatch=async_dispatch)

    def double_click(
        self,
        locator: dict[str, Any],
        *,
        button: str = "left",
        pos: tuple[int, int] | None = None,
        modifiers: Sequence[str] = (),
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(locator),
            "button": button,
            "modifiers": list(modifiers),
        }
        if pos is not None:
            params["pos"] = [int(pos[0]), int(pos[1])]
        return self.call("double_click", params, async_dispatch=async_dispatch)

    def right_click(
        self,
        locator: dict[str, Any],
        *,
        pos: tuple[int, int] | None = None,
        context_menu: bool = True,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(locator),
            "context_menu": bool(context_menu),
        }
        if pos is not None:
            params["pos"] = [int(pos[0]), int(pos[1])]
        return self.call("right_click", params, async_dispatch=async_dispatch)

    def hover(
        self,
        locator: dict[str, Any],
        *,
        pos: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"locator": dict(locator)}
        if pos is not None:
            params["pos"] = [int(pos[0]), int(pos[1])]
        return self.call("hover", params)

    def leave(self, locator: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if locator is not None:
            params["locator"] = dict(locator)
        return self.call("leave", params)

    def key_press(
        self,
        key: str,
        *,
        modifiers: Sequence[str] = (),
        locator: dict[str, Any] | None = None,
        text: str = "",
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "key": key,
            "modifiers": list(modifiers),
            "text": text,
        }
        if locator is not None:
            params["locator"] = dict(locator)
        return self.call("key_press", params, async_dispatch=async_dispatch)

    def type_text(
        self,
        text: str,
        *,
        locator: dict[str, Any] | None = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"text": text, "clear": bool(clear)}
        if locator is not None:
            params["locator"] = dict(locator)
        return self.call("type_text", params)

    def set_text(self, locator: dict[str, Any], text: str) -> dict[str, Any]:
        return self.call("set_text", {"locator": dict(locator), "text": text})

    def select_combo(
        self,
        locator: dict[str, Any],
        *,
        text: str | None = None,
        index: int | None = None,
        data: object = _UNSET,
        emit_activated: bool = True,
    ) -> dict[str, Any]:
        if text is None and index is None and data is _UNSET:
            raise ValueError("select_combo requires text, index, or data")
        params: dict[str, Any] = {
            "locator": dict(locator),
            "emit_activated": bool(emit_activated),
        }
        if text is not None:
            params["text"] = text
        if index is not None:
            params["index"] = int(index)
        if data is not _UNSET:
            params["data"] = data
        return self.call("select_combo", params)

    def select_list_item(  # noqa: PLR0913
        self,
        locator: dict[str, Any],
        *,
        text: str | None = None,
        text_contains: str | None = None,
        row: int | None = None,
        user_data: object = None,
        column: int = 0,
        click: bool = True,
        right_click: bool = False,
        double_click: bool = False,
        expand: bool = True,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        if text is None and text_contains is None and row is None and user_data is None:
            raise ValueError(
                "select_list_item requires at least one of text, text_contains, row, or user_data"
            )
        params: dict[str, Any] = {
            "locator": dict(locator),
            "column": int(column),
            "click": bool(click),
            "double_click": bool(double_click),
            "expand": bool(expand),
        }
        if right_click:
            params["right_click"] = True
        if text is not None:
            params["text"] = text
        if text_contains is not None:
            params["text_contains"] = text_contains
        if row is not None:
            params["row"] = int(row)
        if user_data is not None:
            params["user_data"] = user_data
        return self.call("select_list_item", params, async_dispatch=async_dispatch)

    def click_tab(  # noqa: PLR0913
        self,
        locator: dict[str, Any] | None = None,
        *,
        index: int | None = None,
        text: str | None = None,
        button: str = "left",
        double_click: bool = False,
        context_menu: bool = False,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(DEFAULT_TAB_BAR_LOCATOR if locator is None else locator),
            "button": button,
            "double_click": bool(double_click),
            "context_menu": bool(context_menu),
        }
        if index is not None:
            params["index"] = int(index)
        if text is not None:
            params["text"] = text
        return self.call("click_tab", params, async_dispatch=async_dispatch)

    def trigger_action(  # noqa: PLR0913
        self,
        *,
        ui_id: str | None = None,
        action_key: str | None = None,
        text: str | None = None,
        strict: bool = False,
        force: bool = False,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        if ui_id is None and action_key is None and text is None:
            raise ValueError("trigger_action requires at least one of ui_id, action_key, or text")
        params: dict[str, Any] = {
            "strict": bool(strict),
            "force": bool(force),
        }
        if ui_id is not None:
            params["ui_id"] = ui_id
        if action_key is not None:
            params["action_key"] = action_key
        if text is not None:
            params["text"] = text
        return self.call("trigger_action", params, async_dispatch=async_dispatch)

    def drag_drop_mime(
        self,
        target_locator: dict[str, Any],
        mime_data: dict[str, str],
        *,
        pos: tuple[int, int] | None = None,
        action: str = "copy",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "target_locator": dict(target_locator),
            "mime_data": dict(mime_data),
            "action": action,
        }
        if pos is not None:
            params["pos"] = [int(pos[0]), int(pos[1])]
        return self.call("drag_drop_mime", params)

    def mouse_drag(  # noqa: PLR0913
        self,
        source_locator: dict[str, Any],
        *,
        source_pos: tuple[int, int] | None = None,
        dx: int = 0,
        dy: int = 0,
        target_locator: dict[str, Any] | None = None,
        target_pos: tuple[int, int] | None = None,
        steps: int = 8,
        button: str = "left",
        splitter_handle_index: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "source_locator": dict(source_locator),
            "dx": int(dx),
            "dy": int(dy),
            "steps": int(steps),
            "button": button,
        }
        if source_pos is not None:
            params["source_pos"] = [int(source_pos[0]), int(source_pos[1])]
        if target_locator is not None:
            params["target_locator"] = dict(target_locator)
        if target_pos is not None:
            params["target_pos"] = [int(target_pos[0]), int(target_pos[1])]
        if splitter_handle_index is not None:
            params["splitter_handle_index"] = int(splitter_handle_index)
        return self.call("mouse_drag", params)

    def scroll_widget(
        self,
        locator: dict[str, Any],
        *,
        vertical: int | None = None,
        horizontal: int | None = None,
        to_bottom: bool = False,
        to_top: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(locator),
            "to_bottom": bool(to_bottom),
            "to_top": bool(to_top),
        }
        if vertical is not None:
            params["vertical"] = int(vertical)
        if horizontal is not None:
            params["horizontal"] = int(horizontal)
        return self.call("scroll_widget", params)

    def wheel(  # noqa: PLR0913
        self,
        locator: dict[str, Any],
        *,
        angle_delta_y: int = -120,
        angle_delta_x: int = 0,
        x: int | None = None,
        y: int | None = None,
        modifiers: Sequence[str] = (),
        use_viewport: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "locator": dict(locator),
            "angle_delta_y": int(angle_delta_y),
            "angle_delta_x": int(angle_delta_x),
            "modifiers": list(modifiers),
            "use_viewport": bool(use_viewport),
        }
        if x is not None:
            params["x"] = int(x)
        if y is not None:
            params["y"] = int(y)
        return self.call("wheel", params)

    def set_text_selection(
        self,
        locator: dict[str, Any],
        start: int,
        end: int,
    ) -> dict[str, Any]:
        return self.call(
            "set_text_selection",
            {"locator": dict(locator), "start": int(start), "end": int(end)},
        )

    def get_text_selection(self, locator: dict[str, Any]) -> dict[str, Any]:
        return self.call("get_text_selection", {"locator": dict(locator)})

    def activate_link(  # noqa: PLR0913
        self,
        locator: dict[str, Any],
        *,
        href: str | None = None,
        text_contains: str | None = None,
        link_index: int = 0,
        require_present: bool = True,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        if href is None and text_contains is None:
            raise ValueError("activate_link requires href or text_contains")
        params: dict[str, Any] = {
            "locator": dict(locator),
            "link_index": int(link_index),
            "require_present": bool(require_present),
        }
        if href is not None:
            params["href"] = href
        if text_contains is not None:
            params["text_contains"] = text_contains
        return self.call("activate_link", params, async_dispatch=async_dispatch)

    def screenshot(
        self,
        *,
        locator: dict[str, Any] | None = None,
        output_path: Path | str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if locator is not None:
            params["locator"] = dict(locator)
        target_path: Path | None = None
        if output_path is not None:
            target_path = _resolve_client_path(output_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            params["output_path"] = str(target_path)
        result = self.call("screenshot", params)
        if target_path is not None and not target_path.exists():
            encoded = result.get("png_b64") or result.get("png_base64") or result.get("data_b64")
            if isinstance(encoded, str) and encoded:
                target_path.write_bytes(base64.b64decode(encoded))
        return result

    def dialog_action(  # noqa: PLR0913
        self,
        action: str = "accept",
        *,
        button: str | None = None,
        file_path: Path | str | None = None,
        color: str | None = None,
        accept: bool | None = None,
        locator: dict[str, Any] | None = None,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"action": action}
        if button is not None:
            params["button"] = button
        if file_path is not None:
            params["file_path"] = str(_resolve_client_path(file_path))
        if color is not None:
            params["color"] = color
        if accept is not None:
            params["accept"] = bool(accept)
        if locator is not None:
            params["locator"] = dict(locator)
        return self.call("dialog_action", params, async_dispatch=async_dispatch)

    def set_window_size(
        self,
        width: int,
        height: int,
        *,
        x: int | None = None,
        y: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"width": int(width), "height": int(height)}
        if x is not None:
            params["x"] = int(x)
        if y is not None:
            params["y"] = int(y)
        return self.call("set_window_size", params)

    def clear_focus(self) -> dict[str, Any]:
        return self.call("clear_focus", {})

    def process_events(self, *, rounds: int = 2, delay_ms: int = 0) -> dict[str, Any]:
        return self.call(
            "process_events",
            {"rounds": int(rounds), "delay_ms": int(delay_ms)},
        )

    def close_window(
        self,
        *,
        force: bool = False,
        async_dispatch: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "close_window",
            {"force": bool(force)},
            async_dispatch=async_dispatch,
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # External sensors
    # ------------------------------------------------------------------

    def attach_external_sensor(
        self,
        interface: str,
        channel: str = "",
        *,
        sensor_id: str | None = None,
        bitrate: int = 500_000,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "interface": interface,
            "channel": channel,
            "bitrate": int(bitrate),
        }
        if sensor_id is not None:
            params["sensor_id"] = sensor_id
        if options is not None:
            params["options"] = dict(options)
        return self.call("attach_external_sensor", params)

    def detach_external_sensor(self, sensor_id: str) -> dict[str, Any]:
        return self.call("detach_external_sensor", {"sensor_id": sensor_id})

    # ------------------------------------------------------------------
    # Plugin host & MCP inspection
    # ------------------------------------------------------------------

    def get_plugin_host_info(self) -> dict[str, Any]:
        return self.call("get_plugin_host_info", {})

    def invoke_plugin_mcp_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "server_name": server_name,
            "tool_name": tool_name,
            "arguments": {} if arguments is None else dict(arguments),
        }
        return self.call("invoke_plugin_mcp_tool", params, timeout=timeout)
