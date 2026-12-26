from __future__ import annotations

import ctypes
import logging
import weakref

import pytest
from PyQt5 import sip
from PyQt5.QtCore import QEvent, Qt
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QWidget

from gui.fluent_theme import theme_change_notifier
from gui.window_backdrop import (
    DwmBackdropBackend,
    WindowBackdropController,
    existing_window_handle,
    supports_desktop_acrylic,
    typed_dwm_setter,
)


class _RestoreEvent(QEvent):
    """Qt5 exposes QWindowStateChangeEvent only for delivered native events."""

    def __init__(self):
        super().__init__(QEvent.WindowStateChange)

    def oldState(self):
        return Qt.WindowMinimized


@pytest.mark.parametrize(
    "platform,build,expected",
    [("win32", 26100, True), ("win32", 26300, True),
     ("win32", 26099, False), ("win32", 19045, False),
     ("linux", 26100, False), ("darwin", 26300, False)],
)
def test_acrylic_support_requires_public_alpha_api(platform, build, expected):
    assert supports_desktop_acrylic(platform, build) is expected


def test_suspension_preserves_requested_preference(qapp, monkeypatch):
    window = QWidget()
    backend = StubBackend()
    monkeypatch.setattr("gui.window_backdrop.existing_window_handle", lambda window: 123)
    controller = WindowBackdropController(window, backend=backend)
    controller.set_requested_enabled(True)
    assert controller.is_active
    controller.set_suspended(True)
    assert controller.requested_enabled and not controller.is_active
    assert "暂时停用" in controller.status_text
    controller.set_requested_enabled(False)
    controller.set_requested_enabled(True)
    assert controller.requested_enabled and not controller.is_active
    controller.set_suspended(False)
    assert controller.requested_enabled and controller.is_active


def _recording_setter(calls):
    def setter(hwnd, attribute, payload, size):
        value = ctypes.cast(payload, ctypes.POINTER(ctypes.c_int)).contents.value
        calls.append((hwnd.value, attribute.value, value, size.value))
        return 0
    return setter


def test_backend_preserves_x64_handle_and_disables_both_native_attributes():
    calls = []
    hwnd = 0x123456789ABC
    backend = DwmBackdropBackend(
        setter=_recording_setter(calls), platform="win32", build=26100,
    )
    backend.enable(hwnd, True)
    backend.disable(hwnd)
    assert calls == [
        (hwnd, 39, 1, 4), (hwnd, 38, 3, 4), (hwnd, 20, 1, 4),
        (hwnd, 38, 1, 4), (hwnd, 39, 0, 4),
    ]


@pytest.mark.parametrize("failed_attribute", [39, 38])
def test_backend_failed_enable_rolls_back_to_opaque(failed_attribute):
    calls = []

    def setter(hwnd, attribute, payload, size):
        value = ctypes.cast(payload, ctypes.POINTER(ctypes.c_int)).contents.value
        calls.append((attribute.value, value))
        enabling = (attribute.value, value) in {(39, 1), (38, 3)}
        return -2147024809 if attribute.value == failed_attribute and enabling else 0

    backend = DwmBackdropBackend(setter=setter, platform="win32", build=26100)
    with pytest.raises(OSError, match="DwmSetWindowAttribute"):
        backend.enable(111, False)
    assert calls[-2:] == [(38, 1), (39, 0)]
    assert (20, 0) not in calls


def test_backend_still_clears_alpha_when_backdrop_disable_fails():
    calls = []

    def setter(hwnd, attribute, payload, size):
        calls.append(attribute.value)
        return -1 if attribute.value == 38 else 0

    backend = DwmBackdropBackend(setter=setter, platform="win32", build=26100)
    with pytest.raises(OSError):
        backend.disable(111)
    assert calls == [38, 39]


def test_typed_setter_declares_pointer_sized_hwnd_and_hresult():
    class Api:
        pass

    api = Api()
    api.DwmSetWindowAttribute = lambda *args: 0
    setter = typed_dwm_setter(api)
    assert setter.argtypes == [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    assert setter.restype is ctypes.c_long
    assert ctypes.sizeof(setter.argtypes[0]) == ctypes.sizeof(ctypes.c_void_p)


class StubBackend:
    supported = True

    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []
        self.observe_disable = None

    def enable(self, hwnd, dark):
        self.calls.append(("enable", hwnd, dark))
        if self.fail:
            raise OSError("injected DWM failure")

    def disable(self, hwnd):
        if self.observe_disable is not None:
            self.observe_disable()
        self.calls.append(("disable", hwnd))

    def set_dark(self, hwnd, dark):
        self.calls.append(("dark", hwnd, dark))


class HandleProbe(QWidget):
    """Expose a fake HWND without creating or showing a native window."""

    def __init__(self):
        super().__init__()
        self.handle = 101
        self.painted_active_states = []

    def effectiveWinId(self):
        return self.handle

    def winId(self):
        raise AssertionError("controller must not create HWNDs synchronously")

    def repaint(self):
        self.painted_active_states.append(bool(self.property("_vrfAcrylicActive")))


def test_existing_window_handle_does_not_create_real_native_window(qtbot):
    window = QWidget()
    qtbot.addWidget(window)
    original_flags = window.windowFlags()
    assert not window.testAttribute(Qt.WA_WState_Created)
    assert existing_window_handle(window) == 0
    assert not window.testAttribute(Qt.WA_WState_Created)
    assert window.windowFlags() == original_flags


def test_controller_toggle_restores_opaque_paint_before_native_disable(qtbot):
    window = HandleProbe()
    qtbot.addWidget(window)
    original_flags = window.windowFlags()
    backend = StubBackend()
    controller = WindowBackdropController(window, backend=backend)
    controller.prepare()
    assert window.windowFlags() == original_flags
    assert window.testAttribute(Qt.WA_TranslucentBackground)
    changes = QSignalSpy(controller.activeChanged)
    controller.set_requested_enabled(True)
    assert controller.is_active and controller.requested_enabled
    def require_opaque_paint():
        assert window.painted_active_states and window.painted_active_states[-1] is False

    backend.observe_disable = require_opaque_paint
    controller.set_requested_enabled(False)
    assert not controller.is_active and not controller.requested_enabled
    assert list(changes) == [[True], [False]]
    controller.set_requested_enabled(False)
    assert list(changes) == [[True], [False]]
    assert window.testAttribute(Qt.WA_TranslucentBackground)


def test_failed_controller_preserves_preference_without_theme_retry(qtbot, caplog):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend(fail=True)
    controller = WindowBackdropController(window, backend=backend)
    with caplog.at_level(logging.WARNING, logger="gui.window_backdrop"):
        controller.set_requested_enabled(True)
        controller._on_theme_changed()
        controller._on_theme_changed()
    assert controller.requested_enabled and not controller.is_active
    assert "纯色" in controller.status_text
    assert len(backend.calls) == 1
    assert len([record for record in caplog.records if record.name == "gui.window_backdrop"]) == 1
    backend.fail = False
    controller.set_requested_enabled(False)
    controller.set_requested_enabled(True)
    assert controller.is_active


def test_unsupported_controller_keeps_switchable_preference_and_opaque(qtbot):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend()
    backend.supported = False
    controller = WindowBackdropController(window, backend=backend)
    controller.prepare()
    controller.set_requested_enabled(True)
    assert controller.requested_enabled and not controller.is_active
    assert not window.testAttribute(Qt.WA_TranslucentBackground)
    assert "不支持" in controller.status_text
    assert backend.calls == []
    controller.set_requested_enabled(False)
    assert not controller.requested_enabled


def test_winid_change_queues_reapply_without_recursive_winid(qtbot):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend()
    controller = WindowBackdropController(window, backend=backend)
    controller.set_requested_enabled(True)
    window.handle = 202
    controller.eventFilter(window, QEvent(QEvent.WinIdChange))
    controller.eventFilter(window, QEvent(QEvent.WinIdChange))
    assert len(backend.calls) == 1
    assert controller._timer.isActive()
    assert not controller.is_active
    # No event-loop timing is involved: exercise the queued slot explicitly.
    controller._timer.stop()
    controller._apply_queued()
    assert backend.calls[-1][1] == 202
    assert controller.is_active


def test_show_restore_and_same_handle_keep_active_material_without_reapply(qtbot):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend()
    controller = WindowBackdropController(window, backend=backend)
    controller.set_requested_enabled(True)
    active_changes = QSignalSpy(controller.activeChanged)
    state_changes = QSignalSpy(controller.stateChanged)
    calls = list(backend.calls)

    # Synthetic events keep this state-machine check independent of actual
    # native-window exposure and the desktop compositor's timing.
    for _ in range(2):
        controller.eventFilter(window, QEvent(QEvent.Show))
        controller.eventFilter(window, _RestoreEvent())
        controller.eventFilter(window, QEvent(QEvent.WinIdChange))
        controller.set_requested_enabled(True)
    assert not controller._timer.isActive()
    controller._apply_queued()  # An already queued event must be idempotent too.

    assert controller.is_active
    assert window.property("_vrfAcrylicActive") is True
    assert backend.calls == calls
    assert list(active_changes) == list(state_changes) == []
    assert window.painted_active_states == []


def test_show_does_not_retry_a_failed_material_until_request_changes(qtbot):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend(fail=True)
    controller = WindowBackdropController(window, backend=backend)
    controller.set_requested_enabled(True)
    states = QSignalSpy(controller.stateChanged)
    backend.fail = False

    controller.eventFilter(window, QEvent(QEvent.Show))
    controller.eventFilter(window, _RestoreEvent())
    controller.set_requested_enabled(True)
    assert not controller._timer.isActive()
    assert not controller.is_active
    assert len(backend.calls) == 1
    assert list(states) == []

    controller.set_requested_enabled(False)
    controller.set_requested_enabled(True)
    assert controller.is_active
    assert len(backend.calls) == 2


def test_native_dark_attribute_only_changes_when_theme_darkness_changes(qtbot, monkeypatch):
    window = HandleProbe()
    qtbot.addWidget(window)
    backend = StubBackend()
    dark = [False]
    monkeypatch.setattr("gui.window_backdrop.isDarkTheme", lambda: dark[0])
    controller = WindowBackdropController(window, backend=backend)
    controller.set_requested_enabled(True)
    controller._on_theme_changed()
    controller._on_theme_changed()
    assert backend.calls == [("enable", 101, False)]

    dark[0] = True
    controller._on_theme_changed()
    controller._on_theme_changed()
    assert backend.calls == [("enable", 101, False), ("dark", 101, True)]
    assert controller.is_active


def test_window_destruction_disconnects_controller_and_owned_timer(qapp):
    notifier = theme_change_notifier()
    receiver_count = notifier.receivers(notifier.theme_changed)
    window = HandleProbe()
    controller = WindowBackdropController(window, backend=StubBackend())
    controller_ref = weakref.ref(controller)
    timer = controller._timer
    assert notifier.receivers(notifier.theme_changed) == receiver_count + 1
    sip.delete(window)
    assert sip.isdeleted(controller_ref())
    assert sip.isdeleted(timer)
    assert notifier.receivers(notifier.theme_changed) == receiver_count
