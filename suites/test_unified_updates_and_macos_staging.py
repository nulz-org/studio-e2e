"""E2E tests for unified app + plugin UpdateDialog flows and packaged macOS staging."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import (
    build_catalog_scenario,
    build_dummy_macos_app_bundle,
    build_macos_app_zip_updater_scenario,
    build_updater_scenario,
    install_sample_plugin_dir,
    write_mock_services_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
_SAMPLE_PLUGIN_ID = "e2e.sample.catalog"
_LAB_PLUGINS_DIR = REPO_ROOT / "lab" / "plugins"
_MOCK_SERVICES_ENV = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_CHUNK_BYTES = 64 * 1024


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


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


def _launch_with_mock_services(
    studio_launcher: Callable[..., StudioSession],
    *,
    case_dir: Path,
    config_path: Path,
) -> StudioSession:
    return studio_launcher(
        case_dir=case_dir,
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )


def _open_update_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.update")


def _wait_for_widget_enabled(
    session: StudioSession,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_info: dict[str, Any] = {}
    while True:
        matches = session.client.query(locator, limit=1).get("matches", [])
        if isinstance(matches, list) and matches and isinstance(matches[0], dict):
            last_info = matches[0]
            if bool(last_info.get("visible")) and bool(last_info.get("enabled")):
                return last_info
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; last_info={last_info!r}"
            )
        time.sleep(0.05)


def _wait_for_widget_hidden(
    session: StudioSession,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        count = int(session.client.query(locator, limit=1).get("count", 0))
        if count == 0:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description} to hide; count={count}"
            )
        time.sleep(0.05)


def _wait_for_unified_check_done(
    session: StudioSession,
    *,
    expected_rows: int = 2,
    timeout: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout
    last_table: dict[str, Any] = {}
    last_check: dict[str, Any] = {}
    while True:
        table_matches = session.client.query({"ui_id": "dialog.update.table"}, limit=1).get(
            "matches", []
        )
        check_matches = session.client.query({"ui_id": "dialog.update.check_btn"}, limit=1).get(
            "matches", []
        )
        if isinstance(table_matches, list) and table_matches:
            last_table = table_matches[0]
        if isinstance(check_matches, list) and check_matches:
            last_check = check_matches[0]
        table_ready = bool(last_table.get("visible")) and last_table.get("count") == expected_rows
        check_ready = bool(last_check.get("visible")) and bool(last_check.get("enabled"))
        if table_ready and check_ready:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for unified UpdateDialog check; "
                f"table={last_table!r}, check_btn={last_check!r}"
            )
        time.sleep(0.05)


def _wait_for_notes_containing(
    session: StudioSession,
    expected_substring: str,
    *,
    forbidden_substring: str | None = None,
    timeout: float = 10.0,
) -> str:
    deadline = time.monotonic() + timeout
    last_text = ""
    while True:
        info = session.client.get_widget_info({"ui_id": "dialog.update.notes"})
        last_text = str(info.get("text") or "")
        has_expected = expected_substring in last_text
        lacks_forbidden = forbidden_substring is None or forbidden_substring not in last_text
        if has_expected and lacks_forbidden:
            return last_text
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for notes containing "
                f"{expected_substring!r} (forbidding {forbidden_substring!r}); "
                f"last_text={last_text!r}"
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


def _wait_for_plugin_version(
    session: StudioSession,
    plugin_id: str,
    expected_version: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_rec: dict[str, Any] | None = None
    while True:
        last_rec = _find_plugin_record(session.client.get_plugin_host_info(), plugin_id)
        if (
            last_rec is not None
            and last_rec.get("state") == "loaded"
            and last_rec.get("version") == expected_version
        ):
            return last_rec
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for plugin {plugin_id!r} "
                f"at version {expected_version!r}; last_rec={last_rec!r}"
            )
        time.sleep(0.05)


def _wait_for_settings_predicate(
    settings_path: Path,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    description: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_doc: dict[str, Any] = {}
    while True:
        if settings_path.is_file():
            try:
                parsed = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                last_doc = parsed
                if predicate(last_doc):
                    return last_doc
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; "
                f"last_settings={last_doc!r}"
            )
        time.sleep(0.05)


def _wait_for_popen_records(
    log_path: Path,
    *,
    min_count: int = 1,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while True:
        records = _read_jsonl(log_path)
        if len(records) >= min_count:
            return records
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {min_count} popen record(s) in "
                f"{log_path}; found {len(records)}"
            )
        time.sleep(0.05)


def _resolve_downloaded_asset_from_cmd(cmd: list[str], asset_name: str) -> Path:
    for part in cmd:
        normalized = part
        if normalized.lower().startswith("/select,"):
            normalized = normalized[len("/select,") :].strip()
            if len(normalized) >= 2 and normalized[0] == '"' and normalized[-1] == '"':
                normalized = normalized[1:-1]
        if not normalized:
            continue
        candidate = Path(normalized)
        if candidate.name == asset_name and candidate.is_file():
            return candidate
        if candidate.is_dir():
            nested = candidate / asset_name
            if nested.is_file():
                return nested
    raise AssertionError(
        f"Logged updater command {cmd!r} did not reference verified asset {asset_name!r} on disk"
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


def test_unified_update_dialog_table_notes_skip_and_plugin_update(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_unified"
    plugins_dir = case_dir / "config" / "plugins"
    installed_dir, _initial_sha = install_sample_plugin_dir(
        plugins_dir,
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )

    config_path = tmp_path / "mock_services.json"
    v11_catalog = build_catalog_scenario(
        tmp_path / "catalog_v11",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.1.0",
        release_tag="v1.1.0",
        marker_value="v11",
    )
    updater_cfg = build_updater_scenario(
        tmp_path / "updater_v20",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
    )
    write_mock_services_config(config_path, catalog=v11_catalog, updater=updater_cfg)

    session = _launch_with_mock_services(
        studio_launcher,
        case_dir=case_dir,
        config_path=config_path,
    )
    try:
        initial_rec = _wait_for_plugin_version(session, _SAMPLE_PLUGIN_ID, "1.0.0")
        assert initial_rec["state"] == "loaded"

        _open_update_dialog(session)
        _wait_for_unified_check_done(session, expected_rows=2)
        assert session.client.get_widget_info({"ui_id": "dialog.update.table_section"})["visible"]
        update_all_info = _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All (2) button enabled",
        )
        assert "2" in str(update_all_info.get("text") or "")

        # Switch between plugin and app rows and confirm release notes follow selection.
        session.client.select_list_item(
            {"ui_id": "dialog.update.table"},
            text="Plugin",
            column=1,
        )
        plugin_notes = _wait_for_notes_containing(
            session,
            "v1.1.0",
            forbidden_substring="v2.0.0",
        )
        assert _SAMPLE_PLUGIN_ID in plugin_notes

        session.client.select_list_item(
            {"ui_id": "dialog.update.table"},
            text="App",
            column=1,
        )
        app_notes = _wait_for_notes_containing(
            session,
            "v2.0.0",
            forbidden_substring="v1.1.0",
        )
        assert "Synthetic E2E update" in app_notes

        # Skip the plugin update and confirm persistence in settings.json.
        session.client.select_list_item(
            {"ui_id": "dialog.update.table"},
            text="Plugin",
            column=1,
        )
        skip_info = _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.skip_btn"},
            description="plugin Skip button enabled",
        )
        assert str(skip_info.get("text") or "").replace("&", "") == "Skip"
        session.client.click({"ui_id": "dialog.update.skip_btn"})

        settings_path = session.config_dir / "settings.json"
        _wait_for_settings_predicate(
            settings_path,
            lambda doc: str(
                (doc.get("skipped_plugin_releases") or {}).get(_SAMPLE_PLUGIN_ID) or ""
            ).startswith("1.1.0@v1.1.0"),
            description="skipped_plugin_releases persistence for v1.1.0",
        )
        _wait_for_widget_hidden(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All button after skipping plugin update",
        )

        # Publish plugin v1.2.0 (unskipped), re-check, and update it via action_btn.
        v12_catalog = build_catalog_scenario(
            tmp_path / "catalog_v12",
            plugin_id=_SAMPLE_PLUGIN_ID,
            version="1.2.0",
            release_tag="v1.2.0",
            marker_value="v12",
        )
        write_mock_services_config(config_path, catalog=v12_catalog, updater=updater_cfg)
        _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.check_btn"},
            description="Check Again button enabled before v1.2.0 check",
        )
        session.client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_unified_check_done(session, expected_rows=2)
        _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All (2) button re-enabled for v1.2.0",
        )

        session.client.select_list_item(
            {"ui_id": "dialog.update.table"},
            text="Plugin",
            column=1,
        )
        _wait_for_notes_containing(session, "v1.2.0", forbidden_substring="v2.0.0")
        action_info = _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="Update Plugin action button enabled",
        )
        assert "Plugin" in str(action_info.get("text") or "")
        session.client.click({"ui_id": "dialog.update.action_btn"})

        updated_rec = _wait_for_plugin_version(session, _SAMPLE_PLUGIN_ID, "1.2.0")
        assert updated_rec["state"] == "loaded"
        assert 'version = "1.2.0"' in (installed_dir / "plugin.toml").read_text(encoding="utf-8")
        meta = json.loads((installed_dir / ".install-meta.json").read_text(encoding="utf-8"))
        assert meta["version"] == "1.2.0"
        assert meta["sha256"] == v12_catalog["sha256"]
        _wait_for_widget_hidden(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All button after plugin update completes",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_unified_update_all_updates_plugin_then_hands_off_app(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_update_all"
    plugins_dir = case_dir / "config" / "plugins"
    installed_dir, _initial_sha = install_sample_plugin_dir(
        plugins_dir,
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )

    config_path = tmp_path / "mock_services_all.json"
    popen_log_path = tmp_path / "popen_all.jsonl"
    v11_catalog = build_catalog_scenario(
        tmp_path / "catalog_all_v11",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.1.0",
        release_tag="v1.1.0",
        marker_value="v11",
    )
    updater_cfg = build_updater_scenario(
        tmp_path / "updater_all_v20",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        popen_log_path=popen_log_path,
    )
    write_mock_services_config(config_path, catalog=v11_catalog, updater=updater_cfg)
    asset_name = Path(str(updater_cfg["asset_path"])).name

    session = _launch_with_mock_services(
        studio_launcher,
        case_dir=case_dir,
        config_path=config_path,
    )
    try:
        _wait_for_plugin_version(session, _SAMPLE_PLUGIN_ID, "1.0.0")
        _open_update_dialog(session)
        _wait_for_unified_check_done(session, expected_rows=2)
        update_all_info = _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All (2) button enabled",
        )
        assert "2" in str(update_all_info.get("text") or "")

        session.client.click({"ui_id": "dialog.update.update_all_btn"})
        updated_rec = _wait_for_plugin_version(session, _SAMPLE_PLUGIN_ID, "1.1.0")
        assert updated_rec["state"] == "loaded"
        meta = json.loads((installed_dir / ".install-meta.json").read_text(encoding="utf-8"))
        assert meta["version"] == "1.1.0"
        assert meta["sha256"] == v11_catalog["sha256"]

        records = _wait_for_popen_records(popen_log_path, min_count=1)
        cmd = [str(part) for part in records[0]["cmd"]]
        downloaded = _resolve_downloaded_asset_from_cmd(cmd, asset_name)
        assert _sha256_file(downloaded) == updater_cfg["sha256"]
    finally:
        _dismiss_active_modal_if_any(session)


def test_packaged_update_dialog_handoff_via_di_popen(
    studio_launcher: Callable[..., StudioSession],
    studio_bin: Path | None,
    tmp_path: Path,
) -> None:
    if sys.platform == "darwin" and studio_bin is not None:
        _skip_case("Avoiding packaged .zip staging against the real --studio-bin .app bundle")
    if sys.platform not in ("darwin", "win32"):
        _skip_case("OS-native packaged UpdateDialog hand-off applies to macOS and Windows")

    config_path = tmp_path / "mock_services_pkg.json"
    popen_log_path = tmp_path / "popen_pkg.jsonl"
    if sys.platform == "darwin":
        scenario = build_macos_app_zip_updater_scenario(
            tmp_path / "updater_macos_zip",
            current_version="1.0.0",
            latest_version="2.0.0",
            release_tag="v2.0.0",
            is_packaged=True,
            popen_log_path=popen_log_path,
        )
    else:
        scenario = build_updater_scenario(
            tmp_path / "updater_win_exe",
            current_version="1.0.0",
            latest_version="2.0.0",
            release_tag="v2.0.0",
            platform_os="windows",
            platform_arch="x64",
            asset_suffix="-windows-x64-setup.exe",
            is_packaged=True,
            popen_log_path=popen_log_path,
        )
    write_mock_services_config(config_path, updater=scenario)
    asset_name = Path(str(scenario["asset_path"])).name

    session = _launch_with_mock_services(
        studio_launcher,
        case_dir=tmp_path / "case_pkg",
        config_path=config_path,
    )
    quit_triggered = False
    try:
        _open_update_dialog(session)
        _wait_for_widget_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="packaged update action button enabled",
        )
        session.client.click({"ui_id": "dialog.update.action_btn"})
        if sys.platform == "win32":
            quit_triggered = True

        records = _wait_for_popen_records(popen_log_path, min_count=1)
        cmd = [str(part) for part in records[0]["cmd"]]
        downloaded = _resolve_downloaded_asset_from_cmd(cmd, asset_name)
        assert _sha256_file(downloaded) == scenario["sha256"]
        if sys.platform == "darwin":
            assert cmd[:2] == ["open", "-R"]
        else:
            assert "/SP-" in cmd
            assert "/CLOSEAPPLICATIONS" in cmd
            assert "/NORESTART" in cmd
            assert any(part.startswith("/DIR=") for part in cmd)
            assert session.process.wait(timeout=session.config.shutdown_timeout) == 0
    finally:
        if not (sys.platform == "win32" and quit_triggered):
            _dismiss_active_modal_if_any(session)


def test_cross_platform_packaged_update_command_contract(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    if not (studio_dir / "nulz").is_dir():
        _skip_case("Studio source checkout with nulz/ is required for updater contract checks")

    win_exe_path = tmp_path / "win_install" / "nulz.exe"
    win_exe_path.parent.mkdir(parents=True)
    win_exe_path.write_bytes(b"stub-exe")
    non_bundle_exe = tmp_path / "src_venv" / "bin" / "python"
    non_bundle_exe.parent.mkdir(parents=True)
    non_bundle_exe.write_bytes(b"stub-py")
    win_scenario = build_updater_scenario(
        tmp_path / "win_release",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        platform_os="windows",
        platform_arch="x64",
        asset_suffix="-windows-x64-setup.exe",
        is_packaged=True,
    )
    mac_scenario = build_macos_app_zip_updater_scenario(
        tmp_path / "mac_release",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        sign=False,
        is_packaged=True,
    )

    script = f"""
import json, sys
from pathlib import Path

from nulz.updater import (
    InstallSafetyState,
    ReleaseAsset,
    ReleaseInfo,
    UpdateError,
    VerifiedDownload,
    execute_prepared_update,
    parse_semver,
    prepare_verified_update,
)

def _mk_download(path_str: str, sha256: str) -> VerifiedDownload:
    p = Path(path_str)
    asset = ReleaseAsset(
        name=p.name,
        download_url=f"https://github.com/nulz-org/studio/releases/download/v2.0.0/{{p.name}}",
        size=p.stat().st_size,
    )
    rel = ReleaseInfo(
        tag_name="v2.0.0",
        name="nulz studio v2.0.0",
        version="2.0.0",
        semver=parse_semver("2.0.0"),
        prerelease=False,
        published_at="2026-01-20T12:00:00Z",
        html_url="https://github.com/nulz-org/studio/releases/tag/v2.0.0",
        body="Update v2.0.0",
        platform_asset=asset,
        checksums_asset=asset,
    )
    return VerifiedDownload(release=rel, asset=asset, path=p, sha256=sha256, size=p.stat().st_size)

safety = InstallSafetyState()
win_dl = _mk_download({win_scenario["asset_path"]!r}, {win_scenario["sha256"]!r})
win_prep = prepare_verified_update(
    win_dl,
    safety=safety,
    sys_platform="win32",
    packaged=True,
    executable=Path({str(win_exe_path)!r}),
)
win_calls = []
win_out = execute_prepared_update(
    win_prep,
    safety=safety,
    popen_fn=lambda cmd, **kw: win_calls.append({{"cmd": list(cmd), "kw": dict(kw)}}),
)

linux_pkg_err = ""
try:
    prepare_verified_update(win_dl, safety=safety, sys_platform="linux", packaged=True)
except UpdateError as exc:
    linux_pkg_err = str(exc)

linux_src_prep = prepare_verified_update(
    win_dl,
    safety=safety,
    sys_platform="linux",
    packaged=False,
)

mac_dl = _mk_download({mac_scenario["asset_path"]!r}, {mac_scenario["sha256"]!r})
mac_src_prep = prepare_verified_update(
    mac_dl,
    safety=safety,
    sys_platform="darwin",
    packaged=True,
    executable=Path({str(non_bundle_exe)!r}),
)

print(json.dumps({{
    "win_should_quit": win_out.should_quit,
    "win_cmd": win_calls[0]["cmd"] if win_calls else [],
    "linux_pkg_err": linux_pkg_err,
    "linux_src_should_quit": linux_src_prep.should_quit,
    "linux_src_cmd": list(linux_src_prep.command),
    "mac_src_should_quit": mac_src_prep.should_quit,
    "mac_src_cmd": list(mac_src_prep.command),
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["pyside6_imported"] is False
    assert data["win_should_quit"] is True
    win_cmd = [str(part) for part in data["win_cmd"]]
    assert win_cmd[0] == str(Path(win_scenario["asset_path"]).resolve())
    assert "/SP-" in win_cmd
    assert "/CLOSEAPPLICATIONS" in win_cmd
    assert "/NORESTART" in win_cmd
    assert f"/DIR={win_exe_path.parent.resolve()}" in win_cmd
    assert "not supported on platform 'linux'" in data["linux_pkg_err"]
    assert data["linux_src_should_quit"] is False
    assert data["linux_src_cmd"] == [
        "xdg-open",
        str(Path(win_scenario["asset_path"]).resolve().parent),
    ]
    assert data["mac_src_should_quit"] is False
    assert data["mac_src_cmd"] == ["open", "-R", mac_scenario["asset_path"]]


def test_macos_app_bundle_replacement_staging_with_codesign(
    studio_dir: Path,
    studio_python: Path,
    tmp_path: Path,
) -> None:
    if sys.platform != "darwin":
        _skip_case("macOS .app bundle codesign staging requires Darwin")
    if shutil.which("codesign") is None or shutil.which("ditto") is None:
        _skip_case("macOS codesign and ditto tools are required")
    if not (studio_dir / "nulz").is_dir():
        _skip_case("Studio source checkout with nulz/ is required for macOS staging checks")

    install_root = tmp_path / "installed"
    install_root.mkdir()
    current_app = build_dummy_macos_app_bundle(
        install_root,
        bundle_name="nulz studio.app",
        version="1.0.0",
        bundle_id="org.nulz.app",
        executable_name="nulz",
        sign=True,
    )
    current_exe = current_app / "Contents" / "MacOS" / "nulz"

    good_scenario = build_macos_app_zip_updater_scenario(
        tmp_path / "good_macos_zip",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        sign=True,
    )
    tampered_scenario = build_macos_app_zip_updater_scenario(
        tmp_path / "tampered_macos_zip",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        sign=True,
        tamper_after_sign=True,
    )
    wrong_id_scenario = build_macos_app_zip_updater_scenario(
        tmp_path / "wrong_id_macos_zip",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        bundle_id="com.example.other",
        sign=True,
    )

    script = f"""
import json, plistlib, subprocess, sys
from pathlib import Path

from nulz.updater import (
    InstallSafetyState,
    ReleaseAsset,
    ReleaseInfo,
    UpdateError,
    VerifiedDownload,
    execute_prepared_update,
    parse_semver,
    prepare_verified_update,
    stage_macos_zip_update,
    validate_macos_zip_archive,
)

def _mk_download(path_str: str, sha256: str) -> VerifiedDownload:
    p = Path(path_str)
    asset = ReleaseAsset(
        name=p.name,
        download_url=f"https://github.com/nulz-org/studio/releases/download/v2.0.0/{{p.name}}",
        size=p.stat().st_size,
    )
    rel = ReleaseInfo(
        tag_name="v2.0.0",
        name="nulz studio v2.0.0",
        version="2.0.0",
        semver=parse_semver("2.0.0"),
        prerelease=False,
        published_at="2026-01-20T12:00:00Z",
        html_url="https://github.com/nulz-org/studio/releases/tag/v2.0.0",
        body="Update v2.0.0",
        platform_asset=asset,
        checksums_asset=asset,
    )
    return VerifiedDownload(release=rel, asset=asset, path=p, sha256=sha256, size=p.stat().st_size)

current_app = Path({str(current_app)!r}).resolve()
current_exe = Path({str(current_exe)!r}).resolve()
good_dl = _mk_download({good_scenario["asset_path"]!r}, {good_scenario["sha256"]!r})
tampered_dl = _mk_download({tampered_scenario["asset_path"]!r}, {tampered_scenario["sha256"]!r})
wrong_id_dl = _mk_download({wrong_id_scenario["asset_path"]!r}, {wrong_id_scenario["sha256"]!r})

bundle_name = validate_macos_zip_archive(good_dl.path)
assert bundle_name == "nulz studio.app"

safety = InstallSafetyState()
prepared = prepare_verified_update(
    good_dl,
    safety=safety,
    sys_platform="darwin",
    packaged=True,
    executable=current_exe,
)
assert prepared.should_quit is True
assert prepared.command[0] == "/bin/sh"
staged_script = Path(prepared.command[1])
assert staged_script.is_file()
assert staged_script.parent.parent == current_app.parent

captured = []
outcome = execute_prepared_update(
    prepared,
    safety=safety,
    popen_fn=lambda cmd, **kw: captured.append({{"cmd": list(cmd), "kw": dict(kw)}}),
)
assert outcome.should_quit is True
assert captured[0]["cmd"] == list(prepared.command)
assert captured[0]["kw"]["close_fds"] is True
assert captured[0]["kw"]["start_new_session"] is True
prepared.cleanup()
assert not staged_script.parent.exists()

# Reject post-sign tampered bundle and mismatched CFBundleIdentifier before swapping.
tampered_err = ""
try:
    stage_macos_zip_update(tampered_dl, current_app, relaunch=False)
except UpdateError as exc:
    tampered_err = str(exc)

wrong_id_err = ""
try:
    stage_macos_zip_update(wrong_id_dl, current_app, relaunch=False)
except UpdateError as exc:
    wrong_id_err = str(exc)

leftover_after_rejects = [
    p.name for p in current_app.parent.iterdir() if p.name.startswith(".nulz-apply-")
]

# Execute atomic replacement helper with relaunch=False and an already-exited parent PID.
exited = subprocess.Popen([sys.executable, "-c", "pass"])
exited.wait(timeout=5)
apply_script = stage_macos_zip_update(
    good_dl,
    current_app,
    parent_pid=exited.pid,
    relaunch=False,
)
stage_dir = apply_script.parent
run_res = subprocess.run(
    ["/bin/sh", str(apply_script)],
    capture_output=True,
    text=True,
    timeout=15,
    check=False,
)
assert run_res.returncode == 0, f"apply_update.sh failed: {{run_res.stderr}}"
assert not stage_dir.exists()
leftover_backups = [p.name for p in current_app.parent.iterdir() if ".backup." in p.name]

with (current_app / "Contents" / "Info.plist").open("rb") as fh:
    new_plist = plistlib.load(fh)
version_marker = (current_app / "Contents" / "Resources" / "version.txt").read_text(
    encoding="utf-8"
).strip()

verify_res = subprocess.run(
    ["codesign", "--verify", "--deep", "--strict", str(current_app)],
    capture_output=True,
    text=True,
    timeout=30,
    check=False,
)
print(json.dumps({{
    "tampered_err": tampered_err,
    "wrong_id_err": wrong_id_err,
    "leftover_after_rejects": leftover_after_rejects,
    "leftover_backups": leftover_backups,
    "replaced_version": new_plist.get("CFBundleShortVersionString"),
    "version_marker": version_marker,
    "codesign_rc": verify_res.returncode,
    "codesign_stderr": verify_res.stderr.strip(),
    "pyside6_imported": any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules),
}}))
"""
    data = _run_studio_python(studio_dir, studio_python, script)
    assert data["pyside6_imported"] is False
    assert "codesign" in data["tampered_err"].lower()
    assert "identifier" in data["wrong_id_err"].lower()
    assert data["leftover_after_rejects"] == []
    assert data["leftover_backups"] == []
    assert data["replaced_version"] == "2.0.0"
    assert data["version_marker"] == "2.0.0"
    assert data["codesign_rc"] == 0, data["codesign_stderr"]
