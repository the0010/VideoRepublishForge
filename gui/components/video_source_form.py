"""Editable source metadata fields for the unified video submission page."""

from __future__ import annotations

from collections.abc import Callable, Mapping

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
from qfluentwidgets import InfoBar, LineEdit, PushButton, SimpleCardWidget, TextEdit


def _wrap_layout(layout) -> QWidget:
    wrapper = QWidget()
    wrapper.setLayout(layout)
    return wrapper


class VideoSourceForm(QWidget):
    """Show and edit source metadata without owning video or record state.

    Values use the same field names as the former ``VideoFormPage`` edit
    mapping. ``load_source`` is intended for controller-driven batch restores
    and blocks widget signals while it updates the fields.
    """

    source_changed = Signal(str, str)
    translate_requested = Signal()

    def __init__(self, parent: QWidget | None = None, *, framed: bool = True) -> None:
        super().__init__(parent)
        self.setObjectName("videoSourceForm")
        # 放在工作区表面里时不再套卡片，只保留标题（framed=False）。
        self._framed = framed
        self._copy_all_values_provider: Callable[[], Mapping[str, object]] | None = None
        self._responsive_rows: list[tuple[QWidget, QBoxLayout, tuple[QWidget, ...]]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        card = SimpleCardWidget(self) if self._framed else QWidget(self)
        card_layout = QVBoxLayout(card)
        if self._framed:
            card_layout.setContentsMargins(14, 12, 14, 12)
        else:
            card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(10)
        heading = QLabel("来源资料")
        heading.setStyleSheet(
            f"font-size: {15 if self._framed else 13}px; font-weight: 600;"
        )
        card_layout.addWidget(heading)

        self.copy_all_button = PushButton("全部复制", card)
        self.copy_all_button.clicked.connect(self._copy_all)
        card_layout.addWidget(self.copy_all_button, 0, Qt.AlignmentFlag.AlignRight)

        form = QFormLayout()
        form.setSpacing(6)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)

        self.title_edit = LineEdit(card)
        self.title_edit.setObjectName("videoSourceTitleEdit")
        self.title_edit.textChanged.connect(
            lambda value: self._emit_source_changed("title", value)
        )
        self.title_copy_button = self._make_copy_button(
            lambda: self.title_edit.text(), card
        )
        form.addRow("原标题:", self._row(self.title_edit, self.title_copy_button))

        self.url_edit = LineEdit(card)
        self.url_edit.setObjectName("videoSourceUrlEdit")
        self.url_edit.textChanged.connect(
            lambda value: self._emit_source_changed("url", value)
        )
        self.url_copy_button = self._make_copy_button(lambda: self.url_edit.text(), card)
        form.addRow("原视频 URL:", self._row(self.url_edit, self.url_copy_button))

        self.translated_title_edit = LineEdit(card)
        self.translated_title_edit.setObjectName("videoSourceTranslatedTitleEdit")
        self.translated_title_edit.setPlaceholderText("可手动填写或请求翻译")
        self.translated_title_edit.textChanged.connect(
            lambda value: self._emit_source_changed("translated_title", value)
        )
        self.translate_button = PushButton("翻译标题", card)
        self.translate_button.setObjectName("videoSourceTranslateButton")
        self.translate_button.setToolTip("仅翻译原标题，不修改已有推荐候选")
        self.translate_button.clicked.connect(self._request_translation)
        self.translated_title_copy_button = self._make_copy_button(
            lambda: self.translated_title_edit.text(), card
        )
        form.addRow(
            "翻译后标题:",
            self._row(
                self.translated_title_edit,
                self.translate_button,
                self.translated_title_copy_button,
            ),
        )

        self.uploader_edit = LineEdit(card)
        self.uploader_edit.setObjectName("videoSourceUploaderEdit")
        self.uploader_edit.textChanged.connect(
            lambda value: self._emit_source_changed("uploader", value)
        )
        self.uploader_copy_button = self._make_copy_button(
            lambda: self.uploader_edit.text(), card
        )
        form.addRow("上传者:", self._row(self.uploader_edit, self.uploader_copy_button))

        self.description_edit = TextEdit(card)
        self.description_edit.setObjectName("videoSourceDescriptionEdit")
        self.description_edit.setMinimumHeight(150)
        self.description_edit.textChanged.connect(
            lambda: self._emit_source_changed(
                "description", self.description_edit.toPlainText()
            )
        )
        self.description_copy_button = self._make_copy_button(
            lambda: self.description_edit.toPlainText(), card
        )
        form.addRow(
            "原简介:", self._row(self.description_edit, self.description_copy_button)
        )

        card_layout.addLayout(form)
        root.addWidget(card)

    def _row(self, *widgets: QWidget) -> QWidget:
        layout = QBoxLayout(QBoxLayout.LeftToRight)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for widget in widgets:
            layout.addWidget(widget)
        if len(widgets) > 1:
            layout.setStretch(0, 1)
        wrapper = QWidget()
        wrapper.setLayout(layout)
        wrapper.installEventFilter(self)
        self._responsive_rows.append((wrapper, layout, tuple(widgets)))
        return wrapper

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Resize:
            for wrapper, layout, widgets in self._responsive_rows:
                if wrapper is not watched:
                    continue
                minimum_width = sum(widget.minimumSizeHint().width() for widget in widgets)
                minimum_width += layout.spacing() * max(0, len(widgets) - 1)
                direction = (
                    QBoxLayout.LeftToRight
                    if event.size().width() >= minimum_width
                    else QBoxLayout.TopToBottom
                )
                if layout.direction() != direction:
                    layout.setDirection(direction)
                    layout.invalidate()
                break
        return super().eventFilter(watched, event)

    def _make_copy_button(self, getter, parent: QWidget) -> PushButton:
        button = PushButton("复制", parent)
        button.clicked.connect(lambda: self.copy_text(getter()))
        return button

    def _emit_source_changed(self, field: str, value: str) -> None:
        self.source_changed.emit(field, value)

    def source_values(self) -> dict[str, str]:
        """Return the five visible source fields as a fresh mapping."""
        return {
            "title": self.title_edit.text(),
            "url": self.url_edit.text(),
            "translated_title": self.translated_title_edit.text(),
            "uploader": self.uploader_edit.text(),
            "description": self.description_edit.toPlainText(),
        }

    def load_source(self, values: Mapping[str, object] | None) -> None:
        """Batch-load all source fields without emitting ``source_changed``."""
        source = values if isinstance(values, Mapping) else {}

        def text_for(field: str) -> str:
            value = source.get(field, "")
            return "" if value is None else str(value)

        widgets_and_values = (
            (self.title_edit, text_for("title")),
            (self.url_edit, text_for("url")),
            (self.translated_title_edit, text_for("translated_title")),
            (self.uploader_edit, text_for("uploader")),
            (self.description_edit, text_for("description")),
        )
        prior_states = [(widget, widget.blockSignals(True)) for widget, _ in widgets_and_values]
        try:
            for widget, value in widgets_and_values:
                if isinstance(widget, TextEdit):
                    if widget.toPlainText() != value:
                        widget.setPlainText(value)
                elif widget.text() != value:
                    widget.setText(value)
        finally:
            for widget, was_blocked in prior_states:
                widget.blockSignals(was_blocked)

    def _request_translation(self) -> None:
        if self.title_edit.text().strip():
            self.translate_requested.emit()

    def _copy_all(self) -> None:
        extra_values: Mapping[str, object] | None = None
        if self._copy_all_values_provider is not None:
            try:
                extra_values = self._copy_all_values_provider()
            except Exception:
                extra_values = None
        self.copy_all(extra_values)

    def set_copy_all_values_provider(
        self, provider: Callable[[], Mapping[str, object]] | None
    ) -> None:
        """Let the session controller include current previews and final values."""
        self._copy_all_values_provider = provider

    def copy_all(self, extra_values: Mapping[str, object] | None = None) -> None:
        """Copy source fields and optional controller-provided preview values.

        ``extra_values`` may contain ``tag_preview``, ``category_preview``,
        ``title_preview`` and/or ``description_preview``. Preview ownership
        stays with the controller/template component.
        """
        values = self.source_values()
        lines = [
            f"原标题: {values['title']}",
            f"原视频 URL: {values['url']}",
            f"翻译后标题: {values['translated_title']}",
            f"上传者: {values['uploader']}",
            "原简介:",
            values["description"],
        ]
        extra = extra_values if isinstance(extra_values, Mapping) else {}
        optional_labels = (
            ("tag_preview", "推荐标签候选（未应用）"),
            ("category_preview", "推荐分区候选（未应用）"),
            ("title_preview", "标题模板预览"),
            ("description_preview", "简介模板预览"),
            ("final_title", "最终投稿标题"),
            ("final_description", "最终投稿简介"),
            ("final_category", "最终投稿分区"),
            ("final_tags", "最终投稿标签"),
        )
        available = [
            (key, label)
            for key, label in optional_labels
            if key in extra and extra[key] is not None
        ]
        if available:
            lines.append("")
            for key, label in available:
                lines.extend((f"{label}:", str(extra[key])))
        self.copy_text("\n".join(lines))

    def copy_text(self, text: str) -> None:
        clipboard = QApplication.clipboard()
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
