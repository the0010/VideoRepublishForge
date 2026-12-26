"""核心转录流水线：ffmpeg 预处理 -> whisper-cli 子进程 -> 输出校验。

后端策略（对齐“优先 GPU，不行回退 CPU”）：按候选可执行列表依次尝试；
若当前尝试失败且错误疑似 GPU/CUDA 相关，则回退到下一候选（CPU）重跑，
否则直接抛出。

VAD 与 whisper-cli 全部可调参数从系统配置的 whisper_transcribe 子键
读取（config.load_params）；CLI 仅提供少数覆盖项，留空回落系统配置。

错误处理对齐 SubtitleEdit（SpeechToTextViewModel.cs:1986-1992 / 1745-1748）：
记录可执行路径/完整命令/退出码/stderr 末尾，并以“输出文件是否生成”作为成功判据。
"""

from __future__ import annotations

import logging
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from core.redaction import redact_command

from . import config, errors, paths, srt_postprocess, timestamp_repair
from .temp_cleanup import RECYCLED_PID_MAX_AGE_SECONDS, job_scratch_dir
from .temp_cleanup import pid_is_alive as _pid_is_alive
from .temp_cleanup import sweep_output_residue

log = logging.getLogger("whisper_transcribe")


@dataclass
class TranscribeRunContext:
    """Own all mutable process state for exactly one transcribe invocation."""

    job_token: str = field(default_factory=lambda: uuid.uuid4().hex)
    #: Owned directory for WAV scratch.  The desktop parent supplies this for a
    #: GUI job; direct CLI use derives an equally owned directory from its token.
    scratch_dir: str | Path | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    deadline: float | None = None
    _process: subprocess.Popen | None = field(default=None, init=False, repr=False)
    _process_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _watchdog_done: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _watchdog_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _stop_flag_path: str | None = field(default=None, init=False, repr=False)

    def set_timeout(self, seconds: int | float) -> None:
        """设置**整条流水线**的截止时间（首次调用生效，后续调用是空操作）。

        这条 deadline 由 ffmpeg 预处理与 whisper-cli 共享：`transcribe()` 入口
        就起表，因此预处理花掉的时间会从 whisper-cli 的剩余预算里扣。CLI 帮助
        文案与两处超时报错都按「整体超时」描述，不要再写成「whisper-cli 超时」。
        """
        if seconds > 0 and self.deadline is None:
            self.deadline = time.monotonic() + float(seconds)

    def remaining_timeout(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def set_process(self, process: subprocess.Popen | None) -> None:
        """登记当前子进程；若停止已经先一步落地则立刻杀掉。

        ``request_stop()`` 与 ``set_process()`` 共用 ``_process_lock``：停止请求
        若发生在「上一进程已清空、下一进程还没登记」的交接窗口里，request_stop
        找不到进程可杀，只会置位 stop_event；这里补上对称的一半，保证「先置 stop
        再启动」的进程不会一路跑到底。
        """
        with self._process_lock:
            self._process = process
            kill_now = process is not None and self.stop_event.is_set()
        if kill_now and process is not None and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass

    def clear_process(self, process: subprocess.Popen) -> None:
        with self._process_lock:
            if self._process is process:
                self._process = None

    def request_stop(self) -> None:
        self.stop_event.set()
        with self._process_lock:
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass

    def start_watchdog(self, input_path: str) -> None:
        self._watchdog_done.clear()
        self._stop_flag_path = config.stop_flag_path(input_path, self.job_token)

        def watch() -> None:
            while not self._watchdog_done.wait(0.2):
                flag_path = self._stop_flag_path
                if flag_path and os.path.exists(flag_path):
                    _remove_file(flag_path)
                    self.request_stop()
                    return

        self._watchdog_thread = threading.Thread(target=watch, daemon=True)
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._watchdog_done.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=1)
            self._watchdog_thread = None
        if self._stop_flag_path:
            _remove_file(self._stop_flag_path)
            self._stop_flag_path = None

    def ensure_scratch_dir(self) -> Path:
        """Create and return this run's private, application-owned scratch dir."""

        directory = (
            Path(self.scratch_dir)
            if self.scratch_dir is not None
            else job_scratch_dir(self.job_token)
        )
        directory.mkdir(parents=True, exist_ok=True)
        return directory


def _deep_update(base: dict, override: dict) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and key in base and isinstance(base[key], dict):
            _deep_update(base[key], value)
        else:
            base[key] = value

# whisper_cli JSON 键 -> whisper-cli flag 映射（在 _build_advanced_args 中使用）。
# 不含：model/language/translate/no_gpu/output_format/print_progress（_run_one 单独处理）、
#       output_csv/output_json/output_json_full（由 output_format 统一控制）、
#       output_file/file（运行时 -of/-f 由 _resolve_output / 输入路径生成）。
_ADVANCED_FLAGS: dict[str, str] = {
    "threads": "-t",
    "processors": "-p",
    "offset_t": "-ot",
    "offset_n": "-on",
    "duration": "-d",
    "max_context": "-mc",
    "max_len": "-ml",
    "split_on_word": "-sow",
    "best_of": "-bo",
    "beam_size": "-bs",
    "audio_ctx": "-ac",
    "word_thold": "-wt",
    "entropy_thold": "-et",
    "logprob_thold": "-lpt",
    "no_speech_thold": "-nth",
    "temperature": "-tp",
    "temperature_inc": "-tpi",
    "debug_mode": "-debug",
    "diarize": "-di",
    "tinydiarize": "-tdrz",
    "no_fallback": "-nf",
    "output_words": "-owts",
    "no_prints": "-np",
    "print_special": "-ps",
    "print_colors": "-pc",
    "print_confidence": "--print-confidence",
    "no_timestamps": "-nt",
    "detect_language": "-dl",
    "log_score": "-ls",
    "flash_attn": "-fa",
    "suppress_nst": "-sns",
    "font_path": "-fp",
    "prompt": "--prompt",
    "ov_e_device": "-oved",
    "dtw": "-dtw",
    "suppress_regex": "--suppress-regex",
    "grammar": "--grammar",
    "grammar_rule": "--grammar-rule",
    "grammar_penalty": "--grammar-penalty",
}

#: 取值是**文件路径**的进阶键。whisper-cli 以 `cwd=dirname(exe)` 启动（见 _run_one），
#: 相对路径会相对 `Cpp/` / `CppCuBlas/` 解析，与用户填写时的预期（相对当前目录）
#: 不符，结果是选项静默失效或报一个和输入对不上的错。这里在组装参数时绝对化。
#: **不含 `dtw`**：`-dtw` 的取值是 token 级时间戳的*模型名*（如 `base.en`，见
#: `config.py` 的注释与设置页标签），不是路径，绝对化会把它变成一个不存在的文件名。
_PATH_KEYS = {"font_path", "grammar"}

# 布尔型 flag（true 时追加，false 不追加）。
_BOOL_KEYS = {
    "split_on_word", "debug_mode", "diarize", "tinydiarize", "no_fallback",
    "output_words", "no_prints", "print_special", "print_colors",
    "print_confidence", "no_timestamps", "detect_language", "log_score",
    "flash_attn", "suppress_nst",
}

#: 确定「不带取值」的 flag：布尔开关。声明出来，`redact_command` 才不会把紧跟
#: 其后的另一个 flag 误当成它的取值吃掉。
_BOOLEAN_FLAGS = frozenset(
    [_ADVANCED_FLAGS[key] for key in _BOOL_KEYS if key in _ADVANCED_FLAGS]
    + ["--print-progress", "-ng", "--translate", "--vad", "-vn", "-y"]
    + list(config.OUTPUT_FORMAT_FLAGS.values())
)

#: 确定「带取值」的 flag。取值以 `-` 开头时（`--suppress-regex "-\d+"`、以破折号
#: 开头的 `--prompt`）唯一能识别出它是取值的依据就是这张表——旧实现按「取值长得
#: 像不像 flag」判断，于是这些取值绕过脱敏原样进了日志。
_VALUE_FLAGS = frozenset(
    [flag for key, flag in _ADVANCED_FLAGS.items() if key not in _BOOL_KEYS]
    + [
        "--language", "--model", "-m", "-f", "-of", "-i",
        "--vad-model", "-vm",
        "-ar", "-ac", "-ab", "-af",
    ]
)

_LOG_SAFE_VALUE_FLAGS = {
    "--language",
    "--vad-threshold",
    "--vad-min-speech-duration-ms",
    "--vad-min-silence-duration-ms",
    "--vad-max-speech-duration-s",
    "--vad-speech-pad-ms",
    "--vad-samples-overlap",
    "-t", "-p", "-ot", "-on", "-d", "-mc", "-ml", "-bo", "-bs", "-ac",
    "-wt", "-et", "-lpt", "-nth", "-tp", "-tpi", "--grammar-penalty",
}


def _redact_command(command: list[str]) -> str:
    """Render a useful command shape without user text or private paths.

    共用实现在 `core.redaction.redact_command`；这里只负责提供三张 whisper 侧的
    flag 表。判据从「取值长得像不像 flag」换成「这个 flag 是否带取值」之后，
    `--suppress-regex "-\\d+"` 和以破折号开头的 `--prompt` 也会被脱敏。
    """
    return redact_command(
        command,
        safe_value_flags=_LOG_SAFE_VALUE_FLAGS,
        value_flags=_VALUE_FLAGS,
        boolean_flags=_BOOLEAN_FLAGS,
    )


def _format_flag(fmt: str) -> str:
    flag = config.OUTPUT_FORMAT_FLAGS.get(fmt)
    if not flag:
        raise errors.WhisperTranscribeError(
            f"不支持的输出格式 {fmt!r}（可选：{', '.join(config.OUTPUT_FORMAT_FLAGS)}）"
        )
    return flag


def _lock_age_seconds(lock_path: Path) -> float | None:
    try:
        return time.time() - lock_path.stat().st_mtime
    except OSError:
        return None


def _reclaim_dead_lock(lock_path: Path) -> bool:
    """回收一个已经没有主人的 `.whisper.lock`。

    「活 PID」不能无限期地保护一把锁：宿主被硬杀后锁留在用户的输出目录里，PID 号一旦
    被系统回收给任意别的进程，这把锁就永远「看起来有主」，`_dedupe` 于是永久改用
    `video_2.srt`、`_3`……用户要的 `video.srt` 再也不会生成，而且只有 INFO 级日志。
    同项目的 `temp_cleanup` 用整段 docstring 描述了同一个危险，并用
    `RECYCLED_PID_MAX_AGE_SECONDS` 兜住；这里沿用同一个常量作为年龄上限：没有任何一次
    转录会跑满一周，超过这个年龄的锁一律按「PID 已被回收」处理。
    """
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = int(payload["pid"])
        job_id = str(payload["job_id"])
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False
    if not job_id:
        return False
    if _pid_is_alive(pid):
        age = _lock_age_seconds(lock_path)
        # 读不到 mtime 时不做年龄判断：只能相信那个看起来还活着的 PID。
        if age is None or age < RECYCLED_PID_MAX_AGE_SECONDS:
            return False
        log.info(
            "锁文件的 PID %s 仍在，但已超过 %.0f 天无人更新，按 PID 回收处理: %s",
            pid,
            RECYCLED_PID_MAX_AGE_SECONDS / 86400,
            lock_path,
        )
    try:
        lock_path.unlink()
        return True
    except OSError:
        return False


def _dedupe(file_path: Path, job_id: str | None = None) -> tuple[Path, Path]:
    """若 file_path 已存在，按 stem_2, stem_3, ... 返回首个不冲突的路径。

    whisper-cli 用 -of <stem>（无扩展名）写出 stem.<ext>，故避让时 stem 与
    file_path 同步改动，二者始终一致（output_path == stem + "." + ext）。
    仅在输出落向目录的分支调用；显式文件路径分支不避让（向后兼容覆盖语义）。
    """
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        errors.raise_if_windows_path_too_long(exc)
        raise
    ext = file_path.suffix
    base = file_path.with_suffix("")
    n = 1
    while True:
        candidate = file_path if n == 1 else base.parent / f"{base.name}_{n}{ext}"
        lock_path = candidate.with_name(candidate.name + ".whisper.lock")
        if candidate.exists():
            if lock_path.exists():
                _reclaim_dead_lock(lock_path)
            n += 1
            continue
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _reclaim_dead_lock(lock_path):
                continue
            n += 1
            continue
        except OSError as exc:
            errors.raise_if_windows_path_too_long(exc)
            raise
        try:
            payload = json.dumps({
                "pid": os.getpid(),
                "job_id": job_id or uuid.uuid4().hex,
            }).encode("utf-8")
            os.write(fd, payload)
        finally:
            os.close(fd)
        if n > 1:
            log.info("目标文件已存在或已被占用，改用: %s", candidate)
        return candidate, lock_path


def _resolve_output(
    args, fmt_from_json: str, job_id: str | None = None
) -> tuple[str, str, str, str | None]:
    """返回 (最终输出路径, 格式, 无扩展名 stem 用于 -of)。

    --output 语义：
      - 空                  -> 输出落在输入文件所在目录
      - 已存在的目录/目录名 -> 输出落在该目录下，文件名 = 输入 stem + .<fmt>
      - 带扩展名的文件路径  -> 直接作为输出文件（向后兼容）

    格式优先级：--format > --output 扩展名 > JSON 的 output_format。
    """
    input_path = Path(args.input).expanduser().resolve()
    cli_fmt = getattr(args, "format", None)
    if not args.output:
        fmt = (cli_fmt or fmt_from_json or "srt").lower()
        ext = config.OUTPUT_FORMAT_EXTENSIONS[fmt]
        file_path, lock_path = _dedupe(
            input_path.with_name(f"{input_path.stem}{ext}"), job_id
        )
        return str(file_path), fmt, str(file_path.with_suffix("")), str(lock_path)

    raw = args.output.strip()
    out = Path(raw).expanduser().resolve()
    # 「目录还是文件」的判据不能只看「有没有点号」：`D:\out\2024.10.05`、`字幕.输出`
    # 这类尚未创建的目录同样带 suffix。除既有的三条判据外，再补一条：
    # 后缀不是任何一种受支持的输出扩展名，且该路径不是已存在的文件时，按目录解释。
    known_output_exts = {ext.lower() for ext in config.OUTPUT_FORMAT_EXTENSIONS.values()}
    is_dir = (
        (not out.suffix)
        or out.is_dir()
        or raw.endswith("\\")
        or raw.endswith("/")
        or (out.suffix.lower() not in known_output_exts and not out.is_file())
    )
    if is_dir:
        fmt = (cli_fmt or fmt_from_json or "srt").lower()
        ext = config.OUTPUT_FORMAT_EXTENSIONS[fmt]
        file_path, lock_path = _dedupe(out / f"{input_path.stem}{ext}", job_id)
        return str(file_path), fmt, str(file_path.with_suffix("")), str(lock_path)

    fmt = (cli_fmt or out.suffix.lstrip(".")).lower()
    if not fmt:
        raise errors.WhisperTranscribeError(
            "--output 无扩展名，请用 --format 指定格式"
        )
    output_ext = out.suffix.lower()
    expected_ext = config.OUTPUT_FORMAT_EXTENSIONS.get(fmt)
    if cli_fmt and output_ext != expected_ext:
        raise errors.WhisperTranscribeError(
            f"--format {cli_fmt} 与 --output 扩展名 {output_ext} 不一致"
        )
    return str(out), fmt, str(out.with_suffix("")), None


def _build_vad_args(vad_params: dict) -> list[str]:
    """根据系统配置的 vad 参数组装 --vad 参数。enabled=false 返回 []。"""
    if not vad_params.get("enabled", config.DEFAULT_VAD["enabled"]):
        return []
    vad_model = paths.resolve_vad_model(
        vad_params.get("model", config.DEFAULT_VAD["model"]) or None
    )
    if not vad_model or not os.path.isfile(vad_model):
        raise errors.VadModelNotFound(
            "VAD 已开启但找不到 silero 模型。请在系统配置的 "
            "whisper_transcribe.vad.model 指定，或设 enabled=false 关闭 VAD。"
        )
    vad_model = str(Path(vad_model).expanduser().resolve())
    max_speech_duration = vad_params.get(
        "max_speech_duration_s", config.DEFAULT_VAD["max_speech_duration_s"]
    )
    if (
        not isinstance(max_speech_duration, (int, float))
        or isinstance(max_speech_duration, bool)
        or float(max_speech_duration) < 0.0
    ):
        max_speech_duration = config.DEFAULT_VAD["max_speech_duration_s"]
    return [
        "--vad",
        "--vad-model", vad_model,
        "--vad-threshold",
        _fmt_num(vad_params.get("threshold", config.DEFAULT_VAD["threshold"])),
        "--vad-min-speech-duration-ms",
        str(int(vad_params.get(
            "min_speech_duration_ms", config.DEFAULT_VAD["min_speech_duration_ms"]
        ))),
        "--vad-min-silence-duration-ms",
        str(int(vad_params.get(
            "min_silence_duration_ms", config.DEFAULT_VAD["min_silence_duration_ms"]
        ))),
        "--vad-max-speech-duration-s", _fmt_num(max_speech_duration),
        "--vad-speech-pad-ms",
        str(int(vad_params.get("speech_pad_ms", config.DEFAULT_VAD["speech_pad_ms"]))),
        "--vad-samples-overlap",
        _fmt_num(vad_params.get("samples_overlap", config.DEFAULT_VAD["samples_overlap"])),
    ]


def _build_advanced_args(cli_params: dict) -> list[str]:
    """根据 JSON whisper_cli 参数组装进阶 flag（不含 _run_one 单独处理的项）。"""
    out: list[str] = []
    for key, flag in _ADVANCED_FLAGS.items():
        if key not in cli_params:
            continue
        val = cli_params[key]
        if key in _BOOL_KEYS:
            if val:
                out.append(flag)
            continue
        # 字符串型：非空才追加
        if isinstance(val, str):
            if val:
                if key in _PATH_KEYS:
                    val = str(Path(val).expanduser().resolve())
                out += [flag, val]
            continue
        # 数值型：始终追加（0/-1 等默认值 whisper-cli 自身按默认处理，显式传无副作用）
        if isinstance(val, bool):  # 防御：bool 是 int 子类
            if val:
                out.append(flag)
            continue
        if isinstance(val, (int, float)):
            out += [flag, _fmt_num(val)]
    return out


def _fmt_num(v) -> str:
    """格式化数值：整数尾省去 .0，浮点保留必要精度。"""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return f"{v:.2f}"
    return str(v)


def _preprocess_audio(
    input_path: str,
    ffmpeg: str,
    channels: int = 1,
    timeout: int = 0,
    context: TranscribeRunContext | None = None,
) -> str:
    """ffmpeg：任意输入 -> 16kHz mono wav 临时文件。"""
    context = context or TranscribeRunContext()
    context.set_timeout(timeout)
    # The PID belongs in the name: it is what lets a later sweep tell a WAV whose
    # owner died from one a concurrent run is still writing.
    fd, tmp = tempfile.mkstemp(
        suffix=".wav",
        prefix=f"whisper_in_{context.job_token}_{os.getpid()}_",
        dir=str(context.ensure_scratch_dir()),
    )
    os.close(fd)
    wave_args = list(config.FFMPEG_WAVE_ARGS)
    wave_args[wave_args.index("-ac") + 1] = str(channels)
    cmd = [ffmpeg, "-y", "-i", input_path] + wave_args + [tmp]
    log.info("ffmpeg 预处理: %s", _redact_command(cmd))
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        _remove_file(tmp)
        errors.raise_if_windows_path_too_long(exc, errors.TranscribeFailed)
        raise errors.FfmpegNotFound(f"ffmpeg 不可执行: {ffmpeg} ({exc})")
    context.set_process(proc)
    stderr_chunks: deque[bytes] = deque(maxlen=16)

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while chunk := proc.stderr.read(4096):
            stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()
    try:
        while True:
            wait_time = 0.5
            remaining = context.remaining_timeout()
            if remaining is not None:
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    _remove_file(tmp)
                    raise errors.TranscribeTimeout(
                        f"转录超时（--timeout {timeout}s 是 ffmpeg 预处理 + "
                        "whisper-cli 的整体预算），超时发生在 ffmpeg 预处理阶段"
                    )
                wait_time = min(0.5, remaining)
            try:
                result = proc.wait(timeout=wait_time)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        context.clear_process(proc)
        if proc.poll() is not None:
            stderr_thread.join(timeout=5)
    if context.stop_event.is_set():
        _remove_file(tmp)
        raise errors.TranscribeStopped("转录已被用户停止")
    if result != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
        tail = b"".join(stderr_chunks).decode("utf-8", "replace")[-2000:]
        _remove_file(tmp)
        raise errors.TranscribeFailed(
            f"ffmpeg 失败 (exit {result})。stderr:\n{tail}"
        )
    return tmp


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


#: 真正在报错的行。CUDA 构建每次启动都会往 stderr 打印
#: ``ggml_cuda_init: found 1 CUDA devices`` 这类设备枚举横幅，若对整条消息做
#: 关键词子串匹配，``cuda`` 恒命中，任何非 GPU 失败都会白跑一整轮 CPU。
_ERROR_LINE_RE = re.compile(
    r"(error|failed|failure|fatal|abort|cannot|unable|unsupported"
    r"|not supported|invalid|out of memory)"
)


def _significant_error_lines(message: str) -> list[str]:
    """挑出消息里真正在报错的行（小写），启动横幅一概不算。"""
    picked: list[str] = []
    for raw in message.splitlines():
        low = raw.strip().lower()
        if low and _ERROR_LINE_RE.search(low):
            picked.append(low)
    return picked


def _looks_like_gpu_failure(message: str) -> bool:
    """错误信息是否疑似 GPU/CUDA 相关（用于触发 CPU 回退）。

    只在报错行上匹配关键词，不看设备枚举横幅。
    """
    return any(
        keyword in line
        for line in _significant_error_lines(message)
        for keyword in config.GPU_FAILURE_KEYWORDS
    )


def _lacks_error_evidence(stderr: str | None) -> bool:
    """stderr 里没有任何报错行 —— 失败原因无法归因，应当给下一候选一次机会。

    CUDA 构建在显存分配失败后可能静默收场：stderr 全空，或退出码 0 却根本没产出
    输出文件。这两种「查不出原因」的失败都必须允许回退到 CPU；反之只要 stderr
    里有明确的报错行（例如 ``error: failed to open the audio file``），就说明原因
    与 GPU 无关，不该再浪费一轮 CPU。
    """
    if stderr is None:
        return False
    return not _significant_error_lines(stderr)


def _repair_srt_output(output_path: str, fmt: str, repair_params: dict) -> None:
    """Best-effort SRT timestamp repair; never fail the transcription."""
    if fmt != "srt":
        return
    try:
        settings = timestamp_repair.load_settings(repair_params)
    except Exception as exc:
        log.warning("SRT 时间戳修复配置加载失败，跳过修复: %s", exc)
        return
    if not settings.enabled:
        log.info("SRT 时间戳修复已关闭")
        return
    try:
        timestamp_repair.repair_srt_timestamps(output_path, settings)
    except errors.TranscribeFailed:
        raise
    except Exception as exc:
        log.warning("SRT 时间戳修复失败，保留 whisper 原始输出: %s", exc)


def _postprocess_srt_output(
    output_path: str,
    fmt: str,
    repair_params: dict,
    postprocess_params: dict,
) -> None:
    if fmt != "srt":
        return

    _repair_srt_output(output_path, fmt, repair_params)

    if not postprocess_params.get("remove_punctuation_only_cues", True):
        log.info("SRT 纯标点字幕筛查已关闭")
    else:
        try:
            result = srt_postprocess.remove_punctuation_only_cues(output_path)
            log.info(
                "SRT 纯标点字幕筛查完成: total=%s deleted=%s",
                result.total_entries,
                result.deleted_entries,
            )
        except errors.TranscribeFailed:
            raise
        except Exception as exc:
            log.warning("SRT 纯标点字幕筛查失败，保留当前转录输出: %s", exc)

    if not postprocess_params.get("remove_trailing_period", True):
        log.info("SRT 句末句号移除已关闭")
        return
    try:
        result = srt_postprocess.remove_srt_terminal_periods(output_path)
        log.info(
            "SRT 句末句号处理完成: total=%s modified=%s",
            result.total_entries,
            result.modified_entries,
        )
    except errors.TranscribeFailed:
        raise
    except Exception as exc:
        log.warning("SRT 句末句号处理失败，保留当前转录输出: %s", exc)


def _publish_staged_output(staged_path: Path, output_path: Path) -> None:
    """Publish a validated CLI result through Python, preserving old output on failure.

    whisper-cli builds on Windows may convert ``-of`` through the active ANSI
    code page.  A Japanese or otherwise unrepresentable output path then fails
    after transcription has completed.  Write a Python-owned temporary file
    beside the destination and replace atomically so explicit-file overwrite
    behavior remains intact, including when scratch and output are on different
    volumes.
    """
    temporary_path: Path | None = None
    try:
        candidate_path = output_path.with_name(
            f"subforge-whisper-{uuid.uuid4().hex}.tmp_whisper"
        )
        with candidate_path.open("xb") as temporary:
            temporary_path = candidate_path
            with staged_path.open("rb") as source:
                shutil.copyfileobj(source, temporary)
        os.replace(temporary_path, output_path)
    except OSError as exc:
        try:
            errors.raise_if_windows_path_too_long(exc, errors.TranscribeFailed)
        except errors.TranscribeFailed as failure:
            failure.stderr = f"error: output publication failed: {exc}"
            raise
        failure = errors.TranscribeFailed(
            f"无法保存转录输出: {output_path} ({exc})"
        )
        failure.stderr = f"error: output publication failed: {exc}"
        raise failure from exc
    finally:
        if temporary_path is not None:
            _remove_file(str(temporary_path))


def _split_extra_args(extra: str, posix: bool | None = None) -> list[str]:
    """拆分 ``--extra`` 透传串。

    POSIX 模式下 ``shlex.split`` 把反斜杠当转义字符，Windows 路径会被静默吃掉
    （``-fp C:\\Windows\\arial.ttf`` -> ``C:Windowsarial.ttf``），whisper-cli 拿到
    一个不存在的路径后多半只是忽略该选项，用户得到「参数没生效」却没有任何报错。
    因此在 Windows 上按 Windows 自身语义拆分（``posix=False``），并去掉 shlex
    在该模式下保留的成对引号。
    """
    if not extra:
        return []
    if posix is None:
        posix = os.name != "nt"
    if posix:
        return shlex.split(extra)
    tokens = []
    for token in shlex.split(extra, posix=False):
        if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
            token = token[1:-1]
        tokens.append(token)
    return tokens


def _run_failure(message: str, stderr_tail: str) -> errors.TranscribeFailed:
    """构造一次 whisper-cli 失败。

    ``stderr`` 属性是回退判据的输入，四处失败点必须都带上（哪怕是空串）——退出码
    为 0 但没产出/产出空文件/没更新文件这三种同样可能是 GPU 静默失败。
    """
    failure = errors.TranscribeFailed(message)
    failure.stderr = stderr_tail
    return failure


def _run_one(exe: str, args, model: str, format_flag: str, vad_args: list[str],
             advanced_args: list[str], cli_params: dict,
             audio_in: str, stem: str, output_path: str,
             context: TranscribeRunContext | None = None) -> str:
    """单次尝试：用给定 exe 运行 whisper-cli，成功返回输出路径。

    活动值优先级：CLI 覆盖 > JSON whisper_cli > 默认。
    """
    context = context or TranscribeRunContext()
    # ffmpeg 预处理的 finally 会清空 _process，交接窗口里的停止只置了 stop_event、
    # 没有进程可杀；这里先看一眼，避免白拉起一次可能跑数小时的 whisper-cli。
    if context.stop_event.is_set():
        raise errors.TranscribeStopped("转录已被用户停止")
    context.set_timeout(getattr(args, "timeout", 0))
    language = getattr(args, "language", None) or cli_params.get("language") or "auto"
    translate = getattr(args, "translate", None)
    if translate is None:
        translate = bool(cli_params.get("translate", False))
    no_gpu = getattr(args, "no_gpu", None)
    if no_gpu is None:
        no_gpu = bool(cli_params.get("no_gpu", False))
    print_progress = bool(cli_params.get("print_progress", True))

    cmd = [
        exe,
        "--language", language,
        "--model", model,
        format_flag,
    ]
    if print_progress:
        cmd.append("--print-progress")
    if no_gpu:
        cmd.append("-ng")
    if translate:
        cmd.append("--translate")
    cmd += vad_args
    cmd += advanced_args
    if args.extra:
        cmd += _split_extra_args(args.extra)
    cmd += ["-f", audio_in, "-of", stem]

    log.info("whisper-cli: %s", _redact_command(cmd))
    before = None
    try:
        stat = os.stat(output_path)
        before = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=os.path.dirname(exe) or None,
        )
    except OSError as exc:
        errors.raise_if_windows_path_too_long(exc, errors.TranscribeFailed)
        raise errors.ExecutableNotFound(f"whisper-cli 不可执行: {exe} ({exc})")

    context.set_process(proc)

    assert proc.stderr is not None
    assert proc.stdout is not None
    lines: deque[str] = deque(maxlen=2000)
    vad_segments: int | None = None

    def _reader() -> None:
        nonlocal vad_segments
        for line in proc.stderr:
            match = re.search(r"Final speech segments after filtering:\s*(\d+)\b", line)
            if match:
                vad_segments = int(match.group(1))
            lines.append(line)
            log.info("[whisper-cli] %s", line.rstrip())

    # 同时 drain stdout：whisper-cli 把分段文本写往 stdout，若只读 stderr
    # 会让 stdout 管道缓冲写满（Windows ~4-64KB）而阻塞 whisper-cli，进而
    # 导致 stderr 读取也卡死、日志被截断。
    def _stdout_reader() -> None:
        for line in proc.stdout:
            log.info("[whisper-cli:out] %s", line.rstrip())

    reader_thread = threading.Thread(target=_reader, daemon=True)
    stdout_thread = threading.Thread(target=_stdout_reader, daemon=True)
    reader_thread.start()
    stdout_thread.start()
    try:
        while True:
            wait_time = 0.5
            remaining = context.remaining_timeout()
            if remaining is not None:
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise errors.TranscribeTimeout(
                        f"转录超时（--timeout {args.timeout}s 是 ffmpeg 预处理 + "
                        "whisper-cli 的整体预算），超时发生在 whisper-cli 阶段"
                    )
                wait_time = min(0.5, remaining)
            try:
                proc.wait(timeout=wait_time)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        context.clear_process(proc)
        reader_thread.join(timeout=5)
        stdout_thread.join(timeout=5)

    if context.stop_event.is_set():
        raise errors.TranscribeStopped("转录已被用户停止")

    # deque 不支持切片，必须先转成列表；这里是四处失败共用的诊断素材，缺了它
    # 回退判据（getattr(e, "stderr", ...)）就永远拿不到 stderr。
    stderr_tail = "".join(list(lines)[-30:])

    def _discard_partial_output() -> None:
        """失败路径上删掉**本次运行新建**的半截输出。

        `before is None` 表示进入本次运行时该文件并不存在，所以它只可能是
        whisper-cli 崩溃/被杀前写了一半的产物。留着它有两个坏处：用户会拿到一份
        看起来正常、其实内容不全的字幕；`_dedupe` 从此认定该文件名已被占用，
        之后每次重跑都改名成 `video_2.srt`。
        已存在的旧文件（`before` 不为 None）绝不删除——那是用户自己的数据。
        """
        if before is None and os.path.isfile(output_path):
            _remove_file(output_path)

    if proc.returncode != 0:
        _discard_partial_output()
        if proc.returncode & 0xFFFFFFFF == 0xC0000135:
            raise _run_failure(
                "whisper-cli 启动失败 (0xC0000135)：缺少依赖 DLL，"
                "请检查或重新安装该后端组件及运行库；当前日志无法确定 DLL 名称。\n"
                + stderr_tail, stderr_tail,
            )
        raise _run_failure(
            f"whisper-cli 退出码 {proc.returncode}。stderr 末尾:\n" + stderr_tail,
            stderr_tail,
        )
    if vad_segments == 0 and "--vad" in cmd and (
        not os.path.isfile(output_path) or os.path.getsize(output_path) == 0
    ):
        _discard_partial_output()
        raise errors.VadNoSpeech("VAD 未检测到语音段（0 段），未生成有效字幕。")
    if not os.path.isfile(output_path):
        raise _run_failure(
            f"whisper-cli 退出 0 但未生成输出文件: {output_path}", stderr_tail
        )
    stat = os.stat(output_path)
    if stat.st_size == 0:
        _discard_partial_output()
        raise _run_failure(
            f"whisper-cli 生成了空输出文件: {output_path}", stderr_tail
        )
    if before == (stat.st_mtime_ns, stat.st_size):
        raise _run_failure(
            f"whisper-cli 未更新已有输出文件: {output_path}", stderr_tail
        )
    log.info("输出已生成: %s", output_path)
    return output_path


def transcribe(
    args,
    overrides: dict | None = None,
    context: TranscribeRunContext | None = None,
) -> str:
    """执行完整流水线，返回生成的输出文件路径。

    VAD 与 whisper-cli 调优参数从系统配置读取，并由 overrides 覆盖；CLI 覆盖项
    （--model/--language/--format/--translate/--no-gpu）留空时回落系统配置。

    后端策略：按 paths.resolve_executables 返回的候选列表依次尝试。若当前候选
    失败且错误疑似 GPU/CUDA 相关（或该候选可执行文件不可用），则回退到下一候选
    重跑；超时与非 GPU 类失败不重试。no_gpu=true（CLI 或 JSON）时不做 GPU 回退。
    """
    input_path = str(Path(args.input).expanduser().resolve())
    if not os.path.isfile(input_path):
        raise errors.InputNotFound(f"找不到输入音频: {args.input}")

    context = context or TranscribeRunContext(
        job_token=getattr(args, "job_token", None) or uuid.uuid4().hex,
        scratch_dir=getattr(args, "scratch_dir", None) or None,
    )
    context.set_timeout(getattr(args, "timeout", 0))
    context.start_watchdog(input_path)
    output_lock: str | None = None
    staged_output_path: Path | None = None
    try:
        params = config.load_params()
        if overrides:
            _deep_update(params, overrides)
            params = config.load_params({"whisper_transcribe": params})
        cli_params = params["whisper_cli"]
        vad_params = params["vad"]
        repair_params = params["timestamp_repair"]
        postprocess_params = params["srt_postprocess"]

        # 模型：CLI > JSON > 环境变量 > Cpp/Models 自动探测
        cli_model = getattr(args, "model", None)
        if not cli_model:  # None 或空串 -> 用 JSON 的 model
            cli_model = cli_params.get("model") or None
        model = paths.resolve_model(cli_model)
        if not os.path.isfile(model):
            raise errors.ModelNotFound(f"找不到 whisper 模型: {model}")
        model = str(Path(model).expanduser().resolve())

        # no_gpu 最终值（影响是否做 GPU 回退判定）
        no_gpu_final = getattr(args, "no_gpu", None)
        if no_gpu_final is None:
            no_gpu_final = bool(cli_params.get("no_gpu", False))
        if cli_params.get("detect_language"):
            raise errors.WhisperTranscribeError(
                "detect_language 仅检测语言且不生成字幕，不能用于转录任务"
            )

        output_path, fmt, stem, output_lock = _resolve_output(
            args, cli_params.get("output_format", "srt"), context.job_token
        )
        cli_stem = stem
        cli_output_path = output_path
        # Some Windows whisper-cli builds cannot create output files through
        # non-ASCII -of paths (including a Unicode parent directory).  Keep the
        # final path and its lock semantics in Python, and give the CLI a short,
        # ASCII-only name inside this job's owned local_data scratch directory.
        if not cli_stem.isascii():
            staged_stem = (
                context.ensure_scratch_dir()
                / f"subforge_whisper_output_{context.job_token}_{os.getpid()}"
            ).resolve()
            if not str(staged_stem).isascii():
                raise errors.WhisperTranscribeError(
                    "Whisper 临时目录路径包含非 ASCII 字符，无法安全生成暂存输出。"
                )
            extension = config.OUTPUT_FORMAT_EXTENSIONS[fmt]
            cli_stem = str(staged_stem)
            cli_output_path = str(staged_stem.with_name(staged_stem.name + extension))
            staged_output_path = Path(cli_output_path)
        # 上一次运行如果在「写中间文件 → replace」的窗口里被硬杀，会在这个目录里
        # 留下 `.tmp_repair` / `.tmp_postprocess` 或输出发布临时文件。它们不在系统临时目录，现成的
        # 清扫器扫不到；本次运行正好经过这里，顺手把过期的收掉（尽力而为，
        # 失败不影响转录）。
        try:
            sweep_output_residue(Path(output_path).parent)
        except OSError as exc:  # pragma: no cover - 目录不可读时不该拖垮转录
            log.debug("输出目录残留清扫跳过: %s", exc)
        try:
            format_flag = _format_flag(fmt)
            vad_args = _build_vad_args(vad_params)
            advanced_args = _build_advanced_args(cli_params)

            ffmpeg = ""
            if not args.no_preprocess:
                ffmpeg = paths.resolve_ffmpeg(args.ffmpeg)
                if not (os.path.isfile(ffmpeg) or shutil.which(ffmpeg)):
                    raise errors.FfmpegNotFound(f"找不到 ffmpeg: {ffmpeg}")

            has_explicit_cli = bool(args.whisper_cli or os.environ.get(paths.ENV_WHISPER_CLI))
            # 先让环境变量与 --backend 收敛成一个后端，再套 no_gpu。顺序反了的话
            # WHISPER_BACKEND=cuda 会把 no_gpu 推出的 cpu 顶回去，而 no_gpu 又关掉
            # 了回退，任务在没有 NVIDIA 驱动的机器上直接判死。
            backend = paths.effective_backend(args.backend)
            if no_gpu_final and not has_explicit_cli and backend != "cpu":
                backend = "cpu"
            candidates = paths.resolve_executables(
                args.whisper_cli, backend, respect_env=False
            )
            runnable = [c for c in candidates if c and (os.path.isfile(c) or shutil.which(c))]
            if not runnable:
                target = candidates[0] if candidates else "whisper-cli"
                raise errors.ExecutableNotFound(f"找不到 whisper-cli: {target}")

            try:
                Path(stem).parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                errors.raise_if_windows_path_too_long(exc)
                raise
            channels = 2 if cli_params.get("diarize") else 1
            audio_in = (
                input_path
                if args.no_preprocess
                else _preprocess_audio(
                    input_path, ffmpeg, channels, args.timeout, context
                )
            )
            try:
                last_err: Exception | None = None
                for idx, exe in enumerate(runnable):
                    is_last = idx == len(runnable) - 1
                    try:
                        try:
                            out = _run_one(exe, args, model, format_flag, vad_args,
                                           advanced_args, cli_params,
                                           audio_in, cli_stem, cli_output_path, context)
                        except errors.VadNoSpeech as original:
                            # 显式透传参数可能重新开启 VAD，不改写用户的 extra。
                            if "--vad" in _split_extra_args(args.extra):
                                raise
                            log.warning("VAD 检测到 0 段语音，在同一后端关闭 VAD 重试一次。")
                            try:
                                out = _run_one(exe, args, model, format_flag, [],
                                               advanced_args, cli_params,
                                               audio_in, cli_stem, cli_output_path, context)
                            except errors.TranscribeFailed as retry_error:
                                raise errors.VadNoSpeech(
                                    f"{original} 同一后端关闭 VAD 重试仍失败：{retry_error}"
                                ) from retry_error
                        if staged_output_path is not None:
                            _publish_staged_output(Path(out), Path(output_path))
                            out = output_path
                        _postprocess_srt_output(
                            out, fmt, repair_params, postprocess_params
                        )
                        return out
                    except errors.TranscribeTimeout:
                        raise
                    except errors.TranscribeStopped:
                        raise
                    except errors.VadNoSpeech:
                        raise
                    except errors.ExecutableNotFound as e:
                        last_err = e
                        if is_last:
                            raise
                        log.warning("候选可执行不可用，尝试下一后端: %s", e)
                        continue
                    except errors.TranscribeFailed as e:
                        last_err = e
                        if is_last or no_gpu_final:
                            raise
                        if (
                            _looks_like_gpu_failure(str(e))
                            or _lacks_error_evidence(getattr(e, "stderr", None))
                        ):
                            log.warning(
                                "当前后端失败（GPU 错误或缺少明确错误证据），尝试下一后端。原因: %s",
                                (str(e).splitlines()[-1] if str(e).strip() else "未知"),
                            )
                            continue
                        raise
                assert last_err is not None
                raise last_err
            finally:
                if not args.no_preprocess and os.path.exists(audio_in):
                    _remove_file(audio_in)
        finally:
            context.stop_watchdog()
    finally:
        context.stop_watchdog()
        if staged_output_path is not None:
            _remove_file(str(staged_output_path))
        if output_lock:
            _remove_file(output_lock)
