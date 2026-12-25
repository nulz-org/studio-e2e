"""Toolkit-free Plugin API v1.0 mock injector for PluginCatalogService and UpdateService."""

from __future__ import annotations

import contextlib
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from nulz.plugins.api import PluginManifest
from nulz.plugins.catalog import CatalogEntry
from nulz.plugins.catalog_net import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
)
from nulz.updater import (
    PlatformTarget,
    UpdateClient,
    validate_https_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

PLUGIN_ID = "nulz.e2e.services_mock"
PLUGIN_NAME = "nulz E2E Services Mock"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.0"
CONFIG_ENV_VAR = "NULZ_E2E_MOCK_SERVICES_CONFIG"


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


def _build_headers(route: Mapping[str, Any], body_len: int) -> Message:
    headers = Message()
    content_type = str(route.get("content_type") or "application/octet-stream")
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(body_len)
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

    def __init__(self, *, url: str, body_bytes: bytes, status: int, headers: Message) -> None:
        self._url = url
        self._buffer = io.BytesIO(body_bytes)
        self.status = status
        self.code = status
        self.headers = headers

    def read(self, amt: int | None = -1) -> bytes:
        return self._buffer.read(-1 if amt is None else amt)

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
    err_reason = route.get("error")
    if isinstance(err_reason, str) and err_reason.strip():
        raise urllib.error.URLError(err_reason.strip())
    status = int(route.get("status", 200))
    body_bytes = _read_route_body(route)
    headers = _build_headers(route, len(body_bytes))
    if status >= 400:
        reason = str(route.get("reason") or f"HTTP {status}")
        raise urllib.error.HTTPError(
            validated,
            status,
            reason,
            headers,
            io.BytesIO(body_bytes),
        )
    return _MockHttpResponse(url=validated, body_bytes=body_bytes, status=status, headers=headers)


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
    return CatalogEntry(
        plugin_id=str(raw.get("plugin_id") or ""),
        name=str(raw.get("name") or ""),
        description=str(raw.get("description") or ""),
        author=str(raw.get("author") or ""),
        github_repo=str(raw.get("github_repo") or ""),
        asset_prefix=str(raw.get("asset_prefix") or ""),
        asset_suffix=str(raw.get("asset_suffix") or ".zip"),
        api_version=str(raw.get("api_version") or PLUGIN_API_VERSION),
        capabilities=tuple(str(c) for c in (raw.get("capabilities") or ())),
        homepage=str(raw.get("homepage") or ""),
        tags=tuple(str(t) for t in (raw.get("tags") or ())),
    )


class _FileBackedCatalogService:
    """Dynamic ``PluginCatalogService`` reloading entries and routes on every call."""

    def __init__(self, config_path: Path) -> None:
        self._config_path = config_path

    def load_entries(self) -> tuple[CatalogEntry, ...]:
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
