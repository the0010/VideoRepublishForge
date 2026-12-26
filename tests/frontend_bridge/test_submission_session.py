"""Submission domain features that need no upload thread: session restore (P01), automatic suggestions (P02),
the recommendation switches (P03), template preview (P05) and validation issue fields (P06).

The upload queue is a scripted stand-in without Qt signals' event loop, the LLM and the media scan are
injected, and the session file lives in ``tmp_path``. Nothing reaches bilibili, a model or a real credential.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.submission_domain import ISSUE_FIELDS, classify_issue
from subforge_app.application.submission_session import SESSION_VERSION, SubmissionSessionStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)


class FakeQueue:
    """Only what the domain touches before a task exists."""

    def __init__(self, max_concurrent=1):
        for name in ("task_added", "task_updated", "task_removed", "task_completed", "task_failed"):
            setattr(self, name, _Signal())

    def has_active(self):
        return False

    def tasks(self):
        return []

    def shutdown(self, timeout_ms):
        pass


class CountingStore(SubmissionSessionStore):
    def __init__(self, path):
        super().__init__(path)
        self.saves = 0

    def save(self, entries, active_entry_id):
        self.saves += 1
        return super().save(entries, active_entry_id)


def no_media(video):
    return SimpleNamespace(cover="", subtitles=(), video="", covers=(), videos=(), cover_ambiguous=False,
                           video_ambiguous=False)


def make(tmp_path, *, store=None, recommender=None, ready_api=False, clock=None):
    options = {"queue_factory": FakeQueue, "media_scanner": no_media, "session_store": store,
               "service_factory": lambda settings: SimpleNamespace(), "draft_store": _Drafts()}
    if recommender is not None:
        options["recommender"] = recommender
    if clock is not None:
        options["clock"] = clock
    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None),
        online_options={"services_factory": lambda s: (_ for _ in ()).throw(RuntimeError("off")),
                        "task_store": type("S", (), {"load": lambda self: [], "save": lambda self, r: None, "notice": ""})(),
                        "partials": type("P", (), {"record": lambda *a, **k: None, "forget": lambda *a, **k: None,
                                                   "register_pending": lambda *a, **k: None,
                                                   "entries": lambda s: ()})(),
                        "output_dir": str(tmp_path)},
        speech_options={"process_factory": None, "work_root": tmp_path / "w", "preflight_checks": lambda *a: []},
        submission_options=options)
    if ready_api:
        service.api._config.base_url = "https://api.example.test/v1"
        service.api._config.model = "m"
        service.api._config.api_key = "k"
    return service


class _Drafts:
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


def call(service, method, **payload):
    return service.methods[method](payload)


def pump(service, predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        service.tick()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def video(tmp_path, name="clip.mp4"):
    path = tmp_path / name
    path.write_bytes(b"video-bytes")
    return str(path)


def entry_of(service, entry_id):
    return call(service, "submission.entry", entry_id=entry_id)


# ---- P01 ---------------------------------------------------------------------------------------------------
def test_the_work_session_survives_a_restart_without_touching_any_other_file(tmp_path):
    path = tmp_path / "state" / "winui_submission_session.json"
    first = make(tmp_path, store=SubmissionSessionStore(path))
    one = call(first, "submission.add_videos", paths=[video(tmp_path, "one.mp4"), video(tmp_path, "two.mp4")])["added"]
    call(first, "submission.update_source", entry_id=one[0], fields={"title": "Original", "url": "https://example.test/w"})
    call(first, "submission.update", entry_id=one[0], fields={"title": "我自己写的", "tags": ["手写"], "tid": 24,
                                                               "desc": "多行\n简介", "dynamic": "动态"})
    entry_of(first, one[1])  # the entry that is open when the program ends
    first.submission.save_session()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == SESSION_VERSION and [e["entry_id"] for e in document["entries"]] == one
    assert document["active_entry_id"] == one[1]
    assert "cookie" not in path.read_text(encoding="utf-8").lower()

    second = make(tmp_path, store=SubmissionSessionStore(path))
    assert call(second, "submission.state")["entries"] == []  # nothing before the start-up restore step
    second.restore_state()
    state = call(second, "submission.state")
    assert [e["entry_id"] for e in state["entries"]] == one and state["active_entry_id"] == one[1]
    restored = entry_of(second, one[0])
    assert restored["meta"]["title"] == "我自己写的" and restored["meta"]["desc"] == "多行\n简介"
    assert restored["meta"]["tags"] == ["手写"] and restored["meta"]["tid"] == 24 and restored["meta"]["dynamic"] == "动态"
    assert restored["source"]["title"] == "Original" and restored["follow"] == {"title": False, "desc": False}  # both were written by hand
    assert restored["video_name"] == "one.mp4"
    # the title the user wrote is still not overwritten by the source or the templates
    changed = call(second, "submission.update_source", entry_id=one[0], fields={"title": "Another"})
    assert changed["meta"]["title"] == "我自己写的"


def test_the_session_is_written_when_something_changed_and_at_most_once_a_second(tmp_path):
    now = [100.0]
    store = CountingStore(tmp_path / "s.json")
    service = make(tmp_path, store=store, clock=lambda: now[0])
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    service.tick()
    assert store.saves == 1 and store.path.is_file()
    for index in range(5):  # a burst of edits inside one second is written once, later
        call(service, "submission.update", entry_id=entry_id, fields={"title": f"标题{index}"})
        service.tick()
    assert store.saves == 1
    now[0] += 1.5
    service.tick()
    assert store.saves == 2 and json.loads(store.path.read_text(encoding="utf-8"))["entries"][0]["title"] == "标题4"
    now[0] += 5
    service.tick()
    assert store.saves == 2  # nothing changed: no write
    service.submission.stop()  # closing flushes immediately
    call(service, "submission.update", entry_id=entry_id, fields={"title": "最后"})
    service.submission.stop()
    assert json.loads(store.path.read_text(encoding="utf-8"))["entries"][0]["title"] == "最后"


def test_an_unreadable_session_is_kept_and_blocks_automatic_writes(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json", encoding="utf-8")
    service = make(tmp_path, store=SubmissionSessionStore(path))
    service.restore_state()
    notice = call(service, "submission.state")["session_notice"]
    assert "无法读取" in notice and "不会自动保存" in notice
    call(service, "submission.add_videos", paths=[video(tmp_path)])
    service.tick()
    service.submission.save_session()  # never raises
    assert path.read_text(encoding="utf-8") == "{not json"


def test_a_valid_backup_is_shown_while_the_damaged_original_is_left_alone(tmp_path):
    path = tmp_path / "s.json"
    store = SubmissionSessionStore(path)
    assert store.save([{"entry_id": "a" * 32, "video_path": str(tmp_path / "x.mp4"), "title": "旧", "tid": 3}], None)[0]
    assert store.save([{"entry_id": "a" * 32, "video_path": str(tmp_path / "x.mp4"), "title": "新", "tid": 3}], None)[0]
    path.write_text("garbage", encoding="utf-8")
    service = make(tmp_path, store=SubmissionSessionStore(path))
    service.restore_state()
    state = call(service, "submission.state")
    assert "备份" in state["session_notice"] and len(state["entries"]) == 1
    assert entry_of(service, "a" * 32)["meta"]["title"] == "旧"  # the previous good copy
    service.submission.save_session()
    assert path.read_text(encoding="utf-8") == "garbage"


def test_malformed_session_records_are_dropped_and_values_are_checked(tmp_path):
    path = tmp_path / "s.json"
    good = {"entry_id": "b" * 32, "video_path": str(tmp_path / "a.mp4"), "title": "好", "tid": 24, "copyright": 9,
            "tags": ["t", 3, " "], "subtitles": [{"path": str(tmp_path / "a.srt"), "lan": "zh"}, {"path": 1}],
            "source": {"title": "T", "url": 5}, "manual": ["tid", "bogus"]}
    path.write_text(json.dumps({"version": 1, "active_entry_id": "missing", "entries": [
        good, {"entry_id": 5}, "text", {"entry_id": "short"}, dict(good)]}), encoding="utf-8")
    service = make(tmp_path, store=SubmissionSessionStore(path))
    service.restore_state()
    state = call(service, "submission.state")
    assert [e["entry_id"] for e in state["entries"]] == ["b" * 32] and state["active_entry_id"] is None
    detail = entry_of(service, "b" * 32)
    assert detail["meta"]["copyright"] == 2 and detail["meta"]["tags"] == ["t"]
    assert [s["lan"] for s in detail["subtitles"]] == ["zh"] and detail["source"]["url"] == ""


def test_a_future_session_version_is_not_overwritten(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"version": 99, "entries": []}), encoding="utf-8")
    service = make(tmp_path, store=SubmissionSessionStore(path))
    service.restore_state()
    call(service, "submission.add_videos", paths=[video(tmp_path)])
    service.submission.save_session()
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 99


def test_without_a_session_store_nothing_is_written_and_restore_is_a_no_op(tmp_path):
    service = make(tmp_path)
    call(service, "submission.add_videos", paths=[video(tmp_path)])
    service.tick()
    service.restore_state()
    assert len(call(service, "submission.state")["entries"]) == 1
    assert not list(tmp_path.rglob("winui_submission_session.json"))


# ---- P02 / P03 -----------------------------------------------------------------------------------------------
def recommender_for(calls, *, error=None):
    def recommend(config, **kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return SimpleNamespace(translated_title="译名", tid=24, group_ids=(), tags=("推荐标签",))
    return recommend


def source(service, entry_id, title="Source title"):
    return call(service, "submission.update_source", entry_id=entry_id, fields={"title": title})


def wait_idle(service, entry_id):
    pump(service, lambda: not entry_of(service, entry_id)["recommending"])


def test_a_discovered_title_requests_category_and_tags_once_and_only_as_a_candidate(tmp_path):
    calls = []
    service = make(tmp_path, recommender=recommender_for(calls), ready_api=True)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    assert calls == []  # a local file has no source title yet
    source(service, entry_id)
    wait_idle(service, entry_id)
    assert len(calls) == 1 and calls[0]["include_category"] and calls[0]["include_tags"] and not calls[0]["include_title"]
    assert calls[0]["compact_prompt"] is True
    detail = entry_of(service, entry_id)
    assert detail["suggestion"]["tid"] == 24 and detail["suggestion"]["tags"] == ["推荐标签"]
    assert detail["meta"]["tid"] != 24 and "推荐标签" not in detail["meta"]["tags"]  # nothing applied by itself
    source(service, entry_id, "Another title")  # the automatic request is made once per entry
    assert len(calls) == 1
    adopted = call(service, "submission.adopt", entry_id=entry_id, kind="tags")
    assert "推荐标签" in adopted["meta"]["tags"]


def test_the_switches_decide_which_kinds_are_requested_and_the_prompt_mode(tmp_path):
    calls = []
    service = make(tmp_path, recommender=recommender_for(calls), ready_api=True)
    options = call(service, "submission.options")["recommendations"]
    assert options == {"auto_title": False, "auto_category": True, "auto_tags": True, "compact_prompt": True}
    reply = call(service, "submission.set_recommendation_options", changes={"auto_tags": False, "compact_prompt": False})
    assert reply["recommendations"] == {"auto_title": False, "auto_category": True, "auto_tags": False, "compact_prompt": False}
    assert service.settings.group("bili_recommendations")["auto_tags"] is False  # the complete settings were saved
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    source(service, entry_id)
    wait_idle(service, entry_id)
    assert calls[0]["include_category"] and not calls[0]["include_tags"] and calls[0]["compact_prompt"] is False
    call(service, "submission.set_recommendation_options", changes={"auto_category": False})
    other = call(service, "submission.add_videos", paths=[video(tmp_path, "b.mp4")])["entry_id"]
    source(service, other, "B")
    time.sleep(0.1)
    assert len(calls) == 1  # both switches off: nothing is requested
    for bad in ({}, {"auto_tags": "yes"}, {"unknown": True}):
        with pytest.raises(ProtocolError):
            call(service, "submission.set_recommendation_options", changes=bad)


@pytest.mark.parametrize("category,tags", [(False, False), (True, False), (True, True)])
def test_opted_in_title_is_requested_once_with_other_enabled_suggestions(tmp_path, category, tags):
    calls = []
    service = make(tmp_path, recommender=recommender_for(calls), ready_api=True)
    call(service, "submission.set_templates", title="${title}", description="")
    call(service, "submission.set_recommendation_options",
         changes={"auto_title": True, "auto_category": category, "auto_tags": tags})
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    source(service, entry_id)
    wait_idle(service, entry_id)
    assert len(calls) == 1
    assert calls[0]["include_title"] is True
    assert calls[0]["include_category"] is category and calls[0]["include_tags"] is tags
    detail = entry_of(service, entry_id)
    assert detail["suggestion"]["translated_title"] == "译名"
    assert detail["source"]["translated_title"] == ""  # opt-in allows a request; adoption still belongs to the user
    assert detail["meta"]["title"] == "Source title"
    source(service, entry_id, "Changed title")
    assert len(calls) == 1
    adopted = call(service, "submission.adopt", entry_id=entry_id, kind="title")
    assert adopted["source"]["translated_title"] == "译名"


@pytest.mark.parametrize("manual", ["translated", "cleared", "final_title", "restored"])
def test_automatic_titles_leave_manual_or_restored_entries_alone(tmp_path, manual):
    calls = []
    store = SubmissionSessionStore(tmp_path / "session.json")
    service = make(tmp_path, store=store, recommender=recommender_for(calls), ready_api=True)
    call(service, "submission.set_recommendation_options",
         changes={"auto_title": True, "auto_category": False, "auto_tags": False})
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    if manual in {"translated", "cleared"}:
        call(service, "submission.update_source", entry_id=entry_id,
             fields={"translated_title": "手写译名" if manual == "translated" else ""})
    elif manual == "final_title":
        call(service, "submission.update", entry_id=entry_id, fields={"title": "手写标题"})
    else:
        service.submission.save_session()
        service = make(tmp_path, store=SubmissionSessionStore(store.path), recommender=recommender_for(calls), ready_api=True)
        call(service, "submission.set_recommendation_options",
             changes={"auto_title": True, "auto_category": False, "auto_tags": False})
        service.restore_state()
    source(service, entry_id)
    wait_idle(service, entry_id)
    assert calls == []
    if manual == "final_title":
        assert entry_of(service, entry_id)["meta"]["title"] == "手写标题"


def test_automatic_requests_leave_hand_made_choices_restored_entries_and_unready_apis_alone(tmp_path):
    calls = []
    service = make(tmp_path, recommender=recommender_for(calls), ready_api=True)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    call(service, "submission.update", entry_id=entry_id, fields={"tid": 27})
    source(service, entry_id)
    wait_idle(service, entry_id)
    assert len(calls) == 1 and not calls[0]["include_category"] and calls[0]["include_tags"]  # the category is the user's
    # a draft that is loaded again is passive: it is not sent to the model
    saved = call(service, "submission.save_draft", entry_id=entry_id)
    call(service, "submission.remove", entry_id=entry_id)
    restored = call(service, "submission.load_draft", draft_id=saved["draft_id"])["entry_id"]
    source(service, restored, "Changed")
    time.sleep(0.1)
    assert len(calls) == 1
    # an API that is not configured is skipped without an error
    quiet = make(tmp_path, recommender=recommender_for(calls))
    entry_id = call(quiet, "submission.add_videos", paths=[video(tmp_path, "q.mp4")])["entry_id"]
    source(quiet, entry_id)
    time.sleep(0.1)
    assert len(calls) == 1 and call(quiet, "submission.state")["notice"] == ""


def test_a_failed_automatic_request_is_quiet_and_can_be_repeated_by_hand(tmp_path):
    service = make(tmp_path, recommender=recommender_for([], error=RuntimeError("model down")), ready_api=True)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    source(service, entry_id)
    wait_idle(service, entry_id)
    detail = entry_of(service, entry_id)
    assert detail["suggestion"]["state"] == "failed" and detail["suggestion"]["kinds"] == []
    assert "model down" in detail["suggestion"]["error"] and "自动建议请求失败" in detail["media_note"]
    assert call(service, "submission.state")["notice"] == ""  # no persistent error banner for a background request
    ok = []
    service.submission._recommender = recommender_for(ok)
    call(service, "submission.recommend", entry_id=entry_id, kinds=["category", "tags"])
    wait_idle(service, entry_id)
    assert entry_of(service, entry_id)["suggestion"]["tid"] == 24


def test_a_downloaded_video_with_a_title_is_requested_through_the_handoff(tmp_path):
    calls = []
    service = make(tmp_path, recommender=recommender_for(calls), ready_api=True)
    reply = service.submission.register_media({"path": video(tmp_path, "dl.mp4"), "url": "https://example.test/w",
                                               "title": "Downloaded"})
    wait_idle(service, reply["entry_id"])
    assert len(calls) == 1 and calls[0]["title"] == "Downloaded"


# ---- P05 -----------------------------------------------------------------------------------------------------
def test_the_template_preview_renders_unsaved_text_against_the_entry_and_reports_mistakes(tmp_path):
    service = make(tmp_path)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    call(service, "submission.update_source", entry_id=entry_id,
         fields={"title": "Orig", "uploader": "UP", "url": "https://example.test/w", "translated_title": "译名"})
    preview = call(service, "submission.preview_templates", entry_id=entry_id, title="【${name}】${TRtitle}",
                   description="来源 ${url} ${nope}",
                   tag_groups=[{"name": "组", "tags": ["${name}", "固定"]}])
    assert preview["uses_entry"] and preview["title"] == "【UP】译名" and preview["title_error"] == ""
    assert preview["description"].startswith("来源 https://example.test/w") and "nope" in preview["description_error"]
    assert preview["groups"] == [{"name": "组", "tags": ["UP", "固定"], "errors": []}]
    assert call(service, "submission.options")["templates"]["title"] != "【${name}】${TRtitle}"  # preview saves nothing
    sample = call(service, "submission.preview_templates", title="${title}", description="${desc}")
    assert not sample["uses_entry"] and sample["title"] and sample["description"]
    assert sample["variables"] == ["name", "handle", "title", "TRtitle", "url", "desc"]
    broken = call(service, "submission.preview_templates", title="${nope}", description="x")
    assert broken["title_error"]
    for bad in ({"title": 5}, {"title": "x" * 4001}, {"tag_groups": "x"}, {"entry_id": "missing"}):
        with pytest.raises(ProtocolError):
            call(service, "submission.preview_templates", **bad)


# ---- P06 -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("message,field", [
    ("请选择要上传的视频文件。", "video"), ("视频文件不存在：C:\\标签\\a.mp4", "video"), ("封面文件为空：x", "cover"),
    ("稿件标题不能为空。", "title"), ("稿件标题不能超过 80 个字符，当前为 90 个。", "title"),
    ("必须选择一个有效的投稿分区。", "category"), ("版权类型只能是 1（自制）或 2（转载）。", "copyright"),
    ("转载稿件必须填写转载来源。", "source"), ("至少需要一个标签。", "tags"),
    ("单个标签不能超过 20 个字符：简介", "tags"), ("稿件简介不能超过 2000 个字符（不含空白），当前为 2100 个。", "description"),
    ("字幕语言 zh 重复，后一条会覆盖前一条。", "subtitles"), ("字幕（zh）文件为空：x", "subtitles"),
    ("完全无关的问题", "other"),
])
def test_validation_messages_are_assigned_to_the_field_they_are_about(message, field):
    assert classify_issue(message) == field


def test_the_entry_validation_lists_issue_fields_in_form_order(tmp_path):
    service = make(tmp_path)
    entry_id = call(service, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    call(service, "submission.update", entry_id=entry_id, fields={"title": "", "tid": 0})
    validation = entry_of(service, entry_id)["validation"]
    order = [key for key, _words in ISSUE_FIELDS]
    fields = validation["issue_fields"]
    assert {"title", "category", "source", "tags"} <= set(fields)
    assert fields == sorted(fields, key=order.index)  # the order the form shows them in
    assert all(issue["field"] in order for issue in validation["issues"])
    assert [issue["message"] for issue in validation["issues"]] == validation["errors"]
    checked = call(service, "submission.validate", entry_id=entry_id, check_files=True)
    assert "issues" in checked and checked["issue_fields"]
