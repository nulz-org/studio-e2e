"""Pytest fixtures for deep end-to-end tests of the ``nulz.vq`` plugin."""

from __future__ import annotations

import stat
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from harness.app_launcher import REPO_ROOT
from plugin_suites._conformance.manifest import load_plugin_manifest
from plugin_suites._conformance.packaging import (
    ResolvedPluginPackage,
    resolve_plugin_package,
)
from plugin_suites.vq.virtual_hitachi_server import VirtualHitachiServer

if TYPE_CHECKING:
    from collections.abc import Iterator

_VQ_PLUGIN_ID = "nulz.vq"


def _resolve_optional_path(raw: object) -> Path | None:
    if raw is None or not str(raw).strip():
        return None
    return Path(str(raw)).expanduser().resolve()


def _resolve_vq_checkout(request: pytest.FixtureRequest) -> Path | None:
    explicit = _resolve_optional_path(request.config.getoption("--vq-dir"))
    if explicit is not None:
        return explicit
    candidate = REPO_ROOT.parent / "vq"
    return candidate.resolve() if candidate.is_dir() else None


def _extract_plugin_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"Refusing to extract symlink entry: {info.filename!r}")
            raw_name = info.filename.replace("\\", "/")
            if "\x00" in raw_name or raw_name.startswith("/"):
                raise ValueError(f"Refusing to extract unsafe entry: {info.filename!r}")
            parts = [part for part in raw_name.split("/") if part and part != "."]
            if not parts:
                continue
            if any(part == ".." for part in parts):
                raise ValueError(f"Refusing to extract traversal entry: {info.filename!r}")
            target = (dest_root / "/".join(parts)).resolve()
            if dest_root not in target.parents:
                raise ValueError(f"Extracted path escapes target directory: {info.filename!r}")
            if info.is_dir() or stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src, target.open("wb") as dst:
                dst.write(src.read())


@pytest.fixture(scope="session")
def vq_plugin_package(
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> ResolvedPluginPackage:
    """Resolve and build (if needed) the ``nulz.vq`` plugin archive once per session."""
    entry = load_plugin_manifest().get(_VQ_PLUGIN_ID)
    plugin_zip = _resolve_optional_path(request.config.getoption("--plugin-zip"))
    plugin_path = _resolve_optional_path(request.config.getoption("--plugin-path"))
    vq_dir = _resolve_vq_checkout(request)
    out_dir = tmp_path_factory.mktemp("vq_plugin_pkg")
    pkg = resolve_plugin_package(
        entry,
        out_dir,
        plugin_zip=plugin_zip,
        plugin_path=plugin_path,
        checkout_dir=vq_dir,
    )
    if pkg is None:
        reason = (
            "nulz.vq plugin package not available (pass --vq-dir, --plugin-zip, or --plugin-path)"
        )
        pytest.skip(reason)  # ty: ignore[invalid-argument-type, too-many-positional-arguments]
    return pkg


@pytest.fixture(scope="session")
def vq_plugin_dir(
    tmp_path_factory: pytest.TempPathFactory,
    vq_plugin_package: ResolvedPluginPackage,
) -> Path:
    """Extract ``nulz.vq`` once per session into a directory suitable for ``extra_plugin_dirs``."""
    plugins_root = tmp_path_factory.mktemp("vq_plugins_root")
    _extract_plugin_zip(vq_plugin_package.zip_path, plugins_root / _VQ_PLUGIN_ID)
    return plugins_root


@pytest.fixture
def vq_ecu_server() -> Iterator[VirtualHitachiServer]:
    """Start an isolated out-of-thread ``VirtualHitachiServer`` broadcasting VQ CAN v3 frames."""
    server = VirtualHitachiServer(
        host="127.0.0.1",
        port=0,
        broadcast_hz=25.0,
        cal_id="JK08A",
    )
    server.start()
    try:
        yield server
    finally:
        server.stop()
