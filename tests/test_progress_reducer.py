import pytest

from gui.progress_reducer import ProgressReducer
from subforge_app.progress_events import PHASE_PLANNED, TranslationProgress


def _event(path="resumed.srt", sequence=1, **counts):
    return TranslationProgress(run_id="run", path=path, sequence=sequence, **counts)


def test_full_resume_does_not_add_checkpoint_successes_twice():
    reducer = ProgressReducer()
    reducer.begin_run(
        "run", {"resumed.srt": 484},
        succeeded_baselines={"resumed.srt": 0},
        initial_succeeded_counts={"resumed.srt": 240},
    )
    assert reducer.view().settled_count == 240

    reducer.apply(_event(
        phase=PHASE_PLANNED, target_count=484,
        settled_count=240, succeeded_count=240, total_batches=22,
    ))
    assert reducer.view().settled_count == 240
    reducer.apply(_event(
        sequence=2, target_count=484, settled_count=280,
        succeeded_count=280, batch_index=14, total_batches=22,
    ))
    view = reducer.view()
    assert view.settled_count == view.succeeded_count == 280
    assert view.percent == 57
    assert "批次 14/22 (57%)" in view.label


def test_subset_resume_adds_only_successes_outside_its_target():
    reducer = ProgressReducer()
    reducer.begin_run(
        "run", {"resumed.srt": 10},
        succeeded_baselines={"resumed.srt": 6},
        initial_succeeded_counts={"resumed.srt": 8},
    )
    reducer.apply(_event(target_count=4, settled_count=2, succeeded_count=2))
    assert reducer.view().settled_count == 8
    assert reducer.view().percent == 80
    reducer.apply(_event(sequence=2, target_count=4, settled_count=4, succeeded_count=4))
    assert reducer.view().settled_count == 10
    assert reducer.view().percent == 100


def test_live_full_resume_uses_the_same_non_overlapping_counts():
    reducer = ProgressReducer()
    reducer.begin_run("run", {"completed.srt": 20})
    reducer.settle("completed.srt", succeeded_count=20)
    reducer.register_task("resumed.srt", 484, initial_succeeded_count=240)
    reducer.apply(_event(target_count=484, settled_count=280, succeeded_count=280))
    view = reducer.view("completed.srt")
    assert view.target_count == 504
    assert view.settled_count == 300
    assert view.percent == 59
    assert reducer.view("resumed.srt").percent == view.percent


@pytest.mark.parametrize(("target", "settled", "expected"), [
    (100, 29, 29),
    (100, 57, 57),
    (484, 280, 57),
    (990, 986, 99),
    (10**20, 10**20 - 1, 99),
    (484, 484, 100),
])
def test_percentage_uses_exact_integer_floor(target, settled, expected):
    reducer = ProgressReducer()
    reducer.begin_run("run", {"resumed.srt": target})
    reducer.apply(_event(target_count=target, settled_count=settled, succeeded_count=settled))
    assert reducer.view().percent == expected


def test_recovered_failures_follow_the_latest_snapshot():
    reducer = ProgressReducer()
    reducer.begin_run("run", {"resumed.srt": 4})
    reducer.apply(_event(target_count=4, settled_count=2, succeeded_count=1, failed_count=1))
    assert reducer.view().failed_count == 1
    reducer.apply(_event(sequence=2, target_count=4, settled_count=3, succeeded_count=3))
    view = reducer.view()
    assert view.percent == 75
    assert view.succeeded_count == 3
    assert view.failed_count == view.failed_batches == 0
    assert "失败" not in view.label


def test_completion_can_clear_a_recovered_failure():
    reducer = ProgressReducer()
    reducer.begin_run("run", {"resumed.srt": 4})
    reducer.apply(_event(target_count=4, settled_count=2, succeeded_count=1, failed_count=1))
    reducer.settle("resumed.srt", succeeded_count=3, failed_count=0)
    assert reducer.view().settled_count == 3
    assert reducer.view().failed_count == 0
    assert reducer.view().percent == 75


def test_initial_counts_are_bounded_and_keep_the_baseline():
    reducer = ProgressReducer()
    reducer.begin_run(
        "run", {"resumed.srt": 10},
        succeeded_baselines={"resumed.srt": 6},
        initial_succeeded_counts={"resumed.srt": -2},
    )
    assert reducer.view().succeeded_count == 6
    reducer.register_task("resumed.srt", 10, 6, initial_succeeded_count=999)
    assert reducer.view().succeeded_count == 10
