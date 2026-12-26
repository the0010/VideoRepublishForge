"""Online-video parity with the Qt page (O01-O15): options, pre-parse refresh, filters, caches and details.

A scripted queue stands in for ``DownloadQueueManager`` and parsing runs on an inline "thread", so no
QThread, yt-dlp, network, browser cookie store or component is touched and the tests need no event
loop. The real queue's scheduling is covered by ``test_online_domain.py`` (``serial``).
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from media_source.format_selector import FormatSelector
from media_source.models import DownloadResult, DownloadSelection, MediaFormat, MediaInfo, SubtitleTrack
from subforge_app.application import online_domain
from subforge_app.application.online_domain import OnlineServices, ParseResult
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"


class FakeSignal:
    def connect(self, callback):
        pass


class FakeQueue:
    """The part of ``DownloadQueueManager`` the domain uses, over plain objects."""

    def __init__(self, max_concurrent=3):
        self.max_concurrent = max_concurrent
        self.task_added = self.task_updated = self.task_removed = FakeSignal()
        self.task_completed = self.task_failed = self.queue_drained = FakeSignal()
        self._tasks: list = []
        self.retried: list = []
        self.updated_media: list = []

    def tasks(self):
        return list(self._tasks)

    def task(self, task_id):
        return next((task for task in self._tasks if task.task_id == task_id), None)

    def set_max_concurrent(self, value):
        self.max_concurrent = value

    def has_active(self):
        return False

    def restore_tasks(self, service, records):
        return []

    def update_media(self, task_id, media, selection=None):
        self.updated_media.append((task_id, media, selection))

    def retry(self, task_id, use_cookies=None, service=None):
        self.retried.append((task_id, use_cookies))
        return True

    def remove(self, task_id):
        return True

    def shutdown(self, timeout):
        pass


def make_media(url="https://example.test/watch?v=1", title="Demo video"):
    formats = (
        MediaFormat("v720", "", "mp4", height=720, vcodec="avc1", acodec="none", filesize=1_000_000),
        MediaFormat("v360", "", "mp4", height=360, vcodec="avc1", acodec="none", filesize=400_000),
        MediaFormat("a128", "", "m4a", abr=128, vcodec="none", acodec="mp4a", language="en", audio_kind="original",
                    filesize=500_000),
    )
    return MediaInfo(url, "id1", title, 65.0, formats, (SubtitleTrack("en", "", "srt"),), uploader="Uploader",
                     thumbnail_url="https://cdn.example.test/thumb.jpg")


def make_task(task_id, title, state, *, url="https://example.test/v", filename=None, terminal=None, **extra):
    task = SimpleNamespace(
        task_id=task_id, media=SimpleNamespace(title=title, source_url=url, formats=(), uploader="", description=""),
        filename=filename or title, effective_state=SimpleNamespace(value=state), worker=None,
        is_terminal=state in {"completed", "failed", "cancelled", "suspended"} if terminal is None else terminal,
        needs_reparse=False, use_cookies=True, persisted_error_summary="", persisted_error_detail="", error=None,
        handoff_note="", result=None, output_dir="D:/out", sandbox="D:/out/.subforge_temp/task_x",
        selection=DownloadSelection("v720", "a128", "mp4"), action="queue", progress=None,
        progress_estimate=SimpleNamespace(percent=None), resumable_bytes=0)
    task.__dict__.update(extra)
    return task


class FakeAuth:
    def __init__(self):
        self.refreshed = 0

    def managed_cookie_status(self):
        return SimpleNamespace(state="valid", valid=True, cookie_count=1, updated_at="", source="file", reason="")

    def refresh(self):
        self.refreshed += 1
        return self.managed_cookie_status()


class FakeParser:
    def __init__(self, media=None):
        self.media = media or make_media()
        self.urls: list = []

    def parse(self, url, cancel_event=None, *, use_cookies=True):
        self.urls.append((url, use_cookies))
        return self.media


class FakePartials:
    def __init__(self, entries=(), orphans=(0, 0)):
        self._entries = tuple(entries)
        self._orphans = orphans
        self.discarded: list = []
        self.swept = False

    def record(self, *a, **k): pass
    def forget(self, *a, **k): pass
    def register_pending(self, *a, **k): pass
    def entries(self): return self._entries

    def discard(self, path):
        self.discarded.append(str(path))
        return 7

    def orphan_bytes(self, **kwargs):
        return self._orphans

    def discard_orphans(self, **kwargs):
        self.swept = True
        return SimpleNamespace(removed_dirs=self._orphans[0], freed_bytes=self._orphans[1])


class NullStore:
    notice = ""

    def load(self):
        return ()

    def save(self, records):
        pass


class InlineThread:
    def __init__(self, target, args=(), name="", daemon=True):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


def make_service(tmp_path, *, parser=None, auth=None, partials=None):
    auth = auth or FakeAuth()
    parser = parser or FakeParser()

    def services_factory(settings):
        return OnlineServices(settings, parser=parser, download_service=SimpleNamespace(close=lambda: None),
                              auth_service=auth, pot_manager=SimpleNamespace(status=SimpleNamespace(running=False, degraded_reason="未启动")))

    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None),
        speech_options={"process_factory": None, "work_root": tmp_path / "work"},
        online_options={"services_factory": services_factory, "queue_factory": FakeQueue, "task_store": NullStore(),
                        "partials": partials or FakePartials(), "output_dir": str(tmp_path / "downloads")})
    return service


def call(service, method, **payload):
    return service.methods[method](payload)


@pytest.fixture
def inline_threads(monkeypatch):
    monkeypatch.setattr(online_domain, "threading",
                        SimpleNamespace(Thread=InlineThread, Event=threading.Event, Lock=threading.Lock))


# ---- O01-O03, O05, O06, O07: options ---------------------------------------------------------------------
def test_every_missing_option_can_be_changed_and_the_po_token_is_never_echoed(tmp_path):
    service = make_service(tmp_path)
    token = "TOKEN-VALUE-1234567890"
    reply = call(service, "online.set_options", changes={
        "po_token": token, "pot_provider_enabled": True, "pot_provider_timeout_seconds": 25,
        "preferred_audio_languages": ["orig", "zh", "en"], "auth_auto_refresh": False,
        "auth_refresh_before_parse": True, "cookie_cleaning_enabled": False, "normalize_online_subtitles": True,
        "embed_metadata": False, "auto_switch_to_result_page": False, "online_subtitle_timing": "qwen"})
    options = reply["snapshot"]["options"]
    assert options["po_token_configured"] is True and options["pot_provider_enabled"] is True
    assert options["pot_provider_timeout_seconds"] == 25 and options["preferred_audio_languages"] == ["orig", "zh", "en"]
    assert options["auth_auto_refresh"] is False and options["auth_refresh_before_parse"] is True
    assert options["cookie_cleaning_enabled"] is False and options["normalize_online_subtitles"] is True
    assert options["embed_metadata"] is False and options["auto_switch_to_result_page"] is False
    assert options["online_subtitle_timing"] == "qwen"
    assert token not in repr(reply) and token not in repr(call(service, "online.state"))
    saved = service.settings.group("online_video")
    assert saved["po_token"] == token and saved["preferred_audio_languages"] == ["orig", "zh", "en"]
    assert service.settings.group("speech_backends")["online_subtitle_timing"] == "qwen"
    assert saved["output_dir"] == ""  # the default folder and the other online settings are carried through
    cleared = call(service, "online.set_options", changes={"po_token": ""})
    assert cleared["snapshot"]["options"]["po_token_configured"] is False
    for bad in ({"po_token": "a\nb"}, {"po_token": 5}, {"po_token": "x" * 5000}, {"pot_provider_timeout_seconds": 0},
                {"pot_provider_timeout_seconds": 61}, {"preferred_audio_languages": "zh"},
                {"preferred_audio_languages": ["zh,en"]}, {"preferred_audio_languages": [""]},
                {"preferred_audio_languages": ["x"] * 21}, {"auth_auto_refresh": "yes"}, {"embed_metadata": 1},
                {"online_subtitle_timing": "other"}, {"unknown_option": True}):
        with pytest.raises(ProtocolError):
            call(service, "online.set_options", changes=bad)


# ---- O04: refresh before parsing ----------------------------------------------------------------------------
def test_the_cookie_is_refreshed_once_before_the_first_link_of_a_batch(tmp_path, inline_threads):
    auth, parser = FakeAuth(), FakeParser()
    service = make_service(tmp_path, parser=parser, auth=auth)
    call(service, "online.parse", urls=["https://example.test/a"])
    service.tick()
    assert auth.refreshed == 0  # the preference is off by default
    call(service, "online.set_auth", source="chrome")
    call(service, "online.set_options", changes={"auth_refresh_before_parse": True})
    call(service, "online.parse", urls=["https://example.test/b", "https://example.test/c"])
    for _ in range(4):
        service.tick()
    assert auth.refreshed == 1  # once per batch, before its first link
    assert [url for url, _cookies in parser.urls][-2:] == ["https://example.test/b", "https://example.test/c"]
    call(service, "online.parse", urls=["https://example.test/d"], use_cookies=False)
    for _ in range(3):
        service.tick()
    assert auth.refreshed == 1  # "without cookies" never refreshes


def test_a_failing_refresh_does_not_block_parsing(tmp_path, inline_threads):
    class BrokenAuth(FakeAuth):
        def refresh(self):
            raise RuntimeError("browser locked")

    parser = FakeParser()
    service = make_service(tmp_path, parser=parser, auth=BrokenAuth())
    call(service, "online.set_auth", source="edge")
    call(service, "online.set_options", changes={"auth_refresh_before_parse": True})
    call(service, "online.parse", urls=["https://example.test/a"])
    service.tick()
    assert parser.urls and service.online.state()["results"][0]["state"] == "success"


# ---- O06 / O07: hand-off decides the page and the timing path ----------------------------------------------
def completed_subtitle_task(tmp_path, *, subtitle_only=False):
    subtitle = tmp_path / "clip.en.srt"
    subtitle.write_text(SRT, encoding="utf-8")
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")
    selection = DownloadSelection("v720", "a128", "mp4", subtitle_only=subtitle_only, subtitle_languages=("en",))
    task = make_task("t1", "Clip", "completed", selection=selection, action="subtitle")
    result = DownloadResult(str(subtitle if subtitle_only else media), selection, True,
                            subtitle_path="" if subtitle_only else str(subtitle))
    return task, result, subtitle


def navigation(service):
    return [event["payload"]["navigate"] for event in service.online._pending_events if event["event"] == "online.notice"]


def test_an_online_subtitle_asks_the_front_end_to_open_the_translation_page_once_per_queue_drain(tmp_path):
    service = make_service(tmp_path)
    task, result, subtitle = completed_subtitle_task(tmp_path)
    service.online._hand_off(task, result)
    assert navigation(service) == ["translation"] and service.workspace.find_by_path(str(subtitle)) is not None
    other, other_result, _ = completed_subtitle_task(tmp_path)
    other.task_id = "t2"
    service.online._hand_off(other, other_result)
    assert navigation(service) == ["translation", ""]  # a second completion in the same drain does not yank the page
    service.online._queue_drained()
    service.online._pending_events.clear()
    service.online._hand_off(other, other_result)
    assert navigation(service) == ["translation"]
    call(service, "online.set_options", changes={"auto_switch_to_result_page": False})
    service.online._queue_drained()
    service.online._pending_events.clear()
    service.online._hand_off(other, other_result)
    assert navigation(service) == [""]  # switched off: the notice still reports the hand-off


def test_a_transcribe_download_opens_the_speech_page(tmp_path):
    service = make_service(tmp_path)
    queued = []
    service.online._speech = SimpleNamespace(queue_media=lambda path, start=False: queued.append((path, start)) or
                                             {"queued": True, "started": start, "message": "已加入语音转字幕并开始转录。"})
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"x")
    selection = DownloadSelection("v720", "a128", "mp4")
    result = DownloadResult(str(media), selection, True)
    service.online._hand_off(make_task("t1", "Clip", "completed", action="transcribe"), result)
    service.online._queue_drained()
    service.online._hand_off(make_task("t2", "Clip", "completed", action="queue"), result)
    assert queued == [(str(media), True), (str(media), False)]
    assert navigation(service) == ["speech", ""]


def test_qwen_timing_takes_the_online_subtitle_before_translation_and_keeps_the_original_on_refusal(tmp_path):
    service = make_service(tmp_path)
    task, result, subtitle = completed_subtitle_task(tmp_path)
    calls = []
    service.online._speech = SimpleNamespace(
        queue_media=lambda *a, **k: {"queued": False, "started": False, "message": ""},
        align_online_subtitle=lambda media, sub: calls.append((media, sub)) or {"started": True, "message": ""})
    note = service.online._hand_off(task, result)
    assert calls == [(result.output_path, str(subtitle))] and "Qwen" in note
    assert service.workspace.find_by_path(str(subtitle)) is None  # translation only gets it if Qwen fails
    assert navigation(service) == ["speech"]
    service.online._pending_events.clear()
    service.online._queue_drained()
    service.online._speech = SimpleNamespace(
        queue_media=lambda *a, **k: {"queued": False, "started": False, "message": ""},
        align_online_subtitle=lambda media, sub: {"started": False, "message": "在线字幕保留原时间：未选择对齐语言"})
    note = service.online._hand_off(task, result)
    assert service.workspace.find_by_path(str(subtitle)) is not None and "保留原时间" in note
    # a subtitle-only task has no video to align against
    only, only_result, only_subtitle = completed_subtitle_task(tmp_path, subtitle_only=True)
    calls.clear()
    service.online._speech = SimpleNamespace(queue_media=None, align_online_subtitle=lambda *a: calls.append(a) or {"started": True})
    service.online._hand_off(only, only_result)
    assert calls == []


# ---- O08: filter, search and sort ----------------------------------------------------------------------------
def test_the_download_list_can_be_filtered_searched_and_sorted_by_the_host(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    online = service.online
    online.queue._tasks = [
        make_task("a", "Zebra lesson", "running", url="https://site.test/zebra"),
        make_task("b", "apple pie", "queued", url="https://site.test/apple", filename="dessert"),
        make_task("c", "Mango", "suspended", url="https://other.test/m"),
        make_task("d", "banana", "paused", url="https://site.test/banana"),
        make_task("e", "Cherry", "completed", url="https://site.test/cherry"),
        make_task("f", "Date", "failed", url="https://site.test/date"),
    ]
    monkeypatch.setattr(online, "task_view", lambda task: {"task_id": task.task_id, "title": task.media.title})

    def ids(**extra):
        reply = call(service, "online.task_page", offset=0, **extra)
        return [item["task_id"] for item in reply["tasks"]], reply

    assert ids()[0] == list("abcdef")
    found, reply = ids(state_filter="paused")
    assert found == ["c", "d"] and reply["task_matched"] == 2 and reply["task_total"] == 6  # paused includes stopped
    assert reply["counts"]["running"] == 1  # the status counts always describe the whole queue
    assert ids(state_filter="all", query="SITE.test/ap")[0] == ["b"]  # URL, case-insensitive
    assert ids(query="dessert")[0] == ["b"]  # file name
    assert ids(query="")[0] == list("abcdef")
    assert ids(sort="title")[0] == ["b", "d", "e", "f", "c", "a"]
    assert ids(sort="state")[0] == ["e", "f", "d", "b", "a", "c"]  # by state name, then title
    assert ids(sort="added", state_filter="failed")[0] == ["f"]
    found, reply = ids(state_filter="running", query="nothing")
    assert found == [] and reply["task_matched"] == 0 and reply["task_next_offset"] is None
    assert reply["task_filter"] == {"state_filter": "running", "query": "nothing", "sort": "added"}
    for bad in ({"state_filter": "weird"}, {"sort": "random"}, {"query": "x" * 201}, {"query": 5}):
        with pytest.raises(ProtocolError):
            call(service, "online.task_page", offset=0, **bad)
    call(service, "online.task_page", offset=0, state_filter="all", query="", sort="added")


def test_filtered_paging_uses_the_matching_list_for_its_cursors(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    online = service.online
    online.queue._tasks = [make_task(f"t{n}", f"video {n}", "completed" if n % 2 else "failed") for n in range(45)]
    monkeypatch.setattr(online, "task_view", lambda task: {"task_id": task.task_id, "title": task.media.title})
    first = call(service, "online.task_page", offset=0, state_filter="failed")
    assert first["task_matched"] == 23 and len(first["tasks"]) == 20 and first["task_next_offset"] == 20
    second = call(service, "online.task_page", offset=20)
    assert [item["task_id"] for item in second["tasks"]] == ["t40", "t42", "t44"] and second["task_next_offset"] is None
    assert second["task_previous_offset"] == 0


# ---- O09 / O10: retained caches ---------------------------------------------------------------------------------
def test_earlier_downloads_are_listed_with_their_links_and_orphans_are_swept_too(tmp_path):
    entries = [
        SimpleNamespace(task_dir=tmp_path / "t1", title="Old video", filename="old", source_url="https://site.test/old",
                        size_bytes=5_000_000),
        SimpleNamespace(task_dir=tmp_path / "t2", title="", filename="", source_url="", size_bytes=1_000),
        SimpleNamespace(task_dir=tmp_path / "live", title="Running", filename="r", source_url="https://site.test/r",
                        size_bytes=9),
    ]
    partials = FakePartials(entries, orphans=(2, 3_000_000))
    service = make_service(tmp_path, partials=partials)
    service.online.queue._tasks = [make_task("live", "Running", "running", sandbox=str(tmp_path / "live"), terminal=False,
                                             worker=object())]
    service.online.task_view = lambda task: {"task_id": task.task_id}
    listing = call(service, "online.partials")
    assert listing["count"] == 4 and listing["prior_count"] == 1 and listing["orphan_count"] == 2
    assert [(e["title"], e["source_url"]) for e in listing["entries"]] == [("Old video", "https://site.test/old")]
    assert "另有 2 项无法关联原 URL" in listing["text"] and "填入解析框" in listing["text"]
    state = call(service, "online.state")["partials"]
    assert state["count"] == 4 and "entries" not in state  # the snapshot carries only the summary
    cleared = call(service, "online.clear_partials")
    assert partials.swept and cleared["removed"] == 4 and cleared["freed_bytes"] >= 3_000_000  # two records + two orphans
    assert str(tmp_path / "live") not in partials.discarded  # a live download is never touched


# ---- O11: size and container ------------------------------------------------------------------------------------
def test_the_chosen_combination_reports_its_total_size_container_and_thumbnail(tmp_path):
    service = make_service(tmp_path)
    online = service.online
    media = make_media()
    online._results["r1"] = ParseResult("r1", media.source_url, state="success", media=media)
    online._result_order.append("r1")
    details = call(service, "online.result", result_id="r1")
    assert "thumbnail_url" not in details
    assert details["thumbnail_state"] == "idle" and details["thumbnail_data"] == ""
    estimate = call(service, "online.estimate", result_id="r1", video_format_id="v720", audio_format_id="a128")
    assert estimate["ok"] is True and estimate["size"].endswith("MB") and estimate["size"] != "未知"
    selector = FormatSelector()
    formats = {item.format_id: item for item in media.formats}
    assert estimate["container"] == selector.choose_container(formats["v720"], formats["a128"], audio_only=False)
    audio_only = call(service, "online.estimate", result_id="r1", audio_only=True, audio_format_id="a128")
    assert audio_only["ok"] and audio_only["size"] != "未知"
    assert audio_only["size"] != estimate["size"]
    broken = call(service, "online.estimate", result_id="r1", video_format_id="gone")
    assert broken["ok"] is False and "不可用" in broken["message"]
    with pytest.raises(ProtocolError):
        call(service, "online.estimate", result_id="missing")
    media_unsafe = MediaInfo(media.source_url, "id", "t", 1.0, media.formats, (), thumbnail_url="file:///C:/secret.png")
    online._results["r2"] = ParseResult("r2", "u", state="success", media=media_unsafe)
    assert "thumbnail_url" not in call(service, "online.result", result_id="r2")
    assert call(service, "online.thumbnail", result_id="r2")["state"] == "unavailable"


# ---- O13: full details ------------------------------------------------------------------------------------------
def test_task_details_show_source_paths_and_errors_without_secrets(tmp_path):
    service = make_service(tmp_path)
    call(service, "online.set_options", changes={"po_token": "SECRET-POT-TOKEN-VALUE"})
    failing = make_task("f1", "Broken", "failed", url="https://site.test/watch?v=9",
                        persisted_error_summary="下载失败", persisted_error_detail="HTTP 403 token=SECRET-POT-TOKEN-VALUE",
                        handoff_note="下载未完成。")
    done = make_task("c1", "Fine", "completed", result=DownloadResult("D:/out/Fine.mp4", DownloadSelection("v", "a", "mp4"), True,
                                                                       subtitle_path="D:/out/Fine.en.srt"))
    service.online.queue._tasks = [failing, done]
    text = call(service, "online.task_details", task_id="f1")["text"]
    for expected in ("状态：失败", "标题：Broken", "来源：https://site.test/watch?v=9", "输出目录：D:/out",
                     "缓存目录：", "失败摘要：下载失败", "详情：HTTP 403", "结果：下载未完成。"):
        assert expected in text
    assert "SECRET-POT-TOKEN-VALUE" not in text
    finished = call(service, "online.task_details", task_id="c1")["text"]
    assert "输出文件：D:/out/Fine.mp4" in finished and "字幕文件：D:/out/Fine.en.srt" in finished
    assert "缓存目录" not in finished
    with pytest.raises(ProtocolError):
        call(service, "online.task_details", task_id="missing")


# ---- O14 / O15: retry without cookies and explicit re-parse ---------------------------------------------------------
def test_a_task_can_be_retried_without_cookies_and_re_parsed_on_demand(tmp_path, inline_threads):
    parser = FakeParser()
    service = make_service(tmp_path, parser=parser)
    online = service.online
    task = make_task("x1", "Demo video", "failed", url="https://example.test/watch?v=1",
                     selection=DownloadSelection("v720", "a128", "mp4"))
    task.media = make_media()
    online.queue._tasks = [task]
    online.queue.retry = lambda task_id, use_cookies=None, service=None: online.queue.retried.append((task_id, use_cookies)) or True
    online.task_view = lambda item: {"task_id": item.task_id}
    online._persist = lambda: None
    reply = call(service, "online.retry", task_id="x1", use_cookies=False)
    assert reply["status"] == "queued" and online.queue.retried == [("x1", False)]
    assert call(service, "online.reparse", task_id="x1", use_cookies=False)["status"] == "reparsing"
    assert call(service, "online.reparse", task_id="x1")["status"] in {"reparsing", "queued"}
    for _ in range(3):
        service.tick()
    assert parser.urls[0] == ("https://example.test/watch?v=1", False)  # the per-task cookie choice is kept
    assert online.queue.updated_media and online.queue.updated_media[0][0] == "x1"
    assert online.queue.retried[-1][0] == "x1"  # the re-parsed task resumes with its original format choice
    running = make_task("r1", "Busy", "running", terminal=False, worker=object())
    done = make_task("d1", "Done", "completed")
    online.queue._tasks = [running, done]
    for bad in ("r1", "d1", "missing"):
        with pytest.raises(ProtocolError):
            call(service, "online.reparse", task_id=bad)
    with pytest.raises(ProtocolError):
        call(service, "online.reparse", task_id="d1", use_cookies="no")


# ---- W7 (C-H04, C-H05): recovery actions, parse progress, batch task commands, speed and ETA ---------------------------
class FailingParser(FakeParser):
    """Raises ``error`` while cookies are used; without cookies it answers."""

    def __init__(self, error, *, always=False):
        super().__init__()
        self.error, self.always = error, always

    def parse(self, url, cancel_event=None, *, use_cookies=True):
        self.urls.append((url, use_cookies))
        if use_cookies or self.always:
            raise self.error
        return self.media


def _results(service):
    return service.online.state()["results"]


def test_a_failed_parse_lists_what_can_help_and_is_parsed_again_without_cookies(tmp_path, inline_threads):
    from media_source.errors import AccessDeniedError, CookieOrLoginRequiredError

    parser = FailingParser(CookieOrLoginRequiredError("sig=SECRET"))
    service = make_service(tmp_path, parser=parser)
    url = "https://example.test/watch?v=1"
    call(service, "online.parse", urls=[url])
    service.tick()
    failed = _results(service)[0]
    assert failed["state"] == "failed" and failed["error_kind"] == "cookie_or_login_required"
    assert failed["recovery_actions"] == ["retry_without_cookies", "refresh_cookies"]
    assert "SECRET" not in str(failed)
    reply = call(service, "online.parse", result_id=failed["result_id"], use_cookies=False)
    assert reply["result_ids"] and reply["result_ids"][0] != failed["result_id"]
    service.tick()
    results = _results(service)
    assert [item["state"] for item in results] == ["success"] and results[0]["recovery_actions"] == []  # the old row is replaced
    assert parser.urls == [(url, True), (url, False)]
    # a refusal that cannot be cured by dropping the cookies does not offer to; a parse without cookies never does
    denied = FailingParser(AccessDeniedError(), always=True)
    (tmp_path / "other").mkdir()
    other = make_service(tmp_path / "other", parser=denied)
    call(other, "online.parse", urls=[url])
    other.tick()
    assert _results(other)[0]["recovery_actions"] == ["refresh_cookies"]
    call(other, "online.parse", urls=["https://example.test/b"], use_cookies=False)
    other.tick()
    assert _results(other)[-1]["recovery_actions"] == ["refresh_cookies"] and _results(other)[-1]["state"] == "failed"
    for bad, code in (("missing", "task_not_found"), (results[0]["result_id"], "invalid_task_transition")):
        with pytest.raises(ProtocolError) as error:
            call(service, "online.parse", result_id=bad, use_cookies=False)
        assert error.value.code == code


def test_the_snapshot_tells_how_far_a_batch_of_links_has_come(tmp_path, inline_threads):
    service = make_service(tmp_path)
    assert service.online.state()["parse_progress"] == {"total": 0, "done": 0, "current": ""}
    call(service, "online.parse", urls=["https://example.test/a", "https://example.test/b", "https://example.test/c"])
    first = service.online.state()["parse_progress"]
    assert (first["total"], first["done"]) == (3, 0) and first["current"] == _results(service)[0]["result_id"]
    service.online._results[_results(service)[0]["result_id"]].state = "success"       # one finished, one parsing, one waiting
    service.online._results[_results(service)[1]["result_id"]].state = "parsing"
    assert service.online.state()["parse_progress"]["done"] == 1
    for result in service.online._results.values():
        result.state = "success"
    assert service.online.state()["parse_progress"] == {"total": 0, "done": 0, "current": ""}


def test_download_tasks_name_the_recovery_that_can_help_and_show_speed_and_eta(tmp_path):
    from gui.online_video_queue import DownloadEstimateState, DownloadProgressEstimate
    from media_source.errors import AccessDeniedError, CookieOrLoginRequiredError, DiskFullError

    online = make_service(tmp_path).online
    cookie = make_task("t1", "A", "failed", error=CookieOrLoginRequiredError())
    assert online.task_view(cookie)["recovery_actions"] == ["retry_without_cookies", "reparse"]
    assert online.task_view(cookie)["error_kind"] == "cookie_or_login_required"
    no_cookie = make_task("t2", "B", "failed", error=CookieOrLoginRequiredError(), use_cookies=False)
    assert online.task_view(no_cookie)["recovery_actions"] == ["reparse"]
    assert online.task_view(make_task("t3", "C", "failed", error=AccessDeniedError()))["recovery_actions"] == ["reparse"]
    assert online.task_view(make_task("t4", "D", "failed", error=DiskFullError()))["recovery_actions"] == ["reparse"]
    restored = online.task_view(make_task("t5", "E", "suspended"))  # a restored task has no error object any more
    assert restored["recovery_actions"] == ["reparse"] and restored["error_kind"] == ""
    assert online.task_view(make_task("t6", "F", "completed"))["recovery_actions"] == []
    ready = DownloadProgressEstimate(speed_bytes_per_second=2.0 * 1024 * 1024, eta_seconds=200, state=DownloadEstimateState.READY, percent=40)
    running = online.task_view(make_task("t7", "G", "running", terminal=False, progress_estimate=ready))
    assert running["speed"] == "2.00 MiB/s" and running["eta"] == "3 分 20 秒" and running["recovery_actions"] == []
    estimating = DownloadProgressEstimate(speed_bytes_per_second=1024.0 * 1024, state=DownloadEstimateState.ESTIMATING)
    waiting = online.task_view(make_task("t8", "H", "running", terminal=False, progress_estimate=estimating))
    assert waiting["speed"] == "1.00 MiB/s" and waiting["eta"] == ""
    paused = online.task_view(make_task("t9", "I", "paused", terminal=False, progress_estimate=ready))
    assert paused["speed"] == "" and paused["eta"] == ""


def test_task_commands_take_up_to_two_hundred_task_ids_in_one_request(tmp_path):
    from gui.online_video_queue import DownloadProgressEstimate

    service = make_service(tmp_path)
    online = service.online
    online.queue._tasks = [make_task("a", "A", "running", terminal=False, progress_estimate=DownloadProgressEstimate()),
                           make_task("b", "B", "queued", terminal=False),
                           make_task("c", "C", "completed"), make_task("d", "D", "failed")]
    seen = {"pause": [], "retry": []}
    online.queue.pause = lambda task_id: seen["pause"].append(task_id)
    online.queue.retry = lambda task_id, use_cookies=None, service=None: seen["retry"].append((task_id, use_cookies)) or True
    reply = call(service, "online.pause", task_ids=["a", "b", "missing", "a"])
    assert seen["pause"] == ["a", "b"]                                       # the duplicate is dropped
    assert [(item["task_id"], item["ok"]) for item in reply["results"]] == [("a", True), ("b", True), ("missing", False)]
    assert reply["results"][2]["code"] == "task_not_found" and reply["results"][2]["error"]
    assert "snapshot" in reply and len(reply["snapshot"]["tasks"]) == 4
    # the single form keeps its earlier reply
    assert set(call(service, "online.pause", task_id="a")) == {"snapshot"} and seen["pause"] == ["a", "b", "a"]
    retried = call(service, "online.retry", task_ids=["d", "a"], use_cookies=False)
    assert seen["retry"] == [("d", False)]
    assert [item["ok"] for item in retried["results"]] == [True, False] and retried["results"][1]["code"] == "invalid_task_transition"
    removed = call(service, "online.remove", task_ids=["c", "d"], delete_cache=False)
    assert [item["ok"] for item in removed["results"]] == [True, True]
    for bad in ([], ["x"] * 0, [1], [""], "a", ["a"] * 1 + [str(n) for n in range(200)]):
        with pytest.raises(ProtocolError) as error:
            call(service, "online.pause", task_ids=bad)
        assert error.value.code == "invalid_argument"
    exactly = [str(n) for n in range(200)]
    assert len(call(service, "online.pause", task_ids=exactly)["results"]) == 200


def test_a_rejected_option_names_its_field_so_the_page_can_mark_it(tmp_path):
    service = make_service(tmp_path)
    for changes in ({"timeout_seconds": 0}, {"yt_dlp_path": "relative.exe"}, {"max_concurrent_downloads": 11},
                    {"proxy": "no-scheme"}, {"output_dir": "relative"}, {"pot_provider_timeout_seconds": 99}):
        with pytest.raises(ProtocolError) as error:
            call(service, "online.set_options", changes=changes)
        assert error.value.field == next(iter(changes)) and error.value.to_dict()["actions"][-1] == f"field:{next(iter(changes))}"
