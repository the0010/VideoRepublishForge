from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal as Signal
from PyQt5.QtWidgets import QScrollArea

from core.bili_recommendations import VideoSubmissionRecommendation
from gui.bili_upload_queue import UploadTaskState
from gui.components import video_submission_templates as templates_module
from gui.components.bili_archive_form import BiliArchiveForm
from gui.components.video_source_form import VideoSourceForm
from gui.components.video_submission_templates import VideoSubmissionTemplates
from gui.pages.bili_upload_page import BiliUploadPage
from media_sink.models import UploadSettings
from media_source.embedded_metadata import VideoMetadata
from subforge_app.tag_groups import TagGroup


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


def _page(qtbot) -> BiliUploadPage:
    settings = UploadSettings()
    page = BiliUploadPage(
        settings=settings,
        service=SimpleNamespace(settings=settings),
        queue=_IdleQueue(),
        draft_store=_EmptyDraftStore(),
    )
    # These tests inject metadata directly. Media matching and recommendation
    # calls have their own focused tests and never need the real network here.
    page._launch_media_discovery = lambda *_args: None
    page._recommendations.check_automatic = lambda *, delay_ms: None
    qtbot.addWidget(page)
    return page


def _templates(qtbot) -> VideoSubmissionTemplates:
    widget = VideoSubmissionTemplates()
    qtbot.addWidget(widget)
    return widget


def _var(name: str) -> str:
    return "$" + "{" + name + "}"


def _online_meta(**overrides) -> VideoMetadata:
    values = dict(
        key="https://example.test/watch",
        title="Ultimate Hell Match",
        description="Full description",
        source_url="https://example.test/watch",
        uploader="Ozryl",
        handle="Ozryl",
        media_path="",
        origin="online",
    )
    values.update(overrides)
    return VideoMetadata(**values)


def _embedded_meta(**overrides) -> VideoMetadata:
    values = dict(
        key="C:/downloads/video.mkv",
        title="Ultimate Hell Match",
        description="Embedded description",
        source_url="",
        uploader="Ozryl",
        handle="",
        media_path="C:/downloads/video.mkv",
        origin="embedded",
    )
    values.update(overrides)
    return VideoMetadata(**values)


def _select_record(page: BiliUploadPage, record) -> None:
    index = page.archive_selector.findData(record.record_id)
    assert index >= 0
    page.archive_selector.setCurrentIndex(index)
    assert page.session.current_record_id == record.record_id


def _start_title_request(
    page: BiliUploadPage, *, automatic: bool = False
) -> tuple[str, str]:
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda token, title: requests.append((token, title))
    )
    if automatic:
        record = page.session.current
        assert record is not None
        page._start_title_request(record.record_id, automatic=True)
    else:
        page.source_form.translate_button.click()
    assert len(requests) == 1
    return requests[0]


def _submission_result(title: str, *, tid: int | None = 122):
    return VideoSubmissionRecommendation(
        translated_title=title,
        tid=tid,
        group_ids=(0,),
        tags=("单独推荐",),
    )


def _create_group(
    templates: VideoSubmissionTemplates,
    name: str,
    tags: str,
    *,
    default: bool = False,
) -> None:
    templates.tag_group_new_button.click()
    templates.tag_group_name_edit.setText(name)
    templates.tag_group_tags_edit.setText(tags)
    if default:
        templates.tag_group_default_check.setChecked(True)


def test_template_fields_are_empty_without_saved_settings(qtbot) -> None:
    templates = _templates(qtbot)

    assert not hasattr(templates, "toggle_settings_button")
    assert not templates.settings_widget.isHidden()
    assert templates.settings_widget.isAncestorOf(templates.title_preview_edit)
    assert templates.settings_widget.isAncestorOf(templates.description_preview_edit)
    assert templates.settings_widget.isAncestorOf(templates.copy_all_preview_button)
    assert templates.title_template_edit.text() == ""
    assert templates.description_template_edit.toPlainText() == ""
    result = templates.render_for({})
    assert result.title == ""
    assert result.description == ""



def test_unified_page_has_one_selector_and_one_scroll_area(qtbot) -> None:
    page = _page(qtbot)
    content = page.scroll_area.widget()

    # 稿件内容只有一个滚动区；投稿队列另有自己的任务列表滚动区。
    assert page.content_pane.findChildren(QScrollArea) == [page.scroll_area]
    assert not page.queue_card.isAncestorOf(page.scroll_area)
    assert page.archive_selector.objectName() == "videoSubmissionRecordSelector"
    assert isinstance(page.source_form, VideoSourceForm)
    assert isinstance(page.archive_form, BiliArchiveForm)
    assert isinstance(page.templates_form, VideoSubmissionTemplates)
    assert content.isAncestorOf(page.source_form)
    assert content.isAncestorOf(page.archive_form)
    # 模板与标签组归设置页，页面只持有对象并提供跳转按钮。
    assert not content.isAncestorOf(page.templates_form)
    assert page.templates_form.isHidden()
    assert page.archive_card.isAncestorOf(page.template_settings_button)
    assert page.archive_form.category_candidate_combo is not None
    assert page.archive_form.tag_candidate_edit is not None
    assert not hasattr(page.archive_form, "video_form_tag_preview_apply_button")


def test_archive_profile_removal_is_a_standalone_button(qtbot) -> None:
    page = _page(qtbot)

    assert page.remove_archive_profile_button.text() == "移除当前资料"
    assert not page.remove_archive_profile_button.isHidden()
    assert not page.remove_archive_profile_button.isEnabled()
    assert not hasattr(page, "archive_management_button")

    page.record_metadata(_online_meta())
    record_id = page.session.current_record_id
    assert record_id is not None
    assert page.remove_archive_profile_button.isEnabled()

    page.remove_archive_profile_button.click()

    assert page.session.get(record_id) is None
    assert page.session.current_record_id is None


def test_automatic_titles_fill_all_missing_records_without_duplicate_requests(qtbot):
    page = _page(qtbot)
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))
    page.record_metadata(_online_meta(key="a", source_url="https://example.test/a", title="First"))
    first = page.session.current
    page.record_metadata(_online_meta(key="b", source_url="https://example.test/b", title="Second"))
    second = page.session.find_by_url("https://example.test/b")
    page.record_metadata(_online_meta(key="empty", source_url="https://example.test/empty", title=" "))

    page.request_missing_titles()

    assert [title for _, title in requests] == ["First", "Second"]
    assert page.session.current_record_id == first.record_id
    assert page.set_translated_title(requests[1][0], "第二条")
    assert page.source_form.translated_title_edit.text() == ""
    assert page.set_translated_title(requests[0][0], "第一条")
    page.record_metadata(_online_meta(key="a", source_url="https://example.test/a", title="First"))
    assert len(requests) == 2
    assert page.session.get(first.record_id).source.translated_title == "第一条"
    assert page.session.get(second.record_id).source.translated_title == "第二条"
    assert page.source_form.translated_title_edit.text() == "第一条"


def test_automatic_title_preserves_inflight_edit_and_follows_download_identity(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    record = page.session.current
    request_key, _title = _start_title_request(page)

    page.record_metadata(
        _online_meta(key="C:/video.mkv", media_path="C:/video.mkv")
    )
    page.source_form.translated_title_edit.setText("手动标题")
    assert not page.set_translated_title(request_key, "自动标题")
    assert page.source_form.translated_title_edit.text() == "手动标题"
    assert page.session.get(record.record_id).metadata.media_path == "C:/video.mkv"


@pytest.mark.parametrize(
    "result_kind", ["set_translated_title", "apply_submission_recommendation"]
)
@pytest.mark.parametrize(
    "change", ["source", "manual_translation", "clear_translation", "language"]
)
def test_late_title_result_preserves_user_changes_and_provider_language(
    qtbot, result_kind, change
):
    page = _page(qtbot)
    language_state = ["English", "Simplified Chinese"]
    page.set_language_provider(lambda: tuple(language_state))
    page.record_metadata(_online_meta())
    record = page.session.current
    if change == "clear_translation":
        page.source_form.translated_title_edit.setText("已有译名")
    request_key, _title = _start_title_request(page)
    assert page.title_request_worker_started(request_key)

    if change == "source":
        page.source_form.title_edit.setText("改过的原标题")
        expected_title = "改过的原标题"
        expected_translation = ""
    elif change == "manual_translation":
        page.source_form.translated_title_edit.setText("手填译名")
        expected_title = "Ultimate Hell Match"
        expected_translation = "手填译名"
    elif change == "clear_translation":
        page.source_form.translated_title_edit.clear()
        expected_title = "Ultimate Hell Match"
        expected_translation = ""
    else:
        language_state[1] = "Japanese"
        expected_title = "Ultimate Hell Match"
        expected_translation = ""

    if result_kind == "set_translated_title":
        accepted = page.set_translated_title(request_key, "迟到译名")
    else:
        accepted = page.apply_submission_recommendation(
            request_key, _submission_result("迟到译名")
        )

    assert accepted is False
    assert record.source.title == expected_title
    assert record.source.translated_title == expected_translation
    assert record.record_id in page._pending_title_records
    assert page.source_form.translate_button.isEnabled() is False

    page.title_request_worker_finished(request_key)

    assert record.record_id not in page._pending_title_records
    assert page.source_form.translate_button.isEnabled() is True


def test_automatic_title_can_retry_after_failure_and_rejects_removed_record(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))
    old_record = page.session.current

    page.request_missing_titles()
    page.cancel_title_request(requests[0][0])
    page.request_missing_titles()
    stale_key = requests[1][0]
    page.remove_current_archive_profile()
    assert page.session.get(old_record.record_id) is None

    page.record_metadata(_online_meta())
    page.request_missing_titles()

    assert not page.set_translated_title(stale_key, "过期译文")
    assert page.set_translated_title(requests[2][0], "有效译文")
    assert page.session.current.source.translated_title == "有效译文"


def test_unified_recommendation_returns_to_its_video_after_switching(qtbot):
    page = _page(qtbot)
    _create_group(
        page.templates_form,
        "默认组",
        _var("name") + ", " + _var("TRtitle"),
        default=True,
    )
    page.record_metadata(
        _online_meta(
            key="video-a",
            source_url="https://example.test/a",
            title="A",
            uploader="Alice",
            handle="Alice",
        )
    )
    first = page.session.current
    page.record_metadata(
        _online_meta(
            key="video-b",
            source_url="https://example.test/b",
            title="B",
            uploader="Bob",
            handle="Bob",
        )
    )
    second = page.session.find_by_url("https://example.test/b")
    _select_record(page, first)
    initial_meta = page.archive_form.archive_meta()
    recommended_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != initial_meta.tid
    )
    token, _ = _start_title_request(page, automatic=True)
    _select_record(page, second)

    assert page.apply_submission_recommendation(
        token, _submission_result("A translated", tid=recommended_tid)
    )
    assert page.session.get(first.record_id).source.translated_title == "A translated"
    assert page.session.get(second.record_id).source.translated_title == ""
    assert page.session.get(first.record_id).archive_meta.tags == initial_meta.tags
    assert page.session.get(first.record_id).archive_meta.tid == initial_meta.tid
    assert page.session.get(first.record_id).recommendation_candidates["combined"]

    _select_record(page, first)
    candidate = page.archive_form.candidate_snapshot()
    assert candidate.category_tid == recommended_tid
    assert candidate.tags == ("单独推荐",)
    assert candidate.tag_groups == (
        TagGroup("默认组", ("Alice", "A translated")),
    )
    assert page.archive_form.archive_meta().tags == initial_meta.tags
    assert page.archive_form.archive_meta().tid == initial_meta.tid


def test_unified_recommendation_follows_record_identity_during_path_migration(
    qtbot, tmp_path
):
    page = _page(qtbot)
    page.record_metadata(
        _online_meta(
            key="https://example.test/watch",
            source_url="https://example.test/watch",
            title="Title",
        )
    )
    record = page.session.current
    token, _ = _start_title_request(page, automatic=True)
    media_path = tmp_path / "download.mp4"
    page.record_metadata(
        _online_meta(
            key=str(media_path),
            source_url="https://example.test/watch",
            media_path=str(media_path),
            title="Title",
        )
    )

    assert page.session.current_record_id == record.record_id
    assert page.apply_submission_recommendation(
        token, _submission_result("Translated")
    )
    assert page.session.get(record.record_id).source.translated_title == "Translated"
    assert page.session.find_by_path(str(media_path)).record_id == record.record_id
    assert (
        page.session.find_by_url("https://example.test/watch").record_id
        == record.record_id
    )


def test_unified_recommendation_accepts_source_changed_and_restored(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a", title="Title"))
    record = page.session.current
    token, _ = _start_title_request(page, automatic=True)

    page.source_form.title_edit.setText("Changed")
    page.source_form.title_edit.setText("Title")

    assert page.apply_submission_recommendation(
        token, _submission_result("Stale")
    )
    assert page.session.get(record.record_id).source.translated_title == "Stale"
    assert "combined" in page.session.get(record.record_id).recommendation_candidates


def test_editing_manuscript_keeps_completed_recommendations(qtbot):
    page = _page(qtbot)
    _create_group(page.templates_form, "常用", "组标签")
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a"))
    record = page.session.current
    tid = next(
        tid for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )
    token, _ = _start_title_request(page, automatic=True)
    page.submission_recommendation_request(token)
    assert page.apply_submission_recommendation(
        token, _submission_result("旧译名", tid=tid)
    )
    assert page.archive_form.candidate_snapshot().tags == ("单独推荐",)

    markers = ("\u4fee\u6539\u524d", "\u5df2\u4fee\u6539", "\u8fc7\u671f")
    labels = (
        page.archive_form.category_recommendation_label,
        page.archive_form.tag_recommendation_label,
    )
    page.source_form.title_edit.setText("修改后的原标题")

    candidate = page.archive_form.candidate_snapshot()
    assert candidate.category_tid == tid
    assert candidate.tags == ("单独推荐",)
    assert candidate.category_state == "success"
    assert candidate.tag_state == "success"
    assert not any(marker in label.text() for label in labels for marker in markers)
    assert "combined" in record.recommendation_candidates

    page.record_metadata(_online_meta(key="video-b", source_url="https://example.test/b"))
    other = page.session.find_by_url("https://example.test/b")
    _select_record(page, other)
    _select_record(page, record)

    candidate = page.archive_form.candidate_snapshot()
    assert candidate.category_tid == tid
    assert candidate.tags == ("单独推荐",)
    assert candidate.category_state == "success"
    assert candidate.tag_state == "success"
    assert not any(marker in label.text() for label in labels for marker in markers)

    page.templates_form.title_template_edit.setText("新模板 " + _var("title"))

    candidate = page.archive_form.candidate_snapshot()
    assert candidate.category_tid == tid
    assert candidate.tags == ("单独推荐",)
    assert candidate.category_state == "success"
    assert candidate.tag_state == "success"
    assert not any(marker in label.text() for label in labels for marker in markers)


def test_unified_recommendation_preserves_manual_candidate_edits(qtbot):
    page = _page(qtbot)
    _create_group(page.templates_form, "常用", _var("name"))
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a", title="Title"))
    record = page.session.current
    token, _ = _start_title_request(page, automatic=True)
    page.submission_recommendation_request(token)
    initial = page.archive_form.archive_meta()

    category_tids = [
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != 122
    ]
    manual_tid = category_tids[0]
    page.archive_form.category_candidate_combo.setCurrentIndex(
        page.archive_form.category_candidate_combo.findData(manual_tid)
    )
    tags = page.archive_form.tag_candidate_edit
    tags.selectAll()
    qtbot.keyClicks(tags, "manual-tag")

    assert page.apply_submission_recommendation(
        token, _submission_result("Translated")
    )
    candidate = page.archive_form.candidate_snapshot()
    assert candidate.category_tid == manual_tid
    assert candidate.category_manually_edited
    assert candidate.tags == ("manual-tag",)
    assert candidate.tags_manually_edited
    assert page.archive_form.archive_meta().tags == initial.tags
    assert page.archive_form.archive_meta().tid == initial.tid

    assert page.archive_form.candidate_snapshot().category_state in {
        "success",
        "expired",
    }
    assert page.archive_form.category_recommendation_apply_button.isEnabled()
    page.archive_form.category_recommendation_apply_button.click()
    assert page.archive_form.archive_meta().tid == manual_tid
    page.archive_form.tag_recommendation_apply_button.click()
    assert page.archive_form.archive_meta().tid == manual_tid
    assert "manual-tag" in page.archive_form.archive_meta().tags
    assert page.session.get(record.record_id).source.translated_title == "Translated"


def test_empty_page_keeps_templates_and_manual_submission_fields_available(qtbot):
    page = _page(qtbot)

    assert not page.session.records
    assert page.source_form.title_edit.isEnabled()
    assert page.archive_form.title_edit.isEnabled()
    assert page.templates_form.title_template_edit.isEnabled()

    page.templates_form.title_template_edit.setText("【投稿】" + _var("title"))
    page.archive_form.title_edit.setText("手工填写的标题")

    assert page.session.current is not None
    assert page.session.current.archive_meta.title == "手工填写的标题"
    assert page.templates_form.title_template_edit.text() == (
        "【投稿】" + _var("title")
    )


def test_record_metadata_populates_source_and_final_fields_on_the_same_page(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    record = page.session.current

    assert record is not None
    assert page.source_form.title_edit.text() == "Ultimate Hell Match"
    assert page.source_form.url_edit.text() == "https://example.test/watch"
    assert page.source_form.uploader_edit.text() == "Ozryl"
    assert page.source_form.description_edit.toPlainText() == "Full description"
    assert page.archive_form.title_edit.text() == "Ultimate Hell Match"
    assert page.archive_form.description_edit.toPlainText() == "Full description"
    assert page.archive_form.selection().video_path == ""
    assert page.archive_selector.currentData() == record.record_id


def test_source_metadata_without_local_media_can_be_prepared_on_the_unified_page(
    qtbot, tmp_path
):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.templates_form.title_template_edit.setText(
        "【熟】" + _var("TRtitle")
    )
    page.templates_form.description_template_edit.setPlainText(
        "来源：" + _var("url") + "\n" + _var("desc")
    )
    page.source_form.translated_title_edit.setText("翻译标题")

    assert page.archive_form.title_edit.text() == "【熟】翻译标题"
    assert page.archive_form.description_edit.toPlainText() == (
        "来源：https://example.test/watch\nFull description"
    )
    assert not page.archive_form.validate_snapshot(
        page.archive_form.archive_meta(), page.archive_form.selection()
    ).valid

    video = tmp_path / "video.mp4"
    page.archive_form.video_path_edit.setText(str(video))
    assert page.archive_form.selection().video_path == str(video)
    assert page.session.current.upload_selection.video_path == str(video)


def test_packaging_move_updates_source_identity_and_final_selection(qtbot, tmp_path):
    page = _page(qtbot)
    root = tmp_path / "downloads"
    root.mkdir()
    original = root / "clip.mp4"
    original.write_bytes(b"video")
    page.record_metadata(
        _online_meta(
            key=str(original),
            media_path=str(original),
            download_root=str(root),
        )
    )
    record = page.session.current

    package_dir = root / "clip"
    package_dir.mkdir()
    moved = package_dir / "clip.mp4"
    original.rename(moved)
    page.relocate_media({str(original): str(moved)})

    assert page.session.current_record_id == record.record_id
    assert page.session.current.metadata.media_path == str(moved)
    assert page.session.current.upload_selection.video_path == str(moved)
    assert page.archive_form.selection().video_path == str(moved)
    assert page.session.current.search_root == str(root)
    assert page.session.find_by_path(str(original)).record_id == record.record_id


def test_relocation_preserves_url_aliases_for_the_same_session_record(qtbot, tmp_path):
    page = _page(qtbot)
    original = tmp_path / "clip.mp4"
    original.write_bytes(b"video")
    page.record_metadata(
        _online_meta(key="https://example.test/watch", media_path="")
    )
    record = page.session.current
    page.record_metadata(
        _online_meta(
            key=str(original),
            media_path=str(original),
            source_url="https://example.test/watch",
        )
    )

    moved = tmp_path / "clip" / "clip.mp4"
    moved.parent.mkdir()
    original.rename(moved)
    page.relocate_media({str(original): str(moved)})

    assert (
        page.session.find_by_url("https://example.test/watch").record_id
        == record.record_id
    )
    assert page.session.find_by_path(str(original)).record_id == record.record_id
    assert page.session.find_by_path(str(moved)).record_id == record.record_id
    assert page.session.current.metadata.media_path == str(moved)


def test_relocation_ignores_paths_no_record_holds(qtbot):
    page = _page(qtbot)
    page.record_metadata(
        _online_meta(key="C:/downloads/video.mp4", media_path="C:/downloads/video.mp4")
    )
    record = page.session.current

    page.relocate_media(
        {"C:/downloads/other.srt": "C:/downloads/other/other.srt"}
    )

    assert (
        page.session.get(record.record_id).metadata.media_path
        == "C:/downloads/video.mp4"
    )
    assert page.archive_form.selection().video_path == "C:/downloads/video.mp4"


def test_embedded_origin_does_not_override_online_record(qtbot):
    page = _page(qtbot)
    page.record_metadata(
        _online_meta(key="shared-key", description="Authoritative description")
    )
    record = page.session.current
    page.record_metadata(
        _embedded_meta(
            key="shared-key",
            source_url="https://example.test/watch",
            description="Truncated embedded description",
        )
    )

    assert page.session.current_record_id == record.record_id
    assert page.source_form.description_edit.toPlainText() == "Authoritative description"
    assert page.session.current.metadata.description == "Authoritative description"


def test_online_record_migrates_from_source_url_to_media_path_alias(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="https://example.test/watch", media_path=""))
    record = page.session.current

    page.record_metadata(
        _online_meta(
            key="C:/downloads/video.mp4",
            source_url="https://example.test/watch",
            media_path="C:/downloads/video.mp4",
        )
    )

    assert len(page.session.records) == 1
    assert page.session.current_record_id == record.record_id
    assert page.archive_selector.count() == 1
    assert (
        page.session.find_by_path("C:/downloads/video.mp4").record_id
        == record.record_id
    )


def test_embedded_metadata_migrates_online_record_without_losing_online_values(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    record = page.session.current

    page.record_metadata(
        _embedded_meta(
            key="C:/downloads/video.mkv",
            media_path="C:/downloads/video.mkv",
            source_url="https://example.test/watch",
            description="Truncated embedded description",
        )
    )

    assert len(page.session.records) == 1
    assert record.metadata.media_path == "C:/downloads/video.mkv"
    assert record.source.description == "Full description"
    assert page.archive_selector.count() == 1
    page.record_metadata(_online_meta())
    assert len(page.session.records) == 1
    assert (
        page.session.find_by_url("https://example.test/watch").record_id
        == record.record_id
    )


def test_reparsing_downloaded_url_reuses_the_record_and_keeps_known_path(qtbot):
    page = _page(qtbot)
    parsed = _online_meta()
    page.record_metadata(parsed)
    record = page.session.current
    page.record_metadata(
        _online_meta(
            key="C:/downloads/video.mp4",
            media_path="C:/downloads/video.mp4",
            download_root="C:/downloads",
        )
    )

    page.record_metadata(
        _online_meta(
            key="https://example.test/watch",
            media_path="",
            title="Refreshed Title",
        )
    )

    assert len(page.session.records) == 1
    assert page.session.current_record_id == record.record_id
    assert record.metadata.media_path == "C:/downloads/video.mp4"
    assert record.metadata.download_root == "C:/downloads"
    assert page.archive_selector.count() == 1
    assert page.source_form.title_edit.text() == "Refreshed Title"


def test_translation_result_survives_url_to_media_path_migration(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="https://example.test/watch", media_path=""))
    record = page.session.current
    requested_key, _ = _start_title_request(page)
    page.record_metadata(
        _online_meta(
            key="C:/downloads/video.mp4",
            source_url="https://example.test/watch",
            media_path="C:/downloads/video.mp4",
        )
    )

    assert page.set_translated_title(requested_key, "译名")
    assert page.session.current_record_id == record.record_id
    assert record.source.translated_title == "译名"
    assert page.source_form.translated_title_edit.text() == "译名"
    assert len(page.session.records) == 1


def test_embedded_metadata_merges_into_online_record_and_selector(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="https://example.test/watch", media_path=""))
    record = page.session.current

    page.record_metadata(
        _embedded_meta(
            key="C:/downloads/video.mkv",
            media_path="C:/downloads/video.mkv",
            source_url="https://example.test/watch",
            description="Truncated embedded description",
        )
    )

    assert page.session.current_record_id == record.record_id
    assert page.archive_selector.count() == 1
    assert page.archive_selector.itemData(0) == record.record_id
    assert page.session.current.metadata.description == "Full description"


def test_translated_title_survives_reverse_url_alias_lookup(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="https://example.test/watch", media_path=""))
    record = page.session.current
    page.record_metadata(
        _online_meta(
            key="C:/downloads/video.mp4",
            source_url="https://example.test/watch",
            media_path="C:/downloads/video.mp4",
        )
    )
    page.record_metadata(_online_meta(key="https://example.test/watch", media_path=""))

    assert (
        page.session.find_by_url("https://example.test/watch").record_id
        == record.record_id
    )
    assert page.set_translated_title(record.record_id, "译名")
    assert record.source.translated_title == "译名"
    assert len(page.session.records) == 1


def test_new_record_does_not_steal_view_from_an_already_selected_video(qtbot):
    page = _page(qtbot)
    page.record_metadata(
        _online_meta(key="video-a", source_url="https://example.test/a", title="Video A")
    )
    first = page.session.current
    page.source_form.translated_title_edit.setText("A 译名")
    page.record_metadata(
        _online_meta(key="video-b", source_url="https://example.test/b", title="Video B")
    )

    assert page.session.current_record_id == first.record_id
    assert page.source_form.title_edit.text() == "Video A"
    assert page.source_form.translated_title_edit.text() == "A 译名"
    assert page.archive_selector.count() == 2


def test_translate_button_emits_a_request_for_the_current_record(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    record = page.session.current
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda key, title: requests.append((key, title))
    )

    page.source_form.translate_button.click()

    assert len(requests) == 1
    key, title = requests[0]
    assert key.startswith(page._TITLE_REQUEST_PREFIX)
    assert title == "Ultimate Hell Match"
    context = page.submission_recommendation_request(key)
    assert context["record_id"] == record.record_id
    assert context["source_title"] == title


def test_a_pending_translation_only_blocks_the_video_it_belongs_to(qtbot):
    page = _page(qtbot)
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a", title="A"))
    first = page.session.current
    page.source_form.translate_button.click()
    page.record_metadata(_online_meta(key="video-b", source_url="https://example.test/b", title="B"))
    second = page.session.find_by_url("https://example.test/b")

    _select_record(page, second)
    assert page.source_form.translate_button.isEnabled()
    page.source_form.translate_button.click()
    assert [title for _, title in requests] == ["A", "B"]
    assert page.set_translated_title(requests[0][0], "A 译名")
    assert page.source_form.translated_title_edit.text() == ""
    assert page.set_translated_title(requests[1][0], "B 译名")
    assert page.source_form.translated_title_edit.text() == "B 译名"

    _select_record(page, first)
    assert page.source_form.translated_title_edit.text() == "A 译名"


def test_a_failed_request_releases_the_button_without_writing_a_result(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))

    page.source_form.translate_button.click()
    failed_key = requests[0][0]
    page.cancel_title_request(failed_key)
    assert page.source_form.translate_button.isEnabled()
    assert page.session.current.source.translated_title == ""

    page.source_form.translate_button.click()
    assert len(requests) == 2
    assert page.set_translated_title(requests[1][0], "有效译文")
    assert page.session.current.source.translated_title == "有效译文"


def test_a_pending_request_follows_the_record_through_a_key_migration(qtbot):
    page = _page(qtbot)
    page.record_metadata(
        _online_meta(key="https://example.test/watch", media_path="")
    )
    record = page.session.current
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))
    page.source_form.translate_button.click()
    request_key = requests[0][0]

    page.record_metadata(
        _online_meta(
            key="C:/downloads/a.mkv",
            source_url="https://example.test/watch",
            media_path="C:/downloads/a.mkv",
        )
    )
    assert page.set_translated_title(request_key, "译名")

    assert page.session.current_record_id == record.record_id
    assert record.source.translated_title == "译名"
    assert record.metadata.media_path == "C:/downloads/a.mkv"


def test_removing_a_video_mid_translation_rejects_its_late_result(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    record = page.session.current
    request_key, _ = _start_title_request(page)

    page.remove_current_archive_profile()

    assert page.session.get(record.record_id) is None
    assert not page.set_translated_title(request_key, "过期译文")
    assert not page.session.records


def test_the_translate_button_is_disabled_without_a_source_title(qtbot):
    page = _page(qtbot)

    assert not page.source_form.translate_button.isEnabled()
    page.record_metadata(_online_meta(title=" "))
    assert not page.source_form.translate_button.isEnabled()


def test_cancelled_translation_token_cannot_pollute_a_new_request(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(lambda *args: requests.append(args))
    page.source_form.translate_button.click()
    old_key = requests[0][0]
    page.cancel_title_request(old_key)
    page.source_form.translate_button.click()
    new_key = requests[1][0]

    assert old_key != new_key
    assert not page.set_translated_title(old_key, "过期译文")
    assert page.set_translated_title(new_key, "有效译文")
    assert page.session.current.source.translated_title == "有效译文"


def test_late_translation_for_a_deleted_record_does_not_rebuild_it(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a", title="A"))
    first = page.session.current
    request_key, _ = _start_title_request(page)

    page.remove_current_archive_profile()
    assert not page.set_translated_title(request_key, "译名A")

    assert page.session.get(first.record_id) is None
    assert not page.session.records


def test_record_translation_is_saved_while_another_record_is_selected(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="video-a", source_url="https://example.test/a", title="Video A"))
    first = page.session.current
    page.record_metadata(_online_meta(key="video-b", source_url="https://example.test/b", title="Video B"))
    second = page.session.find_by_url("https://example.test/b")
    _select_record(page, second)

    assert page.set_translated_title(first.record_id, "译名A")
    assert page.source_form.translated_title_edit.text() == ""
    assert first.source.translated_title == "译名A"

    _select_record(page, first)
    assert page.source_form.translated_title_edit.text() == "译名A"


def test_template_renders_from_current_source_values(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.source_form.translated_title_edit.setText("最佳玩家对战终极地狱")
    page.templates_form.title_template_edit.setText(
        "【" + _var("name") + "/熟】" + _var("TRtitle")
    )

    expected = "【Ozryl/熟】最佳玩家对战终极地狱"
    assert page.templates_form.title_preview_edit.text() == expected
    assert page.archive_form.title_edit.text() == expected


def test_name_and_handle_fall_back_to_uploader_id_when_online(qtbot):
    templates = _templates(qtbot)
    templates.title_template_edit.setText(_var("name") + "|" + _var("handle"))

    result = templates.render_for({"uploader": "Ozryl", "handle": "Ozryl"})

    assert result.title_preview == "Ozryl|Ozryl"


def test_handle_falls_back_to_name_when_embedded_path_has_no_handle(qtbot):
    templates = _templates(qtbot)
    templates.title_template_edit.setText(_var("handle"))

    result = templates.render_for({"uploader": "Ozryl", "handle": ""})

    assert result.title_preview == "Ozryl"


def test_unknown_placeholder_is_kept_as_is(qtbot):
    templates = _templates(qtbot)
    templates.title_template_edit.setText(_var("nope"))

    result = templates.render_for({"title": "Title"})

    assert result.title_preview == _var("nope")


def test_unclosed_placeholder_does_not_crash_and_keeps_literal_text(qtbot):
    templates = _templates(qtbot)
    unclosed = _var("unclosed")[:-1]
    templates.title_template_edit.setText(unclosed)

    result = templates.render_for({"title": "Title"})

    assert result.title_preview == unclosed


def test_template_render_error_shows_warning_and_keeps_raw_template(qtbot, monkeypatch):
    templates = _templates(qtbot)

    class _AlwaysBroken:
        def safe_substitute(self, **_kwargs):
            raise ValueError("boom")

    monkeypatch.setattr(
        templates_module.string, "Template", lambda _template: _AlwaysBroken()
    )
    templates.title_template_edit.setText(_var("anything"))
    result = templates.render_for({"title": "Title"})

    assert result.title_preview == _var("anything")
    assert not templates.template_error_label.isHidden()
    assert "模板语法有误" in templates.template_error_label.text()


def test_editing_translated_title_updates_template_result_live(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.templates_form.title_template_edit.setText(_var("TRtitle"))

    page.source_form.translated_title_edit.setText("手改标题")

    assert page.templates_form.title_preview_edit.text() == "手改标题"
    assert page.archive_form.title_edit.text() == "手改标题"


def test_manual_final_title_is_protected_until_reapplied(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.templates_form.title_template_edit.setText("【" + _var("TRtitle") + "】")
    page.source_form.translated_title_edit.setText("译名一")
    page.archive_form.title_edit.setText("最终手改标题")

    page.source_form.translated_title_edit.setText("译名二")
    assert page.archive_form.title_edit.text() == "最终手改标题"

    page.reapply_title_button.click()
    assert page.archive_form.title_edit.text() == "【译名二】"


def test_settings_round_trip_contains_reusable_definitions_only(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.templates_form.title_template_edit.setText("custom-" + _var("title"))
    page.templates_form.description_template_edit.setPlainText("custom-desc")

    serialized = page.serialize_video_form_settings()
    assert set(serialized) == {"title_template", "description_template", "tag_groups"}
    assert serialized["title_template"] == "custom-" + _var("title")
    assert serialized["description_template"] == "custom-desc"

    fresh = _page(qtbot)
    fresh.apply_video_form_settings(serialized)
    assert fresh.templates_form.title_template_edit.text() == (
        "custom-" + _var("title")
    )
    assert fresh.templates_form.description_template_edit.toPlainText() == "custom-desc"
    assert not fresh.session.records
    assert fresh.archive_form.archive_meta().title == ""


def test_removing_current_record_selects_another_session_record(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="urlA", source_url="https://example.test/urlA", title="A"))
    first = page.session.current
    page.record_metadata(_online_meta(key="urlB", source_url="https://example.test/urlB", title="B"))
    second = page.session.find_by_url("https://example.test/urlB")

    page.remove_current_archive_profile()

    assert page.session.get(first.record_id) is None
    assert tuple(record.record_id for record in page.session.records) == (
        second.record_id,
    )
    assert page.session.current_record_id == second.record_id
    assert page.source_form.title_edit.text() == "B"


def test_removing_last_record_returns_to_an_editable_manual_state(qtbot):
    page = _page(qtbot)
    page.record_metadata(_online_meta())
    page.remove_current_archive_profile()

    assert not page.session.records
    assert page.session.current is None
    assert page.source_form.title_edit.text() == ""
    assert page.archive_form.title_edit.text() == ""
    assert page.archive_form.title_edit.isEnabled()


def test_remove_current_is_a_no_op_when_nothing_is_selected(qtbot):
    page = _page(qtbot)

    page.remove_current_archive_profile()

    assert not page.session.records
    assert page.session.current is None


def test_unknown_template_variables_are_reported(qtbot):
    templates = _templates(qtbot)
    bad_template = _var("Title") + "-" + _var("nope")
    templates.title_template_edit.setText(bad_template)

    result = templates.render_for({"title": "Known"})

    assert result.title_preview == bad_template
    assert not templates.template_error_label.isHidden()
    message = templates.template_error_label.text()
    assert _var("Title") in message and _var("nope") in message
    assert "标题模板" in message


def test_dollar_sign_in_source_value_is_not_reported_as_a_typo(qtbot):
    templates = _templates(qtbot)
    templates.description_template_edit.setPlainText(_var("desc"))

    result = templates.render_for({"description": "cost " + _var("price") + " today"})

    assert result.description_preview == "cost " + _var("price") + " today"
    assert templates.template_error_label.isHidden()


def test_known_placeholders_render_without_a_warning(qtbot):
    templates = _templates(qtbot)
    templates.title_template_edit.setText(
        "【" + _var("name") + "/熟】" + _var("TRtitle")
    )

    result = templates.render_for(
        {
            "uploader": "Swight",
            "handle": "Swight",
            "translated_title": "最佳玩家对战终极地狱",
        }
    )

    assert result.title_preview == "【Swight/熟】最佳玩家对战终极地狱"
    assert templates.template_error_label.isHidden()


def test_tag_groups_are_editable_without_any_video_record(qtbot):
    templates = _templates(qtbot)

    assert templates.tag_group_new_button.isEnabled()
    templates.tag_group_new_button.click()

    assert templates.tag_groups() == (TagGroup("标签组"),)
    assert templates.tag_group_name_edit.isEnabled()
    assert templates.tag_group_tags_edit.isEnabled()
    assert templates.tag_group_delete_button.isEnabled()


def test_creating_a_group_stores_name_and_parsed_tags(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "搬运，熟肉, 搬运")

    assert templates.tag_groups() == (TagGroup("常用", ("搬运", "熟肉")),)
    assert templates.tag_group_selector.currentText() == "常用"


def test_only_one_tag_group_can_be_the_default_selection(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "A组", "a", default=True)
    _create_group(templates, "B组", "")
    templates.tag_group_default_check.setChecked(True)

    assert templates.tag_groups() == (
        TagGroup("A组", ("a",)),
        TagGroup("B组", (), is_default=True),
    )
    templates.tag_group_selector.setCurrentIndex(0)
    assert not templates.tag_group_default_check.isChecked()


def test_default_tag_group_survives_settings_round_trip(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "a", default=True)
    restored = _templates(qtbot)

    restored.apply_settings(templates.serialize_settings())

    assert restored.tag_groups() == (TagGroup("常用", ("a",), is_default=True),)
    assert restored.tag_group_default_check.isChecked()


def test_tag_group_placeholders_render_for_a_source_record(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", _var("name") + ", 固定标签")

    rendered = templates.rendered_tag_groups_for({"uploader": "Ozryl"})

    assert rendered == (TagGroup("常用", ("Ozryl", "固定标签")),)
    assert templates.tag_groups() == (
        TagGroup("常用", (_var("name"), "固定标签")),
    )


def test_rendered_default_group_is_applied_explicitly_and_final_limits_are_reported(
    qtbot
):
    page = _page(qtbot)
    tags = tuple(f"标签{index}" for index in range(12)) + ("x" * 21,)
    _create_group(
        page.templates_form, "常用", ",".join(tags), default=True
    )
    page.record_metadata(_online_meta())

    assert page.archive_form.tags_edit.text() == ""
    assert page.archive_form.tag_group_combo.currentText() == "常用"
    assert "13/12" in page.templates_form.tag_group_status_label.text()
    assert "超出" in page.templates_form.tag_group_status_label.text()
    assert "20" in page.templates_form.tag_group_status_label.text()

    page.archive_form.tag_group_apply_button.click()
    assert len(page.archive_form.archive_meta().tags) == 13
    assert "13/12" in page.archive_form.tag_status_label.text()


@pytest.mark.parametrize(
    "authors",
    ["Alice, Bob", "Alice，Bob", " Alice, ，Bob, Alice, "],
)
def test_multi_author_tag_groups_are_normalized_before_application(qtbot, authors):
    page = _page(qtbot)
    _create_group(
        page.templates_form,
        "常用",
        _var("name") + ", Alice, 固定标签",
        default=True,
    )
    page.record_metadata(_online_meta(uploader=authors))

    groups = page.archive_form.recommendation_tag_groups()
    assert groups == (TagGroup("常用", ("Alice", "Bob", "固定标签"), True),)
    assert page.templates_form.tag_groups() == (
        TagGroup("常用", (_var("name"), "Alice", "固定标签"), True),
    )

    page.archive_form.tags_edit.setText("临时, Alice")
    page.archive_form.set_tag_recommendations(groups, ())
    page.archive_form.set_tag_recommendation_state("success")
    button = page.archive_form.recommended_tag_group_flow.buttons()[0]
    assert button.isEnabled()
    button.click()
    assert page.archive_form.tags_edit.text() == "临时, Alice, Bob, 固定标签"
    assert button.text() == "常用（已添加）"
    assert not button.isEnabled()

    page.archive_form.set_tag_recommendations(groups, ())
    page.archive_form.set_tag_recommendation_state("success")
    assert not page.archive_form.recommended_tag_group_flow.buttons()[0].isEnabled()
    page.archive_form.apply_selected_tag_group()
    assert page.archive_form.tags_edit.text() == "临时, Alice, Bob, 固定标签"

    page.archive_form.tags_edit.setText("临时, Alice, 固定标签")
    page.archive_form.set_tag_recommendation_state("success")
    button = page.archive_form.recommended_tag_group_flow.buttons()[0]
    assert button.isEnabled()
    button.click()
    assert page.archive_form.tags_edit.text() == "临时, Alice, 固定标签, Bob"
    assert not button.isEnabled()


def test_tag_group_placeholder_buttons_insert_into_the_group_editor(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "固定标签, ")

    templates.tag_group_tags_edit.setCursorPosition(
        len(templates.tag_group_tags_edit.text())
    )
    templates.tag_group_placeholder_buttons["name"].click()

    assert templates.tag_group_tags_edit.text() == (
        "固定标签, " + _var("name")
    )


def test_new_tag_groups_get_distinct_default_names(qtbot):
    templates = _templates(qtbot)

    templates.tag_group_new_button.click()
    templates.tag_group_new_button.click()

    assert [group.name for group in templates.tag_groups()] == ["标签组", "标签组 2"]


def test_switching_tag_groups_reloads_editors_without_cross_writing(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "A组", "a1, a2")
    _create_group(templates, "B组", "b1")

    templates.tag_group_selector.setCurrentIndex(0)

    assert templates.tag_group_name_edit.text() == "A组"
    assert templates.tag_group_tags_edit.text() == "a1, a2"
    assert templates.tag_groups() == (
        TagGroup("A组", ("a1", "a2")),
        TagGroup("B组", ("b1",)),
    )


def test_duplicating_a_tag_group_copies_tags_under_a_new_name(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "a, b")

    templates.tag_group_duplicate_button.click()

    assert templates.tag_groups() == (
        TagGroup("常用", ("a", "b")),
        TagGroup("常用 2", ("a", "b")),
    )


def test_deleting_a_tag_group_asks_first_and_keeps_the_rest(qtbot, monkeypatch):
    templates = _templates(qtbot)
    _create_group(templates, "A组", "a")
    _create_group(templates, "B组", "b")

    monkeypatch.setattr(templates_module, "ask", lambda *_args, **_kwargs: False)
    templates.tag_group_delete_button.click()
    assert [group.name for group in templates.tag_groups()] == ["A组", "B组"]

    monkeypatch.setattr(templates_module, "ask", lambda *_args, **_kwargs: True)
    templates.tag_group_delete_button.click()
    assert templates.tag_groups() == (TagGroup("A组", ("a",)),)
    assert templates.tag_group_name_edit.text() == "A组"


def test_deleting_the_last_tag_group_clears_and_disables_its_editors(
    qtbot, monkeypatch
):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "a")
    monkeypatch.setattr(templates_module, "ask", lambda *_args, **_kwargs: True)

    templates.tag_group_delete_button.click()

    assert templates.tag_groups() == ()
    assert templates.tag_group_name_edit.text() == ""
    assert templates.tag_group_tags_edit.text() == ""
    assert not templates.tag_group_name_edit.isEnabled()
    assert not templates.tag_group_delete_button.isEnabled()


def test_tag_group_status_reports_bilibili_limits(qtbot):
    templates = _templates(qtbot)
    _create_group(
        templates, "常用", ", ".join(str(index) for index in range(13))
    )
    assert "13/12" in templates.tag_group_status_label.text()
    assert "超出" in templates.tag_group_status_label.text()

    templates.tag_group_tags_edit.setText(
        "这个标签名字实在是太长了完全超过了二十个字符的限制"
    )
    assert "20" in templates.tag_group_status_label.text()


def test_tag_groups_survive_settings_round_trip(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "搬运, 熟肉")
    templates.tag_group_duplicate_button.click()
    restored = _templates(qtbot)

    restored.apply_settings(templates.serialize_settings())

    assert restored.tag_groups() == templates.tag_groups()
    assert restored.tag_group_selector.count() == 2
    assert restored.tag_group_tags_edit.text() == "搬运, 熟肉"


def test_settings_without_tag_groups_leave_existing_groups_alone(qtbot):
    templates = _templates(qtbot)
    _create_group(templates, "常用", "a")

    templates.apply_settings({"title_template": _var("title")})

    assert templates.tag_groups() == (TagGroup("常用", ("a",)),)


def test_tag_group_changes_are_announced_to_the_upload_page(qtbot):
    page = _page(qtbot)
    seen: list[tuple] = []
    page.tag_groups_changed.connect(seen.append)

    page.templates_form.tag_group_new_button.click()
    page.templates_form.tag_group_tags_edit.setText("a")
    assert seen[-1] == (TagGroup("标签组", ("a",)),)

    page.templates_form.apply_settings(
        {"tag_groups": ({"name": "Imported", "tags": ("b",)},)}
    )
    assert seen[-1] == (TagGroup("Imported", ("b",)),)


def test_tag_group_definitions_stay_global_and_expand_for_the_current_record(qtbot):
    page = _page(qtbot)
    _create_group(
        page.templates_form, "常用", _var("name") + ", 固定标签"
    )
    page.record_metadata(_online_meta(uploader="Alice"))
    record = page.session.current

    assert page.archive_form.recommendation_tag_groups() == (
        TagGroup("常用", ("Alice", "固定标签")),
    )
    assert page.templates_form.tag_groups() == (
        TagGroup("常用", (_var("name"), "固定标签")),
    )

    page.source_form.uploader_edit.setText("Bob")

    assert record.source.uploader == "Bob"
    assert page.archive_form.recommendation_tag_groups() == (
        TagGroup("常用", ("Bob", "固定标签")),
    )
    assert page.templates_form.tag_groups() == (
        TagGroup("常用", (_var("name"), "固定标签")),
    )
