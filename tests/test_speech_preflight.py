"""Slow component checks must leave the GUI responsive and remain cancellable."""

from copy import deepcopy
from threading import Event, get_ident

import pytest
from PyQt5 import sip
from PyQt5.QtCore import QObject, QTimer, pyqtSignal as Signal

from gui.pages import whisper_transcribe_page as speech_page
from subforge_app.components import package_leases, speech_models
from subforge_app.speech import runtime
from subforge_app.speech.settings import default_speech_settings


class _ProcessStub(QObject):
    readyReadStandardOutput = Signal()
    readyReadStandardError = Signal()
    errorOccurred = Signal(object)
    finished = Signal()
    starts = []

    def setWorkingDirectory(self, _directory):
        pass

    def setProcessEnvironment(self, _environment):
        pass

    def start(self, program, arguments):
        self.starts.append((program, arguments))

    def processId(self):
        return 0

    def kill(self):
        pass


@pytest.mark.serial
@pytest.mark.parametrize("outcome", ["success", "stop", "shutdown", "error", "destroy", "worker_start"])
def test_slow_preflight_preserves_gui_snapshot_slot_and_lease_lifecycle(
    qtbot, monkeypatch, tmp_path, outcome
):
    monkeypatch.setattr(speech_page.WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None)
    monkeypatch.setattr(speech_page.WhisperTranscribePage, "_sweep_orphan_temp_artifacts", lambda *a, **kw: None)
    monkeypatch.setattr(speech_page, "SPEECH_TEMP_DIR", tmp_path / "speech")
    monkeypatch.setattr(speech_page, "QProcess", _ProcessStub)
    monkeypatch.setattr(_ProcessStub, "starts", [])
    if outcome == "worker_start":
        def fail_start(*_args):
            raise RuntimeError("synthetic worker start failure")
        monkeypatch.setattr(_ProcessStub, "start", fail_start)
    model, runtime_root = tmp_path / "model", tmp_path / "runtime"
    model.mkdir()
    runtime_root.mkdir()
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"synthetic media")
    monkeypatch.setattr(speech_models, "resolve_speech_model", lambda *a, **kw: model)
    monkeypatch.setattr(speech_models, "resolved_model_revision", lambda *a, **kw: "frozen-revision")
    monkeypatch.setattr(runtime, "resolve_runtime", lambda *a, **kw: runtime_root)
    monkeypatch.setattr(runtime, "runtime_lock_digest", lambda *a: "frozen-lock")
    entered, unblock = Event(), Event()
    gui_thread = get_ident()
    validation_threads, lease_threads, leases = [], [], []
    acquire = package_leases.acquire_package_lease

    def acquire_recorded(*args, **kwargs):
        lease_threads.append(get_ident())
        lease = acquire(*args, **kwargs)
        leases.append(lease)
        return lease

    monkeypatch.setattr(package_leases, "acquire_package_lease", acquire_recorded)

    def validate(*_args):
        validation_threads.append(get_ident())
        entered.set()
        assert unblock.wait(5), "test did not release its synthetic validation gate"
        if outcome == "error":
            raise ValueError("synthetic invalid runtime")

    monkeypatch.setattr(runtime, "validate_runtime_directory", validate)
    page = speech_page.WhisperTranscribePage()
    qtbot.addWidget(page)
    settings = default_speech_settings()
    settings["selected_engine"] = "qwen3_asr"
    settings["alignment_by_engine"]["qwen3_asr"] = "none"
    settings["qwen3_asr"]["context"] = "Frozen context"
    settings["qwen3_asr"]["output_format"] = "txt"
    page._speech_snapshot = {"settings": settings, "inputs": {}, "output_format": "txt"}
    page._settings_snapshot = {"output": str(tmp_path)}
    page._transcription_session_active = True
    page._total_count = 1
    task = None
    try:
        page._launch_speech_job(str(media))
        (task,) = page._jobs
        qtbot.waitUntil(entered.is_set)
        assert validation_threads == [lease_threads[0]]
        assert validation_threads[0] != gui_thread
        assert len(leases) == 2
        assert all(not lease.released for lease in leases)

        heartbeats = []
        QTimer.singleShot(0, lambda: heartbeats.append(True))
        qtbot.waitUntil(lambda: bool(heartbeats))
        assert not unblock.is_set()
        assert not _ProcessStub.starts
        page._speech_snapshot["settings"]["qwen3_asr"]["context"] = "Changed later"
        page._settings_snapshot["output"] = "invalid later output"
        page._pending_inputs.append(str(tmp_path / "next.mp4"))
        page._try_start_next()
        assert len(page._jobs) == 1
        assert len(page._pending_inputs) == 1
        page._pending_inputs.clear()

        if outcome == "stop":
            page._stop(immediate=True)
        elif outcome == "shutdown":
            page.shutdown()
        elif outcome == "destroy":
            sip.delete(page)
        unblock.set()

        if outcome == "success":
            qtbot.waitUntil(lambda: bool(_ProcessStub.starts))
            (proc, job), = page._jobs.items()
            request = job["speech_request"]
            assert request.context == "Frozen context"
            assert request.output_directory == str(tmp_path.resolve())
            assert request.model_revision == "frozen-revision"
            assert request.runtime_lock_digest == "frozen-lock"
            assert job["leases"] == [task]
            assert all(not lease.released for lease in leases)
            page._jobs.pop(proc)
            page._cleanup_job_runtime_artifacts(job)
            proc.deleteLater()
        elif outcome != "destroy":
            qtbot.waitUntil(lambda: not page._jobs)
            assert not _ProcessStub.starts
            assert page._finished_count == 1
            view = page._job_views[str(media)]
            assert view["state"] == ("failed" if outcome in {"error", "worker_start"} else "stopped")
            if outcome == "error":
                assert "synthetic invalid runtime" in view["detail"]
            if outcome == "worker_start":
                assert "synthetic worker start failure" in view["detail"]

        qtbot.waitUntil(lambda: task not in speech_page._ACTIVE_SPEECH_PREFLIGHTS)
        assert all(lease.released for lease in leases)
        assert not list((tmp_path / "speech").glob("*/request.json"))
        if outcome == "success":
            page.shutdown()
    finally:
        unblock.set()
        if task is not None:
            task.cancel()
            qtbot.waitUntil(lambda: task not in speech_page._ACTIVE_SPEECH_PREFLIGHTS)


def test_alignment_preflight_keeps_source_srt_and_frozen_text(monkeypatch, tmp_path):
    model = tmp_path / "aligner"
    model.mkdir()
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"synthetic media")
    source = tmp_path / "source.srt"
    original = "1\n00:00:01,000 --> 00:00:02,000\nFrozen text\n"
    source.write_text(original, encoding="utf-8")
    monkeypatch.setattr(speech_page, "SPEECH_TEMP_DIR", tmp_path / "speech")
    monkeypatch.setattr(speech_models, "resolve_speech_model", lambda *a, **kw: model)
    monkeypatch.setattr(speech_models, "resolved_model_revision", lambda *a, **kw: "revision")
    monkeypatch.setattr(runtime, "resolve_runtime", lambda *a, **kw: model)
    monkeypatch.setattr(runtime, "validate_runtime_directory", lambda *a, **kw: model)
    monkeypatch.setattr(runtime, "runtime_lock_digest", lambda *a: "lock")
    monkeypatch.setattr(speech_page.WhisperTranscribePage, "_freeze_alignment_locator", lambda *a: {})
    settings = default_speech_settings()
    settings["alignment_by_engine"]["whisper_cpp"] = "qwen3_forced_aligner"
    settings["qwen3_forced_aligner"]["language"] = "English"
    snapshot = {"settings": settings, "inputs": {}, "output_format": "srt"}
    prepared = speech_page.WhisperTranscribePage._prepare_speech_job(
        str(media), deepcopy(snapshot), {"output": str(tmp_path)}, str(source), "align"
    )
    try:
        request = prepared["request"]
        assert request.task_type == "align"
        assert request.model_directory == str(model.resolve())
        assert request.text == "Frozen text"
        assert request.source_cues == (speech_page.SourceCue("1", "Frozen text", 1.0, 2.0),)
        assert source.read_text(encoding="utf-8") == original
    finally:
        for lease in reversed(prepared["leases"]):
            lease.release()


def test_preflight_thread_start_failure_returns_slot_without_retirement_leak(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(speech_page.WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None)
    monkeypatch.setattr(speech_page.WhisperTranscribePage, "_sweep_orphan_temp_artifacts", lambda *a, **k: None)
    page = speech_page.WhisperTranscribePage()
    qtbot.addWidget(page)
    page._speech_snapshot = {"settings": default_speech_settings(), "inputs": {}}
    page._settings_snapshot = {}
    monkeypatch.setattr(page, "_cleanup_job_runtime_artifacts", lambda job: None)
    monkeypatch.setattr(speech_page._SpeechPreflightTask, "start", lambda self: (_ for _ in ()).throw(RuntimeError("thread unavailable")))
    page._launch_speech_job(str(tmp_path / "clip.mp4"))
    assert not page._jobs
    assert not page._speech_releasing
    assert not speech_page._ACTIVE_SPEECH_PREFLIGHTS
    assert "thread unavailable" in page._job_views[str(tmp_path / "clip.mp4")]["detail"]


@pytest.mark.serial
def test_claimed_task_cancel_keeps_leases_until_process_tree_exit_on_owner_thread(qtbot, tmp_path):
    order, threads = [], []
    class Lease:
        def release(self):
            order.append("lease")
            threads.append(get_ident())
    class Tree:
        def terminate_and_wait(self):
            order.append("tree-empty")
            threads.append(get_ident())
    work = tmp_path / "task"
    work.mkdir()
    prepared = Event()
    def prepare():
        threads.append(get_ident())
        prepared.set()
        return {"leases": [Lease()], "work_dir": work}
    task = speech_page._SpeechPreflightTask(prepare)
    finished = []
    task.signals.finished.connect(lambda value: finished.append(value))
    task.start()
    try:
        qtbot.waitUntil(lambda: prepared.is_set() and task.result is not None)
        task.claimed = True
        task.process_tree = Tree()
        task.cancel()
        assert not task.released.is_set()
        assert not order
        task.release()
        qtbot.waitUntil(lambda: bool(finished))
        assert order == ["tree-empty", "lease"]
        assert len(set(threads)) == 1
        assert task.prepare is None and task.result is None
    finally:
        task.release()
        qtbot.waitUntil(lambda: bool(finished))
