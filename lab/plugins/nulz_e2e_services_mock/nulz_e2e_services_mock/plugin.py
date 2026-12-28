"""Toolkit-free Plugin API v1.0 mock injector for PluginCatalogService and UpdateService."""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from nulz.brand import PLUGIN_CATALOG_ASSET_NAME
from nulz.plugins import catalog as _catalog_mod
from nulz.plugins.api import PLUGIN_API_VERSION as HOST_PLUGIN_API_VERSION
from nulz.plugins.catalog import (
    CatalogEntry,
    load_cached_catalog,
    refresh_catalog_from_github_releases,
    refresh_remote_catalog_cache,
)
from nulz.plugins.catalog_net import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
)
from nulz.updater import (
    PlatformTarget,
    UpdateClient,
    validate_https_url,
)
from nulz_studio_sdk import PluginManifest

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping

    from nulz._github_releases import ReleaseETagCache

PLUGIN_ID = "nulz.e2e.services_mock"
PLUGIN_NAME = "nulz E2E Services Mock"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.0"
CONFIG_ENV_VAR = "NULZ_E2E_MOCK_SERVICES_CONFIG"
_RELEASE_API_VERSION_RULE_CLS: Any = getattr(_catalog_mod, "ReleaseApiVersionRule", None)


def _supports_kwarg(fn: Any, kwarg: str) -> bool:  # noqa: ANN401
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if kwarg in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _host_api_kwargs(fn: Any, explicit_host_api: str | None) -> dict[str, Any]:  # noqa: ANN401
    if _supports_kwarg(fn, "host_api_version"):
        return {"host_api_version": explicit_host_api or HOST_PLUGIN_API_VERSION}
    if explicit_host_api is not None:
        fn_name = getattr(fn, "__name__", repr(fn))
        raise RuntimeError(
            f"Mock catalog config sets host_api_version={explicit_host_api!r}, "
            f"which is unsupported by host function {fn_name} (requires Plugin API >= 1.3)"
        )
    return {}


def _load_config(config_path: Path) -> dict[str, Any]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"mock services config must be a JSON object: {config_path}")
    return raw


def _is_github_releases_api_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    if host not in ALLOWED_API_HOSTS:
        return False
    parts = [p for p in parsed.path.split("/") if p]
    return len(parts) == 4 and parts[0] == "repos" and parts[3] == "releases"


def _lookup_route(routes: Mapping[str, Any], url: str) -> Mapping[str, Any] | None:
    exact = routes.get(url)
    if isinstance(exact, dict):
        return exact
    if not _is_github_releases_api_url(url):
        return None
    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if not query_pairs or any(key != "per_page" for key, _val in query_pairs):
        return None
    base_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    base_route = routes.get(base_url)
    if isinstance(base_route, dict):
        return base_route
    prefix = f"{base_url}?per_page="
    for key, val in routes.items():
        if key.startswith(prefix) and isinstance(val, dict):
            return val
    return None


def _sleep_ms(delay_ms: int) -> None:
    if delay_ms <= 0:
        return
    deadline = time.monotonic() + (delay_ms / 1000.0)
    while (remaining := deadline - time.monotonic()) > 0.0:
        time.sleep(min(0.025, remaining))


def _request_header(req: urllib.request.Request | None, name: str) -> str:
    if req is None:
        return ""
    target = name.lower()
    for key, val in req.header_items():
        if key.lower() == target:
            return str(val).strip()
    return ""


def _route_etag(route: Mapping[str, Any], headers: Message) -> str:
    explicit = route.get("etag")
    if isinstance(explicit, str) and explicit.strip():
        return str(explicit).strip()
    for key, val in headers.items():
        if key.lower() == "etag" and str(val).strip():
            return str(val).strip()
    return ""


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    norm_etag = etag.removeprefix("W/").strip()
    for token in if_none_match.split(","):
        cleaned = token.strip()
        if cleaned in {"*", etag} or cleaned.removeprefix("W/").strip() == norm_etag:
            return True
    return False


def _build_headers(route: Mapping[str, Any], body_len: int) -> Message:
    headers = Message()
    content_type = str(route.get("content_type") or "application/octet-stream")
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(body_len)
    explicit_etag = route.get("etag")
    if isinstance(explicit_etag, str) and explicit_etag.strip():
        headers["ETag"] = explicit_etag.strip()
    extra = route.get("headers")
    if isinstance(extra, dict):
        for key, value in extra.items():
            headers[str(key)] = str(value)
    return headers


def _read_route_body(route: Mapping[str, Any]) -> bytes:
    raw_file = route.get("file_path")
    if isinstance(raw_file, str) and raw_file.strip():
        return Path(raw_file).read_bytes()
    body = route.get("body", "")
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body).encode("utf-8")


class _MockHttpResponse:
    """Minimal ``http.client``-compatible response returned by mock catalog/updater openers."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        url: str,
        body_bytes: bytes,
        status: int,
        headers: Message,
        stream_delay_ms: int = 0,
        stream_chunk_bytes: int = 0,
    ) -> None:
        self._url = url
        self._buffer = io.BytesIO(body_bytes)
        self.status = status
        self.code = status
        self.headers = headers
        self._stream_delay_ms = max(0, int(stream_delay_ms))
        self._stream_chunk_bytes = max(0, int(stream_chunk_bytes))

    def read(self, amt: int | None = -1) -> bytes:
        req_amt = -1 if amt is None else int(amt)
        if self._stream_chunk_bytes > 0:
            req_amt = (
                self._stream_chunk_bytes if req_amt < 0 else min(req_amt, self._stream_chunk_bytes)
            )
        chunk = self._buffer.read(req_amt)
        if chunk and self._stream_delay_ms > 0:
            _sleep_ms(self._stream_delay_ms)
        return chunk

    def geturl(self) -> str:
        return self._url

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self._buffer.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.close()


def _open_mock_route(
    url: str,
    routes: Mapping[str, Any],
    *,
    validator: Callable[[str], str],
    req: urllib.request.Request | None = None,
) -> _MockHttpResponse:
    validated = validator(url)
    route = _lookup_route(routes, validated)
    if route is None:
        hdrs = Message()
        hdrs["Content-Type"] = "application/json"
        err_body = b'{"message":"Mock route not found"}'
        hdrs["Content-Length"] = str(len(err_body))
        raise urllib.error.HTTPError(
            validated,
            404,
            "Not Found",
            hdrs,
            io.BytesIO(err_body),
        )
    delay_ms = max(0, int(route.get("delay_ms") or 0))
    _sleep_ms(delay_ms)
    err_reason = route.get("error")
    if isinstance(err_reason, str) and err_reason.strip():
        reason_clean = err_reason.strip()
        if reason_clean.lower() == "timeout":
            raise TimeoutError("Mock HTTP request timed out")
        raise urllib.error.URLError(reason_clean)
    status = int(route.get("status", 200))
    if status == 304:
        headers = _build_headers(route, 0)
        return _MockHttpResponse(url=validated, body_bytes=b"", status=304, headers=headers)
    body_bytes = _read_route_body(route)
    headers = _build_headers(route, len(body_bytes))
    if status == 200:
        inm = _request_header(req, "If-None-Match")
        if _etag_matches(inm, _route_etag(route, headers)):
            return _MockHttpResponse(url=validated, body_bytes=b"", status=304, headers=headers)
    if status >= 400:
        reason = str(route.get("reason") or f"HTTP {status}")
        raise urllib.error.HTTPError(
            validated,
            status,
            reason,
            headers,
            io.BytesIO(body_bytes),
        )
    return _MockHttpResponse(
        url=validated,
        body_bytes=body_bytes,
        status=status,
        headers=headers,
        stream_delay_ms=int(route.get("stream_delay_ms") or 0),
        stream_chunk_bytes=int(route.get("stream_chunk_bytes") or 0),
    )


class _DummyProcess:
    """Lightweight placeholder returned by the mock updater ``popen_fn``."""

    pid = 99999
    returncode: int | None = None

    def poll(self) -> None:
        return None


def _json_safe_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _json_safe_value(v) for k, v in value.items()}
    return str(value)


def _catalog_entry_from_dict(raw: Mapping[str, Any]) -> CatalogEntry:
    raw_rules = raw.get("release_api_versions")
    rule_dicts = (
        [item for item in raw_rules if isinstance(item, dict)]
        if isinstance(raw_rules, list)
        else []
    )
    rule_cls = _RELEASE_API_VERSION_RULE_CLS
    supports_rules = callable(rule_cls) and _supports_kwarg(CatalogEntry, "release_api_versions")
    if rule_dicts and not supports_rules:
        raise RuntimeError(
            "Mock catalog entry defines release_api_versions, "
            "which requires host Studio Plugin API >= 1.3"
        )
    entry_kwargs: dict[str, Any] = {
        "plugin_id": str(raw.get("plugin_id") or ""),
        "name": str(raw.get("name") or ""),
        "description": str(raw.get("description") or ""),
        "author": str(raw.get("author") or ""),
        "github_repo": str(raw.get("github_repo") or ""),
        "asset_prefix": str(raw.get("asset_prefix") or ""),
        "asset_suffix": str(raw.get("asset_suffix") or ".zip"),
        "api_version": str(raw.get("api_version") or PLUGIN_API_VERSION),
        "capabilities": tuple(str(c) for c in (raw.get("capabilities") or ())),
        "homepage": str(raw.get("homepage") or ""),
        "tags": tuple(str(t) for t in (raw.get("tags") or ())),
    }
    if supports_rules:
        entry_kwargs["release_api_versions"] = tuple(
            rule_cls(
                min_version=str(item.get("min_version") or ""),
                api_version=str(item.get("api_version") or ""),
            )
            for item in rule_dicts
        )
    return CatalogEntry(**entry_kwargs)


class _FileBackedCatalogService:
    """Dynamic ``PluginCatalogService`` reloading entries and routes on every call."""

    def __init__(self, config_path: Path) -> None:
        self._config_path = config_path

    def load_entries(self, *, include_prereleases: bool = False) -> tuple[CatalogEntry, ...]:
        del include_prereleases
        cfg = _load_config(self._config_path)
        catalog_cfg = cfg.get("catalog")
        if not isinstance(catalog_cfg, dict):
            return ()
        raw_entries = catalog_cfg.get("entries")
        if not isinstance(raw_entries, list):
            return ()
        return tuple(
            _catalog_entry_from_dict(item) for item in raw_entries if isinstance(item, dict)
        )

    def refresh_remote_entries(
        self,
        *,
        include_prereleases: bool = False,
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> tuple[CatalogEntry, ...]:
        cfg = _load_config(self._config_path)
        catalog_cfg = cfg.get("catalog")
        if not isinstance(catalog_cfg, dict):
            return ()
        raw_cache = catalog_cfg.get("cache_path")
        cache_path = Path(raw_cache) if isinstance(raw_cache, str) and raw_cache.strip() else None
        raw_app_ver = catalog_cfg.get("current_app_version")
        app_ver = (
            raw_app_ver.strip() if isinstance(raw_app_ver, str) and raw_app_ver.strip() else None
        )
        raw_host_api = catalog_cfg.get("host_api_version")
        explicit_host_api = (
            raw_host_api.strip() if isinstance(raw_host_api, str) and raw_host_api.strip() else None
        )
        remote_url = str(catalog_cfg.get("remote_catalog_url") or "").strip()
        if remote_url:
            return refresh_remote_catalog_cache(
                remote_url,
                cache_path=cache_path,
                urlopen_fn=self.urlopen_fn,
                cancel_event=cancel_event,
                etag_cache=etag_cache,
                current_app_version=app_ver,
                **_host_api_kwargs(refresh_remote_catalog_cache, explicit_host_api),
            )
        github_repo = str(catalog_cfg.get("github_repo") or "").strip()
        if github_repo:
            asset_name = str(catalog_cfg.get("asset_name") or PLUGIN_CATALOG_ASSET_NAME).strip()
            return refresh_catalog_from_github_releases(
                github_repo,
                asset_name=asset_name,
                include_prereleases=include_prereleases,
                cache_path=cache_path,
                urlopen_fn=self.urlopen_fn,
                cancel_event=cancel_event,
                etag_cache=etag_cache,
                current_app_version=app_ver,
                **_host_api_kwargs(refresh_catalog_from_github_releases, explicit_host_api),
            )
        if cache_path is not None:
            return load_cached_catalog(
                cache_path,
                current_app_version=app_ver,
                include_prereleases=include_prereleases,
                **_host_api_kwargs(load_cached_catalog, explicit_host_api),
            )
        return self.load_entries(include_prereleases=include_prereleases)

    @property
    def urlopen_fn(self) -> Callable[..., _MockHttpResponse]:
        config_path = self._config_path

        def _urlopen(req: urllib.request.Request, timeout: float = 10.0) -> _MockHttpResponse:
            del timeout
            cfg = _load_config(config_path)
            catalog_cfg = cfg.get("catalog")
            routes = catalog_cfg.get("routes") if isinstance(catalog_cfg, dict) else {}
            route_map = routes if isinstance(routes, dict) else {}
            url = req.full_url
            allowed = (
                ALLOWED_API_HOSTS if _is_github_releases_api_url(url) else ALLOWED_DOWNLOAD_HOSTS
            )
            return _open_mock_route(
                url,
                route_map,
                validator=lambda u: validate_https_url(
                    u,
                    host_allowed=lambda host: host.rstrip(".").lower() in allowed,
                    label="URL",
                ),
                req=req,
            )

        return _urlopen


class _MockUpdateOpener:
    """UpdateClient opener preserving production ``validate_https_url`` and ``host_allowed``."""

    def __init__(self, config_path: Path, host_allowed: Callable[[str], bool]) -> None:
        self._config_path = config_path
        self._host_allowed = host_allowed

    def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _MockHttpResponse:
        del timeout
        cfg = _load_config(self._config_path)
        updater_cfg = cfg.get("updater")
        routes = updater_cfg.get("routes") if isinstance(updater_cfg, dict) else {}
        route_map = routes if isinstance(routes, dict) else {}
        return _open_mock_route(
            req.full_url,
            route_map,
            validator=lambda u: validate_https_url(
                u,
                host_allowed=self._host_allowed,
                label="request URL",
            ),
            req=req,
        )


def _platform_target_from_config(raw: object) -> PlatformTarget | None:
    if not isinstance(raw, dict):
        return None
    os_name = str(raw.get("os_name") or "").strip()
    arch = str(raw.get("arch") or "").strip()
    if not os_name or not arch:
        return None
    supported = bool(raw.get("supported", False))
    label = str(raw.get("label") or f"{os_name} ({arch})")
    return PlatformTarget(os_name=os_name, arch=arch, supported=supported, label=label)


class _FileBackedUpdateService:
    """Dynamic ``UpdateService`` creating real ``UpdateClient`` instances backed by local files."""

    def __init__(self, config_path: Path) -> None:
        self._config_path = config_path

    def create_client(self) -> UpdateClient:
        cfg = _load_config(self._config_path)
        raw_updater = cfg.get("updater")
        updater_cfg: Mapping[str, Any] = raw_updater if isinstance(raw_updater, dict) else {}
        repo = updater_cfg.get("repo")
        current_version = str(updater_cfg.get("current_version") or "0.0.0")
        platform_target = _platform_target_from_config(updater_cfg.get("platform_target"))
        is_packaged_raw = updater_cfg.get("is_packaged")
        is_packaged = bool(is_packaged_raw) if isinstance(is_packaged_raw, bool) else None
        config_path = self._config_path
        return UpdateClient(
            repo=str(repo) if isinstance(repo, str) and repo.strip() else None,
            current_version=current_version,
            platform_target=platform_target,
            is_packaged=is_packaged,
            opener_factory=lambda host_allowed: _MockUpdateOpener(config_path, host_allowed),
        )

    @property
    def popen_fn(self) -> Callable[..., _DummyProcess]:
        config_path = self._config_path

        def _popen(cmd: Any, **kwargs: Any) -> _DummyProcess:  # noqa: ANN401
            cfg = _load_config(config_path)
            raw_updater = cfg.get("updater")
            raw_log = raw_updater.get("popen_log_path") if isinstance(raw_updater, dict) else ""
            if isinstance(raw_log, str) and raw_log.strip():
                log_path = Path(raw_log)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                record = {
                    "cmd": [str(part) for part in cmd],
                    "kwargs": _json_safe_value(kwargs),
                }
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            return _DummyProcess()

        return _popen


def _wrap_undo(fn: Callable[..., object]) -> Callable[[], None]:
    def _undo() -> None:
        fn()

    return _undo


def _register_cleanup_hooks(
    ctx: Any,  # noqa: ANN401
    cleanup: Callable[[], None],
) -> None:
    reg_shutdown = getattr(ctx, "register_shutdown_listener", None)
    if callable(reg_shutdown):
        reg_shutdown(cleanup)
    add_cleanup = getattr(ctx, "add_cleanup", None)
    if callable(add_cleanup):
        add_cleanup(cleanup)


def _build_override_kwargs(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    cfg = _load_config(config_path)
    override_kwargs: dict[str, Any] = {}
    if isinstance(cfg.get("catalog"), dict):
        override_kwargs["plugin_catalog"] = _FileBackedCatalogService(config_path)
    if isinstance(cfg.get("updater"), dict):
        override_kwargs["updates"] = _FileBackedUpdateService(config_path)
    return override_kwargs


class E2EServicesMockPlugin:
    """External opt-in plugin overriding catalog and update services from a JSON config file."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Toolkit-free mock PluginCatalogService and UpdateService injector for E2E testing."
        ),
        default_enabled=False,
    )

    def __init__(self) -> None:
        self._cleanup: Callable[[], None] | None = None

    def register_core(self, ctx: object) -> None:
        """No-op core hook keeping plugin loading strictly toolkit-free."""
        del ctx

    def register_ui(self, ctx: Any) -> None:  # noqa: ANN401
        """Override catalog and update services when ``NULZ_E2E_MOCK_SERVICES_CONFIG`` is set."""
        if self._cleanup is not None:
            self._cleanup()
        raw_cfg = os.environ.get(CONFIG_ENV_VAR, "").strip()
        if not raw_cfg:
            return

        override_kwargs = _build_override_kwargs(Path(raw_cfg))
        if not override_kwargs:
            return

        override_fn = getattr(ctx, "override_services", None)
        raw_undo = override_fn(**override_kwargs) if callable(override_fn) else None
        undo_fn: Callable[[], None] | None = _wrap_undo(raw_undo) if callable(raw_undo) else None
        cleaned = False
        window = getattr(ctx, "window", None)

        def _cleanup() -> None:
            nonlocal cleaned
            if cleaned:
                return
            cleaned = True
            if self._cleanup is _cleanup:
                self._cleanup = None
            unreg_shutdown = getattr(window, "unregister_shutdown_listener", None)
            if callable(unreg_shutdown):
                with contextlib.suppress(RuntimeError):
                    unreg_shutdown(_cleanup)
            if undo_fn is not None:
                with contextlib.suppress(RuntimeError):
                    undo_fn()

        self._cleanup = _cleanup
        _register_cleanup_hooks(ctx, _cleanup)


def create_plugin() -> E2EServicesMockPlugin:
    """PluginHost entrypoint factory."""
    return E2EServicesMockPlugin()
