"""Ownership-checked cleanup for old speech worker task directories."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from pathlib import Path

from subforge_app.local_data_paths import SPEECH_TEMP_DIR
from whisper_transcribe.temp_cleanup import pid_is_alive as _pid_is_alive


_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_OWNER_MARKER = "speech-worker-owner.json"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DEFAULT_RETENTION_SECONDS = 24 * 60 * 60


def _is_link_or_reparse(path: Path) -> tuple[bool, os.stat_result | None]:
    try:
        info = path.lstat()
    except OSError:
        return True, None
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & _REPARSE_POINT), info


def _read_owner_marker(path: Path) -> dict | None:
    is_link, info = _is_link_or_reparse(path)
    if is_link or info is None or not stat.S_ISREG(info.st_mode):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _remove_tree_without_following_links(path: Path) -> bool:
    is_link, info = _is_link_or_reparse(path)
    if is_link or info is None or not stat.S_ISDIR(info.st_mode):
        return False
    try:
        with os.scandir(path) as iterator:
            entries = list(iterator)
    except OSError:
        return False
    for entry in entries:
        child = path / entry.name
        child_is_link, child_info = _is_link_or_reparse(child)
        if child_is_link or child_info is None:
            # Leave links and junctions untouched; never walk out of this task.
            continue
        if stat.S_ISDIR(child_info.st_mode):
            if _remove_tree_without_following_links(child):
                try:
                    child.rmdir()
                except OSError:
                    pass
        elif stat.S_ISREG(child_info.st_mode):
            try:
                child.unlink()
            except OSError:
                pass
    try:
        path.rmdir()
        return True
    except OSError:
        return False


def sweep_orphan_speech_tasks(
    root: str | os.PathLike[str] = SPEECH_TEMP_DIR,
    *,
    protected_job_ids: tuple[str, ...] | list[str] | set[str] = (),
    retention_seconds: float = _DEFAULT_RETENTION_SECONDS,
    now: float | None = None,
    is_pid_alive=None,
) -> tuple[str, ...]:
    """Remove only expired task directories with a valid, dead-owner marker.

    The scan is limited to direct 32-hex children of the speech temp root. It
    never follows links or Windows reparse points, and it leaves unrecognized,
    young, active, or malformed task files alone.
    """

    if isinstance(retention_seconds, bool) or not isinstance(retention_seconds, (int, float)):
        return ()
    retention = float(retention_seconds)
    if not math.isfinite(retention) or retention < 0:
        return ()
    current_time = time.time() if now is None else float(now)
    if not math.isfinite(current_time):
        return ()
    if is_pid_alive is None:
        is_pid_alive = _pid_is_alive
    protected = set(protected_job_ids)

    root_path = Path(root).absolute()
    root_is_link, root_info = _is_link_or_reparse(root_path)
    if root_is_link or root_info is None or not stat.S_ISDIR(root_info.st_mode):
        return ()
    try:
        if os.path.normcase(str(root_path.resolve(strict=True))) != os.path.normcase(
            str(root_path)
        ):
            return ()
    except (OSError, RuntimeError):
        return ()

    removed: list[str] = []
    try:
        with os.scandir(root_path) as iterator:
            entries = list(iterator)
    except OSError:
        return ()

    for entry in entries:
        job_id = entry.name
        if not _JOB_ID_RE.fullmatch(job_id) or job_id in protected:
            continue
        task_dir = root_path / job_id
        is_link, task_info = _is_link_or_reparse(task_dir)
        if is_link or task_info is None or not stat.S_ISDIR(task_info.st_mode):
            continue
        marker = _read_owner_marker(task_dir / _OWNER_MARKER)
        if marker is None:
            continue
        pid = marker.get("pid")
        created_at = marker.get("created_at")
        if (
            marker.get("job_id") != job_id
            or ("token" in marker and marker.get("token") != job_id)
            or type(pid) is not int
            or pid <= 0
            or isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or not math.isfinite(float(created_at))
        ):
            continue
        age = current_time - float(created_at)
        if age < retention:
            continue
        try:
            if is_pid_alive(pid):
                continue
        except Exception:
            continue
        if _remove_tree_without_following_links(task_dir):
            removed.append(str(task_dir))
    return tuple(removed)


__all__ = ("sweep_orphan_speech_tasks",)
