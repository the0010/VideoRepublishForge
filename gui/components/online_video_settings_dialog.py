from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import CheckBox, ComboBox, LineEdit, PasswordLineEdit, PrimaryPushButton, PushButton, SpinBox

from gui.fluent_dialogs import FileDialog
from gui.setting_cards import FormSettingSection
from gui.fluent_theme import apply_primary_button_style
from gui.native_title_bar import install_native_title_bar_sync
from media_source.auth.auth_service import AuthSource
from media_source.models import OnlineVideoSettings
from media_source.settings import save_online_video_settings, settings_from_mapping


#: Cookie 来源的面向用户名称，按下拉框的显示顺序排列。本模块的下拉项和在线视频页
#: 右上角的刷新提示共用这一份，免得同一个来源在两处叫两个名字。
AUTH_SOURCE_LABELS: dict[str, str] = {
    AuthSource.NONE.value: "不使用 Cookie",
    AuthSource.EDGE.value: "Microsoft Edge",
    AuthSource.CHROME.value: "Google Chrome",
    AuthSource.CHROMIUM.value: "Chromium",
    AuthSource.BRAVE.value: "Brave",
    AuthSource.OPERA.value: "Opera",
    AuthSource.OPERA_GX.value: "Opera GX",
    AuthSource.VIVALDI.value: "Vivaldi",
    AuthSource.ARC.value: "Arc",
    AuthSource.FIREFOX.value: "Firefox",
    AuthSource.LIBREWOLF.value: "LibreWolf",
    AuthSource.FILE.value: "cookies.txt 文件",
}


class OnlineVideoSettingsDialog(QDialog):
    """Edit the settings consumed by the standalone media-source core."""

    settings_saved = Signal(object)

    def __init__(self, settings: OnlineVideoSettings, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("在线视频设置")
        self.setMinimumSize(720, 560)
        self.resize(760, 700)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint)
        install_native_title_bar_sync(self)
        self._build_ui()
        self.load(settings)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 16, 24, 16)
        layout.setSpacing(12)
        auth_group = FormSettingSection("登录与 Cookie")
        form = QFormLayout(auth_group.body)
        self.auth_source_combo = ComboBox()
        for source, label in AUTH_SOURCE_LABELS.items():
            self.auth_source_combo.addItem(label, userData=source)
        self.auth_source_combo.currentIndexChanged.connect(self._update_auth_visibility)
        form.addRow("Cookie 来源:", self.auth_source_combo)
        self.auth_file_edit = LineEdit()
        self.auth_file_widget = QWidget()
        self.auth_file_widget.setLayout(self._file_row(self.auth_file_edit, "选择 cookies.txt", "Text Files (*.txt);;All Files (*)"))
        form.addRow("Cookie 文件:", self.auth_file_widget)
        self.auth_file_label = form.labelForField(self.auth_file_widget)
        self.auth_auto_refresh_checkbox = CheckBox("Cookie 失效时在下载前刷新")
        self.auth_refresh_before_parse_checkbox = CheckBox("每次解析在线视频前先刷新")
        self.auth_refresh_before_parse_checkbox.setToolTip(
            "每次解析前从选定来源更新 Cookie，减少登录失效导致的错误；"
            "可能增加等待时间，读取浏览器时可能需要管理员确认。"
        )
        self.cookie_cleaning_checkbox = CheckBox("仅保留下载所需 Cookie")
        refresh_policy = QVBoxLayout()
        refresh_policy.setContentsMargins(0, 0, 0, 0)
        refresh_policy.setSpacing(6)
        refresh_policy.addWidget(self.auth_auto_refresh_checkbox)
        refresh_policy.addWidget(self.auth_refresh_before_parse_checkbox)
        form.addRow("刷新策略:", refresh_policy)
        form.addRow("Cookie 筛选:", self.cookie_cleaning_checkbox)
        layout.addWidget(auth_group)

        self.proxy_edit = LineEdit()
        self.audio_languages_edit = LineEdit()
        self.audio_languages_edit.setPlaceholderText("例如: orig, zh, en")
        self.timeout_spin = SpinBox()
        self.timeout_spin.setRange(1, 3600)
        self.retries_spin = SpinBox()
        self.retries_spin.setRange(0, 100)
        self.max_concurrent_spin = SpinBox()
        self.max_concurrent_spin.setRange(1, 10)
        self.auto_switch_checkbox = CheckBox("下载完成后自动跳转到对应页面")
        self.auto_switch_checkbox.setToolTip(
            "下载并转录的任务跳转到「语音转字幕」页；下载在线字幕的任务跳转到「翻译」页。"
        )
        self.auto_translate_subtitles_checkbox = CheckBox("在线字幕导入后自动开始翻译")
        self.auto_translate_subtitles_checkbox.setToolTip(
            "在线字幕下载并导入后自动翻译；此选项与转录后的自动翻译分别设置。"
        )
        self.normalize_online_subtitles_checkbox = CheckBox("清理在线字幕空行与滚动重复")
        self.normalize_online_subtitles_checkbox.setToolTip(
            "开启后清理字幕空白和滚动字幕携带的旧行，同时保留真实重复；"
            "关闭时保留下载字幕原样。正在运行的任务结束后生效。"
        )
        self.po_token_edit = PasswordLineEdit()
        self.pot_enabled_checkbox = CheckBox("自动生成 YouTube 访问令牌")
        self.pot_enabled_checkbox.setToolTip("使用本地 POT 服务生成 YouTube 下载所需的 PO Token。")
        self.pot_timeout_spin = SpinBox()
        self.pot_timeout_spin.setRange(1, 60)
        self.download_thumbnail_checkbox = CheckBox("保存 JPG 封面")
        self.embed_metadata_checkbox = CheckBox("写入标题和作者等元数据")
        network_group = FormSettingSection("下载与网络")
        form = QFormLayout(network_group.body)
        form.addRow("代理:", self.proxy_edit)
        form.addRow("首选音轨语言:", self.audio_languages_edit)
        form.addRow("请求超时（秒）:", self.timeout_spin)
        form.addRow("重试次数:", self.retries_spin)
        form.addRow("同时下载的任务数:", self.max_concurrent_spin)
        layout.addWidget(network_group)

        results_group = FormSettingSection("下载结果与自动化")
        form = QFormLayout(results_group.body)
        form.addRow("完成后跳转:", self.auto_switch_checkbox)
        form.addRow("字幕自动翻译:", self.auto_translate_subtitles_checkbox)
        form.addRow("在线字幕清理:", self.normalize_online_subtitles_checkbox)
        form.addRow("下载封面:", self.download_thumbnail_checkbox)
        form.addRow("媒体信息:", self.embed_metadata_checkbox)
        layout.addWidget(results_group)

        token_group = FormSettingSection("YouTube 访问令牌")
        form = QFormLayout(token_group.body)
        form.addRow("手动 PO Token:", self.po_token_edit)
        form.addRow("自动获取:", self.pot_enabled_checkbox)
        form.addRow("服务启动超时（秒）:", self.pot_timeout_spin)
        layout.addWidget(token_group)

        paths_group = FormSettingSection("自定义工具路径")
        paths_layout = QVBoxLayout(paths_group.body)
        advanced_paths_description = QLabel("通常留空；组件在「设置 → 工具与组件」中管理")
        advanced_paths_description.setToolTip(
            "这些字段通常留空。组件的下载、安装和更新请在“设置→工具与组件”中管理；"
            "仅在需要使用已有的自定义可执行文件时填写。"
        )
        advanced_paths_description.setProperty("muted", True)
        advanced_paths_description.setWordWrap(True)
        paths_layout.addWidget(advanced_paths_description)
        advanced_paths_form = QFormLayout()
        self.yt_dlp_edit = LineEdit()
        self.ffmpeg_edit = LineEdit()
        self.ffprobe_edit = LineEdit()
        for label, edit in (
            ("yt-dlp 路径:", self.yt_dlp_edit),
            ("FFmpeg 路径:", self.ffmpeg_edit),
            ("FFprobe 路径:", self.ffprobe_edit),
        ):
            advanced_paths_form.addRow(
                label,
                self._file_row(
                    edit,
                    "选择可执行文件",
                    "Executable Files (*.exe);;All Files (*)",
                ),
            )
        paths_layout.addLayout(advanced_paths_form)
        layout.addWidget(paths_group)


        self.status_label = QLabel()
        self.status_label.setProperty("muted", True)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch()
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        actions = QHBoxLayout()
        actions.setContentsMargins(24, 10, 24, 16)
        actions.addStretch()
        save = PrimaryPushButton("保存")
        apply_primary_button_style(save)
        save.clicked.connect(self._save)
        actions.addWidget(save)
        cancel = PushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        root.addLayout(actions)

    def load(self, settings: OnlineVideoSettings) -> None:
        # The WinUI default is not editable in this dialog, but must survive a Qt save.
        self._output_dir = settings.output_dir
        self.yt_dlp_edit.setText(settings.yt_dlp_path)
        self.ffmpeg_edit.setText(settings.ffmpeg_path)
        self.ffprobe_edit.setText(settings.ffprobe_path)
        self.auth_file_edit.setText(settings.auth_file_path)
        index = self.auth_source_combo.findData(settings.auth_source)
        self.auth_source_combo.setCurrentIndex(max(0, index))
        self.auth_auto_refresh_checkbox.setChecked(settings.auth_auto_refresh)
        self.auth_refresh_before_parse_checkbox.setChecked(settings.auth_refresh_before_parse)
        self.cookie_cleaning_checkbox.setChecked(settings.cookie_cleaning_enabled)
        self.proxy_edit.setText(settings.proxy)
        self.audio_languages_edit.setText(", ".join(settings.preferred_audio_languages))
        self.timeout_spin.setValue(settings.timeout_seconds)
        self.retries_spin.setValue(settings.retries)
        self.max_concurrent_spin.setValue(settings.max_concurrent_downloads)
        self.auto_switch_checkbox.setChecked(settings.auto_switch_to_result_page)
        self.auto_translate_subtitles_checkbox.setChecked(settings.auto_translate_subtitles)
        self.normalize_online_subtitles_checkbox.setChecked(settings.normalize_online_subtitles)
        self.po_token_edit.setText(settings.po_token)
        self.pot_enabled_checkbox.setChecked(settings.pot_provider_enabled)
        self.pot_timeout_spin.setValue(settings.pot_provider_timeout_seconds)
        self.download_thumbnail_checkbox.setChecked(settings.download_thumbnail)
        self.embed_metadata_checkbox.setChecked(settings.embed_metadata)
        self._update_auth_visibility()

    def _settings(self) -> OnlineVideoSettings:
        languages = [item.strip() for item in self.audio_languages_edit.text().split(",") if item.strip()]
        return settings_from_mapping(
            {
                "output_dir": self._output_dir,
                "yt_dlp_path": self.yt_dlp_edit.text(),
                "ffmpeg_path": self.ffmpeg_edit.text(),
                "ffprobe_path": self.ffprobe_edit.text(),
                "auth_source": self.auth_source_combo.currentData(),
                "auth_file_path": self.auth_file_edit.text(),
                "auth_auto_refresh": self.auth_auto_refresh_checkbox.isChecked(),
                "auth_refresh_before_parse": self.auth_refresh_before_parse_checkbox.isChecked(),
                "cookie_cleaning_enabled": self.cookie_cleaning_checkbox.isChecked(),
                "proxy": self.proxy_edit.text(),
                "timeout_seconds": self.timeout_spin.value(),
                "retries": self.retries_spin.value(),
                "max_concurrent_downloads": self.max_concurrent_spin.value(),
                "auto_switch_to_result_page": self.auto_switch_checkbox.isChecked(),
                "auto_translate_subtitles": self.auto_translate_subtitles_checkbox.isChecked(),
                "normalize_online_subtitles": self.normalize_online_subtitles_checkbox.isChecked(),
                "preferred_audio_languages": languages,
                "po_token": self.po_token_edit.text(),
                "pot_provider_enabled": self.pot_enabled_checkbox.isChecked(),
                "pot_provider_timeout_seconds": self.pot_timeout_spin.value(),
                "download_thumbnail": self.download_thumbnail_checkbox.isChecked(),
                "embed_metadata": self.embed_metadata_checkbox.isChecked(),
            }
        )

    def _save(self) -> None:
        settings = self._settings()
        invalid_paths = [
            label
            for label, value in (("yt-dlp", settings.yt_dlp_path), ("FFmpeg", settings.ffmpeg_path), ("FFprobe", settings.ffprobe_path))
            if value and not Path(value).is_file()
        ]
        if settings.auth_source == AuthSource.FILE.value and not Path(settings.auth_file_path).is_file():
            invalid_paths.append("Cookie 文件")
        if invalid_paths:
            self.status_label.setText(f"以下路径不存在或无效: {', '.join(invalid_paths)}")
            return
        try:
            save_online_video_settings(settings)
        except OSError as error:
            self.status_label.setText(f"保存设置失败: {error}")
            return
        self.settings_saved.emit(settings)
        self.accept()

    def _update_auth_visibility(self, *_args) -> None:
        is_file = self.auth_source_combo.currentData() == AuthSource.FILE.value
        self.auth_file_widget.setVisible(is_file)
        if self.auth_file_label:
            self.auth_file_label.setVisible(is_file)

    def _file_row(self, edit: LineEdit, title: str, file_filter: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        button = PushButton("浏览...")
        button.clicked.connect(lambda: self._browse_file(edit, title, file_filter))
        row.addWidget(button)
        return row

    @staticmethod
    def _browse_file(edit: LineEdit, title: str, file_filter: str) -> None:
        selected, _filter = FileDialog.getOpenFileName(edit, title, edit.text(), file_filter)
        if selected:
            edit.setText(selected)
