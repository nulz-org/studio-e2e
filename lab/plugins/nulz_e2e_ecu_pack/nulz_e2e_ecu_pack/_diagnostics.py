"""DiagnosticsExtensionProvider and target-scoped delegates for ``nulz.e2e.ecu_pack``."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from nulz_studio_sdk import (
    DiagnosticsExtensionProvider,
    DiagnosticsProviderProtocol,
    DiagnosticTargetSpec,
    DtcEntry,
    FreezeFrameField,
    FreezeFrameSnapshot,
    NegativeResponseError,
    ProtocolError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "MULTI_DIAG_TARGETS_ENV_VAR",
    "TCM_NRC_ENV_VAR",
    "TCM_READ_DELAY_MS_ENV_VAR",
    "E2EBcmDiagnosticsDelegate",
    "E2EDiagnosticsExtension",
    "E2ETcmDiagnosticsDelegate",
]

MULTI_DIAG_TARGETS_ENV_VAR = "NULZ_E2E_MULTI_DIAG_TARGETS"
TCM_READ_DELAY_MS_ENV_VAR = "NULZ_E2E_TCM_READ_DELAY_MS"
TCM_NRC_ENV_VAR = "NULZ_E2E_TCM_NRC"

_TCM_TX_ID = 0x7E1
_TCM_RX_ID = 0x7E9
_BCM_TX_ID = 0x7E2
_BCM_RX_ID = 0x7EA

_DEFAULT_TARGET_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "e2e.uds.ecu": {
        "P0300": "ECM Cylinder Misfire Monitor (VirtualECU ECM)",
        "P0300-12": "ECM Cylinder Misfire Circuit Short to Battery (VirtualECU ECM)",
        "P0171": "ECM Bank 1 Lean Fuel Trim (VirtualECU ECM)",
        "P1815": "ECM Manual Shift Mode Input Fault",
    },
    "e2e.uds.tcm": {
        "P0300": "TCM Torque Request Misfire Cut Active (VirtualECU TCM)",
        "P0300-12": "TCM Torque Request Signal Short to Battery (VirtualECU TCM)",
        "P0700": "TCM Transmission Control MIL Request (VirtualECU TCM)",
        "P1815": "TCM Manual Mode Switch Open/Short",
    },
}


def _parse_optional_delay_s() -> float:
    raw = os.environ.get(TCM_READ_DELAY_MS_ENV_VAR, "").strip()
    if not raw:
        return 0.0
    try:
        ms = max(0, min(10_000, int(raw)))
    except ValueError:
        return 0.0
    return ms / 1000.0


def _parse_optional_nrc() -> int | None:
    raw = os.environ.get(TCM_NRC_ENV_VAR, "").strip()
    if not raw:
        return None
    try:
        return int(raw, 0) & 0xFF
    except ValueError:
        return None


class E2ETcmDiagnosticsDelegate:
    """Session-bound TCM diagnostics provider supporting Freeze Frame and read-only DTCs."""

    protocol_id = "uds"

    def __init__(self, session: object) -> None:
        self._session = session

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        del include_pending, include_permanent, timeout_s
        delay_s = _parse_optional_delay_s()
        if delay_s > 0.0:
            time.sleep(delay_s)
        nrc = _parse_optional_nrc()
        if nrc is not None:
            raise NegativeResponseError(0x19, nrc, "simulated TCM diagnostic fault")
        return [
            DtcEntry(
                code="P0300-12",
                raw_code=0x030012,
                status="confirmed",
                status_byte=0x09,
            ),
            DtcEntry(
                code="P0700",
                raw_code=0x0700,
                status="confirmed",
                status_byte=0x08,
            ),
        ]

    def read_freeze_frame(
        self,
        *,
        dtc_entry: DtcEntry | None = None,
        frame_number: int | None = None,
        timeout_s: float = 1.0,
    ) -> FreezeFrameSnapshot:
        del frame_number, timeout_s
        code = dtc_entry.code if dtc_entry is not None else "P0300-12"
        return FreezeFrameSnapshot(
            protocol_id=self.protocol_id,
            dtc_code=code,
            fields=(
                FreezeFrameField(name="Input Shaft RPM", value=1850.0, unit="rpm"),
                FreezeFrameField(name="Line Pressure", value=920.0, unit="kPa"),
                FreezeFrameField(name="ATF Temp", value=78.5, unit="C"),
            ),
            raw_hex="07 3A 03 98 76",
        )

    def clear_dtcs(
        self,
        *,
        confirmed: bool = False,
        timeout_s: float = 2.0,
    ) -> bool:
        del confirmed, timeout_s
        raise ProtocolError("E2E Virtual TCM (UDS) does not support clearing DTCs")


class E2EBcmDiagnosticsDelegate:
    """Secondary clean-module delegate used for deterministic multi-target scan cancellation."""

    protocol_id = "uds"

    def __init__(self, session: object) -> None:
        self._session = session

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        del include_pending, include_permanent, timeout_s
        return []

    def clear_dtcs(
        self,
        *,
        confirmed: bool = False,
        timeout_s: float = 2.0,
    ) -> bool:
        del confirmed, timeout_s
        raise ProtocolError("E2E Virtual BCM (UDS) does not support clearing DTCs")


class E2EDiagnosticsExtension(DiagnosticsExtensionProvider):
    """DiagnosticsExtensionProvider exposing VirtualECU UDS targets and target-scoped catalogs."""

    provider_id = "e2e.diagnostics"
    display_name = "E2E Virtual ECU Diagnostics"

    def __init__(
        self,
        *,
        target_catalog: Mapping[str, Mapping[str, str]] | None = None,
        include_extra_targets: bool | None = None,
    ) -> None:
        self._include_extra_targets = include_extra_targets
        source = target_catalog if target_catalog is not None else _DEFAULT_TARGET_DESCRIPTIONS
        self._target_descriptions: dict[str, dict[str, str]] = {
            str(tid).strip().lower(): {
                str(code).strip().upper(): str(desc).strip() for code, desc in entries.items()
            }
            for tid, entries in source.items()
            if str(tid).strip()
        }

    def dtc_descriptions(self) -> Mapping[str, str]:
        return {
            "P0300": "Random/Multiple Cylinder Misfire Detected (VirtualECU)",
            "P0171": "System Too Lean Bank 1 (VirtualECU)",
            "P0420": "Catalyst System Efficiency Below Threshold Bank 1 (VirtualECU)",
        }

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        return dict(self._target_descriptions.get(str(target_id or "").strip().lower(), {}))

    def _extra_targets_enabled(self) -> bool:
        if self._include_extra_targets is not None:
            return bool(self._include_extra_targets)
        return os.environ.get(MULTI_DIAG_TARGETS_ENV_VAR, "").strip() == "1"

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        targets: list[DiagnosticTargetSpec] = [
            DiagnosticTargetSpec(
                target_id="e2e.uds.ecu",
                name="E2E Virtual ECU (UDS)",
                protocol_id="uds",
                transport_hint="can",
                protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                supports_clear=True,
                supports_freeze_frame=True,
                description="Out-of-process VirtualECU ISO 14229-1 UDS diagnostic target",
                order=20,
            ),
        ]
        if self._extra_targets_enabled():
            targets.extend(
                (
                    DiagnosticTargetSpec(
                        target_id="e2e.uds.tcm",
                        name="E2E Virtual TCM (UDS)",
                        protocol_id="uds",
                        transport_hint="can",
                        protocol_options={"tx_id": _TCM_TX_ID, "rx_id": _TCM_RX_ID},
                        supports_clear=False,
                        supports_freeze_frame=True,
                        description="VirtualECU secondary TCM target with read-only DTCs",
                        order=30,
                    ),
                    DiagnosticTargetSpec(
                        target_id="e2e.uds.bcm",
                        name="E2E Virtual BCM (UDS)",
                        protocol_id="uds",
                        transport_hint="can",
                        protocol_options={"tx_id": _BCM_TX_ID, "rx_id": _BCM_RX_ID},
                        supports_clear=False,
                        supports_freeze_frame=False,
                        description="VirtualECU auxiliary BCM target for multi-module scans",
                        order=40,
                    ),
                )
            )
        return tuple(targets)

    def create_provider(self, session: object) -> DiagnosticsProviderProtocol | None:
        if not self._extra_targets_enabled():
            return None
        if getattr(session, "protocol_id", None) != "uds":
            return None
        tx_id = getattr(session, "tx_id", None)
        rx_id = getattr(session, "rx_id", None)
        if tx_id == _TCM_TX_ID and rx_id == _TCM_RX_ID:
            return E2ETcmDiagnosticsDelegate(session)
        if tx_id == _BCM_TX_ID and rx_id == _BCM_RX_ID:
            return E2EBcmDiagnosticsDelegate(session)
        return None
