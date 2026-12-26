"""Production handoffs and real queues, with only external boundaries scripted.

This does not exercise native WinUI pages or contact any platform or model.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QCoreApplication

from core.llm.types import APIConfig
from media_sink.errors import CancelledError as UploadCancelled, SubmitAmbiguousError
from media_sink.models import UploadResult, UploadSettings
from media_source.download_task_store import DownloadTaskStore
from media_source.errors import CancelledError as DownloadCancelled
from media_source.models import DownloadResult, MediaFormat, MediaInfo
from subforge_app.application.online_domain import OnlineServices
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.speech.contracts import SpeechJobRequest

pytestmark = pytest.mark.serial

URL = "https://example.test/watch?v=smoke"
SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n2\n00:00:03,000 --> 00:00:04,000\nHow are you?\n\n"


class Process:
    def __init__(self, argv, *, cwd, env, sink, key):
        self.argv, self.sink, self.key = list(argv), sink, key
        self.pid, self.alive, self.killed = 4242, True, False

    def out(self, event):
        self.sink(("out", self.key, (json.dumps(event) + "\n").encode()))

    def finish(self, code):
        self.alive = False
        self.sink(("exit", self.key, code))

    def kill_tree(self):
        self.killed = True
        if self.alive:
            self.finish(1)

    def is_alive(self):
        return self.alive

    def wait(self, timeout):
        return not self.alive


class Lease:
    released = False

    def release(self):
        self.released = True


class Partials:
    def record(self, *args, **kwargs): pass
    def forget(self, *args, **kwargs): pass
    def register_pending(self, *args, **kwargs): pass
    def entries(self): return ()
    def discard(self, *args, **kwargs): return 0


class Downloads:
    def __init__(self):
        self.gate = threading.Event()
        self.calls = []

    def download(self, media, selection, output_dir, filename, *, on_progress=None, cancel_event=None,
                 pause_event=None, preserve_partials=None, use_cookies=True, download_thumbnail=None):
        self.calls.append((media, selection))
        while not self.gate.wait(0.01):
            if cancel_event and cancel_event.is_set():
                raise DownloadCancelled()
        output = Path(output_dir) / f"{filename}.{selection.container}"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"synthetic media")
        return DownloadResult(str(output), selection, True)

    def probe_resumable_bytes(self, *args): return 0
    def close(self): pass


class Credentials:
    def exists(self): return True
    def is_expired(self): return False
    def load_metadata(self): return {"dede_user_id": "42", "source": "test"}


class Upload:
    def __init__(self):
        self.settings = UploadSettings()
        self.credential_store = Credentials()
        self.gate = threading.Event()
        self.calls = []
        self.failure = None
        self.client_factory = lambda: SimpleNamespace(close=lambda: None)

    def account_identity(self): return "uid=42|gen=1"

    def upload(self, meta, selection, *, on_progress=None, cancel_event=None, resume=None, expected_account=""):
        self.calls.append((meta, selection, expected_account))
        while not self.gate.wait(0.01):
            if cancel_event and cancel_event.is_set():
                raise UploadCancelled()
        if self.failure:
            raise self.failure
        return UploadResult("BV1xx", 1, True)


class Drafts:
    def load(self): return ()
    def load_detailed(self): return SimpleNamespace(drafts=(), degraded=False, backup_path="")
    def upsert(self, draft): return True
    def remove(self, draft_id): return True


class HttpResponse:
    status_code = 200
    headers = {}
    text = "synthetic response"

    def json(self):
        content = json.dumps({"tsl": [{"id": 1, "txt": "你好"},
                                      {"id": 2, "txt": "你好吗"}]}, ensure_ascii=False)
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    def close(self): pass


def call(service, method, **payload):
    return service.methods[method](payload)


def pump(service, predicate, timeout=15):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        events.extend(service.tick())
        if predicate(events):
            return events
        time.sleep(0.01)
    raise AssertionError(f"condition not reached; events: {[item['event'] for item in events]}")


@pytest.fixture
def export_settings():
    """Export switches of the workflow. The product defaults (both on, as in Qt) package the finished
    source SRT and its media into a sub-folder; the manual-export test pins the plain flow instead."""
    return {"batch_auto_export": False, "batch_pack_export": False}


@pytest.fixture
def workflow(tmp_path, monkeypatch, qapp, export_settings):
    import requests
    import subforge_app.windows_job as windows_job
    import whisper_transcribe.temp_cleanup as temp_cleanup

    class Job:
        def __init__(self, pid): pass
        def terminate_and_wait(self): pass

    monkeypatch.setattr(windows_job, "WindowsPidJob", Job)
    monkeypatch.setattr(temp_cleanup, "scratch_root", lambda: tmp_path / "scratch")
    http_calls = []
    def post(_session, url, **kwargs):
        http_calls.append((url, kwargs))
        assert url == "https://api.example.test/v1/chat/completions"
        return HttpResponse()
    monkeypatch.setattr(requests.Session, "post", post)
    def unexpected_request(*args, **kwargs):
        raise AssertionError("unexpected external HTTP request")
    monkeypatch.setattr(requests.Session, "request", unexpected_request)
    downloads, upload, leases, processes = Downloads(), Upload(), [], []
    media = MediaInfo(URL, "smoke", "Demo video", 65.0, (
        MediaFormat("v720", "", "mp4", height=720, vcodec="avc1", acodec="none"),
        MediaFormat("a128", "", "m4a", abr=128, vcodec="none", acodec="mp4a"),
    ), uploader="Uploader", description="Source description")
    parser = SimpleNamespace(parse=lambda url, cancel_event=None, use_cookies=True: media)
    auth = SimpleNamespace(managed_cookie_status=lambda: SimpleNamespace(
        state="missing", valid=False, cookie_count=0, updated_at="", source="none", reason=""))
    def services(settings):
        return OnlineServices(settings, parser=parser, download_service=downloads, auth_service=auth,
                              pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="")))
    def prepare(input_path, snap, settings_snapshot, source_srt, task_override):
        work = tmp_path / "work" / "job"
        work.mkdir(parents=True, exist_ok=True)
        (work / "request.json").write_text("{}", encoding="utf-8")
        lease = Lease()
        leases.append(lease)
        request = SpeechJobRequest(job_id="job", media_path=input_path, engine="qwen3_asr",
                                   model_id="qwen3-asr-0.6b", aligner="qwen3_forced_aligner",
                                   language="English", output_directory=str(tmp_path), output_format="srt")
        return {"request": request, "work_dir": work, "leases": [lease], "inputs": {}}
    def process(*args, **kwargs):
        result = Process(*args, **kwargs)
        processes.append(result)
        return result
    api_path = tmp_path / "api.json"
    APIConfig(provider="OpenAI-Compatible", base_url="https://api.example.test/v1", model="smoke-model", api_key="test-key").save(str(api_path))
    settings_store = MemorySettingsStore()
    values = settings_store.load()
    values.update(export_settings)
    # The saved Qt defaults also request category/tag suggestions for every new entry; that request is
    # covered by the submission tests and would otherwise be indistinguishable from a translation call here.
    values["bili_recommendations"] = {**values["bili_recommendations"], "auto_category": False, "auto_tags": False}
    settings_store.save(values)
    service = ProductionApplicationService(
        settings_store=settings_store, api_config_path=str(api_path),
        workspace_store=WorkspaceStore(tmp_path / "workspace.json"), terms_loader=lambda preset: (None, None),
        speech_options={"process_factory": process, "prepare": prepare, "work_root": tmp_path / "work",
                        "preflight_checks": lambda *args: [{"id": "test", "title": "test", "ok": True,
                                                             "message": "ok", "severity": "ok"}]},
        online_options={"services_factory": services, "partials": Partials(),
                        "task_store": DownloadTaskStore(tmp_path / "tasks.json"), "output_dir": str(tmp_path)},
        submission_options={"service_factory": lambda settings: upload, "draft_store": Drafts(),
                            "media_scanner": lambda video: SimpleNamespace(cover="", subtitles=(), video="", covers=(),
                                videos=(), cover_ambiguous=False, video_ambiguous=False)})
    try:
        yield SimpleNamespace(service=service, downloads=downloads, upload=upload, leases=leases,
                              processes=processes, http_calls=http_calls, root=tmp_path)
    finally:
        downloads.gate.set()
        upload.gate.set()
        for proc in processes:
            if proc.alive:
                proc.kill_tree()
        service.close(5.0)
        assert not service.registry.busy_domains()
        assert all(lease.released for lease in leases)


def download_and_start_speech(w):
    service = w.service
    call(service, "speech.update_params", changes={"engine": "qwen3_asr", "qwen_aligner": "qwen3_forced_aligner",
                                                   "qwen_language": "English", "aligner_language": "English", "qwen_output_format": "srt",
                                                   "output_dir": str(w.root), "auto_translate": True})
    call(service, "online.parse", urls=[URL])
    pump(service, lambda _: bool(service.online.state()["results"]) and service.online.state()["results"][0]["state"] == "success")
    result_id = service.online.state()["results"][0]["result_id"]
    task_id = call(service, "online.enqueue", result_id=result_id, mode="queue")["task_id"]
    pump(service, lambda _: bool(w.downloads.calls))
    w.downloads.gate.set()
    pump(service, lambda _: service.online.state()["tasks"][0]["state"] == "completed")
    task = service.online.state()["tasks"][0]
    assert task["task_id"] == task_id
    video = Path(task["output_path"])
    assert video.read_bytes() == b"synthetic media"
    speech_item = service.speech.state()["items"][0]
    assert speech_item["path"] == str(video) and speech_item["state"] == "waiting"
    entries = call(service, "submission.state")["entries"]
    assert len(entries) == 1
    entry_id = entries[0]["entry_id"]
    entry = call(service, "submission.entry", entry_id=entry_id)
    assert entry["video_path"] == str(video)
    assert entry["source"]["url"] == URL and entry["source"]["title"] == "Demo video"
    assert entry["source"]["uploader"] == "Uploader" and entry["source"]["description"] == "Source description"
    assert not w.upload.calls
    call(service, "speech.start", item_ids=[speech_item["item_id"]])
    pump(service, lambda _: bool(w.processes))
    return video, entry_id, w.processes[0]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_download_transcribe_translate_export_and_submit(workflow, ambiguous):
    w, service = workflow, workflow.service
    video, entry_id, proc = download_and_start_speech(w)
    subtitle = w.root / f"{video.stem}.qwen3-asr-0.6b.srt"
    subtitle.write_text(SRT, encoding="utf-8")
    proc.out({"schema_version": 1, "job_id": "job", "seq": 1, "type": "started"})
    proc.out({"schema_version": 1, "job_id": "job", "seq": 2, "type": "result", "outputs": [str(subtitle)]})
    proc.finish(0)
    events = pump(service, lambda events: any(e["event"] == "tasks.changed" and e["payload"].get("terminal") for e in events))
    handoff = next(e["payload"] for e in events if e["event"] == "speech.handoff")
    assert handoff["imported"] and handoff["started"]
    document_id = handoff["document_id"]
    terminal = next(e["payload"] for e in events if e["event"] == "tasks.changed" and e["payload"].get("terminal"))
    assert terminal["state"] == "completed" and terminal["completed"] == 2
    assert w.http_calls and w.http_calls[0][1]["json"]["model"] == "smoke-model"
    rows = call(service, "documents.rows", document_id=document_id)["rows"]
    assert [r["translation"] for r in rows] == ["你好", "你好吗"]
    assert [r["source"] for r in rows] == ["Hello there.", "How are you?"]
    exported = call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(w.root))
    assert exported["status"] == "exported" and not exported["failed"]
    translated = Path(exported["files"][0]["path"])
    text = translated.read_text(encoding="utf-8")
    for expected in ("00:00:01,000 --> 00:00:02,000", "00:00:03,000 --> 00:00:04,000", "你好", "你好吗"):
        assert expected in text
    assert subtitle.read_text(encoding="utf-8") == SRT
    entry = call(service, "submission.update", entry_id=entry_id, fields={
        "tags": ["标签"], "tid": 24, "subtitles": [{"path": str(translated), "lan": "zh"}]})
    assert entry["validation"]["valid"] and entry["meta"]["source"] == URL
    ask = call(service, "submission.submit", entry_id=entry_id)
    assert ask["status"] == "needs_decision" and not w.upload.calls
    decision = ask["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    if ambiguous:
        w.upload.failure = SubmitAmbiguousError("synthetic timeout")
    queued = call(service, "submission.submit", entry_id=entry_id, decision_id=decision["decision_id"])
    assert queued["status"] == "queued"
    pump(service, lambda _: bool(w.upload.calls))
    meta, selection, account = w.upload.calls[0]
    assert selection.video_path == str(video) and selection.subtitles[0].path == str(translated)
    assert selection.subtitles[0].lan == "zh" and meta.source == URL and account == "uid=42|gen=1"
    assert Path(selection.subtitles[0].path).read_text(encoding="utf-8") == text
    w.upload.gate.set()
    pump(service, lambda _: call(service, "submission.state")["tasks"][0]["state"] in {"completed", "failed"})
    task = call(service, "submission.state")["tasks"][0]
    if ambiguous:
        assert task["state"] == "failed" and task["needs_check"] and task["state_label"] == "待核对"
        call(service, "submission.clear_finished")
        for _ in range(3):
            service.tick()
        assert len(w.upload.calls) == 1 and call(service, "submission.state")["tasks"]
        retry = call(service, "submission.resubmit", task_id=task["task_id"])
        assert retry["status"] == "needs_decision" and len(w.upload.calls) == 1
    else:
        assert task["state"] == "completed" and task["bvid"] == "BV1xx"
    assert w.leases[0].released and not proc.alive


@pytest.mark.parametrize("export_settings", [{"batch_auto_export": True, "batch_pack_export": True}])
def test_default_auto_package_export_gathers_the_source_srt_and_keeps_submission_valid(workflow, export_settings):
    """Qt defaults: the finished file is exported into ``<source stem>/`` together with the source SRT."""
    w, service = workflow, workflow.service
    video, entry_id, proc = download_and_start_speech(w)
    subtitle = w.root / f"{video.stem}.qwen3-asr-0.6b.srt"
    subtitle.write_text(SRT, encoding="utf-8")
    proc.out({"schema_version": 1, "job_id": "job", "seq": 1, "type": "started"})
    proc.out({"schema_version": 1, "job_id": "job", "seq": 2, "type": "result", "outputs": [str(subtitle)]})
    proc.finish(0)
    events = pump(service, lambda events: any(e["event"] == "tasks.changed" and e["payload"].get("terminal") for e in events))
    document_id = next(e["payload"] for e in events if e["event"] == "speech.handoff")["document_id"]
    folder = w.root / subtitle.stem
    moved_source = folder / subtitle.name
    assert moved_source.read_text(encoding="utf-8") == SRT and not subtitle.exists()
    translations = [path for path in folder.glob("*.srt") if path != moved_source]
    assert len(translations) == 1 and "你好" in translations[0].read_text(encoding="utf-8")
    # The downloaded video's name does not start with the SRT stem, so (as in Qt) it stays where it is.
    assert video.read_bytes() == b"synthetic media"
    documents = {item["document_id"]: item for item in call(service, "documents.list")["documents"]}
    assert Path(documents[document_id]["path"]).resolve() == moved_source.resolve()
    entry = call(service, "submission.entry", entry_id=entry_id)
    assert Path(entry["video_path"]).resolve() == video.resolve()
    call(service, "submission.update", entry_id=entry_id, fields={"tags": ["标签"], "tid": 24})
    ask = call(service, "submission.submit", entry_id=entry_id)
    decision = ask["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    assert call(service, "submission.submit", entry_id=entry_id, decision_id=decision["decision_id"])["status"] == "queued"
    pump(service, lambda _: bool(w.upload.calls))
    assert Path(w.upload.calls[0][1].video_path).resolve() == video.resolve()
    w.upload.gate.set()
    pump(service, lambda _: call(service, "submission.state")["tasks"][0]["state"] in {"completed", "failed"})


def test_package_export_relocates_submission_entry_and_linked_video(workflow):
    """Packaging moves same-stem media; the submission entry (and the document's video link) follow, as in Qt."""
    w, service = workflow, workflow.service
    clip, clip_srt = w.root / "clip.mp4", w.root / "clip.srt"
    clip.write_bytes(b"clip media")
    clip_srt.write_text(SRT, encoding="utf-8")
    registered = service.submission.register_media({"path": str(clip)})
    assert registered["registered"]
    imported = call(service, "documents.import_files", paths=[str(clip_srt)])
    document_id = imported["documents"][0]["document_id"] if "documents" in imported else imported["document_ids"][0]
    ask = call(service, "documents.export", document_ids=[document_id], mode="translated", package=True)
    assert ask["status"] == "needs_decision"
    decision = ask["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    done = call(service, "documents.export", document_ids=[document_id], mode="translated", package=True,
                decision_id=decision["decision_id"])
    assert done["status"] == "exported" and not done["failed"]
    folder = w.root / "clip"
    assert (folder / "clip.mp4").read_bytes() == b"clip media" and not clip.exists() and not clip_srt.exists()
    entry = call(service, "submission.entry", entry_id=registered["entry_id"])
    assert Path(entry["video_path"]).resolve() == (folder / "clip.mp4").resolve()
    documents = {item["document_id"]: item for item in call(service, "documents.list")["documents"]}
    assert Path(documents[document_id]["path"]).resolve() == (folder / "clip.srt").resolve()


def test_failed_transcription_never_starts_translation_or_upload(workflow):
    w, service = workflow, workflow.service
    _video, _entry_id, proc = download_and_start_speech(w)
    proc.out({"schema_version": 1, "job_id": "job", "seq": 1, "type": "error", "code": "failure", "message": "synthetic failure"})
    proc.finish(1)
    events = pump(service, lambda _: not service.speech.state()["running"])
    assert service.speech.state()["items"][0]["state"] == "failed"
    assert not any(e["event"] == "speech.handoff" for e in events)
    assert len(service.workspace) == 0 and not w.http_calls and not w.upload.calls
    assert w.leases[0].released and not proc.alive


def test_close_during_transcription_waits_for_process_and_lease(workflow):
    w, service = workflow, workflow.service
    _video, _entry_id, proc = download_and_start_speech(w)
    state = call(service, "app.request_close")
    assert state["phase"] == "stopping" and not state["can_exit"]
    assert proc.alive and not w.leases[0].released
    service.close(5.0)
    assert proc.killed and not proc.alive and w.leases[0].released
    assert not service.speech.state()["running"] and not service.registry.busy_domains()
    assert service.shutdown.phase == "ready"
    assert not w.http_calls and not w.upload.calls
