"""Live E2E tests for AI chat engines, security confirmations, policies, and dialogs."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    CAN_TX_DANGEROUS_TRIGGER,
    CODEX_PERMISSION_TRIGGER,
    PERMISSION_TRIGGER,
    create_mock_cli_wrapper,
    format_mcp_directive,
)
from lab.virtual_ecu import VirtualEcuProcess
from lab.virtual_ecu.rom_fixture import build_synthetic_rom_image

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_PLUGIN_ID = "nulz.e2e.ecu_pack"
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


def _read_mcp_turn_records(path: Path) -> list[dict[str, Any]]:
    return [
        record
        for record in _read_jsonl(path)
        if isinstance(record.get("mcp_url"), str) and record["mcp_url"].strip()
    ]


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool call returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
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


def _hide_agent_chat_dock(session: StudioSession) -> None:
    client = session.client
    state = client.get_state()
    dock_states = state.get("dock_states")
    visible = bool(
        isinstance(dock_states, dict)
        and isinstance(dock_states.get("agent_chat"), dict)
        and dock_states["agent_chat"].get("visible")
    )
    if visible:
        toggle_query = client.query({"ui_id": "agent.btn.toggle"}, limit=1)
        if int(toggle_query.get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: (
                not bool(
                    isinstance(s.get("dock_states"), dict)
                    and isinstance(s["dock_states"].get("agent_chat"), dict)
                    and s["dock_states"]["agent_chat"].get("visible")
                )
            ),
            timeout=10.0,
            description="agent_chat dock hidden",
        )


def _launch_agent_session(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    *,
    engine: str = "claude",
    cli_tool_policy: str = "allow_all",
    binary_path: Path | None = None,
    extra_agent_settings: dict[str, Any] | None = None,
    extra_overrides: dict[str, Any] | None = None,
    extra_plugin_dirs: tuple[Path, ...] = (),
    extra_enabled_plugins: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
    demo: bool = True,
) -> tuple[StudioSession, Path]:
    cli_log_path = tmp_path / f"mock_cli_{engine or 'none'}.jsonl"
    agent_cfg: dict[str, Any] = {
        "engine": engine,
        "mcp_auto_start": True,
        "mcp_port": 0,
        "cli_tool_policy": cli_tool_policy,
        "desktop_notifications": False,
    }
    if engine:
        resolved_bin = (
            binary_path
            if binary_path is not None
            else create_mock_cli_wrapper(tmp_path, name=f"mock-cli-{engine}")
        )
        agent_cfg["cli_paths"] = {engine: str(resolved_bin)}
    if extra_agent_settings is not None:
        agent_cfg.update(extra_agent_settings)
    overrides: dict[str, Any] = {"agent": agent_cfg}
    if extra_overrides is not None:
        overrides.update(extra_overrides)
    merged_env = {_CLI_LOG_ENV: str(cli_log_path)}
    if extra_env is not None:
        merged_env.update(extra_env)
    session = studio_launcher(
        demo=demo,
        no_auto_connect=True,
        extra_plugin_dirs=extra_plugin_dirs,
        extra_enabled_plugins=extra_enabled_plugins,
        extra_env=merged_env,
        settings_overrides=overrides,
    )
    return session, cli_log_path


def _send_chat_prompt(session: StudioSession, prompt: str) -> None:
    session.client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, prompt)
    session.client.click({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(session: StudioSession) -> bool:
    info = session.client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _wait_for_chat_idle(session: StudioSession, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: _is_chat_idle(session),
        timeout=timeout,
        description="chat dock idle",
    )


def _wait_for_turn_matching(
    session: StudioSession,
    cli_log_path: Path,
    prompt_marker: str,
    *,
    timeout: float = 20.0,
    forbid_permission_card: bool = False,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        if forbid_permission_card:
            count = int(
                session.client.query({"ui_id": "agent.card.tool_permission"}).get("count", 0)
            )
            if count > 0:
                raise AssertionError(
                    f"Unexpected ToolPermissionCard appeared during turn {prompt_marker!r}"
                )
        records = _read_mcp_turn_records(cli_log_path)
        matches = [rec for rec in records if prompt_marker in str(rec.get("prompt") or "")]
        if matches and _is_chat_idle(session):
            return matches[-1]
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for turn {prompt_marker!r}; "
                f"idle={_is_chat_idle(session)}, logged={len(records)}"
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
                f"Timed out after {timeout:.2f}s waiting for {marker!r} in chat feed; "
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


def _call_mcp_in_thread(
    mcp: McpHttpClient,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[threading.Thread, dict[str, Any]]:
    holder: dict[str, Any] = {}

    def _run() -> None:
        try:
            holder["result"] = mcp.call_tool(tool_name, arguments)
        except Exception as exc:  # noqa: BLE001
            holder["error"] = exc

    thread = threading.Thread(target=_run, daemon=True, name=f"e2e-mcp-{tool_name}")
    thread.start()
    return thread, holder


def _wait_for_live_virtual_ecu(session: StudioSession, mcp: McpHttpClient) -> None:
    session.client.wait_for({"ui_id": "shell.btn.connect"})
    session.client.click({"ui_id": "shell.btn.connect"})
    deadline = time.monotonic() + 15.0
    while True:
        conn_payload = _parse_mcp_payload(
            mcp.call_tool("get_dashboard_state", {"section": "connection"})
        )
        conn = conn_payload.get("connection")
        if (
            isinstance(conn, dict)
            and conn.get("mode") == "live"
            and conn.get("control_active") is True
            and not conn.get("demo_source_id")
        ):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                "Timed out waiting for live active/ACK VirtualECU connection; "
                f"last={conn_payload!r}"
            )
        time.sleep(0.05)


def _modal_label_texts(session: StudioSession) -> list[str]:
    res = session.client.query({"class_name": "QLabel", "scope": "modal"})
    return [str(m.get("text") or "") for m in res.get("matches", []) if isinstance(m, dict)]


def _parse_can_tx_result(reply: str) -> dict[str, Any]:
    prefix = "CAN_TX_RESULT="
    for line in reply.splitlines():
        if line.startswith(prefix):
            return json.loads(line[len(prefix) :])
    raise AssertionError(f"Missing CAN_TX_RESULT= line in reply: {reply!r}")


def _verify_dangerous_inline_card(session: StudioSession) -> None:
    client = session.client
    client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
    labels = client.query(
        {"class_name": "QLabel", "within": {"ui_id": "agent.card.can_confirm"}}
    ).get("matches", [])
    joined = "\n".join(str(m.get("text") or "") for m in labels if isinstance(m, dict))
    assert "Sensitive ECU service detected" in joined
    assert "0x11" in joined
    assert "Session auto-approval is disabled" in joined
    session_btn = client.get_widget_info({"ui_id": "agent.card.can_confirm.approve_session_btn"})
    assert session_btn.get("enabled") is False


def test_can_tx_dangerous_sid_card_and_modal_dialog(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session, cli_log_path = _launch_agent_session(
            studio_launcher,
            tmp_path,
            engine="claude",
            demo=False,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_PLUGIN_ID,),
            extra_env={_ECU_ADDR_ENV: ecu.address},
            extra_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500_000,
                    "listen_only": False,
                }
            },
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _wait_for_live_virtual_ecu(session, mcp)
            _open_agent_chat_dock(session)
            with ecu.control_client() as ctrl:
                ctrl.clear_tx_log()

            # Step 1: Inline dangerous UDS 0x11 ECU Reset -> Deny
            _send_chat_prompt(session, f"{CAN_TX_DANGEROUS_TRIGGER} deny")
            _verify_dangerous_inline_card(session)
            client.click({"ui_id": "agent.card.can_confirm.deny_btn"})
            client.wait_gone({"ui_id": "agent.card.can_confirm"})
            deny_turn = _wait_for_turn_matching(
                session, cli_log_path, f"{CAN_TX_DANGEROUS_TRIGGER} deny"
            )
            deny_res = _parse_can_tx_result(str(deny_turn.get("reply") or ""))
            assert deny_res.get("approved") is False
            assert deny_res.get("transmitted") is False
            with ecu.control_client() as ctrl:
                assert ctrl.get_stats()["tx_log"] == []

            # Step 2: Inline dangerous UDS 0x11 ECU Reset -> Approve Once
            _send_chat_prompt(session, f"{CAN_TX_DANGEROUS_TRIGGER} once")
            _verify_dangerous_inline_card(session)
            client.click({"ui_id": "agent.card.can_confirm.approve_once_btn"})
            client.wait_gone({"ui_id": "agent.card.can_confirm"})
            once_turn = _wait_for_turn_matching(
                session, cli_log_path, f"{CAN_TX_DANGEROUS_TRIGGER} once"
            )
            once_res = _parse_can_tx_result(str(once_turn.get("reply") or ""))
            assert once_res.get("approved") is True
            assert once_res.get("transmitted") is True
            tx_log = _wait_for_tx_log_count(ecu, expected_count=1)
            assert int(tx_log[0]["can_id"]) == 0x7E0
            assert str(tx_log[0]["data_hex"]).lower() == "021101"

            # Step 3: Modal CanTxConfirmDialog (external MCP call with chat dock hidden)
            _hide_agent_chat_dock(session)
            t_deny, h_deny = _call_mcp_in_thread(
                mcp,
                "send_can_frames",
                {
                    "frames": [{"can_id": 0x7E0, "data_hex": "021101"}],
                    "rationale": "E2E modal dangerous deny",
                },
            )
            client.wait_for_modal(ui_id="dialog.can_confirm", timeout=15.0)
            client.wait_for(
                {"object_name": "CanTxDangerBanner", "within": {"ui_id": "dialog.can_confirm"}}
            )
            modal_sess_btn = client.get_widget_info(
                {"ui_id": "dialog.can_confirm.approve_session_btn"}
            )
            assert modal_sess_btn.get("enabled") is False
            client.click({"ui_id": "dialog.can_confirm.deny_btn"})
            client.wait_for_no_modal()
            t_deny.join(timeout=10.0)
            assert "error" not in h_deny, f"Modal deny call failed: {h_deny!r}"
            modal_deny = _parse_mcp_payload(h_deny["result"])
            assert modal_deny.get("approved") is False
            assert modal_deny.get("transmitted") is False

            # Step 4: Modal CanTxConfirmDialog -> Approve Once (non-dangerous frame)
            t_ok, h_ok = _call_mcp_in_thread(
                mcp,
                "send_can_frames",
                {
                    "frames": [{"can_id": 0x321, "data_hex": "1122334455667788"}],
                    "rationale": "E2E modal approve once",
                },
            )
            client.wait_for_modal(ui_id="dialog.can_confirm", timeout=15.0)
            client.click({"ui_id": "dialog.can_confirm.approve_once_btn"})
            client.wait_for_no_modal()
            t_ok.join(timeout=10.0)
            assert "error" not in h_ok, f"Modal approve call failed: {h_ok!r}"
            modal_ok = _parse_mcp_payload(h_ok["result"])
            assert modal_ok.get("approved") is True
            assert modal_ok.get("transmitted") is True
            tx_log = _wait_for_tx_log_count(ecu, expected_count=2)
            assert int(tx_log[1]["can_id"]) == 0x321
            assert str(tx_log[1]["data_hex"]).lower() == "1122334455667788"
        finally:
            _dismiss_active_modal_if_any(session)


def test_rom_edit_policy_confirm_deny_and_approve(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "synth_8k.bin"
    rom_path.write_bytes(build_synthetic_rom_image())
    session, _cli_log = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        demo=False,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_ECU_PACK_PLUGIN_ID,),
        extra_agent_settings={"rom_edit_policy": "confirm"},
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=rom_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for({"ui_id": "dock.rom_tree"})

        info = _parse_mcp_payload(mcp.call_tool("get_rom_info"))
        rev = int(info["revision"])
        before_tbl = _parse_mcp_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
        orig_val = float(before_tbl["values"][0][0])

        # Step 1: Deny via QMessageBox (assert on message text, never macOS windowTitle)
        t_deny, h_deny = _call_mcp_in_thread(
            mcp,
            "edit_rom_cells",
            {
                "table_id": "fuel_main",
                "op": "set_cells",
                "expected_revision": rev,
                "rationale": "E2E confirm deny check",
                "updates": [{"row": 0, "col": 0, "value": 12.75}],
            },
        )
        client.wait_for_modal(class_name="QMessageBox", timeout=15.0)
        deny_text = "\n".join(_modal_label_texts(session))
        assert "set_cells" in deny_text
        assert "Primary Fuel Map" in deny_text
        client.dialog_action("button", button="No")
        client.wait_for_no_modal()
        t_deny.join(timeout=10.0)
        assert "error" not in h_deny, f"edit_rom_cells deny call failed: {h_deny!r}"
        deny_res = _parse_mcp_payload(h_deny["result"])
        assert deny_res.get("applied") is False
        assert deny_res.get("approved") is False
        unchanged = _parse_mcp_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
        assert abs(float(unchanged["values"][0][0]) - orig_val) < 1e-4

        # Step 2: Approve via QMessageBox
        t_ok, h_ok = _call_mcp_in_thread(
            mcp,
            "edit_rom_cells",
            {
                "table_id": "fuel_main",
                "op": "set_cells",
                "expected_revision": rev,
                "rationale": "E2E confirm approve check",
                "updates": [{"row": 0, "col": 0, "value": 13.25}],
            },
        )
        client.wait_for_modal(class_name="QMessageBox", timeout=15.0)
        ok_text = "\n".join(_modal_label_texts(session))
        assert "E2E confirm approve check" in ok_text
        client.dialog_action("button", button="Yes")
        client.wait_for_no_modal()
        t_ok.join(timeout=10.0)
        assert "error" not in h_ok, f"edit_rom_cells approve call failed: {h_ok!r}"
        ok_res = _parse_mcp_payload(h_ok["result"])
        assert ok_res.get("applied", True) is True
        assert int(ok_res["revision"]) > rev
        updated = _parse_mcp_payload(mcp.call_tool("read_rom_table", {"table_id": "fuel_main"}))
        assert abs(float(updated["values"][0][0]) - 13.25) < 1e-4
    finally:
        _dismiss_active_modal_if_any(session)


@pytest.mark.parametrize("engine", ["cursor", "opencode", "kimi"])
def test_acp_engines_cursor_opencode_kimi_round_trip(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    engine: str,
) -> None:
    session, cli_log_path = _launch_agent_session(studio_launcher, tmp_path, engine=engine)
    _open_agent_chat_dock(session)

    directive = format_mcp_directive("get_dashboard_state", {"section": "connection"})
    prompt = f"ACP round-trip for {engine}: {directive}"
    _send_chat_prompt(session, prompt)

    turn = _wait_for_turn_matching(session, cli_log_path, f"ACP round-trip for {engine}")
    assert "MOCK_ACP_OK" in str(turn.get("reply") or "")
    _wait_for_feed_marker(session, "MOCK_ACP_OK")

    mcp_calls = turn.get("mcp_calls")
    assert isinstance(mcp_calls, list) and len(mcp_calls) == 1
    assert mcp_calls[0]["ok"] is True
    payload = _parse_mcp_payload(mcp_calls[0]["response"]["result"])
    assert payload.get("connection", {}).get("mode") == "demo"


def test_codex_permission_flow_deny_and_approve(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="codex",
        cli_tool_policy="ask",
    )
    client = session.client
    _open_agent_chat_dock(session)

    # Deny
    _send_chat_prompt(session, f"{CODEX_PERMISSION_TRIGGER} deny check")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.click({"ui_id": "agent.card.tool_permission.deny_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    deny_turn = _wait_for_turn_matching(
        session, cli_log_path, f"{CODEX_PERMISSION_TRIGGER} deny check"
    )
    assert deny_turn.get("permission_decision") == "deny"
    assert "CODEX_DENIED" in str(deny_turn.get("reply") or "")

    # Approve once
    _send_chat_prompt(session, f"{CODEX_PERMISSION_TRIGGER} approve check")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.click({"ui_id": "agent.card.tool_permission.allow_once_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    allow_turn = _wait_for_turn_matching(
        session, cli_log_path, f"{CODEX_PERMISSION_TRIGGER} approve check"
    )
    assert allow_turn.get("permission_decision") == "allow"
    assert "CODEX_APPROVED" in str(allow_turn.get("reply") or "")


def test_cli_tool_policy_mcp_only_auto_denies_without_prompt(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    # Studio defines CLI_TOOL_POLICIES = ("allow_all", "read_only", "ask", "mcp_only");
    # "mcp_only" auto-denies local CLI tools without showing ToolPermissionCard.
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        cli_tool_policy="mcp_only",
    )
    _open_agent_chat_dock(session)

    _send_chat_prompt(session, f"{PERMISSION_TRIGGER} mcp_only auto deny")
    turn = _wait_for_turn_matching(
        session,
        cli_log_path,
        f"{PERMISSION_TRIGGER} mcp_only auto deny",
        forbid_permission_card=True,
    )
    assert turn.get("permission_decision") == "deny"
    assert "PERMISSION_DECISION=deny" in str(turn.get("reply") or "")


def test_tool_permission_allow_scope_and_allow_all_session_grants(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, cli_log_path = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        cli_tool_policy="ask",
    )
    client = session.client
    _open_agent_chat_dock(session)

    # Grant scope for current session
    _send_chat_prompt(session, f"{PERMISSION_TRIGGER} grant scope")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.click({"ui_id": "agent.card.tool_permission.allow_scope_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    scope_turn = _wait_for_turn_matching(session, cli_log_path, f"{PERMISSION_TRIGGER} grant scope")
    assert scope_turn.get("permission_decision") == "allow"

    # Subsequent request for the same tool auto-approves without prompting
    _send_chat_prompt(session, f"{PERMISSION_TRIGGER} scope auto")
    scope_auto = _wait_for_turn_matching(
        session,
        cli_log_path,
        f"{PERMISSION_TRIGGER} scope auto",
        forbid_permission_card=True,
    )
    assert scope_auto.get("permission_decision") == "allow"

    # Switch to a fresh session so session grants are reset
    before_count = int(client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
    client.click({"ui_id": "dock.agent_chat.new_session_btn"})
    _wait_until(
        lambda: (
            int(client.get_widget_info({"ui_id": "dock.agent_chat.session_combo"})["count"])
            == before_count + 1
        ),
        description="fresh session created",
    )

    # Grant Allow All for the new session
    _send_chat_prompt(session, f"{PERMISSION_TRIGGER} grant all")
    client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
    client.click({"ui_id": "agent.card.tool_permission.allow_all_btn"})
    client.wait_gone({"ui_id": "agent.card.tool_permission"}, timeout=10.0)
    all_turn = _wait_for_turn_matching(session, cli_log_path, f"{PERMISSION_TRIGGER} grant all")
    assert all_turn.get("permission_decision") == "allow"

    # Subsequent request auto-approves without prompting
    _send_chat_prompt(session, f"{PERMISSION_TRIGGER} all auto")
    all_auto = _wait_for_turn_matching(
        session,
        cli_log_path,
        f"{PERMISSION_TRIGGER} all auto",
        forbid_permission_card=True,
    )
    assert all_auto.get("permission_decision") == "allow"


def test_missing_cli_binary_shows_error_without_crash(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    missing_bin = tmp_path / "nonexistent-cli-binary"
    session, _cli_log = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="claude",
        binary_path=missing_bin,
    )
    _open_agent_chat_dock(session)

    _send_chat_prompt(session, "Hello with missing binary")
    texts = _wait_for_feed_marker(session, "not found", timeout=15.0)
    assert any("Error:" in text or "not found" in text.lower() for text in texts)
    _wait_for_chat_idle(session, timeout=10.0)
    assert session.client.get_state().get("active_modal") is None
    assert session.client.ping().get("pong") is True


def test_onboarding_card_mcp_pill_and_agent_settings_persistence(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    codex_wrapper = create_mock_cli_wrapper(tmp_path, name="mock-cli-codex")
    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()

    session, _cli_log = _launch_agent_session(
        studio_launcher,
        tmp_path,
        engine="",
    )
    client = session.client

    try:
        _open_agent_chat_dock(session)

        # Onboarding card is visible when engine is unconfigured
        onboarding = client.get_widget_info({"ui_id": "dock.agent_chat.onboarding_card"})
        assert onboarding["visible"] is True

        # agent.pill.mcp is kept hidden by plugin.py (status_pill.hide()) but tracks server state
        state = client.get_state()
        mcp_port = int(state["mcp_port"])
        pill_running = client.get_widget_info({"ui_id": "agent.pill.mcp", "visible_only": False})
        assert pill_running.get("text") == f"MCP: {mcp_port}"
        assert pill_running.get("properties", {}).get("active") == "true"

        # Toggle server off/on via dock.agent_chat.mcp_btn -> ExternalAgentDialog
        client.click({"ui_id": "dock.agent_chat.mcp_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.external_agent")
        client.click({"ui_id": "dialog.external_agent.toggle_btn"})
        _wait_until(
            lambda: (
                "MCP Stopped"
                in str(client.get_widget_info({"ui_id": "dialog.external_agent.status"})["text"])
            ),
            description="MCP server stopped",
        )
        pill_off = client.get_widget_info({"ui_id": "agent.pill.mcp", "visible_only": False})
        assert pill_off.get("text") == "MCP: off"
        assert pill_off.get("properties", {}).get("active") == "false"

        client.click({"ui_id": "dialog.external_agent.toggle_btn"})
        _wait_until(
            lambda: (
                "MCP Running"
                in str(client.get_widget_info({"ui_id": "dialog.external_agent.status"})["text"])
            ),
            description="MCP server restarted",
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # Open AgentSettingsDialog from onboarding card button
        client.click(
            {
                "class_name": "QPushButton",
                "text_contains": "Configure CLI Engine",
                "within": {"ui_id": "dock.agent_chat.onboarding_card"},
            },
            async_dispatch=True,
        )
        client.wait_for_modal(ui_id="dialog.agent_settings")

        client.select_combo({"ui_id": "dialog.agent_settings.engine"}, data="codex")
        # type_text emits textEdited, cancelling the initial probe and re-enabling load_models_btn.
        client.type_text(
            str(codex_wrapper),
            locator={"ui_id": "dialog.agent_settings.binary"},
            clear=True,
        )
        _wait_until(
            lambda: bool(
                client.get_widget_info({"ui_id": "dialog.agent_settings.load_models_btn"})[
                    "enabled"
                ]
            ),
            timeout=10.0,
            description="load_models_btn enabled",
        )
        client.click({"ui_id": "dialog.agent_settings.load_models_btn"})
        _wait_until(
            lambda: (
                int(client.get_widget_info({"ui_id": "dialog.agent_settings.model"})["count"]) >= 2
            ),
            timeout=15.0,
            description="mock codex models loaded",
        )
        client.select_combo({"ui_id": "dialog.agent_settings.model"}, data="codex-mock-1")
        client.select_combo({"ui_id": "dialog.agent_settings.effort"}, data="high")
        client.click(
            {
                "class_name": "QCheckBox",
                "text_contains": "Fast mode",
                "within": {"ui_id": "dialog.agent_settings"},
            }
        )
        client.click(
            {
                "class_name": "QCheckBox",
                "text_contains": "Auto-compact",
                "within": {"ui_id": "dialog.agent_settings"},
            }
        )
        client.select_combo({"ui_id": "dialog.agent_settings.mcp_scope"}, data="dashboard_only")
        client.select_combo({"ui_id": "dialog.agent_settings.rom_policy"}, data="confirm")
        client.set_text({"ui_id": "dialog.agent_settings.repo_root"}, str(repo_dir))
        client.click({"ui_id": "dialog.agent_settings.save_btn"})
        client.wait_for_no_modal()

        # Onboarding card hides once an engine is configured
        _wait_until(
            lambda: (
                not bool(
                    client.get_widget_info(
                        {"ui_id": "dock.agent_chat.onboarding_card", "visible_only": False}
                    )["visible"]
                )
            ),
            description="onboarding card hidden after configuring engine",
        )

        # Verify all fields persisted to settings.json
        saved = json.loads(session.settings_path.read_text(encoding="utf-8"))
        saved_agent = saved["agent"]
        assert saved_agent["engine"] == "codex"
        assert saved_agent["cli_paths"]["codex"] == str(codex_wrapper)
        assert saved_agent["model"] == "codex-mock-1"
        assert saved_agent["effort"] == "high"
        assert saved_agent["fast"] is True
        assert saved_agent["auto_compact"] is True
        assert saved_agent["mcp_scope"] == "dashboard_only"
        assert saved_agent["rom_edit_policy"] == "confirm"
        assert saved_agent["repo_root"] == str(repo_dir)
    finally:
        _dismiss_active_modal_if_any(session)


def test_external_agent_dialog_clients_modes_transport_and_copy(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    session, _cli_log = _launch_agent_session(studio_launcher, tmp_path, engine="claude")
    client = session.client

    try:
        _open_agent_chat_dock(session)
        client.click({"ui_id": "dock.agent_chat.mcp_btn"}, async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.external_agent")

        expected_fragments = {
            "codex": "mcp_servers.",
            "cursor": "mcpServers",
            "opencode": '"type": "remote"',
            "kimi": '"type": "http"',
            "antigravity": "serverUrl",
            "claude": "claude mcp add",
        }
        for client_id, fragment in expected_fragments.items():
            client.select_combo({"ui_id": "dialog.external_agent.client"}, data=client_id)
            client.select_combo({"ui_id": "dialog.external_agent.mode"}, data="cli")
            client.select_combo({"ui_id": "dialog.external_agent.transport"}, data="http")
            snippet = str(
                client.get_widget_info({"ui_id": "dialog.external_agent.snippet"})["text"]
            )
            assert fragment in snippet, f"Expected {fragment!r} for {client_id}: {snippet!r}"

        # Claude Desktop forces stdio transport and disables the transport combo
        client.select_combo({"ui_id": "dialog.external_agent.client"}, data="claude")
        client.select_combo({"ui_id": "dialog.external_agent.mode"}, data="desktop")
        transport_info = client.get_widget_info({"ui_id": "dialog.external_agent.transport"})
        assert transport_info.get("enabled") is False
        assert transport_info.get("current_text") == "Local process (stdio)"
        desktop_snippet = str(
            client.get_widget_info({"ui_id": "dialog.external_agent.snippet"})["text"]
        )
        assert "--mcp-stdio" in desktop_snippet

        # Switching to another client in CLI mode re-enables transport selection
        client.select_combo({"ui_id": "dialog.external_agent.client"}, data="cursor")
        client.select_combo({"ui_id": "dialog.external_agent.mode"}, data="cli")
        transport_info = client.get_widget_info({"ui_id": "dialog.external_agent.transport"})
        assert transport_info.get("enabled") is True
        client.select_combo({"ui_id": "dialog.external_agent.transport"}, data="stdio")
        cursor_stdio = str(
            client.get_widget_info({"ui_id": "dialog.external_agent.snippet"})["text"]
        )
        assert "--mcp-stdio" in cursor_stdio

        # Copy snippet & copy token buttons update their labels
        client.click({"ui_id": "dialog.external_agent.copy_snippet_btn"})
        assert (
            client.get_widget_info({"ui_id": "dialog.external_agent.copy_snippet_btn"})["text"]
            == "Copied"
        )
        client.click({"ui_id": "dialog.external_agent.copy_token_btn"})
        assert (
            client.get_widget_info({"ui_id": "dialog.external_agent.copy_token_btn"})["text"]
            == "Token Copied"
        )

        # Toggle server stop and start
        client.click({"ui_id": "dialog.external_agent.toggle_btn"})
        _wait_until(
            lambda: (
                "MCP Stopped"
                in str(client.get_widget_info({"ui_id": "dialog.external_agent.status"})["text"])
            ),
            description="server stopped via toggle_btn",
        )
        client.click({"ui_id": "dialog.external_agent.toggle_btn"})
        _wait_until(
            lambda: (
                "MCP Running"
                in str(client.get_widget_info({"ui_id": "dialog.external_agent.status"})["text"])
            ),
            description="server restarted via toggle_btn",
        )

        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)
