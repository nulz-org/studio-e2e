"""Live out-of-process E2E tests for PluginManagerDialog and catalog lifecycle."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import build_catalog_scenario, write_mock_services_config

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_SAMPLE_PLUGIN_ID = "e2e.sample.catalog"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_CATALOG_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _wait_for_status(
    session: StudioSession,
    predicate: Callable[[str], bool],
    *,
    description: str,
    timeout: float = 15.0,
) -> str:
    deadline = time.monotonic() + timeout
    last_text = ""
    while True:
        info = session.client.get_widget_info({"ui_id": "dialog.plugins.status"})
        last_text = str(info.get("text") or "")
        if predicate(last_text):
            return last_text
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; "
                f"last dialog.plugins.status={last_text!r}"
            )
        time.sleep(0.05)


def _wait_for_enabled(
    session: StudioSession,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_info: dict[str, Any] = {}
    while True:
        last_info = session.client.get_widget_info(locator)
        if bool(last_info.get("visible")) and bool(last_info.get("enabled")):
            return last_info
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; last_info={last_info!r}"
            )
        time.sleep(0.05)


def _launch_with_catalog(
    studio_launcher: Callable[..., StudioSession],
    config_path: Path,
) -> StudioSession:
    return studio_launcher(
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_CATALOG_ENV: str(config_path)},
    )


def _open_plugins_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.plugins")
    session.client.wait_for({"ui_id": "dialog.plugins.tabs"})
    session.client.wait_for({"ui_id": "dialog.plugins.table"})


def _select_catalog_plugin(session: StudioSession, plugin_id: str) -> None:
    session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
    session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
    session.client.select_list_item(
        {"ui_id": "dialog.plugins.catalog_table"},
        text=plugin_id,
        column=1,
    )
    _wait_for_enabled(
        session,
        {"ui_id": "dialog.plugins.install_catalog_btn"},
        description="catalog install button enabled",
    )


def test_plugin_catalog_install_toggle_update_and_uninstall(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "mock_services.json"
    v1_scenario = build_catalog_scenario(
        tmp_path / "catalog_v1",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )
    write_mock_services_config(config_path, catalog=v1_scenario)

    session = _launch_with_catalog(studio_launcher, config_path)
    client = session.client
    installed_dir = session.config_dir / "plugins" / _SAMPLE_PLUGIN_ID

    try:
        _open_plugins_dialog(session)
        _select_catalog_plugin(session, _SAMPLE_PLUGIN_ID)

        client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
        status = _wait_for_status(
            session,
            lambda text: "Installed and enabled" in text,
            description="catalog plugin install completion",
        )
        assert "v1.0.0" in status
        assert client.get_widget_info({"ui_id": "dialog.plugins.tabs"})["current_index"] == 0
        assert installed_dir.is_dir()

        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_SAMPLE_PLUGIN_ID,
            column=1,
        )
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.toggle_btn"},
            description="toggle button enabled for disable",
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_for_status(
            session,
            lambda text: f"Disabled plugin '{_SAMPLE_PLUGIN_ID}'" in text,
            description="plugin disabled confirmation",
        )

        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_SAMPLE_PLUGIN_ID,
            column=1,
        )
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.toggle_btn"},
            description="toggle button enabled for re-enable",
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_for_status(
            session,
            lambda text: f"Enabled plugin '{_SAMPLE_PLUGIN_ID}'" in text,
            description="plugin enabled confirmation",
        )

        v2_scenario = build_catalog_scenario(
            tmp_path / "catalog_v2",
            plugin_id=_SAMPLE_PLUGIN_ID,
            version="2.0.0",
            release_tag="v2.0.0",
            marker_value="v2",
        )
        write_mock_services_config(config_path, catalog=v2_scenario)

        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.check_updates_btn"},
            description="check updates button enabled",
        )
        client.click({"ui_id": "dialog.plugins.check_updates_btn"})
        update_check_status = _wait_for_status(
            session,
            lambda text: "Updates available" in text,
            description="plugin update available status",
        )
        assert "2.0.0" in update_check_status

        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_SAMPLE_PLUGIN_ID,
            column=1,
        )
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.update_selected_btn"},
            description="update selected button enabled",
        )
        client.click({"ui_id": "dialog.plugins.update_selected_btn"})
        updated_status = _wait_for_status(
            session,
            lambda text: "Updated" in text and "2.0.0" in text,
            description="plugin update to v2.0.0 completion",
        )
        assert _SAMPLE_PLUGIN_ID in updated_status
        details = str(client.get_widget_info({"ui_id": "dialog.plugins.details"}).get("text") or "")
        assert "v2.0.0" in details

        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_SAMPLE_PLUGIN_ID,
            column=1,
        )
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.remove_btn"},
            description="uninstall button enabled",
        )
        client.click({"ui_id": "dialog.plugins.remove_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.plugins")

        _wait_for_status(
            session,
            lambda text: f"Uninstalled plugin '{_SAMPLE_PLUGIN_ID}'" in text,
            description="plugin uninstall confirmation",
        )
        assert not installed_dir.exists()
    finally:
        _dismiss_active_modal_if_any(session)


def test_plugin_catalog_rejects_corrupt_sha256(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "mock_services.json"
    bad_scenario = build_catalog_scenario(
        tmp_path / "catalog_bad",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        corrupt_sha256=True,
        marker_value="bad",
    )
    write_mock_services_config(config_path, catalog=bad_scenario)

    session = _launch_with_catalog(studio_launcher, config_path)
    client = session.client
    installed_dir = session.config_dir / "plugins" / _SAMPLE_PLUGIN_ID

    try:
        _open_plugins_dialog(session)
        _select_catalog_plugin(session, _SAMPLE_PLUGIN_ID)

        client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
        status = _wait_for_status(
            session,
            lambda text: "Catalog install failed" in text,
            description="corrupt SHA-256 catalog install failure status",
        )
        assert "sha-256" in status.lower()

        modal = client.wait_for_modal(class_name="QMessageBox")
        assert modal.get("class") == "QMessageBox"
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.plugins")

        assert not installed_dir.exists()
    finally:
        _dismiss_active_modal_if_any(session)
