"""Out-of-process E2E tests for Plugin API v1.1: Service Actions, Data Pack assets,
target-scoped DTC diagnostics, and BitwiseSwitch bit-level search/compare highlight.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import time
import zipfile
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from harness.bridge_client import BridgeError
from lab.virtual_ecu import VirtualEcuProcess, build_synthetic_dbc_text
from lab.virtual_ecu.rom_fixture import (
    SYNTH_CHECKSUM_FIELD_ADDR,
    SYNTH_ROM_ID,
    build_synthetic_rom_image,
    compute_sum16_be,
)
from suites._search_helpers import commit_dock_search

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient
    from harness.mcp_client import McpHttpClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ROOT = _ECU_PACK_DIR / "nulz_e2e_ecu_pack"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"
_DBC_RPM_KEY = "dbc:telemetryframe.engine_rpm"
_DBC_COOLANT_KEY = "dbc:telemetryframe.coolant_temp"
_DTC_MONITOR_FLAGS_ADDR = 632
_DARK_CYAN_MATCH_STYLE = (
    "font-size: 11px; border: none; background: transparent; color: #69a9ed; font-weight: 700;"
)
_SVC_ACTION_IDLE = "e2e.idle_rpm_trim"
_SVC_ACTION_RELEARN = "e2e.throttle_relearn"
_SVC_ACTION_FAULT = "e2e.fault_injection_routine"
_PARAM_COMBO_LOC: dict[str, Any] = {
    "within": {"within": {"ui_id": "dialog.service_functions"}, "class_name": "QScrollArea"},
    "class_name": "QComboBox",
}
_PARAM_SPIN_LOC: dict[str, Any] = {
    "within": {"ui_id": "dialog.service_functions"},
    "class_name": "QSpinBox",
}
_SVC_CLOSE_BTN_LOC: dict[str, Any] = {
    "within": {"ui_id": "dialog.service_functions"},
    "class_name": "QPushButton",
    "text": "Close",
}


def _parse_tool_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def _tool_error_text(result: dict[str, Any]) -> str:
    assert result.get("isError"), f"Expected MCP tool error, got success: {result!r}"
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text", ""))
    return str(result)


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.1,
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


def _wait_for_toast(session: StudioSession, substring: str, *, timeout: float = 10.0) -> None:
    session.client.wait_for_state(
        lambda s: any(substring in str(t.get("text", "")) for t in s.get("toasts", ())),
        timeout=timeout,
        description=f"toast containing {substring!r}",
    )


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


def _open_file_via_menu(
    session: StudioSession,
    menu_ui_id: str,
    file_path: Path,
    *,
    toast_substring: str | None = None,
) -> None:
    client = session.client
    client.trigger_action(ui_id=menu_ui_id, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog")
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_no_modal()
    if toast_substring is not None:
        _wait_for_toast(session, toast_substring)


def _read_audit_events(audit_path: Path) -> list[dict[str, Any]]:
    if not audit_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw_line in audit_path.read_text(encoding="utf-8").splitlines(keepends=True):
        if not raw_line.endswith("\n"):
            continue
        if line := raw_line.strip():
            events.append(json.loads(line))
    return events


def _count_audit(audit_path: Path, event: str, action_id: str) -> int:
    return sum(
        1
        for entry in _read_audit_events(audit_path)
        if entry.get("event") == event and entry.get("action_id") == action_id
    )


def _read_table_rows(client: BridgeClient, ui_id: str, col_count: int) -> list[list[str]]:
    for attempt in range(3):
        row_count = int(client.get_widget_info({"ui_id": ui_id}).get("count") or 0)
        try:
            return [
                [
                    str(
                        client.select_list_item({"ui_id": ui_id}, row=r, column=c, click=False).get(
                            "text", ""
                        )
                    )
                    for c in range(col_count)
                ]
                for r in range(row_count)
            ]
        except BridgeError:
            if attempt == 2:
                raise
            time.sleep(0.05)
    return []


def _read_kv_table(client: BridgeClient, ui_id: str) -> dict[str, str]:
    return {row[0]: row[1] for row in _read_table_rows(client, ui_id, 2)}


def _svc_status_text(client: BridgeClient) -> str:
    return str(client.get_widget_info({"ui_id": "dialog.service_functions.status"}).get("text", ""))


def _svc_btn_enabled(client: BridgeClient, suffix: str) -> bool:
    return bool(
        client.get_widget_info({"ui_id": f"dialog.service_functions.{suffix}"}).get("enabled")
    )


def _dtc_text(client: BridgeClient, suffix: str) -> str:
    return str(client.get_widget_info({"ui_id": f"dialog.dtc.{suffix}"}).get("text", ""))


def _dtc_enabled(client: BridgeClient, suffix: str) -> bool:
    return bool(client.get_widget_info({"ui_id": f"dialog.dtc.{suffix}"}).get("enabled"))


def _wait_svc_idle(client: BridgeClient, *, timeout: float = 15.0) -> None:
    _wait_until(
        lambda: _svc_btn_enabled(client, "check_btn"),
        timeout=timeout,
        description="ServiceFunctionsDialog idle (check_btn re-enabled)",
    )


def _select_svc_action(client: BridgeClient, name_substring: str) -> None:
    loc = {"ui_id": "dialog.service_functions.action_list"}
    deadline = time.monotonic() + 10.0
    while True:
        if _svc_btn_enabled(client, "action_list"):
            res = client.select_list_item(loc, text_contains=name_substring, click=True)
            client.process_events(rounds=2)
            idx = res.get("index")
            if idx is not None and client.get_widget_info(loc).get("current_index") == idx:
                return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out selecting service action {name_substring!r}")
        time.sleep(0.05)


def _click_svc_btn_until(
    client: BridgeClient,
    suffix: str,
    predicate: Callable[[], bool],
    *,
    description: str,
    timeout: float = 12.0,
    retry_interval: float = 0.25,
) -> None:
    """Click an idle-gated ServiceFunctionsDialog button, retrying across 600ms poll ticks."""
    btn_loc = {"ui_id": f"dialog.service_functions.{suffix}"}
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        if not _svc_btn_enabled(client, suffix):
            time.sleep(0.05)
            continue
        client.click(btn_loc)
        step_end = min(deadline, time.monotonic() + retry_interval)
        while time.monotonic() < step_end:
            if predicate():
                return
            time.sleep(0.05)


def _qmessagebox_id(modal: Any) -> tuple[str, str]:
    return (
        (str(modal.get("title", "") or ""), str(modal.get("text", "") or ""))
        if isinstance(modal, dict)
        else ("", "")
    )


def _click_with_confirm_modal(
    client: BridgeClient,
    btn_ui_id: str,
    *,
    button: str | tuple[str, ...],
    return_modal_id: str | None = "dialog.service_functions",
    timeout: float = 12.0,
) -> list[str]:
    btn_loc, steps, deadline = (
        {"ui_id": btn_ui_id},
        (button,) if isinstance(button, str) else button,
        time.monotonic() + timeout,
    )
    modal: Any = None
    while not (
        isinstance(modal := client.get_state().get("active_modal"), dict)
        and modal.get("class") == "QMessageBox"
    ):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for QMessageBox from {btn_ui_id!r}: {modal!r}")
        if not bool(client.get_widget_info(btn_loc).get("enabled")):
            time.sleep(0.05)
            continue
        client.click(btn_loc, async_dispatch=True)
        step_end = min(deadline, time.monotonic() + 0.35)
        while time.monotonic() < step_end:
            modal = client.get_state().get("active_modal")
            if isinstance(modal, dict) and modal.get("class") == "QMessageBox":
                break
            time.sleep(0.05)
    identities = [_qmessagebox_id(modal)]
    client.dialog_action("button", button=steps[0])
    for next_btn in steps[1:]:
        prev_id = identities[-1]
        state = client.wait_for_state(
            lambda s, prev=prev_id: (
                isinstance(m := s.get("active_modal"), dict)
                and m.get("class") == "QMessageBox"
                and _qmessagebox_id(m) != prev
            ),
            timeout=timeout,
            description=f"follow-up QMessageBox after {prev_id!r}",
        )
        identities.append(_qmessagebox_id(state["active_modal"]))
        client.dialog_action("button", button=next_btn)
    if return_modal_id is not None:
        client.wait_for_no_modal()
        client.wait_for_dialog(ui_id=return_modal_id)
    return ["\n".join(p for p in pair if p) for pair in identities]


def _call_with_can_confirm(
    mcp: McpHttpClient,
    client: BridgeClient,
    tool: str,
    arguments: dict[str, Any],
    *,
    button_ui_id: str,
) -> dict[str, Any]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(mcp.call_tool, tool, arguments)
        deadline = time.monotonic() + 15.0
        while True:
            if future.done():
                raise AssertionError(
                    f"{tool} completed without opening dialog.can_confirm: {future.result()!r}"
                )
            modal = client.get_state().get("active_modal")
            if isinstance(modal, dict) and modal.get("ui_id") == "dialog.can_confirm":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for dialog.can_confirm during {tool}; last_modal={modal!r}"
                )
            time.sleep(0.05)
        client.click({"ui_id": button_ui_id})
        client.wait_for_no_modal(timeout=10.0)
        return future.result(timeout=20.0)


def _find_card_id(client: BridgeClient, title_contains: str) -> str:
    matches = client.query({"ui_id_prefix": "card."}, limit=200).get("matches", [])
    needle = title_contains.lower()
    for match in matches:
        uid = str(match.get("ui_id", ""))
        if uid.endswith(".title") and needle in str(match.get("text", "")).lower():
            return uid.removeprefix("card.").removesuffix(".title")
    raise AssertionError(f"Could not find card title containing {title_contains!r}: {matches!r}")


def _select_view_mode_via_btn(client: BridgeClient, btn_ui_id: str, action_text: str) -> None:
    client.click({"ui_id": btn_ui_id}, async_dispatch=True)
    client.wait_for_state(
        lambda s: s.get("active_popup") is not None,
        description=f"view mode popup for {btn_ui_id}",
    )
    client.trigger_action(text=action_text)
    client.wait_for_state(
        lambda s: s.get("active_popup") is None,
        description=f"view mode popup closed after {action_text!r}",
    )


def _run_studio_python(
    studio_dir: Path,
    studio_python: Path,
    script: str,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    env["PYTHONPATH"] = os.pathsep.join([str(studio_dir), str(REPO_ROOT), *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python subprocess failed (code={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


def _build_compare_rom_with_flipped_o2_bit() -> bytes:
    buf = bytearray(build_synthetic_rom_image())
    # Clear bit 1 ("O2 Rear Heater Monitor") at address 632.
    buf[_DTC_MONITOR_FLAGS_ADDR] = buf[_DTC_MONITOR_FLAGS_ADDR] & ~0x02
    checksum = compute_sum16_be(buf, 0x0000, SYNTH_CHECKSUM_FIELD_ADDR)
    buf[SYNTH_CHECKSUM_FIELD_ADDR : SYNTH_CHECKSUM_FIELD_ADDR + 2] = checksum.to_bytes(2, "big")
    return bytes(buf)


def _wait_for_dbc_telemetry(
    mcp: McpHttpClient,
    *,
    expected_rpm: float,
    expected_coolant: float,
    timeout: float = 12.0,
) -> None:
    def _matches() -> bool:
        vals = _parse_tool_payload(
            mcp.call_tool("get_live_snapshot", {"channels": [_DBC_RPM_KEY, _DBC_COOLANT_KEY]})
        ).get("values", {})
        rpm = vals.get(_DBC_RPM_KEY)
        ect = vals.get(_DBC_COOLANT_KEY)
        return (
            isinstance(rpm, (int, float))
            and isinstance(ect, (int, float))
            and abs(float(rpm) - expected_rpm) < 50.0
            and abs(float(ect) - expected_coolant) < 3.0
        )

    _wait_until(
        _matches,
        timeout=timeout,
        description=f"DBC telemetry rpm~={expected_rpm}, coolant~={expected_coolant}",
    )


def _wait_bus_not_busy(mcp: McpHttpClient, *, timeout: float = 10.0) -> None:
    _wait_until(
        lambda: (
            not bool(
                _parse_tool_payload(mcp.call_tool("list_diagnostic_targets"))["adapter"][
                    "live_bus_busy"
                ]
            )
        ),
        timeout=timeout,
        description="adapter idle (live_bus_busy=False)",
    )


def test_service_functions_dialog_unconfigured_adapter_fails_closed(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
        settings_overrides={
            "connection": {
                "provider_id": "e2e-virtual-can",
                "interface": "virtual-can",
                "channel": "",
                "listen_only": True,
            }
        },
    )
    client = session.client
    try:
        client.trigger_action(ui_id="menu.tools.service_functions", async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.service_functions", modal=False)

        action_count = client.get_widget_info({"ui_id": "dialog.service_functions.action_list"})[
            "count"
        ]
        assert action_count == 3

        _select_svc_action(client, "Fault Injection Routine")
        client.select_combo(_PARAM_COMBO_LOC, data="oneshot_ok")
        client.click({"ui_id": "dialog.service_functions.start_btn"})

        _wait_until(
            lambda: "address not configured" in _svc_status_text(client).lower(),
            timeout=10.0,
            description="unconfigured channel fail-closed message in ServiceFunctionsDialog",
        )
        _wait_svc_idle(client)
        assert not _svc_btn_enabled(client, "stop_btn")

        client.click(_SVC_CLOSE_BTN_LOC)
        client.wait_for_dialog_closed(ui_id="dialog.service_functions")
    finally:
        _dismiss_active_modal_if_any(session)


def test_service_functions_dialog_full_lifecycle_safety_and_cleanup(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dbc_path = tmp_path / "synth_svc.dbc"
    dbc_path.write_text(build_synthetic_dbc_text(), encoding="utf-8")
    audit_path = tmp_path / "service_actions_audit.jsonl"

    with VirtualEcuProcess(broadcast_hz=25.0) as ecu, ecu.control_client() as ctrl:
        # Start with telemetry violating Idle RPM Trim preconditions (RPM > 3000, Coolant < 60).
        ctrl.set_telemetry(rpm=3600.0, coolant_c=45.0)
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_SERVICE_AUDIT_PATH": str(audit_path),
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            _open_file_via_menu(
                session,
                "menu.dbc.load_file",
                dbc_path,
                toast_substring=f"Loaded DBC {dbc_path.name}",
            )
            client.click({"ui_id": "shell.btn.connect"})
            _wait_for_dbc_telemetry(mcp, expected_rpm=3600.0, expected_coolant=45.0)

            # 1. Open dialog while live CAN stream is active -> Live Bus Busy decline & accept.
            client.trigger_action(ui_id="menu.tools.service_functions", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.service_functions", modal=False)
            _select_svc_action(client, "Idle RPM Trim Override")

            _click_with_confirm_modal(client, "dialog.service_functions.check_btn", button="Cancel")
            assert "cancelled" in _svc_status_text(client).lower()

            _click_with_confirm_modal(client, "dialog.service_functions.check_btn", button="Yes")
            _wait_until(
                lambda: "preconditions blocked" in _svc_status_text(client).lower(),
                timeout=12.0,
                description="preconditions blocked status for out-of-range RPM/coolant",
            )
            _wait_svc_idle(client)
            pre_rows = _read_table_rows(client, "dialog.service_functions.preconditions", 3)
            assert len(pre_rows) == 2
            assert all(row[0] == "BLOCKED" for row in pre_rows), pre_rows

            # Attempting to start while preconditions fail must block without starting.
            client.click({"ui_id": "dialog.service_functions.start_btn"})
            _wait_until(
                lambda: "preconditions not met" in _svc_status_text(client).lower(),
                timeout=10.0,
                description="start blocked by failing preconditions",
            )
            _wait_svc_idle(client)
            assert not _svc_btn_enabled(client, "stop_btn")
            assert _read_audit_events(audit_path) == []

            # 2. Recover ECU telemetry to valid precondition bounds (RPM <= 3000, Coolant >= 60).
            client.click(_SVC_CLOSE_BTN_LOC)
            client.wait_for_dialog_closed(ui_id="dialog.service_functions")

            ctrl.set_telemetry(rpm=2200.0, coolant_c=85.0)
            client.click({"ui_id": "shell.btn.connect"})
            _wait_for_dbc_telemetry(mcp, expected_rpm=2200.0, expected_coolant=85.0)
            disc = _parse_tool_payload(
                mcp.call_tool("control_can_connection", {"action": "disconnect"})
            )
            assert disc["connected"] is False
            _wait_bus_not_busy(mcp)

            # 3. Reopen dialog -> preconditions PASS -> start safe parametrized action.
            client.trigger_action(ui_id="menu.tools.service_functions", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.service_functions", modal=False)
            _select_svc_action(client, "Idle RPM Trim Override")

            client.click({"ui_id": "dialog.service_functions.check_btn"})
            _wait_until(
                lambda: "preconditions passed" in _svc_status_text(client).lower(),
                timeout=10.0,
                description="preconditions passed after telemetry recovery",
            )
            _wait_svc_idle(client)
            pass_rows = _read_table_rows(client, "dialog.service_functions.preconditions", 3)
            assert len(pass_rows) == 2
            assert all(row[0] == "PASS" for row in pass_rows), pass_rows

            client.click({"ui_id": "dialog.service_functions.start_btn"})
            _wait_until(
                lambda: _svc_btn_enabled(client, "stop_btn"),
                timeout=10.0,
                description="Idle RPM Trim Override started (stop_btn enabled)",
            )
            assert _svc_btn_enabled(client, "update_btn")
            assert _svc_btn_enabled(client, "poll_btn")

            # Live polling updates values table and keepalive sends TesterPresent ticks.
            def _poll_and_keepalive_ready() -> bool:
                vals = _read_kv_table(client, "dialog.service_functions.values")
                return (
                    int(vals.get("poll_count", "0")) >= 1
                    and _count_audit(audit_path, "keepalive", _SVC_ACTION_IDLE) >= 1
                )

            _wait_until(
                _poll_and_keepalive_ready,
                timeout=10.0,
                description="live polling updates and keepalive ticks recorded",
            )

            # Update parameter while running (QSpinBox up steps 150 -> 175).
            _wait_svc_idle(client)
            assert client.get_widget_info(_PARAM_SPIN_LOC).get("value") == 150
            kp = client.key_press("up", locator=_PARAM_SPIN_LOC)
            assert kp.get("widget", {}).get("value") == 175
            _click_svc_btn_until(
                client,
                "update_btn",
                lambda: (
                    _read_kv_table(client, "dialog.service_functions.values").get("rpm_offset")
                    == "175"
                ),
                description="updated rpm_offset=175 reflected in values table",
            )

            # 4. bus_exclusive_active blocks competing MCP CAN TX, diagnostics, and shell controls.
            tx_blocked = mcp.call_tool(
                "send_can_frames",
                {
                    "frames": [{"can_id": "0x321", "data_hex": "01020304"}],
                    "rationale": "Must be blocked while service function is active",
                },
            )
            assert "service function" in _tool_error_text(tx_blocked).lower()

            dtc_blocked = mcp.call_tool("read_dtcs", {"target_id": "e2e.uds.ecu"})
            assert "service function" in _tool_error_text(dtc_blocked).lower()

            targets_busy = _parse_tool_payload(mcp.call_tool("list_diagnostic_targets"))
            assert targets_busy["adapter"]["live_bus_busy"] is True
            assert "service function" in targets_busy["adapter"]["live_bus_busy_reason"].lower()

            connect_info = client.get_widget_info({"ui_id": "shell.btn.connect", "scope": "window"})
            assert connect_info.get("enabled") is False

            # 5. Competing action blocked by bus_exclusive_active; retry on 200ms keepalive ticks.
            _select_svc_action(client, "Throttle Body Relearn")
            excl, status_low = "exclusive bus operation", ""
            for _ in range(6):
                modals = _click_with_confirm_modal(
                    client, "dialog.service_functions.start_btn", button="Yes", return_modal_id=None
                )
                status_low = _svc_status_text(client).lower()
                client.wait_for_no_modal()
                assert all("live bus busy" not in m.lower() for m in modals), modals
                if excl in status_low or excl in (status_low := _svc_status_text(client).lower()):
                    break
                assert _SVC_ACTION_IDLE in status_low or "keepalive" in status_low, status_low
            assert excl in status_low, f"status={status_low!r}"
            client.wait_for_dialog(ui_id="dialog.service_functions")
            assert not _svc_btn_enabled(client, "stop_btn")
            assert _count_audit(audit_path, "start", _SVC_ACTION_RELEARN) == 0

            # Stop Idle RPM Trim Override cleanly -> releases bus_exclusive_active.
            _select_svc_action(client, "Idle RPM Trim Override")
            _click_svc_btn_until(
                client,
                "stop_btn",
                lambda: (
                    not _svc_btn_enabled(client, "stop_btn")
                    and _svc_btn_enabled(client, "start_btn")
                ),
                description="Idle RPM Trim Override stopped cleanly",
            )
            _wait_bus_not_busy(mcp)

            # 6. requires_confirmation=True + commits_nvm=True: decline, accept, update, safe close.
            _select_svc_action(client, "Throttle Body Relearn")
            _click_with_confirm_modal(client, "dialog.service_functions.start_btn", button="Cancel")
            assert not _svc_btn_enabled(client, "stop_btn")
            assert _count_audit(audit_path, "start", _SVC_ACTION_RELEARN) == 0

            _click_with_confirm_modal(client, "dialog.service_functions.start_btn", button="Yes")
            _wait_until(
                lambda: _svc_btn_enabled(client, "stop_btn"),
                timeout=10.0,
                description="Throttle Body Relearn active after accepting confirmation",
            )

            # commits_nvm=True update confirmation: decline then accept.
            client.select_combo(_PARAM_COMBO_LOC, data="full")
            _click_with_confirm_modal(
                client, "dialog.service_functions.update_btn", button="Cancel"
            )
            assert _count_audit(audit_path, "update", _SVC_ACTION_RELEARN) == 0

            _click_with_confirm_modal(client, "dialog.service_functions.update_btn", button="Yes")
            _wait_until(
                lambda: (
                    _read_kv_table(client, "dialog.service_functions.values").get("mode") == "full"
                ),
                timeout=10.0,
                description="Throttle Body Relearn updated to mode='full'",
            )

            # Close dialog while action is running -> safe close teardown invokes stop_action.
            _wait_svc_idle(client)
            relearn_stops_before = _count_audit(audit_path, "stop", _SVC_ACTION_RELEARN)
            client.click(_SVC_CLOSE_BTN_LOC)
            client.wait_for_dialog_closed(ui_id="dialog.service_functions", timeout=15.0)
            assert _count_audit(audit_path, "stop", _SVC_ACTION_RELEARN) == relearn_stops_before + 1
            _wait_bus_not_busy(mcp)

            # 7. Reopen dialog and exercise error-path action + guaranteed stop_action cleanup.
            client.trigger_action(ui_id="menu.tools.service_functions", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.service_functions", modal=False)
            _select_svc_action(client, "Fault Injection Routine")

            fault_stops_0 = _count_audit(audit_path, "stop", _SVC_ACTION_FAULT)
            for mode, expect_text, expected_stops in (
                ("runtime_error", "simulated routine failure", fault_stops_0 + 1),
                ("nrc23", "not complete", fault_stops_0 + 2),
                ("oneshot_ok", "completed", fault_stops_0 + 2),
            ):
                client.select_combo(_PARAM_COMBO_LOC, data=mode)
                _click_svc_btn_until(
                    client,
                    "start_btn",
                    lambda expected=expect_text: expected in _svc_status_text(client).lower(),
                    description=f"Fault Injection mode {mode!r} status {expect_text!r}",
                )
                _wait_svc_idle(client)
                assert _count_audit(audit_path, "stop", _SVC_ACTION_FAULT) == expected_stops
            assert not _svc_btn_enabled(client, "stop_btn")

            client.click(_SVC_CLOSE_BTN_LOC)
            client.wait_for_dialog_closed(ui_id="dialog.service_functions")
            assert ctrl.get_stats()["stats"]["uds_requests"] >= 6
        finally:
            _dismiss_active_modal_if_any(session)


def test_service_action_runner_can_tx_gate_and_listen_only_over_virtual_ecu(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
) -> None:
    if studio_bin is not None:
        reason = "Direct ServiceActionRunner / CanTxGate probe requires source checkout"
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    with VirtualEcuProcess(broadcast_hz=0.0) as ecu:
        script = f"""
import json, sys, time
from pathlib import Path

from lab.virtual_ecu import VirtualEcuControlClient
from nulz.mcp.bridge import CanTxApprovalDecision, CanTxGate
from nulz.plugins.host import PluginHost
from nulz.protocols.uds import UdsProtocol
from nulz.rom.providers import default_format_registry
from nulz.service_actions import (
    ServiceActionConfirmationError,
    ServiceActionConflictError,
    ServiceActionRunner,
    ServiceActionSafetyError,
    build_can_tx_gate_adapter,
)
from nulz.transport.base import TransportConfig

ecu_addr = {ecu.address!r}
plugins_dir = Path({str(_ECU_PACK_DIR)!r})

host = PluginHost(rom_formats=default_format_registry())
recs = host.load_core(
    include_entry_points=False,
    plugin_dirs=(plugins_dir,),
    enabled_ids=({_ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {_ECU_PACK_ID!r} and r.state == "loaded" for r in recs)

can_prov = host.transports.get("e2e-virtual-can")
svc_prov = host.service_actions.get("e2e.service_actions")
assert can_prov is not None and svc_prov is not None
ctrl = VirtualEcuControlClient.from_addr(ecu_addr)

def _expect_raises(exc_type, fn, needle=""):
    try:
        fn()
    except exc_type as exc:
        if needle:
            assert needle in str(exc).lower(), str(exc)
        return
    raise AssertionError(f"Expected {{exc_type.__name__}}")

try:
    ctrl.reset()
    ctrl.clear_tx_log()
    ok_live = {{"engine_rpm": 2000.0, "coolant_temp": 85.0}}

    # 1. Listen-only session must fail closed with zero CAN TX frames.
    lo_conn = can_prov.open(
        TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=True)
    )
    try:
        lo_sess = UdsProtocol().create_session(lo_conn)
        lo_sess.open()
        _expect_raises(
            ServiceActionSafetyError,
            lambda: ServiceActionRunner(host.service_actions).start(
                lo_sess, {_SVC_ACTION_IDLE!r}, {{"rpm_offset": 100}}, live_values=ok_live
            ),
            "listen-only",
        )
        lo_sess.close()
    finally:
        lo_conn.close()
    assert ctrl.get_stats()["stats"]["can_rx_frames"] == 0

    # 2. Closed session fails closed; CanTxGate fail-closed & enforced on start + update.
    active_conn = can_prov.open(
        TransportConfig(interface="virtual-can", channel=ecu_addr, listen_only=False)
    )
    try:
        closed_sess = UdsProtocol().create_session(active_conn)
        _expect_raises(
            ServiceActionSafetyError,
            lambda: ServiceActionRunner(host.service_actions).start(
                closed_sess, {_SVC_ACTION_IDLE!r}, {{"rpm_offset": 100}}, live_values=ok_live
            ),
            "closed",
        )

        uds_sess = UdsProtocol().create_session(active_conn)
        uds_sess.open()
        runner_none = ServiceActionRunner(
            host.service_actions,
            tx_gate=build_can_tx_gate_adapter(CanTxGate(), None, interface="e2e-virtual-can"),
        )
        _expect_raises(
            ServiceActionSafetyError,
            lambda: runner_none.start(
                uds_sess, {_SVC_ACTION_IDLE!r}, {{"rpm_offset": 100}}, live_values=ok_live
            ),
        )

        seen_requests = []
        decisions = [
            CanTxApprovalDecision("approve_once", "allow start"),
            CanTxApprovalDecision("deny", "deny update"),
            CanTxApprovalDecision("approve_once", "allow update"),
            CanTxApprovalDecision("approve_once", "allow conflict check"),
            CanTxApprovalDecision("approve_once", "allow relearn"),
        ]

        def _confirmer(req):
            seen_requests.append(
                {{"action": req.action, "allow_session_grant": req.allow_session_grant}}
            )
            return decisions.pop(0)

        runner = ServiceActionRunner(
            host.service_actions,
            tx_gate=build_can_tx_gate_adapter(CanTxGate(), _confirmer, interface="e2e-virtual-can"),
        )
        res = runner.start(
            uds_sess,
            {_SVC_ACTION_IDLE!r},
            {{"rpm_offset": 125, "trim_gain": 1.1}},
            live_values=ok_live,
        )
        assert res.status == "running" and not res.completed
        assert seen_requests[0]["allow_session_grant"] is True

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if svc_prov.keepalive_counts.get({_SVC_ACTION_IDLE!r}, 0) >= 1:
                break
            time.sleep(0.05)
        assert svc_prov.keepalive_counts.get({_SVC_ACTION_IDLE!r}, 0) >= 1

        # CanTxGate denies update -> ServiceActionSafetyError; action stays active.
        _expect_raises(
            ServiceActionSafetyError,
            lambda: runner.update({_SVC_ACTION_IDLE!r}, {{"rpm_offset": 200, "trim_gain": 1.2}}),
            "deny update",
        )
        assert {_SVC_ACTION_IDLE!r} in runner.active_action_ids()

        upd = runner.update({_SVC_ACTION_IDLE!r}, {{"rpm_offset": 200, "trim_gain": 1.2}})
        assert upd.values["rpm_offset"] == 200

        # Mutually exclusive action in same mutex_group='idle_control' must raise conflict.
        _expect_raises(
            ServiceActionConflictError,
            lambda: runner.start(
                uds_sess, {_SVC_ACTION_RELEARN!r}, {{"mode": "standard"}}, confirmed=True
            ),
            "mutex group",
        )

        stops_before = svc_prov.stop_counts.get({_SVC_ACTION_IDLE!r}, 0)
        outcomes = runner.on_transport_disconnect()
        assert len(outcomes) == 1 and outcomes[0][0] == {_SVC_ACTION_IDLE!r}
        assert svc_prov.stop_counts.get({_SVC_ACTION_IDLE!r}, 0) == stops_before + 1
        assert not runner.has_active_actions()

        # Confirmed NVM action enforces confirmed=True and allow_session_grant=False.
        _expect_raises(
            ServiceActionConfirmationError,
            lambda: runner.start(
                uds_sess, {_SVC_ACTION_RELEARN!r}, {{"mode": "standard"}}, confirmed=False
            ),
        )

        res_relearn = runner.start(
            uds_sess, {_SVC_ACTION_RELEARN!r}, {{"mode": "standard"}}, confirmed=True
        )
        assert res_relearn.status == "running"
        assert seen_requests[-1]["allow_session_grant"] is False
        runner.stop_all(reason="test_done")
        uds_sess.close()
    finally:
        active_conn.close()
finally:
    ctrl.close()

print(json.dumps({{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
        data = _run_studio_python(studio_dir, studio_python, script)
        assert data["ok"] is True
        assert data["pyside6_imported"] is False


def test_data_pack_assets_dir_zip_and_security_validation(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        reason = "Direct DataPackManifest / verify_plugin_contract probe requires source checkout"
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    ecu_zip = tmp_path / "nulz_e2e_ecu_pack.zip"
    with zipfile.ZipFile(ecu_zip, "w") as zf:
        for file_path in sorted(_ECU_PACK_ROOT.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts:
                continue
            zf.write(file_path, file_path.relative_to(_ECU_PACK_ROOT).as_posix())

    script = f"""
import json, os, stat, sys, zipfile
from pathlib import Path

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginHost,
    load_data_pack_manifest,
    normalize_pack_rel_path,
    validate_plugin_data_pack,
    verify_plugin_contract,
)

ecu_dir = Path({str(_ECU_PACK_ROOT)!r})
ecu_plugins_dir = Path({str(_ECU_PACK_DIR)!r})
ecu_zip = Path({str(ecu_zip)!r})
work = Path({str(tmp_path)!r})

# 1. nulz_e2e_ecu_pack assets load identically from directory and .zip via PluginHost.
dir_pack = validate_plugin_data_pack(ecu_dir)
assert dir_pack is not None and not dir_pack.is_zip
assert dir_pack.asset_keys() == ("dtc_catalog", "notes")
dir_catalog = dir_pack.read_asset_json("dtc_catalog")
dir_notes = dir_pack.asset("notes").read_text()
assert "e2e.uds.ecu" in dir_catalog["targets"] and "e2e.uds.tcm" in dir_catalog["targets"]
assert "Virtual ECU Data Pack" in dir_notes

host_dir = PluginHost()
recs_dir = host_dir.load_core(
    include_entry_points=False,
    plugin_dirs=(ecu_plugins_dir,),
    enabled_ids=({_ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {_ECU_PACK_ID!r} and r.state == "loaded" for r in recs_dir)
plug_dir = host_dir.get_plugin({_ECU_PACK_ID!r})
assert plug_dir is not None and plug_dir.loaded_data_pack_keys == ("dtc_catalog", "notes")
host_dir_pack = host_dir.get_plugin_data_pack({_ECU_PACK_ID!r})
assert host_dir_pack is not None and host_dir_pack.read_asset_json("dtc_catalog") == dir_catalog
assert host_dir.unload_plugin({_ECU_PACK_ID!r}) is True

zip_pack = validate_plugin_data_pack(ecu_zip)
assert zip_pack is not None and zip_pack.is_zip is True
assert zip_pack.asset_keys() == ("dtc_catalog", "notes")
assert zip_pack.read_asset_json("dtc_catalog") == dir_catalog
assert zip_pack.asset("notes").read_text() == dir_notes

zip_dir = work / "zip_host_dir"
zip_dir.mkdir()
(zip_dir / "nulz.e2e.ecu_pack.zip").write_bytes(ecu_zip.read_bytes())
host_zip = PluginHost()
recs_zip = host_zip.load_core(
    include_entry_points=False,
    plugin_dirs=(zip_dir,),
    enabled_ids=({_ECU_PACK_ID!r},),
)
assert any(r.plugin_id == {_ECU_PACK_ID!r} and r.state == "loaded" for r in recs_zip), [
    (r.plugin_id, r.state, r.error) for r in recs_zip
]
host_zip_pack = host_zip.get_plugin_data_pack({_ECU_PACK_ID!r})
assert host_zip_pack is not None and host_zip_pack.is_zip is True
assert host_zip_pack.read_asset_json("dtc_catalog") == dir_catalog
assert host_zip.unload_plugin({_ECU_PACK_ID!r}) is True

# 2. Pure-SDK v1.1 data-pack plugin passes verify_plugin_contract() from dir and .zip.
pure_dir = work / "pure_v11_pack"
(pure_dir / "data" / "assets").mkdir(parents=True)
(pure_dir / "plugin.toml").write_text(
    '[plugin]\\n'
    'id = "e2e.pure.datapack"\\n'
    'name = "E2E Pure Data Pack"\\n'
    'version = "1.1.0"\\n'
    f'api_version = "{{PLUGIN_API_VERSION}}"\\n'
    'entrypoint = "pure_plug:create_plugin"\\n'
    'default_enabled = false\\n'
    'capabilities = []\\n',
    encoding="utf-8",
)
(pure_dir / "pure_plug.py").write_text(
    "from nulz_studio_sdk import PluginContext, PluginManifest\\n"
    "class _PurePackPlugin:\\n"
    "    manifest = PluginManifest(\\n"
    "        plugin_id='e2e.pure.datapack', name='E2E Pure Data Pack',\\n"
    "        version='1.1.0', api_version='1.1', default_enabled=False, capabilities=(),\\n"
    "    )\\n"
    "    def register_core(self, ctx: PluginContext) -> None:\\n"
    "        pack = ctx.data_pack()\\n"
    "        assert pack is not None and pack.read_asset_json('catalog')['ok'] is True\\n"
    "def create_plugin():\\n"
    "    return _PurePackPlugin()\\n",
    encoding="utf-8",
)
(pure_dir / "data" / "pack.toml").write_text(
    '[pack]\\nid = "e2e.pure.data"\\n[pack.assets]\\ncatalog = "assets/catalog.json"\\n',
    encoding="utf-8",
)
(pure_dir / "data" / "assets" / "catalog.json").write_text('{{"ok": true}}', encoding="utf-8")

rep_dir = verify_plugin_contract(pure_dir)
assert rep_dir.passed, rep_dir.issues

pure_zip = work / "e2e.pure.datapack.zip"
with zipfile.ZipFile(pure_zip, "w") as zf:
    for p in sorted(pure_dir.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(pure_dir).as_posix())
rep_zip = verify_plugin_contract(pure_zip)
assert rep_zip.passed, rep_zip.issues

# 3. Fail-closed path traversal and symlink rejections (dir + zip).
def _expect_val_err(fn, needle=""):
    try:
        fn()
    except ValueError as exc:
        if needle:
            assert needle in str(exc).lower(), str(exc)
        return
    raise AssertionError("Expected ValueError")

for bad_path in ("", "../outside.json", "a/../../outside.json", "/etc/passwd", "bad\\x00.json"):
    _expect_val_err(lambda p=bad_path: normalize_pack_rel_path(p))

stub_code = (
    "from nulz_studio_sdk import PluginContext, PluginManifest\\n"
    "class _P:\\n"
    "    manifest = PluginManifest(\\n"
    "        plugin_id='e2e.pure.datapack', name='Bad', version='1.1.0',\\n"
    "        api_version='1.1', default_enabled=False, capabilities=(),\\n"
    "    )\\n"
    "    def register_core(self, ctx: PluginContext) -> None:\\n"
    "        del ctx\\n"
    "def create_plugin():\\n"
    "    return _P()\\n"
)

trav_dir = work / "bad_traversal_pack"
(trav_dir / "data").mkdir(parents=True)
(trav_dir / "plugin.toml").write_text((pure_dir / "plugin.toml").read_text("utf-8"), "utf-8")
(trav_dir / "pure_plug.py").write_text(stub_code, "utf-8")
(trav_dir / "data" / "pack.toml").write_text(
    '[pack]\\nid = "bad.trav"\\n[pack.assets]\\nescape = "../../outside.json"\\n',
    encoding="utf-8",
)
_expect_val_err(lambda: validate_plugin_data_pack(trav_dir))
rep_trav = verify_plugin_contract(trav_dir)
assert not rep_trav.passed
assert any(i.code == "invalid_data_pack" for i in rep_trav.errors)

outside_file = work / "outside_secret.txt"
outside_file.write_text("secret", encoding="utf-8")
sym_dir = work / "bad_symlink_pack"
(sym_dir / "data" / "assets").mkdir(parents=True)
(sym_dir / "plugin.toml").write_text((pure_dir / "plugin.toml").read_text("utf-8"), "utf-8")
(sym_dir / "pure_plug.py").write_text(stub_code, "utf-8")
(sym_dir / "data" / "pack.toml").write_text(
    '[pack]\\nid = "bad.sym"\\n[pack.assets]\\nsecret = "assets/link.txt"\\n',
    encoding="utf-8",
)
try:
    os.symlink(outside_file, sym_dir / "data" / "assets" / "link.txt")
except OSError:
    pass
else:
    _expect_val_err(lambda: validate_plugin_data_pack(sym_dir), "symlink")
    assert not verify_plugin_contract(sym_dir).passed

sym_zip = work / "bad_symlink.zip"
with zipfile.ZipFile(sym_zip, "w") as zf:
    zf.writestr("plugin.toml", (pure_dir / "plugin.toml").read_text("utf-8"))
    zf.writestr("pure_plug.py", stub_code)
    zf.writestr(
        "data/pack.toml",
        '[pack]\\nid = "bad.zipsym"\\n[pack.assets]\\nsecret = "assets/link.txt"\\n',
    )
    zinfo = zipfile.ZipInfo("data/assets/link.txt")
    zinfo.create_system = 3
    zinfo.external_attr = (stat.S_IFLNK | 0o777) << 16
    zf.writestr(zinfo, "../../outside_secret.txt")
_expect_val_err(lambda: load_data_pack_manifest(sym_zip), "symlink")
assert not verify_plugin_contract(sym_zip).passed

print(json.dumps({{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["ok"] is True
    assert data["pyside6_imported"] is False


def test_target_scoped_dtc_manager_scan_all_freeze_frame_clear_nrc23_and_mcp(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu, ecu.control_client() as ctrl:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        mcp = session.mcp_http()
        mcp.initialize()

        try:
            # 1. Open DTC Manager -> Scan All across multiple targets + target-scoped descriptions.
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

            combo_info = client.get_widget_info({"ui_id": "dialog.dtc.session"})
            assert "All Compatible Modules" in str(combo_info.get("current_text", ""))
            assert client.get_widget_info({"ui_id": "dialog.dtc.clear_btn"}).get("enabled") is True
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc.freeze_btn"}).get("enabled") is False
            )

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 4,
                timeout=12.0,
                description="Scan All populated 4 rows (2 ECM + 2 TCM)",
            )
            scan_rows = _read_table_rows(client, "dialog.dtc.table", 4)
            ecm_p0300 = next(r for r in scan_rows if "Virtual ECU" in r[0] and r[1] == "P0300-12")
            tcm_p0300 = next(r for r in scan_rows if "Virtual TCM" in r[0] and r[1] == "P0300-12")
            assert "ECM Cylinder Misfire" in ecm_p0300[3]
            assert "TCM Torque Request" in tcm_p0300[3]
            assert ecm_p0300[3] != tcm_p0300[3]
            assert any("Virtual TCM" in r[0] and r[1] == "P0700" for r in scan_rows)

            # 2. Select TCM (supports_clear=False, supports_freeze_frame=True):
            #    read DTCs, verify clear_btn disabled, read Freeze Frame via delegate.
            client.select_combo({"ui_id": "dialog.dtc.session"}, text="E2E Virtual TCM (UDS)")
            assert not _dtc_enabled(client, "clear_btn")
            assert _dtc_enabled(client, "freeze_btn")

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 2,
                timeout=10.0,
                description="TCM single-target read returned 2 rows",
            )
            tcm_rows = _read_table_rows(client, "dialog.dtc.table", 4)
            assert any(r[1] == "P0300-12" and "VirtualECU TCM" in r[3] for r in tcm_rows)

            client.select_list_item({"ui_id": "dialog.dtc.table"}, row=0, click=True)
            client.click({"ui_id": "dialog.dtc.freeze_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.ff_table"})["count"] == 3,
                timeout=10.0,
                description="TCM FreezeFrameSnapshot rendered 3 fields in ff_table",
            )
            ff_map = {
                row[0]: (row[1], row[2])
                for row in _read_table_rows(client, "dialog.dtc.ff_table", 3)
            }
            assert ff_map["Input Shaft RPM"][1] == "rpm"
            assert ff_map["Line Pressure"][1] == "kPa"
            assert ff_map["ATF Temp"][1] == "C"

            # 3. Select ECM (supports_clear=True): NRC 0x23 formatting, read, and confirmed clear.
            client.select_combo({"ui_id": "dialog.dtc.session"}, text="E2E Virtual ECU (UDS)")
            assert _dtc_enabled(client, "clear_btn")

            ctrl.set_nrc_override(0x19, 0x23)
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: "not complete" in _dtc_text(client, "status").lower(),
                timeout=10.0,
                description="NRC 0x23 formatted as 'routine is not complete yet' in DTC Manager",
            )
            ctrl.set_nrc_override(0x19, None)
            _wait_until(
                lambda: _dtc_enabled(client, "clear_btn"),
                timeout=10.0,
                description="DTC Manager idle after NRC 0x23",
            )

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 2,
                timeout=10.0,
                description="ECM single-target read returned 2 rows",
            )
            ecm_rows = _read_table_rows(client, "dialog.dtc.table", 4)
            assert any(r[1] == "P0300-12" and "VirtualECU ECM" in r[3] for r in ecm_rows)

            _click_with_confirm_modal(
                client, "dialog.dtc.clear_btn", button="Yes", return_modal_id="dialog.dtc"
            )
            _wait_until(
                lambda: ctrl.get_stats()["dtcs"]["uds"] == [],
                timeout=10.0,
                description="ECM UDS DTCs cleared on VirtualECU",
            )
            _wait_until(
                lambda: (
                    "cleared" in _dtc_text(client, "status").lower()
                    and _dtc_enabled(client, "connection_btn")
                ),
                timeout=10.0,
                description="DTC Manager clear worker completed",
            )

            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")

            # 4. MCP diagnostics tools with target_id and supports_clear=False guard.
            ctrl.reset()
            targets_doc = _parse_tool_payload(mcp.call_tool("list_diagnostic_targets"))
            targets_by_id = {t["target_id"]: t for t in targets_doc["targets"]}
            assert targets_by_id["e2e.uds.ecu"]["supports_clear"] is True
            assert targets_by_id["e2e.uds.tcm"]["supports_clear"] is False

            def _mcp_approved(tool: str, args: dict[str, Any]) -> dict[str, Any]:
                return _parse_tool_payload(
                    _call_with_can_confirm(
                        mcp, client, tool, args, button_ui_id="dialog.can_confirm.approve_once_btn"
                    )
                )

            ecm_mcp = _mcp_approved(
                "read_dtcs", {"target_id": "e2e.uds.ecu", "rationale": "Read ECM target DTCs"}
            )
            assert ecm_mcp["approved"] is True
            ecm_p0300_mcp = next(d for d in ecm_mcp["dtcs"] if d["code"] == "P0300-12")
            assert "ECM Cylinder Misfire" in ecm_p0300_mcp["description"]

            tcm_mcp = _mcp_approved(
                "read_dtcs", {"target_id": "e2e.uds.tcm", "rationale": "Read TCM target DTCs"}
            )
            assert tcm_mcp["approved"] is True
            tcm_p0300_mcp = next(d for d in tcm_mcp["dtcs"] if d["code"] == "P0300-12")
            assert "TCM Torque Request" in tcm_p0300_mcp["description"]
            assert ecm_p0300_mcp["description"] != tcm_p0300_mcp["description"]

            tcm_ff_mcp = _mcp_approved(
                "read_freeze_frame",
                {
                    "target_id": "e2e.uds.tcm",
                    "dtc_code": "P0300-12",
                    "rationale": "Read TCM freeze frame via delegate",
                },
            )
            assert tcm_ff_mcp["approved"] is True
            ff_names = {f["name"] for f in tcm_ff_mcp["fields"]}
            assert {"Input Shaft RPM", "Line Pressure", "ATF Temp"} <= ff_names

            clear_denied = mcp.call_tool(
                "clear_dtcs",
                {"target_id": "e2e.uds.tcm", "rationale": "Blocked on supports_clear=False target"},
            )
            assert "does not support clearing" in _tool_error_text(clear_denied).lower()
        finally:
            _dismiss_active_modal_if_any(session)


def test_dtc_manager_scan_all_cancel_mid_scan(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
                "NULZ_E2E_TCM_READ_DELAY_MS": "1500",
            },
            settings_overrides=_virtual_can_settings(ecu.address, listen_only=False),
        )
        client = session.client
        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            assert "All Compatible Modules" in str(
                client.get_widget_info({"ui_id": "dialog.dtc.session"}).get("current_text", "")
            )

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: "cancel" in _dtc_text(client, "read_btn").lower(),
                timeout=5.0,
                poll_interval=0.05,
                description="Read button switched to Cancel Scan during multi-target scan",
            )
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: (
                    "scan cancelled" in _dtc_text(client, "status").lower()
                    and "read" in _dtc_text(client, "read_btn").lower()
                ),
                timeout=10.0,
                description="Scan All cancelled cleanly before finishing remaining modules",
            )

            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)


def test_bitwise_switch_bit_level_search_and_compare_view_highlight(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    rom_path = tmp_path / "synth_8k_primary.bin"
    cmp_path = tmp_path / "synth_8k_compare.bin"
    rom_path.write_bytes(build_synthetic_rom_image())
    cmp_path.write_bytes(_build_compare_rom_with_flipped_o2_bit())

    session = studio_launcher(
        demo=False,
        no_auto_connect=True,
        extra_plugin_dirs=(_ECU_PACK_DIR,),
        extra_enabled_plugins=(_ECU_PACK_ID,),
    )
    client = session.client
    mcp = session.mcp_http()
    mcp.initialize()

    try:
        _open_file_via_menu(
            session,
            "menu.rom.open",
            rom_path,
            toast_substring=f"Loaded ROM {SYNTH_ROM_ID}",
        )
        client.wait_for({"ui_id": "dock.rom_tree"})

        # 1. MCP list_rom_tables & read_rom_table bit-level search and metadata.
        by_desc = _parse_tool_payload(
            mcp.call_tool("list_rom_tables", {"search": "Secondary lambda"})
        )
        assert [t["id"] for t in by_desc["tables"]] == ["dtc_monitor_flags"]

        by_label = _parse_tool_payload(
            mcp.call_tool("list_rom_tables", {"search": "Launch Control Enable"})
        )
        assert [t["id"] for t in by_label["tables"]] == ["dtc_monitor_flags"]

        tbl_doc = _parse_tool_payload(
            mcp.call_tool("read_rom_table", {"table_id": "dtc_monitor_flags"})
        )
        assert tbl_doc["table"]["type"] == "BitwiseSwitch"
        assert tbl_doc["available_bits"] == [
            {
                "name": "Launch Control Enable",
                "position": 0,
                "address": "0x000278",
                "description": "Activates two-step rev limiter",
            },
            {
                "name": "O2 Rear Heater Monitor",
                "position": 1,
                "address": "0x000278",
                "description": "Secondary lambda heater check",
            },
            {
                "name": "P0420 Catalyst Monitor",
                "position": 2,
                "address": "0x000279",
                "description": "Bank 1 catalyst efficiency check",
            },
        ]
        assert tbl_doc["bits"]["O2 Rear Heater Monitor"] is True
        assert tbl_doc["bits"]["P0420 Catalyst Monitor"] is True

        # 2. RomCalibrationTreeDock search by bit description and label (committed via Return).
        for query_text in ("Secondary lambda", "Launch Control Enable"):
            commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, query_text)
            tree_hit = client.select_list_item(
                {"ui_id": "dock.rom_tree.tree"},
                text_contains="Diagnostic Monitor Flags",
                click=True,
                expand=True,
            )
            assert "Diagnostic Monitor Flags" in str(tree_hit.get("text", ""))
            with pytest.raises(BridgeError):
                client.select_list_item(
                    {"ui_id": "dock.rom_tree.tree"},
                    text_contains="Primary Fuel Map",
                    click=False,
                )
        commit_dock_search(client, {"ui_id": "dock.rom_tree.search"}, "")

        # 3. RomParamsWidgetCard single-ROM bit search + matched ClickableBitLabel highlight.
        client.trigger_action(ui_id="menu.rom.params")
        client.wait_for({"ui_id": "romparams.search"})
        params_card_id = _find_card_id(client, "ROM Parameters")
        card_loc = {"ui_id": f"card.{params_card_id}"}
        o2_bit_name = "O2 Rear Heater Monitor"

        def _assert_o2_bit_row(*, checked: bool, enabled: bool, expect_cmp: bool) -> None:
            lbl = client.wait_for(
                {
                    "within": card_loc,
                    "class_name": "ClickableBitLabel",
                    "text_contains": "[Cmp: OFF]" if expect_cmp else o2_bit_name,
                    "properties": {"styleSheet": _DARK_CYAN_MATCH_STYLE},
                }
            )
            assert o2_bit_name in str(lbl.get("text", ""))
            assert lbl.get("enabled") is enabled
            chk = client.wait_for(
                {
                    "within": card_loc,
                    "class_name": "QCheckBox",
                    "properties": {"accessibleName": o2_bit_name},
                }
            )
            assert chk.get("checked") is checked
            assert chk.get("enabled") is enabled

        client.set_text({"ui_id": "romparams.search"}, "Secondary lambda")
        client.process_events(rounds=3)
        assert not client.query(
            {"within": card_loc, "class_name": "QLabel", "text": "Rev Limit"}, limit=1
        ).get("matches", [])
        _assert_o2_bit_row(checked=True, enabled=True, expect_cmp=False)
        assert not client.query(
            {
                "within": card_loc,
                "class_name": "ClickableBitLabel",
                "text_contains": "Launch Control Enable",
            },
            limit=1,
        ).get("matches", [])

        # 4. Load Compare ROM & switch to Compare View -> search filter & highlight preserved.
        _open_file_via_menu(
            session, "menu.rom.compare", cmp_path, toast_substring=f"Comparing {SYNTH_ROM_ID}"
        )
        client.process_events(rounds=4)
        _assert_o2_bit_row(checked=True, enabled=True, expect_cmp=True)

        _select_view_mode_via_btn(client, "romparams.view_mode_btn", "View: Compare ROM")
        client.process_events(rounds=4)
        _assert_o2_bit_row(checked=False, enabled=False, expect_cmp=True)

        _select_view_mode_via_btn(client, "romparams.view_mode_btn", "View: Current")
        client.process_events(rounds=4)
        _assert_o2_bit_row(checked=True, enabled=True, expect_cmp=True)
    finally:
        _dismiss_active_modal_if_any(session)
