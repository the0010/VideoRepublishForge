"""CC-subtitle track picker for the bilibili archive form.

One row per track: a language combo, a file path, browse and remove.  The list
starts empty -- attaching subtitles is opt-in, because it makes the upload task
sit through transcoding (minutes) before it can finish.

Language codes come from :mod:`media_sink.bili.subtitles` rather than being spelled
out here.  bilibili takes **bare ISO 639-1 codes**: ``zh`` is Simplified Chinese and
``zh-CN`` is rejected outright, which is exactly the kind of detail a hand-written
combo drifts away from.
"""

from __future__ import annotations

import os
from pathlib import Path

from PyQt5.QtCore import pyqtSignal as Signal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, LineEdit, PushButton, ToolButton

from gui.fluent_dialogs import FileDialog
from media_sink.models import SubtitleTrack
from subforge_app.submission_languages import (  # noqa: F401 - re-exported names
    LANGUAGE_CHOICES,
    SETTINGS_LANGUAGE_CODES,
    subtitle_language_for,
)

SUBTITLE_FILTER = "字幕文件 (*.srt);;所有文件 (*)"

class BiliSubtitleRow(QWidget):
    """One (language, file) pair."""

    changed = Signal()
    remove_requested = Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        self.language_combo = ComboBox()
        self.language_combo.setObjectName("biliSubtitleLanguageCombo")
        for code, label in LANGUAGE_CHOICES:
            self.language_combo.addItem(label, userData=code)
        self.language_combo.setFixedWidth(140)
        row.addWidget(self.language_combo)

        self.path_edit = LineEdit()
        self.path_edit.setObjectName("biliSubtitlePathEdit")
        self.path_edit.setPlaceholderText("选择 .srt 字幕文件")
        row.addWidget(self.path_edit, 1)

        self.browse_button = PushButton("浏览...")
        self.browse_button.setObjectName("biliSubtitleBrowseButton")
        row.addWidget(self.browse_button)

        self.remove_button = ToolButton()
        self.remove_button.setObjectName("biliSubtitleRemoveButton")
        self.remove_button.setText("×")
        self.remove_button.setToolTip("移除这条字幕")
        row.addWidget(self.remove_button)

        self.browse_button.clicked.connect(self._browse)
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self))
        self.path_edit.textChanged.connect(self.changed.emit)
        self.language_combo.currentIndexChanged.connect(self.changed.emit)

    def _browse(self, *_args) -> None:
        start_dir = ""
        current = self.path_edit.text().strip()
        if current:
            parent = Path(current).expanduser().parent
            if parent.is_dir():
                start_dir = str(parent)
        path, _ = FileDialog.getOpenFileName(
            self, "选择字幕文件", start_dir, SUBTITLE_FILTER
        )
        if path:
            self.path_edit.setText(path)

    @property
    def lan(self) -> str:
        return self.language_combo.currentData() or ""

    def set_lan(self, code: str) -> None:
        index = self.language_combo.findData(code)
        if index >= 0:
            self.language_combo.setCurrentIndex(index)

    @property
    def path(self) -> str:
        return self.path_edit.text().strip()

    def set_path(self, value: str) -> None:
        self.path_edit.setText(value)

    def track(self) -> SubtitleTrack | None:
        """The track this row describes, or ``None`` while the path is empty."""
        path = self.path
        return SubtitleTrack(path=path, lan=self.lan) if path else None

    def file_error(self) -> str | None:
        """Why this row's file cannot be read, or ``None`` when it is fine."""
        path = self.path
        if not path:
            return None
        expanded = Path(path).expanduser()
        if not expanded.exists():
            return f"字幕文件不存在：{expanded.name}"
        if not expanded.is_file():
            return f"字幕路径不是文件：{expanded.name}"
        if not os.access(expanded, os.R_OK):
            return f"字幕文件无法读取：{expanded.name}"
        if expanded.stat().st_size == 0:
            return f"字幕文件是空的：{expanded.name}"
        return None


class BiliSubtitleList(QWidget):
    """The rows, subtitle actions, and an inline hint."""

    changed = Signal()
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[BiliSubtitleRow] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.rows_container = QWidget()
        self._rows_layout = QVBoxLayout(self.rows_container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(6)
        root.addWidget(self.rows_container)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        self.add_button = PushButton("添加字幕")
        self.add_button.setObjectName("biliSubtitleAddButton")
        footer.addWidget(self.add_button)
        self.refresh_button = PushButton("刷新字幕")
        self.refresh_button.setObjectName("biliSubtitleRefreshButton")
        footer.addWidget(self.refresh_button)
        self.hint_label = QLabel()
        self.hint_label.setObjectName("biliSubtitleHintLabel")
        self.hint_label.setProperty("muted", True)
        self.hint_label.setWordWrap(True)
        footer.addWidget(self.hint_label, 1)
        root.addLayout(footer)

        self.add_button.clicked.connect(lambda: self.add_row())
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self._refresh_hint()

    # ------------------------------------------------------------------ #
    # rows
    # ------------------------------------------------------------------ #
    def add_row(self, *, lan: str = "", path: str = "") -> BiliSubtitleRow:
        row = BiliSubtitleRow(self.rows_container)
        if lan:
            row.set_lan(lan)
        elif self._rows:
            # Second and later rows default to the first unused language so a
            # two-track (译文 + 原文) submission needs no combo fiddling.
            used = {existing.lan for existing in self._rows}
            for code, _label in LANGUAGE_CHOICES:
                if code not in used:
                    row.set_lan(code)
                    break
        if path:
            row.set_path(path)
        row.changed.connect(self._on_row_changed)
        row.remove_requested.connect(self.remove_row)
        self._rows.append(row)
        self._rows_layout.addWidget(row)
        self._refresh_hint()
        self.changed.emit()
        return row

    def remove_row(self, row: BiliSubtitleRow) -> None:
        if row not in self._rows:
            return
        self._rows.remove(row)
        row.hide()
        self._rows_layout.removeWidget(row)
        row.deleteLater()
        self._refresh_hint()
        self.changed.emit()

    def clear(self) -> None:
        for row in list(self._rows):
            self.remove_row(row)

    @property
    def rows(self) -> tuple[BiliSubtitleRow, ...]:
        return tuple(self._rows)

    # ------------------------------------------------------------------ #
    # state
    # ------------------------------------------------------------------ #
    def tracks(self) -> tuple[SubtitleTrack, ...]:
        """Rows with a path, in display order.  Empty rows are simply skipped."""
        return tuple(
            track for row in self._rows if (track := row.track()) is not None
        )

    def set_tracks(self, tracks) -> None:
        self.clear()
        for track in tracks:
            self.add_row(lan=track.lan, path=track.path)

    def errors(self) -> tuple[str, ...]:
        """Blocking problems: unreadable files and duplicate languages."""
        problems: list[str] = []
        for row in self._rows:
            error = row.file_error()
            if error:
                problems.append(error)
        seen: dict[str, int] = {}
        for track in self.tracks():
            seen[track.lan] = seen.get(track.lan, 0) + 1
        for lan, count in seen.items():
            if count > 1:
                label = dict(LANGUAGE_CHOICES).get(lan, lan)
                problems.append(
                    f"同一语言（{label}）配了 {count} 条字幕，后一条会覆盖前一条。"
                )
        return tuple(problems)

    def _on_row_changed(self, *_args) -> None:
        self._refresh_hint()
        self.changed.emit()

    def _refresh_hint(self) -> None:
        count = len(self.tracks())
        if not self._rows:
            self.hint_label.setText("未添加字幕。投稿后不会等待转码。")
            return
        if count:
            self.hint_label.setText(
                f"已选 {count} 条。字幕在稿件转码完成后上传，任务会多等几分钟。"
            )
        else:
            self.hint_label.setText("请为已添加的行选择字幕文件。")
