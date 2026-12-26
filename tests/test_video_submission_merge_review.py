from __future__ import annotations

import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal as Signal

from core.bili_recommendations import TagRecommendation, VideoSubmissionRecommendation
from core.llm.types import APIConfig
from gui.bili_upload_queue import UploadTaskState
from gui.pages.bili_upload_page import BiliUploadPage
from media_sink.models import ArchiveMeta, UploadSelection, UploadSettings
from media_source.embedded_metadata import VideoMetadata
from subforge_app.file_matching import find_matching_media
from subforge_app.tag_groups import TagGroup


class _Queue(QObject):
    task_added = Signal(str)
    task_updated = Signal(str)
    task_failed = Signal(str, object)
    task_removed = Signal(str)

    def tasks(self):
        return ()

    def counts(self):
        return {state: 0 for state in UploadTaskState}


class _CredentialStore:
    directory = ""
    credential_path = ""
    metadata_path = ""


class _Service:
    def __init__(self, settings: UploadSettings) -> None:
        self.settings = settings
        self.credential_store = _CredentialStore()
        self.client_factory = object()


class _DraftStore:
    def load(self):
        return []

    def save_all(self, _drafts):
        return True


class _WorkerSink:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, operation, completed, failed, released):
        self.calls.append((operation, completed, failed, released))
        return object()


def _page(qtbot, settings: UploadSettings | None = None) -> BiliUploadPage:
    settings = settings or UploadSettings(default_copyright=1)
    page = BiliUploadPage(
        settings=settings,
        service=_Service(settings),
        queue=_Queue(),
        draft_store=_DraftStore(),
    )
    qtbot.addWidget(page)
    page._launch_media_discovery = lambda *_args: None
    return page


def _metadata(
    path: str = "", *, url: str = "", title: str = "Source title", origin: str = "embedded"
) -> VideoMetadata:
    return VideoMetadata(
        key=url or path or title,
        title=title,
        description="Source description",
        source_url=url,
        uploader="Uploader",
        handle="uploader",
        media_path=path,
        origin=origin,
    )


def test_local_file_record_accepts_metadata_after_only_a_path_was_selected(qtbot, tmp_path):
    page = _page(qtbot)
    video = tmp_path / "local.mp4"
    video.write_bytes(b"video")
    page.archive_form.video_path_edit.setText(str(video))
    record = page.session.current

    assert record is not None
    assert record.source.title == ""
    page.record_metadata(_metadata(str(video)))

    assert page.session.current is record
    assert record.source.title == "Source title"
    assert record.source.description == "Source description"


def test_editing_one_source_field_leaves_other_metadata_fields_importable(qtbot, tmp_path):
    page = _page(qtbot)
    video = tmp_path / "local.mp4"
    video.write_bytes(b"video")
    page.archive_form.video_path_edit.setText(str(video))
    page.source_form.title_edit.setText("My title")

    page.record_metadata(
        _metadata(str(video), title="Parsed title", url="https://example.test/watch")
    )

    record = page.session.current
    assert record is not None
    assert record.source.title == "My title"
    assert record.source.url == "https://example.test/watch"
    assert record.source.description == "Source description"
    assert record.source.uploader == "Uploader"


def test_intentionally_cleared_source_field_stays_protected(qtbot, tmp_path):
    page = _page(qtbot)
    video = tmp_path / "local.mp4"
    video.write_bytes(b"video")
    page.record_metadata(_metadata(str(video), title="Original"))
    page.source_form.title_edit.clear()

    page.record_metadata(_metadata(str(video), title="Reparsed"))

    assert page.session.current.source.title == ""
    assert "title" in page.session.current.source.manually_edited_fields


def test_downloading_same_url_updates_authoritative_form_snapshot(qtbot, tmp_path):
    page = _page(qtbot)
    url = "https://example.test/watch?v=clip"
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    page.record_metadata(_metadata(url=url, title="Online", origin="online"))
    record = page.session.current
    assert record is not None
    assert record.form_snapshot.selection.video_path == ""

    page.record_metadata(_metadata(str(video), url=url, title="Online", origin="online"))

    assert len(page.session.records) == 1
    assert record.upload_selection.video_path == str(video)
    assert record.form_snapshot.selection.video_path == str(video)
    assert page.archive_form.selection().video_path == str(video)


def test_capturing_a_loaded_draft_does_not_make_metadata_claim_its_path(qtbot, tmp_path):
    page = _page(qtbot)
    path = str(tmp_path / "shared.mp4")
    draft = page.session.create_draft(
        "draft-shared",
        ArchiveMeta(title="Saved draft", tid=9),
        UploadSelection(video_path=path),
    )
    page._restore_archive_profile(draft.record_id)
    page._capture_current_form()

    assert page.session.find_by_path(path) is None
    page.record_metadata(_metadata(path))
    source = page.session.find_by_path(path)

    assert source is not None
    assert source.record_id != draft.record_id
    assert page.session.get(draft.record_id) is draft


def test_new_source_record_uses_upload_defaults_once(qtbot):
    settings = UploadSettings(
        default_tid=24,
        default_copyright=2,
        default_source="https://example.test/default-source",
    )
    page = _page(qtbot, settings)
    page.record_metadata(_metadata(url="https://example.test/watch", origin="online"))
    record = page.session.current
    assert record is not None
    assert record.archive_meta.tid == 24
    assert record.archive_meta.copyright == 2
    assert record.archive_meta.source == "https://example.test/default-source"

    page.archive_form.title_edit.setText("Edited")
    page.archive_form.set_tid(72)
    page.archive_form.original_radio.setChecked(True)
    page.record_metadata(
        _metadata(url="https://example.test/watch", title="Reparsed", origin="online")
    )

    assert record.archive_meta.tid == 72
    assert record.archive_meta.copyright == 1
    assert record.archive_meta.source == ""


def test_relocate_media_during_preflight_is_applied_after_snapshot_release(qtbot, tmp_path):
    page = _page(qtbot)
    original = tmp_path / "video.mp4"
    original.write_bytes(b"video")
    moved = tmp_path / "package" / "video.mp4"
    page.record_metadata(_metadata(str(original)))
    record = page.session.current
    assert record is not None
    snapshot_before = page.session.snapshot(record.record_id)
    form_before = page.archive_form.session_snapshot()
    page._submission_busy = True

    page.relocate_media({str(original): str(moved)})

    assert page.session.snapshot(record.record_id) == snapshot_before
    assert page.archive_form.session_snapshot() == form_before
    assert page._deferred_media_moves == [{str(original): str(moved)}]

    page._finish_submission_preflight()

    assert record.upload_selection.video_path == str(moved)
    assert page.archive_form.selection().video_path == str(moved)
    assert not page._deferred_media_moves


def test_title_result_keeps_same_record_gate_until_worker_finished(qtbot):
    page = _page(qtbot)
    page.record_metadata(_metadata(title="Needs translation"))
    page.set_language_provider(lambda: ("English", "Chinese"))
    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))
    record = page.session.current
    assert record is not None

    page._start_title_request(record.record_id, automatic=False)
    key = keys[-1]
    context = page.submission_recommendation_request(key)
    assert context["include_title"] is True
    assert context["include_category"] is False
    assert context["include_tags"] is False
    assert page.title_request_worker_started(key)
    assert page.set_translated_title(key, "翻译结果")

    assert record.record_id in page._pending_title_records
    assert not page.source_form.translate_button.isEnabled()
    page._start_title_request(record.record_id, automatic=False)
    assert keys == [key]

    page.title_request_worker_finished(key)

    assert record.record_id not in page._pending_title_records
    assert page.source_form.translate_button.isEnabled()


def test_manual_title_translation_keeps_candidates_and_never_starts_recommendation(
    qtbot,
):
    page = _page(qtbot)
    page.record_metadata(_metadata(title="Needs translation"))
    page.set_language_provider(lambda: ("English", "Chinese"))
    workers = _WorkerSink()
    page._recommendations._launch_worker = workers
    page._recommendations._page_visible = lambda: True
    record = page.session.current
    assert record is not None
    tid = next(
        candidate_tid
        for candidate_tid, _name in page.archive_form.recommendation_categories()
        if candidate_tid != page.archive_form.archive_meta().tid
    )
    page.archive_form.set_recommendation_candidates(
        tags=("已有标签",), tid=tid
    )
    page._recommendations.adopt_completed_results(category=True, tags=True)
    before = page.archive_form.candidate_snapshot()
    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))

    page.source_form.translate_button.click()

    key = keys[-1]
    context = page.submission_recommendation_request(key)
    assert context["include_title"] is True
    assert context["include_category"] is False
    assert context["include_tags"] is False
    assert page.archive_form.candidate_snapshot() == before
    assert page.title_request_worker_started(key)
    assert page.set_translated_title(key, "Manual translation")
    assert page.archive_form.candidate_snapshot() == before
    assert workers.calls == []

    page.title_request_worker_finished(key)

    assert page.archive_form.candidate_snapshot() == before
    assert workers.calls == []


def test_combined_recommendation_renders_tag_group_after_translation_without_duplicate_request(
    qtbot,
):
    page = _page(qtbot)
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    worker_sink = _WorkerSink()
    page._recommendations._launch_worker = worker_sink
    page._recommendations._page_visible = lambda: True
    page.templates_form.apply_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": ({"name": "翻译标签", "tags": ("${TRtitle}",)},),
        }
    )
    page.record_metadata(_metadata(title="Original title"))
    page.set_language_provider(lambda: ("English", "Chinese"))
    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))
    record = page.session.current
    assert record is not None

    page._start_title_request(record.record_id, automatic=True)
    key = keys[-1]
    context = page.submission_recommendation_request(key)
    assert "title_template" not in context
    assert "title_template_snapshot" not in context
    assert context["groups"][0].tags == ("${TRtitle}",)
    assert page.title_request_worker_started(key)

    assert page.apply_submission_recommendation(
        key, VideoSubmissionRecommendation("Localized title", None, (0,), ())
    )
    assert page.archive_form.candidate_snapshot().tag_groups == (
        TagGroup("翻译标签", ("Localized title",)),
    )
    assert page._pending_title_records == {record.record_id}

    page.title_request_worker_finished(key)

    assert not worker_sink.calls
    assert page.archive_form.candidate_snapshot().tag_groups == (
        TagGroup("翻译标签", ("Localized title",)),
    )


@pytest.mark.parametrize(
    "change",
    (
        "download_media",
        "source",
        "translated_title",
        "templates_and_groups",
        "api_languages",
    ),
)
def test_combined_recommendation_preserves_valid_source_and_rejects_changed_title_inputs(
    qtbot, tmp_path, change
):
    """Accept media/template edits, but protect title inputs changed in flight."""
    page = _page(qtbot)
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    worker_sink = _WorkerSink()
    page._recommendations._launch_worker = worker_sink
    page._recommendations._page_visible = lambda: True
    page.set_language_provider(lambda: ("English", "Chinese"))
    page.templates_form.apply_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": (
                {"name": "原标签组", "tags": ("原标签", "${TRtitle}")},
            ),
        }
    )
    url = "https://example.test/watch"
    page.record_metadata(_metadata(url=url, title="Original", origin="online"))
    record = page.session.current
    assert record is not None
    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))
    page.request_missing_titles()
    assert len(keys) == 1
    key = keys[0]
    page.submission_recommendation_request(key)
    assert page.title_request_worker_started(key)

    original_meta = page.archive_form.archive_meta()
    if change == "download_media":
        video = tmp_path / "video.mp4"
        cover = tmp_path / "cover.jpg"
        subtitle = tmp_path / "source.en.srt"
        video.write_bytes(b"video")
        cover.write_bytes(b"cover")
        subtitle.write_text("source cues", encoding="utf-8")
        page.record_metadata(
            _metadata(str(video), url=url, title="Original", origin="online")
        )
        page.archive_form.cover_path_edit.setText(str(cover))
        page.archive_form.adopt_discovered_subtitles(str(video), (str(subtitle),))
    elif change == "source":
        page.source_form.title_edit.setText("Changed source")
        page.source_form.description_edit.setPlainText("Changed description")
    elif change == "translated_title":
        page.source_form.translated_title_edit.setText("Manual title")
    elif change == "templates_and_groups":
        page.templates_form.title_template_edit.setText("新版 ${TRtitle}")
        page.templates_form.apply_settings(
            {
                "title_template": "新版 ${TRtitle}",
                "description_template": "${desc}",
                "tag_groups": (
                    {"name": "新标签组", "tags": ("已修改",)},
                ),
            }
        )
    elif change == "api_languages":
        page.on_api_config_changed(
            APIConfig(base_url="https://api.example.test/v1", model="new-model")
        )
        page.set_language_provider(lambda: ("Japanese", "Chinese"))
    else:  # pragma: no cover - protected by the parameter list
        raise AssertionError(f"unexpected change: {change}")

    source_values = (
        page.source_form.title_edit.text(),
        page.source_form.translated_title_edit.text(),
        page.source_form.description_edit.toPlainText(),
    )
    current_meta = page.archive_form.archive_meta()
    current_candidates = page.archive_form.candidate_snapshot()
    accepted = page.apply_submission_recommendation(
        key, VideoSubmissionRecommendation("Localized", 122, (0,), ("single",))
    )

    if change in {"source", "translated_title", "api_languages"}:
        assert accepted is False
        assert (
            page.source_form.title_edit.text(),
            page.source_form.translated_title_edit.text(),
            page.source_form.description_edit.toPlainText(),
        ) == source_values
        assert page.archive_form.archive_meta() == current_meta
        assert page.archive_form.candidate_snapshot() == current_candidates
        assert page.session.get(record.record_id).source.translated_title != "Localized"
        assert "combined" not in record.recommendation_candidates
        assert record.record_id in page._pending_title_records
        assert page.source_form.translate_button.isEnabled() is False

        if change == "source":
            assert source_values == (
                "Changed source", "", "Changed description"
            )
        elif change == "translated_title":
            assert source_values[1] == "Manual title"
        else:
            assert source_values[1] == ""

        page.title_request_worker_finished(key)
        assert record.record_id not in page._pending_title_records
        assert page.source_form.translate_button.isEnabled() is True
        page._recommendations._auto_timer.stop()
        return

    assert accepted is True
    page.title_request_worker_finished(key)

    candidate = page.archive_form.candidate_snapshot()
    assert page.source_form.translated_title_edit.text() == "Localized"
    assert candidate.category_tid == 122
    assert candidate.tags == ("single",)
    assert candidate.tag_groups == (
        TagGroup("原标签组", ("原标签", "Localized")),
    )
    assert candidate.category_state == "success"
    assert candidate.tag_state == "success"
    assert page.archive_form.archive_meta().tid == original_meta.tid
    assert page.archive_form.archive_meta().tags == original_meta.tags

    page._recommendations._auto_timer.stop()
    page._recommendations._start_automatic_requests()
    assert worker_sink.calls == []

    recommendation_text = " ".join(
        (
            page.archive_form.category_recommendation_label.text(),
            page.archive_form.tag_group_recommendation_label.text(),
            page.archive_form.tag_recommendation_label.text(),
        )
    )
    assert all(
        marker not in recommendation_text for marker in ("修改前", "已修改", "过期")
    )


def test_standalone_tag_recommendation_keeps_snapshot_after_metadata_refresh(qtbot):
    page = _page(qtbot)
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    worker_sink = _WorkerSink()
    controller = page._recommendations
    controller._launch_worker = worker_sink
    controller._page_visible = lambda: True
    page.templates_form.apply_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": ({"name": "原标签组", "tags": ("原标签",)},),
        }
    )
    url = "https://example.test/watch"
    page.record_metadata(_metadata(url=url, title="Original", origin="online"))
    record = page.session.current
    assert record is not None
    page.set_translated_title(record.record_id, "Existing")
    controller.set_automatic_enabled(category=False, tags=False)

    assert controller.request("tags", manual=True)
    assert len(worker_sink.calls) == 1
    _operation, completed, _failed, released = worker_sink.calls[0]
    cancel_event = controller._states["tags"].cancel_event

    page.source_form.title_edit.setText("Changed")
    page.templates_form.title_template_edit.setText("模板 ${title}")
    page.record_metadata(
        replace(
            _metadata(url=url, title="Refreshed", origin="online"),
            description="Refreshed source description",
        )
    )
    completed(TagRecommendation((), ("original suggestion",)))
    released()

    candidate = page.archive_form.candidate_snapshot()
    assert candidate.tags == ("original suggestion",)
    assert candidate.tag_state == "success"
    assert not cancel_event.is_set()
    recommendation_text = " ".join(
        (
            page.archive_form.category_recommendation_label.text(),
            page.archive_form.tag_group_recommendation_label.text(),
            page.archive_form.tag_recommendation_label.text(),
        )
    )
    assert all(
        marker not in recommendation_text for marker in ("修改前", "已修改", "过期")
    )
    assert len(worker_sink.calls) == 1


def test_background_combined_recommendation_restores_without_independent_requests(
    qtbot,
):
    page = _page(qtbot)
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    worker_sink = _WorkerSink()
    page._recommendations._launch_worker = worker_sink
    page._recommendations._page_visible = lambda: True
    page.templates_form.apply_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": ({"name": "翻译标签", "tags": ("${TRtitle}",)},),
        }
    )
    page.set_language_provider(lambda: ("English", "Chinese"))
    page.record_metadata(
        _metadata(url="https://example.test/first", title="First", origin="online")
    )
    first = page.session.current
    assert first is not None
    page.record_metadata(
        _metadata(url="https://example.test/second", title="Second", origin="online")
    )
    second = page.session.find_by_url("https://example.test/second")
    assert second is not None
    assert page.session.current_record_id == first.record_id

    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))
    page._start_title_request(second.record_id, automatic=True)
    key = keys[-1]
    assert page.submission_recommendation_request(key)["include_category"]
    assert page.title_request_worker_started(key)
    assert page.apply_submission_recommendation(
        key, VideoSubmissionRecommendation("Translated second", 122, (0,), ("tag",))
    )
    page.title_request_worker_finished(key)

    assert page.session.current_record_id == first.record_id
    assert second.recommendation_context["states"] == {
        "category": "success",
        "tags": "success",
    }
    assert second.recommendation_context["signatures"]["category"] is not None

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    page._recommendations._auto_timer.stop()
    page._recommendations._start_automatic_requests()

    assert page.archive_form.candidate_snapshot().category_tid == 122
    assert page.archive_form.candidate_snapshot().tags == ("tag",)
    assert worker_sink.calls == []

    page.archive_selector.setCurrentIndex(page.archive_selector.findData(first.record_id))
    second.recommendation_revision += 1
    page._restore_archive_profile(second.record_id)
    preserved = page.archive_form.candidate_snapshot()
    assert preserved.category_tid == 122
    assert preserved.tags == ("tag",)
    assert preserved.category_state == "success"
    assert preserved.tag_state == "success"
    markers = ("\u4fee\u6539\u524d", "\u5df2\u4fee\u6539", "\u8fc7\u671f")
    for label in (
        page.archive_form.category_recommendation_label,
        page.archive_form.tag_recommendation_label,
    ):
        assert not any(marker in label.text() for marker in markers)
    page._recommendations._auto_timer.stop()
    page._recommendations._start_automatic_requests()
    assert worker_sink.calls == []
    assert page._recommendations.request("category", manual=True)
    assert page._recommendations.request("tags", manual=True)
    assert len(worker_sink.calls) == 2


@pytest.mark.parametrize("disabled_kind", ["category", "tags"])
def test_background_title_result_preserves_disabled_finished_candidates(
    qtbot, disabled_kind
):
    page = _page(qtbot)
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    worker_sink = _WorkerSink()
    page._recommendations._launch_worker = worker_sink
    page._recommendations._page_visible = lambda: True
    page.set_language_provider(lambda: ("English", "Chinese"))
    page.templates_form.apply_settings(
        {
            "title_template": "${TRtitle}",
            "description_template": "${desc}",
            "tag_groups": ({"name": "常用", "tags": ("${TRtitle}",)},),
        }
    )
    page.record_metadata(
        _metadata(url="https://example.test/first", title="First", origin="online")
    )
    first = page.session.current
    assert first is not None
    page.record_metadata(
        _metadata(url="https://example.test/second", title="Second", origin="online")
    )
    second = page.session.find_by_url("https://example.test/second")
    assert second is not None
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    if disabled_kind == "category":
        preserved_tid = next(
            candidate_tid
            for candidate_tid, _name in page.archive_form.recommendation_categories()
            if candidate_tid != page.archive_form.archive_meta().tid
        )
        page.archive_form.set_category_recommendation(preserved_tid)
        page.archive_form.set_category_recommendation_state("success", busy=False)
    else:
        page.archive_form.set_tag_recommendations((), ("第二稿已有标签",))
        page.archive_form.set_tag_recommendation_state("success", busy=False)
        preserved_tid = None
    page._recommendations.adopt_completed_results(
        category=disabled_kind == "category",
        tags=disabled_kind == "tags",
    )
    page._capture_current_form()
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    page.set_recommendation_automatic_options(
        category=disabled_kind != "category",
        tags=disabled_kind != "tags",
    )
    page._recommendations._auto_timer.stop()
    keys: list[str] = []
    page.translate_title_requested.connect(lambda key, _title: keys.append(key))

    page._start_title_request(second.record_id, automatic=True)
    key = keys[-1]
    context = page.submission_recommendation_request(key)
    assert context["include_category"] is (disabled_kind != "category")
    assert context["include_tags"] is (disabled_kind != "tags")
    assert page.title_request_worker_started(key)
    result = VideoSubmissionRecommendation(
        "Second localized",
        next(
            candidate_tid
            for candidate_tid, _name in page.archive_form.recommendation_categories()
            if candidate_tid != page.archive_form.archive_meta().tid
        ),
        (0,),
        ("new suggestion",),
    )
    assert page.apply_submission_recommendation(key, result)
    page.title_request_worker_finished(key)

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    page._recommendations._auto_timer.stop()
    page._recommendations._start_automatic_requests()

    candidates = page.archive_form.candidate_snapshot()
    if disabled_kind == "category":
        assert candidates.category_tid == preserved_tid
        assert candidates.category_state == "success"
    else:
        assert candidates.tags == ("第二稿已有标签",)
        assert candidates.tag_state == "success"
    assert worker_sink.calls == []


def test_reprint_source_uses_metadata_url_and_manual_clear_survives_reparse(
    qtbot,
):
    settings = UploadSettings(default_copyright=2, default_source="")
    page = _page(qtbot, settings)
    url = "https://example.test/watch"
    page.record_metadata(_metadata(url=url, title="Original", origin="online"))
    record = page.session.current
    assert record is not None
    assert record.archive_meta.source == url

    source_edit = page.archive_form.source_edit
    source_edit.setFocus()
    source_edit.selectAll()
    from PyQt5.QtCore import Qt

    qtbot.keyClick(source_edit, Qt.Key_Backspace)
    assert record.archive_meta.source == ""
    assert record.archive_source_manually_edited

    page.record_metadata(_metadata(url=url, title="Reparsed", origin="online"))

    assert page.session.current.archive_meta.source == ""


def test_reprint_source_is_filled_when_url_arrives_after_path_and_draft_is_protected(
    qtbot, tmp_path
):
    settings = UploadSettings(default_copyright=2, default_source="")
    page = _page(qtbot, settings)
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    page.record_metadata(_metadata(str(video), title="Local"))
    record = page.session.current
    assert record is not None
    assert record.archive_meta.source == ""

    url = "https://example.test/clip"
    page.record_metadata(
        VideoMetadata(
            key=url,
            title="Local",
            description="Source description",
            source_url=url,
            media_path=str(video),
            origin="online",
        )
    )
    assert record.archive_meta.source == url

    page.archive_form.source_edit.clear()
    page.session.associate_draft(record.record_id, "draft-source-protection")
    assert record.draft_id == "draft-source-protection"
    page.record_metadata(
        VideoMetadata(
            key=url,
            title="Local",
            description="Source description",
            source_url="https://example.test/changed",
            media_path=str(video),
            origin="online",
        )
    )

    assert record.archive_meta.source == ""


def test_relocated_seeded_subtitle_remains_automatic_and_queued_snapshot_is_unchanged(
    qtbot, tmp_path
):
    page = _page(qtbot)
    queue_snapshots: dict[str, object] = {}

    def submit(_service, meta, selection):
        queue_snapshots["task"] = SimpleNamespace(meta=meta, selection=selection)
        return "task"

    page.queue.submit = submit
    page.queue.task = lambda task_id: queue_snapshots.get(task_id)
    page.set_language_provider(lambda: ("English", "Simplified Chinese"))
    original_video = tmp_path / "clip.mp4"
    original_subtitle = tmp_path / "clip.srt"
    original_video.write_bytes(b"video")
    original_subtitle.write_text("source cues", encoding="utf-8")
    page.record_metadata(_metadata(str(original_video), title="Clip"))
    record = page.session.current
    assert record is not None
    assert len(page.archive_form.selection().subtitles) == 1
    assert record.form_snapshot.seeded_subtitle_paths

    queued_selection = page.archive_form.selection()
    queued_meta = page.archive_form.archive_meta()
    task_id = page.queue.submit(page.service, queued_meta, queued_selection)
    moved_root = tmp_path / "package"
    moved_root.mkdir()
    moved_video = moved_root / original_video.name
    moved_subtitle = moved_root / original_subtitle.name
    original_video.rename(moved_video)
    original_subtitle.rename(moved_subtitle)
    page.relocate_media(
        {str(original_video): str(moved_video), str(original_subtitle): str(moved_subtitle)}
    )

    assert record.form_snapshot.seeded_subtitle_paths == (
        os.path.normcase(str(moved_subtitle)),
    )
    translated = moved_root / "译文_clip.srt"
    translated.write_text("translated cues", encoding="utf-8")
    page.session.set_media_context(record.record_id, search_root=str(tmp_path))
    record.media_scan_pending = True
    scan_token = page.session.begin_media_scan(record.record_id)
    page._apply_discovered_media(
        scan_token,
        str(moved_video),
        find_matching_media(moved_video, tmp_path),
    )

    tracks = page.archive_form.selection().subtitles
    assert {(track.path, track.lan) for track in tracks} == {
        (str(moved_subtitle), "en"),
        (str(translated), "zh"),
    }
    assert record.form_snapshot.seeded_subtitle_paths == tuple(
        sorted(
            (
                os.path.normcase(str(moved_subtitle)),
                os.path.normcase(str(translated)),
            )
        )
    )
    translation_row = next(
        row
        for row in page.archive_form.subtitle_list.rows
        if row.path_edit.text() == str(translated)
    )
    page.archive_form.subtitle_list.remove_row(translation_row)
    scan_token = page.session.begin_media_scan(record.record_id)
    page._apply_discovered_media(
        scan_token,
        str(moved_video),
        find_matching_media(moved_video, tmp_path),
    )
    assert [track.path for track in page.archive_form.selection().subtitles] == [
        str(moved_subtitle)
    ]
    queued = page.queue.task(task_id)
    assert queued.selection == queued_selection
    assert queued.meta == queued_meta


def test_copy_all_includes_candidates_templates_and_final_values_with_clear_labels(
    qtbot, monkeypatch
):
    page = _page(qtbot)
    page.templates_form.apply_settings(
        {
            "title_template": "【${TRtitle}】",
            "description_template": "${desc}\n整理版",
        }
    )
    page.record_metadata(
        _metadata(title="Original", url="https://example.test/watch")
    )
    page.source_form.translated_title_edit.setText("Localized")
    page.archive_form.title_edit.setText("Final title")
    page.archive_form.description_edit.setPlainText("Final description")
    page.archive_form.tags_edit.setText("Final tag")
    candidate_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )
    page.archive_form.set_recommendation_candidates(
        tags=("Candidate tag",), tid=candidate_tid
    )
    assert page._copy_all_source_values()["tag_preview"] == "Candidate tag"

    copied_text: list[str] = []
    monkeypatch.setattr(page.source_form, "copy_text", copied_text.append)
    page.source_form.copy_all_button.click()
    copied = copied_text[-1]

    assert "推荐标签候选（未应用）:\nCandidate tag" in copied
    assert "推荐分区候选（未应用）:\n" in copied
    assert "标题模板预览:\n【Localized】" in copied
    assert "简介模板预览:\nSource description\n整理版" in copied
    assert "最终投稿标题:\nFinal title" in copied
    assert "最终投稿简介:\nFinal description" in copied
    assert "最终投稿标签:\nFinal tag" in copied
