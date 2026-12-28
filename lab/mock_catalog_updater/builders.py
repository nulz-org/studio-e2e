"""Deterministic local artifact and route builders for catalog and updater E2E tests."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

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


def _write_zip_bytes(archive: zipfile.ZipFile, name: str, data: bytes, *, mode: int) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = mode << 16
    archive.writestr(info, data)


def _write_atomic_json(target: Path, payload: Mapping[str, Any] | dict[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}_", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _validate_archive_rel_parts(raw_name: str) -> list[str]:
    norm = raw_name.replace("\\", "/")
    if not norm or "\x00" in norm or norm.startswith("/"):
        raise ValueError(f"Unsafe zip member path: {raw_name!r}")
    parts = [part for part in norm.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise ValueError(f"Zip member escapes destination: {raw_name!r}")
    return parts


def _pack_directory_zip_python(bundle_path: Path, zip_path: Path) -> None:
    parent = bundle_path.parent
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in [bundle_path, *sorted(bundle_path.rglob("*"))]:
            rel = item.relative_to(parent).as_posix()
            if item.is_dir():
                info = zipfile.ZipInfo(filename=f"{rel}/", date_time=_FIXED_ZIP_TIME)
                info.external_attr = 0o040755 << 16
                archive.writestr(info, b"")
            elif item.is_file():
                is_exec = item.parent.name == "MacOS" and item.parent.parent.name == "Contents"
                mode = 0o100755 if is_exec else 0o100644
                _write_zip_bytes(archive, rel, item.read_bytes(), mode=mode)


def _write_updater_routes(  # noqa: PLR0913
    out_dir: Path,
    *,
    repo: str,
    latest_version: str,
    release_tag: str,
    asset_path: Path,
    content_type: str,
    corrupt_sha256: bool,
    fail_api_http_status: int | None,
    platform_os: str,
    platform_arch: str,
    is_packaged: bool,
    popen_log_path: Path | None,
    current_version: str,
) -> dict[str, Any]:
    asset_name = asset_path.name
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
                    "size": asset_path.stat().st_size,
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
    payload: dict[str, Any] = {
        "schema_version": 1,
        "catalog": catalog,
        "updater": updater,
    }
    return _write_atomic_json(target, payload)


def build_sample_plugin_zip(  # noqa: PLR0913
    dest_zip: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    name: str = "E2E Sample Catalog Plugin",
    version: str = "1.0.0",
    api_version: str = "1.0",
    description: str = "Synthetic catalog test plugin.",
    marker_value: str = "v1",
) -> tuple[Path, str]:
    """Create a valid toolkit-free Plugin API v1 ``.zip`` package and return its SHA-256."""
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
        f"api_version = {json.dumps(api_version)}\n"
        f"entrypoint = {json.dumps(f'{pkg_name}:SampleCatalogPlugin')}\n"
        'capabilities = ["logparam_alias"]\n'
        "default_enabled = true\n"
        f"description = {json.dumps(description)}\n"
    )
    plugin_source = (
        f'"""Synthetic E2E sample plugin implementing Plugin API v{api_version}."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from nulz_studio_sdk import PluginManifest\n\n\n"
        "class SampleCatalogPlugin:\n"
        "    manifest = PluginManifest(\n"
        f"        plugin_id={json.dumps(plugin_id)},\n"
        f"        name={json.dumps(name)},\n"
        f"        version={json.dumps(version)},\n"
        f"        api_version={json.dumps(api_version)},\n"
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
    content_type = (
        "application/octet-stream" if asset_suffix.endswith((".dmg", ".exe")) else "application/zip"
    )
    return _write_updater_routes(
        out_dir,
        repo=repo,
        latest_version=latest_version,
        release_tag=release_tag,
        asset_path=asset_path,
        content_type=content_type,
        corrupt_sha256=corrupt_sha256,
        fail_api_http_status=fail_api_http_status,
        platform_os=platform_os,
        platform_arch=platform_arch,
        is_packaged=is_packaged,
        popen_log_path=popen_log_path,
        current_version=current_version,
    )


def install_sample_plugin_dir(  # noqa: PLR0913
    plugins_dir: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    name: str = "E2E Sample Catalog Plugin",
    version: str = "1.0.0",
    api_version: str = "1.0",
    release_tag: str = "v1.0.0",
    repo: str = "nulz-org/e2e-sample-plugin",
    marker_value: str = "v1",
) -> tuple[Path, str]:
    """Unpack a sample plugin zip into ``plugins_dir/<plugin_id>`` with catalog metadata."""
    root = Path(plugins_dir)
    root.mkdir(parents=True, exist_ok=True)
    dest_dir = root / plugin_id
    if dest_dir.exists() or dest_dir.is_symlink():
        raise FileExistsError(f"Plugin install target already exists: {dest_dir}")

    slug = plugin_id.replace(".", "-")
    asset_prefix = f"{slug}-"
    asset_suffix = ".zip"
    asset_name = f"{asset_prefix}{version}{asset_suffix}"

    with tempfile.TemporaryDirectory(prefix="nulz_e2e_plugin_") as tmp_dir:
        zip_path, real_sha = build_sample_plugin_zip(
            Path(tmp_dir) / asset_name,
            plugin_id=plugin_id,
            name=name,
            version=version,
            api_version=api_version,
            marker_value=marker_value,
        )
        dest_dir.mkdir(parents=True, exist_ok=False)
        dest_resolved = dest_dir.resolve()
        with zipfile.ZipFile(zip_path, "r") as archive:
            for info in archive.infolist():
                parts = _validate_archive_rel_parts(info.filename)
                if not parts:
                    continue
                target = dest_resolved.joinpath(*parts).resolve()
                if not target.is_relative_to(dest_resolved):
                    raise ValueError(f"Zip member escapes plugin directory: {info.filename!r}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))

    meta_payload = {
        "plugin_id": plugin_id,
        "version": version,
        "api_version": api_version,
        "github_repo": repo,
        "asset_prefix": asset_prefix,
        "asset_suffix": asset_suffix,
        "release_tag": release_tag,
        "asset_name": asset_name,
        "sha256": real_sha,
        "installed_at": "2026-01-01T00:00:00Z",
        "source": "catalog",
    }
    _write_atomic_json(dest_dir / ".install-meta.json", meta_payload)
    return dest_dir, real_sha


def build_dummy_macos_app_bundle(  # noqa: PLR0913
    parent_dir: Path,
    *,
    bundle_name: str = "nulz studio.app",
    version: str = "1.0.0",
    bundle_id: str = "org.nulz.app",
    executable_name: str = "nulz",
    sign: bool = True,
) -> Path:
    """Create a minimal valid dummy ``.app`` bundle suitable for staging and codesign tests."""
    if not bundle_name.endswith(".app"):
        raise ValueError(f"bundle_name must end with '.app', got {bundle_name!r}")
    bundle_path = Path(parent_dir) / bundle_name
    if bundle_path.exists() or bundle_path.is_symlink():
        raise FileExistsError(f"Dummy .app bundle target already exists: {bundle_path}")

    contents_dir = bundle_path / "Contents"
    macos_dir = contents_dir / "MacOS"
    resources_dir = contents_dir / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=False)
    resources_dir.mkdir(parents=True, exist_ok=False)

    exec_path = macos_dir / executable_name
    true_bin = Path("/usr/bin/true")
    if sys.platform == "darwin" and true_bin.is_file():
        # Copy bytes only so BSD restricted file flags are not mirrored into the dummy bundle.
        shutil.copyfile(true_bin, exec_path)
    else:
        exec_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exec_path.chmod(0o755)

    (resources_dir / "version.txt").write_text(f"{version}\n", encoding="utf-8")
    plist_data = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleName": "nulz studio",
        "CFBundleExecutable": executable_name,
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "CFBundlePackageType": "APPL",
    }
    (contents_dir / "Info.plist").write_bytes(plistlib.dumps(plist_data))

    if sign:
        codesign_bin = shutil.which("codesign")
        if sys.platform != "darwin" or codesign_bin is None:
            raise RuntimeError("Ad-hoc signing a dummy .app bundle requires macOS codesign")
        res = subprocess.run(  # noqa: S603
            [codesign_bin, "--force", "--deep", "--sign", "-", str(bundle_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"codesign failed for dummy bundle {bundle_path}: {detail}")
    return bundle_path


def build_macos_app_zip_updater_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    current_version: str = "1.0.0",
    latest_version: str = "2.0.0",
    release_tag: str = "v2.0.0",
    bundle_name: str = "nulz studio.app",
    bundle_id: str = "org.nulz.app",
    executable_name: str = "nulz",
    sign: bool = True,
    tamper_after_sign: bool = False,
    corrupt_sha256: bool = False,
    repo: str = "nulz-org/studio",
    is_packaged: bool = True,
    popen_log_path: Path | None = None,
) -> dict[str, Any]:
    """Generate a macOS ``.app`` ``.zip`` release artifact and mock updater config dictionary."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    bundle_src_dir = out_dir / "bundle_src"
    if bundle_src_dir.exists():
        shutil.rmtree(bundle_src_dir)
    bundle_src_dir.mkdir(parents=True, exist_ok=True)

    bundle_path = build_dummy_macos_app_bundle(
        bundle_src_dir,
        bundle_name=bundle_name,
        version=latest_version,
        bundle_id=bundle_id,
        executable_name=executable_name,
        sign=sign,
    )
    if tamper_after_sign:
        (bundle_path / "Contents" / "Resources" / "version.txt").write_text(
            f"{latest_version}-tampered\n",
            encoding="utf-8",
        )

    asset_path = out_dir / f"nulz-v{latest_version}-macos-arm64.zip"
    ditto_bin = shutil.which("ditto")
    if sys.platform == "darwin" and ditto_bin is not None:
        # --norsrc omits __MACOSX/ so validate_macos_zip_archive sees a single .app root.
        res = subprocess.run(  # noqa: S603
            [ditto_bin, "-c", "-k", "--keepParent", "--norsrc", str(bundle_path), str(asset_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"ditto failed packing {bundle_path}: {detail}")
    elif sign:
        raise RuntimeError("Packing a signed macOS .app archive requires macOS ditto")
    else:
        _pack_directory_zip_python(bundle_path, asset_path)

    scenario = _write_updater_routes(
        out_dir,
        repo=repo,
        latest_version=latest_version,
        release_tag=release_tag,
        asset_path=asset_path,
        content_type="application/zip",
        corrupt_sha256=corrupt_sha256,
        fail_api_http_status=None,
        platform_os="macos",
        platform_arch="arm64",
        is_packaged=is_packaged,
        popen_log_path=popen_log_path,
        current_version=current_version,
    )
    scenario["bundle_name"] = bundle_name
    scenario["bundle_id"] = bundle_id
    scenario["executable_name"] = executable_name
    return scenario


from ._scenarios import (  # noqa: E402
    build_broken_plugin_zip,
    build_incompatible_catalog_entry,
    build_incompatible_catalog_scenario,
    build_invalid_plugin_zip,
    build_long_notes_updater_scenario,
    build_long_release_notes_markdown,
    build_multi_release_catalog_scenario,
    build_multi_release_updater_scenario,
    build_release_compat_catalog_scenario,
)

__all__ = [
    "build_broken_plugin_zip",
    "build_catalog_scenario",
    "build_dummy_macos_app_bundle",
    "build_incompatible_catalog_entry",
    "build_incompatible_catalog_scenario",
    "build_invalid_plugin_zip",
    "build_long_notes_updater_scenario",
    "build_long_release_notes_markdown",
    "build_macos_app_zip_updater_scenario",
    "build_multi_release_catalog_scenario",
    "build_multi_release_updater_scenario",
    "build_release_compat_catalog_scenario",
    "build_sample_plugin_zip",
    "build_sha256sums_text",
    "build_updater_scenario",
    "install_sample_plugin_dir",
    "write_mock_services_config",
]
