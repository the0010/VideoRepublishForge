from __future__ import annotations

from media_sink.models import ArchiveMeta, SubtitleTrack, UploadSelection
from media_source.embedded_metadata import VideoMetadata
from subforge_app.video_submission_session import VideoSubmissionSession


def _online(**overrides) -> VideoMetadata:
    values = {
        "key": "https://example.test/watch?v=abc",
        "title": "Online title",
        "description": "Online description",
        "source_url": "https://example.test/watch?v=abc",
        "uploader": "Uploader",
        "handle": "uploader",
        "media_path": "",
        "origin": "online",
        "download_root": "",
    }
    values.update(overrides)
    return VideoMetadata(**values)


def _embedded(path: str, **overrides) -> VideoMetadata:
    values = {
        "key": path,
        "title": "Embedded title",
        "description": "Embedded description",
        "source_url": "",
        "uploader": "Local uploader",
        "handle": "",
        "media_path": path,
        "origin": "embedded",
        "download_root": "",
    }
    values.update(overrides)
    return VideoMetadata(**values)


def test_url_download_reparse_keeps_record_path_and_source_edits():
    session = VideoSubmissionSession()
    record = session.ingest_metadata(_online())
    session.update_source_edits(record.record_id, title="Edited source title")
    session.edit_final_text(record.record_id, "title", "Protected final title")

    downloaded = session.ingest_metadata(
        _online(key="C:/media/clip.mp4", media_path="C:/media/clip.mp4")
    )
    reparsed = session.ingest_metadata(_online())

    assert downloaded.record_id == record.record_id == reparsed.record_id
    assert reparsed.metadata.media_path == "C:/media/clip.mp4"
    assert reparsed.source.title == "Edited source title"
    assert reparsed.archive_meta.title == "Protected final title"
    assert session.find_by_path("c:\\MEDIA\\clip.mp4") is reparsed


def test_online_metadata_wins_over_embedded_metadata_but_gains_local_path():
    session = VideoSubmissionSession()
    online = session.ingest_metadata(_online())
    embedded = VideoMetadata(
        key="D:/media/clip.mp4",
        title="Embedded title",
        description="Embedded description",
        source_url="https://example.test/watch?v=abc",
        uploader="Local uploader",
        media_path="D:/media/clip.mp4",
        origin="embedded",
    )

    result = session.ingest_metadata(embedded)

    assert result.record_id == online.record_id
    assert result.metadata.origin == "online"
    assert result.metadata.media_path == "D:/media/clip.mp4"
    assert result.source.title == "Online title"
    assert result.source.description == "Online description"


def test_final_text_follows_until_manual_edit_and_reapplies_per_field():
    session = VideoSubmissionSession()
    record = session.ingest_metadata(_online())
    session.update_derived_text(record.record_id, "title", "Template title")
    session.update_derived_text(record.record_id, "description", "Template description")
    session.edit_final_text(record.record_id, "title", "User title")

    session.update_derived_text(record.record_id, "title", "New template title")
    session.update_derived_text(record.record_id, "description", "New template description")

    assert record.archive_meta.title == "User title"
    assert record.archive_meta.desc == "New template description"
    assert record.title_state.manual and not record.title_state.following

    session.reapply_fields(
        record.record_id, {"title"}, derived_values={"title": "Applied title"}
    )

    assert record.archive_meta.title == "Applied title"
    assert record.title_state.following and not record.title_state.manual
    assert record.archive_meta.desc == "New template description"


def test_draft_identity_is_independent_of_matching_video_path():
    session = VideoSubmissionSession()
    source = session.create_manual("C:/media/clip.mp4")
    draft = session.create_draft(
        "draft-1",
        ArchiveMeta(title="Saved draft", tid=9, dtime=1234567890),
        UploadSelection(
            video_path="C:/media/clip.mp4", line="bda2", threads=7,
            subtitles=(SubtitleTrack("C:/media/clip.en.srt", "en"),),
        ),
    )

    assert source.record_id != draft.record_id
    assert session.find_by_path("C:/media/clip.mp4") is source
    snapshot = session.snapshot(draft.record_id)
    assert snapshot.meta.dtime == 1234567890
    assert snapshot.selection.line == "bda2"
    assert snapshot.selection.threads == 7
    assert snapshot.selection.subtitles == (
        SubtitleTrack("C:/media/clip.en.srt", "en"),
    )


def test_draft_path_does_not_claim_or_ambiguate_source_metadata() -> None:
    session = VideoSubmissionSession()
    path = "C:/media/clip.mp4"
    draft = session.create_draft(
        "draft-only",
        ArchiveMeta(title="Saved draft", tid=9),
        UploadSelection(video_path=path),
    )

    assert session.find_by_path(path) is None
    source = session.ingest_metadata(_embedded(path))

    assert source.record_id != draft.record_id
    assert source.source.title == "Embedded title"
    assert session.find_by_path(path) is source


def test_source_keeps_path_identity_after_saving_a_same_path_draft() -> None:
    session = VideoSubmissionSession()
    path = "C:/media/clip.mp4"
    source = session.ingest_metadata(_online(key=path, media_path=path))
    session.associate_draft(source.record_id, "source-saved-draft")
    draft = session.create_draft(
        "separate-draft",
        ArchiveMeta(title="Independent draft", tid=9),
        UploadSelection(video_path=path),
    )

    merged = session.ingest_metadata(_embedded(path, title="Updated local title"))

    assert merged.record_id == source.record_id
    assert merged.source.title == "Online title"
    assert session.find_by_path(path) is source
    assert draft.record_id != source.record_id


def test_new_source_metadata_uses_supplied_archive_defaults() -> None:
    session = VideoSubmissionSession()
    defaults = ArchiveMeta(title="", tid=24, copyright=1, source="")

    record = session.ingest_metadata(
        _embedded("C:/media/clip.mp4"), default_archive_meta=defaults
    )

    assert record.archive_meta.tid == 24
    assert record.archive_meta.copyright == 1
    assert record.archive_meta.title == "Embedded title"
    assert record.archive_meta.desc == "Embedded description"


def test_metadata_does_not_reapply_defaults_to_an_existing_source() -> None:
    session = VideoSubmissionSession()
    first = session.ingest_metadata(
        _embedded("C:/media/clip.mp4"),
        default_archive_meta=ArchiveMeta(title="", tid=24, copyright=1),
    )
    session.update_submission_snapshot(
        first.record_id,
        ArchiveMeta(title="Edited", tid=72, copyright=2, source="User source"),
        first.upload_selection,
    )

    merged = session.ingest_metadata(
        _embedded("C:/media/clip.mp4", title="Reparsed"),
        default_archive_meta=ArchiveMeta(title="", tid=99, copyright=1),
    )

    assert merged.record_id == first.record_id
    assert merged.archive_meta.tid == 72
    assert merged.archive_meta.copyright == 2
    assert merged.archive_meta.source == "User source"


def test_removed_record_async_token_cannot_update_reimported_url():
    session = VideoSubmissionSession()
    first = session.ingest_metadata(_online())
    token = session.begin_request(first.record_id)
    session.remove(first.record_id)
    second = session.ingest_metadata(_online())

    assert second.record_id != first.record_id
    assert second.generation > first.generation
    assert not session.request_is_current(token)


def test_explicit_relocation_updates_paths_without_changing_record_identity():
    session = VideoSubmissionSession()
    record = session.ingest_metadata(
        _online(key="C:/media/clip.mp4", media_path="C:/media/clip.mp4")
    )
    session.update_submission_snapshot(
        record.record_id,
        ArchiveMeta(title="Final", tid=9, cover_path="C:/media/cover.jpg"),
        UploadSelection(
            video_path="C:/media/clip.mp4",
            subtitles=(SubtitleTrack("C:/media/clip.en.srt", "en"),),
        ),
    )
    request = session.begin_request(record.record_id)
    scan = session.begin_media_scan(record.record_id)

    changed = session.relocate_media(
        {
            "C:/media/clip.mp4": "C:/package/clip.mp4",
            "C:/media/cover.jpg": "C:/package/cover.jpg",
            "C:/media/clip.en.srt": "C:/package/clip.en.srt",
        }
    )

    assert changed == (record.record_id,)
    assert record.record_id == session.find_by_path("C:/media/clip.mp4").record_id
    assert record.metadata.media_path == "C:/package/clip.mp4"
    assert record.archive_meta.cover_path == "C:/package/cover.jpg"
    assert record.upload_selection.video_path == "C:/package/clip.mp4"
    assert record.upload_selection.subtitles[0].path == "C:/package/clip.en.srt"
    assert session.request_is_current(request)
    assert not session.media_scan_is_current(scan)


def _manual_title(
    session: VideoSubmissionSession,
    video_path: str,
    translated_title: str,
    *,
    target_language: str = "Simplified Chinese",
    reuse_existing_path: bool = True,
):
    record = session.create_manual(
        video_path, reuse_existing_path=reuse_existing_path
    )
    session.set_media_context(record.record_id, target_language=target_language)
    session.update_source_edits(
        record.record_id, translated_title=translated_title
    )
    return record


def _select_subtitle(
    session: VideoSubmissionSession,
    record,
    video_path: str,
    subtitle_path: str,
) -> None:
    session.update_submission_snapshot(
        record.record_id,
        record.archive_meta,
        UploadSelection(
            video_path=video_path,
            subtitles=(SubtitleTrack(subtitle_path, "en"),),
        ),
    )


def test_translated_title_lookup_matches_same_folder_stem_and_normalized_paths():
    session = VideoSubmissionSession()
    record = _manual_title(session, "C:/Media/Show/clip.mp4", "片名")
    elsewhere = _manual_title(session, "C:/Elsewhere/clip.mp4", "另一标题")

    assert session.translated_title_for_subtitle(
        "C:/Media/Show/clip.srt", target_language="Simplified Chinese"
    ) == "片名"
    assert session.translated_title_for_subtitle(
        "c:\\media\\SHOW\\CLIP.srt", target_language="Simplified Chinese"
    ) == "片名"
    assert session.translated_title_for_subtitle(
        "C:/Elsewhere/clip.srt", target_language="Simplified Chinese"
    ) == "另一标题"
    assert record.record_id != elsewhere.record_id
    assert record.translated_title_language == "Simplified Chinese"


def test_translated_title_lookup_recognizes_locale_sidecars_without_prefix_guesses():
    session = VideoSubmissionSession()
    _manual_title(session, "C:/Media/clip.mp4", "片名")
    _manual_title(session, "C:/Media/ep01.mp4", "集名")

    assert session.translated_title_for_subtitle(
        "C:/Media/clip.en-US.srt", target_language="Simplified Chinese"
    ) == "片名"
    assert session.translated_title_for_subtitle(
        "C:/Media/clip.zh-Hans.srt", target_language="Simplified Chinese"
    ) == "片名"
    assert session.translated_title_for_subtitle(
        "C:/Media/ep01.srt", target_language="Simplified Chinese"
    ) == "集名"
    assert session.translated_title_for_subtitle(
        "C:/Media/ep010.srt", target_language="Simplified Chinese"
    ) == ""
    assert session.translated_title_for_subtitle(
        "C:/Media/clip.notes.srt", target_language="Simplified Chinese"
    ) == ""


def test_same_stem_video_records_are_ambiguous_even_if_only_one_has_a_title():
    session = VideoSubmissionSession()
    _manual_title(session, "C:/Media/clip.mp4", "片名A")
    _manual_title(
        session, "C:/Media/clip.mkv", "", reuse_existing_path=False
    )
    subtitle = "C:/Media/clip.srt"

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""

    second = session.find_by_path("C:/Media/clip.mkv")
    assert second is not None
    session.update_source_edits(second.record_id, translated_title="片名B")
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_explicit_subtitle_track_wins_over_a_nearby_same_stem_video():
    session = VideoSubmissionSession()
    first = _manual_title(session, "C:/archive/source-a.mp4", "标题A")
    _select_subtitle(
        session, first, "C:/archive/source-a.mp4", "C:/shared/clip.srt"
    )
    _manual_title(session, "C:/shared/clip.mkv", "标题B")

    assert session.translated_title_for_subtitle(
        "C:/shared/clip.srt", target_language="Simplified Chinese"
    ) == "标题A"


def test_conflicting_explicit_subtitle_owners_return_no_title():
    session = VideoSubmissionSession()
    first = _manual_title(session, "C:/archive/source-a.mp4", "标题A")
    second = _manual_title(session, "C:/archive/source-b.mkv", "标题B")
    subtitle = "C:/shared/clip.srt"
    _select_subtitle(session, first, first.upload_selection.video_path, subtitle)
    _select_subtitle(session, second, second.upload_selection.video_path, subtitle)

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_independent_draft_does_not_claim_source_subtitle_lookup():
    session = VideoSubmissionSession()
    video_path = "C:/media/clip.mp4"
    subtitle_path = "C:/media/clip.srt"
    draft = session.create_draft(
        "draft-with-subtitle",
        ArchiveMeta(title="Draft", tid=9),
        UploadSelection(
            video_path=video_path,
            subtitles=(SubtitleTrack(subtitle_path, "en"),),
        ),
    )

    assert session.translated_title_for_subtitle(
        subtitle_path, target_language="Simplified Chinese"
    ) == ""
    source = _manual_title(session, video_path, "来源译名")
    assert source.record_id != draft.record_id
    assert session.translated_title_for_subtitle(
        subtitle_path, target_language="Simplified Chinese"
    ) == "来源译名"


def test_removed_source_record_no_longer_provides_a_subtitle_title():
    session = VideoSubmissionSession()
    record = _manual_title(session, "C:/media/clip.mp4", "片名")
    subtitle = "C:/media/clip.srt"
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "片名"

    session.remove(record.record_id)

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_relocation_preserves_old_and_new_subtitle_name_lookup():
    session = VideoSubmissionSession()
    video = "C:/media/clip.mp4"
    subtitle = "C:/media/clip.srt"
    record = _manual_title(session, video, "片名")
    _select_subtitle(session, record, video, subtitle)

    session.relocate_media(
        {
            video: "C:/package/clip.mp4",
            subtitle: "C:/package/clip.srt",
        }
    )

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "片名"
    assert session.translated_title_for_subtitle(
        "C:/package/clip.srt", target_language="Simplified Chinese"
    ) == "片名"
    assert record.upload_selection.subtitles[0].path == "C:/package/clip.srt"


def test_translated_title_lookup_requires_matching_provenance_language():
    session = VideoSubmissionSession()
    record = _manual_title(session, "C:/media/clip.mp4", "旧译名")
    subtitle = "C:/media/clip.srt"

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Japanese"
    ) == ""
    token = session.begin_request(record.record_id)
    assert session.request_is_current(token)
    assert record.translated_title_language == "Simplified Chinese"

    session.set_media_context(record.record_id, target_language="Japanese")
    assert record.translated_title_language == "Simplified Chinese"
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Japanese"
    ) == ""

    session.update_source_edits(record.record_id, translated_title="新译名")

    assert record.translated_title_language == "Japanese"
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Japanese"
    ) == "新译名"


def test_registered_source_subtitle_can_resolve_a_pure_online_record():
    session = VideoSubmissionSession()
    url = "https://example.test/online"
    record = session.ingest_metadata(
        _online(key=url, source_url=url, media_path="")
    )
    session.set_media_context(record.record_id, target_language="Simplified Chinese")
    session.update_source_edits(record.record_id, translated_title="在线译名")
    subtitle = "C:/custom/subtitles/episode.srt"
    session.register_source_subtitle(subtitle, source_url=url)

    assert record.metadata.media_path == ""
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "在线译名"


def test_registered_transcription_subtitle_resolves_through_its_media_path():
    session = VideoSubmissionSession()
    video = "C:/media/episode.mp4"
    record = session.ingest_metadata(_embedded(video))
    session.set_media_context(record.record_id, target_language="Simplified Chinese")
    session.update_source_edits(record.record_id, translated_title="转录译名")
    subtitle = "C:/transcripts/custom/episode.srt"
    session.register_source_subtitle(subtitle, media_path=video)

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "转录译名"


def test_source_subtitle_registration_waits_for_matching_metadata():
    session = VideoSubmissionSession()
    url = "https://example.test/late-metadata"
    subtitle = "C:/subtitles/episode.srt"
    session.register_source_subtitle(subtitle, source_url=url)

    assert session.records == ()
    assert session.find_by_path(subtitle) is None
    record = session.ingest_metadata(_online(key=url, source_url=url))
    session.set_media_context(record.record_id, target_language="Simplified Chinese")
    session.update_source_edits(record.record_id, translated_title="迟到元数据译名")

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "迟到元数据译名"


def test_source_subtitle_registered_to_different_videos_is_ambiguous():
    session = VideoSubmissionSession()
    first_url = "https://example.test/video-a"
    second_url = "https://example.test/video-b"
    first = session.ingest_metadata(_online(key=first_url, source_url=first_url))
    second = session.ingest_metadata(_online(key=second_url, source_url=second_url))
    for record, title in ((first, "标题A"), (second, "标题B")):
        session.set_media_context(
            record.record_id, target_language="Simplified Chinese"
        )
        session.update_source_edits(record.record_id, translated_title=title)
    subtitle = "C:/transcripts/shared/episode.srt"
    session.register_source_subtitle(subtitle, source_url=first_url)
    session.register_source_subtitle(subtitle, source_url=second_url)

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_unready_explicit_source_link_does_not_fall_back_to_same_stem_neighbor():
    session = VideoSubmissionSession()
    source_url = "https://example.test/unready"
    unready = session.ingest_metadata(
        _online(key=source_url, source_url=source_url, media_path="")
    )
    session.set_media_context(
        unready.record_id, target_language="Simplified Chinese"
    )
    nearby = _manual_title(session, "C:/transcripts/episode.mp4", " nearby title")
    subtitle = "C:/transcripts/episode.srt"
    session.register_source_subtitle(subtitle, source_url=source_url)

    assert unready.source.translated_title == ""
    assert nearby.source.translated_title.strip() == "nearby title"
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_missing_explicit_source_link_does_not_guess_from_same_stem_neighbor():
    session = VideoSubmissionSession()
    nearby = _manual_title(session, "C:/transcripts/episode.mp4", "nearby title")
    subtitle = "C:/transcripts/episode.srt"
    session.register_source_subtitle(
        subtitle, source_url="https://example.test/not-arrived"
    )

    assert nearby.source.translated_title == "nearby title"
    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == ""


def test_relocated_registered_source_subtitle_keeps_both_paths_without_uploading_it():
    session = VideoSubmissionSession()
    video = "C:/media/episode.mp4"
    subtitle = "C:/transcripts/episode.srt"
    record = session.ingest_metadata(_embedded(video))
    session.set_media_context(record.record_id, target_language="Simplified Chinese")
    session.update_source_edits(record.record_id, translated_title="源字幕译名")
    session.register_source_subtitle(subtitle, media_path=video)

    session.relocate_media(
        {
            video: "C:/package/episode.mp4",
            subtitle: "C:/package/subtitles/episode.srt",
        }
    )

    assert session.translated_title_for_subtitle(
        subtitle, target_language="Simplified Chinese"
    ) == "源字幕译名"
    assert session.translated_title_for_subtitle(
        "C:/package/subtitles/episode.srt", target_language="Simplified Chinese"
    ) == "源字幕译名"
    assert record.upload_selection.subtitles == ()
