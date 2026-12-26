"""首次访问及后端切换时，语音设置只显示当前子页。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QGroupBox
from qfluentwidgets import SettingCardGroup, Theme

from gui.fluent_theme import set_fluent_theme
from gui.main_window import MainWindow
from gui.pages.settings_page import SPEECH_SUBPAGE_ROUTES
from gui.setting_cards import FormSettingSection
from tests.test_window_backdrop_ui import backdrop_ui


pytestmark = pytest.mark.serial


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("width", [1200, 800])
def test_speech_settings_headings_use_shared_fluent_layout(qtbot, backdrop_ui, theme, width):
    set_fluent_theme(theme)
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(width, 850 if width == 1200 else 620)
    window.show()
    settings = window.settings_page
    window.stackedWidget.setCurrentWidget(settings)
    settings.show_route("speech-whisper")
    reference = SettingCardGroup("参考标题")
    qtbot.addWidget(reference)
    for settings_route, route in SPEECH_SUBPAGE_ROUTES.items():
        settings.show_route(settings_route)
        QApplication.processEvents()
        page = settings._speech_subpages[route]
        assert not page.findChildren(QGroupBox)
        sections = [section for section in page.findChildren(FormSettingSection) if not section.isHidden()]
        # 设置页内容列较窄时表单行按宽度换行，heightForWidth 要再过一轮布局才稳定。
        qtbot.waitUntil(lambda: all(
            section.body.isHidden()
            or section.body.height() >= section.body.minimumSizeHint().height()
            for section in sections
        ))
        for section in sections:
            assert section.titleLabel.font().pixelSize() == reference.titleLabel.font().pixelSize()
            assert section.titleLabel.x() == 0
            if section.body.isHidden():
                # 可折叠分区（如「Qwen 分段与高级参数」）默认收起，正文不参与布局。
                continue
            assert section.body.x() == 0
            if not section.titleLabel.isHidden():
                # 与设置页内容头同义的分组标题已隐藏（见 SPEECH_REPEATED_HEADINGS）。
                assert section.titleLabel.geometry().bottom() < section.body.y()
            assert section.body.height() >= section.body.minimumSizeHint().height()
        capture_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
        if capture_dir:
            destination = Path(capture_dir)
            destination.mkdir(parents=True, exist_ok=True)
            assert window.grab().save(str(destination / f"settings-sections-{theme.value}-{width}-{route}.png"))


def _assert_current_subpage(settings, route: str) -> None:
    # 子项切换带快照过渡：新页在过渡期间还是隐藏的，先落定再看可见性。
    settings.finish_transitions()
    pages = settings._speech_subpages
    settings_route = next(key for key, value in SPEECH_SUBPAGE_ROUTES.items() if value == route)
    assert settings.navigation.current_route() == settings_route
    assert settings.stack.currentWidget().isAncestorOf(pages[route])
    assert {key for key, page in pages.items() if page.isVisible()} == {route}


@pytest.mark.parametrize("deferred", [True, False])
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_first_visit_and_backend_refresh_keep_only_the_current_settings_page_visible(
    qtbot, backdrop_ui, deferred, theme,
):
    set_fluent_theme(theme)
    window = MainWindow(defer_startup=deferred)
    qtbot.addWidget(window)
    window.resize(1200, 850)
    if deferred:
        window.show_when_ready()
        qtbot.waitUntil(window.isVisible)
    else:
        window.show()
    assert window._startup_complete
    assert window._startup_failures == []

    settings = window.settings_page
    window.stackedWidget.setCurrentWidget(settings)
    qtbot.waitUntil(settings.isVisible)
    settings.show_route("speech-whisper")
    QApplication.processEvents()
    _assert_current_subpage(settings, "settings")

    page = window.whisper_transcribe_page
    controls = page.speech_backend_settings
    assert [settings.navigation.items[key].text() for key in SPEECH_SUBPAGE_ROUTES] == [
        "Whisper 识别", "Whisper 质量处理", "Whisper 高级参数", "Qwen ASR", "Qwen 对齐", "自动导入",
    ]
    assert page._whisper_basic_settings_group.isVisible()
    assert not controls.model_combo.isVisible()
    assert not controls.aligner_combo.isVisible()
    before = page.serialize_speech_settings()
    for route in ("quality", "advanced", "auto-import", "settings"):
        settings.show_route(next(key for key, value in SPEECH_SUBPAGE_ROUTES.items() if value == route))
        page._refresh_speech_visibility()
        QApplication.processEvents()
        _assert_current_subpage(settings, route)

    # Refreshing a restored preference must also preserve the current page.
    settings.show_route("speech-quality")
    page.apply_speech_settings(page.serialize_speech_settings())
    QApplication.processEvents()
    _assert_current_subpage(settings, "quality")

    for settings_route, route in (("speech-qwen-asr", "qwen-settings"), ("speech-qwen-align", "text-settings")):
        settings.show_route(settings_route)
        qtbot.mouseClick(settings.navigation.items[settings_route], Qt.LeftButton)
        QApplication.processEvents()
        _assert_current_subpage(settings, route)
        assert controls.model_combo.isVisible() == (settings_route == "speech-qwen-asr")
        assert controls.aligner_combo.isVisible() == (settings_route == "speech-qwen-align")
        assert not page._whisper_basic_settings_group.isVisible()
        assert page.serialize_speech_settings() == before

    settings.show_route("speech-quality")
    _assert_current_subpage(settings, "quality")
    # Changing the task engine preserves the settings section being edited.
    controls.engine_combo.setCurrentIndex(controls.engine_combo.findData("qwen3_asr"))
    QApplication.processEvents()
    _assert_current_subpage(settings, "quality")
    assert "speech-advanced" in settings.navigation.items
    settings.show_route("speech-whisper")
    settings.finish_transitions()
    assert page._whisper_basic_settings_group.isVisible()
    controls.engine_combo.setCurrentIndex(controls.engine_combo.findData("whisper_cpp"))
    QApplication.processEvents()
    _assert_current_subpage(settings, "settings")

    assert not hasattr(controls, "task_combo")
    assert not page.sub_navigation.items["task"].isHidden()
    assert not page.sub_navigation.items["text-task"].isHidden()

    capture_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture_dir:
        destination = Path(capture_dir)
        destination.mkdir(parents=True, exist_ok=True)
        assert window.grab().save(str(destination / f"speech-first-visit-{theme.value}-{deferred}.png"))


def test_standalone_transcription_navigation_keeps_only_the_current_subpage_visible(
    qtbot, monkeypatch,
):
    from gui.pages.whisper_transcribe_page import WhisperTranscribePage

    monkeypatch.setattr(
        WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None,
    )
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.resize(1000, 800)
    page.show()
    for route in ("task", "settings", "qwen-settings", "text-settings", "quality", "advanced", "auto-import"):
        page._switch_subpage(route)
        page._refresh_speech_visibility()
        QApplication.processEvents()
        assert {key for key, child in page._subpages.items() if child.isVisible()} == {route}
