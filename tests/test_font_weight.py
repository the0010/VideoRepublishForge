from __future__ import annotations

import json

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QStyleOptionViewItem, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, FluentIcon, LineEdit, PushButton, SettingCard, Theme, qconfig

from gui.fluent_theme import apply_fluent_theme, set_fluent_theme
from gui.font_weight import font_bold_enabled, set_font_bold
from gui.main_window import MainWindow


pytestmark = pytest.mark.serial


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_bold_text_covers_fluent_children_new_controls_and_restores_sizes(qapp, qtbot, theme):
    previous_theme = qconfig.themeMode.value
    previous_bold = font_bold_enabled()
    host = QWidget()
    qtbot.addWidget(host)
    try:
        apply_fluent_theme(qapp, theme, font_bold=False)
        layout = QVBoxLayout(host)
        heading = QLabel("标题", host)
        heading.setStyleSheet("font-size: 18px; font-weight: 600;")
        card = SettingCard(FluentIcon.FONT, "字体加粗", "界面说明", host)
        button = PushButton("按钮", host)
        edit = LineEdit(host)
        for widget in (heading, card, button, edit):
            layout.addWidget(widget)
        host.show()
        QApplication.processEvents()
        labels = card.findChildren(QLabel)
        controls = [heading, *labels, button, edit]
        before = [(w.font().pixelSize(), w.font().weight(), w.styleSheet()) for w in controls]

        set_font_bold(qapp, True)
        QApplication.processEvents()
        for widget, (size, _weight, _qss) in zip(controls, before):
            assert widget.font().bold(), type(widget).__name__
            assert widget.font().pixelSize() == size

        # Fluent constructs fresh popup rows and child labels after the toggle.
        later_card = SettingCard(FluentIcon.FONT, "新标题", "新说明", host)
        layout.addWidget(later_card)
        later_combo = ComboBox(host)
        later_combo.addItems(["第一项", "第二项"])
        layout.addWidget(later_combo)
        QApplication.processEvents()
        assert all(label.font().bold() for label in later_card.findChildren(QLabel))
        qtbot.mouseClick(later_combo, Qt.LeftButton)
        QApplication.processEvents()
        assert later_combo.dropMenu.view.font().bold()
        later_combo.dropMenu.close()
        set_fluent_theme(Theme.DARK if theme == Theme.LIGHT else Theme.LIGHT)
        QApplication.processEvents()
        assert all(widget.font().bold() for widget in controls)

        set_font_bold(qapp, False)
        QApplication.processEvents()
        for widget, (size, weight, _qss) in zip(controls, before):
            assert (widget.font().pixelSize(), widget.font().weight()) == (size, weight)
        assert heading.styleSheet() == before[0][2]
        assert not later_card.titleLabel.font().bold()
    finally:
        host.close()
        set_font_bold(qapp, previous_bold)
        apply_fluent_theme(qapp, previous_theme)


def test_bold_setting_saves_once_restores_and_keeps_subtitle_edits(qapp, qtbot, monkeypatch, tmp_path):
    previous_bold = font_bold_enabled()
    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)
    window = rebuilt = None
    try:
        window = MainWindow()
        qtbot.addWidget(window)
        subtitle = tmp_path / "font.srt"
        subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nOriginal\n", encoding="utf-8")
        window.translation_controller._import_subtitle_paths([str(subtitle)], activate=True)
        document = window.translation_controller._document
        sub_id = document.subtitles[0].id
        document.set_translation(sub_id, "保留已编辑译文", window.translation_controller._post_process_settings())
        window.workspace_page.preview_table.selectRow(0)
        window.preview_font_spin.setValue(17)
        window.font_bold_switch.setChecked(False)
        QApplication.processEvents()
        saves = []
        original_save = window._settings_store.save

        def record_save(data):
            original_save(data)
            saves.append(dict(data))

        monkeypatch.setattr(window._settings_store, "save", record_save)
        window.font_bold_switch.setChecked(True)
        QApplication.processEvents()
        assert len(saves) == 1
        assert saves[0]["font_bold"] is True
        assert window._settings_store.load()["font_bold"] is True
        assert window.workspace_page.preview_table.font().bold()
        assert document.translations[sub_id] == "保留已编辑译文"
        assert window.workspace_page.preview_table.selected_rows() == [0]
        option = QStyleOptionViewItem()
        window.workspace_page.preview_table.subtitle_delegate.initStyleOption(option, window.workspace_page.preview_model.index(0, 2))
        assert option.font.bold()
        assert option.font.pixelSize() == 17
        import subforge_app.user_settings as settings_module
        assert json.loads(settings_module._LEGACY_SETTINGS_PATH.read_text(encoding="utf-8")) == window._settings_store.load()
        window.close()
        window = None
        set_font_bold(qapp, False)
        rebuilt = MainWindow()
        qtbot.addWidget(rebuilt)
        assert rebuilt.font_bold_switch.isChecked()
        assert font_bold_enabled()
        navigation_item = rebuilt.navigationInterface.widget("settingsInterface")
        navigation_item.ensurePolished()
        assert navigation_item.font().bold()
        rebuilt.font_bold_switch.setChecked(False)
        assert rebuilt._settings_store.load()["font_bold"] is False
        assert not navigation_item.font().bold()
    finally:
        for widget in (window, rebuilt):
            if widget is not None:
                widget.close()
        set_font_bold(qapp, previous_bold)
