"""Bilibili account, archive confirmation, and upload queue page."""

from __future__ import annotations

import copy
import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRect,
    QThread,
    QTimer,
    QUrl,
    Qt,
    pyqtSignal as Signal,
)
from PyQt5.QtGui import QDesktopServices, QFont
from PyQt5.QtWidgets import (
    QDialog,
    QFrame,
    QBoxLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    InfoBar,
    Pivot,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    TransparentPushButton,
)

from core.bili_recommendations import (
    CategoryCandidate,
    TagGroupCandidate,
    VideoSubmissionRecommendation,
)
from core.llm.types import APIConfig
from core.redaction import redact_text
from gui.bili_recommendation_controller import BiliRecommendationController
from gui.video_submission_session_codec import encode_record_ui_state, decode_record_ui_state
from gui.video_submission_session_persistence import VideoSubmissionSessionPersistence
from subforge_app.video_submission_session_store import VideoSubmissionSessionStore


from gui.animated_visibility import motion_reduced
from gui.fluent_theme import apply_page_title_style, apply_primary_button_style
from gui.design_tokens import (
    COMPACT_CONTENT_WIDTH,
    DOCUMENT_TITLE_PIXEL_SIZE,
    PAGE_SECTION_SPACING,
    PANE_DEFAULT_WIDTH,
    PANE_MAX_WIDTH,
    PANE_MIN_WIDTH,
    PANEL_CONTENT_MARGINS,
    TOOLBAR_SPACING,
)
from gui.bili_upload_queue import (
    PUBLISHED_UNKNOWN_HINT,
    TERMINAL_STATES,
    UploadQueueManager,
    UploadTask,
    UploadTaskState,
)
from gui.components.bili_archive_form import (
    ArchiveFormSessionSnapshot,
    ArchiveRecommendationSnapshot,
    BiliArchiveForm,
)
from gui.components.responsive_widgets import ElidingLabel, ResponsiveComboBox, ResponsiveFlowLayout
from gui.components.bili_upload_task_row import BiliUploadTaskRow
from gui.components.submission_record_list import SubmissionRecordList
from gui.components.workspace_shell import Divider, PaneDrawer, WorkspaceSurface
from gui.components.video_source_form import VideoSourceForm
from gui.components.video_submission_templates import VideoSubmissionTemplates
from gui.fluent_dialogs import ConfirmDialog, FileDialog, ask, exec_modal
from media_sink.bili.categories import ArchiveCategory, fetch_archive_categories
from media_sink.bili.credential import SUPPORTED_BROWSERS, extract_from_browser
from media_sink.errors import BiliUploadError, RecoveryAction
from media_sink.models import (
    ArchiveMeta,
    UploadProgress,
    UploadResume,
    UploadSelection,
    UploadSettings,
)
from media_sink.settings import upload_settings_to_mapping
from media_sink.upload_service import UploadService
from media_source.embedded_metadata import VideoMetadata
from subforge_app.bili_drafts import BiliDraft, BiliDraftStore
from subforge_app.components import ComponentResolver, configured_component_resolver
from subforge_app.file_matching import (
    MatchedMedia,
    find_matching_media,
    find_matching_subtitles,
)
from subforge_app.video_submission_session import (
    FINAL_TEXT_FIELDS,
    RecommendationCandidate,
    RequestToken,
    SourceEdits,
    SubmissionRecord,
    VideoSubmissionSession,
    normalize_path_alias,
)
from subforge_app.tag_groups import format_tag_text
from subforge_app.tag_groups import TagGroup
from subforge_app.performance_trace import traced


COOKIE_FILE_FILTER = "Cookie 文件 (*.txt);;所有文件 (*)"
INTERFACE_NOTICE = (
    "投稿使用 Bilibili 网页端创作中心接口（非开放平台接口）。"
    "该接口可能调整或限制使用；请自行确认稿件内容、账号操作及使用方式符合 Bilibili 平台规则，"
    "相关责任由用户承担。"
    "CC 字幕走的是另一个未公开的字幕接口，只能在稿件转码完成后上传；"
    "上传成功后是否对观众可见，以创作中心的字幕管理为准。"
)
INTERFACE_NOTICE_SHORT = "投稿使用 B 站网页端创作中心接口（非开放平台），可能调整或受限。"
RECORD_HINT = "本次运行中的来源资料和稿件内容会分别保留；只有保存草稿才会写入磁盘。"
#: 稿件内容与投稿队列这块区域宽于此值时两者并排，否则由页头切换。
CONTENT_QUEUE_SIDE_BY_SIDE_WIDTH = 900
QUEUE_PANE_DEFAULT_WIDTH = 340
QUEUE_PANE_MIN_WIDTH = 300
QUEUE_PANE_MAX_WIDTH = 560


class _FunctionWorker(QThread):
    """Run one callable and report its return value or ordinary exception."""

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


class _LoginCheckFailed(Exception):
    """Wrap a submission-time login probe failure.

    The preflight worker does two unrelated things -- probe the login and check
    the local files -- and the user needs to be told which one failed, so the
    login half is tagged on its way out instead of arriving as an anonymous
    exception.
    """

    def __init__(self, error: object) -> None:
        super().__init__(error)
        self.error = error


class BiliSubmitConfirmDialog(ConfirmDialog):
    """Native, cancel-default confirmation without submission details."""

    def __init__(self, warning: str = "", parent=None) -> None:
        super().__init__(
            "确认并加入投稿队列",
            warning,
            parent,
            yes_text="确认投稿",
        )
        self.setObjectName("biliSubmitConfirmDialog")
        if not warning:
            self.contentLabel.hide()
        self.adjustSize()


class BiliDraftPublishConfirmDialog(ConfirmDialog):
    """Second confirmation before a saved draft becomes a real submission.

    A draft exists precisely because the user was not ready to publish, so the
    step out of that state is never implicit: 「发布」 opens this, and only an
    explicit yes turns the draft into a queued upload.
    """

    def __init__(self, title: str, warning: str = "", parent=None) -> None:
        content = (
            f"将把草稿「{title or '未命名草稿'}」加入投稿队列并上传到 B 站。"
            "稿件一旦提交成功就无法在本程序中撤回。"
        )
        if warning:
            content += "\n\n" + warning
        super().__init__(
            "确认发布草稿",
            content,
            parent,
            yes_text="确认发布",
        )
        self.setObjectName("biliDraftPublishConfirmDialog")
        self.adjustSize()


class BiliUploadPage(QWidget):
    """Coordinate offline metadata, account actions, and upload queue rendering."""

    translate_title_requested = Signal(str, str)
    title_request_cancelled = Signal(str)
    missing_titles_detected = Signal()
    tag_groups_changed = Signal(object)
    video_record_removed = Signal(str)
    template_settings_requested = Signal()

    _REPAINT_INTERVAL_MS = 200
    _DRAWER_DURATION_MS = 160
    _FUNCTION_SHUTDOWN_TIMEOUT_MS = 0
    _TITLE_REQUEST_PREFIX = "video-title:"

    def __init__(
        self,
        settings: UploadSettings | None = None,
        service: UploadService | None = None,
        queue: UploadQueueManager | None = None,
        function_worker_factory: Callable[..., object] | None = None,
        draft_store: BiliDraftStore | None = None,
        component_resolver: ComponentResolver | None = None,
        parent=None,
        api_config: APIConfig | None = None,
        video_session_store: VideoSubmissionSessionStore | None = None,
        video_writer_dispatcher=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("videoSubmissionInterface")
        configured_settings = (
            settings or getattr(service, "settings", None) or UploadSettings()
        )
        # 标签是单份稿件数据，不是可跨实例复用的投稿默认值。可复用入口统一由
        # 视频表单的标签组提供，旧版本保存过的 default_tags 在此丢弃。
        self.settings = replace(configured_settings, default_tags=())
        self._component_resolver = component_resolver or configured_component_resolver()
        self._manages_service_tools = service is None
        if service is None:
            bundle_files = self._resolved_ffmpeg_files()
            service = UploadService(
                self.settings,
                ffmpeg_path=bundle_files.get("ffmpeg.exe"),
                ffprobe_path=bundle_files.get("ffprobe.exe"),
            )
        self.service = service
        self.queue = queue or UploadQueueManager(parent=self)
        self.draft_store = draft_store or BiliDraftStore()
        self._function_worker_factory = function_worker_factory or _FunctionWorker
        self._function_workers: set[object] = set()
        # MainWindow owns this shared config; recommendation workers copy it at
        # launch time, so a later settings edit cannot alter an in-flight call.
        self._api_config = api_config
        self._account_busy = False
        self._login_verified = False
        self._category_busy = False
        self._submission_busy = False
        self._confirmation_in_progress = False
        self._preflight_worker_released = False
        self._preflight_verified_login = False
        self._last_submission_task_id: str | None = None
        # 已经传到 B 站、但因为最后一步被拒而没能成稿的分片。发布前预检是异步的，
        # 所以这里存一手，等确认对话框通过后再交给队列——重投时视频不必再传一遍。
        self._pending_resume: UploadResume | None = None
        self.session = VideoSubmissionSession()
        self._passive_record_ids: set[str] = set()
        self._recommendation_record_id: str | None = None
        self._form_restoring = False
        self._language_provider: Callable[[], tuple[str, str]] | None = None
        self._knowledge_options_provider: Callable[[], Mapping[str, object]] = (
            lambda: {}
        )
        self._template_revision = 0
        self._tag_group_revision = 0
        self._category_revision = 0
        self._api_context_revision = 0
        self._recommendation_options_revision = 0
        self._title_request_snapshots: dict[str, dict[str, object]] = {}
        self._title_worker_keys: set[str] = set()
        self._deferred_metadata: list[VideoMetadata] = []
        self._deferred_media_moves: list[dict[str, str]] = []
        self._pending_title_records: set[str] = set()
        self._automatic_title_requests: set[str] = set()
        self._automatic_submission_attempts: dict[tuple[str, int], set[str]] = {}
        self._automatic_submission_ready = False
        self._next_title_request = 0
        self._auto_recommendation_options = {"category": True, "tags": True}
        self._compact_recommendation_prompt = True
        self._automatic_recommendations_suppressed = False
        self._switching_record = False
        self._shutdown_complete = False
        self._task_rows: dict[str, BiliUploadTaskRow] = {}
        self._rendered_states: dict[str, UploadTaskState] = {}
        self._rendered_phases: dict[str, str | None] = {}
        self._dirty_task_ids: set[str] = set()

        self._repaint_timer = QTimer(self)
        self._repaint_timer.setInterval(self._REPAINT_INTERVAL_MS)
        self._repaint_timer.timeout.connect(self._flush_dirty_rows)
        self._automatic_submission_timer = QTimer(self)
        self._automatic_submission_timer.setSingleShot(True)
        self._automatic_submission_timer.timeout.connect(
            self._start_automatic_submissions
        )
        self._build_ui()
        self.archive_form.set_combined_recommendation_mode(True)
        self._set_archive_tag_groups(())
        self.source_form.set_copy_all_values_provider(
            self._copy_all_source_values
        )
        self.source_form.source_changed.connect(self._on_source_changed)
        self.source_form.translate_requested.connect(self._request_current_title_translation)
        self.source_form.title_edit.editingFinished.connect(
            self.missing_titles_detected.emit
        )
        self.templates_form.templates_changed.connect(self._on_templates_changed)
        self.templates_form.tag_groups_changed.connect(self._on_tag_groups_changed)
        self.archive_form.changed.connect(self._on_archive_form_changed)
        self.archive_form.video_path_edit.textChanged.connect(
            self._on_video_path_changed
        )
        self.archive_form.category_catalog_changed.connect(
            self._on_category_catalog_changed
        )
        self.archive_form.title_edit.textChanged.connect(
            lambda value: self._on_final_text_edited("title", value)
        )
        self.archive_form.description_edit.textChanged.connect(
            lambda: self._on_final_text_edited(
                "description", self.archive_form.description_edit.toPlainText()
            )
        )
        self.archive_form.source_edit.textEdited.connect(
            self._on_archive_source_edited
        )
        self._recommendations = BiliRecommendationController(
            self.archive_form,
            api_config_provider=lambda: self._api_config,
            launch_worker=self._launch_function_worker,
            page_visible=self.isVisible,
            notify_error=self._show_recommendation_error,
            automatic_request_allowed=self._automatic_recommendation_allowed,
            compact_prompt_provider=lambda: self._compact_recommendation_prompt,
            combined_requests=True,
            knowledge_options_provider=lambda: self._knowledge_options_provider(),
            automatic_request_callback=self._schedule_automatic_submissions,
            external_request_state_provider=self._external_recommendation_request_state,
            context_revision_provider=lambda: (
                self.session.current.recommendation_revision
                if self.session.current is not None
                else None
            ),
            parent=self,
        )
        self._recommendations.context_changed.connect(
            self._on_recommendation_context_changed
        )
        self._applied_auto_recommendation_options = {"category": True, "tags": True}
        self._connect_queue()
        self._load_existing_rows()
        self._load_persisted_drafts()
        self._refresh_translate_button()
        self.video_session_store = video_session_store or VideoSubmissionSessionStore()
        self.video_session_persistence = VideoSubmissionSessionPersistence(
            self.video_session_store, writer_dispatcher=video_writer_dispatcher, parent=self)
        self._video_session_restoring = False

    def restore_video_session(self, callback=None):
        self._video_session_restoring = True
        self.video_session_persistence.set_restoring(True)
        if callback is not None:
            self.video_session_persistence.load_async(
                lambda loaded: self._apply_video_session_load(loaded, callback))
            return None
        return self._apply_video_session_load(self.video_session_store.load())

    def _apply_video_session_load(self, loaded, callback=None) -> bool:
        success = False
        try:
            if isinstance(loaded, Exception):
                InfoBar.error(title="视频表单恢复失败", content=str(loaded), parent=self, duration=-1)
                return False
            if loaded.status not in {"loaded", "missing"}:
                InfoBar.warning(title="视频表单需要恢复", content=(
                    "已显示备份；原文件保留，自动保存已暂停。" if loaded.status == "recovered_backup" else
                    "会话文件无法读取；原文件保留，自动保存已暂停。") + " " + loaded.detail,
                    parent=self, duration=-1)
            if loaded.state is None:
                success = loaded.ok
                return success
            staged = copy.deepcopy(self.session)
            staged.restore_state(loaded.state)
            for raw in loaded.state["records"]:
                staged.set_persisted_ui_state(raw["record_id"], **decode_record_ui_state(raw["ui_state"]))
            self.session = staged
            self._passive_record_ids.update(record.record_id for record in staged.records)
            self.video_session_persistence.set_initial_revision(loaded.state["session_revision"])
            if self.session.current_record_id:
                self._restore_archive_profile(self.session.current_record_id,
                    suppress_auto_recommendations=True, discover_media=False)
            self._refresh_archive_profile_selector()
            success = True
            return True
        finally:
            self._video_session_restoring = False
            self.video_session_persistence.set_restoring(False)
            if callback is not None:
                callback(success)

    def _mark_video_session_dirty(self) -> None:
        persistence = getattr(self, "video_session_persistence", None)
        if persistence is None or getattr(self, "_video_session_restoring", False) or self._form_restoring:
            return
        state = self.session.export_state(ui_state={
            record.record_id: encode_record_ui_state(record) for record in self.session.records})
        persistence.mark_dirty(state)

    def flush_video_session(self, callback=None) -> int:
        self._capture_current_form()
        return self.video_session_persistence.flush_async(callback)

    def _resolved_ffmpeg_files(self) -> dict[str, Path]:
        bundle = self._component_resolver.resolve("ffmpeg")
        return {path.name.casefold(): path for path in bundle.files}

    def refresh_component_paths(self, component_id: str) -> None:
        """Make a newly installed FFmpeg bundle available without restarting."""
        if component_id != "ffmpeg" or not self._manages_service_tools:
            return
        bundle_files = self._resolved_ffmpeg_files()
        self.service.ffmpeg_path = bundle_files.get("ffmpeg.exe")
        self.service.ffprobe_path = bundle_files.get("ffprobe.exe")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 12, 24, 12)
        root.setSpacing(10)
        self._record_pane_collapsed = False
        self._record_drawer_open = False
        self._record_pane_width = PANE_DEFAULT_WIDTH

        # 页头只有标题；窄窗口放不下稿件与投稿队列并排时，再加「稿件 / 投稿队列」切换。
        heading = QWidget(self)
        heading_layout = QHBoxLayout(heading)
        heading_layout.setContentsMargins(0, 0, 0, 0)
        heading_layout.setSpacing(12)
        title = QLabel("视频投稿")
        title.setObjectName("videoSubmissionTitle")
        apply_page_title_style(title)
        heading_layout.addWidget(title, 0, Qt.AlignLeft | Qt.AlignVCenter)
        self.view_navigation = Pivot(self)
        self.view_navigation.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.view_navigation.addItem("edit", "稿件")
        self.view_navigation.addItem("queue", "投稿队列 · 0")
        for item in self.view_navigation.items.values():
            item_font = QFont(item.font())
            item_font.setPixelSize(12)
            item.setFont(item_font)
        heading_layout.addWidget(self.view_navigation, 0, Qt.AlignVCenter)
        heading_layout.addStretch(1)
        root.addWidget(heading)

        # 稿件记录选择器是记录切换的唯一数据源，业务逻辑与测试都通过它工作；
        # 它不进布局，左侧稿件列表镜像它的条目（见 `_sync_record_list`）。
        self._build_archive_selector()

        scroll = QScrollArea()
        scroll.setObjectName("videoSubmissionScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        content = QWidget()
        content.setObjectName("videoSubmissionScrollContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(PAGE_SECTION_SPACING)
        # 账号与投稿分区卡、模板与标签组都不进本页布局：它们是可复用配置，归
        # 「设置 → 在线视频与投稿」下的对应栏显示。对象仍由本页构造并持有（信号、
        # 状态标签都挂在本页上），设置页用 `take_account_card()` /
        # `take_templates_form()` 把它们接过去；没人来接时就留在本页里隐藏着。
        self.account_card = self._build_account_card()
        self.account_card.setParent(self)
        self.account_card.hide()
        self.templates_form = VideoSubmissionTemplates(self)
        self.templates_form.hide()

        # 表面里的区块不再套卡片：标题 + 分隔线分区，只保留一层前景表面。
        self.main_column = QWidget(content)
        main_layout = QVBoxLayout(self.main_column)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(PAGE_SECTION_SPACING)
        self.source_form = VideoSourceForm(self.main_column, framed=False)
        self.archive_card = self._build_archive_card()
        media_card, media_layout = self._card("视频与字幕", framed=False)
        self.media_section = self.archive_form.take_media_section()
        media_layout.addWidget(self.media_section)
        self.media_card = media_card
        main_layout.addWidget(self.media_card)
        main_layout.addWidget(Divider())
        main_layout.addWidget(self.source_form)
        main_layout.addWidget(Divider())
        main_layout.addWidget(self.archive_card)
        layout.addWidget(self.main_column)
        layout.addStretch(1)
        scroll.setWidget(content)
        self.scroll_area = scroll

        self._active_view = "edit"
        self._content_side_by_side = True
        self._content_sizes = [PANE_DEFAULT_WIDTH * 3, QUEUE_PANE_DEFAULT_WIDTH]
        root.addWidget(self._build_workspace(), 1)
        self.view_navigation.currentItemChanged.connect(self._show_view)
        self.show_view("edit")
        self._update_operations_layout(self.operations_card.width())
        self._validation_target_index = 0
        self.archive_form.video_path_edit.textChanged.connect(
            self._refresh_video_summary
        )
        self.source_form.title_edit.textChanged.connect(self._refresh_video_summary)
        self.archive_form.title_edit.textChanged.connect(self._refresh_video_summary)
        self._refresh_video_summary()
        self.archive_form.validation_changed.connect(self._update_validation_summary)
        self.archive_form._refresh_validation()

    def take_account_card(self) -> QWidget:
        """交出账号卡，供设置页挂进自己的分栏。"""
        card = self.account_card
        card.setParent(None)
        return card

    def take_templates_form(self) -> VideoSubmissionTemplates:
        """交出模板与标签组表单，供设置页挂进自己的分栏。"""
        form = self.templates_form
        form.setParent(None)
        return form

    @staticmethod
    def _card(title: str, *, framed: bool = True) -> tuple[QWidget, QVBoxLayout]:
        """区块外壳：``framed`` 为假时是透明区块（表面内用），否则是独立卡片。"""
        if not framed:
            section = QWidget()
            section_layout = QVBoxLayout(section)
            section_layout.setContentsMargins(0, 0, 0, 0)
            section_layout.setSpacing(TOOLBAR_SPACING)
            heading = QLabel(title)
            heading.setStyleSheet("font-size: 13px; font-weight: 600;")
            section_layout.addWidget(heading)
            return section, section_layout
        card = SimpleCardWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(*PANEL_CONTENT_MARGINS)
        card_layout.setSpacing(TOOLBAR_SPACING)
        heading = QLabel(title)
        heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        card_layout.addWidget(heading)
        return card, card_layout

    # ------------------------------------------------------------------
    # 工作区：左侧稿件列表 + 当前稿件（含底部状态栏）+ 右侧投稿队列，共用一层表面

    def _build_workspace(self) -> QWidget:
        surface = WorkspaceSurface()
        surface.setObjectName("videoSubmissionWorkspaceSurface")
        surface_layout = QVBoxLayout(surface)
        # Keep children inside the painted 1 px outline.
        surface_layout.setContentsMargins(1, 1, 1, 1)
        surface_layout.setSpacing(0)
        self.workspace_surface = surface

        self.record_pane = self._build_record_pane()
        self.content_pane = self._build_content_pane()
        self.queue_card = self._build_queue_card()
        # 稿件与投稿队列并排；宽度不够时由页头切换只显示其中一个。
        content_splitter = QSplitter(Qt.Orientation.Horizontal)
        content_splitter.setObjectName("videoSubmissionContentQueueSplitter")
        content_splitter.setChildrenCollapsible(False)
        content_splitter.setHandleWidth(5)
        content_splitter.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        content_splitter.addWidget(self.content_pane)
        content_splitter.addWidget(self.queue_card)
        content_splitter.setStretchFactor(0, 1)
        content_splitter.setStretchFactor(1, 0)
        content_splitter.setSizes(self._content_sizes)
        content_splitter.installEventFilter(self)
        self.content_splitter = content_splitter

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("videoSubmissionPaneSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)
        splitter.addWidget(self.record_pane)
        splitter.addWidget(content_splitter)
        # 拖动只改左窗格宽度；窗口缩放把增减的宽度全部交给稿件内容。
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([PANE_DEFAULT_WIDTH, PANE_DEFAULT_WIDTH * 4])
        splitter.splitterMoved.connect(self._remember_record_pane_width)
        self.record_splitter = splitter
        surface.set_file_pane(self.record_pane)
        surface_layout.addWidget(splitter, 1)
        self._build_record_drawer(surface)
        surface.installEventFilter(self)
        self._refresh_archive_profile_selector()
        return surface

    def _build_record_pane(self) -> QWidget:
        pane = SubmissionRecordList()
        pane.setMinimumWidth(PANE_MIN_WIDTH)
        pane.setMaximumWidth(PANE_MAX_WIDTH)
        self.record_list = pane
        hint = self.archive_selector_hint.text()
        pane.list_widget.setToolTip(hint)
        pane.title_label.setToolTip(hint)
        pane.add_footer_widget(self.remove_archive_profile_button)
        pane.recordActivated.connect(self._on_record_list_activated)
        return pane

    def _build_content_pane(self) -> QWidget:
        pane = QWidget()
        pane.setObjectName("videoSubmissionContentPane")
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.video_summary_card = self._build_video_summary_card()
        layout.addWidget(self.video_summary_card)
        layout.addWidget(Divider())
        layout.addWidget(self.scroll_area, 1)
        layout.addWidget(Divider())
        self.operations_card = self._build_current_operations_card()
        self.operations_card.setObjectName("videoSubmissionCommandBar")
        self.operations_card.installEventFilter(self)
        layout.addWidget(self.operations_card)
        return pane

    def _build_video_summary_card(self) -> QWidget:
        """内容头：当前稿件标题（15/600），下一行是视频文件状态与另一个标题。"""
        header = QWidget()
        header.setObjectName("videoSubmissionContentHeader")
        layout = QVBoxLayout(header)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(TOOLBAR_SPACING)
        # 窄窗口时左窗格收起，这个按钮打开稿件抽屉。
        self.btn_toggle_record_pane = TransparentPushButton("稿件（0）")
        self.btn_toggle_record_pane.setObjectName("videoSubmissionRecordPaneToggle")
        self.btn_toggle_record_pane.setToolTip("显示稿件列表")
        self.btn_toggle_record_pane.clicked.connect(lambda *_: self.toggle_record_drawer())
        self.btn_toggle_record_pane.hide()
        title_row.addWidget(self.btn_toggle_record_pane, 0, Qt.AlignVCenter)
        self.video_summary_path_label = ElidingLabel("未命名稿件")
        self.video_summary_path_label.setObjectName("videoSubmissionVideoTitle")
        self.video_summary_path_label.setAccessibleName("当前稿件")
        title_font = QFont(self.video_summary_path_label.font())
        title_font.setPixelSize(DOCUMENT_TITLE_PIXEL_SIZE)
        title_font.setWeight(QFont.DemiBold)
        self.video_summary_path_label.setFont(title_font)
        title_row.addWidget(self.video_summary_path_label, 1)
        layout.addLayout(title_row)
        titles_row = QHBoxLayout()
        titles_row.setContentsMargins(0, 0, 0, 0)
        titles_row.setSpacing(16)
        self.video_summary_source_title_label = ElidingLabel("未选择视频文件")
        self.video_summary_submission_title_label = ElidingLabel("稿件标题：未填写")
        for label in (
            self.video_summary_source_title_label,
            self.video_summary_submission_title_label,
        ):
            label.setProperty("muted", True)
            font = QFont(label.font())
            font.setPixelSize(12)
            label.setFont(font)
            titles_row.addWidget(label, 1)
        layout.addLayout(titles_row)
        return header

    def _on_record_list_activated(self, record_id: str) -> None:
        index = self.archive_selector.findData(record_id)
        if index >= 0 and index != self.archive_selector.currentIndex():
            # 走原来的 `_on_archive_profile_selected`，切换逻辑只有一份。
            self.archive_selector.setCurrentIndex(index)
        self.close_record_drawer()

    def _sync_record_list(self) -> None:
        """按隐藏的稿件选择器重建左侧列表；不改选择器，也不发切换信号。"""
        record_list = getattr(self, "record_list", None)
        if record_list is None:
            return
        selector = self.archive_selector
        entries = []
        for index in range(selector.count()):
            record_id = selector.itemData(index)
            if not isinstance(record_id, str):
                continue
            label = selector.itemText(index)
            subtitle = ""
            for prefix, kind in (("草稿 · ", "草稿"), ("失败任务 · ", "失败任务")):
                if label.startswith(prefix):
                    label = label[len(prefix):]
                    subtitle = kind
                    break
            else:
                record = self.session.get(record_id)
                if record is not None:
                    video_path = record.upload_selection.video_path
                    subtitle = Path(video_path).name if video_path else ""
            entries.append((record_id, label, subtitle))
        record_list.set_entries(entries)
        current = selector.itemData(selector.currentIndex()) if selector.currentIndex() >= 0 else None
        record_list.set_current(current if isinstance(current, str) else None)
        record_list.set_list_enabled(selector.isEnabled())
        self.btn_toggle_record_pane.setText(f"稿件（{record_list.count()}）")

    # ------------------------------------------------------------------
    # 稿件 / 投稿队列：宽时并排，窄时由页头切换（行为与在线视频页相同）

    def _show_view(self, route: str) -> None:
        self._active_view = "queue" if route == "queue" else "edit"
        if self._active_view != "edit":
            self.close_record_drawer(animated=False)
        self._apply_content_visibility()

    def show_view(self, route: str) -> None:
        self._show_view(route)
        self.view_navigation.setCurrentItem(self._active_view)

    def current_view(self) -> str:
        if self._content_side_by_side:
            focused = self.window().focusWidget()
            if focused is not None and self.queue_card.isAncestorOf(focused):
                return "queue"
            if focused is not None and self.content_pane.isAncestorOf(focused):
                return "edit"
        return self._active_view

    def is_queue_side_by_side(self) -> bool:
        return self._content_side_by_side

    def _apply_content_visibility(self) -> None:
        for route, widget in (("edit", self.content_pane), ("queue", self.queue_card)):
            visible = self._content_side_by_side or route == self._active_view
            policy = QSizePolicy.Preferred if visible else QSizePolicy.Ignored
            widget.setSizePolicy(policy, policy)
            widget.setVisible(visible)
        self.view_navigation.setVisible(not self._content_side_by_side)

    def _update_content_mode(self, width: int) -> None:
        side_by_side = width >= CONTENT_QUEUE_SIDE_BY_SIDE_WIDTH
        if side_by_side == self._content_side_by_side:
            return
        if self._content_side_by_side:
            self._content_sizes = self.content_splitter.sizes()
            focused = self.window().focusWidget()
            if focused is not None:
                if self.queue_card.isAncestorOf(focused):
                    self._active_view = "queue"
                elif self.content_pane.isAncestorOf(focused):
                    self._active_view = "edit"
        self._content_side_by_side = side_by_side
        self._apply_content_visibility()
        self.view_navigation.setCurrentItem(self._active_view)
        if side_by_side:
            self.content_splitter.setSizes(self._content_sizes)

    # ------------------------------------------------------------------
    # 窄窗口：左窗格收进覆盖抽屉（行为与翻译页相同）

    def _build_record_drawer(self, surface: QWidget) -> None:
        drawer = PaneDrawer(surface, accessible_name="稿件")
        drawer.setObjectName("videoSubmissionRecordDrawer")
        drawer.hide()
        self.record_drawer = drawer
        drawer.closeRequested.connect(self.close_record_drawer)
        self._record_drawer_animation = QPropertyAnimation(drawer, b"pos", self)
        self._record_drawer_animation.setDuration(self._DRAWER_DURATION_MS)
        self._record_drawer_animation.setEasingCurve(QEasingCurve.OutCubic)
        self._record_drawer_animation.finished.connect(self._record_drawer_animation_finished)

    def is_record_pane_collapsed(self) -> bool:
        return self._record_pane_collapsed

    def is_record_drawer_open(self) -> bool:
        return self._record_drawer_open

    def _remember_record_pane_width(self, *_args) -> None:
        self._record_pane_width = self.record_splitter.sizes()[0]

    def _update_record_pane_mode(self, surface_width: int) -> None:
        collapsed = surface_width < COMPACT_CONTENT_WIDTH
        if collapsed == self._record_pane_collapsed:
            if self._record_drawer_open:
                self.record_drawer.setGeometry(self._record_drawer_geometry())
            return
        pane = self.record_pane
        if collapsed:
            # 不在这里记宽度：窗口变窄时分割器可能已把左窗格挤到最小，
            # 只有用户拖动（splitterMoved）才改变要恢复的宽度。
            self._record_pane_collapsed = True
            self.workspace_surface.set_file_pane(None)
            self.record_drawer.set_pane(pane)
        else:
            focus_in_pane = pane.isAncestorOf(self.window().focusWidget())
            self.close_record_drawer(animated=False)
            self._record_pane_collapsed = False
            self.record_splitter.insertWidget(0, pane)
            pane.show()
            # 先让表面按新宽度排好子控件，再把左窗格原来的宽度交还给它。
            self.workspace_surface.layout().activate()
            splitter = self.record_splitter
            rest = splitter.width() - splitter.handleWidth() - self._record_pane_width
            splitter.setSizes([self._record_pane_width, max(1, rest)])
            self.workspace_surface.set_file_pane(pane)
            if focus_in_pane:
                self.record_list.list_widget.setFocus(Qt.OtherFocusReason)
        self.btn_toggle_record_pane.setVisible(collapsed)

    def _record_drawer_geometry(self) -> QRect:
        body = self.record_splitter.geometry()
        width = max(PANE_MIN_WIDTH, min(PANE_DEFAULT_WIDTH, body.width() - 48))
        return QRect(body.x(), body.y(), width, body.height())

    def toggle_record_drawer(self) -> None:
        if self._record_drawer_open:
            self.close_record_drawer()
        else:
            self.open_record_drawer()

    def open_record_drawer(self) -> None:
        if not self._record_pane_collapsed or self._record_drawer_open:
            return
        self._record_drawer_open = True
        drawer = self.record_drawer
        end = self._record_drawer_geometry()
        drawer.setGeometry(end)
        drawer.show()
        drawer.raise_()
        self._slide_record_drawer(QPoint(end.x() - end.width(), end.y()), end.topLeft())
        self.content_pane.installEventFilter(self)
        self.record_list.list_widget.setFocus(Qt.OtherFocusReason)

    def close_record_drawer(self, *, animated: bool = True) -> None:
        if not self._record_drawer_open:
            return
        self._record_drawer_open = False
        self.content_pane.removeEventFilter(self)
        drawer = self.record_drawer
        # 焦点在抽屉内时，先交还给切换按钮再收起。
        if drawer.isAncestorOf(self.window().focusWidget()):
            self.btn_toggle_record_pane.setFocus(Qt.OtherFocusReason)
        start = drawer.pos()
        end = QPoint(self.record_splitter.x() - drawer.width(), start.y())
        if animated:
            self._slide_record_drawer(start, end)
        else:
            self._record_drawer_animation.stop()
            drawer.hide()

    def _slide_record_drawer(self, start: QPoint, end: QPoint) -> None:
        animation = self._record_drawer_animation
        animation.stop()
        # 减少动态效果开启时直接放到终点。
        if motion_reduced(self) or not self.isVisible():
            self.record_drawer.move(end)
            self._record_drawer_animation_finished()
            return
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.start()

    def _record_drawer_animation_finished(self) -> None:
        if not self._record_drawer_open:
            self.record_drawer.hide()

    def _refresh_video_summary(self, *_args) -> None:
        if not hasattr(self, "video_summary_path_label"):
            return
        # 内容头标题是当前稿件：稿件标题，没有就用原标题。副行第一项是视频
        # 文件状态，第二项补上标题没显示出来的那个标题。只改显示，不改表单。
        path = self.archive_form.video_path_edit.text().strip()
        source_title = self.source_form.title_edit.text().strip()
        submission_title = self.archive_form.title_edit.text().strip()
        heading = submission_title or source_title or "未命名稿件"
        self.video_summary_path_label.setText(heading)
        self.video_summary_path_label.setToolTip(heading)
        self.video_summary_source_title_label.setText(
            f"视频：{Path(path).name}" if path else "未选择视频文件"
        )
        self.video_summary_source_title_label.setToolTip(path)
        if submission_title:
            other = f"原标题：{source_title or '未填写'}"
            other_tip = source_title
        else:
            other = "稿件标题：未填写"
            other_tip = ""
        self.video_summary_submission_title_label.setText(other)
        self.video_summary_submission_title_label.setToolTip(other_tip)

    def _update_operations_layout(self, card_width: int) -> None:
        layout = getattr(self, "_operations_submit_layout", None)
        action_group = getattr(self, "_operations_action_group", None)
        if layout is None or action_group is None:
            return
        margins = self.operations_card.layout().contentsMargins()
        available = max(0, card_width - margins.left() - margins.right())
        natural = (
            self.validation_summary_label.sizeHint().width()
            + action_group.minimumSizeHint().width()
            + layout.spacing()
        )
        direction = (
            QBoxLayout.LeftToRight
            if available >= natural
            else QBoxLayout.TopToBottom
        )
        if layout.direction() != direction:
            layout.setDirection(direction)
            layout.invalidate()

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Resize:
            if watched is getattr(self, "content_splitter", None):
                self._update_content_mode(event.size().width())
            elif watched is getattr(self, "operations_card", None):
                self._update_operations_layout(event.size().width())
            elif watched is getattr(self, "workspace_surface", None):
                self._update_record_pane_mode(event.size().width())
        elif event.type() == QEvent.EnabledChange:
            # 提交校验期间选择器会被单独禁用；左侧列表跟着它。
            if watched is getattr(self, "archive_selector", None):
                record_list = getattr(self, "record_list", None)
                if record_list is not None:
                    record_list.set_list_enabled(watched.isEnabled())
        elif (event.type() == QEvent.MouseButtonPress
              and watched is getattr(self, "content_pane", None)
              and self._record_drawer_open):
            self.close_record_drawer()
        return super().eventFilter(watched, event)

    def _build_account_card(self) -> QWidget:
        card, layout = self._card("B站账号")
        status_row = QHBoxLayout()
        status_row.addWidget(QLabel("账号状态："))
        self.account_status_label = QLabel("尚未检查")
        self.account_status_label.setObjectName("biliAccountStatusLabel")
        self.account_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.account_status_label.setWordWrap(True)
        self.account_status_label.setProperty("muted", True)
        status_row.addWidget(self.account_status_label, 1)
        layout.addLayout(status_row)

        actions = QWidget(card)
        action_policy = actions.sizePolicy()
        action_policy.setHeightForWidth(True)
        actions.setSizePolicy(action_policy)
        action_row = ResponsiveFlowLayout(actions, horizontal_spacing=8, vertical_spacing=6)
        action_row.setContentsMargins(0, 0, 0, 0)
        self.browser_combo = ComboBox()
        self.browser_combo.setObjectName("biliBrowserCombo")
        for browser in SUPPORTED_BROWSERS:
            self.browser_combo.addItem(browser, userData=browser)
        action_row.addWidget(self.browser_combo)
        self.browser_import_button = PushButton("从浏览器导入")
        self.browser_import_button.setObjectName("biliBrowserImportButton")
        self.browser_import_button.clicked.connect(self.import_from_browser)
        action_row.addWidget(self.browser_import_button)
        self.cookie_file_import_button = PushButton("导入 cookies.txt")
        self.cookie_file_import_button.setObjectName("biliCookieFileImportButton")
        self.cookie_file_import_button.clicked.connect(self.import_cookie_file)
        action_row.addWidget(self.cookie_file_import_button)
        self.login_test_button = PushButton("测试登录")
        self.login_test_button.setObjectName("biliLoginTestButton")
        self.login_test_button.clicked.connect(self.test_login)
        action_row.addWidget(self.login_test_button)
        layout.addWidget(actions)

        category_row = QHBoxLayout()
        self.category_status_label = QLabel("使用内置分区列表")
        self.category_status_label.setToolTip("刷新后改用当前账号可用的投稿分区。")
        self.category_status_label.setObjectName("biliCategoryStatusLabel")
        self.category_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.category_status_label.setWordWrap(True)
        self.category_status_label.setProperty("muted", True)
        category_row.addWidget(self.category_status_label, 1)
        self.category_refresh_button = PushButton("刷新投稿分区")
        self.category_refresh_button.setObjectName("biliCategoryRefreshButton")
        self.category_refresh_button.clicked.connect(self.refresh_categories)
        category_row.addWidget(self.category_refresh_button)
        layout.addLayout(category_row)
        return card

    def _build_archive_card(self) -> QWidget:
        card, layout = self._card("稿件信息", framed=False)
        heading = layout.itemAt(0).widget()
        layout.removeWidget(heading)
        heading_row = QHBoxLayout()
        heading_row.setContentsMargins(0, 0, 0, 0)
        heading_row.setSpacing(TOOLBAR_SPACING)
        heading_row.addWidget(heading, 1)
        # 模板与标签组在设置里维护；这里只给一个直达入口。
        self.template_settings_button = PushButton("模板与标签组设置")
        self.template_settings_button.setObjectName("videoSubmissionTemplateSettingsButton")
        self.template_settings_button.setToolTip("打开「设置 → 投稿模板与标签组」")
        self.template_settings_button.clicked.connect(
            lambda *_: self.template_settings_requested.emit()
        )
        heading_row.addWidget(self.template_settings_button, 0, Qt.AlignRight | Qt.AlignVCenter)
        layout.insertLayout(0, heading_row)
        self.archive_form = BiliArchiveForm(self.settings)
        self.form = self.archive_form
        self.archive_form.subtitle_list.refresh_requested.connect(self.refresh_subtitles)
        form_layout = self.archive_form.layout()
        if form_layout is not None:
            form_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.archive_form)

        # 常驻只留一行；接口性质、责任与字幕接口的完整说明在工具提示里。
        notice = QLabel(INTERFACE_NOTICE_SHORT)
        notice.setObjectName("biliInterfaceNoticeLabel")
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setWordWrap(True)
        notice.setProperty("muted", True)
        notice.setToolTip(INTERFACE_NOTICE)
        layout.addWidget(notice)

        self.reapply_title_button = PushButton("用模板覆盖标题")
        self.reapply_title_button.setObjectName("videoSubmissionReapplyTitleButton")
        self.reapply_title_button.clicked.connect(
            lambda: self._reapply_final_fields(("title",))
        )
        self.reapply_title_button.setToolTip("按当前来源资料与模板重新生成，覆盖手工编辑的稿件标题")
        self.reapply_description_button = PushButton("用模板覆盖简介")
        self.reapply_description_button.setObjectName(
            "videoSubmissionReapplyDescriptionButton"
        )
        self.reapply_description_button.clicked.connect(
            lambda: self._reapply_final_fields(("description",))
        )
        self.reapply_description_button.setToolTip("按当前来源资料与模板重新生成，覆盖手工编辑的稿件简介")
        self.archive_form.title_actions_layout.addWidget(self.reapply_title_button)
        self.archive_form.description_actions_layout.addWidget(
            self.reapply_description_button, 0, Qt.AlignRight
        )

        return card

    def _build_current_operations_card(self) -> QWidget:
        # 页面自己的状态栏：表面底部的透明一栏，上沿由调用处加分隔线。
        card = QWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(6)
        submit_row = QBoxLayout(QBoxLayout.LeftToRight)
        submit_row.setSpacing(TOOLBAR_SPACING)
        self.submit_status_label = QLabel("就绪")
        self.submit_status_label.setObjectName("biliSubmitStatusLabel")
        self.submit_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.submit_status_label.setWordWrap(True)
        self.submit_status_label.setProperty("muted", True)
        layout.addWidget(self.submit_status_label)
        self.validation_summary_label = QLabel("")
        self.validation_summary_label.setProperty("muted", True)
        self.validation_summary_label.setWordWrap(True)
        submit_row.addWidget(self.validation_summary_label, 1)
        action_group = QWidget(card)
        action_layout = QHBoxLayout(action_group)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(TOOLBAR_SPACING)
        action_layout.addStretch(1)
        self.locate_issue_button = PushButton("查看问题")
        self.locate_issue_button.clicked.connect(self._focus_next_validation_issue)
        action_layout.addWidget(self.locate_issue_button)
        self.save_draft_button = PushButton("保存草稿")
        self.save_draft_button.setObjectName("biliSaveDraftButton")
        self.save_draft_button.clicked.connect(self.save_draft)
        action_layout.addWidget(self.save_draft_button)
        self.submit_button = PrimaryPushButton("加入投稿队列")
        apply_primary_button_style(self.submit_button)
        self.submit_button.setObjectName("biliSubmitButton")
        self.submit_button.clicked.connect(self.submit_current)
        action_layout.addWidget(self.submit_button)
        submit_row.addWidget(action_group)
        self._operations_submit_layout = submit_row
        self._operations_action_group = action_group
        layout.addLayout(submit_row)
        return card

    def _update_validation_summary(self, result) -> None:
        count = len(result.errors)
        self.validation_summary_label.setText(
            f"{count} 项待修正" if count else "信息校验通过，入队前检查本地文件"
        )
        self.locate_issue_button.setVisible(count > 0)
        self.locate_issue_button.setToolTip("依次跳转到需要修正的字段")
        self._validation_target_index = 0

    def _focus_next_validation_issue(self) -> None:
        targets = self.archive_form.validation_targets()
        if not targets:
            return
        target = targets[self._validation_target_index % len(targets)]
        self._validation_target_index += 1
        self.scroll_area.ensureWidgetVisible(target, 12, 36)
        target.setFocus(Qt.OtherFocusReason)

    def _build_archive_selector(self) -> None:
        # 选择器与提示都不进布局：前者是左侧稿件列表的数据源，后者的文字
        # 作为稿件列表的工具提示。两个对象保留，现有逻辑与测试继续通过它们工作。
        self.archive_selector = ResponsiveComboBox(self)
        self.archive_selector.setObjectName("videoSubmissionRecordSelector")
        self.archive_selector.setPlaceholderText("手工填写或选择一份投稿信息")
        self.archive_selector.currentIndexChanged.connect(
            self._on_archive_profile_selected
        )
        self.archive_selector.hide()
        self.archive_selector.installEventFilter(self)
        self.remove_archive_profile_button = PushButton("移除当前资料")
        self.remove_archive_profile_button.setObjectName(
            "biliArchiveProfileRemoveButton"
        )
        self.remove_archive_profile_button.clicked.connect(
            self.remove_current_archive_profile
        )
        self.archive_selector_hint = QLabel(RECORD_HINT, self)
        self.archive_selector_hint.setObjectName("videoSubmissionRecordHintLabel")
        self.archive_selector_hint.setWordWrap(True)
        self.archive_selector_hint.setProperty("muted", True)
        self.archive_selector_hint.hide()

    def _build_queue_card(self) -> QWidget:
        """右侧投稿队列：标题与摘要一栏 + 任务行列表，与稿件内容共用工作区表面。"""
        pane = QWidget()
        pane.setObjectName("videoSubmissionQueuePane")
        pane.setMinimumWidth(QUEUE_PANE_MIN_WIDTH)
        pane.setMaximumWidth(QUEUE_PANE_MAX_WIDTH)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        summary = QWidget(pane)
        summary_layout = QVBoxLayout(summary)
        summary_layout.setContentsMargins(12, 10, 12, 8)
        summary_layout.setSpacing(4)
        heading_row = QHBoxLayout()
        heading_row.setContentsMargins(0, 0, 0, 0)
        heading_row.setSpacing(6)
        self.queue_title_label = QLabel("投稿队列", summary)
        self.queue_title_label.setObjectName("videoSubmissionQueueTitle")
        title_font = QFont(self.queue_title_label.font())
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.DemiBold)
        self.queue_title_label.setFont(title_font)
        heading_row.addWidget(self.queue_title_label)
        self.queue_count_label = QLabel("0", summary)
        self.queue_count_label.setObjectName("videoSubmissionQueueCount")
        self.queue_count_label.setProperty("muted", True)
        heading_row.addWidget(self.queue_count_label)
        heading_row.addStretch(1)
        self.clear_finished_button = PushButton("清除已结束")
        self.clear_finished_button.setObjectName("biliQueueClearButton")
        self.clear_finished_button.clicked.connect(self.clear_finished)
        heading_row.addWidget(self.clear_finished_button, 0, Qt.AlignRight | Qt.AlignVCenter)
        summary_layout.addLayout(heading_row)
        self.queue_summary_label = QLabel("暂无投稿任务")
        self.queue_summary_label.setObjectName("biliQueueSummaryLabel")
        self.queue_summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.queue_summary_label.setWordWrap(True)
        self.queue_summary_label.setProperty("muted", True)
        summary_layout.addWidget(self.queue_summary_label)
        layout.addWidget(summary)
        layout.addWidget(Divider())

        queue_scroll = QScrollArea(pane)
        queue_scroll.setObjectName("biliQueueScrollArea")
        queue_scroll.setWidgetResizable(True)
        queue_scroll.setFrameShape(QFrame.Shape.NoFrame)
        queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        queue_content = QWidget()
        queue_content.setObjectName("biliQueueScrollContent")
        content_layout = QVBoxLayout(queue_content)
        content_layout.setContentsMargins(12, 12, 12, 12)
        content_layout.setSpacing(0)
        self.queue_container = QWidget()
        self.queue_container.setObjectName("biliQueueContainer")
        self.task_container = QVBoxLayout(self.queue_container)
        self.task_container.setContentsMargins(0, 0, 0, 0)
        self.task_container.setSpacing(8)
        content_layout.addWidget(self.queue_container)
        self.empty_queue_label = QLabel("暂无投稿任务")
        self.empty_queue_label.setObjectName("biliQueueEmptyLabel")
        self.empty_queue_label.setProperty("muted", True)
        self.empty_queue_label.setWordWrap(True)
        self.empty_queue_label.setAlignment(Qt.AlignCenter)
        content_layout.addWidget(self.empty_queue_label, 1)
        content_layout.addStretch(0)
        queue_scroll.setWidget(queue_content)
        self.queue_scroll = queue_scroll
        layout.addWidget(queue_scroll, 1)
        return pane

    def _connect_queue(self) -> None:
        connections = (
            ("task_added", self._on_task_added),
            ("task_updated", self._on_task_updated),
            ("task_failed", self._on_task_failed),
            ("task_removed", self._on_task_removed),
        )
        for name, handler in connections:
            signal = getattr(self.queue, name, None)
            if signal is not None:
                signal.connect(handler)

    def _load_existing_rows(self) -> None:
        tasks = getattr(self.queue, "tasks", None)
        if callable(tasks):
            for task in tasks():
                self._add_task_row(task)
        self._refresh_queue_summary()

    def set_seed(
        self,
        video_path: str = "",
        title: str = "",
        desc: str = "",
        source: str = "",
        download_root: str = "",
        target_lang: str = "",
        source_lang: str = "",
        tag_groups=None,
        submission_tags: Iterable[str] | None = None,
        tid: int | None = None,
        suppress_auto_recommendations: bool = False,
        video_form_preview_tags: Iterable[str] | None = None,
        video_form_preview_tid: int | None = None,
    ) -> None:
        """Compatibility entry point that updates the unified session record."""
        if self._submission_busy:
            self.submit_status_label.setText("正在校验待投稿文件，请稍候再切换稿件。")
            return
        self._save_current_archive_profile()
        if tag_groups is not None:
            self.set_tag_groups(tag_groups)
        if source.strip() or video_path.strip():
            metadata = VideoMetadata(
                key=source.strip() or video_path.strip(),
                title=title,
                description=desc,
                source_url=source.strip(),
                media_path=video_path.strip(),
                origin="online" if source.strip() else "embedded",
                download_root=download_root.strip(),
            )
            record = self.session.ingest_metadata(
                metadata,
                default_archive_meta=self._source_archive_defaults(
                    source_url=source.strip()
                ),
            )
            self.session.select(record.record_id)
        else:
            record = self.session.current or self.session.create_manual(
                archive_meta=ArchiveMeta(title=title, desc=desc),
                upload_selection=UploadSelection(video_path=""),
            )
            self.session.update_source_edits(
                record.record_id,
                {
                    "title": title,
                    "url": "",
                    "description": desc,
                },
                manual=False,
            )
        self.session.set_media_context(
            record.record_id,
            source_language=source_lang,
            target_language=target_lang,
            search_root=download_root or (
                str(Path(video_path).parent) if video_path else ""
            ),
        )
        derived_title = title.strip()
        derived_description = desc
        if derived_title:
            self.session.update_derived_text(record.record_id, "title", derived_title)
        if derived_description:
            self.session.update_derived_text(
                record.record_id, "description", derived_description
            )
        self._automatic_recommendations_suppressed = bool(
            suppress_auto_recommendations
        )
        self._apply_auto_recommendation_options()
        self._recommendations.reset_context()
        self._recommendation_record_id = record.record_id
        self._restore_archive_profile(
            record.record_id,
            suppress_auto_recommendations=suppress_auto_recommendations,
            force_media_discovery=True,
        )
        has_preview = (
            video_form_preview_tags is not None or video_form_preview_tid is not None
        )
        if has_preview:
            self.archive_form.set_recommendation_candidates(
                video_form_preview_tags or (), video_form_preview_tid
            )
        elif submission_tags is not None and record.archive_meta.tags != tuple(submission_tags):
            self.archive_form.tags_edit.setText(format_tag_text(submission_tags))
        if tid is not None and not has_preview:
            self.archive_form.set_tid(tid)
        self._save_current_archive_profile()
        self._refresh_archive_profile_selector()

    def set_language_provider(
        self, provider: Callable[[], tuple[str, str]] | None
    ) -> tuple[str, str]:
        """Store the application's source/target language provider."""
        self._language_provider = provider
        return self._provided_languages()

    def set_knowledge_options_provider(
        self, provider: Callable[[], Mapping[str, object]] | None
    ) -> None:
        """Store the provider used to freeze glossary and term options per request."""
        self._knowledge_options_provider = provider or (lambda: {})

    def _provided_languages(self) -> tuple[str, str]:
        if self._language_provider is None:
            return "", ""
        try:
            source, target = self._language_provider()
        except Exception:
            return "", ""
        return str(source or ""), str(target or "")

    def _source_archive_defaults(self, *, source_url: str = "") -> ArchiveMeta:
        copyright_value = int(self.settings.default_copyright)
        return ArchiveMeta(
            title="",
            tid=int(self.settings.default_tid),
            copyright=copyright_value,
            source=(
                str(self.settings.default_source or source_url or "").strip()
                if copyright_value == 2
                else ""
            ),
        )

    def _copy_all_source_values(self) -> Mapping[str, object]:
        record = self.session.current
        source_values = (
            self._source_mapping(record.source)
            if record is not None
            else self.source_form.source_values()
        )
        rendered = self.templates_form.render_for(source_values)
        candidates = self.archive_form.candidate_snapshot()
        meta = self.archive_form.archive_meta()
        category_names = dict(self.archive_form.recommendation_categories())
        candidate_category = candidates.category_name or (
            category_names.get(candidates.category_tid, "")
            if candidates.category_tid is not None
            else ""
        )
        candidate_tags = format_tag_text(
            tuple(
                tag
                for group in candidates.tag_groups
                for tag in group.tags
            )
            + tuple(candidates.tags)
        )
        return {
            "tag_preview": candidate_tags,
            "category_preview": candidate_category,
            "title_preview": rendered.title_preview,
            "description_preview": rendered.description_preview,
            "final_title": meta.title,
            "final_description": meta.desc,
            "final_category": category_names.get(meta.tid, f"TID {meta.tid}"),
            "final_tags": format_tag_text(meta.tags),
        }

    @staticmethod
    def _sync_form_snapshot_with_record(record: SubmissionRecord) -> None:
        snapshot = getattr(record, "form_snapshot", None)
        if isinstance(snapshot, ArchiveFormSessionSnapshot):
            record.form_snapshot = replace(
                snapshot,
                meta=record.archive_meta,
                selection=record.upload_selection,
            )

    def record_metadata(self, metadata: VideoMetadata, *, discover_media: bool = True,
                        request_missing_titles: bool = True, activate: bool = False) -> SubmissionRecord | None:
        """Merge parsed metadata into the session without stealing an active record."""
        if self._submission_busy and discover_media and request_missing_titles:
            self._deferred_metadata.append(metadata)
            return
        self._save_current_archive_profile()
        existing = (
            self.session.find_by_url(metadata.source_url)
            if metadata.source_url
            else self.session.find_by_path(metadata.media_path or metadata.key)
        )
        previous_media_path = (
            existing.metadata.media_path
            if existing is not None and existing.metadata is not None
            else ""
        )
        prior_sources = {
            item.record_id: self._source_mapping(item.source)
            for item in self.session.records
        }
        record = self.session.ingest_metadata(
            metadata,
            default_archive_meta=(
                self._source_archive_defaults(source_url=metadata.source_url)
                if existing is None
                else None
            ),
        )
        if not request_missing_titles:
            self._passive_record_ids.add(record.record_id)
        else:
            self._passive_record_ids.discard(record.record_id)
        self.session.fill_archive_source_if_missing(
            record.record_id,
            str(self.settings.default_source or metadata.source_url or ""),
        )
        self._sync_form_snapshot_with_record(record)
        previous_source = prior_sources.get(record.record_id)
        if previous_source is not None and previous_source != self._source_mapping(record.source):
            self.session.invalidate_recommendation_context(record.record_id)
        if discover_media and metadata.media_path and metadata.media_path != previous_media_path:
            record.media_scan_pending = True
        source_language, target_language = self._provided_languages()
        self.session.set_media_context(
            record.record_id,
            source_language=record.source_language or source_language,
            target_language=record.target_language or target_language,
        )
        if metadata.download_root and not record.search_root:
            self.session.set_media_context(
                record.record_id, search_root=metadata.download_root
            )
        if activate:
            self.session.select(record.record_id)
        if self.session.current_record_id == record.record_id:
            self._restore_archive_profile(record.record_id, suppress_auto_recommendations=not request_missing_titles, discover_media=discover_media)
            self._apply_derived_fields(record.record_id)
        self._refresh_archive_profile_selector()
        if discover_media and metadata.media_path:
            self._launch_media_discovery(
                record.record_id,
                metadata.media_path,
                record.search_root or metadata.download_root or str(Path(metadata.media_path).parent),
            )
        if request_missing_titles:
            self.missing_titles_detected.emit()
        self._mark_video_session_dirty()
        return record

    def record_local_source(self, media_path: str, *, search_root: str = "") -> SubmissionRecord:
        """Register a verified local path without starting automatic work."""
        self._save_current_archive_profile()
        existing = self.session.find_by_path(media_path)
        record = self.session.ensure_local_source(
            media_path,
            search_root=search_root,
            select_if_empty=True,
            default_archive_meta=self._source_archive_defaults() if existing is None else None,
        )
        self._passive_record_ids.add(record.record_id)
        self.session.fill_archive_source_if_missing(
            record.record_id, str(self.settings.default_source or "")
        )
        self._sync_form_snapshot_with_record(record)
        source_language, target_language = self._provided_languages()
        self.session.set_media_context(
            record.record_id,
            source_language=record.source_language or source_language,
            target_language=record.target_language or target_language,
        )
        if self.session.current_record_id == record.record_id:
            self._restore_archive_profile(
                record.record_id, suppress_auto_recommendations=True, discover_media=False
            )
            self._apply_derived_fields(record.record_id)
        self._refresh_archive_profile_selector()
        self._mark_video_session_dirty()
        return record

    def relocate_media(self, moved_paths: Mapping[str, str]) -> None:
        """Update only explicit path mappings in the unified session."""
        if not moved_paths:
            return
        if self._submission_busy:
            self._deferred_media_moves.append(
                {str(old): str(new) for old, new in moved_paths.items()}
            )
            self.submit_status_label.setText(
                "正在校验待投稿文件，请稍后再更新媒体路径。"
            )
            return
        self._save_current_archive_profile()
        changed = self.session.relocate_media(moved_paths)
        for record_id in changed:
            record = self.session.get(record_id)
            snapshot = getattr(record, "form_snapshot", None) if record else None
            if record is not None and isinstance(
                snapshot, ArchiveFormSessionSnapshot
            ):
                moved_lookup = {
                    normalize_path_alias(old): str(new)
                    for old, new in moved_paths.items()
                    if old and new
                }
                seeded_paths = tuple(
                    sorted(
                        {
                            os.path.normcase(
                                moved_lookup.get(normalize_path_alias(path), path)
                            )
                            for path in snapshot.seeded_subtitle_paths
                            if path
                        }
                    )
                )
                record.form_snapshot = replace(
                    snapshot,
                    meta=record.archive_meta,
                    selection=record.upload_selection,
                    seeded_subtitle_paths=seeded_paths,
                )
            if record is not None:
                record.media_scan_pending = True
        current = self.session.current
        if current is not None and current.record_id in changed:
            self._restore_archive_profile(current.record_id)

        self._mark_video_session_dirty()

    def apply_video_form_settings(self, data: Mapping[str, object] | None) -> None:
        """Load the existing reusable title/description and tag-group settings."""
        self.templates_form.apply_settings(data)

    def serialize_video_form_settings(self) -> dict[str, object]:
        """Persist reusable templates and tag groups only."""
        return self.templates_form.serialize_settings()

    @staticmethod
    def _source_mapping(source: SourceEdits) -> dict[str, str]:
        return {
            "title": source.title,
            "url": source.url,
            "translated_title": source.translated_title,
            "uploader": source.uploader,
            "handle": source.handle,
            "description": source.description,
        }

    def _form_has_user_content(self) -> bool:
        meta = self.archive_form.archive_meta()
        selection = self.archive_form.selection()
        default_source = str(getattr(self.settings, "default_source", "") or "").strip()
        return bool(
            meta.title
            or meta.tags
            or (meta.source and meta.source.strip() != default_source)
            or meta.desc.strip()
            or meta.dynamic.strip()
            or meta.cover_path
            or selection.video_path
            or selection.subtitles
            or any(value.strip() for value in self.source_form.source_values().values())
        )

    def _ensure_current_record(self) -> SubmissionRecord | None:
        record = self.session.current
        if record is not None:
            return record
        if not self._form_has_user_content():
            return None
        source, target = self._provided_languages()
        record = self.session.create_manual(
            archive_meta=self.archive_form.archive_meta(),
            upload_selection=self.archive_form.selection(),
            select=True,
        )
        self._recommendation_record_id = record.record_id
        self.session.set_media_context(
            record.record_id,
            source_language=source,
            target_language=target,
            search_root=(
                str(Path(record.upload_selection.video_path).parent)
                if record.upload_selection.video_path
                else ""
            ),
        )
        if record.upload_selection.video_path:
            self.session.begin_media_scan(record.record_id)
        self._refresh_archive_profile_selector()
        return record

    @traced("bili_upload.capture_current_form")
    def _capture_current_form(self) -> None:
        if self._form_restoring:
            return
        record = self._ensure_current_record()
        if record is None:
            return
        previous_snapshot = getattr(record, "form_snapshot", None)
        previous_candidates = (
            previous_snapshot.candidates
            if isinstance(previous_snapshot, ArchiveFormSessionSnapshot)
            else None
        )
        current_candidates = self.archive_form.candidate_snapshot()
        if (
            current_candidates.category_manually_edited
            and (
                previous_candidates is None
                or not previous_candidates.category_manually_edited
                or (
                    previous_candidates.category_tid,
                    previous_candidates.category_name,
                )
                != (current_candidates.category_tid, current_candidates.category_name)
            )
        ) or (
            current_candidates.tags_manually_edited
            and (
                previous_candidates is None
                or not previous_candidates.tags_manually_edited
                or (
                    previous_candidates.tag_groups,
                    previous_candidates.tags,
                )
                != (current_candidates.tag_groups, current_candidates.tags)
            )
        ):
            self.session.invalidate_recommendation_context(record.record_id)
        snapshot = self.archive_form.session_snapshot()
        self.session.update_submission_snapshot(
            record.record_id,
            snapshot.meta,
            snapshot.selection,
        )
        recommendation_context = self._recommendations.snapshot_context()
        recommendation_form = recommendation_context.get("form")
        if isinstance(recommendation_form, dict):
            candidates = ArchiveRecommendationSnapshot(
                category_tid=recommendation_form.get("category_tid"),
                category_name=str(recommendation_form.get("category_name", "") or ""),
                category_state=str(recommendation_form.get("category_state", "idle")),
                category_manually_edited=bool(
                    recommendation_form.get("category_manually_edited", False)
                ),
                tag_groups=tuple(recommendation_form.get("tag_groups", ()) or ()),
                tags=tuple(recommendation_form.get("tags", ()) or ()),
                tag_state=str(recommendation_form.get("tag_state", "idle")),
                tags_manually_edited=bool(
                    recommendation_form.get("tags_manually_edited", False)
                ),
            )
            snapshot = replace(snapshot, candidates=candidates)
        record.form_snapshot = snapshot
        record.recommendation_context = recommendation_context
        self._refresh_archive_profile_selector()
        self._mark_video_session_dirty()

    def _on_recommendation_context_changed(self) -> None:
        if self._form_restoring or self._submission_busy:
            return
        self._capture_current_form()

    def _on_archive_form_changed(self) -> None:
        if self._form_restoring:
            return
        self._capture_current_form()

    def _on_video_path_changed(self, path: str) -> None:
        if self._form_restoring or self._submission_busy:
            return
        record = self._ensure_current_record()
        if record is None:
            return
        search_root = str(Path(path).parent) if path.strip() else ""
        source_language, target_language = self._provided_languages()
        self.session.set_media_context(
            record.record_id,
            source_language=record.source_language or source_language,
            target_language=record.target_language or target_language,
            search_root=search_root,
        )
        self.archive_form.set_subtitle_discovery_languages(
            target_lang=record.target_language,
            source_lang=record.source_language,
        )
        self.session.update_submission_snapshot(
            record.record_id,
            self.archive_form.archive_meta(),
            self.archive_form.selection(),
            manual_selection_fields=("video_path",),
        )
        self._capture_current_form()
        if path.strip():
            self._launch_media_discovery(record.record_id, path.strip(), search_root)
        else:
            record.media_scan_pending = False
            self.session.invalidate_media_scan(record.record_id)

    def _on_final_text_edited(self, field: str, value: str) -> None:
        if self._form_restoring:
            return
        record = self._ensure_current_record()
        if record is None:
            return
        self._passive_record_ids.discard(record.record_id)
        self.session.edit_final_text(record.record_id, field, value)
        self.session.invalidate_recommendation_context(record.record_id)
        self._capture_current_form()
        # Candidate requests use only the final title and description.  A user
        # edit is one input change, so let the controller's single debounce own it.
        if field in FINAL_TEXT_FIELDS:
            self._automatic_recommendations_suppressed = False
            self._apply_auto_recommendation_options()
            self._check_automatic_recommendations(
                delay_ms=BiliRecommendationController.INPUT_DEBOUNCE_MS
            )

    def _on_archive_source_edited(self, value: str) -> None:
        if self._form_restoring:
            return
        record = self._ensure_current_record()
        if record is None:
            return
        self._passive_record_ids.discard(record.record_id)
        self.session.edit_archive_source(record.record_id, value)
        self._capture_current_form()

    @traced("bili_upload.on_source_changed")
    def _on_source_changed(self, field: str, value: str) -> None:
        if self._form_restoring:
            return
        record = self._ensure_current_record()
        if record is None:
            return
        self._passive_record_ids.discard(record.record_id)
        if field == "translated_title" and self._language_provider is not None:
            self.session.set_media_context(
                record.record_id, target_language=self._provided_languages()[1]
            )
        self.session.update_source_edits(
            record.record_id, {field: value}, manual=True
        )
        self._apply_derived_fields(record.record_id)
        self._automatic_recommendations_suppressed = False
        self._apply_auto_recommendation_options()
        self.session.invalidate_recommendation_context(record.record_id)
        self._recommendations.invalidate_content()
        self._check_automatic_recommendations(
            delay_ms=BiliRecommendationController.INPUT_DEBOUNCE_MS
        )

        self._mark_video_session_dirty()

    def _on_templates_changed(self) -> None:
        self._template_revision += 1
        if not hasattr(self, "_recommendations"):
            return
        for record in self.session.records:
            self.session.invalidate_recommendation_context(record.record_id)
            self._apply_derived_fields(
                record.record_id,
                update_form=record.record_id == self.session.current_record_id,
            )
        if self.session.current is None:
            self.templates_form.render_for({})
        self._check_automatic_recommendations(
            delay_ms=BiliRecommendationController.INPUT_DEBOUNCE_MS
        )

        self._mark_video_session_dirty()

    def _on_tag_groups_changed(self, groups: object) -> None:
        self._tag_group_revision += 1
        if not hasattr(self, "_recommendations"):
            return
        for record in self.session.records:
            self.session.invalidate_recommendation_context(record.record_id)
        current = self.session.current
        if current is not None:
            self._set_record_tag_groups(current)
            self._capture_current_form()
        else:
            self._set_archive_tag_groups(
                self.templates_form.rendered_tag_groups_for({})
            )
        self._check_automatic_recommendations(
            delay_ms=BiliRecommendationController.INPUT_DEBOUNCE_MS
        )
        self.tag_groups_changed.emit(tuple(groups or ()))

        self._mark_video_session_dirty()

    def _set_record_tag_groups(self, record: SubmissionRecord) -> None:
        self._set_archive_tag_groups(
            self.templates_form.rendered_tag_groups_for(
                self._source_mapping(record.source)
            )
        )

    def _set_archive_tag_groups(self, groups: Iterable[object]) -> None:
        self.archive_form.set_tag_groups(groups)
        if groups:
            tip = "标签组在「设置 → 投稿模板与标签组」中维护。"
        else:
            tip = "请在「设置 → 投稿模板与标签组」中创建标签组。"
        self.archive_form.tag_group_combo.setToolTip(tip)
        self.archive_form.tag_group_apply_button.setToolTip(tip)

    def _apply_derived_fields(
        self, record_id: str, *, update_form: bool = True
    ) -> None:
        record = self.session.get(record_id)
        if record is None:
            return
        source_values = self._source_mapping(record.source)
        result = self.templates_form.render_result_for(source_values)
        self.session.update_derived_text(record_id, "title", result.title)
        self.session.update_derived_text(
            record_id, "description", result.description
        )
        form_snapshot = getattr(record, "form_snapshot", None)
        if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
            record.form_snapshot = replace(
                form_snapshot,
                meta=record.archive_meta,
                selection=record.upload_selection,
            )
        if record_id != self.session.current_record_id or not update_form:
            return
        self._form_restoring = True
        try:
            self.archive_form.update_derived_text(
                record.archive_meta.title, record.archive_meta.desc
            )
            self._set_record_tag_groups(record)
            self.templates_form.render_for(source_values)
        finally:
            self._form_restoring = False
        self._recommendations.refresh_view()
        self._capture_current_form()
        self._refresh_video_summary()

    def _reapply_final_fields(self, fields: Iterable[str]) -> None:
        record = self._ensure_current_record()
        if record is None:
            return
        result = self.templates_form.render_result_for(self._source_mapping(record.source))
        values = {"title": result.title, "description": result.description}
        record = self.session.reapply_fields(
            record.record_id, fields, derived_values=values
        )
        self._apply_derived_fields(record.record_id)

    def _clear_current_record_view(self) -> None:
        self._form_restoring = True
        try:
            self.source_form.load_source({})
            tid = self.archive_form.archive_meta().tid
            self.archive_form.restore_submission(
                ArchiveMeta(
                    title="",
                    tid=tid,
                    copyright=self.settings.default_copyright,
                    source=self.settings.default_source,
                ),
                UploadSelection(video_path=""),
            )
            self.archive_form.clear_recommendations()
            self._set_archive_tag_groups(())
            self.templates_form.render_for({})
        finally:
            self._form_restoring = False
        self._refresh_video_summary()

    def set_tag_groups(self, groups: Iterable[object]) -> None:
        """Compatibility setter for existing callers; definitions stay global."""
        self.templates_form.apply_settings({"tag_groups": tuple(groups or ())})

    def set_recommendation_automatic_options(
        self, *, category: bool, tags: bool
    ) -> None:
        self._recommendation_options_revision += 1
        self._auto_recommendation_options = {
            "category": bool(category),
            "tags": bool(tags),
        }
        self._apply_auto_recommendation_options()

    def set_recommendation_prompt_compact(self, enabled: bool) -> None:
        self._compact_recommendation_prompt = bool(enabled)

    def on_api_config_changed(self, config: APIConfig | None = None) -> None:
        self._api_context_revision += 1
        if config is not None:
            self._api_config = config
        self._capture_current_form()
        self._check_automatic_recommendations(delay_ms=0)

    def _on_category_catalog_changed(self) -> None:
        self._category_revision += 1
        self._capture_current_form()

    def _show_recommendation_error(self, message: str) -> None:
        InfoBar.error(
            title="错误",
            content=message,
            parent=self.window() if isinstance(self.window(), QWidget) else self,
            duration=5000,
        )

    def _request_current_title_translation(self) -> None:
        record = self.session.current
        if record is None:
            return
        self._start_title_request(record.record_id, automatic=False)

    def request_missing_titles(self) -> None:
        for record in self.session.records:
            if (
                record.record_id not in self._passive_record_ids
                and record.source.title.strip()
                and not record.source.translated_title.strip()
            ):
                self._start_title_request(record.record_id, automatic=True)

    def _start_title_request(self, record_id: str, *, automatic: bool) -> None:
        self._start_submission_request(
            record_id,
            automatic=automatic,
            include_title=True,
            include_category=bool(
                automatic and self._auto_recommendation_options["category"]
            ),
            include_tags=bool(
                automatic and self._auto_recommendation_options["tags"]
            ),
        )

    def request_automatic_submissions(self, *, delay_ms: int = 0) -> None:
        """Enable passive scheduling after the main window startup/API gates."""
        self._automatic_submission_ready = True
        self._schedule_automatic_submissions(delay_ms)

    def _schedule_automatic_submissions(self, delay_ms: int = 0) -> None:
        if (
            self._window_is_closing()
            or not self._automatic_submission_ready
            or self._automatic_recommendations_suppressed
            or self._form_restoring
            or self._submission_busy
            or self._shutdown_complete
        ):
            return
        self._automatic_submission_timer.start(max(0, int(delay_ms)))

    def _automatic_candidate_snapshot(
        self, record: SubmissionRecord
    ) -> ArchiveRecommendationSnapshot:
        if record.record_id == self.session.current_record_id:
            return self.archive_form.candidate_snapshot()
        form_snapshot = getattr(record, "form_snapshot", None)
        if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
            return form_snapshot.candidates
        context = getattr(record, "recommendation_context", None)
        form = context.get("form") if isinstance(context, dict) else None
        if isinstance(form, dict):
            return ArchiveRecommendationSnapshot(
                category_tid=form.get("category_tid"),
                category_name=str(form.get("category_name", "") or ""),
                category_state=str(form.get("category_state", "idle")),
                category_manually_edited=bool(
                    form.get("category_manually_edited", False)
                ),
                tag_groups=tuple(form.get("tag_groups", ()) or ()),
                tags=tuple(form.get("tags", ()) or ()),
                tag_state=str(form.get("tag_state", "idle")),
                tags_manually_edited=bool(
                    form.get("tags_manually_edited", False)
                ),
            )
        return ArchiveRecommendationSnapshot()

    def _start_automatic_submissions(self) -> None:
        if (
            self._window_is_closing()
            or not self._automatic_submission_ready
            or self._automatic_recommendations_suppressed
            or self._form_restoring
            or self._submission_busy
            or self._shutdown_complete
        ):
            return
        config = self._api_config
        is_ready = getattr(config, "is_ready", None)
        if config is None or not callable(is_ready) or not is_ready():
            return
        if self.session.current is not None:
            self._capture_current_form()
        settled = {"success", "empty", "failed", "cancelled", "expired"}
        for record in self.session.records:
            record_id = record.record_id
            if record_id in self._passive_record_ids:
                continue
            if record_id in self._pending_title_records:
                continue
            if (
                record_id == self.session.current_record_id
                and self._recommendations.has_active_requests()
            ):
                continue
            attempt_key = (record_id, record.generation)
            attempted = self._automatic_submission_attempts.get(attempt_key, set())
            candidates = self._automatic_candidate_snapshot(record)
            include_title = bool(
                record.source.title.strip()
                and not record.source.translated_title.strip()
                and "title" not in attempted
            )
            include_category = bool(
                self._auto_recommendation_options["category"]
                and candidates.category_state not in settled
                and not candidates.category_manually_edited
                and "category" not in attempted
            )
            include_tags = bool(
                self._auto_recommendation_options["tags"]
                and candidates.tag_state not in settled
                and not candidates.tags_manually_edited
                and "tags" not in attempted
            )
            if not (include_title or include_category or include_tags):
                continue
            self._start_submission_request(
                record_id,
                automatic=True,
                include_title=include_title,
                include_category=include_category,
                include_tags=include_tags,
                passive=True,
            )

    def _start_submission_request(
        self,
        record_id: str,
        *,
        automatic: bool,
        include_title: bool,
        include_category: bool,
        include_tags: bool,
        passive: bool = False,
    ) -> bool:
        record = self.session.get(record_id)
        if (
            (automatic and self._window_is_closing())
            or record is None
            or record_id in self._pending_title_records
            or self._submission_busy
            or not (include_title or include_category or include_tags)
            or (include_title and not record.source.title.strip())
            or (
                not include_title
                and not record.archive_meta.title.strip()
            )
        ):
            return False
        if passive:
            config_ready = getattr(self._api_config, "is_ready", None)
            if not callable(config_ready) or not config_ready():
                return False
        if self.session.current_record_id == record_id:
            self._save_current_archive_profile()
            record = self.session.get(record_id)
            if record is None:
                return False
        source_language, target_language = self._provided_languages()
        if include_title:
            self.session.set_media_context(
                record_id,
                source_language=source_language,
                target_language=target_language,
            )
            record = self.session.get(record_id)
            if record is None:
                return False
        token = self.session.begin_request(record_id)
        self._next_title_request += 1
        request_key = f"{self._TITLE_REQUEST_PREFIX}{self._next_title_request}"
        tag_group_definitions = tuple(self.templates_form.tag_groups())
        render_values = self._source_mapping(record.source)
        if include_title:
            render_values["translated_title"] = "${TRtitle}"
        else:
            render_values["translated_title"] = record.archive_meta.title
        groups = self.templates_form.rendered_tag_groups_for(render_values)
        categories = tuple(
            CategoryCandidate(tid, name)
            for tid, name in self.archive_form.recommendation_categories()
        )
        rendered = self.templates_form.render_result_for(render_values)
        request_title = (
            record.source.title if include_title else record.archive_meta.title
        )
        request_description = (
            rendered.description if include_title else record.archive_meta.desc
        )
        self._title_request_snapshots[request_key] = {
            "token": token,
            "record_id": record_id,
            "generation": record.generation,
            "languages": (source_language, target_language),
            "source": self._source_mapping(record.source),
            "template_revision": self._template_revision,
            "tag_group_revision": self._tag_group_revision,
            "category_revision": self._category_revision,
            "api_context_revision": self._api_context_revision,
            "recommendation_options_revision": self._recommendation_options_revision,
            "compact_prompt": self._compact_recommendation_prompt,
            "description_template": self.templates_form.description_template_edit.toPlainText(),
            "title": request_title,
            "description": request_description,
            "automatic": bool(automatic),
            "passive_automatic": bool(passive),
            "include_title": bool(include_title),
            "include_category": bool(include_category),
            "include_tags": bool(include_tags),
            "schedule_recommendations_after_release": False,
            "tag_group_definitions": tag_group_definitions,
            "groups": tuple(
                TagGroupCandidate(index, group.name, group.tags)
                for index, group in enumerate(groups)
            ),
            "categories": categories,
        }
        if automatic:
            self._automatic_title_requests.add(request_key)
        self._pending_title_records.add(record_id)
        self._recommendations.refresh_view()
        if automatic:
            attempt_key = (record_id, record.generation)
            attempted = self._automatic_submission_attempts.setdefault(
                attempt_key, set()
            )
            if include_title:
                attempted.add("title")
            if include_category:
                attempted.add("category")
            if include_tags:
                attempted.add("tags")
        self._refresh_translate_button()
        self.translate_title_requested.emit(request_key, request_title)
        return True

    def is_automatic_title_request(self, key: str) -> bool:
        return key in self._automatic_title_requests

    def is_title_request_cancelled(self, key: str) -> bool:
        snapshot = self._title_request_snapshots.get(key)
        return bool(snapshot is not None and snapshot.get("cancelled"))

    def submission_recommendation_request(self, key: str) -> dict[str, object] | None:
        snapshot = self._title_request_snapshots.get(key)
        if snapshot is None:
            return None
        source = snapshot["source"]
        return {
            "title": snapshot["title"],
            "description": snapshot["description"],
            "categories": snapshot["categories"],
            "groups": snapshot["groups"],
            "tag_groups": snapshot["tag_group_definitions"],
            "source_title": source.get("title", ""),
            "description_source": source.get("description", ""),
            "translated_title": source.get("translated_title", ""),
            "url": source.get("url", ""),
            "uploader": source.get("uploader", ""),
            "description_template_snapshot": snapshot["description_template"],
            "record_id": snapshot["record_id"],
            "generation": snapshot["generation"],
            "source_lang": snapshot["languages"][0],
            "target_lang": snapshot["languages"][1],
            "include_title": bool(snapshot.get("include_title", True)),
            "include_category": bool(snapshot.get("include_category", False)),
            "include_tags": bool(snapshot.get("include_tags", False)),
            "compact_prompt": bool(snapshot["compact_prompt"]),
        }

    def set_title_request_pending(self, key: str, pending: bool = True) -> None:
        snapshot = self._title_request_snapshots.get(key)
        if snapshot is None:
            return
        record_id = str(snapshot["record_id"])
        if pending:
            self._pending_title_records.add(record_id)
        else:
            if key not in self._title_worker_keys:
                self._release_title_request(key)
                return
        self._refresh_translate_button()

    def title_request_worker_started(self, key: str) -> bool:
        """Keep the same-record gate until the real title worker has finished."""
        if key not in self._title_request_snapshots:
            return False
        self._title_worker_keys.add(key)
        snapshot = self._title_request_snapshots[key]
        self._pending_title_records.add(str(snapshot["record_id"]))
        self._refresh_translate_button()
        return True

    def title_request_worker_finished(self, key: str) -> None:
        self._title_worker_keys.discard(key)
        self._release_title_request(key)

    def _release_title_request(
        self, key: str, *, schedule_recommendations: bool = True
    ) -> None:
        snapshot = self._title_request_snapshots.pop(key, None)
        self._automatic_title_requests.discard(key)
        if snapshot is None:
            return
        record_id = str(snapshot["record_id"])
        still_running = any(
            live_key in self._title_worker_keys
            and str(live_snapshot.get("record_id")) == record_id
            for live_key, live_snapshot in self._title_request_snapshots.items()
        )
        if not still_running:
            self._pending_title_records.discard(record_id)
        self._refresh_translate_button()
        self._recommendations.refresh_view()
        if schedule_recommendations:
            self._check_automatic_recommendations(delay_ms=0)

    def _complete_title_request_result(self, key: str) -> None:
        snapshot = self._title_request_snapshots.get(key)
        if snapshot is None:
            return
        self._automatic_title_requests.discard(key)
        if key in self._title_worker_keys:
            snapshot["result_applied"] = True
            self._refresh_translate_button()
        else:
            self._release_title_request(key, schedule_recommendations=False)

    def cancel_title_request(
        self,
        key: str,
        *,
        schedule_recommendations: bool = True,
        candidate_state: str | None = None,
        retryable: bool = False,
    ) -> None:
        snapshot = self._title_request_snapshots.get(key)
        self._automatic_title_requests.discard(key)
        if snapshot is None:
            return
        if candidate_state is not None and not bool(snapshot.get("cancelled")):
            self._set_passive_candidate_state(snapshot, candidate_state)
        if retryable and bool(snapshot.get("passive_automatic", False)):
            attempt_key = (
                str(snapshot.get("record_id", "")),
                int(snapshot.get("generation", -1)),
            )
            attempted = self._automatic_submission_attempts.get(attempt_key)
            if attempted is not None:
                for field, included_key in (
                    ("title", "include_title"),
                    ("category", "include_category"),
                    ("tags", "include_tags"),
                ):
                    if bool(snapshot.get(included_key, False)):
                        attempted.discard(field)
                if not attempted:
                    self._automatic_submission_attempts.pop(attempt_key, None)
        snapshot["cancelled"] = True
        self.title_request_cancelled.emit(key)
        if key in self._title_worker_keys:
            self._refresh_translate_button()
            return
        self._release_title_request(key, schedule_recommendations=schedule_recommendations)

    def _set_passive_candidate_state(
        self, snapshot: Mapping[str, object], state: str
    ) -> None:
        if not bool(snapshot.get("passive_automatic", False)):
            return
        record_id = str(snapshot.get("record_id", ""))
        record = self.session.get(record_id)
        if record is None or record.generation != snapshot.get("generation"):
            return
        form_snapshot = getattr(record, "form_snapshot", None)
        candidates = (
            form_snapshot.candidates
            if isinstance(form_snapshot, ArchiveFormSessionSnapshot)
            else self._automatic_candidate_snapshot(record)
        )
        include_category = bool(snapshot.get("include_category", False))
        include_tags = bool(snapshot.get("include_tags", False))
        next_candidates = replace(
            candidates,
            category_state=(
                state
                if include_category and not candidates.category_manually_edited
                else candidates.category_state
            ),
            tag_state=(
                state
                if include_tags and not candidates.tags_manually_edited
                else candidates.tag_state
            ),
        )
        if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
            record.form_snapshot = replace(
                form_snapshot, candidates=next_candidates
            )
        context = getattr(record, "recommendation_context", None)
        context = dict(context) if isinstance(context, dict) else {}
        form = context.get("form")
        form = dict(form) if isinstance(form, dict) else {}
        states = context.get("states")
        states = dict(states) if isinstance(states, dict) else {}
        signatures = context.get("signatures")
        signatures = dict(signatures) if isinstance(signatures, dict) else {}
        render_values = self._source_mapping(record.source)
        render_values["translated_title"] = record.archive_meta.title
        context_signature = self._recommendations.context_signature_for(
            title=record.archive_meta.title,
            description=record.archive_meta.desc,
            categories=self.archive_form.recommendation_categories(),
            groups=self.templates_form.rendered_tag_groups_for(render_values),
            context_revision=record.recommendation_revision,
        )
        for kind, included, manual_key, state_key in (
            (
                "category",
                include_category,
                "category_manually_edited",
                "category_state",
            ),
            (
                "tags",
                include_tags,
                "tags_manually_edited",
                "tag_state",
            ),
        ):
            if not included:
                continue
            manually_edited = (
                candidates.category_manually_edited
                if kind == "category"
                else candidates.tags_manually_edited
            )
            if manually_edited:
                continue
            form[manual_key] = False
            form[state_key] = state
            states[kind] = state
            signatures[kind] = context_signature
        form.update(
            {
                "category_tid": next_candidates.category_tid,
                "category_name": next_candidates.category_name,
                "category_state": next_candidates.category_state,
                "category_manually_edited": next_candidates.category_manually_edited,
                "tag_groups": next_candidates.tag_groups,
                "tags": next_candidates.tags,
                "tag_state": next_candidates.tag_state,
                "tags_manually_edited": next_candidates.tags_manually_edited,
            }
        )
        context["form"] = form
        context["states"] = states
        context["signatures"] = signatures
        record.recommendation_context = context
        if record_id == self.session.current_record_id:
            if include_category and not candidates.category_manually_edited:
                self.archive_form.set_category_recommendation_state(
                    state, busy=False
                )
            if include_tags and not candidates.tags_manually_edited:
                self.archive_form.set_tag_recommendation_state(state, busy=False)
            self._recommendations.adopt_external_state(
                category=include_category and not candidates.category_manually_edited,
                tags=include_tags and not candidates.tags_manually_edited,
                state=state,
            )

    def _refresh_translate_button(self) -> None:
        record = self.session.current
        pending = record is not None and record.record_id in self._pending_title_records
        pending_snapshot = next(
            (
                snapshot
                for snapshot in self._title_request_snapshots.values()
                if record is not None
                and str(snapshot.get("record_id", "")) == record.record_id
            ),
            None,
        )
        self.source_form.translate_button.setEnabled(
            bool(record and record.source.title.strip() and not pending and not self._submission_busy)
        )
        self.source_form.translate_button.setText(
            (
                "推荐中…"
                if pending_snapshot is not None
                and not bool(pending_snapshot.get("include_title", True))
                else "翻译中…"
            )
            if pending
            else "翻译标题"
        )

    def _title_result_record(
        self, snapshot: object
    ) -> SubmissionRecord | None:
        if not isinstance(snapshot, dict):
            return None
        token = snapshot.get("token")
        record_id = snapshot.get("record_id")
        if (
            not isinstance(token, RequestToken)
            or not isinstance(record_id, str)
            or token.record_id != record_id
            or bool(snapshot.get("cancelled"))
            or bool(snapshot.get("result_applied"))
        ):
            return None
        record = self.session.get(record_id)
        source = snapshot.get("source")
        include_title = bool(snapshot.get("include_title", True))
        if (
            record is None
            or record.generation != token.generation
            or record.generation != snapshot.get("generation")
            or record.request_revision != token.request_revision
            or not isinstance(source, dict)
            or (
                include_title
                and (
                    record.source.title != source.get("title", "")
                    or record.source.translated_title
                    != source.get("translated_title", "")
                )
            )
            or (
                include_title
                and
                self._language_provider is not None
                and self._provided_languages() != snapshot.get("languages")
            )
        ):
            return None
        return record

    def set_translated_title(self, key: str, title: str) -> bool:
        snapshot = self._title_request_snapshots.get(key)
        if snapshot is None:
            if key.startswith(self._TITLE_REQUEST_PREFIX):
                return False
            record = self.session.get(key)
            if record is None:
                return False
            if self._language_provider is not None:
                self.session.set_media_context(
                    record.record_id, target_language=self._provided_languages()[1]
                )
            self.session.update_source_edits(
                record.record_id, {"translated_title": title}, manual=True
            )
            update_form = self.session.current_record_id == record.record_id
            if update_form:
                self._form_restoring = True
                try:
                    self.source_form.load_source(self._source_mapping(record.source))
                finally:
                    self._form_restoring = False
            self._apply_derived_fields(record.record_id, update_form=update_form)
            self._mark_video_session_dirty()
            return True
        record = self._title_result_record(snapshot)
        if record is None or not bool(snapshot.get("include_title", True)):
            self.cancel_title_request(key)
            return False
        record_id = record.record_id
        self.session.update_source_edits(
            record_id,
            {"translated_title": title},
            manual=(key not in self._automatic_title_requests),
            overwrite_manual=True,
        )
        self._complete_title_request_result(key)
        update_form = self.session.current_record_id == record_id
        if update_form:
            self._form_restoring = True
            try:
                self.source_form.load_source(self._source_mapping(record.source))
            finally:
                self._form_restoring = False
        self._apply_derived_fields(record_id, update_form=update_form)
        self._mark_video_session_dirty()
        return True

    def apply_submission_recommendation(
        self, key: str, result: VideoSubmissionRecommendation
    ) -> bool:
        snapshot = self._title_request_snapshots.get(key)
        if snapshot is None or not isinstance(result, VideoSubmissionRecommendation):
            self.cancel_title_request(key)
            return False
        record = self._title_result_record(snapshot)
        if record is None:
            self.cancel_title_request(key)
            return False
        record_id = record.record_id
        include_title = bool(snapshot.get("include_title", True))
        include_category = bool(snapshot.get("include_category", False))
        include_tags = bool(snapshot.get("include_tags", False))
        if include_title:
            self.session.update_source_edits(
                record_id,
                {"translated_title": result.translated_title},
                manual=(key not in self._automatic_title_requests),
                overwrite_manual=True,
            )
        self.session.set_recommendation(
            record_id,
            RecommendationCandidate(
                "combined",
                {
                    "result": result,
                    "source": dict(snapshot["source"]),
                    "groups": tuple(snapshot["groups"]),
                    "tag_group_definitions": tuple(
                        snapshot["tag_group_definitions"]
                    ),
                },
                source="title_translation",
                input_signature=str(snapshot.get("template_revision", "")),
            ),
        )
        if include_title:
            self._apply_derived_fields(record_id, update_form=False)
        form_snapshot = getattr(record, "form_snapshot", None)
        if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
            candidates = form_snapshot.candidates
        elif self.session.current_record_id == record_id:
            candidates = self.archive_form.candidate_snapshot()
        else:
            candidates = ArchiveRecommendationSnapshot()
        translated_values = dict(snapshot["source"])
        if include_title:
            translated_values["translated_title"] = result.translated_title
        else:
            translated_values["translated_title"] = str(snapshot.get("title", ""))
        translated_groups = self.templates_form.rendered_tag_groups_for(
            translated_values,
            groups=snapshot["tag_group_definitions"],
        )
        selected_groups = tuple(
            TagGroup(
                name=translated_groups[group_id].name,
                tags=translated_groups[group_id].tags,
            )
            for group_id in result.group_ids
            if 0 <= group_id < len(translated_groups)
        )
        next_candidates = replace(
            candidates,
            category_tid=(
                candidates.category_tid
                if candidates.category_manually_edited or not include_category
                else result.tid
            ),
            category_state=(
                candidates.category_state
                if candidates.category_manually_edited or not include_category
                else "success" if result.tid else "empty"
            ),
            tag_groups=(
                candidates.tag_groups
                if candidates.tags_manually_edited or not include_tags
                else selected_groups
            ),
            tags=(
                candidates.tags
                if candidates.tags_manually_edited or not include_tags
                else result.tags
            ),
            tag_state=(
                candidates.tag_state
                if candidates.tags_manually_edited or not include_tags
                else "success" if selected_groups or result.tags else "empty"
            ),
        )
        if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
            record.form_snapshot = replace(
                form_snapshot,
                meta=record.archive_meta,
                selection=record.upload_selection,
                candidates=next_candidates,
            )
        elif self.session.current_record_id == record_id:
            record.form_snapshot = replace(
                self.archive_form.session_snapshot(), candidates=next_candidates
            )
        if self.session.current_record_id == record_id:
            self._form_restoring = True
            try:
                self.source_form.load_source(self._source_mapping(record.source))
                self.archive_form.restore_candidate_snapshot(next_candidates)
            finally:
                self._form_restoring = False
            if include_title:
                self._apply_derived_fields(record_id)
            self._recommendations.adopt_completed_results(
                category=include_category,
                tags=include_tags,
            )
        else:
            candidate_context = {
                "category_tid": next_candidates.category_tid,
                "category_name": next_candidates.category_name,
                "category_state": next_candidates.category_state,
                "category_manually_edited": next_candidates.category_manually_edited,
                "tag_groups": next_candidates.tag_groups,
                "tags": next_candidates.tags,
                "tag_state": next_candidates.tag_state,
                "tags_manually_edited": next_candidates.tags_manually_edited,
            }
            signature = self._recommendations.context_signature_for(
                title=record.archive_meta.title,
                description=record.archive_meta.desc,
                categories=self.archive_form.recommendation_categories(),
                groups=translated_groups,
                context_revision=record.recommendation_revision,
            )
            record.recommendation_context = (
                self._recommendations.completed_context_snapshot(
                    candidate_context,
                    category=include_category,
                    tags=include_tags,
                    signature=signature,
                )
            )
        self._complete_title_request_result(key)
        self._mark_video_session_dirty()
        return True

    def _apply_auto_recommendation_options(self) -> None:
        controller = getattr(self, "_recommendations", None)
        if controller is None:
            return
        enabled = not self._automatic_recommendations_suppressed and not self._submission_busy
        effective = {
            "category": enabled and self._auto_recommendation_options["category"],
            "tags": enabled and self._auto_recommendation_options["tags"],
        }
        if getattr(self, "_applied_auto_recommendation_options", None) == effective:
            return
        self._applied_auto_recommendation_options = effective
        controller.set_automatic_enabled(**effective)

    def _check_automatic_recommendations(self, *, delay_ms: int = 0) -> None:
        self._schedule_automatic_submissions(delay_ms)

    def _external_recommendation_request_state(self) -> dict[str, object]:
        record_id = self.session.current_record_id
        if record_id is None:
            return {"busy": False, "included_kinds": frozenset()}
        included: set[str] = set()
        recommendation_pending = False
        for snapshot in self._title_request_snapshots.values():
            if str(snapshot.get("record_id", "")) != record_id:
                continue
            # A title-only translation does not own the recommendation gate.
            # Cancelled recommendation workers retain it until physical release.
            recommendation_pending = recommendation_pending or bool(
                snapshot.get("include_category") or snapshot.get("include_tags")
            )
            if bool(snapshot.get("cancelled")):
                continue
            if bool(snapshot.get("include_category", False)):
                included.add("category")
            if bool(snapshot.get("include_tags", False)):
                included.add("tags")
        return {
            "busy": recommendation_pending,
            "included_kinds": frozenset(included),
        }

    def _window_is_closing(self) -> bool:
        window = self.window()
        registry = getattr(window, "_translation_tasks", None)
        return bool(
            getattr(window, "_close_requested", False)
            or getattr(registry, "closing", False)
        )

    def _automatic_recommendation_allowed(self) -> bool:
        current = self.session.current
        return bool(
            not self._window_is_closing()
            and not self._shutdown_complete
            and not self._automatic_recommendations_suppressed
            and (current is None or current.record_id not in self._passive_record_ids)
            and not self._form_restoring
            and not self._submission_busy
            and (current is None or current.record_id not in self._pending_title_records)
        )

    def _refresh_archive_profile_selector(self) -> None:
        self._switching_record = True
        self.archive_selector.blockSignals(True)
        items: list[tuple[str, str]] = []
        for record in self.session.records:
            video_path = record.upload_selection.video_path
            # 用原标题识别记录；翻译标题可能随模板或异步翻译变化，不能作为稳定的列表名称。
            title = record.source.title or record.archive_meta.title or record.source.translated_title
            label = title or Path(video_path).name or record.source.url or "未命名稿件"
            if record.draft_id:
                label = f"草稿 · {label}"
            elif record.task_id:
                label = f"失败任务 · {label}"
            items.append((label, record.record_id))
        current_items = [
            (
                self.archive_selector.itemText(index),
                self.archive_selector.itemData(index),
            )
            for index in range(self.archive_selector.count())
        ]
        if current_items != items:
            self.archive_selector.clear()
            for label, record_id in items:
                self.archive_selector.addItem(label, userData=record_id)
        if self.session.current_record_id is not None:
            index = self.archive_selector.findData(self.session.current_record_id)
            self.archive_selector.setCurrentIndex(index)
        else:
            self.archive_selector.setCurrentIndex(-1)
        self.archive_selector.blockSignals(False)
        self._switching_record = False
        has_current = self.session.current is not None
        self.remove_archive_profile_button.setEnabled(
            has_current and not self._submission_busy
        )
        self.archive_selector.setEnabled(not self._submission_busy)
        self._sync_record_list()

    def _save_current_archive_profile(self) -> None:
        self._capture_current_form()

    def _restore_archive_profile(
        self,
        key: str,
        *,
        suppress_auto_recommendations: bool = False,
        discover_media: bool = True,
        force_media_discovery: bool = False,
    ) -> None:
        record = self.session.get(key)
        if record is None:
            return
        discover_media = discover_media and (
            force_media_discovery or key not in self._passive_record_ids
        )
        suppress_auto_recommendations = suppress_auto_recommendations or key in self._passive_record_ids
        had_form_snapshot = isinstance(
            getattr(record, "form_snapshot", None), ArchiveFormSessionSnapshot
        )
        self.session.select(key)
        self._automatic_recommendations_suppressed = bool(
            suppress_auto_recommendations
        )
        self._apply_auto_recommendation_options()
        switching_recommendation_record = self._recommendation_record_id != key
        if switching_recommendation_record:
            self._recommendations.reset_context()
            self._recommendation_record_id = key
        self._form_restoring = True
        try:
            self.source_form.load_source(self._source_mapping(record.source))
            self._set_archive_tag_groups(
                self.templates_form.rendered_tag_groups_for(self._source_mapping(record.source))
            )
            form_snapshot = getattr(record, "form_snapshot", None)
            if isinstance(form_snapshot, ArchiveFormSessionSnapshot):
                form_snapshot = replace(
                    form_snapshot,
                    meta=record.archive_meta,
                    selection=record.upload_selection,
                )
                self.archive_form.restore_session_snapshot(form_snapshot)
            else:
                self.archive_form.restore_submission(
                    record.archive_meta,
                    record.upload_selection,
                    target_lang=record.target_language,
                    source_lang=record.source_language,
                    subtitle_list_manually_edited=bool(record.draft_id or record.task_id),
                    cover_path_manually_edited=bool(record.draft_id or record.task_id),
                )
                if (
                    discover_media
                    and not record.draft_id
                    and not record.task_id
                    and not record.upload_selection.subtitles
                    and record.upload_selection.video_path
                ):
                    self.archive_form.seed_adjacent_subtitles(
                        record.upload_selection.video_path
                    )
                self._restore_combined_candidate(record)
            if record.source_language or record.target_language:
                self.archive_form.set_subtitle_discovery_languages(
                    target_lang=record.target_language,
                    source_lang=record.source_language,
                )
            form_snapshot = self.archive_form.session_snapshot()
            self.session.update_submission_snapshot(
                key, form_snapshot.meta, form_snapshot.selection
            )
            record.form_snapshot = replace(
                form_snapshot,
                meta=record.archive_meta,
                selection=record.upload_selection,
            )
        finally:
            self._form_restoring = False
        recommendation_context = getattr(record, "recommendation_context", None)
        if (
            switching_recommendation_record
            and self._has_completed_recommendation_context(recommendation_context)
        ):
            self._recommendations.restore_context(recommendation_context)
            restored_snapshot = getattr(record, "form_snapshot", None)
            if isinstance(restored_snapshot, ArchiveFormSessionSnapshot):
                record.form_snapshot = replace(
                    restored_snapshot,
                    candidates=self.archive_form.candidate_snapshot(),
                )
        self._recommendations.refresh_view()
        self._refresh_translate_button()
        self._refresh_archive_profile_selector()
        self._apply_derived_fields(key)
        self._check_automatic_recommendations(delay_ms=0)
        if (
            discover_media
            and (
                force_media_discovery
                or not had_form_snapshot
                or record.media_scan_pending
            )
            and record.upload_selection.video_path
        ):
            self._launch_media_discovery(
                key,
                record.upload_selection.video_path,
                record.search_root or str(Path(record.upload_selection.video_path).parent),
            )
        self._refresh_video_summary()

    @staticmethod
    def _has_completed_recommendation_context(snapshot: object) -> bool:
        if not isinstance(snapshot, dict):
            return False
        states = snapshot.get("states")
        signatures = snapshot.get("signatures")
        if not isinstance(states, dict) or not isinstance(signatures, dict):
            return False
        return any(
            state in {"success", "empty", "failed", "expired", "cancelled"}
            and signatures.get(kind) is not None
            for kind, state in states.items()
        )

    def _restore_combined_candidate(self, record: SubmissionRecord) -> None:
        candidate = record.recommendation_candidates.get("combined")
        payload = candidate.value if candidate is not None else None
        if not isinstance(payload, dict):
            return
        result = payload.get("result")
        groups = payload.get("groups", ())
        if not isinstance(result, VideoSubmissionRecommendation):
            return
        current = self.archive_form.candidate_snapshot()
        saved_source = payload.get("source")
        source_values = (
            dict(saved_source)
            if isinstance(saved_source, dict)
            else self._source_mapping(record.source)
        )
        raw_groups = payload.get("tag_group_definitions", ())
        if isinstance(raw_groups, (tuple, list)) and all(
            isinstance(group, TagGroup) for group in raw_groups
        ):
            source_values["translated_title"] = result.translated_title
            rendered_groups = self.templates_form.rendered_tag_groups_for(
                source_values,
                groups=raw_groups,
            )
            selected_groups = tuple(
                TagGroup(
                    name=rendered_groups[group_id].name,
                    tags=rendered_groups[group_id].tags,
                )
                for group_id in result.group_ids
                if 0 <= group_id < len(rendered_groups)
            )
        else:
            selected_groups = tuple(
                TagGroup(name=group.name, tags=group.tags)
                for group in groups
                if isinstance(group, TagGroupCandidate)
                and group.group_id in result.group_ids
            )
        self.archive_form.restore_candidate_snapshot(
            replace(
                current,
                category_tid=(
                    current.category_tid
                    if current.category_manually_edited
                    else result.tid
                ),
                category_state=(
                    current.category_state
                    if current.category_manually_edited
                    else "success" if result.tid else "empty"
                ),
                tag_groups=(
                    current.tag_groups
                    if current.tags_manually_edited
                    else selected_groups
                ),
                tags=(
                    current.tags if current.tags_manually_edited else result.tags
                ),
                tag_state=(
                    current.tag_state
                    if current.tags_manually_edited
                    else "success" if selected_groups or result.tags else "empty"
                ),
            )
        )

    def _on_archive_profile_selected(self, index: int) -> None:
        if self._switching_record or self._submission_busy:
            return
        key = self.archive_selector.itemData(index)
        if not isinstance(key, str) or key == self.session.current_record_id:
            return
        self._save_current_archive_profile()
        self._restore_archive_profile(key, force_media_discovery=True)

        self._mark_video_session_dirty()

    def remove_current_archive_profile(self, *_args) -> None:
        key = self.session.current_record_id
        if key is None or self.session.get(key) is None or self._submission_busy:
            return
        self._save_current_archive_profile()
        self.session.remove(key)
        self._automatic_submission_attempts = {
            attempt_key: attempted
            for attempt_key, attempted in self._automatic_submission_attempts.items()
            if attempt_key[0] != key
        }
        self._automatic_recommendations_suppressed = False
        self._apply_auto_recommendation_options()
        self._refresh_archive_profile_selector()
        next_key = self.session.current_record_id
        if next_key is not None:
            self._restore_archive_profile(next_key)
        else:
            self._recommendations.reset_context()
            self._recommendation_record_id = None
            self._clear_current_record_view()
            self._refresh_translate_button()

        self._mark_video_session_dirty()
        self.video_record_removed.emit(key)

    def _launch_media_discovery(
        self, record_id: str, video_path: str, search_root: str
    ) -> None:
        record = self.session.get(record_id)
        if (
            record is None
            or record_id != self.session.current_record_id
            or not video_path
        ):
            return
        self.session.set_media_context(record_id, search_root=search_root)
        record.media_scan_pending = True
        token = self.session.begin_media_scan(record_id)
        self._launch_function_worker(
            lambda: find_matching_media(video_path, search_root),
            partial(
                self._apply_discovered_media,
                token,
                video_path,
            ),
            partial(self._media_discovery_failed, token, video_path),
            lambda: None,
        )

    def _media_discovery_failed(self, token, video_path: str, _error: object) -> None:
        if (
            self.session.media_scan_is_current(token)
            and self.archive_form.selection().video_path == video_path
        ):
            record = self.session.get(token.record_id)
            if record is not None:
                record.media_scan_pending = False

    def refresh_subtitles(self) -> None:
        """Search the current video's local files again without replacing chosen tracks."""
        subtitle_list = self.archive_form.subtitle_list
        if self._submission_busy:
            subtitle_list.hint_label.setText("正在校验投稿文件，请稍候刷新字幕。")
            return
        video_path = self.archive_form.selection().video_path
        if not video_path:
            subtitle_list.hint_label.setText("请先选择视频，再刷新字幕。")
            return
        record = self.session.current
        if record is None:
            return
        record.media_scan_pending = True
        search_root = record.search_root or str(Path(video_path).parent)
        token = self.session.begin_media_scan(
            record.record_id, channel="subtitle"
        )
        subtitle_list.refresh_button.setEnabled(False)
        subtitle_list.hint_label.setText("正在搜索本地字幕...")
        self._launch_function_worker(
            lambda: find_matching_subtitles(video_path, search_root),
            partial(self._apply_refreshed_subtitles, token, video_path),
            partial(self._subtitle_refresh_failed, token, video_path),
            lambda: subtitle_list.refresh_button.setEnabled(True),
        )

    def _apply_refreshed_subtitles(
        self, token, video_path: str, paths: tuple[str, ...]
    ) -> None:
        if (
            not self.session.media_scan_is_current(token)
            or self.archive_form.selection().video_path != video_path
        ):
            return
        added = self.archive_form.adopt_discovered_subtitles(
            video_path, paths, manual=True
        )
        record = self.session.get(token.record_id)
        if record is not None:
            record.media_scan_pending = False
        self.archive_form.subtitle_list.hint_label.setText(
            f"已补入 {added} 条字幕。"
            if added
            else "没有找到可自动匹配的字幕，可点击“添加字幕”手动选择。"
        )
        self._save_current_archive_profile()

    def _subtitle_refresh_failed(
        self, token, video_path: str, _error: object
    ) -> None:
        if (
            self.session.media_scan_is_current(token)
            and self.archive_form.selection().video_path == video_path
        ):
            record = self.session.get(token.record_id)
            if record is not None:
                record.media_scan_pending = False
            self.archive_form.subtitle_list.hint_label.setText(
                "搜索本地字幕失败，请重试。"
            )

    def _apply_discovered_media(
        self,
        token,
        video_path: str,
        result: object,
    ) -> None:
        if (
            not self.session.media_scan_is_current(token)
            or self.archive_form.selection().video_path != video_path
            or not isinstance(result, MatchedMedia)
        ):
            return
        record = self.session.get(token.record_id)
        if record is not None:
            record.media_scan_pending = False
        notices: list[str] = []
        if result.cover:
            self.archive_form.adopt_discovered_cover(result.cover)
        elif (
            result.cover_ambiguous
            and not self.archive_form.cover_path_edit.text().strip()
            and not self.archive_form.cover_path_manually_edited
        ):
            # 同样有道理的候选有好几个：替用户挑一个就是替他决定投出去的封面。
            notices.append(f"找到 {len(result.covers)} 个同样匹配的封面候选，请手动选择封面。")
        if result.video_ambiguous and self._has_gone_missing(video_path):
            notices.append(
                f"原视频路径已失效，且找到 {len(result.videos)} 个同样匹配的视频候选，"
                "请手动选择视频文件。"
            )
        video_path = self._relocate_missing_video(video_path, result.video)
        self.archive_form.adopt_discovered_subtitles(video_path, result.subtitles)
        if notices:
            self.submit_status_label.setText(" ".join(notices))
        self._save_current_archive_profile()

        self._mark_video_session_dirty()

    def _relocate_missing_video(self, video_path: str, discovered: str) -> str:
        """Point the form at the moved video when the handed-off path is gone.

        打包导出 moves the video into the package directory together with its
        subtitles and cover, but the handoff still carries where the video *was*.
        The form would then refuse to submit over 「视频文件不存在」 while the file
        sits one directory down.  Only a genuinely missing path is replaced -- an
        existing one is the user's, whatever else the walk turned up.
        """
        if not discovered or os.path.normcase(discovered) == os.path.normcase(video_path):
            return video_path
        try:
            if Path(video_path).is_file() or not Path(discovered).is_file():
                return video_path
        except OSError:
            return video_path
        self._form_restoring = True
        try:
            self.archive_form.video_path_edit.setText(discovered)
        finally:
            self._form_restoring = False
        self._capture_current_form()
        return discovered

    def serialize_settings(self) -> dict[str, object]:
        """Persist reusable submission defaults, excluding the current record."""
        return upload_settings_to_mapping(
            replace(self.settings, default_tags=())
        )

    # ------------------------------------------------------------ account IO

    def import_from_browser(self, *_args) -> None:
        """Extract and persist browser cookies outside the GUI thread."""
        if self._account_busy:
            self._set_account_status("账号操作正在进行，请稍候。")
            return
        self._login_verified = False
        browser = self.browser_combo.currentData() or self.browser_combo.currentText()

        def operation() -> object:
            extracted = extract_from_browser(str(browser))
            self.service.credential_store.save_from(
                extracted, source=f"browser:{browser}"
            )
            return None

        self._start_account_operation(
            operation,
            "正在从浏览器导入登录状态...",
            lambda _result: self._set_account_status(
                "已安全保存浏览器登录状态，投稿时会自动测试登录，也可点击“测试登录”立即确认。"
            ),
        )

    def import_cookie_file(self, *_args) -> None:
        """Select a cookies.txt path, then parse and persist it in a worker."""
        if self._account_busy:
            self._set_account_status("账号操作正在进行，请稍候。")
            return
        selected, _selected_filter = FileDialog.getOpenFileName(
            self, "选择 B 站 cookies.txt", "", COOKIE_FILE_FILTER
        )
        if not selected:
            return
        self._login_verified = False

        def operation() -> object:
            self.service.credential_store.save_from(selected, source="cookies.txt")
            return None

        self._start_account_operation(
            operation,
            "正在导入 Cookie 文件...",
            lambda _result: self._set_account_status(
                "已安全保存 Cookie 登录状态，投稿时会自动测试登录，也可点击“测试登录”立即确认。"
            ),
        )

    def test_login(self, *_args) -> None:
        """Check the saved login and render only non-sensitive account fields."""
        if self._account_busy:
            self._set_account_status("账号操作正在进行，请稍候。")
            return
        self._login_verified = False

        self._start_account_operation(
            self.service.check_login,
            "正在测试登录...",
            self._render_verified_account,
        )

    def _render_verified_account(self, result: object) -> str:
        """Show the non-sensitive account fields and mark the login verified."""
        account = result if isinstance(result, Mapping) else {}
        uid = redact_text(str(account.get("uid") or "-"))
        nickname = redact_text(str(account.get("nickname") or "-"))
        level = redact_text(str(account.get("level") if account.get("level") is not None else "-"))
        status = f"登录有效：UID {uid} · 昵称 {nickname} · 等级 {level}"
        self._set_account_status(status)
        self._login_verified = True
        return status

    def _start_account_operation(
        self,
        operation: Callable[[], object],
        pending_text: str,
        completed: Callable[[object], None],
    ) -> None:
        self._account_busy = True
        self._set_account_buttons_enabled(False)
        self._set_account_status(pending_text)
        self._launch_function_worker(
            operation,
            completed,
            lambda error: self._set_account_status(
                self._safe_failure(error, "账号操作失败，请重试。")
            ),
            self._finish_account_operation,
        )

    def _finish_account_operation(self) -> None:
        self._account_busy = False
        self._set_account_buttons_enabled(True)

    def _set_account_buttons_enabled(self, enabled: bool) -> None:
        self.browser_combo.setEnabled(enabled)
        self.browser_import_button.setEnabled(enabled)
        self.cookie_file_import_button.setEnabled(enabled)
        self.login_test_button.setEnabled(enabled)

    def _set_account_status(self, text: str) -> None:
        self.account_status_label.setText(text)

    # ---------------------------------------------------------- categories IO

    def refresh_categories(self, *_args) -> None:
        """Load categories in a worker while preserving manual TID fallback."""
        if self._category_busy:
            self.category_status_label.setText("投稿分区正在刷新，请稍候。")
            return
        self._category_busy = True
        self.category_refresh_button.setEnabled(False)
        self.category_status_label.setText("正在刷新投稿分区...")

        def operation() -> object:
            store = self.service.credential_store
            cookies = store.ensure_usable() if store.exists() else None
            return fetch_archive_categories(self.service.client_factory, cookies)

        self._launch_function_worker(
            operation,
            self._categories_loaded,
            self._categories_failed,
            self._finish_category_refresh,
        )

    def _categories_loaded(self, result: object) -> None:
        categories = tuple(
            self._category_tuple(category)
            for category in result
            if isinstance(category, ArchiveCategory)
        ) if isinstance(result, (tuple, list)) else ()
        if not categories:
            self.category_status_label.setText(
                "未获得可用投稿分区，仍使用内置分区列表。"
            )
            return
        self.archive_form.set_categories(categories)
        self.category_status_label.setText(f"已加载 {len(categories)} 个一级投稿分区。")

    def _categories_failed(self, error: object) -> None:
        current_tid = self.archive_form.archive_meta().tid
        self.archive_form.set_categories(())
        self.archive_form.set_tid(current_tid)
        self.category_status_label.setText(
            self._safe_failure(
                error,
                "投稿分区刷新失败，已回退到内置分区列表。",
            )
        )

    @classmethod
    def _category_tuple(cls, category: ArchiveCategory) -> tuple[object, ...]:
        return (
            category.tid,
            category.name,
            tuple(cls._category_tuple(child) for child in category.children),
        )

    def _finish_category_refresh(self) -> None:
        self._category_busy = False
        self.category_refresh_button.setEnabled(True)

    # ---------------------------------------------------------- worker helper

    def _launch_function_worker(
        self,
        operation: Callable[[], object],
        completed: Callable[[object], None],
        failed: Callable[[object], None],
        released: Callable[[], None],
    ) -> None:
        worker = None
        try:
            worker = self._function_worker_factory(operation, parent=self)
            self._function_workers.add(worker)
            worker.completed.connect(completed)
            worker.failed.connect(failed)
            worker.finished.connect(
                partial(self._function_worker_finished, worker, released)
            )
            worker.start()
        except Exception as error:
            if worker is not None:
                self._function_workers.discard(worker)
                deleter = getattr(worker, "deleteLater", None)
                if callable(deleter):
                    deleter()
            failed(error)
            released()

    def _function_worker_finished(
        self, worker: object, released: Callable[[], None]
    ) -> None:
        self._function_workers.discard(worker)
        released()
        deleter = getattr(worker, "deleteLater", None)
        if callable(deleter):
            deleter()

    def _safe_failure(self, error: object, fallback: str) -> str:
        secrets = self._failure_secrets()
        if isinstance(error, BiliUploadError):
            headline = redact_text(str(error), extra_secrets=secrets)
            detail = redact_text(error.detail, extra_secrets=secrets)
            return f"{headline}\n详情：{detail}" if detail else headline
        detail = (
            redact_text(str(error), extra_secrets=secrets)
            if error is not None
            else ""
        )
        return f"{fallback}\n详情：{detail}" if detail else fallback

    def _failure_secrets(self) -> tuple[str, ...]:
        store = self.service.credential_store
        return tuple(
            value
            for value in (
                str(Path.home()),
                str(getattr(store, "directory", "")),
                str(getattr(store, "credential_path", "")),
                str(getattr(store, "metadata_path", "")),
            )
            if value and value != "."
        )

    # ------------------------------------------------------------- submission

    def submit_current(
        self, *_args, resume: UploadResume | None = None
    ) -> str | None:
        """Validate files in a worker, then confirm immutable snapshots.

        ``resume`` carries the parts a failed attempt already uploaded; 重新确认
        passes it back so fixing 简介 or标签 costs a submit, not another upload.
        """
        self._last_submission_task_id = None
        self._save_current_archive_profile()
        current = self.session.current
        self._pending_resume = resume
        # B-16: ``_pending_resume`` is consumed by ``_confirm_submission``; every
        # path that never reaches it must clear it here and now.  ``_reusable_resume``
        # (path + size + mtime) would reject a stale one anyway, but an invariant
        # that only holds because a downstream check catches its violation is not
        # an invariant.
        snapshot = self.session.snapshot(current.record_id) if current is not None else None
        if not self._run_preflight(
            snapshot.meta if snapshot is not None else self.archive_form.archive_meta(),
            snapshot.selection if snapshot is not None else self.archive_form.selection(),
            on_validation=self._show_form_validation,
            on_relocated=self._adopt_into_form,
            on_ready=self._confirm_form_submission,
            search_root=current.search_root if current is not None else "",
            subtitle_discovery=(
                self.archive_form.subtitle_discovery_context()
                if current is not None
                else ("", "", False)
            ),
        ):
            self._pending_resume = None
        return self._last_submission_task_id

    def _run_preflight(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        on_validation: Callable[[object, bool], None],
        on_relocated: Callable[[ArchiveMeta, UploadSelection], None],
        on_ready: Callable[[ArchiveMeta, UploadSelection], None],
        search_root: str = "",
        subtitle_discovery: tuple[str, str, bool] = ("", "", False),
    ) -> bool:
        """Run the shared 发布前预检 over one immutable snapshot.

        表单提交 and 草稿发布 must both probe the login, re-find the files 打包导出
        moved out from under them, and re-validate the result; one implementation
        is what keeps the two from drifting apart.  Only *where* each outcome is
        shown differs -- the form has its own validation label and adopts the
        relocated paths, a draft has neither -- so that part is the callers'.

        Returns whether the preflight actually started.
        """
        if self._submission_busy:
            self.submit_status_label.setText("正在校验待投稿文件，请稍候。")
            return False
        validation = BiliArchiveForm.validate_snapshot(
            meta,
            selection,
            check_files=False,
        )
        on_validation(validation, False)
        if not validation.valid:
            return False
        # 发布时自动测试登录：a stale cookie is the one failure the user cannot
        # see coming, so the probe runs as part of the preflight instead of being
        # a button they must remember to press first.
        verify_login = not self._login_verified
        if verify_login and self._account_busy:
            self.submit_status_label.setText("账号操作正在进行，请稍候。")
            return False
        self._cancel_current_automatic_submission("cancelled")
        self._submission_busy = True
        self._preflight_worker_released = False
        self._preflight_verified_login = verify_login
        self._recommendations.cancel_pending_requests()
        self._apply_auto_recommendation_options()
        current = self.session.current
        if current is not None:
            self.session.invalidate_media_scan(current.record_id)
        # Late translation results are refused while the captured snapshot is
        # being checked and confirmed.
        for title_request_key in tuple(self._title_request_snapshots):
            self.cancel_title_request(
                title_request_key, schedule_recommendations=False
            )
        self._refresh_translate_button()
        self.submit_button.setEnabled(False)
        self.archive_form.setEnabled(False)
        self.media_section.setEnabled(False)
        self.source_form.setEnabled(False)
        self.templates_form.setEnabled(False)
        self.archive_selector.setEnabled(False)
        self.remove_archive_profile_button.setEnabled(False)
        if verify_login:
            self._account_busy = True
            self._set_account_buttons_enabled(False)
            self._set_account_status("正在测试登录...")
            self.submit_status_label.setText("正在测试登录并校验本地视频与封面文件...")
        else:
            self.submit_status_label.setText("正在校验本地视频与封面文件...")

        def operation() -> object:
            account: object = None
            if verify_login:
                try:
                    account = self.service.check_login()
                except Exception as error:
                    raise _LoginCheckFailed(error) from error
            checked_meta, checked = self._rescued_local_files(
                meta,
                selection,
                search_root=search_root,
                subtitle_discovery=subtitle_discovery,
            )
            return (
                checked_meta,
                checked,
                BiliArchiveForm.validate_snapshot(checked_meta, checked),
                account,
            )

        def completed(result: object) -> None:
            if (
                not isinstance(result, tuple)
                or len(result) != 4
                or not hasattr(result[2], "valid")
            ):
                # B-16: nothing will consume the pending resume any more.
                self._pending_resume = None
                self.submit_status_label.setText("本地文件校验返回了无效结果。")
                return
            checked_meta, checked, validated, account = result
            if verify_login:
                self._render_verified_account(account)
            on_relocated(checked_meta, checked)
            on_validation(validated, True)
            if not validated.valid:
                return
            self._confirmation_in_progress = True
            try:
                on_ready(checked_meta, checked)
            finally:
                self._confirmation_in_progress = False
                if self._preflight_worker_released:
                    self._finish_submission_preflight(
                        self._preflight_verified_login
                    )

        def failed(error: object) -> None:
            # B-16: the preflight failed, so this submission is over -- drop the
            # resume it carried instead of leaving it for the next, unrelated one.
            self._pending_resume = None
            if isinstance(error, _LoginCheckFailed):
                self._login_verified = False
                message = self._safe_failure(
                    error.error, "测试登录失败，请重新导入凭据后再试。"
                )
                self._set_account_status(message)
                self.submit_status_label.setText(f"未加入投稿队列：{message}")
                return
            self.submit_status_label.setText(
                self._safe_failure(error, "本地文件校验失败，请重试。")
            )

        self._launch_function_worker(
            operation,
            completed,
            failed,
            partial(self._finish_submission_preflight, verify_login),
        )
        return True

    def _show_form_validation(self, result: object, checked_files: bool) -> None:
        """Render a preflight result into the form's own validation label."""
        self.archive_form.show_validation(result)
        if getattr(result, "valid", False):
            return
        # B-16: 校验失败 ends this submission, so the resume it carried dies with it.
        self._pending_resume = None
        self.submit_status_label.setText(
            "本地文件未通过校验，请修正后再确认投稿。"
            if checked_files
            else "稿件信息未通过校验，请修正后再确认投稿。"
        )

    def _adopt_into_form(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
    ) -> None:
        self.archive_form.adopt_relocated_files(
            selection.video_path,
            meta.cover_path,
            selection.subtitles,
        )
        self._save_current_archive_profile()

    def _confirm_form_submission(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
    ) -> None:
        self._last_submission_task_id = self._confirm_submission(
            meta,
            selection,
            expected_target_lan=self.archive_form.subtitle_discovery_context()[0],
        )

    @staticmethod
    def _has_gone_missing(path: str) -> bool:
        """Whether a non-empty path has no file behind it.

        A path that cannot even be probed counts as present: an unreadable drive
        is the file-check's problem to report, not a reason to go hunting for a
        replacement.
        """
        if not path:
            return False
        try:
            return not Path(path).is_file()
        except OSError:
            return False

    def _rescued_local_files(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        search_root: str = "",
        subtitle_discovery: tuple[str, str, bool] = ("", "", False),
    ) -> tuple[ArchiveMeta, UploadSelection]:
        """Re-find the video, cover and subtitles that moved since seeding.

        打包导出 can run *after* the form was filled in, moving every file that
        matches the video's stem into a subdirectory named after it.  Nothing
        re-seeds the form then, so submission would fail on 「视频文件不存在」 --
        or on the cover and字幕 equivalents -- while the files sit one directory
        down.  Runs in the submission worker: the single walk only happens when
        something is actually missing, never on the GUI thread.

        A move keeps the file name, so everything but the video is matched back
        by name.  The video is the one file whose identity the search itself
        establishes, and taking the best *stem* match for the rest would happily
        swap 原文 for 译文 -- both match the stem, and only the name tells them
        apart.

        ``search_root`` must be given whenever the snapshot did not come from the
        current session record, because searching an unrelated tree could match a
        same-named file that is not this archive's at all.
        """
        video_path = selection.video_path
        if not video_path:
            return meta, selection
        cover_path = meta.cover_path
        current = self.session.current
        search_root = search_root or (
            current.search_root if current is not None else ""
        ) or str(Path(video_path).parent)
        try:
            found = find_matching_media(video_path, search_root)
        except OSError:
            return meta, selection

        by_name: dict[str, list[str]] = {}
        for candidate in (*found.covers, *found.subtitles):
            by_name.setdefault(os.path.normcase(Path(candidate).name), []).append(
                candidate
            )

        def relocated(path: str) -> str:
            if not self._has_gone_missing(path):
                return path
            candidates = by_name.get(os.path.normcase(Path(path).name), ())
            moved = candidates[0] if len(candidates) == 1 else ""
            try:
                return moved if moved and Path(moved).is_file() else path
            except OSError:
                return path

        # ``found.video`` is empty when several candidates rank equally (N-12):
        # 让提交停在「视频文件不存在」，好过替用户投出一个字典序最小的视频。
        if self._has_gone_missing(video_path) and found.video:
            try:
                if Path(found.video).is_file():
                    video_path = found.video
            except OSError:
                pass
        target_lan, source_lan, allow_add = subtitle_discovery
        discovered_tracks = BiliArchiveForm.discovered_subtitle_tracks(
            video_path,
            found.subtitles,
            tuple(replace(track, path=relocated(track.path)) for track in selection.subtitles),
            target_lan=target_lan,
            source_lan=source_lan,
            allowed=allow_add,
        )
        return (
            replace(meta, cover_path=relocated(cover_path)),
            replace(
                selection,
                video_path=video_path,
                subtitles=discovered_tracks,
            ),
        )

    def _finish_submission_preflight(self, verified_login: bool = False) -> None:
        if self._confirmation_in_progress:
            self._preflight_worker_released = True
            self._preflight_verified_login = verified_login
            return
        self._submission_busy = False
        self._preflight_worker_released = False
        self._preflight_verified_login = False
        self.submit_button.setEnabled(True)
        self.archive_form.setEnabled(True)
        self.media_section.setEnabled(True)
        self.source_form.setEnabled(True)
        self.templates_form.setEnabled(True)
        self._apply_auto_recommendation_options()
        self._refresh_archive_profile_selector()
        self._refresh_translate_button()
        if verified_login:
            self._finish_account_operation()
        deferred_moves = tuple(self._deferred_media_moves)
        self._deferred_media_moves.clear()
        for moved_paths in deferred_moves:
            self.relocate_media(moved_paths)
        deferred = tuple(self._deferred_metadata)
        self._deferred_metadata.clear()
        for metadata in deferred:
            self.record_metadata(metadata)
        self._check_automatic_recommendations(delay_ms=0)

    def _confirm_submission(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        expected_target_lan: str = "",
    ) -> str | None:
        resume = self._pending_resume
        self._pending_resume = None
        warning = self._submission_warning(selection, expected_target_lan)
        dialog = BiliSubmitConfirmDialog(warning, parent=self)
        accepted = exec_modal(dialog, "BiliSubmitConfirmDialog", self)
        if accepted != QDialog.DialogCode.Accepted:
            self.submit_status_label.setText("已取消加入投稿队列。")
            return None
        task_id = self.queue.submit(self.service, meta, selection, resume=resume)
        if task_id is None:
            self.submit_status_label.setText(
                "相同稿件已在投稿队列中，未重复加入。"
            )
            return None
        self.submit_status_label.setText(
            "已加入投稿队列（视频无需重传，将直接重新提交）。"
            if resume is not None
            else "已加入投稿队列。"
        )
        return task_id

    @staticmethod
    def _submission_warning(
        selection: UploadSelection, expected_target_lan: str = ""
    ) -> str:
        if not selection.subtitles:
            return (
                "未找到或未选择 CC 字幕。本次投稿不会附带字幕；"
                "可取消并先导出字幕。仍要继续吗？"
            )
        if expected_target_lan and all(
            track.lan != expected_target_lan for track in selection.subtitles
        ):
            return (
                "没有找到或选择目标语言译文；本次只会附带当前已选字幕。"
                "可取消并补齐译文后再投稿。仍要继续吗？"
            )
        return ""

    # ----------------------------------------------------------------- drafts

    def save_draft(self, *_args) -> str | None:
        """Save the form as it stands -- a draft is allowed to be incomplete.

        No validation gate: 草稿 exists exactly for the 稿件 that is not ready
        yet.  The full preflight runs later, when the user asks to publish it.
        """
        self._save_current_archive_profile()
        record = self._ensure_current_record()
        meta = self.archive_form.archive_meta()
        selection = self.archive_form.selection()
        if self._is_blank_snapshot(meta, selection):
            self.submit_status_label.setText("草稿为空，未保存。")
            return None
        task_id = self.queue.add_draft(
            meta,
            selection,
            draft_id=record.draft_id if record is not None else None,
        )
        if task_id is None:
            self.submit_status_label.setText("窗口正在关闭，草稿未保存。")
            return None
        task = self.queue.task(task_id)
        if record is not None and task is not None:
            self.session.associate_draft(
                record.record_id, task.draft_id
            )
            record.form_snapshot = self.archive_form.session_snapshot()
            self._refresh_archive_profile_selector()
        if not self._persist_drafts():
            # 写盘失败过去是完全静默的：界面照常说「已保存」，关掉程序文案全没。
            self.submit_status_label.setText(
                "草稿保存失败（目标文件不可写），内容仍在表单中，请勿关闭程序。"
            )
            return task_id
        self.submit_status_label.setText(
            "已保存草稿，可在投稿队列中继续编辑，或确认后发布。"
        )
        return task_id

    @staticmethod
    def _is_blank_snapshot(meta: ArchiveMeta, selection: UploadSelection) -> bool:
        """Whether the form holds nothing worth keeping.

        分区 and 版权 are excluded on purpose: both always carry a combo default,
        so an untouched form would otherwise look like content.
        """
        return not any(
            (
                meta.title,
                meta.tags,
                meta.source,
                meta.desc.strip(),
                meta.dynamic.strip(),
                meta.cover_path,
                selection.video_path,
                selection.subtitles,
            )
        )

    def _draft_tasks(self) -> tuple[UploadTask, ...]:
        tasks = getattr(self.queue, "tasks", None)
        if not callable(tasks):
            return ()
        return tuple(task for task in tasks() if getattr(task, "is_draft", False))

    def _persist_drafts(self) -> bool:
        """Rewrite the whole draft file from the queue's current draft rows.

        Never raises (:class:`BiliDraftStore` swallows ``OSError``): a read-only
        ``state/`` directory must not turn 保存草稿 into a crash.  It does report
        failure though -- the caller owns telling the user their text is still
        only in the form.
        """
        return bool(
            self.draft_store.save_all(
                BiliDraft(
                    draft_id=task.draft_id,
                    meta=task.meta,
                    selection=task.selection,
                    updated_at=task.updated_at,
                )
                for task in self._draft_tasks()
            )
        )

    def _load_persisted_drafts(self) -> None:
        """Restore last session's drafts into the queue, ids and all."""
        adder = getattr(self.queue, "add_draft", None)
        if not callable(adder):
            return
        loader = getattr(self.draft_store, "load_detailed", None)
        if callable(loader):
            outcome = loader()
            drafts = outcome.drafts
            degraded = bool(outcome.degraded)
            backup = str(outcome.backup_path or "")
        else:  # 注入的替身 store 只实现了 load()
            drafts = self.draft_store.load()
            degraded, backup = False, ""
        for draft in drafts:
            adder(
                draft.meta,
                draft.selection,
                draft_id=draft.draft_id,
                updated_at=draft.updated_at,
            )
        if degraded:
            self.submit_status_label.setText(
                f"草稿文件已损坏，旧内容已备份到 {backup}，本次未能载入历史草稿。"
                if backup
                else "草稿文件已损坏且无法备份，本次未能载入历史草稿。"
            )

    def _edit_draft(self, task: UploadTask) -> None:
        if self._submission_busy:
            self.submit_status_label.setText("正在校验待投稿文件，请稍候再切换稿件。")
            return
        if not ask(
            "载入草稿",
            "载入草稿会添加到列表中，确定继续？",
            self,
            yes_text="载入",
            no_text="取消",
        ):
            return
        self._seed_form_from(
            task.meta, task.selection, draft_id=task.draft_id
        )
        self.show_view("edit")
        self.submit_status_label.setText(
            "已载入草稿，再次点击「保存草稿」会覆盖同一份草稿。"
        )

    def _publish_draft(self, task: UploadTask) -> None:
        """Run the full preflight over the draft, then ask a second time."""
        task_id = task.task_id
        self._run_preflight(
            task.meta,
            task.selection,
            on_validation=self._show_draft_validation,
            on_relocated=partial(self._adopt_into_draft, task_id),
            on_ready=partial(self._confirm_draft_publish, task_id),
            search_root=self._draft_search_root(task.selection.video_path),
        )

    @staticmethod
    def _draft_search_root(video_path: str) -> str:
        """Where to look again for a draft's own files -- never the form's root."""
        if not video_path:
            return ""
        try:
            return str(Path(video_path).parent)
        except (OSError, ValueError):
            return ""

    def _show_draft_validation(self, result: object, checked_files: bool) -> None:
        """Report a draft's problems in the submit status line.

        The form is not showing this draft -- it may hold something else
        entirely -- so its validation label would be the wrong place to say it.
        """
        if getattr(result, "valid", False):
            return
        headline = (
            "草稿的本地文件未通过校验，请载入编辑后修正。"
            if checked_files
            else "草稿信息未通过校验，请载入编辑后补全。"
        )
        errors = tuple(getattr(result, "errors", ()) or ())
        self.submit_status_label.setText(
            "\n".join((headline, *errors)) if errors else headline
        )

    def _adopt_into_draft(
        self,
        task_id: str,
        meta: ArchiveMeta,
        selection: UploadSelection,
    ) -> None:
        """Write relocated paths back into the draft the preflight rescued.

        ``updated_at`` is carried over unchanged: a file the program re-found on
        its own is not the user saving the draft again.
        """
        task = self.queue.task(task_id)
        if task is None or not task.is_draft:
            return
        if task.meta == meta and task.selection == selection:
            return
        self.queue.add_draft(
            meta,
            selection,
            draft_id=task.draft_id,
            updated_at=task.updated_at,
        )
        self._persist_drafts()

    def _confirm_draft_publish(
        self,
        task_id: str,
        meta: ArchiveMeta,
        selection: UploadSelection,
    ) -> None:
        task = self.queue.task(task_id)
        if task is None or not task.is_draft:
            self.submit_status_label.setText("该草稿已不在投稿队列中。")
            return
        warning = self._submission_warning(selection)
        dialog = BiliDraftPublishConfirmDialog(meta.title, warning, parent=self)
        if (
            exec_modal(dialog, "BiliDraftPublishConfirmDialog", self)
            != QDialog.DialogCode.Accepted
        ):
            self.submit_status_label.setText("已取消发布，草稿仍保留在投稿队列中。")
            return
        draft_id = task.draft_id
        if not self.queue.promote_draft(task_id, self.service):
            self.submit_status_label.setText("草稿未能加入投稿队列，请重试。")
            return
        for record in self.session.records:
            if record.draft_id == draft_id:
                self.session.disassociate_draft(record.record_id, draft_id)
                break
        self._refresh_archive_profile_selector()
        self._persist_drafts()
        self.submit_status_label.setText("草稿已确认发布，已加入投稿队列。")

    def _remove_draft(self, task: UploadTask) -> None:
        if not ask(
            "删除草稿",
            "将删除草稿「{title}」，删除后无法恢复。".format(
                title=task.meta.title or "未命名草稿"
            ),
            self,
            yes_text="删除",
            no_text="取消",
        ):
            return
        if not self.queue.remove(task.task_id):
            self.submit_status_label.setText("草稿暂时不能删除，请稍后重试。")
            return
        self._persist_drafts()
        self.submit_status_label.setText("已删除草稿。")

    # --------------------------------------------------------------- queue UI

    def _on_task_added(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is not None:
            self._add_task_row(task)
        self._refresh_queue_summary()

    def _add_task_row(self, task: UploadTask) -> None:
        if task.task_id in self._task_rows:
            self._render_task(task.task_id)
            return
        row = BiliUploadTaskRow(task)
        row.action_requested.connect(
            lambda action, task_id=task.task_id: self._handle_task_action(
                task_id, action
            )
        )
        self._task_rows[task.task_id] = row
        self.task_container.addWidget(row)
        self._remember_render(task)
        self._refresh_queue_visibility()

    @traced("bili_upload.on_task_updated")
    def _on_task_updated(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        if task_id not in self._task_rows:
            self._add_task_row(task)
        state = task.effective_state
        phase = self._progress_phase(task)
        transition = (
            state != self._rendered_states.get(task_id)
            or phase != self._rendered_phases.get(task_id)
            or state in TERMINAL_STATES
        )
        if transition or not self._has_numeric_progress(task):
            self._dirty_task_ids.discard(task_id)
            self._render_task(task_id)
        else:
            self._dirty_task_ids.add(task_id)
            if not self._repaint_timer.isActive():
                self._repaint_timer.start()
        self._refresh_queue_summary()

    def _on_task_failed(self, _task_id: str, error: object) -> None:
        if not isinstance(error, BiliUploadError):
            return
        if RecoveryAction.REFRESH_CREDENTIAL not in error.recovery_actions:
            return
        self._login_verified = False
        self._set_account_status(
            "投稿时发现登录状态不可用，请重新导入凭据并测试登录。"
        )

    def _on_task_removed(self, task_id: str) -> None:
        self._dirty_task_ids.discard(task_id)
        self._rendered_states.pop(task_id, None)
        self._rendered_phases.pop(task_id, None)
        row = self._task_rows.pop(task_id, None)
        if row is not None:
            self.task_container.removeWidget(row)
            row.deleteLater()
        self._refresh_queue_visibility()
        self._refresh_queue_summary()

    def _render_task(self, task_id: str) -> None:
        task = self.queue.task(task_id)
        row = self._task_rows.get(task_id)
        if task is None or row is None:
            return
        row.apply(task)
        self._remember_render(task)

    def _remember_render(self, task: UploadTask) -> None:
        self._rendered_states[task.task_id] = task.effective_state
        self._rendered_phases[task.task_id] = self._progress_phase(task)

    @staticmethod
    def _progress_phase(task: UploadTask) -> str | None:
        return task.progress.phase if isinstance(task.progress, UploadProgress) else None

    @staticmethod
    def _has_numeric_progress(task: UploadTask) -> bool:
        progress = task.progress
        if not isinstance(progress, UploadProgress):
            return False
        return any(
            value is not None
            for value in (
                progress.percent,
                progress.uploaded_bytes,
                progress.total_bytes,
                progress.speed_bytes_per_second,
                progress.eta_seconds,
            )
        )

    @traced("bili_upload.flush_dirty_rows")
    def _flush_dirty_rows(self) -> None:
        dirty = tuple(self._dirty_task_ids)
        self._dirty_task_ids.clear()
        for task_id in dirty:
            self._render_task(task_id)
        if not self._dirty_task_ids:
            self._repaint_timer.stop()

    @traced("bili_upload.refresh_queue_summary")
    def _refresh_queue_summary(self) -> None:
        counts = self.queue.counts()
        total = sum(int(counts.get(state, 0)) for state in UploadTaskState)
        if total == 0:
            self.queue_summary_label.setText("暂无投稿任务")
        else:
            self.queue_summary_label.setText(
                "总计 {total} · 草稿 {draft} · 排队 {queued} · 上传中 {running} · "
                "成功 {completed} · 失败 {failed} · 已取消 {cancelled}".format(
                    total=total,
                    draft=counts.get(UploadTaskState.DRAFT, 0),
                    queued=counts.get(UploadTaskState.QUEUED, 0),
                    running=counts.get(UploadTaskState.RUNNING, 0),
                    completed=counts.get(UploadTaskState.COMPLETED, 0),
                    failed=counts.get(UploadTaskState.FAILED, 0),
                    cancelled=counts.get(UploadTaskState.CANCELLED, 0),
                )
            )
        terminal_count = sum(int(counts.get(state, 0)) for state in TERMINAL_STATES)
        self.clear_finished_button.setEnabled(terminal_count > 0)
        self.view_navigation.setItemText("queue", f"投稿队列 · {total}")
        self.queue_count_label.setText(str(total))
        # 队列为空时由居中的空状态说明，摘要不再重复同一句话。
        self.queue_summary_label.setVisible(total > 0)
        self._refresh_queue_visibility()

    def _refresh_queue_visibility(self) -> None:
        empty = not self._task_rows
        self.queue_container.setVisible(not empty)
        self.empty_queue_label.setVisible(empty)

    def _handle_task_action(self, task_id: str, action: str) -> None:
        task = self.queue.task(task_id)
        if task is None:
            return
        if action == "cancel":
            self.queue.cancel(task_id)
        elif action == "edit_draft":
            self._edit_draft(task)
        elif action == "publish_draft":
            self._publish_draft(task)
        elif action == "remove":
            if getattr(task, "is_draft", False):
                self._remove_draft(task)
            elif not self.queue.remove(task_id):
                self.submit_status_label.setText(
                    "任务仍在运行或正在清理，暂时不能移除。"
                )
        elif action == "open_archive":
            self._open_archive(task)
        elif action == "details":
            self._show_task_details(task)
        elif action == "reconfirm":
            self._reconfirm_task(task)

    @staticmethod
    def _open_archive(task: UploadTask) -> None:
        bvid = getattr(task.result, "bvid", "")
        if not bvid:
            return
        url = QUrl(f"https://www.bilibili.com/video/{quote(str(bvid), safe='')}")
        QDesktopServices.openUrl(url)

    def _show_task_details(self, task: UploadTask) -> None:
        content = self._safe_task_failure(task, "投稿失败。")
        published_warning = self._published_warning(task)
        if published_warning:
            content = f"{content}\n\n{published_warning}"
        dialog = ConfirmDialog(
            "投稿失败详情",
            content,
            self,
            yes_text="关闭",
            no_text="取消",
        )
        dialog.setObjectName("biliUploadDetailsDialog")
        exec_modal(dialog, "BiliUploadDetailsDialog", self)

    @staticmethod
    def _published_warning(task: UploadTask) -> str:
        """The "可能已经发布" text for this task, or ``""`` when it cannot have been.

        Reads the domain flag the service stamped onto the escaping exception, not
        ``progress.phase``.  The phase is the last thing the UI happened to render
        and keeps advancing past the irreversible point (transcode / subtitle /
        done), so a failure anywhere after the submit used to look indistinguishable
        from a failure before it -- and the user was invited to re-submit an archive
        that was already live.  The phase check survives only as a fallback for a
        task whose error predates the flag.
        """
        hint = str(getattr(task, "published_hint", "") or "")
        if not hint and bool(getattr(task.error, "published_unknown", False)):
            hint = PUBLISHED_UNKNOWN_HINT
        if not hint:
            progress = task.progress if isinstance(task.progress, UploadProgress) else None
            if progress is not None and progress.phase == "submit":
                hint = PUBLISHED_UNKNOWN_HINT
        if not hint:
            return ""
        bvid = str(getattr(task, "published_bvid", "") or "") or str(
            getattr(task.error, "published_bvid", "") or ""
        )
        if bvid:
            url = f"https://www.bilibili.com/video/{quote(bvid, safe='')}"
            hint = f"{hint}\n疑似稿件地址：{url}"
        return hint

    def _reconfirm_task(self, task: UploadTask) -> None:
        if self._submission_busy:
            self.submit_status_label.setText("正在校验待投稿文件，请稍候再切换稿件。")
            return
        published_warning = self._published_warning(task)
        if published_warning:
            warning = ConfirmDialog(
                "先确认稿件是否已经发布",
                published_warning,
                self,
                yes_text="我已确认不存在",
                no_text="取消",
            )
            warning.setObjectName("biliAmbiguousSubmitDialog")
            if (
                exec_modal(warning, "BiliAmbiguousSubmitDialog", self)
                != QDialog.DialogCode.Accepted
            ):
                return
        self._seed_form_from(
            task.meta, task.selection, task_id=task.task_id
        )
        self.show_view("edit")
        # 视频传完之后才失败的（简介过长、标签被拒……），分片还在 B 站那边有效：
        # 带着它重投，用户改完简介直接提交，不用再等一遍上传。视频文件若已被换掉，
        # 上传层会自行识破并完整重传。
        resume = task.failed_resume
        if resume is not None:
            self.submit_status_label.setText(
                "上次视频已上传完成，修改后重新提交将不会重复上传视频。"
            )
        self.submit_current(resume=resume)

    def _seed_form_from(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        draft_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """Load a stored draft or failed task as an independent session identity."""
        if self._submission_busy:
            return
        self._save_current_archive_profile()
        source_record = (
            self.session.find_by_path(selection.video_path)
            if selection.video_path
            else None
        )
        context = {
            "metadata": source_record.metadata if source_record is not None else None,
            "source_edits": source_record.source if source_record is not None else None,
            "source_language": source_record.source_language if source_record is not None else "",
            "target_language": source_record.target_language if source_record is not None else "",
            "search_root": source_record.search_root if source_record is not None else "",
        }
        if draft_id:
            record = self.session.create_draft(
                draft_id,
                meta,
                selection,
                metadata=context["metadata"],
                source_edits=context["source_edits"],
                source_language=context["source_language"],
                target_language=context["target_language"],
                search_root=context["search_root"],
                select=True,
            )
        elif task_id:
            record = self.session.create_task(
                task_id,
                meta,
                selection,
                metadata=context["metadata"],
                source_edits=context["source_edits"],
                select=True,
            )
            record.search_root = str(context["search_root"] or "")
            record.source_language = str(context["source_language"] or "")
            record.target_language = str(context["target_language"] or "")
        else:
            record = self.session.create_manual(
                archive_meta=meta,
                upload_selection=selection,
                select=True,
                reuse_existing_path=False,
            )
        record.form_snapshot = None
        self.session.clear_recommendations(record.record_id)
        self._automatic_recommendations_suppressed = False
        self._apply_auto_recommendation_options()
        self._recommendations.reset_context()
        self._recommendation_record_id = record.record_id
        self._form_restoring = True
        try:
            self.source_form.load_source(self._source_mapping(record.source))
            self._set_archive_tag_groups(
                self.templates_form.rendered_tag_groups_for(
                    self._source_mapping(record.source)
                )
            )
            self.archive_form.restore_submission(
                meta,
                selection,
                target_lang=record.target_language,
                source_lang=record.source_language,
                subtitle_list_manually_edited=True,
            )
            record.form_snapshot = self.archive_form.session_snapshot()
        finally:
            self._form_restoring = False
        self._save_current_archive_profile()
        self._refresh_archive_profile_selector()
        self._refresh_translate_button()
        # The batch above also suppresses recommendation-content signals.  It
        # is now safe to examine the complete draft rather than a partial one.
        self._check_automatic_recommendations(
            delay_ms=BiliRecommendationController.INPUT_DEBOUNCE_MS
        )

    @staticmethod
    def _task_secrets(task: UploadTask) -> tuple[str, ...]:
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

    @classmethod
    def _safe_task_failure(cls, task: UploadTask, fallback: str) -> str:
        secrets = cls._task_secrets(task)
        error = task.error
        if isinstance(error, BiliUploadError):
            headline = redact_text(str(error), extra_secrets=secrets)
            detail = redact_text(error.detail, extra_secrets=secrets)
            return f"{headline}\n详情：{detail}" if detail else headline
        detail = (
            redact_text(str(error), extra_secrets=secrets)
            if error is not None
            else ""
        )
        return f"{fallback}\n详情：{detail}" if detail else fallback

    def clear_finished(self, *_args) -> None:
        """Remove all terminal tasks whose workers have finished cleanup."""
        self.queue.remove_finished()

    # --------------------------------------------------------------- shutdown

    def shutdown(self) -> bool:
        """Stop repainting and wait for queue and helper workers once complete."""
        if self._shutdown_complete:
            return True
        self._repaint_timer.stop()
        self._automatic_submission_timer.stop()
        for key, snapshot in tuple(self._title_request_snapshots.items()):
            if bool(snapshot.get("passive_automatic")) and not bool(
                snapshot.get("result_applied")
            ):
                self.cancel_title_request(
                    key,
                    schedule_recommendations=False,
                    candidate_state="cancelled",
                )
        self._recommendations.cancel_all()
        # closeEvent runs on the GUI thread.  Signal cancellation and poll only;
        # blocking waits would freeze the warning that tells the user to retry.
        queue_stopped = bool(self.queue.shutdown(0))
        deadline = time.monotonic() + self._FUNCTION_SHUTDOWN_TIMEOUT_MS / 1000
        workers = tuple(self._function_workers)
        for worker in workers:
            if not self._worker_running(worker):
                continue
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            waiter = getattr(worker, "wait", None)
            if callable(waiter):
                waiter(remaining_ms)
        helpers_stopped = not any(self._worker_running(worker) for worker in workers)
        complete = queue_stopped and helpers_stopped
        if complete:
            self._shutdown_complete = True
        return complete

    def _cancel_current_automatic_submission(self, state: str) -> None:
        record_id = self.session.current_record_id
        if record_id is None:
            return
        for key, snapshot in tuple(self._title_request_snapshots.items()):
            if (
                str(snapshot.get("record_id", "")) == record_id
                and bool(snapshot.get("passive_automatic", False))
                and not bool(snapshot.get("result_applied", False))
            ):
                self.cancel_title_request(
                    key,
                    schedule_recommendations=False,
                    candidate_state=state,
                )

    def cancel_shutdown(self) -> None:
        """Undo a :meth:`shutdown` whose close the window ended up refusing.

        Called when a page refuses close and when the user returns to the
        program. The window's closing gate keeps automatic requests paused
        until the user cancels the close intent.

        A *successful* shutdown has to be undone here as well: the close can be
        refused by another page after this one already stopped cleanly, and a
        page left with ``_shutdown_complete`` set never works again in a window
        that stays open.  Idempotent.
        """
        self._shutdown_complete = False
        resume = getattr(self.queue, "resume_after_aborted_close", None)
        if callable(resume):
            resume()
        # 队列还在跑，进度条却停在关闭那一刻不动：重画定时器也要跟着回来。
        if self._dirty_task_ids and not self._repaint_timer.isActive():
            self._repaint_timer.start()
        self._check_automatic_recommendations(delay_ms=0)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "_recommendations"):
            self._check_automatic_recommendations(delay_ms=0)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if hasattr(self, "record_drawer"):
            self.close_record_drawer(animated=False)

    @staticmethod
    def _worker_running(worker: object) -> bool:
        checker = getattr(worker, "isRunning", None)
        return bool(checker()) if callable(checker) else True


__all__ = [
    "BiliDraftPublishConfirmDialog",
    "BiliSubmitConfirmDialog",
    "BiliUploadPage",
]
