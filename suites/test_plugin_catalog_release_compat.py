"""Out-of-process E2E tests for per-release plugin catalog API compatibility."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import (
    build_release_compat_catalog_scenario,
    install_sample_plugin_dir,
    write_mock_services_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from harness.app_launcher import StudioSession
    from harness.bridge_client import BridgeClient

pytestmark = pytest.mark.e2e

_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_MOCK_SERVICES_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_COMPAT_PLUGIN_ID = "e2e.multi_api.catalog"
_FUTURE_PLUGIN_ID = "e2e.future_only.catalog"


def _skip_case(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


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


def _open_plugins_dialog(client: BridgeClient) -> None:
    client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
    client.wait_for_modal(ui_id="dialog.plugins")
    client.wait_for({"ui_id": "dialog.plugins.tabs"})
    client.wait_for({"ui_id": "dialog.plugins.table"})


def _wait_plugins_status(
    client: BridgeClient,
    predicate: Callable[[str], bool],
    *,
    description: str,
    timeout: float = 15.0,
) -> str:
    last_text = ""

    def _check() -> bool:
        nonlocal last_text
        info = client.get_widget_info({"ui_id": "dialog.plugins.status"})
        last_text = str(info.get("text") or "")
        return predicate(last_text)

    try:
        _wait_until(_check, timeout=timeout, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last dialog.plugins.status={last_text!r}") from exc
    return last_text


def _wait_enabled(
    client: BridgeClient,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    last_info: dict[str, Any] = {}

    def _check() -> bool:
        nonlocal last_info
        last_info = client.get_widget_info(locator)
        return bool(last_info.get("visible")) and bool(last_info.get("enabled"))

    try:
        _wait_until(_check, timeout=timeout, description=description)
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_info={last_info!r}") from exc
    return last_info


def _find_plugin_record(host_info: dict[str, Any], plugin_id: str) -> dict[str, Any] | None:
    plugins = host_info.get("plugins", [])
    if not isinstance(plugins, list):
        return None
    for rec in plugins:
        if isinstance(rec, dict) and rec.get("plugin_id") == plugin_id:
            return rec
    return None


def _wait_plugin_state(
    client: BridgeClient,
    plugin_id: str,
    *,
    state: str,
    version: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    last_rec: dict[str, Any] | None = None

    def _check() -> bool:
        nonlocal last_rec
        last_rec = _find_plugin_record(client.get_plugin_host_info(), plugin_id)
        return bool(
            last_rec is not None
            and last_rec.get("state") == state
            and (version is None or last_rec.get("version") == version)
        )

    try:
        _wait_until(_check, timeout=timeout, description=f"{plugin_id} state={state}")
    except TimeoutError as exc:
        raise AssertionError(f"{exc}; last_rec={last_rec!r}") from exc
    assert last_rec is not None
    return last_rec


def _wait_catalog_entry_present(
    client: BridgeClient,
    plugin_id: str,
    *,
    timeout: float = 12.0,
) -> None:
    def _check() -> bool:
        try:
            client.select_list_item(
                {"ui_id": "dialog.plugins.catalog_table"},
                text=plugin_id,
                column=1,
                click=False,
            )
        except RuntimeError:
            return False
        return True

    _wait_until(_check, timeout=timeout, description=f"catalog entry {plugin_id!r} present")


def _assert_compatible_vq_details(vq_details: str) -> None:
    match = re.search(r"Required API:\s*v1\.(\d+)", vq_details)
    assert match is not None and int(match.group(1)) >= 3, vq_details
    assert "incompatible" not in vq_details.lower(), vq_details


def _run_studio_python(
    studio_dir: Path,
    studio_python: Path,
    script: str,
) -> dict[str, Any]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
    sdk_src = studio_dir / "packages" / "nulz-studio-sdk" / "src"
    prefixes = [str(studio_dir), str(REPO_ROOT)]
    if sdk_src.is_dir():
        prefixes.insert(0, str(sdk_src))
    env["PYTHONPATH"] = os.pathsep.join([*prefixes, *parts])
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


def test_plugin_catalog_per_release_api_compat_install_and_update_ui(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    multi_rules = (
        {"min_version": "1.0.0", "api_version": "1.0"},
        {"min_version": "1.8.0", "api_version": "1.1"},
        {"min_version": "1.10.0", "api_version": "1.3"},
        {"min_version": "2.0.0", "api_version": "1.99"},
    )
    multi_releases = (
        {
            "version": "2.1.0",
            "release_tag": "v2.1.0",
            "api_version": "1.99",
            "published_at": "2026-06-01T12:00:00Z",
            "marker_value": "v210",
        },
        {
            "version": "1.10.0",
            "release_tag": "v1.10.0",
            "api_version": "1.3",
            "published_at": "2026-05-01T12:00:00Z",
            "marker_value": "v110",
        },
        {
            "version": "1.9.0",
            "release_tag": "v1.9.0",
            "api_version": "1.1",
            "published_at": "2026-04-01T12:00:00Z",
            "marker_value": "v190",
        },
    )
    multi_scenario = build_release_compat_catalog_scenario(
        tmp_path / "catalog_multi",
        plugin_id=_COMPAT_PLUGIN_ID,
        name="E2E Multi-API Catalog Plugin",
        entry_api_version="1.99",
        release_api_versions=multi_rules,
        releases=multi_releases,
        repo="nulz-org/e2e-compat-plugin",
        page_size=1,
    )
    future_scenario = build_release_compat_catalog_scenario(
        tmp_path / "catalog_future",
        plugin_id=_FUTURE_PLUGIN_ID,
        name="E2E Future-Only Catalog Plugin",
        entry_api_version="1.99",
        release_api_versions=({"min_version": "1.0.0", "api_version": "1.99"},),
        releases=(
            {
                "version": "1.0.0",
                "release_tag": "v1.0.0",
                "api_version": "1.99",
                "published_at": "2026-06-01T12:00:00Z",
                "marker_value": "future",
            },
        ),
        repo="nulz-org/e2e-future-only-plugin",
    )
    combined_catalog = {
        "entries": [*multi_scenario["entries"], *future_scenario["entries"]],
        "routes": {**multi_scenario["routes"], **future_scenario["routes"]},
    }
    config_path = tmp_path / "mock_services_compat.json"
    write_mock_services_config(config_path, catalog=combined_catalog)

    # Part A: Fresh catalog install selects v1.10.0 (API 1.3), skipping incompatible v2.1.0 (1.99),
    #         while an entry with no compatible rules remains disabled as Incompatible.
    session_install = studio_launcher(
        case_dir=tmp_path / "case_compat_install",
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )
    client_install = session_install.client
    try:
        _open_plugins_dialog(client_install)
        client_install.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        client_install.wait_for({"ui_id": "dialog.plugins.catalog_table"})

        client_install.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text=_FUTURE_PLUGIN_ID,
            column=1,
        )
        future_details = str(
            client_install.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text")
            or ""
        )
        assert "incompatible" in future_details.lower()
        assert "1.99" in future_details
        assert (
            client_install.get_widget_info({"ui_id": "dialog.plugins.install_catalog_btn"})[
                "enabled"
            ]
            is False
        )

        client_install.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text=_COMPAT_PLUGIN_ID,
            column=1,
        )
        compat_details = str(
            client_install.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text")
            or ""
        )
        assert "latest releases target plugin api 1.99" in compat_details.lower()
        assert "newest release compatible with host api" in compat_details.lower()
        _wait_enabled(
            client_install,
            {"ui_id": "dialog.plugins.install_catalog_btn"},
            description="install button enabled for multi-API compatible entry",
        )

        client_install.click({"ui_id": "dialog.plugins.install_catalog_btn"})
        status = _wait_plugins_status(
            client_install,
            lambda text: "Installed and enabled" in text,
            description="multi-API plugin installed",
        )
        assert "v1.10.0" in status
        assert "2.1.0" not in status

        rec = _wait_plugin_state(
            client_install, _COMPAT_PLUGIN_ID, state="loaded", version="1.10.0"
        )
        assert rec["api_version"] == "1.3"
        meta = json.loads(
            (
                session_install.config_dir / "plugins" / _COMPAT_PLUGIN_ID / ".install-meta.json"
            ).read_text(encoding="utf-8")
        )
        assert meta["version"] == "1.10.0"
        assert meta["release_tag"] == "v1.10.0"
        assert meta["api_version"] == "1.3"
    finally:
        _dismiss_active_modal_if_any(session_install)
        session_install.stop(graceful=True, force=True)

    # Part B: Updating installed v1.9.0 (API 1.1) upgrades to v1.10.0 (API 1.3),
    #         skips v2.1.0 (API 1.99), and reports up to date on subsequent checks.
    update_case = tmp_path / "case_compat_update"
    install_sample_plugin_dir(
        update_case / "config" / "plugins",
        plugin_id=_COMPAT_PLUGIN_ID,
        name="E2E Multi-API Catalog Plugin",
        version="1.9.0",
        api_version="1.1",
        release_tag="v1.9.0",
        repo="nulz-org/e2e-compat-plugin",
        marker_value="v190",
    )
    session_update = studio_launcher(
        case_dir=update_case,
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )
    client_update = session_update.client
    try:
        rec_initial = _wait_plugin_state(
            client_update, _COMPAT_PLUGIN_ID, state="loaded", version="1.9.0"
        )
        assert rec_initial["api_version"] == "1.1"

        _open_plugins_dialog(client_update)
        _wait_enabled(
            client_update,
            {"ui_id": "dialog.plugins.check_updates_btn"},
            description="check updates button enabled",
        )
        client_update.click({"ui_id": "dialog.plugins.check_updates_btn"})
        check_status = _wait_plugins_status(
            client_update,
            lambda text: "Updates available" in text,
            description="compatible update v1.10.0 discovered",
        )
        assert "1.10.0" in check_status
        assert "2.1.0" not in check_status

        client_update.select_list_item(
            {"ui_id": "dialog.plugins.table"},
            text=_COMPAT_PLUGIN_ID,
            column=1,
        )
        _wait_enabled(
            client_update,
            {"ui_id": "dialog.plugins.update_selected_btn"},
            description="update selected button enabled",
        )
        client_update.click({"ui_id": "dialog.plugins.update_selected_btn"})
        upd_status = _wait_plugins_status(
            client_update,
            lambda text: "Updated" in text and "1.10.0" in text,
            description="upgraded to v1.10.0",
        )
        assert _COMPAT_PLUGIN_ID in upd_status
        rec_after = _wait_plugin_state(
            client_update, _COMPAT_PLUGIN_ID, state="loaded", version="1.10.0"
        )
        assert rec_after["api_version"] == "1.3"

        _wait_enabled(
            client_update,
            {"ui_id": "dialog.plugins.check_updates_btn"},
            description="check updates button re-enabled after upgrade",
        )
        client_update.click({"ui_id": "dialog.plugins.check_updates_btn"})
        _wait_plugins_status(
            client_update,
            lambda text: "up to date" in text.lower(),
            description="v1.10.0 reported up to date while v2.1.0 is API-incompatible",
        )
    finally:
        _dismiss_active_modal_if_any(session_update)
        session_update.stop(graceful=True, force=True)

    # Part C: Bundled catalog exposes nulz.vq as compatible with host API >= 1.3 without
    #         making real external GitHub API requests.
    bundled_cfg_path = tmp_path / "mock_services_bundled_only.json"
    write_mock_services_config(
        bundled_cfg_path,
        catalog={
            "entries": [],
            "cache_path": str(tmp_path / "empty-catalog-cache.json"),
        },
    )
    session_bundled = studio_launcher(
        case_dir=tmp_path / "case_bundled_catalog",
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(bundled_cfg_path)},
    )
    client_bundled = session_bundled.client
    try:
        _open_plugins_dialog(client_bundled)
        client_bundled.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        client_bundled.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        _wait_catalog_entry_present(client_bundled, "nulz.vq")
        client_bundled.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text="nulz.vq",
            column=1,
        )
        vq_details = str(
            client_bundled.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text")
            or ""
        )
        _assert_compatible_vq_details(vq_details)
        assert (
            client_bundled.get_widget_info({"ui_id": "dialog.plugins.install_catalog_btn"})[
                "enabled"
            ]
            is True
        )
    finally:
        _dismiss_active_modal_if_any(session_bundled)
        session_bundled.stop(graceful=True, force=True)

    # Part D: Live UI E2E fail-closed remote catalog overlay (works on source and packaged builds).
    overlay_cache = tmp_path / "ui-remote-overlay-cache.json"
    overlay_cfg_path = tmp_path / "mock_services_remote_overlay.json"
    blocked_url = "https://github.com/nulz-org/studio/releases/download/v2.0.0/plugin-catalog.json"
    blocked_doc = {
        "schema_version": "1.0",
        "plugins": [
            {
                "plugin_id": "nulz.vq",
                "name": "Future Incompatible VQ",
                "description": "Incompatible-only remote overlay must not replace bundled nulz.vq.",
                "author": "nulz-e2e",
                "github_repo": "nulz-org/vq",
                "asset_prefix": "nulz-plugin-vq-",
                "asset_suffix": ".zip",
                "api_version": "1.99",
            },
            {
                "plugin_id": "e2e.remote.overlay_companion",
                "name": "E2E Remote Overlay Companion",
                "description": "Proves remote catalog refresh succeeded and merged.",
                "author": "nulz-e2e",
                "github_repo": "nulz-org/e2e-overlay-companion",
                "asset_prefix": "e2e-overlay-companion-",
                "asset_suffix": ".zip",
                "api_version": "1.0",
            },
        ],
    }
    write_mock_services_config(
        overlay_cfg_path,
        catalog={
            "entries": [],
            "remote_catalog_url": blocked_url,
            "cache_path": str(overlay_cache),
            "current_app_version": "1.0.0",
            "routes": {
                blocked_url: {
                    "status": 200,
                    "content_type": "application/json",
                    "body": json.dumps(blocked_doc),
                }
            },
        },
    )
    session_overlay = studio_launcher(
        case_dir=tmp_path / "case_remote_overlay_ui",
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(overlay_cfg_path)},
    )
    client_overlay = session_overlay.client
    try:
        _open_plugins_dialog(client_overlay)
        client_overlay.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        client_overlay.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        _wait_catalog_entry_present(client_overlay, "e2e.remote.overlay_companion")
        assert overlay_cache.is_file()

        client_overlay.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text="nulz.vq",
            column=1,
        )
        vq_blocked_details = str(
            client_overlay.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text")
            or ""
        )
        assert "Future Incompatible VQ" not in vq_blocked_details
        _assert_compatible_vq_details(vq_blocked_details)
        assert (
            client_overlay.get_widget_info({"ui_id": "dialog.plugins.install_catalog_btn"})[
                "enabled"
            ]
            is True
        )
        client_overlay.dialog_action("reject")
        client_overlay.wait_for_no_modal()

        # Remote overlay WITH compatible release_api_versions rules IS accepted in live UI.
        allowed_url = (
            "https://github.com/nulz-org/studio/releases/download/v2.1.0/plugin-catalog.json"
        )
        allowed_doc = {
            "schema_version": "1.0",
            "plugins": [
                {
                    "plugin_id": "nulz.vq",
                    "name": "Multi-API Remote VQ",
                    "description": "Remote overlay with compatible release_api_versions rules.",
                    "author": "nulz-e2e",
                    "github_repo": "nulz-org/vq",
                    "asset_prefix": "nulz-plugin-vq-",
                    "asset_suffix": ".zip",
                    "api_version": "1.99",
                    "release_api_versions": [
                        {"min_version": "1.0.0", "api_version": "1.0"},
                        {"min_version": "1.8.0", "api_version": "1.1"},
                        {"min_version": "1.10.0", "api_version": "1.3"},
                        {"min_version": "2.0.0", "api_version": "1.99"},
                    ],
                },
                {
                    "plugin_id": "e2e.remote.overlay_companion_v2",
                    "name": "E2E Remote Overlay Companion v2",
                    "description": "Proves second remote catalog refresh succeeded.",
                    "author": "nulz-e2e",
                    "github_repo": "nulz-org/e2e-overlay-companion-v2",
                    "asset_prefix": "e2e-overlay-companion-v2-",
                    "asset_suffix": ".zip",
                    "api_version": "1.0",
                },
            ],
        }
        write_mock_services_config(
            overlay_cfg_path,
            catalog={
                "entries": [],
                "remote_catalog_url": allowed_url,
                "cache_path": str(overlay_cache),
                "current_app_version": "1.0.0",
                "routes": {
                    allowed_url: {
                        "status": 200,
                        "content_type": "application/json",
                        "body": json.dumps(allowed_doc),
                    }
                },
            },
        )
        _open_plugins_dialog(client_overlay)
        client_overlay.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        client_overlay.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        _wait_catalog_entry_present(client_overlay, "e2e.remote.overlay_companion_v2")
        client_overlay.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text="nulz.vq",
            column=1,
        )
        vq_allowed_details = str(
            client_overlay.get_widget_info({"ui_id": "dialog.plugins.catalog_details"}).get("text")
            or ""
        )
        assert "Name: Multi-API Remote VQ" in vq_allowed_details
        assert "latest releases target plugin api 1.99" in vq_allowed_details.lower()
        assert (
            client_overlay.get_widget_info({"ui_id": "dialog.plugins.install_catalog_btn"})[
                "enabled"
            ]
            is True
        )
    finally:
        _dismiss_active_modal_if_any(session_overlay)
        session_overlay.stop(graceful=True, force=True)


def test_bundled_catalog_release_compat_matrix_and_remote_overlay(
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if studio_bin is not None:
        _skip_case("Direct bundled catalog matrix requires source checkout")

    script = f"""
import hashlib, io, json, sys, zipfile
from pathlib import Path

from lab.mock_catalog_updater import build_sample_plugin_zip, build_sha256sums_text
from nulz.plugins.api import PLUGIN_API_VERSION, is_api_compatible, parse_api_version
from nulz.plugins.catalog import (
    check_plugin_updates,
    install_from_catalog,
    load_bundled_catalog,
    load_cached_catalog,
    refresh_catalog_from_github_releases,
    resolve_plugin_releases,
)

assert parse_api_version(PLUGIN_API_VERSION) >= (1, 3)

# 1. Verify bundled plugin-catalog.json release_api_versions mappings for nulz.vq.
bundled = load_bundled_catalog()
vq = next(entry for entry in bundled if entry.plugin_id == "nulz.vq")
assert is_api_compatible(vq.api_version, PLUGIN_API_VERSION)
assert parse_api_version(vq.api_version) >= (1, 3)
assert vq.api_version_for_release("1.0.0") == "1.0"
assert vq.api_version_for_release("1.7.1") == "1.0"
assert vq.api_version_for_release("1.8.0") == "1.1"
assert vq.api_version_for_release("1.9.0") == "1.1"
assert vq.api_version_for_release("1.9.0-rc.1") == "1.1"
assert vq.api_version_for_release("1.10.0") == "1.3"
assert vq.api_version_for_release("1.10.0-rc.1") == "1.3"
assert vq.api_version_for_release("1.11.0") == "1.3"

# 2. Verify paginated per-release filtering, update resolution, and installation across
#    host API 1.0, 1.1, 1.2, and 1.3 using the real bundled nulz.vq catalog entry.
work = Path({str(tmp_path)!r}) / "matrix_work"
work.mkdir(parents=True, exist_ok=True)
repo = vq.github_repo
release_artifacts = {{}}
for ver, rel_api, published_at in (
    ("1.10.0", "1.3", "2026-06-01T00:00:00Z"),
    ("1.9.0", "1.1", "2026-05-01T00:00:00Z"),
    ("1.7.0", "1.0", "2026-04-01T00:00:00Z"),
):
    tag = f"v{{ver}}"
    asset_name = f"{{vq.asset_prefix}}{{ver}}{{vq.asset_suffix}}"
    zip_path, sha = build_sample_plugin_zip(
        work / asset_name,
        plugin_id=vq.plugin_id,
        name=vq.name,
        version=ver,
        api_version=rel_api,
        marker_value=f"vq_{{ver}}",
    )
    sums_bytes = build_sha256sums_text([(asset_name, sha)]).encode("utf-8")
    asset_url = f"https://github.com/{{repo}}/releases/download/{{tag}}/{{asset_name}}"
    sums_url = f"https://github.com/{{repo}}/releases/download/{{tag}}/SHA256SUMS.txt"
    release_artifacts[ver] = {{
        "asset_url": asset_url,
        "sums_url": sums_url,
        "zip_bytes": zip_path.read_bytes(),
        "sums_bytes": sums_bytes,
        "payload": {{
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "published_at": published_at,
            "html_url": f"https://github.com/{{repo}}/releases/tag/{{tag}}",
            "body": f"Release {{tag}}",
            "assets": [
                {{
                    "name": asset_name,
                    "browser_download_url": asset_url,
                    "size": zip_path.stat().st_size,
                    "digest": f"sha256:{{sha}}",
                }},
                {{
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": sums_url,
                    "size": len(sums_bytes),
                }},
            ],
        }},
    }}

page1_bytes = json.dumps([release_artifacts["1.10.0"]["payload"]]).encode("utf-8")
page2_bytes = json.dumps(
    [release_artifacts["1.9.0"]["payload"], release_artifacts["1.7.0"]["payload"]]
).encode("utf-8")
page2_url = f"https://api.github.com/repos/{{repo}}/releases?per_page=30&page=2"
download_map = {{}}
for item in release_artifacts.values():
    download_map[item["asset_url"]] = item["zip_bytes"]
    download_map[item["sums_url"]] = item["sums_bytes"]


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(body)
        self.status = 200
        self.headers = headers or {{}}


requested_pages: list[str] = []


def _urlopen(req, timeout: float = 0.0):
    del timeout
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url in download_map:
        return _Resp(download_map[url])
    if "page=2" in url:
        requested_pages.append("page2")
        return _Resp(page2_bytes)
    requested_pages.append("page1")
    return _Resp(page1_bytes, headers={{"Link": f'<{{page2_url}}>; rel="next"'}})


for host_api, expected_ver, expected_rel_api, expect_page2 in (
    ("1.3", "1.10.0", "1.3", False),
    ("1.2", "1.9.0", "1.1", True),
    ("1.1", "1.9.0", "1.1", True),
    ("1.0", "1.7.0", "1.0", True),
):
    requested_pages.clear()
    rels, _ = resolve_plugin_releases(vq, urlopen_fn=_urlopen, host_api_version=host_api)
    assert rels[0].version == expected_ver, (host_api, [r.version for r in rels])
    assert rels[0].api_version == expected_rel_api
    assert ("page2" in requested_pages) is expect_page2

    install_root = work / f"install_{{host_api.replace('.', '_')}}"
    res = install_from_catalog(
        vq,
        install_root,
        urlopen_fn=_urlopen,
        host_api_version=host_api,
        staging_root=work / f"stage_{{host_api.replace('.', '_')}}",
    )
    assert res.ok is True
    assert res.version == expected_ver
    assert res.manifest.api_version == expected_rel_api

# Update check from v1.8.0 (API 1.1): hosts 1.1/1.2 see 1.9.0 while host 1.3 sees 1.10.0.
upd_root = work / "upd_from_180"
zip_180, _ = build_sample_plugin_zip(
    work / "nulz-plugin-vq-1.8.0.zip",
    plugin_id=vq.plugin_id,
    name=vq.name,
    version="1.8.0",
    api_version="1.1",
    marker_value="vq_180",
)
(upd_root / vq.plugin_id).mkdir(parents=True)
with zipfile.ZipFile(zip_180, "r") as arc:
    arc.extractall(upd_root / vq.plugin_id)

for host_api, expected_latest, expected_rel_api in (
    ("1.1", "1.9.0", "1.1"),
    ("1.2", "1.9.0", "1.1"),
    ("1.3", "1.10.0", "1.3"),
):
    updates = check_plugin_updates(
        upd_root,
        (vq,),
        urlopen_fn=_urlopen,
        host_api_version=host_api,
    )
    assert len(updates) == 1
    assert updates[0].status == "update_available"
    assert updates[0].latest_version == expected_latest
    assert updates[0].release is not None and updates[0].release.api_version == expected_rel_api

# 3. Remote catalog overlay refuses to replace bundled nulz.vq with an incompatible-only entry,
#    while still merging new compatible entries and writing cache_path; a remote entry carrying
#    compatible release_api_versions rules IS accepted through refresh_catalog_from_github_releases.
cache_path = work / "remote-catalog-cache.json"
incompat_doc = {{
    "schema_version": "1.0",
    "plugins": [
        {{
            "plugin_id": vq.plugin_id,
            "name": "Future Incompatible VQ",
            "github_repo": vq.github_repo,
            "asset_prefix": vq.asset_prefix,
            "asset_suffix": vq.asset_suffix,
            "api_version": "1.99",
        }},
        {{
            "plugin_id": "e2e.remote.companion",
            "name": "E2E Remote Companion",
            "github_repo": "nulz-org/e2e-remote-companion",
            "asset_prefix": "e2e-remote-companion-",
            "asset_suffix": ".zip",
            "api_version": "1.0",
        }},
    ],
}}
incompat_bytes = json.dumps(incompat_doc).encode("utf-8")
incompat_sha = hashlib.sha256(incompat_bytes).hexdigest()
incompat_sums = f"{{incompat_sha}}  plugin-catalog.json\\n".encode()
incompat_cat_url = "https://github.com/nulz-org/studio/releases/download/v2.0.0/plugin-catalog.json"
incompat_sums_url = "https://github.com/nulz-org/studio/releases/download/v2.0.0/SHA256SUMS.txt"
incompat_releases = json.dumps(
    [
        {{
            "tag_name": "v2.0.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-10-01T00:00:00Z",
            "assets": [
                {{
                    "name": "plugin-catalog.json",
                    "browser_download_url": incompat_cat_url,
                    "digest": f"sha256:{{incompat_sha}}",
                }},
                {{
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": incompat_sums_url,
                }},
            ],
        }}
    ]
).encode("utf-8")
expected_blocked_urls = {{
    "https://api.github.com/repos/nulz-org/studio/releases?per_page=50": incompat_releases,
    incompat_sums_url: incompat_sums,
    incompat_cat_url: incompat_bytes,
}}
fetched_blocked_urls: list[str] = []


def _remote_urlopen_blocked(req, timeout: float = 0.0):
    del timeout
    url = req.full_url if hasattr(req, "full_url") else str(req)
    assert url in expected_blocked_urls, f"Unexpected remote catalog URL: {{url!r}}"
    fetched_blocked_urls.append(url)
    return _Resp(expected_blocked_urls[url])


merged_blocked = refresh_catalog_from_github_releases(
    cache_path=cache_path,
    urlopen_fn=_remote_urlopen_blocked,
    current_app_version="1.0.0",
    host_api_version="1.3",
)
assert set(fetched_blocked_urls) == set(expected_blocked_urls)
assert cache_path.is_file()
assert any(e.plugin_id == "e2e.remote.companion" for e in merged_blocked)
vq_blocked = next(e for e in merged_blocked if e.plugin_id == vq.plugin_id)
assert vq_blocked.name == vq.name
assert vq_blocked.api_version == vq.api_version

compat_doc = {{
    "schema_version": "1.0",
    "plugins": [
        {{
            "plugin_id": vq.plugin_id,
            "name": "Multi-API Remote VQ",
            "github_repo": vq.github_repo,
            "asset_prefix": vq.asset_prefix,
            "asset_suffix": vq.asset_suffix,
            "api_version": "1.99",
            "release_api_versions": [
                {{"min_version": "1.0.0", "api_version": "1.0"}},
                {{"min_version": "1.8.0", "api_version": "1.1"}},
                {{"min_version": "1.10.0", "api_version": "1.3"}},
                {{"min_version": "2.0.0", "api_version": "1.99"}},
            ],
        }},
        {{
            "plugin_id": "e2e.remote.companion_v2",
            "name": "E2E Remote Companion v2",
            "github_repo": "nulz-org/e2e-remote-companion-v2",
            "asset_prefix": "e2e-remote-companion-v2-",
            "asset_suffix": ".zip",
            "api_version": "1.0",
        }},
    ],
}}
compat_bytes = json.dumps(compat_doc).encode("utf-8")
compat_sha = hashlib.sha256(compat_bytes).hexdigest()
compat_sums = f"{{compat_sha}}  plugin-catalog.json\\n".encode()
compat_cat_url = "https://github.com/nulz-org/studio/releases/download/v2.1.0/plugin-catalog.json"
compat_sums_url = "https://github.com/nulz-org/studio/releases/download/v2.1.0/SHA256SUMS.txt"
compat_releases = json.dumps(
    [
        {{
            "tag_name": "v2.1.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-10-15T00:00:00Z",
            "assets": [
                {{
                    "name": "plugin-catalog.json",
                    "browser_download_url": compat_cat_url,
                    "digest": f"sha256:{{compat_sha}}",
                }},
                {{
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": compat_sums_url,
                }},
            ],
        }}
    ]
).encode("utf-8")
expected_allowed_urls = {{
    "https://api.github.com/repos/nulz-org/studio/releases?per_page=50": compat_releases,
    compat_sums_url: compat_sums,
    compat_cat_url: compat_bytes,
}}
fetched_allowed_urls: list[str] = []


def _remote_urlopen_allowed(req, timeout: float = 0.0):
    del timeout
    url = req.full_url if hasattr(req, "full_url") else str(req)
    assert url in expected_allowed_urls, f"Unexpected remote catalog URL: {{url!r}}"
    fetched_allowed_urls.append(url)
    return _Resp(expected_allowed_urls[url])


merged_allowed = refresh_catalog_from_github_releases(
    cache_path=cache_path,
    urlopen_fn=_remote_urlopen_allowed,
    current_app_version="1.0.0",
    host_api_version="1.3",
)
assert set(fetched_allowed_urls) == set(expected_allowed_urls)
assert any(e.plugin_id == "e2e.remote.companion_v2" for e in merged_allowed)
vq_allowed = next(e for e in merged_allowed if e.plugin_id == vq.plugin_id)
assert vq_allowed.name == "Multi-API Remote VQ"
assert vq_allowed.has_compatible_api_version("1.3") is True

cached_allowed = load_cached_catalog(
    cache_path,
    current_app_version="1.0.0",
    host_api_version="1.3",
)
vq_cached = next(e for e in cached_allowed if e.plugin_id == vq.plugin_id)
assert vq_cached.name == "Multi-API Remote VQ"

print(json.dumps({{
    "ok": True,
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["ok"] is True
    assert data["pyside6_imported"] is False
