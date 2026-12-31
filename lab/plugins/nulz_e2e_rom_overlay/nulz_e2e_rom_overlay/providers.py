"""Synthetic SDK 1.5 ROM image resolver, additive overlay provider, and stub live backend."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    LiveSyncState,
    LiveTuningStatus,
    LiveTuningTableMeta,
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
    RomLiveTuningMeta,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

ROM_SIZE = 0x200
ID_ADDR = 0x010
TAG_ADDR = 0x020
BASE_XMLID = "E2E_OVL_BASE"
CALVAR_ID = "E2E_OVL_CV01"

TAG_STOCK = b"OVLSTOCK"
TAG_CALVAR = b"OVLCALVR"
TAG_SUPERSEDED = b"OVLSUPER"
TAG_PATCH_A = b"OVLPAT_A"
TAG_PATCH_B = b"OVLPAT_B"
TAG_PATCH_ALIGNED = b"OVLPAT_S"

RESOLVER_ID = "e2e.rom_overlay.resolver"
OVERLAY_PROVIDER_ID = "e2e.rom_overlay.provider"
LIVE_PROVIDER_ID = "e2e.rom_overlay.live"
LIVE_PROTOCOL = "e2e-overlay-live"

_X_AXIS_ADDR = 0x040
_Y_AXIS_ADDR = 0x048
_PATCH_B_SHIFT = 0x80


def _rpm_axis() -> dict[str, Any]:
    return {
        "kind": "rom",
        "address": _X_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 4,
        "name": "Engine RPM",
        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _load_axis() -> dict[str, Any]:
    return {
        "kind": "rom",
        "address": _Y_AXIS_ADDR,
        "storage_type": "uint16",
        "endian": "big",
        "length": 2,
        "name": "Load",
        "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _build_overlay_tables(*, shift: int) -> tuple[OverlayTableSpec, ...]:
    return (
        OverlayTableSpec.from_dict(
            {
                "id": "slot2_main_timing",
                "name": "Map 2 - Main Timing",
                "category": "Ignition",
                "type": "3D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 4,
                "size_y": 2,
                "address": 0x0A0 + shift,
                "scaling": {
                    "units": "deg",
                    "expression": "x*0.5",
                    "to_raw": "x*2",
                    "format": "0.0",
                    "fine": 0.5,
                    "coarse": 2.0,
                },
                "x_axis": _rpm_axis(),
                "y_axis": _load_axis(),
            },
            feature_id="map_switching",
            compare_base_table_id="main_timing",
        ),
        OverlayTableSpec.from_dict(
            {
                "id": "slot2_curve",
                "name": "Map 2 - Target Curve",
                "category": "Throttle",
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 4,
                "size_y": 1,
                "address": 0x0B0 + shift,
                "scaling": {
                    "units": "%",
                    "expression": "x*0.1",
                    "to_raw": "x*10",
                    "format": "0.0",
                    "fine": 0.5,
                    "coarse": 2.0,
                },
                "x_axis": _rpm_axis(),
            },
            feature_id="map_switching",
            compare_base_table_id="target_curve",
        ),
        OverlayTableSpec.from_dict(
            {
                "id": "slot2_rev_limit",
                "name": "Map 2 - Rev Limit",
                "category": "Limiters",
                "type": "1D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": 0x0B8 + shift,
                "scaling": {
                    "units": "RPM",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                    "fine": 50.0,
                    "coarse": 250.0,
                },
            },
            feature_id="map_switching",
            compare_base_table_id="rev_limit",
        ),
        OverlayTableSpec.from_dict(
            {
                "id": "launch_rpm",
                "name": "Launch Control RPM",
                "category": "Launch Control",
                "type": "1D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": 0x0C0 + shift,
                "scaling": {
                    "units": "RPM",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                    "fine": 50.0,
                    "coarse": 250.0,
                },
            },
            feature_id="launch_control",
        ),
        OverlayTableSpec.from_dict(
            {
                "id": "launch_curve",
                "name": "Launch Control Ramp",
                "category": "Launch Control",
                "type": "2D",
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 4,
                "size_y": 1,
                "address": 0x0C4 + shift,
                "scaling": {
                    "units": "%",
                    "expression": "x*0.1",
                    "to_raw": "x*10",
                    "format": "0.0",
                    "fine": 0.5,
                    "coarse": 2.0,
                },
                "x_axis": _rpm_axis(),
            },
            feature_id="launch_control",
        ),
        OverlayTableSpec.from_dict(
            {
                "id": "launch_switch",
                "name": "Launch Control Enable",
                "category": "Launch Control",
                "type": "Switch",
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "address": 0x0CC + shift,
                "states": [
                    {"name": "Disabled", "data": "00"},
                    {"name": "Enabled", "data": "01"},
                ],
            },
            feature_id="launch_control",
        ),
    )


_TAG_RESOLUTIONS: dict[bytes, RomImageResolution] = {
    TAG_STOCK: RomImageResolution(
        match_kind="known_stock",
        code_layout_id="e2e_layout_stock",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
    ),
    TAG_CALVAR: RomImageResolution(
        match_kind="calibration_variant",
        code_layout_id="e2e_layout_calvar",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
        details={"variant_id": CALVAR_ID},
    ),
    TAG_SUPERSEDED: RomImageResolution(
        match_kind="superseded",
        code_layout_id="e2e_layout_old",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
        warnings=("Superseded factory calibration layout",),
    ),
    TAG_PATCH_A: RomImageResolution(
        match_kind="patched",
        code_layout_id="e2e_layout_patch_a",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
    ),
    TAG_PATCH_B: RomImageResolution(
        match_kind="patched",
        code_layout_id="e2e_layout_patch_b",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
    ),
    TAG_PATCH_ALIGNED: RomImageResolution(
        match_kind="patched",
        code_layout_id="e2e_layout_stock",
        checksum_layout_id="e2e_cs_std",
        base_xmlid=BASE_XMLID,
    ),
}


class E2ERomImageResolver:
    """Resolves synthetic 512-byte E2E fixture images into match kinds and layouts."""

    resolver_id: str = RESOLVER_ID
    display_name: str = "E2E ROM Image Resolver"
    priority: int = 50

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,  # noqa: ANN401
        pack: Any = None,  # noqa: ANN401
    ) -> RomImageResolution | None:
        del base_definition, pack
        if len(image) != ROM_SIZE:
            return None
        return _TAG_RESOLUTIONS.get(image[TAG_ADDR : TAG_ADDR + 8])


class E2ERomOverlayProvider:
    """Attaches additive patch features, renames, tables, and live-tuning metadata."""

    provider_id: str = OVERLAY_PROVIDER_ID
    display_name: str = "E2E ROM Overlay Provider"
    priority: int = 50

    def resolve_overlay(
        self,
        image: bytes,
        base_definition: Any,  # noqa: ANN401
        /,
    ) -> RomDefinitionOverlay | None:
        if len(image) != ROM_SIZE:
            return None
        rom_id = getattr(base_definition, "rom_id", None)
        if str(getattr(rom_id, "xmlid", "") or "").upper() != BASE_XMLID:
            return None
        tag = image[TAG_ADDR : TAG_ADDR + 8]
        if tag in (TAG_PATCH_A, TAG_PATCH_ALIGNED):
            shift = 0
        elif tag == TAG_PATCH_B:
            shift = _PATCH_B_SHIFT
        else:
            return None
        return RomDefinitionOverlay(
            detected_features=(
                RomFeatureInfo(
                    id="map_switching",
                    label="Map Switching",
                    source=OVERLAY_PROVIDER_ID,
                    details={"slots": 2},
                ),
                RomFeatureInfo(
                    id="launch_control",
                    label="Launch Control",
                    source=OVERLAY_PROVIDER_ID,
                    details={"mode": "spark_cut"},
                ),
            ),
            table_renames={
                "main_timing": "Map 1 - Main Timing",
                "target_curve": "Map 1 - Target Curve",
                "rev_limit": "Map 1 - Rev Limit",
            },
            added_tables=_build_overlay_tables(shift=shift),
            live_tuning=RomLiveTuningMeta(
                protocol=LIVE_PROTOCOL,
                allowed_windows=((0x040, 0x1E0),),
                capabilities=frozenset({"ram_patch"}),
            ),
            table_live_tuning={
                "main_timing": LiveTuningTableMeta(live_tunable=True, mode="ram_patch"),
                "slot2_main_timing": LiveTuningTableMeta(live_tunable=True, mode="ram_patch"),
            },
        )


class E2EOverlayLiveTuningManager:
    """Minimal stub live-tuning manager for verifying overlay-gated Live Edit availability."""

    def __init__(self, session: Any, controller: Any) -> None:  # noqa: ANN401
        self._session = session
        self._controller = controller
        self._armed = False
        self._listeners: list[Any] = []

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def status(self) -> LiveTuningStatus:
        return LiveTuningStatus(armed=self._armed, connected=False)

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
        return self._emit_status()

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del revert, lock_keep_ram, session_key
        self._armed = False
        return self._emit_status()

    def revert_all(self) -> LiveTuningStatus:
        return self.status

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
        self._listeners.clear()


class E2EOverlayLiveTuningProvider:
    """LiveTuningProvider accepting overlay-supplied ``e2e-overlay-live`` ROM metadata."""

    provider_id: str = LIVE_PROVIDER_ID
    display_name: str = "E2E Overlay Live Tuning"

    def supports_rom(self, rom_def: Any) -> bool:  # noqa: ANN401
        meta = getattr(rom_def, "live_tuning", None)
        return meta is not None and str(getattr(meta, "protocol", "")).strip() == LIVE_PROTOCOL

    def create_manager(
        self,
        session: Any,  # noqa: ANN401
        controller: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> E2EOverlayLiveTuningManager:
        del kwargs
        return E2EOverlayLiveTuningManager(session, controller)
