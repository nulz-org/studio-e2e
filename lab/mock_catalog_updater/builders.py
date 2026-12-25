"""Deterministic local artifact and route builders for catalog and updater E2E tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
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


def _sanitize_identifier(raw: str, *, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        return f"p_{cleaned}"
    return cleaned


def _corrupted_digest(real_sha256: str) -> str:
    alt = "0" * 64
    return "1" * 64 if real_sha256.lower() == alt else alt


def _write_zip_text(archive: zipfile.ZipFile, name: str, text: str) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, text.encode("utf-8"))


def _platform_metadata(platform_os: str, platform_arch: str) -> tuple[bool, str]:
    os_norm = platform_os.strip().lower()
    arch_norm = platform_arch.strip().lower()
    if os_norm == "macos" and arch_norm == "arm64":
        return True, "macOS Apple Silicon (arm64)"
    if os_norm == "windows" and arch_norm == "x64":
        return True, "Windows x64"
    return False, f"{platform_os} ({platform_arch})"


def build_sha256sums_text(entries: Sequence[tuple[str, str]]) -> str:
    """Format standard ``<sha256>  <filename>`` lines for ``SHA256SUMS.txt``."""
    lines = [f"{digest.strip().lower()}  {filename}" for filename, digest in entries]
    return ("\n".join(lines) + "\n") if lines else ""


def write_mock_services_config(
    config_path: Path,
    *,
    catalog: dict[str, Any] | None = None,
    updater: dict[str, Any] | None = None,
) -> Path:
    """Atomically write the JSON configuration consumed by ``nulz_e2e_services_mock``."""
    target = Path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "catalog": catalog,
        "updater": updater,
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".mock_services_", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def build_sample_plugin_zip(  # noqa: PLR0913
    dest_zip: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    name: str = "E2E Sample Catalog Plugin",
    version: str = "1.0.0",
    description: str = "Synthetic catalog test plugin.",
    marker_value: str = "v1",
) -> tuple[Path, str]:
    """Create a valid toolkit-free Plugin API v1.0 ``.zip`` package and return its SHA-256."""
    target = Path(dest_zip)
    target.parent.mkdir(parents=True, exist_ok=True)
    pkg_name = _sanitize_identifier(plugin_id, fallback="e2e_sample_catalog")
    alias_suffix = _sanitize_identifier(marker_value, fallback="v1")
    alias_key = f"e2e_{alias_suffix}"

    manifest_toml = (
        "[plugin]\n"
        f"id = {json.dumps(plugin_id)}\n"
        f"name = {json.dumps(name)}\n"
        f"version = {json.dumps(version)}\n"
        'api_version = "1.0"\n'
        f"entrypoint = {json.dumps(f'{pkg_name}:SampleCatalogPlugin')}\n"
        'capabilities = ["logparam_alias"]\n'
        "default_enabled = true\n"
        f"description = {json.dumps(description)}\n"
    )
    plugin_source = (
        '"""Synthetic E2E sample plugin implementing Plugin API v1.0."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from nulz.plugins.api import PluginManifest\n\n\n"
        "class SampleCatalogPlugin:\n"
        "    manifest = PluginManifest(\n"
        f"        plugin_id={json.dumps(plugin_id)},\n"
        f"        name={json.dumps(name)},\n"
        f"        version={json.dumps(version)},\n"
        '        api_version="1.0",\n'
        f"        description={json.dumps(description)},\n"
        '        capabilities=("logparam_alias",),\n'
        "        default_enabled=True,\n"
        "    )\n\n"
        "    def register_core(self, ctx: Any) -> None:\n"
        f'        ctx.register_logparam_aliases({{{json.dumps(alias_key)}: "rpm"}})\n'
    )

    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        _write_zip_text(archive, "plugin.toml", manifest_toml)
        _write_zip_text(archive, f"{pkg_name}/__init__.py", plugin_source)

    return target, _sha256_file(target)


def build_catalog_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    version: str = "1.0.0",
    release_tag: str = "v1.0.0",
    corrupt_sha256: bool = False,
    repo: str = "nulz-org/e2e-sample-plugin",
    marker_value: str = "v1",
) -> dict[str, Any]:
    """Generate sample plugin archive, checksums, and mock catalog config dictionary."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = plugin_id.replace(".", "-")
    asset_prefix = f"{slug}-"
    asset_suffix = ".zip"
    asset_name = f"{asset_prefix}{version}{asset_suffix}"
    zip_path = out_dir / asset_name
    _zip_out, real_sha = build_sample_plugin_zip(
        zip_path,
        plugin_id=plugin_id,
        version=version,
        marker_value=marker_value,
    )
    listed_sha = _corrupted_digest(real_sha) if corrupt_sha256 else real_sha

    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(
        build_sha256sums_text([(asset_name, listed_sha)]),
        encoding="utf-8",
    )

    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    asset_url = f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{release_tag}/SHA256SUMS.txt"
    releases_payload = [
        {
            "tag_name": release_tag,
            "name": f"{plugin_id} {release_tag}",
            "draft": False,
            "prerelease": "-" in version,
            "published_at": "2026-01-15T12:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
            "body": f"Synthetic E2E release {release_tag} for {plugin_id}.",
            "assets": [
                {
                    "name": asset_name,
                    "browser_download_url": asset_url,
                    "size": zip_path.stat().st_size,
                    "content_type": "application/zip",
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
    releases_path = out_dir / "catalog-releases.json"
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
        "asset_path": str(zip_path),
        "checksums_path": str(sums_path),
        "sha256": real_sha,
        "listed_sha256": listed_sha,
    }


def build_updater_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    current_version: str = "1.0.0",
    latest_version: str = "2.0.0",
    release_tag: str = "v2.0.0",
    corrupt_sha256: bool = False,
    fail_api_http_status: int | None = None,
    repo: str = "nulz-org/studio",
    platform_os: str = "macos",
    platform_arch: str = "arm64",
    asset_suffix: str = "-macos-arm64.dmg",
    is_packaged: bool = False,
    popen_log_path: Path | None = None,
) -> dict[str, Any]:
    """Generate updater artifact, checksums, and mock updater config dictionary.

    Defaults to ``asset_suffix="-macos-arm64.dmg"`` and ``is_packaged=False`` so
    ``prepare_verified_update`` and ``execute_prepared_update`` run cleanly on both
    macOS and Linux offscreen CI without requiring Apple ``codesign`` verification
    or packaged Linux installer support while still enforcing SHA-256 and safety gates.
    """
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    asset_name = f"nulz-v{latest_version}{asset_suffix}"
    asset_path = out_dir / asset_name
    asset_bytes = f"NULZ-E2E-MOCK-UPDATE-ARTIFACT:{latest_version}:{asset_name}\n".encode()
    asset_path.write_bytes(asset_bytes)

    real_sha = _sha256_file(asset_path)
    listed_sha = _corrupted_digest(real_sha) if corrupt_sha256 else real_sha
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(
        build_sha256sums_text([(asset_name, listed_sha)]),
        encoding="utf-8",
    )

    api_url_50 = f"https://api.github.com/repos/{repo}/releases?per_page=50"
    api_url_30 = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    asset_url = f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{release_tag}/SHA256SUMS.txt"
    content_type = (
        "application/octet-stream" if asset_suffix.endswith(".dmg") else "application/zip"
    )

    releases_payload = [
        {
            "tag_name": release_tag,
            "name": f"nulz studio {release_tag}",
            "draft": False,
            "prerelease": "-" in latest_version,
            "published_at": "2026-01-20T12:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
            "body": f"## Changes\n- Synthetic E2E update {release_tag}.\n",
            "assets": [
                {
                    "name": asset_name,
                    "browser_download_url": asset_url,
                    "size": len(asset_bytes),
                    "content_type": content_type,
                    "digest": f"sha256:{listed_sha}",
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
    releases_path = out_dir / "updater-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")

    if fail_api_http_status is not None:
        api_route: dict[str, Any] = {
            "status": int(fail_api_http_status),
            "body": json.dumps({"message": f"Mock HTTP {fail_api_http_status}"}),
            "content_type": "application/json",
        }
    else:
        api_route = {
            "file_path": str(releases_path),
            "content_type": "application/json",
            "status": 200,
        }

    supported, label = _platform_metadata(platform_os, platform_arch)
    return {
        "current_version": current_version,
        "repo": repo,
        "platform_target": {
            "os_name": platform_os,
            "arch": platform_arch,
            "supported": supported,
            "label": label,
        },
        "is_packaged": bool(is_packaged),
        "popen_log_path": str(popen_log_path) if popen_log_path is not None else "",
        "routes": {
            api_url_50: api_route,
            api_url_30: api_route,
            asset_url: {
                "file_path": str(asset_path),
                "content_type": content_type,
                "status": 200,
            },
            sums_url: {
                "file_path": str(sums_path),
                "content_type": "text/plain; charset=utf-8",
                "status": 200,
            },
        },
        "asset_path": str(asset_path),
        "checksums_path": str(sums_path),
        "sha256": real_sha,
        "listed_sha256": listed_sha,
    }
