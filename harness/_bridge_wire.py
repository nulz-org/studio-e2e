"""Low-level wire, JSON-RPC framing, and dialog-matching helpers for ``BridgeClient``."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any


def resolve_client_path(path: Path | str) -> Path:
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


def recv_line(sock: socket.socket) -> bytes:
    """Read one newline-delimited JSON frame from a blocking TCP socket."""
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


def send_rpc_call(  # noqa: PLR0913
    host: str,
    port: int,
    token: str,
    *,
    req_id: int,
    method: str,
    params: dict[str, Any] | None,
    async_dispatch: bool,
    timeout: float,
) -> dict[str, Any]:
    """Send one JSON-RPC request over a fresh loopback TCP connection and decode the response."""
    payload = {
        "id": req_id,
        "token": token,
        "method": method,
        "params": {} if params is None else dict(params),
        "async_dispatch": bool(async_dispatch),
        "timeout_s": timeout,
    }
    wire = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout + 1.0)
        sock.sendall(wire)
        raw_line = recv_line(sock)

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


def state_dialogs(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return open dialog descriptors from a ``get_state`` payload."""
    raw = state.get("open_dialogs")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    modal = state.get("active_modal")
    if isinstance(modal, dict):
        return [modal]
    return []


def dialog_matches(
    dialog: dict[str, Any],
    *,
    ui_id: str | None = None,
    class_name: str | None = None,
    modal: bool | None = None,
) -> bool:
    """Return True when a serialized dialog descriptor matches the requested criteria."""
    if ui_id is not None and dialog.get("ui_id") != ui_id:
        return False
    dlg_cls = dialog.get("class") or dialog.get("class_name")
    if class_name is not None and not (isinstance(dlg_cls, str) and dlg_cls == class_name):
        return False
    if modal is not None:
        dlg_modal = dialog.get("modal")
        if not isinstance(dlg_modal, bool) or dlg_modal != modal:
            return False
    return True


def format_dialog_desc(
    prefix: str,
    *,
    ui_id: str | None = None,
    class_name: str | None = None,
    modal: bool | None = None,
) -> str:
    """Build a human-readable wait description for dialog predicates."""
    parts = [prefix]
    if ui_id is not None:
        parts.append(f"ui_id={ui_id!r}")
    if class_name is not None:
        parts.append(f"class_name={class_name!r}")
    if modal is not None:
        parts.append(f"modal={modal!r}")
    return " ".join(parts)
