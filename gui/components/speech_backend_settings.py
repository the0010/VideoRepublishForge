"""Reusable speech preferences; task files and text belong to the workspace."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, LineEdit, PushButton, SpinBox

from gui.design_tokens import PAGE_SECTION_SPACING
from gui.setting_cards import FormSettingSection, SettingForm
from gui.fluent_dialogs import FileDialog
from subforge_app.speech.registry import QWEN_ALIGNER_LANGUAGES, QWEN_ASR_LANGUAGES, output_formats
from subforge_app.speech.settings import QWEN_DEFAULT_MAX_NEW_TOKENS, default_speech_settings, normalize_speech_settings


_ENGINES = (("whisper_cpp", "Whisper.cpp"), ("qwen3_asr", "Qwen3-ASR"))
_ALIGNERS = (
    ("none", "保留识别时间（Qwen 仅输出文本）"),
    ("qwen3_forced_aligner", "Qwen 重新生成字幕时间"),
)


class SpeechBackendSettings(QWidget):
    """Independent recognition parameters and subtitle timing preferences."""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = default_speech_settings()
        self._components_page_callback: Callable[[], Any] | None = None
        self._component_status = "模型与运行时会在启动前校验"
        self._qwen_format_preferences = {"text": "txt", "timed": "srt"}
        self._aligner_override_paths = {
            "qwen3_forced_aligner": "",
        }
        self._active_engine_id = "whisper_cpp"
        self._format_syncing = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(PAGE_SECTION_SPACING)
        root.setAlignment(Qt.AlignTop)
        self.group = FormSettingSection("识别引擎", collapsible=True)
        self.task_form = SettingForm(self.group.body)
        root.addWidget(self.group)

        self.recognition_group = FormSettingSection("Qwen ASR 参数", collapsible=True)
        self.form = SettingForm(self.recognition_group.body)
        root.addWidget(self.recognition_group)
        self.alignment_group = FormSettingSection("Qwen 对齐与字幕时间", collapsible=True)
        self.alignment_form = SettingForm(self.alignment_group.body)
        root.addWidget(self.alignment_group)

        self.engine_combo = ComboBox()
        self._populate(self.engine_combo, _ENGINES)
        self.task_form.addRow("语音识别引擎", self.engine_combo)
        self.model_combo = ComboBox()
        self.model_combo.addItem("Qwen3-ASR 0.6B", userData="qwen3-asr-0.6b")
        self.model_combo.addItem("Qwen3-ASR 1.7B", userData="qwen3-asr-1.7b")
        self.model_combo.setToolTip("用于 Qwen 转录及长文本定位；长音视频重新生成时间时也需要此模型。")
        self.form.addRow("识别模型", self.model_combo, "转录与长音视频定位共用")

        self.aligner_combo = ComboBox()
        self._populate(self.aligner_combo, _ALIGNERS)
        self.alignment_form.addRow(
            "转录字幕时间", self.aligner_combo,
            "仅影响转录；文本任务始终使用 Qwen 对齐",
        )

        self.model_override_edit = LineEdit()
        self.model_override_edit.setReadOnly(True)
        self.model_override_edit.setPlaceholderText("留空使用已校验模型")
        self.model_override_browse = PushButton("选择目录")
        model_override_row = QHBoxLayout()
        model_override_row.addWidget(self.model_override_edit, 1)
        model_override_row.addWidget(self.model_override_browse)
        self.form.addRow("模型目录", self._wrap(model_override_row))

        self.aligner_override_edit = LineEdit()
        self.aligner_override_edit.setReadOnly(True)
        self.aligner_override_edit.setPlaceholderText("留空使用已校验模型")
        self.aligner_override_browse = PushButton("选择目录")
        aligner_override_row = QHBoxLayout()
        aligner_override_row.addWidget(self.aligner_override_edit, 1)
        aligner_override_row.addWidget(self.aligner_override_browse)
        self.alignment_form.addRow("对齐模型目录", self._wrap(aligner_override_row))

        self.language_combo = ComboBox()
        self.language_label = QLabel("识别语言")
        self.form.addRow(self.language_label, self.language_combo)

        self.context_edit = LineEdit()
        self.context_edit.setPlaceholderText("可选识别上下文")
        self.context_edit.setToolTip("可选；提供人名、术语或背景以辅助识别。")
        self.form.addRow("识别上下文", self.context_edit)

        self.format_combo = ComboBox()
        self.form.addRow("输出格式", self.format_combo, "有对齐输出时间字幕；无对齐输出 TXT / JSON")

        self.audio_track_spin = SpinBox()
        self.audio_track_spin.setRange(1, 101)
        self.audio_track_spin.setValue(1)
        self.audio_track_spin.setToolTip("从第 1 条音轨开始选择；同一批任务使用同一音轨")
        self.alignment_form.addRow("媒体音轨", self.audio_track_spin)

        self.alignment_language_combo = ComboBox()
        self.alignment_language_combo.addItem("请选择语言", userData="")
        for language in QWEN_ALIGNER_LANGUAGES:
            self.alignment_language_combo.addItem(language, userData=language)
        self.alignment_form.addRow(
            "文本对齐语言", self.alignment_language_combo,
            "用于 Whisper 与文本对齐；ASR 语言独立",
        )
        self.online_timing_combo = ComboBox()
        self.online_timing_combo.addItem("保留在线字幕时间，直接输出", userData="original")
        self.online_timing_combo.addItem("Qwen 重新生成时间，失败用原字幕", userData="qwen")
        self.alignment_form.addRow(
            "在线字幕", self.online_timing_combo,
            "重新生成时间需要同时下载视频；只有字幕时直接输出。",
        )
        self.advanced_group = FormSettingSection("Qwen 分段与高级参数", collapsible=True)
        self.advanced_form = SettingForm(self.advanced_group.body)
        root.addWidget(self.advanced_group)
        self.window_seconds_spin = SpinBox()
        self.window_seconds_spin.setRange(1, 30)
        self.window_seconds_spin.setValue(20)
        self.window_seconds_spin.setFixedWidth(160)
        self.window_seconds_spin.setToolTip("默认 20 秒，最大窗口 30 秒；完整覆盖音轨，截断时仅细分失败段。")
        self.advanced_form.addRow("目标片段秒数", self.window_seconds_spin, "单位秒；上限 30，截断时只细分失败片段")
        self.window_limit_spin = SpinBox()
        self.window_limit_spin.setRange(1, 30)
        self.window_limit_spin.setValue(30)
        self.window_limit_spin.setFixedWidth(160)
        self.window_limit_spin.valueChanged.connect(self.window_seconds_spin.setMaximum)
        self.advanced_form.addRow("最大片段秒数", self.window_limit_spin, "最多 30 秒；同步限制目标片段时长")
        self.cue_line_spin = SpinBox()
        self.cue_line_spin.setRange(10, 84)
        self.cue_line_spin.setValue(42)
        self.cue_line_spin.setFixedWidth(160)
        self.cue_line_spin.setToolTip("默认每行 42、每条最多 84 字符；只在真实对齐单位之间分行或分条。")
        self.advanced_form.addRow("字幕每行字符", self.cue_line_spin, "只在真实对齐单位间分行")
        self.cue_chars_spin = SpinBox()
        self.cue_chars_spin.setRange(10, 240)
        self.cue_chars_spin.setValue(84)
        self.cue_chars_spin.setFixedWidth(160)
        self.cue_chars_spin.valueChanged.connect(self.cue_line_spin.setMaximum)
        self.cue_chars_spin.setToolTip("单个不可再分的模型对齐单位可能超过此值；不按字数猜测时间。")
        self.advanced_form.addRow("每条字幕字符", self.cue_chars_spin, "单个模型对齐单位可能超过此值")
        self.cue_pause_spin = SpinBox()
        self.cue_pause_spin.setRange(100, 5000)
        self.cue_pause_spin.setValue(600)
        self.cue_pause_spin.setFixedWidth(160)
        self.advanced_form.addRow("停顿分条毫秒", self.cue_pause_spin, "按模型停顿分条；文本任务沿用原文")
        self.max_batch_spin = SpinBox()
        self.max_batch_spin.setRange(0, 1024)
        self.max_batch_spin.setSpecialValueText("官方默认（32）")
        self.max_batch_spin.setFixedWidth(240)
        self.max_batch_spin.setToolTip("每次推理的片段数上限；应用最多同时读取 32 段，显存不足时有界减小批次。0 使用官方默认。")
        self.advanced_form.addRow("推理批大小", self.max_batch_spin, "0 用默认 32；显存不足时减小批次")
        self.max_tokens_spin = SpinBox()
        self.max_tokens_spin.setRange(0, 32768)
        self.max_tokens_spin.setSingleStep(128)
        self.max_tokens_spin.setValue(QWEN_DEFAULT_MAX_NEW_TOKENS)
        self.max_tokens_spin.setSpecialValueText("官方默认（512）")
        self.max_tokens_spin.setFixedWidth(240)
        self.max_tokens_spin.setToolTip("每段识别的输出上限；0 使用官方默认 512。截断后自动细分失败段；仍失败才需适当调高，不会自动改写此值。")
        self.advanced_form.addRow("最大生成 token", self.max_tokens_spin, "0 用默认 512；截断后细分失败片段")
        self.advanced_group.toggleButton.setChecked(False)

        self.status_group = FormSettingSection("组件与运行说明", collapsible=True)
        status_layout = QVBoxLayout(self.status_group.body)
        status_layout.setContentsMargins(16, 16, 16, 16)
        status_layout.setSpacing(PAGE_SECTION_SPACING)
        self.component_status_label = QLabel("模型与运行时会在启动前校验")
        self.component_status_label.setProperty("muted", True)
        self.component_status_label.setWordWrap(True)
        self.component_page_button = PushButton("打开组件管理")
        status_layout.addWidget(self.component_status_label)

        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        self.summary_label.setProperty("muted", True)
        status_layout.addWidget(self.summary_label)
        status_layout.addWidget(self.component_page_button, 0, Qt.AlignLeft)
        root.addWidget(self.status_group)
        for combo in (
            self.engine_combo, self.model_combo, self.aligner_combo,
            self.language_combo, self.alignment_language_combo, self.online_timing_combo, self.format_combo,
        ):
            combo.setMaximumWidth(360)
            combo.setMinimumWidth(0)
        self.audio_track_spin.setFixedWidth(160)

        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        self.engine_combo.currentIndexChanged.connect(self._refresh_controls)
        self.model_combo.currentIndexChanged.connect(self._on_changed)
        self.aligner_combo.currentIndexChanged.connect(self._refresh_controls)
        self.language_combo.currentIndexChanged.connect(self._on_changed)
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        self.model_override_browse.clicked.connect(self._browse_model_directory)
        self.aligner_override_browse.clicked.connect(self._browse_aligner_directory)
        self.alignment_language_combo.currentIndexChanged.connect(self._on_changed)
        self.online_timing_combo.currentIndexChanged.connect(self._refresh_controls)
        self.max_batch_spin.valueChanged.connect(self._on_changed)
        self.max_tokens_spin.valueChanged.connect(self._on_changed)
        for control in (self.window_seconds_spin, self.window_limit_spin, self.cue_line_spin, self.cue_chars_spin, self.cue_pause_spin):
            control.valueChanged.connect(self._on_changed)
        self.component_page_button.clicked.connect(self._open_components_page)
        self.context_edit.textChanged.connect(self._on_changed)
        self.audio_track_spin.valueChanged.connect(self._on_changed)
        self.model_override_edit.textChanged.connect(self._on_changed)
        self.aligner_override_edit.textChanged.connect(self._on_changed)
        self._refresh_controls()

    @staticmethod
    def _populate(combo: ComboBox, values: tuple[tuple[str, str], ...]) -> None:
        for value, label in values:
            combo.addItem(label, userData=value)

    @staticmethod
    def _wrap(layout: QHBoxLayout) -> QWidget:
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        wrapper = QWidget()
        wrapper.setLayout(layout)
        return wrapper

    def set_transcription_settings(self, widget: QWidget) -> None:
        """Keep engine-specific preferences between engine and alignment."""
        self.layout().insertWidget(2, widget)

    def build_text_settings(self) -> QWidget:
        """A dedicated view of the shared settings used by paired text jobs."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(PAGE_SECTION_SPACING)
        layout.addWidget(self.alignment_group)
        recognition = FormSettingSection("长音视频定位 · Qwen ASR", collapsible=True)
        recognition_form = SettingForm(recognition.body)
        layout.addWidget(recognition)
        self.text_setting_controls = {
            "language": self.alignment_language_combo,
            "aligner_directory": self.aligner_override_edit,
        }

        def mirror(name, source, target_form, label, hint="", browse=None):
            if isinstance(source, ComboBox):
                target = ComboBox()
                for index in range(source.count()):
                    target.addItem(source.itemText(index), userData=source.itemData(index))
                signal, setter, getter = target.currentIndexChanged, source.setCurrentIndex, source.currentIndex
                target_setter = target.setCurrentIndex
            elif isinstance(source, SpinBox):
                target = SpinBox()
                target.setRange(source.minimum(), source.maximum())
                target.setSingleStep(source.singleStep())
                target.setSpecialValueText(source.specialValueText())
                signal, setter, getter = target.valueChanged, source.setValue, source.value
                target_setter = target.setValue
            else:
                target = LineEdit()
                target.setReadOnly(source.isReadOnly())
                target.setPlaceholderText(source.placeholderText())
                signal, setter, getter = target.textChanged, source.setText, source.text
                target_setter = target.setText
            def refresh():
                blocked = target.blockSignals(True)
                if isinstance(source, SpinBox):
                    target.setRange(source.minimum(), source.maximum())
                target_setter(getter())
                target.blockSignals(blocked)
            signal.connect(setter)
            self.changed.connect(refresh)
            refresh()
            self.text_setting_controls[name] = target
            field = target
            if browse is not None:
                row = QHBoxLayout()
                row.addWidget(target, 1)
                button = PushButton("选择目录")
                button.clicked.connect(browse)
                row.addWidget(button)
                field = self._wrap(row)
            else:
                target.setMaximumWidth(360)
                target.setMinimumWidth(0)
            target_form.addRow(label, field, hint)

        mirror("model", self.model_combo, recognition_form, "定位模型", "长音视频先定位原文；与 Qwen 转录共用")
        mirror("model_directory", self.model_override_edit, recognition_form, "定位模型目录", "留空使用组件管理中已校验的模型。", self._browse_model_directory)
        mirror("context", self.context_edit, recognition_form, "定位上下文")
        self.text_setting_controls["context"].setToolTip("可选；提供人名、术语或背景以辅助定位。")
        mirror("batch_size", self.max_batch_spin, recognition_form, "推理批大小", "0 使用官方默认；减小可降低显存占用。")
        mirror("max_tokens", self.max_tokens_spin, recognition_form, "最大生成 token", "0 用默认 512；截断时细分失败片段")
        mirror("window_seconds", self.window_seconds_spin, recognition_form, "目标片段秒数", "与 Qwen 转录共用；默认 20 秒，上限 30 秒。")
        mirror("window_limit", self.window_limit_spin, recognition_form, "最大片段秒数", "与 Qwen 转录共用；普通窗口最多 30 秒。")
        layout.addStretch(1)
        return page

    def set_components_page_callback(self, callback: Callable[[], Any] | None) -> None:
        self._components_page_callback = callback

    def set_component_status(self, text: str) -> None:
        self._component_status = str(text or "模型与运行时会在启动前校验")
        self.component_status_label.setText(self._component_status)

    def _open_components_page(self) -> None:
        if callable(self._components_page_callback):
            self._components_page_callback()

    def _browse_model_directory(self) -> None:
        path = FileDialog.getExistingDirectory(
            self, "选择 Qwen3-ASR 模型目录", self.model_override_edit.text().strip()
        )
        if path:
            self.model_override_edit.setText(path)

    def _browse_aligner_directory(self) -> None:
        path = FileDialog.getExistingDirectory(
            self, "选择对齐模型目录", self.aligner_override_edit.text().strip()
        )
        if path:
            self.aligner_override_edit.setText(path)

    def _on_changed(self, *_args) -> None:
        if self.engine_combo.currentData() in ("whisper_cpp", "qwen3_asr"):
            self._component_status = "模型与运行时会在启动前校验"
            self.component_status_label.setText(self._component_status)
        self.changed.emit()

    def _on_engine_changed(self, *_args) -> None:
        previous_engine = self._active_engine_id
        new_engine = self.engine_combo.currentData()
        alignments = self._settings.get("alignment_by_engine", {})
        if (
            previous_engine in ("whisper_cpp", "qwen3_asr")
            and self.aligner_combo.currentData() in ("none", "qwen3_forced_aligner")
        ):
            alignments[previous_engine] = self.aligner_combo.currentData()
        if new_engine in ("whisper_cpp", "qwen3_asr"):
            next_aligner = alignments.get(new_engine, "none")
            index = self.aligner_combo.findData(next_aligner)
            if index >= 0:
                self.aligner_combo.setCurrentIndex(index)
            self._active_engine_id = new_engine
        else:
            self._active_engine_id = str(new_engine or "")

    def _on_format_changed(self, *_args) -> None:
        if not self._format_syncing:
            key = "timed" if self._qwen_aligner() != "none" else "text"
            value = self.format_combo.currentData()
            if isinstance(value, str):
                self._qwen_format_preferences[key] = value
        self._on_changed()

    def _refresh_controls(self, *_args) -> None:
        engine = self.engine_combo.currentData()
        aligner = self.aligner_combo.currentData()
        self._aligner_override_paths["qwen3_forced_aligner"] = self.aligner_override_edit.text().strip()
        available = engine in ("whisper_cpp", "qwen3_asr")
        if not available:
            self.component_status_label.setText(
                "所选后端不可用；可主动切回 Whisper 或打开组件管理"
            )
        else:
            self.component_status_label.setText(self._component_status)
        self._populate_languages()
        self._populate_formats()
        self.summary_label.setText(self._summary(engine, aligner))
        self._on_changed()

    def _qwen_aligner(self) -> str:
        """Browsing Qwen preferences must also work with Whisper selected."""
        if self.engine_combo.currentData() == "qwen3_asr":
            return str(self.aligner_combo.currentData() or "none")
        return self._settings["alignment_by_engine"]["qwen3_asr"]

    def _populate_languages(self) -> None:
        # Recognition and standalone alignment have different language sets.
        if self.language_combo.count():
            return
        self.language_combo.addItem("自动检测", userData=None)
        for language in QWEN_ASR_LANGUAGES:
            self.language_combo.addItem(language, userData=language)

    def _populate_formats(self) -> None:
        formats = output_formats("qwen3_asr", self._qwen_aligner(), "transcribe")
        mode_key = "timed" if any(fmt in formats for fmt in ("srt", "vtt", "lrc", "csv")) else "text"
        previous = self._qwen_format_preferences.get(mode_key, "srt" if mode_key == "timed" else "txt")
        self._format_syncing = True
        self.format_combo.blockSignals(True)
        self.format_combo.clear()
        for output_format in formats:
            self.format_combo.addItem(output_format.upper(), userData=output_format)
        index = self.format_combo.findData(previous)
        if index < 0 and formats:
            fallback = "srt" if "srt" in formats else formats[0]
            index = self.format_combo.findData(fallback)
        if index >= 0:
            self.format_combo.setCurrentIndex(index)
            if formats:
                self._qwen_format_preferences[mode_key] = str(self.format_combo.currentData())
        self.format_combo.blockSignals(False)
        self._format_syncing = False

    @staticmethod
    def _summary(engine: Any, aligner: Any) -> str:
        if engine == "whisper_cpp" and aligner == "none":
            return "Whisper（VAD）识别 → 可选 SRT 时间修复 → 输出。手动文本与视频配对后由 Qwen 生成时间。"
        if engine == "qwen3_asr":
            return (
                "Qwen ASR 识别 → 对齐器生成时间 → 输出。设备 CUDA / bfloat16，GPU 任务串行。"
                "未追加对齐时可输出 TXT / JSON。"
            )
        return "Whisper 识别 → 可选 SRT 时间修复 → 对齐器重新生成时间 → 输出。"

    def _current_engine(self) -> str:
        value = self.engine_combo.currentData()
        return value if isinstance(value, str) else "whisper_cpp"

    def serialize_settings(self) -> dict[str, Any]:
        settings = normalize_speech_settings(self._settings)
        engine = self._current_engine()
        settings["task_type"] = "transcribe"
        selected_engine = self.engine_combo.currentData()
        if isinstance(selected_engine, str):
            settings["selected_engine"] = selected_engine
            settings["selected_engine_status"] = (
                "available" if selected_engine in ("whisper_cpp", "qwen3_asr") else "unavailable"
            )

        alignments = dict(settings["alignment_by_engine"])
        current_aligner = self.aligner_combo.currentData()
        self._aligner_override_paths["qwen3_forced_aligner"] = self.aligner_override_edit.text().strip()
        if engine in ("whisper_cpp", "qwen3_asr") and current_aligner in (
            "none", "qwen3_forced_aligner"
        ):
            alignments[engine] = current_aligner
        settings["alignment_by_engine"] = alignments

        qwen = settings["qwen3_asr"]
        model_id = self.model_combo.currentData()
        if model_id in ("qwen3-asr-0.6b", "qwen3-asr-1.7b"):
            qwen["model_id"] = model_id
        qwen["model_directory_override"] = self.model_override_edit.text().strip()
        qwen["language"] = self.language_combo.currentData()
        qwen["context"] = self.context_edit.text()
        qwen["max_inference_batch_size"] = self.max_batch_spin.value() or None
        qwen["max_new_tokens"] = self.max_tokens_spin.value() or None
        qwen["windowing"] = {"target_seconds": self.window_seconds_spin.value(), "max_seconds": self.window_limit_spin.value()}
        qwen["cue_grouping"] = {"line_chars": min(self.cue_line_spin.value(), self.cue_chars_spin.value()),
                                "max_chars": self.cue_chars_spin.value(), "pause_ms": self.cue_pause_spin.value()}
        settings["online_subtitle_timing"] = self.online_timing_combo.currentData()
        if self.format_combo.currentData():
            mode_key = "timed" if self._qwen_aligner() != "none" else "text"
            self._qwen_format_preferences[mode_key] = str(self.format_combo.currentData())
            qwen["output_format"] = str(self.format_combo.currentData())
        qwen["output_format_by_mode"] = dict(self._qwen_format_preferences)

        aligner_settings = settings["qwen3_forced_aligner"]
        aligner_settings["model_directory_override"] = self._aligner_override_paths["qwen3_forced_aligner"]
        aligner_settings["language"] = str(self.alignment_language_combo.currentData() or "")
        self._settings = normalize_speech_settings(settings)
        return deepcopy(self._settings)

    def apply_settings(self, value: Any) -> None:
        blocked = self.blockSignals(True)
        try:
            self._apply_settings(value)
        finally:
            self.blockSignals(blocked)
        self._on_changed()

    def _apply_settings(self, value: Any) -> None:
        settings = normalize_speech_settings(value)
        self._settings = deepcopy(settings)
        self._qwen_format_preferences = deepcopy(
            settings["qwen3_asr"].get(
                "output_format_by_mode", {"text": "txt", "timed": settings["qwen3_asr"]["output_format"]}
            )
        )

        engine = settings["selected_engine"]
        self.engine_combo.blockSignals(True)
        unknown_index = self.engine_combo.findData(engine)
        if unknown_index < 0:
            self.engine_combo.addItem(f"不可用 · {engine}", userData=engine)
            unknown_index = self.engine_combo.count() - 1
        self.engine_combo.setCurrentIndex(unknown_index)
        self.engine_combo.blockSignals(False)
        self.model_combo.setCurrentIndex(
            max(0, self.model_combo.findData(settings["qwen3_asr"]["model_id"]))
        )
        self.model_override_edit.setText(settings["qwen3_asr"]["model_directory_override"])
        self._aligner_override_paths = {
            "qwen3_forced_aligner": settings["qwen3_forced_aligner"]["model_directory_override"],
        }
        self._active_engine_id = engine
        selected_aligner = settings["alignment_by_engine"].get(engine, "none")
        self.aligner_combo.setCurrentIndex(max(0, self.aligner_combo.findData(selected_aligner)))
        self.aligner_override_edit.setText(settings["qwen3_forced_aligner"]["model_directory_override"])
        self.context_edit.setText(settings["qwen3_asr"]["context"])
        self.max_batch_spin.setValue(settings["qwen3_asr"]["max_inference_batch_size"] or 0)
        self.max_tokens_spin.setValue(settings["qwen3_asr"]["max_new_tokens"] or 0)
        self.window_limit_spin.setValue(settings["qwen3_asr"]["windowing"]["max_seconds"])
        self.window_seconds_spin.setValue(settings["qwen3_asr"]["windowing"]["target_seconds"])
        self.cue_chars_spin.setValue(settings["qwen3_asr"]["cue_grouping"]["max_chars"])
        self.cue_line_spin.setValue(settings["qwen3_asr"]["cue_grouping"]["line_chars"])
        self.cue_pause_spin.setValue(settings["qwen3_asr"]["cue_grouping"]["pause_ms"])
        self.online_timing_combo.setCurrentIndex(self.online_timing_combo.findData(settings["online_subtitle_timing"]))
        self.alignment_language_combo.setCurrentIndex(max(0, self.alignment_language_combo.findData(settings["qwen3_forced_aligner"]["language"])))
        self.audio_track_spin.setValue(1)
        self._refresh_controls()
        self._populate_languages()
        language = settings["qwen3_asr"]["language"]
        language_index = self.language_combo.findData(language)
        if language_index >= 0:
            self.language_combo.setCurrentIndex(language_index)
        self._populate_formats()

    def effective_output_format(self) -> str:
        if self._current_engine() == "whisper_cpp":
            # Whisper's external alignment route still writes SRT regardless
            # of the inactive Qwen engine's saved output preference.
            return "srt"
        value = self.format_combo.currentData()
        return value if isinstance(value, str) else ""

    def snapshot_inputs(self) -> dict[str, Any]:
        return {"audio_track": self.audio_track_spin.value() - 1}
