from __future__ import annotations

import json

import pytest

from subforge_app.application.decisions import DecisionRegistry
from subforge_app.application.documents import SyntheticDocumentService
from subforge_app.application.service import SyntheticApplicationService
from subforge_app.application.settings import MemorySettingsStore, SettingsService
from subforge_app.application.shutdown import ShutdownCoordinator
from subforge_app.application.tasks import TaskRegistry
from subforge_app.frontend_bridge.protocol import ProtocolError


def workspace():
    service = SyntheticDocumentService()
    document = service.synthetic({"count": 1000})
    page = service.rows({"document_id": document["document_id"], "limit": 3})
    return service, document, page["rows"]


def edit_payload(document, row, value="人工译文"):
    return {"document_id": document["document_id"], "expected_revision": document["revision"], "row_id": row["row_id"], "field": "translation", "value": value}


def test_edit_preserves_identity_and_rejects_old_revision_without_overwriting_input():
    service, document, rows = workspace()
    payload = edit_payload(document, rows[0])
    result = service.edit(payload)
    assert result["document"]["revision"] == 1
    assert result["row"]["revision"] == 1
    assert result["row"]["row_id"] == rows[0]["row_id"]
    assert result["row"]["baseline_source"] == rows[0]["source"]
    assert result["persistence"] == "memory_only"
    with pytest.raises(ProtocolError) as error:
        service.edit({**payload, "value": "迟到的文本"})
    assert error.value.code == "revision_conflict"
    assert service.rows({"document_id": document["document_id"]})["rows"][0]["translation"] == "人工译文"


@pytest.mark.parametrize("value", [True, False, "0", 0.0, None, -1])
def test_revision_requires_nonnegative_integer(value):
    service, document, rows = workspace()
    with pytest.raises(ProtocolError):
        service.edit({**edit_payload(document, rows[0]), "expected_revision": value})


@pytest.mark.parametrize("count", [True, 999, 50_001, "1000"])
def test_synthetic_capacity_options_are_strict(count):
    with pytest.raises(ProtocolError):
        SyntheticDocumentService().synthetic({"count": count})


def test_fifty_thousand_rows_are_paged_and_previous_document_is_invalidated():
    service, old, _ = workspace()
    current = service.synthetic({"count": 50_000})
    page = service.rows({"document_id": current["document_id"], "offset": 49_800, "limit": 200})
    assert page["total"] == 50_000
    assert page["rows"][-1]["number"] == 50_000
    assert page["has_more"] is False
    assert len({row["row_id"] for row in page["rows"]}) == 200
    with pytest.raises(ProtocolError) as error:
        service.rows({"document_id": old["document_id"]})
    assert error.value.code == "document_not_found"


def test_invalid_second_change_rolls_back_entire_batch():
    service, document, rows = workspace()
    before = service.rows({"document_id": document["document_id"], "limit": 2})
    with pytest.raises(ProtocolError):
        service.batch({"document_id": document["document_id"], "expected_revision": 0, "action": "edit", "changes": [
            {"row_id": rows[0]["row_id"], "field": "translation", "value": "不能部分生效"},
            {"row_id": rows[1]["row_id"], "field": "end_ms", "value": 0},
        ]})
    assert service.rows({"document_id": document["document_id"], "limit": 2}) == before


def test_merge_undo_redo_preserve_first_id_and_restore_deleted_ids():
    service, document, rows = workspace()
    result = service.batch({"document_id": document["document_id"], "expected_revision": 0, "action": "merge", "row_ids": [row["row_id"] for row in rows[:2]]})
    page = service.rows({"document_id": document["document_id"], "limit": 2})
    assert page["rows"][0]["row_id"] == rows[0]["row_id"]
    assert page["rows"][1]["row_id"] == rows[2]["row_id"]
    assert result["document"]["row_count"] == 999
    undone = service.undo({"document_id": document["document_id"], "expected_revision": 1})
    restored = service.rows({"document_id": document["document_id"], "limit": 3})
    assert [row["row_id"] for row in restored["rows"]] == [row["row_id"] for row in rows]
    assert restored["rows"][0]["source"] == rows[0]["source"]
    internal = service._get(document)
    assert internal.positions[rows[1]["row_id"]] == 2
    assert undone["document"]["revision"] == 2
    redone = service.redo({"document_id": document["document_id"], "expected_revision": 2})
    assert redone["document"]["row_count"] == 999
    assert redone["document"]["revision"] == 3
    assert internal.positions[rows[2]["row_id"]] == 2


def test_noncontiguous_merge_and_duplicate_selection_do_not_change_document():
    service, document, rows = workspace()
    for selected in ([rows[0]["row_id"], rows[2]["row_id"]], [rows[0]["row_id"]] * 2):
        with pytest.raises(ProtocolError):
            service.batch({"document_id": document["document_id"], "expected_revision": 0, "action": "merge", "row_ids": selected})
    assert service.rows({"document_id": document["document_id"]})["revision"] == 0


def test_machine_result_after_manual_edit_is_rejected_even_if_text_was_undone():
    service, document, rows = workspace()
    run = service.begin_run({"document_id": document["document_id"], "expected_revision": 0})
    edited = service.edit(edit_payload(document, rows[0]))
    service.undo({"document_id": document["document_id"], "expected_revision": edited["document"]["revision"]})
    with pytest.raises(ProtocolError) as error:
        service.apply_machine_result({"document_id": document["document_id"], "expected_revision": 2, "expected_row_revision": 0, "run_id": run["run_id"], "row_id": rows[0]["row_id"], "translation": "迟到机器译文"})
    assert error.value.code == "stale_run"
    assert service.rows({"document_id": document["document_id"]})["rows"][0]["translation"] == ""


def test_row_pagination_respects_byte_budget_for_long_multiline_text():
    service, document, rows = workspace()
    long_text = "多" * 20_000
    changes = [{"row_id": row["row_id"], "field": "translation", "value": long_text} for row in rows]
    service.batch({"document_id": document["document_id"], "expected_revision": 0, "action": "edit", "changes": changes})
    page = service.rows({"document_id": document["document_id"], "limit": 200})
    assert len(json.dumps(page, ensure_ascii=False).encode("utf-8")) < 1024 * 1024


def test_new_edit_invalidates_redo_and_keeps_revision_monotonic():
    service, document, rows = workspace()
    service.edit(edit_payload(document, rows[0]))
    service.undo({"document_id": document["document_id"], "expected_revision": 1})
    result = service.edit({**edit_payload(document, rows[0], "另一译文"), "expected_revision": 2})
    assert result["document"]["can_redo"] is False
    assert result["row"]["revision"] == 3


def test_history_budget_counts_undo_and_redo_without_retaining_discarded_redo():
    service, document, rows = workspace()
    service.edit(edit_payload(document, rows[0]))
    internal = service._get(document)
    first_size = internal.history_bytes
    service.undo({"document_id": document["document_id"], "expected_revision": 1})
    assert internal.history_bytes == first_size
    service.edit({**edit_payload(document, rows[0], "replacement"), "expected_revision": 2})
    assert not internal.redo
    assert internal.history_bytes == sum(entry.bytes_used for entry in internal.undo)


def test_returned_display_view_does_not_mutate_baseline_or_raw_machine_text():
    service, document, rows = workspace()
    run = service.begin_run({"document_id": document["document_id"], "expected_revision": 0})
    service.apply_machine_result({"document_id": document["document_id"], "expected_revision": 0, "expected_row_revision": 0, "run_id": run["run_id"], "row_id": rows[0]["row_id"], "translation": "原始机器结果"})
    projected = service.rows({"document_id": document["document_id"], "limit": 1})
    projected["rows"][0]["source"] = "UI显示替换"
    projected["rows"][0]["translation"] = "UI显示换行"
    actual = service.rows({"document_id": document["document_id"], "limit": 1})["rows"][0]
    assert actual["baseline_source"] == rows[0]["source"]
    assert actual["raw_translation"] == "原始机器结果"
    assert actual["translation"] == "原始机器结果"


def test_synthetic_srt_text_roundtrip_reuses_parser_and_exporter_without_files():
    content = "7\r\n00:00:01,234 --> 00:00:03,456\r\n中文第一行\r\nSecond line.\r\n\r\n9\r\n00:00:04,000 --> 00:00:06,000\r\n第二条\r\n"
    service = SyntheticDocumentService()
    imported = service.import_text({"title": "合成往返", "content": content})
    exported = service.export_text({"document_id": imported["document_id"], "limit": 200})
    assert exported["content"].strip() == content.replace("\r\n", "\n").strip()
    assert exported["has_more"] is False
    assert exported["encoding"] == "utf-8"
    assert exported["persistence"] == "memory_only"
    rows = service.rows({"document_id": imported["document_id"]})["rows"]
    assert rows[0]["start_ms"] == 1234
    assert rows[0]["end_ms"] == 3456
    assert rows[0]["cue_id"] == "7"


@pytest.mark.parametrize("content", ["broken", "1\n00:00:01,000 --> 00:00:01,000\nzero\n", "1\n00:00:00,000 --> 00:00:01,000\nA\n\n1\n00:00:02,000 --> 00:00:03,000\nB\n"])
def test_invalid_srt_text_does_not_replace_current_synthetic_document(content):
    service, document, _ = workspace()
    with pytest.raises(ProtocolError):
        service.import_text({"content": content})
    assert service.list_documents({})["documents"][0]["document_id"] == document["document_id"]


def test_settings_changes_merge_nested_groups_and_keep_full_schema():
    service = SettingsService()
    before = service.get({})
    after = service.update({"expected_revision": 0, "changes": {"theme": "dark", "online_video": {"auto_translate_subtitles": False}}})
    assert after["revision"] == 1
    assert after["settings"]["theme"] == "dark"
    assert set(after["settings"]) == set(before["settings"])
    assert after["settings"]["online_video"].keys() == before["settings"]["online_video"].keys()
    assert after["persistence"] == "memory_only"


def test_injected_user_settings_store_writes_one_complete_normalized_snapshot(tmp_path):
    from subforge_app.user_settings import UserSettingsStore

    snapshot = tmp_path / "settings.json"
    store = UserSettingsStore(legacy_path=snapshot, online_video_legacy_path=tmp_path / "absent.json")
    complete = store.load()
    complete["window_surface_opacity"] = 43
    store.save(complete)
    service = SettingsService(store)
    after = service.update({"expected_revision": 0, "changes": {"theme": "dark"}})
    assert after["persistence"] == "saved"
    assert after["settings"]["window_surface_opacity"] == 43
    assert json.loads(snapshot.read_text(encoding="utf-8")) == after["settings"] == store.load()


def test_settings_save_failure_does_not_advance_revision_or_display_saved():
    class FailingStore(MemorySettingsStore):
        def save(self, data):
            raise OSError("secret path must not reach the UI")

    service = SettingsService(FailingStore())
    before = service.get({})
    with pytest.raises(ProtocolError) as error:
        service.update({"expected_revision": 0, "changes": {"theme": "dark"}})
    assert error.value.code == "settings_save_failed"
    assert "secret" not in str(error.value)
    assert service.get({}) == before


def test_settings_old_revision_and_unknown_setting_are_rejected():
    service = SettingsService()
    for payload in ({"expected_revision": True, "changes": {"theme": "dark"}}, {"expected_revision": 0, "changes": {"api_key": "secret"}}):
        with pytest.raises(ProtocolError):
            service.update(payload)
    assert service.get({})["revision"] == 0


@pytest.mark.parametrize("changes", [{"batch_limit": True}, {"reduce_motion": 1}, {"theme": "unknown"}])
def test_settings_bridge_refuses_wrong_scalar_types(changes):
    service = SettingsService()
    with pytest.raises(ProtocolError):
        service.update({"expected_revision": 0, "changes": changes})
    assert service.get({})["revision"] == 0


def test_task_registry_deduplicates_logical_operation_and_refuses_new_payload():
    registry = TaskRegistry(capacity=1)
    task = registry.create("synthetic", "operation-1", {"value": 1})
    assert registry.create("synthetic", "operation-1", {"value": 1}) is task
    with pytest.raises(ProtocolError) as error:
        registry.create("synthetic", "operation-1", {"value": 2})
    assert error.value.code == "operation_conflict"
    with pytest.raises(ProtocolError) as error:
        registry.create("synthetic", "operation-2", {})
    assert error.value.code == "task_capacity"


def test_cancellation_acceptance_is_distinct_from_terminal_and_terminal_cannot_revert():
    registry = TaskRegistry()
    task = registry.create("synthetic", "operation-1", {})
    registry.transition(task, "running")
    assert registry.cancel(task.task_id).state == "cancelling"
    assert task.view()["terminal"] is False
    registry.transition(task, "cancelled")
    assert task.view()["terminal"] is True
    assert registry.cancel(task.task_id).state == "cancelled"
    with pytest.raises(ProtocolError):
        registry.transition(task, "running")


def test_decisions_expire_and_reject_wrong_scope_or_replay():
    now = [10.0]
    registry = DecisionRegistry(clock=lambda: now[0])
    decision = registry.create("document-1", ("confirm", "cancel"), lifetime=5)
    with pytest.raises(ProtocolError) as error:
        registry.respond({**decision, "scope": "document-2", "option": "confirm"})
    assert error.value.code == "decision_scope_mismatch"
    assert registry.respond({**decision, "option": "confirm"})["accepted"] is True
    with pytest.raises(ProtocolError):
        registry.respond({**decision, "option": "confirm"})
    expired = registry.create("task-1", ("retry",), lifetime=5)
    now[0] = 16.0
    with pytest.raises(ProtocolError) as error:
        registry.respond({**expired, "option": "retry"})
    assert error.value.code == "decision_expired"


def test_shutdown_waits_for_stop_then_saves_once_and_is_idempotent():
    stopped = [False]
    saves = []
    coordinator = ShutdownCoordinator(stop=lambda: stopped[0], save=lambda: saves.append("save"))
    assert coordinator.request()["phase"] == "stopping"
    assert saves == []
    stopped[0] = True
    assert coordinator.poll()["can_exit"] is True
    assert coordinator.request()["can_exit"] is True
    assert saves == ["save"]


@pytest.mark.parametrize("action", ["retry", "return", "explicit_exit"])
def test_shutdown_save_failure_preserves_required_user_choice(action):
    fail = [True]
    def save():
        if fail[0]:
            raise OSError("not saved")
    coordinator = ShutdownCoordinator(stop=lambda: True, save=save)
    assert coordinator.request()["phase"] == "save_failed"
    assert coordinator.request()["can_exit"] is False
    fail[0] = False
    result = coordinator.action({"action": action})
    assert result["phase"] == ("running" if action == "return" else "ready")
    assert result["explicit_discard"] is (action == "explicit_exit")


def test_composed_service_drives_synthetic_task_from_accepted_to_completed():
    service = SyntheticApplicationService()
    bootstrap = service.dispatch("app.bootstrap", {})
    document = bootstrap["documents"][0]
    task = service.dispatch("translation.simulate", {"document_id": document["document_id"], "expected_revision": 0})
    assert task["state"] == "running"
    assert task["completed"] == 0
    events = []
    for _ in range(5):
        events.extend(service.tick(limit=200))
    finished = service.dispatch("tasks.get", {"task_id": task["task_id"], "run_id": task["run_id"]})
    assert finished["state"] == "completed"
    assert finished["completed"] == finished["total"] == 1000
    assert events[-2]["payload"]["terminal"] is True
    assert service.dispatch("documents.rows", {"document_id": document["document_id"], "offset": 999})["rows"][0]["translation"]
    assert service.tasks.get(task["task_id"]).frozen == {}


def test_late_simulation_cannot_overwrite_manual_edit_and_task_fails_explicitly():
    service = SyntheticApplicationService()
    document = service.dispatch("app.bootstrap", {})["documents"][0]
    first = service.dispatch("documents.rows", {"document_id": document["document_id"]})["rows"][0]
    task = service.dispatch("translation.simulate", {"document_id": document["document_id"], "expected_revision": 0})
    service.dispatch("documents.edit", edit_payload(document, first))
    events = service.tick()
    assert events[0]["payload"]["state"] == "failed"
    assert events[0]["payload"]["error"] == "revision_conflict"
    assert service.dispatch("documents.rows", {"document_id": document["document_id"]})["rows"][0]["translation"] == "人工译文"


def test_service_router_methods_keep_close_guard_and_do_not_start_real_work():
    service = SyntheticApplicationService()
    before = service.methods["app.bootstrap"]({})
    assert before["synthetic"] is True
    assert "translation.start" not in service.methods
    assert service.methods["app.request_close"]({})["can_exit"] is True
    with pytest.raises(ProtocolError) as error:
        service.methods["settings.update"]({"expected_revision": 0, "changes": {"theme": "dark"}})
    assert error.value.code == "app_closing"


def test_disconnect_cancels_synthetic_work_and_rejects_new_commands():
    service = SyntheticApplicationService()
    document = service.dispatch("app.bootstrap", {})["documents"][0]
    task = service.dispatch("translation.simulate", {"document_id": document["document_id"], "expected_revision": 0})
    service.disconnect()
    assert service.dispatch("tasks.get", {"task_id": task["task_id"]})["state"] == "cancelled"
    assert service.tick() == []
    with pytest.raises(ProtocolError) as error:
        service.dispatch("documents.synthetic", {"count": 1000})
    assert error.value.code == "app_closing"
