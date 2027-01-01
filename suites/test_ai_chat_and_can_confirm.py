"""Live out-of-process E2E tests for AI Chat Dock, mock CLI families, and AgentCanTxCard."""

from __future__ import annotations

import base64
import io
import json
import time
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from PIL import Image

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    CAN_TX_DANGEROUS_TRIGGER,
    create_mock_cli_wrapper,
    format_mcp_directive,
)
from lab.virtual_ecu.client import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_ID = "nulz.e2e.ecu_pack"
_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"

_ENGINE_REPLY_MARKERS: dict[str, str] = {
    "claude": "MOCK_CLAUDE_OK",
    "codex": "MOCK_CODEX_OK",
    "antigravity": "MOCK_ACP_OK",
}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if not raw.endswith("\n"):
        raw = raw.rsplit("\n", 1)[0] if "\n" in raw else ""
    if not raw:
        return []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    records: list[dict[str, Any]] = []
    last_index = len(lines) - 1
    for idx, line in enumerate(lines):
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            if idx == last_index:
                continue
            raise
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _parse_mcp_call_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _parse_logged_mcp_result(call_entry: dict[str, Any]) -> dict[str, Any]:
    assert call_entry.get("ok") is True, f"Mock CLI MCP call failed: {call_entry!r}"
    response = call_entry.get("response")
    assert isinstance(response, dict), f"Missing MCP response payload: {call_entry!r}"
    result = response.get("result")
    assert isinstance(result, dict), f"Missing JSON-RPC result: {response!r}"
    return _parse_mcp_call_payload(result)


def _open_agent_chat_dock(session: StudioSession) -> None:
    client = session.client
    state = client.wait_for_state(
        lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
        timeout=15.0,
        description="agent plugin and MCP server ready",
    )
    dock_states = state.get("dock_states")
    visible = bool(
        isinstance(dock_states, dict)
        and isinstance(dock_states.get("agent_chat"), dict)
        and dock_states["agent_chat"].get("visible")
    )
    if not visible:
        toggle_query = client.query({"ui_id": "agent.btn.toggle"}, limit=1)
        if int(toggle_query.get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: bool(
                isinstance(s.get("dock_states"), dict)
                and isinstance(s["dock_states"].get("agent_chat"), dict)
                and s["dock_states"]["agent_chat"].get("visible")
            ),
            timeout=10.0,
            description="agent_chat dock visible",
        )
    client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
    client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _send_chat_prompt(session: StudioSession, prompt: str) -> None:
    client = session.client
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, prompt)
    client.click({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _read_mcp_turn_records(path: Path) -> list[dict[str, Any]]:
    """Return mock CLI trace entries belonging to MCP-attached chat turns.

    Excludes background auto-title calls that launch the CLI without an MCP config.
    """
    return [
        record
        for record in _read_jsonl(path)
        if isinstance(record.get("mcp_url"), str) and record["mcp_url"].strip()
    ]


def _wait_for_turn_complete(
    session: StudioSession,
    cli_log_path: Path,
    *,
    expected_turns: int,
    forbid_can_card: bool = False,
    timeout: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        if forbid_can_card:
            card_count = int(
                session.client.query({"ui_id": "agent.card.can_confirm"}).get("count", 0)
            )
            if card_count > 0:
                raise AssertionError("Unexpected AgentCanTxCard appeared during auto-approved turn")
        records = _read_mcp_turn_records(cli_log_path)
        if len(records) >= expected_turns and _is_chat_idle(session):
            return records[expected_turns - 1]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for agent turn {expected_turns}; "
                f"logged={len(records)}, idle={_is_chat_idle(session)}"
            )
        time.sleep(0.05)


def _wait_for_feed_marker(
    session: StudioSession,
    marker: str,
    *,
    timeout: float = 10.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    last_texts: list[str] = []
    while True:
        res = session.client.query(
            {
                "object_name": "AgentMarkdownView",
                "within": {"ui_id": "dock.agent_chat.feed_scroll"},
            }
        )
        matches = res.get("matches", [])
        last_texts = [str(m.get("text") or "") for m in matches if isinstance(m, dict)]
        if any(marker in text for text in last_texts):
            return last_texts
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {marker!r} in AgentChatDock feed; "
                f"bubbles={last_texts!r}"
            )
        time.sleep(0.05)


def _wait_for_tx_log_count(
    ecu: VirtualEcuProcess,
    *,
    expected_count: int,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    with ecu.control_client() as ctrl:
        while True:
            snapshot = ctrl.get_stats()
            tx_log = snapshot.get("tx_log", [])
            if isinstance(tx_log, list) and len(tx_log) >= expected_count:
                return [item for item in tx_log if isinstance(item, dict)]
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {timeout:.2f}s waiting for {expected_count} TX frame(s); "
                    f"got {tx_log!r}"
                )
            time.sleep(0.05)


def _build_can_tx_prompt(can_id: str, data_hex: str, rationale: str) -> str:
    directive = format_mcp_directive(
        "send_can_frames",
        {
            "frames": [{"can_id": can_id, "data_hex": data_hex}],
            "rationale": rationale,
        },
    )
    return f"Transmit requested CAN frame: {directive}"


@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
def test_ai_chat_round_trip_across_all_three_cli_families(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    engine: str,
) -> None:
    cli_log_path = tmp_path / f"mock_cli_{engine}.jsonl"
    mock_cli_wrapper = create_mock_cli_wrapper(tmp_path, name=f"mock-cli-{engine}")
    session = studio_launcher(
        demo=True,
        settings_overrides={
            "agent": {
                "engine": engine,
                "cli_paths": {engine: str(mock_cli_wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": False,
            }
        },
        extra_env={_CLI_LOG_ENV: str(cli_log_path)},
    )

    _open_agent_chat_dock(session)
    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    _send_chat_prompt(session, f"Inspect connection state: {directive}")

    turn_record = _wait_for_turn_complete(session, cli_log_path, expected_turns=1)
    expected_marker = _ENGINE_REPLY_MARKERS[engine]
    assert expected_marker in str(turn_record.get("reply") or "")
    _wait_for_feed_marker(session, expected_marker)

    mcp_calls = turn_record.get("mcp_calls")
    assert isinstance(mcp_calls, list) and len(mcp_calls) == 1
    assert mcp_calls[0]["tool"] == "get_dashboard_state"
    payload = _parse_logged_mcp_result(mcp_calls[0])
    assert payload.get("section") == "connection"
    conn = payload.get("connection")
    assert isinstance(conn, dict)
    assert conn.get("mode") == "demo"
    assert isinstance(conn.get("loaded_plugins"), list)


def test_agent_can_tx_card_deny_approve_once_and_approve_session(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    cli_log_path = tmp_path / "mock_cli_can_tx.jsonl"
    mock_cli_wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude")

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_PLUGIN_ID,),
            extra_env={
                _ECU_ADDR_ENV: ecu.address,
                _CLI_LOG_ENV: str(cli_log_path),
            },
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500_000,
                    "listen_only": False,
                },
                "agent": {
                    "engine": "claude",
                    "cli_paths": {"claude": str(mock_cli_wrapper)},
                    "mcp_auto_start": True,
                    "mcp_port": 0,
                    "cli_tool_policy": "allow_all",
                    "desktop_notifications": False,
                },
            },
        )
        client = session.client

        client.wait_for({"ui_id": "shell.btn.connect"})
        client.click({"ui_id": "shell.btn.connect"})

        mcp = session.mcp_http()
        mcp.initialize()
        deadline = time.monotonic() + 15.0
        while True:
            conn_payload = _parse_mcp_call_payload(
                mcp.call_tool("get_dashboard_state", {"section": "connection"})
            )
            conn = conn_payload.get("connection")
            if (
                isinstance(conn, dict)
                and conn.get("mode") == "live"
                and conn.get("control_active") is True
                and not conn.get("demo_source_id")
            ):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for live active/ACK VirtualECU connection; "
                    f"last={conn_payload!r}"
                )
            time.sleep(0.05)

        _open_agent_chat_dock(session)
        with ecu.control_client() as ctrl:
            ctrl.clear_tx_log()

        # Step 1: Deny
        _send_chat_prompt(
            session,
            _build_can_tx_prompt("0x321", "0102030405060708", "E2E deny test"),
        )
        client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
        client.wait_for({"ui_id": "agent.card.can_confirm.deny_btn"})
        client.click({"ui_id": "agent.card.can_confirm.deny_btn"})
        client.wait_gone({"ui_id": "agent.card.can_confirm"})
        deny_turn = _wait_for_turn_complete(session, cli_log_path, expected_turns=1)
        deny_res = _parse_logged_mcp_result(deny_turn["mcp_calls"][0])
        assert deny_res.get("approved") is False
        assert deny_res.get("transmitted") is False
        with ecu.control_client() as ctrl:
            assert ctrl.get_stats()["tx_log"] == []

        # Step 2: Approve Once
        _send_chat_prompt(
            session,
            _build_can_tx_prompt("0x321", "AABBCCDDEEFF0011", "E2E approve once test"),
        )
        client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
        client.click({"ui_id": "agent.card.can_confirm.approve_once_btn"})
        client.wait_gone({"ui_id": "agent.card.can_confirm"})
        once_turn = _wait_for_turn_complete(session, cli_log_path, expected_turns=2)
        once_res = _parse_logged_mcp_result(once_turn["mcp_calls"][0])
        assert once_res.get("approved") is True
        assert once_res.get("transmitted") is True
        tx_log = _wait_for_tx_log_count(ecu, expected_count=1)
        assert len(tx_log) == 1
        assert int(tx_log[0]["can_id"]) == 0x321
        assert str(tx_log[0]["data_hex"]).lower() == "aabbccddeeff0011"

        # Step 3: Approve Session (proves Approve Once did not grant session access).
        # Byte 0 avoids 0x11 (ECUReset), which intentionally disables session auto-approval.
        _send_chat_prompt(
            session,
            _build_can_tx_prompt("0x321", "2233445566778899", "E2E approve session test"),
        )
        client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
        session_btn_info = client.get_widget_info(
            {"ui_id": "agent.card.can_confirm.approve_session_btn"}
        )
        assert session_btn_info.get("enabled") is True
        client.click({"ui_id": "agent.card.can_confirm.approve_session_btn"})
        client.wait_gone({"ui_id": "agent.card.can_confirm"})
        sess_turn = _wait_for_turn_complete(session, cli_log_path, expected_turns=3)
        sess_res = _parse_logged_mcp_result(sess_turn["mcp_calls"][0])
        assert sess_res.get("approved") is True
        assert sess_res.get("transmitted") is True
        tx_log = _wait_for_tx_log_count(ecu, expected_count=2)
        assert len(tx_log) == 2
        assert int(tx_log[1]["can_id"]) == 0x321
        assert str(tx_log[1]["data_hex"]).lower() == "2233445566778899"

        # Step 4: Session grant auto-approves without displaying AgentCanTxCard
        _send_chat_prompt(
            session,
            _build_can_tx_prompt("0x321", "9988776655443322", "E2E session auto-approve test"),
        )
        auto_turn = _wait_for_turn_complete(
            session,
            cli_log_path,
            expected_turns=4,
            forbid_can_card=True,
        )
        auto_res = _parse_logged_mcp_result(auto_turn["mcp_calls"][0])
        assert auto_res.get("approved") is True
        assert auto_res.get("transmitted") is True
        assert auto_res.get("used_session_grant") is True
        tx_log = _wait_for_tx_log_count(ecu, expected_count=3)
        assert len(tx_log) == 3
        assert int(tx_log[2]["can_id"]) == 0x321
        assert str(tx_log[2]["data_hex"]).lower() == "9988776655443322"


def _screenshot_mean_luma(session: StudioSession, locator: dict[str, Any]) -> float:
    shot = session.client.screenshot(locator=locator)
    encoded = shot.get("png_b64") or shot.get("data_b64")
    assert isinstance(encoded, str) and encoded, f"Expected PNG payload, got: {shot!r}"
    img = Image.open(io.BytesIO(base64.b64decode(encoded))).convert("RGB")
    arr = np.asarray(img, dtype=np.float32)
    return float((0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).mean())


def _extract_append_system_prompt(argv: list[Any]) -> str:
    str_argv = [str(a) for a in argv]
    for idx, arg in enumerate(str_argv[:-1]):
        if arg == "--append-system-prompt":
            return str_argv[idx + 1]
    raise AssertionError(f"--append-system-prompt not found in CLI argv: {str_argv!r}")


def test_can_tx_confirm_card_layout_theme_warning_and_system_prompt(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify CanTxConfirmCard button separation, semantic flags, theme banner, and prompt."""
    cli_log_path = tmp_path / "mock_cli_can_tx_layout.jsonl"
    mock_cli_wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude-layout")

    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_PLUGIN_ID,),
            extra_env={
                _ECU_ADDR_ENV: ecu.address,
                _CLI_LOG_ENV: str(cli_log_path),
            },
            settings_overrides={
                "theme": "dark",
                # Request the full agent dock max_width (640, clamped to 580 on initial
                # settings load) so Windows offscreen fallback glyphs still leave slack
                # for the stretch spacer between Deny and Approve Once.
                "dock_widths": {"agent_chat": 640},
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500_000,
                    "listen_only": False,
                },
                "agent": {
                    "engine": "claude",
                    "cli_paths": {"claude": str(mock_cli_wrapper)},
                    "mcp_auto_start": True,
                    "mcp_port": 0,
                    "cli_tool_policy": "allow_all",
                    "desktop_notifications": False,
                },
            },
        )
        client = session.client
        client.set_window_size(1280, 800, x=0, y=0)
        client.wait_for({"ui_id": "shell.btn.connect"})
        client.click({"ui_id": "shell.btn.connect"})

        mcp = session.mcp_http()
        mcp.initialize()
        deadline = time.monotonic() + 15.0
        while True:
            conn_payload = _parse_mcp_call_payload(
                mcp.call_tool("get_dashboard_state", {"section": "connection"})
            )
            conn = conn_payload.get("connection")
            if (
                isinstance(conn, dict)
                and conn.get("mode") == "live"
                and conn.get("control_active") is True
                and not conn.get("demo_source_id")
            ):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for live active/ACK VirtualECU connection; "
                    f"last={conn_payload!r}"
                )
            time.sleep(0.05)

        _open_agent_chat_dock(session)
        _send_chat_prompt(session, f"Trigger sensitive UDS probe {CAN_TX_DANGEROUS_TRIGGER}")

        card_loc = {"ui_id": "agent.card.can_confirm"}
        client.wait_for(card_loc, timeout=15.0)
        deny_info = client.get_widget_info({"ui_id": "agent.card.can_confirm.deny_btn"})
        once_info = client.get_widget_info({"ui_id": "agent.card.can_confirm.approve_once_btn"})
        sess_info = client.get_widget_info({"ui_id": "agent.card.can_confirm.approve_session_btn"})

        # Semantic button properties and sensitive-service session-grant disablement.
        assert deny_info["properties"].get("danger") == "true"
        assert once_info["properties"].get("accent") == "true"
        assert sess_info["enabled"] is False
        assert "disabled for sensitive services" in str(sess_info.get("tooltip") or "").lower()

        warn_loc = {
            "class_name": "QLabel",
            "text_contains": "WARNING: Sensitive ECU service detected",
            "within": card_loc,
            "visible_only": True,
        }
        client.wait_for(warn_loc, timeout=5.0)

        def _assert_button_layout() -> None:
            card_geo = client.get_widget_info(card_loc)["global_geometry"]
            d_geo = client.get_widget_info({"ui_id": "agent.card.can_confirm.deny_btn"})[
                "global_geometry"
            ]
            o_geo = client.get_widget_info({"ui_id": "agent.card.can_confirm.approve_once_btn"})[
                "global_geometry"
            ]
            s_geo = client.get_widget_info({"ui_id": "agent.card.can_confirm.approve_session_btn"})[
                "global_geometry"
            ]
            # AdaptiveActionLayout places Row 1 = [Deny | Approve Once] and Row 2 = full-width
            # [Allow TX IDs (Session)] underneath (or stacked vertically on very narrow docks).
            d_cy = d_geo["y"] + d_geo["h"] / 2.0
            o_cy = o_geo["y"] + o_geo["h"] / 2.0
            assert abs(d_cy - o_cy) <= 2.0, f"Deny and Approve Once misaligned: {d_geo} vs {o_geo}"
            deny_right = d_geo["x"] + d_geo["w"]
            row1_gap = o_geo["x"] - deny_right
            assert row1_gap >= 4, f"Expected positive gap between Deny and Approve Once: {row1_gap}"
            assert s_geo["y"] >= max(d_geo["y"] + d_geo["h"], o_geo["y"] + o_geo["h"]) + 4, (
                f"Expected Allow TX IDs on Row 2 below Row 1: row1={d_geo}/{o_geo}, row2={s_geo}"
            )
            row1_span = (o_geo["x"] + o_geo["w"]) - d_geo["x"]
            assert abs(s_geo["x"] - d_geo["x"]) <= 2, f"Row 2 left misaligned: {s_geo} vs {d_geo}"
            assert abs(s_geo["w"] - row1_span) <= 4, (
                f"Expected Row 2 full-width ({s_geo['w']}px) ~= Row 1 span ({row1_span}px)"
            )
            card_right = card_geo["x"] + card_geo["w"]
            for btn_name, geo in (("deny", d_geo), ("once", o_geo), ("session", s_geo)):
                assert geo["x"] >= card_geo["x"] and geo["x"] + geo["w"] <= card_right + 1, (
                    f"{btn_name} overflows card horizontally: {geo} vs {card_geo}"
                )

        _assert_button_layout()
        dark_warn_luma = _screenshot_mean_luma(session, warn_loc)

        # Switch Dark -> Day while card is visible: warning banner repaints to light red palette.
        _parse_mcp_call_payload(mcp.call_tool("update_ui_settings", {"theme": "day"}))
        client.wait_for_state(
            lambda s: s.get("theme") == "day",
            description="theme switched to day",
        )
        client.process_events(rounds=3, delay_ms=100)
        _assert_button_layout()
        day_warn_luma = _screenshot_mean_luma(session, warn_loc)
        assert day_warn_luma > dark_warn_luma + 40.0, (
            f"Expected theme-aware warning banner repaint (dark luma={dark_warn_luma:.1f}, "
            f"day luma={day_warn_luma:.1f})"
        )

        _parse_mcp_call_payload(mcp.call_tool("update_ui_settings", {"theme": "dark"}))
        client.wait_for_state(lambda s: s.get("theme") == "dark", description="theme restored")

        client.click({"ui_id": "agent.card.can_confirm.deny_btn"})
        client.wait_gone(card_loc)
        turn_record = _wait_for_turn_complete(session, cli_log_path, expected_turns=1)

        # Verify updated BASE_SYSTEM_PROMPT delivered to the agent CLI.
        sys_prompt = _extract_append_system_prompt(turn_record["argv"])
        assert "inline confirmation card" in sys_prompt
        assert "redundant plain-text confirmation" in sys_prompt
        assert "ring-buffer eviction" in sys_prompt
        assert "unverified/candidate" in sys_prompt
        assert "Prefer native" in sys_prompt
