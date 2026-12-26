"""Offline metadata form for a single Bilibili archive submission."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

from PyQt5.QtCore import QRect, QSize, Qt
from PyQt5.QtCore import pyqtSignal as Signal
from PyQt5.QtWidgets import (
    QButtonGroup,
    QFormLayout,
    QHBoxLayout,
    QLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CheckBox,
    LineEdit,
    PushButton,
    RadioButton,
    SpinBox,
    TextEdit,
    isDarkTheme,
)

from gui.components.bili_subtitle_list import (
    BiliSubtitleList,
    subtitle_language_for,
)
from gui.components.responsive_widgets import RecommendationButton, ResponsiveComboBox
from gui.fluent_dialogs import FileDialog
from media_sink.bili.default_categories import DEFAULT_ARCHIVE_CATEGORIES
from media_sink.models import (
    MAX_DESCRIPTION_LENGTH,
    MAX_TAG_COUNT,
    MAX_TITLE_LENGTH,
    ArchiveMeta,
    SubtitleTrack,
    UploadSelection,
    UploadSettings,
    ValidationResult,
    normalize_archive_meta,
    validate_archive_meta,
)
from subforge_app.file_matching import looks_like_translation_of
from subforge_app.submission_validation import (
    file_error,
    snapshot_file_errors,
    validate_snapshot,
)
from subforge_app.tag_groups import (
    TagGroup,
    format_tag_text,
    merge_tags,
    parse_tag_text,
    tag_identity,
)
from gui.fluent_theme import theme_change_notifier


VIDEO_FILTER = (
    "视频文件 (*.mp4 *.mkv *.avi *.mov *.flv *.wmv *.webm *.m4v *.ts);;"
    "所有文件 (*)"
)
COVER_FILTER = "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp);;所有文件 (*)"
UNLISTED_PARENT_NAME = "其他分区"


def description_character_count(text: str) -> int:
    """简介字数：空白（空格、制表、换行、全角空格）不计，其余字符全算。"""
    return sum(1 for char in text if not char.isspace())


@dataclass(frozen=True, slots=True)
class BiliCategory:
    """A sanitized offline category node supplied by the form's caller."""

    tid: int
    name: str
    children: tuple["BiliCategory", ...] = ()


@dataclass(frozen=True, slots=True)
class ArchiveRecommendationSnapshot:
    """The one set of unapplied category and tag candidates for a session."""

    category_tid: int | None = None
    category_name: str = ""
    category_state: str = "idle"
    category_manually_edited: bool = False
    tag_groups: tuple[TagGroup, ...] = ()
    tags: tuple[str, ...] = ()
    tag_state: str = "idle"
    tags_manually_edited: bool = False


@dataclass(frozen=True, slots=True)
class ArchiveFormSessionSnapshot:
    """Complete in-memory state needed to switch away from and back to this form."""

    meta: ArchiveMeta
    selection: UploadSelection
    subtitle_target_language: str
    subtitle_source_language: str
    seeded_subtitle_paths: tuple[str, ...]
    subtitle_list_manually_edited: bool
    candidates: ArchiveRecommendationSnapshot
    selected_tag_group_index: int
    cover_path_manually_edited: bool = False


class _RecommendationFlowLayout(QLayout):
    """Height-for-width layout that wraps buttons without stretching them."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)
        self._items = []

    def addItem(self, item) -> None:
        self._items.append(item)
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        if not 0 <= index < len(self._items):
            return None
        self.invalidate()
        return self._items.pop(index)

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        left, top, right, bottom = self.getContentsMargins()
        content_width = max(0, width - left - right)
        return self._wrapped_geometry(content_width)[0] + top + bottom

    def sizeHint(self) -> QSize:
        left, top, right, bottom = self.getContentsMargins()
        return QSize(left + right, top + bottom + self._max_button_height())

    def minimumSize(self) -> QSize:
        left, top, right, bottom = self.getContentsMargins()
        return QSize(left + right, top + bottom + self._max_button_height())

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        contents = self.contentsRect()
        _height, placements = self._wrapped_geometry(contents.width())
        for item, x, y, width, height in placements:
            item.setGeometry(QRect(contents.x() + x, contents.y() + y, width, height))

    def clear(self, *, delete_widgets: bool) -> None:
        while self.count():
            item = self.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                if delete_widgets:
                    widget.deleteLater()

    def _max_button_height(self) -> int:
        return max((item.sizeHint().height() for item in self._items), default=0)

    def _wrapped_geometry(self, available: int):
        placements = []
        x = y = row_height = 0
        for index, item in enumerate(self._items):
            hint = item.sizeHint()
            width = min(max(0, hint.width()), max(0, available))
            height = max(0, hint.height())
            if index and x and x + 6 + width > available:
                y += row_height + 6
                x = row_height = 0
            if x:
                x += 6
            placements.append((item, x, y, width, height))
            x += width
            row_height = max(row_height, height)
        total_height = y + row_height if placements else 0
        return total_height, placements


class RecommendationButtonFlow(QWidget):
    """A height-for-width flow row for suggested tag buttons."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._buttons: list[RecommendationButton] = []
        self._layout = _RecommendationFlowLayout(self)

    def set_buttons(self, buttons: Iterable[RecommendationButton]) -> None:
        self._layout.clear(delete_widgets=True)
        self._buttons = list(buttons)
        for button in self._buttons:
            self._layout.addWidget(button)
        self._layout.invalidate()
        self.updateGeometry()
        self.update()

    def buttons(self) -> tuple[RecommendationButton, ...]:
        return tuple(self._buttons)


class BiliArchiveForm(QWidget):
    """Collect and locally validate one Bilibili archive submission."""

    changed = Signal()
    validation_changed = Signal(object)
    #: Only title and description change recommendation input.  Category and tag
    #: edits deliberately do not invalidate a recommendation already on screen.
    recommendation_content_changed = Signal()
    category_catalog_changed = Signal()
    tag_groups_changed = Signal()
    category_recommendation_requested = Signal()
    tag_recommendation_requested = Signal()

    def __init__(self, settings: UploadSettings | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("biliArchiveForm")
        self._settings = settings or UploadSettings()
        self._categories: tuple[BiliCategory, ...] = ()
        # 交接过来的译文语言（B 站代码）。空表示设置里的目标语言 B 站不收，
        # 那就让新行保持组合框默认值，由用户自己选。
        self._seed_subtitle_lan = ""
        # 交接过来的原文语言（B 站代码）。原文 srt 的语言同样不写在文件名里，
        # 设置页「源语言」选的就是它。空表示不猜，原文那一行留给用户自己加。
        self._seed_source_subtitle_lan = ""
        self._cover_path_manually_edited = False
        # 由 :meth:`_seed_subtitles` 自己填进去的字幕路径（normcase 过）。递归搜索
        # 回来时靠它区分「表单里的行是交接种下的」和「用户自己挑的」——后者一律不碰。
        self._seeded_subtitle_paths: set[str] = set()
        # Any direct edit to subtitle rows makes the list user-owned. Future
        # preflight scans must not silently restore a row the user removed.
        self._subtitle_list_manually_edited = False
        # These model fields have no visible controls, but remain part of the
        # submission and must survive switching session records.
        self._dtime: int | None = None
        self._upload_line: str | None = None
        self._upload_threads: int | None = None
        # 视频表单页做好的标签组。本表单只读使用：选中 + 应用，不提供任何
        # 新建/改名/删除入口。
        self._tag_groups: tuple[TagGroup, ...] = ()
        self._tag_groups_initialized = False
        self._suggested_category_tid: int | None = None
        self._suggested_category_name = ""
        self._category_recommendation_state = "idle"
        self._category_recommendation_busy = False
        self._category_candidate_manually_edited = False
        self._suggested_tag_groups: tuple[TagGroup, ...] = ()
        self._suggested_tags: tuple[str, ...] = ()
        self._tag_recommendation_state = "idle"
        self._tag_recommendation_busy = False
        self._tag_candidates_manually_edited = False
        self._combined_recommendation_mode = False
        self._suppress_candidate_edit = False
        self._suppress_changed = True
        self._build_ui()
        self._load_defaults()
        self._connect_signals()
        self._suppress_changed = False
        self._refresh_derived_state()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(10)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self._field_issue_labels: dict[str, QLabel] = {}
        self._validation_targets: tuple[QWidget, ...] = ()

        self.media_section = QWidget(self)
        self.media_section.setObjectName("biliMediaSection")
        media_form = QFormLayout(self.media_section)
        media_form.setContentsMargins(0, 0, 0, 0)
        media_form.setSpacing(10)
        media_form.setRowWrapPolicy(QFormLayout.WrapLongRows)

        self.video_path_edit = LineEdit()
        self.video_path_edit.setObjectName("biliVideoPathEdit")
        self.video_path_edit.setPlaceholderText("请选择本地视频文件")
        self.video_browse_button = PushButton("浏览...")
        self.video_browse_button.setObjectName("biliVideoBrowseButton")
        video_row = QHBoxLayout()
        video_row.addWidget(self.video_path_edit, 1)
        video_row.addWidget(self.video_browse_button)
        media_form.addRow("视频文件:", video_row)
        self._add_issue_row(media_form, "video")

        self.cover_path_edit = LineEdit()
        self.cover_path_edit.setObjectName("biliCoverPathEdit")
        self.cover_path_edit.setPlaceholderText("可选，留空时由 B 站自动截取")
        self.cover_browse_button = PushButton("浏览...")
        self.cover_browse_button.setObjectName("biliCoverBrowseButton")
        self.cover_clear_button = PushButton("清除")
        self.cover_clear_button.setObjectName("biliCoverClearButton")
        cover_row = QHBoxLayout()
        cover_row.addWidget(self.cover_path_edit, 1)
        cover_row.addWidget(self.cover_browse_button)
        cover_row.addWidget(self.cover_clear_button)
        form.addRow("封面文件:", cover_row)
        self._add_issue_row(form, "cover")

        title_row = QHBoxLayout()
        self.title_edit = LineEdit()
        self.title_edit.setObjectName("biliTitleEdit")
        self.title_edit.setMaxLength(MAX_TITLE_LENGTH)
        self.title_count_label = QLabel()
        self.title_count_label.setObjectName("biliTitleCountLabel")
        self.title_count_label.setProperty("muted", True)
        title_row.addWidget(self.title_edit, 1)
        title_row.addWidget(self.title_count_label)
        self.title_actions_layout = title_row
        form.addRow("稿件标题:", title_row)
        self._add_issue_row(form, "title")

        self.parent_category_combo = ResponsiveComboBox()
        self.parent_category_combo.setObjectName("biliParentCategoryCombo")
        form.addRow("一级分区:", self.parent_category_combo)
        self.parent_category_label = form.labelForField(self.parent_category_combo)

        self.category_combo = ResponsiveComboBox()
        self.category_combo.setObjectName("biliCategoryCombo")
        form.addRow("投稿分区:", self.category_combo)
        self.category_label = form.labelForField(self.category_combo)
        self._add_issue_row(form, "category")

        category_suggestion = QWidget()
        category_suggestion.setObjectName("biliCategoryRecommendationArea")
        category_suggestion_layout = QVBoxLayout(category_suggestion)
        category_suggestion_layout.setContentsMargins(0, 0, 0, 0)
        category_suggestion_layout.setSpacing(4)
        category_suggestion_row = QHBoxLayout()
        self.category_recommendation_label = QLabel("尚未推荐")
        self.category_recommendation_label.setObjectName("biliCategoryRecommendationLabel")
        self.category_recommendation_label.setProperty("muted", True)
        self.category_recommendation_label.setWordWrap(True)
        category_suggestion_row.addWidget(self.category_recommendation_label)
        self.category_candidate_combo = ResponsiveComboBox()
        self.category_candidate_combo.setObjectName("biliCategoryCandidateCombo")
        self.category_candidate_combo.setMinimumWidth(180)
        category_suggestion_row.addWidget(self.category_candidate_combo, 1)
        self.category_recommendation_button = PushButton("推荐分区")
        self.category_recommendation_button.setObjectName("biliRecommendCategoryButton")
        category_suggestion_row.addWidget(self.category_recommendation_button)
        self.category_recommendation_apply_button = PushButton("应用建议分区")
        self.category_recommendation_apply_button.setObjectName("biliApplyRecommendedCategoryButton")
        self.category_recommendation_apply_button.setEnabled(False)
        category_suggestion_row.addWidget(self.category_recommendation_apply_button)
        category_suggestion_layout.addLayout(category_suggestion_row)
        form.addRow("", category_suggestion)

        # Kept as an internal, never-shown store for TIDs outside the catalog.
        self.tid_spin = SpinBox()
        self.tid_spin.setObjectName("biliTidSpin")
        self.tid_spin.setRange(1, 100000)
        self.tid_spin.setHidden(True)
        self.tid_label = None

        copyright_widget = QWidget()
        copyright_widget.setObjectName("biliCopyrightGroup")
        copyright_row = QHBoxLayout(copyright_widget)
        copyright_row.setContentsMargins(0, 0, 0, 0)
        self.original_radio = RadioButton("自制")
        self.original_radio.setObjectName("biliCopyrightOriginalRadio")
        self.reprint_radio = RadioButton("转载")
        self.reprint_radio.setObjectName("biliCopyrightReprintRadio")
        self.copyright_group = QButtonGroup(self)
        self.copyright_group.setExclusive(True)
        self.copyright_group.addButton(self.original_radio, 1)
        self.copyright_group.addButton(self.reprint_radio, 2)
        copyright_row.addWidget(self.original_radio)
        copyright_row.addWidget(self.reprint_radio)
        copyright_row.addStretch(1)
        form.addRow("版权类型:", copyright_widget)
        self._copyright_issue_target = copyright_widget
        self._add_issue_row(form, "copyright")

        self.source_edit = LineEdit()
        self.source_edit.setObjectName("biliSourceEdit")
        self.source_edit.setPlaceholderText("转载稿件必须填写来源")
        form.addRow("转载来源:", self.source_edit)
        self._add_issue_row(form, "source")
        self.source_label = form.labelForField(self.source_edit)

        self.tags_edit = LineEdit()
        self.tags_edit.setObjectName("biliTagsEdit")
        self.tags_edit.setPlaceholderText("使用逗号分隔标签")
        form.addRow("标签:", self.tags_edit)
        self._add_issue_row(form, "tags")

        tag_suggestions = QWidget()
        tag_suggestions.setObjectName("biliTagRecommendationArea")
        tag_suggestions.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)
        tag_suggestions_layout = QVBoxLayout(tag_suggestions)
        tag_suggestions_layout.setContentsMargins(0, 0, 0, 0)
        tag_suggestions_layout.setSpacing(5)
        group_suggestions_row = QHBoxLayout()
        self.tag_group_recommendation_label = QLabel("推荐标签组：尚未推荐")
        self.tag_group_recommendation_label.setObjectName("biliTagGroupRecommendationLabel")
        self.tag_group_recommendation_label.setProperty("muted", True)
        group_suggestions_row.addWidget(self.tag_group_recommendation_label, 0, Qt.AlignTop)
        self.recommended_tag_group_flow = RecommendationButtonFlow()
        self.recommended_tag_group_flow.setObjectName("biliRecommendedTagGroupFlow")
        group_suggestions_row.addWidget(self.recommended_tag_group_flow, 1)
        tag_suggestions_layout.addLayout(group_suggestions_row)
        tag_suggestions_row = QHBoxLayout()
        self.tag_recommendation_label = QLabel("推荐标签：尚未推荐")
        self.tag_recommendation_label.setObjectName("biliTagRecommendationLabel")
        self.tag_recommendation_label.setProperty("muted", True)
        tag_suggestions_row.addWidget(self.tag_recommendation_label, 0, Qt.AlignTop)
        self.recommended_tag_flow = RecommendationButtonFlow()
        self.recommended_tag_flow.setObjectName("biliRecommendedTagFlow")
        tag_suggestions_row.addWidget(self.recommended_tag_flow, 1)
        tag_suggestions_layout.addLayout(tag_suggestions_row)
        candidate_tags_row = QHBoxLayout()
        candidate_tags_label = QLabel("候选标签:")
        candidate_tags_label.setProperty("muted", True)
        self.tag_candidate_edit = LineEdit()
        self.tag_candidate_edit.setObjectName("biliTagCandidateEdit")
        self.tag_candidate_edit.setPlaceholderText("可编辑候选标签，用逗号分隔")
        candidate_tags_row.addWidget(candidate_tags_label)
        candidate_tags_row.addWidget(self.tag_candidate_edit, 1)
        tag_suggestions_layout.addLayout(candidate_tags_row)
        recommendation_action_row = QHBoxLayout()
        recommendation_action_row.addStretch(1)
        self.tag_recommendation_button = PushButton("推荐标签")
        self.tag_recommendation_button.setObjectName("biliRecommendTagsButton")
        recommendation_action_row.addWidget(self.tag_recommendation_button)
        self.tag_recommendation_apply_button = PushButton("应用建议标签")
        self.tag_recommendation_apply_button.setObjectName(
            "biliApplyRecommendedTagsButton"
        )
        self.tag_recommendation_apply_button.setEnabled(False)
        recommendation_action_row.addWidget(self.tag_recommendation_apply_button)
        tag_suggestions_layout.addLayout(recommendation_action_row)

        form.addRow("", tag_suggestions)

        self.tag_status_label = QLabel()
        self.tag_status_label.setObjectName("biliTagStatusLabel")
        self.tag_status_label.setProperty("muted", True)
        form.addRow("标签状态:", self.tag_status_label)

        self.tag_group_combo = ResponsiveComboBox()
        self.tag_group_combo.setObjectName("biliTagGroupCombo")
        self.tag_group_apply_button = PushButton("应用")
        self.tag_group_apply_button.setObjectName("biliTagGroupApplyButton")
        tag_group_row = QHBoxLayout()
        tag_group_row.addWidget(self.tag_group_combo, 1)
        tag_group_row.addWidget(self.tag_group_apply_button)
        form.addRow("标签组:", tag_group_row)

        # 简介带一个字数提示行：计数放在输入框正下方靠左，跟着输入实时刷新。
        description_column = QVBoxLayout()
        description_column.setContentsMargins(0, 0, 0, 0)
        description_column.setSpacing(4)
        self.description_edit = TextEdit()
        self.description_edit.setObjectName("biliDescriptionEdit")
        self.description_edit.setPlaceholderText("填写稿件简介")
        self.description_edit.setMinimumHeight(100)
        self.description_count_label = QLabel()
        self.description_count_label.setObjectName("biliDescriptionCountLabel")
        self.description_count_label.setProperty("muted", True)
        description_column.addWidget(self.description_edit)
        description_column.addWidget(
            self.description_count_label, 0, Qt.AlignLeft
        )
        form.addRow("稿件简介:", description_column)
        self.description_actions_layout = description_column
        self._add_issue_row(form, "description")

        self.dynamic_edit = TextEdit()
        self.dynamic_edit.setObjectName("biliDynamicEdit")
        self.dynamic_edit.setPlaceholderText("可选，填写投稿动态")
        self.dynamic_edit.setMinimumHeight(72)
        form.addRow("投稿动态:", self.dynamic_edit)

        self.open_subtitle_check = CheckBox("允许观众投稿字幕")
        self.open_subtitle_check.setObjectName("biliOpenSubtitleCheck")
        form.addRow("字幕设置:", self.open_subtitle_check)

        # CC subtitles are a *separate* interface from submission: bilibili's
        # submit endpoint carries no subtitle content, so these files are posted
        # after the archive exists and has transcoded.  The row above only
        # toggles "let viewers contribute subtitles" and is unrelated.
        self.subtitle_list = BiliSubtitleList()
        self.subtitle_list.setObjectName("biliSubtitleList")
        media_form.addRow("CC 字幕:", self.subtitle_list)
        self._add_issue_row(media_form, "subtitles")

        root.addWidget(self.media_section)
        root.addLayout(form)

        self.validation_label = QLabel()
        self.validation_label.setObjectName("biliValidationLabel")
        self.validation_label.setProperty("muted", True)
        self.validation_label.setWordWrap(True)
        self.validation_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        root.addWidget(self.validation_label)
        root.addStretch()

    def take_media_section(self) -> QWidget:
        """Detach the existing video and CC subtitle rows for page-level placement."""
        root = self.layout()
        if root is not None:
            root.removeWidget(self.media_section)
        return self.media_section

    def _load_defaults(self) -> None:
        self.tid_spin.setValue(self._settings.default_tid)
        self.set_categories(DEFAULT_ARCHIVE_CATEGORIES)
        self.set_tid(self._settings.default_tid)
        self.set_copyright(self._settings.default_copyright)
        self.source_edit.setText(self._settings.default_source)
        self.tags_edit.setText(format_tag_text(self._settings.default_tags))
        self.set_tag_groups(())

    def _connect_signals(self) -> None:
        self.video_browse_button.clicked.connect(self._browse_video)
        self.cover_browse_button.clicked.connect(self._browse_cover)
        self.cover_clear_button.clicked.connect(self._clear_cover)

        self.title_edit.textChanged.connect(self._on_title_changed)
        self.tags_edit.textChanged.connect(self._on_tags_changed)
        self.tag_group_apply_button.clicked.connect(self.apply_selected_tag_group)
        self.category_recommendation_button.clicked.connect(
            lambda: self.category_recommendation_requested.emit()
        )
        self.category_candidate_combo.currentIndexChanged.connect(
            self._on_category_candidate_changed
        )
        self.tag_recommendation_button.clicked.connect(
            lambda: self.tag_recommendation_requested.emit()
        )
        self.category_recommendation_apply_button.clicked.connect(
            self.apply_recommended_category
        )
        self.tag_recommendation_apply_button.clicked.connect(
            self.apply_recommended_tags
        )
        self.tag_candidate_edit.textEdited.connect(self._on_tag_candidate_edited)
        self.copyright_group.buttonClicked.connect(self._on_copyright_changed)
        self.parent_category_combo.currentIndexChanged.connect(
            self._on_parent_category_changed
        )
        self.category_combo.currentIndexChanged.connect(
            self._on_category_changed
        )
        self.tid_spin.valueChanged.connect(self._notify_changed)
        self.cover_path_edit.textChanged.connect(self._on_cover_path_changed)
        for edit in (
            self.video_path_edit,
            self.source_edit,
        ):
            edit.textChanged.connect(self._notify_changed)
        self.description_edit.textChanged.connect(self._on_description_changed)
        self.dynamic_edit.textChanged.connect(self._notify_changed)
        self.open_subtitle_check.toggled.connect(self._notify_changed)
        self.subtitle_list.changed.connect(self._on_subtitle_list_changed)
        theme_change_notifier().theme_changed.connect(self._refresh_derived_state)

    def _browse_video(self, *_args) -> None:
        selected, _selected_filter = FileDialog.getOpenFileName(
            self,
            "选择视频文件",
            self.video_path_edit.text(),
            VIDEO_FILTER,
        )
        if selected:
            self.video_path_edit.setText(selected)

    def _browse_cover(self, *_args) -> None:
        selected, _selected_filter = FileDialog.getOpenFileName(
            self,
            "选择封面文件",
            self.cover_path_edit.text(),
            COVER_FILTER,
        )
        if selected:
            self.cover_path_edit.setText(selected)

    @property
    def cover_path_manually_edited(self) -> bool:
        return self._cover_path_manually_edited

    def _on_cover_path_changed(self, *_args) -> None:
        if self._suppress_changed:
            return
        self._cover_path_manually_edited = True
        self._notify_changed()

    def _clear_cover(self, *_args) -> None:
        was_empty = not self.cover_path_edit.text()
        self._cover_path_manually_edited = True
        self.cover_path_edit.clear()
        if was_empty and not self._suppress_changed:
            self._notify_changed()

    def adopt_discovered_cover(self, path: str) -> bool:
        path = str(path or "").strip()
        if (
            not path
            or self.cover_path_edit.text().strip()
            or self._cover_path_manually_edited
        ):
            return False
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        try:
            self.cover_path_edit.setText(path)
        finally:
            self._suppress_changed = previous_suppression
        self._refresh_derived_state()
        if not previous_suppression:
            self.changed.emit()
        return True

    def _on_title_changed(self, *_args) -> None:
        self._update_title_count()
        self._notify_changed()
        if not self._suppress_changed:
            self.recommendation_content_changed.emit()

    def _on_tags_changed(self, *_args) -> None:
        self._update_tag_status()
        self._refresh_recommended_tag_buttons()
        self._notify_changed()

    def _on_description_changed(self, *_args) -> None:
        self._update_description_count()
        self._notify_changed()
        if not self._suppress_changed:
            self.recommendation_content_changed.emit()

    def _on_copyright_changed(self, *_args) -> None:
        self._update_source_visibility()
        self._notify_changed()

    def _on_subtitle_list_changed(self, *_args) -> None:
        if not self._suppress_changed:
            self._subtitle_list_manually_edited = True
        self._notify_changed()

    def _on_parent_category_changed(self, *_args) -> None:
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        self._populate_children(self.parent_category_combo.currentIndex())
        if not previous_suppression:
            self._sync_manual_tid()
        self._suppress_changed = previous_suppression
        self._refresh_category_recommendation()
        self._notify_changed()

    def _on_category_changed(self, *_args) -> None:
        if self._suppress_changed:
            return
        self._sync_manual_tid()
        self._refresh_category_recommendation()
        self._notify_changed()

    def _sync_manual_tid(self) -> None:
        tid = self.category_combo.currentData()
        if isinstance(tid, int) and tid > 0:
            previous_suppression = self._suppress_changed
            self._suppress_changed = True
            self.tid_spin.setValue(tid)
            self._suppress_changed = previous_suppression

    def _notify_changed(self, *_args) -> None:
        if self._suppress_changed:
            return
        self._refresh_validation()
        self.changed.emit()

    def _refresh_derived_state(self) -> None:
        self._update_title_count()
        self._update_description_count()
        self._update_tag_status()
        self._update_source_visibility()
        self._refresh_validation()

    def update_derived_text(self, title: str, description: str) -> bool:
        """Update only template-derived title and description fields."""
        title = str(title)
        description = str(description)
        title_changed = self.title_edit.text() != title
        description_changed = self.description_edit.toPlainText() != description
        if not title_changed and not description_changed:
            return False
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        title_was_blocked = self.title_edit.blockSignals(True) if title_changed else None
        description_was_blocked = (
            self.description_edit.blockSignals(True) if description_changed else None
        )
        try:
            if title_changed:
                self.title_edit.setText(title)
            if description_changed:
                self.description_edit.setPlainText(description)
        finally:
            if title_was_blocked is not None:
                self.title_edit.blockSignals(title_was_blocked)
            if description_was_blocked is not None:
                self.description_edit.blockSignals(description_was_blocked)
            self._suppress_changed = previous_suppression
        if title_changed:
            self._update_title_count()
        if description_changed:
            self._update_description_count()
        self._refresh_validation()
        return True

    def _update_title_count(self) -> None:
        self.title_count_label.setText(
            f"{len(self.title_edit.text())}/{MAX_TITLE_LENGTH}"
        )

    def _update_description_count(self) -> None:
        count = description_character_count(self.description_edit.toPlainText())
        if count > MAX_DESCRIPTION_LENGTH:
            self.description_count_label.setText(
                f"{count}/{MAX_DESCRIPTION_LENGTH} 字符，超出 "
                f"{count - MAX_DESCRIPTION_LENGTH} 字符，请删减后投稿"
            )
            self._set_limit_error_style(self.description_count_label, True)
        else:
            self.description_count_label.setText(
                f"{count}/{MAX_DESCRIPTION_LENGTH} 字符"
            )
            self._set_limit_error_style(self.description_count_label, False)

    def _update_tag_status(self) -> None:
        count = len(self._tags())
        if count > MAX_TAG_COUNT:
            self.tag_status_label.setText(
                f"{count}/{MAX_TAG_COUNT} 个标签，超出 "
                f"{count - MAX_TAG_COUNT} 个，请删减后投稿"
            )
            self._set_limit_error_style(self.tag_status_label, True)
        else:
            self.tag_status_label.setText(
                f"{count}/{MAX_TAG_COUNT} 个标签"
            )
            self._set_limit_error_style(self.tag_status_label, False)

    @staticmethod
    def _set_limit_error_style(label: QLabel, over_limit: bool) -> None:
        """Colour the always-visible gate using a contrast-safe theme variant."""
        label.setStyleSheet(
            "color: #ff6b6b;" if over_limit and isDarkTheme()
            else "color: #c42b1c;" if over_limit
            else ""
        )

    def _update_source_visibility(self) -> None:
        is_reprint = self.copyright() == 2
        self.source_edit.setEnabled(is_reprint)
        self.source_edit.setHidden(not is_reprint)
        if self.source_label is not None:
            self.source_label.setHidden(not is_reprint)

    def _tags(self) -> tuple[str, ...]:
        return parse_tag_text(self.tags_edit.text())

    def recommendation_text(self) -> tuple[str, str]:
        """Return the only two manuscript fields permitted in LLM prompts."""
        return self.title_edit.text(), self.description_edit.toPlainText()

    def recommendation_categories(self) -> tuple[tuple[int, str], ...]:
        """Return local leaf TIDs and their ``一级 / 二级`` display paths.

        The fallback "未收录分区" is deliberately absent: it is a local display
        aid for historical drafts, not part of the recommendation catalog.
        """
        result: list[tuple[int, str]] = []

        def collect(category: BiliCategory, path: tuple[str, ...]) -> None:
            if category.name == UNLISTED_PARENT_NAME:
                return
            current_path = (*path, category.name)
            if category.children:
                for child in category.children:
                    collect(child, current_path)
                return
            if category.tid > 0:
                result.append((category.tid, " / ".join(current_path)))

        for category in self._categories:
            collect(category, ())
        return tuple(result)

    def recommendation_tag_groups(self) -> tuple[TagGroup, ...]:
        """Return the current in-memory tag groups in stable request-local order."""
        return self._tag_groups

    def clear_recommendations(self) -> None:
        self._suggested_category_tid = None
        self._suggested_category_name = ""
        self._category_recommendation_state = "idle"
        self._category_candidate_manually_edited = False
        self._suggested_tag_groups = ()
        self._suggested_tags = ()
        self._tag_recommendation_state = "idle"
        self._tag_candidates_manually_edited = False
        self.recommended_tag_group_flow.set_buttons(())
        self.recommended_tag_flow.set_buttons(())
        self._set_candidate_tags_text("")
        self._refresh_category_recommendation()
        self._refresh_tag_recommendations()

    def recommendation_snapshot(self) -> dict[str, object]:
        """Session-only suggestion values shown for one upload form."""
        return {
            "category_tid": self._suggested_category_tid,
            "category_name": self._suggested_category_name,
            "category_state": self._category_recommendation_state,
            "category_manually_edited": self._category_candidate_manually_edited,
            "tag_groups": self._suggested_tag_groups,
            "tags": self._suggested_tags,
            "tag_state": self._tag_recommendation_state,
            "tags_manually_edited": self._tag_candidates_manually_edited,
        }

    def candidate_snapshot(self) -> ArchiveRecommendationSnapshot:
        """Return the unified, unapplied recommendation candidate state."""
        return ArchiveRecommendationSnapshot(
            category_tid=self._suggested_category_tid,
            category_name=self._suggested_category_name,
            category_state=self._category_recommendation_state,
            category_manually_edited=self._category_candidate_manually_edited,
            tag_groups=self._suggested_tag_groups,
            tags=self._suggested_tags,
            tag_state=self._tag_recommendation_state,
            tags_manually_edited=self._tag_candidates_manually_edited,
        )

    def restore_recommendation_snapshot(self, snapshot: dict[str, object]) -> None:
        """Restore a completed recommendation view after switching session records."""
        category_tid = snapshot.get("category_tid")
        self.set_category_recommendation(
            category_tid if isinstance(category_tid, int) else None,
            str(snapshot.get("category_name", "") or ""),
        )
        tag_groups = snapshot.get("tag_groups", ())
        tags = snapshot.get("tags", ())
        self.set_tag_recommendations(
            tag_groups if isinstance(tag_groups, (tuple, list)) else (),
            tags if isinstance(tags, (tuple, list)) else (),
        )
        self.set_category_recommendation_state(
            str(snapshot.get("category_state", "idle")), busy=False
        )
        self.set_tag_recommendation_state(
            str(snapshot.get("tag_state", "idle")), busy=False
        )
        self._category_candidate_manually_edited = bool(
            snapshot.get("category_manually_edited", False)
        )
        self._tag_candidates_manually_edited = bool(
            snapshot.get("tags_manually_edited", False)
        )
        self._refresh_category_recommendation()
        self._refresh_tag_recommendations()

    def restore_candidate_snapshot(
        self, snapshot: ArchiveRecommendationSnapshot
    ) -> None:
        """Restore the unified candidates without reviving an in-flight request."""
        self.set_category_recommendation(snapshot.category_tid, snapshot.category_name)
        self.set_tag_recommendations(snapshot.tag_groups, snapshot.tags)
        self.set_category_recommendation_state(snapshot.category_state, busy=False)
        self.set_tag_recommendation_state(snapshot.tag_state, busy=False)
        self._category_candidate_manually_edited = snapshot.category_manually_edited
        self._tag_candidates_manually_edited = snapshot.tags_manually_edited
        self._refresh_category_recommendation()
        self._refresh_tag_recommendations()

    def set_category_recommendation(
        self, tid: int | None, display_name: str = ""
    ) -> None:
        self._suggested_category_tid = (
            tid if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0 else None
        )
        rendered_name = display_name.strip() if isinstance(display_name, str) else ""
        if self._suggested_category_tid is not None and not rendered_name:
            rendered_name = next(
                (
                    name
                    for category_tid, name in self.recommendation_categories()
                    if category_tid == self._suggested_category_tid
                ),
                f"TID {self._suggested_category_tid}",
            )
        self._suggested_category_name = rendered_name
        self._category_candidate_manually_edited = False
        self._refresh_category_recommendation()

    def set_category_recommendation_state(
        self, state: str, *, busy: bool | None = None
    ) -> None:
        next_busy = state == "requesting" if busy is None else bool(busy)
        if (
            state == self._category_recommendation_state
            and next_busy == self._category_recommendation_busy
        ):
            return
        self._category_recommendation_state = state
        self._category_recommendation_busy = next_busy
        self._refresh_category_recommendation()
        if self._combined_recommendation_mode:
            self._refresh_tag_recommendations()

    def _refresh_category_recommendation(self) -> None:
        state = self._category_recommendation_state
        has_suggestion = self._suggested_category_tid is not None
        is_current = has_suggestion and self._suggested_category_tid == self._current_tid()
        if state == "requesting":
            text = "正在重新推荐分区…" if has_suggestion else "正在推荐分区…"
        elif state == "empty":
            text = "暂无合适建议"
        elif state == "failed":
            text = "推荐失败，请重新推荐"
        elif state == "cancelled":
            text = "推荐已取消，可重新推荐"
        elif has_suggestion:
            text = (
                "手动调整的候选分区"
                if self._category_candidate_manually_edited
                else "推荐分区" + ("（当前已选择）" if is_current else "")
            )
        else:
            text = "尚未推荐"
        self.category_recommendation_label.setText(text)
        previous_suppression = self._suppress_candidate_edit
        self._suppress_candidate_edit = True
        try:
            category_items = [("尚未推荐", None)]
            category_items.extend(
                (name, tid) for tid, name in self.recommendation_categories()
            )
            found_candidate = any(
                tid == self._suggested_category_tid
                for _name, tid in category_items
            )
            if has_suggestion and not found_candidate:
                category_items.append(
                    (
                        self._suggested_category_name
                        or f"TID {self._suggested_category_tid}",
                        self._suggested_category_tid,
                    )
                )
            current_items = [
                (
                    self.category_candidate_combo.itemText(index),
                    self.category_candidate_combo.itemData(index),
                )
                for index in range(self.category_candidate_combo.count())
            ]
            if current_items != category_items:
                self.category_candidate_combo.clear()
                for name, tid in category_items:
                    self.category_candidate_combo.addItem(name, userData=tid)
            selected_index = self.category_candidate_combo.findData(
                self._suggested_category_tid
            )
            next_index = selected_index if selected_index >= 0 else 0
            if self.category_candidate_combo.currentIndex() != next_index:
                self.category_candidate_combo.setCurrentIndex(next_index)
        finally:
            self._suppress_candidate_edit = previous_suppression
        if self._combined_recommendation_mode:
            self.category_recommendation_button.setText(
                "正在推荐…"
                if self._recommendation_request_busy()
                else "推荐分区和标签"
            )
        else:
            self.category_recommendation_button.setText(
                "重新推荐" if state not in {"idle", "requesting"} or has_suggestion else "推荐分区"
            )
        self.category_recommendation_button.setEnabled(
            not (
                self._recommendation_request_busy()
                if self._combined_recommendation_mode
                else self._category_recommendation_busy
            )
        )
        self.category_recommendation_apply_button.setEnabled(
            self._category_recommendation_is_applicable()
            and not is_current
            and not self._category_recommendation_busy
        )

    def _on_category_candidate_changed(self, index: int) -> None:
        if self._suppress_candidate_edit or index < 0:
            return
        tid = self.category_candidate_combo.itemData(index)
        if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
            self._suggested_category_tid = None
            self._suggested_category_name = ""
            self._category_candidate_manually_edited = True
            self._category_recommendation_state = "idle"
            self._refresh_category_recommendation()
            if not self._suppress_changed:
                self.changed.emit()
            return
        self._suggested_category_tid = tid
        self._suggested_category_name = self.category_candidate_combo.itemText(index)
        self._category_candidate_manually_edited = True
        if self._category_recommendation_state in {
            "idle",
            "empty",
            "failed",
            "cancelled",
        }:
            self._category_recommendation_state = "success"
        self._refresh_category_recommendation()
        if not self._suppress_changed:
            self.changed.emit()

    def _category_recommendation_is_applicable(self) -> bool:
        tid = self._suggested_category_tid
        if tid is None:
            return False
        if self._category_recommendation_state == "success":
            return True
        return (
            self._category_recommendation_state == "expired"
            and any(
                candidate_tid == tid
                for candidate_tid, _name in self.recommendation_categories()
            )
        )

    def apply_recommended_category(self, *_args) -> None:
        if not self._category_recommendation_is_applicable():
            return
        self.set_tid(self._suggested_category_tid)

    def apply_recommended_tags(self, *_args) -> None:
        if not self._tag_recommendation_is_applicable():
            return
        self._apply_tags(self._all_recommended_tags())

    def _tag_recommendation_is_applicable(self) -> bool:
        return (
            bool(self._all_recommended_tags())
            and self._tag_recommendation_state in {"success", "expired"}
            and not self._tag_recommendation_busy
        )

    def _all_recommended_tags(self) -> tuple[str, ...]:
        group_tags = tuple(
            tag for group in self._suggested_tag_groups for tag in group.tags
        )
        return merge_tags((), (*group_tags, *self._suggested_tags))

    def set_recommendation_candidates(
        self,
        tags: Iterable[str] = (),
        tid: int | None = None,
        *,
        category_name: str = "",
        tag_groups: Iterable[TagGroup] = (),
        category_state: str | None = None,
        tag_state: str | None = None,
    ) -> None:
        """Replace the one visible candidate set without applying it to final fields."""
        self.set_category_recommendation(tid, category_name)
        self.set_category_recommendation_state(
            category_state or ("success" if self._suggested_category_tid else "idle"),
            busy=False,
        )
        self.set_tag_recommendations(tag_groups, tags)
        self.set_tag_recommendation_state(
            tag_state or ("success" if self._suggested_tag_groups or self._suggested_tags else "idle"),
            busy=False,
        )

    def set_video_form_preview(
        self, tags: Iterable[str] = (), tid: int | None = None
    ) -> None:
        """Compatibility forwarder into the unified, unapplied candidate state."""
        self.set_recommendation_candidates(tags, tid)

    def apply_video_form_preview_tags(self, *_args) -> None:
        """Compatibility forwarder for the former duplicate preview action."""
        self.apply_recommended_tags(*_args)

    def apply_video_form_preview_category(self, *_args) -> None:
        """Compatibility forwarder for the former duplicate preview action."""
        self.apply_recommended_category(*_args)

    def set_tag_recommendations(
        self, groups: Iterable[TagGroup], tags: Iterable[str]
    ) -> None:
        suggested_groups: list[TagGroup] = []
        seen_group_keys: set[tuple[str, frozenset[str]]] = set()
        for group in groups:
            normalized_tags = merge_tags((), group.tags)
            if not normalized_tags:
                continue
            normalized_group = replace(group, tags=normalized_tags)
            group_key = (
                normalized_group.name,
                frozenset(tag_identity(tag) for tag in normalized_tags),
            )
            if group_key in seen_group_keys:
                continue
            seen_group_keys.add(group_key)
            suggested_groups.append(normalized_group)
        next_groups = tuple(suggested_groups)
        next_tags = merge_tags((), tags)[:MAX_TAG_COUNT]
        if next_groups == self._suggested_tag_groups and next_tags == self._suggested_tags:
            return
        self._suggested_tag_groups = next_groups
        self._suggested_tags = next_tags
        self._tag_candidates_manually_edited = False
        self._set_candidate_tags_text(format_tag_text(self._suggested_tags))
        group_buttons: list[RecommendationButton] = []
        for group in self._suggested_tag_groups:
            button = RecommendationButton(group.name)
            button.setObjectName("biliRecommendedTagGroupButton")
            button.setToolTip(f"{group.name}\n{format_tag_text(group.tags)}")
            button.clicked.connect(
                lambda _checked=False, selected=group: self.apply_recommended_tag_group(selected)
            )
            group_buttons.append(button)
        tag_buttons: list[RecommendationButton] = []
        for tag in self._suggested_tags:
            button = RecommendationButton(tag)
            button.setObjectName("biliRecommendedTagButton")
            button.clicked.connect(
                lambda _checked=False, selected=tag: self.apply_recommended_tag(selected)
            )
            tag_buttons.append(button)
        self.recommended_tag_group_flow.set_buttons(group_buttons)
        self.recommended_tag_flow.set_buttons(tag_buttons)
        self._refresh_tag_recommendations()

    def _set_candidate_tags_text(self, text: str) -> None:
        previous_suppression = self._suppress_candidate_edit
        self._suppress_candidate_edit = True
        try:
            self.tag_candidate_edit.setText(text)
        finally:
            self._suppress_candidate_edit = previous_suppression

    def _on_tag_candidate_edited(self, text: str) -> None:
        if self._suppress_candidate_edit:
            return
        candidate_tags = merge_tags((), parse_tag_text(text))[:MAX_TAG_COUNT]
        self._suggested_tags = candidate_tags
        self._tag_candidates_manually_edited = True
        normalized_text = format_tag_text(candidate_tags)
        if normalized_text != text:
            self._set_candidate_tags_text(normalized_text)
        if self._tag_recommendation_state in {
            "idle",
            "empty",
            "failed",
            "cancelled",
        }:
            self._tag_recommendation_state = "success" if candidate_tags else "idle"
        self._rebuild_recommended_tag_buttons()
        self._refresh_tag_recommendations()
        if not self._suppress_changed:
            self.changed.emit()

    def _rebuild_recommended_tag_buttons(self) -> None:
        tag_buttons: list[RecommendationButton] = []
        for tag in self._suggested_tags:
            button = RecommendationButton(tag)
            button.setObjectName("biliRecommendedTagButton")
            button.clicked.connect(
                lambda _checked=False, selected=tag: self.apply_recommended_tag(selected)
            )
            tag_buttons.append(button)
        self.recommended_tag_flow.set_buttons(tag_buttons)

    def set_tag_recommendation_state(
        self, state: str, *, busy: bool | None = None
    ) -> None:
        next_busy = state == "requesting" if busy is None else bool(busy)
        if (
            state == self._tag_recommendation_state
            and next_busy == self._tag_recommendation_busy
        ):
            return
        self._tag_recommendation_state = state
        self._tag_recommendation_busy = next_busy
        self._refresh_tag_recommendations()
        if self._combined_recommendation_mode:
            self._refresh_category_recommendation()

    def _refresh_tag_recommendations(self) -> None:
        state = self._tag_recommendation_state
        has_suggestions = bool(self._suggested_tag_groups or self._suggested_tags)
        if state == "requesting":
            group_text = "推荐标签组：正在重新推荐" if self._suggested_tag_groups else "推荐标签组：正在推荐"
            tag_text = "推荐标签：正在重新推荐" if self._suggested_tags else "推荐标签：正在推荐"
        elif state == "empty":
            group_text = "推荐标签组：暂无合适建议"
            tag_text = "推荐标签：暂无合适建议"
        elif state == "failed":
            group_text = "推荐标签组：推荐失败，请重新推荐"
            tag_text = "推荐标签：推荐失败，请重新推荐"
        elif state == "cancelled":
            group_text = "推荐标签组：推荐已取消，可重新推荐"
            tag_text = "推荐标签：推荐已取消，可重新推荐"
        elif has_suggestions:
            group_text = "推荐标签组：" if self._suggested_tag_groups else "推荐标签组：暂无合适建议"
            tag_text = "推荐标签：" if self._suggested_tags else "推荐标签：暂无合适建议"
        else:
            group_text = "推荐标签组：尚未推荐"
            tag_text = "推荐标签：尚未推荐"
        self.tag_group_recommendation_label.setText(group_text)
        self.tag_recommendation_label.setText(tag_text)
        self.tag_recommendation_button.setText(
            "重新推荐" if state not in {"idle", "requesting"} or has_suggestions else "推荐标签"
        )
        self.tag_recommendation_button.setEnabled(
            not (
                self._recommendation_request_busy()
                if self._combined_recommendation_mode
                else self._tag_recommendation_busy
            )
        )
        self._refresh_recommended_tag_buttons()

    def _recommendation_request_busy(self) -> bool:
        return self._category_recommendation_busy or self._tag_recommendation_busy

    def set_combined_recommendation_mode(self, enabled: bool) -> None:
        """Use the category action as one combined category-and-tag request."""
        self._combined_recommendation_mode = bool(enabled)
        self.tag_recommendation_button.setVisible(not self._combined_recommendation_mode)
        self.category_recommendation_button.setToolTip(
            "一次请求推荐分区和标签"
            if self._combined_recommendation_mode
            else "推荐分区"
        )
        self._refresh_category_recommendation()
        self._refresh_tag_recommendations()

    def _refresh_recommended_tag_buttons(self) -> None:
        allowed = (
            self._tag_recommendation_state in {"success", "expired"}
            and not self._tag_recommendation_busy
        )
        current = {tag_identity(tag) for tag in self._tags()}
        has_unapplied_suggestions = any(
            tag_identity(tag) not in current for tag in self._all_recommended_tags()
        )
        self.tag_recommendation_apply_button.setEnabled(
            allowed and has_unapplied_suggestions
        )
        for group, button in zip(
            self._suggested_tag_groups, self.recommended_tag_group_flow.buttons()
        ):
            applied = {
                tag_identity(tag) for tag in group.tags
            }.issubset(current)
            label = f"{group.name}（已添加）" if applied else group.name
            button.setText(label)
            button.setToolTip(f"{label}\n{format_tag_text(group.tags)}")
            button.setEnabled(allowed and not applied)
        for tag, button in zip(self._suggested_tags, self.recommended_tag_flow.buttons()):
            applied = tag_identity(tag) in current
            button.setText(f"{tag}（已添加）" if applied else tag)
            button.setToolTip(button.text())
            button.setEnabled(allowed and not applied)

    def apply_recommended_tag_group(self, group: TagGroup) -> None:
        self._apply_tags(group.tags)

    def apply_recommended_tag(self, tag: str) -> None:
        self._apply_tags((tag,))

    def _apply_tags(self, incoming: Iterable[str]) -> None:
        merged = merge_tags(self._tags(), incoming)
        text = format_tag_text(merged)
        if text != self.tags_edit.text():
            self.tags_edit.setText(text)

    def set_tag_groups(self, groups: Iterable[TagGroup]) -> None:
        """接收视频表单页做好的标签组。空列表时整行禁用并说明去哪儿做。"""
        next_groups = tuple(groups)
        if self._tag_groups_initialized and next_groups == self._tag_groups:
            return
        selected_index = self.tag_group_combo.currentIndex()
        selected_group = (
            self._tag_groups[selected_index]
            if 0 <= selected_index < len(self._tag_groups)
            else None
        )
        self._tag_groups = next_groups
        self._tag_groups_initialized = True
        self.tag_group_combo.blockSignals(True)
        self.tag_group_combo.clear()
        for group in self._tag_groups:
            self.tag_group_combo.addItem(group.name)
        if self._tag_groups:
            default_index = next(
                (
                    index
                    for index, group in enumerate(self._tag_groups)
                    if group.is_default
                ),
                0,
            )
            restored_index = -1
            if selected_group is not None:
                restored_index = next(
                    (
                        index
                        for index, group in enumerate(self._tag_groups)
                        if group == selected_group
                    ),
                    -1,
                )
                if (
                    restored_index < 0
                    and 0 <= selected_index < len(self._tag_groups)
                    and self._tag_groups[selected_index].tags == selected_group.tags
                ):
                    restored_index = selected_index
                if restored_index < 0:
                    restored_index = next(
                        (
                            index
                            for index, group in enumerate(self._tag_groups)
                            if group.name == selected_group.name
                        ),
                        -1,
                    )
                if restored_index < 0:
                    restored_index = next(
                        (
                            index
                            for index, group in enumerate(self._tag_groups)
                            if group.tags == selected_group.tags
                        ),
                        -1,
                    )
            self.tag_group_combo.setCurrentIndex(
                restored_index if restored_index >= 0 else default_index
            )
        self.tag_group_combo.blockSignals(False)
        has_groups = bool(self._tag_groups)
        self.tag_group_combo.setEnabled(has_groups)
        self.tag_group_apply_button.setEnabled(has_groups)
        if not has_groups:
            self.tag_group_combo.setPlaceholderText("尚未创建标签组")
        tooltip = "" if has_groups else "标签组在「模板与标签组」中创建。"
        self.tag_group_combo.setToolTip(tooltip)
        self.tag_group_apply_button.setToolTip(tooltip)
        self.tag_groups_changed.emit()

    def apply_selected_tag_group(self, *_args) -> None:
        """把选中的标签组追加到标签框。

        追加而不是覆盖：用户临时手输的标签不该因为点一下应用就没了。重复项由
        ``merge_tags`` 去掉，超出 12 个由既有的标签状态行报警——这里不新增
        校验路径。
        """
        index = self.tag_group_combo.currentIndex()
        if not 0 <= index < len(self._tag_groups):
            return
        merged = merge_tags(self._tags(), self._tag_groups[index].tags)
        text = format_tag_text(merged)
        if text == self.tags_edit.text():
            return
        # setText 会走到既有的 _on_tags_changed（刷新标签状态 + changed 信号）。
        self.tags_edit.setText(text)

    def archive_meta(self) -> ArchiveMeta:
        """Return normalized metadata without contacting Bilibili."""
        copyright_value = self.copyright()
        return normalize_archive_meta(
            ArchiveMeta(
                title=self.title_edit.text(),
                tid=self._current_tid(),
                tags=self._tags(),
                copyright=copyright_value,
                source=self.source_edit.text() if copyright_value == 2 else "",
                desc=self.description_edit.toPlainText(),
                dynamic=self.dynamic_edit.toPlainText(),
                cover_path=self.cover_path_edit.text().strip(),
                dtime=self._dtime,
                open_subtitle=self.open_subtitle_check.isChecked(),
            )
        )

    def selection(self) -> UploadSelection:
        """Return the local file selection without transport overrides."""
        return UploadSelection(
            video_path=self.video_path_edit.text().strip(),
            line=self._upload_line,
            threads=self._upload_threads,
            subtitles=self.subtitle_list.tracks(),
        )

    def session_snapshot(self) -> ArchiveFormSessionSnapshot:
        """Capture all form, subtitle-discovery, and unapplied candidate state."""
        meta = replace(self.archive_meta(), dtime=self._dtime)
        return ArchiveFormSessionSnapshot(
            meta=meta,
            selection=self.selection(),
            subtitle_target_language=self._seed_subtitle_lan,
            subtitle_source_language=self._seed_source_subtitle_lan,
            seeded_subtitle_paths=tuple(sorted(self._seeded_subtitle_paths)),
            subtitle_list_manually_edited=self._subtitle_list_manually_edited,
            candidates=self.candidate_snapshot(),
            selected_tag_group_index=self.tag_group_combo.currentIndex(),
            cover_path_manually_edited=self._cover_path_manually_edited,
        )

    def restore_session_snapshot(
        self, snapshot: ArchiveFormSessionSnapshot
    ) -> None:
        """Restore one complete session without exposing internal subtitle fields."""
        if not isinstance(snapshot, ArchiveFormSessionSnapshot):
            raise TypeError("snapshot must be an ArchiveFormSessionSnapshot")
        before = self.session_snapshot()
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        try:
            self.restore_submission(
                snapshot.meta,
                snapshot.selection,
                seeded_subtitle_paths=snapshot.seeded_subtitle_paths,
                subtitle_list_manually_edited=snapshot.subtitle_list_manually_edited,
                cover_path_manually_edited=snapshot.cover_path_manually_edited,
            )
            # Session snapshots store Bilibili codes directly, unlike the legacy
            # restore_submission arguments which accept settings display names.
            self._seed_subtitle_lan = snapshot.subtitle_target_language
            self._seed_source_subtitle_lan = snapshot.subtitle_source_language
            self.restore_candidate_snapshot(snapshot.candidates)
            if 0 <= snapshot.selected_tag_group_index < self.tag_group_combo.count():
                self.tag_group_combo.setCurrentIndex(snapshot.selected_tag_group_index)
        finally:
            self._suppress_changed = previous_suppression
        if not previous_suppression and self.session_snapshot() != before:
            self.changed.emit()

    def subtitle_discovery_context(self) -> tuple[str, str, bool]:
        """Return language hints and whether automatic subtitle discovery may add rows."""
        return (
            self._seed_subtitle_lan,
            self._seed_source_subtitle_lan,
            not self._subtitle_list_manually_edited,
        )

    def restore_submission(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        target_lang: str = "",
        source_lang: str = "",
        seeded_subtitle_paths: Iterable[str] = (),
        subtitle_list_manually_edited: bool = True,
        cover_path_manually_edited: bool = True,
    ) -> None:
        """Restore one session record or explicit draft without firing partial updates."""
        self.set_subtitle_discovery_languages(
            target_lang=target_lang,
            source_lang=source_lang,
        )
        before = self._submission_state()
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        try:
            self._dtime = meta.dtime
            self._upload_line = selection.line
            self._upload_threads = selection.threads
            self.video_path_edit.setText(selection.video_path)
            self.cover_path_edit.setText(meta.cover_path)
            self._cover_path_manually_edited = bool(cover_path_manually_edited)
            self.title_edit.setText(meta.title)
            self.description_edit.setPlainText(meta.desc)
            self.source_edit.setText(meta.source)
            self.tags_edit.setText(format_tag_text(meta.tags))
            self.dynamic_edit.setPlainText(meta.dynamic)
            self.open_subtitle_check.setChecked(meta.open_subtitle)
            self.subtitle_list.set_tracks(selection.subtitles)
            self.set_copyright(meta.copyright)
            self.set_tid(meta.tid)
            if self.archive_meta().tid != meta.tid:
                self.set_categories(())
                self.set_tid(meta.tid)
            self._seeded_subtitle_paths = {
                os.path.normcase(str(path)) for path in seeded_subtitle_paths if path
            }
            self._subtitle_list_manually_edited = bool(
                subtitle_list_manually_edited
            )
        finally:
            self._suppress_changed = previous_suppression
        self._refresh_derived_state()
        if not previous_suppression and self._submission_state() != before:
            self.changed.emit()

    def set_subtitle_discovery_languages(
        self, *, target_lang: str, source_lang: str
    ) -> None:
        self._seed_subtitle_lan = subtitle_language_for(target_lang)
        source_lan = subtitle_language_for(source_lang)
        self._seed_source_subtitle_lan = (
            source_lan if source_lan != self._seed_subtitle_lan else ""
        )

    @classmethod
    def discovered_subtitle_tracks(
        cls,
        video_path: str,
        paths: Iterable[str],
        existing: Iterable[SubtitleTrack],
        *,
        target_lan: str,
        source_lan: str,
        allowed: bool,
    ) -> tuple[SubtitleTrack, ...]:
        """Add uniquely identified translated/source tracks without replacing edits."""
        current = list(existing)
        if not allowed or not video_path:
            return tuple(current)
        source_stem = Path(video_path).stem
        candidates: list[Path] = []
        for raw in paths:
            candidate = Path(raw)
            if cls._is_usable_subtitle(candidate):
                candidates.append(candidate)
        path_counts: dict[str, int] = {}
        for candidate in candidates:
            path_counts[os.path.normcase(candidate.name)] = (
                path_counts.get(os.path.normcase(candidate.name), 0) + 1
            )
        taken_paths = {os.path.normcase(track.path) for track in current}
        taken_languages = {track.lan for track in current}
        for lan, is_translation in ((target_lan, True), (source_lan, False)):
            if not is_translation and not lan:
                continue
            if lan and lan in taken_languages:
                continue
            matches = [
                candidate
                for candidate in candidates
                if looks_like_translation_of(candidate.name, source_stem)
                == is_translation
                and os.path.normcase(str(candidate)) not in taken_paths
                and path_counts.get(os.path.normcase(candidate.name), 0) == 1
            ]
            # More than one plausible file is ambiguous; leave the row for the
            # user instead of treating filesystem sort order as intent.
            if len(matches) != 1:
                continue
            rendered = str(matches[0])
            current.append(SubtitleTrack(path=rendered, lan=lan))
            taken_paths.add(os.path.normcase(rendered))
            taken_languages.add(lan)
        return tuple(current)

    def validation(self) -> ValidationResult:
        """Combine metadata validation with local file checks."""
        result = self.validate_snapshot(self.archive_meta(), self.selection())
        self.show_validation(result)
        return result

    @classmethod
    def validate_snapshot(
        cls,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        check_files: bool = True,
    ) -> ValidationResult:
        """Validate immutable snapshots, optionally probing their local files."""
        return validate_snapshot(
            meta, selection, check_files=check_files, probe=cls._file_error
        )

    @classmethod
    def _snapshot_file_errors(
        cls,
        video_path: str,
        cover_path: str,
        subtitles: tuple[SubtitleTrack, ...] = (),
        *,
        check_files: bool,
    ) -> tuple[str, ...]:
        return snapshot_file_errors(
            video_path, cover_path, subtitles, check_files=check_files,
            probe=cls._file_error,
        )

    @staticmethod
    def _file_error(raw_path: str, kind: str) -> str | None:
        return file_error(raw_path, kind)

    def show_validation(self, result: ValidationResult) -> None:
        """Render a result produced on either side of a worker boundary."""
        self._show_field_issues(result.errors)
        if result.errors:
            self.validation_label.setText(
                "请修正以下问题：\n" + "\n".join(result.errors)
            )
        elif result.warnings:
            self.validation_label.setText(
                "可以提交。提示：\n" + "\n".join(result.warnings)
            )
        else:
            self.validation_label.setText("校验通过，可以提交。")
        self.validation_changed.emit(result)

    def _add_issue_row(self, form: QFormLayout, field: str) -> None:
        label = QLabel()
        label.setObjectName(f"biliFieldIssue_{field}")
        label.setWordWrap(True)
        label.setTextFormat(Qt.PlainText)
        label.setProperty("muted", True)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        label.hide()
        form.addRow("", label)
        self._field_issue_labels[field] = label

    def _show_field_issues(self, errors: tuple[str, ...]) -> None:
        fields = (
            ("video", ("视频",), self.video_path_edit),
            ("cover", ("封面",), self.cover_path_edit),
            ("title", ("标题",), self.title_edit),
            ("category", ("分区",), self.category_combo),
            ("copyright", ("版权",), self._copyright_issue_target),
            ("source", ("转载来源",), self.source_edit),
            ("tags", ("标签",), self.tags_edit),
            ("description", ("简介",), self.description_edit),
            ("subtitles", ("字幕",), self.subtitle_list),
        )
        messages = {key: [] for key, _words, _widget in fields}
        unmatched = False
        for error in errors:
            # File paths and user text may contain other field names. Match
            # only the validator's prefix, before any echoed path/tag value.
            prefix = error.split("：", 1)[0]
            for key, words, _widget in fields:
                if any(word in prefix for word in words):
                    messages[key].append(error)
                    break
            else:
                unmatched = True
        targets = []
        for key, _words, widget in fields:
            text = "\n".join(messages[key])
            label = self._field_issue_labels[key]
            label.setText("待修正：" + text if text else "")
            label.setVisible(bool(text))
            widget.setAccessibleDescription(text)
            if text:
                targets.append(widget)
        if unmatched:
            targets.append(self.validation_label)
        self._validation_targets = tuple(targets)

    def validation_targets(self) -> tuple[QWidget, ...]:
        return self._validation_targets

    def _refresh_validation(self) -> None:
        # Typing must never probe a removable drive or UNC path.
        self.show_validation(
            self.validate_snapshot(
                self.archive_meta(),
                self.selection(),
                check_files=False,
            )
        )

    def set_seed(
        self,
        video_path: str = "",
        title: str = "",
        desc: str = "",
        source: str = "",
        cover_path: str | None = None,
        target_lang: str = "",
        source_lang: str = "",
        submission_tags: Iterable[str] | None = None,
        tid: int | None = None,
    ) -> None:
        """Apply metadata handed off by an earlier local workflow."""
        self.set_subtitle_discovery_languages(
            target_lang=target_lang,
            source_lang=source_lang,
        )
        self._cover_path_manually_edited = bool(
            cover_path is not None and str(cover_path).strip()
        )
        before = self._submission_state()
        self._suppress_changed = True
        self._dtime = None
        self._upload_line = None
        self._upload_threads = None
        self.video_path_edit.setText(video_path)
        if cover_path is not None:
            self.cover_path_edit.setText(cover_path)
        self.title_edit.setText(title)
        self.description_edit.setPlainText(desc)
        self.source_edit.setText(source)
        default_group = next(
            (group for group in self._tag_groups if group.is_default), None
        )
        self.tags_edit.setText(
            format_tag_text(
                parse_tag_text(format_tag_text(submission_tags))
                if submission_tags is not None
                else default_group.tags if default_group is not None else ()
            )
        )
        if tid is not None:
            self.set_tid(tid)
        self._seed_subtitles(video_path)
        self._subtitle_list_manually_edited = False
        self._suppress_changed = False
        self._refresh_derived_state()
        if self._submission_state() != before:
            self.changed.emit()

    def _seed_subtitles(self, video_path: str) -> None:
        """Pre-fill the subtitles sitting next to the handed-off video.

        Two tracks, in that order: ``译文_<stem>.srt`` (this project's own fallback
        naming for the translation, so it is known to be in the settings' target
        language) and the sibling ``<stem>.srt``, which is the *source* transcript
        in the settings' source language.  Neither language is written in the
        filename -- both come from the handoff, and a language the settings page
        offers but bilibili does not accept seeds an empty combo rather than a
        mislabelled track.

        This only sees the video's own directory.  A translation that was renamed
        (「{译名}_{原文件名}.srt」) or moved by 打包导出 is found by the recursive
        search instead -- see :meth:`adopt_discovered_subtitles`.
        """
        self.subtitle_list.clear()
        self._seeded_subtitle_paths = set()
        raw = (video_path or "").strip()
        if not raw:
            return
        try:
            video = Path(raw).expanduser()
            translated = video.with_name(f"译文_{video.stem}.srt")
            if self._is_usable_subtitle(translated):
                self.subtitle_list.add_row(
                    lan=self._seed_subtitle_lan, path=str(translated)
                )
                self._seeded_subtitle_paths.add(os.path.normcase(str(translated)))
            original = video.with_name(f"{video.stem}.srt")
            if self._seed_source_subtitle_lan and self._is_usable_subtitle(original):
                self.subtitle_list.add_row(
                    lan=self._seed_source_subtitle_lan, path=str(original)
                )
                self._seeded_subtitle_paths.add(os.path.normcase(str(original)))
        except OSError:
            # A removable drive or UNC path that went away is not worth a dialog.
            return

    def seed_adjacent_subtitles(self, video_path: str) -> tuple[SubtitleTrack, ...]:
        """Seed conventional sibling tracks as automatic choices for a new record."""
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        try:
            self._seed_subtitles(video_path)
            self._subtitle_list_manually_edited = False
        finally:
            self._suppress_changed = previous_suppression
        self._refresh_derived_state()
        return self.subtitle_list.tracks()

    @staticmethod
    def _is_usable_subtitle(path: Path) -> bool:
        """A readable, non-empty file.  An empty ``.srt`` uploads as nothing."""
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def adopt_discovered_subtitles(
        self,
        video_path: str,
        paths: Iterable[str],
        *,
        manual: bool = False,
    ) -> int:
        """Adopt the 译文 and 原文 subtitles found by the recursive stem search.

        Called from a background search, so everything it assumes may have moved
        on. Automatic discovery leaves the list alone after a user edit. An
        explicit refresh may fill vacant languages, but never replaces a chosen
        track. At most one row per language is added because a second row in the
        same language is an error
        :meth:`BiliSubtitleList.errors` would then complain about.

        Which file is which is decided by :func:`looks_like_translation_of` rather
        than by "is it named like the video": the downloaded source transcript
        usually carries a language suffix (``<视频名>.en-US.srt``) and would
        otherwise be taken for a translation *and sort ahead of it*, which is
        exactly how the original ends up posted under the target language.  The
        原文 row is added only when the handoff carried a source language bilibili
        accepts -- an unlabelled track is worse than a missing one.
        """
        if self.video_path_edit.text().strip() != (video_path or "").strip():
            return 0
        existing = self.subtitle_list.tracks()
        taken_paths = {os.path.normcase(track.path) for track in existing}
        if not manual and (
            self._subtitle_list_manually_edited
            or taken_paths - self._seeded_subtitle_paths
        ):
            # 有一行是用户自己挑的：整张表单交给他，搜索结果一条都不补。
            return 0
        updated = self.discovered_subtitle_tracks(
            video_path,
            paths,
            existing,
            target_lan=self._seed_subtitle_lan,
            source_lan=self._seed_source_subtitle_lan,
            allowed=True,
        )
        additions = updated[len(existing):]
        if not additions:
            return 0
        before = self._submission_state()
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        for track in additions:
            self.subtitle_list.add_row(lan=track.lan, path=track.path)
            self._seeded_subtitle_paths.add(os.path.normcase(track.path))
        self._suppress_changed = previous_suppression
        self._refresh_derived_state()
        if self._submission_state() != before:
            self.changed.emit()
        return len(additions)

    def adopt_relocated_files(
        self,
        video_path: str,
        cover_path: str,
        subtitles: Iterable[SubtitleTrack],
    ) -> None:
        """Point the form at files that moved after it was filled in.

        The submission preflight re-finds a video, cover or subtitle that 打包导出
        moved out from under the form; this writes the result back so the user sees
        where the upload is actually reading from, instead of a path the queue
        silently corrected.  Paths seeded by :meth:`_seed_subtitles` stay marked as
        seeded across the move -- a relocation is not the user picking a row, and
        forgetting that would freeze out a later discovery.
        """
        subtitles = tuple(subtitles)
        changed_paths = (
            self.video_path_edit.text().strip() != video_path
            or self.cover_path_edit.text().strip() != cover_path
            or self.subtitle_list.tracks() != subtitles
        )
        if not changed_paths:
            return
        before = self._submission_state()
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        try:
            self.video_path_edit.setText(video_path)
            self.cover_path_edit.setText(cover_path)
            seeded = self._seeded_subtitle_paths
            for track in self.subtitle_list.tracks():
                seeded.discard(os.path.normcase(track.path))
            self.subtitle_list.set_tracks(subtitles)
            for track in subtitles:
                seeded.add(os.path.normcase(track.path))
        finally:
            self._suppress_changed = previous_suppression
        self._refresh_derived_state()
        if self._submission_state() != before:
            self.changed.emit()

    def set_categories(self, categories: Iterable[object]) -> None:
        """Replace the offline category catalog with sanitized nodes or tuples."""
        before = self._submission_state()
        desired_tid = self._current_tid()
        sanitized = tuple(
            category
            for item in categories
            if (category := self._coerce_category(item)) is not None
        )
        # Names are the only partition affordance: fall back to the built-in
        # catalog instead of ever exposing a raw TID field.
        if not sanitized:
            sanitized = DEFAULT_ARCHIVE_CATEGORIES

        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        self._categories = sanitized
        self.parent_category_combo.clear()
        self.category_combo.clear()
        for category in sanitized:
            self.parent_category_combo.addItem(category.name, userData=category.tid)
        self._set_category_mode(True)
        self.parent_category_combo.setCurrentIndex(0)
        self._populate_children(0)
        self._select_category_tid(desired_tid)
        self._suppress_changed = previous_suppression
        self._refresh_validation()
        self._refresh_category_recommendation()
        self.category_catalog_changed.emit()
        if not previous_suppression and self._submission_state() != before:
            self.changed.emit()

    def set_tid(self, tid: int) -> None:
        """Set a preferred TID and select it in the current catalog if available."""
        if isinstance(tid, bool):
            return
        try:
            requested_tid = int(tid)
        except (TypeError, ValueError):
            return
        if requested_tid <= 0:
            return

        before = self._submission_state()
        previous_suppression = self._suppress_changed
        self._suppress_changed = True
        self.tid_spin.setValue(requested_tid)
        if not self._select_category_tid(requested_tid):
            self._adopt_unlisted_tid(requested_tid)
        self._suppress_changed = previous_suppression
        self._refresh_validation()
        self._refresh_category_recommendation()
        if not previous_suppression and self._submission_state() != before:
            self.changed.emit()

    def copyright(self) -> int:
        """Return the selected Bilibili copyright value (1 original, 2 reprint)."""
        checked = self.copyright_group.checkedId()
        return checked if checked in (1, 2) else 2

    def set_copyright(self, value: int) -> None:
        """Select a copyright value without exposing widget-specific semantics."""
        button = self.copyright_group.button(1 if value == 1 else 2)
        if button is not None:
            button.setChecked(True)
        if hasattr(self, "source_edit"):
            self._update_source_visibility()

    def _set_category_mode(self, has_categories: bool) -> None:
        self.parent_category_combo.setHidden(not has_categories)
        self.category_combo.setHidden(not has_categories)
        if self.parent_category_label is not None:
            self.parent_category_label.setHidden(not has_categories)
        if self.category_label is not None:
            self.category_label.setHidden(not has_categories)
        self.tid_spin.setHidden(True)

    def _adopt_unlisted_tid(self, tid: int) -> None:
        """Represent a TID missing from the catalog as a named catalog entry."""
        if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
            return
        unlisted = BiliCategory(
            tid=tid,
            name=UNLISTED_PARENT_NAME,
            children=(BiliCategory(tid=tid, name=f"未收录分区（TID {tid}）"),),
        )
        self._categories = (*self._categories, unlisted)
        self.parent_category_combo.addItem(unlisted.name, userData=unlisted.tid)
        self.parent_category_combo.setCurrentIndex(
            self.parent_category_combo.count() - 1
        )
        self._populate_children(len(self._categories) - 1)

    def category_display_name(self) -> str:
        """Return the selected partition as ``一级 / 二级`` for confirmations."""
        parent_index = self.parent_category_combo.currentIndex()
        child_name = self.category_combo.currentText().strip()
        if not 0 <= parent_index < len(self._categories):
            return child_name or f"TID {self._current_tid()}"
        parent_name = self._categories[parent_index].name
        if not child_name or child_name == parent_name:
            return parent_name
        return f"{parent_name} / {child_name}"

    def _populate_children(self, parent_index: int) -> None:
        self.category_combo.clear()
        if not 0 <= parent_index < len(self._categories):
            return
        parent = self._categories[parent_index]
        children = parent.children or (parent,)
        for child in children:
            self.category_combo.addItem(child.name, userData=child.tid)
        if children:
            self.category_combo.setCurrentIndex(0)

    def _select_category_tid(self, tid: int) -> bool:
        for parent_index, parent in enumerate(self._categories):
            children = parent.children or (parent,)
            for child_index, child in enumerate(children):
                if child.tid != tid:
                    continue
                self.parent_category_combo.setCurrentIndex(parent_index)
                self._populate_children(parent_index)
                self.category_combo.setCurrentIndex(child_index)
                return True
        return False

    def _current_tid(self) -> int:
        if self._categories:
            tid = self.category_combo.currentData()
            if isinstance(tid, int) and tid > 0:
                return tid
        return self.tid_spin.value()

    @classmethod
    def _coerce_category(cls, value: object) -> BiliCategory | None:
        if isinstance(value, BiliCategory) or (
            hasattr(value, "tid") and hasattr(value, "name")
        ):
            raw_tid = value.tid
            raw_name = value.name
            raw_children: object = getattr(value, "children", ())
        elif isinstance(value, (tuple, list)) and len(value) in (2, 3):
            if len(value) == 2 and isinstance(value[0], str):
                raw_tid = 0
                raw_name, raw_children = value
            else:
                raw_tid, raw_name = value[0], value[1]
                raw_children = value[2] if len(value) == 3 else ()
        else:
            return None

        if isinstance(raw_tid, bool):
            return None
        try:
            tid = int(raw_tid)
        except (TypeError, ValueError):
            return None
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name or tid < 0:
            return None

        if isinstance(raw_children, (str, bytes)):
            return None
        try:
            children = tuple(
                child
                for item in raw_children
                if (child := cls._coerce_category(item)) is not None
                and child.tid > 0
            )
        except TypeError:
            return None
        if tid == 0 and not children:
            return None
        return BiliCategory(tid=tid, name=name, children=children)

    def _submission_state(self) -> tuple[object, ...]:
        return (
            self.selection(),
            self.archive_meta(),
            self._dtime,
            self._upload_line,
            self._upload_threads,
        )
