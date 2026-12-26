from __future__ import annotations

import json
import os
import weakref
from pathlib import Path

import pytest
from PyQt5 import sip
from PyQt5.QtCore import QEvent, QSize, Qt
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication, QColorDialog, QDialog, QLabel, QWidget
from qfluentwidgets import LineEdit, PrimaryPushButton, PushButton, Theme, qconfig

from gui import accent_color_picker as picker_module
from gui.accent_color_picker import AccentColorPicker
from gui.design_tokens import get_accent_color, swiss_colors
from gui.fluent_theme import (
    apply_danger_button_style,
    apply_fluent_theme,
    apply_primary_button_style,
    set_fluent_accent_color,
    set_fluent_theme,
    theme_change_notifier,
)
from gui.main_window import MainWindow
from gui.translation_task_manager_dialog import TranslationTaskManagerDialog
from subforge_app.accent_colors import ACCENT_PRESETS, DEFAULT_ACCENT_COLOR


pytestmark = pytest.mark.serial


def _contains_color(pixmap, color: str) -> bool:
    if pixmap.isNull():
        return False
    expected = QColor(color).rgb()
    image = pixmap.toImage()
    return any(
        image.pixelColor(x, y).rgb() == expected
        for y in range(image.height())
        for x in range(image.width())
    )


def _maybe_capture(window: MainWindow, name: str) -> None:
    configured_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
    if not configured_dir:
        return
    capture_dir = Path(configured_dir)
    if not capture_dir.is_absolute():
        pytest.fail("VRF_UI_CAPTURE_DIR must be an absolute path")
    capture_dir.mkdir(parents=True, exist_ok=True)
    destination = capture_dir / f"{name}.png"
    assert window.grab().save(str(destination)), f"could not save {destination}"


def _assert_transparent_logo_holes(pixmap):
    image = pixmap.toImage()
    for x in (0.35, 0.75):
        assert image.pixelColor(round(image.width() * x), image.height() // 2).alpha() == 0


@pytest.mark.parametrize("dark", [False, True], ids=["light-picker", "dark-picker"])
def test_preset_dropdown_and_swatches_save_one_shared_color_once(
    qapp, qtbot, monkeypatch, dark,
) -> None:
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    window = None
    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)
    try:
        window = MainWindow()
        qtbot.addWidget(window)
        window.resize(1200, 850)
        window.show()
        window.switchTo(window.settings_page)
        window.settings_page.show_route("appearance")
        qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
        active_theme = Theme.DARK if dark else Theme.LIGHT
        set_fluent_theme(active_theme)
        set_fluent_accent_color("#123456")
        QApplication.processEvents()
        combo = window.accent_preset_combo
        assert window.accent_color_picker._buttons[0].toolTip().endswith("#F16B52")
        assert not hasattr(window, "accent_color_dark_picker")
        picker = window.accent_color_picker
        assert len(window.findChildren(AccentColorPicker)) == 1
        saves = []
        original_save = window._settings_store.save

        def record_save(data):
            original_save(data)
            saves.append(dict(data))

        monkeypatch.setattr(window._settings_store, "save", record_save)
        for index, preset in enumerate(ACCENT_PRESETS, 1):
            before = len(saves)
            notifications = QSignalSpy(theme_change_notifier().theme_changed)
            qtbot.mouseClick(combo, Qt.LeftButton)
            menu = combo.dropMenu
            assert menu is not None
            item = menu.view.item(index)
            qtbot.mouseClick(menu.view.viewport(), Qt.LeftButton,
                             pos=menu.view.visualItemRect(item).center())
            QApplication.processEvents()
            assert len(saves) == before + 1
            assert len(notifications) == 1
            assert get_accent_color() == preset.color
            assert swiss_colors(False).accent == swiss_colors(True).accent == preset.color
            assert combo.currentIndex() == index
            assert window.accent_color_picker._buttons[index - 1].isChecked()
            assert picker.color() == preset.color
            assert qconfig.themeMode.value == active_theme
            assert qconfig.get(qconfig.themeColor).name() == picker.color()
            saved = window._settings_store.load()
            assert saved["accent_color"] == preset.color
            assert "accent_color_dark" not in saved
            if index == 1:
                _maybe_capture(window, f"appearance-preset-{active_theme.value.lower()}")

        # Swatches use the same preset in both themes.
        before = len(saves)
        qtbot.mouseClick(picker._buttons[1], Qt.LeftButton)
        assert picker.color() == "#6b9ff8"
        assert combo.currentIndex() == 2
        assert len(saves) == before + 1
        combo.setCurrentIndex(len(ACCENT_PRESETS))
        assert get_accent_color() == ACCENT_PRESETS[-1].color
        assert swiss_colors(True).accent == ACCENT_PRESETS[-1].color
        window._save_ui_settings()
        import subforge_app.user_settings as settings_module
        assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == window._settings_store.load()
    finally:
        if window is not None:
            window.close()
            QApplication.processEvents()
        apply_fluent_theme(qapp, previous_theme, accent_color=previous_accent)
        qapp.setPalette(previous_palette)


def test_accent_picker_updates_theme_and_persists_without_losing_workspace(
    qapp, qtbot, monkeypatch, tmp_path
) -> None:
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    window = None
    rebuilt = None

    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)

    try:
        apply_fluent_theme(qapp, Theme.LIGHT, accent_color=DEFAULT_ACCENT_COLOR)
        window = MainWindow()
        qtbot.addWidget(window)
        # Check exact accent/semantic pigments here; translucent composition is
        # covered by the control-opacity pixel tests.
        window.window_control_opacity_spin.setValue(100)
        window.resize(1200, 850)
        window.show()
        QApplication.processEvents()

        picker = window.accent_color_picker
        assert isinstance(picker, AccentColorPicker)
        assert len(picker._buttons) == 6
        assert picker.custom_button.text() == "自定义…"
        assert picker._buttons[0].toolTip().startswith("朱红")
        assert all(button.isCheckable() for button in picker._buttons)

        subtitle_path = tmp_path / "accent-state.srt"
        subtitle_path.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nOriginal one\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nOriginal two\n",
            encoding="utf-8",
        )
        window.translation_controller._import_subtitle_paths([str(subtitle_path)], activate=True)
        qtbot.waitUntil(lambda: window.translation_controller._document is not None)
        document = window.translation_controller._document
        document.set_translation(
            document.subtitles[0].id,
            "保留这条已编辑字幕",
            window.translation_controller._post_process_settings(),
        )
        window.translation_controller._refresh_preview_rows([document.subtitles[0].id])
        window.workspace_page.preview_table.selectRow(0)
        QApplication.processEvents()
        edited_text = document.translations[document.subtitles[0].id]
        selected_rows = window.workspace_page.preview_table.selected_rows()

        window.switchTo(window.settings_page)
        window.settings_page.show_route("appearance")
        qtbot.waitUntil(lambda: not window.stackedWidget.view._transition_active)
        QApplication.processEvents()
        assert window.settings_page.navigation.current_route() == "appearance"
        assert picker.isVisible()
        current_page = window.stackedWidget.currentWidget()

        hidden_host = QWidget(window)
        hidden_host.setObjectName("accentLazyStyleProbe")
        hidden_host.setGeometry(18, 90, 260, 92)
        primary = PrimaryPushButton("动态主按钮", hidden_host)
        primary.setGeometry(0, 0, 170, 38)
        apply_primary_button_style(primary)
        line_edit = LineEdit(hidden_host)
        line_edit.setGeometry(0, 48, 190, 34)
        line_edit.ensurePolished()
        hidden_host.hide()

        preset_notifications = QSignalSpy(picker.color_changed)
        qtbot.mouseClick(picker._buttons[1], Qt.LeftButton)
        QApplication.processEvents()
        light = swiss_colors(False)
        assert [list(arguments) for arguments in preset_notifications] == [["#6b9ff8"]]
        assert get_accent_color() == "#6b9ff8"
        assert light.accent == "#6b9ff8"
        assert picker.color() == "#6b9ff8"
        assert window.stackedWidget.currentWidget() is current_page
        assert window.navigationInterface.widget("settingsInterface").isSelected
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            assert qapp.palette().color(group, QPalette.Link).name() == light.accent_text
            assert qapp.palette().color(group, QPalette.LinkVisited).name() == light.accent_text
        assert document.translations[document.subtitles[0].id] == edited_text
        assert window.workspace_page.preview_table.selected_rows() == selected_rows

        navigation_item = window.navigationInterface.items["settingsInterface"]
        assert _contains_color(
            navigation_item.grab().copy(0, 0, 5, navigation_item.height()),
            light.accent,
        )
        brand_icon = window.findChild(QLabel, "swissBrandIcon")
        assert brand_icon is not None and brand_icon.pixmap() is not None
        assert _contains_color(brand_icon.pixmap(), light.accent)
        _assert_transparent_logo_holes(brand_icon.pixmap())
        app_icon = window.windowIcon().pixmap(QSize(128, 128))
        assert _contains_color(app_icon, "#cd3e28")
        _assert_transparent_logo_holes(app_icon)

        hidden_host.show()
        QApplication.processEvents()
        first_paint = primary.grab()
        assert f"background-color: {light.accent}" in primary.styleSheet()
        assert _contains_color(first_paint, light.accent)

        danger = PushButton("危险操作", hidden_host)
        danger.setProperty("danger", True)
        danger.setGeometry(0, 48, 140, 34)
        apply_danger_button_style(danger)
        danger.show()
        QApplication.processEvents()
        danger_paint = danger.grab()
        assert f"background-color: {light.danger_soft}" in danger.styleSheet()
        assert f"border: 1px solid {light.danger}" in danger.styleSheet()
        assert _contains_color(danger_paint, light.danger_soft)

        notifications = QSignalSpy(theme_change_notifier().theme_changed)
        assert set_fluent_accent_color(" #6B9FF8 ") is False
        assert len(notifications) == 0

        hidden_host.hide()
        set_fluent_theme(Theme.DARK)
        QApplication.processEvents()
        hidden_host.show()
        QApplication.processEvents()
        dark = swiss_colors(True)
        assert dark.accent == light.accent == "#6b9ff8"
        assert _contains_color(brand_icon.pixmap(), dark.accent)
        _assert_transparent_logo_holes(brand_icon.pixmap())
        assert qconfig.get(qconfig.themeColor).name() == dark.accent
        assert _contains_color(picker._buttons[1].grab(), "#6b9ff8")
        assert get_accent_color() == "#6b9ff8"
        dark_first_paint = primary.grab()
        assert f"background-color: {dark.accent}" in primary.styleSheet()
        assert _contains_color(dark_first_paint, dark.accent)
        danger_dark_paint = danger.grab()
        assert f"background-color: {dark.danger_soft}" in danger.styleSheet()
        assert f"border: 1px solid {dark.danger}" in danger.styleSheet()
        assert _contains_color(danger_dark_paint, dark.danger_soft)
        hidden_host.hide()
        _maybe_capture(window, "appearance-blue-dark")

        hidden_host.show()
        QApplication.setActiveWindow(window)
        line_edit.setFocus(Qt.OtherFocusReason)
        QApplication.processEvents()
        assert line_edit.hasFocus()
        focused_line_paint = line_edit.grab()
        assert f"border: 1px solid {dark.accent}" in line_edit.styleSheet()
        assert line_edit.focusedBorderColor().name() == dark.accent
        assert _contains_color(focused_line_paint, dark.accent)
        hidden_host.hide()
        set_fluent_theme(Theme.LIGHT)
        QApplication.processEvents()
        hidden_host.show()
        QApplication.processEvents()
        light_return_paint = primary.grab()
        assert f"background-color: {light.accent}" in primary.styleSheet()
        assert _contains_color(light_return_paint, light.accent)
        danger_light_paint = danger.grab()
        assert f"background-color: {light.danger_soft}" in danger.styleSheet()
        assert f"border: 1px solid {light.danger}" in danger.styleSheet()
        assert _contains_color(danger_light_paint, light.danger_soft)
        hidden_host.hide()
        _maybe_capture(window, "appearance-blue-light")
        hidden_host.show()

        settings_module = __import__("subforge_app.user_settings", fromlist=["_LEGACY_SETTINGS_PATH"])
        snapshot_path = settings_module._LEGACY_SETTINGS_PATH
        saved = window._settings_store.load()
        assert saved["accent_color"] == "#6b9ff8"
        assert "accent_color_light" not in saved
        assert "accent_color_dark" not in saved
        assert json.loads(snapshot_path.read_text(encoding="utf-8")) == saved

        dialog_observations = []
        custom_color = "#27a6d2"

        def accept_custom(dialog, label, owner):
            assert label == "AccentColorDialog"
            assert owner is window
            assert dialog.parentWidget() is window
            assert isinstance(dialog, QColorDialog)
            assert dialog.isWindow()
            assert not dialog.windowFlags() & Qt.FramelessWindowHint
            assert not dialog.testOption(QColorDialog.ShowAlphaChannel)
            dialog_observations.append((dialog.windowFlags(), dialog.parentWidget()))
            dialog.setCurrentColor(QColor(custom_color))
            dialog.accept()
            return QDialog.Accepted

        monkeypatch.setattr(picker_module, "exec_modal", accept_custom)
        picker.custom_button.click()
        QApplication.processEvents()
        assert dialog_observations
        assert picker.color() == "#27a6d2"
        assert get_accent_color() == "#27a6d2"
        assert window._settings_store.load()["accent_color"] == "#27a6d2"

        accepted_state = get_accent_color()

        cancelled_dialog_refs = []

        def reject_custom(dialog, _label, _owner):
            dialog.setCurrentColor(QColor("#e04a8b"))
            cancelled_dialog_refs.append(weakref.ref(dialog))
            return QDialog.Rejected

        monkeypatch.setattr(picker_module, "exec_modal", reject_custom)
        picker.custom_button.click()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()
        assert picker.color() == accepted_state
        assert get_accent_color() == accepted_state
        assert window._settings_store.load()["accent_color"] == accepted_state
        cancelled_dialog = cancelled_dialog_refs[0]()
        assert cancelled_dialog is None or sip.isdeleted(cancelled_dialog)

        # Editing the same picker in dark mode changes the shared preference.
        set_fluent_theme(Theme.DARK)
        monkeypatch.setattr(picker_module, "exec_modal", accept_custom)
        custom_color = "#6e40b7"
        picker.custom_button.click()
        accepted_state = custom_color
        assert get_accent_color() == custom_color
        assert swiss_colors(False).accent == swiss_colors(True).accent == custom_color
        assert window._settings_store.load()["accent_color"] == custom_color

        window._save_ui_settings()
        assert json.loads(snapshot_path.read_text(encoding="utf-8")) == window._settings_store.load()
        window.close()
        QApplication.processEvents()
        window = None

        set_fluent_accent_color(DEFAULT_ACCENT_COLOR)
        rebuilt = MainWindow()
        qtbot.addWidget(rebuilt)
        assert get_accent_color() == accepted_state
        assert rebuilt.accent_color_picker.color() == accepted_state
    finally:
        if rebuilt is not None:
            rebuilt.close()
            QApplication.processEvents()
        if window is not None:
            window.close()
            QApplication.processEvents()
        set_fluent_accent_color(previous_accent)
        if qconfig.themeMode.value != previous_theme:
            apply_fluent_theme(qapp, previous_theme)
        qapp.setPalette(previous_palette)
        QApplication.processEvents()


@pytest.mark.parametrize("raw_color", ["#ffffff", "#000000"], ids=["white", "black"])
def test_hidden_custom_accent_controls_use_current_tokens_on_first_paint(
    qapp, qtbot, raw_color
) -> None:
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(260, 170)
    try:
        apply_fluent_theme(qapp, Theme.LIGHT, accent_color=DEFAULT_ACCENT_COLOR)
        primary = PrimaryPushButton("Primary action", host)
        primary.setGeometry(12, 12, 210, 38)
        apply_primary_button_style(primary)
        line_edit = LineEdit(host)
        line_edit.setGeometry(12, 62, 210, 34)
        line_edit.ensurePolished()

        for theme in (Theme.LIGHT, Theme.DARK):
            host.hide()
            set_fluent_accent_color(raw_color)
            set_fluent_theme(theme)
            colors = swiss_colors(theme == Theme.DARK)
            assert get_accent_color() == raw_color
            assert colors.accent == raw_color
            host.show()
            QApplication.processEvents()
            QApplication.setActiveWindow(host)
            line_edit.setFocus(Qt.OtherFocusReason)
            assert line_edit.hasFocus()

            primary_paint = primary.grab()
            assert f"background-color: {colors.accent}" in primary.styleSheet()
            assert f"color: {colors.on_accent}" in primary.styleSheet()
            assert _contains_color(primary_paint, colors.accent)
            assert _contains_color(primary_paint, colors.on_accent)
            line_paint = line_edit.grab()
            assert f"border: 1px solid {colors.accent}" in line_edit.styleSheet()
            assert line_edit.focusedBorderColor().name() == colors.accent
            assert _contains_color(line_paint, colors.accent)
            for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
                assert qapp.palette().color(group, QPalette.Link).name() == colors.accent_text
                assert qapp.palette().color(group, QPalette.LinkVisited).name() == colors.accent_text
    finally:
        host.close()
        set_fluent_accent_color(previous_accent)
        apply_fluent_theme(qapp, previous_theme)
        qapp.setPalette(previous_palette)
        QApplication.processEvents()


def test_task_manager_continue_button_uses_swiss_accent(qapp, qtbot) -> None:
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    dialog = None
    try:
        apply_fluent_theme(qapp, Theme.LIGHT, accent_color=DEFAULT_ACCENT_COLOR)
        dialog = TranslationTaskManagerDialog()
        qtbot.addWidget(dialog)
        dialog.btn_continue.setEnabled(True)
        for color in (DEFAULT_ACCENT_COLOR, "#2563eb", "#000000", "#ffffff"):
            set_fluent_accent_color(color)
            for theme in (Theme.LIGHT, Theme.DARK):
                set_fluent_theme(theme)
                QApplication.processEvents()
                colors = swiss_colors(theme == Theme.DARK)
                button = dialog.btn_continue
                paint = button.grab()
                assert f"background-color: {colors.accent}" in button.styleSheet()
                assert f"color: {colors.on_accent}" in button.styleSheet()
                assert _contains_color(paint, colors.accent)
                assert _contains_color(paint, colors.on_accent)
    finally:
        if dialog is not None:
            dialog.close()
        apply_fluent_theme(qapp, previous_theme, accent_color=previous_accent)
        qapp.setPalette(previous_palette)
        QApplication.processEvents()
