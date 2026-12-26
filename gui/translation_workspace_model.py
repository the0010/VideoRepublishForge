"""Pure state helpers for the unified translation workspace."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import PurePath
from typing import Any, Iterable, Mapping, Sequence


ACTION_RESUME_MISSING = "resume_missing"
ACTION_RETRANSLATE_FULL = "retranslate_full"
ACTION_RETRANSLATE_ROWS = "retranslate_rows"

SCOPE_CURRENT = "current"
SCOPE_ALL_PENDING = "all_pending"

_INCOMPLETE_OPERATION_STATES = frozenset(
    {
        "queued",
        "waiting",
        "running",
        "paused",
        "stopped",
        "failed",
        "incomplete",
        "resumable",
        "deferred",
        "restoring",
        "preparing",
        "stop_requested",
        "draining",
        "save_failed",
    }
)
_UNUSABLE_STATES = frozenset(
    {"invalid", "conflict", "corrupt", "deleted", "hidden", "removed"}
)
_COMPLETED_STATES = frozenset({"completed", "complete", "done"})
_RETRY_STATES = frozenset({"failed", "error", "incomplete", "save_failed"})
_PAUSED_STATES = frozenset({"paused", "stopped", "resumable", "deferred"})


@dataclass(frozen=True)
class TranslationDocumentView:
    """Read-only presentation adapter for a session manager document view.

    The adapter intentionally carries document identity and summary fields only;
    subtitle rows remain owned by ``SubtitleDocument`` and the session manager.
    """

    document_id: str
    path: str
    display_name: str = ""
    origin: str = ""
    persistent: bool = True
    status: str = "waiting"
    translated_count: int = 0
    saved_count: int = 0
    export_status: str = "none"
    export_paths: tuple[str, ...] = ()
    export_error: str = ""
    total_count: int = 0
    untranslated_count: int | None = None
    pending_operation_summary: str = ""
    operation_pending: bool = False
    error_summary: str = ""
    source_video_path: str = ""
    submission_record_id: str = ""
    video_link_state: str = ""
    visible: bool = True
    updated_at: Any = ""
    valid: bool = True
    conflict: bool = False
    document_revision: int = 0
    source_missing: bool = False
    source_changed: bool = False
    source_conflict: bool = False

    @property
    def effective_untranslated_count(self) -> int:
        if self.untranslated_count is not None:
            return max(0, int(self.untranslated_count))
        return max(0, int(self.total_count) - int(self.translated_count))

    @property
    def normalized_status(self) -> str:
        return _status_value(self.status)

    @property
    def has_incomplete_operation(self) -> bool:
        return bool(
            self.operation_pending
            or self.pending_operation_summary
            or self.normalized_status in (_INCOMPLETE_OPERATION_STATES - {"waiting"})
        )


@dataclass(frozen=True)
class TranslationRequest:
    """An immutable request whose document IDs are frozen at user action time."""

    document_ids: tuple[str, ...]
    action: str = ACTION_RESUME_MISSING
    row_ids: tuple[int, ...] = ()
    origin: str = "manual"
    live_input_policy: str = "frozen"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "document_ids",
            tuple(dict.fromkeys(str(value) for value in self.document_ids if value)),
        )
        row_ids: list[int] = []
        for value in self.row_ids:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError("subtitle row IDs must be integers")
            if value not in row_ids:
                row_ids.append(value)
        object.__setattr__(self, "row_ids", tuple(row_ids))
        if self.action not in {
            ACTION_RESUME_MISSING,
            ACTION_RETRANSLATE_FULL,
            ACTION_RETRANSLATE_ROWS,
        }:
            raise ValueError(f"unsupported translation action: {self.action}")
        if self.action == ACTION_RETRANSLATE_ROWS and not self.row_ids:
            raise ValueError("retranslate_rows requires at least one row ID")


@dataclass(frozen=True)
class TranslationActionView:
    primary_label: str
    primary_enabled: bool
    primary_tooltip: str
    pause_label: str
    pause_enabled: bool
    selected_retranslate_enabled: bool
    prioritize_enabled: bool
    export_original_enabled: bool
    export_translated_enabled: bool
    export_all_enabled: bool


def coerce_document_view(value: Any) -> TranslationDocumentView:
    """Adapt a manager view, mapping, or already-normalized view for UI use."""

    if isinstance(value, TranslationDocumentView):
        return value

    source = value if isinstance(value, Mapping) else None

    def read(*names: str, default: Any = None) -> Any:
        for name in names:
            if source is not None and name in source:
                return source[name]
            if hasattr(value, name):
                return getattr(value, name)
        return default

    path = str(read("path", "canonical_path", default="") or "")
    name = str(read("display_name", "name", default="") or "")
    if not name and path:
        name = PurePath(path).name
    origin = str(read("origin", "source", default="") or "")
    persistent = read("persistent", "is_persistent", default=None)
    if persistent is None:
        persistent = not bool(read("temporary", "is_temporary", default=False))
    untranslated = read("untranslated_count", default=None)
    updated_at = read("updated_at", "modified_at", default="")
    last_error = str(read("error_summary", "last_error", "error", default="") or "")
    summary = str(
        read("pending_operation_summary", "operation_summary", default="") or ""
    )
    operation_pending = bool(
        read("operation_pending", "has_pending_operation", default=False)
    )
    return TranslationDocumentView(
        document_id=str(read("document_id", "id", default="") or ""),
        path=path,
        display_name=name,
        origin=origin,
        persistent=bool(persistent),
        status=_status_value(read("status", "state", default="waiting")),
        translated_count=max(0, _as_int(read("translated_count", "saved_count", default=0))),
        saved_count=max(0, _as_int(read("saved_count", default=0))),
        export_status=str(read("export_status", default="none")),
        export_paths=tuple(read("export_paths", default=()) or ()),
        export_error=str(read("export_error", default="") or ""),
        total_count=max(0, _as_int(read("total_count", "subtitle_count", default=0))),
        untranslated_count=(
            None if untranslated is None else max(0, _as_int(untranslated))
        ),
        pending_operation_summary=summary,
        operation_pending=operation_pending,
        error_summary=last_error,
        source_video_path=str(read("source_video_path", default="") or ""),
        submission_record_id=str(read("submission_record_id", default="") or ""),
        video_link_state=str(read("video_link_state", default="") or ""),
        visible=bool(read("visible", default=True)),
        updated_at=updated_at or "",
        valid=bool(read("valid", "is_valid", default=True)),
        conflict=bool(
            read("conflict", "has_conflict", "source_conflict", default=False)
            or read("source_changed", default=False)
        ),
        document_revision=_as_int(read("document_revision", default=0)),
        source_missing=bool(read("source_missing", default=False)),
        source_changed=bool(read("source_changed", default=False)),
        source_conflict=bool(read("source_conflict", default=False)),
    )


def resolve_request_targets(
    scope: str,
    active_id: str | None,
    document_views: Iterable[Any],
    *,
    action: str = ACTION_RESUME_MISSING,
    include_hidden: bool = False,
    include_conflicts: bool = False,
) -> tuple[str, ...]:
    """Resolve a request to stable IDs while preserving catalog order."""

    views = tuple(coerce_document_view(view) for view in document_views)
    if scope in {SCOPE_CURRENT, "current_document", "当前字幕"}:
        candidates = tuple(view for view in views if view.document_id == active_id)
    elif scope in {SCOPE_ALL_PENDING, "all", "all_documents", "全部待译字幕"}:
        candidates = views
    else:
        raise ValueError(f"unsupported translation scope: {scope}")

    targets: list[str] = []
    for view in candidates:
        if not _is_usable(
            view,
            include_hidden=include_hidden,
            include_conflicts=include_conflicts,
        ):
            continue
        if include_conflicts and (
            view.conflict
            or view.source_missing
            or view.source_changed
            or view.source_conflict
        ):
            targets.append(view.document_id)
            continue
        if action in {ACTION_RETRANSLATE_FULL, ACTION_RETRANSLATE_ROWS}:
            targets.append(view.document_id)
            continue
        if view.effective_untranslated_count > 0 or view.has_incomplete_operation:
            targets.append(view.document_id)
    return tuple(targets)


def build_action_view(
    *,
    target_ids: Sequence[str],
    document_views: Iterable[Any] = (),
    is_running: bool = False,
    is_pausing: bool = False,
    can_start: bool = True,
    has_selected_rows: bool = False,
    can_prioritize: bool = False,
    export_original_ready: bool = False,
    export_translated_ready: bool = False,
    export_all_ready: bool = False,
    scope_document_ids: Sequence[str] | None = None,
) -> TranslationActionView:
    """Produce the main action labels and capabilities from one state snapshot."""

    views = {view.document_id: view for view in map(coerce_document_view, document_views)}
    targets = tuple(dict.fromkeys(str(value) for value in target_ids if value))
    status_ids = targets if scope_document_ids is None else tuple(scope_document_ids)
    states = tuple(
        views[item_id].normalized_status for item_id in status_ids if item_id in views
    )

    if is_running:
        primary_label = "正在翻译"
        primary_enabled = False
        primary_tooltip = "本轮翻译完成或暂停后，可开始下一轮"
    elif not targets:
        has_scope_documents = bool(states)
        scope_views = [views[item_id] for item_id in status_ids if item_id in views]
        all_scope_complete = bool(scope_views) and all(
            _is_effectively_complete(view) for view in scope_views
        )
        primary_label = "已完成" if all_scope_complete else "开始翻译"
        primary_enabled = False
        primary_tooltip = (
            "当前范围的字幕均已完成"
            if all_scope_complete
            else "当前范围没有可继续的字幕" if has_scope_documents else "请先导入字幕"
        )
    else:
        if any(state in _RETRY_STATES for state in states):
            primary_label = "重试未译"
        elif any(state in _PAUSED_STATES for state in states) or any(
            views[item_id].translated_count > 0
            for item_id in targets
            if item_id in views
        ):
            primary_label = "继续翻译"
        else:
            primary_label = "开始翻译"
        primary_enabled = bool(can_start)
        primary_tooltip = "保留已有译文，只翻译未完成字幕" if primary_enabled else "翻译准备尚未完成"

    return TranslationActionView(
        primary_label=primary_label,
        primary_enabled=primary_enabled,
        primary_tooltip=primary_tooltip,
        pause_label="正在暂停" if is_pausing else "暂停本次",
        pause_enabled=bool(is_running and not is_pausing),
        selected_retranslate_enabled=bool(has_selected_rows and not is_running),
        prioritize_enabled=bool(can_prioritize and is_running),
        export_original_enabled=bool(export_original_ready),
        export_translated_enabled=bool(export_translated_ready),
        export_all_enabled=bool(export_all_ready),
    )


COMMAND_START = "start"
COMMAND_PAUSE = "pause"
COMMAND_EXPORT = "export"

NOTICE_INFO = "info"
NOTICE_WARNING = "warning"
NOTICE_ERROR = "error"

_VIDEO_SHORT_LABELS = {
    "pending": "正在查找视频",
    "linked": "已关联视频",
    "not_found": "未找到视频",
    "ambiguous": "选择对应视频",
    "probe_failed": "读取视频失败",
    "out_of_scope": "已跳过视频关联",
    "incomplete": "视频查找未完成",
    "cancelled": "视频查找已取消",
    "missing_tool": "缺少探测工具",
}
_VIDEO_PROBE_REASONS = {
    "missing_tool": "缺少探测工具",
    "timeout": "读取超时",
    "invalid_media": "媒体读取失败",
    "invalid_json": "信息格式异常",
}
_VIDEO_STATUS_TEXT = {
    "ambiguous": "对应视频：请选择候选",
    "not_found": "对应视频：未找到",
    "incomplete": "对应视频：查找未完成，可重试",
    "cancelled": "对应视频：查找已取消，可重试",
    "out_of_scope": "对应视频：候选路径超出字幕目录",
    "missing_tool": "对应视频：缺少探测工具",
}


@dataclass(frozen=True)
class VideoLinkView:
    """How the current subtitle's video association is presented."""

    state: str = ""
    label: str = "未关联视频"
    status_text: str = "对应视频：未关联"
    tooltip: str = ""
    video_path: str = ""
    candidates: tuple[tuple[str, str], ...] = ()
    selected_path: str = ""


@dataclass(frozen=True)
class PageNotice:
    """One-line notice shown under the content command bar."""

    kind: str
    text: str
    tooltip: str = ""


@dataclass(frozen=True)
class TranslationPageState:
    """Everything the translation page renders, derived from one snapshot."""

    documents: tuple[TranslationDocumentView, ...] = ()
    hidden_documents: tuple[TranslationDocumentView, ...] = ()
    active_document_id: str | None = None
    restoring: bool = False
    document_loading: bool = False
    document_path: str = ""
    document_title: str = ""
    current_progress_text: str = "当前：—"
    video: VideoLinkView | None = None
    notice: PageNotice | None = None
    actions: TranslationActionView = TranslationActionView(
        primary_label="开始翻译",
        primary_enabled=False,
        primary_tooltip="请先导入字幕",
        pause_label="暂停本次",
        pause_enabled=False,
        selected_retranslate_enabled=False,
        prioritize_enabled=False,
        export_original_enabled=False,
        export_translated_enabled=False,
        export_all_enabled=False,
    )
    primary_command: str = COMMAND_START
    export_command_label: str = "导出译文"
    export_command_enabled: bool = False
    scope: str = SCOPE_CURRENT
    scope_enabled: bool = False
    editable: bool = False
    table_enabled: bool = True
    import_enabled: bool = True
    video_controls_enabled: bool = True
    cleanup_enabled: bool = False
    retranslate_selected_enabled: bool = False
    retranslate_current_enabled: bool = False
    retranslate_all_enabled: bool = False
    selected_row_count: int = 0

    @property
    def empty(self) -> bool:
        return not self.documents

    @property
    def has_document(self) -> bool:
        return bool(self.document_path)

    @property
    def document_header_visible(self) -> bool:
        return self.has_document or self.document_loading


def build_video_link_view(
    state: str,
    *,
    video_path: str = "",
    candidates: Iterable[tuple[str, str]] = (),
    detail: str = "",
) -> VideoLinkView:
    """Describe one video-link result; candidates are ``(path, relative_path)``."""

    state = str(state or "")
    path = str(video_path or "")
    name = PurePath(path).name if path else ""
    if state == "probe_failed":
        reason = _VIDEO_PROBE_REASONS.get(str(detail or ""), "读取失败")
        status_text = f"对应视频：{reason}（{name}）" if path else f"对应视频：{reason}"
        tooltip = f"{path}\n{reason}" if path else reason
    else:
        if state == "pending":
            status_text = (f"对应视频：正在读取视频信息（{name}）" if path
                           else "对应视频：正在查找对应视频")
        else:
            status_text = _VIDEO_STATUS_TEXT.get(
                state,
                f"对应视频：{name}" if state == "linked" and path else "对应视频：未关联",
            )
        details = [value for value in (path, str(detail or "")) if value]
        tooltip = "\n".join(details) or state
    label = _VIDEO_SHORT_LABELS.get(state, "未关联视频")
    if state == "pending" and path:
        label = "正在读取视频信息"
    normalized = tuple(
        (str(candidate_path), str(relative or "") or PurePath(str(candidate_path)).name)
        for candidate_path, relative in candidates
        if candidate_path
    )
    selected = next(
        (candidate_path for candidate_path, _ in normalized
         if path and candidate_path.casefold() == path.casefold()),
        "",
    )
    return VideoLinkView(
        state=state,
        label=label,
        status_text=status_text,
        tooltip=tooltip,
        video_path=path,
        candidates=tuple((relative, candidate_path) for candidate_path, relative in normalized),
        selected_path=selected,
    )


def build_page_state(
    *,
    document_views: Iterable[Any] = (),
    hidden_document_views: Iterable[Any] = (),
    active_id: str | None = None,
    scope: str = SCOPE_CURRENT,
    document_path: str = "",
    document_total: int = 0,
    document_translated: int = 0,
    pending_activation: bool = False,
    restoring: bool = False,
    closing: bool = False,
    running: bool = False,
    pausing: bool = False,
    can_start_translation: bool = True,
    can_mutate_document: bool = True,
    selected_row_count: int = 0,
    can_prioritize: bool = False,
    video: VideoLinkView | None = None,
) -> TranslationPageState:
    """Derive every enabled/visible/text decision of the translation page."""

    views = tuple(coerce_document_view(view) for view in document_views)
    hidden = tuple(coerce_document_view(view) for view in hidden_document_views)
    scope = scope or SCOPE_CURRENT
    has_document = bool(document_path and document_total)
    editable = bool(can_mutate_document and not restoring and not pending_activation)
    ids = resolve_request_targets(scope, active_id, views, include_conflicts=True)
    actions = build_action_view(
        target_ids=ids,
        document_views=views,
        is_running=running,
        is_pausing=pausing,
        can_start=bool(can_start_translation and not restoring and not pending_activation),
        has_selected_rows=selected_row_count > 0,
        can_prioritize=can_prioritize,
        export_original_ready=has_document and editable,
        export_translated_ready=bool(has_document and document_translated and editable),
        export_all_ready=editable and any(view.translated_count for view in views),
        scope_document_ids=(
            tuple(view.document_id for view in views)
            if scope == SCOPE_ALL_PENDING
            else ((active_id,) if active_id else ())
        ),
    )
    all_pending = scope == SCOPE_ALL_PENDING
    if running:
        primary = COMMAND_PAUSE
    elif actions.primary_label == "已完成":
        primary = COMMAND_EXPORT
    else:
        primary = COMMAND_START
    if primary == COMMAND_START and not has_document and actions.primary_enabled:
        actions = replace(actions, primary_enabled=False)

    active_view = next((view for view in views if view.document_id == active_id), None)
    if pending_activation:
        current_text = "当前：正在加载所选字幕…"
    elif has_document:
        saved = (f"已保存 {active_view.saved_count}"
                 if active_view is not None and active_view.persistent else "本次内存")
        current_text = f"当前：{document_translated}/{document_total} · {saved}"
    else:
        current_text = "当前：—"
    if has_document:
        title = PurePath(document_path).name or document_path
        path = document_path
    elif active_view is not None and pending_activation:
        title = active_view.display_name or PurePath(active_view.path).name
        path = active_view.path
    else:
        title = ""
        path = ""
    return TranslationPageState(
        documents=views,
        hidden_documents=hidden,
        active_document_id=active_id,
        restoring=bool(restoring),
        document_loading=bool(pending_activation),
        document_path=path if has_document else "",
        document_title=title,
        current_progress_text=current_text,
        video=video if (active_id or has_document) else None,
        notice=_page_notice(active_view, restoring=restoring, pending_activation=pending_activation),
        actions=actions,
        primary_command=primary,
        export_command_label="导出全部译文" if all_pending else "导出译文",
        export_command_enabled=(actions.export_all_enabled if all_pending
                                else actions.export_translated_enabled),
        scope=scope,
        scope_enabled=bool(views),
        editable=editable,
        table_enabled=not pending_activation,
        import_enabled=not closing and not restoring,
        video_controls_enabled=not pending_activation,
        cleanup_enabled=bool(
            not restoring and any(view.normalized_status == "completed" for view in views)
        ),
        retranslate_selected_enabled=actions.selected_retranslate_enabled and editable,
        retranslate_current_enabled=has_document and editable,
        retranslate_all_enabled=bool(views) and editable,
        selected_row_count=max(0, int(selected_row_count)),
    )


def _page_notice(
    view: TranslationDocumentView | None,
    *,
    restoring: bool,
    pending_activation: bool,
) -> PageNotice | None:
    if pending_activation:
        return PageNotice(NOTICE_INFO, "正在加载所选字幕…")
    if view is None:
        if restoring:
            return PageNotice(NOTICE_INFO, "正在恢复上次的翻译任务…")
        return None
    status = view.normalized_status
    resolve = "开始翻译时可选择使用保存字幕、重新导入源文件或另存原文"
    if view.source_missing or status == "source_missing":
        return PageNotice(NOTICE_WARNING, f"源字幕文件缺失。{resolve}", view.path)
    if (view.source_changed or view.source_conflict or view.conflict
            or status in {"source_changed", "conflict"}):
        return PageNotice(NOTICE_WARNING, f"源字幕文件已变化。{resolve}", view.path)
    if status == "save_failed":
        return PageNotice(
            NOTICE_ERROR,
            f"字幕保存失败：{view.error_summary}" if view.error_summary else "字幕保存失败",
            view.error_summary,
        )
    if status == "corrupt":
        return PageNotice(
            NOTICE_ERROR,
            f"恢复失败：{view.error_summary}" if view.error_summary else "恢复失败",
            view.error_summary,
        )
    if restoring:
        return PageNotice(NOTICE_INFO, "正在恢复上次的翻译任务…")
    return None


def document_status_label(status: Any) -> str:
    """Return the short Chinese status shown in selectors and task tables."""

    value = _status_value(status)
    labels = {
        "idle": "等待",
        "queued": "等待",
        "idle": "等待",
        "waiting": "等待",
        "pending": "等待",
        "running": "翻译中",
        "translating": "翻译中",
        "preparing": "准备中",
        "stop_requested": "正在暂停",
        "draining": "正在收尾",
        "paused": "已暂停",
        "stopped": "已暂停",
        "resumable": "可继续",
        "deferred": "已安排",
        "failed": "失败",
        "save_failed": "保存失败",
        "error": "失败",
        "incomplete": "未完成",
        "completed": "已完成",
        "complete": "已完成",
        "done": "已完成",
        "restoring": "恢复中",
        "loading": "恢复中",
        "hidden": "已移除但保留断点",
        "removed": "已移除但保留断点",
        "invalid": "需处理",
        "conflict": "配置冲突",
        "corrupt": "恢复失败",
        "source_missing": "源文件缺失",
        "source_changed": "源文件已变化",
    }
    return labels.get(value, str(status or "等待"))


def _is_effectively_complete(view: TranslationDocumentView) -> bool:
    if (
        view.total_count <= 0
        or view.effective_untranslated_count > 0
        or view.operation_pending
        or view.pending_operation_summary
    ):
        return False
    return view.normalized_status in _COMPLETED_STATES or view.normalized_status == "idle"


def _is_usable(
    view: TranslationDocumentView,
    *,
    include_hidden: bool,
    include_conflicts: bool,
) -> bool:
    state = view.normalized_status
    if (
        not view.document_id
        or not view.path
        or not view.valid
        or (not include_conflicts and view.conflict)
        or (not include_conflicts and view.source_missing)
        or (not include_conflicts and view.source_changed)
        or (not include_conflicts and view.source_conflict)
    ):
        return False
    if state in _UNUSABLE_STATES and not (
        (include_hidden and state in {"hidden", "removed"})
        or (include_conflicts and state == "conflict")
    ):
        return False
    if not include_hidden and not view.visible:
        return False
    if view.total_count <= 0:
        return False
    return True


def _status_value(status: Any) -> str:
    if hasattr(status, "value"):
        status = status.value
    return str(status or "waiting").strip().lower().replace(" ", "_")


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
