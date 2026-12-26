from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, QThread, pyqtSignal as Signal

from core.bili_recommendations import VideoSubmissionRecommendation
from gui.bili_upload_queue import UploadTaskState
from gui.pages.bili_upload_page import BiliUploadPage
from media_sink.models import UploadSettings
from media_source.embedded_metadata import VideoMetadata
from subforge_app.tag_groups import TagGroup, tag_groups_to_mapping


class _IdleQueue(QObject):
    task_added = Signal(str)
    task_updated = Signal(str)
    task_failed = Signal(str, object)
    task_removed = Signal(str)

    def tasks(self):
        return iter(())

    @staticmethod
    def counts():
        return {state: 0 for state in UploadTaskState}


class _EmptyDraftStore:
    def load(self):
        return ()


def _page(qtbot, *, api_ready: bool = True) -> BiliUploadPage:
    settings = UploadSettings()
    api_config = SimpleNamespace(
        is_ready=lambda: api_ready,
        provider="fake",
        base_url="https://example.test/v1",
        api_key="fake-key",
        model="fake-model",
    )
    page = BiliUploadPage(
        settings=settings,
        service=SimpleNamespace(settings=settings),
        queue=_IdleQueue(),
        draft_store=_EmptyDraftStore(),
        api_config=api_config,
    )
    page._launch_media_discovery = lambda *_args: None
    qtbot.addWidget(page)
    return page


def _metadata(key: str, title: str) -> VideoMetadata:
    return VideoMetadata(
        key=key,
        title=title,
        description=f"Description for {title}",
        source_url=f"https://example.test/{key}",
        uploader="Uploader",
        handle="Uploader",
        media_path="",
        origin="online",
    )


def _capture_requests(page: BiliUploadPage) -> list[tuple[str, str]]:
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda key, title: requests.append((key, title))
    )
    return requests


@pytest.mark.parametrize(
    ("category", "tags", "expected"),
    [
        (True, True, (True, True, True)),
        (True, False, (True, True, False)),
        (False, True, (True, False, True)),
        (False, False, (True, False, False)),
    ],
)
def test_hidden_session_records_receive_one_combined_request_for_enabled_fields(
    qtbot, category, tags, expected
) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.record_metadata(_metadata("b", "Title B"))
    requests = _capture_requests(page)
    page.set_recommendation_automatic_options(category=category, tags=tags)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert not page.isVisible()
    assert len(requests) == 2
    snapshots = [page.submission_recommendation_request(key) for key, _ in requests]
    assert all(snapshot is not None for snapshot in snapshots)
    assert {
        (
            bool(snapshot["include_title"]),
            bool(snapshot["include_category"]),
            bool(snapshot["include_tags"]),
        )
        for snapshot in snapshots
        if snapshot is not None
    } == {expected}
    page._start_automatic_submissions()
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("category", "tags", "expected"),
    [
        (True, True, (False, True, True)),
        (True, False, (False, True, False)),
        (False, True, (False, False, True)),
        (False, False, None),
    ],
)
def test_existing_translation_requests_only_missing_recommendations(
    qtbot, category, tags, expected
) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    record = page.session.current
    assert record is not None
    page.session.update_source_edits(
        record.record_id, {"translated_title": "已有译名"}, manual=True
    )
    page._apply_derived_fields(record.record_id)
    requests = _capture_requests(page)
    page.set_recommendation_automatic_options(category=category, tags=tags)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    if expected is None:
        assert not requests
        return
    assert len(requests) == 1
    snapshot = page.submission_recommendation_request(requests[0][0])
    assert snapshot is not None
    assert (
        bool(snapshot["include_title"]),
        bool(snapshot["include_category"]),
        bool(snapshot["include_tags"]),
    ) == expected


def test_result_keeps_same_record_busy_until_physical_worker_release(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()
    key = requests[0][0]
    assert page.title_request_worker_started(key)
    assert page.apply_submission_recommendation(
        key,
        VideoSubmissionRecommendation(
            translated_title="译文 A", tid=None, group_ids=(), tags=("tag-a",)
        ),
    )
    assert page.session.current_record_id in page._pending_title_records
    assert not page.archive_form.category_recommendation_button.isEnabled()

    page._start_automatic_submissions()
    assert len(requests) == 1
    page.title_request_worker_finished(key)
    assert page.archive_form.category_recommendation_button.isEnabled()
    page._start_automatic_submissions()
    assert len(requests) == 1


def test_unready_api_does_not_reserve_attempt_and_ready_api_starts_it(qtbot) -> None:
    page = _page(qtbot, api_ready=False)
    page.record_metadata(_metadata("a", "Title A"))
    page.record_metadata(_metadata("b", "Title B"))
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert not requests
    assert not page._automatic_submission_attempts
    page._api_config.is_ready = lambda: True
    page._start_automatic_submissions()
    assert len(requests) == 2


def test_settled_candidate_is_not_recommended_again(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.archive_form.set_category_recommendation_state("failed", busy=False)
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert len(requests) == 1
    snapshot = page.submission_recommendation_request(requests[0][0])
    assert snapshot is not None
    assert bool(snapshot["include_title"])
    assert not bool(snapshot["include_category"])
    assert bool(snapshot["include_tags"])


def test_manually_adjusted_candidate_is_not_included_automatically(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    assert page.archive_form.category_candidate_combo.count() > 1
    page.archive_form.category_candidate_combo.setCurrentIndex(1)
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert len(requests) == 1
    snapshot = page.submission_recommendation_request(requests[0][0])
    assert snapshot is not None
    assert bool(snapshot["include_title"])
    assert not bool(snapshot["include_category"])
    assert bool(snapshot["include_tags"])


def test_request_uses_frozen_prompt_style_and_template_snapshot(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.templates_form.description_template_edit.setPlainText("Before ${desc}")
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    key = requests[0][0]
    original = page.submission_recommendation_request(key)
    assert original is not None
    page.set_recommendation_prompt_compact(False)
    page.templates_form.title_template_edit.setText("Changed ${title}")
    current = page.submission_recommendation_request(key)
    assert current is not None
    assert current["compact_prompt"] is original["compact_prompt"]
    assert current["description"] == original["description"]
    assert current["description_template_snapshot"] == original[
        "description_template_snapshot"
    ]


def test_title_placeholder_expands_from_the_request_snapshot(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.templates_form.apply_settings(
        {
            "tag_groups": tag_groups_to_mapping(
                (TagGroup("Title tag", ("${TRtitle}",), is_default=True),)
            )
        }
    )
    requests = _capture_requests(page)
    page._automatic_submission_ready = True
    page._start_automatic_submissions()

    key = requests[0][0]
    context = page.submission_recommendation_request(key)
    assert context is not None
    assert context["include_title"]
    assert context["groups"][0].tags == ("${TRtitle}",)
    assert page.apply_submission_recommendation(
        key,
        VideoSubmissionRecommendation(
            translated_title="Translated title", tid=None, group_ids=(0,), tags=()
        ),
    )
    record = page.session.current
    assert record is not None
    assert record.form_snapshot.candidates.tag_groups[0].tags == (
        "Translated title",
    )


def test_background_result_only_updates_its_record(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    record_a = page.session.current
    assert record_a is not None
    page.record_metadata(_metadata("b", "Title B"))
    record_b = next(record for record in page.session.records if record.source.title == "Title B")
    page._restore_archive_profile(record_a.record_id)
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    key_b = next(
        key
        for key, _title in requests
        if page._title_request_snapshots[key]["record_id"] == record_b.record_id
    )
    assert page.title_request_worker_started(key_b)
    visible_title = page.archive_form.title_edit.text()
    assert page.apply_submission_recommendation(
        key_b,
        VideoSubmissionRecommendation(
            translated_title="译文 B", tid=None, group_ids=(), tags=("tag-b",)
        ),
    )
    assert page.session.current_record_id == record_a.record_id
    assert page.archive_form.title_edit.text() == visible_title
    assert record_b.source.translated_title == "译文 B"
    assert record_b.archive_meta.title == "译文 B"
    page.title_request_worker_finished(key_b)


def test_background_title_only_result_updates_derived_model_and_later_recommendations(
    qtbot,
) -> None:
    page = _page(qtbot, api_ready=True)
    page.templates_form.title_template_edit.setText("${TRtitle}")
    page.set_recommendation_automatic_options(category=False, tags=False)
    page.record_metadata(_metadata("a", "Title A"))
    record_a = page.session.current
    assert record_a is not None
    page.record_metadata(_metadata("b", "Title B"))
    record_b = next(
        record for record in page.session.records if record.source.title == "Title B"
    )
    page._restore_archive_profile(record_a.record_id)
    requests = _capture_requests(page)
    visible_record_id = page.session.current_record_id
    visible_title = page.archive_form.title_edit.text()
    visible_preview = page.templates_form.title_preview_edit.text()
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    keys_by_record = {
        page._title_request_snapshots[key]["record_id"]: key
        for key, _title in requests
    }
    assert set(keys_by_record) == {record_a.record_id, record_b.record_id}
    key_a = keys_by_record[record_a.record_id]
    key_b = keys_by_record[record_b.record_id]
    assert page.submission_recommendation_request(key_a)["include_title"] is True
    assert page.submission_recommendation_request(key_a)["include_category"] is False
    assert page.submission_recommendation_request(key_a)["include_tags"] is False
    assert page.submission_recommendation_request(key_b)["include_title"] is True
    assert page.submission_recommendation_request(key_b)["include_category"] is False
    assert page.submission_recommendation_request(key_b)["include_tags"] is False

    assert page.title_request_worker_started(key_a)
    assert page.title_request_worker_started(key_b)
    assert page.set_translated_title(key_b, "Localized B")
    assert record_b.source.translated_title == "Localized B"
    assert record_b.archive_meta.title == "Localized B"
    form_snapshot = getattr(record_b, "form_snapshot", None)
    if form_snapshot is not None:
        assert form_snapshot.meta.title == "Localized B"
    assert page.session.current_record_id == visible_record_id == record_a.record_id
    assert page.archive_form.title_edit.text() == visible_title
    assert page.templates_form.title_preview_edit.text() == visible_preview

    page.title_request_worker_finished(key_b)
    page.set_recommendation_automatic_options(category=True, tags=True)
    page._start_automatic_submissions()

    assert len(requests) == 3
    key_b_recommendations = requests[-1][0]
    context = page.submission_recommendation_request(key_b_recommendations)
    assert context is not None
    assert context["record_id"] == record_b.record_id
    assert (
        context["include_title"],
        context["include_category"],
        context["include_tags"],
    ) == (False, True, True)
    assert context["title"] == "Localized B"
    assert page._title_request_snapshots[key_a]["record_id"] == record_a.record_id
    assert page._pending_title_records == {record_a.record_id, record_b.record_id}
    page.title_request_worker_finished(key_b_recommendations)
    page.title_request_worker_finished(key_a)


def test_recommendation_only_result_preserves_existing_title_and_final_text(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    record = page.session.current
    assert record is not None
    page.session.update_source_edits(
        record.record_id, {"translated_title": "Existing translation"}, manual=True
    )
    page._apply_derived_fields(record.record_id)
    page.archive_form.title_edit.setText("Hand-edited final title")
    requests = _capture_requests(page)
    page.set_recommendation_automatic_options(category=True, tags=False)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    key = requests[0][0]
    snapshot = page.submission_recommendation_request(key)
    assert snapshot is not None and not snapshot["include_title"]
    assert (
        bool(snapshot["include_title"]),
        bool(snapshot["include_category"]),
        bool(snapshot["include_tags"]),
    ) == (False, True, False)
    assert page.title_request_worker_started(key)
    assert page.apply_submission_recommendation(
        key,
        VideoSubmissionRecommendation(
            translated_title="Must not apply", tid=None, group_ids=(), tags=()
        ),
    )
    assert record.source.translated_title == "Existing translation"
    assert record.archive_meta.title == "Hand-edited final title"
    assert page.archive_form.title_edit.text() == "Hand-edited final title"
    page.title_request_worker_finished(key)


def test_passive_failure_does_not_loop_but_manual_title_request_can_retry(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()
    key = requests[0][0]
    assert page.title_request_worker_started(key)
    page.cancel_title_request(key, candidate_state="failed")
    page.title_request_worker_finished(key)
    page._start_automatic_submissions()
    assert len(requests) == 1

    record = page.session.current
    assert record is not None
    page._start_title_request(record.record_id, automatic=False)
    assert len(requests) == 2
    assert not bool(
        page.submission_recommendation_request(requests[1][0])["include_category"]
    )


@pytest.mark.parametrize("category,tags", [(True, True), (True, False), (False, True)])
def test_pending_combined_record_blocks_manual_duplicate_but_other_records_start(
    qtbot, category, tags
) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    record_a = page.session.current
    assert record_a is not None
    page.record_metadata(_metadata("b", "Title B"))
    record_b = next(record for record in page.session.records if record.source.title == "Title B")
    page._restore_archive_profile(record_a.record_id)
    requests = _capture_requests(page)
    page.set_recommendation_automatic_options(category=category, tags=tags)
    page._start_title_request(record_a.record_id, automatic=True)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert len(requests) == 2
    assert page._title_request_snapshots[requests[1][0]]["record_id"] == record_b.record_id
    assert not page.archive_form.category_recommendation_button.isEnabled()
    assert not page._recommendations.request_combined(manual=True)


def test_title_only_automatic_request_keeps_recommendations_available(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.set_recommendation_automatic_options(category=False, tags=False)
    requests = _capture_requests(page)
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    key = requests[0][0]
    assert page.title_request_worker_started(key)
    assert not page.source_form.translate_button.isEnabled()
    assert page.archive_form.category_recommendation_button.isEnabled()
    page.cancel_title_request(key)
    assert page.archive_form.category_recommendation_button.isEnabled()
    page.title_request_worker_finished(key)
    assert page.archive_form.category_recommendation_button.isEnabled()


def test_record_without_source_title_uses_its_own_final_title_for_recommendations(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("draft", "Temporary source title"))
    record = page.session.current
    assert record is not None
    record.source.title = ""
    page.archive_form.title_edit.setText("Draft final title")
    requests = _capture_requests(page)
    page._auto_recommendation_options = {"category": True, "tags": True}
    page._automatic_submission_ready = True

    page._start_automatic_submissions()

    assert len(requests) == 1
    context = page.submission_recommendation_request(requests[0][0])
    assert context is not None
    assert context["title"] == "Draft final title"
    assert context["source_title"] == ""
    assert not context["include_title"]
    assert record.source.translated_title == ""
    assert record.archive_meta.title == "Draft final title"


def test_preflight_style_cancel_keeps_worker_gate_until_release(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    requests = _capture_requests(page)
    page._automatic_submission_ready = True
    page._start_automatic_submissions()
    key = requests[0][0]
    assert page.title_request_worker_started(key)

    page._cancel_current_automatic_submission("cancelled")

    assert page.session.current_record_id in page._pending_title_records
    assert not page.archive_form.category_recommendation_button.isEnabled()
    assert not page._recommendations.request_combined(manual=True)
    assert not page.apply_submission_recommendation(
        key,
        VideoSubmissionRecommendation(
            translated_title="late", tid=None, group_ids=(), tags=()
        ),
    )
    page.title_request_worker_finished(key)
    assert page.session.current_record_id not in page._pending_title_records
    assert page.archive_form.category_recommendation_button.isEnabled()


class _FakeRecommendationThread(QThread):
    result_ready = Signal(object, object)

    def __init__(self, key: str, result: VideoSubmissionRecommendation) -> None:
        super().__init__()
        self.key = key
        self.result = result

    def run(self) -> None:
        self.result_ready.emit(self.key, self.result)


@pytest.mark.serial
def test_real_qthread_result_applies_before_physical_release(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    requests = _capture_requests(page)
    page._automatic_submission_ready = True
    page._start_automatic_submissions()
    key = requests[0][0]
    result = VideoSubmissionRecommendation(
        translated_title="Thread translation", tid=None, group_ids=(), tags=("thread-tag",)
    )
    worker = _FakeRecommendationThread(key, result)
    assert page.title_request_worker_started(key)
    worker.result_ready.connect(page.apply_submission_recommendation)

    worker.start()
    qtbot.waitUntil(
        lambda: not worker.isRunning()
        and bool(page._title_request_snapshots.get(key, {}).get("result_applied"))
    )

    assert page.session.current.source.translated_title == "Thread translation"
    assert page.session.current_record_id in page._pending_title_records
    page.title_request_worker_finished(key)
    assert page.session.current_record_id not in page._pending_title_records
