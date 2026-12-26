import json
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal
from gui.video_submission_session_persistence import VideoSubmissionSessionPersistence
from gui.video_submission_session_codec import encode_record_ui_state
from gui.components.bili_archive_form import ArchiveFormSessionSnapshot, ArchiveRecommendationSnapshot
from gui.subtitle_video_link_controller import SubtitleVideoLinkController
from media_sink.models import ArchiveMeta, UploadSelection, SubtitleTrack
from media_source.embedded_metadata import EmbeddedMetadataReadResult, VideoMetadata, read_embedded_metadata_result
from subforge_app.video_submission_session import VideoSubmissionSession
from subforge_app.video_submission_session_store import VideoSubmissionSessionStore

pytestmark = pytest.mark.serial


def state_for(tmp_path, title):
    session = VideoSubmissionSession()
    record = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'clip.mp4'), title=title, media_path=str(tmp_path / 'clip.mp4')))
    return session.export_state(ui_state={record.record_id: encode_record_ui_state(record)})


def test_real_writer_latest_flush_and_cancel_close_save(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr('gui.video_submission_session_persistence.DEFAULT_WRITER_DISPATCHER_FACTORY', None)
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    writer = VideoSubmissionSessionPersistence(store, debounce_ms=0)
    entered, release = Event(), Event()
    original_save = store.save
    calls = []
    def save(state, *, revision):
        calls.append(revision)
        if revision == 1:
            entered.set()
            assert release.wait(5)
        return original_save(state, revision=revision)
    monkeypatch.setattr(store, 'save', save)
    writer.mark_dirty(state_for(tmp_path, 'first'))
    writer._start_writer()
    qtbot.waitUntil(entered.is_set)
    writer.mark_dirty(state_for(tmp_path, 'second'))
    done = []
    writer.begin_closing()
    writer.flush_async(done.append)
    release.set()
    qtbot.waitUntil(lambda: done == [True])
    assert calls == [1, 2]
    assert store.load().state['records'][0]['source']['title'] == 'second'
    writer.cancel_closing()
    writer.mark_dirty(state_for(tmp_path, 'third'))
    writer.flush_async(done.append)
    qtbot.waitUntil(lambda: done == [True, True])
    assert not writer.busy and not writer.dirty
    assert store.load().state['records'][0]['source']['title'] == 'third'


def test_new_interpreter_restores_full_second_record_without_api(tmp_path):
    session = VideoSubmissionSession()
    first = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'first.mp4'), title='First', media_path=str(tmp_path / 'first.mp4')))
    second = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'second.mp4'), title='Second', media_path=str(tmp_path / 'second.mp4')))
    session.update_source_edits(second.record_id, title='', uploader='Edited uploader', manual=True)
    session.edit_final_text(second.record_id, 'title', '')
    session.select(second.record_id)
    meta = ArchiveMeta(title='', tid=123, tags=('a', 'b'), copyright=2, source='Source', desc='Edited description', dynamic='Dynamic', cover_path=str(tmp_path / 'cover.jpg'), dtime=2000000000, open_subtitle=True)
    selection = UploadSelection(video_path=str(tmp_path / 'second.mp4'), line='bda2', threads=3, subtitles=(SubtitleTrack(str(tmp_path / 'sub.en.srt'), 'en'),))
    session.update_submission_snapshot(second.record_id, meta, selection)
    second.form_snapshot = ArchiveFormSessionSnapshot(meta, selection, 'zh', 'en', (str(tmp_path / 'sub.en.srt'),), True,
        ArchiveRecommendationSnapshot(category_tid=123, category_name='Category', category_state='success', category_manually_edited=True, tags=('candidate',), tag_state='success', tags_manually_edited=True), 2)
    state = session.export_state(ui_state={row.record_id: encode_record_ui_state(row) for row in session.records})
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    assert store.save(state, revision=1).ok
    script = '''
import json, sys
from subforge_app.video_submission_session import VideoSubmissionSession
from subforge_app.video_submission_session_store import VideoSubmissionSessionStore
from gui.video_submission_session_codec import decode_record_ui_state, encode_record_ui_state
from media_source import embedded_metadata
def forbidden(*a, **k): raise AssertionError("restore launched probe")
embedded_metadata.read_embedded_metadata_result = forbidden
state = VideoSubmissionSessionStore(sys.argv[1]).load().state
session = VideoSubmissionSession()
session.restore_state(state)
for raw in state["records"]:
    session.set_persisted_ui_state(raw["record_id"], **decode_record_ui_state(raw["ui_state"]))
output = session.export_state(ui_state={row.record_id: encode_record_ui_state(row) for row in session.records})
print(json.dumps(output, ensure_ascii=True))
'''
    process = subprocess.run([sys.executable, '-c', script, str(store.path)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr
    restored = json.loads(process.stdout.splitlines()[-1])
    state['session_revision'] = 0
    assert restored == state
    assert restored['active_record_id'] == second.record_id


def test_real_scan_probe_cancel_reaps_owned_child(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr('gui.subtitle_video_link_controller.DEFAULT_LINK_DISPATCHER_FACTORY', None)
    subtitle, video = tmp_path / 'clip.srt', tmp_path / 'clip.mp4'
    subtitle.touch()
    video.touch()
    path = str(subtitle)
    documents = SimpleNamespace(canonical_path=lambda p: path if p == path else None, revision=lambda p: 1,
        document_id_for_path=lambda p: 'doc')
    session = VideoSubmissionSession()
    page = SimpleNamespace(session=session, _resolved_ffmpeg_files=lambda: {'ffprobe.exe': Path(sys.executable)},
        record_metadata=lambda *a, **k: pytest.fail('cancelled probe published metadata'))
    controller = SubtitleVideoLinkController(document_manager=documents, session_manager=SimpleNamespace(), upload_page=page)
    original_popen, created = subprocess.Popen, Event()
    children = []
    def launch(*args, **kwargs):
        child = original_popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kwargs)
        children.append(child)
        created.set()
        return child
    monkeypatch.setattr('media_source.embedded_metadata.subprocess.Popen', launch)
    try:
        controller.ensure_for_documents([dict(document_id='doc', path=path, revision=1, origin='manual')])
        qtbot.waitUntil(created.is_set, timeout=5000)
        controller.begin_closing()
        qtbot.waitUntil(controller.shutdown, timeout=5000)
        assert len(children) == 1 and children[0].poll() is not None
        assert children[0].stdout.closed and children[0].stderr.closed
    finally:
        controller.begin_closing()
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=3)


def test_real_controller_cancel_close_fresh_token_and_durable_reference(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr('gui.subtitle_video_link_controller.DEFAULT_LINK_DISPATCHER_FACTORY', None)
    monkeypatch.setattr('gui.video_submission_session_persistence.DEFAULT_WRITER_DISPATCHER_FACTORY', None)
    subtitle, video = tmp_path / 'clip.srt', tmp_path / 'clip.mp4'
    subtitle.touch()
    video.touch()
    path = str(subtitle)
    documents = SimpleNamespace(canonical_path=lambda p: path if p == path else None,
        revision=lambda p: 1, document_id_for_path=lambda p: 'doc')
    session = VideoSubmissionSession()
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    writer = VideoSubmissionSessionPersistence(store, debounce_ms=0)
    probe_entered, probe_release, save_entered, save_release = (Event() for _ in range(4))
    original_save = store.save
    probes, refs = [], []

    def probe(media_path, tool, timeout, *, cancel_event):
        probes.append(media_path)
        if len(probes) == 1:
            probe_entered.set()
            assert probe_release.wait(5)
        if cancel_event.is_set():
            return EmbeddedMetadataReadResult('cancelled')
        return EmbeddedMetadataReadResult('ok', VideoMetadata(key=media_path, media_path=media_path, title='Fresh'))

    def save(state, *, revision):
        save_entered.set()
        assert save_release.wait(5)
        return original_save(state, revision=revision)

    class Page(QObject):
        video_record_removed = pyqtSignal(str)
        def __init__(self):
            super().__init__()
            self.session = session
        def _resolved_ffmpeg_files(self):
            return {'ffprobe.exe': Path(sys.executable)}
        def record_metadata(self, metadata, **options):
            assert options == dict(discover_media=False, request_missing_titles=False, activate=False)
            return session.ingest_metadata(metadata)
        def _mark_video_session_dirty(self):
            writer.mark_dirty(session.export_state(ui_state={row.record_id: encode_record_ui_state(row) for row in session.records}))
        def flush_video_session(self, callback):
            writer.flush_async(callback)

    monkeypatch.setattr('gui.subtitle_video_link_controller.read_embedded_metadata_result', probe)
    monkeypatch.setattr(store, 'save', save)
    page = Page()
    controller = SubtitleVideoLinkController(document_manager=documents,
        session_manager=SimpleNamespace(set_media_refs=lambda identity, **values: refs.append((identity, values))), upload_page=page)
    try:
        controller.ensure_for_documents([dict(document_id='doc', path=path, revision=1)])
        qtbot.waitUntil(probe_entered.is_set, timeout=5000)
        old_token = controller._tokens['doc']
        controller.begin_closing()
        controller.cancel_closing()
        assert controller._tokens['doc'] != old_token
        probe_release.set()
        qtbot.waitUntil(save_entered.is_set, timeout=5000)
        assert not refs and not store.path.exists()
        save_release.set()
        qtbot.waitUntil(lambda: controller.result_for('doc').state == 'linked', timeout=5000)
        assert len(probes) == 2 and len(refs) == 1
        record_id = refs[-1][1]['submission_record_id']
        persisted = store.load().state
        assert persisted['records'][0]['record_id'] == record_id
        assert any(row['kind'] == 'record' and row['alias'] == record_id and row['active']
                   for row in persisted['source_subtitle_links'])
        session.remove(record_id)
        page._mark_video_session_dirty()
        page.video_record_removed.emit(record_id)
        qtbot.waitUntil(lambda: refs[-1][1]['submission_record_id'] == '', timeout=5000)
        assert store.load().state['records'] == []
        assert len(probes) == 2 and controller.result_for('doc').state == 'pending'
    finally:
        probe_release.set()
        save_release.set()
        controller.begin_closing()
        qtbot.waitUntil(controller.shutdown, timeout=5000)
        done = []
        writer.flush_async(done.append)
        qtbot.waitUntil(lambda: bool(done), timeout=5000)
