from __future__ import annotations

import hashlib
import errno
import json
import multiprocessing
import threading
import time
from pathlib import Path

import pytest
import requests

from subforge_app.components import transfer as transfer_module
from subforge_app.components.transfer import (
    CancellationToken,
    DownloadCancelled,
    DownloadError,
    HashMismatchError,
    SizeMismatchError,
    download_file,
    target_lock,
)


class FakeResponse:
    def __init__(
        self, status_code, chunks, headers=None, url="https://example.test/file"
    ):
        self.status_code = status_code
        self._chunks = chunks
        self.headers = headers or {}
        self.url = url
        self.closed = False

    def iter_content(self, chunk_size):
        yield from self._chunks

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hold_target_lock(target, acquired, release):
    with target_lock(target):
        acquired.set()
        release.wait(5)


def test_download_streams_and_reports_progress(tmp_path):
    body = b"component-data"
    session = FakeSession(
        FakeResponse(200, [b"component-", b"data"], {"Content-Length": str(len(body))})
    )
    events = []

    target = download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        progress=lambda current, total: events.append((current, total)),
        retries=0,
    )

    assert target.read_bytes() == body
    assert events == [(0, len(body)), (10, len(body)), (14, len(body))]
    assert session.calls[0][1]["stream"] is True
    assert session.calls[0][1]["headers"]["Accept-Encoding"] == "identity"


def test_cancelled_download_resumes_with_range_and_if_range(tmp_path):
    body = b"abcdef"
    target = tmp_path / "component.bin"
    token = CancellationToken()
    first_session = FakeSession(
        FakeResponse(
            200,
            [b"abc", b"def"],
            {"Content-Length": "6", "ETag": '"revision-1"'},
        )
    )

    def cancel_after_first_chunk(current, total):
        if current == 3:
            token.cancel()

    with pytest.raises(DownloadCancelled):
        download_file(
            "https://example.test/file",
            target,
            digest(body),
            session=first_session,
            cancellation_token=token,
            progress=cancel_after_first_chunk,
            retries=0,
        )

    assert (tmp_path / "component.bin.part").read_bytes() == b"abc"
    assert (tmp_path / "component.bin.part.meta").is_file()

    resume_session = FakeSession(
        FakeResponse(
            206,
            [b"def"],
            {
                "Content-Length": "3",
                "Content-Range": "bytes 3-5/6",
                "ETag": '"revision-1"',
            },
        )
    )
    download_file(
        "https://example.test/file",
        target,
        digest(body),
        session=resume_session,
        retries=0,
    )

    assert target.read_bytes() == body
    request_headers = resume_session.calls[0][1]["headers"]
    assert request_headers["Range"] == "bytes=3-"
    assert request_headers["If-Range"] == '"revision-1"'
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_ignored_range_restarts_instead_of_appending(tmp_path):
    body = b"new-complete-body"
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    meta = tmp_path / "component.bin.part.meta"
    part.write_bytes(b"old-")
    meta.write_text(
        json.dumps(
            {
                "url": "https://example.test/file",
                "expected_sha256": digest(body),
                "etag": '"old"',
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession(
        FakeResponse(200, [body], {"Content-Length": str(len(body)), "ETag": '"new"'})
    )

    download_file(
        "https://example.test/file",
        target,
        digest(body),
        session=session,
        retries=0,
    )

    assert session.calls[0][1]["headers"]["Range"] == "bytes=4-"
    assert target.read_bytes() == body


def test_hash_mismatch_discards_untrusted_partial(tmp_path):
    target = tmp_path / "component.bin"
    session = FakeSession(FakeResponse(200, [b"bad"], {"Content-Length": "3"}))

    with pytest.raises(HashMismatchError):
        download_file(
            "https://example.test/file",
            target,
            digest(b"good"),
            session=session,
            retries=0,
        )

    assert not target.exists()
    assert not (tmp_path / "component.bin.part").exists()
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_short_response_retries_only_the_configured_number(tmp_path):
    sessions = FakeSession(
        FakeResponse(200, [b"a"], {"Content-Length": "2"}),
        FakeResponse(
            206, [b"b"], {"Content-Length": "1", "Content-Range": "bytes 1-1/2"}
        ),
    )

    result = download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(b"ab"),
        session=sessions,
        retries=1,
        retry_delay=0,
    )

    assert result.read_bytes() == b"ab"
    assert len(sessions.calls) == 2


def test_retry_after_seconds_cannot_exceed_the_maximum_wait_budget(
    tmp_path,
):
    body = b"ok"
    session = FakeSession(
        FakeResponse(503, [], {"Retry-After": "3"}),
        FakeResponse(500, []),
        FakeResponse(200, [body], {"Content-Length": "2"}),
    )
    delays = []

    result = download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        retries=2,
        retry_delay=1,
        max_retry_delay=2,
        sleep=delays.append,
    )

    assert result.read_bytes() == body
    assert delays == [2, 2]


def test_retry_after_http_date_uses_injected_clock_without_real_sleep(tmp_path):
    body = b"ok"
    session = FakeSession(
        FakeResponse(429, [], {"Retry-After": "Wed, 21 Oct 2015 07:28:05 GMT"}),
        FakeResponse(200, [body], {"Content-Length": "2"}),
    )
    delays = []

    download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        retries=1,
        retry_delay=0.1,
        sleep=delays.append,
        clock=lambda: 1_445_412_480.0,
    )

    assert delays == [5]


@pytest.mark.parametrize(
    ("retry_after", "now", "expected_delay"),
    [
        pytest.param("1", 1_445_412_480.0, 1, id="valid-seconds-honored"),
        pytest.param("9" * 1000, 1_445_412_480.0, 2, id="huge-seconds-capped"),
        pytest.param("NaN", 1_445_412_480.0, 0.25, id="nan-is-invalid"),
        pytest.param("Infinity", 1_445_412_480.0, 0.25, id="infinity-is-invalid"),
        pytest.param("-5", 1_445_412_480.0, 0.25, id="negative-is-invalid"),
        pytest.param(
            "Wed, 21 Oct 2015 07:28:05 GMT",
            1_445_412_480.0,
            2,
            id="future-http-date-capped",
        ),
        pytest.param(
            "Wed, 21 Oct 2015 07:28:05",
            1_445_412_480.0,
            0.25,
            id="timezone-less-date-is-invalid",
        ),
        pytest.param(
            "Wed, 21 Oct 2015 07:28:00 GMT",
            1_445_412_485.0,
            0.25,
            id="past-date-does-not-reduce-backoff",
        ),
        pytest.param(
            "Wed, 21 Oct 2015 07:28:05 GMT",
            float("nan"),
            0.25,
            id="non-finite-clock-is-invalid",
        ),
    ],
)
def test_retry_after_parsing_is_fail_safe_and_bounded(
    tmp_path, retry_after, now, expected_delay
):
    body = b"ok"
    session = FakeSession(
        FakeResponse(503, [], {"Retry-After": retry_after}),
        FakeResponse(200, [body], {"Content-Length": "2"}),
    )
    delays = []

    download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        retries=1,
        retry_delay=0.25,
        max_retry_delay=2,
        sleep=delays.append,
        clock=lambda: now,
    )

    assert delays == [expected_delay]


def test_hash_mismatch_is_not_retried_even_when_retries_are_available(tmp_path):
    session = FakeSession(
        FakeResponse(200, [b"bad"], {"Content-Length": "3"}),
        FakeResponse(200, [b"good"], {"Content-Length": "4"}),
    )

    with pytest.raises(HashMismatchError):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(b"good"),
            session=session,
            retries=1,
            sleep=lambda _delay: pytest.fail("hash mismatch must not retry"),
        )

    assert len(session.calls) == 1


@pytest.mark.serial
def test_target_lock_is_mutually_exclusive_across_processes(tmp_path):
    context = multiprocessing.get_context("spawn")
    target = tmp_path / "artifacts" / ("a" * 64)
    target.parent.mkdir()
    first_acquired = context.Event()
    first_release = context.Event()
    second_acquired = context.Event()
    second_release = context.Event()
    first = context.Process(
        target=_hold_target_lock,
        args=(target, first_acquired, first_release),
    )
    second = context.Process(
        target=_hold_target_lock,
        args=(target, second_acquired, second_release),
    )
    try:
        first.start()
        assert first_acquired.wait(5)
        second.start()
        assert not second_acquired.wait(0.5)
        first_release.set()
        assert second_acquired.wait(5)
        assert list(target.parent.glob("*.lock")) == []
        assert len(list((target.parent / ".locks").glob("*.lock"))) == 1
    finally:
        first_release.set()
        second_release.set()
        first.join(5)
        second.join(5)
        if first.is_alive():
            first.terminate()
        if second.is_alive():
            second.terminate()


def test_invalid_content_range_is_rejected(tmp_path):
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    meta = tmp_path / "component.bin.part.meta"
    part.write_bytes(b"a")
    meta.write_text(
        json.dumps(
            {
                "url": "https://example.test/file",
                "expected_sha256": digest(b"ab"),
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession(
        FakeResponse(
            206, [b"b"], {"Content-Length": "1", "Content-Range": "bytes 0-0/2"}
        )
    )

    with pytest.raises(DownloadError, match="Content-Range"):
        download_file(
            "https://example.test/file",
            target,
            digest(b"ab"),
            session=session,
            retries=0,
        )


def test_expected_size_is_checked_independently_and_discards_invalid_bytes(tmp_path):
    target = tmp_path / "component.bin"
    session = FakeSession(FakeResponse(200, [b"abc"], {"Content-Length": "3"}))

    with pytest.raises(SizeMismatchError, match="expected size"):
        download_file(
            "https://example.test/file",
            target,
            digest(b"abc"),
            expected_size=4,
            session=session,
            retries=0,
        )

    assert not target.exists()
    assert not (tmp_path / "component.bin.part").exists()
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_expected_size_supplies_progress_total_without_content_length(tmp_path):
    body = b"abc"
    events = []

    download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        expected_size=len(body),
        session=FakeSession(FakeResponse(200, [body])),
        progress=lambda current, total: events.append((current, total)),
        retries=0,
    )

    assert events == [(0, 3), (3, 3)]


def test_rejects_insecure_initial_url_without_requesting(tmp_path):
    session = FakeSession()

    with pytest.raises(ValueError, match="HTTPS"):
        download_file(
            "http://example.test/file",
            tmp_path / "component.bin",
            digest(b"body"),
            session=session,
        )

    assert session.calls == []


def test_rejects_https_redirect_downgrade(tmp_path):
    response = FakeResponse(
        200,
        [b"body"],
        {"Content-Length": "4"},
        url="http://example.test/file",
    )

    with pytest.raises(DownloadError, match="non-HTTPS"):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(b"body"),
            session=FakeSession(response),
            retries=0,
        )


# ---------------------------------------------------------------------------
# 服务端多发字节留下的毒化 `.part`（批次 5 / E-5）
# ---------------------------------------------------------------------------
def test_overlong_response_discards_the_partial_and_recovers_on_retry(tmp_path):
    """声明 100 字节却发回更多时，超长的 `.part` 必须当场丢弃并重试。

    旧实现抛的是裸 `DownloadError`：不在重试的 `except` 元组里，既不重试也不
    `_discard_partial`。留下的 `.part` 比制品还长，而 meta 里 url/sha256/size 全部匹配，
    入口处的自愈分支永不触发；下一次续传发 `Range: bytes=<超长>-`，任何守规矩的服务器
    都回 416，该组件在应用内再也装不上（UI 里没有清理入口）。
    """
    body = b"x" * 100
    target = tmp_path / "component.bin"
    session = FakeSession(
        FakeResponse(200, [body + b"y" * 60], {"Content-Length": "100"}),
        FakeResponse(200, [body], {"Content-Length": "100"}),
    )

    result = download_file(
        "https://example.test/file",
        target,
        digest(body),
        expected_size=100,
        session=session,
        retries=1,
        retry_delay=0,
    )

    assert result.read_bytes() == body
    # 第二次尝试必须是从头下载，而不是带着越界偏移续传。
    assert "Range" not in session.calls[1][1]["headers"]
    assert not (tmp_path / "component.bin.part").exists()
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_overlong_response_leaves_no_partial_behind_when_retries_run_out(tmp_path):
    body = b"x" * 100
    target = tmp_path / "component.bin"
    session = FakeSession(
        FakeResponse(200, [body + b"y" * 60], {"Content-Length": "100"})
    )

    with pytest.raises(DownloadError):
        download_file(
            "https://example.test/file",
            target,
            digest(body),
            expected_size=100,
            session=session,
            retries=0,
        )

    assert not target.exists()
    assert not (tmp_path / "component.bin.part").exists()
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_overlong_total_size_also_discards_the_partial(tmp_path):
    """没有 `expected_size` 时，超出 `Content-Range` 声明总长的字节同样毒化 `.part`。"""
    body = b"abcdef"
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    part.write_bytes(b"abc")
    (tmp_path / "component.bin.part.meta").write_text(
        json.dumps(
            {
                "url": "https://example.test/file",
                "expected_sha256": digest(body),
                "expected_size": None,
                "etag": '"revision-1"',
                "total_size": 6,
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession(
        FakeResponse(
            206,
            [b"defghij"],
            {
                "Content-Length": "3",
                "Content-Range": "bytes 3-5/6",
                "ETag": '"revision-1"',
            },
        )
    )

    with pytest.raises(DownloadError):
        download_file(
            "https://example.test/file",
            target,
            digest(body),
            session=session,
            retries=0,
        )

    assert not part.exists()
    assert not (tmp_path / "component.bin.part.meta").exists()


def test_a_partial_longer_than_the_artifact_is_discarded_before_requesting(tmp_path):
    """入口自愈：旧版本留下的毒化缓存不必等 416，第一次请求就必须从头开始。"""
    body = b"x" * 100
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    part.write_bytes(b"z" * 160)
    (tmp_path / "component.bin.part.meta").write_text(
        json.dumps(
            {
                "url": "https://example.test/file",
                "expected_sha256": digest(body),
                "expected_size": 100,
                "total_size": 100,
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession(FakeResponse(200, [body], {"Content-Length": "100"}))

    result = download_file(
        "https://example.test/file",
        target,
        digest(body),
        expected_size=100,
        session=session,
        retries=0,
    )

    assert result.read_bytes() == body
    assert "Range" not in session.calls[0][1]["headers"]
    assert not part.exists()


def test_range_rejected_with_416_discards_the_partial_and_restarts(tmp_path):
    """416 也是「盘上这份不可信」的证据：必须丢弃并从头重来，而不是永久 416。"""
    body = b"abcdef"
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    part.write_bytes(b"abc")
    (tmp_path / "component.bin.part.meta").write_text(
        json.dumps(
            {
                "url": "https://example.test/file",
                "expected_sha256": digest(body),
                "expected_size": None,
                "total_size": None,
            }
        ),
        encoding="utf-8",
    )
    session = FakeSession(
        FakeResponse(416, [], {}),
        FakeResponse(200, [body], {"Content-Length": "6"}),
    )

    result = download_file(
        "https://example.test/file",
        target,
        digest(body),
        session=session,
        retries=1,
        retry_delay=0,
    )

    assert result.read_bytes() == body
    assert session.calls[0][1]["headers"]["Range"] == "bytes=3-"
    assert "Range" not in session.calls[1][1]["headers"]
    assert not part.exists()


def test_a_plain_416_without_a_partial_is_still_a_plain_failure(tmp_path):
    """正向对照：没有续传偏移时的 416 是服务器错误，不该被当成缓存毒化去重试。"""
    target = tmp_path / "component.bin"
    session = FakeSession(FakeResponse(416, [], {}))

    with pytest.raises(DownloadError):
        download_file(
            "https://example.test/file",
            target,
            digest(b"abcdef"),
            session=session,
            retries=0,
        )

    assert len(session.calls) == 1


def test_disk_full_keeps_the_os_diagnostic_and_is_not_retried(tmp_path, monkeypatch):
    body = b"component-data"
    target = tmp_path / "component.bin"
    part = tmp_path / "component.bin.part"
    session = FakeSession(
        FakeResponse(200, [body], {"Content-Length": str(len(body))}),
        FakeResponse(200, [body], {"Content-Length": str(len(body))}),
    )
    original_open = Path.open

    class FullDiskStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, _chunk):
            raise OSError(errno.ENOSPC, "No space left on device")

    def open_with_full_disk(path, *args, **kwargs):
        if path == part:
            return FullDiskStream()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_full_disk)

    with pytest.raises(DownloadError) as caught:
        download_file(
            "https://example.test/file",
            target,
            digest(body),
            session=session,
            retries=1,
            retry_delay=0,
        )

    message = str(caught.value)
    assert "disk is full" in message.lower()
    assert "No space left on device" in message
    assert len(session.calls) == 1


@pytest.mark.serial
def test_waiting_for_a_cross_process_artifact_lock_can_be_cancelled(tmp_path):
    """N-18 验收：取消必须在 100 ms 量级被等待方观察到。

    持锁方可能是另一个进程整段 3 GB 的下载。等待方不能只在拿到锁之后才看一眼
    取消标志，否则界面上的「取消」在锁释放前完全没有效果。
    """

    context = multiprocessing.get_context("spawn")
    target = tmp_path / "artifacts" / ("a" * 64)
    target.parent.mkdir(parents=True)
    acquired = context.Event()
    release = context.Event()
    holder = context.Process(
        target=_hold_target_lock, args=(target, acquired, release)
    )
    token = CancellationToken()
    outcome: list[BaseException] = []
    session = FakeSession()

    def wait_for_the_lock():
        try:
            download_file(
                "https://example.test/file",
                target,
                digest(b"payload"),
                session=session,
                cancellation_token=token,
                retries=0,
            )
        except BaseException as error:  # noqa: BLE001 - 结果由断言判定
            outcome.append(error)

    waiter = threading.Thread(target=wait_for_the_lock)
    try:
        holder.start()
        assert acquired.wait(5)
        waiter.start()
        time.sleep(0.2)
        assert outcome == []
        assert session.calls == []

        started = time.monotonic()
        token.cancel()
        waiter.join(5)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        waiter.join(5)
        holder.join(5)
        if holder.is_alive():
            holder.terminate()

    assert isinstance(outcome[0], DownloadCancelled)
    assert elapsed < 0.5
    assert session.calls == []


@pytest.mark.serial
def test_a_lock_wait_gives_up_on_its_deadline_without_taking_the_lock(tmp_path):
    target = tmp_path / "artifacts" / ("b" * 64)
    target.parent.mkdir(parents=True)
    lock = target_lock(target)
    lock.acquire()
    outcome: list[BaseException] = []

    def wait_for_the_lock():
        try:
            target_lock(target).acquire(timeout=0.1)
        except BaseException as error:  # noqa: BLE001 - 结果由断言判定
            outcome.append(error)

    waiter = threading.Thread(target=wait_for_the_lock)
    waiter.start()
    waiter.join(5)
    lock.release()

    assert isinstance(outcome[0], DownloadError)
    assert "artifact lock" in str(outcome[0])
    # 放弃等待不得留下半持有的锁：现在它必须能被立刻拿到。
    with target_lock(target):
        pass


# ---------------------------------------------------------------------------
# Stage 6: cancellation-aware retry waits and deterministic response closure
# ---------------------------------------------------------------------------


def test_cancellation_token_wait_reports_timeout_and_cancellation():
    token = CancellationToken()

    assert token.wait(0) is False
    token.cancel()
    assert token.wait(10) is True


def test_successful_transfer_closes_response_but_not_injected_session(tmp_path):
    body = b"ok"
    response = FakeResponse(200, [body], {"Content-Length": "2"})
    session = FakeSession(response)

    download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        retries=0,
    )

    assert response.closed is True
    assert session.closed is False


def test_retry_closes_each_response_before_the_next_attempt(tmp_path):
    body = b"ok"
    first = FakeResponse(503, [], {"Retry-After": "0"})
    second = FakeResponse(200, [body], {"Content-Length": "2"})
    session = FakeSession(first, second)

    download_file(
        "https://example.test/file",
        tmp_path / "component.bin",
        digest(body),
        session=session,
        retries=1,
        retry_delay=0,
    )

    assert first.closed is True
    assert second.closed is True


@pytest.mark.parametrize("failure", ["hash", "size"])
def test_integrity_failures_close_the_transfer_response(tmp_path, failure):
    body = b"bad"
    response = FakeResponse(200, [body], {"Content-Length": "3"})
    options = {
        "expected_sha256": digest(b"good") if failure == "hash" else digest(body),
        "expected_size": None if failure == "hash" else 4,
    }

    with pytest.raises((HashMismatchError, SizeMismatchError)):
        download_file(
            "https://example.test/file",
            tmp_path / f"{failure}.bin",
            options["expected_sha256"],
            expected_size=options["expected_size"],
            session=FakeSession(response),
            retries=0,
        )

    assert response.closed is True


def test_iter_content_exception_closes_the_transfer_response(tmp_path):
    class ExplodingResponse(FakeResponse):
        def iter_content(self, chunk_size):
            yield b"prefix"
            raise requests.ConnectionError("stream failed")

    response = ExplodingResponse(200, [], {})

    with pytest.raises(DownloadError, match="stream failed"):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(b"unused"),
            session=FakeSession(response),
            retries=0,
        )

    assert response.closed is True


def test_cancelled_transfer_closes_the_active_response(tmp_path):
    body = b"abcdef"
    token = CancellationToken()
    response = FakeResponse(200, [b"abc", b"def"], {"Content-Length": "6"})

    def cancel_after_first_chunk(current, _total):
        if current == 3:
            token.cancel()

    with pytest.raises(DownloadCancelled):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(body),
            session=FakeSession(response),
            cancellation_token=token,
            progress=cancel_after_first_chunk,
            retries=0,
        )

    assert response.closed is True


def test_transfer_closes_only_a_session_it_created(tmp_path, monkeypatch):
    body = b"ok"
    owned_response = FakeResponse(200, [body], {"Content-Length": "2"})
    owned = FakeSession(owned_response)
    monkeypatch.setattr(transfer_module.requests, "Session", lambda: owned)

    download_file(
        "https://example.test/owned",
        tmp_path / "owned.bin",
        digest(body),
        retries=0,
    )

    injected_response = FakeResponse(200, [body], {"Content-Length": "2"})
    injected = FakeSession(injected_response)
    download_file(
        "https://example.test/injected",
        tmp_path / "injected.bin",
        digest(body),
        session=injected,
        retries=0,
    )

    assert owned.closed is True
    assert owned_response.closed is True
    assert injected.closed is False
    assert injected_response.closed is True


def test_transfer_retry_checks_cancellation_around_an_injected_sleep(tmp_path):
    token = CancellationToken()
    first = FakeResponse(503, [], {"Retry-After": "2"})
    session = FakeSession(first, FakeResponse(200, [b"ok"], {"Content-Length": "2"}))
    sleeps = []

    def cancel_during_sleep(delay):
        assert first.closed is True
        sleeps.append(delay)
        token.cancel()

    with pytest.raises(DownloadCancelled):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(b"ok"),
            session=session,
            cancellation_token=token,
            retries=1,
            retry_delay=0,
            sleep=cancel_during_sleep,
        )

    assert sleeps == [2]
    assert len(session.calls) == 1


def test_cancellation_interrupts_transfer_retry_wait_immediately(tmp_path):
    class CancellingWaitToken(CancellationToken):
        def __init__(self):
            super().__init__()
            self.waits = []

        def wait(self, delay):
            self.waits.append(delay)
            self.cancel()
            return super().wait(delay)

    token = CancellingWaitToken()
    first = FakeResponse(503, [], {"Retry-After": "30"})
    session = FakeSession(first, FakeResponse(200, [b"ok"], {"Content-Length": "2"}))

    with pytest.raises(DownloadCancelled):
        download_file(
            "https://example.test/file",
            tmp_path / "component.bin",
            digest(b"ok"),
            session=session,
            cancellation_token=token,
            retries=1,
            retry_delay=30,
        )

    assert token.waits == [30]
    assert len(session.calls) == 1
    assert first.closed is True
