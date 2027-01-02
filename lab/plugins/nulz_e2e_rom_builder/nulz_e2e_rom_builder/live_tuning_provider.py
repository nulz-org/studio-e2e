"""Minimal toolkit-free live-tuning provider for ``nulz.e2e.rom_builder``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import LiveSyncState, LiveTuningStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

LIVE_PROVIDER_ID = "e2e.rb.live_tuning"
LIVE_PROTOCOL = "e2e-rb-live"


class E2ERomBuilderLiveTuningManager:
    """Minimal toolkit-free live-tuning manager for driving Live Edit disarm guards in GUI."""

    def __init__(self, session: Any, controller: Any) -> None:  # noqa: ANN401
        self._session = session
        self._controller = controller
        self._armed = False
        self._locked_keep_ram = False
        self._listeners: list[Any] = []

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def status(self) -> LiveTuningStatus:
        return LiveTuningStatus(
            armed=self._armed,
            locked_keep_ram=self._locked_keep_ram,
            connected=self._armed,
        )

    @property
    def session(self) -> Any:  # noqa: ANN401
        return self._session

    def add_listener(self, listener: Any) -> None:  # noqa: ANN401
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: Any) -> None:  # noqa: ANN401
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _emit_status(self) -> LiveTuningStatus:
        snap = self.status
        for listener in tuple(self._listeners):
            listener(snap)
        return snap

    def arm(self, session_key: int | None = None) -> LiveTuningStatus:
        del session_key
        self._armed = True
        self._locked_keep_ram = False
        return self._emit_status()

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del session_key
        self._armed = False
        self._locked_keep_ram = bool(lock_keep_ram and not revert)
        return self._emit_status()

    def revert_all(self) -> LiveTuningStatus:
        self._locked_keep_ram = False
        return self._emit_status()

    def readback_verify_all(self) -> tuple[bool, list[str]]:
        return True, []

    def reconnect_sync(self) -> LiveTuningStatus:
        return self.status

    def unmap_item(self, item_id: str) -> LiveTuningStatus:
        del item_id
        return self.status

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        del rom_addr
        return LiveSyncState.IDLE

    def table_state(self, table: Any) -> LiveSyncState:  # noqa: ANN401
        del table
        return LiveSyncState.IDLE

    def on_bus_disconnect(self) -> None:
        self._armed = False
        self._emit_status()

    def on_ecu_reset(self) -> None:
        self._armed = False
        self._emit_status()

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset()

    def on_telemetry_context(self, values: Mapping[str, Any]) -> None:
        del values

    def close(self) -> None:
        self._armed = False
        self._locked_keep_ram = False
        self._listeners.clear()


class E2ERomBuilderLiveTuningProvider:
    """LiveTuningProvider accepting overlay-supplied ``e2e-rb-live`` ROM metadata."""

    provider_id: str = LIVE_PROVIDER_ID
    display_name: str = "E2E ROM Builder Live Tuning"

    def supports_rom(self, rom_def: Any) -> bool:  # noqa: ANN401
        meta = getattr(rom_def, "live_tuning", None)
        return meta is not None and str(getattr(meta, "protocol", "")).strip() == LIVE_PROTOCOL

    def create_manager(
        self,
        session: Any,  # noqa: ANN401
        controller: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> E2ERomBuilderLiveTuningManager:
        del kwargs
        return E2ERomBuilderLiveTuningManager(session, controller)


__all__ = [
    "LIVE_PROTOCOL",
    "LIVE_PROVIDER_ID",
    "E2ERomBuilderLiveTuningManager",
    "E2ERomBuilderLiveTuningProvider",
]
