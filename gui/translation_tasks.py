"""Qt-free lifecycle registry for translation tasks.

The registry is the only authority that may admit translation events.  A task
keeps owning the global mutation slot after its business result arrives; the
slot is released only when the physical worker thread is cleaned up.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, Mapping, Optional
from uuid import uuid4


class TaskPhase(str, Enum):
    PREPARING = "preparing"
    RUNNING = "running"
    STOP_REQUESTED = "stop_requested"
    DRAINING = "draining"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CLEANED = "cleaned"


class TaskOutcome(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CLOSED = "closed"


TERMINAL_PHASES = frozenset(
    {TaskPhase.SUCCEEDED, TaskPhase.FAILED, TaskPhase.CANCELLED}
)

#: Outcomes that mean "this task did not fail, it was called off".  A close
#: driven cancellation is still a cancellation for every UI decision, so any
#: check that asks "was this stopped rather than broken?" must use this set
#: instead of comparing against ``TaskOutcome.CANCELLED`` alone.
CANCELLED_OUTCOMES = frozenset({TaskOutcome.CANCELLED, TaskOutcome.CLOSED})


@dataclass
class TranslationTask:
    run_id: str
    task_id: str
    kind: str
    phase: TaskPhase
    document_keys: tuple[str, ...]
    document_revision: Dict[str, int]
    snapshot: Any = None
    worker: Any = None
    parent_task_id: Optional[str] = None
    outcome: Optional[TaskOutcome] = None
    cleanup_count: int = 0
    close_requested: bool = False

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL_PHASES

    @property
    def cleaned(self) -> bool:
        return self.phase is TaskPhase.CLEANED

    @property
    def cancel_outcome(self) -> TaskOutcome:
        """The outcome to record when this task ends because of a stop.

        A stop that was latched by ``begin_closing()`` stays a close even if the
        user afterwards returns to the program: the run really was called off by
        the close attempt, so it must not be reported as a plain user stop.
        """
        return TaskOutcome.CLOSED if self.close_requested else TaskOutcome.CANCELLED

    @property
    def cancelled(self) -> bool:
        """True when the recorded outcome means "called off", not "failed"."""
        return self.outcome in CANCELLED_OUTCOMES


@dataclass(frozen=True)
class TranslationCapabilities:
    can_start_translation: bool
    can_mutate_document: bool
    can_delete: bool
    can_clear: bool
    can_retry: bool
    can_close: bool
    can_stop: bool
    closing: bool
    active_run_id: Optional[str]


class TranslationTaskRegistry:
    """Own all mutating translation tasks and reject stale events."""

    def __init__(self) -> None:
        self._tasks: Dict[str, TranslationTask] = {}
        self._run_ids: Dict[str, str] = {}
        self._closing = False

    @property
    def closing(self) -> bool:
        return self._closing

    def tasks(self) -> tuple[TranslationTask, ...]:
        return tuple(self._tasks.values())

    def active_task(self) -> Optional[TranslationTask]:
        return next((task for task in self._tasks.values() if not task.cleaned), None)

    def task_for_run(self, run_id: str) -> Optional[TranslationTask]:
        task_id = self._run_ids.get(run_id)
        return self._tasks.get(task_id) if task_id else None

    def task_for_worker(self, worker: Any) -> Optional[TranslationTask]:
        return next(
            (task for task in self._tasks.values() if task.worker is worker), None
        )

    def try_start(
        self,
        kind: str,
        document_keys: Iterable[str],
        document_revisions: Mapping[str, int],
        *,
        snapshot: Any = None,
        run_id: Optional[str] = None,
        parent_task_id: Optional[str] = None,
    ) -> Optional[TranslationTask]:
        if self._closing or self.active_task() is not None:
            return None

        keys = tuple(dict.fromkeys(key for key in document_keys if key))
        chosen_run_id = run_id or getattr(snapshot, "run_id", "") or uuid4().hex
        if chosen_run_id in self._run_ids:
            return None
        task = TranslationTask(
            run_id=chosen_run_id,
            task_id=uuid4().hex,
            kind=str(kind),
            phase=TaskPhase.PREPARING,
            document_keys=keys,
            document_revision={
                key: int(document_revisions.get(key, 0)) for key in keys
            },
            snapshot=snapshot,
            parent_task_id=parent_task_id,
        )
        self._tasks[task.task_id] = task
        self._run_ids[task.run_id] = task.task_id
        return task

    def attach_worker(self, task: Optional[TranslationTask], worker: Any) -> bool:
        if (
            task is None
            or not self._owns(task)
            or task.cleaned
            or task.worker is not None
        ):
            return False
        task.worker = worker
        return True

    def replace_worker(
        self, task: Optional[TranslationTask], previous_worker: Any, worker: Any
    ) -> bool:
        """Transfer ownership from a PREPARING worker to the run worker."""
        if (
            task is None
            or not self._owns(task)
            or task.cleaned
            or task.worker is not previous_worker
        ):
            return False
        task.worker = worker
        return True

    def detach_worker(self, task: Optional[TranslationTask], worker: Any) -> bool:
        if (
            task is None
            or not self._owns(task)
            or task.cleaned
            or task.worker is not worker
        ):
            return False
        task.worker = None
        return True

    def add_documents(
        self, task: TranslationTask, document_revisions: Mapping[str, int]
    ) -> bool:
        """Extend a running batch with atomically frozen live inputs."""
        if not self._owns(task) or task.cleaned or task.terminal:
            return False
        keys = list(task.document_keys)
        for key, revision in document_revisions.items():
            if not key:
                continue
            if key not in task.document_revision:
                keys.append(key)
            task.document_revision[key] = int(revision)
        task.document_keys = tuple(keys)
        return True

    def remove_documents(
        self, task: TranslationTask, document_keys: Iterable[str]
    ) -> bool:
        """Rollback documents that failed to become visible to a batch worker."""
        if not self._owns(task) or task.cleaned or task.terminal:
            return False
        doomed = set(document_keys)
        task.document_keys = tuple(
            key for key in task.document_keys if key not in doomed
        )
        for key in doomed:
            task.document_revision.pop(key, None)
        return True

    def mark_running(self, task: TranslationTask) -> bool:
        if not self._owns(task):
            return False
        if task.phase is TaskPhase.RUNNING:
            return True
        if task.phase is TaskPhase.STOP_REQUESTED:
            return True
        if task.phase is not TaskPhase.PREPARING:
            return False
        task.phase = TaskPhase.RUNNING
        return True

    def request_stop(self, task: Optional[TranslationTask] = None) -> bool:
        task = task or self.active_task()
        if task is None or not self._owns(task):
            return False
        if task.phase is TaskPhase.STOP_REQUESTED:
            return True
        if task.phase not in {TaskPhase.PREPARING, TaskPhase.RUNNING}:
            return False
        task.phase = TaskPhase.STOP_REQUESTED
        return True

    def begin_draining(
        self, task: TranslationTask, outcome: TaskOutcome | str
    ) -> bool:
        if not self._owns(task) or task.cleaned or task.terminal:
            return False
        chosen = TaskOutcome(outcome)
        if task.outcome is not None and task.outcome is not chosen:
            return False
        task.outcome = chosen
        task.phase = TaskPhase.DRAINING
        return True

    def finish(self, task: TranslationTask, outcome: TaskOutcome | str) -> bool:
        """Record one business terminal state without releasing the worker."""
        if not self._owns(task) or task.cleaned:
            return False
        chosen = TaskOutcome(outcome)
        current = task.outcome
        if current is not None and current is not chosen:
            if current in CANCELLED_OUTCOMES and chosen in CANCELLED_OUTCOMES:
                # A user stop and a close driven stop can race for the same
                # task; both map to TaskPhase.CANCELLED, and the close wins so
                # the run is never downgraded to an ordinary user stop.
                chosen = TaskOutcome.CLOSED
            else:
                return False
        task.outcome = chosen
        task.phase = (
            TaskPhase.CANCELLED
            if chosen is TaskOutcome.CLOSED
            else TaskPhase(chosen.value)
        )
        return True

    def cleanup(self, task: TranslationTask, worker: Any = None) -> bool:
        """Release worker ownership exactly once after QThread.finished."""
        if not self._owns(task) or task.cleaned:
            return False
        if task.worker is not None:
            if worker is not task.worker:
                return False
            is_running = getattr(worker, "isRunning", None)
            if callable(is_running):
                try:
                    if is_running():
                        return False
                except RuntimeError:
                    pass
        if not task.terminal:
            # A nonterminal task may only be cleaned by its owned worker's
            # physical finished notification, never by an arbitrary caller.
            if worker is None or task.worker is not worker:
                return False
            task.outcome = (
                task.cancel_outcome
                if task.close_requested or task.phase is TaskPhase.STOP_REQUESTED
                else TaskOutcome.FAILED
            )
        task.phase = TaskPhase.CLEANED
        task.worker = None
        task.cleanup_count += 1
        self._tasks.pop(task.task_id, None)
        self._run_ids.pop(task.run_id, None)
        return True

    def accept_event(
        self,
        run_id: str,
        document_key: str,
        document_revision: Optional[int],
    ) -> bool:
        if self._closing or not run_id or not document_key:
            return False
        task = self.task_for_run(run_id)
        if task is None or task.cleaned or task.terminal:
            return False
        if document_key not in task.document_keys:
            return False
        expected = task.document_revision.get(document_key)
        return document_revision is not None and expected == int(document_revision)

    def begin_closing(self) -> tuple[Any, ...]:
        """Reject future starts/events and latch cancellation for active work."""
        self._closing = True
        workers = []
        for task in self._tasks.values():
            if task.cleaned:
                continue
            task.close_requested = True
            self.request_stop(task)
            if task.worker is not None:
                workers.append(task.worker)
        return tuple(workers)

    def cancel_closing(self) -> None:
        """Return to the program after an interrupted close attempt."""
        self._closing = False

    def capabilities(self) -> TranslationCapabilities:
        task = self.active_task()
        idle = task is None and not self._closing
        stoppable = bool(
            task is not None
            and task.phase in {TaskPhase.PREPARING, TaskPhase.RUNNING}
            and not self._closing
        )
        return TranslationCapabilities(
            can_start_translation=idle,
            can_mutate_document=idle,
            can_delete=idle,
            can_clear=idle,
            can_retry=idle,
            can_close=task is None,
            can_stop=stoppable,
            closing=self._closing,
            active_run_id=task.run_id if task is not None else None,
        )

    def _owns(self, task: TranslationTask) -> bool:
        return self._tasks.get(task.task_id) is task
