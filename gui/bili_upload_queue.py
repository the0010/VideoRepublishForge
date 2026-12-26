"""Stage-aware scheduling and cancellation for bilibili uploads.

The queue belongs to the GUI layer because its workers use Qt.  ``media_sink``
remains framework-independent and continues to own each individual upload.
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from dataclasses import dataclass
from enum import Enum
from functools import partial
from threading import Event
from typing import Callable, Iterator

from PyQt5.QtCore import QObject, QThread, pyqtSignal as Signal

from media_sink.errors import CancelledError
from media_sink.models import (
    ArchiveMeta,
    UploadProgress,
    UploadResult,
    UploadResume,
    UploadSelection,
)
from media_sink.upload_service import PHASE_TRANSCODE, UploadService

#: The one sentence describing "the archive may already be live".  Stored on the
#: task rather than composed in the dialog so the queue, the failure details and
#: the reconfirmation prompt cannot drift apart.
PUBLISHED_UNKNOWN_HINT = (
    "上次失败发生在稿件提交之后，B 站可能已经接收并发布了这条稿件。"
    "请先到 B 站创作中心核查是否已有对应稿件；未经核查直接重投可能产生重复稿件。"
)


def _account_of(service: object) -> str:
    """The service's current account fingerprint, or ``""`` when it has none.

    Never raises and never inspects cookies: a service stub in a test, or a
    credential that cannot be read, simply yields no binding.
    """
    reader = getattr(service, "account_identity", None)
    if not callable(reader):
        return ""
    try:
        return str(reader() or "")
    except Exception:  # noqa: BLE001 - queuing must not fail over an unreadable credential
        return ""


class UploadWorker(QThread):
    """Run one ``UploadService.upload`` call outside the GUI thread."""

    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(object)

    def __init__(
        self,
        service: UploadService,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        resume: UploadResume | None = None,
        expected_account: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.meta = meta
        self.selection = selection
        #: Parts a previous attempt already uploaded, so a retry that only fixes
        #: metadata skips the transfer.  ``None`` for a first attempt.
        self.resume = resume
        #: The non-sensitive account fingerprint recorded when the user confirmed
        #: this submission.  Handed to the service so it can refuse to publish
        #: under a credential that was swapped while the task sat in the queue.
        self.expected_account = expected_account
        self._cancel_event = Event()

    def cancel(self) -> None:
        """Request cooperative cancellation of the current upload."""
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        try:
            result = self.service.upload(
                self.meta,
                self.selection,
                on_progress=self.progress.emit,
                cancel_event=self._cancel_event,
                resume=self.resume,
                expected_account=self.expected_account,
            )
        except Exception as error:
            self.failed.emit(error)
        else:
            self.completed.emit(result)


class UploadTaskState(str, Enum):
    #: Saved by the user but never scheduled: it leaves this state only through
    #: :meth:`UploadQueueManager.promote_draft`, behind a second confirmation.
    DRAFT = "draft"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {
        UploadTaskState.COMPLETED,
        UploadTaskState.FAILED,
        UploadTaskState.CANCELLED,
    }
)


@dataclass
class UploadTask:
    """Mutable upload state owned and updated by the GUI thread."""

    task_id: str
    meta: ArchiveMeta
    selection: UploadSelection
    #: ``None`` while the task is a draft -- a draft has no upload to run yet.
    service: UploadService | None = None
    worker: UploadWorker | None = None
    started: bool = False
    final_state: UploadTaskState | None = None
    progress: UploadProgress | object | None = None
    result: UploadResult | object | None = None
    error: object | None = None
    #: Uploaded parts carried into this attempt (set by the caller when retrying
    #: a submission that failed after the transfer).
    resume: UploadResume | None = None
    #: Which account the user confirmed this submission under -- a non-sensitive
    #: ``uid``/generation fingerprint, never a cookie snapshot.  Recorded when the
    #: task is queued and re-checked when it finally starts: a task can wait
    #: minutes behind another upload, and "whichever credential is installed by
    #: then" is not what anybody agreed to publish under (N-01).
    account: str = ""
    #: Uploaded parts this attempt left behind when it failed.  Present exactly
    #: when the video reached bilibili but the archive was not accepted, which is
    #: what makes "改完简介再投一次" cheap instead of another full upload.
    failed_resume: UploadResume | None = None
    #: A draft is inert: it is rendered in the queue but never pumped, never
    #: cancelled by shutdown, and never counted as active work.
    is_draft: bool = False
    #: Stable identity across saves, so re-saving an edited draft overwrites it
    #: instead of appending a near-duplicate.  Empty for a real upload task.
    draft_id: str = ""
    updated_at: float = 0.0
    #: Non-empty exactly when this attempt failed *after* the archive may already
    #: have been accepted by bilibili.  Written from the escaping exception in
    #: ``_on_failed``, never inferred from the progress phase: the phase is a UI
    #: derivative that keeps moving after the irreversible point (transcode,
    #: subtitle, done), so reading it to answer "已经发布了吗" misses every failure
    #: that happens past the submit call.
    published_hint: str = ""
    #: The bvid of the possibly-published archive, when the submit response did
    #: come back.  Empty when it did not -- the usual ambiguous case.
    published_bvid: str = ""
    #: Once the archive has been accepted, waiting for transcoding and attaching
    #: subtitles no longer consumes the video upload/submission slot.  The worker
    #: remains live so cancellation, shutdown and final result handling still own
    #: the complete task lifecycle.
    upload_slot_released: bool = False

    @property
    def effective_state(self) -> UploadTaskState:
        if self.is_draft and self.final_state is None:
            return UploadTaskState.DRAFT
        if self.final_state is not None:
            return self.final_state
        if self.worker is not None and self.started:
            return UploadTaskState.RUNNING
        return UploadTaskState.QUEUED

    @property
    def is_terminal(self) -> bool:
        return self.effective_state in TERMINAL_STATES


WorkerFactory = Callable[[UploadTask], UploadWorker]


class UploadQueueManager(QObject):
    """Schedule uploads without retrying a potentially published archive."""

    task_added = Signal(str)
    task_updated = Signal(str)
    task_completed = Signal(str, object)
    task_failed = Signal(str, object)
    task_removed = Signal(str)
    queue_drained = Signal()

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        worker_factory: WorkerFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._tasks: dict[str, UploadTask] = {}
        self._order: list[str] = []
        self._pending: deque[str] = deque()
        self._max_concurrent = max(1, int(max_concurrent))
        self._worker_factory = worker_factory or self._build_worker
        self._clock = clock
        self._shutting_down = False
        self._drained_emitted = True
        #: Ids ``shutdown`` cancelled purely because the window was closing.  A
        #: refused close (``event.ignore()``) has to give them back, otherwise a
        #: single "先别关" leaves the queue permanently dead.
        self._closing_cancelled: list[str] = []

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def shutting_down(self) -> bool:
        return self._shutting_down

    def task(self, task_id: str) -> UploadTask | None:
        return self._tasks.get(task_id)

    def tasks(self) -> Iterator[UploadTask]:
        for task_id in self._order:
            yield self._tasks[task_id]

    def has_active(self) -> bool:
        return any(
            not task.is_terminal and not task.is_draft for task in self.tasks()
        )

    def counts(self) -> dict[UploadTaskState, int]:
        counts = {state: 0 for state in UploadTaskState}
        for task in self.tasks():
            counts[task.effective_state] += 1
        return counts

    def submit(
        self,
        service: UploadService,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        resume: UploadResume | None = None,
        account: str | None = None,
    ) -> str | None:
        """Queue an upload, or reject an exact duplicate that is still live.

        ``account`` is the account fingerprint the submission was confirmed
        under.  ``None`` means "read it from the service now", which is the right
        default because this call *is* the moment right after the confirmation;
        an explicit value lets a caller that confirmed earlier pass the identity
        it actually showed the user.
        """
        if self._shutting_down:
            return None
        if any(
            # A draft never blocks a submission: it is exactly the same archive
            # the user is now publishing, held back on purpose.
            not task.is_terminal
            and not task.is_draft
            and task.meta == meta
            and task.selection == selection
            for task in self.tasks()
        ):
            return None

        task = UploadTask(
            uuid.uuid4().hex,
            meta,
            selection,
            service,
            resume=resume,
            account=_account_of(service) if account is None else str(account or ""),
        )
        self._tasks[task.task_id] = task
        self._order.append(task.task_id)
        self._pending.append(task.task_id)
        self._drained_emitted = False
        self.task_added.emit(task.task_id)
        self._pump()
        return task.task_id

    def add_draft(
        self,
        meta: ArchiveMeta,
        selection: UploadSelection,
        *,
        draft_id: str | None = None,
        updated_at: float | None = None,
    ) -> str | None:
        """Hold a submission in the queue without ever scheduling it.

        Re-saving the draft the user is currently editing carries its
        ``draft_id`` and updates the existing row in place; without that, every
        save of the same archive would stack another near-identical draft.
        """
        if self._shutting_down:
            return None
        # Wall clock, not ``self._clock``: that one is monotonic because it
        # measures shutdown deadlines, and the row shows a save *time*.
        stamp = time.time() if updated_at is None else float(updated_at)
        if draft_id:
            existing = self._draft_task(draft_id)
            if existing is not None:
                existing.meta = meta
                existing.selection = selection
                existing.updated_at = stamp
                self.task_updated.emit(existing.task_id)
                return existing.task_id

        task = UploadTask(
            uuid.uuid4().hex,
            meta,
            selection,
            None,
            is_draft=True,
            draft_id=draft_id or uuid.uuid4().hex,
            updated_at=stamp,
        )
        self._tasks[task.task_id] = task
        self._order.append(task.task_id)
        self.task_added.emit(task.task_id)
        return task.task_id

    def drafts(self) -> Iterator[UploadTask]:
        for task in self.tasks():
            if task.is_draft:
                yield task

    def promote_draft(
        self, task_id: str, service: UploadService, *, account: str | None = None
    ) -> bool:
        """Turn a confirmed draft into a real queued upload.

        The caller owns the second confirmation; by the time this runs the user
        has already agreed to publish -- which is also the moment the account
        binding is taken, exactly as in :meth:`submit`.
        """
        if self._shutting_down:
            return False
        task = self._tasks.get(task_id)
        if task is None or not task.is_draft:
            return False
        task.is_draft = False
        task.service = service
        task.account = _account_of(service) if account is None else str(account or "")
        self._pending.append(task_id)
        self._drained_emitted = False
        self.task_updated.emit(task_id)
        self._pump()
        return True

    def _draft_task(self, draft_id: str) -> UploadTask | None:
        for task in self.tasks():
            if task.is_draft and task.draft_id == draft_id:
                return task
        return None

    def cancel(self, task_id: str) -> bool:
        """Cancel a queued task now or ask its live worker to stop."""
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal or task.is_draft:
            return False
        if task.worker is not None:
            task.worker.cancel()
            self.task_updated.emit(task_id)
            return True

        self._discard_pending(task_id)
        task.final_state = UploadTaskState.CANCELLED
        self.task_updated.emit(task_id)
        self._pump()
        self._emit_drained_if_idle()
        return True

    def remove(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        if task is None or task.worker is not None:
            return False
        # A draft has no worker and no published archive behind it, so removing
        # it is always safe; a real task must have finished first.
        if not task.is_terminal and not task.is_draft:
            return False
        self._discard_pending(task_id)
        del self._tasks[task_id]
        self._order.remove(task_id)
        self.task_removed.emit(task_id)
        return True

    def remove_finished(self) -> None:
        for task_id in [task.task_id for task in self.tasks() if task.is_terminal]:
            self.remove(task_id)

    def set_max_concurrent(self, value: int) -> None:
        """Raise the limit immediately or lower it without preemption."""
        self._max_concurrent = max(1, int(value))
        self._pump()

    def shutdown(self, timeout_ms: int = 5000) -> bool:
        """Cancel all work and wait for workers against one shared deadline."""
        self._shutting_down = True
        queued = [
            task
            for task in self.tasks()
            if not task.is_terminal and not task.is_draft and task.worker is None
        ]
        self._pending.clear()
        for task in queued:
            task.final_state = UploadTaskState.CANCELLED
            self._closing_cancelled.append(task.task_id)
            self.task_updated.emit(task.task_id)

        workers = [task.worker for task in self.tasks() if task.worker is not None]
        for worker in workers:
            worker.cancel()
        for task in self.tasks():
            if task.worker in workers:
                self.task_updated.emit(task.task_id)

        deadline = self._clock() + max(0, int(timeout_ms)) / 1000
        for worker in workers:
            if not self._worker_is_running(worker):
                continue
            remaining_ms = max(0, int((deadline - self._clock()) * 1000))
            worker.wait(remaining_ms)

        all_stopped = not any(self._worker_is_running(worker) for worker in workers)
        self._emit_drained_if_idle()
        return all_stopped

    def resume_after_aborted_close(self) -> tuple[str, ...]:
        """Undo a ``shutdown`` whose close was refused, and re-queue its casualties.

        ``shutdown`` means both "请停下" and "已进入终态", but ``closeEvent`` is
        allowed to poll it and then keep the window alive.  Without this, the
        first refused close leaves ``_shutting_down`` set forever: ``submit``,
        ``add_draft`` and ``promote_draft`` all start returning falsy and
        ``_pump`` returns immediately, so the user has to restart the program.

        Returns the ids that went back into the queue.  Idempotent, and a no-op
        when no shutdown is in progress.
        """
        if not self._shutting_down:
            return ()
        self._shutting_down = False
        restored: list[str] = []
        for task_id in self._closing_cancelled:
            task = self._tasks.get(task_id)
            # Only the ones *this* close cancelled and that nothing has touched
            # since: a task the user removed, or that a worker finished on its
            # own, must stay where it is.
            if task is None or task.is_draft or task.worker is not None:
                continue
            if task.final_state is not UploadTaskState.CANCELLED:
                continue
            task.final_state = None
            self._pending.append(task_id)
            restored.append(task_id)
        self._closing_cancelled.clear()
        if restored:
            self._drained_emitted = False
            for task_id in restored:
                self.task_updated.emit(task_id)
        self._pump()
        return tuple(restored)

    def _occupied_slots(self) -> int:
        return sum(
            1
            for task in self.tasks()
            if task.worker is not None and not task.upload_slot_released
        )

    def _pump(self) -> None:
        if self._shutting_down:
            return
        while self._occupied_slots() < self._max_concurrent and self._pending:
            self._launch(self._pending.popleft())
        self._emit_drained_if_idle()

    def _discard_pending(self, task_id: str) -> None:
        try:
            self._pending.remove(task_id)
        except ValueError:
            pass

    def _build_worker(self, task: UploadTask) -> UploadWorker:
        return UploadWorker(
            task.service,
            task.meta,
            task.selection,
            resume=task.resume,
            expected_account=task.account,
            parent=self,
        )

    def _launch(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal or task.is_draft or task.service is None:
            return
        try:
            worker = self._worker_factory(task)
            task.worker = worker
            task.started = True
            worker.progress.connect(partial(self._on_progress, task_id))
            worker.completed.connect(partial(self._on_completed, task_id))
            worker.failed.connect(partial(self._on_failed, task_id))
            worker.finished.connect(partial(self._on_finished, task_id, worker))
            worker.start()
        except Exception as error:
            task.worker = None
            task.started = False
            task.error = error
            task.final_state = UploadTaskState.FAILED
            deleter = getattr(locals().get("worker"), "deleteLater", None)
            if callable(deleter):
                deleter()
            self.task_updated.emit(task_id)
            self.task_failed.emit(task_id, error)
            return
        self.task_updated.emit(task_id)

    def _on_progress(self, task_id: str, progress: object) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.is_terminal:
            return
        task.progress = progress
        released_slot = (
            not task.upload_slot_released
            and isinstance(progress, UploadProgress)
            and progress.phase == PHASE_TRANSCODE
        )
        if released_slot:
            task.upload_slot_released = True
        self.task_updated.emit(task_id)
        if released_slot:
            self._pump()

    def _on_completed(self, task_id: str, result: object) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.final_state is not None:
            return
        task.result = result
        task.final_state = UploadTaskState.COMPLETED
        self.task_updated.emit(task_id)
        self.task_completed.emit(task_id, result)

    def _on_failed(self, task_id: str, error: object) -> None:
        task = self._tasks.get(task_id)
        if task is None or task.final_state is not None:
            return
        task.error = error
        # The service hands the already-uploaded parts back on the error itself;
        # holding them on the task is what lets 重新确认 skip the transfer.
        resume = getattr(error, "resume", None)
        if isinstance(resume, UploadResume):
            task.failed_resume = resume
        # Same channel, opposite purpose: ``resume`` says "retrying is cheap",
        # this one says "retrying may publish the video a second time".
        if bool(getattr(error, "published_unknown", False)):
            task.published_hint = PUBLISHED_UNKNOWN_HINT
            task.published_bvid = str(getattr(error, "published_bvid", "") or "")
        worker = task.worker
        cancelled = isinstance(error, CancelledError) or (
            worker is not None and getattr(worker, "is_cancelled", False)
        )
        # "可能已发布" outranks "用户点了取消" (N-04).  A cancel *request* says what
        # the user wanted; ``published_hint`` says what the server may already
        # have done, and the two are not mutually exclusive -- pressing 取消 while
        # the final submit is in flight produces both.  Rendering that as a plain
        # 已取消 row hides the one fact the user must act on (go check the creator
        # centre) and hides the 详情 button along with it, because a CANCELLED row
        # offers none.  Staying FAILED keeps the hint, the details and the
        # guarded 重新确认 path; the row still says the upload did not complete.
        if task.published_hint:
            cancelled = False
        task.final_state = (
            UploadTaskState.CANCELLED if cancelled else UploadTaskState.FAILED
        )
        self.task_updated.emit(task_id)
        self.task_failed.emit(task_id, error)

    def _on_finished(self, task_id: str, worker: object) -> None:
        task = self._tasks.get(task_id)
        if task is not None and task.worker is worker:
            task.worker = None
            task.started = False
            if task.final_state is None:
                error = RuntimeError("Upload worker finished without an outcome.")
                task.error = error
                task.final_state = UploadTaskState.FAILED
                self.task_failed.emit(task_id, error)
            self.task_updated.emit(task_id)

        deleter = getattr(worker, "deleteLater", None)
        if callable(deleter):
            deleter()
        if not self._shutting_down:
            self._pump()
        self._emit_drained_if_idle()

    @staticmethod
    def _worker_is_running(worker: object) -> bool:
        checker = getattr(worker, "isRunning", None)
        return bool(checker()) if callable(checker) else True

    def _emit_drained_if_idle(self) -> None:
        if (
            not self._drained_emitted
            and not self.has_active()
            and not any(task.worker is not None for task in self.tasks())
        ):
            self._drained_emitted = True
            self.queue_drained.emit()
