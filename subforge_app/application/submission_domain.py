"""Video-submission (bilibili) domain of the WinUI host.

Everything that talks to bilibili or decides how a submission is built is the product's own code:

* ``media_sink.UploadService`` / ``BiliCredentialStore`` / ``qrcode_login`` do the network work;
* ``gui.bili_upload_queue.UploadQueueManager`` / ``UploadWorker`` (they depend only on ``QtCore``)
  schedule and cancel uploads and keep the "published, result unknown" bookkeeping;
* ``subforge_app.bili_drafts.BiliDraftStore`` stores drafts in the file the Qt page uses;
* ``core.bili_recommendations`` makes the LLM suggestions;
* ``subforge_app.submission_validation`` / ``submission_templates`` are the pure rules extracted from
  the Qt form.

Rules this domain keeps:

* a human edit always wins: the title and description *follow* the source fields and templates only
  until the user edits them, and an LLM suggestion is only ever stored as a candidate on the entry it
  was requested for - it is applied by an explicit "adopt" command, never automatically, and a late
  result for a removed entry or an outdated request is dropped;
* the final submit is a one-use decision bound to a digest of exactly what will be sent; an upload whose
  result is unknown is shown as "to be verified" and is never resubmitted without a new decision;
* cookies and the QR content never reach views, events or logs: the front end gets a module matrix of
  the QR code while it is live and the account's non-sensitive fields only.

Worker threads only put results into a queue; the authoritative state changes in :meth:`tick`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import queue
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from core.redaction import redact_text
from media_sink.models import (
    ArchiveMeta,
    SubtitleTrack,
    UploadSelection,
    validate_archive_meta,
)
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.submission_languages import LANGUAGE_CHOICES, subtitle_language_for
from subforge_app.submission_templates import (
    TEMPLATE_VARIABLES,
    normalize_render_values,
    render_result,
    render_template,
)
from subforge_app.submission_validation import validate_snapshot
from subforge_app.tag_groups import (
    TagGroup,
    load_tag_groups,
    merge_tags,
    normalize_tag_groups,
    parse_tag_text,
    tag_groups_to_mapping,
    tag_identity,
)

from .routing import DomainRegistration
from .submission_session import SubmissionSessionStore

logger = logging.getLogger(__name__)

SNAPSHOT_INTERVAL_SECONDS = 0.4
MAX_ENTRIES = 200
MAX_TASKS_IN_SNAPSHOT = 100
QR_POLL_SECONDS = 2.0
SESSION_WRITE_INTERVAL_SECONDS = 1.0
VIDEO_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm", ".m4v", ".ts", ".wmv", ".mpg", ".mpeg")
PHASE_LABELS = {
    "validate": "校验", "login": "登录", "upload": "上传视频", "merge": "合并分片", "cover": "上传封面",
    "submit": "提交稿件", "transcode": "等待转码", "subtitle": "上传字幕", "done": "完成",
}
STATE_LABELS = {"queued": "排队中", "running": "进行中", "completed": "已投稿", "failed": "失败", "cancelled": "已取消"}
BROWSERS = ("edge", "chrome", "chromium", "brave", "opera", "opera_gx", "vivaldi", "firefox", "librewolf")
SOURCE_FIELDS = ("title", "url", "translated_title", "uploader", "handle", "description")
SUBMIT_SCOPE = "submission:submit"
LOGOUT_SCOPE = "submission:logout"


#: Validator message prefix -> form field (same table as the Qt form's ``_show_field_issues``): P06.
ISSUE_FIELDS = (
    ("video", ("视频",)), ("cover", ("封面",)), ("title", ("标题",)), ("category", ("分区",)),
    ("copyright", ("版权",)), ("source", ("转载来源",)), ("tags", ("标签",)), ("description", ("简介",)),
    ("subtitles", ("字幕",)),
)


def classify_issue(error: str) -> str:
    """The field a validation message is about; only the prefix before an echoed path or tag counts."""
    prefix = str(error).split("：", 1)[0]
    for key, words in ISSUE_FIELDS:
        if any(word in prefix for word in words):
            return key
    return "other"


def _safe(text: object, limit: int = 600, extra: tuple[str, ...] = ()) -> str:
    return redact_text(str(text), extra_secrets=extra)[:limit]


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:24]


@dataclass
class Entry:
    entry_id: str
    video_path: str = ""
    source: dict[str, str] = field(default_factory=lambda: {name: "" for name in SOURCE_FIELDS})
    title: str = ""
    desc: str = ""
    tid: int = 0
    tags: list[str] = field(default_factory=list)
    copyright: int = 2
    source_text: str = ""
    dynamic: str = ""
    cover_path: str = ""
    open_subtitle: bool = False
    subtitles: list[dict[str, str]] = field(default_factory=list)
    follow: dict[str, bool] = field(default_factory=lambda: {"title": True, "desc": True})
    revision: int = 0
    draft_id: str = ""
    media_scan: int = 0
    media_note: str = ""
    suggestion: dict[str, Any] | None = None
    rec_token: int = 0
    recommending: bool = False
    rec_cancel: threading.Event | None = None
    last_task_id: str = ""
    #: Restored from the session or a draft: no automatic LLM request is made for it (like the Qt page).
    passive: bool = False
    #: Kinds ("category", "tags") that the automatic request already tried for this entry.
    auto_done: set[str] = field(default_factory=set)
    #: Fields the user set by hand ("tid", "tags"); an automatic request never aims at them.
    manual: set[str] = field(default_factory=set)
    #: Set by ``submission.task_to_entry``: the failed task this entry was loaded from, the uploaded parts
    #: that task left behind (kept in memory only; reused by the next submit so the video is not sent again)
    #: and the "result unknown, please verify" warning that needs a stronger confirmation.
    from_task_id: str = ""
    resume: Any = None
    published_hint: str = ""


class SubmissionDomain:
    def __init__(
        self,
        *,
        settings: Any,
        api_config: Callable[[], Any],
        terms_loader: Callable[[str], tuple[Any, Any]],
        decisions: Any,
        accepts_tasks: Callable[[], bool],
        service_factory: Callable[[Any], Any] | None = None,
        draft_store: Any = None,
        queue_factory: Callable[..., Any] | None = None,
        recommender: Callable[..., Any] | None = None,
        categories_fetcher: Callable[[Any], tuple[Any, ...]] | None = None,
        qr_requester: Callable[[Any], Any] | None = None,
        qr_poller: Callable[[Any, Any], Any] | None = None,
        browser_extractor: Callable[[str], dict] | None = None,
        media_scanner: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        session_store: Any = None,
    ) -> None:
        from gui.bili_upload_queue import UploadQueueManager
        from subforge_app.bili_drafts import BiliDraftStore

        self._settings = settings
        self._api_config = api_config
        self._terms_loader = terms_loader
        self._decisions = decisions
        self._accepts_tasks = accepts_tasks
        self._service_factory = service_factory or self._default_service
        self._service_obj: Any = None
        self._drafts = draft_store if draft_store is not None else BiliDraftStore()
        self._recommender = recommender
        self._categories_fetcher = categories_fetcher
        self._qr_requester = qr_requester
        self._qr_poller = qr_poller
        self._browser_extractor = browser_extractor
        self._media_scanner = media_scanner
        self._clock = clock
        self.queue = (queue_factory or UploadQueueManager)(max_concurrent=1)
        for signal in ("task_added", "task_updated", "task_removed"):
            getattr(self.queue, signal).connect(self._queue_changed)
        self.queue.task_completed.connect(self._queue_changed)
        self.queue.task_failed.connect(self._queue_changed)
        self._task_stamps: dict[str, float] = {}
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._entries: dict[str, Entry] = {}
        self._order: list[str] = []
        self._threads: set[threading.Thread] = set()
        self._categories: tuple[Any, ...] | None = None
        self._categories_note = ""
        self._categories_busy = False
        self._account_busy = False
        self._account_token = 0
        self._account_note = ""
        self._account_cache: dict[str, Any] | None = None
        self._verified: dict[str, Any] | None = None
        self._qr: dict[str, Any] | None = None
        self._qr_token = 0
        self._qr_cancel: threading.Event | None = None
        self._drafts_cache: list[dict[str, Any]] | None = None
        self._drafts_degraded = ""
        self._notice = ""
        self._revision = 0
        self._dirty = False
        self._force = False
        self._last_emit = -1e9
        self._pending_events: list[dict[str, Any]] = []
        self._closed = False
        self._shutdown_requested = False
        #: ``None`` keeps the work session in memory only (tests, synthetic hosts).
        self._session: SubmissionSessionStore | None = session_store
        self._active_id: str | None = None
        self._session_signature = ""
        self._session_written = -1e9
        self._session_notice = ""
        self._session_restored = False
        self._session_dirty = False

    # ---- registration -----------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "submission.state": self.state,
            "submission.options": self.options,
            "submission.entry": self.entry,
            "submission.add_videos": self.add_videos,
            "submission.remove": self.remove,
            "submission.update": self.update,
            "submission.update_source": self.update_source,
            "submission.reapply": self.reapply,
            "submission.refresh_media": self.refresh_media,
            "submission.apply_tag_group": self.apply_tag_group,
            "submission.recommend": self.recommend,
            "submission.adopt": self.adopt,
            "submission.dismiss_suggestion": self.dismiss_suggestion,
            "submission.validate": self.validate,
            "submission.submit": self.submit,
            "submission.resubmit": self.resubmit,
            "submission.task_to_entry": self.task_to_entry,
            "submission.cancel": self.cancel,
            "submission.remove_task": self.remove_task,
            "submission.clear_finished": self.clear_finished,
            "submission.save_draft": self.save_draft,
            "submission.load_draft": self.load_draft,
            "submission.delete_draft": self.delete_draft,
            "submission.test_login": self.test_login,
            "submission.import_browser": self.import_browser,
            "submission.import_cookie_file": self.import_cookie_file,
            "submission.logout": self.logout,
            "submission.qr_start": self.qr_start,
            "submission.qr_cancel": self.qr_cancel,
            "submission.refresh_categories": self.refresh_categories,
            "submission.set_defaults": self.set_defaults,
            "submission.set_templates": self.set_templates,
            "submission.set_recommendation_options": self.set_recommendation_options,
            "submission.preview_templates": self.preview_templates,
        }
        read_only = {"submission.state", "submission.options", "submission.entry", "submission.validate",
                     "submission.preview_templates"}
        return DomainRegistration(
            name="submission",
            prefixes=("submission.",),
            methods=methods,
            side_effect_methods=frozenset(set(methods) - read_only),
            tick=self.tick,
            bootstrap=self.bootstrap,
            stop=self.stop,
            save=self.save_session,
            close=self.close,
            busy=lambda: self.queue.has_active(),
        )

    def bootstrap(self) -> dict[str, Any]:
        return {"entries": len(self._entries)}

    # ---- services ---------------------------------------------------------------------------
    @staticmethod
    def _default_service(settings: Any) -> Any:
        from media_sink import UploadService

        ffmpeg = ffprobe = None
        try:
            from subforge_app.components import configured_component_resolver

            bundle = configured_component_resolver().resolve("ffmpeg")
            files = {path.name.casefold(): path for path in bundle.files}
            ffmpeg, ffprobe = files.get("ffmpeg.exe"), files.get("ffprobe.exe")
        except Exception:
            logger.warning("FFmpeg 组件未就绪，封面将以原图上传")
        return UploadService(settings, ffmpeg_path=ffmpeg, ffprobe_path=ffprobe)

    def refresh_tools(self) -> None:
        """FFmpeg was (re)installed: build the upload service again so covers use it (not during an upload)."""
        if not self.queue.has_active():
            self._service_obj = None

    def _upload_settings(self) -> Any:
        from dataclasses import replace

        from media_sink import load_upload_settings

        return replace(load_upload_settings(self._settings.group("bili_upload")), default_tags=())

    def _service(self) -> Any:
        if self._service_obj is None:
            self._service_obj = self._service_factory(self._upload_settings())
        return self._service_obj

    def _store(self) -> Any:
        return self._service().credential_store

    def _secrets(self) -> tuple[str, ...]:
        try:
            store = self._store()
            values = (str(Path.home()), str(getattr(store, "directory", "")),
                      str(getattr(store, "credential_path", "")), str(getattr(store, "metadata_path", "")))
        except Exception:
            values = (str(Path.home()),)
        return tuple(value for value in values if value and value != ".")

    def _failure(self, error: object, fallback: str) -> str:
        from media_sink.errors import BiliUploadError

        if isinstance(error, BiliUploadError):
            headline = _safe(error, 300, self._secrets())
            detail = _safe(error.detail, 300, self._secrets())
            return f"{headline}（详情：{detail}）" if detail else headline
        detail = _safe(error, 300, self._secrets()) if error is not None else ""
        return f"{fallback}（详情：{detail}）" if detail else fallback

    # ---- change tracking --------------------------------------------------------------------
    def _mark(self, force: bool = False) -> None:
        self._session_dirty = True
        self._dirty = True
        self._force = self._force or force
        self._revision += 1

    def _queue_changed(self, *args) -> None:
        if args and isinstance(args[0], str):
            self._task_stamps[args[0]] = time.time()  # when the task last changed (wall clock, for display)
        self._mark()

    def _spawn(self, name: str, target: Callable[[], None]) -> threading.Thread:
        def run() -> None:
            try:
                target()
            except Exception:  # a worker must never die silently
                logger.exception("投稿后台任务异常")

        thread = threading.Thread(target=run, name=f"submission-{name}", daemon=True)
        self._threads.add(thread)
        thread.start()
        return thread

    # ---- settings views ---------------------------------------------------------------------
    def _tag_groups(self) -> tuple[TagGroup, ...]:
        return load_tag_groups(self._settings.group("video_form").get("tag_groups"))

    def _templates(self) -> tuple[str, str]:
        group = self._settings.group("video_form")
        return str(group.get("title_template", "")), str(group.get("description_template", ""))

    def _languages(self) -> tuple[str, str]:
        values = self._settings.values()
        return str(values.get("source_lang", "")), str(values.get("target_lang", ""))

    def _category_rows(self) -> list[dict[str, Any]]:
        """Selectable categories: second-level entries, plus first-level ones without children."""
        from media_sink.bili.default_categories import DEFAULT_ARCHIVE_CATEGORIES

        tree = self._categories if self._categories else DEFAULT_ARCHIVE_CATEGORIES
        rows: list[dict[str, Any]] = []
        for parent in tree:
            children = tuple(parent.children)
            if not children:
                # A first-level category without children is its own group (empty ``child_name``).
                rows.append({"tid": int(parent.tid), "name": parent.name, "label": parent.name,
                             "parent_tid": int(parent.tid), "parent_name": parent.name, "child_name": ""})
            for child in children:
                rows.append({"tid": int(child.tid), "name": child.name, "label": f"{parent.name} / {child.name}",
                             "parent_tid": int(parent.tid), "parent_name": parent.name, "child_name": child.name})
        return rows

    def _category_label(self, tid: int) -> str:
        for row in self._category_rows():
            if row["tid"] == tid:
                return row["label"]
        return f"TID {tid}" if tid else ""

    def options(self, payload: dict | None = None) -> dict[str, Any]:
        from media_sink import SUPPORTED_LINES

        upload = self._upload_settings()
        title_template, description_template = self._templates()
        return {
            "categories": self._category_rows(),
            "categories_live": self._categories is not None,
            "categories_note": self._categories_note,
            "tag_groups": [{"name": g.name, "tags": list(g.tags), "default": g.is_default} for g in self._tag_groups()],
            "templates": {"title": title_template, "description": description_template},
            "template_variables": list(TEMPLATE_VARIABLES),
            "defaults": {"default_tid": upload.default_tid, "default_copyright": upload.default_copyright,
                         "default_source": upload.default_source, "line": upload.line, "threads": upload.threads},
            "recommendations": self._recommendation_options(),
            "lines": list(SUPPORTED_LINES),
            "subtitle_languages": [{"code": code, "label": label} for code, label in LANGUAGE_CHOICES],
            "browsers": list(BROWSERS),
            "limits": self._limits(),
        }

    def _recommendation_options(self) -> dict[str, bool]:
        """The saved ``bili_recommendations`` switches (shared with the Qt settings page)."""
        group = self._settings.group("bili_recommendations")

        def flag(name: str) -> bool:
            value = group.get(name, True)
            return value if isinstance(value, bool) else True

        return {"auto_title": group.get("auto_title") is True,
                "auto_category": flag("auto_category"), "auto_tags": flag("auto_tags"),
                "compact_prompt": flag("compact_prompt")}

    def set_recommendation_options(self, payload: dict) -> dict[str, Any]:
        """P02/P03: automatic suggestion requests and the compact system prompt."""
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes \
                or set(changes) - {"auto_title", "auto_category", "auto_tags", "compact_prompt"} \
                or any(type(value) is not bool for value in changes.values()):
            raise ProtocolError("invalid_setting", "投稿推荐选项必须是开关值。")
        self._settings.update_groups({"bili_recommendations": dict(changes)})
        self._mark(force=True)
        return self.options()

    @staticmethod
    def _limits() -> dict[str, int]:
        from media_sink import MAX_DESCRIPTION_LENGTH, MAX_TAG_COUNT, MAX_TAG_LENGTH, MAX_TITLE_LENGTH

        return {"title": MAX_TITLE_LENGTH, "description": MAX_DESCRIPTION_LENGTH,
                "tag_count": MAX_TAG_COUNT, "tag_length": MAX_TAG_LENGTH}

    # ---- entries ----------------------------------------------------------------------------
    def _require_entry(self, payload: dict) -> Entry:
        entry = self._entries.get(payload.get("entry_id")) if isinstance(payload.get("entry_id"), str) else None
        if entry is None:
            raise ProtocolError("entry_not_found", "该稿件已不存在，请重新选择。")
        return entry

    def _render_values(self, entry: Entry) -> dict[str, str]:
        source = entry.source
        return normalize_render_values({
            "name": source["uploader"], "handle": source["handle"], "title": source["title"],
            "TRtitle": source["translated_title"], "url": source["url"], "desc": source["description"],
        })

    def _reapply(self, entry: Entry, fields: tuple[str, ...] = ("title", "desc")) -> None:
        """Re-render the templates into the fields that still follow the source (never manual ones)."""
        title_template, description_template = self._templates()
        values = self._render_values(entry)
        rendered = render_result(title_template, description_template, values)
        if "title" in fields and entry.follow["title"]:
            title = rendered.title.strip() or Path(entry.video_path).stem
            entry.title = title
        if "desc" in fields and entry.follow["desc"]:
            entry.desc = rendered.description

    def _default_tags(self, entry: Entry) -> list[str]:
        values = self._render_values(entry)
        tags: list[str] = []
        for group in self._tag_groups():
            if group.is_default:
                text = ",".join(render_template(tag, values)[0] for tag in group.tags)
                tags = list(merge_tags([], parse_tag_text(text)))
        return tags

    def _new_entry(self, video_path: str = "") -> Entry:
        upload = self._upload_settings()
        entry = Entry(entry_id=uuid.uuid4().hex, video_path=video_path)
        entry.tid = int(upload.default_tid)
        entry.copyright = int(upload.default_copyright)
        entry.source_text = upload.default_source.strip() if entry.copyright == 2 else ""
        entry.title = Path(video_path).stem if video_path else ""
        return entry

    def _register(self, entry: Entry) -> None:
        if len(self._entries) >= MAX_ENTRIES:
            raise ProtocolError("entry_limit", f"稿件数量已达上限 {MAX_ENTRIES}，请先移除不需要的稿件。")
        self._entries[entry.entry_id] = entry
        self._order.append(entry.entry_id)
        self._reapply(entry)
        entry.tags = self._default_tags(entry)
        self._start_media_scan(entry)
        self._mark(force=True)

    def add_videos(self, payload: dict) -> dict[str, Any]:
        paths = payload.get("paths")
        if not isinstance(paths, list) or not paths or len(paths) > 100:
            raise ProtocolError("invalid_argument", "请选择 1 到 100 个视频文件。")
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        known = {os.path.normcase(os.path.abspath(e.video_path)) for e in self._entries.values() if e.video_path}
        for raw in paths:
            if not isinstance(raw, str) or not Path(raw).is_absolute():
                skipped.append({"path": str(raw)[:260], "message": "必须是绝对路径。"})
                continue
            if Path(raw).suffix.lower() not in VIDEO_SUFFIXES:
                skipped.append({"path": raw, "message": "不是支持的视频文件。"})
                continue
            if not Path(raw).is_file():
                skipped.append({"path": raw, "message": "文件不存在。"})
                continue
            key = os.path.normcase(os.path.abspath(raw))
            if key in known:
                skipped.append({"path": raw, "message": "已在稿件列表中。"})
                continue
            entry = self._new_entry(raw)
            try:
                self._register(entry)
            except ProtocolError as error:
                skipped.append({"path": raw, "message": error.message})
                break
            known.add(key)
            added.append(entry.entry_id)
        return {"added": added, "skipped": skipped, "state": self._state_view(), "entry_id": added[0] if added else None}

    def remove(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        if entry.rec_cancel is not None:
            entry.rec_cancel.set()
        entry.media_scan += 1  # a pending scan result is now stale
        entry.rec_token += 1
        del self._entries[entry.entry_id]
        self._order.remove(entry.entry_id)
        self._mark(force=True)
        return {"state": self._state_view()}

    # ---- entry views ------------------------------------------------------------------------
    def _meta(self, entry: Entry) -> ArchiveMeta:
        return ArchiveMeta(
            title=entry.title, tid=int(entry.tid), tags=tuple(entry.tags), copyright=int(entry.copyright),
            source=entry.source_text, desc=entry.desc, dynamic=entry.dynamic, cover_path=entry.cover_path,
            open_subtitle=bool(entry.open_subtitle))

    def _selection(self, entry: Entry) -> UploadSelection:
        return UploadSelection(
            video_path=entry.video_path,
            subtitles=tuple(SubtitleTrack(path=t["path"], lan=t["lan"]) for t in entry.subtitles))

    def _validation(self, entry: Entry, check_files: bool = False) -> dict[str, Any]:
        result = validate_snapshot(self._meta(entry), self._selection(entry), check_files=check_files)
        issues = [{"field": classify_issue(error), "message": error} for error in result.errors]
        order = [key for key, _words in ISSUE_FIELDS] + ["other"]
        fields = sorted({issue["field"] for issue in issues}, key=order.index)
        return {"valid": result.valid, "errors": list(result.errors), "warnings": list(result.warnings),
                "files_checked": check_files, "issues": issues, "issue_fields": fields}

    def _summary(self, entry: Entry) -> dict[str, Any]:
        validation = self._validation(entry)
        return {"entry_id": entry.entry_id, "revision": entry.revision, "video_name": Path(entry.video_path).name,
                "title": entry.title[:120], "valid": validation["valid"], "issue_count": len(validation["errors"]),
                "has_suggestion": self._has_candidates(entry), "recommending": entry.recommending,
                "draft_id": entry.draft_id, "last_task_id": entry.last_task_id}

    @staticmethod
    def _suggestion_view(entry: Entry) -> dict[str, Any] | None:
        """The stored suggestion with ``state`` (ok/empty/failed/cancelled) and ``error`` always present."""
        suggestion = entry.suggestion
        if suggestion is None:
            return None
        view = dict(suggestion)
        view.setdefault("state", "ok")
        view.setdefault("error", "")
        view.setdefault("requested_kinds", list(view.get("kinds", [])))
        return view

    @staticmethod
    def _has_candidates(entry: Entry) -> bool:
        """True while the entry holds LLM candidates that can still be adopted (failed/empty ones cannot)."""
        suggestion = entry.suggestion
        return suggestion is not None and suggestion.get("state", "ok") == "ok" and bool(suggestion.get("kinds"))

    def _detail(self, entry: Entry) -> dict[str, Any]:
        return {
            "entry_id": entry.entry_id, "revision": entry.revision, "video_path": entry.video_path,
            "video_name": Path(entry.video_path).name,
            "source": dict(entry.source),
            "meta": {"title": entry.title, "desc": entry.desc, "tid": entry.tid, "tid_label": self._category_label(entry.tid),
                     "tags": list(entry.tags), "copyright": entry.copyright, "source": entry.source_text,
                     "dynamic": entry.dynamic, "cover_path": entry.cover_path, "open_subtitle": entry.open_subtitle},
            "subtitles": [{"path": t["path"], "lan": t["lan"], "name": Path(t["path"]).name} for t in entry.subtitles],
            "follow": dict(entry.follow),
            "validation": self._validation(entry),
            "suggestion": self._suggestion_view(entry), "recommending": entry.recommending,
            "media_note": entry.media_note, "draft_id": entry.draft_id, "last_task_id": entry.last_task_id,
            "title_length": len(entry.title.strip()),
            "description_length": sum(1 for ch in entry.desc if not ch.isspace()),
            "resume": {"from_task_id": entry.from_task_id, "has_resume": entry.resume is not None,
                       "published_hint": entry.published_hint},
        }

    def entry(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        if self._active_id != entry.entry_id:
            self._active_id = entry.entry_id  # the entry that was open comes back after a restart
            self._session_dirty = True
        return self._detail(entry)

    # ---- editing ----------------------------------------------------------------------------
    def update(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        fields = payload.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise ProtocolError("invalid_argument", "请提供要修改的稿件字段。")
        expected = payload.get("expected_revision")
        if expected is not None and expected != entry.revision:
            raise ProtocolError("revision_conflict", "稿件已被其它操作修改，请刷新后再编辑。", actions=("refresh",))
        staged: dict[str, Any] = {}
        for key, value in fields.items():
            if key in {"title", "desc", "dynamic", "source"}:
                limit = {"title": 500, "desc": 20000, "dynamic": 2000, "source": 500}[key]
                if not isinstance(value, str) or len(value) > limit or "\x00" in value:
                    raise ProtocolError("invalid_argument", f"字段 {key} 必须是不超过 {limit} 字符的文字。")
                staged[key] = value.replace("\r\n", "\n").replace("\r", "\n") if key in {"desc", "dynamic"} else value.replace("\n", " ")
            elif key == "tid":
                if type(value) is not int or not 0 <= value <= 100000:
                    raise ProtocolError("invalid_argument", "分区必须是有效的 TID。")
                staged[key] = value
            elif key == "copyright":
                if value not in (1, 2) or type(value) is not int:
                    raise ProtocolError("invalid_argument", "版权类型只能是 1（自制）或 2（转载）。")
                staged[key] = value
            elif key == "tags":
                if isinstance(value, str):
                    value = list(parse_tag_text(value))
                if not isinstance(value, list) or len(value) > 100 or any(not isinstance(t, str) for t in value):
                    raise ProtocolError("invalid_argument", "标签必须是文字列表。")
                staged[key] = [t.strip() for t in value if t.strip()]
            elif key == "cover_path":
                if not isinstance(value, str) or len(value) > 1024 or (value and not Path(value).is_absolute()):
                    raise ProtocolError("invalid_argument", "封面必须是绝对路径或留空。")
                staged[key] = value.strip()
            elif key == "open_subtitle":
                if type(value) is not bool:
                    raise ProtocolError("invalid_argument", "字幕协作选项必须是开关值。")
                staged[key] = value
            elif key == "subtitles":
                staged[key] = self._check_subtitles(value)
            else:
                raise ProtocolError("invalid_argument", f"不能修改字段 {key}。")
        for key, value in staged.items():
            if key == "title":
                entry.title = value
                entry.follow["title"] = False  # a human edit wins over templates from now on
            elif key == "desc":
                entry.desc = value
                entry.follow["desc"] = False
            elif key == "source":
                entry.source_text = value
            else:
                setattr(entry, key, value)
                if key in {"tid", "tags"}:
                    entry.manual.add(key)  # a human choice: no automatic LLM request aims at it
        if "copyright" in staged and staged["copyright"] == 2 and not entry.source_text:
            entry.source_text = entry.source["url"] or self._upload_settings().default_source.strip()
        entry.revision += 1
        self._mark(force=True)
        return self._detail(entry)

    @staticmethod
    def _check_subtitles(value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list) or len(value) > 20:
            raise ProtocolError("invalid_argument", "字幕列表无效。")
        result: list[dict[str, str]] = []
        for item in value:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("lan"), str):
                raise ProtocolError("invalid_argument", "字幕项需要路径和语言。")
            path, lan = item["path"].strip(), item["lan"].strip()
            if not path or not Path(path).is_absolute():
                raise ProtocolError("invalid_argument", "字幕路径必须是绝对路径。")
            result.append({"path": path, "lan": lan})
        return result

    def update_source(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        fields = payload.get("fields")
        if not isinstance(fields, dict) or not fields or set(fields) - set(SOURCE_FIELDS):
            raise ProtocolError("invalid_argument", "请提供有效的来源字段。")
        for key, value in fields.items():
            if not isinstance(value, str) or len(value) > 20000 or "\x00" in value:
                raise ProtocolError("invalid_argument", f"来源字段 {key} 无效或过长。")
            entry.source[key] = value
        if "translated_title" in fields:
            # A deliberate clear also wins over later automatic title suggestions.
            entry.manual.add("translated_title")
        if fields.get("url") and entry.copyright == 2 and not entry.source_text:
            entry.source_text = fields["url"].strip()
        self._reapply(entry)
        entry.revision += 1
        if "title" in fields:
            self._maybe_auto_recommend(entry)
        self._mark(force=True)
        return self._detail(entry)

    def reapply(self, payload: dict) -> dict[str, Any]:
        """Let the title and/or description follow the source and templates again."""
        entry = self._require_entry(payload)
        fields = payload.get("fields")
        names = {"title", "desc"} if fields is None else set(fields) if isinstance(fields, list) else None
        if not names or names - {"title", "desc"}:
            raise ProtocolError("invalid_argument", "只能重新套用标题或简介。")
        for name in names:
            entry.follow[name] = True
        self._reapply(entry, tuple(names))
        entry.revision += 1
        self._mark(force=True)
        return self._detail(entry)

    def apply_tag_group(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        groups = self._tag_groups()
        index = payload.get("group_index")
        if type(index) is not int or not 0 <= index < len(groups):
            raise ProtocolError("invalid_argument", "标签组不存在。")
        values = self._render_values(entry)
        rendered = ",".join(render_template(tag, values)[0] for tag in groups[index].tags)
        entry.tags = list(merge_tags(entry.tags, parse_tag_text(rendered)))
        entry.revision += 1
        self._mark(force=True)
        return self._detail(entry)

    def validate(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        return self._validation(entry, check_files=bool(payload.get("check_files", True)))

    # ---- media discovery --------------------------------------------------------------------
    def refresh_media(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        self._start_media_scan(entry)
        return self._detail(entry)

    def _start_media_scan(self, entry: Entry) -> None:
        if not entry.video_path:
            return
        entry.media_scan += 1
        token, entry_id, video = entry.media_scan, entry.entry_id, entry.video_path
        entry.media_note = "正在查找同名封面与字幕…"
        scanner = self._media_scanner

        def work() -> None:
            try:
                if scanner is not None:
                    found = scanner(video)
                else:
                    from subforge_app.file_matching import find_matching_media

                    found = find_matching_media(video)
                self._events.put(("media", entry_id, token, found, None))
            except Exception as error:
                self._events.put(("media", entry_id, token, None, error))

        self._spawn("media-scan", work)

    def _apply_media(self, entry: Entry, found: Any, error: Exception | None) -> None:
        if error is not None or found is None:
            entry.media_note = "查找封面与字幕失败。"
            return
        notes: list[str] = []
        if not entry.cover_path and found.cover and Path(found.cover).is_file():
            entry.cover_path = found.cover
            notes.append("已选用同名封面")
        elif found.cover_ambiguous:
            notes.append("找到多个同样合适的封面，请手动选择")
        source_lang, target_lang = self._languages()
        before = len(entry.subtitles)
        tracks = self._discover_subtitles(entry.video_path, found.subtitles, entry.subtitles,
                                          subtitle_language_for(target_lang), subtitle_language_for(source_lang))
        if len(tracks) > before:
            entry.subtitles = tracks
            notes.append(f"已关联 {len(tracks) - before} 条字幕")
        elif found.subtitles and not entry.subtitles:
            notes.append("找到同名字幕，但无法唯一确定语言，请手动添加")
        entry.media_note = "；".join(notes) if notes else "未找到同名封面或字幕。"
        entry.revision += 1

    @staticmethod
    def _discover_subtitles(video_path: str, paths: Any, existing: list[dict[str, str]],
                            target_lan: str, source_lan: str) -> list[dict[str, str]]:
        """Add uniquely identified translated/source tracks without replacing the user's choices."""
        from subforge_app.file_matching import looks_like_translation_of

        current = [dict(item) for item in existing]
        if not video_path:
            return current
        stem = Path(video_path).stem
        candidates = []
        for raw in paths:
            candidate = Path(raw)
            try:
                if candidate.suffix.lower() == ".srt" and candidate.is_file() and candidate.stat().st_size > 0:
                    candidates.append(candidate)
            except OSError:
                continue
        counts: dict[str, int] = {}
        for candidate in candidates:
            counts[os.path.normcase(candidate.name)] = counts.get(os.path.normcase(candidate.name), 0) + 1
        taken_paths = {os.path.normcase(item["path"]) for item in current}
        taken_languages = {item["lan"] for item in current}
        for lan, is_translation in ((target_lan, True), (source_lan, False)):
            if not lan or lan in taken_languages:
                continue
            matches = [c for c in candidates
                       if looks_like_translation_of(c.name, stem) == is_translation
                       and os.path.normcase(str(c)) not in taken_paths
                       and counts.get(os.path.normcase(c.name), 0) == 1]
            if len(matches) != 1:  # ambiguity is left to the user, not decided by sort order
                continue
            current.append({"path": str(matches[0]), "lan": lan})
            taken_paths.add(os.path.normcase(str(matches[0])))
            taken_languages.add(lan)
        return current

    # ---- hand-off from the online-video domain ----------------------------------------------
    def register_media(self, payload: dict) -> dict[str, Any]:
        """Record a downloaded video (called by the online domain through ``SubmissionHandoff``)."""
        path = str(payload.get("path") or "")
        url = str(payload.get("url") or "")
        existing = None
        key = os.path.normcase(os.path.abspath(path)) if path else ""
        for candidate in self._entries.values():
            if (key and candidate.video_path and os.path.normcase(os.path.abspath(candidate.video_path)) == key) \
                    or (url and candidate.source["url"] == url):
                existing = candidate
                break
        if existing is None:
            if path and Path(path).suffix.lower() not in VIDEO_SUFFIXES:
                return {"registered": False, "message": "不是可投稿的视频文件。"}
            existing = self._new_entry(path)
            for name in SOURCE_FIELDS:
                existing.source[name] = str(payload.get(name) or "")[:20000] if name != "url" else url
            if url and existing.copyright == 2 and not existing.source_text:
                existing.source_text = url
            try:
                self._register(existing)
            except ProtocolError as error:
                return {"registered": False, "message": error.message}
            self._maybe_auto_recommend(existing)
            return {"registered": True, "entry_id": existing.entry_id, "message": "已加入视频投稿列表。"}
        if path and not existing.video_path:
            existing.video_path = path
        for name in SOURCE_FIELDS:
            if payload.get(name) and not existing.source[name]:
                existing.source[name] = str(payload[name])[:20000]
        if existing.source["url"] and existing.copyright == 2 and not existing.source_text:
            existing.source_text = existing.source["url"].strip()
        self._reapply(existing)
        existing.revision += 1
        self._start_media_scan(existing)
        self._maybe_auto_recommend(existing)
        self._mark(force=True)
        return {"registered": True, "entry_id": existing.entry_id, "message": "已更新视频投稿列表中的稿件。"}

    def relocate_media(self, moved: dict[str, str]) -> list[str]:
        """Follow files a package export moved (the Qt page's ``relocate_media``): only explicit old -> new pairs."""
        def key(path: str) -> str:
            return os.path.normcase(os.path.abspath(path))

        lookup = {key(old): str(new) for old, new in (moved or {}).items()
                  if old and new and key(old) != key(str(new))}
        if not lookup:
            return []
        changed: list[str] = []
        for entry in self._entries.values():
            touched = False
            if entry.video_path and key(entry.video_path) in lookup:
                entry.video_path, touched = lookup[key(entry.video_path)], True
            if entry.cover_path and key(entry.cover_path) in lookup:
                entry.cover_path, touched = lookup[key(entry.cover_path)], True
            for track in entry.subtitles:
                if track.get("path") and key(track["path"]) in lookup:
                    track["path"], touched = lookup[key(track["path"])], True
            if touched:
                # Results already queued for the old path must not repopulate stale attachments.
                entry.media_scan += 1
                entry.revision += 1
                changed.append(entry.entry_id)
        if changed:
            self._mark(force=True)
        return changed

    def subtitle_exported(self, video_path: str, subtitle_path: str, *, language: str = "",
                          source_path: str = "") -> list[str]:
        """Follow an export and its source without guessing filenames or creating a new entry.

        A manually attached track in the same language remains the user's choice. A previous export
        from this workflow can be replaced by its successor, including exports outside the video folder.
        The source may have arrived after the initial media scan; carry its actual path as well, including
        the relocated path after packaging, so discarding that scan cannot lose the source track.
        """
        source_lang, target_lang = self._languages()
        candidates = []
        for raw, lan, origin, label in (
            (subtitle_path, language or subtitle_language_for(target_lang), "translation_export", "本次导出的翻译字幕"),
            (source_path, subtitle_language_for(source_lang), "translation_source", "源字幕"),
        ):
            if not raw or not lan:
                continue
            path = Path(raw)
            try:
                if path.suffix.lower() == ".srt" and path.is_file() and path.stat().st_size > 0:
                    candidates.append(({"path": str(path), "lan": lan, "source": origin}, label))
            except OSError:
                continue
        if not candidates:
            return []

        def key(path: str) -> str:
            return os.path.normcase(os.path.abspath(path))

        video_key = key(video_path)
        changed = []
        for entry in self._entries.values():
            if not entry.video_path or key(entry.video_path) != video_key:
                continue
            attached = []
            for track, label in candidates:
                existing = next((item for item in entry.subtitles if item.get("lan") == track["lan"]), None)
                if existing is not None and existing.get("source") != track["source"]:
                    continue
                if any(item is not existing and key(item["path"]) == key(track["path"]) for item in entry.subtitles):
                    continue
                if existing == track:
                    continue
                if existing is not None:
                    existing.update(track)
                else:
                    entry.subtitles.append(dict(track))
                attached.append(label)
            if not attached:
                continue
            entry.media_scan += 1
            entry.media_note = "已关联" + "与".join(attached) + "。"
            entry.revision += 1
            changed.append(entry.entry_id)
        if changed:
            self._mark(force=True)
        return changed

    # ---- LLM recommendations ----------------------------------------------------------------
    def recommend(self, payload: dict) -> dict[str, Any]:
        entry = self._require_entry(payload)
        kinds = payload.get("kinds", ["category", "tags"])
        if not isinstance(kinds, list) or not kinds or set(kinds) - {"title", "category", "tags"}:
            raise ProtocolError("invalid_argument", "请选择要推荐的内容：标题翻译、分区、标签。")
        if entry.recommending:
            raise ProtocolError("task_running", "该稿件的建议请求仍在进行。")
        config = self._api_config()
        if config is None or not config.is_ready():
            raise ProtocolError("api_not_configured", "请先在设置中配置翻译 API（接口地址与模型）。", actions=("open_settings",))
        self._start_recommendation(entry, list(kinds), config, automatic=False)
        return {"requested": True, "entry": self._detail(entry)}

    def _start_recommendation(self, entry: Entry, kinds: list[str], config: Any, *, automatic: bool) -> None:
        title = (entry.source["title"] or entry.title).strip()
        if not title:
            raise ProtocolError("invalid_argument", "稿件还没有标题，无法生成建议。")
        description = entry.source["description"] or entry.desc
        from core.bili_recommendations import CategoryCandidate, TagGroupCandidate

        categories = tuple(CategoryCandidate(row["tid"], row["label"]) for row in self._category_rows())
        groups = self._tag_groups()
        group_candidates = tuple(TagGroupCandidate(i, g.name, g.tags) for i, g in enumerate(groups))
        include_title, include_category, include_tags = "title" in kinds, "category" in kinds, "tags" in kinds
        source_lang, target_lang = self._languages()
        knowledge = self._knowledge_options()
        compact = self._recommendation_options()["compact_prompt"]
        entry.rec_token += 1
        token, revision = entry.rec_token, entry.revision
        cancel = threading.Event()
        entry.rec_cancel = cancel
        entry.recommending = True
        entry.suggestion = None
        recommender = self._recommender
        entry_id = entry.entry_id

        def work() -> None:
            try:
                call = recommender
                if call is None:
                    from core.bili_recommendations import recommend_video_submission as call
                result = call(
                    config, title=title, description=description, source_lang=source_lang, target_lang=target_lang,
                    categories=categories, groups=group_candidates, include_title=include_title,
                    include_category=include_category, include_tags=include_tags, compact_prompt=compact,
                    stop_checker=cancel.is_set, **knowledge)
                self._events.put(("rec", entry_id, token, revision, kinds, groups, result, None, automatic))
            except Exception as error:
                self._events.put(("rec", entry_id, token, revision, kinds, groups, None, error, automatic))

        self._spawn("recommend", work)
        entry.revision += 1
        self._mark(force=True)

    def _maybe_auto_recommend(self, entry: Entry) -> None:
        """P02: once the source title is known, request candidates per the saved switches.

        The result is only ever stored as a candidate (the user adopts it); an entry restored from a session
        or a draft, one with a request in flight, or a field the user already chose by hand is left alone.
        Title suggestions require the separate, initially disabled ``auto_title`` opt-in. Results remain
        candidates: neither a template nor a manually edited field is changed without adoption.
        """
        if self._closed or self._shutdown_requested or entry.passive or entry.recommending:
            return
        if not entry.source["title"].strip() or not self._accepts_tasks():
            return
        options = self._recommendation_options()
        kinds: list[str] = []
        if (options["auto_title"] and "title" not in entry.auto_done
                and not entry.source["translated_title"].strip()
                and "translated_title" not in entry.manual and entry.follow["title"]):
            kinds.append("title")
        if options["auto_category"] and "category" not in entry.auto_done and "tid" not in entry.manual:
            kinds.append("category")
        if options["auto_tags"] and "tags" not in entry.auto_done and "tags" not in entry.manual:
            kinds.append("tags")
        if not kinds:
            return
        try:
            config = self._api_config()
            if config is None or not config.is_ready():
                return
            entry.auto_done.update(kinds)
            self._start_recommendation(entry, kinds, config, automatic=True)
        except ProtocolError:
            return
        except Exception:
            logger.exception("自动请求投稿建议失败")

    def _knowledge_options(self) -> dict[str, Any]:
        """Glossary and proper-noun options frozen like the Qt window does for a request."""
        from subforge_app.run_snapshot import freeze_term_table

        values = self._settings.values()
        glossary = proper = None
        try:
            glossary, proper = self._terms_loader(str(values.get("current_term_preset_id", "")))
        except Exception:
            logger.warning("读取术语预设失败，投稿建议不使用术语表")
        use_glossary, use_proper = bool(values.get("use_glossary", True)), bool(values.get("use_proper_nouns", True))
        from .translation_config import build_translate_config

        config = build_translate_config(values)
        return {
            "glossary": freeze_term_table(glossary) if use_glossary and glossary is not None else None,
            "proper_noun_manager": freeze_term_table(proper) if use_proper and proper is not None else None,
            "glossary_mode": config.glossary_mode,
            "prompt_force_all": config.glossary_prompt_force_all,
            "prompt_similarity": config.glossary_prompt_similarity,
            "prompt_min_matching_chars": config.glossary_prompt_min_matching_chars,
            "proper_noun_prompt_force_all": config.proper_noun_prompt_force_all,
            "proper_noun_prompt_similarity": config.proper_noun_prompt_similarity,
            "proper_noun_prompt_min_matching_chars": config.proper_noun_prompt_min_matching_chars,
        }

    def _apply_recommendation(self, event: tuple) -> None:
        _tag, entry_id, token, revision, kinds, groups, result, error, automatic = event
        entry = self._entries.get(entry_id)
        if entry is None or entry.rec_token != token:
            return  # removed or superseded: the late result belongs to nothing any more
        entry.recommending = False
        entry.rec_cancel = None
        if error is not None:
            failure = self._failure(error, "请求失败")
            entry.media_note = ("自动建议请求失败（可手动重试）：" if automatic else "建议请求失败：") + failure
            if not automatic:
                self._notice = entry.media_note
            # Nothing is adoptable (``kinds`` is empty); the form shows "failed" and offers a retry.
            entry.suggestion = {"requested_revision": revision, "kinds": [], "requested_kinds": list(kinds),
                                "state": "failed", "error": failure}
            entry.revision += 1
            return
        tid = getattr(result, "tid", None)
        valid_tids = {row["tid"] for row in self._category_rows()}
        suggestion: dict[str, Any] = {"requested_revision": revision, "kinds": list(kinds),
                                      "requested_kinds": list(kinds), "state": "ok", "error": ""}
        if "category" in kinds:
            suggestion["tid"] = tid if tid in valid_tids else None
            suggestion["tid_label"] = self._category_label(tid) if tid in valid_tids else ""
        if "tags" in kinds:
            chosen = [groups[i].name for i in getattr(result, "group_ids", ()) if 0 <= i < len(groups)]
            suggestion["group_names"] = chosen
            suggestion["tags"] = list(getattr(result, "tags", ()))
        if "title" in kinds:
            suggestion["translated_title"] = str(getattr(result, "translated_title", "") or "")
        useful = ((("category" in kinds) and bool(suggestion.get("tid")))
                  or (("tags" in kinds) and bool(suggestion.get("tags")))
                  or (("title" in kinds) and bool(suggestion.get("translated_title", "").strip())))
        if not useful:
            suggestion["state"], suggestion["kinds"] = "empty", []
            entry.media_note = "暂无合适建议。"
        else:
            entry.media_note = "已生成建议，请检查后选择采用。"
        entry.suggestion = suggestion
        entry.revision += 1

    def adopt(self, payload: dict) -> dict[str, Any]:
        """Apply (part of) the stored suggestion - the only way an LLM result reaches the form.

        ``kind`` is ``category``, ``tags`` or ``title``. For ``tags`` the optional ``tags`` is a subset of the
        suggested tags (compared like the form compares tags); for ``category`` the optional ``tid`` picks
        another listed category instead of the suggested one. The host still decides what is valid.
        """
        entry = self._require_entry(payload)
        suggestion = entry.suggestion
        kind = payload.get("kind")
        if (suggestion is None or suggestion.get("state", "ok") != "ok" or not suggestion.get("kinds")
                or kind not in {"category", "tags", "title"}):
            raise ProtocolError("invalid_argument", "没有可采用的建议。")
        if kind not in suggestion["kinds"]:
            raise ProtocolError("invalid_argument", "该建议已采用或不存在。")
        subset, override = payload.get("tags"), payload.get("tid")
        if subset is not None and kind != "tags" or override is not None and kind != "category":
            raise ProtocolError("invalid_argument", "只能为对应类型的建议指定标签子集或分区。")
        if kind == "category":
            chosen = suggestion.get("tid")
            if override is not None:
                if type(override) is not int or override not in {row["tid"] for row in self._category_rows()}:
                    raise ProtocolError("invalid_argument", "请选择列表中的有效分区。")
                chosen = override
            if not chosen:
                raise ProtocolError("invalid_argument", "没有可采用的分区建议。")
            entry.tid = int(chosen)
        elif kind == "tags":
            suggested = list(suggestion.get("tags", ()))
            adopted = suggested
            if subset is not None:
                if not isinstance(subset, list) or not subset or len(subset) > 100 or any(not isinstance(t, str) for t in subset):
                    raise ProtocolError("invalid_argument", "请至少选择一个建议标签。")
                known = {tag_identity(t) for t in suggested}
                if any(tag_identity(t) not in known for t in subset):
                    raise ProtocolError("invalid_argument", "只能采用建议中的标签。")
                adopted = [t.strip() for t in subset if t.strip()]
            entry.tags = list(merge_tags(entry.tags, adopted))
        else:
            translated = str(suggestion.get("translated_title") or "").strip()
            if not translated:
                raise ProtocolError("invalid_argument", "没有可采用的标题翻译。")
            entry.source["translated_title"] = translated
            self._reapply(entry, ("title",))
        suggestion["kinds"] = [k for k in suggestion.get("kinds", []) if k != kind]
        if not suggestion["kinds"]:
            entry.suggestion = None
        entry.revision += 1
        self._mark(force=True)
        return self._detail(entry)

    def dismiss_suggestion(self, payload: dict) -> dict[str, Any]:
        """Drop the candidates (or a failed/empty result); cancelling a request in flight leaves ``cancelled``."""
        entry = self._require_entry(payload)
        was_recommending = entry.recommending
        if entry.rec_cancel is not None:
            entry.rec_cancel.set()
        entry.rec_token += 1  # an in-flight result is dropped
        entry.recommending = False
        entry.rec_cancel = None
        entry.suggestion = ({"requested_revision": entry.revision, "kinds": [], "requested_kinds": [],
                             "state": "cancelled", "error": ""} if was_recommending else None)
        entry.revision += 1
        self._mark(force=True)
        return self._detail(entry)

    # ---- submitting -------------------------------------------------------------------------
    def _check_login_ready(self) -> dict[str, Any]:
        view = self._account_view()
        if not view["configured"]:
            raise ProtocolError("not_logged_in", "尚未登录 B 站账号：请先在“账号”页登录或导入凭据。", actions=("open_account",))
        if view["expired"]:
            raise ProtocolError("login_expired", "登录状态已过期，请重新登录。", actions=("open_account",))
        return view

    def _warning_for(self, entry: Entry) -> list[str]:
        warnings: list[str] = []
        if not entry.subtitles:
            warnings.append("未选择 CC 字幕：本次投稿不会附带字幕。")
        else:
            _source, target = self._languages()
            target_code = subtitle_language_for(target)
            if target_code and all(t["lan"] != target_code for t in entry.subtitles):
                warnings.append("没有找到或选择目标语言译文：本次只会附带当前已选字幕。")
        return warnings

    def submit(self, payload: dict) -> dict[str, Any]:
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能开始新的投稿。")
        entry = self._require_entry(payload)
        validation = self._validation(entry, check_files=True)
        if not validation["valid"]:
            return {"status": "invalid", "validation": validation, "message": "稿件未通过校验，请修正后再确认投稿。"}
        view = self._check_login_ready()
        meta, selection = self._meta(entry), self._selection(entry)
        warnings = self._warning_for(entry)
        intro, hint = self._reconfirm_notes(entry.published_hint, entry.resume)
        if hint:
            warnings = [hint, *warnings]
        return self._confirm_and_queue(payload, meta, selection, entry.resume, SUBMIT_SCOPE, view,
                                       extra_warnings=warnings, entry=entry, title=entry.title, intro=intro,
                                       hint=hint)

    @staticmethod
    def _reconfirm_notes(published_hint: str, resume: Any) -> tuple[str, str]:
        """The sentence added to the confirmation of a failed task, and the hint that needs a stronger yes."""
        if published_hint:
            return published_hint + " 仍要再次投稿吗？", published_hint
        if resume is not None:
            return "视频已传到 B 站，将直接重新提交（无需重传）。", ""
        return "", ""

    def _facts(self, meta: ArchiveMeta, selection: UploadSelection, account_view: dict[str, Any]) -> list[dict[str, str]]:
        """Structured rows for the confirmation dialog (file names only, never full paths or credentials)."""
        labels = dict(LANGUAGE_CHOICES)
        uid = str(account_view.get("uid") or "")
        names = [labels.get(track.lan, track.lan) or track.lan for track in selection.subtitles]
        facts = [
            {"label": "账号", "value": f"UID {uid}" if uid else "当前登录账号"},
            {"label": "稿件标题", "value": meta.title[:120]},
            {"label": "视频", "value": Path(selection.video_path).name},
            {"label": "分区", "value": self._category_label(int(meta.tid)) or "未选择"},
            {"label": "类型", "value": "自制" if int(meta.copyright) == 1 else "转载"},
        ]
        if int(meta.copyright) != 1:
            facts.append({"label": "转载来源", "value": _safe(meta.source, 200)})
        facts.append({"label": "封面", "value": Path(meta.cover_path).name if meta.cover_path else "未设置"})
        facts.append({"label": "字幕", "value": f"{len(names)} 条：" + "、".join(names) if names else "不附带字幕（0 条）"})
        return facts

    def _confirm_and_queue(self, payload: dict, meta: ArchiveMeta, selection: UploadSelection, resume: Any,
                           scope_name: str, account_view: dict[str, Any], *, extra_warnings: list[str],
                           entry: Entry | None, title: str, intro: str = "", hint: str = "") -> dict[str, Any]:
        account = self._service().account_identity()
        scope = f"{scope_name}:{_digest(meta, selection, account)}"
        if "decision_id" not in payload:
            decision = self._decisions.create(scope, ("proceed", "cancel"), lifetime=300)
            who = f"账号 UID {account_view.get('uid')}" if account_view.get("uid") else "当前登录账号"
            count = len(selection.subtitles)
            subtitle_summary = f"附带 {count} 条字幕" if count else "不附带字幕（0 条）"
            message = f"即将以 {who} 投稿「{title[:60]}」；{subtitle_summary}。投稿后不可由本程序撤回；确认后加入投稿队列。"
            if intro:
                message += " " + intro
            proceed = "我已确认不存在，仍要投稿" if hint else "确认投稿"
            return {"status": "needs_decision", "decision": decision, "kind": "submit",
                    "message": message, "warnings": extra_warnings,
                    "facts": self._facts(meta, selection, account_view), "labels": {"proceed": proceed}}
        choice = self._decisions.consume(payload["decision_id"], scope)
        if choice == "cancel":
            return {"status": "cancelled"}
        task_id = self.queue.submit(self._service(), meta, selection, resume=resume, account=account)
        if task_id is None:
            raise ProtocolError("duplicate_task", "相同稿件已在投稿队列中，未重复加入。")
        if entry is not None:
            entry.last_task_id = task_id
            entry.resume, entry.published_hint, entry.from_task_id = None, "", ""  # consumed by this task
        self._mark(force=True)
        return {"status": "queued", "task_id": task_id, "state": self._state_view()}

    def _task(self, payload: dict) -> Any:
        task_id = payload.get("task_id")
        task = self.queue.task(task_id) if isinstance(task_id, str) else None
        if task is None:
            raise ProtocolError("task_not_found", "该投稿任务已不存在。")
        return task

    def resubmit(self, payload: dict) -> dict[str, Any]:
        """Re-confirm a failed task. A task whose result is unknown needs an explicit new decision."""
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能开始新的投稿。")
        task = self._task(payload)
        if task.effective_state.value not in {"failed", "cancelled"}:
            raise ProtocolError("invalid_task_state", "只有失败或已取消的任务可以重新确认。")
        view = self._check_login_ready()
        warnings = self._warning_for_selection(task.selection)
        intro, hint = self._reconfirm_notes(task.published_hint, task.failed_resume)
        if hint:
            warnings = [hint, *warnings]
        return self._confirm_and_queue(payload, task.meta, task.selection, task.failed_resume,
                                       SUBMIT_SCOPE, view, extra_warnings=warnings, entry=None,
                                       title=task.meta.title, intro=intro, hint=hint)

    def task_to_entry(self, payload: dict) -> dict[str, Any]:
        """Load a failed or cancelled task back into the form so it can be edited before it is sent again.

        Nothing is queued: the new entry carries the task's metadata and files, the uploaded parts the task left
        behind (so the video is not sent twice) and, for a task whose result is unknown, the warning that makes
        the next submit ask for a stronger confirmation. The task itself stays in the queue.
        """
        task = self._task(payload)
        if task.effective_state.value not in {"failed", "cancelled"} or task.worker is not None:
            raise ProtocolError("invalid_task_state", "只有失败或已取消的任务可以载回表单。")
        for existing in self._entries.values():
            if existing.from_task_id == task.task_id:
                return {"entry_id": existing.entry_id, "already_open": True, "state": self._state_view(),
                        "resume": self._detail(existing)["resume"]}
        if len(self._entries) >= MAX_ENTRIES:
            raise ProtocolError("entry_limit", f"稿件数量已达上限 {MAX_ENTRIES}，请先移除不需要的稿件。")
        meta, selection = task.meta, task.selection
        entry = Entry(entry_id=uuid.uuid4().hex, video_path=selection.video_path)
        entry.title, entry.desc, entry.tid = meta.title, meta.desc, int(meta.tid)
        entry.tags, entry.copyright, entry.source_text = list(meta.tags), int(meta.copyright), meta.source
        entry.dynamic, entry.cover_path, entry.open_subtitle = meta.dynamic, meta.cover_path, bool(meta.open_subtitle)
        entry.subtitles = [{"path": t.path, "lan": t.lan} for t in selection.subtitles]
        entry.follow = {"title": False, "desc": False}  # the text that failed stays exactly as it was
        entry.manual = {"tid", "tags"}  # a human choice: no automatic LLM request aims at it
        entry.passive = True
        entry.from_task_id = task.task_id
        entry.resume = task.failed_resume
        entry.published_hint = task.published_hint
        if entry.resume is not None:
            entry.media_note = "上次视频已上传完成，修改后重新提交将不会重复上传视频。"
        self._entries[entry.entry_id] = entry
        self._order.append(entry.entry_id)
        self._active_id = entry.entry_id
        self._mark(force=True)
        return {"entry_id": entry.entry_id, "already_open": False, "state": self._state_view(),
                "resume": self._detail(entry)["resume"]}

    def _warning_for_selection(self, selection: UploadSelection) -> list[str]:
        return [] if selection.subtitles else ["未选择 CC 字幕：本次投稿不会附带字幕。"]

    def cancel(self, payload: dict) -> dict[str, Any]:
        task = self._task(payload)
        if not self.queue.cancel(task.task_id):
            raise ProtocolError("invalid_task_state", "该任务已结束，不能取消。")
        self._mark(force=True)
        return {"state": self._state_view()}

    def remove_task(self, payload: dict) -> dict[str, Any]:
        task = self._task(payload)
        if not self.queue.remove(task.task_id):
            raise ProtocolError("invalid_task_state", "只能移除已结束的任务。")
        self._mark(force=True)
        return {"state": self._state_view()}

    def clear_finished(self, payload: dict | None = None) -> dict[str, Any]:
        # A failed task whose result is unknown stays: it carries the "please verify" warning.
        for task in list(self.queue.tasks()):
            if task.is_terminal and not task.published_hint:
                self.queue.remove(task.task_id)
        self._mark(force=True)
        return {"state": self._state_view()}

    # ---- drafts -----------------------------------------------------------------------------
    def _draft_rows(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._drafts_cache is None or refresh:
            loaded = self._drafts.load_detailed()
            self._drafts_degraded = ("草稿文件无法读取，已" + (f"备份为 {Path(loaded.backup_path).name}" if loaded.backup_path else "保持原样")
                                     + "；在恢复前不会覆盖它。") if loaded.degraded else ""
            rows = []
            for draft in sorted(loaded.drafts, key=lambda d: d.updated_at, reverse=True):
                rows.append({"draft_id": draft.draft_id, "title": draft.meta.title[:120],
                             "video_name": Path(draft.selection.video_path).name, "updated_at": draft.updated_at})
            self._drafts_cache = rows
        return self._drafts_cache

    def save_draft(self, payload: dict) -> dict[str, Any]:
        from subforge_app.bili_drafts import BiliDraft, new_draft_id

        entry = self._require_entry(payload)
        draft_id = entry.draft_id or new_draft_id()
        draft = BiliDraft(draft_id, self._meta(entry), self._selection(entry), time.time())
        if not self._drafts.upsert(draft):
            raise ProtocolError("draft_save_failed", "草稿未能写入磁盘，请检查本地数据目录权限后重试。", actions=("retry",))
        entry.draft_id = draft_id
        self._drafts_cache = None
        self._mark(force=True)
        return {"draft_id": draft_id, "state": self._state_view(), "entry": self._detail(entry)}

    def load_draft(self, payload: dict) -> dict[str, Any]:
        draft_id = payload.get("draft_id")
        draft = next((d for d in self._drafts.load() if d.draft_id == draft_id), None)
        if draft is None:
            raise ProtocolError("draft_not_found", "该草稿已不存在。")
        for existing in self._entries.values():
            if existing.draft_id == draft_id:
                return {"entry_id": existing.entry_id, "state": self._state_view(), "already_open": True}
        entry = Entry(entry_id=uuid.uuid4().hex, video_path=draft.selection.video_path)
        entry.title, entry.desc, entry.tid = draft.meta.title, draft.meta.desc, int(draft.meta.tid)
        entry.tags, entry.copyright, entry.source_text = list(draft.meta.tags), int(draft.meta.copyright), draft.meta.source
        entry.dynamic, entry.cover_path, entry.open_subtitle = draft.meta.dynamic, draft.meta.cover_path, draft.meta.open_subtitle
        entry.subtitles = [{"path": t.path, "lan": t.lan} for t in draft.selection.subtitles]
        entry.follow = {"title": False, "desc": False}  # a restored draft keeps the saved text as written
        entry.draft_id = draft_id
        entry.passive = True
        if len(self._entries) >= MAX_ENTRIES:
            raise ProtocolError("entry_limit", f"稿件数量已达上限 {MAX_ENTRIES}。")
        self._entries[entry.entry_id] = entry
        self._order.append(entry.entry_id)
        self._mark(force=True)
        return {"entry_id": entry.entry_id, "state": self._state_view(), "already_open": False}

    def delete_draft(self, payload: dict) -> dict[str, Any]:
        draft_id = payload.get("draft_id")
        if not isinstance(draft_id, str) or not any(d.draft_id == draft_id for d in self._drafts.load()):
            raise ProtocolError("draft_not_found", "该草稿已不存在。")
        if not self._drafts.remove(draft_id):
            raise ProtocolError("draft_save_failed", "草稿未能删除，请稍后重试。", actions=("retry",))
        for entry in self._entries.values():
            if entry.draft_id == draft_id:
                entry.draft_id = ""
        self._drafts_cache = None
        self._mark(force=True)
        return {"state": self._state_view()}

    # ---- account ----------------------------------------------------------------------------
    def _account_view(self) -> dict[str, Any]:
        if self._account_cache is None:
            try:
                store = self._store()
                configured = bool(store.exists())
                metadata = store.load_metadata() if configured else {}
                view = {
                    "configured": configured, "expired": bool(store.is_expired()) if configured else False,
                    "uid": str(metadata.get("dede_user_id") or ""), "source": str(metadata.get("source") or ""),
                    "saved_at": str(metadata.get("saved_at") or ""),
                }
            except Exception as error:
                view = {"configured": False, "expired": False, "uid": "", "source": "", "saved_at": "",
                        "error": _safe(error, 200)}
            self._account_cache = view
        return {**self._account_cache, "verified": self._verified, "busy": self._account_busy,
                "message": self._account_note}

    def _account_job(self, label: str, operation: Callable[[], Any], kind: str) -> dict[str, Any]:
        if self._account_busy or self._qr is not None and self._qr.get("state") in {"requesting", "waiting", "scanned"}:
            raise ProtocolError("task_running", "账号操作正在进行，请稍候。")
        self._account_busy = True
        self._account_token += 1
        token = self._account_token
        self._account_note = f"正在{label}…"
        self._verified = None if kind != "test" else self._verified

        def work() -> None:
            try:
                self._events.put(("account", token, kind, operation(), None))
            except Exception as error:
                self._events.put(("account", token, kind, None, error))

        self._spawn("account", work)
        self._mark(force=True)
        return {"started": True, "state": self._state_view()}

    def test_login(self, payload: dict | None = None) -> dict[str, Any]:
        return self._account_job("测试登录", lambda: self._service().check_login(), "test")

    def import_browser(self, payload: dict) -> dict[str, Any]:
        browser = payload.get("browser")
        if browser not in BROWSERS:
            raise ProtocolError("invalid_argument", "请选择受支持的浏览器。")

        def operation() -> tuple[dict, str]:
            extractor = self._browser_extractor
            if extractor is None:
                from media_sink.bili.credential import extract_from_browser as extractor
            return extractor(browser), f"browser:{browser}"

        return self._account_job("从浏览器导入登录状态", operation, "import")

    def import_cookie_file(self, payload: dict) -> dict[str, Any]:
        path = payload.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ProtocolError("invalid_argument", "请选择存在的 cookies.txt 文件。")
        return self._account_job("导入 Cookie 文件", lambda: (path, "cookies.txt"), "import")

    def logout(self, payload: dict) -> dict[str, Any]:
        """Delete the stored credential (the front end asks the user first)."""
        if self.queue.has_active():
            raise ProtocolError("task_running", "有投稿任务正在进行，请等它们结束后再退出登录。")
        self._invalidate_account_jobs()
        self._store().clear()
        self._verified = None
        self._account_cache = None
        self._account_note = "已退出登录，本地凭据已删除。"
        self._mark(force=True)
        return {"state": self._state_view()}

    # ---- QR login ---------------------------------------------------------------------------
    def qr_start(self, payload: dict | None = None) -> dict[str, Any]:
        if self._account_busy or (self._qr is not None and self._qr.get("state") in {"requesting", "waiting", "scanned"}):
            raise ProtocolError("task_running", "账号操作正在进行，请稍候。")
        self._qr_token += 1
        token = self._qr_token
        cancel = threading.Event()
        self._qr_cancel = cancel
        self._qr = {"token": token, "state": "requesting", "rows": None, "message": "正在获取二维码…", "started": self._clock()}
        self._verified = None

        def work() -> None:
            from subforge_app.qr_matrix import encode_text

            requester, poller = self._qr_requester, self._qr_poller
            if requester is None or poller is None:
                from media_sink.bili.qrcode_login import poll_qrcode, request_qrcode

                requester, poller = requester or request_qrcode, poller or poll_qrcode
            client = None
            session = None
            try:
                client = self._service().client_factory()
                session = requester(client)
                matrix = encode_text(session.url, "M")
                self._events.put(("qr", token, "waiting", matrix.rows, None))
                while True:
                    if cancel.is_set():
                        self._events.put(("qr", token, "cancelled", None, None))
                        return
                    result = poller(client, session)
                    state = result.state.value
                    if state == "success":
                        self._events.put(("qr", token, "success", dict(result.cookies), None))
                        return
                    self._events.put(("qr", token, state, matrix.rows if state in {"waiting", "scanned"} else None, None))
                    if result.is_final:
                        return
                    cancel.wait(QR_POLL_SECONDS)
            except Exception as error:
                secrets = tuple(session.secrets) if session is not None else ()
                text = redact_text(self._failure(error, "扫码登录失败"), extra_secrets=secrets)
                self._events.put(("qr", token, "failed", None, text))
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass

        self._spawn("qr", work)
        self._mark(force=True)
        return {"started": True, "state": self._state_view()}

    def qr_cancel(self, payload: dict | None = None) -> dict[str, Any]:
        if self._qr_cancel is not None:
            self._qr_cancel.set()
        if self._qr is not None and self._qr["state"] in {"requesting", "waiting", "scanned"}:
            self._qr = {**self._qr, "state": "cancelled", "rows": None, "message": "已取消扫码登录。"}
            self._qr_token += 1  # later events of the cancelled attempt are ignored
        self._mark(force=True)
        return {"state": self._state_view()}

    def _apply_qr(self, token: int, state: str, rows: Any, message: str | None) -> None:
        if token != self._qr_token or self._qr is None or self._closed:
            return
        if state == "success":
            try:
                self._store().save_from(rows, source="qrcode")
            except Exception:
                state, rows, message = "failed", None, "保存登录状态失败，请重试。"
            else:
                rows = None
        labels = {"waiting": "请使用哔哩哔哩手机客户端扫描二维码。", "scanned": "已扫描，请在手机上确认登录。",
                  "expired": "二维码已过期，请重新获取。", "cancelled": "已取消扫码登录。",
                  "success": "扫码登录成功，凭据已保存。", "failed": message or "扫码登录失败。"}
        self._qr = {**self._qr, "state": state, "rows": list(rows) if rows else None, "message": labels.get(state, state)}
        if state == "success":
            self._account_cache = None
            self._account_note = "扫码登录成功，凭据已保存；可点击“测试登录”核对账号。"
        if state in {"success", "expired", "cancelled", "failed"}:
            self._qr = {**self._qr, "rows": None}

    # ---- categories -------------------------------------------------------------------------
    def refresh_categories(self, payload: dict | None = None) -> dict[str, Any]:
        if self._categories_busy:
            raise ProtocolError("task_running", "投稿分区正在刷新。")
        self._categories_busy = True
        self._categories_note = "正在刷新投稿分区…"

        def work() -> None:
            try:
                fetcher = self._categories_fetcher
                if fetcher is not None:
                    result = fetcher(self._service())
                else:
                    from media_sink.bili.categories import fetch_archive_categories

                    service = self._service()
                    store = service.credential_store
                    cookies = store.ensure_usable() if store.exists() else None
                    result = fetch_archive_categories(service.client_factory, cookies)
                self._events.put(("categories", tuple(result), None))
            except Exception as error:
                self._events.put(("categories", None, error))

        self._spawn("categories", work)
        self._mark(force=True)
        return {"started": True}

    # ---- defaults & templates ---------------------------------------------------------------
    def set_defaults(self, payload: dict) -> dict[str, Any]:
        from media_sink import SUPPORTED_LINES

        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ProtocolError("invalid_argument", "请提供要修改的投稿默认值。")
        group: dict[str, Any] = {}
        for key, value in changes.items():
            if key == "default_tid" and type(value) is int and 1 <= value <= 100000:
                group[key] = value
            elif key == "default_copyright" and type(value) is int and value in (1, 2):
                group[key] = value
            elif key == "default_source" and isinstance(value, str) and len(value) <= 500:
                group[key] = value.strip()
            elif key == "line" and value in SUPPORTED_LINES:
                group[key] = value
            elif key == "threads" and type(value) is int and 1 <= value <= 16:
                group[key] = value
            else:
                raise ProtocolError("invalid_setting", f"投稿默认值 {key} 无效。")
        self._settings.update_groups({"bili_upload": group})
        # Existing tasks retain their service; new tasks receive a service built
        # from the updated settings even while those tasks are still running.
        self._service_obj = None
        self._mark(force=True)
        return self.options()

    def set_templates(self, payload: dict) -> dict[str, Any]:
        group: dict[str, Any] = {}
        for key, name in (("title_template", "title"), ("description_template", "description")):
            if name in payload:
                value = payload[name]
                if not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
                    raise ProtocolError("invalid_setting", "模板必须是不超过 4000 字符的文字。")
                group[key] = value.replace("\r\n", "\n")
        if "tag_groups" in payload:
            raw = payload["tag_groups"]
            if not isinstance(raw, list) or len(raw) > 50 or any(not isinstance(i, dict) for i in raw):
                raise ProtocolError("invalid_setting", "标签组格式无效。")
            groups = normalize_tag_groups(TagGroup(str(i.get("name", "")), tuple(parse_tag_text(",".join(map(str, i.get("tags", []))))),
                                                   i.get("default") is True) for i in raw)
            group["tag_groups"] = tag_groups_to_mapping(groups)
        if not group:
            raise ProtocolError("invalid_argument", "请提供要修改的模板或标签组。")
        self._settings.update_groups({"video_form": group})
        if "title_template" in group or "description_template" in group:
            for entry in self._entries.values():
                self._reapply(entry)
                entry.revision += 1
        self._mark(force=True)
        return self.options()

    # ---- work session (P01) -----------------------------------------------------------------
    @staticmethod
    def _entry_record(entry: Entry) -> dict[str, Any]:
        suggestion = entry.suggestion
        try:
            json.dumps(suggestion)
        except (TypeError, ValueError):
            suggestion = None
        return {
            "entry_id": entry.entry_id, "video_path": entry.video_path, "source": dict(entry.source),
            "title": entry.title, "desc": entry.desc, "tid": entry.tid, "tags": list(entry.tags),
            "copyright": entry.copyright, "source_text": entry.source_text, "dynamic": entry.dynamic,
            "cover_path": entry.cover_path, "open_subtitle": entry.open_subtitle,
            "subtitles": [dict(item) for item in entry.subtitles], "follow": dict(entry.follow),
            "draft_id": entry.draft_id, "suggestion": suggestion, "manual": sorted(entry.manual),
            "auto_done": sorted(entry.auto_done),
        }

    @staticmethod
    def _entry_from_record(raw: Any) -> Entry | None:
        """Rebuild an entry from a stored record; anything malformed is dropped rather than guessed."""
        try:
            entry_id = raw["entry_id"]
            if not isinstance(entry_id, str) or not 8 <= len(entry_id) <= 64:
                return None
            video_path = raw.get("video_path", "")
            if not isinstance(video_path, str) or len(video_path) > 1024:
                return None
            entry = Entry(entry_id=entry_id, video_path=video_path)
            source = raw.get("source", {})
            for name in SOURCE_FIELDS:
                value = source.get(name, "") if isinstance(source, dict) else ""
                entry.source[name] = value[:20000] if isinstance(value, str) else ""
            for name, limit in (("title", 500), ("desc", 20000), ("source_text", 500), ("dynamic", 2000),
                                ("cover_path", 1024), ("draft_id", 128)):
                value = raw.get(name, "")
                setattr(entry, name, value[:limit] if isinstance(value, str) else "")
            tid = raw.get("tid", 0)
            entry.tid = tid if type(tid) is int and 0 <= tid <= 100000 else 0
            copyright_value = raw.get("copyright")
            entry.copyright = copyright_value if type(copyright_value) is int and copyright_value in (1, 2) else 2
            tags = raw.get("tags", [])
            entry.tags = [t.strip() for t in tags[:100] if isinstance(t, str) and t.strip()] if isinstance(tags, list) else []
            entry.open_subtitle = raw.get("open_subtitle") is True
            subtitles = raw.get("subtitles", [])
            entry.subtitles = [{"path": t["path"], "lan": t["lan"],
                                **({"source": t["source"]} if t.get("source") in ("translation_export", "translation_source") else {})}
                               for t in subtitles[:20]
                               if isinstance(t, dict) and isinstance(t.get("path"), str) and isinstance(t.get("lan"), str)
                               and t["path"]] if isinstance(subtitles, list) else []
            follow = raw.get("follow", {})
            entry.follow = ({"title": follow.get("title") is True, "desc": follow.get("desc") is True}
                            if isinstance(follow, dict) else {"title": False, "desc": False})
            suggestion = raw.get("suggestion")
            entry.suggestion = suggestion if isinstance(suggestion, dict) else None
            manual = raw.get("manual", [])
            entry.manual = {m for m in manual if m in {"tid", "tags", "translated_title"}} if isinstance(manual, list) else set()
            auto_done = raw.get("auto_done", [])
            entry.auto_done = {m for m in auto_done if m in {"title", "category", "tags"}} if isinstance(auto_done, list) else set()
            entry.passive = True  # nothing is requested automatically for a restored entry
            return entry
        except (KeyError, TypeError, AttributeError):
            return None

    def _session_payload(self) -> tuple[list[dict[str, Any]], str | None]:
        entries = [self._entry_record(self._entries[i]) for i in self._order if i in self._entries]
        active = self._active_id if self._active_id in self._entries else None
        return entries, active

    def restore(self) -> None:
        """Reload the entries of the previous run (called once by ``restore_state`` after maintenance)."""
        if self._session is None or self._session_restored:
            return
        self._session_restored = True
        loaded = self._session.load()
        if loaded.status == "unreadable":
            self._session_notice = "投稿会话文件无法读取，原文件已保留；本次的稿件修改不会自动保存。"
            self._mark(force=True)
            return
        if loaded.status == "recovered_backup":
            self._session_notice = "投稿会话文件已损坏，已显示备份；原文件已保留，本次的修改不会自动保存。"
        for raw in loaded.entries[:MAX_ENTRIES]:
            entry = self._entry_from_record(raw)
            if entry is None or entry.entry_id in self._entries:
                continue
            self._entries[entry.entry_id] = entry
            self._order.append(entry.entry_id)
        if loaded.active_entry_id in self._entries:
            self._active_id = loaded.active_entry_id
        entries, active = self._session_payload()
        self._session_signature = _digest(entries, active)
        if self._entries or self._session_notice:
            self._mark(force=True)
        self._session_dirty = False

    def _flush_session(self, *, force: bool = False) -> None:
        """Write the session when it changed (at most once a second except on stop/close). Never raises."""
        if self._session is None or self._session.write_blocked or (not self._session_dirty and not force):
            return
        now = self._clock()
        if not force and now - self._session_written < SESSION_WRITE_INTERVAL_SECONDS:
            return
        try:
            entries, active = self._session_payload()
            signature = _digest(entries, active)
            self._session_dirty = False
            if signature == self._session_signature:
                return
            ok, detail = self._session.save(entries, active)
        except Exception:
            logger.exception("保存投稿会话失败")
            return
        self._session_written = now
        if ok:
            self._session_signature = signature
            if self._session_notice.startswith("投稿会话未能保存"):
                self._session_notice = ""
                self._dirty = True
        else:
            logger.warning("投稿会话未能保存 | %s", _safe(detail, 200))
            self._session_dirty = True
            self._session_notice = "投稿会话未能保存：" + ("原文件无法读取，已保留。" if self._session.write_blocked
                                                    else "请检查本地数据目录权限。")
            self._dirty = True

    def save_session(self) -> None:
        """Shutdown save step: flush once more; a failure is reported in the snapshot, not raised."""
        self._flush_session(force=True)

    #: Shown instead of a real video when the template preview has no selected entry.
    _SAMPLE_VALUES = {"name": "示例 UP 主", "handle": "example_handle", "title": "Original video title",
                      "TRtitle": "示例翻译标题", "url": "https://example.com/watch?v=abc", "desc": "原简介示例"}

    def preview_templates(self, payload: dict) -> dict[str, Any]:
        """P05: render the (possibly unsaved) templates and tag groups against one entry; read-only."""
        entry = self._require_entry(payload) if payload.get("entry_id") is not None else None
        saved_title, saved_description = self._templates()
        title = payload.get("title", saved_title)
        description = payload.get("description", saved_description)
        for value in (title, description):
            if not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
                raise ProtocolError("invalid_argument", "模板必须是不超过 4000 字符的文字。")
        raw_groups = payload.get("tag_groups")
        if raw_groups is None:
            groups = [(g.name, list(g.tags)) for g in self._tag_groups()]
        else:
            if not isinstance(raw_groups, list) or len(raw_groups) > 50 or any(not isinstance(g, dict) for g in raw_groups):
                raise ProtocolError("invalid_argument", "标签组格式无效。")
            groups = [(str(g.get("name", ""))[:80], [str(t) for t in g.get("tags", [])][:100]
                       if isinstance(g.get("tags", []), list) else []) for g in raw_groups]
        values = self._render_values(entry) if entry is not None else normalize_render_values(self._SAMPLE_VALUES)
        rendered = render_result(title, description, values)
        group_views = []
        for name, tags in groups:
            outputs = [render_template(tag, values) for tag in tags]
            group_views.append({
                "name": name,
                "tags": list(parse_tag_text(",".join(text for text, _error in outputs))),
                "errors": sorted({error for _text, error in outputs if error}),
            })
        return {"uses_entry": entry is not None, "title": rendered.title, "title_error": rendered.title_error,
                "description": rendered.description, "description_error": rendered.description_error,
                "groups": group_views, "variables": list(TEMPLATE_VARIABLES)}

    # ---- state ------------------------------------------------------------------------------
    @staticmethod
    def _number(value: Any, *, whole: bool = False) -> float | int | None:
        """A finite, non-negative number for a view (``None`` for anything else, never NaN/inf)."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        return int(value) if whole else float(value)

    @staticmethod
    def _archive_url(bvid: object) -> str:
        """The public https address of an archive; built by the host so the front end never composes URLs."""
        text = str(bvid or "")
        return f"https://www.bilibili.com/video/{quote(text, safe='')}" if text and len(text) <= 64 else ""

    def _task_view(self, task: Any) -> dict[str, Any]:
        state = task.effective_state.value
        progress = task.progress
        phase = getattr(progress, "phase", "") if progress is not None else ""
        percent = getattr(progress, "percent", None) if progress is not None else None
        result = task.result
        error_text = ""
        if task.error is not None:
            error_text = self._failure(task.error, "投稿失败")
        warnings = list(getattr(result, "subtitle_warnings", ()) or ()) if result is not None else []
        needs_check = bool(task.published_hint)
        bvid = (getattr(result, "bvid", "") if result is not None else "") or task.published_bvid
        succeeded = state == "completed" and result is not None and bool(getattr(result, "bvid", ""))
        number = self._number
        phases = list(PHASE_LABELS)
        tid = int(task.meta.tid)
        percent = number(percent)
        return {
            "task_id": task.task_id, "title": task.meta.title[:120], "video_name": Path(task.selection.video_path).name,
            "state": state, "state_label": "待核对" if needs_check and state == "failed" else STATE_LABELS.get(state, state),
            "phase": phase, "phase_label": PHASE_LABELS.get(phase, ""),
            "phase_index": phases.index(phase) if phase in phases else None, "phase_count": len(phases),
            "percent": percent, "error": error_text, "needs_check": needs_check,
            "indeterminate": state == "running" and percent is None,
            "filename": _safe(getattr(progress, "filename", "") or "", 200) if progress is not None else "",
            "uploaded_bytes": number(getattr(progress, "uploaded_bytes", None), whole=True),
            "total_bytes": number(getattr(progress, "total_bytes", None), whole=True),
            "speed_bps": number(getattr(progress, "speed_bytes_per_second", None)),
            "eta_seconds": number(getattr(progress, "eta_seconds", None)),
            "copyright": int(task.meta.copyright), "tid": tid, "tid_label": self._category_label(tid),
            "updated_at": task.updated_at or self._task_stamps.get(task.task_id),
            "published_hint": task.published_hint, "bvid": bvid,
            "archive_url": self._archive_url(bvid) if succeeded else "",
            "suspected_archive_url": self._archive_url(task.published_bvid) if needs_check else "",
            "subtitles_selected": len(task.selection.subtitles),
            "subtitles_attached": int(getattr(result, "subtitles_attached", 0) or 0) if result is not None else 0,
            "subtitle_warning_count": len(warnings),
            "warnings": [_safe(w, 300, self._secrets()) for w in warnings][:10],
            "can_cancel": state in {"queued", "running"}, "can_remove": task.is_terminal and task.worker is None,
            "can_resubmit": state in {"failed", "cancelled"} and task.worker is None,
            "can_edit": state in {"failed", "cancelled"} and task.worker is None,
            "has_resume": task.failed_resume is not None,
        }

    def _qr_view(self) -> dict[str, Any] | None:
        if self._qr is None:
            return None
        return {"state": self._qr["state"], "message": self._qr["message"], "rows": self._qr.get("rows"),
                "active": self._qr["state"] in {"requesting", "waiting", "scanned"}}

    def _state_view(self) -> dict[str, Any]:
        live = list(self.queue.tasks())
        self._task_stamps = {k: v for k, v in self._task_stamps.items() if any(t.task_id == k for t in live)}
        tasks = [self._task_view(t) for t in live][-MAX_TASKS_IN_SNAPSHOT:]
        return {
            "revision": self._revision,
            "account": self._account_view(), "qr": self._qr_view(),
            "entries": [self._summary(self._entries[i]) for i in self._order if i in self._entries],
            "tasks": tasks, "drafts": self._draft_rows(), "drafts_notice": self._drafts_degraded,
            "notice": self._notice, "session_notice": self._session_notice,
            "active_entry_id": self._active_id if self._active_id in self._entries else None,
            "categories_busy": self._categories_busy,
            "categories_note": self._categories_note, "uploading": self.queue.has_active(),
        }

    def state(self, payload: dict | None = None) -> dict[str, Any]:
        self._drafts_cache = None  # reading the page refreshes drafts (the Qt page may have saved some)
        return self._state_view()

    # ---- tick -------------------------------------------------------------------------------
    def tick(self) -> list[dict[str, Any]]:
        if self._shutdown_requested and self._accepts_tasks():
            self._undo_aborted_close()
        for _ in range(200):
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                self._apply_event(event)
            except Exception:
                logger.exception("处理投稿事件失败")
        self._threads = {t for t in self._threads if t.is_alive()}
        events, self._pending_events = self._pending_events, []
        now = self._clock()
        self._flush_session()
        if self._dirty and (self._force or now - self._last_emit >= SNAPSHOT_INTERVAL_SECONDS):
            events.append({"event": "submission.changed", "payload": self._state_view(), "critical": self._force})
            self._dirty = self._force = False
            self._last_emit = now
        return events

    def _apply_event(self, event: tuple) -> None:
        kind = event[0]
        if kind == "media":
            _tag, entry_id, token, found, error = event
            entry = self._entries.get(entry_id)
            if entry is not None and entry.media_scan == token:
                self._apply_media(entry, found, error)
        elif kind == "rec":
            self._apply_recommendation(event)
        elif kind == "account":
            _tag, token, what, result, error = event
            if token != self._account_token or self._closed:
                return
            self._account_busy = False
            self._account_cache = None
            if error is None and what == "import":
                try:
                    raw, source = result
                    self._store().save_from(raw, source=source)
                except Exception:
                    self._verified = None
                    self._account_note = "保存登录状态失败，请重试。"
                    self._mark(force=True)
                    return
            if error is not None:
                self._verified = None
                self._account_note = ("导入登录状态失败，请重试。" if what == "import" else
                                      self._failure(error, "账号操作失败，请重试"))
            elif what == "test":
                self._verified = {"uid": result.get("uid"), "nickname": _safe(result.get("nickname", ""), 80),
                                  "level": result.get("level")}
                self._account_note = "登录有效。"
            else:
                self._account_note = "已安全保存登录状态，可点击“测试登录”核对账号。"
        elif kind == "qr":
            self._apply_qr(event[1], event[2], event[3], event[4])
            self._account_cache = None
        elif kind == "categories":
            self._categories_busy = False
            _tag, result, error = event
            if error is not None or not result:
                self._categories_note = "刷新失败，仍使用内置分区列表：" + (self._failure(error, "未获得分区") if error else "未获得可用分区")
            else:
                self._categories = result
                self._categories_note = f"已加载 {len(result)} 个一级投稿分区。"
        self._mark(force=True)

    # ---- stop / close -----------------------------------------------------------------------
    def _invalidate_account_jobs(self) -> None:
        self._account_token += 1
        self._account_busy = False
        if self._qr_cancel is not None:
            self._qr_cancel.set()
        self._qr_token += 1
        if self._qr is not None and self._qr.get("state") in {"requesting", "waiting", "scanned"}:
            self._qr = {**self._qr, "state": "cancelled", "rows": None, "message": "已取消扫码登录。"}

    def stop(self) -> bool:
        """Shutdown step: cancel uploads and helpers, return True once every worker has ended."""
        self._closed = True
        self._invalidate_account_jobs()
        for entry in self._entries.values():
            self._mark(force=True)  # the page learns that the request ended only from a snapshot
            if entry.rec_cancel is not None:
                entry.rec_cancel.set()
        self._flush_session(force=True)
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self.queue.shutdown(0)
        running = any(task.worker is not None for task in self.queue.tasks())
        alive = any(thread.is_alive() for thread in self._threads)
        return not running and not alive

    def _undo_aborted_close(self) -> None:
        self._shutdown_requested = False
        self._closed = False
        resume = getattr(self.queue, "resume_after_aborted_close", None)
        if callable(resume):
            resume()
        self._mark(force=True)

    def close(self, timeout_seconds: float) -> None:
        self._closed = True
        self._flush_session(force=True)
        self._invalidate_account_jobs()
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self.queue.shutdown(int(max(timeout_seconds, 0.5) * 1000))
        if self._qr_cancel is not None:
            self._qr_cancel.set()
        for entry in self._entries.values():
            if entry.rec_cancel is not None:
                entry.rec_cancel.set()
