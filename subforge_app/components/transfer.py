"""Resumable, integrity-checked component downloads."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .file_locks import LockCancelled, LockTimeout, ProcessFileLock, shared_lock


ProgressCallback = Callable[[int, int | None], None]
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_DEFAULT_SLEEP = time.sleep


class DownloadError(Exception):
    """A component could not be downloaded safely."""


class DownloadCancelled(DownloadError):
    """The caller cancelled a download; resumable files are retained."""


class HashMismatchError(DownloadError):
    """The downloaded bytes did not match the required SHA-256 digest."""


class SizeMismatchError(DownloadError):
    """The downloaded bytes did not match the candidate's declared size."""


class CancellationToken:
    """Thread-safe cooperative cancellation token."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise DownloadCancelled("Download cancelled")

    def wait(self, delay: float) -> bool:
        """Wait up to *delay* seconds, returning whether cancellation occurred."""

        return self._event.wait(delay)


class _TargetLock(ProcessFileLock):
    """The artifact lock, speaking the downloader's cancellation vocabulary.

    等待锁的时间可能长达另一个进程整段下载。调用方（服务层）看到的必须是一个
    普通的「已取消」，而不是锁模块的内部异常，否则一次取消会被渲染成安装失败。
    """

    def acquire(self, **options: Any) -> None:
        try:
            super().acquire(**options)
        except LockCancelled as exc:
            raise DownloadCancelled(
                "Cancelled while waiting for the artifact lock"
            ) from exc
        except LockTimeout as exc:
            raise DownloadError(
                "Timed out while waiting for the artifact lock"
            ) from exc


def target_lock(destination: str | os.PathLike[str]) -> _TargetLock:
    """Return the process-wide and cross-process lock for one target.

    内容寻址的下载目标会在并发操作之间共享 ``.part``，同一目标必须串行处理。
    """

    key = os.path.normcase(os.path.abspath(os.fspath(destination)))
    lock_root = Path(destination).parent / ".locks"
    lock_path = lock_root / f"{hashlib.sha256(key.encode()).hexdigest()}.lock"
    lock = shared_lock(f"artifact:{key}", lock_path, factory=_TargetLock)
    assert isinstance(lock, _TargetLock)
    return lock


@contextmanager
def acquire_target_lock(
    destination: str | os.PathLike[str],
    *,
    cancellation_token: CancellationToken | None = None,
    timeout: float | None = None,
) -> Iterator[_TargetLock]:
    """Hold one target's artifact lock, giving up on cancellation or timeout."""

    lock = target_lock(destination)
    lock.acquire(cancellation_token=cancellation_token, timeout=timeout)
    try:
        yield lock
    finally:
        lock.release()


class _RetryableDownloadError(DownloadError):
    pass


class _PoisonedPartialError(_RetryableDownloadError):
    """The bytes already on disk cannot be trusted, so the ``.part`` must go.

    Retaining it is what turned a one-off server anomaly into a permanent
    failure: an over-long ``.part`` makes the next attempt ask for a range that
    starts past the end of the artifact, every well-behaved server answers 416,
    and the cached metadata still matches url/sha256/size so the entry-side
    self-heal never fires either. There is no cleanup entry point in the UI, so
    the component simply could not be installed again.
    """


def _is_disk_full(error: OSError) -> bool:
    return error.errno == errno.ENOSPC or getattr(error, "winerror", None) == 112


def _header(response: Any, name: str) -> str | None:
    headers = response.headers
    value = headers.get(name)
    if value is not None:
        return str(value)
    lower_name = name.lower()
    for key, candidate in headers.items():
        if str(key).lower() == lower_name:
            return str(candidate)
    return None


def _parse_nonnegative_int(value: str | None, header_name: str) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise DownloadError(f"Invalid {header_name}: {value!r}") from exc
    if parsed < 0:
        raise DownloadError(f"Invalid {header_name}: {value!r}")
    return parsed


def _retry_after_seconds(
    value: str | None, now: float, max_wait: float
) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return min(int(value), max_wait)
    if not math.isfinite(now):
        return None
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None or retry_at.utcoffset() is None:
            return None
        seconds = retry_at.timestamp() - now
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not math.isfinite(seconds):
        return None
    return min(max(0.0, seconds), max_wait)


def _cancellation_aware_wait(
    token: CancellationToken,
    delay: float,
    fallback_sleep: Callable[[float], None],
) -> None:
    """Sleep without hiding cancellation behind a full retry delay.

    The production default uses ``Event.wait`` so ``cancel()`` wakes it
    immediately. Explicitly injected sleepers remain a single observable call
    for deterministic tests, with cancellation checked on both sides.
    """

    token.raise_if_cancelled()
    if delay > 0:
        if fallback_sleep is _DEFAULT_SLEEP:
            if token.wait(delay):
                token.raise_if_cancelled()
        else:
            fallback_sleep(delay)
    token.raise_if_cancelled()


def _close_response(response: Any | None) -> None:
    if response is None:
        return
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            # Closing is best-effort and must not hide the download outcome.
            pass


def _load_meta(meta_path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_meta(meta_path: Path, value: dict[str, Any]) -> None:
    temporary = meta_path.with_name(f"{meta_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=True, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary, meta_path)
    finally:
        temporary.unlink(missing_ok=True)


def _discard_partial(part_path: Path, meta_path: Path) -> None:
    part_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def _sha256(path: Path, chunk_size: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(
    url: str,
    destination: str | os.PathLike[str],
    expected_sha256: str,
    *,
    expected_size: int | None = None,
    session: Any | None = None,
    cancellation_token: CancellationToken | None = None,
    progress: ProgressCallback | None = None,
    retries: int = 2,
    retry_delay: float = 0.1,
    max_retry_delay: float = 30.0,
    chunk_size: int = 64 * 1024,
    timeout: tuple[float, float] = (10.0, 60.0),
    sleep: Callable[[float], None] = _DEFAULT_SLEEP,
    clock: Callable[[], float] = time.time,
) -> Path:
    """Download *url* atomically, resuming a compatible ``.part`` file.

    ``expected_sha256`` is mandatory. When supplied, ``expected_size`` is checked
    independently of HTTP metadata. Cancellation and transport failures retain
    the partial file and its metadata; invalid content is discarded.
    """

    parsed_url = urlsplit(url)
    if parsed_url.scheme.lower() != "https" or not parsed_url.netloc:
        raise ValueError("Only absolute HTTPS URLs are supported")
    expected_sha256 = expected_sha256.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a 64-character hexadecimal digest")
    if expected_size is not None and (
        type(expected_size) is not int or expected_size <= 0
    ):
        raise ValueError("expected_size must be a positive integer")
    if retries < 0:
        raise ValueError("retries must not be negative")
    if (
        not math.isfinite(retry_delay)
        or not math.isfinite(max_retry_delay)
        or retry_delay < 0
        or max_retry_delay < 0
    ):
        raise ValueError("retry delays must be finite and non-negative")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    part_path = target.with_name(f"{target.name}.part")
    meta_path = target.with_name(f"{target.name}.part.meta")
    token = cancellation_token or CancellationToken()

    # 同一内容寻址目标只允许一个下载在跑，避免并发交错写同一 `.part`。
    # 等待期间必须能被取消：持锁方可能是另一个进程的整段下载（N-18）。
    with acquire_target_lock(target, cancellation_token=token):
        if target.is_file():
            target_size = target.stat().st_size
            if (expected_size is None or target_size == expected_size) and _sha256(
                target, chunk_size
            ) == expected_sha256:
                if progress is not None:
                    progress(target_size, expected_size or target_size)
                return target
            target.unlink(missing_ok=True)

        meta = (
            _load_meta(meta_path)
            if part_path.is_file() and meta_path.is_file()
            else None
        )
        if (
            meta is None
            or meta.get("expected_sha256") != expected_sha256
            or meta.get("expected_size") != expected_size
        ):
            _discard_partial(part_path, meta_path)
            meta = None

        owns_session = session is None
        http = session or requests.Session()
        last_error: BaseException | None = None
        try:
            for attempt in range(retries + 1):
                token.raise_if_cancelled()
                retry_after: float | None = None
                offset = part_path.stat().st_size if part_path.is_file() else 0
                # 自愈兜底：已经比制品本身还长的 `.part` 永远不可能续传成功，
                # 它只会让每一次尝试都带着一个越界偏移再问一次并收到 416。
                # 这条也负责收拾旧版本留在盘上的毒化缓存。
                ceiling = expected_size
                if ceiling is None:
                    declared_total = (meta or {}).get("total_size")
                    ceiling = (
                        declared_total if isinstance(declared_total, int) else None
                    )
                if ceiling is not None and offset > ceiling:
                    _discard_partial(part_path, meta_path)
                    meta = None
                    offset = 0
                headers = {"Accept-Encoding": "identity"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                    validator = None
                    if (meta or {}).get("url") == url:
                        validator = (meta or {}).get("etag") or (meta or {}).get(
                            "last_modified"
                        )
                    if validator:
                        headers["If-Range"] = str(validator)

                response = None
                try:
                    response = http.get(
                        url,
                        headers=headers,
                        stream=True,
                        timeout=timeout,
                        allow_redirects=True,
                    )
                    token.raise_if_cancelled()
                    status = int(response.status_code)
                    if status == 416 and offset:
                        # 服务器说这个续传偏移不存在：盘上的 `.part` 不可能是这个
                        # 制品的前缀。丢掉它并从头重来，而不是把同一个偏移再问一遍。
                        raise _PoisonedPartialError(
                            "Server rejected the resumed range with HTTP 416"
                        )
                    if status in _RETRYABLE_STATUS_CODES:
                        retry_after = _retry_after_seconds(
                            _header(response, "Retry-After"),
                            clock(),
                            max_retry_delay,
                        )
                        raise _RetryableDownloadError(f"Server returned HTTP {status}")
                    if status < 200 or status >= 300:
                        raise DownloadError(f"Server returned HTTP {status}")
                    redirect_chain = [
                        getattr(item, "url", "")
                        for item in getattr(response, "history", ())
                    ]
                    response_url = getattr(response, "url", url)
                    redirect_chain.append(response_url)
                    if any(
                        urlsplit(item).scheme.lower() != "https"
                        or not urlsplit(item).netloc
                        for item in redirect_chain
                    ):
                        raise DownloadError(
                            "HTTPS download was redirected to a non-HTTPS URL"
                        )
                    content_encoding = _header(response, "Content-Encoding")
                    if content_encoding and content_encoding.lower() != "identity":
                        raise DownloadError(
                            "Encoded responses cannot be integrity-checked as wire bytes"
                        )

                    content_length = _parse_nonnegative_int(
                        _header(response, "Content-Length"), "Content-Length"
                    )
                    response_size: int | None = content_length
                    total_size: int | None
                    append = False

                    if status == 206:
                        match = _CONTENT_RANGE_RE.fullmatch(
                            (_header(response, "Content-Range") or "").strip()
                        )
                        if match is None:
                            raise DownloadError(
                                "Missing or invalid Content-Range for partial response"
                            )
                        start, end = int(match.group(1)), int(match.group(2))
                        total_size = (
                            None if match.group(3) == "*" else int(match.group(3))
                        )
                        if start != offset or end < start:
                            raise DownloadError(
                                "Content-Range does not match the requested offset"
                            )
                        range_size = end - start + 1
                        if content_length is not None and content_length != range_size:
                            raise DownloadError(
                                "Content-Length conflicts with Content-Range"
                            )
                        if total_size is not None and (
                            end >= total_size or total_size < offset
                        ):
                            raise DownloadError("Invalid total size in Content-Range")
                        response_size = range_size
                        append = offset > 0
                    elif status == 200:
                        # Servers may legally ignore Range; restart rather than append duplicate bytes.
                        if offset:
                            part_path.unlink(missing_ok=True)
                            offset = 0
                        total_size = content_length
                    else:
                        raise DownloadError(
                            f"Unsupported successful HTTP status {status}"
                        )

                    if total_size is not None and expected_size is not None:
                        if total_size != expected_size:
                            _discard_partial(part_path, meta_path)
                            raise SizeMismatchError(
                                "Server-reported size does not match the expected size"
                            )
                    progress_total = (
                        expected_size if expected_size is not None else total_size
                    )

                    current_meta = {
                        "url": url,
                        "expected_sha256": expected_sha256,
                        "expected_size": expected_size,
                        "etag": _header(response, "ETag"),
                        "last_modified": _header(response, "Last-Modified"),
                        "total_size": total_size,
                    }
                    _write_meta(meta_path, current_meta)
                    meta = current_meta
                    downloaded = offset
                    if progress is not None:
                        progress(downloaded, progress_total)

                    response_bytes = 0
                    token.raise_if_cancelled()
                    with part_path.open("ab" if append else "wb") as output:
                        for chunk in response.iter_content(chunk_size=chunk_size):
                            token.raise_if_cancelled()
                            if not chunk:
                                continue
                            output.write(chunk)
                            response_bytes += len(chunk)
                            downloaded += len(chunk)
                            if (
                                response_size is not None
                                and response_bytes > response_size
                            ):
                                raise _PoisonedPartialError(
                                    "Response body exceeds its declared length"
                                )
                            if total_size is not None and downloaded > total_size:
                                raise _PoisonedPartialError(
                                    "Download exceeds its declared total size"
                                )
                            if expected_size is not None and downloaded > expected_size:
                                raise SizeMismatchError(
                                    "Downloaded file exceeds the expected size"
                                )
                            if progress is not None:
                                progress(downloaded, progress_total)
                            token.raise_if_cancelled()

                    token.raise_if_cancelled()
                    if response_size is not None and response_bytes != response_size:
                        raise _RetryableDownloadError(
                            "Response body is shorter than Content-Length"
                        )
                    if total_size is not None and downloaded != total_size:
                        raise _RetryableDownloadError(
                            "Download is shorter than the declared total size"
                        )
                    if expected_size is not None and downloaded != expected_size:
                        _discard_partial(part_path, meta_path)
                        raise SizeMismatchError(
                            "Downloaded file does not match the expected size"
                        )
                    token.raise_if_cancelled()
                    if _sha256(part_path, chunk_size) != expected_sha256:
                        _discard_partial(part_path, meta_path)
                        raise HashMismatchError(
                            "Downloaded file failed SHA-256 verification"
                        )
                    token.raise_if_cancelled()

                    os.replace(part_path, target)
                    meta_path.unlink(missing_ok=True)
                    return target
                except DownloadCancelled:
                    raise
                except HashMismatchError:
                    raise
                except SizeMismatchError:
                    _discard_partial(part_path, meta_path)
                    raise
                except OSError as exc:
                    if _is_disk_full(exc):
                        raise DownloadError(
                            f"Disk is full while writing component download: {exc}"
                        ) from exc
                    last_error = exc
                    if attempt >= retries:
                        raise DownloadError(
                            f"Download failed after {attempt + 1} attempt(s): {exc}"
                        ) from exc
                    _close_response(response)
                    response = None
                    delay = min(retry_delay * (2**attempt), max_retry_delay)
                    _cancellation_aware_wait(token, delay, sleep)
                except (
                    requests.RequestException,
                    _RetryableDownloadError,
                ) as exc:
                    if isinstance(exc, _PoisonedPartialError):
                        # 必须在这里丢弃：`with part_path.open(...)` 已经退出，句柄关了，
                        # Windows 上才删得掉；而留着它就是永久 416 的那颗种子。
                        _discard_partial(part_path, meta_path)
                        meta = None
                    last_error = exc
                    if attempt >= retries:
                        raise DownloadError(
                            f"Download failed after {attempt + 1} attempt(s): {exc}"
                        ) from exc
                    _close_response(response)
                    response = None
                    delay = min(retry_delay * (2**attempt), max_retry_delay)
                    if retry_after is not None:
                        delay = max(delay, retry_after)
                    delay = min(delay, max_retry_delay)
                    _cancellation_aware_wait(token, delay, sleep)
                finally:
                    _close_response(response)
        finally:
            if owns_session:
                http.close()

        raise DownloadError("Download failed") from last_error
