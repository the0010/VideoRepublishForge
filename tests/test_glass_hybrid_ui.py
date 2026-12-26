from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter
from PyQt5.QtWidgets import QApplication, QDialog, QScrollArea
from qfluentwidgets import Theme

from gui.components.online_video_task_row import OnlineVideoTaskRow
from gui.components.task_state_badge import STATE_COLORS
from gui.design_tokens import swiss_colors
from gui.fluent_theme import set_fluent_theme
from gui.main_window import MainWindow
from gui.online_video_queue import DownloadTask, DownloadTaskState
from gui.theme_surfaces import control_color, surface_color
from tests.test_online_video_queue import _media, _selection
from tests.test_swiss_pages import _contrast
from tests.test_window_backdrop_ui import backdrop_ui, _show


pytestmark = pytest.mark.serial


def _select_recipe(window, key):
    combo = window.appearance_preset_combo
    combo.setCurrentIndex(combo.findData(key))


def _capture(window, name):
    configured = os.environ.get("VRF_UI_CAPTURE_DIR")
    if configured:
        target = Path(configured)
        assert target.is_absolute()
        target.mkdir(parents=True, exist_ok=True)
        QApplication.processEvents()
        assert window.grab().save(str(target / f"glass-{name}.png"))


def test_recipes_commit_complete_snapshot_and_preserve_custom_state(qtbot, monkeypatch, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    store = window._settings_store
    data = store.load()
    data["future_ui_setting"] = {"keep": "value"}
    data["window_reading_surface_protected"] = True  # Retired values cannot affect recipes.
    store.save(data)
    saves = []
    real_save = store.save

    def save(data):
        saves.append(data.copy())
        real_save(data)

    monkeypatch.setattr(store, "save", save)
    _select_recipe(window, "soft")
    assert len(saves) == 1
    assert window._background_enabled
    assert window.appearance_preset_combo.currentData() == "soft"
    assert not hasattr(window, "reading_surface_switch")
    assert surface_color(window.settings_page).alpha() == round(255 * .85)
    assert surface_color(window.navigationInterface, role="sidebar").alpha() < 255
    complete = store.load()
    assert complete["future_ui_setting"] == {"keep": "value"}
    assert "window_reading_surface_protected" not in complete
    import subforge_app.user_settings as settings_module
    assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == complete
    window.window_surface_opacity_spin.setValue(37)
    assert window.appearance_preset_combo.currentData() == "custom"
    _select_recipe(window, "focus")
    assert not window._background_enabled
    assert window._surface_opacity == 37  # Turning effects off preserves the fine tuning.
    assert surface_color(window.navigationInterface, role="sidebar").alpha() == 255
    window.window_transparency_switch.setChecked(True)
    assert window.appearance_preset_combo.currentData() == "custom"
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt._surface_opacity == 37
    assert rebuilt.appearance_preset_combo.currentData() == "custom"
    assert surface_color(rebuilt.settings_page).alpha() == round(255 * .37)


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_image_recipe_uses_window_surfaces_at_two_sizes(qtbot, monkeypatch, tmp_path, backdrop_ui, dark):
    source = tmp_path / "background.png"
    image = QImage(640, 400, QImage.Format_RGB32)
    painter = QPainter(image)
    gradient = QLinearGradient(0, 0, 640, 400)
    gradient.setColorAt(0, QColor("#112d63"))
    gradient.setColorAt(.5, QColor("#76bec4"))
    gradient.setColorAt(1, QColor("#fff8df"))
    painter.fillRect(image.rect(), gradient)
    painter.end()
    assert image.save(str(source))
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *a: (str(source), ""))
    window = MainWindow()
    _show(qtbot, window)
    set_fluent_theme(Theme.DARK if dark else Theme.LIGHT)
    _select_recipe(window, "image")
    assert window._background_image.path == str(source)
    assert window.appearance_preset_combo.currentData() == "image"
    assert "图片铺满窗口" in window.appearance_status_card.contentLabel.text()
    assert "background-color: transparent" in window.page_container.styleSheet()
    window.window_control_opacity_spin.setValue(0)
    assert control_color(window.source_lang_combo).alpha() == 0
    assert window._settings_store.load()["window_control_opacity"] == 0
    for width, height in ((1200, 850), (800, 620)):
        window.resize(width, height)
        QApplication.processEvents()
        canvas = window.page_container.mapTo(window, QPoint(1, 1))
        assert window.grab().toImage().pixelColor(canvas) != QColor(swiss_colors().background)
        assert surface_color(window.workspace_page.preview_table).alpha() == round(255 * .7)
        assert surface_color(window.navigationInterface, role="sidebar").alpha() == round(255 * .7)
        assert not window.windowFlags() & Qt.FramelessWindowHint
        _capture(window, f"workspace-{'dark' if dark else 'light'}-{width}")
    dialog = QDialog(window)
    qtbot.addWidget(dialog)
    assert surface_color(dialog).alpha() == control_color(dialog).alpha() == 255
    window.resize(1200, 850)
    _select_recipe(window, "image")
    window.switchTo(window.settings_page)
    window.stackedWidget.finishTransition()
    window.settings_page.show_route("appearance")
    for width, height in ((1200, 850), (800, 620)):
        window.resize(width, height)
        QApplication.processEvents()
        assert window.width() == width
        assert window.settings_page.navigation.is_route_visible("appearance")
        for card in (window.appearance_preset_card, window.appearance_status_card):
            label = card.contentLabel
            assert label.height() >= label.heightForWidth(label.width())
        _capture(window, f"appearance-{'dark' if dark else 'light'}-{width}")


def test_image_recipe_cancel_is_side_effect_free_and_failure_is_visible(qtbot, monkeypatch, tmp_path, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    before = window._settings_store.load()
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *a: ("", ""))
    _select_recipe(window, "image")
    assert window._settings_store.load() == before
    assert window.appearance_preset_combo.currentData() == "custom"
    broken = tmp_path / "broken.png"
    broken.write_text("invalid image", encoding="utf-8")
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *a: (str(broken), ""))
    _select_recipe(window, "image")
    assert not window._background_image.is_active
    assert "损坏" in window.window_background_image_card.contentLabel.text()
    assert "损坏" in window.appearance_status_card.contentLabel.text()
    assert window._background_enabled


def test_unavailable_material_reports_solid_fallback(qtbot, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    backdrop_ui[-1].supported = False
    _select_recipe(window, "soft")
    assert not window.property("_vrfBackgroundActive")
    assert "纯色背景" in window.appearance_status_card.contentLabel.text()
    assert surface_color(window.navigationInterface, role="sidebar").alpha() == 255
    assert window._settings_store.load()["window_background_enabled"] is True


def test_reduce_motion_interrupts_transition_and_restores_preference(qtbot, backdrop_ui):
    window = MainWindow()
    _show(qtbot, window)
    window.switchTo(window.online_video_page)
    assert window.stackedWidget.view._transition_active
    window.reduce_motion_switch.setChecked(True)
    assert not window.stackedWidget.view._transition_active
    assert window.stackedWidget.view._layer.incoming.isNull()
    assert window.online_video_page.isVisible()
    window.switchTo(window.settings_page)
    assert not window.stackedWidget.view._transition_active
    window.close()
    QApplication.processEvents()
    rebuilt = MainWindow()
    _show(qtbot, rebuilt)
    assert rebuilt.reduce_motion_switch.isChecked()
    assert not rebuilt.stackedWidget.isAnimationEnabled()
    rebuilt.reduce_motion_switch.setChecked(False)
    rebuilt.switchTo(rebuilt.online_video_page)
    assert rebuilt.stackedWidget.view._transition_active


@pytest.mark.parametrize("width", [1200, 800])
def test_background_fine_tuning_is_always_present_and_keyboard_reachable(qtbot, backdrop_ui, width):
    window = MainWindow()
    _show(qtbot, window)
    window.reduce_motion_switch.setChecked(True)
    _select_recipe(window, "focus")
    _select_recipe(window, "custom")
    assert window.appearance_preset_combo.currentData() == "custom"
    navigation = window.navigationInterface.widget("settingsInterface")
    navigation.setFocus()
    qtbot.keyClick(navigation, Qt.Key_Space)
    assert window.stackedWidget.currentWidget() is window.settings_page
    window.resize(width, 620)
    window.settings_page.show_route("appearance-material")
    QApplication.processEvents()
    group = window.appearance_background_group
    assert group.titleLabel.text() == "背景与材质"
    assert not group.isHidden()
    assert not hasattr(window, "appearance_advanced_section")
    scroll = window.settings_page.findChild(QScrollArea, "appearance-material")
    indicator = window.window_transparency_switch.indicator
    scroll.ensureWidgetVisible(indicator)
    window.window_background_opacity_combo.setFocus()
    qtbot.keyClick(window.window_background_opacity_combo, Qt.Key_Backtab)
    assert indicator.hasFocus()
    assert not indicator.visibleRegion().isEmpty()
    qtbot.keyClick(indicator, Qt.Key_Tab)
    assert window.window_background_opacity_combo.hasFocus()
    # Tab into the last card without having to reveal any separate section.
    window.window_background_blur_spin.setFocus()
    qtbot.keyClick(window.window_background_blur_spin, Qt.Key_Tab)
    assert window.window_background_image_edit.hasFocus()
    qtbot.keyClick(window.window_background_image_edit, Qt.Key_Tab)
    assert window.window_background_select_button.hasFocus()
    assert not window.window_background_select_button.visibleRegion().isEmpty()
    following_controls = [
        control
        for control in (
            window.window_background_reload_button,
            window.window_background_clear_button,
        )
        if control.isEnabled()
    ]
    current = window.window_background_select_button
    for expected in following_controls:
        qtbot.keyClick(current, Qt.Key_Tab)
        assert expected.hasFocus()
        current = expected
    assert scroll.verticalScrollBar().value() > 0
    _capture(window, f"background-fine-tuning-{width}")
    qtbot.keyClick(navigation, Qt.Key_Return)
    assert window.stackedWidget.currentWidget() is window.settings_page


@pytest.mark.parametrize("opacity", [None, 0, 50, 100])
def test_queue_state_badges_update_theme_and_preserve_actions(qtbot, backdrop_ui, tmp_path, opacity):
    from PyQt5.QtWidgets import QVBoxLayout
    from tests.test_background_surfaces import _BackgroundHost
    task = DownloadTask(
        task_id="demo", key="example", media=_media(), selection=_selection(),
        output_dir=str(tmp_path), filename="example.mp4", action="download",
        download_thumbnail=False, use_cookies=False, service=None,
    )
    host = None
    if opacity is not None:
        host = _BackgroundHost(0)
        host.setProperty("_vrfSurfaceOpacity", 0)
        host.setProperty("_vrfControlOpacity", opacity)
        qtbot.addWidget(host)
    row = OnlineVideoTaskRow(task, host)
    if host is not None:
        QVBoxLayout(host).addWidget(row)
        host.resize(1040, 210)
        host.show()
    else:
        qtbot.addWidget(row)
    row.resize(1000, 170)
    row.show()
    for state, title in ((DownloadTaskState.FAILED, "下载失败"),
                         (DownloadTaskState.PAUSED, "已暂停"),
                         (DownloadTaskState.COMPLETED, "已完成")):
        task.final_state = state
        row.apply(task)
        assert row.state_badge.text() == title
        assert not row.buttons["details"].isHidden()
        if state is DownloadTaskState.FAILED:
            assert not row.buttons["retry"].isHidden()
        for dark in (False, True):
            set_fluent_theme(Theme.DARK if dark else Theme.LIGHT)
            row.grab()  # Complete Fluent's lazy refresh before inspecting the fill.
            QApplication.processEvents()
            assert row.state_badge.text() == title
            for pairs in STATE_COLORS.values():
                text, background = pairs[int(dark)]
                assert _contrast(QColor(text), QColor(background)) >= 4.5
            probe = QPoint(8, row.state_badge.height() - 3)
            expected = QColor(STATE_COLORS[row.state_badge._state][int(dark)][1])
            if host is None:
                fill = row.state_badge.grab().toImage().pixelColor(probe)
                assert fill == expected
            else:
                fill = host.grab().toImage().pixelColor(row.state_badge.mapTo(host, probe))
                alpha = round(255 * opacity / 100) / 255
                for actual, front, back in zip(fill.getRgb()[:3], expected.getRgb()[:3], host.base_color.getRgb()[:3]):
                    assert abs(actual - round(front * alpha + back * (1 - alpha))) <= 1
