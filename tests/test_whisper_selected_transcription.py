from __future__ import annotations

import os

import pytest
from PyQt5.QtCore import QItemSelectionModel

from gui.pages.whisper_transcribe_page import WhisperTranscribePage


def _page_with_inputs(qtbot, monkeypatch, paths):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_persist_settings", lambda: True)
    # Keep the tests at the queue boundary; no whisper subprocess is launched.
    monkeypatch.setattr(page, "_try_start_next", lambda: None)
    for path in paths:
        path.write_bytes(b"test media")
    page._add_input_paths([str(path) for path in paths], probe_metadata=False)
    return page


def test_transcription_without_selection_queues_every_row(
    qtbot, monkeypatch, tmp_path
):
    paths = [tmp_path / f"clip-{index}.wav" for index in range(3)]
    page = _page_with_inputs(qtbot, monkeypatch, paths)
    page.input_list.clearSelection()

    assert page.start_btn.text() == "转录全部 3 个文件"

    page.start_btn.click()

    assert list(page._pending_inputs) == [os.path.abspath(str(path)) for path in paths]


@pytest.mark.parametrize(
    ("selected_rows", "expected_rows"),
    [([1], [1]), ([2, 0], [0, 2])],
)
def test_selected_transcription_queues_only_selected_rows_in_list_order(
    qtbot, monkeypatch, tmp_path, selected_rows, expected_rows
):
    paths = [tmp_path / f"clip-{index}.wav" for index in range(3)]
    page = _page_with_inputs(qtbot, monkeypatch, paths)
    page.input_list.clearSelection()
    page.input_list.setCurrentItem(
        page.input_list.item(1), QItemSelectionModel.NoUpdate
    )
    for row in selected_rows:
        page.input_list.item(row).setSelected(True)

    assert page.start_btn.text() == f"转录选中 {len(selected_rows)} 个文件"
    assert page.input_list.currentRow() == 1

    page.start_btn.click()

    assert list(page._pending_inputs) == [
        os.path.abspath(str(paths[row])) for row in expected_rows
    ]


def test_selected_transcription_without_selection_does_not_start_all(
    qtbot, monkeypatch, tmp_path
):
    paths = [tmp_path / "clip.wav"]
    page = _page_with_inputs(qtbot, monkeypatch, paths)
    page.input_list.clearSelection()
    page.input_list.setCurrentItem(
        page.input_list.item(0), QItemSelectionModel.NoUpdate
    )

    page._start_selected()

    assert not page._pending_inputs
    assert "请先在列表中选择要转录的文件" in page.log_area.toPlainText()


def test_transcription_buttons_disable_for_queued_or_running_work_and_recover(
    qtbot, tmp_path
):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    queued = tmp_path / "queued.wav"
    running = tmp_path / "running.wav"

    page._enqueue_pending_inputs([str(queued)])

    assert not page.start_btn.isEnabled()
    assert page.stop_btn.isEnabled()
    assert page.run_command_stack.currentWidget() is page.stop_btn
    assert not page.stop_btn.property("danger")

    page._pending_inputs.clear()
    page._jobs = {object(): {"input": str(running)}}
    page._refresh_run_buttons()

    assert not page.start_btn.isEnabled()
    assert page.stop_btn.isEnabled()

    page._jobs.clear()
    page._finish_job()

    assert not page.start_btn.isEnabled()  # No input rows were imported.
    assert page.run_command_stack.currentWidget() is page.start_btn
    assert not page.stop_btn.isEnabled()


def test_transcription_scope_updates_after_removal_and_can_expand_to_all(qtbot, monkeypatch, tmp_path):
    paths = [tmp_path / f"clip-{index}.wav" for index in range(3)]
    page = _page_with_inputs(qtbot, monkeypatch, paths)
    page.input_list.item(1).setSelected(True)
    page._remove_selected_inputs()
    page.input_list.clearSelection()
    assert page.start_btn.text() == "转录全部 2 个文件"
    page.start_btn.click()
    assert list(page._pending_inputs) == [os.path.abspath(str(paths[i])) for i in (0, 2)]


def test_collapsed_logs_keep_recording_and_surface_input_errors(qtbot):
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    # The right content pane now consists of logs and starts expanded.
    assert not page.log_area.isHidden()
    page.log_toggle_button.click()
    assert page.log_area.isHidden()
    page._append_log("[pipeline] waiting for a producer")
    assert page.log_area.isHidden()
    page._start()
    assert "请先添加输入文件" in page.task_feedback_label.text()
    assert not page.task_feedback_label.isHidden()
    assert page.log_area.isHidden()
    page.log_toggle_button.click()
    assert not page.log_area.isHidden()
    assert "waiting for a producer" in page.log_area.toPlainText()
    assert "请先添加输入文件" in page.log_area.toPlainText()
    assert page.log_area.maximumHeight() > 112


def test_dropped_media_is_filtered_deduplicated_and_retains_task_presentation(qtbot, monkeypatch, tmp_path):
    from gui.components.transcription_input_list import PRESENTATION_ROLE
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_probe_metadata_async", lambda path: None)
    media = tmp_path / "quiet-city.wav"
    media.write_bytes(b"media")
    ignored = tmp_path / "notes.txt"
    ignored.write_text("notes", encoding="utf-8")
    page.input_list.filesDropped.emit([str(media), str(ignored), str(media), str(tmp_path)])
    assert page.input_list.count() == 1
    item = page.input_list.item(0)
    page._set_job_state(str(media), "running", progress=37)
    assert item.data(PRESENTATION_ROLE)["progress"] == 37
    assert "转录中" in item.text()
    page._set_job_state(str(media), "done", detail="quiet-city.srt")
    assert item.data(PRESENTATION_ROLE)["detail"] == "quiet-city.srt"
    assert "已完成 1" in page.task_summary_label.text()


def test_drag_import_accepts_local_files_as_copy_without_moving_sources(qtbot, monkeypatch, tmp_path):
    from PyQt5.QtCore import QMimeData, QPointF, Qt, QUrl
    from PyQt5.QtGui import QDropEvent
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_probe_metadata_async", lambda path: None)
    source = tmp_path / "quiet-city.wav"
    source.write_bytes(b"source")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source)), QUrl("https://example.test/remote.wav")])
    event = QDropEvent(QPointF(4, 4), Qt.CopyAction | Qt.MoveAction, mime, Qt.LeftButton, Qt.ShiftModifier)
    page.input_list.dropEvent(event)
    assert event.isAccepted()
    assert event.dropAction() == Qt.CopyAction
    assert page.input_list.count() == 1
    assert source.read_bytes() == b"source"
