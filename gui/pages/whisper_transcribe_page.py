from __future__ import annotations

import logging
import csv
import codecs
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import uuid
import shutil
from copy import deepcopy
from collections import deque
from pathlib import Path
from threading import Event, Thread

from PyQt5 import sip
from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QFileSystemWatcher,
    QObject,
    QPoint,
    QPropertyAnimation,
    QProcess,
    QProcessEnvironment,
    QRunnable,
    QRect,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    QUrl,
    pyqtSignal as Signal,
)
from PyQt5.QtGui import QDesktopServices, QFont, QKeySequence, QPainter
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QPlainTextEdit,
    QFrame,
    QScrollArea,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CheckBox,
    ComboBox,
    DoubleSpinBox,
    EditableComboBox,
    LineEdit,
    Pivot,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    TransparentPushButton,
)

from gui.fluent_dialogs import FileDialog, exec_modal
from gui.fluent_theme import apply_page_title_style, apply_primary_button_style
from gui.design_tokens import (
    COMPACT_CONTENT_WIDTH,
    DOCUMENT_TITLE_PIXEL_SIZE,
    PAGE_CONTENT_MARGINS,
    PAGE_SECTION_SPACING,
    PANE_DEFAULT_WIDTH,
    PANE_MAX_WIDTH,
    PANE_MIN_WIDTH,
    TOOLBAR_SPACING,
)
from gui.ansi_log import append_ansi_lines
from gui.animated_visibility import motion_reduced, set_animated_visible
from gui.components.responsive_widgets import ElidingLabel
from gui.components.transcription_input_list import PRESENTATION_ROLE, TranscriptionInputList, state_label
from gui.components.workspace_shell import Divider, PaneDrawer, StatusProgressBar, WorkspaceSurface
from gui.components.speech_backend_settings import SpeechBackendSettings
from gui.components.speech_text_input import SpeechTextInputDialog, read_text_input, validate_text_input
from gui.setting_cards import FormSettingSection, SettingForm
from gui.line_icons import LineIcon
from media_source.embedded_metadata import read_embedded_metadata
from media_source.errors import ExecutableNotFoundError
from media_source.settings import load_online_video_settings
from media_source.yt_dlp_runner import YtDlpRunner
from subforge_app.performance_trace import traced
from subforge_app.local_data_paths import SPEECH_TEMP_DIR
from subforge_app.speech import job_prep
from subforge_app.speech.contracts import SourceCue, SpeechJobRequest, thaw_json
from subforge_app.speech.registry import output_formats, qwen_language
from subforge_app.speech.settings import normalize_speech_settings
from subforge_app.speech.temp_cleanup import sweep_orphan_speech_tasks
from subforge_app.user_settings import UserSettingsStore
from subforge_app.duplicate_subtitles import (
    consecutive_duplicate_spans,
    format_ordinal_spans,
)
from subforge_app.srt_parser import (
    BLOCK_SEPARATOR_PATTERN,
    detect_encoding,
    parse_with_diagnostics,
)
from whisper_transcribe.config import (
    DEFAULT_VAD as _WT_DEFAULT_VAD,
    DEFAULT_WHISPER_CLI as _WT_DEFAULT_CLI,
    OUTPUT_FORMAT_EXTENSIONS,
)
from whisper_transcribe.temp_cleanup import (
    is_job_output_scratch,
    scratch_root,
    sweep_orphan_temp_artifacts,
)

logger = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_SHIM_PATH = str(_PROJECT_ROOT / "whisper_transcribe.py")


def _stop_flag_path(input_path: str, job_token: str) -> str:
    """返回子进程用于检测用户停止请求的标志文件路径。"""
    from whisper_transcribe.config import stop_flag_path

    return stop_flag_path(input_path, job_token)


def _speech_timestamp_seconds(value: str) -> float:
    return job_prep.speech_timestamp_seconds(value)


def _input_key(path: str) -> str:
    """输入路径的去重/查表键：Windows 上 `C:\\A\\v.mp4` 与 `c:\\a\\v.mp4` 是同一个文件。

    `os.path.abspath` 只规范分隔符和相对段，**不折叠大小写**；本页此前四个去重点
    （输入列表、busy 判定、入队、job 视图）全都只做了 abspath，于是同一个媒体文件
    能进两次队并起两个 whisper-cli 进程，白跑一遍算力、多出一份用户没要的 SRT。
    项目内其它归一化（`online_video_page._live_sandboxes`、`DownloadTask.destination`）
    都是 `normcase(abspath(...))` 成对使用，这里是唯一漏掉 normcase 的一处。

    只用作**去重判据**：`Qt.UserRole`、`_pending_inputs`、`_job_views` 的键与传给
    子进程的路径仍保留原始大小写——前者若被折叠，输出的 SRT 文件名会跟着变；
    后者是展示缓存，其键的写法由「哪一次写入先到」决定，而去重点已经保证同一个
    文件不会以两种写法各进一次队，展示缓存也就不会分裂成两条。
    """
    return os.path.normcase(os.path.abspath(path))


#: `stop_flag_path` 写出的形状：`<媒体文件名>.<job_token>.whisper_stop`，
#: job_token 是 `uuid4().hex`。两者一起构成 `_reclaim_stale_stop_flags` 的回收判据。
_STOP_FLAG_SUFFIX = ".whisper_stop"
_JOB_TOKEN_RE = re.compile(r"[0-9a-fA-F]{32}")


_AUDIO_FILTER = (
    "音频/视频文件 (*.wav *.mp3 *.m4a *.flac *.ogg *.aac *.webm *.mp4 *.mkv *.mov);;所有文件 (*)"
)

_MEDIA_EXTS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".flac",
    ".ogg",
    ".aac",
    ".webm",
    ".mp4",
    ".mkv",
    ".mov",
}
_STABILITY_THRESHOLD_SEC = 3.0
_MAX_MONITOR_RETRIES = 3
_MONITOR_RETRY_BACKOFF_SEC = 2.0
_DEFAULT_SCAN_INTERVAL = 30
_MONITOR_TRIGGER_MODES = ["被动 (文件事件)", "主动 (定时扫描)", "双保险"]
_OUTPUT_FORMATS = ["srt", "vtt", "txt", "lrc", "csv", "json", "json-full"]
_VTT_TIMESTAMP_RE = re.compile(
    r"(?:\d{1,3}:)?\d{1,2}:\d{2}[,.]\d{1,3}\s*-->\s*"
    r"(?:\d{1,3}:)?\d{1,2}:\d{2}[,.]\d{1,3}"
)
_LRC_TIMESTAMPS_RE = re.compile(r"(?:\[\d{1,3}:\d{2}(?:[.:]\d+)?\])+")
_BAD_SRT_BLOCK_REASONS = {
    "incomplete_block", "invalid_id", "invalid_timestamp", "duplicate_id",
    "embedded_cue",
}
# 输出格式 -> 实际文件扩展名映射；json-full 产生的文件扩展名同样是 .json。
_LANGUAGE_CODES = [
    "auto", "en", "zh", "ja", "ko", "fr", "de", "es", "pt", "ru", "it", "ar", "th", "vi", "id",
]


def _read_duplicate_check_texts(output_path: str, output_format: str) -> list[str | None]:
    """Extract output cues in file order; malformed or blank entries break runs."""
    encoding = detect_encoding(output_path)
    content = Path(output_path).read_text(encoding=encoding, errors="replace")
    fmt = str(output_format or Path(output_path).suffix.lstrip(".")).strip().lower()
    if fmt == "srt":
        subtitles, diagnostics = parse_with_diagnostics(output_path)
        diagnostic_reasons: dict[int, set[str]] = {}
        for diagnostic in diagnostics:
            if diagnostic.reason in _BAD_SRT_BLOCK_REASONS:
                diagnostic_reasons.setdefault(diagnostic.block_index, set()).add(
                    diagnostic.reason
                )
        raw = content.lstrip("\ufeff").strip()
        blocks = BLOCK_SEPARATOR_PATTERN.split(raw) if raw else []
        by_id = iter(subtitles)
        result: list[str | None] = []
        for block_index, _block in enumerate(blocks, start=1):
            reasons = diagnostic_reasons.get(block_index, set())
            if reasons:
                # embedded_cue is diagnosed but the lenient parser still
                # returns that block's Subtitle; consume it before inserting
                # the separator so later valid cue texts stay aligned.
                if "embedded_cue" in reasons:
                    next(by_id, None)
                result.append(None)
                continue
            subtitle = next(by_id, None)
            result.append(subtitle.text if subtitle is not None else None)
        return result

    if fmt == "vtt":
        result = []
        cue_lines: list[str] | None = None

        def finish_cue() -> None:
            nonlocal cue_lines
            if cue_lines is not None:
                text = "\n".join(cue_lines)
                result.append(text if text else None)
            cue_lines = None

        for line in content.splitlines():
            if _VTT_TIMESTAMP_RE.search(line):
                finish_cue()
                cue_lines = []
            elif not line.strip():
                finish_cue()
            elif line.strip().upper().startswith("WEBVTT"):
                finish_cue()
            elif cue_lines is not None:
                cue_lines.append(line)
        finish_cue()
        return result

    if fmt == "txt":
        result = []
        for line in content.splitlines():
            if not line.strip():
                result.append(None)
                continue
            match = _VTT_TIMESTAMP_RE.search(line)
            text = line[match.end():].lstrip("] \t:") if match else line
            result.append(text or None)
        return result

    if fmt == "lrc":
        result = []
        for line in content.splitlines():
            match = _LRC_TIMESTAMPS_RE.match(line)
            if match is None:
                if not line.strip():
                    result.append(None)
                continue
            text = line[match.end():]
            timestamp_count = len(re.findall(r"\[\d{1,3}:\d{2}(?:[.:]\d+)?\]", match.group(0)))
            result.extend([text or None] * max(1, timestamp_count))
        return result

    if fmt == "csv":
        rows = list(csv.reader(io.StringIO(content)))
        if not rows:
            return []
        header = [cell.strip().casefold() for cell in rows[0]]
        text_column = next(
            (header.index(name) for name in ("text", "sentence", "transcription") if name in header),
            None,
        )
        start_index = 1 if text_column is not None else 0
        if text_column is None:
            text_column = max(0, len(rows[0]) - 1)
        result = []
        for row in rows[start_index:]:
            text = row[text_column] if text_column < len(row) else ""
            result.append(text if text else None)
        return result

    if fmt in {"json", "json-full"}:
        data = json.loads(content)
        segments = None
        if isinstance(data, dict):
            for key in ("transcription", "segments", "results"):
                if isinstance(data.get(key), list):
                    segments = data[key]
                    break
        elif isinstance(data, list):
            segments = data
        if not isinstance(segments, list):
            return []
        result = []
        for segment in segments:
            if isinstance(segment, str):
                result.append(segment or None)
            elif isinstance(segment, dict):
                text = segment.get("text", segment.get("sentence", ""))
                result.append(text if isinstance(text, str) and text else None)
            else:
                result.append(None)
        return result
    return []


def _duplicate_output_run_counts(
    output_path: str, output_format: str, threshold: int
) -> list[int]:
    return [
        end - start
        for start, end in _duplicate_output_spans(
            output_path, output_format, threshold
        )
    ]


def _duplicate_output_spans(
    output_path: str, output_format: str, threshold: int
) -> list[tuple[int, int]]:
    texts = _read_duplicate_check_texts(output_path, output_format)
    return consecutive_duplicate_spans(texts, threshold)
# 高级参数的恢复基线。键集合固定在此（决定「恢复默认值」覆盖哪些控件），取值一律取自
# whisper_transcribe.config 的硬编码默认值。这里原先另存一份字面量副本，与 config.py
# 构成两份互不相干的真值：改了 config.py 那边，按钮仍然把控件恢复成早已过时的旧值，
# 而随后一次「保存设置」就会把旧值写回 JSON。DEFAULT_* 本身同样是字面量，用户配置与
# 运行时配置影响不到恢复结果，原注释的意图因此仍然成立。
_ADVANCED_VAD_KEYS = (
    "min_speech_duration_ms",
    "min_silence_duration_ms",
    "max_speech_duration_s",
    "speech_pad_ms",
    "samples_overlap",
)
_ADVANCED_CLI_KEYS = (
    "no_gpu", "threads", "processors", "offset_t", "offset_n", "duration",
    "max_context", "max_len", "split_on_word", "best_of", "beam_size",
    "audio_ctx", "word_thold", "entropy_thold", "logprob_thold",
    "no_speech_thold", "temperature", "temperature_inc", "debug_mode",
    "diarize", "tinydiarize", "no_fallback", "output_words", "no_prints",
    "print_special", "print_colors", "print_confidence", "no_timestamps",
    "detect_language", "log_score", "flash_attn", "suppress_nst",
    "font_path", "prompt", "ov_e_device", "dtw", "suppress_regex",
    "grammar", "grammar_rule", "grammar_penalty",
)
_ADVANCED_VAD_DEFAULTS = {key: _WT_DEFAULT_VAD[key] for key in _ADVANCED_VAD_KEYS}
_ADVANCED_CLI_DEFAULTS = {key: _WT_DEFAULT_CLI[key] for key in _ADVANCED_CLI_KEYS}

_METADATA_PROBE_TIMEOUT_SEC = 10
_MAX_CONCURRENT_METADATA_PROBES = 3
_MAX_JOB_LOG_LINES = 4000
_MAX_MERGED_LOG_LINES = 8000
# A watched folder can feed hundreds of files through a single session, and
# every one of them would otherwise keep its own 4000-line buffer alive for as
# long as the page lives.  Finished jobs past this many give their text back.
_MAX_RETAINED_JOB_LOGS = 60
_TERMINAL_JOB_STATES = frozenset({"done", "failed", "stopped"})
_PROGRESS_RE = re.compile(r"progress\s*=\s*(\d+)\s*%")

#: 五个子页的构造顺序：(routeKey, 导航文字, 建页方法名)。
#:
#: 抽成表而不是写死在构造流程里，是为了让主窗口能一页一轮事件循环地补建（见
#: `gui/main_window.py` 的 `_STARTUP_STEPS`）。五个子页一次建完约 0.35 秒，
#: 这段时间里事件循环一步都走不动，用户看到的就是「窗口出来了但点不动」。
SUBPAGE_SPECS = (
    ("task", "视频转录", "_build_task_page"),
    ("text-task", "文本生成字幕", "_build_text_task_page"),
    ("settings", "识别与输出", "_build_settings_page"),
    ("qwen-settings", "识别与输出", "_build_qwen_settings_page"),
    ("text-settings", "对齐与时间", "_build_text_settings_page"),
    ("quality", "质量处理", "_build_quality_page"),
    ("advanced", "高级参数", "_build_advanced_page"),
    ("auto-import", "自动化设置", "_build_auto_import_page"),
)

#: 交给设置页接管的参数与自动化子页。
#:
#: 这些页面配置的是「下一次转录怎么跑」，不是「这一次怎么操作」，所以按左侧导航栏
#: 「设置」是设置唯一入口的约定，由 `gui/pages/settings_page.py` 的「语音转字幕」
#: 分组接过去显示（见 `take_settings_subpages`）。控件本身仍归本页所有：
#: `serialize_settings` / `apply_settings` / `_build_args` 都按属性名直接读它们，
#: 换个父控件动不到这条读写链路。
SETTINGS_SUBPAGE_KEYS = ("settings", "qwen-settings", "text-settings", "quality", "advanced", "auto-import")

#: 「高级参数」页里五组参数加一个收尾行的追加顺序。
#:
#: 这一页整建要 0.25 秒，是五个子页里唯一自己就超预算的，所以再往下分一层：
#: 空壳先挂进子页栈，六块随后一块一步追加进去。
ADVANCED_CHUNKS = ("vad", "compute", "decode", "behavior", "text", "tail")

#: 延迟补建的步骤序列，交给 `gui/main_window.py` 的 `_STARTUP_STEPS` 展开。
BUILD_STEPS = tuple(
    step
    for route_key, _, _ in SUBPAGE_SPECS
    for step in (
        (route_key, *(f"advanced:{chunk}" for chunk in ADVANCED_CHUNKS))
        if route_key == "advanced"
        else (route_key,)
    )
)

_PROCESS_ERROR_NAMES = {
    int(QProcess.ProcessError.FailedToStart): "FailedToStart",
    int(QProcess.ProcessError.Crashed): "Crashed",
    int(QProcess.ProcessError.Timedout): "Timedout",
    int(QProcess.ProcessError.WriteError): "WriteError",
    int(QProcess.ProcessError.ReadError): "ReadError",
    int(QProcess.ProcessError.UnknownError): "UnknownError",
}


def _process_error_name(error) -> str:
    """把 `QProcess.ProcessError` 翻成可读名字。

    PyQt5 的 Qt 枚举是裸 int，没有 PySide6 那个 `.name`（Python enum 才有）。
    这里只是拿来写日志，所以查不到就退回带数值的形式，绝不能抛——这几个调用点
    全在 `errorOccurred` 槽里，PyQt5 下槽里逃逸的异常是 qFatal + abort，
    转录进程一崩整个程序跟着没。
    """
    return _PROCESS_ERROR_NAMES.get(int(error), f"ProcessError({int(error)})")


class _MetadataProbeWorker(QThread):
    """Off-thread ffprobe lookup for a dragged-in media file's embedded tags."""

    completed = Signal(object)

    def __init__(self, path: str, ffprobe_path, timeout_seconds: float, parent=None) -> None:
        super().__init__(parent)
        self._path = path
        self._ffprobe_path = ffprobe_path
        self._timeout_seconds = timeout_seconds

    def run(self) -> None:
        meta = read_embedded_metadata(self._path, self._ffprobe_path, self._timeout_seconds)
        if meta is not None:
            self.completed.emit(meta)


class _SweepTaskSignals(QObject):
    #: 参数是 `TempSweepResult | None`（OSError 时为 None），所以用 object。
    finished = Signal(object)


class _SweepTask(QRunnable):
    """在线程池上跑一次 %TEMP% 残留清扫，见 `_start_orphan_temp_sweep_async`。"""

    def __init__(
        self,
        protected_tokens: list[str],
        protected_speech_job_ids: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._protected_tokens = protected_tokens
        self._protected_speech_job_ids = list(protected_speech_job_ids or ())
        self.signals = _SweepTaskSignals()

    def run(self) -> None:
        result = WhisperTranscribePage._run_orphan_temp_sweep(self._protected_tokens)
        speech_removed = sweep_orphan_speech_tasks(
            protected_job_ids=self._protected_speech_job_ids
        )
        self.signals.finished.emit((result, speech_removed))


#: 在途的清扫任务。线程池只拿 QRunnable 的 C++ 指针，Python 侧不留强引用的话
#: 对象会在 run() 之前就被回收；挂在模块级而不是页面上，是因为页面随时可能先关。
_ACTIVE_SWEEP_TASKS: set[_SweepTask] = set()


class _SpeechPreflightSignals(QObject):
    ready = Signal(object)
    finished = Signal(object)


class _SpeechPreflightTask:
    """Prepare off-thread and keep package leases on their acquiring thread."""

    def __init__(self, prepare):
        self.signals = _SpeechPreflightSignals()
        self.prepare = prepare
        self.result = None
        self.error = None
        self.claimed = False
        self.cancelled = Event()
        self.released = Event()
        self.resources_done = Event()
        self.process = None
        self.process_tree = None
        self.stop_path = None

    def start(self):
        Thread(target=self.run, name="speech-preflight", daemon=True).start()

    def cancel(self, *_args):
        self.cancelled.set()
        if self.stop_path:
            try:
                Path(self.stop_path).touch()
            except OSError:
                pass
        if not self.claimed:
            self.release()

    def owner_destroyed(self, *_args):
        self.cancel()
        # The QProcess is independent of the page. Its gated supervisor cannot
        # launch children until the OS tree owner has been attached.
        if self.process is not None and self.process_tree is None:
            try:
                self.process.kill()
            except RuntimeError:
                pass
        self.release()

    def bind_process(self, process, stop_path):
        self.process = process
        self.stop_path = str(stop_path)

    def worker_started(self):
        from subforge_app.windows_job import WindowsPidJob
        try:
            if self.cancelled.is_set():
                self.process.kill()
                return
            pid = int(self.process.processId())
            self.process_tree = WindowsPidJob(pid)
            Path(self.stop_path).with_name("start.flag").touch()
        except (OSError, RuntimeError) as error:
            self.error = str(error)
            self.process.kill()

    def worker_finished(self, *_args):
        process = self.process
        self.process = None
        if process is not None and not sip.isdeleted(process):
            process.deleteLater()
        self.release()

    def release(self):
        self.released.set()

    def run(self):
        try:
            if not self.cancelled.is_set():
                try:
                    self.result = self.prepare()
                except Exception as error:
                    self.error = str(error)
                finally:
                    self.prepare = None
            self.signals.ready.emit(self)
            if self.result is not None:
                self.released.wait()
        finally:
            if self.process_tree is not None:
                self.process_tree.terminate_and_wait()
                self.process_tree = None
            # PackageLease contains thread-owned locks: the GUI receives this
            # task as a release handle, never the raw background-owned leases.
            if self.result is not None:
                for lease in reversed(self.result["leases"]):
                    try:
                        lease.release()
                    except Exception:
                        logger.exception("Failed to release speech preflight lease")
                if not self.claimed:
                    shutil.rmtree(self.result["work_dir"], ignore_errors=True)
            self.prepare = None
            self.result = None
            self.resources_done.set()
            self.signals.finished.emit(self)


_ACTIVE_SPEECH_PREFLIGHTS: set[_SpeechPreflightTask] = set()


def _dispose_speech_task(task):
    """Also runs after the page was destroyed, without retaining its inputs."""
    _ACTIVE_SPEECH_PREFLIGHTS.discard(task)
    app = QApplication.instance()
    if app is not None:
        try:
            app.aboutToQuit.disconnect(task.owner_destroyed)
        except (TypeError, RuntimeError):
            pass
    process = task.process
    task.process = None
    if process is not None and not sip.isdeleted(process):
        process.deleteLater()


class _SpeechLabel(ElidingLabel):
    """Keep full status/path text available when its painted line is elided."""

    def __init__(self, text="", *, middle=False):
        super().__init__(text)
        self._middle = middle
        self.setToolTip(text)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):
        if not self._middle:
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter, self.contentsRect(), self.alignment() | Qt.TextSingleLine,
            self.palette(), self.isEnabled(),
            self.fontMetrics().elidedText(self.text(), Qt.ElideMiddle, self.width()),
            self.foregroundRole(),
        )


class _SpeechStatusRow(QWidget):
    """Keep commands reachable, putting output controls below on narrow pages."""

    def __init__(self, summary, output, commands):
        super().__init__()
        self._groups = summary, output, commands
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(12, 6, 12, 6)
        self._grid.setHorizontalSpacing(TOOLBAR_SPACING)
        self._grid.setVerticalSpacing(6)
        self._mode = None
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        summary, output, commands = self._groups
        available = self.width() - 24
        output_width = max(output.minimumSizeHint().width(), output.sizeHint().width())
        command_width = max(commands.minimumSizeHint().width(), commands.sizeHint().width())
        mode = ("wide" if 220 + output_width + command_width + 16 <= available else
                "compact" if 220 + command_width + 8 <= available else "stacked")
        if mode == self._mode:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        if mode == "wide":
            self._grid.addWidget(summary, 0, 0)
            self._grid.addWidget(output, 0, 1)
            self._grid.addWidget(commands, 0, 2, Qt.AlignRight)
        elif mode == "compact":
            self._grid.addWidget(summary, 0, 0, 1, 2)
            self._grid.addWidget(commands, 0, 2, Qt.AlignRight)
            self._grid.addWidget(output, 1, 0, 1, 3)
        else:
            self._grid.addWidget(summary, 0, 0, 1, 3)
            self._grid.addWidget(output, 1, 0, 1, 3)
            self._grid.addWidget(commands, 2, 0, 1, 3, Qt.AlignRight)
        self._grid.setColumnStretch(0, 1)
        self._mode = mode


class _SpeechEmptyState(QWidget):
    """One centered next step; media drops retain the list's copy semantics."""

    filesDropped = Signal(list)

    def __init__(self, title, button, *, accept_drops=False):
        super().__init__()
        self.setAcceptDrops(accept_drops)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addStretch()
        label = QLabel(title)
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet("font-size: 16px; font-weight: 600;")
        layout.addWidget(label)
        layout.addWidget(button, 0, Qt.AlignHCenter)
        layout.addStretch()

    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.filesDropped.emit(paths)
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()


class WhisperTranscribePage(QWidget):
    log_signal = Signal(str)
    transcribe_finished = Signal(str)
    subtitle_source_discovered = Signal(str, str, str)
    batch_finished = Signal(list)
    # ``batch_finished`` means the currently known jobs drained.  This signal
    # marks the terminal boundary of the SRT producer instead.
    producer_closed = Signal()
    metadata_discovered = Signal(object)

    def __init__(self, parent: QWidget | None = None, *, defer_subpages: bool = False):
        """建页。

        `defer_subpages=True` 时只搭出子导航骨架就返回，五个子页与收尾交给调用方
        按 :data:`BUILD_STEPS` 逐步补（`build_step` / `finish_build`）——主窗口用它
        把这半秒摊到十来轮事件循环上。默认仍是一次建完，任何直接
        `WhisperTranscribePage()` 的调用方拿到的都是完整可用的页面。
        """
        super().__init__(parent)
        self.setObjectName("whisperTranscribeInterface")

        self._max_parallel_jobs: int = 2
        #: 五个子页是否都已就位（`finish_build` 置位）。`shutdown` 拿它当门禁：
        #: 补建期间关窗时这一页只有骨架，收尾读子页控件会直接抛 AttributeError。
        self._build_finished: bool = False
        self._settings_data: dict = self._default_settings_data()
        self._settings_store = UserSettingsStore()
        self._settings_snapshot: dict | None = None
        self._speech_snapshot: dict | None = None
        self._session_auto_translate_snapshot: bool | None = None
        self._advanced_vad_widgets: dict[str, QWidget] = {}
        self._advanced_cli_widgets: dict[str, QWidget] = {}
        self._pending_inputs: deque[str] = deque()
        self._pending_speech_alignments: deque[dict] = deque()
        self._jobs: dict[QProcess | _SpeechPreflightTask, dict] = {}
        self._started_inputs: set[str] = set()
        self._stop_requested: bool = False
        self._total_count: int = 0
        self._finished_count: int = 0
        self._batch_id = uuid.uuid4().hex
        self._batch_drained = False
        self._attempt_tokens: dict[str, str] = {}
        self._attempt_outcomes: dict[str, str] = {}
        self._speech_releasing: set[_SpeechPreflightTask] = set()
        self._speech_retirement_jobs: dict[_SpeechPreflightTask, list[dict]] = {}
        self._qwen_retry_sources: dict[str, str] = {}
        self._successful_outputs: list[str] = []
        self._duplicate_warning_outputs: dict[str, dict[str, int | str]] = {}
        # Logs remain in memory so the selected input can be inspected after a
        # parallel batch finishes without changing the CLI's logging contract.
        self._job_views: dict[str, dict] = {}
        self._merged_log: deque[str] = deque(maxlen=_MAX_MERGED_LOG_LINES)
        self._log_scope: str | None = None
        # Kept separate from monitor state: a new watched file may join an
        # already-running transcription session without resetting it.
        self._transcription_session_active: bool = False
        self._producer_close_requested: bool = False
        self._producer_closed_emitted: bool = False
        # Upstream sources such as the online-video download queue may deliver
        # another media file after the currently known Whisper jobs drain.
        self._external_producers: set[str] = set()

        self._auto_import_enabled: bool = False
        self._watcher: QFileSystemWatcher | None = None
        self._watcher_debounce_timer = QTimer(self)
        self._watcher_debounce_timer.setSingleShot(True)
        self._watcher_debounce_timer.timeout.connect(self._on_scan_tick)
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(False)
        self._scan_timer.timeout.connect(self._on_scan_tick)
        self._poll_count: int = 0
        self._last_poll_log_time: float = 0.0

        self._monitor_snapshot: set[str] = set()
        # size, mtime_ns, stable_since, retry_count, retry_after
        self._pending_monitor_files: dict[str, tuple[int, int, float, int, float]] = {}
        self._monitor_retry_paths: set[str] = set()
        self._monitor_retry_counts: dict[str, int] = {}
        self._watched_inputs: set[str] = set()

        self._metadata_probe_workers: set[_MetadataProbeWorker] = set()
        self._metadata_probe_queue: deque[str] = deque()
        self._ffprobe_path_resolved: bool = False
        self._ffprobe_path = None

        self._build_shell()
        if defer_subpages:
            return
        for step in BUILD_STEPS:
            self.build_step(step)
        self.finish_build()

    @staticmethod
    def _default_settings_data() -> dict:
        try:
            from whisper_transcribe import config as wt_config

            data = wt_config.default_params_block()
        except Exception:
            data = {
                "max_parallel_jobs": 2,
                "vad": {
                    "enabled": True,
                    "threshold": 0.55,
                    "model": "",
                },
                "timestamp_repair": {
                    "enabled": True,
                    "min_duration_ms": 800,
                    "max_duration_ratio": 2.0,
                },
                "srt_postprocess": {
                    "remove_punctuation_only_cues": True,
                    "remove_trailing_period": True,
                },
                "whisper_cli": {
                    "model": "",
                    "language": "auto",
                    "translate": False,
                    "output_format": "srt",
                    "print_progress": True,
                },
            }
        data.setdefault("auto_import", {
            "folder": "",
            "trigger_mode": 2,
            "interval_sec": _DEFAULT_SCAN_INTERVAL,
        })
        data.setdefault("auto_translate_results", True)
        data.setdefault("duplicate_warning_enabled", True)
        data.setdefault("duplicate_warning_threshold", 10)
        data.setdefault("output", "")
        data.setdefault("backend", "auto")
        return data

    def _build_shell(self) -> None:
        """子导航 + 子页栈。子页本身由 :meth:`build_subpage` 一页一页填进来。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_CONTENT_MARGINS)
        root.setSpacing(PAGE_SECTION_SPACING)
        self._pane_states = {}
        self._text_logs_requested = False
        self._open_url = QDesktopServices.openUrl

        self.sub_navigation = Pivot(self)
        self.sub_navigation.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.subpage_stack = QStackedWidget(self)
        self._subpages: dict[str, QWidget] = {}
        self.save_btn = PrimaryPushButton("保存设置", self)
        apply_primary_button_style(self.save_btn)
        self.save_btn.clicked.connect(self._save_settings_clicked)
        self.save_btn.hide()
        self.sub_navigation.currentItemChanged.connect(self._show_subpage)
        navigation_row = QHBoxLayout()
        navigation_row.setContentsMargins(0, 0, 0, 0)
        self.workflow_title = QLabel("语音转字幕")
        self.workflow_title.setObjectName("speechWorkflowTitle")
        apply_page_title_style(self.workflow_title)
        navigation_row.addWidget(self.workflow_title)
        navigation_row.addWidget(self.sub_navigation)
        navigation_row.addStretch()
        self._heading_actions = QStackedWidget()
        self._heading_actions.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._heading_action_pages = {}
        navigation_row.addWidget(self._heading_actions)
        root.addLayout(navigation_row)
        self._subpage_divider = QFrame(self)
        self._subpage_divider.setObjectName("whisperSubpageDivider")
        self._subpage_divider.setFixedHeight(1)
        self._subpage_divider.hide()
        root.addWidget(self.subpage_stack, 1)
        self._build_shortcuts()

    def build_step(self, step: str) -> None:
        """执行 :data:`BUILD_STEPS` 里的一步：建一个子页，或往「高级参数」里追加一块。

        每建好一页就把子导航切到第一页上，而不是等五页齐了再切：延迟补建时
        用户看到的是「转录任务」立刻出现，后面几个标签陆续长出来。
        """
        route_key, _, chunk = step.partition(":")
        if chunk:
            self._build_advanced_chunk(chunk)
            return
        if route_key in self._subpages:
            return
        spec = next((item for item in SUBPAGE_SPECS if item[0] == route_key), None)
        if spec is None:
            raise KeyError(route_key)
        _, text, builder_name = spec
        self._add_subpage(route_key, text, getattr(self, builder_name))
        if len(self._subpages) == 1:
            self._switch_subpage(route_key)
        if route_key in ("task", "text-task"):
            self._set_tab_order()

    def finish_build(self) -> None:
        """子页全部就位之后的收尾。

        `apply_settings` 一次读遍五个子页的控件，所以它只能等在最后——补建路径上
        少一页，它就会静默丢掉那一页的默认值。
        """
        # 当系统配置尚未写入时，也让控件使用 config.py 的硬编码默认值。
        self.apply_settings(self._settings_data)
        # Startup is the only moment every previous run is provably over, so it
        # is where a crashed run's multi-hundred-MB scratch WAV gets collected.
        # 挪到线程池上：它 glob 整个 %TEMP%，耗时随目录条目数增长，压在 GUI 线程
        # 上就是一段会随机器使用时间变长的启动卡顿。见 `_start_orphan_temp_sweep_async`。
        self._start_orphan_temp_sweep_async()
        self._build_finished = True

    def _add_subpage(self, route_key: str, text: str, builder) -> None:
        page = builder()
        self._subpages[route_key] = page
        self.subpage_stack.addWidget(page)
        self.sub_navigation.addItem(route_key, text)
        item_font = QFont(self.sub_navigation.items[route_key].font())
        item_font.setPixelSize(12)
        self.sub_navigation.items[route_key].setFont(item_font)

    def _switch_subpage(self, route_key: str) -> None:
        self._show_subpage(route_key)
        self.sub_navigation.setCurrentItem(route_key)

    def _show_subpage(self, route_key: str) -> None:
        page = self._subpages.get(route_key)
        if page is None:
            return
        self.subpage_stack.setCurrentWidget(page)
        action_page = self._heading_action_pages.get(route_key)
        self._heading_actions.setVisible(action_page is not None)
        if action_page is not None:
            self._heading_actions.setCurrentWidget(action_page)

    def take_settings_subpages(self) -> list[tuple[str, str, QWidget]]:
        """把 :data:`SETTINGS_SUBPAGE_KEYS` 那几页交出去，返回 (routeKey, 导航文字, 子页)。

        只从子导航和子页栈里摘掉，`_subpages` 里的记录必须留着：转录期间
        `_set_configuration_enabled` 靠它禁用这几页，禁不禁得跟它们挂在谁下面无关。

        调用方拿到的是已经建好、已经被 `apply_settings` 填过值的控件树，直接
        reparent 就行——重建一份会立刻分裂出第二套控件，`serialize_settings`
        读的还是旧的那套。
        """
        taken: list[tuple[str, str, QWidget]] = []
        # 先落回「转录任务」：被摘掉的那页要是正当前，Pivot 会留着一个指不到东西的选中项。
        self._switch_subpage("task")
        for route_key in SETTINGS_SUBPAGE_KEYS:
            page = self._subpages.get(route_key)
            if page is None:
                continue
            text = next(item[1] for item in SUBPAGE_SPECS if item[0] == route_key)
            self.subpage_stack.removeWidget(page)
            self.sub_navigation.items[route_key].hide()
            self.sub_navigation.removeWidget(route_key)
            taken.append((route_key, text, page))
        if taken and "text-task" not in self._subpages:
            # 只剩「转录任务」一页时子导航就是一行没得选的标签，连同分隔线一起收起来。
            self.sub_navigation.hide()
            self._subpage_divider.hide()
        return taken

    def set_preview_provider(self, provider) -> None:
        self._text_preview_provider = provider

    def _build_text_task_page(self) -> QWidget:
        self._text_inputs: dict[str, dict] = {}
        self._text_preview_provider = None
        self.text_input_pane, pane_layout = self._transparent_region("speechTextInputsCard")
        self.text_count_label = _SpeechLabel("尚未添加文本")
        self.text_count_label.setProperty("muted", True)
        pane_layout.addWidget(self._pane_heading("文本与视频", self.text_count_label))
        self.remove_text_button = PushButton("移除选中")
        self.remove_text_button.clicked.connect(self._remove_text_inputs)
        self.add_text_button = PushButton("添加 TXT / SRT")
        self.add_text_button.clicked.connect(self._add_text_input)
        self._add_heading_action("text-task", self.add_text_button)
        self.text_input_list = TranscriptionInputList()
        self.text_input_list.setAccessibleName("文本与音视频配对列表")
        self.text_input_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.text_input_list.setAcceptDrops(False)
        self.text_input_list.setProperty("textInputList", True)
        self.text_input_list.itemSelectionChanged.connect(self._refresh_text_commands)
        self.text_input_list.currentItemChanged.connect(self._switch_log_view)
        self.text_input_list.currentItemChanged.connect(self._refresh_current_text_header)
        self.text_input_list.currentItemChanged.connect(lambda *_: self._close_input_drawer_after_selection(text_task=True))
        self.text_input_list.itemClicked.connect(lambda *_: self._close_input_drawer_after_selection(text_task=True))
        self.text_input_list.itemActivated.connect(lambda *_: self._close_input_drawer_after_selection(text_task=True))
        self.text_input_list.itemDoubleClicked.connect(lambda _item: self._add_text_input())
        pane_layout.addWidget(self.text_input_list, 1)
        self.text_batch_bar = QWidget()
        batch = QHBoxLayout(self.text_batch_bar)
        batch.setContentsMargins(10, 6, 10, 8)
        batch.addWidget(self.remove_text_button)
        batch.addStretch()
        self.text_batch_bar.hide()
        pane_layout.addWidget(self.text_batch_bar)

        self.text_content_pane, content = self._transparent_region("speechTextContentPane")
        header = QWidget()
        header_row = QHBoxLayout(header)
        header_row.setContentsMargins(12, 10, 12, 8)
        self.btn_toggle_text_input_pane = TransparentPushButton("配对（0）")
        self.btn_toggle_text_input_pane.clicked.connect(lambda: self.toggle_input_drawer(text_task=True))
        self.btn_toggle_text_input_pane.hide()
        header_row.addWidget(self.btn_toggle_text_input_pane)
        self.current_text_title = _SpeechLabel("全部配对", middle=True)
        self.current_text_title.setStyleSheet(f"font-size: {DOCUMENT_TITLE_PIXEL_SIZE}px; font-weight: 600;")
        header_row.addWidget(self.current_text_title, 1)
        content.addWidget(header)
        content.addWidget(Divider())
        details = QWidget()
        detail_layout = QVBoxLayout(details)
        detail_layout.setContentsMargins(12, 12, 12, 12)
        detail_layout.setSpacing(12)
        form = QFormLayout()
        self.current_text_source = _SpeechLabel("", middle=True)
        self.current_text_media = _SpeechLabel("", middle=True)
        form.addRow("文本", self.current_text_source)
        form.addRow("音视频", self.current_text_media)
        detail_layout.addLayout(form)
        self.text_feedback_label = QLabel("就绪")
        self.text_feedback_label.setWordWrap(True)
        self.text_feedback_label.setMaximumHeight(64)
        self.text_feedback_label.setTextFormat(Qt.PlainText)
        detail_layout.addWidget(self.text_feedback_label)
        log_link_row = QHBoxLayout()
        log_hint = QLabel("运行日志见“视频转录”")
        log_hint.setProperty("muted", True)
        log_link_row.addWidget(log_hint)
        self.text_view_log_button = TransparentPushButton("查看日志")
        self.text_view_log_button.clicked.connect(self._view_text_logs)
        log_link_row.addWidget(self.text_view_log_button)
        log_link_row.addStretch()
        detail_layout.addLayout(log_link_row)
        detail_layout.addStretch()
        content.addWidget(details, 1)

        track_group = QWidget()
        track_row = QHBoxLayout(track_group)
        track_row.setContentsMargins(0, 0, 0, 0)
        track_row.addWidget(QLabel("媒体音轨"))
        self.text_audio_track_spin = SpinBox()
        self.text_audio_track_spin.setRange(1, 101)
        self.text_audio_track_spin.setFixedWidth(100)
        self.text_audio_track_spin.setToolTip("从第 1 条开始；同批文本使用相同音轨")
        track_row.addWidget(self.text_audio_track_spin)
        track_row.addStretch()
        output_group = QWidget()
        output_row = QHBoxLayout(output_group)
        output_row.setContentsMargins(0, 0, 0, 0)
        output_row.addWidget(QLabel("保存到"))
        self.text_output_edit = LineEdit()
        self.text_output_edit.setPlaceholderText("配对视频所在目录")
        self.text_output_edit.setMinimumWidth(160)
        self.text_output_edit.setMaximumWidth(360)
        output_row.addWidget(self.text_output_edit, 1)
        self.text_output_browse_button = PushButton("选择目录")
        self.text_output_browse_button.clicked.connect(self._browse_text_output)
        output_row.addWidget(self.text_output_browse_button)
        output_row.addStretch()
        command_group = QWidget()
        command_row = QHBoxLayout(command_group)
        command_row.setContentsMargins(0, 0, 0, 0)
        self.direct_srt_button = PushButton("直接输出 SRT")
        self.direct_srt_button.clicked.connect(self._direct_srt_output)
        command_row.addWidget(self.direct_srt_button)
        self.text_stop_button = PushButton("停止")
        self.text_stop_button.clicked.connect(self._stop)
        command_row.addWidget(self.text_stop_button)
        self.text_start_button = PrimaryPushButton("添加文本后生成字幕")
        self.text_start_button.setToolTip("TXT → Qwen 生成时间 → SRT；SRT → 重新生成时间或直接输出。模型与语言见“设置 → 语音转字幕 → Qwen 对齐”。")
        apply_primary_button_style(self.text_start_button)
        self.text_start_button.clicked.connect(self._start_text_inputs)
        command_row.addWidget(self.text_start_button)
        self.text_status_bar, status = self._transparent_region("speechTextExecutionCard")
        status.addWidget(Divider())
        status.addWidget(_SpeechStatusRow(track_group, output_group, command_group))
        self.empty_add_text_button = PrimaryPushButton("添加 TXT / SRT…")
        apply_primary_button_style(self.empty_add_text_button)
        self.empty_add_text_button.clicked.connect(self._add_text_input)
        empty = _SpeechEmptyState("添加 TXT / SRT 并配对音视频", self.empty_add_text_button)
        page = self._build_workspace("text-task", self.text_input_pane, self.text_content_pane,
                                     empty, self.text_status_bar, self.btn_toggle_text_input_pane)
        self.text_input_list.model().rowsInserted.connect(self._refresh_text_commands)
        self.text_input_list.model().rowsRemoved.connect(self._refresh_text_commands)
        self._refresh_text_commands()
        return page

    def _browse_text_output(self) -> None:
        path = FileDialog.getExistingDirectory(self, "选择字幕输出目录", self.text_output_edit.text())
        if path:
            self.text_output_edit.setText(path)

    def _add_text_input(self) -> None:
        selected = self.text_input_list.selectedItems()
        media = str(selected[0].data(Qt.UserRole) or "") if len(selected) == 1 else ""
        dialog = SpeechTextInputDialog(
            media, self._text_inputs.get(_input_key(media)) if media else None,
            self._text_preview_provider, self.window(),
        )
        if exec_modal(dialog, "SpeechTextInput", self.window()) != QDialog.Accepted:
            return
        media = dialog.media_edit.text().strip()
        if dialog.text_input is None:
            self._remove_text_inputs()
            return
        try:
            self.add_text_pair(media, dialog.text_input)
        except (ValueError, OSError) as error:
            self.text_feedback_label.setText(str(error))

    def add_text_pair(self, media: str, value: dict) -> None:
        media = os.path.abspath(media)
        if not Path(media).is_file() or Path(media).suffix.lower() not in _MEDIA_EXTS:
            raise ValueError("请选择存在的音视频文件")
        if _input_key(media) in self._busy_input_paths():
            raise ValueError("此视频正在处理中，请等待完成后再修改文本")
        payload = validate_text_input(value)
        key = _input_key(media)
        self._text_inputs[key] = deepcopy(payload)
        for row in range(self.text_input_list.count()):
            if _input_key(str(self.text_input_list.item(row).data(Qt.UserRole))) == key:
                item = self.text_input_list.item(row)
                break
        else:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, media)
            self.text_input_list.addItem(item)
        source = Path(payload["text_path"]).name if payload["text_path"] else "手动文本"
        item.setToolTip(f"文本：{source}\n音视频：{media}")
        self._refresh_input_list_texts()
        self._refresh_text_commands()
        self.text_feedback_label.setText(f"已配对：{source} → {Path(media).name}")

    def _remove_text_inputs(self) -> None:
        busy = self._busy_input_paths()
        for item in self.text_input_list.selectedItems():
            key = _input_key(str(item.data(Qt.UserRole)))
            if key in busy:
                self.text_feedback_label.setText("排队中或运行中的文本任务不能移除")
                continue
            self._text_inputs.pop(key, None)
            self.text_input_list.takeItem(self.text_input_list.row(item))
        self._refresh_text_commands()

    def _refresh_text_commands(self) -> None:
        if not hasattr(self, "text_start_button"):
            return
        busy = bool(self._jobs or self._pending_inputs or self._pending_speech_alignments or self._transcription_session_active)
        count = self.text_input_list.count()
        selected = len(self.text_input_list.selectedItems())
        # 与视频转录的命令栈一致：开始/停止互换可用时，焦点跟到另一个按钮上。
        start_focused = self.text_start_button.hasFocus()
        stop_focused = self.text_stop_button.hasFocus()
        self.text_count_label.setText(f"{count} 组文本与视频" if count else "尚未添加文本")
        self.text_start_button.setText(f"生成选中 {selected} 组字幕" if selected else f"生成全部 {count} 组字幕" if count else "添加文本后生成字幕")
        self.text_start_button.setEnabled(bool(count) and not busy)
        self.text_stop_button.setEnabled(busy)
        if busy and start_focused:
            self.text_stop_button.setFocus(Qt.OtherFocusReason)
        elif not busy and stop_focused and self.text_start_button.isEnabled():
            self.text_start_button.setFocus(Qt.OtherFocusReason)
        self.direct_srt_button.setEnabled(not busy)
        self.add_text_button.setEnabled(not busy)
        self.text_output_edit.setEnabled(not busy)
        self.text_audio_track_spin.setEnabled(not busy)
        self.remove_text_button.setEnabled(bool(selected))
        set_animated_visible(self.text_batch_bar, bool(selected))
        self._refresh_workspace_body("text-task", count)
        self.btn_toggle_text_input_pane.setText(f"配对（{count}）")
        self.empty_add_text_button.setEnabled(not busy)
        self._refresh_current_text_header()

    def _start_text_inputs(self) -> None:
        selected = self.text_input_list.selectedItems()
        items = selected or [self.text_input_list.item(i) for i in range(self.text_input_list.count())]
        paths = [str(item.data(Qt.UserRole)) for item in items]
        self._start(paths, text_inputs={_input_key(path): deepcopy(self._text_inputs[_input_key(path)]) for path in paths})

    def _direct_srt_output(self) -> None:
        path, _ = FileDialog.getOpenFileName(self, "直接输出 SRT", "", "SRT 字幕 (*.srt)")
        if not path:
            return
        try:
            if Path(path).suffix.lower() != ".srt":
                raise ValueError("直接输出请选择 SRT 字幕")
            read_text_input(path)
        except (ValueError, OSError, UnicodeError) as error:
            self.text_feedback_label.setText(str(error))
            return
        output = Path(path).resolve()
        directory = self.text_output_edit.text().strip()
        try:
            if directory:
                destination = Path(directory).resolve()
                if not destination.is_dir():
                    raise ValueError("输出目录不存在或不是目录")
                target = destination / output.name
                if target != output:
                    suffix = 1
                    while target.exists():
                        target = destination / f"{output.stem}.original-{suffix}.srt"
                        suffix += 1
                    payload = output.read_bytes()
                    with target.open("xb") as stream:
                        try:
                            stream.write(payload)
                        except OSError:
                            stream.close()
                            target.unlink(missing_ok=True)
                            raise
                    output = target
        except (ValueError, OSError) as error:
            self.text_feedback_label.setText(str(error))
            return
        self.text_feedback_label.setText(f"已直接输出原 SRT：{output}")
        self._session_auto_translate_snapshot = self.auto_translate_results_check.isChecked()
        self.transcribe_finished.emit(str(output))

    def try_align_online_subtitle(self, media_path: str, subtitle_path: str) -> bool:
        """Use paired online text when requested; otherwise retain direct output."""
        settings = self.serialize_speech_settings()
        if settings["online_subtitle_timing"] != "qwen" or self._transcription_session_active or self._jobs:
            return False
        try:
            payload = read_text_input(subtitle_path)
            self.add_text_pair(media_path, payload)
        except (OSError, ValueError, UnicodeError) as error:
            self._append_log(f"[提示] 在线字幕保留原时间：{error}")
            return False
        self._start([media_path], text_inputs={_input_key(media_path): payload}, online_fallback_srt=subtitle_path)
        if self._transcription_session_active:
            self._switch_subpage("text-task")
            return True
        return False

    def _build_task_page(self) -> QWidget:
        self.input_card, input_layout = self._transparent_region("transcriptionFilesCard")
        self.input_count_label = _SpeechLabel("尚未添加文件")
        self.input_count_label.setProperty("muted", True)
        input_layout.addWidget(self._pane_heading("文件", self.input_count_label))
        self.remove_inputs_button = PushButton("移除选中")
        record_tooltip = "只影响列表记录，保留源文件与生成的字幕输出。"
        self.remove_inputs_button.setToolTip(record_tooltip)
        self.remove_inputs_button.clicked.connect(self._remove_selected_inputs)
        self.clear_inputs_button = PushButton("清空列表")
        self.clear_inputs_button.setToolTip(record_tooltip)
        self.clear_inputs_button.clicked.connect(self._clear_inputs)
        self.input_batch_bar = QWidget()
        records_group_layout = QHBoxLayout(self.input_batch_bar)
        records_group_layout.setContentsMargins(10, 6, 10, 8)
        records_group_layout.setSpacing(TOOLBAR_SPACING)
        records_group_layout.addWidget(self.remove_inputs_button)
        records_group_layout.addWidget(self.clear_inputs_button)
        records_group_layout.addStretch()
        self.input_batch_bar.hide()
        self.add_inputs_button = PushButton(LineIcon.FOLDER, "添加文件")
        self.add_inputs_button.clicked.connect(self._browse_input)
        self._add_heading_action("task", self.add_inputs_button)

        self.input_list = TranscriptionInputList()
        self.input_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.input_list.setMinimumHeight(64)
        self.input_list.currentItemChanged.connect(self._switch_log_view)
        self.input_list.currentItemChanged.connect(lambda *_: self._close_input_drawer_after_selection())
        self.input_list.itemClicked.connect(lambda *_: self._close_input_drawer_after_selection())
        self.input_list.itemActivated.connect(lambda *_: self._close_input_drawer_after_selection())
        self.input_list.itemSelectionChanged.connect(self._refresh_run_buttons)
        self.input_list.filesDropped.connect(self._drop_input_paths)
        input_layout.addWidget(self.input_list, 1)
        input_layout.addWidget(self.input_batch_bar)

        self.input_content_pane, content = self._transparent_region("transcriptionContentPane")
        header = QWidget()
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(12, 10, 12, 8)
        header_layout.setSpacing(4)
        title_row = QHBoxLayout()
        self.btn_toggle_input_pane = TransparentPushButton("文件（0）")
        self.btn_toggle_input_pane.clicked.connect(self.toggle_input_drawer)
        self.btn_toggle_input_pane.hide()
        title_row.addWidget(self.btn_toggle_input_pane)
        self.current_input_title = _SpeechLabel("全部文件", middle=True)
        self.current_input_title.setStyleSheet(f"font-size: {DOCUMENT_TITLE_PIXEL_SIZE}px; font-weight: 600;")
        title_row.addWidget(self.current_input_title, 1)
        self.open_input_folder_button = TransparentPushButton("打开所在文件夹")
        self.open_input_folder_button.clicked.connect(self._open_current_input_folder)
        self.open_input_folder_button.setEnabled(False)
        title_row.addWidget(self.open_input_folder_button)
        header_layout.addLayout(title_row)
        self.current_input_detail = _SpeechLabel("", middle=True)
        self.current_input_detail.setProperty("muted", True)
        header_layout.addWidget(self.current_input_detail)
        content.addWidget(header)
        content.addWidget(Divider())

        self.log_card, log_layout = self._transparent_region("transcriptionLogCard")
        log_layout.setContentsMargins(12, 8, 12, 12)
        log_layout.setSpacing(8)
        log_header = QHBoxLayout()
        log_header.setContentsMargins(0, 0, 0, 0)
        log_title = QLabel("运行日志")
        log_title.setStyleSheet("font-size: 13px; font-weight: 600;")
        log_header.addWidget(log_title)
        self.log_scope_label = _SpeechLabel("全部（合并）")
        self.log_scope_label.setProperty("muted", True)
        log_header.addWidget(self.log_scope_label, 1)
        self.show_all_logs_btn = PushButton("显示全部")
        self.show_all_logs_btn.clicked.connect(self._show_all_logs)
        self.clear_log_view_btn = PushButton("清理当前日志")
        self.clear_log_view_btn.clicked.connect(self._clear_current_log_view)
        log_header.addWidget(self.show_all_logs_btn)
        log_header.addWidget(self.clear_log_view_btn)
        log_layout.addLayout(log_header)
        # Preserve the bounded plain-text document used by streaming workers.
        self.log_area = QPlainTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setFrameShape(QFrame.NoFrame)
        self.log_area.document().setMaximumBlockCount(_MAX_MERGED_LOG_LINES)
        self.log_area.setMinimumHeight(48)
        font = self.log_area.font()
        font.setFamily("Consolas")
        self.log_area.setFont(font)
        log_layout.addWidget(self.log_area, 1)
        self.log_collapsed_label = QLabel("日志已收起")
        self.log_collapsed_label.setProperty("muted", True)
        self.log_collapsed_label.setAlignment(Qt.AlignCenter)
        self.log_collapsed_label.hide()
        log_layout.addWidget(self.log_collapsed_label, 1)
        content.addWidget(self.log_card, 1)

        self.execution_card, execution_layout = self._transparent_region("transcriptionStatusBar")
        self.task_progress_bar = StatusProgressBar()
        self.task_progress_bar.hide()
        execution_layout.addWidget(Divider())
        execution_layout.addWidget(self.task_progress_bar)
        summary = QWidget()
        summary_layout = QHBoxLayout(summary)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setSpacing(4)
        self.task_summary_label = _SpeechLabel("尚未添加文件")
        self.task_summary_label.setProperty("muted", True)
        summary_layout.addWidget(self.task_summary_label, 1)
        summary_layout.addWidget(QLabel("｜"))
        self.task_configuration_label = _SpeechLabel("输出 SRT · 自动识别语言")
        self.task_configuration_label.setProperty("muted", True)
        summary_layout.addWidget(self.task_configuration_label, 1)
        summary_layout.addWidget(QLabel("｜"))
        self.status_label = _SpeechLabel("就绪")
        self.status_label.setProperty("muted", True)
        self.status_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.status_label.setMinimumWidth(self.status_label.fontMetrics().horizontalAdvance("就绪") + 4)
        summary_layout.addWidget(self.status_label)
        self.log_toggle_button = TransparentPushButton("日志 ▾")
        self.log_toggle_button.setCheckable(True)
        self.log_toggle_button.setToolTip("日志会在后台持续记录")
        self.log_toggle_button.toggled.connect(self._set_log_expanded)
        summary_layout.addWidget(self.log_toggle_button)
        output = QWidget()
        out_row = QHBoxLayout(output)
        out_row.setContentsMargins(0, 0, 0, 0)
        out_row.setSpacing(TOOLBAR_SPACING)
        output_label = QLabel("保存到")
        output_label.setStyleSheet("font-size: 13px;")
        out_row.addWidget(output_label)
        self.output_edit = LineEdit()
        self.output_edit.setPlaceholderText("随输入文件目录")
        self.output_edit.setMinimumWidth(160)
        self.output_edit.setMaximumWidth(360)
        self.output_browse_button = PushButton("选择目录")
        self.output_browse_button.clicked.connect(self._browse_output)
        out_row.addWidget(self.output_edit, 1)
        out_row.addWidget(self.output_browse_button)
        out_row.addStretch()

        commands = QWidget()
        ctrl = QHBoxLayout(commands)
        ctrl.setContentsMargins(0, 0, 0, 0)
        ctrl.setSpacing(TOOLBAR_SPACING)
        self.start_btn = PrimaryPushButton("添加文件后转录")
        apply_primary_button_style(self.start_btn)
        self.start_btn.clicked.connect(self._start_scope)
        self.stop_btn = PushButton("停止")
        self.stop_btn.setEnabled(False)
        self.stop_btn.setToolTip("停止本次转录，保留已完成的输出文件")
        self.stop_btn.clicked.connect(self._stop)
        self.run_command_stack = QStackedWidget()
        self.run_command_stack.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.run_command_stack.addWidget(self.start_btn)
        self.run_command_stack.addWidget(self.stop_btn)
        self.retry_qwen_time_btn = PushButton("重试选中字幕时间")
        self.retry_qwen_time_btn.setToolTip("复用本次会话已完整识别的 Qwen 文本及有效对齐片段；输入、模型和参数须与失败任务一致。")
        self.retry_qwen_time_btn.clicked.connect(self._retry_qwen_timing)
        self.retry_qwen_time_btn.setEnabled(False)
        ctrl.addWidget(self.retry_qwen_time_btn)
        ctrl.addWidget(self.run_command_stack)
        execution_layout.addWidget(_SpeechStatusRow(summary, output, commands))

        self.task_feedback_label = QLabel("")
        self.task_feedback_label.setWordWrap(True)
        self.task_feedback_label.setTextFormat(Qt.PlainText)
        self.task_feedback_label.setProperty("muted", True)
        self.task_feedback_label.setMaximumHeight(self.task_feedback_label.fontMetrics().height() * 2 + 8)
        self.task_feedback_label.hide()
        self.empty_add_inputs_button = PrimaryPushButton("添加文件…")
        apply_primary_button_style(self.empty_add_inputs_button)
        self.empty_add_inputs_button.clicked.connect(self._browse_input)
        empty = _SpeechEmptyState("拖入音频或视频文件", self.empty_add_inputs_button, accept_drops=True)
        empty.filesDropped.connect(self._drop_input_paths)
        page = self._build_workspace("task", self.input_card, self.input_content_pane, empty,
                                     self.execution_card, self.btn_toggle_input_pane,
                                     notice=self.task_feedback_label)
        self._set_log_expanded(True)
        self.input_list.model().rowsInserted.connect(self._refresh_run_buttons)
        self.input_list.model().rowsRemoved.connect(self._refresh_run_buttons)
        self._refresh_run_buttons()
        return page

    @staticmethod
    def _transparent_region(name):
        widget = QWidget()
        widget.setObjectName(name)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        return widget, layout

    @staticmethod
    def _pane_heading(text, count):
        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(10, 8, 10, 6)
        title = QLabel(text)
        title.setStyleSheet("font-size: 13px; font-weight: 600;")
        layout.addWidget(title)
        layout.addWidget(count, 1)
        return widget

    def _add_heading_action(self, route, button):
        group = QWidget()
        layout = QHBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(button)
        self._heading_action_pages[route] = group
        self._heading_actions.addWidget(group)

    def _build_workspace(self, route, pane, content, empty, status, toggle, *, notice=None):
        surface = WorkspaceSurface()
        surface.setObjectName("speechTextWorkspaceSurface" if route == "text-task" else "transcriptionWorkspaceSurface")
        layout = QVBoxLayout(surface)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        pane.setMinimumWidth(PANE_MIN_WIDTH)
        pane.setMaximumWidth(PANE_MAX_WIDTH)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)
        splitter.addWidget(pane)
        splitter.addWidget(content)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([PANE_DEFAULT_WIDTH, PANE_DEFAULT_WIDTH * 3])
        surface.set_file_pane(pane)
        body = QStackedWidget()
        body.addWidget(empty)
        body.addWidget(splitter)
        body.setCurrentWidget(empty)
        layout.addWidget(body, 1)
        if notice is not None:
            layout.addWidget(notice)
        layout.addWidget(status)
        drawer = PaneDrawer(surface, accessible_name="文本与视频" if route == "text-task" else "转录文件")
        drawer.hide()
        animation = QPropertyAnimation(drawer, b"pos", self)
        animation.setDuration(170)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        state = dict(surface=surface, pane=pane, content=content, empty=empty, body=body,
                     splitter=splitter, drawer=drawer, animation=animation, toggle=toggle,
                     collapsed=False, open=False, width=PANE_DEFAULT_WIDTH)
        self._pane_states[route] = state
        drawer.closeRequested.connect(lambda: self.close_input_drawer(text_task=route == "text-task"))
        animation.finished.connect(lambda: self._input_drawer_animation_finished(state))
        splitter.splitterMoved.connect(lambda *_: state.update(width=splitter.sizes()[0]))
        surface.installEventFilter(self)
        if route == "task":
            self.input_body_stack = body
            self.input_pane_splitter = splitter
            self.input_drawer = drawer
        else:
            self.text_body_stack = body
            self.text_pane_splitter = splitter
            self.text_input_drawer = drawer
        return surface

    def eventFilter(self, watched, event) -> bool:
        for state in getattr(self, "_pane_states", {}).values():
            if watched is state["surface"] and event.type() == QEvent.Resize:
                self._update_input_pane_mode(state, event.size().width())
            elif (watched is state["content"] and event.type() == QEvent.MouseButtonPress and state["open"]):
                self.close_input_drawer(text_task=state is self._pane_states.get("text-task"))
        if event.type() == QEvent.DynamicPropertyChange and bytes(event.propertyName()) == b"reduceDisclosureMotion":
            if motion_reduced(self):
                for state in self._pane_states.values():
                    animation = state["animation"]
                    if animation.state() == animation.Running:
                        animation.setCurrentTime(animation.totalDuration())
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(True)
        owner = self
        while owner is not None:
            owner.installEventFilter(self)
            owner = owner.parentWidget()
        for state in self._pane_states.values():
            self._update_input_pane_mode(state, state["surface"].width())

    def hideEvent(self, event):
        for shortcut in getattr(self, "_shortcuts", ()):
            shortcut.setEnabled(False)
        for text_task in (False, True):
            self.close_input_drawer(animated=False, text_task=text_task)
        super().hideEvent(event)

    # ------------------------------------------------------------------
    # 键盘：F6 在左列表、右侧内容、状态栏主按钮之间循环，Ctrl+O 添加

    def _build_shortcuts(self):
        bindings = (
            (QKeySequence(Qt.Key_F6), lambda: self.cycle_focus(1)),
            (QKeySequence(Qt.SHIFT + Qt.Key_F6), lambda: self.cycle_focus(-1)),
            (QKeySequence(QKeySequence.Open), self._add_from_shortcut),
        )
        self._shortcuts = []
        for sequence, handler in bindings:
            shortcut = QShortcut(sequence, self)
            # 与翻译页一致：窗口级上下文，只在本页显示时启用；焦点仍在主导航时也能进入本页。
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)

    def _current_task_route(self):
        current = self.subpage_stack.currentWidget()
        return next((route for route in ("task", "text-task")
                     if current is not None and self._subpages.get(route) is current), None)

    def _add_from_shortcut(self):
        # 与页头“添加”按钮同一动作；按钮禁用时快捷键也不生效。
        route = self._current_task_route()
        if route == "task" and self.add_inputs_button.isEnabled():
            self._browse_input()
        elif route == "text-task" and self.add_text_button.isEnabled():
            self._add_text_input()

    def _focus_regions(self):
        route = self._current_task_route()
        state = self._pane_states.get(route)
        if state is None:
            return ()
        if route == "task":
            items, empty_button = self.input_list, self.empty_add_inputs_button
            # 日志收起时右侧只剩提示文字，落到状态栏的日志开关上以便重新展开。
            content = self.log_area if self.log_toggle_button.isChecked() else self.log_toggle_button
            command = self.run_command_stack.currentWidget()
        else:
            items, empty_button = self.text_input_list, self.empty_add_text_button
            content = self.text_view_log_button
            command = self.text_stop_button if self.text_stop_button.isEnabled() else self.text_start_button
        if state["body"].currentWidget() is state["empty"]:
            return (empty_button, command)
        if state["collapsed"] and not state["open"]:
            items = state["toggle"]
        return (items, content, command)

    def cycle_focus(self, step=1):
        regions = [widget for widget in self._focus_regions()
                   if widget is not None and widget.isVisible() and widget.isEnabled()]
        if not regions:
            return
        focused = self.window().focusWidget()
        current = next((index for index, widget in enumerate(regions)
                        if widget is focused or widget.isAncestorOf(focused)), None)
        text_task = self._current_task_route() == "text-task"
        if current is None and self._pane_states["text-task" if text_task else "task"]["drawer"].isAncestorOf(focused):
            current = 0
        target = regions[0 if current is None else (current + step) % len(regions)]
        if target not in (self.input_list, self.text_input_list):
            self.close_input_drawer(text_task=text_task)
        target.setFocus(Qt.TabFocusReason if step > 0 else Qt.BacktabFocusReason)

    def _set_tab_order(self):
        # 页头子页切换 → 页头添加 → 左列表 → 批量条 → 内容头 → 日志 → 状态栏；
        # 另一子页的控件随子页隐藏，Tab 会自动跳过。
        items = self.sub_navigation.items
        chain = [items[route] for route in ("task", "text-task") if route in items]
        names = (
            "add_inputs_button", "add_text_button",
            "empty_add_inputs_button", "input_list", "remove_inputs_button",
            "clear_inputs_button", "btn_toggle_input_pane", "open_input_folder_button",
            "show_all_logs_btn", "clear_log_view_btn", "log_area", "log_toggle_button",
            "output_edit", "output_browse_button", "retry_qwen_time_btn", "start_btn", "stop_btn",
            "empty_add_text_button", "text_input_list", "remove_text_button",
            "btn_toggle_text_input_pane", "text_view_log_button", "text_audio_track_spin",
            "text_output_edit", "text_output_browse_button", "direct_srt_button",
            "text_stop_button", "text_start_button",
        )
        chain += [getattr(self, name) for name in names if hasattr(self, name)]
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    def _update_input_pane_mode(self, state, width):
        collapsed = width < COMPACT_CONTENT_WIDTH
        if collapsed == state["collapsed"]:
            if state["open"]:
                state["drawer"].setGeometry(self._input_drawer_geometry(state))
            return
        pane = state["pane"]
        if collapsed:
            state["collapsed"] = True
            state["surface"].set_file_pane(None)
            state["drawer"].set_pane(pane)
        else:
            focused = pane.isAncestorOf(self.window().focusWidget())
            self.close_input_drawer(animated=False, text_task=state is self._pane_states.get("text-task"))
            state["collapsed"] = False
            state["splitter"].insertWidget(0, pane)
            pane.show()
            state["surface"].layout().activate()
            splitter = state["splitter"]
            splitter.setSizes([state["width"], max(1, splitter.width() - splitter.handleWidth() - state["width"])])
            state["surface"].set_file_pane(pane)
            if focused:
                (self.text_input_list if state is self._pane_states.get("text-task") else self.input_list).setFocus(Qt.OtherFocusReason)
        state["toggle"].setVisible(collapsed)
        if state is self._pane_states.get("task"):
            self._refresh_workspace_body("task", self.input_list.count())

    @staticmethod
    def _input_drawer_geometry(state):
        body = state["body"].geometry()
        width = max(PANE_MIN_WIDTH, min(PANE_DEFAULT_WIDTH, body.width() - 48))
        return QRect(body.x(), body.y(), width, body.height())

    def toggle_input_drawer(self, *, text_task=False):
        state = self._pane_states.get("text-task" if text_task else "task")
        if state and state["open"]:
            self.close_input_drawer(text_task=text_task)
        else:
            self.open_input_drawer(text_task=text_task)

    def open_input_drawer(self, *, text_task=False):
        state = self._pane_states.get("text-task" if text_task else "task")
        if not state or not state["collapsed"] or state["open"]:
            return
        state["open"] = True
        end = self._input_drawer_geometry(state)
        drawer = state["drawer"]
        # Initial focus may establish a current row; that is not a user choice.
        state["opening"] = True
        try:
            drawer.setGeometry(end)
            drawer.show()
            drawer.raise_()
            self._slide_input_drawer(state, QPoint(end.x() - end.width(), end.y()), end.topLeft())
            state["content"].installEventFilter(self)
            (self.text_input_list if text_task else self.input_list).setFocus(Qt.OtherFocusReason)
        finally:
            state["opening"] = False

    def _close_input_drawer_after_selection(self, *, text_task=False):
        state = self._pane_states.get("text-task" if text_task else "task")
        if state is not None and not state.get("opening"):
            self.close_input_drawer(text_task=text_task)

    def close_input_drawer(self, *, animated=True, text_task=False):
        state = self._pane_states.get("text-task" if text_task else "task")
        if not state or not state["open"]:
            return
        state["open"] = False
        state["content"].removeEventFilter(self)
        drawer = state["drawer"]
        if drawer.isAncestorOf(self.window().focusWidget()):
            state["toggle"].setFocus(Qt.OtherFocusReason)
        if animated:
            self._slide_input_drawer(state, drawer.pos(), QPoint(state["body"].x() - drawer.width(), drawer.y()))
        else:
            state["animation"].stop()
            drawer.hide()

    def _slide_input_drawer(self, state, start, end):
        animation = state["animation"]
        animation.stop()
        if motion_reduced(self) or not self.isVisible():
            state["drawer"].move(end)
            self._input_drawer_animation_finished(state)
            return
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.start()

    @staticmethod
    def _input_drawer_animation_finished(state):
        if not state["open"]:
            state["drawer"].hide()

    def _refresh_current_input_header(self):
        item = self.input_list.currentItem()
        path = str(item.data(Qt.UserRole) or "") if item is not None else ""
        data = (item.data(PRESENTATION_ROLE) or {}) if item is not None else {}
        self.current_input_title.setText(Path(path).name if path else "全部文件")
        self.current_input_detail.setText(
            f"{state_label(str(data.get('state') or 'pending'), progress=data.get('progress'))} · {Path(path).parent}" if path else "")
        self.open_input_folder_button.setEnabled(bool(path))

    def _open_current_input_folder(self):
        item = self.input_list.currentItem()
        path = str(item.data(Qt.UserRole) or "") if item is not None else ""
        if path:
            self._open_url(QUrl.fromLocalFile(str(Path(path).parent)))

    def _refresh_current_text_header(self, *_args):
        if not hasattr(self, "current_text_title"):
            return
        item = self.text_input_list.currentItem()
        parts = item.toolTip().splitlines() if item is not None else []
        source = parts[0].removeprefix("文本：") if parts else ""
        media = parts[1].removeprefix("音视频：") if len(parts) > 1 else ""
        self.current_text_title.setText(f"{source} → {Path(media).name}" if media else "全部配对")
        self.current_text_source.setText(source)
        self.current_text_media.setText(media)

    def _refresh_workspace_body(self, route, count):
        state = self._pane_states.get(route)
        if state is None:
            return
        text_logs = route == "task" and not count and self._text_logs_requested
        state["body"].setCurrentWidget(state["splitter"] if count or text_logs else state["empty"])
        state["pane"].setVisible(not text_logs)
        state["surface"].set_file_pane(None if state["collapsed"] or text_logs else state["pane"])
        state["toggle"].setVisible(state["collapsed"] and not text_logs)
        if not count:
            self.close_input_drawer(animated=False, text_task=route == "text-task")

    def _view_text_logs(self):
        # Text jobs share the log buffers, but do not create video-list rows.
        # This explicit view choice keeps that log reachable without fake files.
        self._text_logs_requested = True
        self._switch_subpage("task")
        self._set_log_expanded(True)
        self._refresh_workspace_body("task", self.input_list.count())

    def _set_log_expanded(self, expanded: bool) -> None:
        if not expanded:
            focused = QApplication.focusWidget()
            if focused is not None and (
                focused is self.log_area or self.log_area.isAncestorOf(focused)
            ):
                self.log_toggle_button.setFocus(Qt.OtherFocusReason)
        set_animated_visible(self.log_area, expanded)
        self.log_collapsed_label.setVisible(not expanded)
        self.show_all_logs_btn.setVisible(expanded)
        self.clear_log_view_btn.setVisible(expanded)
        self.log_toggle_button.blockSignals(True)
        self.log_toggle_button.setChecked(expanded)
        self.log_toggle_button.blockSignals(False)
        self.log_toggle_button.setText("日志 ▾" if expanded else "日志 ▸")
        self.log_toggle_button.setAccessibleDescription("运行日志已展开" if expanded else "运行日志已收起")

    def _drop_input_paths(self, paths: list[str]) -> None:
        media = [path for path in paths if Path(path).suffix.lower() in _MEDIA_EXTS and Path(path).is_file()]
        if media:
            self._add_input_paths(media)
        else:
            self._append_log("[提示] 请拖入支持的音视频文件。")

    def _build_settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(PAGE_SECTION_SPACING)
        self.speech_backend_settings = SpeechBackendSettings(self)
        self.speech_backend_settings.changed.connect(self._refresh_speech_visibility)
        layout.addWidget(self.speech_backend_settings)
        self._whisper_basic_settings_group = self._build_basic_settings_group()
        self.speech_backend_settings.set_transcription_settings(self._whisper_basic_settings_group)

        layout.addStretch()
        backend = self.speech_backend_settings
        focus_order = (
            backend.group.toggleButton, backend.engine_combo,
            backend.recognition_group.toggleButton, backend.model_combo,
            backend.model_override_edit, backend.model_override_browse,
            backend.language_combo, backend.context_edit, backend.format_combo,
            backend.advanced_group.toggleButton, backend.window_seconds_spin, backend.window_limit_spin,
            backend.cue_line_spin, backend.cue_chars_spin, backend.cue_pause_spin,
            backend.max_batch_spin, backend.max_tokens_spin,
            self._whisper_basic_settings_group.toggleButton,
            self.model_edit, self.model_browse_btn, self.language_combo,
            self.output_format_combo, self.backend_combo, self.parallel_spin,
            self.translate_check, self.print_progress_check,
            backend.alignment_group.toggleButton, backend.aligner_combo,
            backend.aligner_override_edit, backend.aligner_override_browse,
            backend.audio_track_spin, backend.alignment_language_combo,
            backend.online_timing_combo,
            backend.status_group.toggleButton, backend.component_page_button,
        )
        for before, after in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(before, after)
        self._refresh_speech_visibility()
        return self._scroll_settings_content(page)

    def _build_text_settings_page(self) -> QWidget:
        return self._scroll_settings_content(self.speech_backend_settings.build_text_settings())

    def _build_qwen_settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(PAGE_SECTION_SPACING)
        note = QLabel("使用 CUDA / bfloat16，GPU 任务逐个执行")
        note.setProperty("muted", True)
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addWidget(self.speech_backend_settings.recognition_group)
        layout.addWidget(self.speech_backend_settings.advanced_group)
        layout.addStretch()
        return self._scroll_settings_content(page)

    def _speech_selection(self) -> tuple[str, str, str]:
        settings = self.serialize_speech_settings()
        task = str(settings.get("task_type") or "transcribe")
        engine = str(settings.get("selected_engine") or "whisper_cpp")
        alignments = settings.get("alignment_by_engine", {})
        aligner = str(alignments.get(engine, "none")) if isinstance(alignments, dict) else "none"
        return task, engine, aligner

    def _speech_accepts_dynamic_inputs(self) -> bool:
        if self._transcription_session_active:
            if self._speech_snapshot is None:
                return True
            settings = self._speech_snapshot.get("settings")
            return isinstance(settings, dict) and settings.get("task_type") == "transcribe"
        return self._speech_selection()[0] == "transcribe"

    def _refresh_speech_visibility(self, *_args) -> None:
        widget = getattr(self, "speech_backend_settings", None)
        if widget is None:
            return
        if hasattr(self, "output_format_combo"):
            external_align = self.serialize_speech_settings()["alignment_by_engine"]["whisper_cpp"] != "none"
            self.output_format_combo.setEnabled(True)
            self.output_format_combo.setToolTip(
                "外部对齐只接受 SRT；切换对齐前请把 Whisper 输出格式设为 SRT。"
                if external_align
                else ""
            )
        self._refresh_task_configuration()

    def serialize_speech_settings(self) -> dict:
        widget = getattr(self, "speech_backend_settings", None)
        if widget is None:
            return normalize_speech_settings(None)
        return widget.serialize_settings()

    def apply_speech_settings(self, data: dict) -> None:
        widget = getattr(self, "speech_backend_settings", None)
        if widget is not None:
            widget.apply_settings(data)
            self._refresh_speech_visibility()

    def _resolve_speech_ffmpeg_path(self) -> str:
        from subforge_app.components import configured_component_resolver

        resolution = configured_component_resolver().resolve("ffmpeg")
        if not resolution.available:
            raise ValueError("FFmpeg 组件不可用，请先在组件管理中准备 FFmpeg")
        ffmpeg = next(
            (path for path in resolution.files if path.name.casefold() == "ffmpeg.exe"),
            None,
        )
        if ffmpeg is None or not ffmpeg.is_file():
            raise ValueError("FFmpeg 组件缺少 ffmpeg.exe")
        return str(ffmpeg.resolve())

    def _freeze_session_snapshots(self, inputs_snapshot: dict | None = None) -> None:
        """Freeze both legacy and speech preferences at the producer boundary."""

        legacy = self.serialize_settings()
        speech = self.serialize_speech_settings()
        task, engine, aligner = self._speech_selection()
        text_inputs = (inputs_snapshot or {}).get("text_inputs")
        if text_inputs:
            speech["task_type"] = "align"
            speech["alignment_by_engine"][engine] = "qwen3_forced_aligner"
            task, aligner = "align", "qwen3_forced_aligner"
            legacy["output"] = self.text_output_edit.text().strip()
        self._settings_snapshot = deepcopy(legacy)
        self._session_auto_translate_snapshot = bool(
            legacy.get("auto_translate_results", True)
        )
        if task == "transcribe" and engine == "whisper_cpp" and aligner == "none":
            # The existing Whisper path remains responsible for its own model,
            # FFmpeg resolution, formats, and automation behavior.
            self._speech_snapshot = None
            return
        inputs = (
            deepcopy(inputs_snapshot)
            if isinstance(inputs_snapshot, dict)
            else self.speech_backend_settings.snapshot_inputs()
        )
        needs_speech_worker = task == "align" or engine == "qwen3_asr" or aligner != "none"
        ffmpeg_path = self._resolve_speech_ffmpeg_path() if needs_speech_worker else ""
        self._speech_snapshot = {
            "settings": deepcopy(speech),
            "inputs": deepcopy(inputs),
            "ffmpeg_path": ffmpeg_path,
            "output_format": "srt" if text_inputs else self.speech_backend_settings.effective_output_format(),
            "auto_translate_results": bool(legacy.get("auto_translate_results", True)),
        }
        self._session_auto_translate_snapshot = self._speech_snapshot["auto_translate_results"]

    def _validate_speech_start(self, inputs: list[str]) -> dict:
        task, engine, aligner = self._speech_selection()
        if engine not in ("whisper_cpp", "qwen3_asr"):
            raise ValueError(f"后端不可用：{engine}；请主动选择已安装的后端")
        if task == "align" and aligner == "none":
            raise ValueError("已有文本对齐任务必须选择一个对齐器")
        if task == "align" and len(inputs) != 1:
            raise ValueError("已有文本对齐只接受一个明确配对的音视频文件")
        if task == "transcribe" and engine == "whisper_cpp" and aligner != "none":
            if self.output_format_combo.currentText().strip().lower() != "srt":
                raise ValueError("Whisper 外部对齐只支持原始 SRT 输出，请先选择 SRT")
        if aligner == "qwen3_forced_aligner" and (
            task == "align" or (task == "transcribe" and engine == "whisper_cpp")
        ):
            aligner_settings = self.serialize_speech_settings()["qwen3_forced_aligner"]
            qwen_language(aligner_settings.get("language"), required=True)
        if engine == "qwen3_asr" and aligner == "qwen3_forced_aligner":
            language = self.serialize_speech_settings()["qwen3_asr"].get("language")
            if language:
                qwen_language(language, required=True)
        inputs_snapshot = self.speech_backend_settings.snapshot_inputs()
        if task == "align" and not (
            inputs_snapshot.get("text", "").strip() or inputs_snapshot.get("source_cues")
        ):
            raise ValueError("已有文本对齐需要明确选择 SRT/TXT、粘贴全文或取当前预览原文")
        format_value = (
            self.output_format_combo.currentText().strip().lower()
            if engine == "whisper_cpp" and task == "transcribe"
            else self.speech_backend_settings.effective_output_format()
        )
        supported = output_formats(engine, aligner, task)
        if format_value not in supported:
            raise ValueError(f"当前组合不支持输出格式：{format_value or '(未选择)'}")
        return inputs_snapshot

    def _build_advanced_page(self) -> QWidget:
        """只搭滚动容器和抬头；五组参数与收尾行由 `_build_advanced_chunk` 追加。

        `setWidget` 提前到这里、趁 content 还空的时候做：留到最后做的话，五组
        参数的 polish 会全挤在同一步里，正是要拆掉的那种阻塞。
        """
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        page_layout.addWidget(scroll)

        content = QWidget()
        self._advanced_layout = QVBoxLayout(content)
        self._advanced_layout.setContentsMargins(0, 0, 0, 12)
        self._advanced_layout.setSpacing(8)
        advanced_note = QLabel(
            "高级参数会随“保存设置”、“全部转录”或“转录选中”写入系统配置。"
            "不建议在不了解影响时修改诊断与输出类开关。"
        )
        # 设置页 800 宽时整句放不下；子页滚动区不横向滚动，不换行就被裁掉。
        advanced_note.setWordWrap(True)
        self._advanced_layout.addWidget(advanced_note)
        scroll.setWidget(content)
        return page

    def _build_advanced_chunk(self, chunk: str) -> None:
        """往「高级参数」页里追加一块，顺序即版面顺序，见 :data:`ADVANCED_CHUNKS`。"""
        if chunk != "tail":
            self._advanced_layout.addWidget(
                getattr(self, f"_build_advanced_{chunk}_group")()
            )
            return
        reset_row = QHBoxLayout()
        self.advanced_reset_btn = PushButton("恢复高级参数默认值")
        self.advanced_reset_btn.setToolTip("恢复后请保存设置或进行转录以写入配置。")
        self.advanced_reset_btn.clicked.connect(self._restore_advanced_defaults)
        reset_row.addWidget(self.advanced_reset_btn)
        reset_row.addStretch()
        self._advanced_layout.addLayout(reset_row)
        self._advanced_layout.addStretch()

    def _build_advanced_vad_group(self) -> FormSettingSection:
        group = FormSettingSection("VAD 分段")
        form = QFormLayout(group.body)
        form.setSpacing(6)
        self._add_advanced_int(form, self._advanced_vad_widgets, "min_speech_duration_ms",
                               "最短语音段:", 0, 3_600_000, "短于此时长的语音段将被丢弃（毫秒）。")
        self._add_advanced_int(form, self._advanced_vad_widgets, "min_silence_duration_ms",
                               "最短静音:", 0, 3_600_000, "达到此时长的静音将切分语音段（毫秒）。")
        self._add_advanced_float(form, self._advanced_vad_widgets, "max_speech_duration_s",
                                  "最长语音段:", 0.0, 1_000_000.0, 2,
                                  "超过此时长时强制切分（秒）。")
        self._add_advanced_int(form, self._advanced_vad_widgets, "speech_pad_ms",
                               "语音填充:", 0, 60_000, "每个语音段前后的扩展时长（毫秒）。")
        self._add_advanced_float(form, self._advanced_vad_widgets, "samples_overlap",
                                 "片段重叠（秒）:", 0.0, 1.0, 2,
                                 "相邻 VAD 片段的音频重叠时长；0.10 表示 100 毫秒。")
        return group

    def _build_advanced_compute_group(self) -> FormSettingSection:
        group = FormSettingSection("计算与分段")
        form = QFormLayout(group.body)
        form.setSpacing(6)
        for key, label, minimum, maximum, tip in (
            ("threads", "计算线程:", 1, 1_024, "whisper-cli 计算线程数。"),
            ("processors", "处理器数:", 1, 1_024, "whisper-cli 并行处理器数。"),
            ("offset_t", "时间偏移:", 0, 2_147_483_647, "从指定毫秒位置开始处理音频。"),
            ("offset_n", "段索引偏移:", 0, 2_147_483_647, "输出字幕的起始段索引偏移。"),
            ("duration", "处理时长:", 0, 2_147_483_647, "要处理的音频时长（毫秒），0 表示全部。"),
            ("max_context", "最大上下文:", -1, 100_000, "保留的文本上下文 token 数，-1 表示不限制。"),
            ("max_len", "最大段长:", 0, 100_000, "单个字幕段的最大字符数，0 表示不限制。"),
        ):
            self._add_advanced_int(form, self._advanced_cli_widgets, key, label, minimum, maximum, tip)
        self._add_advanced_checkbox(form, self._advanced_cli_widgets, "split_on_word", "按词切分",
                                    "按词而非 token 切分字幕段。")
        self._add_advanced_checkbox(form, self._advanced_cli_widgets, "no_gpu", "禁用 GPU",
                                    "仅使用 CPU 进行转录。")
        return group

    def _build_advanced_decode_group(self) -> FormSettingSection:
        group = FormSettingSection("解码")
        form = QFormLayout(group.body)
        form.setSpacing(6)
        for key, label, minimum, maximum, tip in (
            ("best_of", "最佳候选数:", 1, 1_000, "解码时保留的最佳候选数。"),
            ("beam_size", "束搜索宽度:", 1, 1_000, "Beam search 的宽度。"),
            ("audio_ctx", "音频上下文:", 0, 100_000, "音频上下文大小，0 表示全部。"),
        ):
            self._add_advanced_int(form, self._advanced_cli_widgets, key, label, minimum, maximum, tip)
        for key, label, minimum, maximum, decimals, tip in (
            ("word_thold", "词时间戳阈值:", 0.0, 1.0, 2, "词时间戳概率阈值。"),
            ("entropy_thold", "熵阈值:", -1_000.0, 1_000.0, 2, "解码失败的熵阈值。"),
            ("logprob_thold", "对数概率阈值:", -1_000.0, 1_000.0, 2, "解码失败的对数概率阈值。"),
            ("no_speech_thold", "无语音阈值:", 0.0, 1.0, 2, "判定无语音的阈值。"),
            ("temperature", "采样温度:", 0.0, 1.0, 2, "采样温度，范围 0 至 1。"),
            ("temperature_inc", "温度增量:", 0.0, 1.0, 2, "温度回退增量，范围 0 至 1。"),
            ("grammar_penalty", "语法惩罚:", 0.0, 1_000_000.0, 2, "非语法 token 的 logits 缩放值。"),
        ):
            self._add_advanced_float(form, self._advanced_cli_widgets, key, label, minimum, maximum, decimals, tip)
        return group

    def _build_advanced_behavior_group(self) -> QWidget:
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        behavior_group = FormSettingSection("识别与输出")
        behavior_form = QFormLayout(behavior_group.body)
        diagnostic_group = FormSettingSection("日志与诊断")
        diagnostic_form = QFormLayout(diagnostic_group.body)
        layout.addWidget(behavior_group)
        layout.addWidget(diagnostic_group)
        diagnostic_keys = {
            "debug_mode", "no_prints", "print_special", "print_colors",
            "print_confidence", "log_score",
        }
        for key, label, tip in (
            ("debug_mode", "调试模式", "输出 log_mel 等调试数据。"),
            ("diarize", "双声道说话人区分", "按立体声左右声道区分两名说话人。"),
            ("tinydiarize", "启用 tinydiarize", "需要兼容的 tdrz 模型。"),
            ("no_fallback", "禁用温度回退", "解码失败时不尝试提高温度。"),
            ("output_words", "输出 karaoke 脚本", "会额外生成 karaoke 相关输出。"),
            ("no_prints", "精简日志", "仅保留转录结果，隐藏常规运行信息。"),
            ("print_special", "打印特殊 token", "在日志中打印特殊 token。"),
            ("print_colors", "彩色日志", "在日志中使用 ANSI 颜色。"),
            ("print_confidence", "显示识别置信度", "在日志中显示识别结果的置信度。"),
            ("no_timestamps", "不输出时间戳", "会生成不含时间戳的文本，不适用于常规字幕。"),
            ("detect_language", "仅检测语言后退出", "不会生成常规字幕文件。"),
            ("log_score", "记录解码分数", "在日志中记录 token 的最佳解码分数。"),
            ("flash_attn", "启用 Flash Attention", "启用注意力计算加速；未勾选时使用转录工具的默认设置。"),
            ("suppress_nst", "抑制非语音 token", "抑制非语音 token。"),
        ):
            form = diagnostic_form if key in diagnostic_keys else behavior_form
            self._add_advanced_checkbox(form, self._advanced_cli_widgets, key, label, tip)
        return holder

    def _build_advanced_text_group(self) -> FormSettingSection:
        group = FormSettingSection("提示、路径与语法")
        form = QFormLayout(group.body)
        form.setSpacing(6)
        for key, label, placeholder, tip in (
            ("font_path", "Karaoke 字体:", "等宽字体路径", "生成 karaoke 脚本时使用的等宽字体路径。"),
            ("prompt", "初始提示:", "用于引导识别的文本", "提供词汇、背景或示例以辅助识别；长度上限为模型文本上下文的一半。"),
            ("ov_e_device", "OpenVINO 设备:", "CPU", "OpenVINO 编码推理设备名称。"),
            ("dtw", "DTW 模型:", "token 级时间戳模型名", "启用 token 级时间戳计算。"),
            ("suppress_regex", "抑制正则:", "匹配需抑制 token 的正则", "匹配到的 token 会被抑制。"),
            ("grammar", "GBNF 语法:", "语法文本或路径", "用于引导解码的 GBNF 语法。"),
            ("grammar_rule", "顶层规则:", "默认顶层规则名", "GBNF 的顶层规则名。"),
        ):
            self._add_advanced_text(form, self._advanced_cli_widgets, key, label, placeholder, tip)
        return group

    def _add_advanced_int(self, form: QFormLayout, widgets: dict[str, QWidget], key: str,
                          label: str, minimum: int, maximum: int, tip: str) -> None:
        widget = SpinBox()
        widget.setRange(minimum, maximum)
        widget.setValue(self._advanced_default(widgets, key))
        widget.setToolTip(tip)
        form.addRow(self._advanced_field_label(label, key), widget)
        widgets[key] = widget

    def _add_advanced_float(self, form: QFormLayout, widgets: dict[str, QWidget], key: str,
                            label: str, minimum: float, maximum: float, decimals: int, tip: str) -> None:
        widget = DoubleSpinBox()
        widget.setRange(minimum, maximum)
        widget.setDecimals(decimals)
        widget.setSingleStep(10 ** -decimals)
        widget.setValue(self._advanced_default(widgets, key))
        widget.setToolTip(tip)
        form.addRow(self._advanced_field_label(label, key), widget)
        widgets[key] = widget

    def _add_advanced_checkbox(self, form: QFormLayout, widgets: dict[str, QWidget], key: str,
                               label: str, tip: str) -> None:
        widget = CheckBox(label)
        widget.setChecked(self._advanced_default(widgets, key))
        widget.setToolTip(tip)
        form.addRow("", widget)
        widgets[key] = widget

    def _add_advanced_text(self, form: QFormLayout, widgets: dict[str, QWidget], key: str,
                           label: str, placeholder: str, tip: str) -> None:
        widget = LineEdit()
        widget.setPlaceholderText(placeholder)
        widget.setText(self._advanced_default(widgets, key))
        widget.setToolTip(tip)
        form.addRow(self._advanced_field_label(label, key), widget)
        widgets[key] = widget

    def _advanced_default(self, widgets: dict[str, QWidget], key: str):
        defaults = _ADVANCED_VAD_DEFAULTS if widgets is self._advanced_vad_widgets else _ADVANCED_CLI_DEFAULTS
        return defaults[key]

    @staticmethod
    def _advanced_field_label(label: str, key: str) -> str:
        return f"{label.rstrip(':')}:"

    def _build_quality_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_quality_group())
        layout.addStretch()
        return self._scroll_settings_content(page)

    def _build_auto_import_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_auto_import_group())
        layout.addStretch()
        return self._scroll_settings_content(page)

    @staticmethod
    def _scroll_settings_content(content: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content.layout().setContentsMargins(0, 0, 12, 12)
        scroll.setWidget(content)
        return scroll

    def _build_basic_settings_group(self) -> FormSettingSection:
        group = FormSettingSection("Whisper 识别与输出", collapsible=True)
        form = SettingForm(group.body)

        model_row = QHBoxLayout()
        self.model_edit = LineEdit()
        self.model_edit.setPlaceholderText(
            "模型文件或已安装模型名；留空自动选择"
        )
        self.model_browse_btn = PushButton("选择模型文件")
        self.model_browse_btn.clicked.connect(self._browse_model)
        model_row.addWidget(self.model_edit, 1)
        model_row.addWidget(self.model_browse_btn)
        model_row.setContentsMargins(0, 0, 0, 0)
        form.addRow("识别模型", _wrap(model_row))

        self.language_combo = EditableComboBox()
        self.language_combo.addItems(_LANGUAGE_CODES)
        self.language_combo.setCurrentText("auto")
        self.language_combo.setToolTip("Whisper 语言代码；auto 表示自动检测")
        self.language_combo.setMaximumWidth(360)
        form.addRow("识别语言", self.language_combo)

        self.output_format_combo = ComboBox()
        self.output_format_combo.addItems(_OUTPUT_FORMATS)
        self.output_format_combo.setCurrentText("srt")
        self.output_format_combo.currentTextChanged.connect(self._refresh_quality_enabled)
        self.output_format_combo.setMaximumWidth(360)
        form.addRow("输出格式", self.output_format_combo)

        self.backend_combo = ComboBox()
        self.backend_combo.addItems(["auto", "cuda", "cpu"])
        self.backend_combo.setCurrentText("auto")
        self.backend_combo.setToolTip("auto=优先 GPU(whisper-cuda 组件)，失败回退 CPU；cuda=优先 GPU；cpu=仅 CPU")
        self.backend_combo.setMaximumWidth(360)
        form.addRow("计算设备", self.backend_combo, "auto 优先 GPU，失败时回退 CPU")

        self.translate_check = CheckBox("翻译为英文")
        self.print_progress_check = CheckBox("显示转录进度")
        self.print_progress_check.setChecked(True)
        self.parallel_spin = SpinBox()
        self.parallel_spin.setRange(1, 16)
        self.parallel_spin.setValue(2)
        self.parallel_spin.setFixedWidth(160)
        self.parallel_spin.setToolTip("同时转录的文件数；按设备可用显存与内存调整。")
        form.addRow("并行任务", self.parallel_spin)
        form.addRow("英文转写", self.translate_check)
        form.addRow("进度显示", self.print_progress_check)
        self.model_edit.textChanged.connect(self._refresh_task_configuration)
        self.language_combo.currentTextChanged.connect(self._refresh_task_configuration)
        self.output_format_combo.currentTextChanged.connect(self._refresh_task_configuration)
        self.parallel_spin.valueChanged.connect(self._refresh_task_configuration)
        return group

    def _build_quality_group(self) -> FormSettingSection:
        group = FormSettingSection("质量处理")
        form = QFormLayout(group.body)
        form.setSpacing(6)

        vad_row = QHBoxLayout()
        vad_row.setSpacing(8)
        self.vad_enabled_check = CheckBox("启用 VAD")
        self.vad_enabled_check.setChecked(True)
        self.vad_enabled_check.toggled.connect(self._refresh_quality_enabled)
        vad_row.addWidget(self.vad_enabled_check)
        vad_row.addWidget(QLabel("阈值:"))
        self.vad_threshold_spin = DoubleSpinBox()
        self.vad_threshold_spin.setRange(0.0, 1.0)
        self.vad_threshold_spin.setDecimals(2)
        self.vad_threshold_spin.setSingleStep(0.01)
        self.vad_threshold_spin.setValue(_WT_DEFAULT_VAD["threshold"])
        vad_row.addWidget(self.vad_threshold_spin)
        vad_row.addStretch()
        form.addRow("VAD:", _wrap(vad_row))

        vad_model_row = QHBoxLayout()
        self.vad_model_edit = LineEdit()
        self.vad_model_edit.setPlaceholderText("Silero 模型；留空自动探测")
        self.vad_model_browse_btn = PushButton("浏览...")
        self.vad_model_browse_btn.clicked.connect(self._browse_vad_model)
        vad_model_row.addWidget(self.vad_model_edit, 1)
        vad_model_row.addWidget(self.vad_model_browse_btn)
        form.addRow("VAD 模型:", _wrap(vad_model_row))

        repair_row = QHBoxLayout()
        repair_row.setSpacing(8)
        self.repair_enabled_check = CheckBox("启用 SRT 时间戳修复")
        self.repair_enabled_check.setChecked(True)
        self.repair_enabled_check.toggled.connect(self._refresh_quality_enabled)
        repair_row.addWidget(self.repair_enabled_check)
        repair_row.addWidget(QLabel("最小时长:"))
        self.repair_min_duration_spin = SpinBox()
        self.repair_min_duration_spin.setRange(1, 60000)
        self.repair_min_duration_spin.setValue(800)
        self.repair_min_duration_spin.setSuffix(" ms")
        repair_row.addWidget(self.repair_min_duration_spin)
        repair_row.addWidget(QLabel("最大比例:"))
        self.repair_ratio_spin = DoubleSpinBox()
        self.repair_ratio_spin.setRange(1.0, 100.0)
        self.repair_ratio_spin.setDecimals(1)
        self.repair_ratio_spin.setSingleStep(0.1)
        self.repair_ratio_spin.setValue(2.0)
        repair_row.addWidget(self.repair_ratio_spin)
        repair_row.addStretch()
        form.addRow("时间戳:", _wrap(repair_row))

        postprocess_layout = QVBoxLayout()
        postprocess_layout.setSpacing(6)
        self.punctuation_filter_check = CheckBox(
            "删除仅含标点的字幕"
        )
        self.punctuation_filter_check.setChecked(True)
        self.punctuation_filter_check.setToolTip(
            "删除只有一行标点符号的字幕，并重新编号；仅适用于 SRT。"
        )
        postprocess_layout.addWidget(self.punctuation_filter_check)
        self.remove_trailing_period_check = CheckBox(
            "删除字幕句末句号"
        )
        self.remove_trailing_period_check.setChecked(True)
        self.remove_trailing_period_check.setToolTip(
            "删除每条字幕末尾的单个「。」或「.」，保留其他标点；仅适用于 SRT。"
        )
        postprocess_layout.addWidget(self.remove_trailing_period_check)
        form.addRow("SRT 文本:", _wrap(postprocess_layout))
        return group

    def _build_auto_import_group(self) -> FormSettingSection:
        group = FormSettingSection("自动化设置")
        vbox = QVBoxLayout(group.body)
        vbox.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.auto_import_edit = LineEdit()
        self.auto_import_edit.setPlaceholderText("音视频文件夹（不含 SRT）")
        self.auto_import_browse_btn = PushButton("浏览...")
        self.auto_import_browse_btn.clicked.connect(self._browse_monitor_folder)
        row1.addWidget(self.auto_import_edit, 1)
        row1.addWidget(self.auto_import_browse_btn)
        vbox.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QLabel("触发模式:"))
        self.auto_trigger_combo = ComboBox()
        self.auto_trigger_combo.addItems(_MONITOR_TRIGGER_MODES)
        self.auto_trigger_combo.setCurrentIndex(2)
        self.auto_trigger_combo.currentIndexChanged.connect(self._on_trigger_mode_changed)
        row2.addWidget(self.auto_trigger_combo)
        row2.addWidget(QLabel("间隔:"))
        self.auto_interval_spin = SpinBox()
        self.auto_interval_spin.setRange(5, 3600)
        self.auto_interval_spin.setValue(_DEFAULT_SCAN_INTERVAL)
        self.auto_interval_spin.setSuffix(" s")
        row2.addWidget(self.auto_interval_spin)
        row2.addStretch()
        self.auto_monitor_btn = PrimaryPushButton("开启监听")
        apply_primary_button_style(self.auto_monitor_btn)
        self.auto_monitor_btn.clicked.connect(self._toggle_monitor)
        row2.addWidget(self.auto_monitor_btn)
        vbox.addLayout(row2)

        self.auto_status_label = QLabel("监听未启动")
        self.auto_status_label.setProperty("muted", True)
        vbox.addWidget(self.auto_status_label)

        self.auto_translate_results_check = CheckBox("转录完成后自动导入批量队列并翻译")
        self.auto_translate_results_check.setChecked(True)
        vbox.addWidget(self.auto_translate_results_check)
        duplicate_warning_row = QHBoxLayout()
        self.duplicate_warning_check = CheckBox("检查连续重复字幕并暂停自动导入")
        self.duplicate_warning_check.setChecked(True)
        duplicate_warning_row.addWidget(self.duplicate_warning_check)
        duplicate_warning_row.addWidget(QLabel("重复阈值:"))
        self.duplicate_warning_threshold_spin = SpinBox()
        self.duplicate_warning_threshold_spin.setRange(1, 1000)
        self.duplicate_warning_threshold_spin.setValue(10)
        self.duplicate_warning_threshold_spin.setSuffix(" 条")
        duplicate_warning_row.addWidget(self.duplicate_warning_threshold_spin)
        duplicate_warning_row.addStretch()
        vbox.addLayout(duplicate_warning_row)
        self.duplicate_warning_check.toggled.connect(
            self.duplicate_warning_threshold_spin.setEnabled
        )
        duplicate_hint = QLabel(
            "连续重复超过阈值时暂停该文件自动导入"
        )
        self.duplicate_warning_threshold_spin.setToolTip(
            "连续相同文本超过阈值时保留输出文件并暂停该文件的自动导入；"
            "例如设为 10 时，连续 11 条或更多相同字幕会触发警告。"
        )
        duplicate_hint.setWordWrap(True)
        duplicate_hint.setProperty("muted", True)
        vbox.addWidget(duplicate_hint)
        self.auto_translate_results_check.setToolTip(
            "自动翻译并发沿用翻译设置；当前批次保持原数量，修改将在下一批生效。"
        )
        return group

    def _browse_input(self) -> None:
        paths, _ = FileDialog.getOpenFileNames(self, "选择音频/视频文件", "", _AUDIO_FILTER)
        self._add_input_paths(paths)

    def _busy_input_paths(self) -> set[str]:
        """Inputs a live process or the pending queue still owns.

        Derived from ``_jobs``/``_pending_inputs`` rather than ``_job_views``:
        the latter is a display cache that ``_append_log`` populates via
        ``setdefault``, so a logged line for an unknown path would mint a
        ``queued`` entry and lock the queue against removal for good.
        """
        busy = {
            _input_key(str(job.get("input") or ""))
            for job in self._jobs.values()
        }
        busy |= {_input_key(path) for path in self._pending_inputs if path}
        busy |= {
            _input_key(str(item.get("input") or ""))
            for item in self._pending_speech_alignments
            if item.get("input")
        }
        busy.discard(_input_key(""))
        return busy

    def _refresh_run_buttons(self) -> None:
        """Show the selection scope at rest and a reversible stop while busy."""
        if not hasattr(self, "run_command_stack"):
            return
        busy = bool(self._jobs or self._pending_inputs or self._pending_speech_alignments or self._speech_releasing)
        selected = len(self.input_list.selectedItems())
        total = self.input_list.count()
        speech_task = self.serialize_speech_settings().get("task_type", "transcribe")
        verb = "对齐" if speech_task == "align" else "转录"
        # 先记下焦点：禁用当前按钮时 Qt 会把焦点移到下一个控件，之后再查就丢了。
        previous = self.run_command_stack.currentWidget()
        had_focus = previous is not None and previous.hasFocus()
        self.start_btn.setText(
            f"{verb}选中 {selected} 个文件" if selected else
            f"{verb}全部 {total} 个文件" if total else f"添加文件后{verb}"
        )
        self.start_btn.setEnabled(not busy and total > 0)
        if hasattr(self, "retry_qwen_time_btn"):
            candidates = [str(item.data(Qt.UserRole) or "") for item in self.input_list.selectedItems()]
            self.retry_qwen_time_btn.setEnabled(
                not busy and bool(candidates) and all(_input_key(path) in self._qwen_retry_sources for path in candidates)
                and self._speech_selection()[1] == "qwen3_asr"
                and self._speech_selection()[2] == "qwen3_forced_aligner"
                and not self._transcription_session_active
            )
        self.stop_btn.setEnabled(busy)
        command = self.stop_btn if busy else self.start_btn
        self.run_command_stack.setCurrentWidget(command)
        if previous is not command and had_focus:
            command.setFocus(Qt.OtherFocusReason)
        self.input_count_label.setText(
            f"{total} 个文件 · 已选 {selected} 个" if selected else
            f"{total} 个文件" if total else "尚未添加文件"
        )
        set_animated_visible(self.input_batch_bar, selected > 0)
        self.clear_inputs_button.setEnabled(total > 0)
        self._refresh_workspace_body("task", total)
        self.btn_toggle_input_pane.setText(f"文件（{total}）")
        self._refresh_current_input_header()
        self._refresh_text_commands()
        self._refresh_task_summary()

    def _refresh_task_summary(self) -> None:
        states = [self._job_views.get(os.path.abspath(str(self.input_list.item(i).data(Qt.UserRole) or "")), {})
                  .get("state", "pending") for i in range(self.input_list.count())]
        parts = [f"转录中 {states.count('running')}", f"已完成 {states.count('done')}"]
        if states.count("failed"):
            parts.append(f"失败 {states.count('failed')}")
        if states.count("stopped"):
            parts.append(f"已停止 {states.count('stopped')}")
        self.task_summary_label.setText(" · ".join(parts) if states
                                        else "尚未添加文件")
        self.task_progress_bar.setVisible(bool(self._total_count))
        if self._total_count:
            self.task_progress_bar.setValue(min(100, self._finished_count * 100 // self._total_count))

    def _refresh_task_configuration(self) -> None:
        if not hasattr(self, "parallel_spin"):
            return
        language = self.language_combo.currentText()
        language = "自动识别语言" if language == "auto" else language
        model = Path(self.model_edit.text().strip()).name or "自动选择模型"
        self.task_configuration_label.setText(
            f"{self.output_format_combo.currentText().upper()} · {language} · 并行 {self.parallel_spin.value()}"
        )
        self.task_configuration_label.setToolTip(f"模型：{model}；参数可在设置中调整。")
        task, engine, aligner = self._speech_selection()
        if engine == "qwen3_asr":
            settings = self.serialize_speech_settings()["qwen3_asr"]
            summary = f"Qwen ASR · {settings['model_id']} · {settings['output_format'].upper()}"
            if aligner == "qwen3_forced_aligner":
                summary += " · Qwen 生成时间"
            self.task_configuration_label.setText(summary)

    def _start_scope(self) -> None:
        self.task_feedback_label.hide()
        if self.input_list.selectedItems():
            self._start_selected()
        else:
            self._start()

    def _remove_selected_inputs(self) -> None:
        selected = self.input_list.selectedItems()
        if not selected:
            # 显示全部 drops the selection, so an empty one is a normal state
            # to click 删除 from; staying silent just looks broken.
            self._append_log("[提示] 请先在列表中选择要移除的文件。")
            return
        busy_paths = self._busy_input_paths()
        if any(
            _input_key(str(item.data(Qt.UserRole) or "")) in busy_paths
            for item in selected
        ):
            self._append_log("[提示] 转录任务处理中，暂不能移除排队中或转录中的文件。")
            return
        # Qt advances the current row on every ``takeItem``, and each of those
        # emits ``currentItemChanged`` -- a full log re-render per removed row,
        # for tasks being deleted in this very loop. Resolve the scope once,
        # after the list has settled, instead.
        self.input_list.blockSignals(True)
        try:
            for item in selected:
                path = item.data(Qt.UserRole)
                self.input_list.takeItem(self.input_list.row(item))
                if path:
                    self._job_views.pop(os.path.abspath(path), None)
        finally:
            self.input_list.blockSignals(False)
        self._resync_log_scope()
        self._refresh_run_buttons()

    def _resync_log_scope(self) -> None:
        """Re-align scope and row highlight after rows were removed.

        Removal runs with the list's signals blocked, so ``currentItemChanged``
        never fires; this is the only thing that resolves the scope afterwards.
        Keyed on the surviving rows rather than ``_job_views`` membership -- a
        file that was queued but never started has no view entry at all.
        """
        if not self._log_scope:
            return
        for row in range(self.input_list.count()):
            item = self.input_list.item(row)
            if os.path.abspath(str(item.data(Qt.UserRole) or "")) == self._log_scope:
                self.input_list.blockSignals(True)
                try:
                    self.input_list.setCurrentItem(item)
                    item.setSelected(True)
                finally:
                    self.input_list.blockSignals(False)
                return
        self._show_all_logs()

    def _clear_inputs(self) -> None:
        self._text_logs_requested = False
        # Refusing outright while anything runs made 清空 useless in exactly the
        # session that needs it -- a watched folder that has already piled up
        # hundreds of finished rows, each holding its own log buffer. Drop what
        # nothing owns and keep the rest.
        busy_paths = self._busy_input_paths()
        removed = 0
        kept = 0
        # Removals emit currentItemChanged per row, each a full log re-render
        # of a view being deleted; resolve the scope once, afterwards.
        self.input_list.blockSignals(True)
        try:
            for row in range(self.input_list.count() - 1, -1, -1):
                item = self.input_list.item(row)
                path = os.path.abspath(str(item.data(Qt.UserRole) or ""))
                if _input_key(path) in busy_paths:
                    kept += 1
                    continue
                self.input_list.takeItem(row)
                self._job_views.pop(path, None)
                removed += 1
        finally:
            self.input_list.blockSignals(False)
        if kept:
            self._append_log(
                f"[提示] 已移除 {removed} 个文件；{kept} 个排队中/转录中的文件已保留。"
            )
        self._resync_log_scope()
        self._refresh_run_buttons()

    def _browse_output(self) -> None:
        cur = self.output_edit.text().strip() or ""
        path = FileDialog.getExistingDirectory(
            self, "选择输出目录", cur or str(_PROJECT_ROOT)
        )
        if path:
            self.output_edit.setText(path)

    def _browse_model(self) -> None:
        cur = self.model_edit.text().strip() or str(_PROJECT_ROOT)
        path, _ = FileDialog.getOpenFileName(
            self, "选择 Whisper 模型", cur, "Whisper 模型 (*.bin *.gguf);;所有文件 (*)"
        )
        if path:
            self.model_edit.setText(path)

    def _browse_vad_model(self) -> None:
        cur = self.vad_model_edit.text().strip() or str(_PROJECT_ROOT)
        path, _ = FileDialog.getOpenFileName(
            self, "选择 VAD 模型", cur, "VAD 模型 (*.bin *.gguf);;所有文件 (*)"
        )
        if path:
            self.vad_model_edit.setText(path)

    def _browse_monitor_folder(self) -> None:
        cur = self.auto_import_edit.text().strip() or ""
        path = FileDialog.getExistingDirectory(
            self, "选择监听文件夹", cur or str(_PROJECT_ROOT)
        )
        if path:
            self.auto_import_edit.setText(path)

    def _on_trigger_mode_changed(self, index: int) -> None:
        self.auto_interval_spin.setEnabled(index != 0)

    def _refresh_quality_enabled(self) -> None:
        vad_enabled = self.vad_enabled_check.isChecked()
        self.vad_threshold_spin.setEnabled(vad_enabled)
        self.vad_model_edit.setEnabled(vad_enabled)
        self.vad_model_browse_btn.setEnabled(vad_enabled)
        repair_enabled = self.output_format_combo.currentText().strip() == "srt"
        self.repair_enabled_check.setEnabled(repair_enabled)
        self.repair_min_duration_spin.setEnabled(repair_enabled and self.repair_enabled_check.isChecked())
        self.repair_ratio_spin.setEnabled(repair_enabled and self.repair_enabled_check.isChecked())
        self.punctuation_filter_check.setEnabled(repair_enabled)
        self.remove_trailing_period_check.setEnabled(repair_enabled)

    def _toggle_monitor(self) -> None:
        if self._auto_import_enabled and self._watcher is not None:
            self._stop_monitor(user_action=True)
        else:
            self._start_monitor()

    def _start_monitor(self) -> None:
        folder = self.auto_import_edit.text().strip()
        if not folder:
            self._append_log("[自动导入] 未选择监听文件夹")
            return
        if not os.path.isdir(folder):
            self._append_log(f"[自动导入] 目录不存在或不是文件夹：{folder}")
            return

        task, engine, _aligner = self._speech_selection()
        if task != "transcribe" or engine not in ("whisper_cpp", "qwen3_asr"):
            self._append_log("[自动导入] 当前后端不支持目录监听；已有文本对齐必须显式配对媒体与文本")
            return
        if not self._transcription_session_active:
            speech_inputs = None
            if not (task == "transcribe" and engine == "whisper_cpp" and self._speech_selection()[2] == "none"):
                try:
                    speech_inputs = self._validate_speech_start([])
                except Exception as e:
                    self._append_log(f"[语音预检] {e}")
                    return
            if not self._persist_settings():
                return
            try:
                self._freeze_session_snapshots(speech_inputs)
            except Exception as e:
                self._append_log(f"[语音预检] {e}")
                return
            self._transcription_session_active = True

        if self._watcher is None:
            self._watcher = QFileSystemWatcher(self)
            self._watcher.directoryChanged.connect(self._on_watcher_directory_changed)

        mode = self.auto_trigger_combo.currentIndex()
        watched = list(self._watcher.directories())
        if watched != [folder]:
            if watched:
                self._watcher.removePaths(watched)
            added = self._watcher.addPath(folder)
            if not added:
                self._append_log(f"[自动导入] 无法监听目录：{folder}（可能超出系统限制或路径不可访问）")
                self._stop_monitor(user_action=False)
                return

        self._scan_timer.stop()
        if mode in (1, 2):
            self._scan_timer.setInterval(self.auto_interval_spin.value() * 1000)
            self._scan_timer.start()
            self._append_log(
                f"[自动导入] 定时轮询已启动，间隔 {self.auto_interval_spin.value()} 秒"
            )

        self._poll_count = 0

        self._last_poll_log_time = 0.0
        self._auto_import_enabled = True
        # A watched folder is an open-ended producer even when it currently
        # has no jobs.  Do not let an empty sub-batch close its consumer.
        self._producer_close_requested = False
        self._producer_closed_emitted = False
        self.auto_monitor_btn.setText("停止监听")
        self._refresh_monitor_status()
        self._append_log(
            f"[自动导入] 开始监听：{folder}（{_MONITOR_TRIGGER_MODES[mode]}）"
        )
        self._on_scan_tick(initial=True)
        self._append_log("[pipeline] watched-folder producer opened; waiting for new files")


    def _stop_monitor(self, user_action: bool = True) -> None:
        self._scan_timer.stop()
        self._watcher_debounce_timer.stop()
        self._poll_count = 0
        self._last_poll_log_time = 0.0
        self._monitor_snapshot.clear()
        self._pending_monitor_files.clear()
        if self._watcher is not None:
            try:
                self._watcher.removePaths(self._watcher.directories())
            except Exception:
                pass
            try:
                self._watcher.deleteLater()
            except Exception:
                pass
            self._watcher = None
        self._auto_import_enabled = False
        if user_action:
            self.auto_monitor_btn.setText("开启监听")
            self._append_log("[自动导入] 已停止监听")
        # Do not start any not-yet-launched transcription after the producer
        # was closed.  Running jobs may still produce SRTs and are allowed to
        # finish so their per-file signal reaches the translation queue.
        for pending_input in self._pending_inputs:
            self._finished_count += 1
            self._set_job_state(pending_input, "stopped")
        self._pending_inputs.clear()
        self._producer_close_requested = True
        self._append_log("[pipeline] watched-folder producer close requested")
        self._maybe_emit_producer_closed()
        if not self._jobs and not self._speech_releasing:
            self._set_configuration_enabled(True)
        self._refresh_monitor_status()
        if not self._stop_requested and not (self._jobs or self._pending_speech_alignments or self._speech_releasing) and self._attempt_outcomes:
            self._finish_job()

    def _on_watcher_directory_changed(self, path: str) -> None:
        if not os.path.isdir(path):
            self._append_log(f"[自动导入] 监听目录已失效：{path}")
            self._stop_monitor(user_action=True)
            return
        if (
            self._scan_timer.isActive()
            and self.auto_trigger_combo.currentIndex() == 1
        ):
            return
        self._append_log(f"[自动导入] 检测到目录变化：{path}")
        self._on_scan_tick()

    @traced("whisper.on_scan_tick")
    def _on_scan_tick(self, initial: bool = False) -> None:
        # A queued watcher/timer callback may arrive after monitoring stops.
        # Keep the helper usable for an initial/manual scan while refusing to
        # revive a producer that has explicitly been closed.
        if self._producer_close_requested:
            return
        folder = self.auto_import_edit.text().strip()
        if not folder or not os.path.isdir(folder):
            if not initial:
                self._append_log(f"[自动导入] 监听目录已失效或不存在：{folder}")
                self._stop_monitor(user_action=True)
            return

        if not initial and self._scan_timer.isActive():
            self._poll_count += 1
            now = time.time()
            interval = self._scan_timer.interval() / 1000
            if now - self._last_poll_log_time >= max(interval * 5, 30):
                self._append_log(
                    f"[自动导入] 第 {self._poll_count} 次轮询扫描：{folder}"
                )
                self._last_poll_log_time = now

        new_paths = self._scan_folder()
        stable_paths = self._check_pending_monitor_files()
        if stable_paths:
            self._apply_discovered(stable_paths, initial=initial)
        elif initial and not new_paths:
            self._append_log("[自动导入] 初始扫描完成，未找到新文件")
        elif not initial:
            self._refresh_monitor_status()
        self._schedule_pending_monitor_file_check()

    def _schedule_pending_monitor_file_check(self) -> None:
        """Keep checking newly seen files until their size is stable."""
        if self._pending_monitor_files:
            self._watcher_debounce_timer.start(1000)

    @traced("whisper.check_pending_monitor_files")
    def _check_pending_monitor_files(self) -> list[str]:
        if not self._pending_monitor_files:
            return []
        now = time.time()
        stable: list[str] = []
        for path, state in list(self._pending_monitor_files.items()):
            size, mtime_ns, seen_at, retry_count, retry_after = state
            try:
                stat = os.stat(path)
            except OSError:
                self._pending_monitor_files.pop(path, None)
                continue
            if stat.st_size != size or stat.st_mtime_ns != mtime_ns:
                self._pending_monitor_files[path] = (
                    stat.st_size, stat.st_mtime_ns, now, retry_count, retry_after
                )
                continue
            if stat.st_size <= 0 or now < retry_after:
                continue
            if now - seen_at < _STABILITY_THRESHOLD_SEC:
                continue
            if not self._is_media_readable(path):
                self._pending_monitor_files[path] = (
                    stat.st_size, stat.st_mtime_ns, now, retry_count, retry_after
                )
                continue
            stable.append(path)
            self._pending_monitor_files.pop(path, None)
        return sorted(stable)

    @traced("whisper.is_media_readable")
    def _is_media_readable(self, path: str) -> bool:
        ffprobe_path = self._resolve_ffprobe_path()
        if ffprobe_path is not None:
            try:
                result = subprocess.run(
                    [
                        str(ffprobe_path), "-v", "error", "-show_entries",
                        "format=duration", "-of", "json", path,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=(
                        getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        if os.name == "nt" else 0
                    ),
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            return result.returncode == 0
        try:
            with open(path, "rb") as media:
                sample = media.read(4096)
                return bool(sample) and any(sample)
        except OSError:
            return False

    def _scan_folder(self) -> list[str]:
        folder = self.auto_import_edit.text().strip()
        if not folder or not os.path.isdir(folder):
            return []
        now = time.time()
        new_paths = []
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ext = Path(entry.name).suffix.lower()
                    if ext not in _MEDIA_EXTS:
                        continue
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    abs_path = os.path.abspath(entry.path)
                    if abs_path in self._monitor_snapshot:
                        continue
                    if abs_path in self._pending_monitor_files:
                        continue
                    new_paths.append(abs_path)
                    self._pending_monitor_files[abs_path] = (
                        stat.st_size, stat.st_mtime_ns, now, 0, 0.0
                    )
        except OSError as e:
            self._append_log(f"[自动导入] 扫描目录失败：{e}")
            return []
        return sorted(new_paths)

    def _apply_discovered(self, paths: list[str], initial: bool = False) -> None:
        if not paths:
            return
        added = self._add_input_paths(paths)
        retries = [path for path in paths if path in self._monitor_retry_paths]
        ready = list(dict.fromkeys([*added, *retries]))
        if not ready:
            return
        for p in ready:
            normalized = os.path.abspath(p)
            self._monitor_snapshot.add(normalized)
            self._watched_inputs.add(normalized)
            self._monitor_retry_paths.discard(normalized)
        label = "初始扫描" if initial else "检测到"
        self._append_log(f"[自动导入] {label} {len(ready)} 个新文件")
        if self._transcription_session_active:
            if self._stop_requested:
                # 塞进一个正在停止的会话等于把文件扔进黑洞：``_finish_job`` 在停止
                # 落地前不会启动新任务，``_stop`` 也已经早退。文件留在输入列表里，
                # 用户可以在这一批停完之后自己重新开始。
                self._append_log("[自动导入] 正在停止当前批次，本次发现的文件暂不入队")
                self._refresh_monitor_status()
                return
            self._enqueue_pending_inputs(ready)
            self._try_start_next()
        else:
            self._start(ready)
        self._refresh_monitor_status()

    def _add_input_paths(self, paths: list[str], *, probe_metadata: bool = True) -> list[str]:
        existing = {
            _input_key(str(self.input_list.item(i).data(Qt.UserRole) or ""))
            for i in range(self.input_list.count())
        }
        added = []
        for p in paths:
            path = os.path.abspath(p)
            key = _input_key(path)
            if key in existing:
                continue
            item = QListWidgetItem(self._job_item_text(path))
            item.setData(Qt.UserRole, path)
            item.setData(PRESENTATION_ROLE, self._input_presentation(path))
            item.setToolTip(path)
            self.input_list.addItem(item)
            existing.add(key)
            added.append(path)
        if probe_metadata:
            for p in added:
                self._probe_metadata_async(p)
        return added

    def _resolve_ffprobe_path(self):
        """Resolve and cache ffprobe's path for the page's lifetime.

        Called once per newly added file otherwise, which meant re-reading
        and re-parsing the online-video settings JSON (plus filesystem probes
        in ``locate_tool``) on every drag-and-drop or watched-folder import.
        """
        if not self._ffprobe_path_resolved:
            self._ffprobe_path_resolved = True
            try:
                self._ffprobe_path = YtDlpRunner(load_online_video_settings()).locate_tool("ffprobe")
            except ExecutableNotFoundError:
                self._ffprobe_path = None
        return self._ffprobe_path

    def refresh_component_paths(self, component_id: str) -> None:
        """Invalidate only future FFprobe probes after a component change.

        In-flight metadata workers retain the executable path captured at start.
        That mirrors transcription jobs' configuration snapshots while letting a
        newly installed or newly selected FFmpeg bundle work in this same GUI
        session without a restart.
        """

        if component_id != "ffmpeg":
            return
        self._ffprobe_path = None
        self._ffprobe_path_resolved = False

    def _probe_metadata_async(self, path: str) -> None:
        """Discover a dragged-in file's embedded tags off the UI thread.

        Concurrency is capped so a large watched-folder batch doesn't spawn
        one ffprobe process per file all at once; extras queue and start as
        active probes finish.
        """
        self._metadata_probe_queue.append(path)
        self._pump_metadata_probe_queue()

    def _pump_metadata_probe_queue(self) -> None:
        while (
            self._metadata_probe_queue
            and len(self._metadata_probe_workers) < _MAX_CONCURRENT_METADATA_PROBES
        ):
            ffprobe_path = self._resolve_ffprobe_path()
            if ffprobe_path is None:
                self._metadata_probe_queue.clear()
                return
            path = self._metadata_probe_queue.popleft()
            worker = _MetadataProbeWorker(path, ffprobe_path, _METADATA_PROBE_TIMEOUT_SEC, self)
            self._metadata_probe_workers.add(worker)
            worker.completed.connect(self.metadata_discovered.emit)
            worker.finished.connect(lambda w=worker: self._on_metadata_probe_finished(w))
            worker.start()

    def _on_metadata_probe_finished(self, worker) -> None:
        self._metadata_probe_workers.discard(worker)
        self._pump_metadata_probe_queue()

    def add_media_to_queue(self, path: str) -> bool:
        """Add one downloaded media file to the visible transcription queue."""
        normalized = os.path.abspath(path)
        if not os.path.isfile(normalized):
            self._append_log(f"[在线视频] 下载文件不存在: {normalized}")
            return False
        if Path(normalized).suffix.lower() not in _MEDIA_EXTS:
            self._append_log(f"[在线视频] 不支持的媒体格式: {normalized}")
            return False
        # Online-video downloads already report metadata via the richer
        # ``-J`` path (see OnlineVideoPage.metadata_discovered); re-probing
        # the just-written file here would waste an ffprobe run and risk the
        # origin guard in VideoFormPage discarding it as a no-op anyway.
        added = self._add_input_paths([normalized], probe_metadata=False)
        if not added:
            self._append_log(f"[在线视频] 文件已在转录队列中: {normalized}")
            return False
        self._append_log(f"[在线视频] 已加入转录队列: {Path(normalized).name}")
        return True

    def import_and_transcribe_media(self, path: str) -> bool:
        """Start a new transcription session or append media to the current one."""
        if not self._speech_accepts_dynamic_inputs():
            self._append_log("已有文本对齐不接受动态追加，请使用显式配对")
            return False
        normalized = os.path.abspath(path)
        if not self.add_media_to_queue(normalized):
            return False
        if self._transcription_session_active:
            if self._stop_requested:
                # 用户刚按过「停止」而这一批还没排空：现在追加的文件既不会被启动
                # （``_finish_job`` 在停止期间不 ``_try_start_next``），也解不开
                # ``_start`` 的「正在停止」守卫。文件已经在输入列表里，等这一批停完
                # 由用户自己开始，比默默卡死在 ``_pending_inputs`` 里诚实。
                self._append_log(
                    f"[在线视频] 正在停止当前转录批次，未加入本次会话: {Path(normalized).name}"
                )
                return False
            self._enqueue_pending_inputs([normalized])
            self._try_start_next()
            self._append_log(f"[在线视频] 已追加到当前转录会话: {Path(normalized).name}")
            return True
        self._start([normalized])
        return self._transcription_session_active

    def set_external_producer_active(self, producer_id: str, active: bool) -> None:
        """Keep this transcription session open while an upstream source can add media."""
        producer_id = str(producer_id or "").strip()
        if not producer_id:
            return
        if active:
            if not self._speech_accepts_dynamic_inputs():
                self._append_log("已有文本对齐不接受动态追加，请使用显式配对")
                return
            if producer_id in self._external_producers:
                return
            if not self._transcription_session_active:
                task, engine, aligner = self._speech_selection()
                speech_inputs = None
                if not (engine == "whisper_cpp" and aligner == "none"):
                    try:
                        speech_inputs = self._validate_speech_start([])
                    except Exception as e:
                        self._append_log(f"[语音预检] {e}")
                        return
                if not self._persist_settings():
                    return
                try:
                    self._freeze_session_snapshots(speech_inputs)
                except Exception as e:
                    self._append_log(f"[语音预检] {e}")
                    return
                self._transcription_session_active = True
            self._external_producers.add(producer_id)
            self._producer_close_requested = False
            self._append_log(f"[pipeline] external producer opened: {producer_id}")
            return

        if producer_id not in self._external_producers:
            return
        self._external_producers.discard(producer_id)
        self._append_log(f"[pipeline] external producer closed: {producer_id}")
        if (
            not self._external_producers
            and not self._auto_import_enabled
            and self._transcription_session_active
        ):
            self._producer_close_requested = True
            self._maybe_emit_producer_closed()

    def _enqueue_pending_inputs(self, paths: list[str]) -> list[str]:
        # ``_started_inputs`` had no writer, so its guard was dead and the
        # queued check compared un-normalized paths.  Re-enqueuing a running
        # input would launch a second whisper-cli onto the output file the
        # first one still holds, and roll its row back to 排队中 mid-transcode.
        busy = self._busy_input_paths() | {
            _input_key(path) for path in self._started_inputs
        }
        accepted: list[str] = []
        for p in paths:
            if not p:
                continue
            normalized = os.path.abspath(p)
            key = _input_key(normalized)
            if key in busy:
                continue
            busy.add(key)
            if self._batch_drained:
                self._batch_id = uuid.uuid4().hex
                self._batch_drained = False
                self._attempt_tokens = {}
                self._attempt_outcomes = {}
                self._finished_count = self._total_count = 0
                self._successful_outputs = []
                self._delivered_output_count = 0
            self._pending_inputs.append(normalized)
            self._total_count += 1
            self._attempt_tokens[key] = f"{self._batch_id}:{uuid.uuid4().hex}"
            self._set_job_state(normalized, "queued")
            accepted.append(normalized)
        self._refresh_monitor_status()
        self._refresh_run_buttons()
        return accepted

    def _refresh_monitor_status(self) -> None:
        if not self._auto_import_enabled:
            self.auto_status_label.setText("监听未启动")
            return
        mode = self.auto_trigger_combo.currentIndex()
        mode_text = _MONITOR_TRIGGER_MODES[mode]
        interval_text = ""
        if mode in (1, 2):
            interval_text = f" · {self.auto_interval_spin.value()}s"
        self.auto_status_label.setText(
            f"监听中 · {mode_text}{interval_text} · 已导入 {len(self._monitor_snapshot)}"
        )

    def serialize_settings(self) -> dict:
        data = deepcopy(self._settings_data)
        # 输入文件仅属于当前会话，不能泄露到持久化配置。
        data.pop("input", None)
        data["output"] = self.output_edit.text().strip()
        data["backend"] = self.backend_combo.currentText().strip()
        data["max_parallel_jobs"] = self.parallel_spin.value()
        data["auto_import"] = {
            "folder": self.auto_import_edit.text().strip(),
            "trigger_mode": self.auto_trigger_combo.currentIndex(),
            "interval_sec": self.auto_interval_spin.value(),
        }
        data["auto_translate_results"] = self.auto_translate_results_check.isChecked()
        data["duplicate_warning_enabled"] = self.duplicate_warning_check.isChecked()
        data["duplicate_warning_threshold"] = (
            self.duplicate_warning_threshold_spin.value()
        )

        cli = data.setdefault("whisper_cli", {})
        cli["model"] = self.model_edit.text().strip()
        cli["language"] = self.language_combo.currentText().strip() or "auto"
        cli["translate"] = self.translate_check.isChecked()
        cli["output_format"] = self.output_format_combo.currentText().strip() or "srt"
        cli["print_progress"] = self.print_progress_check.isChecked()
        self._serialize_advanced_widgets(cli, self._advanced_cli_widgets)

        vad = data.setdefault("vad", {})
        vad["enabled"] = self.vad_enabled_check.isChecked()
        vad["threshold"] = round(float(self.vad_threshold_spin.value()), 2)
        vad["model"] = self.vad_model_edit.text().strip()
        self._serialize_advanced_widgets(vad, self._advanced_vad_widgets)

        repair = data.setdefault("timestamp_repair", {})
        repair["enabled"] = self.repair_enabled_check.isChecked()
        repair["min_duration_ms"] = self.repair_min_duration_spin.value()
        repair["max_duration_ratio"] = round(float(self.repair_ratio_spin.value()), 1)

        postprocess = data.setdefault("srt_postprocess", {})
        postprocess["remove_punctuation_only_cues"] = (
            self.punctuation_filter_check.isChecked()
        )
        postprocess["remove_trailing_period"] = (
            self.remove_trailing_period_check.isChecked()
        )
        self._settings_data = deepcopy(data)
        self._max_parallel_jobs = data["max_parallel_jobs"]
        return data

    def apply_settings(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        merged = self._default_settings_data()
        merged.update(deepcopy(data))
        for key in ("vad", "timestamp_repair", "srt_postprocess", "whisper_cli", "auto_import"):
            default_child = self._default_settings_data().get(key, {})
            supplied_child = data.get(key)
            if isinstance(default_child, dict) and isinstance(supplied_child, dict):
                child = dict(default_child)
                child.update(deepcopy(supplied_child))
                merged[key] = child
        self._settings_data = merged

        out = data.get("output", "")
        if isinstance(out, str):
            self.output_edit.setText(out)
        backend = data.get("backend", "")
        if isinstance(backend, str) and self.backend_combo.findText(backend) >= 0:
            self.backend_combo.setCurrentText(backend)
        raw = data.get("max_parallel_jobs", 2)
        try:
            value = int(raw)
        except Exception:
            value = 2
        self._max_parallel_jobs = max(1, value)
        self.parallel_spin.setValue(min(self.parallel_spin.maximum(), self._max_parallel_jobs))

        cli = merged.get("whisper_cli", {})
        if isinstance(cli, dict):
            model = cli.get("model", "")
            if isinstance(model, str):
                self.model_edit.setText(model)
            language = cli.get("language", "auto")
            if isinstance(language, str):
                self.language_combo.setCurrentText(language)
            fmt = cli.get("output_format", "srt")
            if isinstance(fmt, str) and self.output_format_combo.findText(fmt) >= 0:
                self.output_format_combo.setCurrentText(fmt)
            self.translate_check.setChecked(bool(cli.get("translate", False)))
            self.print_progress_check.setChecked(bool(cli.get("print_progress", True)))
            self._apply_advanced_widgets(cli, self._advanced_cli_widgets)

        vad = merged.get("vad", {})
        if isinstance(vad, dict):
            self.vad_enabled_check.setChecked(bool(vad.get("enabled", True)))
            try:
                self.vad_threshold_spin.setValue(float(vad.get("threshold", _WT_DEFAULT_VAD["threshold"])))
            except Exception:
                self.vad_threshold_spin.setValue(_WT_DEFAULT_VAD["threshold"])
            model = vad.get("model", "")
            if isinstance(model, str):
                self.vad_model_edit.setText(model)
            self._apply_advanced_widgets(vad, self._advanced_vad_widgets)

        repair = merged.get("timestamp_repair", {})
        if isinstance(repair, dict):
            self.repair_enabled_check.setChecked(bool(repair.get("enabled", True)))
            try:
                self.repair_min_duration_spin.setValue(int(repair.get("min_duration_ms", 800)))
            except Exception:
                self.repair_min_duration_spin.setValue(800)
            try:
                self.repair_ratio_spin.setValue(float(repair.get("max_duration_ratio", 2.0)))
            except Exception:
                self.repair_ratio_spin.setValue(2.0)

        postprocess = merged.get("srt_postprocess", {})
        if isinstance(postprocess, dict):
            self.punctuation_filter_check.setChecked(
                bool(postprocess.get("remove_punctuation_only_cues", True))
            )
            self.remove_trailing_period_check.setChecked(
                bool(postprocess.get("remove_trailing_period", True))
            )

        ai = data.get("auto_import")
        if isinstance(ai, dict):
            folder = ai.get("folder", "")
            if isinstance(folder, str):
                self.auto_import_edit.setText(folder)
            trigger_mode = ai.get("trigger_mode", 2)
            if isinstance(trigger_mode, int) and 0 <= trigger_mode < len(_MONITOR_TRIGGER_MODES):
                self.auto_trigger_combo.setCurrentIndex(trigger_mode)
            interval = ai.get("interval_sec", _DEFAULT_SCAN_INTERVAL)
            try:
                interval = int(interval)
            except Exception:
                interval = _DEFAULT_SCAN_INTERVAL
            self.auto_interval_spin.setValue(max(5, interval))
        self.auto_translate_results_check.setChecked(
            bool(merged.get("auto_translate_results", True))
        )
        self.duplicate_warning_check.setChecked(
            bool(merged.get("duplicate_warning_enabled", True))
        )
        try:
            duplicate_threshold = int(merged.get("duplicate_warning_threshold", 10))
        except (TypeError, ValueError, OverflowError):
            duplicate_threshold = 10
        self.duplicate_warning_threshold_spin.setValue(
            min(1000, max(1, duplicate_threshold))
        )
        self._refresh_quality_enabled()
        self._refresh_task_configuration()

    def is_auto_translate_results_enabled(self) -> bool:
        if isinstance(self._settings_snapshot, dict):
            return bool(self._settings_snapshot.get("auto_translate_results", True))
        return self.auto_translate_results_check.isChecked()

    def duplicate_warning_for_output(self, output_path: str) -> dict | None:
        return self._duplicate_warning_outputs.get(_input_key(output_path))

    @staticmethod
    def _serialize_advanced_widgets(data: dict, widgets: dict[str, QWidget]) -> None:
        for key, widget in widgets.items():
            if isinstance(widget, CheckBox):
                data[key] = widget.isChecked()
            elif isinstance(widget, LineEdit):
                data[key] = widget.text().strip()
            elif isinstance(widget, DoubleSpinBox):
                data[key] = float(widget.value())
            elif isinstance(widget, SpinBox):
                data[key] = widget.value()

    @staticmethod
    def _apply_advanced_widgets(data: dict, widgets: dict[str, QWidget]) -> None:
        for key, widget in widgets.items():
            if key not in data:
                continue
            value = data[key]
            if isinstance(widget, CheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, LineEdit):
                if isinstance(value, str):
                    widget.setText(value)
            elif isinstance(widget, DoubleSpinBox):
                try:
                    widget.setValue(float(value))
                except (TypeError, ValueError):
                    pass
            elif isinstance(widget, SpinBox):
                try:
                    widget.setValue(int(value))
                except (TypeError, ValueError):
                    pass

    def _restore_advanced_defaults(self) -> None:
        self._apply_advanced_widgets(_ADVANCED_VAD_DEFAULTS, self._advanced_vad_widgets)
        self._apply_advanced_widgets(_ADVANCED_CLI_DEFAULTS, self._advanced_cli_widgets)
        self._append_log("[设置] 已恢复高级参数默认值；请保存设置或进行转录以写入配置。")

    def _save_settings_clicked(self) -> None:
        if self._persist_settings():
            self._append_log("[设置] 已保存到系统配置")

    def _persist_settings(self) -> bool:
        settings = self.serialize_settings()
        speech_settings = self.serialize_speech_settings()
        try:
            settings.pop("input", None)
            complete = self._settings_store.load()
            complete["whisper_transcribe"] = settings
            complete["speech_backends"] = speech_settings
            self._settings_store.save(complete)
        except Exception as e:
            self._append_log(f"[设置] 保存系统配置失败：{e}")
            return False
        return True

    def _job_view(self, path: str) -> dict:
        if not path:
            # ``os.path.abspath("")`` is the working directory, which no list
            # row can ever match. Hand back a scratch record rather than key a
            # phantom entry that would show up in the queue's busy checks.
            return {
                "state": "queued",
                "progress": None,
                "detail": "",
                "log": deque(maxlen=_MAX_JOB_LOG_LINES),
            }
        key = os.path.abspath(path)
        return self._job_views.setdefault(key, {
            "state": "queued",
            "progress": None,
            "detail": "",
            "log": deque(maxlen=_MAX_JOB_LOG_LINES),
        })

    def _job_item_text(self, path: str) -> str:
        view = self._job_views.get(os.path.abspath(path))
        name = Path(path).name
        if view is None:
            return f"待转录  {name}"
        state = view.get("state")
        if state == "queued":
            return f"排队中  {name}"
        if state == "running":
            progress = view.get("progress")
            suffix = f"  ({progress}%)" if progress is not None else ""
            return f"转录中  {name}{suffix}"
        if state == "done":
            detail = str(view.get("detail") or "")
            suffix = f"  （{detail}）" if detail else ""
            return f"已完成  {name}{suffix}"
        if state == "failed":
            detail = str(view.get("detail") or "")
            suffix = f"  ({detail})" if detail else ""
            return f"失败  {name}{suffix}"
        if state == "stopped":
            return f"已停止  {name}"
        return f"待转录  {name}"

    @traced("whisper.refresh_input_list_texts")
    def _refresh_input_list_texts(self) -> None:
        """Update queue labels in place so selection and scroll position survive."""
        items = [self.input_list.item(row) for row in range(self.input_list.count())]
        text_list = getattr(self, "text_input_list", None)
        if text_list is not None:
            items += [text_list.item(row) for row in range(text_list.count())]
        for item in items:
            path = item.data(Qt.UserRole)
            if not path:
                continue
            text = self._job_item_text(path)
            if text_list is not None and item.listWidget() is text_list:
                for prefix, replacement in (("待转录  ", "待生成字幕  "), ("转录中  ", "生成时间中  ")):
                    if text.startswith(prefix):
                        text = replacement + text[len(prefix):]
                        break
            if item.text() != text:
                item.setText(text)
            data = self._input_presentation(str(path))
            paired = getattr(self, "_text_inputs", {}).get(_input_key(str(path)))
            if paired and text_list is not None and item.listWidget() is text_list:
                source = Path(paired["text_path"]).name if paired["text_path"] else "手动文本"
                data["source"] = f"{source} → {Path(str(path)).name}"
                data["text_task"] = True
            if item.data(PRESENTATION_ROLE) != data:
                item.setData(PRESENTATION_ROLE, data)
        self._refresh_task_summary()
        self._refresh_text_commands()
        self._refresh_current_input_header()

    def _input_presentation(self, path: str) -> dict:
        view = self._job_views.get(os.path.abspath(path), {})
        return {key: view.get(key) for key in ("state", "progress", "detail")}

    def _set_job_state(
        self,
        path: str,
        state: str,
        *,
        progress: int | None = None,
        detail: str = "",
    ) -> dict:
        view = self._job_view(path)
        view["state"] = state
        view["progress"] = 100 if state == "done" else progress
        view["detail"] = detail
        self._refresh_input_list_texts()
        if state in _TERMINAL_JOB_STATES:
            token = self._attempt_tokens.get(_input_key(path))
            if token:
                self._attempt_outcomes[token] = state
            self._prune_job_logs()
        return view

    def _prune_job_logs(self) -> None:
        """Give back the log buffers of the oldest finished jobs.

        Only the text goes: the row keeps its state, so the queue still reads
        correctly, and the merged buffer still holds the tail of everything.
        Running and queued jobs are never touched, nor is whatever the user is
        currently looking at.
        """
        holders = [
            key for key, view in self._job_views.items()
            if view.get("log")
        ]
        excess = len(holders) - _MAX_RETAINED_JOB_LOGS
        if excess <= 0:
            return
        for key in holders:
            if excess <= 0:
                break
            view = self._job_views[key]
            if view.get("state") not in _TERMINAL_JOB_STATES or key == self._log_scope:
                continue
            view["log"] = deque(maxlen=_MAX_JOB_LOG_LINES)
            view["log_released"] = True
            excess -= 1

    def _update_status_label(self) -> None:
        if not self._transcription_session_active and not self._total_count:
            return
        running = sum(
            1 for view in self._job_views.values() if view.get("state") == "running"
        )
        text = f"进度 {self._finished_count}/{self._total_count}"
        if running:
            text += f" | 转录中: {running}"
        self.status_label.setText(text)
        if isinstance(self._speech_snapshot, dict) and self._speech_snapshot.get("settings", {}).get("task_type") == "align":
            self.text_feedback_label.setText(f"字幕生成进度 {self._finished_count}/{self._total_count}")
        self._refresh_task_summary()

    def _render_log_view(self) -> None:
        # The cap has to track the scope, not stay at the merged limit: a
        # scoped view backed by a 4000-line deque would otherwise keep up to
        # 8000 lines on screen, and the extra 4000 vanish for good the next
        # time the view is re-rendered from its buffer.
        if self._log_scope is None:
            lines = self._merged_log
            cap = _MAX_MERGED_LOG_LINES
        else:
            view = self._job_views.get(self._log_scope, {})
            lines = view.get("log", ())
            if view.get("log_released"):
                lines = (
                    "[提示] 会话过长，该任务的日志已回收；合并视图仍保留最近的输出。",
                    *lines,
                )
            cap = _MAX_JOB_LOG_LINES
        self.log_area.document().setMaximumBlockCount(cap)
        self.log_area.clear()
        append_ansi_lines(self.log_area, lines)

    def _switch_log_view(self, item, _previous=None) -> None:
        path = item.data(Qt.UserRole) if item is not None else None
        self._log_scope = path or None
        self.log_scope_label.setText(
            Path(path).name if path else "全部（合并）"
        )
        self._render_log_view()
        self._refresh_run_buttons()

    def _show_all_logs(self) -> None:
        self._log_scope = None
        self.log_scope_label.setText("全部（合并）")
        # Drop the row highlight too. ``currentItemChanged`` is the only way
        # back into a scoped view, and Qt does not re-emit it for a row that
        # is already current -- leaving it selected meant clicking that same
        # row again did nothing, while the highlight claimed it was scoped.
        if self.input_list.currentItem() is not None:
            self.input_list.blockSignals(True)
            try:
                self.input_list.setCurrentItem(None)
                self.input_list.clearSelection()
            finally:
                self.input_list.blockSignals(False)
        self._render_log_view()
        self._refresh_run_buttons()

    def _clear_current_log_view(self) -> None:
        if self._log_scope is None:
            self._merged_log.clear()
        else:
            view = self._job_views.get(self._log_scope)
            if view is not None:
                view["log"].clear()
        self._render_log_view()

    @traced("whisper.append_log")
    def _append_log(self, text: str, prefix: str = "", *, job=None) -> None:
        if not text:
            return
        for line in text.splitlines():
            line = line.rstrip("\r\n")
            if not line:
                continue
            msg = f"{prefix}{line}" if prefix else line
            if hasattr(self, "text_feedback_label") and (
                line.startswith(("[错误]", "[提示]", "[语音预检]"))
                or isinstance(self._speech_snapshot, dict) and self._speech_snapshot.get("settings", {}).get("task_type") == "align"
            ):
                self.text_feedback_label.setText(msg)
                self.text_feedback_label.setToolTip(msg)
            self._merged_log.append(msg)
            job_path = str(job.get("input") or "") if isinstance(job, dict) else ""
            job_key = os.path.abspath(job_path) if job_path else ""
            if not job_key and line.startswith(("[错误]", "[提示]")):
                self.task_feedback_label.setText(line)
                self.task_feedback_label.setToolTip(line)
                self.task_feedback_label.show()
            if job_key:
                self._job_view(job_key)["log"].append(line)
            # 无 job 归属的行是页面级反馈（校验错误、保存设置失败……），它不属于
            # 任何单任务视图；若按 scope 过滤掉，用户在单任务视图下点按钮会毫无反应。
            if not job_key or self._log_scope is None or self._log_scope == job_key:
                append_ansi_lines(self.log_area, (msg if self._log_scope is None else line,))
            self.log_signal.emit(msg)

    def _build_args(
        self,
        input_path: str,
        job_token: str | None = None,
        params_file: str | None = None,
        scratch_dir: str | None = None,
    ) -> list[str]:
        snapshot = self._settings_snapshot or self.serialize_settings()
        return job_prep.build_whisper_args(snapshot, input_path, job_token, params_file, scratch_dir)

    def _start_selected(self) -> None:
        selected_rows = {
            self.input_list.row(item) for item in self.input_list.selectedItems()
        }
        paths = [
            str(self.input_list.item(row).data(Qt.UserRole) or "")
            for row in range(self.input_list.count())
            if row in selected_rows
        ]
        paths = [path for path in paths if path.strip()]
        if not paths:
            self._append_log("[提示] 请先在列表中选择要转录的文件。")
            return
        self._start(paths)

    def _retry_qwen_timing(self):
        paths = [str(item.data(Qt.UserRole) or "") for item in self.input_list.selectedItems()]
        if not paths or self._jobs or self._pending_inputs or self._speech_releasing or self._transcription_session_active:
            return
        sources = {_input_key(path): self._qwen_retry_sources[_input_key(path)] for path in paths if _input_key(path) in self._qwen_retry_sources}
        if len(sources) == len(paths):
            self._start(paths, qwen_resume_jobs=sources)

    def _start(self, paths: list[str] | None = None, *, text_inputs: dict | None = None, online_fallback_srt: str = "", qwen_resume_jobs: dict | None = None) -> None:
        if self._speech_releasing:
            self._append_log("[提示] 正在释放上一任务的组件，请稍候。")
            return
        if text_inputs and (self._transcription_session_active or self._jobs or self._pending_inputs):
            self._append_log("[提示] 请等待当前任务结束后再生成文本字幕")
            return
        inputs = paths
        if inputs is None:
            inputs = [
                self.input_list.item(i).data(Qt.UserRole)
                for i in range(self.input_list.count())
            ]
        inputs = [os.path.abspath(p) for p in inputs if p and p.strip()]
        if not inputs:
            self._append_log("[错误] 请先添加输入文件。")
            return
        missing = [p for p in inputs if not os.path.isfile(p)]
        if missing:
            self._append_log("[错误] 以下文件不存在：")
            for p in missing:
                self._append_log(f"  - {p}")
            return
        out_dir = (self.text_output_edit if text_inputs else self.output_edit).text().strip()
        if out_dir and not os.path.isdir(out_dir):
            self._append_log(f"[错误] 输出目录不存在或不是目录：\n{out_dir}")
            return
        if not os.path.isfile(_SHIM_PATH):
            self._append_log(f"[错误] 找不到模块入口: {_SHIM_PATH}")
            return
        if (
            self.is_auto_translate_results_enabled()
            and self.output_format_combo.currentText().strip() != "srt"
        ):
            self._append_log("[提示] 当前输出格式不是 srt，结果可能不会自动进入字幕翻译队列。")
        if self._jobs or self._pending_inputs or self._pending_speech_alignments or (
            self._transcription_session_active
            and (self._auto_import_enabled or self._external_producers)
        ):
            # A session started by a producer is still live.  Resetting
            # ``self._jobs`` below would drop the running QProcess references
            # on the floor: their stderr, their cleanup, and their stop flag
            # would all become unreachable, while the same input got launched a
            # second time onto the output file the first one is still writing.
            if not self._speech_accepts_dynamic_inputs():
                self._append_log("已有文本对齐不接受动态追加，请使用显式配对")
                return
            if self._stop_requested:
                # Queueing into a stopping session strands the new files:
                # ``_finish_job`` refuses to launch anything while the stop is
                # in flight, and ``_stop`` returns early once requested.
                self._append_log("[批量] 正在停止上一批任务，请等待其结束后再开始。")
                return
            accepted = self._enqueue_pending_inputs(inputs)
            if accepted:
                self._append_log(
                    f"[批量] 已有转录进行中，已追加 {len(accepted)} 个文件到当前队列。"
                )
            else:
                self._append_log("[批量] 已有转录进行中，所选文件都已在队列中或已处理过。")
            self._try_start_next()
            self._update_status_label()
            return
        speech_inputs = None
        task, engine, aligner = self._speech_selection()
        legacy_whisper_path = (
            task == "transcribe" and engine == "whisper_cpp" and aligner == "none"
        )
        if text_inputs:
            if self._transcription_session_active:
                self._append_log("[错误] 请等待当前任务结束后再生成文本字幕")
                return
            try:
                qwen_language(self.serialize_speech_settings()["qwen3_forced_aligner"]["language"], required=True)
                speech_inputs = {"audio_track": self.text_audio_track_spin.value() - 1, "text_inputs": {
                    key: validate_text_input(value) for key, value in text_inputs.items()
                }, "online_fallback_srt": online_fallback_srt}
            except Exception as error:
                self._append_log(f"[语音预检] {error}")
                return
        elif not legacy_whisper_path:
            try:
                speech_inputs = self._validate_speech_start(inputs)
            except Exception as e:
                self._append_log(f"[语音预检] {e}")
                return
        if not self._persist_settings():
            return

        if qwen_resume_jobs:
            speech_inputs = dict(speech_inputs or {})
            speech_inputs["qwen_resume_jobs"] = dict(qwen_resume_jobs)
        try:
            self._freeze_session_snapshots(speech_inputs)
        except Exception as e:
            self._append_log(f"[语音预检] {e}")
            return
        self._pending_inputs = deque()
        self._started_inputs = set()
        self._jobs = {}
        self._stop_requested = False
        self._total_count = 0
        self._finished_count = 0
        self._batch_id = uuid.uuid4().hex
        self._batch_drained = False
        self._attempt_tokens = {}
        self._attempt_outcomes = {}
        self._delivered_output_count = 0
        self._successful_outputs = []
        self._transcription_session_active = True
        self._producer_close_requested = False
        self._producer_closed_emitted = False
        self._enqueue_pending_inputs(inputs)
        self._set_configuration_enabled(False)
        self._refresh_run_buttons()
        self._update_status_label()
        self._append_log(f"[批量] 共 {len(inputs)} 个文件，并行上限 {self._max_parallel_jobs}")

        self._try_start_next()

    def _try_start_next(self) -> None:
        if self._stop_requested or self._speech_releasing:
            return
        route = self._speech_route_kind()
        if route == "whisper_align":
            # Keep one complete GPU lifecycle active: Whisper base transcription,
            # followed by its external aligner stage.
            if self._jobs:
                return
            if self._pending_speech_alignments:
                pending = self._pending_speech_alignments.popleft()
                self._launch_speech_job(
                    str(pending["input"]),
                    existing_job=pending["job"],
                    source_srt=str(pending["base_output"]),
                    task_override="align",
                )
                return
            if self._pending_inputs:
                self._launch_job(self._pending_inputs.popleft())
            return
        while (
            self._pending_speech_alignments
            and len(self._jobs) < self._max_parallel_jobs
            and not any(job.get("uses_new_gpu") for job in self._jobs.values())
        ):
            pending = self._pending_speech_alignments.popleft()
            self._launch_speech_job(
                str(pending["input"]),
                existing_job=pending["job"],
                source_srt=str(pending["base_output"]),
                task_override="align",
            )
        while len(self._jobs) < self._max_parallel_jobs and self._pending_inputs:
            if self._speech_route_kind() == "speech" and any(
                job.get("uses_new_gpu") for job in self._jobs.values()
            ):
                break
            input_path = self._pending_inputs.popleft()
            self._launch_job(input_path)

    def _speech_route_kind(self) -> str:
        snapshot = self._speech_snapshot
        if not isinstance(snapshot, dict):
            return "whisper"
        settings = snapshot.get("settings", {})
        settings = settings if isinstance(settings, dict) else {}
        task = str(settings.get("task_type") or "transcribe")
        engine = str(settings.get("selected_engine") or "whisper_cpp")
        alignments = settings.get("alignment_by_engine", {})
        aligner = str(alignments.get(engine, "none")) if isinstance(alignments, dict) else "none"
        if task == "transcribe" and engine == "whisper_cpp" and aligner == "none":
            return "whisper"
        if task == "transcribe" and engine == "whisper_cpp" and aligner != "none":
            return "whisper_align"
        return "speech"

    def _reclaim_stale_stop_flags(self, input_path: str) -> None:
        """删掉这个媒体文件旁边、已经无主的 `.whisper_stop` 残留。

        停止标志由本页写在**输入媒体**旁边，正常路径上由子进程内的 watchdog 或
        `_force_kill_remaining` 删除——两者都要求对应进程还活着。GUI 与子进程同时
        被硬杀时，一个 0 字节文件就永久留在用户的媒体目录里，数量随会话增长，
        而系统临时目录的清扫器扫不到它。

        判据只认「`<本媒体文件名>.<32 位 hex token>.whisper_stop`」这一种形状，
        并排除当前仍在跑的 job token：只回收本程序自己写出、且确定已无主的文件。
        """
        media = Path(input_path)
        prefix = media.name + "."
        active = {str(job.get("job_token") or "") for job in self._jobs.values()}
        try:
            entries = list(os.scandir(media.parent))
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if not name.startswith(prefix) or not name.endswith(_STOP_FLAG_SUFFIX):
                continue
            token = name[len(prefix): -len(_STOP_FLAG_SUFFIX)]
            if not _JOB_TOKEN_RE.fullmatch(token) or token in active:
                continue
            self._unlink_quietly(Path(entry.path))

    def _launch_job(self, input_path: str) -> None:
        route = self._speech_route_kind()
        if route == "speech":
            self._launch_speech_job(input_path)
            return
        input_path = os.path.abspath(input_path)
        job_token = uuid.uuid4().hex
        # 清理可能残留的停止标志，避免新任务被旧标志立即中断。
        flag_path = _stop_flag_path(input_path, job_token)
        try:
            Path(flag_path).unlink(missing_ok=True)
        except Exception:
            pass
        self._reclaim_stale_stop_flags(input_path)

        snapshot = deepcopy(self._settings_snapshot or self.serialize_settings())
        # Every desktop task owns one directory under local_data/temp/whisper.
        # Keep the token in the filename too: older recovery code and a flat
        # legacy system-TEMP sweep can still identify files without trusting a
        # directory name supplied by an outside process.
        job_scratch = scratch_root() / job_token
        job_scratch.mkdir(parents=True, exist_ok=True)
        params_file = job_scratch / f"subforge_whisper_params_{job_token}_{os.getpid()}.json"
        params_file.write_text(
            json.dumps({
                key: snapshot.get(key, {})
                for key in (
                    "vad", "timestamp_repair", "srt_postprocess", "whisper_cli"
                )
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        args = self._build_args(
            input_path, job_token, str(params_file), str(job_scratch)
        )
        from whisper_transcribe.transcriber import _redact_command

        cmd_display = _redact_command([sys.executable, _SHIM_PATH, *args])
        prefix = f"[{Path(input_path).name}] "

        proc = QProcess(self)
        proc.setWorkingDirectory(str(_PROJECT_ROOT))
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUTF8", "1")
        proc.setProcessEnvironment(env)
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(self._on_stderr)
        proc.errorOccurred.connect(self._on_error_occurred)
        proc.finished.connect(self._on_finished)
        self._jobs[proc] = {
            "input": input_path,
            "stdout_buf": [],
            "stderr_residual": "",
            "started_at": time.time(),
            "prefix": prefix,
            "output_dir": str(Path(
                self._settings_snapshot.get("output") or Path(input_path).parent
            ).expanduser().resolve()),
            "output_format": self._settings_snapshot.get("whisper_cli", {}).get(
                "output_format", "srt"
            ),
            "stem": Path(input_path).stem,
            "settings": snapshot,
            "params_file": str(params_file),
            "scratch_dir": str(job_scratch),
            "job_token": job_token,
            "stop_requested": False,
            "watched": os.path.abspath(input_path) in self._watched_inputs,
            "monitor_retry_count": self._monitor_retry_counts.get(
                os.path.abspath(input_path), 0
            ),
            "speech_post_align": route == "whisper_align",
            "uses_new_gpu": False,
        }
        # Producers can launch a job without going through ``_start``, so the
        # session-wide bookkeeping has to happen here, not there.
        self._started_inputs.add(input_path)
        self._set_configuration_enabled(False)
        self._refresh_run_buttons()
        view = self._set_job_state(input_path, "running", progress=0)
        view["log"] = deque(maxlen=_MAX_JOB_LOG_LINES)
        view.pop("log_released", None)
        if self._log_scope == os.path.abspath(input_path):
            self._render_log_view()
        self._update_status_label()
        self._append_log(f"[命令] {cmd_display}", prefix=prefix, job=self._jobs[proc])
        proc.start(sys.executable, [_SHIM_PATH] + args)

    @staticmethod
    def _speech_request_payload(request: SpeechJobRequest) -> dict:
        return job_prep.speech_request_payload(request)

    @staticmethod
    def _speech_model_revision(model_id: str, model_directory: str) -> str:
        return job_prep.speech_model_revision(model_id, model_directory)

    @staticmethod
    def _speech_text_digest(text: str, source_cues: tuple[SourceCue, ...]) -> str:
        return job_prep.speech_text_digest(text, source_cues)

    @staticmethod
    def _speech_cues_from_srt(path: str) -> tuple[SourceCue, ...]:
        return job_prep.speech_cues_from_srt(path)

    @staticmethod
    def _freeze_alignment_locator(settings: dict, leases: list) -> dict:
        """Freeze an installed ASR model for long text; short jobs need only the aligner."""
        return job_prep.freeze_alignment_locator(settings, leases)

    def _launch_speech_job(
        self,
        input_path: str,
        *,
        existing_job: dict | None = None,
        source_srt: str = "",
        task_override: str | None = None,
    ) -> None:
        """Reserve the GPU slot while filesystem preflight runs off the GUI."""
        input_path = os.path.abspath(input_path)
        if not isinstance(self._speech_snapshot, dict):
            self._fail_speech_preflight(input_path, "当前会话没有冻结的语音设置", existing_job)
            return
        snapshot = deepcopy(self._speech_snapshot)
        settings_snapshot = deepcopy(self._settings_snapshot or {})
        task = _SpeechPreflightTask(
            lambda: WhisperTranscribePage._prepare_speech_job(
                input_path, snapshot, settings_snapshot, source_srt, task_override
            )
        )
        job = existing_job if existing_job is not None else {
            "input": input_path,
            "started_at": time.time(),
            "prefix": f"[{Path(input_path).name}] ",
            "job_token": uuid.uuid4().hex,
            "watched": input_path in self._watched_inputs,
            "monitor_retry_count": self._monitor_retry_counts.get(input_path, 0),
        }
        job.update({"settings": settings_snapshot, "uses_new_gpu": True,
                    "speech_preflight": True, "stop_requested": False,
                    "preflight_task": task,
                    "base_output": str(source_srt or "")})
        self._jobs[task] = job
        self._started_inputs.add(input_path)
        self._set_configuration_enabled(False)
        self._refresh_run_buttons()
        self._set_job_state(input_path, "running", progress=None, detail="正在检查语音模型与运行时")
        self._update_status_label()
        self.speech_backend_settings.set_component_status("正在后台检查模型与运行时…")
        self._append_log("[语音预检] 正在检查模型与运行时…", prefix=job["prefix"], job=job)
        task.signals.ready.connect(self._on_speech_preflight_ready)
        task.signals.finished.connect(_dispose_speech_task)
        task.signals.finished.connect(self._on_speech_resources_released)
        self.destroyed.connect(task.owner_destroyed)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(task.owner_destroyed)
        _ACTIVE_SPEECH_PREFLIGHTS.add(task)
        try:
            task.start()
        except Exception as error:
            self._jobs.pop(task, None)
            _ACTIVE_SPEECH_PREFLIGHTS.discard(task)
            task.prepare = None
            task.cancel()
            self._disconnect_speech_task(task)
            job.pop("preflight_task", None)
            job.pop("speech_preflight", None)
            self._fail_speech_preflight(input_path, f"无法启动后台预检：{error}", job)

    @staticmethod
    def _prepare_speech_job(
        input_path: str, snapshot: dict, settings_snapshot: dict,
        source_srt: str, task_override: str | None,
    ) -> dict:
        """Build the frozen request without reading or updating any QWidget."""
        return job_prep.prepare_speech_job(
            input_path, snapshot, settings_snapshot, source_srt, task_override,
            work_root=SPEECH_TEMP_DIR,
            freeze_locator=WhisperTranscribePage._freeze_alignment_locator,
            cues_from_srt=WhisperTranscribePage._speech_cues_from_srt,
            model_revision=WhisperTranscribePage._speech_model_revision,
            text_digest=WhisperTranscribePage._speech_text_digest,
            request_payload=WhisperTranscribePage._speech_request_payload,
        )

    def _on_speech_preflight_ready(self, task: _SpeechPreflightTask) -> None:
        job = self._jobs.pop(task, None)
        if job is None or sip.isdeleted(self):
            task.cancel()
            return
        input_path = job["input"]
        if task.cancelled.is_set() or job.get("stop_requested") or self._stop_requested:
            task.cancel()
            self._finished_count += 1
            self._set_job_state(input_path, "stopped")
            self._cleanup_job_runtime_artifacts(job)
            self._finish_job()
            return
        if task.error is not None:
            self.speech_backend_settings.set_component_status(f"预检失败：{task.error}")
            self._fail_speech_preflight(input_path, str(task.error), job)
            return
        prepared = task.result
        proc = None
        try:
            request = prepared["request"]
            work_dir = prepared["work_dir"]
            inputs = prepared["inputs"]
            job_id = request.job_id
            request_path = work_dir / "request.json"
            stop_path = work_dir / "stop.flag"
            output_dir = Path(request.output_directory)
            output_format = request.output_format
            media = Path(request.media_path)
            source_srt = str(job.get("base_output") or "")
            task_type, engine, aligner = request.task_type, request.engine, request.aligner
            self.speech_backend_settings.set_component_status("模型与运行时已通过校验并锁定到本次任务")
            from subforge_app.speech.protocol import SpeechEventReader

            proc = QProcess()
            task.bind_process(proc, stop_path)
            started_signal = getattr(proc, "started", None)
            if started_signal is not None:
                started_signal.connect(task.worker_started)
            proc.setWorkingDirectory(str(_PROJECT_ROOT))
            environment = QProcessEnvironment.systemEnvironment()
            environment.insert("PYTHONIOENCODING", "utf-8")
            environment.insert("PYTHONUTF8", "1")
            proc.setProcessEnvironment(environment)
            proc.readyReadStandardOutput.connect(self._on_stdout)
            proc.readyReadStandardError.connect(self._on_stderr)
            proc.errorOccurred.connect(self._on_error_occurred)
            proc.finished.connect(self._on_finished)
            proc.finished.connect(task.worker_finished)

            if inputs.get("online_fallback_srt"):
                job["online_fallback_srt"] = str(inputs["online_fallback_srt"])
            job.update(
                {
                    "stdout_buf": [],
                    "stderr_residual": "",
                    "output_dir": str(output_dir),
                    "output_format": output_format,
                    "stem": media.stem,
                    "settings": job["settings"],
                    "speech_request": request,
                    "speech_protocol": True,
                    "speech_event_reader": SpeechEventReader(job_id),
                    "speech_stdout_decoder": codecs.getincrementaldecoder("utf-8")("strict"),
                    "speech_events": [],
                    "speech_expected_seq": 0,
                    "speech_protocol_error": "",
                    "speech_terminal_type": "",
                    "speech_result_paths": (),
                    "speech_result_count": 0,
                    "speech_work_dir": str(work_dir),
                    "speech_request_path": str(request_path),
                    "speech_stop_path": str(stop_path),
                    "speech_job_id": job_id,
                    "leases": [task],
                    "uses_new_gpu": True,
                    "stop_requested": False,
                    "base_output": str(source_srt or ""),
                }
            )
            task.claimed = True
            task.result = {"leases": prepared["leases"], "work_dir": prepared["work_dir"]}
            job.pop("speech_preflight", None)
            job.pop("preflight_task", None)
            self._jobs[proc] = job
            self._started_inputs.add(input_path)
            self._set_configuration_enabled(False)
            self._refresh_run_buttons()
            view = self._set_job_state(input_path, "running", progress=None)
            view["log"] = deque(maxlen=_MAX_JOB_LOG_LINES)
            view.pop("log_released", None)
            if self._log_scope == os.path.abspath(input_path):
                self._render_log_view()
            self._update_status_label()
            self._append_log(
                f"[语音 worker] {task_type} · {engine} · {aligner} · {output_format}",
                prefix=str(job.get("prefix") or ""),
                job=job,
            )
            bootstrap = Path(__file__).resolve().parents[2] / "subforge_app" / "speech" / "worker_bootstrap.py"
            proc.start(
                sys.executable,
                ["-I", "-S", str(bootstrap), str(request_path), str(stop_path)],
            )
        except Exception as error:
            if proc is not None:
                self._jobs.pop(proc, None)
                proc.deleteLater()
            task.owner_destroyed()
            self.speech_backend_settings.set_component_status(f"预检失败：{error}")
            self._fail_speech_preflight(input_path, str(error), job)

    def _disconnect_speech_task(self, task):
        for signal, slot in ((self.destroyed, task.owner_destroyed),
                             (task.signals.ready, self._on_speech_preflight_ready),
                             (task.signals.finished, self._on_speech_resources_released)):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(task.owner_destroyed)
            except (TypeError, RuntimeError):
                pass
        task.error = None
        task.process = None

    def _on_speech_resources_released(self, task):
        retiring = task in self._speech_releasing
        for job in self._speech_retirement_jobs.pop(task, []):
            job.pop("speech_cleanup_waiting", None)
            self._cleanup_job_runtime_artifacts(job)
        self._speech_releasing.discard(task)
        self._disconnect_speech_task(task)
        if retiring:
            self._finish_job()

    def _fail_speech_preflight(
        self, input_path: str, message: str, existing_job: dict | None = None
    ) -> None:
        job = existing_job or {
            "input": input_path,
            "prefix": f"[{Path(input_path).name}] ",
            "job_token": uuid.uuid4().hex,
            "settings": deepcopy(self._settings_snapshot or {}),
            "stop_requested": False,
            "uses_new_gpu": False,
        }
        self._finished_count += 1
        base = str(job.get("base_output") or "")
        self._append_log(
            f"[失败] 语音任务预检失败：{message}"
            + (f"；已保留 Whisper 原始 SRT：{base}" if base else ""),
            prefix=str(job.get("prefix") or ""),
            job=job,
        )
        self._set_job_state(input_path, "failed", detail=message)
        self._cleanup_job_runtime_artifacts(job)
        self._finish_job()

    def _stop(self, immediate: bool = False) -> None:
        if not self._jobs and not self._pending_inputs and not self._pending_speech_alignments:
            return
        if self._stop_requested and not immediate:
            return
        # An immediate stop must go through even when a graceful one is already
        # pending: shutdown() arrives with the 3-second grace timer still armed,
        # and that timer will never fire once the app is gone -- returning here
        # left the whisper-cli tree alive and its temp WAV on disk.
        self._stop_requested = True
        had_pending_speech_alignments = bool(self._pending_speech_alignments)
        for input_path in self._pending_inputs:
            self._finished_count += 1
            self._set_job_state(input_path, "stopped")
        self._pending_inputs.clear()
        while self._pending_speech_alignments:
            pending = self._pending_speech_alignments.popleft()
            queued_job = pending["job"]
            queued_input = str(pending.get("input") or "")
            base_output = str(pending.get("base_output") or "")
            self._finished_count += 1
            self._set_job_state(queued_input, "stopped")
            self._append_log(
                f"[已停止] 未启动对齐；Whisper 原始 SRT 保留在 {base_output}",
                prefix=str(queued_job.get("prefix") or ""),
                job=queued_job,
            )
            self._cleanup_job_runtime_artifacts(queued_job)
        if self._auto_import_enabled:
            # 停止 closes the producer, and ``_on_scan_tick`` returns
            # immediately once it is closed.  Leaving the watcher "running"
            # meant the timer kept firing into a dead scan: new files were
            # never discovered again, while the button still read 停止监听 and
            # the status label still read 监听中.  Shut it down for real.
            self._stop_monitor(user_action=True)
        self._producer_close_requested = True
        self.status_label.setText("正在停止...")
        self._append_log("[停止] 请求终止所有转录进程...")
        for proc, job in self._jobs.items():
            input_path = job["input"]
            job["stop_requested"] = True
            if job.get("speech_preflight"):
                proc.cancel()
                continue
            flag_path = (
                str(job.get("speech_stop_path") or "")
                if job.get("speech_protocol")
                else _stop_flag_path(input_path, job["job_token"])
            )
            if not flag_path:
                continue
            try:
                Path(flag_path).write_text("", encoding="utf-8")
            except Exception as e:
                self._append_log(f"[停止] 无法创建停止标志: {e}")
        self._refresh_run_buttons()
        if immediate:
            self._force_kill_remaining()
        else:
            # 给子进程 3 秒优雅退出时间，超时再强制结束。
            QTimer.singleShot(3000, self._force_kill_remaining)
        if not self._jobs and (
            isinstance(self._speech_snapshot, dict) or had_pending_speech_alignments
        ):
            self._finish_job()

    def _force_kill_remaining(self) -> None:
        if not self._stop_requested:
            return
        for proc, job in list(self._jobs.items()):
            if job.get("speech_preflight"):
                proc.cancel()
                continue
            input_path = job["input"]
            flag_path = (
                str(job.get("speech_stop_path") or "")
                if job.get("speech_protocol")
                else _stop_flag_path(input_path, job["job_token"])
            )
            self._kill_process_tree(proc, job)
            if not job.get("speech_protocol"):
                self._cleanup_job_runtime_artifacts(job)

    def _kill_process_tree(self, proc: QProcess, job: dict | None = None) -> None:
        # ``job`` only routes the output: these lines belong to one task, and
        # without it they land in the merged buffer alone, so a user watching a
        # single task's view gets no feedback at all when they hit 停止.
        pid = int(proc.processId())
        if pid <= 0:
            try:
                proc.kill()
            except Exception:
                pass
            return
        prefix = str(job.get("prefix") or "") if isinstance(job, dict) else ""
        try:
            r = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, text=True, timeout=10,
                encoding="utf-8", errors="replace",
            )
            if r.stdout:
                self._append_log(r.stdout.rstrip(), prefix=prefix, job=job)
            if r.stderr:
                self._append_log(r.stderr.rstrip(), prefix=prefix, job=job)
        except Exception as e:
            self._append_log(f"[停止] taskkill 失败: {e}", prefix=prefix, job=job)
        try:
            proc.kill()
        except Exception:
            pass

    @staticmethod
    def _unlink_quietly(path: Path) -> bool:
        """Delete one runtime artifact, tolerating a writer that still holds it.

        On Windows a WAV can still be locked by an ffmpeg that was killed
        microseconds ago, and ``unlink`` raises ``PermissionError``. Letting that
        escape used to abort the whole cleanup -- and, from ``shutdown()``, the
        window's ``closeEvent`` -- leaving *more* residue than it removed. What
        survives here is collected by the next launch's sweep.
        """
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def _cleanup_job_runtime_artifacts(self, job: dict) -> None:
        preflight = job.pop("preflight_task", None)
        if preflight is not None:
            self._speech_releasing.add(preflight)
            preflight.cancel()
            return
        token = str(job.get("job_token") or "")
        if not token:
            return
        if job.get("speech_protocol"):
            for handle in job.get("leases", ()):
                if isinstance(handle, _SpeechPreflightTask) and not handle.resources_done.is_set():
                    self._speech_releasing.add(handle)
                    if not job.get("speech_cleanup_waiting"):
                        self._speech_retirement_jobs.setdefault(handle, []).append(job)
                        job["speech_cleanup_waiting"] = True
                    handle.release()
                    return
            stop_path = str(job.pop("speech_stop_path", "") or "")
            if stop_path:
                self._unlink_quietly(Path(stop_path))
            speech_job_id = str(job.get("speech_job_id") or "")
            output_dir = Path(str(job.get("output_dir") or ""))
            if speech_job_id and output_dir.is_dir():
                task_token = uuid.uuid5(uuid.NAMESPACE_URL, speech_job_id).hex
                self._unlink_quietly(
                    output_dir / f"subforge-whisper-{task_token}.tmp_whisper"
                )
                for lock_path in output_dir.glob("*.whisper.lock"):
                    try:
                        payload = json.loads(lock_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if payload.get("job_id") == speech_job_id:
                        self._unlink_quietly(lock_path)
            work_dir_value = str(job.pop("speech_work_dir", "") or "")
            if work_dir_value:
                try:
                    speech_root = Path(SPEECH_TEMP_DIR).resolve()
                    work_dir = Path(work_dir_value).resolve()
                    work_dir.relative_to(speech_root)
                    if work_dir != speech_root:
                        diagnostics_dir = str(job.get("speech_diagnostics_dir") or "")
                        recognized_text = str(job.get("speech_recognized_text_path") or "")
                        preserve_diagnostics = False
                        if diagnostics_dir and recognized_text:
                            try:
                                resolved_diagnostics = Path(diagnostics_dir).resolve(strict=True)
                                resolved_text = Path(recognized_text).resolve(strict=True)
                                resolved_diagnostics.relative_to(speech_root)
                                resolved_text.relative_to(work_dir)
                                preserve_diagnostics = (
                                    resolved_diagnostics == work_dir and resolved_text.is_file()
                                )
                            except (OSError, RuntimeError, ValueError):
                                preserve_diagnostics = False
                        if preserve_diagnostics:
                            for owned_file in (
                                Path(str(job.get("speech_request_path") or "")),
                                work_dir / "speech-decoded.wav",
                            ):
                                if owned_file:
                                    try:
                                        owned_file.resolve(strict=False).relative_to(work_dir)
                                        self._unlink_quietly(owned_file)
                                    except (OSError, RuntimeError, ValueError):
                                        pass
                        else:
                            shutil.rmtree(work_dir, ignore_errors=True)
                except (OSError, RuntimeError, ValueError):
                    pass
            for lease in reversed(job.pop("leases", []) or []):
                try:
                    if not isinstance(lease, _SpeechPreflightTask):
                        lease.release()
                except Exception:
                    logger.exception("[speech:lease] Failed to release a speech package lease")
            return
        input_path = str(job.get("input") or "")
        if input_path:
            self._unlink_quietly(Path(_stop_flag_path(input_path, token)))
        params_file = str(job.get("params_file") or "")
        if params_file:
            self._unlink_quietly(Path(params_file))
        stubborn = 0
        scratch_dir = Path(str(job.get("scratch_dir") or scratch_root() / token))
        # The flat root fallback is for tasks created by older builds and for
        # focused unit-level cleanup.  New jobs only create files in scratch_dir.
        candidates = list(scratch_dir.glob(f"whisper_in_{token}_*.wav"))
        candidates.extend(scratch_root().glob(f"whisper_in_{token}_*.wav"))
        candidates.extend(
            path
            for path in scratch_dir.glob(f"subforge_whisper_output_{token}_*.*")
            if is_job_output_scratch(path, token)
        )
        candidates.extend(
            path
            for path in scratch_root().glob(f"subforge_whisper_output_{token}_*.*")
            if is_job_output_scratch(path, token)
        )
        for temporary in candidates:
            if not self._unlink_quietly(temporary):
                stubborn += 1
        try:
            scratch_dir.rmdir()
        except OSError:
            # A locked WAV or an unknown file keeps the directory for the next
            # ownership-aware sweep; never recursively remove this boundary.
            pass
        if stubborn:
            self._append_log(
                f"[清理] {stubborn} 个临时音频仍被占用，将在下次启动时清理",
                prefix=str(job.get("prefix") or ""),
                job=job,
            )
        output_dir = Path(str(job.get("output_dir") or ""))
        if not output_dir.is_dir():
            return
        for lock_path in output_dir.glob("*.whisper.lock"):
            try:
                payload = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if payload.get("job_id") == token:
                self._unlink_quietly(lock_path)

    def _sweep_orphan_temp_artifacts(self, *, quiet: bool = False) -> None:
        """Collect scratch files from runs that never got to clean up after themselves."""
        result = self._run_orphan_temp_sweep(
            [str(job.get("job_token") or "") for job in self._jobs.values()]
        )
        if result is not None:
            self._report_orphan_temp_sweep(result, quiet=quiet)

    @staticmethod
    def _run_orphan_temp_sweep(protected_tokens: list[str]):
        """真正干活的那一半：只碰文件系统，不碰任何控件，可以在工作线程上跑。"""
        try:
            return sweep_orphan_temp_artifacts(
                scratch_root(), protected_tokens=protected_tokens
            )
        except OSError:
            return None

    def _report_orphan_temp_sweep(self, result, *, quiet: bool = False) -> None:
        """把清扫结果写进日志。必须在 GUI 线程上跑。"""
        if result.removed_files and not quiet:
            self._append_log(
                f"[清理] 已删除 {result.removed_files} 个残留的临时音频/参数文件，"
                f"释放 {result.freed_bytes / 1024 / 1024:.1f} MB"
            )

    def _start_orphan_temp_sweep_async(self) -> None:
        """把启动时的那一次清扫挪到 QThreadPool 上。

        `sweep_orphan_temp_artifacts` 要 glob 整个 %TEMP%，耗时随目录里的条目数
        线性增长（本机实测 500 项 1.6ms / 2000 项 9.3ms / 8000 项 49.8ms /
        20000 项 121ms，冷缓存约十倍），而 %TEMP% 只会越攒越多——它是一颗随使用
        时间变长的启动延迟。清扫本身只碰文件系统，不读任何控件，天然适合挪走。

        回调里必须先查 `sip.isdeleted`：清扫跑在后台的这段时间里窗口完全可能已经
        关掉，那时候往一个已析构的控件上 `_append_log` 是 C++ 侧的野指针。
        """
        protected_tokens = [
            str(job.get("job_token") or "") for job in self._jobs.values()
        ]
        protected_speech_job_ids = [
            str(job.get("speech_job_id") or "")
            for job in self._jobs.values()
            if job.get("speech_job_id")
        ]
        task = _SweepTask(protected_tokens, protected_speech_job_ids)
        # 引用故意挂在模块级集合上而不是 self 上：QRunnable 交给线程池之后
        # Python 侧没有强引用就会在 run() 之前被回收，而这一页本身随时可能先关掉。
        # 摘引用的那一步跑在 GUI 线程（信号是队列连接），不会和 add 打架。
        _ACTIVE_SWEEP_TASKS.add(task)
        task.signals.finished.connect(self._on_orphan_temp_sweep_finished)
        task.signals.finished.connect(lambda *_: _ACTIVE_SWEEP_TASKS.discard(task))
        QThreadPool.globalInstance().start(task)

    def _on_orphan_temp_sweep_finished(self, result) -> None:
        if sip.isdeleted(self):
            return
        speech_removed: tuple[str, ...] = ()
        if isinstance(result, tuple) and len(result) == 2:
            result, speech_removed = result
        if result is not None:
            self._report_orphan_temp_sweep(result)
        if speech_removed:
            self._append_log(
                f"[清理] 已回收 {len(speech_removed)} 个超过 24 小时且已无进程的语音任务目录"
            )

    def shutdown(self) -> None:
        """Stop background work before the owning main window closes."""
        if not self._build_finished:
            # 子页还没补完就关窗（见 `MainWindow.closeEvent`）。监听、转录任务和
            # 元数据探测都只能从子页控件发起，这一页此刻只有骨架，必然没有后台
            # 工作要停。而下面每一步都要读子页控件，硬跑就是一串 AttributeError
            # / KeyError——PyQt5 里槽里逃出来的异常是 qFatal + abort，收尾会整个
            # 断在这里。
            return
        self._stop_monitor(user_action=False)
        if self._jobs or self._pending_speech_alignments:
            self._append_log("[退出] 转录进行中，终止所有进程...")
            self._stop(immediate=True)
        # 这里曾经再清扫一次 %TEMP%（本机实测 0.027 秒，冷缓存下能到 0.29 秒），
        # 整段压在关窗的 GUI 线程上。删掉不会漏掉任何东西：`temp_cleanup` 的判据
        # 是「owner 进程已死 + 超过保留时长」，本来就是为「等下一次启动再回收」
        # 设计的，而下一次启动的清扫已经挪到线程池上（见 `finish_build`）。
        # 关窗时正在跑的转录，其残留也只有等进程真的退出才判得了死。
        self._metadata_probe_queue.clear()
        for worker in tuple(self._metadata_probe_workers):
            finished = worker.wait(int((_METADATA_PROBE_TIMEOUT_SEC + 1) * 1000))
            is_running = getattr(worker, "isRunning", lambda: not finished)
            if finished or not is_running():
                self._metadata_probe_workers.discard(worker)

    def _maybe_emit_producer_closed(self) -> None:
        """Emit the producer terminal event once all running jobs have drained."""
        if (
            self._producer_close_requested
            and not self._jobs
            and not self._pending_inputs
            and not self._pending_speech_alignments
            and not self._speech_releasing
            and not self._external_producers
            and not self._producer_closed_emitted
        ):
            self._producer_closed_emitted = True
            self._transcription_session_active = False
            self._refresh_text_commands()
            self._append_log("[pipeline] watched-folder producer session closed")
            self.producer_closed.emit()

    def _on_stdout(self) -> None:
        proc = self.sender()
        if not isinstance(proc, QObject):
            return
        job = self._jobs.get(proc)
        if job is None:
            return
        raw_data = bytes(proc.readAllStandardOutput())
        if job.get("speech_protocol"):
            self._feed_speech_stdout_bytes(job, raw_data)
        else:
            data = raw_data.decode("utf-8", "replace")
            job["stdout_buf"].append(data)

    def _feed_speech_stdout_bytes(self, job: dict, raw_data: bytes, *, final: bool = False) -> None:
        decoder = job.get("speech_stdout_decoder")
        if decoder is None:
            job["speech_protocol_error"] = "speech stdout decoder is missing"
            return
        try:
            data = decoder.decode(raw_data, final=final)
        except UnicodeDecodeError as error:
            job["speech_protocol_error"] = f"speech stdout is not valid UTF-8: {error}"
            return
        if data:
            self._consume_speech_stdout(job, data)

    def _consume_speech_stdout(self, job: dict, data: str) -> None:
        if not data:
            return
        reader = job.get("speech_event_reader")
        if reader is None:
            job["speech_protocol_error"] = "speech protocol reader is missing"
            return
        try:
            events = reader.feed(data)
        except Exception as error:
            job["speech_protocol_error"] = str(error)
            return
        self._consume_speech_events(job, events)

    def _consume_speech_events(self, job: dict, events) -> None:
        request = job.get("speech_request")
        if not isinstance(request, SpeechJobRequest):
            job["speech_protocol_error"] = "speech request is missing"
            return
        expected_seq = int(job.get("speech_expected_seq", 0))
        for event in events:
            if not isinstance(event, dict):
                job["speech_protocol_error"] = "speech event is not an object"
                return
            sequence = event.get("seq")
            if type(sequence) is not int or sequence != expected_seq + 1:
                job["speech_protocol_error"] = "speech event sequence is not contiguous"
                return
            expected_seq = sequence
            event_type = event.get("type")
            if event.get("schema_version") != 1 or event.get("job_id") != request.job_id:
                job["speech_protocol_error"] = "speech event identity is invalid"
                return
            if job.get("speech_terminal_type"):
                job["speech_protocol_error"] = "speech event arrived after terminal result"
                return
            if event_type == "result":
                job["speech_result_count"] = int(job.get("speech_result_count", 0)) + 1
                outputs = event.get("outputs")
                if job["speech_result_count"] != 1 or not isinstance(outputs, list) or len(outputs) != 1:
                    job["speech_protocol_error"] = "speech result must list one committed output"
                    return
                output_path = outputs[0]
                if not isinstance(output_path, str) or not os.path.isabs(output_path):
                    job["speech_protocol_error"] = "speech result output path is not absolute"
                    return
                try:
                    candidate = Path(output_path).resolve(strict=True)
                    target_parent = Path(str(job.get("output_dir") or "")).resolve(strict=True)
                    target_stem = Path(request.media_path).stem
                except (OSError, RuntimeError, ValueError):
                    job["speech_protocol_error"] = "speech result output is unavailable"
                    return
                expected_extension = "." + request.output_format.casefold()
                if request.task_type == "align" and request.aligner == "qwen3_forced_aligner":
                    target_suffix = "qwen3-aligned"
                elif request.engine == "qwen3_asr":
                    target_suffix = request.model_id
                else:
                    target_suffix = "speech-result"
                expected_base = f"{target_stem}.{target_suffix}"
                candidate_base = candidate.name[: -len(expected_extension)] if candidate.name.casefold().endswith(expected_extension) else ""
                expected_name = candidate_base == expected_base or bool(
                    re.fullmatch(re.escape(expected_base) + r"_\d+", candidate_base)
                )
                if (
                    not candidate.is_file()
                    or candidate.parent != target_parent
                    or candidate.suffix.casefold() != expected_extension
                    or not expected_name
                ):
                    job["speech_protocol_error"] = "speech result is outside the frozen output target"
                    return
                if request.text_path:
                    try:
                        if candidate == Path(request.text_path).resolve(strict=False):
                            job["speech_protocol_error"] = "speech result would replace its source text"
                            return
                    except (OSError, RuntimeError):
                        job["speech_protocol_error"] = "speech source text path is invalid"
                        return
                base_output = str(job.get("base_output") or "")
                if base_output:
                    try:
                        if candidate == Path(base_output).resolve(strict=False):
                            job["speech_protocol_error"] = "speech result would replace the retained base SRT"
                            return
                    except (OSError, RuntimeError):
                        job["speech_protocol_error"] = "base SRT path is invalid"
                        return
                job["speech_result_paths"] = (str(candidate),)
                job["speech_terminal_type"] = "result"
            elif event_type == "error":
                job["speech_recognition_complete"] = event.get("recognition_complete") is True
                details = event.get("message") or event.get("code") or "speech worker failed"
                job["speech_worker_error"] = str(details)[:500]
                diagnostics_dir = event.get("diagnostics_dir")
                recognized_path = event.get("recognized_text_path")
                if isinstance(diagnostics_dir, str) and isinstance(recognized_path, str):
                    try:
                        expected_dir = Path(str(job.get("speech_work_dir") or "")).resolve(strict=True)
                        reported_dir = Path(diagnostics_dir).resolve(strict=True)
                        reported_text = Path(recognized_path).resolve(strict=True)
                        reported_text.relative_to(expected_dir)
                        if reported_dir == expected_dir and reported_text.is_file():
                            job["speech_diagnostics_dir"] = str(expected_dir)
                            job["speech_recognized_text_path"] = str(reported_text)
                    except (OSError, RuntimeError, ValueError):
                        pass
                job["speech_terminal_type"] = "error"
            elif event_type == "cancelled":
                job["speech_terminal_type"] = "cancelled"
            elif event_type in {"started", "stage", "progress", "warning"}:
                if job.get("stop_requested") or self._stop_requested:
                    continue
                stage_names = {
                    "preflight": "校验组件", "decoding": "读取完整音轨",
                    "inference": "准备推理", "qwen_transcribe": "加载识别模型",
                    "qwen_locate_text": "加载定位模型", "locating": "定位原文",
                    "qwen_align_cues": "生成字幕时间", "alignment": "生成字幕时间",
                    "publish": "保存字幕",
                    "segmenting": "规划完整音轨片段", "recognizing": "识别语音",
                    "aligning": "生成字幕时间", "qwen_align_transcriptions": "准备生成字幕时间",
                    "publishing": "保存字幕",
                }
                if event_type in {"stage", "progress"}:
                    label = stage_names.get(event.get("stage"), "处理语音")
                    current, total = event.get("current"), event.get("total")
                    progress = None
                    if event_type == "progress" and type(current) is int and type(total) is int and total > 0:
                        rate = event.get("sample_rate")
                        if type(rate) is int and rate > 0:
                            def clock(samples):
                                seconds = samples // rate
                                return f"{seconds // 60:02d}:{seconds % 60:02d}"
                            label += f" {clock(current)} / {clock(total)}"
                            if "start_sample" in event and "end_sample" in event:
                                label += f" · 当前 {clock(event['start_sample'])}–{clock(event['end_sample'])}"
                            ratio = current / total
                            aligning = event.get("stage") == "aligning"
                            timed = request.aligner != "none"
                            progress = min(99, int(70 + 25 * ratio if aligning else (70 if timed else 95) * ratio))
                        else:
                            label += f" {current}/{total} 段"
                    self._set_job_state(str(job.get("input") or ""), "running", detail=label, progress=progress)
                    feedback = getattr(self, "text_feedback_label", None)
                    if feedback is not None and request.task_type == "align":
                        feedback.setText(f"{Path(request.media_path).name} · {label}")
                if event_type == "stage":
                    stage = event.get("stage")
                    if isinstance(stage, str):
                        self._append_log(
                            f"[语音阶段] {stage_names.get(stage, stage)}",
                            prefix=str(job.get("prefix") or ""),
                            job=job,
                        )
            else:
                job["speech_protocol_error"] = "unknown speech event type"
                return
        job["speech_expected_seq"] = expected_seq

    def _on_stderr(self) -> None:
        proc = self.sender()
        if not isinstance(proc, QObject):
            return
        job = self._jobs.get(proc)
        if job is None:
            return
        data = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
        self._consume_stderr(job, data)

    def _consume_stderr(self, job: dict, data: str) -> None:
        """Append complete stderr lines while retaining a cross-chunk residual."""
        data = str(job.get("stderr_residual") or "") + data
        if "\n" not in data:
            job["stderr_residual"] = data
            return
        complete, residual = data.rsplit("\n", 1)
        job["stderr_residual"] = residual
        for line in complete.split("\n"):
            self._append_stderr_line(job, line)

    def _flush_stderr_residual(self, job: dict) -> None:
        self._append_stderr_line(job, str(job.pop("stderr_residual", "") or ""))

    def _inspect_duplicate_output(self, output_path: str, job: dict) -> dict | None:
        settings = job.get("settings", {})
        settings = settings if isinstance(settings, dict) else {}
        path_key = _input_key(output_path)
        if not bool(settings.get("duplicate_warning_enabled", True)):
            self._duplicate_warning_outputs.pop(path_key, None)
            return None
        try:
            threshold = min(
                1000,
                max(1, int(settings.get("duplicate_warning_threshold", 10))),
            )
        except (TypeError, ValueError, OverflowError):
            threshold = 10
        output_format = str(job.get("output_format") or "srt").lower()
        try:
            spans = _duplicate_output_spans(
                output_path, output_format, threshold
            )
        except Exception as exc:
            logger.exception(
                "[whisper:duplicate_check] 检查输出重复字幕失败 | path=%s", output_path
            )
            self._append_log(
                f"[重复字幕检查] 读取输出失败，仍保留正常流程：{exc}",
                prefix=str(job.get("prefix") or ""),
                job=job,
            )
            self._duplicate_warning_outputs.pop(path_key, None)
            return None

        if not spans:
            self._duplicate_warning_outputs.pop(path_key, None)
            return None
        run_counts = [end - start for start, end in spans]
        ranges = format_ordinal_spans(spans)
        warning = {
            "threshold": threshold,
            "count": max(run_counts),
            "run_count": len(run_counts),
            "ranges": ranges,
            "format": output_format,
        }
        self._duplicate_warning_outputs[path_key] = warning
        logger.warning(
            "[whisper:duplicate_warning] 暂停自动导入 | path=%s | format=%s | "
            "threshold=%s | longest_run=%s | duplicate_runs=%s | ranges=%s",
            output_path,
            output_format,
            threshold,
            warning["count"],
            warning["run_count"],
            ranges,
        )
        self._append_log(
            "[重复字幕警告] 输出中存在连续 "
            f"{warning['count']} 条相同文本（阈值 >{threshold}）；"
            f"位置：{ranges}；已保留输出文件并暂停该文件的自动导入翻译。",
            prefix=str(job.get("prefix") or ""),
            job=job,
        )
        return warning

    def _append_stderr_line(self, job: dict, line: str) -> None:
        # A terminal CRLF leaves one CR after splitting on LF. A bare trailing
        # CR still contains the final redraw and must not erase it.
        if line.endswith("\r"):
            line = line[:-1]
        line = line.rsplit("\r", 1)[-1]
        if line:
            self._append_log(line, prefix=str(job.get("prefix") or ""), job=job)
        else:
            return
        progress_match = _PROGRESS_RE.search(line)
        if progress_match is None:
            return
        input_path = str(job.get("input") or "")
        if not input_path:
            # ``_job_view("")`` would key a phantom entry on the working
            # directory; no list row can ever match it.
            return
        progress = int(progress_match.group(1))
        view = self._job_view(input_path)
        if view.get("progress") != progress:
            view["progress"] = progress
            self._refresh_input_list_texts()

    def _on_error_occurred(self, error: QProcess.ProcessError) -> None:
        proc = self.sender()
        if not isinstance(proc, QObject):
            return
        job = self._jobs.get(proc)
        if job is None:
            return
        if error != QProcess.ProcessError.FailedToStart:
            job["process_error"] = _process_error_name(error)
            self._append_log(
                f"[进程错误] {_process_error_name(error)}，等待进程终态",
                prefix=str(job.get("prefix") or ""),
                job=job,
            )
            return
        self._jobs.pop(proc, None)
        if isinstance(proc, QProcess):
            data = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
            self._consume_stderr(job, data)
        self._flush_stderr_residual(job)
        if job.get("speech_protocol"):
            job["speech_worker_error"] = "语音 worker 启动失败"
            job["speech_start_error"] = True
            self._finish_speech_process(job, 1)
            if isinstance(proc, QProcess):
                proc.deleteLater()
            return
        self._finished_count += 1
        self._append_log(
            f"[失败] 进程启动失败: {_process_error_name(error)}",
            prefix=str(job.get("prefix") or ""),
            job=job,
        )
        self._set_job_state(
            str(job.get("input") or ""), "failed", detail="进程启动失败"
        )
        if not job.get("speech_post_align"):
            self._requeue_watched_input(job)
        self._cleanup_job_runtime_artifacts(job)
        self._finish_job()
        if isinstance(proc, QProcess):
            proc.deleteLater()

    def _on_finished(self) -> None:
        proc = self.sender()
        if not isinstance(proc, QObject):
            return
        job = self._jobs.pop(proc, None)
        if job is None:
            return

        code = proc.exitCode()
        input_path = job["input"]
        prefix = str(job.get("prefix") or "")
        if job.get("speech_protocol"):
            if isinstance(proc, QProcess):
                remaining = bytes(proc.readAllStandardOutput())
                self._feed_speech_stdout_bytes(job, remaining)
            self._feed_speech_stdout_bytes(job, b"", final=True)
            if isinstance(proc, QProcess):
                remaining_stderr = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
                self._consume_stderr(job, remaining_stderr)
            self._flush_stderr_residual(job)
            self._finish_speech_process(job, code)
            if isinstance(proc, QProcess):
                proc.deleteLater()
            return
        # finished 可能在最后一次 readyReadStandardOutput 之前触发（Windows 上常见），
        # 主动排空残留 stdout，避免漏掉 CLI 末行 print(out) 的输出路径。
        if isinstance(proc, QProcess):
            remaining = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
            if remaining:
                job["stdout_buf"].append(remaining)
            remaining_stderr = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
            self._consume_stderr(job, remaining_stderr)
        self._flush_stderr_residual(job)
        out_lines = "".join(job["stdout_buf"]).strip().splitlines()
        out_path = out_lines[-1] if out_lines else ""
        resolved_path = self._resolve_existing_output(
            out_path,
            input_path,
            job["started_at"],
            output_dir=job.get("output_dir"),
            fmt=job.get("output_format"),
        )

        stopped = bool(job.get("stop_requested"))
        if job.get("speech_post_align") and not stopped and code == 0 and resolved_path:
            job["base_output"] = resolved_path
            self._append_log(
                f"[Whisper 基础结果] 已生成并保留原始 SRT：{resolved_path}；开始外部对齐",
                prefix=prefix,
                job=job,
            )
            self._cleanup_job_runtime_artifacts(job)
            self._pending_speech_alignments.append(
                {
                    "input": input_path,
                    "job": job,
                    "base_output": resolved_path,
                }
            )
            if isinstance(proc, QProcess):
                proc.deleteLater()
            self._try_start_next()
            self._update_status_label()
            return

        self._finished_count += 1

        if stopped:
            self._append_log("[已停止] 不触发后续自动化", prefix=prefix, job=job)
            self._set_job_state(str(job.get("input") or ""), "stopped")
        elif code == 0 and resolved_path:
            self._append_log(f"[完成] 输出: {resolved_path}", prefix=prefix, job=job)
            if out_path and out_path != resolved_path:
                self._append_log(f"[完成] 原始路径: {out_path}", prefix=prefix, job=job)
            warning = self._inspect_duplicate_output(resolved_path, job)
            detail = ""
            if warning is not None:
                count = int(warning["count"])
                detail = f"暂停自动导入：连续 {count} 条相同文本"
            self._set_job_state(
                str(job.get("input") or ""), "done", detail=detail
            )
            self._successful_outputs.append(resolved_path)
            if resolved_path.lower().endswith(".srt"):
                self.subtitle_source_discovered.emit(resolved_path, str(input_path), "")
            self.transcribe_finished.emit(resolved_path)
        elif code == 0:
            self._append_log(
                f"[失败] 退出码 0 但未找到输出文件；stdout 末行: {out_path or '(空)'}",
                prefix=prefix,
                job=job,
            )
            self._set_job_state(str(job.get("input") or ""), "failed", detail="未找到输出")
        else:
            self._append_log(f"[失败] 退出码 {code}", prefix=prefix, job=job)
            self._set_job_state(str(job.get("input") or ""), "failed", detail=f"退出码 {code}")

        if not job.get("speech_post_align") and not stopped and not (code == 0 and resolved_path):
            self._requeue_watched_input(job)
        elif not job.get("speech_post_align") and code == 0 and resolved_path:
            normalized_input = os.path.abspath(input_path)
            self._monitor_retry_counts.pop(normalized_input, None)
            self._monitor_retry_paths.discard(normalized_input)

        self._cleanup_job_runtime_artifacts(job)
        self._finish_job()
        if isinstance(proc, QProcess):
            proc.deleteLater()

    def _finish_speech_process(self, job: dict, exit_code: int) -> None:
        for handle in job.get("leases", ()):
            if isinstance(handle, _SpeechPreflightTask) and handle.error:
                job["speech_worker_error"] = handle.error
                job["speech_start_error"] = True
        stopped = bool(job.get("stop_requested"))
        if not stopped:
            reader = job.get("speech_event_reader")
            try:
                if reader is None:
                    raise ValueError("speech protocol reader is missing")
                reader.finish()
            except Exception as error:
                job["speech_protocol_error"] = job.get("speech_protocol_error") or str(error)

        self._finished_count += 1
        input_path = str(job.get("input") or "")
        if (not stopped and job.get("speech_recognition_complete")
                and isinstance(job.get("speech_request"), SpeechJobRequest)
                and job["speech_request"].task_type == "transcribe"
                and job["speech_request"].engine == "qwen3_asr"):
            self._qwen_retry_sources[_input_key(input_path)] = job["speech_request"].job_id
        prefix = str(job.get("prefix") or "")
        base_output = str(job.get("base_output") or "")
        if stopped or job.get("speech_terminal_type") == "cancelled":
            self._append_log(
                "[已停止] 语音任务已取消；不触发后续自动化"
                + (f"；Whisper 原始 SRT 保留在 {base_output}" if base_output else ""),
                prefix=prefix,
                job=job,
            )
            self._set_job_state(input_path, "stopped")
        else:
            protocol_error = str(job.get("speech_protocol_error") or "")
            result_paths = tuple(job.get("speech_result_paths") or ())
            terminal_type = str(job.get("speech_terminal_type") or "")
            output_path = str(result_paths[0]) if len(result_paths) == 1 else ""
            valid_success = (
                exit_code == 0
                and not protocol_error
                and terminal_type == "result"
                and int(job.get("speech_result_count", 0)) == 1
                and bool(output_path)
                and os.path.isfile(output_path)
            )
            if valid_success:
                self._qwen_retry_sources.pop(_input_key(input_path), None)
                self._append_log(f"[完成] 输出: {output_path}", prefix=prefix, job=job)
                warning = self._inspect_duplicate_output(output_path, job)
                detail = (
                    f"暂停自动导入：连续 {int(warning['count'])} 条相同文本"
                    if warning is not None
                    else ""
                )
                self._set_job_state(input_path, "done", detail=detail)
                self._successful_outputs.append(output_path)
                if output_path.lower().endswith(".srt"):
                    self.subtitle_source_discovered.emit(output_path, input_path, "")
                self.transcribe_finished.emit(output_path)
            else:
                details = str(job.get("speech_worker_error") or "") if job.get("speech_start_error") else protocol_error or str(job.get("speech_worker_error") or "")
                if not details:
                    details = (
                        f"worker 退出码 {exit_code}"
                        if exit_code != 0
                        else "worker 未提供一份有效的最终结果"
                    )
                diagnostics_note = ""
                recognized_text_path = str(job.get("speech_recognized_text_path") or "")
                diagnostics_dir = str(job.get("speech_diagnostics_dir") or "")
                if recognized_text_path:
                    description = "完整识别文本" if job.get("speech_recognition_complete") else "已识别片段文本（未覆盖完整音轨）"
                    diagnostics_note = f"；已保留{description}：{recognized_text_path}"
                elif diagnostics_dir:
                    diagnostics_note = f"；诊断文件夹：{diagnostics_dir}"
                self._append_log(
                    f"[失败] 语音任务未完成：{details}"
                    + diagnostics_note
                    + (f"；Whisper 原始 SRT 保留在 {base_output}" if base_output else ""),
                    prefix=prefix,
                    job=job,
                )
                self._set_job_state(input_path, "failed", detail=details)
                fallback = str(job.get("online_fallback_srt") or "")
                if fallback and os.path.isfile(fallback):
                    self._append_log("[提示] Qwen 生成时间失败，已使用原在线字幕输出", prefix=prefix, job=job)
                    self._set_job_state(input_path, "done", detail="已回退原在线字幕")
                    self._successful_outputs.append(fallback)
                    self.subtitle_source_discovered.emit(fallback, input_path, "")
                    self.transcribe_finished.emit(fallback)

        self._cleanup_job_runtime_artifacts(job)
        self._finish_job()

    def _requeue_watched_input(self, job: dict) -> None:
        if (
            not job.get("watched")
            or job.get("stop_requested")
            or not self._auto_import_enabled
        ):
            return
        retry_count = int(job.get("monitor_retry_count", 0)) + 1
        if retry_count > _MAX_MONITOR_RETRIES:
            self._append_log(
                "[自动导入] 已达到重试上限，不再重试",
                prefix=str(job.get("prefix") or ""),
                job=job,
            )
            return
        path = os.path.abspath(job["input"])
        try:
            stat = os.stat(path)
        except OSError:
            return
        now = time.time()
        retry_after = now + _MONITOR_RETRY_BACKOFF_SEC * (2 ** (retry_count - 1))
        self._monitor_snapshot.discard(path)
        self._started_inputs.discard(path)
        self._monitor_retry_paths.add(path)
        self._monitor_retry_counts[path] = retry_count
        self._pending_monitor_files[path] = (
            stat.st_size,
            stat.st_mtime_ns,
            now,
            retry_count,
            retry_after,
        )
        self._append_log(
            f"[自动导入] 输入可能仍在写入，计划第 {retry_count} 次重试",
            prefix=str(job.get("prefix") or ""),
            job=job,
        )
        self._schedule_pending_monitor_file_check()

    def _finish_job(self) -> None:
        if self._batch_drained and not (self._jobs or self._pending_inputs or self._pending_speech_alignments or self._speech_releasing):
            self._maybe_emit_producer_closed()
            self._refresh_run_buttons()
            return
        self._update_status_label()

        if self._pending_inputs and not self._stop_requested:
            self._try_start_next()

        if self._jobs or self._pending_inputs or self._pending_speech_alignments or self._speech_releasing:
            self._update_status_label()
            return

        # 「停止」只对刚刚排空的这一批生效，复位点必须在这里。此前唯一的复位点是
        # ``_start`` 的全量重置分支，而外部生产者（在线视频页「下载并立即转录」）
        # 挂住会话时 ``_maybe_emit_producer_closed`` 不会关闭它，那条分支就再也走不到：
        # 后续文件仍会入队开跑，但 ``batch_finished`` 不再发出（SRT 进不了自动翻译队列）、
        # 槽位占满后的文件永久卡在 ``_pending_inputs``、三个设置子页锁死，不重启无法恢复。
        stopped = self._stop_requested
        self._batch_drained = True
        self._stop_requested = False
        self._refresh_run_buttons()
        if not self._auto_import_enabled:
            self._set_configuration_enabled(True)
        # A killed job's WAV can outlive the per-job cleanup by a few hundred
        # milliseconds of Windows file locking; the drain is the natural retry.
        self._sweep_orphan_temp_artifacts(quiet=True)
        if stopped:
            values = list(self._attempt_outcomes.values())
            summary = f"已停止 · 成功 {values.count('done')}，失败 {values.count('failed')}，未完成 {values.count('stopped')}"
            self.status_label.setText(summary)
            self._append_log(f"[批量] {summary}")
        else:
            values = list(self._attempt_outcomes.values())
            succeeded, failed = values.count("done"), values.count("failed")
            cancelled = values.count("stopped")
            if failed and not succeeded:
                summary = f"转录失败 · 失败 {failed}"
            elif failed:
                summary = f"已结束 · 成功 {succeeded}，失败 {failed}"
            elif cancelled:
                summary = f"已停止 · 成功 {succeeded}，未完成 {cancelled}"
            else:
                summary = f"已完成 · 成功 {succeeded}"
            self.status_label.setText(summary)
            self._append_log(f"[批量] {summary}（已处理 {self._finished_count}/{self._total_count}）")
            delivered = getattr(self, "_delivered_output_count", 0)
            outputs = self._successful_outputs[delivered:]
            self._delivered_output_count = len(self._successful_outputs)
            if outputs:
                self.batch_finished.emit(list(outputs))
            if self._auto_import_enabled:
                self._append_log(
                    "[pipeline] transcription sub-batch temporarily complete; "
                    "watched folder remains active awaiting files"
                )
        # A watched-folder session remains open after an empty sub-batch.
        # Manual batches and explicitly stopped producers close here instead.
        if not self._auto_import_enabled and not self._external_producers:
            self._producer_close_requested = True
        self._maybe_emit_producer_closed()
        self._refresh_run_buttons()

    def _set_configuration_enabled(self, enabled: bool) -> None:
        self.output_edit.setEnabled(enabled)
        self.save_btn.setEnabled(enabled)
        self._refresh_text_commands()
        controls = getattr(self, "speech_backend_settings", None)
        if controls is not None:
            controls.engine_combo.setEnabled(enabled)
        for key in ("settings", "qwen-settings", "text-settings", "quality", "advanced"):
            # `defer_subpages=True` 时子页是一步一轮事件循环补上来的（见
            # `build_step`）。补建期间关窗会走到 `shutdown` -> `_stop_monitor` ->
            # 这里，那时候这三页可能一个都还没有。子页不存在就没有东西要禁用，
            # 直接跳过；用下标会在关窗路径上抛 KeyError，而 PyQt5 对槽里逃出来的
            # 异常是 qFatal + abort，整个收尾就此中断。
            subpage = self._subpages.get(key)
            if subpage is not None:
                subpage.setEnabled(enabled)

    def _resolve_existing_output(
        self,
        out_path: str,
        input_path: str,
        started_at: float,
        *,
        output_dir: str | None = None,
        fmt: str | None = None,
    ) -> str:
        if out_path and os.path.isfile(out_path):
            return str(Path(out_path).resolve())

        if not input_path:
            return ""

        inp = Path(input_path)
        resolved_output_dir = Path(
            output_dir if output_dir is not None else self.output_edit.text().strip() or inp.parent
        )
        if not resolved_output_dir.is_dir():
            return ""

        resolved_fmt = fmt or self.output_format_combo.currentText().strip() or "srt"
        search_ext = OUTPUT_FORMAT_EXTENSIONS.get(resolved_fmt, f".{resolved_fmt}")
        input_stem = inp.stem
        candidates = []
        for path in resolved_output_dir.glob(f"*{search_ext}"):
            if path.stem == input_stem or path.stem.startswith(f"{input_stem}_"):
                try:
                    if path.stat().st_mtime >= started_at - 2:
                        candidates.append(path)
                except OSError:
                    pass

        if not candidates:
            return ""

        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return str(candidates[0].resolve())


def _wrap(layout) -> QWidget:
    w = QWidget()
    w.setLayout(layout)
    layout.setContentsMargins(0, 0, 0, 0)
    return w
