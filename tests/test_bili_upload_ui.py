"""B站投稿页的无线程、无网络控件测试。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PyQt5.QtCore import QObject, QPoint, QUrl, pyqtSignal as Signal
from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QWidget

from core.bili_recommendations import (
    CategoryRecommendation,
    RecommendationError,
    TagRecommendation,
    VideoSubmissionRecommendation,
)
from gui.bili_upload_queue import UploadQueueManager, UploadTask, UploadTaskState
from gui.pages import bili_upload_page as page_module
from gui.pages.bili_upload_page import (
    BiliDraftPublishConfirmDialog,
    BiliSubmitConfirmDialog,
    BiliUploadPage,
)
from media_source.embedded_metadata import VideoMetadata
from media_sink.bili.categories import ArchiveCategory
from media_sink.errors import CookieExpiredError, UploadFailedError
from media_sink.models import (
    ArchiveMeta,
    UploadProgress,
    UploadResult,
    UploadResume,
    UploadSelection,
    UploadSettings,
)
from subforge_app.bili_drafts import BiliDraftStore
from subforge_app.tag_groups import TagGroup
from subforge_app.components import (
    COMPONENT_CATALOG,
    HealthState,
    ResolvedComponent,
    ResolutionSource,
)


class FakeStore:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.has_credentials = False
        self.cookies = {"SESSDATA": "secret", "bili_jct": "csrf", "DedeUserID": "1"}

    def save_from(self, raw, *, source):
        self.calls.append(("save_from", raw, source))
        return self.cookies

    def exists(self):
        self.calls.append(("exists",))
        return self.has_credentials

    def ensure_usable(self):
        self.calls.append(("ensure_usable",))
        return self.cookies


class FakeService:
    def __init__(self, store: FakeStore | None = None) -> None:
        self.settings = UploadSettings(default_copyright=1)
        self.credential_store = store or FakeStore()
        self.client_factory = object()
        self.login_result = {"uid": 123, "nickname": "测试用户", "level": 6}
        self.login_calls = 0

    def check_login(self):
        self.login_calls += 1
        return self.login_result


class ImmediateWorker(QObject):
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(self, operation, parent=None) -> None:
        super().__init__(parent)
        self.operation = operation
        self.running = False
        self.deleted = False

    def start(self) -> None:
        self.running = True
        try:
            self.completed.emit(self.operation())
        except Exception as error:
            self.failed.emit(error)
        self.running = False
        self.finished.emit()

    def isRunning(self) -> bool:
        return self.running

    def wait(self, _timeout_ms: int) -> bool:
        return not self.running

    def deleteLater(self) -> None:
        self.deleted = True


class DeferredWorker(ImmediateWorker):
    def __init__(self, operation, parent=None) -> None:
        super().__init__(operation, parent)
        self.wait_calls: list[int] = []

    def start(self) -> None:
        self.running = True

    def complete(self) -> None:
        try:
            self.completed.emit(self.operation())
        except Exception as error:
            self.failed.emit(error)
        self.running = False
        self.finished.emit()

    def wait(self, timeout_ms: int) -> bool:
        self.wait_calls.append(timeout_ms)
        return not self.running


class WorkerFactory:
    def __init__(self, worker_type=ImmediateWorker) -> None:
        self.worker_type = worker_type
        self.workers: list[ImmediateWorker] = []

    def __call__(self, operation, parent=None):
        worker = self.worker_type(operation, parent)
        self.workers.append(worker)
        return worker


class CapturedRecommendationRequest:
    def __init__(self, operation, completed, failed, released) -> None:
        self.operation = operation
        self.completed = completed
        self.failed = failed
        self.released = released


class RecommendationRequestFactory:
    def __init__(self) -> None:
        self.requests: list[CapturedRecommendationRequest] = []

    def __call__(self, operation, completed, failed, released):
        request = CapturedRecommendationRequest(
            operation, completed, failed, released
        )
        self.requests.append(request)
        return request

    def finish(self, index: int, result: object) -> None:
        request = self.requests[index]
        request.completed(result)
        request.released()

    def fail(self, index: int, error: BaseException) -> None:
        request = self.requests[index]
        request.failed(error)
        request.released()


class FakeQueue(QObject):
    task_added = Signal(str)
    task_updated = Signal(str)
    task_completed = Signal(str, object)
    task_failed = Signal(str, object)
    task_removed = Signal(str)
    queue_drained = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[str, UploadTask] = {}
        self.order: list[str] = []
        self.submissions: list[tuple[object, ArchiveMeta, UploadSelection]] = []
        self.cancelled: list[str] = []
        self.promoted: list[tuple[str, object]] = []
        self.shutdown_calls: list[int] = []
        self.shutdown_result = True

    def tasks(self):
        return iter(self.items[key] for key in self.order)

    def task(self, task_id):
        return self.items.get(task_id)

    def counts(self):
        result = {state: 0 for state in UploadTaskState}
        for task in self.tasks():
            result[task.effective_state] += 1
        return result

    def submit(self, service, meta, selection, *, resume=None):
        if any(
            not task.is_terminal
            and not task.is_draft
            and task.meta == meta
            and task.selection == selection
            for task in self.tasks()
        ):
            return None
        task_id = f"task-{len(self.order) + 1}"
        task = UploadTask(task_id, meta, selection, service, resume=resume)
        self.items[task_id] = task
        self.order.append(task_id)
        self.submissions.append((service, meta, selection))
        self.task_added.emit(task_id)
        return task_id

    def add_draft(self, meta, selection, *, draft_id=None, updated_at=None):
        stamp = 1_700_000_000.0 if updated_at is None else float(updated_at)
        for task in self.tasks():
            if task.is_draft and draft_id and task.draft_id == draft_id:
                task.meta = meta
                task.selection = selection
                task.updated_at = stamp
                self.task_updated.emit(task.task_id)
                return task.task_id
        task_id = f"task-{len(self.order) + 1}"
        task = UploadTask(
            task_id,
            meta,
            selection,
            None,
            is_draft=True,
            draft_id=draft_id or f"draft-{len(self.order) + 1}",
            updated_at=stamp,
        )
        self.items[task_id] = task
        self.order.append(task_id)
        self.task_added.emit(task_id)
        return task_id

    def drafts(self):
        return iter(task for task in self.tasks() if task.is_draft)

    def promote_draft(self, task_id, service):
        task = self.items.get(task_id)
        if task is None or not task.is_draft:
            return False
        task.is_draft = False
        task.service = service
        self.promoted.append((task_id, service))
        self.task_updated.emit(task_id)
        return True

    def add(self, task: UploadTask) -> None:
        self.items[task.task_id] = task
        self.order.append(task.task_id)
        self.task_added.emit(task.task_id)

    def cancel(self, task_id):
        self.cancelled.append(task_id)
        task = self.items.get(task_id)
        if task is None or task.is_terminal:
            return False
        task.final_state = UploadTaskState.CANCELLED
        self.task_updated.emit(task_id)
        return True

    def remove(self, task_id):
        task = self.items.get(task_id)
        if task is None or task.worker is not None:
            return False
        if not task.is_terminal and not task.is_draft:
            return False
        del self.items[task_id]
        self.order.remove(task_id)
        self.task_removed.emit(task_id)
        return True

    def remove_finished(self):
        for task_id in tuple(self.order):
            task = self.items.get(task_id)
            if task is not None and task.is_terminal:
                self.remove(task_id)

    def shutdown(self, timeout_ms):
        self.shutdown_calls.append(timeout_ms)
        return self.shutdown_result


def _page(
    qtbot, *, service=None, queue=None, factory=None, draft_store=None
) -> BiliUploadPage:
    widget = BiliUploadPage(
        service=service or FakeService(),
        queue=queue or FakeQueue(),
        function_worker_factory=factory or WorkerFactory(),
        draft_store=draft_store,
    )
    qtbot.addWidget(widget)
    return widget


def _fill_valid(page: BiliUploadPage, tmp_path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="测试标题",
            description="测试简介",
            media_path=str(video),
            origin="embedded",
        )
    )
    page.session.current.media_scan_pending = False
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True


def test_submission_footer_reports_field_issues_and_clears_them_after_correction(qtbot, tmp_path):
    page = _page(qtbot)
    assert page.submit_button.text() == "加入投稿队列"
    assert page.submit_button.isEnabled()
    assert not page.locate_issue_button.isHidden()
    assert page.archive_form.video_path_edit in page.archive_form.validation_targets()
    assert page.archive_form.title_edit in page.archive_form.validation_targets()
    assert not page.archive_form._field_issue_labels["title"].isHidden()
    assert "待修正" in page.validation_summary_label.text()
    _fill_valid(page, tmp_path)
    assert not page.archive_form.validation_targets()
    assert page.locate_issue_button.isHidden()
    assert page.archive_form._field_issue_labels["title"].isHidden()
    assert "校验通过" in page.validation_summary_label.text()
    page.shutdown()


def test_file_validation_routes_issues_to_fields_even_when_paths_contain_other_field_names(qtbot):
    from media_sink.models import ValidationResult
    page = _page(qtbot)
    page.archive_form.show_validation(ValidationResult(valid=False, errors=(
        "视频文件不存在：D:/字幕/标题.mp4",
        "封面文件为空：D:/视频/cover.png",
        "字幕（en）文件不存在：D:/视频/en.srt",
    )))
    assert page.validation_summary_label.text() == "3 项待修正"
    assert page.archive_form.validation_targets() == (
        page.archive_form.video_path_edit, page.archive_form.cover_path_edit,
        page.archive_form.subtitle_list,
    )
    assert page.archive_form._field_issue_labels["title"].isHidden()
    page.shutdown()


def _recommendation_requests(page: BiliUploadPage) -> RecommendationRequestFactory:
    from core.llm.types import APIConfig

    requests = RecommendationRequestFactory()
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    page._recommendations._launch_worker = requests
    page._recommendations._page_visible = lambda: True
    page._recommendations.set_automatic_enabled(category=True, tags=True)
    page._recommendations._auto_timer.stop()
    return requests


def _complete_recommendation_pair(
    page: BiliUploadPage,
    requests: RecommendationRequestFactory,
    outcome: str,
) -> None:
    from core.bili_recommendations import CategoryRecommendation, TagRecommendation

    tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )
    if outcome == "success":
        page.set_tag_groups(({"name": "已有推荐组", "tags": ["组标签"]},))
    for kind in ("category", "tags"):
        assert page._recommendations.request(kind, manual=True)
        request_index = len(requests.requests) - 1
        if outcome == "failed":
            requests.fail(
                request_index, RecommendationError("推荐服务暂时失败")
            )
        elif kind == "category":
            requests.finish(
                request_index,
                CategoryRecommendation(tid if outcome == "success" else None),
            )
        else:
            requests.finish(
                request_index,
                TagRecommendation(
                    (0,) if outcome == "success" else (),
                    ("已有推荐标签",) if outcome == "success" else (),
                ),
            )


def test_seed_runs_one_scheduled_recommendation_dispatch(qtbot) -> None:
    from core.llm.types import APIConfig

    page = _page(qtbot)
    requests: list[tuple[str, str]] = []
    controller_workers: list[tuple[object, ...]] = []
    page._api_config = APIConfig(
        base_url="https://api.example.test/v1", model="test-model"
    )
    page._launch_media_discovery = lambda *_args: None
    page.translate_title_requested.connect(
        lambda key, title: requests.append((key, title))
    )
    page._recommendations._launch_worker = lambda *args: controller_workers.append(args)

    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video",
            title="来源标题",
            description="来源简介",
            source_url="https://example.test/video",
            origin="online",
        )
    )
    page.archive_form.title_edit.setText("最终稿件标题")
    page.request_automatic_submissions(delay_ms=0)

    page._recommendations._start_automatic_requests()
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()
    page._recommendations._start_automatic_requests()
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()

    assert len(requests) == 1
    assert not controller_workers
    key, title = requests[0]
    snapshot = page.submission_recommendation_request(key)
    assert snapshot is not None
    assert snapshot["record_id"] == page.session.current_record_id
    assert (
        bool(snapshot["include_title"]),
        bool(snapshot["include_category"]),
        bool(snapshot["include_tags"]),
    ) == (True, True, True)
    assert title == "来源标题"


@pytest.mark.parametrize("kind", ["category", "tags"])
@pytest.mark.parametrize("outcome", ["success", "empty", "failed"])
@pytest.mark.parametrize("preflight", ["accepted", "rejected", "invalid_file"])
def test_submit_preflight_preserves_settled_recommendations_without_retry(
    qtbot, tmp_path, monkeypatch, kind, outcome, preflight
) -> None:
    page = _page(qtbot)
    requests = _recommendation_requests(page)
    _fill_valid(page, tmp_path)
    page._recommendations._auto_timer.stop()
    _complete_recommendation_pair(page, requests, outcome)
    before = page.archive_form.candidate_snapshot()
    if outcome == "success":
        assert tuple(before.tag_groups) == (
            TagGroup("已有推荐组", ("组标签",)),
        )
    assert len(requests.requests) == 2

    if preflight == "invalid_file":
        Path(page.archive_form.video_path_edit.text()).unlink()
    else:
        result = (
            QDialog.DialogCode.Accepted
            if preflight == "accepted"
            else QDialog.DialogCode.Rejected
        )
        monkeypatch.setattr(page_module, "exec_modal", lambda *_args: result)

    task_id = page.submit_current()
    assert (task_id is not None) is (preflight == "accepted")
    assert page.archive_form.candidate_snapshot() == before

    page._recommendations._start_automatic_requests()
    assert len(requests.requests) == 2
    assert page.archive_form.candidate_snapshot() == before

    assert page._recommendations.request(kind, manual=True)
    assert len(requests.requests) == 3
    if kind == "category":
        tid = next(
            tid
            for tid, _name in page.archive_form.recommendation_categories()
            if tid != page.archive_form.archive_meta().tid
        )
        requests.finish(2, CategoryRecommendation(tid))
    else:
        requests.finish(2, TagRecommendation((), ("手动刷新标签",)))


def test_manual_title_button_translates_only_and_preserves_candidates(qtbot):
    page = _page(qtbot)
    page.templates_form.tag_group_new_button.click()
    page.templates_form.tag_group_name_edit.setText("常用")
    page.templates_form.tag_group_tags_edit.setText("默认, " + "$" + "{TRtitle}")
    page.templates_form.tag_group_default_check.setChecked(True)
    page.apply_video_form_settings(
        {
            "title_template": "【熟】${TRtitle}",
            "description_template": "${desc}",
        }
    )
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video",
            title="原始标题",
            description="原始简介",
            source_url="https://example.test/video",
            uploader="上传者",
            origin="online",
        )
    )
    initial = page.archive_form.archive_meta()
    suggested_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != initial.tid
    )
    recommendation_requests = _recommendation_requests(page)
    page._recommendations._auto_timer.stop()
    page.archive_form.set_recommendation_candidates(
        tags=("已有推荐标签",), tid=suggested_tid
    )
    page._recommendations.adopt_completed_results(category=True, tags=True)
    before = page.archive_form.candidate_snapshot()

    title_requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda token, title: title_requests.append((token, title))
    )
    page.source_form.translate_button.click()
    token, title = title_requests[0]
    assert title == "原始标题"
    context = page.submission_recommendation_request(token)
    assert context["source_title"] == "原始标题"
    assert context["groups"][0].tags == ("默认", "$" + "{TRtitle}")
    assert context["include_title"] is True
    assert context["include_category"] is False
    assert context["include_tags"] is False
    assert page.archive_form.candidate_snapshot() == before
    assert page.archive_form.category_recommendation_button.isEnabled()
    assert page.archive_form.tag_recommendation_apply_button.isEnabled()
    assert page.archive_form.category_recommendation_apply_button.isEnabled()
    assert page.archive_form.recommended_tag_flow.buttons()[0].isEnabled()
    assert page.title_request_worker_started(token)
    assert page.archive_form.category_recommendation_button.isEnabled()
    assert page.archive_form.tag_recommendation_apply_button.isEnabled()
    assert page.set_translated_title(token, "译名标题")
    assert page.archive_form.category_recommendation_button.isEnabled()
    assert page.archive_form.tag_recommendation_apply_button.isEnabled()
    page.title_request_worker_finished(token)

    candidate = page.archive_form.candidate_snapshot()
    assert page.source_form.translated_title_edit.text() == "译名标题"
    assert candidate == before
    assert page.archive_form.archive_meta().title == "【熟】译名标题"
    assert page.archive_form.archive_meta().tags == initial.tags
    assert page.archive_form.archive_meta().tid == initial.tid
    assert recommendation_requests.requests == []

    page.archive_form.tag_recommendation_apply_button.click()
    page.archive_form.category_recommendation_apply_button.click()
    assert page.archive_form.archive_meta().tags == ("已有推荐标签",)
    assert page.archive_form.archive_meta().tid == suggested_tid


@pytest.mark.parametrize("title_first", [True, False])
@pytest.mark.parametrize("title_outcome", ["success", "failed", "cancelled"])
def test_manual_recommendations_run_independently_of_title_translation(
    qtbot, title_first, title_outcome
):
    page = _page(qtbot)
    page.apply_video_form_settings({"title_template": "${title} ${TRtitle}"})
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video",
            title="Source title",
            source_url="https://example.test/video",
            origin="online",
        )
    )
    requests = _recommendation_requests(page)
    title_requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda token, title: title_requests.append((token, title))
    )
    page.source_form.translate_button.click()
    token, _title = title_requests[0]
    assert page.title_request_worker_started(token)

    page.archive_form.category_recommendation_button.click()

    assert len(requests.requests) == 1
    assert not page.archive_form.category_recommendation_button.isEnabled()
    assert not page._recommendations.request_combined(manual=True)
    suggested_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )

    def finish_title():
        if title_outcome == "success":
            assert page.set_translated_title(token, "译名标题")
        else:
            page.cancel_title_request(token, candidate_state=title_outcome)
        assert not page.source_form.translate_button.isEnabled()
        page.title_request_worker_finished(token)
        assert page.source_form.translate_button.isEnabled()

    if title_first:
        finish_title()
        assert not page.archive_form.category_recommendation_button.isEnabled()
    requests.requests[0].completed(
        VideoSubmissionRecommendation("", suggested_tid, (), ("新推荐标签",))
    )
    assert not page.archive_form.category_recommendation_button.isEnabled()
    requests.requests[0].released()
    assert page.archive_form.category_recommendation_button.isEnabled()
    assert page.archive_form.tag_recommendation_apply_button.isEnabled()
    page.archive_form.tag_recommendation_apply_button.click()
    page.archive_form.category_recommendation_apply_button.click()
    if not title_first:
        assert not page.source_form.translate_button.isEnabled()
        finish_title()

    assert page.archive_form.archive_meta().tags == ("新推荐标签",)
    assert page.archive_form.archive_meta().tid == suggested_tid
    assert page.source_form.translated_title_edit.text() == (
        "译名标题" if title_outcome == "success" else ""
    )
    assert page.archive_form.category_recommendation_button.isEnabled()


def test_archive_button_requests_category_and_tags_once_without_changing_title(qtbot):
    page = _page(qtbot)
    page.set_tag_groups(({"name": "常用", "tags": ["组标签"]},))
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/video",
            title="原始标题",
            source_url="https://example.test/video",
            origin="online",
        )
    )
    before_title = page.archive_form.archive_meta().title
    requests = _recommendation_requests(page)
    page._recommendations._auto_timer.stop()
    suggested_tid = next(
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    )

    assert page.archive_form.category_recommendation_button.text() == "推荐分区和标签"
    assert page.archive_form.tag_recommendation_button.isHidden()
    page.archive_form.category_recommendation_button.click()

    assert len(requests.requests) == 1
    assert not page.archive_form.category_recommendation_button.isEnabled()
    requests.finish(
        0, VideoSubmissionRecommendation("", suggested_tid, (0,), ("单独标签",))
    )

    candidates = page.archive_form.candidate_snapshot()
    assert candidates.category_tid == suggested_tid
    assert candidates.tags == ("单独标签",)
    assert candidates.tag_groups == (TagGroup("常用", ("组标签",)),)
    assert page.archive_form.archive_meta().title == before_title
    assert page.source_form.translated_title_edit.text() == ""
    assert page.archive_form.category_recommendation_button.isEnabled()


def test_compact_prompt_setting_and_form_edits_do_not_retry_settled_candidates(
    qtbot, tmp_path
) -> None:
    from core.llm.types import APIConfig

    page = _page(qtbot)
    requests = _recommendation_requests(page)
    _fill_valid(page, tmp_path)
    page._recommendations._auto_timer.stop()
    _complete_recommendation_pair(page, requests, "success")
    before = page.archive_form.candidate_snapshot()
    assert len(requests.requests) == 2

    page.set_recommendation_prompt_compact(False)
    assert page._compact_recommendation_prompt is False
    assert page.archive_form.candidate_snapshot() == before
    assert len(requests.requests) == 2

    page.archive_form.title_edit.setText("手动修改标题")
    page.archive_form.description_edit.setPlainText("手动修改简介")
    page.archive_form.tags_edit.setText("手动标签")
    if page.archive_form.parent_category_combo.count() > 1:
        page.archive_form.parent_category_combo.setCurrentIndex(1)
    if page.archive_form.category_combo.count() > 1:
        page.archive_form.category_combo.setCurrentIndex(1)
    page.on_api_config_changed(
        APIConfig(base_url="https://api.example.test/v1", model="updated-model")
    )
    page._recommendations._start_automatic_requests()

    assert len(requests.requests) == 2


@pytest.mark.parametrize("kind", ["category", "tags"])
def test_submit_cancels_first_and_title_requests_without_late_overwrite(
    qtbot, tmp_path, monkeypatch, kind
) -> None:
    page = _page(qtbot)
    requests = _recommendation_requests(page)
    _fill_valid(page, tmp_path)
    page._recommendations._auto_timer.stop()
    assert page._recommendations.request(kind)
    request = requests.requests[0]
    cancel_event = page._recommendations._states[kind].cancel_event

    title_requests: list[tuple[str, str]] = []
    page.translate_title_requested.connect(
        lambda token, title: title_requests.append((token, title))
    )
    page.source_form.translate_button.click()
    token, _title = title_requests[-1]
    saved_context = page.submission_recommendation_request(token)
    assert saved_context["compact_prompt"] is True

    page.set_recommendation_prompt_compact(False)
    assert page.submission_recommendation_request(token)["compact_prompt"] is True
    monkeypatch.setattr(
        page_module, "exec_modal", lambda *_args: QDialog.DialogCode.Accepted
    )
    assert page.submit_current() is not None
    assert cancel_event.is_set()
    assert len(requests.requests) == 1

    before = page.archive_form.candidate_snapshot()
    request.completed(
        CategoryRecommendation(122)
        if kind == "category"
        else TagRecommendation((), ("迟到标签",))
    )
    request.released()
    assert not page.apply_submission_recommendation(
        token,
        VideoSubmissionRecommendation(
            translated_title="迟到标题", tid=122, group_ids=(), tags=("迟到标签",)
        ),
    )
    page._recommendations._start_automatic_requests()

    assert len(requests.requests) == 1
    assert page.archive_form.candidate_snapshot() == before

def test_recommendation_candidates_and_final_values_are_record_scoped(qtbot) -> None:
    page = _page(qtbot)
    category_tids = [
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != page.archive_form.archive_meta().tid
    ]
    first_tid, second_tid = category_tids[:2]
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/a",
            title="稿件 A",
            source_url="https://example.test/a",
            origin="online",
        )
    )
    first = page.session.current
    page.archive_form.set_recommendation_candidates(("候选 A",), first_tid)
    page.archive_form.apply_recommended_tags()
    page.archive_form.apply_recommended_category()

    page.record_metadata(
        VideoMetadata(
            key="https://example.test/b",
            title="稿件 B",
            source_url="https://example.test/b",
            origin="online",
        )
    )
    second = page.session.find_by_url("https://example.test/b")
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    assert page.archive_form.archive_meta().tags == ()
    assert page.archive_form.archive_meta().tid != first_tid
    assert page.archive_form.candidate_snapshot().tags == ()

    page.archive_form.set_recommendation_candidates(("候选 B",), second_tid)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )

    assert page.archive_form.archive_meta().tags == ("候选 A",)
    assert page.archive_form.archive_meta().tid == first_tid
    assert page.archive_form.candidate_snapshot().tags == ("候选 A",)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    assert page.archive_form.archive_meta().tags == ()
    assert page.archive_form.candidate_snapshot().tags == ("候选 B",)


def _page_with_two_recommendation_records(qtbot):
    page = _page(qtbot)
    page.set_tag_groups(
        (
            {"name": "A 标题组", "tags": ["${title}"]},
            {"name": "B 标题组", "tags": ["${title}"]},
        )
    )
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/a",
            title="稿件 A",
            source_url="https://example.test/a",
            origin="online",
        )
    )
    first = page.session.current
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/b",
            title="稿件 B",
            source_url="https://example.test/b",
            origin="online",
        )
    )
    second = page.session.find_by_url("https://example.test/b")
    return page, first, second


def _assert_empty_recommendation_controls(page: BiliUploadPage) -> None:
    form = page.archive_form
    candidates = form.candidate_snapshot()
    assert candidates.category_tid is None
    assert candidates.tags == ()
    assert candidates.tag_groups == ()
    assert form.category_candidate_combo.currentData() is None
    assert form.category_candidate_combo.currentText() == "尚未推荐"
    assert form.tag_candidate_edit.text() == ""
    assert form.recommended_tag_flow.buttons() == ()
    assert form.recommended_tag_group_flow.buttons() == ()
    assert not form.category_recommendation_apply_button.isEnabled()
    assert not form.tag_recommendation_apply_button.isEnabled()
    assert form.category_recommendation_label.text() == "尚未推荐"
    assert form.tag_recommendation_label.text() == "推荐标签：尚未推荐"
    assert form.tag_group_recommendation_label.text() == "推荐标签组：尚未推荐"


def _assert_visible_recommendations(
    page: BiliUploadPage,
    *,
    tid: int,
    tags: tuple[str, ...],
    tag_groups: tuple[TagGroup, ...],
    busy: bool = False,
) -> None:
    form = page.archive_form
    candidates = form.candidate_snapshot()
    assert candidates.category_tid == tid
    assert candidates.tags == tags
    assert candidates.tag_groups == tag_groups
    assert form.category_candidate_combo.currentData() == tid
    category_names = dict(form.recommendation_categories())
    assert form.category_candidate_combo.currentText() == category_names[tid]
    assert form.category_candidate_combo.text() == category_names[tid]
    assert form.tag_candidate_edit.text() == ", ".join(tags)
    assert tuple(button.text() for button in form.recommended_tag_flow.buttons()) == tags
    assert tuple(
        button.text() for button in form.recommended_tag_group_flow.buttons()
    ) == tuple(group.name for group in tag_groups)
    assert form.category_recommendation_apply_button.isEnabled() == (not busy)
    assert form.tag_recommendation_apply_button.isEnabled() == (not busy)


def test_combined_recommendation_candidates_and_controls_are_record_scoped(
    qtbot,
) -> None:
    page, first, second = _page_with_two_recommendation_records(qtbot)
    first_default = page.archive_form.archive_meta()
    assert page.session.current.record_id == first.record_id

    second_index = page.archive_selector.findData(second.record_id)
    page.archive_selector.setCurrentIndex(second_index)
    second_default = page.archive_form.archive_meta()
    _assert_empty_recommendation_controls(page)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )

    category_tids = [
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != first_default.tid
    ]
    first_tid, second_tid = category_tids[:2]
    requests = _recommendation_requests(page)
    page.archive_form.category_recommendation_button.click()
    assert len(requests.requests) == 1
    requests.finish(
        0,
        VideoSubmissionRecommendation(
            "", first_tid, (0,), ("推荐标签 A",)
        ),
    )
    first_groups = (TagGroup("A 标题组", ("稿件 A",)),)

    page.archive_selector.setCurrentIndex(second_index)
    _assert_empty_recommendation_controls(page)
    assert page.archive_form.archive_meta().tags == second_default.tags
    assert page.archive_form.archive_meta().tid == second_default.tid
    page.archive_form.category_recommendation_button.click()
    assert len(requests.requests) == 2
    requests.finish(
        1,
        VideoSubmissionRecommendation(
            "", second_tid, (1,), ("推荐标签 B",)
        ),
    )
    second_groups = (TagGroup("B 标题组", ("稿件 B",)),)

    for record, default, tid, tags, groups in (
        (first, first_default, first_tid, ("推荐标签 A",), first_groups),
        (second, second_default, second_tid, ("推荐标签 B",), second_groups),
        (first, first_default, first_tid, ("推荐标签 A",), first_groups),
        (second, second_default, second_tid, ("推荐标签 B",), second_groups),
    ):
        page.archive_selector.setCurrentIndex(
            page.archive_selector.findData(record.record_id)
        )
        _assert_visible_recommendations(
            page, tid=tid, tags=tags, tag_groups=groups
        )
        final_meta = page.archive_form.archive_meta()
        assert final_meta.tags == default.tags
        assert final_meta.tid == default.tid


def test_late_recommendation_refresh_does_not_replace_another_records_state(
    qtbot,
) -> None:
    page, first, second = _page_with_two_recommendation_records(qtbot)
    first_default = page.archive_form.archive_meta()
    second_index = page.archive_selector.findData(second.record_id)

    page.archive_selector.setCurrentIndex(second_index)
    second_default = page.archive_form.archive_meta()
    _assert_empty_recommendation_controls(page)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    category_tids = [
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != first_default.tid
    ]
    first_tid, late_tid = category_tids[:2]
    requests = _recommendation_requests(page)

    page.archive_form.category_recommendation_button.click()
    assert len(requests.requests) == 1
    requests.finish(
        0,
        VideoSubmissionRecommendation(
            "", first_tid, (0,), ("原始标签 A",)
        ),
    )
    first_groups = (TagGroup("A 标题组", ("稿件 A",)),)
    _assert_visible_recommendations(
        page,
        tid=first_tid,
        tags=("原始标签 A",),
        tag_groups=first_groups,
    )

    page.archive_form.category_recommendation_button.click()
    assert len(requests.requests) == 2
    pending_refresh = requests.requests[1]
    page.archive_selector.setCurrentIndex(second_index)
    _assert_empty_recommendation_controls(page)
    pending_refresh.completed(
        VideoSubmissionRecommendation(
            "", late_tid, (1,), ("迟到标签",)
        )
    )
    pending_refresh.released()

    _assert_empty_recommendation_controls(page)
    assert page.archive_form.archive_meta().tags == second_default.tags
    assert page.archive_form.archive_meta().tid == second_default.tid
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    _assert_visible_recommendations(
        page,
        tid=first_tid,
        tags=("原始标签 A",),
        tag_groups=first_groups,
    )
    assert "迟到标签" not in page.archive_form.tag_candidate_edit.text()
    final_meta = page.archive_form.archive_meta()
    assert final_meta.tags == first_default.tags
    assert final_meta.tid == first_default.tid


def test_completed_recommendations_survive_switching_before_old_worker_releases(
    qtbot,
) -> None:
    page, first, second = _page_with_two_recommendation_records(qtbot)
    first_default = page.archive_form.archive_meta()
    second_index = page.archive_selector.findData(second.record_id)
    page.archive_selector.setCurrentIndex(second_index)
    second_default = page.archive_form.archive_meta()
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )

    category_tids = [
        tid
        for tid, _name in page.archive_form.recommendation_categories()
        if tid != first_default.tid
    ]
    first_tid, second_tid = category_tids[:2]
    requests = _recommendation_requests(page)
    page.archive_form.category_recommendation_button.click()
    requests.finish(
        0,
        VideoSubmissionRecommendation(
            "", first_tid, (0,), ("推荐标签 A",)
        ),
    )
    page.archive_selector.setCurrentIndex(second_index)
    page.archive_form.category_recommendation_button.click()
    requests.finish(
        1,
        VideoSubmissionRecommendation(
            "", second_tid, (1,), ("推荐标签 B",)
        ),
    )

    first_groups = (TagGroup("A 标题组", ("稿件 A",)),)
    second_groups = (TagGroup("B 标题组", ("稿件 B",)),)
    first_candidates = first.form_snapshot.candidates
    second_candidates = second.form_snapshot.candidates
    assert first_candidates.category_tid == first_tid
    assert first_candidates.tags == ("推荐标签 A",)
    assert first_candidates.tag_groups == first_groups
    assert second_candidates.category_tid == second_tid
    assert second_candidates.tags == ("推荐标签 B",)
    assert second_candidates.tag_groups == second_groups

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    page.archive_form.category_recommendation_button.click()
    assert len(requests.requests) == 3
    pending_refresh = requests.requests[2]

    for record, saved, tid, tags, groups in (
        (second, second_candidates, second_tid, ("推荐标签 B",), second_groups),
        (first, first_candidates, first_tid, ("推荐标签 A",), first_groups),
        (second, second_candidates, second_tid, ("推荐标签 B",), second_groups),
    ):
        page.archive_selector.setCurrentIndex(
            page.archive_selector.findData(record.record_id)
        )
        _assert_visible_recommendations(
            page, tid=tid, tags=tags, tag_groups=groups, busy=True
        )
        assert record.form_snapshot.candidates == saved
        final_meta = page.archive_form.archive_meta()
        default = first_default if record is first else second_default
        assert final_meta.tags == default.tags
        assert final_meta.tid == default.tid

    pending_refresh.completed(
        VideoSubmissionRecommendation(
            "", second_tid, (1,), ("迟到替换标签",)
        )
    )
    pending_refresh.released()
    _assert_visible_recommendations(
        page,
        tid=second_tid,
        tags=("推荐标签 B",),
        tag_groups=second_groups,
    )
    assert second.form_snapshot.candidates == second_candidates
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    _assert_visible_recommendations(
        page,
        tid=first_tid,
        tags=("推荐标签 A",),
        tag_groups=first_groups,
    )
    assert first.form_snapshot.candidates == first_candidates


def test_source_recommendations_do_not_leak_into_a_loaded_draft(
    qtbot, monkeypatch
) -> None:
    page = _page(qtbot)
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/source",
            title="Imported title",
            source_url="https://example.test/source",
            origin="online",
        )
    )
    source_record = page.session.current
    page.archive_form.set_recommendation_candidates(("source candidate",), 122)
    task_id = page.queue.add_draft(
        ArchiveMeta(title="Draft title", tid=122, tags=("Draft tag",)),
        UploadSelection(video_path=""),
    )
    task = page.queue.task(task_id)
    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: True)

    page._edit_draft(task)

    draft_record = page.session.current
    assert draft_record.record_id != source_record.record_id
    assert draft_record.draft_id == task.draft_id
    assert page.archive_form.candidate_snapshot().tags == ()
    assert page.archive_form.archive_meta().tags == ("Draft tag",)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(source_record.record_id)
    )
    assert page.archive_form.candidate_snapshot().tags == ("source candidate",)


def test_archive_selector_keeps_edits_when_metadata_is_reparsed(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/a",
            title="稿件 A",
            description="简介 A",
            source_url="https://example.test/a",
            origin="online",
        )
    )
    first = page.session.current
    page.archive_form.title_edit.setText("A 的手动标题")
    page.archive_form.description_edit.setPlainText("A 的手动简介")
    page.archive_form.tags_edit.setText("A 的标签")

    page.record_metadata(
        VideoMetadata(
            key="https://example.test/b",
            title="稿件 B",
            description="简介 B",
            source_url="https://example.test/b",
            origin="online",
        )
    )
    second = page.session.find_by_url("https://example.test/b")
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )
    page.archive_form.title_edit.setText("B 的手动标题")
    page.archive_form.description_edit.setPlainText("B 的手动简介")

    page.record_metadata(
        VideoMetadata(
            key="https://example.test/a",
            title="来自重新解析的新原标题",
            description="新简介",
            source_url="https://example.test/a",
            origin="online",
        )
    )
    assert page.session.current_record_id == second.record_id
    assert page.archive_form.title_edit.text() == "B 的手动标题"
    assert page.archive_form.description_edit.toPlainText() == "B 的手动简介"

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first.record_id)
    )
    assert page.archive_form.title_edit.text() == "A 的手动标题"
    assert page.archive_form.description_edit.toPlainText() == "A 的手动简介"
    assert page.archive_form.tags_edit.text() == "A 的标签"
    assert first.source.title == "来自重新解析的新原标题"
    assert page.archive_selector.count() == 2


def test_archive_selector_uses_original_title_after_title_translation(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/original-title",
            title="Original title",
            source_url="https://example.test/original-title",
            origin="online",
        )
    )
    record = page.session.current
    assert record is not None
    assert page.set_translated_title(record.record_id, "翻译后的标题") is True

    index = page.archive_selector.findData(record.record_id)
    assert page.archive_selector.itemText(index) == "Original title"


def test_loaded_draft_edits_survive_switching_and_keep_independent_identity(
    qtbot, tmp_path, monkeypatch
) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="视频来源标题",
            description="来源简介",
            media_path=str(video),
            origin="embedded",
        )
    )
    source_record = page.session.current
    task_id = page.queue.add_draft(
        ArchiveMeta(title="草稿内容", tid=1),
        UploadSelection(video_path=str(video)),
    )
    task = page.queue.task(task_id)
    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: True)

    page._edit_draft(task)
    draft_record = page.session.current
    page.archive_form.description_edit.setPlainText("尚未保存的草稿编辑")
    assert draft_record.record_id != source_record.record_id

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(source_record.record_id)
    )
    assert page.archive_form.title_edit.text() == "视频来源标题"
    assert page.session.current.draft_id is None

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(draft_record.record_id)
    )
    assert page.archive_form.description_edit.toPlainText() == "尚未保存的草稿编辑"
    assert page.session.current.draft_id == task.draft_id
    assert task.meta.desc == ""


def test_preflight_blocks_draft_and_failed_task_context_switches(
    qtbot, tmp_path, monkeypatch
) -> None:
    workers = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=workers)
    _fill_valid(page, tmp_path)
    page._login_verified = True
    original = page.archive_form.archive_meta()
    task_id = page.queue.add_draft(ArchiveMeta(title="另一个草稿", tid=1), UploadSelection(video_path="other.mp4"))
    task = page.queue.task(task_id)
    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(page_module, "exec_modal", lambda *_args: QDialog.DialogCode.Rejected)
    page.submit_current()
    assert page._submission_busy
    page._edit_draft(task)
    page._reconfirm_task(task)
    assert page.archive_form.archive_meta() == original
    workers.workers[-1].complete()
    assert not page._submission_busy


def test_preflight_finds_subtitle_exported_after_the_form_was_filled(
    qtbot, tmp_path, monkeypatch
) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    page.set_language_provider(lambda: ("English", "Simplified Chinese"))
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="标题",
            description="简介",
            media_path=str(video),
            download_root=str(tmp_path),
            origin="embedded",
        )
    )
    page.session.current.media_scan_pending = False
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True
    late_translation = tmp_path / "译文_episode.srt"
    late_translation.write_text("cue", encoding="utf-8")
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    assert page.submit_current() is not None
    _service, _meta, selection = page.queue.submissions[-1]
    assert [(track.path, track.lan) for track in selection.subtitles] == [
        (str(late_translation), "zh")
    ]


def test_submission_confirmation_warns_when_no_subtitle_was_found_or_selected(
    qtbot, tmp_path, monkeypatch
) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="标题",
            description="简介",
            media_path=str(video),
            download_root=str(tmp_path),
            origin="embedded",
        )
    )
    page.session.current.media_scan_pending = False
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True
    dialogs: list[BiliSubmitConfirmDialog] = []

    def accept(dialog, *_args):
        dialogs.append(dialog)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(page_module, "exec_modal", accept)
    assert page.submit_current() is not None
    assert len(dialogs) == 1
    assert "未找到或未选择 CC 字幕" in dialogs[0].contentLabel.text()
    assert "不会附带字幕" in dialogs[0].contentLabel.text()


def test_loading_a_draft_schedules_a_merged_automatic_recommendation_check(
    qtbot, monkeypatch
) -> None:
    page = _page(qtbot)
    scheduled: list[int] = []
    monkeypatch.setattr(
        page,
        "_schedule_automatic_submissions",
        lambda delay_ms: scheduled.append(delay_ms),
    )

    page._seed_form_from(
        ArchiveMeta(
            title="草稿标题",
            tid=122,
            tags=("标签",),
            copyright=1,
            desc="草稿简介",
        ),
        UploadSelection(video_path=""),
    )

    assert scheduled == [page_module.BiliRecommendationController.INPUT_DEBOUNCE_MS]


def test_default_upload_service_uses_managed_ffmpeg_bundle(qtbot, tmp_path) -> None:
    package = tmp_path / "ffmpeg-package"
    package.mkdir()
    ffmpeg = package / "ffmpeg.exe"
    ffprobe = package / "ffprobe.exe"
    ffmpeg.touch()
    ffprobe.touch()

    class Resolver:
        def resolve(self, component_id):
            assert component_id == "ffmpeg"
            return ResolvedComponent(
                spec=COMPONENT_CATALOG[component_id],
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                root=package,
                files=(ffmpeg, ffprobe),
            )

    page = BiliUploadPage(
        component_resolver=Resolver(),
        queue=FakeQueue(),
        function_worker_factory=WorkerFactory(),
    )
    qtbot.addWidget(page)

    assert page.service.ffmpeg_path == ffmpeg
    assert page.service.ffprobe_path == ffprobe


def test_installing_ffmpeg_refreshes_running_upload_service(qtbot, tmp_path) -> None:
    package = tmp_path / "ffmpeg-package"
    ffmpeg = package / "ffmpeg.exe"
    ffprobe = package / "ffprobe.exe"

    class Resolver:
        installed = False

        def resolve(self, component_id):
            assert component_id == "ffmpeg"
            if not self.installed:
                return ResolvedComponent(
                    spec=COMPONENT_CATALOG[component_id],
                    source=ResolutionSource.MISSING,
                    health=HealthState.MISSING,
                )
            return ResolvedComponent(
                spec=COMPONENT_CATALOG[component_id],
                source=ResolutionSource.MANAGED,
                health=HealthState.AVAILABLE,
                root=package,
                files=(ffmpeg, ffprobe),
            )

    class DraftStore:
        load_calls = 0

        def load(self):
            self.load_calls += 1
            return ()

    resolver = Resolver()
    draft_store = DraftStore()
    page = BiliUploadPage(
        component_resolver=resolver,
        queue=FakeQueue(),
        function_worker_factory=WorkerFactory(),
        draft_store=draft_store,
    )
    qtbot.addWidget(page)
    assert page.service.ffprobe_path is None
    assert draft_store.load_calls == 1

    package.mkdir()
    ffmpeg.touch()
    ffprobe.touch()
    resolver.installed = True
    page.refresh_component_paths("ffmpeg")

    assert page.service.ffmpeg_path == ffmpeg
    assert page.service.ffprobe_path == ffprobe
    assert draft_store.load_calls == 1


def _meta(**changes) -> ArchiveMeta:
    values = {
        "title": "队列稿件",
        "tid": 122,
        "tags": ("测试",),
        "copyright": 1,
        "source": "",
        "desc": "稿件简介",
        "dynamic": "投稿动态",
        "cover_path": "",
        "open_subtitle": True,
    }
    values.update(changes)
    return ArchiveMeta(**values)


def test_constructor_has_no_account_or_category_io_and_stable_names(qtbot) -> None:
    store = FakeStore()
    service = FakeService(store)
    factory = WorkerFactory()

    page = _page(qtbot, service=service, factory=factory)

    assert page.objectName() == "videoSubmissionInterface"
    assert page.account_status_label.text() == "尚未检查"
    assert store.calls == []
    assert factory.workers == []
    expected = {
        "biliAccountStatusLabel",
        "biliBrowserCombo",
        "biliBrowserImportButton",
        "biliCookieFileImportButton",
        "biliLoginTestButton",
        "biliCategoryRefreshButton",
        "biliSubmitButton",
        "biliQueueSummaryLabel",
        "biliQueueContainer",
        "biliQueueEmptyLabel",
        "biliQueueClearButton",
    }
    assert expected <= {
        widget.objectName()
        for widget in page.findChildren(QWidget)
        if widget.objectName()
    }
    assert "网页端创作中心接口" in page.findChild(
        QLabel, "biliInterfaceNoticeLabel"
    ).text()


def test_seed_discovers_a_nested_matching_cover(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    nested = tmp_path / "season" / "covers"
    nested.mkdir(parents=True)
    cover = nested / "episode-cover.jpg"
    cover.write_bytes(b"cover")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
    )

    assert page.archive_form.cover_path_edit.text() == str(cover)


def test_seed_asks_which_cover_when_two_match_equally_well(qtbot, tmp_path) -> None:
    """两个候选一样有道理时，替用户挑一个就是替他决定投出去的封面（N-12）。"""
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    (tmp_path / "episode-cover.jpg").write_bytes(b"cover")
    (tmp_path / "episode-poster.png").write_bytes(b"cover")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
    )

    assert page.archive_form.cover_path_edit.text() == ""
    assert "请手动选择封面" in page.submit_status_label.text()


def test_seed_does_not_adopt_a_cover_belonging_to_a_longer_cjk_stem(
    qtbot, tmp_path
) -> None:
    """「视频.mp4」的封面不该是「长视频」的那一张（N-12）。"""
    page = _page(qtbot)
    video = tmp_path / "视频.mp4"
    video.write_bytes(b"video")
    (tmp_path / "长视频.png").write_bytes(b"cover")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
    )

    assert page.archive_form.cover_path_edit.text() == ""


def test_seed_adopts_a_packaged_translation_in_the_settings_language(
    qtbot,
    tmp_path,
) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    package = tmp_path / "episode"
    package.mkdir()
    # 打包导出把译文搬进以源文件名命名的子目录，视频同级目录里什么都不剩。
    translated = package / "英译_episode.srt"
    translated.write_text("cue", encoding="utf-8")
    (package / "episode.srt").write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
        target_lang="English",
    )

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [(str(translated), "en")]


def test_seed_skips_a_language_suffixed_source_transcript(qtbot, tmp_path) -> None:
    """原文转写常带 ``.en-US`` 后缀，且按名字排在译文前面，最容易被误当译文。"""
    page = _page(qtbot)
    video = tmp_path / "ellipses with 3 foci.mp4"
    video.write_bytes(b"video")
    original = tmp_path / "ellipses with 3 foci.en-US.srt"
    original.write_text("cue", encoding="utf-8")
    translated = tmp_path / "译文_ellipses with 3 foci.en-US.srt"
    translated.write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
    )

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [(str(translated), "zh")]


def test_seed_never_adopts_a_lone_source_transcript_without_its_language(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    video = tmp_path / "ellipses with 3 foci.mp4"
    video.write_bytes(b"video")
    # 只有原文，没有译文，交接也没带源语言：语言未知，宁可空着。
    (tmp_path / "ellipses with 3 foci.en-US.srt").write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
    )

    assert page.archive_form.subtitle_list.tracks() == ()


def test_seed_leaves_the_source_transcript_alone_without_its_language(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    # 只有原文转写，交接没带源语言，不能替用户猜。
    (tmp_path / "episode.srt").write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        "测试简介",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
    )

    assert page.archive_form.subtitle_list.tracks() == ()


def test_seed_adopts_both_tracks_when_the_source_language_is_known(
    qtbot, tmp_path
) -> None:
    """交接带上源语言后，原文转写和译文一起填成两条 CC 字幕。"""
    page = _page(qtbot)
    video = tmp_path / "ellipses with 3 foci.mp4"
    video.write_bytes(b"video")
    original = tmp_path / "ellipses with 3 foci.srt"
    original.write_text("cue", encoding="utf-8")
    translated = tmp_path / "译文_ellipses with 3 foci.srt"
    translated.write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [
        (str(translated), "zh"),
        (str(original), "en"),
    ]
    assert page.archive_form.subtitle_list.errors() == ()


def test_explicit_video_selection_discovers_media_for_passive_record(
    qtbot, tmp_path
) -> None:
    page = _page(qtbot)
    page.set_language_provider(lambda: ("English", "Simplified Chinese"))

    first_video = tmp_path / "first.mp4"
    second_video = tmp_path / "second.mp4"
    first_video.write_bytes(b"video")
    second_video.write_bytes(b"video")
    (tmp_path / "second.jpg").write_bytes(b"cover")
    second_original = tmp_path / "second.srt"
    second_translation = tmp_path / "译文_second.srt"
    second_original.write_text("cue", encoding="utf-8")
    second_translation.write_text("cue", encoding="utf-8")

    first = page.record_metadata(
        VideoMetadata(
            key=str(first_video),
            title="First",
            media_path=str(first_video),
            download_root=str(tmp_path),
            origin="embedded",
        ),
        discover_media=False,
        request_missing_titles=False,
    )
    second = page.record_metadata(
        VideoMetadata(
            key=str(second_video),
            title="Second",
            media_path=str(second_video),
            download_root=str(tmp_path),
            origin="embedded",
        ),
        discover_media=False,
        request_missing_titles=False,
    )
    assert first is not None
    assert second is not None

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(second.record_id)
    )

    assert page.session.current is second
    assert page.archive_form.cover_path_edit.text() == str(tmp_path / "second.jpg")
    tracks = page.archive_form.subtitle_list.tracks()
    assert {(track.path, track.lan) for track in tracks} == {
        (str(second_original), "en"),
        (str(second_translation), "zh"),
    }
    assert second.record_id in page._passive_record_ids


def test_explicit_video_selection_rescans_for_late_cover_and_subtitles(
    qtbot, tmp_path
) -> None:
    page = _page(qtbot)
    first_video = tmp_path / "first.mp4"
    second_video = tmp_path / "second.mp4"
    first_video.write_bytes(b"video")
    second_video.write_bytes(b"video")

    page.set_seed(
        str(first_video),
        "First",
        download_root=str(tmp_path),
        source_lang="English",
        target_lang="Simplified Chinese",
    )
    first_record_id = page.session.current_record_id
    assert first_record_id is not None
    first = page.session.get(first_record_id)
    assert first is not None

    page.set_seed(str(second_video), "Second", download_root=str(tmp_path))
    assert page.session.current is not first

    first_cover = tmp_path / "first.jpg"
    first_original = tmp_path / "first.srt"
    first_translation = tmp_path / "译文_first.srt"
    first_cover.write_bytes(b"cover")
    first_original.write_text("cue", encoding="utf-8")
    first_translation.write_text("cue", encoding="utf-8")

    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first_record_id)
    )

    assert page.session.current is first
    assert page.archive_form.cover_path_edit.text() == str(first_cover)
    tracks = page.archive_form.subtitle_list.tracks()
    assert {(track.path, track.lan) for track in tracks} == {
        (str(first_original), "en"),
        (str(first_translation), "zh"),
    }


def test_repeated_seed_discovers_late_media_after_empty_scan(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    seed_args = {
        "download_root": str(tmp_path),
        "source_lang": "English",
        "target_lang": "Simplified Chinese",
    }

    page.set_seed(str(video), "Episode", **seed_args)
    record_id = page.session.current_record_id
    assert record_id is not None

    cover = tmp_path / "episode.jpg"
    original = tmp_path / "episode.srt"
    translation = tmp_path / "译文_episode.srt"
    cover.write_bytes(b"cover")
    original.write_text("cue", encoding="utf-8")
    translation.write_text("cue", encoding="utf-8")

    page.set_seed(str(video), "Episode", **seed_args)

    assert page.session.current_record_id == record_id
    assert page.archive_form.cover_path_edit.text() == str(cover)
    tracks = page.archive_form.subtitle_list.tracks()
    expected = {
        (str(original), "en"),
        (str(translation), "zh"),
    }
    assert {(track.path, track.lan) for track in tracks} == expected
    assert len(tracks) == len(expected)


def test_manual_video_choice_uses_language_provider_for_discovered_subtitles(
    qtbot, tmp_path
) -> None:
    page = _page(qtbot)
    page.set_language_provider(lambda: ("English", "Simplified Chinese"))
    video = tmp_path / "manual.mp4"
    cover = tmp_path / "manual.jpg"
    original = tmp_path / "manual.srt"
    translation = tmp_path / "译文_manual.srt"
    video.write_bytes(b"video")
    cover.write_bytes(b"cover")
    original.write_text("cue", encoding="utf-8")
    translation.write_text("cue", encoding="utf-8")

    page.archive_form.video_path_edit.setText(str(video))

    assert page.archive_form.cover_path_edit.text() == str(cover)
    tracks = page.archive_form.subtitle_list.tracks()
    assert {(track.path, track.lan) for track in tracks} == {
        (str(original), "en"),
        (str(translation), "zh"),
    }
    assert page.archive_form.subtitle_list.errors() == ()


def test_explicit_selection_preserves_manual_cover_clear_and_removed_subtitle(
    qtbot, tmp_path
) -> None:
    factory = WorkerFactory(ImmediateWorker)
    page = _page(qtbot, factory=factory)
    first_video = tmp_path / "first.mp4"
    second_video = tmp_path / "second.mp4"
    first_cover = tmp_path / "first.jpg"
    original = tmp_path / "first.srt"
    translation = tmp_path / "译文_first.srt"
    first_video.write_bytes(b"video")
    second_video.write_bytes(b"video")
    first_cover.write_bytes(b"cover")
    original.write_text("cue", encoding="utf-8")
    translation.write_text("cue", encoding="utf-8")

    page.set_seed(
        str(first_video),
        "First",
        download_root=str(tmp_path),
        source_lang="English",
        target_lang="Simplified Chinese",
    )
    first_record_id = page.session.current_record_id
    assert first_record_id is not None
    first = page.session.get(first_record_id)
    assert first is not None
    assert page.archive_form.cover_path_edit.text() == str(first_cover)
    assert {(track.path, track.lan) for track in page.archive_form.subtitle_list.tracks()} == {
        (str(original), "en"),
        (str(translation), "zh"),
    }

    page.archive_form.cover_clear_button.click()
    original_row = next(
        row
        for row in page.archive_form.subtitle_list.rows
        if row.path_edit.text() == str(original)
    )
    page.archive_form.subtitle_list.remove_row(original_row)
    page.set_seed(str(second_video), "Second", download_root=str(tmp_path))
    workers_before_selection = len(factory.workers)
    page.archive_selector.setCurrentIndex(
        page.archive_selector.findData(first_record_id)
    )

    assert page.session.current is first
    assert len(factory.workers) == workers_before_selection + 1
    assert page.archive_form.cover_path_edit.text() == ""
    tracks = page.archive_form.subtitle_list.tracks()
    assert {(track.path, track.lan) for track in tracks} == {
        (str(translation), "zh"),
    }
    assert all(track.path != str(original) for track in tracks)

    page.set_seed(
        str(first_video),
        "First",
        download_root=str(tmp_path),
        source_lang="English",
        target_lang="Simplified Chinese",
    )
    assert page.session.current is first
    assert page.archive_form.cover_path_edit.text() == ""
    assert {(track.path, track.lan) for track in page.archive_form.subtitle_list.tracks()} == {
        (str(translation), "zh"),
    }

    manual_cover = tmp_path / "chosen-cover.jpg"
    manual_cover.write_bytes(b"manual cover")
    page.archive_form.cover_path_edit.setText(str(manual_cover))
    page.set_seed(
        str(first_video),
        "First",
        download_root=str(tmp_path),
        source_lang="English",
        target_lang="Simplified Chinese",
    )
    assert page.archive_form.cover_path_edit.text() == str(manual_cover)


def test_clearing_empty_cover_protects_against_late_scan(qtbot, tmp_path) -> None:
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=factory)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")

    page.set_seed(
        str(video),
        "Episode",
        download_root=str(tmp_path),
        source_lang="English",
        target_lang="Simplified Chinese",
    )
    assert len(factory.workers) == 1
    page.archive_form.cover_clear_button.click()
    cover = tmp_path / "episode.jpg"
    original = tmp_path / "episode.srt"
    translation = tmp_path / "译文_episode.srt"
    cover.write_bytes(b"cover")
    original.write_text("cue", encoding="utf-8")
    translation.write_text("cue", encoding="utf-8")

    factory.workers[0].complete()

    assert page.archive_form.cover_path_edit.text() == ""
    assert page.archive_form.cover_path_manually_edited is True
    assert {(track.path, track.lan) for track in page.archive_form.subtitle_list.tracks()} == {
        (str(original), "en"),
        (str(translation), "zh"),
    }


def test_cover_protection_round_trip_and_legacy_snapshot(qtbot, tmp_path) -> None:
    from gui.video_submission_session_codec import decode_record_ui_state, encode_record_ui_state
    from subforge_app.video_submission_session_store import VideoSubmissionSessionStore

    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    cover = tmp_path / "episode.jpg"
    video.write_bytes(b"video")
    cover.write_bytes(b"cover")
    page.set_seed(str(video), "Episode", download_root=str(tmp_path))
    record = page.session.current
    assert record is not None
    assert page.archive_form.cover_path_edit.text() == str(cover)
    assert page.archive_form.cover_path_manually_edited is False

    page.archive_form.cover_clear_button.click()
    page._save_current_archive_profile()
    assert record.form_snapshot.cover_path_manually_edited is True
    ui_state = encode_record_ui_state(record)
    decoded_ui_state = decode_record_ui_state(ui_state)
    assert decoded_ui_state["form_snapshot"].cover_path_manually_edited is True

    store = VideoSubmissionSessionStore(tmp_path / "session.json")
    state = page.session.export_state(ui_state={record.record_id: ui_state})
    assert store.save(state, revision=1).ok
    assert store.load().state is not None

    legacy_state = page.session.export_state(
        ui_state={record.record_id: encode_record_ui_state(record)}
    )
    legacy_snapshot = legacy_state["records"][0]["ui_state"]["form_snapshot"]
    legacy_snapshot.pop("cover_path_manually_edited")
    assert store.save(legacy_state, revision=2).ok
    legacy_ui_state = store.load().state["records"][0]["ui_state"]
    legacy_decoded = decode_record_ui_state(legacy_ui_state)
    assert legacy_decoded["form_snapshot"].cover_path_manually_edited is False

    invalid_state = page.session.export_state(
        ui_state={record.record_id: encode_record_ui_state(record)}
    )
    invalid_state["records"][0]["ui_state"]["form_snapshot"][
        "cover_path_manually_edited"
    ] = "true"
    assert not store.save(invalid_state, revision=3).ok


def test_discovery_adopts_both_tracks_from_a_packaged_subdirectory(
    qtbot, tmp_path
) -> None:
    """打包导出把两条字幕都搬进子目录，递归搜索要把两条都带回来。"""
    page = _page(qtbot)
    video = tmp_path / "ellipses with 3 foci.mp4"
    video.write_bytes(b"video")
    package = tmp_path / "ellipses with 3 foci"
    package.mkdir()
    original = package / "ellipses with 3 foci.srt"
    original.write_text("cue", encoding="utf-8")
    translated = package / "译文_ellipses with 3 foci.srt"
    translated.write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [
        (str(translated), "zh"),
        (str(original), "en"),
    ]


def test_seed_skips_the_source_track_when_both_languages_agree(qtbot, tmp_path) -> None:
    """源语言和目标语言相同不是双语字幕，第二行只会撞成重复语言。"""
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    (tmp_path / "episode.srt").write_text("cue", encoding="utf-8")
    translated = tmp_path / "译文_episode.srt"
    translated.write_text("cue", encoding="utf-8")

    page.set_seed(
        str(video),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="Simplified Chinese",
    )

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [(str(translated), "zh")]


def test_seed_follows_the_video_into_the_package_directory(qtbot, tmp_path) -> None:
    """打包导出把视频一起搬走后，交接过来的路径已经失效，要跟着搬。"""
    page = _page(qtbot)
    package = tmp_path / "ellipses with 3 foci"
    package.mkdir()
    video = package / "ellipses with 3 foci.mp4"
    video.write_bytes(b"video")
    cover = package / "ellipses with 3 foci.jpg"
    cover.write_bytes(b"cover")
    original = package / "ellipses with 3 foci.srt"
    original.write_text("cue", encoding="utf-8")
    translated = package / "译文_ellipses with 3 foci.srt"
    translated.write_text("cue", encoding="utf-8")

    page.set_seed(
        # 交接里还是搬走之前的位置。
        str(tmp_path / "ellipses with 3 foci.mp4"),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )

    assert page.archive_form.video_path_edit.text() == str(video)
    assert page.archive_form.cover_path_edit.text() == str(cover)
    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [
        (str(translated), "zh"),
        (str(original), "en"),
    ]


def test_seed_keeps_a_video_path_that_still_exists(qtbot, tmp_path) -> None:
    """视频还在原地，就算打包目录里有个同名副本也不许改。"""
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    package = tmp_path / "episode"
    package.mkdir()
    (package / "episode.mp4").write_bytes(b"copy")

    page.set_seed(str(video), "标题", download_root=str(tmp_path))

    assert page.archive_form.video_path_edit.text() == str(video)


def test_late_subtitle_discovery_does_not_touch_a_manual_choice(qtbot, tmp_path) -> None:
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=factory)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    discovered = tmp_path / "pack" / "译文_episode.srt"
    discovered.parent.mkdir()
    discovered.write_text("cue", encoding="utf-8")
    manual = tmp_path / "manual.srt"
    manual.write_text("cue", encoding="utf-8")

    page.set_seed(str(video), "标题", download_root=str(tmp_path))
    page.archive_form.subtitle_list.add_row(lan="ja", path=str(manual))
    factory.workers[0].complete()

    tracks = page.archive_form.subtitle_list.tracks()
    assert [(track.path, track.lan) for track in tracks] == [(str(manual), "ja")]


def test_refresh_subtitles_finds_late_exports_beside_the_add_button(
    qtbot, tmp_path
) -> None:
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    page.set_seed(
        str(video),
        "标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )
    manual = tmp_path / "manual.srt"
    manual.write_text("cue", encoding="utf-8")
    page.archive_form.subtitle_list.add_row(lan="ja", path=str(manual))
    translated = tmp_path / "译文_episode.srt"
    original = tmp_path / "episode.srt"
    translated.write_text("cue", encoding="utf-8")
    original.write_text("cue", encoding="utf-8")

    subtitle_list = page.archive_form.subtitle_list
    assert subtitle_list.refresh_button.objectName() == "biliSubtitleRefreshButton"
    subtitle_list.refresh_button.click()

    assert [(track.path, track.lan) for track in subtitle_list.tracks()] == [
        (str(manual), "ja"),
        (str(translated), "zh"),
        (str(original), "en"),
    ]
    assert "已补入 2 条字幕" in subtitle_list.hint_label.text()


def test_refresh_subtitles_keeps_an_in_flight_cover_discovery(
    qtbot, tmp_path
) -> None:
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=factory)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    cover = tmp_path / "episode.jpg"
    cover.write_bytes(b"cover")
    page.set_seed(str(video), "标题", download_root=str(tmp_path))

    page.archive_form.subtitle_list.refresh_button.click()
    assert len(factory.workers) == 2
    factory.workers[1].complete()
    factory.workers[0].complete()

    assert page.archive_form.cover_path_edit.text() == str(cover)


def test_seed_without_a_matching_cover_clears_the_previous_draft(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    video = tmp_path / "new-video.mp4"
    video.write_bytes(b"video")
    page.archive_form.cover_path_edit.setText("C:/old/cover.png")

    page.set_seed(str(video), "New", download_root=str(tmp_path))

    assert page.archive_form.cover_path_edit.text() == ""


def test_late_cover_discovery_does_not_override_a_new_seed_or_manual_cover(
    qtbot,
    tmp_path,
) -> None:
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=factory)
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    first_cover = tmp_path / "first.jpg"
    second_cover = tmp_path / "second.jpg"
    first_cover.write_bytes(b"first-cover")
    second_cover.write_bytes(b"second-cover")

    page.set_seed(str(first), "First", download_root=str(tmp_path))
    page.set_seed(str(second), "Second", download_root=str(tmp_path))
    page.archive_form.cover_path_edit.setText("C:/manual/cover.png")

    factory.workers[0].complete()
    factory.workers[1].complete()

    assert page.archive_form.selection().video_path == str(second)
    assert page.archive_form.cover_path_edit.text() == "C:/manual/cover.png"


def test_invalid_submission_never_opens_confirmation(qtbot, monkeypatch) -> None:
    page = _page(qtbot)
    calls: list[object] = []
    monkeypatch.setattr(page_module, "exec_modal", lambda *args: calls.append(args))

    assert page.submit_current() is None

    assert calls == []
    assert "未通过校验" in page.submit_status_label.text()
    assert page.queue.submissions == []


def test_unverified_submission_tests_the_login_before_confirming(
    qtbot, tmp_path, monkeypatch
) -> None:
    service = FakeService()
    page = _page(qtbot, service=service)
    _fill_valid(page, tmp_path)
    page._login_verified = False
    monkeypatch.setattr(
        page_module, "exec_modal", lambda *_args: QDialog.DialogCode.Accepted
    )

    task_id = page.submit_current()

    assert service.login_calls == 1
    assert page._login_verified is True
    assert "登录有效" in page.account_status_label.text()
    assert "secret" not in page.account_status_label.text()
    assert task_id is not None
    assert page.queue.submissions != []
    assert page._account_busy is False
    assert page.browser_import_button.isEnabled() is True


def test_verified_submission_does_not_retest_the_login(
    qtbot, tmp_path, monkeypatch
) -> None:
    service = FakeService()
    page = _page(qtbot, service=service)
    _fill_valid(page, tmp_path)
    monkeypatch.setattr(
        page_module, "exec_modal", lambda *_args: QDialog.DialogCode.Accepted
    )

    assert page.submit_current() is not None

    assert service.login_calls == 0


def test_failed_submission_login_check_blocks_the_queue(
    qtbot, tmp_path, monkeypatch
) -> None:
    service = FakeService()
    service.check_login = lambda: (_ for _ in ()).throw(
        CookieExpiredError("cookie probe detail")
    )
    page = _page(qtbot, service=service)
    _fill_valid(page, tmp_path)
    page._login_verified = False
    calls: list[object] = []
    monkeypatch.setattr(page_module, "exec_modal", lambda *args: calls.append(args))

    assert page.submit_current() is None

    assert calls == []
    assert page.queue.submissions == []
    assert page._login_verified is False
    assert "登录状态已失效" in page.account_status_label.text()
    assert "未加入投稿队列" in page.submit_status_label.text()
    assert page._account_busy is False
    assert page._submission_busy is False
    assert page.browser_import_button.isEnabled() is True


def test_submission_waits_for_a_running_account_operation(
    qtbot, tmp_path, monkeypatch
) -> None:
    service = FakeService()
    page = _page(qtbot, service=service)
    _fill_valid(page, tmp_path)
    page._login_verified = False
    page._account_busy = True
    calls: list[object] = []
    monkeypatch.setattr(page_module, "exec_modal", lambda *args: calls.append(args))

    assert page.submit_current() is None

    assert calls == []
    assert service.login_calls == 0
    assert page._submission_busy is False
    assert "账号操作正在进行" in page.submit_status_label.text()


def test_final_file_probe_runs_behind_the_function_worker(
    qtbot, tmp_path, monkeypatch
) -> None:
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, factory=factory)
    _fill_valid(page, tmp_path)
    dialogs: list[object] = []
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda dialog, *_args: dialogs.append(dialog) or QDialog.DialogCode.Rejected,
    )

    assert page.media_section.isEnabled()
    assert page.submit_current() is None

    assert page._submission_busy is True
    assert page.submit_button.isEnabled() is False
    assert page.media_section.isEnabled() is False
    assert page.archive_form.video_path_edit.isEnabled() is False
    assert page.archive_form.video_browse_button.isEnabled() is False
    assert page.archive_form.subtitle_list.isEnabled() is False
    assert dialogs == []
    factory.workers[-1].complete()
    assert page._submission_busy is False
    assert page.submit_button.isEnabled() is True
    assert page.media_section.isEnabled() is True
    assert page.archive_form.video_path_edit.isEnabled() is True
    assert page.archive_form.video_browse_button.isEnabled() is True
    assert page.archive_form.subtitle_list.isEnabled() is True
    assert isinstance(dialogs[-1], BiliSubmitConfirmDialog)


def _package_after_seeding(tmp_path) -> tuple[Path, dict[str, Path]]:
    """Seed-time layout, then the move 打包导出 makes once translation finishes."""
    stem = "ellipses with 3 foci"
    names = {
        "video": f"{stem}.mp4",
        "cover": f"{stem}.jpg",
        "translated": f"译文_{stem}.srt",
        "original": f"{stem}.srt",
    }
    for name in names.values():
        (tmp_path / name).write_bytes(b"payload")
    package = tmp_path / stem
    package.mkdir()
    return package, {key: tmp_path / name for key, name in names.items()}


def test_submission_follows_the_cover_and_subtitles_into_the_package_directory(
    qtbot, tmp_path, monkeypatch
) -> None:
    """打包导出 runs after seeding: every local file moved, not just the video."""
    page = _page(qtbot)
    package, seeded = _package_after_seeding(tmp_path)
    page.set_seed(
        str(seeded["video"]),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True
    assert page.archive_form.cover_path_edit.text() == str(seeded["cover"])
    assert len(page.archive_form.subtitle_list.tracks()) == 2
    moved = {key: package / path.name for key, path in seeded.items()}
    for key, path in seeded.items():
        path.rename(moved[key])
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    assert page.submit_current() is not None

    assert page.archive_form.video_path_edit.text() == str(moved["video"])
    assert page.archive_form.cover_path_edit.text() == str(moved["cover"])
    assert [track.path for track in page.archive_form.subtitle_list.tracks()] == [
        str(moved["translated"]),
        str(moved["original"]),
    ]
    _service, meta, selection = page.queue.submissions[-1]
    assert meta.cover_path == str(moved["cover"])
    assert selection.video_path == str(moved["video"])
    assert [track.path for track in selection.subtitles] == [
        str(moved["translated"]),
        str(moved["original"]),
    ]


def test_submission_keeps_local_files_that_are_still_where_the_form_says(
    qtbot, tmp_path, monkeypatch
) -> None:
    """A same-named copy in the package directory must not displace live paths."""
    page = _page(qtbot)
    package, seeded = _package_after_seeding(tmp_path)
    for path in seeded.values():
        (package / path.name).write_bytes(b"copy")
    page.set_seed(
        str(seeded["video"]),
        "测试标题",
        download_root=str(tmp_path),
        target_lang="Simplified Chinese",
        source_lang="English",
    )
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    assert page.submit_current() is not None

    _service, meta, selection = page.queue.submissions[-1]
    assert selection.video_path == str(seeded["video"])
    assert meta.cover_path == str(seeded["cover"])
    assert [track.path for track in selection.subtitles] == [
        str(seeded["translated"]),
        str(seeded["original"]),
    ]


def test_submission_reports_a_subtitle_that_no_move_explains(
    qtbot, tmp_path, monkeypatch
) -> None:
    """Only a file the walk actually finds is adopted -- the rest still error."""
    page = _page(qtbot)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    page._launch_media_discovery = lambda *_args: None
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="测试标题",
            media_path=str(video),
            download_root=str(tmp_path),
            origin="embedded",
        )
    )
    page.session.current.media_scan_pending = False
    page.archive_form.tags_edit.setText("测试, 投稿")
    page._login_verified = True
    vanished = tmp_path / "手选字幕.srt"
    vanished.write_text("cue", encoding="utf-8")
    page.archive_form.subtitle_list.add_row(lan="ja", path=str(vanished))
    vanished.unlink()
    dialogs: list[object] = []
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda dialog, *_args: dialogs.append(dialog) or QDialog.DialogCode.Accepted,
    )

    assert page.submit_current() is None

    assert dialogs == []
    assert "字幕（ja）文件不存在" in page.archive_form.validation_label.text()
    assert [track.path for track in page.archive_form.subtitle_list.tracks()] == [str(vanished)]


def test_confirmation_only_shows_yes_no_and_accepts_immutable_dtos(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    service = FakeService()
    page = _page(qtbot, service=service, queue=queue)
    _fill_valid(page, tmp_path)
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"cover")
    subtitle = tmp_path / "translation.srt"
    subtitle.write_text("cue", encoding="utf-8")
    page.archive_form.subtitle_list.add_row(lan="zh", path=str(subtitle))
    page.archive_form.cover_path_edit.setText(str(cover))
    page.archive_form.dynamic_edit.setPlainText("动态正文")
    page.archive_form.open_subtitle_check.setChecked(True)
    dialogs: list[BiliSubmitConfirmDialog] = []

    def accept(dialog, _label, _owner):
        dialogs.append(dialog)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(page_module, "exec_modal", accept)

    task_id = page.submit_current()

    assert task_id == "task-1"
    assert len(queue.submissions) == 1
    submitted_service, meta, selection = queue.submissions[0]
    assert submitted_service is service
    assert meta == page.archive_form.archive_meta()
    assert selection == page.archive_form.selection()
    assert meta.__dataclass_params__.frozen
    assert selection.__dataclass_params__.frozen
    assert dialogs[0].windowTitle() == "确认并加入投稿队列"
    assert dialogs[0].contentLabel.isHidden()
    assert dialogs[0].contentLabel.text() == ""
    assert dialogs[0].yesButton.text() == "确认投稿"
    assert dialogs[0].cancelButton.text() == "否"
    assert dialogs[0].cancelButton.isDefault()


def test_rejected_confirmation_and_duplicate_do_not_queue(qtbot, tmp_path, monkeypatch) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    _fill_valid(page, tmp_path)
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Rejected,
    )

    page.submit_current()

    assert queue.submissions == []
    assert "取消" in page.submit_status_label.text()

    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )
    assert page.submit_current() == "task-1"
    assert page.submit_current() is None
    assert len(queue.submissions) == 1
    assert "未重复加入" in page.submit_status_label.text()


def test_account_browser_file_import_and_login_show_no_cookie_values(
    qtbot, monkeypatch
) -> None:
    store = FakeStore()
    service = FakeService(store)
    page = _page(qtbot, service=service)
    browser_secret = "browser-session-secret"
    monkeypatch.setattr(
        page_module,
        "extract_from_browser",
        lambda browser: {"SESSDATA": browser_secret, "browser": browser},
    )

    page.import_from_browser()

    assert store.calls[0][0] == "save_from"
    assert browser_secret not in page.account_status_label.text()
    assert "已安全保存" in page.account_status_label.text()

    monkeypatch.setattr(
        page_module.FileDialog,
        "getOpenFileName",
        staticmethod(lambda *_args: ("C:/private/cookies.txt", "")),
    )
    page.import_cookie_file()
    assert store.calls[-1] == (
        "save_from",
        "C:/private/cookies.txt",
        "cookies.txt",
    )
    assert "C:/private" not in page.account_status_label.text()

    page.test_login()
    status = page.account_status_label.text()
    assert status == "登录有效：UID 123 · 昵称 测试用户 · 等级 6"
    assert "SESSDATA" not in status
    assert "secret" not in status
    assert page._login_verified is True

    page.import_from_browser()
    assert page._login_verified is False


def test_duplicate_account_operation_is_blocked(qtbot) -> None:
    factory = WorkerFactory(DeferredWorker)
    service = FakeService()
    page = _page(qtbot, service=service, factory=factory)

    page.test_login()
    page.import_from_browser()

    assert len(factory.workers) == 1
    assert service.login_calls == 0
    assert "正在进行" in page.account_status_label.text()
    factory.workers[0].complete()
    assert service.login_calls == 1


def test_account_failure_uses_stable_message_and_redacted_detail(qtbot) -> None:
    service = FakeService()
    service.check_login = lambda: (_ for _ in ()).throw(
        UploadFailedError(
            f"Cookie: session-secret; profile={Path.home()}\\Browser\\Profile"
        )
    )
    page = _page(qtbot, service=service)

    page.test_login()

    status = page.account_status_label.text()
    assert "投稿失败，请稍后重试。" in status
    assert "session-secret" not in status
    assert str(Path.home()) not in status
    assert "[redacted]" in status


def test_categories_load_with_optional_credentials_and_failure_keeps_manual_tid(
    qtbot, monkeypatch
) -> None:
    store = FakeStore()
    service = FakeService(store)
    page = _page(qtbot, service=service)
    calls: list[tuple[object, object]] = []
    categories = (
        ArchiveCategory(
            1,
            "动画",
            (ArchiveCategory(24, "MAD·AMV"), ArchiveCategory(25, "MMD·3D")),
        ),
    )
    monkeypatch.setattr(
        page_module,
        "fetch_archive_categories",
        lambda client_factory, cookies: calls.append((client_factory, cookies))
        or categories,
    )

    page.refresh_categories()

    assert calls == [(service.client_factory, None)]
    assert store.calls == [("exists",)]
    assert page.archive_form.parent_category_combo.currentText() == "动画"
    assert page.archive_form.category_combo.currentData() == 24
    assert "已加载" in page.category_status_label.text()

    store.calls.clear()
    store.has_credentials = True
    page.archive_form.set_categories(())
    page.archive_form.set_tid(77)
    monkeypatch.setattr(
        page_module,
        "fetch_archive_categories",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("Cookie: secret-value")),
    )
    page.refresh_categories()
    assert store.calls == [("exists",), ("ensure_usable",)]
    assert page.archive_form.tid_spin.value() == 77
    assert page.archive_form.tid_spin.isHidden()
    assert "内置分区列表" in page.category_status_label.text()
    assert "secret-value" not in page.category_status_label.text()


def test_credential_failure_invalidates_login_verification(qtbot) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    page._login_verified = True

    queue.task_failed.emit("task", CookieExpiredError("expired"))

    assert page._login_verified is False
    assert "重新导入凭据" in page.account_status_label.text()


def test_queue_rows_progress_actions_open_and_clear(qtbot, monkeypatch) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    task = UploadTask(
        "task-a",
        _meta(),
        UploadSelection("C:/video.mp4"),
        page.service,
        started=True,
        worker=object(),
    )
    queue.add(task)
    row = page._task_rows[task.task_id]
    assert row.phase_label.text() == "处理中"

    task.progress = UploadProgress(phase="upload")
    queue.task_updated.emit(task.task_id)
    assert row.phase_label.text() == "上传"

    task.progress = UploadProgress(phase="upload", percent=12.0)
    queue.task_updated.emit(task.task_id)
    assert page._repaint_timer.isActive()
    assert row.progress_bar.value() == 0
    page._flush_dirty_rows()
    assert row.progress_bar.value() == 12

    task.progress = UploadProgress(phase="submit")
    queue.task_updated.emit(task.task_id)
    assert row.phase_label.text() == "提交"
    page._handle_task_action(task.task_id, "cancel")
    assert queue.cancelled == [task.task_id]

    task.worker = None
    task.result = UploadResult("BV1 A/B", 1, True)
    task.final_state = UploadTaskState.COMPLETED
    queue.task_updated.emit(task.task_id)
    opened: list[QUrl] = []
    monkeypatch.setattr(
        page_module.QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened.append(url) or True),
    )
    page._handle_task_action(task.task_id, "open_archive")
    assert opened[0].toString(QUrl.ComponentFormattingOption.FullyEncoded) == (
        "https://www.bilibili.com/video/BV1%20A%2FB"
    )

    page.clear_finished()
    assert task.task_id not in page._task_rows
    assert page.queue_summary_label.text() == "暂无投稿任务"


def test_details_are_redacted_and_reconfirm_requires_new_dialog(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    video = tmp_path / "failed.mp4"
    video.write_bytes(b"video")
    meta = _meta(
        title="失败稿件",
        tid=24,
        tags=("甲", "乙"),
        copyright=2,
        source="https://example.test/source",
        desc="失败简介",
        dynamic="失败动态",
        cover_path="",
        open_subtitle=True,
    )
    task = UploadTask(
        "failed",
        meta,
        UploadSelection(str(video)),
        page.service,
        final_state=UploadTaskState.FAILED,
        error=UploadFailedError("Cookie: session-secret"),
    )
    queue.add(task)
    page._login_verified = True
    dialogs: list[object] = []

    def reject(dialog, _label, _owner):
        dialogs.append(dialog)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(page_module, "exec_modal", reject)
    page._handle_task_action(task.task_id, "details")
    detail = dialogs[-1].contentLabel.text()
    assert "session-secret" not in detail
    assert "[redacted]" in detail

    page._handle_task_action(task.task_id, "reconfirm")
    assert isinstance(dialogs[-1], BiliSubmitConfirmDialog)
    assert queue.submissions == []
    assert page.archive_form.selection().video_path == str(video)
    copied = page.archive_form.archive_meta()
    assert copied.title == meta.title
    assert copied.tid == meta.tid
    assert copied.tags == meta.tags
    assert copied.copyright == meta.copyright
    assert copied.source == meta.source
    assert copied.desc == meta.desc
    assert copied.dynamic == meta.dynamic
    assert copied.cover_path == meta.cover_path
    assert copied.open_subtitle == meta.open_subtitle


def test_reconfirming_a_post_upload_failure_reuses_the_already_uploaded_parts(
    qtbot, tmp_path, monkeypatch
) -> None:
    """简介过长这类失败发生在视频传完之后：改完重投不该再传一遍几个 GB。"""
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    video = tmp_path / "already-uploaded.mp4"
    video.write_bytes(b"video")
    resume = UploadResume(
        videos=({"filename": "uploaded-token"},),
        video_path=str(video),
        video_size=video.stat().st_size,
        video_mtime_ns=video.stat().st_mtime_ns,
    )
    task = UploadTask(
        "rejected",
        _meta(desc="太长的简介"),
        UploadSelection(str(video)),
        page.service,
        final_state=UploadTaskState.FAILED,
        error=UploadFailedError("desc too long"),
        failed_resume=resume,
    )
    queue.add(task)
    page._login_verified = True
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    page._handle_task_action(task.task_id, "reconfirm")

    assert len(queue.submissions) == 1
    resubmitted = queue.task(queue.order[-1])
    assert resubmitted.resume is resume


def test_reconfirming_a_failure_from_before_the_upload_carries_no_parts(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    video = tmp_path / "never-uploaded.mp4"
    video.write_bytes(b"video")
    task = UploadTask(
        "offline",
        _meta(),
        UploadSelection(str(video)),
        page.service,
        final_state=UploadTaskState.FAILED,
        error=UploadFailedError("connection reset"),
    )
    queue.add(task)
    page._login_verified = True
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    page._handle_task_action(task.task_id, "reconfirm")

    assert queue.task(queue.order[-1]).resume is None


def test_submit_phase_reconfirmation_requires_prior_creator_center_check(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page = _page(qtbot, queue=queue)
    video = tmp_path / "ambiguous.mp4"
    video.write_bytes(b"video")
    task = UploadTask(
        "ambiguous",
        _meta(),
        UploadSelection(str(video)),
        page.service,
        final_state=UploadTaskState.FAILED,
        progress=UploadProgress(phase="submit"),
        error=UploadFailedError("timeout"),
    )
    queue.add(task)
    page._login_verified = True
    dialogs: list[object] = []

    def reject_check(dialog, _label, _owner):
        dialogs.append(dialog)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(page_module, "exec_modal", reject_check)
    page._handle_task_action(task.task_id, "reconfirm")

    assert dialogs[-1].objectName() == "biliAmbiguousSubmitDialog"
    assert queue.submissions == []


def test_page_serializes_reusable_upload_defaults_only(qtbot) -> None:
    page = _page(qtbot)
    page.archive_form.set_tid(24)
    page.archive_form.set_copyright(2)
    page.archive_form.source_edit.setText("https://example.test/source")
    page.archive_form.tags_edit.setText("动画, MAD")
    page.archive_form.video_path_edit.setText("C:/private/video.mp4")
    page.archive_form.title_edit.setText("不应保存的草稿")

    settings = page.serialize_settings()

    assert settings["default_tid"] == page.settings.default_tid
    assert settings["default_copyright"] == page.settings.default_copyright
    assert settings["default_tags"] == []
    assert settings["default_source"] == page.settings.default_source
    assert "video_path" not in settings
    assert "title" not in settings


def test_page_discards_tags_saved_by_an_older_instance(qtbot) -> None:
    page = BiliUploadPage(
        settings=UploadSettings(default_tags=("上一实例",)),
        service=FakeService(),
        queue=FakeQueue(),
        function_worker_factory=WorkerFactory(),
    )
    qtbot.addWidget(page)

    assert page.archive_form.archive_meta().tags == ()


def test_self_made_serialization_keeps_reusable_reprint_source(qtbot) -> None:
    page = _page(qtbot)
    page.archive_form.source_edit.setText("https://example.test/source")
    page.archive_form.set_copyright(1)

    settings = page.serialize_settings()

    assert page.archive_form.archive_meta().source == ""
    assert settings["default_source"] == page.settings.default_source


@pytest.mark.serial
def test_accepted_page_submission_runs_through_real_queue_worker(
    qtbot, tmp_path, monkeypatch
) -> None:
    class ThreadedService(FakeService):
        def __init__(self) -> None:
            super().__init__()
            self.upload_thread_ids: list[int] = []

        def upload(
            self,
            meta,
            selection,
            *,
            on_progress,
            cancel_event,
            resume=None,
            expected_account="",
        ):
            self.upload_thread_ids.append(threading.get_ident())
            on_progress(UploadProgress(phase="upload", percent=100.0))
            return UploadResult("BV1THREAD", 42, True)

    service = ThreadedService()
    queue = UploadQueueManager()
    page = _page(qtbot, service=service, queue=queue)
    _fill_valid(page, tmp_path)
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )
    gui_thread_id = threading.get_ident()

    with qtbot.waitSignal(queue.task_completed, timeout=3000):
        task_id = page.submit_current()

    assert task_id is not None
    qtbot.waitUntil(lambda: queue.task(task_id).worker is None, timeout=3000)
    assert queue.task(task_id).effective_state is UploadTaskState.COMPLETED
    assert service.upload_thread_ids
    assert service.upload_thread_ids[0] != gui_thread_id
    assert page.shutdown()


def test_shutdown_waits_helpers_and_is_idempotent_after_completion(qtbot) -> None:
    queue = FakeQueue()
    factory = WorkerFactory(DeferredWorker)
    page = _page(qtbot, queue=queue, factory=factory)
    page.test_login()
    worker = factory.workers[0]

    assert not page.shutdown()
    assert queue.shutdown_calls == [0]
    assert len(worker.wait_calls) == 1
    worker.complete()
    assert page.shutdown()
    assert queue.shutdown_calls == [0, 0]
    assert page.shutdown()
    assert queue.shutdown_calls == [0, 0]


# --------------------------------------------------------------------- 草稿


def _draft_page(qtbot, tmp_path, **kwargs) -> tuple[BiliUploadPage, BiliDraftStore]:
    store = kwargs.pop("draft_store", None) or BiliDraftStore(
        tmp_path / "state" / "bili_drafts.json"
    )
    return _page(qtbot, draft_store=store, **kwargs), store


def _draft_rows(page: BiliUploadPage) -> list[UploadTask]:
    return [task for task in page.queue.tasks() if task.is_draft]


def test_page_exposes_a_save_draft_button(qtbot, tmp_path) -> None:
    page, _store = _draft_page(qtbot, tmp_path)

    assert page.save_draft_button.objectName() == "biliSaveDraftButton"
    assert page.save_draft_button.text() == "保存草稿"
    assert "biliSaveDraftButton" in {
        widget.objectName()
        for widget in page.findChildren(QWidget)
        if widget.objectName()
    }


def test_saving_an_untouched_form_writes_nothing(qtbot, tmp_path) -> None:
    page, store = _draft_page(qtbot, tmp_path)

    assert page.save_draft() is None

    assert page.submit_status_label.text() == "草稿为空，未保存。"
    assert store.load() == ()
    assert _draft_rows(page) == []


def test_an_incomplete_draft_is_saved_without_validation(qtbot, tmp_path) -> None:
    page, store = _draft_page(qtbot, tmp_path)
    # 没有视频、没有标签：这份稿件根本过不了校验，但草稿就是给它准备的。
    page.archive_form.title_edit.setText("写了一半的标题")
    page.archive_form.description_edit.setPlainText("简介\n\n还没写完")

    task_id = page.save_draft()

    assert task_id is not None
    saved = store.load()
    assert len(saved) == 1
    assert saved[0].meta.title == "写了一半的标题"
    assert saved[0].meta.desc == "简介\n\n还没写完"
    assert saved[0].selection.video_path == ""
    task = page.queue.task(task_id)
    assert task.effective_state is UploadTaskState.DRAFT
    assert task_id in page._task_rows
    assert "已保存草稿" in page.submit_status_label.text()


def test_draft_survives_a_new_page_over_the_same_store(qtbot, tmp_path) -> None:
    page, store = _draft_page(qtbot, tmp_path)
    _fill_valid(page, tmp_path)
    page.archive_form.cover_path_edit.setText(str(tmp_path / "cover.png"))
    page.save_draft()
    original = store.load()

    revived, _same_store = _draft_page(qtbot, tmp_path, draft_store=BiliDraftStore(store.path))

    drafts = _draft_rows(revived)
    assert len(drafts) == 1
    assert drafts[0].draft_id == original[0].draft_id
    assert drafts[0].meta == original[0].meta
    assert drafts[0].selection == original[0].selection
    assert drafts[0].task_id in revived._task_rows
    assert "草稿 1" in revived.queue_summary_label.text()


def test_resaving_an_edited_draft_overwrites_it(qtbot, tmp_path, monkeypatch) -> None:
    page, store = _draft_page(qtbot, tmp_path)
    _fill_valid(page, tmp_path)
    first = page.save_draft()
    draft_id = page.queue.task(first).draft_id
    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: True)
    page.archive_form.title_edit.setText("")

    page._handle_task_action(first, "edit_draft")
    assert page.archive_form.title_edit.text() == "测试标题"
    assert page.session.current is not None
    assert page.session.current.draft_id == draft_id

    page.archive_form.title_edit.setText("改过的标题")
    second = page.save_draft()

    assert second == first
    saved = store.load()
    assert len(saved) == 1
    assert saved[0].draft_id == draft_id
    assert saved[0].meta.title == "改过的标题"


def test_declining_the_load_prompt_leaves_the_form_alone(
    qtbot, tmp_path, monkeypatch
) -> None:
    page, _store = _draft_page(qtbot, tmp_path)
    _fill_valid(page, tmp_path)
    page.save_draft()
    # 存过之后表单就绑在这份草稿上，再点「保存草稿」是覆盖它而不是另堆一份。
    assert page.session.current is not None
    bound = page.session.current.draft_id
    assert bound
    other = page.queue.add_draft(_meta(title="另一份草稿"), UploadSelection(""))
    page.archive_form.title_edit.setText("正在写的另一个稿件")
    prompt: list[str] = []

    def decline(_title, content, *_args, **_kwargs):
        prompt.append(content)
        return False

    monkeypatch.setattr(page_module, "ask", decline)

    page._handle_task_action(other, "edit_draft")

    assert page.archive_form.title_edit.text() == "正在写的另一个稿件"
    assert prompt == ["载入草稿会添加到列表中，确定继续？"]
    # 被拒绝的载入既不该改写表单，也不该把编辑指向挪到那份草稿上。
    assert page.session.current is not None
    assert page.session.current.draft_id == bound


def test_publishing_a_draft_requires_the_second_confirmation(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page, store = _draft_page(qtbot, tmp_path, queue=queue)
    _fill_valid(page, tmp_path)
    task_id = page.save_draft()
    dialogs: list[object] = []
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda dialog, *_args: (
            dialogs.append(dialog),
            QDialog.DialogCode.Rejected,
        )[1],
    )

    page._handle_task_action(task_id, "publish_draft")

    assert isinstance(dialogs[-1], BiliDraftPublishConfirmDialog)
    assert dialogs[-1].objectName() == "biliDraftPublishConfirmDialog"
    assert queue.promoted == []
    assert page.queue.task(task_id).effective_state is UploadTaskState.DRAFT
    assert len(store.load()) == 1
    assert "已取消发布" in page.submit_status_label.text()


def test_confirming_publication_queues_the_draft_and_drops_the_file(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    service = FakeService()
    page, store = _draft_page(qtbot, tmp_path, queue=queue, service=service)
    _fill_valid(page, tmp_path)
    task_id = page.save_draft()
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    page._handle_task_action(task_id, "publish_draft")

    assert queue.promoted == [(task_id, service)]
    task = page.queue.task(task_id)
    assert task.is_draft is False
    assert task.effective_state is UploadTaskState.QUEUED
    # 已发布的草稿不再是草稿，文件里也不该再留着它。
    assert store.load() == ()
    assert page.session.current is not None
    assert page.session.current.draft_id is None
    assert "已确认发布" in page.submit_status_label.text()


def test_an_incomplete_draft_is_never_offered_for_confirmation(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page, store = _draft_page(qtbot, tmp_path, queue=queue)
    page.archive_form.title_edit.setText("缺视频缺标签")
    task_id = page.save_draft()
    calls: list[object] = []
    monkeypatch.setattr(page_module, "exec_modal", lambda *args: calls.append(args))

    page._handle_task_action(task_id, "publish_draft")

    assert calls == []
    assert queue.promoted == []
    assert page.queue.task(task_id).effective_state is UploadTaskState.DRAFT
    assert len(store.load()) == 1
    status = page.submit_status_label.text()
    assert "草稿信息未通过校验" in status
    assert "至少需要一个标签。" in status


def test_removing_a_draft_asks_first_and_rewrites_the_file(
    qtbot, tmp_path, monkeypatch
) -> None:
    page, store = _draft_page(qtbot, tmp_path)
    _fill_valid(page, tmp_path)
    task_id = page.save_draft()

    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: False)
    page._handle_task_action(task_id, "remove")
    assert page.queue.task(task_id) is not None
    assert len(store.load()) == 1

    monkeypatch.setattr(page_module, "ask", lambda *_args, **_kwargs: True)
    page._handle_task_action(task_id, "remove")
    assert page.queue.task(task_id) is None
    assert store.load() == ()
    assert task_id not in page._task_rows
    assert page.submit_status_label.text() == "已删除草稿。"


def test_clearing_finished_tasks_keeps_the_draft_row(qtbot, tmp_path) -> None:
    queue = FakeQueue()
    page, store = _draft_page(qtbot, tmp_path, queue=queue)
    _fill_valid(page, tmp_path)
    draft_task_id = page.save_draft()
    queue.add(
        UploadTask(
            "finished",
            _meta(),
            UploadSelection(video_path="done.mp4"),
            object(),
            final_state=UploadTaskState.COMPLETED,
        )
    )

    page.clear_finished()

    assert page.queue.task(draft_task_id) is not None
    assert page.queue.task("finished") is None
    assert len(store.load()) == 1


def test_a_draft_does_not_block_submitting_the_same_archive(
    qtbot, tmp_path, monkeypatch
) -> None:
    queue = FakeQueue()
    page, _store = _draft_page(qtbot, tmp_path, queue=queue)
    _fill_valid(page, tmp_path)
    page.save_draft()
    monkeypatch.setattr(
        page_module,
        "exec_modal",
        lambda *_args: QDialog.DialogCode.Accepted,
    )

    page.submit_current()

    assert len(queue.submissions) == 1
    assert "已加入投稿队列。" == page.submit_status_label.text()


def test_saving_a_draft_never_touches_the_settings_payload(qtbot, tmp_path) -> None:
    page, _store = _draft_page(qtbot, tmp_path)
    _fill_valid(page, tmp_path)
    page.archive_form.title_edit.setText("不应保存的草稿")
    page.save_draft()

    settings = page.serialize_settings()

    assert "title" not in settings
    assert "video_path" not in settings
    assert "drafts" not in settings


def test_a_failed_draft_write_tells_the_user_not_to_close(qtbot, tmp_path, monkeypatch) -> None:
    """B-08：写盘失败过去完全静默，界面照常说「已保存」。"""
    page, store = _draft_page(qtbot, tmp_path)
    page.archive_form.title_edit.setText("只在表单里的标题")
    monkeypatch.setattr(
        "subforge_app.bili_drafts.os.replace",
        lambda *_args: (_ for _ in ()).throw(OSError("只读目标")),
    )

    task_id = page.save_draft()

    assert task_id is not None, "队列里的草稿行仍然要留着，内容还在表单中"
    assert page.submit_status_label.text() == (
        "草稿保存失败（目标文件不可写），内容仍在表单中，请勿关闭程序。"
    )
    assert store.load() == ()


def test_a_corrupt_draft_file_is_reported_with_its_backup_path(qtbot, tmp_path) -> None:
    """B-04：损坏的草稿文件被挪走，用户要被告知备份在哪。"""
    path = tmp_path / "state" / "bili_drafts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 1, "drafts": [{"draft_i', encoding="utf-8")

    page, _store = _draft_page(qtbot, tmp_path, draft_store=BiliDraftStore(path))

    status = page.submit_status_label.text()
    assert "草稿文件已损坏" in status
    assert "bili_drafts.corrupt-" in status
    assert _draft_rows(page) == []


def test_cancel_shutdown_revives_the_page_queue(qtbot, tmp_path) -> None:
    """B-05：关闭被拒后页面要把真实队列放回可用状态。"""
    queue = UploadQueueManager()
    # 必须给 tmp 目录下的 store：默认 store 会写进仓库真实的 state/ 目录。
    page = _page(
        qtbot,
        queue=queue,
        draft_store=BiliDraftStore(tmp_path / "state" / "bili_drafts.json"),
    )
    factory = WorkerFactory(DeferredWorker)
    page._function_worker_factory = factory
    page.test_login()  # 造一个还在跑的辅助 worker，让 shutdown() 返回 False

    assert page.shutdown() is False
    assert queue.shutting_down is True

    page.cancel_shutdown()

    assert queue.shutting_down is False
    page.archive_form.title_edit.setText("关闭被拒之后写的草稿")
    assert page.save_draft() is not None, "队列重新接受草稿与投稿"
    factory.workers[0].complete()


def test_cancel_shutdown_also_undoes_a_shutdown_that_succeeded(qtbot, tmp_path) -> None:
    """closeEvent 里别的页面 shutdown 失败时，本页即使已经停干净也要能复活。

    这一页 shutdown() 返回 True（`_shutdown_complete` 置位），但整次关闭最终被
    另一页拒绝。旧实现的 cancel_shutdown() 因为提前的状态检查直接空操作返回，
    页面此后永远不接草稿与投稿。
    """
    queue = UploadQueueManager()
    page = _page(
        qtbot,
        queue=queue,
        draft_store=BiliDraftStore(tmp_path / "state" / "bili_drafts.json"),
    )

    assert page.shutdown() is True
    assert page._shutdown_complete is True
    assert queue.shutting_down is True

    page.cancel_shutdown()

    assert page._shutdown_complete is False
    assert queue.shutting_down is False
    page.archive_form.title_edit.setText("整窗关闭被拒之后写的草稿")
    assert page.save_draft() is not None, "队列重新接受草稿与投稿"


@pytest.mark.serial
def test_long_submission_choices_and_recommendations_fit_the_page(qtbot) -> None:
    page = _page(qtbot)
    page._launch_media_discovery = lambda *_args: None
    page._recommendations.check_automatic = lambda *, delay_ms: None
    page._recommendations._auto_timer.stop()

    long_title = "UnbrokenArchiveTitle" * 90
    long_group_name = "LongTagGroupWithoutBreaks" * 45
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/long-title",
            title=long_title,
            description="来源简介",
            source_url="https://example.test/long-title",
            origin="online",
        )
    )
    page.set_tag_groups(({"name": long_group_name, "tags": ["组标签"]},))
    form = page.archive_form
    tags = tuple(f"标签{index} EnglishTag{index}" for index in range(12))
    group = TagGroup(long_group_name, (tags[0], tags[1]))
    form.set_tag_recommendations((group,), tags)
    form.set_tag_recommendation_state("success")
    form.tag_recommendation_apply_button.click()
    assert form.archive_meta().tags == tags

    assert page.templates_form.tag_group_selector.itemText(0) == long_group_name
    assert form.tag_group_combo.itemText(0) == long_group_name
    archive_index = page.archive_selector.findData(page.session.current_record_id)
    assert long_title in page.archive_selector.itemText(archive_index)

    controls = (
        form.video_browse_button,
        form.cover_browse_button,
        form.cover_clear_button,
        form.category_recommendation_apply_button,
        form.tag_recommendation_apply_button,
        form.tag_group_apply_button,
        page.source_form.title_copy_button,
        page.source_form.url_copy_button,
        page.source_form.translated_title_copy_button,
        page.source_form.uploader_copy_button,
        page.source_form.description_copy_button,
    )
    # 模板与标签组归设置页：单独显示它，在设置栏的窄宽度下检查不溢出。
    templates = page.take_templates_form()
    qtbot.addWidget(templates)
    template_controls = (
        templates.copy_all_preview_button,
        *(
            child
            for child in templates.findChildren(QWidget)
            if child.objectName().startswith(
                (
                    "videoSubmissionTemplateVariable_",
                    "videoSubmissionTagGroupVariable_",
                )
            )
        ),
    )
    templates.resize(360, 1200)
    templates.show()
    QApplication.processEvents()
    for button in template_controls:
        assert button.isVisible()
        right = button.mapTo(templates, QPoint(button.width(), 0)).x()
        assert 0 <= right <= templates.width()
    templates.hide()

    def assert_fit(width: int) -> None:
        page.resize(width, 800)
        page.show()
        QApplication.processEvents()
        # 左侧稿件窗格占去约 260 px，投稿队列要在更宽的页面里才与稿件并排。
        assert page.is_queue_side_by_side() is (width >= 1300)
        assert page.view_navigation.isHidden() is (width >= 1300)
        for flow, label in (
            (form.recommended_tag_group_flow, form.tag_group_recommendation_label),
            (form.recommended_tag_flow, form.tag_recommendation_label),
        ):
            buttons = flow.buttons()
            if buttons:
                last_bottom = max(
                    button.y() + button.height() for button in buttons
                )
                assert abs(flow.height() - last_bottom) <= 1
            else:
                assert flow.height() <= label.fontMetrics().height() + 1
        tag_area = form.findChild(QWidget, "biliTagRecommendationArea")
        assert tag_area is not None
        assert abs(tag_area.height() - tag_area.heightForWidth(tag_area.width())) <= 1
        content = page.scroll_area.widget()
        viewport = page.scroll_area.viewport()
        assert content.width() <= viewport.width()
        assert content.pos().x() == 0
        assert page.scroll_area.horizontalScrollBar().maximum() == 0
        for button in controls:
            if button.isVisible():
                right = button.mapTo(content, QPoint(button.width(), 0)).x()
                assert 0 <= right <= content.width()

    assert page.source_form.title_edit.text() == long_title
    assert_fit(1300)
    assert form.archive_meta().tags == tags
    assert_fit(760)
    form.tags_edit.clear()
    assert form.archive_meta().tags == ()
    assert_fit(1000)
    assert_fit(1300)
    long_tag = "UnbrokenTagWithoutSpaces" * 50
    form.tags_edit.setText(long_tag)
    assert long_tag in form.validation_label.text()
    assert form.archive_meta().tags == (long_tag,)
    assert_fit(760)
    assert_fit(1300)


@pytest.mark.serial
def test_submission_columns_keep_live_controls_and_focus_across_width_changes(
    qtbot, tmp_path
) -> None:
    page = _page(qtbot)
    page._launch_media_discovery = lambda *_args: None
    page._recommendations.check_automatic = lambda *, delay_ms: None
    page._recommendations._auto_timer.stop()
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/layout",
            title="Layout source title",
            description="Synthetic source description",
            source_url="https://example.test/layout",
            origin="online",
        )
    )
    page.source_form.title_edit.setText("Edited source title")
    page.archive_form.title_edit.setText("Edited submission title")
    page.archive_form.tags_edit.setText("layout tag, saved tag")
    page.archive_form.video_path_edit.setText(str(tmp_path / "pending.mp4"))
    page.templates_form.apply_settings(
        {
            "title_template": "${title}",
            "description_template": "${desc}",
            "tag_groups": ({"name": "Layout group", "tags": ["saved tag"]},),
        }
    )

    source_form = page.source_form
    archive_form = page.archive_form
    templates_form = page.templates_form
    title_edit = archive_form.title_edit
    subtitle_list = archive_form.subtitle_list
    source_title_edit = source_form.title_edit
    selector = page.archive_selector
    record_id = page.session.current_record_id

    page.resize(1300, 760)
    page.show()
    QApplication.processEvents()
    # 宽时稿件内容与投稿队列并排，页头不显示切换。
    assert page.is_queue_side_by_side()
    assert page.view_navigation.isHidden()
    assert page.content_pane.isVisible() and page.queue_card.isVisible()
    assert 300 <= page.queue_card.width() <= 560
    assert (page.content_pane.mapTo(page, QPoint(page.content_pane.width(), 0)).x()
            < page.queue_card.mapTo(page, QPoint(0, 0)).x())
    assert not page.scroll_area.widget().isAncestorOf(page.queue_card)
    assert not page.isAncestorOf(templates_form) or templates_form.isHidden()
    assert page.scroll_area.horizontalScrollBar().maximum() == 0
    # 左侧稿件列表不随内容滚动。
    selector_y = page.record_list.mapTo(page, QPoint(0, 0)).y()
    scroll_bar = page.scroll_area.verticalScrollBar()
    scroll_bar.setValue(scroll_bar.maximum())
    QApplication.processEvents()
    assert page.record_list.mapTo(page, QPoint(0, 0)).y() == selector_y
    scroll_bar.setValue(0)

    page.resize(760, 760)
    QApplication.processEvents()
    # 窄时页头切换只显示其中一个，默认留在稿件。
    assert not page.is_queue_side_by_side()
    assert page.view_navigation.isVisible()
    assert page.content_pane.isVisible() and not page.queue_card.isVisible()
    page.show_view("queue")
    QApplication.processEvents()
    assert page.queue_card.isVisible() and not page.content_pane.isVisible()
    page.show_view("edit")
    QApplication.processEvents()
    assert page.content_pane.isVisible() and not page.queue_card.isVisible()
    assert page.scroll_area.horizontalScrollBar().maximum() == 0
    assert page.source_form is source_form
    assert page.archive_form is archive_form
    assert page.templates_form is templates_form
    assert archive_form.title_edit is title_edit
    assert archive_form.subtitle_list is subtitle_list
    assert source_form.title_edit is source_title_edit
    assert page.archive_selector is selector
    assert page.session.current_record_id == record_id
    assert selector.currentData() == record_id
    assert source_title_edit.text() == "Edited source title"
    assert title_edit.text() == "Edited submission title"
    assert archive_form.tags_edit.text() == "layout tag, saved tag"
    assert templates_form.title_template_edit.text() == "${title}"
    assert templates_form.tag_group_name_edit.text() == "Layout group"

    archive_form.video_path_edit.clear()
    archive_form._refresh_validation()
    target = archive_form.video_path_edit
    assert archive_form.validation_targets()[0] is target
    page._focus_next_validation_issue()
    QApplication.processEvents()
    target_position = target.mapTo(page.scroll_area.viewport(), QPoint(0, 0))
    assert target.hasFocus()
    assert 0 <= target_position.y()
    assert target_position.y() + target.height() <= page.scroll_area.viewport().height()


def test_template_settings_button_requests_the_settings_tab(qtbot) -> None:
    page = _page(qtbot)
    # 模板与标签组不在本页布局里，「稿件信息」标题旁只留跳转按钮。
    assert page.templates_form.isHidden()
    assert not page.scroll_area.widget().isAncestorOf(page.templates_form)
    assert page.archive_card.isAncestorOf(page.template_settings_button)
    requests: list[bool] = []
    page.template_settings_requested.connect(lambda: requests.append(True))
    page.template_settings_button.click()
    assert requests == [True]

    form = page.take_templates_form()
    qtbot.addWidget(form)
    assert form is page.templates_form
    assert form.parentWidget() is None
