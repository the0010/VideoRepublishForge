import copy
from pathlib import Path

import pytest
from PyQt5.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QCloseEvent, QMouseEvent
from PyQt5.QtWidgets import QApplication, QWidget

import gui.main_window as main_window_module
import gui.translation_workspace_controller as controller_module
from gui.main_window import MainWindow
from gui.translation_workspace_controller import TranslationWorkspaceController
from core.subtitles.model import TranslationInput
from subforge_app.run_snapshot import TranslationRunSnapshot
from gui.translation_workspace_model import TranslationRequest, ACTION_RESUME_MISSING, ACTION_RETRANSLATE_ROWS
from gui.subtitle_table import COL_TRANSLATION
from gui.components.translation_document_list import _META_ROLE as _DOCUMENT_META_ROLE
from subforge_app.progress_events import PHASE_CANCELLED, PHASE_PLANNED, PHASE_RUNNING, TranslationProgress


SRT = "1\n00:00:00,000 --> 00:00:01,000\nHello\n\n2\n00:00:01,000 --> 00:00:02,000\nWorld\n"


class Worker(QObject):
    log_signal = pyqtSignal(str)
    progress_signal = pyqtSignal(object)
    batch_signal = pyqtSignal(object)
    loaded_signal = pyqtSignal()
    file_start_signal = pyqtSignal(str)
    file_done_signal = pyqtSignal(str, dict, str, object)
    finished_signal = pyqtSignal(object, bool)
    error_signal = pyqtSignal(str)
    finished = pyqtSignal()
    started = pyqtSignal()
    fail_start = False

    def __init__(self, **kwargs):
        super().__init__()
        self.snapshot = kwargs["snapshot"]
        self.run_id = self.snapshot.run_id
        self.srt_paths = kwargs["srt_paths"]
        self.task_inputs = kwargs["task_inputs"]
        self.progress_cache = kwargs["progress_cache"]
        self.running = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("controlled start failure")
        self.running = True

    def isRunning(self):
        return self.running

    def request_stop(self):
        self.running = False


class ControlledVideoLinkDispatcher:
    def __init__(self):
        self.pending = []

    def __call__(self, operation, callback):
        self.pending.append((operation, callback))

    def finish(self, index=0):
        operation, callback = self.pending.pop(index)
        callback(operation())


def _finish_video_link(controller, dispatcher, qtbot, document_id):
    for _ in range(4):
        if controller.result_for(document_id).state == "linked":
            return
        qtbot.waitUntil(lambda: bool(dispatcher.pending)
            or controller.result_for(document_id).state == "linked")
        if controller.result_for(document_id).state == "linked":
            return
        dispatcher.finish()
        controller._pump()
    qtbot.waitUntil(lambda: controller.result_for(document_id).state == "linked")


@pytest.fixture
def execution_window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(controller_module, "BatchTranslateWorker", Worker)
    monkeypatch.setattr(controller_module, "ask", lambda *args, **kwargs: True)
    window = MainWindow()
    qtbot.addWidget(window)
    window.api_config.base_url = "https://example.test/v1"
    window.api_config.model = "test-model"
    window.api_config.api_key = "synthetic-test-key"
    window.chk_auto_export.setChecked(False)
    source = tmp_path / "source.srt"
    source.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    window.translation_controller._document.set_translation(1, "previous", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    yield window
    worker = window.translation_controller._batch_worker
    if worker:
        window.translation_controller._translation_tasks.finish(window.translation_controller._translation_tasks.task_for_worker(worker), controller_module.TaskOutcome.CANCELLED)
        worker.running = False
        window.translation_controller._on_batch_worker_finished(worker)


def test_filename_cancellation_keeps_previous_translations(execution_window, monkeypatch):
    window = execution_window
    window.chk_auto_export.setChecked(True)
    pending = []
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems", lambda paths, ready, cancel: pending.append(cancel))
    window.translation_controller._on_retranslate_current_full()
    assert window.translation_controller._document.translations[1] == "previous"
    assert len(pending) == 1
    pending[0]()
    assert window.translation_controller._document.translations[1] == "previous"
    assert window.translation_controller._translation_tasks.active_task() is None


def test_failed_worker_start_keeps_previous_translations(execution_window, monkeypatch):
    window = execution_window
    monkeypatch.setattr(Worker, "fail_start", True)
    window.translation_controller._on_retranslate_current_full()
    assert window.translation_controller._document.translations[1] == "previous"
    assert window.translation_controller._translation_tasks.active_task() is None


def test_frozen_input_preparation_failure_releases_registry_and_keeps_translation(execution_window, monkeypatch):
    window = execution_window
    def fail_input(*args, **kwargs):
        raise ValueError("controlled input failure")
    monkeypatch.setattr(window.translation_controller, "_task_input_for", fail_input)
    window.translation_controller._on_retranslate_current_full()
    assert window.translation_controller._document.translations[1] == "previous"
    assert window.translation_controller._translation_tasks.active_task() is None
    assert window.translation_controller._batch_start_pending is False


def test_batch_running_progress_marks_only_its_file_and_rejects_late_events(execution_window, tmp_path):
    window = execution_window
    first_path = window.translation_controller._document.path
    second = tmp_path / "queued.srt"
    second.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(second)], activate=True)
    second_path = window.translation_controller._document.path
    manager = window.translation_controller._translation_session_manager
    ids = tuple(manager.document_id_for_path(path) for path in (first_path, second_path))
    window.translation_controller._submit_translation_request(TranslationRequest(ids, ACTION_RESUME_MISSING))
    worker = window.translation_controller._batch_worker
    task = window.translation_controller._translation_tasks.active_task()
    assert worker is not None and task is not None
    assert worker.srt_paths == [first_path, second_path]
    assert not window.translation_controller._path_is_translating(first_path)
    assert not window.translation_controller._path_is_translating(second_path)

    def progress(sequence, phase, run_id=None):
        return TranslationProgress(
            run_id=run_id or task.run_id, path=first_path,
            sequence=sequence, target_count=2, phase=phase,
        )

    worker.progress_signal.emit(progress(1, PHASE_PLANNED))
    worker.progress_signal.emit(progress(2, PHASE_RUNNING, "stale-run"))
    assert not window.translation_controller._path_is_translating(first_path)
    # Running progress is authoritative even if file_start delivery is delayed.
    worker.progress_signal.emit(progress(2, PHASE_RUNNING))
    assert window.translation_controller._path_is_translating(first_path)
    assert not window.translation_controller._path_is_translating(second_path)
    assert "翻译中" in window.workspace_page.translation_document_list.itemText(
        window.workspace_page.translation_document_list.findData(ids[0])
    )
    window.translation_controller._switch_to_batch_file(first_path)
    assert worker.srt_paths == [first_path, second_path]
    assert window.translation_controller._document.translations[1] == "previous"
    worker.progress_signal.emit(progress(3, PHASE_CANCELLED))
    assert not window.translation_controller._path_is_translating(first_path)
    worker.progress_signal.emit(progress(4, PHASE_RUNNING))
    assert not window.translation_controller._path_is_translating(first_path)
    assert not window.translation_controller._path_is_translating(second_path)
    assert window.translation_controller._translation_tasks.active_task() is task


@pytest.mark.parametrize("resume_enabled", [True, False])
def test_whisper_live_translation_panel_follows_running_and_paused_state(
    execution_window, monkeypatch, tmp_path, resume_enabled,
):
    window = execution_window
    window.chk_translation_resume_enabled.setChecked(resume_enabled)
    window.whisper_transcribe_page.auto_translate_results_check.setChecked(True)
    first = tmp_path / "whisper-first.srt"
    second = tmp_path / "whisper-second.srt"
    for source in (first, second):
        source.write_text(SRT, encoding="utf-8")
    window.translation_controller._on_whisper_transcribe_file_finished(str(first))
    worker = window.translation_controller._batch_worker
    assert worker is not None
    manager = window.translation_controller._translation_session_manager
    first_id = manager.document_id_for_path(str(first))
    first_path = manager.document_for_id(first_id).path
    window.translation_controller._switch_to_batch_file(first_path)

    def add_inputs(inputs, **kwargs):
        for task_input in inputs:
            worker.srt_paths.append(task_input.path)
            worker.task_inputs[task_input.path] = task_input
        return len(inputs)

    monkeypatch.setattr(worker, "add_inputs", add_inputs, raising=False)
    window.translation_controller._on_whisper_transcribe_file_finished(str(second))
    second_id = manager.document_id_for_path(str(second))
    second_path = manager.document_for_id(second_id).path
    assert second_path in worker.srt_paths
    bindings = {b.document_id: b for b in window.translation_controller._translation_tasks.active_task().operation_bindings}
    first_binding, second_binding = bindings[first_id], bindings[second_id]
    first_sink = manager.sink_for(first_binding)
    first_sink.commit_chunk(first_binding, {1: "one", 2: "two"}, batch_index=0,
                            target_ids=[1, 2], completed=True)
    first_sink.finish_operation(first_binding, status="success")
    worker.file_done_signal.emit(first_path, {1: "one", 2: "two"}, "",
                                 {"status": controller_module.STATUS_SUCCESS})

    # A second file starts while the completed first file stays selected.
    worker.file_start_signal.emit(second_path)
    panel = window.workspace_page.translation_document_list

    def meta(document_id):
        return panel.item_for(document_id).data(_DOCUMENT_META_ROLE)

    assert meta(first_id).startswith("已完成 · ")
    assert meta(second_id).startswith("翻译中 · ")
    assert window.workspace_page.translation_document_list.current_document_id == first_id

    second_sink = manager.sink_for(second_binding)
    second_sink.commit_chunk(second_binding, {1: "three"}, batch_index=0, target_ids=[1, 2])
    worker.batch_signal.emit((second_path, {1: "three"}))
    assert meta(second_id) == "翻译中 · 1/2"
    assert "翻译中" in window.workspace_page.translation_document_list.itemText(
        window.workspace_page.translation_document_list.findData(second_id))
    assert window.translation_controller._document.path == first_path

    second_sink.finish_operation(second_binding, status="stopped", missing_ids=[2])
    worker.file_done_signal.emit(second_path, {1: "three"}, "",
                                 {"status": controller_module.STATUS_STOPPED, "missing_ids": [2]})
    assert meta(second_id) == "已暂停 · 1/2"


def test_full_resume_progress_matches_280_of_484(execution_window, tmp_path):
    window = execution_window
    window.translation_controller._forget_translation_documents((window.workspace_page.translation_document_list.current_document_id,))
    source = tmp_path / "resumed-484.srt"
    source.write_text("".join(
        f"{index}\n00:00:00,000 --> 00:00:01,000\nLine {index}\n\n"
        for index in range(1, 485)
    ), encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    document = window.translation_controller._document
    for index in range(1, 241):
        document.set_translation(index, f"Existing {index}", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._submit_translation_request(TranslationRequest((document_id,), ACTION_RESUME_MISSING))
    worker = window.translation_controller._batch_worker
    path = document.path
    assert worker.task_inputs[path].selected_ids is None
    assert window.translation_controller._progress.task(path).succeeded_baseline == 0
    assert window.translation_controller._progress.view().settled_count == 240

    worker.progress_signal.emit(TranslationProgress(
        run_id=worker.run_id, path=path, sequence=1, phase=PHASE_PLANNED,
        target_count=484, settled_count=240, succeeded_count=240, total_batches=22,
    ))
    assert window.translation_controller._progress.view().settled_count == 240
    worker.progress_signal.emit(TranslationProgress(
        run_id=worker.run_id, path=path, sequence=2,
        target_count=484, settled_count=280, succeeded_count=280,
        batch_index=14, total_batches=22,
    ))
    assert window.translation_controller._progress.view().settled_count == 280
    assert window.workspace_page.progress_bar.value() == 57
    assert "批次 14/22 (57%)" in window.workspace_page.progress_label.text()
    assert "57%" in window.workspace_page.progress_bar.toolTip()


def test_selected_retranslate_cancel_keeps_old_text_without_counting_it_as_new_success(execution_window):
    window = execution_window
    document = window.translation_controller._document
    document.set_translation(2, "other previous", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    window.translation_controller._on_retranslate_selected([0])
    worker = window.translation_controller._batch_worker
    path = document.path
    assert worker.task_inputs[path].selected_ids == (1,)
    assert worker.task_inputs[path].existing_translations == {2: "other previous"}
    assert window.translation_controller._progress.task(path).succeeded_baseline == 1
    assert window.translation_controller._progress.view().settled_count == 1
    worker.progress_signal.emit(TranslationProgress(
        run_id=worker.run_id, path=path, sequence=1,
        target_count=1, settled_count=0, succeeded_count=0,
    ))
    assert window.workspace_page.progress_bar.value() == 50

    worker.file_done_signal.emit(path, {}, "", {
        "status": "stopped", "stopped": True, "missing_ids": [1],
    })
    assert document.translations[1] == "previous"
    assert document.translated_count() == 2
    assert window.workspace_page.progress_bar.value() == 50
    assert window.translation_controller._progress.view().succeeded_count == 1


@pytest.mark.parametrize("deliver_progress", [False, True])
def test_fatal_completion_does_not_settle_unattempted_subtitles(execution_window, deliver_progress):
    window = execution_window
    document = window.translation_controller._document
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._submit_translation_request(TranslationRequest((document_id,), ACTION_RESUME_MISSING))
    worker = window.translation_controller._batch_worker
    path = document.path
    if deliver_progress:
        worker.progress_signal.emit(TranslationProgress(
            run_id=worker.run_id, path=path, sequence=1,
            target_count=2, settled_count=1, succeeded_count=1,
        ))
    worker.file_done_signal.emit(path, {1: "previous"}, "controlled fatal error", {
        "status": "error", "error": "controlled fatal error", "missing_ids": [2],
    })
    assert window.workspace_page.progress_bar.value() == 50
    assert window.translation_controller._progress.view().failed_count == 0
    assert "翻译失败" in window.workspace_page.progress_label.text()
    worker.progress_signal.emit(TranslationProgress(
        run_id=worker.run_id, path=path, sequence=2,
        target_count=2, settled_count=2, succeeded_count=2,
    ))
    assert window.workspace_page.progress_bar.value() == 50


def test_attempted_failed_subtitles_still_count_as_settled(execution_window):
    window = execution_window
    document = window.translation_controller._document
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._submit_translation_request(TranslationRequest((document_id,), ACTION_RESUME_MISSING))
    worker = window.translation_controller._batch_worker
    path = document.path
    worker.progress_signal.emit(TranslationProgress(
        run_id=worker.run_id, path=path, sequence=1,
        target_count=2, settled_count=2, succeeded_count=1, failed_count=1,
    ))
    worker.file_done_signal.emit(path, {1: "previous"}, "", {
        "status": "incomplete", "missing_ids": [2],
    })
    assert window.workspace_page.progress_bar.value() == 100
    assert window.translation_controller._progress.view().succeeded_count == 1
    assert window.translation_controller._progress.view().failed_count == 1
    assert "未完成" in window.workspace_page.progress_label.text()


def test_progress_baselines_use_valid_frozen_rows_outside_selection(execution_window):
    from subforge_app.line_splitter import EMPTY_PLACEHOLDER

    window = execution_window
    path = window.translation_controller._document.path
    task_input = TranslationInput(
        path=path, subtitles=tuple(window.translation_controller._document.subtitles), selected_ids=(1,),
        existing_translations={1: "selected checkpoint", 2: "outside target", 999: "stale ID"},
    )
    assert window.translation_controller._translated_subtitle_counts([path], {path: task_input}) == {path: 2}
    assert window.translation_controller._translated_subtitle_counts(
        [path], {path: task_input}, outside_targets=True,
    ) == {path: 1}
    for invalid in ("", "   ", EMPTY_PLACEHOLDER):
        invalid_input = controller_module.replace(
            task_input, existing_translations={1: "selected checkpoint", 2: invalid},
        )
        assert window.translation_controller._translated_subtitle_counts([path], {path: invalid_input}) == {path: 1}
        assert window.translation_controller._translated_subtitle_counts(
            [path], {path: invalid_input}, outside_targets=True,
        ) == {path: 0}


@pytest.mark.parametrize("admission", ["accepted", "rejected", "error"])
def test_live_resume_registers_frozen_counts_before_admission_and_rolls_back(execution_window, tmp_path, monkeypatch, admission):
    window = execution_window
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._submit_translation_request(TranslationRequest(
        (document_id,), ACTION_RESUME_MISSING, live_input_policy="all_pending",
    ))
    worker = window.translation_controller._batch_worker
    source = tmp_path / "live-resume.srt"
    source.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    document = window.translation_controller._document
    path = document.path
    document.set_translation(1, "live previous", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    before = window.translation_controller._progress.view()

    def add_inputs(inputs, **kwargs):
        assert len(inputs) == 1
        task_input = inputs[0]
        task_progress = window.translation_controller._progress.task(path)
        assert task_progress.target_count == 2
        assert task_progress.succeeded_baseline == 0
        assert task_progress.succeeded_count == 1
        if admission == "error":
            raise RuntimeError("controlled admission failure")
        if admission == "rejected":
            return 0
        worker.task_inputs[path] = task_input
        worker.progress_signal.emit(TranslationProgress(
            run_id=worker.run_id, path=path, sequence=1,
            target_count=2, settled_count=1, succeeded_count=1,
        ))
        return 1

    monkeypatch.setattr(worker, "add_inputs", add_inputs, raising=False)
    accepted = window.translation_controller._queue_imported_paths_in_active_batch([path])
    if admission == "accepted":
        assert accepted == 1
        assert window.translation_controller._progress.task(path).settled_count == 1
        assert window.translation_controller._progress.view().target_count == before.target_count + 2
        assert window.translation_controller._progress.view().settled_count == before.settled_count + 1
        assert window.workspace_page.progress_bar.value() == 50
    else:
        assert accepted == 0
        assert window.translation_controller._progress.task(path) is None
        assert window.translation_controller._progress.view().target_count == before.target_count
        assert window.translation_controller._progress.view().settled_count == before.settled_count


@pytest.mark.serial
def test_compact_list_selection_switches_preview_without_changing_run(
    execution_window, qtbot, monkeypatch, tmp_path, qapp
):
    from qfluentwidgets import qconfig
    from gui.fluent_theme import apply_fluent_theme

    apply_fluent_theme(qapp, qconfig.themeMode.value)
    window = execution_window
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    first_document = window.translation_controller._document
    first_path = first_document.path
    first_id = window.workspace_page.translation_document_list.current_document_id
    second_path = tmp_path / "second-document.srt"
    second_path.write_text(
        SRT.replace("Hello", "Other").replace("World", "Document"),
        encoding="utf-8",
    )
    window.translation_controller._import_subtitle_paths([str(second_path)], activate=True)
    second_path = str(second_path.resolve())
    manager = window.translation_controller._translation_session_manager
    second_id = manager.document_id_for_path(second_path)
    assert second_id is not None
    assert set(window.workspace_page.translation_document_list.document_ids) == {first_id, second_id}

    window.translation_controller._submit_translation_request(
        TranslationRequest((first_id,), ACTION_RESUME_MISSING)
    )
    qtbot.waitUntil(lambda: (
        window.translation_controller._batch_worker is not None
        and window.translation_controller._translation_tasks.active_task() is not None
    ))
    worker = window.translation_controller._batch_worker
    task = window.translation_controller._translation_tasks.active_task()
    assert worker is not None and task is not None
    run_id = worker.run_id
    srt_paths = tuple(worker.srt_paths)
    worker.file_start_signal.emit(first_path)
    worker.progress_signal.emit(TranslationProgress(
        run_id=task.run_id,
        path=first_path,
        sequence=1,
        target_count=2,
        settled_count=0,
        succeeded_count=0,
        phase=PHASE_RUNNING,
        batch_index=1,
        total_batches=1,
    ))
    progress_value = window.workspace_page.progress_bar.value()
    assert progress_value == 50
    previous_translation = first_document.translations[1]

    selector = window.workspace_page.translation_document_list
    page = window.workspace_page
    list_widget = window.workspace_page.translation_document_list.list_widget
    drawer = page.file_drawer

    def preview_visible():
        table = window.workspace_page.preview_table
        row = table.visualRect(table.model().index(0, 0))
        return (
            _fully_visible_in(window.workspace_page.btn_export_menu, page.content_pane)
            and _fully_visible_in(table.horizontalHeader(), table)
            and _fully_visible_in(table, window.workspace_page.preview_group)
            and not row.isEmpty()
            and table.viewport().rect().contains(row)
        )

    def open_drawer():
        page.btn_toggle_file_pane.click()
        qtbot.waitUntil(lambda: drawer.isVisible() and drawer.pos() == page.body_stack.pos())
        assert _fully_visible_in(list_widget, drawer)
        assert list_widget.visibleRegion().boundingRect().contains(list_widget.rect())

    window.resize(800, 620)
    window.show()
    qtbot.waitExposed(window)
    window.grab()
    QApplication.processEvents()
    qtbot.waitUntil(lambda: page.is_file_pane_collapsed() and preview_visible())
    assert window.size() == QSize(800, 620)
    # At 800x620 the list waits in the file drawer behind "文件（N）"; the
    # table keeps the full content width and the status bar stays fixed.
    assert _fully_visible_in(page.btn_toggle_file_pane, page.content_pane)
    assert page.btn_toggle_file_pane.text() == "文件（2）"
    status_bar = page.translation_status_bar
    assert _fully_visible_in(status_bar, page)
    for control in _workspace_required_controls(window):
        assert _fully_visible_in(control, status_bar)

    monkeypatch.setattr(window.translation_controller, "_submit_translation_request",
        lambda *_args, **_kwargs: pytest.fail(
            "switching the selected document must not submit another translation request"
        ),
    )
    open_drawer()
    first_item = next(list_widget.item(row) for row in range(list_widget.count())
                      if list_widget.item(row).data(Qt.UserRole) == first_id)
    first_rect = list_widget.visualItemRect(first_item)
    assert list_widget.viewport().rect().contains(first_rect)
    qtbot.mouseClick(list_widget.viewport(), Qt.LeftButton, pos=first_rect.center())
    qtbot.waitUntil(lambda: window.workspace_page.preview_model.document.path == first_path)
    qtbot.waitUntil(lambda: not drawer.isVisible())
    assert selector.current_document_id == first_id
    assert window.workspace_page.preview_model.document.path == first_path
    assert window.translation_controller._batch_worker is worker
    assert window.translation_controller._translation_tasks.active_task() is task
    assert worker.run_id == run_id
    assert tuple(worker.srt_paths) == srt_paths
    assert window.workspace_page.progress_bar.value() == progress_value

    open_drawer()
    list_widget.setFocus()
    # Arrow keys only move keyboard focus; Enter opens the focused document.
    qtbot.keyClick(list_widget, Qt.Key_Down)
    QApplication.processEvents()
    assert selector.current_document_id == first_id
    assert window.workspace_page.preview_model.document.path == first_path
    assert drawer.isVisible()
    qtbot.keyClick(list_widget, Qt.Key_Return)
    qtbot.waitUntil(lambda: window.workspace_page.preview_model.document.path == second_path)
    qtbot.waitUntil(lambda: not drawer.isVisible())
    assert selector.current_document_id == second_id
    assert window.workspace_page.preview_model.document.path == second_path
    assert "Other" in window.workspace_page.preview_model.document.subtitles[0].text
    assert "Document" in window.workspace_page.preview_model.document.subtitles[1].text
    assert first_document.translations[1] == previous_translation == "previous"
    assert window.translation_controller._batch_worker is worker
    assert window.translation_controller._translation_tasks.active_task() is task
    assert worker.run_id == run_id
    assert tuple(worker.srt_paths) == srt_paths
    assert window.workspace_page.progress_bar.value() == progress_value

    screenshot = (
        Path(__file__).resolve().parents[1]
        / "local_data"
        / "logs"
        / "review"
        / "translation-workspace-compact-list-800x620.png"
    )
    open_drawer()
    window.grab()
    QApplication.processEvents()
    qtbot.waitUntil(preview_visible)
    rendered = window.grab()
    assert preview_visible()
    assert window.size() == QSize(800, 620)
    screenshot.parent.mkdir(parents=True, exist_ok=True)
    assert rendered.save(str(screenshot))


def test_duplicate_manual_import_selects_existing_document_and_rechecks_link(execution_window, monkeypatch, tmp_path):
    window = execution_window
    first = window.translation_controller._document
    first_id = window.workspace_page.translation_document_list.current_document_id
    second = tmp_path / "second.srt"
    second.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(second)], activate=True)
    links = []
    monkeypatch.setattr(window.translation_controller, "_ensure_translation_video_links", lambda ids: links.extend(ids))
    added = window.translation_controller._import_subtitle_paths([first.path], origin="manual", activate=True)
    assert added == []
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document is first
    assert first.translations[1] == "previous"
    assert links == [first_id]


@pytest.mark.parametrize("resume_enabled", [True, False])
def test_task_management_explicitly_loads_retained_catalog_each_time(execution_window, monkeypatch, tmp_path, resume_enabled):
    from dataclasses import replace
    window = execution_window
    window.chk_translation_resume_enabled.setChecked(resume_enabled)
    if not resume_enabled:
        ephemeral = tmp_path / "ephemeral.srt"
        ephemeral.write_text(SRT, encoding="utf-8")
        window.translation_controller._import_subtitle_paths([str(ephemeral)], activate=True)
    manager = window.translation_controller._translation_session_manager
    active_id = window.workspace_page.translation_document_list.current_document_id
    active_document = window.translation_controller._document
    visible = manager.list_document_views()
    hidden = replace(visible[0], document_id="00000000000000000000000000000009", visible=False, status="hidden")
    loads, modals = [], []
    monkeypatch.setattr(manager, "load_retained_catalog_async", loads.append)
    monkeypatch.setattr(manager, "list_document_views", lambda include_hidden=False: (*visible, hidden) if include_hidden else visible)
    monkeypatch.setattr(main_window_module, "exec_modal", lambda *args: modals.append(args))
    monkeypatch.setattr(window.translation_controller, "_submit_translation_request", lambda request: pytest.fail("opening task management must not start API work"))
    window.translation_controller._on_manage_translation_tasks()
    window.translation_controller._on_manage_translation_tasks()
    assert len(loads) == 1 and modals == []
    loads[0]((*visible, hidden))
    assert hidden.document_id in window.workspace_page.translation_document_list._views
    assert modals == []
    assert window.workspace_page.translation_document_list.current_document_id == active_id
    assert window.translation_controller._document is active_document
    assert window.translation_controller._translation_tasks.active_task() is None
    window.translation_controller._on_manage_translation_tasks()
    assert len(loads) == 2
    loads[1]((*visible, hidden))
    assert modals == []
    assert hidden.document_id in window.workspace_page.translation_document_list._views
    assert not hidden.visible
    assert window.workspace_page.translation_document_list.current_document_id == active_id


def test_task_management_load_does_not_open_dialog_after_cancelled_close(execution_window, monkeypatch):
    window = execution_window
    loads, modals = [], []
    monkeypatch.setattr(window.translation_controller._translation_session_manager, "load_retained_catalog_async", loads.append)
    monkeypatch.setattr(main_window_module, "exec_modal", lambda *args: modals.append(args))
    window.translation_controller._on_manage_translation_tasks()
    window.translation_controller._translation_tasks.begin_closing()
    window._cancel_translation_closing()
    loads[0](())
    assert modals == []
    assert not window.translation_controller._retained_catalog_loading
    assert window.translation_controller._translation_tasks.active_task() is None


def test_inline_task_checks_route_to_translation_and_pause_without_switching_preview(execution_window, tmp_path, monkeypatch):
    window = execution_window
    first_id = window.workspace_page.translation_document_list.current_document_id
    second = tmp_path / "second-inline.srt"
    second.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(second)], activate=False)
    second_id = window.translation_controller._translation_session_manager.document_id_for_path(str(second))
    panel = window.workspace_page.translation_document_list
    assert set(panel._views) == {first_id, second_id}
    panel.toggle_checked(second_id)
    assert panel.selected_document_ids() == (second_id,)
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    panel.btn_continue.click()
    task = window.translation_controller._translation_tasks.active_task()
    assert task is not None
    assert task.worker.srt_paths == [str(second)]
    task.worker.file_start_signal.emit(str(second))
    paused = []
    monkeypatch.setattr(task.worker, "request_pause_paths", paused.append, raising=False)
    assert panel.btn_pause_selected.isEnabled()
    panel.btn_pause_selected.click()
    assert paused == [(str(second),)]
    assert window.workspace_page.translation_document_list.current_document_id == first_id


def _source_choice(monkeypatch, window, selected, observed):
    real_box = controller_module.QMessageBox
    class Choice:
        AcceptRole = real_box.AcceptRole
        DestructiveRole = real_box.DestructiveRole
        ActionRole = real_box.ActionRole
        Cancel = real_box.Cancel
        def __init__(self, parent):
            self.buttons = {}
        def setWindowTitle(self, value):
            pass
        def setText(self, value):
            pass
        def addButton(self, label, role=None):
            button = object()
            self.buttons[label] = button
            return button
        def exec_(self):
            assert window.translation_controller._translation_tasks.active_task() is None
            assert window.translation_controller._batch_worker is None
            observed.append(tuple(self.buttons))
        def clickedButton(self):
            return self.buttons.get(selected)
    monkeypatch.setattr(controller_module, "QMessageBox", Choice)


@pytest.mark.parametrize("source_state", ["changed", "missing"])
@pytest.mark.parametrize("selected", ["使用保存字幕", "重新导入源文件", "另存原文", "cancel"])
def test_cached_document_source_identity_gate_keeps_ownership_free(execution_window, monkeypatch, tmp_path, source_state, selected):
    window = execution_window
    document = window.translation_controller._document
    old_id = window.workspace_page.translation_document_list.current_document_id
    source = Path(document.path)
    if source_state == "changed":
        source.write_text(SRT.replace("Hello", "New disk source"), encoding="utf-8")
    else:
        source.unlink()
    choices, requests = [], []
    _source_choice(monkeypatch, window, selected, choices)
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: requests.append(kwargs["_request"]))
    output = tmp_path / "saved-export.srt"
    monkeypatch.setattr(controller_module.FileDialog, "getSaveFileName", lambda *args: (str(output), "SRT"))
    window.translation_controller._submit_translation_request(TranslationRequest((old_id,)))
    assert len(choices) == 1
    assert window.translation_controller._translation_tasks.active_task() is None
    assert document.translations[1] == "previous"
    assert window.translation_controller._batch_worker is None
    if selected == "使用保存字幕":
        assert requests[0].document_ids == (old_id,)
        assert window.translation_controller._document is document
    elif selected == "重新导入源文件" and source_state == "changed":
        new_id = window.workspace_page.translation_document_list.current_document_id
        assert new_id != old_id
        assert requests[0].document_ids == (new_id,)
        views = {v.document_id: v for v in window.translation_controller._translation_session_manager.list_document_views(include_hidden=True)}
        assert not views[old_id].visible
        assert views[new_id].visible
        assert window.translation_controller._translation_session_manager.document_for_id(old_id).translations[1] == "previous"
        assert window.translation_controller._document.subtitles[0].text == "New disk source"
    elif selected == "另存原文":
        assert requests == []
        assert "Hello" in output.read_text(encoding="utf-8")
        assert "previous" in output.with_name("saved-export.translated.srt").read_text(encoding="utf-8")
    else:
        assert requests == []
        assert window.workspace_page.translation_document_list.current_document_id == old_id


def test_source_gate_export_respects_diagnostics_confirmation(execution_window, monkeypatch, tmp_path):
    window = execution_window
    Path(window.translation_controller._document.path).unlink()
    window.translation_controller._document.diagnostics = ["synthetic discarded cue"]
    observed = []
    _source_choice(monkeypatch, window, "另存原文", observed)
    requests, confirmations = [], []
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: requests.append(kwargs))
    monkeypatch.setattr(window.translation_controller, "_confirm_diagnostics_export", lambda docs: confirmations.append(docs) or False)
    monkeypatch.setattr(controller_module.FileDialog, "getSaveFileName", lambda *args: pytest.fail("diagnostics refusal must precede file selection"))
    window.translation_controller._on_start()
    assert confirmations == [[window.translation_controller._document]]
    assert requests == []
    assert window.translation_controller._translation_tasks.active_task() is None


@pytest.mark.parametrize("cancelled", [False, True])
def test_original_export_keeps_document_selected_before_dialog(execution_window, monkeypatch, tmp_path, cancelled):
    window = execution_window
    manager = window.translation_controller._translation_session_manager
    first = window.translation_controller._document
    first_id = manager.document_id_for_path(first.path)
    second_path = tmp_path / "other.srt"
    second_path.write_text(SRT.replace("Hello", "Other").replace("World", "Text"), encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(second_path)], activate=False)
    second = window.translation_controller._document_manager.get(str(second_path))
    second_id = manager.document_id_for_path(second.path)
    output = tmp_path / "original.srt"
    before = {document_id: manager.export_state_for_document(document_id)
              for document_id in (first_id, second_id)}

    def choose(*args):
        assert args[2] == str(Path(first.path).with_name("source.original.srt"))
        window.translation_controller._switch_to_batch_file(second.path)
        return ("" if cancelled else str(output), "SRT")

    monkeypatch.setattr(controller_module.FileDialog, "getSaveFileName", choose)
    window.translation_controller._on_export_original()
    assert window.translation_controller._document is second
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert manager.export_state_for_document(second_id) == before[second_id]
    assert manager.export_state_for_document(second_id)["status"] == "none"
    if cancelled:
        assert not output.exists()
        assert manager.export_state_for_document(first_id) == before[first_id]
    else:
        assert output.read_text(encoding="utf-8-sig") == SRT
        state = manager.export_state_for_document(first_id)
        assert state["status"] == "succeeded"
        assert state["committed_paths"] == [str(output)]


@pytest.mark.parametrize("detail, reason", [
    ("missing_tool", "缺少探测工具"),
    ("timeout", "读取超时"),
    ("invalid_media", "媒体读取失败"),
    ("invalid_json", "信息格式异常"),
    ("unknown", "读取失败"),
    ("", "读取失败"),
])
def test_video_probe_failure_with_path_shows_reason(execution_window, tmp_path, detail, reason):
    from gui.subtitle_video_link_controller import VideoLinkView

    window = execution_window
    document = window.translation_controller._document
    translations = dict(document.translations)
    video_path = str((tmp_path / "linked-video.mp4").resolve())
    window.translation_controller._render_current_video_link(VideoLinkView(
        state="probe_failed", video_path=video_path, detail=detail,
    ))
    pill = window.workspace_page.translation_video_button
    assert pill.text() == "读取视频失败"
    assert reason in pill.accessibleDescription()
    assert Path(video_path).name in pill.accessibleDescription()
    assert video_path in pill.toolTip()
    assert reason in pill.toolTip()
    menu_texts = [action.text() for action in window.workspace_page.video_menu.actions()]
    assert video_path in menu_texts
    assert window.translation_controller._batch_worker is None
    assert window.translation_controller._document is document
    assert document.translations == translations


def test_ambiguous_video_picker_does_not_select_first_candidate(execution_window, monkeypatch, tmp_path):
    from gui.subtitle_video_link_controller import VideoLinkView

    window = execution_window
    controller = window.translation_controller._subtitle_video_link_controller
    assert controller is not None
    controller.begin_closing()
    choices = []
    monkeypatch.setattr(controller, "choose_candidate",
        lambda document_id, path: choices.append((document_id, path)) or True)
    first = str((tmp_path / "clip.mp4").resolve())
    second = str((tmp_path / "clip.mkv").resolve())
    result = VideoLinkView("ambiguous", candidates=(first, second))
    monkeypatch.setattr(controller, "result_for", lambda _document_id: result)

    window.translation_controller._render_current_video_link()

    page = window.workspace_page
    assert not window.workspace_page.translation_video_button.isHidden()
    actions = page.video_candidate_actions
    assert [action.data() for action in actions] == [first, second]
    assert not any(action.isChecked() for action in actions)
    assert choices == []
    actions[0].trigger()
    assert choices == [(window.workspace_page.translation_document_list.current_document_id, first)]


def test_video_picker_keeps_candidates_and_selects_linked_path(execution_window, monkeypatch, tmp_path):
    from gui.subtitle_video_link_controller import VideoLinkView

    window = execution_window
    controller = window.translation_controller._subtitle_video_link_controller
    assert controller is not None
    controller.begin_closing()
    choices = []
    monkeypatch.setattr(controller, "choose_candidate",
        lambda document_id, path: choices.append((document_id, path)) or True)
    first = str((tmp_path / "clip.mp4").resolve())
    second = str((tmp_path / "clip.mkv").resolve())
    current = {"view": VideoLinkView("pending")}
    monkeypatch.setattr(controller, "result_for", lambda _document_id: current["view"])

    page = window.workspace_page
    pill = window.workspace_page.translation_video_button

    def checked_candidate():
        return [action.data() for action in page.video_candidate_actions if action.isChecked()]

    window.translation_controller._render_current_video_link()
    assert "正在查找对应视频" in pill.toolTip()
    assert page.video_candidate_actions == ()

    current["view"] = VideoLinkView("pending", candidates=(first, second), video_path=second)
    window.translation_controller._render_current_video_link()
    assert "正在读取视频信息" in pill.toolTip()
    assert not pill.isHidden()
    assert len(page.video_candidate_actions) == 2
    assert checked_candidate() == [second]
    assert choices == []

    current["view"] = VideoLinkView("linked", candidates=(first, second), video_path=second)
    window.translation_controller._render_current_video_link()
    assert pill.text() == "已关联视频"
    assert len(page.video_candidate_actions) == 2
    assert checked_candidate() == [second]
    # Re-choosing the linked video is not a new choice.
    page.video_candidate_actions[1].trigger()
    assert choices == []


@pytest.mark.serial
def test_retry_button_re_registers_untracked_current_document(execution_window, monkeypatch, qtbot):
    from gui import subtitle_video_link_controller as video_link_module
    from media_source.embedded_metadata import EmbeddedMetadataReadResult, VideoMetadata

    window = execution_window
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    qtbot.waitUntil(lambda: window.workspace_page.translation_document_list.current_document_id is not None)
    controller = window.translation_controller._subtitle_video_link_controller
    assert controller is not None
    controller.begin_closing()
    qtbot.waitUntil(controller.shutdown)
    dispatcher = ControlledVideoLinkDispatcher()
    controller.dispatcher = dispatcher
    controller.cancel_closing()
    document_id = window.workspace_page.translation_document_list.current_document_id
    video = Path(window.translation_controller._document.path).with_suffix(".mp4")
    video.write_bytes(b"video")
    monkeypatch.setattr(video_link_module, "read_embedded_metadata_result",
        lambda path, *args, **kwargs: EmbeddedMetadataReadResult("no_tags", VideoMetadata(
            key=path, media_path=path,
        )))

    window.translation_controller._ensure_translation_video_links([document_id])
    controller._pump()
    assert dispatcher.pending
    stale_token = controller._tokens[document_id]
    controller.cancel_document(document_id)
    controller._items.pop(document_id, None)
    dispatcher.finish()
    controller._pump()
    assert document_id not in controller._tokens

    window.workspace_page.action_relink_video.trigger()
    qtbot.waitUntil(lambda: document_id in controller._tokens)
    assert controller._tokens[document_id] != stale_token
    qtbot.waitUntil(lambda: bool(dispatcher.pending))
    _finish_video_link(controller, dispatcher, qtbot, document_id)
    assert controller.result_for(document_id).state == "linked"
    assert controller.result_for(document_id).video_path == str(video.resolve())
    window.close()
    qtbot.waitUntil(lambda: window._session_flush_complete)
    qtbot.waitUntil(lambda: window.translation_controller._translation_session_manager._closed)
    qtbot.waitUntil(controller.shutdown)


def test_background_video_link_result_does_not_change_current_subtitle(execution_window, tmp_path):
    from gui.subtitle_video_link_controller import VideoLinkView

    window = execution_window
    controller = window.translation_controller._subtitle_video_link_controller
    assert controller is not None
    controller.begin_closing()
    manager = window.translation_controller._translation_session_manager
    current_id = window.workspace_page.translation_document_list.current_document_id
    current_document = window.translation_controller._document
    current_translations = dict(current_document.translations)
    background_path = tmp_path / "background.srt"
    background_path.write_text(SRT.replace("Hello", "Background"), encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(background_path)], activate=False)
    background = window.translation_controller._document_manager.get(str(background_path.resolve()))
    background_id = manager.document_id_for_path(background.path)
    assert background_id != current_id

    selected_video = str((tmp_path / "current.mp4").resolve())
    window.translation_controller._render_current_video_link(VideoLinkView(
        "linked", candidates=(selected_video,), video_path=selected_video,
    ))
    page = window.workspace_page
    pill = window.workspace_page.translation_video_button

    def menu_snapshot():
        return tuple((action.text(), action.data(), action.isChecked())
                     for action in page.video_menu.actions())

    before_label = pill.text()
    before_tooltip = pill.toolTip()
    before_menu = menu_snapshot()

    window.translation_controller._on_translation_video_link_changed(
        background_id, VideoLinkView("ambiguous", candidates=(str(tmp_path / "other.mp4"),)),
    )

    assert window.workspace_page.translation_document_list.current_document_id == current_id
    assert window.translation_controller._document is current_document
    assert current_document.translations == current_translations
    assert pill.text() == before_label
    assert pill.toolTip() == before_tooltip
    assert menu_snapshot() == before_menu


@pytest.mark.parametrize("boundary", ["new_owner", "closing"])
def test_late_source_preflight_does_not_start_after_new_owner_or_close(execution_window, monkeypatch, boundary):
    window = execution_window
    manager = window.translation_controller._translation_session_manager
    callbacks, requests = [], []
    monkeypatch.setattr(manager, "check_source_identity_async", lambda document_id, callback: callbacks.append(callback))
    monkeypatch.setattr(window.translation_controller, "_on_batch_translate_all", lambda **kwargs: requests.append(kwargs))
    window.translation_controller._on_start()
    assert window.translation_controller._translation_tasks.active_task() is None
    task = None
    try:
        if boundary == "new_owner":
            task = window.translation_controller._translation_tasks.try_start("batch", [window.translation_controller._document.path], {window.translation_controller._document.path: window.translation_controller._document_manager.revision(window.translation_controller._document.path)})
        else:
            window.translation_controller._translation_tasks.begin_closing()
        callbacks[0](manager.list_document_views()[0])
        assert requests == []
    finally:
        if task:
            window.translation_controller._translation_tasks.finish(task, controller_module.TaskOutcome.CANCELLED)
            window.translation_controller._translation_tasks.cleanup(task)
        window.translation_controller._translation_tasks.cancel_closing()


def test_selected_retranslation_keeps_previous_until_replacement(execution_window):
    window = execution_window
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._submit_translation_request(TranslationRequest((document_id,), ACTION_RETRANSLATE_ROWS, (1,)))
    assert window.translation_controller._batch_worker is not None
    assert window.translation_controller._document.translations[1] == "previous"
    task = window.translation_controller._translation_tasks.active_task()
    window.translation_controller._on_batch((window.translation_controller._document.path, {1: "replacement"}), task.run_id)
    assert window.translation_controller._document.translations[1] == "replacement"


def test_all_export_hydrates_catalog_ids_without_switching_active(execution_window, monkeypatch):
    window = execution_window
    active_id = window.workspace_page.translation_document_list.current_document_id
    other_id = "00000000000000000000000000000002"
    selected = []
    views = window.translation_controller._translation_session_manager.list_document_views()
    from dataclasses import replace
    other = replace(views[0], document_id=other_id, path="restored-lazy.srt", translated_count=2)
    monkeypatch.setattr(window.translation_controller._translation_session_manager, "list_document_views", lambda *args, **kwargs: (*views, other))
    monkeypatch.setattr(window.translation_controller, "_export_translation_documents", lambda ids: selected.extend(ids))
    window.translation_controller._on_batch_export()
    assert set(selected) == {active_id, other_id}
    assert window.workspace_page.translation_document_list.current_document_id == active_id


def test_all_export_loads_lazy_saved_document_and_preserves_active(execution_window, monkeypatch, tmp_path):
    from gui.document_manager import DocumentManager
    from gui.translation_session_manager import TranslationSessionManager
    from subforge_app.translation_session_store import TranslationSessionStore
    window = execution_window
    paths = [tmp_path / "saved-a.srt", tmp_path / "saved-b.srt"]
    for path in paths:
        path.write_text(SRT, encoding="utf-8")
    documents = DocumentManager()
    documents.import_paths([str(path) for path in paths])
    store = TranslationSessionStore(tmp_path / "saved-state" / "session.json")
    seed = TranslationSessionManager(documents, store=store)
    ids = []
    for index, path in enumerate(paths):
        document = documents.get(str(path))
        document.set_translation(1, f"saved translation {index}", window.translation_controller._post_process_settings())
        ids.append(seed.ensure_document(document, origin="manual"))
    seed.set_active(ids[0])
    seed.flush()
    seed.shutdown()
    window.translation_controller._translation_session_manager.shutdown()
    window.translation_controller._document_manager = DocumentManager()
    manager = TranslationSessionManager(window.translation_controller._document_manager, store=store, parent=window)
    window.translation_controller._translation_session_manager = manager
    manager.restore_catalog()
    window.translation_controller._document = None
    window.translation_controller._update_batch_list()
    window.translation_controller._activate_translation_document(ids[0])
    with pytest.raises(KeyError):
        manager.document_for_id(ids[1])
    tasks = []
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    window.translation_controller._on_batch_export()
    assert {task["document_id"] for task in tasks} == set(ids)
    assert {task["translations"][1] for task in tasks} == {"saved translation 0", "saved translation 1"}
    assert manager.document_for_id(ids[1]).translated_count() == 1
    assert window.workspace_page.translation_document_list.current_document_id == ids[0]
    assert window.translation_controller._document_manager.active_path == str(paths[0].resolve())


def test_export_continues_after_one_document_fails_to_load(execution_window, monkeypatch, tmp_path):
    window = execution_window
    manager = window.translation_controller._translation_session_manager
    healthy_id = window.workspace_page.translation_document_list.current_document_id
    healthy = window.translation_controller._document
    def load(document_id, callback):
        callback(ValueError("corrupt body") if document_id == "bad" else healthy)
    monkeypatch.setattr(manager, "document_for_id_async", load)
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    tasks = []
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    window.translation_controller._export_translation_documents(("bad", healthy_id))
    assert len(tasks) == 1
    assert tasks[0]["document_id"] == healthy_id
    assert "corrupt body" in window.workspace_page.log_text.toPlainText()


def _three_workspace_documents(window, tmp_path):
    ids = [window.workspace_page.translation_document_list.current_document_id]
    for name in ("second", "third"):
        path = tmp_path / f"{name}.srt"
        path.write_text(SRT, encoding="utf-8")
        window.translation_controller._import_subtitle_paths([str(path)], activate=True)
        ids.append(window.workspace_page.translation_document_list.current_document_id)
    return ids


@pytest.mark.parametrize("removed,expected", [(1, 2), (2, 1)])
def test_forget_current_selects_next_then_previous(execution_window, tmp_path, removed, expected):
    window = execution_window
    ids = _three_workspace_documents(window, tmp_path)
    window.translation_controller._activate_translation_document(ids[removed])
    window.translation_controller._forget_translation_documents((ids[removed],))
    assert window.workspace_page.translation_document_list.current_document_id == ids[expected]
    assert window.translation_controller._document is window.translation_controller._translation_session_manager.document_for_id(ids[expected])
    assert window.workspace_page.preview_model.rowCount() == 2


def test_forget_last_clears_workspace_details(execution_window):
    window = execution_window
    window.workspace_page.translation_video_button.setToolTip("stale video")
    window.translation_controller._forget_translation_documents((window.workspace_page.translation_document_list.current_document_id,))
    assert window.translation_controller._document is None
    assert window.workspace_page.translation_document_list.current_document_id is None
    assert window.workspace_page.preview_model.rowCount() == 0
    assert window.workspace_page.translation_document_title_label.text() == ""
    assert window.workspace_page.translation_document_title_label.toolTip() == ""
    assert window.workspace_page.translation_video_button.toolTip() == ""
    assert window.workspace_page.translation_video_button.isHidden()
    assert window.workspace_page.current_document_progress_label.text() == "当前：—"


def test_forget_other_preserves_current_selection(execution_window, tmp_path):
    window = execution_window
    ids = _three_workspace_documents(window, tmp_path)
    current = window.translation_controller._document
    window.translation_controller._forget_translation_documents((ids[0],))
    assert window.translation_controller._document is current
    assert window.workspace_page.translation_document_list.current_document_id == ids[2]


def test_failed_forget_keeps_current_until_catalog_retry_succeeds(execution_window, monkeypatch):
    from gui.translation_session_manager import SessionStoreError

    window = execution_window
    manager = window.translation_controller._translation_session_manager
    document = window.translation_controller._document
    document_id = window.workspace_page.translation_document_list.current_document_id
    manager.flush()
    source_bytes = Path(document.path).read_bytes()
    body_path = manager._store.document_path(document_id)
    body_bytes = body_path.read_bytes()
    preview_rows = window.workspace_page.preview_model.rowCount()
    preview_text = window.workspace_page.preview_model.data(window.workspace_page.preview_model.index(0, 0))

    def fail_catalog(_payload):
        raise SessionStoreError("controlled hide failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(manager._store, "write_catalog", fail_catalog)
            window.translation_controller._forget_translation_documents((document_id,))
            assert window.translation_controller._document is document
            assert window.workspace_page.translation_document_list.current_document_id == document_id
            assert window.workspace_page.preview_model.rowCount() == preview_rows
            assert window.workspace_page.preview_model.data(window.workspace_page.preview_model.index(0, 0)) == preview_text
            assert any(v.document_id == document_id and v.visible for v in manager.list_document_views())
            assert Path(document.path).read_bytes() == source_bytes
            assert body_path.read_bytes() == body_bytes
            assert window.translation_controller._deferred_ui_forget[document_id] == document.path
            assert window.translation_controller._forget_selection_intent[1] == document_id
    finally:
        manager.retry_pending()
        manager.flush()

    assert window.translation_controller._document is None
    assert window.workspace_page.preview_model.rowCount() == 0
    assert window.workspace_page.translation_document_list.current_document_id is None
    assert document_id not in window.translation_controller._deferred_ui_forget
    assert window.translation_controller._forget_selection_intent is None
    assert not any(v.document_id == document_id for v in manager.list_document_views())
    assert Path(document.path).read_bytes() == source_bytes
    assert body_path.read_bytes() == body_bytes


def _paused_physical_binding(manager, document_id):
    document = manager.document_for_id(document_id)
    binding, = manager.prepare_operations((document_id,),
        {document_id: TranslationInput.from_document(document)},
        TranslationRunSnapshot.capture(), "translate")
    manager.mark_operations_running((binding,))
    manager.sink_for(binding).finish_operation(binding, status="stopped", missing_ids=(1, 2))
    return binding


@pytest.mark.parametrize("choose_another", ["fallback", "select", "import"])
def test_deferred_forget_waits_for_cleanup_and_respects_later_selection(
        execution_window, monkeypatch, tmp_path, choose_another):
    window = execution_window
    ids = _three_workspace_documents(window, tmp_path)
    window.translation_controller._activate_translation_document(ids[1])
    manager = window.translation_controller._translation_session_manager
    binding = _paused_physical_binding(manager, ids[1])
    saved = manager._store.read_document(ids[1])
    window.translation_controller._forget_translation_documents((ids[1],))
    assert window.workspace_page.translation_document_list.current_document_id == ids[1]
    assert window.translation_controller._document is manager.document_for_id(ids[1])
    expected = ids[2]
    if choose_another == "select":
        window.translation_controller._activate_translation_document(ids[0])
        expected = ids[0]
    elif choose_another == "import":
        imported = tmp_path / "new_explicit.srt"
        imported.write_text(SRT, encoding="utf-8")
        window.translation_controller._import_subtitle_paths([str(imported)], activate=True)
        expected = window.workspace_page.translation_document_list.current_document_id
    manager.operations_cleaned((binding,))
    window.translation_controller._update_batch_list()
    assert window.workspace_page.translation_document_list.current_document_id == expected
    assert window.translation_controller._document is manager.document_for_id(expected)
    retained = manager._store.read_document(ids[1])
    assert retained["source"] == saved["source"]
    assert retained["subtitles"] == saved["subtitles"]
    assert retained["translations"] == saved["translations"]


@pytest.mark.parametrize("cancel_close", [False, True])
def test_held_manual_export_load_is_invalid_after_closing(
        execution_window, monkeypatch, cancel_close):
    window = execution_window
    document = window.translation_controller._document
    held, dialogs, tasks = [], [], []
    monkeypatch.setattr(window.translation_controller._translation_session_manager, "document_for_id_async",
                        lambda document_id, callback: held.append(callback))
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", lambda *args: dialogs.append(args))
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    window.translation_controller._export_translation_documents((window.workspace_page.translation_document_list.current_document_id,))
    window._close_requested = True
    if cancel_close:
        window._cancel_translation_closing()
    held[0](document)
    assert dialogs == [] and tasks == []
    assert not window.translation_controller._manual_export_pending
    window._close_requested = False


@pytest.mark.parametrize("replacement", ["manager", "document"])
def test_held_manual_export_rejects_replaced_identity(
        execution_window, monkeypatch, tmp_path, replacement):
    window = execution_window
    manager, document = window.translation_controller._translation_session_manager, window.translation_controller._document
    document_id = window.workspace_page.translation_document_list.current_document_id
    held, tasks, dialogs = [], [], []
    monkeypatch.setattr(manager, "document_for_id_async", lambda i, callback: held.append(callback))
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", lambda *args: dialogs.append(args))
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    window.translation_controller._export_translation_documents((document_id,))
    if replacement == "manager":
        with monkeypatch.context() as patch:
            patch.setattr(window.translation_controller, "_translation_session_manager", object())
            held[0](document)
            assert dialogs == [] and tasks == []
        return
    else:
        window.translation_controller._forget_translation_documents((document_id,), delete_checkpoint=True)
        window.translation_controller._import_subtitle_paths([document.path], activate=True)
        assert window.workspace_page.translation_document_list.current_document_id != document_id
    held[0](document)
    assert dialogs == [] and tasks == []


def test_explicit_hidden_export_uses_retained_body_with_same_path_new_current(
        execution_window, monkeypatch, tmp_path):
    window = execution_window
    manager = window.translation_controller._translation_session_manager
    old = window.translation_controller._document
    old_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._forget_translation_documents((old_id,))
    window.translation_controller._import_subtitle_paths([old.path], activate=True)
    current = window.translation_controller._document
    current_id = window.workspace_page.translation_document_list.current_document_id
    current.set_translation(1, "new independent result", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    tasks = []
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    window.translation_controller._export_translation_documents((old_id,))
    assert len(tasks) == 1
    assert tasks[0]["document_id"] == old_id
    assert tasks[0]["translations"][1] == "previous"
    assert window.translation_controller._document is current
    assert window.translation_controller._document_manager.get(old.path) is current
    assert window.workspace_page.translation_document_list.current_document_id == current_id
    assert manager.document_for_id(old_id).translations[1] == "previous"


def test_late_old_forget_does_not_remove_same_path_independent_document(execution_window):
    window = execution_window
    manager = window.translation_controller._translation_session_manager
    old = window.translation_controller._document
    old_id = window.workspace_page.translation_document_list.current_document_id
    binding = _paused_physical_binding(manager, old_id)
    window.translation_controller._forget_translation_documents((old_id,))
    independent = copy.deepcopy(old)
    independent.translations[1] = "independent result"
    window.translation_controller._document_manager.replace(old.path, independent)
    new_id = manager.ensure_document(independent, origin="manual")
    window.translation_controller._switch_to_batch_file(old.path)
    manager.operations_cleaned((binding,))
    window.translation_controller._update_batch_list()
    assert window.translation_controller._document_manager.get(old.path) is independent
    assert window.translation_controller._document is independent
    assert window.workspace_page.translation_document_list.current_document_id == new_id
    assert old_id not in window.translation_controller._deferred_ui_forget


def test_manual_export_preparation_is_single_and_freezes_modal_inputs(execution_window, monkeypatch, tmp_path):
    window = execution_window
    manager, document = window.translation_controller._translation_session_manager, window.translation_controller._document
    document_id = window.workspace_page.translation_document_list.current_document_id
    held, tasks = [], []
    original_source = document.subtitles[0].text
    monkeypatch.setattr(manager, "document_for_id_async", lambda i, callback: held.append(callback))
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", lambda values, automatic: tasks.extend(values))
    def choose(*args):
        document.subtitles[0].text = "changed during modal"
        document.translations[1] = "changed during modal"
        _three_workspace_documents(window, tmp_path)
        return str(tmp_path)
    monkeypatch.setattr(controller_module.FileDialog, "getExistingDirectory", choose)
    window.translation_controller._export_translation_documents((document_id,))
    window.translation_controller._export_translation_documents((document_id,))
    assert len(held) == 1
    held[0](document)
    assert len(tasks) == 1
    assert tasks[0]["document_id"] == document_id
    assert tasks[0]["subtitles"][0].text == original_source
    assert tasks[0]["translations"][1] == "previous"


def test_close_flush_waits_for_video_references_before_subtitle_barrier(execution_window, monkeypatch, qapp):
    window = execution_window
    calls, video_callbacks = [], []
    with monkeypatch.context() as patch:
        patch.setattr(window.bili_upload_page, "flush_video_session", video_callbacks.append)
        patch.setattr(window, "close", lambda: calls.append("close requested"))
        patch.setattr(window.translation_controller._translation_session_manager, "flush_async", lambda callback: (calls.append("subtitle flush"), callback(True)))
        try:
            window._close_requested = True
            window._flush_work_sessions_for_close()
            assert calls == []
            assert window._session_flush_pending
            main_window_module.QTimer.singleShot(0, lambda: calls.append("video reference write enqueued"))
            video_callbacks[0](True)
            assert not window._session_flush_complete
            qapp.processEvents()
            assert calls[:2] == ["video reference write enqueued", "subtitle flush"]
            assert window._session_flush_complete
        finally:
            window._cancel_translation_closing()
            qapp.processEvents()


def test_cancelled_close_rejects_stale_video_flush_callback(execution_window, monkeypatch, qapp):
    window = execution_window
    callbacks, subtitle_flushes = [], []
    with monkeypatch.context() as patch:
        patch.setattr(window.bili_upload_page, "flush_video_session", callbacks.append)
        patch.setattr(window.translation_controller._translation_session_manager, "flush_async", subtitle_flushes.append)
        try:
            window._close_requested = True
            window._flush_work_sessions_for_close()
            window._cancel_translation_closing()
            callbacks[0](True)
            qapp.processEvents()
            assert not window._session_flush_complete
            assert not subtitle_flushes
        finally:
            window._cancel_translation_closing()
            qapp.processEvents()


@pytest.mark.parametrize("saved_active", ["none", "corrupt", "missing", "complete"])
def test_workspace_restores_visible_body_with_saved_active_fallback(qtbot, monkeypatch, tmp_path, saved_active):
    from gui.document_manager import DocumentManager
    from gui.translation_session_manager import TranslationSessionManager
    from subforge_app import local_data_paths
    from subforge_app.translation_session_store import TranslationSessionStore

    paths = [tmp_path / "complete.srt", tmp_path / "pending.srt"]
    paths[0].write_text(SRT, encoding="utf-8")
    paths[1].write_text(SRT.replace("Hello", "Pending hello"), encoding="utf-8")
    documents = DocumentManager()
    documents.import_paths([str(path) for path in paths])
    store = TranslationSessionStore(tmp_path / "restore-state" / "session.json")
    seed = TranslationSessionManager(documents, store=store)
    complete = documents.get(str(paths[0]))
    for sub_id in (1, 2):
        complete.set_translation(sub_id, "saved translation", controller_module.PostProcessSettings())
    ids = [seed.ensure_document(documents.get(str(path)), origin="manual") for path in paths]
    seed.set_active(None if saved_active == "none" else ids[0])
    seed.flush()
    seed.shutdown()
    if saved_active == "corrupt":
        store.document_path(ids[0]).write_text("{broken cache", encoding="utf-8")
    elif saved_active == "missing":
        store.document_path(ids[0]).unlink()
    monkeypatch.setattr(local_data_paths, "TRANSLATION_SESSION_PATH", store.session_path)

    def forbidden(*args, **kwargs):
        pytest.fail("restoration must not initiate translation, API requests or export")

    monkeypatch.setattr(TranslationWorkspaceController, "_submit_translation_request", forbidden)
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", forbidden)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", forbidden)
    monkeypatch.setattr(TranslationWorkspaceController, "_start_batch_export", forbidden)
    restored = MainWindow()
    qtbot.addWidget(restored)
    expected = 0 if saved_active == "complete" else 1
    assert not restored.translation_controller._workspace_restoring
    assert restored.translation_controller._document.path == str(paths[expected].resolve())
    assert restored.workspace_page.preview_model.document is restored.translation_controller._document
    assert restored.workspace_page.preview_model.rowCount() == 2
    assert restored.translation_controller._document.subtitles[0].text == ("Hello" if expected == 0 else "Pending hello")
    assert restored.workspace_page.translation_document_list.current_document_id == ids[expected]
    assert restored.translation_controller._document_manager.active_path == str(paths[expected].resolve())
    assert restored.workspace_page.translation_document_title_label.toolTip() == str(paths[expected].resolve())
    assert {view.document_id for view in restored.translation_controller._translation_session_manager.list_document_views()} == set(ids)
    assert restored.translation_controller._translation_tasks.active_task() is None
    assert restored.translation_controller._batch_worker is None
    if saved_active == "complete":
        index = restored.workspace_page.translation_document_list.findData(ids[expected])
        assert restored.workspace_page.progress_bar.value() == 100
        assert "已完成" in restored.workspace_page.translation_document_list.itemText(index)
        assert "已完成" in restored.workspace_page.btn_translate.text()
        assert "已完成" in restored.workspace_page.progress_label.text()
        assert "未完成" not in restored.workspace_page.progress_label.text()
        assert restored.translation_controller._batch_completed_paths == set()
    else:
        assert restored.workspace_page.progress_bar.value() == 0
    if saved_active not in {"corrupt", "missing"}:
        with pytest.raises(KeyError):
            restored.translation_controller._translation_session_manager.document_for_id(ids[1 - expected])


def test_idle_document_progress_tracks_real_edits_and_selection(execution_window, tmp_path):
    window = execution_window
    document = window.translation_controller._document
    first_path = document.path
    window.translation_controller._update_batch_list()
    assert window.workspace_page.progress_bar.value() == 50
    assert "已完成" not in window.workspace_page.progress_label.text()

    document.set_translation(2, "second translation", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    window.translation_controller._update_batch_list()
    index = window.workspace_page.translation_document_list.findData(
        window.translation_controller._translation_session_manager.document_id_for_path(first_path)
    )
    assert window.workspace_page.progress_bar.value() == 100
    assert "已完成" in window.workspace_page.translation_document_list.itemText(index)
    assert "已完成" in window.workspace_page.btn_translate.text()
    assert "已完成" in window.workspace_page.progress_label.text()
    assert window.translation_controller._batch_completed_paths == set()

    document.set_translation(2, "", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    window.translation_controller._update_batch_list()
    index = window.workspace_page.translation_document_list.findData(
        window.translation_controller._translation_session_manager.document_id_for_path(first_path)
    )
    assert window.workspace_page.progress_bar.value() == 50
    assert "已完成" not in window.workspace_page.translation_document_list.itemText(index)
    assert "已完成" not in window.workspace_page.progress_label.text()

    pending_path = tmp_path / "pending-after-edit.srt"
    pending_path.write_text(SRT.replace("Hello", "Another subtitle"), encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(pending_path)], activate=True)
    assert window.workspace_page.progress_bar.value() == 0
    window.translation_controller._switch_to_batch_file(first_path)
    assert window.workspace_page.progress_bar.value() == 50


@pytest.mark.parametrize(
    "status,summary,error,expected_button",
    [
        ("paused", "操作仍待完成", "", "继续"),
        ("failed", "操作仍待完成", "翻译失败原因", "重试"),
        ("save_failed", "操作仍待完成", "保存失败原因", "保存失败"),
        ("incomplete", "", "", ""),
    ],
)
def test_full_document_does_not_hide_pending_or_error_status(
    execution_window, monkeypatch, status, summary, error, expected_button
):
    from dataclasses import replace

    window = execution_window
    document = window.translation_controller._document
    document.set_translation(2, "second translation", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    manager = window.translation_controller._translation_session_manager
    document_id = window.workspace_page.translation_document_list.current_document_id
    original_views = manager.list_document_views()
    modified_views = tuple(
        replace(
            view,
            status=status,
            operation_pending=True,
            pending_operation_summary=summary,
            last_error=error,
        ) if view.document_id == document_id else view
        for view in original_views
    )
    monkeypatch.setattr(
        manager,
        "list_document_views",
        lambda *args, **kwargs: modified_views,
    )

    window.translation_controller._update_batch_list()
    window.translation_controller._render_batch_progress(document.path)
    index = window.workspace_page.translation_document_list.findData(document_id)
    selector_text = window.workspace_page.translation_document_list.itemText(index)
    assert "已完成" not in selector_text
    assert "已完成" not in window.workspace_page.btn_translate.text()
    assert "已完成" not in window.workspace_page.progress_label.text()
    if status == "paused":
        assert window.workspace_page.btn_translate.isEnabled()
        assert expected_button in window.workspace_page.btn_translate.text()
    elif status == "failed":
        assert expected_button in window.workspace_page.btn_translate.text()
    elif status == "save_failed":
        assert expected_button in window.workspace_page.progress_label.text()
    else:
        assert "未完成" in window.workspace_page.progress_label.text()


def test_reducer_aggregate_percent_survives_document_switch(execution_window, tmp_path):
    window = execution_window
    first_path = window.translation_controller._document.path
    window.translation_controller._document.set_translation(2, "second translation", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    second_path = tmp_path / "aggregate-second.srt"
    second_path.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(second_path)], activate=True)

    window.translation_controller._progress.begin_run(
        "aggregate-run",
        {first_path: 2, str(second_path.resolve()): 2},
        succeeded_baselines={first_path: 0, str(second_path.resolve()): 0},
    )
    window.translation_controller._progress.settle(
        first_path,
        target_count=2,
        succeeded_count=2,
    )
    window.translation_controller._batch_completed_paths.clear()

    window.translation_controller._render_batch_progress(first_path)
    assert window.workspace_page.progress_bar.value() == 50
    window.translation_controller._switch_to_batch_file(str(second_path.resolve()))
    window.translation_controller._render_batch_progress(str(second_path.resolve()))
    assert window.workspace_page.progress_bar.value() == 50


def test_idle_document_progress_uses_floor_for_large_subtitles(execution_window, tmp_path):
    window = execution_window

    def timestamp(seconds):
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},000"

    rows = [
        f"{index}\n{timestamp(index - 1)} --> {timestamp(index)}\nSample {index}"
        for index in range(1, 991)
    ]
    source = tmp_path / "progress-990.srt"
    source.write_text("\n\n".join(rows) + "\n", encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    document = window.translation_controller._document
    settings = window.translation_controller._post_process_settings()
    for subtitle_id in range(1, 990):
        document.set_translation(subtitle_id, f"Translation {subtitle_id}", settings)
    window.translation_controller._persist_working_document()
    window.translation_controller._update_batch_list()
    window.translation_controller._render_batch_progress(document.path)

    assert document.translated_count() == 989
    assert window.workspace_page.progress_bar.value() == 99


@pytest.mark.serial
def test_completed_workspace_990_rows_stays_readable_across_themes_and_sizes(
    qtbot, qapp, tmp_path, monkeypatch
):
    from qfluentwidgets import Theme, qconfig
    from gui.fluent_theme import apply_fluent_theme, set_fluent_theme
    def forbidden(*args, **kwargs):
        pytest.fail("the completed workspace check must not translate or export")

    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", forbidden)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", forbidden)
    apply_fluent_theme(qapp, qconfig.themeMode.value)
    window = MainWindow()
    qtbot.addWidget(window)
    monkeypatch.setattr(window.translation_controller, "_start_batch_export", forbidden)
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)

    def timestamp(seconds):
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},000"

    rows = [
        f"{index}\n{timestamp(index - 1)} --> {timestamp(index)}\nSample {index}"
        for index in range(1, 991)
    ]
    source = tmp_path / "I Became An Unstoppable Player.srt"
    source.write_text("\n\n".join(rows) + "\n", encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    document = window.translation_controller._document
    settings = window.translation_controller._post_process_settings()
    for subtitle_id in range(1, 991):
        document.set_translation(subtitle_id, f"Translation {subtitle_id}", settings)
    window.translation_controller._persist_working_document()
    window.translation_controller._update_preview_summary()
    window.translation_controller._update_batch_list()
    assert "已翻译 990" in window.workspace_page.preview_count_label.text()
    document_id = window.workspace_page.translation_document_list.current_document_id
    manager = window.translation_controller._translation_session_manager
    qtbot.waitUntil(lambda: any(
        view.document_id == document_id and view.saved_count == 990
        for view in manager.list_document_views()
    ))
    assert not window.translation_controller._workspace_restoring
    assert window.translation_controller._batch_completed_paths == set()
    page = window.workspace_page
    status_bar = page.translation_status_bar
    cards = (page.file_pane, page.content_pane, status_bar)

    saved_theme = qconfig.themeMode.value
    screenshot_dir = (
        Path(__file__).resolve().parents[1]
        / "local_data" / "logs" / "review"
    )
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    try:
        for theme, theme_name in ((Theme.LIGHT, "light"), (Theme.DARK, "dark")):
            set_fluent_theme(theme)
            for width, height in ((1200, 760), (800, 620)):
                window.resize(width, height)
                window.show()
                qtbot.waitExposed(window)
                window.grab()
                QApplication.processEvents()
                qtbot.waitUntil(lambda: _workspace_controls_and_first_row_visible(window))
                assert _workspace_controls_and_first_row_visible(window)
                assert window.workspace_page.progress_bar.value() == 100
                index = window.workspace_page.translation_document_list.findData(document_id)
                assert "已完成" in window.workspace_page.translation_document_list.itemText(index)
                assert "已完成" in window.workspace_page.btn_translate.text()
                assert "已完成" in window.workspace_page.progress_label.text()
                assert "未完成" not in window.workspace_page.progress_label.text()
                summary = page.status_summary_label
                assert summary.mapTo(status_bar, QPoint(0, 0)).y() > window.workspace_page.progress_bar.y()
                assert window.workspace_page.progress_bar.width() == status_bar.width()
                QApplication.processEvents()
                rendered = window.grab()
                _assert_workspace_controls_and_first_row_visible(window)
                image = rendered.toImage()
                device_pixel_ratio = rendered.devicePixelRatio()
                expected_lightness = 100 if theme == Theme.DARK else 180
                for card in cards:
                    point = card.mapTo(window, QPoint(8, 8))
                    color = image.pixelColor(
                        round(point.x() * device_pixel_ratio),
                        round(point.y() * device_pixel_ratio),
                    )
                    if theme == Theme.DARK:
                        assert color.lightness() < expected_lightness
                    else:
                        assert color.lightness() > expected_lightness
                label_origin = summary.mapTo(window, QPoint(0, 0))
                label_rect = QRect(
                    round(label_origin.x() * device_pixel_ratio),
                    round(label_origin.y() * device_pixel_ratio),
                    round(summary.width() * device_pixel_ratio),
                    round(summary.height() * device_pixel_ratio),
                )
                label_image = image.copy(label_rect)
                label_lightness = [
                    label_image.pixelColor(x, y).lightness()
                    for y in range(label_image.height())
                    for x in range(label_image.width())
                ]
                if theme == Theme.DARK:
                    assert max(label_lightness) > 128
                else:
                    assert min(label_lightness) < 128
                progress_point = window.workspace_page.progress_bar.mapTo(
                    window, window.workspace_page.progress_bar.rect().center()
                )
                progress_color = image.pixelColor(
                    round(progress_point.x() * device_pixel_ratio),
                    round(progress_point.y() * device_pixel_ratio),
                )
                assert progress_color.red() > progress_color.blue() + 60
                screenshot = screenshot_dir / (
                    f"translation-workspace-completed-{theme_name}-{width}x{height}.png"
                )
                assert rendered.save(str(screenshot))
    finally:
        set_fluent_theme(saved_theme)
        window.close()
        qtbot.waitUntil(lambda: window._session_flush_complete)


def test_late_saved_body_does_not_replace_newly_imported_object(monkeypatch, tmp_path):
    from gui.document_manager import DocumentManager
    from gui.translation_session_manager import StaleOperationError, TranslationSessionManager
    from subforge_app.translation_session_store import TranslationSessionStore

    source = tmp_path / "late.srt"
    source.write_text(SRT, encoding="utf-8")
    documents = DocumentManager()
    documents.import_paths([str(source)])
    store = TranslationSessionStore(tmp_path / "late-state" / "session.json")
    seed = TranslationSessionManager(documents, store=store)
    document_id = seed.ensure_document(documents.get(str(source)), origin="manual")
    seed.flush()
    seed.shutdown()
    documents = DocumentManager()
    manager = TranslationSessionManager(documents, store=store)
    try:
        manager.restore_catalog()
        callbacks, results = [], []

        def hold_publish(function, callback):
            payload = function()
            callbacks.append(lambda: callback(payload))

        monkeypatch.setattr(manager, "_submit_async", hold_publish)
        manager.document_for_id_async(document_id, results.append)
        source.write_text(SRT.replace("Hello", "New imported text"), encoding="utf-8")
        documents.import_paths([str(source)])
        imported = documents.get(str(source))
        callbacks[0]()
        assert isinstance(results[0], StaleOperationError)
        assert documents.get(str(source)) is imported
        assert imported.subtitles[0].text == "New imported text"
        with pytest.raises(KeyError):
            manager.document_for_id(document_id)
        assert manager.list_document_views()[0].document_id == document_id
    finally:
        manager.shutdown()


@pytest.mark.serial
def test_recreated_main_window_restores_active_document_without_api(qtbot, monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("restoration must not initiate translation or API requests")
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", forbidden)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", forbidden)
    window = MainWindow()
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    paths = [tmp_path / "restore-a.srt", tmp_path / "restore-b.srt"]
    for path in paths:
        path.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(path) for path in paths], activate=True)
    window.translation_controller._switch_to_batch_file(str(paths[1].resolve()))
    document_id = window.workspace_page.translation_document_list.current_document_id
    window.translation_controller._document.set_translation(1, "saved by user", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    window.close()
    qtbot.waitUntil(lambda: window._session_flush_complete)
    qtbot.waitUntil(lambda: window.translation_controller._translation_session_manager._closed)
    restored = MainWindow()
    qtbot.addWidget(restored)
    qtbot.waitUntil(lambda: not restored.translation_controller._workspace_restoring)
    assert restored.workspace_page.translation_document_list.current_document_id == document_id
    assert restored.translation_controller._document.path == str(paths[1].resolve())
    assert restored.translation_controller._document.translations[1] == "saved by user"
    assert restored.translation_controller._translation_tasks.active_task() is None
    assert restored.translation_controller._batch_worker is None
    restored.close()
    qtbot.waitUntil(lambda: restored._session_flush_complete)
    qtbot.waitUntil(lambda: restored.translation_controller._translation_session_manager._closed)


@pytest.mark.serial
@pytest.mark.parametrize("rename_video", [False, True])
def test_recreated_main_window_retry_recovers_automatic_video_link(
        qtbot, monkeypatch, tmp_path, rename_video):
    from gui import subtitle_video_link_controller as video_link_module
    from media_source.embedded_metadata import EmbeddedMetadataReadResult, VideoMetadata
    from subforge_app import local_data_paths

    def forbidden(*args, **kwargs):
        pytest.fail("video link recovery must not start translation or API requests")

    monkeypatch.setattr(local_data_paths, "TRANSLATION_SESSION_PATH", tmp_path / "workspace" / "session.json")
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", forbidden)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", forbidden)
    monkeypatch.setattr(TranslationWorkspaceController, "_submit_translation_request", forbidden)
    monkeypatch.setattr(video_link_module, "read_embedded_metadata_result",
        lambda path, *args, **kwargs: EmbeddedMetadataReadResult("no_tags", VideoMetadata(
            key=path, media_path=path, title="Embedded title",
            description="Embedded description",
        )))
    dispatchers = []

    def dispatcher_factory():
        dispatcher = ControlledVideoLinkDispatcher()
        dispatchers.append(dispatcher)
        return dispatcher

    monkeypatch.setattr(video_link_module, "DEFAULT_LINK_DISPATCHER_FACTORY", dispatcher_factory)
    source = tmp_path / "clip.srt"
    source.write_text(SRT, encoding="utf-8")
    initial_video = tmp_path / "clip.mp4"
    initial_video.write_bytes(b"video")

    window = MainWindow()
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    qtbot.waitUntil(lambda: len(dispatchers) == 1)
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    document_id = window.workspace_page.translation_document_list.current_document_id
    first_controller = window.translation_controller._subtitle_video_link_controller
    first_dispatcher = dispatchers[0]
    _finish_video_link(first_controller, first_dispatcher, qtbot, document_id)
    assert first_controller.result_for(document_id).video_path == str(initial_video.resolve())

    original_record = window.bili_upload_page.session.find_by_path(str(initial_video.resolve()))
    assert original_record is not None
    record_id = original_record.record_id
    window.bili_upload_page.session.update_source_edits(
        record_id, title="", description="", manual=True,
    )
    window.bili_upload_page._mark_video_session_dirty()
    manual_flushes = []
    window.bili_upload_page.flush_video_session(manual_flushes.append)
    qtbot.waitUntil(lambda: bool(manual_flushes))
    assert manual_flushes.pop() is True

    window.close()
    qtbot.waitUntil(lambda: window._session_flush_complete)
    qtbot.waitUntil(lambda: window.translation_controller._translation_session_manager._closed)
    expected_video = initial_video
    if rename_video:
        expected_video = tmp_path / "clip.mkv"
        initial_video.rename(expected_video)

    restored = MainWindow()
    qtbot.addWidget(restored)
    qtbot.waitUntil(lambda: not restored.translation_controller._workspace_restoring)
    qtbot.waitUntil(lambda: len(dispatchers) == 2)
    assert restored.workspace_page.translation_document_list.current_document_id == document_id
    assert restored.translation_controller._document.path == str(source.resolve())
    controller = restored.translation_controller._subtitle_video_link_controller
    dispatcher = dispatchers[1]
    assert document_id in controller._items
    _finish_video_link(controller, dispatcher, qtbot, document_id)
    assert controller.result_for(document_id).video_path == str(expected_video.resolve())

    previous_token = controller._tokens[document_id]
    restored.workspace_page.action_relink_video.trigger()
    assert controller._tokens.get(document_id) != previous_token
    _finish_video_link(controller, dispatcher, qtbot, document_id)

    current_view = next(view for view in restored.translation_controller._translation_session_manager.list_document_views()
        if view.document_id == document_id)
    assert restored.workspace_page.translation_document_list.current_document_id == document_id
    assert current_view.source_video_path == str(expected_video.resolve())
    assert current_view.video_link_state == "linked"
    assert controller.result_for(document_id).state == "linked"
    recovered_record = restored.bili_upload_page.session.find_by_path(str(expected_video.resolve()))
    assert recovered_record is not None
    if rename_video:
        old_record = restored.bili_upload_page.session.get(record_id)
        assert old_record is not None
        assert old_record.source.title == ""
        assert old_record.source.description == ""
        assert recovered_record.record_id != record_id
    else:
        assert recovered_record.record_id == record_id
        assert recovered_record.source.title == ""
        assert recovered_record.source.description == ""

    restored.close()
    qtbot.waitUntil(lambda: restored._session_flush_complete)
    qtbot.waitUntil(lambda: restored.translation_controller._translation_session_manager._closed)


@pytest.mark.serial
def test_long_path_workspace_at_800x620_and_cancelled_close(qtbot, tmp_path, monkeypatch):
    """Real window exposure and writer lifecycle belong to the exclusive lane."""
    window = MainWindow()
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    folder = tmp_path / ("long-source-directory-" * 2)
    folder.mkdir()
    source = folder / ("long-subtitle-filename-" * 2 + ".srt")
    source.write_text(SRT, encoding="utf-8")
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    window.resize(800, 620)
    window.show()
    qtbot.waitExposed(window)
    qtbot.waitUntil(lambda: _workspace_controls_and_first_row_visible(window))
    _assert_workspace_controls_and_first_row_visible(window)

    # Keep this synthetic ambiguous result stable while real import callbacks
    # finish. Restore rendering before exercising the actual close lifecycle.
    with monkeypatch.context() as patch:
        patch.setattr(window.translation_controller, "_render_current_video_link", lambda *_args, **_kwargs: None)
        # Resizing and candidate controls must keep the command bar, the
        # status bar and the first table row reachable.
        window.resize(960, 740)
        window.resize(800, 620)
        controls_viewport = window.workspace_page.content_pane
        from gui.translation_workspace_model import build_video_link_view
        window.translation_controller._translation_video_cache = (
            window.translation_controller._translation_active_document_id(),
            build_video_link_view("ambiguous", candidates=(
                (str(folder / "one.mp4"), "one.mp4"), (str(folder / "two.mp4"), "two.mp4"),
            )),
        )
        window.translation_controller._render_translation_capabilities()
        qtbot.waitUntil(lambda: (
            _workspace_controls_and_first_row_visible(window)
            and _fully_visible_in(window.workspace_page.translation_video_button, controls_viewport)
        ))
        assert _fully_visible_in(window.workspace_page.translation_video_button, controls_viewport)
        assert len(window.workspace_page.video_candidate_actions) == 2
        _assert_workspace_controls_and_first_row_visible(window)

        page = window.workspace_page
        assert page.is_file_pane_collapsed()
        splitter = window.workspace_page.workspace_splitter
        assert splitter.indexOf(page.file_pane) == -1
        # Drag the docked pane at a wide size; the width survives the narrow
        # drawer layout, preview toggling and hide/show.
        window.resize(1200, 850)
        qtbot.waitUntil(lambda: not page.is_file_pane_collapsed())
        before_drag = splitter.sizes()
        handle = splitter.handle(1)
        center = handle.rect().center()
        qtbot.mousePress(handle, Qt.LeftButton, pos=center)
        drag_pos = center + QPoint(20, 0)
        QApplication.sendEvent(
            handle,
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(drag_pos),
                QPointF(handle.mapToGlobal(drag_pos)),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            ),
        )
        qtbot.mouseRelease(handle, Qt.LeftButton, pos=drag_pos)
        qtbot.waitUntil(lambda: splitter.sizes()[0] == before_drag[0] + 20)
        dragged_width = splitter.sizes()[0]
        window.resize(800, 620)
        qtbot.waitUntil(lambda: page.is_file_pane_collapsed()
                        and _workspace_controls_and_first_row_visible(window))
        window.resize(1200, 850)
        qtbot.waitUntil(lambda: not page.is_file_pane_collapsed()
                        and splitter.sizes()[0] == dragged_width)
        dragged_sizes = splitter.sizes()
        _assert_workspace_controls_and_first_row_visible(window)
        window.workspace_page.set_preview_visible(False)
        qtbot.waitUntil(lambda: not window.workspace_page.preview_group.isVisible())
        window.workspace_page.set_preview_visible(True)
        qtbot.waitUntil(lambda: _workspace_controls_and_first_row_visible(window))
        qtbot.waitUntil(lambda: splitter.sizes() == dragged_sizes)
        _assert_workspace_controls_and_first_row_visible(window)
        window.hide()
        window.show()
        qtbot.waitExposed(window)
        qtbot.waitUntil(lambda: _workspace_controls_and_first_row_visible(window))
        assert splitter.sizes() == dragged_sizes
        window.resize(800, 620)
        qtbot.waitUntil(lambda: page.is_file_pane_collapsed()
                        and _workspace_controls_and_first_row_visible(window))
        assert not window.workspace_page.log_text.isVisible()
        screenshot = Path(__file__).resolve().parents[1] / "local_data" / "logs" / "review" / "translation-workspace-800x620.png"
        screenshot.parent.mkdir(parents=True, exist_ok=True)
        assert window.grab().save(str(screenshot))
        assert window.size() == QSize(800, 620)
        assert window.workspace_page.translation_document_title_label.toolTip() == str(source.resolve())
        assert window.workspace_page.translation_document_title_label.text() == source.name
        for control in (page.btn_toggle_file_pane,
                        window.workspace_page.command_stack.currentWidget()):
            origin = control.mapTo(window, control.rect().topLeft())
            assert origin.x() >= 0 and origin.x() + control.width() <= window.width()
    first = QCloseEvent()
    window.closeEvent(first)
    assert not first.isAccepted()
    window._cancel_translation_closing()
    assert not window.translation_controller._translation_tasks.closing
    window.translation_controller._document.set_translation(1, "after cancel", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    window.close()
    qtbot.waitUntil(lambda: window._session_flush_complete)
    qtbot.waitUntil(lambda: not window.isVisible())


def _fully_visible_in(widget, viewport):
    bounds = QRect(viewport.mapFromGlobal(widget.mapToGlobal(QPoint(0, 0))), widget.size())
    return widget.isVisible() and not widget.visibleRegion().isEmpty() and viewport.rect().contains(bounds)


def _workspace_required_controls(window):
    page = window.workspace_page
    return (
        window.workspace_page.translation_scope_combo, page.command_stack.currentWidget(),
        window.workspace_page.btn_more_translation_actions, page.status_summary_label,
        window.workspace_page.progress_bar,
    )


def _file_access_visible(window):
    page = window.workspace_page
    if page.is_file_pane_collapsed():
        return _fully_visible_in(page.btn_toggle_file_pane, page.content_pane)
    return _fully_visible_in(window.workspace_page.translation_document_list, page.file_pane)


def _workspace_controls_and_first_row_visible(window):
    page = window.workspace_page
    status_bar = page.translation_status_bar
    if not _file_access_visible(window):
        return False
    if not _fully_visible_in(status_bar, page):
        return False
    if not all(
        _fully_visible_in(control, status_bar)
        for control in _workspace_required_controls(window)
    ):
        return False
    if not _fully_visible_in(window.workspace_page.btn_export_menu, page.content_pane):
        return False
    table = window.workspace_page.preview_table
    header = table.horizontalHeader()
    row = table.visualRect(table.model().index(0, 0))
    return (
        _fully_visible_in(header, table)
        and _fully_visible_in(table, window.workspace_page.preview_group)
        and not table.viewport().visibleRegion().isEmpty()
        and not row.isEmpty()
        and table.viewport().rect().contains(row)
    )


def _assert_workspace_controls_and_first_row_visible(window):
    page = window.workspace_page
    status_bar = page.translation_status_bar
    assert _file_access_visible(window)
    assert _fully_visible_in(status_bar, page)
    for control in _workspace_required_controls(window):
        assert _fully_visible_in(control, status_bar), control.objectName() or type(control).__name__
    assert _fully_visible_in(window.workspace_page.btn_export_menu, page.content_pane)
    assert _workspace_controls_and_first_row_visible(window)


def _prepare_lazy_workspace_document(window, tmp_path):
    """Create a persisted, visible document whose loaded body is absent in memory."""
    manager = window.translation_controller._translation_session_manager
    first = window.translation_controller._document
    first_path = first.path
    first_id = manager.document_id_for_path(first_path)
    second_path = tmp_path / "other-lazy.srt"
    second_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nOther document\n",
        encoding="utf-8",
    )
    window.translation_controller._import_subtitle_paths([str(second_path)], activate=True)
    second = window.translation_controller._document
    second.set_translation(1, "other previous", window.translation_controller._post_process_settings())
    window.translation_controller._persist_working_document()
    second_path = second.path
    second_id = manager.document_id_for_path(second_path)
    manager.flush()
    window.translation_controller._switch_to_batch_file(first_path)
    manager.flush()

    manager._documents.pop(second_id, None)
    manager._records.pop(second_id, None)
    window.translation_controller._document_manager.remove_paths({second_path})
    window.translation_controller._update_batch_list()
    window.workspace_page.preview_table.selectRow(0)
    with pytest.raises(KeyError):
        manager.document_for_id(second_id)
    return first, first_id, second_path, second_id


def _hold_lazy_workspace_activation(window, monkeypatch, document_id):
    manager = window.translation_controller._translation_session_manager
    selector = window.workspace_page.translation_document_list
    held = []
    original_submit = manager._submit_async
    with monkeypatch.context() as patch:
        patch.setattr(
            manager,
            "_submit_async",
            lambda function, callback: held.append((function, callback)),
        )
        selector.setCurrentIndex(selector.findData(document_id))
    assert len(held) == 1
    return held, original_submit


def _publish_held_workspace_activation(held, original_submit, index=0):
    function, callback = held.pop(index)
    original_submit(function, callback)


@pytest.mark.parametrize("damage", ["missing", "broken"])
def test_lazy_workspace_activation_failure_returns_to_real_preview(
    execution_window, monkeypatch, tmp_path, damage
):
    window = execution_window
    first, first_id, second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    manager = window.translation_controller._translation_session_manager
    body_path = manager._store.document_path(second_id)
    if damage == "missing":
        body_path.unlink()
    else:
        body_path.write_text("{broken json", encoding="utf-8")
    catalog_changes = []
    manager.catalog_changed.connect(lambda: catalog_changes.append(True))
    before_task = window.translation_controller._translation_tasks.active_task()

    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    assert window.translation_controller._workspace_pending_document_id == second_id
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._document is first
    _publish_held_workspace_activation(held, original_submit)

    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document is first
    assert window.workspace_page.preview_model.document is first
    assert window.translation_controller._translation_tasks.active_task() is before_task
    assert first.translations[1] == "previous"
    assert "恢复字幕失败" in window.workspace_page.log_text.toPlainText()
    assert catalog_changes == []
    assert window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION)
    ) & Qt.ItemIsEditable
    assert window.workspace_page.action_export_original.isEnabled()


def test_lazy_workspace_activation_submit_exception_returns_to_real_preview(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    first, first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    manager = window.translation_controller._translation_session_manager
    before_task = window.translation_controller._translation_tasks.active_task()
    with monkeypatch.context() as patch:
        patch.setattr(
            manager,
            "document_for_id_async",
            lambda _document_id, _callback: (_ for _ in ()).throw(OSError("submit failed")),
        )
        window.workspace_page.translation_document_list.setCurrentIndex(
            window.workspace_page.translation_document_list.findData(second_id)
        )

    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document is first
    assert window.workspace_page.preview_model.document is first
    assert window.translation_controller._translation_tasks.active_task() is before_task
    assert first.translations[1] == "previous"
    assert "submit failed" in window.workspace_page.log_text.toPlainText()


def test_lazy_workspace_pending_makes_old_preview_read_only_and_handlers_inert(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    first, _first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, _original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    assert held
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.workspace_page.preview_model.document is first
    assert window.workspace_page.translation_document_title_label.text() == Path(first.path).name
    assert window.workspace_page.translation_document_title_label.toolTip() == first.path
    assert window.workspace_page.current_document_progress_label.text() == "当前：正在加载所选字幕…"
    assert not (window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION)
    ) & Qt.ItemIsEditable)
    assert not window.workspace_page.preview_model.setData(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION),
        "Changed while loading",
        Qt.EditRole,
    )
    assert first.translations[1] == "previous"
    assert not window.workspace_page.preview_table.isEnabled()
    assert not window.workspace_page.action_export_original.isEnabled()
    assert not window.workspace_page.action_export_translated.isEnabled()
    assert not window.workspace_page.action_retranslate_selected.isEnabled()
    assert not window.workspace_page.action_retranslate_current_full.isEnabled()
    assert not window.workspace_page.action_prioritize_current.isEnabled()
    assert not window.workspace_page.btn_translate.isEnabled()
    assert window.workspace_page.translation_document_list.isEnabled()
    assert window.workspace_page.btn_import_subtitles.isEnabled()

    dialogs, requests, writes = [], [], []
    monkeypatch.setattr(
        controller_module.FileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: dialogs.append((args, kwargs)),
    )
    monkeypatch.setattr(window.translation_controller, "_submit_translation_request", requests.append)
    monkeypatch.setattr(controller_module, "write_srt", lambda *args, **kwargs: writes.append(args))
    window.translation_controller._on_export_original()
    window.translation_controller._on_export_translated()
    window.translation_controller._on_retranslate_selected([0])
    window.translation_controller._on_retranslate_current_full()
    window.translation_controller._on_start()
    window.translation_controller._on_prioritize_current_file()
    window.workspace_page.action_export_original.trigger()
    window.workspace_page.action_export_translated.trigger()
    window.workspace_page.action_retranslate_selected.trigger()
    window.workspace_page.action_retranslate_current_full.trigger()
    window.workspace_page.btn_translate.click()
    assert window.translation_controller._preview_edit_blocked()
    assert dialogs == []
    assert requests == []
    assert writes == []
    assert first.translations[1] == "previous"


def test_lazy_workspace_activation_success_switches_preview_and_exports_selected_body(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    _first, _first_id, second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    _publish_held_workspace_activation(held, original_submit)

    second = window.translation_controller._document
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.workspace_page.preview_model.document is second
    assert second.path == second_path
    assert second.subtitles[0].text == "Other document"
    assert window.workspace_page.preview_table.isEnabled()
    assert window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION)
    ) & Qt.ItemIsEditable
    assert window.workspace_page.action_export_original.isEnabled()
    assert window.workspace_page.action_export_translated.isEnabled()

    requests = []
    monkeypatch.setattr(window.translation_controller, "_submit_translation_request", requests.append)
    window.workspace_page.preview_table.selectRow(0)
    window.translation_controller._on_retranslate_selected()
    assert len(requests) == 1
    assert requests[0].document_ids == (second_id,)
    assert requests[0].row_ids == (second.subtitles[0].id,)

    original_output = tmp_path / "original-export.srt"
    translated_output = tmp_path / "translated-export.srt"
    defaults = []
    monkeypatch.setattr(
        controller_module.FileDialog,
        "getSaveFileName",
        lambda _parent, title, default, *_args: (
            defaults.append((title, default))
            or (str(original_output if "原文" in title else translated_output), "")
        ),
    )
    monkeypatch.setattr(window.translation_controller, "_request_translated_stems",
        lambda paths, ready, _cancel: ready({second_path: Path(second_path).stem}),
    )
    monkeypatch.setattr(window.translation_controller, "_confirm_diagnostics_export", lambda _documents: True)
    window.translation_controller._on_export_original()
    window.translation_controller._on_export_translated()
    assert "Other document" in original_output.read_text(encoding="utf-8")
    assert "other previous" in translated_output.read_text(encoding="utf-8")
    assert Path(defaults[0][1]).name == "other-lazy.original.srt"
    assert Path(defaults[1][1]).name == "other-lazy.srt"


@pytest.mark.parametrize("late_result", ["success", "missing"])
def test_catalog_refresh_and_new_selection_supersede_late_lazy_activation(
    execution_window, monkeypatch, tmp_path, late_result
):
    window = execution_window
    _first, first_id, second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    manager = window.translation_controller._translation_session_manager
    manager.catalog_changed.emit()
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._workspace_pending_document_id == second_id
    selector = window.workspace_page.translation_document_list
    selector.setCurrentIndex(selector.findData(first_id))
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    if late_result == "missing":
        manager._store.document_path(second_id).unlink()
    _publish_held_workspace_activation(held, original_submit)
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document.path.endswith("source.srt")
    assert window.workspace_page.preview_model.document is window.translation_controller._document


def test_explicit_import_supersedes_late_lazy_workspace_activation(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    _first, _first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    explicit_path = tmp_path / "explicit-new.srt"
    explicit_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nExplicit document\n",
        encoding="utf-8",
    )
    window.translation_controller._import_subtitle_paths([str(explicit_path)], activate=True)
    explicit_id = window.workspace_page.translation_document_list.current_document_id
    explicit_document = window.translation_controller._document
    assert window.translation_controller._workspace_pending_document_id is None
    _publish_held_workspace_activation(held, original_submit)
    assert window.workspace_page.translation_document_list.current_document_id == explicit_id
    assert window.translation_controller._document is explicit_document
    assert window.workspace_page.preview_model.document is explicit_document


def test_cancelled_close_resumes_pending_lazy_workspace_activation(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    first, _first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    window.translation_controller._translation_tasks.begin_closing()
    _publish_held_workspace_activation(held, original_submit)
    assert window.translation_controller._document is first
    assert window.workspace_page.preview_model.document is first
    assert window.translation_controller._workspace_pending_document_id == second_id
    window._cancel_translation_closing()
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._document.path.endswith("other-lazy.srt")
    assert window.workspace_page.preview_model.document is window.translation_controller._document


def test_hidden_pending_lazy_document_returns_to_real_preview(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    first, first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)
    manager = window.translation_controller._translation_session_manager

    manager.forget_documents((second_id,), delete_checkpoint=False)
    window.translation_controller._update_batch_list()
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document is first
    assert window.workspace_page.preview_model.document is first
    assert window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION)
    ) & Qt.ItemIsEditable
    assert window.workspace_page.action_export_original.isEnabled()
    _publish_held_workspace_activation(held, original_submit)
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document is first
    assert window.workspace_page.preview_model.document is first


@pytest.mark.parametrize("has_previous", [True, False])
def test_direct_lazy_activation_shows_loading_without_preview(
    execution_window, monkeypatch, tmp_path, has_previous
):
    window = execution_window
    _first, _first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    if not has_previous:
        window.translation_controller._document = None
        window.translation_controller._document_manager._active_path = None
        window.translation_controller._clear_preview_ui()
        window.translation_controller._update_batch_list()

    manager = window.translation_controller._translation_session_manager
    held = []
    original_submit = manager._submit_async
    with monkeypatch.context() as patch:
        patch.setattr(
            manager,
            "_submit_async",
            lambda function, callback: held.append((function, callback)),
        )
        window.translation_controller._activate_translation_document(second_id)

    assert len(held) == 1
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._workspace_pending_document_id == second_id
    assert "正在加载所选字幕" in window.workspace_page.current_document_progress_label.text()
    assert not window.workspace_page.translation_document_metadata_summary.isHidden()
    assert not window.workspace_page.action_export_original.isEnabled()
    assert not window.workspace_page.action_export_translated.isEnabled()
    assert not window.workspace_page.preview_table.isEnabled()
    if has_previous:
        assert not (window.workspace_page.preview_model.flags(
            window.workspace_page.preview_model.index(0, COL_TRANSLATION)
        ) & Qt.ItemIsEditable)
    else:
        assert window.workspace_page.preview_model.rowCount() == 0

    _publish_held_workspace_activation(held, original_submit)
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._document.path.endswith("other-lazy.srt")
    assert window.workspace_page.preview_model.document is window.translation_controller._document
    assert window.workspace_page.preview_table.isEnabled()
    assert window.workspace_page.action_export_original.isEnabled()
    assert window.workspace_page.action_export_translated.isEnabled()
    assert window.workspace_page.preview_model.flags(
        window.workspace_page.preview_model.index(0, COL_TRANSLATION)
    ) & Qt.ItemIsEditable
    assert window.workspace_page.preview_table.isEnabled()


def test_forgetting_active_preview_cancels_pending_activation_until_cleanup_fallback(
    execution_window, monkeypatch, tmp_path
):
    window = execution_window
    _first, first_id, _second_path, second_id = _prepare_lazy_workspace_document(window, tmp_path)
    manager = window.translation_controller._translation_session_manager
    binding = _paused_physical_binding(manager, first_id)
    held, original_submit = _hold_lazy_workspace_activation(window, monkeypatch, second_id)

    window.translation_controller._forget_translation_documents((first_id,), delete_checkpoint=False)
    assert window.translation_controller._workspace_pending_document_id is None
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    _publish_held_workspace_activation(held, original_submit)
    assert window.workspace_page.translation_document_list.current_document_id == first_id
    assert window.translation_controller._document.path.endswith("source.srt")

    manager.operations_cleaned((binding,))
    window.translation_controller._update_batch_list()
    assert window.workspace_page.translation_document_list.current_document_id == second_id
    assert window.translation_controller._document.path.endswith("other-lazy.srt")
    assert window.workspace_page.preview_model.document is window.translation_controller._document


@pytest.mark.serial
@pytest.mark.parametrize("restart", [False, True])
def test_packed_subtitle_and_video_link_can_be_retried(restart, qtbot, monkeypatch, tmp_path):
    from gui import subtitle_video_link_controller as video_link_module
    from media_source.embedded_metadata import EmbeddedMetadataReadResult, VideoMetadata
    from subforge_app import local_data_paths

    def forbidden(*args, **kwargs):
        pytest.fail("packing a video link must not start translation or API requests")

    monkeypatch.setattr(local_data_paths, "TRANSLATION_SESSION_PATH", tmp_path / "workspace" / "session.json")
    monkeypatch.setattr(controller_module.BatchTranslateWorker, "start", forbidden)
    monkeypatch.setattr("core.llm.client.LLMClient.chat", forbidden)
    monkeypatch.setattr(TranslationWorkspaceController, "_submit_translation_request", forbidden)
    monkeypatch.setattr(video_link_module, "read_embedded_metadata_result",
        lambda path, *args, **kwargs: EmbeddedMetadataReadResult("no_tags", VideoMetadata(
            key=path, media_path=path, title="Embedded title", description="Embedded description",
        )))
    dispatchers = []

    def dispatcher_factory():
        dispatcher = ControlledVideoLinkDispatcher()
        dispatchers.append(dispatcher)
        return dispatcher

    monkeypatch.setattr(video_link_module, "DEFAULT_LINK_DISPATCHER_FACTORY", dispatcher_factory)
    old_subtitle = tmp_path / "clip.srt"
    old_video = tmp_path / "clip.mp4"
    old_subtitle.write_text(SRT, encoding="utf-8")
    old_video.write_bytes(b"video")
    old_subtitle_path = str(old_subtitle.resolve())
    old_video_path = str(old_video.resolve())

    window = MainWindow()
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: not window.translation_controller._workspace_restoring)
    qtbot.waitUntil(lambda: len(dispatchers) == 1)
    window.translation_controller._import_subtitle_paths([old_subtitle_path], activate=True)
    document_id = window.workspace_page.translation_document_list.current_document_id
    controller = window.translation_controller._subtitle_video_link_controller
    _finish_video_link(controller, dispatchers[0], qtbot, document_id)
    original_record = window.bili_upload_page.session.find_by_path(old_video_path)
    assert original_record is not None
    record_id = original_record.record_id
    window.bili_upload_page.session.update_source_edits(
        record_id, title="", description="", manual=True,
    )
    window.bili_upload_page._mark_video_session_dirty()
    edit_flushes = []
    window.bili_upload_page.flush_video_session(edit_flushes.append)
    qtbot.waitUntil(lambda: bool(edit_flushes))
    assert edit_flushes.pop() is True

    packed_directory = tmp_path / "clip"
    packed_directory.mkdir()
    packed_subtitle = packed_directory / "clip.srt"
    packed_video = packed_directory / "clip.mp4"
    packed_subtitle_path = str(packed_subtitle.resolve())
    packed_video_path = str(packed_video.resolve())
    old_subtitle.rename(packed_subtitle)
    old_video.rename(packed_video)
    window.translation_controller._batch_pack_moved_paths = {
        old_subtitle_path: packed_subtitle_path,
        old_video_path: packed_video_path,
    }
    window.translation_controller._apply_deferred_pack_path_moves()
    window.translation_controller._translation_session_manager.flush()
    qtbot.waitUntil(lambda: (
        window.workspace_page.translation_document_list.current_document_id == document_id
        and any(view.document_id == document_id and view.path == packed_subtitle_path
            for view in window.translation_controller._translation_session_manager.list_document_views())
    ))
    assert window.translation_controller._document_manager.canonical_path(old_subtitle_path) is None
    assert window.workspace_page.translation_document_list.current_document_id == document_id
    assert window.translation_controller._document.path == packed_subtitle_path
    assert window.translation_controller._document_manager.document_id_for_path(packed_subtitle_path) == document_id
    move_flushes = []
    window.bili_upload_page.flush_video_session(move_flushes.append)
    qtbot.waitUntil(lambda: bool(move_flushes))
    assert move_flushes.pop() is True

    def close_and_wait(target):
        target_controller = target.translation_controller._subtitle_video_link_controller
        target.close()
        qtbot.waitUntil(lambda: target._session_flush_complete)
        qtbot.waitUntil(lambda: target.translation_controller._translation_session_manager._closed)
        qtbot.waitUntil(target_controller.shutdown)

    if restart:
        close_and_wait(window)
        restored = MainWindow()
        qtbot.addWidget(restored)
        qtbot.waitUntil(lambda: not restored.translation_controller._workspace_restoring)
        qtbot.waitUntil(lambda: len(dispatchers) == 2)
        assert restored.workspace_page.translation_document_list.current_document_id == document_id
        assert restored.translation_controller._document.path == packed_subtitle_path
        assert restored.translation_controller._document_manager.canonical_path(old_subtitle_path) is None
        window = restored
        controller = window.translation_controller._subtitle_video_link_controller
        dispatcher = dispatchers[1]
    else:
        dispatcher = dispatchers[0]

    previous_token = controller._tokens.get(document_id)
    window.workspace_page.action_relink_video.trigger()
    qtbot.waitUntil(lambda: controller._tokens.get(document_id) is not None)
    assert controller._tokens[document_id] != previous_token
    _finish_video_link(controller, dispatcher, qtbot, document_id)
    window.translation_controller._translation_session_manager.flush()

    current_view = next(view for view in window.translation_controller._translation_session_manager.list_document_views()
        if view.document_id == document_id)
    assert window.workspace_page.translation_document_list.current_document_id == document_id
    assert current_view.path == packed_subtitle_path
    assert current_view.source_video_path == packed_video_path
    assert current_view.submission_record_id == record_id
    assert current_view.video_link_state == "linked"
    assert controller.result_for(document_id).video_path == packed_video_path
    assert window.translation_controller._document_manager.canonical_path(old_subtitle_path) is None
    linked_record = window.bili_upload_page.session.find_by_path(packed_video_path)
    assert linked_record is not None
    assert linked_record.record_id == record_id
    assert linked_record.source.title == ""
    assert linked_record.source.description == ""

    close_and_wait(window)
