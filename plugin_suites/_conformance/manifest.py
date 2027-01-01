"""Declarative loader and strict validator for ``plugin_suites/manifest.toml``."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parent.parent / "manifest.toml"
SUPPORTED_SCHEMA_VERSION = 1

_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_API_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_ALLOWED_TOP_KEYS = frozenset({"schema_version", "plugins"})
_OPTIONAL_LIST_FIELDS = (
    "expected_protocols",
    "expected_can_decoders",
    "expected_demo_sources",
    "expected_checksums",
    "expected_flashers",
    "expected_live_tuning",
    "expected_presets",
    "expected_dyno_presets",
    "expected_event_rules",
    "expected_diagnostic_targets",
    "expected_rom_image_resolvers",
    "expected_rom_overlay_providers",
    "expected_rom_builders",
    "expected_mcp_extensions",
    "expected_mcp_extra_servers",
)
_ALLOWED_PLUGIN_KEYS = frozenset(
    {
        "plugin_id",
        "name",
        "github_repo",
        "asset_prefix",
        "asset_suffix",
        "api_version",
        "default_enabled",
        "requires_restart_on_toggle",
        "suite_path",
        "local_checkout_dirname",
        "build_module",
        "build_pythonpath",
        "expected_capabilities",
        *_OPTIONAL_LIST_FIELDS,
    }
)


@dataclass(frozen=True)
class PluginManifestEntry:
    """Validated metadata and expected runtime registrations for one external plugin."""

    plugin_id: str
    name: str
    github_repo: str
    asset_prefix: str
    asset_suffix: str
    api_version: str
    default_enabled: bool
    requires_restart_on_toggle: bool
    suite_path: str
    local_checkout_dirname: str
    build_module: str
    build_pythonpath: str
    expected_capabilities: tuple[str, ...]
    expected_protocols: tuple[str, ...] = ()
    expected_can_decoders: tuple[str, ...] = ()
    expected_demo_sources: tuple[str, ...] = ()
    expected_checksums: tuple[str, ...] = ()
    expected_flashers: tuple[str, ...] = ()
    expected_live_tuning: tuple[str, ...] = ()
    expected_presets: tuple[str, ...] = ()
    expected_dyno_presets: tuple[str, ...] = ()
    expected_event_rules: tuple[str, ...] = ()
    expected_diagnostic_targets: tuple[str, ...] = ()
    expected_rom_image_resolvers: tuple[str, ...] = ()
    expected_rom_overlay_providers: tuple[str, ...] = ()
    expected_rom_builders: tuple[str, ...] = ()
    expected_mcp_extensions: tuple[str, ...] = ()
    expected_mcp_extra_servers: tuple[str, ...] = ()


@dataclass(frozen=True)
class PluginSuiteManifest:
    """Parsed and validated collection of plugin suite declarations."""

    schema_version: int
    plugins: dict[str, PluginManifestEntry]

    def get(self, plugin_id: str) -> PluginManifestEntry:
        """Return the manifest entry for ``plugin_id`` (case-insensitive)."""
        norm_id = plugin_id.strip().lower()
        if norm_id not in self.plugins:
            raise KeyError(f"Plugin {plugin_id!r} not found in manifest")
        return self.plugins[norm_id]


def _require_non_empty_str(table: dict[str, object], key: str, *, ctx: str) -> str:
    raw = table.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{ctx}: {key!r} must be a non-empty string")
    return raw.strip()


def _require_str(table: dict[str, object], key: str, *, ctx: str, default: str = "") -> str:
    if key not in table:
        return default
    raw = table[key]
    if not isinstance(raw, str):
        raise ValueError(f"{ctx}: {key!r} must be a string")
    return raw.strip()


def _require_bool(table: dict[str, object], key: str, *, ctx: str) -> bool:
    raw = table.get(key)
    if not isinstance(raw, bool):
        raise ValueError(f"{ctx}: {key!r} must be a boolean")
    return raw


def _require_str_tuple(
    table: dict[str, object],
    key: str,
    *,
    ctx: str,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if key not in table:
        if allow_empty:
            return ()
        raise ValueError(f"{ctx}: missing required list {key!r}")
    raw = table[key]
    if not isinstance(raw, list):
        raise ValueError(f"{ctx}: {key!r} must be a list of strings")
    items: list[str] = []
    seen: set[str] = set()
    for idx, elem in enumerate(raw):
        if not isinstance(elem, str) or not elem.strip():
            raise ValueError(f"{ctx}: {key}[{idx}] must be a non-empty string")
        cleaned = elem.strip()
        if cleaned in seen:
            raise ValueError(f"{ctx}: duplicate value {cleaned!r} in {key!r}")
        seen.add(cleaned)
        items.append(cleaned)
    if not allow_empty and not items:
        raise ValueError(f"{ctx}: {key!r} must contain at least one item")
    return tuple(items)


def _validate_plugin_id(raw_id: str, *, ctx: str) -> str:
    norm_id = raw_id.strip().lower()
    if not _PLUGIN_ID_RE.fullmatch(norm_id):
        raise ValueError(
            f"{ctx}: invalid plugin_id {raw_id!r}; expected lowercase [a-z0-9][a-z0-9._-]{{0,63}}"
        )
    return norm_id


def _validate_github_repo(repo: str, *, ctx: str) -> str:
    if not _GITHUB_REPO_RE.fullmatch(repo):
        raise ValueError(f"{ctx}: invalid github_repo {repo!r}; expected 'owner/repo'")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"{ctx}: invalid github_repo segment in {repo!r}")
    return repo


def _validate_asset_affix(value: str, *, key: str, ctx: str, allow_empty: bool) -> str:
    if not allow_empty and not value:
        raise ValueError(f"{ctx}: {key!r} must be a non-empty string")
    if "/" in value or "\\" in value or "\x00" in value:
        raise ValueError(f"{ctx}: {key!r} cannot contain path separators or NUL bytes")
    return value


def _parse_entry(table_key: str, raw_entry: object) -> PluginManifestEntry:
    ctx = f"plugins.{table_key!r}"
    if not isinstance(raw_entry, dict):
        raise ValueError(f"{ctx}: expected a TOML table")
    unknown = sorted(set(raw_entry) - _ALLOWED_PLUGIN_KEYS)
    if unknown:
        raise ValueError(f"{ctx}: unknown key(s): {', '.join(unknown)}")

    plugin_id = _validate_plugin_id(
        _require_non_empty_str(raw_entry, "plugin_id", ctx=ctx),
        ctx=ctx,
    )
    norm_key = _validate_plugin_id(table_key, ctx=ctx)
    if norm_key != plugin_id:
        raise ValueError(f"{ctx}: table key {table_key!r} does not match plugin_id {plugin_id!r}")

    name = _require_non_empty_str(raw_entry, "name", ctx=ctx)
    github_repo = _validate_github_repo(
        _require_non_empty_str(raw_entry, "github_repo", ctx=ctx),
        ctx=ctx,
    )
    asset_prefix = _validate_asset_affix(
        _require_str(raw_entry, "asset_prefix", ctx=ctx),
        key="asset_prefix",
        ctx=ctx,
        allow_empty=True,
    )
    asset_suffix = _validate_asset_affix(
        _require_non_empty_str(raw_entry, "asset_suffix", ctx=ctx),
        key="asset_suffix",
        ctx=ctx,
        allow_empty=False,
    )
    api_version = _require_non_empty_str(raw_entry, "api_version", ctx=ctx)
    if not _API_VERSION_RE.fullmatch(api_version):
        raise ValueError(f"{ctx}: invalid api_version {api_version!r}; expected 'major.minor'")

    default_enabled = _require_bool(raw_entry, "default_enabled", ctx=ctx)
    requires_restart_on_toggle = _require_bool(raw_entry, "requires_restart_on_toggle", ctx=ctx)
    suite_path = _require_non_empty_str(raw_entry, "suite_path", ctx=ctx)
    local_checkout_dirname = _require_str(raw_entry, "local_checkout_dirname", ctx=ctx)
    build_module = _require_str(raw_entry, "build_module", ctx=ctx)
    build_pythonpath = _require_str(raw_entry, "build_pythonpath", ctx=ctx)
    expected_capabilities = _require_str_tuple(
        raw_entry,
        "expected_capabilities",
        ctx=ctx,
        allow_empty=False,
    )

    opt_lists = {
        field_name: _require_str_tuple(raw_entry, field_name, ctx=ctx, allow_empty=True)
        for field_name in _OPTIONAL_LIST_FIELDS
    }

    return PluginManifestEntry(
        plugin_id=plugin_id,
        name=name,
        github_repo=github_repo,
        asset_prefix=asset_prefix,
        asset_suffix=asset_suffix,
        api_version=api_version,
        default_enabled=default_enabled,
        requires_restart_on_toggle=requires_restart_on_toggle,
        suite_path=suite_path,
        local_checkout_dirname=local_checkout_dirname,
        build_module=build_module,
        build_pythonpath=build_pythonpath,
        expected_capabilities=expected_capabilities,
        **opt_lists,
    )


def load_plugin_manifest(path: Path | None = None) -> PluginSuiteManifest:
    """Load and strictly validate the declarative plugin suite manifest TOML."""
    target = DEFAULT_MANIFEST_PATH if path is None else Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Plugin manifest not found: {target}")
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{target}: manifest root must be a TOML table")
    unknown_top = sorted(set(raw) - _ALLOWED_TOP_KEYS)
    if unknown_top:
        raise ValueError(f"{target}: unknown top-level key(s): {', '.join(unknown_top)}")

    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(
            f"{target}: unsupported schema_version {schema_version!r} "
            f"(expected {SUPPORTED_SCHEMA_VERSION})"
        )

    raw_plugins = raw.get("plugins")
    if not isinstance(raw_plugins, dict) or not raw_plugins:
        raise ValueError(f"{target}: 'plugins' must be a non-empty table")

    plugins: dict[str, PluginManifestEntry] = {}
    for table_key, raw_entry in raw_plugins.items():
        if not isinstance(table_key, str):
            raise ValueError(f"{target}: plugin table key must be a string, got {table_key!r}")
        entry = _parse_entry(table_key, raw_entry)
        if entry.plugin_id in plugins:
            raise ValueError(f"{target}: duplicate plugin_id {entry.plugin_id!r}")
        plugins[entry.plugin_id] = entry

    return PluginSuiteManifest(schema_version=SUPPORTED_SCHEMA_VERSION, plugins=plugins)


__all__ = [
    "DEFAULT_MANIFEST_PATH",
    "SUPPORTED_SCHEMA_VERSION",
    "PluginManifestEntry",
    "PluginSuiteManifest",
    "load_plugin_manifest",
]
