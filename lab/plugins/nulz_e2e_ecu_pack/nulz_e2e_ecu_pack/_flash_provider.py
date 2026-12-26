"""Target-qualified UDS flasher provider with Serial EEPROM and reboot support."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.plugins.flashers.uds_flash import UdsFlashConfig, UdsFlashProvider
from nulz_studio_sdk import FlashAbortedError, FlashCapabilities, FlashResult

if TYPE_CHECKING:
    from collections.abc import Callable

E2E_ROM_ID = "E2E_SYNTH_8K"
E2E_ROM_SIZE = 0x2000
E2E_SEED_KEY_XOR = 0xA5
E2E_EEPROM_BASE_ADDRESS = 0x00100000
E2E_EEPROM_SIZE = 256
E2E_EEPROM_READ_CHUNK = 64
E2E_EEPROM_PAGE_SIZE = 32

_UDS_SID_ECU_RESET = 0x11
_UDS_SID_READ_MEM = 0x23
_UDS_SID_WRITE_MEM = 0x3D
_UDS_ALFID_4ADDR_1LEN = 0x14


def _e2e_seed_key(seed: bytes) -> bytes:
    return bytes(b ^ E2E_SEED_KEY_XOR for b in seed)


def _check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise FlashAbortedError("EEPROM operation cancelled")


def _emit_status(
    done: int,
    total: int,
    message: str,
    *,
    on_status: Callable[[int, int, str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    if on_status is not None:
        on_status(done, total, message)
    elif on_progress is not None:
        on_progress(done, total)


def _write_new_backup(backup_path: Path, data: bytes) -> None:
    if backup_path.exists() or backup_path.is_symlink():
        raise FileExistsError(f"EEPROM backup path already exists: {backup_path}")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with backup_path.open("xb") as fh:
        fh.write(data)


class E2EUdsFlashProvider(UdsFlashProvider):
    """Target-qualified UDS flasher bound to the 8 KiB VirtualECU ROM and 256 B EEPROM."""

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
            supports_eeprom=True,
            eeprom_size=E2E_EEPROM_SIZE,
            eeprom_description="256 B VirtualECU Serial EEPROM",
            supports_reboot=True,
            notes="Target-qualified VirtualECU UDS 0x27/0x34/0x36/0x37 flasher.",
        )

    def _read_eeprom_chunks(
        self,
        client: Any,  # noqa: ANN401
        *,
        on_status: Callable[[int, int, str], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        label: str = "Reading EEPROM",
    ) -> bytes:
        buf = bytearray()
        for off in range(0, E2E_EEPROM_SIZE, E2E_EEPROM_READ_CHUNK):
            _check_cancel(cancel_check)
            size = min(E2E_EEPROM_READ_CHUNK, E2E_EEPROM_SIZE - off)
            addr = E2E_EEPROM_BASE_ADDRESS + off
            req = (
                bytes((_UDS_SID_READ_MEM, _UDS_ALFID_4ADDR_1LEN))
                + addr.to_bytes(4, "big")
                + bytes((size,))
            )
            resp = client.request(req, timeout_s=self.config.timeout_s)
            if len(resp) != 1 + size or resp[0] != (_UDS_SID_READ_MEM + 0x40):
                raise RuntimeError(f"UDS 0x23 EEPROM read failed at 0x{addr:08X}: {resp.hex()}")
            buf.extend(resp[1:])
            _emit_status(
                len(buf),
                E2E_EEPROM_SIZE,
                f"{label} {len(buf)}/{E2E_EEPROM_SIZE} B",
                on_status=on_status,
                on_progress=on_progress,
            )
        return bytes(buf)

    def _write_eeprom_page(self, client: Any, addr: int, page: bytes) -> None:  # noqa: ANN401
        req = (
            bytes((_UDS_SID_WRITE_MEM, _UDS_ALFID_4ADDR_1LEN))
            + addr.to_bytes(4, "big")
            + bytes((len(page),))
            + page
        )
        resp = client.request(req, timeout_s=self.config.timeout_s)
        if not resp or resp[0] != (_UDS_SID_WRITE_MEM + 0x40):
            raise RuntimeError(f"UDS 0x3D EEPROM write failed at 0x{addr:08X}: {resp.hex()}")

    def _send_ecu_reset(self, client: Any) -> None:  # noqa: ANN401
        resp = client.request(bytes((_UDS_SID_ECU_RESET, 0x01)), timeout_s=self.config.timeout_s)
        if resp != bytes((_UDS_SID_ECU_RESET + 0x40, 0x01)):
            raise RuntimeError(f"UDS 0x11 ECU reset rejected: {resp.hex()}")

    def read_eeprom(
        self,
        connection: Any,  # noqa: ANN401
        *,
        on_status: Callable[[int, int, str], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bytes:
        client = self._client(connection)
        self._enter_session(client, 0x03)
        return self._read_eeprom_chunks(
            client,
            on_status=on_status,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )

    @staticmethod
    def _validate_write_eeprom_args(
        payload: bytes,
        *,
        confirmed: bool,
        backup_path: Path | str | None,
    ) -> tuple[Path | None, FlashResult | None]:
        if not confirmed:
            return None, FlashResult(
                ok=False, detail="EEPROM write rejected: confirmed=True required"
            )
        if len(payload) != E2E_EEPROM_SIZE:
            return None, FlashResult(
                ok=False,
                detail=f"EEPROM image must be {E2E_EEPROM_SIZE} bytes, got {len(payload)}",
            )
        if backup_path is None:
            return None, FlashResult(
                ok=False, detail="EEPROM write rejected: backup_path is required"
            )
        bkp = Path(backup_path)
        if bkp.exists() or bkp.is_symlink():
            return None, FlashResult(ok=False, detail=f"EEPROM backup path already exists: {bkp}")
        return bkp, None

    def _write_eeprom_pages(  # noqa: PLR0913
        self,
        client: Any,  # noqa: ANN401
        payload: bytes,
        current: bytes,
        *,
        only_changed_pages: bool,
        on_status: Callable[[int, int, str], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> tuple[int, int]:
        pages_written = 0
        bytes_written = 0
        for off in range(0, E2E_EEPROM_SIZE, E2E_EEPROM_PAGE_SIZE):
            _check_cancel(cancel_check)
            end = min(E2E_EEPROM_SIZE, off + E2E_EEPROM_PAGE_SIZE)
            page = payload[off:end]
            if only_changed_pages and page == current[off:end]:
                continue
            self._write_eeprom_page(client, E2E_EEPROM_BASE_ADDRESS + off, page)
            pages_written += 1
            bytes_written += len(page)
            _emit_status(
                end,
                E2E_EEPROM_SIZE,
                f"Writing EEPROM page {off // E2E_EEPROM_PAGE_SIZE + 1}",
                on_status=on_status,
            )
        return pages_written, bytes_written

    def write_eeprom(  # noqa: PLR0913
        self,
        connection: Any,  # noqa: ANN401
        image: bytes | bytearray,
        *,
        confirmed: bool = False,
        backup_path: Path | str | None = None,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        on_status: Callable[[int, int, str], None] | None = None,
        on_stage: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> FlashResult:
        payload = bytes(image)
        bkp, err_result = self._validate_write_eeprom_args(
            payload, confirmed=confirmed, backup_path=backup_path
        )
        if err_result is not None or bkp is None:
            return err_result or FlashResult(ok=False, detail="Invalid EEPROM write arguments.")

        client = self._client(connection)
        if on_stage is not None:
            on_stage("preflight")
        _check_cancel(cancel_check)
        self._enter_session(client, 0x02)
        self._security_unlock(client)

        if on_stage is not None:
            on_stage("backup")
        current = self._read_eeprom_chunks(
            client,
            on_status=on_status,
            cancel_check=cancel_check,
            label="Backing up EEPROM",
        )
        _write_new_backup(bkp, current)

        if on_stage is not None:
            on_stage("writing")
        pages_written, bytes_written = self._write_eeprom_pages(
            client,
            payload,
            current,
            only_changed_pages=only_changed_pages,
            on_status=on_status,
            cancel_check=cancel_check,
        )

        if on_stage is not None:
            on_stage("verifying")
        verify_bytes = self._read_eeprom_chunks(
            client,
            on_status=on_status,
            cancel_check=cancel_check,
            label="Verifying EEPROM",
        )
        if verify_bytes != payload:
            return FlashResult(
                ok=False,
                bytes_transferred=bytes_written,
                detail="EEPROM readback verification mismatch.",
            )
        if auto_reboot:
            self._send_ecu_reset(client)
        sha = hashlib.sha256(payload).hexdigest()
        return FlashResult(
            ok=True,
            bytes_transferred=bytes_written,
            sha256=sha,
            detail=f"EEPROM write complete: {pages_written} page(s) updated and verified.",
        )

    def reboot_ecu(self, connection: Any) -> FlashResult:  # noqa: ANN401
        client = self._client(connection)
        self._send_ecu_reset(client)
        return FlashResult(ok=True, detail="ECU rebooted into application mode.")
