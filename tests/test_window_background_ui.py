from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter
from PyQt5.QtWidgets import QApplication, QDialog, QPushButton, QScrollArea
from qfluentwidgets import Theme

from gui.design_tokens import swiss_colors
from gui.fluent_theme import apply_local_qss, set_fluent_theme
from gui.main_window import MainWindow
from gui.theme_surfaces import control_color, surface_color
from gui.window_background import WindowBackgroundImage
from subforge_app.user_settings import UserSettingsStore
from tests.test_window_backdrop_ui import backdrop_ui, _show, _carrier_alpha


pytestmark = pytest.mark.serial


def _image(path, color):
    image = QImage(32, 20, QImage.Format_ARGB32)
    image.fill(QColor(color))
    assert image.save(str(path))


def _select(window, monkeypatch, path):
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: (str(path), ""))
    window.window_background_select_button.click()


def _carrier_color(window):
    point = window.page_container.mapTo(window, QPoint(1, 1))
    return window.grab().toImage().pixelColor(point)


def test_shared_control_and_tab_opacity_commits_once_and_restores(
    qtbot, monkeypatch, tmp_path, backdrop_ui,
):
    kind = "control"
    source = tmp_path / "interactive.png"
    _image(source, "#d02535")
    window = MainWindow()
    _show(qtbot, window)
    _select(window, monkeypatch, source)
    window.window_background_opacity_spin.setValue(0)
    window.window_surface_opacity_spin.setValue(25)
    store = window._settings_store
    data = store.load()
    data["future_setting"] = {"preserve": "value"}
    store.save(data)
    saves, refreshes = [], []
    real_save, real_refresh = store.save, window._refresh_background

    def save(data):
        saves.append(data)
        real_save(data)

    def refresh():
        refreshes.append(True)
        real_refresh()

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(window, "_refresh_background", refresh)
    combo = getattr(window, f"window_{kind}_opacity_combo")
    spin = getattr(window, f"window_{kind}_opacity_spin")
    assert combo.currentData() == spin.value() == 70
    assert spin.singleStep() == 1 and not spin.keyboardTracking()
    combo.setCurrentIndex(combo.findData(50))
    assert spin.value() == 50
    assert len(saves) == len(refreshes) == 1
    assert saves[-1][f"window_{kind}_opacity"] == 50
    assert saves[-1]["window_background_opacity"] == 0
    assert saves[-1]["window_surface_opacity"] == 25
    assert not hasattr(window, "window_tab_opacity_spin")
    assert "window_tab_opacity" not in saves[-1]
    saves.clear()
    refreshes.clear()
    combo.setCurrentIndex(combo.count() - 1)
    spin.lineEdit().setText("37 %")
    assert saves == refreshes == []
    qtbot.keyClick(spin.lineEdit(), Qt.Key_Return)
    assert spin.value() == 37 and combo.currentData() is None
    assert len(saves) == len(refreshes) == 1
    assert control_color(spin).alpha() == round(255 * .37)
    configured = os.environ.get("VRF_UI_CAPTURE_DIR")
    if configured:
        capture_dir = Path(configured)
        assert capture_dir.is_absolute()
        capture_dir.mkdir(parents=True, exist_ok=True)
        window.resize(1600, 1100)
        window.switchTo(window.settings_page)
        window.settings_page.show_route("appearance-material")
        qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
        card = getattr(window, f"window_{kind}_opacity_card")
        window.settings_page.findChild(QScrollArea, "appearance-material").ensureWidgetVisible(card)
        QApplication.processEvents()
        assert window.grab().save(str(capture_dir / f"appearance-{kind}-37.png"))
    window._save_ui_settings()
    complete = store.load()
    assert complete[f"window_{kind}_opacity"] == 37
    assert complete["future_setting"] == {"preserve": "value"}
    import subforge_app.user_settings as settings_module
    assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == complete
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert getattr(rebuilt, f"window_{kind}_opacity_spin").value() == 37
    assert getattr(rebuilt, f"window_{kind}_opacity_combo").currentData() is None
    assert rebuilt._control_opacity == 37


def test_foreground_opacity_applies_independently_commits_once_and_restores(
    qtbot, monkeypatch, tmp_path, backdrop_ui,
):
    source = tmp_path / "foreground.png"
    _image(source, "#d02535")
    window = MainWindow()
    _show(qtbot, window)
    window.window_background_blur_spin.setValue(0)
    _select(window, monkeypatch, source)
    window.window_background_opacity_spin.setValue(0)
    window.switchTo(window.settings_page)
    window.settings_page.show_route("appearance-material")
    qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
    combo = window.window_surface_opacity_combo
    spin = window.window_surface_opacity_spin
    card = window.window_surface_opacity_card
    assert combo.currentData() == spin.value() == 70
    assert spin.singleStep() == 1 and not spin.keyboardTracking()
    store = window._settings_store
    data = store.load()
    data["future_surface_setting"] = {"preserve": "value"}
    store.save(data)
    saves = []
    refreshes = []
    real_save = store.save
    real_refresh = window._refresh_background

    def save(data):
        saves.append(data)
        real_save(data)

    def refresh():
        refreshes.append(True)
        real_refresh()

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(window, "_refresh_background", refresh)
    combo.setCurrentIndex(combo.findData(50))
    assert spin.value() == 50
    assert len(saves) == len(refreshes) == 1
    assert saves[0]["window_surface_opacity"] == 50
    assert saves[0]["window_background_opacity"] == 0
    assert saves[0]["future_surface_setting"] == {"preserve": "value"}
    assert surface_color(card).alpha() == 128
    saves.clear()
    refreshes.clear()
    combo.setCurrentIndex(combo.count() - 1)
    spin.lineEdit().setText("37 %")
    assert saves == refreshes == []
    qtbot.keyClick(spin.lineEdit(), Qt.Key_Return)
    assert spin.value() == 37 and combo.currentData() is None
    assert len(saves) == len(refreshes) == 1

    for theme in (Theme.DARK, Theme.LIGHT):
        set_fluent_theme(theme)
        # A clear part of the navigation rail reveals the wallpaper, and an
        # opaque foreground hides it, without changing the background mask.
        for value in (0, 50, 100):
            spin.setValue(value)
            QApplication.processEvents()
            nav = window.navigationInterface
            point = nav.mapTo(window, QPoint(2, 160))
            actual = window.grab().toImage().pixelColor(point)
            alpha = round(255 * value / 100) / 255
            front, back = QColor(swiss_colors().sidebar), QColor("#d02535")
            for a, f, b in zip(actual.getRgb()[:3], front.getRgb()[:3], back.getRgb()[:3]):
                assert abs(a - round(f * alpha + b * (1 - alpha))) <= 1
            assert window._background_opacity == 0
            assert card.titleLabel.graphicsEffect() is None
            assert surface_color(spin, role="editor").alpha() == 255
            capture_path = os.environ.get("VRF_UI_CAPTURE_DIR")
            if value == 50 and capture_path and Path(capture_path).is_absolute():
                scroll = window.settings_page.findChild(QScrollArea, "appearance-material")
                scroll.ensureWidgetVisible(card)
                QApplication.processEvents()
                capture_dir = Path(capture_path)
                capture_dir.mkdir(parents=True, exist_ok=True)
                assert window.grab().save(str(capture_dir / f"foreground-{theme.value.lower()}-50.png"))
    spin.setValue(37)
    window._save_ui_settings()
    complete = store.load()
    assert complete["window_surface_opacity"] == 37
    import subforge_app.user_settings as settings_module
    assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == complete
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt._surface_opacity == rebuilt.window_surface_opacity_spin.value() == 37
    assert rebuilt.window_surface_opacity_combo.currentData() is None
    assert rebuilt._background_opacity == 0
    rebuilt.window_background_clear_button.click()
    assert rebuilt._backdrop_controller.is_active
    rebuilt.window_transparency_switch.setChecked(False)
    assert surface_color(rebuilt.settings_page).alpha() == 255
    assert rebuilt._settings_store.load()["window_surface_opacity"] == 37


def test_image_priority_in_place_reload_failure_clear_and_cancel(qtbot, monkeypatch, tmp_path, backdrop_ui):
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    source = image_dir / "background.png"
    _image(source, "#ff0000")
    window = MainWindow()
    _show(qtbot, window)
    window.window_transparency_switch.setChecked(True)
    _select(window, monkeypatch, source)
    assert window._background_image.is_active
    assert window._background_image.image.pixelColor(0, 0) == QColor("#ff0000")
    assert window._backdrop_controller.requested_enabled
    assert not window._backdrop_controller.is_active
    assert window.property("_vrfAcrylicActive") is False
    assert window.property("_vrfBackgroundActive") is True
    assert "暂时停用" in window.window_transparency_card.contentLabel.text()
    assert window.window_background_image_edit.text() == str(source)
    assert window._settings_store.load()["window_background_image_path"] == str(source)
    assert window._background_image.path == str(source)
    assert sorted(p.name for p in image_dir.iterdir()) == ["background.png"]

    _image(source, "#0000ff")
    assert window._background_image.image.pixelColor(0, 0) == QColor("#ff0000")
    import gui.window_background as background_module
    reader = background_module.QImageReader
    monkeypatch.setattr(background_module, "QImageReader", lambda *args: pytest.fail("paint must not read disk"))
    window.resize(1120, 820)
    window.repaint()
    window.grab()
    QApplication.processEvents()
    monkeypatch.setattr(background_module, "QImageReader", reader)
    window.window_background_reload_button.click()
    assert window._background_image.image.pixelColor(0, 0) == QColor("#0000ff")

    saves = []
    monkeypatch.setattr(window._settings_store, "save", lambda data: saves.append(data))
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: ("", ""))
    window.window_background_select_button.click()
    assert not saves and window._background_image.path == str(source)
    source.write_bytes(b"broken image")
    window.window_background_reload_button.click()
    assert not window._background_image.is_active
    assert window._background_image.path == str(source)
    assert window._backdrop_controller.is_active
    assert "损坏" in window.window_background_image_card.contentLabel.text()
    source.unlink()
    window.window_background_reload_button.click()
    assert "缺失" in window.window_background_image_card.contentLabel.text()
    window.window_transparency_switch.setChecked(False)
    assert not window.property("_vrfBackgroundActive")
    assert _carrier_alpha(window) == 255
    assert "纯色背景" in window.window_background_image_card.contentLabel.text()
    window.window_background_clear_button.click()
    assert window._background_image.path == ""
    assert window.window_background_image_edit.text() == ""
    assert not window.window_background_reload_button.isEnabled()


def test_background_switch_hides_wallpaper_keeps_path_and_restores_disabled_state(
    qtbot, monkeypatch, tmp_path, backdrop_ui,
):
    source = tmp_path / "wallpaper.png"
    _image(source, "#d02535")
    window = MainWindow()
    _show(qtbot, window)
    window.window_transparency_switch.setChecked(False)
    assert not window.window_transparency_switch.isChecked()
    _select(window, monkeypatch, source)
    assert window.window_transparency_switch.isChecked()
    assert window.property("_vrfBackgroundActive")
    window.window_background_opacity_spin.setValue(0)
    window.window_background_blur_spin.setValue(0)
    assert _carrier_color(window) == QColor("#d02535")
    window.window_transparency_switch.setChecked(False)
    assert not window.property("_vrfBackgroundActive")
    assert _carrier_color(window) == QColor(swiss_colors().background)
    assert window._background_image.is_active
    assert window._background_image.path == str(source)
    assert not window._backdrop_controller.is_active
    assert "暂停显示" in window.window_background_image_card.contentLabel.text()
    window._save_ui_settings()
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert not rebuilt.window_transparency_switch.isChecked()
    assert not rebuilt.property("_vrfBackgroundActive")
    assert rebuilt._background_image.path == str(source)
    rebuilt.window_transparency_switch.setChecked(True)
    assert rebuilt.property("_vrfBackgroundActive")
    assert _carrier_color(rebuilt) == QColor("#d02535")


def test_opacity_presets_and_fine_input_commit_once_and_restore(qtbot, monkeypatch, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    combo = window.window_background_opacity_combo
    spin = window.window_background_opacity_spin
    assert not hasattr(window, "window_background_opacity_slider")
    assert combo.currentData() == spin.value() == 50
    assert spin.singleStep() == 1
    assert not spin.keyboardTracking()
    saves = []
    refreshes = []
    real_save = window._settings_store.save
    real_refresh = window._refresh_background

    def save(data):
        saves.append(dict(data))
        real_save(data)

    def refresh():
        refreshes.append(window._background_opacity)
        real_refresh()

    monkeypatch.setattr(window._settings_store, "save", save)
    monkeypatch.setattr(window, "_refresh_background", refresh)
    combo.setCurrentIndex(combo.findData(25))
    assert spin.value() == window.property("_vrfBackgroundOpacity") == 25
    assert len(saves) == len(refreshes) == 1
    combo.setCurrentIndex(combo.count() - 1)
    assert len(saves) == len(refreshes) == 1
    qtbot.keyClicks(spin, "43")
    assert window._background_opacity == 25
    assert len(saves) == len(refreshes) == 1
    qtbot.keyClick(spin, Qt.Key_Return)
    assert spin.value() == window.property("_vrfBackgroundOpacity") == 43
    assert combo.currentData() is None
    assert len(saves) == len(refreshes) == 2
    assert saves[-1]["window_background_opacity"] == 43
    window._on_background_opacity_changed(43)
    assert len(saves) == len(refreshes) == 2
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt.window_background_opacity_spin.value() == 43
    assert rebuilt.window_background_opacity_combo.currentData() is None
    assert rebuilt.property("_vrfBackgroundOpacity") == 43


def test_background_fine_tuning_refreshes_only_changed_foreground_fills(
    qtbot, monkeypatch, backdrop_ui,
):
    window = MainWindow()
    _show(qtbot, window)
    import gui.main_window as main_window_module

    refreshes = []
    native_updates = []
    container_updates = []
    real_refresh = main_window_module.refresh_background_styles
    real_container_style = window.page_container.setStyleSheet

    def refresh(owner):
        refreshes.append((owner.property("_vrfSurfaceOpacity"), owner.property("_vrfControlOpacity")))
        real_refresh(owner)

    def set_container_style(qss):
        container_updates.append(qss)
        real_container_style(qss)

    monkeypatch.setattr(main_window_module, "refresh_background_styles", refresh)
    monkeypatch.setattr(main_window_module, "apply_native_title_bar_theme", lambda owner: native_updates.append(owner))
    monkeypatch.setattr(window.page_container, "setStyleSheet", set_container_style)
    native_calls = list(backdrop_ui[-1].calls)

    window.window_background_opacity_spin.setValue(43)
    window.window_background_blur_spin.setValue(36)
    assert refreshes == native_updates == container_updates == []
    assert backdrop_ui[-1].calls == native_calls
    assert window.property("_vrfBackgroundOpacity") == 43
    assert window._settings_store.load()["window_background_blur_radius"] == 36

    window.window_surface_opacity_spin.setValue(37)
    assert refreshes == [(37, 70)]
    window.window_control_opacity_spin.setValue(42)
    assert refreshes == [(37, 70), (37, 42)]
    assert native_updates == container_updates == []
    assert backdrop_ui[-1].calls == native_calls

    window.window_transparency_switch.setChecked(False)
    refreshes.clear()
    native_updates.clear()
    container_updates.clear()
    window.window_surface_opacity_spin.setValue(28)
    window.window_control_opacity_spin.setValue(31)
    assert refreshes == native_updates == container_updates == []
    window.window_transparency_switch.setChecked(True)
    assert refreshes == [(28, 31)]
    assert surface_color(window.workspace_page.preview_table).alpha() == round(255 * .28)
    assert control_color(window.source_lang_combo).alpha() == round(255 * .31)


def test_image_frost_single_commit_and_rebuild(qtbot, monkeypatch, tmp_path, backdrop_ui):
    source = tmp_path / "wallpaper.png"
    wallpaper = QImage(960, 600, QImage.Format_RGB32)
    painter = QPainter(wallpaper)
    gradient = QLinearGradient(0, 0, 960, 600)
    gradient.setColorAt(0, QColor("#176a8c"))
    gradient.setColorAt(0.55, QColor("#888bd8"))
    gradient.setColorAt(1, QColor("#e8ba8c"))
    painter.fillRect(wallpaper.rect(), gradient)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#d8f1e6"))
    painter.drawEllipse(240, 150, 480, 350)
    for x in range(0, 960, 16):
        painter.fillRect(x, 0, 3, 600, QColor(255, 255, 255, 110))
    painter.end()
    assert wallpaper.save(str(source))
    window = MainWindow()
    _show(qtbot, window)
    spin = window.window_background_blur_spin
    assert spin.value() == window._background_blur_radius == 24
    assert spin.minimum() == 0 and spin.maximum() == 64
    assert not spin.keyboardTracking()
    _select(window, monkeypatch, source)
    saves = []
    real_save = window._settings_store.save

    def save(data):
        saves.append(dict(data))
        real_save(data)

    monkeypatch.setattr(window._settings_store, "save", save)
    spin.setFocus()
    spin.selectAll()
    qtbot.keyClicks(spin, "36")
    assert window._background_blur_radius == 24
    qtbot.keyClick(spin, Qt.Key_Return)
    assert window._background_blur_radius == 36
    assert len(saves) == 1
    assert saves[-1]["window_background_blur_radius"] == 36
    assert saves[-1]["window_background_image_path"] == str(source)
    assert "whisper_transcribe" in saves[-1]
    capture_path = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture_path and Path(capture_path).is_absolute():
        output = Path(capture_path)
        output.mkdir(parents=True, exist_ok=True)
        window.window_background_opacity_spin.setValue(25)
        for theme, name in ((Theme.LIGHT, "light"), (Theme.DARK, "dark")):
            set_fluent_theme(theme)
            QApplication.processEvents()
            assert window.grab().save(str(output / f"wallpaper-frost-{name}-workspace.png"))
            window.switchTo(window.settings_page)
            window.settings_page.show_route("appearance-material")
            qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
            QApplication.processEvents()
            assert window.grab().save(str(output / f"wallpaper-frost-{name}-settings.png"))
            window.switchTo(window.workspace_page)
            qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
            QApplication.processEvents()
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt.window_background_blur_spin.value() == rebuilt._background_blur_radius == 36
    rebuilt.window_background_blur_spin.setValue(0)
    assert rebuilt._background_blur_radius == 0
    assert rebuilt._background_image.is_active
    assert rebuilt._settings_store.load()["window_background_blur_radius"] == 0


def test_background_endpoints_theme_rebuild_and_complete_persistence(qtbot, monkeypatch, tmp_path, backdrop_ui):
    source = tmp_path / "original.png"
    _image(source, "#ff0000")
    store = UserSettingsStore()
    data = store.load()
    data["future_background_setting"] = {"keep": 123}
    data["window_control_opacity"] = 100
    store.save(data)
    window = MainWindow()
    _show(qtbot, window)
    # Test exact opacity compositing independently of the optional blur filter.
    window.window_background_blur_spin.setValue(0)
    _select(window, monkeypatch, source)
    combo = window.window_background_opacity_combo
    combo.setCurrentIndex(combo.findData(0))
    assert window.window_background_opacity_spin.value() == 0
    assert window.property("_vrfBackgroundOpacity") == 0
    assert _carrier_alpha(window) == 255
    assert _carrier_color(window) == QColor("#ff0000")
    for theme in (Theme.DARK, Theme.LIGHT):
        set_fluent_theme(theme)
        QApplication.processEvents()
        assert window._background_image.is_active
        combo.setCurrentIndex(combo.findData(70))
        assert window.window_background_opacity_spin.value() == 70
        assert window.property("_vrfBackgroundOpacity") == 70
        base = QColor(swiss_colors().background)
        actual = _carrier_color(window)
        alpha = round(255 * 0.7) / 255
        for image_channel, base_channel, actual_channel in zip(
            (255, 0, 0), (base.red(), base.green(), base.blue()),
            (actual.red(), actual.green(), actual.blue()),
        ):
            assert abs(actual_channel - round(image_channel * (1 - alpha) + base_channel * alpha)) <= 1
        capture_path = os.environ.get("VRF_UI_CAPTURE_DIR")
        if capture_path and Path(capture_path).is_absolute():
            capture_dir = Path(capture_path)
            capture_dir.mkdir(parents=True, exist_ok=True)
            theme_name = "dark" if theme == Theme.DARK else "light"
            assert window.grab().save(str(capture_dir / f"window-background-{theme_name}-workspace.png"))
            window.switchTo(window.settings_page)
            window.settings_page.show_route("appearance-material")
            qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
            QApplication.processEvents()
            assert window.grab().save(str(capture_dir / f"window-background-{theme_name}-settings.png"))
            window.switchTo(window.workspace_page)
            qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
            QApplication.processEvents()
        window.window_background_opacity_spin.setValue(100)
        assert combo.currentData() == 100
        assert window.property("_vrfBackgroundOpacity") == 100
        assert _carrier_alpha(window) == 255
        assert _carrier_color(window) == QColor(swiss_colors().background)
    window._save_ui_settings()
    complete = store.load()
    assert complete["window_background_opacity"] == 100
    assert complete["window_background_image_path"] == str(source)
    assert complete["future_background_setting"] == {"keep": 123}
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt._background_image.is_active
    assert rebuilt.window_background_opacity_spin.value() == 100
    assert rebuilt.window_background_image_edit.text() == str(source)
    saves = []
    monkeypatch.setattr(rebuilt._settings_store, "save", lambda data: saves.append(data))
    rebuilt._load_ui_settings()
    assert saves == []
    button = QPushButton("清晰", rebuilt.page_container)
    button.setGeometry(300, 5, 100, 32)
    button.show()
    assert button.grab().toImage().pixelColor(50, 5).alpha() == 255
    dialog = QDialog(rebuilt)
    qtbot.addWidget(dialog)
    apply_local_qss(dialog)
    dialog.resize(240, 120)
    dialog.show()
    QApplication.processEvents()
    assert dialog.grab().toImage().pixelColor(120, 60).alpha() == 255
    assert not dialog.property("_vrfBackgroundActive")
    assert rebuilt.windowOpacity() == 1.0
    assert not rebuilt.windowFlags() & Qt.FramelessWindowHint


@pytest.mark.parametrize("broken", [False, True])
def test_startup_missing_or_broken_image_keeps_path_and_has_no_modal(qtbot, monkeypatch, tmp_path, backdrop_ui, broken):
    source = tmp_path / "unavailable.png"
    if broken:
        source.write_bytes(b"not an image")
    store = UserSettingsStore()
    data = store.load()
    data.update(window_background_image_path=str(source), window_background_enabled=False)
    store.save(data)
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: pytest.fail("startup must not open a dialog"))
    monkeypatch.setattr("gui.main_window.ask", lambda *args, **kwargs: pytest.fail("startup must not ask"))
    window = MainWindow()
    _show(qtbot, window)
    assert not window._background_image.is_active
    assert window._background_image.path == str(source)
    assert window._settings_store.load()["window_background_image_path"] == str(source)
    assert ("损坏" if broken else "缺失") in window.window_background_image_card.contentLabel.text()
    assert "使用纯色背景" in window.window_background_image_card.contentLabel.text()
    assert _carrier_alpha(window) == 255
    assert not window.property("_vrfBackgroundActive")


def test_transparent_image_is_opaque_and_cover_crop_is_centered(tmp_path):
    path = tmp_path / "transparent.png"
    image = QImage(6, 2, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    # A wide image covering a square uses the central two source columns.
    for y in range(2):
        image.setPixelColor(2, y, QColor("red"))
        image.setPixelColor(3, y, QColor("red"))
    assert image.save(str(path))
    background = WindowBackgroundImage()
    background.load(str(path))
    canvas = QImage(2, 2, QImage.Format_ARGB32)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    background.paint(painter, canvas.rect(), QColor("white"), 0)
    painter.end()
    assert canvas.pixelColor(0, 0) == QColor("red")
    assert canvas.pixelColor(1, 1) == QColor("red")
    image.fill(Qt.transparent)
    assert image.save(str(path))
    background.load(str(path))
    painter = QPainter(canvas)
    background.paint(painter, canvas.rect(), QColor("white"), 0)
    painter.end()
    assert canvas.pixelColor(0, 0) == QColor("white")
    painter = QPainter(canvas)
    background.paint(painter, canvas.rect(), QColor("black"), 100)
    painter.end()
    assert canvas.pixelColor(0, 0) == QColor("black")
