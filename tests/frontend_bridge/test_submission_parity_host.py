"""Host fields added for the WinUI submission page (plan W9, rows D-H1..D-H5).

Doubles only: a fake queue (no ``QThread``), a fake upload service and credential store, an in-memory draft store
and scripted recommendations. Nothing reaches bilibili, an LLM, a browser cookie store or a real credential.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gui.bili_upload_queue import UploadTask, UploadTaskState
from media_sink.models import ArchiveMeta, SubtitleTrack, UploadProgress, UploadResult, UploadResume, UploadSelection
from subforge_app.application.decisions import DecisionRegistry
from subforge_app.application.settings import MemorySettingsStore, ProductionSettingsService
from subforge_app.application.submission_domain import PHASE_LABELS, SubmissionDomain
from subforge_app.frontend_bridge.protocol import ProtocolError


class Signal:
    def connect(self, _slot):
        pass


class FakeQueue:
    task_added = task_updated = task_removed = task_completed = task_failed = Signal()

    def __init__(self, max_concurrent=1):
        self.items: list[UploadTask] = []
        self.submitted: list[dict] = []

    def tasks(self):
        return iter(list(self.items))

    def task(self, task_id):
        return next((t for t in self.items if t.task_id == task_id), None)

    def has_active(self):
        return any(not t.is_terminal for t in self.items)

    def submit(self, service, meta, selection, *, resume=None, account=None):
        task = UploadTask(f"task-{len(self.items) + 1}", meta, selection, service, resume=resume, account=account or "")
        self.items.append(task)
        self.submitted.append({"meta": meta, "selection": selection, "resume": resume})
        return task.task_id

    def cancel(self, _task_id):
        return False

    def remove(self, _task_id):
        return False


class FakeStore:
    directory = Path("C:/nowhere/bili")
    credential_path = directory / "credential.json"
    metadata_path = directory / "meta.json"

    def exists(self):
        return True

    def is_expired(self):
        return False

    def load_metadata(self):
        return {"dede_user_id": "42", "source": "test", "saved_at": "2026-10-26T00:00:00"}


class FakeService:
    def __init__(self):
        self.credential_store = FakeStore()

    def account_identity(self):
        return "uid=42|gen=1"


class MemoryDrafts:
    def load(self):
        return ()

    def load_detailed(self):
        return SimpleNamespace(drafts=(), degraded=False, backup_path="")


def make_domain():
    service = FakeService()
    decisions = DecisionRegistry()
    domain = SubmissionDomain(
        settings=ProductionSettingsService(MemorySettingsStore()), api_config=lambda: None, terms_loader=lambda preset: (None, None),
        decisions=decisions, accepts_tasks=lambda: True, service_factory=lambda settings: service,
        draft_store=MemoryDrafts(), queue_factory=FakeQueue,
        media_scanner=lambda video: SimpleNamespace(cover="", subtitles=(), video="", covers=(), videos=(),
                                                    cover_ambiguous=False, video_ambiguous=False))
    return domain, decisions


def method(domain, name, **payload):
    return domain.registration().methods[name](payload)


def confirm(domain, decisions, name, **payload):
    first = method(domain, name, **payload)
    assert first["status"] == "needs_decision"
    decision = first["decision"]
    decisions.respond({"decision_id": decision["decision_id"], "scope": decision["scope"], "option": "proceed"})
    return first, method(domain, name, decision_id=decision["decision_id"], **payload)


def video(tmp_path, name="clip.mp4"):
    path = tmp_path / name
    path.write_bytes(b"video-bytes")
    return str(path)


def ready_entry(domain, tmp_path, **fields):
    entry_id = method(domain, "submission.add_videos", paths=[video(tmp_path)])["entry_id"]
    base = {"title": "我的视频", "tags": ["标签"], "source": "https://example.test/v", "tid": 24}
    base.update(fields)
    method(domain, "submission.update", entry_id=entry_id, fields=base)
    return entry_id


def add_task(domain, tmp_path, state=UploadTaskState.FAILED, **changes):
    (tmp_path / "a.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\ntext\n", encoding="utf-8")
    meta = ArchiveMeta(title="失败稿件", tid=24, tags=("标签",), copyright=2, source="https://example.test/v", desc="简介")
    selection = UploadSelection(video_path=video(tmp_path, "failed.mp4"),
                                subtitles=(SubtitleTrack(path=str(tmp_path / "a.srt"), lan="zh-CN"),))
    task = UploadTask(f"t{len(domain.queue.items) + 1}", meta, selection, None, final_state=state)
    for key, value in changes.items():
        setattr(task, key, value)
    domain.queue.items.append(task)
    return task


# ---- D-H1 ----------------------------------------------------------------------------------------------------------------

def test_task_view_carries_progress_bytes_speed_eta_and_stage():
    domain, _ = make_domain()
    meta = ArchiveMeta(title="标题", tid=24, copyright=1)
    task = UploadTask("run-1", meta, UploadSelection(video_path="C:/secret-dir/clip.mp4"), None)
    task.started, task.worker = True, object()
    task.progress = UploadProgress("upload", 41.5, 1024, 4096, 512.0, 6.0, "clip.mp4")
    view = domain._task_view(task)
    assert (view["percent"], view["uploaded_bytes"], view["total_bytes"], view["speed_bps"], view["eta_seconds"]) == (
        41.5, 1024, 4096, 512.0, 6.0)
    assert view["filename"] == "clip.mp4" and view["video_name"] == "clip.mp4" and view["indeterminate"] is False
    assert view["phase"] == "upload" and view["phase_label"] == PHASE_LABELS["upload"]
    assert view["phase_index"] == list(PHASE_LABELS).index("upload") and view["phase_count"] == len(PHASE_LABELS)
    assert view["copyright"] == 1 and view["tid"] == 24 and view["tid_label"]
    assert view["archive_url"] == "" and view["can_cancel"] is True and view["can_edit"] is False
    assert "secret-dir" not in json.dumps(view, ensure_ascii=False)


def test_task_view_sanitizes_odd_numbers_and_marks_unknown_progress_indeterminate():
    domain, _ = make_domain()
    task = UploadTask("run-2", ArchiveMeta(title="t", tid=24), UploadSelection(video_path="C:/v/clip.mp4"), None)
    task.started, task.worker = True, object()
    task.progress = UploadProgress("merge", None, -5, float("inf"), float("nan"), True)
    view = domain._task_view(task)
    assert view["percent"] is None and view["indeterminate"] is True
    assert view["uploaded_bytes"] is None and view["total_bytes"] is None
    assert view["speed_bps"] is None and view["eta_seconds"] is None
    json.dumps(view, allow_nan=False)  # a view must be strict JSON
    queued = domain._task_view(UploadTask("q-1", ArchiveMeta(title="t", tid=24), UploadSelection(video_path="C:/v/x.mp4"), None))
    assert queued["state"] == "queued" and queued["indeterminate"] is False and queued["phase_index"] is None


def test_completed_task_gets_a_host_built_https_archive_url_and_failed_unknown_one_a_suspected_url(tmp_path):
    domain, _ = make_domain()
    done = add_task(domain, tmp_path, UploadTaskState.COMPLETED, result=UploadResult("BV1xx", 1, True))
    unknown = add_task(domain, tmp_path, published_hint="结果未知，请到创作中心核对。", published_bvid="BV1/ev il")
    ordinary = add_task(domain, tmp_path)
    views = {v["task_id"]: v for v in domain.state()["tasks"]}
    assert views[done.task_id]["archive_url"] == "https://www.bilibili.com/video/BV1xx"
    assert views[unknown.task_id]["archive_url"] == ""
    assert views[unknown.task_id]["suspected_archive_url"] == "https://www.bilibili.com/video/BV1%2Fev%20il"
    assert views[unknown.task_id]["state_label"] == "待核对" and views[ordinary.task_id]["suspected_archive_url"] == ""
    assert views[ordinary.task_id]["can_edit"] is True and views[done.task_id]["can_edit"] is False


# ---- D-H4 ----------------------------------------------------------------------------------------------------------------

def test_category_rows_carry_parent_and_child_names():
    domain, _ = make_domain()
    rows = domain.options()["categories"]
    assert rows
    for row in rows:
        assert {"tid", "name", "label", "parent_tid", "parent_name", "child_name"} <= set(row)
        assert isinstance(row["parent_tid"], int) and row["parent_name"]
        expected = f"{row['parent_name']} / {row['child_name']}" if row["child_name"] else row["parent_name"]
        assert row["label"] == expected
    child = next(r for r in rows if r["child_name"])
    assert child["name"] == child["child_name"] and child["parent_tid"] != child["tid"]


# ---- D-H3 ----------------------------------------------------------------------------------------------------------------

def test_submit_decision_has_structured_facts_and_a_proceed_label(tmp_path):
    domain, decisions = make_domain()
    entry_id = ready_entry(domain, tmp_path)
    first = method(domain, "submission.submit", entry_id=entry_id)
    assert first["status"] == "needs_decision" and first["kind"] == "submit"
    assert first["labels"] == {"proceed": "确认投稿"} and first["warnings"]
    facts = {f["label"]: f["value"] for f in first["facts"]}
    assert facts["账号"] == "UID 42" and facts["稿件标题"] == "我的视频" and facts["视频"] == "clip.mp4"
    assert facts["类型"] == "转载" and facts["转载来源"] == "https://example.test/v"
    assert facts["字幕"] == "不附带字幕（0 条）" and facts["封面"] == "未设置" and facts["分区"]
    assert str(tmp_path) not in json.dumps(first["facts"], ensure_ascii=False)  # file names only
    assert "42" in first["message"] and "我的视频" in first["message"]
    decision = first["decision"]
    decisions.respond({"decision_id": decision["decision_id"], "scope": decision["scope"], "option": "proceed"})
    queued = method(domain, "submission.submit", entry_id=entry_id, decision_id=decision["decision_id"])
    assert queued["status"] == "queued" and len(domain.queue.submitted) == 1
    with pytest.raises(ProtocolError):  # one use only
        method(domain, "submission.submit", entry_id=entry_id, decision_id=decision["decision_id"])


def test_real_submission_still_needs_a_decision_even_for_a_loaded_task(tmp_path):
    domain, _ = make_domain()
    task = add_task(domain, tmp_path)
    entry_id = method(domain, "submission.task_to_entry", task_id=task.task_id)["entry_id"]
    with pytest.raises(ProtocolError) as error:
        method(domain, "submission.submit", entry_id=entry_id, decision_id="not-granted")
    assert error.value.code == "decision_required" and not domain.queue.submitted


# ---- D-H2 ----------------------------------------------------------------------------------------------------------------

def test_task_to_entry_is_registered_as_a_side_effect_command():
    domain, _ = make_domain()
    registration = domain.registration()
    assert "submission.task_to_entry" in registration.methods
    assert "submission.task_to_entry" in registration.side_effect_methods


def test_task_to_entry_loads_a_failed_task_into_the_form_without_queueing(tmp_path):
    domain, _ = make_domain()
    resume = UploadResume()
    task = add_task(domain, tmp_path, failed_resume=resume)
    reply = method(domain, "submission.task_to_entry", task_id=task.task_id)
    assert reply["already_open"] is False and reply["resume"] == {
        "from_task_id": task.task_id, "has_resume": True, "published_hint": ""}
    detail = method(domain, "submission.entry", entry_id=reply["entry_id"])
    assert detail["meta"]["title"] == "失败稿件" and detail["meta"]["desc"] == "简介" and detail["meta"]["tid"] == 24
    assert detail["video_name"] == "failed.mp4" and detail["subtitles"][0]["lan"] == "zh-CN"
    assert detail["follow"] == {"title": False, "desc": False} and detail["resume"]["has_resume"] is True
    assert not domain.queue.submitted and len(domain.queue.items) == 1  # the task stays; nothing new is queued
    again = method(domain, "submission.task_to_entry", task_id=task.task_id)
    assert again["already_open"] is True and again["entry_id"] == reply["entry_id"]
    assert len(domain.state()["entries"]) == 1
    assert domain.state()["active_entry_id"] == reply["entry_id"]


def test_loaded_entry_resubmits_with_the_uploaded_parts_after_the_user_edits_it(tmp_path):
    domain, decisions = make_domain()
    resume = UploadResume()
    task = add_task(domain, tmp_path, failed_resume=resume)
    entry_id = method(domain, "submission.task_to_entry", task_id=task.task_id)["entry_id"]
    method(domain, "submission.update", entry_id=entry_id, fields={"desc": "改短后的简介"})
    first, queued = confirm(domain, decisions, "submission.submit", entry_id=entry_id)
    assert "无需重传" in first["message"] and first["labels"]["proceed"] == "确认投稿"
    assert queued["status"] == "queued"
    sent = domain.queue.submitted[0]
    assert sent["resume"] is resume and sent["meta"].desc == "改短后的简介"
    detail = method(domain, "submission.entry", entry_id=entry_id)
    assert detail["resume"] == {"from_task_id": "", "has_resume": False, "published_hint": ""}  # consumed


def test_loaded_task_with_unknown_result_needs_the_stronger_confirmation(tmp_path):
    domain, decisions = make_domain()
    hint = "上次投稿结果未知，请先到创作中心核对稿件是否已经发布。"
    task = add_task(domain, tmp_path, published_hint=hint)
    entry_id = method(domain, "submission.task_to_entry", task_id=task.task_id)["entry_id"]
    first, queued = confirm(domain, decisions, "submission.submit", entry_id=entry_id)
    assert first["labels"] == {"proceed": "我已确认不存在，仍要投稿"}
    assert hint in first["warnings"] and hint in first["message"] and queued["status"] == "queued"
    # the old resubmit path gives the same label
    _, again = confirm(domain, decisions, "submission.resubmit", task_id=task.task_id)
    assert again["status"] == "queued"
    reply = method(domain, "submission.resubmit", task_id=task.task_id)
    assert reply["labels"] == {"proceed": "我已确认不存在，仍要投稿"}


@pytest.mark.parametrize("state", [UploadTaskState.COMPLETED, UploadTaskState.QUEUED])
def test_task_to_entry_only_accepts_failed_or_cancelled_tasks(tmp_path, state):
    domain, _ = make_domain()
    task = add_task(domain, tmp_path, state, final_state=None if state is UploadTaskState.QUEUED else state)
    with pytest.raises(ProtocolError) as error:
        method(domain, "submission.task_to_entry", task_id=task.task_id)
    assert error.value.code == "invalid_task_state"
    with pytest.raises(ProtocolError) as missing:
        method(domain, "submission.task_to_entry", task_id="nope")
    assert missing.value.code == "task_not_found"
    assert method(domain, "submission.state")["entries"] == []


# ---- D-H5 ----------------------------------------------------------------------------------------------------------------

def request_result(domain, entry_id, kinds, result=None, error=None):
    """Feed a finished recommendation request through the same path the worker thread uses."""
    entry = domain._entries[entry_id]
    entry.recommending = True
    entry.rec_token += 1
    groups = ()
    domain._events.put(("rec", entry_id, entry.rec_token, entry.revision, list(kinds), groups, result, error, False))
    domain.tick()
    return method(domain, "submission.entry", entry_id=entry_id)


def test_recommendation_states_ok_empty_failed(tmp_path):
    domain, _ = make_domain()
    entry_id = ready_entry(domain, tmp_path)
    valid_tid = domain.options()["categories"][0]["tid"]
    ok = request_result(domain, entry_id, ["category", "tags"],
                        SimpleNamespace(tid=valid_tid, group_ids=(), tags=("甲", "乙"), translated_title=""))
    assert ok["suggestion"]["state"] == "ok" and ok["suggestion"]["error"] == ""
    assert ok["suggestion"]["kinds"] == ["category", "tags"]
    assert [e for e in method(domain, "submission.state")["entries"] if e["entry_id"] == entry_id][0]["has_suggestion"]
    empty = request_result(domain, entry_id, ["category", "tags"],
                           SimpleNamespace(tid=999999, group_ids=(), tags=(), translated_title=""))
    assert empty["suggestion"]["state"] == "empty" and empty["suggestion"]["kinds"] == []
    assert empty["suggestion"]["requested_kinds"] == ["category", "tags"]
    failed = request_result(domain, entry_id, ["tags"], error=RuntimeError("api-key sk-abcdef1234567890 rejected"))
    assert failed["suggestion"]["state"] == "failed" and failed["suggestion"]["kinds"] == []
    assert failed["suggestion"]["error"] and "sk-abcdef1234567890" not in failed["suggestion"]["error"]
    state_entry = [e for e in method(domain, "submission.state")["entries"] if e["entry_id"] == entry_id][0]
    assert state_entry["has_suggestion"] is False  # a failed or empty result is not "a suggestion to adopt"
    with pytest.raises(ProtocolError):
        method(domain, "submission.adopt", entry_id=entry_id, kind="tags")
    cleared = method(domain, "submission.dismiss_suggestion", entry_id=entry_id)
    assert cleared["suggestion"] is None


def test_dismissing_a_request_in_flight_leaves_a_cancelled_state_and_drops_the_late_result(tmp_path):
    domain, _ = make_domain()
    entry_id = ready_entry(domain, tmp_path)
    entry = domain._entries[entry_id]
    entry.recommending = True
    entry.rec_token += 1
    stale = ("rec", entry_id, entry.rec_token, entry.revision, ["tags"], (), SimpleNamespace(tags=("x",), group_ids=()), None, False)
    detail = method(domain, "submission.dismiss_suggestion", entry_id=entry_id)
    assert detail["recommending"] is False and detail["suggestion"]["state"] == "cancelled"
    domain._events.put(stale)
    domain.tick()
    assert method(domain, "submission.entry", entry_id=entry_id)["suggestion"]["state"] == "cancelled"
    assert method(domain, "submission.dismiss_suggestion", entry_id=entry_id)["suggestion"] is None


def test_adopt_accepts_a_subset_of_tags_and_an_alternative_category(tmp_path):
    domain, _ = make_domain()
    entry_id = ready_entry(domain, tmp_path)
    rows = domain.options()["categories"]
    first, second = rows[0]["tid"], rows[1]["tid"]
    request_result(domain, entry_id, ["category", "tags"],
                   SimpleNamespace(tid=first, group_ids=(), tags=("甲", "乙", "丙"), translated_title=""))
    for bad in ({"tags": ["丁"]}, {"tags": []}, {"tags": "甲"}, {"tags": [1]}):
        with pytest.raises(ProtocolError):
            method(domain, "submission.adopt", entry_id=entry_id, kind="tags", **bad)
    with pytest.raises(ProtocolError):
        method(domain, "submission.adopt", entry_id=entry_id, kind="category", tags=["甲"])
    with pytest.raises(ProtocolError):
        method(domain, "submission.adopt", entry_id=entry_id, kind="tags", tid=second)
    for bad_tid in (987654, "24", True):
        with pytest.raises(ProtocolError):
            method(domain, "submission.adopt", entry_id=entry_id, kind="category", tid=bad_tid)
    tagged = method(domain, "submission.adopt", entry_id=entry_id, kind="tags", tags=[" 乙 ", "甲"])
    assert tagged["meta"]["tags"] == ["标签", "乙", "甲"] and tagged["suggestion"]["kinds"] == ["category"]
    assert "丙" not in tagged["meta"]["tags"]
    with pytest.raises(ProtocolError):  # already adopted
        method(domain, "submission.adopt", entry_id=entry_id, kind="tags")
    chosen = method(domain, "submission.adopt", entry_id=entry_id, kind="category", tid=second)
    assert chosen["meta"]["tid"] == second and chosen["suggestion"] is None


def test_adopt_without_arguments_still_applies_the_whole_suggestion(tmp_path):
    domain, _ = make_domain()
    entry_id = ready_entry(domain, tmp_path)
    tid = domain.options()["categories"][2]["tid"]
    request_result(domain, entry_id, ["category", "tags"],
                   SimpleNamespace(tid=tid, group_ids=(), tags=("甲", "乙"), translated_title=""))
    method(domain, "submission.adopt", entry_id=entry_id, kind="tags")
    detail = method(domain, "submission.adopt", entry_id=entry_id, kind="category")
    assert detail["meta"]["tid"] == tid and detail["meta"]["tags"] == ["标签", "甲", "乙"]
    assert detail["suggestion"] is None
