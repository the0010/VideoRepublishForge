from types import SimpleNamespace

from PyQt5.QtCore import QObject, pyqtSignal
from gui.bili_upload_queue import UploadTaskState
from gui.pages.bili_upload_page import BiliUploadPage
from gui.video_submission_session_codec import encode_record_ui_state
from media_sink.models import UploadSettings
from media_source.embedded_metadata import VideoMetadata
from subforge_app.video_submission_session import VideoSubmissionSession
from subforge_app.video_submission_session_store import VideoSubmissionSessionStore


class IdleQueue(QObject):
    task_added = pyqtSignal(str)
    task_updated = pyqtSignal(str)
    task_failed = pyqtSignal(str, object)
    task_removed = pyqtSignal(str)
    def tasks(self):
        return iter(())
    def counts(self):
        return {state: 0 for state in UploadTaskState}


def page_for(qtbot, path):
    settings = UploadSettings()
    page = BiliUploadPage(settings=settings, service=SimpleNamespace(settings=settings),
        queue=IdleQueue(), draft_store=SimpleNamespace(load=lambda: ()),
        video_session_store=VideoSubmissionSessionStore(path),
        video_writer_dispatcher=lambda operation, callback: callback(operation()))
    qtbot.addWidget(page)
    return page


def test_restore_manual_clears_and_never_restarts_automatic_work(qtbot, tmp_path, monkeypatch):
    session = VideoSubmissionSession()
    record = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'clip.mp4'), media_path=str(tmp_path / 'clip.mp4'), title='Original'))
    session.update_source_edits(record.record_id, title='', manual=True)
    session.edit_final_text(record.record_id, 'title', '')
    state = session.export_state(ui_state={record.record_id: encode_record_ui_state(record)})
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    assert store.save(state, revision=1).ok
    page = page_for(qtbot, store.path)
    def forbidden(*args, **kwargs):
        raise AssertionError('restore started automatic work')
    monkeypatch.setattr(page, '_launch_media_discovery', forbidden)
    monkeypatch.setattr(page, '_start_submission_request', forbidden)
    done = []
    page.restore_video_session(callback=done.append)
    assert done == [True]
    assert page.session.current.record_id == record.record_id
    assert page.source_form.title_edit.text() == ''
    assert page.archive_form.title_edit.text() == ''
    assert page.session.current.title_state.manual
    page._api_config = SimpleNamespace(is_ready=lambda: True)
    page.request_missing_titles()
    page.request_automatic_submissions()
    page._start_automatic_submissions()
    assert record.record_id in page._passive_record_ids
    assert not page.video_session_persistence.dirty


def test_restricted_metadata_ingestion_saves_without_discovery_or_title_request(qtbot, tmp_path, monkeypatch):
    page = page_for(qtbot, tmp_path / 'session.json')
    discoveries, title_requests = [], []
    monkeypatch.setattr(page, '_launch_media_discovery', lambda *args: discoveries.append(args))
    page.missing_titles_detected.connect(lambda: title_requests.append(True))
    record = page.record_metadata(VideoMetadata(key=str(tmp_path / 'clip.mp4'), media_path=str(tmp_path / 'clip.mp4'), title='Original'),
        discover_media=False, request_missing_titles=False, activate=False)
    assert record is not None
    assert not discoveries and not title_requests
    assert page.video_session_persistence.dirty
    page.source_form.title_edit.setText('Edited')
    page._on_source_changed('title', 'Edited')
    done = []
    page.flush_video_session(done.append)
    assert done == [True]
    loaded = page.video_session_store.load()
    assert loaded.state['records'][0]['source']['title'] == 'Edited'
    assert 'title' in loaded.state['records'][0]['source']['manually_edited_fields']


def test_restricted_local_source_preserves_active_form_and_restores_complete_store(qtbot, tmp_path, monkeypatch):
    page = page_for(qtbot, tmp_path / 'session.json')
    existing_path = str(tmp_path / 'existing.mp4')
    existing = page.record_metadata(VideoMetadata(key=existing_path, media_path=existing_path, title='Original'),
        discover_media=False, request_missing_titles=False, activate=False)
    page.source_form.title_edit.setText('')
    page._on_source_changed('title', '')
    page.session.edit_final_text(existing.record_id, 'title', '')
    page._restore_archive_profile(existing.record_id, suppress_auto_recommendations=True, discover_media=False)
    page.source_form.title_edit.setText('Manual saved')
    page._on_source_changed('title', 'Manual saved')
    title_requests = []
    page.missing_titles_detected.connect(lambda: title_requests.append(True))
    def forbidden(*args, **kwargs):
        raise AssertionError('local source started automatic work')
    monkeypatch.setattr(page, '_launch_media_discovery', forbidden)
    monkeypatch.setattr(page, '_start_submission_request', forbidden)
    monkeypatch.setattr(page, '_provided_languages', lambda: ('en', 'zh'))
    local_path = str(tmp_path / 'matched.mp4')
    local = page.record_local_source(local_path, search_root=str(tmp_path))
    assert page.session.current_record_id == existing.record_id
    assert page.source_form.title_edit.text() == 'Manual saved'
    assert page.archive_form.title_edit.text() == ''
    assert local.metadata is None and local.source.title == ''
    assert local.upload_selection.video_path == local_path
    assert (local.source_language, local.target_language, local.search_root) == ('en', 'zh', str(tmp_path))
    assert local.record_id in page._passive_record_ids
    assert page.archive_selector.findData(local.record_id) >= 0
    assert not title_requests
    page.session.replace_source_subtitle_link(str(tmp_path / 'matched.srt'), media_path=local_path,
        source='auto_discovered', submission_record_id=local.record_id)
    page._mark_video_session_dirty()
    before = page.session.export_state()['records'][0]
    reused = page.record_local_source(existing_path, search_root=str(tmp_path))
    assert reused is existing
    after = page.session.export_state()['records'][0]
    for field in ('metadata', 'source', 'archive_meta', 'title_state', 'description_state', 'upload_selection'):
        assert after[field] == before[field]
    page._api_config = SimpleNamespace(is_ready=lambda: True)
    page.request_missing_titles()
    page.request_automatic_submissions()
    page._start_automatic_submissions()
    done = []
    page.flush_video_session(done.append)
    assert done == [True]
    loaded = page.video_session_store.load()
    assert loaded.state is not None
    assert len(loaded.state['records']) == 2
    assert loaded.state['active_record_id'] == existing.record_id
    assert loaded.state['source_subtitle_links']
    restored = page_for(qtbot, page.video_session_store.path)
    monkeypatch.setattr(restored, '_launch_media_discovery', forbidden)
    monkeypatch.setattr(restored, '_start_submission_request', forbidden)
    done = []
    restored.restore_video_session(callback=done.append)
    assert done == [True]
    assert restored.session.current_record_id == existing.record_id
    assert restored.source_form.title_edit.text() == 'Manual saved'
    assert restored.archive_form.title_edit.text() == ''
    restored_state = restored.session.export_state()
    for restored_record, stored_record in zip(restored_state['records'], loaded.state['records']):
        for field in ('record_id', 'metadata', 'source', 'archive_meta', 'upload_selection',
                      'title_state', 'description_state', 'source_language', 'target_language', 'search_root'):
            assert restored_record[field] == stored_record[field]
    assert restored_state['source_subtitle_links'] == loaded.state['source_subtitle_links']


def test_restricted_local_source_selects_only_when_empty(qtbot, tmp_path, monkeypatch):
    page = page_for(qtbot, tmp_path / 'session.json')
    def forbidden(*args, **kwargs):
        raise AssertionError('local source started automatic work')
    monkeypatch.setattr(page, '_launch_media_discovery', forbidden)
    monkeypatch.setattr(page, '_start_submission_request', forbidden)
    first = page.record_local_source(str(tmp_path / 'first.mp4'))
    assert page.session.current_record_id == first.record_id
    assert page.session.current.upload_selection.video_path == str(tmp_path / 'first.mp4')
    second = page.record_local_source(str(tmp_path / 'second.mp4'))
    assert page.session.current_record_id == first.record_id
    assert second.record_id != first.record_id
    assert first.metadata is None and second.metadata is None
