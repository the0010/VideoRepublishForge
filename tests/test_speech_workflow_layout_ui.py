"""Two speech workspaces retain reachable commands in both themes and sizes."""

import os
from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtWidgets import QApplication, QLabel
from qfluentwidgets import Theme

from gui.fluent_theme import set_fluent_theme
from gui.design_tokens import swiss_colors
from gui.main_window import MainWindow
from gui.components.speech_text_input import SpeechTextInputDialog
from tests.test_window_backdrop_ui import backdrop_ui


pytestmark = pytest.mark.serial


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("width,height", [(800, 620), (1200, 850)])
def test_video_and_text_tabs_use_the_shared_navigation_and_fit(qtbot, backdrop_ui, tmp_path, theme, width, height):
    set_fluent_theme(theme)
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(width, height)
    window.show()
    page = window.whisper_transcribe_page
    window.stackedWidget.setCurrentWidget(page)
    window.stackedWidget.finishTransition()
    media = tmp_path / "Sample.mp4"
    media.write_bytes(b"media")
    page.add_text_pair(str(media), {"text": "A short sample text."})
    assert list(page.sub_navigation.items) == ["task", "text-task"]
    # One shared workflow heading replaces repeated task-page headings.
    title = page.findChild(QLabel, "speechWorkflowTitle")
    assert title is page.workflow_title
    assert title.font().pixelSize() == 22
    for route in ("task", "text-task"):
        page._switch_subpage(route)
        qtbot.waitUntil(lambda: page.sub_navigation.slideAni.state() == page.sub_navigation.slideAni.Stopped)
        QApplication.processEvents()
        assert not page._subpages[route].findChildren(QLabel, "speechWorkflowTitle")
        assert {name for name, child in page._subpages.items() if child.isVisible()} == {route}
        widgets = (page.add_inputs_button, page.start_btn, page.retry_qwen_time_btn) if route == "task" else (page.add_text_button, page.text_start_button, page.direct_srt_button, page.text_output_edit)
        for widget in widgets:
            assert widget.isVisible()
            assert page.rect().contains(widget.rect().translated(widget.mapTo(page, QPoint(0, 0))))
        capture = os.environ.get("VRF_UI_CAPTURE_DIR")
        if capture:
            destination = Path(capture)
            destination.mkdir(parents=True, exist_ok=True)
            assert window.grab().save(str(destination / f"speech-{route}-{theme.value}-{width}.png"))
    settings = window.settings_page
    window.stackedWidget.setCurrentWidget(settings)
    window.stackedWidget.finishTransition()
    settings.show_route("speech-qwen-asr")
    # 子项切换带快照过渡：新页在过渡期间隐藏，先落定再检查可见性。
    settings.finish_transitions()
    backend = page.speech_backend_settings
    backend.engine_combo.setCurrentIndex(backend.engine_combo.findData("qwen3_asr"))
    backend.advanced_group.toggleButton.setChecked(True)
    # A wrapped form can exceed its width-independent sizeHint during motion.
    # Wait for the disclosure to release its temporary height before checking rows.
    transition = backend.advanced_group.body._height_transition
    qtbot.waitUntil(lambda: transition.animation.state() == transition.animation.Stopped)
    QApplication.processEvents()
    scroll = settings._speech_subpages["qwen-settings"]
    scroll.ensureWidgetVisible(backend.max_tokens_spin)
    QApplication.processEvents()
    assert scroll.horizontalScrollBar().maximum() == 0
    for spin in (backend.max_batch_spin, backend.max_tokens_spin):
        row, _label = backend.advanced_form._rows[spin]
        assert row.rect().contains(spin.rect().translated(spin.mapTo(row, QPoint(0, 0))))
    capture = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture:
        assert window.grab().save(str(Path(capture) / f"speech-qwen-settings-{theme.value}-{width}.png"))
    settings.show_route("speech-qwen-align")
    settings.finish_transitions()
    QApplication.processEvents()
    scroll = settings._speech_subpages["text-settings"]
    fields = backend.text_setting_controls
    assert fields["language"].isVisible()
    assert fields["aligner_directory"].isVisible()
    scroll.ensureWidgetVisible(fields["max_tokens"])
    QApplication.processEvents()
    assert scroll.horizontalScrollBar().maximum() == 0
    if capture:
        assert window.grab().save(str(Path(capture) / f"speech-text-settings-{theme.value}-{width}.png"))
    page._set_configuration_enabled(False)
    assert not fields["language"].isEnabled()
    assert not backend.engine_combo.isEnabled()
    assert not backend.max_tokens_spin.isEnabled()
    page._set_configuration_enabled(True)
    assert fields["language"].isEnabled()
    assert backend.engine_combo.isEnabled()
    assert backend.max_tokens_spin.isEnabled()


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_text_pair_dialog_fits_and_submits_by_keyboard(qtbot, backdrop_ui, tmp_path, theme):
    set_fluent_theme(theme)
    media = tmp_path / "Sample.mp4"
    media.write_bytes(b"media")
    dialog = SpeechTextInputDialog(str(media))
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.source_combo.setCurrentIndex(dialog.source_combo.findData("paste"))
    qtbot.waitUntil(dialog.file_row.isHidden)
    dialog.text_edit.setPlainText("This is the complete original text.")
    QApplication.processEvents()
    assert dialog.width() <= 800 and dialog.height() <= 620
    assert dialog.grab().toImage().pixelColor(4, 4).name() == swiss_colors().background
    for widget in (dialog.media_edit, dialog.source_combo, dialog.text_edit, dialog.add_button):
        assert widget.isVisible()
        assert dialog.rect().contains(widget.rect().translated(widget.mapTo(dialog, QPoint(0, 0))))
    capture = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture:
        destination = Path(capture)
        destination.mkdir(parents=True, exist_ok=True)
        assert dialog.grab().save(str(destination / f"speech-text-dialog-{theme.value}.png"))
    dialog.add_button.setFocus()
    qtbot.keyClick(dialog.add_button, Qt.Key_Space)
    assert dialog.result() == dialog.Accepted
    assert dialog.text_input["text"] == "This is the complete original text."
