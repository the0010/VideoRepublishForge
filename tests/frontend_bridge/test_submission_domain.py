"""Video-submission domain with a scripted upload service, credential store and draft store.

The real ``UploadQueueManager``/``UploadWorker`` (QThread) schedule the fake uploads, so these tests need an
event loop and are ``serial``. Nothing reaches bilibili, an LLM, a browser cookie store or a real credential.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QCoreApplication

from media_sink.bili.qrcode_login import QrcodePollResult, QrcodeState
from media_sink.errors import CancelledError, SubmitAmbiguousError
from media_sink.models import UploadResult, UploadSettings
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.bili_drafts import BiliDraft, BiliDraftStore
from subforge_app.frontend_bridge.protocol import ProtocolError

pytestmark = pytest.mark.serial


class FakeStore:
    directory = Path("C:/nowhere/bili")
    credential_path = directory / "credential.json"
    metadata_path = directory / "meta.json"

    def __init__(self, configured=True):
        self.configured = configured
        self.saved = []
        self.cleared = False

    def exists(self):
        return self.configured

    def is_expired(self):
        return False

    def load_metadata(self):
        return {"dede_user_id": "42", "source": "test", "saved_at": "2026-10-26T00:00:00"}

    def save_from(self, raw, *, source):
        self.saved.append((dict(raw) if isinstance(raw, dict) else raw, source))
        self.configured = True
        return {"SESSDATA": "x"}

    def clear(self):
        self.cleared = True
        self.configured = False


class FakeClient:
    def close(self):
        pass


class FakeService:
    """Stand-in for ``UploadService``: ``upload`` blocks on ``gate`` and can be told to fail."""

    def __init__(self, store):
        self.settings = UploadSettings()
        self.credential_store = store
        self.gate = threading.Event()
        self.calls = []
        self.failure = None
        self.client_factory = FakeClient

    def account_identity(self):
        return "uid=42|gen=1"

    def check_login(self):
        return {"uid": 42, "nickname": "测试用户", "level": 5}

    def upload(self, meta, selection, *, on_progress=None, cancel_event=None, resume=None, expected_account=""):
        self.calls.append((meta, selection, resume, expected_account))
        while not self.gate.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            time.sleep(0.005)
        if self.failure is not None:
            raise self.failure
        return UploadResult("BV1xx", 1, True)


class MemoryDrafts:
    def __init__(self):
        self.items = {}

    def load(self):
        return tuple(self.items.values())

    def load_detailed(self):
        return SimpleNamespace(drafts=self.load(), degraded=False, backup_path="")

    def upsert(self, draft):
        self.items[draft.draft_id] = draft
        return True

    def remove(self, draft_id):
        self.items.pop(draft_id, None)
        return True


def make(tmp_path, *, store=None, **options):
    store = store or FakeStore()
    fake = FakeService(store)
    drafts = MemoryDrafts()
    opts = {"service_factory": lambda settings: fake, "draft_store": drafts,
            "media_scanner": lambda video: SimpleNamespace(cover="", subtitles=(), video="", covers=(), videos=(),
                                                           cover_ambiguous=False, video_ambiguous=False)}
    opts.update(options)
    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None),
        speech_options={"process_factory": None, "work_root": tmp_path / "work", "preflight_checks": lambda *a: []},
        online_options={"services_factory": lambda s: (_ for _ in ()).throw(RuntimeError("no online")),
                        "partials": SimpleNamespace(record=lambda *a, **k: None, forget=lambda *a, **k: None,
                                                    register_pending=lambda *a, **k: None, entries=lambda: ()),
                        "task_store": SimpleNamespace(load=lambda: [], save=lambda r: None, notice=""),
                        "output_dir": str(tmp_path)},
        submission_options=opts)
    return service, fake, store, drafts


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


def video(tmp_path, name="clip.mp4"):
    path = tmp_path / name
    path.write_bytes(b"video-bytes")
    return str(path)


def ready_entry(service, tmp_path, name="clip.mp4", **fields):
    reply = call(service, "submission.add_videos", paths=[video(tmp_path, name)])
    entry_id = reply["entry_id"]
    base = {"title": "我的视频", "tags": ["标签"], "source": "https://example.test/v", "tid": 24}
    base.update(fields)
    call(service, "submission.update", entry_id=entry_id, fields=base)
    return entry_id


@pytest.fixture(autouse=True)
def _event_loop(qapp):
    return qapp


def test_adding_videos_validates_and_uses_the_saved_defaults(tmp_path):
    service, *_ = make(tmp_path)
    (tmp_path / "note.txt").write_text("x")
    reply = call(service, "submission.add_videos", paths=[video(tmp_path), str(tmp_path / "note.txt"), "relative.mp4"])
    assert len(reply["added"]) == 1 and len(reply["skipped"]) == 2
    again = call(service, "submission.add_videos", paths=[video(tmp_path)])
    assert again["added"] == [] and "已在稿件列表" in again["skipped"][0]["message"]
    entry = call(service, "submission.entry", entry_id=reply["entry_id"])
    assert entry["meta"]["title"] == "clip" and entry["meta"]["copyright"] == 2
    assert not entry["validation"]["valid"]  # no tag, no reprint source yet
    assert any("标签" in error for error in entry["validation"]["errors"])
    limits = call(service, "submission.options")["limits"]
    long_title = call(service, "submission.update", entry_id=reply["entry_id"], fields={"title": "长" * (limits["title"] + 1)})
    assert any("不能超过" in error for error in long_title["validation"]["errors"])
    with pytest.raises(ProtocolError):
        call(service, "submission.update", entry_id=reply["entry_id"], fields={"tid": "x"})
    with pytest.raises(ProtocolError):
        call(service, "submission.entry", entry_id="missing")


def test_a_manual_title_is_never_overwritten_by_source_or_templates(tmp_path):
    service, *_ = make(tmp_path)
    call(service, "submission.set_templates", title="【转载】${title}", description="来源：${url}")
    reply = call(service, "submission.add_videos", paths=[video(tmp_path)])
    entry_id = reply["entry_id"]
    followed = call(service, "submission.update_source", entry_id=entry_id,
                    fields={"title": "Original", "url": "https://example.test/watch"})
    assert followed["meta"]["title"] == "【转载】Original" and followed["meta"]["desc"] == "来源：https://example.test/watch"
    call(service, "submission.update", entry_id=entry_id, fields={"title": "我自己写的"})
    changed = call(service, "submission.update_source", entry_id=entry_id, fields={"title": "Another"})
    assert changed["meta"]["title"] == "我自己写的" and changed["follow"]["title"] is False
    assert changed["meta"]["desc"].startswith("来源：")  # the description still follows
    back = call(service, "submission.reapply", entry_id=entry_id, fields=["title"])
    assert back["meta"]["title"] == "【转载】Another"


def test_recommendation_is_a_candidate_and_late_results_are_dropped(tmp_path):
    gate, seen = threading.Event(), []

    def recommender(config, **kwargs):
        seen.append(kwargs["title"])
        gate.wait(5)
        return SimpleNamespace(translated_title="译名", tid=24, group_ids=(0,), tags=("推荐标签",))

    service, *_ = make(tmp_path, recommender=recommender)
    service.api._config.base_url = "https://api.example.test/v1"
    service.api._config.model = "m"
    service.api._config.api_key = "k"
    # this test drives the requests by hand; the automatic ones (P02) have their own tests
    call(service, "submission.set_recommendation_options", changes={"auto_category": False, "auto_tags": False})
    call(service, "submission.set_templates", tag_groups=[{"name": "组", "tags": ["组标签"], "default": False}])
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    call(service, "submission.update_source", entry_id=entry_id, fields={"title": "Source title"})
    call(service, "submission.update", entry_id=entry_id, fields={"tags": ["手写标签"], "tid": 27})
    call(service, "submission.recommend", entry_id=entry_id, kinds=["category", "tags", "title"])
    with pytest.raises(ProtocolError):  # one request at a time per entry
        call(service, "submission.recommend", entry_id=entry_id, kinds=["tags"])
    gate.set()
    pump(service, lambda: call(service, "submission.entry", entry_id=entry_id)["suggestion"] is not None)
    entry = call(service, "submission.entry", entry_id=entry_id)
    assert entry["meta"]["tags"] == ["手写标签"] and entry["meta"]["tid"] == 27  # nothing applied by itself
    assert entry["suggestion"]["tid"] == 24 and entry["suggestion"]["tags"] == ["推荐标签"]
    adopted = call(service, "submission.adopt", entry_id=entry_id, kind="tags")
    assert adopted["meta"]["tags"] == ["手写标签", "推荐标签"] and adopted["meta"]["tid"] == 27
    call(service, "submission.adopt", entry_id=entry_id, kind="category")
    assert call(service, "submission.entry", entry_id=entry_id)["meta"]["tid"] == 24

    # a late result for a removed entry and for a dismissed request changes nothing
    gate.clear()
    other = call(service, "submission.add_videos", paths=[video(tmp_path, "b.mp4")])["entry_id"]
    call(service, "submission.update_source", entry_id=other, fields={"title": "B"})
    call(service, "submission.recommend", entry_id=other, kinds=["tags"])
    call(service, "submission.dismiss_suggestion", entry_id=other)
    gate.set()
    time.sleep(0.2)
    pump(service, lambda: not service.submission._threads or all(not t.is_alive() for t in service.submission._threads))
    late = call(service, "submission.entry", entry_id=other)
    # D-H5: cancelling a request in flight leaves a "cancelled" marker without candidates; the late result is dropped
    assert late["suggestion"]["state"] == "cancelled" and late["suggestion"]["kinds"] == []
    assert late["suggestion"]["error"] == "" and "tags" not in late["suggestion"]
    assert late["meta"]["tags"] == [] and late["recommending"] is False
    removed = call(service, "submission.add_videos", paths=[video(tmp_path, "c.mp4")])["entry_id"]
    gate.clear()
    call(service, "submission.update_source", entry_id=removed, fields={"title": "C"})
    call(service, "submission.recommend", entry_id=removed, kinds=["tags"])
    call(service, "submission.remove", entry_id=removed)
    gate.set()
    pump(service, lambda: all(not t.is_alive() for t in service.submission._threads))
    assert removed not in {e["entry_id"] for e in call(service, "submission.state")["entries"]}


def test_recommendation_needs_a_configured_api(tmp_path):
    service, *_ = make(tmp_path)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    with pytest.raises(ProtocolError) as error:
        call(service, "submission.recommend", entry_id=entry_id, kinds=["tags"])
    assert error.value.code == "api_not_configured"


def test_submit_needs_a_decision_bound_to_the_exact_content(tmp_path):
    service, fake, store, _ = make(tmp_path)
    entry_id = ready_entry(service, tmp_path)
    invalid = call(service, "submission.submit", entry_id=call(service, "submission.add_videos",
                                                                 paths=[video(tmp_path, "x.mp4")])["entry_id"])
    assert invalid["status"] == "invalid" and not fake.calls
    first = call(service, "submission.submit", entry_id=entry_id)
    assert first["status"] == "needs_decision" and first["kind"] == "submit" and first["warnings"]
    decision = first["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    call(service, "submission.update", entry_id=entry_id, fields={"title": "改了标题"})
    with pytest.raises(ProtocolError) as error:  # the answer belonged to the old content
        call(service, "submission.submit", entry_id=entry_id, decision_id=decision["decision_id"])
    assert error.value.code == "decision_required"
    second = call(service, "submission.submit", entry_id=entry_id)["decision"]
    call(service, "decisions.respond", decision_id=second["decision_id"], scope=second["scope"], option="proceed")
    queued = call(service, "submission.submit", entry_id=entry_id, decision_id=second["decision_id"])
    assert queued["status"] == "queued"
    with pytest.raises(ProtocolError):  # the decision is single use
        call(service, "submission.submit", entry_id=entry_id, decision_id=second["decision_id"])
    pump(service, lambda: fake.calls)
    assert fake.calls[0][0].title == "改了标题" and fake.calls[0][3] == "uid=42|gen=1"
    fake.gate.set()
    pump(service, lambda: call(service, "submission.state")["tasks"][0]["state"] == "completed")
    task = call(service, "submission.state")["tasks"][0]
def test_finished_recommendation_is_announced_to_the_page(tmp_path):
    gate = threading.Event()

    def recommender(config, **kwargs):
        gate.wait(5)
        return SimpleNamespace(translated_title="译名", tid=None, group_ids=(), tags=())

    service, *_ = make(tmp_path, recommender=recommender)
    service.api._config.base_url = "https://api.example.test/v1"
    service.api._config.model = "m"
    service.api._config.api_key = "k"
    call(service, "submission.set_recommendation_options", changes={"auto_category": False, "auto_tags": False})
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    call(service, "submission.update_source", entry_id=entry_id, fields={"title": "Source title"})
    call(service, "submission.recommend", entry_id=entry_id, kinds=["title"])
    started = [e for e in service.tick() if e["event"] == "submission.changed"]  # the page sees the request begin
    assert started and any(r["recommending"] for r in started[-1]["payload"]["entries"])
    gate.set()
    events = pump(service, lambda: not call(service, "submission.entry", entry_id=entry_id)["recommending"])
    snapshots = [e["payload"] for e in events if e["event"] == "submission.changed"]
    last = next(r for r in snapshots[-1]["entries"] if r["entry_id"] == entry_id)
    assert last["recommending"] is False and last["has_suggestion"] is True


    assert task["bvid"] == "BV1xx" and task["state_label"] == "已投稿"
    store.configured = False
    service.submission._account_cache = None
    with pytest.raises(ProtocolError) as error:
        call(service, "submission.submit", entry_id=entry_id)
    assert error.value.code == "not_logged_in"


def confirm(service, method, **payload):
    first = call(service, method, **payload)
    assert first["status"] == "needs_decision"
    decision = first["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    return first, call(service, method, decision_id=decision["decision_id"], **payload)


def test_an_unknown_result_is_to_be_verified_and_is_never_resubmitted_silently(tmp_path):
    service, fake, *_ = make(tmp_path)
    fake.failure = SubmitAmbiguousError("timeout")
    entry_id = ready_entry(service, tmp_path)
    confirm(service, "submission.submit", entry_id=entry_id)
    fake.gate.set()
    pump(service, lambda: call(service, "submission.state")["tasks"] and call(service, "submission.state")["tasks"][0]["state"] == "failed")
    task = call(service, "submission.state")["tasks"][0]
    assert task["needs_check"] and task["state_label"] == "待核对" and "创作中心" in task["published_hint"]
    call(service, "submission.clear_finished")
    assert call(service, "submission.state")["tasks"]  # kept: it carries the warning
    assert len(fake.calls) == 1
    first, again = confirm(service, "submission.resubmit", task_id=task["task_id"])
    assert "创作中心" in first["message"] and again["status"] == "queued"
    pump(service, lambda: len(fake.calls) == 2)


def test_cancel_stops_a_running_upload_and_stop_waits_for_the_worker(tmp_path):
    service, fake, *_ = make(tmp_path)
    entry_id = ready_entry(service, tmp_path)
    confirm(service, "submission.submit", entry_id=entry_id)
    pump(service, lambda: fake.calls)
    task_id = call(service, "submission.state")["tasks"][0]["task_id"]
    call(service, "submission.cancel", task_id=task_id)
    pump(service, lambda: call(service, "submission.state")["tasks"][0]["state"] == "cancelled")
    # closing while another upload runs: stop() cancels it and only returns True when the thread ended
    second = ready_entry(service, tmp_path, name="two.mp4", title="第二个")
    confirm(service, "submission.submit", entry_id=second)
    pump(service, lambda: len(fake.calls) == 2)
    assert service.registry.busy_domains() == ["submission"]
    deadline = time.monotonic() + 8
    while not service.submission.stop():
        QCoreApplication.processEvents()
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_drafts_round_trip_through_the_shared_draft_format(tmp_path):
    service, _fake, _store, drafts = make(tmp_path)
    entry_id = ready_entry(service, tmp_path, desc="多行\n简介")
    saved = call(service, "submission.save_draft", entry_id=entry_id)
    draft = drafts.items[saved["draft_id"]]
    assert draft.meta.title == "我的视频" and draft.meta.desc == "多行\n简介" and draft.selection.video_path.endswith("clip.mp4")
    call(service, "submission.remove", entry_id=entry_id)
    restored = call(service, "submission.load_draft", draft_id=saved["draft_id"])
    entry = call(service, "submission.entry", entry_id=restored["entry_id"])
    assert entry["meta"]["tags"] == ["标签"] and entry["meta"]["desc"] == "多行\n简介" and entry["draft_id"] == saved["draft_id"]
    assert call(service, "submission.load_draft", draft_id=saved["draft_id"])["already_open"]
    call(service, "submission.delete_draft", draft_id=saved["draft_id"])
    assert call(service, "submission.state")["drafts"] == []
    # the real store writes the format the Qt page reads
    real = BiliDraftStore(tmp_path / "drafts.json")
    assert real.upsert(BiliDraft("d1", draft.meta, draft.selection, 1.0)) and real.load()[0].meta.title == "我的视频"


def test_account_views_never_contain_credentials_and_qr_login_saves_cookies_privately(tmp_path):
    secret_url = "https://passport.example.test/auth?auth_code=TOPSECRETCODE"
    polls = iter([QrcodePollResult(QrcodeState.WAITING), QrcodePollResult(QrcodeState.SCANNED),
                  QrcodePollResult(QrcodeState.SUCCESS, cookies={"SESSDATA": "S3CRET", "bili_jct": "J", "DedeUserID": "42"})])
    session = SimpleNamespace(url=secret_url, auth_code="TOPSECRETCODE", ttl_seconds=60.0,
                              secrets=(secret_url, "TOPSECRETCODE"))
    store = FakeStore(configured=False)
    service, fake, *_ = make(tmp_path, store=store, qr_requester=lambda client: session,
                             qr_poller=lambda client, s: next(polls))
    import subforge_app.application.submission_domain as module

    module.QR_POLL_SECONDS = 0.01
    call(service, "submission.qr_start")
    seen = []
    events = pump(service, lambda: store.saved, timeout=8)
    pump(service, lambda: (call(service, "submission.state")["qr"] or {}).get("state") == "success")
    snapshots = [e["payload"] for e in events if e["event"] == "submission.changed"]
    assert any(item["qr"] and item["qr"]["rows"] for item in snapshots)  # the matrix is shown while waiting
    dump = repr(snapshots) + repr(call(service, "submission.state"))
    assert "TOPSECRETCODE" not in dump and "S3CRET" not in dump and secret_url not in dump
    assert store.saved[0][1] == "qrcode" and call(service, "submission.state")["qr"]["rows"] is None
    call(service, "submission.test_login")
    pump(service, lambda: call(service, "submission.state")["account"]["verified"])
    assert call(service, "submission.state")["account"]["verified"]["nickname"] == "测试用户"
    call(service, "submission.logout")
    assert store.cleared and not call(service, "submission.state")["account"]["configured"]
    assert not seen and fake


def test_downloaded_media_is_registered_through_the_handoff_without_duplicates(tmp_path):
    service, *_ = make(tmp_path)
    path = video(tmp_path, "dl.mp4")
    first = service.submission.register_media({"path": path, "url": "https://example.test/w", "title": "Dl",
                                               "uploader": "Up", "description": "D"})
    assert first["registered"]
    second = service.submission.register_media({"path": path, "url": "https://example.test/w", "title": "Dl"})
    assert second["entry_id"] == first["entry_id"]
    entry = call(service, "submission.entry", entry_id=first["entry_id"])
    assert entry["source"]["title"] == "Dl" and entry["meta"]["source"] == "https://example.test/w"
    assert len(call(service, "submission.state")["entries"]) == 1


def test_templates_apply_to_local_online_and_preserve_manual_fields(tmp_path):
    service, *_ = make(tmp_path)
    call(service, "submission.set_templates", title="固定标题", description="来源 ${url}")
    path = video(tmp_path)
    local = call(service, "submission.add_videos", paths=[path])["entry_id"]
    detail = call(service, "submission.entry", entry_id=local)
    assert detail["meta"]["title"] == "固定标题"
    assert detail["meta"]["desc"].startswith("来源")
    call(service, "submission.update", entry_id=local, fields={"title": "手写"})
    call(service, "submission.set_templates", title="新 ${title}", description="网址 ${url}")
    service.submission.register_media({"path": path, "title": "原始", "url": "https://example.test/a"})
    detail = call(service, "submission.entry", entry_id=local)
    assert detail["meta"]["title"] == "手写"
    assert detail["meta"]["desc"] == "网址 https://example.test/a"
    assert detail["meta"]["source"] == "https://example.test/a"
    online = service.submission.register_media({"path": video(tmp_path, "online.mp4"),
                                                 "title": "在线", "url": "https://example.test/b"})
    detail = call(service, "submission.entry", entry_id=online["entry_id"])
    assert detail["meta"]["title"] == "新 在线"
    assert detail["meta"]["desc"] == "网址 https://example.test/b"
    call(service, "submission.set_templates", title="更新 ${title}", description="更新 ${url}")
    assert call(service, "submission.entry", entry_id=local)["meta"]["title"] == "手写"
    assert call(service, "submission.entry", entry_id=online["entry_id"])["meta"]["title"] == "更新 在线"


@pytest.mark.parametrize("action", ["cancel", "logout", "stop"])
def test_qr_late_success_is_discarded_and_new_login_wins(tmp_path, action):
    entered, release = threading.Event(), threading.Event()
    session = SimpleNamespace(url="https://example.test/q?secret=hidden", secrets=("hidden",))
    def poll(client, current):
        entered.set()
        release.wait(5)
        return QrcodePollResult(QrcodeState.SUCCESS, cookies={"SESSDATA": "late"})
    store = FakeStore(configured=False)
    service, *_ = make(tmp_path, store=store, qr_requester=lambda client: session, qr_poller=poll,
                       browser_extractor=lambda browser: {"SESSDATA": "new"})
    call(service, "submission.qr_start")
    assert entered.wait(5)
    with pytest.raises(ProtocolError) as error:
        call(service, "submission.import_browser", browser="chrome")
    assert error.value.code == "task_running"
    if action == "cancel":
        call(service, "submission.qr_cancel")
    elif action == "logout":
        call(service, "submission.logout")
    else:
        service.submission.stop()
    if action != "stop":
        call(service, "submission.import_browser", browser="chrome")
        pump(service, lambda: bool(store.saved))
    release.set()
    pump(service, lambda: all(not t.is_alive() for t in service.submission._threads))
    service.tick()
    assert all(raw.get("SESSDATA") != "late" for raw, _ in store.saved)
    assert len(store.saved) == (0 if action == "stop" else 1)


def test_account_import_and_qr_are_mutually_exclusive_and_logout_invalidates_import(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def extract(browser):
        entered.set()
        release.wait(5)
        return {"SESSDATA": "old"}
    store = FakeStore(configured=False)
    service, *_ = make(tmp_path, store=store, browser_extractor=extract)
    call(service, "submission.import_browser", browser="chrome")
    assert entered.wait(5)
    with pytest.raises(ProtocolError) as error:
        call(service, "submission.qr_start")
    assert error.value.code == "task_running"
    call(service, "submission.logout")
    release.set()
    pump(service, lambda: all(not t.is_alive() for t in service.submission._threads))
    service.tick()
    assert store.saved == [] and store.cleared


def test_new_upload_service_uses_updated_options_while_first_keeps_its_settings(tmp_path):
    store = FakeStore()
    services = []
    def factory(settings):
        fake = FakeService(store)
        fake.settings = settings
        services.append(fake)
        return fake
    service, *_ = make(tmp_path, store=store, service_factory=factory)
    first = ready_entry(service, tmp_path)
    confirm(service, "submission.submit", entry_id=first)
    pump(service, lambda: services and services[0].calls)
    old = services[0]
    old_line, old_threads = old.settings.line, old.settings.threads
    call(service, "submission.set_defaults", changes={"line": "bda2", "threads": 7})
    second = ready_entry(service, tmp_path, name="second.mp4", title="第二个")
    confirm(service, "submission.submit", entry_id=second)
    assert len(services) >= 2 and services[-1].settings.line == "bda2" and services[-1].settings.threads == 7
    assert (old.settings.line, old.settings.threads) == (old_line, old_threads)
    old.gate.set()
    pump(service, lambda: bool(services[-1].calls))
    assert services[-1].calls[0][0].title == "第二个"
    services[-1].gate.set()
    pump(service, lambda: not service.submission.queue.has_active())


@pytest.mark.parametrize("subtitles", [False, True])
def test_all_submission_confirmations_include_account_title_and_subtitles(tmp_path, subtitles):
    from media_sink.models import UploadResume

    service, fake, *_ = make(tmp_path)
    fake.failure = SubmitAmbiguousError("timeout")
    entry_id = ready_entry(service, tmp_path)
    if subtitles:
        path = tmp_path / "subtitle.srt"
        path.write_text("1\n00:00:01,000 --> 00:00:02,000\ntext\n", encoding="utf-8")
        call(service, "submission.update", entry_id=entry_id,
             fields={"subtitles": [{"path": str(path), "lan": "zh"}]})
    ordinary, queued = confirm(service, "submission.submit", entry_id=entry_id)
    fake.gate.set()
    pump(service, lambda: call(service, "submission.state")["tasks"][0]["state"] == "failed")
    task = service.submission.queue.task(queued["task_id"])
    unknown = call(service, "submission.resubmit", task_id=task.task_id)
    task.published_hint = ""
    task.failed_resume = UploadResume()
    resume = call(service, "submission.resubmit", task_id=task.task_id)
    for response in (ordinary, unknown, resume):
        message = response["message"]
        assert "42" in message and "我的视频" in message
        assert ("附带 1 条字幕" if subtitles else "不附带字幕（0 条）") in message
    assert "创作中心" in unknown["message"]
    assert "无需重传" in resume["message"]


def test_late_import_cannot_replace_a_newer_import_after_logout(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def extract(browser):
        if browser == "chrome":
            entered.set()
            release.wait(5)
            return {"SESSDATA": "old"}
        return {"SESSDATA": "new"}
    store = FakeStore(configured=False)
    service, *_ = make(tmp_path, store=store, browser_extractor=extract)
    call(service, "submission.import_browser", browser="chrome")
    assert entered.wait(5)
    call(service, "submission.logout")
    call(service, "submission.import_browser", browser="edge")
    pump(service, lambda: bool(store.saved))
    release.set()
    pump(service, lambda: all(not t.is_alive() for t in service.submission._threads))
    service.tick()
    assert store.saved == [({"SESSDATA": "new"}, "browser:edge")]
