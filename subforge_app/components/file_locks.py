"""Cross-process advisory locks with cancellable acquisition.

组件层有两处必须跨进程互斥：内容寻址的下载目标（同一个 ``.part`` 只能有一个写者），
以及一个组件的发布区（目标发布 → 指针替换 → 健康检查回滚 → prune 必须是一个临界区）。
两处过去各写各的：下载侧有 OS 级锁但等待不可取消，发布侧只有进程内 ``RLock``。

这里把它们统一成同一把锁：可重入的线程锁 + 同名文件上的 OS 锁，并且**两个平台都用
轮询**获取。Windows 本来就没有「阻塞等待字节区间锁、同时还能看一眼取消标志」的接口；
POSIX 的阻塞 ``flock`` 则根本无法中断。轮询是唯一能让等待方在取消后 100 ms 量级内
退出的实现（见调查报告 N-18）。
"""

from __future__ import annotations

import errno
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


#: 等待锁时的轮询间隔，同时是取消被观察到的上界。N-18 的验收要求取消在 100 ms
#: 量级生效，因此不要为了省 CPU 把它调到 100 ms 以上。
POLL_INTERVAL = 0.02

#: 「锁被别人持有」在各平台上的 errno。其余 OSError 是真错误，必须原样抛出。
_CONTENDED_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EAGAIN,
        errno.EDEADLK,
        errno.EWOULDBLOCK,
    }
)


class LockCancelled(Exception):
    """Waiting for a cross-process lock was cancelled before it was acquired."""


class LockTimeout(Exception):
    """A cross-process lock could not be acquired within the allotted time."""


def _os_lock(stream: Any) -> None:
    stream.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(stream: Any) -> None:
    stream.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class ProcessFileLock:
    """Reentrant thread lock backed by an OS lock shared with other processes."""

    def __init__(self, lock_path: str | os.PathLike[str]) -> None:
        self._thread_lock = threading.RLock()
        self._lock_path = Path(lock_path)
        self._depth = 0
        self._stream: Any | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    def __enter__(self) -> ProcessFileLock:
        self.acquire()
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.release()

    def acquire(
        self,
        *,
        cancellation_token: Any | None = None,
        timeout: float | None = None,
        poll_interval: float = POLL_INTERVAL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Take the lock, optionally giving up on cancellation or a deadline.

        ``cancellation_token`` only has to expose ``is_cancelled``; a cancelled
        wait raises :class:`LockCancelled` and an expired one :class:`LockTimeout`.
        Neither leaves the lock partially held.
        """

        deadline = None if timeout is None else clock() + max(0.0, float(timeout))
        wait = max(0.0, float(poll_interval))
        self._acquire_thread_lock(cancellation_token, deadline, wait, sleep, clock)
        try:
            if self._depth == 0:
                stream = self._open_lock_file()
                try:
                    self._lock_stream(
                        stream, cancellation_token, deadline, wait, sleep, clock
                    )
                except BaseException:
                    stream.close()
                    raise
                self._stream = stream
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        try:
            self._depth -= 1
            if self._depth == 0:
                assert self._stream is not None
                stream = self._stream
                try:
                    _os_unlock(stream)
                finally:
                    stream.close()
                    self._stream = None
        finally:
            self._thread_lock.release()

    def _open_lock_file(self) -> Any:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        stream = self._lock_path.open("a+b")
        try:
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
        except BaseException:
            stream.close()
            raise
        return stream

    def _acquire_thread_lock(
        self,
        cancellation_token: Any | None,
        deadline: float | None,
        poll_interval: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        if cancellation_token is None and deadline is None:
            self._thread_lock.acquire()
            return
        while True:
            _raise_if_cancelled(cancellation_token)
            if self._thread_lock.acquire(blocking=False):
                return
            _raise_if_expired(deadline, clock)
            sleep(poll_interval)

    def _lock_stream(
        self,
        stream: Any,
        cancellation_token: Any | None,
        deadline: float | None,
        poll_interval: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        while True:
            _raise_if_cancelled(cancellation_token)
            try:
                _os_lock(stream)
                return
            except OSError as exc:
                if exc.errno not in _CONTENDED_ERRNOS:
                    raise
            _raise_if_expired(deadline, clock)
            sleep(poll_interval)


def _raise_if_cancelled(cancellation_token: Any | None) -> None:
    if cancellation_token is not None and cancellation_token.is_cancelled:
        raise LockCancelled("Cancelled while waiting for a cross-process lock")


def _raise_if_expired(deadline: float | None, clock: Callable[[], float]) -> None:
    if deadline is not None and clock() >= deadline:
        raise LockTimeout("Timed out while waiting for a cross-process lock")


_LOCKS: dict[str, ProcessFileLock] = {}
_LOCKS_GUARD = threading.Lock()


def shared_lock(
    key: str,
    lock_path: str | os.PathLike[str],
    *,
    factory: Callable[[Path], ProcessFileLock] = ProcessFileLock,
) -> ProcessFileLock:
    """Return the one process-wide lock object for *key*, creating it once.

    Sharing the object is what makes the lock reentrant and thread-exclusive
    inside this process; the file underneath it does the cross-process half.
    """

    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = factory(Path(lock_path))
            _LOCKS[key] = lock
        return lock
