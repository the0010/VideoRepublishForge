from __future__ import annotations

import logging
import shutil
import threading
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, wait

logger = logging.getLogger(__name__)

from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from PyQt5.QtCore import QThread, pyqtSignal as Signal

from core.llm.types import APIConfig, APIError, TranslationStoppedError
from core.bili_recommendations import recommend_video_submission
from core.llm.request_limiter import RequestLimiter
from core.subtitle_checks import (
    DEFAULT_DICTIONARY_IDS,
    CancellationToken,
    CheckConfig,
    SubtitleChecker,
    SubtitleSnapshot,
    build_word_lists,
)
from core.subtitles.model import TranslationInput
from subforge_app.filename_translator import fallback_translation_stem, translate_filename
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.proper_noun_manager import ProperNounManager
from subforge_app.progress_events import (
    PHASE_CANCELLED,
    PHASE_SETTLED,
    TERMINAL_PHASES,
    TranslationProgress,
)
from subforge_app.file_matching import matches_source_stem
from subforge_app.progress_manager import ProgressManager
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.srt_parser import Subtitle, parse_with_diagnostics
from subforge_app.srt_parser import generate_translated_srt, write_srt
from core.terms.prompt_policy import GLOSSARY_MODE_PRE_PROMPT_POST
from subforge_app.translator import BatchConfig, TranslateConfig, Translator


STATUS_SUCCESS = "success"
STATUS_INCOMPLETE = "incomplete"
STATUS_STOPPED = "stopped"
STATUS_ERROR = "error"


def _checkpoint_error_summary(error) -> str:
    """Keep transport response bodies and credentials out of resume metadata."""
    if not error:
        return ""
    kind = type(error).__name__ if isinstance(error, BaseException) else "TranslationError"
    return f"{kind}: 翻译执行失败，请查看本次运行日志或重试未完成字幕"


class _FileExecutor:
    """Keep synchronous per-file continuations independent of HTTP capacity.

    A fixed file pool would strand request slots whenever all its files are
    backing off. Each admitted file therefore owns a thread; only actual HTTP
    requests compete for the run's bounded, FIFO request permits.
    """

    def __init__(self):
        self._threads = []

    def __enter__(self):
        return self

    def submit(self, function, *args):
        future = Future()

        def run():
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = function(*args)
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(result)

        # Reap finished thread objects during long-lived watched-folder runs.
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        thread = threading.Thread(target=run, name="subtitle-file")
        thread.start()
        self._threads.append(thread)
        return future

    def __exit__(self, *exc):
        for thread in self._threads:
            thread.join()


class PackageExportError(RuntimeError):
    """A package export failed and may have left files at moved paths."""

    def __init__(self, error: Exception, moved_paths: Dict[str, str], residual_paths: List[str]):
        super().__init__(str(error))
        self.report = {
            "error": str(error),
            "moved_paths": moved_paths,
            "residual_paths": residual_paths,
        }


def normalize_path(path: str) -> str:
    """Canonical key for per-document state (context, progress, caches)."""
    if not path:
        return path
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


# ``fallback_translation_stem`` 已搬到 ``subforge_app.filename_translator``：无 GUI 的
# REST 服务端也要用它，而导入 ``gui.worker`` 会连带拉起 PyQt5。上面的 import 兼作
# re-export，``gui.main_window`` 与既有测试对 ``gui.worker`` 的引用因此保持可用。


class _ConfigSnapshotMixin:
    """Serve this run's frozen config; never read a live GUI object.

    ``APIConfig``, the glossary and the proper-noun table are all live objects
    the GUI keeps editing. Every worker therefore carries a
    ``TranslationRunSnapshot`` captured on the GUI thread **before** the run
    started; without it, batch 1 and batch 7 of the same file can be translated
    under different settings.

    A caller that still passes the individual live objects gets a snapshot built
    at construction time — which is still on the GUI thread and still before any
    translation work, so the invariant holds either way.
    """

    def _adopt_snapshot(
        self,
        snapshot: Optional[TranslationRunSnapshot],
        api_config: Optional[APIConfig] = None,
        translate_config: Optional[TranslateConfig] = None,
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[ProperNounManager] = None,
    ) -> TranslationRunSnapshot:
        if snapshot is None:
            snapshot = TranslationRunSnapshot.capture(
                api_config=api_config,
                translate_config=translate_config,
                glossary=glossary,
                proper_noun_manager=proper_noun_manager,
            )
        self.snapshot = snapshot
        return snapshot

    # 只读视图：worker 内部一律走这些属性，绝不再持有 GUI 的可变对象。
    @property
    def api_config(self) -> APIConfig:
        return self.snapshot.api_config

    @property
    def translate_config(self) -> TranslateConfig:
        return self.snapshot.translate_config

    @property
    def glossary(self) -> Optional[GlossaryManager]:
        return self.snapshot.glossary

    @property
    def proper_noun_manager(self) -> Optional[ProperNounManager]:
        return self.snapshot.proper_noun_manager

    def _snapshot_api_config(self) -> APIConfig:
        return self.snapshot.api_config

    def _snapshot_translate_config(self) -> TranslateConfig:
        return self.snapshot.translate_config

    def _snapshot_glossary(self) -> Optional[GlossaryManager]:
        return self.snapshot.glossary

    def _snapshot_proper_nouns(self) -> Optional[ProperNounManager]:
        return self.snapshot.proper_noun_manager


def _normalize_paths(paths: List[str]) -> List[str]:
    """Normalize paths so Windows case-insensitive duplicates collapse."""
    seen = set()
    result = []
    for p in paths:
        norm = str(Path(p).resolve()) if p else p
        key = norm.lower() if norm else norm
        if norm not in seen and key not in seen:
            seen.add(norm)
            seen.add(key)
            result.append(norm)
    return result


class FilenameTranslateWorker(QThread):
    """Batch filename pre-translation — the first async step of a run.

    It runs *before* the subtitle workers exist, so it must use the same run
    snapshot they will: a settings edit made while filenames are being
    translated would otherwise land the two halves of one run on different API,
    glossary and term configurations.
    """

    finished_signal = Signal(object)
    error_signal = Signal(str)

    def __init__(
        self,
        tasks: List[Dict[str, Any]],
        api_config: Optional[APIConfig] = None,
        source_lang: str = "",
        target_lang: str = "",
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[ProperNounManager] = None,
        glossary_mode: str = GLOSSARY_MODE_PRE_PROMPT_POST,
        prompt_force_all: bool = False,
        prompt_similarity: float = 0.50,
        prompt_min_matching_chars: int = 5,
        snapshot: Optional[TranslationRunSnapshot] = None,
        proper_noun_prompt_force_all: bool = False,
        proper_noun_prompt_similarity: float = 0.50,
        proper_noun_prompt_min_matching_chars: int = 5,
        video_recommendation_context: Optional[Dict[str, Any]] = None,
    ):
        super().__init__()
        self.tasks = tasks
        if snapshot is None:
            # 没有现成 run snapshot 的调用方（视频标题翻译等独立入口）在这里
            # 就地冻结一份，语义与主流程完全一致。
            snapshot = TranslationRunSnapshot.capture(
                api_config=api_config,
                translate_config=TranslateConfig(
                    source_lang=source_lang,
                    target_lang=target_lang,
                    glossary_mode=glossary_mode,
                    glossary_prompt_force_all=prompt_force_all,
                    glossary_prompt_similarity=prompt_similarity,
                    glossary_prompt_min_matching_chars=prompt_min_matching_chars,
                    proper_noun_prompt_force_all=proper_noun_prompt_force_all,
                    proper_noun_prompt_similarity=proper_noun_prompt_similarity,
                    proper_noun_prompt_min_matching_chars=proper_noun_prompt_min_matching_chars,
                ),
                glossary=glossary,
                proper_noun_manager=proper_noun_manager,
            )
        self.snapshot = snapshot
        config = snapshot.translate_config
        self.api_config = snapshot.api_config
        # 语言由调用方显式指定时以调用方为准（视频标题、批量导出文件名都可能
        # 与当前下拉框不同步）；否则取快照。
        self.source_lang = source_lang or config.source_lang
        self.target_lang = target_lang or config.target_lang
        self.glossary = snapshot.glossary
        self.proper_noun_manager = snapshot.proper_noun_manager
        self.glossary_mode = config.glossary_mode
        self.prompt_force_all = config.glossary_prompt_force_all
        self.prompt_similarity = config.glossary_prompt_similarity
        self.prompt_min_matching_chars = config.glossary_prompt_min_matching_chars
        self.proper_noun_prompt_force_all = config.proper_noun_prompt_force_all
        self.proper_noun_prompt_similarity = config.proper_noun_prompt_similarity
        self.proper_noun_prompt_min_matching_chars = (
            config.proper_noun_prompt_min_matching_chars
        )
        self.video_recommendation_context = (
            dict(video_recommendation_context)
            if video_recommendation_context is not None
            else None
        )
        self._stop_requested = threading.Event()
        self._client_lock = threading.Lock()
        self._active_client = None

    def request_stop(self) -> None:
        self._stop_requested.set()
        with self._client_lock:
            client = self._active_client
        if client is not None:
            client.cancel()

    def stop(self) -> None:
        self.request_stop()

    def run(self):
        try:
            results = {}
            for task in self.tasks:
                if self._stop_requested.is_set():
                    break
                path = task.get("path", "")
                stem = task.get("stem", "")
                cache_key = task.get("cache_key", path)
                if task.get("title_mode"):
                    context = self.video_recommendation_context or {}
                    results[cache_key] = recommend_video_submission(
                        self.api_config,
                        title=stem,
                        description=str(context.get("description", "") or ""),
                        source_lang=self.source_lang,
                        target_lang=self.target_lang,
                        categories=context.get("categories", ()),
                        groups=context.get("groups", ()),
                        include_title=bool(context.get("include_title", True)),
                        include_category=bool(context.get("include_category", False)),
                        include_tags=bool(context.get("include_tags", False)),
                        compact_prompt=bool(context.get("compact_prompt", True)),
                        glossary=self.glossary,
                        proper_noun_manager=self.proper_noun_manager,
                        glossary_mode=self.glossary_mode,
                        prompt_force_all=self.prompt_force_all,
                        prompt_similarity=self.prompt_similarity,
                        prompt_min_matching_chars=self.prompt_min_matching_chars,
                        proper_noun_prompt_force_all=self.proper_noun_prompt_force_all,
                        proper_noun_prompt_similarity=self.proper_noun_prompt_similarity,
                        proper_noun_prompt_min_matching_chars=(
                            self.proper_noun_prompt_min_matching_chars
                        ),
                        stop_checker=self._stop_requested.is_set,
                        client_callback=self._set_active_client,
                    )
                else:
                    translated = translate_filename(
                        stem=stem,
                        source_lang=self.source_lang,
                        target_lang=self.target_lang,
                        api_config=self.api_config,
                        glossary=self.glossary,
                        proper_noun_manager=self.proper_noun_manager,
                        glossary_mode=self.glossary_mode,
                        prompt_force_all=self.prompt_force_all,
                        prompt_similarity=self.prompt_similarity,
                        prompt_min_matching_chars=self.prompt_min_matching_chars,
                        proper_noun_prompt_force_all=self.proper_noun_prompt_force_all,
                        proper_noun_prompt_similarity=self.proper_noun_prompt_similarity,
                        proper_noun_prompt_min_matching_chars=(
                            self.proper_noun_prompt_min_matching_chars
                        ),
                        max_total_calls=2,
                        stop_requested=self._stop_requested.is_set,
                        client_callback=self._set_active_client,
                        **({"title_mode": True} if task.get("title_mode") else {}),
                    )
                    # Keep the failure explicit: substituting the source stem here
                    # would later compose into "<stem>_<stem>".
                    results[cache_key] = translated or None
                if self._stop_requested.is_set():
                    break
            self.finished_signal.emit(results)
        except APIError as e:
            logger.warning("[worker:FilenameTranslateWorker] 文件名翻译失败: %s", e)
            self.error_signal.emit(str(e))
        except Exception as e:
            logger.exception("[worker:FilenameTranslateWorker] 文件名翻译失败: %s", e)
            self.error_signal.emit(str(e))

    def _set_active_client(self, client) -> None:
        with self._client_lock:
            self._active_client = client
        if client is not None and self._stop_requested.is_set():
            client.cancel()


class _FileTranslateMixin:
    """Per-file translation logic shared by single and batch workers.

    Yields nothing directly; populates translator state and invokes the
    supplied callbacks. Lives as a mixin so both QThread subclasses can
    reuse the exact same code path.
    """

    def _translate_one_file(
        self,
        task_input: TranslationInput,
        api_config: APIConfig,
        translate_config: TranslateConfig,
        glossary: Optional[GlossaryManager],
        proper_noun_manager: Optional[ProperNounManager],
        file_index: Optional[int] = None,
        file_total: Optional[int] = None,
        progress: Optional[ProgressManager] = None,
    ) -> Dict[str, Any]:
        """Translate a single file and return a result dict.

        ``task_input`` is a frozen in-memory snapshot: merges, deletes and the
        glossary's pre-translation replacement are not written back to the SRT,
        so re-parsing the file here would silently translate stale text. Only a
        task whose snapshot is empty falls back to reading from disk.

        ``file_index`` / ``file_total`` are only used to prefix log lines
        when running inside a batch worker. Returns a dict with the same
        shape as ``BatchTranslateWorker`` results so the GUI can store it
        uniformly.
        """
        prefix = ""
        if file_index is not None and file_total is not None:
            prefix = f"[{file_index}/{file_total}] "

        srt_path = task_input.path
        log = self.log_signal.emit
        emit_progress = getattr(self, "progress_signal", None)
        emit_batch = getattr(self, "batch_signal", None)
        emit_loaded = getattr(self, "loaded_signal", None)

        if getattr(self, "_stop_requested", threading.Event()).is_set():
            return {
                "path": srt_path,
                "subtitles": list(task_input.subtitles),
                "translations": {},
                "error": None,
                "stopped": True,
                "status": STATUS_STOPPED,
                "missing_ids": list(task_input.selected_ids or ()),
            }

        log(f"{prefix}加载中: {srt_path}")
        diagnostics = []
        subtitles: List[Subtitle] = list(task_input.subtitles)
        detect_texts = dict(task_input.detect_texts)
        if not subtitles:
            # 只有完全没有内存快照的调用方（例如直接给路径的旧入口）才读磁盘。
            subtitles, diagnostics = parse_with_diagnostics(srt_path)
            detect_texts = {s.id: s.text for s in subtitles}
            if diagnostics:
                log(
                    f"{prefix}警告: SRT 有 {len(diagnostics)} 处结构问题，"
                    f"这些行不会出现在译文中"
                )
        if hasattr(self, "subtitles"):
            self.subtitles = subtitles
        if not subtitles:
            log(f"{prefix}未找到字幕: {Path(srt_path).name}")
            return {
                "path": srt_path,
                "subtitles": [],
                "translations": {},
                "error": "文件中未找到字幕。",
                "status": STATUS_ERROR,
                "missing_ids": [],
                "diagnostics": diagnostics,
            }

        if emit_loaded is not None:
            try:
                emit_loaded.emit()
            except Exception:
                pass

        log(f"{prefix}已加载 {len(subtitles)} 条字幕")

        selected_ids = (
            list(task_input.selected_ids) if task_input.selected_ids is not None else None
        )
        existing_translations = dict(task_input.existing_translations)
        replace_existing = selected_ids is None and not existing_translations
        translate_count = len(selected_ids) if selected_ids is not None else len(subtitles)
        log(f"{prefix}将翻译 {translate_count} 条字幕")

        if progress is None:
            progress = ProgressManager()
        logger.info(
            "[worker:_translate_one_file] %s | 字幕 %s 条 | 已有译文 %s 条",
            Path(srt_path).name, len(subtitles), len(existing_translations or {}),
        )

        # 日志只用于展示：批次序号、总数和成败一律来自 Translator 的结构化事件。
        def on_log(msg: str):
            if prefix and not msg.startswith("["):
                log(f"{prefix}{msg}")
            else:
                log(msg)

        run_id = getattr(self, "run_id", "")
        sequence = [0]
        terminal_forwarded = [False]

        def emit_progress_event(event: TranslationProgress) -> None:
            """补上本 worker 的任务归属与单任务递增序号后转发。

            ``sequence`` 是这个文件自己的计数器：批量下多个文件并发翻译，
            GUI 只有靠它才能丢弃某个文件的乱序/迟到事件。
            """
            if emit_progress is None:
                return
            if terminal_forwarded[0]:
                return
            sequence[0] += 1
            try:
                emit_progress.emit(event.stamp(run_id, srt_path, sequence[0]))
                if event.phase in TERMINAL_PHASES:
                    terminal_forwarded[0] = True
            except Exception:
                pass

        def emit_terminal(phase: str) -> None:
            """发出唯一的终态事件，计数取 Translator 的真实落定快照。

            取消时绝不能把未处理的字幕算成已落定——那会让进度条从 40% 跳到 100%。
            """
            # 自定义/旧版 translator 可能没有结构化进度；终态事件仍然要发，
            # 只是没有计数可带——它照样承担「此后拒绝迟到事件」的职责。
            snapshot_of = getattr(translator, "progress_snapshot", None)
            snapshot = snapshot_of() if callable(snapshot_of) else TranslationProgress()
            if snapshot.phase in TERMINAL_PHASES:
                return
            emit_progress_event(dataclass_replace(snapshot, phase=phase))

        translator: Optional[Translator] = None

        def on_batch(b_trans: dict):
            if emit_batch is not None:
                try:
                    # 批量翻译必须带来源路径，GUI 不能依赖可变的当前文档。
                    payload = (srt_path, b_trans) if getattr(self, "_is_batch_worker", False) else b_trans
                    emit_batch.emit(payload)
                except Exception:
                    pass

        request_limiter = getattr(self, "_request_limiter", None)
        checkpoint_sink = getattr(self, "checkpoint_sinks", {}).get(normalize_path(srt_path))
        operation_binding = getattr(self, "operation_bindings", {}).get(normalize_path(srt_path))
        translator = Translator(
            api_config=api_config,
            translate_config=translate_config,
            glossary=glossary,
            proper_noun_manager=proper_noun_manager,
            progress=progress,
            log_callback=on_log,
            batch_callback=on_batch,
            existing_translations=existing_translations,
            detect_texts=detect_texts,
            progress_callback=emit_progress_event,
            request_limiter=(
                request_limiter.for_owner(srt_path) if request_limiter is not None else None
            ),
            **({"checkpoint_sink": checkpoint_sink, "operation_binding": operation_binding}
               if checkpoint_sink is not None else {}),
        )

        def finish_checkpoint(status, missing_ids, error=""):
            if checkpoint_sink is not None:
                try:
                    checkpoint_sink.finish_operation(operation_binding, status=status,
                        missing_ids=missing_ids, error_summary=_checkpoint_error_summary(error),
                        pause_reason="user_pause" if status == STATUS_STOPPED else "")
                except Exception as save_error:
                    return save_error
                getattr(self, "_checkpoint_finished", set()).add(normalize_path(srt_path))
            return None

        register = getattr(self, "_register_translator", None)
        unregister = getattr(self, "_unregister_translator", None)
        if register:
            register(srt_path, translator)
        else:
            self._current_translator = translator
            if self._stop_requested.is_set():
                translator.stop()
        log(f"{prefix}开始翻译 {translate_count} 条字幕...")
        try:
            translations = translator.translate(subtitles, selected_ids=selected_ids)
        except TranslationStoppedError:
            log(f"{prefix}翻译被用户中止")
            partial = dict(getattr(translator, "committed_translations", {}))
            missing = sorted((set(selected_ids) if selected_ids is not None else
                              {subtitle.id for subtitle in subtitles}) - set(partial))
            checkpoint_error = finish_checkpoint(STATUS_STOPPED, missing)
            emit_terminal(PHASE_CANCELLED)
            return {
                "path": srt_path,
                "subtitles": subtitles,
                "translations": partial,
                "error": str(checkpoint_error) if checkpoint_error else None,
                "stopped": True,
                "status": STATUS_ERROR if checkpoint_error else STATUS_STOPPED,
                "missing_ids": missing,
                "progress": progress,
                "diagnostics": diagnostics,
            }
        except Exception as e:
            log(f"{prefix}翻译异常: {e}")
            fatal = bool(getattr(e, "fatal", False))
            partial = dict(getattr(translator, "committed_translations", {}))
            missing = sorted((set(selected_ids) if selected_ids is not None else
                              {subtitle.id for subtitle in subtitles}) - set(partial))
            save_error = finish_checkpoint(STATUS_ERROR, missing, e)
            if save_error is not None:
                e = save_error
            # 出错也是终态，但保留真实落定比例：不能伪装成 100%。
            emit_terminal(PHASE_SETTLED)
            return {
                "path": srt_path,
                "subtitles": subtitles,
                "translations": partial,
                "error": str(e),
                "fatal": fatal,
                "status": STATUS_ERROR,
                "missing_ids": missing,
                "progress": progress,
                "diagnostics": diagnostics,
            }

        finally:
            if unregister:
                unregister(srt_path, translator)
        stopped = bool(getattr(translator, "_stop_flag", False))
        target_ids = set(selected_ids) if selected_ids is not None else {
            subtitle.id for subtitle in subtitles
        }
        # A target ID only counts as done when it carries real text; an empty
        # string from the model is a failure, not a translation.
        missing_ids = sorted(
            sub_id for sub_id in target_ids
            if not str(translations.get(sub_id, "") or "").strip()
        )
        checkpoint_error = finish_checkpoint(STATUS_STOPPED if stopped else
                          STATUS_INCOMPLETE if missing_ids else STATUS_SUCCESS, missing_ids)
        emit_terminal(PHASE_CANCELLED if stopped else PHASE_SETTLED)
        if checkpoint_error:
            status = STATUS_ERROR
        elif stopped:
            log(f"{prefix}翻译被用户中止")
            status = STATUS_STOPPED
        elif missing_ids:
            log(f"{prefix}警告: {len(missing_ids)} 条字幕未能翻译（重试耗尽或校验失败）")
            status = STATUS_INCOMPLETE
        else:
            status = STATUS_SUCCESS

        return {
            "path": srt_path,
            "subtitles": subtitles,
            "translations": translations,
            "error": str(checkpoint_error) if checkpoint_error else None,
            "stopped": stopped,
            "status": status,
            "missing_ids": missing_ids,
            "replace_existing": replace_existing,
            "progress": progress,
            "diagnostics": diagnostics,
        }


class TranslateWorker(QThread, _FileTranslateMixin, _ConfigSnapshotMixin):
    log_signal = Signal(str)
    # 单个 ``TranslationProgress``；不再是可以被日志伪造的 (current, total)。
    progress_signal = Signal(object)
    finished_signal = Signal(object, bool)
    error_signal = Signal(str)
    batch_signal = Signal(object)
    loaded_signal = Signal()

    def __init__(
        self,
        task_input: TranslationInput,
        api_config: Optional[APIConfig] = None,
        translate_config: Optional[TranslateConfig] = None,
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[ProperNounManager] = None,
        snapshot: Optional[TranslationRunSnapshot] = None,
        checkpoint_sinks: Optional[Dict[str, Any]] = None,
        operation_bindings: Optional[Dict[str, Any]] = None,
    ):
        super().__init__()
        # 冻结的语义配置：从这里开始，本次运行不再看 GUI 的任何可变对象。
        self._adopt_snapshot(
            snapshot, api_config, translate_config, glossary, proper_noun_manager
        )
        # 本次运行的唯一标识：run A 结束后 run B 翻译同一路径时，GUI 靠它
        # 拒绝 A 的迟到进度事件。快照自带 run_id，两者必须是同一个值。
        self.run_id = self.snapshot.run_id
        # 冻结的内存快照：worker 启动后对规则和字幕的修改都不影响本次任务。
        self.task_input = task_input
        self.checkpoint_sinks = {normalize_path(key): value for key, value in (checkpoint_sinks or {}).items()}
        self.operation_bindings = {normalize_path(key): value for key, value in (operation_bindings or {}).items()}
        self.srt_path = task_input.path
        self._current_translator: Optional[Translator] = None
        self._stop_requested = threading.Event()
        self.subtitles: List[Subtitle] = []
        self.result_status: Optional[str] = None
        self.missing_ids: List[int] = []

    def request_stop(self):
        self._stop_requested.set()
        if self._current_translator:
            self._current_translator.stop()

    def stop(self):
        self.request_stop()

    def run(self):
        try:
            if self.task_input.selected_ids is not None:
                logger.info(
                    "[worker:TranslateWorker] 开始翻译选中字幕 | 文件: %s | 选中: %s 条",
                    self.srt_path,
                    len(self.task_input.selected_ids),
                )
            else:
                logger.info("[worker:TranslateWorker] 开始翻译线程 | 文件: %s", self.srt_path)
            # Snapshot every mutable input once so the whole file is translated
            # under one consistent configuration.
            result = self._translate_one_file(
                self.task_input,
                self._snapshot_api_config(),
                self._snapshot_translate_config(),
                self._snapshot_glossary(),
                self._snapshot_proper_nouns(),
            )
            self.subtitles = result.get("subtitles") or []
            self.result_status = result.get("status")
            self.missing_ids = list(result.get("missing_ids") or [])

            if result.get("error"):
                self.error_signal.emit(result["error"])
                return

            translations = result["translations"]
            stopped = result.get("stopped", False)

            logger.info(
                "[worker:TranslateWorker] 翻译返回 | 译文: %s 条 | stopped=%s",
                len(translations),
                stopped,
            )
            if translations and not stopped and self.task_input.selected_ids is None:
                self.log_signal.emit("翻译完成")

            self.finished_signal.emit(translations, stopped)

        except Exception as e:
            logger.exception("[worker:TranslateWorker] 异常: %s", e)
            self.error_signal.emit(str(e))


class SelectedTranslateWorker(TranslateWorker):
    """翻译用户选中的字幕子集；与整篇翻译共用同一份输入契约。"""


class BatchTranslateWorker(QThread, _FileTranslateMixin, _ConfigSnapshotMixin):
    log_signal = Signal(str)
    # 单个 ``TranslationProgress``（自带 path），与单文件 worker 同一契约。
    progress_signal = Signal(object)
    batch_signal = Signal(object)
    loaded_signal = Signal()
    file_start_signal = Signal(str)
    # (path, translations, error, result) — ``result`` carries the explicit
    # status and missing_ids so the GUI never has to infer completeness.
    file_done_signal = Signal(str, object, str, object)
    finished_signal = Signal(object, bool)
    error_signal = Signal(str)

    def __init__(
        self,
        srt_paths: List[str],
        api_config: Optional[APIConfig] = None,
        translate_config: Optional[TranslateConfig] = None,
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[ProperNounManager] = None,
        progress_cache: Optional[Dict[str, ProgressManager]] = None,
        task_inputs: Optional[Dict[str, TranslationInput]] = None,
        max_workers: Optional[int] = None,
        accept_dynamic_inputs: bool = False,
        accept_live_inputs: bool = False,
        snapshot: Optional[TranslationRunSnapshot] = None,
        checkpoint_sinks: Optional[Dict[str, Any]] = None,
        operation_bindings: Optional[Dict[str, Any]] = None,
    ):
        super().__init__()
        self._adopt_snapshot(
            snapshot, api_config, translate_config, glossary, proper_noun_manager
        )
        # 见 TranslateWorker.run_id：整批共用一个 run，任务之间靠 path 区分。
        self.run_id = self.snapshot.run_id
        self.srt_paths = _normalize_paths(list(srt_paths))
        self.checkpoint_sinks = {normalize_path(key): value for key, value in (checkpoint_sinks or {}).items()}
        self.operation_bindings = {normalize_path(key): value for key, value in (operation_bindings or {}).items()}
        self._paused_paths: set[str] = set()
        self._paused_pending_paths = deque()
        self._checkpoint_finished: set[str] = set()
        # 每个文件自己的冻结内存快照，键为规范化路径。缺失的文件才回退到读磁盘。
        self.task_inputs: Dict[str, TranslationInput] = {
            normalize_path(path): value
            for path, value in (task_inputs or {}).items()
            if value is not None
        }
        self._cancel_requested = False
        self._is_batch_worker = True
        # 并发数同属冻结配置：运行途中拖动线程数只影响下一批。
        if max_workers is None:
            max_workers = self.snapshot.max_workers
        self.max_workers = max(1, min(16, max_workers))
        self._request_limiter = RequestLimiter(self.max_workers)
        self._translator_lock = threading.Lock()
        self._queue_condition = threading.Condition(self._translator_lock)
        self._active_translators: Dict[str, Translator] = {}
        self._futures = set()
        self._future_paths = {}
        self._pending_paths = deque(self.srt_paths)
        self._known_paths = {p.lower() for p in self.srt_paths}
        self._allow_dynamic_inputs = accept_dynamic_inputs
        # Ordinary batches may accept files while they still have active work,
        # but unlike a producer-backed dynamic worker they do not wait forever
        # after the queue drains.
        self._allow_live_inputs = accept_live_inputs or accept_dynamic_inputs
        self._accepting_live_inputs = False
        self._dynamic_inputs_closed = False
        self._is_running = False
        self._has_finished = False
        self._waiting_for_dynamic_inputs_logged = False
        self._submitted_count = 0
        self.progress_cache: Dict[str, ProgressManager] = progress_cache or {}
        self.failed_paths: List[str] = []
        self.incomplete_paths: List[str] = []
        self.file_results: Dict[str, Dict[str, Any]] = {}

    def request_stop(self):
        with self._queue_condition:
            if self._cancel_requested:
                return
            self._cancel_requested = True
            self._accepting_live_inputs = False
            translators = list(self._active_translators.values())
            futures = list(self._futures)
            self._queue_condition.notify_all()
        self._request_limiter.stop()
        for translator in translators:
            translator.stop()
        for future in futures:
            future.cancel()

    def stop(self):
        self.request_stop()

    def request_pause_paths(self, paths) -> None:
        """Pause only the given files; other owners retain request admission."""
        normalized = {normalize_path(path) for path in paths}
        with self._queue_condition:
            self._paused_paths.update(normalized)
            pending = deque()
            for path in self._pending_paths:
                if normalize_path(path) in normalized:
                    self._paused_pending_paths.append(path)
                else:
                    pending.append(path)
            self._pending_paths = pending
            translators = [value for path, value in self._active_translators.items()
                           if normalize_path(path) in normalized]
            futures = [future for future, path in self._future_paths.items()
                       if normalize_path(path) in normalized]
            self._queue_condition.notify_all()
        for translator in translators:
            translator.stop()
        for future in futures:
            future.cancel()

    def add_inputs(self, inputs: Sequence[TranslationInput], *,
                   operation_bindings=None, checkpoint_sinks=None) -> int:
        """Queue files that joined mid-run, each with its own frozen snapshot.

        Snapshot registration and enqueueing happen under one lock: a worker
        thread must never be able to pick a path up between the two and fall
        back to re-parsing the file from disk.
        """
        frozen = [
            value for value in (inputs or ())
            if value is not None and getattr(value, "path", "")
        ]
        if not frozen:
            return 0
        added = 0
        new_sinks = {normalize_path(key): value for key, value in (checkpoint_sinks or {}).items()}
        new_bindings = {normalize_path(key): value for key, value in (operation_bindings or {}).items()}
        with self._queue_condition:
            if not self._accepts_live_inputs_locked():
                return 0
            by_path = {
                normalize_path(value.path): value for value in frozen
            }
            for path in _normalize_paths([value.path for value in frozen]):
                key = path.lower()
                if key in self._known_paths:
                    continue
                task_input = by_path.get(normalize_path(path))
                if task_input is None:
                    continue
                if self.checkpoint_sinks and (path not in new_sinks or path not in new_bindings):
                    raise ValueError("durable input requires a prepared binding and checkpoint sink")
                if path in new_sinks:
                    self.checkpoint_sinks[path] = new_sinks[path]
                    self.operation_bindings[path] = new_bindings[path]
                self.task_inputs[normalize_path(path)] = task_input
                self._known_paths.add(key)
                self.srt_paths.append(path)
                self._pending_paths.append(path)
                added += 1
            self._note_added_inputs_locked(added)
        return added

    def can_prioritize_input(self, path: str) -> bool:
        """Whether a queued file or its next HTTP request can move ahead."""
        normalized = normalize_path(path)
        with self._queue_condition:
            return bool(
                self._accepts_live_inputs_locked()
                and (
                    normalized in self._pending_paths
                    or self._request_limiter.can_prioritize(normalized)
                )
            )

    def prioritize_input(self, task_input: TranslationInput) -> bool:
        """Prioritize pending work without changing an active file's snapshot."""
        if task_input is None or not task_input.path:
            return False
        path = normalize_path(task_input.path)
        with self._queue_condition:
            if not self._accepts_live_inputs_locked():
                return False
            if path not in self._pending_paths:
                # A file can now be admitted while its API request is queued.
                # Keep the Start button's existing priority action useful.
                return self._request_limiter.prioritize(path)
            self._pending_paths.remove(path)
            self._pending_paths.appendleft(path)
            self.task_inputs[path] = (
                task_input
                if task_input.path == path
                else dataclass_replace(task_input, path=path)
            )
            self._queue_condition.notify_all()
        return True

    def add_paths(self, paths: List[str]) -> int:
        """Append newly produced SRT files while this worker is running.

        Paths without a registered ``TranslationInput`` are rejected outright:
        silently reading them back from disk would translate stale text for any
        document the GUI has merged, deleted or field-replaced in memory. Use
        :meth:`add_inputs`, or register the snapshot with
        :meth:`set_task_input` first.
        """
        added = 0
        with self._queue_condition:
            if not self._accepts_live_inputs_locked():
                return 0
            for path in _normalize_paths(list(paths)):
                key = path.lower()
                if key in self._known_paths:
                    continue
                if normalize_path(path) not in self.task_inputs:
                    logger.warning(
                        "[pipeline] 拒绝入队缺少冻结快照的文件: %s", path
                    )
                    continue
                self._known_paths.add(key)
                self.srt_paths.append(path)
                self._pending_paths.append(path)
                added += 1
            self._note_added_inputs_locked(added)
        return added

    def _accepts_live_inputs_locked(self) -> bool:
        """调用方必须已持有 ``_queue_condition``。"""
        return not (
            not self._allow_live_inputs
            or not self._accepting_live_inputs
            or self._dynamic_inputs_closed
            or not self._is_running
            or self._has_finished
            or self._cancel_requested
        )

    def _note_added_inputs_locked(self, added: int) -> None:
        if not added:
            return
        self._waiting_for_dynamic_inputs_logged = False
        logger.info(
            "[pipeline] added %d SRT(s) to the existing dynamic translation queue",
            added,
        )
        self._queue_condition.notify_all()

    def close_dynamic_inputs(self) -> None:
        """Signal that a streaming transcription batch will add no more files."""
        with self._queue_condition:
            if self._dynamic_inputs_closed:
                return
            self._dynamic_inputs_closed = True
            logger.info("[pipeline] dynamic translation inputs closed")
            self._queue_condition.notify_all()

    def _task_input_for(self, path: str) -> TranslationInput:
        """This document's own frozen snapshot; never a neighbour's.

        Every queued path is registered with a snapshot before it becomes
        visible to the scheduler, so a miss here means a producer bypassed
        ``add_inputs``/``set_task_input``. The empty input that results is read
        from disk — correct only for a file the GUI never edited in memory.
        """
        stored = self.task_inputs.get(normalize_path(path))
        if stored is None:
            logger.warning(
                "[pipeline] 队列中的文件没有冻结快照，将回退到磁盘解析: %s", path
            )
            return TranslationInput(path=path)
        # 快照里的 path 可能是导入时的原始写法；统一成队列里的规范路径。
        return stored if stored.path == path else dataclass_replace(stored, path=path)

    def set_task_input(self, task_input: TranslationInput) -> None:
        """Register a snapshot for a dynamically queued file.

        Must be called before the path is enqueued; ``add_inputs`` does both
        atomically and should be preferred.
        """
        if task_input is not None and task_input.path:
            with self._queue_condition:
                self.task_inputs[normalize_path(task_input.path)] = task_input

    @staticmethod
    def _infer_status(result: Dict[str, Any]) -> str:
        if result.get("error"):
            return STATUS_ERROR
        if result.get("stopped"):
            return STATUS_STOPPED
        if result.get("missing_ids"):
            return STATUS_INCOMPLETE
        return STATUS_SUCCESS

    def _register_translator(self, path: str, translator: Translator) -> None:
        with self._translator_lock:
            if self._cancel_requested or normalize_path(path) in self._paused_paths:
                translator.stop()
            self._active_translators[path] = translator

    def _unregister_translator(self, path: str, translator: Translator) -> None:
        with self._translator_lock:
            if self._active_translators.get(path) is translator:
                self._active_translators.pop(path, None)

    def _abort_active_work(self) -> None:
        """Stop submitted work after the batch scheduler itself fails."""
        with self._queue_condition:
            self._accepting_live_inputs = False
            translators = list(self._active_translators.values())
            futures = list(self._futures)
            self._queue_condition.notify_all()
        self._request_limiter.stop()
        for translator in translators:
            translator.stop()
        for future in futures:
            future.cancel()

    def _record_file_result(
        self,
        path: str,
        result: Dict[str, Any],
        results: Dict[str, dict],
    ) -> None:
        if path in results:
            return
        normalized = normalize_path(path)
        if result.get("stopped") and not result.get("missing_ids"):
            task = self.task_inputs.get(normalized)
            if task is not None:
                targets = set(task.operation_target_ids or (item.id for item in task.subtitles))
                progress = self.progress_cache.get(normalized)
                committed = progress.get_all_translations() if progress is not None else {}
                result["missing_ids"] = sorted(targets - set(committed))
                result["translations"] = {**task.existing_translations, **committed,
                                          **result.get("translations", {})}
        sink = self.checkpoint_sinks.get(normalized)
        if sink is not None and normalized not in self._checkpoint_finished:
            try:
                sink.finish_operation(self.operation_bindings[normalized],
                    status=result.get("status") or self._infer_status(result),
                    missing_ids=result.get("missing_ids", ()),
                    error_summary=_checkpoint_error_summary(result.get("error")),
                    pause_reason="user_pause" if result.get("stopped") else "")
                self._checkpoint_finished.add(normalized)
            except Exception as error:
                result["error"] = str(error)
                result["status"] = STATUS_ERROR

        translations = result.get("translations", {})
        status = result.get("status") or self._infer_status(result)
        result["status"] = status
        missing_ids = list(result.get("missing_ids") or [])
        results[path] = result
        self.file_results[path] = result

        # 只有所有目标 ID 都拿到真实译文，才丢弃这个文件的进度。
        # 未完成的文件必须保留进度，下一轮才能续译而不是重头再来。
        if status == STATUS_SUCCESS:
            self.progress_cache.pop(path, None)
        elif status == STATUS_ERROR:
            self.failed_paths.append(path)
        elif status == STATUS_INCOMPLETE:
            self.incomplete_paths.append(path)

        self.file_done_signal.emit(
            path, translations, result.get("error") or "", result
        )

        if result.get("error"):
            self.log_signal.emit(f"错误: {Path(path).name} 翻译失败: {result['error']}")
        elif status == STATUS_INCOMPLETE:
            self.log_signal.emit(
                f"未完成: {Path(path).name}（{len(missing_ids)} 条未译，"
                f"已保留进度，可再次翻译续接）"
            )
        elif status == STATUS_STOPPED:
            self.log_signal.emit(f"已中止: {Path(path).name}（已保留进度）")
        else:
            self.log_signal.emit(f"完成文件: {Path(path).name} ({len(translations)} 条)")

    def run(self):
        results: Dict[str, dict] = {}
        try:
            with self._queue_condition:
                self._is_running = True
                self._accepting_live_inputs = True
            logger.info(
                f"[worker:BatchTranslateWorker] 开始批量翻译 | 共 {len(self.srt_paths)} 个文件"
                f" | API 请求并发上限 {self.max_workers}"
            )
            total = len(self.srt_paths)
            if self._allow_dynamic_inputs:
                logger.info("[pipeline] dynamic translation worker started")

            # 整批共用点击那一刻冻结的配置：动态加入的文件也走这一份。
            api_config = self.snapshot.api_config
            translate_config = self.snapshot.translate_config
            glossary = self.snapshot.glossary
            proper_nouns = self.snapshot.proper_noun_manager

            def translate_file(i: int, path: str) -> dict:
                with self._queue_condition:
                    stopped = self._cancel_requested or normalize_path(path) in self._paused_paths
                if stopped:
                    return {
                        "path": path,
                        "subtitles": [],
                        "translations": {},
                        "stopped": True,
                        "status": STATUS_STOPPED,
                        "missing_ids": [],
                    }
                try:
                    current_total = max(total, len(self.srt_paths), i)
                    self.log_signal.emit(f"处理文件 {i}/{current_total}: {Path(path).name}")
                    self.file_start_signal.emit(path)
                    progress = self.progress_cache.setdefault(path, ProgressManager())
                    return self._translate_one_file(
                        self._task_input_for(path),
                        api_config, translate_config, glossary, proper_nouns,
                        i, current_total,
                        progress=progress,
                    )
                except Exception as e:
                    logger.exception("[worker:BatchTranslateWorker] 文件异常: %s", path)
                    return {
                        "path": path,
                        "subtitles": [],
                        "translations": {},
                        "error": str(e),
                        "status": STATUS_ERROR,
                        "missing_ids": [],
                    }

            with _FileExecutor() as executor:
                def submit_available() -> None:
                    while (
                        not self._cancel_requested
                        and self._pending_paths
                    ):
                        path = self._pending_paths.popleft()
                        self._submitted_count += 1
                        future = executor.submit(
                            translate_file,
                            self._submitted_count,
                            path,
                        )
                        self._futures.add(future)
                        self._future_paths[future] = path

                while True:
                    try:
                        with self._queue_condition:
                            paused_pending = tuple(self._paused_pending_paths)
                            self._paused_pending_paths.clear()
                        for path in paused_pending:
                            self._record_file_result(path, {
                                "path": path, "subtitles": [], "translations": {},
                                "stopped": True, "status": STATUS_STOPPED, "missing_ids": [],
                            }, results)
                        with self._queue_condition:
                            submit_available()
                            futures = list(self._futures)
                            if not futures:
                                if self._cancel_requested:
                                    break
                                if self._pending_paths:
                                    continue
                                if self._allow_dynamic_inputs and not self._dynamic_inputs_closed:
                                    if not self._waiting_for_dynamic_inputs_logged:
                                        logger.info(
                                            "[pipeline] translation queue drained; waiting for next watched-folder SRT"
                                        )
                                        self._waiting_for_dynamic_inputs_logged = True
                                    self._queue_condition.wait(timeout=0.25)
                                    continue
                                # Atomically stop accepting ordinary live imports
                                # before deciding that a drained batch can exit.
                                self._accepting_live_inputs = False
                                break
                    except Exception:
                        # Abort outside the queue lock: translators unregister
                        # under the same lock while their threads wind down.
                        self._abort_active_work()
                        raise

                    try:
                        done, _ = wait(
                            futures,
                            timeout=0.25,
                            return_when=FIRST_COMPLETED,
                        )
                    except Exception:
                        self._abort_active_work()
                        raise
                    if not done:
                        continue

                    for future in done:
                        path = self._future_paths[future]
                        if future.cancelled():
                            result = {
                                "path": path,
                                "subtitles": [],
                                "translations": {},
                                "error": None,
                                "stopped": True,
                                "status": STATUS_STOPPED,
                                "missing_ids": [],
                            }
                        else:
                            result = future.result()
                        try:
                            self._record_file_result(path, result, results)
                        except Exception:
                            self._abort_active_work()
                            raise
                        with self._queue_condition:
                            self._futures.discard(future)
                            self._future_paths.pop(future, None)

            logger.info(
                f"[worker:BatchTranslateWorker] 批量翻译结束 | 结果文件数: {len(results)} | "
                f"stopped={self._cancel_requested}"
            )
            if self._allow_dynamic_inputs:
                logger.info("[pipeline] dynamic translation queue drained; worker exiting")
            self.finished_signal.emit(results, self._cancel_requested)

        except Exception as e:
            logger.exception(f"[worker:BatchTranslateWorker] 异常: {e}")
            with self._queue_condition:
                outstanding = [
                    (future, self._future_paths.get(future))
                    for future in self._futures
                ]
                self._futures.clear()
                self._future_paths.clear()
            for future, path in outstanding:
                if not path or path in results:
                    continue
                if future.cancelled():
                    result = {
                        "path": path,
                        "subtitles": [],
                        "translations": {},
                        "error": None if self._cancel_requested else str(e),
                        "stopped": self._cancel_requested,
                        "status": STATUS_STOPPED if self._cancel_requested else STATUS_ERROR,
                        "missing_ids": [],
                    }
                elif future.done():
                    try:
                        result = future.result()
                    except Exception as file_error:
                        result = {
                            "path": path,
                            "subtitles": [],
                            "translations": {},
                            "error": str(file_error),
                            "status": STATUS_ERROR,
                            "missing_ids": [],
                        }
                else:
                    future.cancel()
                    result = {
                        "path": path,
                        "subtitles": [],
                        "translations": {},
                        "error": str(e),
                        "status": STATUS_ERROR,
                        "missing_ids": [],
                    }
                try:
                    self._record_file_result(path, result, results)
                except Exception:
                    logger.exception(
                        "[worker:BatchTranslateWorker] 无法记录异常终态: %s", path
                    )
            self.error_signal.emit(str(e))
        finally:
            with self._queue_condition:
                self._is_running = False
                self._accepting_live_inputs = False
                self._has_finished = True
                self._queue_condition.notify_all()


class BatchExportWorker(QThread):
    """Serializes file-name allocation while keeping SRT writes off the GUI thread."""
    _output_lock = threading.Lock()
    file_done_signal = Signal(str, str, object)
    file_error_signal = Signal(str, str)
    file_failure_signal = Signal(str, object)
    finished_signal = Signal(int)

    def __init__(self, tasks: List[Dict[str, Any]]):
        super().__init__()
        self.tasks = tasks

    @staticmethod
    def _unique_path(target: Path) -> Path:
        if not target.exists():
            return target
        for i in range(1, 10000):
            candidate = target.with_name(f"{target.stem} - 副本（{i}）{target.suffix}")
            if not candidate.exists():
                return candidate
        raise RuntimeError("无法生成唯一导出文件名")

    @staticmethod
    def _path_key(path: Path | str) -> str:
        return str(Path(path).resolve()).lower()

    @staticmethod
    def _output_stem(task: Dict[str, Any]) -> str:
        source_stem = task.get("source_stem") or Path(task["path"]).stem
        output_stem = task.get("stem") or source_stem
        if output_stem.casefold() == source_stem.casefold():
            return fallback_translation_stem(source_stem)
        return output_stem

    def _package_export(self, task: Dict[str, Any]) -> tuple[Path, Dict[str, str]]:
        output_dir = Path(task["output_dir"])
        source_path = Path(task["path"])
        source_key = self._path_key(source_path)
        source_stem = task.get("source_stem") or source_path.stem
        package_dir = output_dir / source_stem
        if package_dir.exists() and not package_dir.is_dir():
            raise RuntimeError(f"打包目录已被同名文件占用：{package_dir}")
        package_dir.mkdir(parents=True, exist_ok=True)

        protected_paths = {
            self._path_key(path)
            for path in task.get("protected_paths", [])
        }
        files_to_move = []
        for candidate in output_dir.iterdir():
            if not candidate.is_file() or not matches_source_stem(candidate.name, source_stem):
                continue
            candidate_key = self._path_key(candidate)
            # Other queued SRT files must remain available to their own export task.
            if candidate_key in protected_paths and candidate_key != source_key:
                continue
            files_to_move.append(candidate)

        moved_paths: Dict[str, str] = {}
        moved_pairs: list[tuple[Path, Path]] = []

        def move_file(candidate: Path) -> None:
            original = candidate.resolve()
            target = self._unique_path(package_dir / candidate.name)
            # Record the intended pair before moving. Some filesystem wrappers
            # can raise after the rename has happened; rollback still needs to
            # discover and report that new location.
            moved_pairs.append((original, target))
            shutil.move(str(original), str(target))
            moved_paths[str(original)] = str(target)

        source_files = [p for p in files_to_move if self._path_key(p) == source_key]
        output = self._unique_path(package_dir / f"{self._output_stem(task)}.srt")
        temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
        try:
            write_srt(
                str(temporary),
                generate_translated_srt(task["subtitles"], task["translations"]),
            )
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)

        try:
            for candidate in files_to_move:
                if self._path_key(candidate) != source_key:
                    move_file(candidate)
            for candidate in source_files:
                move_file(candidate)
        except Exception as error:
            for original, target in reversed(moved_pairs):
                try:
                    if target.exists() and not original.exists():
                        shutil.move(str(target), str(original))
                except Exception:
                    logger.exception("[worker:BatchExportWorker] 回滚移动失败: %s", original)
            try:
                output.unlink(missing_ok=True)
            except Exception:
                logger.exception("[worker:BatchExportWorker] 回滚删除译文失败: %s", output)
            residual_moves = {
                str(original): str(target.resolve())
                for original, target in moved_pairs
                if target.exists() and not original.exists()
            }
            residual_paths = list(residual_moves.values())
            if output.exists():
                residual_paths.append(str(output.resolve()))
            raise PackageExportError(
                error,
                residual_moves,
                residual_paths,
            ) from error
        return output, moved_paths

    def run(self):
        exported = 0
        for task in self.tasks:
            path = task["path"]
            try:
                # Automatic exports use separate workers, so allocation and writing
                # must be one critical section across all of them.
                with self._output_lock:
                    if task.get("package_export"):
                        output, moved_paths = self._package_export(task)
                    else:
                        output = self._unique_path(
                            Path(task["output_dir"]) / f"{self._output_stem(task)}.srt"
                        )
                        write_srt(str(output), generate_translated_srt(task["subtitles"], task["translations"]))
                        moved_paths = {}
                exported += 1
                self.file_done_signal.emit(path, str(output), moved_paths)
            except Exception as e:
                logger.exception("[worker:BatchExportWorker] 导出失败: %s", path)
                report = e.report if isinstance(e, PackageExportError) else str(e)
                self.file_error_signal.emit(path, str(e))
                self.file_failure_signal.emit(path, report)
        self.finished_signal.emit(exported)


class SubtitleCheckWorker(QThread):
    """本地「检查字幕与人名」worker。

    完全离线：不检查 API 配置、不访问网络。词典在任务开始时加载并冻结，
    检查途中用户改专有名词表不影响本次结果。
    """

    log_signal = Signal(str)
    finished_signal = Signal(object)
    error_signal = Signal(str)

    def __init__(
        self,
        snapshot: SubtitleSnapshot,
        token: int = 0,
        project_names: Optional[List[str]] = None,
        check_config: Optional[CheckConfig] = None,
        word_lists=None,
        dictionary_ids: Optional[Sequence[str]] = None,
    ):
        super().__init__()
        # 内存预览的冻结快照：优先于磁盘 SRT，合并/删除和字段替换前处理
        # 都还没写回文件。
        self.snapshot = snapshot
        self.project_names = list(project_names or [])
        self.check_config = check_config or CheckConfig()
        # 启用哪几套 Hunspell 在任务开始时冻结；用户在检查途中改设置不该
        # 让这一次的结果建立在半新半旧的词层上。
        self.dictionary_ids = tuple(dictionary_ids or DEFAULT_DICTIONARY_IDS)
        self._word_lists = word_lists
        self._cancellation = CancellationToken()
        # 发起请求的 path 加一个 generation token：结果落地时活动文档可能已经
        # 换了，过期结果绝不能写到当时恰好选中的那个文档上。
        self.token = token

    def run(self):
        try:
            logger.info(
                "[worker:SubtitleCheckWorker] 开始本地检查 | 文件: %s | cue=%s | token=%s",
                Path(self.snapshot.document_key).name,
                self.snapshot.cue_count,
                self.token,
            )
            if not self.snapshot.cues:
                self.error_signal.emit("未找到字幕。")
                return

            self.log_signal.emit("正在加载本地英语词典...")
            word_lists = self._word_lists
            if word_lists is None:
                word_lists = build_word_lists(
                    project_names=self.project_names,
                    check_spelling=self.check_config.check_spelling,
                    dictionary_ids=self.dictionary_ids,
                    cancellation=self._cancellation,
                )
            if self._cancellation.cancelled:
                logger.info("[worker:SubtitleCheckWorker] 加载词典期间已取消")
                self.log_signal.emit("字幕检查已取消。")
                return
            for diagnostic in word_lists.diagnostics:
                self.log_signal.emit(f"词典提示: {diagnostic.message}")

            self.log_signal.emit(f"正在检查 {self.snapshot.cue_count} 条字幕...")
            report = SubtitleChecker(word_lists).check(
                self.snapshot, self.check_config, self._cancellation
            )
            if report.cancelled:
                logger.info("[worker:SubtitleCheckWorker] 已取消")
                self.log_signal.emit("字幕检查已取消。")
                return

            logger.info("[worker:SubtitleCheckWorker] 检查完成 | %s", report.counts)
            self.finished_signal.emit(
                {
                    "path": self.snapshot.document_key,
                    "token": self.token,
                    "report": report,
                    "word_lists": word_lists,
                    "document_digest": self.snapshot.document_digest,
                }
            )
        except Exception as e:
            logger.exception("[worker:SubtitleCheckWorker] 异常: %s", e)
            self.error_signal.emit(str(e))

    def stop(self):
        self._cancellation.cancel()


class RetranslateWorker(QThread, _ConfigSnapshotMixin):
    log_signal = Signal(str)
    finished_signal = Signal(object)
    error_signal = Signal(str)

    def __init__(
        self,
        all_subtitles: List[Subtitle],
        current_translations: Dict[int, str],
        selected_ids: List[int],
        api_config: Optional[APIConfig] = None,
        translate_config: Optional[TranslateConfig] = None,
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[Any] = None,
        detect_texts: Optional[Dict[int, str]] = None,
        snapshot: Optional[TranslationRunSnapshot] = None,
    ):
        super().__init__()
        self._adopt_snapshot(
            snapshot, api_config, translate_config, glossary, proper_noun_manager
        )
        self.all_subtitles = all_subtitles
        self.current_translations = current_translations
        self.selected_ids = selected_ids
        # 处理前原文；提示词相似度检测扫描它，而不是已经替换过的字幕文本。
        self.detect_texts = dict(detect_texts or {})
        self._stop_requested = threading.Event()
        self._current_translator: Optional[Translator] = None
        self.duplicate_reused_count = 0

    def request_stop(self) -> None:
        self._stop_requested.set()
        if self._current_translator is not None:
            self._current_translator.stop()

    def stop(self) -> None:
        self.request_stop()

    def run(self):
        try:
            if self._stop_requested.is_set():
                self.error_signal.emit("重新翻译已取消")
                return
            self.log_signal.emit(f"重新翻译 {len(self.selected_ids)} 条字幕...")
            translator = Translator(
                api_config=self._snapshot_api_config(),
                translate_config=self._snapshot_translate_config(),
                glossary=self._snapshot_glossary(),
                proper_noun_manager=self._snapshot_proper_nouns(),
                detect_texts=self.detect_texts,
                log_callback=self.log_signal.emit,
            )
            self._current_translator = translator
            if self._stop_requested.is_set():
                translator.stop()
            result = translator.retranslate_selected(
                self.all_subtitles,
                self.current_translations,
                self.selected_ids,
            )
            self.duplicate_reused_count = len(
                getattr(translator, "_duplicate_reused_ids", set())
            )
            if result is None:
                self.error_signal.emit("重新翻译失败（API 重试耗尽）")
            else:
                self.log_signal.emit(f"重新翻译完成: {len(result)} 条")
                self.finished_signal.emit(result)
        except Exception as e:
            logger.exception("[worker:RetranslateWorker] 异常: %s", e)
            self.error_signal.emit(str(e))
        finally:
            self._current_translator = None
