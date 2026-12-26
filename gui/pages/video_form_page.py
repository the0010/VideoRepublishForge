from __future__ import annotations

import os
import string
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from PyQt5.QtCore import QEvent, Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import (
    QApplication,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CheckBox,
    InfoBar,
    LineEdit,
    PushButton,
    SimpleCardWidget,
    TextEdit,
)

from gui.components.responsive_widgets import ResponsiveComboBox
from gui.fluent_dialogs import ask
from gui.design_tokens import PAGE_CONTENT_MARGINS, PAGE_SECTION_SPACING
from core.bili_recommendations import CategoryCandidate, TagGroupCandidate, VideoSubmissionRecommendation
from media_sink.bili.default_categories import DEFAULT_ARCHIVE_CATEGORIES
from media_sink.models import MAX_TAG_COUNT, MAX_TAG_LENGTH
from media_source.embedded_metadata import VideoMetadata
from subforge_app.submission_templates import render_template, unknown_placeholders
from subforge_app.tag_groups import (
    MAX_TAG_GROUP_COUNT,
    TagGroup,
    format_tag_text,
    load_tag_groups,
    merge_tags,
    parse_tag_text,
    tag_groups_to_mapping,
    unique_group_name,
)

_TEMPLATE_VARIABLES = ("name", "handle", "title", "TRtitle", "url", "desc")

#: 新建标签组时的基础名，重名由 ``unique_group_name`` 追加序号。
_NEW_TAG_GROUP_NAME = "标签组"


def _wrap_layout(layout) -> QWidget:
    wrapper = QWidget()
    wrapper.setLayout(layout)
    return wrapper


class VideoFormPage(QWidget):
    """Collect discovered video metadata into an editable, copyable form."""

    # (request token, title) pins the result to one generation of one record.
    # The token stays a string so the existing main-window relay remains valid.
    translate_title_requested = Signal(str, str)
    missing_titles_detected = Signal()
    bili_upload_requested = Signal(str, str, str, str, str, object, object, int)
    # 标签组在本页制作、在 B 站投稿页只读使用；载荷是 tuple[TagGroup, ...]。
    tag_groups_changed = Signal(object)
    _TITLE_REQUEST_PREFIX = "video-title:"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("videoFormInterface")
        self._records: dict[str, VideoMetadata] = {}
        self._edits: dict[str, dict[str, str]] = {}
        # Every key a record was ever known by -> the key it lives under now.
        # A record is first keyed by its URL and re-keyed to the downloaded
        # media path, but an async title translation still carries the key it
        # was requested with; without this it would create an orphan edit the
        # visible form can never show.
        self._key_aliases: dict[str, str] = {}
        self._record_generations: dict[str, int] = {}
        self._record_submission_revisions: dict[str, int] = {}
        self._tag_groups_revision = 0
        self._templates_revision = 0
        self._title_requests: dict[str, tuple[str, int]] = {}
        self._title_request_snapshots: dict[str, dict[str, object]] = {}
        self._automatic_title_sources: dict[str, str] = {}
        # Videos with a translation in flight, stored under the key the request
        # was made with (see ``_resolve_key`` for why that is not necessarily
        # the key the record lives under by the time the result arrives).  It
        # is a set rather than a flag because several videos may translate at
        # once; only the visible one drives the button.
        self._pending_title_keys: set[str] = set()
        self._next_generation = 0
        self._next_title_request = 0
        self._current_key: str | None = None
        self._tag_groups: list[TagGroup] = []
        self._submission_recommendations: dict[str, VideoSubmissionRecommendation] = {}
        self._manual_submission_tags: set[str] = set()
        self._manual_submission_categories: set[str] = set()
        self._suppress_submission_preview_sync = False
        self._applying_submission_result = False
        self._default_category_tid = 122
        self._local_category_candidates = self._build_local_category_candidates()
        self._current_tag_group = -1
        # 回填控件时挡住 textChanged/currentIndexChanged，避免把「程序在填」
        # 当成「用户在改」而写回内存。
        self._suppress_tag_group_sync = False
        self._last_template_widget: QWidget | None = None
        self._record_dependent_widgets: list[QWidget] = []
        self._build_ui()
        self._update_empty_state()
        self._refresh_preview()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(*PAGE_CONTENT_MARGINS)
        layout.setSpacing(PAGE_SECTION_SPACING)
        layout.addWidget(self._build_selector_card())
        layout.addWidget(self._build_fields_card())
        # 标签组与标签预览共用左侧大卡片，分区预览作为同一行的独立卡片。
        preview_row = QHBoxLayout()
        preview_row.setSpacing(10)
        preview_row.addWidget(self._build_tag_group_card(), 3)
        preview_row.addWidget(self._build_submission_category_preview_card(), 2)
        layout.addLayout(preview_row)
        layout.addWidget(self._build_template_card())
        layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll)

    def _card(self, title: str) -> tuple[SimpleCardWidget, QVBoxLayout]:
        card = SimpleCardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        heading = QLabel(title)
        heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(heading)
        return card, layout

    def _build_selector_card(self) -> QWidget:
        card, layout = self._card("视频选择")
        row = QHBoxLayout()
        self.video_selector = ResponsiveComboBox()
        self.video_selector.currentIndexChanged.connect(self._on_selector_changed)
        row.addWidget(self.video_selector, 1)
        self.copy_all_button = PushButton("全部复制")
        self.copy_all_button.clicked.connect(self._copy_all)
        row.addWidget(self.copy_all_button)
        self.remove_button = PushButton("移除当前")
        self.remove_button.clicked.connect(self.remove_current)
        row.addWidget(self.remove_button)
        self.bili_upload_button = PushButton("填入 B 站投稿页")
        self.bili_upload_button.setObjectName("videoFormBiliUploadButton")
        self.bili_upload_button.clicked.connect(self._request_bili_upload)
        row.addWidget(self.bili_upload_button)
        layout.addLayout(row)
        self.empty_state_label = QLabel(
            "尚未发现视频元数据。使用「在线视频」解析，"
            "或在「语音转字幕」导入带元数据的媒体文件后自动填充。"
        )
        self.empty_state_label.setWordWrap(True)
        self.empty_state_label.setProperty("muted", True)
        layout.addWidget(self.empty_state_label)
        return card

    def _build_fields_card(self) -> QWidget:
        card, layout = self._card("视频表单")
        form = QFormLayout()
        form.setSpacing(6)

        self.title_edit = LineEdit()
        self.title_edit.textChanged.connect(self._on_title_changed)
        self.title_edit.editingFinished.connect(self.missing_titles_detected.emit)
        self.title_copy_button = self._make_copy_button(lambda: self.title_edit.text())
        form.addRow("原标题:", self._row(self.title_edit, self.title_copy_button))

        self.url_edit = LineEdit()
        self.url_edit.textChanged.connect(self._on_url_changed)
        self.url_copy_button = self._make_copy_button(lambda: self.url_edit.text())
        form.addRow("原视频 URL:", self._row(self.url_edit, self.url_copy_button))

        self.translated_title_edit = LineEdit()
        self.translated_title_edit.textChanged.connect(self._on_translated_title_changed)
        self.translated_title_edit.editingFinished.connect(self.missing_titles_detected.emit)
        self.translated_title_edit.setPlaceholderText("发现空标题译文后自动翻译，也可手动填写")
        self.translate_button = PushButton("翻译标题并推荐")
        self.translate_button.setToolTip("一次请求生成标题译文、标签和投稿分区预览。")
        self.translate_button.clicked.connect(self._on_translate_clicked)
        self.translated_title_copy_button = self._make_copy_button(lambda: self.translated_title_edit.text())
        form.addRow(
            "翻译后标题:",
            self._row(self.translated_title_edit, self.translate_button, self.translated_title_copy_button),
        )

        self.uploader_edit = LineEdit()
        self.uploader_edit.textChanged.connect(self._on_uploader_changed)
        self.uploader_copy_button = self._make_copy_button(lambda: self.uploader_edit.text())
        form.addRow("上传者:", self._row(self.uploader_edit, self.uploader_copy_button))

        self.description_edit = TextEdit()
        self.description_edit.setMinimumHeight(180)
        self.description_edit.textChanged.connect(self._on_description_changed)
        self.description_copy_button = self._make_copy_button(lambda: self.description_edit.toPlainText())
        desc_row = QHBoxLayout()
        desc_row.setContentsMargins(0, 0, 0, 0)
        desc_row.addWidget(self.description_edit, 1)
        desc_row.addWidget(self.description_copy_button, 0, Qt.AlignmentFlag.AlignTop)
        form.addRow("原简介:", _wrap_layout(desc_row))

        layout.addLayout(form)

        self._record_dependent_widgets = [
            self.video_selector,
            self.copy_all_button,
            self.remove_button,
            self.bili_upload_button,
            self.title_edit,
            self.title_copy_button,
            self.url_edit,
            self.url_copy_button,
            self.translated_title_edit,
            self.translate_button,
            self.translated_title_copy_button,
            self.uploader_edit,
            self.uploader_copy_button,
            self.description_edit,
            self.description_copy_button,
        ]
        return card

    def _build_template_card(self) -> QWidget:
        card, layout = self._card("投稿模板")

        var_row = QHBoxLayout()
        var_row.addWidget(QLabel("插入变量:"))
        for name in _TEMPLATE_VARIABLES:
            token = f"${{{name}}}"
            button = PushButton(token)
            button.clicked.connect(lambda _checked=False, t=token: self._insert_placeholder(t))
            var_row.addWidget(button)
        var_row.addStretch()
        layout.addLayout(var_row)

        form = QFormLayout()
        form.setSpacing(6)

        self.title_template_edit = LineEdit()
        self.title_template_edit.textChanged.connect(self._on_template_changed)
        self.title_template_edit.installEventFilter(self)
        form.addRow("标题模板:", self.title_template_edit)

        self.title_preview_edit = LineEdit()
        self.title_preview_edit.setReadOnly(True)
        title_preview_copy = self._make_copy_button(lambda: self.title_preview_edit.text())
        form.addRow("标题预览:", self._row(self.title_preview_edit, title_preview_copy))

        self.description_template_edit = TextEdit()
        self.description_template_edit.setMinimumHeight(120)
        self.description_template_edit.textChanged.connect(self._on_template_changed)
        self.description_template_edit.installEventFilter(self)
        form.addRow("简介模板:", self.description_template_edit)

        self.description_preview_edit = TextEdit()
        self.description_preview_edit.setReadOnly(True)
        self.description_preview_edit.setMinimumHeight(120)
        description_preview_copy = self._make_copy_button(lambda: self.description_preview_edit.toPlainText())
        preview_row = QHBoxLayout()
        preview_row.setContentsMargins(0, 0, 0, 0)
        preview_row.addWidget(self.description_preview_edit, 1)
        preview_row.addWidget(description_preview_copy, 0, Qt.AlignmentFlag.AlignTop)
        form.addRow("简介预览:", _wrap_layout(preview_row))

        layout.addLayout(form)

        self.template_error_label = QLabel("")
        self.template_error_label.setProperty("muted", True)
        self.template_error_label.setVisible(False)
        layout.addWidget(self.template_error_label)
        return card

    def _build_submission_category_preview_card(self) -> QWidget:
        card, layout = self._card("分区预览")
        card.setObjectName("videoFormCategoryPreviewCard")
        hint = QLabel()
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        hint.setText(
            "填入 B 站投稿页后，这里选中的分区会作为候选项；"
            "需在投稿页点击「应用预览分区」后才会设置。"
        )
        layout.addWidget(hint)

        self.submission_category_preview_combo = ResponsiveComboBox()
        self.submission_category_preview_combo.setObjectName(
            "videoFormSubmissionCategoryPreview"
        )
        for candidate in self._local_category_candidates:
            self.submission_category_preview_combo.addItem(
                candidate.display_name, userData=candidate.tid
            )
        self.submission_category_preview_combo.currentIndexChanged.connect(
            self._on_submission_category_preview_changed
        )
        category_form = QFormLayout()
        category_form.setSpacing(6)
        category_form.addRow("分区预览:", self.submission_category_preview_combo)
        layout.addLayout(category_form)
        self._record_dependent_widgets.append(self.submission_category_preview_combo)
        self.submission_category_preview_combo.setCurrentIndex(
            max(
                0,
                self.submission_category_preview_combo.findData(
                    self._default_category_tid
                ),
            )
        )
        return card

    @staticmethod
    def _build_local_category_candidates() -> tuple[CategoryCandidate, ...]:
        candidates: list[CategoryCandidate] = []
        for parent in DEFAULT_ARCHIVE_CATEGORIES:
            if parent.children:
                for child in parent.children:
                    candidates.append(
                        CategoryCandidate(child.tid, f"{parent.name} / {child.name}")
                    )
            else:
                candidates.append(CategoryCandidate(parent.tid, parent.name))
        return tuple(candidates)

    def _build_tag_group_card(self) -> QWidget:
        """标签组与标签预览卡片：在这里制作，在 B 站投稿页使用。

        标签组模板编辑与视频记录无关，所以其控件不进
        ``_record_dependent_widgets``；同卡片内的标签预览则随当前视频启用。
        """
        card, layout = self._card("标签组与标签预览")
        card.setObjectName("videoFormTagGroupPreviewCard")

        hint = QLabel(
            "在这里做好命名的标签组；支持与投稿模板相同的占位符，"
            "填入 B 站投稿页时按当前视频展开。"
        )
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self.tag_group_selector = ResponsiveComboBox()
        self.tag_group_selector.setObjectName("videoFormTagGroupSelector")
        self.tag_group_selector.currentIndexChanged.connect(self._on_tag_group_selected)
        row.addWidget(self.tag_group_selector, 1)
        self.tag_group_new_button = PushButton("新建")
        self.tag_group_new_button.setObjectName("videoFormTagGroupNewButton")
        self.tag_group_new_button.clicked.connect(self._create_tag_group)
        row.addWidget(self.tag_group_new_button)
        self.tag_group_duplicate_button = PushButton("复制")
        self.tag_group_duplicate_button.setObjectName("videoFormTagGroupDuplicateButton")
        self.tag_group_duplicate_button.clicked.connect(self._duplicate_tag_group)
        row.addWidget(self.tag_group_duplicate_button)
        self.tag_group_delete_button = PushButton("删除")
        self.tag_group_delete_button.setObjectName("videoFormTagGroupDeleteButton")
        self.tag_group_delete_button.clicked.connect(self._delete_tag_group)
        row.addWidget(self.tag_group_delete_button)
        layout.addLayout(row)

        form = QFormLayout()
        form.setSpacing(6)

        self.tag_group_name_edit = LineEdit()
        self.tag_group_name_edit.setObjectName("videoFormTagGroupNameEdit")
        self.tag_group_name_edit.setPlaceholderText("给这组标签起个名字")
        self.tag_group_name_edit.textChanged.connect(self._on_tag_group_name_changed)
        form.addRow("组名称:", self.tag_group_name_edit)

        self.tag_group_tags_edit = LineEdit()
        self.tag_group_tags_edit.setObjectName("videoFormTagGroupTagsEdit")
        self.tag_group_tags_edit.setPlaceholderText("使用逗号分隔标签")
        self.tag_group_tags_edit.textChanged.connect(self._on_tag_group_tags_changed)
        self.tag_group_tags_copy_button = self._make_copy_button(
            lambda: self.tag_group_tags_edit.text()
        )
        form.addRow(
            "标签:", self._row(self.tag_group_tags_edit, self.tag_group_tags_copy_button)
        )

        self.tag_group_default_check = CheckBox("在 B 站投稿页中默认选中此组")
        self.tag_group_default_check.setObjectName("videoFormTagGroupDefaultCheck")
        self.tag_group_default_check.toggled.connect(
            self._on_tag_group_default_changed
        )
        form.addRow("默认选择:", self.tag_group_default_check)

        placeholder_row = QHBoxLayout()
        self.tag_group_placeholder_buttons: dict[str, PushButton] = {}
        for name in _TEMPLATE_VARIABLES:
            token = f"${{{name}}}"
            button = PushButton(token)
            button.setObjectName(f"videoFormTagGroupPlaceholder_{name}")
            button.clicked.connect(
                lambda _checked=False, t=token: self._insert_placeholder(
                    t, self.tag_group_tags_edit
                )
            )
            self.tag_group_placeholder_buttons[name] = button
            placeholder_row.addWidget(button)
        placeholder_row.addStretch()
        form.addRow("插入变量:", _wrap_layout(placeholder_row))

        self.tag_group_status_label = QLabel()
        self.tag_group_status_label.setObjectName("videoFormTagGroupStatusLabel")
        self.tag_group_status_label.setProperty("muted", True)
        self.tag_group_status_label.setWordWrap(True)
        form.addRow("标签状态:", self.tag_group_status_label)

        layout.addLayout(form)

        preview_heading = QLabel("标签预览")
        preview_heading.setStyleSheet("font-weight: 600;")
        layout.addWidget(preview_heading)
        preview_hint = QLabel(
            "填入 B 站投稿页后，这些标签会作为候选项；"
            "需在投稿页点击「应用预览标签」后才会加入稿件。"
        )
        preview_hint.setWordWrap(True)
        preview_hint.setProperty("muted", True)
        layout.addWidget(preview_hint)
        self.submission_tags_preview_edit = LineEdit()
        self.submission_tags_preview_edit.setObjectName("videoFormSubmissionTagsPreview")
        self.submission_tags_preview_edit.setPlaceholderText("多个标签用逗号分隔")
        self.submission_tags_preview_edit.textChanged.connect(
            self._on_submission_tags_preview_changed
        )
        self.submission_tags_preview_copy_button = self._make_copy_button(
            lambda: self.submission_tags_preview_edit.text()
        )
        preview_form = QFormLayout()
        preview_form.setSpacing(6)
        preview_form.addRow(
            "标签预览:",
            self._row(
                self.submission_tags_preview_edit,
                self.submission_tags_preview_copy_button,
            ),
        )
        layout.addLayout(preview_form)

        self.submission_tags_preview_status_label = QLabel()
        self.submission_tags_preview_status_label.setObjectName(
            "videoFormSubmissionTagsPreviewStatus"
        )
        self.submission_tags_preview_status_label.setProperty("muted", True)
        self.submission_tags_preview_status_label.setWordWrap(True)
        layout.addWidget(self.submission_tags_preview_status_label)
        self.submission_recommend_status_label = QLabel("尚未生成推荐")
        self.submission_recommend_status_label.setObjectName(
            "videoFormSubmissionRecommendStatus"
        )
        self.submission_recommend_status_label.setProperty("muted", True)
        layout.addWidget(self.submission_recommend_status_label)
        self._record_dependent_widgets.extend(
            (
                self.submission_tags_preview_edit,
                self.submission_tags_preview_copy_button,
                self.submission_tags_preview_status_label,
                self.submission_recommend_status_label,
            )
        )
        self._refresh_tag_group_selector()
        return card

    # ------------------------------------------------------------------
    # Tag groups (made here, used read-only by the bilibili upload page)
    # ------------------------------------------------------------------
    def tag_groups(self) -> tuple[TagGroup, ...]:
        """原始标签组模板，供编辑与持久化使用。"""
        return tuple(self._tag_groups)

    def rendered_tag_groups(self) -> tuple[TagGroup, ...]:
        """按当前视频展开标签占位符，原始标签组仍保留为可复用模板。"""
        return self._render_tag_groups_for_key(self._current_key)

    def rendered_tag_groups_for_key(
        self, key: str | None, *, translated_title_override: str | None = None
    ) -> tuple[TagGroup, ...]:
        """Expand groups against a specific record, including background requests."""
        values = self._render_values_for_key(
            key, translated_title_override=translated_title_override
        )
        return tuple(
            TagGroup(
                name=group.name,
                # 占位符可能展开成逗号分隔的多人姓名，须与投稿标签框
                # 使用相同的拆分、去空项及去重规则，再用于推荐和追加。
                tags=parse_tag_text(format_tag_text(
                    self._render_template(tag, values)[0] for tag in group.tags
                )),
                is_default=group.is_default,
            )
            for group in self._tag_groups
        )

    def _render_tag_groups_for_key(
        self, key: str | None, *, translated_title_override: str | None = None
    ) -> tuple[TagGroup, ...]:
        return self.rendered_tag_groups_for_key(
            key, translated_title_override=translated_title_override
        )

    def _default_group_tags_for_key(self, key: str | None) -> tuple[str, ...]:
        groups = self._render_tag_groups_for_key(key)
        default_group = next((group for group in groups if group.is_default), None)
        return default_group.tags if default_group is not None else ()

    def _submission_preview_tags_for_key(self, key: str) -> tuple[str, ...]:
        groups = self._render_tag_groups_for_key(key)
        recommendation = self._submission_recommendations.get(key)
        incoming: list[str] = list(self._default_group_tags_for_key(key))
        if recommendation is not None:
            incoming.extend(
                tag
                for group_id in recommendation.group_ids
                if 0 <= group_id < len(groups)
                for tag in groups[group_id].tags
            )
            incoming.extend(recommendation.tags)
        return merge_tags((), incoming)

    def _invalidate_recommendation_for_key(self, key: str | None) -> None:
        if key is None or key not in self._records:
            return
        had_recommendation = self._submission_recommendations.pop(key, None) is not None
        edits = self._edits.get(key)
        if had_recommendation and edits is not None:
            if key not in self._manual_submission_categories:
                edits["submission_category_tid"] = str(self._default_category_tid)
            if key not in self._manual_submission_tags:
                edits["submission_tags_preview"] = format_tag_text(
                    self._default_group_tags_for_key(key)
                )
        self._refresh_submission_preview()

    def _invalidate_recommendations(self, *, groups_changed: bool = True) -> None:
        if groups_changed:
            self._tag_groups_revision += 1
        keys = tuple(self._submission_recommendations)
        for key in keys:
            self._invalidate_recommendation_for_key(key)

    def _on_submission_tags_preview_changed(self, text: str) -> None:
        self._persist_edit("submission_tags_preview", text)
        self._update_submission_tag_preview_status()
        if self._current_key is not None and not self._suppress_submission_preview_sync:
            self._manual_submission_tags.add(self._current_key)

    def _update_submission_tag_preview_status(self) -> None:
        tags = parse_tag_text(self.submission_tags_preview_edit.text())
        tag_status = [f"{len(tags)}/{MAX_TAG_COUNT} 个标签"]
        if len(tags) > MAX_TAG_COUNT:
            tag_status.append(f"超出 {len(tags) - MAX_TAG_COUNT} 个")
        overlong = tuple(tag for tag in tags if len(tag) > MAX_TAG_LENGTH)
        if overlong:
            tag_status.append(
                f"超长标签（上限 {MAX_TAG_LENGTH}）:" + "、".join(overlong)
            )
        self.submission_tags_preview_status_label.setText("；".join(tag_status))

    def _on_submission_category_preview_changed(self, index: int) -> None:
        tid = self.submission_category_preview_combo.itemData(index)
        if not isinstance(tid, int):
            return
        self._persist_edit("submission_category_tid", str(tid))
        if self._current_key is not None and not self._suppress_submission_preview_sync:
            self._manual_submission_categories.add(self._current_key)

    def _select_submission_category(self, value: object) -> None:
        try:
            tid = int(value)
        except (TypeError, ValueError):
            tid = self._default_category_tid
        index = self.submission_category_preview_combo.findData(tid)
        if index < 0:
            self.submission_category_preview_combo.addItem(
                f"未收录分区（TID {tid}）", userData=tid
            )
            index = self.submission_category_preview_combo.findData(tid)
        self.submission_category_preview_combo.setCurrentIndex(index)

    def _refresh_submission_preview(self) -> None:
        if not hasattr(self, "submission_tags_preview_edit"):
            return
        key = self._current_key
        if key is None or key not in self._records:
            return
        edits = self._edits.get(key)
        if edits is None:
            return
        self._ensure_submission_preview_defaults(key)
        self._suppress_submission_preview_sync = True
        try:
            if key not in self._manual_submission_tags:
                preview = format_tag_text(self._submission_preview_tags_for_key(key))
                edits["submission_tags_preview"] = preview
                self.submission_tags_preview_edit.setText(preview)
            if key not in self._manual_submission_categories:
                self._select_submission_category(
                    edits.get("submission_category_tid", str(self._default_category_tid))
                )
            recommendation = self._submission_recommendations.get(key)
            self.submission_recommend_status_label.setText(
                "标题、标签和分区预览已生成"
                if recommendation is not None
                else "正在生成推荐…"
                if self._is_title_pending(key)
                else "尚未生成推荐"
            )
            self._update_submission_tag_preview_status()
        finally:
            self._suppress_submission_preview_sync = False

    def _current_group(self) -> TagGroup | None:
        if 0 <= self._current_tag_group < len(self._tag_groups):
            return self._tag_groups[self._current_tag_group]
        return None

    def _refresh_tag_group_selector(self) -> None:
        previous = self._suppress_tag_group_sync
        self._suppress_tag_group_sync = True
        self.tag_group_selector.blockSignals(True)
        self.tag_group_selector.clear()
        for group in self._tag_groups:
            self.tag_group_selector.addItem(group.name)
        if self._tag_groups:
            if not 0 <= self._current_tag_group < len(self._tag_groups):
                self._current_tag_group = 0
            self.tag_group_selector.setCurrentIndex(self._current_tag_group)
        else:
            self._current_tag_group = -1
        self.tag_group_selector.blockSignals(False)
        self._suppress_tag_group_sync = previous
        self._load_current_tag_group()

    def _load_current_tag_group(self) -> None:
        group = self._current_group()
        previous = self._suppress_tag_group_sync
        self._suppress_tag_group_sync = True
        self.tag_group_name_edit.setText(group.name if group else "")
        self.tag_group_tags_edit.setText(format_tag_text(group.tags) if group else "")
        self.tag_group_default_check.setChecked(bool(group and group.is_default))
        self._suppress_tag_group_sync = previous
        self._update_tag_group_controls()

    def _update_tag_group_controls(self) -> None:
        group = self._current_group()
        has_group = group is not None
        self.tag_group_selector.setEnabled(has_group)
        self.tag_group_name_edit.setEnabled(has_group)
        self.tag_group_tags_edit.setEnabled(has_group)
        self.tag_group_tags_copy_button.setEnabled(has_group)
        self.tag_group_default_check.setEnabled(has_group)
        for button in self.tag_group_placeholder_buttons.values():
            button.setEnabled(has_group)
        self.tag_group_duplicate_button.setEnabled(has_group)
        self.tag_group_delete_button.setEnabled(has_group)
        self.tag_group_new_button.setEnabled(len(self._tag_groups) < MAX_TAG_GROUP_COUNT)
        self.tag_group_status_label.setText(self._tag_group_status_text(group))

    @staticmethod
    def _tag_group_status_text(group: TagGroup | None) -> str:
        if group is None:
            return "尚未创建标签组。点「新建」开始。"
        count = len(group.tags)
        text = f"{count}/{MAX_TAG_COUNT} 个标签"
        if count > MAX_TAG_COUNT:
            text += "，已超出 B 站的数量限制。"
        overlong = [tag for tag in group.tags if len(tag) > MAX_TAG_LENGTH]
        if overlong:
            text += f"；单个标签不能超过 {MAX_TAG_LENGTH} 个字符：" + "、".join(overlong)
        return text

    def _replace_current_group(self, group: TagGroup) -> None:
        self._tag_groups[self._current_tag_group] = group
        self._invalidate_recommendations()
        self._update_tag_group_controls()
        self._emit_tag_groups()

    def _emit_tag_groups(self) -> None:
        self.tag_groups_changed.emit(self.rendered_tag_groups())

    def _on_tag_group_selected(self, index: int) -> None:
        if self._suppress_tag_group_sync:
            return
        self._current_tag_group = index
        self._load_current_tag_group()

    def _on_tag_group_name_changed(self, text: str) -> None:
        """组名边打边存。

        重名不在这里拦——用户可能正打到一半和别的组重了；唯一化留给
        ``normalize_tag_groups``（新建、复制和保存时都会走到）。
        """
        if self._suppress_tag_group_sync or self._current_group() is None:
            return
        group = replace(self._tag_groups[self._current_tag_group], name=text.strip())
        self._replace_current_group(group)
        self.tag_group_selector.setItemText(self._current_tag_group, group.name)

    def _on_tag_group_tags_changed(self, text: str) -> None:
        if self._suppress_tag_group_sync or self._current_group() is None:
            return
        self._replace_current_group(
            replace(self._tag_groups[self._current_tag_group], tags=parse_tag_text(text))
        )

    def _on_tag_group_default_changed(self, checked: bool) -> None:
        if self._suppress_tag_group_sync or self._current_group() is None:
            return
        current = self._current_tag_group
        self._tag_groups = [
            replace(group, is_default=checked if index == current else False)
            for index, group in enumerate(self._tag_groups)
        ]
        self._invalidate_recommendations()
        self._emit_tag_groups()
        self._refresh_submission_preview()

    def _append_tag_group(self, group: TagGroup) -> None:
        self._tag_groups.append(group)
        self._invalidate_recommendations()
        self._current_tag_group = len(self._tag_groups) - 1
        self._refresh_tag_group_selector()
        self._emit_tag_groups()
        self.tag_group_name_edit.setFocus()
        self.tag_group_name_edit.selectAll()

    def _create_tag_group(self) -> None:
        if len(self._tag_groups) >= MAX_TAG_GROUP_COUNT:
            return
        name = unique_group_name(
            _NEW_TAG_GROUP_NAME, [group.name for group in self._tag_groups]
        )
        self._append_tag_group(TagGroup(name=name, tags=()))

    def _duplicate_tag_group(self) -> None:
        group = self._current_group()
        if group is None or len(self._tag_groups) >= MAX_TAG_GROUP_COUNT:
            return
        name = unique_group_name(
            group.name, [existing.name for existing in self._tag_groups]
        )
        self._append_tag_group(TagGroup(name=name, tags=group.tags))

    def _delete_tag_group(self) -> None:
        group = self._current_group()
        if group is None:
            return
        if not ask("删除标签组", f"确定删除标签组「{group.name}」吗？", self):
            return
        del self._tag_groups[self._current_tag_group]
        self._invalidate_recommendations()
        self._current_tag_group = min(self._current_tag_group, len(self._tag_groups) - 1)
        self._refresh_tag_group_selector()
        self._emit_tag_groups()
        self._refresh_submission_preview()

    @staticmethod
    def _row(*widgets: QWidget) -> QWidget:
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        for index, widget in enumerate(widgets):
            layout.addWidget(widget, 1 if index == 0 else 0)
        wrapper = QWidget()
        wrapper.setLayout(layout)
        return wrapper

    def _make_copy_button(self, getter) -> PushButton:
        button = PushButton("复制")
        button.clicked.connect(lambda: self._copy_text(getter()))
        return button

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.FocusIn and watched in (
            self.title_template_edit,
            self.description_template_edit,
        ):
            self._last_template_widget = watched
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # Metadata records
    # ------------------------------------------------------------------
    def record_metadata(self, meta: VideoMetadata) -> None:
        key = self._migrate_key_if_needed(meta)
        existing = self._records.get(key)
        is_new = existing is None
        if existing is not None and existing.origin == "online" and meta.origin == "embedded":
            # Online metadata stays authoritative, but the migration above may
            # still have re-keyed the record, so the selector must be rebuilt.
            self._refresh_selector()
            self.missing_titles_detected.emit()
            return
        if existing is not None and existing.media_path and not meta.media_path:
            # Re-parsing a URL whose file is already downloaded must not blank
            # out the path we already know: the record stays keyed by it.
            meta = replace(meta, media_path=existing.media_path)
        if existing is not None and existing.download_root and not meta.download_root:
            meta = replace(meta, download_root=existing.download_root)
        if meta.key != key:
            meta = replace(meta, key=key)
        self._records[key] = meta
        if is_new:
            self._next_generation += 1
            self._record_generations[key] = self._next_generation
            self._record_submission_revisions[key] = 0
        elif existing is not None and (
            existing.title,
            existing.description,
            existing.source_url,
            existing.uploader,
            existing.handle,
        ) != (
            meta.title,
            meta.description,
            meta.source_url,
            meta.uploader,
            meta.handle,
        ):
            self._bump_record_submission_revision(key)
        self._edits.setdefault(key, self._default_edits(meta))
        self._ensure_submission_preview_defaults(key)
        self._refresh_selector()
        # Only steal the visible video when nothing is shown yet — otherwise a
        # background discovery (e.g. a watched-folder import) would yank the
        # view out from under someone editing a different video's form.
        if is_new and self._current_key is None:
            self._select_key(key)
        elif self._current_key == key:
            self._load_current_into_form()
        self._update_empty_state()

        self.missing_titles_detected.emit()

    def relocate_media(self, moved_paths: Mapping[str, str]) -> None:
        """Follow the video to where 打包导出 moved it.

        Packaging moves the downloaded video into a subdirectory named after
        its stem, but the record still holds where the file *was* -- so
        「填入 B 站投稿页」 would hand the upload page a path that no longer
        exists.  Records are keyed by ``media_path``, so a move re-keys the
        record as well; the old key stays an alias, keeping in-flight title
        translations pointed at it.
        """
        if not moved_paths:
            return
        lookup = {
            self._path_key(old_path): new_path
            for old_path, new_path in moved_paths.items()
            if old_path and new_path and old_path != new_path
        }
        if not lookup:
            return

        records: dict[str, VideoMetadata] = {}
        changed = False
        for key, meta in self._records.items():
            new_media = lookup.get(self._path_key(meta.media_path))
            if not new_media or new_media == meta.media_path:
                records[key] = meta
                continue
            changed = True
            new_key = new_media if key == meta.media_path else key
            meta = replace(meta, media_path=new_media, key=new_key)
            records[new_key] = meta
            if new_key != key:
                self._edits[new_key] = self._edits.pop(key, self._default_edits(meta))
                self._move_submission_record_state(key, new_key)
                generation = self._record_generations.pop(key, None)
                if generation is not None:
                    self._record_generations[new_key] = generation
                if self._current_key == key:
                    self._current_key = new_key
                self._alias(key, new_key)
        if not changed:
            return
        self._records = records
        self._refresh_selector()
        self._update_bili_upload_button()

    @staticmethod
    def _path_key(path: str) -> str:
        """Compare paths the way the packaging worker reports them."""
        if not path:
            return ""
        try:
            return os.path.normcase(os.path.realpath(path))
        except OSError:
            return os.path.normcase(path)

    def _migrate_key_if_needed(self, meta: VideoMetadata) -> str:
        key = meta.key
        if not meta.source_url or key in self._records:
            return key
        for old_key, existing in list(self._records.items()):
            if old_key == key or existing.source_url != meta.source_url:
                continue
            if meta.media_path and not existing.media_path:
                # Forward migration: a parse-only record just got downloaded.
                migrated = replace(
                    self._records.pop(old_key),
                    key=key,
                    media_path=meta.media_path,
                )
                self._records[key] = migrated
                self._edits[key] = self._edits.pop(old_key, self._default_edits(meta))
                self._move_submission_record_state(old_key, key)
                generation = self._record_generations.pop(old_key, None)
                if generation is not None:
                    self._record_generations[key] = generation
                if self._current_key == old_key:
                    self._current_key = key
                self._alias(old_key, key)
                return key
            if not meta.media_path and existing.media_path:
                # Re-parsing a URL whose file is already downloaded: keep the
                # media_path-keyed record instead of spawning a duplicate.
                self._alias(key, old_key)
                return old_key
        return key

    def _alias(self, old_key: str, new_key: str) -> None:
        """Point ``old_key`` (and anything already pointing at it) at ``new_key``."""
        if old_key == new_key:
            return
        for alias, target in list(self._key_aliases.items()):
            if target == old_key:
                self._key_aliases[alias] = new_key
        self._key_aliases[old_key] = new_key
        self._key_aliases.pop(new_key, None)

    def _resolve_key(self, key: str) -> str:
        """Follow key migrations so an async result lands on the live record."""
        seen: set[str] = set()
        current = key
        while current not in self._records and current in self._key_aliases:
            if current in seen:
                break
            seen.add(current)
            current = self._key_aliases[current]
        return current

    def _move_submission_record_state(self, old_key: str, new_key: str) -> None:
        recommendation = self._submission_recommendations.pop(old_key, None)
        if recommendation is not None:
            self._submission_recommendations[new_key] = recommendation
        if old_key in self._manual_submission_tags:
            self._manual_submission_tags.discard(old_key)
            self._manual_submission_tags.add(new_key)
        if old_key in self._manual_submission_categories:
            self._manual_submission_categories.discard(old_key)
            self._manual_submission_categories.add(new_key)
        self._record_submission_revisions[new_key] = self._record_submission_revisions.pop(
            old_key, 0
        )

    def _bump_record_submission_revision(self, key: str | None) -> None:
        if key is None:
            return
        self._record_submission_revisions[key] = (
            self._record_submission_revisions.get(key, 0) + 1
        )

    def _default_edits(self, meta: VideoMetadata) -> dict[str, str]:
        return {
            "title": meta.title,
            "url": meta.source_url,
            "translated_title": "",
            "uploader": meta.uploader,
            "description": meta.description,
            "submission_category_tid": str(self._default_category_tid),
        }

    def _ensure_submission_preview_defaults(self, key: str) -> None:
        edits = self._edits.setdefault(key, {})
        if (
            "submission_category_tid" not in edits
            or (
                key not in self._manual_submission_categories
                and key not in self._submission_recommendations
                and edits.get("submission_category_tid") == str(self._default_category_tid)
            )
        ):
            edits["submission_category_tid"] = str(self._default_category_tid)
        if key not in self._manual_submission_tags and key not in self._submission_recommendations:
            edits["submission_tags_preview"] = format_tag_text(
                self._default_group_tags_for_key(key)
            )

    def set_default_category_tid(self, tid: int) -> None:
        """Use the upload page's local default without fetching its category list."""
        if isinstance(tid, bool) or not isinstance(tid, int) or tid <= 0:
            return
        previous_default = self._default_category_tid
        self._default_category_tid = tid
        index = self.submission_category_preview_combo.findData(tid)
        if index < 0:
            self.submission_category_preview_combo.addItem(
                f"未收录分区（TID {tid}）", userData=tid
            )
        for key, edits in self._edits.items():
            if (
                key not in self._manual_submission_categories
                and key not in self._submission_recommendations
                and edits.get("submission_category_tid") == str(previous_default)
            ):
                edits["submission_category_tid"] = str(tid)
        self._refresh_submission_preview()

    def _refresh_selector(self) -> None:
        self.video_selector.blockSignals(True)
        self.video_selector.clear()
        for key, meta in self._records.items():
            self.video_selector.addItem(meta.title or key, userData=key)
        if self._current_key is not None:
            index = self.video_selector.findData(self._current_key)
            if index >= 0:
                self.video_selector.setCurrentIndex(index)
        self.video_selector.blockSignals(False)

    def _select_key(self, key: str) -> None:
        self._current_key = key
        index = self.video_selector.findData(key)
        if index >= 0:
            self.video_selector.blockSignals(True)
            self.video_selector.setCurrentIndex(index)
            self.video_selector.blockSignals(False)
        self._load_current_into_form()

    def remove_current(self) -> None:
        """Drop the displayed record so long sessions don't accumulate forever.

        Watched-folder auto-import can add dozens of videos over an afternoon;
        without this the selector only ever grows.
        """
        key = self._current_key
        if key is None:
            return
        self._records.pop(key, None)
        self._edits.pop(key, None)
        self._submission_recommendations.pop(key, None)
        self._manual_submission_tags.discard(key)
        self._manual_submission_categories.discard(key)
        generation = self._record_generations.pop(key, None)
        if generation is not None:
            for token, request in list(self._title_requests.items()):
                if request[1] == generation:
                    del self._title_requests[token]
                    self._title_request_snapshots.pop(token, None)
                    self._automatic_title_sources.pop(token, None)
        for pending in list(self._pending_title_keys):
            if self._resolve_key(pending) == key:
                self._pending_title_keys.discard(pending)
        for alias, target in list(self._key_aliases.items()):
            if target == key or alias == key:
                del self._key_aliases[alias]
        self._current_key = next(iter(self._records), None)
        self._refresh_selector()
        if self._current_key is not None:
            self._select_key(self._current_key)
        self._update_empty_state()

    def _on_selector_changed(self, index: int) -> None:
        key = self.video_selector.itemData(index)
        if key is None:
            return
        self._current_key = key
        self._load_current_into_form()
        self.missing_titles_detected.emit()

    def _load_current_into_form(self) -> None:
        edits = self._edits.get(self._current_key, {}) if self._current_key else {}
        self._suppress_submission_preview_sync = True
        try:
            self.title_edit.setText(edits.get("title", ""))
            self.url_edit.setText(edits.get("url", ""))
            self.translated_title_edit.setText(edits.get("translated_title", ""))
            self.uploader_edit.setText(edits.get("uploader", ""))
            self.description_edit.setPlainText(edits.get("description", ""))
            self.submission_tags_preview_edit.setText(
                edits.get("submission_tags_preview", "")
            )
            self._select_submission_category(
                edits.get("submission_category_tid", str(self._default_category_tid))
            )
        finally:
            self._suppress_submission_preview_sync = False
        self._update_translate_button()
        self._update_bili_upload_button()
        self._refresh_preview()

    # ------------------------------------------------------------------
    # Field edits
    # ------------------------------------------------------------------
    def _persist_edit(self, field: str, value: str) -> None:
        if self._current_key is None:
            return
        self._edits.setdefault(self._current_key, {})[field] = value

    def _on_title_changed(self, text: str) -> None:
        self._persist_edit("title", text)
        if not self._suppress_submission_preview_sync:
            self._bump_record_submission_revision(self._current_key)
            self._invalidate_recommendation_for_key(self._current_key)
        self._refresh_preview()

    def _on_url_changed(self, text: str) -> None:
        self._persist_edit("url", text)
        if not self._suppress_submission_preview_sync:
            self._bump_record_submission_revision(self._current_key)
            self._invalidate_recommendation_for_key(self._current_key)
        self._refresh_preview()

    def _on_translated_title_changed(self, text: str) -> None:
        self._persist_edit("translated_title", text)
        if not self._suppress_submission_preview_sync and not self._applying_submission_result:
            self._bump_record_submission_revision(self._current_key)
            self._invalidate_recommendation_for_key(self._current_key)
        self._refresh_preview()

    def _on_uploader_changed(self, text: str) -> None:
        self._persist_edit("uploader", text)
        if not self._suppress_submission_preview_sync:
            self._bump_record_submission_revision(self._current_key)
            self._invalidate_recommendation_for_key(self._current_key)
        self._refresh_preview()

    def _on_description_changed(self) -> None:
        self._persist_edit("description", self.description_edit.toPlainText())
        if not self._suppress_submission_preview_sync:
            self._bump_record_submission_revision(self._current_key)
            self._invalidate_recommendation_for_key(self._current_key)
        self._refresh_preview()

    def _on_template_changed(self, *_args) -> None:
        self._templates_revision += 1
        self._invalidate_recommendations(groups_changed=False)
        self._refresh_preview()

    def _on_translate_clicked(self) -> None:
        title = self.title_edit.text().strip()
        if title and self._current_key is not None:
            if self._is_title_pending(self._current_key):
                return
            generation = self._record_generations.get(self._current_key)
            if generation is None:
                return
            self._next_title_request += 1
            token = f"{self._TITLE_REQUEST_PREFIX}{self._next_title_request}"
            self._title_requests[token] = (self._current_key, generation)
            self._title_request_snapshots[token] = self._snapshot_submission_request(
                self._current_key, title
            )
            self.set_title_request_pending(token)
            self.translate_title_requested.emit(token, title)

    def request_missing_titles(self) -> None:
        """Fill missing titles for all records, without a shared worker limit."""
        for key, edits in list(self._edits.items()):
            title = edits.get("title", "").strip()
            if not title or edits.get("translated_title", "").strip():
                continue
            if self._is_title_pending(key):
                continue
            generation = self._record_generations.get(key)
            if generation is None:
                continue
            self._next_title_request += 1
            token = f"{self._TITLE_REQUEST_PREFIX}{self._next_title_request}"
            self._title_requests[token] = (key, generation)
            self._title_request_snapshots[token] = self._snapshot_submission_request(
                key, title
            )
            self._automatic_title_sources[token] = title
            self.set_title_request_pending(token)
            self.translate_title_requested.emit(token, title)

    def _request_bili_upload(self) -> None:
        """Hand the current downloaded video to the dedicated upload page."""
        record = self._records.get(self._current_key) if self._current_key else None
        if record is None or not record.media_path:
            return
        title = (
            self.title_preview_edit.text().strip()
            or self.translated_title_edit.text().strip()
            or self.title_edit.text().strip()
        )
        description = (
            self.description_preview_edit.toPlainText().strip()
            or self.description_edit.toPlainText()
        )
        self.bili_upload_requested.emit(
            record.media_path,
            title,
            description,
            self.url_edit.text().strip(),
            record.download_root or str(Path(record.media_path).parent),
            self.rendered_tag_groups_for_key(self._current_key),
            parse_tag_text(self.submission_tags_preview_edit.text()),
            int(self.submission_category_preview_combo.currentData() or self._default_category_tid),
        )

    def is_automatic_title_request(self, token: str) -> bool:
        return token in self._automatic_title_sources

    def submission_recommendation_request(self, token: str) -> dict[str, object] | None:
        """Return the immutable, video-specific inputs captured at request time."""
        snapshot = self._title_request_snapshots.get(token)
        if snapshot is None:
            return None
        return {
            "title": snapshot["source_title"],
            "description": snapshot["submission_description"],
            "title_template": snapshot["title_template"],
            "categories": tuple(self._local_category_candidates),
            "groups": tuple(
                TagGroupCandidate(index, group.name, group.tags)
                for index, group in enumerate(snapshot["groups"])
            ),
            "tag_groups": tuple(snapshot["groups"]),
            "source_title": snapshot["source_title"],
            "description_source": snapshot["description_source"],
            "translated_title": snapshot["translated_title"],
            "url": snapshot["url"],
            "uploader": snapshot["uploader"],
            "title_template_snapshot": snapshot["title_template"],
            "description_template_snapshot": snapshot["description_template"],
        }

    def _snapshot_submission_request(
        self, key: str, source_title: str
    ) -> dict[str, object]:
        edits = self._edits.get(key, {})
        generation = self._record_generations.get(key, 0)
        values = self._render_values_for_key(key, translated_title_override="${TRtitle}")
        description_template = self.description_template_edit.toPlainText()
        rendered_description, _error = self._render_template(
            description_template, values
        )
        if not rendered_description.strip():
            rendered_description = values["desc"]
        return {
            "key": key,
            "generation": generation,
            "record_revision": self._record_submission_revisions.get(key, 0),
            "tag_groups_revision": self._tag_groups_revision,
            "templates_revision": self._templates_revision,
            "source_title": source_title,
            "title_source": edits.get("title", ""),
            "description_source": edits.get("description", ""),
            "translated_title": edits.get("translated_title", ""),
            "url": edits.get("url", ""),
            "uploader": edits.get("uploader", ""),
            "groups": self._render_tag_groups_for_key(
                key, translated_title_override="${TRtitle}"
            ),
            "group_templates": tuple(self._tag_groups),
            "title_template": self.title_template_edit.text(),
            "description_template": description_template,
            "submission_description": rendered_description,
            "tag_preview": edits.get("submission_tags_preview", ""),
            "category_tid": edits.get(
                "submission_category_tid", str(self._default_category_tid)
            ),
        }

    # ------------------------------------------------------------------
    # Title translation lifecycle
    # ------------------------------------------------------------------
    def _requested_key(self, key: str) -> str | None:
        """The record key a request identifier was made for, or ``None``.

        Accepts either a token this page emitted or a raw record key, matching
        what :meth:`set_translated_title` accepts.
        """
        request = self._title_requests.get(key)
        if request is not None:
            return request[0]
        if key.startswith(self._TITLE_REQUEST_PREFIX):
            return None
        return key

    def _is_title_pending(self, key: str | None) -> bool:
        if key is None:
            return False
        return any(
            self._resolve_key(pending) == key for pending in self._pending_title_keys
        )

    def set_title_request_pending(self, key: str, pending: bool = True) -> None:
        """Mark one video as waiting on its translation.

        Only the video currently on screen drives the button, so a slow
        translation of one video no longer blocks translating another.
        """
        requested = self._requested_key(key)
        if requested is None:
            return
        if pending:
            self._pending_title_keys.add(requested)
        else:
            self._pending_title_keys.discard(requested)
        self._update_translate_button()

    def cancel_title_request(self, key: str) -> None:
        """Drop a request that will never produce a result (failed or refused)."""
        requested = self._requested_key(key)
        self._title_requests.pop(key, None)
        self._title_request_snapshots.pop(key, None)
        self._automatic_title_sources.pop(key, None)
        if requested is not None:
            self._pending_title_keys.discard(requested)
        self._update_translate_button()

    def _update_translate_button(self) -> None:
        has_records = bool(self._records)
        pending = has_records and self._is_title_pending(self._current_key)
        self.translate_button.setEnabled(has_records and not pending)
        self.translate_button.setText("生成中…" if pending else "翻译标题并推荐")

    def apply_submission_recommendation(
        self, token: str, result: VideoSubmissionRecommendation
    ) -> bool:
        """Apply one combined result only while its video inputs remain current."""
        request = self._title_requests.get(token)
        snapshot = self._title_request_snapshots.get(token)
        if request is None or snapshot is None or not isinstance(
            result, VideoSubmissionRecommendation
        ):
            self.cancel_title_request(token)
            return False
        requested_key, generation = request
        resolved = self._resolve_key(requested_key)
        if (
            resolved not in self._records
            or self._record_generations.get(resolved) != generation
            or snapshot.get("generation") != generation
            or snapshot.get("record_revision")
            != self._record_submission_revisions.get(resolved, 0)
            or snapshot.get("tag_groups_revision") != self._tag_groups_revision
            or snapshot.get("templates_revision") != self._templates_revision
        ):
            self.cancel_title_request(token)
            return False
        edits = self._edits[resolved]
        if (
            edits.get("title", "") != snapshot.get("title_source")
            or edits.get("description", "") != snapshot.get("description_source")
            or edits.get("translated_title", "") != snapshot.get("translated_title")
            or edits.get("url", "") != snapshot.get("url")
            or edits.get("uploader", "") != snapshot.get("uploader")
            or tuple(self._tag_groups) != snapshot.get("group_templates")
            or self.title_template_edit.text() != snapshot.get("title_template")
            or self.description_template_edit.toPlainText()
            != snapshot.get("description_template")
        ):
            self.cancel_title_request(token)
            return False

        self._submission_recommendations[resolved] = result
        self._applying_submission_result = True
        try:
            edits["translated_title"] = result.translated_title
            if resolved == self._current_key:
                self.translated_title_edit.setText(result.translated_title)
            if resolved not in self._manual_submission_categories:
                edits["submission_category_tid"] = str(
                    result.tid
                    if result.tid is not None
                    else self._default_category_tid
                )
            if resolved not in self._manual_submission_tags:
                edits["submission_tags_preview"] = format_tag_text(
                    self._submission_preview_tags_for_key(resolved)
                )
            self._finish_title_request(token)
            if resolved == self._current_key:
                self._refresh_preview()
                self._refresh_submission_preview()
        finally:
            self._applying_submission_result = False
        return True

    def _finish_title_request(self, token: str) -> None:
        request = self._title_requests.pop(token, None)
        self._title_request_snapshots.pop(token, None)
        self._automatic_title_sources.pop(token, None)
        if request is not None:
            self._pending_title_keys.discard(request[0])
        self._update_translate_button()

    def _update_bili_upload_button(self) -> None:
        record = self._records.get(self._current_key) if self._current_key else None
        has_local_file = bool(record is not None and record.media_path)
        self.bili_upload_button.setEnabled(has_local_file)
        self.bili_upload_button.setToolTip(
            "" if has_local_file else "视频下载或导入完成后才能填入投稿页。"
        )

    def set_translated_title(self, key: str, title: str) -> bool:
        """Apply a translation result to whichever video it was requested for.

        The first argument is normally the opaque request token emitted by this
        page; a live record key remains accepted for compatibility. Two things
        can change while the translation runs: the visible video (a
        later discovery, or the user switching the selector) and the record's
        own key (the download finished, so it moved from its URL to its media
        path).  The key is resolved through the migration aliases first, then
        the result is persisted, and only then is the visible control touched --
        and only if it is still showing that same video.
        """
        request = self._title_requests.pop(key, None)
        self._title_request_snapshots.pop(key, None)
        automatic_source = self._automatic_title_sources.pop(key, None)
        if request is not None:
            requested_key, generation = request
            self._pending_title_keys.discard(requested_key)
            self._update_translate_button()
            resolved = self._resolve_key(requested_key)
            if (
                resolved not in self._records
                or self._record_generations.get(resolved) != generation
            ):
                return False
        else:
            if key.startswith(self._TITLE_REQUEST_PREFIX):
                return False
            self._pending_title_keys.discard(key)
            self._update_translate_button()
            resolved = self._resolve_key(key)
            if resolved not in self._records:
                return False
        edits = self._edits[resolved]
        if automatic_source is not None and (
            edits.get("translated_title", "").strip()
            or edits.get("title", "").strip() != automatic_source
        ):
            return False
        edits["translated_title"] = title
        if resolved == self._current_key:
            self.translated_title_edit.setText(title)
        return True

    # ------------------------------------------------------------------
    # Empty state
    # ------------------------------------------------------------------
    def _update_empty_state(self) -> None:
        has_records = bool(self._records)
        for widget in self._record_dependent_widgets:
            widget.setEnabled(has_records)
        self.empty_state_label.setVisible(not has_records)
        self._update_translate_button()
        self._update_bili_upload_button()
        if not has_records:
            self._current_key = None
            for edit in (self.title_edit, self.url_edit, self.translated_title_edit, self.uploader_edit):
                edit.clear()
            self.description_edit.clear()
            self.submission_tags_preview_edit.clear()
            self._select_submission_category(self._default_category_tid)
            self._refresh_preview()

    # ------------------------------------------------------------------
    # Template rendering
    # ------------------------------------------------------------------
    def _insert_placeholder(self, token: str, target: QWidget | None = None) -> None:
        widget = target or self._last_template_widget or self.title_template_edit
        if isinstance(widget, TextEdit):
            widget.insertPlainText(token)
        else:
            widget.insert(token)
        widget.setFocus()

    def _current_render_values(self) -> dict[str, str]:
        return self._render_values_for_key(self._current_key)

    def _render_values_for_key(
        self, key: str | None, *, translated_title_override: str | None = None
    ) -> dict[str, str]:
        edits = self._edits.get(key, {}) if key else {}
        record = self._records.get(key) if key else None
        name = str(edits.get("uploader", "") or "").strip()
        if key == self._current_key:
            name = self.uploader_edit.text().strip()
        handle = (record.handle if record else "") or name
        translated_title = (
            str(edits.get("translated_title", "") or "")
            if translated_title_override is None
            else translated_title_override
        )
        return {
            "name": name,
            "handle": handle,
            "title": str(edits.get("title", "") or ""),
            "TRtitle": translated_title,
            "url": str(edits.get("url", "") or ""),
            "desc": str(edits.get("description", "") or ""),
        }

    @staticmethod
    def _unknown_placeholders(template: str, values: dict[str, str]) -> list[str]:
        """Names the template references that no value will ever fill."""
        return unknown_placeholders(template, values)

    @classmethod
    def _render_template(cls, template: str, values: dict[str, str]) -> tuple[str, str]:
        return render_template(template, values)

    def _refresh_preview(self) -> None:
        if not hasattr(self, "title_preview_edit"):
            return
        values = self._current_render_values()
        title_text, title_error = self._render_template(self.title_template_edit.text(), values)
        description_text, description_error = self._render_template(
            self.description_template_edit.toPlainText(), values
        )
        self.title_preview_edit.setText(title_text)
        self.description_preview_edit.setPlainText(description_text)
        problems = [
            f"{label}{message}"
            for label, message in (("标题模板 ", title_error), ("简介模板 ", description_error))
            if message
        ]
        self.template_error_label.setText(" · ".join(problems))
        self.template_error_label.setVisible(bool(problems))
        self._emit_tag_groups()
        self._refresh_submission_preview()

    # ------------------------------------------------------------------
    # Clipboard
    # ------------------------------------------------------------------
    def _copy_text(self, text: str) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is None:
            InfoBar.error(title="复制失败", content="当前环境不支持剪贴板。", parent=self, duration=3000)
            return
        clipboard.setText(text)
        InfoBar.success(title="已复制", content="内容已复制到剪贴板。", parent=self, duration=2000)

    def _copy_all(self) -> None:
        lines = [
            f"原标题: {self.title_edit.text()}",
            f"原视频 URL: {self.url_edit.text()}",
            f"翻译后标题: {self.translated_title_edit.text()}",
            f"上传者: {self.uploader_edit.text()}",
            "原简介:",
            self.description_edit.toPlainText(),
            "",
            "标签预览:",
            self.submission_tags_preview_edit.text(),
            "分区预览:",
            self.submission_category_preview_combo.currentText(),
            "",
            "标题预览:",
            self.title_preview_edit.text(),
            "",
            "简介预览:",
            self.description_preview_edit.toPlainText(),
        ]
        self._copy_text("\n".join(lines))

    # ------------------------------------------------------------------
    # Settings persistence (templates only — never field values or records)
    # ------------------------------------------------------------------
    def serialize_settings(self) -> dict:
        return {
            "title_template": self.title_template_edit.text(),
            "description_template": self.description_template_edit.toPlainText(),
            "tag_groups": tag_groups_to_mapping(self._tag_groups),
        }

    def apply_settings(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        title_template = data.get("title_template")
        if isinstance(title_template, str):
            self.title_template_edit.setText(title_template)
        description_template = data.get("description_template")
        if isinstance(description_template, str):
            self.description_template_edit.setPlainText(description_template)
        if "tag_groups" in data:
            self._tag_groups = list(load_tag_groups(data.get("tag_groups")))
            self._invalidate_recommendations()
            for key in self._records:
                self._ensure_submission_preview_defaults(key)
            self._current_tag_group = 0 if self._tag_groups else -1
            self._refresh_tag_group_selector()
            self._emit_tag_groups()
            self._refresh_submission_preview()
