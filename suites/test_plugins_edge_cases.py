"""E2E tests for PluginManagerDialog edge cases, recovery, rollback, and starter plugin."""

from __future__ import annotations

import json
import time
import zipfile
from typing import TYPE_CHECKING, Any, Literal, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import (
    build_broken_plugin_zip,
    build_incompatible_catalog_scenario,
    build_invalid_plugin_zip,
    build_sample_plugin_zip,
    build_sha256sums_text,
    install_sample_plugin_dir,
    write_mock_services_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_SAMPLE_PLUGIN_ID = "e2e.sample.catalog"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_MOCK_SERVICES_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _skip_case(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    for _ in range(5):
        if session.process.poll() is not None:
            return
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    if session.process.poll() is None:
        session.client.wait_for_no_modal()


def _open_plugins_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.plugins")
    session.client.wait_for({"ui_id": "dialog.plugins.tabs"})
    session.client.wait_for({"ui_id": "dialog.plugins.table"})


def _modal_label_texts(session: StudioSession) -> list[str]:
    res = session.client.query({"class_name": "QLabel", "scope": "modal"})
    matches = res.get("matches", [])
    if not isinstance(matches, list):
        return []
    return [str(item.get("text") or "") for item in matches if isinstance(item, dict)]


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


def _find_plugin_record(host_info: dict[str, Any], plugin_id: str) -> dict[str, Any] | None:
    plugins = host_info.get("plugins", [])
    if not isinstance(plugins, list):
        return None
    for rec in plugins:
        if isinstance(rec, dict) and rec.get("plugin_id") == plugin_id:
            return rec
    return None


def _wait_for_plugin_state(
    session: StudioSession,
    plugin_id: str,
    *,
    state: str,
    version: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_rec: dict[str, Any] | None = None
    while True:
        last_rec = _find_plugin_record(session.client.get_plugin_host_info(), plugin_id)
        if (
            last_rec is not None
            and last_rec.get("state") == state
            and (version is None or last_rec.get("version") == version)
        ):
            return last_rec
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for plugin {plugin_id!r} "
                f"state={state!r} version={version!r}; last_rec={last_rec!r}"
            )
        time.sleep(0.05)


def _write_custom_api_plugin_dir(
    dest_dir: Path,
    *,
    plugin_id: str,
    name: str,
    version: str = "1.0.0",
    api_version: str = "99.0",
    pkg_name: str = "e2e_custom_api",
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    pkg_dir = dest_dir / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "plugin.toml").write_text(
        "[plugin]\n"
        f"id = {json.dumps(plugin_id)}\n"
        f"name = {json.dumps(name)}\n"
        f"version = {json.dumps(version)}\n"
        f"api_version = {json.dumps(api_version)}\n"
        f"entrypoint = {json.dumps(f'{pkg_name}:CustomApiPlugin')}\n"
        'capabilities = ["logparam_alias"]\n'
        "default_enabled = true\n"
        f'description = "Plugin declaring API {api_version}."\n',
        encoding="utf-8",
    )
    (pkg_dir / "__init__.py").write_text(
        "from __future__ import annotations\n"
        "from typing import Any\n"
        "from nulz_studio_sdk import PluginManifest\n\n"
        "class CustomApiPlugin:\n"
        "    manifest = PluginManifest(\n"
        f"        plugin_id={json.dumps(plugin_id)},\n"
        f"        name={json.dumps(name)},\n"
        f"        version={json.dumps(version)},\n"
        f"        api_version={json.dumps(api_version)},\n"
        '        capabilities=("logparam_alias",),\n'
        "        default_enabled=True,\n"
        "    )\n\n"
        "    def register_core(self, ctx: Any) -> None:\n"
        '        ctx.register_logparam_aliases({"e2e_custom_api": "rpm"})\n',
        encoding="utf-8",
    )
    return dest_dir


def _unpack_sample_plugin_without_meta(
    parent_dir: Path,
    *,
    plugin_id: str,
    version: str,
    marker_value: str,
) -> Path:
    dest_dir, _sha = install_sample_plugin_dir(
        parent_dir,
        plugin_id=plugin_id,
        name=f"Local {plugin_id}",
        version=version,
        release_tag=f"v{version}",
        marker_value=marker_value,
    )
    meta_file = dest_dir / ".install-meta.json"
    meta_file.unlink(missing_ok=True)
    return dest_dir


def _build_broken_catalog_scenario(
    scenario_dir: Path,
    *,
    plugin_id: str,
    version: str,
    release_tag: str,
    fail_in: Literal["register_core", "register_ui"],
    repo: str = "nulz-org/e2e-sample-plugin",
) -> dict[str, Any]:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    slug = plugin_id.replace(".", "-")
    asset_prefix = f"{slug}-"
    asset_suffix = ".zip"
    asset_name = f"{asset_prefix}{version}{asset_suffix}"
    zip_path = scenario_dir / asset_name
    _zip_out, sha = build_broken_plugin_zip(
        zip_path,
        plugin_id=plugin_id,
        version=version,
        fail_in=fail_in,
        error_message=f"intentional broken v2 in {fail_in}",
    )
    sums_path = scenario_dir / "SHA256SUMS.txt"
    sums_path.write_text(build_sha256sums_text([(asset_name, sha)]), encoding="utf-8")

    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    asset_url = f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{release_tag}/SHA256SUMS.txt"
    releases_payload = [
        {
            "tag_name": release_tag,
            "name": f"{plugin_id} {release_tag}",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-02-01T12:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
            "body": f"Broken v2 release ({fail_in}) for rollback verification.",
            "assets": [
                {
                    "name": asset_name,
                    "browser_download_url": asset_url,
                    "size": zip_path.stat().st_size,
                    "content_type": "application/zip",
                    "digest": f"sha256:{sha}",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": sums_url,
                    "size": sums_path.stat().st_size,
                    "content_type": "text/plain",
                },
            ],
        }
    ]
    releases_path = scenario_dir / "broken-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
    return {
        "entries": [
            {
                "plugin_id": plugin_id,
                "name": "E2E Sample Catalog Plugin",
                "description": "Synthetic catalog test plugin.",
                "author": "nulz-e2e",
                "github_repo": repo,
                "asset_prefix": asset_prefix,
                "asset_suffix": asset_suffix,
                "api_version": "1.0",
                "capabilities": ["logparam_alias"],
                "homepage": f"https://github.com/{repo}",
                "tags": ["e2e"],
            }
        ],
        "routes": {
            api_url: {
                "file_path": str(releases_path),
                "content_type": "application/json",
                "status": 200,
            },
            asset_url: {
                "file_path": str(zip_path),
                "content_type": "application/zip",
                "status": 200,
            },
            sums_url: {
                "file_path": str(sums_path),
                "content_type": "text/plain; charset=utf-8",
                "status": 200,
            },
        },
        "sha256": sha,
    }


def _select_file_in_modal(session: StudioSession, path: Path) -> None:
    session.client.wait_for_modal(class_name="QFileDialog")
    session.client.dialog_action("set_file", file_path=path, accept=True)


def _find_ext_toolbar_label(session: StudioSession, text: str) -> list[dict[str, Any]]:
    # Note: QLabel("STARTER", visible_main_window) starts with isHidden()=True during live
    # install, so _register_topbar_widget mounts its QAction hidden until startup/reload.
    res = session.client.query(
        {
            "class_name": "QLabel",
            "text": text,
            "within": {"ui_id": "shell.toolbar.ext"},
            "visible_only": False,
        }
    )
    matches = res.get("matches", [])
    return [m for m in matches if isinstance(m, dict)] if isinstance(matches, list) else []


def test_local_plugin_zip_overwrite_and_folder_install(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    zip_v1, _ = build_sample_plugin_zip(
        tmp_path / "e2e-local-zip-1.0.0.zip",
        plugin_id="e2e.local.zip",
        name="E2E Local Zip Plugin",
        version="1.0.0",
        marker_value="zip_v1",
    )
    zip_v2, _ = build_sample_plugin_zip(
        tmp_path / "e2e-local-zip-2.0.0.zip",
        plugin_id="e2e.local.zip",
        name="E2E Local Zip Plugin",
        version="2.0.0",
        marker_value="zip_v2",
    )
    folder_plugin = _unpack_sample_plugin_without_meta(
        tmp_path / "folder_src",
        plugin_id="e2e.local.dir",
        version="1.0.0",
        marker_value="dir_v1",
    )

    session = studio_launcher(demo=True)
    client = session.client
    try:
        _open_plugins_dialog(session)

        # Install valid .zip archive via non-native QFileDialog.
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        _select_file_in_modal(session, zip_v1)
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_for_status(
            session,
            lambda text: "Installed and loaded" in text and "1.0.0" in text,
            description="local zip v1.0.0 install",
        )
        _wait_for_plugin_state(session, "e2e.local.zip", state="loaded", version="1.0.0")

        # Re-install same plugin ID -> Overwrite prompt -> Cancel preserves v1.0.0.
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        _select_file_in_modal(session, zip_v2)
        client.wait_for_modal(class_name="QMessageBox")
        labels = _modal_label_texts(session)
        assert any("already installed" in text.lower() for text in labels)
        assert any("replace the existing installed plugin" in text.lower() for text in labels)
        client.dialog_action("button", button="No")
        client.wait_for_modal(ui_id="dialog.plugins")
        rec_after_cancel = _find_plugin_record(client.get_plugin_host_info(), "e2e.local.zip")
        assert rec_after_cancel is not None
        assert rec_after_cancel["state"] == "loaded"
        assert rec_after_cancel["version"] == "1.0.0"

        # Re-install same plugin ID -> Overwrite prompt -> Yes replaces with v2.0.0.
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        _select_file_in_modal(session, zip_v2)
        client.wait_for_modal(class_name="QMessageBox")
        client.dialog_action("button", button="Yes")
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_for_status(
            session,
            lambda text: "Installed and loaded" in text and "2.0.0" in text,
            description="local zip v2.0.0 overwrite",
        )
        _wait_for_plugin_state(session, "e2e.local.zip", state="loaded", version="2.0.0")

        # Install valid unpacked plugin directory via install_dir_btn.
        client.click({"ui_id": "dialog.plugins.install_dir_btn"}, async_dispatch=True)
        _select_file_in_modal(session, folder_plugin)
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_for_status(
            session,
            lambda text: "Installed and loaded" in text and "e2e.local.dir" in text,
            description="local directory plugin install",
        )
        _wait_for_plugin_state(session, "e2e.local.dir", state="loaded", version="1.0.0")
        assert (session.config_dir / "plugins" / "e2e.local.dir").is_dir()
    finally:
        _dismiss_active_modal_if_any(session)


def test_invalid_plugin_zips_rejected_without_breaking_host(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    missing_manifest_zip, _ = build_invalid_plugin_zip(
        tmp_path / "missing-manifest.zip",
        kind="missing_manifest",
    )
    bad_toml_zip, _ = build_invalid_plugin_zip(
        tmp_path / "bad-toml.zip",
        kind="bad_toml",
    )

    session = studio_launcher(demo=True)
    client = session.client
    try:
        _open_plugins_dialog(session)
        for invalid_zip in (missing_manifest_zip, bad_toml_zip):
            client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
            _select_file_in_modal(session, invalid_zip)
            client.wait_for_modal(class_name="QMessageBox")
            labels = _modal_label_texts(session)
            assert any("plugin install rejected" in text.lower() for text in labels), labels
            client.dialog_action("accept")
            client.wait_for_modal(ui_id="dialog.plugins")

        host_info = client.get_plugin_host_info()
        loaded = set(host_info["loaded_plugin_ids"])
        assert "core.workbench" in loaded
        assert "nulz.e2e.bridge" in loaded
    finally:
        _dismiss_active_modal_if_any(session)


def test_incompatible_api_version_in_installed_and_catalog(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_incompat"
    plugins_dir = case_dir / "config" / "plugins"
    _write_custom_api_plugin_dir(
        plugins_dir / "e2e.incompat.local",
        plugin_id="e2e.incompat.local",
        name="E2E Incompatible Local Plugin",
        api_version="99.0",
        pkg_name="e2e_incompat_local",
    )
    incompat_catalog = build_incompatible_catalog_scenario(
        tmp_path / "incompat_catalog",
        plugin_id="e2e.incompat.catalog",
        api_version="99.0",
    )
    config_path = tmp_path / "mock_services.json"
    write_mock_services_config(config_path, catalog=incompat_catalog)

    session = studio_launcher(
        case_dir=case_dir,
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )
    client = session.client
    try:
        rec = _wait_for_plugin_state(session, "e2e.incompat.local", state="incompatible")
        assert "99.0" in str(rec.get("error") or "")
        assert "e2e.incompat.local" not in set(client.get_plugin_host_info()["loaded_plugin_ids"])

        _open_plugins_dialog(session)
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text="e2e.incompat.local",
            column=1,
        )
        details = str(client.get_widget_info({"ui_id": "dialog.plugins.details"}).get("text") or "")
        assert "incompatible" in details.lower()
        assert "99.0" in details
        assert client.get_widget_info({"ui_id": "dialog.plugins.toggle_btn"})["enabled"] is False

        client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        client.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text="e2e.incompat.catalog",
            column=1,
        )
        cat_details = str(
            client.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text") or ""
        )
        assert "incompatible" in cat_details.lower()
        assert "99.0" in cat_details
        assert (
            client.get_widget_info({"ui_id": "dialog.plugins.install_catalog_btn"})["enabled"]
            is False
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_duplicate_id_builtin_protection_and_cli_disable(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "dup_a"
    dir_b = tmp_path / "dup_b"
    _unpack_sample_plugin_without_meta(
        dir_a,
        plugin_id="e2e.dup.plugin",
        version="1.0.0",
        marker_value="dup_a",
    )
    _unpack_sample_plugin_without_meta(
        dir_b,
        plugin_id="e2e.dup.plugin",
        version="2.0.0",
        marker_value="dup_b",
    )
    builtin_collision_zip, _ = build_sample_plugin_zip(
        tmp_path / "dbc-can-collision.zip",
        plugin_id="dbc_can",
        name="Colliding DBC Plugin",
        version="9.9.9",
        marker_value="collision",
    )

    session = studio_launcher(
        case_dir=tmp_path / "case_protection",
        demo=True,
        extra_plugin_dirs=(dir_a, dir_b),
    )
    client = session.client
    try:
        host_info = client.get_plugin_host_info()
        plugins = host_info["plugins"]
        loaded_ids = set(host_info["loaded_plugin_ids"])
        assert "e2e.dup.plugin" in loaded_ids
        dup_records = [
            rec
            for rec in plugins
            if isinstance(rec, dict)
            and str(rec.get("plugin_id") or "").startswith("e2e.dup.plugin@")
        ]
        assert dup_records, f"Expected duplicate conflict record, got {plugins!r}"
        assert dup_records[0]["state"] == "failed"
        assert "duplicate plugin_id" in str(dup_records[0]["error"]).lower()

        _open_plugins_dialog(session)

        # core.workbench cannot be disabled or removed.
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text="core.workbench",
            column=1,
        )
        assert client.get_widget_info({"ui_id": "dialog.plugins.toggle_btn"})["enabled"] is False
        assert client.get_widget_info({"ui_id": "dialog.plugins.remove_btn"})["enabled"] is False

        # Built-in plugins cannot be removed.
        present_builtins = [
            pid
            for pid in ("dbc_can", "uds_flash", "subaru")
            if _find_plugin_record(host_info, pid) is not None
        ]
        assert "dbc_can" in present_builtins
        for builtin_id in present_builtins:
            client.select_list_item(
                {"ui_id": "dialog.plugins.table"},
                text=builtin_id,
                column=1,
            )
            assert (
                client.get_widget_info({"ui_id": "dialog.plugins.remove_btn"})["enabled"] is False
            )

        # Installing a zip whose plugin ID collides with built-in dbc_can is blocked.
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        _select_file_in_modal(session, builtin_collision_zip)
        client.wait_for_modal(class_name="QMessageBox")
        labels = _modal_label_texts(session)
        assert any("reserved by a built-in plugin" in text.lower() for text in labels), labels
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.plugins")
        dbc_rec = _find_plugin_record(client.get_plugin_host_info(), "dbc_can")
        assert dbc_rec is not None
        assert dbc_rec["state"] == "loaded"
    finally:
        _dismiss_active_modal_if_any(session)

    # CLI --disable-plugin blocks re-enabling in PluginManagerDialog.
    cli_session = studio_launcher(
        case_dir=tmp_path / "case_cli_disable",
        demo=True,
        extra_args=("--disable-plugin", "dbc_can"),
    )
    cli_client = cli_session.client
    try:
        disabled_rec = _wait_for_plugin_state(cli_session, "dbc_can", state="disabled")
        assert disabled_rec["state"] == "disabled"
        assert "dbc_can" not in set(cli_client.get_plugin_host_info()["loaded_plugin_ids"])

        _open_plugins_dialog(cli_session)
        cli_client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text="dbc_can",
            column=1,
        )
        assert (
            cli_client.get_widget_info({"ui_id": "dialog.plugins.toggle_btn"})["enabled"] is False
        )
        details = str(
            cli_client.get_widget_info({"ui_id": "dialog.plugins.details"}).get("text") or ""
        )
        assert "disabled via --disable-plugin" in details.lower()
    finally:
        _dismiss_active_modal_if_any(cli_session)


def test_interrupted_swap_recovery_on_startup(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_recovery"
    plugins_dir = case_dir / "config" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)

    # Orphaned backup directory -> restored to e2e.recover.dir.
    staging_dir = tmp_path / "staging"
    src_dir = _unpack_sample_plugin_without_meta(
        staging_dir,
        plugin_id="e2e.recover.dir",
        version="1.0.0",
        marker_value="rec_dir",
    )
    backup_dir = plugins_dir / ".plugin_backup_e2e.recover.dir_deadbeef"
    src_dir.rename(backup_dir)

    # Orphaned backup zip -> restored to e2e.recover.zip.zip.
    backup_zip = plugins_dir / ".plugin_backup_e2e.recover.zip_cafebabe.zip"
    build_sample_plugin_zip(
        backup_zip,
        plugin_id="e2e.recover.zip",
        name="Recovered Zip Plugin",
        version="1.0.0",
        marker_value="rec_zip",
    )

    # Existing target directory must NOT be clobbered by its backup entry.
    _unpack_sample_plugin_without_meta(
        plugins_dir,
        plugin_id="e2e.keep.target",
        version="2.0.0",
        marker_value="keep_v2",
    )
    keep_backup_src = _unpack_sample_plugin_without_meta(
        staging_dir,
        plugin_id="e2e.keep.target",
        version="1.0.0",
        marker_value="keep_v1",
    )
    keep_backup_dir = plugins_dir / ".plugin_backup_e2e.keep.target_11111111"
    keep_backup_src.rename(keep_backup_dir)

    session = studio_launcher(case_dir=case_dir, demo=True)
    try:
        _wait_for_plugin_state(session, "e2e.recover.dir", state="loaded", version="1.0.0")
        _wait_for_plugin_state(session, "e2e.recover.zip", state="loaded", version="1.0.0")
        _wait_for_plugin_state(session, "e2e.keep.target", state="loaded", version="2.0.0")

        assert (plugins_dir / "e2e.recover.dir").is_dir()
        assert not backup_dir.exists()
        assert (plugins_dir / "e2e.recover.zip.zip").is_file()
        assert not backup_zip.exists()
        assert keep_backup_dir.is_dir()
        assert 'version = "2.0.0"' in (plugins_dir / "e2e.keep.target" / "plugin.toml").read_text(
            encoding="utf-8"
        )
    finally:
        _dismiss_active_modal_if_any(session)


@pytest.mark.parametrize("fail_in", ["register_core", "register_ui"])
def test_transactional_rollback_on_broken_v2_update(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
    fail_in: Literal["register_core", "register_ui"],
) -> None:
    case_dir = tmp_path / f"case_rollback_{fail_in}"
    plugins_dir = case_dir / "config" / "plugins"
    installed_dir, _initial_sha = install_sample_plugin_dir(
        plugins_dir,
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )
    broken_catalog = _build_broken_catalog_scenario(
        tmp_path / f"broken_v2_{fail_in}",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="2.0.0",
        release_tag="v2.0.0",
        fail_in=fail_in,
    )
    config_path = tmp_path / f"mock_services_{fail_in}.json"
    write_mock_services_config(config_path, catalog=broken_catalog)

    session = studio_launcher(
        case_dir=case_dir,
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )
    client = session.client
    try:
        _wait_for_plugin_state(session, _SAMPLE_PLUGIN_ID, state="loaded", version="1.0.0")
        _open_plugins_dialog(session)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.check_updates_btn"},
            description="check updates button enabled",
        )
        client.click({"ui_id": "dialog.plugins.check_updates_btn"})
        _wait_for_status(
            session,
            lambda text: "Updates available" in text and "2.0.0" in text,
            description="broken v2 update discovered",
        )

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
        client.wait_for_modal(class_name="QMessageBox", timeout=15.0)
        labels = _modal_label_texts(session)
        assert any("plugin update failed" in text.lower() for text in labels), labels
        assert any("intentional broken v2" in text.lower() for text in labels), labels
        client.dialog_action("accept")
        client.wait_for_modal(ui_id="dialog.plugins")

        rec = _wait_for_plugin_state(session, _SAMPLE_PLUGIN_ID, state="loaded", version="1.0.0")
        assert not rec.get("error")
        assert not rec.get("ui_error")
        assert 'version = "1.0.0"' in (installed_dir / "plugin.toml").read_text(encoding="utf-8")
    finally:
        _dismiss_active_modal_if_any(session)


def test_reference_starter_template_loads_and_unloads_pill(
    studio_launcher: Callable[..., StudioSession],
    studio_dir: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        _skip_case("starter_template requires source checkout")
    starter_dir = studio_dir / "nulz" / "plugins" / "starter_template"
    if not (starter_dir / "plugin.toml").is_file():
        _skip_case(f"starter_template directory not available at {starter_dir}")

    starter_zip = tmp_path / "example-starter-1.0.0.zip"
    with zipfile.ZipFile(starter_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_name in ("plugin.toml", "plugin.py"):
            info = zipfile.ZipInfo(filename=file_name, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (starter_dir / file_name).read_bytes())

    session = studio_launcher(demo=True)
    client = session.client
    try:
        _open_plugins_dialog(session)
        client.click({"ui_id": "dialog.plugins.install_zip_btn"}, async_dispatch=True)
        _select_file_in_modal(session, starter_zip)
        client.wait_for_modal(ui_id="dialog.plugins")
        _wait_for_status(
            session,
            lambda text: "Installed and loaded" in text and "Starter Example Plugin" in text,
            description="starter plugin installed and loaded",
        )

        client.dialog_action("reject")
        client.wait_for_no_modal()

        rec = _wait_for_plugin_state(session, "example.starter", state="loaded", version="1.0.0")
        assert rec["ui_loaded"] is True
        registries = client.get_plugin_host_info()["registries"]
        assert "example.starter.events" in registries["event_rules"]
        assert "example-starter-overview" in registries["presets"]

        deadline = time.monotonic() + 10.0
        while not _find_ext_toolbar_label(session, "STARTER"):
            if time.monotonic() >= deadline:
                raise AssertionError("Expected STARTER status pill in shell.toolbar.ext")
            time.sleep(0.05)

        _open_plugins_dialog(session)
        client.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text="example.starter",
            column=1,
        )
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.plugins.toggle_btn"},
            description="disable button enabled for example.starter",
        )
        client.click({"ui_id": "dialog.plugins.toggle_btn"})
        _wait_for_status(
            session,
            lambda text: "Disabled plugin 'example.starter'" in text,
            description="example.starter disabled",
        )
        client.dialog_action("reject")
        client.wait_for_no_modal()

        _wait_for_plugin_state(session, "example.starter", state="disabled")
        registries_after = client.get_plugin_host_info()["registries"]
        assert "example.starter.events" not in registries_after["event_rules"]
        assert "example-starter-overview" not in registries_after["presets"]
        assert not _find_ext_toolbar_label(session, "STARTER")
    finally:
        _dismiss_active_modal_if_any(session)
