"""翻译页业务控制器。

翻译页重构 P5b 从 `MainWindow` 原样迁入：会话恢复与文档激活、导入、预览编辑、
运行生命周期与进度、导出、视频关联、自动翻译交接。页面 `TranslationWorkspacePage`
自持控件并发出意图信号；本控制器接收这些信号、持有翻译状态并驱动页面。
`MainWindow` 只保留页面注册、设置读取、跨页接线与关闭流程。

Worker 回调通过 `_post_translation_event` 投递到本对象（主线程 `QObject`），
由 :meth:`TranslationWorkspaceController.customEvent` 在主线程处理。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import copy
from dataclasses import replace
import os
from pathlib import Path

from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from PyQt5.QtCore import QEvent, QObject, Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication,
    QMessageBox,
)

from qfluentwidgets import (
    InfoBar,
    PushButton,
)
from PyQt5 import sip

from core.terms.prompt_policy import (
    GLOSSARY_MODE_PROMPT_ONLY,
    PolicyConfig,
    enabled_pre_replace_rules,
)
from subforge_app.line_splitter import EMPTY_PLACEHOLDER
from core.subtitles import PostProcessSettings, SubtitleDocument, TranslationInput
from gui.document_manager import DocumentManager
from gui.translation_session_manager import TranslationSessionManager
from gui.translation_workspace_model import TranslationRequest, resolve_request_targets, build_page_state, build_video_link_view, coerce_document_view, ACTION_RESUME_MISSING, ACTION_RETRANSLATE_FULL, ACTION_RETRANSLATE_ROWS
from gui.fluent_dialogs import FileDialog, ask
from subforge_app.srt_parser import (
    generate_original_srt,
    generate_translated_srt,
    write_srt,
)
from subforge_app.translator import (
    unpack_batch_payload,
)

from gui.progress_reducer import ProgressReducer
from subforge_app.progress_events import PHASE_RUNNING, PHASE_RETRYING, TERMINAL_PHASES as PROGRESS_TERMINAL_PHASES
from gui.translation_tasks import (
    CANCELLED_OUTCOMES,
    TaskOutcome,
    TaskPhase,
    TranslationTask,
    TranslationTaskRegistry,
)
from gui.worker import (
    STATUS_ERROR,
    STATUS_INCOMPLETE,
    STATUS_STOPPED,
    STATUS_SUCCESS,
    BatchExportWorker,
    BatchTranslateWorker,
    RetranslateWorker,
    SelectedTranslateWorker,
    TranslateWorker,
    fallback_translation_stem,
    normalize_path,
)
from subforge_app import performance_trace
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.filename_translator import translation_stem_from_title
from subforge_app.user_settings import (
    RESUME_CONFIG_CHANGE_ASK,
    RESUME_CONFIG_CHANGE_CHOICES,
    RESUME_CONFIG_CHANGE_CONTINUE,
    RESUME_CONFIG_CHANGE_RETRANSLATE,
)


_EXPORT_FILE_DONE_TYPE = QEvent.Type(QEvent.registerEventType())
_EXPORT_FILE_ERROR_TYPE = QEvent.Type(QEvent.registerEventType())
_EXPORT_WORKER_FINISHED_TYPE = QEvent.Type(QEvent.registerEventType())
_BATCH_TRANSLATE_DONE_TYPE = QEvent.Type(QEvent.registerEventType())
_BATCH_TRANSLATE_ERROR_TYPE = QEvent.Type(QEvent.registerEventType())
_BATCH_WORKER_FINISHED_TYPE = QEvent.Type(QEvent.registerEventType())


class _ExportFileDoneEvent(QEvent):

    def __init__(self, path: str, output: str, moved_paths: dict, automatic: bool, document_id=None):
        super().__init__(_EXPORT_FILE_DONE_TYPE)
        self.path = path
        self.document_id = document_id
        self.output = output
        self.moved_paths = moved_paths
        self.automatic = automatic


class _ExportFileErrorEvent(QEvent):

    def __init__(self, path: str, error: str, automatic: bool, document_id=None):
        super().__init__(_EXPORT_FILE_ERROR_TYPE)
        self.path = path
        self.error = error
        self.document_id = document_id
        self.automatic = automatic


class _ExportWorkerFinishedEvent(QEvent):

    def __init__(self, worker, automatic: bool):
        super().__init__(_EXPORT_WORKER_FINISHED_TYPE)
        self.worker = worker
        self.automatic = automatic


class _BatchTranslateDoneEvent(QEvent):

    def __init__(self, worker, results, stopped: bool):
        super().__init__(_BATCH_TRANSLATE_DONE_TYPE)
        self.worker = worker
        self.results = results
        self.stopped = stopped


class _BatchTranslateErrorEvent(QEvent):

    def __init__(self, worker, error: str):
        super().__init__(_BATCH_TRANSLATE_ERROR_TYPE)
        self.worker = worker
        self.error = error


class _BatchWorkerFinishedEvent(QEvent):

    def __init__(self, worker):
        super().__init__(_BATCH_WORKER_FINISHED_TYPE)
        self.worker = worker


class TranslationWorkspaceController(QObject):
    """翻译页的会话、运行、导出与视频关联业务。

    `window` 提供设置页控件、日志与跨页对象；`page` 是自持控件的翻译页。
    """

    def __init__(self, window, page) -> None:
        super().__init__(window)
        self._window = window
        self._page = page
        # 翻译进行中时规则变化会被记在这里，任务结束后统一刷新当前文档。
        self._pending_term_refresh = False
        # 本次运行冻结的全部语义配置。非 None 就意味着"本 run 在进行"，此后
        # 所有结果落库、后处理、导出都读它，不再回头读控件。
        self._run_snapshot: Optional[TranslationRunSnapshot] = None
        # 运行途中改过排版设置：新值只在本次任务结束后统一重排一次生效。
        self._post_process_changed_during_run = False
        self._worker: Optional[TranslateWorker] = None
        self._batch_worker: Optional[BatchTranslateWorker] = None
        # A second "translate all" click stops the current owner, then re-enters
        # the normal batch entry only after that worker has physically exited.
        self._batch_restart_request: Optional[Dict[str, bool]] = None
        self._retranslate_worker: Optional[RetranslateWorker] = None
        self._retranslate_document: Optional[SubtitleDocument] = None
        self._batch_start_pending = False
        self._manual_export_pending = False
        self._translation_request_token = 0
        self._document: Optional[SubtitleDocument] = None
        self._document_manager = DocumentManager()
        self._stopped = False
        self._batch_auto_exported_count = 0
        self._batch_auto_exported_paths: Set[str] = set()
        self._batch_auto_export_completed_paths: Set[str] = set()
        self._batch_auto_export_inflight_paths: Set[str] = set()
        self._batch_auto_export_succeeded_paths: Set[str] = set()
        self._batch_auto_export_failed_paths: Dict[str, str] = {}
        self._batch_auto_export_stems: Dict[str, str] = {}
        # Streaming inputs receive their export stem from the current in-memory
        # submission title immediately before the export task is built.
        self._pending_auto_export_stem_paths: Set[str] = set()
        self._deferred_auto_export_paths: Set[str] = set()
        self._batch_pack_moved_paths: Dict[str, str] = {}
        self._batch_export_workers: Set[BatchExportWorker] = set()
        self._batch_auto_export_workers: Set[BatchExportWorker] = set()
        self._batch_translation_finished = False
        self._batch_cancelled = False
        self._batch_result_counts: Dict[str, int] = {}
        self._batch_auto_export_completion_pending = False
        self._manual_export_worker: Optional[BatchExportWorker] = None
        self._batch_completed_paths: Set[str] = set()
        self._task_file_results_applied: Set[tuple[str, str]] = set()
        # 正在翻译中的文件（并发时可能多个）：列表用它区分「翻译中」与「已翻译」。
        self._batch_active_paths: Set[str] = set()
        self._duplicate_reuse_counts: Dict[str, int] = {}
        self._whisper_batch_translate_pending = False
        #: 在线字幕已导入但当时有翻译在跑，等这一轮结束后再开批。与上面的 whisper
        #: 标志分开：两条路各有各的自动化开关，共用一个标志会让关掉其中一个的用户
        #: 连另一个的延后批次也一起丢掉。
        self._subtitle_batch_translate_pending = False
        # Whisper's streaming worker is deliberately tracked separately from a
        # regular, user-started batch worker.  A transcribe result must never be
        # injected into the latter.
        self._whisper_stream_worker: Optional[BatchTranslateWorker] = None
        self._whisper_stream_start_pending = False
        self._whisper_stream_worker_started = False
        self._whisper_stream_close_pending = False
        self._whisper_producer_closed = False
        self._whisper_preserve_auto_export_tracking = False
        self._whisper_handled_srt_paths: Set[str] = set()
        self._whisper_dedup_session_active = False
        self._progress_cache: Dict[str, Any] = {}
        # 顶部进度的唯一状态源：单文件、继续翻译和批量共用同一个 reducer，
        # 谁也不许直接往进度条里写自己算出来的比例。
        self._progress = ProgressReducer()
        # The sole admission and ownership authority for mutating translations.
        self._translation_tasks = TranslationTaskRegistry()
        # 当前单文件 run 的归属与目标条数；续译只针对未译子集，终态必须沿用
        # 开跑时的那个分母，否则进度会在结束的一瞬间换算到另一套基数上。
        self._single_run_path: str = ""
        self._single_run_target: Optional[int] = None

    def _wire_translation_page(self) -> None:
        """把翻译页的意图信号接到翻译业务；页面不再读写主窗口属性。"""
        page = self._page
        page.importFilesRequested.connect(self._on_batch_import_files)
        page.importFolderRequested.connect(self._on_batch_import)
        page.filesDropped.connect(self._on_workspace_drop)
        page.documentActivated.connect(self._activate_translation_document)
        page.startRequested.connect(self._on_start)
        page.pauseRequested.connect(self._on_stop)
        page.exportRequested.connect(self._on_translation_export_requested)
        page.retranslateCurrentRequested.connect(self._on_retranslate_current_full)
        page.retranslateAllRequested.connect(self._on_retranslate_all_full)
        page.retranslateSelectedRequested.connect(self._on_retranslate_selected)
        page.prioritizeRequested.connect(self._on_prioritize_current_file)
        page.rowsRetranslateRequested.connect(self._on_preview_retranslate_rows)
        page.rowsDeleteRequested.connect(self._on_preview_delete_rows)
        page.rowsMergeRequested.connect(self._on_preview_merge_rows)
        page.translationEdited.connect(self._on_preview_translation_edited)
        page.rowSelectionChanged.connect(self._on_preview_selection_changed)
        page.scopeChanged.connect(lambda *_: self._render_translation_capabilities())
        page.tasksContinueRequested.connect(self._continue_translation_documents)
        page.tasksPauseRequested.connect(self._pause_translation_documents)
        page.tasksForgetRequested.connect(self._forget_translation_documents)
        page.tasksRestoreRequested.connect(self._restore_translation_documents)
        page.tasksExportRequested.connect(self._export_translation_documents)
        page.cleanupCompletedRequested.connect(self._on_cleanup_completed_translation_tasks)
        page.retainedCatalogRequested.connect(self._on_manage_translation_tasks)
        page.videoCandidateChosen.connect(self._on_translation_video_candidate_chosen)
        page.videoRelinkRequested.connect(self._on_retry_translation_video_link)
        page.previewAppearanceChanged.connect(self._window._on_preview_appearance_flyout_changed)

    def _translation_active_document_id(self):
        return self._page.current_document_id()

    def _on_translation_export_requested(self, scope: str) -> None:
        handlers = {
            self._page.EXPORT_ORIGINAL: self._on_export_original,
            self._page.EXPORT_TRANSLATED: self._on_export_translated,
            self._page.EXPORT_ALL: self._on_batch_export,
        }
        handler = handlers.get(scope)
        if handler is not None:
            handler()

    def _restore_translation_workspace(self):
        self._workspace_restoring = True
        self._workspace_activation_token = 0
        self._workspace_pending_document_id = None
        self._translation_session_manager = TranslationSessionManager(self._document_manager, enabled=self._window.chk_translation_resume_enabled.isChecked(), parent=self._window)
        manager = self._translation_session_manager
        manager.catalog_changed.connect(self._update_batch_list)
        manager.save_failed.connect(lambda _id, error: InfoBar.error(title="字幕保存失败", content=error, parent=self._window, duration=-1))
        self._window.chk_translation_resume_enabled.toggled.connect(manager.set_enabled)
        def catalog_ready(result):
            if sip.isdeleted(self) or manager is not self._translation_session_manager:
                return
            if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
                self._workspace_restoring = False
                self._resume_workspace_restore = lambda: catalog_ready(result)
                return
            if isinstance(result, Exception):
                self._window._log(f"字幕恢复失败：{result}")
            self._update_batch_list()
            active_id = getattr(result, "active_document_id", None)
            def complete(_value=None):
                if sip.isdeleted(self) or manager is not self._translation_session_manager:
                    return
                if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
                    self._resume_workspace_restore = lambda: complete(_value)
                    return
                self._workspace_restoring = False
                QTimer.singleShot(0, self._window._maybe_finish_startup_preparation)
                for document, origin in getattr(self, "_pending_session_imports", []):
                    if self._document_manager.get(document.path) is document:
                        manager.ensure_document(document, origin=origin)
                self._pending_session_imports = []
                self._update_batch_list()
                from gui.subtitle_video_link_controller import SubtitleVideoLinkController
                self._subtitle_video_link_controller = SubtitleVideoLinkController(parent=self._window, document_manager=self._document_manager, session_manager=manager, upload_page=self._window.bili_upload_page)
                self._subtitle_video_link_controller.changed.connect(self._on_translation_video_link_changed)
                for metadata in self._window._pending_video_metadata:
                    self._window.bili_upload_page.record_metadata(metadata, discover_media=False, request_missing_titles=False, activate=False)
                self._window._pending_video_metadata.clear()
                for subtitle_path, media_path, source_url in self._window._pending_video_subtitle_links:
                    self._window.bili_upload_page.session.register_source_subtitle(subtitle_path, media_path=media_path, source_url=source_url)
                self._window._pending_video_subtitle_links.clear()
                self._ensure_translation_video_links(tuple(v.document_id for v in manager.list_document_views()))
                self._render_translation_capabilities()
                self._replay_restoring_automatic_imports()
            if self._document is not None:
                complete()
                return
            views = tuple(view for view in manager.list_document_views()
                          if view.visible and getattr(view, "valid", True) and view.total_count > 0)
            pending_ids = set(resolve_request_targets("all", active_id, views, action=ACTION_RESUME_MISSING))
            candidates = list(dict.fromkeys([
                *(view.document_id for view in views if view.document_id == active_id),
                *(view.document_id for view in views if view.document_id in pending_ids),
                *(view.document_id for view in views),
            ]))

            def try_candidate(index=0):
                if sip.isdeleted(self) or manager is not self._translation_session_manager:
                    return
                if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
                    self._resume_workspace_restore = lambda: try_candidate(index)
                    return
                if self._document is not None or index >= len(candidates):
                    complete()
                    return
                token = self._workspace_activation_token + 1

                def activated(value):
                    if sip.isdeleted(self) or manager is not self._translation_session_manager:
                        return
                    if token != self._workspace_activation_token:
                        complete()
                        return
                    if isinstance(value, BaseException):
                        try_candidate(index + 1)
                    else:
                        complete()

                self._activate_translation_document(candidates[index], callback=activated)

            try_candidate()
        def video_ready(*_):
            if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
                self._workspace_restoring = False
                self._resume_workspace_restore = video_ready
                return
            if manager.enabled:
                manager.restore_catalog_async(catalog_ready)
            else:
                catalog_ready(None)
        restore = getattr(self._window.bili_upload_page, "restore_video_session", None)
        if callable(restore):
            restore(callback=video_ready)
        else:
            video_ready()

    def _activate_translation_document(self, document_id, *, callback=None):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is None or not document_id:
            return
        self._workspace_activation_token += 1
        token = self._workspace_activation_token
        self._workspace_pending_document_id = None

        def ready(value):
            if sip.isdeleted(self) or manager is not self._translation_session_manager:
                return
            if token != self._workspace_activation_token:
                if callback:
                    callback(value)
                return
            if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
                if callback and getattr(self, "_workspace_restoring", False):
                    self._resume_workspace_restore = lambda: ready(value)
                elif getattr(self, "_workspace_pending_document_id", None) == document_id:
                    self._resume_workspace_restore = lambda: ready(value)
                return
            error = value if isinstance(value, BaseException) else None
            if error is None:
                views = {v.document_id: v for v in manager.list_document_views()}
                view = views.get(document_id)
                if (view is None
                        or normalize_path(view.path) != normalize_path(getattr(value, "path", ""))):
                    error = KeyError(document_id)
            if error is not None:
                self._workspace_pending_document_id = None
                self._window._log(f"恢复字幕失败：{error}")
                self._update_batch_list()
                self._render_current_video_link()
                if callback:
                    callback(error)
                return
            self._workspace_pending_document_id = None
            self._switch_to_batch_file(value.path)
            self._update_batch_list()
            self._render_current_video_link()
            self._ensure_translation_video_links((document_id,))
            if callback:
                callback(value)

        try:
            cached = manager.document_for_id(document_id)
        except (KeyError, FileNotFoundError):
            self._workspace_pending_document_id = document_id
            self._render_translation_capabilities()
            try:
                manager.document_for_id_async(document_id, ready)
            except Exception as error:
                ready(error)
        else:
            ready(cached)

    def _on_manage_translation_tasks(self):
        manager = getattr(self, "_translation_session_manager", None)
        if (manager is None or sip.isdeleted(self)
                or self._translation_tasks.closing or self._window._close_requested
                or getattr(self, "_workspace_restoring", False)
                or getattr(self, "_retained_catalog_loading", False)):
            return
        self._retained_catalog_loading = True
        close_token = self._window._session_flush_token
        def available(result):
            if sip.isdeleted(self):
                return
            self._retained_catalog_loading = False
            if (manager is not self._translation_session_manager
                    or self._translation_tasks.closing or self._window._close_requested
                    or close_token != self._window._session_flush_token):
                return
            if isinstance(result, BaseException):
                self._window._log(f"保留断点读取失败：{result}")
            self._refresh_translation_task_panel(manager)
        try:
            manager.load_retained_catalog_async(available)
        except Exception as error:
            self._retained_catalog_loading = False
            self._window._log(f"保留断点读取失败：{error}")

    def _on_cleanup_completed_translation_tasks(self):
        manager = getattr(self, "_translation_session_manager", None)
        if (manager is None or self._window._close_requested or self._translation_tasks.closing
                or getattr(self, "_workspace_restoring", False)):
            return
        views = (coerce_document_view(view) for view in self._workspace_document_views())
        ids = tuple(view.document_id for view in views
                    if view.visible and view.normalized_status == "completed")
        if ids:
            self._forget_translation_documents(ids, False)

    def _refresh_translation_task_panel(self, manager):
        self._render_translation_capabilities()

    def _continue_translation_documents(self, ids):
        self._submit_translation_request(TranslationRequest(ids))

    def _restore_translation_documents(self, ids):
        self._translation_session_manager.restore_hidden_documents(ids)

    def _export_translation_documents(self, ids):
        manager = self._translation_session_manager
        if (sip.isdeleted(self) or self._window._close_requested or self._translation_tasks.closing
                or getattr(self, "_manual_export_pending", False)
                or getattr(self, "_manual_export_worker", None) is not None):
            return
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return
        request = object()
        close_token = self._window._session_flush_token
        self._manual_export_request = request
        self._manual_export_pending = True
        initial_views = {v.document_id: v for v in manager.list_document_views(include_hidden=True)
                         if v.document_id in ids}
        frozen = []

        def finish():
            if getattr(self, "_manual_export_request", None) is request:
                self._manual_export_request = None
                self._manual_export_pending = False

        def live():
            valid = (not sip.isdeleted(self)
                     and manager is self._translation_session_manager
                     and getattr(self, "_manual_export_request", None) is request
                     and close_token == self._window._session_flush_token
                     and not self._window._close_requested and not self._translation_tasks.closing)
            if not valid:
                finish()
            return valid

        def exists(document_id, document):
            initial = initial_views.get(document_id)
            return initial is not None and any(v.document_id == document_id
                       and v.visible == initial.visible
                       and normalize_path(v.path) == normalize_path(initial.path)
                       and normalize_path(v.path) == normalize_path(document.path)
                       for v in manager.list_document_views(include_hidden=True))

        def load(index=0):
            if not live():
                return
            if index == len(ids):
                eligible = [(i, doc) for i, doc in frozen if exists(i, doc)]
                paths = [doc.path for _, doc in eligible]
                stems = self._translated_export_stems(paths)
                tasks = [dict(path=doc.path, document_id=i,
                              subtitles=copy.deepcopy(doc.subtitles), translations=dict(doc.translations),
                              output_dir="", stem=stems.get(doc.path, Path(doc.path).stem),
                              source_stem=Path(doc.path).stem, package_export=self._run_package_export(),
                              protected_paths=list(paths)) for i, doc in eligible]
                if not tasks or not live():
                    finish()
                    return
                try:
                    directory = FileDialog.getExistingDirectory(self._window, "选择译文输出文件夹", self._window.batch_output_edit.text())
                    if not live() or not directory:
                        finish()
                        return
                    confirmed = self._confirm_diagnostics_export([doc for _, doc in eligible])
                    if not live() or not confirmed:
                        finish()
                        return
                    tasks = [task for task, (i, doc) in zip(tasks, eligible) if exists(i, doc)]
                    for task in tasks:
                        task["output_dir"] = directory
                    if tasks and live():
                        self._start_batch_export(tasks, automatic=False)
                finally:
                    finish()
                return
            def ready(value):
                if not live():
                    return
                if isinstance(value, BaseException):
                    self._window._log(f"无法导出恢复字幕：{value}")
                    load(index + 1)
                    return
                if exists(ids[index], value) and value.subtitles and value.translated_count():
                    frozen.append((ids[index], copy.deepcopy(value)))
                load(index + 1)
            try:
                manager.document_for_id_async(ids[index], ready)
            except Exception as error:
                if live():
                    self._window._log(f"无法导出恢复字幕：{error}")
                    load(index + 1)
        load()

    def _pause_translation_documents(self, ids):
        worker = self._batch_worker
        if worker is None:
            return
        views = {v.document_id: v for v in self._translation_session_manager.list_document_views()}
        worker.request_pause_paths(tuple(views[i].path for i in ids if i in views))

    def _forget_translation_documents(self, ids, delete_checkpoint=False):
        manager = self._translation_session_manager
        views = {v.document_id: v for v in manager.list_document_views(include_hidden=True)}
        forgotten = set(ids)
        ordered = tuple(v.document_id for v in manager.list_document_views())
        current = manager.document_id_for_path(self._document.path) if self._document else None
        self._deferred_ui_forget = getattr(self, "_deferred_ui_forget", {})
        self._deferred_ui_forget.update({i: views[i].path for i in ids if i in views})
        if current in forgotten:
            position = ordered.index(current) if current in ordered else 0
            candidates = (*ordered[position + 1:], *reversed(ordered[:position]))
            self._workspace_pending_document_id = None
            self._workspace_activation_token += 1
            self._forget_selection_intent = (manager, current,
                tuple(i for i in candidates if i not in forgotten),
                self._workspace_activation_token, self._window._session_flush_token)
        self._deferred_translation_requests = [replace(request, document_ids=tuple(i for i in request.document_ids if i not in forgotten))
            for request in getattr(self, "_deferred_translation_requests", [])
            if any(i not in forgotten for i in request.document_ids)]
        self._pause_translation_documents(ids)
        deferred = set(manager.forget_documents(ids, delete_checkpoint=delete_checkpoint))
        self._deferred_ui_forget = getattr(self, "_deferred_ui_forget", {})
        for document_id in deferred:
            if document_id in views:
                self._deferred_ui_forget[document_id] = views[document_id].path
        controller = getattr(self, "_subtitle_video_link_controller", None)
        for document_id in ids:
            if controller:
                controller.cancel_document(document_id)
        self._update_batch_list()

    def _on_prioritize_current_file(self):
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        path = self._document_manager.active_path
        worker = self._batch_worker
        if path and worker is not None:
            worker.prioritize_input(worker.task_inputs[normalize_path(path)])
            self._render_translation_capabilities()

    def _ensure_translation_video_links(self, ids):
        controller = getattr(self, "_subtitle_video_link_controller", None)
        manager = getattr(self, "_translation_session_manager", None)
        if controller is None or manager is None or getattr(self, "_workspace_restoring", False):
            return
        views = {v.document_id: v for v in manager.list_document_views()}
        controller.ensure_for_documents([dict(document_id=i, path=views[i].path, revision=self._document_manager.revision(views[i].path), origin=views[i].origin, source_video_path=views[i].source_video_path) for i in ids if i in views])

    def _on_translation_video_link_changed(self, document_id, result):
        if document_id == self._translation_active_document_id():
            self._render_current_video_link(result)

    def _translation_video_view(self, document_id, view=None, result=None):
        if result is None:
            controller = getattr(self, "_subtitle_video_link_controller", None)
            result = controller.result_for(document_id) if controller else None
        state = getattr(result, "state", getattr(view, "video_link_state", ""))
        path = getattr(result, "video_path", getattr(view, "source_video_path", ""))
        candidates = tuple(
            (str(getattr(candidate, "path", candidate)), str(getattr(candidate, "relative_path", "") or ""))
            for candidate in getattr(result, "candidates", ())
        )
        return build_video_link_view(
            state, video_path=path, candidates=candidates, detail=getattr(result, "detail", ""),
        )

    def _render_current_video_link(self, result=None):
        current_id = self._translation_active_document_id()
        view = next((v for v in self._translation_session_manager.list_document_views() if v.document_id == current_id), None)
        if view is None:
            return
        self._translation_video_cache = (current_id, self._translation_video_view(current_id, view, result))
        self._render_translation_capabilities()

    def _on_translation_video_candidate_chosen(self, path):
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        document_id = self._translation_active_document_id()
        controller = getattr(self, "_subtitle_video_link_controller", None)
        if controller and document_id and path:
            controller.choose_candidate(document_id, path)

    def _on_retry_translation_video_link(self):
        if (getattr(self, "_workspace_pending_document_id", None) is not None
            or getattr(self, "_workspace_restoring", False)
            or self._translation_tasks.closing
            or getattr(self._window, "_close_requested", False)):
            return
        controller = getattr(self, "_subtitle_video_link_controller", None)
        document_id = self._translation_active_document_id()
        if controller and document_id:
            self._ensure_translation_video_links((document_id,))
            controller.retry_document(document_id)

    def _persist_working_document(self, document=None):
        manager = getattr(self, "_translation_session_manager", None)
        document = document or self._document
        if manager is not None and document is not None:
            document_id = manager.document_id_for_path(document.path)
            if document_id:
                manager.update_document(document_id, document, reason="working_edit")

    def _on_browse(self):
        paths, _ = FileDialog.getOpenFileNames(self._window, "打开字幕", "", "SRT 文件 (*.srt)")
        if paths:
            self._import_subtitle_paths(paths, origin="manual", activate=True)

    def _import_batch_file_paths(self, paths: list) -> List[str]:
        return self._import_subtitle_paths(paths, origin="manual")

    def _import_subtitle_paths(self, paths, *, origin="manual", activate=False):
        added = self._document_manager.import_paths(list(paths))
        requested_paths = [str(path) for path in paths if Path(path).is_file()]
        existing = [self._document_manager.get(path) for path in requested_paths]
        accepted_paths = list(dict.fromkeys([*added, *(doc.path for doc in existing if doc is not None and doc.subtitles)]))
        manager = getattr(self, "_translation_session_manager", None)
        ids = []
        for path in accepted_paths:
            document = self._document_manager.get(path)
            if document is not None and document.subtitles and manager is not None:
                if getattr(self, "_workspace_restoring", False):
                    pending = getattr(self, "_pending_session_imports", [])
                    pending.append((document, origin))
                    self._pending_session_imports = pending
                else:
                    ids.append(manager.ensure_document(document, origin=origin))
        self._update_batch_list()
        if activate or not self._document_manager.active_path:
            if accepted_paths:
                self._switch_to_batch_file(accepted_paths[0])
        self._ensure_translation_video_links(ids)
        return added

    def _on_workspace_drop(self, paths):
        self._on_batch_drop(list(paths))

    def _add_batch_file_paths(self, paths: list) -> int:
        return len(self._import_batch_file_paths(paths))

    def _queue_imported_paths_in_active_batch(self, paths: List[str]) -> int:
        worker = self._batch_worker
        manager = getattr(self, "_translation_session_manager", None)
        task = self._translation_tasks.task_for_worker(worker) if worker else None
        if not paths or manager is None or task is None or task.phase is not TaskPhase.RUNNING or self._translation_tasks.closing or not self._worker_is_running(worker):
            return 0
        if getattr(task, "live_input_policy", "all_pending") not in {"all_pending", "producer"}:
            return 0
        preparing_ids = getattr(self, "_live_preparing_document_ids", set())
        paths = [path for path in paths if normalize_path(path) not in task.document_keys
                 and manager.document_id_for_path(path) not in preparing_ids]
        ids = tuple(manager.document_id_for_path(path) for path in paths)
        ids = tuple(i for i in ids if i)
        if not ids:
            return 0
        self._live_preparing_document_ids = preparing_ids | set(ids)
        path_by_id = {manager.document_id_for_path(path): path for path in paths}
        try:
            inputs = {i: self._task_input_for(path_by_id[i], policy_config=PolicyConfig.from_translate_config(worker.snapshot.translate_config), glossary=worker.snapshot.glossary) for i in ids}
        except Exception as error:
            self._live_preparing_document_ids.difference_update(ids)
            self._window._log(f"新增字幕输入准备失败：{error}")
            return 0
        admission = {"accepted": None}
        def prepared(result):
            self._live_preparing_document_ids.difference_update(ids)
            if isinstance(result, Exception):
                admission["accepted"] = 0
                self._window._log(f"新增字幕准备失败：{result}")
                return
            if self._translation_tasks.active_task() is not task or task.phase is not TaskPhase.RUNNING or self._translation_tasks.closing:
                manager.cancel_prepared_operations_async(result)
                return
            revisions = {normalize_path(path_by_id[b.document_id]): self._document_manager.revision(path_by_id[b.document_id]) for b in result}
            if not self._translation_tasks.add_documents(task, revisions):
                manager.cancel_prepared_operations_async(result)
                return
            bindings = {path_by_id[b.document_id]: b for b in result}
            prepared_inputs = {
                path_by_id[b.document_id]: manager.prepared_input_for(b.document_id)
                for b in result
            }
            for path, binding in bindings.items():
                worker.progress_cache[normalize_path(path)] = manager.progress_for(binding)
            manager.mark_operations_running(result)
            task.operation_bindings = (*getattr(task, "operation_bindings", ()), *result)
            baselines = self._translated_subtitle_counts(
                list(bindings), prepared_inputs, outside_targets=True
            )
            initial_counts = self._translated_subtitle_counts(list(bindings), prepared_inputs)
            # 先登记分母和互不重叠的基线，再允许 worker 发出首条事件。
            for path, task_input in prepared_inputs.items():
                self._progress.register_task(
                    path, len(task_input.subtitles), baselines[path],
                    initial_succeeded_count=initial_counts[path],
                )
            try:
                accepted = worker.add_inputs(list(prepared_inputs.values()), operation_bindings=bindings, checkpoint_sinks={path: manager.sink_for(binding) for path, binding in bindings.items()})
            except Exception as error:
                for path in bindings:
                    self._progress.unregister_task(path)
                self._translation_tasks.remove_documents(task, list(revisions))
                manager.cancel_prepared_operations_async(result)
                manager.operations_cleaned(result)
                admission["accepted"] = 0
                self._window._log(f"新增字幕入队失败：{error}")
                return
            admission["accepted"] = accepted
            if accepted:
                manager.operations_started(result)
                for path in bindings:
                    self._request_auto_export_stem(path)
                self._window._log(f"已将 {accepted} 个字幕加入当前翻译")
                self._render_batch_progress(self._document_manager.active_path)
            else:
                for path in bindings:
                    self._progress.unregister_task(path)
                self._translation_tasks.remove_documents(task, list(revisions))
                manager.cancel_prepared_operations_async(result)
                manager.operations_cleaned(result)
                origins = {v.origin for v in manager.list_document_views() if v.document_id in ids}
                if origins.intersection({"whisper", "online_subtitle"}):
                    self._queue_automatic_document_request(ids, producer=bool(getattr(worker, "_allow_dynamic_inputs", False)), origin="whisper" if "whisper" in origins else "online_subtitle")
        try:
            manager.prepare_operations_async(ids, inputs, worker.snapshot, action="continue", callback=prepared)
        except Exception as error:
            self._live_preparing_document_ids.difference_update(ids)
            self._window._log(f"新增字幕准备失败：{error}")
            return 0
        return admission["accepted"] if admission["accepted"] is not None else len(ids)

    def _on_batch_import(self):
        directory = FileDialog.getExistingDirectory(
            self._window, "选择包含 SRT 文件的文件夹"
        )
        if not directory:
            return

        added = self._import_batch_file_paths([directory])
        if not added:
            InfoBar.info(
                title="提示", content="所选文件夹中未找到新的 .srt 文件。",
                parent=self._window, duration=3000,
            )
            return

        self._queue_imported_paths_in_active_batch(added)
        self._window._log(f"已导入 {len(added)} 个 SRT 文件 (来自 {directory})")

    def _on_batch_import_files(self):
        paths, _ = FileDialog.getOpenFileNames(
            self._window, "选择 SRT 文件", "", "SRT 文件 (*.srt);;所有文件 (*)"
        )
        if not paths:
            return

        added = self._import_batch_file_paths(paths)
        if added:
            self._queue_imported_paths_in_active_batch(added)
            self._window._log(f"已导入 {len(added)} 个 SRT 文件")

    def _on_batch_drop(self, paths: list):
        added = self._import_batch_file_paths(paths)
        if added:
            self._queue_imported_paths_in_active_batch(added)
            self._window._log(f"拖放添加 {len(added)} 个 SRT 文件")

    def _on_batch_selection_changed(self):
        self._render_translation_capabilities()

    def _on_batch_remove_selected(self):
        document_id = self._translation_active_document_id()
        if document_id:
            self._forget_translation_documents((document_id,), False)

    def _on_batch_clear(self):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is not None:
            self._forget_translation_documents(tuple(v.document_id for v in manager.list_document_views()), False)

    def _path_is_translating(self, path: str) -> bool:
        key = self._document_manager.canonical_path(path) or path
        if key in self._batch_active_paths:
            return True
        task = self._translation_tasks.active_task()
        if task is None or task.terminal:
            return False
        if key not in task.document_keys:
            return False
        if task.kind == "batch":
            # Owning a queued file does not mean its translator has started.
            # Current-subtitle runs use the same per-file active set, populated
            # by file_start or accepted running progress and cleared on done.
            return False
        return task.kind in {"single", "continue"}

    def _batch_item_text(self, path: str) -> str:
        """批处理列表单行文案：区分待翻译 / 翻译中(实时进度) / 已翻译。"""
        stem = Path(path).stem
        doc = self._document_manager.get(path)
        translating = self._path_is_translating(path)
        count = doc.translated_count() if doc else 0

        if translating:
            total = len(doc.subtitles) if doc else 0
            progress = f"({count}/{total} 条)" if total else f"({count} 条)"
            return f"翻译中  {stem}  {progress}"
        if doc and count > 0:
            empty_count = len(doc.empty_translation_ids)
            total = len(doc.subtitles)
            pending = bool(doc.untranslated_ids() or path in self._progress_cache)
            status = f"({count}/{total} 条)" if pending and total else f"({count} 条)"
            if empty_count:
                status += f" | 空文本 {empty_count}"
            return f"{'待翻译' if pending else '已翻译'}  {stem}  {status}"
        return f"待翻译  {stem}"

    def _refresh_batch_list_texts(self) -> None:
        self._update_batch_list()

    def _update_batch_status_label(self) -> None:
        self._render_translation_capabilities()

    def _workspace_document_views(self):
        views = []
        for view in self._translation_session_manager.list_document_views():
            document = self._document_manager.get(view.path)
            if document is not None:
                translated = document.translated_count()
                total = len(document.subtitles)
                untranslated = len(document.untranslated_ids())
                status = view.status
                pending = bool(view.operation_pending or view.pending_operation_summary)
                manager_error = self._document_manager.get_error(view.path)
                protected_statuses = {"save_failed", "source_missing", "source_changed"}
                if self._path_is_translating(view.path):
                    status = "running"
                elif manager_error and status not in protected_statuses:
                    status = "paused" if manager_error == "翻译已停止" else "failed"
                elif status in {"idle", "waiting", "completed"}:
                    if status == "completed" and (untranslated > 0 or pending):
                        status = "incomplete"
                    elif status == "completed" and view.last_error:
                        status = "failed"
                    elif total and translated == total and not pending and not view.last_error:
                        status = "completed"
                view = replace(
                    view,
                    translated_count=translated,
                    total_count=total,
                    untranslated_count=untranslated,
                    status=status,
                )
            views.append(view)
        return tuple(views)

    def _update_batch_list(self):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is None or not hasattr(self._window, "workspace_page"):
            return
        views = self._workspace_document_views()
        visible_ids = {v.document_id for v in views}
        pending_id = getattr(self, "_workspace_pending_document_id", None)
        if pending_id is not None and pending_id not in visible_ids:
            self._workspace_pending_document_id = None
            self._workspace_activation_token += 1
            pending_id = None
        deferred = getattr(self, "_deferred_ui_forget", {})
        removed_ids = {document_id for document_id in deferred if document_id not in visible_ids}
        removed_paths = {deferred[i] for i in removed_ids
                         if self._document_manager.document_id_for_path(deferred[i]) in (None, i)}
        self._deferred_ui_forget = {i: path for i, path in deferred.items() if i not in removed_ids}
        if removed_paths:
            self._document_manager.remove_paths(removed_paths)
            if self._document is not None and self._document.path in removed_paths:
                self._document = None
                self._clear_preview_ui()
        active_id = manager.document_id_for_path(self._document.path) if self._document else None
        intent = getattr(self, "_forget_selection_intent", None)
        fallback = None
        if intent is not None:
            owner, removed_id, candidates, token, close_token = intent
            if (owner is not manager or token != self._workspace_activation_token
                    or close_token != self._window._session_flush_token or self._window._close_requested
                    or self._translation_tasks.closing):
                self._forget_selection_intent = None
            elif removed_id not in visible_ids:
                self._forget_selection_intent = None
                fallback = next((i for i in candidates if i in visible_ids), None)
        self._render_translation_capabilities()
        if fallback is not None:
            self._activate_translation_document(fallback)

    def _on_batch_current_item_changed(self, item, _previous=None):
        if item is None:
            return
        path = item.data(Qt.UserRole)
        if not path or path == self._document_manager.active_path:
            return
        self._switch_to_batch_file(path)

    def _switch_to_batch_file(self, path: str):
        doc = self._document_manager.set_active(path)
        if doc is None:
            return
        invalidate_activation = getattr(self, "_workspace_pending_document_id", None) is not None
        if getattr(self, "_forget_selection_intent", None) is not None:
            self._forget_selection_intent = None
            invalidate_activation = True
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            self._workspace_pending_document_id = None
        if invalidate_activation:
            self._workspace_activation_token += 1
        self._document = doc
        manager = getattr(self, "_translation_session_manager", None)
        if manager:
            document_id = manager.document_id_for_path(path)
            manager.set_active(document_id)
        path_key = self._document_manager.canonical_path(path) or path
        self._update_duplicate_skip_hint(
            self._duplicate_reuse_counts.get(path_key, 0)
        )
        # 切到这份文档时按当前规则派生一次处理后文本；基线不受影响。
        doc.apply_source_rules(self._window._source_rules())
        self._populate_preview()

        self._on_preview_selection_changed()
        # 蓝条始终是整批比例，文案明细跟随当前文件。
        self._render_batch_progress(path)
        self._render_translation_capabilities()

    def _pending_batch_paths(self) -> List[str]:
        """Files that still need work.

        A file counts as pending while any subtitle lacks a real translation —
        ``translated_count() == 0`` treats a half-finished file as done and
        silently drops the rest of it from the next round.
        """
        pending: List[str] = []
        for path in self._document_manager.paths():
            doc = self._document_manager.get(path)
            if doc is None or not doc.subtitles:
                pending.append(path)
                continue
            if doc.untranslated_ids() or path in self._progress_cache:
                pending.append(path)
        return pending

    def _on_batch_translate_all(
        self,
        accept_dynamic_inputs: bool = False,
        *,
        resume_choice: Optional[str] = None,
        _request=None,
    ):
        # `resume_choice` 只由 `_resume_config_change_gate` 的回调回填：那道门放行后
        # 从这个入口**重新进一遍**，而不是就地把决定夹带下去。重进的好处是所有前置
        # 校验（API 配置、输出目录、待译清单）都按用户真正点下按钮那一刻的状态重跑
        # 一遍——提示条可以挂很久，期间什么都可能变过。
        # 「本批是否沿用上一个 worker 的自动导出记账」必须在这里（同步入口）就
        # 取出并消费，随本次启动一起传下去，避免调用方清掉实例标志后丢失决定。
        # 提前 return（API 未配置 / 用户放弃重译 / 输出目录不存在 / 无法开任务）
        # 时这个意图被丢弃是安全的：没有批次启动就没人调
        # `_prepare_batch_auto_export_tracking`，记账原样留着，正是「保留」想要
        # 的结果；start_batch 自己的取消分支同理。
        active_task = self._translation_tasks.active_task()
        if active_task is not None:
            if _request is not None:
                self._submit_translation_request(_request)
            return
        preserve_auto_export_tracking = self._whisper_preserve_auto_export_tracking
        self._whisper_preserve_auto_export_tracking = False
        if not self._document_manager:
            return

        if not self._window.api_config.is_ready():
            InfoBar.error(title="错误", content="请先配置 API 设置。", parent=self._window, duration=3000)
            return

        manager = self._translation_session_manager
        if _request is None:
            ids = resolve_request_targets("all_pending", None, self._workspace_document_views(), include_conflicts=True)
            _request = TranslationRequest(ids, live_input_policy="producer" if accept_dynamic_inputs else "all_pending")
            self._submit_translation_request(_request)
            return
        if resume_choice == RESUME_CONFIG_CHANGE_RETRANSLATE:
            _request = TranslationRequest(_request.document_ids, ACTION_RETRANSLATE_FULL, origin=_request.origin, live_input_policy=_request.live_input_policy)
        views_by_id = {v.document_id: v for v in manager.list_document_views()}
        pending = [views_by_id[i].path for i in _request.document_ids if i in views_by_id]
        force_full_retranslate = _request.action == ACTION_RETRANSLATE_FULL

        if not pending:
            return

        # 这道门必须跑在 `_begin_translation_task` 之前——理由见
        # `_resume_config_change_gate` 的注释（任务所有权不能被一个待决问题占着）。
        # 整篇重译不读已有译文，自然没有混用问题。
        if resume_choice is None and not force_full_retranslate:
            incompatible = self._incompatible_resume_names(
                pending, self._pending_run_fingerprint()
            )

            def _reenter(choice: str) -> None:
                # 入口一进门就把这个意图消费掉了；重进之前必须还回去，否则本批的
                # 自动导出记账会被当成「新的一批」而清空。
                self._whisper_preserve_auto_export_tracking = (
                    preserve_auto_export_tracking
                )
                self._on_batch_translate_all(
                    accept_dynamic_inputs, resume_choice=choice, _request=_request
                )

            if not self._resume_config_change_gate(
                incompatible,
                on_continue=lambda: _reenter(RESUME_CONFIG_CHANGE_CONTINUE),
                on_retranslate=lambda: _reenter(RESUME_CONFIG_CHANGE_RETRANSLATE),
                detail=f"{len(incompatible)} 个待续译文件的已有译文来自另一套翻译配置",
            ):
                self._whisper_preserve_auto_export_tracking = (
                    preserve_auto_export_tracking
                )
                return

        auto_export = self._window.chk_auto_export.isChecked()
        output_dir = self._window.batch_output_edit.text()
        if auto_export and output_dir and not Path(output_dir).is_dir():
            InfoBar.error(
                title="错误",
                content=f"输出目录不存在或不是目录：\n{output_dir}",
                parent=self._window,
                duration=-1,
            )
            return

        if accept_dynamic_inputs:
            # The transcribe-batch finished signal can arrive before an
            # asynchronous batch setup callback creates its worker.
            self._whisper_stream_start_pending = True

        # 投稿译名的导出取用策略和目标语言沿用本次运行配置：快照必须先完成，
        # 导出文件名才会按冻结设置读取投稿记录。
        try:
            task, snapshot = self._begin_translation_task("batch", pending)
        except Exception:
            if accept_dynamic_inputs:
                self._whisper_stream_start_pending = False
            raise
        if task is None or snapshot is None:
            if accept_dynamic_inputs:
                self._whisper_stream_start_pending = False
            return
        task.live_input_policy = _request.live_input_policy

        def cancel_start(outcome: TaskOutcome = None) -> None:
            if operation_bindings:
                manager.cancel_prepared_operations_async(operation_bindings)
            self._batch_start_pending = False
            if accept_dynamic_inputs:
                self._whisper_stream_start_pending = False
            if self._translation_tasks.active_task() is task and not task.terminal:
                self._translation_tasks.finish(
                    task, outcome or task.cancel_outcome
                )
            self._translation_tasks.cleanup(task)
            manager.operations_cleaned(getattr(task, "operation_bindings", ()))
            self._release_run_snapshot()
            self._render_translation_capabilities()

        def start_batch(stems: Dict[str, str]) -> None:
            self._batch_start_pending = False
            if (
                self._translation_tasks.active_task() is not task
                or task.phase is TaskPhase.STOP_REQUESTED
                or self._translation_tasks.closing
            ):
                cancel_start()
                return
            worker_paths = list(pending)
            self._stopped = False
            self._prepare_batch_auto_export_tracking(
                stems, preserve=preserve_auto_export_tracking
            )
            self._page.btn_start.setEnabled(False)
            self._page.btn_translate.setEnabled(False)
            # Every GUI-created batch accepts manual imports while work is
            # active. Producer-backed batches additionally remain alive while
            # waiting for future watched-folder results.
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._window.btn_batch_output_browse.setEnabled(False)
            self._window.chk_auto_export.setEnabled(False)
            self._window.chk_pack_export.setEnabled(False)
            self._window.batch_thread_spin.setEnabled(False)
            self._page.action_export_original.setEnabled(False)
            self._page.action_export_translated.setEnabled(False)
            self._page.btn_stop.setEnabled(True)
            self._page.progress_bar.setValue(0)
            self._page.progress_label.setText(f"批量翻译中... (0/{len(worker_paths)})")

            task_inputs = {views_by_id[b.document_id].path: manager.prepared_input_for(b.document_id) for b in operation_bindings}
            bindings_by_path = {views_by_id[b.document_id].path: b for b in operation_bindings}
            worker = None
            # 附着之后、start() 之前的每一步都必须受保护：worker 一旦附着却没能
            # start()，QThread.finished 永远不会发，cleanup 永远跑不了，注册表被
            # 永久占位（不能再翻译、窗口也关不掉，只能杀进程）。
            try:
                worker = BatchTranslateWorker(
                    srt_paths=worker_paths,
                    # 整批共用点击那一刻冻结的语义配置（含并发数）。
                    snapshot=snapshot,
                    # 每个文件只带自己的冻结快照（处理后原文 + 检测基线 + 已有译文）。
                    task_inputs=task_inputs,
                    progress_cache={path: manager.progress_for(binding) for path, binding in bindings_by_path.items()},
                    accept_dynamic_inputs=accept_dynamic_inputs,
                    accept_live_inputs=_request.live_input_policy in {"all_pending", "producer"},
                    checkpoint_sinks={path: manager.sink_for(binding) for path, binding in bindings_by_path.items()},
                    operation_bindings=bindings_by_path,
                )
                self._batch_worker = worker
                previous_worker = task.worker
                if previous_worker is None:
                    attached = self._attach_worker_or_report(
                        task, worker, site="start_batch"
                    )
                else:
                    attached = self._translation_tasks.replace_worker(
                        task, previous_worker, worker
                    )
                    if not attached:
                        logger.error(
                            "[main_window:start_batch] worker 交接失败: task=%s",
                            getattr(task, "task_id", None),
                        )
                if not attached:
                    # 抛进下面那个 except：它已经是「附着后没能 start」的收尾路径
                    # （_on_batch_error + _on_batch_worker_finished），正好也是
                    # 「压根没能附着」需要的那一套。
                    raise RuntimeError("批量任务的 worker 附着失败")
                self._translation_tasks.mark_running(task)
                # 新 run 开始：旧 run 的迟到事件从这一刻起全部作废。
                self._progress.begin_run(
                    worker.run_id,
                    self._expected_subtitle_counts(worker.srt_paths),
                    succeeded_baselines=(
                        self._translated_subtitle_counts(
                            worker.srt_paths, task_inputs, outside_targets=True
                        )
                    ),
                    initial_succeeded_counts=(
                        self._translated_subtitle_counts(worker.srt_paths, task_inputs)
                    ),
                )
                if accept_dynamic_inputs:
                    self._whisper_stream_start_pending = False
                    self._whisper_stream_worker = worker
                    self._whisper_stream_worker_started = False
                    worker.started.connect(
                        lambda w=worker: self._on_whisper_stream_worker_started(w)
                    )
                worker.log_signal.connect(self._window._log)
                worker.progress_signal.connect(self._on_translation_progress)
                worker.batch_signal.connect(
                    lambda payload, t=task: self._on_batch(payload, t.run_id)
                )
                worker.loaded_signal.connect(self._on_loaded)
                worker.file_start_signal.connect(
                    lambda path, t=task: self._on_batch_file_start(path, t.run_id)
                )
                worker.file_done_signal.connect(
                    lambda path, translations, error, result, t=task:
                    self._on_batch_file_done(
                        path, translations, error, result, t.run_id
                    )
                )
                worker.finished_signal.connect(
                    lambda results, stopped=False, w=worker: self._post_translation_event(
                        _BatchTranslateDoneEvent(w, results, stopped),
                    )
                )
                worker.error_signal.connect(
                    lambda error, w=worker: self._post_translation_event(
                        _BatchTranslateErrorEvent(w, error),
                    )
                )
                worker.finished.connect(
                    lambda w=worker: self._post_translation_event(
                        _BatchWorkerFinishedEvent(w),
                    )
                )
                task.operation_bindings = tuple(operation_bindings)
                manager.mark_operations_running(operation_bindings)
                worker.start()
                manager.operations_started(operation_bindings)
                if force_full_retranslate:
                    for path in worker_paths:
                        self._reset_translations_for_full_run(path)
                deferred = getattr(self, "_deferred_translation_requests", [])
                for request in tuple(deferred):
                    if request.origin in {"whisper", "online_subtitle"}:
                        views = {v.document_id: v for v in manager.list_document_views()}
                        paths = [views[i].path for i in request.document_ids if i in views]
                        if self._queue_imported_paths_in_active_batch(paths):
                            deferred.remove(request)
            except Exception as e:
                manager.cancel_prepared_operations_async(operation_bindings)
                # A failed QThread start does not emit finished(), so release
                # the ownership and restore the UI here as well.
                logger.exception("[main_window:start_batch] 批量翻译启动失败: %s", e)
                self._batch_start_pending = False
                if accept_dynamic_inputs:
                    self._whisper_stream_start_pending = False
                if worker is None:
                    cancel_start(TaskOutcome.FAILED)
                    self._page.progress_label.setText("批量翻译错误")
                    self._window._log(f"批量翻译错误: 无法启动批量翻译: {e}")
                    InfoBar.error(
                        title="批量翻译错误",
                        content=f"无法启动批量翻译: {e}",
                        parent=self._window,
                        duration=-1,
                    )
                else:
                    self._on_batch_error(worker, f"无法启动批量翻译: {e}")
                    self._on_batch_worker_finished(worker)
                return
            if accept_dynamic_inputs and self._whisper_stream_close_pending:
                self._close_whisper_stream_inputs_when_ready(worker)
                self._window._log("转录批次已结束，流式翻译 worker 启动后立即关闭动态输入")

        def start_batch_safely(stems: Dict[str, str]) -> None:
            try:
                start_batch(stems)
            except Exception as error:
                logger.exception(
                    "[main_window:start_batch] 批量翻译准备失败: %s", error
                )
                cancel_start(TaskOutcome.FAILED)
                self._page.progress_label.setText("批量翻译错误")
                self._window._log(f"批量翻译错误: 无法准备批量翻译: {error}")
                InfoBar.error(
                    title="批量翻译错误",
                    content=f"无法准备批量翻译: {error}",
                    parent=self._window,
                    duration=-1,
                )

        operation_bindings = ()
        self._batch_start_pending = True
        def prepared(result):
            nonlocal operation_bindings
            if isinstance(result, Exception):
                cancel_start(TaskOutcome.FAILED)
                InfoBar.error(title="保存翻译准备失败", content=str(result), parent=self._window, duration=-1)
                return
            operation_bindings = result
            if self._translation_tasks.active_task() is not task or task.phase is TaskPhase.STOP_REQUESTED or self._translation_tasks.closing:
                cancel_start()
                return
            if auto_export:
                self._request_translated_stems(pending, start_batch_safely, cancel_start)
            else:
                start_batch_safely({})
        try:
            inputs = {i: self._task_input_for(views_by_id[i].path, selected_ids=_request.row_ids or None, include_existing=not force_full_retranslate, policy_config=PolicyConfig.from_translate_config(snapshot.translate_config), glossary=snapshot.glossary) for i in _request.document_ids}
            manager.prepare_operations_async(_request.document_ids, inputs, snapshot, action={ACTION_RESUME_MISSING:"continue", ACTION_RETRANSLATE_FULL:"retranslate", ACTION_RETRANSLATE_ROWS:"selected_retranslate"}[_request.action], callback=prepared)
        except Exception as error:
            cancel_start(TaskOutcome.FAILED)
            InfoBar.error(title="翻译准备失败", content=str(error), parent=self._window, duration=-1)

    def _on_batch_file_start(
        self, path: str, run_id: Optional[str] = None
    ):
        if not self._accept_translation_event(run_id, path):
            return
        self._window._log(f"开始翻译: {Path(path).name}")
        self._batch_active_paths.add(path)
        self._refresh_batch_list_texts()
        if self._document_manager.active_path is None:
            self._switch_to_batch_file(path)
            self._page.set_preview_visible(True)
            self._page.preview_count_label.setText("翻译中...")

    def _on_translation_progress(self, event) -> None:
        """所有翻译入口共用的进度槽。

        全部取舍都在 reducer 里：旧 run、乱序、已终态任务的事件在这里就被丢掉，
        因此不再需要「这是不是当前选中文件」之类的判断——顶部进度本来就代表整批。
        """
        active_task = self._translation_tasks.active_task()
        if active_task is not None and not self._accept_translation_event(
            getattr(event, "run_id", None), getattr(event, "path", None)
        ):
            return
        if self._translation_tasks.closing or not self._progress.apply(event):
            return
        active_path = self._document_manager.active_path
        event_path = str(getattr(event, "path", "") or "")
        reused_count = max(0, int(getattr(event, "duplicate_reused_count", 0) or 0))
        if event_path:
            event_key = self._document_manager.canonical_path(event_path) or event_path
            self._duplicate_reuse_counts[event_key] = reused_count
            was_active = event_key in self._batch_active_paths
            if event.phase in {PHASE_RUNNING, PHASE_RETRYING}:
                self._batch_active_paths.add(event_key)
            elif event.phase in PROGRESS_TERMINAL_PHASES:
                self._batch_active_paths.discard(event_key)
            if was_active != (event_key in self._batch_active_paths):
                self._refresh_batch_list_texts()
        else:
            event_key = ""
        if not event_key or not active_path or event_key == active_path:
            self._update_duplicate_skip_hint(reused_count)
        if active_path and len(self._document_manager) > 1:
            self._render_batch_progress(active_path)
        else:
            self._render_progress(active_path)

    def _update_duplicate_skip_hint(self, reused_count: int) -> None:
        label = getattr(self._page, "duplicate_skip_hint_label", None)
        if label is None:
            return
        if reused_count <= 0:
            label.clear()
            label.hide()
            return
        config = getattr(self._run_snapshot, "translate_config", None)
        threshold = getattr(config, "duplicate_subtitle_threshold", None)
        if threshold is None:
            spin = getattr(self._window, "duplicate_subtitle_threshold_spin", None)
            threshold = spin.value() if spin is not None else 10
        label.setText(
            f"连续重复字幕已复用 {reused_count} 条译文（阈值 >{threshold} 条）"
        )
        label.show()

    def _render_progress(self, active_path: Optional[str] = None) -> None:
        view = self._progress.view(active_path)
        self._page.progress_bar.setValue(view.percent)
        if view.target_count:
            self._page.progress_bar.setToolTip(f"本次任务总体进度：{view.percent}%")
        if view.label:
            self._page.progress_label.setText(view.label)

    def _render_batch_progress(
        self, path: str, detail: Optional[str] = None
    ) -> None:
        """Render aggregate progress plus the currently selected file state."""
        view = self._progress.view(path)
        if view.target_count:
            self._page.progress_bar.setValue(view.percent)
            self._page.progress_bar.setToolTip(f"本次任务总体进度：{view.percent}%")

        doc = self._document_manager.get(path)
        document_view = None
        manager = getattr(self, "_translation_session_manager", None)
        if manager is not None:
            document_id = manager.document_id_for_path(path)
            document_view = next(
                (item for item in self._workspace_document_views()
                 if item.document_id == document_id),
                None,
            )

        active_task = self._translation_tasks.active_task()
        no_translation_runtime = (
            getattr(self._progress, "run_id", None) is None
            and getattr(self, "_worker", None) is None
            and getattr(self, "_batch_worker", None) is None
            and getattr(self, "_retranslate_worker", None) is None
            and active_task is None
        )
        translating_states = {
            "preparing", "queued", "running", "stop_requested", "draining"
        }
        if not view.target_count and doc is not None and no_translation_runtime:
            status = getattr(document_view, "status", "")
            total = len(doc.subtitles)
            translated = doc.translated_count()
            percent = int(100 * translated / total) if total else 0
            self._page.progress_bar.setToolTip(
                f"当前字幕进度：{translated}/{total} 条（{percent}%）"
            )
            if not self._path_is_translating(path) and status not in translating_states:
                self._page.progress_bar.setValue(percent)

        if detail is None and doc is not None:
            name = Path(path).name
            translated = (
                document_view.translated_count if document_view is not None
                else doc.translated_count()
            )
            total = (
                document_view.total_count if document_view is not None
                else len(doc.subtitles)
            )
            untranslated = (
                document_view.untranslated_count if document_view is not None
                else len(doc.untranslated_ids())
            )
            status = getattr(document_view, "status", "")
            pending_summary = str(getattr(document_view, "pending_operation_summary", "") or "")
            operation_pending = bool(getattr(document_view, "operation_pending", False))
            manager_error = self._document_manager.get_error(path)
            error_summary = str(
                getattr(document_view, "last_error", "")
                or getattr(document_view, "error_summary", "")
                or manager_error
                or ""
            )
            if self._path_is_translating(path) or status == "running":
                detail = f"翻译中: {name} ({translated}/{total} 条)"
            elif status == "paused":
                if manager_error == "翻译已停止":
                    detail = f"已停止: {name}（已保留 {translated} 条译文）"
                else:
                    detail = f"已暂停: {name}（已保留 {translated} 条译文）"
            elif status == "failed":
                detail = f"翻译失败: {name}（已保留 {translated} 条译文）"
                if error_summary:
                    detail += f"：{error_summary}"
            elif status == "save_failed":
                detail = f"保存失败: {name}（已译 {translated}/{total} 条）"
                if error_summary:
                    detail += f"：{error_summary}"
            elif status == "source_missing":
                detail = f"原字幕已丢失: {name}"
                if error_summary:
                    detail += f"：{error_summary}"
            elif status == "source_changed":
                detail = f"原字幕已更改: {name}"
                if error_summary:
                    detail += f"：{error_summary}"
            elif status == "preparing":
                detail = f"正在准备: {name} ({translated}/{total} 条)"
            elif status == "queued":
                detail = f"等待中: {name} ({translated}/{total} 条)"
            elif status == "stop_requested":
                detail = f"正在暂停: {name}（已保留 {translated} 条译文）"
            elif status == "draining":
                detail = f"正在收尾: {name}（已保留 {translated} 条译文）"
            elif status == "conflict":
                detail = f"需要处理冲突: {name}（已译 {translated}/{total} 条）"
            elif (
                document_view is not None
                and status == "completed"
                and not document_view.operation_pending
                and not pending_summary
                and not untranslated
                and translated == total
                and not getattr(document_view, "last_error", "")
            ):
                detail = f"已完成: {name} ({translated} 条)"
            elif document_view is None and not manager_error and (
                path in self._batch_completed_paths
                or (total > 0 and translated == total)
            ):
                detail = f"已完成: {name} ({translated} 条)"
            elif manager_error == "翻译已停止":
                detail = f"已停止: {name}（已保留 {translated} 条译文）"
            elif manager_error:
                detail = f"翻译失败: {name}（已保留 {translated} 条译文）"
                detail += f"：{manager_error}"
            elif (
                status in {"idle", "waiting"}
                and translated == 0
                and not operation_pending
                and not pending_summary
            ):
                detail = f"等待翻译: {name} (0/{total} 条)"
            elif (
                status == "incomplete"
                and untranslated == 0
                and (operation_pending or pending_summary)
            ):
                detail = f"未完成: {name}（译文已齐全，本次操作未完成）"
            elif translated or untranslated or pending_summary or status == "incomplete":
                detail = f"未完成: {name}（已译 {translated}/{total} 条，待译 {untranslated} 条）"
            elif status == "waiting":
                detail = f"等待中: {name}"
            else:
                detail = "就绪"
            if pending_summary and status not in translating_states:
                detail += f" · {pending_summary}"

        parts: List[str] = []
        if view.task_count > 1 and view.target_count:
            parts.append(
                f"总体 {view.settled_count}/{view.target_count} 条 ({view.percent}%)"
            )
        if detail:
            parts.append(detail)
        elif view.label:
            parts.append(view.label)
        if view.failed_batches:
            parts.append(f"失败 {view.failed_batches} 批")
        if parts:
            self._page.progress_label.setText(" | ".join(parts))

    def _sync_progress_bar(self, active_path: Optional[str] = None) -> None:
        """只同步进度条；终态文案由各自的入口决定。

        reducer 手上没有任何目标条数时保持现状：没有依据就不该动进度条，
        尤其不能在取消时把用户看到的真实比例抹成 0。
        """
        view = self._progress.view(active_path)
        if not view.target_count:
            return
        self._page.progress_bar.setValue(view.percent)
        self._page.progress_bar.setToolTip(f"本次任务总体进度：{view.percent}%")

    def _begin_single_run(self, worker: TranslateWorker, target_count: int) -> None:
        """开启一次单文件 run，并记住它的路径与目标条数。

        路径一律取 worker 自己的 ``srt_path``：进度事件也来自它，两边用同一个
        键，终态才不会在 reducer 里另开一个任务。
        """
        self._single_run_path = worker.srt_path
        self._single_run_target = target_count
        self._progress.begin_run(worker.run_id, {worker.srt_path: target_count})
        self._refresh_batch_list_texts()

    def _expected_subtitle_counts(self, paths: Sequence[str]) -> Dict[str, int]:
        """预登记开工时已知文件的字幕条数，初始化整批目标数。"""
        counts: Dict[str, int] = {}
        for path in paths:
            doc = self._document_manager.get(path)
            counts[path] = len(doc.subtitles) if doc is not None else 0
        return counts

    def _translated_subtitle_counts(
        self,
        paths: Sequence[str],
        task_inputs: Optional[Dict[str, TranslationInput]] = None,
        *,
        outside_targets: bool = False,
    ) -> Dict[str, int]:
        """Count valid frozen translations, optionally only outside worker targets."""
        counts: Dict[str, int] = {}
        for path in paths:
            doc = self._document_manager.get(path)
            task_input = (task_inputs or {}).get(normalize_path(path))
            if task_input is None:
                counts[path] = doc.translated_count() if doc is not None and not outside_targets else 0
                continue
            eligible_ids = {subtitle.id for subtitle in task_input.subtitles}
            if outside_targets:
                if task_input.selected_ids is None:
                    eligible_ids.clear()
                else:
                    eligible_ids.difference_update(task_input.selected_ids)
            counts[path] = sum(
                1 for sub_id in eligible_ids
                if str(task_input.existing_translations.get(sub_id, "") or "").strip()
                and task_input.existing_translations[sub_id] != EMPTY_PLACEHOLDER
            )
        return counts

    def _settle_unfinished_progress_tasks(self, *, cancelled: bool) -> None:
        """Seal queued tasks that cannot emit their own terminal event."""
        for task in self._progress.tasks():
            if not task.terminal:
                self._progress.settle(task.path, cancelled=cancelled)

    def _on_batch_file_done(
        self,
        path: str,
        translations: dict,
        error: str = "",
        result: Optional[dict] = None,
        run_id: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, path):
            return
        if run_id is not None:
            marker = (run_id, path)
            if marker in self._task_file_results_applied:
                return
        self._batch_active_paths.discard(path)
        doc = self._document_manager.get(path)
        if doc is None:
            self._window._log(f"已忽略不在队列中的批量结果: {Path(path).name}")
            return

        status = (result or {}).get("status")
        missing_ids = list((result or {}).get("missing_ids") or [])
        stopped = status == STATUS_STOPPED
        failed = status == STATUS_ERROR or bool(error)
        complete = status == STATUS_SUCCESS if status else not error

        # 完成信号是终态的权威来源：它先落地，这个文件之后的迟到 progress
        # 就再也改不动进度了。取消时 failed 记 0——未处理不等于失败。
        # Commit the result and submit export before touching the preview. A
        # large-table render or a concurrent preview switch must never be able
        # to suppress the durable per-file completion/export path.
        try:
            # 排版设置取本次运行的冻结值：同一批任务里的文件必须格式一致。
            settings = self._run_post_process_settings()
            changed_ids = self._apply_unseen_translation_results(
                doc,
                translations,
                settings,
                replace_existing=bool((result or {}).get("replace_existing")),
            )
            if doc.subtitles and not stopped:
                changed_ids += doc.fill_missing_as_empty()
            self._record_translation_source(doc)
            self._document_manager.replace(path, doc)
            if error:
                self._document_manager.set_error(path, error)
            elif stopped:
                self._document_manager.set_error(path, "翻译已停止")
            else:
                self._document_manager.clear_error(path)
            # 只有真正完整的文件才算「已完成」并进入自动导出；不完整的文件
            # 必须留在待办里，下一轮继续。
            if complete:
                self._batch_completed_paths.add(path)
                self._submit_auto_export(path, doc)
            else:
                self._batch_completed_paths.discard(path)
            self._update_batch_list()
            if error:
                self._window._log(f"完成翻译(含错误): {Path(path).name} - {error}")
            elif stopped:
                self._window._log(
                    f"已停止: {Path(path).name}（已保留 {len(translations)} 条译文，不会自动导出）"
                )
            elif not complete:
                self._window._log(
                    f"未完成: {Path(path).name}（{len(missing_ids) or len(doc.untranslated_ids())} "
                    f"条未译，不会自动导出，可再次点击「翻译全部」续接）"
                )
            else:
                self._window._log(
                    f"完成翻译: {Path(path).name} ({len(translations)} 条)"
                )
            if run_id is not None:
                self._task_file_results_applied.add((run_id, path))
            task_input = getattr(self._batch_worker, "task_inputs", {}).get(normalize_path(path))
            progress_succeeded = doc.translated_count()
            progress_failed = 0 if stopped else (None if failed else len(missing_ids))
            if task_input is not None:
                target_ids = {subtitle.id for subtitle in task_input.subtitles}
                if task_input.selected_ids is not None:
                    target_ids.intersection_update(task_input.selected_ids)
                baseline = self._translated_subtitle_counts(
                    [path], {normalize_path(path): task_input}, outside_targets=True
                )[path]
                # 选中重译仍显示旧译文；旧目标行不能在暂停时冒充本次成功结果。
                progress_succeeded = baseline + sum(
                    1 for sub_id in target_ids
                    if str(translations.get(sub_id, "") or "").strip()
                    and translations[sub_id] != EMPTY_PLACEHOLDER
                )
                if progress_failed is not None and not stopped:
                    progress_failed = len(target_ids.intersection(missing_ids))
            # 出错后未尝试的 missing_ids 不等于失败；保留事件的实际落定数。
            self._progress.settle(
                path,
                target_count=len(doc.subtitles) or None,
                succeeded_count=progress_succeeded,
                failed_count=progress_failed,
                cancelled=stopped,
            )
        except Exception as e:
            logger.exception("[main_window:_on_batch_file_done] 处理文件结果时出错: %s", e)
            self._window._log(f"错误: 处理文件 {Path(path).name} 结果失败: {e}")
            return

        try:
            active = path == self._document_manager.active_path
            if not active:
                return
            self._document = doc
            # 进度条一律来自 reducer：整批的真实落定比例，既不会被单个文件
            # 强推成 100%，也不会随选中文件跳动。
            detail = None
            if stopped:
                detail = f"已停止: {Path(path).name}（已保留 {doc.translated_count()} 条译文）"
            elif failed:
                detail = f"翻译失败: {Path(path).name}（已保留 {doc.translated_count()} 条译文）"
            elif not complete:
                detail = f"未完成: {Path(path).name}（已保留 {doc.translated_count()} 条译文）"
            elif self._run_auto_export_enabled() and path in self._batch_auto_exported_paths:
                detail = f"翻译完成，正在自动导出: {Path(path).name}"
            else:
                detail = f"已完成: {Path(path).name} ({doc.translated_count()} 条)"
            self._render_batch_progress(path, detail)
            # 同上：正常批次结果已逐行渲染过，这里只补落定改动的行。
            self._refresh_preview_rows(changed_ids)
            if doc.translated_count() > 0 and not error and complete:
                self._page.action_export_original.setEnabled(True)
                self._page.action_export_translated.setEnabled(True)
                self._page.action_retranslate_selected.setEnabled(True)
        except Exception as e:
            logger.exception("[main_window:_on_batch_file_done] 刷新完成文件预览失败: %s", e)
            self._window._log(f"预览刷新失败（翻译结果和自动导出不受影响）: {Path(path).name} - {e}")

    def _on_batch_all_done(self, worker: BatchTranslateWorker, results: dict, stopped: bool = False):
        if worker is not self._batch_worker:
            logger.info("忽略已过期批量 worker 的完成信号")
            return
        task = self._translation_tasks.task_for_worker(worker)
        if self._translation_tasks.closing:
            return
        if stopped:
            self._settle_unfinished_progress_tasks(cancelled=True)
        # file_done and aggregate completion use independent queued channels.
        # Backfill any result that has not reached the GUI before sealing the run.
        if task is not None:
            for path, result in results.items():
                if (task.run_id, path) not in self._task_file_results_applied:
                    self._on_batch_file_done(
                        path,
                        result.get("translations", {}),
                        result.get("error") or "",
                        result,
                        task.run_id,
                    )
            outcome = task.cancel_outcome if stopped else (
                TaskOutcome.FAILED
                if any(
                    (value or {}).get("status") in {STATUS_ERROR, STATUS_INCOMPLETE}
                    for value in results.values()
                )
                else TaskOutcome.SUCCEEDED
            )
            if not self._translation_tasks.finish(task, outcome):
                return
        try:
            statuses = []
            for result in results.values():
                status = result.get("status")
                if not status:
                    if result.get("error"):
                        status = STATUS_ERROR
                    elif result.get("stopped"):
                        status = STATUS_STOPPED
                    elif result.get("missing_ids"):
                        status = STATUS_INCOMPLETE
                    else:
                        status = STATUS_SUCCESS
                statuses.append(status)
            success_count = statuses.count(STATUS_SUCCESS)
            incomplete_count = statuses.count(STATUS_INCOMPLETE)
            error_count = statuses.count(STATUS_ERROR)
            cancelled_count = statuses.count(STATUS_STOPPED)
            if stopped:
                queued_count = len(getattr(worker, "srt_paths", results))
                cancelled_count += max(0, queued_count - len(results))
            self._batch_result_counts = {
                STATUS_SUCCESS: success_count,
                STATUS_INCOMPLETE: incomplete_count,
                STATUS_ERROR: error_count,
                STATUS_STOPPED: cancelled_count,
            }
            self._batch_cancelled = stopped
            self._batch_translation_finished = not stopped
            self._batch_active_paths.clear()
            if stopped:
                self._batch_auto_export_completion_pending = False
            self._page.btn_start.setEnabled(True)
            self._page.btn_translate.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.action_export_all_translated.setEnabled(True)
            self._page.btn_stop.setEnabled(False)
            # 只有全部成功才是 100%；含失败/未完成/取消时保留真实比例，
            # 不能用一个满格进度条掩盖失败。
            if not stopped and not error_count and not incomplete_count:
                self._page.progress_bar.setValue(100)
            else:
                self._sync_progress_bar()

            file_count = success_count + incomplete_count + error_count + cancelled_count
            total_translated = sum(
                doc.translated_count()
                for p, doc in self._document_manager._documents.items()
                if p in results
            )
            total_errors = error_count
            total_empty = sum(
                len(doc.empty_translation_ids)
                for p, doc in self._document_manager._documents.items()
                if p in results
            )
            total_untranslated = sum(
                len(doc.untranslated_ids())
                for p, doc in self._document_manager._documents.items()
                if p in results
            )
            total_exported = self._batch_auto_exported_count
            retry_paths = list(self._progress_cache.keys()) if self._progress_cache else []
            if stopped:
                summary_title = "批量翻译已停止"
            elif error_count:
                summary_title = "批量处理结束（含失败）"
            elif incomplete_count:
                summary_title = "批量处理结束（含未完成）"
            else:
                summary_title = "批量翻译完成"
            parts = [
                f"{summary_title}: 成功 {success_count} 个, 未完成 {incomplete_count} 个, "
                f"失败 {error_count} 个, 已取消 {cancelled_count} 个, "
                f"共 {file_count} 个文件, {total_translated} 条字幕"
            ]
            if retry_paths:
                parts.append(f"{len(retry_paths)} 个文件存在未完成批次，可再次点击「翻译全部」重试")
            if self._batch_export_workers and not stopped:
                parts.append("翻译完成，正在完成导出")
            elif total_exported:
                parts.append(f"{total_exported} 个文件已自动导出")
            if total_empty:
                parts.append(f"{total_empty} 条空文本/未译")
            if total_errors:
                parts.append(f"{total_errors} 个文件失败")
            summary = " | ".join(parts)
            self._page.progress_label.setText(summary)
            self._update_batch_list()
            self._window._log(summary)

            if not stopped and (total_empty > 0 or total_errors > 0):
                empty_report = self._build_batch_empty_report()
                InfoBar.warning(
                    title=summary_title,
                    content=f"批量处理已结束。\n\n"
                    f"空/未翻译字幕: {total_empty} 条\n"
                    f"失败文件: {total_errors} 个\n\n"
                    + (f"空/未译行号:\n{empty_report}\n\n" if empty_report else "")
                    + "建议：检查网络连接、切换模型或缩小批次大小后重试。",
                    parent=self._window,
                    duration=-1,
                )

        except Exception as e:
            logger.exception("[main_window:_on_batch_all_done] 处理批量完成时出错: %s", e)
            self._window._log(f"错误: 处理批量完成结果失败: {e}")
            InfoBar.error(title="内部错误", content=f"处理批量完成结果时出错:\n{e}", parent=self._window, duration=-1)
        finally:
            # 结果处理体里任意一步抛异常都不得把界面留在运行态：按钮恢复与能力表
            # 重绘必须无条件落地。
            self._restore_batch_run_ui()

    def _restore_batch_run_ui(self) -> None:
        """批量结束后必须落地的界面恢复，与结果处理是否抛异常无关。"""
        try:
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._on_preview_selection_changed()
        except Exception as e:
            logger.exception("[main_window:_restore_batch_run_ui] 恢复批量界面失败: %s", e)
        finally:
            self._render_translation_capabilities()

    def _on_batch_error(self, worker: BatchTranslateWorker, error: str):
        if worker is not self._batch_worker:
            logger.info("忽略已过期批量 worker 的错误信号")
            return
        if self._translation_tasks.closing:
            return
        task = self._translation_tasks.task_for_worker(worker)
        cancelled = bool(task is not None and task.phase is TaskPhase.STOP_REQUESTED)
        self._settle_unfinished_progress_tasks(cancelled=cancelled)
        if task is not None:
            outcome = (
                task.cancel_outcome
                if task.phase is TaskPhase.STOP_REQUESTED
                else TaskOutcome.FAILED
            )
            if not self._translation_tasks.finish(task, outcome):
                return
        try:
            self._batch_translation_finished = False
            self._batch_auto_export_completion_pending = False
            self._batch_active_paths.clear()
            self._page.btn_start.setEnabled(True)
            self._page.btn_translate.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.btn_import_subtitles.setEnabled(True)
            self._page.btn_stop.setEnabled(False)
            self._page.progress_label.setText("批量翻译错误")
            InfoBar.error(title="批量翻译错误", content=error, parent=self._window, duration=-1)
            self._window._log(f"批量翻译错误: {error}")
        except Exception as e:
            logger.exception("[main_window:_on_batch_error] 处理批量错误时出错: %s", e)
        finally:
            self._restore_batch_run_ui()

    def _post_translation_event(self, event):
        if not sip.isdeleted(self):
            QApplication.postEvent(self, event)

    def _on_batch_worker_finished(self, worker: BatchTranslateWorker) -> None:
        """Release only the worker that has actually ended, then run one deferred batch."""
        task = self._translation_tasks.task_for_worker(worker)
        if worker is not self._batch_worker and task is None:
            logger.info("忽略已过期批量 worker 的线程结束信号")
            return
        if worker is self._whisper_stream_worker:
            self._whisper_stream_worker = None
            self._whisper_stream_worker_started = False
            self._whisper_stream_close_pending = False
        if worker is self._batch_worker:
            self._batch_worker = None
        if task is not None:
            self._translation_tasks.cleanup(task, worker)
            manager = getattr(self, "_translation_session_manager", None)
            if manager is not None:
                manager.operations_cleaned(getattr(task, "operation_bindings", ()))
            self._task_file_results_applied = {
                marker
                for marker in self._task_file_results_applied
                if marker[0] != task.run_id
            }
        self._batch_active_paths.clear()
        self._apply_deferred_pack_path_moves()
        self._update_batch_list()
        self._start_deferred_auto_translation()
        self._update_auto_export_completion_status()
        # 批量进行中保存的新规则延后到这里统一生效。
        self._flush_pending_term_refresh()
        self._release_run_snapshot(worker)
        # 本文件其余 worker finished 槽都会重绘能力表；这里此前是唯一的缺口，
        # 于是 _on_batch_all_done 早退或抛异常时界面会一直停在运行态。
        self._restore_batch_run_ui()
        self._start_deferred_translation_request()

    def _start_deferred_translation_request(self):
        if self._translation_tasks.closing or self._translation_tasks.active_task() is not None:
            return
        requests = getattr(self, "_deferred_translation_requests", [])
        if requests:
            self._submit_translation_request(requests.pop(0))

    def _export_single_batch_file(
        self,
        path: str,
        doc: SubtitleDocument,
        output_dir: str,
        stem: Optional[str] = None,
    ) -> Optional[str]:
        if not doc or not doc.subtitles or doc.translated_count() == 0:
            return None
        if stem is None:
            stem = Path(path).stem
        output_path = str(self._unique_path(Path(output_dir) / f"{stem}.srt"))
        content = generate_translated_srt(doc.subtitles, doc.translations)
        write_srt(output_path, content)
        return output_path

    def _make_batch_export_tasks(
        self,
        paths: List[str],
        output_dir: str,
        stems: Dict[str, str],
        protected_paths: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Snapshot documents on the GUI thread before a worker writes them."""
        tasks = []
        protected_paths = protected_paths or paths
        package_export = self._run_package_export()
        for path in paths:
            doc = self._document_manager.get(path)
            if not doc or not doc.subtitles or doc.translated_count() == 0:
                continue
            tasks.append({
                "path": path,
                "document_id": self._translation_session_manager.document_id_for_path(path) if hasattr(self, "_translation_session_manager") else None,
                "subtitles": copy.deepcopy(doc.subtitles),
                "translations": dict(doc.translations),
                "output_dir": output_dir or str(Path(path).parent),
                "stem": stems.get(path, Path(path).stem),
                "source_stem": Path(path).stem,
                "package_export": package_export,
                "protected_paths": list(protected_paths),
            })
        return tasks

    def _record_export_state(self, document_id, status, *, automatic=False, task=None, committed_paths=(), error_summary=""):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is None or document_id is None:
            return
        if not any(view.document_id == document_id for view in manager.list_document_views(include_hidden=True)):
            return
        try:
            previous = manager.export_state_for_document(document_id)
        except KeyError:
            previous = {}
        paths = tuple(dict.fromkeys([*previous.get("committed_paths", ()), *committed_paths]))
        policy = previous.get("output_policy", {})
        if task is not None:
            policy = dict(auto_export=automatic, package_export=bool(task.get("package_export", False)), output_dir=str(task.get("output_dir", "")), filename_mode="translated")
        manager.update_export_state(document_id, status, committed_paths=paths, output_policy=policy, error_summary=error_summary)

    def _start_batch_export(self, tasks: List[Dict[str, Any]], automatic: bool) -> None:
        if not tasks:
            return
        worker = None
        ids_by_path = {task["path"]: task.get("document_id") or self._translation_session_manager.document_id_for_path(task["path"]) for task in tasks} if hasattr(self, "_translation_session_manager") else {}
        for task in tasks:
            self._record_export_state(ids_by_path.get(task["path"]), "pending", automatic=automatic, task=task)
        try:
            worker = BatchExportWorker(tasks)
        except Exception as error:
            for task in tasks:
                self._on_batch_export_file_error(
                    task.get("path", ""), str(error), automatic
                )
            self._update_auto_export_completion_status()
            return
        self._batch_export_workers.add(worker)
        if automatic:
            self._batch_auto_export_workers.add(worker)
        if not automatic:
            self._manual_export_worker = worker
            self._page.action_export_all_translated.setEnabled(False)
        try:
            worker.file_done_signal.connect(
                lambda path, output, moved_paths: self._post_translation_event(
                    _ExportFileDoneEvent(path, output, moved_paths, automatic, ids_by_path.get(path)),
                )
            )
            worker.file_failure_signal.connect(
                lambda path, error: self._post_translation_event(
                    _ExportFileErrorEvent(path, error, automatic, ids_by_path.get(path)),
                )
            )
            worker.finished.connect(
                lambda: self._post_translation_event(
                    _ExportWorkerFinishedEvent(worker, automatic),
                )
            )
            for task in tasks:
                self._record_export_state(ids_by_path.get(task["path"]), "writing", automatic=automatic, task=task)
            worker.start()
        except Exception as error:
            self._batch_export_workers.discard(worker)
            self._batch_auto_export_workers.discard(worker)
            if self._manual_export_worker is worker:
                self._manual_export_worker = None
            for task in tasks:
                self._on_batch_export_file_error(
                    task.get("path", ""), str(error), automatic
                )
            self._update_auto_export_completion_status()

    def _prepare_batch_auto_export_tracking(
        self, stems: Dict[str, str], preserve: bool = False
    ) -> None:
        """Initialize export accounting once per logical translation round.

        A Whisper result that arrives after a streaming worker has exited is
        translated by a deferred follow-up worker. That worker remains part of
        the same pipeline and retains completed export accounting. Each new
        file's submission title is read immediately before its export.

        ``preserve`` 由启动这一批的调用方决定并传进来，导出命名策略继续沿用
        当前翻译批次冻结的配置。
        """
        self._batch_translation_finished = False
        self._batch_cancelled = False
        self._batch_result_counts = {}
        self._batch_auto_export_completion_pending = self._run_auto_export_enabled()
        if preserve:
            self._batch_auto_export_stems.update(stems)
            return

        self._batch_auto_exported_count = 0
        self._batch_auto_exported_paths.clear()
        self._batch_auto_export_completed_paths.clear()
        self._batch_auto_export_inflight_paths.clear()
        self._batch_auto_export_succeeded_paths.clear()
        self._batch_auto_export_failed_paths.clear()
        self._batch_completed_paths.clear()
        self._batch_auto_export_stems = dict(stems)
        self._pending_auto_export_stem_paths.clear()
        self._deferred_auto_export_paths.clear()

    def _request_auto_export_stem(self, path: str) -> None:
        """Resolve the export filename for a file that joined a running batch.

        Files already queued when a batch starts get their stems from
        ``_on_batch_translate_all``. A Whisper result handed to the live
        streaming queue afterwards gets its current title before export.
        """
        if not self._run_auto_export_enabled():
            return
        if path in self._batch_auto_export_stems:
            return
        self._pending_auto_export_stem_paths.add(path)

        def on_ready(stems: Dict[str, str]) -> None:
            self._pending_auto_export_stem_paths.discard(path)
            self._batch_auto_export_stems.update(stems)
            self._flush_deferred_auto_exports()

        def on_cancel() -> None:
            self._pending_auto_export_stem_paths.discard(path)
            self._deferred_auto_export_paths.discard(path)

        self._request_translated_stems([path], on_ready, on_cancel)

    def _flush_deferred_auto_exports(self) -> None:
        """Submit exports that were held back while their stem was pending."""
        for path in list(self._deferred_auto_export_paths):
            if path in self._pending_auto_export_stem_paths:
                continue
            self._deferred_auto_export_paths.discard(path)
            doc = self._document_manager.get(path)
            if doc is not None:
                self._submit_auto_export(path, doc)
        self._update_auto_export_completion_status()

    def _confirm_diagnostics_export(self, documents) -> bool:
        """Refuse to export a document that lost cues at parse time silently.

        The dropped cues are gone from the written SRT for good, so the user has
        to acknowledge it explicitly.
        """
        affected = [
            doc for doc in documents
            if doc is not None and getattr(doc, "diagnostics", None)
        ]
        if not affected:
            return True
        total = sum(len(doc.diagnostics) for doc in affected)
        names = ", ".join(Path(doc.path).name for doc in affected[:5])
        if len(affected) > 5:
            names += " …"
        if not ask(
            "源 SRT 结构异常",
            f"{len(affected)} 个文件共有 {total} 处无法解析的字幕块，"
            f"这些行不会出现在导出结果中。\n\n文件: {names}\n\n是否仍要继续导出？",
            self._window,
        ):
            self._window._log("已取消导出：源 SRT 存在无法解析的字幕块。")
            return False
        return True

    def _submit_auto_export(self, path: str, doc: SubtitleDocument) -> None:
        if (
            not self._run_auto_export_enabled()
            or path in self._batch_auto_export_inflight_paths
            or path in self._batch_auto_export_succeeded_paths
        ):
            return
        if not doc.subtitles or doc.translated_count() == 0:
            self._window._log(f"自动导出未提交（没有有效译文）: {Path(path).name}")
            return
        untranslated = doc.untranslated_ids()
        if untranslated:
            self._window._log(
                f"自动导出未提交（仍有 {len(untranslated)} 条空文本/未译）: {Path(path).name}"
            )
            return
        if getattr(doc, "diagnostics", None):
            # 源文件解析时已经丢过行，自动导出会把缺失固化到磁盘上。
            self._window._log(
                f"自动导出未提交（源 SRT 有 {len(doc.diagnostics)} 处结构问题，"
                f"需人工确认后手动导出）: {Path(path).name}"
            )
            return
        if path in self._pending_auto_export_stem_paths:
            self._deferred_auto_export_paths.add(path)
            self._window._log(f"自动导出等待文件名准备: {Path(path).name}")
            return
        self._batch_auto_export_stems.update(self._translated_export_stems([path]))
        tasks = self._make_batch_export_tasks(
            [path],
            self._run_output_dir(),
            self._batch_auto_export_stems,
            self._document_manager.paths(),
        )
        if tasks:
            self._batch_auto_exported_paths.add(path)
            self._batch_auto_export_inflight_paths.add(path)
            self._batch_auto_export_failed_paths.pop(path, None)
            self._start_batch_export(tasks, automatic=True)
            self._window._log(f"[pipeline] 已提交逐文件自动导出: {Path(path).name}")
        else:
            self._window._log(f"自动导出任务创建失败: {Path(path).name}")

    def _on_batch_export_file_done(
        self,
        path: str,
        output: str,
        moved_paths: Dict[str, str],
        automatic: bool,
        document_id=None,
    ) -> None:
        manager = getattr(self, "_translation_session_manager", None)
        document_id = document_id or (manager.document_id_for_path(path) if manager else None)
        self._record_export_state(document_id, "succeeded", automatic=automatic, committed_paths=(output,))
        if automatic and path not in self._batch_auto_export_completed_paths:
            self._batch_auto_export_completed_paths.add(path)
            self._batch_auto_exported_count += 1
        if automatic:
            self._batch_auto_export_inflight_paths.discard(path)
            self._batch_auto_export_succeeded_paths.add(path)
            self._batch_auto_export_failed_paths.pop(path, None)
        if moved_paths:
            self._batch_pack_moved_paths.update(moved_paths)
            if not automatic:
                self._apply_deferred_pack_path_moves()
        self._window._log(f"{'自动' if automatic else '批量'}导出完成: {Path(output).name}")
        task = self._progress.task(path)
        if (
            automatic
            and not self._batch_cancelled
            # 导出是另一条流水线：它成功了也不能覆盖这个文件的翻译失败终态，
            # 更不能把进度条推到 100%。
            and not (task and task.failed_count)
            and not self._batch_result_counts.get(STATUS_ERROR)
            and path == self._document_manager.active_path
        ):
            doc = self._document_manager.get(path)
            self._page.progress_label.setText(
                f"翻译和自动导出完成: {Path(path).name}"
                + (f" ({doc.translated_count()} 条)" if doc else "")
            )

    def _on_batch_export_file_error(self, path: str, error: object, automatic: bool, document_id=None) -> None:
        manager = getattr(self, "_translation_session_manager", None)
        document_id = document_id or (manager.document_id_for_path(path) if manager else None)
        self._record_export_state(document_id, "failed", automatic=automatic, error_summary=str(error))
        """Keep one export failure isolated from the other export workers."""
        report = error if isinstance(error, dict) else {"error": str(error)}
        message = str(report.get("error") or "未知错误")
        moved_paths = report.get("moved_paths")
        if isinstance(moved_paths, dict):
            self._batch_pack_moved_paths.update(
                {str(old): str(new) for old, new in moved_paths.items()}
            )
        if automatic:
            self._batch_auto_export_inflight_paths.discard(path)
            self._batch_auto_exported_paths.discard(path)
            self._batch_auto_export_failed_paths[path] = message
        residual_paths = report.get("residual_paths") or []
        residual = f"；实际残留: {', '.join(map(str, residual_paths))}" if residual_paths else ""
        self._window._log(
            f"{'自动' if automatic else '批量'}导出失败: "
            f"{Path(path).name} - {message}{residual}"
        )

    def _on_batch_export_worker_finished(self, worker: BatchExportWorker, automatic: bool) -> None:
        self._batch_export_workers.discard(worker)
        self._batch_auto_export_workers.discard(worker)
        if not automatic and self._manual_export_worker is worker:
            self._manual_export_worker = None
        if self._translation_tasks.closing:
            return
        if not automatic and self._manual_export_worker is None:
            self._update_batch_list()
        self._apply_deferred_pack_path_moves()
        self._update_auto_export_completion_status()

    def _update_auto_export_completion_status(self) -> None:
        """Publish final export status only after translation and export settle."""
        if (
            not self._batch_auto_export_completion_pending
            or not self._batch_translation_finished
            or self._batch_worker is not None
            or self._batch_auto_export_workers
            or self._batch_auto_export_inflight_paths
            or self._deferred_auto_export_paths
        ):
            return
        counts = self._batch_result_counts
        if counts:
            if counts.get(STATUS_ERROR, 0):
                title = "批量处理结束（含失败）"
            elif counts.get(STATUS_INCOMPLETE, 0):
                title = "批量处理结束（含未完成）"
            else:
                title = "翻译和导出完成"
            export_failures = len(self._batch_auto_export_failed_paths)
            self._page.progress_label.setText(
                f"{title}: 成功 {counts.get(STATUS_SUCCESS, 0)} 个, "
                f"未完成 {counts.get(STATUS_INCOMPLETE, 0)} 个, "
                f"失败 {counts.get(STATUS_ERROR, 0)} 个, "
                f"已取消 {counts.get(STATUS_STOPPED, 0)} 个, "
                f"已自动导出 {self._batch_auto_exported_count} 个文件"
                + (
                    f", 自动导出失败 {export_failures} 个，可重试"
                    if export_failures else ""
                )
            )
        else:
            export_failures = len(self._batch_auto_export_failed_paths)
            self._page.progress_label.setText(
                f"翻译和导出完成，已自动导出 {self._batch_auto_exported_count} 个文件"
                + (
                    f"，自动导出失败 {export_failures} 个，可重试"
                    if export_failures else ""
                )
            )
        self._window._log(self._page.progress_label.text())
        self._batch_auto_export_completion_pending = False

    def _apply_deferred_pack_path_moves(self) -> None:
        """Update queue paths only after no translation or export can use old paths."""
        if (
            not self._batch_pack_moved_paths
            or self._batch_worker is not None
            or self._batch_export_workers
        ):
            return

        pack_moves = dict(self._batch_pack_moved_paths)
        controller = getattr(self, "_subtitle_video_link_controller", None)
        manager = getattr(self, "_translation_session_manager", None)
        if controller and manager:
            for old_path in pack_moves:
                document_id = manager.document_id_for_path(old_path)
                if document_id:
                    controller.cancel_document(document_id)
        moved_paths = self._document_manager.relocate_paths(pack_moves)
        if manager:
            manager.relocate_documents(moved_paths)
        self._batch_pack_moved_paths.clear()
        # Keep the source record and final media selection aligned when packaging
        # moves a video, even when no queued subtitle document followed it.
        submission_page = getattr(self._window, "bili_upload_page", None)
        if submission_page is not None:
            submission_page.relocate_media(pack_moves)
        if not moved_paths:
            return

        def remap_path_set(paths: Set[str]) -> Set[str]:
            return {moved_paths.get(path, path) for path in paths}

        self._batch_auto_exported_paths = remap_path_set(
            self._batch_auto_exported_paths
        )
        self._batch_auto_export_inflight_paths = remap_path_set(
            self._batch_auto_export_inflight_paths
        )
        self._batch_auto_export_succeeded_paths = remap_path_set(
            self._batch_auto_export_succeeded_paths
        )
        self._batch_auto_export_failed_paths = {
            moved_paths.get(path, path): error
            for path, error in self._batch_auto_export_failed_paths.items()
        }
        self._batch_completed_paths = remap_path_set(self._batch_completed_paths)
        self._batch_active_paths = remap_path_set(self._batch_active_paths)
        self._batch_auto_export_stems = {
            moved_paths.get(path, path): stem
            for path, stem in self._batch_auto_export_stems.items()
        }
        self._progress_cache = {
            moved_paths.get(path, path): progress
            for path, progress in self._progress_cache.items()
        }
        active_path = self._document_manager.active_path
        if active_path:
            self._document = self._document_manager.get(active_path)
        self._update_batch_list()

    @staticmethod
    def _unique_path(target: Path) -> Path:
        if not target.exists():
            return target
        stem = target.stem
        suffix = target.suffix
        parent = target.parent
        counter = 1
        while True:
            candidate = parent / f"{stem} - 副本（{counter}）{suffix}"
            if not candidate.exists():
                return candidate
            counter += 1
            if counter > 9999:
                raise RuntimeError(f"无法为 {target.name} 生成唯一文件名")

    def _on_batch_export(self):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is not None:
            self._export_translation_documents(tuple(v.document_id for v in self._workspace_document_views() if v.translated_count > 0))
            return
        if not self._document_manager:
            return

        default_dir = self._window.batch_output_edit.text() or ""
        directory = FileDialog.getExistingDirectory(
            self._window, "选择输出文件夹", default_dir
        )
        if not directory:
            return

        exportable_docs = [
            doc for path in self._document_manager.paths()
            if (doc := self._document_manager.get(path)) is not None
            and doc.subtitles
            and doc.translated_count() > 0
        ]
        if not self._confirm_diagnostics_export(exportable_docs):
            return

        skipped = 0
        total_untranslated = 0

        for path in self._document_manager.paths():
            doc = self._document_manager.get(path)
            if not doc or not doc.subtitles or doc.translated_count() == 0:
                skipped += 1
                continue
            total_untranslated += sum(
                1 for sub in doc.subtitles
                if not doc.is_real_translation(sub.id)
            )

        if total_untranslated > 0:
            if not ask(
                "存在空/未译字幕",
                f"批量导出中共有 {total_untranslated} 条字幕为空或未翻译，"
                f"导出时将写入 {EMPTY_PLACEHOLDER}。\n\n是否继续导出？",
                self._window,
            ):
                return

        export_paths = []
        for path in self._document_manager.paths():
            doc = self._document_manager.get(path)
            if not doc or not doc.subtitles or doc.translated_count() == 0:
                continue
            export_paths.append(path)

        frozen_tasks = self._make_batch_export_tasks(
            export_paths, directory, {}, export_paths
        )
        if not frozen_tasks:
            return

        self._manual_export_pending = True
        self._page.action_export_all_translated.setEnabled(False)

        def start_export(stems: Dict[str, str]) -> None:
            self._manual_export_pending = False
            for task in frozen_tasks:
                path = task["path"]
                if path in stems:
                    task["stem"] = stems[path]
            self._start_batch_export(frozen_tasks, automatic=False)
            self._window._log(
                f"已提交 {len(frozen_tasks)} 个译文文件进行后台导出 → {directory}"
                + (f" (跳过 {skipped} 个)" if skipped else "")
            )

        def cancel_export() -> None:
            self._manual_export_pending = False
            if not self._translation_tasks.closing:
                self._render_translation_capabilities()

        self._request_translated_stems(
            export_paths, start_export, cancel_export
        )

    @staticmethod
    def _whisper_srt_path_key(path: str) -> str:
        return str(Path(path).resolve()).lower()

    @staticmethod
    def _worker_is_running(worker: object) -> bool:
        try:
            return bool(worker.isRunning())
        except (AttributeError, RuntimeError):
            return False

    def _is_current_whisper_stream_accepting_inputs(
        self, worker: object
    ) -> bool:
        """Check ownership and state before touching the streaming queue."""
        return (
            worker is self._batch_worker
            and worker is self._whisper_stream_worker
            and self._worker_is_running(worker)
            and bool(getattr(worker, "_allow_dynamic_inputs", False))
            and not bool(getattr(worker, "_dynamic_inputs_closed", True))
        )

    def _on_whisper_stream_worker_started(self, worker: BatchTranslateWorker) -> None:
        if worker is not self._whisper_stream_worker:
            return
        self._whisper_stream_worker_started = True
        if self._whisper_stream_close_pending:
            self._close_whisper_stream_inputs_when_ready(worker)

    def _close_whisper_stream_inputs_when_ready(
        self, worker: BatchTranslateWorker
    ) -> bool:
        """Close only the dynamic worker owned by this Whisper pipeline."""
        if (
            worker is not self._batch_worker
            or worker is not self._whisper_stream_worker
            or not bool(getattr(worker, "_allow_dynamic_inputs", False))
        ):
            return False
        if not self._worker_is_running(worker):
            if not self._whisper_stream_worker_started:
                self._whisper_stream_close_pending = True
            return False
        worker.close_dynamic_inputs()
        self._whisper_stream_close_pending = False
        return True

    def _defer_whisper_batch_translation(self) -> None:
        """Keep an imported result for the next batch after cleanup completes."""
        self._whisper_batch_translate_pending = True

    def _on_online_subtitle_ready(self, handoff) -> None:
        """Import an online subtitle straight into the translation document queue.

        This is the transcription-free branch of the online-video page: the site
        already published the transcript, so the file skips Whisper entirely and
        lands where a finished SRT would have landed anyway.  Skipping Whisper
        also skips 语音转字幕页 that owns the "转录完成后自动导入批量队列并翻译"
        switch, so the online-video settings carry their own; without it the
        import just sits there waiting for a manual click.

        ``handoff`` is the online-video page's :class:`SubtitleHandoff`; every
        exit from here must answer it (accept/reject), because the page reports
        「已加入翻译队列」 and switches pages on that answer alone (N-09).
        """
        output_path = handoff.path
        if not output_path.lower().endswith(".srt") or not os.path.isfile(output_path):
            self._window._log(f"Online subtitle download is not a usable SRT: {output_path}")
            handoff.reject("在线字幕不是可用的 SRT 文件，未加入翻译队列")
            return
        added = self._import_subtitle_paths([output_path], origin="online_subtitle")
        if added:
            self._window._log(f"Online subtitle downloaded and imported: {output_path}")
        elif self._document_queue_contains(output_path):
            # 已经在队列里也是「导入成功」：文件确实在待译文档里，切过去看得见。
            self._window._log(f"Online subtitle already present in document queue: {output_path}")
        else:
            # import_paths 也会拒掉读不了/解析不出字幕的文件，那不是「已存在」。
            self._window._log(f"Online subtitle was refused by the document queue: {output_path}")
            handoff.reject("在线字幕无法读入待译文档队列，未加入翻译队列")
            return
        handoff.accept()
        ids = {self._translation_session_manager.document_id_for_path(path) for path in added}
        self._new_online_subtitle_ids = getattr(self, "_new_online_subtitle_ids", set()) | {i for i in ids if i}
        if not self._auto_translate_subtitles_enabled():
            self._window._log("Automatic translation disabled for online subtitles")
            return
        if self._defer_restoring_automatic_imports(added, origin="online_subtitle"):
            return
        if added and self._queue_imported_paths_in_active_batch(added):
            self._new_online_subtitle_ids.difference_update(ids)
            # 一批里第二条之后的字幕：正在跑的批次还收新输入，塞进去比另起一批好。
            self._window._log(f"Online subtitle added to the running translation batch: {output_path}")
            return
        self._start_subtitle_translation()

    def _document_queue_contains(self, path: str) -> bool:
        """Whether the待译文档队列 already holds this exact file."""
        return self._document_manager.get(path) is not None

    def _auto_translate_subtitles_enabled(self) -> bool:
        """Whether online subtitles may start a translation batch on their own.

        默认关：读不到在线视频页的设置说明这条路本来就不该自己花 API 额度。
        """
        settings = getattr(getattr(self._window, "online_video_page", None), "settings", None)
        return bool(getattr(settings, "auto_translate_subtitles", False))

    def _queue_automatic_document_request(self, ids, *, producer=False, origin="online_subtitle"):
        ids = tuple(dict.fromkeys(i for i in ids if i))
        if not ids or self._translation_tasks.closing:
            return
        request = TranslationRequest(ids, origin=origin, live_input_policy="producer" if producer else "frozen")
        if self._translation_tasks.active_task() is not None or self._batch_start_pending:
            pending = getattr(self, "_deferred_translation_requests", [])
            if request not in pending:
                pending.append(request)
            self._deferred_translation_requests = pending
            return
        self._on_batch_translate_all(accept_dynamic_inputs=producer, _request=request)

    def _defer_restoring_automatic_imports(self, paths, *, origin):
        """Keep only newly imported, authorized documents until IDs are ready."""
        if not getattr(self, "_workspace_restoring", False):
            return False
        pending = getattr(self, "_pending_automatic_imports", [])
        for path in paths:
            document = self._document_manager.get(path)
            if document is not None and not any(
                value is document and saved_origin == origin
                for value, _path, saved_origin in pending
            ):
                pending.append((document, document.path, origin))
        self._pending_automatic_imports = pending
        return True

    def _replay_restoring_automatic_imports(self):
        if self._translation_tasks.closing or getattr(self._window, "_close_requested", False):
            return
        pending = getattr(self, "_pending_automatic_imports", [])
        self._pending_automatic_imports = []
        manager = self._translation_session_manager
        views = {view.document_id: view for view in manager.list_document_views()}
        for origin in ("whisper", "online_subtitle"):
            enabled = (
                self._window.whisper_transcribe_page.is_auto_translate_results_enabled()
                if origin == "whisper" else self._auto_translate_subtitles_enabled()
            )
            if not enabled:
                continue
            paths, ids = [], []
            for document, path, saved_origin in pending:
                if saved_origin != origin or self._document_manager.get(path) is not document:
                    continue
                document_id = manager.document_id_for_path(path)
                view = views.get(document_id)
                if view is None or view.status == "paused":
                    continue
                paths.append(path)
                ids.append(document_id)
            if paths and not self._queue_imported_paths_in_active_batch(paths):
                self._queue_automatic_document_request(
                    ids, origin=origin,
                    producer=origin == "whisper" and not self._whisper_producer_closed,
                )

    def _start_subtitle_translation(self) -> None:
        ids = tuple(getattr(self, "_new_online_subtitle_ids", ()))
        self._new_online_subtitle_ids = set()
        self._subtitle_batch_translate_pending = False
        self._queue_automatic_document_request(ids)

    def _start_deferred_subtitle_translation(self) -> None:
        """Retry a subtitle batch that an in-flight translation had blocked."""
        if not self._subtitle_batch_translate_pending:
            return
        if not self._auto_translate_subtitles_enabled():
            self._subtitle_batch_translate_pending = False
            self._window._log("Deferred online-subtitle translation cancelled by automation settings")
            return
        # `_start_subtitle_translation` 自己会在仍然开不了工时重新挂上标志。
        self._subtitle_batch_translate_pending = False
        self._start_subtitle_translation()

    def _start_deferred_auto_translation(self) -> None:
        """One retry point for both automatic producers: Whisper and online subtitles."""
        if self._start_pending_batch_restart():
            return
        self._start_deferred_whisper_batch_translation()
        self._start_deferred_subtitle_translation()

    def _start_pending_batch_restart(self) -> bool:
        request = self._batch_restart_request
        if request is None:
            return False
        if (
            self._translation_tasks.closing
            or self._translation_tasks.active_task() is not None
            or self._batch_worker is not None
            or self._batch_start_pending
        ):
            return False
        self._batch_restart_request = None
        kwargs = (
            {"accept_dynamic_inputs": True}
            if request.get("accept_dynamic_inputs")
            else {}
        )
        self._window._log("当前翻译已停止，重新执行翻译全部")
        self._on_batch_translate_all(**kwargs)
        return True

    def _on_whisper_transcribe_file_finished(self, output_path: str):
        session_active = bool(
            getattr(self._window.whisper_transcribe_page, "_transcription_session_active", False)
        )
        if session_active and not self._whisper_dedup_session_active:
            self._whisper_handled_srt_paths.clear()
            self._whisper_producer_closed = False
        self._whisper_dedup_session_active = session_active
        path_key = self._whisper_srt_path_key(output_path)
        if path_key in self._whisper_handled_srt_paths:
            return

        duplicate_warning = self._window.whisper_transcribe_page.duplicate_warning_for_output(
            output_path
        )
        if duplicate_warning is not None:
            self._whisper_handled_srt_paths.add(path_key)
            count = int(duplicate_warning.get("count", 0))
            threshold = int(duplicate_warning.get("threshold", 10))
            ranges = str(duplicate_warning.get("ranges") or "位置未知")
            message = (
                f"转录输出检测到连续 {count} 条相同文本，位置：{ranges}（阈值 >{threshold}）。"
                "已保留输出文件，并暂停该文件的自动导入翻译；可手动导入检查。"
            )
            self._window._log(f"[pipeline][重复字幕警告] {message} {output_path}")
            InfoBar.warning(
                title="重复字幕警告",
                content=message,
                parent=self._window,
                duration=8000,
            )
            return

        if not self._window.whisper_transcribe_page.is_auto_translate_results_enabled():
            return
        if not output_path.lower().endswith(".srt") or not os.path.isfile(output_path):
            self._window._log(f"Transcription complete (not an SRT): {output_path}")
            return

        self._whisper_handled_srt_paths.add(path_key)

        added_paths = self._import_subtitle_paths([output_path], origin="whisper")
        added = len(added_paths)
        if added:
            self._window._log(f"Transcription complete and imported: {output_path}")
        else:
            self._window._log(f"Transcription result already present in document queue: {output_path}")

        if self._defer_restoring_automatic_imports(added_paths, origin="whisper"):
            return
        ids = tuple(self._translation_session_manager.document_id_for_path(path) for path in added_paths)
        if not ids:
            return
        if self._queue_imported_paths_in_active_batch(added_paths):
            self._window._log(f"Transcription result added to the running translation batch: {output_path}")
            return
        self._queue_automatic_document_request(ids, producer=not self._whisper_producer_closed, origin="whisper")

    def _recover_missing_whisper_srt_results(self, output_paths: list) -> None:
        """Recover only SRTs whose per-file completion signal was missed."""
        for output_path in output_paths:
            if (
                output_path.lower().endswith(".srt")
                and os.path.isfile(output_path)
                and self._whisper_srt_path_key(output_path)
                not in self._whisper_handled_srt_paths
            ):
                self._on_whisper_transcribe_file_finished(output_path)

    def _on_whisper_transcribe_batch_finished(self, output_paths: list):
        """Recover missed file signals for a drained Whisper sub-batch.

        This deliberately does *not* close dynamic inputs: an active watched
        folder can discover another video after every currently known job has
        completed.
        """
        if self._window.whisper_transcribe_page.is_auto_translate_results_enabled():
            self._recover_missing_whisper_srt_results(output_paths)
        elif output_paths:
            self._window._log("Automatic import and translation disabled for this transcription batch")

    def _on_whisper_transcribe_producer_closed(self):
        """Close the streaming worker only after Whisper can produce no more SRTs."""
        self._whisper_producer_closed = True
        self._whisper_dedup_session_active = False
        worker = self._batch_worker
        if worker is self._whisper_stream_worker:
            # ``producer_closed`` is deliberately a terminal, idempotent
            # signal.  Avoid calling into the QThread again (or duplicating
            # its lifecycle log) if a queued duplicate signal arrives.
            if bool(getattr(worker, "_dynamic_inputs_closed", False)):
                self._whisper_stream_close_pending = False
                return
            if self._close_whisper_stream_inputs_when_ready(worker):
                self._window._log("[pipeline] producer session closed; dynamic translation inputs closed")
            elif not self._whisper_stream_worker_started:
                self._whisper_stream_close_pending = True
                self._window._log("Streaming worker is initializing; inputs will close when it starts")
            else:
                # QThread has exited but its finished slot has not yet cleared
                # _batch_worker.  Never call into that stale worker.
                self._defer_whisper_batch_translation()
            return

        if self._whisper_stream_start_pending:
            self._whisper_stream_close_pending = True
            self._window._log("Streaming worker is initializing; inputs will close when it starts")
            return

        if worker is not None or self._batch_start_pending:
            self._defer_whisper_batch_translation()
            self._window._log("Batch worker is not this Whisper stream; translation will run after cleanup")
            return

        self._window._log("Transcription batch complete; no more SRT results will be produced")

    def _start_deferred_whisper_batch_translation(self) -> None:
        if not self._whisper_batch_translate_pending:
            return
        if (
            self._batch_worker is not None
            or self._batch_start_pending
            or self._whisper_stream_start_pending
            or not self._translation_tasks.capabilities().can_start_translation
        ):
            return
        self._whisper_batch_translate_pending = False
        if not self._window.whisper_transcribe_page.is_auto_translate_results_enabled():
            self._window._log("Deferred transcription translation cancelled by automation settings")
            return
        ids = tuple(getattr(self, "_new_whisper_document_ids", ()))
        self._new_whisper_document_ids = set()
        if not ids:
            return
        self._whisper_preserve_auto_export_tracking = True
        try:
            self._queue_automatic_document_request(ids, origin="whisper")
        finally:
            self._whisper_preserve_auto_export_tracking = False

    @performance_trace.traced("main_window.refresh_documents_for_terms")
    def _refresh_documents_for_terms(self) -> None:
        """用当前规则重建所有文档的处理后原文与展示译文。

        两层都从各自的**基线**重建（原文从 baseline_texts，译文从
        raw_translations），因此反复调用不会累计替换。
        """
        self._pending_term_refresh = False
        policy_config = self._window._policy_config()
        rules = enabled_pre_replace_rules(self._window.glossary, policy_config)
        post_rules = (
            self._window.glossary.rules
            if self._window.chk_use_glossary.isChecked()
            and policy_config.glossary_mode != GLOSSARY_MODE_PROMPT_ONLY
            else []
        )
        settings = self._post_process_settings()
        changed_any = False
        for path in self._document_manager.paths():
            document = self._document_manager.get(path)
            if document is None:
                continue
            changed = document.apply_source_rules(rules)
            changed += document.reapply_translation_rules(post_rules, settings)
            changed_any = changed_any or bool(changed)
        if self._document is not None and self._document.path not in self._document_manager.paths():
            changed = self._document.apply_source_rules(rules)
            changed += self._document.reapply_translation_rules(post_rules, settings)
            changed_any = changed_any or bool(changed)
        if changed_any:
            self._populate_preview()
            self._update_batch_list()
            self._window._log("已按当前字段替换规则重新处理内存中的字幕。")

    def _flush_pending_term_refresh(self) -> None:
        if self._pending_term_refresh and not self._translation_in_flight():
            self._refresh_documents_for_terms()

    def _request_translated_stems(
        self, paths: List[str], on_ready, on_cancel=None
    ) -> None:
        """Compatibility callback for synchronous export-stem resolution."""
        active_task = self._translation_tasks.active_task()
        if (
            self._translation_tasks.closing
            or active_task is not None
            and (
                active_task.phase is TaskPhase.STOP_REQUESTED
                or active_task.terminal
            )
        ):
            if callable(on_cancel):
                on_cancel()
            return
        on_ready(self._translated_export_stems(paths))

    def _translated_export_stems(
        self, paths: Sequence[str]
    ) -> Dict[str, str]:
        """Resolve safe export stems from the active run settings and source titles."""
        snapshot = self._run_snapshot
        if snapshot is None:
            translate_filename = self._window.chk_translate_filename.isChecked()
            target_language = self._window.target_lang_combo.currentText()
        else:
            translate_filename = snapshot.translate_filename
            target_language = snapshot.translate_config.target_lang

        submission_page = getattr(self._window, "bili_upload_page", None)
        session = (
            getattr(submission_page, "session", None)
            if translate_filename and submission_page is not None
            else None
        )
        stems: Dict[str, str] = {}
        seen: Set[str] = set()
        for raw_path in paths:
            if not raw_path:
                continue
            path = str(raw_path)
            if path in seen:
                continue
            seen.add(path)
            source_stem = Path(path).stem
            stems[path] = fallback_translation_stem(source_stem)
            if session is None:
                continue
            translated_title = session.translated_title_for_subtitle(
                path, target_language=target_language
            )
            safe_title = translation_stem_from_title(translated_title)
            if safe_title:
                stems[path] = f"{safe_title}_{source_stem}"
        return stems

    def customEvent(self, event: QEvent) -> None:
        if event.type() == _EXPORT_FILE_DONE_TYPE:
            e = event
            self._on_batch_export_file_done(e.path, e.output, e.moved_paths, e.automatic, e.document_id)
        elif event.type() == _EXPORT_FILE_ERROR_TYPE:
            e = event
            self._on_batch_export_file_error(e.path, e.error, e.automatic, e.document_id)
        elif event.type() == _EXPORT_WORKER_FINISHED_TYPE:
            e = event
            self._on_batch_export_worker_finished(e.worker, e.automatic)
        elif event.type() == _BATCH_TRANSLATE_DONE_TYPE:
            e = event
            self._on_batch_all_done(e.worker, e.results, e.stopped)
        elif event.type() == _BATCH_TRANSLATE_ERROR_TYPE:
            e = event
            self._on_batch_error(e.worker, e.error)
        elif event.type() == _BATCH_WORKER_FINISHED_TYPE:
            e = event
            self._on_batch_worker_finished(e.worker)
        else:
            super().customEvent(event)

    def _capture_translation_snapshot(
        self, run_id: Optional[str] = None
    ) -> TranslationRunSnapshot:
        """本次运行**唯一**的配置冻结点。

        开始、继续、批量、重译都从这里取配置，而且必须在任何异步前置任务
        （批量的文件名翻译）启动之前调用：否则一次运行的前半段和后半段会落在
        不同的 API、术语和排版设置上。
        """
        snapshot = self._build_run_snapshot(run_id=run_id)
        self._run_snapshot = snapshot
        self._post_process_changed_during_run = False
        logger.info(
            "[main_window:_capture_translation_snapshot] run=%s | fingerprint=%s…",
            snapshot.run_id,
            snapshot.semantic_fingerprint[:12],
        )
        return snapshot

    def _begin_translation_task(
        self, kind: str, document_keys: Sequence[str]
    ) -> tuple[Optional[TranslationTask], Optional[TranslationRunSnapshot]]:
        """Acquire global mutation ownership before any asynchronous work."""
        if not self._translation_tasks.capabilities().can_start_translation:
            self._window._log("已有翻译任务正在处理，已忽略重复启动请求")
            return None, None
        keys = [
            self._document_manager.canonical_path(path) or path
            for path in document_keys
            if path
        ]
        revisions = {
            key: self._document_manager.revision(key) or 0 for key in keys
        }
        task = self._translation_tasks.try_start(
            kind,
            keys,
            revisions,
        )
        if task is None:
            return None, None
        try:
            # 09 owns run identity; 08 freezes configuration for that run.
            snapshot = self._capture_translation_snapshot(run_id=task.run_id)
            task.snapshot = snapshot
        except Exception:
            self._translation_tasks.finish(task, TaskOutcome.FAILED)
            self._translation_tasks.cleanup(task)
            # 裸赋值会绕过 _release_run_snapshot 里「补做运行期被推迟的排版变更」
            # 那一步，与 4537-4541 / 1789 / 1802 等同类站点写法不一致。
            self._release_run_snapshot()
            self._render_translation_capabilities()
            raise
        self._render_translation_capabilities()
        return task, snapshot

    def _accept_translation_event(
        self,
        run_id: Optional[str],
        document_key: Optional[str],
    ) -> bool:
        """Compatibility calls omit identity; connected worker callbacks never do."""
        if run_id is None:
            return True
        if not run_id or not document_key:
            return False
        key = self._document_manager.canonical_path(document_key) or document_key
        return self._translation_tasks.accept_event(
            run_id, key, self._document_manager.revision(key)
        )

    def _attach_worker_or_report(self, task, worker, *, site: str) -> bool:
        """附着 worker；失败时留下一条可排查的 error 日志，由调用方中止启动。

        `TranslationTaskRegistry.attach_worker` 在「task 为 None / 已 cleaned /
        已经有 worker」三种情况下返回 False。这三个返回值过去在**全部**调用点被
        忽略，于是 worker 起来了却不属于任何任务：它的 finished 事件找不到 task，
        `cleanup` 永远跑不了，注册表被永久占位（不能再翻译、窗口也关不掉），
        而失败点不留任何痕迹，排查时只看得到「按钮全灰」的表象。

        这里刻意**不**替调用方 `finish` + `cleanup`：附着失败的两种真实成因是
        「任务已被清理」（无事可做）与「任务已归属另一个 worker」（碰它就是抢别人
        的所有权）。正确的收尾是不要启动这个 worker，并把界面复位。
        """
        if task is not None and self._translation_tasks.attach_worker(task, worker):
            return True
        logger.error(
            "[main_window:%s] worker 附着失败: task=%s cleaned=%s 已有 worker=%s",
            site,
            getattr(task, "task_id", None),
            getattr(task, "cleaned", None),
            getattr(task, "worker", None) is not None,
        )
        return False

    def _abort_single_run_start(self, message: str) -> None:
        """附着失败后把单文件运行的界面复位，避免停在「翻译中」的假运行态。"""
        self._worker = None
        self._release_run_snapshot()
        self._page.progress_label.setText("错误")
        self._window._log(f"错误: {message}")
        self._render_translation_capabilities()

    def _render_translation_capabilities(self) -> None:
        if not hasattr(self._window, "workspace_page"):
            return
        caps = self._translation_tasks.capabilities()
        manager = getattr(self, "_translation_session_manager", None)
        views = self._workspace_document_views() if manager is not None else ()
        hidden = (tuple(v for v in manager.list_document_views(include_hidden=True) if not v.visible)
                  if manager is not None else ())
        pending_id = getattr(self, "_workspace_pending_document_id", None)
        if pending_id is not None:
            active_id = pending_id
        elif manager is not None and self._document is not None:
            active_id = manager.document_id_for_path(self._document.path)
        else:
            active_id = None
        if active_id is not None and not any(v.document_id == active_id for v in views):
            active_id = None
        active = self._translation_tasks.active_task()
        doc = self._document
        pending_activation = pending_id is not None
        has_document = bool(doc is not None and doc.subtitles)
        can_prioritize = bool(not pending_activation and active and active.phase is TaskPhase.RUNNING and self._batch_worker and has_document and callable(getattr(self._batch_worker, "can_prioritize_input", None)) and self._batch_worker.can_prioritize_input(self._document_manager.active_path))
        video = None
        if active_id is not None:
            cached = getattr(self, "_translation_video_cache", None)
            if cached is not None and cached[0] == active_id:
                video = cached[1]
            else:
                view = next((v for v in views if v.document_id == active_id), None)
                video = self._translation_video_view(active_id, view)
                self._translation_video_cache = (active_id, video)
        state = build_page_state(
            document_views=views,
            hidden_document_views=hidden,
            active_id=active_id,
            scope=self._page.scope(),
            document_path=doc.path if has_document else "",
            document_total=len(doc.subtitles) if has_document else 0,
            document_translated=doc.translated_count() if has_document else 0,
            pending_activation=pending_activation,
            restoring=getattr(self, "_workspace_restoring", False),
            closing=caps.closing,
            running=active is not None,
            pausing=bool(active and active.phase is TaskPhase.STOP_REQUESTED),
            can_start_translation=caps.can_start_translation,
            can_mutate_document=caps.can_mutate_document,
            selected_row_count=len(self._page.preview_table.selected_rows()),
            can_prioritize=can_prioritize,
            video=video,
        )
        self._page.render_state(state)
        editable = state.editable
        if hasattr(self._window, "btn_batch_output_browse"):
            self._window.btn_batch_output_browse.setEnabled(editable)
            self._window.chk_auto_export.setEnabled(editable)
            self._window.chk_pack_export.setEnabled(editable)
            self._window.batch_thread_spin.setEnabled(editable)
        no_translation_runtime = (
            getattr(self._progress, "run_id", None) is None
            and getattr(self, "_worker", None) is None
            and getattr(self, "_batch_worker", None) is None
            and getattr(self, "_retranslate_worker", None) is None
            and active is None
        )
        if (
            has_document
            and self._progress.view(doc.path).target_count == 0
            and no_translation_runtime
        ):
            self._render_batch_progress(doc.path)

    def _build_run_snapshot(
        self, run_id: Optional[str] = None
    ) -> TranslationRunSnapshot:
        """按当前控件冻结一份配置，但**不**把它设为活动运行。

        没有运行在跑的独立任务（单独的文件名翻译、视频标题翻译）用它，免得
        把自己伪装成一次翻译运行、把后续的设置修改统统推迟掉。
        """
        # 活动配置本身仍以控件为准，只是从这一刻起本次运行不再读它。
        self._window.api_config.force_json = self._window.chk_force_json.isChecked()
        options = {}
        if run_id:
            options["run_id"] = run_id
        return TranslationRunSnapshot.capture(
            api_config=self._window.api_config,
            translate_config=self._window._build_translate_config(),
            post_process=self._post_process_settings(),
            glossary=self._window.glossary if self._window.chk_use_glossary.isChecked() else None,
            proper_noun_manager=(
                self._window.proper_noun_manager
                if self._window.chk_use_proper_nouns.isChecked()
                else None
            ),
            resume_enabled=self._window.chk_translation_resume_enabled.isChecked(),
            max_workers=self._window.batch_thread_spin.value(),
            auto_export=self._window.chk_auto_export.isChecked(),
            package_export=self._window.chk_pack_export.isChecked(),
            output_dir=self._window.batch_output_edit.text(),
            translate_filename=self._window.chk_translate_filename.isChecked(),
            **options,
        )

    def _notify_settings_apply_next_run(self, what: str) -> None:
        """明确告诉用户：改动已保存，但本次任务仍用启动时的配置。"""
        message = f"{what}已保存，本次仍使用启动时配置，将在下次翻译生效。"
        self._window._log(message)
        InfoBar.info(title="设置将在下次翻译生效", content=message, parent=self._window, duration=4000)

    def _run_post_process_settings(self) -> PostProcessSettings:
        """结果落库时使用的排版设置。

        运行期间一律取快照：逐批读控件会让同一份文档的第 1 批和第 7 批排版
        不同。没有活动运行时才回到当前控件值。
        """
        snapshot = self._run_snapshot
        if snapshot is not None:
            return snapshot.post_process
        return self._post_process_settings()

    def _run_auto_export_enabled(self) -> bool:
        """自动导出开关同样属于本次运行的冻结配置。"""
        snapshot = self._run_snapshot
        if snapshot is not None:
            return snapshot.auto_export
        return self._window.chk_auto_export.isChecked()

    def _run_package_export(self) -> bool:
        snapshot = self._run_snapshot
        if snapshot is not None:
            return snapshot.package_export
        return self._window.chk_pack_export.isChecked()

    def _run_output_dir(self) -> str:
        snapshot = self._run_snapshot
        if snapshot is not None:
            return snapshot.output_dir
        return self._window.batch_output_edit.text()

    def _record_translation_source(self, document: Optional[SubtitleDocument]) -> None:
        """给刚落库的译文打上它来自哪一份运行配置的标记。"""
        snapshot = self._run_snapshot
        if document is None or snapshot is None:
            return
        document.record_translation_source(snapshot.semantic_fingerprint)

    def _pending_run_fingerprint(self) -> str:
        """当前控件值算出来的语义指纹，**不**触碰 `self._run_snapshot`。

        兼容性检查要在 `_begin_translation_task` **之前**跑（见
        `_resume_config_change_gate` 的注释），那时还没有本次运行的快照。指纹只由
        语义配置决定、与 `run_id` 无关（`TranslationRunSnapshot.semantic_payload`
        里没有它），所以这里探一份临时快照取指纹是等价的。
        """
        return self._build_run_snapshot().semantic_fingerprint

    def _resume_config_change_policy(self) -> str:
        """这条偏好刻意**不**进运行快照：它决定的是「要不要问」，不影响译文。"""
        combo = getattr(self._window, "resume_config_change_combo", None)
        value = combo.currentData() if combo is not None else None
        if value in RESUME_CONFIG_CHANGE_CHOICES:
            return value
        return RESUME_CONFIG_CHANGE_ASK

    def _incompatible_resume_names(
        self, paths: Sequence[str], fingerprint: str
    ) -> List[str]:
        """`paths` 里「已有译文来自另一套配置」的文件名。"""
        names: List[str] = []
        for path in paths:
            document = self._document_manager.get(path)
            if (
                document is not None
                and document.translated_count()
                and not document.translation_source_matches(fingerprint)
            ):
                names.append(Path(path).name)
        return names

    def _resume_config_change_gate(
        self,
        incompatible: Sequence[str],
        *,
        on_continue: Callable[[], None],
        on_retranslate: Callable[[], None],
        detail: str,
    ) -> bool:
        """「已有译文来自另一套配置」的统一处置口。

        返回 True 表示「照常继续，调用方接着往下走」；返回 False 表示本次入口到此
        为止——要么用户设了 `retranslate`（已经改调 `on_retranslate`），要么问题被
        挂进一条非模态提示条，等用户点了按钮再从入口**重新进一遍**。

        为什么不弹模态：这个决策既可预判（用户可以在设置里定死）又可延后，没有任何
        理由冻结整个主窗口。更要紧的是调用时机——它必须发生在
        `_begin_translation_task` 之前。原先的顺序是「先注册任务并冻结快照，再弹框
        问」，弹框期间任务所有权已经被占住：用户若在此时强杀进程或弹框本身失去响应，
        注册表里就留下一个有 task、无 worker 的僵尸项，`finished` 永远不来，
        `cleanup` 永远跑不了，此后既不能再翻译、窗口也关不掉。现在这道门在任何状态
        变更之前跑完，中途放弃不留任何痕迹。
        """
        if not incompatible:
            return True

        policy = self._resume_config_change_policy()
        if policy == RESUME_CONFIG_CHANGE_CONTINUE:
            self._window._log(f"按设置「总是继续」处理配置变化：{detail}")
            return True
        if policy == RESUME_CONFIG_CHANGE_RETRANSLATE:
            self._window._log(f"按设置「先重译整篇」处理配置变化：{detail}")
            on_retranslate()
            return False

        shown = "\n".join(incompatible[:8])
        if len(incompatible) > 8:
            shown += f"\n…另有 {len(incompatible) - 8} 个文件"
        bar = InfoBar.warning(
            title="配置已变化",
            content=(
                f"{detail}\n"
                "继续会让同一份字幕的前后部分使用不同模型、术语或排版设置。\n"
                f"{shown}"
            ),
            orient=Qt.Vertical,
            isClosable=True,
            duration=-1,
            parent=self._window,
        )
        if bar is None:
            # 父窗口正在销毁时 InfoBar 建不出来。没有可点的出口就别假装问过了：
            # 停在这里，用户重新发起即可——决定尚未做出，什么都还没改。
            self._window._log("无法显示配置变化提示，本次操作已取消。")
            return False
        continue_button = PushButton("仍然继续", bar)
        retranslate_button = PushButton("重译整篇", bar)

        def choose(action: Callable[[], None], message: str) -> None:
            # 先收提示条：两个按钮都会重新进一遍入口函数，条还挂着的话第二轮的
            # 提示会叠在一条已经作废的旧条下面。
            bar.close()
            self._window._log(message)
            action()

        continue_button.clicked.connect(
            lambda: choose(on_continue, f"用户已确认：本次续译混用不同配置（{detail}）")
        )
        retranslate_button.clicked.connect(
            lambda: choose(on_retranslate, f"用户已选择：先重译整篇（{detail}）")
        )
        bar.addWidget(continue_button)
        bar.addWidget(retranslate_button)
        self._window._log(f"等待用户处置配置变化：{detail}")
        return False

    def _release_run_snapshot(self, finished_worker: object = None) -> None:
        """本次运行结束：解冻配置，并补做运行中被推迟的排版变更。

        ``finished_worker`` 是刚刚结束的那个 worker。它的 ``isRunning()`` 此刻
        可能还没翻转，必须显式排除，否则快照会一直挂着不释放。
        """
        if self._batch_start_pending:
            return
        still_running = [
            worker
            for worker in (self._worker, self._batch_worker, self._retranslate_worker)
            if worker is not None
            and worker is not finished_worker
            and worker.isRunning()
        ]
        if still_running:
            return
        if self._run_snapshot is None:
            return
        self._run_snapshot = None
        if self._post_process_changed_during_run:
            self._post_process_changed_during_run = False
            self._reformat_documents_for_post_process()

    def _reformat_documents_for_post_process(self) -> None:
        """任务结束后用当前排版设置对整份译文做一次原子重排。

        逐批套用新设置会让同一文档前后批次格式不一致，所以运行期间一直沿用
        旧设置，等这里一次性重排。
        """
        settings = self._post_process_settings()
        documents = [
            self._document_manager.get(path)
            for path in self._document_manager.paths()
        ]
        if self._document is not None and self._document not in documents:
            documents.append(self._document)
        changed_any = False
        for document in documents:
            if document is None:
                continue
            if document.reformat_translations(settings):
                changed_any = True
        if not changed_any:
            return
        self._populate_preview()
        self._update_batch_list()
        self._window._log("排版设置已按新值对本次翻译结果统一重排。")

    def _post_process_settings(self) -> PostProcessSettings:
        return PostProcessSettings(
            preserve_model_linebreaks=self._window.radio_keep_wrap.isChecked(),
            target_visual_chars=self._window.target_chars_spin.value(),
            hard_max_visual_chars=self._window.hard_max_chars_spin.value(),
        )

    def _on_post_process_settings_changed(self, *_args) -> None:
        """设置变化后刷新表格和汇总。"""
        if self._window.target_chars_spin.value() > self._window.hard_max_chars_spin.value():
            self._window.hard_max_chars_spin.blockSignals(True)
            self._window.hard_max_chars_spin.setValue(self._window.target_chars_spin.value())
            self._window.hard_max_chars_spin.blockSignals(False)
        if self._run_snapshot is not None:
            # 允许改、允许保存，但本次运行仍用启动时的排版设置；新值等任务
            # 结束后对整份译文重排一次，而不是从下一批开始换格式。
            self._post_process_changed_during_run = True
            self._notify_settings_apply_next_run("排版设置")
            return
        if self._document is None:
            return
        self._populate_preview()
        self._sync_active_to_manager()

    # ---------------------------------------------------------- 预览表结构编辑
    def _preview_edit_blocked(self) -> bool:
        """翻译在途时禁止合并/删除。

        worker 持有的是开工那一刻的字幕快照，结果按 ID 回填；此时重编 ID
        会让在途批次写到别的行上。
        """
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            InfoBar.info(
                title="提示",
                content="所选字幕正在加载，请稍后再编辑。",
                parent=self._window,
                duration=3000,
            )
            return True
        running = self._translation_in_flight()
        if running:
            InfoBar.info(
                title="提示",
                content="翻译进行中，暂不能合并或删除字幕行。",
                parent=self._window,
                duration=3000,
            )
        return running

    def _after_preview_structure_change(self, message: str, focus_row: Optional[int]) -> None:
        self._populate_preview()
        self._sync_active_to_manager()
        if self._document_manager.active_path:
            self._update_batch_list()
        if focus_row is not None and 0 <= focus_row < len(self._document.subtitles):
            self._page.preview_table.selectRow(focus_row)
            self._page.preview_table.scrollTo(self._page.preview_model.index(focus_row, 0))
        self._on_preview_selection_changed()
        self._window._log(message)
        InfoBar.success(title="已更新", content=message, parent=self._window, duration=2000)

    def _on_preview_merge_rows(self, rows: List[int]) -> None:
        if self._document is None or self._preview_edit_blocked():
            return
        total = len(self._document.subtitles)
        if len({row for row in rows if 0 <= row < total}) < 2:
            InfoBar.info(title="提示", content="请至少选中两行再合并。", parent=self._window, duration=3000)
            return
        # 合并会就地缩短 document.subtitles，模型的 rowCount() 随之变小；
        # 不包一层 reset，视图会在这中间按旧行数取值。
        with self._page.preview_model.structural_change():
            merged_row = self._document.merge_rows(
                rows, self._post_process_settings(), self._window._source_rules()
            )
        if merged_row is None:
            return
        span = max(rows) - min(rows) + 1
        self._after_preview_structure_change(
            f"已合并 {span} 行为第 {merged_row + 1} 条，字幕编号已重排。", merged_row
        )
        if self._document_manager.active_path:
            self._document_manager.touch(self._document_manager.active_path)
        self._persist_working_document()

    def _on_preview_delete_rows(self, rows: List[int]) -> None:
        if self._document is None or self._preview_edit_blocked():
            return
        total = len(self._document.subtitles)
        doomed = {row for row in rows if 0 <= row < total}
        if not doomed:
            return
        if not ask(
            "删除字幕",
            f"确定删除选中的 {len(doomed)} 条字幕？",
            self._window,
            yes_text="删除",
            no_text="取消",
        ):
            return
        # 同 _on_preview_merge_rows：删除同样会改变文档行数。
        with self._page.preview_model.structural_change():
            removed = self._document.delete_rows(
                rows, self._window._source_rules()
            )
        if not removed:
            return
        focus_row = min(rows) if self._document.subtitles else None
        if focus_row is not None:
            focus_row = min(focus_row, len(self._document.subtitles) - 1)
        self._after_preview_structure_change(
            f"已删除 {removed} 条字幕，字幕编号已重排。", focus_row
        )
        if self._document_manager.active_path:
            self._document_manager.touch(self._document_manager.active_path)
        self._persist_working_document()

    def _document_for(self, srt_path: str) -> Optional[SubtitleDocument]:
        document = self._document
        if document is not None and document.path == srt_path and document.subtitles:
            return document
        return self._document_manager.get(srt_path)

    @performance_trace.traced("main_window.task_input_for")
    def _task_input_for(
        self,
        srt_path: str,
        selected_ids: Optional[List[int]] = None,
        include_existing: bool = True,
        policy_config: Optional[PolicyConfig] = None,
        glossary=None,
    ) -> TranslationInput:
        """构造这份文档的冻结翻译输入。

        构造前先按当前规则派生一次处理后文本：worker 拿到的就是最终 payload，
        它不会、也不应该再去磁盘上重新解析 SRT。
        """
        document = self._document_for(srt_path)
        if document is None or not document.subtitles:
            # 没有内存文档可冻结：worker 会回读磁盘。这只有在文件刚由外部产生
            # 且从未加载过时才成立，所以留一条明确的记录而不是悄悄发生。
            logger.warning(
                "[main_window:_task_input_for] 没有内存文档，将由 worker 解析磁盘: %s",
                srt_path,
            )
            return TranslationInput(path=srt_path)
        document.apply_source_rules(
            self._window._source_rules(policy_config=policy_config, glossary=glossary)
        )
        return TranslationInput.from_document(
            document, selected_ids=selected_ids, include_existing=include_existing
        )

    @performance_trace.traced("main_window.task_inputs_for")
    def _task_inputs_for(
        self,
        paths: List[str],
        *,
        force_full_retranslate: bool = False,
        snapshot: Optional[TranslationRunSnapshot] = None,
    ) -> Dict[str, TranslationInput]:
        """Freeze each batch document with the correct full/resume target."""
        inputs: Dict[str, TranslationInput] = {}
        for path in paths:
            inputs[path] = self._batch_task_input_for(
                path,
                force_full_retranslate=force_full_retranslate,
                snapshot=snapshot,
            )
        return inputs

    def _batch_task_input_for(
        self,
        path: str,
        *,
        force_full_retranslate: bool = False,
        snapshot: Optional[TranslationRunSnapshot] = None,
    ) -> TranslationInput:
        """Build one batch input without changing single-file semantics."""
        document = self._document_for(path)
        resume_full_retranslate = bool(
            not force_full_retranslate
            and path in self._progress_cache
            and document is not None
            and document.translated_count() == len(document.subtitles)
        )
        force_full_retranslate = force_full_retranslate or resume_full_retranslate
        selected_ids = None
        if not force_full_retranslate and document is not None:
            untranslated_ids = document.untranslated_ids()
            if document.translated_count() and untranslated_ids:
                selected_ids = untranslated_ids
        return self._task_input_for(
            path,
            selected_ids=selected_ids,
            include_existing=not force_full_retranslate,
            policy_config=(
                PolicyConfig.from_translate_config(snapshot.translate_config)
                if snapshot is not None
                else None
            ),
            glossary=snapshot.glossary if snapshot is not None else None,
        )

    def _on_preview_retranslate_rows(self, rows: List[int]) -> None:
        if self._document is None or not self._document.subtitles:
            return
        if self._document.translated_count() == 0:
            InfoBar.info(title="提示", content="当前文件还没有译文，请先翻译。", parent=self._window, duration=3000)
            return
        self._on_retranslate_selected(rows)

    def _sync_active_to_manager(self) -> None:
        if self._document is None or not self._document.path:
            return
        active = self._document_manager.active_path
        if active and active == self._document.path:
            self._document_manager.replace(active, self._document)

    def _reset_translations_for_full_run(self, srt_path: str) -> None:
        """整篇重译前清空旧译文，并就地重绘表格。

        「开始翻译」发出去的是整篇（``include_existing=False``），过去它却不动
        文档：旧译文一直留在表格里，被逐批覆盖，整个过程和「继续翻译」看不出
        任何区别。这里让表格立刻回到未翻译状态，用户看到的就是本次真正要做的
        事，也不会再把「已翻译 N 条」当成本轮的进度。

        重绘不走 `_populate_preview`：模型直接读文档，一次整表 dataChanged 就
        够——不 reset 模型（保留选中与滚动位置），也不重算行高（行高恒定）。
       余下的汇总计数本来每批结果都要跑一次，开工时多跑
        这一次的代价可以忽略。
        """
        document = self._document_for(srt_path)
        if document is None or not document.translations:
            return
        cleared = len(document.clear_translations())
        if self._page.preview_model.document is document:
            self._page.preview_model.refresh_all()
            self._update_preview_summary()
        if document is self._document:
            self._sync_active_to_manager()
        else:
            self._document_manager.replace(srt_path, document)
        self._refresh_batch_list_texts()
        self._window._log(f"整篇重译：已清空 {cleared} 条旧译文")

    def _reset_preview_model(self) -> None:
        """清空表格数据源（模型 reset 会一并丢掉选中与滚动位置）。"""
        self._page.preview_model.set_document(None, self._post_process_settings())

    def _clear_preview_ui(self) -> None:
        self._reset_preview_model()
        self._page.set_preview_visible(False)
        self._update_duplicate_skip_hint(0)
        self._page.preview_count_label.setText("")
        self._page.action_export_original.setEnabled(False)
        self._page.action_export_translated.setEnabled(False)
        self._page.btn_translate.setEnabled(False)
        self._page.action_retranslate_selected.setEnabled(False)
        # 还有任务在跑时不清空：顶部进度属于整批，清预览不该把它抹掉。
        if not self._progress.active:
            self._progress.reset()
        if not self._progress.active:
            self._page.progress_bar.setValue(0)
            self._page.progress_label.setText("就绪")

    def _is_real_translation(self, sub_id: int) -> bool:
        return self._document is not None and self._document.is_real_translation(sub_id)

    def _untranslated_ids(self) -> List[int]:
        if self._document is None:
            return []
        return self._document.untranslated_ids()

    def _format_empty_id_list(self, ids, limit: int = 30) -> str:
        ids = sorted(ids)
        if not ids:
            return ""
        shown = ", ".join(str(i) for i in ids[:limit])
        if len(ids) > limit:
            shown += f" …(共 {len(ids)} 条)"
        return shown

    def _build_batch_empty_report(self, limit_files: int = 20) -> str:
        lines: List[str] = []
        for path in self._document_manager.paths():
            doc = self._document_manager.get(path)
            if not doc:
                continue
            ids = doc.empty_translation_ids
            if ids:
                stem = Path(path).stem
                lines.append(f"{stem}: 第 {self._format_empty_id_list(ids)}")
            if len(lines) >= limit_files:
                lines.append("…")
                break
        return "\n".join(lines)

    def _format_translation_update(self, raw_updates: Dict[int, str]) -> Dict[int, str]:
        settings = self._run_post_process_settings()
        formatted: Dict[int, str] = {}
        if self._document is None:
            return formatted
        for sub_id, text in raw_updates.items():
            formatted[sub_id] = self._document.set_translation(sub_id, text, settings)
        return formatted

    def _apply_unseen_translation_results(
        self,
        doc: SubtitleDocument,
        translations: Dict[int, str],
        settings: PostProcessSettings,
        *,
        replace_existing: bool = False,
    ) -> List[int]:
        """Final callbacks are a fallback; batch callbacks normally wrote these already."""
        applied: List[int] = []
        for sub_id, text in translations.items():
            if replace_existing or not doc.is_real_translation(sub_id):
                doc.set_translation(sub_id, text, settings)
                applied.append(sub_id)
        return applied

    def _refresh_preview_rows(self, sub_ids) -> None:
        """只重绘指定的若干行，替代整表刷新。

        模型直接从 SubtitleDocument 取值，这里只需发 dataChanged；行高不重算
        （落定为空文本时占位符是单行，行高由原文列决定，不会变化）。
        模型尚未绑定当前文档时退回整表填充。
        """
        if self._document is None:
            return
        if self._page.preview_model.document is not self._document:
            self._populate_preview()
            return
        if self._document.subtitles:
            self._page.set_preview_visible(True)
        self._page.preview_model.refresh_rows(sub_ids)
        self._update_preview_summary()

    def _on_start(self):
        manager = getattr(self, "_translation_session_manager", None)
        if manager is None or getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        scope = self._page.scope()
        ids = resolve_request_targets(scope, self._translation_active_document_id(), self._workspace_document_views(), include_conflicts=True)
        self._submit_translation_request(TranslationRequest(ids, live_input_policy="all_pending" if scope == "all_pending" else "frozen"))

    def _on_retranslate_current_full(self):
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        document_id = self._translation_active_document_id()
        if document_id and ask("重新翻译", "清除当前字幕的译文并重新翻译整篇？", self._window):
            self._submit_translation_request(TranslationRequest((document_id,), action=ACTION_RETRANSLATE_FULL))

    def _on_retranslate_all_full(self):
        if getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        ids = tuple(v.document_id for v in self._translation_session_manager.list_document_views())
        if ids and ask("重新翻译全部", "清除全部字幕的译文并重新翻译？", self._window):
            self._submit_translation_request(TranslationRequest(ids, action=ACTION_RETRANSLATE_FULL))

    def _submit_translation_request(self, request):
        if not request.document_ids or self._translation_tasks.closing:
            return
        manager = self._translation_session_manager
        if self._translation_tasks.active_task() is not None:
            pending = getattr(self, "_deferred_translation_requests", [])
            if request not in pending:
                pending.append(request)
            self._deferred_translation_requests = pending
            self._window._log("已保留所选字幕请求，当前翻译结束后执行")
            return
        views = {v.document_id: v for v in manager.list_document_views()}
        paths = [views[i].path for i in request.document_ids if i in views]
        if not paths:
            return
        self._translation_request_token += 1
        token = self._translation_request_token
        def current():
            return (not sip.isdeleted(self)
                and token == self._translation_request_token
                and manager is self._translation_session_manager
                and not self._translation_tasks.closing
                and self._translation_tasks.active_task() is None
                and all(i in {v.document_id for v in manager.list_document_views()} for i in request.document_ids))
        def loaded(index=0):
            if not current():
                return
            if index == len(request.document_ids):
                self._on_batch_translate_all(accept_dynamic_inputs=request.live_input_policy == "producer", _request=request)
                return
            document_id = request.document_ids[index]
            view = views.get(document_id)
            if view is None:
                return
            def accept(value):
                if not current():
                    return
                if isinstance(value, Exception):
                    InfoBar.error(title="恢复失败", content=str(value), parent=self._window, duration=-1)
                    return
                manager.check_source_identity_async(document_id, lambda fresh: checked(value, fresh))
            def checked(value, fresh):
                if not current():
                    return
                if isinstance(fresh, Exception):
                    InfoBar.error(title="源字幕检查失败", content=str(fresh), parent=self._window, duration=-1)
                    return
                if manager.document_for_id(document_id) is not value:
                    return
                view = fresh
                if view.source_missing or view.source_changed or view.source_conflict:
                    choice = QMessageBox(self._window)
                    choice.setWindowTitle("源字幕需要确认")
                    choice.setText("源文件缺失或已变化。选择如何处理已保存的工作字幕。")
                    cached = choice.addButton("使用保存字幕", QMessageBox.AcceptRole)
                    reload_button = choice.addButton("重新导入源文件", QMessageBox.DestructiveRole)
                    export = choice.addButton("另存原文", QMessageBox.ActionRole)
                    choice.addButton(QMessageBox.Cancel)
                    choice.exec_()
                    if not current():
                        return
                    if choice.clickedButton() is export:
                        self._export_cached_translation_source(value)
                        return
                    if choice.clickedButton() is reload_button:
                        if not Path(view.path).is_file():
                            return
                        manager.forget_documents((document_id,), delete_checkpoint=False)
                        self._document_manager.remove_paths({view.path})
                        added = self._import_subtitle_paths([view.path], origin="manual", activate=self._document is value)
                        if added:
                            new_id = manager.document_id_for_path(added[0])
                            replaced = tuple(new_id if i == document_id else i for i in request.document_ids)
                            self._submit_translation_request(TranslationRequest(replaced, ACTION_RESUME_MISSING, origin=request.origin, live_input_policy=request.live_input_policy))
                        return
                    if choice.clickedButton() is not cached:
                        return
                    try:
                        manager.allow_saved_working_document(document_id, source_check_token=view.source_check_token)
                    except Exception as error:
                        InfoBar.error(title="源字幕确认已过期", content=str(error), parent=self._window, duration=-1)
                        return
                loaded(index+1)
            try:
                cached = manager.document_for_id(document_id)
            except (KeyError, FileNotFoundError):
                manager.document_for_id_async(document_id, accept)
            else:
                accept(cached)
        loaded()

    def _export_cached_translation_source(self, document):
        if not self._confirm_diagnostics_export([document]):
            return
        path, _ = FileDialog.getSaveFileName(self._window, "另存恢复字幕", "", "SRT 文件 (*.srt)")
        if path:
            write_srt(path, generate_original_srt(document.subtitles))
            if document.translated_count():
                translated_path = Path(path).with_name(Path(path).stem + ".translated.srt")
                write_srt(str(translated_path), generate_translated_srt(document.subtitles, document.translations))

    def _on_stop(self):
        self._stopped = True
        task = self._translation_tasks.active_task()
        if task is None:
            for worker in (
                self._worker,
                self._batch_worker,
                self._retranslate_worker,
            ):
                if worker is None:
                    continue
                request_stop = getattr(worker, "request_stop", None)
                stop = request_stop if callable(request_stop) else getattr(worker, "stop", None)
                if callable(stop):
                    stop()
            return
        if not self._translation_tasks.request_stop(task):
            return
        worker = task.worker
        if worker is None and task.phase is TaskPhase.STOP_REQUESTED:
            self._translation_tasks.finish(task, task.cancel_outcome)
            self._translation_tasks.cleanup(task)
            self._batch_start_pending = False
            self._release_run_snapshot()
            self._render_translation_capabilities()
            return
        request_stop = getattr(worker, "request_stop", None)
        if callable(request_stop):
            request_stop()
        self._window._log("已请求停止，等待当前任务完成...")
        self._render_translation_capabilities()

    def _on_continue_translation(self, *, resume_choice=None):
        self._on_start()

    def _on_retranslate_selected(self, rows=None):
        if self._document is None or getattr(self, "_workspace_pending_document_id", None) is not None:
            return
        rows = rows if isinstance(rows, (list, tuple)) else self._page.preview_table.selected_rows()
        ids = tuple(self._document.subtitles[row].id for row in sorted(set(rows)) if 0 <= row < len(self._document.subtitles))
        manager = getattr(self, "_translation_session_manager", None)
        document_id = manager.document_id_for_path(self._document.path) if manager else None
        if (ids and document_id
                and document_id == self._translation_active_document_id()):
            self._submit_translation_request(TranslationRequest((document_id,), ACTION_RETRANSLATE_ROWS, ids))

    def _on_retranslate_finished(
        self,
        new_translations: dict,
        worker=None,
        run_id: Optional[str] = None,
        document_key: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, document_key):
            return
        task = self._translation_tasks.task_for_worker(worker) if worker else None
        if task is not None and not self._translation_tasks.finish(
            task, TaskOutcome.SUCCEEDED
        ):
            return
        try:
            self._page.progress_label.setText("重新翻译完成")
            self._window._log(f"已更新 {len(new_translations)} 条重新翻译的字幕")
            self._update_duplicate_skip_hint(
                int(getattr(worker, "duplicate_reused_count", 0) or 0)
            )

            document = (
                self._document_manager.get(document_key)
                if document_key
                else self._retranslate_document
            )
            if document is None or document is not self._retranslate_document:
                self._window._log("已忽略属于已删除或已替换文档的重新翻译结果")
                return
            settings = self._run_post_process_settings()
            formatted = {
                sub_id: document.set_translation(sub_id, text, settings)
                for sub_id, text in new_translations.items()
            }
            self._record_translation_source(document)
            if document_key:
                self._document_manager.replace(document_key, document)
            if document is self._document:
                self._page.preview_model.refresh_rows(formatted.keys())
                self._update_preview_summary()
                self._sync_active_to_manager()
            self._update_batch_list()
        except Exception as e:
            logger.exception("[main_window:_on_retranslate_finished] 更新重新翻译结果时出错: %s", e)
            self._window._log(f"错误: 更新重新翻译结果失败: {e}")
        finally:
            self._retranslate_document = None
            if task is None:
                self._release_run_snapshot(self._retranslate_worker)

    def _on_retranslate_error(
        self,
        error: str,
        worker=None,
        run_id: Optional[str] = None,
        document_key: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, document_key):
            return
        task = self._translation_tasks.task_for_worker(worker) if worker else None
        if task is not None and not self._translation_tasks.finish(
            task,
            task.cancel_outcome
            if task.phase is TaskPhase.STOP_REQUESTED
            else TaskOutcome.FAILED,
        ):
            return
        self._retranslate_document = None
        cancelled = task is not None and task.outcome in CANCELLED_OUTCOMES
        self._page.progress_label.setText("重新翻译已停止" if cancelled else "重新翻译失败")
        self._window._log(f"重新翻译失败: {error}")
        if not cancelled:
            InfoBar.error(
                title="重新翻译失败",
                content=f"API 重试耗尽:\n{error}",
                parent=self._window,
                duration=-1,
            )

    def _on_retranslate_worker_finished(self, worker: RetranslateWorker) -> None:
        task = self._translation_tasks.task_for_worker(worker)
        if worker is not self._retranslate_worker and task is None:
            logger.info("忽略已过期重新翻译 worker 的线程结束信号")
            return
        if task is not None:
            self._translation_tasks.cleanup(task, worker)
        if worker is self._retranslate_worker:
            self._retranslate_worker = None
            self._retranslate_document = None
        self._start_deferred_auto_translation()
        self._flush_pending_term_refresh()
        self._release_run_snapshot(worker)
        self._render_translation_capabilities()
        self._start_deferred_translation_request()

    def _on_loaded(
        self,
        worker=None,
        run_id: Optional[str] = None,
        document_key: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, document_key):
            return
        sender = worker or self.sender()
        if isinstance(sender, BatchTranslateWorker):
            return

        subtitles = None
        if sender is not None:
            subtitles = sender.subtitles
        if subtitles is None:
            return
        is_resume = isinstance(sender, SelectedTranslateWorker)
        if is_resume:
            return
        path = document_key or (self._document_manager.active_path or "")
        existing = self._document_for(path)
        if existing is not None and existing.subtitles:
            # 已有内存文档：它才是双层状态的持有者。用 worker 返回的处理后文本
            # 覆盖它会把检测基线一起冲掉。
            self._document = existing
            self._populate_preview()
            return
        # 只有 worker 自己从磁盘解析时才走到这里；此时基线等于磁盘上的原文。
        self._document = SubtitleDocument(path=path, subtitles=list(subtitles))
        self._document.apply_source_rules(self._window._source_rules())
        self._populate_preview()

    def _on_batch(
        self,
        batch_translations: dict,
        run_id: Optional[str] = None,
    ):
        path = None
        if isinstance(batch_translations, tuple) and len(batch_translations) == 2:
            path, batch_translations = batch_translations
        if not self._accept_translation_event(run_id, path):
            return
        batch_translations = unpack_batch_payload(batch_translations)
        document = self._document_manager.get(path) if path else self._document
        if document is None:
            return
        try:
            # 每批结果都用同一份冻结设置落库；运行中改排版不会让前后批次分叉。
            settings = self._run_post_process_settings()
            formatted = {
                sub_id: document.set_translation(sub_id, text, settings)
                for sub_id, text in batch_translations.items()
            }
            self._record_translation_source(document)
            if document is self._document and self._page.preview_model.document is document:
                vbar = self._page.preview_table.verticalScrollBar()
                scroll_pos = vbar.value()
                # 只发 dataChanged：行高与内容无关，写入译文不改变任何行的高度。
                # 这里曾是反馈环的喂料点——每批译文触发一轮行高重算，进而牵动
                # 滚动条与 Stretch 列宽，翻译不停环就不停。
                self._page.preview_model.refresh_rows(formatted.keys())
                self._update_preview_summary()
                vbar.setValue(scroll_pos)
        except Exception as e:
            logger.exception("[main_window:_on_batch] 更新批次结果时出错: %s", e)
            self._window._log(f"错误: 更新批次结果失败: {e}")
        finally:
            if path:
                self._document_manager.replace(path, document)
            else:
                self._sync_active_to_manager()
            # 每批结果落库后刷新列表计数，避免列表停留在第一批的旧数字。
            self._refresh_batch_list_texts()
            if (
                path
                and path == self._document_manager.active_path
                and len(self._document_manager) > 1
            ):
                self._render_batch_progress(path)

    def _update_preview_summary(self):
        if self._document is None:
            self._page.preview_count_label.setText("")
            return
        empty_ids = self._document.empty_translation_ids
        empty_count = len(empty_ids)
        translated_count = self._document.translated_count()
        parts = [f"共 {len(self._document.subtitles)} 条"]
        parts.append(f"已翻译 {translated_count}")
        if empty_count > 0:
            id_list = self._format_empty_id_list(empty_ids)
            parts.append(f"空文本/未译 {empty_count} (第 {id_list})")
        self._page.preview_count_label.setText(" | ".join(parts))

    def _on_finished(
        self,
        translations: dict,
        stopped: bool = False,
        worker=None,
        run_id: Optional[str] = None,
        document_key: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, document_key):
            return
        task = self._translation_tasks.task_for_worker(worker) if worker else None
        result_status = getattr(worker, "result_status", None) if worker else None
        outcome = (
            (task.cancel_outcome if task is not None else TaskOutcome.CANCELLED)
            if stopped
            else TaskOutcome.FAILED
            if result_status in {STATUS_ERROR, STATUS_INCOMPLETE}
            else TaskOutcome.SUCCEEDED
        )
        if task is not None and not self._translation_tasks.finish(task, outcome):
            return
        try:
            is_continue = isinstance(worker or self._worker, SelectedTranslateWorker)

            target_document = (
                self._document_manager.get(document_key)
                if document_key
                else self._document
            )
            if target_document is not None and target_document is not self._document:
                settings = self._run_post_process_settings()
                self._record_translation_source(target_document)
                self._apply_unseen_translation_results(
                    target_document, translations, settings
                )
                target_document.fill_missing_as_empty()
                if document_key:
                    self._document_manager.replace(document_key, target_document)
                run_target = self._single_run_target or len(target_document.subtitles)
                untranslated = len(target_document.untranslated_ids())
                self._progress.settle(
                    self._single_run_path or (document_key or ""),
                    target_count=run_target or None,
                    succeeded_count=max(0, run_target - untranslated),
                    failed_count=0 if stopped else untranslated,
                    cancelled=stopped,
                )
                self._window._log(
                    f"翻译结果已写回后台文档: {Path(document_key or '').name}"
                )
                return

            active_worker = worker or self._worker
            if active_worker and not is_continue and self._document is None:
                subtitles = list(active_worker.subtitles)
                self._document = SubtitleDocument(
                    path=document_key or (self._document_manager.active_path or ""),
                    subtitles=subtitles,
                )

            changed_ids: List[int] = []
            if self._document is not None:
                settings = self._run_post_process_settings()
                self._record_translation_source(self._document)
                changed_ids = self._apply_unseen_translation_results(
                    self._document,
                    translations,
                    settings,
                )
                # 中断/手动停止同样要落定：未翻译行此刻不再是「进行中」，
                # 应当立即以空文本暴露给用户（与批量的 file_done 行为一致）。
                changed_ids += self._document.fill_missing_as_empty()

            real_count = self._document.translated_count() if self._document else 0
            # 未译条数是本次 run 的失败数：续译只针对未译子集，用「本轮目标 -
            # 结束时仍未译」既适用于整篇也适用于续译，不会换分母。
            untranslated = (
                len(self._document.untranslated_ids()) if self._document else 0
            )
            run_target = self._single_run_target
            if run_target is None:
                run_target = len(self._document.subtitles) if self._document else 0
            # 终态由这里宣告：成功才 100%，停止保留真实比例。
            self._progress.settle(
                self._single_run_path,
                target_count=run_target or None,
                succeeded_count=max(0, run_target - untranslated),
                failed_count=0 if stopped else untranslated,
                cancelled=stopped,
            )
            self._sync_progress_bar()
            if self._document and self._document.subtitles:
                self._page.action_export_original.setEnabled(True)
                if real_count > 0:
                    self._page.action_export_translated.setEnabled(True)
                    self._page.action_retranslate_selected.setEnabled(True)
                self._update_preview_summary()
                empty_count = len(self._document.empty_translation_ids)
                # 有未译就不能叫「完成」：终态文案必须让失败一眼可见。
                title = "处理结束（含未译）" if untranslated else "完成"
                self._page.progress_label.setText(
                    f"{title} ({real_count} 条已翻译"
                    + (f"，{empty_count} 条空文本/未译" if empty_count > 0 else "")
                    + ")"
                )
            else:
                self._page.progress_label.setText("完成 (无翻译结果)")
            self._window._log(f"翻译完成: {real_count} 条已翻译")

            # 逐行译文在 _on_batch 里已经渲染过，这里只补落定改动的行，
            # 避免为一次停止把整表重建 + 重算行高（大文件会明显卡顿）。
            self._refresh_preview_rows(changed_ids)

            if stopped:
                self._page.progress_label.setText(
                    f"已停止 (已翻译 {real_count} 条)"
                )
                self._window._log("翻译已停止")
            elif not stopped:
                self._check_untranslated()

            self._on_preview_selection_changed()

            self._sync_active_to_manager()
            active = self._document_manager.active_path
            if active and active in self._document_manager._documents:
                self._update_batch_list()
        except Exception as e:
            logger.exception("[main_window:_on_finished] 处理翻译结果时出错: %s", e)
            self._window._log(f"错误: 处理翻译结果失败: {e}")
            InfoBar.error(title="内部错误", content=f"处理翻译结果时出错:\n{e}", parent=self._window, duration=-1)
        finally:
            # 任务进行中保存的新规则延后到这里统一生效。
            if task is None:
                self._worker = None
                self._flush_pending_term_refresh()
                self._release_run_snapshot()

    def _check_untranslated(self):
        if self._document is None or not self._document.subtitles:
            return
        empty_ids = sorted(self._untranslated_ids())
        if empty_ids:
            id_list = self._format_empty_id_list(empty_ids)
            self._window._log(f"警告: {len(empty_ids)} 条字幕为空/未译（行号: {id_list}）")
            InfoBar.warning(
                title="翻译警告",
                content=f"有 {len(empty_ids)} 条字幕为空或未能翻译，已标记为 {EMPTY_PLACEHOLDER}。\n\n"
                f"行号: {id_list}\n\n"
                "原因：模型返回空文本，或 API 重试耗尽（校验失败/网络错误）。\n"
                "建议：检查网络连接、切换模型或缩小批次大小后，选中这些行点击“继续翻译”或“重新翻译选中”。",
                parent=self._window,
                duration=-1,
            )
            empty_set = set(empty_ids)
            first_untranslated = next(
                (r for r, s in enumerate(self._document.subtitles)
                 if s.id in empty_set),
                None,
            )
            if first_untranslated is not None:
                self._page.preview_table.setCurrentIndex(
                    self._page.preview_model.index(first_untranslated, 0)
                )
                self._page.preview_table.setFocus()

    def _on_error(
        self,
        error: str,
        worker=None,
        run_id: Optional[str] = None,
        document_key: Optional[str] = None,
    ):
        if not self._accept_translation_event(run_id, document_key):
            return
        task = self._translation_tasks.task_for_worker(worker) if worker else None
        if task is not None:
            outcome = (
                task.cancel_outcome
                if task.phase is TaskPhase.STOP_REQUESTED
                else TaskOutcome.FAILED
            )
            if not self._translation_tasks.finish(task, outcome):
                return
        try:
            # 错误也是终态：进度条保留失败发生时的真实比例，并从此拒绝迟到事件。
            if self._single_run_path:
                self._progress.settle(self._single_run_path)
            self._sync_progress_bar()
            cancelled = task is not None and task.outcome in CANCELLED_OUTCOMES
            self._page.progress_label.setText("已停止" if cancelled else "错误")

            if document_key and self._document_manager.get(document_key) is not self._document:
                self._document_manager.set_error(document_key, error)
                self._window._log(f"后台文档翻译失败: {Path(document_key).name} - {error}")
                return

            self._sync_active_to_manager()
            active = self._document_manager.active_path
            if active and active in self._document_manager._documents:
                self._update_batch_list()
                if (self._document is not None
                        and self._document.subtitles
                        and self._document.translated_count() > 0):
                    self._page.action_export_original.setEnabled(True)
                    self._page.action_export_translated.setEnabled(True)

            self._on_preview_selection_changed()
            if not cancelled:
                InfoBar.error(title="翻译错误", content=error, parent=self._window, duration=-1)
            self._window._log(f"错误: {error}")
        except Exception as e:
            logger.exception("[main_window:_on_error] 处理错误时出错: %s", e)
        finally:
            if task is None:
                self._worker = None
                self._release_run_snapshot()

    def _on_translation_worker_finished(self, worker: TranslateWorker) -> None:
        """QThread.finished is the only point that releases worker ownership."""
        task = self._translation_tasks.task_for_worker(worker)
        if task is not None:
            self._translation_tasks.cleanup(task, worker)
        if worker is self._worker:
            self._worker = None
        self._start_deferred_auto_translation()
        self._flush_pending_term_refresh()
        self._release_run_snapshot(worker)
        self._render_translation_capabilities()
        self._start_deferred_translation_request()

    def _populate_preview(self):
        if self._document is None:
            return
        self._page.preview_model.set_document(self._document, self._post_process_settings())
        self._update_preview_summary()
        active_path = self._document_manager.active_path or self._document.path
        path_key = self._document_manager.canonical_path(active_path) or active_path
        self._update_duplicate_skip_hint(
            self._duplicate_reuse_counts.get(path_key, 0)
        )

        self._page.set_preview_visible(True)

    def _on_preview_selection_changed(self):
        self._render_translation_capabilities()

    def _translation_in_flight(self) -> bool:
        if self._translation_tasks.active_task() is not None:
            return True
        return any(
            worker is not None
            and getattr(worker, "isRunning", lambda: False)()
            for worker in (
                self._worker,
                self._batch_worker,
                self._retranslate_worker,
            )
        )

    def _on_preview_translation_edited(self, sub_id: int):
        self._persist_working_document()
        """用户在译文列改完一行：模型已写回文档，这里只同步汇总。"""
        if self._document is None:
            return
        self._update_preview_summary()
        self._sync_active_to_manager()

    def _on_export_original(self):
        if (self._document is None or not self._document.subtitles
                or getattr(self, "_workspace_pending_document_id", None) is not None):
            return
        srt_path = (self._document_manager.active_path or "")
        frozen_document = copy.deepcopy(self._document)
        document_id = self._translation_session_manager.document_id_for_path(srt_path)
        stem = Path(srt_path).stem if srt_path else "output"
        default_output = str(Path(srt_path).parent / f"{stem}.original.srt")

        path, _ = FileDialog.getSaveFileName(
            self._window, "导出原文 SRT", default_output,
            "SRT 文件 (*.srt);;所有文件 (*)",
        )
        if path:
            self._record_export_state(document_id, "pending")
            self._record_export_state(document_id, "writing")
            try:
                content = generate_original_srt(frozen_document.subtitles)
                write_srt(path, content)
            except Exception as error:
                self._record_export_state(document_id, "failed", error_summary=str(error))
                raise
            self._record_export_state(document_id, "succeeded", committed_paths=(path,))
            self._window._log(f"原文已导出: {path}")

    def _on_export_translated(self):
        if (self._document is None or not self._document.subtitles
                or self._document.translated_count() == 0
                or getattr(self, "_workspace_pending_document_id", None) is not None):
            return

        srt_path = (self._document_manager.active_path or "")
        frozen_document = copy.deepcopy(self._document)
        document_id = self._translation_session_manager.document_id_for_path(srt_path)
        self._page.action_export_translated.setEnabled(False)

        def choose_export(stems: Dict[str, str]) -> None:
            try:
                stem = stems.get(srt_path, Path(srt_path).stem) if srt_path else "output"
                default_output = str(Path(srt_path).parent / f"{stem}.srt")
                path, _ = FileDialog.getSaveFileName(
                    self._window, "导出译文 SRT", default_output,
                    "SRT 文件 (*.srt);;所有文件 (*)",
                )
                if not path:
                    return
                if not self._confirm_diagnostics_export([frozen_document]):
                    return
                empty_ids = frozen_document.untranslated_ids()
                if empty_ids:
                    id_list = self._format_empty_id_list(empty_ids)
                    if not ask(
                        "存在空/未译字幕",
                        f"有 {len(empty_ids)} 条字幕为空或未翻译，导出时将写入 {EMPTY_PLACEHOLDER}。\n\n"
                        f"行号: {id_list}\n\n"
                        f"是否继续导出？",
                        self._window,
                    ):
                        return
                content = generate_translated_srt(
                    frozen_document.subtitles, frozen_document.translations
                )
                self._record_export_state(document_id, "pending")
                self._record_export_state(document_id, "writing")
                try:
                    write_srt(path, content)
                except Exception as error:
                    self._record_export_state(document_id, "failed", error_summary=str(error))
                    raise
                self._record_export_state(document_id, "succeeded", committed_paths=(path,))
                self._window._log(f"译文已导出: {path}")
            finally:
                self._render_translation_capabilities()

        def cancel_export() -> None:
            if not self._translation_tasks.closing:
                self._render_translation_capabilities()

        self._request_translated_stems(
            [srt_path], choose_export, cancel_export
        )
