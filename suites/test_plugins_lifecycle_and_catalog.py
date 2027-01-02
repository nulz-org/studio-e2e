"""Live out-of-process E2E tests for PluginManagerDialog and catalog lifecycle."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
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


def _modal_button_texts(session: StudioSession) -> set[str]:
    buttons = session.client.dialog_action("info").get("buttons")
    assert isinstance(buttons, list), f"Expected modal buttons list, got {buttons!r}"
    return {str(b.get("text", "")).replace("&", "").strip() for b in buttons if isinstance(b, dict)}


def _skip(reason: str) -> None:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _run_offscreen_studio_probe(
    studio_dir: Path,
    studio_python: Path,
    script: str,
    *,
    env_root: Path,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NULZ_")}
    home_dir = env_root / "home"
    for d in (
        home_dir,
        env_root / "config",
        env_root / "cache",
        env_root / "data",
        env_root / "appdata",
        env_root / "localappdata",
    ):
        d.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "QT_QPA_PLATFORM": "offscreen",
            "HOME": str(home_dir),
            "USERPROFILE": str(home_dir),
            "XDG_CONFIG_HOME": str(env_root / "config"),
            "XDG_CACHE_HOME": str(env_root / "cache"),
            "XDG_DATA_HOME": str(env_root / "data"),
            "APPDATA": str(env_root / "appdata"),
            "LOCALAPPDATA": str(env_root / "localappdata"),
        }
    )
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    prefixes = [str(sdk_src)] if sdk_src.is_dir() else []
    prefixes.extend([str(studio_dir), str(REPO_ROOT)])
    env["PYTHONPATH"] = os.pathsep.join([*prefixes, *parts])
    proc = subprocess.run(
        [str(studio_python), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    assert proc.returncode == 0, (
        f"studio_python probe failed (rc={proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output from studio_python; stderr:\n{proc.stderr}"
    parsed = json.loads(lines[-1])
    assert isinstance(parsed, dict)
    return parsed


def test_missing_rom_defs_prompt_opens_plugins_catalog_tab(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    """Verify missing/unmatched ROM defs prompt offers Browse Official Plugins -> Catalog tab."""
    config_path = tmp_path / "mock_services_rom_onboarding.json"
    scenario = build_catalog_scenario(
        tmp_path / "catalog_rom_defs",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="romdefs",
    )
    scenario["entries"][0]["capabilities"] = ["rom_definition_source", "rom_image_resolver"]
    write_mock_services_config(config_path, catalog=scenario)

    other_xml = tmp_path / "other_rom_only.xml"
    other_xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<roms>\n"
        "  <rom>\n"
        "    <romid>\n"
        "      <xmlid>E2E_OTHER_99</xmlid>\n"
        "      <internalidaddress>0000</internalidaddress>\n"
        "      <internalidstring>OTHER99</internalidstring>\n"
        "      <filesize>256</filesize>\n"
        "      <endian>big</endian>\n"
        "    </romid>\n"
        "  </rom>\n"
        "</roms>\n",
        encoding="utf-8",
    )
    unmatched_bin = tmp_path / "unmatched_rom.bin"
    unmatched_bin.write_bytes(b"\x00" * 256)

    session = _launch_with_catalog(studio_launcher, config_path)
    client = session.client

    try:
        # 1. With no definitions loaded, Open ROM prompts to browse Official Plugins -> Catalog.
        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QMessageBox")
        btns_no_defs = _modal_button_texts(session)
        assert "Browse Official Plugins..." in btns_no_defs, btns_no_defs
        client.dialog_action("button", button="Browse Official Plugins...")
        client.wait_for_modal(ui_id="dialog.plugins")
        client.wait_for({"ui_id": "dialog.plugins.tabs"})
        assert client.get_widget_info({"ui_id": "dialog.plugins.tabs"})["current_index"] == 1
        client.dialog_action("reject")
        client.wait_for_no_modal()

        # 2. Load a non-matching XML definition, then open an unrecognized ROM image ->
        #    Open ROM Error prompt also offers Browse Official Plugins -> Catalog tab.
        client.trigger_action(ui_id="menu.rom.def_manager", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        client.click({"ui_id": "dialog.rom_defs.add_file_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=other_xml, accept=True)
        client.wait_for_modal(ui_id="dialog.rom_defs")
        client.dialog_action("accept")
        client.wait_for_no_modal()

        client.trigger_action(ui_id="menu.rom.open", async_dispatch=True)
        client.wait_for_modal(class_name="QFileDialog")
        client.dialog_action("set_file", file_path=unmatched_bin, accept=True)
        client.wait_for_modal(class_name="QMessageBox")
        btns_unmatched = _modal_button_texts(session)
        assert "Browse Official Plugins..." in btns_unmatched, btns_unmatched
        assert "Definition Manager..." in btns_unmatched, btns_unmatched
        client.dialog_action("button", button="Browse Official Plugins...")
        client.wait_for_modal(ui_id="dialog.plugins")
        client.wait_for({"ui_id": "dialog.plugins.tabs"})
        assert client.get_widget_info({"ui_id": "dialog.plugins.tabs"})["current_index"] == 1
        client.dialog_action("reject")
        client.wait_for_no_modal()
    finally:
        _dismiss_active_modal_if_any(session)


def test_plugin_manager_zero_external_catalog_default_and_onboarding_toast_probe(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    """Verify zero-external Catalog tab default, menu/summary copy, and onboarding toast guard."""
    if studio_bin is not None:
        _skip("studio_python offscreen probe skipped when testing packaged --studio-bin")

    probe_dir = tmp_path / "zero_external_probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    probe_script = textwrap.dedent(
        f"""\
        import json
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from PySide6.QtWidgets import QApplication

        from nulz import cli
        from nulz.plugins.catalog import CatalogEntry
        from nulz.qt_ui._shell_onboarding import PLUGIN_CATALOG_ONBOARDING_TOAST_KEY
        from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
        from nulz.qt_ui.shell import DashboardMainWindow

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            app = QApplication([])

        base = Path({str(probe_dir)!r})
        settings_path = base / "settings.json"
        plugins_dir = base / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)

        entries = (
            CatalogEntry(
                plugin_id="acme.platform.one",
                name="Acme Platform One",
                description="Official synthetic catalog pack one.",
                author="Acme",
                github_repo="acme-org/platform-one",
                asset_prefix="acme-platform-one",
                capabilities=("rom_definition_source", "checksum", "flash"),
                tags=("platform",),
            ),
            CatalogEntry(
                plugin_id="acme.platform.two",
                name="Acme Platform Two",
                description="Official synthetic catalog pack two.",
                author="Acme",
                github_repo="acme-org/platform-two",
                asset_prefix="acme-platform-two",
                capabilities=("rom_definition_source", "checksum"),
                tags=("platform",),
            ),
        )

        plan = cli.parse_cli(
            [
                "--demo",
                "--no-auto-connect",
                "--no-log-file",
                "--settings",
                str(settings_path),
                "--plugin-dir",
                str(plugins_dir),
            ]
        )
        assert isinstance(plan, cli.LaunchDashboard)
        win = DashboardMainWindow(plan)
        try:
            with mock.patch.object(win, "_load_catalog_entries_local_safe", return_value=entries):
                win._sync_menu_states(force=True)
                menu_text_zero = win._menu_actions["tools.plugins"].text()

                dlg_auto = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    catalog_entries=entries,
                    initial_tab=None,
                    parent=win,
                )
                try:
                    auto_tab_idx = dlg_auto.tabs.currentIndex()
                    summary_text = dlg_auto.summary_label.text()
                finally:
                    dlg_auto.close()

                dlg_explicit = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    catalog_entries=entries,
                    initial_tab="installed",
                    parent=win,
                )
                try:
                    explicit_tab_idx = dlg_explicit.tabs.currentIndex()
                finally:
                    dlg_explicit.close()

                offscreen_shown = win._maybe_show_first_run_plugin_hint(qpa_platform="offscreen")
                offscreen_has_toast = win.toasts.has_toast(PLUGIN_CATALOG_ONBOARDING_TOAST_KEY)

                desktop_shown = win._maybe_show_first_run_plugin_hint(qpa_platform="windows")
                desktop_has_toast = win.toasts.has_toast(PLUGIN_CATALOG_ONBOARDING_TOAST_KEY)
                toast_entry = next(
                    e
                    for e in win.toasts._entries
                    if e[0].property("toast_key") == PLUGIN_CATALOG_ONBOARDING_TOAST_KEY
                )
                toast_text = toast_entry[1].text()
                assert toast_entry[3] is not None
                toast_entry[3].click()
                app.processEvents()

                after_dismiss_has_toast = win.toasts.has_toast(PLUGIN_CATALOG_ONBOARDING_TOAST_KEY)
                dismissed_persisted = bool(win.controller.settings.plugin_catalog_hint_dismissed)
                resurface_after_dismiss = win._maybe_show_first_run_plugin_hint(
                    qpa_platform="windows"
                )

                win.controller.store_settings(plugin_catalog_hint_dismissed=False)
                fake_ext = SimpleNamespace(
                    plugin_id="acme.external",
                    manifest=SimpleNamespace(builtin=False),
                    source="external",
                    state="loaded",
                    owned_capabilities={{}},
                )
                with mock.patch.object(win.plugin_host, "statuses", return_value=(fake_ext,)):
                    suppressed_with_external = win._maybe_show_first_run_plugin_hint(
                        qpa_platform="windows"
                    )
                    win._sync_menu_states(force=True)
                    menu_text_with_ext = win._menu_actions["tools.plugins"].text()

            print(
                json.dumps(
                    {{
                        "menu_text_zero": menu_text_zero,
                        "auto_tab_idx": auto_tab_idx,
                        "explicit_tab_idx": explicit_tab_idx,
                        "summary_text": summary_text,
                        "offscreen_shown": offscreen_shown,
                        "offscreen_has_toast": offscreen_has_toast,
                        "desktop_shown": desktop_shown,
                        "desktop_has_toast": desktop_has_toast,
                        "toast_text": toast_text,
                        "after_dismiss_has_toast": after_dismiss_has_toast,
                        "dismissed_persisted": dismissed_persisted,
                        "resurface_after_dismiss": resurface_after_dismiss,
                        "suppressed_with_external": suppressed_with_external,
                        "menu_text_with_ext": menu_text_with_ext,
                    }}
                )
            )
        finally:
            win.shutdown()
        """
    )
    res = _run_offscreen_studio_probe(
        studio_dir, studio_python, probe_script, env_root=tmp_path / "probe_env"
    )
    assert res["menu_text_zero"] == "Plugins... (2 available)", res
    assert res["auto_tab_idx"] == 1, res
    assert res["explicit_tab_idx"] == 0, res
    assert "2 official available in Catalog" in str(res["summary_text"]), res
    assert res["offscreen_shown"] is False, res
    assert res["offscreen_has_toast"] is False, res
    assert res["desktop_shown"] is True, res
    assert res["desktop_has_toast"] is True, res
    toast_text = str(res["toast_text"])
    assert "Plugin Catalog" in toast_text, toast_text
    assert "Acme Platform One" not in toast_text, toast_text
    assert "acme.platform.one" not in toast_text, toast_text
    assert res["after_dismiss_has_toast"] is False, res
    assert res["dismissed_persisted"] is True, res
    assert res["resurface_after_dismiss"] is False, res
    assert res["suppressed_with_external"] is False, res
    assert res["menu_text_with_ext"] == "Plugins...", res
