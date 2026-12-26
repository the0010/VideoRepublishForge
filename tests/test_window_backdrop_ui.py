from __future__ import annotations

import json

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QPalette
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QPushButton
from qfluentwidgets import Theme, qconfig

from gui.design_tokens import get_accent_color, swiss_colors
from gui.fluent_theme import (
    apply_fluent_theme,
    apply_local_qss,
    set_fluent_accent_color,
    set_fluent_theme,
)
from gui.main_window import MainWindow
from gui.theme_surfaces import control_color
from subforge_app.user_settings import UserSettingsStore
from tests.test_window_backdrop import StubBackend


pytestmark = pytest.mark.serial


@pytest.fixture
def backdrop_ui(qapp, monkeypatch):
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    backends = []

    def backend_factory():
        backend = StubBackend()
        backends.append(backend)
        return backend

    monkeypatch.setattr("gui.window_backdrop.DwmBackdropBackend", backend_factory)
    monkeypatch.setattr("gui.main_window.install_native_title_bar_sync", lambda window: None)
    monkeypatch.setattr("gui.main_window.apply_native_title_bar_theme", lambda window: None)
    monkeypatch.setattr("gui.main_window.install_window_input_watchdog", lambda *args, **kwargs: None)
    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)
    apply_fluent_theme(qapp, Theme.LIGHT)
    yield backends
    set_fluent_accent_color(previous_accent)
    if qconfig.themeMode.value != previous_theme:
        apply_fluent_theme(qapp, previous_theme)
    qapp.setPalette(previous_palette)


def _show(qtbot, window):
    qtbot.addWidget(window)
    window.resize(1100, 800)
    window.show()
    QApplication.processEvents()


def _carrier_alpha(window):
    # The workspace's top-left margin exposes the stationary window background.
    point = window.page_container.mapTo(window, QPoint(1, 1))
    return window.grab().toImage().pixelColor(point).alpha()


def test_default_background_parameters_restore_in_ui_and_snapshot(qtbot, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    assert window.window_transparency_switch.isChecked()
    assert window._backdrop_controller.is_active
    for kind, value in (("background", 50), ("surface", 70), ("control", 70)):
        combo = getattr(window, f"window_{kind}_opacity_combo")
        assert combo.currentData() == value
        assert "默认" in combo.currentText()
        assert getattr(window, f"window_{kind}_opacity_spin").value() == value
    assert window.window_background_blur_spin.value() == 24
    assert window._background_image.path == ""
    assert not hasattr(window, "reading_surface_switch")
    assert control_color(window.source_lang_combo).alpha() == round(255 * .7)
    complete = window._settings_store.load()
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt._settings_store.load() == complete
    assert rebuilt.window_transparency_switch.isChecked()
    assert rebuilt.window_background_opacity_spin.value() == 50
    assert rebuilt.window_surface_opacity_spin.value() == 70
    assert rebuilt.window_control_opacity_spin.value() == 70


def test_switch_applies_immediately_persists_full_state_and_restores_on_rebuild(
    qapp, qtbot, monkeypatch, backdrop_ui,
):
    store = UserSettingsStore()
    saved = store.load()
    saved["window_background_enabled"] = False
    saved["future_settings"] = {"preserve": "workspace"}
    saved["whisper_transcribe"]["whisper_cli"]["threads"] = 8
    store.save(saved)
    window = MainWindow()
    _show(qtbot, window)
    controller = window._backdrop_controller
    assert not controller.requested_enabled
    assert not controller.is_active
    assert window.windowOpacity() == 1.0
    assert not window.windowFlags() & Qt.FramelessWindowHint

    saves = []
    real_save = window._settings_store.save

    def record_save(data):
        saves.append(dict(data))
        real_save(data)

    monkeypatch.setattr(window._settings_store, "save", record_save)
    window._load_ui_settings()
    assert saves == []  # Initial checked-state restoration cannot save defaults.
    window.window_transparency_switch.setChecked(True)
    assert controller.requested_enabled and controller.is_active
    assert len(saves) == 1
    assert saves[0]["future_settings"] == {"preserve": "workspace"}
    assert saves[0]["whisper_transcribe"]["whisper_cli"]["threads"] == 8
    assert saves[0]["window_background_enabled"] is True

    for theme in (Theme.DARK, Theme.LIGHT):
        set_fluent_theme(theme)
        window._on_accent_color_changed("#2563eb")
        QApplication.processEvents()
        assert controller.requested_enabled and controller.is_active
        assert window.property("_vrfAcrylicActive") is True
        assert 'QWidget[_vrfBackgroundActive=true]' in window.styleSheet()
        assert "background-color: transparent" in window.page_container.styleSheet()
        assert window._window_background_color().alpha() == round(255 * 0.5)
        assert _carrier_alpha(window) < 255
        assert window._settings_store.load()["window_background_enabled"] is True

    window._save_ui_settings()
    import subforge_app.user_settings as settings_module
    complete = window._settings_store.load()
    assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == complete
    assert complete["future_settings"] == {"preserve": "workspace"}
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt.window_transparency_switch.isChecked()
    assert rebuilt._backdrop_controller.requested_enabled
    assert rebuilt._backdrop_controller.is_active
    rebuilt.window_transparency_switch.setChecked(False)
    assert rebuilt._window_background_color().alpha() == 255
    assert _carrier_alpha(rebuilt) == 255
    assert 'QWidget[_vrfBackgroundActive=true]' not in rebuilt.styleSheet()
    assert rebuilt._settings_store.load()["window_background_enabled"] is False


def test_active_backdrop_keeps_fully_opaque_controls_and_dialogs_clear(qtbot, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    window.window_transparency_switch.setChecked(True)
    window.window_control_opacity_spin.setValue(100)
    button = QPushButton("清晰按钮", window.page_container)
    button.setGeometry(300, 10, 130, 34)
    button.show()
    label = QLabel("清晰文字", window.page_container)
    label.setGeometry(450, 10, 100, 34)
    label.show()
    QApplication.processEvents()
    button_image = button.grab().toImage()
    assert button.graphicsEffect() is None
    assert label.graphicsEffect() is None
    assert button_image.pixelColor(button.width() // 2, 5).alpha() == 255
    assert window.windowOpacity() == 1.0
    assert "opacity:" not in window.styleSheet()

    dialog = QDialog(window)
    qtbot.addWidget(dialog)
    apply_local_qss(dialog)
    dialog.resize(240, 120)
    dialog.show()
    QApplication.processEvents()
    assert not dialog.property("_vrfAcrylicActive")
    assert 'QWidget[_vrfBackgroundActive=true]' not in dialog.styleSheet()
    assert dialog.grab().toImage().pixelColor(120, 60).alpha() == 255
    assert not dialog.testAttribute(Qt.WA_TranslucentBackground)


def test_failed_effect_keeps_requested_setting_and_explains_solid_fallback(qtbot, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    window.window_transparency_switch.setChecked(False)
    backend = backdrop_ui[-1]
    backend.fail = True
    window.window_transparency_switch.setChecked(True)
    controller = window._backdrop_controller
    assert controller.requested_enabled
    assert not controller.is_active
    assert window.window_transparency_switch.isChecked()
    assert window.window_transparency_switch.isEnabled()
    assert window._settings_store.load()["window_background_enabled"] is True
    assert "系统透明效果暂不可用" in window.window_transparency_card.contentLabel.text()
    assert window.window_transparency_card.contentLabel.text().startswith(
        "图片或 Windows 11 Acrylic；关闭后保留细调值\n")
    assert window._window_background_color().alpha() == 255
    assert _carrier_alpha(window) == 255
    assert 'QWidget[_vrfBackgroundActive=true]' not in window.styleSheet()
    assert swiss_colors().background in window.page_container.styleSheet()
    attempts = len(backend.calls)
    set_fluent_theme(Theme.DARK)
    window._on_accent_color_changed("#2563eb")
    QApplication.processEvents()
    assert len(backend.calls) == attempts
    assert controller.requested_enabled and not controller.is_active
    window.window_transparency_switch.setChecked(False)
    assert window._settings_store.load()["window_background_enabled"] is False


def test_deferred_startup_restores_transparency_preference(qtbot, backdrop_ui):
    store = UserSettingsStore()
    saved = store.load()
    saved["window_background_enabled"] = True
    store.save(saved)
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    window.complete_startup()
    _show(qtbot, window)
    assert window._startup_complete
    assert window.window_transparency_switch.isChecked()
    assert window._backdrop_controller.requested_enabled
    assert window._backdrop_controller.is_active


def test_native_material_restore_keeps_alpha_and_styles_stable(qtbot, monkeypatch, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    controller = window._backdrop_controller
    assert controller.is_active and not window._background_image.is_active
    calls = list(backdrop_ui[-1].calls)
    active_changes = QSignalSpy(controller.activeChanged)
    state_changes = QSignalSpy(controller.stateChanged)
    refreshes = []
    monkeypatch.setattr("gui.main_window.refresh_background_styles", lambda owner: refreshes.append(owner))

    window.showMinimized()
    QApplication.processEvents()
    window.showNormal()
    QApplication.processEvents()

    assert controller.is_active
    assert backdrop_ui[-1].calls == calls
    assert list(active_changes) == list(state_changes) == []
    assert refreshes == []
    assert _carrier_alpha(window) < 255
