"""Speech domain of the production service with scripted processes and no real components.

No subprocess, model, GPU or component payload is touched: the process factory, the speech
preparation hook, the preflight checks and the FFmpeg resolver are injected stand-ins. The
lease-owning preparation thread is the real ``SpeechResourceTask`` (plain ``threading``).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import subforge_app.windows_job as windows_job
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.speech.contracts import SpeechJobRequest

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n2\n00:00:03,000 --> 00:00:04,000\nHow are you?\n\n"


class FakeProc:
    created: list["FakeProc"] = []
    exit_on_kill = True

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
        if FakeProc.exit_on_kill:
            self.finish(1)

    def is_alive(self) -> bool:
        return not self.killed

    def wait(self, timeout: float) -> bool:
        return True


class FakeLease:
    def __init__(self):
        self.released = False

    def release(self):
        self.released = True


class FakeJob:
    def __init__(self, pid):
        self.pid = pid
        self.terminated = False

    def terminate_and_wait(self):
        self.terminated = True


@pytest.fixture(autouse=True)
def _reset_fakes(monkeypatch, tmp_path):
    FakeProc.created = []
    FakeProc.exit_on_kill = True
    monkeypatch.setattr(windows_job, "WindowsPidJob", FakeJob)
    import whisper_transcribe.temp_cleanup as temp_cleanup

    monkeypatch.setattr(temp_cleanup, "scratch_root", lambda: tmp_path / "scratch")


def make_service(tmp_path, *, prepare=None, clock=None, checks=None):
    speech_options = {
        "process_factory": FakeProc, "ffmpeg_resolver": lambda: str(tmp_path / "ffmpeg.exe"),
        "work_root": tmp_path / "speech_work", "python_executable": "python-under-test",
        "preflight_checks": checks or (lambda whisper, speech, mode: [
            {"id": "x", "title": "x", "ok": True, "message": "ok", "severity": "ok"}]),
    }
    if prepare is not None:
        speech_options["prepare"] = prepare
    if clock is not None:
        speech_options["clock"] = clock
    return ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None), speech_options=speech_options,
        online_options={"services_factory": _stub_services, "task_store": _NullStore(), "partials": _NullPartials()})


def _stub_services(settings):
    from types import SimpleNamespace

    from subforge_app.application.online_domain import OnlineServices

    auth = SimpleNamespace(managed_cookie_status=lambda: SimpleNamespace(
        state="missing", valid=False, cookie_count=0, updated_at="", source="none", reason=""))
    return OnlineServices(settings, parser=None, download_service=SimpleNamespace(close=lambda: None),
                          auth_service=auth, pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="")))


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


def pump(service, predicate, timeout=5.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events += service.tick()
        if predicate():
            return events
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def call(service, method, **payload):
    return service.methods[method](payload)


def snapshot(service):
    return service.speech.state()


def item_states(service):
    return {item["name"]: item["state"] for item in snapshot(service)["items"]}


@pytest.fixture
def media(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not really media")
    return path


# ---- queue -------------------------------------------------------------------------------
def test_add_files_validates_dedupes_and_reports_skips(tmp_path, media):
    service = make_service(tmp_path)
    text = tmp_path / "notes.txt"
    text.write_text("x", encoding="utf-8")
    result = call(service, "speech.add_files", paths=[str(media), str(media), str(text), str(tmp_path / "missing.mp4"), "relative.mp4"])
    assert len(result["added"]) == 1
    assert {item["code"] for item in result["skipped"]} == {"already_added", "unsupported_type", "file_not_found", "invalid_path"}
    assert snapshot(service)["items"][0]["state"] == "waiting"
    with pytest.raises(ProtocolError):
        call(service, "speech.add_files", paths=[])
    item_id = result["added"][0]
    assert call(service, "speech.remove", item_ids=[item_id])["removed"] == 1
    assert snapshot(service)["items"] == []


def test_parameters_are_validated_and_saved_through_one_transaction(tmp_path):
    service = make_service(tmp_path)
    params = call(service, "speech.get_params")
    assert params["engine"] == "whisper_cpp" and params["whisper_output_format"] == "srt"
    updated = call(service, "speech.update_params", changes={
        "engine": "qwen3_asr", "qwen_language": "English", "parallel": 3, "auto_translate": False,
        "vad_threshold": 0.4, "output_dir": str(tmp_path)})
    assert updated["engine"] == "qwen3_asr" and updated["qwen_language"] == "English"
    assert updated["parallel"] == 3 and updated["auto_translate"] is False and updated["vad_threshold"] == 0.4
    assert service.settings.group("whisper_transcribe")["max_parallel_jobs"] == 3
    assert service.settings.group("speech_backends")["selected_engine"] == "qwen3_asr"
    # untouched groups and the page-visible settings revision are preserved
    assert service.settings.get({})["revision"] == 0
    for bad in ({"engine": "nope"}, {"parallel": 0}, {"output_dir": "relative"}, {"qwen_language": "Klingon"},
                {"whisper_output_format": "docx"}, {"unknown": 1}, {"vad_enabled": "yes"}):
        with pytest.raises(ProtocolError):
            call(service, "speech.update_params", changes=bad)


def test_preflight_is_structured_and_flags_parameter_problems(tmp_path):
    service = make_service(tmp_path)
    result = call(service, "speech.preflight")
    assert result["route"] == "whisper" and result["ok"] and result["checks"][0]["id"] == "x"
    call(service, "speech.update_params", changes={"whisper_aligner": "qwen3_forced_aligner"})
    result = call(service, "speech.preflight")
    assert not result["ok"] and result["checks"][0]["id"] == "parameters"
    assert "对齐语言" in result["checks"][0]["message"] or "语言" in result["checks"][0]["message"]


# ---- legacy Whisper route ----------------------------------------------------------------
def test_whisper_run_reports_progress_and_hands_the_srt_to_translation(tmp_path, media):
    service = make_service(tmp_path)
    output = tmp_path / "clip.srt"
    output.write_text(SRT, encoding="utf-8")
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    started = call(service, "speech.start", item_ids=[item])
    assert started["status"] == "started"
    proc = FakeProc.created[-1]
    assert proc.argv[0] == "python-under-test" and "--input" in proc.argv and str(media) in proc.argv
    assert proc.argv[proc.argv.index("--format") + 1] == "srt"
    with pytest.raises(ProtocolError):  # one run at a time
        call(service, "speech.start", item_ids=[item])
    proc.err("whisper_print_progress_callback: progress =  40%\r")
    proc.err("some log line\n")
    events = pump(service, lambda: snapshot(service)["items"][0]["progress"] == 40)
    assert any(e["event"] == "speech.changed" for e in events)
    proc.out(f"{output}\n")
    proc.finish(0)
    events = pump(service, lambda: not snapshot(service)["running"])
    done = snapshot(service)["items"][0]
    assert done["state"] == "done" and done["output_path"] == str(output.resolve())
    assert "已完成" in snapshot(service)["summary"]
    assert any("some log line" in line for line in snapshot(service)["log"])
    # auto hand-off (setting default on): imported into the translation workspace, translation not
    # started because no API is configured -- the message says so
    handoffs = [e for e in events if e["event"] == "speech.handoff"]
    assert handoffs and handoffs[0]["payload"]["imported"] is True and handoffs[0]["payload"]["started"] is False
    # C-H06: the shell's notice stack needs severity / page / id / cost; no API configured, so nothing started and no cost
    notice = handoffs[0]["payload"]
    assert (notice["severity"], notice["page"], notice["cost"]) == ("success", "translation", False)
    assert notice["id"] == f"speech.handoff:{item}"
    assert service.workspace.find_by_path(str(output)) is not None
    assert not (tmp_path / "scratch" / "x").exists()


def test_auto_import_off_does_not_touch_the_translation_workspace_until_asked(tmp_path, media):
    service = make_service(tmp_path)
    call(service, "speech.update_params", changes={"auto_translate": False})
    output = tmp_path / "clip.srt"
    output.write_text(SRT, encoding="utf-8")
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    proc = FakeProc.created[-1]
    proc.out(f"{output}\n")
    proc.finish(0)
    pump(service, lambda: not snapshot(service)["running"])
    assert len(service.workspace) == 0
    imported = call(service, "speech.import_subtitle", item_id=item)
    assert imported["imported"] is True and len(service.workspace) == 1


def test_duplicate_subtitle_output_pauses_auto_import(tmp_path, media):
    service = make_service(tmp_path)
    output = tmp_path / "clip.srt"
    output.write_text("".join(f"{n}\n00:00:{n:02d},000 --> 00:00:{n:02d},500\nSame line\n\n" for n in range(1, 16)), encoding="utf-8")
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    FakeProc.created[-1].out(f"{output}\n")
    FakeProc.created[-1].finish(0)
    pump(service, lambda: not snapshot(service)["running"])
    done = snapshot(service)["items"][0]
    assert done["state"] == "done" and "暂停自动导入" in done["warning"]
    assert len(service.workspace) == 0


def test_failed_exit_and_missing_output_are_reported(tmp_path, media):
    service = make_service(tmp_path)
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    FakeProc.created[-1].finish(3)
    pump(service, lambda: not snapshot(service)["running"])
    failed = snapshot(service)["items"][0]
    assert failed["state"] == "failed" and "3" in failed["detail"]
    assert "转录失败" in snapshot(service)["summary"]


def test_stop_writes_the_flag_then_kills_after_the_grace_period(tmp_path, media):
    now = [0.0]
    service = make_service(tmp_path, clock=lambda: now[0])
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    proc = FakeProc.created[-1]
    stopping = call(service, "speech.stop")
    assert stopping["status"] == "stopping" and snapshot(service)["phase"] == "stopping"
    assert list(tmp_path.glob("clip.mp4.*.whisper_stop"))  # the shim's cooperative stop flag
    service.tick()
    assert not proc.killed
    assert service.speech.stop() is False  # still running: shutdown must keep waiting
    now[0] = 10.0
    pump(service, lambda: not snapshot(service)["running"])
    assert proc.killed
    assert item_states(service) == {"clip.mp4": "stopped"}
    assert service.speech.stop() is True
    assert not list(tmp_path.glob("clip.mp4.*.whisper_stop"))  # cleaned up


def test_files_added_during_a_run_join_the_queue(tmp_path, media):
    service = make_service(tmp_path)
    second = tmp_path / "second.mp3"
    second.write_bytes(b"x")
    call(service, "speech.update_params", changes={"parallel": 1})
    first_id = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[first_id])
    call(service, "speech.add_files", paths=[str(second)])
    assert len(FakeProc.created) == 1
    FakeProc.created[0].finish(1)
    pump(service, lambda: len(FakeProc.created) == 2)
    assert "second.mp3" in FakeProc.created[1].argv[FakeProc.created[1].argv.index("--input") + 1]
    FakeProc.created[1].finish(1)
    pump(service, lambda: not snapshot(service)["running"])


# ---- new speech worker route -------------------------------------------------------------
def prepared_for(tmp_path, leases):
    def prepare(input_path, snap, settings_snapshot, source_srt, task_override):
        work = tmp_path / "speech_work" / "job"
        work.mkdir(parents=True)
        (work / "request.json").write_text("{}", encoding="utf-8")
        out_dir = Path(settings_snapshot.get("output") or Path(input_path).parent)
        request = SpeechJobRequest(job_id="job", media_path=input_path, task_type="transcribe", engine="qwen3_asr",
                                   model_id="qwen3-asr-0.6b", output_directory=str(out_dir), output_format="txt")
        lease = FakeLease()
        leases.append(lease)
        return {"request": request, "work_dir": work, "leases": [lease], "inputs": {}}
    return prepare


def event(seq, kind, **fields):
    return json.dumps({"schema_version": 1, "job_id": "job", "seq": seq, "type": kind, **fields}) + "\n"


def test_qwen_worker_run_validates_the_result_and_releases_leases(tmp_path, media):
    leases = []
    service = make_service(tmp_path, prepare=prepared_for(tmp_path, leases))
    call(service, "speech.update_params", changes={"engine": "qwen3_asr"})
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    pump(service, lambda: bool(FakeProc.created))
    proc = FakeProc.created[-1]
    assert proc.argv[1:4] == ["-I", "-S", proc.argv[3]] and proc.argv[3].endswith("worker_bootstrap.py")
    result = tmp_path / "clip.qwen3-asr-0.6b.txt"
    result.write_text("recognized", encoding="utf-8")
    proc.out(event(1, "started") + event(2, "stage", stage="decoding"))
    pump(service, lambda: "读取完整音轨" in (snapshot(service)["items"][0]["detail"]))
    proc.out(event(3, "result", outputs=[str(result)]))
    proc.finish(0)
    pump(service, lambda: not snapshot(service)["running"])
    done = snapshot(service)["items"][0]
    assert done["state"] == "done" and done["output_path"] == str(result.resolve())
    assert leases[0].released
    assert not (tmp_path / "speech_work" / "job").exists()  # work directory removed
    assert len(service.workspace) == 0  # txt output is not imported


def test_qwen_worker_error_and_protocol_violation_fail_the_item(tmp_path, media):
    leases = []
    service = make_service(tmp_path, prepare=prepared_for(tmp_path, leases))
    call(service, "speech.update_params", changes={"engine": "qwen3_asr"})
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    pump(service, lambda: bool(FakeProc.created))
    proc = FakeProc.created[-1]
    proc.out(event(1, "started") + event(2, "error", code="boom", message="模型加载失败"))
    proc.finish(1)
    pump(service, lambda: not snapshot(service)["running"])
    failed = snapshot(service)["items"][0]
    assert failed["state"] == "failed" and "模型加载失败" in failed["detail"]
    assert leases[0].released


def test_preflight_failure_does_not_start_a_process_and_releases_nothing_twice(tmp_path, media):
    def prepare(*args):
        raise RuntimeError("模型未安装")

    service = make_service(tmp_path, prepare=prepare)
    call(service, "speech.update_params", changes={"engine": "qwen3_asr"})
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    pump(service, lambda: not snapshot(service)["running"])
    failed = snapshot(service)["items"][0]
    assert failed["state"] == "failed" and "模型未安装" in failed["detail"]
    assert not FakeProc.created


def test_stop_during_preparation_releases_and_never_launches(tmp_path, media):
    import threading

    gate = threading.Event()
    leases = []
    inner = prepared_for(tmp_path, leases)

    def prepare(*args):
        gate.wait(5)
        return inner(*args)

    service = make_service(tmp_path, prepare=prepare)
    call(service, "speech.update_params", changes={"engine": "qwen3_asr"})
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    call(service, "speech.stop")
    assert service.speech.stop() is False
    gate.set()
    pump(service, lambda: service.speech.stop())
    assert not FakeProc.created
    assert item_states(service) == {"clip.mp4": "stopped"}
    assert leases and leases[0].released


def test_start_is_refused_while_closing_and_for_bad_combinations(tmp_path, media):
    service = make_service(tmp_path)
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.update_params", changes={"whisper_aligner": "qwen3_forced_aligner"})
    with pytest.raises(ProtocolError) as error:
        call(service, "speech.start", item_ids=[item])
    assert error.value.code == "preflight_failed"
    call(service, "speech.update_params", changes={"whisper_aligner": "none"})
    service.shutdown.request()
    with pytest.raises(ProtocolError):
        call(service, "speech.start", item_ids=[item])


def test_shutdown_waits_for_the_process_and_close_cleans_up(tmp_path, media):
    service = make_service(tmp_path)
    item = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.start", item_ids=[item])
    proc = FakeProc.created[-1]
    state = service.shutdown.request()
    assert state["phase"] == "stopping" and not state["can_exit"]
    service.close(2.0)  # kills what ignores the stop flag and waits for the exit event
    assert proc.killed and service.shutdown.phase in {"ready", "save_failed"}
    assert not snapshot(service)["running"]

@pytest.mark.serial
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("auto_translate", [False, True])
def test_external_queue_only_waits_for_an_explicit_start(tmp_path, media, active, existing, auto_translate):
    service = make_service(tmp_path)
    second = tmp_path / "second.mp3"
    second.write_bytes(b"x")
    output = tmp_path / "second.srt"
    output.write_text(SRT, encoding="utf-8")
    call(service, "speech.update_params", changes={"parallel": 1, "auto_translate": auto_translate})
    if existing:
        call(service, "speech.add_files", paths=[str(second)])
    if active:
        first = call(service, "speech.add_files", paths=[str(media)])["added"][0]
        call(service, "speech.start", item_ids=[first])
    result = service.speech.enqueue_external(str(second), start=False)
    assert result["queued"] and not result["started"]
    assert item_states(service)["second.mp3"] == "waiting"
    assert len(FakeProc.created) == (1 if active else 0)
    assert len(service.workspace) == 0
    if active:
        FakeProc.created[0].finish(1)
        pump(service, lambda: not snapshot(service)["running"])
        assert len(FakeProc.created) == 1 and item_states(service)["second.mp3"] == "waiting"
    second_id = next(item["item_id"] for item in snapshot(service)["items"] if item["name"] == "second.mp3")
    call(service, "speech.start", item_ids=[second_id])
    FakeProc.created[-1].out(f"{output}\n")
    FakeProc.created[-1].finish(0)
    pump(service, lambda: not snapshot(service)["running"])
    assert item_states(service)["second.mp3"] == "done"
    assert len(service.workspace) == int(auto_translate)


@pytest.mark.serial
def test_external_explicit_start_adds_existing_waiting_item_to_active_run_once(tmp_path, media):
    service = make_service(tmp_path)
    second = tmp_path / "second.mp3"
    second.write_bytes(b"x")
    second_id = call(service, "speech.add_files", paths=[str(second)])["added"][0]
    first_id = call(service, "speech.add_files", paths=[str(media)])["added"][0]
    call(service, "speech.update_params", changes={"parallel": 1})
    call(service, "speech.start", item_ids=[first_id])
    assert service.speech.enqueue_external(str(second), start=True)["started"]
    assert service.speech.enqueue_external(str(second), start=True)["started"]
    assert list(service.speech._run.pending).count(second_id) == 1
    FakeProc.created[0].finish(1)
    pump(service, lambda: len(FakeProc.created) == 2)
    FakeProc.created[1].finish(1)
    pump(service, lambda: not snapshot(service)["running"])
