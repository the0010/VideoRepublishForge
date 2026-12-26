from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
)
from qfluentwidgets import CheckBox, LineEdit, PrimaryPushButton, PushButton

from gui.components.responsive_widgets import ResponsiveComboBox
from gui.fluent_dialogs import FileDialog
from gui.fluent_theme import apply_primary_button_style
from gui.native_title_bar import install_native_title_bar_sync
from gui.online_video_queue import format_size_estimate
from media_source.errors import NoFormatsError
from media_source.format_selector import FormatSelector
from media_source.models import DownloadSelection, MediaFormat, MediaInfo, SubtitleTrack
from media_source.size_estimator import estimate_format_size, estimate_selection_size


class OnlineVideoParameterDialog(QDialog):
    """Collect one explicit stream selection and its download destination."""

    download_requested = Signal(object, str, str, str, bool)

    def __init__(
        self,
        media: MediaInfo,
        *,
        output_dir: str,
        preferred_audio_languages: tuple[str, ...],
        download_thumbnail: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._media = media
        self._selector = FormatSelector()
        self._download_thumbnail = download_thumbnail
        self.setWindowTitle("下载参数")
        self.setMinimumWidth(640)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint)
        install_native_title_bar_sync(self)
        self._build_ui(output_dir, preferred_audio_languages)
        self._refresh_selection()

    def _build_ui(self, output_dir: str, preferred_audio_languages: tuple[str, ...]) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(12)

        info = QFormLayout()
        info.addRow("标题:", self._label(self._media.title))
        info.addRow("来源:", self._label(self._media.uploader or "-"))
        info.addRow("时长:", QLabel(self._duration_text()))
        layout.addLayout(info)

        form = QFormLayout()
        self.video_combo = ResponsiveComboBox()
        # 合流档位按音轨语言排序：站点强制 SABR 时，同一画质会按每种配音语言各出
        # 一条，不排序就等于让用户在十几条看起来一模一样的 1080p 里凭运气挑。
        muxed_streams = sorted(
            self._selector.muxed_streams(self._media.formats),
            key=lambda item: self._selector.muxed_score(item, preferred_audio_languages),
            reverse=True,
        )
        for media_format in (*self._selector.video_streams(self._media.formats), *muxed_streams):
            self.video_combo.addItem(self._video_label(media_format), userData=media_format.format_id)
        self.video_combo.currentIndexChanged.connect(self._refresh_selection)
        form.addRow("视频流:", self.video_combo)

        self.audio_combo = ResponsiveComboBox()
        for media_format in sorted(
            self._selector.audio_streams(self._media.formats),
            key=lambda item: self._selector.audio_score(item, preferred_audio_languages),
        ):
            self.audio_combo.addItem(self._audio_label(media_format), userData=media_format.format_id)
        self.audio_combo.currentIndexChanged.connect(self._refresh_selection)
        form.addRow("音频流:", self.audio_combo)

        self.audio_only_checkbox = CheckBox("仅下载音频")
        self.audio_only_checkbox.toggled.connect(self._refresh_selection)
        form.addRow("下载模式:", self.audio_only_checkbox)

        self.download_thumbnail_checkbox = CheckBox("下载封面 (JPG)")
        self.download_thumbnail_checkbox.setChecked(self._download_thumbnail)
        form.addRow("下载封面:", self.download_thumbnail_checkbox)

        # 站点自带的字幕：选中一条就能跳过整个**转录**环节（视频照常下载），
        # 所以它和视频/音频流并列摆在这里，而不是藏在下载完成之后。
        self.subtitle_combo = ResponsiveComboBox()
        for track in self._subtitle_tracks():
            self.subtitle_combo.addItem(
                self._subtitle_label(track), userData=(track.language, track.automatic)
            )
        if self.subtitle_combo.count() == 0:
            self.subtitle_combo.addItem("该视频没有可用的在线字幕")
            self.subtitle_combo.setEnabled(False)
        form.addRow("在线字幕:", self.subtitle_combo)

        self.container_label = QLabel()
        self.container_label.setProperty("muted", True)
        form.addRow("输出容器:", self.container_label)

        # The one number that decides whether a selection is worth starting on a
        # metered or slow link, and the combos alone cannot show it: a merge
        # costs video + audio, not whichever line the user is looking at.
        self.size_label = QLabel()
        self.size_label.setProperty("muted", True)
        form.addRow("预计大小:", self.size_label)

        output_row = QHBoxLayout()
        self.output_dir_edit = LineEdit()
        self.output_dir_edit.setText(output_dir)
        output_row.addWidget(self.output_dir_edit, 1)
        browse = PushButton("浏览...")
        browse.clicked.connect(self._browse_output_dir)
        output_row.addWidget(browse)
        form.addRow("输出目录:", output_row)

        self.filename_edit = LineEdit()
        self.filename_edit.setText(self._media.title)
        form.addRow("文件名:", self.filename_edit)
        layout.addLayout(form)

        self.error_label = QLabel()
        self.error_label.setProperty("muted", True)
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        actions = QHBoxLayout()
        actions.addStretch()
        queue_button = PushButton("下载并加入队列")
        queue_button.clicked.connect(lambda: self._request_download("queue"))
        actions.addWidget(queue_button)
        transcribe_button = PrimaryPushButton("下载并立即转录")
        apply_primary_button_style(transcribe_button)
        transcribe_button.clicked.connect(lambda: self._request_download("transcribe"))
        actions.addWidget(transcribe_button)
        self.subtitle_button = PushButton("下载视频 + 在线字幕（跳过转录）")
        self.subtitle_button.setEnabled(bool(self._subtitle_tracks()))
        self.subtitle_button.clicked.connect(lambda: self._request_download("subtitle"))
        actions.addWidget(self.subtitle_button)
        cancel = PushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        layout.addLayout(actions)

        try:
            selection = self._selector.select(self._media.formats, preferred_audio_languages)
        except NoFormatsError:
            selection = None
        if selection:
            video_index = self.video_combo.findData(selection.video_format_id)
            if video_index >= 0:
                self.video_combo.setCurrentIndex(video_index)
            audio_index = self.audio_combo.findData(selection.audio_format_id)
            if audio_index >= 0:
                self.audio_combo.setCurrentIndex(audio_index)

    @staticmethod
    def _label(value: str) -> QLabel:
        label = QLabel(value)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        return label

    def _subtitle_tracks(self) -> tuple[SubtitleTrack, ...]:
        """One entry per (language, kind); yt-dlp lists a track once per format."""
        tracks: list[SubtitleTrack] = []
        seen: set[tuple[str, bool]] = set()
        for track in self._media.subtitles:
            key = (track.language, track.automatic)
            if not track.language or key in seen:
                continue
            seen.add(key)
            tracks.append(track)
        # 作者上传的字幕排在自动生成的前面：前者质量更高，也是默认要选中的那条。
        return tuple(sorted(tracks, key=lambda item: (item.automatic, item.language)))

    @staticmethod
    def _subtitle_label(track: SubtitleTrack) -> str:
        kind = "自动生成" if track.automatic else "作者提供"
        name = f" | {track.name}" if track.name else ""
        return f"{track.language} | {kind}{name}"

    def subtitle_selection(self) -> DownloadSelection | None:
        """:meth:`selection` plus the chosen caption track.

        「下载在线字幕并跳过转录」跳过的是 Whisper，不是下载：视频照常按上面选中
        的视频/音频流下载，站点自带的字幕作为 ``.srt`` 附带落在旁边，替掉本来要在
        本地跑的那一次转录。返回 ``None`` 的两种情况——没有可用的音视频流，或者
        没有选中字幕轨——都由调用方转成界面上的错误提示。
        """
        data = self.subtitle_combo.currentData()
        if not data:
            return None
        media_selection = self.selection()
        if media_selection is None:
            return None
        language, automatic = data
        return replace(
            media_selection,
            subtitle_languages=(language,),
            subtitle_automatic=bool(automatic),
        )

    def selection(self) -> DownloadSelection | None:
        formats = {item.format_id: item for item in self._media.formats}
        audio_id = self.audio_combo.currentData()
        audio = formats.get(audio_id)
        if self.audio_only_checkbox.isChecked():
            if not audio:
                return None
            return DownloadSelection(None, audio_id, self._selector.choose_container(None, audio, audio_only=True), True)
        video_id = self.video_combo.currentData()
        video = formats.get(video_id)
        if not video:
            return None
        if video.is_muxed:
            return DownloadSelection(video_id, None, self._selector.choose_container(video, None, audio_only=False))
        if not audio:
            return None
        return DownloadSelection(video_id, audio_id, self._selector.choose_container(video, audio, audio_only=False))

    def _refresh_selection(self, *_args) -> None:
        selection = self.selection()
        has_selection = selection is not None
        self.container_label.setText(selection.container if selection else "无可用格式")
        selected_video = next(
            (item for item in self._media.formats if item.format_id == self.video_combo.currentData()),
            None,
        )
        self.video_combo.setEnabled(not self.audio_only_checkbox.isChecked())
        self.audio_combo.setEnabled(self.audio_only_checkbox.isChecked() or not bool(selected_video and selected_video.is_muxed))
        self.size_label.setText(self._selection_size_text(selection))
        self.error_label.setText("" if has_selection else "当前选择没有可下载的音视频流。")

    def _selection_size_text(self, selection: DownloadSelection | None) -> str:
        if selection is None:
            return "-"
        size, is_estimate = estimate_selection_size(self._media, selection)
        return format_size_estimate(size, is_estimate)

    def _request_download(self, action: str) -> None:
        subtitle = action == "subtitle"
        selection = self.subtitle_selection() if subtitle else self.selection()
        output_dir = self.output_dir_edit.text().strip()
        if selection is None:
            if not subtitle:
                message = "请选择可用的下载格式。"
            elif not self.subtitle_combo.currentData():
                message = "该视频没有可下载的在线字幕。"
            else:
                message = "请选择可用的下载格式。"
            self.error_label.setText(message)
            return
        if not output_dir:
            self.error_label.setText("请选择输出目录。")
            return
        # 与转录页 `_start` 的 `os.path.isdir` 校验、下载设置对话框逐个校验可执行
        # 文件是同一形态：相对路径会被 `DownloadService.download` 的 mkdir 悄悄建在
        # 程序当前工作目录下，指向文件时则在下载线程里抛一条底层 OSError。
        target = Path(output_dir)
        if not target.is_absolute():
            self.error_label.setText("输出目录必须是绝对路径。")
            return
        if target.exists() and not target.is_dir():
            self.error_label.setText("输出目录不是一个目录。")
            return
        self.download_requested.emit(
            selection,
            output_dir,
            self.filename_edit.text().strip(),
            action,
            self.download_thumbnail_checkbox.isChecked(),
        )
        self.accept()

    def _browse_output_dir(self) -> None:
        selected = FileDialog.getExistingDirectory(self, "选择输出目录", self.output_dir_edit.text())
        if selected:
            self.output_dir_edit.setText(selected)

    def _duration_text(self) -> str:
        if self._media.duration_seconds is None:
            return "-"
        seconds = int(self._media.duration_seconds)
        return f"{seconds // 60}:{seconds % 60:02d}"

    def _video_label(self, media_format: MediaFormat) -> str:
        quality = f"{media_format.height}p" if media_format.height else media_format.ext
        kind = "含音频" if media_format.is_muxed else "仅视频"
        # 合流档位自带音轨：不把语言写出来，十几条配音变体在界面上完全无法区分。
        if media_format.is_muxed:
            kind = f"{kind} {self._audio_track_text(media_format)}"
        return f"{quality} | {kind} | {media_format.ext} | {self._size_text(media_format)} | {media_format.format_id}"

    @staticmethod
    def _audio_track_text(media_format: MediaFormat) -> str:
        language = media_format.language or "未知语言"
        if media_format.audio_kind == "original":
            return f"{language} 原声"
        if media_format.audio_kind == "dubbed":
            return f"{language} 配音"
        if media_format.audio_kind == "ai":
            return f"{language} AI 配音"
        return language

    def _audio_label(self, media_format: MediaFormat) -> str:
        language = media_format.language or "未知语言"
        bitrate = f"{media_format.abr:g} kbps" if media_format.abr else media_format.ext
        return f"{language} | {media_format.audio_kind} | {bitrate} | {self._size_text(media_format)} | {media_format.format_id}"

    def _size_text(self, media_format: MediaFormat) -> str:
        size, is_estimate = estimate_format_size(media_format, self._media.duration_seconds)
        return format_size_estimate(size, is_estimate)
