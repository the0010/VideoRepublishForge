"""Offline bootstrap of dictionary resources bundled with LinguaForge."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Tuple


_DICTIONARY_FILES = ("en_US.aff", "en_US.dic")
_locks_guard = threading.Lock()
_target_locks: Dict[str, threading.Lock] = {}


class BuiltinDictionaryBootstrapError(RuntimeError):
    """The bundled en_US pair could not be validated or installed."""

    def __init__(self, message: str, *, source_dir: Path, target_dir: Path):
        super().__init__(message)
        self.source_dir = source_dir
        self.target_dir = target_dir


@dataclass(frozen=True)
class BuiltinDictionaryBootstrapResult:
    """Outcome of ensuring the runtime en_US dictionary pair."""

    status: str
    source_dir: Path
    target_dir: Path
    copied_files: Tuple[Path, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.copied_files)


def _target_lock(target_dir: Path) -> threading.Lock:
    try:
        key = str(target_dir.resolve()).casefold()
    except OSError:
        key = str(target_dir.absolute()).casefold()
    with _locks_guard:
        return _target_locks.setdefault(key, threading.Lock())


def _validate_source_pair(source_dir: Path, target_dir: Path) -> Dict[str, Path]:
    sources: Dict[str, Path] = {}
    for name in _DICTIONARY_FILES:
        path = source_dir / name
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                raise OSError("file is missing or empty")
            with path.open("rb") as stream:
                if not stream.read(1):
                    raise OSError("file is empty")
        except OSError as exc:
            raise BuiltinDictionaryBootstrapError(
                f"内置词典源文件不可用: {path} ({exc})",
                source_dir=source_dir,
                target_dir=target_dir,
            ) from exc
        sources[name] = path
    return sources


def _copy_to_synced_temp(source: Path, target_dir: Path) -> Path:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{source.name}.", suffix=".tmp", dir=target_dir
    )
    temporary = Path(temporary_name)
    try:
        # fdopen 一旦成功就接管了 fd 的所有权，之后**只能**由文件对象关闭它。
        # 出错时再 os.close(descriptor) 是二次关闭：多线程下该 fd 号可能已被别的
        # 线程新开的文件或 socket 复用，会静默关掉无关对象。
        destination = os.fdopen(descriptor, "wb")
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise
    try:
        with destination, source.open("rb") as origin:
            shutil.copyfileobj(origin, destination)
            destination.flush()
            os.fsync(destination.fileno())
        if temporary.stat().st_size <= 0:
            raise OSError("copied file is empty")
        return temporary
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def ensure_builtin_en_us(
    source_dir: Path, target_dir: Path
) -> BuiltinDictionaryBootstrapResult:
    """Ensure the bundled en_US pair is present in the runtime directory.

    This operation never uses the network. Existing complete pairs are user-owned and
    are left byte-for-byte unchanged. A partial pair is repaired by adding only its
    missing member after both bundled source files have been validated.
    """

    source_dir = Path(source_dir)
    target_dir = Path(target_dir)
    targets = {name: target_dir / name for name in _DICTIONARY_FILES}

    with _target_lock(target_dir):
        try:
            existing = {name: path.is_file() for name, path in targets.items()}
            invalid = [
                path
                for name, path in targets.items()
                if path.exists() and not existing[name]
            ]
        except OSError as exc:
            raise BuiltinDictionaryBootstrapError(
                f"无法检查运行时词典目录: {target_dir} ({exc})",
                source_dir=source_dir,
                target_dir=target_dir,
            ) from exc

        if invalid:
            raise BuiltinDictionaryBootstrapError(
                f"运行时词典目标不是普通文件: {invalid[0]}",
                source_dir=source_dir,
                target_dir=target_dir,
            )
        if all(existing.values()):
            return BuiltinDictionaryBootstrapResult(
                "already_present", source_dir, target_dir
            )

        sources = _validate_source_pair(source_dir, target_dir)
        missing = [name for name in _DICTIONARY_FILES if not existing[name]]
        temporary_files: Dict[str, Path] = {}
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            for name in missing:
                temporary_files[name] = _copy_to_synced_temp(
                    sources[name], target_dir
                )

            # Publish .aff first. Discovery only starts from .dic files, so a fresh
            # install is not visible as a candidate until the complete pair exists.
            for name in missing:
                os.replace(temporary_files[name], targets[name])
                temporary_files.pop(name)
        except BuiltinDictionaryBootstrapError:
            raise
        except (OSError, shutil.Error) as exc:
            raise BuiltinDictionaryBootstrapError(
                f"内置词典导入失败: {target_dir} ({exc})",
                source_dir=source_dir,
                target_dir=target_dir,
            ) from exc
        finally:
            for temporary in temporary_files.values():
                temporary.unlink(missing_ok=True)

        status = "imported" if len(missing) == 2 else "repaired"
        return BuiltinDictionaryBootstrapResult(
            status,
            source_dir,
            target_dir,
            tuple(targets[name] for name in missing),
        )
