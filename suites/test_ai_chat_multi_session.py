"""Live E2E tests for AI Agent per-session isolation, parallel turns, cards, and BusToolArbiter."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    ERROR_TURN_TRIGGER,
    GATE_DIR_ENV,
    GATE_FILE_TRIGGER,
    PARTIAL_TEXT_TRIGGER,
    PERMISSION_TRIGGER,
    QUESTION_TRIGGER,
    create_mock_cli_wrapper,
    format_mcp_directive,
)
from lab.virtual_ecu.client import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if not raw.endswith("\n"):
        raw = raw.rsplit("\n", 1)[0] if "\n" in raw else ""
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            if idx == len(lines) - 1:
                continue
            raise
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _read_mcp_turns(path: Path) -> list[dict[str, Any]]:
    return [
        rec
        for rec in _read_jsonl(path)
        if isinstance(rec.get("mcp_url"), str) and rec["mcp_url"].strip()
    ]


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


def _open_agent_chat(session: StudioSession) -> None:
    client = session.client
    state = client.wait_for_state(
        lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
        timeout=15.0,
        description="agent plugin and MCP server ready",
    )
    docks = state.get("dock_states") or {}
    if not bool((docks.get("agent_chat") or {}).get("visible")):
        if int(client.query({"ui_id": "agent.btn.toggle"}, limit=1).get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: bool(((s.get("dock_states") or {}).get("agent_chat") or {}).get("visible")),
            timeout=10.0,
            description="agent_chat dock visible",
        )
    client.wait_for({"ui_id": "dock.agent_chat.session_combo"})
    client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
    client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(client: BridgeClient) -> bool:
    info = client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _send_prompt(client: BridgeClient, text: str) -> None:
    _wait_until(
        lambda: _is_chat_idle(client),
        timeout=15.0,
        description="active chat session idle before sending prompt",
    )
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, text)
    client.click({"ui_id": "dock.agent_chat.send_btn"})


def _wait_for_mcp_turn(
    client: BridgeClient,
    log_path: Path,
    marker: str,
    *,
    timeout: float = 15.0,
    description: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        records = _read_mcp_turns(log_path)
        matches = [rec for rec in records if marker in str(rec.get("prompt", ""))]
        if matches and _is_chat_idle(client):
            return matches[-1]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; "
                f"matched={len(matches)}, logged={len(records)}, idle={_is_chat_idle(client)}"
            )
        time.sleep(0.05)


def _combo_items(client: BridgeClient) -> list[dict[str, Any]]:
    info = client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})
    items = info.get("items")
    assert isinstance(items, list)
    return items


def _combo_item_for(client: BridgeClient, session_id: str) -> dict[str, Any] | None:
    for item in _combo_items(client):
        if item.get("data") == session_id:
            return item
    return None


def _current_session_id(client: BridgeClient) -> str:
    info = client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})
    idx = int(info["current_index"])
    items = info.get("items") or []
    assert 0 <= idx < len(items)
    sid = items[idx].get("data")
    assert isinstance(sid, str) and sid
    return sid


def _rename_active_session(client: BridgeClient, title: str) -> None:
    client.click({"ui_id": "dock.agent_chat.session_menu_btn"}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        timeout=10.0,
        description="agent session menu popup opened",
    )
    client.trigger_action(text="Rename Session...", async_dispatch=True)
    client.wait_for_modal(class_name="QInputDialog")
    client.type_text(title, locator={"class_name": "QLineEdit", "scope": "modal"}, clear=True)
    client.dialog_action("accept")
    client.wait_for_no_modal()
    _wait_until(
        lambda: (
            title
            in str(
                client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"}).get(
                    "current_text", ""
                )
            )
        ),
        timeout=8.0,
        description=f"session renamed to {title!r}",
    )


def _feed_text(client: BridgeClient) -> str:
    labels = client.query(
        {"class_name": "QLabel", "within": {"ui_id": "dock.agent_chat.feed_scroll"}}
    )["matches"]
    browsers = client.query(
        {"class_name": "QTextBrowser", "within": {"ui_id": "dock.agent_chat.feed_scroll"}}
    )["matches"]
    return "\n".join(str(m.get("text") or "") for m in (*labels, *browsers))


def _rail_text(client: BridgeClient) -> str:
    q = client.query({"ui_id": "dock.rail_tab.agent_chat"}, limit=1)
    if int(q.get("count", 0)) > 0:
        return str(q["matches"][0].get("text") or "")
    return str(client.get_widget_info({"ui_id": "agent.btn.toggle"}).get("text") or "")


def _parse_mcp_json(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call failed: {result!r}"
    text = result["content"][0]["text"]
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def test_ai_chat_parallel_sessions_indicators_drafts_and_card_isolation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify parallel background turns, combo dots/suffixes, rail */?, drafts, and inline cards."""
    log_path = tmp_path / "mock_parallel.jsonl"
    wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-claude-parallel")
    gate_a = tmp_path / "gate_alpha.release"

    session = studio_launcher(
        demo=True,
        no_auto_connect=True,
        extra_env={
            _CLI_LOG_ENV: str(log_path),
            GATE_DIR_ENV: str(tmp_path),
        },
        settings_overrides={
            "agent": {
                "engine": "claude",
                "cli_paths": {"claude": str(wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "ask",
                "desktop_notifications": False,
            }
        },
    )
    client = session.client
    try:
        _open_agent_chat(session)

        # Header must NOT contain the removed bg_sessions_btn widget (even hidden).
        assert (
            int(
                client.query(
                    {
                        "ui_id": "dock.agent_chat.bg_sessions_btn",
                        "visible_only": False,
                        "scope": "all",
                    }
                ).get("count", 0)
            )
            == 0
        )
        assert _rail_text(client) == "AI Agent"

        # 1. Start a gated background turn in Session Alpha with partial live text.
        _rename_active_session(client, "Session Alpha")
        sid_a = _current_session_id(client)
        _send_prompt(
            client,
            f"{GATE_FILE_TRIGGER}={gate_a.name} "
            f"{PARTIAL_TEXT_TRIGGER}=ALPHA_LIVE_STREAM_CHUNK alpha",
        )
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_a)) is not None
                and "· Running" in str(it["text"])
                and bool(it["has_icon"])
            ),
            timeout=15.0,
            description="Session Alpha marked Running with status dot",
        )
        _wait_until(
            lambda: "ALPHA_LIVE_STREAM_CHUNK" in _feed_text(client),
            timeout=10.0,
            description="Session Alpha partial live text visible",
        )
        _wait_until(
            lambda: _rail_text(client) == "AI Agent *",
            timeout=8.0,
            description="AI Agent rail shows * while Session Alpha is running",
        )

        # 2. Create Session Beta while Alpha runs: zero leak, draft preserved, aggregate rail *.
        client.click({"ui_id": "dock.agent_chat.new_session_btn"})
        _wait_until(
            lambda: _current_session_id(client) != sid_a,
            timeout=8.0,
            description="switched to newly created Session Beta",
        )
        _rename_active_session(client, "Session Beta")
        sid_b = _current_session_id(client)

        assert "ALPHA_LIVE_STREAM_CHUNK" not in _feed_text(client)
        alpha_in_combo = _combo_item_for(client, sid_a)
        assert alpha_in_combo is not None
        assert "· Running" in alpha_in_combo["text"]
        assert alpha_in_combo["has_icon"] is True
        assert _rail_text(client) == "AI Agent *"

        # Save draft in Beta -> switch to Alpha (live partial restored, composer empty) -> back.
        client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, "UNSENT_BETA_DRAFT")
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
        _wait_until(
            lambda: "ALPHA_LIVE_STREAM_CHUNK" in _feed_text(client),
            timeout=8.0,
            description="Session Alpha partial text restored on switch back",
        )
        assert client.get_widget_info({"ui_id": "dock.agent_chat.prompt_edit"})["text"] == ""
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
        _wait_until(
            lambda: (
                client.get_widget_info({"ui_id": "dock.agent_chat.prompt_edit"})["text"]
                == "UNSENT_BETA_DRAFT"
            ),
            timeout=8.0,
            description="Session Beta unsent draft restored on switch back",
        )

        # 3. Parallel QuestionCard in Session Beta: Waiting + dot + rail ? + isolated across switch.
        _send_prompt(client, f"{QUESTION_TRIGGER} beta parallel question")
        client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_b)) is not None
                and "· Waiting" in str(it["text"])
                and bool(it["has_icon"])
                and _rail_text(client) == "AI Agent ?"
            ),
            timeout=10.0,
            description="Session Beta Waiting with dot and rail ?",
        )

        # Switch to Alpha -> QuestionCard hidden (no leak), rail stays ?, Beta stays Waiting.
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
        client.wait_gone({"ui_id": "agent.card.question"}, timeout=8.0)
        assert _rail_text(client) == "AI Agent ?"
        beta_bg = _combo_item_for(client, sid_b)
        assert beta_bg is not None and "· Waiting" in beta_bg["text"] and beta_bg["has_icon"]

        # Switch back to Beta -> QuestionCard restored; answer it -> Beta finishes while Alpha runs.
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
        client.wait_for({"ui_id": "agent.card.question"}, timeout=8.0)
        client.click(
            {
                "class_name": "QRadioButton",
                "within": {"ui_id": "agent.card.question"},
                "properties": {"opt_label": "Option Alpha"},
            }
        )
        client.click({"ui_id": "agent.card.question.submit_btn"})
        client.wait_gone({"ui_id": "agent.card.question"}, timeout=10.0)
        _wait_until(
            lambda: "MOCK_CLAUDE_OK" in _feed_text(client),
            timeout=15.0,
            description="Session Beta finished after answering question",
        )
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_b)) is not None
                and "· Waiting" not in str(it["text"])
                and not bool(it["has_icon"])
                and _rail_text(client) == "AI Agent *"
            ),
            timeout=10.0,
            description="Session Beta idle and rail back to * for background Alpha",
        )

        # 4. ToolPermissionCard isolation in Session Gamma while Alpha still runs.
        client.click({"ui_id": "dock.agent_chat.new_session_btn"})
        _wait_until(
            lambda: _current_session_id(client) not in {sid_a, sid_b},
            timeout=8.0,
            description="created Session Gamma",
        )
        _rename_active_session(client, "Session Gamma")
        sid_g = _current_session_id(client)
        _send_prompt(client, f"{PERMISSION_TRIGGER} gamma permission check")
        client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_g)) is not None
                and "· Waiting" in str(it["text"])
                and bool(it["has_icon"])
                and _rail_text(client) == "AI Agent ?"
            ),
            timeout=10.0,
            description="Session Gamma Waiting on ToolPermissionCard",
        )
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
        client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=8.0)
        assert _rail_text(client) == "AI Agent ?"
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_g)
        client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=8.0)
        client.click({"ui_id": "agent.card.tool_permission.allow_once_btn"})
        client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
        _wait_until(
            lambda: "PERMISSION_DECISION=allow" in _feed_text(client),
            timeout=15.0,
            description="Session Gamma completed after tool permission allow",
        )

        # 5. Error turn in Session Err: "· Error" + status dot + persisted error bubble.
        client.click({"ui_id": "dock.agent_chat.new_session_btn"})
        _wait_until(
            lambda: _current_session_id(client) not in {sid_a, sid_b, sid_g},
            timeout=8.0,
            description="created Session Err",
        )
        _rename_active_session(client, "Session Err")
        sid_e = _current_session_id(client)
        _send_prompt(client, f"{ERROR_TURN_TRIGGER} provoke session error")
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_e)) is not None
                and "· Error" in str(it["text"])
                and bool(it["has_icon"])
            ),
            timeout=15.0,
            description="Session Err shows Error suffix and status dot",
        )
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_e)
        _wait_until(
            lambda: "E2E_ERROR_TURN" in _feed_text(client),
            timeout=8.0,
            description="persisted error bubble restored in Session Err",
        )

        # 6. Release Session Alpha gate -> Alpha finishes cleanly and rail returns to idle.
        gate_a.write_text("go\n", encoding="utf-8")
        _wait_until(
            lambda: (
                (it := _combo_item_for(client, sid_a)) is not None
                and "· Running" not in str(it["text"])
                and not bool(it["has_icon"])
                and _rail_text(client) == "AI Agent"
            ),
            timeout=15.0,
            description="Session Alpha finished and AI Agent rail returned to idle",
        )
        client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
        _wait_until(
            lambda: "GATE_RELEASED" in _feed_text(client),
            timeout=8.0,
            description="Session Alpha final reply rendered after background completion",
        )
    finally:
        gate_a.write_text("go\n", encoding="utf-8")


@pytest.fixture
def live_virtual_ecu() -> Iterator[VirtualEcuProcess]:
    """Keep VirtualECU alive until after ``studio_launcher`` finishes artifact capture & stop."""
    with VirtualEcuProcess(broadcast_hz=15.0) as ecu:
        yield ecu


def test_ai_chat_per_session_can_tx_isolation_mcp_ownership_and_bus_arbiter(
    live_virtual_ecu: VirtualEcuProcess,
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify per-session CanTxConfirmCard/CanTxGate, /agent-mcp ownership, and BusToolArbiter."""
    log_path = tmp_path / "mock_can_isolation.jsonl"
    wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-can-iso")
    ecu = live_virtual_ecu

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
        extra_env={
            _CLI_LOG_ENV: str(log_path),
            _ECU_ADDR_ENV: ecu.address,
            "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
            "NULZ_E2E_TCM_READ_DELAY_MS": "2500",
        },
        settings_overrides={
            "connection": {
                "provider_id": "e2e-virtual-can",
                "interface": "virtual-can",
                "channel": ecu.address,
                "bitrate": 500_000,
                "listen_only": False,
            },
            "dock_widths": {"agent_chat": 640},
            "agent": {
                "engine": "claude",
                "cli_paths": {"claude": str(wrapper)},
                "mcp_auto_start": True,
                "mcp_port": 0,
                "cli_tool_policy": "allow_all",
                "desktop_notifications": False,
            },
        },
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()
    client.click({"ui_id": "shell.btn.connect"})
    _wait_until(
        lambda: (
            _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
            .get("connection", {})
            .get("mode")
            == "live"
        ),
        timeout=10.0,
        description="VirtualECU live CAN connected",
    )

    _open_agent_chat(session)
    _rename_active_session(client, "CAN Session A")
    sid_a = _current_session_id(client)

    client.click({"ui_id": "dock.agent_chat.new_session_btn"})
    _wait_until(lambda: _current_session_id(client) != sid_a, description="Session B created")
    _rename_active_session(client, "CAN Session B")
    sid_b = _current_session_id(client)

    # 1. /agent-mcp/* enforces request-scoped session ownership in ChatToolsBroker.
    spoof_dir = format_mcp_directive(
        "manage_session_agreements",
        {"action": "list", "session_id": sid_a},
    )
    _send_prompt(client, f"OWNERSHIP_SPOOF {spoof_dir}")
    spoof_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "OWNERSHIP_SPOOF",
        timeout=15.0,
        description="ownership spoof turn recorded",
    )
    spoof_res = spoof_turn["mcp_calls"][0]["response"]["result"]
    assert spoof_res.get("isError") is True
    assert "does not match the authenticated agent session" in str(spoof_res["content"][0]["text"])

    # 2. Session A requests CAN TX 0x7DF -> CanTxConfirmCard isolated to Session A,
    #    while Session B executes non-bus get_workspace concurrently without blocking.
    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
    send_7df = format_mcp_directive(
        "send_can_frames",
        {
            "rationale": "Session A OBD functional probe",
            "frames": [{"can_id": "0x7DF", "data_hex": "0201000000000000"}],
        },
    )
    _send_prompt(client, f"SESSION_A_TX {send_7df}")
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
    _wait_until(
        lambda: (
            (it := _combo_item_for(client, sid_a)) is not None
            and "· Waiting" in str(it["text"])
            and _rail_text(client) == "AI Agent ?"
        ),
        timeout=10.0,
        description="Session A Waiting on CanTxConfirmCard",
    )

    # Switch to Session B: CanTxConfirmCard hides (no leak), non-bus tool completes immediately.
    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
    client.wait_gone({"ui_id": "agent.card.can_confirm"}, timeout=8.0)
    assert _rail_text(client) == "AI Agent ?"
    ws_dir = format_mcp_directive("get_workspace", {"active_only": True})
    _send_prompt(client, f"SESSION_B_NONBUS {ws_dir}")
    nonbus_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_B_NONBUS",
        timeout=15.0,
        description="Session B non-bus get_workspace completed while Session A waits on CAN TX",
    )
    assert nonbus_turn["mcp_calls"][0]["ok"] is True

    # Switch back to Session A -> CanTxConfirmCard restored; grant 0x7DF for Session A only.
    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=8.0)
    client.click({"ui_id": "agent.card.can_confirm.approve_session_btn"})
    client.wait_gone({"ui_id": "agent.card.can_confirm"}, timeout=10.0)
    tx_a_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_A_TX",
        timeout=15.0,
        description="Session A send_can_frames turn completed",
    )
    tx_a_payload = _parse_mcp_json(tx_a_turn["mcp_calls"][0]["response"]["result"])
    assert tx_a_payload["transmitted"] is True
    assert tx_a_payload["approved"] is True

    # 3. Verify per-session granted_tx_ids isolation and Session B still gets CanTxConfirmCard.
    status_dir = format_mcp_directive("control_can_connection", {"action": "status"})
    _send_prompt(client, f"SESSION_A_STATUS {status_dir}")
    st_a_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_A_STATUS",
        timeout=15.0,
        description="Session A CAN status recorded",
    )
    st_a = _parse_mcp_json(st_a_turn["mcp_calls"][0]["response"]["result"])
    assert "0x7DF" in st_a["granted_tx_ids"]

    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
    _send_prompt(client, f"SESSION_B_STATUS {status_dir}")
    st_b_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_B_STATUS",
        timeout=15.0,
        description="Session B CAN status recorded",
    )
    st_b = _parse_mcp_json(st_b_turn["mcp_calls"][0]["response"]["result"])
    assert st_b["granted_tx_ids"] == []

    # Session B sending to 0x7DF must STILL prompt CanTxConfirmCard (no cross-session grant).
    _send_prompt(client, f"SESSION_B_TX {send_7df}")
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
    client.click({"ui_id": "agent.card.can_confirm.deny_btn"})
    client.wait_gone({"ui_id": "agent.card.can_confirm"}, timeout=10.0)
    tx_b_turn = _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_B_TX",
        timeout=15.0,
        description="Session B denied send_can_frames turn completed",
    )
    tx_b_payload = _parse_mcp_json(tx_b_turn["mcp_calls"][0]["response"]["result"])
    assert tx_b_payload["approved"] is False
    assert tx_b_payload["transmitted"] is False

    # 4. End-to-end BusToolArbiter serialization through real /agent-mcp/* across two sessions:
    #    Stop the live CAN stream so diagnostics can open the adapter, pre-grant ECM read_dtcs
    #    on Session B, then hold the bus 2.5s on Session A (TCM read_dtcs) while dispatching
    #    Session B ECM read_dtcs concurrently; B queues behind A and both succeed cleanly.
    _parse_mcp_json(mcp.call_tool("control_can_connection", {"action": "disconnect"}))
    _wait_until(
        lambda: (
            _parse_mcp_json(mcp.call_tool("get_dashboard_state", {"section": "connection"}))
            .get("connection", {})
            .get("mode")
            != "live"
            and (st := client.get_state())["retiring_live_workers"] == 0
            and st["live_bus_active"] is False
        ),
        timeout=10.0,
        description=(
            "VirtualECU live CAN disconnected and worker retired "
            "before diagnostics BusToolArbiter test"
        ),
    )
    read_ecu_dir = format_mcp_directive(
        "read_dtcs",
        {"target_id": "e2e.uds.ecu", "rationale": "Pre-grant ECM for BusToolArbiter test"},
    )
    _send_prompt(client, f"SESSION_B_PREGRANT {read_ecu_dir}")
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
    client.click({"ui_id": "agent.card.can_confirm.approve_session_btn"})
    client.wait_gone({"ui_id": "agent.card.can_confirm"}, timeout=10.0)
    _wait_for_mcp_turn(
        client,
        log_path,
        "SESSION_B_PREGRANT",
        timeout=15.0,
        description="Session B ECM read_dtcs pre-grant completed",
    )

    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_a)
    read_tcm_dir = format_mcp_directive(
        "read_dtcs",
        {"target_id": "e2e.uds.tcm", "rationale": "Hold BusToolArbiter for 2.5s"},
    )
    _send_prompt(client, f"SESSION_A_ARB_TCM {read_tcm_dir}")
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
    client.click({"ui_id": "agent.card.can_confirm.approve_once_btn"})
    client.wait_gone({"ui_id": "agent.card.can_confirm"}, timeout=10.0)

    # Immediately dispatch Session B's pre-granted ECM read_dtcs while Session A holds the bus.
    client.select_combo({"ui_id": "dock.agent_chat.session_combo"}, data=sid_b)
    t_b_start = time.monotonic()
    read_ecu_wait_dir = format_mcp_directive(
        "read_dtcs",
        {"target_id": "e2e.uds.ecu", "rationale": "Queue behind Session A on BusToolArbiter"},
    )
    _send_prompt(client, f"SESSION_B_ARB_ECU {read_ecu_wait_dir}")
    _wait_until(
        lambda: any(
            "SESSION_B_ARB_ECU" in str(r.get("prompt", "")) for r in _read_mcp_turns(log_path)
        ),
        timeout=20.0,
        description=(
            "Session B read_dtcs completed after queuing behind Session A on BusToolArbiter"
        ),
    )
    t_b_elapsed = time.monotonic() - t_b_start
    _wait_until(
        lambda: any(
            "SESSION_A_ARB_TCM" in str(r.get("prompt", "")) for r in _read_mcp_turns(log_path)
        ),
        timeout=20.0,
        description="Session A TCM read_dtcs turn recorded",
    )
    _wait_until(
        lambda: (
            _is_chat_idle(client)
            and (it := _combo_item_for(client, sid_a)) is not None
            and "· Running" not in str(it["text"])
            and not bool(it["has_icon"])
        ),
        timeout=15.0,
        description="both Session A and Session B idle after BusToolArbiter read_dtcs turns",
    )
    turns = _read_mcp_turns(log_path)
    turn_a = next(r for r in turns if "SESSION_A_ARB_TCM" in str(r.get("prompt", "")))
    turn_b = next(r for r in turns if "SESSION_B_ARB_ECU" in str(r.get("prompt", "")))
    arb_a = _parse_mcp_json(turn_a["mcp_calls"][0]["response"]["result"])
    arb_b = _parse_mcp_json(turn_b["mcp_calls"][0]["response"]["result"])
    assert arb_a["approved"] is True and len(arb_a["dtcs"]) >= 2
    assert arb_b["approved"] is True and len(arb_b["dtcs"]) >= 2
    assert t_b_elapsed >= 1.0, (
        f"Expected Session B read_dtcs to wait behind Session A hold, elapsed={t_b_elapsed:.2f}s"
    )
