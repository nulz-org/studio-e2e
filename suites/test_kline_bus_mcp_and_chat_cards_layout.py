"""E2E coverage for K-Line raw bus MCP tools, Confirm Bus Transmit, and chat cards layout."""

from __future__ import annotations

import concurrent.futures
import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_cli_agent import (
    PERMISSION_TRIGGER,
    QUESTION_LONG_TRIGGER,
    create_mock_cli_wrapper,
    format_mcp_directive,
)
from lab.virtual_ecu.client import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_CLI_LOG_ENV = "NULZ_E2E_MOCK_CLI_LOG"
_ECU_ADDR_ENV = "NULZ_E2E_VIRTUAL_ECU_ADDR"


def _parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"Unexpected MCP tool error: {result!r}"
    text = str((result.get("content") or [{}])[0].get("text") or "{}")
    data = json.loads(text)
    assert isinstance(data, dict), data
    return data


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError") is True, f"Expected MCP error, got: {result!r}"
    return " ".join(
        str(item.get("text") or "") for item in result.get("content", []) if isinstance(item, dict)
    )


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
    poll_interval: float = 0.05,
    description: str,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for {description}")
        time.sleep(poll_interval)


def _dismiss_all_dialogs(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _wait_can_confirm_modal(
    client: BridgeClient,
    future: concurrent.futures.Future[dict[str, Any]],
    tool: str,
) -> dict[str, Any]:
    deadline = time.monotonic() + 15.0
    while True:
        if future.done():
            raise AssertionError(
                f"{tool} finished without opening dialog.can_confirm: {future.result()!r}"
            )
        modal = client.get_state().get("active_modal")
        if isinstance(modal, dict) and modal.get("ui_id") == "dialog.can_confirm":
            return dict(modal)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for dialog.can_confirm on {tool}")
        time.sleep(0.05)


def _call_with_confirm_dialog(
    mcp: McpHttpClient,
    client: BridgeClient,
    tool: str,
    arguments: dict[str, Any],
    *,
    button_ui_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Invoke an MCP bus tool on a worker thread, inspect Confirm Bus Transmit, and click."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(mcp.call_tool, tool, arguments)
        try:
            modal_info = _wait_can_confirm_modal(client, future, tool)
            table_info = client.get_widget_info({"ui_id": "dialog.can_confirm.table"})
            sess_btn = client.get_widget_info({"ui_id": "dialog.can_confirm.approve_session_btn"})
            snapshot = {
                "title": modal_info.get("title"),
                "headers": table_info.get("column_headers"),
                "session_btn_text": sess_btn.get("text"),
                "session_btn_enabled": sess_btn.get("enabled"),
            }
            client.click({"ui_id": button_ui_id})
            client.wait_for_no_modal(timeout=10.0)
            return future.result(timeout=20.0), snapshot
        except Exception:
            if (client.get_state().get("active_modal") or {}).get("ui_id") == "dialog.can_confirm":
                client.dialog_action("reject")
                client.wait_for_no_modal(timeout=5.0)
            raise


def _get_action_state(client: BridgeClient, action_key: str) -> dict[str, Any]:
    tree = client.dump_tree(scope="window", include_actions=True, max_depth=6)
    found: dict[str, dict[str, Any]] = {}

    def _walk(node: dict[str, Any]) -> None:
        for act in node.get("actions", ()):
            if isinstance(act, dict):
                key = str(act.get("action_key") or "")
                if key:
                    found[key] = act
        for child in node.get("children", ()):
            if isinstance(child, dict):
                _walk(child)

    for root in tree.get("roots", ()):
        if isinstance(root, dict):
            _walk(root)
    if action_key not in found:
        raise AssertionError(f"Action {action_key!r} not found in window actions")
    return found[action_key]


def test_kline_bus_mcp_tools_confirm_bus_transmit_grants_and_exclusivity(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify discover/control/send/monitor K-Line MCP tools, grants, and adapter exclusivity."""
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={_ECU_ADDR_ENV: ecu.address},
            settings_overrides={
                "connection": {
                    "provider_id": "e2e-virtual-can",
                    "interface": "virtual-can",
                    "channel": ecu.address,
                    "bitrate": 500000,
                    "listen_only": False,
                }
            },
        )
        client = session.client
        mcp = session.mcp_http(timeout=30.0)
        mcp.initialize()

        try:
            # 1. discover_bus_adapters surfaces K-Line provider and device.
            disc_kline = _parse_mcp_payload(
                mcp.call_tool("discover_bus_adapters", {"bus_type": "kline"})
            )
            assert disc_kline["bus_type"] == "kline"
            assert "kline" in disc_kline["supported_non_can_bus_types"]
            kline_prov_ids = {p["provider_id"] for p in disc_kline["providers"]}
            assert "e2e-virtual-kline" in kline_prov_ids
            assert any(
                d["provider_id"] == "e2e-virtual-kline" and d["channel"] == ecu.address
                for d in disc_kline["devices"]
            )

            # 2. Passive K-Line open (listen_only=True, init_mode='none') needs no confirmation.
            passive_open = _parse_mcp_payload(
                mcp.call_tool(
                    "control_bus_connection",
                    {
                        "action": "open",
                        "bus_type": "kline",
                        "provider": "e2e-virtual-kline",
                        "interface": "kline",
                        "channel": ecu.address,
                        "baudrate": 10400,
                        "listen_only": True,
                        "init_mode": "none",
                    },
                )
            )
            passive_sid = str(passive_open["session_id"])
            assert passive_open["listen_only"] is True
            mon_status = _parse_mcp_payload(
                mcp.call_tool("monitor_bus", {"bus_type": "kline", "mode": "status"})
            )
            assert mon_status["active_count"] == 1
            _parse_mcp_payload(
                mcp.call_tool(
                    "control_bus_connection",
                    {"action": "close", "bus_type": "kline", "session_id": passive_sid},
                )
            )

            # 3. Active K-Line open with fast_init requires protocol-agnostic Confirm Bus Transmit.
            open_raw, open_dlg = _call_with_confirm_dialog(
                mcp,
                client,
                "control_bus_connection",
                {
                    "action": "open",
                    "bus_type": "kline",
                    "provider": "e2e-virtual-kline",
                    "interface": "kline",
                    "channel": ecu.address,
                    "protocol": "iso14230",
                    "framing": "iso14230",
                    "header_mode": "short",
                    "target_address": "0x10",
                    "source_address": "0xF1",
                    "baudrate": 10400,
                    "listen_only": False,
                    "init_mode": "fast_init",
                    "rationale": "Open active ISO 14230 K-Line diagnostic session",
                },
                button_ui_id="dialog.can_confirm.approve_once_btn",
            )
            assert open_dlg["title"] == "Confirm Bus Transmit"
            assert open_dlg["headers"] == [
                "#",
                "Target",
                "Framing / Flags",
                "Bytes",
                "Payload (Hex)",
            ]
            assert "Target" in str(open_dlg["session_btn_text"])

            active_open = _parse_mcp_payload(open_raw)
            kline_sid = str(active_open["session_id"])
            assert active_open["listen_only"] is False

            # 4. send_kline_request with Allow Target(s) session grant -> second non-sensitive
            #    request to same target 0x10 executes without modal prompt.
            req1_raw, req1_dlg = _call_with_confirm_dialog(
                mcp,
                client,
                "send_kline_request",
                {
                    "session_id": kline_sid,
                    "payload_hex": "1A81",
                    "rationale": "Read ECU identification over K-Line",
                },
                button_ui_id="dialog.can_confirm.approve_session_btn",
            )
            assert req1_dlg["session_btn_enabled"] is True
            req1 = _parse_mcp_payload(req1_raw)
            assert req1["approved"] is True
            assert (
                req1["results"][0]["responses"][0]["payload_hex"]
                .replace(" ", "")
                .startswith("5A81")
            )

            # Trigger agent chrome/menu state sync and confirm Bus TX grant count label.
            client.trigger_action(action_key="agent.chat_dock")
            _wait_until(
                lambda: (
                    "Revoke Bus TX Session Grants (1)"
                    in str(_get_action_state(client, "agent.revoke_can_grants")["text"])
                ),
                timeout=6.0,
                description="Revoke Bus TX Session Grants (1) menu label synced",
            )
            client.trigger_action(action_key="agent.chat_dock")

            # Cached target grant skips modal for another benign request to 0x10.
            req2 = _parse_mcp_payload(
                mcp.call_tool(
                    "send_kline_request",
                    {
                        "session_id": kline_sid,
                        "payload_hex": "2101",
                        "rationale": "Read live local ID using granted K-Line target",
                    },
                )
            )
            assert req2["approved"] is True
            assert (
                req2["results"][0]["responses"][0]["payload_hex"]
                .replace(" ", "")
                .startswith("6101")
            )

            # 5. Sensitive SID (0x27 SecurityAccess) ALWAYS requires per-call confirmation and
            #    disables session grant button even while target 0x10 has a session grant.
            sens_raw, sens_dlg = _call_with_confirm_dialog(
                mcp,
                client,
                "send_kline_request",
                {
                    "session_id": kline_sid,
                    "payload_hex": "2701",
                    "rationale": "Probe sensitive KWP security seed",
                },
                button_ui_id="dialog.can_confirm.approve_once_btn",
            )
            assert sens_dlg["session_btn_enabled"] is False
            sens_res = _parse_mcp_payload(sens_raw)
            assert (
                sens_res["results"][0]["responses"][0]["payload_hex"].replace(" ", "") == "67011122"
            )

            # 6. monitor_bus(bus_type='kline', mode='frames') exposes recorded TX/RX ring frames.
            frames_snap = _parse_mcp_payload(
                mcp.call_tool(
                    "monitor_bus",
                    {"bus_type": "kline", "mode": "frames", "session_id": kline_sid},
                )
            )
            assert frames_snap["bus_type"] == "kline"
            assert any(f.get("dir") == "tx" for f in frames_snap["frames"])
            assert any(f.get("dir") == "rx" for f in frames_snap["frames"])

            # 7. Revoking Bus TX session grants via Tools menu emits bus TX toast, resets menu
            #    action state to disabled "Revoke Bus TX Session Grants", and forces confirmation
            #    again on the next benign request to target 0x10.
            client.trigger_action(action_key="agent.revoke_can_grants")
            _wait_until(
                lambda: any(
                    "revoked bus tx session grants" in str(t.get("text", "")).lower()
                    for t in client.get_state().get("toasts", [])
                ),
                description="Revoked bus TX session grants toast",
            )
            client.trigger_action(action_key="agent.chat_dock")
            _wait_until(
                lambda: (
                    (act := _get_action_state(client, "agent.revoke_can_grants"))["text"]
                    == "Revoke Bus TX Session Grants"
                    and act["enabled"] is False
                ),
                timeout=6.0,
                description="Revoke Bus TX Session Grants reset to disabled without count",
            )
            client.trigger_action(action_key="agent.chat_dock")

            post_revoke_raw, post_revoke_dlg = _call_with_confirm_dialog(
                mcp,
                client,
                "send_kline_request",
                {
                    "session_id": kline_sid,
                    "payload_hex": "3E",
                    "rationale": "Verify K-Line target 0x10 re-prompts after grant revoke",
                },
                button_ui_id="dialog.can_confirm.approve_once_btn",
            )
            assert "Confirm Bus Transmit" in post_revoke_dlg["title"]
            post_revoke_res = _parse_mcp_payload(post_revoke_raw)
            assert post_revoke_res["results"][0]["responses"][0]["payload_hex"] == "7E"

            # 8. Adapter exclusivity:
            #    (a) Opening a second K-Line session on the same (provider, channel) is rejected.
            dup_kline = mcp.call_tool(
                "control_bus_connection",
                {
                    "action": "open",
                    "bus_type": "kline",
                    "provider": "e2e-virtual-kline",
                    "interface": "kline",
                    "channel": ecu.address,
                    "baudrate": 10400,
                    "listen_only": True,
                    "init_mode": "none",
                },
            )
            assert dup_kline.get("isError") is True, dup_kline
            dup_err = _tool_error_text(dup_kline).lower()
            assert any(tok in dup_err for tok in ("already", "busy", "in use", "k-line")), dup_err

            #    (b) Connecting/disconnecting a distinct CAN transport provider leaves the
            #        independent K-Line session active.
            _parse_mcp_payload(mcp.call_tool("control_can_connection", {"action": "connect"}))
            _parse_mcp_payload(mcp.call_tool("control_can_connection", {"action": "disconnect"}))
            _wait_until(
                lambda: (
                    _parse_mcp_payload(
                        mcp.call_tool("get_dashboard_state", {"section": "connection"})
                    )
                    .get("connection", {})
                    .get("source_state")
                    != "connected"
                    and (st := client.get_state())["retiring_live_workers"] == 0
                    and st["live_bus_active"] is False
                ),
                timeout=10.0,
                description="distinct CAN transport disconnected and live worker retired",
            )
            after_can_stop = _parse_mcp_payload(
                mcp.call_tool("monitor_bus", {"bus_type": "kline", "mode": "status"})
            )
            assert after_can_stop["active_count"] == 1

            # Running an exclusive ECU Tools operation acquires bus_exclusive and drains
            # external raw K-Line bus sessions.
            client.trigger_action(ui_id="menu.tools.ecu_tools")
            client.wait_for_dialog(ui_id="dialog.ecu_tools", modal=False)
            client.select_combo({"ui_id": "dialog.ecu_tools.session"}, text="E2E Virtual ECU (UDS)")
            _wait_until(
                lambda: bool(
                    client.get_widget_info({"ui_id": "dialog.ecu_tools.info_btn"}).get("enabled")
                ),
                description="EcuToolsDialog Read ECU Info button enabled",
            )
            client.click({"ui_id": "dialog.ecu_tools.info_btn"}, async_dispatch=True)
            client.wait_for_modal(class_name="QMessageBox")
            conflict_info = client.dialog_action("info")
            conflict_text = str(conflict_info.get("dialog", {}).get("text", "")).lower()
            assert "k-line" in conflict_text or "bus" in conflict_text, conflict_info
            client.dialog_action("button", button="Yes")
            client.wait_for_no_modal()
            _wait_until(
                lambda: (
                    _parse_mcp_payload(
                        mcp.call_tool("monitor_bus", {"bus_type": "kline", "mode": "status"})
                    ).get("active_count")
                    == 0
                ),
                timeout=15.0,
                description="exclusive ECU Tools operation drained external K-Line session",
            )
            client.dialog_action("reject", locator={"ui_id": "dialog.ecu_tools"})
            client.wait_for_dialog_closed(ui_id="dialog.ecu_tools")
        finally:
            _dismiss_all_dialogs(session)


def _open_agent_chat(session: StudioSession) -> None:
    client = session.client
    state = client.wait_for_state(
        lambda s: bool(s.get("agent_plugin_ready")) and bool(s.get("mcp_running")),
        timeout=15.0,
        description="agent plugin and MCP server ready",
    )
    if not bool((state.get("dock_states") or {}).get("agent_chat", {}).get("visible")):
        toggle_query = client.query({"ui_id": "agent.btn.toggle"}, limit=1)
        if int(toggle_query.get("count", 0)) > 0:
            client.click({"ui_id": "agent.btn.toggle"})
        else:
            client.trigger_action(action_key="agent.chat_dock")
        client.wait_for_state(
            lambda s: bool((s.get("dock_states") or {}).get("agent_chat", {}).get("visible")),
            timeout=10.0,
            description="agent_chat dock visible",
        )
    client.wait_for({"ui_id": "dock.agent_chat.prompt_edit"})
    client.wait_for({"ui_id": "dock.agent_chat.send_btn"})


def _is_chat_idle(client: BridgeClient) -> bool:
    info = client.get_widget_info({"ui_id": "dock.agent_chat.send_btn"})
    props = info.get("properties")
    return not (isinstance(props, dict) and props.get("busy") == "true")


def _send_prompt(session: StudioSession, text: str) -> None:
    client = session.client
    _wait_until(
        lambda: _is_chat_idle(client),
        timeout=15.0,
        description="chat dock idle before sending prompt",
    )
    client.set_text({"ui_id": "dock.agent_chat.prompt_edit"}, text)
    client.click({"ui_id": "dock.agent_chat.send_btn"})


def _assert_buttons_fit_inside_card(
    client: BridgeClient,
    card_ui_id: str,
    button_ui_ids: tuple[str, ...],
) -> list[dict[str, Any]]:
    dock_geo = client.get_widget_info({"ui_id": "dock.agent_chat"})["global_geometry"]
    card_geo = client.get_widget_info({"ui_id": card_ui_id})["global_geometry"]
    assert card_geo["x"] >= dock_geo["x"] - 1 and (
        card_geo["x"] + card_geo["w"] <= dock_geo["x"] + dock_geo["w"] + 2
    ), f"Card {card_ui_id} overflows dock.agent_chat horizontally: card={card_geo}, dock={dock_geo}"

    geos = [client.get_widget_info({"ui_id": uid})["global_geometry"] for uid in button_ui_ids]
    card_right = card_geo["x"] + card_geo["w"]
    card_bottom = card_geo["y"] + card_geo["h"]
    for uid, geo in zip(button_ui_ids, geos, strict=True):
        assert geo["w"] > 20 and geo["h"] >= 20, f"Collapsed button {uid}: {geo}"
        assert geo["x"] >= card_geo["x"] - 1 and geo["x"] + geo["w"] <= card_right + 2, (
            f"Button {uid} overflows card horizontally: btn={geo}, card={card_geo}"
        )
        assert geo["y"] >= card_geo["y"] - 1 and geo["y"] + geo["h"] <= card_bottom + 2, (
            f"Button {uid} overflows card vertically: btn={geo}, card={card_geo}"
        )
    # Pairwise non-overlap check.
    for i in range(len(geos)):
        for j in range(i + 1, len(geos)):
            a, b = geos[i], geos[j]
            x_ov = a["x"] < b["x"] + b["w"] - 1 and b["x"] < a["x"] + a["w"] - 1
            y_ov = a["y"] < b["y"] + b["h"] - 1 and b["y"] < a["y"] + a["h"] - 1
            assert not (x_ov and y_ov), (
                f"Buttons overlap: {button_ui_ids[i]}={a} vs {button_ui_ids[j]}={b}"
            )
    return geos


def test_agent_chat_compact_bar_and_inline_cards_narrow_dock_dark_and_day(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify ElidedPushButton quick-attach bar and AdaptiveActionLayout cards at 300px width."""
    cli_log_path = tmp_path / "cli_cards.jsonl"
    wrapper = create_mock_cli_wrapper(tmp_path / "bin", name="antigravity")

    with VirtualEcuProcess(broadcast_hz=5.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                _CLI_LOG_ENV: str(cli_log_path),
                _ECU_ADDR_ENV: ecu.address,
            },
            settings_overrides={
                "theme": "dark",
                "ui_scale": 1.25,
                "dock_widths": {"agent_chat": 300},
                "agent": {
                    "enabled": True,
                    "mcp_port": 0,
                    "engine": "antigravity",
                    "cli_path": str(wrapper),
                    "cli_paths": {"antigravity": str(wrapper)},
                    "permission_mode": "ask",
                },
            },
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            client.set_window_size(1200, 800)
            _open_agent_chat(session)
            client.process_events(rounds=4)

            # 1. Compact quick-attach bar (Pick/Replay/ROM/Shot/File) fits cleanly at 300px/125%.
            quick_ids = (
                "dock.agent_chat.pick_btn",
                "dock.agent_chat.add_replay_btn",
                "dock.agent_chat.add_rom_btn",
                "dock.agent_chat.add_shot_btn",
                "dock.agent_chat.add_file_btn",
            )
            dock_geo = client.get_widget_info({"ui_id": "dock.agent_chat"})["global_geometry"]
            quick_geos: list[dict[str, int]] = []
            for uid in quick_ids:
                info = client.get_widget_info({"ui_id": uid})
                assert "is_elided" in info and "displayed_text" in info, (
                    f"Expected ElidedPushButton metadata on {uid}: {info!r}"
                )
                quick_geos.append(info["global_geometry"])
            for idx in range(len(quick_geos) - 1):
                cur, nxt = quick_geos[idx], quick_geos[idx + 1]
                assert cur["x"] + cur["w"] <= nxt["x"] + 1, (
                    f"Quick-attach overlap: {quick_ids[idx]}={cur} vs {quick_ids[idx + 1]}={nxt}"
                )
            assert quick_geos[-1]["x"] + quick_geos[-1]["w"] <= dock_geo["x"] + dock_geo["w"] + 2

            # 2. Inline ToolPermissionCard at narrow dock: WrappedTextBlock + non-overlapping grid.
            _send_prompt(
                session,
                f"Verify narrow permission card {PERMISSION_TRIGGER} "
                "path=/very/long/unbroken/calibration_directory/sub_target/table_checksum_file.bin",
            )
            client.wait_for({"ui_id": "agent.card.tool_permission"}, timeout=15.0)
            perm_buttons = (
                "agent.card.tool_permission.deny_btn",
                "agent.card.tool_permission.allow_once_btn",
                "agent.card.tool_permission.allow_scope_btn",
                "agent.card.tool_permission.allow_all_btn",
            )
            _assert_buttons_fit_inside_card(client, "agent.card.tool_permission", perm_buttons)
            wrapped_blocks = client.query(
                {
                    "class_name": "WrappedTextBlock",
                    "within": {"ui_id": "agent.card.tool_permission"},
                }
            ).get("matches", [])
            assert len(wrapped_blocks) >= 1
            client.click({"ui_id": "agent.card.tool_permission.deny_btn"})
            client.wait_gone({"ui_id": "agent.card.tool_permission"})

            # Wait for turn to finish before next card.
            _wait_until(
                lambda: _is_chat_idle(client),
                timeout=15.0,
                description="permission turn completed",
            )

            # 3. Inline K-Line CanTxConfirmCard in Day theme at narrow dock:
            #    "Confirm Bus Transmit" header, "Allow Targets (Session)", zero overflow.
            _parse_mcp_payload(mcp.call_tool("update_ui_settings", {"theme": "day"}))
            client.wait_for_state(lambda s: s.get("theme") == "day", description="day theme active")

            kline_directive = format_mcp_directive(
                "control_bus_connection",
                {
                    "action": "open",
                    "bus_type": "kline",
                    "provider": "e2e-virtual-kline",
                    "interface": "kline",
                    "channel": ecu.address,
                    "listen_only": False,
                    "init_mode": "fast_init",
                    "target_address": "0x10",
                    "rationale": "Narrow Day card check",
                },
            )
            _send_prompt(session, f"Open K-Line session {kline_directive}")
            client.wait_for({"ui_id": "agent.card.can_confirm"}, timeout=15.0)
            can_buttons = (
                "agent.card.can_confirm.deny_btn",
                "agent.card.can_confirm.approve_once_btn",
                "agent.card.can_confirm.approve_session_btn",
            )
            _assert_buttons_fit_inside_card(client, "agent.card.can_confirm", can_buttons)
            card_labels = client.query(
                {"class_name": "QLabel", "within": {"ui_id": "agent.card.can_confirm"}}
            ).get("matches", [])
            card_header_text = " ".join(str(lbl.get("text", "")) for lbl in card_labels)
            assert "Confirm Bus Transmit" in card_header_text, card_labels
            sess_btn_info = client.get_widget_info(
                {"ui_id": "agent.card.can_confirm.approve_session_btn"}
            )
            sess_btn_text = str(sess_btn_info.get("text", ""))
            assert "Targets" in sess_btn_text, (
                f"Expected K-Line Targets label, got {sess_btn_text!r}"
            )
            assert sess_btn_info.get("enabled") is False, sess_btn_info
            client.click({"ui_id": "agent.card.can_confirm.deny_btn"})
            client.wait_gone({"ui_id": "agent.card.can_confirm"})
            _wait_until(
                lambda: _is_chat_idle(client),
                timeout=15.0,
                description="kline confirm turn completed",
            )

            # 4. Inline QuestionCard at narrow dock in Day theme: BoundedFitScrollArea + buttons.
            _send_prompt(session, f"Ask long narrow question {QUESTION_LONG_TRIGGER}")
            client.wait_for({"ui_id": "agent.card.question"}, timeout=15.0)
            _assert_buttons_fit_inside_card(
                client,
                "agent.card.question",
                ("agent.card.question.cancel_btn", "agent.card.question.submit_btn"),
            )
            scroll_areas = client.query(
                {"class_name": "QScrollArea", "within": {"ui_id": "agent.card.question"}}
            ).get("matches", [])
            assert scroll_areas, "Expected BoundedFitScrollArea inside QuestionCard"
            client.click({"ui_id": "agent.card.question.cancel_btn"})
            client.wait_gone({"ui_id": "agent.card.question"})
            _wait_until(
                lambda: _is_chat_idle(client),
                timeout=15.0,
                description="question cancel turn completed",
            )
        finally:
            _dismiss_all_dialogs(session)
