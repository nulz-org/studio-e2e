"""Shared helpers for debounced dock search inputs across E2E suites."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from harness.bridge_client import BridgeClient


def commit_dock_search(
    client: BridgeClient,
    locator: dict[str, Any],
    query: str,
) -> None:
    """Set a debounced dock search input and synchronously flush via Return."""
    client.set_text(locator, query)
    client.key_press("return", locator=locator)
    client.process_events(rounds=2)
