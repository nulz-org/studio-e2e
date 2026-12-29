"""Shared toolkit-free helpers for core and plugin E2E performance suites."""

from __future__ import annotations

import contextlib
import copy
import json
import time
from typing import TYPE_CHECKING, Any

from harness.perf_client import PerfClient, measure_action_ms, summarize_latencies

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.mcp_client import McpHttpClient


def parse_mcp_payload(result: dict[str, Any]) -> dict[str, Any]:
    assert not result.get("isError"), f"MCP tool returned error: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty MCP content: {result!r}"
    first = content[0]
    assert isinstance(first, dict) and isinstance(first.get("text"), str)
    parsed = json.loads(first["text"])
    assert isinstance(parsed, dict)
    return parsed


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.05,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + float(timeout)
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}")
        time.sleep(poll_interval)


def get_mcp_section(mcp: McpHttpClient, section: str) -> dict[str, Any]:
    payload = parse_mcp_payload(mcp.call_tool("get_dashboard_state", {"section": section}))
    raw = payload.get(section)
    return raw if isinstance(raw, dict) else {}


def wait_for_mcp_section(
    mcp: McpHttpClient,
    section: str,
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    last: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last
        last = get_mcp_section(mcp, section)
        return predicate(last)

    try:
        wait_until(_check, timeout=timeout, poll_interval=0.05, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_{section}={last!r}") from exc
    return last


def dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        state = session.client.get_state()
        if state.get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def wait_for_toast(session: StudioSession, substring: str, *, timeout: float = 15.0) -> None:
    session.client.wait_for_state(
        lambda s: any(substring in str(t.get("text", "")) for t in s.get("toasts", ())),
        timeout=timeout,
        description=f"toast containing {substring!r}",
    )


def open_file_via_menu(
    session: StudioSession,
    menu_ui_id: str,
    file_path: Path,
    *,
    toast_substring: str | None = None,
    timeout: float = 15.0,
) -> None:
    client = session.client
    client.trigger_action(ui_id=menu_ui_id, async_dispatch=True)
    client.wait_for_modal(class_name="QFileDialog", timeout=timeout)
    client.dialog_action("set_file", file_path=file_path, accept=True)
    client.wait_for_no_modal(timeout=timeout)
    if toast_substring is not None:
        wait_for_toast(session, toast_substring, timeout=timeout)


def virtual_can_settings(
    addr: str,
    *,
    listen_only: bool = True,
    record_trc: bool = False,
) -> dict[str, Any]:
    return {
        "record_trc": bool(record_trc),
        "show_fps_overlay": False,
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500000,
            "listen_only": bool(listen_only),
        },
    }


def build_dense_perf_workspace() -> dict[str, Any]:
    """Return a dense 28x24 workspace with 8 sparkline cards, Scale, 2 plots, table, and fx:."""
    workspace: dict[str, Any] = {
        "version": 1,
        "active": "tab-perf-dense",
        "tabs": [
            {
                "id": "tab-perf-dense",
                "name": "Perf Dense Telemetry",
                "widgets": [
                    {
                        "id": "perf-num-rpm",
                        "type": "instrument",
                        "title": "ENGINE RPM",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-vss",
                        "type": "instrument",
                        "title": "SPEED",
                        "ids": ["vehicle_speed_kmh"],
                        "x": 4,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-tps",
                        "type": "instrument",
                        "title": "THROTTLE",
                        "ids": ["throttle_pct"],
                        "x": 8,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-load",
                        "type": "instrument",
                        "title": "LOAD",
                        "ids": ["engine_load_pct"],
                        "x": 12,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-afr",
                        "type": "instrument",
                        "title": "AFR",
                        "ids": ["afr"],
                        "x": 16,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-ign",
                        "type": "instrument",
                        "title": "TIMING",
                        "ids": ["ignition_timing_deg"],
                        "x": 20,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-num-ect",
                        "type": "instrument",
                        "title": "COOLANT",
                        "ids": ["coolant_temp_c"],
                        "x": 24,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-scale-rpm",
                        "type": "scale",
                        "title": "RPM SCALE",
                        "ids": ["engine_rpm"],
                        "x": 0,
                        "y": 3,
                        "w": 14,
                        "h": 3,
                        "options": {"face": "scale", "min": 0, "max": 8000},
                    },
                    {
                        "id": "perf-num-fx-power",
                        "type": "instrument",
                        "title": "POWER INDEX (FX)",
                        "ids": ["fx:power_index"],
                        "x": 14,
                        "y": 3,
                        "w": 14,
                        "h": 3,
                        "options": {"face": "history"},
                    },
                    {
                        "id": "perf-plot-primary",
                        "type": "plot",
                        "title": "Primary Engine Plot",
                        "ids": [
                            "engine_rpm",
                            "throttle_pct",
                            "afr",
                            "ignition_timing_deg",
                        ],
                        "x": 0,
                        "y": 6,
                        "w": 14,
                        "h": 10,
                        "options": {
                            "windowSeconds": 30.0,
                            "panes": [
                                ["engine_rpm", "throttle_pct"],
                                ["afr", "ignition_timing_deg"],
                            ],
                        },
                    },
                    {
                        "id": "perf-plot-secondary",
                        "type": "plot",
                        "title": "Airflow & Virtuals Plot",
                        "ids": [
                            "manifold_kpa",
                            "maf_gs",
                            "fx:power_index",
                            "fx:thermal_margin",
                        ],
                        "x": 14,
                        "y": 6,
                        "w": 14,
                        "h": 10,
                        "options": {
                            "windowSeconds": 30.0,
                            "panes": [
                                ["manifold_kpa", "maf_gs"],
                                ["fx:power_index", "fx:thermal_margin"],
                            ],
                        },
                    },
                    {
                        "id": "perf-channel-table",
                        "type": "table",
                        "title": "Live Telemetry Matrix",
                        "ids": [
                            "engine_rpm",
                            "vehicle_speed_kmh",
                            "throttle_pct",
                            "engine_load_pct",
                            "afr",
                            "ignition_timing_deg",
                            "coolant_temp_c",
                            "manifold_kpa",
                            "battery_v",
                            "fx:power_index",
                            "fx:thermal_margin",
                            "fx:afr_error",
                        ],
                        "x": 0,
                        "y": 16,
                        "w": 28,
                        "h": 8,
                        "options": {"extrema": True, "mean": True},
                    },
                ],
            }
        ],
        "colorMode": "significant",
        "colors": {},
        "virtuals": [
            {
                "id": "vp-power-index",
                "name": "Power Index",
                "alias": "power_index",
                "formula": "engine_rpm * engine_load_pct / 1000.0",
                "unit": "idx",
                "digits": 1,
                "description": "Synthetic load-weighted engine speed index",
            },
            {
                "id": "vp-thermal-margin",
                "name": "Thermal Margin",
                "alias": "thermal_margin",
                "formula": "110.0 - coolant_temp_c",
                "unit": "C",
                "digits": 1,
                "description": "Headroom below 110 C coolant ceiling",
            },
            {
                "id": "vp-afr-error",
                "name": "AFR Error",
                "alias": "afr_error",
                "formula": "afr - 14.7",
                "unit": "AFR",
                "digits": 2,
                "description": "Deviation from stoichiometric gasoline AFR",
            },
        ],
    }
    return copy.deepcopy(workspace)


def ensure_rom_tree_visible(session: StudioSession, *, timeout: float = 10.0) -> None:
    """Ensure the auto-hide ROM calibration tree dock is expanded and visible."""
    client = session.client
    matches = client.query({"ui_id": "dock.rom_tree.tree"}, limit=1).get("matches", [])
    if not matches or not matches[0].get("visible"):
        client.click({"ui_id": "dock.rail_tab.rom_tree"})
        client.wait_for({"ui_id": "dock.rom_tree.tree", "visible_only": True}, timeout=timeout)


def ensure_channel_catalog_visible(session: StudioSession, *, timeout: float = 10.0) -> None:
    """Ensure the auto-hide Channel Catalog dock is expanded and visible."""
    client = session.client
    matches = client.query({"ui_id": "dock.channels.search"}, limit=1).get("matches", [])
    if not matches or not matches[0].get("visible"):
        rail = client.query({"ui_id": "dock.rail_tab.channels"}, limit=1).get("matches", [])
        if rail:
            client.click({"ui_id": "dock.rail_tab.channels"})
        else:
            client.trigger_action(ui_id="menu.ch.catalog")
        client.wait_for({"ui_id": "dock.channels.search", "visible_only": True}, timeout=timeout)


def evaluate_drop_counters(
    deltas: Mapping[str, int | None],
) -> tuple[bool, int | str, str, int | None, int | None]:
    """Validate inbox and source drop deltas without coercing missing values to zero."""
    inbox_drops = deltas.get("frame_limit_drops")
    source_drops = deltas.get("source_drops")
    if inbox_drops is None or source_drops is None:
        missing: list[str] = []
        if inbox_drops is None:
            missing.append("frame_limit_drops")
        if source_drops is None:
            missing.append("source_drops")
        return (
            False,
            "unavailable",
            f"drop counters unavailable ({', '.join(missing)}=None)",
            inbox_drops,
            source_drops,
        )
    total = inbox_drops + source_drops
    return (
        total == 0,
        total,
        f"inbox={inbox_drops}, source={source_drops}",
        inbox_drops,
        source_drops,
    )


def is_recording_finalized(rec_section: dict[str, Any], *, expect_trc: bool = True) -> bool:
    """Return True when MLG (and optional paired TRC) reached a terminal recording status."""
    if rec_section.get("recording") is not False:
        return False
    terminal_tokens = ("saved", "incomplete", "error", "backlog")
    mlg_lower = str(rec_section.get("record_status", "")).lower()
    if not any(tok in mlg_lower for tok in terminal_tokens):
        return False
    if not expect_trc:
        return True
    raw_lower = str(rec_section.get("raw_record_status", "")).lower()
    return any(tok in raw_lower for tok in terminal_tokens)


def select_worst_lag_dict(*lags: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the lag summary dict with the highest observed ``max`` value."""
    if not lags:
        return {}
    return dict(max(lags, key=lambda item: float(item.get("max") or 0.0)))


def clear_search_filter(session: StudioSession, search_locator: dict[str, Any]) -> None:
    """Clear a debounced search input and synchronously flush any pending search timer."""
    client = session.client
    client.set_text(search_locator, "")
    client.key_press("return", locator=search_locator)
    client.process_events(rounds=3)


def evaluate_filter_coalescing(
    result: dict[str, Any],
    *,
    max_intermediate_rebuilds: int,
    require_in_place: bool = False,
) -> tuple[bool, str]:
    """Verify rebuild coalescing while requiring an effective visible-item filter reduction."""
    query = str(result.get("query") or "")
    final_search = str(result.get("final_search_text") or "")
    initial_count = int(result.get("initial_count") or 0)
    final_count = int(result.get("final_count") or 0)
    initial_visible = int(result.get("initial_visible_count") or 0)
    final_visible = int(result.get("final_visible_count") or 0)
    rebuilds = int(result.get("intermediate_rebuilds") or 0)
    settled_rebuild = bool(result.get("settled_rebuild"))
    passed = (
        rebuilds <= max_intermediate_rebuilds
        and initial_visible > 0
        and final_search == query
        and final_visible < initial_visible
    )
    if require_in_place:
        passed = (
            passed
            and rebuilds == 0
            and not settled_rebuild
            and initial_count > 0
            and final_count == initial_count
        )
    detail = (
        f"visible={initial_visible}->{final_visible}, "
        f"total={initial_count}->{final_count}, "
        f"settled_rebuild={settled_rebuild}, "
        f"search={final_search!r}"
    )
    return passed, detail


def measure_rapid_filter_typing(
    session: StudioSession,
    perf: PerfClient,
    *,
    search_locator: dict[str, Any],
    target: str,
    extract_state: Callable[[dict[str, Any]], tuple[str, int, int, str, int | None]],
    query_text: str,
    settle_s: float = 0.20,
    settle_timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Type ``query_text`` char-by-char and observe rebuild coalescing + per-key latency."""
    client = session.client
    clear_search_filter(session, search_locator)

    initial_snap = perf.widget_snapshot(target=target)
    prev_sig, initial_count, initial_visible, _initial_search, start_opt_count = extract_state(
        initial_snap
    )

    keystroke_latencies_ms: list[float] = []
    intermediate_rebuilds = 0
    seen_signatures: list[str] = [prev_sig]

    perf.probe_start(interval_ms=20)
    try:
        for ch in query_text:
            _, elapsed_ms = measure_action_ms(
                lambda c=ch: client.key_press(c, text=c, locator=search_locator)
            )
            keystroke_latencies_ms.append(elapsed_ms)
            snap = perf.widget_snapshot(target=target)
            cur_sig, _cur_count, _cur_visible, _cur_search, _opt = extract_state(snap)
            seen_signatures.append(cur_sig)
            if cur_sig != prev_sig:
                intermediate_rebuilds += 1
                prev_sig = cur_sig
        time.sleep(settle_s)
        if initial_visible > 0:

            def _is_filter_settled() -> bool:
                settled_snap = perf.widget_snapshot(target=target)
                _sig, _cnt, cur_vis, cur_search, _opt = extract_state(settled_snap)
                return cur_search == query_text and cur_vis < initial_visible

            with contextlib.suppress(TimeoutError):
                wait_until(
                    _is_filter_settled,
                    timeout=settle_timeout_s,
                    poll_interval=0.05,
                    description=f"{target} filter settled for {query_text!r}",
                )
        client.process_events(rounds=2)
    finally:
        probe = perf.probe_stop()

    final_snap = perf.widget_snapshot(target=target)
    final_sig, final_count, final_visible, final_search_text, end_opt_count = extract_state(
        final_snap
    )
    settled_changed = final_sig != prev_sig
    optional_rebuild_delta = (
        end_opt_count - start_opt_count
        if start_opt_count is not None and end_opt_count is not None
        else None
    )
    lat = summarize_latencies(keystroke_latencies_ms)
    return {
        "target": target,
        "query": query_text,
        "keystrokes": len(query_text),
        "initial_count": initial_count,
        "final_count": final_count,
        "initial_visible_count": initial_visible,
        "final_visible_count": final_visible,
        "final_search_text": final_search_text,
        "intermediate_rebuilds": intermediate_rebuilds,
        "settled_rebuild": settled_changed,
        "optional_rebuild_delta": optional_rebuild_delta,
        "latency_ms": lat.to_dict(),
        "cpu_ms": probe.cpu_ms,
        "event_loop_lag_ms": probe.lag.to_dict(),
    }
