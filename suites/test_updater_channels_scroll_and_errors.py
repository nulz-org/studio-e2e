"""E2E tests for UpdateDialog channels, scroll preservation, errors, cancel, and toast."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import (
    build_catalog_scenario,
    build_long_notes_updater_scenario,
    build_multi_release_catalog_scenario,
    build_multi_release_updater_scenario,
    build_sample_plugin_zip,
    build_sha256sums_text,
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
_HEADLESS_QPA = frozenset({"offscreen", "minimal", "vnc"})


def _skip_case(reason: str) -> NoReturn:
    pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    if session.process.poll() is not None:
        return
    session.client.dismiss_all_dialogs()


def _launch_with_services(
    studio_launcher: Callable[..., StudioSession],
    *,
    case_dir: Path,
    config_path: Path,
    settings_overrides: dict[str, Any] | None = None,
) -> StudioSession:
    return studio_launcher(
        case_dir=case_dir,
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
        settings_overrides=settings_overrides or {},
    )


def _open_update_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
    session.client.wait_for_dialog(ui_id="dialog.update", modal=False)


def _dialog_label_texts(session: StudioSession) -> list[str]:
    res = session.client.query({"class_name": "QLabel", "within": {"ui_id": "dialog.update"}})
    matches = res.get("matches", [])
    if not isinstance(matches, list):
        return []
    return [str(m.get("text") or "") for m in matches if isinstance(m, dict)]


def _wait_for_label_matching(
    session: StudioSession,
    predicate: Callable[[list[str]], bool],
    *,
    description: str,
    timeout: float = 15.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    last_labels: list[str] = []
    while True:
        last_labels = _dialog_label_texts(session)
        if predicate(last_labels):
            return last_labels
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; "
                f"last_labels={last_labels!r}"
            )
        time.sleep(0.05)


def _wait_for_enabled(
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


def _wait_for_hidden(
    session: StudioSession,
    locator: dict[str, Any],
    *,
    description: str,
    timeout: float = 10.0,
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


def _wait_for_check_idle(
    session: StudioSession,
    *,
    timeout: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        progress_count = int(
            session.client.query({"ui_id": "dialog.update.progress"}, limit=1).get("count", 0)
        )
        check_matches = session.client.query({"ui_id": "dialog.update.check_btn"}, limit=1).get(
            "matches", []
        )
        check_enabled = bool(
            isinstance(check_matches, list) and check_matches and check_matches[0].get("enabled")
        )
        if progress_count == 0 and check_enabled:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for UpdateDialog check to finish"
            )
        time.sleep(0.05)


def _wait_for_unified_check_done(
    session: StudioSession,
    *,
    expected_rows: int = 2,
    timeout: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        table_matches = session.client.query({"ui_id": "dialog.update.table"}, limit=1).get(
            "matches", []
        )
        check_matches = session.client.query({"ui_id": "dialog.update.check_btn"}, limit=1).get(
            "matches", []
        )
        table_ready = bool(
            isinstance(table_matches, list)
            and table_matches
            and table_matches[0].get("visible")
            and table_matches[0].get("count") == expected_rows
        )
        check_ready = bool(
            isinstance(check_matches, list)
            and check_matches
            and check_matches[0].get("visible")
            and check_matches[0].get("enabled")
        )
        if table_ready and check_ready:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for unified UpdateDialog check"
            )
        time.sleep(0.05)


def _wait_for_settings(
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
                doc = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                doc = None
            if isinstance(doc, dict):
                last_doc = doc
                if predicate(last_doc):
                    return last_doc
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for {description}; last={last_doc!r}"
            )
        time.sleep(0.05)


def _make_api_error_updater(
    *,
    repo: str = "nulz-org/studio",
    route: dict[str, Any],
) -> dict[str, Any]:
    return {
        "current_version": "1.0.0",
        "repo": repo,
        "platform_target": {
            "os_name": "macos",
            "arch": "arm64",
            "supported": True,
            "label": "macOS Apple Silicon (arm64)",
        },
        "is_packaged": False,
        "popen_log_path": "",
        "routes": {
            f"https://api.github.com/repos/{repo}/releases?per_page=50": route,
            f"https://api.github.com/repos/{repo}/releases?per_page=30": route,
        },
    }


def _rewrite_updater_releases_json(
    scenario: dict[str, Any],
    scenario_dir: Path,
    mutate: Callable[[list[dict[str, Any]]], None],
) -> dict[str, Any]:
    releases_path = scenario_dir / "updater-releases.json"
    payload = json.loads(releases_path.read_text(encoding="utf-8"))
    mutate(payload)
    releases_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return scenario


def _build_slow_updater_scenario(
    scenario_dir: Path,
    *,
    payload_bytes: int = 16 * 1024,
    stream_delay_ms: int = 150,
    stream_chunk_bytes: int = 256,
) -> dict[str, Any]:
    scenario = build_updater_scenario(
        scenario_dir,
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
    )
    asset_path = Path(str(scenario["asset_path"]))
    blob = (b"NULZ-SLOW-STREAM-PAYLOAD-" * ((payload_bytes // 25) + 1))[:payload_bytes]
    asset_path.write_bytes(blob)
    sha = _sha256_bytes(blob)
    sums_path = Path(str(scenario["checksums_path"]))
    sums_path.write_text(build_sha256sums_text([(asset_path.name, sha)]), encoding="utf-8")

    def _mutate(releases: list[dict[str, Any]]) -> None:
        for asset in releases[0]["assets"]:
            if asset["name"] == asset_path.name:
                asset["size"] = len(blob)
                asset["digest"] = f"sha256:{sha}"
            elif asset["name"] == "SHA256SUMS.txt":
                asset["size"] = sums_path.stat().st_size

    _rewrite_updater_releases_json(scenario, scenario_dir, _mutate)
    for url, route in scenario["routes"].items():
        if url.endswith(asset_path.name) and isinstance(route, dict):
            route["stream_delay_ms"] = stream_delay_ms
            route["stream_chunk_bytes"] = stream_chunk_bytes
    scenario["sha256"] = sha
    return scenario


def _build_slow_catalog_scenario(
    scenario_dir: Path,
    *,
    plugin_id: str = _SAMPLE_PLUGIN_ID,
    payload_bytes: int = 16 * 1024,
    stream_delay_ms: int = 150,
    stream_chunk_bytes: int = 256,
) -> dict[str, Any]:
    scenario = build_catalog_scenario(
        scenario_dir,
        plugin_id=plugin_id,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="slow",
    )
    asset_path = Path(str(scenario["asset_path"]))
    import zipfile

    build_sample_plugin_zip(asset_path, plugin_id=plugin_id, version="1.0.0", marker_value="slow")
    pad_data = (b"SLOW-STREAM-PADDING-" * ((payload_bytes // 20) + 1))[:payload_bytes]
    with zipfile.ZipFile(asset_path, "a", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("e2e_sample_catalog/padding.bin", pad_data)
    sha = _sha256_bytes(asset_path.read_bytes())
    sums_path = Path(str(scenario["checksums_path"]))
    sums_path.write_text(build_sha256sums_text([(asset_path.name, sha)]), encoding="utf-8")

    releases_path = scenario_dir / "catalog-releases.json"
    releases = json.loads(releases_path.read_text(encoding="utf-8"))
    for asset in releases[0]["assets"]:
        if asset["name"] == asset_path.name:
            asset["size"] = asset_path.stat().st_size
            asset["digest"] = f"sha256:{sha}"
        elif asset["name"] == "SHA256SUMS.txt":
            asset["size"] = sums_path.stat().st_size
    releases_path.write_text(json.dumps(releases, indent=2) + "\n", encoding="utf-8")

    for url, route in scenario["routes"].items():
        if url.endswith(asset_path.name) and isinstance(route, dict):
            route["stream_delay_ms"] = stream_delay_ms
            route["stream_chunk_bytes"] = stream_chunk_bytes
    scenario["sha256"] = sha
    return scenario


def _find_catalog_plugin_row(session: StudioSession, plugin_id: str) -> bool:
    try:
        session.client.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text=plugin_id,
            column=1,
            click=False,
        )
    except RuntimeError:
        return False
    return True


def test_release_notes_scroll_and_selection_preserved_across_sync(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "mock_services.json"
    scenario = build_long_notes_updater_scenario(
        tmp_path / "long_notes",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        note_lines=90,
    )
    write_mock_services_config(config_path, updater=scenario)

    session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_scroll",
        config_path=config_path,
    )
    client = session.client
    try:
        _open_update_dialog(session)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled with long notes",
        )
        notes_loc = {"ui_id": "dialog.update.notes"}
        initial_scroll = client.scroll_widget(notes_loc)
        assert initial_scroll["vertical_max"] > 0

        # Select text before scrolling because setTextCursor scrolls the cursor into view.
        selection = client.set_text_selection(notes_loc, 12, 48)
        assert selection["start"] == 12
        assert selection["end"] == 48
        assert selection["selected_text"]

        target_v = max(1, initial_scroll["vertical_max"] // 2)
        scrolled = client.scroll_widget(notes_loc, vertical=target_v)
        assert scrolled["vertical"] == target_v

        # Wait past multiple 500ms _safety_timer ticks.
        time.sleep(1.8)
        client.process_events(rounds=4)
        after_ticks_scroll = client.scroll_widget(notes_loc)
        after_ticks_sel = client.get_text_selection(notes_loc)
        assert after_ticks_scroll["vertical"] == target_v
        assert after_ticks_sel["start"] == 12
        assert after_ticks_sel["end"] == 48
        assert after_ticks_sel["selected_text"] == selection["selected_text"]

        # Toggle auto-check (triggers preferences sync without changing release notes).
        client.click({"ui_id": "dialog.update.auto_check"})
        time.sleep(0.7)
        client.process_events(rounds=4)
        after_sync_scroll = client.scroll_widget(notes_loc)
        after_sync_sel = client.get_text_selection(notes_loc)
        assert after_sync_scroll["vertical"] == target_v
        assert after_sync_sel["start"] == 12
        assert after_sync_sel["end"] == 48
    finally:
        _dismiss_active_modal_if_any(session)


def test_update_channel_switching_and_preferences_persistence(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_channels"
    install_sample_plugin_dir(
        case_dir / "config" / "plugins",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )
    updater_cfg = build_multi_release_updater_scenario(
        tmp_path / "updater_multi",
        current_version="1.0.0",
        stable_version="1.5.0",
        prerelease_version="2.0.0-rc.1",
    )
    catalog_cfg = build_multi_release_catalog_scenario(
        tmp_path / "catalog_multi",
        plugin_id=_SAMPLE_PLUGIN_ID,
        stable_version="1.1.0",
        prerelease_version="2.0.0-rc.1",
    )
    config_path = tmp_path / "mock_services.json"
    write_mock_services_config(config_path, catalog=catalog_cfg, updater=updater_cfg)

    session = _launch_with_services(
        studio_launcher,
        case_dir=case_dir,
        config_path=config_path,
        settings_overrides={
            "update_channel": "stable",
            "update_channel_explicit": True,
        },
    )
    client = session.client
    settings_path = session.config_dir / "settings.json"
    try:
        _open_update_dialog(session)
        _wait_for_unified_check_done(session, expected_rows=2)

        stable_labels = _dialog_label_texts(session)
        assert any("1.5.0" in text for text in stable_labels), stable_labels
        assert all("2.0.0-rc.1" not in text for text in stable_labels), stable_labels

        client.select_list_item({"ui_id": "dialog.update.table"}, text="Plugin", column=1)
        _wait_for_label_matching(
            session,
            lambda labels: any("v1.1.0" in text for text in labels),
            description="stable plugin v1.1.0 selected",
        )

        # Switch to prerelease channel -> auto re-check finds 2.0.0-rc.1 for app and plugin.
        client.select_combo({"ui_id": "dialog.update.channel"}, data="prerelease")
        _wait_for_unified_check_done(session, expected_rows=2)
        _wait_for_label_matching(
            session,
            lambda labels: any("2.0.0-rc.1" in text for text in labels),
            description="prerelease 2.0.0-rc.1 surfaced",
        )
        client.select_list_item({"ui_id": "dialog.update.table"}, text="App", column=1)
        _wait_for_label_matching(
            session,
            lambda labels: any("[pre-release]" in text for text in labels),
            description="app pre-release badge displayed",
        )
        client.select_list_item({"ui_id": "dialog.update.table"}, text="Plugin", column=1)
        _wait_for_label_matching(
            session,
            lambda labels: any("2.0.0-rc.1" in text for text in labels),
            description="plugin prerelease 2.0.0-rc.1 displayed",
        )

        _wait_for_settings(
            settings_path,
            lambda doc: (
                doc.get("update_channel") == "prerelease"
                and doc.get("update_channel_explicit") is True
            ),
            description="update_channel=prerelease and explicit=True persisted",
        )

        # Toggle auto-check checkbox and confirm persistence in settings.json.
        client.click({"ui_id": "dialog.update.auto_check"})
        _wait_for_settings(
            settings_path,
            lambda doc: doc.get("auto_check_updates") is True,
            description="auto_check_updates=True persisted",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_updater_http_errors_missing_checksums_and_etag_304(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "mock_services.json"
    error_cases: list[tuple[str, dict[str, Any], tuple[str, ...]]] = [
        (
            "http_404",
            {"status": 404, "body": '{"message":"Not Found"}', "content_type": "application/json"},
            ("http 404", "not found"),
        ),
        (
            "http_429",
            {
                "status": 429,
                "body": '{"message":"rate limit"}',
                "content_type": "application/json",
                "headers": {"Retry-After": "60"},
            },
            ("rate limit", "429", "60s"),
        ),
        (
            "http_403_ratelimit",
            {
                "status": 403,
                "body": '{"message":"rate limit"}',
                "content_type": "application/json",
                "headers": {"X-RateLimit-Remaining": "0", "Retry-After": "120"},
            },
            ("rate limit", "403", "120s"),
        ),
        (
            "urlerror_offline",
            {"error": "Network is unreachable"},
            ("network error", "unreachable"),
        ),
        (
            "timeout",
            {"error": "timeout"},
            ("timed out",),
        ),
        (
            "invalid_json",
            {"status": 200, "body": "{not-json", "content_type": "application/json"},
            ("parse", "json"),
        ),
    ]
    write_mock_services_config(
        config_path,
        updater=_make_api_error_updater(route=error_cases[0][1]),
    )

    session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_errors",
        config_path=config_path,
    )
    client = session.client
    try:
        _open_update_dialog(session)
        for case_name, route, expected_tokens in error_cases:
            if case_name != error_cases[0][0]:
                write_mock_services_config(
                    config_path, updater=_make_api_error_updater(route=route)
                )
                _wait_for_enabled(
                    session,
                    {"ui_id": "dialog.update.check_btn"},
                    description=f"check button ready before {case_name}",
                )
                client.click({"ui_id": "dialog.update.check_btn"})
            labels = _wait_for_label_matching(
                session,
                lambda texts, tokens=expected_tokens: any(
                    all(tok in t.lower() for tok in tokens) for t in texts
                ),
                description=f"error message for {case_name}",
            )
            assert any(all(tok in t.lower() for tok in expected_tokens) for t in labels)

        # Missing SHA256SUMS.txt asset prevents automatic install.
        missing_sums_dir = tmp_path / "updater_no_sums"
        no_sums_scenario = build_updater_scenario(
            missing_sums_dir,
            current_version="1.0.0",
            latest_version="2.0.0",
            release_tag="v2.0.0",
        )
        _rewrite_updater_releases_json(
            no_sums_scenario,
            missing_sums_dir,
            lambda releases: releases[0].update(
                {"assets": [a for a in releases[0]["assets"] if a["name"] != "SHA256SUMS.txt"]}
            ),
        )
        write_mock_services_config(config_path, updater=no_sums_scenario)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.check_btn"},
            description="check button ready before missing SHA256SUMS",
        )
        client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_check_idle(session)
        _wait_for_label_matching(
            session,
            lambda texts: any("checksum manifest is missing" in t.lower() for t in texts),
            description="missing SHA256SUMS warning",
        )
        assert int(client.query({"ui_id": "dialog.update.action_btn"}).get("count", 0)) == 0

        # ETag 200 populates cache, then forced HTTP 304 reuses cached release cleanly.
        etag_dir = tmp_path / "updater_etag"
        etag_scenario = build_updater_scenario(
            etag_dir,
            current_version="1.0.0",
            latest_version="2.0.0",
            release_tag="v2.0.0",
        )
        for url, route in etag_scenario["routes"].items():
            if "/releases?" in url and isinstance(route, dict):
                route["etag"] = '"e2e-v2-etag"'
        write_mock_services_config(config_path, updater=etag_scenario)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.check_btn"},
            description="check button ready before ETag 200",
        )
        client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled after ETag 200",
        )

        # Rewrite API routes to 304 with empty body: succeeds strictly via cached ETag entry.
        for url in list(etag_scenario["routes"]):
            if "/releases?" in url:
                etag_scenario["routes"][url] = {
                    "status": 304,
                    "body": "",
                    "etag": '"e2e-v2-etag"',
                }
        write_mock_services_config(config_path, updater=etag_scenario)
        client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled after HTTP 304 cache reuse",
        )
        notes = str(client.get_widget_info({"ui_id": "dialog.update.notes"}).get("text") or "")
        assert "v2.0.0" in notes
    finally:
        _dismiss_active_modal_if_any(session)


def test_remote_catalog_refresh_and_offline_fallback(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    remote_url = "https://github.com/nulz-org/studio/releases/download/v2.0.0/plugin-catalog.json"
    cache_path = tmp_path / "plugin-catalog-cache.json"
    remote_doc = {
        "schema_version": "1.0",
        "plugins": [
            {
                "plugin_id": "e2e.remote.refreshed",
                "name": "E2E Remote Refreshed Plugin",
                "description": "Fetched via refresh_remote_entries.",
                "author": "nulz-e2e",
                "github_repo": "nulz-org/e2e-remote-refreshed",
                "asset_prefix": "e2e-remote-refreshed-",
                "asset_suffix": ".zip",
                "api_version": "1.0",
                "capabilities": ["logparam_alias"],
                "homepage": "https://github.com/nulz-org/e2e-remote-refreshed",
                "tags": ["e2e"],
            }
        ],
    }
    config_ok = tmp_path / "mock_catalog_ok.json"
    write_mock_services_config(
        config_ok,
        catalog={
            "entries": [],
            "remote_catalog_url": remote_url,
            "cache_path": str(cache_path),
            "current_app_version": "1.0.0",
            "routes": {
                remote_url: {
                    "status": 200,
                    "content_type": "application/json",
                    "body": json.dumps(remote_doc),
                }
            },
        },
    )

    ok_session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_cat_remote_ok",
        config_path=config_ok,
    )
    try:
        ok_session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        ok_session.client.wait_for_modal(ui_id="dialog.plugins")
        ok_session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        ok_session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})

        deadline = time.monotonic() + 10.0
        while not _find_catalog_plugin_row(ok_session, "e2e.remote.refreshed"):
            if time.monotonic() >= deadline:
                raise AssertionError("Remote catalog plugin did not appear after refresh")
            time.sleep(0.05)
        assert cache_path.is_file()
    finally:
        _dismiss_active_modal_if_any(ok_session)

    # Offline fallback without cache falls back cleanly to bundled catalog.
    offline_cache = tmp_path / "missing-cache.json"
    config_offline = tmp_path / "mock_catalog_offline.json"
    write_mock_services_config(
        config_offline,
        catalog={
            "entries": [],
            "remote_catalog_url": remote_url,
            "cache_path": str(offline_cache),
            "current_app_version": "1.0.0",
            "routes": {remote_url: {"error": "offline"}},
        },
    )
    offline_session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_cat_remote_offline",
        config_path=config_offline,
    )
    try:
        offline_session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        offline_session.client.wait_for_modal(ui_id="dialog.plugins")
        offline_session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        offline_session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        deadline = time.monotonic() + 10.0
        while True:
            info = offline_session.client.get_widget_info({"ui_id": "dialog.plugins.catalog_table"})
            if int(info.get("count") or 0) >= 1:
                break
            if time.monotonic() >= deadline:
                raise AssertionError("Bundled catalog fallback did not populate catalog_table")
            time.sleep(0.05)
        assert not offline_cache.exists()
    finally:
        _dismiss_active_modal_if_any(offline_session)


def test_safety_banner_cancel_downloads_and_unified_edge_cases(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    # Part A: Safety banner blocks install while recording, then auto-clears on stop.
    safety_cfg = tmp_path / "mock_safety.json"
    safety_scenario = build_updater_scenario(
        tmp_path / "updater_safety",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
    )
    write_mock_services_config(safety_cfg, updater=safety_scenario)
    safety_session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_safety",
        config_path=safety_cfg,
    )
    try:
        safety_session.client.trigger_action(action_key="rec.toggle")
        _open_update_dialog(safety_session)
        _wait_for_enabled(
            safety_session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled during recording",
        )
        _wait_for_label_matching(
            safety_session,
            lambda texts: any(
                "cannot install update right now" in t.lower() and "recording" in t.lower()
                for t in texts
            ),
            description="safety banner displayed during recording",
        )
        safety_session.client.dialog_action("reject", locator={"ui_id": "dialog.update"})
        safety_session.client.wait_for_dialog_closed(ui_id="dialog.update")
        safety_session.client.trigger_action(action_key="rec.toggle")
        _open_update_dialog(safety_session)
        _wait_for_enabled(
            safety_session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled after stopping recording",
        )
        deadline = time.monotonic() + 3.0
        while True:
            labels = _dialog_label_texts(safety_session)
            if all("cannot install update right now" not in t.lower() for t in labels):
                break
            if time.monotonic() >= deadline:
                raise AssertionError(f"Safety banner stayed visible after stop: {labels!r}")
            time.sleep(0.1)
    finally:
        _dismiss_active_modal_if_any(safety_session)

    # Part B: Slow streaming download cancellation in both UpdateDialog and PluginManagerDialog.
    cancel_cfg = tmp_path / "mock_cancel.json"
    popen_cancel_log = tmp_path / "popen_cancel.jsonl"
    slow_updater = _build_slow_updater_scenario(tmp_path / "updater_slow")
    slow_updater["popen_log_path"] = str(popen_cancel_log)
    slow_catalog = _build_slow_catalog_scenario(tmp_path / "catalog_slow")
    write_mock_services_config(cancel_cfg, catalog=slow_catalog, updater=slow_updater)

    cancel_session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_cancel",
        config_path=cancel_cfg,
    )
    try:
        # Cross-navigation from PluginManagerDialog -> UpdateDialog via open_updates_btn.
        cancel_session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        cancel_session.client.wait_for_modal(ui_id="dialog.plugins")
        cancel_session.client.click(
            {"ui_id": "dialog.plugins.open_updates_btn"}, async_dispatch=True
        )
        cancel_session.client.wait_for_no_modal()
        cancel_session.client.wait_for_dialog(ui_id="dialog.update", modal=False)

        _wait_for_enabled(
            cancel_session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled before slow app download",
        )
        cancel_session.client.click({"ui_id": "dialog.update.action_btn"})
        _wait_for_enabled(
            cancel_session,
            {"ui_id": "dialog.update.cancel_dl_btn"},
            description="cancel download button visible in UpdateDialog",
        )
        cancel_session.client.click({"ui_id": "dialog.update.cancel_dl_btn"})
        _wait_for_label_matching(
            cancel_session,
            lambda texts: any("download cancelled" in t.lower() for t in texts),
            description="app download cancelled confirmation",
        )
        assert not popen_cancel_log.exists()
        cancel_session.client.dialog_action("reject", locator={"ui_id": "dialog.update"})
        cancel_session.client.wait_for_dialog_closed(ui_id="dialog.update")

        # Cancel catalog plugin download via dialog.plugins.cancel_btn.
        cancel_session.client.trigger_action(ui_id="menu.tools.plugins", async_dispatch=True)
        cancel_session.client.wait_for_modal(ui_id="dialog.plugins")
        cancel_session.client.click_tab({"ui_id": "dialog.plugins.tabs"}, index=1)
        cancel_session.client.wait_for({"ui_id": "dialog.plugins.catalog_table"})
        cancel_session.client.select_list_item(
            {"ui_id": "dialog.plugins.catalog_table"},
            text=_SAMPLE_PLUGIN_ID,
            column=1,
        )
        _wait_for_enabled(
            cancel_session,
            {"ui_id": "dialog.plugins.install_catalog_btn"},
            description="install catalog button enabled before slow plugin download",
        )
        cancel_session.client.click({"ui_id": "dialog.plugins.install_catalog_btn"})
        _wait_for_enabled(
            cancel_session,
            {"ui_id": "dialog.plugins.cancel_btn"},
            description="cancel button visible in PluginManagerDialog",
        )
        cancel_session.client.click({"ui_id": "dialog.plugins.cancel_btn"})
        deadline = time.monotonic() + 10.0
        while True:
            st = str(
                cancel_session.client.get_widget_info({"ui_id": "dialog.plugins.status"}).get(
                    "text"
                )
                or ""
            )
            if "cancelled" in st.lower():
                break
            if time.monotonic() >= deadline:
                raise AssertionError(f"Expected cancelled status, got {st!r}")
            time.sleep(0.05)
        assert not (cancel_session.config_dir / "plugins" / _SAMPLE_PLUGIN_ID).exists()
    finally:
        _dismiss_active_modal_if_any(cancel_session)


def test_unified_app_skip_plugin_failure_blocks_update_all_and_url_validation(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "case_unified_edges"
    install_sample_plugin_dir(
        case_dir / "config" / "plugins",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.0.0",
        release_tag="v1.0.0",
        marker_value="v1",
    )
    bad_plugin_catalog = build_catalog_scenario(
        tmp_path / "catalog_corrupt_v11",
        plugin_id=_SAMPLE_PLUGIN_ID,
        version="1.1.0",
        release_tag="v1.1.0",
        corrupt_sha256=True,
        marker_value="bad11",
    )
    popen_log = tmp_path / "popen_blocked.jsonl"
    updater_dir = tmp_path / "updater_valid_v2"
    updater_cfg = build_updater_scenario(
        updater_dir,
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        popen_log_path=popen_log,
    )
    config_path = tmp_path / "mock_services.json"
    write_mock_services_config(config_path, catalog=bad_plugin_catalog, updater=updater_cfg)

    session = _launch_with_services(
        studio_launcher,
        case_dir=case_dir,
        config_path=config_path,
        settings_overrides={
            "update_channel": "stable",
            "update_channel_explicit": True,
        },
    )
    client = session.client
    try:
        _open_update_dialog(session)
        _wait_for_unified_check_done(session, expected_rows=2)

        # Valid HTTPS github.com html_url shows open_page_btn; untrusted anchor link is ignored.
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.open_page_btn"},
            description="Release Page button visible for valid github.com HTTPS URL",
        )
        client.activate_link(
            {"ui_id": "dialog.update.notes"},
            href="http://evil.example/bad",
            require_present=False,
        )

        # Plugin failure during Update All aborts app install (popen_log never created).
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.update_all_btn"},
            description="Update All (2) button enabled",
        )
        client.click({"ui_id": "dialog.update.update_all_btn"})
        _wait_for_label_matching(
            session,
            lambda texts: any("failed:" in t.lower() and "sha-256" in t.lower() for t in texts),
            description="Update All reports plugin SHA-256 failure",
        )
        assert not popen_log.exists()

        # Unified App Skip leaves dialog OPEN showing remaining plugin update.
        client.select_list_item({"ui_id": "dialog.update.table"}, text="App", column=1)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.skip_btn"},
            description="App Skip Version button enabled",
        )
        client.click({"ui_id": "dialog.update.skip_btn"})
        _wait_for_settings(
            session.config_dir / "settings.json",
            lambda doc: doc.get("skipped_version") == "2.0.0",
            description="skipped_version=2.0.0 persisted",
        )
        open_dlgs = client.get_state().get("open_dialogs", [])
        assert any(isinstance(d, dict) and d.get("ui_id") == "dialog.update" for d in open_dlgs)
        assert int(client.query({"ui_id": "dialog.update.table"}).get("count", 0)) == 1

        # Untrusted/non-HTTPS html_url hides open_page_btn cleanly.
        _rewrite_updater_releases_json(
            updater_cfg,
            updater_dir,
            lambda releases: releases[0].update({"html_url": "http://github.com/insecure"}),
        )
        write_mock_services_config(config_path, catalog=bad_plugin_catalog, updater=updater_cfg)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.check_btn"},
            description="check button ready before insecure html_url check",
        )
        client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_unified_check_done(session, expected_rows=2)
        client.select_list_item({"ui_id": "dialog.update.table"}, text="App", column=1)
        _wait_for_hidden(
            session,
            {"ui_id": "dialog.update.open_page_btn"},
            description="Release Page button hidden for non-HTTPS html_url",
        )
    finally:
        _dismiss_active_modal_if_any(session)


def test_startup_persistent_update_toast(
    studio_launcher: Callable[..., StudioSession],
    qpa_platform: str | None,
    tmp_path: Path,
) -> None:
    eff_qpa = (qpa_platform or os.environ.get("QT_QPA_PLATFORM", "")).strip().lower()
    if eff_qpa in _HEADLESS_QPA:
        _skip_case(f"Background startup update check is suppressed on QPA={eff_qpa!r}")

    config_path = tmp_path / "mock_toast.json"
    scenario = build_updater_scenario(
        tmp_path / "updater_toast",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
    )
    write_mock_services_config(config_path, updater=scenario)

    session = _launch_with_services(
        studio_launcher,
        case_dir=tmp_path / "case_toast",
        config_path=config_path,
        settings_overrides={"auto_check_updates": True},
    )
    client = session.client
    try:
        state = client.wait_for_state(
            lambda s: any(
                toast.get("toast_key") == "app.update" and "v2.0.0" in str(toast.get("text") or "")
                for toast in s.get("toasts", ())
            ),
            timeout=12.0,
            description="persistent app.update toast after background startup check",
        )
        assert any(toast.get("toast_key") == "app.update" for toast in state["toasts"])

        client.click({"ui_id": "toast.action", "text": "Update"}, async_dispatch=True)
        client.wait_for_dialog(ui_id="dialog.update", modal=False)
    finally:
        _dismiss_active_modal_if_any(session)
