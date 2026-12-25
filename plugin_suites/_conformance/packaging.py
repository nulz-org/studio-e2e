"""Deterministic plugin package builders, resolvers, and catalog scenario adapters."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from lab.mock_catalog_updater.builders import build_sha256sums_text

if TYPE_CHECKING:
    from plugin_suites._conformance.manifest import PluginManifestEntry

SourceKind = Literal["zip", "dir", "checkout", "synthetic"]

_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_CHUNK_BYTES = 64 * 1024
_MAX_MANIFEST_BYTES = 256 * 1024
_SECTION_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_VERSION_ASSIGN_RE = re.compile(r'^(\s*version\s*=\s*)"[^"]*"(.*)$')
_SKIP_DIR_NAMES = frozenset({"__pycache__"})
_SKIP_FILE_NAMES = frozenset({".DS_Store"})


@dataclass(frozen=True)
class ResolvedPluginPackage:
    """Resolved plugin archive paired with its SHA-256 checksum and origin metadata."""

    plugin_id: str
    version: str
    zip_path: Path
    sha256: str
    checksums_path: Path
    source_kind: SourceKind
    repo_dir: Path | None = None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _corrupted_digest(real_sha256: str) -> str:
    alt = "0" * 64
    return "1" * 64 if real_sha256.lower() == alt else alt


def _sanitize_identifier(raw: str, *, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw.strip().lower()).strip("_")
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        return f"p_{cleaned}"
    return cleaned


def _write_sha256sums(out_dir: Path, zip_path: Path, sha256: str) -> Path:
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(build_sha256sums_text([(zip_path.name, sha256)]), encoding="utf-8")
    return sums_path


def _write_zip_bytes(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, data)


def _rewrite_plugin_toml_version(toml_text: str, new_version: str) -> str:
    """Rewrite ``version = "..."`` strictly inside the ``[plugin]`` TOML table."""
    lines = toml_text.splitlines(keepends=True)
    in_plugin_table = False
    replaced = False
    out: list[str] = []
    for line in lines:
        header_match = _SECTION_HEADER_RE.match(line)
        if header_match is not None:
            in_plugin_table = header_match.group(1).strip() == "plugin"
            out.append(line)
            continue
        if in_plugin_table and not replaced:
            ver_match = _VERSION_ASSIGN_RE.match(line)
            if ver_match is not None:
                newline = "\n" if line.endswith("\n") else ""
                if line.endswith("\r\n"):
                    newline = "\r\n"
                suffix = ver_match.group(2).rstrip("\r\n")
                out.append(f"{ver_match.group(1)}{json.dumps(new_version)}{suffix}{newline}")
                replaced = True
                continue
        out.append(line)
    if not replaced:
        raise ValueError("plugin.toml is missing [plugin].version assignment")
    return "".join(out)


def _normalize_rel_member(name: str, *, label: str) -> str:
    if "\x00" in name:
        raise ValueError(f"Unsafe {label} containing NUL byte: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise ValueError(f"Unsafe absolute {label}: {name!r}")
    parts = [part for part in norm.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Unsafe traversal in {label}: {name!r}")
    return "/".join(parts)


def read_plugin_zip_manifest(zip_path: Path) -> dict[str, Any]:
    """Read and parse top-level ``plugin.toml`` from a plugin ``.zip`` archive."""
    target = Path(zip_path)
    if not target.is_file():
        raise FileNotFoundError(f"Plugin archive not found: {target}")
    with zipfile.ZipFile(target, "r") as archive:
        if "plugin.toml/" in archive.namelist():
            raise ValueError("plugin.toml in zip archive must be a file, not a directory")
        if "plugin.toml" not in archive.namelist():
            raise ValueError(f"Plugin archive {target.name!r} is missing root plugin.toml")
        info = archive.getinfo("plugin.toml")
        if info.is_dir() or stat.S_ISDIR(info.external_attr >> 16):
            raise ValueError("plugin.toml in zip archive must be a file, not a directory")
        if info.file_size > _MAX_MANIFEST_BYTES:
            raise ValueError("plugin.toml exceeds maximum manifest size")
        chunks: list[bytes] = []
        total = 0
        with archive.open(info, "r") as fh:
            while True:
                chunk = fh.read(min(16384, _MAX_MANIFEST_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_MANIFEST_BYTES:
                    raise ValueError("plugin.toml exceeds maximum manifest size")
                chunks.append(chunk)
    parsed = tomllib.loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid plugin.toml structure in {target.name!r}")
    return parsed


def _extract_plugin_identity(raw_manifest: dict[str, Any], *, label: str) -> tuple[str, str]:
    table = raw_manifest.get("plugin")
    if not isinstance(table, dict):
        raise ValueError(f"{label}: plugin.toml must contain a [plugin] table")
    plugin_id = str(table.get("id") or "").strip().lower()
    version = str(table.get("version") or "").strip()
    if not plugin_id:
        raise ValueError(f"{label}: plugin.toml is missing [plugin].id")
    if not version:
        raise ValueError(f"{label}: plugin.toml is missing [plugin].version")
    return plugin_id, version


def is_prerelease_version(version: str) -> bool:
    """Return ``True`` when a SemVer string contains a prerelease identifier."""
    return "-" in version.strip().split("+", 1)[0]


def read_plugin_override_id(
    *,
    plugin_zip: Path | None = None,
    plugin_path: Path | None = None,
) -> str | None:
    """Read ``[plugin].id`` from an explicit zip or unpacked directory override."""
    if plugin_zip is not None:
        src = Path(plugin_zip).resolve()
        raw_manifest = read_plugin_zip_manifest(src)
        plugin_id, _ = _extract_plugin_identity(raw_manifest, label=src.name)
        return plugin_id
    if plugin_path is not None:
        src, raw_toml = _read_plugin_dir_manifest(plugin_path)
        plugin_id, _ = _extract_plugin_identity(raw_toml, label=src.name)
        return plugin_id
    return None


def _read_plugin_dir_manifest(plugin_dir: Path) -> tuple[Path, dict[str, Any]]:
    src_raw = Path(plugin_dir)
    if src_raw.is_symlink():
        raise ValueError(f"Unsafe symlink plugin directory: {src_raw}")
    if not src_raw.is_dir():
        raise FileNotFoundError(f"Plugin directory not found: {src_raw}")
    src = src_raw.resolve()

    toml_path = src / "plugin.toml"
    if toml_path.is_symlink() or not toml_path.is_file():
        raise ValueError(f"Plugin directory {src.name!r} is missing plugin.toml")
    raw_toml = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    if not isinstance(raw_toml, dict):
        raise ValueError(f"Invalid plugin.toml structure in {src.name!r}")
    return src, raw_toml


def package_plugin_dir_to_zip(
    plugin_dir: Path,
    out_dir: Path,
    *,
    asset_prefix: str = "",
    version_override: str | None = None,
) -> ResolvedPluginPackage:
    """Deterministically package an unpacked plugin directory into a ``.zip`` + SHA256SUMS.txt."""
    src, raw_toml = _read_plugin_dir_manifest(plugin_dir)
    plugin_id, base_version = _extract_plugin_identity(raw_toml, label=src.name)
    version = version_override.strip().lstrip("v") if version_override is not None else base_version
    if not version:
        raise ValueError(f"Plugin version cannot be empty for {plugin_id!r}")

    collected: list[tuple[str, bytes]] = []
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            entry = base / dname
            if entry.is_symlink():
                raise ValueError(
                    f"Unsafe symlink directory in plugin package: {entry.relative_to(src)}"
                )
            if dname in _SKIP_DIR_NAMES:
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            entry = base / fname
            if entry.is_symlink():
                raise ValueError(f"Unsafe symlink file in plugin package: {entry.relative_to(src)}")
            if fname in _SKIP_FILE_NAMES or fname.endswith(".pyc"):
                continue
            rel = entry.relative_to(src).as_posix()
            payload = entry.read_bytes()
            if rel == "plugin.toml" and version_override is not None:
                payload = _rewrite_plugin_toml_version(payload.decode("utf-8"), version).encode(
                    "utf-8"
                )
            collected.append((rel, payload))

    collected.sort(key=lambda item: item[0])
    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = target_dir / f"{asset_prefix}v{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, payload in collected:
            _write_zip_bytes(archive, arcname, payload)

    sha = _sha256_file(zip_path)
    sums_path = _write_sha256sums(target_dir, zip_path, sha)
    return ResolvedPluginPackage(
        plugin_id=plugin_id,
        version=version,
        zip_path=zip_path,
        sha256=sha,
        checksums_path=sums_path,
        source_kind="dir",
    )


def build_synthetic_conformance_plugin(
    out_dir: Path,
    *,
    plugin_id: str = "e2e.conformance.ref",
    version: str = "1.0.0",
    extra_marker: str = "v1",
) -> ResolvedPluginPackage:
    """Build a valid multi-capability reference plugin implementing Plugin API v1.0."""
    norm_id = plugin_id.strip().lower()
    pkg_name = _sanitize_identifier(norm_id, fallback="e2e_conformance_ref")
    marker_ident = _sanitize_identifier(extra_marker, fallback="v1")
    alias_key = f"e2e_conf_{marker_ident}"
    rule_id = f"{norm_id}.rule"
    provider_id = f"{norm_id}.events"
    name = "E2E Conformance Reference Plugin"
    description = "Synthetic multi-capability Plugin API v1.0 conformance package."

    manifest_toml = (
        f"[plugin]\nid = {json.dumps(norm_id)}\nname = {json.dumps(name)}\n"
        f'version = {json.dumps(version)}\napi_version = "1.0"\n'
        f"entrypoint = {json.dumps(f'{pkg_name}:ConformanceReferencePlugin')}\n"
        'capabilities = ["logparam_alias", "event_rule"]\n'
        "default_enabled = true\nrequires_restart_on_toggle = false\n"
        f"description = {json.dumps(description)}\n"
    )
    plugin_source = (
        '"""Synthetic multi-capability Plugin API v1.0 conformance reference plugin."""\n\n'
        "from __future__ import annotations\nfrom typing import Any\n"
        "from nulz.plugins.api import EventRule, EventRuleProvider, PluginManifest\n\n\n"
        "class _NoopEventRule(EventRule):\n"
        f'    rule_id = {json.dumps(rule_id)}\n    event_kinds = ("Alert",)\n'
        "    def reset(self) -> None: return None\n"
        "    def observe(self, time_s: float, model: Any) -> tuple[Any, ...]: return ()\n\n\n"
        "class _NoopEventRuleProvider(EventRuleProvider):\n"
        f"    provider_id = {json.dumps(provider_id)}\n"
        '    display_name = "E2E Conformance Events"\n    event_kinds = ("Alert",)\n'
        "    def create_rules(self) -> tuple[EventRule, ...]: return (_NoopEventRule(),)\n\n\n"
        "class ConformanceReferencePlugin:\n"
        f"    manifest = PluginManifest(plugin_id={json.dumps(norm_id)}, name={json.dumps(name)}, "
        f'version={json.dumps(version)}, api_version="1.0", description={json.dumps(description)}, '
        'capabilities=("logparam_alias", "event_rule"), default_enabled=True, '
        "requires_restart_on_toggle=False)\n\n"
        "    def register_core(self, ctx: Any) -> None:\n"
        f'        ctx.register_logparam_aliases({{{json.dumps(alias_key)}: "rpm"}})\n'
        "        ctx.register_event_rule(_NoopEventRuleProvider())\n\n"
        "    def register_ui(self, ctx: Any) -> None: del ctx\n"
    )

    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    slug = norm_id.replace(".", "-")
    zip_path = target_dir / f"{slug}-v{version}.zip"
    entries = sorted(
        [
            ("plugin.toml", manifest_toml.encode("utf-8")),
            (f"{pkg_name}/__init__.py", plugin_source.encode("utf-8")),
            ("CONFORMANCE_MARKER.txt", f"{extra_marker}\n".encode()),
        ],
        key=lambda item: item[0],
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, payload in entries:
            _write_zip_bytes(archive, arcname, payload)

    sha = _sha256_file(zip_path)
    sums_path = _write_sha256sums(target_dir, zip_path, sha)
    return ResolvedPluginPackage(
        plugin_id=norm_id,
        version=version,
        zip_path=zip_path,
        sha256=sha,
        checksums_path=sums_path,
        source_kind="synthetic",
    )


def _derive_updated_zip_name(
    base_name: str,
    base_version: str,
    new_version: str | None,
) -> str:
    if new_version is None:
        return base_name
    clean_new = new_version.strip().lstrip("v")
    if base_version and base_version in base_name:
        return base_name.replace(base_version, clean_new, 1)
    stem = base_name[:-4] if base_name.lower().endswith(".zip") else base_name
    return f"{stem}-v{clean_new}.zip"


def build_rolling_update_zip(
    base_zip: Path,
    out_dir: Path,
    *,
    marker_name: str = "CONFORMANCE_ROLLING_BUILD.txt",
    marker_text: str = "rolling-2",
    new_version: str | None = None,
) -> ResolvedPluginPackage:
    """Create a second valid ``.zip`` with a distinct SHA-256 for update lifecycle testing."""
    src = Path(base_zip).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Base plugin archive not found: {src}")
    base_sha = _sha256_file(src)
    base_manifest = read_plugin_zip_manifest(src)
    plugin_id, base_version = _extract_plugin_identity(base_manifest, label=src.name)
    norm_marker = _normalize_rel_member(marker_name, label="marker_name")
    target_version = new_version.strip().lstrip("v") if new_version is not None else base_version
    if not target_version:
        raise ValueError("new_version cannot be empty")

    members: dict[str, bytes] = {}
    dir_names: set[str] = set()
    with zipfile.ZipFile(src, "r") as archive:
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"Unsafe symlink entry in base archive: {info.filename!r}")
            raw_norm = info.filename.replace("\\", "/")
            if not raw_norm.strip("/"):
                continue
            canonical = _normalize_rel_member(info.filename, label="zip member")
            if info.is_dir() or stat.S_ISDIR(mode):
                dir_names.add(canonical)
                continue
            payload = archive.read(info)
            if canonical == "plugin.toml" and new_version is not None:
                payload = _rewrite_plugin_toml_version(
                    payload.decode("utf-8"), target_version
                ).encode("utf-8")
            members[canonical] = payload

    if norm_marker in dir_names:
        raise ValueError(f"marker_name {norm_marker!r} conflicts with existing directory in zip")
    members[norm_marker] = marker_text.encode("utf-8")

    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_name = _derive_updated_zip_name(src.name, base_version, new_version)
    dest_zip = target_dir / dest_name

    fd, tmp_name = tempfile.mkstemp(prefix=".rolling_", suffix=".zip", dir=target_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as out_archive:
            for arcname in sorted(members):
                _write_zip_bytes(out_archive, arcname, members[arcname])
        tmp_path.replace(dest_zip)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    new_sha = _sha256_file(dest_zip)
    if new_sha == base_sha:
        raise ValueError(
            f"Rolling update archive {dest_zip.name!r} has identical SHA-256 to base archive"
        )
    sums_path = _write_sha256sums(target_dir, dest_zip, new_sha)
    return ResolvedPluginPackage(
        plugin_id=plugin_id,
        version=target_version,
        zip_path=dest_zip,
        sha256=new_sha,
        checksums_path=sums_path,
        source_kind="zip",
    )


def _resolve_from_zip(
    entry: PluginManifestEntry,
    out_dir: Path,
    plugin_zip: Path,
) -> ResolvedPluginPackage:
    src = Path(plugin_zip).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Plugin zip not found: {src}")
    raw_manifest = read_plugin_zip_manifest(src)
    plugin_id, version = _extract_plugin_identity(raw_manifest, label=src.name)
    if plugin_id != entry.plugin_id:
        raise ValueError(
            f"Plugin zip {src.name!r} declares id {plugin_id!r}, expected {entry.plugin_id!r}"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    dest_zip = out_dir / src.name
    if src != dest_zip.resolve():
        shutil.copy2(src, dest_zip)
    sha = _sha256_file(dest_zip)
    sums_path = _write_sha256sums(out_dir, dest_zip, sha)
    return ResolvedPluginPackage(
        plugin_id=plugin_id,
        version=version,
        zip_path=dest_zip,
        sha256=sha,
        checksums_path=sums_path,
        source_kind="zip",
    )


def _resolve_from_checkout(
    entry: PluginManifestEntry,
    out_dir: Path,
    checkout_dir: Path,
    *,
    python_exe: Path | None,
) -> ResolvedPluginPackage | None:
    repo_dir = Path(checkout_dir).resolve()
    if not repo_dir.is_dir() or not entry.build_module:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if entry.build_pythonpath:
        extra_py = str((repo_dir / entry.build_pythonpath).resolve())
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{extra_py}{os.pathsep}{existing}" if existing else extra_py
    py_exec = str(python_exe) if python_exe is not None else sys.executable
    proc = subprocess.run(
        [py_exec, "-m", entry.build_module, "--output", str(out_dir)],
        cwd=str(repo_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to build plugin {entry.plugin_id!r} via {entry.build_module} "
            f"(rc={proc.returncode}).\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    candidates = sorted(
        p
        for p in out_dir.iterdir()
        if p.is_file()
        and p.name.startswith(entry.asset_prefix)
        and p.name.endswith(entry.asset_suffix)
    )
    if not candidates:
        raise FileNotFoundError(
            f"Build module {entry.build_module!r} produced no archive matching "
            f"{entry.asset_prefix}*{entry.asset_suffix} in {out_dir}"
        )
    zip_path = candidates[-1]
    raw_manifest = read_plugin_zip_manifest(zip_path)
    plugin_id, version = _extract_plugin_identity(raw_manifest, label=zip_path.name)
    if plugin_id != entry.plugin_id:
        raise ValueError(
            f"Built archive {zip_path.name!r} declares id {plugin_id!r}, "
            f"expected {entry.plugin_id!r}"
        )
    sha = _sha256_file(zip_path)
    sums_path = out_dir / "SHA256SUMS.txt"
    if not sums_path.is_file():
        sums_path = _write_sha256sums(out_dir, zip_path, sha)
    return ResolvedPluginPackage(
        plugin_id=plugin_id,
        version=version,
        zip_path=zip_path,
        sha256=sha,
        checksums_path=sums_path,
        source_kind="checkout",
        repo_dir=repo_dir,
    )


def resolve_plugin_package(
    entry: PluginManifestEntry,
    out_dir: Path,
    *,
    plugin_zip: Path | None = None,
    plugin_path: Path | None = None,
    checkout_dir: Path | None = None,
    python_exe: Path | None = None,
) -> ResolvedPluginPackage | None:
    """Resolve a plugin package from zip, unpacked dir, or local repo checkout."""
    target_dir = Path(out_dir).resolve()
    if plugin_zip is not None:
        return _resolve_from_zip(entry, target_dir, plugin_zip)
    if plugin_path is not None:
        pkg = package_plugin_dir_to_zip(
            plugin_path,
            target_dir,
            asset_prefix=entry.asset_prefix,
        )
        if pkg.plugin_id != entry.plugin_id:
            raise ValueError(
                f"Plugin directory {plugin_path} declares id {pkg.plugin_id!r}, "
                f"expected {entry.plugin_id!r}"
            )
        return pkg
    if checkout_dir is not None:
        return _resolve_from_checkout(entry, target_dir, checkout_dir, python_exe=python_exe)
    return None


def build_catalog_scenario_from_package(
    entry: PluginManifestEntry,
    pkg: ResolvedPluginPackage,
    out_dir: Path,
    *,
    release_tag: str,
    corrupt_sha256: bool = False,
) -> dict[str, Any]:
    """Create a mock catalog scenario dictionary compatible with ``write_mock_services_config``."""
    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    src_zip = pkg.zip_path.resolve()
    asset_name = src_zip.name
    if not (asset_name.startswith(entry.asset_prefix) and asset_name.endswith(entry.asset_suffix)):
        asset_name = f"{entry.asset_prefix}v{pkg.version}{entry.asset_suffix}"
    zip_path = target_dir / asset_name
    if src_zip != zip_path.resolve():
        shutil.copy2(src_zip, zip_path)

    real_sha = _sha256_file(zip_path)
    listed_sha = _corrupted_digest(real_sha) if corrupt_sha256 else real_sha
    sums_path = _write_sha256sums(target_dir, zip_path, listed_sha)

    repo = entry.github_repo
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    asset_url = f"https://github.com/{repo}/releases/download/{release_tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{release_tag}/SHA256SUMS.txt"
    releases_payload = [
        {
            "tag_name": release_tag,
            "name": f"{entry.plugin_id} {release_tag}",
            "draft": False,
            "prerelease": is_prerelease_version(pkg.version),
            "published_at": "2026-01-15T12:00:00Z",
            "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
            "body": f"Conformance release {release_tag} for {entry.plugin_id}.",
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
    releases_path = target_dir / "catalog-releases.json"
    releases_path.write_text(json.dumps(releases_payload, indent=2) + "\n", encoding="utf-8")

    return {
        "entries": [
            {
                "plugin_id": entry.plugin_id,
                "name": entry.name,
                "description": f"Conformance entry for {entry.plugin_id}.",
                "author": repo.split("/", 1)[0],
                "github_repo": repo,
                "asset_prefix": entry.asset_prefix,
                "asset_suffix": entry.asset_suffix,
                "api_version": entry.api_version,
                "capabilities": list(entry.expected_capabilities),
                "homepage": f"https://github.com/{repo}",
                "tags": ["conformance", "e2e"],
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


__all__ = [
    "ResolvedPluginPackage",
    "SourceKind",
    "build_catalog_scenario_from_package",
    "build_rolling_update_zip",
    "build_synthetic_conformance_plugin",
    "is_prerelease_version",
    "package_plugin_dir_to_zip",
    "read_plugin_override_id",
    "read_plugin_zip_manifest",
    "resolve_plugin_package",
]
