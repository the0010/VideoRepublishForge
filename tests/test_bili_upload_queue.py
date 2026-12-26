"""Bilibili GUI 上传队列的无线程、无网络单元测试。"""

from __future__ import annotations

from typing import Any, Callable

from PyQt5.QtCore import QObject, pyqtSignal as Signal

from gui.bili_upload_queue import (
    UploadQueueManager,
    UploadTaskState,
    UploadWorker,
)
from media_sink import (
    AccountChangedError,
    ArchiveMeta,
    CancelledError,
    UploadFailedError,
    UploadProgress,
    UploadResult,
    UploadResume,
    UploadSelection,
    UploadService,
)


def _meta(title: str = "示例标题") -> ArchiveMeta:
    return ArchiveMeta(
        title=title,
        tid=122,
        tags=("示例",),
        copyright=2,
        source="https://example.test/source",
    )


def _selection(path: str = "video.mp4") -> UploadSelection:
    return UploadSelection(video_path=path, line="AUTO", threads=3)


RESULT = UploadResult(bvid="BV1TEST", aid=123, success=True)


class FakeWorker(QObject):
    progress = Signal(object)
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(self, task) -> None:
        super().__init__()
        self.task = task
        self.started = False
        self.running = False
        self.cancelled = False
        self.deleted = False
        self.wait_calls: list[int] = []
        self.on_wait: Callable[[int], None] | None = None

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled

    def start(self) -> None:
        self.started = True
        self.running = True

    def cancel(self) -> None:
        self.cancelled = True

    def isRunning(self) -> bool:
        return self.running

    def wait(self, timeout_ms: int) -> bool:
        self.wait_calls.append(timeout_ms)
        if self.on_wait is not None:
            self.on_wait(timeout_ms)
        return not self.running

    def finish(self) -> None:
        self.running = False
        self.finished.emit()

    def deleteLater(self) -> None:
        self.deleted = True


class QueueHarness:
    def __init__(self, *, max_concurrent: int = 1, clock=None) -> None:
        self.workers: dict[str, FakeWorker] = {}
        options: dict[str, Any] = {
            "max_concurrent": max_concurrent,
            "worker_factory": self._factory,
        }
        if clock is not None:
            options["clock"] = clock
        self.manager = UploadQueueManager(**options)

    def _factory(self, task) -> FakeWorker:
        worker = FakeWorker(task)
        self.workers[task.task_id] = worker
        return worker

    def submit(
        self,
        *,
        service: object | None = None,
        meta: ArchiveMeta | None = None,
        selection: UploadSelection | None = None,
        resume: UploadResume | None = None,
    ) -> str:
        task_id = self.manager.submit(
            service or object(),
            meta or _meta(),
            selection or _selection(),
            resume=resume,
        )
        assert task_id is not None
        return task_id

    def worker(self, task_id: str) -> FakeWorker:
        return self.workers[task_id]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, milliseconds: int) -> None:
        self.now += milliseconds / 1000


def test_upload_worker_invokes_service_and_forwards_progress(qtbot):
    progress = UploadProgress(phase="upload", percent=25.0)
    calls: list[tuple[object, object, object]] = []

    class Service:
        def upload(
            self,
            meta,
            selection,
            *,
            on_progress,
            cancel_event,
            resume=None,
            expected_account="",
        ):
            calls.append((meta, selection, cancel_event))
            on_progress(progress)
            return RESULT

    meta = _meta()
    selection = _selection()
    worker = UploadWorker(Service(), meta, selection)
    reported_progress: list[object] = []
    completed: list[object] = []
    failed: list[object] = []
    worker.progress.connect(reported_progress.append)
    worker.completed.connect(completed.append)
    worker.failed.connect(failed.append)

    worker.run()

    assert calls == [(meta, selection, worker._cancel_event)]
    assert reported_progress == [progress]
    assert completed == [RESULT]
    assert failed == []
    worker.cancel()
    assert worker.is_cancelled


def test_upload_worker_emits_exception_as_object(qtbot):
    error = RuntimeError("offline failure")

    class Service:
        def upload(self, *args, **kwargs):
            raise error

    worker = UploadWorker(Service(), _meta(), _selection())
    failed: list[object] = []
    completed: list[object] = []
    worker.failed.connect(failed.append)
    worker.completed.connect(completed.append)

    worker.run()

    assert failed == [error]
    assert completed == []


def test_queue_schedules_serially_and_cleans_finished_workers(qtbot):
    harness = QueueHarness()
    drained: list[bool] = []
    harness.manager.queue_drained.connect(lambda: drained.append(True))

    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))

    assert harness.worker(first).started
    assert second not in harness.workers
    assert harness.manager.task(first).effective_state is UploadTaskState.RUNNING
    assert harness.manager.task(second).effective_state is UploadTaskState.QUEUED

    item = UploadProgress(phase="upload", percent=50.0)
    harness.worker(first).progress.emit(item)
    assert harness.manager.task(first).progress == item

    harness.worker(first).completed.emit(RESULT)
    assert harness.manager.task(first).effective_state is UploadTaskState.COMPLETED
    assert second not in harness.workers
    harness.worker(first).finish()

    assert harness.worker(first).deleted
    assert harness.worker(second).started
    harness.worker(second).completed.emit(RESULT)
    harness.worker(second).finish()
    assert drained == [True]
    assert not harness.manager.has_active()
    assert harness.manager.counts() == {
        UploadTaskState.DRAFT: 0,
        UploadTaskState.QUEUED: 0,
        UploadTaskState.RUNNING: 0,
        UploadTaskState.COMPLETED: 2,
        UploadTaskState.FAILED: 0,
        UploadTaskState.CANCELLED: 0,
    }


def test_waiting_for_transcode_allows_the_next_video_upload_to_start(qtbot):
    harness = QueueHarness(max_concurrent=1)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))

    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))

    assert harness.manager.task(first).effective_state is UploadTaskState.RUNNING
    assert harness.worker(first).running
    assert harness.manager.task(second).effective_state is UploadTaskState.RUNNING
    assert harness.worker(second).started


def test_pre_transcode_phases_keep_the_next_video_queued(qtbot):
    harness = QueueHarness(max_concurrent=1)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))

    for phase in ("validate", "login", "upload", "merge", "cover", "submit"):
        harness.worker(first).progress.emit(UploadProgress(phase=phase))
        assert harness.manager.task(second).effective_state is UploadTaskState.QUEUED
        assert second not in harness.workers


def test_released_tail_does_not_over_admit_when_it_updates_or_finishes(qtbot):
    harness = QueueHarness(max_concurrent=1)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    third = harness.submit(selection=_selection("third.mp4"))

    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))
    assert harness.worker(second).started
    assert third not in harness.workers

    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))
    harness.worker(first).progress.emit(UploadProgress(phase="subtitle"))
    harness.worker(first).completed.emit(RESULT)
    harness.worker(first).finish()
    assert third not in harness.workers

    harness.worker(second).progress.emit(UploadProgress(phase="transcode"))
    assert harness.worker(third).started


def test_released_transcode_tail_remains_cancellable(qtbot):
    harness = QueueHarness(max_concurrent=1)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))

    assert harness.manager.cancel(first)

    assert harness.worker(first).cancelled
    assert not harness.worker(second).cancelled
    assert not harness.manager.remove(first)


def test_shutdown_cancels_released_tails_active_uploads_and_queued_tasks(qtbot):
    harness = QueueHarness(max_concurrent=1)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    third = harness.submit(selection=_selection("third.mp4"))
    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))

    assert not harness.manager.shutdown(0)

    assert harness.worker(first).cancelled
    assert harness.worker(second).cancelled
    assert harness.manager.task(third).effective_state is UploadTaskState.CANCELLED
    assert third not in harness.workers


def test_queue_drained_waits_for_released_transcode_tails_to_finish(qtbot):
    harness = QueueHarness(max_concurrent=1)
    drained: list[bool] = []
    harness.manager.queue_drained.connect(lambda: drained.append(True))
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    harness.worker(first).progress.emit(UploadProgress(phase="transcode"))
    harness.worker(second).progress.emit(UploadProgress(phase="transcode"))

    harness.worker(first).completed.emit(RESULT)
    harness.worker(second).completed.emit(RESULT)
    harness.worker(first).finish()
    assert drained == []

    harness.worker(second).finish()
    assert drained == [True]


def test_exact_live_duplicate_is_rejected_but_terminal_task_does_not_block(qtbot):
    harness = QueueHarness()
    meta = _meta()
    selection = _selection()
    first = harness.submit(service=object(), meta=meta, selection=selection)

    assert harness.manager.submit(object(), meta, selection) is None
    assert harness.manager.submit(object(), _meta("另一个标题"), selection) is not None

    harness.worker(first).completed.emit(RESULT)
    assert harness.manager.submit(object(), meta, selection) is not None


def test_queued_cancellation_settles_synchronously(qtbot):
    harness = QueueHarness()
    first = harness.submit(selection=_selection("first.mp4"))
    queued = harness.submit(selection=_selection("queued.mp4"))
    updates: list[str] = []
    harness.manager.task_updated.connect(updates.append)

    assert harness.manager.cancel(queued)

    task = harness.manager.task(queued)
    assert task.effective_state is UploadTaskState.CANCELLED
    assert task.worker is None
    assert queued in updates
    assert not harness.manager.cancel(queued)
    assert harness.manager.task(first).effective_state is UploadTaskState.RUNNING


def test_running_cancellation_settles_from_worker_failure(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()
    worker = harness.worker(task_id)
    failures: list[tuple[str, object]] = []
    harness.manager.task_failed.connect(lambda key, error: failures.append((key, error)))

    assert harness.manager.cancel(task_id)
    assert worker.cancelled
    assert harness.manager.task(task_id).effective_state is UploadTaskState.RUNNING

    error = RuntimeError("transport stopped")
    worker.failed.emit(error)

    task = harness.manager.task(task_id)
    assert task.effective_state is UploadTaskState.CANCELLED
    assert task.error is error
    assert failures == [(task_id, error)]


def test_cancelled_error_marks_task_cancelled_without_explicit_cancel(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()
    error = CancelledError()

    harness.worker(task_id).failed.emit(error)

    assert harness.manager.task(task_id).effective_state is UploadTaskState.CANCELLED


def test_completion_wins_when_cancel_arrives_during_final_submission(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()
    worker = harness.worker(task_id)
    completed: list[tuple[str, object]] = []
    harness.manager.task_completed.connect(
        lambda key, result: completed.append((key, result))
    )

    harness.manager.cancel(task_id)
    worker.completed.emit(RESULT)

    task = harness.manager.task(task_id)
    assert worker.cancelled
    assert task.effective_state is UploadTaskState.COMPLETED
    assert task.result == RESULT
    assert completed == [(task_id, RESULT)]


def test_failure_is_terminal_and_never_retried(qtbot):
    harness = QueueHarness()
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    error = ValueError("bad metadata")

    harness.worker(first).failed.emit(error)

    assert harness.manager.task(first).effective_state is UploadTaskState.FAILED
    assert second not in harness.workers
    harness.worker(first).finish()
    assert harness.worker(second).started
    assert len(harness.workers) == 2


def test_worker_finishing_without_outcome_becomes_failed(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()
    failures: list[object] = []
    harness.manager.task_failed.connect(lambda _key, error: failures.append(error))

    harness.worker(task_id).finish()

    task = harness.manager.task(task_id)
    assert task.effective_state is UploadTaskState.FAILED
    assert isinstance(task.error, RuntimeError)
    assert failures == [task.error]
    assert harness.worker(task_id).deleted


def test_remove_only_accepts_settled_and_cleaned_tasks(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()
    removed: list[str] = []
    harness.manager.task_removed.connect(removed.append)

    assert not harness.manager.remove(task_id)
    harness.worker(task_id).completed.emit(RESULT)
    assert not harness.manager.remove(task_id)
    harness.worker(task_id).finish()
    assert harness.manager.remove(task_id)
    assert harness.manager.task(task_id) is None
    assert removed == [task_id]


def test_remove_finished_clears_all_terminal_rows(qtbot):
    harness = QueueHarness(max_concurrent=2)
    completed_id = harness.submit(selection=_selection("completed.mp4"))
    failed_id = harness.submit(selection=_selection("failed.mp4"))
    live_id = harness.submit(selection=_selection("live.mp4"))
    harness.worker(completed_id).completed.emit(RESULT)
    harness.worker(completed_id).finish()
    harness.worker(failed_id).failed.emit(RuntimeError("failed"))
    harness.worker(failed_id).finish()

    harness.manager.remove_finished()

    assert harness.manager.task(completed_id) is None
    assert harness.manager.task(failed_id) is None
    assert harness.manager.task(live_id) is not None


def test_raising_concurrency_starts_queued_tasks_without_preempting_on_lower(qtbot):
    harness = QueueHarness()
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    third = harness.submit(selection=_selection("third.mp4"))

    harness.manager.set_max_concurrent(2)
    assert harness.worker(first).started
    assert harness.worker(second).started
    assert third not in harness.workers

    harness.manager.set_max_concurrent(1)
    assert harness.worker(first).running
    assert harness.worker(second).running
    assert harness.manager.max_concurrent == 1


def test_shutdown_cancels_all_workers_before_shared_deadline_waits(qtbot):
    clock = FakeClock()
    harness = QueueHarness(max_concurrent=2, clock=clock)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    queued = harness.submit(selection=_selection("queued.mp4"))
    workers = [harness.worker(first), harness.worker(second)]
    cancellation_snapshots: list[tuple[bool, bool]] = []

    def consume_deadline(timeout_ms: int) -> None:
        cancellation_snapshots.append(tuple(worker.cancelled for worker in workers))
        clock.advance_ms(timeout_ms)

    workers[0].on_wait = consume_deadline
    workers[1].on_wait = consume_deadline

    assert not harness.manager.shutdown(100)

    assert harness.manager.shutting_down
    assert cancellation_snapshots == [(True, True), (True, True)]
    assert workers[0].wait_calls == [100]
    assert workers[1].wait_calls == [0]
    assert harness.manager.task(queued).effective_state is UploadTaskState.CANCELLED
    assert harness.manager.submit(object(), _meta("关闭后"), _selection("new.mp4")) is None


def test_shutdown_returns_true_when_every_worker_stops_in_time(qtbot):
    clock = FakeClock()
    harness = QueueHarness(max_concurrent=2, clock=clock)
    first = harness.submit(selection=_selection("first.mp4"))
    second = harness.submit(selection=_selection("second.mp4"))
    workers = [harness.worker(first), harness.worker(second)]

    def stop_after_30_ms(worker: FakeWorker) -> Callable[[int], None]:
        def stop(timeout_ms: int) -> None:
            elapsed = min(30, timeout_ms)
            clock.advance_ms(elapsed)
            if timeout_ms >= 30:
                worker.running = False

        return stop

    for worker in workers:
        worker.on_wait = stop_after_30_ms(worker)

    assert harness.manager.shutdown(100)
    assert workers[0].wait_calls == [100]
    assert workers[1].wait_calls == [70]


def test_resume_after_aborted_close_revives_the_queue(qtbot):
    """B-05：被拒绝的关闭曾经把队列永久停用（没有任何一处复位 _shutting_down）。"""
    clock = FakeClock()
    harness = QueueHarness(max_concurrent=1, clock=clock)
    running = harness.submit(selection=_selection("running.mp4"))
    queued = harness.submit(selection=_selection("queued.mp4"))

    assert not harness.manager.shutdown(0)
    assert harness.manager.task(queued).effective_state is UploadTaskState.CANCELLED

    harness.worker(running).finish()  # worker 收尾结束，用户选择继续用程序
    restored = harness.manager.resume_after_aborted_close()

    assert restored == (queued,)
    assert harness.manager.shutting_down is False
    # 被这次关闭取消的排队任务回到队列，并且 _pump 重新开始工作。
    assert harness.manager.task(queued).effective_state is UploadTaskState.RUNNING
    assert harness.worker(queued).started
    # submit / add_draft 重新可用。
    assert harness.manager.submit(object(), _meta("关闭取消后"), _selection("new.mp4"))
    assert harness.manager.add_draft(_meta("草稿"), _selection("draft.mp4"))


def test_resume_after_aborted_close_is_a_noop_without_a_shutdown(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()

    assert harness.manager.resume_after_aborted_close() == ()
    assert harness.manager.task(task_id).effective_state is UploadTaskState.RUNNING


def test_resume_after_aborted_close_leaves_user_cancellations_alone(qtbot):
    harness = QueueHarness(max_concurrent=1)
    harness.submit(selection=_selection("running.mp4"))
    queued = harness.submit(selection=_selection("queued.mp4"))
    harness.manager.cancel(queued)  # 用户自己取消的，不属于「关闭的连带伤害」

    harness.manager.shutdown(0)
    assert harness.manager.resume_after_aborted_close() == ()
    assert harness.manager.task(queued).effective_state is UploadTaskState.CANCELLED


# --------------------------------------------------------------------- 草稿


def _add_draft(harness: QueueHarness, **kwargs) -> str:
    task_id = harness.manager.add_draft(
        kwargs.pop("meta", None) or _meta(),
        kwargs.pop("selection", None) or _selection(),
        **kwargs,
    )
    assert task_id is not None
    return task_id


def test_draft_is_rendered_but_never_scheduled(qtbot):
    harness = QueueHarness()
    added: list[str] = []
    harness.manager.task_added.connect(added.append)

    task_id = _add_draft(harness, updated_at=1_700_000_000.0)

    task = harness.manager.task(task_id)
    assert added == [task_id]
    assert task.effective_state is UploadTaskState.DRAFT
    assert not task.is_terminal
    assert task.service is None
    assert task.updated_at == 1_700_000_000.0
    assert task.draft_id
    # 草稿不占并发位，也不是「还有活要干」。
    assert task_id not in harness.workers
    assert not harness.manager.has_active()
    assert harness.manager.counts()[UploadTaskState.DRAFT] == 1
    assert [draft.task_id for draft in harness.manager.drafts()] == [task_id]


def test_resaving_the_same_draft_id_updates_it_in_place(qtbot):
    harness = QueueHarness()
    added: list[str] = []
    updated: list[str] = []
    harness.manager.task_added.connect(added.append)
    harness.manager.task_updated.connect(updated.append)

    task_id = _add_draft(harness)
    draft_id = harness.manager.task(task_id).draft_id

    again = harness.manager.add_draft(
        _meta("改过的标题"),
        _selection("changed.mp4"),
        draft_id=draft_id,
        updated_at=42.0,
    )

    assert again == task_id
    assert added == [task_id]
    assert updated == [task_id]
    task = harness.manager.task(task_id)
    assert task.meta.title == "改过的标题"
    assert task.selection.video_path == "changed.mp4"
    assert task.updated_at == 42.0
    assert list(harness.manager.tasks()) == [task]


def test_a_draft_never_blocks_submitting_the_same_archive(qtbot):
    harness = QueueHarness()
    meta, selection = _meta(), _selection()
    _add_draft(harness, meta=meta, selection=selection)

    task_id = harness.manager.submit(object(), meta, selection)

    assert task_id is not None
    assert harness.worker(task_id).started


def test_draft_cannot_be_cancelled_but_can_be_removed(qtbot):
    harness = QueueHarness()
    removed: list[str] = []
    harness.manager.task_removed.connect(removed.append)
    task_id = _add_draft(harness)

    assert harness.manager.cancel(task_id) is False
    assert harness.manager.task(task_id).effective_state is UploadTaskState.DRAFT

    assert harness.manager.remove(task_id) is True
    assert removed == [task_id]
    assert harness.manager.task(task_id) is None


def test_clearing_finished_tasks_leaves_drafts_alone(qtbot):
    harness = QueueHarness()
    draft_id = _add_draft(harness)
    task_id = harness.submit(selection=_selection("done.mp4"))
    harness.worker(task_id).completed.emit(RESULT)
    harness.worker(task_id).finish()

    harness.manager.remove_finished()

    assert [task.task_id for task in harness.manager.tasks()] == [draft_id]


def test_shutdown_leaves_drafts_untouched(qtbot):
    harness = QueueHarness()
    draft_id = _add_draft(harness)
    queued = harness.submit(selection=_selection("queued.mp4"))
    harness.worker(queued).completed.emit(RESULT)
    harness.worker(queued).finish()

    assert harness.manager.shutdown(0) is True

    # 草稿从没被调度过，关闭窗口不该把它标成「已取消」。
    assert harness.manager.task(draft_id).effective_state is UploadTaskState.DRAFT
    assert harness.manager.add_draft(_meta(), _selection()) is None


def test_promote_draft_queues_it_and_starts_the_upload(qtbot):
    harness = QueueHarness()
    drained: list[bool] = []
    harness.manager.queue_drained.connect(lambda: drained.append(True))
    task_id = _add_draft(harness)
    service = object()

    assert harness.manager.promote_draft(task_id, service) is True

    task = harness.manager.task(task_id)
    assert task.is_draft is False
    assert task.service is service
    assert task.effective_state is UploadTaskState.RUNNING
    assert harness.worker(task_id).started
    assert harness.manager.has_active()

    harness.worker(task_id).completed.emit(RESULT)
    harness.worker(task_id).finish()
    assert harness.manager.task(task_id).effective_state is UploadTaskState.COMPLETED
    assert drained == [True]

    # 已经发布过的草稿不能再被提升一次。
    assert harness.manager.promote_draft(task_id, service) is False


def test_promoting_a_draft_waits_behind_a_running_upload(qtbot):
    harness = QueueHarness()
    running = harness.submit(selection=_selection("running.mp4"))
    draft_id = _add_draft(harness, selection=_selection("draft.mp4"))

    assert harness.manager.promote_draft(draft_id, object()) is True

    assert harness.manager.task(draft_id).effective_state is UploadTaskState.QUEUED
    assert draft_id not in harness.workers

    harness.worker(running).completed.emit(RESULT)
    harness.worker(running).finish()
    assert harness.worker(draft_id).started


def test_promoting_an_upload_task_or_an_unknown_id_is_rejected(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()

    assert harness.manager.promote_draft(task_id, object()) is False
    assert harness.manager.promote_draft("没有这个任务", object()) is False


# ------------------------------------------------------ 提交失败后的免重传重投

RESUME = UploadResume(
    videos=({"filename": "already-uploaded"},),
    video_path="video.mp4",
    video_size=17,
    video_mtime_ns=42,
)


def test_upload_worker_passes_the_resume_through_to_the_service(qtbot):
    """重投时分片必须真的传下去，否则用户还是要再等一遍上传。"""
    seen: list[object] = []

    class Service:
        def upload(
            self,
            meta,
            selection,
            *,
            on_progress,
            cancel_event,
            resume=None,
            expected_account="",
        ):
            seen.append(resume)
            return RESULT

    worker = UploadWorker(Service(), _meta(), _selection(), resume=RESUME)
    worker.run()

    assert seen == [RESUME]


def test_a_failed_task_keeps_the_parts_the_service_handed_back(qtbot):
    """队列替 UI 收下错误上挂的分片；没有它，重新确认只能整段重传。"""
    harness = QueueHarness()
    task_id = harness.submit()
    error = UploadFailedError("desc too long")
    error.resume = RESUME

    harness.worker(task_id).failed.emit(error)

    task = harness.manager.task(task_id)
    assert task.effective_state is UploadTaskState.FAILED
    assert task.failed_resume is RESUME


def test_a_failure_without_parts_leaves_nothing_to_resume(qtbot):
    harness = QueueHarness()
    task_id = harness.submit()

    harness.worker(task_id).failed.emit(UploadFailedError("connection reset"))

    assert harness.manager.task(task_id).failed_resume is None


def test_a_resubmitted_task_carries_its_resume_into_the_worker(qtbot):
    harness = QueueHarness()
    task_id = harness.submit(resume=RESUME)

    assert harness.manager.task(task_id).resume is RESUME


# --------------------------------------------------------------------------- #
# N-04：取消请求 vs「可能已经发布」
# --------------------------------------------------------------------------- #
def test_ambiguous_submit_error_wins_over_a_concurrent_cancel_request(qtbot):
    """N-04：用户在最终提交途中点了取消，随后响应阶段断开。

    两件事同时为真：用户想停下（worker 的取消标志已置位），而稿件**可能已经
    发布**。旧实现只看取消标志，把任务定成 CANCELLED，行文案固定是「已取消」，
    连详情按钮都没有——于是唯一需要用户去做的事（到创作中心核查）被彻底藏了
    起来，重投时也不会再弹「先确认是否已发布」。
    """
    harness = QueueHarness()
    task_id = harness.submit()
    worker = harness.worker(task_id)
    error = UploadFailedError("submit response never came back")
    error.published_unknown = True
    error.published_bvid = "BV1AMBIG"

    harness.manager.cancel(task_id)  # 用户点了取消
    worker.failed.emit(error)  # 但服务层说「可能已经发布」

    task = harness.manager.task(task_id)
    assert worker.cancelled
    assert task.effective_state is UploadTaskState.FAILED
    assert task.published_hint
    assert task.published_bvid == "BV1AMBIG"


def test_a_plain_cancellation_is_still_reported_as_cancelled(qtbot):
    """收紧只针对「可能已发布」：普通取消仍然是取消，不能一律变成失败。"""
    harness = QueueHarness()
    task_id = harness.submit()
    worker = harness.worker(task_id)

    harness.manager.cancel(task_id)
    worker.failed.emit(CancelledError())

    task = harness.manager.task(task_id)
    assert task.effective_state is UploadTaskState.CANCELLED
    assert not task.published_hint


# --------------------------------------------------------------------------- #
# N-01：任务绑定「确认时的那个账号」
# --------------------------------------------------------------------------- #
class _MutableCredentialStore:
    """凭据存储的最小替身：``identity`` 可以随时改，模拟中途换号/重新导入。"""

    def __init__(self, identity: str) -> None:
        self.identity = identity

    def ensure_usable(self) -> dict[str, str]:
        return {"SESSDATA": "s", "bili_jct": "c", "DedeUserID": "1"}

    def account_identity(self) -> str:
        return self.identity


class _RecordingClient:
    def __init__(self) -> None:
        self.logins = 0
        self.submits: list[dict] = []

    def login_by_cookies(self, cookies):
        self.logins += 1
        return {"code": 0}

    def upload_file(self, filepath, lines="AUTO", tasks=3, *, on_progress=None, cancel_event=None):
        return {"filename": "uploaded-token", "title": "part-one", "desc": ""}

    def submit(self, payload):
        self.submits.append(payload)
        return {"code": 0, "data": {"bvid": "BV1REAL", "aid": 1}}

    def close(self) -> None:
        pass


def _real_service(store: _MutableCredentialStore, client: _RecordingClient) -> UploadService:
    return UploadService(credential_store=store, client_factory=lambda: client)


def _real_selection(tmp_path) -> UploadSelection:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"fake-video-bytes")
    return UploadSelection(video_path=str(video), line="AUTO", threads=3)


def test_a_queued_submission_refuses_to_start_after_account_identity_changes(
    qtbot, tmp_path
):
    """N-01：在账号 A 下确认、排队，启动前用户导入了账号 B。

    确认页做的预检测的是**当时**的账号，而任务里从来没有记下它是哪个账号；
    等队列腾出槽位，``UploadService`` 只会重新读一遍「当前」凭据，于是稿件被
    发到了 B。这一条把三层串起来：队列在确认那一刻记账号，worker 把它带下去，
    服务层在登录前比对并拒绝。
    """
    store = _MutableCredentialStore("uid=A|gen=1")
    client = _RecordingClient()
    service = _real_service(store, client)
    selection = _real_selection(tmp_path)

    manager = UploadQueueManager(worker_factory=lambda task: None)
    task_id = manager.submit(service, _meta(), selection)
    assert task_id is not None
    task = manager.task(task_id)
    assert task.account == "uid=A|gen=1"

    # 排队期间用户导入了另一个账号。
    store.identity = "uid=B|gen=2"

    worker = UploadWorker(
        service, task.meta, task.selection, expected_account=task.account
    )
    failures: list[object] = []
    completions: list[object] = []
    worker.failed.connect(failures.append)
    worker.completed.connect(completions.append)

    worker.run()

    assert completions == []
    assert isinstance(failures[0], AccountChangedError)
    assert client.logins == 0 and client.submits == []


def test_a_queued_submission_runs_when_the_confirmed_account_is_still_current(
    qtbot, tmp_path
):
    """没换号就照常投稿——绑定不能把正常路径也拦下来。"""
    store = _MutableCredentialStore("uid=A|gen=1")
    client = _RecordingClient()
    service = _real_service(store, client)
    selection = _real_selection(tmp_path)

    manager = UploadQueueManager(worker_factory=lambda task: None)
    task_id = manager.submit(service, _meta(), selection)
    task = manager.task(task_id)

    worker = UploadWorker(
        service, task.meta, task.selection, expected_account=task.account
    )
    completions: list[object] = []
    failures: list[object] = []
    worker.completed.connect(completions.append)
    worker.failed.connect(failures.append)

    worker.run()

    assert failures == []
    assert getattr(completions[0], "bvid", "") == "BV1REAL"
    assert len(client.submits) == 1


def test_a_promoted_draft_is_bound_to_the_account_confirmed_at_promotion(qtbot):
    """草稿在保存时没有账号可言；绑定发生在用户第二次确认（发布）的那一刻。"""
    store = _MutableCredentialStore("uid=A|gen=1")
    service = _real_service(store, _RecordingClient())
    harness = QueueHarness()

    draft_id = harness.manager.add_draft(_meta(), _selection())
    assert harness.manager.task(draft_id).account == ""

    store.identity = "uid=C|gen=7"
    assert harness.manager.promote_draft(draft_id, service)

    assert harness.manager.task(draft_id).account == "uid=C|gen=7"


def test_an_explicit_account_overrides_the_services_current_one(qtbot):
    """确认早于入队时，调用方可以把当时展示给用户的账号显式传进来。"""
    store = _MutableCredentialStore("uid=NOW|gen=9")
    service = _real_service(store, _RecordingClient())
    manager = UploadQueueManager(worker_factory=lambda task: None)

    task_id = manager.submit(
        service, _meta(), _selection(), account="uid=CONFIRMED|gen=1"
    )

    assert manager.task(task_id).account == "uid=CONFIRMED|gen=1"


def test_a_service_without_an_account_identity_leaves_the_task_unbound(qtbot):
    """老的/替身 service 没有这个方法时，任务不绑定，行为与从前一致。"""
    harness = QueueHarness()
    task_id = harness.submit(service=object())
    assert harness.manager.task(task_id).account == ""
