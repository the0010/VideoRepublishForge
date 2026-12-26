from __future__ import annotations

import random
from itertools import permutations

import pytest

from gui.translation_tasks import (
    TaskOutcome,
    TaskPhase,
    TranslationTaskRegistry,
)


def _start(registry: TranslationTaskRegistry, run_id: str = "run-1"):
    task = registry.try_start(
        "single", ["a.srt"], {"a.srt": 1}, run_id=run_id
    )
    assert task is not None
    return task


@pytest.mark.parametrize(
    ("phase", "can_stop", "can_start", "can_mutate", "can_close"),
    [
        (TaskPhase.PREPARING, True, False, False, False),
        (TaskPhase.RUNNING, True, False, False, False),
        (TaskPhase.STOP_REQUESTED, False, False, False, False),
        (TaskPhase.DRAINING, False, False, False, False),
        (TaskPhase.SUCCEEDED, False, False, False, False),
        (TaskPhase.FAILED, False, False, False, False),
        (TaskPhase.CANCELLED, False, False, False, False),
        (TaskPhase.CLEANED, False, True, True, True),
    ],
)
def test_capability_table_for_every_task_phase(
    phase, can_stop, can_start, can_mutate, can_close
):
    registry = TranslationTaskRegistry()
    task = _start(registry)
    task.phase = phase

    capabilities = registry.capabilities()

    assert capabilities.can_stop is can_stop
    assert capabilities.can_start_translation is can_start
    assert capabilities.can_mutate_document is can_mutate
    assert capabilities.can_delete is can_mutate
    assert capabilities.can_clear is can_mutate
    assert capabilities.can_retry is can_start
    assert capabilities.can_close is can_close


def test_only_one_mutating_translation_can_exist_until_physical_cleanup():
    registry = TranslationTaskRegistry()
    first = _start(registry)

    for kind in ("single", "continue", "batch", "retranslate"):
        assert registry.try_start(kind, ["b.srt"], {"b.srt": 1}) is None

    assert registry.finish(first, TaskOutcome.SUCCEEDED)
    assert registry.try_start("batch", ["b.srt"], {"b.srt": 1}) is None
    assert registry.cleanup(first)
    assert registry.cleanup(first) is False
    assert first.cleanup_count == 1
    assert registry.try_start("batch", ["b.srt"], {"b.srt": 1}) is not None


def test_running_task_cannot_be_cleaned_without_its_finished_worker():
    class Worker:
        running = True

        def isRunning(self):
            return self.running

    registry = TranslationTaskRegistry()
    task = _start(registry)
    worker = Worker()
    registry.attach_worker(task, worker)
    registry.mark_running(task)

    assert registry.cleanup(task) is False
    assert registry.active_task() is task
    assert registry.cleanup(task, object()) is False
    assert registry.cleanup(task, worker) is False
    worker.running = False
    assert registry.cleanup(task, worker) is True
    assert task.outcome is TaskOutcome.FAILED


def test_worker_operations_reject_missing_task():
    registry = TranslationTaskRegistry()
    worker = object()

    assert registry.attach_worker(None, worker) is False
    assert registry.replace_worker(None, worker, object()) is False
    assert registry.detach_worker(None, worker) is False


def test_stop_is_latched_during_preparation_and_is_idempotent():
    registry = TranslationTaskRegistry()
    task = _start(registry)
    worker = object()

    assert registry.request_stop(task)
    assert registry.request_stop(task)
    assert task.phase is TaskPhase.STOP_REQUESTED
    assert registry.attach_worker(task, worker)
    assert registry.mark_running(task)
    assert task.phase is TaskPhase.STOP_REQUESTED


def test_event_admission_requires_run_document_revision_and_nonterminal_state():
    registry = TranslationTaskRegistry()
    task = _start(registry)
    registry.mark_running(task)

    assert registry.accept_event(task.run_id, "a.srt", 1)
    assert not registry.accept_event("old-run", "a.srt", 1)
    assert not registry.accept_event(task.run_id, "b.srt", 1)
    assert not registry.accept_event(task.run_id, "a.srt", 2)

    registry.finish(task, TaskOutcome.SUCCEEDED)
    assert not registry.accept_event(task.run_id, "a.srt", 1)


def test_delete_and_reimport_same_path_rejects_the_old_generation():
    registry = TranslationTaskRegistry()
    old = _start(registry)
    assert registry.accept_event(old.run_id, "a.srt", 1)
    registry.finish(old, TaskOutcome.CANCELLED)
    registry.cleanup(old)

    new = registry.try_start("single", ["a.srt"], {"a.srt": 2}, run_id="run-2")
    assert new is not None
    assert not registry.accept_event(old.run_id, "a.srt", 2)
    assert not registry.accept_event(new.run_id, "a.srt", 1)
    assert registry.accept_event(new.run_id, "a.srt", 2)


def test_close_rejects_starts_continuations_and_all_old_events():
    registry = TranslationTaskRegistry()
    task = _start(registry)
    worker = object()
    registry.attach_worker(task, worker)

    assert registry.begin_closing() == (worker,)
    assert task.phase is TaskPhase.STOP_REQUESTED
    assert registry.try_start("continue", ["a.srt"], {"a.srt": 1}) is None
    assert not registry.accept_event(task.run_id, "a.srt", 1)
    assert not registry.capabilities().can_close

    registry.finish(task, task.cancel_outcome)
    assert task.outcome is TaskOutcome.CLOSED
    assert not registry.capabilities().can_close
    assert registry.cleanup(task, worker) is True
    assert registry.capabilities().can_close


def test_physical_finish_after_close_has_distinct_outcome():
    registry = TranslationTaskRegistry()
    task = _start(registry)
    worker = object()
    registry.attach_worker(task, worker)
    registry.mark_running(task)

    registry.begin_closing()
    registry.cancel_closing()
    assert registry.cleanup(task, worker)
    assert task.outcome is TaskOutcome.CLOSED


def test_fixed_seed_lifecycle_stress_preserves_all_invariants():
    """750 deterministic user/worker actions reproduce with seed + prefix."""

    actions = (
        "start",
        "stop",
        "running",
        "success",
        "fail",
        "cancel",
        "cleanup",
        "event",
        "stale_event",
        "delete",
        "clear",
        "retry",
        "close",
    )
    for seed in range(32):
        randomizer = random.Random(seed)
        registry = TranslationTaskRegistry()
        revision = 1
        history: list[str] = []

        for index in range(750):
            action = randomizer.choice(actions)
            history.append(action)
            task = registry.active_task()

            if action in {"start", "retry"}:
                registry.try_start(
                    randomizer.choice(("single", "continue", "batch", "retranslate")),
                    ["a.srt"],
                    {"a.srt": revision},
                    run_id=f"{seed}-{index}",
                )
            elif action == "stop":
                registry.request_stop()
            elif action == "running" and task is not None:
                registry.mark_running(task)
            elif action in {"success", "fail", "cancel"} and task is not None:
                outcome = {
                    "success": TaskOutcome.SUCCEEDED,
                    "fail": TaskOutcome.FAILED,
                    "cancel": TaskOutcome.CANCELLED,
                }[action]
                registry.finish(task, outcome)
            elif action == "cleanup" and task is not None:
                registry.cleanup(task)
            elif action == "event" and task is not None:
                registry.accept_event(task.run_id, "a.srt", revision)
            elif action == "stale_event" and task is not None:
                assert not registry.accept_event("stale", "a.srt", revision)
            elif action in {"delete", "clear"}:
                if registry.capabilities().can_delete:
                    revision += 1
            elif action == "close":
                registry.begin_closing()

            try:
                live = [item for item in registry.tasks() if not item.cleaned]
                assert len(live) <= 1
                assert all(item.cleanup_count <= 1 for item in registry.tasks())
                if registry.closing:
                    assert not registry.capabilities().can_start_translation
                for item in registry.tasks():
                    if item.terminal:
                        assert not registry.accept_event(
                            item.run_id, "a.srt", item.document_revision.get("a.srt")
                        )
            except AssertionError as error:
                prefix = history[: index + 1]
                raise AssertionError(
                    f"translation lifecycle stress failed: seed={seed}, actions={prefix}"
                ) from error


@pytest.mark.parametrize(
    "ordering", list(permutations(("progress", "result", "error", "finished")))
)
def test_signal_permutations_produce_one_terminal_and_one_cleanup(ordering):
    registry = TranslationTaskRegistry()
    task = _start(registry)
    worker = object()
    registry.attach_worker(task, worker)
    registry.mark_running(task)
    admitted_progress = 0

    for signal in ordering:
        if signal == "progress":
            admitted_progress += int(
                registry.accept_event(task.run_id, "a.srt", 1)
            )
        elif signal == "result":
            if registry.accept_event(task.run_id, "a.srt", 1):
                registry.finish(task, TaskOutcome.SUCCEEDED)
        elif signal == "error":
            if registry.accept_event(task.run_id, "a.srt", 1):
                registry.finish(task, TaskOutcome.FAILED)
        else:
            registry.cleanup(task, worker)

    assert task.phase is TaskPhase.CLEANED
    assert task.cleanup_count == 1
    assert admitted_progress in {0, 1}
    assert not registry.accept_event(task.run_id, "a.srt", 1)
