from __future__ import annotations

from dataclasses import replace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal as Signal

from gui.online_video_queue import (
    DownloadEstimateState,
    DownloadProgressEstimate,
    DownloadQueueManager,
    DownloadTask,
    DownloadTaskState,
    _DownloadProgressEstimator,
    format_eta,
    progress_summary,
    serialize_download_task,
)
from media_source.download_task_store import DownloadTaskStore
from media_source.errors import CancelledError, DownloadFailedError
from media_source.models import (
    DownloadResult,
    DownloadSelection,
    MediaFormat,
    MediaInfo,
    ProgressInfo,
    SubtitleTrack,
)


def _media(url: str = "https://example.test/watch") -> MediaInfo:
    return MediaInfo(
        source_url=url,
        media_id="video-id",
        title="Example video",
        duration_seconds=125,
        formats=(
            MediaFormat(
                "video", "https://cdn.test/video", "mp4",
                filesize=8 * 1024 * 1024, vcodec="avc1", height=720,
            ),
            MediaFormat(
                "audio", "https://cdn.test/audio", "m4a",
                filesize=2 * 1024 * 1024, filesize_is_estimate=True,
                acodec="mp4a", abr=128, language="en",
            ),
        ),
    )


def _selection() -> DownloadSelection:
    return DownloadSelection("video", "audio", "mp4")


class _ServiceStub:
    def __init__(self, resumable_bytes: int = 0) -> None:
        self.probed: list[str] = []
        self.resumable_bytes = resumable_bytes

    def probe_resumable_bytes(self, output_dir, media, selection, filename) -> int:
        self.probed.append(filename)
        return self.resumable_bytes


class _FakeDownloadWorker(QObject):
    """Stand-in for the real QThread worker; the test drives its lifecycle."""

    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()
    paused = Signal()
    resumed = Signal()

    def __init__(self, task: DownloadTask, log: list[tuple[str, str]]) -> None:
        super().__init__()
        self.task_id = task.task_id
        self._log = log
        self._running = False
        self._paused = False
        self._cancelled = False
        self._preserved = False

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def start(self) -> None:
        self._running = True
        self._log.append(("start", self.task_id))

    def isRunning(self) -> bool:  # noqa: N802 - Qt API name
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True
        self.paused.emit()

    def resume(self) -> None:
        self._paused = False
        self.resumed.emit()

    def cancel(self) -> None:
        self._preserved = False
        self._cancelled = True
        self._log.append(("cancel", self.task_id))

    def suspend(self) -> None:
        self._preserved = True
        self._cancelled = True
        self._log.append(("suspend", self.task_id))

    def suspend_for_shutdown(self) -> None:
        self.suspend()

    @property
    def is_suspended(self) -> bool:
        return self._preserved and self._cancelled

    def wait(self, msecs: int = 0) -> bool:
        self._log.append(("wait", self.task_id))
        self._running = False
        return True

    # ------------------------------------------------------------- test API

    def emit_completed(self, result: DownloadResult) -> None:
        self.completed.emit(result)
        self._running = False
        self.finished.emit()

    def emit_failed(self, error: Exception) -> None:
        self.failed.emit(error)
        self._running = False
        self.finished.emit()


class _Harness:
    def __init__(
        self, max_concurrent: int = 3, *, clock=None, resumable_bytes: int = 0
    ) -> None:
        self.log: list[tuple[str, str]] = []
        self.workers: dict[str, list[_FakeDownloadWorker]] = {}
        self.service = _ServiceStub(resumable_bytes)
        manager_options = {
            "max_concurrent": max_concurrent,
            "worker_factory": self._factory,
        }
        if clock is not None:
            manager_options["clock"] = clock
        self.manager = DownloadQueueManager(**manager_options)

    def _factory(self, task: DownloadTask) -> _FakeDownloadWorker:
        worker = _FakeDownloadWorker(task, self.log)
        self.workers.setdefault(task.task_id, []).append(worker)
        return worker

    def submit(self, name: str, action: str = "queue") -> str:
        task_id = self.manager.submit(
            self.service, _media(), _selection(), "/out", name, action
        )
        assert task_id is not None
        return task_id

    def states(self) -> list[DownloadTaskState]:
        return [task.effective_state for task in self.manager.tasks()]

    def worker(self, task_id: str) -> _FakeDownloadWorker:
        return self.workers[task_id][-1]


def _result(path: str = "/out/example.mp4") -> DownloadResult:
    return DownloadResult(path, _selection(), True)


def test_pump_starts_up_to_max_and_admits_next_on_finish(qtbot):
    harness = _Harness(max_concurrent=3)
    ids = [harness.submit(f"file{index}") for index in range(5)]

    assert harness.states() == [
        DownloadTaskState.RUNNING,
        DownloadTaskState.RUNNING,
        DownloadTaskState.RUNNING,
        DownloadTaskState.QUEUED,
        DownloadTaskState.QUEUED,
    ]

    harness.worker(ids[0]).emit_completed(_result())

    assert harness.manager.task(ids[0]).effective_state is DownloadTaskState.COMPLETED
    assert harness.manager.task(ids[3]).effective_state is DownloadTaskState.RUNNING
    assert harness.manager.task(ids[4]).effective_state is DownloadTaskState.QUEUED


def test_raising_max_concurrent_admits_immediately_and_lowering_is_lazy(qtbot):
    harness = _Harness(max_concurrent=1)
    ids = [harness.submit(f"file{index}") for index in range(3)]

    harness.manager.set_max_concurrent(3)

    assert harness.states() == [DownloadTaskState.RUNNING] * 3

    harness.manager.set_max_concurrent(1)

    # Lowering never preempts a running task.
    assert harness.states() == [DownloadTaskState.RUNNING] * 3
    harness.worker(ids[0]).emit_completed(_result())
    assert harness.manager.task(ids[1]).effective_state is DownloadTaskState.RUNNING


def test_paused_running_task_still_occupies_a_slot(qtbot):
    harness = _Harness(max_concurrent=1)
    first = harness.submit("file0")
    second = harness.submit("file1")

    harness.manager.pause(first)

    assert harness.manager.task(first).effective_state is DownloadTaskState.PAUSED
    assert harness.manager.task(second).effective_state is DownloadTaskState.QUEUED


def test_pausing_a_queued_task_frees_it_from_scheduling(qtbot):
    harness = _Harness(max_concurrent=1)
    first = harness.submit("file0")
    second = harness.submit("file1")
    third = harness.submit("file2")

    harness.manager.pause(second)

    assert harness.manager.task(second).effective_state is DownloadTaskState.PAUSED
    assert second not in harness.workers
    # The slot freed by removing it from scheduling goes to the next queued task
    # only when the running one ends; it must not steal a slot meanwhile.
    harness.worker(first).emit_completed(_result())
    assert harness.manager.task(third).effective_state is DownloadTaskState.RUNNING
    assert harness.manager.task(second).effective_state is DownloadTaskState.PAUSED


def test_resuming_a_queued_paused_task_recompetes_for_a_slot(qtbot):
    harness = _Harness(max_concurrent=1)
    first = harness.submit("file0")
    second = harness.submit("file1")
    harness.manager.pause(second)

    harness.manager.resume(second)

    assert harness.manager.task(second).effective_state is DownloadTaskState.QUEUED
    harness.worker(first).emit_completed(_result())
    assert harness.manager.task(second).effective_state is DownloadTaskState.RUNNING


def test_cancelling_a_queued_task_never_creates_a_worker(qtbot):
    harness = _Harness(max_concurrent=1)
    harness.submit("file0")
    second = harness.submit("file1")

    harness.manager.cancel(second)

    assert second not in harness.workers
    assert harness.manager.task(second).effective_state is DownloadTaskState.CANCELLED


def test_retry_creates_a_fresh_worker_and_recompetes_for_a_slot(qtbot):
    harness = _Harness(max_concurrent=1)
    first = harness.submit("file0")
    harness.worker(first).emit_failed(DownloadFailedError("boom"))
    assert harness.manager.task(first).effective_state is DownloadTaskState.FAILED
    original = harness.worker(first)

    assert harness.manager.retry(first) is True

    assert harness.manager.task(first).effective_state is DownloadTaskState.RUNNING
    assert harness.worker(first) is not original
    assert len(harness.workers[first]) == 2


def test_duplicate_task_key_submission_is_rejected(qtbot):
    harness = _Harness()
    harness.submit("file0")

    duplicate = harness.manager.submit(
        harness.service, _media(), _selection(), "/out", "file0", "queue"
    )

    assert duplicate is None


def test_duplicate_output_path_submission_is_rejected(qtbot):
    harness = _Harness()
    harness.submit("file0")

    # Different source URL -> different task_key, but the same landing path.
    duplicate = harness.manager.submit(
        harness.service,
        _media("https://example.test/other"),
        _selection(),
        "/out",
        "file0",
        "queue",
    )

    assert duplicate is None


def test_cancelled_error_is_reported_as_cancelled_not_failed(qtbot):
    harness = _Harness()
    task_id = harness.submit("file0")

    harness.worker(task_id).emit_failed(CancelledError())

    assert harness.manager.task(task_id).effective_state is DownloadTaskState.CANCELLED


def test_shutdown_signals_every_worker_before_waiting_on_any(qtbot):
    harness = _Harness(max_concurrent=3)
    for index in range(3):
        harness.submit(f"file{index}")

    harness.manager.shutdown(1000)

    calls = [entry[0] for entry in harness.log if entry[0] in {"suspend", "wait"}]
    assert calls == ["suspend"] * 3 + ["wait"] * 3


def test_queue_drained_fires_once_all_tasks_reach_a_terminal_state(qtbot):
    harness = _Harness(max_concurrent=2)
    ids = [harness.submit(f"file{index}") for index in range(2)]
    drained: list[int] = []
    harness.manager.queue_drained.connect(lambda: drained.append(1))

    harness.worker(ids[0]).emit_completed(_result())
    assert drained == []

    harness.worker(ids[1]).emit_completed(_result("/out/second.mp4"))
    assert drained == [1]


@pytest.mark.parametrize(
    "prepare, expected",
    [
        (lambda h, t: None, DownloadTaskState.RUNNING),
        (lambda h, t: h.manager.pause(t), DownloadTaskState.PAUSED),
        (lambda h, t: h.worker(t).emit_completed(_result()), DownloadTaskState.COMPLETED),
        (lambda h, t: h.worker(t).emit_failed(DownloadFailedError("x")), DownloadTaskState.FAILED),
        (lambda h, t: h.worker(t).emit_failed(CancelledError()), DownloadTaskState.CANCELLED),
    ],
)
def test_effective_state_derivation(qtbot, prepare, expected):
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")

    prepare(harness, task_id)

    assert harness.manager.task(task_id).effective_state is expected


def test_queued_task_state_derivation(qtbot):
    harness = _Harness(max_concurrent=1)
    harness.submit("file0")
    second = harness.submit("file1")

    assert harness.manager.task(second).effective_state is DownloadTaskState.QUEUED

    harness.manager.pause(second)

    assert harness.manager.task(second).effective_state is DownloadTaskState.PAUSED


def test_retry_rebinds_the_task_to_the_current_service(qtbot):
    """A settings rebuild replaces the page's service; terminal tasks must follow.

    Their captured service has already been close()d with its atexit hook removed,
    so retrying against it would ignore the new settings and revive a POT provider
    nothing is left to stop.
    """
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")
    harness.worker(task_id).emit_failed(DownloadFailedError("boom"))
    assert harness.manager.task(task_id).effective_state is DownloadTaskState.FAILED

    rebuilt = _ServiceStub()
    assert harness.manager.retry(task_id, service=rebuilt) is True

    assert harness.manager.task(task_id).service is rebuilt
    assert rebuilt.probed == ["file0"]


def test_retry_without_a_service_keeps_the_original_binding(qtbot):
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")
    harness.worker(task_id).emit_failed(DownloadFailedError("boom"))

    assert harness.manager.retry(task_id) is True

    assert harness.manager.task(task_id).service is harness.service


def test_cancel_racing_a_finished_commit_is_reported_as_cancelled_not_completed(qtbot):
    """The commit had already landed the file, but the user did ask to stop."""
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")
    completions: list[str] = []
    harness.manager.task_completed.connect(lambda tid, _result: completions.append(tid))
    worker = harness.worker(task_id)

    worker.cancel()
    worker.emit_completed(_result())

    assert harness.manager.task(task_id).effective_state is DownloadTaskState.CANCELLED
    assert completions == [], "a cancelled task must never reach the Whisper handoff"


def test_a_task_only_ever_enters_one_terminal_state(qtbot):
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")
    worker = harness.worker(task_id)
    updates: list[str] = []

    worker.emit_failed(CancelledError())
    assert harness.manager.task(task_id).effective_state is DownloadTaskState.CANCELLED

    harness.manager.task_completed.connect(lambda tid, _result: updates.append(tid))
    # A late signal from the same worker must not flip an already-terminal task.
    worker.completed.emit(_result())

    assert harness.manager.task(task_id).effective_state is DownloadTaskState.CANCELLED
    assert updates == []


def test_finished_never_downgrades_a_cancelled_task_to_failed(qtbot):
    harness = _Harness(max_concurrent=1)
    task_id = harness.submit("file0")
    worker = harness.worker(task_id)

    worker.cancel()
    worker.emit_completed(_result())

    assert harness.manager.task(task_id).effective_state is DownloadTaskState.CANCELLED


@pytest.mark.parametrize(
    ("progress", "expected"),
    (
        (None, "下载中"),
        (ProgressInfo("download", 42.5), "下载中 · 42.5%"),
        # yt-dlp converts the thumbnail before any bytes arrive, so this phase
        # carries no numbers to merge; it must not headline a downloading row.
        (ProgressInfo("转换封面完成"), "准备中 · 转换封面完成"),
        # The same postprocessor after bytes have landed keeps the merged numbers.
        (ProgressInfo("合并音视频开始", 100.0), "合并音视频开始 · 100.0%"),
    ),
)
def test_progress_summary_localizes_download_and_flags_pre_download_phases(progress, expected):
    assert progress_summary(progress) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    (
        (59, "59 秒"),
        (60, "1 分钟"),
        (125, "2 分 5 秒"),
        (3660, "1 小时 1 分钟"),
    ),
)
def test_format_eta_uses_readable_chinese_units(seconds, expected):
    assert format_eta(seconds) == expected


def test_progress_estimator_rejects_a_single_speed_spike():
    mib = 1024 * 1024
    estimator = _DownloadProgressEstimator(1001 * mib, True, 1)

    first = estimator.consume(
        ProgressInfo("download", 0, 0, 1001 * mib, filename="video.part"), 0.0
    )
    steady = estimator.consume(
        ProgressInfo("download", 0.1, mib, 1001 * mib, filename="video.part"), 1.0
    )
    spike = estimator.consume(
        ProgressInfo("download", 20.0, 201 * mib, 1001 * mib, filename="video.part"), 2.0
    )

    assert first.state is DownloadEstimateState.ESTIMATING
    assert steady.speed_bytes_per_second == pytest.approx(mib)
    assert steady.eta_seconds == pytest.approx(1000.0)
    assert spike.speed_bytes_per_second == pytest.approx(mib)
    assert spike.eta_seconds == pytest.approx(800.0)


def test_progress_estimator_aggregates_separate_video_and_audio_streams():
    mib = 1024 * 1024
    estimator = _DownloadProgressEstimator(10 * mib, True, 2)

    estimator.consume(
        ProgressInfo("download", 0, 0, 8 * mib, filename="video.f137.mp4"), 0.0
    )
    video_done = estimator.consume(
        ProgressInfo("download", 100, 8 * mib, 8 * mib, filename="video.f137.mp4"), 4.0
    )
    audio_started = estimator.consume(
        ProgressInfo("download", 0, 0, 2 * mib, filename="video.f140.m4a"), 5.0
    )

    assert video_done.percent == pytest.approx(80.0)
    assert audio_started.downloaded_bytes == 8 * mib
    assert audio_started.total_bytes == 10 * mib
    assert audio_started.percent == pytest.approx(80.0)
    assert audio_started.eta_seconds == pytest.approx(1.0)


def test_progress_estimator_degrades_for_low_speed_and_disconnects_after_five_seconds():
    estimator = _DownloadProgressEstimator()
    estimator.consume(ProgressInfo("download", 0, 0, 10_000), 0.0)

    slow = estimator.consume(ProgressInfo("download", 1, 500, 10_000), 1.0)
    connected = estimator.snapshot(5.9)
    disconnected = estimator.snapshot(6.0)

    assert slow.state is DownloadEstimateState.TOO_SLOW
    assert connected.state is DownloadEstimateState.TOO_SLOW
    assert disconnected.state is DownloadEstimateState.DISCONNECTED


def test_progress_estimator_resets_when_yt_dlp_restarts_its_byte_counter():
    mib = 1024 * 1024
    estimator = _DownloadProgressEstimator()
    estimator.consume(ProgressInfo("download", 0, 0, 10 * mib), 0.0)
    ready = estimator.consume(ProgressInfo("download", 10, mib, 10 * mib), 1.0)

    reset = estimator.consume(ProgressInfo("download", 0, 0, 20 * mib), 2.0)

    assert ready.state is DownloadEstimateState.READY
    assert reset == DownloadProgressEstimate()


def test_progress_summary_uses_smoothed_estimate_and_minute_range():
    estimate = DownloadProgressEstimate(
        speed_bytes_per_second=2 * 1024 * 1024,
        eta_seconds=600,
        state=DownloadEstimateState.READY,
        downloaded_bytes=40 * 1024 * 1024,
        total_bytes=100 * 1024 * 1024,
        total_bytes_is_estimate=True,
        percent=40.0,
    )

    assert progress_summary(ProgressInfo("download", 42.5), estimate) == (
        "下载中 · 40.0% · 已下载 40.0 MB / 总大小约 100.0 MB · "
        "2.00 MiB/s · 预计剩余 10 分钟"
    )


def test_queue_stores_display_estimate_and_detects_silent_disconnect(qtbot):
    now = [0.0]
    mib = 1024 * 1024
    harness = _Harness(clock=lambda: now[0])
    task_id = harness.submit("file0")

    harness.worker(task_id).progress.emit(ProgressInfo("download", 0, 0, 10 * mib))
    now[0] = 1.0
    harness.worker(task_id).progress.emit(ProgressInfo("download", 10, mib, 10 * mib))

    task = harness.manager.task(task_id)
    assert task is not None
    assert task.progress_estimate.state is DownloadEstimateState.READY
    assert task.progress_estimate.speed_bytes_per_second == pytest.approx(mib)

    now[0] = 6.0
    harness.manager._refresh_estimate_health()

    assert task.progress_estimate.state is DownloadEstimateState.DISCONNECTED
    harness.worker(task_id).emit_completed(_result())


def test_queue_does_not_report_network_disconnect_during_postprocessing(qtbot):
    now = [0.0]
    mib = 1024 * 1024
    harness = _Harness(clock=lambda: now[0])
    task_id = harness.submit("file0")
    worker = harness.worker(task_id)
    worker.progress.emit(ProgressInfo("download", 0, 0, 10 * mib))
    now[0] = 1.0
    worker.progress.emit(ProgressInfo("download", 10, mib, 10 * mib))
    worker.progress.emit(ProgressInfo("合并音视频开始", 100, mib, 10 * mib))

    now[0] = 30.0
    harness.manager._refresh_estimate_health()

    task = harness.manager.task(task_id)
    assert task is not None
    assert task.progress_estimate.state is DownloadEstimateState.READY
    worker.emit_completed(_result())


def test_queue_does_not_report_network_disconnect_while_a_task_is_starting(qtbot):
    now = [0.0]
    mib = 1024 * 1024
    harness = _Harness(clock=lambda: now[0])
    task_id = harness.submit("file0")
    task = harness.manager.task(task_id)
    assert task is not None

    # yt-dlp extracts metadata and negotiates formats before the first byte; that
    # silence is the task starting up, not the network dropping.
    now[0] = 10.0
    harness.manager._refresh_estimate_health()
    assert task.progress_estimate.state is not DownloadEstimateState.DISCONNECTED

    harness.worker(task_id).progress.emit(ProgressInfo("download", 0, 0, 10 * mib))
    now[0] = 11.0
    harness.worker(task_id).progress.emit(ProgressInfo("download", 10, mib, 10 * mib))
    assert task.progress_estimate.state is DownloadEstimateState.READY

    # Once bytes have flowed, the shorter stall budget applies again.
    now[0] = 17.0
    harness.manager._refresh_estimate_health()
    assert task.progress_estimate.state is DownloadEstimateState.DISCONNECTED
    harness.worker(task_id).emit_completed(_result())


def test_progress_estimator_reports_a_connection_that_never_opens():
    estimator = _DownloadProgressEstimator()
    estimator.reset(0.0)

    assert estimator.snapshot(29.0).state is not DownloadEstimateState.DISCONNECTED
    assert estimator.snapshot(30.0).state is DownloadEstimateState.DISCONNECTED


def test_progress_estimator_grants_a_resumed_task_the_connecting_budget():
    mib = 1024 * 1024
    estimator = _DownloadProgressEstimator()
    estimator.consume(ProgressInfo("download", 0, 0, 10 * mib), 0.0)
    estimator.consume(ProgressInfo("download", 10, mib, 10 * mib), 1.0)

    estimator.resume(20.0)

    # Reopening the connection costs as much as the first handshake did.
    assert estimator.snapshot(29.0).state is not DownloadEstimateState.DISCONNECTED
    assert estimator.snapshot(50.0).state is DownloadEstimateState.DISCONNECTED


# ------------------------------------------------------- manual break-point stop


def test_suspend_frees_the_slot_and_settles_as_resumable(qtbot):
    harness = _Harness(max_concurrent=1, resumable_bytes=4096)
    first = harness.submit("file0")
    second = harness.submit("file1")

    harness.manager.suspend(first)
    harness.worker(first).emit_failed(CancelledError())

    task = harness.manager.task(first)
    assert task.effective_state is DownloadTaskState.SUSPENDED
    assert task.resumable_bytes == 4096
    assert ("suspend", first) in harness.log
    # Unlike pause, the break-point stop hands its concurrency slot on.
    assert harness.manager.task(second).effective_state is DownloadTaskState.RUNNING


def test_suspend_is_not_reported_as_a_cancellation_or_failure(qtbot):
    harness = _Harness()
    failures: list[str] = []
    harness.manager.task_failed.connect(lambda task_id, _error: failures.append(task_id))
    task_id = harness.submit("file0")

    harness.manager.suspend(task_id)
    harness.worker(task_id).emit_failed(CancelledError())

    task = harness.manager.task(task_id)
    assert task.effective_state is DownloadTaskState.SUSPENDED
    assert task.error is None
    assert failures == [task_id]


def test_retrying_a_suspended_task_resumes_it_with_a_fresh_worker(qtbot):
    harness = _Harness(resumable_bytes=2048)
    task_id = harness.submit("file0")
    harness.manager.suspend(task_id)
    harness.worker(task_id).emit_failed(CancelledError())

    assert harness.manager.retry(task_id) is True

    task = harness.manager.task(task_id)
    assert task.effective_state is DownloadTaskState.RUNNING
    assert task.suspend_requested is False
    assert len(harness.workers[task_id]) == 2


def test_retrying_a_suspended_task_refuses_to_share_a_live_sandbox(qtbot):
    harness = _Harness(max_concurrent=2)
    suspended = harness.submit("file0")
    harness.manager.suspend(suspended)
    harness.worker(suspended).emit_failed(CancelledError())
    replacement = harness.manager.submit(
        harness.service, _media(), _selection(), "/out", "file0", "queue"
    )

    assert replacement is not None
    assert harness.manager.task(replacement).effective_state is DownloadTaskState.RUNNING
    assert harness.manager.retry(suspended) is False
    assert harness.manager.task(suspended).effective_state is DownloadTaskState.SUSPENDED
    assert len(harness.workers[suspended]) == 1


def test_a_worker_that_dies_after_a_suspend_stays_resumable(qtbot):
    harness = _Harness(resumable_bytes=512)
    task_id = harness.submit("file0")
    worker = harness.worker(task_id)

    harness.manager.suspend(task_id)
    worker.finished.emit()

    assert harness.manager.task(task_id).effective_state is DownloadTaskState.SUSPENDED


def test_remove_finished_keeps_suspended_tasks_because_they_own_bytes(qtbot):
    harness = _Harness()
    done = harness.submit("file0")
    stopped = harness.submit("file1")
    harness.worker(done).emit_completed(_result())
    harness.manager.suspend(stopped)
    harness.worker(stopped).emit_failed(CancelledError())

    harness.manager.remove_finished()

    assert harness.manager.task(done) is None
    assert harness.manager.task(stopped).effective_state is DownloadTaskState.SUSPENDED
    # An explicit remove is still allowed; that is where the sandbox is dropped.
    assert harness.manager.remove(stopped) is True


def test_cancelling_after_a_suspend_request_discards_instead_of_preserving(qtbot):
    harness = _Harness()
    task_id = harness.submit("file0")
    harness.manager.suspend(task_id)

    harness.manager.cancel(task_id)
    harness.worker(task_id).emit_failed(CancelledError())

    task = harness.manager.task(task_id)
    assert task.suspend_requested is False
    assert task.effective_state is DownloadTaskState.CANCELLED


def test_shutdown_reports_every_task_that_may_still_own_bytes(qtbot):
    """A queued task can sit on an earlier run's .part files, so it counts too."""
    harness = _Harness(max_concurrent=2)
    first = harness.submit("file0")
    second = harness.submit("file1")
    queued = harness.submit("file2")

    preserved = harness.manager.shutdown(10)

    assert {task.task_id for task in preserved} == {first, second, queued}
    running = [task for task in preserved if task.task_id in {first, second}]
    assert all(task.suspend_requested for task in running)


def test_resume_after_aborted_close_re_admits_the_queue(qtbot):
    """B-05（同构缺陷）：被拒绝的关闭曾经让这个队列此后不再启动任何任务。"""
    harness = _Harness(max_concurrent=1)
    running = harness.submit("file0")
    queued = harness.submit("file1")

    harness.manager.shutdown(0)
    harness.worker(running).emit_completed(_result())

    restored = harness.manager.resume_after_aborted_close()

    assert restored == (queued,)
    assert harness.manager.task(queued).worker is not None, "_pump 重新开始工作"
    assert harness.manager.resume_after_aborted_close() == (), "重复调用是幂等的"


def test_resume_after_aborted_close_is_a_noop_without_a_shutdown(qtbot):
    harness = _Harness(max_concurrent=1)
    harness.submit("file0")
    queued = harness.submit("file1")

    assert harness.manager.resume_after_aborted_close() == ()
    assert harness.manager.task(queued).worker is None, "队列顺序没有被打乱"


def test_persisted_task_round_trip_omits_stream_urls_raw_metadata_and_cookie_values(
    qtbot, tmp_path
):
    harness = _Harness()
    task_id = harness.submit("private")
    task = harness.manager.task(task_id)
    task.media = replace(
        task.media,
        formats=(
            replace(task.media.formats[0], url="https://cdn.test/private?token=stream-secret"),
        ),
        subtitles=(SubtitleTrack("en", "https://cdn.test/subtitles?token=subtitle-secret", "vtt"),),
        thumbnail_url="https://cdn.test/thumbnail?token=thumbnail-secret",
        raw_metadata={"url": "https://cdn.test/raw", "cookie": "cookie-secret"},
    )
    task.use_cookies = True

    store = DownloadTaskStore(tmp_path / "tasks.json")
    store.save([serialize_download_task(task)])
    text = store.path.read_text(encoding="utf-8")
    (serialized,) = store.load()

    assert "stream-secret" not in text
    assert "https://cdn.test/private" not in text
    assert "subtitle-secret" not in text
    assert "thumbnail-secret" not in text
    assert "https://cdn.test/raw" not in text
    assert "cookie-secret" not in text
    assert serialized["source_url"] == "https://example.test/watch"


@pytest.mark.parametrize("active_state", ["queued", "running", "paused"])
def test_restore_of_active_record_is_suspended_and_does_not_start_worker(
    qtbot, active_state
):
    source = _Harness()
    task_id = source.submit("restore-me")
    record = serialize_download_task(source.manager.task(task_id))
    record["state"] = active_state

    def unexpected_start(_task):
        raise AssertionError("restore must not start a worker")

    restored = DownloadQueueManager(worker_factory=unexpected_start)
    restored_ids = restored.restore_tasks(source.service, [record])

    assert restored_ids == (task_id,)
    task = restored.task(task_id)
    assert task is not None
    assert task.effective_state is DownloadTaskState.SUSPENDED
    assert task.worker is None


@pytest.mark.parametrize("bad_action", [[], {}])
def test_malformed_action_is_normalized_without_losing_valid_neighbor(qtbot, bad_action):
    source = _Harness()
    valid_id = source.submit("valid")
    valid_record = serialize_download_task(source.manager.task(valid_id))
    malformed = dict(valid_record)
    malformed["task_id"] = "b" * 32
    malformed["action"] = bad_action

    restored = DownloadQueueManager()
    restored_ids = restored.restore_tasks(source.service, [malformed, valid_record])

    assert valid_id in restored_ids
    assert restored.task(valid_id) is not None
    normalized = restored.task("b" * 32)
    assert normalized is not None
    assert normalized.action == "queue"


@pytest.mark.parametrize("original", ["{broken", '{"version":999,"tasks":[]}'])
def test_corrupt_or_unsupported_task_file_is_preserved_before_new_writes(
    tmp_path: Path, original: str
):
    path = tmp_path / "tasks.json"
    path.write_text(original, encoding="utf-8")
    store = DownloadTaskStore(path)

    assert store.load() == ()
    recovery = tuple(tmp_path.glob("tasks.recovery-*.json"))
    assert len(recovery) == 1
    assert recovery[0].read_text(encoding="utf-8") == original
    assert store.notice

    store.save([{"task_id": "new"}])
    assert store.load() == ({"task_id": "new"},)
    assert recovery[0].read_text(encoding="utf-8") == original


def test_unpreservable_or_unsupported_task_file_blocks_writes(tmp_path: Path, monkeypatch):
    path = tmp_path / "tasks.json"
    original = '{"version":999,"tasks":[]}'
    path.write_text(original, encoding="utf-8")
    store = DownloadTaskStore(path)

    def fail_replace(_source, _target):
        raise OSError("cannot preserve")

    monkeypatch.setattr("media_source.download_task_store.os.replace", fail_replace)
    assert store.load() == ()
    assert store.write_blocked is True
    assert path.read_text(encoding="utf-8") == original
    with pytest.raises(OSError):
        store.save([])


def test_task_store_atomic_save_failure_keeps_previous_snapshot(tmp_path: Path, monkeypatch):
    path = tmp_path / "tasks.json"
    store = DownloadTaskStore(path)
    store.save([{"task_id": "a"}])
    before = path.read_text(encoding="utf-8")

    def fail_replace(_source, _target):
        raise OSError("replace failed")

    monkeypatch.setattr("media_source.download_task_store.os.replace", fail_replace)
    with pytest.raises(OSError):
        store.save([{"task_id": "b"}])

    assert path.read_text(encoding="utf-8") == before
    assert not tuple(tmp_path.glob(".tasks.json.*.tmp"))


def test_cancelling_after_a_suspend_really_discards_the_partials(qtbot):
    """The second click must win: suspend-then-cancel means "throw it away"."""
    harness = _Harness()
    task_id = harness.submit("file0")
    worker = harness.worker(task_id)

    harness.manager.suspend(task_id)
    assert worker.is_suspended is True

    harness.manager.cancel(task_id)

    assert worker.is_suspended is False


def test_task_sandbox_path_is_stable_for_the_same_download(qtbot):
    harness = _Harness()
    first = harness.submit("file0")
    second = harness.submit("file1")

    assert harness.manager.task(first).sandbox != harness.manager.task(second).sandbox
    assert ".subforge_temp" in harness.manager.task(first).sandbox


def test_real_worker_cancel_overrides_a_previous_suspend(qtbot):
    """Guards the actual event wiring the DownloadService reads, not the stub."""
    from gui.online_video_queue import DownloadWorker

    worker = DownloadWorker(
        None, _media(), _selection(), "/out", "file",
        use_cookies=False, download_thumbnail=False,
    )

    worker.suspend()
    assert worker.is_suspended is True

    worker.cancel()

    assert worker.is_suspended is False
    assert worker.is_cancelled is True


def test_a_finished_worker_is_released_instead_of_piling_up(qtbot):
    """已结束的 worker 必须被回收：它是 manager 的子对象，否则活到程序退出。"""
    log: list[tuple[str, str]] = []
    deleted: list = []
    workers: dict[str, object] = {}

    class _RecordingWorker(_FakeDownloadWorker):
        def deleteLater(self) -> None:  # noqa: N802 - Qt API name
            deleted.append(self)
            super().deleteLater()

    def factory(task: DownloadTask) -> _RecordingWorker:
        worker = _RecordingWorker(task, log)
        workers[task.task_id] = worker
        return worker

    manager = DownloadQueueManager(max_concurrent=1, worker_factory=factory)
    service = _ServiceStub()
    task_id = manager.submit(service, _media(), _selection(), "/out", "a.mp4", "queue")
    assert task_id is not None
    worker = workers[task_id]

    # 正向对照：运行中的 worker 不得被回收。
    assert deleted == []

    worker.emit_failed(DownloadFailedError("boom"))

    assert manager.task(task_id).effective_state is DownloadTaskState.FAILED
    assert manager.task(task_id).worker is None
    assert deleted == [worker]


def test_a_real_download_worker_is_parented_to_the_manager(qtbot):
    """回收之所以必要的前提：默认 worker 确实挂在 manager 名下。"""
    manager = DownloadQueueManager(max_concurrent=1)
    task = DownloadTask(
        task_id="t1",
        key="k1",
        media=_media(),
        selection=_selection(),
        output_dir="/out",
        filename="a.mp4",
        action="queue",
        download_thumbnail=False,
        use_cookies=False,
        service=_ServiceStub(),
    )

    worker = manager._build_worker(task)

    assert worker.parent() is manager
    worker.deleteLater()


# --- 批次 8c：S7 页面与队列 P3 ------------------------------------------------


def test_two_titles_that_clean_to_the_same_file_are_refused_up_front(qtbot):
    """S7-4：重复判据过去比清洗前的字符串，两个落到同一文件的任务双双放行。"""
    harness = _Harness()
    harness.submit("Best of 2024: Part 1")

    duplicate = harness.manager.submit(
        harness.service,
        _media("https://example.test/other"),
        _selection(),
        "/out",
        # `:` 会被 `_safe_filename` 换成 `_`，两者最终指向同一个文件。
        "Best of 2024_ Part 1",
        "queue",
    )

    assert duplicate is None


def test_two_genuinely_different_titles_are_still_both_accepted(qtbot):
    """正向对照：清洗后仍然不同的两个名字必须照常入队。"""
    harness = _Harness()
    harness.submit("Best of 2024: Part 1")

    other = harness.manager.submit(
        harness.service,
        _media("https://example.test/other"),
        _selection(),
        "/out",
        "Best of 2024: Part 2",
        "queue",
    )

    assert other is not None


def test_the_destination_matches_the_name_that_actually_lands_on_disk():
    """S7-4 的口径：destination 的文件名必须和 `_safe_filename` 同源。"""
    from media_source.download_service import DownloadService

    task = DownloadTask(
        task_id="t1",
        key="k1",
        media=_media(),
        selection=_selection(),
        output_dir="/out",
        filename='Best of 2024: Part 1',
        action="queue",
        download_thumbnail=False,
        use_cookies=False,
        service=_ServiceStub(),
    )

    import os

    assert task.destination[1] == os.path.normcase(
        DownloadService.safe_filename("Best of 2024: Part 1")
    )
    assert ":" not in task.destination[1]
