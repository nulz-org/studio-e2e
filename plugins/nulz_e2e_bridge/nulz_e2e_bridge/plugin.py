"""Plugin API v1 entrypoint for the nulz E2E UI automation bridge.

This module stays strictly toolkit-free at import time so ``PluginHost.load_core()``
and ``verify_plugin_contract()`` succeed without PySide6 installed.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from nulz_studio_sdk import PluginManifest

from . import PLUGIN_API_VERSION, PLUGIN_ID, PLUGIN_NAME, PLUGIN_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QColorDialog, QFileDialog, QWidget

    class _PluginContext(Protocol):
        window: QWidget


@dataclass(frozen=True)
class _NonNativeDialogService:
    """Toolkit-free-at-import non-native DialogService over Qt file and color dialogs."""

    file_dialog_cls: type[QFileDialog]
    color_dialog_cls: type[QColorDialog]
    native: bool = False

    def open_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        return self.file_dialog_cls.getOpenFileName(
            parent,
            caption,
            start_dir,
            name_filter,
            options=self.file_dialog_cls.Option.DontUseNativeDialog,
        )

    def open_files(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[list[str], str]:
        return self.file_dialog_cls.getOpenFileNames(
            parent,
            caption,
            start_dir,
            name_filter,
            options=self.file_dialog_cls.Option.DontUseNativeDialog,
        )

    def save_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        return self.file_dialog_cls.getSaveFileName(
            parent,
            caption,
            start_dir,
            name_filter,
            options=self.file_dialog_cls.Option.DontUseNativeDialog,
        )

    def select_directory(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
    ) -> str:
        return self.file_dialog_cls.getExistingDirectory(
            parent,
            caption,
            start_dir,
            options=(
                self.file_dialog_cls.Option.ShowDirsOnly
                | self.file_dialog_cls.Option.DontUseNativeDialog
            ),
        )

    def pick_color(
        self,
        initial: QColor,
        parent: QWidget | None = None,
        title: str = "",
    ) -> QColor:
        return self.color_dialog_cls.getColor(
            initial,
            parent,
            title,
            options=self.color_dialog_cls.ColorDialogOption.DontUseNativeDialog,
        )


def _wrap_undo(undo_fn: Callable[..., object]) -> Callable[[], None]:
    def _undo() -> None:
        undo_fn()

    return _undo


def _install_non_native_dialogs(
    ctx: _PluginContext,
    window: QWidget,
    dialog_service: _NonNativeDialogService,
) -> tuple[Callable[[], None] | None, object | None, object | None]:
    ctx_override_fn = getattr(ctx, "override_services", None)
    win_override_fn = getattr(window, "override_services", None)
    if callable(ctx_override_fn) and callable(win_override_fn):
        undo_raw = ctx_override_fn(dialogs=dialog_service)
        return (_wrap_undo(undo_raw) if callable(undo_raw) else None), None, None
    if callable(win_override_fn):
        undo_raw = win_override_fn(dialogs=dialog_service)
        return (_wrap_undo(undo_raw) if callable(undo_raw) else None), None, None

    configure_services = getattr(window, "configure_services", None)
    current_services = getattr(window, "services", None)
    if (
        callable(configure_services)
        and current_services is not None
        and callable(getattr(current_services, "with_overrides", None))
    ):
        prev_dialogs = current_services.dialogs
        configure_services(current_services.with_overrides(dialogs=dialog_service))
        return None, prev_dialogs, dialog_service
    return None, None, None


def _restore_services(
    window: QWidget,
    undo_services: Callable[[], None] | None,
    prev_dialogs: object | None,
    applied_dialogs: object | None,
) -> None:
    if getattr(window, "closed", False):
        return
    if undo_services is not None:
        with contextlib.suppress(RuntimeError):
            undo_services()
        return
    if applied_dialogs is None:
        return
    cur_services = getattr(window, "services", None)
    restore_fn = getattr(window, "configure_services", None)
    if (
        callable(restore_fn)
        and cur_services is not None
        and getattr(cur_services, "dialogs", None) is applied_dialogs
        and callable(getattr(cur_services, "with_overrides", None))
    ):
        with contextlib.suppress(RuntimeError):
            restore_fn(cur_services.with_overrides(dialogs=prev_dialogs))


def _register_shutdown(ctx: _PluginContext, window: QWidget, cleanup: Callable[[], None]) -> None:
    ctx_reg_shutdown = getattr(ctx, "register_shutdown_listener", None)
    if callable(ctx_reg_shutdown):
        ctx_reg_shutdown(cleanup)
    else:
        win_reg_shutdown = getattr(window, "register_shutdown_listener", None)
        if callable(win_reg_shutdown):
            win_reg_shutdown(cleanup)
    add_cleanup = getattr(ctx, "add_cleanup", None)
    if callable(add_cleanup):
        add_cleanup(cleanup)


class E2EBridgePlugin:
    """External opt-in workbench plugin exposing a loopback JSON-RPC bridge."""

    manifest = PluginManifest(
        plugin_id=PLUGIN_ID,
        name=PLUGIN_NAME,
        version=PLUGIN_VERSION,
        api_version=PLUGIN_API_VERSION,
        description="Out-of-process JSON-RPC UI automation bridge for nulz studio E2E testing.",
        default_enabled=False,
        requires_restart_on_toggle=True,
    )

    def __init__(self) -> None:
        self._controller: Any | None = None
        self._cleanup: Callable[[], None] | None = None

    def register_core(self, ctx: object) -> None:
        """No-op core hook keeping core plugin loading strictly toolkit-free."""
        del ctx

    def register_ui(self, ctx: _PluginContext) -> None:
        """Enable non-native dialogs via DI/Qt attribute and start the loopback RPC server."""
        if self._cleanup is not None:
            self._cleanup()
        elif self._controller is not None:
            self._controller.stop()
            self._controller = None

        from PySide6.QtCore import QCoreApplication, Qt  # noqa: PLC0415
        from PySide6.QtWidgets import QColorDialog, QFileDialog  # noqa: PLC0415

        from .rpc_server import BridgeServerController  # noqa: PLC0415

        window = ctx.window
        prev_non_native = bool(
            QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
        )
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, on=True)

        undo_services: Callable[[], None] | None = None
        prev_dialogs: object | None = None
        applied_dialogs: object | None = None
        controller: BridgeServerController | None = None
        cleaned_up = False

        def _cleanup() -> None:
            nonlocal cleaned_up
            if cleaned_up:
                return
            cleaned_up = True
            if controller is not None:
                controller.stop()
                if self._controller is controller:
                    self._controller = None
            if self._cleanup is _cleanup:
                self._cleanup = None
            unreg_shutdown = getattr(window, "unregister_shutdown_listener", None)
            if callable(unreg_shutdown):
                with contextlib.suppress(RuntimeError):
                    unreg_shutdown(_cleanup)
            with contextlib.suppress(RuntimeError):
                QCoreApplication.setAttribute(
                    Qt.ApplicationAttribute.AA_DontUseNativeDialogs,
                    on=prev_non_native,
                )
            _restore_services(window, undo_services, prev_dialogs, applied_dialogs)

        self._cleanup = _cleanup

        try:
            non_native_dialogs = _NonNativeDialogService(
                file_dialog_cls=QFileDialog,
                color_dialog_cls=QColorDialog,
            )
            undo_services, prev_dialogs, applied_dialogs = _install_non_native_dialogs(
                ctx, window, non_native_dialogs
            )
            controller = BridgeServerController(window)
            self._controller = controller
            controller.start()
        except BaseException:
            _cleanup()
            raise

        _register_shutdown(ctx, window, _cleanup)


def create_plugin() -> E2EBridgePlugin:
    """PluginHost entrypoint factory."""
    return E2EBridgePlugin()
