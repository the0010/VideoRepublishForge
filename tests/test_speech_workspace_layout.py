"""Explorer speech layout keeps object state, scope and narrow-pane access."""

from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtWidgets import QApplication, QWidget
from qfluentwidgets import Theme

from gui.animated_visibility import set_disclosure_motion
from gui.components.workspace_shell import StatusProgressBar, WorkspaceSurface
from gui.fluent_theme import set_fluent_theme
from gui.pages.whisper_transcribe_page import WhisperTranscribePage


def _page(qtbot, monkeypatch):
    monkeypatch.setattr(WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None)
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    return page


def test_workspaces_have_one_surface_and_reuse_controls(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    for route, list_widget in (("task", page.input_list), ("text-task", page.text_input_list)):
        surface = page._subpages[route]
        assert isinstance(surface, WorkspaceSurface)
        assert not any(child.property("swissCard") for child in surface.findChildren(QWidget))
        state = page._pane_states[route]
        assert state["body"].currentWidget() is state["empty"]
        assert state["pane"].isAncestorOf(list_widget)
    assert page._heading_actions.isAncestorOf(page.add_inputs_button)
    assert page._heading_actions.isAncestorOf(page.add_text_button)
    assert page.execution_card.objectName() == "transcriptionStatusBar"
    assert isinstance(page.task_progress_bar, StatusProgressBar)
    assert not page.log_area.isHidden()  # Logs occupy the right content pane.
    assert page.log_area.maximumHeight() > 112
    assert page.input_content_pane.isAncestorOf(page.log_area)

    media = tmp_path / "Synthetic.mp4"
    media.touch()
    page._add_input_paths([str(media)], probe_metadata=False)
    page.input_list.setCurrentRow(0)
    page._set_job_state(str(media), "running", progress=42)
    assert page.input_body_stack.currentWidget() is page.input_pane_splitter
    assert page.current_input_title.text() == media.name
    assert page.current_input_detail.text() == f"转录中 42% · {media.parent}"
    assert page.current_input_detail.toolTip() == page.current_input_detail.text()
    opened = []
    page._open_url = lambda url: opened.append(url.toLocalFile())
    page.open_input_folder_button.click()
    assert [Path(path) for path in opened] == [media.parent]
    page._show_all_logs()
    assert page.current_input_title.text() == "全部文件"
    assert not page.open_input_folder_button.isEnabled()
    page._clear_inputs()
    assert page.input_body_stack.currentWidget() is page._pane_states["task"]["empty"]

    page.add_text_pair(str(media), {"text": "Complete synthetic text."})
    page.text_input_list.setCurrentRow(0)
    assert page.text_body_stack.currentWidget() is page.text_pane_splitter
    assert page.current_text_source.text() == "手动文本"
    assert page.current_text_media.text() == str(media)
    assert page.current_text_title.text() == f"手动文本 → {media.name}"
    page._remove_text_inputs()
    assert page.text_body_stack.currentWidget() is page._pane_states["text-task"]["empty"]


@pytest.mark.serial
def test_text_log_link_reveals_logs_without_importing_video_rows(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    page.take_settings_subpages()
    media = tmp_path / "Synthetic.mp4"
    media.touch()
    page.add_text_pair(str(media), {"text": "Complete synthetic text."})
    page.text_input_list.setCurrentRow(0)
    page._append_log("[alignment] synthetic text log", job={"input": str(media)})
    page._switch_subpage("text-task")
    page.resize(1000, 700)
    page.show()
    qtbot.waitExposed(page)
    page.text_view_log_button.click()
    QApplication.processEvents()
    assert page.input_list.count() == 0
    assert page.subpage_stack.currentWidget() is page._subpages["task"]
    assert page.log_area.isVisible()
    assert "synthetic text log" in page.log_area.toPlainText()
    assert page.input_card.isHidden()
    assert not page.btn_toggle_input_pane.isVisible()
    for width in (680, 1100):
        page.resize(width, 700)
        QApplication.processEvents()
        assert page.log_area.isVisible()
        assert page.input_card.isHidden()
        assert not page.btn_toggle_input_pane.isVisible()
        assert page._subpages["task"]._file_pane is None
    page._clear_inputs()
    assert page.input_body_stack.currentWidget() is page._pane_states["task"]["empty"]


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("route", ["task", "text-task"])
def test_narrow_drawer_selection_escape_and_reduced_motion(qtbot, monkeypatch, tmp_path, theme, route):
    set_fluent_theme(theme)
    page = _page(qtbot, monkeypatch)
    page.take_settings_subpages()
    media = tmp_path / "Synthetic.mp4"
    media.touch()
    page._add_input_paths([str(media)], probe_metadata=False)
    page.add_text_pair(str(media), {"text": "Complete synthetic text."})
    page.resize(680, 580)
    page._switch_subpage(route)
    page.show()
    qtbot.waitExposed(page)
    QApplication.processEvents()
    text_task = route == "text-task"
    state = page._pane_states[route]
    assert state["collapsed"]
    assert state["toggle"].isVisible()
    page.open_input_drawer(text_task=text_task)
    assert state["animation"].state() == state["animation"].Running
    # Changing the preference completes an already-running animation immediately.
    set_disclosure_motion(page, False)
    assert state["animation"].state() == state["animation"].Stopped
    assert state["drawer"].pos() == state["body"].pos()
    listing = page.text_input_list if text_task else page.input_list
    qtbot.mouseClick(listing.viewport(), Qt.LeftButton, pos=listing.visualItemRect(listing.item(0)).center())
    assert not state["open"]
    assert state["drawer"].isHidden()
    page.open_input_drawer(text_task=text_task)
    qtbot.keyClick(listing, Qt.Key_Escape)
    assert not state["open"]
    assert state["toggle"].hasFocus()
    page.resize(1100, 700)
    QApplication.processEvents()
    assert not state["collapsed"]
    assert listing.parentWidget() is state["pane"]
    assert state["splitter"].widget(0) is state["pane"]
    command = page.text_start_button if text_task else page.start_btn
    assert command.isVisible()
    assert page.rect().contains(command.rect().translated(command.mapTo(page, QPoint())))
    if not text_task:
        assert page.status_label.isVisible()
        assert page.status_label.width() >= page.status_label.fontMetrics().horizontalAdvance("就绪")
