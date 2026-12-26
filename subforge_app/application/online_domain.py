"""Online-video domain of the WinUI host.

Reuses the product's own pieces instead of re-implementing them:

* ``gui.online_video_queue.DownloadQueueManager`` / ``DownloadWorker`` depend only on
  ``QtCore`` (``QObject``/``QThread``/``QTimer``), so the QCoreApplication host drives the
  same scheduler, pause/suspend/cancel semantics and progress estimator the Qt page uses;
* ``media_source`` supplies parsing (``YtDlpParser``), downloads (``DownloadService``),
  authentication (``AuthService``/``CookieSentinel``/``PotProviderManager``), the format
  selector, the partial-download registry and the task store;
* persistence is the product's ``DownloadTaskStore`` (``local_data/online_video/tasks.json``)
  in the same format, so a restart (or the Qt front end) restores the same queue.

Threads other than the host thread never change domain state: parse workers put results in
a queue that :meth:`OnlineDomain.tick` applies; the queue manager's own signals are delivered
on the host thread by the QCoreApplication event loop.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.redaction import redact_text
from subforge_app.frontend_bridge.protocol import ProtocolError

from .handoff import notice_fields
from .routing import DomainRegistration

logger = logging.getLogger(__name__)

MAX_PARSE_RESULTS = 40
MAX_URLS_PER_CALL = 20
MAX_BATCH_TASK_IDS = 200  # C-H05: one task command may name this many tasks
MAX_TASKS_IN_SNAPSHOT = 20
TASK_PAGE_BYTE_BUDGET = 128 * 1024
SNAPSHOT_INTERVAL_SECONDS = 0.4
PERSIST_INTERVAL_SECONDS = 0.5
SHUTDOWN_WAIT_MS = 5000
INSTALL_HINT = "请在左侧“组件”页安装 yt-dlp / FFmpeg。"
AUTH_SOURCES = ("none", "file", "edge", "chrome", "chromium", "brave", "opera", "opera_gx",
                "vivaldi", "arc", "firefox", "librewolf")
STATE_LABELS = {"queued": "排队中", "running": "下载中", "paused": "已暂停", "suspended": "已停止（可续传）",
                "completed": "已完成", "failed": "失败", "cancelled": "已取消"}
SANDBOX_KEEPING = ("suspended", "failed")
TASK_FILTERS = ("all", "running", "queued", "paused", "completed", "failed", "cancelled")
TASK_SORTS = ("added", "title", "state")
MAX_QUERY_CHARS = 200
MAX_PARTIAL_ENTRIES = 50
PARTIALS_REFRESH_SECONDS = 5.0
BOOL_OPTIONS = frozenset({
    "auto_translate_subtitles", "download_thumbnail", "embed_metadata", "normalize_online_subtitles",
    "auto_switch_to_result_page", "auth_auto_refresh", "auth_refresh_before_parse", "cookie_cleaning_enabled",
    "pot_provider_enabled",
})
TASK_STATE_TEXT = {"queued": "等待中", "running": "下载中", "paused": "已暂停", "suspended": "已停止并保留进度",
                   "completed": "已完成", "failed": "失败", "cancelled": "已取消"}


#: Wire names of the recovery actions a failed parse or download offers (C-H04). ``cancel`` is not one: leaving is always possible.
_RECOVERY_WIRE = {"retry_without_cookies": "retry_without_cookies", "refresh_cookies": "refresh_cookies", "reparse_media": "reparse"}


def recovery_actions_of(error: object, *, uses_cookies: bool) -> list[str]:
    """The recovery actions of a classified media error, as wire names, in the product's order. An action that cannot
    help is left out: "retry without cookies" only when cookies were used."""
    actions = getattr(error, "recovery_actions", ())
    names: list[str] = []
    for action in actions:
        wire = _RECOVERY_WIRE.get(getattr(action, "value", str(action)))
        if wire is None or wire in names:
            continue
        if wire == "retry_without_cookies" and not uses_cookies:
            continue
        names.append(wire)
    return names


def error_kind_of(error: object) -> str:
    code = getattr(error, "code", None)
    return str(getattr(code, "value", code) or "")


def _matches_state_filter(state: str, state_filter: str) -> bool:
    """Same grouping as the Qt page's status filter (paused includes stopped-but-resumable)."""
    if state_filter == "all":
        return True
    if state_filter == "paused":
        return state in {"paused", "suspended"}
    return state == state_filter


def default_output_dir() -> str:
    return str(Path.home() / "Downloads" / "LinguaForge")


def _safe(text: object, limit: int = 500, *, extra: tuple[str, ...] = ()) -> str:
    return redact_text(str(text), extra_secrets=extra)[:limit]


@dataclass
class OnlineServices:
    """The yt-dlp side of one settings generation (replaced only while idle)."""

    settings: Any
    parser: Any
    download_service: Any
    auth_service: Any
    pot_manager: Any

    def close(self) -> None:
        try:
            self.download_service.close()
        except Exception:
            logger.exception("关闭下载服务失败")


def build_services(settings: Any, app_root: Path | None = None) -> OnlineServices:
    """The real service graph, wired exactly like ``OnlineVideoPage._apply_services``."""
    from media_source.auth.auth_service import AuthService
    from media_source.auth.cookie_sentinel import CookieSentinel
    from media_source.auth.pot_manager import PotProviderManager
    from media_source.download_service import DownloadService
    from media_source.media_validator import MediaValidator
    from media_source.yt_dlp_parser import YtDlpParser
    from media_source.yt_dlp_runner import YtDlpRunner

    root = app_root or Path(__file__).resolve().parents[2]
    sentinel = CookieSentinel(root)
    auth = AuthService(settings, sentinel)
    runner = YtDlpRunner(settings, root)
    pot = PotProviderManager(settings, root)
    parser = YtDlpParser(runner, auth_service=auth, pot_manager=pot)
    download = DownloadService(runner, auth, MediaValidator(runner), pot)
    return OnlineServices(settings, parser, download, auth, pot)


@dataclass
class ParseResult:
    result_id: str
    url: str
    use_cookies: bool = True
    state: str = "waiting"  # waiting | parsing | success | failed | cancelled
    media: Any = None
    error: str = ""
    retry_task_id: str = ""  # a restored/failed task waiting for this re-parse
    refresh_first: bool = False  # O04: refresh the managed cookie before parsing this link
    thumbnail_state: str = "idle"
    thumbnail_data: str = ""
    error_kind: str = ""  # C-H04: the classified failure (media_source ErrorCode) ...
    recovery_actions: tuple[str, ...] = ()  # ... and what the user may try, as wire names


class OnlineDomain:
    def __init__(
        self,
        *,
        settings: Any,
        accepts_tasks: Callable[[], bool],
        translation_handoff: Any = None,
        speech_handoff: Any = None,
        submission_handoff: Any = None,
        services_factory: Callable[[Any], OnlineServices] = build_services,
        task_store: Any = None,
        partials: Any = None,
        queue_factory: Callable[..., Any] | None = None,
        output_dir: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        thumbnail_loader: Callable[..., str] | None = None,
    ) -> None:
        from gui.online_video_queue import DownloadQueueManager
        from media_source.download_task_store import DownloadTaskStore
        from media_source.partial_registry import PartialDownloadRegistry
        from media_source.settings import settings_from_mapping

        self._settings = settings
        self._accepts_tasks = accepts_tasks
        self._translation = translation_handoff
        self._speech = speech_handoff
        self._submission = submission_handoff
        self._services_factory = services_factory
        self._settings_from_mapping = settings_from_mapping
        self._clock = clock
        self._thumbnail_loader = thumbnail_loader
        self._thumbnail_jobs: dict[str, threading.Event] = {}
        self._store = task_store if task_store is not None else DownloadTaskStore()
        self._partials = partials if partials is not None else PartialDownloadRegistry(Path(__file__).resolve().parents[2])
        online_settings = self._current_settings()
        self._output_dir = output_dir or online_settings.output_dir or default_output_dir()
        self._task_offset = 0
        self._task_filter = "all"
        self._task_query = ""
        self._task_sort = "added"
        self._navigated_this_drain = False
        self._partials_cache: dict[str, Any] = {"count": 0, "bytes": 0, "text": "", "prior_count": 0,
                                               "orphan_count": 0, "orphan_bytes": 0, "entries": []}
        self._partials_dirty = True
        self._partials_checked = -1e9
        self.services: OnlineServices | None = None
        self._pending_settings: Any = None
        self._services_error = ""
        self.queue = (queue_factory or DownloadQueueManager)(max_concurrent=online_settings.max_concurrent_downloads)
        self.queue.task_added.connect(self._task_changed)
        self.queue.task_updated.connect(self._task_changed)
        self.queue.task_removed.connect(self._task_removed)
        self.queue.task_completed.connect(self._task_completed)
        self.queue.task_failed.connect(self._task_failed)
        self.queue.queue_drained.connect(self._queue_drained)
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._results: dict[str, ParseResult] = {}
        self._result_order: list[str] = []
        self._parse_pending: deque[str] = deque()
        self._parse_active: str | None = None
        self._parse_cancel: threading.Event | None = None
        self._parse_generation = 0
        self._auth_thread: threading.Thread | None = None
        self._auth_note = ""
        self._auth_cache: dict[str, Any] | None = None
        self._pending_events: list[dict[str, Any]] = []
        self._revision = 0
        self._dirty = False
        self._force = False
        self._last_emit = -1e9
        self._persist_due = False
        self._last_persist = -1e9
        self._loading = False
        self._rendered_states: dict[str, str] = {}
        self._notice = ""
        self._closed = False
        self._shutdown_requested = False
        self._apply_services(online_settings)
        self._dirty = self._force = False  # the bootstrap snapshot is the first state the front end sees

    # ---- settings / services ---------------------------------------------------------------
    def _current_settings(self) -> Any:
        return self._settings_from_mapping(self._settings.group("online_video"))

    def _apply_services(self, settings: Any) -> None:
        self._auth_cache = None
        old = self.services
        try:
            self.services = self._services_factory(settings)
            self._services_error = ""
        except Exception as error:
            logger.exception("在线视频服务初始化失败")
            self.services = None
            self._services_error = _safe(error, 300)
        if old is not None:
            old.close()
        self._mark(force=True)

    def _busy_for_rebuild(self) -> bool:
        return (self.queue.has_active() or self._parse_active is not None or bool(self._parse_pending)
                or (self._auth_thread is not None and self._auth_thread.is_alive()))

    def _rebuild_when_idle(self) -> None:
        settings = self._current_settings()
        self.queue.set_max_concurrent(settings.max_concurrent_downloads)
        if self._busy_for_rebuild():
            self._pending_settings = settings
            self._notice = "设置已保存，当前任务收尾后自动生效。"
        else:
            self._pending_settings = None
            self._apply_services(settings)
            self._notice = ""

    def _services(self) -> OnlineServices:
        if self.services is None:
            raise ProtocolError("services_unavailable", f"在线视频组件不可用：{self._services_error or '初始化失败'}。{INSTALL_HINT}",
                                actions=("open_settings",))
        return self.services

    # ---- registration ----------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "online.state": self.state,
            "online.task_page": self.task_page,
            "online.parse": self.parse,
            "online.cancel_parse": self.cancel_parse,
            "online.result": self.result,
            "online.thumbnail": self.thumbnail,
            "online.remove_result": self.remove_result,
            "online.enqueue": self.enqueue,
            "online.pause": lambda p: self._task_command(p, "pause"),
            "online.resume": lambda p: self._task_command(p, "resume"),
            "online.suspend": lambda p: self._task_command(p, "suspend"),
            "online.cancel": lambda p: self._task_command(p, "cancel"),
            "online.retry": self.retry,
            "online.remove": self.remove,
            "online.pause_all": lambda p: self._bulk("pause_all"),
            "online.resume_all": lambda p: self._bulk("resume_all"),
            "online.remove_finished": lambda p: self._bulk("remove_finished"),
            "online.import_subtitle": self.import_subtitle,
            "online.queue_media": self.queue_media,
            "online.set_options": self.set_options,
            "online.set_auth": self.set_auth,
            "online.refresh_cookies": self.refresh_cookies,
            "online.import_cookie_file": self.import_cookie_file,
            "online.clear_partials": self.clear_partials,
            "online.estimate": self.estimate,
            "online.task_details": self.task_details,
            "online.reparse": self.reparse,
            "online.partials": self.partials,
        }
        return DomainRegistration(
            name="online",
            prefixes=("online.",),
            methods=methods,
            side_effect_methods=frozenset(set(methods) - {"online.state", "online.result", "online.estimate",
                                                          "online.task_details", "online.partials"}),
            tick=self.tick,
            bootstrap=self.bootstrap,
            stop=self.stop,
            save=self.save,
            close=self.close,
            busy=lambda: self.queue.has_active() or self._parse_active is not None,
        )

    def bootstrap(self) -> dict[str, Any]:
        return {"snapshot": self._snapshot()}

    def state(self, payload: dict | None = None) -> dict[str, Any]:
        return self._snapshot()

    def task_page(self, payload: dict) -> dict[str, Any]:
        offset = payload.get("offset")
        if type(offset) is not int or offset < 0:
            raise ProtocolError("invalid_argument", "任务页游标无效。")
        state_filter = payload.get("state_filter", self._task_filter)
        sort = payload.get("sort", self._task_sort)
        query = payload.get("query", self._task_query)
        if state_filter not in TASK_FILTERS or sort not in TASK_SORTS:
            raise ProtocolError("invalid_argument", "任务筛选或排序方式无效。")
        if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS or any(ord(c) < 32 for c in query):
            raise ProtocolError("invalid_argument", "搜索文字无效或过长。")
        self._task_filter, self._task_sort, self._task_query = state_filter, sort, query.strip()
        self._task_offset = offset
        return self._snapshot()

    def _visible_tasks(self, tasks: list[Any]) -> list[Any]:
        """O08: the queue narrowed by the status filter and the search text, then ordered."""
        query = self._task_query.casefold()
        visible = []
        for task in tasks:
            if not _matches_state_filter(task.effective_state.value, self._task_filter):
                continue
            if query and query not in " ".join((task.media.title, task.filename, task.media.source_url)).casefold():
                continue
            visible.append(task)
        if self._task_sort == "title":
            visible.sort(key=lambda task: (task.media.title or task.filename).casefold())
        elif self._task_sort == "state":
            visible.sort(key=lambda task: (task.effective_state.value, task.media.title.casefold()))
        return visible

    # ---- restore / save --------------------------------------------------------------------
    def restore(self) -> None:
        """Rebuild the queue from ``tasks.json``; unfinished tasks come back suspended."""
        services = self.services
        if services is None:
            return
        records = self._store.load()
        self._loading = True
        try:
            restored = self.queue.restore_tasks(services.download_service, records)
        finally:
            self._loading = False
        if self._store.notice:
            self._notice = self._store.notice
        elif restored:
            self._notice = f"已恢复 {len(restored)} 项下载任务；未完成任务均已停止，点击“继续”后才会下载。"
        if records:
            self._persist()
        self._mark(force=True)

    def _persist(self) -> None:
        if self._loading:
            return
        from gui.online_video_queue import serialize_download_task

        try:
            self._store.save([serialize_download_task(task) for task in self.queue.tasks()])
            self._persist_due = False
            self._last_persist = self._clock()
        except OSError as error:
            self._notice = f"下载任务记录未能保存：{_safe(error, 200)}"
            self._persist_due = False
            raise

    def save(self) -> None:
        self._persist()

    # ---- queue signal handlers (host thread) -----------------------------------------------
    def _mark(self, force: bool = False) -> None:
        self._dirty = True
        self._force = self._force or force
        self._revision += 1
        if force:
            self._partials_dirty = True

    def _task_changed(self, task_id: str) -> None:
        if self._loading:
            return
        self._persist_due = True
        task = self.queue.task(task_id)
        if task is not None:
            state = task.effective_state.value
            if state != self._rendered_states.get(task_id):
                self._rendered_states[task_id] = state
                self._mark(force=True)
                if state in SANDBOX_KEEPING:
                    self._record_partials(task)
                return
        self._mark()

    def _task_removed(self, task_id: str) -> None:
        self._rendered_states.pop(task_id, None)
        self._persist_due = True
        self._mark(force=True)

    def _task_failed(self, task_id: str, error: object) -> None:
        self._task_changed(task_id)

    def _queue_drained(self) -> None:
        pending = self._pending_settings
        if pending is not None and not self._busy_for_rebuild():
            self._pending_settings = None
            self._apply_services(pending)
            self._notice = "当前任务已结束，新的在线视频设置已生效。"
        self._navigated_this_drain = False
        self._mark(force=True)

    def _record_partials(self, task: Any) -> None:
        try:
            self._partials.record(task.sandbox, output_dir=task.output_dir, filename=task.filename,
                                  source_url=task.media.source_url, title=task.media.title)
        except Exception:
            logger.exception("记录断点缓存失败")

    def _task_completed(self, task_id: str, result: Any) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        try:
            self._persist()  # the committed result before any hand-off can fail
        except OSError:
            pass
        try:
            self._partials.forget(task.sandbox)
        except Exception:
            logger.exception("清理断点缓存记录失败")
        from gui.online_video_queue import DownloadTaskState

        if not result.success:
            task.handoff_note = "下载未完成。"
        elif task.effective_state is DownloadTaskState.COMPLETED:
            task.handoff_note = self._hand_off(task, result)
        self._rendered_states[task_id] = task.effective_state.value
        self._persist_due = True
        self._mark(force=True)

    def _emit_notice(self, task: Any, message: str, kind: str, accepted: bool, started: bool, navigate: str) -> None:
        """One ``online.notice`` event; ``navigate`` names the page the front end should open (O06)."""
        target = ""
        if navigate and accepted and self._current_settings().auto_switch_to_result_page and not self._navigated_this_drain:
            self._navigated_this_drain = True  # at most one automatic page switch per queue drain
            target = navigate
        # C-H06: where the result is (a refusal points at this page, whose task row keeps the reason), and whether an
        # automatic translation started (it uses the translation API). A started Qwen alignment is local work.
        page = "online" if not accepted else "speech" if kind == "media" or navigate == "speech" else "translation"
        self._pending_events.append({"event": "online.notice", "payload": {
            "task_id": task.task_id, "title": task.media.title, "message": message, "kind": kind,
            "imported": accepted, "started": started, "navigate": target,
            **notice_fields(event="online.notice", key=f"{task.task_id}:{kind}", imported=accepted, page=page,
                            cost=accepted and started and page == "translation")}})

    def _hand_off(self, task: Any, result: Any) -> str:
        """Same routing as the Qt page: subtitles to translation, media to the speech queue."""
        settings = self._current_settings()
        selection = task.selection
        subtitle_only = selection.subtitle_only
        subtitle_path = result.output_path if subtitle_only else result.subtitle_path
        note = ""
        if not subtitle_only and self._submission is not None and result.output_path:
            try:  # the downloaded video becomes a candidate in the submission list
                self._submission.register_media(
                    result.output_path, url=task.media.source_url, title=task.media.title,
                    uploader=task.media.uploader, description=task.media.description)
            except Exception:
                logger.exception("登记视频投稿失败")
        if subtitle_only or subtitle_path:
            aligned: dict[str, Any] = {"started": False}
            align = getattr(self._speech, "align_online_subtitle", None)
            if subtitle_path and not subtitle_only and callable(align):
                aligned = align(result.output_path, subtitle_path)  # O07: only when the saved timing preference is Qwen
            if aligned.get("started"):
                note = "已完成 · 已交给 Qwen 生成字幕时间，失败保留原在线字幕"
                self._emit_notice(task, note, "subtitle", True, True, "speech")
            elif self._translation is None:
                note = "已完成（翻译工作台不可用）"
            else:
                outcome = self._translation.import_subtitle(subtitle_path, start=settings.auto_translate_subtitles)
                prefix = "已完成" if subtitle_only else "已完成 · 视频已下载"
                note = f"{prefix} · {outcome['message']}" if outcome["imported"] else f"{prefix}，但{outcome['message']}"
                if aligned.get("message"):
                    note += f"（{aligned['message']}）"
                self._emit_notice(task, note, "subtitle", bool(outcome["imported"]), bool(outcome["started"]), "translation")
        elif selection.wants_subtitles:
            note = "已完成 · 视频已下载，但未获取到在线字幕"
        elif self._speech is not None:
            outcome = self._speech.queue_media(result.output_path, start=task.action == "transcribe")
            note = f"已完成 · {outcome['message']}"
            self._emit_notice(task, note, "media", bool(outcome["queued"]), bool(outcome["started"]),
                         "speech" if task.action == "transcribe" else "")
        else:
            note = "已完成"
        if result.error_summary:
            note += "（yt-dlp 报告了后处理问题）"
        return _safe(note, 300)

    # ---- parsing ---------------------------------------------------------------------------
    def parse(self, payload: dict) -> dict[str, Any]:
        use_cookies = payload.get("use_cookies", True)
        if type(use_cookies) is not bool:
            raise ProtocolError("invalid_argument", "use_cookies 必须是布尔值。")
        previous = payload.get("result_id")
        if previous is not None:
            # C-H04: parse a failed or cancelled link again (typically "without cookies"). The link comes from the result the
            # host already holds, so the front end never has to send it back, and the old row is replaced by the new one.
            old = self._results.get(previous) if isinstance(previous, str) else None
            if old is None:
                raise ProtocolError("task_not_found", "该解析结果已不存在。")
            if old.state not in {"failed", "cancelled"}:
                raise ProtocolError("invalid_task_transition", "只有解析失败或已取消的链接可以重新解析。")
            if old.retry_task_id:
                raise ProtocolError("invalid_task_transition", "该解析属于下载任务的重新解析，请从下载任务重试。")
            payload = {**payload, "urls": [old.url]}
        urls = payload.get("urls")
        if not isinstance(urls, list) or not 1 <= len(urls) <= MAX_URLS_PER_CALL:
            raise ProtocolError("invalid_argument", f"请输入 1 到 {MAX_URLS_PER_CALL} 个视频链接。")
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能开始解析。")
        self._services()
        cleaned: list[str] = []
        for raw in urls:
            if not isinstance(raw, str) or not raw.strip() or len(raw) > 2048 or "\x00" in raw:
                raise ProtocolError("invalid_argument", "链接无效。")
            url = raw.strip()
            if url not in cleaned:
                cleaned.append(url)
        ordinary_pending = sum(1 for result in self._results.values()
                               if not result.retry_task_id and result.state in {"waiting", "parsing"})
        if ordinary_pending + len(cleaned) > MAX_PARSE_RESULTS:
            raise ProtocolError("queue_full", f"解析队列最多等待 {MAX_PARSE_RESULTS} 个链接，请先等待或取消。")
        created = [self._new_result(url, use_cookies) for url in cleaned]
        if previous is not None and previous in self._results:
            self._results.pop(previous, None)
            if previous in self._result_order:
                self._result_order.remove(previous)
        current = self._current_settings()
        if use_cookies and current.auth_refresh_before_parse and current.auth_source != "none" and created:
            self._results[created[0]].refresh_first = True  # once per batch, like the Qt page
        self._start_next_parse()
        self._mark(force=True)
        return {"result_ids": created, "snapshot": self._snapshot()}

    def _new_result(self, url: str, use_cookies: bool, retry_task_id: str = "") -> str:
        result = ParseResult(uuid.uuid4().hex, url, use_cookies, retry_task_id=retry_task_id)
        self._results[result.result_id] = result
        self._result_order.append(result.result_id)
        self._parse_pending.append(result.result_id)
        while len(self._result_order) > MAX_PARSE_RESULTS:
            old = next((r for r in self._result_order if self._results[r].state not in {"waiting", "parsing"}), None)
            if old is None:
                break
            self._result_order.remove(old)
            self._results.pop(old, None)
        return result.result_id

    def _start_next_parse(self) -> None:
        if self._parse_active is not None or self.services is None or self._closed:
            return
        while self._parse_pending:
            result_id = self._parse_pending.popleft()
            result = self._results.get(result_id)
            if result is None or result.state != "waiting":
                continue
            result.state = "parsing"
            self._parse_active = result_id
            self._parse_generation += 1
            generation = self._parse_generation
            cancel = threading.Event()
            self._parse_cancel = cancel
            parser = self.services.parser
            auth = self.services.auth_service if result.refresh_first and not self._auth_busy() else None
            threading.Thread(target=self._parse_worker, args=(parser, result, cancel, generation, auth),
                             name="online-parse", daemon=True).start()
            return

    def _auth_busy(self) -> bool:
        return self._auth_thread is not None and self._auth_thread.is_alive()

    def _parse_worker(self, parser: Any, result: ParseResult, cancel: threading.Event, generation: int,
                      auth: Any = None) -> None:
        try:
            if auth is not None and not cancel.is_set():
                try:  # a failed refresh never blocks parsing: the old cookie may still be valid
                    auth.refresh()
                except Exception:
                    logger.warning("解析前刷新 Cookie 失败，继续使用现有 Cookie")
            media = parser.parse(result.url, cancel_event=cancel, use_cookies=result.use_cookies)
            self._events.put(("parsed", result.result_id, generation, media, None))
        except Exception as error:
            self._events.put(("parsed", result.result_id, generation, None, error))

    def cancel_parse(self, payload: dict | None = None) -> dict[str, Any]:
        for result_id in list(self._parse_pending):
            result = self._results.get(result_id)
            if result is not None and result.state == "waiting":
                result.state, result.error = "cancelled", "已取消解析。"
        self._parse_pending.clear()
        if self._parse_cancel is not None:
            self._parse_cancel.set()
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def _on_parsed(self, result_id: str, generation: int, media: Any, error: Exception | None) -> None:
        result = self._results.get(result_id)
        if generation == self._parse_generation:
            self._parse_active, self._parse_cancel = None, None
        if result is None:
            self._start_next_parse()
            return
        cancelled = result.state == "cancelled"
        if cancelled:
            pass
        elif error is not None:
            from media_source.errors import CancelledError

            if isinstance(error, CancelledError):
                result.state, result.error = "cancelled", "已取消解析。"
            else:
                result.state = "failed"
                result.error = _safe(error, 400, extra=self._secrets())
                result.error_kind = error_kind_of(error)
                result.recovery_actions = tuple(recovery_actions_of(error, uses_cookies=result.use_cookies))
        else:
            result.state, result.media = "success", media
            if result.retry_task_id:
                self._retry_with_media(result.retry_task_id, media)
        self._auth_cache = None  # parsing may have refreshed the managed cookie
        self._start_next_parse()
        self._mark(force=True)
        if not self._busy_for_rebuild():
            self._queue_drained()

    def _secrets(self) -> tuple[str, ...]:
        settings = self.services.settings if self.services is not None else self._current_settings()
        return tuple(value for value in (settings.auth_file_path, settings.proxy, settings.po_token, settings.cookies_path) if value)

    def remove_result(self, payload: dict) -> dict[str, Any]:
        result_id = payload.get("result_id")
        result = self._results.get(result_id)
        if result is None:
            raise ProtocolError("task_not_found", "该解析结果已不存在。")
        if result.state in {"waiting", "parsing"}:
            raise ProtocolError("task_running", "解析仍在进行，请先取消。")
        cancel = self._thumbnail_jobs.get(result.result_id)
        if cancel is not None:
            cancel.set()
        del self._results[result_id]
        self._result_order.remove(result_id)
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    # ---- result details --------------------------------------------------------------------
    @staticmethod
    def _format_size(media: Any, media_format: Any) -> str:
        from gui.online_video_queue import format_size_estimate
        from media_source.size_estimator import estimate_format_size

        size, is_estimate = estimate_format_size(media_format, media.duration_seconds)
        return format_size_estimate(size, is_estimate)

    @staticmethod
    def _audio_track_text(media_format: Any) -> str:
        language = media_format.language or "未知语言"
        return {"original": f"{language} 原声", "dubbed": f"{language} 配音", "ai": f"{language} AI 配音"}.get(
            media_format.audio_kind, language)

    def result(self, payload: dict) -> dict[str, Any]:
        from media_source.format_selector import FormatSelector

        result = self._results.get(payload.get("result_id"))
        if result is None:
            raise ProtocolError("task_not_found", "该解析结果已不存在。")
        view = self._result_summary(result)
        media = result.media
        if media is None:
            return view
        selector = FormatSelector()
        preferred = self._current_settings().preferred_audio_languages
        muxed = sorted(selector.muxed_streams(media.formats), key=lambda item: selector.muxed_score(item, preferred), reverse=True)
        videos = []
        for fmt in (*selector.video_streams(media.formats), *muxed):
            quality = f"{fmt.height}p" if fmt.height else fmt.ext
            kind = "含音频 " + self._audio_track_text(fmt) if fmt.is_muxed else "仅视频"
            videos.append({"format_id": fmt.format_id, "muxed": fmt.is_muxed,
                           "label": f"{quality} | {kind} | {fmt.ext} | {self._format_size(media, fmt)}"})
        audios = []
        for fmt in sorted(selector.audio_streams(media.formats), key=lambda item: selector.audio_score(item, preferred)):
            language = fmt.language or "未知语言"
            bitrate = f"{fmt.abr:g} kbps" if fmt.abr else fmt.ext
            audios.append({"format_id": fmt.format_id,
                           "label": f"{language} | {fmt.audio_kind} | {bitrate} | {self._format_size(media, fmt)}"})
        tracks, seen = [], set()
        for track in sorted(media.subtitles, key=lambda item: (item.automatic, item.language)):
            key = (track.language, track.automatic)
            if not track.language or key in seen:
                continue
            seen.add(key)
            tracks.append({"language": track.language, "automatic": track.automatic,
                           "label": f"{track.language} | {'自动生成' if track.automatic else '作者提供'}" + (f" | {track.name}" if track.name else "")})
        try:
            default = selector.select(media.formats, preferred)
            default_view = {"video_format_id": default.video_format_id, "audio_format_id": default.audio_format_id}
        except Exception:
            default_view = {"video_format_id": None, "audio_format_id": None}
        view.update({"videos": videos, "audios": audios, "subtitles": tracks, "default": default_view,
                     "thumbnail_state": result.thumbnail_state, "thumbnail_data": result.thumbnail_data,
                     "output_dir": self._output_dir,
                     "download_thumbnail": self._current_settings().download_thumbnail})
        return view

    def thumbnail(self, payload: dict) -> dict[str, Any]:
        """Load an optional cover on the host; the front end never contacts a remote image host."""
        result = self._results.get(payload.get("result_id"))
        if result is None or result.media is None or result.state != "success":
            raise ProtocolError("task_not_found", "该解析结果已不存在。")
        if self._closed or not self._accepts_tasks() or result.thumbnail_state != "idle":
            return {"result_id": result.result_id, "state": result.thumbnail_state, "data": result.thumbnail_data}
        url = result.media.thumbnail_url
        if not isinstance(url, str) or not url.startswith(("http://", "https://")) or len(url) > 2048:
            result.thumbnail_state = "unavailable"
            return {"result_id": result.result_id, "state": "unavailable", "data": ""}
        if len(self._thumbnail_jobs) >= 2:
            return {"result_id": result.result_id, "state": "busy", "data": ""}
        from .thumbnail_preview import fetch_thumbnail_preview

        loader = self._thumbnail_loader or fetch_thumbnail_preview
        settings, result_id, cancel = self._current_settings(), result.result_id, threading.Event()
        self._thumbnail_jobs[result_id] = cancel
        result.thumbnail_state = "loading"

        def work() -> None:
            try:
                data = loader(url, settings, cancel)
                if not isinstance(data, str) or len(data) > 180_000:
                    data = ""
            except Exception:
                data = ""
            self._events.put(("thumbnail", result_id, cancel, data))

        threading.Thread(target=work, name="online-cover-preview", daemon=True).start()
        return {"result_id": result_id, "state": "loading", "data": ""}

    def _result_summary(self, result: ParseResult) -> dict[str, Any]:
        from gui.online_video_queue import format_duration

        media = result.media
        profile = getattr(media, "execution_profile", None) if media is not None else None
        return {
            "result_id": result.result_id, "url": _safe(result.url, 300, extra=self._secrets()),
            "state": result.state, "error": result.error,
            "error_kind": result.error_kind if result.state == "failed" else "",
            "recovery_actions": list(result.recovery_actions) if result.state == "failed" else [],
            "title": _safe(media.title, 200) if media is not None else "", "uploader": _safe(media.uploader, 200) if media is not None else "",
            "duration": format_duration(media.duration_seconds) if media is not None else "",
            "degradation": _safe(profile.degradation_reason, 300) if profile is not None and profile.degradation_reason else "",
            "retry_task_id": result.retry_task_id,
        }

    # ---- enqueue ---------------------------------------------------------------------------
    def enqueue(self, payload: dict) -> dict[str, Any]:
        from media_source.format_selector import FormatSelector
        from media_source.models import DownloadSelection

        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能添加下载。")
        services = self._services()
        result = self._results.get(payload.get("result_id"))
        if result is None or result.media is None or result.state != "success":
            raise ProtocolError("task_not_found", "请先解析成功后再选择下载参数。")
        media = result.media
        mode = payload.get("mode", "queue")
        if mode not in {"queue", "transcribe", "subtitle"}:
            raise ProtocolError("invalid_argument", "未知的下载方式。")
        selection = self._build_selection(media, payload)
        if mode == "subtitle":
            subtitle = payload.get("subtitle")
            language = subtitle.get("language") if isinstance(subtitle, dict) else None
            known = {(t.language, t.automatic) for t in media.subtitles}
            automatic = bool(subtitle.get("automatic")) if isinstance(subtitle, dict) else False
            if not isinstance(language, str) or (language, automatic) not in known:
                raise ProtocolError("invalid_argument", "该视频没有所选的在线字幕。")
            from dataclasses import replace

            selection = replace(selection, subtitle_languages=(language,), subtitle_automatic=automatic)
        output_dir = payload.get("output_dir") or self._output_dir
        if not isinstance(output_dir, str) or not Path(output_dir).is_absolute():
            raise ProtocolError("invalid_argument", "输出目录必须是绝对路径。")
        target = Path(output_dir)
        if target.exists() and not target.is_dir():
            raise ProtocolError("invalid_argument", "输出目录不是一个目录。")
        filename = payload.get("filename")
        filename = filename.strip() if isinstance(filename, str) and filename.strip() else media.title
        thumbnail = payload.get("download_thumbnail", self._current_settings().download_thumbnail)
        if type(thumbnail) is not bool:
            raise ProtocolError("invalid_argument", "download_thumbnail 必须是布尔值。")
        task_id = self.queue.submit(services.download_service, media, selection, output_dir, filename, mode if mode != "subtitle" else "subtitle",
                                    download_thumbnail=thumbnail, use_cookies=result.use_cookies)
        if task_id is None:
            raise ProtocolError("duplicate_task", "该任务已在队列中。")
        task = self.queue.task(task_id)
        self._persist_due = True
        self._mark(force=True)
        return {"task_id": task_id, "resumable_bytes": task.resumable_bytes if task is not None else 0,
                "snapshot": self._snapshot()}

    def _build_selection(self, media: Any, payload: dict) -> Any:
        """The download selection the front end asked for (validated), used by enqueue and by the size summary."""
        from media_source.format_selector import FormatSelector
        from media_source.models import DownloadSelection

        formats = {item.format_id: item for item in media.formats}
        selector = FormatSelector()
        preferred = self._current_settings().preferred_audio_languages
        audio_only = payload.get("audio_only", False)
        if type(audio_only) is not bool:
            raise ProtocolError("invalid_argument", "audio_only 必须是布尔值。")
        video_id, audio_id = payload.get("video_format_id"), payload.get("audio_format_id")
        for chosen in (video_id, audio_id):
            if chosen is not None and chosen not in formats:
                raise ProtocolError("invalid_argument", "所选格式已不可用，请重新选择。")
        try:
            if audio_only:
                audio = formats[audio_id] if audio_id else selector.select_best_audio(media.formats, preferred)
                if not audio.is_audio_only:
                    raise ValueError("请选择纯音频流。")
                return DownloadSelection(None, audio.format_id, selector.choose_container(None, audio, audio_only=True), True)
            if video_id is None:
                return selector.select(media.formats, preferred)
            video = formats[video_id]
            if not video.has_video:
                raise ValueError("请选择视频流。")
            if video.is_muxed:
                return DownloadSelection(video_id, None, selector.choose_container(video, None, audio_only=False))
            audio = formats[audio_id] if audio_id else selector.select_best_audio(media.formats, preferred)
            if not audio.is_audio_only:
                raise ValueError("请选择纯音频流。")
            return DownloadSelection(video_id, audio.format_id, selector.choose_container(video, audio, audio_only=False))
        except Exception as error:
            raise ProtocolError("invalid_argument", f"没有可下载的音视频流：{_safe(error, 160)}") from None

    def estimate(self, payload: dict) -> dict[str, Any]:
        """O11: total estimated size and final container of the chosen video + audio combination."""
        from gui.online_video_queue import format_size_estimate
        from media_source.size_estimator import estimate_selection_size

        result = self._results.get(payload.get("result_id"))
        if result is None or result.media is None or result.state != "success":
            raise ProtocolError("task_not_found", "请先解析成功后再选择下载参数。")
        try:
            selection = self._build_selection(result.media, payload)
        except ProtocolError as error:
            return {"ok": False, "size": "-", "container": "无可用格式", "message": error.message}
        size, is_estimate = estimate_selection_size(result.media, selection)
        return {"ok": True, "size": format_size_estimate(size, is_estimate), "container": selection.container,
                "size_bytes": size, "is_estimate": is_estimate,
                "message": "大小为所选音视频流合计，封面、字幕与封装开销不计入。"}

    # ---- task commands ---------------------------------------------------------------------
    def _task(self, payload: dict) -> Any:
        task = self.queue.task(payload.get("task_id")) if isinstance(payload.get("task_id"), str) else None
        if task is None:
            raise ProtocolError("task_not_found", "该下载任务已不存在。", actions=("refresh",))
        return task

    @staticmethod
    def _task_ids(payload: dict) -> list[str] | None:
        """C-H05: ``task_ids`` (1 to 200 distinct ids) names several tasks at once; ``None`` = the single ``task_id`` form."""
        ids = payload.get("task_ids")
        if ids is None:
            return None
        if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BATCH_TASK_IDS
                or any(not isinstance(item, str) or not item or len(item) > 128 for item in ids)):
            raise ProtocolError("invalid_argument", f"task_ids 必须是 1 到 {MAX_BATCH_TASK_IDS} 个任务标识。")
        return list(dict.fromkeys(ids))

    def _batch(self, payload: dict, method: Callable[[dict], dict[str, Any]]) -> dict[str, Any] | None:
        """Runs a single-task command for each id of ``task_ids``: one request, one snapshot, a result per task (a task that
        refuses does not stop the others). ``None`` when the request names a single ``task_id`` (the old form)."""
        ids = self._task_ids(payload)
        if ids is None:
            return None
        results: list[dict[str, Any]] = []
        shared = {key: value for key, value in payload.items() if key not in {"task_ids", "task_id"}}
        for task_id in ids:
            try:
                method({**shared, "task_id": task_id})
                results.append({"task_id": task_id, "ok": True, "error": ""})
            except ProtocolError as error:
                results.append({"task_id": task_id, "ok": False, "error": error.message, "code": error.code})
        self._persist_due = True
        self._mark(force=True)
        return {"results": results, "snapshot": self._snapshot()}

    def _task_command(self, payload: dict, command: str) -> dict[str, Any]:
        batch = self._batch(payload, lambda single: self._task_command(single, command))
        if batch is not None:
            return batch
        task = self._task(payload)
        if command == "pause":
            self.queue.pause(task.task_id)
        elif command == "resume":
            self.queue.resume(task.task_id)
            if task.effective_state.value == "suspended":
                return self.retry(payload)
        elif command == "suspend":
            self.queue.suspend(task.task_id)
        elif command == "cancel":
            self.queue.cancel(task.task_id)
            if task.worker is None:
                self._delete_cache(task)  # a queued task has no thread to remove earlier bytes
        self._persist_due = True
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def retry(self, payload: dict) -> dict[str, Any]:
        """Continue a stopped/failed task. A restored task is re-parsed first (URLs are not stored)."""
        batch = self._batch(payload, self.retry)
        if batch is not None:
            return batch
        task = self._task(payload)
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能继续下载。")
        use_cookies = payload.get("use_cookies")
        if use_cookies is not None and type(use_cookies) is not bool:
            raise ProtocolError("invalid_argument", "use_cookies 必须是布尔值。")
        status = self._retry_task(task, use_cookies)
        return {"status": status, "snapshot": self._snapshot()}

    def _retry_task(self, task: Any, use_cookies: bool | None = None) -> str:
        self._services()
        if not task.is_terminal or task.worker is not None:
            raise ProtocolError("invalid_task_transition", "任务正在进行，无需继续。")
        if task.needs_reparse:
            return self._request_reparse(task, use_cookies)
        self._retry_now(task, use_cookies)
        return "queued"

    def _request_reparse(self, task: Any, use_cookies: bool | None = None) -> str:
        """Parse the task's link again; on success the original format choice is re-matched and the task resumes."""
        if any(result.retry_task_id == task.task_id and result.state in {"waiting", "parsing"}
               for result in self._results.values()):
            return "reparsing"
        self._new_result(task.media.source_url, task.use_cookies if use_cookies is None else use_cookies,
                         retry_task_id=task.task_id)
        self._start_next_parse()
        self._mark(force=True)
        return "reparsing"

    def reparse(self, payload: dict) -> dict[str, Any]:
        """O15: re-parse an existing stopped/failed/cancelled task, even when its record is complete."""
        batch = self._batch(payload, self.reparse)
        if batch is not None:
            return batch
        task = self._task(payload)
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能重新解析。")
        use_cookies = payload.get("use_cookies")
        if use_cookies is not None and type(use_cookies) is not bool:
            raise ProtocolError("invalid_argument", "use_cookies 必须是布尔值。")
        self._services()
        if not task.is_terminal or task.worker is not None:
            raise ProtocolError("invalid_task_transition", "任务正在进行，不能重新解析。")
        if task.effective_state.value == "completed":
            raise ProtocolError("nothing_to_do", "已完成的任务无需重新解析。")
        return {"status": self._request_reparse(task, use_cookies), "snapshot": self._snapshot()}

    def task_details(self, payload: dict) -> dict[str, Any]:
        """O13: a selectable, secret-free summary: source, paths, failure summary and detail, hand-off result."""
        from media_source.errors import MediaSourceError

        task = self._task(payload)
        summary = task.persisted_error_summary or (str(task.error) if task.error is not None else "")
        detail = task.persisted_error_detail
        if not detail and isinstance(task.error, MediaSourceError):
            detail = task.error.detail
        state = task.effective_state.value
        output_path = task.result.output_path if task.result is not None else ""
        lines = [
            f"状态：{TASK_STATE_TEXT.get(state, state)}",
            f"标题：{task.media.title or task.filename}",
            f"来源：{task.media.source_url}",
            f"输出目录：{task.output_dir}",
            f"文件名：{task.filename}",
        ]
        if state != "completed":
            lines.append(f"缓存目录：{task.sandbox}")
        if output_path:
            lines.append(f"输出文件：{output_path}")
        if task.result is not None and task.result.subtitle_path:
            lines.append(f"字幕文件：{task.result.subtitle_path}")
        if summary:
            lines.append(f"失败摘要：{summary}")
        if detail and detail != summary:
            lines.append(f"详情：{detail}")
        if task.handoff_note:
            lines.append(f"结果：{task.handoff_note}")
        return {"task_id": task.task_id, "text": _safe("\n".join(lines), 12000, extra=self._secrets())}

    def _retry_now(self, task: Any, use_cookies: bool | None = None) -> bool:
        services = self._services()
        try:
            self._partials.register_pending(task.sandbox, output_dir=task.output_dir, filename=task.filename,
                                            source_url=task.media.source_url, title=task.media.title)
        except Exception:
            logger.exception("登记断点缓存失败")
        restarted = self.queue.retry(task.task_id, use_cookies=use_cookies, service=services.download_service)
        if not restarted and not Path(task.sandbox).is_dir():
            self._partials.forget(task.sandbox)
        self._persist_due = True
        self._mark(force=True)
        return restarted

    def _retry_with_media(self, task_id: str, media: Any) -> None:
        from media_source.format_selector import FormatSelector

        task = self.queue.task(task_id)
        if task is None:
            return
        rematched = FormatSelector.rematch_selection(task.media.formats, media.formats, task.selection)
        if rematched is None:
            self._notice = "重新解析完成，但原先选择的清晰度/音轨已不可用，请重新添加下载。"
            return
        self.queue.update_media(task_id, media, selection=rematched)
        if self._retry_now(task):
            self._notice = "已用新的解析结果重新入队。"

    def remove(self, payload: dict) -> dict[str, Any]:
        batch = self._batch(payload, self.remove)
        if batch is not None:
            return batch
        task = self._task(payload)
        delete_cache = bool(payload.get("delete_cache", False))
        if not task.is_terminal or task.worker is not None:
            raise ProtocolError("invalid_task_transition", "请先暂停或停止任务，再移除任务记录。")
        if delete_cache and not self._delete_cache(task):
            raise ProtocolError("cache_in_use", "断点缓存正被任务使用或文件仍被占用，暂时无法删除。")
        if not self.queue.remove(task.task_id):
            raise ProtocolError("invalid_task_transition", "任务当前不能移除。")
        if not Path(task.sandbox).exists():
            self._partials.forget(task.sandbox)
        self._notice = ("已移除任务记录并删除断点缓存。" if delete_cache else
                        "已移除任务记录，已下载的文件已保留。" if task.effective_state.value == "completed" else
                        "已移除任务记录，断点缓存已保留。")
        self._persist_due = True
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def _live_sandboxes(self) -> set[str]:
        return {os.path.normcase(os.path.abspath(task.sandbox)) for task in self.queue.tasks()
                if task.worker is not None or not task.is_terminal}

    def _delete_cache(self, task: Any) -> bool:
        """Delete this task's own sandbox unless a live task writes into it. Never touches other files."""
        sandbox = os.path.normcase(os.path.abspath(task.sandbox))
        if sandbox in self._live_sandboxes():
            return False
        try:
            self._partials.discard(task.sandbox)
        except OSError:
            return False
        if Path(task.sandbox).exists():
            return False
        self._partials.forget(task.sandbox)
        for other in list(self.queue.tasks()):
            if other.effective_state.value == "suspended":
                other.refresh_resumable_bytes()
        return True

    def _bulk(self, command: str) -> dict[str, Any]:
        if command == "pause_all":
            self.queue.pause_all()
        elif command == "resume_all":
            if not self._accepts_tasks():
                raise ProtocolError("app_closing", "程序正在关闭，不能继续下载。")
            self.queue.resume_all()
            for task in list(self.queue.tasks()):
                if task.effective_state.value in {"suspended", "failed"} and task.worker is None:
                    self._retry_task(task)
        else:
            for task in [t for t in self.queue.tasks() if t.effective_state.value == "completed"]:
                if self.queue.remove(task.task_id):
                    self._partials.forget(task.sandbox)
        self._persist_due = True
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def _known_temp_roots(self) -> list[Path]:
        """Sandbox roots worth sweeping even when no record points at them (crash leftovers): the default
        download folder and this session's default output folder. Never created here."""
        from media_source.download_service import DownloadService

        roots: list[Path] = []
        for base in (Path.home() / "Downloads" / "LinguaForge", Path(self._output_dir)):
            candidate = base / DownloadService.TEMP_DIR_NAME
            if candidate.is_dir() and candidate not in roots:
                roots.append(candidate)
        return roots

    def clear_partials(self, payload: dict | None = None) -> dict[str, Any]:
        live = self._live_sandboxes()
        removed = freed = 0
        for entry in self._partials.entries():
            if os.path.normcase(str(entry.task_dir)) in live:
                continue
            freed += self._partials.discard(entry.task_dir)
            if not entry.task_dir.exists():
                removed += 1
        discard_orphans = getattr(self._partials, "discard_orphans", None)
        if callable(discard_orphans):  # O10: unrecorded leftovers of an earlier crash
            swept = discard_orphans(extra_roots=self._known_temp_roots(), protected=live)
            removed += swept.removed_dirs
            freed += swept.freed_bytes
        for task in self.queue.tasks():
            if task.effective_state.value == "suspended":
                task.refresh_resumable_bytes()
        self._notice = f"已清理 {removed} 项未完成下载。" if removed else "没有可清理的未完成下载。"
        self._partials_dirty = True
        self._refresh_partials(force=True)
        self._mark(force=True)
        return {"removed": removed, "freed_bytes": freed, "snapshot": self._snapshot()}

    def _refresh_partials(self, *, force: bool = False) -> None:
        """Recompute the retained-cache summary (it walks directories, so never on every snapshot)."""
        from gui.online_video_queue import format_bytes

        now = self._clock()
        if not force and (not self._partials_dirty or now - self._partials_checked < PARTIALS_REFRESH_SECONDS):
            return
        self._partials_dirty = False
        self._partials_checked = now
        try:
            live = self._live_sandboxes()
            entries = tuple(entry for entry in self._partials.entries()
                            if os.path.normcase(os.path.abspath(entry.task_dir)) not in live)
            orphan_bytes = getattr(self._partials, "orphan_bytes", None)
            orphan_count, orphan_size = (orphan_bytes(extra_roots=self._known_temp_roots(), protected=live)
                                         if callable(orphan_bytes) else (0, 0))
        except Exception:
            logger.exception("统计未完成下载缓存失败")
            return
        current = {os.path.normcase(os.path.abspath(task.sandbox)) for task in self.queue.tasks()}
        prior = [entry for entry in entries if entry.source_url
                 and os.path.normcase(os.path.abspath(entry.task_dir)) not in current]
        count = len(entries) + orphan_count
        text = ""
        if count:
            text = f"保留了 {count} 项未完成下载，共 {format_bytes(sum(e.size_bytes for e in entries) + orphan_size)}。"
            if prior:
                text += "上次未完成的视频可填入解析框后重新解析并添加，以尝试断点续传。"
            if orphan_count:
                text += f"另有 {orphan_count} 项无法关联原 URL，可直接清理。"
        self._partials_cache = {
            "count": count, "bytes": sum(e.size_bytes for e in entries) + orphan_size, "text": text,
            "prior_count": len(prior), "orphan_count": orphan_count, "orphan_bytes": orphan_size,
            "entries": [{"title": _safe(entry.title or entry.filename or "未命名视频", 200),
                         "source_url": entry.source_url[:2048], "size": format_bytes(entry.size_bytes)}
                        for entry in prior[:MAX_PARTIAL_ENTRIES]],
        }

    def partials(self, payload: dict | None = None) -> dict[str, Any]:
        """O09: leftovers of earlier sessions (title, link, size) that can be filled back into the parse box."""
        self._refresh_partials(force=True)
        return dict(self._partials_cache)

    # ---- hand-offs on demand ---------------------------------------------------------------
    def import_subtitle(self, payload: dict) -> dict[str, Any]:
        task = self._task(payload)
        result = task.result
        if result is None or task.effective_state.value != "completed":
            raise ProtocolError("nothing_to_do", "任务尚未完成。")
        path = result.output_path if task.selection.subtitle_only else result.subtitle_path
        if not path:
            raise ProtocolError("nothing_to_do", "该任务没有在线字幕。")
        if self._translation is None:
            raise ProtocolError("unsupported", "翻译工作台不可用。")
        outcome = self._translation.import_subtitle(path, start=bool(payload.get("start", False)))
        task.handoff_note = _safe(outcome["message"], 300)
        self._mark(force=True)
        return {**outcome, "snapshot": self._snapshot()}

    def queue_media(self, payload: dict) -> dict[str, Any]:
        task = self._task(payload)
        result = task.result
        if result is None or task.effective_state.value != "completed" or task.selection.subtitle_only:
            raise ProtocolError("nothing_to_do", "任务没有可转录的媒体文件。")
        if self._speech is None:
            raise ProtocolError("unsupported", "语音转字幕不可用。")
        outcome = self._speech.queue_media(result.output_path, start=bool(payload.get("start", False)))
        task.handoff_note = _safe(outcome["message"], 300)
        self._mark(force=True)
        return {**outcome, "snapshot": self._snapshot()}

    # ---- options / authentication ----------------------------------------------------------
    def set_options(self, payload: dict) -> dict[str, Any]:
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ProtocolError("invalid_argument", "请提供要修改的选项。")
        group: dict[str, Any] = {}
        speech_group: dict[str, Any] = {}
        for key, value in changes.items():
            if key == "output_dir":
                if (not isinstance(value, str) or len(value) > 1024 or "\x00" in value
                        or "\n" in value or "\r" in value or not Path(value).is_absolute()):
                    raise ProtocolError("invalid_setting", "输出目录必须是有效的绝对路径。", field=key)
                group[key] = value.strip()
            elif key == "max_concurrent_downloads":
                if type(value) is not int or not 1 <= value <= 10:
                    raise ProtocolError("invalid_setting", "同时下载数必须是 1 到 10 的整数。", field=key)
                group[key] = value
            elif key in BOOL_OPTIONS:
                if type(value) is not bool:
                    raise ProtocolError("invalid_setting", f"选项 {key} 必须是开关值。", field=key)
                group[key] = value
            elif key == "pot_provider_timeout_seconds":
                if type(value) is not int or not 1 <= value <= 60:
                    raise ProtocolError("invalid_setting", "POT 服务启动超时必须是 1 到 60 秒的整数。", field=key)
                group[key] = value
            elif key == "po_token":
                # A secret: stored as given, never echoed in a reply, event or log (an empty text clears it).
                if (not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value)):
                    raise ProtocolError("invalid_setting", "PO Token 必须是单行文字（不超过 4096 个字符）。", field=key)
                group[key] = value.strip()
            elif key == "preferred_audio_languages":
                if (not isinstance(value, list) or len(value) > 20
                        or any(not isinstance(item, str) or not item.strip() or len(item.strip()) > 32
                               or any(ord(c) < 32 or c == "," for c in item) for item in value)):
                    raise ProtocolError("invalid_setting", "首选音轨语言必须是最多 20 个语言代码的列表（每个不超过 32 个字符）。", field=key)
                group[key] = [item.strip() for item in value]
            elif key == "online_subtitle_timing":
                if value not in {"original", "qwen"}:
                    raise ProtocolError("invalid_setting", "在线字幕时间必须是“保留原时间”或“Qwen 重新生成”。", field=key)
                speech_group[key] = value
            elif key in {"proxy", "yt_dlp_path", "ffmpeg_path", "ffprobe_path"}:
                if not isinstance(value, str) or len(value) > 1024 or "\x00" in value or "\n" in value:
                    raise ProtocolError("invalid_setting", f"选项 {key} 必须是单行文字。", field=key)
                value = value.strip()
                if key.endswith("_path") and value and (not Path(value).is_absolute() or not Path(value).is_file()):
                    raise ProtocolError("invalid_setting", "工具路径必须是存在的绝对路径文件，留空表示使用组件页安装的版本。", field=key)
                if key == "proxy" and value and "://" not in value:
                    raise ProtocolError("invalid_setting", "代理需包含协议，例如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080。", field=key)
                group[key] = value
            elif key in {"timeout_seconds", "retries"}:
                low, high = (1, 3600) if key == "timeout_seconds" else (0, 100)
                if type(value) is not int or not low <= value <= high:
                    raise ProtocolError("invalid_setting", f"选项 {key} 必须是 {low} 到 {high} 的整数。", field=key)
                group[key] = value
            else:
                raise ProtocolError("invalid_setting", "该选项不能在此前端修改，请在 Qt 前端的在线视频设置中修改。")
        if group or speech_group:
            updates: dict[str, dict] = {}
            if group:
                updates["online_video"] = group
            if speech_group:
                updates["speech_backends"] = speech_group
            self._settings.update_groups(updates)
            if "output_dir" in group:
                self._output_dir = self._current_settings().output_dir or default_output_dir()
            if group:
                self._rebuild_when_idle()
            self._auth_cache = None
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def set_auth(self, payload: dict) -> dict[str, Any]:
        source = payload.get("source")
        if source not in AUTH_SOURCES:
            raise ProtocolError("invalid_setting", "不支持的 Cookie 来源。")
        group: dict[str, Any] = {"auth_source": source}
        file_path = payload.get("file_path")
        if source == "file":
            if not isinstance(file_path, str) or not Path(file_path).is_absolute() or not Path(file_path).is_file():
                raise ProtocolError("invalid_setting", "请选择存在的 Cookie 文件（Netscape 格式）。", field="auth_file_path")
            group["auth_file_path"] = file_path
        self._settings.update_groups({"online_video": group})
        self._auth_cache = None
        self._rebuild_when_idle()
        self._auth_cache = None
        self._mark(force=True)
        return {"auth": self._auth_view(), "snapshot": self._snapshot()}

    def _auth_view(self) -> dict[str, Any]:
        if self._auth_cache is None:
            self._auth_cache = self._compute_auth_view()
        return self._auth_cache

    def _compute_auth_view(self) -> dict[str, Any]:
        settings = self._current_settings()
        view: dict[str, Any] = {
            "source": settings.auth_source, "configured": settings.auth_source != "none",
            "file_name": Path(settings.auth_file_path).name if settings.auth_file_path else "",
            "pot_enabled": settings.pot_provider_enabled, "pot_token_configured": bool(settings.po_token),
            "status": "", "state": "", "updated_at": "", "cookie_count": 0, "valid": False,
            "pot": "", "note": self._auth_note, "hint": "",
        }
        services = self.services
        if services is None:
            view["hint"] = f"在线视频组件不可用：{self._services_error}。{INSTALL_HINT}"
            return view
        try:
            status = services.auth_service.managed_cookie_status()
            view.update({"state": status.state, "valid": bool(status.valid), "cookie_count": int(status.cookie_count),
                         "updated_at": (status.updated_at or "").replace("T", " ")[:19],
                         "status": f"{status.source} / {status.state}",
                         "hint": _safe(status.reason, 200, extra=self._secrets()) if not status.valid and status.reason else ""})
        except Exception as error:
            view["hint"] = _safe(error, 200, extra=self._secrets())
        try:
            pot = services.pot_manager.status
            view["pot"] = "运行中" if pot.running else (pot.degraded_reason or "未启动")
        except Exception:
            view["pot"] = ""
        return view

    def _auth_job(self, operation: Callable[[], Any], label: str) -> dict[str, Any]:
        if self._auth_thread is not None and self._auth_thread.is_alive():
            raise ProtocolError("task_running", "Cookie 操作仍在进行。")

        def run() -> None:
            try:
                status = operation()
                self._events.put(("auth", f"{label}完成：{status.state}", None))
            except Exception as error:
                self._events.put(("auth", "", error))

        self._auth_note = f"正在{label}…"
        self._auth_cache = None
        self._auth_thread = threading.Thread(target=run, name="online-auth", daemon=True)
        self._auth_thread.start()
        self._mark(force=True)
        return {"status": "started", "auth": self._auth_view()}

    def refresh_cookies(self, payload: dict | None = None) -> dict[str, Any]:
        services = self._services()
        if self._current_settings().auth_source == "none":
            raise ProtocolError("nothing_to_do", "尚未配置 Cookie 来源。")
        return self._auth_job(services.auth_service.refresh, "刷新 Cookie")

    def import_cookie_file(self, payload: dict) -> dict[str, Any]:
        services = self._services()
        path = payload.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ProtocolError("invalid_argument", "请选择存在的 Cookie 文件（Netscape 格式）。")
        return self._auth_job(lambda: services.auth_service.import_manual_cookie(path), "导入 Cookie")

    # ---- tick ------------------------------------------------------------------------------
    def tick(self) -> list[dict[str, Any]]:
        if self._shutdown_requested and self._accepts_tasks():
            self._undo_aborted_close()
        for _ in range(200):
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                if event[0] == "parsed":
                    self._on_parsed(event[1], event[2], event[3], event[4])
                elif event[0] == "auth":
                    self._auth_note = _safe(event[2], 200, extra=self._secrets()) if event[2] is not None else event[1]
                    self._auth_cache = None
                    self._queue_drained()
                    self._mark(force=True)
                elif event[0] == "thumbnail":
                    _, result_id, cancel, data = event
                    if self._thumbnail_jobs.get(result_id) is not cancel:
                        continue
                    self._thumbnail_jobs.pop(result_id, None)
                    result = self._results.get(result_id)
                    if result is not None and not cancel.is_set() and not self._closed:
                        result.thumbnail_data = data
                        result.thumbnail_state = "ready" if data else "unavailable"
                        self._pending_events.append({"event": "online.thumbnail_ready", "payload": {
                            "result_id": result_id, "state": result.thumbnail_state, "data": data}})
            except Exception:
                logger.exception("处理在线视频事件失败")
        now = self._clock()
        if self._persist_due and now - self._last_persist >= PERSIST_INTERVAL_SECONDS:
            try:
                self._persist()
            except OSError:
                pass
        if self._partials_dirty and not self._closed:
            before = (self._partials_cache["count"], self._partials_cache["prior_count"])
            self._refresh_partials()
            if (self._partials_cache["count"], self._partials_cache["prior_count"]) != before:
                self._dirty = self._force = True
        events, self._pending_events = self._pending_events, []
        if self._dirty and (self._force or now - self._last_emit >= SNAPSHOT_INTERVAL_SECONDS):
            events.append({"event": "online.changed", "payload": self._snapshot(), "critical": self._force})
            self._dirty, self._force, self._last_emit = False, False, now
        return events

    # ---- stop / close ----------------------------------------------------------------------
    def stop(self) -> bool:
        """Shutdown step: suspend (keep the bytes of) every running download, cancel parsing."""
        self._closed = True
        for cancel in self._thumbnail_jobs.values():
            cancel.set()
        self.cancel_parse()
        if self._parse_active is not None:
            result = self._results.get(self._parse_active)
            if result is not None:
                result.state, result.error = "cancelled", "关闭时已取消解析。"
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self.queue.shutdown(0)  # signals every worker to suspend; the event loop settles them
        busy = (any(task.worker is not None for task in self.queue.tasks())
                or self._parse_active is not None
                or (self._auth_thread is not None and self._auth_thread.is_alive()))
        if busy:
            return False
        for task in self.queue.tasks():
            if task.effective_state.value != "completed":
                self._record_partials(task)  # recording a missing sandbox is a no-op
        return True

    def _undo_aborted_close(self) -> None:
        """The user returned to the program after a close request: take the queue back."""
        self._shutdown_requested = False
        self._closed = False
        resume = getattr(self.queue, "resume_after_aborted_close", None)
        if callable(resume):
            resume()
        self._start_next_parse()
        self._mark(force=True)

    def close(self, timeout_seconds: float) -> None:
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self._closed = True
            self.queue.shutdown(int(max(timeout_seconds, 0.5) * 1000))
        if self._parse_cancel is not None:
            self._parse_cancel.set()
        try:
            self._persist()
        except OSError:
            pass
        if self.services is not None:
            self.services.close()

    # ---- snapshot --------------------------------------------------------------------------
    @staticmethod
    def _speed_and_eta(task: Any, estimate: Any, state: str) -> tuple[str, str]:
        """The two numbers a row shows next to its bar ("2.31 MiB/s", "3 分 20 秒"), apart from the summary text. Empty
        while there is nothing trustworthy to say (not running, still estimating, link lost, too slow)."""
        from gui.online_video_queue import DownloadEstimateState, format_eta, format_speed

        if state != "running":
            return "", ""
        speed = getattr(estimate, "speed_bytes_per_second", None)
        eta = getattr(estimate, "eta_seconds", None)
        if estimate is not None and getattr(estimate, "state", None) is not DownloadEstimateState.READY:
            eta = None
        if estimate is None and task.progress is not None:
            speed, eta = task.progress.speed_bytes_per_second, task.progress.eta_seconds
        return (format_speed(speed) if speed is not None else "", format_eta(eta) if eta is not None else "")

    def _task_recovery(self, task: Any, can_reparse: bool) -> list[str]:
        """C-H04: what is worth offering on a failed task. A restored task has lost its error object, so only the re-parse is offered."""
        actions = recovery_actions_of(task.error, uses_cookies=bool(getattr(task, "use_cookies", True))) if task.error is not None else []
        actions = [action for action in actions if action != "refresh_cookies"]
        if can_reparse and "reparse" not in actions:
            actions.append("reparse")
        return actions if can_reparse else []

    def task_view(self, task: Any) -> dict[str, Any]:
        from gui.online_video_queue import format_bytes, progress_summary, selection_badge

        state = task.effective_state.value
        estimate = task.progress_estimate
        percent = estimate.percent if estimate.percent is not None else (task.progress.percent if task.progress else None)
        terminal = task.is_terminal
        busy = task.worker is not None
        def path_view(value: str) -> str:
            # A corrupt restored record must not make a single task exceed the protocol budget.
            # Do not expose a truncated path as if it were usable for opening a file.
            return value if len(value) <= 8192 and not any(ord(c) < 32 for c in value) else ""

        can_reparse = terminal and not busy and state in {"suspended", "failed", "cancelled"}
        speed, eta = self._speed_and_eta(task, estimate, state)
        return {
            "task_id": task.task_id, "title": _safe(task.media.title, 200), "state": state,
            "state_label": STATE_LABELS.get(state, state), "percent": percent,
            "speed": speed, "eta": eta,
            "error_kind": error_kind_of(task.error) if task.error is not None and state == "failed" else "",
            "recovery_actions": self._task_recovery(task, can_reparse),
            "summary": _safe(progress_summary(task.progress, estimate), 1024) if state in {"running", "paused"} else "",
            "badge": _safe(selection_badge(task.media, task.selection), 1024), "action": task.action,
            "output_dir": path_view(task.output_dir), "filename": _safe(task.filename, 1024),
            "resumable": format_bytes(task.resumable_bytes) if task.resumable_bytes else "",
            "error": _safe(task.persisted_error_summary or (str(task.error) if task.error is not None else ""), 300, extra=self._secrets()),
            "note": _safe(task.handoff_note, 1024), "needs_reparse": bool(task.needs_reparse),
            "use_cookies": bool(getattr(task, "use_cookies", True)),
            "can_reparse": can_reparse,
            "output_path": path_view(task.result.output_path) if task.result is not None else "",
            "subtitle_path": path_view(task.result.subtitle_path or (task.result.output_path if task.selection.subtitle_only else "")) if task.result is not None else "",
            "can_pause": state in {"queued", "running"}, "can_resume": state == "paused",
            "can_suspend": state in {"queued", "running", "paused"},
            "can_cancel": state in {"queued", "running", "paused"},
            "can_retry": terminal and not busy and state in {"suspended", "failed", "cancelled"},
            "can_remove": terminal and not busy,
            "can_import_subtitle": state == "completed" and task.result is not None
                                   and bool(task.result.subtitle_path or task.selection.subtitle_only),
            "can_queue_media": state == "completed" and task.result is not None and not task.selection.subtitle_only,
        }

    def _parse_progress(self) -> dict[str, Any]:
        """C-H04: how far the current batch of links is: finished (success, failed or cancelled) of all that were asked for."""
        ordinary = [self._results[i] for i in self._result_order if i in self._results and not self._results[i].retry_task_id]
        pending = [r for r in ordinary if r.state in {"waiting", "parsing"}]
        if not pending:
            return {"total": 0, "done": 0, "current": ""}
        batch = ordinary[-MAX_PARSE_RESULTS:]
        done = sum(1 for r in batch if r.state not in {"waiting", "parsing"})
        current = next((r.result_id for r in batch if r.state == "parsing"), "")
        return {"total": len(batch), "done": done, "current": current}

    def _snapshot(self) -> dict[str, Any]:
        all_tasks = list(self.queue.tasks())
        counts: dict[str, int] = {}
        for task in all_tasks:
            state = task.effective_state.value
            counts[state] = counts.get(state, 0) + 1
        visible_tasks = self._visible_tasks(all_tasks)
        # Keep the current offset stable as individual row sizes change. Previous pages
        # are packed backwards, so short byte-limited pages remain fully reachable.
        offset = min(self._task_offset, max(0, len(visible_tasks) - 1))
        tasks: list[dict[str, Any]] = []
        size = 0
        end = offset
        while end < len(visible_tasks) and len(tasks) < MAX_TASKS_IN_SNAPSHOT:
            item = self.task_view(visible_tasks[end])
            encoded_size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
            if tasks and size + encoded_size > TASK_PAGE_BYTE_BUDGET:
                break
            tasks.append(item)
            size += encoded_size
            end += 1
        previous, previous_size = offset, 0
        while previous > 0 and offset - previous < MAX_TASKS_IN_SNAPSHOT:
            item = self.task_view(visible_tasks[previous - 1])
            encoded_size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
            if previous < offset and previous_size + encoded_size > TASK_PAGE_BYTE_BUDGET:
                break
            previous -= 1
            previous_size += encoded_size
        self._task_offset = offset
        ordinary = [i for i in self._result_order if i in self._results and not self._results[i].retry_task_id]
        retries = [i for i in self._result_order if i in self._results and self._results[i].retry_task_id]
        visible_results = set(ordinary[-MAX_PARSE_RESULTS:])
        visible_results.update(retries[-max(0, MAX_PARSE_RESULTS - len(visible_results)):] if len(visible_results) < MAX_PARSE_RESULTS else [])
        return {
            "revision": self._revision, "available": self.services is not None,
            "parse_progress": self._parse_progress(),
            "unavailable_reason": "" if self.services is not None else f"{self._services_error}。{INSTALL_HINT}",
            "parsing": self._parse_active is not None or bool(self._parse_pending),
            "results": [self._result_summary(self._results[i]) for i in self._result_order if i in visible_results],
            "tasks": tasks, "counts": counts, "task_total": len(all_tasks), "task_matched": len(visible_tasks),
            "task_filter": {"state_filter": self._task_filter, "query": self._task_query, "sort": self._task_sort},
            "task_offset": offset, "task_previous_offset": previous if offset else None,
            "task_next_offset": end if end < len(visible_tasks) else None, "notice": self._notice,
            "partials": {key: value for key, value in self._partials_cache.items() if key != "entries"},
            "output_dir": self._output_dir, "auth": self._auth_view(),
            "options": {
                "max_concurrent_downloads": self.queue.max_concurrent,
                "auto_translate_subtitles": self._current_settings().auto_translate_subtitles,
                "download_thumbnail": self._current_settings().download_thumbnail,
                "proxy": self._current_settings().proxy,
                "yt_dlp_path": self._current_settings().yt_dlp_path,
                "ffmpeg_path": self._current_settings().ffmpeg_path,
                "ffprobe_path": self._current_settings().ffprobe_path,
                "timeout_seconds": self._current_settings().timeout_seconds,
                "retries": self._current_settings().retries,
                "preferred_audio_languages": list(self._current_settings().preferred_audio_languages),
                "auth_auto_refresh": self._current_settings().auth_auto_refresh,
                "auth_refresh_before_parse": self._current_settings().auth_refresh_before_parse,
                "cookie_cleaning_enabled": self._current_settings().cookie_cleaning_enabled,
                "normalize_online_subtitles": self._current_settings().normalize_online_subtitles,
                "embed_metadata": self._current_settings().embed_metadata,
                "auto_switch_to_result_page": self._current_settings().auto_switch_to_result_page,
                "pot_provider_enabled": self._current_settings().pot_provider_enabled,
                "pot_provider_timeout_seconds": self._current_settings().pot_provider_timeout_seconds,
                "po_token_configured": bool(self._current_settings().po_token),
                "online_subtitle_timing": self._settings.group("speech_backends").get("online_subtitle_timing", "original"),
            },
            "persistence_notice": self._store.notice,
        }
