from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.subtitles.model import SubtitleDocument, TranslationInput
from gui.document_manager import DocumentManager
from gui.translation_session_manager import TranslationSessionManager, StaleOperationError, SourceConflictError
from subforge_app.progress_manager import ProgressManager, build_progress_contract
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.srt_parser import Subtitle
from subforge_app.translation_session import SessionCodecError, encode_document
from subforge_app.translation_session_store import TranslationSessionStore, SessionStoreError, SessionWriteBlocked
from subforge_app.translator import Translator, TranslateConfig, BatchConfig
from core.llm.types import APIConfig, APIError


def _document(tmp_path):
    path = tmp_path / "source.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nfirst\n\n2\n00:00:01,000 --> 00:00:02,000\nsecond\n", encoding="utf-8")
    documents = DocumentManager()
    documents.import_paths([str(path)])
    return documents, documents.get(str(path))


def _manager(tmp_path, documents, *, enabled=True):
    store = TranslationSessionStore(tmp_path / "state" / "session.json")
    return TranslationSessionManager(documents, store=store, enabled=enabled), store


@pytest.mark.parametrize("completion_state", ["deleted", "closed"])
def test_delayed_document_body_completion_rejects_removed_or_closed_manager(
    qtbot, tmp_path, monkeypatch, completion_state
):
    from PyQt5.QtCore import QCoreApplication

    documents, document = _document(tmp_path)
    seed, store = _manager(tmp_path, documents)
    document_id = seed.ensure_document(document, origin="manual")
    seed.flush()
    seed.shutdown()
    source = Path(document.path)
    source_bytes = source.read_bytes()
    restored_documents = DocumentManager()
    restored = TranslationSessionManager(restored_documents, store=store)
    restored.restore_catalog()
    held = []
    result = []
    with monkeypatch.context() as delayed:
        delayed.setattr(restored, "_submit_async",
                        lambda operation, callback: held.append((callback, operation())))
        restored.document_for_id_async(document_id, result.append)
    if completion_state == "deleted":
        restored.forget_documents([document_id], delete_checkpoint=True)
        restored.flush()
        QCoreApplication.processEvents()
    else:
        restored.shutdown()
    callback, payload = held.pop()
    callback(payload)
    assert len(result) == 1 and isinstance(result[0], StaleOperationError)
    assert restored_documents.get(document.path) is None
    with pytest.raises(KeyError):
        restored.document_for_id(document_id)
    assert document_id not in restored._records
    if completion_state == "deleted":
        assert restored.list_document_views(include_hidden=True) == ()
        catalog = store.read_catalog()
        assert catalog["documents"] == []
        assert [item["document_id"] for item in catalog["tombstones"]] == [document_id]
        assert not store.document_path(document_id).exists()
        restored.shutdown()
    assert source.read_bytes() == source_bytes


def test_queued_cached_document_completion_rejects_shutdown(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    held = []
    result = []
    with monkeypatch.context() as delayed:
        delayed.setattr(manager, "_dispatch_callback",
                        lambda callback, value: held.append((callback, value)))
        manager.document_for_id_async(document_id, result.append)
    manager.shutdown()
    callback, value = held.pop()
    callback(value)
    assert len(result) == 1 and isinstance(result[0], StaleOperationError)
    assert manager.document_for_id(document_id) is document
    assert documents.get(document.path) is document
    assert store.document_path(document_id).exists()


@pytest.mark.serial
@pytest.mark.parametrize("first_wait", [False, True])
def test_repeated_shutdown_leaves_manager_idle(qtbot, tmp_path, first_wait):
    # MainWindow.closeEvent can be accepted twice (retry timer plus the queued
    # flush completion); each accept calls shutdown(wait=False). Serial keeps
    # the real writer thread instead of the inline test dispatcher.
    documents, document = _document(tmp_path)
    manager, _store = _manager(tmp_path, documents)
    manager.ensure_document(document, origin="manual")
    manager.shutdown(wait=first_wait)
    manager.shutdown(wait=False)
    manager._writer_thread.join(timeout=5)
    assert not manager._writer_thread.is_alive()
    assert not manager.busy


def test_hidden_retained_document_can_be_explicitly_hydrated(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    seed, store = _manager(tmp_path, documents)
    document_id = seed.ensure_document(document, origin="manual")
    seed.flush()
    seed.forget_documents([document_id], delete_checkpoint=False)
    seed.flush()
    seed.shutdown()
    restored_documents = DocumentManager()
    restored = TranslationSessionManager(restored_documents, store=store)
    restored.restore_catalog()
    result = []
    restored.document_for_id_async(document_id, result.append)
    assert len(result) == 1 and not isinstance(result[0], BaseException)
    assert restored_documents.get(document.path) is result[0]
    assert restored.document_for_id(document_id) is result[0]
    assert not restored.list_document_views(include_hidden=True)[0].visible
    restored.shutdown()


def test_hidden_cached_document_remains_accessible_after_same_path_reimport(qtbot, tmp_path):
    documents, original_document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    original_id = manager.ensure_document(original_document, origin="manual")
    manager.flush()
    manager.forget_documents([original_id], delete_checkpoint=False)
    manager.flush()
    path = original_document.path
    documents.remove_paths({path})
    documents.import_paths([path])
    current_document = documents.get(path)
    assert current_document is not original_document
    current_id = manager.ensure_document(current_document, origin="manual")
    manager.set_active(current_id)
    manager.flush()

    result = []
    manager.document_for_id_async(original_id, result.append)

    assert result == [original_document]
    assert documents.get(path) is current_document
    assert manager.document_id_for_path(path) == current_id
    assert manager.document_for_id(current_id) is current_document
    assert store.read_catalog()["active_document_id"] == current_id
    views = {view.document_id: view for view in manager.list_document_views(include_hidden=True)}
    assert not views[original_id].visible and views[current_id].visible
    manager.shutdown()


@pytest.mark.parametrize("select_other_before_retry", [False, True])
def test_failed_hide_keeps_live_document_and_selection_until_explicit_retry(
    qtbot, tmp_path, monkeypatch, select_other_before_retry
):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    other_path = tmp_path / "other.srt"
    other_path.write_text(Path(document.path).read_text(encoding="utf-8"), encoding="utf-8")
    documents.import_paths([str(other_path)])
    other_document = documents.get(str(other_path))
    other_id = manager.ensure_document(other_document, origin="manual")
    manager.set_active(document_id)
    manager.flush()
    source_bytes = Path(document.path).read_bytes()
    body_bytes = store.document_path(document_id).read_bytes()
    catalog_bytes = store.session_path.read_bytes()
    original_catalog = copy.deepcopy(manager._catalog)

    with monkeypatch.context() as failing:
        def fail_write(_payload):
            raise SessionStoreError("hide disk failure")
        failing.setattr(store, "write_catalog", fail_write)
        manager.forget_documents([document_id], delete_checkpoint=False)
        with pytest.raises(SessionStoreError, match="hide disk failure"):
            manager.flush()
        views = {view.document_id: view for view in manager.list_document_views(include_hidden=True)}
        assert views[document_id].visible
        assert manager.document_for_id(document_id) is document
        assert documents.get(document.path) is document
        assert manager._catalog == original_catalog
        assert manager._catalog["active_document_id"] == document_id
        assert store.session_path.read_bytes() == catalog_bytes
        assert store.document_path(document_id).read_bytes() == body_bytes
        assert Path(document.path).read_bytes() == source_bytes

    if select_other_before_retry:
        manager.set_active(other_id)
    manager.retry_pending()
    manager.flush()
    views = {view.document_id: view for view in manager.list_document_views(include_hidden=True)}
    assert not views[document_id].visible
    expected_active = other_id if select_other_before_retry else None
    assert manager._catalog["active_document_id"] == expected_active
    assert store.read_catalog()["active_document_id"] == expected_active
    assert manager.document_for_id(document_id) is document
    assert documents.get(document.path) is document
    assert store.document_path(document_id).read_bytes() == body_bytes
    assert Path(document.path).read_bytes() == source_bytes
    manager.shutdown()


def test_initial_catalog_and_document_have_one_working_authority(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    assert manager.document_for_id(document_id) is document
    assert store.read_catalog()["documents"][0]["document_id"] == document_id
    assert "target_ids" not in store.read_catalog()["documents"][0]
    manager.shutdown()


def test_failed_initial_catalog_is_a_flush_barrier_until_explicit_retry(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    original = store.write_catalog
    monkeypatch.setattr(store, "write_catalog", lambda _payload: (_ for _ in ()).throw(SessionStoreError("disk full")))
    document_id = manager.ensure_document(document, origin="manual")
    with pytest.raises(SessionStoreError, match="disk full"):
        manager.flush()
    assert manager.last_error
    monkeypatch.setattr(store, "write_catalog", original)
    manager.retry_pending(document_id)
    manager.flush()
    assert store.read_document(document_id)["document_id"] == document_id
    manager.shutdown()


def test_disabled_resume_prepares_memory_and_rejects_finished_sink(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents, enabled=False)
    document_id = manager.ensure_document(document, origin="manual")
    snapshot = TranslationRunSnapshot.capture(resume_enabled=False)
    binding, = manager.prepare_operations([document_id], {document_id: TranslationInput.from_document(document)}, snapshot, "translate")
    sink = manager.sink_for(binding)
    assert not sink.commit_chunk(binding, {1: "one"}, batch_index=0, target_ids=[1]).saved
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    with pytest.raises(StaleOperationError):
        sink.commit_chunk(binding, {2: "two"})
    assert not store.session_path.exists()
    manager.shutdown()


def test_running_resume_permission_is_frozen(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    binding, = manager.prepare_operations([document_id], {document_id: TranslationInput.from_document(document)}, TranslationRunSnapshot.capture(), "translate")
    manager.set_enabled(False)
    sink = manager.sink_for(binding)
    assert sink.commit_chunk(binding, {1: "one"}, batch_index=0, target_ids=[1, 2]).saved
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    assert store.read_document(document_id)["translations"]["raw"] == {"1": "one"}
    manager.shutdown()


def test_live_checkpoint_and_metadata_keep_running_until_stop(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    try:
        document_id = manager.ensure_document(document, origin="whisper")
        binding, = manager.prepare_operations(
            [document_id], {document_id: TranslationInput.from_document(document)},
            TranslationRunSnapshot.capture(), "continue",
        )
        manager.mark_operations_running([binding])
        sink = manager.sink_for(binding)
        sink.commit_chunk(binding, {1: "one"}, batch_index=0, target_ids=[1, 2])
        view, = manager.list_document_views()
        assert view.status == "running"
        assert view.saved_count == 1
        assert store.read_catalog()["documents"][0]["status"] == "running"

        manager.set_media_refs(
            document_id, source_video_path="synthetic.mp4",
            submission_record_id="", video_link_state="linked",
            last_media_size=None, last_media_mtime_ns=None,
        )
        manager.flush()
        assert manager.list_document_views()[0].status == "running"

        sink.finish_operation(binding, status="stopped", missing_ids=[2])
        # Physical cleanup can lag behind a real pause; ownership alone must
        # never turn a finished operation back into a running one.
        assert manager.list_document_views()[0].status == "paused"
        assert manager.list_document_views()[0].saved_count == 1
        manager.operations_cleaned([binding])
        manager.flush()
        assert manager.list_document_views()[0].status == "paused"
    finally:
        manager.shutdown()


def test_interrupted_running_checkpoint_restores_as_paused(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    try:
        document_id = manager.ensure_document(document, origin="whisper")
        binding, = manager.prepare_operations(
            [document_id], {document_id: TranslationInput.from_document(document)},
            TranslationRunSnapshot.capture(), "continue",
        )
        manager.sink_for(binding).commit_chunk(
            binding, {1: "one"}, batch_index=0, target_ids=[1, 2],
        )
        assert store.read_document(document_id)["operation"]["state"] == "running"
    finally:
        manager.shutdown()

    restored = TranslationSessionManager(DocumentManager(), store=store)
    try:
        restored.restore_catalog()
        assert restored.list_document_views()[0].status == "paused"
        # Checking source identity before hydration must also keep it paused.
        checked = []
        restored.check_source_identity_async(document_id, checked.append)
        assert checked[0].status == "paused"
        received = []
        restored.document_for_id_async(document_id, received.append)
        assert received[0].translations == {1: "one"}
        assert restored.list_document_views()[0].status == "paused"
        assert restored.operation_for_document(document_id)["pause_reason"] == "previous_run_interrupted"
    finally:
        restored.shutdown()


def test_selected_retranslate_does_not_count_old_translations_as_new_success(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    document.raw_translations.update({1: "old one", 2: "old two"})
    document.translations.update({1: "old one", 2: "old two"})
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document, selected_ids=[1, 2])},
        TranslationRunSnapshot.capture(), "selected_retranslate")
    sink = manager.sink_for(binding)
    sink.commit_chunk(binding, {1: "new one"}, batch_index=0, target_ids=[1, 2])
    saved = store.read_document(document_id)
    assert saved["translations"]["raw"] == {"1": "new one", "2": "old two"}
    assert saved["operation"]["missing_ids"] == [2]
    assert saved["operation"]["completed_batches"] == []
    assert document.raw_translations == {1: "old one", 2: "old two"}
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    manager.shutdown()


def test_progress_rejects_bool_version_and_duplicate_canonical_ids():
    state = ProgressManager().to_state()
    state["version"] = True
    with pytest.raises(ValueError):
        ProgressManager.from_state(state)
    state = ProgressManager().to_state()
    state["batches"] = {"0": {"translations": {3: "first", "3": "second"}, "sequence": 0}}
    with pytest.raises(ValueError, match="duplicate"):
        ProgressManager.from_state(state)


def test_document_codec_rejects_foreign_plan_and_completed_index(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    payload = store.read_document(document_id)
    payload["operation"]["target_ids"] = [1, 2]
    payload["operation"]["batch_plan"] = [[999]]
    with pytest.raises(SessionCodecError):
        encode_document(payload)
    payload["operation"]["batch_plan"] = [[1, 2]]
    payload["operation"]["completed_batches"] = [1]
    with pytest.raises(SessionCodecError):
        encode_document(payload)
    manager.shutdown()


def test_unsafe_ancestor_precedes_read_and_quarantine(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "session.json"
    path.write_text("damaged", encoding="utf-8")
    store = TranslationSessionStore(path)
    monkeypatch.setattr(store, "_has_link_ancestor", lambda _path: True)
    with pytest.raises(SessionWriteBlocked):
        store.write_catalog({})
    assert path.read_text(encoding="utf-8") == "damaged"
    assert list(state.glob("*.recovery-*.json")) == []


def test_recursive_success_is_committed_before_next_api_and_survives_stop(monkeypatch):
    events = []
    class Sink:
        def commit_chunk(self, binding, delta, **options):
            events.append(("saved", dict(delta), options))
    translator = Translator(APIConfig(), TranslateConfig(), checkpoint_sink=Sink(), operation_binding="binding")
    translator._checkpoint_batch_ids = {0: [1, 2]}
    subtitles = [Subtitle(1, "00:00:00,000", "00:00:01,000", "first"),
                 Subtitle(2, "00:00:01,000", "00:00:02,000", "second")]
    def request(_all, batch, _context, _index, _total):
        ids = [item.id for item in batch]
        events.append(("api", ids))
        if len(ids) == 2:
            return None
        if ids == [1]:
            return {"translations": {1: "one"}}
        translator._stop_flag = True
        return None
    monkeypatch.setattr(translator, "_translate_sub_batch", request)
    monkeypatch.setattr(translator, "_wait_before_split", lambda _label: None)
    result = translator._translate_batch_with_split_fallback(subtitles, subtitles, {}, 0, 1)
    assert result["translations"] == {1: "one"}
    assert [event[0] for event in events] == ["api", "api", "saved", "api"]
    assert events[2][2]["target_ids"] == [1, 2]
    assert not events[2][2]["completed"]


def test_checkpoint_failure_keeps_result_and_prevents_next_api(monkeypatch):
    calls = []
    class Sink:
        def commit_chunk(self, *_args, **_options):
            raise SessionStoreError("disk full")
    translator = Translator(APIConfig(), TranslateConfig(), checkpoint_sink=Sink(), operation_binding="binding")
    subtitles = [Subtitle(1, "00:00:00,000", "00:00:01,000", "first"),
                 Subtitle(2, "00:00:01,000", "00:00:02,000", "second")]
    def request(_all, batch, *_args):
        calls.append([item.id for item in batch])
        return None if len(batch) == 2 else {"translations": {batch[0].id: "saved in memory"}}
    monkeypatch.setattr(translator, "_translate_sub_batch", request)
    monkeypatch.setattr(translator, "_wait_before_split", lambda _label: None)
    with pytest.raises(SessionStoreError):
        translator._translate_batch_with_split_fallback(subtitles, subtitles, {}, 0, 1)
    assert calls == [[1, 2], [1]]
    assert translator.committed_translations == {1: "saved in memory"}


def test_progress_only_resume_excludes_latest_context_ids_from_api(monkeypatch):
    subtitles = [Subtitle(index, "00:00:00,000", "00:00:01,000", f"line {index}") for index in range(1, 9)]
    config = TranslateConfig(batch=BatchConfig(mode="fixed_count", max_count=4))
    api = APIConfig()
    progress = ProgressManager(build_progress_contract(subtitles, config, api_config=api))
    progress.save_batch(1, {index: f"latest {index}" for index in range(3, 9)})
    translator = Translator(api, config, progress=progress)
    calls = []
    def request(_all, batch, *_args):
        calls.append([subtitle.id for subtitle in batch])
        return {"translations": {subtitle.id: f"fresh {subtitle.id}" for subtitle in batch}}
    monkeypatch.setattr(translator, "_translate_sub_batch", request)
    result = translator.translate(subtitles)
    assert calls == [[1, 2]]
    assert result[3] == "latest 3"
    assert progress.get_all_translations()[4] == "latest 4"


@pytest.mark.parametrize("action", ["translate", "retranslate", "selected_retranslate"])
def test_prepare_and_failed_operation_preserve_translation_provenance(qtbot, tmp_path, action):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "old one", 2: "old two"}
    document.translations = dict(document.raw_translations)
    document.translation_fingerprint = TranslationRunSnapshot.capture().semantic_fingerprint
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    original = copy.deepcopy(store.read_document(document_id)["translations"])
    config = TranslateConfig(target_lang="Japanese")
    snapshot = TranslationRunSnapshot.capture(translate_config=config)
    selected = [1] if action == "selected_retranslate" else None
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document, selected_ids=selected)}, snapshot, action)
    assert store.read_document(document_id)["translations"] == original
    manager.sink_for(binding).finish_operation(binding, status="error", missing_ids=selected or [1, 2], error_summary="synthetic API failure")
    assert store.read_document(document_id)["translations"] == original
    manager.shutdown()


def test_partial_new_results_mark_mixed_provenance_after_durable_commit(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "old one", 2: "old two"}
    document.translations = dict(document.raw_translations)
    original_fingerprint = TranslationRunSnapshot.capture().semantic_fingerprint
    document.translation_fingerprint = original_fingerprint
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    snapshot = TranslationRunSnapshot.capture(translate_config=TranslateConfig(target_lang="Japanese"))
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document, selected_ids=[1])}, snapshot, "selected_retranslate")
    sink = manager.sink_for(binding)
    sink.commit_chunk(binding, {1: "new one"}, batch_index=0, target_ids=[1], completed=True)
    saved = store.read_document(document_id)["translations"]
    assert saved["raw"]["2"] == "old two"
    assert saved["mixed_source"]
    assert set(saved["config_fingerprints"]) == {original_fingerprint, snapshot.semantic_fingerprint}
    sink.finish_operation(binding, status="success")
    manager.shutdown()


def test_removed_context_invalidates_old_plan_and_keeps_generation_monotonic(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    snapshot = TranslationRunSnapshot.capture()
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document, selected_ids=[1])}, snapshot, "selected_retranslate")
    sink = manager.sink_for(binding)
    sink.commit_chunk(binding, {2: "context revision"}, batch_index=0, target_ids=[1])
    sink.finish_operation(binding, status="stopped", missing_ids=[1])
    assert document.delete_rows([1]) == 1
    manager.update_document(document_id, document, reason="structure_edit")
    manager.flush()
    saved = store.read_document(document_id)
    assert saved["operation"]["batch_plan"] == []
    assert saved["operation"]["progress_state"]["batches"] == {}
    next_binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document)}, TranslationRunSnapshot.capture(), "continue")
    assert next_binding.generation > binding.generation
    manager.sink_for(next_binding).finish_operation(next_binding, status="stopped", missing_ids=[1])
    manager.shutdown()


def test_export_failure_restores_separately_from_completed_translation(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document)}, TranslationRunSnapshot.capture(), "translate")
    sink = manager.sink_for(binding)
    sink.commit_chunk(binding, {1: "one", 2: "two"}, batch_index=0, target_ids=[1, 2], completed=True)
    sink.finish_operation(binding, status="success")
    policy = {"auto_export": True, "package_export": False, "output_dir": str(tmp_path), "filename_mode": "both"}
    manager.update_export_state(document_id, "failed", committed_paths=[str(tmp_path / "first.srt")], output_policy=policy, error_summary="second output failed")
    manager.flush()
    saved_export = manager.export_state_for_document(document_id)
    assert manager.list_document_views()[0].status == "completed"
    assert manager.list_document_views()[0].export_status == "failed"
    manager.shutdown()
    restored = TranslationSessionManager(DocumentManager(), store=store)
    restored.restore_catalog()
    received = []
    restored.document_for_id_async(document_id, received.append)
    assert received and not isinstance(received[0], BaseException)
    assert restored.export_state_for_document(document_id) == saved_export
    assert restored.list_document_views()[0].status == "completed"
    assert restored.list_document_views()[0].export_error == "second output failed"
    # Restore publishes state only; no exporter exists in the restore chain.
    assert not (tmp_path / "first.srt").exists()
    restored.shutdown()


def test_export_metadata_write_failure_is_retried_by_flush_barrier(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    original = store.write_document
    monkeypatch.setattr(store, "write_document", lambda _value: (_ for _ in ()).throw(SessionStoreError("export status disk full")))
    manager.update_export_state(document_id, "succeeded", committed_paths=["output.srt"])
    with pytest.raises(SessionStoreError, match="disk full"):
        manager.flush()
    monkeypatch.setattr(store, "write_document", original)
    manager.retry_pending(document_id)
    manager.flush()
    assert store.read_document(document_id)["export_state"]["committed_paths"] == ["output.srt"]
    manager.shutdown()


def test_retained_catalog_management_keeps_ephemeral_work_and_selection(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    saved_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    manager.shutdown()
    original = store.session_path.read_bytes()
    live_documents, live_document = _document(tmp_path)
    disabled = TranslationSessionManager(live_documents, store=store, enabled=False)
    live_id = disabled.ensure_document(live_document, origin="manual")
    disabled.set_active(live_id)
    results = []
    disabled.load_retained_catalog_async(results.append)
    assert results and not isinstance(results[0], BaseException)
    views = {view.document_id: view for view in disabled.list_document_views(include_hidden=True)}
    assert views[live_id].visible and not views[saved_id].visible
    assert disabled.document_for_id(live_id) is live_document
    assert disabled.document_id_for_path(live_document.path) == live_id
    assert store.session_path.read_bytes() == original
    assert not disabled.enabled
    disabled.shutdown()


def test_partial_resume_preserves_operation_scope_and_requests_only_missing(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    config = TranslateConfig(batch=BatchConfig(mode="fixed_count", max_count=2))
    snapshot = TranslationRunSnapshot.capture(translate_config=config)
    binding, = manager.prepare_operations([document_id], {document_id: TranslationInput.from_document(document)}, snapshot, "translate")
    sink = manager.sink_for(binding)
    sink.commit_chunk(binding, {1: "one"}, batch_index=0, target_ids=[1, 2], completed=False)
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    manager.shutdown()
    restored_documents = DocumentManager()
    restored = TranslationSessionManager(restored_documents, store=store)
    restored.restore_catalog()
    results = []
    restored.document_for_id_async(document_id, results.append)
    from PyQt5.QtCore import QCoreApplication
    QCoreApplication.processEvents()
    assert results
    next_snapshot = TranslationRunSnapshot.capture(translate_config=config)
    next_binding, = restored.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(results[0], selected_ids=[2])},
        next_snapshot, "continue")
    task = restored.prepared_input_for(document_id)
    assert task.selected_ids is None
    assert task.operation_target_ids == (1, 2)
    assert next_binding.generation > binding.generation
    calls = []
    translator = Translator(next_snapshot.api_config, next_snapshot.translate_config,
        glossary=next_snapshot.glossary, proper_noun_manager=next_snapshot.proper_noun_manager,
        detect_texts=task.detect_texts,
        progress=restored.progress_for(next_binding),
        existing_translations=task.existing_translations,
        checkpoint_sink=restored.sink_for(next_binding), operation_binding=next_binding)
    def request(_all, batch, *_args):
        calls.append([item.id for item in batch])
        assert store.read_document(document_id)["translations"]["raw"]["1"] == "one"
        return {"translations": {item.id: "two" for item in batch}}
    monkeypatch.setattr(translator, "_translate_sub_batch", request)
    result = translator.translate(list(task.subtitles), selected_ids=task.selected_ids)
    assert calls == [[2]]
    assert result == {1: "one", 2: "two"}
    restored.sink_for(next_binding).finish_operation(next_binding, status="success")
    restored.shutdown()


@pytest.mark.serial
def test_real_writer_restores_document_only_on_gui_thread(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    manager.shutdown()
    restored_documents = DocumentManager()
    restored = TranslationSessionManager(restored_documents, store=store)
    restored.restore_catalog()
    gui_thread = threading.get_ident()
    publication_threads = []
    original = restored_documents.restore_document
    def publish(*args, **kwargs):
        publication_threads.append(threading.get_ident())
        return original(*args, **kwargs)
    monkeypatch.setattr(restored_documents, "restore_document", publish)
    result = []
    restored.document_for_id_async(document_id, result.append)
    qtbot.waitUntil(lambda: bool(result))
    assert publication_threads == [gui_thread]
    assert result[0] is restored_documents.get(document.path)
    restored.shutdown()


@pytest.mark.serial
def test_real_writer_failure_is_a_flush_barrier_and_explicit_retry(qtbot, tmp_path, monkeypatch):
    documents, document = _document(tmp_path)
    manager, store = _manager(tmp_path, documents)
    original = store.write_catalog
    attempts = []
    def fail(payload):
        attempts.append(payload)
        raise SessionStoreError("synthetic disk failure")
    monkeypatch.setattr(store, "write_catalog", fail)
    document_id = manager.ensure_document(document, origin="manual")
    with pytest.raises(SessionStoreError, match="synthetic disk failure"):
        manager.flush()
    assert len(attempts) == 1
    assert manager.document_for_id(document_id) is document
    monkeypatch.setattr(store, "write_catalog", original)
    manager.retry_pending(document_id)
    manager.flush()
    assert store.read_catalog()["documents"][0]["document_id"] == document_id
    manager.shutdown()


@pytest.mark.serial
@pytest.mark.skipif(os.name != "nt", reason="requires a real Windows junction")
def test_real_ancestor_junction_blocks_read_write_and_quarantine(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    (target / "documents").mkdir()
    from subforge_app.translation_session import new_document_id
    document_id = new_document_id()
    session = target / "session.json"
    body = target / "documents" / f"{document_id}.json"
    session.write_text("damaged catalog", encoding="utf-8")
    body.write_text("damaged body", encoding="utf-8")
    junction = tmp_path / "declared"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        pytest.skip("junction creation is unavailable on this host")
    try:
        store = TranslationSessionStore(junction / "session.json")
        with pytest.raises(SessionWriteBlocked):
            store.read_catalog()
        with pytest.raises(SessionWriteBlocked):
            store.read_document(document_id)
        fresh = TranslationSessionStore(junction / "session.json")
        with pytest.raises(SessionWriteBlocked):
            fresh.write_catalog({})
        assert not fresh._quarantine(junction / "session.json", "catalog")
        assert session.read_text(encoding="utf-8") == "damaged catalog"
        assert body.read_text(encoding="utf-8") == "damaged body"
        assert list(target.glob("*.recovery-*.json")) == []
        assert list((target / "documents").glob("*.recovery-*.json")) == []
    finally:
        os.rmdir(junction)


@pytest.mark.serial
def test_new_interpreter_restores_structure_raw_and_display_without_network(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    state = document.export_work_state()
    state["cues"][1]["id"] = 7
    state["cues"][0]["baseline_text"] = "first baseline"
    state["cues"][1]["baseline_text"] = "second baseline"
    state["structure_edited"] = True
    state["raw_translations"] = {"1": "latest raw one", "7": "latest raw seven"}
    state["translations"] = {"1": "display one", "7": "display seven"}
    document.restore_work_state(state)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.set_active(document_id)
    manager.flush()
    manager.shutdown()
    script = """
import json, sys
from PyQt5.QtCore import QCoreApplication, QTimer
from gui.document_manager import DocumentManager
from gui.translation_session_manager import TranslationSessionManager
from subforge_app.translation_session_store import TranslationSessionStore
def prohibit_network(event, args):
    if event.startswith('socket.'):
        raise AssertionError('restore attempted network access')
sys.addaudithook(prohibit_network)
app = QCoreApplication([])
documents = DocumentManager()
manager = TranslationSessionManager(documents, store=TranslationSessionStore(sys.argv[1]))
catalog = manager.restore_catalog()
def done(value):
    if isinstance(value, BaseException):
        raise value
    print('RESTORED:' + json.dumps({'active': catalog.active_document_id, 'work': value.export_work_state()}, ensure_ascii=False))
    manager.shutdown()
    app.quit()
manager.document_for_id_async(sys.argv[2], done)
QTimer.singleShot(10000, app.quit)
app.exec()
"""
    result = subprocess.run([sys.executable, "-c", script, str(store.session_path), document_id],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True,
        encoding="utf-8", timeout=20, check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert result.returncode == 0, result.stderr
    payload = json.loads(next(line[len("RESTORED:"):] for line in result.stdout.splitlines()
                              if line.startswith("RESTORED:")))
    assert payload["active"] == document_id
    assert [cue["id"] for cue in payload["work"]["cues"]] == [1, 7]
    assert payload["work"]["structure_edited"]
    assert payload["work"]["raw_translations"] == {"1": "latest raw one", "7": "latest raw seven"}
    assert payload["work"]["translations"] == {"1": "display one", "7": "display seven"}


def _two_file_batch(tmp_path, *, max_workers=1):
    from gui.worker import BatchTranslateWorker
    documents, first = _document(tmp_path)
    second_path = tmp_path / "second.srt"
    second_path.write_text(Path(first.path).read_text(encoding="utf-8"), encoding="utf-8")
    documents.import_paths([str(second_path)])
    second = documents.get(str(second_path))
    manager, store = _manager(tmp_path, documents)
    ids = tuple(manager.ensure_document(document, origin="manual") for document in (first, second))
    config = TranslateConfig(batch=BatchConfig(mode="fixed_count", max_count=1))
    snapshot = TranslationRunSnapshot.capture(translate_config=config)
    bindings = manager.prepare_operations(ids,
        {value: TranslationInput.from_document(document) for value, document in zip(ids, (first, second))},
        snapshot, "translate")
    worker = BatchTranslateWorker([first.path, second.path], snapshot=snapshot, max_workers=max_workers,
        task_inputs={document.path: manager.prepared_input_for(value)
                     for value, document in zip(ids, (first, second))},
        progress_cache={document.path: manager.progress_for(binding)
                        for document, binding in zip((first, second), bindings)},
        checkpoint_sinks={document.path: manager.sink_for(binding)
                          for document, binding in zip((first, second), bindings)},
        operation_bindings={document.path: binding for document, binding in zip((first, second), bindings)})
    manager.mark_operations_running(bindings)
    return manager, store, ids, bindings, worker


@pytest.mark.serial
@pytest.mark.parametrize("pause_point", ["pending", "submitted", "owner_wait", "request_return"])
def test_real_batch_file_pause_preserves_other_owner_and_durable_missing_resume(
        qtbot, tmp_path, monkeypatch, pause_point):
    from gui.worker import BatchTranslateWorker
    manager, store, ids, bindings, worker = _two_file_batch(tmp_path)
    a_path, b_path = worker.srt_paths
    a_entered, b_entered, release = threading.Event(), threading.Event(), threading.Event()
    requests = []
    request_lock = threading.Lock()
    original_file = worker._translate_one_file

    def translate_file(task, *args, **kwargs):
        if pause_point == "submitted" and task.path == a_path:
            a_entered.set()
            assert release.wait(10), "test did not release the submitted file"
        return original_file(task, *args, **kwargs)

    monkeypatch.setattr(worker, "_translate_one_file", translate_file)

    def request(translator, _all, batch, *_args):
        owner = translator.operation_binding.document_id
        if pause_point == "owner_wait" and owner == ids[0]:
            assert b_entered.wait(10), "other owner never acquired the limiter"
        with translator._client.request_limiter.slot(lambda: translator._stop_flag):
            with request_lock:
                requests.append((owner, tuple(item.id for item in batch)))
            if owner == ids[1] and batch[0].id == 1:
                b_entered.set()
                if pause_point != "request_return":
                    assert release.wait(10), "test did not release the other file"
            if owner == ids[0] and pause_point == "request_return" and batch[0].id == 1:
                a_entered.set()
                assert release.wait(10), "test did not release the returning request"
            return {"translations": {item.id: f"translated {item.id}" for item in batch}}

    monkeypatch.setattr(Translator, "_translate_sub_batch", request)
    if pause_point == "pending":
        worker.request_pause_paths([a_path])
        assert a_path not in worker._pending_paths
    # No GUI batch callback is connected. The durable sink must stand alone.
    worker.start()
    try:
        if pause_point == "submitted":
            assert a_entered.wait(10)
            worker.request_pause_paths([a_path])
        elif pause_point == "owner_wait":
            assert b_entered.wait(10)
            def a_is_waiting():
                with worker._request_limiter._condition:
                    return any(ticket[0] == a_path for ticket in worker._request_limiter._waiting)
            qtbot.waitUntil(a_is_waiting, timeout=10000)
            worker.request_pause_paths([a_path])
        elif pause_point == "request_return":
            assert a_entered.wait(10)
            worker.request_pause_paths([a_path])
        assert not worker._request_limiter._stopped
        assert not worker._cancel_requested
    finally:
        release.set()
        assert worker.wait(10000), "real batch failed to finish physical cleanup"
    manager.operations_cleaned(bindings)
    manager.flush()
    assert worker.file_results[a_path]["status"] == "stopped"
    assert worker.file_results[b_path]["status"] == "success"
    saved = store.read_document(ids[0])
    expected = {"1": "translated 1"} if pause_point == "request_return" else {}
    assert saved["translations"]["raw"] == expected
    assert saved["operation"]["missing_ids"] == ([2] if expected else [1, 2])
    assert store.read_document(ids[1])["translations"]["raw"] == {"1": "translated 1", "2": "translated 2"}
    if not expected:
        assert all(owner != ids[0] for owner, _batch in requests)
    manager.shutdown()

    restored = TranslationSessionManager(DocumentManager(), store=store)
    restored.restore_catalog()
    results = []
    restored.document_for_id_async(ids[0], results.append)
    qtbot.waitUntil(lambda: bool(results), timeout=10000)
    assert not isinstance(results[0], BaseException)
    snapshot = TranslationRunSnapshot.capture(translate_config=worker.snapshot.translate_config)
    binding, = restored.prepare_operations([ids[0]],
        {ids[0]: TranslationInput.from_document(results[0])}, snapshot, "continue")
    resumed_requests = []
    def resume_request(_translator, _all, batch, *_args):
        resumed_requests.extend(item.id for item in batch)
        return {"translations": {item.id: f"resumed {item.id}" for item in batch}}
    monkeypatch.setattr(Translator, "_translate_sub_batch", resume_request)
    resumed = BatchTranslateWorker([a_path], snapshot=snapshot,
        task_inputs={a_path: restored.prepared_input_for(ids[0])},
        progress_cache={a_path: restored.progress_for(binding)},
        checkpoint_sinks={a_path: restored.sink_for(binding)}, operation_bindings={a_path: binding})
    restored.mark_operations_running([binding])
    resumed.start()
    try:
        assert resumed.wait(10000)
        assert resumed.file_results[a_path]["status"] == "success"
        assert resumed_requests == saved["operation"]["missing_ids"]
    finally:
        if resumed.isRunning():
            resumed.request_stop()
            resumed.wait(10000)
        restored.operations_cleaned([binding])
        restored.shutdown()


@pytest.mark.serial
def test_real_batch_closing_registry_and_deferred_hide_keep_last_verified_result(qtbot, tmp_path, monkeypatch):
    from gui.translation_tasks import TranslationTaskRegistry
    manager, store, ids, bindings, worker = _two_file_batch(tmp_path, max_workers=2)
    a_path, b_path = worker.srt_paths
    registry = TranslationTaskRegistry()
    task = registry.try_start("batch", ids, {value: 1 for value in ids}, snapshot=worker.snapshot)
    assert registry.attach_worker(task, worker)
    registry.begin_closing()
    assert not registry.accept_event(task.run_id, ids[0], 1)
    entered, release = threading.Event(), threading.Event()
    def request(translator, _all, batch, *_args):
        if translator.operation_binding.document_id == ids[0] and batch[0].id == 1:
            entered.set()
            assert release.wait(10)
        return {"translations": {item.id: f"verified {item.id}" for item in batch}}
    monkeypatch.setattr(Translator, "_translate_sub_batch", request)
    worker.start()
    try:
        assert entered.wait(10)
        assert manager.forget_documents([ids[0]]) == (ids[0],)
        worker.request_pause_paths([a_path])
        release.set()
        assert worker.wait(10000)
        manager.flush()
        # Business completion is insufficient: registry cleanup owns removal.
        assert next(view for view in manager.list_document_views() if view.document_id == ids[0]).visible
        assert store.read_document(ids[0])["translations"]["raw"] == {"1": "verified 1"}
        assert store.read_document(ids[1])["translations"]["raw"] == {"1": "verified 1", "2": "verified 2"}
        assert registry.cleanup(task, worker)
        manager.operations_cleaned(bindings)
        manager.flush()
        assert not next(view for view in manager.list_document_views(include_hidden=True)
                        if view.document_id == ids[0]).visible
        assert store.read_document(ids[0])["translations"]["raw"] == {"1": "verified 1"}
    finally:
        release.set()
        if worker.isRunning():
            worker.request_stop()
            worker.wait(10000)
        manager.operations_cleaned(bindings)
        manager.shutdown()


def test_full_retranslation_start_publication_retains_early_new_checkpoint(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "old one", 2: "old two"}
    document.translations = dict(document.raw_translations)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    binding, = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document)}, TranslationRunSnapshot.capture(), "retranslate")
    manager.mark_operations_running([binding])
    sink = manager.sink_for(binding)
    # Simulate an API returning before QThread.start returns to the caller.
    sink.commit_chunk(binding, {1: "new one"}, batch_index=0, target_ids=[1, 2])
    manager.operations_started([binding])
    manager.flush()
    assert store.read_document(document_id)["translations"]["raw"] == {"1": "new one"}
    assert store.read_document(document_id)["operation"]["missing_ids"] == [2]
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    manager.operations_cleaned([binding])
    manager.shutdown()


def test_failed_retranslation_start_keeps_prior_saved_result(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "old one", 2: "old two"}
    document.translations = dict(document.raw_translations)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    bindings = manager.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document)}, TranslationRunSnapshot.capture(), "retranslate")
    manager.mark_operations_running(bindings)
    manager.cancel_prepared_operations_async(bindings)
    manager.operations_cleaned(bindings)
    manager.flush()
    assert store.read_document(document_id)["translations"]["raw"] == {"1": "old one", "2": "old two"}
    manager.shutdown()


@pytest.mark.serial
def test_large_document_codec_hash_and_slow_store_stay_on_writer_with_lazy_restore(qtbot, tmp_path, monkeypatch):
    from PyQt5.QtCore import QTimer
    import gui.translation_session_manager as manager_module
    import subforge_app.translation_session as codec_module
    documents, document = _document(tmp_path)
    state = document.export_work_state()
    state["cues"] = [{"id": index, "start": "00:00:00,000", "end": "00:00:01,000",
                      "baseline_text": f"source {index}", "processed_text": f"source {index}"}
                     for index in range(1, 50001)]
    document.restore_work_state(state)
    second_path = tmp_path / "small.srt"
    second_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nsmall\n", encoding="utf-8")
    documents.import_paths([str(second_path)])
    manager, store = _manager(tmp_path, documents)
    gui_thread = threading.get_ident()
    observed = []
    def observe(module, name):
        original = getattr(module, name)
        def wrapped(*args, **kwargs):
            observed.append((name, threading.get_ident()))
            return original(*args, **kwargs)
        monkeypatch.setattr(module, name, wrapped)
    observe(manager_module, "encode_document")
    observe(manager_module, "timeline_digest")
    observe(manager_module, "_sha256_file")
    observe(codec_module, "timeline_digest")
    entered, release = threading.Event(), threading.Event()
    original_write = store.write_document
    def slow_write(payload):
        observed.append(("write_document", threading.get_ident()))
        if len(payload["subtitles"]["cues"]) == 50000 and not release.is_set():
            entered.set()
            assert release.wait(10), "GUI did not release the synthetic slow disk"
        return original_write(payload)
    monkeypatch.setattr(store, "write_document", slow_write)
    first_id = manager.ensure_document(document, origin="manual")
    second_id = manager.ensure_document(documents.get(str(second_path)), origin="manual")
    manager.set_active(first_id)
    try:
        assert entered.wait(10)
        responsive = []
        QTimer.singleShot(0, lambda: responsive.append(True))
        qtbot.waitUntil(lambda: bool(responsive), timeout=10000)
    finally:
        release.set()
    manager.flush()
    document.subtitles[0].text = "edited source"
    manager.update_document(first_id, document, reason="structure_edit")
    manager.flush()
    saved = manager._submit_wait(lambda: store.read_document(first_id))
    assert saved["subtitles"]["cues"][0]["processed_text"] == "edited source"
    manager.shutdown()
    assert observed and all(thread != gui_thread for _name, thread in observed)

    hydrated = []
    original_read = store.read_document
    def read_document(document_id):
        assert threading.get_ident() != gui_thread
        hydrated.append(document_id)
        return original_read(document_id)
    monkeypatch.setattr(store, "read_document", read_document)
    restored = TranslationSessionManager(DocumentManager(), store=store)
    catalog = []
    restored.restore_catalog_async(catalog.append)
    qtbot.waitUntil(lambda: bool(catalog), timeout=10000)
    assert catalog[0].active_document_id == first_id
    assert hydrated == []
    assert {view.document_id for view in restored.list_document_views()} == {first_id, second_id}
    results = []
    restored.document_for_id_async(first_id, results.append)
    qtbot.waitUntil(lambda: bool(results), timeout=10000)
    assert not isinstance(results[0], BaseException)
    assert len(results[0].subtitles) == 50000
    assert hydrated == [first_id]
    restored.shutdown()


@pytest.mark.serial
def test_http_failure_checkpoint_excludes_raw_response_and_credential_sentinels(qtbot, tmp_path, monkeypatch):
    manager, store, ids, bindings, worker = _two_file_batch(tmp_path)
    sentinels = ("main-key-sentinel", "backup-key-sentinel", "provider-map-key-sentinel",
                 "github-token-sentinel", "cookie-sentinel", "query-key-sentinel",
                 "raw-response-sentinel")
    raw_error = ("HTTP failed https://example.invalid/api?key=query-key-sentinel "
                 "Cookie: cookie-sentinel " + " ".join(sentinels))
    def request(_translator, *_args):
        raise APIError(raw_error)
    monkeypatch.setattr(Translator, "_translate_sub_batch", request)
    worker.start()
    try:
        assert worker.wait(10000)
        manager.operations_cleaned(bindings)
        manager.flush()
        for path in store.session_path.parent.rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            assert all(sentinel not in text for sentinel in sentinels)
        assert all(store.read_document(value)["operation"]["last_error"].startswith("APIError:") for value in ids)
        assert all(raw_error in result["error"] for result in worker.file_results.values())
    finally:
        if worker.isRunning():
            worker.request_stop()
            worker.wait(10000)
        manager.operations_cleaned(bindings)
        manager.shutdown()


@pytest.mark.parametrize("source_change", ["replaced", "missing"])
def test_cached_document_source_preflight_requires_identity_bound_confirmation(qtbot, tmp_path, source_change):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "saved one"}
    document.translations = dict(document.raw_translations)
    manager, store = _manager(tmp_path, documents)
    document_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    original = store.read_document(document_id)
    body_path = store.session_path.parent / "documents" / f"{document_id}.json"
    durable_bytes = body_path.read_bytes()
    source = Path(document.path)
    if source_change == "replaced":
        source.write_text("1\n00:00:00,000 --> 00:00:01,000\nreplacement source\n", encoding="utf-8")
    else:
        source.unlink()
    cached = []
    manager.document_for_id_async(document_id, cached.append)
    assert cached == [document]
    views = []
    manager.check_source_identity_async(document_id, views.append)
    view, = views
    assert not isinstance(view, BaseException)
    assert view.source_conflict
    assert view.source_missing == (source_change == "missing")
    assert view.source_changed == (source_change == "replaced")
    assert view.source_check_token
    assert body_path.read_bytes() == durable_bytes
    assert manager.document_for_id(document_id) is document
    assert manager.operation_for_document(document_id) == original["operation"]
    inputs = {document_id: TranslationInput.from_document(document)}
    with pytest.raises(SourceConflictError):
        manager.prepare_operations([document_id], inputs, TranslationRunSnapshot.capture(), "translate")
    assert manager.list_document_views()[0].source_conflict
    manager.allow_saved_working_document(document_id, source_check_token=view.source_check_token)
    binding, = manager.prepare_operations([document_id], inputs, TranslationRunSnapshot.capture(), "translate")
    manager.sink_for(binding).finish_operation(binding, status="stopped", missing_ids=[1, 2])
    saved = store.read_document(document_id)
    assert saved["source"]["sha256"] == original["source"]["sha256"]
    assert saved["subtitles"] == original["subtitles"]
    assert saved["translations"]["raw"] == {"1": "saved one"}
    # Choosing cached work does not approve a later replacement, even before
    # another explicit preflight: preparation always checks the current bytes.
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nsecond replacement\n", encoding="utf-8")
    with pytest.raises(SourceConflictError):
        manager.prepare_operations([document_id], inputs, TranslationRunSnapshot.capture(), "continue")
    latest = manager.list_document_views()[0]
    assert latest.source_changed and latest.source_check_token != view.source_check_token
    with pytest.raises(SourceConflictError):
        manager.allow_saved_working_document(document_id, source_check_token=view.source_check_token)
    manager.shutdown()


def test_reimport_replaced_source_gets_new_identity_and_keeps_old_hidden_checkpoint(qtbot, tmp_path):
    documents, document = _document(tmp_path)
    document.raw_translations = {1: "old retained translation"}
    document.translations = dict(document.raw_translations)
    manager, store = _manager(tmp_path, documents)
    old_id = manager.ensure_document(document, origin="manual")
    manager.flush()
    original = store.read_document(old_id)
    path = document.path
    Path(path).write_text("1\n00:00:00,000 --> 00:00:01,000\nnew imported content\n", encoding="utf-8")
    manager.forget_documents([old_id], delete_checkpoint=False)
    documents.remove_paths({path})
    documents.import_paths([path])
    new_document = documents.get(path)
    assert new_document is not document
    new_id = manager.ensure_document(new_document, origin="manual")
    manager.flush()
    assert new_id != old_id
    views = {view.document_id: view for view in manager.list_document_views(include_hidden=True)}
    assert not views[old_id].visible and views[new_id].visible
    assert manager.document_id_for_path(path) == new_id
    assert manager.document_for_id(new_id) is new_document
    assert store.read_document(old_id) == original
    assert store.read_document(new_id)["source"]["sha256"] != original["source"]["sha256"]
    assert store.read_document(new_id)["translations"]["raw"] == {}
    manager.shutdown()


@pytest.mark.parametrize("enabled", [True, False])
def test_unregistered_checkpoint_is_hidden_until_explicit_management_and_restore(qtbot, tmp_path, monkeypatch, enabled):
    documents, document = _document(tmp_path)
    seed, store = _manager(tmp_path, documents)
    document_id = seed.ensure_document(document, origin="manual")
    config = TranslateConfig(batch=BatchConfig(mode="fixed_count", max_count=2))
    snapshot = TranslationRunSnapshot.capture(translate_config=config)
    binding, = seed.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(document)}, snapshot, "translate")
    sink = seed.sink_for(binding)
    sink.commit_chunk(binding, {1: "retained one"}, batch_index=0, target_ids=[1, 2])
    sink.finish_operation(binding, status="stopped", missing_ids=[2])
    seed.shutdown()
    original = store.read_document(document_id)
    store.write_catalog({})
    catalog_bytes = store.session_path.read_bytes()
    body_bytes = store.document_path(document_id).read_bytes()
    fresh = TranslationSessionManager(DocumentManager(), store=store, enabled=enabled)
    automatic = fresh.restore_catalog()
    assert automatic.orphan_document_ids == (document_id,)
    assert fresh.list_document_views(include_hidden=True) == ()
    with pytest.raises(KeyError):
        fresh.document_for_id(document_id)
    writes = []
    original_write = store.write_catalog
    monkeypatch.setattr(store, "write_catalog", lambda payload: (writes.append(payload), original_write(payload))[1])
    managed = []
    fresh.load_retained_catalog_async(managed.append)
    view, = managed[0]
    assert view.document_id == document_id and not view.visible
    assert "未登记缓存" in view.pending_operation_summary
    assert fresh.list_document_views() == ()
    with pytest.raises(KeyError):
        fresh.document_for_id(document_id)
    assert writes == []
    assert store.session_path.read_bytes() == catalog_bytes
    assert store.document_path(document_id).read_bytes() == body_bytes
    # Even unrelated catalog changes cannot silently attach an orphan.
    fresh.set_active(document_id)
    fresh.flush()
    assert store.read_catalog()["documents"] == []
    fresh.restore_hidden_documents([document_id])
    fresh.flush()
    assert len(store.read_catalog()["documents"]) == 1
    assert store.read_catalog()["documents"][0]["visible"]
    assert "未登记缓存" not in fresh.list_document_views()[0].pending_operation_summary
    assert store.read_document(document_id) == original
    restored = []
    fresh.document_for_id_async(document_id, restored.append)
    task_document, = restored
    next_snapshot = TranslationRunSnapshot.capture(translate_config=config)
    next_binding, = fresh.prepare_operations([document_id],
        {document_id: TranslationInput.from_document(task_document)}, next_snapshot, "continue")
    task = fresh.prepared_input_for(document_id)
    calls = []
    translator = Translator(next_snapshot.api_config, next_snapshot.translate_config,
        glossary=next_snapshot.glossary, proper_noun_manager=next_snapshot.proper_noun_manager,
        detect_texts=task.detect_texts, progress=fresh.progress_for(next_binding),
        existing_translations=task.existing_translations,
        checkpoint_sink=fresh.sink_for(next_binding), operation_binding=next_binding)
    def request(_all, batch, *_args):
        calls.append([item.id for item in batch])
        return {"translations": {item.id: "resumed two" for item in batch}}
    monkeypatch.setattr(translator, "_translate_sub_batch", request)
    assert translator.translate(list(task.subtitles), selected_ids=task.selected_ids) == {1: "retained one", 2: "resumed two"}
    assert calls == [[2]]
    fresh.sink_for(next_binding).finish_operation(next_binding, status="success")
    fresh.shutdown()


def test_explicit_orphan_management_preserves_bad_future_bytes_and_respects_tombstones(qtbot, tmp_path):
    from subforge_app.translation_session import new_document_id
    documents, document = _document(tmp_path)
    seed, store = _manager(tmp_path, documents)
    healthy_id = seed.ensure_document(document, origin="manual")
    seed.flush()
    healthy = store.read_document(healthy_id)
    seed.shutdown()
    dead_id, bad_id, future_id = (new_document_id() for _ in range(3))
    dead = copy.deepcopy(healthy)
    dead["document_id"] = dead_id
    dead["source"]["document_id"] = dead_id
    store.write_document(dead)
    store.document_path(bad_id).write_text("{invalid body", encoding="utf-8")
    store.document_path(future_id).write_text(json.dumps({"version": 999, "document_id": future_id}), encoding="utf-8")
    store.write_catalog({"catalog_revision": 1, "tombstones": [
        {"document_id": dead_id, "deletion_revision": 1, "deleted_at": 1.0}]})
    original_bytes = {value: store.document_path(value).read_bytes()
                      for value in (healthy_id, dead_id, bad_id, future_id)}
    catalog_bytes = store.session_path.read_bytes()
    fresh = TranslationSessionManager(DocumentManager(), store=store, enabled=False)
    result = []
    fresh.load_retained_catalog_async(result.append)
    assert [view.document_id for view in result[0]] == [healthy_id]
    assert not result[0][0].visible
    assert all(store.document_path(value).read_bytes() == text for value, text in original_bytes.items())
    assert store.session_path.read_bytes() == catalog_bytes
    assert not list(store.documents_dir.glob("*.recovery-*.json"))
    fresh.restore_hidden_documents([healthy_id, dead_id, bad_id, future_id])
    fresh.flush()
    catalog = store.read_catalog()
    assert [entry["document_id"] for entry in catalog["documents"]] == [healthy_id]
    assert [entry["document_id"] for entry in catalog["tombstones"]] == [dead_id]
    assert store.read_document(healthy_id) == healthy
    assert store.document_path(future_id).read_bytes() == original_bytes[future_id]
    fresh.shutdown()
