"""E2E tests for modal workbench dialogs and non-native file/color dialog mode."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e


def _dismiss_active_modal_if_any(studio_session: StudioSession) -> None:
    for _ in range(5):
        state = studio_session.client.get_state()
        if state.get("active_modal") is None:
            return
        studio_session.client.dialog_action("reject")
        studio_session.client.process_events(rounds=3)
    studio_session.client.wait_for_no_modal()


def test_settings_dialog_navigation_apply_and_cancel(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    initial_fps = bool(client.get_state()["fps_overlay_visible"])

    try:
        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")
        client.wait_for({"ui_id": "dialog.settings.nav"})
        client.wait_for({"ui_id": "dialog.settings.pages"})

        client.click({"ui_id": "dialog.settings.cancel_btn"})
        client.wait_for_no_modal()
        assert bool(client.get_state()["fps_overlay_visible"]) is initial_fps

        client.trigger_action(ui_id="menu.conn.settings", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.settings")
        client.select_list_item({"ui_id": "dialog.settings.nav"}, text="Appearance")
        client.wait_for({"ui_id": "dialog.settings.fps_check"})
        client.click({"ui_id": "dialog.settings.fps_check"})
        client.click({"ui_id": "dialog.settings.apply_btn"})
        client.wait_for_no_modal()

        updated_state = client.wait_for_state(
            lambda s: bool(s.get("fps_overlay_visible")) is (not initial_fps),
            description="FPS overlay updated after applying SettingsDialog",
        )
        assert bool(updated_state["fps_overlay_visible"]) is (not initial_fps)

        client.trigger_action(ui_id="menu.view.fps_overlay")
        client.wait_for_state(
            lambda s: bool(s.get("fps_overlay_visible")) is initial_fps,
            description="FPS overlay restored after settings test",
        )
    finally:
        _dismiss_active_modal_if_any(studio_session)


def test_plugins_dialog_lists_bridge_plugin(studio_session: StudioSession) -> None:
    client = studio_session.client
    try:
        client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.plugins")
        client.wait_for({"ui_id": "dialog.plugins.tabs"})
        table_info = client.wait_for({"ui_id": "dialog.plugins.table"})
        assert table_info.get("ui_id") == "dialog.plugins.table"
        assert client.get_widget_info({"ui_id": "dialog.plugins.table"})["count"] >= 1
        tabs_info = client.get_widget_info({"ui_id": "dialog.plugins.tabs"})
        assert tabs_info["current_index"] == 0
        assert tabs_info["count"] == 2
        assert str(tabs_info["current_text"]).startswith("Installed")

        client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        catalog_tab_info = client.get_widget_info({"ui_id": "dialog.plugins.tabs"})
        assert catalog_tab_info["current_index"] == 1
        assert str(catalog_tab_info["current_text"]).startswith("Catalog")
        client.wait_for({"ui_id": "dialog.plugins.catalog_table"})

        mcp = studio_session.mcp_http()
        mcp.initialize()
        proto_result = mcp.call_tool("get_protocol_info")
        assert not proto_result.get("isError")
        content = proto_result.get("content", [])
        assert content and "nulz.e2e.bridge" in str(content[0].get("text", ""))

        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(studio_session)


def test_non_native_file_dialog(
    studio_session: StudioSession,
    tmp_path: Path,
) -> None:
    """Verify QFileDialog opens non-natively.

    Uses WorkbenchServices DI and AA_DontUseNativeDialogs.
    """
    client = studio_session.client
    dbc_path = tmp_path / "sample.dbc"
    dbc_path.write_text(
        'VERSION ""\n\n'
        "NS_ :\n\n"
        "BS_:\n\n"
        "BU_: ECU\n\n"
        "BO_ 256 ENGINE: 8 ECU\n"
        ' SG_ RPM : 0|16@1+ (1,0) [0|8000] "rpm" Vector__XXX\n',
        encoding="utf-8",
    )
    try:
        client.trigger_action(ui_id="menu.file.open", async_dispatch=True)
        modal = client.wait_for_modal(class_name="QFileDialog")
        assert modal.get("class") == "QFileDialog"
        assert client.query({"class_name": "QFileDialog"})["count"] >= 1

        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.trigger_action(action_key="dbc.load_file", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=dbc_path, accept=True)
        client.wait_for_no_modal()
        client.wait_for_state(
            lambda s: any(
                "Loaded DBC sample.dbc" in str(toast.get("text", ""))
                for toast in s.get("toasts", ())
            ),
            description="toast confirms sample.dbc loaded",
        )
    finally:
        _dismiss_active_modal_if_any(studio_session)


def test_non_native_color_dialog(studio_session: StudioSession) -> None:
    """Verify QColorDialog opens non-natively.

    Uses WorkbenchServices DI and AA_DontUseNativeDialogs.
    """
    client = studio_session.client
    try:
        client.trigger_action(ui_id="menu.ch.colors", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.colors")
        client.wait_for({"ui_id": "dialog.colors.table"})

        # Select the first row and descend through ColorPickerDialog -> non-native QColorDialog.
        client.select_list_item({"ui_id": "dialog.colors.table"}, row=0)
        client.click(
            {"class_name": "QPushButton", "text": "Edit Color...", "scope": "modal"},
            async_dispatch=True,
        )
        client.wait_for_modal(ui_id="dialog.color_picker")

        client.click(
            {"class_name": "QPushButton", "text": "Pick...", "scope": "modal"},
            async_dispatch=True,
        )
        color_modal = client.wait_for_modal(class_name="QColorDialog")
        assert color_modal.get("class") == "QColorDialog"
        assert client.query({"class_name": "QColorDialog"})["count"] >= 1

        client.dialog_action("set_color", color="#ff2288", accept=True)
        client.wait_for_modal(ui_id="dialog.color_picker")
        assert (
            client.get_widget_info({"ui_id": "dialog.color_picker.hex"})["text"].lower()
            == "#ff2288"
        )
        client.dialog_action("button", button="Cancel")
        client.wait_for_modal(ui_id="dialog.colors")
        client.dialog_action("reject")
        client.wait_for_no_modal()

        client.trigger_action(ui_id="menu.tools.protocol", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.protocol_info")
        client.wait_for({"ui_id": "dialog.protocol_info.table"})
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(studio_session)
