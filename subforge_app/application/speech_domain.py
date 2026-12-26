"""Speech-to-subtitle domain of the WinUI host.

Business rules are the product's own: the legacy Whisper path runs the same
``whisper_transcribe.py`` shim with the same arguments, the new backends run the same
isolated speech worker from a request frozen by :mod:`subforge_app.speech.job_prep`
(the function the Qt page also uses), component leases are taken the same way, and
output rules are unchanged. What this module adds is only the Qt-free orchestration:

* background threads (process readers, lease-owning preflight threads) never change state;
  they put plain tuples in a queue and only :meth:`SpeechDomain.tick` (host thread) applies
  them;
* :meth:`SpeechDomain.stop` (shutdown step) answers ``True`` only when every subprocess has
  exited and every package lease has been released.

The preflight, process and prepare hooks are injectable so tests never touch real components,
models, GPUs or subprocesses.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.redaction import redact_text
from subforge_app.frontend_bridge.protocol import ProtocolError

from . import speech_params
from .handoff import notice_fields
from .routing import DomainRegistration

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SHIM_PATH = PROJECT_ROOT / "whisper_transcribe.py"
BOOTSTRAP_PATH = PROJECT_ROOT / "subforge_app" / "speech" / "worker_bootstrap.py"

MEDIA_EXTENSIONS = frozenset({".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac", ".webm", ".mp4", ".mkv", ".mov"})
MAX_ITEMS = 200
MAX_PATHS_PER_CALL = 200
EVENTS_PER_TICK = 400
LOG_LINES = 80
MERGED_LOG_LINES = 1000
LOG_LINE_CHARS = 400
STOP_GRACE_SECONDS = 3.0
SNAPSHOT_INTERVAL_SECONDS = 0.4
PROGRESS_RE = re.compile(r"progress\s*=\s*(\d+)\s*%")
MAX_ITEM_LOG_LINES = 500
ITEM_LOG_REPLY_LINES = 300
MAX_RETAINED_ITEM_LOGS = 60
MAX_AUDIO_TRACK = 101
MONITOR_STABILITY_SECONDS = 3.0
MONITOR_MAX_RETRIES = 3
MONITOR_RETRY_BACKOFF_SECONDS = 2.0
MONITOR_MIN_INTERVAL = 5
MONITOR_MAX_INTERVAL = 3600
MONITOR_SCAN_BATCH = 2  # files whose readability is probed per scan (a probe may take seconds)
MONITOR_CHECK_SECONDS = 1.0
MONITOR_TRIGGERS = ("被动（目录变化事件）", "主动（定时扫描）", "双保险")
MAX_TEXT_CHARS = 262_144

STATE_LABELS = {"waiting": "等待", "preflight": "检查组件", "running": "转录中", "done": "完成",
                "failed": "失败", "stopped": "已停止"}
ENGINES = (("whisper_cpp", "Whisper.cpp"), ("qwen3_asr", "Qwen3-ASR"))
STAGE_NAMES = {
    "preflight": "校验组件", "decoding": "读取完整音轨", "inference": "准备推理",
    "qwen_transcribe": "加载识别模型", "qwen_locate_text": "加载定位模型", "locating": "定位原文",
    "qwen_align_cues": "生成字幕时间", "alignment": "生成字幕时间", "publish": "保存字幕",
    "segmenting": "规划完整音轨片段", "recognizing": "识别语音", "aligning": "生成字幕时间",
    "qwen_align_transcriptions": "准备生成字幕时间", "publishing": "保存字幕",
}
INSTALL_HINT = "请在左侧“组件”页安装。"
#: Whisper language codes offered in the language box (the same list the Qt page uses); free text is still accepted. C-H03.
WHISPER_LANGUAGES = ("auto", "en", "zh", "ja", "ko", "fr", "de", "es", "pt", "ru", "it", "ar", "th", "vi", "id")
BACKEND_HINTS = {"auto": "优先使用 GPU（whisper-cuda 组件），失败时回退 CPU", "cuda": "优先使用 GPU，失败时回退 CPU", "cpu": "仅使用 CPU"}
FAILURE_COMPONENTS = "components_missing"
FAILURE_PREFLIGHT = "preflight_failed"
FAILURE_EXIT = "process_exit"
FAILURE_OTHER = "failed"


def classify_failure(detail: str) -> str:
    """C-H01: a stable code for why an item failed, so a front end can offer the right next step ("前往组件页").

    A missing component, model or runtime is recognised by the install hint or by the wording of the resolvers' refusals
    (the same texts the Qt page shows); everything else stays a plain failure.
    """
    text = str(detail or "")
    if INSTALL_HINT in text or (any(word in text for word in ("未找到", "不可用", "尚未安装", "未安装", "缺少")) and any(
            word in text for word in ("组件", "模型", "运行时", "FFmpeg", "whisper-cli"))):
        return FAILURE_COMPONENTS
    if text.startswith("预检失败"):
        return FAILURE_PREFLIGHT
    if text.startswith("退出码") or "worker 退出码" in text:
        return FAILURE_EXIT
    return FAILURE_OTHER


def progress_overall(items: list[dict[str, Any]]) -> dict[str, Any]:
    """C-H07: finished / total of everything in the queue (a watched folder that keeps adding files grows ``total``).

    ``percent`` counts a running item by its own progress, so the bar moves between two completions; it is ``None`` while
    nothing has started (the front end then shows an indeterminate or empty bar).
    """
    counted = [item for item in items if item.get("kind", "transcribe") != "direct"]
    total = len(counted)
    done = sum(1 for item in counted if item.get("state") in {"done", "failed", "stopped"})
    if total == 0:
        return {"done": 0, "total": 0, "percent": None}
    partial = sum(min(max(int(item.get("progress") or 0), 0), 100) / 100 for item in counted if item.get("state") == "running")
    started = done or partial or any(item.get("state") in {"preflight", "running"} for item in counted)
    percent = round(min(100.0, (done + partial) * 100 / total), 1) if started else None
    return {"done": done, "total": total, "percent": percent}


def _safe(text: object, limit: int = LOG_LINE_CHARS) -> str:
    return redact_text(str(text))[:limit]


def _default_media_probe(path: str) -> bool:
    """Is this media file complete enough to read? ffprobe's duration check when FFmpeg is installed
    (manifest lookup only, no payload read), otherwise a byte sample like the Qt page."""
    ffprobe = None
    try:
        from subforge_app.components import configured_component_resolver

        resolution = configured_component_resolver().resolve("ffmpeg")
        if resolution.available:
            ffprobe = next((item for item in resolution.files if item.name.casefold() == "ffprobe.exe"), None)
    except Exception:
        ffprobe = None
    if ffprobe is not None and ffprobe.is_file():
        try:
            result = subprocess.run(
                [str(ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0
    try:
        with open(path, "rb") as media:
            sample = media.read(4096)
        return bool(sample) and any(sample)
    except OSError:
        return False


def _qt_file_watcher() -> Any:
    from PyQt5.QtCore import QFileSystemWatcher

    return QFileSystemWatcher()


# ---------------------------------------------------------------------------------------------
# process plumbing (no Qt)
# ---------------------------------------------------------------------------------------------
class SubprocessHandle:
    """One child process whose output is pumped into a sink by background threads."""

    def __init__(self, argv: list[str], *, cwd: str, env: dict[str, str], sink: Callable[[tuple], None], key: str) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.popen = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=flags)
        self.pid = int(self.popen.pid)
        self._sink = sink
        self._key = key
        self._supervisor = threading.Thread(target=self._supervise, name="speech-process", daemon=True)
        self._supervisor.start()

    def _pump(self, stream: Any, tag: str) -> None:
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                self._sink((tag, self._key, chunk))
        except (OSError, ValueError):
            pass

    def _supervise(self) -> None:
        readers = [threading.Thread(target=self._pump, args=(self.popen.stdout, "out"), daemon=True),
                   threading.Thread(target=self._pump, args=(self.popen.stderr, "err"), daemon=True)]
        for reader in readers:
            reader.start()
        code = self.popen.wait()
        for reader in readers:
            reader.join(timeout=10)
        self._sink(("exit", self._key, int(code)))

    def is_alive(self) -> bool:
        return self._supervisor.is_alive()

    def kill_tree(self) -> None:
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.pid)], capture_output=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
        try:
            self.popen.kill()
        except OSError:
            pass

    def wait(self, timeout: float) -> bool:
        self._supervisor.join(timeout)
        return not self._supervisor.is_alive()


class SpeechResourceTask:
    """Owns the package leases of one speech job on the thread that acquired them.

    ``PackageLease`` locks are thread-owned, so the preparing thread stays alive until
    :meth:`release` and releases the leases itself (after the OS process tree is gone).
    """

    def __init__(self, prepare: Callable[[], dict], on_ready: Callable[["SpeechResourceTask"], None],
                 on_done: Callable[["SpeechResourceTask"], None]) -> None:
        self.prepare = prepare
        self._on_ready = on_ready
        self._on_done = on_done
        self.result: dict | None = None
        self.error: str | None = None
        self.claimed = False
        self.cancelled = threading.Event()
        self.released = threading.Event()
        self.resources_done = threading.Event()
        self.process_tree: Any = None
        self.stop_path: str | None = None

    def start(self) -> None:
        threading.Thread(target=self._run, name="speech-preflight", daemon=True).start()

    def cancel(self) -> None:
        self.cancelled.set()
        if self.stop_path:
            try:
                Path(self.stop_path).touch()
            except OSError:
                pass
        if not self.claimed:
            self.release()

    def attach_process(self, pid: int, stop_path: str) -> None:
        """Gate the worker: own its process tree first, then let it start (``start.flag``)."""
        from subforge_app.windows_job import WindowsPidJob

        self.stop_path = str(stop_path)
        self.process_tree = WindowsPidJob(pid)
        Path(self.stop_path).with_name("start.flag").touch()

    def release(self) -> None:
        self.released.set()

    def _run(self) -> None:
        try:
            if not self.cancelled.is_set():
                try:
                    self.result = self.prepare()
                except Exception as error:
                    self.error = str(error)
                finally:
                    self.prepare = None  # type: ignore[assignment]
            self._on_ready(self)
            if self.result is not None:
                self.released.wait()
        finally:
            if self.process_tree is not None:
                try:
                    self.process_tree.terminate_and_wait()
                except Exception:
                    logger.exception("语音进程树未能确认退出")
                self.process_tree = None
            if self.result is not None:
                for lease in reversed(self.result.get("leases", [])):
                    try:
                        lease.release()
                    except Exception:
                        logger.exception("Failed to release speech preflight lease")
                if not self.claimed:
                    shutil.rmtree(self.result["work_dir"], ignore_errors=True)
            self.prepare = None  # type: ignore[assignment]
            self.result = None
            self.resources_done.set()
            self._on_done(self)


# ---------------------------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------------------------
@dataclass
class SpeechItem:
    item_id: str
    path: str
    kind: str = "transcribe"  # transcribe | align | direct (an existing SRT written out as is)
    text_path: str = ""
    state: str = "waiting"
    detail: str = ""
    progress: int | None = None
    output_path: str = ""
    warning: str = ""
    handoff: str = ""
    #: The frozen text of an alignment pair (file, pasted or preview text). Never sent to the front end.
    text_input: dict | None = None
    text_source: str = ""  # "file" | "paste" | "preview"
    watched: bool = False
    #: An online subtitle whose timing Qwen regenerates; the original stays as the fallback (O07).
    fallback_srt: str = ""
    online_origin: bool = False
    #: Why the item failed (:func:`classify_failure`) and the current step of a running item, apart from ``detail``.
    error_code: str = ""
    stage_label: str = ""

    def view(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id, "path": self.path, "name": Path(self.path).name, "kind": self.kind,
            "text_path": self.text_path, "text_source": self.text_source,
            "text_label": (Path(self.text_path).name if self.text_path else
                           {"paste": "手动输入的文本", "preview": "当前预览原文"}.get(self.text_source, "")),
            "state": self.state, "state_label": STATE_LABELS.get(self.state, self.state),
            "detail": self.detail, "progress": self.progress, "output_path": self.output_path,
            "warning": self.warning, "handoff": self.handoff, "watched": self.watched,
            "can_import": self.state == "done" and self.output_path.lower().endswith(".srt"),
            # C-H01: the next step a front end may offer on the row ("components" = open the component page), the failure's
            # code, and the step of a running item (``detail`` keeps the same text for older front ends).
            "action": "components" if self.state == "failed" and self.error_code == FAILURE_COMPONENTS else "",
            "error_code": self.error_code if self.state == "failed" else "",
            "stage_label": self.stage_label if self.state in {"preflight", "running"} else "",
        }


@dataclass
class _Job:
    item: SpeechItem
    route: str  # whisper | speech
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float = field(default_factory=time.time)
    stage: str = "transcribe"  # second stage of whisper_align is "align"
    phase: str = "starting"  # starting | preparing | running | releasing
    proc: Any = None
    task: SpeechResourceTask | None = None
    stop_requested: bool = False
    stop_deadline: float | None = None
    kill_sent: bool = False
    stdout_parts: list[str] = field(default_factory=list)
    stderr_residual: str = ""
    # legacy whisper
    params_file: str = ""
    scratch_dir: str = ""
    stop_flag: str = ""
    post_align: bool = False
    # speech worker
    request: Any = None
    work_dir: str = ""
    reader: Any = None
    decoder: Any = None
    expected_seq: int = 0
    terminal_type: str = ""
    result_count: int = 0
    result_path: str = ""
    protocol_error: str = ""
    worker_error: str = ""
    start_error: bool = False
    diagnostics_dir: str = ""
    recognized_text_path: str = ""
    base_output: str = ""
    output_dir: str = ""
    output_format: str = "srt"
    pending_outcome: tuple | None = None
    last_progress_label: str = ""
    recognition_complete: bool = False


@dataclass
class _Run:
    mode: str  # transcribe | align
    route: str  # whisper | whisper_align | speech
    whisper: dict[str, Any]
    speech_snapshot: dict[str, Any]
    auto_translate: bool
    parallel: int
    pending: deque = field(default_factory=deque)
    jobs: dict[str, _Job] = field(default_factory=dict)
    stop_requested: bool = False
    outcomes: dict[str, str] = field(default_factory=dict)
    summary: str = ""


def _default_ffmpeg() -> str:
    from subforge_app.components import configured_component_resolver

    resolution = configured_component_resolver().resolve("ffmpeg")
    if not resolution.available:
        raise ValueError("FFmpeg 组件不可用，请先在组件管理中准备 FFmpeg。" + INSTALL_HINT)
    ffmpeg = next((path for path in resolution.files if path.name.casefold() == "ffmpeg.exe"), None)
    if ffmpeg is None or not ffmpeg.is_file():
        raise ValueError("FFmpeg 组件缺少 ffmpeg.exe。" + INSTALL_HINT)
    return str(ffmpeg.resolve())


def default_preflight_checks(whisper: dict[str, Any], speech: dict[str, Any], mode: str) -> list[dict[str, Any]]:
    """Structured component/model/GPU checks. Reads only manifests and sizes (resolvers)."""
    checks: list[dict[str, Any]] = []

    def add(check_id: str, title: str, ok: bool, message: str, *, severity: str | None = None) -> None:
        checks.append({"id": check_id, "title": title, "ok": ok, "message": message,
                       "severity": severity or ("ok" if ok else "error")})
        if not ok and INSTALL_HINT in message:
            checks[-1]["action"] = "components"  # C-H01: the check names what is missing; the component page installs it

    def guard(check_id: str, title: str, function: Callable[[], tuple[bool, str]]) -> None:
        try:
            ok, message = function()
        except Exception as error:  # a resolver refusing is a failed check, not a crash
            ok, message = False, _safe(error, 200)
        add(check_id, title, ok, message if ok else f"{message} {INSTALL_HINT}".strip())

    engine = str(speech.get("selected_engine") or "whisper_cpp")
    aligner = str(speech.get("alignment_by_engine", {}).get(engine, "none"))
    if mode == "align":
        aligner = "qwen3_forced_aligner"
    uses_worker = mode == "align" or engine == "qwen3_asr" or aligner != "none"
    if engine == "whisper_cpp" and mode != "align":
        def whisper_cli() -> tuple[bool, str]:
            from whisper_transcribe import paths

            executable = paths.resolve_executables(None, str(whisper.get("backend") or "auto"))[0]
            return (os.path.isfile(executable), "已找到 whisper-cli。" if os.path.isfile(executable) else "未找到 whisper-cli 组件。")

        def whisper_model() -> tuple[bool, str]:
            from whisper_transcribe import paths

            model = paths.resolve_model(str(whisper.get("whisper_cli", {}).get("model") or ""))
            return (os.path.isfile(model), "已找到 Whisper 模型。" if os.path.isfile(model) else "未找到 Whisper 模型文件。")

        guard("whisper_cli", "Whisper 组件", whisper_cli)
        guard("whisper_model", "Whisper 模型", whisper_model)
        if whisper.get("vad", {}).get("enabled", True):
            def vad_model() -> tuple[bool, str]:
                from whisper_transcribe import paths

                model = paths.resolve_vad_model(str(whisper.get("vad", {}).get("model") or ""))
                return (bool(model) and os.path.isfile(model), "已找到 VAD 模型。" if model and os.path.isfile(model) else "未找到 VAD 模型。")

            guard("vad_model", "VAD 模型", vad_model)

        def gpu_component() -> tuple[bool, str]:
            from subforge_app.components import configured_component_resolver

            found = configured_component_resolver().resolve("whisper-cuda").path is not None
            return True, "已安装 CUDA 版 Whisper，可使用 GPU。" if found else "未安装 CUDA 版 Whisper，将使用 CPU。"

        try:
            ok, message = gpu_component()
        except Exception as error:
            ok, message = True, f"无法判断 GPU 组件：{_safe(error, 120)}"
        add("gpu", "GPU 可用性", ok, message, severity="info")
    if engine == "qwen3_asr" and mode != "align":
        qwen = speech.get("qwen3_asr", {})

        def asr_model() -> tuple[bool, str]:
            from subforge_app.components.speech_models import resolve_speech_model

            resolve_speech_model(str(qwen.get("model_id") or ""), user_override=str(qwen.get("model_directory_override") or ""))
            return True, "识别模型已安装。"

        guard("qwen_model", "Qwen3-ASR 模型", asr_model)
    if aligner != "none":
        def aligner_model() -> tuple[bool, str]:
            from subforge_app.components.speech_models import resolve_speech_model

            resolve_speech_model("qwen3-forced-aligner-0.6b", user_override=str(
                speech.get("qwen3_forced_aligner", {}).get("model_directory_override") or ""))
            return True, "对齐模型已安装。"

        guard("aligner_model", "Qwen 对齐模型", aligner_model)
    if uses_worker:
        profile = str(speech.get("qwen3_asr", {}).get("runtime_profile") or "qwen-transformers-4.57.6")

        def runtime() -> tuple[bool, str]:
            from subforge_app.speech.runtime import resolve_runtime

            resolve_runtime(profile)
            return True, "语音运行时已安装。"

        guard("runtime", "语音运行时", runtime)
        add("gpu", "GPU 可用性", True,
            "检测到 NVIDIA 驱动。" if shutil.which("nvidia-smi") else "未检测到 NVIDIA 驱动（nvidia-smi），运行时可能使用 CPU 或失败。",
            severity="info" if shutil.which("nvidia-smi") else "warning")
    if engine == "whisper_cpp" and mode != "align" and aligner == "none":
        # The legacy shim resolves ffmpeg itself.
        def ffmpeg() -> tuple[bool, str]:
            from whisper_transcribe import paths

            path = paths.resolve_ffmpeg()
            return (os.path.isfile(path), "已找到 FFmpeg。" if os.path.isfile(path) else "未找到 FFmpeg 组件。")
    else:
        def ffmpeg() -> tuple[bool, str]:
            _default_ffmpeg()
            return True, "已找到 FFmpeg。"

    guard("ffmpeg", "FFmpeg 组件", ffmpeg)
    return checks


# ---------------------------------------------------------------------------------------------
# the domain
# ---------------------------------------------------------------------------------------------
class SpeechDomain:
    def __init__(
        self,
        *,
        settings: Any,
        accepts_tasks: Callable[[], bool],
        translation_handoff: Any = None,
        process_factory: Callable[..., Any] = SubprocessHandle,
        prepare: Callable[..., dict] | None = None,
        preflight_checks: Callable[[dict, dict, str], list[dict]] = default_preflight_checks,
        ffmpeg_resolver: Callable[[], str] = _default_ffmpeg,
        work_root: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        python_executable: str | None = None,
        watcher_factory: Callable[[], Any] | None = None,
        monitor_probe: Callable[[str], bool] | None = None,
        monitor_stability_seconds: float = MONITOR_STABILITY_SECONDS,
        monitor_thread_factory: Callable[..., Any] = threading.Thread,
    ) -> None:
        self._settings = settings
        self._accepts_tasks = accepts_tasks
        self._handoff = translation_handoff
        self._process_factory = process_factory
        self._prepare_hook = prepare
        self._preflight_checks = preflight_checks
        self._ffmpeg_resolver = ffmpeg_resolver
        self._work_root = work_root
        self._clock = clock
        self._python = python_executable or sys.executable
        self._items: dict[str, SpeechItem] = {}
        self._order: list[str] = []
        self._run: _Run | None = None
        self._events: "queue.SimpleQueue[tuple]" = queue.SimpleQueue()
        self._log: deque[str] = deque(maxlen=MERGED_LOG_LINES)
        self._revision = 0
        self._dirty = False
        self._force = False
        self._last_emit = -1e9
        self._pending_events: list[dict[str, Any]] = []
        self._last_summary = ""
        # per-file logs (S14) and the Qwen "retry the subtitle timing" sources (S09)
        self._item_logs: dict[str, deque[str]] = {}
        self._retry_sources: dict[str, str] = {}
        # folder monitoring (S06)
        self._watcher_factory = watcher_factory
        self._monitor_probe = monitor_probe or _default_media_probe
        self._monitor_stability = float(monitor_stability_seconds)
        self._monitor_thread_factory = monitor_thread_factory
        self._monitor: dict[str, Any] | None = None
        self._monitor_thread: Any = None
        self._monitor_cancel = threading.Event()

    # ---- registration ---------------------------------------------------------------------
    def registration(self) -> DomainRegistration:
        methods = {
            "speech.state": self.state,
            "speech.add_files": self.add_files,
            "speech.add_alignment": self.add_alignment,
            "speech.remove": self.remove,
            "speech.clear": self.clear,
            "speech.get_params": self.get_params,
            "speech.update_params": self.update_params,
            "speech.preflight": self.preflight,
            "speech.start": self.start,
            "speech.stop": self.stop_request,
            "speech.import_subtitle": self.import_subtitle,
            "speech.reset_advanced": self.reset_advanced,
            "speech.retry_timing": self.retry_timing,
            "speech.direct_output": self.direct_output,
            "speech.preview_source": self.preview_source,
            "speech.log": self.log_view,
            "speech.clear_log": self.clear_log,
            "speech.monitor_start": self.monitor_start,
            "speech.monitor_stop": self.monitor_stop,
        }
        return DomainRegistration(
            name="speech",
            prefixes=("speech.",),
            methods=methods,
            side_effect_methods=frozenset({
                "speech.add_files", "speech.add_alignment", "speech.remove", "speech.clear",
                "speech.update_params", "speech.start", "speech.stop", "speech.import_subtitle",
                "speech.reset_advanced", "speech.retry_timing", "speech.direct_output", "speech.clear_log",
                "speech.monitor_start", "speech.monitor_stop",
            }),
            tick=self.tick,
            bootstrap=self.bootstrap,
            stop=self.stop,
            close=self.close,
            busy=lambda: self._run is not None,
        )

    def bootstrap(self) -> dict[str, Any]:
        return {"snapshot": self._snapshot(), "params": self.params_view()}

    # ---- queue ----------------------------------------------------------------------------
    def _mark(self, force: bool = False) -> None:
        self._dirty = True
        self._force = self._force or force
        self._revision += 1

    def state(self, payload: dict | None = None) -> dict[str, Any]:
        return self._snapshot()

    def _find(self, path: str) -> SpeechItem | None:
        key = os.path.normcase(os.path.abspath(path))
        return next((item for item in self._items.values()
                     if os.path.normcase(os.path.abspath(item.path)) == key and item.kind == "transcribe"), None)

    def add_files(self, payload: dict) -> dict[str, Any]:
        paths = payload.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS_PER_CALL:
            raise ProtocolError("invalid_argument", f"请选择 1 到 {MAX_PATHS_PER_CALL} 个音视频文件。")
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        for raw in paths:
            outcome = self._add_one(raw)
            if isinstance(outcome, SpeechItem):
                added.append(outcome.item_id)
            else:
                skipped.append(outcome)
        run = self._run
        if run is not None and run.mode == "transcribe" and not run.stop_requested:
            for item_id in added:
                run.pending.append(item_id)
            self._pump()
        if added:
            self._mark(force=True)
        return {"added": added, "skipped": skipped, "snapshot": self._snapshot()}

    def _add_one(self, raw: Any) -> SpeechItem | dict[str, str]:
        def skip(code: str, message: str) -> dict[str, str]:
            return {"path": raw if isinstance(raw, str) and len(raw) <= 260 else "", "code": code, "message": message}

        if not isinstance(raw, str) or not raw or len(raw) > 1024 or "\x00" in raw:
            return skip("invalid_path", "文件路径无效。")
        path = Path(raw)
        if not path.is_absolute():
            return skip("invalid_path", "需要完整的文件路径。")
        if path.suffix.lower() not in MEDIA_EXTENSIONS:
            return skip("unsupported_type", "不是支持的音视频文件。")
        if not path.is_file():
            return skip("file_not_found", "找不到该文件或无法访问。")
        if self._find(raw) is not None:
            return skip("already_added", "该文件已在列表中。")
        if len(self._items) >= MAX_ITEMS:
            return skip("queue_full", f"列表已达到 {MAX_ITEMS} 项上限。")
        item = SpeechItem(uuid.uuid4().hex, str(path))
        self._items[item.item_id] = item
        self._order.append(item.item_id)
        return item

    def enqueue_external(self, path: str, *, start: bool = False) -> dict[str, Any]:
        """Hand-off entry for downloaded media (online domain); never raises."""
        try:
            outcome = self._add_one(path)
            if isinstance(outcome, SpeechItem):
                item = outcome
                self._mark(force=True)
            elif outcome["code"] == "already_added":
                item = self._find(path)
            else:
                return {"queued": False, "started": False, "message": outcome["message"]}
            run = self._run
            if start and item is not None and run is not None and self._accepts_tasks():
                if item.item_id in self._active_ids():
                    return {"queued": True, "started": True, "message": "该文件已在正在进行的转录队列中。"}
                if run.mode == "transcribe" and not run.stop_requested and item.state in {"waiting", "failed", "stopped"}:
                    run.pending.append(item.item_id)
                    self._pump()
                    self._mark(force=True)
                    return {"queued": True, "started": True, "message": "已加入正在进行的转录队列。"}
            if start and item is not None and self._run is None and self._accepts_tasks():
                try:
                    self.start({"item_ids": [item.item_id]})
                    return {"queued": True, "started": True, "message": "已加入语音转字幕并开始转录。"}
                except ProtocolError as error:
                    return {"queued": True, "started": False, "message": f"已加入语音转字幕队列，但未能开始转录：{error.message}"}
            return {"queued": True, "started": False, "message": "已加入语音转字幕队列。"}
        except Exception:
            logger.exception("加入语音队列失败")
            return {"queued": False, "started": False, "message": "加入语音转字幕队列失败。"}

    def _preview_text_input(self) -> dict:
        """The current translation preview's original text (frozen now, like the Qt dialog does)."""
        from subforge_app.speech.text_input import validate_text_input

        provider = getattr(self._handoff, "preview_source", None)
        if not callable(provider):
            raise ValueError("翻译工作台不可用，无法读取当前预览原文。")
        return validate_text_input(provider())

    def preview_source(self, payload: dict | None = None) -> dict[str, Any]:
        """S10: describe (never return) the text the translation preview would give an alignment."""
        try:
            value = self._preview_text_input()
        except ValueError as error:
            return {"available": False, "message": _safe(error, 200), "line_count": 0, "title": ""}
        return {"available": True, "message": "已读取当前预览原文。", "line_count": len(value["source_cues"]) or
                len([line for line in value["text"].splitlines() if line.strip()]),
                "title": Path(value["text_path"]).name if value["text_path"] else ""}

    def _text_input_from(self, payload: dict) -> tuple[dict, str]:
        """``(frozen text input, source kind)`` for an alignment pair: file, pasted text or the preview."""
        from subforge_app.speech.text_input import read_text_input, validate_text_input

        source = payload.get("text_source")
        if source is None:  # earlier clients: a plain text file path
            source = {"kind": "file", "text_path": payload.get("text_path")}
        if not isinstance(source, dict):
            raise ProtocolError("invalid_argument", "请选择文本来源：SRT/TXT 文件、粘贴全文或当前预览原文。")
        kind = source.get("kind")
        try:
            if kind == "file":
                path = source.get("text_path")
                if not isinstance(path, str) or not path:
                    raise ValueError("请同时选择音视频文件和 SRT/TXT 文本。")
                return read_text_input(path), "file"
            if kind == "paste":
                text = source.get("text")
                if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
                    raise ValueError("请粘贴与视频语音一致的原文（不超过 262144 个字符）。")
                return validate_text_input({"text": text}), "paste"
            if kind == "preview":
                return self._preview_text_input(), "preview"
        except (ValueError, OSError, UnicodeError) as error:
            raise ProtocolError("invalid_argument", _safe(error, 300)) from None
        raise ProtocolError("invalid_argument", "未知的文本来源。")

    def add_alignment(self, payload: dict) -> dict[str, Any]:
        """Pair one media file with explicit text (SRT/TXT file, pasted text or the preview) for Qwen alignment."""
        from subforge_app.speech.job_prep import input_key

        media = payload.get("media_path")
        if not isinstance(media, str):
            raise ProtocolError("invalid_argument", "请同时选择音视频文件和 SRT/TXT 文本。")
        path = Path(media)
        if not path.is_absolute() or path.suffix.lower() not in MEDIA_EXTENSIONS or not path.is_file():
            raise ProtocolError("invalid_argument", "请选择存在的音视频文件。")
        text_input, kind = self._text_input_from(payload)
        key = input_key(str(path))
        existing = next((item for item in self._items.values()
                         if item.kind == "align" and input_key(item.path) == key), None)
        if existing is not None:
            if existing.item_id in self._active_ids() or existing.state in {"preflight", "running"}:
                raise ProtocolError("task_running", "此视频正在处理中，请等待完成后再修改文本。")
            item = existing  # the pairing is replaced, like the Qt dialog does
            item.state, item.detail, item.progress, item.output_path, item.warning, item.handoff = "waiting", "", None, "", "", ""
        else:
            if len(self._items) >= MAX_ITEMS:
                raise ProtocolError("queue_full", f"列表已达到 {MAX_ITEMS} 项上限。")
            item = SpeechItem(uuid.uuid4().hex, str(path), kind="align")
            self._items[item.item_id] = item
            self._order.append(item.item_id)
        item.text_input, item.text_source = text_input, kind
        item.text_path = text_input["text_path"] if kind == "file" else ""
        self._mark(force=True)
        return {"added": [item.item_id], "skipped": [], "replaced": existing is not None, "snapshot": self._snapshot()}

    def direct_output(self, payload: dict) -> dict[str, Any]:
        """S11: write an existing SRT out unchanged (original timing) and optionally hand it to translation."""
        from subforge_app.speech.text_input import read_text_input

        if self._run is not None:
            raise ProtocolError("task_running", "转录正在进行，请等待结束后再直接输出。")
        source = payload.get("path")
        if not isinstance(source, str) or not Path(source).is_absolute() or Path(source).suffix.lower() != ".srt":
            raise ProtocolError("invalid_argument", "直接输出请选择 SRT 字幕。")
        try:
            read_text_input(source)
        except (ValueError, OSError, UnicodeError) as error:
            raise ProtocolError("invalid_argument", _safe(error, 300)) from None
        directory = payload.get("output_dir")
        if directory is not None and not isinstance(directory, str):
            raise ProtocolError("invalid_argument", "输出目录无效。")
        original = Path(source).resolve()
        output = original
        try:
            if directory and directory.strip():
                destination = Path(directory.strip()).resolve()
                if not destination.is_dir():
                    raise ValueError("输出目录不存在或不是目录。")
                target = destination / original.name
                if target != original:
                    suffix = 1
                    while target.exists():
                        target = destination / f"{original.stem}.original-{suffix}.srt"
                        suffix += 1
                    data = original.read_bytes()
                    with target.open("xb") as stream:
                        try:
                            stream.write(data)
                        except OSError:
                            stream.close()
                            target.unlink(missing_ok=True)
                            raise
                    output = target
        except (ValueError, OSError) as error:
            raise ProtocolError("io_error", _safe(error, 300)) from None
        if len(self._items) >= MAX_ITEMS:
            raise ProtocolError("queue_full", f"列表已达到 {MAX_ITEMS} 项上限。")
        item = SpeechItem(uuid.uuid4().hex, str(output), kind="direct", state="done", output_path=str(output),
                          detail="已直接输出原 SRT（保持原时间）", progress=100)
        self._items[item.item_id] = item
        self._order.append(item.item_id)
        self._log_line(None, f"[直接输出] 已输出原 SRT：{output}")
        outcome: dict[str, Any] = {"imported": False, "started": False, "message": ""}
        if bool(self._settings.group("whisper_transcribe").get("auto_translate_results", True)) and self._handoff is not None:
            outcome = self._handoff.import_subtitle(str(output), start=True)
            item.handoff = outcome["message"]
            self._pending_events.append({"event": "speech.handoff", "payload": {
                "item_id": item.item_id, "name": output.name, **outcome, **self._handoff_notice(item, outcome)}})
        self._mark(force=True)
        return {"output_path": str(output), "item_id": item.item_id, **outcome, "snapshot": self._snapshot()}

    def _active_ids(self) -> set[str]:
        run = self._run
        if run is None:
            return set()
        return set(run.jobs) | set(run.pending)

    def remove(self, payload: dict) -> dict[str, Any]:
        ids = payload.get("item_ids")
        if not isinstance(ids, list) or not ids:
            raise ProtocolError("invalid_argument", "请选择要移除的项目。")
        busy = self._active_ids()
        removed = 0
        for item_id in ids:
            if item_id in self._items and item_id not in busy:
                self._forget_item(item_id)
                removed += 1
        if removed:
            self._mark(force=True)
        return {"removed": removed, "snapshot": self._snapshot()}

    def clear(self, payload: dict) -> dict[str, Any]:
        scope = payload.get("scope", "finished")
        if scope not in {"finished", "all"}:
            raise ProtocolError("invalid_argument", "未知的清除范围。")
        busy = self._active_ids()
        for item_id in list(self._order):
            item = self._items[item_id]
            if item_id in busy:
                continue
            if scope == "all" or item.state in {"done", "failed", "stopped"}:
                self._forget_item(item_id)
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def _forget_item(self, item_id: str) -> None:
        del self._items[item_id]
        self._order.remove(item_id)
        self._item_logs.pop(item_id, None)
        self._retry_sources.pop(item_id, None)

    # ---- parameters -----------------------------------------------------------------------
    def _groups(self) -> tuple[dict, dict]:
        from subforge_app.speech.settings import normalize_speech_settings

        return self._settings.group("whisper_transcribe"), normalize_speech_settings(self._settings.group("speech_backends"))

    def params_view(self) -> dict[str, Any]:
        from subforge_app.speech.registry import (
            QWEN_ALIGNER_LANGUAGES, QWEN_ASR_LANGUAGES, output_formats)

        whisper, speech = self._groups()
        cli = whisper.get("whisper_cli", {})
        vad = whisper.get("vad", {})
        qwen = speech["qwen3_asr"]
        engine = speech["selected_engine"]
        aligner = speech["alignment_by_engine"].get(engine, "none") if engine in dict(ENGINES) else "none"
        qwen_aligner = speech["alignment_by_engine"].get("qwen3_asr", "none")
        mode = "timed" if qwen_aligner != "none" else "text"
        return {
            "engine": engine, "engines": [{"id": key, "label": label} for key, label in ENGINES],
            "aligner": aligner,
            "backend": whisper.get("backend", "auto"), "backends": ["auto", "cuda", "cpu"],
            "backend_hints": dict(BACKEND_HINTS), "whisper_languages": list(WHISPER_LANGUAGES),
            "whisper_model": cli.get("model", ""), "whisper_language": cli.get("language", "auto"),
            "translate": bool(cli.get("translate", False)),
            "whisper_output_format": cli.get("output_format", "srt"),
            "whisper_formats": list(output_formats("whisper_cpp", "none")),
            "vad_enabled": bool(vad.get("enabled", True)), "vad_threshold": vad.get("threshold", 0.55),
            "vad_model": vad.get("model", ""),
            "output_dir": whisper.get("output", ""), "parallel": whisper.get("max_parallel_jobs", 2),
            "auto_translate": bool(whisper.get("auto_translate_results", True)),
            "qwen_model_id": qwen["model_id"], "qwen_models": ["qwen3-asr-0.6b", "qwen3-asr-1.7b"],
            "qwen_language": qwen.get("language") or "", "qwen_languages": list(QWEN_ASR_LANGUAGES),
            "qwen_context": qwen.get("context", ""),
            "qwen_output_format": qwen["output_format_by_mode"].get(mode, "txt"),
            "qwen_formats": list(output_formats("qwen3_asr", qwen_aligner)),
            "qwen_aligner": qwen_aligner,
            "aligner_language": speech["qwen3_forced_aligner"].get("language", ""),
            "aligner_languages": list(QWEN_ALIGNER_LANGUAGES),
            "whisper_aligner": speech["alignment_by_engine"].get("whisper_cpp", "none"),
            "online_subtitle_timing": speech.get("online_subtitle_timing", "original"),
            "advanced": speech_params.view(whisper, speech),
            "advanced_spec": speech_params.describe(),
            "monitor_folder": self._monitor_settings(whisper)["folder"],
            "monitor_trigger_mode": self._monitor_settings(whisper)["trigger_mode"],
            "monitor_interval": self._monitor_settings(whisper)["interval_sec"],
            "monitor_triggers": list(MONITOR_TRIGGERS),
        }

    @staticmethod
    def _monitor_settings(whisper: dict) -> dict[str, Any]:
        raw = whisper.get("auto_import") if isinstance(whisper.get("auto_import"), dict) else {}
        folder = raw.get("folder") if isinstance(raw.get("folder"), str) else ""
        mode = raw.get("trigger_mode")
        interval = raw.get("interval_sec")
        return {"folder": folder.strip(),
                "trigger_mode": mode if type(mode) is int and 0 <= mode < len(MONITOR_TRIGGERS) else 2,
                "interval_sec": min(MONITOR_MAX_INTERVAL, max(MONITOR_MIN_INTERVAL, interval))
                if type(interval) is int else 30}

    def get_params(self, payload: dict | None = None) -> dict[str, Any]:
        return self.params_view()

    _PARAM_KEYS = frozenset({
        "engine", "backend", "whisper_model", "whisper_language", "translate", "whisper_output_format",
        "vad_enabled", "vad_threshold", "output_dir", "parallel", "auto_translate",
        "qwen_model_id", "qwen_language", "qwen_context", "qwen_output_format", "qwen_aligner",
        "aligner_language", "whisper_aligner", "online_subtitle_timing",
        "monitor_folder", "monitor_trigger_mode", "monitor_interval",
    }) | frozenset(speech_params.BY_KEY)

    def update_params(self, payload: dict) -> dict[str, Any]:
        from subforge_app.speech.registry import (
            ALIGNER_IDS, ENGINE_IDS, QWEN_ALIGNER_LANGUAGES, QWEN_ASR_LANGUAGES, output_formats)

        if self._run is not None:
            raise ProtocolError("task_running", "转录进行中，不能修改参数。")
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ProtocolError("invalid_argument", "请提供要修改的参数。")
        unknown = set(changes) - self._PARAM_KEYS
        if unknown:
            raise ProtocolError("invalid_setting", "该参数不能在此前端修改，请在 Qt 前端设置。")
        monitor_changes = {key: changes[key] for key in ("monitor_folder", "monitor_trigger_mode", "monitor_interval")
                           if key in changes}
        if monitor_changes and self._monitor is not None:
            raise ProtocolError("task_running", "正在监听文件夹，请先停止监听再修改监听设置。")

        def text(key: str, limit: int = 1024) -> str:
            value = changes[key]
            if not isinstance(value, str) or len(value) > limit or "\x00" in value:
                raise ProtocolError("invalid_setting", f"参数 {key} 的文字无效或过长。", field=key)
            return value.strip()

        def choice(key: str, options: Any) -> str:
            value = changes[key]
            if value not in options:
                raise ProtocolError("invalid_setting", f"参数 {key} 的取值不在允许范围内。", field=key)
            return value

        def flag(key: str) -> bool:
            if type(changes[key]) is not bool:
                raise ProtocolError("invalid_setting", f"参数 {key} 必须是开关值。", field=key)
            return changes[key]

        whisper: dict[str, Any] = {}
        speech: dict[str, Any] = {}
        cli: dict[str, Any] = whisper.setdefault("whisper_cli", {})
        qwen: dict[str, Any] = speech.setdefault("qwen3_asr", {})
        for key in changes:
            if key == "engine":
                speech["selected_engine"] = choice(key, ENGINE_IDS)
            elif key == "backend":
                whisper["backend"] = choice(key, ("auto", "cuda", "cpu"))
            elif key == "whisper_model":
                cli["model"] = text(key)
            elif key == "whisper_language":
                cli["language"] = text(key, 32) or "auto"
            elif key == "translate":
                cli["translate"] = flag(key)
            elif key == "whisper_output_format":
                cli["output_format"] = choice(key, output_formats("whisper_cpp", "none"))
            elif key == "vad_enabled":
                whisper.setdefault("vad", {})["enabled"] = flag(key)
            elif key == "vad_threshold":
                value = changes[key]
                if type(value) not in {int, float} or not 0.0 <= value <= 1.0:
                    raise ProtocolError("invalid_setting", "VAD 阈值必须在 0 到 1 之间。", field="vad_threshold")
                whisper.setdefault("vad", {})["threshold"] = round(float(value), 2)
            elif key == "output_dir":
                value = text(key)
                if value and not Path(value).is_absolute():
                    raise ProtocolError("invalid_setting", "输出目录必须是绝对路径或留空（使用媒体所在目录）。", field="output_dir")
                whisper["output"] = value
            elif key == "parallel":
                value = changes[key]
                if type(value) is not int or not 1 <= value <= 16:
                    raise ProtocolError("invalid_setting", "并行任务数必须是 1 到 16 的整数。", field="parallel")
                whisper["max_parallel_jobs"] = value
            elif key == "auto_translate":
                whisper["auto_translate_results"] = flag(key)
            elif key == "qwen_model_id":
                qwen["model_id"] = choice(key, ("qwen3-asr-0.6b", "qwen3-asr-1.7b"))
            elif key == "qwen_language":
                value = text(key, 64)
                if value and value not in QWEN_ASR_LANGUAGES:
                    raise ProtocolError("invalid_setting", "不支持的识别语言。", field="qwen_language")
                qwen["language"] = value or None
            elif key == "qwen_context":
                qwen["context"] = changes[key] if isinstance(changes[key], str) and len(changes[key]) <= 4000 and "\x00" not in changes[key] else ""
            elif key == "qwen_output_format":
                value = choice(key, ("txt", "json", "srt", "vtt", "lrc", "csv"))
                current = changes.get("qwen_aligner") if changes.get("qwen_aligner") in ALIGNER_IDS else self.params_view()["qwen_aligner"]
                if value not in output_formats("qwen3_asr", current):
                    raise ProtocolError("invalid_setting", "当前对齐设置不支持该输出格式。", field="qwen_output_format")
                qwen["output_format_by_mode"] = {("timed" if current != "none" else "text"): value}
            elif key == "qwen_aligner":
                speech.setdefault("alignment_by_engine", {})["qwen3_asr"] = choice(key, ALIGNER_IDS)
            elif key == "whisper_aligner":
                speech.setdefault("alignment_by_engine", {})["whisper_cpp"] = choice(key, ALIGNER_IDS)
            elif key == "online_subtitle_timing":
                speech["online_subtitle_timing"] = choice(key, ("original", "qwen"))
            elif key == "aligner_language":
                value = text(key, 64)
                if value and value not in QWEN_ALIGNER_LANGUAGES:
                    raise ProtocolError("invalid_setting", "不支持的对齐语言。", field="aligner_language")
                speech.setdefault("qwen3_forced_aligner", {})["language"] = value
            elif key == "monitor_folder":
                value = text(key)
                if value and (not Path(value).is_absolute() or not Path(value).is_dir()):
                    raise ProtocolError("invalid_setting", "监视文件夹必须是存在的目录（绝对路径），或留空。", field="monitor_folder")
                whisper.setdefault("auto_import", {})["folder"] = value
            elif key == "monitor_trigger_mode":
                value = changes[key]
                if type(value) is not int or not 0 <= value < len(MONITOR_TRIGGERS):
                    raise ProtocolError("invalid_setting", "触发方式无效。", field="monitor_trigger_mode")
                whisper.setdefault("auto_import", {})["trigger_mode"] = value
            elif key == "monitor_interval":
                value = changes[key]
                if type(value) is not int or not MONITOR_MIN_INTERVAL <= value <= MONITOR_MAX_INTERVAL:
                    raise ProtocolError("invalid_setting", f"扫描间隔必须是 {MONITOR_MIN_INTERVAL} 到 {MONITOR_MAX_INTERVAL} 秒的整数。",
                                        field="monitor_interval")
                whisper.setdefault("auto_import", {})["interval_sec"] = value
        table = {key: changes[key] for key in changes if key in speech_params.BY_KEY}
        if table:
            current_whisper, current_speech = self._groups()
            for group, delta in speech_params.build_changes(
                    table, speech_params.view(current_whisper, current_speech)).items():
                self._deep_merge(whisper if group == speech_params.WHISPER else speech, delta)
        groups: dict[str, dict] = {}
        whisper = {key: value for key, value in whisper.items() if value != {}}
        speech = {key: value for key, value in speech.items() if value != {}}
        if whisper:
            groups["whisper_transcribe"] = whisper
        if speech:
            groups["speech_backends"] = speech
        if groups:
            self._settings.update_groups(groups)
        self._mark(force=True)
        return self.params_view()

    @staticmethod
    def _deep_merge(target: dict, delta: dict) -> None:
        for key, value in delta.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                SpeechDomain._deep_merge(target[key], value)
            else:
                target[key] = value

    def reset_advanced(self, payload: dict | None = None) -> dict[str, Any]:
        """S01: restore every advanced Whisper/VAD parameter to the shared defaults."""
        return self.update_params({"changes": speech_params.advanced_defaults()})

    # ---- preflight / start ----------------------------------------------------------------
    def _freeze(self, mode: str) -> tuple[dict, dict, str]:
        whisper, speech = self._groups()
        engine = speech["selected_engine"]
        if mode == "align":
            speech["task_type"] = "align"
            speech["alignment_by_engine"][engine] = "qwen3_forced_aligner"
        aligner = speech["alignment_by_engine"].get(engine, "none")
        if mode == "align" or engine == "qwen3_asr" or aligner != "none":
            route = "speech" if (mode == "align" or engine == "qwen3_asr") else "whisper_align"
        else:
            route = "whisper"
        return whisper, speech, route

    def preflight(self, payload: dict | None = None) -> dict[str, Any]:
        payload = payload or {}
        mode = "align" if payload.get("mode") == "align" else "transcribe"
        whisper, speech, route = self._freeze(mode)
        checks = self._preflight_checks(whisper, speech, mode)
        problems = self._validate(whisper, speech, mode, route)
        if problems:
            checks.insert(0, {"id": "parameters", "title": "参数", "ok": False, "message": problems, "severity": "error"})
        return {"ok": all(check["ok"] for check in checks), "route": route, "mode": mode, "checks": checks}

    def _validate(self, whisper: dict, speech: dict, mode: str, route: str) -> str:
        """Same rules as ``WhisperTranscribePage._validate_speech_start``; '' means valid."""
        from subforge_app.speech.registry import output_formats, qwen_language

        engine = speech["selected_engine"]
        aligner = speech["alignment_by_engine"].get(engine, "none")
        task = "align" if mode == "align" else "transcribe"
        if engine not in dict(ENGINES):
            return f"后端不可用：{engine}；请主动选择已安装的后端。"
        if task == "transcribe" and engine == "whisper_cpp" and aligner != "none":
            if whisper.get("whisper_cli", {}).get("output_format", "srt") != "srt":
                return "Whisper 外部对齐只支持 SRT 输出，请先把输出格式设为 SRT。"
        if aligner == "qwen3_forced_aligner" and (task == "align" or (task == "transcribe" and engine == "whisper_cpp")):
            try:
                qwen_language(speech["qwen3_forced_aligner"].get("language"), required=True)
            except ValueError:
                return "请先选择 Qwen 对齐语言（自动检测不适用于对齐）。"
        if engine == "qwen3_asr" and aligner == "qwen3_forced_aligner":
            language = speech["qwen3_asr"].get("language")
            if language:
                try:
                    qwen_language(language, required=True)
                except ValueError:
                    return "所选识别语言不被 Qwen 对齐器支持，请改选其他语言或关闭对齐。"
        fmt = self._format_for(whisper, speech, task)
        try:
            supported = output_formats(engine, aligner, task)
        except ValueError as error:
            return _safe(error, 200)
        if fmt not in supported:
            return f"当前组合不支持输出格式：{fmt or '(未选择)'}。"
        out_dir = str(whisper.get("output") or "")
        if out_dir and not os.path.isdir(out_dir):
            return f"输出目录不存在或不是目录：{out_dir}"
        return ""

    @staticmethod
    def _format_for(whisper: dict, speech: dict, task: str) -> str:
        engine = speech["selected_engine"]
        if task == "align":
            return "srt"
        if engine == "whisper_cpp":
            return str(whisper.get("whisper_cli", {}).get("output_format") or "srt")
        aligner = speech["alignment_by_engine"].get(engine, "none")
        return str(speech["qwen3_asr"]["output_format_by_mode"].get("timed" if aligner != "none" else "text", ""))

    def start(self, payload: dict) -> dict[str, Any]:
        audio_track = payload.get("audio_track", 1)
        if type(audio_track) is not int or not 1 <= audio_track <= MAX_AUDIO_TRACK:
            raise ProtocolError("invalid_argument", f"媒体音轨必须是 1 到 {MAX_AUDIO_TRACK} 的整数（从第 1 条开始）。")
        output_dir = payload.get("output_dir")
        if output_dir is not None and (not isinstance(output_dir, str) or "\x00" in output_dir
                                       or (output_dir.strip() and not Path(output_dir.strip()).is_absolute())):
            raise ProtocolError("invalid_argument", "输出目录必须是绝对路径，或留空使用默认位置。")
        return self._begin(self._select(payload.get("item_ids")), audio_track=audio_track - 1,
                           output_dir=(output_dir or "").strip())

    def _select(self, ids: Any) -> list[SpeechItem]:
        if ids is None:
            ids = [i for i in self._order if self._items[i].state in {"waiting", "failed", "stopped"}
                   and self._items[i].kind != "direct"]
        if not isinstance(ids, list) or not ids:
            raise ProtocolError("nothing_to_do", "列表中没有可转录的文件。", actions=("add_files",))
        selected = [self._items[i] for i in ids if i in self._items]
        selected = [item for item in selected if item.state not in {"preflight", "running"} and item.kind != "direct"]
        if not selected:
            raise ProtocolError("nothing_to_do", "所选项目当前不可开始。")
        return selected

    def retry_timing(self, payload: dict) -> dict[str, Any]:
        """S09: rerun only the Qwen timing stage of failed items, reusing their complete recognition."""
        from subforge_app.speech.job_prep import input_key

        ids = payload.get("item_ids")
        if not isinstance(ids, list) or not ids:
            raise ProtocolError("invalid_argument", "请选择要重试字幕时间的项目。")
        items = [self._items[i] for i in ids if i in self._items]
        if not items or any(item.kind != "transcribe" or item.state != "failed" or item.item_id not in self._retry_sources
                            for item in items):
            raise ProtocolError("nothing_to_do", "所选项目没有可复用的完整识别结果（只有 Qwen3-ASR 识别完成、对齐失败的项目可用）。")
        _whisper, speech, _route = self._freeze("transcribe")
        if speech["selected_engine"] != "qwen3_asr":
            raise ProtocolError("invalid_argument", "只有 Qwen3-ASR 引擎的任务可以复用识别结果，请先选择该引擎并保持原参数。")
        resume = {input_key(item.path): self._retry_sources[item.item_id] for item in items}
        return self._begin(items, audio_track=0, output_dir="", resume_jobs=resume)

    def _begin(self, selected: list[SpeechItem], *, audio_track: int, output_dir: str,
               resume_jobs: dict[str, str] | None = None) -> dict[str, Any]:
        from subforge_app.speech.job_prep import input_key

        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能启动新任务。")
        if self._run is not None:
            raise ProtocolError("task_running", "已有转录正在进行；新增的文件会自动加入当前队列。")
        kinds = {item.kind for item in selected}
        if kinds == {"transcribe", "align"}:
            raise ProtocolError("invalid_argument", "已有文本对齐必须与普通转录分开开始：请只选择其中一类。")
        mode = "align" if kinds == {"align"} else "transcribe"
        missing = [item.path for item in selected if not os.path.isfile(item.path)]
        if missing:
            raise ProtocolError("file_not_found", "以下文件不存在：" + "；".join(missing[:3]))
        whisper, speech, route = self._freeze(mode)
        if mode == "align" and output_dir:
            whisper["output"] = output_dir  # the text-task "保存到" folder, valid for this run only
        problem = self._validate(whisper, speech, mode, route)
        if problem:
            raise ProtocolError("preflight_failed", problem)
        text_inputs: dict[str, dict] = {}
        if mode == "align":
            for item in selected:
                if item.text_input is None:
                    raise ProtocolError("preflight_failed", "已有文本对齐需要明确选择 SRT/TXT、粘贴全文或取当前预览原文。")
                text_inputs[input_key(item.path)] = item.text_input
        ffmpeg_path = ""
        if route != "whisper":
            try:
                ffmpeg_path = self._ffmpeg_resolver()
            except Exception as error:
                raise ProtocolError("preflight_failed", _safe(error, 300), actions=("open_settings",)) from None
        output_format = self._format_for(whisper, speech, "align" if mode == "align" else "transcribe")
        auto_translate = bool(whisper.get("auto_translate_results", True)) and mode == "transcribe"
        inputs: dict[str, Any] = {"audio_track": audio_track}
        if text_inputs:
            inputs["text_inputs"] = text_inputs
        if resume_jobs:
            inputs["qwen_resume_jobs"] = dict(resume_jobs)
        run = _Run(
            mode=mode, route=route, whisper=whisper,
            speech_snapshot={"settings": speech, "inputs": inputs, "ffmpeg_path": ffmpeg_path,
                             "output_format": output_format, "auto_translate_results": auto_translate},
            auto_translate=auto_translate,
            parallel=1 if route != "whisper" else max(1, int(whisper.get("max_parallel_jobs", 2) or 2)),
        )
        for item in selected:
            item.state, item.detail, item.progress, item.output_path, item.warning, item.handoff = "waiting", "", None, "", "", ""
            item.error_code, item.stage_label = "", ""
            run.pending.append(item.item_id)
        self._run = run
        self._log.append(f"[批量] 共 {len(selected)} 个文件，并行上限 {run.parallel}")
        self._mark(force=True)
        self._pump()
        return {"status": "started", "snapshot": self._snapshot()}

    # ---- stop -----------------------------------------------------------------------------
    def stop_request(self, payload: dict | None = None) -> dict[str, Any]:
        run = self._run
        if run is None:
            raise ProtocolError("task_not_found", "当前没有正在进行的转录。")
        self._request_stop(run)
        return {"status": "stopping", "snapshot": self._snapshot()}

    def _request_stop(self, run: _Run, *, immediate: bool = False) -> None:
        now = self._clock()
        if not run.stop_requested:
            run.stop_requested = True
            self._log.append("[停止] 请求终止所有转录进程…")
            if self._monitor is not None:
                self._stop_monitor("停止转录时已同时停止监听")
            while run.pending:
                item = self._items.get(run.pending.popleft())
                if item is not None:
                    item.state, item.detail = "stopped", ""
                    run.outcomes[item.item_id] = "stopped"
            self._mark(force=True)
        for job in run.jobs.values():
            if not job.stop_requested:
                job.stop_requested = True
                job.stop_deadline = now + STOP_GRACE_SECONDS
                self._signal_stop(job)
        if immediate:
            for job in run.jobs.values():
                self._kill(job)

    def _signal_stop(self, job: _Job) -> None:
        if job.phase == "preparing" and job.task is not None:
            job.task.cancel()
            return
        if job.task is not None:
            job.task.cancel()  # touches the worker's stop flag
        elif job.stop_flag:
            try:
                Path(job.stop_flag).write_text("", encoding="utf-8")
            except OSError as error:
                self._log.append(f"[停止] 无法创建停止标志：{_safe(error, 120)}")

    def _kill(self, job: _Job) -> None:
        if job.proc is not None and not job.kill_sent:
            job.kill_sent = True
            try:
                job.proc.kill_tree()
            except Exception:
                logger.exception("结束语音进程树失败")

    def stop(self) -> bool:
        """Shutdown step: ``True`` when nothing is running and every lease is released."""
        if self._monitor is not None:
            self._stop_monitor("关闭程序，已停止监听")
        scanning = self._monitor_thread is not None and self._monitor_thread.is_alive()
        run = self._run
        if run is None:
            return not scanning
        self._request_stop(run)
        return False

    def close(self, timeout_seconds: float) -> None:
        """Final cleanup: stop, kill what ignores the stop flag, wait, settle and clean up."""
        if self._monitor is not None:
            self._stop_monitor("关闭程序，已停止监听")
        thread = self._monitor_thread
        if thread is not None:
            thread.join(max(timeout_seconds, 0.5))
        run = self._run
        if run is None:
            return
        self._request_stop(run, immediate=True)
        deadline = time.monotonic() + max(timeout_seconds, 0.5)
        while self._run is not None and time.monotonic() < deadline:
            self._drain()
            self._advance()
            if self._run is not None:
                time.sleep(0.05)

    # ---- launching ------------------------------------------------------------------------
    def _pump(self) -> None:
        run = self._run
        if run is None or run.stop_requested:
            return
        while run.pending and len(run.jobs) < run.parallel:
            item = self._items.get(run.pending.popleft())
            if item is None:
                continue
            self._launch(run, item)
        self._maybe_finish(run)

    def _launch(self, run: _Run, item: SpeechItem) -> None:
        job = _Job(item=item, route="speech" if run.route == "speech" else "whisper",
                   post_align=run.route == "whisper_align")
        run.jobs[item.item_id] = job
        item.state, item.progress, item.detail = "preflight" if job.route == "speech" else "running", None, ""
        item.error_code = ""
        item.stage_label = "检查组件与模型" if job.route == "speech" else "转录中"
        self._mark(force=True)
        try:
            if job.route == "speech":
                self._start_speech_stage(run, job, source_srt="", task_override="align" if run.mode == "align" else None)
            else:
                self._start_whisper(run, job)
        except Exception as error:
            logger.exception("语音任务启动失败")
            self._fail_launch(run, job, _safe(error, 300))

    def _fail_launch(self, run: _Run, job: _Job, message: str) -> None:
        job.pending_outcome = ("failed", message, "")
        if job.task is not None and not job.task.resources_done.is_set():
            job.phase = "releasing"
            job.task.release()
            return
        self._settle(run, job)

    def _log_line(self, job: _Job | None, text: str) -> None:
        line = _safe(text)
        if not line.strip():
            return
        prefix = f"[{Path(job.item.path).name}] " if job is not None else ""
        self._log.append(prefix + line)
        if job is not None:
            self._item_log(job.item.item_id).append(line)
        self._mark()

    def _item_log(self, item_id: str) -> deque:
        log = self._item_logs.get(item_id)
        if log is None:
            log = self._item_logs[item_id] = deque(maxlen=MAX_ITEM_LOG_LINES)
        return log

    def _prune_item_logs(self) -> None:
        """Give back the logs of the oldest finished items; running and waiting ones are never touched."""
        holders = [item_id for item_id, log in self._item_logs.items() if log]
        excess = len(holders) - MAX_RETAINED_ITEM_LOGS
        for item_id in holders:
            if excess <= 0:
                break
            item = self._items.get(item_id)
            if item is None or item.state in {"done", "failed", "stopped"}:
                self._item_logs[item_id] = deque(maxlen=MAX_ITEM_LOG_LINES)
                excess -= 1

    def log_view(self, payload: dict | None = None) -> dict[str, Any]:
        """S14: the merged log, or the complete recent log of one file."""
        item_id = (payload or {}).get("item_id")
        if item_id is None:
            lines = list(self._log)
        elif isinstance(item_id, str) and item_id in self._items:
            lines = list(self._item_logs.get(item_id, ()))
        else:
            raise ProtocolError("task_not_found", "该项目已不存在。")
        return {"item_id": item_id, "lines": lines[-ITEM_LOG_REPLY_LINES:], "total": len(lines)}

    def clear_log(self, payload: dict | None = None) -> dict[str, Any]:
        item_id = (payload or {}).get("item_id")
        if item_id is None:
            self._log.clear()
        elif isinstance(item_id, str) and item_id in self._items:
            self._item_logs[item_id] = deque(maxlen=MAX_ITEM_LOG_LINES)
        else:
            raise ProtocolError("task_not_found", "该项目已不存在。")
        self._mark(force=True)
        return {"snapshot": self._snapshot()}

    def _environment(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env

    def _start_whisper(self, run: _Run, job: _Job) -> None:
        from whisper_transcribe.config import stop_flag_path
        from whisper_transcribe.temp_cleanup import scratch_root

        from subforge_app.speech.job_prep import build_whisper_args

        item = job.item
        input_path = os.path.abspath(item.path)
        snapshot = json.loads(json.dumps(run.whisper))
        scratch = scratch_root() / job.token
        scratch.mkdir(parents=True, exist_ok=True)
        params = scratch / f"subforge_whisper_params_{job.token}_{os.getpid()}.json"
        params.write_text(json.dumps({key: snapshot.get(key, {}) for key in (
            "vad", "timestamp_repair", "srt_postprocess", "whisper_cli")}, ensure_ascii=False), encoding="utf-8")
        job.params_file, job.scratch_dir = str(params), str(scratch)
        job.stop_flag = stop_flag_path(input_path, job.token)
        Path(job.stop_flag).unlink(missing_ok=True)
        job.output_dir = str(Path(snapshot.get("output") or Path(input_path).parent).expanduser().resolve())
        job.output_format = str(snapshot.get("whisper_cli", {}).get("output_format", "srt"))
        args = build_whisper_args(snapshot, input_path, job.token, job.params_file, job.scratch_dir)
        job.phase = "running"
        job.proc = self._process_factory([self._python, str(SHIM_PATH), *args], cwd=str(PROJECT_ROOT),
                                          env=self._environment(), sink=self._events.put, key=item.item_id)
        self._log_line(job, "开始转录（Whisper）")

    def _start_speech_stage(self, run: _Run, job: _Job, *, source_srt: str, task_override: str | None) -> None:
        from subforge_app.local_data_paths import SPEECH_TEMP_DIR
        from subforge_app.speech.job_prep import prepare_speech_job

        item = job.item
        snapshot = json.loads(json.dumps(run.speech_snapshot)) if run.mode != "align" else self._copy_with_text(run)
        settings_snapshot = json.loads(json.dumps(run.whisper))
        input_path = os.path.abspath(item.path)
        work_root = self._work_root or Path(SPEECH_TEMP_DIR)
        hook = self._prepare_hook or (lambda *args: prepare_speech_job(*args, work_root=work_root))
        job.stage = "align" if source_srt else job.stage
        job.base_output = source_srt
        job.phase = "preparing"
        item.state, item.detail = "preflight", "正在检查语音模型与运行时"
        item.stage_label = "检查组件与模型"
        job.task = SpeechResourceTask(
            lambda: hook(input_path, snapshot, settings_snapshot, source_srt, task_override),
            on_ready=lambda task, key=item.item_id: self._events.put(("prepared", key, task)),
            on_done=lambda task, key=item.item_id: self._events.put(("released", key, task)),
        )
        self._log_line(job, "[语音预检] 正在检查模型与运行时…")
        job.task.start()

    @staticmethod
    def _copy_with_text(run: _Run) -> dict:
        snapshot = dict(run.speech_snapshot)
        snapshot["settings"] = json.loads(json.dumps(snapshot["settings"]))
        snapshot["inputs"] = dict(snapshot["inputs"])
        snapshot["inputs"]["text_inputs"] = dict(snapshot["inputs"].get("text_inputs") or {})
        # SourceCue objects are dataclasses and survive a shallow copy untouched.
        return snapshot

    def _on_prepared(self, run: _Run, job: _Job, task: SpeechResourceTask) -> None:
        item = job.item
        if task.cancelled.is_set() or job.stop_requested or run.stop_requested:
            job.pending_outcome = ("stopped", "", "")
            job.phase = "releasing"
            task.cancel()
            task.release()
            return
        if task.error is not None or task.result is None:
            job.pending_outcome = ("failed", f"预检失败：{task.error or '未知错误'}", "")
            job.phase = "releasing"
            task.release()
            return
        prepared = task.result
        request = prepared["request"]
        from subforge_app.speech.protocol import SpeechEventReader

        work_dir = Path(prepared["work_dir"])
        request_path, stop_path = work_dir / "request.json", work_dir / "stop.flag"
        job.request, job.work_dir = request, str(work_dir)
        job.output_dir, job.output_format = request.output_directory, request.output_format
        job.reader, job.decoder = SpeechEventReader(request.job_id), codecs.getincrementaldecoder("utf-8")("strict")
        job.expected_seq = 0
        try:
            job.phase = "running"
            task.claimed = True
            job.proc = self._process_factory(
                [self._python, "-I", "-S", str(BOOTSTRAP_PATH), str(request_path), str(stop_path)],
                cwd=str(PROJECT_ROOT), env=self._environment(), sink=self._events.put, key=item.item_id)
            task.attach_process(job.proc.pid, str(stop_path))
        except Exception as error:
            logger.exception("语音 worker 启动失败")
            job.start_error, job.worker_error = True, _safe(error, 300)
            if job.proc is not None:
                self._kill(job)
                job.pending_outcome = ("failed", f"预检失败：{job.worker_error}", "")
                # the exit event of the killed process will settle the job
                return
            job.pending_outcome = ("failed", f"预检失败：{job.worker_error}", "")
            job.phase = "releasing"
            task.release()
            return
        item.state, item.detail, item.progress = "running", "", None
        item.stage_label = "启动语音进程"
        self._log_line(job, f"[语音 worker] {request.task_type} · {request.engine} · {request.aligner} · {request.output_format}")
        self._mark(force=True)

    # ---- events ---------------------------------------------------------------------------
    def tick(self) -> list[dict[str, Any]]:
        self._drain()
        self._advance()
        self._monitor_tick()
        events, self._pending_events = self._pending_events, []
        now = self._clock()
        if self._dirty and (self._force or now - self._last_emit >= SNAPSHOT_INTERVAL_SECONDS):
            critical = self._force or self._run is None
            events.append({"event": "speech.changed", "payload": self._snapshot(), "critical": critical})
            self._dirty, self._force, self._last_emit = False, False, now
        return events

    def _drain(self) -> None:
        for _ in range(EVENTS_PER_TICK):
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle(event)
            except Exception:
                logger.exception("处理语音事件失败")

    def _advance(self) -> None:
        run = self._run
        if run is None:
            return
        now = self._clock()
        for job in list(run.jobs.values()):
            if job.stop_requested and job.stop_deadline is not None and now >= job.stop_deadline and job.phase == "running":
                self._kill(job)
        self._maybe_finish(run)

    def _handle(self, event: tuple) -> None:
        tag, key = event[0], event[1]
        if tag == "monitor":
            self._on_monitor_scan(key, event[2])
            return
        run = self._run
        job = run.jobs.get(key) if run is not None else None
        if run is None or job is None:
            return
        if tag == "prepared":
            self._on_prepared(run, job, event[2])
        elif tag == "released":
            if job.pending_outcome is None:
                job.pending_outcome = ("failed", "语音资源已释放但任务未得出结论。", "")
            self._settle(run, job)
        elif tag == "out":
            self._on_stdout(job, event[2])
        elif tag == "err":
            self._on_stderr(job, event[2])
        elif tag == "exit":
            self._on_exit(run, job, int(event[2]))

    def _on_stdout(self, job: _Job, data: bytes) -> None:
        if job.route == "whisper":
            job.stdout_parts.append(data.decode("utf-8", "replace"))
            if sum(len(part) for part in job.stdout_parts) > 200_000:
                joined = "".join(job.stdout_parts)[-100_000:]
                job.stdout_parts = [joined]
            return
        self._feed_speech(job, data)

    def _feed_speech(self, job: _Job, data: bytes, *, final: bool = False) -> None:
        if job.decoder is None or job.reader is None:
            return
        try:
            text = job.decoder.decode(data, final=final)
        except UnicodeDecodeError as error:
            job.protocol_error = f"speech stdout is not valid UTF-8: {error}"
            return
        if not text:
            return
        try:
            events = job.reader.feed(text)
        except Exception as error:
            job.protocol_error = str(error)
            return
        self._consume_speech_events(job, events)

    def _consume_speech_events(self, job: _Job, events: list[dict]) -> None:
        from subforge_app.speech.job_prep import validate_speech_result_path

        request = job.request
        run = self._run
        for event in events:
            sequence = event.get("seq")
            if type(sequence) is not int or sequence != job.expected_seq + 1:
                job.protocol_error = "speech event sequence is not contiguous"
                return
            job.expected_seq = sequence
            kind = event.get("type")
            if job.terminal_type:
                job.protocol_error = "speech event arrived after terminal result"
                return
            if kind == "result":
                job.result_count += 1
                outputs = event.get("outputs")
                if job.result_count != 1 or not isinstance(outputs, list) or len(outputs) != 1:
                    job.protocol_error = "speech result must list one committed output"
                    return
                try:
                    job.result_path = validate_speech_result_path(outputs[0], request, job.output_dir, job.base_output)
                except ValueError as error:
                    job.protocol_error = str(error)
                    return
                job.terminal_type = "result"
            elif kind == "error":
                job.recognition_complete = event.get("recognition_complete") is True
                job.worker_error = _safe(event.get("message") or event.get("code") or "speech worker failed", 500)
                diagnostics, recognized = event.get("diagnostics_dir"), event.get("recognized_text_path")
                if isinstance(diagnostics, str) and isinstance(recognized, str):
                    try:
                        expected = Path(job.work_dir).resolve(strict=True)
                        reported = Path(diagnostics).resolve(strict=True)
                        text_file = Path(recognized).resolve(strict=True)
                        text_file.relative_to(expected)
                        if reported == expected and text_file.is_file():
                            job.diagnostics_dir, job.recognized_text_path = str(expected), str(text_file)
                    except (OSError, RuntimeError, ValueError):
                        pass
                job.terminal_type = "error"
            elif kind == "cancelled":
                job.terminal_type = "cancelled"
            elif kind in {"started", "stage", "progress", "warning"}:
                if job.stop_requested or (run is not None and run.stop_requested):
                    continue
                if kind in {"stage", "progress"}:
                    self._speech_progress(job, event, kind)
            else:
                job.protocol_error = "unknown speech event type"
                return

    def _speech_progress(self, job: _Job, event: dict, kind: str) -> None:
        request = job.request
        label = STAGE_NAMES.get(event.get("stage"), "处理语音")
        current, total = event.get("current"), event.get("total")
        progress = None
        if kind == "progress" and type(current) is int and type(total) is int and total > 0:
            rate = event.get("sample_rate")
            if type(rate) is int and rate > 0:
                def clock(samples: int) -> str:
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
        job.item.detail, job.item.progress = label, progress
        job.item.stage_label = label
        if kind == "stage":
            self._log_line(job, f"[语音阶段] {STAGE_NAMES.get(event.get('stage'), event.get('stage'))}")
        self._mark()

    def _on_stderr(self, job: _Job, data: bytes) -> None:
        text = job.stderr_residual + data.decode("utf-8", "replace")
        if "\n" not in text and "\r" not in text:
            job.stderr_residual = text[-4000:]
            return
        parts = re.split(r"[\r\n]+", text)
        job.stderr_residual = parts.pop()[-4000:]
        for line in parts:
            self._stderr_line(job, line)

    def _stderr_line(self, job: _Job, line: str) -> None:
        if not line.strip():
            return
        match = PROGRESS_RE.search(line)
        if match is not None and job.route == "whisper":
            progress = int(match.group(1))
            if job.item.progress != progress:
                job.item.progress = progress
                self._mark()
            return  # progress redraws are not log lines
        self._log_line(job, line)

    def _on_exit(self, run: _Run, job: _Job, code: int) -> None:
        if job.stderr_residual:
            residual, job.stderr_residual = job.stderr_residual, ""
            self._stderr_line(job, residual)
        job.proc = None
        if job.route == "speech":
            self._feed_speech(job, b"", final=True)
            self._finish_speech(run, job, code)
            return
        out_lines = "".join(job.stdout_parts).strip().splitlines()
        out_path = out_lines[-1] if out_lines else ""
        from subforge_app.speech.job_prep import resolve_existing_output

        resolved = resolve_existing_output(out_path, job.item.path, job.started_at,
                                           output_dir=job.output_dir, fmt=job.output_format)
        stopped = job.stop_requested
        if job.post_align and not stopped and code == 0 and resolved:
            self._log_line(job, f"[Whisper 基础结果] 已生成并保留原始 SRT：{resolved}；开始外部对齐")
            self._cleanup_whisper(job)
            job.route, job.phase, job.proc = "speech", "starting", None
            job.stdout_parts, job.stop_flag = [], ""
            try:
                self._start_speech_stage(run, job, source_srt=resolved, task_override="align")
            except Exception as error:
                self._fail_launch(run, job, _safe(error, 300))
            return
        if stopped:
            job.pending_outcome = ("stopped", "", "")
        elif code == 0 and resolved:
            job.pending_outcome = ("done", "", resolved)
        elif code == 0:
            job.pending_outcome = ("failed", "未找到输出", "")
        else:
            job.pending_outcome = ("failed", f"退出码 {code}", "")
        self._settle(run, job)

    def _finish_speech(self, run: _Run, job: _Job, code: int) -> None:
        task = job.task
        stopped = job.stop_requested
        if task is not None and task.error:
            job.worker_error, job.start_error = task.error, True
        if not stopped:
            try:
                job.reader.finish()
            except Exception as error:
                job.protocol_error = job.protocol_error or str(error)
        base = job.base_output
        request = job.request
        if (not stopped and job.recognition_complete and request is not None and request.task_type == "transcribe"
                and request.engine == "qwen3_asr"):
            self._retry_sources[job.item.item_id] = request.job_id  # S09: a later "重试选中字幕时间" can reuse it
        if stopped or job.terminal_type == "cancelled":
            job.pending_outcome = ("stopped", "", "")
        else:
            success = (code == 0 and not job.protocol_error and job.terminal_type == "result"
                       and job.result_count == 1 and bool(job.result_path) and os.path.isfile(job.result_path))
            if success:
                self._retry_sources.pop(job.item.item_id, None)
                job.pending_outcome = ("done", "", job.result_path)
            else:
                details = (job.worker_error if job.start_error else job.protocol_error or job.worker_error)
                if not details:
                    details = f"worker 退出码 {code}" if code != 0 else "worker 未提供一份有效的最终结果"
                note = ""
                if job.recognized_text_path:
                    note = f"；已保留识别文本：{job.recognized_text_path}"
                elif job.diagnostics_dir:
                    note = f"；诊断文件夹：{job.diagnostics_dir}"
                if base:
                    note += f"；Whisper 原始 SRT 保留在 {base}"
                job.pending_outcome = ("failed", details + note, "")
        job.phase = "releasing"
        if task is not None:
            task.release()
        else:
            self._settle(run, job)

    # ---- settling -------------------------------------------------------------------------
    def _settle(self, run: _Run, job: _Job) -> None:
        item = job.item
        outcome, detail, output = job.pending_outcome or ("failed", "任务异常结束", "")
        if job.route == "whisper":
            self._cleanup_whisper(job)
        else:
            self._cleanup_speech(job, keep_work_dir=bool(job.recognized_text_path))
        run.jobs.pop(item.item_id, None)
        if outcome == "done":
            item.state, item.detail, item.progress, item.output_path = "done", "", 100, output
            item.error_code, item.stage_label = "", ""
            self._log_line(job, f"[完成] 输出: {output}")
            warning = self._duplicate_warning(output, run)
            if warning:
                item.warning = warning
                item.detail = warning
                self._log_line(job, f"[重复字幕警告] {warning}；已保留输出并暂停自动导入翻译。")
            elif output.lower().endswith(".srt"):
                if item.online_origin:
                    self._online_origin_handoff(item, output)
                else:
                    self._auto_handoff(run, item)
        elif outcome == "stopped":
            item.state, item.detail = "stopped", ""
            self._log_line(job, "[已停止] 不触发后续自动化" + (f"；Whisper 原始 SRT 保留在 {job.base_output}" if job.base_output else ""))
        else:
            item.state, item.detail = "failed", detail
            item.error_code, item.stage_label = classify_failure(detail), ""
            self._log_line(job, f"[失败] {detail}")
            self._monitor_maybe_retry(run, item)
            if item.fallback_srt and os.path.isfile(item.fallback_srt):
                self._log_line(job, "[提示] Qwen 生成时间失败，已使用原在线字幕输出")
                item.state, item.detail, item.progress, item.output_path = "done", "已回退原在线字幕", 100, item.fallback_srt
                self._online_origin_handoff(item, item.fallback_srt)
                outcome = "done"
        self._prune_item_logs()
        run.outcomes[item.item_id] = {"done": "done", "stopped": "stopped"}.get(outcome, "failed")
        self._mark(force=True)
        self._pump()
        self._maybe_finish(run)

    def _duplicate_warning(self, output: str, run: _Run) -> str:
        whisper = run.whisper
        if not whisper.get("duplicate_warning_enabled", True) or not output.lower().endswith(".srt"):
            return ""
        try:
            threshold = min(1000, max(1, int(whisper.get("duplicate_warning_threshold", 10))))
            from subforge_app.duplicate_subtitles import consecutive_duplicate_spans
            from subforge_app.srt_parser import parse_with_diagnostics

            subtitles, _ = parse_with_diagnostics(output)
            spans = consecutive_duplicate_spans([item.text for item in subtitles], threshold)
        except Exception:
            logger.exception("重复字幕检查失败")
            return ""
        if not spans:
            return ""
        longest = max(end - start for start, end in spans)
        return f"暂停自动导入：连续 {longest} 条相同文本"

    @staticmethod
    def _handoff_notice(item: SpeechItem, outcome: dict[str, Any]) -> dict[str, Any]:
        """C-H06 fields of a ``speech.handoff`` event: success goes to the translation page (an automatic translation
        that started uses the API: ``cost``); a refusal points back at this page, whose queue row keeps the reason."""
        imported = bool(outcome.get("imported"))
        return notice_fields(event="speech.handoff", key=item.item_id, imported=imported,
                             page="translation" if imported else "speech",
                             cost=imported and bool(outcome.get("started")))

    def _auto_handoff(self, run: _Run, item: SpeechItem) -> None:
        if not run.auto_translate or self._handoff is None or run.mode != "transcribe":
            return
        outcome = self._handoff.import_subtitle(item.output_path, start=True)
        item.handoff = outcome["message"]
        self._pending_events.append({"event": "speech.handoff", "payload": {
            "item_id": item.item_id, "name": Path(item.path).name, **outcome, **self._handoff_notice(item, outcome)}})

    def _online_origin_handoff(self, item: SpeechItem, path: str) -> None:
        """An online subtitle (aligned, or its original on fallback) goes to translation like a direct import."""
        if self._handoff is None:
            return
        start = bool(self._settings.group("online_video").get("auto_translate_subtitles", True))
        outcome = self._handoff.import_subtitle(path, start=start)
        item.handoff = outcome["message"]
        self._pending_events.append({"event": "speech.handoff", "payload": {
            "item_id": item.item_id, "name": Path(item.path).name, **outcome, **self._handoff_notice(item, outcome)}})

    def align_online_subtitle(self, media_path: str, subtitle_path: str) -> dict[str, Any]:
        """O07 (hand-off entry, never raises): Qwen regenerates the timing of a downloaded online subtitle.

        Only used when the saved ``online_subtitle_timing`` is ``qwen`` and nothing else is running; the
        original subtitle stays as the fallback, as in the Qt page. A refusal means "import it as it is".
        """
        try:
            if not self._accepts_tasks() or self._groups()[1].get("online_subtitle_timing") != "qwen":
                return {"started": False, "message": ""}
            if self._run is not None:
                return {"started": False, "message": "语音任务进行中，在线字幕保留原时间。"}
            try:
                added = self.add_alignment({"media_path": media_path,
                                            "text_source": {"kind": "file", "text_path": subtitle_path}})
            except ProtocolError as error:
                return {"started": False, "message": f"在线字幕保留原时间：{error.message}"}
            item = self._items[added["added"][0]]
            item.fallback_srt, item.online_origin = subtitle_path, True
            try:
                self._begin([item], audio_track=0, output_dir="")
            except ProtocolError as error:
                item.fallback_srt, item.online_origin = "", False
                if not added.get("replaced"):
                    self._forget_item(item.item_id)
                    self._mark(force=True)
                return {"started": False, "message": f"在线字幕保留原时间：{error.message}"}
            return {"started": True, "message": "已交给 Qwen 生成字幕时间，失败时保留原在线字幕。"}
        except Exception:
            logger.exception("在线字幕对齐交接失败")
            return {"started": False, "message": ""}

    def import_subtitle(self, payload: dict) -> dict[str, Any]:
        item = self._items.get(payload.get("item_id"))
        if item is None:
            raise ProtocolError("task_not_found", "该项目已不存在。")
        if item.state != "done" or not item.output_path.lower().endswith(".srt"):
            raise ProtocolError("nothing_to_do", "只有已完成并生成 SRT 的项目才能导入翻译工作台。")
        if self._handoff is None:
            raise ProtocolError("unsupported", "翻译工作台不可用。")
        outcome = self._handoff.import_subtitle(item.output_path, start=bool(payload.get("start", False)))
        item.handoff = outcome["message"]
        self._mark(force=True)
        return {**outcome, "snapshot": self._snapshot()}

    def _maybe_finish(self, run: _Run) -> None:
        if run.jobs or run.pending:
            return
        values = list(run.outcomes.values())
        succeeded, failed, stopped = values.count("done"), values.count("failed"), values.count("stopped")
        if run.stop_requested:
            summary = f"已停止 · 成功 {succeeded}，失败 {failed}，未完成 {stopped}"
        elif failed and not succeeded:
            summary = f"转录失败 · 失败 {failed}"
        elif failed:
            summary = f"已结束 · 成功 {succeeded}，失败 {failed}"
        elif stopped:
            summary = f"已停止 · 成功 {succeeded}，未完成 {stopped}"
        else:
            summary = f"已完成 · 成功 {succeeded}"
        self._last_summary = summary
        self._log.append(f"[批量] {summary}")
        self._run = None
        self._mark(force=True)

    # ---- folder monitoring (S06) --------------------------------------------------------------
    def _monitor_view(self) -> dict[str, Any]:
        whisper = self._settings.group("whisper_transcribe")
        saved = self._monitor_settings(whisper)
        monitor = self._monitor
        mode = monitor["mode"] if monitor else saved["trigger_mode"]
        interval = monitor["interval"] if monitor else saved["interval_sec"]
        status = "监听未启动"
        if monitor is not None:
            status = f"监听中 · {MONITOR_TRIGGERS[mode]}" + (f" · {interval}s" if mode in (1, 2) else "") \
                + f" · 已导入 {len(monitor['known'])}"
        return {"active": monitor is not None, "folder": monitor["folder"] if monitor else saved["folder"],
                "trigger_mode": mode, "interval_seconds": interval, "status": status,
                "pending_files": len(monitor["pending"]) if monitor else 0}

    def monitor_start(self, payload: dict | None = None) -> dict[str, Any]:
        """Watch a folder for new media and feed every stable new file into the transcription queue."""
        payload = payload or {}
        if not self._accepts_tasks():
            raise ProtocolError("app_closing", "程序正在关闭，不能开始监听。")
        if self._monitor is not None:
            raise ProtocolError("task_running", "已在监听文件夹。")
        if self._run is not None and self._run.mode == "align":
            raise ProtocolError("task_running", "已有文本对齐正在进行，不能同时监听文件夹。")
        saved = self._monitor_settings(self._settings.group("whisper_transcribe"))
        folder = payload.get("folder", saved["folder"])
        mode = payload.get("trigger_mode", saved["trigger_mode"])
        interval = payload.get("interval_seconds", saved["interval_sec"])
        if not isinstance(folder, str) or not folder.strip():
            raise ProtocolError("invalid_argument", "未选择监听文件夹。")
        folder = folder.strip()
        if not Path(folder).is_absolute() or not os.path.isdir(folder):
            raise ProtocolError("invalid_argument", f"目录不存在或不是文件夹：{folder}")
        if type(mode) is not int or not 0 <= mode < len(MONITOR_TRIGGERS):
            raise ProtocolError("invalid_argument", "触发方式无效。")
        if type(interval) is not int or not MONITOR_MIN_INTERVAL <= interval <= MONITOR_MAX_INTERVAL:
            raise ProtocolError("invalid_argument", f"扫描间隔必须是 {MONITOR_MIN_INTERVAL} 到 {MONITOR_MAX_INTERVAL} 秒的整数。")
        whisper, speech, route = self._freeze("transcribe")
        problem = self._validate(whisper, speech, "transcribe", route)
        if problem:
            raise ProtocolError("preflight_failed", problem)
        if route != "whisper":
            try:
                self._ffmpeg_resolver()
            except Exception as error:
                raise ProtocolError("preflight_failed", _safe(error, 300), actions=("open_settings",)) from None
        watcher = None
        if mode in (0, 2):
            try:
                watcher = (self._watcher_factory or _qt_file_watcher)()
                watcher.directoryChanged.connect(self._on_directory_changed)
                if not watcher.addPath(folder):
                    raise OSError("无法监听该目录（可能超出系统限制或路径不可访问）。")
            except Exception as error:
                self._dispose_watcher(watcher)
                raise ProtocolError("preflight_failed", f"无法监听目录：{_safe(error, 200)}") from None
        self._settings.update_groups({"whisper_transcribe": {"auto_import": {
            "folder": folder, "trigger_mode": mode, "interval_sec": interval}}})
        self._monitor_cancel.clear()
        self._monitor = {
            "folder": folder, "mode": mode, "interval": interval, "known": set(), "pending": {}, "retries": {},
            "retry_paths": set(), "next_poll": self._clock(), "next_check": 0.0, "scan_requested": True,
            "initial": True, "generation": uuid.uuid4().hex, "watcher": watcher,
        }
        self._log.append(f"[自动导入] 开始监听：{folder}（{MONITOR_TRIGGERS[mode]}）")
        self._mark(force=True)
        return {"monitor": self._monitor_view(), "snapshot": self._snapshot()}

    def monitor_stop(self, payload: dict | None = None) -> dict[str, Any]:
        if self._monitor is None:
            raise ProtocolError("task_not_found", "当前没有在监听文件夹。")
        self._stop_monitor("已停止监听")
        run = self._run
        if run is not None and run.mode == "transcribe" and not run.stop_requested:
            # Like the Qt page: files that have not started yet are dropped, running ones finish.
            while run.pending:
                item = self._items.get(run.pending.popleft())
                if item is not None:
                    item.state, item.detail = "stopped", ""
                    run.outcomes[item.item_id] = "stopped"
            self._maybe_finish(run)
        return {"monitor": self._monitor_view(), "snapshot": self._snapshot()}

    @staticmethod
    def _dispose_watcher(watcher: Any) -> None:
        if watcher is None:
            return
        try:
            directories = list(watcher.directories())
            if directories:
                watcher.removePaths(directories)
        except Exception:
            pass
        try:
            watcher.deleteLater()
        except Exception:
            pass

    def _stop_monitor(self, message: str) -> None:
        monitor, self._monitor = self._monitor, None
        self._monitor_cancel.set()
        if monitor is None:
            return
        self._dispose_watcher(monitor.get("watcher"))
        self._log.append(f"[自动导入] {message}")
        self._mark(force=True)

    def _on_directory_changed(self, path: str) -> None:
        monitor = self._monitor
        if monitor is None:
            return
        if not os.path.isdir(monitor["folder"]):
            self._stop_monitor("监听目录已失效，已停止监听")
            return
        monitor["scan_requested"] = True

    def _monitor_tick(self) -> None:
        monitor = self._monitor
        if monitor is None:
            return
        thread = self._monitor_thread
        if thread is not None and thread.is_alive():
            return  # one scan at a time; its result is applied by the next drain
        now = self._clock()
        poll_due = monitor["mode"] in (1, 2) and now >= monitor["next_poll"]
        check_due = bool(monitor["pending"]) and now >= monitor["next_check"]
        scan_dir = bool(monitor["scan_requested"]) or poll_due
        if not (scan_dir or check_due):
            return
        if not os.path.isdir(monitor["folder"]):
            self._stop_monitor("监听目录已失效或不存在，已停止监听")
            return
        monitor["scan_requested"] = False
        if poll_due:
            monitor["next_poll"] = now + monitor["interval"]
        monitor["next_check"] = now + MONITOR_CHECK_SECONDS
        self._monitor_cancel.clear()
        thread = self._monitor_thread_factory(
            target=self._scan_worker, name="speech-monitor", daemon=True,
            args=(monitor["generation"], monitor["folder"], scan_dir, set(monitor["known"]), dict(monitor["pending"])))
        self._monitor_thread = thread
        thread.start()

    def _scan_worker(self, generation: str, folder: str, scan_dir: bool, known: set, pending: dict) -> None:
        """Background thread: reads the folder and file stats only; the result is applied in ``tick``."""
        new: dict[str, tuple[int, int]] = {}
        updated: dict[str, tuple[int, int]] = {}
        dead: list[str] = []
        stable: list[str] = []
        error = ""
        try:
            if scan_dir:
                try:
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if Path(entry.name).suffix.lower() not in MEDIA_EXTENSIONS:
                                continue
                            absolute = os.path.abspath(entry.path)
                            if absolute in known or absolute in pending:
                                continue
                            try:
                                stat = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            new[absolute] = (stat.st_size, stat.st_mtime_ns)
                except OSError as exc:
                    error = f"扫描目录失败：{exc}"
            now = self._clock()
            probed = 0
            for path, (size, mtime, seen_at, _retry_count, retry_after) in list(pending.items()):
                if self._monitor_cancel.is_set():
                    break
                try:
                    stat = os.stat(path)
                except OSError:
                    dead.append(path)
                    continue
                if stat.st_size != size or stat.st_mtime_ns != mtime:
                    updated[path] = (stat.st_size, stat.st_mtime_ns)
                    continue
                if stat.st_size <= 0 or now < retry_after or now - seen_at < self._monitor_stability:
                    continue
                if probed >= MONITOR_SCAN_BATCH:
                    break
                probed += 1
                if self._monitor_probe(path):
                    stable.append(path)
                else:
                    updated[path] = (size, mtime)  # not readable yet: wait out another stability window
        except Exception as exc:  # a probe must never kill the scan thread silently
            error = error or f"检查文件失败：{exc}"
        self._events.put(("monitor", generation, {"new": new, "updated": updated, "dead": dead, "stable": stable,
                                                  "error": error, "scanned": scan_dir}))

    def _on_monitor_scan(self, generation: str, result: dict) -> None:
        monitor = self._monitor
        if monitor is None or generation != monitor["generation"]:
            return
        now = self._clock()
        pending = monitor["pending"]
        for path, (size, mtime) in result["new"].items():
            pending.setdefault(path, (size, mtime, now, 0, 0.0))
        for path, (size, mtime) in result["updated"].items():
            if path in pending:
                previous = pending[path]
                pending[path] = (size, mtime, now, previous[3], previous[4])
        for path in result["dead"]:
            pending.pop(path, None)
        if result["error"]:
            self._log.append(f"[自动导入] {result['error']}")
            self._mark()
        stable = sorted(path for path in result["stable"] if path in pending)
        for path in stable:
            pending.pop(path, None)
        initial = monitor["initial"] and result["scanned"]
        if initial:
            monitor["initial"] = False
            if not result["new"]:
                self._log.append("[自动导入] 初始扫描完成，未找到新文件")
        if stable:
            self._monitor_discovered(stable, initial=initial)
        self._mark()

    def _monitor_discovered(self, paths: list[str], *, initial: bool) -> None:
        monitor = self._monitor
        if monitor is None:
            return
        ready: list[SpeechItem] = []
        for path in paths:
            outcome = self._add_one(path)
            if isinstance(outcome, SpeechItem):
                item = outcome
            elif outcome["code"] == "already_added":
                item = self._find(path)
            else:
                item = None
                self._log.append(f"[自动导入] {Path(path).name}：{outcome['message']}")
            monitor["known"].add(path)
            if item is None:
                continue
            item.watched = True
            retry = path in monitor["retry_paths"]
            monitor["retry_paths"].discard(path)
            if item.state == "waiting" or (retry and item.state in {"failed", "stopped"}):
                ready.append(item)
        if not ready:
            self._mark(force=True)
            return
        self._log.append(f"[自动导入] {'初始扫描' if initial else '检测到'} {len(ready)} 个新文件")
        run = self._run
        if run is not None:
            if run.stop_requested or run.mode != "transcribe":
                self._log.append("[自动导入] 正在停止当前批次，本次发现的文件暂不入队")
            else:
                active = self._active_ids()
                for item in ready:
                    if item.item_id not in active:
                        run.pending.append(item.item_id)
                self._pump()
        elif self._accepts_tasks():
            try:
                self.start({"item_ids": [item.item_id for item in ready]})
            except ProtocolError as error:
                self._log.append(f"[自动导入] 未能开始转录：{error.message}")
        self._mark(force=True)

    def _monitor_maybe_retry(self, run: _Run, item: SpeechItem) -> None:
        monitor = self._monitor
        if monitor is None or not item.watched or run.stop_requested:
            return
        path = os.path.abspath(item.path)
        count = monitor["retries"].get(path, 0) + 1
        if count > MONITOR_MAX_RETRIES:
            self._log.append(f"[自动导入] {Path(path).name}：已达到重试上限，不再重试")
            return
        try:
            stat = os.stat(path)
        except OSError:
            return
        now = self._clock()
        monitor["known"].discard(path)
        monitor["retry_paths"].add(path)
        monitor["retries"][path] = count
        monitor["pending"][path] = (stat.st_size, stat.st_mtime_ns, now, count,
                                    now + MONITOR_RETRY_BACKOFF_SECONDS * (2 ** (count - 1)))
        self._log.append(f"[自动导入] {Path(path).name}：输入可能仍在写入，计划第 {count} 次重试")

    # ---- artifact cleanup -----------------------------------------------------------------
    @staticmethod
    def _unlink(path: str | Path) -> None:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass

    def _cleanup_whisper(self, job: _Job) -> None:
        from whisper_transcribe.temp_cleanup import is_job_output_scratch, scratch_root

        token = job.token
        if job.stop_flag:
            self._unlink(job.stop_flag)
        if job.params_file:
            self._unlink(job.params_file)
        scratch = Path(job.scratch_dir or scratch_root() / token)
        candidates = list(scratch.glob(f"whisper_in_{token}_*.wav"))
        candidates.extend(path for path in scratch.glob(f"subforge_whisper_output_{token}_*.*")
                          if is_job_output_scratch(path, token))
        for path in candidates:
            self._unlink(path)
        try:
            scratch.rmdir()
        except OSError:
            pass  # a locked file keeps the directory for the next ownership-aware sweep
        output_dir = Path(job.output_dir) if job.output_dir else None
        if output_dir is not None and output_dir.is_dir():
            for lock in output_dir.glob("*.whisper.lock"):
                try:
                    if json.loads(lock.read_text(encoding="utf-8")).get("job_id") == token:
                        self._unlink(lock)
                except (OSError, UnicodeDecodeError, ValueError):
                    continue

    def _cleanup_speech(self, job: _Job, *, keep_work_dir: bool) -> None:
        from subforge_app.local_data_paths import SPEECH_TEMP_DIR

        if not job.work_dir or job.request is None:
            return
        work_dir = Path(job.work_dir)
        self._unlink(work_dir / "stop.flag")
        job_id = job.request.job_id
        output_dir = Path(job.output_dir) if job.output_dir else None
        if output_dir is not None and output_dir.is_dir():
            task_token = uuid.uuid5(uuid.NAMESPACE_URL, job_id).hex
            self._unlink(output_dir / f"subforge-whisper-{task_token}.tmp_whisper")
            for lock in output_dir.glob("*.whisper.lock"):
                try:
                    if json.loads(lock.read_text(encoding="utf-8")).get("job_id") == job_id:
                        self._unlink(lock)
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
        root = Path(self._work_root or SPEECH_TEMP_DIR)
        try:
            resolved = work_dir.resolve()
            resolved.relative_to(root.resolve())
        except (OSError, RuntimeError, ValueError):
            return
        if resolved == root.resolve():
            return
        if keep_work_dir:
            # keep the recognized text for manual recovery; drop the big/owned files
            self._unlink(work_dir / "request.json")
            self._unlink(work_dir / "speech-decoded.wav")
        else:
            shutil.rmtree(resolved, ignore_errors=True)

    # ---- snapshot -------------------------------------------------------------------------
    def _snapshot(self) -> dict[str, Any]:
        run = self._run
        items = []
        for item_id in self._order:
            item = self._items[item_id]
            view = item.view()
            view["can_retry_timing"] = item.state == "failed" and item_id in self._retry_sources
            items.append(view)
        phase = "idle" if run is None else ("stopping" if run.stop_requested else "running")
        counts: dict[str, int] = {}
        for item in items:
            counts[item["state"]] = counts.get(item["state"], 0) + 1
        return {
            "revision": self._revision, "phase": phase, "running": run is not None,
            "mode": run.mode if run is not None else "", "route": run.route if run is not None else "",
            "summary": self._last_summary if run is None else "", "items": items,
            "counts": counts, "progress_overall": progress_overall(items),
            "log": list(self._log)[-LOG_LINES:], "monitor": self._monitor_view(),
            "auto_translate": bool(self._settings.group("whisper_transcribe").get("auto_translate_results", True)),
        }
