"""Out-of-process E2E tests for multi-module Clear DTC, confirmation dialog, and inline summary."""

from __future__ import annotations

import base64
import io
import time
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from PIL import Image

from harness.app_launcher import REPO_ROOT
from lab.virtual_ecu.client import VirtualEcuProcess

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_ECU_PACK_DIR = REPO_ROOT / "lab" / "plugins"
_ECU_PACK_ID = "nulz.e2e.ecu_pack"


def _virtual_can_settings(addr: str, *, theme: str = "dark") -> dict[str, Any]:
    return {
        "theme": theme,
        "connection": {
            "provider_id": "e2e-virtual-can",
            "interface": "virtual-can",
            "channel": addr,
            "bitrate": 500_000,
            "listen_only": False,
        },
    }


def _is_visible(client: BridgeClient, ui_id: str) -> bool:
    return bool(client.get_widget_info({"ui_id": ui_id, "visible_only": False})["visible"])


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 12.0,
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


def _read_table_rows(
    client: BridgeClient,
    ui_id: str,
    col_count: int,
) -> list[list[dict[str, Any]]]:
    row_count = int(client.get_widget_info({"ui_id": ui_id})["count"])
    rows: list[list[dict[str, Any]]] = []
    for row in range(row_count):
        cells = [
            client.select_list_item({"ui_id": ui_id}, row=row, column=col, click=False)
            for col in range(col_count)
        ]
        rows.append(cells)
    return rows


def _widget_mean_luma(client: BridgeClient, ui_id: str) -> float:
    shot = client.screenshot(locator={"ui_id": ui_id})
    raw = base64.b64decode(str(shot["png_b64"]))
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    arr = np.asarray(img, dtype=np.float32)
    assert arr.shape[0] >= 40 and arr.shape[1] >= 120
    assert float(arr.std()) > 5.0, f"Screenshot for {ui_id!r} appears blank/uniform"
    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    return float(luma.mean())


def _modal_labels(client: BridgeClient, modal_ui_id: str) -> list[str]:
    matches = client.query(
        {"class_name": "QLabel", "within": {"ui_id": modal_ui_id}, "visible_only": True}
    )["matches"]
    return [str(m.get("text") or "") for m in matches]


def test_dtc_all_compatible_modules_confirm_dialog_partial_clear_and_summary(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify All Compatible Modules clear dialog, powertrain warning, partial fail, and summary."""
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
                "NULZ_E2E_CLEARABLE_TCM": "1",
                "NULZ_E2E_CLEARABLE_BCM": "1",
                "NULZ_E2E_BCM_CLEAR_FAIL": "1",
                "NULZ_E2E_TCM_PERMANENT_DTC": "1",
                "NULZ_E2E_EXTRA_READONLY_TARGET": "1",
            },
            settings_overrides=_virtual_can_settings(ecu.address, theme="dark"),
        )
        client = session.client
        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

            combo_info = client.get_widget_info({"ui_id": "dialog.dtc.session"})
            assert "All Compatible Modules" in str(combo_info.get("current_text", ""))
            clear_btn = client.get_widget_info({"ui_id": "dialog.dtc.clear_btn"})
            assert clear_btn.get("enabled") is True
            assert "Clear DTCs" in str(clear_btn.get("text", ""))
            assert _is_visible(client, "dialog.dtc.clear_summary") is False

            # 1. Pre-scan Clear DTCs defaults all clearable targets checked and shows exclusions.
            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.dtc_clear_all")

            pre_rows = _read_table_rows(client, "dialog.dtc_clear_all.targets", 3)
            pre_by_name = {r[0]["text"]: r for r in pre_rows}
            assert set(pre_by_name) == {
                "E2E Virtual ECU (UDS)",
                "E2E Virtual TCM (UDS)",
                "E2E Virtual BCM (UDS)",
            }
            assert all(r[0]["check_state"] == "checked" for r in pre_rows)
            assert all(r[2]["text"] == "Not scanned" for r in pre_rows)
            assert _is_visible(client, "dialog.dtc_clear_all.select_with_dtcs_btn") is False
            pt_warn = client.get_widget_info({"ui_id": "dialog.dtc_clear_all.powertrain_warning"})
            assert pt_warn["visible"] is True
            assert "Powertrain warning:" in str(pt_warn.get("text", ""))
            assert any(
                "Excluded (clearing DTCs not supported)" in lbl and "E2E Virtual ABS (UDS)" in lbl
                for lbl in _modal_labels(client, "dialog.dtc_clear_all")
            )
            confirm_pre = client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})
            assert confirm_pre["enabled"] is True
            assert confirm_pre["text"] == "Clear Selected (3)"

            client.click({"ui_id": "dialog.dtc_clear_all.cancel_btn"})
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

            # 2. Scan All populates ECM (2), TCM (2 confirmed + 1 permanent), BCM (1) = 6 rows.
            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 6,
                timeout=12.0,
                description="Scan All populated 6 DTC rows across ECM, TCM, and BCM",
            )

            # 3. Post-scan confirm dialog shows scan badges and dynamic powertrain warning.
            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.dtc_clear_all")

            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.select_with_dtcs_btn"})[
                    "visible"
                ]
                is True
            )
            post_rows = _read_table_rows(client, "dialog.dtc_clear_all.targets", 3)
            post_by_name = {r[0]["text"]: (idx, r) for idx, r in enumerate(post_rows)}
            assert all(r[0]["check_state"] == "checked" for r in post_rows)
            assert "2 DTC(s)" in post_by_name["E2E Virtual ECU (UDS)"][1][2]["text"]
            assert "2 DTC(s) + 1 permanent" in post_by_name["E2E Virtual TCM (UDS)"][1][2]["text"]
            assert "1 DTC(s)" in post_by_name["E2E Virtual BCM (UDS)"][1][2]["text"]

            # Select None disables confirm button and hides powertrain warning.
            client.click({"ui_id": "dialog.dtc_clear_all.select_none_btn"})
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})["enabled"]
                is False
            )
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})["text"]
                == "Clear Selected (0)"
            )
            assert _is_visible(client, "dialog.dtc_clear_all.powertrain_warning") is False

            # Selecting only BCM (non-powertrain) enables Clear Selected without powertrain warn.
            bcm_row = post_by_name["E2E Virtual BCM (UDS)"][0]
            tcm_row = post_by_name["E2E Virtual TCM (UDS)"][0]
            client.select_list_item(
                {"ui_id": "dialog.dtc_clear_all.targets"},
                row=bcm_row,
                column=1,
                double_click=True,
            )
            _wait_until(
                lambda: (
                    client.select_list_item(
                        {"ui_id": "dialog.dtc_clear_all.targets"},
                        row=bcm_row,
                        column=0,
                        click=False,
                    )["check_state"]
                    == "checked"
                ),
                description="BCM row checked via double-click",
            )
            assert _is_visible(client, "dialog.dtc_clear_all.powertrain_warning") is False
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})["text"]
                == "Clear Selected (1)"
            )

            # Adding TCM (powertrain) reveals the dynamic powertrain warning.
            client.select_list_item(
                {"ui_id": "dialog.dtc_clear_all.targets"},
                row=tcm_row,
                column=1,
                double_click=True,
            )
            _wait_until(
                lambda: _is_visible(client, "dialog.dtc_clear_all.powertrain_warning"),
                description="powertrain warning visible after selecting TCM",
            )
            pt_after = client.get_widget_info({"ui_id": "dialog.dtc_clear_all.powertrain_warning"})
            assert "E2E Virtual TCM (UDS)" in str(pt_after.get("text", ""))
            assert "E2E Virtual ECU (UDS)" not in str(pt_after.get("text", ""))
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})["text"]
                == "Clear Selected (2)"
            )

            dark_confirm_luma = _widget_mean_luma(client, "dialog.dtc_clear_all")
            assert dark_confirm_luma < 90.0

            # 4. Execute partial clear: TCM clears, BCM fails (NRC 0x22), ECM & ABS skipped.
            client.click({"ui_id": "dialog.dtc_clear_all.confirm_btn"})
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            _wait_until(
                lambda: _is_visible(client, "dialog.dtc.clear_summary"),
                timeout=12.0,
                description="inline Clear DTC Summary shown after multi-module clear",
            )

            summary_rows = _read_table_rows(client, "dialog.dtc.clear_summary_table", 3)
            assert len(summary_rows) == 4
            assert [r[1]["text"] for r in summary_rows] == [
                "FAILED",
                "CLEARED",
                "SKIPPED",
                "SKIPPED",
            ]
            assert summary_rows[0][0]["text"] == "E2E Virtual BCM (UDS)"
            assert "0x22" in summary_rows[0][1]["tooltip"] or "22" in summary_rows[0][2]["tooltip"]
            assert summary_rows[1][0]["text"] == "E2E Virtual TCM (UDS)"
            skipped_by_mod = {r[0]["text"]: r[2]["text"] for r in summary_rows[2:]}
            assert skipped_by_mod["E2E Virtual ECU (UDS)"] == "Not selected."
            assert "not supported" in skipped_by_mod["E2E Virtual ABS (UDS)"].lower()

            # Pruned TCM non-permanent rows while keeping TCM permanent P0701, ECM, and failed BCM.
            remaining_rows = _read_table_rows(client, "dialog.dtc.table", 4)
            remaining_pairs = {(r[0]["text"], r[1]["text"]) for r in remaining_rows}
            assert ("E2E Virtual TCM (UDS)", "P0701") in remaining_pairs
            assert ("E2E Virtual TCM (UDS)", "P0300-12") not in remaining_pairs
            assert ("E2E Virtual TCM (UDS)", "P0700") not in remaining_pairs
            assert ("E2E Virtual BCM (UDS)", "B1001") in remaining_pairs
            assert any(mod == "E2E Virtual ECU (UDS)" for mod, _code in remaining_pairs)

            dark_summary_luma = _widget_mean_luma(client, "dialog.dtc.clear_summary")
            assert dark_summary_luma < 90.0

            # Hide dismisses inline Clear DTC Summary cleanly.
            client.click({"ui_id": "dialog.dtc.clear_summary_hide_btn"})
            _wait_until(
                lambda: not _is_visible(client, "dialog.dtc.clear_summary"),
                description="Clear DTC Summary hidden after clicking Hide",
            )
            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)


def test_dtc_clear_all_day_theme_full_clear_and_zero_clearable_hint(
    studio_launcher: Callable[..., StudioSession],
) -> None:
    """Verify Day theme rendering, full clear keeping permanent DTCs, and zero-clearable hint."""
    with VirtualEcuProcess(broadcast_hz=10.0) as ecu:
        session = studio_launcher(
            demo=False,
            no_auto_connect=True,
            extra_plugin_dirs=(_ECU_PACK_DIR,),
            extra_enabled_plugins=(_ECU_PACK_ID,),
            extra_env={
                "NULZ_E2E_VIRTUAL_ECU_ADDR": ecu.address,
                "NULZ_E2E_MULTI_DIAG_TARGETS": "1",
                "NULZ_E2E_CLEARABLE_TCM": "1",
                "NULZ_E2E_CLEARABLE_BCM": "1",
                "NULZ_E2E_TCM_PERMANENT_DTC": "1",
            },
            settings_overrides=_virtual_can_settings(ecu.address, theme="day"),
        )
        client = session.client
        try:
            client.trigger_action(ui_id="menu.tools.dtc_manager", async_dispatch=True)
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)

            client.click({"ui_id": "dialog.dtc.read_btn"})
            _wait_until(
                lambda: client.get_widget_info({"ui_id": "dialog.dtc.table"})["count"] == 6,
                timeout=12.0,
                description="Day-theme Scan All populated 6 DTC rows",
            )

            # Open Day-theme MultiModuleClearConfirmDialog and clear all 3 modules.
            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.dtc_clear_all")
            day_confirm_luma = _widget_mean_luma(client, "dialog.dtc_clear_all")
            assert day_confirm_luma > 165.0

            client.click({"ui_id": "dialog.dtc_clear_all.confirm_btn"})
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            _wait_until(
                lambda: _is_visible(client, "dialog.dtc.clear_summary"),
                timeout=12.0,
                description="Day-theme Clear DTC Summary visible",
            )
            day_summary_luma = _widget_mean_luma(client, "dialog.dtc.clear_summary")
            assert day_summary_luma > 165.0

            summary_rows = _read_table_rows(client, "dialog.dtc.clear_summary_table", 3)
            assert [r[1]["text"] for r in summary_rows] == ["CLEARED", "CLEARED", "CLEARED"]

            # Only the permanent TCM DTC remains in dtc_table.
            rem_rows = _read_table_rows(client, "dialog.dtc.table", 4)
            assert len(rem_rows) == 1
            assert rem_rows[0][0]["text"] == "E2E Virtual TCM (UDS)"
            assert rem_rows[0][1]["text"] == "P0701"

            # Re-opening Clear DTCs after clearing all non-permanent DTCs defaults to 0 selected.
            client.click({"ui_id": "dialog.dtc.clear_btn"}, async_dispatch=True)
            client.wait_for_modal(ui_id="dialog.dtc_clear_all")
            zero_rows = _read_table_rows(client, "dialog.dtc_clear_all.targets", 3)
            assert all(r[0]["check_state"] == "unchecked" for r in zero_rows)
            zero_by_name = {r[0]["text"]: r for r in zero_rows}
            assert zero_by_name["E2E Virtual TCM (UDS)"][2]["text"] == "1 permanent"
            assert zero_by_name["E2E Virtual ECU (UDS)"][2]["text"] == "No DTCs"
            assert zero_by_name["E2E Virtual BCM (UDS)"][2]["text"] == "No DTCs"
            assert (
                client.get_widget_info({"ui_id": "dialog.dtc_clear_all.confirm_btn"})["enabled"]
                is False
            )
            assert any(
                "no active or pending dtcs" in lbl.lower()
                for lbl in _modal_labels(client, "dialog.dtc_clear_all")
            )

            client.click({"ui_id": "dialog.dtc_clear_all.cancel_btn"})
            client.wait_for_no_modal()
            client.wait_for_dialog(ui_id="dialog.dtc", modal=False)
            client.dialog_action("reject", locator={"ui_id": "dialog.dtc"})
            client.wait_for_dialog_closed(ui_id="dialog.dtc")
        finally:
            _dismiss_active_modal_if_any(session)
