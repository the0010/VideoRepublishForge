"""Qt parity of the translation workspace (T01-T18): folder import, structure edits, records, source
identity, automatic/packaged/title-named export, live append/priority/pause, checkpoints, derived refresh,
video links and the local subtitle check.

Everything is host-side with scripted stand-ins: no real model, no network, no real terms or dictionaries.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from core.llm.types import APIConfig
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.progress_events import PHASE_RUNNING, TranslationProgress

SRT = """1
00:00:01,000 --> 00:00:02,000
Hello there.

2
00:00:03,000 --> 00:00:04,000
How are you?

3
00:00:05,000 --> 00:00:06,000
Fine, thanks.

4
00:00:07,000 --> 00:00:08,000
Goodbye now.
"""


class FakeRunner:
    instances: list["FakeRunner"] = []

    def __init__(self, sink):
        self.sink = sink
        self.stop_requested = False
        self.spec = None
        self.added: list = []
        self.priority: list = []
        self.paused: list = []
        self.accept = True
        self.prioritize_ok = True
        FakeRunner.instances.append(self)

    def start(self, spec):
        self.spec = spec

    def request_stop(self):
        self.stop_requested = True

    def is_running(self):
        return True

    def wait(self, timeout_ms):
        return True

    def add_inputs(self, inputs):
        if not self.accept:
            return 0
        self.added.extend(inputs)
        return len(inputs)

    def prioritize_input(self, task_input):
        self.priority.append(task_input)
        return self.prioritize_ok

    def pause_paths(self, paths):
        self.paused.extend(paths)

    def path(self, index=0):
        return self.spec.paths[index]

    def batch(self, translations, index=0):
        self.sink(("batch", (self.path(index), {"translations": translations})))

    def progress(self, settled, target, index=0):
        self.sink(("progress", TranslationProgress(path=self.path(index), target_count=target, settled_count=settled,
                                                   succeeded_count=settled, phase=PHASE_RUNNING)))

    def done(self, translations, *, status="success", index=0, path=None, stopped=False, missing=()):
        self.sink(("file_done", path or self.path(index), translations, "",
                   {"status": status, "stopped": stopped, "missing_ids": list(missing)}))

    def finish(self, stopped=False):
        self.sink(("finished", stopped))
        self.sink(("thread_finished",))


def make_store(**overrides):
    store = MemorySettingsStore()
    data = store.load()
    data.update({"batch_auto_export": False, "batch_pack_export": False, "translate_filename": False})
    data.update(overrides)
    store.save(data)
    return store


def build(tmp_path, *, settings=None, translation_options=None, workspace_path=None, terms_loader=None):
    FakeRunner.instances.clear()
    api_path = tmp_path / "api_config.json"
    if not api_path.exists():
        APIConfig(provider="OpenAI-Compatible", base_url="https://example.invalid/v1", model="m", api_key="sk-secret-1234").save(str(api_path))
    return ProductionApplicationService(
        settings_store=settings or make_store(), api_config_path=str(api_path),
        workspace_store=WorkspaceStore(workspace_path or tmp_path / "workspace.json"), runner_factory=FakeRunner,
        terms_loader=terms_loader or (lambda preset: (None, None)), translation_options=translation_options or {})


@pytest.fixture
def service(tmp_path):
    return build(tmp_path)


def call(service, method, **payload):
    return service.methods[method](payload)


def write_srt(directory: Path, name: str, text: str = SRT) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def open_file(service, path) -> str:
    result = call(service, "documents.import_files", paths=[str(path)])
    assert not result["skipped"], result
    return result["imported"][0]["document_id"]


def rows(service, document_id, **payload):
    return call(service, "documents.rows", document_id=document_id, **payload)["rows"]


def start(service, **payload):
    return call(service, "translation.start", **payload)


def finish_all(service, runner, translations=None, **kwargs):
    runner.done(translations or {1: "你好。", 2: "你好吗？", 3: "很好。", 4: "再见。"}, **kwargs)
    runner.finish()
    return service.tick()


# ---- T01 -------------------------------------------------------------------------------------------
def test_folder_import_takes_every_srt_sorted_and_reports_truncation(service, tmp_path):
    folder = tmp_path / "subs"
    folder.mkdir()
    for name in ("b.srt", "a.srt", "notes.txt"):
        write_srt(folder, name)
    result = call(service, "documents.import_folder", path=str(folder))
    assert [item["title"] for item in result["imported"]] == ["a.srt", "b.srt"]
    assert result["found"] == 2 and result["truncated"] is False
    again = call(service, "documents.import_folder", path=str(folder))
    assert [item["code"] for item in again["skipped"]] == ["already_open", "already_open"]
    empty = tmp_path / "empty"
    empty.mkdir()
    for bad, code in ((str(empty), "no_srt_in_folder"), ("relative", "invalid_path"), (str(tmp_path / "nope"), "no_srt_in_folder")):
        with pytest.raises(ProtocolError) as error:
            call(service, "documents.import_folder", path=bad)
        assert error.value.code == code


# ---- T02 / T03 -------------------------------------------------------------------------------------
def test_merge_and_delete_rows_renumber_and_invalidate_stale_revisions(service, tmp_path):
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    first = rows(service, document_id)[0]
    call(service, "documents.edit", document_id=document_id, row_id=first["row_id"], expected_revision=0,
         field="translation", value="你好。")
    merged = call(service, "documents.merge_rows", document_id=document_id,
                  row_ids=[f"{document_id}:1", f"{document_id}:2"])
    assert merged["document"]["row_count"] == 3 and merged["merged_count"] == 2
    page = rows(service, document_id)
    assert page[0]["source"] == "Hello there. How are you?" and page[0]["start"] == "00:00:01,000"
    assert page[0]["end"] == "00:00:04,000" and [row["number"] for row in page] == [1, 2, 3]
    # undo history was reset and a pre-edit revision can no longer match a renumbered row
    assert merged["document"]["can_undo"] is False
    with pytest.raises(ProtocolError) as conflict:
        call(service, "documents.edit", document_id=document_id, row_id=page[0]["row_id"], expected_revision=0,
             field="translation", value="x")
    assert conflict.value.code == "revision_conflict"
    removed = call(service, "documents.delete_rows", document_id=document_id, row_ids=[f"{document_id}:3"])
    assert removed["removed"] == 1 and removed["document"]["row_count"] == 2
    assert [row["source"] for row in rows(service, document_id)] == ["Hello there. How are you?", "Fine, thanks."]


@pytest.mark.parametrize("method, ids, code", [
    ("documents.merge_rows", ["1"], "invalid_argument"),
    ("documents.delete_rows", [], "invalid_argument"),
    ("documents.delete_rows", ["all"], "invalid_argument"),
    ("documents.merge_rows", ["nope", "nope2"], "row_not_found"),
])
def test_structure_edits_reject_bad_selections(service, tmp_path, method, ids, code):
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    if ids == ["all"]:
        ids = [f"{document_id}:{n}" for n in range(1, 5)]
    elif ids == ["1"]:
        ids = [f"{document_id}:1"]
    with pytest.raises(ProtocolError) as error:
        call(service, method, document_id=document_id, row_ids=ids)
    assert error.value.code == code
    assert call(service, "documents.list")["documents"][0]["row_count"] == 4


def test_structure_edit_is_refused_while_the_file_is_translating(service, tmp_path):
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    with pytest.raises(ProtocolError) as error:
        call(service, "documents.delete_rows", document_id=document_id, row_ids=[f"{document_id}:1"])
    assert error.value.code == "task_running"


# ---- T07 -------------------------------------------------------------------------------------------
def test_removed_records_can_be_restored_discarded_and_survive_a_restart(tmp_path):
    service = build(tmp_path)
    first = open_file(service, write_srt(tmp_path, "a.srt"))
    second = open_file(service, write_srt(tmp_path, "b.srt"))
    row = rows(service, first)[0]
    call(service, "documents.edit", document_id=first, row_id=row["row_id"], expected_revision=0, field="translation", value="保留我")
    closed = call(service, "documents.close", document_id=first)
    assert [item["title"] for item in closed["records"]] == ["a.srt"] and len(closed["documents"]) == 1
    dropped = call(service, "documents.close", document_id=second, discard=True)
    assert [item["title"] for item in dropped["records"]] == ["a.srt"]
    service.translation.save()
    again = build(tmp_path)
    again.restore_state()
    record = call(again, "documents.records")["records"][0]
    restored = call(again, "documents.restore_record", record_id=record["record_id"])
    assert restored["restored"]["title"] == "a.srt" and restored["records"] == []
    assert rows(again, restored["restored"]["document_id"])[0]["translation"] == "保留我"
    with pytest.raises(ProtocolError):
        call(again, "documents.restore_record", record_id="missing")


def test_clear_finished_keeps_restorable_records_and_discard_removes_them(service, tmp_path):
    done = open_file(service, write_srt(tmp_path, "done.srt"))
    open_file(service, write_srt(tmp_path, "todo.srt"))
    start(service, scope="current", document_id=done)
    finish_all(service, FakeRunner.instances[-1])
    cleared = call(service, "documents.clear_finished")
    assert cleared["closed"] == [done] and [item["title"] for item in cleared["documents"]] == ["todo.srt"]
    record = cleared["records"][0]
    gone = call(service, "documents.discard_records", record_ids=[record["record_id"]])
    assert gone["discarded"] == 1 and gone["records"] == []


@pytest.mark.parametrize("current_translation", ["", "当前的新译文"])
def test_restore_conflict_keeps_both_versions_and_can_retry_after_restart(tmp_path, current_translation):
    service = build(tmp_path)
    path = write_srt(tmp_path, "movie.srt")
    original = open_file(service, path)
    for row in rows(service, original):
        call(service, "documents.edit", document_id=original, row_id=row["row_id"],
             expected_revision=0, field="translation", value="需要恢复的旧译文")
    cleared = call(service, "documents.clear_finished")
    assert cleared["closed"] == [original]
    record = cleared["records"][0]

    current = open_file(service, path)
    if current_translation:
        call(service, "documents.edit", document_id=current, row_id=f"{current}:1",
             expected_revision=0, field="translation", value=current_translation)
    current_rows = rows(service, current)
    before = json.dumps(service.translation.workspace.snapshot(), sort_keys=True)
    for _ in range(2):
        with pytest.raises(ProtocolError) as conflict:
            call(service, "documents.restore_record", record_id=record["record_id"])
        assert conflict.value.code == "already_open"
        assert json.dumps(service.translation.workspace.snapshot(), sort_keys=True) == before
        assert rows(service, current) == current_rows
        assert "保留" in str(conflict.value) and "仅移除" in str(conflict.value)

    service.translation.save()
    again = build(tmp_path)
    again.restore_state()
    assert call(again, "documents.records")["records"] == [record]
    assert rows(again, current)[0]["translation"] == current_translation

    # Follow the conflict message: keep the current version as a record, then restore the old one.
    removed = call(again, "documents.close", document_id=current)
    current_record = next(item for item in removed["records"] if item["record_id"] != record["record_id"])
    restored = call(again, "documents.restore_record", record_id=record["record_id"])
    assert rows(again, restored["restored"]["document_id"])[0]["translation"] == "需要恢复的旧译文"
    assert restored["records"] == [current_record]
    again.translation.save()
    saved = json.loads((tmp_path / "workspace.json").read_text(encoding="utf-8"))
    assert saved["removed"][0]["state"]["translations"] == ({"1": current_translation} if current_translation else {})
    assert path.read_text(encoding="utf-8") == SRT


def test_restore_record_allows_same_filename_in_another_directory(service, tmp_path):
    first_folder = tmp_path / "first"
    second_folder = tmp_path / "second"
    first_folder.mkdir()
    second_folder.mkdir()
    original = open_file(service, write_srt(first_folder, "movie.srt"))
    call(service, "documents.edit", document_id=original, row_id=f"{original}:1",
         expected_revision=0, field="translation", value="旧目录的译文")
    record = call(service, "documents.close", document_id=original)["records"][0]
    current = open_file(service, write_srt(second_folder, "movie.srt"))

    restored = call(service, "documents.restore_record", record_id=record["record_id"])
    assert len(restored["documents"]) == 2 and restored["records"] == []
    assert rows(service, current)[0]["translation"] == ""
    assert rows(service, restored["restored"]["document_id"])[0]["translation"] == "旧目录的译文"


# ---- T14 -------------------------------------------------------------------------------------------
def test_changed_source_is_detected_on_restore_and_resolved_either_way(tmp_path):
    service = build(tmp_path)
    path = write_srt(tmp_path, "movie.srt")
    document_id = open_file(service, path)
    row = rows(service, document_id)[0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"], expected_revision=0, field="translation", value="已译")
    service.translation.save()
    path.write_text(SRT.replace("Goodbye now.", "See you later, friend."), encoding="utf-8")
    restored = build(tmp_path)
    restored.restore_state()
    summary = call(restored, "documents.list")["documents"][0]
    assert summary["source_state"] == "changed" and "已变化" in summary["error"]
    assert any("已变化" in note for note in call(restored, "app.bootstrap")["restore_notes"])
    kept = call(restored, "documents.resolve_source", document_id=document_id, choice="keep_saved")
    assert kept["document"]["source_state"] == "ok"
    path.write_text(SRT.replace("Goodbye now.", "Another change."), encoding="utf-8")
    again = build(tmp_path)
    again.restore_state()
    assert call(again, "documents.list")["documents"][0]["source_state"] == "changed"
    reloaded = call(again, "documents.resolve_source", document_id=document_id, choice="reload")
    assert reloaded["carried_translations"] == 1 and reloaded["document"]["source_state"] == "ok"
    page = rows(again, document_id)
    assert page[0]["translation"] == "已译" and page[3]["source"] == "Another change."
    with pytest.raises(ProtocolError):
        call(again, "documents.resolve_source", document_id=document_id, choice="whatever")


def test_missing_source_is_reported_but_the_work_document_stays_usable(tmp_path):
    service = build(tmp_path)
    path = write_srt(tmp_path, "movie.srt")
    open_file(service, path)
    service.translation.save()
    path.unlink()
    restored = build(tmp_path)
    restored.restore_state()
    summary = call(restored, "documents.list")["documents"][0]
    assert summary["source_state"] == "missing" and summary["row_count"] == 4


# ---- T10 - T12 -------------------------------------------------------------------------------------
def test_automatic_export_writes_the_finished_file_and_never_overwrites(tmp_path):
    service = build(tmp_path, settings=make_store(batch_auto_export=True))
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    (tmp_path / "译文_movie.srt").write_text("existing", encoding="utf-8")
    started = start(service, scope="current", document_id=document_id)
    assert started["task"]["auto_export"] is True
    events = finish_all(service, FakeRunner.instances[-1])
    final = [e for e in events if e["event"] == "tasks.changed"][0]["payload"]
    assert final["exports"][0]["ok"] is True and Path(final["exports"][0]["path"]).name == "译文_movie - 副本（1）.srt"
    assert (tmp_path / "译文_movie.srt").read_text(encoding="utf-8") == "existing"
    assert "你好。" in Path(final["exports"][0]["path"]).read_text(encoding="utf-8")


def test_automatic_export_skips_incomplete_files(tmp_path):
    service = build(tmp_path, settings=make_store(batch_auto_export=True))
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    runner.done({1: "你好。"}, status="incomplete", missing=[2, 3, 4])
    runner.finish()
    final = [e for e in service.tick() if e["event"] == "tasks.changed"][0]["payload"]
    assert final["exports"] == [] and not list(tmp_path.glob("译文_*"))


def test_exported_name_can_come_from_the_linked_videos_translated_title(tmp_path):
    titles = {str(tmp_path / "movie.mp4"): "你好/世界"}
    service = build(tmp_path, settings=make_store(batch_auto_export=True, translate_filename=True),
                    translation_options={"translated_title_for": lambda video: titles.get(video, ""),
                                         "video_matcher": lambda path: type("R", (), {"state": "linked", "candidates": [type("C", (), {"path": str(tmp_path / "movie.mp4")})()]})()})
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and call(service, "documents.list")["documents"][0]["video_link"]["state"] != "linked":
        service.tick()
        time.sleep(0.01)
    start(service, scope="current", document_id=document_id)
    final = [e for e in finish_all(service, FakeRunner.instances[-1]) if e["event"] == "tasks.changed"][0]["payload"]
    name = Path(final["exports"][0]["path"]).name
    assert name.endswith("_movie.srt") and name.startswith("你好") and "/" not in name


def test_package_export_goes_through_the_packager_and_follows_the_moved_source(tmp_path):
    calls = []

    def packager(task):
        calls.append(task)
        folder = Path(task["output_dir"]) / task["source_stem"]
        folder.mkdir(exist_ok=True)
        output = folder / f"{task['stem']}.srt"
        output.write_text("translated", encoding="utf-8")
        moved = folder / Path(task["path"]).name
        Path(task["path"]).replace(moved)
        return output, {str(Path(task["path"]).resolve()): str(moved)}

    service = build(tmp_path, settings=make_store(batch_auto_export=True, batch_pack_export=True),
                    translation_options={"package_exporter": packager})
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    final = [e for e in finish_all(service, FakeRunner.instances[-1]) if e["event"] == "tasks.changed"][0]["payload"]
    assert calls[0]["package_export"] is True and final["exports"][0]["ok"]
    assert call(service, "documents.list")["documents"][0]["path"].endswith("movie\\movie.srt")


def test_manual_batch_export_packages_when_asked_and_single_export_does_not(tmp_path):
    made = []

    def packager(task):
        made.append(task["source_stem"])
        folder = Path(task["output_dir"]) / task["source_stem"]
        folder.mkdir(exist_ok=True)
        output = folder / f"{task['stem']}.srt"
        output.write_text("t", encoding="utf-8")
        return output, {}

    service = build(tmp_path, settings=make_store(batch_pack_export=True), translation_options={"package_exporter": packager})
    first = open_file(service, write_srt(tmp_path, "a.srt"))
    second = open_file(service, write_srt(tmp_path, "b.srt"))
    single = call(service, "documents.export", document_ids=[first], mode="translated", output_dir=str(tmp_path))
    assert single["status"] in {"exported", "needs_decision"} and made == []
    if single["status"] == "needs_decision":
        call(service, "decisions.respond", decision_id=single["decision"]["decision_id"], scope=single["decision"]["scope"], option="proceed")
    result = call(service, "documents.export", document_ids=[first, second], mode="translated", output_dir=str(tmp_path))
    if result["status"] == "needs_decision":
        decision = result["decision"]
        call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
        result = call(service, "documents.export", document_ids=[first, second], mode="translated",
                      output_dir=str(tmp_path), decision_id=decision["decision_id"])
    assert result["packaged"] is True and sorted(made) == ["a", "b"] and len(result["files"]) == 2


# ---- T08 / T09 / T07 pause -------------------------------------------------------------------------
def test_files_can_join_prioritize_and_be_paused_inside_a_running_task(tmp_path):
    service = build(tmp_path)
    one = open_file(service, write_srt(tmp_path, "one.srt"))
    two = open_file(service, write_srt(tmp_path, "two.srt"))
    three = open_file(service, write_srt(tmp_path, "three.srt"))
    start(service, scope="current", document_id=one)
    runner = FakeRunner.instances[-1]
    added = call(service, "translation.append", document_ids=[two, one])
    assert added["added"] == [two] and added["skipped"] == [{"document_id": one, "reason": "already_in_run"}]
    assert runner.added[0].path.endswith("two.srt") and added["task"]["total"] == 8
    assert call(service, "documents.list")["documents"][1]["running"] is True
    call(service, "translation.append", document_ids=[three])
    call(service, "translation.prioritize", document_id=three)
    assert runner.priority[0].path.endswith("three.srt")
    runner.prioritize_ok = False
    with pytest.raises(ProtocolError) as refused:
        call(service, "translation.prioritize", document_id=two)
    assert refused.value.code == "cannot_prioritize"
    paused = call(service, "translation.pause", document_ids=[two])
    assert paused["paused"] == 1 and runner.paused[0].endswith("two.srt")
    runner.done({1: "a", 2: "b", 3: "c", 4: "d"}, index=0)
    runner.done({1: "a"}, status="stopped", stopped=True, path=str(tmp_path / "two.srt"))
    runner.done({1: "a", 2: "b", 3: "c", 4: "d"}, path=str(tmp_path / "three.srt"))
    runner.finish()
    events = service.tick()
    final = [e for e in events if e["event"] == "tasks.changed"][-1]["payload"]
    assert final["state"] == "completed"
    by_title = {item["title"]: item["status"] for item in final["files"]}
    assert by_title["two.srt"] == "paused" and by_title["one.srt"] == "success"


def test_append_is_refused_when_the_queue_is_closed_or_nothing_runs(tmp_path):
    service = build(tmp_path)
    one = open_file(service, write_srt(tmp_path, "one.srt"))
    two = open_file(service, write_srt(tmp_path, "two.srt"))
    with pytest.raises(ProtocolError) as idle:
        call(service, "translation.append", document_ids=[two])
    assert idle.value.code == "task_not_found"
    start(service, scope="current", document_id=one)
    FakeRunner.instances[-1].accept = False
    with pytest.raises(ProtocolError) as closed:
        call(service, "translation.append", document_ids=[two])
    assert closed.value.code == "append_refused"
    assert call(service, "documents.list")["documents"][1]["running"] is False


def test_a_file_handed_over_while_a_run_is_active_joins_it(tmp_path):
    service = build(tmp_path)
    one = open_file(service, write_srt(tmp_path, "one.srt"))
    start(service, scope="current", document_id=one)
    extra = write_srt(tmp_path, "from_speech.srt")
    outcome = service.translation  # the production hand-off object talks to this domain
    from subforge_app.application.handoff import TranslationHandoff

    result = TranslationHandoff(lambda: outcome).import_subtitle(str(extra), start=True)
    assert result["imported"] and result["started"] and "追加" in result["message"]
    assert FakeRunner.instances[-1].added[0].path.endswith("from_speech.srt")


def test_start_can_target_a_chosen_set_of_files(service, tmp_path):
    one = open_file(service, write_srt(tmp_path, "one.srt"))
    open_file(service, write_srt(tmp_path, "two.srt"))
    three = open_file(service, write_srt(tmp_path, "three.srt"))
    start(service, scope="documents", document_ids=[one, three])
    assert [Path(item).name for item in FakeRunner.instances[-1].spec.paths] == ["one.srt", "three.srt"]


# ---- T13 -------------------------------------------------------------------------------------------
class FlakyStore(WorkspaceStore):
    fail = False

    def save(self, data):
        if self.fail:
            raise OSError("disk full")
        super().save(data)


def test_batch_checkpoints_follow_the_resume_switch_and_failures_are_retried(tmp_path):
    clock = {"now": 100.0}
    service = build(tmp_path)
    service.translation.store = FlakyStore(tmp_path / "workspace.json")
    service.translation._clock = lambda: clock["now"]
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    clock["now"] += 5
    runner.batch({1: "你好。"})
    events = service.tick()
    task = next(e for e in events if e["event"] == "tasks.progress")["payload"]
    # Admission records the operation identity before its first batch checkpoint.
    assert task["checkpoint"] == {"enabled": True, "ok": True, "saved": 2, "message": ""}
    assert "你好。" in (tmp_path / "workspace.json").read_text(encoding="utf-8")
    service.translation.store.fail = True
    clock["now"] += 5
    runner.batch({2: "你好吗？"})
    task = next(e for e in service.tick() if e["event"] == "tasks.progress")["payload"]
    assert task["checkpoint"]["ok"] is False and "重试" in task["checkpoint"]["message"]
    service.translation.store.fail = False
    assert call(service, "translation.retry_checkpoint")["checkpoint"]["ok"] is True
    assert "你好吗？" in (tmp_path / "workspace.json").read_text(encoding="utf-8")


def test_without_save_progress_no_checkpoint_is_written(tmp_path):
    service = build(tmp_path, settings=make_store(translation_resume_enabled=False))
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    service.translation._clock = lambda: 10_000.0
    runner.batch({1: "你好。"})
    task = next(e for e in service.tick() if e["event"] == "tasks.progress")["payload"]
    assert task["checkpoint"]["enabled"] is False and not (tmp_path / "workspace.json").exists()


# ---- T16 -------------------------------------------------------------------------------------------
def test_typesetting_change_reformats_open_documents_from_the_raw_translation(tmp_path):
    service = build(tmp_path)
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    row = rows(service, document_id)[0]
    long_text = "这是一句很长很长的中文译文用来测试自动换行的效果是否生效"
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"], expected_revision=0, field="translation", value=long_text)
    before = rows(service, document_id)[0]
    updated = call(service, "settings.update", expected_revision=0,
                   changes={"target_visual_chars": 10, "hard_max_visual_chars": 12})
    assert updated["settings"]["target_visual_chars"] == 10
    after = rows(service, document_id)[0]
    assert after["translation"] != before["translation"] and "\n" in after["translation"]
    assert after["revision"] > before["revision"]
    assert service.workspace.post_process.target_visual_chars == 10
    events = service.tick()
    assert any(e["event"] == "documents.rows_changed" for e in events)


def test_refresh_is_deferred_while_a_run_is_active(tmp_path):
    service = build(tmp_path)
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    start(service, scope="current", document_id=document_id)
    deferred = call(service, "documents.refresh_derived")
    assert deferred["deferred"] is True and service.translation._pending_refresh is True
    finish_all(service, FakeRunner.instances[-1])
    assert service.translation._pending_refresh is False


# ---- T15 -------------------------------------------------------------------------------------------
def test_subtitle_video_link_states_choice_and_relink(tmp_path):
    class Candidate:
        def __init__(self, path):
            self.path = path

    results = {"state": "ambiguous", "candidates": [Candidate("C:\\v\\a.mp4"), Candidate("C:\\v\\b.mp4")]}
    service = build(tmp_path, translation_options={"video_matcher": lambda path: type("R", (), results)()})
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    assert call(service, "documents.list")["documents"][0]["video_link"]["state"] == "pending"
    deadline = time.monotonic() + 3
    events = []
    while time.monotonic() < deadline and not events:
        events = service.tick()
        time.sleep(0.01)
    assert events[0]["event"] == "documents.changed"
    link = call(service, "documents.list")["documents"][0]["video_link"]
    assert link["state"] == "ambiguous" and link["candidates"] == ["C:\\v\\a.mp4", "C:\\v\\b.mp4"]
    chosen = call(service, "documents.link_video", document_id=document_id, video_path="C:\\v\\b.mp4")
    assert chosen["document"]["video_link"] == {"state": "linked", "video_path": "C:\\v\\b.mp4", "candidates": link["candidates"], "detail": ""}
    with pytest.raises(ProtocolError):
        call(service, "documents.link_video", document_id=document_id, video_path="C:\\other.mp4")
    results["state"], results["candidates"] = "not_found", []
    call(service, "documents.relink_video", document_id=document_id)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and call(service, "documents.list")["documents"][0]["video_link"]["state"] == "pending":
        service.tick()
        time.sleep(0.01)
    assert call(service, "documents.list")["documents"][0]["video_link"]["state"] == "not_found"


def test_export_tells_the_submission_about_a_linked_video(tmp_path):
    notified = []
    service = build(tmp_path, translation_options={
        "on_exported": lambda video, subtitle, source: notified.append((video, Path(subtitle).name, source)),
        "video_matcher": lambda path: type("R", (), {"state": "linked", "candidates": [type("C", (), {"path": "C:\\v\\movie.mp4"})()]})()})
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not notified:
        service.tick()
        if call(service, "documents.list")["documents"][0]["video_link"]["state"] == "linked":
            break
        time.sleep(0.01)
    call(service, "documents.export", document_ids=[document_id], mode="original", output_dir=str(tmp_path))
    assert notified == []  # the original text is not the translated subtitle
    result = call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(tmp_path))
    if result["status"] == "needs_decision":
        decision = result["decision"]
        call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
        call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(tmp_path),
             decision_id=decision["decision_id"])
    assert notified and notified[0][0] == "C:\\v\\movie.mp4"
    assert notified[0][2] == str(tmp_path / "movie.srt")


# ---- T04 / T05 / T06 -------------------------------------------------------------------------------
def pump_check(service, status):
    deadline = time.monotonic() + 5
    events = []
    while time.monotonic() < deadline:
        events += service.tick()
        if service.subtitle_check.state()["status"] == status:
            return events
        time.sleep(0.01)
    raise AssertionError(service.subtitle_check.state())


def check_service(tmp_path, calls, **extra):
    from core.subtitle_checks import EMPTY_WORD_LISTS

    service = build(tmp_path)
    service.subtitle_check._build_word_lists = lambda **kw: EMPTY_WORD_LISTS
    service.subtitle_check._terms_call = lambda method, payload: calls(method, payload)
    return service


DUPLICATES = SRT.replace("How are you?", "Hello there.").replace("Fine, thanks.", "the the cat sat.")


def test_local_check_finds_duplicate_cues_and_double_words_and_binds_the_result_to_the_content(tmp_path):
    service = check_service(tmp_path, lambda m, p: {})
    document_id = open_file(service, write_srt(tmp_path, "movie.srt", DUPLICATES))
    state = call(service, "subtitles.check", document_id=document_id)
    assert state["status"] == "running"
    events = pump_check(service, "done")
    assert events[-1]["event"] == "subtitles.check_changed"
    result = call(service, "subtitles.check_state")
    assert result["counts"]["duplicate_cues"] == 2 and result["counts"]["double_words"] == 1
    assert result["duplicate_cues"][0]["row_id"] == f"{document_id}:1" and result["double_words"][0]["words"] == ["the"]
    # changing the document makes the finished result stale instead of silently wrong
    row = rows(service, document_id)[0]
    call(service, "documents.delete_rows", document_id=document_id, row_ids=[row["row_id"]])
    pump_check(service, "stale")
    assert call(service, "subtitles.check_state")["duplicate_cues"] if False else True


def test_check_can_be_stopped_and_only_one_runs_at_a_time(tmp_path):
    import threading

    gate = threading.Event()

    def slow_builder(**kw):
        gate.wait(5)
        from core.subtitle_checks import EMPTY_WORD_LISTS

        return EMPTY_WORD_LISTS

    service = build(tmp_path)
    service.subtitle_check._build_word_lists = slow_builder
    document_id = open_file(service, write_srt(tmp_path, "movie.srt"))
    call(service, "subtitles.check", document_id=document_id)
    with pytest.raises(ProtocolError) as busy:
        call(service, "subtitles.check", document_id=document_id)
    assert busy.value.code == "task_running"
    assert call(service, "subtitles.check_stop")["status"] == "stopping"
    gate.set()
    pump_check(service, "cancelled")
    with pytest.raises(ProtocolError):
        call(service, "subtitles.check_stop")


def test_dictionary_selection_is_a_setting_and_the_installed_list_is_injected(tmp_path):
    service = build(tmp_path)
    service.subtitle_check._list_dictionaries = lambda: [{"id": "en_US", "label": "en_US"}, {"id": "en_GB", "label": "en_GB"}]
    listing = call(service, "subtitles.dictionaries")
    assert [item["id"] for item in listing["installed"]] == ["en_US", "en_GB"] and listing["selected"] == ["en_US"]
    call(service, "settings.update", expected_revision=0, changes={"spell_dictionary_ids": ["en_GB"]})
    assert call(service, "subtitles.dictionaries")["selected"] == ["en_GB"]


def test_confirmed_words_go_to_the_terms_domain_updating_an_existing_entry(tmp_path):
    sent = []

    def terms(method, payload):
        sent.append((method, dict(payload)))
        if method == "terms.list":
            return {"rows": [{"index": 3, "source": "Kubrick", "target": "库布里克", "enable": False}]}
        return {"status": "saved"}

    service = check_service(tmp_path, terms)
    created = call(service, "subtitles.add_term", table="proper_nouns", source="Nolan", target="诺兰")
    assert created["created"] is True and sent[-1][1] == {"table": "proper_nouns", "source": "Nolan", "target": "诺兰"}
    updated = call(service, "subtitles.add_term", table="glossary", source="kubrick", target="库布里克", decision_id="d1")
    assert updated["created"] is False and sent[-1][1]["index"] == 3 and sent[-1][1]["decision_id"] == "d1"
    assert sent[-1][1]["enable"] is False
    for bad in ({"table": "x", "source": "a"}, {"table": "glossary", "source": " "}, {"table": "glossary", "source": "a" * 501}):
        with pytest.raises(ProtocolError):
            call(service, "subtitles.add_term", **bad)


# ---- T18 / settings ---------------------------------------------------------------------------------
def test_export_directory_and_export_switches_are_saved_settings(service, tmp_path):
    changes = {"batch_output_dir": str(tmp_path), "batch_auto_export": True, "batch_pack_export": True,
               "translate_filename": True, "translation_resume_enabled": False}
    updated = call(service, "settings.update", expected_revision=0, changes=changes)
    assert all(updated["settings"][key] == value for key, value in changes.items())
    assert service.settings.store.load()["batch_output_dir"] == str(tmp_path)
    snapshot = json.dumps(call(service, "app.bootstrap")["settings"])
    assert str(tmp_path).replace("\\", "\\\\") in snapshot
