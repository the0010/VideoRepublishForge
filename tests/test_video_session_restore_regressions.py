import copy
from dataclasses import replace
from pathlib import Path

import pytest
from core.bili_recommendations import VideoSubmissionRecommendation
from gui.video_submission_session_codec import encode_record_ui_state, _safe_source_url as codec_url
from media_source.embedded_metadata import VideoMetadata, _safe_source_url
from subforge_app.subtitle_video_link import SubtitleVideoRootIndex, SubtitleVideoCandidate, _pick
from subforge_app.video_submission_session import VideoSubmissionSession, RecommendationCandidate, normalize_path_alias
from subforge_app.video_submission_session_store import VideoSubmissionSessionStore


def _session(tmp_path):
    session = VideoSubmissionSession()
    record = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'clip.mp4'), media_path=str(tmp_path / 'clip.mp4'), title='Title'))
    return session, record


def _state(session):
    return session.export_state(ui_state={row.record_id: encode_record_ui_state(row) for row in session.records})


def test_empty_recommendations_save_and_restore(tmp_path):
    session, record = _session(tmp_path)
    session.update_source_edits(record.record_id, title='', manual=True)
    session.edit_final_text(record.record_id, 'title', '')
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    assert store.save(_state(session), revision=1).ok
    restored = VideoSubmissionSession()
    restored.restore_state(store.load().state)
    assert restored.current.record_id == record.record_id
    assert restored.current.source.title == ''
    assert 'title' in restored.current.source.manually_edited_fields
    assert restored.current.title_state.manual


def test_bad_record_restore_is_atomic(tmp_path):
    session, record = _session(tmp_path)
    state = _state(session)
    state['records'] = [None]
    with pytest.raises(ValueError):
        session.restore_state(state)
    assert session.current is record
    assert len(session) == 1


def test_relocate_persists_real_provenance_aliases(tmp_path):
    session, record = _session(tmp_path)
    old_sub, new_sub = str(tmp_path / 'clip.en.srt'), str(tmp_path / 'moved.en.srt')
    old_video, new_video = str(tmp_path / 'clip.mp4'), str(tmp_path / 'moved.mp4')
    session.replace_source_subtitle_link(old_sub, media_path=old_video, submission_record_id=record.record_id, source='producer')
    session.relocate_media({old_sub: new_sub, old_video: new_video})
    restored = VideoSubmissionSession()
    restored.restore_state(_state(session))
    links = restored.source_subtitle_links(new_sub)
    assert links and all(row['subtitle_path'] == normalize_path_alias(new_sub) for row in links)
    assert any(row['kind'] == 'path' and row['alias'] == normalize_path_alias(new_video) for row in links)
    old_links = restored.source_subtitle_links(old_sub)
    assert any(row['kind'] == 'path' and row['alias'] == normalize_path_alias(old_video) and row['active'] for row in old_links)
    for rows in (old_links, links):
        assert any(row['kind'] == 'record' and row['alias'] == record.record_id and row['active'] for row in rows)
    restored.remove(record.record_id)
    for alias in (old_sub, new_sub):
        assert not any(row['active'] for row in restored.source_subtitle_links(alias))
        assert restored.replace_source_subtitle_link(alias, media_path=str(tmp_path / 'replacement.mp4'), source='auto_discovered')


def test_delete_disables_strong_edges(tmp_path):
    session, record = _session(tmp_path)
    subtitle = str(tmp_path / 'clip.srt')
    session.replace_source_subtitle_link(subtitle, media_path=record.upload_selection.video_path, submission_record_id=record.record_id, source='producer')
    session.remove(record.record_id)
    new = session.ingest_metadata(VideoMetadata(key=str(tmp_path / 'new.mp4'), media_path=str(tmp_path / 'new.mp4')))
    assert session.replace_source_subtitle_link(subtitle, media_path=new.upload_selection.video_path, submission_record_id=new.record_id, source='auto_discovered')


@pytest.mark.parametrize('query', ['cookie=SENTINEL', 'co%6fkie=SENTINEL', 'authorization=SENTINEL', 'api%5fkey=SENTINEL'])
def test_unsafe_url_never_reaches_saved_json(tmp_path, query):
    session, record = _session(tmp_path)
    url = 'https://example.test/watch?' + query
    record.metadata = replace(record.metadata, source_url=url)
    record.source.url = url
    record.archive_meta = replace(record.archive_meta, source=url)
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    assert store.save(_state(session), revision=1).ok
    assert 'SENTINEL' not in store.path.read_text(encoding='utf-8')
    assert codec_url(url) == _safe_source_url(url) == ''
    assert codec_url('https://example.test/watch?v=abc') == 'https://example.test/watch?v=abc'
    assert codec_url('https://example.test/clip.mp4') == ''


def test_unknown_candidate_object_never_stringified(tmp_path):
    session, record = _session(tmp_path)
    record.recommendation_candidates['combined'] = RecommendationCandidate(
        kind='combined', value={'result': VideoSubmissionRecommendation(translated_title='', tid=None, group_ids=(), tags=()),
        'source': {'title': {'api_key': 'SENTINEL'}, 'url': 'https://example.test/watch?v=abc', 'translated_title': '', 'uploader': '', 'handle': '', 'description': ''},
        'groups': (), 'tag_group_definitions': ()}, status='success', source='', input_signature='', revision=0)
    store = VideoSubmissionSessionStore(tmp_path / 'session.json')
    assert store.save(_state(session), revision=1).ok
    assert 'SENTINEL' not in store.path.read_text(encoding='utf-8')


def test_incomplete_scan_does_not_publish_ambiguity(tmp_path):
    subtitle = tmp_path / 'clip.srt'
    index = SubtitleVideoRootIndex(str(tmp_path), tuple(SubtitleVideoCandidate(str(tmp_path / name), name, 0, 1) for name in ('clip.mp4', 'clip.mkv')), scan_complete=False)
    result = _pick(index, subtitle)
    assert result.state == 'incomplete'
    assert not result.scan_complete
