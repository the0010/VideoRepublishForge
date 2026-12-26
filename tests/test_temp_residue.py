"""Residue accounting: preserved download sandboxes and transcription scratch files.

Both halves exist for the same reason -- a process that keeps bytes on disk so a
later run can reuse them must also be the thing that guarantees those bytes are
eventually collected, or "resumable" silently becomes "leaked".
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from media_source.partial_registry import (
    PathProbeResult,
    PartialDownloadRegistry,
    probe_directory,
)
from whisper_transcribe.temp_cleanup import (
    is_job_output_scratch,
    job_scratch_dir,
    scratch_owner_pid,
    sweep_orphan_temp_artifacts,
    sweep_output_residue,
)


# --------------------------------------------------------------- download parts


def _sandbox(root: Path, name: str, size: int = 1024) -> Path:
    task_dir = root / ".subforge_temp" / name
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "video.mp4.part").write_bytes(b"\0" * size)
    return task_dir


def _age(task_dir: Path, days: float = 30) -> Path:
    """Backdate the sandbox *and its contents*.

    The sweep looks at the newest file inside, not just the directory: a resumed
    download appends to a .part without touching the directory's own mtime.
    """
    when = time.time() - days * 24 * 3600
    for path in [*task_dir.rglob("*"), task_dir]:
        os.utime(path, (when, when))
    return task_dir


def _unreachable_probe(*paths: Path):
    unreachable = {Path(os.path.abspath(str(path))) for path in paths}

    def probe(path: Path) -> PathProbeResult:
        if path in unreachable:
            return PathProbeResult.UNREACHABLE
        return probe_directory(path)

    return probe


def test_directory_probe_distinguishes_a_directory_from_reachable_missing_path(
    tmp_path: Path,
):
    assert probe_directory(tmp_path) is PathProbeResult.DIRECTORY
    assert probe_directory(tmp_path / "missing") is PathProbeResult.MISSING


def test_registry_reports_recorded_sandboxes_with_live_sizes(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa", size=2048)

    registry.record(task_dir, output_dir=str(tmp_path), filename="clip", source_url="u")
    entries = registry.entries()

    assert len(entries) == 1
    assert entries[0].task_dir == task_dir
    assert entries[0].size_bytes == 2048
    assert registry.total_bytes() == 2048


def test_registry_refuses_to_advertise_a_sandbox_that_was_never_written(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)

    registry.record(tmp_path / ".subforge_temp" / "task_missing")

    assert registry.entries() == ()


def test_registry_keeps_queued_metadata_until_a_crash_partial_becomes_visible(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = tmp_path / "downloads" / ".subforge_temp" / "task_queued"

    # Queue admission happens before yt-dlp has created the sandbox. A hard exit
    # after it starts writing must still leave enough information for the next
    # process to show the title and URL back to the user.
    registry.register_pending(
        task_dir,
        output_dir=str(tmp_path / "downloads"),
        filename="fallback-name",
        source_url="https://example.test/watch?v=queued",
        title="Queued video",
    )
    assert registry.entries() == ()

    _sandbox(tmp_path / "downloads", "task_queued", size=2048)

    entry = PartialDownloadRegistry(tmp_path).entries()[0]
    assert entry.title == "Queued video"
    assert entry.source_url == "https://example.test/watch?v=queued"
    assert entry.filename == "fallback-name"


def test_recording_an_absent_sandbox_clears_its_pending_metadata(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = tmp_path / "downloads" / ".subforge_temp" / "task_never_started"

    registry.register_pending(task_dir, source_url="https://example.test/watch")
    registry.record(task_dir)

    assert registry._load() == []


def test_recording_the_same_sandbox_twice_refreshes_rather_than_duplicates(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")

    registry.record(task_dir, now=100.0)
    registry.record(task_dir, now=500.0)

    entries = registry.entries()
    assert len(entries) == 1
    assert entries[0].updated_at == 500.0


def test_forget_keeps_the_bytes_and_discard_removes_them(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa", size=64)
    registry.record(task_dir)

    registry.forget(task_dir)
    assert registry.entries() == ()
    assert task_dir.is_dir(), "forgetting a resumed task must not delete its .part files"

    registry.record(task_dir)
    freed = registry.discard(task_dir)

    assert freed == 64
    assert not task_dir.exists()
    assert registry.entries() == ()


def test_sweep_reclaims_aged_records_and_keeps_recent_ones(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    stale = _age(_sandbox(tmp_path / "downloads", "task_old", size=128))
    fresh = _sandbox(tmp_path / "downloads", "task_new", size=256)
    registry.record(stale, now=time.time() - 30 * 24 * 3600)
    registry.record(fresh, now=time.time())

    result = registry.sweep()

    assert result.removed_dirs == 1
    assert result.freed_bytes == 128
    assert not stale.exists()
    assert fresh.is_dir()
    assert [entry.task_dir for entry in registry.entries()] == [fresh]


def test_sweep_collects_crash_orphans_that_were_never_recorded(tmp_path: Path):
    """A run killed before it could write a record still leaves a sandbox behind."""
    registry = PartialDownloadRegistry(tmp_path)
    known = _sandbox(tmp_path / "downloads", "task_known")
    orphan = _age(_sandbox(tmp_path / "downloads", "task_orphan", size=512))
    registry.record(known, now=time.time())

    result = registry.sweep()

    assert not orphan.exists()
    assert known.is_dir()
    assert result.removed_dirs == 1


def test_sweep_prunes_records_whose_directory_is_already_gone(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.record(task_dir)
    shutil.rmtree(task_dir)

    result = registry.sweep()

    assert result.pruned_records == 1
    assert registry.entries() == ()


def test_sweep_keeps_record_and_root_when_their_volume_is_unreachable(tmp_path: Path):
    temp_root = tmp_path / "offline" / ".subforge_temp"
    task_dir = temp_root / "task_aaa"
    registry = PartialDownloadRegistry(
        tmp_path,
        path_probe=_unreachable_probe(task_dir, temp_root),
    )
    registry.register_pending(task_dir, title="Offline video")
    registry.note_root(temp_root)

    result = registry.sweep()

    assert result.pruned_records == 0
    assert [record["title"] for record in registry._load()] == ["Offline video"]
    assert registry._load_roots() == [str(temp_root)]


def test_discard_all_wipes_every_recorded_sandbox(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    first = _sandbox(tmp_path / "downloads", "task_a", size=10)
    second = _sandbox(tmp_path / "other", "task_b", size=20)
    registry.record(first)
    registry.record(second)

    result = registry.discard_all()

    assert result.removed_dirs == 2
    assert result.freed_bytes == 30
    assert not first.exists() and not second.exists()
    assert registry.entries() == ()


@pytest.mark.serial
def test_concurrent_records_never_lose_an_entry(tmp_path: Path):
    """全部写操作都是无锁的 load → modify → save，而 _save 整文件覆盖写：
    并发写会互相丢记录，沙箱失去 title/source_url 后在「上次未完成下载」里消失。"""

    registry = PartialDownloadRegistry(tmp_path)
    sandboxes = [
        _sandbox(tmp_path / "downloads", f"task_{index:016x}") for index in range(20)
    ]
    start = threading.Barrier(len(sandboxes))
    errors: list[BaseException] = []

    def worker(task_dir: Path) -> None:
        try:
            start.wait(timeout=10)
            registry.record(
                task_dir,
                output_dir=str(tmp_path),
                filename=task_dir.name,
                source_url=f"https://example.test/{task_dir.name}",
                title=task_dir.name,
            )
        except BaseException as error:  # noqa: BLE001 - 转交给主线程断言
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(path,)) for path in sandboxes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    recorded = {entry.task_dir for entry in registry.entries()}
    assert recorded == set(sandboxes)
    assert all(entry.source_url for entry in registry.entries())


def test_concurrent_writes_leave_no_temporary_file_behind(tmp_path: Path):
    """正向对照：临时文件名带 PID 与随机后缀，写完必须全部消失。"""

    registry = PartialDownloadRegistry(tmp_path)
    for index in range(5):
        registry.record(_sandbox(tmp_path / "downloads", f"task_{index:016x}"))

    assert list(registry.state_dir.glob("*.tmp")) == []
    assert registry.path.is_file()


def test_registry_survives_a_corrupt_state_file(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text("{not json", encoding="utf-8")

    assert registry.entries() == ()

    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.record(task_dir)

    assert len(registry.entries()) == 1


def test_registry_sanitizes_malformed_display_metadata(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [{
                "task_dir": str(task_dir),
                "output_dir": ["not", "a", "path"],
                "filename": 42,
                "source_url": {"not": "a URL"},
                "title": ["not", "a title"],
                "updated_at": "invalid",
            }],
        }),
        encoding="utf-8",
    )

    entry = registry.entries()[0]

    assert entry.output_dir == ""
    assert entry.filename == ""
    assert entry.source_url == ""
    assert entry.title == ""


# ------------------------------------------------------ transcription scratch


def _wave(root: Path, token: str, pid: int, size: int = 100) -> Path:
    path = root / f"whisper_in_{token}_{pid}_abcd.wav"
    path.write_bytes(b"\0" * size)
    return path


def test_scratch_owner_pid_reads_both_filename_shapes(tmp_path: Path):
    assert scratch_owner_pid("whisper_in_deadbeef_4242_x1.wav") == 4242
    assert scratch_owner_pid("subforge_whisper_params_deadbeef_4242.json") == 4242
    assert scratch_owner_pid(
        f"subforge_whisper_output_{'a' * 32}_4242.srt"
    ) == 4242
    assert scratch_owner_pid("whisper_in_deadbeef_legacy.wav") is None


def test_scratch_output_cleanup_only_matches_the_owning_job_shape(tmp_path: Path):
    token = "a" * 32
    job_dir = job_scratch_dir(token, root=tmp_path)
    job_dir.mkdir()
    output = job_dir / f"subforge_whisper_output_{token}_4242.srt"
    unrelated = job_dir / f"subforge_whisper_output_{token}_notes.txt"
    output.write_text("temporary subtitle", encoding="utf-8")
    unrelated.write_text("keep this", encoding="utf-8")

    assert is_job_output_scratch(output, token)
    assert not is_job_output_scratch(unrelated, token)

    result = sweep_orphan_temp_artifacts(
        tmp_path, is_pid_alive=lambda _pid: False
    )

    assert not output.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep this"
    assert result.removed_files == 1


def test_sweep_removes_wavs_of_dead_owners_and_keeps_live_ones(tmp_path: Path):
    dead = _wave(tmp_path, "aaaa", 111, size=300)
    live = _wave(tmp_path, "bbbb", 222, size=400)

    result = sweep_orphan_temp_artifacts(
        tmp_path, is_pid_alive=lambda pid: pid == 222
    )

    assert not dead.exists()
    assert live.exists()
    assert result.removed_files == 1
    assert result.freed_bytes == 300


def test_sweep_removes_params_files_of_dead_owners(tmp_path: Path):
    params = tmp_path / "subforge_whisper_params_aaaa_111.json"
    params.write_text("{}", encoding="utf-8")

    sweep_orphan_temp_artifacts(tmp_path, is_pid_alive=lambda _pid: False)

    assert not params.exists()


def test_sweep_reclaims_an_owned_job_directory_without_touching_unknown_children(
    tmp_path: Path,
):
    token = "a" * 32
    job_dir = job_scratch_dir(token, root=tmp_path)
    job_dir.mkdir()
    wav = _wave(job_dir, token, 111, size=256)

    result = sweep_orphan_temp_artifacts(
        tmp_path, is_pid_alive=lambda _pid: False
    )

    assert not wav.exists()
    assert not job_dir.exists()
    assert result.freed_bytes == 256

    protected_dir = job_scratch_dir("b" * 32, root=tmp_path)
    protected_dir.mkdir()
    protected = _wave(protected_dir, "b" * 32, 222, size=128)
    (protected_dir / "unrecognized.txt").write_text("keep", encoding="utf-8")

    sweep_orphan_temp_artifacts(
        tmp_path, is_pid_alive=lambda _pid: False
    )

    assert not protected.exists()
    assert (protected_dir / "unrecognized.txt").exists()


def test_sweep_never_touches_a_protected_token(tmp_path: Path):
    """A job whose subprocess has not spawned yet still owns its params file."""
    params = tmp_path / "subforge_whisper_params_aaaa_111.json"
    params.write_text("{}", encoding="utf-8")

    sweep_orphan_temp_artifacts(
        tmp_path, is_pid_alive=lambda _pid: False, protected_tokens=["aaaa"]
    )

    assert params.exists()


def test_sweep_falls_back_to_age_for_legacy_names_without_a_pid(tmp_path: Path):
    recent = tmp_path / "whisper_in_aaaa_leftover.wav"
    recent.write_bytes(b"\0")
    aged = tmp_path / "whisper_in_bbbb_leftover.wav"
    aged.write_bytes(b"\0")
    old = time.time() - 48 * 3600
    os.utime(aged, (old, old))

    sweep_orphan_temp_artifacts(tmp_path, is_pid_alive=lambda _pid: False)

    assert recent.exists(), "an unowned file younger than the cutoff may still be in use"
    assert not aged.exists()


def test_sweep_ignores_unrelated_files_in_the_temp_directory(tmp_path: Path):
    bystander = tmp_path / "important.wav"
    bystander.write_bytes(b"\0")

    sweep_orphan_temp_artifacts(tmp_path, is_pid_alive=lambda _pid: False)

    assert bystander.exists()


def test_sweep_on_a_missing_directory_is_a_no_op(tmp_path: Path):
    result = sweep_orphan_temp_artifacts(tmp_path / "nope")

    assert result.removed_files == 0


def test_sweep_reaches_extra_roots_that_have_no_record_at_all(tmp_path: Path):
    """A crash before the first record leaves a sandbox the registry cannot name."""
    registry = PartialDownloadRegistry(tmp_path)
    orphan = _age(_sandbox(tmp_path / "downloads", "task_orphan", size=99))

    result = registry.sweep(extra_roots=[tmp_path / "downloads" / ".subforge_temp"])

    assert not orphan.exists()
    assert result.removed_dirs == 1
    assert result.freed_bytes == 99


def test_discard_keeps_the_record_when_the_directory_survives(tmp_path: Path, monkeypatch):
    """A locked .part must stay tracked; reporting it freed would orphan it."""
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa", size=77)
    registry.record(task_dir)
    monkeypatch.setattr(
        "media_source.partial_registry.shutil.rmtree", lambda *a, **k: None
    )

    freed = registry.discard(task_dir)

    assert freed == 0
    assert [entry.task_dir for entry in registry.entries()] == [task_dir]


def test_discard_all_keeps_the_records_it_could_not_delete(tmp_path: Path, monkeypatch):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.record(task_dir)
    monkeypatch.setattr(
        "media_source.partial_registry.shutil.rmtree", lambda *a, **k: None
    )

    result = registry.discard_all()

    assert result.removed_dirs == 0
    assert [entry.task_dir for entry in registry.entries()] == [task_dir]


def test_record_and_discards_keep_metadata_when_the_volume_is_unreachable(
    tmp_path: Path,
):
    task_dir = tmp_path / "offline" / ".subforge_temp" / "task_aaa"
    registry = PartialDownloadRegistry(
        tmp_path,
        path_probe=_unreachable_probe(task_dir),
    )
    registry.register_pending(task_dir, title="Offline video")

    registry.record(task_dir)
    assert [record["title"] for record in registry._load()] == ["Offline video"]

    assert registry.discard(task_dir) == 0
    assert [record["title"] for record in registry._load()] == ["Offline video"]

    assert registry.discard_all().removed_dirs == 0
    assert [record["title"] for record in registry._load()] == ["Offline video"]


def test_sweep_spares_an_aged_record_whose_files_are_still_being_written(tmp_path: Path):
    """Another app instance resuming the same download must not be swept away."""
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_live")
    registry.record(task_dir, now=time.time() - 30 * 24 * 3600)

    result = registry.sweep()

    assert task_dir.is_dir()
    assert result.removed_dirs == 0


def test_registry_tolerates_a_non_numeric_timestamp(tmp_path: Path):
    """A hand-edited state file must not raise out of the page constructor."""
    import json

    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [{"task_dir": str(task_dir), "updated_at": "yesterday"}],
        }),
        encoding="utf-8",
    )

    assert len(registry.entries()) == 1
    assert registry.sweep().removed_dirs in (0, 1)


def test_registry_tolerates_a_timestamp_too_large_for_float(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [{"task_dir": str(task_dir), "updated_at": 10**400}],
        }),
        encoding="utf-8",
    )

    entry = registry.entries()[0]

    assert entry.updated_at == 0.0


def test_registry_keeps_only_the_newest_record_for_each_task_dir(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    task_dir = _sandbox(tmp_path / "downloads", "task_aaa")
    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [
                {"task_dir": str(task_dir), "title": "Old", "updated_at": 100},
                {"task_dir": str(task_dir), "title": "New", "updated_at": 200},
            ],
        }),
        encoding="utf-8",
    )

    entries = registry.entries()

    assert len(entries) == 1
    assert entries[0].title == "New"


def test_sweep_stops_trusting_a_live_pid_once_the_file_is_ancient(tmp_path: Path):
    """Windows recycles PIDs; a reused number must not shield a WAV forever."""
    ancient = _wave(tmp_path, "aaaa", 111, size=500)
    old = time.time() - 30 * 24 * 3600
    os.utime(ancient, (old, old))
    recent = _wave(tmp_path, "bbbb", 111, size=500)

    result = sweep_orphan_temp_artifacts(tmp_path, is_pid_alive=lambda _pid: True)

    assert not ancient.exists()
    assert recent.exists()
    assert result.removed_files == 1


def test_output_sweep_reclaims_dead_whisper_locks_and_keeps_live_ones(tmp_path: Path):
    dead = tmp_path / "dead.srt.whisper.lock"
    dead.write_text(json.dumps({"pid": 111, "job_id": "dead"}), encoding="utf-8")
    live = tmp_path / "live.srt.whisper.lock"
    live.write_text(json.dumps({"pid": 222, "job_id": "live"}), encoding="utf-8")

    result = sweep_output_residue(
        tmp_path,
        is_pid_alive=lambda pid: pid == 222,
    )

    assert not dead.exists()
    assert live.exists()
    assert result.removed_files == 1


def test_output_sweep_only_reclaims_aged_malformed_whisper_locks(tmp_path: Path):
    recent = tmp_path / "recent.srt.whisper.lock"
    recent.write_text("broken", encoding="utf-8")
    aged = tmp_path / "aged.srt.whisper.lock"
    aged.write_text("broken", encoding="utf-8")
    old = time.time() - 7200
    os.utime(aged, (old, old))

    sweep_output_residue(tmp_path, max_age_seconds=3600)

    assert recent.exists()
    assert not aged.exists()


def test_output_sweep_reclaims_only_whisper_publish_temporaries(tmp_path: Path):
    temporary = tmp_path / f"subforge-whisper-{'a' * 32}.tmp_whisper"
    bystander = tmp_path / "subforge-whisper-not-a-token.tmp_whisper"
    temporary.write_bytes(b"unfinished publish")
    bystander.write_bytes(b"unrelated")
    old = time.time() - 7200
    os.utime(temporary, (old, old))
    os.utime(bystander, (old, old))

    result = sweep_output_residue(tmp_path, max_age_seconds=3600)

    assert not temporary.exists()
    assert bystander.exists()
    assert result.removed_files == 1


def test_registry_refuses_paths_that_do_not_look_like_a_sandbox(tmp_path: Path):
    """The registry hands paths to rmtree; a corrupt state file must not aim it."""
    import json

    registry = PartialDownloadRegistry(tmp_path)
    victim = tmp_path / "documents"
    victim.mkdir()
    (victim / "thesis.txt").write_text("important", encoding="utf-8")

    registry.record(victim)
    assert registry.entries() == ()

    registry.state_dir.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({
            "version": 1,
            "entries": [{"task_dir": str(victim)}, {"task_dir": ""}],
        }),
        encoding="utf-8",
    )

    assert registry.entries() == ()
    registry.discard_all()
    registry.sweep()

    assert (victim / "thesis.txt").exists()


def test_noted_roots_survive_to_the_next_sweep(tmp_path: Path):
    """A crash before the first record still leaves a findable sandbox."""
    temp_root = tmp_path / "downloads" / ".subforge_temp"
    PartialDownloadRegistry(tmp_path).note_root(temp_root)

    # Next launch: fresh instance, no records, sandbox left by the dead process.
    orphan = _age(_sandbox(tmp_path / "downloads", "task_crashed", size=321))
    result = PartialDownloadRegistry(tmp_path).sweep()

    assert not orphan.exists()
    assert result.freed_bytes == 321


def test_note_root_rejects_anything_that_is_not_a_sandbox_root(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    registry.note_root(tmp_path / "downloads")

    assert registry._load_roots() == []


def test_orphans_are_visible_and_collectable_without_waiting_out_retention(tmp_path: Path):
    """Crash residue has no record; the cleanup button must still see and wipe it."""
    registry = PartialDownloadRegistry(tmp_path)
    temp_root = tmp_path / "downloads" / ".subforge_temp"
    registry.note_root(temp_root)
    orphan = _age(_sandbox(tmp_path / "downloads", "task_crashed", size=640), days=0.01)

    count, size = registry.orphan_bytes(min_idle_seconds=1)

    assert (count, size) == (1, 640)

    result = registry.discard_orphans(min_idle_seconds=1)

    assert not orphan.exists()
    assert result.removed_dirs == 1


def test_orphan_cleanup_spares_a_freshly_written_sandbox(tmp_path: Path):
    """The idle grace is a concurrent instance's only protection here."""
    registry = PartialDownloadRegistry(tmp_path)
    registry.note_root(tmp_path / "downloads" / ".subforge_temp")
    active = _sandbox(tmp_path / "downloads", "task_active")

    assert registry.orphans()[:1] == ()

    result = registry.discard_orphans()

    assert active.is_dir()
    assert result.removed_dirs == 0


def test_orphan_cleanup_spares_an_explicitly_protected_sandbox(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    registry.note_root(tmp_path / "downloads" / ".subforge_temp")
    live = _age(_sandbox(tmp_path / "downloads", "task_live"), days=0.01)

    result = registry.discard_orphans(protected=[live], min_idle_seconds=1)

    assert live.is_dir()
    assert result.removed_dirs == 0


def test_sweep_does_not_persist_a_root_it_just_deleted(tmp_path: Path):
    registry = PartialDownloadRegistry(tmp_path)
    temp_root = tmp_path / "downloads" / ".subforge_temp"
    registry.note_root(temp_root)
    _age(_sandbox(tmp_path / "downloads", "task_orphan"))

    registry.sweep()

    assert not temp_root.exists()
    assert registry._load_roots() == []


def test_sweep_ignores_an_extra_root_that_is_not_a_sandbox_root(tmp_path: Path):
    """extra_roots feeds rmtree too, so it gets the same shape guard as records."""
    registry = PartialDownloadRegistry(tmp_path)
    victim = tmp_path / "documents"
    (victim / "task_notasandbox").mkdir(parents=True)
    old = time.time() - 30 * 24 * 3600
    os.utime(victim / "task_notasandbox", (old, old))

    registry.sweep(extra_roots=[victim])

    assert (victim / "task_notasandbox").is_dir()


# --------------------------------------------- 清扫在哪条线程、哪个时机上跑


@pytest.mark.serial
def test_the_startup_sweep_runs_once_off_the_gui_thread(qtbot, monkeypatch):
    """启动清扫必须真的跑，而且不能跑在 GUI 线程上。

    `sweep_orphan_temp_artifacts` 要 glob 整个 %TEMP%，耗时随目录条目数增长
    （本机 4665 项、冷缓存下 0.29 秒），压在构造函数里就是一段随机器使用时间
    变长的启动卡顿。挪到 QThreadPool 之后，「还跑不跑」就得单独钉住。
    """
    from PyQt5.QtCore import QThread
    from gui.pages.whisper_transcribe_page import WhisperTranscribePage

    calls: list[str] = []
    gui_thread = QThread.currentThread()

    def fake_sweep(root, **kwargs):
        calls.append("gui" if QThread.currentThread() is gui_thread else "worker")
        return sweep_orphan_temp_artifacts(root, **kwargs)

    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.sweep_orphan_temp_artifacts", fake_sweep
    )

    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    qtbot.waitUntil(lambda: len(calls) >= 1, timeout=10000)
    assert calls == ["worker"]


@pytest.mark.serial
def test_the_startup_sweep_reports_what_it_removed(qtbot, monkeypatch, tmp_path: Path):
    """结果要回到 GUI 线程上写日志，否则清扫等于悄悄发生。"""
    from gui.pages.whisper_transcribe_page import WhisperTranscribePage

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    _wave(scratch, "aaaa", 111, size=4096)
    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.scratch_root", lambda: scratch
    )
    monkeypatch.setattr(
        "whisper_transcribe.temp_cleanup.pid_is_alive", lambda _pid: False
    )

    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    logged: list[str] = []
    page.log_signal.connect(logged.append)

    qtbot.waitUntil(lambda: any("[清理]" in line for line in logged), timeout=10000)
    assert not (scratch / "whisper_in_aaaa_111_abcd.wav").exists()


@pytest.mark.serial
def test_shutdown_no_longer_sweeps_temp(qtbot, monkeypatch):
    """关窗路径上的第二次清扫已经删掉。

    留着它等于把同一段 %TEMP% 遍历再压进关窗的 GUI 线程一次（本机 0.027 秒，
    冷缓存下 0.29 秒）。删掉不漏东西：`temp_cleanup` 的判据是「owner 进程已死 +
    超过保留时长」，本来就是给下一次启动回收用的。
    """
    from gui.pages.whisper_transcribe_page import WhisperTranscribePage

    from PyQt5.QtCore import QThreadPool

    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    # 先把启动那一次异步清扫等干净，否则它会跑进下面的计数里——这个先后顺序
    # 本身就是「清扫已经不在 GUI 线程上」的旁证。
    assert QThreadPool.globalInstance().waitForDone(10000)
    calls: list[object] = []
    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.sweep_orphan_temp_artifacts",
        lambda root, **kwargs: calls.append(root),
    )

    page.shutdown()

    assert calls == []
