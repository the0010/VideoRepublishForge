from __future__ import annotations

import atexit
import os
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from typing import Callable
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRect,
    QSize,
    QThread,
    QTimer,
    QUrl,
    Qt,
    pyqtSignal as Signal,
)
from PyQt5.QtGui import QDesktopServices, QFont, QKeySequence, QPixmap, QTextCursor
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QBoxLayout,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QDialog,
    QDialogButtonBox,
    QMessageBox,
    QPlainTextEdit,
    QMenu,
    QScrollArea,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    Pivot,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    TextEdit,
    TransparentPushButton,
)

from core.redaction import redact_text
from gui.fluent_dialogs import exec_modal
from gui.animated_visibility import motion_reduced
from gui.fluent_theme import apply_page_title_style, apply_primary_button_style
from gui.design_tokens import (
    COMPACT_CONTENT_WIDTH,
    DOCUMENT_TITLE_PIXEL_SIZE,
    PAGE_CONTENT_MARGINS,
    PAGE_SECTION_SPACING,
    PANE_DEFAULT_WIDTH,
    PANE_MAX_WIDTH,
    PANE_MIN_WIDTH,
    PANEL_CONTENT_MARGINS,
    TOOLBAR_SPACING,
)
from gui.native_title_bar import install_native_title_bar_sync
from gui.components.online_parse_result_list import OnlineParseResultList, OnlineTaskFilterList
from gui.components.online_video_parameter_dialog import OnlineVideoParameterDialog
from gui.components.online_video_settings_dialog import AUTH_SOURCE_LABELS, OnlineVideoSettingsDialog
from gui.components.online_video_task_row import OnlineVideoTaskRow
from gui.components.responsive_widgets import ElidingLabel
from gui.components.workspace_shell import Divider, PaneDrawer, WorkspaceSurface
from gui.online_video_queue import (
    DownloadQueueManager,
    DownloadTaskState,
    format_bytes,
    format_duration,
    format_size_estimate,
    selection_badge,
    serialize_download_task,
)
from media_source.auth.auth_service import AuthService, AuthSource
from media_source.auth.cookie_sentinel import CookieSentinel
from media_source.auth.pot_manager import PotProviderManager
from media_source.download_service import DownloadService
from media_source.download_task_store import DownloadTaskStore
from media_source.embedded_metadata import from_media_info
from media_source.errors import (
    CancelledError,
    ExecutableNotFoundError,
    MediaSourceError,
    NoFormatsError,
    RecoveryAction,
)
from media_source.format_selector import FormatSelector
from media_source.media_validator import MediaValidator
from media_source.models import DownloadSelection, MediaInfo
from media_source.size_estimator import estimate_selection_size
from media_source.partial_registry import PartialDownloadRegistry
from media_source.settings import load_online_video_settings
from media_source.yt_dlp_parser import YtDlpParser
from media_source.yt_dlp_runner import YtDlpRunner
from subforge_app.performance_trace import traced


#: 解析视图左窗格内含多行链接输入，比翻译页略宽。
_PARSE_PANE_DEFAULT_WIDTH = PANE_DEFAULT_WIDTH + 40
_PARSE_PANE_MAX_WIDTH = PANE_MAX_WIDTH + 60
#: 右侧内容至少这么宽时，封面与信息表左右并排；更窄时上下排。
_MEDIA_DETAILS_SIDE_BY_SIDE_WIDTH = 520
#: 右侧能容纳详情与任务操作时并排显示，否则只显示当前内容。
_MEDIA_QUEUE_SIDE_BY_SIDE_WIDTH = 880
#: 窄窗口抽屉的滑入/滑出时长，与翻译页、语音页一致。
_PANE_DRAWER_DURATION_MS = 170


def _matches_state_filter(state, state_filter) -> bool:
    """下载任务状态是否落在某个状态筛选项里；列表计数与任务行显隐共用。"""
    if state_filter == "running" and state is not DownloadTaskState.RUNNING:
        return False
    if state_filter == "queued" and state is not DownloadTaskState.QUEUED:
        return False
    if state_filter == "paused" and state not in {
        DownloadTaskState.PAUSED,
        DownloadTaskState.SUSPENDED,
    }:
        return False
    if state_filter in {"completed", "failed", "cancelled"} and state.value != state_filter:
        return False
    return True


class _StatusLabel(ElidingLabel):
    """单行状态文字：放不下时省略，完整文字留在工具提示里。"""

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)


class _ParseWorker(QThread):
    completed = Signal(object)
    failed = Signal(object)

    def __init__(self, parser: YtDlpParser, url: str, *, use_cookies: bool, parent=None) -> None:
        super().__init__(parent)
        self._parser = parser
        self._url = url
        self._use_cookies = use_cookies
        self._cancel_event = Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            self.completed.emit(
                self._parser.parse(
                    self._url,
                    cancel_event=self._cancel_event,
                    use_cookies=self._use_cookies,
                )
            )
        except Exception as error:
            self.failed.emit(error)


class _FunctionWorker(QThread):
    completed = Signal(object)
    failed = Signal(object)

    def __init__(self, operation: Callable[[], object], parent=None) -> None:
        super().__init__(parent)
        self._operation = operation

    def run(self) -> None:
        try:
            self.completed.emit(self._operation())
        except Exception as error:
            self.failed.emit(error)


class _ThumbnailWorker(QThread):
    completed = Signal(bytes)

    def __init__(self, url: str, parent=None) -> None:
        super().__init__(parent)
        self._url = url
        self._cancel_event = Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            request = Request(self._url, headers={"User-Agent": "LinguaForge"})
            with urlopen(request, timeout=5) as response:
                data = response.read()
            if not self._cancel_event.is_set():
                self.completed.emit(data)
        except Exception:
            pass


class _MediaDetailsScroll(QScrollArea):
    """高度自适应内容的解析详情视口。

    QScrollArea 自身的 sizeHint 拿不到内容小部件的真实需要高度：widgetResizable
    只把内容拉到视口宽度，高度上报的是上一拍视口的大小，于是外层布局拿一个过时
    的矮 hint 去分配，卡片无法包裹视频信息。这里把内容在当前宽度下的真实高度
    （``heightForWidth``）作为自己的 sizeHint：卡片高度因此贴合内容；内容超过
    ``max_height`` 或页面排不下时回退为视口内滚动，卡片下方的按钮始终可见。

    布局重新读取本 hint 的时机由真实内容变化驱动：消息、字段或恢复按钮变化处
    调 ``updateGeometry()`` 触发下一次布局，不需要逐帧计时器。
    """

    def __init__(self, measure: Callable[[], int], max_height: int, parent=None) -> None:
        super().__init__(parent)
        self._measure = measure
        self._max_height = max_height

    def _content_height(self) -> int:
        if callable(self._measure):
            height = self._measure()
            if height > 0:
                return height + 2 * self.frameWidth()
        return super().sizeHint().height()

    def sizeHint(self) -> QSize:
        width_hint = super().sizeHint().width()
        return QSize(width_hint, min(self._content_height(), self._max_height))


class _MultiUrlEdit(TextEdit):
    """Multiline URL input with a Ctrl+Enter shortcut and LineEdit-like accessors."""

    returnPressed = Signal()

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, value: str) -> None:
        self.setPlainText(value)

    def keyPressEvent(self, event) -> None:
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self.returnPressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


@dataclass
class ParseResult:
    """One URL's session-only parse outcome and any downloads launched from it."""

    result_id: str
    url: str
    state: str = "waiting"
    media: MediaInfo | None = None
    error_message: str = ""
    recovery_actions: tuple[RecoveryAction, ...] = ()
    download_state: str = ""


@dataclass
class SubtitleHandoff:
    """One online subtitle offered to the translation queue, plus the answer.

    Qt signals cannot return a value, so 「已加入翻译队列」 used to be a guess the
    sender made about a receiver it never heard back from: the page reported the
    import and switched pages while `MainWindow` was rejecting the file (N-09).
    The receiver now writes its verdict here *before* ``emit()`` returns (the
    connection is direct), and the page reports what actually happened.
    """

    path: str
    accepted: bool = False
    #: 面向用户的一句话，只在 ``accepted`` 为假时使用。
    note: str = ""

    def accept(self) -> None:
        self.accepted = True
        self.note = ""

    def reject(self, note: str) -> None:
        self.accepted = False
        self.note = note


class _TaskDetailsDialog(QDialog):
    """Read-only, selectable task diagnostics shown from a queue row."""

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("下载任务详情")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setMinimumSize(640, 420)
        install_native_title_bar_sync(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        title = QLabel("下载任务详情", self)
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)

        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setReadOnly(True)
        self.text_edit.setPlainText(text)
        self.text_edit.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        layout.addWidget(self.text_edit, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class OnlineVideoPage(QWidget):
    """Parse several online-video URLs, download them concurrently, hand each on.

    A finished task goes to one of two places: a plain media download to the
    Whisper page for transcription, and any task that carries a site-provided
    SRT straight to the translation queue, because that SRT *is* the transcript.
    The second kind still downloads the video -- what it skips is Whisper, not
    the download; only the narrower ``--skip-download`` task produces no media.
    """

    _WHISPER_PRODUCER_ID = "online-video"

    request_whisper_page = Signal()
    request_translation_page = Signal()
    #: One :class:`SubtitleHandoff`：交出一份已落盘的在线字幕，并等接收端写回结论。
    subtitle_ready = Signal(object)
    subtitle_source_discovered = Signal(str, str, str)
    metadata_discovered = Signal(object)

    _REPAINT_INTERVAL_MS = 200
    #: 解析详情视口高度上限：内容更少时贴合内容，更多时视口内滚动。
    _MEDIA_DETAILS_MAX_HEIGHT = 420
    #: 小窗口里布局压缩视口时的保底高度，沿用旧实现的最小视口高度。
    _MEDIA_DETAILS_MIN_HEIGHT = 64

    def __init__(self, whisper_page, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("onlineVideoInterface")
        self._whisper_page = whisper_page
        self._app_root = Path(__file__).resolve().parents[2]
        self._media: MediaInfo | None = None
        self._parse_worker: _ParseWorker | None = None
        self._thumbnail_worker: _ThumbnailWorker | None = None
        self._displayed_thumbnail_url: str | None = None
        self._thumbnail_workers: set[_ThumbnailWorker] = set()
        self._cookie_refresh_worker: _FunctionWorker | None = None
        #: 解析前刷新 Cookie 时暂存的首个 (url, use_cookies)，刷新后继续批次。
        self._pending_parse: tuple[str, bool] | None = None
        self._parse_results: dict[str, ParseResult] = {}
        self._parse_result_order: list[str] = []
        self._selected_result_id: str | None = None
        self._next_parse_result_number = 0
        self._parse_queue: list[str] = []
        self._active_result_id: str | None = None
        self._batch_result_ids: list[str] = []
        self._batch_total = 0
        self._batch_completed = 0
        self._batch_active = False
        self._batch_cancel_requested = False
        self._batch_use_cookies = True
        self._batch_refresh_considered = False
        self._function_workers: set[_FunctionWorker] = set()
        self._shutdown_complete = False
        self._shutting_down = False
        self._parse_generation = 0
        # Page-level recovery actions now serve parsing only; download recovery
        # lives on the individual task rows.
        self._reparse_then_retry_task: str | None = None
        self._pending_task_reparse_ids: list[str] = []
        self._pending_settings = None
        self._task_rows: dict[str, OnlineVideoTaskRow] = {}
        self._rendered_states: dict[str, DownloadTaskState] = {}
        self._selected_task_ids: set[str] = set()
        self._dirty_task_ids: set[str] = set()
        self._navigated_this_drain = False
        self._whisper_producer_open = False
        self._partials = PartialDownloadRegistry(self._app_root)
        self._task_store = DownloadTaskStore()
        self._loading_tasks = False
        self._persistence_error_reported = False
        self._partial_entry_widgets: dict[str, QWidget] = {}
        self.queue = DownloadQueueManager(parent=self)
        self.queue.task_added.connect(self._on_task_added)
        self.queue.task_updated.connect(self._on_task_updated)
        self.queue.task_completed.connect(self._on_task_completed)
        self.queue.task_failed.connect(self._on_task_failed)
        self.queue.task_removed.connect(self._on_task_removed)
        self.queue.queue_drained.connect(self._on_queue_drained)
        self._repaint_timer = QTimer(self)
        self._repaint_timer.setInterval(self._REPAINT_INTERVAL_MS)
        self._repaint_timer.timeout.connect(self._flush_dirty_rows)
        self._task_persist_timer = QTimer(self)
        self._task_persist_timer.setSingleShot(True)
        self._task_persist_timer.setInterval(450)
        self._task_persist_timer.timeout.connect(self._persist_tasks)
        self._build_ui()
        self._build_shortcuts()
        self._set_tab_order()
        self._rebuild_services(load_online_video_settings())
        self._restore_saved_tasks()
        self._reclaim_stale_partials()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_CONTENT_MARGINS)
        root.setSpacing(PAGE_SECTION_SPACING)
        self._pane_states: dict[str, dict] = {}
        self._active_view = "parse"
        self._content_side_by_side = False
        self._content_sizes = [320, 560]

        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(TOOLBAR_SPACING)
        self.workflow_title = QLabel("在线视频")
        self.workflow_title.setObjectName("onlineVideoTitle")
        apply_page_title_style(self.workflow_title)
        heading.addWidget(self.workflow_title)
        self.view_navigation = Pivot(self)
        self.view_navigation.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.view_navigation.addItem("parse", "解析详情")
        self.view_navigation.addItem("queue", "下载队列 · 0")
        for item in self.view_navigation.items.values():
            # 与语音转字幕页头的子页切换同一字号。
            item_font = QFont(item.font())
            item_font.setPixelSize(12)
            item.setFont(item_font)
        heading.addStretch()
        root.addLayout(heading)

        parse_view = self._build_parse_view()
        heading.insertWidget(1, self.btn_toggle_parse_pane)
        heading.insertWidget(2, self.view_navigation)
        # 访问与下载设置不进本页布局：Cookie、POT Provider 和下载参数都是全局配置，
        # 归「设置 → 在线视频下载」栏显示。卡片仍由本页构造并持有——状态标签和刷新、
        # 设置按钮的信号都挂在本页上——设置页用 `take_auth_card()` 接过去；没人来接
        # 时它就留在本页里隐藏着。
        self.auth_card = self._build_auth_card()
        self.auth_card.setParent(self)
        self.auth_card.hide()
        self.view_navigation.currentItemChanged.connect(self._show_view)
        self.show_view("parse")
        root.addWidget(parse_view, 1)
        self._update_media_details_direction(self._media_card.width())
        self._refresh_queue_summary()

    def _show_view(self, route: str) -> None:
        self._active_view = "queue" if route == "queue" else "parse"
        if route != "queue":
            self._close_pane_drawer("queue", animated=False)
        self._apply_content_visibility()

    def show_view(self, route: str) -> None:
        self._show_view(route)
        self.view_navigation.setCurrentItem(route)

    def _apply_content_visibility(self) -> None:
        for route, widget in (("parse", self.parse_details_pane), ("queue", self.queue_card)):
            visible = self._content_side_by_side or route == self._active_view
            policy = QSizePolicy.Preferred if visible else QSizePolicy.Ignored
            widget.setSizePolicy(policy, policy)
            widget.setVisible(visible)
        self.view_navigation.setVisible(not self._content_side_by_side)

    def _update_content_mode(self, width: int) -> None:
        side_by_side = width >= _MEDIA_QUEUE_SIDE_BY_SIDE_WIDTH
        if side_by_side == self._content_side_by_side:
            return
        if self._content_side_by_side:
            self._content_sizes = self.content_splitter.sizes()
            focused = self.window().focusWidget()
            if focused is not None:
                if self.queue_card.isAncestorOf(focused):
                    self._active_view = "queue"
                elif self.parse_details_pane.isAncestorOf(focused):
                    self._active_view = "parse"
        self._content_side_by_side = side_by_side
        self._apply_content_visibility()
        self.view_navigation.setCurrentItem(self._active_view)
        if side_by_side:
            self.content_splitter.setSizes(self._content_sizes)

    def _set_parse_busy(self, busy: bool) -> None:
        self.parse_button.setEnabled(not busy)
        self.cancel_parse_button.setEnabled(busy)
        previous = self.parse_command_stack.currentWidget()
        had_focus = previous is not None and previous.hasFocus()
        command = self.cancel_parse_button if busy else self.parse_button
        self.parse_command_stack.setCurrentWidget(command)
        if previous is not command and had_focus:
            command.setFocus(Qt.OtherFocusReason)

    def _card(self, title: str, description: str = "") -> tuple[SimpleCardWidget, QVBoxLayout]:
        card = SimpleCardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(*PANEL_CONTENT_MARGINS)
        layout.setSpacing(TOOLBAR_SPACING)
        heading = QLabel(title)
        heading.setProperty("sectionHeading", True)
        heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(heading)
        if description:
            note = QLabel(description)
            note.setWordWrap(True)
            note.setProperty("muted", True)
            layout.addWidget(note)
        return card, layout

    # ------------------------------------------------------------------
    # 单层工作区：左窗格 + 右内容 + 状态栏，窄窗口左窗格收进抽屉

    @staticmethod
    def _transparent_region(name: str, margins=(0, 0, 0, 0)) -> tuple[QWidget, QVBoxLayout]:
        widget = QWidget()
        widget.setObjectName(name)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(*margins)
        layout.setSpacing(0)
        return widget, layout

    def _build_workspace(
        self,
        route: str,
        pane: QWidget,
        content: QWidget,
        status: QWidget,
        toggle: QWidget,
        *,
        pane_width: int,
        pane_max_width: int,
        drawer_name: str,
        focus_target: QWidget,
        drawer_only: bool = False,
    ) -> QWidget:
        surface = QWidget() if drawer_only else WorkspaceSurface()
        surface.setObjectName(f"online{route.capitalize()}WorkspaceSurface")
        layout = QVBoxLayout(surface)
        # Keep children inside the painted 1 px outline.
        margin = 0 if drawer_only else 1
        layout.setContentsMargins(margin, margin, margin, margin)
        layout.setSpacing(0)
        pane.setMinimumWidth(PANE_MIN_WIDTH)
        pane.setMaximumWidth(pane_max_width)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName(f"online{route.capitalize()}PaneSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)
        splitter.addWidget(pane)
        splitter.addWidget(content)
        # 拖动只改左窗格宽度；窗口缩放把增减的宽度全部交给右侧内容。
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([pane_width, pane_width * 3])
        if not drawer_only:
            surface.set_file_pane(pane)
        layout.addWidget(splitter, 1)
        layout.addWidget(status)
        drawer = PaneDrawer(surface, accessible_name=drawer_name)
        drawer.setObjectName(f"online{route.capitalize()}PaneDrawer")
        drawer.hide()
        animation = QPropertyAnimation(drawer, b"pos", self)
        animation.setDuration(_PANE_DRAWER_DURATION_MS)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        state = dict(
            surface=surface, pane=pane, content=content, body=splitter, drawer=drawer,
            animation=animation, toggle=toggle, focus=focus_target,
            collapsed=False, open=False, opening=False, width=pane_width,
            drawer_only=drawer_only,
        )
        self._pane_states[route] = state
        drawer.closeRequested.connect(lambda: self._close_pane_drawer(route))
        animation.finished.connect(lambda: self._pane_drawer_animation_finished(state))
        splitter.splitterMoved.connect(lambda *_: state.update(width=splitter.sizes()[0]))
        surface.installEventFilter(self)
        content.installEventFilter(self)
        if drawer_only:
            self._update_pane_mode(state, 0)
        return surface

    def eventFilter(self, watched, event) -> bool:
        event_type = event.type()
        if event_type == QEvent.Resize:
            if watched is getattr(self, "_media_card", None):
                self._update_media_details_direction(event.size().width())
            elif watched is getattr(self, "content_splitter", None):
                self._update_content_mode(event.size().width())
            for state in getattr(self, "_pane_states", {}).values():
                if watched is state["surface"]:
                    self._update_pane_mode(state, event.size().width())
        elif event_type == QEvent.MouseButtonPress:
            for route, state in getattr(self, "_pane_states", {}).items():
                if watched is state["content"] and state["open"]:
                    self._close_pane_drawer(route)
        elif (event_type == QEvent.DynamicPropertyChange
              and bytes(event.propertyName()) == b"reduceDisclosureMotion"
              and motion_reduced(self)):
            # 偏好在抽屉滑动中途开启时，立即放到终点。
            for state in getattr(self, "_pane_states", {}).values():
                animation = state["animation"]
                if animation.state() == QPropertyAnimation.Running:
                    animation.setCurrentTime(animation.totalDuration())
        return super().eventFilter(watched, event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(True)
        owner = self
        while owner is not None:
            owner.installEventFilter(self)
            owner = owner.parentWidget()
        for state in self._pane_states.values():
            self._update_pane_mode(state, state["surface"].width())
        self._update_content_mode(self.content_splitter.width())

    def hideEvent(self, event) -> None:
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(False)
        for route in tuple(self._pane_states):
            self._close_pane_drawer(route, animated=False)
        super().hideEvent(event)

    # ------------------------------------------------------------------
    # 键盘：F6 切换区域，Ctrl+L 输入链接，Ctrl+F 搜索队列

    def _build_shortcuts(self) -> None:
        def focus_url():
            if self.is_pane_collapsed("parse"):
                self.open_parse_drawer()
            self.url_edit.setFocus(Qt.ShortcutFocusReason)

        def focus_search():
            if self.queue_card.isVisible():
                self.task_search_edit.setFocus(Qt.ShortcutFocusReason)
                self.task_search_edit.selectAll()

        # 列表外壳把区域焦点交给内部列表，保留方向键导航和 Tab 顺序。
        self.parse_result_list.setFocusProxy(self.parse_result_list.list_widget)
        self.task_filter_list.setFocusProxy(self.task_filter_list.list_widget)
        bindings = (
            (QKeySequence(Qt.Key_F6), lambda: self.cycle_focus(1)),
            (QKeySequence(Qt.SHIFT + Qt.Key_F6), lambda: self.cycle_focus(-1)),
            (QKeySequence("Ctrl+L"), focus_url),
            (QKeySequence(QKeySequence.Find), focus_search),
        )
        self._shortcuts = []
        for sequence, handler in bindings:
            shortcut = QShortcut(sequence, self)
            # 与翻译页、语音页一致：窗口级上下文，只在本页显示时启用。
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)

    def _current_view(self) -> str:
        if self._content_side_by_side:
            focused = self.window().focusWidget()
            if focused is not None and self.queue_card.isAncestorOf(focused):
                return "queue"
            if focused is not None and (
                self.parse_details_pane.isAncestorOf(focused) or self.source_pane.isAncestorOf(focused)
            ):
                return "parse"
        return self._active_view

    def _focus_regions(self) -> tuple[QWidget, ...]:
        if self._content_side_by_side:
            source = self.parse_result_list if self._parse_result_order else self.url_edit
            if self.is_pane_collapsed("parse") and not self.is_pane_drawer_open("parse"):
                source = self.btn_toggle_parse_pane
            return (
                source, self._scroll_area, self.parameters_button,
                self.btn_toggle_queue_pane, self.task_search_edit,
                self.clear_finished_button if self.clear_finished_button.isEnabled() else self.queue_actions_button,
            )
        route = self._current_view()
        state = self._pane_states[route]
        if route == "parse":
            items = self.parse_result_list if self._parse_result_order else self.url_edit
            content = self._scroll_area
            command = self.parameters_button if self.parameters_button.isEnabled() else self.parse_button
        else:
            items = self.btn_toggle_queue_pane
            content = self.task_search_edit
            command = self.clear_finished_button if self.clear_finished_button.isEnabled() else self.queue_actions_button
        if state["collapsed"] and not state["open"]:
            items = state["toggle"]
        return (items, content, command)

    def cycle_focus(self, step=1) -> None:
        regions = [widget for widget in self._focus_regions()
                   if widget.isVisible() and widget.isEnabled()]
        if not regions:
            return
        focused = self.window().focusWidget()
        current = next((index for index, widget in enumerate(regions)
                        if widget is focused or widget.isAncestorOf(focused)), None)
        for state in self._pane_states.values():
            if current is None and state["drawer"].isAncestorOf(focused):
                current = regions.index(state["toggle"]) if state["toggle"] in regions else 0
        target = regions[0 if current is None else (current + step) % len(regions)]
        if target not in (self.parse_result_list, self.url_edit, self.task_filter_list):
            for route in self._pane_states:
                self._close_pane_drawer(route)
        target.setFocus(Qt.TabFocusReason if step > 0 else Qt.BacktabFocusReason)

    def _set_tab_order(self) -> None:
        items = self.view_navigation.items
        chain = [items[route] for route in ("parse", "queue") if route in items]
        names = (
            "btn_toggle_parse_pane", "url_edit", "add_urls_button", "replace_urls_button",
            "parse_button", "parse_result_list", "_scroll_area", "parameters_button",
            "btn_toggle_queue_pane", "task_filter_list", "task_search_edit", "task_sort_combo",
            "select_visible_tasks_button", "deselect_tasks_button", "batch_start_button",
            "batch_pause_button", "selection_actions_button", "queue_scroll",
            "clear_finished_button", "queue_actions_button",
        )
        chain += [getattr(self, name) for name in names if hasattr(self, name)]
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    def _update_pane_mode(self, state: dict, width: int) -> None:
        collapsed = state["drawer_only"] or width < COMPACT_CONTENT_WIDTH
        if collapsed == state["collapsed"]:
            if state["open"]:
                state["drawer"].setGeometry(self._pane_drawer_geometry(state))
            return
        pane = state["pane"]
        route = next(key for key, value in self._pane_states.items() if value is state)
        if collapsed:
            # 不在这里记宽度：窗口变窄时分割器可能已把左窗格挤到最小，
            # 只有用户拖动（splitterMoved）才改变要恢复的宽度。
            state["collapsed"] = True
            if not state["drawer_only"]:
                state["surface"].set_file_pane(None)
            state["drawer"].set_pane(pane)
        else:
            focused = pane.isAncestorOf(self.window().focusWidget())
            self._close_pane_drawer(route, animated=False)
            state["collapsed"] = False
            splitter = state["body"]
            splitter.insertWidget(0, pane)
            pane.show()
            state["surface"].layout().activate()
            splitter.setSizes([state["width"],
                               max(1, splitter.width() - splitter.handleWidth() - state["width"])])
            state["surface"].set_file_pane(pane)
            if focused:
                state["focus"].setFocus(Qt.OtherFocusReason)
        state["toggle"].setVisible(collapsed)

    @staticmethod
    def _pane_drawer_geometry(state: dict) -> QRect:
        body = state["body"].geometry()
        width = max(PANE_MIN_WIDTH, min(_PARSE_PANE_DEFAULT_WIDTH, body.width() - 48))
        return QRect(body.x(), body.y(), width, body.height())

    def is_pane_collapsed(self, route: str) -> bool:
        return bool(self._pane_states[route]["collapsed"])

    def is_pane_drawer_open(self, route: str) -> bool:
        return bool(self._pane_states[route]["open"])

    def _toggle_pane_drawer(self, route: str) -> None:
        if self._pane_states[route]["open"]:
            self._close_pane_drawer(route)
        else:
            self._open_pane_drawer(route)

    def _open_pane_drawer(self, route: str) -> None:
        state = self._pane_states[route]
        if not state["collapsed"] or state["open"]:
            return
        state["open"] = True
        end = self._pane_drawer_geometry(state)
        drawer = state["drawer"]
        # 首次聚焦列表可能顺带确定当前行，这不是用户的选择，不能把抽屉收回。
        state["opening"] = True
        try:
            drawer.setGeometry(end)
            drawer.show()
            drawer.raise_()
            self._slide_pane_drawer(state, QPoint(end.x() - end.width(), end.y()), end.topLeft())
            target = state["focus"]
            if route == "parse" and not self._parse_result_order:
                target = self.url_edit
            target.setFocus(Qt.OtherFocusReason)
        finally:
            state["opening"] = False

    def _close_pane_drawer_after_selection(self, route: str) -> None:
        state = self._pane_states.get(route)
        if state is not None and not state["opening"]:
            self._close_pane_drawer(route)

    def _close_pane_drawer(self, route: str, *, animated: bool = True) -> None:
        state = self._pane_states.get(route)
        if not state or not state["open"]:
            return
        state["open"] = False
        drawer = state["drawer"]
        # 焦点在抽屉内时，先交还给切换按钮再收起。
        if drawer.isAncestorOf(self.window().focusWidget()):
            state["toggle"].setFocus(Qt.OtherFocusReason)
        if animated:
            self._slide_pane_drawer(state, drawer.pos(),
                                    QPoint(state["body"].x() - drawer.width(), drawer.y()))
        else:
            state["animation"].stop()
            drawer.hide()

    def _slide_pane_drawer(self, state: dict, start: QPoint, end: QPoint) -> None:
        animation = state["animation"]
        animation.stop()
        if motion_reduced(self) or not self.isVisible():
            state["drawer"].move(end)
            self._pane_drawer_animation_finished(state)
            return
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.start()

    @staticmethod
    def _pane_drawer_animation_finished(state: dict) -> None:
        if not state["open"]:
            state["drawer"].hide()

    def toggle_parse_drawer(self) -> None:
        self._toggle_pane_drawer("parse")

    def open_parse_drawer(self) -> None:
        self._open_pane_drawer("parse")

    def close_parse_drawer(self, *, animated: bool = True) -> None:
        self._close_pane_drawer("parse", animated=animated)

    def toggle_queue_drawer(self) -> None:
        self._toggle_pane_drawer("queue")

    def open_queue_drawer(self) -> None:
        self._open_pane_drawer("queue")

    def close_queue_drawer(self, *, animated: bool = True) -> None:
        self._close_pane_drawer("queue", animated=animated)

    # ------------------------------------------------------------------
    # 解析视图

    def _build_parse_view(self) -> QWidget:
        pane = self._build_source_card()
        self._media_card = self._build_media_card()
        status = self._build_parse_status_bar()
        self.parse_details_pane, details_layout = self._transparent_region("onlineParseDetailsPane")
        details_layout.addWidget(self._media_card, 1)
        details_layout.addWidget(status)
        queue_view = self._build_tasks_card()
        self.content_splitter = QSplitter(Qt.Horizontal)
        self.content_splitter.setObjectName("onlineDetailsQueueSplitter")
        self.content_splitter.setChildrenCollapsible(False)
        self.content_splitter.setHandleWidth(5)
        self.content_splitter.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.content_splitter.addWidget(self.parse_details_pane)
        self.content_splitter.addWidget(queue_view)
        self.content_splitter.setStretchFactor(0, 2)
        self.content_splitter.setStretchFactor(1, 3)
        self.content_splitter.installEventFilter(self)
        empty_status = QWidget()
        empty_status.setFixedHeight(0)
        surface = self._build_workspace(
            "parse", pane, self.content_splitter, empty_status, self.btn_toggle_parse_pane,
            pane_width=_PARSE_PANE_DEFAULT_WIDTH, pane_max_width=_PARSE_PANE_MAX_WIDTH,
            drawer_name="链接与解析结果", focus_target=self.parse_result_list.list_widget,
        )
        self._parse_content = surface
        self.parse_workspace_surface = surface
        self.parse_pane_splitter = self._pane_states["parse"]["body"]
        self.parse_drawer = self._pane_states["parse"]["drawer"]
        self._media_card.installEventFilter(self)
        self._set_media_details(None)
        self._sync_parse_result_list()
        return surface

    def _build_source_card(self) -> QWidget:
        pane, layout = self._transparent_region("onlineParseSourcePane")
        self.source_pane = pane
        inputs = QWidget()
        input_layout = QVBoxLayout(inputs)
        input_layout.setContentsMargins(10, 10, 10, 8)
        input_layout.setSpacing(TOOLBAR_SPACING)
        self.url_edit = _MultiUrlEdit()
        self.url_edit.setAcceptRichText(False)
        self.url_edit.setMinimumHeight(70)
        self.url_edit.setMaximumHeight(120)
        self.url_edit.setPlaceholderText("每行一个视频链接；Ctrl+Enter 解析")
        self.url_edit.setAccessibleName("视频链接")
        self.url_edit.returnPressed.connect(self.start_parse)
        input_layout.addWidget(self.url_edit)

        clipboard_row = QHBoxLayout()
        clipboard_row.setSpacing(TOOLBAR_SPACING)
        self.add_urls_button = PushButton("粘贴并添加")
        self.add_urls_button.clicked.connect(self._add_urls_from_clipboard)
        clipboard_row.addWidget(self.add_urls_button)
        self.replace_urls_button = PushButton("粘贴并替换")
        self.replace_urls_button.clicked.connect(self._replace_urls_from_clipboard)
        clipboard_row.addWidget(self.replace_urls_button)
        clipboard_row.addStretch()
        input_layout.addLayout(clipboard_row)

        parse_row = QHBoxLayout()
        parse_row.addStretch()
        self.parse_button = PrimaryPushButton("解析视频")
        apply_primary_button_style(self.parse_button)
        self.parse_button.clicked.connect(self.start_parse)
        self.parse_command_stack = QStackedWidget()
        self.parse_command_stack.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.parse_command_stack.addWidget(self.parse_button)
        self.cancel_parse_button = PushButton("取消")
        self.cancel_parse_button.setEnabled(False)
        self.cancel_parse_button.clicked.connect(self.cancel_parse)
        self.parse_command_stack.addWidget(self.cancel_parse_button)
        parse_row.addWidget(self.parse_command_stack)
        input_layout.addLayout(parse_row)
        self.parse_progress_label = QLabel("")
        self.parse_progress_label.setWordWrap(True)
        self.parse_progress_label.setMaximumHeight(40)
        self.parse_progress_label.setProperty("muted", True)
        self.parse_progress_label.hide()
        input_layout.addWidget(self.parse_progress_label)
        layout.addWidget(inputs)
        layout.addWidget(Divider())

        self.parse_result_list = OnlineParseResultList()
        self.parse_result_list.resultActivated.connect(self._on_parse_result_activated)
        layout.addWidget(self.parse_result_list, 1)
        return pane

    def _build_recovery_row(self) -> QHBoxLayout:
        recovery_row = QHBoxLayout()
        self.retry_without_cookie_button = PushButton("无 Cookie 重试")
        self.retry_without_cookie_button.clicked.connect(self.retry_without_cookies)
        self.refresh_cookie_button = PushButton("刷新 Cookie")
        self.refresh_cookie_button.clicked.connect(self.refresh_cookies)
        self.reparse_button = PushButton("重新解析")
        self.reparse_button.clicked.connect(self.reparse)
        self.dismiss_recovery_button = PushButton("关闭")
        self.dismiss_recovery_button.clicked.connect(self._hide_recovery_actions)
        for button in (
            self.retry_without_cookie_button,
            self.refresh_cookie_button,
            self.reparse_button,
            self.dismiss_recovery_button,
        ):
            button.hide()
            recovery_row.addWidget(button)
        recovery_row.addStretch()
        return recovery_row

    def _build_media_card(self) -> QWidget:
        content, layout = self._transparent_region("onlineParseResultsCard")
        header = QWidget()
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(12, 10, 12, 8)
        header_layout.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(TOOLBAR_SPACING)
        # 窄窗口时左窗格收起，这个按钮打开链接与结果抽屉。
        self.btn_toggle_parse_pane = TransparentPushButton("链接与结果（0）")
        self.btn_toggle_parse_pane.setObjectName("onlineParsePaneToggle")
        self.btn_toggle_parse_pane.setToolTip("显示视频链接输入与解析结果列表")
        self.btn_toggle_parse_pane.clicked.connect(lambda *_: self.toggle_parse_drawer())
        self.btn_toggle_parse_pane.hide()
        self.media_header_title = _StatusLabel("未选择解析结果")
        self.media_header_title.setObjectName("onlineMediaHeaderTitle")
        self.media_header_title.setAccessibleName("当前解析结果")
        title_font = QFont(self.media_header_title.font())
        title_font.setPixelSize(DOCUMENT_TITLE_PIXEL_SIZE)
        title_font.setWeight(QFont.DemiBold)
        self.media_header_title.setFont(title_font)
        title_row.addWidget(self.media_header_title, 1)
        header_layout.addLayout(title_row)
        self.media_header_meta = _StatusLabel("")
        self.media_header_meta.setProperty("muted", True)
        meta_font = QFont(self.media_header_meta.font())
        meta_font.setPixelSize(12)
        self.media_header_meta.setFont(meta_font)
        header_layout.addWidget(self.media_header_meta)
        layout.addWidget(header)
        layout.addWidget(Divider())

        # 下拉框仍是解析结果的唯一数据源，只是不进布局：左侧列表镜像它的条目，
        # 用户在列表里的选择转给它，走原来的 `_on_parse_result_selected`。
        self.parse_results_combo = ComboBox(self)
        self.parse_results_combo.setMinimumWidth(120)
        self.parse_results_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.parse_results_combo.setMaxVisibleItems(12)
        self.parse_results_combo.currentIndexChanged.connect(self._on_parse_result_selected)
        self.parse_results_combo.hide()
        # 详情占满右侧剩余高度：上限给一个足够大的值，内容超出时视口内滚动。
        self._scroll_area = _MediaDetailsScroll(self._media_details_height, 16777215)
        self._scroll_area.setFocusPolicy(Qt.StrongFocus)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QScrollArea.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 显式 64px 下限压过 QScrollArea 自带的 minimumSizeHint，小窗口压缩时
        # 布局可以一路压到这里而不是中途卡在滚动区自带的底线上。
        self._scroll_area.setMinimumHeight(self._MEDIA_DETAILS_MIN_HEIGHT)
        details = QWidget()
        details_layout = QVBoxLayout(details)
        details_layout.setContentsMargins(12, 12, 12, 12)
        details_layout.setSpacing(8)
        self.selected_result_message = QLabel("解析后在这里确认视频信息")
        self.selected_result_message.setWordWrap(True)
        self.selected_result_message.setTextFormat(Qt.TextFormat.PlainText)
        self.selected_result_message.setProperty("muted", True)
        details_layout.addWidget(self.selected_result_message)
        self.recovery_row = self._build_recovery_row()
        details_layout.addLayout(self.recovery_row)
        row = QBoxLayout(QBoxLayout.LeftToRight)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(TOOLBAR_SPACING)
        self._media_details_row = row
        self.thumbnail_label = QLabel("暂无封面")
        self.thumbnail_label.setFixedSize(168, 96)
        self.thumbnail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_label.setProperty("muted", True)
        row.addWidget(self.thumbnail_label)
        form = QFormLayout()
        self.title_label = self._media_label()
        self.author_label = self._media_label()
        self.duration_label = self._media_label()
        self.streams_label = self._media_label()
        self.size_label = self._media_label()
        self.subtitles_label = self._media_label()
        form.addRow("标题:", self.title_label)
        form.addRow("作者:", self.author_label)
        form.addRow("时长:", self.duration_label)
        form.addRow("音视频流:", self.streams_label)
        form.addRow("总大小:", self.size_label)
        form.addRow("字幕轨:", self.subtitles_label)
        row.addLayout(form, 1)
        # 没有可显示的视频时整块收起，只留上方的提示或失败原因。
        self._media_details_panel = QWidget()
        self._media_details_panel.setLayout(row)
        details_layout.addWidget(self._media_details_panel)
        # 内容少于视口时，让多余空间沉到详情底部而不是摊到各控件里。
        details_layout.addStretch()
        self._scroll_area.setWidget(details)
        self._media_details_widget = details
        layout.addWidget(self._scroll_area, 1)
        return content

    def _build_parse_status_bar(self) -> QWidget:
        bar, layout = self._transparent_region("onlineParseStatusBar")
        layout.addWidget(Divider())
        row = QHBoxLayout()
        row.setContentsMargins(12, 6, 12, 6)
        row.setSpacing(TOOLBAR_SPACING)
        self.status_label = _StatusLabel("就绪")
        self.status_label.setProperty("muted", True)
        row.addWidget(self.status_label, 1)
        self.parameters_button = PushButton("加入下载队列…")
        self.parameters_button.setEnabled(False)
        self.parameters_button.clicked.connect(self.open_parameters)
        row.addWidget(self.parameters_button)
        layout.addLayout(row)
        self.parse_status_bar = bar
        return bar

    def _update_media_details_direction(self, content_width: int) -> None:
        row = getattr(self, "_media_details_row", None)
        if row is None:
            return
        direction = (
            QBoxLayout.TopToBottom
            if content_width < _MEDIA_DETAILS_SIDE_BY_SIDE_WIDTH
            else QBoxLayout.LeftToRight
        )
        if row.direction() == direction:
            return
        row.setDirection(direction)
        row.invalidate()
        details_layout = self._media_details_widget.layout()
        details_layout.invalidate()
        self._media_details_widget.updateGeometry()
        self._scroll_area.updateGeometry()
        self._media_card.layout().invalidate()
        self._media_card.updateGeometry()

    def _media_details_height(self) -> int:
        """详情内容在当前宽度下的自然高度，供自适应视口上报 size hint。"""
        details = self._scroll_area.widget()
        if details is None:
            return 0
        inner = details.layout()
        if inner is None or details.width() <= 0:
            return 0
        return int(inner.heightForWidth(details.width()))

    @staticmethod
    def _media_label() -> QLabel:
        label = QLabel("-")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        return label

    # ------------------------------------------------------------------
    # 下载队列视图

    def _build_tasks_card(self) -> QWidget:
        pane, pane_layout = self._transparent_region("onlineTaskFilterPane")
        self.task_filter_list = OnlineTaskFilterList()
        self.task_filter_list.rowActivated.connect(self._on_task_filter_row)
        pane_layout.addWidget(self.task_filter_list, 1)
        # 状态下拉框仍是筛选的唯一数据源，只是不进布局：左侧状态列表镜像它的条目。
        self.task_filter_combo = ComboBox(self)
        for label, value in (
            ("全部状态", "all"),
            ("下载中", "running"),
            ("等待中", "queued"),
            ("已暂停 / 可续传", "paused"),
            ("已完成", "completed"),
            ("失败", "failed"),
            ("已取消", "cancelled"),
        ):
            self.task_filter_combo.addItem(label, userData=value)
        self.task_filter_combo.currentIndexChanged.connect(self._apply_task_list_controls)
        self.task_filter_combo.hide()
        self.task_filter_list.set_labels(
            "全部" if self.task_filter_combo.itemData(row) == "all" else self.task_filter_combo.itemText(row)
            for row in range(self.task_filter_combo.count())
        )
        self.task_filter_list.set_current_row(self.task_filter_combo.currentIndex())

        content, layout = self._transparent_region("onlineDownloadQueueCard")
        self.queue_header_title = QLabel("下载队列 · 0")
        self.queue_header_title.setContentsMargins(12, 10, 12, 0)
        self.queue_header_title.setProperty("sectionHeading", True)
        layout.addWidget(self.queue_header_title)
        management = QWidget()
        management_row = QHBoxLayout(management)
        management_row.setContentsMargins(12, 10, 12, 8)
        management_row.setSpacing(TOOLBAR_SPACING)
        # 窄窗口时左窗格收起，这个按钮打开状态筛选抽屉。
        self.btn_toggle_queue_pane = TransparentPushButton("全部（0）")
        self.btn_toggle_queue_pane.setObjectName("onlineQueuePaneToggle")
        self.btn_toggle_queue_pane.setToolTip("按下载状态筛选任务")
        self.btn_toggle_queue_pane.clicked.connect(lambda *_: self.toggle_queue_drawer())
        management_row.addWidget(self.btn_toggle_queue_pane)
        self.task_search_edit = LineEdit()
        self.task_search_edit.setPlaceholderText("搜索标题、文件名或来源 URL")
        self.task_search_edit.setClearButtonEnabled(True)
        self.task_search_edit.textChanged.connect(self._apply_task_list_controls)
        management_row.addWidget(self.task_search_edit, 1)
        self.task_sort_combo = ComboBox()
        self.task_sort_combo.addItem("添加顺序", userData="added")
        self.task_sort_combo.addItem("标题排序", userData="title")
        self.task_sort_combo.addItem("按状态排序", userData="state")
        self.task_sort_combo.currentIndexChanged.connect(self._apply_task_list_controls)
        management_row.addWidget(self.task_sort_combo)
        self.select_visible_tasks_button = PushButton("全选显示项")
        self.select_visible_tasks_button.clicked.connect(
            lambda: self._set_visible_task_selection(True)
        )
        management_row.addWidget(self.select_visible_tasks_button)
        layout.addWidget(management)

        self.batch_toolbar = QWidget(content)
        batch_row = QHBoxLayout(self.batch_toolbar)
        batch_row.setContentsMargins(12, 0, 12, 8)
        batch_row.setSpacing(TOOLBAR_SPACING)
        self.selection_summary_label = QLabel("已选择 0 项")
        self.selection_summary_label.setProperty("muted", True)
        batch_row.addWidget(self.selection_summary_label, 1)
        self.deselect_tasks_button = PushButton("取消选择")
        self.deselect_tasks_button.clicked.connect(
            lambda: self._set_visible_task_selection(False)
        )
        batch_row.addWidget(self.deselect_tasks_button)
        self.batch_start_button = PushButton("开始 / 继续所选")
        self.batch_start_button.clicked.connect(self._batch_start_selected)
        batch_row.addWidget(self.batch_start_button)
        self.batch_pause_button = PushButton("暂停所选")
        self.batch_pause_button.clicked.connect(self._batch_pause_selected)
        batch_row.addWidget(self.batch_pause_button)
        self.batch_remove_record_button = PushButton("仅移除记录")
        self.batch_remove_record_button.setToolTip("只移除所选任务记录，保留已下载的文件和未完成的断点缓存。")
        self.batch_remove_record_button.clicked.connect(
            lambda: self._batch_remove_selected(delete_cache=False)
        )
        self.selection_actions_button = PushButton("所选任务操作")
        selection_menu = QMenu(self.selection_actions_button)
        selection_menu.addAction("仅移除记录，保留文件与缓存", self.batch_remove_record_button.click)
        self.batch_remove_record_button.setParent(self.batch_toolbar)
        self.batch_remove_record_button.hide()
        self.batch_delete_cache_button = PushButton("删除缓存与记录")
        self.batch_delete_cache_button.clicked.connect(
            lambda: self._batch_remove_selected(delete_cache=True)
        )
        selection_menu.addSeparator()
        selection_menu.addAction("删除所选缓存与记录…", self.batch_delete_cache_button.click)
        self.batch_delete_cache_button.setParent(self.batch_toolbar)
        self.batch_delete_cache_button.hide()
        self.selection_actions_button.setMenu(selection_menu)
        batch_row.addWidget(self.selection_actions_button)
        self.batch_toolbar.hide()
        layout.addWidget(self.batch_toolbar)
        self.queue_notice_label = QLabel("")
        self.queue_notice_label.setWordWrap(True)
        self.queue_notice_label.setTextFormat(Qt.PlainText)
        self.queue_notice_label.setProperty("muted", True)
        self.queue_notice_label.setContentsMargins(12, 0, 12, 8)
        self.queue_notice_label.hide()
        layout.addWidget(self.queue_notice_label)
        layout.addWidget(Divider())
        # The queue's commands stay fixed while only its task rows scroll.
        self.queue_scroll = QScrollArea()
        self.queue_scroll.setWidgetResizable(True)
        self.queue_scroll.setFrameShape(QScrollArea.NoFrame)
        self.queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        task_content = QWidget()
        task_layout = QVBoxLayout(task_content)
        task_layout.setContentsMargins(12, 12, 12, 12)
        task_layout.setSpacing(8)
        self.task_container = QVBoxLayout()
        self.task_container.setSpacing(8)
        task_layout.addLayout(self.task_container)
        self.empty_tasks_label = QLabel("暂无下载任务")
        self.empty_tasks_label.setWordWrap(True)
        self.empty_tasks_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_tasks_label.setContentsMargins(0, 48, 0, 48)
        self.empty_tasks_label.setProperty("muted", True)
        task_layout.addWidget(self.empty_tasks_label)
        self.partial_entries_container = QVBoxLayout()
        self.partial_entries_container.setSpacing(6)
        task_layout.addLayout(self.partial_entries_container)
        # Preserved .part files are invisible by nature -- they live in a hidden
        # sandbox folder. Without this row a user who closes the app mid-download
        # has no way to learn the bytes are there, let alone reclaim them.
        residue_row = QHBoxLayout()
        self.partials_label = QLabel()
        self.partials_label.setProperty("muted", True)
        self.partials_label.setWordWrap(True)
        residue_row.addWidget(self.partials_label, 1)
        self.clear_partials_button = PushButton("清理未完成下载")
        self.clear_partials_button.clicked.connect(self.clear_partial_downloads)
        residue_row.addWidget(self.clear_partials_button)
        task_layout.addLayout(residue_row)
        task_layout.addStretch()
        self.queue_scroll.setWidget(task_content)
        layout.addWidget(self.queue_scroll, 1)

        status, status_layout = self._transparent_region("onlineQueueStatusBar")
        status_layout.addWidget(Divider())
        status_row = QHBoxLayout()
        status_row.setContentsMargins(12, 6, 12, 6)
        status_row.setSpacing(TOOLBAR_SPACING)
        self.queue_summary_label = _StatusLabel("暂无下载任务")
        self.queue_summary_label.setProperty("muted", True)
        status_row.addWidget(self.queue_summary_label, 1)
        self.queue_actions_button = PushButton("队列操作")
        self.queue_actions_menu = QMenu(self.queue_actions_button)
        self.pause_all_action = self.queue_actions_menu.addAction("暂停全部任务")
        self.pause_all_action.triggered.connect(lambda: self.queue.pause_all())
        self.resume_all_action = self.queue_actions_menu.addAction("继续全部可恢复任务")
        self.resume_all_action.triggered.connect(self._resume_all)
        self.clear_finished_action = QAction("清理已完成", self)
        self.clear_finished_action.triggered.connect(self._remove_finished)
        self.clear_finished_button = PushButton("清理已完成")
        self.clear_finished_button.setToolTip("清除已完成的下载记录，保留下载文件")
        self.clear_finished_button.clicked.connect(self.clear_finished_action.trigger)
        self.clear_finished_action.changed.connect(
            lambda: self.clear_finished_button.setEnabled(self.clear_finished_action.isEnabled())
        )
        status_row.addWidget(self.clear_finished_button)
        self.queue_actions_button.setMenu(self.queue_actions_menu)
        status_row.addWidget(self.queue_actions_button)
        status_layout.addLayout(status_row)
        self.queue_status_bar = status

        surface = self._build_workspace(
            "queue", pane, content, status, self.btn_toggle_queue_pane,
            pane_width=PANE_MIN_WIDTH, pane_max_width=PANE_DEFAULT_WIDTH,
            drawer_name="下载状态筛选", focus_target=self.task_filter_list.list_widget,
            drawer_only=True,
        )
        self.queue_card = surface
        self.queue_workspace_surface = surface
        self.queue_pane_splitter = self._pane_states["queue"]["body"]
        self.queue_drawer = self._pane_states["queue"]["drawer"]
        self._refresh_partials_summary()
        return surface

    def _on_task_filter_row(self, row: int) -> None:
        if row != self.task_filter_combo.currentIndex():
            self.task_filter_combo.setCurrentIndex(row)
        self._close_pane_drawer_after_selection("queue")

    def _refresh_task_filter_counts(self) -> None:
        if not hasattr(self, "task_filter_list"):
            return
        combo = self.task_filter_combo
        states = [task.effective_state for task in self.queue.tasks()]
        counts = [
            sum(_matches_state_filter(state, combo.itemData(row) or "all") for state in states)
            for row in range(combo.count())
        ]
        self.task_filter_list.set_counts(counts)
        current = combo.currentIndex()
        self.task_filter_list.set_current_row(current)
        label = "全部" if combo.currentData() in (None, "all") else combo.currentText()
        self.btn_toggle_queue_pane.setText(f"{label}（{counts[current] if current >= 0 else 0}）")

    def _build_auth_card(self) -> QWidget:
        card, layout = self._card("访问与下载设置")
        form = QFormLayout()
        self.cookie_status_label = QLabel("-")
        self.pot_status_label = QLabel("-")
        form.addRow("Cookie:", self.cookie_status_label)
        form.addRow("POT Provider:", self.pot_status_label)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.refresh_cookie_action = PushButton("刷新 Cookie")
        self.refresh_cookie_action.clicked.connect(self.refresh_cookies)
        self.settings_button = PushButton("在线视频设置...")
        self.settings_button.clicked.connect(self.open_settings)
        row.addWidget(self.refresh_cookie_action)
        row.addWidget(self.settings_button)
        row.addStretch()
        layout.addLayout(row)
        return card

    def take_auth_card(self) -> QWidget:
        """交出访问与下载设置卡，供设置页挂进自己的分栏。"""
        card = self.auth_card
        card.setParent(None)
        return card

    # ------------------------------------------------------------- services

    def _rebuild_services(self, settings) -> None:
        """Apply settings after active downloads, parses, and cookie reads finish."""
        self.queue.set_max_concurrent(settings.max_concurrent_downloads)
        if (
            self.queue.has_active()
            or self._batch_active
            or self._parse_worker is not None
            or self._cookie_refresh_worker is not None
        ):
            self._pending_settings = settings
            self._set_status("设置已保存，当前任务收尾后自动生效。")
            return
        self._pending_settings = None
        self._apply_services(settings)

    def _apply_pending_settings_when_idle(self) -> None:
        if (
            self._shutting_down
            or self._shutdown_complete
            or self._pending_settings is None
            or self.queue.has_active()
            or self._batch_active
            or self._parse_worker is not None
            or self._cookie_refresh_worker is not None
        ):
            return
        settings = self._pending_settings
        self._pending_settings = None
        self._apply_services(settings)
        self._set_status("当前任务已结束，新的在线视频设置已生效。")

    def _restore_saved_tasks(self) -> None:
        records = self._task_store.load()
        self._loading_tasks = True
        try:
            restored = self.queue.restore_tasks(self.download_service, records)
        finally:
            self._loading_tasks = False
        if self._task_store.notice:
            self._set_status(self._task_store.notice)
        elif restored:
            self._set_status(
                f"已恢复 {len(restored)} 项下载任务；未完成任务均已暂停，点击“开始 / 继续所选”后才会下载。"
            )
        if records:
            self._persist_tasks()
        self._apply_task_list_controls()

    @traced("online_video.persist_tasks")
    def _persist_tasks(self) -> None:
        if self._loading_tasks:
            return
        try:
            self._task_store.save(
                [serialize_download_task(task) for task in self.queue.tasks()]
            )
            self._persistence_error_reported = False
        except OSError as error:
            if not self._persistence_error_reported:
                self._persistence_error_reported = True
                self._set_status(f"下载任务记录未能保存：{redact_text(str(error))}")

    def _schedule_task_persist(self) -> None:
        if not self._loading_tasks and not self._task_persist_timer.isActive():
            self._task_persist_timer.start()

    def _apply_services(self, settings) -> None:
        if hasattr(self, "pot_manager"):
            # Each manager registers its own atexit hook; without this the dead
            # ones accumulate for the life of the process.
            atexit.unregister(self.pot_manager.stop)
        if hasattr(self, "download_service"):
            self.download_service.close()
        self.settings = settings
        self.sentinel = CookieSentinel(self._app_root)
        self.auth_service = AuthService(settings, self.sentinel)
        self.runner = YtDlpRunner(settings, self._app_root)
        self.pot_manager = PotProviderManager(settings, self._app_root)
        self.parser = YtDlpParser(self.runner, auth_service=self.auth_service, pot_manager=self.pot_manager)
        self.download_service = DownloadService(
            self.runner,
            self.auth_service,
            MediaValidator(self.runner),
            self.pot_manager,
        )
        self._refresh_auth_status()

    def _clipboard_url_text(self) -> str:
        clipboard = QApplication.clipboard()
        return clipboard.text().strip() if clipboard else ""

    def _add_urls_from_clipboard(self) -> None:
        text = self._clipboard_url_text()
        if not text:
            return
        existing = self.url_edit.toPlainText()
        separator = "\n" if existing and not existing.endswith("\n") else ""
        cursor = self.url_edit.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(separator + text)
        self.url_edit.setTextCursor(cursor)

    def _replace_urls_from_clipboard(self) -> None:
        text = self._clipboard_url_text()
        if not text:
            return
        self.url_edit.setPlainText(text)

    # ---------------------------------------------------------------- parsing

    def start_parse(self, *, use_cookies: bool = True) -> None:
        # Parsing stays serial while independent downloads continue in the queue.
        if self._parse_worker or self._pending_parse is not None or self._batch_active:
            self._set_status("请等待当前解析完成。")
            return
        urls = list(dict.fromkeys(
            line.strip() for line in self.url_edit.text().splitlines() if line.strip()
        ))
        if not urls:
            self._set_status("请粘贴一个或多个视频 URL，每行一个。")
            return

        self.show_view("parse")
        self._start_parse_batch(urls, use_cookies=use_cookies)

    def _start_parse_batch(
        self, urls: list[str], *, use_cookies: bool, select_first: bool = True
    ) -> None:
        if self._shutting_down or self._shutdown_complete:
            return
        self._batch_active = True
        self._batch_cancel_requested = False
        self._batch_use_cookies = use_cookies
        self._batch_refresh_considered = False
        self._batch_result_ids = []
        self._parse_queue = []
        self._batch_total = len(urls)
        self._batch_completed = 0

        for url in urls:
            result = self._new_parse_result(url)
            self._batch_result_ids.append(result.result_id)
            try:
                parsed = urlparse(url)
                is_valid_url = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
            except ValueError:
                is_valid_url = False
            if not is_valid_url:
                result.state = "error"
                result.error_message = self._safe_parse_message(
                    "请输入有效的 HTTP(S) 视频 URL。", url
                )
                self._batch_completed += 1
            else:
                self._parse_queue.append(result.result_id)

        if select_first and self._batch_result_ids:
            self._selected_result_id = self._batch_result_ids[0]
        self._refresh_parse_results_combo()
        self._render_selected_result()
        self._set_parse_busy(True)
        self._update_batch_progress()

        if self._parse_queue:
            self._start_next_batch_item()
        else:
            self._finish_parse_batch()

    def _new_parse_result(self, url: str) -> ParseResult:
        self._next_parse_result_number += 1
        result_id = f"parse-{self._next_parse_result_number}"
        result = ParseResult(result_id=result_id, url=url)
        self._parse_results[result_id] = result
        self._parse_result_order.append(result_id)
        return result

    def _start_next_batch_item(self) -> None:
        if self._shutting_down or self._shutdown_complete or not self._batch_active or self._parse_worker is not None:
            return
        if self._batch_cancel_requested:
            self._finish_parse_batch()
            return
        if not self._parse_queue:
            self._finish_parse_batch()
            return

        result_id = self._parse_queue.pop(0)
        result = self._parse_results.get(result_id)
        if result is None:
            QTimer.singleShot(0, self._start_next_batch_item)
            return
        self._active_result_id = result_id
        result.state = "parsing"
        if not self._batch_refresh_considered:
            self._batch_refresh_considered = True
            if self._defer_parse_for_cookie_refresh(result.url, self._batch_use_cookies):
                self._refresh_parse_results_combo()
                self._render_selected_result()
                self._update_batch_progress()
                return
        self._begin_parse(result.url, use_cookies=self._batch_use_cookies)
        self._refresh_parse_results_combo()
        self._render_selected_result()
        self._update_batch_progress()

    def _finish_parse_batch(self) -> None:
        if not self._batch_active:
            return
        self._batch_active = False
        self._active_result_id = None
        self._parse_queue.clear()
        self._reparse_then_retry_task = None
        for result_id in self._batch_result_ids:
            result = self._parse_results.get(result_id)
            if result is not None and result.state == "cancelled":
                result.error_message = self._safe_parse_message("已取消解析。", result.url)
        successes = sum(
            self._parse_results[key].state == "success"
            for key in self._batch_result_ids
            if key in self._parse_results
        )
        failures = sum(
            self._parse_results[key].state == "error"
            for key in self._batch_result_ids
            if key in self._parse_results
        )
        cancelled = sum(
            self._parse_results[key].state == "cancelled"
            for key in self._batch_result_ids
            if key in self._parse_results
        )
        if cancelled:
            message = (
                f"解析批次已停止：成功 {successes}，失败 {failures}，"
                f"已取消 {cancelled}。"
            )
        elif self._batch_total == 1:
            message = f"解析完成：成功 {successes}，失败 {failures}。"
        else:
            message = f"批量解析完成：成功 {successes}，失败 {failures}。可在解析结果列表中逐项查看。"
        self._set_parse_progress(message)
        self._set_parse_busy(False)
        self._refresh_parse_results_combo()
        self._render_selected_result()
        self._apply_pending_settings_when_idle()
        # Task-level reparses resume only after the URL batch has become idle.
        QTimer.singleShot(0, self._start_next_task_reparse)

    def _update_batch_progress(self) -> None:
        if not self._batch_active:
            return
        current = self._parse_results.get(self._active_result_id or "")
        successes = sum(
            self._parse_results[key].state == "success"
            for key in self._batch_result_ids
            if key in self._parse_results
        )
        failures = sum(
            self._parse_results[key].state == "error"
            for key in self._batch_result_ids
            if key in self._parse_results
        )
        completed = self._batch_completed
        active_current = current is not None and current.state == "parsing"
        next_result = current if active_current else None
        if next_result is None and self._parse_queue:
            next_result = self._parse_results.get(self._parse_queue[0])
        if next_result is not None:
            try:
                position = self._batch_result_ids.index(next_result.result_id) + 1
            except ValueError:
                position = min(completed + 1, self._batch_total)
            prefix = f"正在解析 {position}/{self._batch_total}：{self._safe_display_url(next_result.url)}"
        else:
            prefix = f"已处理 {completed}/{self._batch_total}"
        self._set_parse_progress(
            f"{prefix} · 成功 {successes} · 失败 {failures} · 已完成 {completed}/{self._batch_total}"
        )

    def _set_parse_progress(self, message: str) -> None:
        safe = self._redact_message(message)
        self.parse_progress_label.setText(safe[:500])
        self.parse_progress_label.setVisible(bool(safe))

    def _redact_message(self, message: str) -> str:
        return redact_text(
            message,
            extra_secrets=(
                self.settings.auth_file_path,
                self.settings.proxy,
                self.settings.po_token,
                self.settings.cookies_path,
            ),
        )

    def _safe_display_url(self, url: str) -> str:
        return self._redact_message(url)[:180]

    def _safe_parse_message(self, message: str, url: str = "") -> str:
        detail = f"\n链接：{self._safe_display_url(url)}" if url else ""
        return self._redact_message(f"{message}{detail}")[:2500]

    def _format_parse_error(self, error: object, url: str) -> str:
        if isinstance(error, ExecutableNotFoundError):
            message = "未找到 yt-dlp。请前往“设置 -> 工具与组件”安装或配置 yt-dlp。"
        else:
            message = str(error) if isinstance(error, Exception) else "视频解析失败。"
        detail = getattr(error, "detail", "")
        if detail and detail not in message:
            message += f"\n详情：{detail}"
        return self._safe_parse_message(message, url)

    def _defer_parse_for_cookie_refresh(self, url: str, use_cookies: bool) -> bool:
        """按设置在解析前先刷一次 Cookie；返回 True 表示解析已推迟到刷新之后。

        用的就是当前保存的那套配置（Cookie 来源和 Cookie 文件），与「刷新 Cookie」
        按钮走同一条路径。这和 ``auth_auto_refresh`` 不重复：那一条只在托管 Cookie
        已经判定失效后补救，而站点往往在过期之前就开始要人机校验。

        刷新失败不阻断解析——旧 Cookie 仍可能有效，站点的回答比本地判断准。
        「无 Cookie 重试」自然不刷新：它的用意就是绕开 Cookie。
        """
        if not use_cookies or not self.settings.auth_refresh_before_parse:
            return False
        if self.settings.auth_source == AuthSource.NONE.value:
            return False
        self._pending_parse = (url, use_cookies)
        self._set_parse_busy(True)
        self._set_status("正在刷新 Cookie，随后开始解析...")
        # 已有刷新在跑时不再叠一次，等它的结果即可。
        self._start_cookie_refresh()
        return True

    def _resume_pending_parse(self) -> None:
        pending = self._pending_parse
        self._pending_parse = None
        if pending is None or self._shutting_down or self._shutdown_complete:
            return
        url, use_cookies = pending
        self._begin_parse(url, use_cookies=use_cookies)

    def _begin_parse(self, url: str, *, use_cookies: bool) -> None:
        self._parse_generation += 1
        generation = self._parse_generation
        if self._active_result_id is None:
            # Backward-compatible path for direct single-link callers.
            result = self._new_parse_result(url)
            self._active_result_id = result.result_id
            result.state = "parsing"
            self._selected_result_id = result.result_id
            self._refresh_parse_results_combo()
        self._render_selected_result()
        worker = _ParseWorker(self.parser, url, use_cookies=use_cookies, parent=self)
        self._parse_worker = worker
        self._set_parse_busy(True)
        worker.completed.connect(
            lambda media, request_generation=generation: self._on_parse_completed(
                media, request_generation
            )
        )
        worker.failed.connect(
            lambda error, request_generation=generation: self._on_parse_failed(
                error, request_generation
            )
        )
        worker.finished.connect(partial(self._clear_parse_worker, worker))
        worker.start()

    def cancel_parse(self) -> None:
        if self._pending_parse is not None:
            # 刷新本身继续跑完——它只更新托管 Cookie，中断它没有好处；
            # 取消掉的是排在它后面的那次解析。
            self._pending_parse = None
            self._reparse_then_retry_task = None
            self._pending_task_reparse_ids.clear()
            self._cancel_queued_results()
            if self._active_result_id:
                active = self._parse_results.get(self._active_result_id)
                if active is not None and active.state == "parsing":
                    self._mark_result_complete(active, "cancelled", error_message="已取消解析。")
            if self._batch_active:
                self._set_parse_progress("已取消解析，Cookie 刷新仍在后台完成。")
                self._finish_parse_batch()
                self._batch_cancel_requested = False
            else:
                self._set_parse_busy(False)
                self._batch_cancel_requested = False
                self._set_status("已取消解析，Cookie 刷新仍在后台完成。")
            return
        if self._parse_worker:
            self._batch_cancel_requested = True
            self._cancel_queued_results()
            self._reparse_then_retry_task = None
            self._pending_task_reparse_ids.clear()
            active = self._parse_results.get(self._active_result_id or "")
            if active is not None and active.state == "parsing":
                self._mark_result_complete(
                    active,
                    "cancelled",
                    error_message=self._safe_parse_message("正在取消解析。", active.url),
                )
            self._parse_generation += 1
            self._parse_worker.cancel()
            self._set_parse_progress("正在取消当前解析，并停止本批次剩余链接...")
            self._refresh_parse_results_combo()
            return
        if self._batch_active:
            self._batch_cancel_requested = True
            self._cancel_queued_results()
            active = self._parse_results.get(self._active_result_id or "")
            if active is not None and active.state == "parsing":
                self._mark_result_complete(
                    active, "cancelled", error_message=self._safe_parse_message("已取消解析。", active.url)
                )
            self._reparse_then_retry_task = None
            self._pending_task_reparse_ids.clear()
            self._finish_parse_batch()
            self._batch_cancel_requested = False

    def _cancel_queued_results(self) -> None:
        for result_id in self._parse_queue:
            result = self._parse_results.get(result_id)
            if result is not None and result.state == "waiting":
                self._mark_result_complete(result, "cancelled", error_message="已取消解析。")
        self._parse_queue.clear()

    def _mark_result_complete(
        self,
        result: ParseResult,
        state: str,
        *,
        media: MediaInfo | None = None,
        error_message: str = "",
        recovery_actions: tuple[RecoveryAction, ...] = (),
    ) -> None:
        was_pending = result.state in {"waiting", "parsing"}
        result.state = state
        result.media = media
        result.error_message = error_message
        result.recovery_actions = recovery_actions
        if was_pending and self._batch_active:
            self._batch_completed += 1
        self._refresh_parse_results_combo()
        if result.result_id == self._selected_result_id:
            self._render_selected_result()
        self._update_batch_progress()

    def _clear_parse_worker(self, worker: _ParseWorker) -> None:
        if self._parse_worker is worker:
            self._parse_worker = None
            if self._shutting_down or self._shutdown_complete:
                pass
            elif self._batch_active:
                if self._batch_cancel_requested:
                    self._finish_parse_batch()
                else:
                    self._start_next_batch_item()
            else:
                self._set_parse_busy(False)
                self._batch_cancel_requested = False
                self._apply_pending_settings_when_idle()
                QTimer.singleShot(0, self._start_next_task_reparse)
        worker.deleteLater()

    def _on_parse_completed(
        self, media: MediaInfo, request_generation: int | None = None
    ) -> None:
        if request_generation is not None and request_generation != self._parse_generation:
            return
        result = self._active_parse_result(media.source_url)
        was_batch = self._batch_active
        if self._batch_cancel_requested:
            self._mark_result_complete(
                result, "cancelled", error_message="已取消解析。"
            )
        else:
            self._mark_result_complete(result, "success", media=media)
        self._refresh_auth_status()
        profile = media.execution_profile
        if profile is not None and profile.degradation_reason:
            message = f"解析完成，但鉴权已降级：{profile.degradation_reason}"
        else:
            message = "解析完成，请选择下载参数。"
        if not was_batch:
            self._set_status(message)
        if result.state == "success":
            self.metadata_discovered.emit(from_media_info(media))
        task_id = self._reparse_then_retry_task
        self._reparse_then_retry_task = None
        if task_id is not None and result.state == "success":
            self._retry_with_reparsed_media(task_id, media)

    def _active_parse_result(self, url: str) -> ParseResult:
        result = self._parse_results.get(self._active_result_id or "")
        if result is None:
            result = self._new_parse_result(url)
            result.state = "parsing"
            self._selected_result_id = result.result_id
            if self._batch_active:
                self._batch_result_ids.append(result.result_id)
                self._batch_total += 1
            self._refresh_parse_results_combo()
        return result

    def _default_size_text(self, media: MediaInfo) -> str:
        """Download size of the streams the parameter dialog will preselect.

        There is no single "size of this video": every quality weighs something
        different, so the number is only meaningful next to the quality it
        belongs to -- the same default the dialog opens on.
        """
        try:
            selection = FormatSelector().select(
                media.formats, self.settings.preferred_audio_languages
            )
        except NoFormatsError:
            return "-"
        size, is_estimate = estimate_selection_size(media, selection)
        return f"{format_size_estimate(size, is_estimate)}（默认 {selection_badge(media, selection)}）"

    def _retry_with_reparsed_media(self, task_id: str, media: MediaInfo) -> None:
        """Re-queue a format-failed task against the freshly parsed stream list.

        Format IDs are not stable across parses, so the old ``DownloadSelection``
        is re-resolved by the quality attributes the user actually chose. When
        that quality is gone the task stays failed and the user picks again --
        re-submitting a dead ID would only fail local validation instantly.
        """
        task = self.queue.task(task_id)
        if task is None:
            return
        old_sandbox = task.sandbox
        rematched = FormatSelector.rematch_selection(task.media.formats, media.formats, task.selection)
        if rematched is None:
            self._set_status(
                "重新解析完成，但原先选择的清晰度/音轨已不可用。"
                "请在“添加到下载队列”中重新选择下载参数。"
            )
            return
        self.queue.update_media(task_id, media, selection=rematched)
        if task.sandbox != old_sandbox:
            # New format IDs have a new sandbox key. The old partial cannot be
            # continued with this selection, while the new path must be recorded
            # before its first byte so a second interruption remains recoverable.
            # Keep the old registration and files: they are evidence from the
            # failed run and may still be useful for a later explicit cleanup.
            self._refresh_partials_summary()
        if self._retry_task(task_id):
            self._set_status("已用新的解析结果重新入队。")

    def _on_parse_failed(
        self, error: object, request_generation: int | None = None
    ) -> None:
        if request_generation is not None and request_generation != self._parse_generation:
            return
        result = self._active_parse_result("")
        was_batch = self._batch_active
        self._reparse_then_retry_task = None
        if self._batch_cancel_requested or isinstance(error, CancelledError):
            state = "cancelled"
            message = self._format_parse_error(error, result.url)
            if isinstance(error, CancelledError):
                message = self._safe_parse_message("已取消解析。", result.url)
        else:
            state = "error"
            message = self._format_parse_error(error, result.url)
        actions = error.recovery_actions if isinstance(error, MediaSourceError) else ()
        self._mark_result_complete(
            result,
            state,
            error_message=message,
            recovery_actions=actions if state == "error" else (),
        )
        if not was_batch:
            self._set_status(message)

    def _refresh_parse_results_combo(self) -> None:
        combo = getattr(self, "parse_results_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        for result_id in self._parse_result_order:
            result = self._parse_results.get(result_id)
            if result is None:
                continue
            display = f"{self._result_title(result)} · {self._result_state_label(result)}"
            if result.download_state == "queued":
                display += " · 已加入下载队列"
            combo.addItem(display, userData=result_id)
        if self._selected_result_id is not None:
            index = combo.findData(self._selected_result_id)
            if index >= 0:
                combo.setCurrentIndex(index)
                result = self._parse_results.get(self._selected_result_id)
                if result is not None:
                    tooltip = self._redact_message(
                        f"{result.media.title if result.media else result.url}\n{result.url}"
                    )
                    combo.setToolTip(tooltip[:1000])
        combo.blockSignals(False)
        self._sync_parse_result_list()

    def _result_title(self, result: ParseResult) -> str:
        title = result.media.title if result.media is not None else self._safe_display_url(result.url)
        title = " ".join(title.split()) or self._safe_display_url(result.url)
        if len(title) > 64:
            title = title[:61] + "…"
        return title

    @staticmethod
    def _result_state_label(result: ParseResult) -> str:
        return {
            "waiting": "等待解析",
            "parsing": "解析中",
            "success": "已解析",
            "error": "解析失败",
            "cancelled": "已取消",
        }.get(result.state, result.state)

    def _sync_parse_result_list(self) -> None:
        """按隐藏下拉框的同一数据重建左侧解析结果列表，并回显当前结果。"""
        result_list = getattr(self, "parse_result_list", None)
        if result_list is None:
            return
        entries = []
        for result_id in self._parse_result_order:
            result = self._parse_results.get(result_id)
            if result is None:
                continue
            meta = self._result_state_label(result)
            if result.download_state == "queued":
                meta += " · 已加入下载队列"
            entries.append((result_id, self._result_title(result), meta))
        result_list.set_entries(entries)
        result_list.set_current(self._selected_result_id)
        self.btn_toggle_parse_pane.setText(f"链接与结果（{len(entries)}）")

    def _on_parse_result_activated(self, result_id: str) -> None:
        """左侧列表的选择转给隐藏下拉框，走原来的 `_on_parse_result_selected`。"""
        if result_id not in self._parse_results:
            return
        if not self._pane_states["parse"]["opening"]:
            self.show_view("parse")
        if result_id != self._selected_result_id:
            combo = self.parse_results_combo
            index = combo.findData(result_id)
            if index >= 0 and index == combo.currentIndex():
                self._on_parse_result_selected(index)
            elif index >= 0:
                combo.setCurrentIndex(index)
        self._close_pane_drawer_after_selection("parse")

    def _on_parse_result_selected(self, index: int) -> None:
        if index < 0:
            return
        result_id = self.parse_results_combo.itemData(index)
        if not result_id:
            return
        self._selected_result_id = str(result_id)
        self.parse_result_list.set_current(self._selected_result_id)
        self._render_selected_result()

    def _render_selected_result(self) -> None:
        result = self._parse_results.get(self._selected_result_id or "")
        self._hide_recovery_actions()
        if result is None:
            self._set_media_details(None)
            if hasattr(self, "selected_result_message"):
                self.selected_result_message.setText("解析后在这里确认视频信息")
            self._scroll_area.updateGeometry()
            return

        if result.state == "success" and result.media is not None:
            self._set_media_details(result.media)
            message = f"解析成功，可添加到下载队列。\n链接：{self._safe_display_url(result.url)}"
            profile = result.media.execution_profile
            if profile is not None and profile.degradation_reason:
                message += f"\n鉴权已降级：{profile.degradation_reason}"
            if result.download_state == "queued":
                message += "\n该视频已加入总下载任务队列。"
            self.selected_result_message.setText(self._redact_message(message)[:2500])
            self._show_recovery_actions(())
            self._scroll_area.updateGeometry()
            return

        self._set_media_details(None)
        if result.state == "waiting":
            message = f"等待解析：{self._safe_display_url(result.url)}"
        elif result.state == "parsing":
            message = f"正在解析：{self._safe_display_url(result.url)}"
        elif result.state == "cancelled":
            message = result.error_message or self._safe_parse_message("已取消解析。", result.url)
        else:
            message = result.error_message or self._safe_parse_message("视频解析失败。", result.url)
        self.selected_result_message.setText(self._redact_message(message)[:2500])
        if result.state == "error":
            actions = result.recovery_actions
            if RecoveryAction.REPARSE_MEDIA not in actions:
                actions += (RecoveryAction.REPARSE_MEDIA,)
            self._show_recovery_actions(actions)
        elif result.state == "cancelled":
            self._show_recovery_actions((RecoveryAction.REPARSE_MEDIA,))
        self._scroll_area.updateGeometry()

    def _set_media_details(self, media: MediaInfo | None) -> None:
        self._media = media
        if media is None:
            for label in (
                self.title_label,
                self.author_label,
                self.duration_label,
                self.streams_label,
                self.size_label,
                self.subtitles_label,
            ):
                label.setText("-")
            self._invalidate_thumbnail()
            self._displayed_thumbnail_url = None
            self.thumbnail_label.setPixmap(QPixmap())
            self.thumbnail_label.setText("暂无封面")
            self.parameters_button.setEnabled(False)
            self._scroll_area.updateGeometry()
            self._refresh_media_header()
            return

        self.title_label.setText(media.title or "-")
        self.author_label.setText(media.uploader or "-")
        self.duration_label.setText(format_duration(media.duration_seconds))
        audio_count = sum(item.is_audio_only for item in media.formats)
        video_count = sum(item.has_video for item in media.formats)
        languages = ", ".join(
            sorted({item.language for item in media.formats if item.is_audio_only and item.language})
        ) or "默认"
        self.streams_label.setText(f"{video_count} 视频流 / {audio_count} 音频流 / {languages}")
        self.size_label.setText(self._default_size_text(media))
        self.subtitles_label.setText(f"{len(media.subtitles)} 条")
        self.parameters_button.setEnabled(True)
        self._scroll_area.updateGeometry()
        self._refresh_media_header()
        thumbnail_url = media.thumbnail_url or ""
        if thumbnail_url != self._displayed_thumbnail_url:
            self._invalidate_thumbnail()
            self._displayed_thumbnail_url = thumbnail_url
            self.thumbnail_label.setPixmap(QPixmap())
            self.thumbnail_label.setText("暂无封面")
            if thumbnail_url:
                self._load_thumbnail(thumbnail_url)

    def _refresh_media_header(self) -> None:
        """右侧内容头：有视频时写标题与「作者 · 时长」，否则写所选结果的链接与状态。"""
        if not hasattr(self, "media_header_title"):
            return
        media = self._media
        self._media_details_panel.setVisible(media is not None)
        self._refresh_media_header_text(media)
        self.media_header_meta.setVisible(bool(self.media_header_meta.text()))

    def _refresh_media_header_text(self, media: MediaInfo | None) -> None:
        if media is not None:
            self.media_header_title.setText(" ".join((media.title or "").split()) or "-")
            self.media_header_meta.setText(" · ".join(
                text for text in (self.author_label.text(), self.duration_label.text())
                if text and text != "-"
            ))
            return
        result = self._parse_results.get(self._selected_result_id or "")
        if result is None:
            self.media_header_title.setText("未选择解析结果")
            self.media_header_meta.setText("")
            return
        self.media_header_title.setText(self._result_title(result))
        self.media_header_meta.setText(self._result_state_label(result))

    def _invalidate_thumbnail(self) -> None:
        worker = self._thumbnail_worker
        self._thumbnail_worker = None
        if worker is not None:
            worker.cancel()

    def _load_thumbnail(self, url: str) -> None:
        if self._thumbnail_worker:
            self._thumbnail_worker.cancel()
        worker = _ThumbnailWorker(url, self)
        self._thumbnail_worker = worker
        self._thumbnail_workers.add(worker)
        worker.completed.connect(partial(self._set_thumbnail, worker))
        worker.finished.connect(partial(self._clear_thumbnail_worker, worker))
        worker.start()

    def _clear_thumbnail_worker(self, worker: _ThumbnailWorker) -> None:
        self._thumbnail_workers.discard(worker)
        if self._thumbnail_worker is worker:
            self._thumbnail_worker = None
        worker.deleteLater()

    def _set_thumbnail(self, worker: _ThumbnailWorker, data: bytes) -> None:
        if worker is not self._thumbnail_worker:
            return
        pixmap = QPixmap()
        if pixmap.loadFromData(data):
            self.thumbnail_label.setPixmap(
                pixmap.scaled(
                    self.thumbnail_label.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

    # -------------------------------------------------------------- queueing

    def open_parameters(self) -> None:
        media = self._media
        if media is None:
            return
        dialog = OnlineVideoParameterDialog(
            media,
            output_dir=self._default_output_dir(),
            preferred_audio_languages=self.settings.preferred_audio_languages,
            download_thumbnail=self.settings.download_thumbnail,
            parent=self,
        )
        result_id = self._selected_result_id
        dialog.download_requested.connect(
            partial(self._enqueue_download, media=media, result_id=result_id)
        )
        exec_modal(dialog, "OnlineVideoParameterDialog", self)

    def _enqueue_download(
        self,
        selection: DownloadSelection,
        output_dir: str,
        filename: str,
        action: str,
        download_thumbnail: bool,
        *,
        use_cookies: bool = True,
        media: MediaInfo | None = None,
        result_id: str | None = None,
    ) -> None:
        selected_media = media or self._media
        if selected_media is None:
            return
        self._hide_recovery_actions()
        task_id = self.queue.submit(
            self.download_service,
            selected_media,
            selection,
            output_dir,
            filename,
            action,
            download_thumbnail=download_thumbnail,
            use_cookies=use_cookies,
        )
        if task_id is None:
            self._set_status("该任务已在队列中。")
            return
        result = self._parse_results.get(result_id or self._selected_result_id or "")
        if result is not None and result.media is selected_media:
            result.download_state = "queued"
            self._refresh_parse_results_combo()
            self._render_selected_result()
        task = self.queue.task(task_id)
        if task is not None and task.resumable_bytes > 0:
            self._set_status(
                f"已加入下载队列。检测到未完成的下载（已有 {format_bytes(task.resumable_bytes)}），将继续下载。"
            )
        else:
            self._set_status("已加入下载队列。")
        self.show_view("queue")

    # ------------------------------------------------------------- task rows

    @traced("online_video.apply_task_list_controls")
    def _apply_task_list_controls(self, *_args) -> None:
        if not hasattr(self, "task_filter_combo"):
            return
        query = self.task_search_edit.text().strip().casefold()
        state_filter = self.task_filter_combo.currentData() or "all"
        sort_mode = self.task_sort_combo.currentData() or "added"
        tasks = list(self.queue.tasks())

        def matches(task) -> bool:
            if not _matches_state_filter(task.effective_state, state_filter):
                return False
            searchable = " ".join(
                (task.media.title, task.filename, task.media.source_url)
            ).casefold()
            return not query or query in searchable

        visible = [task for task in tasks if matches(task)]
        if sort_mode == "title":
            visible.sort(key=lambda task: (task.media.title or task.filename).casefold())
        elif sort_mode == "state":
            visible.sort(key=lambda task: (task.effective_state.value, task.media.title.casefold()))
        visible_ids = {task.task_id for task in visible}
        for task_id, row in self._task_rows.items():
            row.setVisible(task_id in visible_ids)
        for index, task in enumerate(visible):
            row = self._task_rows.get(task.task_id)
            if row is not None:
                self.task_container.insertWidget(index, row)
        if hasattr(self, "empty_tasks_label"):
            self.empty_tasks_label.setText(
                "暂无下载任务" if not tasks else "没有匹配的下载任务。"
            )
            self.empty_tasks_label.setVisible(not visible)
        self._update_selection_toolbar()
        self._refresh_task_filter_counts()

    def _on_task_selected(self, task_id: str, selected: bool) -> None:
        if selected:
            self._selected_task_ids.add(task_id)
        else:
            self._selected_task_ids.discard(task_id)
        self._update_selection_toolbar()

    def _set_visible_task_selection(self, selected: bool) -> None:
        for task_id, row in self._task_rows.items():
            if row.isHidden():
                continue
            row.selection_checkbox.blockSignals(True)
            row.selection_checkbox.setChecked(selected)
            row.selection_checkbox.blockSignals(False)
            self._on_task_selected(task_id, selected)

    def _update_selection_toolbar(self) -> None:
        if not hasattr(self, "batch_toolbar"):
            return
        self._selected_task_ids.intersection_update(self._task_rows)
        count = len(self._selected_task_ids)
        self.selection_summary_label.setText(f"已选择 {count} 项")
        self.batch_toolbar.setVisible(count > 0)
        if hasattr(self, "select_visible_tasks_button"):
            self.select_visible_tasks_button.setVisible(count == 0)
        if hasattr(self, "deselect_tasks_button"):
            self.deselect_tasks_button.setVisible(count > 0)

    def _batch_start_selected(self) -> None:
        reparse_ids: list[str] = []
        for task in self.queue.tasks():
            task_id = task.task_id
            if task_id not in self._selected_task_ids:
                continue
            state = task.effective_state
            if state is DownloadTaskState.PAUSED:
                self.queue.resume(task_id)
            elif state in {
                DownloadTaskState.SUSPENDED,
                DownloadTaskState.FAILED,
                DownloadTaskState.CANCELLED,
            }:
                if task.needs_reparse:
                    reparse_ids.append(task_id)
                else:
                    self._retry_task(task_id)
        if reparse_ids:
            self._pending_task_reparse_ids.extend(
                task_id
                for task_id in reparse_ids
                if task_id != self._reparse_then_retry_task
                and task_id not in self._pending_task_reparse_ids
            )
            self._start_next_task_reparse()

    def _batch_pause_selected(self) -> None:
        for task in self.queue.tasks():
            if (
                task.task_id in self._selected_task_ids
                and not task.is_terminal
                and task.effective_state is not DownloadTaskState.PAUSED
            ):
                self.queue.pause(task.task_id)

    def _batch_remove_selected(self, *, delete_cache: bool) -> None:
        removed = 0
        skipped = 0
        for task_id in tuple(self._selected_task_ids):
            task = self.queue.task(task_id)
            if task is None:
                continue
            if not task.is_terminal:
                skipped += 1
                continue
            if delete_cache and not self._delete_task_cache(task):
                skipped += 1
                continue
            if self.queue.remove(task_id):
                removed += 1
                if not Path(task.sandbox).exists():
                    self._partials.forget(task.sandbox)
                self._selected_task_ids.discard(task_id)
        self._refresh_partials_summary()
        self._set_status(
            f"已移除 {removed} 项任务记录。"
            + (f"另有 {skipped} 项仍在运行或缓存被占用，未处理。" if skipped else "")
        )

    def _delete_task_cache(self, task) -> bool:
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
        self._resync_suspended_rows()
        self._refresh_partials_summary()
        return True

    def _start_next_task_reparse(self) -> None:
        if (
            self._parse_worker is not None
            or self._pending_parse is not None
            or self._batch_active
            or self._shutting_down
            or not self._pending_task_reparse_ids
        ):
            return
        while self._pending_task_reparse_ids:
            task_id = self._pending_task_reparse_ids.pop(0)
            task = self.queue.task(task_id)
            # A stale recovery request must never reparse a task that has
            # already been restarted or is still owned by a download worker.
            if (
                task is None
                or not task.is_terminal
                or task.worker is not None
            ):
                continue
            self._reparse_then_retry_task = task_id
            self.url_edit.setText(task.media.source_url)
            # A restored task may have explicitly opted out of cookies. Reparse it
            # with the same per-task choice instead of falling back to the page-wide
            # default.
            self.start_parse(use_cookies=task.use_cookies)
            return

    def _request_task_reparse(self, task_id: str) -> None:
        if (
            task_id != self._reparse_then_retry_task
            and task_id not in self._pending_task_reparse_ids
        ):
            self._pending_task_reparse_ids.append(task_id)
        self._start_next_task_reparse()

    def _on_task_added(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        if sum(1 for item in self.queue.tasks() if not item.is_terminal) == 1:
            # Queue went idle -> busy: allow one automatic page switch again.
            self._navigated_this_drain = False
        # Registered before a single byte exists: if the process dies during the
        # very first download into this folder there will be no record naming
        # the sandbox, and this root is the only thing that lets a later launch
        # find it.
        if task.effective_state not in {
            DownloadTaskState.COMPLETED,
            DownloadTaskState.CANCELLED,
        }:
            self._partials.note_root(Path(task.output_dir) / DownloadService.TEMP_DIR_NAME)
            # Persist before yt-dlp creates its first .part file. If the process
            # is killed during the first transfer, the next launch can associate
            # the sandbox with the task's page URL and title.
            self._register_partial_metadata(task)
        row = OnlineVideoTaskRow(task, self)
        row.action_requested.connect(partial(self._on_row_action, task_id))
        row.selection_changed.connect(self._on_task_selected)
        self._task_rows[task_id] = row
        self._rendered_states[task_id] = task.effective_state
        self.task_container.addWidget(row)
        self.empty_tasks_label.hide()
        self._refresh_queue_summary()
        self._refresh_partials_summary()
        self._apply_task_list_controls()
        if not self._loading_tasks:
            self._persist_tasks()
        self._sync_whisper_producer()

    def _on_task_updated(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        self._schedule_task_persist()
        # The failure/cancel signal arrives while a worker is still attached.
        # QThread.finished then clears that reference and emits this update with
        # the same terminal state; clean cancellation bytes at that exact point
        # instead of waiting for the repaint timer.
        if task.worker is None and task.is_terminal:
            # The terminal signal can precede QThread.finished. Refresh once
            # more after the worker releases the sandbox so retained bytes are
            # shown immediately. Cancellation cleanup is performed here, after
            # the worker is detached, rather than from _refresh_row.
            self._refresh_row(task_id)
            if task.effective_state is DownloadTaskState.CANCELLED:
                self._delete_task_cache(task)
            self._refresh_partials_summary()
            self._apply_task_list_controls()
            self._sync_whisper_producer()
            return
        # State transitions must never wait out a repaint tick; only the progress
        # stream (same state, new numbers) is coalesced.
        if self._rendered_states.get(task_id) is not task.effective_state:
            self._refresh_row(task_id)
            self._apply_task_list_controls()
            self._sync_whisper_producer()
            return
        self._dirty_task_ids.add(task_id)
        if not self._repaint_timer.isActive():
            self._repaint_timer.start()

    @traced("online_video.flush_dirty_rows")
    def _flush_dirty_rows(self) -> None:
        for task_id in tuple(self._dirty_task_ids):
            self._refresh_row(task_id)
        self._dirty_task_ids.clear()
        if not self._dirty_task_ids and not any(
            task.effective_state is DownloadTaskState.RUNNING for task in self.queue.tasks()
        ):
            self._repaint_timer.stop()

    _SANDBOX_KEEPING_STATES = frozenset(
        {DownloadTaskState.SUSPENDED, DownloadTaskState.FAILED}
    )

    @traced("online_video.refresh_row")
    def _refresh_row(self, task_id: str) -> None:
        self._dirty_task_ids.discard(task_id)
        task = self.queue.task(task_id)
        row = self._task_rows.get(task_id)
        if task is None or row is None:
            return
        row.apply(task)
        previous = self._rendered_states.get(task_id)
        state = task.effective_state
        self._rendered_states[task_id] = state
        if state is not previous and state in self._SANDBOX_KEEPING_STATES:
            # Every route into a bytes-keeping terminal state funnels through
            # here -- the failed signal, the queued shortcut, and the worker that
            # died without reporting anything -- so this is the one place that
            # cannot miss one and leave the sandbox untracked.
            self._record_partials(task)
            self._refresh_partials_summary()
        self._refresh_queue_summary()

    def _on_task_removed(self, task_id: str) -> None:
        row = self._task_rows.pop(task_id, None)
        self._rendered_states.pop(task_id, None)
        self._dirty_task_ids.discard(task_id)
        self._selected_task_ids.discard(task_id)
        if row is not None:
            row.hide()
            self.task_container.removeWidget(row)
            row.deleteLater()
        self.empty_tasks_label.setVisible(not self._task_rows)
        self._refresh_queue_summary()
        self._apply_task_list_controls()
        self._schedule_task_persist()
        self._sync_whisper_producer()

    @traced("online_video.refresh_queue_summary")
    def _refresh_queue_summary(self) -> None:
        counts = self.queue.counts()
        self.view_navigation.setItemText("queue", f"下载队列 · {len(self._task_rows)}")
        self.queue_header_title.setText(f"下载队列 · {len(self._task_rows)}")
        self.pause_all_action.setEnabled(any(
            not task.is_terminal and task.effective_state not in {
                DownloadTaskState.PAUSED, DownloadTaskState.SUSPENDED,
            } for task in self.queue.tasks()
        ))
        self.resume_all_action.setEnabled(any(
            task.effective_state in {DownloadTaskState.PAUSED, DownloadTaskState.SUSPENDED}
            for task in self.queue.tasks()
        ))
        self.clear_finished_action.setEnabled(bool(counts[DownloadTaskState.COMPLETED]))
        if self._task_rows:
            self.queue_summary_label.setText(self._queue_summary_text(counts))
        else:
            self.queue_summary_label.setText("暂无下载任务")
        self._refresh_task_filter_counts()

    def _queue_summary_text(self, counts) -> str:
        parts = [
            f"等待 {counts[DownloadTaskState.QUEUED]}",
            f"下载中 {counts[DownloadTaskState.RUNNING]}",
            f"已暂停 {counts[DownloadTaskState.PAUSED]}",
            f"已完成 {counts[DownloadTaskState.COMPLETED]}",
        ]
        if counts[DownloadTaskState.SUSPENDED]:
            parts.append(f"已停止可续传 {counts[DownloadTaskState.SUSPENDED]}")
        if counts[DownloadTaskState.FAILED]:
            parts.append(f"失败 {counts[DownloadTaskState.FAILED]}")
        if counts[DownloadTaskState.CANCELLED]:
            parts.append(f"已取消 {counts[DownloadTaskState.CANCELLED]}")
        summary = " · ".join(parts)
        if self.queue.has_running_paused():
            summary += " · 已暂停任务仍占用并发槽位"
        return summary

    def _on_row_action(self, task_id: str, action: str) -> None:
        if action == "details":
            self._show_task_details(task_id)
        elif action == "pause":
            self.queue.pause(task_id)
        elif action == "resume":
            self.queue.resume(task_id)
        elif action == "suspend":
            self._suspend_task(task_id)
        elif action == "cancel":
            self._cancel_task(task_id)
        elif action == "retry":
            task = self.queue.task(task_id)
            if task is not None and task.needs_reparse:
                self._request_task_reparse(task_id)
            elif not self._retry_task(task_id):
                self._set_status("相同的视频已在下载队列中，不能同时继续下载。")
        elif action == "retry_without_cookies":
            if not self._retry_task(task_id, use_cookies=False):
                self._set_status("相同的视频已在下载队列中，不能同时继续下载。")
        elif action == "reparse":
            if self._parse_worker or self._pending_parse is not None or self._batch_active:
                self._set_status("当前批量解析完成后，才能重新解析下载任务。")
                return
            self._request_task_reparse(task_id)
        elif action == "open_folder":
            self._open_task_folder(task_id)
        elif action == "remove":
            task = self.queue.task(task_id)
            if task is not None:
                self._remove_task_record(task, delete_cache=False)
        elif action == "delete_cache":
            task = self.queue.task(task_id)
            if task is not None:
                self._remove_task_record(task, delete_cache=True)

    def _task_details_text(self, task) -> str:
        """Build a stable, selectable diagnostic summary without secrets."""
        state_labels = {
            DownloadTaskState.QUEUED: "等待中",
            DownloadTaskState.RUNNING: "下载中",
            DownloadTaskState.PAUSED: "已暂停",
            DownloadTaskState.SUSPENDED: "已停止并保留进度",
            DownloadTaskState.COMPLETED: "已完成",
            DownloadTaskState.FAILED: "失败",
            DownloadTaskState.CANCELLED: "已取消",
        }
        summary = task.persisted_error_summary
        if not summary and task.error is not None:
            summary = str(task.error)
        detail = task.persisted_error_detail
        if not detail and isinstance(task.error, MediaSourceError):
            detail = task.error.detail
        output_path = task.result.output_path if task.result is not None else ""
        lines = [
            f"状态：{state_labels.get(task.effective_state, task.effective_state.value)}",
            f"标题：{task.media.title or task.filename}",
            f"来源：{task.media.source_url}",
            f"输出目录：{task.output_dir}",
            f"文件名：{task.filename}",
        ]
        if task.effective_state is not DownloadTaskState.COMPLETED:
            lines.append(f"缓存目录：{task.sandbox}")
        if output_path:
            lines.append(f"输出文件：{output_path}")
        if summary:
            lines.append(f"失败摘要：{summary}")
        if detail and detail != summary:
            lines.append(f"详情：{detail}")
        if task.handoff_note:
            lines.append(f"结果：{task.handoff_note}")
        return self._redact_message("\n".join(lines))[:12000]

    def _show_task_details(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        dialog = _TaskDetailsDialog(self._task_details_text(task), self)
        exec_modal(dialog, "OnlineVideoTaskDetailsDialog", self)

    def _remove_task_record(self, task, *, delete_cache: bool) -> bool:
        if not task.is_terminal:
            self._set_status("请先暂停或停止任务，再移除任务记录。")
            return False
        if delete_cache and not self._delete_task_cache(task):
            self._set_status("断点缓存正被任务使用或文件仍被占用，暂时无法删除。")
            return False
        if not self.queue.remove(task.task_id):
            return False
        if not Path(task.sandbox).exists():
            self._partials.forget(task.sandbox)
        if delete_cache:
            self._set_status("已移除任务记录并删除断点缓存。")
        elif task.effective_state is DownloadTaskState.COMPLETED:
            self._set_status("已移除任务记录，已下载的文件已保留。")
        else:
            self._set_status("已移除任务记录，断点缓存已保留，可重新解析后尝试续传。")
        return True

    def _resume_all(self) -> None:
        """Un-gate paused workers and re-queue break-point stops in one click."""
        self.queue.resume_all()
        for task_id in [
            task.task_id
            for task in self.queue.tasks()
            if task.effective_state is DownloadTaskState.SUSPENDED
        ]:
            task = self.queue.task(task_id)
            if task is not None and task.needs_reparse:
                if (
                    task_id != self._reparse_then_retry_task
                    and task_id not in self._pending_task_reparse_ids
                ):
                    self._pending_task_reparse_ids.append(task_id)
            else:
                self._retry_task(task_id)
        self._start_next_task_reparse()

    def _remove_finished(self) -> None:
        """Clear successful history only; failures keep their row and cache."""
        for task in [
            task
            for task in self.queue.tasks()
            if task.effective_state is DownloadTaskState.COMPLETED
        ]:
            if self.queue.remove(task.task_id):
                self._partials.forget(task.sandbox)
        self._refresh_partials_summary()

    def _cancel_task(self, task_id: str) -> None:
        """Cancel and make sure the bytes really go.

        A *running* task's sandbox is deleted by the download thread itself. A
        queued one has no thread, so cancelling it would otherwise leave the
        .part files of an earlier run on disk with no record naming them --
        silently keeping data the user just asked to throw away.
        """
        task = self.queue.task(task_id)
        if task is None:
            return
        self.queue.cancel(task_id)
        if task.worker is None:
            self._delete_task_cache(task)

    def _suspend_task(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None or not self.queue.suspend(task_id):
            return
        self._set_status("已请求停止下载，已下载的部分会保留，可随时继续。")

    def _forget_partials(self, task_id: str) -> None:
        """Drop a record after a running task has been explicitly cancelled."""
        task = self.queue.task(task_id)
        if task is not None:
            self._partials.forget(task.sandbox)
            self._refresh_partials_summary()

    def _live_sandboxes(self) -> set[str]:
        """Sandboxes an unfinished task is downloading into right now.

        Two tasks legitimately share one: a suspended task is terminal, so
        re-adding the same video is admitted and lands on the same key. Deleting
        "the suspended task's" sandbox would then wipe the live download.
        """
        return {
            os.path.normcase(os.path.abspath(task.sandbox))
            for task in self.queue.tasks()
            if task.worker is not None or not task.is_terminal
        }

    def _discard_partials(self, task) -> None:
        """Removing a row is the one moment its preserved bytes become garbage.

        This covers failed tasks as much as suspended ones: a failure keeps its
        sandbox so the retry can resume, and dismissing the row is the user
        saying there will be no retry.  Merely forgetting the record here would
        turn tracked bytes back into the untracked residue this all exists to
        prevent.
        """
        self._discard_partial_sandbox(task.sandbox)

    def _discard_partial_sandbox(self, sandbox: str) -> None:
        """Discard a sandbox unless an active task is currently writing to it."""
        if os.path.normcase(os.path.abspath(sandbox)) not in self._live_sandboxes():
            self._partials.discard(sandbox)
        # A live task may share the sandbox with the row being removed. Keep its
        # admission record so another abrupt exit can still recover title and URL.
        self._resync_suspended_rows()
        self._refresh_partials_summary()

    def _resync_suspended_rows(self) -> None:
        """Re-probe suspended rows after anything deleted bytes on disk.

        Two tasks can share one sandbox -- re-adding a suspended video is
        admitted because SUSPENDED is terminal -- so removing one row can wipe
        the bytes another row is still advertising as resumable. Left alone the
        stale row promises a resume that would silently restart from zero.
        """
        for task in list(self.queue.tasks()):
            if task.effective_state is not DownloadTaskState.SUSPENDED:
                continue
            had_bytes = task.resumable_bytes
            if task.refresh_resumable_bytes() == 0 and had_bytes:
                task.handoff_note = "已停止 · 保留的数据已被清理，继续下载将从头开始"
            self._refresh_row(task.task_id)

    def _record_partials(self, task) -> None:
        self._partials.record(
            task.sandbox,
            output_dir=task.output_dir,
            filename=task.filename,
            source_url=task.media.source_url,
            title=task.media.title,
        )

    def _register_partial_metadata(self, task) -> None:
        self._partials.register_pending(
            task.sandbox,
            output_dir=task.output_dir,
            filename=task.filename,
            source_url=task.media.source_url,
            title=task.media.title,
        )

    def _retry_task(self, task_id: str, *, use_cookies: bool | None = None) -> bool:
        """Register a restart before a new worker can write its first .part file."""
        task = self.queue.task(task_id)
        if task is None:
            return False
        self._register_partial_metadata(task)
        restarted = self.queue.retry(
            task_id,
            use_cookies=use_cookies,
            service=self.download_service,
        )
        if not restarted and not Path(task.sandbox).is_dir():
            self._partials.forget(task.sandbox)
        self._refresh_partials_summary()
        return restarted

    def _reclaim_stale_partials(self) -> None:
        """Refresh retained-cache information without deleting user data.

        Automatic age based sweeping would also remove a cache whose task row
        was intentionally removed or whose format changed during recovery. The
        explicit cleanup button remains the only destructive sweep entry point.
        """
        self._refresh_partials_summary()

    @staticmethod
    def _known_temp_roots() -> list[Path]:
        """Sandbox roots worth sweeping even with no record pointing at them.

        A crash before the first record leaves an orphan the registry cannot
        name; the default download folder is where almost all of them land.
        Never created here -- an unused install must not grow a Downloads
        subfolder just because the page was constructed.
        """
        default = Path.home() / "Downloads" / "LinguaForge" / DownloadService.TEMP_DIR_NAME
        return [default] if default.is_dir() else []

    @traced("online_video.refresh_partials_summary")
    def _refresh_partials_summary(self) -> None:
        live = self._live_sandboxes()
        # A sandbox an active task is writing into right now is not residue --
        # it is the download the user is watching. Counting it here put "保留了
        # 3 项未完成下载" directly under three moving progress bars, and the
        # cleanup button it offers deliberately refuses to touch those bytes.
        entries = tuple(
            entry
            for entry in self._partials.entries()
            if os.path.normcase(os.path.abspath(entry.task_dir)) not in live
        )
        total = sum(entry.size_bytes for entry in entries)
        # Crash leftovers have no record, so counting only `entries` would show
        # a reassuring zero next to a folder full of .part files.
        orphan_count, orphan_bytes = self._partials.orphan_bytes(
            extra_roots=self._known_temp_roots(), protected=live
        )
        count = len(entries) + orphan_count
        prior_entries = self._prior_session_partial_entries(entries)
        self._render_prior_partial_entries(prior_entries)
        self.partials_label.setVisible(bool(count))
        self.clear_partials_button.setVisible(bool(count))
        if count:
            message = f"保留了 {count} 项未完成下载，共 {format_bytes(total + orphan_bytes)}。"
            if prior_entries:
                message += "上次未完成的视频可填入解析框后重新解析并添加，以尝试断点续传。"
            if orphan_count:
                message += f"另有 {orphan_count} 项无法关联原 URL，可直接清理。"
            self.partials_label.setText(message)

    def _prior_session_partial_entries(self, entries) -> tuple:
        """Entries owned by an earlier process, rather than a row in this queue."""
        current_sandboxes = {
            os.path.normcase(os.path.abspath(task.sandbox))
            for task in self.queue.tasks()
        }
        return tuple(
            entry
            for entry in entries
            if entry.source_url
            and os.path.normcase(os.path.abspath(entry.task_dir)) not in current_sandboxes
        )

    def _render_prior_partial_entries(self, entries) -> None:
        for widget in self._partial_entry_widgets.values():
            widget.hide()
            self.partial_entries_container.removeWidget(widget)
            widget.deleteLater()
        self._partial_entry_widgets.clear()

        for entry in entries:
            row = QWidget(self)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            details = QVBoxLayout()
            details.setSpacing(2)
            title = QLabel(entry.title or entry.filename or "未命名视频")
            title.setTextFormat(Qt.TextFormat.PlainText)
            title.setStyleSheet("font-weight: 600;")
            details.addWidget(title)
            source_url = QLabel(entry.source_url)
            source_url.setTextFormat(Qt.TextFormat.PlainText)
            source_url.setWordWrap(True)
            source_url.setProperty("muted", True)
            details.addWidget(source_url)
            row_layout.addLayout(details, 1)
            fill_button = PushButton("填入解析框")
            fill_button.clicked.connect(
                partial(self._fill_url_for_parsing, entry.source_url)
            )
            row_layout.addWidget(fill_button, 0, Qt.AlignmentFlag.AlignVCenter)
            self.partial_entries_container.addWidget(row)
            self._partial_entry_widgets[str(entry.task_dir)] = row

    def _fill_url_for_parsing(self, source_url: str) -> None:
        """Prepare an interrupted download's URL without starting network work."""
        self._pending_parse = None
        self._batch_cancel_requested = True
        self._cancel_queued_results()
        active = self._parse_results.get(self._active_result_id or "")
        if active is not None and active.state in {"waiting", "parsing"}:
            self._mark_result_complete(
                active, "cancelled", error_message=self._safe_parse_message("已取消解析。", active.url)
            )
        worker = self._parse_worker
        if worker:
            # Ignore the result of a cancellation that races with completion: it
            # describes the URL the user deliberately replaced.
            self._parse_generation += 1
            worker.cancel()
        self._batch_active = False
        self._active_result_id = None
        self._parse_queue.clear()
        self._reparse_then_retry_task = None
        if worker is None:
            self._set_parse_busy(False)
            self._batch_cancel_requested = False
        self._hide_recovery_actions()
        self.url_edit.setText(source_url)
        self.show_view("parse")
        # 窄窗口时链接输入在抽屉里，先打开抽屉再聚焦。
        self.open_parse_drawer()
        self.url_edit.setFocus()
        self._scroll_area.verticalScrollBar().setValue(
            self._scroll_area.verticalScrollBar().minimum()
        )
        self._set_status(
            "已填入上次未完成下载的 URL。点击“解析视频”后重新添加，即可尝试断点续传。"
        )
        self._refresh_parse_results_combo()
        self._render_selected_result()

    def clear_partial_downloads(self) -> None:
        """Wipe every preserved sandbox, including ones this session suspended."""
        live = self._live_sandboxes()
        kept = 0
        removed = 0
        stubborn = 0
        freed = 0
        for entry in self._partials.entries():
            if os.path.normcase(str(entry.task_dir)) in live:
                kept += 1
                continue
            freed += self._partials.discard(entry.task_dir)
            # A sandbox that survived is still recorded and still counted by the
            # residue label; reporting it as cleared would put two contradictory
            # numbers in the same card.
            if entry.task_dir.exists():
                stubborn += 1
            else:
                removed += 1
        # Records are only written once a sandbox exists, so a crash during the
        # first download into a folder leaves bytes the residue label cannot
        # see. A cleanup button that skipped them would be lying by omission.
        orphans = self._partials.discard_orphans(
            extra_roots=self._known_temp_roots(), protected=live
        )
        removed += orphans.removed_dirs
        freed += orphans.freed_bytes
        self._resync_suspended_rows()
        self._refresh_partials_summary()
        if not removed:
            if stubborn:
                self._set_status(f"{stubborn} 项未完成下载的文件仍被占用，稍后可再次清理。")
            elif kept:
                self._set_status(f"{kept} 项未完成下载正在下载中，未清理。")
            else:
                self._set_status("没有可清理的未完成下载。")
            return
        message = f"已清理 {removed} 项未完成下载，释放 {format_bytes(freed)}。"
        if kept:
            message += f"另有 {kept} 项正在下载，未清理。"
        if stubborn:
            message += f"{stubborn} 项文件仍被占用，稍后可再次清理。"
        self._set_status(message)

    def _open_task_folder(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        target = Path(task.result.output_path).parent if task.result else Path(task.output_dir)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ------------------------------------------------------------- outcomes

    def _on_task_completed(self, task_id: str, result) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        # Persist the committed result before any downstream slot can block or
        # fail (especially automatic speech preflight). A progress snapshot on
        # disk still says "running" until the deferred save gets an event turn.
        self._persist_tasks()
        # A committed download destroys its own sandbox; drop the record so the
        # residue count never quotes bytes that are already gone.
        self._partials.forget(task.sandbox)
        self._refresh_partials_summary()
        if not result.success:
            task.handoff_note = "下载未完成。"
            self._refresh_row(task_id)
            self._sync_whisper_producer()
            return
        if task.effective_state is not DownloadTaskState.COMPLETED:
            # Second gate behind the queue's own check: a file only reaches
            # Whisper after it has been validated, atomically committed, and
            # not overtaken by a cancellation.
            self._refresh_row(task_id)
            self._sync_whisper_producer()
            return
        subtitle_only_task = task.selection.subtitle_only
        # 「下载视频 + 在线字幕」的任务同时产出两个文件：视频照常交给元数据/投稿
        # 侧，字幕替代 Whisper 直接进翻译队列。
        subtitle_path = result.output_path if subtitle_only_task else result.subtitle_path
        subtitle_task = subtitle_only_task or bool(subtitle_path)
        self.metadata_discovered.emit(
            from_media_info(
                task.media,
                # 纯字幕任务落的是 .srt：把它写进 media_path 会让视频表单/投稿页
                # 把一个字幕文件当成待上传的视频。标题与简介照常留下。
                media_path="" if subtitle_only_task else result.output_path,
                download_root=task.output_dir,
            )
        )
        aligned_online = False
        align_online = getattr(self._whisper_page, "try_align_online_subtitle", None)
        if subtitle_task and not subtitle_only_task and callable(align_online):
            aligned_online = align_online(result.output_path, subtitle_path)
        if aligned_online:
            accepted = True
            outcome = "已完成 · 已交给 Qwen 生成字幕时间，失败保留原在线字幕"
        elif subtitle_task:
            self.subtitle_source_discovered.emit(
                subtitle_path,
                "" if subtitle_only_task else result.output_path,
                task.media.source_url,
            )
            # 「已加入翻译队列」必须是接收端说的：这条路上的字幕会因为格式、路径
            # 或队列状态被拒，报成功再切页等于把用户送到一个空队列前面（N-09）。
            handoff = SubtitleHandoff(subtitle_path)
            self.subtitle_ready.emit(handoff)
            accepted = handoff.accepted
            if accepted:
                outcome = (
                    "已完成 · 在线字幕已加入翻译队列"
                    if subtitle_only_task
                    else "已完成 · 视频已下载，在线字幕已加入翻译队列"
                )
            else:
                detail = handoff.note or "在线字幕未能加入翻译队列"
                outcome = (
                    f"已完成，但{detail}"
                    if subtitle_only_task
                    else f"已完成 · 视频已下载，但{detail}"
                )
        elif task.selection.wants_subtitles:
            # 请求了字幕却没拿到：视频本身是好的，但转录已经被跳过，所以这里必须
            # 说清楚，否则用户会在翻译页空等一个永远不会到的文件。
            accepted = False
            outcome = "已完成 · 视频已下载，但未获取到在线字幕"
        elif task.action == "transcribe":
            accepted = self._whisper_page.import_and_transcribe_media(result.output_path)
            outcome = "已完成 · 已开始转录" if accepted else "已完成，但无法开始转录"
        else:
            accepted = self._whisper_page.add_media_to_queue(result.output_path)
            outcome = "已完成 · 已加入转录队列" if accepted else "已完成，但文件未加入转录队列"
        if result.error_summary:
            outcome += "（yt-dlp 报告了后处理问题）"
        task.handoff_note = outcome
        self._persist_tasks()
        self._refresh_row(task_id)
        self._set_status(outcome)
        if (
            accepted
            and (subtitle_task or task.action == "transcribe")
            and self.settings.auto_switch_to_result_page
            and not self._navigated_this_drain
        ):
            # At most one automatic page switch per queue drain, so N concurrent
            # completions cannot repeatedly yank a user who is typing a URL.
            # Which page depends on what the task produced: a transcript still
            # has to be made, an online subtitle is ready to translate.
            self._navigated_this_drain = True
            if subtitle_task and not aligned_online:
                self.request_translation_page.emit()
            else:
                self.request_whisper_page.emit()
        self._sync_whisper_producer()

    def _on_task_failed(self, task_id: str, error: object) -> None:
        task = self.queue.task(task_id)
        self._refresh_row(task_id)
        # _refresh_row above is what records the sandbox; this only narrates.
        if task is not None and task.effective_state is DownloadTaskState.SUSPENDED:
            self._set_status(
                f"下载已停止，已保留 {format_bytes(task.resumable_bytes)}，可点击“继续下载”续传。"
                if task.resumable_bytes
                else "下载已停止。"
            )
            self._sync_whisper_producer()
            return
        if task is not None and task.effective_state is DownloadTaskState.CANCELLED:
            self._set_status("下载已取消。")
            self._sync_whisper_producer()
            return
        self._set_status(str(error) if isinstance(error, Exception) else "下载失败。")
        self._sync_whisper_producer()

    def _sync_whisper_producer(self) -> None:
        active = any(
            task.action == "transcribe"
            and not task.selection.wants_subtitles
            and (not task.is_terminal or task.worker is not None)
            for task in self.queue.tasks()
        )
        if active == self._whisper_producer_open:
            return
        setter = getattr(self._whisper_page, "set_external_producer_active", None)
        if callable(setter):
            setter(self._WHISPER_PRODUCER_ID, active)
        self._whisper_producer_open = active

    def _on_queue_drained(self) -> None:
        self._navigated_this_drain = False
        self._apply_pending_settings_when_idle()

    # ------------------------------------------------------------- recovery

    def _show_recovery_actions(self, actions: tuple[RecoveryAction, ...]) -> None:
        mapping = {
            RecoveryAction.RETRY_WITHOUT_COOKIES: self.retry_without_cookie_button,
            RecoveryAction.REFRESH_COOKIES: self.refresh_cookie_button,
            RecoveryAction.REPARSE_MEDIA: self.reparse_button,
            RecoveryAction.CANCEL: self.dismiss_recovery_button,
        }
        for action, button in mapping.items():
            button.setVisible(action in actions)
            if action in {RecoveryAction.RETRY_WITHOUT_COOKIES, RecoveryAction.REPARSE_MEDIA}:
                button.setEnabled(not self._batch_active)
        self._scroll_area.updateGeometry()

    def _hide_recovery_actions(self) -> None:
        for button in (
            self.retry_without_cookie_button,
            self.refresh_cookie_button,
            self.reparse_button,
            self.dismiss_recovery_button,
        ):
            button.hide()
        self._scroll_area.updateGeometry()

    def retry_without_cookies(self) -> None:
        self._retry_selected_or_input(use_cookies=False)

    def reparse(self) -> None:
        self._retry_selected_or_input(use_cookies=True)

    def _retry_selected_or_input(self, *, use_cookies: bool) -> None:
        if self._parse_worker or self._pending_parse is not None or self._batch_active:
            self._set_status("当前批量解析完成后，才能重新解析。")
            return
        result = self._parse_results.get(self._selected_result_id or "")
        if result is not None and result.url:
            self._start_parse_batch([result.url], use_cookies=use_cookies)
            return
        self.start_parse(use_cookies=use_cookies)

    def refresh_cookies(self) -> None:
        # Downloads may run meanwhile: AuthService serializes the refresh and each
        # task downloads against its own cookie snapshot.
        if self._cookie_refresh_worker is not None:
            self._set_status("正在刷新 Cookie，请稍候。")
            return
        if self.settings.auth_source == AuthSource.NONE.value:
            self._set_status("当前未配置 Cookie 来源。")
            return
        self._start_cookie_refresh()
        if self.queue.has_active():
            self._set_status("正在刷新 Cookie。正在运行的下载仍使用旧 Cookie。")

    def _start_cookie_refresh(self) -> bool:
        """启动一次托管 Cookie 刷新；已有刷新在跑时返回 False 并复用它的结果。"""
        if self._cookie_refresh_worker is not None:
            return False
        worker = _FunctionWorker(self.auth_service.refresh, self)
        self._cookie_refresh_worker = worker
        self._function_workers.add(worker)
        worker.completed.connect(self._on_cookie_refresh_completed)
        worker.failed.connect(self._on_cookie_refresh_failed)
        worker.finished.connect(partial(self._clear_cookie_refresh_worker, worker))
        worker.start()
        self._notify_cookie_refresh(
            InfoBar.info,
            "正在刷新 Cookie",
            f"来源：{self._auth_source_label()}",
            duration=2000,
        )
        return True

    def _clear_cookie_refresh_worker(self, worker: _FunctionWorker) -> None:
        self._function_workers.discard(worker)
        if self._cookie_refresh_worker is worker:
            self._cookie_refresh_worker = None
        worker.deleteLater()
        self._apply_pending_settings_when_idle()

    def _on_cookie_refresh_completed(self, status) -> None:
        self._refresh_auth_status()
        if getattr(status, "valid", False):
            self._set_status("Cookie 已更新。")
            self._notify_cookie_refresh(
                InfoBar.success,
                "Cookie 已刷新",
                f"来源：{self._auth_source_label(getattr(status, 'source', '') or '')}",
            )
        else:
            self._set_status("Cookie 未更新，请检查设置和浏览器登录状态。")
            self._notify_cookie_refresh(
                InfoBar.warning,
                "Cookie 未更新",
                getattr(status, "reason", "") or "请检查设置和浏览器登录状态。",
                duration=6000,
            )
        # 刷新失败也要放行：解析用旧 Cookie 仍可能成功，站点的回答比本地判断准。
        self._resume_pending_parse()

    def _on_cookie_refresh_failed(self, error) -> None:
        self._set_status(f"刷新 Cookie 失败: {error}")
        self._notify_cookie_refresh(InfoBar.error, "刷新 Cookie 失败", str(error), duration=6000)
        self._resume_pending_parse()

    def _auth_source_label(self, source: str = "") -> str:
        resolved = source or self.settings.auth_source or AuthSource.NONE.value
        return AUTH_SOURCE_LABELS.get(resolved, resolved)

    def _notify_cookie_refresh(self, level, title: str, content: str, *, duration: int = 3000) -> None:
        """右上角提示 Cookie 刷新状态。

        正文和状态栏走同一张脱敏表：失败原因里常常带着临时快照的 cookie 路径和
        Windows 用户名，而这条提示比状态栏更容易被截图发出去。
        """
        safe = redact_text(
            content,
            extra_secrets=(
                self.settings.auth_file_path,
                self.settings.proxy,
                self.settings.po_token,
                self.settings.cookies_path,
            ),
        )
        level(
            title=title,
            content=safe[:200],
            parent=self.window(),
            duration=duration,
            position=InfoBarPosition.TOP_RIGHT,
        )

    def open_settings(self) -> None:
        dialog = OnlineVideoSettingsDialog(self._pending_settings or self.settings, self)
        dialog.settings_saved.connect(self._rebuild_services)
        exec_modal(dialog, "OnlineVideoSettingsDialog", self)

    def _refresh_auth_status(self) -> None:
        status = self.auth_service.managed_cookie_status()
        timestamp = status.updated_at.replace("T", " ")[:19] if status.updated_at else "未更新"
        self.cookie_status_label.setText(f"{status.source} / {status.state} / {timestamp}")
        is_enabled = self.settings.auth_source != AuthSource.NONE.value
        self.refresh_cookie_action.setVisible(is_enabled)
        pot = self.pot_manager.status
        self.pot_status_label.setText("运行中" if pot.running else (pot.degraded_reason or "未启动"))

    def _set_status(self, message: str) -> None:
        # 这里过去是仓库里第四份手写脱敏：只替换三个**配置值**，替不掉临时快照的
        # cookie 路径、Windows 用户名和 ?sig= / &token= 查询参数——而失败摘要恰好
        # 常常带着它们。现在与日志、异常消息共用 core.redaction 的同一张表。
        safe = redact_text(
            message,
            extra_secrets=(
                self.settings.auth_file_path,
                self.settings.proxy,
                self.settings.po_token,
                self.settings.cookies_path,
            ),
        )
        self.status_label.setText(safe[:500])
        self.status_label.setToolTip(safe[:500])
        self.queue_notice_label.setText(safe[:500])
        self.queue_notice_label.setVisible(bool(safe))

    def shutdown(self) -> bool:
        """Stop owned work, returning false while any owned QThread remains live."""
        if self._shutdown_complete:
            return True
        self._shutting_down = True
        self._repaint_timer.stop()
        self._task_persist_timer.stop()
        # Capture removals and terminal transitions that happened immediately
        # before the close request, before workers are asked to wind down.
        self._persist_tasks()
        self._pending_parse = None
        self._pending_task_reparse_ids.clear()
        self._parse_generation += 1
        for result in self._parse_results.values():
            if result.state in {"waiting", "parsing"}:
                self._mark_result_complete(
                    result,
                    "cancelled",
                    error_message=self._safe_parse_message("应用正在关闭，解析已取消。", result.url),
                )
        self._parse_queue.clear()
        self._batch_active = False
        self._active_result_id = None
        self._batch_cancel_requested = False
        self._reparse_then_retry_task = None
        parse_worker = self._parse_worker
        if parse_worker:
            parse_worker.cancel()
            parse_worker.wait(3000)
        # Closing mid-download keeps the .part files -- that is what makes the
        # next launch able to continue -- but an unrecorded sandbox is residue
        # nothing can ever find again, so register each one before exiting.
        for task in self.queue.shutdown(5000):
            self._record_partials(task)
        for worker in tuple(self._thumbnail_workers):
            worker.cancel()
        for worker in tuple(self._thumbnail_workers):
            worker.wait(1000)
        for worker in tuple(self._function_workers):
            worker.wait(1000)
        page_workers = (
            ([self._parse_worker] if self._parse_worker is not None else [])
            + list(self._thumbnail_workers)
            + list(self._function_workers)
        )
        queue_workers = [
            task.worker for task in self.queue.tasks() if task.worker is not None
        ]
        if any(worker.isRunning() for worker in page_workers + queue_workers):
            self._persist_tasks()
            return False
        if self._whisper_producer_open:
            setter = getattr(self._whisper_page, "set_external_producer_active", None)
            if callable(setter):
                setter(self._WHISPER_PRODUCER_ID, False)
            self._whisper_producer_open = False
        self.download_service.close()
        self._persist_tasks()
        self._shutdown_complete = True
        return True

    def cancel_shutdown(self) -> None:
        """Undo a :meth:`shutdown` whose close the window ended up refusing.

        Called from ``MainWindow.closeEvent`` immediately before
        ``event.ignore()``.  Without it the queue stays shutting-down for the
        rest of the session: nothing would start, and the repaint timer would
        leave every progress bar frozen at the moment of the refused close.

        This has to undo a *successful* shutdown too, not only a failed one:
        the close may be refused by a **different** page after this one already
        finished stopping.  Everything ``shutdown()`` does is reversible ——
        ``download_service.close()`` only drops the POT provider lease, which
        the next download re-takes —— so clearing ``_shutdown_complete`` is what
        puts the page back to work.  Idempotent.
        """
        self._shutdown_complete = False
        self._shutting_down = False
        self._batch_cancel_requested = False
        if self._parse_worker is None and self._pending_parse is None:
            self._set_parse_busy(False)
        self._apply_pending_settings_when_idle()
        resume = getattr(self.queue, "resume_after_aborted_close", None)
        if callable(resume):
            resume()
        if self._dirty_task_ids and not self._repaint_timer.isActive():
            self._repaint_timer.start()

    @staticmethod
    def _default_output_dir() -> str:
        downloads = Path.home() / "Downloads" / "LinguaForge"
        downloads.mkdir(parents=True, exist_ok=True)
        return str(downloads)
