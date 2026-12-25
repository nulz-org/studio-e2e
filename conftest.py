"""Root pytest configuration for nulz studio E2E and harness tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

from harness.fixtures import (
    artifacts_dir,
    plugin_id_filter,
    plugin_path_override,
    plugin_zip_override,
    qpa_platform,
    register_pytest_options,
    studio_bin,
    studio_dir,
    studio_launcher,
    studio_python,
    studio_session,
    visual_always_report,
    visual_append_report,
    visual_goldens_dir,
    visual_mode,
    visual_report_dir,
    visual_report_session_init,
    vq_repo_dir,
)

__all__ = [
    "artifacts_dir",
    "plugin_id_filter",
    "plugin_path_override",
    "plugin_zip_override",
    "qpa_platform",
    "studio_bin",
    "studio_dir",
    "studio_launcher",
    "studio_python",
    "studio_session",
    "visual_always_report",
    "visual_append_report",
    "visual_goldens_dir",
    "visual_mode",
    "visual_report_dir",
    "visual_report_session_init",
    "vq_repo_dir",
]


def pytest_addoption(parser: pytest.Parser) -> None:
    register_pytest_options(parser)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item,
    call: pytest.CallInfo[object],
) -> Generator[None, Any, None]:
    del call
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{report.when}", report)
