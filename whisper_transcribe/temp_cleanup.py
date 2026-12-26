"""Reclaim transcription scratch files whose owning process is gone.

The ffmpeg pre-processing step writes a 16 kHz mono WAV of the *entire* input
to the owned ``local_data/temp/whisper/<job-token>/`` directory -- roughly
115 MB per hour of media -- and deletes it in a ``finally``.  That covers every
ordinary exit, and the GUI additionally sweeps a finished job's own token. What
neither covers is the process dying without running its cleanup: a crash, a
taskkill, a power loss, or a WAV still locked by ffmpeg at the moment the app is
torn down.  Those files are invisible (nothing lists them) and large (they
stack up per run), which is exactly how a temp directory quietly fills with
gigabytes of ``whisper_in_*.wav``.

Both filename shapes carry the PID of the process that created them, so an
orphan is identifiable rather than merely old: a file is collectable once its
owner is no longer running.  Two age cutoffs back that up.  Files with no PID in
the name (written by an older build) can only be judged by age at all.  And a
PID that reads as alive is *not* trusted forever: Windows recycles PIDs, and the
shim subprocess that owns a WAV is short-lived, so an unrelated process
inheriting its number would otherwise shield hundreds of megabytes permanently.

A legacy WAV can occasionally *look* like it carries a PID, because ``tempfile``
picks the trailing random segment freely and it may happen to start with digits
followed by an underscore.  Both readings are safe: either the bogus number is
dead and the file -- already an orphan by definition, since no current build
writes that shape -- is collected now, or it is alive and the file waits out
``RECYCLED_PID_MAX_AGE_SECONDS`` instead of the shorter no-PID cutoff.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from subforge_app.local_data_paths import WHISPER_TEMP_DIR


# Job tokens are uuid4().hex, so the underscore after the token is unambiguous.
# The PID group is best-effort for legacy names (see the module docstring).
_WAVE_NAME = re.compile(r"^whisper_in_(?P<token>[0-9a-fA-F]+)_(?P<pid>\d+)_")
_PARAMS_NAME = re.compile(r"^subforge_whisper_params_(?P<token>[0-9a-fA-F]+)_(?P<pid>\d+)\.json$")
_OUTPUT_NAME = re.compile(
    r"^subforge_whisper_output_(?P<token>[0-9a-fA-F]{32})_(?P<pid>\d+)\.(?:srt|vtt|txt|lrc|csv|json)$"
)

_SCRATCH_GLOBS = (
    "whisper_in_*.wav",
    "subforge_whisper_params_*.json",
)
_JOB_DIRECTORY = re.compile(r"^[0-9a-fA-F]{32}$")

# Long enough that a genuinely slow transcription of a multi-hour file is never
# collected out from under a running job whose PID we failed to read.
DEFAULT_MAX_AGE_SECONDS = 24 * 3600

# Ceiling on how long a live-looking PID may protect a file. No transcription
# runs for a week; a recycled PID can claim one forever.
RECYCLED_PID_MAX_AGE_SECONDS = 7 * 24 * 3600


def scratch_root() -> Path:
    """转录 WAV、参数快照与 Unicode 输出 CLI 暂存文件的落盘根。

    单独抽成函数是为了给「写入 / 清扫 / 清扫式删除」三处一个共同的入口。生产
    路径固定为 ``local_data/temp/whisper``；测试可以替换此函数为各自的 ``tmp_path``
    而不会触碰开发者机器的真实用户数据。
    """
    return WHISPER_TEMP_DIR


def job_scratch_dir(token: str, *, root: str | Path | None = None) -> Path:
    """Return the owned scratch directory for one transcription job.

    The token is part of the directory *and* the filenames kept for legacy
    recognition.  Rejecting arbitrary names is important because cleanup later
    receives this directory and must never be tricked into treating a sibling
    path as an application-owned job.
    """

    normalized = str(token).strip()
    if _JOB_DIRECTORY.fullmatch(normalized) is None:
        raise ValueError("Transcription job token must be a 32-character hex value")
    return (Path(root) if root is not None else scratch_root()) / normalized


@dataclass(frozen=True, slots=True)
class SweepResult:
    removed_files: int = 0
    freed_bytes: int = 0


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _kernel32():
    """Bind kernel32 once with explicit signatures.

    Without argtypes the HANDLE round-trips through a 32-bit C int, which
    truncates on Win64 and leaks the handle we then fail to close.
    """
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        library = ctypes.windll.kernel32
        library.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        library.OpenProcess.restype = wintypes.HANDLE
        library.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        library.GetExitCodeProcess.restype = wintypes.BOOL
        library.CloseHandle.argtypes = (wintypes.HANDLE,)
        library.CloseHandle.restype = wintypes.BOOL
        _KERNEL32 = library
    return _KERNEL32


_KERNEL32 = None


def pid_is_alive(pid: int) -> bool:
    """Whether ``pid`` names a running process, without requiring rights over it."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            # A process that exited with code 259 reads as alive; the recycled-PID
            # age ceiling in the sweep is what stops that from being permanent.
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def scratch_owner_pid(name: str) -> int | None:
    """PID encoded in a scratch filename, or ``None`` for the legacy shapes."""
    match = _scratch_name_match(name)
    if match is None:
        return None
    try:
        return int(match.group("pid"))
    except ValueError:
        return None


def is_job_output_scratch(path: str | Path, token: str) -> bool:
    """Whether ``path`` is a strict CLI output artifact owned by ``token``."""
    match = _OUTPUT_NAME.fullmatch(Path(path).name)
    return match is not None and match.group("token") == str(token)


def _scratch_name_match(name: str) -> re.Match[str] | None:
    return (
        _WAVE_NAME.match(name)
        or _PARAMS_NAME.match(name)
        or _OUTPUT_NAME.fullmatch(name)
    )


def sweep_orphan_temp_artifacts(
    temp_dir: str | Path | None = None,
    *,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    recycled_pid_max_age_seconds: float = RECYCLED_PID_MAX_AGE_SECONDS,
    protected_tokens: Iterable[str] = (),
    is_pid_alive: Callable[[int], bool] | None = None,
    now: float | None = None,
) -> SweepResult:
    """Delete scratch files left by processes that are no longer running.

    ``protected_tokens`` shields jobs this process started but whose subprocess
    has not been spawned yet -- their WAV does not exist, but their params file
    does, and deleting it would break the launch that is about to read it.
    """
    root = Path(temp_dir) if temp_dir is not None else scratch_root()
    if not root.is_dir():
        return SweepResult()
    alive = is_pid_alive if is_pid_alive is not None else pid_is_alive
    moment = now if now is not None else time.time()
    protected = {str(token) for token in protected_tokens}
    removed = 0
    freed = 0
    for path in _iter_scratch_artifacts(root):
            match = _scratch_name_match(path.name)
            if match is not None and match.group("token") in protected:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            owner = scratch_owner_pid(path.name)
            age = moment - stat.st_mtime
            if owner is not None:
                if alive(owner) and age < recycled_pid_max_age_seconds:
                    continue
            elif age < max_age_seconds:
                # No owner to check: only age can distinguish an abandoned file
                # from one a concurrent run is writing right now.
                continue
            try:
                path.unlink()
            except OSError:
                # Still locked (Windows keeps a handle until the writer exits);
                # the next sweep gets it.
                continue
            removed += 1
            freed += stat.st_size
    _remove_empty_job_dirs(root, protected)
    return SweepResult(removed_files=removed, freed_bytes=freed)


def legacy_scratch_root() -> Path:
    """The former system-TEMP location, used only for known legacy filenames.

    This is deliberately separate from :func:`scratch_root`: new work must
    never be placed in system TEMP, but a later launch may safely reclaim the
    old, tightly named WAV and JSON files after their owner has gone away.
    """

    import tempfile

    return Path(tempfile.gettempdir())


def sweep_legacy_temp_artifacts(
    *,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    recycled_pid_max_age_seconds: float = RECYCLED_PID_MAX_AGE_SECONDS,
    protected_tokens: Iterable[str] = (),
    is_pid_alive: Callable[[int], bool] | None = None,
    now: float | None = None,
) -> SweepResult:
    """Reclaim only old flat scratch files from system TEMP.

    No recursion is performed here.  It is a compatibility pass for the two
    historical filename shapes, not a general system-TEMP cleanup facility.
    """

    return _sweep_flat_scratch_artifacts(
        legacy_scratch_root(),
        max_age_seconds=max_age_seconds,
        recycled_pid_max_age_seconds=recycled_pid_max_age_seconds,
        protected_tokens=protected_tokens,
        is_pid_alive=is_pid_alive,
        now=now,
    )


def _sweep_flat_scratch_artifacts(
    root: Path,
    *,
    max_age_seconds: float,
    recycled_pid_max_age_seconds: float,
    protected_tokens: Iterable[str],
    is_pid_alive: Callable[[int], bool] | None,
    now: float | None,
) -> SweepResult:
    """The former flat-root implementation, intentionally non-recursive."""

    if not root.is_dir():
        return SweepResult()
    alive = is_pid_alive if is_pid_alive is not None else pid_is_alive
    moment = now if now is not None else time.time()
    protected = {str(token) for token in protected_tokens}
    removed = 0
    freed = 0
    for path in _iter_flat_scratch_artifacts(root):
        match = _scratch_name_match(path.name)
        if match is not None and match.group("token") in protected:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        owner = scratch_owner_pid(path.name)
        age = moment - stat.st_mtime
        if owner is not None:
            if alive(owner) and age < recycled_pid_max_age_seconds:
                continue
        elif age < max_age_seconds:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed += 1
        freed += stat.st_size
    return SweepResult(removed_files=removed, freed_bytes=freed)


def _iter_flat_scratch_artifacts(root: Path) -> list[Path]:
    paths: list[Path] = []
    for pattern in _SCRATCH_GLOBS:
        paths.extend(_iter_glob(root, pattern))
    paths.extend(
        path
        for path in _iter_glob(root, "subforge_whisper_output_*.*")
        if _OUTPUT_NAME.fullmatch(path.name)
    )
    return paths


def _iter_scratch_artifacts(root: Path) -> list[Path]:
    """Return direct legacy files plus files in application-owned job dirs."""

    paths = _iter_flat_scratch_artifacts(root)
    try:
        children = list(root.iterdir())
    except OSError:
        return paths
    for child in children:
        if (
            _JOB_DIRECTORY.fullmatch(child.name) is None
            or child.is_symlink()
            or not child.is_dir()
        ):
            continue
        paths.extend(_iter_flat_scratch_artifacts(child))
    return paths


def _remove_empty_job_dirs(root: Path, protected_tokens: set[str]) -> None:
    """Remove only empty, non-link directories created for finished jobs."""

    try:
        children = list(root.iterdir())
    except OSError:
        return
    for child in children:
        if (
            child.name in protected_tokens
            or _JOB_DIRECTORY.fullmatch(child.name) is None
            or child.is_symlink()
            or not child.is_dir()
        ):
            continue
        try:
            child.rmdir()
        except OSError:
            continue


#: 时间戳修复与 SRT 后处理写在**用户输出目录**里的中间文件。两者都是
#: 「写临时文件 → replace 覆盖原文件」，`finally` 只在进程还活着时删得掉；
#: 硬杀/断电会把它们永久留在用户的媒体目录里，而 `_SCRATCH_GLOBS` 只扫系统临时目录。
OUTPUT_RESIDUE_GLOBS = (
    "*.tmp_repair",
    "*.tmp_postprocess",
    "subforge-whisper-*.tmp_whisper",
)
_OUTPUT_PUBLISH_TEMP_NAME = re.compile(
    r"^subforge-whisper-[0-9a-fA-F]{32}\.tmp_whisper$"
)
_OUTPUT_LOCK_GLOB = "*.whisper.lock"

#: 只回收「明显不属于任何在跑的任务」的中间文件。名字里没有 PID 可查，只能按年龄
#: 判断；1 小时远长于一次后处理（读一遍 SRT、写一遍，秒级），也短到能在下一次转录
#: 时就把上一次崩溃的残留收掉。
OUTPUT_RESIDUE_MAX_AGE_SECONDS = 3600


def sweep_output_residue(
    directory: str | Path,
    *,
    max_age_seconds: float = OUTPUT_RESIDUE_MAX_AGE_SECONDS,
    recycled_pid_max_age_seconds: float = RECYCLED_PID_MAX_AGE_SECONDS,
    is_pid_alive: Callable[[int], bool] | None = None,
    now: float | None = None,
) -> SweepResult:
    """回收输出目录里过期中间文件和失去主人的 `.whisper.lock`。

    只扫这一层目录、只认本项目自己的三个后缀，不递归。锁里的 PID 仍存活时按
    ``recycled_pid_max_age_seconds`` 保护；损坏的旧锁没有所有者可核对，只按年龄回收。
    """
    root = Path(directory)
    if not root.is_dir():
        return SweepResult()
    moment = now if now is not None else time.time()
    alive = is_pid_alive if is_pid_alive is not None else pid_is_alive
    removed = 0
    freed = 0
    for pattern in OUTPUT_RESIDUE_GLOBS:
        for path in _iter_glob(root, pattern):
            if (
                pattern == "subforge-whisper-*.tmp_whisper"
                and _OUTPUT_PUBLISH_TEMP_NAME.fullmatch(path.name) is None
            ):
                continue
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if moment - stat.st_mtime < max_age_seconds:
                # 可能是同一目录里另一个正在跑的任务此刻正在写的中间文件。
                continue
            try:
                path.unlink()
            except OSError:
                continue
            removed += 1
            freed += stat.st_size
    for path in _iter_glob(root, _OUTPUT_LOCK_GLOB):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
            payload = json.loads(path.read_text(encoding="utf-8"))
            owner = int(payload["pid"])
            job_id = str(payload["job_id"])
            valid_owner = owner > 0 and bool(job_id)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            valid_owner = False
            owner = 0
            try:
                stat = path.stat()
            except OSError:
                continue
        age = moment - stat.st_mtime
        if valid_owner:
            if alive(owner) and age < recycled_pid_max_age_seconds:
                continue
        elif age < max_age_seconds:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed += 1
        freed += stat.st_size
    return SweepResult(removed_files=removed, freed_bytes=freed)


def _iter_glob(root: Path, pattern: str) -> list[Path]:
    try:
        return list(root.glob(pattern))
    except OSError:
        return []
