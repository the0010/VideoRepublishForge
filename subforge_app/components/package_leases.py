"""Cross-process read leases that keep immutable component packages in use."""

from __future__ import annotations

import hashlib
import os
import threading
import uuid
from pathlib import Path
from typing import Callable, Iterable

from subforge_app.local_data_paths import COMPONENT_STATE_DIR

from .file_locks import LockTimeout, ProcessFileLock, shared_lock


_ACTIVE_READERS: dict[str, int] = {}
_ACTIVE_READERS_LOCK = threading.RLock()


class PackageLease:
    """An acquired package read lease or exclusive maintenance lease."""

    def __init__(
        self,
        package_root: Path,
        owner_pid: int,
        locks: Iterable[ProcessFileLock],
        *,
        exclusive: bool,
        on_release: Callable[[], None] | None = None,
    ) -> None:
        self.package_root = package_root
        self.owner_pid = owner_pid
        self.exclusive = exclusive
        self._locks = tuple(locks)
        self._on_release = on_release
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._on_release is not None:
            self._on_release()
            return
        first_error: BaseException | None = None
        for lock in reversed(self._locks):
            try:
                lock.release()
            except BaseException as exc:  # release every lock even on OS errors
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self) -> PackageLease:
        if self._released:
            raise RuntimeError("Package lease has already been released")
        return self

    def __exit__(self, *_exc_info) -> None:
        self.release()


def _normalized_package_root(package_root: str | os.PathLike[str]) -> Path:
    return Path(os.path.normcase(os.path.abspath(os.fspath(Path(package_root).expanduser()))))


def _lease_names(package_root: Path) -> tuple[str, Path]:
    normalized = os.path.normcase(os.path.abspath(os.fspath(package_root)))
    key = hashlib.sha256(os.fsencode(normalized)).hexdigest()
    lease_dir = COMPONENT_STATE_DIR / "leases"
    return key, lease_dir


def _gate_lock(key: str, lease_dir: Path) -> ProcessFileLock:
    return shared_lock(
        f"package-lease-gate:{key}", lease_dir / f"{key}.gate.lock"
    )


def _reader_lock(key: str, path: Path) -> ProcessFileLock:
    # Keep these objects out of file_locks' process registry. Reader paths are
    # unique per lease and removed on release, so caching them would grow forever.
    return ProcessFileLock(path)


def _release_reader_lease(
    key: str,
    lease_dir: Path,
    lease_path: Path,
    reader: ProcessFileLock,
) -> None:
    gate = _gate_lock(key, lease_dir)
    gate.acquire()
    try:
        try:
            reader.release()
        finally:
            with _ACTIVE_READERS_LOCK:
                active = _ACTIVE_READERS.get(key, 0)
                if active <= 1:
                    _ACTIVE_READERS.pop(key, None)
                else:
                    _ACTIVE_READERS[key] = active - 1
            try:
                lease_path.unlink(missing_ok=True)
            except OSError:
                # A stale, unlocked lease file is harmless and maintenance can
                # probe it on its next pass.
                pass
    finally:
        gate.release()


def _release_exclusive_lease(
    gate: ProcessFileLock,
    reader_locks: Iterable[tuple[Path, ProcessFileLock]],
) -> None:
    first_error: BaseException | None = None
    try:
        for path, lock in reversed(tuple(reader_locks)):
            try:
                lock.release()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        gate.release()
    if first_error is not None:
        raise first_error


def acquire_package_lease(
    package_root: str | os.PathLike[str], *, owner_pid: int | None = None
) -> PackageLease:
    """Acquire a process-shared read lease for an immutable package directory.

    Each reader owns a distinct OS-locked file. Registration is serialized by a
    short cross-process gate, which lets maintenance safely detect all current
    readers before it starts deletion while still allowing readers to coexist.
    """

    root = _normalized_package_root(package_root)
    process_id = os.getpid() if owner_pid is None else owner_pid
    if type(process_id) is not int or process_id <= 0:
        raise ValueError("owner_pid must be a positive integer")
    if not root.is_dir():
        raise FileNotFoundError(f"Package directory does not exist: {root}")
    key, lease_dir = _lease_names(root)
    gate = _gate_lock(key, lease_dir)
    gate.acquire()
    reader: ProcessFileLock | None = None
    lease_path: Path | None = None
    counted = False
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"Package directory disappeared: {root}")
        lease_path = lease_dir / (
            f"{key}.{process_id}.{threading.get_ident()}.{uuid.uuid4().hex}.reader.lock"
        )
        reader = _reader_lock(key, lease_path)
        reader.acquire(timeout=0.0)
        with _ACTIVE_READERS_LOCK:
            _ACTIVE_READERS[key] = _ACTIVE_READERS.get(key, 0) + 1
        counted = True
    except BaseException:
        if reader is not None and getattr(reader, "_depth", 0):
            reader.release()
        if counted:
            with _ACTIVE_READERS_LOCK:
                active = _ACTIVE_READERS.get(key, 0)
                if active <= 1:
                    _ACTIVE_READERS.pop(key, None)
                else:
                    _ACTIVE_READERS[key] = active - 1
        if lease_path is not None:
            try:
                lease_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        gate.release()
    assert reader is not None and lease_path is not None
    return PackageLease(
        root,
        process_id,
        (reader,),
        exclusive=False,
        on_release=lambda: _release_reader_lease(key, lease_dir, lease_path, reader),
    )


def try_acquire_exclusive_package_lease(
    package_root: str | os.PathLike[str], *, timeout_seconds: float = 0.0
) -> PackageLease | None:
    """Acquire an exclusive maintenance lease, or return ``None`` if in use."""

    root = _normalized_package_root(package_root)
    if not root.is_dir():
        return None
    key, lease_dir = _lease_names(root)
    gate = _gate_lock(key, lease_dir)
    try:
        gate.acquire(timeout=max(0.0, float(timeout_seconds)))
    except LockTimeout:
        return None
    held: list[tuple[Path, ProcessFileLock]] = []
    try:
        if not root.is_dir():
            gate.release()
            return None
        with _ACTIVE_READERS_LOCK:
            if _ACTIVE_READERS.get(key, 0):
                gate.release()
                return None
        lease_dir.mkdir(parents=True, exist_ok=True)
        readers = sorted(lease_dir.glob(f"{key}.*.reader.lock"), key=lambda item: item.name)
        for path in readers:
            lock = _reader_lock(key, path)
            try:
                lock.acquire(timeout=0.0)
            except LockTimeout:
                for stale_path, acquired in reversed(held):
                    acquired.release()
                    try:
                        stale_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                gate.release()
                return None
            held.append((path, lock))
        return PackageLease(
            root,
            os.getpid(),
            (gate, *(lock for _path, lock in held)),
            exclusive=True,
            on_release=lambda: _release_exclusive_lease(gate, held),
        )
    except BaseException:
        for stale_path, acquired in reversed(held):
            acquired.release()
            try:
                stale_path.unlink(missing_ok=True)
            except OSError:
                pass
        if getattr(gate, "_depth", 0):
            gate.release()
        raise


__all__ = (
    "PackageLease",
    "acquire_package_lease",
    "try_acquire_exclusive_package_lease",
)
