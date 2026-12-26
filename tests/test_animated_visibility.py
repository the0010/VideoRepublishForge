"""Real disclosure motion, reversal, reduced motion and settings reachability."""

from pathlib import Path
import os

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import LineEdit, Theme

from gui.animated_visibility import set_animated_visible, set_disclosure_motion
from gui.fluent_theme import apply_local_qss, set_fluent_theme
from gui.main_window import MainWindow
from gui.setting_cards import FormSettingSection, SettingForm
from tests.test_window_backdrop_ui import backdrop_ui


pytestmark = pytest.mark.serial


def test_disclosure_moves_through_intermediate_heights_and_reverses(qtbot, backdrop_ui):
    host = QWidget()
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    section = FormSettingSection("设置", collapsible=True)
    QVBoxLayout(section.body).addWidget(QLabel("内容\n第二行\n第三行\n第四行"))
    layout.addWidget(section)
    layout.addStretch()
    host.resize(520, 400)
    host.show()
    QApplication.processEvents()
    original_height = section.body.height()
    section.toggleButton.click()
    transition = section.body._height_transition
    qtbot.waitUntil(lambda: 0 < section.body.height() < original_height)
    assert not section.body.isHidden()
    intermediate = section.body.height()
    section.toggleButton.click()
    assert abs(section.body.height() - intermediate) <= 2
    qtbot.waitUntil(lambda: transition.animation.state() == transition.animation.Stopped)
    assert section.body.isVisible()
    assert section.body.height() == original_height
    section.toggleButton.click()
    qtbot.waitUntil(section.body.isHidden)
    assert section.toggleButton.isVisible()
    qtbot.keyClick(section.toggleButton, Qt.Key_Space)
    qtbot.waitUntil(lambda: section.body.isVisible() and section.body.height() == original_height)


def test_reduced_motion_finishes_inflight_disclosure_and_keeps_content(qtbot, backdrop_ui):
    host = QWidget()
    qtbot.addWidget(host)
    body = QLabel("任务进度保持可见", host)
    body.setFixedHeight(100)
    QVBoxLayout(host).addWidget(body)
    host.show()
    QApplication.processEvents()
    set_animated_visible(body, False)
    assert body._height_transition.animation.state() == body._height_transition.animation.Running
    set_disclosure_motion(host, False)
    assert body.isHidden()
    assert body.minimumHeight() == body.maximumHeight() == 100
    set_animated_visible(body, True)
    assert body.isVisible()
    assert body.height() == 100
    assert body.text() == "任务进度保持可见"
    assert body._height_transition.animation.state() == body._height_transition.animation.Stopped


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("width,height", [(420, 800), (800, 620), (420, 260)])
def test_first_expansion_measures_wrapped_text_at_the_actual_width(
    qtbot, backdrop_ui, theme, width, height
):
    set_fluent_theme(theme)
    host = QWidget()
    qtbot.addWidget(host)
    section = FormSettingSection("长说明", collapsible=True)
    label = QLabel("这是需要随窗口宽度换行的设置说明。" * 20)
    label.setWordWrap(True)
    QVBoxLayout(section.body).addWidget(label)
    layout = QVBoxLayout(host)
    layout.addWidget(section)
    layout.addStretch()
    section.toggleButton.setChecked(False)
    host.resize(width, height)
    host.show()
    QApplication.processEvents()
    section.toggleButton.click()
    transition = section.body._height_transition
    assert section.body.height() == 0
    target = transition.animation.endValue()
    # Qt applies the posted parent-layout request after animation.finished.
    qtbot.waitUntil(lambda: transition.animation.state() == transition.animation.Stopped
                    and label.height() >= label.heightForWidth(label.width()))
    assert abs(target - section.body.height()) <= 2
    assert label.height() >= label.heightForWidth(label.width())


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_final_disclosure_frame_reaches_layout_before_releasing_height(qtbot, backdrop_ui, theme):
    set_fluent_theme(theme)
    host = QWidget()
    qtbot.addWidget(host)
    apply_local_qss(host)
    section = FormSettingSection("长说明", collapsible=True)
    original_bounds = (section.body.minimumHeight(), section.body.maximumHeight())
    label = QLabel("这是需要随窗口宽度换行的设置说明。" * 20)
    label.setWordWrap(True)
    QVBoxLayout(section.body).addWidget(label)
    layout = QVBoxLayout(host)
    layout.addWidget(section)
    layout.addStretch()
    section.toggleButton.setChecked(False)
    host.resize(420, 260)
    host.show()
    QApplication.processEvents()
    section.toggleButton.click()
    transition = section.body._height_transition
    # Deliver the last two frames separately. The parent must consume the final
    # constrained height before finished restores the original minimum/maximum.
    transition.animation.setCurrentTime(transition.animation.duration() * 9 // 10)
    QApplication.processEvents()
    transition.animation.setCurrentTime(transition.animation.duration())
    QApplication.processEvents()
    qtbot.waitUntil(lambda: transition.animation.state() == transition.animation.Stopped
                    and label.height() >= label.heightForWidth(label.width()))
    assert (section.body.minimumHeight(), section.body.maximumHeight()) == original_bounds
    assert abs(transition.animation.endValue() - section.body.height()) <= 2


def test_setting_explanations_wrap_without_clipping_in_a_narrow_section(qtbot, backdrop_ui):
    section = FormSettingSection("设置说明", collapsible=True)
    qtbot.addWidget(section)
    SettingForm(section.body).addRow("模型目录", LineEdit(), "这是一段需要随窗口宽度换行的常驻设置说明。" * 12)
    section.resize(420, section.sizeHint().height())
    section.show()
    description = next(label for label in section.body.findChildren(QLabel) if label.property("muted"))
    qtbot.waitUntil(lambda: description.height() >= description.heightForWidth(description.width()))
    assert description.sizePolicy().hasHeightForWidth()


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("width,height", [(800, 620), (1200, 850)])
def test_speech_settings_rows_and_commands_fit_both_themes(qtbot, backdrop_ui, theme, width, height):
    set_fluent_theme(theme)
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(width, height)
    window.show()
    settings = window.settings_page
    window.stackedWidget.setCurrentWidget(settings)
    settings.show_route("speech-engine")
    settings.finish_transitions()
    QApplication.processEvents()
    page = window.whisper_transcribe_page
    controls = page.speech_backend_settings
    controls.engine_combo.setFocus()
    qtbot.keyClick(controls.engine_combo, Qt.Key_Tab)
    assert controls.component_page_button.hasFocus()
    assert settings.rect().contains(
        controls.component_page_button.mapTo(settings, controls.component_page_button.rect().bottomRight())
    )
    settings.show_route("speech-whisper")
    settings.finish_transitions()
    QApplication.processEvents()
    scroll = settings._speech_subpages["settings"]
    assert isinstance(scroll, QScrollArea)
    assert scroll.horizontalScrollBar().maximum() == 0
    assert page.save_btn.isVisible()
    assert settings.rect().contains(page.save_btn.mapTo(settings, page.save_btn.rect().bottomRight()))
    for field, (row, label) in page._whisper_basic_settings_group.body.layout()._rows.items():
        assert row.rect().contains(field.rect().translated(field.mapTo(row, field.rect().topLeft())))
        assert row.rect().contains(label.geometry())
        assert field.height() >= field.minimumSizeHint().height()
    QApplication.processEvents()
    first = page._whisper_basic_settings_group.toggleButton
    first.setFocus()
    assert first.hasFocus()
    capture = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture:
        destination = Path(capture)
        destination.mkdir(parents=True, exist_ok=True)
        scroll.verticalScrollBar().setValue(0)
        QApplication.processEvents()
        assert window.grab().save(str(destination / f"speech-redesign-{theme.value}-{width}.png"))
    controls.engine_combo.setCurrentIndex(controls.engine_combo.findData("qwen3_asr"))
    assert page._whisper_basic_settings_group.isVisible()
    settings.show_route("speech-qwen-asr")
    settings.finish_transitions()
    QApplication.processEvents()
    assert not page._whisper_basic_settings_group.isVisible()
    scroll = settings._speech_subpages["qwen-settings"]
    assert controls.model_combo.isVisible()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert not hasattr(controls, "task_combo")
    # 推理批大小与最大 token 位于默认收起的「Qwen 分段与高级参数」。
    assert not controls.max_batch_spin.isVisible()
    controls.advanced_group.toggleButton.setChecked(True)
    qtbot.waitUntil(controls.max_batch_spin.isVisible)
    assert controls.max_tokens_spin.isVisible()
