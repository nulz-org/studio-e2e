"""In-process synthetic flash provider with file-backed ECU state and write constraints."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashResult,
    FlashWriteConstraints,
    ProtectedWriteWindow,
)

from .images import (
    CAL_REGION_END,
    CAL_REGION_START,
    ROM_SIZE,
    ROOMY_ROM_ID,
    SUPER_ROM_ID,
    TIGHT_ROM_ID,
    V17_CALVAR_ROM_ID,
    V17_FALLBACK_ROM_ID,
    V17_ROM_ID,
    V17_ROM_IDS,
    V17_SUPER_ROM_ID,
    build_roomy_stock_rom,
    is_cal_window_occupied,
    is_superseded_image,
    read_rom_id,
    sha256_hex,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

FLASH_PROVIDER_ID = "e2e.rb.flash"
FLASH_ECU_PATH_ENV = "NULZ_E2E_RB_FLASH_ECU_PATH"
_BLOCK_SIZE = 0x1000
_ERASE_BLOCKS: tuple[tuple[int, int], ...] = tuple(
    (off, off + _BLOCK_SIZE) for off in range(0, ROM_SIZE, _BLOCK_SIZE)
)
_CAL_BLOCKED_WINDOW = ProtectedWriteWindow(
    0x4000,
    0x4900,
    label="cal_window",
    reason="Patch code in calibration region",
)
_CAL_FULL_WRITE_REASON = (
    "Patch occupies calibration window 0x4000..0x4900; "
    "cal-only write would erase executable patch code."
)
_SUPERSEDED_FULL_WRITE_REASON = "Superseded factory upgrade requires Full Write."


class E2ERomBuilderFlashProvider:
    """In-process simulated 64 KiB flasher seeded from ``NULZ_E2E_RB_FLASH_ECU_PATH``."""

    provider_id: str = FLASH_PROVIDER_ID
    display_name: str = "E2E Synthetic Flasher"
    supported_ecus: tuple[str, ...] = (
        ROOMY_ROM_ID,
        TIGHT_ROM_ID,
        SUPER_ROM_ID,
        V17_ROM_ID,
        V17_FALLBACK_ROM_ID,
        V17_CALVAR_ROM_ID,
        V17_SUPER_ROM_ID,
    )

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._memory = bytearray(build_roomy_stock_rom())
        self.last_ecu_identity: FlashEcuIdentity | None = None

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=True,
            read_only_default=True,
            supported_transports=("simulated",),
            expected_rom_sizes=(ROM_SIZE,),
            block_size=_BLOCK_SIZE,
            erase_blocks=_ERASE_BLOCKS,
            protected_prefix_bytes=CAL_REGION_START,
            protected_region_label="Bootloader",
            cal_region_range=(CAL_REGION_START, CAL_REGION_END),
            notes="In-process 64 KiB synthetic flasher for Custom ROM Builder E2E tests.",
        )

    @staticmethod
    def _ecu_path() -> Path | None:
        raw = os.environ.get(FLASH_ECU_PATH_ENV, "").strip()
        return Path(raw).expanduser() if raw else None

    def _load_ecu_bytes(self) -> bytearray:
        ecu_path = self._ecu_path()
        if ecu_path is not None and ecu_path.is_file():
            raw = ecu_path.read_bytes()
            if len(raw) == ROM_SIZE:
                self._memory = bytearray(raw)
        return bytearray(self._memory)

    def _persist_ecu_bytes(
        self,
        data: bytes,
        *,
        mode: str,
        blocks: Sequence[int] | None = None,
    ) -> None:
        self._memory = bytearray(data)
        ecu_path = self._ecu_path()
        if ecu_path is None:
            return
        ecu_path.parent.mkdir(parents=True, exist_ok=True)
        ecu_path.write_bytes(data)
        meta_path = Path(f"{ecu_path}.last_write.json")
        payload: dict[str, Any] = {
            "mode": mode,
            "sha256": sha256_hex(data),
            "size": len(data),
        }
        if blocks is not None:
            payload["blocks"] = [int(b) for b in blocks]
        meta_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def _build_identity(self, mem: bytes | bytearray) -> FlashEcuIdentity:
        rom_id = read_rom_id(mem) or ROOMY_ROM_ID
        mcu = "E2E_MCU59" if rom_id in V17_ROM_IDS else "E2E_SH"
        return FlashEcuIdentity(
            ecu_id=rom_id,
            rom_id=rom_id,
            mcu=mcu,
            rom_size=len(mem),
            protocol="simulated",
            battery_voltage=13.4,
            in_bootloader=False,
        )

    def identify_ecu(self, connection: Any = None) -> FlashEcuIdentity:  # noqa: ANN401
        del connection
        with self._lock:
            mem = self._load_ecu_bytes()
            ident = self._build_identity(mem)
            self.last_ecu_identity = ident
            return ident

    def read_battery_voltage(self, connection: Any = None) -> float:  # noqa: ANN401
        del connection
        return 13.4

    def read_rom(
        self,
        connection: Any,  # noqa: ANN401
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        del connection
        with self._lock:
            mem = self._load_ecu_bytes()
            self.last_ecu_identity = self._build_identity(mem)
            total = len(mem)
            if on_progress is not None:
                for off in range(_BLOCK_SIZE, total + 1, _BLOCK_SIZE * 4):
                    on_progress(min(total, off), total)
                on_progress(total, total)
            return bytes(mem)

    def write_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection
        if not confirmed:
            return FlashResult(ok=False, detail="write_rom rejected: confirmed=True required")
        payload = bytes(image)
        if len(payload) != ROM_SIZE:
            return FlashResult(
                ok=False,
                detail=f"image size {len(payload)} != expected {ROM_SIZE}",
            )
        with self._lock:
            if on_progress is not None:
                on_progress(ROM_SIZE // 2, ROM_SIZE)
                on_progress(ROM_SIZE, ROM_SIZE)
            self._persist_ecu_bytes(payload, mode="full")
            self.last_ecu_identity = self._build_identity(payload)
            return FlashResult(
                ok=True,
                bytes_transferred=ROM_SIZE,
                sha256=sha256_hex(payload),
                detail="E2E synthetic full write complete.",
            )

    def write_blocks(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection
        if not confirmed:
            return FlashResult(ok=False, detail="write_blocks rejected: confirmed=True required")
        payload = bytes(image)
        if len(payload) != ROM_SIZE:
            return FlashResult(
                ok=False,
                detail=f"image size {len(payload)} != expected {ROM_SIZE}",
            )
        block_list = tuple(sorted({int(b) for b in blocks}))
        if not block_list:
            return FlashResult(ok=False, detail="write_blocks rejected: block list is empty")
        if any(b < 0 or b >= len(_ERASE_BLOCKS) for b in block_list):
            return FlashResult(
                ok=False,
                detail=f"write_blocks rejected: out-of-range block index in {block_list!r}",
            )
        with self._lock:
            mem = self._load_ecu_bytes()
            written = 0
            for blk in block_list:
                start, end = _ERASE_BLOCKS[blk]
                mem[start:end] = payload[start:end]
                written += end - start
                if on_progress is not None:
                    on_progress(end, ROM_SIZE)
            updated = bytes(mem)
            self._persist_ecu_bytes(updated, mode="block", blocks=block_list)
            self.last_ecu_identity = self._build_identity(updated)
            return FlashResult(
                ok=True,
                bytes_transferred=written,
                sha256=sha256_hex(updated),
                detail=f"E2E synthetic block write complete ({len(block_list)} block(s)).",
            )

    def verify_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection
        with self._lock:
            mem = bytes(self._load_ecu_bytes())
            self.last_ecu_identity = self._build_identity(mem)
            if on_progress is not None:
                on_progress(len(mem), len(mem))
            ecu_sha = sha256_hex(mem)
            if mem == bytes(image):
                return FlashResult(
                    ok=True,
                    bytes_transferred=len(mem),
                    sha256=ecu_sha,
                    detail=f"Verified SHA-256 {ecu_sha[:12]}.",
                )
            img_sha = sha256_hex(image)
            return FlashResult(
                ok=False,
                bytes_transferred=len(mem),
                sha256=ecu_sha,
                detail=f"SHA-256 mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
            )

    def recover_ecu(
        self,
        connection: Any,  # noqa: ANN401
        backup_image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        del connection
        if not confirmed:
            return FlashResult(ok=False, detail="recover_ecu rejected: confirmed=True required")
        payload = bytes(backup_image)
        if len(payload) != ROM_SIZE:
            return FlashResult(
                ok=False,
                detail=f"backup size {len(payload)} != expected {ROM_SIZE}",
            )
        with self._lock:
            if on_progress is not None:
                on_progress(ROM_SIZE, ROM_SIZE)
            self._persist_ecu_bytes(payload, mode="recovery")
            self.last_ecu_identity = self._build_identity(payload)
            return FlashResult(
                ok=True,
                bytes_transferred=ROM_SIZE,
                sha256=sha256_hex(payload),
                detail="E2E synthetic ECU recovery complete.",
            )

    def evaluate_write_constraints(
        self,
        image: bytes,
        *,
        reference_image: bytes | None = None,
        resolution: Any = None,  # noqa: ANN401
        rom_definition: Any = None,  # noqa: ANN401
    ) -> FlashWriteConstraints:
        del resolution, rom_definition
        if is_cal_window_occupied(image) or (
            reference_image is not None and is_cal_window_occupied(reference_image)
        ):
            return FlashWriteConstraints(
                requires_full_write=True,
                full_write_reason=_CAL_FULL_WRITE_REASON,
                cal_only_blocked_windows=(_CAL_BLOCKED_WINDOW,),
                flash_command_hint="Full Write",
            )
        if is_superseded_image(image):
            return FlashWriteConstraints(
                requires_full_write=True,
                full_write_reason=_SUPERSEDED_FULL_WRITE_REASON,
                flash_command_hint="Full Write",
            )
        return FlashWriteConstraints(requires_full_write=False)


__all__ = [
    "FLASH_ECU_PATH_ENV",
    "FLASH_PROVIDER_ID",
    "E2ERomBuilderFlashProvider",
]
