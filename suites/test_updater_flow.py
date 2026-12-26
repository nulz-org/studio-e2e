"""Live out-of-process E2E tests for UpdateDialog and verified update hand-off."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT
from lab.mock_catalog_updater import build_updater_scenario, write_mock_services_config

if TYPE_CHECKING:
    from collections.abc import Callable

    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e

_MOCK_PLUGIN_ID = "nulz.e2e.services_mock"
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
    entries: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries


def _dismiss_active_modal_if_any(session: StudioSession) -> None:
    for _ in range(5):
        if session.client.get_state().get("active_modal") is None:
            return
        session.client.dialog_action("reject")
        session.client.process_events(rounds=3)
    session.client.wait_for_no_modal()


def _launch_with_updater(
    studio_launcher: Callable[..., StudioSession],
    config_path: Path,
) -> StudioSession:
    return studio_launcher(
        demo=True,
        extra_plugin_dirs=(_LAB_PLUGINS_DIR,),
        extra_enabled_plugins=(_MOCK_PLUGIN_ID,),
        extra_env={_MOCK_SERVICES_ENV: str(config_path)},
    )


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


def _wait_for_popen_records(
    log_path: Path,
    *,
    min_count: int = 1,
    timeout: float = 15.0,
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


def _dialog_label_texts(session: StudioSession) -> list[str]:
    res = session.client.query({"class_name": "QLabel", "within": {"ui_id": "dialog.update"}})
    matches = res.get("matches", [])
    if not isinstance(matches, list):
        return []
    return [str(m.get("text") or "") for m in matches if isinstance(m, dict)]


def _wait_for_update_download_failure(
    session: StudioSession,
    *,
    timeout: float = 15.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    last_labels: list[str] = []
    while True:
        progress_count = int(
            session.client.query({"ui_id": "dialog.update.progress"}).get("count", 0)
        )
        action_matches = session.client.query({"ui_id": "dialog.update.action_btn"}, limit=1).get(
            "matches", []
        )
        action_ready = bool(
            isinstance(action_matches, list)
            and action_matches
            and action_matches[0].get("visible")
            and action_matches[0].get("enabled")
        )
        last_labels = _dialog_label_texts(session)
        has_sha_error = any("sha-256" in text.lower() for text in last_labels)
        if progress_count == 0 and action_ready and has_sha_error:
            return last_labels
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out after {timeout:.2f}s waiting for updater SHA-256 failure; "
                f"progress_count={progress_count}, action_ready={action_ready}, "
                f"labels={last_labels!r}"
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


def _open_update_dialog(session: StudioSession) -> None:
    session.client.trigger_action(ui_id="menu.app.check_updates", async_dispatch=True)
    session.client.wait_for_modal(ui_id="dialog.update")


def test_updater_check_download_verify_and_install_via_di_popen(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "mock_services.json"
    popen_log_path = tmp_path / "popen.jsonl"
    scenario = build_updater_scenario(
        tmp_path / "updater_ok",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        popen_log_path=popen_log_path,
    )
    write_mock_services_config(config_path, updater=scenario)
    asset_name = Path(str(scenario["asset_path"])).name

    session = _launch_with_updater(studio_launcher, config_path)
    try:
        _open_update_dialog(session)
        _wait_for_enabled(
            session,
            {"ui_id": "dialog.update.action_btn"},
            description="update dialog action button enabled",
        )
        notes = str(session.client.get_widget_info({"ui_id": "dialog.update.notes"}).get("text"))
        assert "v2.0.0" in notes

        session.client.click({"ui_id": "dialog.update.action_btn"})
        records = _wait_for_popen_records(popen_log_path, min_count=1)
        cmd = [str(part) for part in records[0]["cmd"]]
        downloaded = _resolve_downloaded_asset_from_cmd(cmd, asset_name)
        assert _sha256_file(downloaded) == scenario["sha256"]
    finally:
        _dismiss_active_modal_if_any(session)


def test_updater_rejects_bad_sha256_then_retries_and_supports_skip_version(
    studio_launcher: Callable[..., StudioSession],
    tmp_path: Path,
) -> None:
    # Part A: reject corrupt SHA-256, then retry cleanly after live config repair.
    retry_config_path = tmp_path / "mock_services_retry.json"
    popen_log_path = tmp_path / "popen_retry.jsonl"
    bad_scenario = build_updater_scenario(
        tmp_path / "updater_bad",
        current_version="1.0.0",
        latest_version="2.0.0",
        release_tag="v2.0.0",
        corrupt_sha256=True,
        popen_log_path=popen_log_path,
    )
    write_mock_services_config(retry_config_path, updater=bad_scenario)
    asset_name = Path(str(bad_scenario["asset_path"])).name

    retry_session = _launch_with_updater(studio_launcher, retry_config_path)
    try:
        _open_update_dialog(retry_session)
        _wait_for_enabled(
            retry_session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled before corrupt download",
        )
        retry_session.client.click({"ui_id": "dialog.update.action_btn"})
        labels = _wait_for_update_download_failure(retry_session)
        assert any("sha-256" in text.lower() for text in labels)
        assert not popen_log_path.exists()

        good_scenario = build_updater_scenario(
            tmp_path / "updater_fixed",
            current_version="1.0.0",
            latest_version="2.0.0",
            release_tag="v2.0.0",
            corrupt_sha256=False,
            popen_log_path=popen_log_path,
        )
        write_mock_services_config(retry_config_path, updater=good_scenario)

        # Re-check so release metadata (asset API digest) refreshes alongside SHA256SUMS.txt.
        _wait_for_enabled(
            retry_session,
            {"ui_id": "dialog.update.check_btn"},
            description="check again button enabled before retry",
        )
        retry_session.client.click({"ui_id": "dialog.update.check_btn"})
        _wait_for_enabled(
            retry_session,
            {"ui_id": "dialog.update.action_btn"},
            description="action button enabled after re-checking fixed release",
        )
        retry_session.client.click({"ui_id": "dialog.update.action_btn"})
        records = _wait_for_popen_records(popen_log_path, min_count=1)
        cmd = [str(part) for part in records[0]["cmd"]]
        downloaded = _resolve_downloaded_asset_from_cmd(cmd, asset_name)
        assert _sha256_file(downloaded) == good_scenario["sha256"]
    finally:
        _dismiss_active_modal_if_any(retry_session)

    # Part B: persist skipped_version into isolated settings.json.
    skip_config_path = tmp_path / "mock_services_skip.json"
    skip_scenario = build_updater_scenario(
        tmp_path / "updater_skip",
        current_version="1.0.0",
        latest_version="2.1.0",
        release_tag="v2.1.0",
    )
    write_mock_services_config(skip_config_path, updater=skip_scenario)

    skip_session = _launch_with_updater(studio_launcher, skip_config_path)
    try:
        _open_update_dialog(skip_session)
        _wait_for_enabled(
            skip_session,
            {"ui_id": "dialog.update.skip_btn"},
            description="skip version button enabled",
        )
        skip_session.client.click({"ui_id": "dialog.update.skip_btn"})
        skip_session.client.wait_for_no_modal()

        settings_file = skip_session.config_dir / "settings.json"
        deadline = time.monotonic() + 10.0
        persisted_version = ""
        while True:
            try:
                doc = json.loads(settings_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                doc = {}
            persisted_version = str(doc.get("skipped_version") or "")
            if persisted_version == "2.1.0":
                break
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Expected skipped_version='2.1.0' in {settings_file}, "
                    f"got {persisted_version!r}"
                )
            time.sleep(0.05)
        assert persisted_version == "2.1.0"
    finally:
        _dismiss_active_modal_if_any(skip_session)
