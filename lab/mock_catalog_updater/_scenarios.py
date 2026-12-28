"""Extended catalog and updater scenario builders for E2E edge-case suites."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import builders as _b

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def build_incompatible_catalog_entry(
    *,
    plugin_id: str = "e2e.incompatible.plugin",
    name: str = "E2E Incompatible Plugin",
    api_version: str = "99.0",
    repo: str = "nulz-org/e2e-incompatible-plugin",
) -> dict[str, Any]:
    """Build a catalog entry dict declaring an incompatible Plugin API version."""
    slug = plugin_id.replace(".", "-")
    return {
        "plugin_id": plugin_id,
        "name": name,
        "description": f"Synthetic plugin requiring incompatible API {api_version}.",
        "author": "nulz-e2e",
        "github_repo": repo,
        "asset_prefix": f"{slug}-",
        "asset_suffix": ".zip",
        "api_version": api_version,
        "capabilities": ["logparam_alias"],
        "homepage": f"https://github.com/{repo}",
        "tags": ["e2e", "incompatible"],
    }


def build_incompatible_catalog_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    plugin_id: str = "e2e.incompatible.plugin",
    api_version: str = "99.0",
    version: str = "1.0.0",
    release_tag: str = "v1.0.0",
    repo: str = "nulz-org/e2e-incompatible-plugin",
) -> dict[str, Any]:
    """Generate a mock catalog config containing an API-incompatible plugin entry."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    entry = build_incompatible_catalog_entry(
        plugin_id=plugin_id,
        api_version=api_version,
        repo=repo,
    )
    asset_name = f"{entry['asset_prefix']}{version}{entry['asset_suffix']}"
    zip_path = out_dir / asset_name
    _zip_out, real_sha = _b.build_sample_plugin_zip(
        zip_path,
        plugin_id=plugin_id,
        name=entry["name"],
        version=version,
        description=entry["description"],
        marker_value="incompat",
    )
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(_b.build_sha256sums_text([(asset_name, real_sha)]), encoding="utf-8")
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    asset_url = f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{release_tag}/SHA256SUMS.txt"
    releases_payload = [
        {
            "tag_name": release_tag,
            "name": f"{plugin_id} {release_tag}",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-15T12:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
            "body": f"Incompatible API {api_version} synthetic release.",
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
    releases_path = out_dir / "incompatible-catalog-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
    return {
        "entries": [entry],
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
        "listed_sha256": real_sha,
    }


def build_broken_plugin_zip(  # noqa: PLR0913
    dest_zip: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    name: str = "E2E Sample Catalog Plugin",
    version: str = "2.0.0",
    description: str = "Intentionally broken v2 plugin for transactional rollback E2E.",
    fail_in: Literal["register_core", "register_ui"] = "register_core",
    error_message: str = "intentional broken v2",
) -> tuple[Path, str]:
    """Create a statically valid plugin ``.zip`` whose load hook raises at runtime."""
    target = Path(dest_zip)
    target.parent.mkdir(parents=True, exist_ok=True)
    pkg_name = _b._sanitize_identifier(plugin_id, fallback="e2e_sample_catalog")  # noqa: SLF001
    manifest_toml = (
        "[plugin]\n"
        f"id = {json.dumps(plugin_id)}\n"
        f"name = {json.dumps(name)}\n"
        f"version = {json.dumps(version)}\n"
        'api_version = "1.0"\n'
        f"entrypoint = {json.dumps(f'{pkg_name}:BrokenCatalogPlugin')}\n"
        'capabilities = ["logparam_alias"]\n'
        "default_enabled = true\n"
        f"description = {json.dumps(description)}\n"
    )
    core_body = (
        f"        raise RuntimeError({json.dumps(error_message)})\n"
        if fail_in == "register_core"
        else '        ctx.register_logparam_aliases({"e2e_broken_v2": "rpm"})\n'
    )
    ui_method = (
        "\n    def register_ui(self, ctx: Any) -> None:\n"
        "        del ctx\n"
        f"        raise RuntimeError({json.dumps(error_message)})\n"
        if fail_in == "register_ui"
        else ""
    )
    plugin_source = (
        '"""Statically valid plugin that fails during activation for rollback tests."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from nulz_studio_sdk import PluginManifest\n\n\n"
        "class BrokenCatalogPlugin:\n"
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
        f"{core_body}"
        f"{ui_method}"
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        _b._write_zip_text(archive, "plugin.toml", manifest_toml)  # noqa: SLF001
        _b._write_zip_text(archive, f"{pkg_name}/__init__.py", plugin_source)  # noqa: SLF001
    return target, _b._sha256_file(target)  # noqa: SLF001


def build_invalid_plugin_zip(
    dest_zip: Path,
    *,
    kind: Literal["missing_manifest", "bad_toml"] = "missing_manifest",
) -> tuple[Path, str]:
    """Create a corrupt plugin ``.zip`` (missing ``plugin.toml`` or invalid TOML syntax)."""
    target = Path(dest_zip)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if kind == "missing_manifest":
            _b._write_zip_text(archive, "invalid_plugin/__init__.py", "# missing plugin.toml\n")  # noqa: SLF001
        elif kind == "bad_toml":
            _b._write_zip_text(archive, "plugin.toml", "[plugin\nid = 'unterminated\n")  # noqa: SLF001
            _b._write_zip_text(archive, "invalid_plugin/__init__.py", "# broken manifest\n")  # noqa: SLF001
        else:
            raise ValueError(f"unsupported invalid plugin zip kind: {kind!r}")
    return target, _b._sha256_file(target)  # noqa: SLF001


def build_long_release_notes_markdown(*, lines: int = 90, version: str = "2.0.0") -> str:
    """Generate multi-page Markdown release notes for scroll-preservation UI tests."""
    count = max(80, int(lines))
    parts = [f"# nulz studio v{version} Release Notes", ""]
    section = 0
    for idx in range(1, count + 1):
        if (idx - 1) % 15 == 0:
            section += 1
            parts.append(f"## Section {section}: Subsystem Improvements")
        parts.append(
            f"- Item {idx:03d}: Deterministic synthetic changelog entry for scroll testing "
            f"(component {section}, detail rev {idx})."
        )
    return "\n".join(parts) + "\n"


def build_long_notes_updater_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    current_version: str = "1.0.0",
    latest_version: str = "2.0.0",
    release_tag: str = "v2.0.0",
    note_lines: int = 90,
    repo: str = "nulz-org/studio",
    platform_os: str = "macos",
    platform_arch: str = "arm64",
    asset_suffix: str = "-macos-arm64.dmg",
    etag: str | None = None,
    delay_ms: int = 0,
) -> dict[str, Any]:
    """Generate an updater scenario whose release body contains 80+ lines of Markdown."""
    out_dir = Path(scenario_dir)
    scenario = _b.build_updater_scenario(
        out_dir,
        current_version=current_version,
        latest_version=latest_version,
        release_tag=release_tag,
        repo=repo,
        platform_os=platform_os,
        platform_arch=platform_arch,
        asset_suffix=asset_suffix,
    )
    releases_path = out_dir / "updater-releases.json"
    releases_payload = json.loads(releases_path.read_text(encoding="utf-8"))
    long_body = build_long_release_notes_markdown(lines=note_lines, version=latest_version)
    releases_payload[0]["body"] = long_body
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
    for url, route in scenario["routes"].items():
        if "/releases?" in url and isinstance(route, dict):
            if etag is not None and etag:
                route["etag"] = etag
            if delay_ms > 0:
                route["delay_ms"] = int(delay_ms)
    scenario["release_notes"] = long_body
    return scenario


def build_multi_release_updater_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    current_version: str = "1.0.0",
    stable_version: str = "1.5.0",
    prerelease_version: str = "2.0.0-rc.1",
    repo: str = "nulz-org/studio",
    platform_os: str = "macos",
    platform_arch: str = "arm64",
    asset_suffix: str = "-macos-arm64.dmg",
    is_packaged: bool = False,
    popen_log_path: Path | None = None,
    etag: str | None = None,
    delay_ms: int = 0,
    stream_delay_ms: int = 0,
    stream_chunk_bytes: int = 0,
) -> dict[str, Any]:
    """Generate an updater scenario publishing both a stable and a newer prerelease."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    content_type = (
        "application/octet-stream" if asset_suffix.endswith((".dmg", ".exe")) else "application/zip"
    )
    routes: dict[str, dict[str, Any]] = {}
    releases_payload: list[dict[str, Any]] = []
    artifacts: dict[str, dict[str, str]] = {}

    specs = (
        (prerelease_version, f"v{prerelease_version}", True, "2026-02-01T12:00:00Z"),
        (stable_version, f"v{stable_version}", False, "2026-01-20T12:00:00Z"),
    )
    for ver, tag, is_pre, published_at in specs:
        asset_name = f"nulz-v{ver}{asset_suffix}"
        asset_path = out_dir / asset_name
        asset_path.write_bytes(f"NULZ-E2E-MOCK-UPDATE-ARTIFACT:{ver}:{asset_name}\n".encode())
        sha = _b._sha256_file(asset_path)  # noqa: SLF001
        sums_path = out_dir / f"SHA256SUMS-{tag}.txt"
        sums_path.write_text(_b.build_sha256sums_text([(asset_name, sha)]), encoding="utf-8")
        asset_url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"
        sums_url = f"https://github.com/{repo}/releases/download/{tag}/SHA256SUMS.txt"
        asset_route: dict[str, Any] = {
            "file_path": str(asset_path),
            "content_type": content_type,
            "status": 200,
        }
        if delay_ms > 0:
            asset_route["delay_ms"] = int(delay_ms)
        if stream_delay_ms > 0:
            asset_route["stream_delay_ms"] = int(stream_delay_ms)
        if stream_chunk_bytes > 0:
            asset_route["stream_chunk_bytes"] = int(stream_chunk_bytes)
        routes[asset_url] = asset_route
        routes[sums_url] = {
            "file_path": str(sums_path),
            "content_type": "text/plain; charset=utf-8",
            "status": 200,
        }
        releases_payload.append(
            {
                "tag_name": tag,
                "name": f"nulz studio {tag}",
                "draft": False,
                "prerelease": is_pre,
                "published_at": published_at,
                "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                "body": f"## Changes\n- Synthetic E2E release {tag} (prerelease={is_pre}).\n",
                "assets": [
                    {
                        "name": asset_name,
                        "browser_download_url": asset_url,
                        "size": asset_path.stat().st_size,
                        "content_type": content_type,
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
        )
        artifacts[tag] = {
            "asset_path": str(asset_path),
            "checksums_path": str(sums_path),
            "sha256": sha,
        }

    releases_path = out_dir / "updater-multi-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
    api_route: dict[str, Any] = {
        "file_path": str(releases_path),
        "content_type": "application/json",
        "status": 200,
    }
    if etag is not None and etag:
        api_route["etag"] = etag
    if delay_ms > 0:
        api_route["delay_ms"] = int(delay_ms)
    routes[f"https://api.github.com/repos/{repo}/releases?per_page=50"] = dict(api_route)
    routes[f"https://api.github.com/repos/{repo}/releases?per_page=30"] = dict(api_route)

    supported, label = _b._platform_metadata(platform_os, platform_arch)  # noqa: SLF001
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
        "routes": routes,
        "stable_version": stable_version,
        "prerelease_version": prerelease_version,
        "artifacts": artifacts,
    }


def build_multi_release_catalog_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    plugin_id: str = "e2e.sample.catalog",
    stable_version: str = "1.0.0",
    prerelease_version: str = "2.0.0-rc.1",
    repo: str = "nulz-org/e2e-sample-plugin",
    etag: str | None = None,
    delay_ms: int = 0,
    stream_delay_ms: int = 0,
    stream_chunk_bytes: int = 0,
) -> dict[str, Any]:
    """Generate a mock plugin catalog config with both a stable and a newer prerelease."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = plugin_id.replace(".", "-")
    asset_prefix = f"{slug}-"
    asset_suffix = ".zip"
    routes: dict[str, dict[str, Any]] = {}
    releases_payload: list[dict[str, Any]] = []
    artifacts: dict[str, dict[str, str]] = {}

    specs = (
        (prerelease_version, f"v{prerelease_version}", True, "2026-02-01T12:00:00Z", "rc1"),
        (stable_version, f"v{stable_version}", False, "2026-01-15T12:00:00Z", "stable"),
    )
    for ver, tag, is_pre, published_at, marker in specs:
        asset_name = f"{asset_prefix}{ver}{asset_suffix}"
        zip_path = out_dir / asset_name
        _zip_out, sha = _b.build_sample_plugin_zip(
            zip_path,
            plugin_id=plugin_id,
            version=ver,
            marker_value=marker,
        )
        sums_path = out_dir / f"SHA256SUMS-{tag}.txt"
        sums_path.write_text(_b.build_sha256sums_text([(asset_name, sha)]), encoding="utf-8")
        asset_url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"
        sums_url = f"https://github.com/{repo}/releases/download/{tag}/SHA256SUMS.txt"
        asset_route: dict[str, Any] = {
            "file_path": str(zip_path),
            "content_type": "application/zip",
            "status": 200,
        }
        if delay_ms > 0:
            asset_route["delay_ms"] = int(delay_ms)
        if stream_delay_ms > 0:
            asset_route["stream_delay_ms"] = int(stream_delay_ms)
        if stream_chunk_bytes > 0:
            asset_route["stream_chunk_bytes"] = int(stream_chunk_bytes)
        routes[asset_url] = asset_route
        routes[sums_url] = {
            "file_path": str(sums_path),
            "content_type": "text/plain; charset=utf-8",
            "status": 200,
        }
        releases_payload.append(
            {
                "tag_name": tag,
                "name": f"{plugin_id} {tag}",
                "draft": False,
                "prerelease": is_pre,
                "published_at": published_at,
                "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                "body": f"Synthetic E2E catalog release {tag} (prerelease={is_pre}).",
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
        )
        artifacts[tag] = {
            "asset_path": str(zip_path),
            "checksums_path": str(sums_path),
            "sha256": sha,
        }

    releases_path = out_dir / "catalog-multi-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
    api_route: dict[str, Any] = {
        "file_path": str(releases_path),
        "content_type": "application/json",
        "status": 200,
    }
    if etag is not None and etag:
        api_route["etag"] = etag
    if delay_ms > 0:
        api_route["delay_ms"] = int(delay_ms)
    routes[f"https://api.github.com/repos/{repo}/releases?per_page=30"] = api_route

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
        "routes": routes,
        "stable_version": stable_version,
        "prerelease_version": prerelease_version,
        "artifacts": artifacts,
    }


def build_release_compat_catalog_scenario(  # noqa: PLR0913
    scenario_dir: Path,
    *,
    plugin_id: str = "e2e.compat.catalog",
    name: str = "E2E Multi-API Catalog Plugin",
    entry_api_version: str = "1.99",
    release_api_versions: Sequence[Mapping[str, str]] = (),
    releases: Sequence[Mapping[str, Any]] = (),
    repo: str = "nulz-org/e2e-compat-plugin",
    page_size: int | None = None,
) -> dict[str, Any]:
    """Generate a mock plugin catalog scenario with per-release ``release_api_versions`` rules."""
    out_dir = Path(scenario_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = plugin_id.replace(".", "-")
    asset_prefix = f"{slug}-"
    asset_suffix = ".zip"
    routes: dict[str, dict[str, Any]] = {}
    releases_payload: list[dict[str, Any]] = []
    artifacts: dict[str, dict[str, str]] = {}

    for idx, spec in enumerate(releases):
        ver = str(spec["version"])
        tag = str(spec.get("release_tag") or f"v{ver}")
        rel_api = str(spec.get("api_version") or "1.0")
        is_pre = bool(spec.get("prerelease", "-" in ver))
        published_at = str(spec.get("published_at") or f"2026-0{(idx % 8) + 1:d}-15T12:00:00Z")
        marker = str(spec.get("marker_value") or f"v{ver}")
        asset_name = f"{asset_prefix}{ver}{asset_suffix}"
        zip_path = out_dir / asset_name
        _zip_out, sha = _b.build_sample_plugin_zip(
            zip_path,
            plugin_id=plugin_id,
            name=name,
            version=ver,
            api_version=rel_api,
            marker_value=marker,
        )
        sums_path = out_dir / f"SHA256SUMS-{tag}.txt"
        sums_path.write_text(_b.build_sha256sums_text([(asset_name, sha)]), encoding="utf-8")
        asset_url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"
        sums_url = f"https://github.com/{repo}/releases/download/{tag}/SHA256SUMS.txt"
        routes[asset_url] = {
            "file_path": str(zip_path),
            "content_type": "application/zip",
            "status": 200,
        }
        routes[sums_url] = {
            "file_path": str(sums_path),
            "content_type": "text/plain; charset=utf-8",
            "status": 200,
        }
        releases_payload.append(
            {
                "tag_name": tag,
                "name": f"{plugin_id} {tag}",
                "draft": False,
                "prerelease": is_pre,
                "published_at": published_at,
                "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                "body": f"Synthetic multi-API release {tag} (API {rel_api}).",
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
        )
        artifacts[tag] = {
            "asset_path": str(zip_path),
            "checksums_path": str(sums_path),
            "sha256": sha,
            "api_version": rel_api,
        }

    base_api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    if page_size is not None and page_size > 0 and len(releases_payload) > page_size:
        pages = [
            releases_payload[idx : idx + page_size]
            for idx in range(0, len(releases_payload), page_size)
        ]
        for page_num, page_items in enumerate(pages, start=1):
            page_path = out_dir / f"catalog-release-compat-page-{page_num}.json"
            page_path.write_text(json.dumps(page_items, indent=2) + "\n", encoding="utf-8")
            page_url = base_api_url if page_num == 1 else f"{base_api_url}&page={page_num}"
            route: dict[str, Any] = {
                "file_path": str(page_path),
                "content_type": "application/json",
                "status": 200,
            }
            if page_num < len(pages):
                next_url = f"{base_api_url}&page={page_num + 1}"
                route["headers"] = {"Link": f'<{next_url}>; rel="next"'}
            routes[page_url] = route
    else:
        releases_path = out_dir / "catalog-release-compat.json"
        releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")
        routes[base_api_url] = {
            "file_path": str(releases_path),
            "content_type": "application/json",
            "status": 200,
        }
    entry: dict[str, Any] = {
        "plugin_id": plugin_id,
        "name": name,
        "description": "Synthetic per-release API compatibility catalog plugin.",
        "author": "nulz-e2e",
        "github_repo": repo,
        "asset_prefix": asset_prefix,
        "asset_suffix": asset_suffix,
        "api_version": entry_api_version,
        "capabilities": ["logparam_alias"],
        "homepage": f"https://github.com/{repo}",
        "tags": ["e2e", "release-compat"],
    }
    if release_api_versions:
        entry["release_api_versions"] = [
            {
                "min_version": str(rule["min_version"]),
                "api_version": str(rule["api_version"]),
            }
            for rule in release_api_versions
        ]
    return {
        "entries": [entry],
        "routes": routes,
        "artifacts": artifacts,
    }
