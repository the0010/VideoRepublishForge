"""Speech parity with the Qt page (S01-S15): parameter table, text pairs, retries, logs and folder monitoring.

Same stand-ins as ``test_speech_domain.py``: no subprocess, model, GPU, component payload or real
folder watcher is touched. The folder monitor runs its scan on an inline "thread", with an injected
watcher, readability probe and clock, so the tests are deterministic and need no real threads.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import subforge_app.windows_job as windows_job
from subforge_app.application import speech_params
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.speech.contracts import SpeechJobRequest
from subforge_app.speech.job_prep import input_key

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n2\n00:00:03,000 --> 00:00:04,000\nHow are you?\n\n"


class FakeProc:
    created: list["FakeProc"] = []

    def __init__(self, argv, *, cwd, env, sink, key):
        self.argv, self.sink, self.key, self.pid, self.killed = list(argv), sink, key, 4242, False
        FakeProc.created.append(self)

    def out(self, text: str) -> None:
        self.sink(("out", self.key, text.encode("utf-8")))

    def err(self, text: str) -> None:
        self.sink(("err", self.key, text.encode("utf-8")))

    def finish(self, code: int) -> None:
        self.sink(("exit", self.key, code))

    def kill_tree(self) -> None:
        self.killed = True
        self.finish(1)

    def is_alive(self) -> bool:
        return not self.killed

    def wait(self, timeout: float) -> bool:
        return True


class FakeLease:
    def release(self):
        pass


class FakeJob:
    def __init__(self, pid):
        self.pid = pid

    def terminate_and_wait(self):
        pass


class FakeSignal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def emit(self, *args):
        for callback in list(self.callbacks):
            callback(*args)


class FakeWatcher:
    instances: list["FakeWatcher"] = []

    def __init__(self):
        self.directoryChanged = FakeSignal()
        self.paths: list[str] = []
        self.disposed = False
        FakeWatcher.instances.append(self)

    def addPath(self, path):
        self.paths.append(path)
        return True

    def directories(self):
        return list(self.paths)

    def removePaths(self, paths):
        self.paths = []

    def deleteLater(self):
        self.disposed = True


class InlineThread:
    """Runs the scan synchronously so a monitor test needs no real thread."""

    def __init__(self, target, args=(), name="", daemon=True):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    FakeProc.created = []
    FakeWatcher.instances = []
    monkeypatch.setattr(windows_job, "WindowsPidJob", FakeJob)
    import whisper_transcribe.temp_cleanup as temp_cleanup

    monkeypatch.setattr(temp_cleanup, "scratch_root", lambda: tmp_path / "scratch")


class _NullStore:
    notice = ""

    def load(self):
        return ()

    def save(self, records):
        pass


class _NullPartials:
    def record(self, *a, **k): pass
    def forget(self, *a, **k): pass
    def discard(self, *a, **k): return 0
    def entries(self): return ()
    def register_pending(self, *a, **k): pass


def _stub_services(settings):
    from subforge_app.application.online_domain import OnlineServices

    auth = SimpleNamespace(managed_cookie_status=lambda: SimpleNamespace(
        state="missing", valid=False, cookie_count=0, updated_at="", source="none", reason=""))
    return OnlineServices(settings, parser=None, download_service=SimpleNamespace(close=lambda: None),
                          auth_service=auth, pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="")))


def make_service(tmp_path, *, prepare=None, clock=None, monitor=False, probe=None):
    options = {
        "process_factory": FakeProc, "ffmpeg_resolver": lambda: str(tmp_path / "ffmpeg.exe"),
        "work_root": tmp_path / "speech_work", "python_executable": "python-under-test",
        "preflight_checks": lambda whisper, speech, mode: [
            {"id": "x", "title": "x", "ok": True, "message": "ok", "severity": "ok"}],
    }
    if prepare is not None:
        options["prepare"] = prepare
    if clock is not None:
        options["clock"] = clock
    if monitor:
        options.update(watcher_factory=FakeWatcher, monitor_probe=probe or (lambda path: True),
                       monitor_stability_seconds=0.0, monitor_thread_factory=InlineThread)
    return ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None), speech_options=options,
        online_options={"services_factory": _stub_services, "task_store": _NullStore(), "partials": _NullPartials()})


def call(service, method, **payload):
    return service.methods[method](payload)


def snapshot(service):
    return service.speech.state()


def pump(service, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    events = []
    while time.monotonic() < deadline:
        events += service.tick()
        if predicate():
            return events
        time.sleep(0.005)
    raise AssertionError("condition not reached")


def media_file(tmp_path, name="clip.mp4"):
    path = tmp_path / name
    path.write_bytes(b"not really media")
    return path


def event(seq, kind, **fields):
    return json.dumps({"schema_version": 1, "job_id": "job", "seq": seq, "type": kind, **fields}) + "\n"


# ---- S01-S05, S07, S08, S15: the parameter table -------------------------------------------------
REQUIRED_SETTINGS = {
    "vad": {"min_speech_duration_ms", "min_silence_duration_ms", "max_speech_duration_s", "speech_pad_ms",
            "samples_overlap", "model"},
    "whisper_cli": {
        "threads", "processors", "offset_t", "offset_n", "duration", "max_context", "max_len", "split_on_word", "no_gpu",
        "best_of", "beam_size", "audio_ctx", "word_thold", "entropy_thold", "logprob_thold", "no_speech_thold",
        "temperature", "temperature_inc", "grammar_penalty", "debug_mode", "diarize", "tinydiarize", "no_fallback",
        "output_words", "no_prints", "print_special", "print_colors", "print_confidence", "no_timestamps",
        "detect_language", "log_score", "flash_attn", "suppress_nst", "print_progress", "font_path", "prompt",
        "ov_e_device", "dtw", "suppress_regex", "grammar", "grammar_rule"},
    "timestamp_repair": {"enabled", "min_duration_ms", "max_duration_ratio"},
    "srt_postprocess": {"remove_punctuation_only_cues", "remove_trailing_period"},
}


def test_the_parameter_table_covers_every_qt_advanced_field():
    covered: dict[str, set[str]] = {}
    for param in speech_params.SPEC:
        if param.path[0] == speech_params.WHISPER and len(param.path) == 3:
            covered.setdefault(param.path[1], set()).add(param.path[2])
    for section, names in REQUIRED_SETTINGS.items():
        assert names <= covered[section], (section, names - covered[section])
    names = {param.key for param in speech_params.SPEC}
    assert {"qwen_target_seconds", "qwen_max_seconds", "qwen_line_chars", "qwen_max_chars", "qwen_pause_ms",
            "qwen_max_batch", "qwen_max_tokens", "qwen_model_directory", "aligner_model_directory",
            "duplicate_warning_enabled", "duplicate_warning_threshold"} <= names


def test_advanced_parameters_are_published_validated_saved_and_restorable(tmp_path):
    service = make_service(tmp_path)
    params = call(service, "speech.get_params")
    assert len(params["advanced_spec"]) == len(speech_params.SPEC)
    assert params["advanced"]["threads"] == 4 and params["advanced"]["vad_max_speech_duration_s"] == 7.0
    updated = call(service, "speech.update_params", changes={
        "threads": 8, "vad_min_speech_duration_ms": 250, "vad_max_speech_duration_s": 12.5, "beam_size": 3,
        "temperature": 0.2, "prompt": "人名：张三\n术语：字幕", "no_prints": True, "repair_enabled": False,
        "repair_max_duration_ratio": 3.5, "remove_trailing_period": True, "duplicate_warning_threshold": 25,
        "duplicate_warning_enabled": False, "print_progress": False})
    assert updated["advanced"]["threads"] == 8 and updated["advanced"]["prompt"].startswith("人名")
    whisper = service.settings.group("whisper_transcribe")
    assert whisper["whisper_cli"]["threads"] == 8 and whisper["whisper_cli"]["no_prints"] is True
    assert whisper["whisper_cli"]["print_progress"] is False
    assert whisper["vad"]["min_speech_duration_ms"] == 250
    assert whisper["vad"]["max_speech_duration_s"] == 12.5  # beyond 5 s is accepted and kept as typed
    assert whisper["timestamp_repair"]["enabled"] is False and whisper["timestamp_repair"]["max_duration_ratio"] == 3.5
    assert whisper["srt_postprocess"]["remove_trailing_period"] is True
    assert whisper["duplicate_warning_threshold"] == 25 and whisper["duplicate_warning_enabled"] is False
    assert whisper["whisper_cli"]["model"] == "" and whisper["vad"]["threshold"] == 0.55  # neighbours untouched
    for bad in ({"threads": 0}, {"threads": True}, {"threads": 1.5}, {"beam_size": 1001}, {"temperature": 1.5},
                {"temperature": float("nan")}, {"no_prints": "yes"}, {"prompt": 7}, {"grammar_rule": "a\nb"},
                {"vad_samples_overlap": -0.1}, {"repair_min_duration_ms": 0}, {"duplicate_warning_threshold": 1001},
                {"max_context": -2}):
        with pytest.raises(ProtocolError) as error:
            call(service, "speech.update_params", changes=bad)
        assert error.value.code == "invalid_setting"
    restored = call(service, "speech.reset_advanced")
    assert restored["advanced"]["threads"] == 4 and restored["advanced"]["vad_max_speech_duration_s"] == 7.0
    whisper = service.settings.group("whisper_transcribe")
    assert whisper["whisper_cli"]["prompt"] == "" and whisper["whisper_cli"]["no_prints"] is False
    assert whisper["whisper_cli"]["print_progress"] is False  # basic switch, not an advanced default
    assert whisper["timestamp_repair"]["enabled"] is False  # quality processing is not part of the reset


def test_vad_model_and_qwen_parameters_are_checked_against_the_files_and_each_other(tmp_path):
    service = make_service(tmp_path)
    model = tmp_path / "ggml-silero.bin"
    model.write_bytes(b"x")
    folder = tmp_path / "asr"
    folder.mkdir()
    updated = call(service, "speech.update_params", changes={
        "vad_model": str(model), "qwen_target_seconds": 10, "qwen_max_seconds": 25, "qwen_line_chars": 30,
        "qwen_max_chars": 60, "qwen_pause_ms": 900, "qwen_max_batch": 8, "qwen_max_tokens": 1024,
        "qwen_model_directory": str(folder), "aligner_model_directory": str(folder)})
    speech = service.settings.group("speech_backends")
    assert service.settings.group("whisper_transcribe")["vad"]["model"] == str(model)
    assert speech["qwen3_asr"]["windowing"] == {"target_seconds": 10, "max_seconds": 25}
    assert speech["qwen3_asr"]["cue_grouping"] == {"line_chars": 30, "max_chars": 60, "pause_ms": 900}
    assert speech["qwen3_asr"]["max_inference_batch_size"] == 8 and speech["qwen3_asr"]["max_new_tokens"] == 1024
    assert speech["qwen3_asr"]["model_directory_override"] == str(folder)
    assert speech["qwen3_forced_aligner"]["model_directory_override"] == str(folder)
    assert updated["advanced"]["qwen_max_batch"] == 8
    again = call(service, "speech.update_params", changes={"qwen_max_batch": 0, "qwen_max_tokens": 0})
    assert again["advanced"]["qwen_max_batch"] == 0  # 0 means the official default
    assert service.settings.group("speech_backends")["qwen3_asr"]["max_inference_batch_size"] is None
    for bad in ({"vad_model": str(tmp_path / "missing.bin")}, {"vad_model": "relative.bin"},
                {"qwen_target_seconds": 26}, {"qwen_max_seconds": 5}, {"qwen_line_chars": 70},
                {"qwen_max_chars": 20}, {"qwen_pause_ms": 50}, {"qwen_model_directory": str(model)},
                {"aligner_model_directory": "relative"}, {"qwen_max_tokens": 40000}):
        with pytest.raises(ProtocolError):
            call(service, "speech.update_params", changes=bad)
    call(service, "speech.update_params", changes={"vad_model": "", "qwen_model_directory": ""})
    assert service.settings.group("whisper_transcribe")["vad"]["model"] == ""


def test_parallel_jobs_accept_one_to_sixteen(tmp_path):
    service = make_service(tmp_path)
    assert call(service, "speech.update_params", changes={"parallel": 16})["parallel"] == 16
    assert service.settings.group("whisper_transcribe")["max_parallel_jobs"] == 16
    for bad in (0, 17, True, 2.0):
        with pytest.raises(ProtocolError):
            call(service, "speech.update_params", changes={"parallel": bad})


def test_parameters_cannot_change_while_a_run_is_active(tmp_path):
    service = make_service(tmp_path)
    item = call(service, "speech.add_files", paths=[str(media_file(tmp_path))])["added"][0]
    call(service, "speech.start", item_ids=[item])
    for method, payload in (("speech.update_params", {"changes": {"threads": 2}}), ("speech.reset_advanced", {})):
        with pytest.raises(ProtocolError) as error:
            call(service, method, **payload)
        assert error.value.code == "task_running"


# ---- S10-S13: text pairs ----------------------------------------------------------------------------
def aligned_prepare(tmp_path, captured):
    def prepare(input_path, snap, settings_snapshot, source_srt, task_override):
        captured.append((input_path, snap, settings_snapshot))
        work = tmp_path / "speech_work" / f"job{len(captured)}"
        work.mkdir(parents=True)
        (work / "request.json").write_text("{}", encoding="utf-8")
        request = SpeechJobRequest(job_id=f"job{len(captured)}", media_path=input_path, task_type="align",
                                   engine="whisper_cpp", aligner="qwen3_forced_aligner",
                                   output_directory=str(settings_snapshot.get("output") or Path(input_path).parent),
                                   output_format="srt")
        return {"request": request, "work_dir": work, "leases": [FakeLease()], "inputs": {}}
    return prepare


def test_alignment_text_can_come_from_a_file_pasted_text_or_the_translation_preview(tmp_path):
    service = make_service(tmp_path)
    media = media_file(tmp_path)
    other = media_file(tmp_path, "other.mp3")
    srt = tmp_path / "source.srt"
    srt.write_text(SRT, encoding="utf-8")
    txt = tmp_path / "words.txt"
    txt.write_text("第一句\n第二句", encoding="utf-8")
    before = call(service, "speech.preview_source")
    assert before["available"] is False and "没有打开字幕预览" in before["message"]
    paste = call(service, "speech.add_alignment", media_path=str(media),
                 text_source={"kind": "paste", "text": "Hello there.\nHow are you?"})
    item = snapshot(service)["items"][0]
    assert item["kind"] == "align" and item["text_source"] == "paste" and item["text_label"] == "手动输入的文本"
    assert "Hello there" not in json.dumps(snapshot(service))  # the text itself never reaches the front end
    assert paste["replaced"] is False
    replaced = call(service, "speech.add_alignment", media_path=str(media), text_source={"kind": "file", "text_path": str(txt)})
    assert replaced["replaced"] is True and len(snapshot(service)["items"]) == 1
    assert snapshot(service)["items"][0]["text_label"] == "words.txt"
    legacy = call(service, "speech.add_alignment", media_path=str(other), text_path=str(srt))  # earlier clients
    assert legacy["added"] and len(snapshot(service)["items"]) == 2
    service.workspace.import_files({"paths": [str(srt)]})
    preview = call(service, "speech.preview_source")
    assert preview["available"] is True and preview["line_count"] == 2 and preview["title"] == "source.srt"
    third = media_file(tmp_path, "third.wav")
    call(service, "speech.add_alignment", media_path=str(third), text_source={"kind": "preview"})
    assert snapshot(service)["items"][2]["text_label"] == "当前预览原文"
    for bad in ({"kind": "paste", "text": "   "}, {"kind": "paste", "text": "x" * 262_145}, {"kind": "file"},
                {"kind": "file", "text_path": str(tmp_path / "missing.srt")}, {"kind": "tape"}, "text"):
        with pytest.raises(ProtocolError):
            call(service, "speech.add_alignment", media_path=str(media), text_source=bad)
    with pytest.raises(ProtocolError):
        call(service, "speech.add_alignment", media_path=str(tmp_path / "nope.mp4"), text_source={"kind": "paste", "text": "x"})


def test_all_selected_pairs_start_as_one_batch_with_the_media_track_and_output_folder(tmp_path):
    captured: list = []
    service = make_service(tmp_path, prepare=aligned_prepare(tmp_path, captured))
    call(service, "speech.update_params", changes={"aligner_language": "English"})
    first, second = media_file(tmp_path, "a.mp4"), media_file(tmp_path, "b.mp4")
    out = tmp_path / "out"
    out.mkdir()
    ids = [call(service, "speech.add_alignment", media_path=str(path),
                text_source={"kind": "paste", "text": f"line of {path.stem}"})["added"][0] for path in (first, second)]
    plain = call(service, "speech.add_files", paths=[str(media_file(tmp_path, "c.mp4"))])["added"][0]
    with pytest.raises(ProtocolError) as error:  # transcription and alignment are separate kinds of run
        call(service, "speech.start", item_ids=[*ids, plain])
    assert error.value.code == "invalid_argument"
    for bad in ({"audio_track": 0}, {"audio_track": 102}, {"audio_track": True}, {"output_dir": "relative"}):
        with pytest.raises(ProtocolError):
            call(service, "speech.start", item_ids=ids, **bad)
    started = call(service, "speech.start", item_ids=ids, audio_track=3, output_dir=str(out))
    assert started["status"] == "started"
    pump(service, lambda: len(captured) == 1 and len(FakeProc.created) == 1)
    assert captured[0][1]["inputs"]["audio_track"] == 2  # the page counts tracks from 1
    texts = captured[0][1]["inputs"]["text_inputs"]
    assert set(texts) == {input_key(str(first)), input_key(str(second))}
    assert texts[input_key(str(first))]["text"] == "line of a" and captured[0][2]["output"] == str(out)
    FakeProc.created[-1].finish(1)
    pump(service, lambda: len(captured) == 2 and len(FakeProc.created) == 2)  # the second pair follows in the same batch
    FakeProc.created[-1].finish(1)
    pump(service, lambda: not snapshot(service)["running"])
    assert service.settings.group("whisper_transcribe")["output"] == ""  # the text-task folder is not persisted


def test_direct_output_writes_the_srt_unchanged_and_can_hand_it_to_translation(tmp_path):
    service = make_service(tmp_path)
    source = tmp_path / "talk.srt"
    source.write_text(SRT, encoding="utf-8")
    target_dir = tmp_path / "out"
    target_dir.mkdir()
    (target_dir / "talk.srt").write_text("old", encoding="utf-8")
    call(service, "speech.update_params", changes={"auto_translate": False})
    result = call(service, "speech.direct_output", path=str(source), output_dir=str(target_dir))
    assert Path(result["output_path"]).name == "talk.original-1.srt"
    assert Path(result["output_path"]).read_text(encoding="utf-8") == SRT and (target_dir / "talk.srt").read_text() == "old"
    item = snapshot(service)["items"][0]
    assert item["kind"] == "direct" and item["state"] == "done" and item["can_import"] and len(service.workspace) == 0
    with pytest.raises(ProtocolError):  # a direct item is never re-transcribed
        call(service, "speech.start", item_ids=[item["item_id"]])
    in_place = call(service, "speech.direct_output", path=str(source))
    assert in_place["output_path"] == str(source.resolve())
    call(service, "speech.update_params", changes={"auto_translate": True})
    again = call(service, "speech.direct_output", path=str(source))
    assert again["imported"] is True and service.workspace.find_by_path(str(source)) is not None
    for bad in (str(tmp_path / "talk.txt"), "relative.srt", str(tmp_path / "missing.srt")):
        with pytest.raises(ProtocolError):
            call(service, "speech.direct_output", path=bad)
    with pytest.raises(ProtocolError):
        call(service, "speech.direct_output", path=str(source), output_dir=str(tmp_path / "absent"))


# ---- S09: retry the subtitle timing --------------------------------------------------------------------
def test_a_failed_qwen_alignment_can_be_retried_from_the_recognized_text(tmp_path):
    captured: list = []

    def prepare(input_path, snap, settings_snapshot, source_srt, task_override):
        captured.append(snap["inputs"])
        work = tmp_path / "speech_work" / "job"
        work.mkdir(parents=True)
        (work / "request.json").write_text("{}", encoding="utf-8")
        request = SpeechJobRequest(job_id="job", media_path=input_path, task_type="transcribe", engine="qwen3_asr",
                                   model_id="qwen3-asr-0.6b", output_directory=str(tmp_path), output_format="srt")
        return {"request": request, "work_dir": work, "leases": [FakeLease()], "inputs": {}}

    service = make_service(tmp_path, prepare=prepare)
    call(service, "speech.update_params", changes={"engine": "qwen3_asr", "aligner_language": "English"})
    media = media_file(tmp_path)
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    with pytest.raises(ProtocolError):  # nothing to reuse yet
        call(service, "speech.retry_timing", item_ids=[item])
    call(service, "speech.start", item_ids=[item])
    pump(service, lambda: bool(FakeProc.created))
    proc = FakeProc.created[-1]
    proc.out(event(1, "started") + event(2, "error", code="align_failed", message="对齐失败", recognition_complete=True))
    proc.finish(1)
    pump(service, lambda: not snapshot(service)["running"])
    failed = snapshot(service)["items"][0]
    assert failed["state"] == "failed" and failed["can_retry_timing"] is True
    call(service, "speech.retry_timing", item_ids=[item])
    pump(service, lambda: len(captured) == 2 and len(FakeProc.created) == 2)
    assert captured[1]["qwen_resume_jobs"] == {input_key(str(media)): "job"}
    assert "qwen_resume_jobs" not in captured[0]
    FakeProc.created[-1].out(event(1, "started") + event(2, "error", code="x", message="再次失败"))  # no recognition this time
    FakeProc.created[-1].finish(1)
    pump(service, lambda: not snapshot(service)["running"])
    assert snapshot(service)["items"][0]["can_retry_timing"] is True  # the earlier complete recognition is still reusable
    call(service, "speech.update_params", changes={"engine": "whisper_cpp"})
    with pytest.raises(ProtocolError):
        call(service, "speech.retry_timing", item_ids=[item])
    call(service, "speech.remove", item_ids=[item])
    assert service.speech._retry_sources == {}


# ---- S14: per-file logs ----------------------------------------------------------------------------------
def test_each_file_keeps_its_own_log_that_can_be_cleared_separately(tmp_path):
    service = make_service(tmp_path)
    call(service, "speech.update_params", changes={"parallel": 2})
    first, second = (call(service, "speech.add_files", paths=[str(media_file(tmp_path, name))])["added"][0]
                     for name in ("one.mp4", "two.mp4"))
    call(service, "speech.start", item_ids=[first, second])
    one, two = FakeProc.created[-2:]
    one.err("only for one\n")
    two.err("only for two\n")
    pump(service, lambda: any("only for two" in line for line in snapshot(service)["log"]))
    merged = call(service, "speech.log")
    assert merged["item_id"] is None and any("only for one" in line for line in merged["lines"])
    assert any("only for two" in line for line in merged["lines"])
    scoped = call(service, "speech.log", item_id=first)["lines"]
    assert any("only for one" in line for line in scoped) and not any("only for two" in line for line in scoped)
    call(service, "speech.clear_log", item_id=first)
    assert call(service, "speech.log", item_id=first)["lines"] == []
    assert any("only for two" in line for line in call(service, "speech.log", item_id=second)["lines"])
    assert call(service, "speech.log")["lines"]  # the merged view is separate
    call(service, "speech.clear_log")
    assert call(service, "speech.log")["lines"] == []
    with pytest.raises(ProtocolError):
        call(service, "speech.log", item_id="missing")
    one.finish(1)
    two.finish(1)
    pump(service, lambda: not snapshot(service)["running"])


# ---- S06: folder monitoring -----------------------------------------------------------------------------------
def advance(service, now, times=6, step=2.0):
    for _ in range(times):
        now[0] += step
        service.tick()


def test_the_monitor_feeds_stable_new_files_into_the_queue_and_retries_failures(tmp_path):
    now = [0.0]
    service = make_service(tmp_path, clock=lambda: now[0], monitor=True)
    folder = tmp_path / "watched"
    folder.mkdir()
    (folder / "first.mp4").write_bytes(b"data")
    (folder / "notes.txt").write_text("ignored", encoding="utf-8")
    call(service, "speech.update_params", changes={"parallel": 2})
    with pytest.raises(ProtocolError):
        call(service, "speech.monitor_start", folder=str(tmp_path / "absent"))
    with pytest.raises(ProtocolError):
        call(service, "speech.monitor_start", folder=str(folder), interval_seconds=1)
    started = call(service, "speech.monitor_start", folder=str(folder), trigger_mode=2, interval_seconds=10)
    assert started["monitor"]["active"] and "双保险" in started["monitor"]["status"]
    assert service.settings.group("whisper_transcribe")["auto_import"] == {
        "folder": str(folder), "trigger_mode": 2, "interval_sec": 10}
    assert FakeWatcher.instances[0].paths == [str(folder)]
    with pytest.raises(ProtocolError):
        call(service, "speech.monitor_start", folder=str(folder))
    advance(service, now)
    names = {item["name"]: item for item in snapshot(service)["items"]}
    assert set(names) == {"first.mp4"} and names["first.mp4"]["watched"] is True
    assert len(FakeProc.created) == 1 and str(folder / "first.mp4") in FakeProc.created[0].argv
    assert snapshot(service)["monitor"]["status"].endswith("已导入 1")
    # a file appears while the run is active: the directory event queues it into the same run
    (folder / "second.mp3").write_bytes(b"more")
    FakeWatcher.instances[0].directoryChanged.emit(str(folder))
    advance(service, now)
    assert len(FakeProc.created) == 2 and str(folder / "second.mp3") in FakeProc.created[1].argv
    # a failure is retried with backoff, at most three times
    FakeProc.created[0].finish(1)
    advance(service, now, times=8, step=3.0)
    assert len(FakeProc.created) == 3 and str(folder / "first.mp4") in FakeProc.created[2].argv
    assert any("计划第 1 次重试" in line for line in snapshot(service)["log"])
    stopped = call(service, "speech.monitor_stop")
    assert stopped["monitor"]["active"] is False and FakeWatcher.instances[0].disposed
    (folder / "late.mp4").write_bytes(b"x")
    advance(service, now)
    assert "late.mp4" not in {item["name"] for item in snapshot(service)["items"]}
    with pytest.raises(ProtocolError):
        call(service, "speech.monitor_stop")
    for proc in FakeProc.created:
        proc.finish(1)
    pump(service, lambda: not snapshot(service)["running"])


def test_a_file_that_keeps_changing_or_cannot_be_read_waits_before_it_is_queued(tmp_path):
    now = [0.0]
    readable = {"value": False}
    service = make_service(tmp_path, clock=lambda: now[0], monitor=True, probe=lambda path: readable["value"])
    folder = tmp_path / "watched"
    folder.mkdir()
    media = folder / "growing.mp4"
    media.write_bytes(b"1")
    call(service, "speech.monitor_start", folder=str(folder), trigger_mode=1, interval_seconds=5)
    advance(service, now)
    assert snapshot(service)["items"] == [] and snapshot(service)["monitor"]["pending_files"] == 1
    media.write_bytes(b"12")  # still being written
    advance(service, now)
    assert snapshot(service)["items"] == []
    readable["value"] = True
    advance(service, now, times=8)
    assert [item["name"] for item in snapshot(service)["items"]] == ["growing.mp4"]
    FakeProc.created[-1].finish(1)
    pump(service, lambda: not snapshot(service)["running"])


def test_stopping_the_run_or_shutting_down_closes_the_monitor(tmp_path):
    now = [0.0]
    service = make_service(tmp_path, clock=lambda: now[0], monitor=True)
    folder = tmp_path / "watched"
    folder.mkdir()
    (folder / "first.mp4").write_bytes(b"data")
    call(service, "speech.monitor_start", folder=str(folder), trigger_mode=0)
    advance(service, now)
    assert FakeProc.created and snapshot(service)["monitor"]["active"]
    call(service, "speech.stop")
    assert snapshot(service)["monitor"]["active"] is False and FakeWatcher.instances[0].disposed
    now[0] += 10.0  # past the stop grace period: the unresponsive process is killed
    pump(service, lambda: not snapshot(service)["running"])
    again = call(service, "speech.monitor_start", folder=str(folder), trigger_mode=1, interval_seconds=5)
    assert again["monitor"]["active"]
    assert service.speech.stop() is True and snapshot(service)["monitor"]["active"] is False


def test_monitor_settings_can_only_change_while_it_is_stopped(tmp_path):
    now = [0.0]
    service = make_service(tmp_path, clock=lambda: now[0], monitor=True)
    folder = tmp_path / "watched"
    folder.mkdir()
    updated = call(service, "speech.update_params", changes={
        "monitor_folder": str(folder), "monitor_trigger_mode": 1, "monitor_interval": 45})
    assert (updated["monitor_folder"], updated["monitor_trigger_mode"], updated["monitor_interval"]) == (str(folder), 1, 45)
    for bad in ({"monitor_folder": "relative"}, {"monitor_trigger_mode": 3}, {"monitor_interval": 4},
                {"monitor_interval": 3601}, {"monitor_trigger_mode": True}):
        with pytest.raises(ProtocolError):
            call(service, "speech.update_params", changes=bad)
    call(service, "speech.monitor_start")  # uses the saved values
    with pytest.raises(ProtocolError):
        call(service, "speech.update_params", changes={"monitor_interval": 60})
    call(service, "speech.monitor_stop")


# ---- O07: Qwen regenerates an online subtitle's timing -----------------------------------------------------
def test_an_online_subtitle_goes_through_qwen_and_falls_back_to_the_original(tmp_path):
    captured: list = []
    service = make_service(tmp_path, prepare=aligned_prepare(tmp_path, captured))
    media = media_file(tmp_path, "video.mp4")
    subtitle = tmp_path / "video.en.srt"
    subtitle.write_text(SRT, encoding="utf-8")
    handoff = service.speech
    assert handoff.align_online_subtitle(str(media), str(subtitle)) == {"started": False, "message": ""}  # preference: original
    service.settings.update_groups({"speech_backends": {"online_subtitle_timing": "qwen"}})
    refused = handoff.align_online_subtitle(str(media), str(subtitle))  # no alignment language chosen yet
    assert refused["started"] is False and "保留原时间" in refused["message"] and snapshot(service)["items"] == []
    call(service, "speech.update_params", changes={"aligner_language": "English"})
    started = handoff.align_online_subtitle(str(media), str(subtitle))
    assert started["started"] is True
    pump(service, lambda: len(captured) == 1 and bool(FakeProc.created))
    assert captured[0][1]["inputs"]["text_inputs"]
    FakeProc.created[-1].out(event(1, "started") + event(2, "error", code="boom", message="对齐失败"))
    FakeProc.created[-1].finish(1)
    events = pump(service, lambda: not snapshot(service)["running"])
    item = snapshot(service)["items"][0]
    assert item["state"] == "done" and item["output_path"] == str(subtitle) and "原在线字幕" in item["detail"]
    assert "已完成" in snapshot(service)["summary"]
    assert service.workspace.find_by_path(str(subtitle)) is not None
    assert any(e["event"] == "speech.handoff" for e in events)


# ---- W7 (C-H01, C-H02, C-H03, C-H07): row actions, parameter rules, error fields, overall progress ------------------
def test_parameter_rules_point_at_existing_keys_and_zero_labels_only_name_a_real_zero():
    known = set(speech_params.BY_KEY)
    for param in speech_params.SPEC:
        for key, expected in param.depends_on:
            assert key in known | speech_params.EXTERNAL_KEYS, (param.key, key)
            assert key != param.key and isinstance(expected, (bool, str)), (param.key, expected)
        if param.max_ref:
            assert param.max_ref in known and param.kind in {"int", "float"}, param.key
        if param.zero_label:
            assert param.kind in {"int", "float"} and param.minimum <= 0 <= param.maximum, param.key
    view = {item["key"]: item for item in speech_params.describe()}
    assert view["vad_model"]["depends_on"] == [{"key": "vad_enabled", "equals": True}]
    assert view["repair_min_duration_ms"]["depends_on"] == [{"key": "whisper_output_format", "equals": "srt"},
                                                            {"key": "repair_enabled", "equals": True}]
    assert view["qwen_target_seconds"]["max_ref"] == "qwen_max_seconds" and view["qwen_line_chars"]["max_ref"] == "qwen_max_chars"
    assert view["qwen_max_batch"]["zero_label"] == "官方默认（32）" and view["qwen_max_tokens"]["zero_label"] == "官方默认（512）"
    # the unit moved out of the label
    assert view["vad_min_speech_duration_ms"]["label"] == "最短语音段" and view["vad_min_speech_duration_ms"]["unit"] == "毫秒"
    assert view["vad_max_speech_duration_s"]["unit"] == "秒" and view["duplicate_warning_threshold"]["unit"] == "条"
    assert not any(item.get("unit") and item["label"].endswith(f"（{item['unit']}）") for item in view.values())


def test_the_parameter_reply_offers_languages_and_device_hints(tmp_path):
    params = call(make_service(tmp_path), "speech.get_params")
    assert "auto" in params["whisper_languages"] and "zh" in params["whisper_languages"]
    assert set(params["backend_hints"]) == set(params["backends"])


def test_a_rejected_setting_names_its_field_in_the_error_actions(tmp_path):
    service = make_service(tmp_path)
    cases = ({"threads": 0}, {"vad_max_speech_duration_s": -1.0}, {"qwen_target_seconds": 25, "qwen_max_seconds": 10},
             {"qwen_line_chars": 100, "qwen_max_chars": 50}, {"qwen_pause_ms": 5}, {"parallel": 0}, {"vad_threshold": 2}, {"output_dir": "relative"}, {"monitor_interval": 4}, {"whisper_output_format": "docx"})
    for changes in cases:
        with pytest.raises(ProtocolError) as error:
            call(service, "speech.update_params", changes=changes)
        expected = next(iter(changes))
        assert error.value.field == expected, changes
        assert error.value.to_dict()["actions"][-1] == f"field:{expected}"
    with pytest.raises(ProtocolError) as plain:  # an error that is about no single field keeps the old shape
        call(service, "speech.update_params", changes={})
    assert plain.value.field is None and plain.value.to_dict()["actions"] == []
    assert ProtocolError("x", "y", actions=("open_settings",), field="Bad Key").to_dict()["actions"] == ["open_settings"]


def test_failures_say_why_and_a_missing_component_offers_the_component_page(tmp_path):
    from subforge_app.application import speech_domain

    assert speech_domain.classify_failure(f"预检失败：Qwen3-ASR 模型未安装。{speech_domain.INSTALL_HINT}") == "components_missing"
    assert speech_domain.classify_failure("预检失败：未找到 FFmpeg 组件") == "components_missing"
    assert speech_domain.classify_failure("预检失败：磁盘已满") == "preflight_failed"
    assert speech_domain.classify_failure("退出码 3") == "process_exit"
    assert speech_domain.classify_failure("worker 退出码 1") == "process_exit"
    assert speech_domain.classify_failure("模型加载失败") == "failed" and speech_domain.classify_failure("") == "failed"

    def missing(*args):
        raise RuntimeError(f"Qwen3-ASR 模型未安装。{speech_domain.INSTALL_HINT}")

    service = make_service(tmp_path, prepare=missing)
    call(service, "speech.update_params", changes={"engine": "qwen3_asr"})
    first = call(service, "speech.add_files", paths=[str(media_file(tmp_path))])["added"][0]
    call(service, "speech.start", item_ids=[first])
    pump(service, lambda: not snapshot(service)["running"])
    row = snapshot(service)["items"][0]
    assert row["state"] == "failed" and row["action"] == "components" and row["error_code"] == "components_missing"
    assert row["stage_label"] == ""

    second = tmp_path / "second"
    second.mkdir()
    other = make_service(second)
    item = call(other, "speech.add_files", paths=[str(media_file(second))])["added"][0]
    call(other, "speech.start", item_ids=[item])
    running = snapshot(other)["items"][0]
    assert running["stage_label"] == "转录中" and running["action"] == "" and running["error_code"] == ""
    FakeProc.created[-1].finish(3)
    pump(other, lambda: not snapshot(other)["running"])
    failed = snapshot(other)["items"][0]
    assert failed["error_code"] == "process_exit" and failed["action"] == "" and failed["stage_label"] == ""


def test_a_failed_preflight_check_that_needs_a_component_carries_the_action(monkeypatch):
    from subforge_app.application import speech_domain
    from subforge_app.application.speech_domain import INSTALL_HINT

    def refuse(*args, **kwargs):
        raise RuntimeError("未安装")

    monkeypatch.setattr("subforge_app.components.speech_models.resolve_speech_model", refuse)
    monkeypatch.setattr("subforge_app.speech.runtime.resolve_runtime", refuse)
    monkeypatch.setattr(speech_domain, "_default_ffmpeg", refuse)
    whisper = {"backend": "auto", "whisper_cli": {}, "vad": {}}
    speech = {"selected_engine": "qwen3_asr", "alignment_by_engine": {"qwen3_asr": "none"},
              "qwen3_asr": {"model_id": "qwen3-asr-0.6b"}, "qwen3_forced_aligner": {}}
    checks = speech_domain.default_preflight_checks(whisper, speech, "transcribe")
    failed = [check for check in checks if not check["ok"]]
    assert {check["id"] for check in failed} >= {"qwen_model", "runtime", "ffmpeg"}
    assert all(check["action"] == "components" and INSTALL_HINT in check["message"] for check in failed)
    assert all("action" not in check for check in checks if check["ok"])


def test_overall_progress_counts_finished_items_and_a_running_one_by_its_own_percent(tmp_path):
    from subforge_app.application.speech_domain import progress_overall

    assert progress_overall([]) == {"done": 0, "total": 0, "percent": None}
    waiting = {"state": "waiting", "kind": "transcribe", "progress": None}
    assert progress_overall([waiting, waiting]) == {"done": 0, "total": 2, "percent": None}
    mixed = [{"state": "done", "progress": 100}, {"state": "running", "progress": 50}, waiting, {"state": "failed", "progress": None}]
    assert progress_overall(mixed) == {"done": 2, "total": 4, "percent": 62.5}
    assert progress_overall([{"state": "running", "progress": None}]) == {"done": 0, "total": 1, "percent": 0.0}
    assert progress_overall([{"state": "done", "kind": "direct"}, waiting])["total"] == 1  # a direct output is no work item
    service = make_service(tmp_path)
    assert snapshot(service)["progress_overall"] == {"done": 0, "total": 0, "percent": None}
    call(service, "speech.add_files", paths=[str(media_file(tmp_path))])
    assert snapshot(service)["progress_overall"] == {"done": 0, "total": 1, "percent": None}
