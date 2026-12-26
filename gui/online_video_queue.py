"""Concurrent download scheduling for the online-video page.

Owns the task list and the slot accounting that ``OnlineVideoPage`` used to lack:
the page held a single ``_download_worker`` field, so a second download was
physically impossible.  Kept out of ``media_source/`` because that layer stays
framework-free, and out of the page itself so it can be unit-tested without
constructing the real services.

Pause semantics follow FluentYTDL: a *running* task that is paused keeps its
concurrency slot (its yt-dlp process is alive, merely gated), while pausing a
*queued* task removes it from scheduling entirely and frees nothing because it
never occupied a slot.
"""

from __future__ import annotations

import os
import statistics
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from threading import Event
from typing import Callable, Iterable, Iterator

from PyQt5.QtCore import QObject, QThread, QTimer, pyqtSignal as Signal

from core.redaction import redact_text
from media_source.download_service import DownloadService
from media_source.errors import CancelledError, MediaSourceError
from media_source.models import (
    DownloadResult,
    DownloadSelection,
    MediaFormat,
    MediaInfo,
    ProgressInfo,
    SubtitleTrack,
)
from media_source.size_estimator import estimate_selection_size


class DownloadWorker(QThread):
    """Run one ``DownloadService.download`` call off the GUI thread."""

    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(object)
    paused = Signal()
    resumed = Signal()

    def __init__(
        self,
        service: DownloadService,
        media: MediaInfo,
        selection: DownloadSelection,
        output_dir: str,
        filename: str,
        *,
        use_cookies: bool,
        download_thumbnail: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._media = media
        self._selection = selection
        self._output_dir = output_dir
        self._filename = filename
        self._use_cookies = use_cookies
        self._download_thumbnail = download_thumbnail
        self._cancel_event = Event()
        self._pause_event = Event()
        self._pause_event.set()
        self._preserve_partials = Event()

    def pause(self) -> None:
        if self._cancel_event.is_set():
            return
        self._pause_event.clear()
        self.paused.emit()

    def resume(self) -> None:
        if self._cancel_event.is_set():
            return
        self._pause_event.set()
        self.resumed.emit()

    @property
    def is_paused(self) -> bool:
        return not self._pause_event.is_set() and not self._cancel_event.is_set()

    @property
    def is_cancelled(self) -> bool:
        """True once the user asked to stop, even if the commit had already run."""
        return self._cancel_event.is_set()

    @property
    def is_suspended(self) -> bool:
        """True when the stop was the resumable kind rather than a discard."""
        return self._preserve_partials.is_set() and self._cancel_event.is_set()

    def cancel(self) -> None:
        # Clearing the preserve flag makes a cancel that follows a suspend mean
        # what it says: the sandbox goes. Leaving it set kept the bytes on disk
        # while every caller recorded the task as discarded -- residue nothing
        # would ever account for.
        self._preserve_partials.clear()
        self._stop()

    def suspend(self) -> None:
        """Stop yt-dlp but keep the sandbox's .part files for a later resume.

        This is the manual break-point stop: unlike ``pause`` it releases the
        process (and therefore the concurrency slot and the socket), and unlike
        ``cancel`` it leaves every downloaded byte on disk.
        """
        self._preserve_partials.set()
        self._stop()

    def _stop(self) -> None:
        # Wake a possibly pause-gated reader thread first, otherwise stopping
        # while paused would hang instead of terminating the process tree.
        self._pause_event.set()
        self._cancel_event.set()

    def suspend_for_shutdown(self) -> None:
        """Same contract as ``suspend``; kept as the name the teardown path uses."""
        self.suspend()

    def run(self) -> None:
        try:
            self.completed.emit(
                self._service.download(
                    self._media,
                    self._selection,
                    self._output_dir,
                    self._filename,
                    on_progress=self.progress.emit,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    preserve_partials=self._preserve_partials,
                    use_cookies=self._use_cookies,
                    download_thumbnail=self._download_thumbnail,
                )
            )
        except Exception as error:
            self.failed.emit(error)


class DownloadTaskState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    SUSPENDED = "suspended"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# SUSPENDED is terminal in the scheduling sense -- no worker, no slot -- but it
# is the one terminal state that still owns bytes on disk, so it is excluded
# from "clear finished" and its sandbox is only deleted on an explicit remove.
TERMINAL_STATES = frozenset({
    DownloadTaskState.COMPLETED,
    DownloadTaskState.FAILED,
    DownloadTaskState.CANCELLED,
    DownloadTaskState.SUSPENDED,
})


class DownloadEstimateState(str, Enum):
    ESTIMATING = "estimating"
    READY = "ready"
    TOO_SLOW = "too_slow"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True, slots=True)
class DownloadProgressEstimate:
    speed_bytes_per_second: float | None = None
    eta_seconds: float | None = None
    state: DownloadEstimateState = DownloadEstimateState.ESTIMATING
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    total_bytes_is_estimate: bool = False
    percent: float | None = None


class _DownloadProgressEstimator:
    """Aggregate streams and turn noisy byte samples into display values."""

    WINDOW_SECONDS = 10.0
    MIN_SAMPLE_SECONDS = 1.0
    MIN_ESTIMATED_SPEED = 1024.0
    DISCONNECTED_AFTER_SECONDS = 5.0
    # Before the first byte arrives yt-dlp is still extracting metadata, picking
    # formats and opening the connection; that handshake routinely outlasts the
    # mid-download silence budget, so it gets a budget of its own.
    CONNECTING_AFTER_SECONDS = 30.0

    def __init__(
        self,
        expected_total_bytes: int | None = None,
        expected_total_is_estimate: bool = False,
        expected_stream_count: int = 1,
    ) -> None:
        self._expected_total_bytes = expected_total_bytes
        self._expected_total_is_estimate = expected_total_is_estimate
        self._expected_stream_count = max(1, expected_stream_count)
        self._rates: deque[tuple[float, float]] = deque()
        self._stable_speed: float | None = None
        self._rate_anchor: tuple[float, int] | None = None
        self._stream_downloaded: dict[str, int] = {}
        self._stream_totals: dict[str, int] = {}
        self._stream_total_estimates: dict[str, bool] = {}
        self._fallback_eta: float | None = None
        self._started_at: float | None = None
        self._last_data_at: float | None = None

    def reset(self, now: float | None = None) -> DownloadProgressEstimate:
        self._rates.clear()
        self._stable_speed = None
        self._rate_anchor = None
        self._stream_downloaded.clear()
        self._stream_totals.clear()
        self._stream_total_estimates.clear()
        self._fallback_eta = None
        self._started_at = now
        self._last_data_at = None
        return self._estimate()

    def resume(self, now: float) -> DownloadProgressEstimate:
        # Time spent intentionally paused must not be mistaken for a disconnect,
        # and reopening the connection costs as much as the initial handshake --
        # so resuming re-enters the connecting budget rather than the stall one.
        self._started_at = now
        self._last_data_at = None
        self._rate_anchor = (now, self._aggregate_downloaded())
        return self.snapshot(now)

    def consume(self, progress: ProgressInfo, now: float) -> DownloadProgressEstimate:
        if self._started_at is None:
            self._started_at = now

        downloaded = progress.downloaded_bytes
        if downloaded is not None:
            stream_key = progress.filename or "download"
            previous_stream_bytes = self._stream_downloaded.get(stream_key)
            if previous_stream_bytes is not None and downloaded < previous_stream_bytes:
                if not progress.filename:
                    # Without a stream identity a counter reset cannot safely be
                    # distinguished from a retry, so restart rather than overcount.
                    return self.reset(now)
                self._rates.clear()
                self._stable_speed = None
                self._rate_anchor = None
            before = self._aggregate_downloaded()
            self._stream_downloaded[stream_key] = downloaded
            if progress.total_bytes is not None:
                self._stream_totals[stream_key] = progress.total_bytes
                self._stream_total_estimates[stream_key] = progress.total_bytes_is_estimate
            aggregate = self._aggregate_downloaded()
            if aggregate > before:
                self._last_data_at = now
            self._record_rate(now, aggregate)

        candidate_speed = self._robust_speed()
        if candidate_speed is None and downloaded is None:
            raw_speed = progress.speed_bytes_per_second
            if raw_speed is not None and raw_speed >= 0:
                candidate_speed = raw_speed
                if raw_speed > 0:
                    self._last_data_at = now
        if candidate_speed is not None:
            self._stable_speed = candidate_speed
        self._fallback_eta = progress.eta_seconds
        return self.snapshot(now)

    def snapshot(self, now: float) -> DownloadProgressEstimate:
        activity_at = self._last_data_at
        threshold = self.DISCONNECTED_AFTER_SECONDS
        if activity_at is None:
            # Nothing has arrived yet, so the silence means "not started" rather
            # than "stalled": judge it against the connecting budget instead of
            # accusing every freshly launched task of a dropped network.
            activity_at = self._started_at
            threshold = self.CONNECTING_AFTER_SECONDS
        if activity_at is not None and now - activity_at >= threshold:
            return self._estimate(DownloadEstimateState.DISCONNECTED)
        if self._stable_speed is None:
            return self._estimate()
        if self._stable_speed < self.MIN_ESTIMATED_SPEED:
            return self._estimate(DownloadEstimateState.TOO_SLOW)
        eta = self._target_eta()
        return self._estimate(
            DownloadEstimateState.READY if eta is not None else DownloadEstimateState.ESTIMATING,
            eta,
        )

    def _record_rate(self, now: float, aggregate: int) -> None:
        if self._rate_anchor is None:
            self._rate_anchor = (now, aggregate)
            return
        anchor_time, anchor_bytes = self._rate_anchor
        elapsed = now - anchor_time
        if elapsed < self.MIN_SAMPLE_SECONDS:
            return
        if aggregate >= anchor_bytes:
            self._rates.append((now, (aggregate - anchor_bytes) / elapsed))
        self._rate_anchor = (now, aggregate)
        cutoff = now - self.WINDOW_SECONDS
        while self._rates and self._rates[0][0] < cutoff:
            self._rates.popleft()

    def _robust_speed(self) -> float | None:
        if not self._rates:
            return None
        values = sorted(rate for _timestamp, rate in self._rates)
        if len(values) % 2:
            return statistics.median(values)
        low = values[len(values) // 2 - 1]
        high = values[len(values) // 2]
        if self._stable_speed is None:
            return (low + high) / 2
        return min((low, high), key=lambda value: abs(value - self._stable_speed))

    def _target_eta(self) -> float | None:
        total, _estimated = self._display_total()
        if total is not None and self._stable_speed:
            remaining = max(0, total - self._aggregate_downloaded())
            return remaining / self._stable_speed
        if self._fallback_eta is not None:
            return max(0.0, self._fallback_eta)
        return None

    def _aggregate_downloaded(self) -> int:
        return sum(self._stream_downloaded.values())

    def _display_total(self) -> tuple[int | None, bool]:
        if len(self._stream_totals) >= self._expected_stream_count:
            return (
                sum(self._stream_totals.values()),
                any(self._stream_total_estimates.values()),
            )
        return self._expected_total_bytes, self._expected_total_is_estimate

    def _estimate(
        self,
        state: DownloadEstimateState = DownloadEstimateState.ESTIMATING,
        eta: float | None = None,
    ) -> DownloadProgressEstimate:
        total, estimated = self._display_total()
        downloaded = self._aggregate_downloaded() if self._stream_downloaded else None
        percent = None
        if downloaded is not None and total:
            percent = max(0.0, min(100.0, downloaded / total * 100))
        return DownloadProgressEstimate(
            speed_bytes_per_second=self._stable_speed,
            eta_seconds=eta,
            state=state,
            downloaded_bytes=downloaded,
            total_bytes=total,
            total_bytes_is_estimate=estimated,
            percent=percent,
        )


def _selected_download_size(
    media: MediaInfo,
    selection: DownloadSelection,
) -> tuple[int | None, bool, int]:
    """The pre-download total, plus how many streams have to report progress."""
    selected_ids = tuple(
        format_id
        for format_id in (selection.video_format_id, selection.audio_format_id)
        if format_id
    )
    total, estimated = estimate_selection_size(media, selection)
    return total, estimated, max(1, len(selected_ids))


@dataclass
class DownloadTask:
    """Mutable per-task record; only ever touched on the GUI thread."""

    task_id: str
    key: str
    media: MediaInfo
    selection: DownloadSelection
    output_dir: str
    filename: str
    action: str
    download_thumbnail: bool
    use_cookies: bool
    service: DownloadService
    worker: DownloadWorker | None = None
    started: bool = False
    queued_paused: bool = False
    suspend_requested: bool = False
    final_state: DownloadTaskState | None = None
    progress: ProgressInfo | None = None
    result: DownloadResult | None = None
    error: Exception | None = None
    persisted_error_summary: str = ""
    persisted_error_detail: str = ""
    needs_reparse: bool = False
    resumable_bytes: int = 0
    handoff_note: str = ""
    progress_estimate: DownloadProgressEstimate = field(default_factory=DownloadProgressEstimate)
    _progress_estimator: _DownloadProgressEstimator = field(
        init=False, repr=False
    )

    def __post_init__(self) -> None:
        total, estimated, stream_count = _selected_download_size(self.media, self.selection)
        self._progress_estimator = _DownloadProgressEstimator(
            total, estimated, stream_count
        )
        self.progress_estimate = self._progress_estimator.reset()

    @property
    def effective_state(self) -> DownloadTaskState:
        if self.final_state is not None:
            return self.final_state
        worker = self.worker
        if worker is None:
            return DownloadTaskState.PAUSED if self.queued_paused else DownloadTaskState.QUEUED
        # ``started`` closes the window where QThread.start() has returned but
        # isRunning() is still False; without it the scheduler would admit an
        # extra task into an already-occupied slot.
        if not self.started and not worker.isRunning():
            return DownloadTaskState.QUEUED
        return DownloadTaskState.PAUSED if worker.is_paused else DownloadTaskState.RUNNING

    @property
    def is_terminal(self) -> bool:
        return self.effective_state in TERMINAL_STATES

    @property
    def destination(self) -> tuple[str, str, str]:
        """Normalized (directory, filename) used to reject colliding submissions.

        文件名走 `DownloadService.safe_filename`，与真正落盘的名字（以及
        `task_key` 的续传键）同源；比清洗前的原始字符串会让两个最终指向同一个
        文件的任务双双通过这道防线。
        """
        directory = os.path.normcase(os.path.abspath(self.output_dir))
        # 字幕任务与同名的媒体任务落在不同的文件（``name.en.srt`` 对 ``name.mp4``），
        # 少了这一维，为同一个视频同时要视频和在线字幕会被当成重复提交而拒掉。
        kind = "subtitle" if self.selection.subtitle_only else "media"
        return (
            directory,
            os.path.normcase(DownloadService.safe_filename(self.filename.strip())),
            kind,
        )

    @property
    def sandbox(self) -> str:
        """Path of the .part sandbox this task resumes from, resumable or not."""
        return str(
            DownloadService.task_sandbox(
                self.output_dir, self.media, self.selection, self.filename
            )
        )

    def refresh_resumable_bytes(self) -> int:
        """Re-probe the sandbox after a stop, so the row can quote a real number."""
        try:
            self.resumable_bytes = self.service.probe_resumable_bytes(
                self.output_dir, self.media, self.selection, self.filename
            )
        except OSError:
            self.resumable_bytes = 0
        return self.resumable_bytes


def serialize_download_task(task: DownloadTask) -> dict[str, object]:
    """Return restart-safe task parameters without expiring or secret URLs."""
    media = task.media
    progress = task.progress
    return {
        "task_id": task.task_id,
        "state": task.effective_state.value,
        "source_url": media.source_url,
        "media_id": media.media_id,
        "title": media.title,
        "duration_seconds": media.duration_seconds,
        "uploader": media.uploader,
        # Stream and subtitle URLs are deliberately omitted. yt-dlp's URLs are
        # short lived and may contain signed query values; the page URL is
        # reparsed before a restored task is allowed to resume.
        "formats": [
            {
                "format_id": item.format_id,
                "ext": item.ext,
                "protocol": item.protocol,
                "filesize": item.filesize,
                "filesize_is_estimate": item.filesize_is_estimate,
                "width": item.width,
                "height": item.height,
                "fps": item.fps,
                "tbr": item.tbr,
                "abr": item.abr,
                "vcodec": item.vcodec,
                "acodec": item.acodec,
                "language": item.language,
                "language_preference": item.language_preference,
                "format_note": item.format_note,
                "audio_kind": item.audio_kind,
            }
            for item in media.formats
        ],
        "subtitles": [
            {
                "language": item.language,
                "ext": item.ext,
                "name": item.name,
                "automatic": item.automatic,
            }
            for item in media.subtitles
        ],
        "selection": {
            "video_format_id": task.selection.video_format_id,
            "audio_format_id": task.selection.audio_format_id,
            "container": task.selection.container,
            "audio_only": task.selection.audio_only,
            "subtitle_only": task.selection.subtitle_only,
            "subtitle_languages": list(task.selection.subtitle_languages),
            "subtitle_automatic": task.selection.subtitle_automatic,
        },
        "output_dir": task.output_dir,
        "filename": task.filename,
        "action": task.action,
        "download_thumbnail": task.download_thumbnail,
        "use_cookies": task.use_cookies,
        "progress": (
            {
                "phase": progress.phase,
                "percent": progress.percent,
                "downloaded_bytes": progress.downloaded_bytes,
                "total_bytes": progress.total_bytes,
                "speed_bytes_per_second": progress.speed_bytes_per_second,
                "eta_seconds": progress.eta_seconds,
                "total_bytes_is_estimate": progress.total_bytes_is_estimate,
            }
            if progress is not None
            else None
        ),
        "error_summary": redact_text(
            task.persisted_error_summary
            or (str(task.error) if task.error is not None else "")
        ),
        "error_detail": redact_text(task.persisted_error_detail),
        "handoff_note": redact_text(task.handoff_note),
        "result_output_path": task.result.output_path if task.result is not None else "",
    }


def _restore_task(record: dict[str, object], service: DownloadService) -> DownloadTask | None:
    """Build a paused, URL-free task shell from one persisted mapping."""
    task_id = record.get("task_id")
    source_url = record.get("source_url")
    output_dir = record.get("output_dir")
    filename = record.get("filename")
    selection_value = record.get("selection")
    if not all(isinstance(value, str) and value for value in (task_id, source_url, output_dir, filename)):
        return None
    if not isinstance(task_id, str) or len(task_id) != 32 or any(
        character not in "0123456789abcdef" for character in task_id.lower()
    ):
        return None
    if not isinstance(selection_value, dict):
        return None

    def optional_int(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError, OverflowError):
            return None

    def optional_float(value: object) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError, OverflowError):
            return None

    formats_value = record.get("formats")
    formats: list[MediaFormat] = []
    if isinstance(formats_value, list):
        for item in formats_value:
            if not isinstance(item, dict) or not isinstance(item.get("format_id"), str):
                continue
            formats.append(
                MediaFormat(
                    format_id=item["format_id"],
                    url="",
                    ext=str(item.get("ext", "")),
                    protocol=str(item.get("protocol", "")),
                    filesize=optional_int(item.get("filesize")),
                    filesize_is_estimate=bool(item.get("filesize_is_estimate", False)),
                    width=optional_int(item.get("width")),
                    height=optional_int(item.get("height")),
                    fps=optional_float(item.get("fps")),
                    tbr=optional_float(item.get("tbr")),
                    abr=optional_float(item.get("abr")),
                    vcodec=str(item.get("vcodec", "none")),
                    acodec=str(item.get("acodec", "none")),
                    language=str(item.get("language", "")),
                    language_preference=optional_int(item.get("language_preference")),
                    format_note=str(item.get("format_note", "")),
                    audio_kind=str(item.get("audio_kind", "standard")),
                )
            )

    subtitles_value = record.get("subtitles")
    subtitles: list[SubtitleTrack] = []
    if isinstance(subtitles_value, list):
        for item in subtitles_value:
            if not isinstance(item, dict) or not isinstance(item.get("language"), str):
                continue
            subtitles.append(
                SubtitleTrack(
                    language=item["language"],
                    url="",
                    ext=str(item.get("ext", "")),
                    name=str(item.get("name", "")),
                    automatic=bool(item.get("automatic", False)),
                )
            )

    languages = selection_value.get("subtitle_languages", [])
    if not isinstance(languages, list):
        languages = []
    selection = DownloadSelection(
        video_format_id=(
            selection_value.get("video_format_id")
            if isinstance(selection_value.get("video_format_id"), str)
            else None
        ),
        audio_format_id=(
            selection_value.get("audio_format_id")
            if isinstance(selection_value.get("audio_format_id"), str)
            else None
        ),
        container=str(selection_value.get("container", "mp4")),
        audio_only=bool(selection_value.get("audio_only", False)),
        subtitle_only=bool(selection_value.get("subtitle_only", False)),
        subtitle_languages=tuple(
            value for value in languages if isinstance(value, str)
        ),
        subtitle_automatic=bool(selection_value.get("subtitle_automatic", False)),
    )
    media = MediaInfo(
        source_url=source_url,
        media_id=str(record.get("media_id", "")),
        title=str(record.get("title", "")),
        duration_seconds=optional_float(record.get("duration_seconds")),
        formats=tuple(formats),
        subtitles=tuple(subtitles),
        uploader=str(record.get("uploader", "")),
    )
    try:
        state = DownloadTaskState(str(record.get("state", "suspended")))
    except ValueError:
        state = DownloadTaskState.SUSPENDED
    if state in {DownloadTaskState.QUEUED, DownloadTaskState.RUNNING, DownloadTaskState.PAUSED}:
        state = DownloadTaskState.SUSPENDED
    action = record.get("action")
    if not isinstance(action, str) or action not in {"transcribe", "queue"}:
        action = "queue"
    task = DownloadTask(
        task_id=task_id,
        key=DownloadService.task_key(source_url, selection, filename),
        media=media,
        selection=selection,
        output_dir=output_dir,
        filename=filename,
        action=str(action),
        download_thumbnail=bool(record.get("download_thumbnail", True)),
        use_cookies=bool(record.get("use_cookies", True)),
        service=service,
        final_state=state,
        persisted_error_detail=redact_text(str(record.get("error_detail", ""))),
        needs_reparse=state is not DownloadTaskState.COMPLETED,
        persisted_error_summary=redact_text(str(record.get("error_summary", ""))),
        handoff_note=redact_text(str(record.get("handoff_note", ""))),
    )
    progress_value = record.get("progress")
    if isinstance(progress_value, dict):
        task.progress = ProgressInfo(
            phase=str(progress_value.get("phase", "download")),
            percent=optional_float(progress_value.get("percent")),
            downloaded_bytes=optional_int(progress_value.get("downloaded_bytes")),
            total_bytes=optional_int(progress_value.get("total_bytes")),
            speed_bytes_per_second=optional_float(
                progress_value.get("speed_bytes_per_second")
            ),
            eta_seconds=optional_float(progress_value.get("eta_seconds")),
            total_bytes_is_estimate=bool(
                progress_value.get("total_bytes_is_estimate", False)
            ),
        )
    task.refresh_resumable_bytes()
    result_path = record.get("result_output_path")
    if state is DownloadTaskState.COMPLETED and isinstance(result_path, str) and result_path:
        task.result = DownloadResult(result_path, selection, success=True)
    return task


class DownloadQueueManager(QObject):
    """Schedule download tasks over a bounded number of concurrent slots."""

    task_added = Signal(str)
    task_updated = Signal(str)
    task_completed = Signal(str, object)
    task_failed = Signal(str, object)
    task_removed = Signal(str)
    queue_drained = Signal()

    def __init__(
        self,
        *,
        max_concurrent: int = 3,
        worker_factory: Callable[[DownloadTask], DownloadWorker] | None = None,
        clock: Callable[[], float] = time.monotonic,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._tasks: dict[str, DownloadTask] = {}
        self._order: list[str] = []
        self._pending: deque[str] = deque()
        self._max_concurrent = max(1, int(max_concurrent))
        self._shutting_down = False
        #: Ids ``shutdown`` pulled out of ``_pending`` purely because the window
        #: was closing.  A refused close has to put them back, see
        #: :meth:`resume_after_aborted_close`.
        self._closing_dequeued: list[str] = []
        self._worker_factory = worker_factory or self._build_worker
        self._clock = clock
        self._estimate_timer = QTimer(self)
        self._estimate_timer.setInterval(1000)
        self._estimate_timer.timeout.connect(self._refresh_estimate_health)

    # ------------------------------------------------------------------ reads

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    def task(self, task_id: str) -> DownloadTask | None:
        return self._tasks.get(task_id)

    def tasks(self) -> Iterator[DownloadTask]:
        for task_id in self._order:
            yield self._tasks[task_id]

    def active_keys(self) -> frozenset[str]:
        return frozenset(
            task.key
            for task in self.tasks()
            if not task.is_terminal or task.worker is not None
        )

    def has_active(self) -> bool:
        return any(
            not task.is_terminal or task.worker is not None for task in self.tasks()
        )

    def counts(self) -> dict[DownloadTaskState, int]:
        counts = {state: 0 for state in DownloadTaskState}
        for task in self.tasks():
            counts[task.effective_state] += 1
        return counts

    def has_running_paused(self) -> bool:
        """True when a paused task is still holding a concurrency slot."""
        return any(
            task.worker is not None and task.effective_state is DownloadTaskState.PAUSED
            for task in self.tasks()
        )

    # ----------------------------------------------------------------- writes

    def submit(
        self,
        service: DownloadService,
        media: MediaInfo,
        selection: DownloadSelection,
        output_dir: str,
        filename: str,
        action: str,
        *,
        download_thumbnail: bool = True,
        use_cookies: bool = True,
    ) -> str | None:
        """Queue one download; returns ``None`` when it duplicates a live task.

        Two tasks sharing a ``task_key`` would share one sandbox and corrupt each
        other's .part files, and two tasks landing on the same output path would
        race in ``_commit_artifacts``; both are refused up front rather than
        silently renamed.
        """
        key = DownloadService.task_key(media.source_url, selection, filename)
        task = DownloadTask(
            task_id=uuid.uuid4().hex,
            key=key,
            media=media,
            selection=selection,
            output_dir=output_dir,
            filename=filename,
            action=action,
            download_thumbnail=download_thumbnail,
            use_cookies=use_cookies,
            service=service,
        )
        destination = task.destination
        for existing in self.tasks():
            if existing.is_terminal and existing.worker is None:
                continue
            if existing.key == key or existing.destination == destination:
                return None
        task.refresh_resumable_bytes()
        self._tasks[task.task_id] = task
        self._order.append(task.task_id)
        self._pending.append(task.task_id)
        self.task_added.emit(task.task_id)
        self._pump()
        return task.task_id

    def restore_tasks(
        self,
        service: DownloadService,
        records: Iterable[dict[str, object]],
    ) -> tuple[str, ...]:
        """Restore task rows without scheduling or starting any worker."""
        restored: list[str] = []
        for record in records:
            task = _restore_task(record, service)
            if task is None or task.task_id in self._tasks:
                continue
            self._tasks[task.task_id] = task
            self._order.append(task.task_id)
            restored.append(task.task_id)
            self.task_added.emit(task.task_id)
        return tuple(restored)

    def pause(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return
        if task.worker is not None:
            task.worker.pause()          # keeps its slot, same as FluentYTDL
        else:
            self._discard_pending(task_id)
            task.queued_paused = True
        self.task_updated.emit(task_id)

    def resume(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return
        if task.worker is not None:
            task.worker.resume()
        elif task.queued_paused:
            task.queued_paused = False
            self._pending.append(task_id)
            self._pump()
        self.task_updated.emit(task_id)

    def suspend(self, task_id: str) -> bool:
        """Stop a task at its break point, keeping every downloaded byte.

        The counterpart to ``pause``: pausing gates a live yt-dlp and keeps its
        slot, suspending ends the process and frees the slot for the next task
        while the sandbox survives for a later ``retry``.
        """
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return False
        task.suspend_requested = True
        if task.worker is not None:
            task.worker.suspend()
            self.task_updated.emit(task_id)
            return True
        # A queued task owns no process, so there is nothing to stop -- but it
        # may still sit on top of an earlier run's .part files, which is exactly
        # what the user is asking to keep.
        self._discard_pending(task_id)
        task.queued_paused = False
        task.final_state = DownloadTaskState.SUSPENDED
        task.refresh_resumable_bytes()
        self.task_updated.emit(task_id)
        self._pump()
        self._emit_drained_if_idle()
        return True

    def cancel(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return
        task.suspend_requested = False
        if task.worker is not None:
            task.worker.cancel()
            self.task_updated.emit(task_id)
            return
        self._discard_pending(task_id)
        task.queued_paused = False
        task.final_state = DownloadTaskState.CANCELLED
        self.task_updated.emit(task_id)
        self._pump()
        self._emit_drained_if_idle()

    def retry(
        self,
        task_id: str,
        *,
        use_cookies: bool | None = None,
        service: DownloadService | None = None,
    ) -> bool:
        """Re-queue a finished task with a fresh worker (a stopped QThread cannot restart).

        ``service`` rebinds the task to the caller's current ``DownloadService``.
        Terminal tasks outlive a settings rebuild, and their captured service has
        already been ``close()``d with its atexit hook unregistered -- retrying
        against it would both ignore the new settings and revive a POT provider
        that nothing is left to stop.
        """
        task = self._tasks.get(task_id)
        if task is None or not task.is_terminal:
            return False
        # A terminal result can be emitted just before QThread.finished. Keep
        # the old worker attached until it has fully exited; replacing it here
        # would let late signals mutate the new run and share its sandbox.
        if task.worker is not None:
            return False
        if task.needs_reparse:
            return False
        # ``submit`` permits a new task after a terminal one. A suspended task
        # can therefore share its sandbox with a newer live task; restarting the
        # old row as well would give two yt-dlp processes the same .part files
        # and output destination.
        if any(
            other.task_id != task_id
            and (not other.is_terminal or other.worker is not None)
            and (other.key == task.key or other.destination == task.destination)
            for other in self.tasks()
        ):
            return False
        if service is not None:
            task.service = service
        if use_cookies is not None:
            task.use_cookies = use_cookies
        task.final_state = None
        task.worker = None
        task.started = False
        task.queued_paused = False
        task.suspend_requested = False
        task.progress = None
        task.progress_estimate = task._progress_estimator.reset()
        task.result = None
        task.error = None
        task.persisted_error_summary = ""
        task.persisted_error_detail = ""
        task.handoff_note = ""
        task.refresh_resumable_bytes()
        self._pending.append(task_id)
        self.task_updated.emit(task_id)
        self._pump()
        return True

    def update_media(
        self,
        task_id: str,
        media: MediaInfo,
        *,
        selection: DownloadSelection | None = None,
    ) -> None:
        """Rebind a task to freshly parsed media, e.g. after a re-parse-then-retry.

        ``selection`` must be supplied whenever the re-parse changed the format
        IDs: keeping the old ones would make ``validate_selection`` reject the
        retry before yt-dlp ever runs, so the recovery action would never
        actually recover.
        """
        task = self._tasks.get(task_id)
        if task is None:
            return
        task.media = media
        task.needs_reparse = False
        if selection is not None:
            task.selection = selection
        total, estimated, stream_count = _selected_download_size(media, task.selection)
        task._progress_estimator = _DownloadProgressEstimator(
            total, estimated, stream_count
        )
        task.progress_estimate = task._progress_estimator.reset()
        task.key = DownloadService.task_key(media.source_url, task.selection, task.filename)
        self.task_updated.emit(task_id)

    def remove(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        if task is None or not task.is_terminal or task.worker is not None:
            return False
        self._discard_pending(task_id)
        del self._tasks[task_id]
        self._order.remove(task_id)
        self.task_removed.emit(task_id)
        return True

    def remove_finished(self) -> None:
        """Clear only successful rows; failed and resumable rows stay managed."""
        for task_id in [
            task.task_id
            for task in self.tasks()
            if task.effective_state is DownloadTaskState.COMPLETED
        ]:
            self.remove(task_id)

    def pause_all(self) -> None:
        for task in list(self.tasks()):
            if not task.is_terminal and task.effective_state is not DownloadTaskState.PAUSED:
                self.pause(task.task_id)

    def resume_all(self) -> None:
        for task in list(self.tasks()):
            if task.effective_state is DownloadTaskState.PAUSED:
                self.resume(task.task_id)

    def set_max_concurrent(self, value: int) -> None:
        """Raising admits queued tasks at once; lowering is lazy and never preempts."""
        self._max_concurrent = max(1, int(value))
        self._pump()

    def shutdown(self, timeout_ms: int = 5000) -> list[DownloadTask]:
        """Signal every worker first, then wait, so teardown is not N x timeout.

        Returns *every* task, not only the ones that were running: a queued task
        can be sitting on an earlier run's ``.part`` files, and a resumed task
        that has not been admitted yet owns bytes nobody else is tracking. The
        caller records them; recording a task whose sandbox does not exist is a
        no-op, so over-reporting here is free and under-reporting leaks.
        """
        self._shutting_down = True
        self._estimate_timer.stop()
        self._closing_dequeued.extend(self._pending)
        self._pending.clear()
        running = [task for task in self.tasks() if task.worker is not None]
        for task in running:
            if task.worker.is_cancelled and not task.suspend_requested:
                # Already winding down from a cancel: re-arming the preserve flag
                # would quietly resurrect the bytes the user just discarded.
                continue
            task.suspend_requested = True
            task.worker.suspend_for_shutdown()
        deadline = time.monotonic() + timeout_ms / 1000
        for task in running:
            worker = task.worker
            if worker is not None:
                worker.wait(max(1, int((deadline - time.monotonic()) * 1000)))
        return list(self.tasks())

    def resume_after_aborted_close(self) -> tuple[str, ...]:
        """Undo a ``shutdown`` whose close was refused, and re-admit its queue.

        Same defect as ``gui/bili_upload_queue.py``: ``closeEvent`` is allowed to
        poll ``shutdown()`` and then keep the window alive, but nothing ever
        cleared ``_shutting_down``, so ``submit`` and ``_pump`` stayed dead for
        the rest of the session.  Tasks that were merely waiting for a slot go
        back into the queue in their original order; a task that has since been
        cancelled, suspended or removed is left alone.

        Returns the ids that were re-admitted.  Idempotent.
        """
        if not self._shutting_down:
            return ()
        self._shutting_down = False
        restored: list[str] = []
        for task_id in self._closing_dequeued:
            task = self._tasks.get(task_id)
            if task is None or task.is_terminal or task.worker is not None:
                continue
            if task_id in self._pending:
                continue
            self._pending.append(task_id)
            restored.append(task_id)
        self._closing_dequeued.clear()
        for task_id in restored:
            self.task_updated.emit(task_id)
        self._pump()
        return tuple(restored)

    # ------------------------------------------------------------- scheduling

    def _occupied_slots(self) -> int:
        return sum(
            1
            for task in self.tasks()
            if task.worker is not None
            and task.effective_state in {DownloadTaskState.RUNNING, DownloadTaskState.PAUSED}
        )

    def _pump(self) -> None:
        if self._shutting_down:
            return
        while self._occupied_slots() < self._max_concurrent and self._pending:
            self._launch(self._pending.popleft())

    def _discard_pending(self, task_id: str) -> None:
        try:
            self._pending.remove(task_id)
        except ValueError:
            pass

    def _build_worker(self, task: DownloadTask) -> DownloadWorker:
        return DownloadWorker(
            task.service,
            task.media,
            task.selection,
            task.output_dir,
            task.filename,
            use_cookies=task.use_cookies,
            download_thumbnail=task.download_thumbnail,
            parent=self,
        )

    def _launch(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return
        worker = self._worker_factory(task)
        task.worker = worker
        task.started = True
        task.queued_paused = False
        task.progress_estimate = task._progress_estimator.reset(self._clock())
        worker.progress.connect(partial(self._on_progress, task_id))
        worker.completed.connect(partial(self._on_completed, task_id))
        worker.failed.connect(partial(self._on_failed, task_id))
        # 绑定 worker 本身：_on_finished 要回收「真正结束的那个」worker，
        # 重试场景下 task.worker 可能已经换成新的了。
        worker.finished.connect(partial(self._on_finished, task_id, worker))
        worker.paused.connect(partial(self.task_updated.emit, task_id))
        worker.resumed.connect(partial(self._on_resumed, task_id))
        worker.start()
        if not self._estimate_timer.isActive():
            self._estimate_timer.start()
        self.task_updated.emit(task_id)

    def _on_progress(self, task_id: str, progress: ProgressInfo) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        task.progress = progress
        if progress.phase == "download":
            task.progress_estimate = task._progress_estimator.consume(progress, self._clock())
            if not self._estimate_timer.isActive():
                self._estimate_timer.start()
        self.task_updated.emit(task_id)

    def _on_resumed(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        task.progress_estimate = task._progress_estimator.resume(self._clock())
        if not self._estimate_timer.isActive():
            self._estimate_timer.start()
        self.task_updated.emit(task_id)

    def _refresh_estimate_health(self) -> None:
        now = self._clock()
        has_monitored_download = False
        for task in self.tasks():
            if task.effective_state is not DownloadTaskState.RUNNING:
                continue
            if task.progress is not None and task.progress.phase != "download":
                continue
            has_monitored_download = True
            estimate = task._progress_estimator.snapshot(now)
            if estimate != task.progress_estimate:
                task.progress_estimate = estimate
                self.task_updated.emit(task.task_id)
        if not has_monitored_download:
            self._estimate_timer.stop()

    def _on_completed(self, task_id: str, result: DownloadResult) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.final_state is not None:
            # A task settles exactly once: a late signal from a worker that has
            # already reported cancellation or failure must not flip it back.
            return
        task.result = result
        worker = task.worker
        if worker is not None and getattr(worker, "is_cancelled", False):
            # The commit is atomic: once it starts it finishes, so a cancel that
            # lands during it cannot un-write the file.  Report what actually
            # happened -- the task is cancelled and the file is on disk -- and
            # never hand it on to Whisper.
            task.final_state = DownloadTaskState.CANCELLED
            task.handoff_note = (
                "下载已完成后才停止（文件已保存到下载目录）"
                if task.suspend_requested
                else "已取消（文件已保存到下载目录）"
            )
            task.suspend_requested = False
            self.task_updated.emit(task_id)
            return
        task.final_state = (
            DownloadTaskState.COMPLETED if result.success else DownloadTaskState.FAILED
        )
        self.task_completed.emit(task_id, result)

    def _on_failed(self, task_id: str, error: object) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.final_state is not None:
            return
        task.error = error if isinstance(error, Exception) else None
        summary = str(error) if isinstance(error, Exception) else "下载失败。"
        detail = ""
        if isinstance(error, MediaSourceError):
            detail = error.detail
        elif isinstance(error, Exception):
            detail = str(error)
        task.persisted_error_summary = redact_text(summary)
        task.persisted_error_detail = redact_text(detail)
        # A user cancellation surfaces as CancelledError; reporting it as a
        # failure is what the single-task page used to do wrong.
        worker = task.worker
        cancelled = isinstance(error, CancelledError) or (
            worker is not None and getattr(worker, "is_cancelled", False)
        )
        if cancelled and task.suspend_requested:
            # The .part files were kept on purpose: this is a break point the
            # user can resume from, not a discarded download.
            task.final_state = DownloadTaskState.SUSPENDED
            task.error = None
            task.refresh_resumable_bytes()
        else:
            task.final_state = (
                DownloadTaskState.CANCELLED if cancelled else DownloadTaskState.FAILED
            )
        self.task_failed.emit(task_id, error)

    def _on_finished(self, task_id: str, worker: object | None = None) -> None:
        task = self._tasks.get(task_id)
        if worker is None and task is not None:
            worker = task.worker
        if (
            task is not None
            and worker is not None
            and task.worker is not None
            and task.worker is not worker
        ):
            # A stale QThread.finished signal must never detach or settle a
            # newer worker that owns the same task id.
            deleter = getattr(worker, "deleteLater", None)
            if callable(deleter):
                deleter()
            return
        if task is not None:
            task.worker = None
            task.started = False
            if task.final_state is None:
                # A worker that died without reporting anything still honoured
                # the preserve flag, so a requested suspend stays resumable.
                if task.suspend_requested:
                    task.final_state = DownloadTaskState.SUSPENDED
                    task.refresh_resumable_bytes()
                else:
                    task.final_state = DownloadTaskState.FAILED
            self.task_updated.emit(task_id)
        # ``task.worker = None`` 只放掉 DownloadTask 这一侧的引用；worker 是本
        # manager 的 QObject 子对象，父子关系会把它（连同 MediaInfo/selection/
        # service 的强引用和一个已结束线程的句柄）钉到程序退出。QThread.finished
        # 已经发出，线程确实结束了，此处 deleteLater 是安全的回收点。
        deleter = getattr(worker, "deleteLater", None)
        if callable(deleter):
            deleter()
        if not any(
            item.effective_state is DownloadTaskState.RUNNING for item in self.tasks()
        ):
            self._estimate_timer.stop()
        if self._shutting_down:
            return
        self._pump()
        self._emit_drained_if_idle()

    def _emit_drained_if_idle(self) -> None:
        if not self.has_active():
            self.queue_drained.emit()


# --------------------------------------------------------------- formatting


# yt-dlp's own phase token, kept verbatim by DownloadService so the merger can
# recognise it; only the UI needs it in Chinese.
_PHASE_LABELS = {"download": "下载中"}


def format_duration(duration: float | None) -> str:
    if duration is None:
        return "-"
    seconds = int(duration)
    return f"{seconds // 60}:{seconds % 60:02d}"


def format_speed(value: float | None) -> str:
    return f"{value / 1024 / 1024:.2f} MiB/s" if value is not None else "-"


def format_eta(value: float | None) -> str:
    if value is None:
        return "-"
    seconds = max(0, int(round(value)))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分钟" if seconds == 0 else f"{minutes} 分 {seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时" if minutes == 0 else f"{hours} 小时 {minutes} 分钟"


def format_bytes(value: int | float | None) -> str:
    if not value:
        return "0 B"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def format_size_estimate(size: int | None, is_estimate: bool) -> str:
    """Render a pre-download size, keeping "unknown" distinct from "0 B"."""
    if size is None:
        return "未知"
    return f"约 {format_bytes(size)}" if is_estimate else format_bytes(size)


def _subtitle_badge(selection: DownloadSelection) -> str:
    languages = "/".join(selection.subtitle_languages) or "-"
    return f"字幕 {languages}{'（自动）' if selection.subtitle_automatic else ''}"


def selection_badge(media: MediaInfo, selection: DownloadSelection) -> str:
    """Short quality tag such as ``1080p mp4``、``音频 m4a``、``字幕 en``。

    带在线字幕的媒体任务两样都下，徽标也就两样都写：``1080p mp4 + 字幕 en``。
    """
    if selection.subtitle_only:
        return _subtitle_badge(selection)
    if selection.audio_only:
        badge = f"音频 {selection.container}"
    else:
        formats = {item.format_id: item for item in media.formats}
        video = formats.get(selection.video_format_id or "")
        quality = f"{video.height}p" if video is not None and video.height else "视频"
        badge = f"{quality} {selection.container}"
    if selection.wants_subtitles:
        badge += f" + {_subtitle_badge(selection)}"
    return badge


def progress_summary(
    progress: ProgressInfo | None,
    estimate: DownloadProgressEstimate | None = None,
) -> str:
    phase = "下载中" if progress is None else (
        _PHASE_LABELS.get(progress.phase, progress.phase) or "下载中"
    )
    if progress is not None and progress.phase != "download" and progress.percent is None:
        # A postprocessor that ran before any bytes arrived -- yt-dlp converts the
        # thumbnail up front -- carries no numbers to merge. Say the task is still
        # getting started instead of letting a "完成"-suffixed step headline a row
        # that is in fact downloading.
        return f"准备中 · {phase}"
    parts = [phase]
    percent = estimate.percent if estimate is not None else None
    if percent is None and progress is not None:
        percent = progress.percent
    if percent is not None:
        parts.append(f"{percent:.1f}%")
    if estimate is None:
        if progress is not None and progress.speed_bytes_per_second is not None:
            parts.append(format_speed(progress.speed_bytes_per_second))
        if progress is not None and progress.eta_seconds is not None:
            parts.append(f"剩余 {format_eta(progress.eta_seconds)}")
        return " · ".join(parts)
    if estimate.total_bytes is not None:
        total = format_bytes(estimate.total_bytes)
        qualifier = "约 " if estimate.total_bytes_is_estimate else ""
        if estimate.downloaded_bytes is None:
            parts.append(f"总大小{qualifier}{total}")
        else:
            parts.append(
                f"已下载 {format_bytes(estimate.downloaded_bytes)} / 总大小{qualifier}{total}"
            )
    if estimate.state is DownloadEstimateState.DISCONNECTED:
        parts.append("网络中断")
    elif estimate.state is DownloadEstimateState.TOO_SLOW:
        parts.append("速度过慢，无法估计")
    elif estimate.state is DownloadEstimateState.ESTIMATING:
        if estimate.speed_bytes_per_second is not None:
            parts.append(format_speed(estimate.speed_bytes_per_second))
        parts.append("正在估计剩余时间…")
    else:
        if estimate.speed_bytes_per_second is not None:
            parts.append(format_speed(estimate.speed_bytes_per_second))
        parts.append(f"预计剩余 {format_eta(estimate.eta_seconds)}")
    return " · ".join(parts)
