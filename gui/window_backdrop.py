"""Optional Desktop Acrylic for a standard Qt Windows title bar.

Windows 11 24H2 can compose Qt's premultiplied ARGB client background using
the public redirection-bitmap alpha attribute. Older systems stay opaque.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import weakref
from typing import Protocol

from PyQt5.QtCore import QEvent, QObject, QTimer, Qt, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QWidget
from qfluentwidgets import isDarkTheme

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMWA_REDIRECTIONBITMAP_ALPHA = 39
DWMSBT_NONE = 1
DWMSBT_TRANSIENTWINDOW = 3
WM_DWMCOMPOSITIONCHANGED = 0x031E
_LOGGER = logging.getLogger(__name__)


def supports_desktop_acrylic(platform: str, build: int) -> bool:
    """The public alpha-redirection API first shipped with Windows 11 24H2."""
    return platform == "win32" and build >= 26100


def windows_build() -> int:
    if sys.platform != "win32":
        return 0
    return int(sys.getwindowsversion().build)


def backdrop_tint(dark: bool, opacity: int = 50) -> QColor:
    color = QColor("#1b1c1e" if dark else "#f3f2ee")
    color.setAlpha(round(255 * opacity / 100))
    return color


def existing_window_handle(window: QWidget) -> int:
    """Read the nearest native handle without creating a native window."""
    handle = window.effectiveWinId()
    return int(handle) if handle else 0


def typed_dwm_setter(dwmapi):
    """Use a pointer-sized HWND and the Win32 HRESULT ABI, including on x64."""
    setter = dwmapi.DwmSetWindowAttribute
    setter.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    setter.restype = ctypes.c_long
    return setter


class BackdropBackend(Protocol):
    supported: bool

    def enable(self, hwnd: int, dark: bool) -> None: ...
    def disable(self, hwnd: int) -> None: ...
    def set_dark(self, hwnd: int, dark: bool) -> None: ...


class DwmBackdropBackend:
    """Public DWM calls; a supplied setter never loads or calls the real DLL."""

    def __init__(self, *, setter=None, platform: str | None = None, build: int | None = None):
        platform = sys.platform if platform is None else platform
        build = windows_build() if build is None else build
        self.supported = supports_desktop_acrylic(platform, build)
        self._setter = setter

    def _set(self, hwnd: int, attribute: int, value: int) -> None:
        if self._setter is None:
            self._setter = typed_dwm_setter(ctypes.WinDLL("dwmapi"))
        payload = ctypes.c_int(value)
        result = self._setter(
            ctypes.c_void_p(hwnd), ctypes.c_uint(attribute),
            ctypes.byref(payload), ctypes.c_uint(ctypes.sizeof(payload)),
        )
        # HRESULT is a signed 32-bit value even on Python builds where c_long
        # is wider; conversion also handles injected unsigned HRESULTs.
        if ctypes.c_int32(result).value < 0:
            raise OSError(f"DwmSetWindowAttribute({attribute}) failed: 0x{result & 0xffffffff:08X}")

    def enable(self, hwnd: int, dark: bool) -> None:
        if not self.supported:
            raise OSError("Desktop Acrylic requires Windows 11 24H2 or newer")
        try:
            self._set(hwnd, DWMWA_REDIRECTIONBITMAP_ALPHA, 1)
            self._set(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_TRANSIENTWINDOW)
            self.set_dark(hwnd, dark)
        except Exception as exc:
            try:
                self.disable(hwnd)
            except Exception as rollback_error:
                raise OSError(f"{exc}; rollback failed: {rollback_error}") from exc
            raise

    def disable(self, hwnd: int) -> None:
        # Attempt both attributes even if the first fails.
        error = None
        for attribute, value in (
            (DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_NONE),
            (DWMWA_REDIRECTIONBITMAP_ALPHA, 0),
        ):
            try:
                self._set(hwnd, attribute, value)
            except Exception as exc:
                error = error or exc
        if error is not None:
            raise error

    def set_dark(self, hwnd: int, dark: bool) -> None:
        self._set(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, int(dark))


class WindowBackdropController(QObject):
    """Own native backdrop state without owning the window through a closure."""

    activeChanged = pyqtSignal(bool)
    stateChanged = pyqtSignal()

    def __init__(self, window: QWidget, *, backend: BackdropBackend | None = None):
        super().__init__(window)
        self._window_ref = weakref.ref(window)
        self._backend = backend if backend is not None else DwmBackdropBackend()
        self._requested = False
        self._suspended = False
        self._active = False
        self._hwnd = 0
        self._failed = False
        self._failure_logged = False
        self._prepared = False
        self._applied_dark = None
        self._last_state = self._state_signature()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._apply_queued)
        window.setProperty("_vrfAcrylicActive", False)
        window.installEventFilter(self)
        from gui.fluent_theme import theme_change_notifier
        theme_change_notifier().theme_changed.connect(self._on_theme_changed)

    def prepare(self) -> None:
        """Call once before the main window's first native handle is created."""
        if self._prepared:
            return
        self._prepared = True
        window = self._window_ref()
        if window is not None and self._backend.supported:
            window.setAttribute(Qt.WA_TranslucentBackground, True)

    @property
    def requested_enabled(self) -> bool:
        return self._requested

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def status_text(self) -> str:
        if self._suspended:
            return "图片背景已生效，系统 Acrylic 暂时停用；关闭背景效果可恢复纯色。"
        if not self._backend.supported:
            return "当前系统不支持透明背景，使用纯色背景（需要 Windows 11 24H2 或更新版本）。"
        if self._failed:
            return "系统透明效果暂不可用，已使用纯色背景；可关闭后重新开启。"
        if self._requested and not self._active:
            return "窗口显示后应用透明背景。"
        return "透明背景已开启。" if self._active else "透明背景已关闭，使用纯色背景。"

    def set_suspended(self, suspended: bool) -> None:
        """Temporarily yield to an image without changing the saved request."""
        if self._suspended == bool(suspended):
            return
        self._suspended = bool(suspended)
        self._timer.stop()
        self._apply()
        self._emit_state_changed()

    def set_requested_enabled(self, enabled: bool) -> None:
        enabled = enabled if isinstance(enabled, bool) else False
        changed = self._requested != enabled
        self._requested = enabled
        if changed:
            self._failed = False
            self._failure_logged = False
        self._timer.stop()
        self._apply()
        self._emit_state_changed()

    def _state_signature(self) -> tuple:
        return (self._requested, self._suspended, self._backend.supported,
                self._failed, self._active)

    def _emit_state_changed(self) -> None:
        state = self._state_signature()
        if state != self._last_state:
            self._last_state = state
            self.stateChanged.emit()

    def _set_active(self, active: bool) -> None:
        if self._active == active:
            return
        self._active = active
        if not active:
            self._applied_dark = None
        window = self._window_ref()
        if window is not None:
            window.setProperty("_vrfAcrylicActive", active)
        self.activeChanged.emit(active)
        # Disabling needs the opaque fallback flushed before native alpha is
        # removed. Enabling can join Qt's next paint instead of blocking the UI
        # with a second synchronous repaint of the entire window.
        if window is not None:
            if active:
                window.update()
            else:
                window.repaint()

    def _record_failure(self, error: Exception) -> None:
        self._failed = True
        if not self._failure_logged:
            _LOGGER.warning("Desktop Acrylic unavailable; using opaque background: %s", error)
            self._failure_logged = True
        self._set_active(False)

    def _apply(self) -> None:
        window = self._window_ref()
        if window is None:
            return
        # effectiveWinId() is a const getter; winId() here would recursively
        # create a native window from inside WinIdChange delivery.
        hwnd = existing_window_handle(window)
        previous_hwnd = self._hwnd
        self._hwnd = hwnd
        if hwnd != previous_hwnd:
            self._set_active(False)
        if self._suspended or not self._requested or not self._backend.supported:
            was_active = self._active
            self._set_active(False)
            if was_active and previous_hwnd:
                try:
                    self._backend.disable(previous_hwnd)
                except Exception as exc:
                    self._record_failure(exc)
            return
        if not hwnd or self._failed:
            return
        # Show and restore keep the same HWND and DWM attributes. Cycling the
        # active property here would paint an opaque frame and cascade QSS twice.
        if self._active or window.isMinimized():
            return
        dark = isDarkTheme()
        try:
            self._backend.enable(hwnd, dark)
        except Exception as exc:
            self._record_failure(exc)
        else:
            self._applied_dark = dark
            self._set_active(True)

    def _queue_reapply(self) -> None:
        if (self._requested and not self._active and not self._suspended and self._backend.supported
                and not self._failed and not self._timer.isActive()):
            self._timer.start(0)

    @pyqtSlot()
    def _apply_queued(self) -> None:
        self._apply()
        self._emit_state_changed()

    @pyqtSlot()
    def _on_theme_changed(self) -> None:
        window = self._window_ref()
        if window is None:
            return
        dark = isDarkTheme()
        if self._active and self._hwnd and dark != self._applied_dark:
            try:
                self._backend.set_dark(self._hwnd, dark)
                self._applied_dark = dark
            except Exception as exc:
                self._record_failure(exc)
                try:
                    self._backend.disable(self._hwnd)
                except Exception as disable_error:
                    self._record_failure(disable_error)
                self._emit_state_changed()
        window.update()

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.WinIdChange:
            hwnd = existing_window_handle(watched)
            if hwnd != self._hwnd:
                self._hwnd = hwnd
                self._failed = False
                self._failure_logged = False
                self._set_active(False)
                self._queue_reapply()
        elif event.type() == QEvent.Show:
            self._queue_reapply()
        elif event.type() == QEvent.WindowStateChange:
            if event.oldState() & Qt.WindowMinimized and not watched.isMinimized():
                # Repaint the retained translucent backing store on restore;
                # never temporarily turn the material into an opaque surface.
                self._queue_reapply()
                watched.update()
        return super().eventFilter(watched, event)

    def handle_native_event(self, message) -> None:
        if sys.platform != "win32":
            return
        from ctypes.wintypes import MSG
        native_message = MSG.from_address(int(message))
        if native_message.message == WM_DWMCOMPOSITIONCHANGED:
            # A DWM restart invalidates the backdrop; clear alpha until the next
            # event-loop turn reestablishes both native attributes.
            self._set_active(False)
            if not self._failed:
                self._queue_reapply()
