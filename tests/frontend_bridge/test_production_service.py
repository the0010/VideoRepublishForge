"""Production application service with injected stand-ins: no network, no real user data.

Settings use the in-memory full-schema store, the API file and workspace snapshot live
in ``tmp_path``, terms are empty, and the translation worker is replaced by a scripted
runner that speaks the same event tuples as ``qt_adapters.translation_runner``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.llm.types import APIConfig
from subforge_app.application.decisions import DecisionRegistry
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.routing import DomainRegistration, DomainRegistry
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.progress_events import PHASE_RUNNING, PHASE_SETTLED, TranslationProgress

SRT = """1
00:00:01,000 --> 00:00:02,000
Hello there.

2
00:00:03,000 --> 00:00:04,000
How are you?

3
00:00:05,000 --> 00:00:06,000
Fine, thanks.
"""


class FakeRunner:
    instances: list["FakeRunner"] = []

    def __init__(self, sink):
        self.sink = sink
        self.stop_requested = False
        self.spec = None
        FakeRunner.instances.append(self)

    def start(self, spec):
        self.spec = spec

    def request_stop(self):
        self.stop_requested = True

    def is_running(self):
        return True

    def wait(self, timeout_ms):
        return True

    # -- scripted worker behaviour -------------------------------------------------------
    def path(self, index=0):
        return self.spec.paths[index]

    def batch(self, translations, index=0):
        self.sink(("batch", (self.path(index), {"translations": translations})))

    def progress(self, settled, target, index=0, phase=PHASE_RUNNING):
        self.sink(("progress", TranslationProgress(path=self.path(index), target_count=target,
                                                   settled_count=settled, succeeded_count=settled, phase=phase)))

    def done(self, translations, *, status="success", error="", stopped=False, missing=(), index=0):
        self.sink(("file_done", self.path(index), translations, error,
                   {"status": status, "stopped": stopped, "missing_ids": list(missing)}))

    def finish(self, stopped=False):
        self.sink(("finished", stopped))
        self.sink(("thread_finished",))


@pytest.fixture
def srt_file(tmp_path):
    path = tmp_path / "movie.srt"
    path.write_text(SRT, encoding="utf-8")
    return path


@pytest.fixture
def service(tmp_path):
    FakeRunner.instances.clear()
    api_path = tmp_path / "api_config.json"
    APIConfig(provider="OpenAI-Compatible", base_url="https://example.invalid/v1", model="m", api_key="sk-secret-1234").save(str(api_path))
    return ProductionApplicationService(
        settings_store=MemorySettingsStore(),
        api_config_path=str(api_path),
        workspace_store=WorkspaceStore(tmp_path / "workspace.json"),
        runner_factory=FakeRunner,
        terms_loader=lambda preset: (None, None),
        # Worker/lifecycle tests own their event stream; filesystem video scans
        # are exercised separately by the parity integration tests.
        translation_options={"video_matcher": None},
    )


def call(service, method, **payload):
    return service.methods[method](payload)


def opened(service, srt_file):
    result = call(service, "documents.import_files", paths=[str(srt_file)])
    assert not result["skipped"], result
    return result["imported"][0]["document_id"]


def rows(service, document_id, **payload):
    return call(service, "documents.rows", document_id=document_id, **payload)


# ---- documents ----------------------------------------------------------------------------
def test_import_lists_rows_with_stable_identity_and_bounded_paging(service, srt_file):
    document_id = opened(service, srt_file)
    page = rows(service, document_id, limit=2)
    assert page["total"] == 3 and page["has_more"] and len(page["rows"]) == 2
    first = page["rows"][0]
    assert first["row_id"] == f"{document_id}:1" and first["source"] == "Hello there."
    assert first["start"] == "00:00:01,000" and first["status"] == "pending"
    assert rows(service, document_id, offset=2)["rows"][0]["number"] == 3
    assert rows(service, document_id, filter="untranslated")["total"] == 3


@pytest.mark.parametrize("path, code", [
    ("relative.srt", "invalid_path"),
    ("C:\\no\\such\\file.srt", "file_not_found"),
    ("C:\\movie.txt", "unsupported_type"),
    (5, "invalid_path"),
])
def test_import_reports_each_bad_path_without_failing_the_batch(service, srt_file, path, code):
    result = call(service, "documents.import_files", paths=[path, str(srt_file)])
    assert [item["code"] for item in result["skipped"]] == [code]
    assert len(result["imported"]) == 1


def test_importing_the_same_file_twice_switches_instead_of_duplicating(service, srt_file):
    first = opened(service, srt_file)
    again = call(service, "documents.import_files", paths=[str(srt_file).upper()])
    assert again["skipped"][0]["code"] == "already_open" and again["imported"] == []
    assert len(call(service, "documents.list")["documents"]) == 1
    assert call(service, "documents.list")["active_document_id"] == first


def test_malformed_blocks_are_reported_as_diagnostics_not_silently_dropped(service, tmp_path):
    broken = tmp_path / "broken.srt"
    broken.write_text(SRT + "\n4\nnot a timestamp\nlost line\n", encoding="utf-8")
    document = call(service, "documents.import_files", paths=[str(broken)])["imported"][0]
    assert document["row_count"] == 3 and document["diagnostic_count"] == 1


def test_edit_uses_row_revision_and_keeps_input_on_conflict(service, srt_file):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    edited = call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
                  expected_revision=row["revision"], field="translation", value="你好。")
    assert edited["row"]["translation"] == "你好。" and edited["row"]["revision"] == 1
    assert edited["row"]["provenance"] == "manual" and edited["document"]["can_undo"]
    # another row's edit does not invalidate this row
    other = rows(service, document_id)["rows"][1]
    call(service, "documents.edit", document_id=document_id, row_id=other["row_id"],
         expected_revision=other["revision"], field="translation", value="你好吗？")
    with pytest.raises(ProtocolError) as error:
        call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
             expected_revision=0, field="translation", value="迟到")
    assert error.value.code == "revision_conflict"
    assert rows(service, document_id)["rows"][0]["translation"] == "你好。"


@pytest.mark.parametrize("bad", [{"field": "source"}, {"value": None}, {"value": "x\x00y"}, {"row_id": "nope"}])
def test_edit_rejects_unsupported_input(service, srt_file, bad):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    payload = {"document_id": document_id, "row_id": row["row_id"], "expected_revision": 0,
               "field": "translation", "value": "ok", **bad}
    with pytest.raises(ProtocolError):
        call(service, "documents.edit", **payload)


def test_undo_and_redo_restore_the_exact_previous_state(service, srt_file):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
         expected_revision=0, field="translation", value="第一版")
    undone = call(service, "documents.undo", document_id=document_id)
    assert undone["row"]["translation"] == "" and undone["row"]["status"] == "pending"
    assert undone["document"]["can_redo"] and not undone["document"]["can_undo"]
    redone = call(service, "documents.redo", document_id=document_id)
    assert redone["row"]["translation"] == "第一版"
    with pytest.raises(ProtocolError) as error:
        call(service, "documents.redo", document_id=document_id)
    assert error.value.code == "nothing_to_redo"


# ---- settings / api -------------------------------------------------------------------------
def test_settings_view_is_restricted_and_validated(service):
    view = call(service, "settings.get")
    assert view["persistence"] == "saved" and "theme" in view["settings"]
    assert "bili_upload" not in view["settings"] and "whisper_transcribe" not in view["settings"]
    updated = call(service, "settings.update", expected_revision=0, changes={"batch_limit": 40, "theme": "dark"})
    assert updated["revision"] == 1 and updated["settings"]["batch_limit"] == 40
    # the store holds the complete structure, untouched outside the edited keys
    assert "bili_upload" in service.settings.store.load()
    for changes in ({"bili_upload": {}}, {"batch_limit": 0}, {"theme": "pink"}, {"batch_limit": True},
                    {"target_visual_chars": 30, "hard_max_visual_chars": 20}):
        with pytest.raises(ProtocolError) as error:
            call(service, "settings.update", expected_revision=1, changes=changes)
        assert error.value.code in {"invalid_setting"}
    assert call(service, "settings.get")["revision"] == 1


def test_api_config_never_returns_the_key_and_saves_updates(service, tmp_path):
    view = call(service, "api.get")
    text = json.dumps(view)
    assert "sk-secret-1234" not in text and view["secrets"]["api_key"] == {"configured": True}
    assert view["ready"] is True
    updated = call(service, "api.update", expected_revision=0, changes={"model": "better", "timeout": 60},
                   secrets={"api_key": "sk-new-5678"})
    assert "sk-new-5678" not in json.dumps(updated) and updated["config"]["model"] == "better"
    saved = APIConfig.load(str(tmp_path / "api_config.json"))
    assert saved.api_key == "sk-new-5678" and saved.provider_api_keys[saved.provider] == "sk-new-5678"
    with pytest.raises(ProtocolError) as error:
        call(service, "api.update", expected_revision=0, changes={"model": "stale"})
    assert error.value.code == "revision_conflict"
    cleared = call(service, "api.update", expected_revision=1, clear_secrets=["api_key"])
    assert cleared["secrets"]["api_key"] == {"configured": False}


def test_api_provider_switch_keeps_per_provider_keys(service, tmp_path):
    call(service, "api.update", expected_revision=0, changes={"provider": "NVIDIA NIM"}, secrets={"api_key": "nv-key"})
    call(service, "api.update", expected_revision=1, changes={"provider": "OpenAI-Compatible"})
    saved = APIConfig.load(str(tmp_path / "api_config.json"))
    assert saved.api_key == "sk-secret-1234" and saved.provider_api_keys["NVIDIA NIM"] == "nv-key"


@pytest.mark.parametrize("changes", [{"provider": "Nope"}, {"base_url": "ftp://x"}, {"timeout": 1},
                                     {"temperature": 9}, {"max_tokens": 5}, {"request_endpoint": "x"}])
def test_api_config_rejects_bad_values(service, changes):
    with pytest.raises(ProtocolError):
        call(service, "api.update", expected_revision=0, changes=changes)
    assert call(service, "api.get")["revision"] == 0


# ---- translation runs ------------------------------------------------------------------------
def start(service, **payload):
    return call(service, "translation.start", **payload)


def test_start_requires_a_ready_api(service, srt_file, tmp_path):
    opened(service, srt_file)
    call(service, "api.update", expected_revision=0, changes={"model": ""})
    with pytest.raises(ProtocolError) as error:
        start(service)
    assert error.value.code == "api_not_configured"
    assert not FakeRunner.instances


def test_run_applies_batches_progress_and_a_single_terminal_event(service, srt_file):
    document_id = opened(service, srt_file)
    started = start(service, scope="current", document_id=document_id)
    assert started["status"] == "started" and started["task"]["state"] == "running"
    runner = FakeRunner.instances[-1]
    assert runner.spec.inputs[runner.path()].selected_ids is None
    assert rows(service, document_id)["rows"][0]["status"] == "pending"
    with pytest.raises(ProtocolError) as busy:
        start(service)
    assert busy.value.code == "task_running"
    runner.progress(2, 3)
    runner.batch({1: "你好。", 2: "你好吗？"})
    events = service.tick()
    names = [event["event"] for event in events]
    assert "documents.rows_changed" in names and "tasks.progress" in names and "tasks.changed" not in names
    changed = next(event for event in events if event["event"] == "documents.rows_changed")
    assert changed["payload"]["row_ids"] == [f"{document_id}:1", f"{document_id}:2"]
    assert rows(service, document_id)["rows"][0]["translation"] == "你好。"
    runner.batch({3: "很好，谢谢。"})
    runner.progress(3, 3, phase=PHASE_SETTLED)
    runner.done({1: "你好。", 2: "你好吗？", 3: "很好，谢谢。"})
    runner.finish()
    events = service.tick()
    terminal = [event for event in events if event["event"] == "tasks.changed"]
    assert len(terminal) == 1 and terminal[0]["payload"]["state"] == "completed"
    assert terminal[0]["payload"]["completed"] == terminal[0]["payload"]["total"] == 3
    assert events[-1] is terminal[0]
    assert call(service, "documents.list")["documents"][0]["untranslated_count"] == 0
    assert service.tick() == []


def test_incomplete_run_marks_placeholders_and_is_resumable(service, srt_file):
    document_id = opened(service, srt_file)
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    runner.batch({1: "你好。"})
    runner.done({1: "你好。"}, status="incomplete", missing=[2, 3])
    runner.finish()
    events = service.tick()
    final = [e for e in events if e["event"] == "tasks.changed"][0]["payload"]
    assert final["state"] == "completed" and final["errors"][0]["code"] == "file_incomplete"
    page = rows(service, document_id)
    assert [row["status"] for row in page["rows"]] == ["translated", "empty", "empty"]
    # resuming only targets the untranslated rows and keeps the existing translation
    start(service, scope="current", document_id=document_id)
    selected = FakeRunner.instances[-1]
    task_input = selected.spec.inputs[selected.path()]
    assert sorted(task_input.selected_ids) == [2, 3] and task_input.existing_translations[1] == "你好。"


def test_manual_edit_during_a_run_is_not_overwritten_by_late_machine_output(service, srt_file):
    document_id = opened(service, srt_file)
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    row = rows(service, document_id)["rows"][0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
         expected_revision=row["revision"], field="translation", value="人工")
    runner.batch({1: "机器", 2: "机器二"})
    runner.done({1: "机器", 2: "机器二", 3: "机器三"})
    runner.finish()
    service.tick()
    translations = [item["translation"] for item in rows(service, document_id)["rows"]]
    assert translations == ["人工", "机器二", "机器三"]


def test_stop_reaches_cancelled_only_after_the_worker_thread_ended(service, srt_file):
    document_id = opened(service, srt_file)
    task = start(service, scope="all")["task"]
    runner = FakeRunner.instances[-1]
    stopping = call(service, "tasks.cancel", task_id=task["task_id"], run_id=task["run_id"])
    assert stopping["state"] == "cancelling" and runner.stop_requested
    events = service.tick()
    assert [e["payload"]["state"] for e in events if e["event"] == "tasks.changed"] == ["cancelling"]
    assert call(service, "tasks.get", task_id=task["task_id"])["state"] == "cancelling"
    runner.batch({1: "已完成的一行"})
    runner.done({1: "已完成的一行"}, status="stopped", stopped=True, missing=[2, 3])
    runner.finish(stopped=True)
    events = service.tick()
    assert [e["payload"]["state"] for e in events if e["event"] == "tasks.changed"] == ["cancelled"]
    page = rows(service, document_id)
    # interrupted rows stay pending (not placeholders) so the next start resumes them
    assert [row["status"] for row in page["rows"]] == ["translated", "pending", "pending"]


def test_worker_failure_is_a_structured_error_not_a_crash(service, srt_file):
    document_id = opened(service, srt_file)
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    runner.done({}, status="error", error="HTTP 401 Unauthorized for sk-secret-1234")
    runner.finish()
    final = [e for e in service.tick() if e["event"] == "tasks.changed"][0]["payload"]
    assert final["state"] == "failed" and final["errors"][0]["code"] == "file_failed"
    assert "sk-secret-1234" not in json.dumps(final)


def test_full_retranslation_needs_a_scoped_one_use_decision(service, srt_file):
    document_id = opened(service, srt_file)
    for row in rows(service, document_id)["rows"]:
        call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
             expected_revision=0, field="translation", value="旧译文")
    first = start(service, scope="current", document_id=document_id, mode="retranslate")
    assert first["status"] == "needs_decision" and first["kind"] == "retranslate" and not FakeRunner.instances
    decision = first["decision"]
    with pytest.raises(ProtocolError) as error:
        start(service, scope="current", document_id=document_id, mode="retranslate", decision_id=decision["decision_id"])
    assert error.value.code == "decision_required"  # not answered yet
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    started = start(service, scope="current", document_id=document_id, mode="retranslate", decision_id=decision["decision_id"])
    assert started["status"] == "started"
    runner = FakeRunner.instances[-1]
    assert runner.spec.inputs[runner.path()].existing_translations == {}
    assert all(row["status"] == "pending" for row in rows(service, document_id)["rows"])
    with pytest.raises(ProtocolError):  # the answer cannot authorise a second start
        service.translation.decisions.consume(decision["decision_id"], decision["scope"])


def test_declined_retranslation_changes_nothing(service, srt_file):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
         expected_revision=0, field="translation", value="保留")
    decision = start(service, scope="all", mode="retranslate")["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="cancel")
    assert start(service, scope="all", mode="retranslate", decision_id=decision["decision_id"]) == {"status": "cancelled"}
    assert rows(service, document_id)["rows"][0]["translation"] == "保留" and not FakeRunner.instances


def test_selected_rows_retranslate_freezes_only_those_rows(service, srt_file):
    document_id = opened(service, srt_file)
    page = rows(service, document_id)["rows"]
    started = start(service, scope="rows", document_id=document_id, row_ids=[page[1]["row_id"]])
    assert started["task"]["total"] == 1
    runner = FakeRunner.instances[-1]
    task_input = runner.spec.inputs[runner.path()]
    assert task_input.selected_ids == (2,)
    with pytest.raises(ProtocolError):
        start(service, scope="rows", document_id=document_id, row_ids=["bogus"])


def test_changed_configuration_asks_before_mixing_translations(service, srt_file):
    document_id = opened(service, srt_file)
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    runner.batch({1: "旧配置译文"})
    runner.done({1: "旧配置译文"}, status="incomplete", missing=[2, 3])
    runner.finish()
    service.tick()
    call(service, "settings.update", expected_revision=0, changes={"context_size": 9})
    asked = start(service, scope="current", document_id=document_id)
    assert asked["status"] == "needs_decision" and asked["kind"] == "config_changed"
    decision = asked["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="continue")
    assert start(service, scope="current", document_id=document_id, decision_id=decision["decision_id"])["status"] == "started"


# ---- export ----------------------------------------------------------------------------------
def test_export_requires_decisions_for_untranslated_rows_and_existing_files(service, srt_file, tmp_path):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
         expected_revision=0, field="translation", value="你好。")
    out = tmp_path / "out"
    out.mkdir()
    asked = call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(out))
    assert asked["status"] == "needs_decision" and asked["warnings"] and not list(out.iterdir())
    decision = asked["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    done = call(service, "documents.export", document_ids=[document_id], mode="translated",
                output_dir=str(out), decision_id=decision["decision_id"])
    target = Path(done["files"][0]["path"])
    assert target.parent == out and target.name == "译文_movie.srt"
    content = target.read_text(encoding="utf-8")
    assert "你好。" in content and "Hello there." not in content
    # the original SRT is untouched
    assert srt_file.read_text(encoding="utf-8") == SRT

    again = call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(out))
    assert again["conflicts"] == [str(target)] and again["decision"]["options"] == ["overwrite", "rename", "cancel"]
    d2 = again["decision"]
    call(service, "decisions.respond", decision_id=d2["decision_id"], scope=d2["scope"], option="rename")
    renamed = call(service, "documents.export", document_ids=[document_id], mode="translated",
                   output_dir=str(out), decision_id=d2["decision_id"])
    assert "副本" in Path(renamed["files"][0]["path"]).name and target.read_text(encoding="utf-8") == content


def test_export_of_original_and_bilingual_needs_no_decision_when_clean(service, srt_file, tmp_path):
    document_id = opened(service, srt_file)
    done = call(service, "documents.export", document_ids=[document_id], mode="original", output_dir=str(tmp_path))
    assert done["status"] == "exported" and done["files"][0]["path"].endswith("movie_原文.srt")
    with pytest.raises(ProtocolError):
        call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir="relative")


def test_a_decision_for_one_export_cannot_authorise_another(service, srt_file, tmp_path):
    document_id = opened(service, srt_file)
    asked = call(service, "documents.export", document_ids=[document_id], mode="translated", output_dir=str(tmp_path))
    decision = asked["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option="proceed")
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ProtocolError) as error:
        call(service, "documents.export", document_ids=[document_id], mode="translated",
             output_dir=str(other), decision_id=decision["decision_id"])
    assert error.value.code == "decision_required"


# ---- shutdown / persistence -----------------------------------------------------------------
def test_close_stops_the_run_saves_the_workspace_and_a_new_session_restores_it(service, srt_file, tmp_path):
    document_id = opened(service, srt_file)
    row = rows(service, document_id)["rows"][0]
    call(service, "documents.edit", document_id=document_id, row_id=row["row_id"],
         expected_revision=0, field="translation", value="已保存的译文")
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    state = call(service, "app.request_close")
    assert state["phase"] == "stopping" and not state["can_exit"] and runner.stop_requested
    with pytest.raises(ProtocolError) as error:
        start(service)
    assert error.value.code == "app_closing"
    runner.done({}, status="stopped", stopped=True, missing=[1, 2, 3])
    runner.finish(stopped=True)
    events = service.tick()
    assert events[-1]["event"] == "app.shutdown" and events[-1]["payload"]["can_exit"] is True
    snapshot = tmp_path / "workspace.json"
    assert snapshot.is_file() and "已保存的译文" in snapshot.read_text(encoding="utf-8")

    reopened = ProductionApplicationService(
        settings_store=MemorySettingsStore(), api_config_path=str(tmp_path / "api_config.json"),
        workspace_store=WorkspaceStore(snapshot), runner_factory=FakeRunner, terms_loader=lambda p: (None, None))
    reopened.restore_state()
    boot = call(reopened, "app.bootstrap")
    assert boot["synthetic"] is False and boot["documents"][0]["document_id"] == document_id
    page = rows(reopened, document_id)["rows"]
    assert page[0]["translation"] == "已保存的译文" and page[0]["provenance"] == "manual"
    assert "sk-secret" not in json.dumps(boot)


def test_failed_save_is_reported_and_allows_retry(service, srt_file, tmp_path, monkeypatch):
    opened(service, srt_file)
    monkeypatch.setattr(service.translation.store, "save", lambda data: (_ for _ in ()).throw(OSError("disk full")))
    call(service, "app.request_close")
    assert service.shutdown.phase == "save_failed"
    monkeypatch.undo()
    assert call(service, "app.close_action", action="retry")["can_exit"] is True


def test_corrupt_workspace_snapshot_is_set_aside(tmp_path):
    path = tmp_path / "workspace.json"
    path.write_text("{not json", encoding="utf-8")
    assert WorkspaceStore(path).load() is None
    assert (tmp_path / "workspace.json.corrupt").exists()


# ---- extension contract -----------------------------------------------------------------------
def test_domains_register_through_one_contract(service):
    def make_domain(svc):
        return DomainRegistration(
            name="demo", prefixes=("demo.",),
            methods={"demo.ping": lambda payload: {"pong": True}, "demo.run": lambda payload: {"ok": 1}},
            side_effect_methods=frozenset({"demo.run"}),
            bootstrap=lambda: {"ready": True},
            tick=lambda: [{"event": "demo.changed", "payload": {"n": 1}}],
        )

    extended = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(Path("unused.json")),
        runner_factory=FakeRunner, terms_loader=lambda p: (None, None), extra_domains=[make_domain])
    assert extended.methods["demo.ping"]({}) == {"pong": True}
    assert "demo.run" in extended.side_effect_methods and "demo.ping" not in extended.side_effect_methods
    assert extended.bootstrap({})["domains"]["demo"] == {"ready": True}
    assert any(event["event"] == "demo.changed" for event in extended.tick())


def test_registry_rejects_foreign_prefixes_and_duplicates():
    registry = DomainRegistry()
    registry.register(DomainRegistration(name="a", prefixes=("a.",), methods={"a.x": lambda p: {}}))
    with pytest.raises(ValueError):
        registry.register(DomainRegistration(name="b", prefixes=("b.",), methods={"a.y": lambda p: {}}))
    with pytest.raises(ValueError):
        registry.register(DomainRegistration(name="c", prefixes=("c.",), methods={"c.x": lambda p: {}}, side_effect_methods=frozenset({"c.zzz"})))
    with pytest.raises(ValueError):
        registry.register(DomainRegistration(name="a", prefixes=("a.",), methods={}))


def test_decision_answers_are_single_use_and_expire():
    now = [0.0]
    registry = DecisionRegistry(clock=lambda: now[0])
    decision = registry.create("scope", ("yes", "no"), lifetime=10)
    with pytest.raises(ProtocolError):
        registry.consume(decision["decision_id"], "scope")
    registry.respond({"decision_id": decision["decision_id"], "scope": "scope", "option": "yes"})
    with pytest.raises(ProtocolError):
        registry.consume(decision["decision_id"], "other-scope")
    assert registry.consume(decision["decision_id"], "scope") == "yes"
    with pytest.raises(ProtocolError):
        registry.consume(decision["decision_id"], "scope")


def test_a_worker_that_ends_without_its_signal_is_finalized_after_a_grace_period(service, srt_file):
    now = [100.0]
    service.translation._clock = lambda: now[0]
    document_id = opened(service, srt_file)
    start(service, scope="current", document_id=document_id)
    runner = FakeRunner.instances[-1]
    runner.is_running = lambda: False
    assert service.tick() == [] and rows(service, document_id)["rows"][0]["status"] == "pending"
    now[0] += service.translation.LOST_THREAD_GRACE_SECONDS + 1
    final = [e for e in service.tick() if e["event"] == "tasks.changed"][0]["payload"]
    assert final["state"] == "failed" and final["errors"][-1]["code"] == "worker_lost"
    assert call(service, "documents.list")["documents"][0]["running"] is False


def test_terms_loader_falls_back_to_none_when_no_preset_loads():
    from subforge_app.application.translation_domain import default_terms_loader

    class Broken:
        def open(self, preset):
            raise ValueError("broken")

    class Good:
        def open(self, preset):
            if preset != "default":
                raise ValueError("missing preset")
            from types import SimpleNamespace
            return SimpleNamespace(glossary="G", proper_nouns="P")

    assert default_terms_loader("custom", Broken()) == (None, None)
    assert default_terms_loader("custom", Good()) == ("G", "P")
