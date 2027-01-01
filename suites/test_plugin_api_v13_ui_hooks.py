"""Out-of-process E2E tests for Plugin API v1.3 scoped GUI-thread UI bus and audio hooks."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
import zipfile
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_UI_HOOKS_PLUGIN_ID = "e2e.ui_hooks"
_BROKEN_HOOKS_PLUGIN_ID = "e2e.ui_hooks.broken"
_HOOK_CAN_ID = 0x6F8
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)

_UI_HOOKS_PLUGIN_SOURCE = '''"""Synthetic Plugin API v1.3 probe for UI bus and audio hooks."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from nulz_studio_sdk import (
    FrameRecord,
    MenuContribution,
    MenuItemSpec,
    PluginManifest,
)

_AUDIT_ENV = "NULZ_E2E_UI_HOOKS_AUDIT_PATH"
_ENABLE_CAPTURE_ENV = "NULZ_E2E_UI_HOOKS_ENABLE_CAPTURE"
_HOOK_CAN_ID = 0x6F8
_WRITE_LOCK = threading.Lock()


def _audit_path() -> Path | None:
    raw = os.environ.get(_AUDIT_ENV, "").strip()
    return Path(raw) if raw else None


def _count_existing_events(event_name: str) -> int:
    path = _audit_path()
    if path is None or not path.is_file():
        return 0
    count = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("event") == event_name:
            count += 1
    return count


def _record_event(payload: dict[str, Any]) -> None:
    path = _audit_path()
    if path is None:
        return
    line = json.dumps(payload, separators=(",", ":")) + "\\n"
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()


class _HooksDemoSource:
    source_id = "e2e.ui_hooks_demo"
    display_name = "E2E UI Hooks Demo Frames"
    mode = "frames"
    priority = 1

    def reset(self, *, scenario: str | None = None) -> None:
        del scenario

    def step(self, elapsed_s: float, dt_s: float) -> list[FrameRecord]:
        del dt_s
        return [
            FrameRecord(
                arbitration_id=_HOOK_CAN_ID,
                data=b"\\xde\\xad\\xbe\\xef\\x01\\x02\\x03\\x04",
                timestamp=float(elapsed_s),
                dlc=8,
            )
        ]


class E2EUiHooksPlugin:
    manifest = PluginManifest(
        plugin_id="e2e.ui_hooks",
        name="E2E UI Hooks v1.3 Plugin",
        version="1.0.0",
        api_version="1.3",
        description="Synthetic Plugin API v1.3 probe for scoped UI bus and audio hooks.",
        capabilities=("demo_source", "menu"),
        default_enabled=True,
    )

    def register_core(self, ctx: Any) -> None:
        ctx.register_demo_source(_HooksDemoSource())
        _record_event(
            {
                "event": "register_core",
                "api_version": str(getattr(ctx, "api_version", "")),
            }
        )

    def register_ui(self, ctx: Any) -> None:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication

        gen = _count_existing_events("register_ui") + 1
        window = ctx.window
        ctrl = ctx.controller
        non_live_counts: dict[tuple[str, str], int] = {}

        def _on_gui_thread() -> bool:
            app = QApplication.instance()
            return app is not None and QThread.currentThread() is app.thread()

        def _source_mode() -> str:
            if ctrl is None:
                return "none"
            if getattr(ctrl, "demo_source", False):
                return "demo"
            return "live"

        def _window_closed() -> bool:
            return bool(getattr(window, "closed", False))

        bool_rejected = False
        try:
            ctx.register_can_rx_listener(True, lambda _a, _d: None)
        except TypeError:
            bool_rejected = True

        audio = getattr(window, "audio", None)
        orig_play = getattr(audio, "play", None) if audio is not None else None
        if audio is not None and callable(orig_play):

            def _spy_play(cue: str, **kwargs: Any) -> bool:
                _record_event(
                    {
                        "event": "audio_play",
                        "gen": gen,
                        "cue": str(cue),
                        "on_gui_thread": _on_gui_thread(),
                        "window_closed": _window_closed(),
                    }
                )
                return bool(orig_play(cue, **kwargs))

            audio.play = _spy_play

        def _log_can_rx(kind: str, arb_id: int, data: bytes) -> None:
            mode = _source_mode()
            if mode != "live":
                key = (kind, mode)
                seen = non_live_counts.get(key, 0)
                if seen >= 12:
                    return
                non_live_counts[key] = seen + 1
            _record_event(
                {
                    "event": kind,
                    "gen": gen,
                    "arb_id": int(arb_id),
                    "data_hex": bytes(data).hex().upper(),
                    "source_mode": mode,
                    "on_gui_thread": _on_gui_thread(),
                    "window_closed": _window_closed(),
                }
            )

        def _on_live_only(arb_id: int, data: bytes) -> None:
            _log_can_rx("can_rx_live_only", arb_id, data)

        def _on_all_sources(arb_id: int, data: bytes) -> None:
            _log_can_rx("can_rx_all", arb_id, data)

        def _on_lifecycle(ev: str) -> None:
            _record_event(
                {
                    "event": "bus_lifecycle",
                    "gen": gen,
                    "lifecycle_event": str(ev),
                    "on_gui_thread": _on_gui_thread(),
                    "window_closed": _window_closed(),
                }
            )

        def _on_shutdown() -> None:
            _record_event(
                {
                    "event": "shutdown",
                    "gen": gen,
                    "on_gui_thread": _on_gui_thread(),
                    "window_closed": _window_closed(),
                }
            )

        # Default live_only=True plus explicit live_only=False on the same arbitration ID.
        ctx.register_can_rx_listener(_HOOK_CAN_ID, _on_live_only)
        ctx.register_can_rx_listener(_HOOK_CAN_ID, _on_all_sources, live_only=False)
        ctx.register_bus_lifecycle_listener(_on_lifecycle)
        ctx.register_shutdown_listener(_on_shutdown)

        cap_cb = None
        if (
            os.environ.get(_ENABLE_CAPTURE_ENV, "").strip() == "1"
            and ctrl is not None
            and callable(getattr(ctrl, "add_can_rx_listener", None))
        ):

            def _on_capture(arb_id: int, data: bytes) -> None:
                _record_event(
                    {
                        "event": "can_rx_capture",
                        "gen": gen,
                        "arb_id": int(arb_id),
                        "data_hex": bytes(data).hex().upper(),
                        "tid": threading.get_ident(),
                    }
                )

            cap_cb = _on_capture
            ctrl.add_can_rx_listener(_HOOK_CAN_ID, _on_capture, live_only=True)

        ctx.register_menu(
            MenuContribution(
                menu_id="e2e.ui_hooks",
                title="E2E UI Hooks",
                parent_menu="tools",
                items=(
                    MenuItemSpec(
                        item_id="e2e_hooks.cue_start",
                        label="Play Stream Start Cue",
                        handler=lambda: (
                            ctx.play_audio_cue("  stream_start  "),
                            ctx.play_audio_cue("   "),
                        ),
                    ),
                    MenuItemSpec(
                        item_id="e2e_hooks.cue_stop",
                        label="Play Stream Stop Cue",
                        handler=lambda: ctx.play_audio_cue("stream_stop"),
                    ),
                ),
            )
        )

        def _cleanup() -> None:
            if cap_cb is not None and ctrl is not None:
                rem = getattr(ctrl, "remove_can_rx_listener", None)
                if callable(rem):
                    rem(cap_cb)
            if audio is not None and callable(orig_play):
                audio.play = orig_play
            _record_event(
                {
                    "event": "cleanup",
                    "gen": gen,
                    "on_gui_thread": _on_gui_thread(),
                    "window_closed": _window_closed(),
                }
            )

        ctx.add_cleanup(_cleanup)
        _record_event(
            {
                "event": "register_ui",
                "gen": gen,
                "api_version": str(getattr(ctx, "api_version", "")),
                "has_controller": ctrl is not None,
                "bool_arb_id_rejected": bool_rejected,
                "on_gui_thread": _on_gui_thread(),
                "gui_tid": threading.get_ident(),
            }
        )
        ctx.play_audio_cue("stream_start")


def create_plugin() -> E2EUiHooksPlugin:
    return E2EUiHooksPlugin()
'''

_BROKEN_UI_HOOKS_PLUGIN_SOURCE = '''"""Plugin API v1.3 probe failing in register_ui after hooks."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from nulz_studio_sdk import PluginManifest

_AUDIT_ENV = "NULZ_E2E_BROKEN_HOOKS_AUDIT_PATH"
_HOOK_CAN_ID = 0x6F8


def _log(payload: dict[str, Any]) -> None:
    raw = os.environ.get(_AUDIT_ENV, "").strip()
    if not raw:
        return
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, separators=(",", ":")) + "\\n")
        fh.flush()


class BrokenUiHooksPlugin:
    manifest = PluginManifest(
        plugin_id="e2e.ui_hooks.broken",
        name="E2E Broken UI Hooks Plugin",
        version="1.0.0",
        api_version="1.3",
        description="Fails in register_ui after attaching scoped bus hooks to test rollback.",
        capabilities=(),
        default_enabled=True,
    )

    def register_core(self, ctx: Any) -> None:
        del ctx

    def register_ui(self, ctx: Any) -> None:
        _log({"event": "register_ui_entered"})
        ctx.register_can_rx_listener(
            _HOOK_CAN_ID,
            lambda arb, data: _log(
                {"event": "leaked_can_rx", "arb_id": int(arb), "data_hex": bytes(data).hex()}
            ),
            live_only=False,
        )
        ctx.register_bus_lifecycle_listener(
            lambda ev: _log({"event": "leaked_lifecycle", "lifecycle_event": str(ev)})
        )
        raise RuntimeError("boom after registering ui hooks")


def create_plugin() -> BrokenUiHooksPlugin:
    return BrokenUiHooksPlugin()
'''


def _skip_case(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _get_section(mcp: McpHttpClient, section: str) -> dict[str, Any]:
    payload = _parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": section}))
    raw = payload.get(section)
    return raw if isinstance(raw, dict) else {}


def _read_audit(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        if not raw_line.endswith("\n"):
            continue
        if line := raw_line.strip():
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                events.append(parsed)
    return events


def _write_ui_hooks_plugin_dir(parent_dir: Path) -> Path:
    plugin_dir = parent_dir / _UI_HOOKS_PLUGIN_ID
    pkg_dir = plugin_dir / "e2e_ui_hooks_pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{_UI_HOOKS_PLUGIN_ID}"\n'
        'name = "E2E UI Hooks v1.3 Plugin"\n'
        'version = "1.0.0"\n'
        'api_version = "1.3"\n'
        'entrypoint = "e2e_ui_hooks_pkg:create_plugin"\n'
        'capabilities = ["demo_source", "menu"]\n'
        "default_enabled = true\n"
        'description = "Synthetic Plugin API v1.3 probe for scoped UI bus and audio hooks."\n',
        encoding="utf-8",
        newline="\n",
    )
    (pkg_dir / "__init__.py").write_text(
        _UI_HOOKS_PLUGIN_SOURCE,
        encoding="utf-8",
        newline="\n",
    )
    return plugin_dir


def _build_broken_ui_hooks_zip(dest_zip: Path) -> Path:
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    manifest_toml = (
        "[plugin]\n"
        f'id = "{_BROKEN_HOOKS_PLUGIN_ID}"\n'
        'name = "E2E Broken UI Hooks Plugin"\n'
        'version = "1.0.0"\n'
        'api_version = "1.3"\n'
        'entrypoint = "e2e_broken_ui_hooks:create_plugin"\n'
        "capabilities = []\n"
        "default_enabled = true\n"
        'description = "Fails in register_ui after attaching scoped bus hooks to test rollback."\n'
    )
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel, text in (
            ("plugin.toml", manifest_toml),
            ("e2e_broken_ui_hooks/__init__.py", _BROKEN_UI_HOOKS_PLUGIN_SOURCE),
        ):
            info = zipfile.ZipInfo(filename=rel, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, text.encode("utf-8"))
    return dest_zip


def _write_pcan_trc_v1_1(
    dest: Path,
    frames: Sequence[tuple[float, int, bytes]],
    *,
    start_epoch: float = 1_767_225_600.0,
) -> Path:
    local = dt.datetime.fromtimestamp(start_epoch, tz=dt.UTC).astimezone()
    local_naive = local.replace(tzinfo=None)
    ole_epoch = dt.datetime(1899, 12, 30, tzinfo=dt.UTC).replace(tzinfo=None)
    ole_days = (local_naive - ole_epoch).total_seconds() / 86400.0
    lines = [
        ";$FILEVERSION=1.1",
        f";$STARTTIME={ole_days:.12f}",
        f"; Start time: {local_naive.isoformat(timespec='microseconds')} (local time)",
        f"; Unix start seconds: {start_epoch:.9f}",
        "; Number) Offset(ms) Type ID DLC Data",
    ]
    for index, (elapsed_s, can_id, data) in enumerate(frames, start=1):
        hex_data = data.hex(" ").upper()
        lines.append(f"{index:8d}) {elapsed_s * 1000.0:.6f} Rx {can_id:04X} {len(data)} {hex_data}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return dest


def _virtual_can_settings(addr: str, *, listen_only: bool) -> dict[str, Any]:
    return {
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": listen_only,
        }
    }


def _open_plugins_dialog(client: BridgeClient) -> None:
    client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.plugins")
    client.wait_for({"ui_id": "dialog.plugins.tabs"})
    client.wait_for({"ui_id": "dialog.plugins.table"})


def _wait_plugins_status(
    client: BridgeClient,
    predicate: Callable[[str], bool],
    *,
    description: str,
    timeout: float = 15.0,
) -> str:
    last_text = ""

    def _check() -> bool:
        nonlocal last_text
        info = client.get_widget_info({"ui_id": "dialog.plugins.status"})
        last_text = str(info.get("text") or "")
        return predicate(last_text)

    try:
        _wait_until(_check, timeout=timeout, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last dialog.plugins.status={last_text!r}") from exc
    return last_text


def _wait_enabled(
    client: BridgeClient,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last_info: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last_info
        last_info = client.get_widget_info(locator)
        return bool(last_info.get("visible")) and bool(last_info.get("enabled"))

    try:
        _wait_until(_check, timeout=timeout, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_info={last_info!r}") from exc
    return last_info


def _find_plugin_record(host_info: dict[str, Any], plugin_id: str) -> dict[str, Any] | None:
    plugins = host_info.get("plugins", [])
    if not isinstance(plugins, list):
        return None
    for rec in plugins:
        if isinstance(rec, dict) and rec.get("plugin_id") == plugin_id:
            return rec
    return None


def _wait_plugin_state(
    client: BridgeClient,
    plugin_id: str,
    *,
    state: str,
    version: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    last_rec: dict[str, Any] | None = None

    def _check() -> bool:
        nonlocal last_rec
        last_rec = _find_plugin_record(client.get_plugin_host_info(), plugin_id)
        return bool(
            last_rec is not None
            and last_rec.get("state") == state
            and (version is None or last_rec.get("version") == version)
        )

    try:
        _wait_until(_check, timeout=timeout, description=f"{plugin_id} state={state}")
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_rec={last_rec!r}") from exc
    assert last_rec is not None
    return last_rec


def _connect_virtual_can(client: BridgeClient, mcp: McpHttpClient) -> None:
    client.click({"ui_id": "shell.btn.connect"})
    _wait_until(
        lambda: (
            _get_section(mcp, "connection").get("mode") == "live"
            and _get_section(mcp, "connection").get("source_state") == "connected"
        ),
        timeout=12.0,
        description="live VirtualECU CAN connected",
    )


def _disconnect_virtual_can(client: BridgeClient, mcp: McpHttpClient) -> None:
    _parse_mcp_payload(mcp.call_tool("control_can_connection", {"action": "disconnect"}))

    def _is_fully_disconnected() -> bool:
        if _get_section(mcp, "connection").get("source_state") == "connected":
            return False
        state = client.get_state()
        return bool(state["retiring_live_workers"] == 0 and state["live_bus_active"] is False)

    _wait_until(
        _is_fully_disconnected,
        timeout=10.0,
        description="VirtualECU CAN disconnected and live worker retired",
    )


def _wait_raw_can_frame(
    mcp: McpHttpClient,
    arb_id: int,
    expected_data_hex: str,
    *,
    timeout: float = 10.0,
) -> None:
    target_hex = expected_data_hex.replace(" ", "").upper()

    def _check() -> bool:
        payload = _parse_mcp_payload(
            mcp.call_tool(
                "monitor_can_bus",
                {
                    "mode": "frames",
                    "can_ids": [arb_id],
                    "direction": "rx",
                    "max_frames": 10,
                },
            )
        )
        frames = payload.get("frames", [])
        return isinstance(frames, list) and any(
            isinstance(frame, dict)
            and str(frame.get("data_hex") or "").replace(" ", "").upper() == target_hex
            for frame in frames
        )

    _wait_until(
        _check,
        timeout=timeout,
        description=f"raw CAN frame 0x{arb_id:X} {target_hex} observed via monitor_can_bus",
    )


def _wait_pump_drained(client: BridgeClient) -> None:
    def _inbox_empty() -> bool:
        client.process_events(rounds=3, delay_ms=30)
        snap = client.call("perf_probe_snapshot", {})
        ctrl_state = snap.get("controller", {})
        inbox = ctrl_state.get("inbox", {}) if isinstance(ctrl_state, dict) else {}
        return bool(
            isinstance(inbox, dict)
            and inbox.get("busy") is False
            and inbox.get("pending_frames") == 0
            and inbox.get("pending_reliable") == 0
        )

    _wait_until(
        _inbox_empty,
        timeout=10.0,
        description="controller inbox drained on GUI pump thread",
    )
    client.process_events(rounds=5)


def test_ui_plugin_context_can_rx_live_only_audio_cue_and_lifecycle(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_ui_hooks_live"
    _write_ui_hooks_plugin_dir(case_dir / "config" / "plugins")
    audit_path = tmp_path / "ui_hooks_audit.jsonl"
    trc_path = _write_pcan_trc_v1_1(
        tmp_path / "ui_hooks_replay.trc",
        [
            (0.05 * idx, _HOOK_CAN_ID if idx % 2 == 0 else 0x200, bytes.fromhex("AABBCCDD01020304"))
            for idx in range(1, 25)
        ],
    )

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            case_dir=case_dir,
            demo=True,
            extra_args=("--demo-source", "e2e.ui_hooks_demo"),
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_UI_HOOKS_AUDIT_PATH": str(audit_path),
                "NULZ_E2E_UI_HOOKS_ENABLE_CAPTURE": "1",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            rec = _wait_plugin_state(client, _UI_HOOKS_PLUGIN_ID, state="loaded", version="1.0.0")
            assert rec["api_version"] == "1.3"
            assert rec["ui_loaded"] is True

            # 1. Demo source emits 0x6F8 frames: live_only=False sees them on GUI thread,
            #    while default live_only=True ignores synthetic Demo frames.
            _wait_until(
                lambda: (
                    sum(
                        1
                        for ev in _read_audit(audit_path)
                        if ev.get("event") == "can_rx_all" and ev.get("source_mode") == "demo"
                    )
                    >= 2
                ),
                timeout=12.0,
                description="Demo 0x6F8 frames delivered to live_only=False listener",
            )
            events_demo = _read_audit(audit_path)
            reg_ui_events = [e for e in events_demo if e.get("event") == "register_ui"]
            assert len(reg_ui_events) == 1
            assert reg_ui_events[0]["has_controller"] is True
            assert reg_ui_events[0]["bool_arb_id_rejected"] is True
            assert reg_ui_events[0]["on_gui_thread"] is True

            demo_all = [
                e
                for e in events_demo
                if e.get("event") == "can_rx_all" and e.get("source_mode") == "demo"
            ]
            assert all(e["on_gui_thread"] is True for e in demo_all)
            assert all(e["arb_id"] == _HOOK_CAN_ID for e in demo_all)
            assert not [e for e in events_demo if e.get("event") == "can_rx_live_only"]

            # 2. UiPluginContext.play_audio_cue delivers cues on GUI thread and drops empty strings.
            client.trigger_action(ui_id="menu.e2e_hooks.cue_start")
            client.trigger_action(ui_id="menu.e2e_hooks.cue_stop")
            _wait_until(
                lambda: (
                    [
                        e["cue"] for e in _read_audit(audit_path) if e.get("event") == "audio_play"
                    ].count("stream_start")
                    >= 2
                    and any(
                        e.get("event") == "audio_play" and e.get("cue") == "stream_stop"
                        for e in _read_audit(audit_path)
                    )
                ),
                timeout=8.0,
                description="play_audio_cue invocations recorded via spy",
            )
            audio_events = [e for e in _read_audit(audit_path) if e.get("event") == "audio_play"]
            assert all(
                e["on_gui_thread"] is True and e["window_closed"] is False for e in audio_events
            )
            assert all(e["cue"] != "" for e in audio_events)

            # 3. Replay .trc feeds TelemetryModel directly without invoking _dispatch_pump_can_rx,
            #    so neither live_only=True nor live_only=False UI CAN RX listeners fire on replay.
            trc_payload = "AABBCCDD01020304"
            client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=trc_path, accept=True)
            client.wait_for_no_modal()

            _wait_until(
                lambda: (
                    _get_section(mcp, "replay").get("active") is True
                    and _get_section(mcp, "replay").get("kind") == "TRC"
                    and float(_get_section(mcp, "replay").get("position_s") or 0.0) >= 0.05
                ),
                timeout=12.0,
                description="TRC replay active and started advancing",
            )
            client.process_events(rounds=5)
            all_count_at_replay_start = sum(
                1 for e in _read_audit(audit_path) if e.get("event") == "can_rx_all"
            )
            _wait_until(
                lambda: float(_get_section(mcp, "replay").get("position_s") or 0.0) >= 0.35,
                timeout=12.0,
                description="TRC replay advanced past 0.35s",
            )
            client.process_events(rounds=5)
            events_after_replay = _read_audit(audit_path)
            assert not [e for e in events_after_replay if e.get("event") == "can_rx_live_only"]
            assert (
                sum(1 for e in events_after_replay if e.get("event") == "can_rx_all")
                == all_count_at_replay_start
            )
            assert not [
                e
                for e in events_after_replay
                if e.get("event") in {"can_rx_live_only", "can_rx_all"}
                and e.get("data_hex") == trc_payload
            ]

            # Exit replay and toggle Demo off so shell.btn.connect connects to live VirtualECU.
            client.click({"ui_id": "shell.btn.replay"})
            _wait_until(
                lambda: _get_section(mcp, "replay").get("active") is False,
                timeout=10.0,
                description="TRC replay closed",
            )
            if _get_section(mcp, "connection").get("mode") == "demo":
                client.trigger_action(ui_id="menu.conn.demo")
                _wait_until(
                    lambda: _get_section(mcp, "connection").get("mode") != "demo",
                    timeout=10.0,
                    description="Demo source toggled off before live connect",
                )

            # 4. Live VirtualECU CAN: both live_only=True and live_only=False receive distinct
            #    injected 0x6F8 frames 1:1 on the GUI thread without colliding with the background
            #    capture-thread listener, while unmatched 0x200 broadcast traffic is filtered out.
            _connect_virtual_can(client, mcp)
            live_payloads = ["1122334455667788", "2233445566778899"]
            for payload_hex in live_payloads:
                ctrl.inject_frame(_HOOK_CAN_ID, bytes.fromhex(payload_hex))

            _wait_until(
                lambda: (
                    [
                        e.get("data_hex")
                        for e in _read_audit(audit_path)
                        if e.get("event") == "can_rx_live_only"
                    ]
                    == live_payloads
                    and [
                        e.get("data_hex")
                        for e in _read_audit(audit_path)
                        if e.get("event") == "can_rx_all" and e.get("source_mode") == "live"
                    ]
                    == live_payloads
                    and [
                        e.get("data_hex")
                        for e in _read_audit(audit_path)
                        if e.get("event") == "can_rx_capture"
                    ]
                    == live_payloads
                ),
                timeout=12.0,
                description="both live 0x6F8 frames delivered 1:1 to GUI and capture listeners",
            )
            client.process_events(rounds=5)
            events_live = _read_audit(audit_path)
            gui_tid = int(reg_ui_events[0]["gui_tid"])
            live_only_hits = [e for e in events_live if e.get("event") == "can_rx_live_only"]
            live_all_hits = [
                e
                for e in events_live
                if e.get("event") == "can_rx_all" and e.get("source_mode") == "live"
            ]
            capture_hits = [e for e in events_live if e.get("event") == "can_rx_capture"]
            assert [e["data_hex"] for e in live_only_hits] == live_payloads
            assert [e["data_hex"] for e in live_all_hits] == live_payloads
            assert [e["data_hex"] for e in capture_hits] == live_payloads
            assert all(
                e["arb_id"] == _HOOK_CAN_ID
                and e["source_mode"] == "live"
                and e["on_gui_thread"] is True
                and e["window_closed"] is False
                for e in live_only_hits + live_all_hits
            )
            assert all(
                e["arb_id"] == _HOOK_CAN_ID and int(e["tid"]) != gui_tid for e in capture_hits
            )

            # 5. Background transport disconnect + EcuToolsDialog worker ecu_reset both marshal
            #    bus_lifecycle callbacks onto the Qt GUI thread.
            ctrl.drop_data_clients()
            _wait_until(
                lambda: any(
                    e.get("event") == "bus_lifecycle" and e.get("lifecycle_event") == "disconnected"
                    for e in _read_audit(audit_path)
                ),
                timeout=12.0,
                description="disconnected bus_lifecycle event marshaled onto GUI thread",
            )
            _disconnect_virtual_can(client, mcp)

            client.trigger_action(ui_id="menu.tools.ecu_tools", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)
            client.select_combo({"ui_id": "dialog.ecu_tools.session"}, text="E2E Virtual ECU (UDS)")
            client.click_tab({"ui_id": "dialog.ecu_tools.tabs"}, text="Reset")
            _wait_enabled(
                client,
                {"ui_id": "dialog.ecu_tools.reset_btn"},
                description="ECU Tools reset button enabled",
            )
            client.click({"ui_id": "dialog.ecu_tools.reset_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)
            _wait_until(
                lambda: any(
                    e.get("event") == "bus_lifecycle" and e.get("lifecycle_event") == "ecu_reset"
                    for e in _read_audit(audit_path)
                ),
                timeout=12.0,
                description="ecu_reset bus_lifecycle event marshaled onto GUI thread",
            )
            client.dialog_action("reject", locator={"ui_id": "dialog.ecu_tools"})
            client.wait_for_dialog_closed(ui_id="dialog.ecu_tools")

            lc_events = [e for e in _read_audit(audit_path) if e.get("event") == "bus_lifecycle"]
            assert all(
                e["on_gui_thread"] is True and e["window_closed"] is False for e in lc_events
            )
            app_log = session.expected_log_file.read_text(
                encoding="utf-8", errors="replace"
            ).lower()
            assert "traceback" not in app_log
        finally:
            _dismiss_active_modal_if_any(session)


def test_ui_plugin_context_unload_reload_rollback_and_shutdown_detachment(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_ui_hooks_lifecycle"
    _write_ui_hooks_plugin_dir(case_dir / "config" / "plugins")
    audit_path = tmp_path / "ui_hooks_lifecycle_audit.jsonl"
    broken_audit_path = tmp_path / "broken_ui_hooks_audit.jsonl"
    broken_zip = _build_broken_ui_hooks_zip(tmp_path / "e2e-broken-ui-hooks-1.0.0.zip")

    with VirtualEcuProcess(broadcast_hz=20.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            case_dir=case_dir,
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_UI_HOOKS_AUDIT_PATH": str(audit_path),
                "NULZ_E2E_BROKEN_HOOKS_AUDIT_PATH": str(broken_audit_path),
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=True),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            # 1. Baseline generation=1 receives live CAN RX and disconnect lifecycle.
            _connect_virtual_can(client, mcp)
            ctrl.inject_frame(_HOOK_CAN_ID, bytes.fromhex("A100000000000001"))
            _wait_until(
                lambda: any(
                    e.get("event") == "can_rx_live_only"
                    and e.get("gen") == 1
                    and e.get("data_hex") == "A100000000000001"
                    for e in _read_audit(audit_path)
                ),
                timeout=10.0,
                description="gen=1 live CAN RX received",
            )
            _disconnect_virtual_can(client, mcp)
            _wait_until(
                lambda: any(
                    e.get("event") == "bus_lifecycle"
                    and e.get("gen") == 1
                    and e.get("lifecycle_event") == "disconnected"
                    for e in _read_audit(audit_path)
                ),
                timeout=10.0,
                description="gen=1 disconnect lifecycle received",
            )

            # 2. Disable plugin via PluginManagerDialog -> scoped hooks must detach completely.
            _open_plugins_dialog(client)
            client.select_list_item(
                {"ui_id": "dialog.plugins.table"},
                text=_UI_HOOKS_PLUGIN_ID,
                column=1,
            )
            _wait_enabled(
                client,
                {"ui_id": "dialog.plugins.toggle_btn"},
                description="toggle button enabled for disable",
            )
            client.click({"ui_id": "dialog.plugins.toggle_btn"})
            _wait_plugins_status(
                client,
                lambda text: f"Disabled plugin '{_UI_HOOKS_PLUGIN_ID}'" in text,
                description="ui hooks plugin disabled",
            )
            rec_disabled = _wait_plugin_state(client, _UI_HOOKS_PLUGIN_ID, state="disabled")
            assert rec_disabled["ui_loaded"] is False
            client.dialog_action("reject")
            client.wait_for_no_modal()

            before_disabled_traffic = _read_audit(audit_path)
            assert any(
                e.get("event") == "cleanup" and e.get("gen") == 1 for e in before_disabled_traffic
            )
            rx_count_before = sum(
                1 for e in before_disabled_traffic if e.get("event") == "can_rx_live_only"
            )
            lc_count_before = sum(
                1 for e in before_disabled_traffic if e.get("event") == "bus_lifecycle"
            )

            _connect_virtual_can(client, mcp)
            disabled_payload = "A200000000000002"
            ctrl.inject_frame(_HOOK_CAN_ID, bytes.fromhex(disabled_payload))
            _wait_raw_can_frame(mcp, _HOOK_CAN_ID, disabled_payload)
            _wait_pump_drained(client)
            _disconnect_virtual_can(client, mcp)
            client.process_events(rounds=5)

            after_disabled_traffic = _read_audit(audit_path)
            assert (
                sum(1 for e in after_disabled_traffic if e.get("event") == "can_rx_live_only")
                == rx_count_before
            )
            assert (
                sum(1 for e in after_disabled_traffic if e.get("event") == "bus_lifecycle")
                == lc_count_before
            )

            # 3. Re-enable plugin -> generation=2 attaches cleanly with zero duplicate gen=1 calls.
            _open_plugins_dialog(client)
            client.select_list_item(
                {"ui_id": "dialog.plugins.table"},
                text=_UI_HOOKS_PLUGIN_ID,
                column=1,
            )
            _wait_enabled(
                client,
                {"ui_id": "dialog.plugins.toggle_btn"},
                description="toggle button enabled for re-enable",
            )
            client.click({"ui_id": "dialog.plugins.toggle_btn"})
            _wait_plugins_status(
                client,
                lambda text: f"Enabled plugin '{_UI_HOOKS_PLUGIN_ID}'" in text,
                description="ui hooks plugin re-enabled",
            )
            rec_reloaded = _wait_plugin_state(client, _UI_HOOKS_PLUGIN_ID, state="loaded")
            assert rec_reloaded["ui_loaded"] is True

            # 4. Install a broken v1.3 plugin that raises in register_ui after attaching hooks ->
            #    transactional rollback must detach both hooks and remove plugin from host & disk.
            client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QFileDialog")
            client.dialog_action("set_file", file_path=broken_zip, accept=True)
            client.wait_for_modal(class_name="QMessageBox", timeout=15.0)
            client.dialog_action("accept")
            client.wait_for_modal(ui_id="dialog.plugins")
            client.dialog_action("reject")
            client.wait_for_no_modal()

            assert (
                _find_plugin_record(client.get_plugin_host_info(), _BROKEN_HOOKS_PLUGIN_ID) is None
            )
            assert not (session.config_dir / "plugins" / _BROKEN_HOOKS_PLUGIN_ID).exists()

            _connect_virtual_can(client, mcp)
            reload_payload = "B200000000000002"
            ctrl.inject_frame(_HOOK_CAN_ID, bytes.fromhex(reload_payload))
            _wait_until(
                lambda: any(
                    e.get("event") == "can_rx_live_only" and e.get("data_hex") == reload_payload
                    for e in _read_audit(audit_path)
                ),
                timeout=10.0,
                description="gen=2 live CAN RX received after reload",
            )
            client.process_events(rounds=5)
            lc_before_disc = sum(
                1 for e in _read_audit(audit_path) if e.get("event") == "bus_lifecycle"
            )
            _disconnect_virtual_can(client, mcp)
            _wait_until(
                lambda: (
                    sum(1 for e in _read_audit(audit_path) if e.get("event") == "bus_lifecycle")
                    >= lc_before_disc + 1
                ),
                timeout=10.0,
                description="gen=2 disconnect lifecycle received after reload",
            )
            client.process_events(rounds=5)

            events_after_reload = _read_audit(audit_path)
            reload_hits = [
                e
                for e in events_after_reload
                if e.get("event") == "can_rx_live_only" and e.get("data_hex") == reload_payload
            ]
            assert len(reload_hits) == 1
            assert reload_hits[0]["gen"] == 2
            new_lcs = [e for e in events_after_reload if e.get("event") == "bus_lifecycle"][
                lc_before_disc:
            ]
            assert len(new_lcs) == 1
            assert new_lcs[0]["gen"] == 2

            broken_events = _read_audit(broken_audit_path)
            assert any(e.get("event") == "register_ui_entered" for e in broken_events)
            assert not [e for e in broken_events if e.get("event") != "register_ui_entered"]

            # 5. Graceful shutdown while live CAN is active must detach UI bus hooks BEFORE
            #    controller teardown emits disconnected.
            _connect_virtual_can(client, mcp)
            ctrl.inject_frame(_HOOK_CAN_ID, bytes.fromhex("C300000000000003"))
            _wait_until(
                lambda: any(
                    e.get("event") == "can_rx_live_only" and e.get("data_hex") == "C300000000000003"
                    for e in _read_audit(audit_path)
                ),
                timeout=10.0,
                description="pre-shutdown live CAN RX received",
            )
            exit_code = session.stop(graceful=True)
            assert exit_code == 0

            final_events = _read_audit(audit_path)
            shutdown_indices = [
                idx
                for idx, ev in enumerate(final_events)
                if ev.get("event") == "shutdown" and ev.get("gen") == 2
            ]
            assert len(shutdown_indices) == 1, final_events
            after_shutdown = final_events[shutdown_indices[0] + 1 :]
            assert not [
                ev
                for ev in after_shutdown
                if ev.get("event") in {"can_rx_live_only", "can_rx_all", "bus_lifecycle"}
            ], f"Leaked bus callback after shutdown: {after_shutdown!r}"
            assert all(
                ev.get("window_closed") is False
                for ev in final_events
                if ev.get("event")
                in {"can_rx_live_only", "can_rx_all", "bus_lifecycle", "audio_play"}
            )
            app_log = session.expected_log_file.read_text(
                encoding="utf-8", errors="replace"
            ).lower()
            assert "traceback" not in app_log
        finally:
            _dismiss_active_modal_if_any(session)


def test_plugin_api_v13_hooks_plugin_passes_toolkit_free_contract(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        _skip_case("Direct verify_plugin_contract probe requires source checkout")

    hooks_dir = _write_ui_hooks_plugin_dir(tmp_path / "contract_probe")
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    prefixes = [str(studio_dir), str(REPO_ROOT)]
    if sdk_src.is_dir():
        prefixes.insert(0, str(sdk_src))
    env["PYTHONPATH"] = os.pathsep.join([*prefixes, *parts])
    script = f"""
import json, sys
from pathlib import Path
import nulz_studio_sdk
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    SDK_VERSION,
    parse_api_version,
    verify_plugin_contract,
)

assert nulz_studio_sdk.__version__ == SDK_VERSION
assert PLUGIN_API_VERSION == ".".join(SDK_VERSION.split(".", 2)[:2])
assert parse_api_version(PLUGIN_API_VERSION) >= (1, 3)

report = verify_plugin_contract(Path({str(hooks_dir)!r}))
assert report.passed, report.issues
assert report.errors == ()
assert report.warnings == ()
print(json.dumps({{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip())
    assert data["ok"] is True
    assert data["pyside6_imported"] is False
