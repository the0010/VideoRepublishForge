from types import SimpleNamespace
from pathlib import Path

import pytest

from gui.subtitle_video_link_controller import SubtitleVideoLinkController
from media_source.embedded_metadata import EmbeddedMetadataReadResult, VideoMetadata
from subforge_app.video_submission_session import VideoSubmissionSession, normalize_path_alias


class Dispatcher:
    def __init__(self):
        self.pending = []
    def __call__(self, operation, callback):
        self.pending.append((operation, callback))
    def finish(self, index=0):
        operation, callback = self.pending.pop(index)
        callback(operation())


def make_controller(tmp_path, monkeypatch, names):
    paths = {name: str(tmp_path / name) for name in names}
    for path in paths.values():
        (tmp_path / path).touch()
    revisions = {path: 1 for path in paths.values()}
    identities = {path: str(i) for i, path in enumerate(paths.values())}
    documents = SimpleNamespace(canonical_path=lambda path: path if path in revisions else None,
        revision=lambda path: revisions.get(path), document_id_for_path=lambda path: identities.get(path))
    session = VideoSubmissionSession()
    saved, references, calls = [], [], []
    def metadata(value, **options):
        calls.append(options)
        return session.ingest_metadata(value)
    page = SimpleNamespace(session=session, record_metadata=metadata,
        record_local_source=lambda path, **options: session.ensure_local_source(path, **options),
        _resolved_ffmpeg_files=lambda: {'ffprobe.exe': tmp_path / 'ffprobe.exe'},
        _mark_video_session_dirty=lambda: None, flush_video_session=lambda callback: saved.append(callback))
    manager = SimpleNamespace(set_media_refs=lambda document_id, **refs: references.append((document_id, refs)))
    dispatcher = Dispatcher()
    probes = []
    def probe(path, tool, timeout, **options):
        probes.append(path)
        return EmbeddedMetadataReadResult('ok', VideoMetadata(key=path, media_path=path, title='Embedded'))
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result', probe)
    controller = SubtitleVideoLinkController(document_manager=documents, session_manager=manager, upload_page=page, dispatcher=dispatcher)
    items = [dict(document_id=identities[path], path=path, revision=1, origin='manual') for path in paths.values()]
    return controller, dispatcher, saved, references, probes, calls, items, revisions


def test_same_root_same_video_share_scan_probe_and_flush_before_reference(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.en.srt', 'clip.zh.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    assert len(probes) == 1
    assert not refs
    assert len(saved) == 2
    assert all(options == dict(discover_media=False, request_missing_titles=False, activate=False) for options in calls)
    for callback in saved:
        callback(True)
    assert len(refs) == 2
    assert all(controller.result_for(row['document_id']).state == 'linked' for row in items)


def test_no_more_than_two_probes_and_removed_document_cannot_publish(qtbot, tmp_path, monkeypatch):
    for name in ['a', 'b', 'c']:
        (tmp_path / (name + '.mp4')).touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['a.srt', 'b.srt', 'c.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    assert len(dispatcher.pending) == 2
    assert len(controller._probes) == 2
    controller.cancel_document(items[0]['document_id'])
    dispatcher.finish()
    controller._pump()
    assert len(dispatcher.pending) <= 2
    while dispatcher.pending:
        dispatcher.finish()
        controller._pump()
    for callback in saved:
        callback(True)
    assert items[0]['document_id'] not in [identity for identity, refs in refs]


def test_video_save_failure_does_not_publish_subtitle_reference(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved[0](False)
    assert not refs
    assert controller.result_for(items[0]['document_id']).state == 'pending'


def test_cancelled_close_requeues_pending_document(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    controller.begin_closing()
    dispatcher.finish()
    controller.cancel_closing()
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved[-1](True)
    assert controller.result_for(items[0]['document_id']).state == 'linked'


def test_removed_video_stays_pending_until_explicit_retry(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    document_id = items[0]['document_id']
    record_id = refs[-1][1]['submission_record_id']
    controller.page.session.remove(record_id)
    controller._record_removed(record_id)
    removal_saved = saved.pop()
    controller._pump()
    assert not dispatcher.pending
    assert not controller.page.session.records
    assert controller.result_for(document_id).state == 'pending'
    controller.begin_closing()
    controller.cancel_closing()
    controller._pump()
    assert not dispatcher.pending
    assert refs[-1][1]['submission_record_id'] == record_id
    removal_saved(True)
    assert refs[-1][1]['submission_record_id'] == ''
    controller.retry_document(document_id)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    assert refs[-1][1]['submission_record_id'] not in {'', record_id}


def test_removed_video_late_flush_cannot_clear_retried_binding(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    document_id = items[0]['document_id']
    record_id = refs[-1][1]['submission_record_id']
    controller.page.session.remove(record_id)
    controller._record_removed(record_id)
    removal_saved = saved.pop()
    controller.retry_document(document_id)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    new_id = refs[-1][1]['submission_record_id']
    count = len(refs)
    removal_saved(True)
    assert len(refs) == count
    assert new_id != record_id


def test_component_install_retries_missing_tool_with_fresh_token(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    outcomes = iter([EmbeddedMetadataReadResult('missing_tool'),
        EmbeddedMetadataReadResult('no_tags', VideoMetadata(key=str(tmp_path / 'clip.mp4'), media_path=str(tmp_path / 'clip.mp4')))])
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result', lambda *a, **k: next(outcomes))
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    document_id = items[0]['document_id']
    old = controller._tokens[document_id]
    assert controller.result_for(document_id).state == 'probe_failed'
    failed_record = controller.page.session.records[0]
    assert failed_record.metadata is None
    assert not refs
    saved.pop()(True)
    assert refs[-1][1]['submission_record_id'] == failed_record.record_id
    assert refs[-1][1]['video_link_state'] == 'probe_failed'
    controller.refresh_component_paths('unrelated')
    assert not dispatcher.pending
    controller.refresh_component_paths('ffmpeg')
    assert controller._tokens[document_id] != old
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    controller._pump()
    assert controller._scan is None
    assert len(controller._probes) == 1
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    saved.pop()(True)
    assert controller.result_for(document_id).state == 'linked'
    assert refs[-1][1]['submission_record_id'] == failed_record.record_id
    assert len(controller.page.session.records) == 1


def test_explicit_video_outside_subtitle_root_is_never_probed(qtbot, tmp_path, monkeypatch):
    outside = tmp_path / 'outside.mp4'
    outside.touch()
    allowed = tmp_path / 'allowed'
    allowed.mkdir()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(allowed, monkeypatch, ['clip.srt'])
    items[0]['source_video_path'] = str(outside)
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    assert not probes and not saved and not refs
    assert controller.result_for(items[0]['document_id']).state == 'out_of_scope'


@pytest.mark.parametrize('status', ['missing_tool', 'timeout', 'invalid_media', 'invalid_json'])
def test_failed_probe_keeps_verified_path_and_flushes_record_before_refs(qtbot, tmp_path, monkeypatch, status):
    video = tmp_path / 'clip.mp4'
    video.write_bytes(b'video')
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result',
        lambda *a, **k: EmbeddedMetadataReadResult(status))
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    document_id = items[0]['document_id']
    view = controller.result_for(document_id)
    assert (view.state, view.video_path, view.detail) == ('probe_failed', str(video.resolve()), status)
    record = controller.page.session.find_by_path(str(video.resolve()))
    assert record is not None and record.metadata is None
    assert record.source.title == ''
    assert record.upload_selection.video_path == str(video.resolve())
    links = controller.page.session.source_subtitle_links(items[0]['path'])
    assert any(row['active'] and row['kind'] == 'record' and row['alias'] == record.record_id for row in links)
    assert not refs and not calls and not controller._cache
    saved.pop()(True)
    assert refs == [(document_id, dict(source_video_path=str(video.resolve()),
        submission_record_id=record.record_id, video_link_state='probe_failed',
        last_media_size=video.stat().st_size, last_media_mtime_ns=video.stat().st_mtime_ns))]


@pytest.mark.parametrize('completion', ['save_failed', 'removed', 'closing', 'late_token'])
def test_failed_probe_flush_cannot_publish_after_invalidated_identity(qtbot, tmp_path, monkeypatch, completion):
    (tmp_path / 'clip.mp4').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result',
        lambda *a, **k: EmbeddedMetadataReadResult('timeout'))
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    callback = saved.pop()
    document_id = items[0]['document_id']
    if completion == 'removed':
        record_id = controller.page.session.records[0].record_id
        controller.page.session.remove(record_id)
        controller._record_removed(record_id)
    elif completion == 'closing':
        controller.begin_closing()
    elif completion == 'late_token':
        controller.retry_document(document_id)
    callback(completion != 'save_failed')
    assert not refs
    if completion == 'removed':
        assert not controller.page.session.records
        controller._pump()
        assert not dispatcher.pending


def test_failed_probe_preserves_existing_metadata_and_manual_clears(qtbot, tmp_path, monkeypatch):
    video = tmp_path / 'clip.mp4'
    video.touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    metadata = VideoMetadata(key=str(video), media_path=str(video), title='Saved embedded', description='Saved description')
    record = controller.page.session.ingest_metadata(metadata)
    controller.page.session.update_source_edits(record.record_id, title='', manual=True)
    controller.page.session.edit_final_text(record.record_id, 'title', '')
    before = controller.page.session.export_state()['records'][0]
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result',
        lambda *a, **k: EmbeddedMetadataReadResult('invalid_json'))
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    after = controller.page.session.export_state()['records'][0]
    for field in ('metadata', 'source', 'archive_meta', 'title_state', 'description_state', 'upload_selection'):
        assert after[field] == before[field]
    assert len(controller.page.session.records) == 1
    saved.pop()(True)
    assert refs[-1][1]['submission_record_id'] == record.record_id


@pytest.mark.parametrize('invalidation', ['cancelled', 'changed', 'expired', 'removed', 'closing'])
def test_failed_probe_completion_does_not_create_records_after_invalidation(qtbot, tmp_path, monkeypatch, invalidation):
    video = tmp_path / 'clip.mp4'
    video.touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    if invalidation == 'removed':
        record = controller.page.session.ensure_local_source(str(video))
    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result',
        lambda *a, **k: EmbeddedMetadataReadResult('timeout'))
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    operation, callback = dispatcher.pending.pop()
    response = operation()
    if invalidation == 'cancelled':
        controller.cancel_document(items[0]['document_id'])
    elif invalidation == 'changed':
        response = ('changed', None, None)
    elif invalidation == 'expired':
        revisions[items[0]['path']] += 1
    elif invalidation == 'removed':
        controller.page.session.remove(record.record_id)
        controller._record_removed(record.record_id)
    elif invalidation == 'closing':
        controller.begin_closing()
    callback(response)
    assert not controller.page.session.records
    assert not refs
    if invalidation != 'removed':
        assert not saved


def test_retry_rescans_after_auto_discovered_video_is_renamed(qtbot, tmp_path, monkeypatch):
    old_video = tmp_path / 'clip.mp4'
    old_video.touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)

    document_id = items[0]['document_id']
    assert controller.result_for(document_id).state == 'linked'
    old_links = controller.page.session.source_subtitle_links(items[0]['path'])
    assert any(row['active'] and row['kind'] == 'path'
        and Path(row['alias']).name == old_video.name for row in old_links)

    new_video = tmp_path / 'clip.mkv'
    old_video.rename(new_video)
    controller.retry_document(document_id)
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    controller._pump()
    assert len(dispatcher.pending) == 1
    dispatcher.finish()
    saved.pop()(True)

    view = controller.result_for(document_id)
    assert view.state == 'linked'
    assert view.video_path == str(new_video.resolve())
    active = [row for row in controller.page.session.source_subtitle_links(items[0]['path']) if row['active']]
    active_paths = [row['alias'] for row in active if row['kind'] == 'path']
    assert [Path(path).name for path in active_paths] == [new_video.name]
    assert {row['source'] for row in active} <= {'auto_discovered', 'subtitle_auto_link', 'automatic'}
    assert refs[-1][1]['source_video_path'] == str(new_video.resolve())
    assert probes == [str(old_video.resolve()), str(new_video.resolve())]


def test_ambiguous_candidates_remain_available_after_each_selection(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    (tmp_path / 'clip.mkv').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()

    document_id = items[0]['document_id']
    candidates = controller.result_for(document_id).candidates
    assert controller.result_for(document_id).state == 'ambiguous'
    assert len(candidates) == 2
    first_path, second_path = (candidate.path for candidate in candidates)

    assert controller.choose_candidate(document_id, first_path)
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    assert controller.result_for(document_id).candidates == candidates

    assert controller.choose_candidate(document_id, second_path)
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)

    view = controller.result_for(document_id)
    assert view.state == 'linked'
    assert view.video_path == second_path
    assert view.candidates == candidates
    active_paths = {normalize_path_alias(row['alias'])
        for row in controller.page.session.source_subtitle_links(items[0]['path'])
        if row['active'] and row['kind'] == 'path'}
    assert active_paths == {normalize_path_alias(second_path)}
    assert refs[-1][1]['source_video_path'] == second_path


def test_late_first_candidate_flush_does_not_publish_over_second_selection(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    (tmp_path / 'clip.mkv').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    document_id = items[0]['document_id']
    candidates = controller.result_for(document_id).candidates
    first_path, second_path = (candidate.path for candidate in candidates)

    assert controller.choose_candidate(document_id, first_path)
    controller._pump()
    dispatcher.finish()
    first_flush = saved.pop()
    assert controller.result_for(document_id).candidates == candidates

    assert controller.choose_candidate(document_id, second_path)
    first_flush(True)
    assert not refs
    assert controller.result_for(document_id).candidates == candidates

    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    assert refs[-1][1]['source_video_path'] == second_path
    assert controller.result_for(document_id).video_path == second_path
    assert controller.result_for(document_id).candidates == candidates


@pytest.mark.parametrize('source', ['producer', 'user_selected'])
def test_retry_preserves_strong_video_association_provenance(qtbot, tmp_path, monkeypatch, source):
    (tmp_path / 'clip.mp4').touch()
    chosen_video = tmp_path / 'clip.mkv'
    chosen_video.touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    chosen_path = str(chosen_video.resolve())
    controller.page.session.replace_source_subtitle_link(
        items[0]['path'], media_path=chosen_path, source=source,
    )
    items[0]['source_video_path'] = chosen_path

    for _ in range(2):
        if refs:
            controller.retry_document(items[0]['document_id'])
        else:
            controller.ensure_for_documents(items)
        controller._pump()
        dispatcher.finish()
        saved.pop()(True)

    assert set(probes) == {chosen_path}
    assert [row['source_video_path'] for _document_id, row in refs] == [chosen_path, chosen_path]
    active = [row for row in controller.page.session.source_subtitle_links(items[0]['path']) if row['active']]
    assert {row['source'] for row in active} == {source}
    active_paths = {normalize_path_alias(row['alias']) for row in active if row['kind'] == 'path'}
    assert active_paths == {normalize_path_alias(chosen_path)}


@pytest.mark.parametrize(('failure', 'expected_state', 'detail'), [
    ('incomplete', 'incomplete', 'scan permission denied'),
    ('cancelled', 'cancelled', 'scan cancelled'),
    ('exception', 'incomplete', 'scan worker failed'),
])
def test_scan_failure_has_retryable_terminal_state(qtbot, tmp_path, monkeypatch, failure, expected_state, detail):
    video = tmp_path / 'clip.mp4'
    video.touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    root = str(tmp_path.resolve())
    video_path = str(video.resolve())
    match = SimpleNamespace(state=expected_state, candidates=(), errors=(detail,))
    failed_index = SimpleNamespace(cancelled=failure == 'cancelled', recursive=False)
    linked_match = SimpleNamespace(state='linked', candidates=(SimpleNamespace(path=video_path),), errors=())
    successful_index = SimpleNamespace(cancelled=False, recursive=False)
    responses = [
        RuntimeError(detail) if failure == 'exception' else ({items[0]['path']: match}, failed_index),
        ({items[0]['path']: linked_match}, successful_index),
    ]
    monkeypatch.setattr('gui.subtitle_video_link_controller.discover_subtitle_videos_batch_with_index',
        lambda *args, **kwargs: responses.pop(0))

    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    view = controller.result_for(items[0]['document_id'])
    assert view.state == expected_state
    assert detail in view.detail

    controller.retry_document(items[0]['document_id'])
    controller._pump()
    dispatcher.finish()
    controller._pump()
    dispatcher.finish()
    saved.pop()(True)
    assert controller.result_for(items[0]['document_id']).state == 'linked'
    assert refs[-1][1]['source_video_path'] == video_path


def test_choose_candidate_rejects_stale_document_revision(qtbot, tmp_path, monkeypatch):
    (tmp_path / 'clip.mp4').touch()
    (tmp_path / 'clip.mkv').touch()
    controller, dispatcher, saved, refs, probes, calls, items, revisions = make_controller(tmp_path, monkeypatch, ['clip.srt'])
    controller.ensure_for_documents(items)
    controller._pump()
    dispatcher.finish()
    candidate_path = controller.result_for(items[0]['document_id']).candidates[0].path
    revisions[items[0]['path']] += 1

    assert not controller.choose_candidate(items[0]['document_id'], candidate_path)
    assert not dispatcher.pending
