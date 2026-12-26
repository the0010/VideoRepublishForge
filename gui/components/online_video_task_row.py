"""One row of the online-video download queue.

Real widgets stacked in a QVBoxLayout rather than a QListView + delegate: the row
needs a fluent ProgressBar and several buttons, all of which a hand-painted
delegate would have to redraw (and re-theme) itself.  The task count is bounded
by serial parsing, so the widget-per-row cost never matters here.
"""

from __future__ import annotations

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QMenu, QSizePolicy, QVBoxLayout
from qfluentwidgets import CardWidget, CheckBox, ProgressBar, PushButton

from core.redaction import redact_text
from gui.components.responsive_widgets import ElidingLabel
from gui.components.task_state_badge import TaskStateBadge
from gui.online_video_queue import (
    DownloadTask,
    DownloadTaskState,
    format_bytes,
    progress_summary,
    selection_badge,
)
from media_source.errors import MediaSourceError, RecoveryAction


class OnlineVideoTaskRow(CardWidget):
    """Render one :class:`DownloadTask` and emit the actions it offers."""

    action_requested = Signal(str)
    selection_changed = Signal(str, bool)

    def __init__(self, task: DownloadTask, parent=None) -> None:
        super().__init__(parent)
        self._build_ui()
        self.apply(task)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.selection_checkbox = CheckBox()
        self.selection_checkbox.setToolTip("选择此任务进行批量操作")
        self.selection_checkbox.toggled.connect(
            lambda checked: self.selection_changed.emit(self._task_id, checked)
        )
        header.addWidget(self.selection_checkbox)
        self.title_label = ElidingLabel()
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setStyleSheet("font-weight: 600;")
        header.addWidget(self.title_label, 1)
        self.state_badge = TaskStateBadge()
        header.addWidget(self.state_badge)
        self.badge_label = QLabel()
        self.badge_label.setProperty("muted", True)
        header.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(header)

        self.progress_bar = ProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)

        footer = QHBoxLayout()
        footer.setSpacing(6)
        self.status_label = QLabel()
        self.status_label.setProperty("muted", True)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.status_label)
        footer.addStretch(1)
        self.buttons = {
            "pause": PushButton("暂停"),
            "resume": PushButton("继续"),
            "suspend": PushButton("停止并保留进度"),
            "retry": PushButton("重试"),
            "details": PushButton("详情"),
            "open_folder": PushButton("打开文件夹"),
            "cancel": PushButton("取消并删除缓存"),
            "retry_without_cookies": PushButton("无 Cookie 重试"),
            "reparse": PushButton("重新解析并重试"),
            "remove": PushButton("仅移除记录，保留缓存"),
            "delete_cache": PushButton("删除缓存与记录"),
        }
        self.task_actions_button = PushButton("任务操作")
        self.task_actions_menu = QMenu(self.task_actions_button)
        self.menu_actions = {}
        direct = {"pause", "resume", "retry", "details", "open_folder"}
        for name, button in self.buttons.items():
            button.setParent(self)
            button.hide()
            button.clicked.connect(lambda _checked=False, action=name: self.action_requested.emit(action))
            if name in direct:
                footer.addWidget(button)
        for name in ("suspend", "retry_without_cookies", "reparse", "cancel", "remove", "delete_cache"):
            if name == "cancel":
                self.task_actions_menu.addSeparator()
            action = self.task_actions_menu.addAction(self.buttons[name].text())
            action.triggered.connect(self.buttons[name].click)
            self.menu_actions[name] = action
        self.task_actions_button.setMenu(self.task_actions_menu)
        footer.addWidget(self.task_actions_button)
        layout.addLayout(footer)

    def apply(self, task: DownloadTask) -> None:
        self._task_id = task.task_id
        state = task.effective_state
        badge_state, title = {
            DownloadTaskState.QUEUED: ("neutral", "等待中"),
            DownloadTaskState.RUNNING: ("running", "下载中"),
            DownloadTaskState.PAUSED: ("paused", "已暂停"),
            DownloadTaskState.SUSPENDED: ("paused", "已停止 · 可继续"),
            DownloadTaskState.COMPLETED: ("completed", "已完成"),
            DownloadTaskState.FAILED: ("failed", "下载失败"),
            DownloadTaskState.CANCELLED: ("neutral", "已取消"),
        }[state]
        if state is DownloadTaskState.RUNNING and task.suspend_requested:
            badge_state, title = "paused", "正在停止"
        self.state_badge.set_state(badge_state, title)
        self.title_label.setText(self._elide(task.media.title or task.filename))
        self.title_label.setToolTip(task.media.title or task.filename)
        self.badge_label.setText(selection_badge(task.media, task.selection))
        self.status_label.setText(self._status_text(task, state))
        self.status_label.setToolTip(self._tooltip(task))
        self._apply_progress(task, state)
        # On a suspended task "retry" *is* the resume, so it must not read as
        # "start over" -- that is the exact wording the break-point stop exists
        # to disprove.
        self.buttons["retry"].setText(
            (
                "重新解析并继续"
                if task.needs_reparse
                else "继续下载" if state is DownloadTaskState.SUSPENDED else "重试"
            )
        )
        self.buttons["open_folder"].setToolTip("打开此任务的输出目录。")
        self.buttons["cancel"].setToolTip("停止任务并删除本任务保留的 .part 缓存。")
        if state is DownloadTaskState.COMPLETED:
            self.buttons["remove"].setText("移除记录")
            self.buttons["remove"].setToolTip("只移除此任务记录，已下载的视频或字幕文件会保留。")
        else:
            self.buttons["remove"].setText("仅移除记录，保留缓存")
            self.buttons["remove"].setToolTip("只移除此任务记录，保留已下载的断点缓存。")
        self.buttons["delete_cache"].setToolTip(
            "移除任务记录并永久删除它的 .part 断点缓存。已完成的视频文件不会删除。"
        )
        self.buttons["suspend"].setToolTip(
            "结束下载进程并释放并发槽位，已下载的部分保留在磁盘上，可随时继续。"
        )
        visible = self._visible_actions(task, state)
        for name, button in self.buttons.items():
            button.setVisible(name in visible and name not in self.menu_actions)
            if name in self.menu_actions:
                action = self.menu_actions[name]
                action.setText(button.text())
                action.setToolTip(button.toolTip())
                action.setVisible(name in visible)
        self.task_actions_button.setVisible(bool(visible.intersection(self.menu_actions)))

    # ------------------------------------------------------------------ parts

    def _apply_progress(self, task: DownloadTask, state: DownloadTaskState) -> None:
        if state is DownloadTaskState.QUEUED:
            self.progress_bar.setValue(0)
            return
        if state is DownloadTaskState.COMPLETED:
            self.progress_bar.setValue(100)
            return
        # PAUSED / FAILED / CANCELLED keep whatever the last progress line said.
        percent = task.progress_estimate.percent
        if percent is None and task.progress is not None:
            percent = task.progress.percent
        if percent is not None:
            self.progress_bar.setValue(max(0, min(100, int(percent))))

    def _status_text(self, task: DownloadTask, state: DownloadTaskState) -> str:
        if state is DownloadTaskState.QUEUED:
            if task.resumable_bytes > 0:
                return f"等待中 · 可续传 {format_bytes(task.resumable_bytes)}"
            return "等待中"
        if state is DownloadTaskState.RUNNING:
            if task.suspend_requested:
                # yt-dlp does not die instantly, and a row that still reads
                # "下载中" invites a second click on 取消 -- which discards the
                # very bytes the first click asked to keep.
                return "正在停止 · 保留已下载的部分…"
            return progress_summary(task.progress, task.progress_estimate)
        if state is DownloadTaskState.PAUSED:
            return "已暂停" if task.worker is not None else "已暂停（未占用槽位）"
        if state is DownloadTaskState.SUSPENDED:
            if task.needs_reparse:
                return (
                    f"已停止 · 续传前需重新解析，当前保留 {format_bytes(task.resumable_bytes)}"
                    if task.resumable_bytes
                    else "已停止 · 续传前需重新解析，断点缓存仍可检查"
                )
            if task.resumable_bytes > 0:
                return (
                    f"已停止 · 已保留 {format_bytes(task.resumable_bytes)}，"
                    "点击“继续下载”从断点续传"
                )
            # resumable_bytes counts .part files only. A stop that landed after
            # yt-dlp finished leaves a complete file instead, so "nothing was
            # kept" would be a lie -- say what is certain and no more.
            return task.handoff_note or "已停止 · 点击“继续下载”继续未完成的下载"
        if state is DownloadTaskState.COMPLETED:
            return task.handoff_note or "已完成"
        if state is DownloadTaskState.CANCELLED:
            # A cancel that lost the race with the atomic commit still leaves a
            # usable file behind; say so instead of implying nothing was written.
            return task.handoff_note or "已取消"
        return (
            task.persisted_error_summary
            or (redact_text(str(task.error)) if task.error is not None else "下载失败")
        )

    @staticmethod
    def _tooltip(task: DownloadTask) -> str:
        notes = []
        if task.result is not None:
            if task.result.error_summary:
                notes.append(task.result.error_summary)
            if task.result.degradation_reason:
                notes.append(task.result.degradation_reason)
        if task.result is not None and task.result.output_path:
            notes.append(task.result.output_path)
        if task.persisted_error_detail:
            notes.append(task.persisted_error_detail)
        elif isinstance(task.error, MediaSourceError) and task.error.detail:
            notes.append(redact_text(task.error.detail))
        return "\n".join(notes)

    @staticmethod
    def _visible_actions(task: DownloadTask, state: DownloadTaskState) -> set[str]:
        actions = {"details", "open_folder"}
        if state is DownloadTaskState.QUEUED:
            # No "remove": the queue refuses to drop a non-terminal task, so the
            # button did nothing while implying the row (and its resumable
            # bytes) had been discarded. Cancel is the real exit from a queue.
            actions.update({"pause", "suspend", "cancel"})
        elif state is DownloadTaskState.RUNNING:
            actions.update({"pause", "suspend", "cancel"})
        elif state is DownloadTaskState.PAUSED:
            actions.update({"resume", "suspend", "cancel"})
        elif state in {
            DownloadTaskState.SUSPENDED,
            DownloadTaskState.CANCELLED,
            DownloadTaskState.FAILED,
        }:
            actions.add("retry")

        if state in {DownloadTaskState.QUEUED, DownloadTaskState.RUNNING, DownloadTaskState.PAUSED}:
            actions.add("cancel")
            return actions
        actions.add("remove")
        if state is not DownloadTaskState.COMPLETED:
            actions.add("delete_cache")
        recovery = (
            task.error.recovery_actions if isinstance(task.error, MediaSourceError) else ()
        )
        if RecoveryAction.RETRY_WITHOUT_COOKIES in recovery:
            actions.add("retry_without_cookies")
        if RecoveryAction.REPARSE_MEDIA in recovery and not task.needs_reparse:
            actions.add("reparse")
        return actions

    @staticmethod
    def _elide(value: str, limit: int = 64) -> str:
        return value if len(value) <= limit else value[: limit - 1] + "…"
