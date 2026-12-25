"""Checksum, diagnostics, flash, and live-tuning providers for the E2E ECU pack."""

from __future__ import annotations

import hashlib
import threading
from typing import TYPE_CHECKING, Any

from nulz.diagnostics import DiagnosticTargetSpec
from nulz.flashing.types import FlashCapabilities
from nulz.plugins.api_providers import DiagnosticsExtensionProvider
from nulz.plugins.flashers.uds_flash import UdsFlashConfig, UdsFlashProvider
from nulz.rom.checksum_core import (
    ChecksumError,
    ChecksumReport,
    recalculate_checksums,
    verify_checksums,
)
from nulz.rom.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningError,
    LiveTuningStateListener,
    LiveTuningStatus,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.rom.codec import Transaction
    from nulz.rom.engine import RomSession
    from nulz.rom.models import RomDefinition, TableDef

E2E_ROM_ID = "E2E_SYNTH_8K"
E2E_ROM_SIZE = 0x2000
E2E_SEED_KEY_XOR = 0xA5

LIVE_TUNING_TX_CAN_ID = 0x7A0
LIVE_TUNING_RX_CAN_ID = 0x7A8

_LT_OP_PING = 0x01
_LT_OP_WRITE_RAM = 0x02
_LT_OP_READ_RAM = 0x03
_LT_OP_REVERT_ALL = 0x04
_LT_OP_UNMAP_RANGE = 0x05
_LT_RESP_MASK = 0x80
_LT_STATUS_OK = 0x00
_LT_MAX_CHUNK_BYTES = 3
_LT_DEFAULT_TIMEOUT_S = 2.0


def _group_contiguous_addresses(
    addrs: Sequence[int],
    *,
    max_chunk: int = _LT_MAX_CHUNK_BYTES,
) -> list[tuple[int, int]]:
    if not addrs:
        return []
    ordered = sorted(addrs)
    chunks: list[tuple[int, int]] = []
    start = ordered[0]
    length = 1
    for addr in ordered[1:]:
        if addr == start + length and length < max_chunk:
            length += 1
        else:
            chunks.append((start, length))
            start = addr
            length = 1
    chunks.append((start, length))
    return chunks


def _e2e_seed_key(seed: bytes) -> bytes:
    return bytes(b ^ E2E_SEED_KEY_XOR for b in seed)


class E2ESynthChecksumProvider:
    """ChecksumProvider delegating ``e2e_synth`` sum16 layouts to ``checksum_core``."""

    provider_id: str = "e2e.synth_sum16"
    display_name: str = "E2E Synthetic Sum16 Checksum"
    aliases: tuple[str, ...] = ("e2e_synth",)

    def can_handle(self, definition: RomDefinition) -> bool:
        return (
            definition.checksum_layout is not None
            and (definition.rom_id.checksum_module or "").strip().lower() == "e2e_synth"
        )

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
        if definition.checksum_layout is None:
            raise ChecksumError(f"{definition.rom_id.xmlid}: missing checksum_layout")
        report = verify_checksums(image, definition.checksum_layout)
        return ChecksumReport(
            layout_key=report.layout_key,
            domains=report.domains,
            provider_id=self.provider_id,
        )

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        if definition.checksum_layout is None:
            raise ChecksumError(f"{definition.rom_id.xmlid}: missing checksum_layout")
        return recalculate_checksums(image, definition.checksum_layout)


class E2EDiagnosticsExtension(DiagnosticsExtensionProvider):
    """DiagnosticsExtensionProvider exposing the VirtualECU UDS target and DTC descriptions."""

    provider_id = "e2e.diagnostics"
    display_name = "E2E Virtual ECU Diagnostics"

    def dtc_descriptions(self) -> Mapping[str, str]:
        return {
            "P0300": "Random/Multiple Cylinder Misfire Detected (VirtualECU)",
            "P0171": "System Too Lean Bank 1 (VirtualECU)",
            "P0420": "Catalyst System Efficiency Below Threshold Bank 1 (VirtualECU)",
        }

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return (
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
        )


class E2EUdsFlashProvider(UdsFlashProvider):
    """Target-qualified UDS flasher bound to the 8 KiB VirtualECU ROM layout."""

    provider_id: str = "e2e.uds_flash"
    display_name: str = "E2E Virtual UDS Flasher"
    supported_ecus: tuple[str, ...] = (E2E_ROM_ID,)

    def __init__(self) -> None:
        super().__init__(
            config=UdsFlashConfig(
                tx_id=0x7E0,
                rx_id=0x7E8,
                base_address=0x00000000,
                rom_size=E2E_ROM_SIZE,
                block_size=0x1000,
                read_chunk_size=0x80,
                transfer_chunk_size=0x400,
                security_level=0x01,
                seed_key_fn=_e2e_seed_key,
                erase_routine_id=0xFF00,
                check_memory_routine_id=0xFF01,
                hardware_qualified=True,
                timeout_s=2.0,
            )
        )

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=True,
            read_only_default=True,
            supported_transports=("e2e-virtual-can", "j2534", "sm2", "gs_usb", "python-can"),
            expected_rom_sizes=(E2E_ROM_SIZE,),
            block_size=0x1000,
            notes="Target-qualified VirtualECU UDS 0x27/0x34/0x36/0x37 flasher.",
        )


class E2ELiveTuningManager:
    """Shared-CAN RAM patch live-tuning manager matching ``LiveTuningManagerProtocol``."""

    def __init__(self, session: RomSession, controller: object = None) -> None:
        self._session = session
        self._controller = controller
        self._listeners: list[LiveTuningStateListener] = []
        self._armed = False
        self._connected = bool(getattr(controller, "control_active", False))
        self._locked_keep_ram = False
        self._ram_diverged = False
        self._last_error = ""
        self._baseline = bytearray(session.working)
        self._ram_bytes: dict[int, int] = {}
        self._cell_states: dict[int, LiveSyncState] = {}
        self._table_allocs: dict[str, tuple[str, int, int]] = {}
        self._last_telemetry: dict[str, Any] = {}
        self._listener_attached = False
        self._tx_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._seq = 0
        self._pending_key: tuple[int, int] | None = None
        self._pending_event = threading.Event()
        self._pending_resp: bytes | None = None
        self._closed = False
        add_rx = getattr(controller, "add_can_rx_listener", None)
        if callable(add_rx):
            add_rx(LIVE_TUNING_RX_CAN_ID, self._on_can_rx)
        add_lc = getattr(controller, "add_bus_lifecycle_listener", None)
        if callable(add_lc):
            add_lc(self._on_bus_lifecycle)
        self._status = self._build_status()

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def status(self) -> LiveTuningStatus:
        return self._status

    @property
    def session(self) -> RomSession:
        return self._session

    @property
    def last_telemetry(self) -> dict[str, Any]:
        return dict(self._last_telemetry)

    def _control_active(self) -> bool:
        return bool(getattr(self._controller, "control_active", False))

    def _wake_pending(self) -> None:
        with self._pending_lock:
            self._pending_key = None
            self._pending_resp = None
            self._pending_event.set()

    def _on_can_rx(self, arb_id: int, payload: bytes) -> None:
        if arb_id != LIVE_TUNING_RX_CAN_ID or len(payload) != 8:
            return
        raw = payload if type(payload) is bytes else bytes(payload)
        with self._pending_lock:
            if self._pending_key != (raw[0], raw[1]):
                return
            self._pending_resp = raw
            self._pending_event.set()

    def _on_bus_lifecycle(self, event: str) -> None:
        if event == "disconnected":
            self.on_bus_disconnect()
        elif event == "ecu_reset":
            self.on_ecu_reset()

    def _transact(  # noqa: PLR0913, PLR0917
        self,
        opcode: int,
        arg0: int = 0,
        arg1: int = 0,
        arg2: int = 0,
        arg3: int = 0,
        arg4: int = 0,
        arg5: int = 0,
        *,
        timeout_s: float = _LT_DEFAULT_TIMEOUT_S,
    ) -> bytes:
        if self._closed:
            raise LiveTuningError("live tuning manager is closed")
        controller = self._controller
        if controller is None or not self._control_active():
            raise LiveTuningError("CAN control connection is not active")
        send_fn = getattr(controller, "send_can_frame", None)
        if not callable(send_fn):
            raise LiveTuningError("controller does not expose send_can_frame")
        expected_opcode = opcode | _LT_RESP_MASK
        with self._tx_lock:
            self._seq = (self._seq + 1) & 0xFF
            seq = self._seq
            frame = bytes(
                (
                    opcode & 0xFF,
                    seq,
                    arg0 & 0xFF,
                    arg1 & 0xFF,
                    arg2 & 0xFF,
                    arg3 & 0xFF,
                    arg4 & 0xFF,
                    arg5 & 0xFF,
                )
            )
            with self._pending_lock:
                self._pending_resp = None
                self._pending_key = (expected_opcode, seq)
                self._pending_event.clear()
            try:
                accepted = bool(send_fn(LIVE_TUNING_TX_CAN_ID, frame, command="live_tuning"))
            except Exception as exc:
                with self._pending_lock:
                    self._pending_key = None
                raise LiveTuningError(f"live tuning CAN TX failed: {exc}") from exc
            if not accepted:
                with self._pending_lock:
                    self._pending_key = None
                raise LiveTuningError("live tuning CAN frame was rejected by controller")
            signaled = self._pending_event.wait(timeout=timeout_s)
            with self._pending_lock:
                self._pending_key = None
                resp = self._pending_resp
                self._pending_resp = None
        if not signaled or resp is None:
            if self._closed:
                raise LiveTuningError("live tuning manager closed during CAN transaction")
            raise LiveTuningError(
                f"live tuning command 0x{opcode:02X} (seq={seq}) timed out after {timeout_s:.1f}s"
            )
        status_code = resp[2]
        if status_code != _LT_STATUS_OK:
            raise LiveTuningError(
                f"live tuning command 0x{opcode:02X} failed with ECU status 0x{status_code:02X}"
            )
        return resp

    def _write_ram_chunk(self, addr: int, chunk: bytes) -> None:
        if not (1 <= len(chunk) <= _LT_MAX_CHUNK_BYTES):
            raise LiveTuningError(f"invalid live tuning write chunk size: {len(chunk)}")
        if not (0 <= addr <= 0xFFFF):
            raise LiveTuningError(f"live tuning address out of range: 0x{addr:X}")
        padded = chunk + b"\x00" * (_LT_MAX_CHUNK_BYTES - len(chunk))
        self._transact(
            _LT_OP_WRITE_RAM,
            (addr >> 8) & 0xFF,
            addr & 0xFF,
            len(chunk),
            padded[0],
            padded[1],
            padded[2],
        )

    def _read_ram_chunk(self, addr: int, length: int) -> bytes:
        if not (1 <= length <= _LT_MAX_CHUNK_BYTES):
            raise LiveTuningError(f"invalid live tuning read chunk size: {length}")
        if not (0 <= addr <= 0xFFFF):
            raise LiveTuningError(f"live tuning address out of range: 0x{addr:X}")
        resp = self._transact(
            _LT_OP_READ_RAM,
            (addr >> 8) & 0xFF,
            addr & 0xFF,
            length,
        )
        return resp[5 : 5 + length]

    def _clear_tracking(self) -> None:
        self._ram_bytes.clear()
        self._cell_states.clear()
        self._table_allocs.clear()
        self._ram_diverged = False
        self._last_error = ""

    def _window_capacity(self) -> int:
        meta = self._session.definition.live_tuning
        if meta is None or not meta.allowed_windows:
            return 0
        return sum(max(0, end - start) for start, end in meta.allowed_windows)

    def _in_allowed_window(self, address: int, length: int) -> bool:
        meta = self._session.definition.live_tuning
        if meta is None or not meta.allowed_windows:
            return True
        return meta.contains_rom_range(address, length)

    def _build_status(self) -> LiveTuningStatus:
        allocs = tuple(
            LiveAllocationItem(
                item_id=tid,
                table_name=tname,
                rom_addr=addr,
                length=length,
                state="diverged" if self._ram_diverged else "active",
            )
            for tid, (tname, addr, length) in sorted(self._table_allocs.items())
        )
        capacity = self._window_capacity()
        resources = (
            LiveResourceUsage(
                label="RAM Window",
                used=len(self._ram_bytes),
                total=capacity,
                unit="B",
            ),
            LiveResourceUsage(
                label="Active Patches",
                used=len(allocs),
                total=max(1, len(allocs)),
            ),
        )
        digest = hashlib.sha256(bytes(self._session.working)).hexdigest()[:16]
        return LiveTuningStatus(
            armed=self._armed,
            locked_keep_ram=self._locked_keep_ram,
            connected=self._connected,
            ram_diverged=self._ram_diverged,
            allocations=allocs,
            resources=resources,
            last_error=self._last_error,
            fingerprint_hex=digest,
        )

    def _emit_status(self) -> LiveTuningStatus:
        self._status = self._build_status()
        for listener in tuple(self._listeners):
            listener(self._status)
        return self._status

    def _attach_listener(self) -> None:
        if not self._listener_attached:
            self._session.add_transaction_listener(self._on_transaction)
            self._listener_attached = True

    def _detach_listener(self) -> None:
        if self._listener_attached:
            self._session.remove_transaction_listener(self._on_transaction)
            self._listener_attached = False

    def _collect_tx_chunks(self, tx: Transaction, kind: str) -> list[tuple[int, bytes]]:
        queued: list[tuple[int, bytes]] = []
        for ch in tx.changes:
            data = bytes(ch.before if kind == "undo" else ch.after)
            if not self._in_allowed_window(ch.offset, len(data)):
                continue
            queued.extend(
                (ch.offset + start, data[start : start + _LT_MAX_CHUNK_BYTES])
                for start in range(0, len(data), _LT_MAX_CHUNK_BYTES)
            )
        return queued

    def _mark_chunks_failed(self, chunks: Sequence[tuple[int, bytes]]) -> None:
        for addr, chunk in chunks:
            for idx in range(len(chunk)):
                self._cell_states[addr + idx] = LiveSyncState.FAILED

    def _on_transaction(self, tx: Transaction, kind: str) -> None:
        if not self._armed:
            return
        queued = self._collect_tx_chunks(tx, kind)
        if not queued:
            return
        if not self._connected or not self._control_active():
            self._connected = False
            self._ram_diverged = True
            self._last_error = "bus disconnected during live edit"
            self._mark_chunks_failed(queued)
            if tx.table_id is not None:
                self._record_table_alloc(tx.table_id)
            self._emit_status()
            return
        failed = False
        for i, (addr, chunk) in enumerate(queued):
            try:
                self._write_ram_chunk(addr, chunk)
            except LiveTuningError as exc:
                failed = True
                self._ram_diverged = True
                self._last_error = str(exc)
                self._mark_chunks_failed(queued[i:])
                break
            for idx, byte_val in enumerate(chunk):
                self._ram_bytes[addr + idx] = byte_val
                self._cell_states[addr + idx] = LiveSyncState.SYNCED
        if tx.table_id is not None:
            self._record_table_alloc(tx.table_id)
        if not failed:
            self._last_error = ""
            self._ram_diverged = False
        self._emit_status()

    def _record_table_alloc(self, table_id: str) -> None:
        try:
            tbl = self._session.table(table_id)
            self._table_allocs[tbl.id] = (tbl.name, tbl.address, tbl.byte_length)
        except KeyError:
            pass

    def add_listener(self, listener: LiveTuningStateListener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: LiveTuningStateListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def arm(self, session_key: int | None = None) -> LiveTuningStatus:
        del session_key
        if not self._control_active():
            self._connected = False
            raise LiveTuningError("cannot arm live tuning while CAN control is inactive")
        self._transact(_LT_OP_PING)
        self._connected = True
        self._baseline = bytearray(self._session.working)
        self._armed = True
        self._locked_keep_ram = False
        self._last_error = ""
        self._attach_listener()
        return self._emit_status()

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del session_key
        self._detach_listener()
        self._armed = False
        if revert:
            try:
                self._transact(_LT_OP_REVERT_ALL)
            except LiveTuningError as exc:
                self._last_error = str(exc)
                self._emit_status()
                raise
            self._clear_tracking()
        self._locked_keep_ram = bool(lock_keep_ram and not revert)
        return self._emit_status()

    def revert_all(self) -> LiveTuningStatus:
        self._transact(_LT_OP_REVERT_ALL)
        self._clear_tracking()
        return self._emit_status()

    def readback_verify_all(self) -> tuple[bool, list[str]]:
        if not self._connected or not self._control_active():
            return False, ["bus disconnected"]
        errors: list[str] = []
        working = self._session.working
        for start, length in _group_contiguous_addresses(tuple(self._ram_bytes)):
            try:
                actual = self._read_ram_chunk(start, length)
            except LiveTuningError as exc:
                errors.append(f"0x{start:04X}+{length}: {exc}")
                continue
            for idx, actual_val in enumerate(actual):
                addr = start + idx
                if addr < 0 or addr >= len(working):
                    errors.append(f"0x{addr:04X}: out of bounds")
                elif working[addr] != actual_val:
                    errors.append(f"0x{addr:04X}: ram=0x{actual_val:02X} rom=0x{working[addr]:02X}")
        if errors:
            self._ram_diverged = True
            self._last_error = "; ".join(errors[:3])
            self._emit_status()
            return False, errors
        if self._ram_diverged or self._last_error:
            self._ram_diverged = False
            self._last_error = ""
            self._emit_status()
        return True, []

    def reconnect_sync(self) -> LiveTuningStatus:
        if not self._control_active():
            self._connected = False
            raise LiveTuningError("cannot reconnect live tuning while CAN control is inactive")
        self._transact(_LT_OP_PING)
        working = self._session.working
        target_addrs = [addr for addr in sorted(self._ram_bytes) if 0 <= addr < len(working)]
        try:
            for start, length in _group_contiguous_addresses(target_addrs):
                chunk = bytes(working[start : start + length])
                self._write_ram_chunk(start, chunk)
                for idx, byte_val in enumerate(chunk):
                    addr = start + idx
                    self._ram_bytes[addr] = byte_val
                    self._cell_states[addr] = LiveSyncState.SYNCED
        except LiveTuningError as exc:
            self._ram_diverged = True
            self._last_error = str(exc)
            self._emit_status()
            raise
        self._connected = True
        self._ram_diverged = False
        self._last_error = ""
        return self._emit_status()

    def unmap_item(self, item_id: str) -> LiveTuningStatus:
        entry = self._table_allocs.get(item_id)
        if entry is not None:
            _name, addr, length = entry
            if not (0 <= addr <= 0xFFFF and 0 <= length <= 0xFFFF):
                raise LiveTuningError(f"live tuning unmap range out of bounds: 0x{addr:X}+{length}")
            self._transact(
                _LT_OP_UNMAP_RANGE,
                (addr >> 8) & 0xFF,
                addr & 0xFF,
                (length >> 8) & 0xFF,
                length & 0xFF,
            )
            self._table_allocs.pop(item_id, None)
            for off in range(addr, addr + length):
                self._ram_bytes.pop(off, None)
                self._cell_states.pop(off, None)
        return self._emit_status()

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        if self._cell_states.get(rom_addr) is LiveSyncState.FAILED:
            return LiveSyncState.FAILED
        if rom_addr not in self._ram_bytes:
            return LiveSyncState.IDLE
        if self._ram_diverged:
            return LiveSyncState.FAILED
        return self._cell_states.get(rom_addr, LiveSyncState.SYNCED)

    def table_state(self, table: TableDef) -> LiveSyncState:
        if table.id not in self._table_allocs:
            return LiveSyncState.IDLE
        if self._ram_diverged:
            return LiveSyncState.FAILED
        return LiveSyncState.SYNCED

    def on_bus_disconnect(self) -> None:
        self._connected = False
        self._wake_pending()
        if self._ram_bytes:
            self._ram_diverged = True
        self._emit_status()

    def on_ecu_reset(self) -> None:
        if self._ram_bytes:
            self._ram_diverged = True
            self._last_error = "ECU reset invalidated RAM patches"
        self._emit_status()

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset({"rpm", "throttle"})

    def on_telemetry_context(self, values: Mapping[str, Any]) -> None:
        self._last_telemetry = dict(values)

    def close(self) -> None:
        self._detach_listener()
        self._armed = False
        self._closed = True
        self._wake_pending()
        controller = self._controller
        rm_rx = getattr(controller, "remove_can_rx_listener", None)
        if callable(rm_rx):
            rm_rx(self._on_can_rx)
        rm_lc = getattr(controller, "remove_bus_lifecycle_listener", None)
        if callable(rm_lc):
            rm_lc(self._on_bus_lifecycle)
        self._listeners.clear()


class E2ELiveTuningProvider:
    """LiveTuningProvider handling ``protocol == 'e2e-live'`` ROM definitions."""

    provider_id: str = "e2e.live_tuning"
    display_name: str = "E2E Virtual Live Tuning"

    def supports_rom(self, rom_def: Any) -> bool:  # noqa: ANN401
        meta = getattr(rom_def, "live_tuning", None)
        return meta is not None and str(getattr(meta, "protocol", "")).strip() == "e2e-live"

    def create_manager(
        self,
        session: Any,  # noqa: ANN401
        controller: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> E2ELiveTuningManager:
        del kwargs
        return E2ELiveTuningManager(session, controller)
