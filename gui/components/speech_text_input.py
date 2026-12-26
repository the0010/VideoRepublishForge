"""Explicit media/text pairing, kept out of reusable speech preferences."""

from __future__ import annotations

import math
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, LineEdit, PlainTextEdit, PrimaryPushButton, PushButton

from gui.animated_visibility import set_animated_visible
from gui.fluent_dialogs import FileDialog
from gui.fluent_theme import apply_local_qss, apply_primary_button_style
from gui.native_title_bar import install_native_title_bar_sync
from subforge_app.speech.contracts import SourceCue
from subforge_app.speech.text_input import read_text_input, validate_text_input  # noqa: F401 (re-exported)
from subforge_app.srt_parser import parse_with_diagnostics


class SpeechTextInputDialog(QDialog):
    def __init__(self, media_path="", text_input=None, preview_provider=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("手动添加文本")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.resize(560, 480)
        apply_local_qss(self)
        install_native_title_bar_sync(self)
        self._preview_provider = preview_provider
        self._file_input = deepcopy(text_input)
        self._preview_input = None
        self._pasted_text = (text_input or {}).get("text", "")
        self._previous_mode = "file"
        self.text_input = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        note = QLabel("每组完整原文仅用于配对的音视频")
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addWidget(QLabel("对应音视频"))
        media_row = QHBoxLayout()
        self.media_edit = LineEdit()
        self.media_edit.setReadOnly(True)
        self.media_edit.setText(media_path)
        media_button = PushButton("选择音视频")
        media_button.clicked.connect(self._browse_media)
        media_row.addWidget(self.media_edit, 1)
        media_row.addWidget(media_button)
        layout.addLayout(media_row)
        self.source_combo = ComboBox()
        for key, label in (("file", "导入 SRT / TXT"), ("paste", "手动输入文本"), ("preview", "取当前预览原文")):
            self.source_combo.addItem(label, userData=key)
        layout.addWidget(self.source_combo)
        self.file_row = QWidget()
        file_layout = QHBoxLayout(self.file_row)
        file_layout.setContentsMargins(0, 0, 0, 0)
        self.path_edit = LineEdit()
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText("SRT / TXT")
        file_button = PushButton("选择文本")
        file_button.clicked.connect(self._browse_text)
        file_layout.addWidget(self.path_edit, 1)
        file_layout.addWidget(file_button)
        layout.addWidget(self.file_row)
        self.text_edit = PlainTextEdit()
        self.text_edit.setPlaceholderText("粘贴与视频语音一致的原文")
        self.text_edit.setMinimumHeight(100)
        layout.addWidget(self.text_edit, 1)
        self.preview_button = PushButton("读取当前预览原文")
        self.preview_button.setEnabled(callable(preview_provider))
        self.preview_button.clicked.connect(self._take_preview)
        layout.addWidget(self.preview_button)
        hint = QLabel("重新生成将丢弃旧时间，原文须与音轨一致")
        hint.setProperty("muted", True)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        self.feedback_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.feedback_label)
        actions = QHBoxLayout()
        self.recognize_button = PushButton("移除配对")
        self.recognize_button.setEnabled(text_input is not None)
        self.recognize_button.clicked.connect(self.accept)
        actions.addWidget(self.recognize_button)
        actions.addStretch()
        cancel = PushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.add_button = PrimaryPushButton("添加到任务")
        self.add_button.setToolTip("长音视频先由 Qwen ASR 定位全文，再分段对齐；需已安装所选 ASR 模型。")
        apply_primary_button_style(self.add_button)
        self.add_button.clicked.connect(self._submit)
        actions.addWidget(self.add_button)
        layout.addLayout(actions)
        self.source_combo.currentIndexChanged.connect(self._refresh_source)
        if text_input:
            self.path_edit.setText(text_input.get("text_path", ""))
            self.text_edit.setPlainText(text_input.get("text", ""))
            if not text_input.get("text_path"):
                self.source_combo.setCurrentIndex(self.source_combo.findData("paste"))
        self._refresh_source()

    def _refresh_source(self):
        if self._previous_mode == "paste":
            self._pasted_text = self.text_edit.toPlainText()
        mode = self.source_combo.currentData()
        set_animated_visible(self.file_row, mode == "file")
        set_animated_visible(self.preview_button, mode == "preview")
        self.text_edit.setReadOnly(mode != "paste")
        if mode == "paste":
            self.text_edit.setPlainText(self._pasted_text)
        else:
            value = self._file_input if mode == "file" else self._preview_input
            self.text_edit.setPlainText((value or {}).get("text", ""))
        self._previous_mode = mode

    def _browse_media(self):
        from gui.pages.whisper_transcribe_page import _AUDIO_FILTER
        path, _ = FileDialog.getOpenFileName(self, "选择对应音视频", "", _AUDIO_FILTER)
        if path:
            self.media_edit.setText(path)

    def _browse_text(self):
        path, _ = FileDialog.getOpenFileName(self, "选择文本", "", "字幕或文本 (*.srt *.txt)")
        if path:
            try:
                self._file_input = read_text_input(path)
                self.path_edit.setText(path)
                self.text_edit.setPlainText(self._file_input["text"])
                self.feedback_label.clear()
            except (ValueError, OSError, UnicodeError) as error:
                self.feedback_label.setText(str(error))

    def _take_preview(self):
        try:
            self._preview_input = validate_text_input(self._preview_provider())
            self.text_edit.setPlainText(self._preview_input["text"])
            self.feedback_label.setText("已读取当前预览原文")
        except Exception as error:
            self.feedback_label.setText(str(error))

    def _submit(self):
        try:
            if not Path(self.media_edit.text()).is_file():
                raise ValueError("请选择对应音视频")
            if self.source_combo.currentData() == "paste":
                value = {"text": self.text_edit.toPlainText()}
            else:
                value = (self._file_input if self.source_combo.currentData() == "file" else self._preview_input) or {}
            self.text_input = validate_text_input(value)
        except (ValueError, OSError) as error:
            self.feedback_label.setText(str(error))
            return
        self.accept()
