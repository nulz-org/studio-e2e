"""Toolkit-free Plugin API v1.0 injector for stubbed gs_usb, sm2, and serial-kline drivers."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import PluginManifest

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

PLUGIN_ID = "nulz.e2e.hw_stubs"
PLUGIN_NAME = "nulz E2E Hardware Transport Stubs"
PLUGIN_VERSION = "0.1.0"
PLUGIN_API_VERSION = "1.0"
CONFIG_ENV_VAR = "NULZ_E2E_HW_STUBS_CONFIG"
ECU_ADDR_ENV_VAR = "NULZ_E2E_VIRTUAL_ECU_ADDR"
_DEFAULT_PROVIDERS: tuple[str, ...] = ("gs_usb", "sm2", "serial-kline")


def _ensure_repo_root_on_path() -> None:
    repo_root = str(Path(__file__).resolve().parents[4])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def _parse_host_port(raw_addr: str) -> tuple[str, int]:
    text = raw_addr.strip()
    host, sep, port_str = text.rpartition(":")
    if not sep or not host or not port_str:
        raise ValueError(f"invalid VirtualECU address {raw_addr!r}; expected host:port")
    return host.strip("[]"), int(port_str)


def _load_config(config_path: Path) -> dict[str, Any]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"hw stubs config must be a JSON object: {config_path}")
    return raw


class _VirtualKlineSerial:
    """Minimal pyserial-compatible single-wire K-Line adapter backed by VirtualEcuKlineLink."""

    def __init__(self, ecu_addr: str, baudrate: int, timeout: float) -> None:
        _ensure_repo_root_on_path()
        client_mod = importlib.import_module("lab.virtual_ecu.client")
        host, port = _parse_host_port(ecu_addr)
        self._link: Any = client_mod.VirtualEcuKlineLink(host, port, timeout_s=max(2.0, timeout))
        self._rx = bytearray()
        self.baudrate = int(baudrate)
        self.timeout = float(timeout)
        self.parity = "N"

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        if not raw:
            return 0
        # Simulate single-wire K-Line echo before appending the ECU reply bytes.
        self._rx.extend(raw)
        self._link.write_bytes(raw)
        self._rx.extend(self._link.read_bytes(65536))
        return len(raw)

    def read(self, size: int = 1) -> bytes:
        n = max(0, int(size))
        chunk = bytes(self._rx[:n])
        del self._rx[:n]
        return chunk

    def flush(self) -> None:
        return None

    def reset_input_buffer(self) -> None:
        self._rx.clear()
        self._link.flush()

    def reset_output_buffer(self) -> None:
        return None

    def close(self) -> None:
        self._link.close()


def _try_import(module_name: str) -> Any | None:  # noqa: ANN401
    try:
        return importlib.import_module(module_name)
    except (ImportError, OSError):
        return None


def _build_gs_usb_provider(ecu_addr: str, options: Mapping[str, Any]) -> Any | None:  # noqa: ANN401
    if not ecu_addr or _try_import("nulz_gsusb") is None:
        return None
    gs_mod = importlib.import_module("nulz.transport.gs_usb")
    if not gs_mod.has_nulz_gsusb():
        return None
    _ensure_repo_root_on_path()
    stub_mod = importlib.import_module("lab.usb_stubs.gs_usb_stub")
    enable_hw_isotp = bool(options.get("enable_hw_isotp", True))

    def _bus_factory(**kwargs: Any) -> Any:  # noqa: ANN401
        dev = stub_mod.VirtualGsUsbDevice(ecu_addr=ecu_addr, enable_hw_isotp=enable_hw_isotp)
        return gs_mod.NativeGsUsbBus(device=dev, release_fn=dev.close, **kwargs)

    return gs_mod.GsUsbTransport(discover_fn=tuple, bus_factory=_bus_factory)


def _build_sm2_provider(ecu_addr: str, options: Mapping[str, Any]) -> Any | None:  # noqa: ANN401
    del options
    sm2_driver = _try_import("nulz_sm2")
    if not ecu_addr or sm2_driver is None:
        return None
    sm2_mod = importlib.import_module("nulz.transport.sm2")
    _ensure_repo_root_on_path()
    stub_mod = importlib.import_module("lab.usb_stubs.sm2_stub")

    def _device_factory(open_kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
        del open_kwargs
        dev = stub_mod.VirtualSm2UsbDevice(ecu_addr=ecu_addr)
        usb_tx = sm2_driver.Sm2UsbTransport(
            dev,
            chunk_size=dev.chunk_size,
            owns_device=True,
            close_device=dev.close,
        )
        return sm2_driver.Sm2Device(usb_tx, auto_init=True)

    return sm2_mod.Sm2Transport(discover_fn=tuple, device_factory=_device_factory)


def _build_serial_kline_provider(ecu_addr: str, options: Mapping[str, Any]) -> Any | None:  # noqa: ANN401
    if _try_import("serial") is None:
        return None
    sk_mod = importlib.import_module("nulz.transport.serial_kline")
    raw_port = str(options.get("port") or "").strip()
    if raw_port:
        return sk_mod.SerialKlineTransport(port_lister=lambda: [(raw_port, "E2E PTY K-Line")])
    if not ecu_addr:
        return None

    def _serial_factory(port: str, baudrate: int, timeout: float) -> _VirtualKlineSerial:
        del port
        return _VirtualKlineSerial(ecu_addr, baudrate, timeout)

    return sk_mod.SerialKlineTransport(
        serial_factory=_serial_factory,
        port_lister=lambda: [("virtual-kline", "VirtualECU K-Line")],
    )


_BUILDERS: dict[str, Callable[[str, Mapping[str, Any]], Any | None]] = {
    "gs_usb": _build_gs_usb_provider,
    "sm2": _build_sm2_provider,
    "serial-kline": _build_serial_kline_provider,
}


def _resolve_transport_registry(ctx: Any) -> Any | None:  # noqa: ANN401
    window = getattr(ctx, "window", None)
    controller = getattr(window, "controller", None)
    if controller is None:
        return None
    registry = getattr(controller, "transport_registry", None)
    if registry is not None:
        return registry
    host = getattr(controller, "plugin_host", None)
    return getattr(host, "transports", None)


def _register_cleanup_hooks(
    ctx: Any,  # noqa: ANN401
    cleanup: Callable[[], None],
) -> None:
    reg_shutdown = getattr(ctx, "register_shutdown_listener", None)
    if callable(reg_shutdown):
        reg_shutdown(cleanup)
    add_cleanup = getattr(ctx, "add_cleanup", None)
    if callable(add_cleanup):
        add_cleanup(cleanup)


def _build_stub_providers(cfg: Mapping[str, Any]) -> list[tuple[str, Any]]:
    ecu_addr = str(cfg.get("ecu_addr") or os.environ.get(ECU_ADDR_ENV_VAR, "")).strip()
    raw_providers = cfg.get("providers")
    if isinstance(raw_providers, list):
        requested = [str(item).strip().lower() for item in raw_providers if str(item).strip()]
    else:
        requested = list(_DEFAULT_PROVIDERS)

    built: list[tuple[str, Any]] = []
    for pid in requested:
        builder = _BUILDERS.get(pid)
        if builder is None:
            continue
        opt_key = pid.replace("-", "_")
        raw_opts = cfg.get(opt_key)
        if not isinstance(raw_opts, dict):
            raw_opts = cfg.get(pid)
        opts: Mapping[str, Any] = raw_opts if isinstance(raw_opts, dict) else {}
        provider = builder(ecu_addr, opts)
        if provider is not None:
            built.append((pid, provider))
    return built


def _restore_transports(
    registry: Any,  # noqa: ANN401
    originals: list[tuple[str, Any | None]],
) -> None:
    for pid, prev in reversed(originals):
        with contextlib.suppress(Exception):
            if prev is not None:
                registry.register(prev)
            else:
                registry.unregister(pid)


def _install_stubs(
    registry: Any,  # noqa: ANN401
    stubs: list[tuple[str, Any]],
) -> list[tuple[str, Any | None]]:
    originals: list[tuple[str, Any | None]] = []
    for pid, provider in stubs:
        prev: Any | None = None
        with contextlib.suppress(KeyError):
            prev = registry.get(pid)
        registry.register(provider)
        originals.append((pid, prev))
    return originals


def _detach_shutdown_listener(window: Any, cleanup: Callable[[], None]) -> None:  # noqa: ANN401
    unreg_shutdown = getattr(window, "unregister_shutdown_listener", None)
    if callable(unreg_shutdown):
        with contextlib.suppress(RuntimeError):
            unreg_shutdown(cleanup)


class E2EHwStubsPlugin:
    """External opt-in plugin replacing hardware transports with VirtualECU-backed stubs."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description=(
            "Toolkit-free gs_usb, sm2, and serial-kline hardware stub injector for E2E testing."
        ),
        default_enabled=False,
    )

    def __init__(self) -> None:
        self._cleanup: Callable[[], None] | None = None

    def register_core(self, ctx: object) -> None:
        """No-op core hook keeping plugin loading strictly toolkit-free."""
        del ctx

    def register_ui(self, ctx: Any) -> None:  # noqa: ANN401
        """Replace configured hardware transports when ``NULZ_E2E_HW_STUBS_CONFIG`` is set."""
        if self._cleanup is not None:
            self._cleanup()
        raw_cfg = os.environ.get(CONFIG_ENV_VAR, "").strip()
        cfg_path = Path(raw_cfg) if raw_cfg else None
        if cfg_path is None or not cfg_path.is_file():
            return
        registry = _resolve_transport_registry(ctx)
        if registry is None:
            return

        stubs = _build_stub_providers(_load_config(cfg_path))
        if not stubs:
            return
        originals = _install_stubs(registry, stubs)
        cleaned = False
        window = getattr(ctx, "window", None)

        def _cleanup() -> None:
            nonlocal cleaned
            if cleaned:
                return
            cleaned = True
            if self._cleanup is _cleanup:
                self._cleanup = None
            _detach_shutdown_listener(window, _cleanup)
            _restore_transports(registry, originals)

        self._cleanup = _cleanup
        _register_cleanup_hooks(ctx, _cleanup)


def create_plugin() -> E2EHwStubsPlugin:
    """PluginHost entrypoint factory."""
    return E2EHwStubsPlugin()
