"""Reusable submission text templates and tag group editor."""

from __future__ import annotations

import string
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from PyQt5.QtCore import QEvent, Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFormLayout,
    QHBoxLayout,
    QLabel,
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
from gui.components.responsive_widgets import ResponsiveFlowLayout
from gui.components.workspace_shell import Divider
from gui.fluent_dialogs import ask
from gui.design_tokens import PANEL_CONTENT_MARGINS, TOOLBAR_SPACING
from media_sink.models import MAX_TAG_COUNT, MAX_TAG_LENGTH
from subforge_app.submission_templates import (
    normalize_render_values,
    render_template,
    unknown_placeholders,
)
from subforge_app.tag_groups import (
    MAX_TAG_GROUP_COUNT,
    TagGroup,
    format_tag_text,
    load_tag_groups,
    parse_tag_text,
    tag_groups_to_mapping,
    unique_group_name,
)


_TEMPLATE_VARIABLES = ("name", "handle", "title", "TRtitle", "url", "desc")
_NEW_TAG_GROUP_NAME = "标签组"


class TemplateRenderResult(NamedTuple):
    """Raw previews, effective values after empty-template fallback, and errors."""

    title: str
    title_error: str
    description: str
    description_error: str
    title_preview: str
    description_preview: str


def _wrap_layout(layout) -> QWidget:
    wrapper = QWidget()
    wrapper.setLayout(layout)
    return wrapper


class VideoSubmissionTemplates(QWidget):
    """Edit global title/description templates and reusable tag groups.

    The component owns only global definitions and the latest render input used
    by the visible preview. Per-video/session state remains with its caller.
    """

    templates_changed = Signal()
    tag_groups_changed = Signal(object)

    def __init__(self, parent: QWidget | None = None, *, framed: bool = True) -> None:
        super().__init__(parent)
        self.setObjectName("videoSubmissionTemplates")
        # 放在工作区表面里时三块不再套卡片，改用标题 + 分隔线（framed=False）。
        self._framed = framed
        self._tag_groups: list[TagGroup] = []
        self._current_tag_group = -1
        self._suppress_group_sync = False
        self._last_template_widget: QWidget | None = None
        self._render_values: dict[str, str] = {}
        self._render_result = TemplateRenderResult("", "", "", "", "", "")
        self._build_ui()
        self._refresh_tag_group_selector()
        self._render_preview()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # 模板与标签组只在「设置 → 投稿模板与标签组」里编辑，那里整栏就是这份
        # 表单，所以三块始终展开，不再有收起按钮和配置摘要。
        self.settings_widget = QWidget(self)
        settings_layout = QVBoxLayout(self.settings_widget)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.setSpacing(16 if self._framed else 8)
        sections = (
            self._build_templates_card(),
            self._build_tag_groups_card(),
            self._build_preview_card(),
        )
        for index, section in enumerate(sections):
            if index and not self._framed:
                settings_layout.addWidget(Divider(self.settings_widget))
            settings_layout.addWidget(section)
        root.addWidget(self.settings_widget)

    def _card(self, title: str, parent: QWidget | None = None) -> tuple[QWidget, QVBoxLayout]:
        if not self._framed:
            section = QWidget(parent or self)
            layout = QVBoxLayout(section)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(TOOLBAR_SPACING)
            heading = QLabel(title, section)
            heading.setStyleSheet("font-size: 13px; font-weight: 600;")
            layout.addWidget(heading)
            return section, layout
        card = SimpleCardWidget(parent or self)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(*PANEL_CONTENT_MARGINS)
        layout.setSpacing(TOOLBAR_SPACING)
        heading = QLabel(title, card)
        heading.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(heading)
        return card, layout

    def _build_templates_card(self) -> QWidget:
        card, layout = self._card("投稿模板")

        layout.addWidget(QLabel("插入变量:", card))
        variables_flow = ResponsiveFlowLayout(
            horizontal_spacing=TOOLBAR_SPACING, vertical_spacing=6
        )
        for name in _TEMPLATE_VARIABLES:
            token = f"${{{name}}}"
            button = PushButton(token, card)
            button.setObjectName(f"videoSubmissionTemplateVariable_{name}")
            button.clicked.connect(
                lambda _checked=False, value=token: self._insert_placeholder(value)
            )
            variables_flow.addWidget(button)
        layout.addLayout(variables_flow)

        form = QFormLayout()
        form.setSpacing(6)
        form.setRowWrapPolicy(QFormLayout.WrapAllRows)
        self.title_template_edit = LineEdit(card)
        self.title_template_edit.setObjectName("videoSubmissionTitleTemplateEdit")
        self.title_template_edit.textChanged.connect(self._on_template_changed)
        self.title_template_edit.installEventFilter(self)
        form.addRow("标题模板:", self.title_template_edit)

        self.description_template_edit = TextEdit(card)
        self.description_template_edit.setObjectName(
            "videoSubmissionDescriptionTemplateEdit"
        )
        self.description_template_edit.setMinimumHeight(120)
        self.description_template_edit.textChanged.connect(self._on_template_changed)
        self.description_template_edit.installEventFilter(self)
        form.addRow("简介模板:", self.description_template_edit)
        layout.addLayout(form)
        return card

    def _build_tag_groups_card(self) -> QWidget:
        card, layout = self._card("标签组")

        self.tag_group_selector = ResponsiveComboBox(card)
        # 原常驻说明改为工具提示。
        self.tag_group_selector.setToolTip(
            "标签组保存可复用的标签模板，按当前来源资料展开时不会改写组定义。"
        )
        self.tag_group_selector.setObjectName("videoSubmissionTagGroupSelector")
        self.tag_group_selector.currentIndexChanged.connect(self._on_tag_group_selected)
        self.tag_group_new_button = PushButton("新建", card)
        self.tag_group_new_button.setObjectName("videoSubmissionTagGroupNewButton")
        self.tag_group_new_button.clicked.connect(self._create_tag_group)
        self.tag_group_duplicate_button = PushButton("复制", card)
        self.tag_group_duplicate_button.setObjectName(
            "videoSubmissionTagGroupDuplicateButton"
        )
        self.tag_group_duplicate_button.clicked.connect(self._duplicate_tag_group)
        self.tag_group_delete_button = PushButton("删除", card)
        self.tag_group_delete_button.setObjectName("videoSubmissionTagGroupDeleteButton")
        self.tag_group_delete_button.clicked.connect(self._delete_tag_group)
        group_controls = QWidget(card)
        group_controls_layout = QVBoxLayout(group_controls)
        group_controls_layout.setContentsMargins(0, 0, 0, 0)
        group_controls_layout.setSpacing(TOOLBAR_SPACING)
        group_controls_layout.addWidget(self.tag_group_selector)
        group_actions = ResponsiveFlowLayout(
            horizontal_spacing=TOOLBAR_SPACING, vertical_spacing=6
        )
        group_actions.addWidget(self.tag_group_new_button)
        group_actions.addWidget(self.tag_group_duplicate_button)
        group_actions.addWidget(self.tag_group_delete_button)
        group_controls_layout.addLayout(group_actions)

        form = QFormLayout()
        form.setSpacing(6)
        form.setRowWrapPolicy(QFormLayout.WrapAllRows)
        form.addRow("标签组:", group_controls)
        self.tag_group_name_edit = LineEdit(card)
        self.tag_group_name_edit.setObjectName("videoSubmissionTagGroupNameEdit")
        self.tag_group_name_edit.setPlaceholderText("给这组标签起个名字")
        self.tag_group_name_edit.textChanged.connect(self._on_tag_group_name_changed)
        form.addRow("组名称:", self.tag_group_name_edit)

        self.tag_group_tags_edit = LineEdit(card)
        self.tag_group_tags_edit.setObjectName("videoSubmissionTagGroupTagsEdit")
        self.tag_group_tags_edit.setPlaceholderText("使用逗号分隔标签")
        self.tag_group_tags_edit.textChanged.connect(self._on_tag_group_tags_changed)
        self.tag_group_tags_copy_button = PushButton("复制", card)
        self.tag_group_tags_copy_button.clicked.connect(
            lambda: self.copy_text(self.tag_group_tags_edit.text())
        )
        form.addRow(
            "标签:", self._row(self.tag_group_tags_edit, self.tag_group_tags_copy_button)
        )

        self.tag_group_default_check = CheckBox("设为默认组", card)
        self.tag_group_default_check.setObjectName("videoSubmissionTagGroupDefaultCheck")
        self.tag_group_default_check.toggled.connect(self._on_tag_group_default_changed)
        form.addRow("默认选择:", self.tag_group_default_check)

        placeholder_group = QWidget(card)
        placeholder_layout = QVBoxLayout(placeholder_group)
        placeholder_layout.setContentsMargins(0, 0, 0, 0)
        placeholder_layout.setSpacing(TOOLBAR_SPACING)
        placeholder_flow = ResponsiveFlowLayout(
            horizontal_spacing=TOOLBAR_SPACING, vertical_spacing=6
        )
        self.tag_group_placeholder_buttons: dict[str, PushButton] = {}
        for name in _TEMPLATE_VARIABLES:
            token = f"${{{name}}}"
            button = PushButton(token, card)
            button.setObjectName(f"videoSubmissionTagGroupVariable_{name}")
            button.clicked.connect(
                lambda _checked=False, value=token: self._insert_into_group(value)
            )
            self.tag_group_placeholder_buttons[name] = button
            placeholder_flow.addWidget(button)
        placeholder_layout.addLayout(placeholder_flow)
        form.addRow("插入变量:", placeholder_group)

        self.tag_group_status_label = QLabel(card)
        self.tag_group_status_label.setObjectName("videoSubmissionTagGroupStatusLabel")
        self.tag_group_status_label.setProperty("muted", True)
        self.tag_group_status_label.setWordWrap(True)
        form.addRow("标签状态:", self.tag_group_status_label)
        layout.addLayout(form)
        return card

    def _build_preview_card(self) -> QWidget:
        card, layout = self._card("模板结果")
        self.preview_source_label = QLabel("按视频投稿页当前稿件的来源资料预览。", card)
        self.preview_source_label.setObjectName("videoSubmissionTemplatePreviewSource")
        self.preview_source_label.setProperty("muted", True)
        self.preview_source_label.setWordWrap(True)
        layout.addWidget(self.preview_source_label)
        form = QFormLayout()
        form.setSpacing(6)
        form.setRowWrapPolicy(QFormLayout.WrapAllRows)

        self.title_preview_edit = LineEdit(card)
        self.title_preview_edit.setObjectName("videoSubmissionTitlePreview")
        self.title_preview_edit.setReadOnly(True)
        self.title_preview_copy_button = PushButton("复制", card)
        self.title_preview_copy_button.clicked.connect(
            lambda: self.copy_text(self.title_preview_edit.text())
        )
        form.addRow(
            "标题预览:", self._row(self.title_preview_edit, self.title_preview_copy_button)
        )

        self.description_preview_edit = TextEdit(card)
        self.description_preview_edit.setObjectName("videoSubmissionDescriptionPreview")
        self.description_preview_edit.setReadOnly(True)
        self.description_preview_edit.setMinimumHeight(100)
        self.description_preview_copy_button = PushButton("复制", card)
        self.description_preview_copy_button.clicked.connect(
            lambda: self.copy_text(self.description_preview_edit.toPlainText())
        )
        description_row = QHBoxLayout()
        description_row.setContentsMargins(0, 0, 0, 0)
        description_row.addWidget(self.description_preview_edit, 1)
        description_row.addWidget(
            self.description_preview_copy_button, 0, Qt.AlignmentFlag.AlignTop
        )
        form.addRow("简介预览:", _wrap_layout(description_row))
        layout.addLayout(form)

        self.copy_all_preview_button = PushButton("复制全部模板结果", card)
        self.copy_all_preview_button.clicked.connect(self._copy_all_previews)
        layout.addWidget(self.copy_all_preview_button, 0, Qt.AlignmentFlag.AlignRight)

        self.template_error_label = QLabel("", card)
        self.template_error_label.setObjectName("videoSubmissionTemplateErrorLabel")
        self.template_error_label.setProperty("muted", True)
        self.template_error_label.setWordWrap(True)
        self.template_error_label.setVisible(False)
        layout.addWidget(self.template_error_label)
        return card

    @staticmethod
    def _row(*widgets: QWidget) -> QWidget:
        layout = QBoxLayout(QBoxLayout.LeftToRight)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(TOOLBAR_SPACING)
        for widget in widgets:
            layout.addWidget(widget)
        if len(widgets) > 1:
            layout.setStretch(0, 1)
        return _wrap_layout(layout)

    def tag_groups(self) -> tuple[TagGroup, ...]:
        """Return the unexpanded global group definitions."""
        return tuple(self._tag_groups)

    def serialize_settings(self) -> dict[str, object]:
        """Serialize reusable settings only; never include current source values."""
        return {
            "title_template": self.title_template_edit.text(),
            "description_template": self.description_template_edit.toPlainText(),
            "tag_groups": tag_groups_to_mapping(self._tag_groups),
        }

    def apply_settings(self, data: Mapping[str, object] | None) -> None:
        """Load global templates and tag group definitions from a settings mapping."""
        if not isinstance(data, Mapping):
            return

        changed_templates = False
        title_template = data.get("title_template")
        description_template = data.get("description_template")
        signal_states = [
            (self.title_template_edit, self.title_template_edit.blockSignals(True)),
            (
                self.description_template_edit,
                self.description_template_edit.blockSignals(True),
            ),
        ]
        try:
            if isinstance(title_template, str):
                changed_templates = changed_templates or (
                    title_template != self.title_template_edit.text()
                )
                self.title_template_edit.setText(title_template)
            if isinstance(description_template, str):
                changed_templates = changed_templates or (
                    description_template
                    != self.description_template_edit.toPlainText()
                )
                self.description_template_edit.setPlainText(description_template)
        finally:
            for widget, was_blocked in signal_states:
                widget.blockSignals(was_blocked)

        groups_changed = False
        if "tag_groups" in data:
            groups = list(load_tag_groups(data.get("tag_groups")))
            groups_changed = groups != self._tag_groups
            self._tag_groups = groups
            self._current_tag_group = 0 if groups else -1
            self._refresh_tag_group_selector()

        self._render_preview()
        if changed_templates:
            self.templates_changed.emit()
        if groups_changed:
            self.tag_groups_changed.emit(tuple(self._tag_groups))

    def render_for(self, values: Mapping[str, object] | None) -> TemplateRenderResult:
        """Render both templates using one source mapping.

        ``values`` may include metadata-only variables such as ``handle``.
        The returned ``title`` and ``description`` include the legacy fallback
        for empty template output; ``*_preview`` retain the literal rendered
        preview text, which may be empty.
        """
        self._render_values = self._normalize_render_values(values)
        self._render_result = self.render_result_for(values)
        self._update_preview_widgets(self._render_result)
        return self._render_result

    def render_result_for(
        self, values: Mapping[str, object] | None
    ) -> TemplateRenderResult:
        """Compute a render result without changing the current preview state."""
        return self._render_preview_for(self._normalize_render_values(values))

    def rendered_tag_groups_for(
        self,
        values: Mapping[str, object] | None,
        *,
        groups: Iterable[TagGroup] | None = None,
    ) -> tuple[TagGroup, ...]:
        """Expand tag placeholders for one source, preserving group definitions."""
        render_values = self._normalize_render_values(values)
        rendered_groups: list[TagGroup] = []
        for group in self._tag_groups if groups is None else groups:
            rendered_text = format_tag_text(
                self._render_template(tag, render_values)[0] for tag in group.tags
            )
            rendered_groups.append(
                TagGroup(
                    name=group.name,
                    tags=parse_tag_text(rendered_text),
                    is_default=group.is_default,
                )
            )
        return tuple(rendered_groups)

    @staticmethod
    def _normalize_render_values(
        values: Mapping[str, object] | None,
    ) -> dict[str, str]:
        return normalize_render_values(values)

    def _render_preview(self) -> None:
        self._render_result = self._render_preview_for(self._render_values)
        self._update_preview_widgets(self._render_result)

    def _render_preview_for(self, values: dict[str, str]) -> TemplateRenderResult:
        title_preview, title_error = self._render_template(
            self.title_template_edit.text(), values
        )
        description_preview, description_error = self._render_template(
            self.description_template_edit.toPlainText(), values
        )
        title = title_preview.strip()
        if not title:
            title = values.get("TRtitle", "").strip() or values.get("title", "").strip()
        description = (
            description_preview
            if description_preview.strip()
            else values.get("desc", "")
        )
        return TemplateRenderResult(
            title,
            title_error,
            description,
            description_error,
            title_preview,
            description_preview,
        )

    def _update_preview_widgets(self, result: TemplateRenderResult) -> None:
        if self.title_preview_edit.text() != result.title_preview:
            self.title_preview_edit.setText(result.title_preview)
        if self.description_preview_edit.toPlainText() != result.description_preview:
            scroll_bar = self.description_preview_edit.verticalScrollBar()
            scroll_position = scroll_bar.value()
            self.description_preview_edit.setPlainText(result.description_preview)
            scroll_bar.setValue(min(scroll_position, scroll_bar.maximum()))
        problems = [
            f"{label}{message}"
            for label, message in (
                ("标题模板 ", result.title_error),
                ("简介模板 ", result.description_error),
            )
            if message
        ]
        error_text = " · ".join(problems)
        if self.template_error_label.text() != error_text:
            self.template_error_label.setText(error_text)
        if self.template_error_label.isHidden() == bool(problems):
            self.template_error_label.setVisible(bool(problems))

    @classmethod
    def _unknown_placeholders(
        cls, template: str, values: Mapping[str, str]
    ) -> list[str]:
        """Report parsed variable names with no exact substitution key."""
        return unknown_placeholders(template, values)

    @classmethod
    def _render_template(
        cls, template: str, values: Mapping[str, str]
    ) -> tuple[str, str]:
        return render_template(template, values)

    def _on_template_changed(self, *_args) -> None:
        self._render_preview()
        self.templates_changed.emit()

    def _insert_placeholder(self, token: str) -> None:
        widget = self._last_template_widget or self.title_template_edit
        if isinstance(widget, TextEdit):
            widget.insertPlainText(token)
        else:
            widget.insert(token)
        widget.setFocus()

    def _insert_into_group(self, token: str) -> None:
        self.tag_group_tags_edit.insert(token)
        self.tag_group_tags_edit.setFocus()

    def eventFilter(self, watched, event):
        if watched in (self.title_template_edit, self.description_template_edit):
            if event.type() == QEvent.Type.FocusIn:
                self._last_template_widget = watched
        return super().eventFilter(watched, event)

    def _current_group(self) -> TagGroup | None:
        if 0 <= self._current_tag_group < len(self._tag_groups):
            return self._tag_groups[self._current_tag_group]
        return None

    def _refresh_tag_group_selector(self) -> None:
        self._suppress_group_sync = True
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
        self._suppress_group_sync = False
        self._load_current_tag_group()

    def _load_current_tag_group(self) -> None:
        group = self._current_group()
        self._suppress_group_sync = True
        self.tag_group_name_edit.blockSignals(True)
        self.tag_group_tags_edit.blockSignals(True)
        self.tag_group_default_check.blockSignals(True)
        self.tag_group_name_edit.setText(group.name if group else "")
        self.tag_group_tags_edit.setText(format_tag_text(group.tags) if group else "")
        self.tag_group_default_check.setChecked(bool(group and group.is_default))
        self.tag_group_name_edit.blockSignals(False)
        self.tag_group_tags_edit.blockSignals(False)
        self.tag_group_default_check.blockSignals(False)
        self._suppress_group_sync = False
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
        self.tag_group_duplicate_button.setEnabled(
            has_group and len(self._tag_groups) < MAX_TAG_GROUP_COUNT
        )
        self.tag_group_delete_button.setEnabled(has_group)
        self.tag_group_new_button.setEnabled(len(self._tag_groups) < MAX_TAG_GROUP_COUNT)
        self.tag_group_status_label.setText(self._tag_group_status_text(group))

    @staticmethod
    def _tag_group_status_text(group: TagGroup | None) -> str:
        if group is None:
            return "尚未创建标签组。点「新建」开始。"
        text = f"{len(group.tags)}/{MAX_TAG_COUNT} 个标签"
        if len(group.tags) > MAX_TAG_COUNT:
            text += "，已超出 B 站的数量限制。"
        overlong = [tag for tag in group.tags if len(tag) > MAX_TAG_LENGTH]
        if overlong:
            text += (
                f"；单个标签不能超过 {MAX_TAG_LENGTH} 个字符："
                + "、".join(overlong)
            )
        return text

    def _on_tag_group_selected(self, index: int) -> None:
        if self._suppress_group_sync:
            return
        self._current_tag_group = index
        self._load_current_tag_group()

    def _replace_current_group(self, group: TagGroup) -> None:
        self._tag_groups[self._current_tag_group] = group
        self._update_tag_group_controls()
        self.tag_groups_changed.emit(tuple(self._tag_groups))

    def _on_tag_group_name_changed(self, text: str) -> None:
        if self._suppress_group_sync or self._current_group() is None:
            return
        group = self._current_group()
        assert group is not None
        self._replace_current_group(
            TagGroup(name=text.strip(), tags=group.tags, is_default=group.is_default)
        )
        self.tag_group_selector.setItemText(self._current_tag_group, text.strip())

    def _on_tag_group_tags_changed(self, text: str) -> None:
        if self._suppress_group_sync or self._current_group() is None:
            return
        group = self._current_group()
        assert group is not None
        self._replace_current_group(
            TagGroup(
                name=group.name,
                tags=parse_tag_text(text),
                is_default=group.is_default,
            )
        )

    def _on_tag_group_default_changed(self, checked: bool) -> None:
        if self._suppress_group_sync or self._current_group() is None:
            return
        current = self._current_tag_group
        self._tag_groups = [
            TagGroup(
                name=group.name,
                tags=group.tags,
                is_default=checked if index == current else False,
            )
            for index, group in enumerate(self._tag_groups)
        ]
        self._update_tag_group_controls()
        self.tag_groups_changed.emit(tuple(self._tag_groups))

    def _append_tag_group(self, group: TagGroup) -> None:
        self._tag_groups.append(group)
        self._current_tag_group = len(self._tag_groups) - 1
        self._refresh_tag_group_selector()
        self.tag_groups_changed.emit(tuple(self._tag_groups))
        self.tag_group_name_edit.setFocus()
        self.tag_group_name_edit.selectAll()

    def _create_tag_group(self) -> None:
        if len(self._tag_groups) >= MAX_TAG_GROUP_COUNT:
            return
        name = unique_group_name(
            _NEW_TAG_GROUP_NAME, (group.name for group in self._tag_groups)
        )
        self._append_tag_group(TagGroup(name=name))

    def _duplicate_tag_group(self) -> None:
        group = self._current_group()
        if group is None or len(self._tag_groups) >= MAX_TAG_GROUP_COUNT:
            return
        name = unique_group_name(
            group.name, (existing.name for existing in self._tag_groups)
        )
        self._append_tag_group(TagGroup(name=name, tags=group.tags))

    def _delete_tag_group(self) -> None:
        group = self._current_group()
        if group is None:
            return
        if not ask("删除标签组", f"确定删除标签组「{group.name}」吗？", self):
            return
        del self._tag_groups[self._current_tag_group]
        self._current_tag_group = min(
            self._current_tag_group, len(self._tag_groups) - 1
        )
        self._refresh_tag_group_selector()
        self.tag_groups_changed.emit(tuple(self._tag_groups))

    def _copy_all_previews(self) -> None:
        self.copy_text(
            "标题预览:\n"
            + self.title_preview_edit.text()
            + "\n\n简介预览:\n"
            + self.description_preview_edit.toPlainText()
        )

    def copy_text(self, text: str) -> None:
        clipboard = self._clipboard()
        if clipboard is None:
            InfoBar.error(
                title="复制失败",
                content="当前环境不支持剪贴板。",
                parent=self,
                duration=3000,
            )
            return
        clipboard.setText(text)
        InfoBar.success(
            title="已复制",
            content="内容已复制到剪贴板。",
            parent=self,
            duration=2000,
        )

    @staticmethod
    def _clipboard():
        return QApplication.clipboard()
