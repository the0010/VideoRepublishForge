"""Online-video domain with a scripted parser and download service.

The real ``DownloadQueueManager``/``DownloadWorker`` (QThread) schedule the downloads and the
product's ``DownloadTaskStore`` persists them, so these tests need an event loop and are
``serial``. Nothing here reaches the network, yt-dlp, a browser cookie store or a component.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QCoreApplication

from media_source.download_task_store import DownloadTaskStore
from media_source.errors import CancelledError
from media_source.models import DownloadResult, MediaFormat, MediaInfo, ProgressInfo, SubtitleTrack
from subforge_app.application.online_domain import OnlineServices
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError

pytestmark = pytest.mark.serial

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"


def make_media(url="https://example.test/watch?v=1", title="Demo video"):
    formats = (
        MediaFormat("v720", "", "mp4", height=720, vcodec="avc1", acodec="none"),
        MediaFormat("v360", "", "mp4", height=360, vcodec="avc1", acodec="none"),
        MediaFormat("a128", "", "m4a", abr=128, vcodec="none", acodec="mp4a", language="en", audio_kind="original"),
    )
    return MediaInfo(url, "id1", title, 65.0, formats, (SubtitleTrack("en", "", "srt"),), uploader="Uploader")


class FakeDownloads:
    gate: threading.Event
    calls: list

    def __init__(self):
        self.gate = threading.Event()
        self.calls = []
        self.closed = False

    def download(self, media, selection, output_dir, filename, *, on_progress=None, cancel_event=None,
                 pause_event=None, preserve_partials=None, use_cookies=True, download_thumbnail=None):
        self.calls.append((media.title, selection))
        if on_progress is not None:
            on_progress(ProgressInfo("download", 10.0, 100, 1000, 1000.0, 5.0))
        while not self.gate.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            time.sleep(0.005)
        target = Path(output_dir)
        target.mkdir(parents=True, exist_ok=True)
        output = target / f"{filename}.{selection.container}"
        output.write_bytes(b"media")
        subtitle = ""
        if selection.wants_subtitles:
            subtitle_file = target / f"{filename}.{selection.subtitle_languages[0]}.srt"
            subtitle_file.write_text(SRT, encoding="utf-8")
            subtitle = str(subtitle_file)
        return DownloadResult(str(output), selection, True, subtitle_path=subtitle)

    def probe_resumable_bytes(self, output_dir, media, selection, filename):
        return 0

    def close(self):
        self.closed = True


class FakeParser:
    def __init__(self, media):
        self.media = media
        self.urls = []
        self.error = None

    def parse(self, url, cancel_event=None, *, use_cookies=True):
        self.urls.append((url, use_cookies))
        if self.error is not None:
            raise self.error
        return self.media


class FakeAuth:
    def __init__(self):
        self.imported = []

    def managed_cookie_status(self):
        return SimpleNamespace(state="valid", valid=True, cookie_count=3, updated_at="2026-10-25T10:00:00", source="file", reason="")

    def import_manual_cookie(self, path):
        self.imported.append(path)
        return self.managed_cookie_status()

    def refresh(self):
        return self.managed_cookie_status()


class NullPartials:
    def __init__(self):
        self.discarded = []

    def record(self, *a, **k): pass
    def forget(self, *a, **k): pass
    def register_pending(self, *a, **k): pass
    def entries(self): return ()

    def discard(self, path):
        self.discarded.append(str(path))
        return 0


def make_service(tmp_path, downloads, parser, *, store=None, auth=None):
    auth = auth or FakeAuth()

    def services_factory(settings):
        return OnlineServices(settings, parser=parser, download_service=downloads, auth_service=auth,
                              pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="未启动")))

    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None),
        speech_options={"process_factory": None, "work_root": tmp_path / "work",
                        "preflight_checks": lambda *a: []},
        online_options={"services_factory": services_factory, "partials": NullPartials(),
                        "task_store": store or DownloadTaskStore(tmp_path / "tasks.json"),
                        "output_dir": str(tmp_path / "downloads")})
    return service


def call(service, method, **payload):
    return service.methods[method](payload)


def pump(service, predicate, timeout=8.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        events += service.tick()
        if predicate():
            return events
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def tasks(service):
    return service.online.state()["tasks"]


def parse_and_get_result(service, parser):
    call(service, "online.parse", urls=["https://example.test/watch?v=1"])
    pump(service, lambda: service.online.state()["results"] and service.online.state()["results"][0]["state"] == "success")
    return service.online.state()["results"][0]["result_id"]


@pytest.fixture(autouse=True)
def _event_loop(qapp):
    return qapp


def test_parse_shows_formats_tracks_and_a_default_selection(tmp_path):
    parser = FakeParser(make_media())
    service = make_service(tmp_path, FakeDownloads(), parser)
    result_id = parse_and_get_result(service, parser)
    details = call(service, "online.result", result_id=result_id)
    assert details["title"] == "Demo video" and details["duration"] == "1:05"
    assert {item["format_id"] for item in details["videos"]} == {"v720", "v360"}
    assert [item["format_id"] for item in details["audios"]] == ["a128"]
    assert details["subtitles"][0]["language"] == "en"
    assert details["default"] == {"video_format_id": "v720", "audio_format_id": "a128"}
    assert parser.urls == [("https://example.test/watch?v=1", True)]
    with pytest.raises(ProtocolError):
        call(service, "online.parse", urls=[])
    parser.error = RuntimeError("无法解析 https://example.test/?sig=SECRET")
    call(service, "online.parse", urls=["https://example.test/other"], use_cookies=False)
    pump(service, lambda: service.online.state()["results"][-1]["state"] == "failed")
    assert "SECRET" not in service.online.state()["results"][-1]["error"]


def test_download_completes_and_media_joins_the_speech_queue_without_starting(tmp_path):
    downloads, parser = FakeDownloads(), FakeParser(make_media())
    service = make_service(tmp_path, downloads, parser)
    result_id = parse_and_get_result(service, parser)
    queued = call(service, "online.enqueue", result_id=result_id, mode="queue")
    with pytest.raises(ProtocolError):  # the same task twice
        call(service, "online.enqueue", result_id=result_id, mode="queue")
    pump(service, lambda: tasks(service)[0]["state"] == "running")
    downloads.gate.set()
    events = pump(service, lambda: tasks(service)[0]["state"] == "completed")
    task = tasks(service)[0]
    assert task["task_id"] == queued["task_id"] and task["output_path"].endswith("Demo video.mp4")
    assert "已加入语音转字幕队列" in task["note"]
    names = [item["name"] for item in service.speech.state()["items"]]
    assert names == ["Demo video.mp4"] and service.speech.state()["items"][0]["state"] == "waiting"
    media_notice = next(e["payload"] for e in events if e["event"] == "online.notice" and e["payload"]["kind"] == "media")
    # C-H06: a media hand-off points at the speech page, is keyed per task and kind, and uses no translation API
    assert (media_notice["severity"], media_notice["page"], media_notice["cost"]) == ("success", "speech", False)
    assert media_notice["id"] == f"online.notice:{media_notice['task_id']}:media"
    # persisted in the product's own task-store format
    stored = DownloadTaskStore(tmp_path / "tasks.json").load()
    assert stored[0]["state"] == "completed" and stored[0]["title"] == "Demo video"
    assert call(service, "online.remove_finished")["snapshot"]["tasks"] == []


def test_subtitle_download_is_handed_to_translation_per_the_automation_switch(tmp_path):
    downloads, parser = FakeDownloads(), FakeParser(make_media())
    downloads.gate.set()
    service = make_service(tmp_path, downloads, parser)
    result_id = parse_and_get_result(service, parser)
    with pytest.raises(ProtocolError):
        call(service, "online.enqueue", result_id=result_id, mode="subtitle", subtitle={"language": "xx", "automatic": False})
    call(service, "online.enqueue", result_id=result_id, mode="subtitle", subtitle={"language": "en", "automatic": False})
    events = pump(service, lambda: tasks(service)[0]["state"] == "completed")
    assert len(service.workspace) == 1  # imported into the translation workspace inside the host
    notice = [e for e in events if e["event"] == "online.notice"][0]["payload"]
    assert notice["imported"] is True and notice["started"] is False  # no API configured: import only
    assert (notice["severity"], notice["page"], notice["cost"]) == ("success", "translation", False)
    assert notice["id"] == f"online.notice:{notice['task_id']}:subtitle"
    assert "视频已下载" in tasks(service)[0]["note"]
    assert service.speech.state()["items"] == []  # a subtitle task skips transcription


def test_pause_resume_suspend_cancel_and_retry_keep_their_distinct_meanings(tmp_path):
    downloads, parser = FakeDownloads(), FakeParser(make_media())
    service = make_service(tmp_path, downloads, parser)
    result_id = parse_and_get_result(service, parser)
    task_id = call(service, "online.enqueue", result_id=result_id)["task_id"]
    pump(service, lambda: tasks(service)[0]["state"] == "running")
    call(service, "online.pause", task_id=task_id)
    assert tasks(service)[0]["state"] == "paused" and tasks(service)[0]["can_resume"]
    call(service, "online.resume", task_id=task_id)
    assert tasks(service)[0]["state"] == "running"
    with pytest.raises(ProtocolError):  # a running task cannot be removed
        call(service, "online.remove", task_id=task_id)
    call(service, "online.suspend", task_id=task_id)
    pump(service, lambda: tasks(service)[0]["state"] == "suspended")
    assert tasks(service)[0]["can_retry"] and tasks(service)[0]["state_label"].startswith("已停止")
    call(service, "online.retry", task_id=task_id)
    pump(service, lambda: tasks(service)[0]["state"] == "running")
    call(service, "online.cancel", task_id=task_id)
    pump(service, lambda: tasks(service)[0]["state"] == "cancelled")
    removed = call(service, "online.remove", task_id=task_id, delete_cache=True)
    assert removed["snapshot"]["tasks"] == []
    assert service.online._partials.discarded  # only this task's own sandbox was discarded


def test_restart_restores_unfinished_tasks_stopped_and_reparses_before_resuming(tmp_path):
    downloads, parser = FakeDownloads(), FakeParser(make_media())
    store = DownloadTaskStore(tmp_path / "tasks.json")
    first = make_service(tmp_path, downloads, parser, store=store)
    result_id = parse_and_get_result(first, parser)
    call(first, "online.enqueue", result_id=result_id)
    pump(first, lambda: tasks(first)[0]["state"] == "running")
    state = first.shutdown.request()
    pump(first, lambda: first.shutdown.poll()["can_exit"])
    first.close(2.0)
    assert store.load()[0]["state"] in {"suspended", "running", "queued", "paused"}

    downloads2, parser2 = FakeDownloads(), FakeParser(make_media())
    downloads2.gate.set()
    second = make_service(tmp_path, downloads2, parser2, store=DownloadTaskStore(tmp_path / "tasks.json"))
    second.restore_state()
    restored = tasks(second)
    assert len(restored) == 1 and restored[0]["state"] == "suspended" and restored[0]["needs_reparse"]
    assert "已恢复" in second.online.state()["notice"]
    reply = call(second, "online.retry", task_id=restored[0]["task_id"])
    assert reply["status"] == "reparsing"  # URLs are not stored: parse again first
    pump(second, lambda: tasks(second)[0]["state"] == "completed")
    assert parser2.urls and downloads2.calls


def test_shutdown_suspends_running_downloads_and_waits_for_them(tmp_path):
    downloads, parser = FakeDownloads(), FakeParser(make_media())
    service = make_service(tmp_path, downloads, parser)
    result_id = parse_and_get_result(service, parser)
    call(service, "online.enqueue", result_id=result_id)
    pump(service, lambda: tasks(service)[0]["state"] == "running")
    service.online.stop()
    pump(service, lambda: service.online.stop())
    assert tasks(service)[0]["state"] == "suspended"
    service.online.save()
    assert DownloadTaskStore(tmp_path / "tasks.json").load()[0]["state"] == "suspended"


def test_authentication_status_never_contains_cookie_material(tmp_path):
    auth = FakeAuth()
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()), auth=auth)
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(".example.test\tTRUE\t/\tFALSE\t0\tSID\tSECRET-VALUE\n", encoding="utf-8")
    for bad in ({"source": "nope"}, {"source": "file", "file_path": str(tmp_path / "missing.txt")}, {"source": "file", "file_path": "rel.txt"}):
        with pytest.raises(ProtocolError):
            call(service, "online.set_auth", **bad)
    reply = call(service, "online.set_auth", source="file", file_path=str(cookie_file))
    assert reply["auth"]["source"] == "file" and reply["auth"]["file_name"] == "cookies.txt"
    assert reply["auth"]["valid"] and reply["auth"]["cookie_count"] == 3
    assert "SECRET-VALUE" not in repr(service.online.state()) and str(tmp_path) not in repr(reply["auth"])
    call(service, "online.import_cookie_file", path=str(cookie_file))
    pump(service, lambda: auth.imported)
    assert "SECRET-VALUE" not in repr(service.online.state())
    assert service.settings.group("online_video")["auth_file_path"] == str(cookie_file)


def test_options_are_validated_and_saved(tmp_path):
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()))
    state = call(service, "online.set_options", changes={"max_concurrent_downloads": 2, "auto_translate_subtitles": False,
                                                          "output_dir": str(tmp_path / "out")})["snapshot"]
    assert state["options"]["max_concurrent_downloads"] == 2 and state["options"]["auto_translate_subtitles"] is False
    assert state["output_dir"] == str(tmp_path / "out")
    assert service.settings.group("online_video")["max_concurrent_downloads"] == 2
    for bad in ({"max_concurrent_downloads": 0}, {"auto_translate_subtitles": "x"}, {"po_token": 5}, {"proxy": "no-scheme"},
                {"yt_dlp_path": "relative.exe"}, {"timeout_seconds": 0}, {"retries": "3"}, {"output_dir": "rel"}):
        with pytest.raises(ProtocolError):
            call(service, "online.set_options", changes=bad)
    tool = tmp_path / "yt-dlp.exe"
    tool.write_bytes(b"x")
    options = call(service, "online.set_options", changes={"proxy": "socks5://127.0.0.1:1080", "yt_dlp_path": str(tool),
                                                           "timeout_seconds": 45, "retries": 5})["snapshot"]["options"]
    assert options["proxy"] == "socks5://127.0.0.1:1080" and options["yt_dlp_path"] == str(tool)
    assert options["timeout_seconds"] == 45 and options["retries"] == 5
    assert service.settings.group("online_video")["proxy"] == "socks5://127.0.0.1:1080"


def _historical_record(index, tmp_path, state="completed"):
    return {"task_id": f"{index + 1:032x}", "source_url": f"https://example.test/{index}",
            "output_dir": str(tmp_path), "filename": f"video-{index}", "title": f"Video {index}",
            "state": state, "selection": {"video_format_id": "v720", "audio_format_id": "a128", "container": "mp4"},
            "formats": [{"format_id": "v720", "ext": "mp4", "height": 720, "vcodec": "avc1", "acodec": "none"},
                        {"format_id": "a128", "ext": "m4a", "abr": 128, "vcodec": "none", "acodec": "mp4a"}]}


@pytest.mark.parametrize("count", [299, 300, 301])
def test_task_pages_cover_restored_history_and_last_active_task(tmp_path, count):
    store = DownloadTaskStore(tmp_path / "tasks.json")
    store.save([_historical_record(i, tmp_path) for i in range(count)])
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()), store=store)
    service.restore_state()
    last = list(service.online.queue.tasks())[-1]
    last.final_state = None  # synthetic queued task at the tail
    page = service.online.state()
    seen = []
    offsets = []
    while True:
        assert page["task_total"] == count
        assert page["counts"] == {"completed": count - 1, "queued": 1}
        offsets.append(page["task_offset"])
        seen.extend(row["task_id"] for row in page["tasks"])
        if page["task_next_offset"] is None:
            break
        page = call(service, "online.task_page", offset=page["task_next_offset"])
    assert len(seen) == len(set(seen)) == count
    assert page["tasks"][-1]["task_id"] == last.task_id and page["tasks"][-1]["can_suspend"]
    while page["task_previous_offset"] is not None:
        page = call(service, "online.task_page", offset=page["task_previous_offset"])
        assert page["task_offset"] < offsets[-1]
        offsets.append(page["task_offset"])
    assert page["task_offset"] == 0


def test_task_page_byte_budget_shortens_page_without_skipping(tmp_path):
    import json
    from subforge_app.application.online_domain import TASK_PAGE_BYTE_BUDGET

    store = DownloadTaskStore(tmp_path / "tasks.json")
    records = [_historical_record(i, tmp_path) for i in range(12)]
    for record in records:
        record["output_dir"] = "C:/" + "长" * 8000
        record["handoff_note"] = "长" * 22000
    store.save(records)
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()), store=store)
    service.restore_state()
    page = service.online.state()
    ids = []
    while True:
        assert len(json.dumps(page, ensure_ascii=False).encode("utf-8")) < 1024 * 1024
        assert len(json.dumps(page["tasks"], ensure_ascii=False).encode("utf-8")) <= TASK_PAGE_BYTE_BUDGET + 2
        ids.extend(row["task_id"] for row in page["tasks"])
        if page["task_next_offset"] is None:
            break
        page = call(service, "online.task_page", offset=page["task_next_offset"])
    assert ids == [record["task_id"] for record in records]


def test_resume_all_reparses_restored_tasks_once_and_resumes_mixed_states(tmp_path):
    class BlockedParser(FakeParser):
        def __init__(self):
            super().__init__(make_media())
            self.gate = threading.Event()
        def parse(self, url, cancel_event=None, *, use_cookies=True):
            self.urls.append((url, use_cookies))
            self.gate.wait(5)
            return self.media
    parser, downloads = BlockedParser(), FakeDownloads()
    store = DownloadTaskStore(tmp_path / "tasks.json")
    store.save([_historical_record(i, tmp_path, state) for i, state in enumerate(["suspended", "failed", "suspended"])])
    service = make_service(tmp_path, downloads, parser, store=store)
    service.restore_state()
    # A paused queued task is resumed by the ordinary queue manager path.
    paused = list(service.online.queue.tasks())[2]
    paused.final_state, paused.needs_reparse, paused.queued_paused = None, False, True
    call(service, "online.resume_all")
    call(service, "online.resume_all")
    pending = [r for r in service.online._results.values() if r.retry_task_id]
    assert len(pending) == 2
    assert {item.retry_task_id for item in pending} == {task.task_id for task in list(service.online.queue.tasks())[:2]}
    assert paused.effective_state.value in {"queued", "running"}
    parser.gate.set()
    pump(service, lambda: all(item.state == "success" for item in pending))
    call(service, "online.suspend", task_id=paused.task_id)
    pump(service, lambda: paused.worker is None)
    service.online.stop()
    pump(service, lambda: service.online.stop())


def test_close_return_cancels_each_waiting_parse_and_allows_new_work(tmp_path):
    class BlockedParser(FakeParser):
        def __init__(self):
            super().__init__(make_media())
            self.gate = threading.Event()
        def parse(self, url, cancel_event=None, *, use_cookies=True):
            self.urls.append((url, use_cookies))
            self.gate.wait(5)
            return self.media  # late success must not revive the cancelled result
    parser = BlockedParser()
    service = make_service(tmp_path, FakeDownloads(), parser)
    result_ids = call(service, "online.parse", urls=[f"https://example.test/{i}" for i in range(3)])["result_ids"]
    assert service.shutdown.request()["phase"] == "stopping"
    assert all(service.online._results[i].state == "cancelled" for i in result_ids)
    service.shutdown.action({"action": "return"})
    parser.gate.set()
    pump(service, lambda: service.online._parse_active is None)
    assert all(service.online._results[i].state == "cancelled" for i in result_ids)
    for result_id in result_ids:
        call(service, "online.remove_result", result_id=result_id)
    assert not service.online.state()["results"]
    new_id = call(service, "online.parse", urls=["https://example.test/new"])["result_ids"][0]
    pump(service, lambda: service.online._results[new_id].state == "success")


def test_default_output_directory_survives_full_user_settings_transaction_and_domain_rebuild(tmp_path):
    import json
    from subforge_app.application.online_domain import OnlineDomain
    from subforge_app.application.settings import ProductionSettingsService
    from subforge_app.user_settings import UserSettingsStore, clear_user_settings_cache

    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    original = store.load()
    original["target_lang"] = "French"
    original["online_video"]["retries"] = 7
    store.save(original)
    downloads, parser, auth = FakeDownloads(), FakeParser(make_media()), FakeAuth()
    def factory(settings):
        return OnlineServices(settings, parser=parser, download_service=downloads, auth_service=auth,
                              pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="")))
    def domain(settings_store):
        return OnlineDomain(settings=ProductionSettingsService(settings_store), accepts_tasks=lambda: True,
                            services_factory=factory, task_store=DownloadTaskStore(tmp_path / "tasks.json"),
                            partials=NullPartials())
    first = domain(store)
    chosen = str(tmp_path / "output")
    first.set_options({"changes": {"output_dir": chosen, "download_thumbnail": False}})
    complete = store.load()
    assert complete["target_lang"] == "French" and complete["online_video"]["retries"] == 7
    assert complete["online_video"]["output_dir"] == chosen
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete
    clear_user_settings_cache()
    second = domain(UserSettingsStore(legacy_path=snapshot))
    assert second.state()["output_dir"] == chosen
    assert second._current_settings().download_thumbnail is False
    with pytest.raises(ProtocolError):
        first.set_options({"changes": {"output_dir": str(tmp_path / "other"), "retries": -1}})
    assert store.load()["online_video"]["output_dir"] == chosen


def test_task_page_stays_on_same_offset_when_earlier_rows_change_size(tmp_path):
    store = DownloadTaskStore(tmp_path / "tasks.json")
    store.save([_historical_record(i, tmp_path) for i in range(50)])
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()), store=store)
    service.restore_state()
    page = call(service, "online.task_page", offset=20)
    selected = page["tasks"][0]["task_id"]
    list(service.online.queue.tasks())[0].handoff_note = "长" * 10000
    refreshed = service.online.state()
    assert refreshed["task_offset"] == 20 and refreshed["tasks"][0]["task_id"] == selected


def test_extreme_restored_task_fields_do_not_exceed_snapshot_budget(tmp_path):
    import json
    store = DownloadTaskStore(tmp_path / "tasks.json")
    record = _historical_record(0, tmp_path)
    record.update(output_dir="C:/" + "长" * 100000, filename="x" * 100000,
                  title="t" * 100000, handoff_note="n" * 100000)
    store.save([record])
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()), store=store)
    service.restore_state()
    snapshot = service.online.state()
    assert len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")) < 128 * 1024
    assert snapshot["tasks"][0]["can_remove"] and snapshot["tasks"][0]["output_dir"] == ""


def test_bulk_reparse_results_keep_snapshot_bounded_without_hiding_tasks(tmp_path):
    import json
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()))
    for index in range(500):
        service.online._new_result(f"https://example.test/{index}", True, retry_task_id=f"{index + 1:032x}")
    snapshot = service.online.state()
    assert len(snapshot["results"]) <= 40
    assert len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")) < 128 * 1024


def test_ordinary_parse_queue_rejects_over_limit_explicitly(tmp_path):
    service = make_service(tmp_path, FakeDownloads(), FakeParser(make_media()))
    for index in range(40):
        service.online._new_result(f"https://example.test/{index}", True)
    with pytest.raises(ProtocolError) as error:
        call(service, "online.parse", urls=["https://example.test/overflow"])
    assert error.value.code == "queue_full"
    assert len(service.online.state()["results"]) == 40
