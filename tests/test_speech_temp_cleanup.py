from __future__ import annotations

import json

from subforge_app.speech.temp_cleanup import sweep_orphan_speech_tasks


def _owned_task(root, job_id: str, *, pid: int, created_at: float, token: str | None = None):
    task_dir = root / job_id
    task_dir.mkdir(parents=True)
    marker = {
        "job_id": job_id,
        "pid": pid,
        "created_at": created_at,
        "token": token or job_id,
        "process_start_time": created_at,
        "owned_files": [],
    }
    (task_dir / "speech-worker-owner.json").write_text(
        json.dumps(marker), encoding="utf-8"
    )
    (task_dir / "temporary.bin").write_bytes(b"owned")
    return task_dir


def test_sweep_removes_only_old_dead_owned_speech_tasks(tmp_path) -> None:
    root = tmp_path / "speech"
    root.mkdir()
    now = 10_000_000.0
    old_id = "1" * 32
    young_id = "2" * 32
    alive_id = "3" * 32
    protected_id = "4" * 32
    invalid_id = "5" * 32

    old_task = _owned_task(root, old_id, pid=101, created_at=now - 90_000)
    young_task = _owned_task(root, young_id, pid=102, created_at=now - 60)
    alive_task = _owned_task(root, alive_id, pid=103, created_at=now - 90_000)
    protected_task = _owned_task(root, protected_id, pid=104, created_at=now - 90_000)
    invalid_task = _owned_task(root, invalid_id, pid=105, created_at=now - 90_000, token="other")

    removed = sweep_orphan_speech_tasks(
        root,
        protected_job_ids={protected_id},
        now=now,
        is_pid_alive=lambda pid: pid == 103,
    )

    assert removed == (str(old_task),)
    assert not old_task.exists()
    assert young_task.exists()
    assert alive_task.exists()
    assert protected_task.exists()
    assert invalid_task.exists()
