"""Widget for one Bilibili upload queue task."""

from __future__ import annotations

import math
import time
from pathlib import Path

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout
from qfluentwidgets import CardWidget, ProgressBar, PushButton

from core.redaction import redact_text
from gui.bili_upload_queue import UploadTask, UploadTaskState
from gui.components.bili_archive_form import BiliArchiveForm
from gui.components.responsive_widgets import ElidingLabel
from media_sink.errors import BiliUploadError
from media_sink.models import UploadProgress


_PHASE_LABELS = {
    "validate": "校验",
    "login": "登录",
    "upload": "上传",
    "merge": "合并",
    "cover": "封面",
    "submit": "提交",
    "transcode": "等待转码",
    "subtitle": "字幕",
    "done": "完成",
}


class BiliUploadTaskRow(CardWidget):
    """Render an upload task and emit the action selected by the user."""

    action_requested = Signal(str)

    def __init__(self, task: UploadTask, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("biliUploadTaskRow")
        self._last_percent = 0
        self._build_ui()
        self.apply(task)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.title_label = ElidingLabel()
        self.title_label.setObjectName("biliUploadTaskTitle")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setStyleSheet("font-weight: 600;")
        header.addWidget(self.title_label, 1)

        self.badge_label = QLabel()
        self.badge_label.setObjectName("biliUploadTaskBadge")
        self.badge_label.setTextFormat(Qt.TextFormat.PlainText)
        self.badge_label.setProperty("muted", True)
        header.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignRight)
        root.addLayout(header)

        self.phase_label = QLabel()
        self.phase_label.setObjectName("biliUploadTaskPhase")
        self.phase_label.setTextFormat(Qt.TextFormat.PlainText)
        self.phase_label.setProperty("muted", True)
        self.phase_label.setWordWrap(True)
        self.phase_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        root.addWidget(self.phase_label)

        self.progress_bar = ProgressBar()
        self.progress_bar.setObjectName("biliUploadTaskProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        root.addWidget(self.progress_bar)

        footer = QHBoxLayout()
        footer.setSpacing(6)
        self.status_label = QLabel()
        self.status_label.setObjectName("biliUploadTaskStatus")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setProperty("muted", True)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        footer.addWidget(self.status_label, 1)

        self.buttons = {
            "cancel": PushButton("取消"),
            "open_archive": PushButton("打开稿件"),
            "details": PushButton("查看详情"),
            "reconfirm": PushButton("重新确认"),
            "edit_draft": PushButton("载入编辑"),
            "publish_draft": PushButton("发布"),
            "remove": PushButton("移除"),
        }
        object_names = {
            "cancel": "biliUploadTaskCancelButton",
            "open_archive": "biliUploadTaskOpenArchiveButton",
            "details": "biliUploadTaskDetailsButton",
            "reconfirm": "biliUploadTaskReconfirmButton",
            "edit_draft": "biliUploadTaskEditDraftButton",
            "publish_draft": "biliUploadTaskPublishDraftButton",
            "remove": "biliUploadTaskRemoveButton",
        }
        for action, button in self.buttons.items():
            button.setObjectName(object_names[action])
            button.hide()
            button.clicked.connect(
                lambda _checked=False, value=action: self.action_requested.emit(value)
            )
            footer.addWidget(button)
        root.addLayout(footer)

    def apply(self, task: UploadTask) -> None:
        """Refresh the row from the queue's current task snapshot."""
        self.task_id = task.task_id
        state = task.effective_state
        progress = task.progress if isinstance(task.progress, UploadProgress) else None

        title = (
            task.meta.title
            or _basename(task.selection.video_path)
            or ("未命名草稿" if state is UploadTaskState.DRAFT else "未命名稿件")
        )
        self.title_label.setText(title)
        self.title_label.setToolTip(redact_text(title))
        copyright_text = "自制" if task.meta.copyright == 1 else "转载"
        self.badge_label.setText(f"{copyright_text} · TID {task.meta.tid}")

        self.phase_label.setText(self._phase_text(state, progress))
        self.status_label.setText(self._status_text(task, state, progress))
        detail = self._task_detail(task, state)
        safe_detail = redact_text(detail, extra_secrets=_task_secrets(task))
        self.status_label.setToolTip(safe_detail)
        self.buttons["details"].setToolTip(safe_detail)

        self._apply_progress(state, progress)
        visible = self._visible_actions(task, state, bool(safe_detail))
        for action, button in self.buttons.items():
            button.setVisible(action in visible)

    def _apply_progress(
        self,
        state: UploadTaskState,
        progress: UploadProgress | None,
    ) -> None:
        percent = _percent(progress.percent) if progress is not None else None
        if state is UploadTaskState.DRAFT:
            self._last_percent = 0
            self._set_determinate(0)
            return
        if state is UploadTaskState.QUEUED:
            self._last_percent = 0
            self._set_determinate(0)
            return
        if state is UploadTaskState.COMPLETED:
            self._last_percent = 100
            self._set_determinate(100)
            return
        if state is UploadTaskState.RUNNING and percent is None:
            self.progress_bar.setRange(0, 0)
            return
        if percent is not None:
            self._last_percent = percent
        self._set_determinate(self._last_percent)

    def _set_determinate(self, value: int) -> None:
        # Resetting the range is required after an indeterminate phase.
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(value)

    @staticmethod
    def _phase_text(
        state: UploadTaskState,
        progress: UploadProgress | None,
    ) -> str:
        if state is UploadTaskState.DRAFT:
            return "草稿"
        if state is UploadTaskState.QUEUED:
            return "排队"
        if state is UploadTaskState.COMPLETED:
            return _PHASE_LABELS["done"]
        if progress is not None and progress.phase in _PHASE_LABELS:
            return _PHASE_LABELS[progress.phase]
        if state is UploadTaskState.FAILED:
            return "失败"
        if state is UploadTaskState.CANCELLED:
            return "取消"
        return "处理中"

    @staticmethod
    def _status_text(
        task: UploadTask,
        state: UploadTaskState,
        progress: UploadProgress | None,
    ) -> str:
        if state is UploadTaskState.DRAFT:
            return BiliUploadTaskRow._draft_status_text(task)
        if state is UploadTaskState.QUEUED:
            return "等待上传"
        if state is UploadTaskState.COMPLETED:
            parts = ["投稿成功"]
            bvid = getattr(task.result, "bvid", "")
            aid = getattr(task.result, "aid", None)
            if bvid:
                parts.append(f"BV号：{redact_text(str(bvid))}")
            if aid is not None:
                parts.append(f"AID：{redact_text(str(aid))}")
            # Subtitles are attached after the archive is already published, so a
            # partial result here is still a successful upload -- say so precisely
            # instead of letting "投稿成功" imply the subtitles landed too.
            attached = getattr(task.result, "subtitles_attached", 0) or 0
            subtitle_warnings = getattr(task.result, "subtitle_warnings", ()) or ()
            if attached:
                parts.append(f"字幕 {attached} 条")
            if subtitle_warnings:
                parts.append(f"{len(subtitle_warnings)} 条字幕未成功（可查看详情）")
            return " · ".join(parts)
        if state is UploadTaskState.CANCELLED:
            return "已取消"
        if state is UploadTaskState.FAILED:
            detail = BiliUploadTaskRow._detail_text(task.error)
            if isinstance(task.error, BiliUploadError):
                message = str(task.error)
            else:
                message = "投稿失败"
            return f"{message}（可查看详情）" if detail else message

        phase = _PHASE_LABELS.get(progress.phase, "处理") if progress else "处理"
        parts = ["投稿完成" if phase == "完成" else f"正在{phase}"]
        if progress is not None:
            filename = _basename(progress.filename)
            if filename:
                parts.append(redact_text(filename))
            percent = _percent_value(progress.percent)
            if percent is not None:
                parts.append(f"{percent:.1f}%")
            if progress.uploaded_bytes is not None and progress.total_bytes is not None:
                parts.append(
                    f"已上传 {_format_bytes(progress.uploaded_bytes)} / "
                    f"{_format_bytes(progress.total_bytes)}"
                )
            elif progress.uploaded_bytes is not None:
                parts.append(f"已上传 {_format_bytes(progress.uploaded_bytes)}")
            elif progress.total_bytes is not None:
                parts.append(f"总大小 {_format_bytes(progress.total_bytes)}")
            if progress.speed_bytes_per_second is not None:
                parts.append(f"{_format_bytes(progress.speed_bytes_per_second)}/s")
            if progress.eta_seconds is not None:
                parts.append(f"剩余 {_format_eta(progress.eta_seconds)}")
        return " · ".join(parts)

    @staticmethod
    def _draft_status_text(task: UploadTask) -> str:
        """Say that nothing has been sent, and whether it could be.

        The incompleteness hint is offline only (``check_files=False``): a draft
        row repaints on every save, and probing a removable drive or UNC path
        from the GUI thread for each one would stall the queue.
        """
        parts = ["草稿 · 未发布"]
        saved_at = _format_timestamp(task.updated_at)
        if saved_at:
            parts.append(f"保存于 {saved_at}")
        validation = BiliArchiveForm.validate_snapshot(
            task.meta, task.selection, check_files=False
        )
        if not validation.valid:
            parts.append("信息不完整，发布前需补全")
        return " · ".join(parts)

    @staticmethod
    def _detail_text(error: object | None) -> str:
        if isinstance(error, BiliUploadError):
            return error.detail
        return str(error) if error is not None else ""

    @staticmethod
    def _task_detail(task: UploadTask, state: UploadTaskState) -> str:
        """Expandable text for this task: the failure, or subtitle warnings.

        A completed task can still carry detail, because subtitles are posted
        after the archive is published: the upload succeeded and one track did
        not.  Without this the warning count in the status line would name a
        "详情" the details button never offered.
        """
        if state is UploadTaskState.FAILED:
            return BiliUploadTaskRow._detail_text(task.error)
        if state is UploadTaskState.COMPLETED:
            warnings = getattr(task.result, "subtitle_warnings", ()) or ()
            return "\n".join(str(warning) for warning in warnings)
        return ""

    @staticmethod
    def _visible_actions(
        task: UploadTask,
        state: UploadTaskState,
        has_detail: bool,
    ) -> set[str]:
        if state is UploadTaskState.DRAFT:
            return {"edit_draft", "publish_draft", "remove"}
        if state in {UploadTaskState.QUEUED, UploadTaskState.RUNNING}:
            return {"cancel"}
        if state is UploadTaskState.COMPLETED:
            actions = {"remove"}
            if getattr(task.result, "bvid", ""):
                actions.add("open_archive")
            if has_detail:
                actions.add("details")
            return actions
        if state is UploadTaskState.FAILED:
            actions = {"reconfirm", "remove"}
            if has_detail:
                actions.add("details")
            return actions
        return {"reconfirm", "remove"}


def _basename(value: object) -> str:
    return Path(str(value)).name if value else ""


def _format_timestamp(value: object) -> str:
    number = _finite_number(value)
    if not number or number <= 0:
        return ""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(number))
    except (OSError, OverflowError, ValueError):
        return ""


def _task_secrets(task: UploadTask) -> tuple[str, ...]:
    """Private draft values that diagnostics must never echo back verbatim."""
    return tuple(
        value
        for value in (
            task.selection.video_path,
            task.meta.cover_path,
            task.meta.source,
            task.meta.desc,
            task.meta.dynamic,
        )
        if value
    )


def _percent(value: object) -> int | None:
    number = _finite_number(value)
    return max(0, min(100, int(number))) if number is not None else None


def _percent_value(value: object) -> float | None:
    number = _finite_number(value)
    return max(0.0, min(100.0, number)) if number is not None else None


def _finite_number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _format_bytes(value: object) -> str:
    number = _finite_number(value)
    size = max(0.0, number or 0.0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return "0 B"


def _format_eta(value: object) -> str:
    number = _finite_number(value)
    seconds = max(0, int(round(number or 0.0)))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分钟" if seconds == 0 else f"{minutes} 分 {seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时" if minutes == 0 else f"{hours} 小时 {minutes} 分钟"
