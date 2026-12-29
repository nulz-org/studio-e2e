"""Reusable pytest CLI option helpers and fixtures for nulz studio E2E runs."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from harness.app_launcher import REPO_ROOT, LaunchConfig, StudioSession, launch_studio
from harness.perf_report import (
    JSON_REPORT_NAME,
    MARKDOWN_REPORT_NAME,
    PerfMode,
    PerfScenarioRecorder,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DEFAULT_STUDIO_DIR = REPO_ROOT.parent / "studio"
_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def resolve_studio_python(studio_dir: Path, explicit: str | Path | None) -> Path:
    """Resolve the Python interpreter used to launch nulz studio from source.

    Uses ``os.path.abspath`` rather than ``Path.resolve()`` so virtualenv Python
    symlinks keep their ``pyvenv.cfg`` prefix intact.
    """
    if explicit is not None and str(explicit).strip():
        return Path(os.path.abspath(Path(explicit).expanduser()))  # noqa: PTH100
    candidates = (
        studio_dir / "tmp" / "qt-test-env" / "bin" / "python",
        studio_dir / "tmp" / "qt-test-env" / "Scripts" / "python.exe",
        studio_dir / ".venv" / "bin" / "python",
        studio_dir / ".venv" / "Scripts" / "python.exe",
    )
    for candidate in candidates:
        if candidate.is_file():
            return Path(os.path.abspath(candidate))  # noqa: PTH100
    return Path(os.path.abspath(sys.executable))  # noqa: PTH100


def _sanitize_node_id(node_id: str) -> str:
    cleaned = _UNSAFE_PATH_CHARS.sub("_", node_id).strip("_.")
    return cleaned or "test"


def _node_failed(node: pytest.Item) -> bool:
    for attr in ("rep_setup", "rep_call"):
        rep = getattr(node, attr, None)
        if rep is not None and getattr(rep, "failed", False):
            return True
    return False


def register_pytest_options(parser: pytest.Parser) -> None:
    """Register CLI options for locating nulz studio and configuring E2E runs."""
    group = parser.getgroup("nulz-e2e", "nulz studio end-to-end test options")
    group.addoption(
        "--studio-dir",
        action="store",
        default=str(DEFAULT_STUDIO_DIR),
        help="Path to the nulz studio source checkout.",
    )
    group.addoption(
        "--studio-python",
        action="store",
        default=None,
        help="Python executable with nulz studio Qt dependencies installed.",
    )
    group.addoption(
        "--studio-bin",
        action="store",
        default=None,
        help="Optional packaged nulz studio binary (.app executable or .exe).",
    )
    group.addoption(
        "--qpa-platform",
        action="store",
        default=os.environ.get("NULZ_E2E_QPA_PLATFORM"),
        help="Optional QT_QPA_PLATFORM override (e.g. offscreen, xcb, cocoa).",
    )
    group.addoption(
        "--artifacts-dir",
        action="store",
        default=None,
        help="Directory where screenshots, widget trees, and logs are saved on test failure.",
    )
    group.addoption(
        "--visual-mode",
        action="store",
        default="auto",
        choices=("auto", "sanity", "compare", "update"),
        help=(
            "Visual regression mode: auto selects compare when "
            "NULZ_E2E_VISUAL_DOCKER=1, else sanity."
        ),
    )
    group.addoption(
        "--visual-goldens-dir",
        action="store",
        default=str(REPO_ROOT / "visual" / "goldens"),
        help="Directory holding golden visual baseline PNGs and manifest.json.",
    )
    group.addoption(
        "--visual-report-dir",
        action="store",
        default=None,
        help=(
            "Directory where visual regression HTML diff reports are written "
            "(defaults to <artifacts-dir>/visual-report or artifacts/visual-report)."
        ),
    )
    group.addoption(
        "--visual-always-report",
        action="store_true",
        default=False,
        help="Write HTML visual reports even when scenes pass or run in sanity mode.",
    )
    group.addoption(
        "--visual-append-report",
        action="store_true",
        default=False,
        help=(
            "Preserve existing entries in --visual-report-dir instead of resetting "
            "once at session start."
        ),
    )
    group.addoption(
        "--plugin-id",
        action="store",
        default=None,
        help="Optional plugin ID filter for plugin conformance suites.",
    )
    group.addoption(
        "--plugin-path",
        action="store",
        default=os.environ.get("NULZ_E2E_PLUGIN_PATH"),
        help="Unpacked plugin directory override.",
    )
    group.addoption(
        "--plugin-zip",
        action="store",
        default=os.environ.get("NULZ_E2E_PLUGIN_ZIP"),
        help="Packaged plugin .zip archive override.",
    )
    group.addoption(
        "--vq-dir",
        action="store",
        default=os.environ.get("NULZ_E2E_VQ_DIR"),
        help="Path to local nulz-org/vq checkout.",
    )
    group.addoption(
        "--perf-mode",
        action="store",
        default="enforce",
        choices=("observe", "enforce"),
        help=(
            "Performance suite mode: enforce gates deterministic invariants and freeze guardrails "
            "(keeping diagnostic metrics in observe and soft budgets as warnings); observe records "
            "all metrics without failing pytest."
        ),
    )
    group.addoption(
        "--perf-report-dir",
        action="store",
        default=None,
        help=(
            "Directory where perf-report.json and perf-report.md are written "
            "(defaults to <artifacts-dir>/perf or artifacts/perf)."
        ),
    )
    group.addoption(
        "--perf-append-report",
        action="store_true",
        default=False,
        help=(
            "Preserve existing scenario entries in --perf-report-dir instead of resetting "
            "once at session start."
        ),
    )


def _resolve_visual_report_dir(config: pytest.Config) -> Path:
    raw = config.getoption("--visual-report-dir")
    if raw is not None and str(raw).strip():
        return Path(raw).expanduser().resolve()
    raw_artifacts = config.getoption("--artifacts-dir")
    if raw_artifacts is not None and str(raw_artifacts).strip():
        return (Path(raw_artifacts).expanduser().resolve() / "visual-report").resolve()
    return (REPO_ROOT / "artifacts" / "visual-report").resolve()


def _reset_visual_report_dir(report_dir: Path) -> None:
    """Clear stale visual report outputs without touching unrelated files."""
    for filename in ("index.json", "index.html"):
        candidate = report_dir / filename
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink()
    for child in report_dir.iterdir():
        if child.is_dir() and not child.is_symlink() and (child / "report.html").is_file():
            shutil.rmtree(child)


def _resolve_perf_report_dir(config: pytest.Config) -> Path:
    raw = config.getoption("--perf-report-dir")
    if raw is not None and str(raw).strip():
        return Path(raw).expanduser().resolve()
    raw_artifacts = config.getoption("--artifacts-dir")
    if raw_artifacts is not None and str(raw_artifacts).strip():
        return (Path(raw_artifacts).expanduser().resolve() / "perf").resolve()
    return (REPO_ROOT / "artifacts" / "perf").resolve()


def _reset_perf_report_dir(report_dir: Path) -> None:
    """Clear stale perf report outputs without touching unrelated files."""
    for filename in (JSON_REPORT_NAME, MARKDOWN_REPORT_NAME):
        candidate = report_dir / filename
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink()


@pytest.fixture
def studio_dir(request: pytest.FixtureRequest) -> Path:
    return Path(request.config.getoption("--studio-dir")).expanduser().resolve()


@pytest.fixture
def studio_python(request: pytest.FixtureRequest, studio_dir: Path) -> Path:
    return resolve_studio_python(studio_dir, request.config.getoption("--studio-python"))


@pytest.fixture
def studio_bin(request: pytest.FixtureRequest) -> Path | None:
    raw = request.config.getoption("--studio-bin")
    if raw is None or not str(raw).strip():
        return None
    return Path(raw).expanduser().resolve()


@pytest.fixture
def qpa_platform(request: pytest.FixtureRequest) -> str | None:
    raw = request.config.getoption("--qpa-platform")
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


@pytest.fixture
def artifacts_dir(request: pytest.FixtureRequest) -> Path | None:
    raw = request.config.getoption("--artifacts-dir")
    if raw is None or not str(raw).strip():
        return None
    return Path(raw).expanduser().resolve()


@pytest.fixture
def visual_mode(request: pytest.FixtureRequest) -> str:
    raw = str(request.config.getoption("--visual-mode")).strip().lower()
    if raw == "auto":
        return "compare" if os.environ.get("NULZ_E2E_VISUAL_DOCKER") == "1" else "sanity"
    return raw


@pytest.fixture
def visual_goldens_dir(request: pytest.FixtureRequest) -> Path:
    return Path(request.config.getoption("--visual-goldens-dir")).expanduser().resolve()


@pytest.fixture(scope="session")
def visual_append_report(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--visual-append-report"))


@pytest.fixture(scope="session")
def visual_report_session_init(
    request: pytest.FixtureRequest,
    visual_append_report: bool,  # noqa: FBT001
) -> Path:
    report_dir = _resolve_visual_report_dir(request.config)
    if not visual_append_report and report_dir.is_dir():
        _reset_visual_report_dir(report_dir)
    return report_dir


@pytest.fixture
def visual_report_dir(
    request: pytest.FixtureRequest,
    visual_report_session_init: Path,
) -> Path:
    del visual_report_session_init
    return _resolve_visual_report_dir(request.config)


@pytest.fixture
def visual_always_report(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--visual-always-report"))


@pytest.fixture
def perf_mode(request: pytest.FixtureRequest) -> PerfMode:
    raw = str(request.config.getoption("--perf-mode")).strip().lower()
    return "enforce" if raw == "enforce" else "observe"


@pytest.fixture(scope="session")
def perf_append_report(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--perf-append-report"))


@pytest.fixture(scope="session")
def perf_report_session_init(
    request: pytest.FixtureRequest,
    perf_append_report: bool,  # noqa: FBT001
) -> Path:
    report_dir = _resolve_perf_report_dir(request.config)
    if not perf_append_report and report_dir.is_dir():
        _reset_perf_report_dir(report_dir)
    return report_dir


@pytest.fixture
def perf_report_dir(
    request: pytest.FixtureRequest,
    perf_report_session_init: Path,
) -> Path:
    del perf_report_session_init
    return _resolve_perf_report_dir(request.config)


@pytest.fixture
def perf_recorder(
    perf_mode: PerfMode,
    perf_report_dir: Path,
    qpa_platform: str | None,
) -> PerfScenarioRecorder:
    """Fixture recording performance scenario results into JSON/Markdown reports."""
    return PerfScenarioRecorder(
        mode=perf_mode,
        report_dir=perf_report_dir,
        qpa_platform=qpa_platform,
    )


@pytest.fixture
def plugin_id_filter(request: pytest.FixtureRequest) -> str | None:
    raw = request.config.getoption("--plugin-id")
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


@pytest.fixture
def plugin_path_override(request: pytest.FixtureRequest) -> Path | None:
    raw = request.config.getoption("--plugin-path")
    if raw is None or not str(raw).strip():
        return None
    return Path(raw).expanduser().resolve()


@pytest.fixture
def plugin_zip_override(request: pytest.FixtureRequest) -> Path | None:
    raw = request.config.getoption("--plugin-zip")
    if raw is None or not str(raw).strip():
        return None
    return Path(raw).expanduser().resolve()


@pytest.fixture
def vq_repo_dir(request: pytest.FixtureRequest) -> Path | None:
    raw = request.config.getoption("--vq-dir")
    if raw is not None and str(raw).strip():
        return Path(raw).expanduser().resolve()
    candidate = REPO_ROOT.parent / "vq"
    return candidate.resolve() if candidate.is_dir() else None


@pytest.fixture
def studio_launcher(  # noqa: PLR0913, PLR0917
    request: pytest.FixtureRequest,
    tmp_path: Path,
    studio_dir: Path,
    studio_python: Path,
    studio_bin: Path | None,
    qpa_platform: str | None,
    artifacts_dir: Path | None,
) -> Iterator[Callable[..., StudioSession]]:
    """Factory fixture launching isolated StudioSession instances with automatic cleanup."""
    sessions: list[StudioSession] = []

    def _launch(**overrides: Any) -> StudioSession:  # noqa: ANN401
        index = len(sessions)
        params: dict[str, Any] = {
            "case_dir": tmp_path / f"case_{index:02d}",
            "studio_dir": studio_dir if studio_bin is None else None,
            "studio_python": studio_python if studio_bin is None else None,
            "studio_bin": studio_bin,
            "qpa_platform": qpa_platform,
        }
        params.update(overrides)
        raw_unset = params.get("unset_env")
        if raw_unset is not None and not isinstance(raw_unset, tuple):
            params["unset_env"] = tuple(str(name) for name in raw_unset)
        config = LaunchConfig(**params)
        session = launch_studio(config)
        sessions.append(session)
        return session

    try:
        yield _launch
    finally:
        failed = _node_failed(request.node)
        if failed and artifacts_dir is not None and sessions:
            node_dir = artifacts_dir / _sanitize_node_id(request.node.nodeid)
            for idx, session in enumerate(sessions):
                with contextlib.suppress(Exception):
                    session.collect_failure_artifacts(node_dir / f"session_{idx:02d}")
        for session in reversed(sessions):
            with contextlib.suppress(Exception):
                session.stop(force=True)


@pytest.fixture
def studio_session(
    studio_launcher: Callable[..., StudioSession],
) -> StudioSession:
    """Default isolated nulz studio session launched in demo mode."""
    return studio_launcher(demo=True)
