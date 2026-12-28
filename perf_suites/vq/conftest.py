"""Pytest fixtures for ``perf_suites/vq`` reusing the VQ plugin packaging fixtures."""

from __future__ import annotations

from plugin_suites.vq.conftest import vq_plugin_dir, vq_plugin_package

__all__ = [
    "vq_plugin_dir",
    "vq_plugin_package",
]
