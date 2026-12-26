"""Lifecycle contracts for Bilibili recommendation requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from PyQt5.QtCore import QObject
from PyQt5.QtCore import pyqtSignal as Signal

from core.bili_recommendations import (
    CategoryRecommendation,
    TagRecommendation,
    VideoSubmissionRecommendation,
)
from core.llm.types import APIConfig
from gui.bili_recommendation_controller import BiliRecommendationController
from gui.components.bili_archive_form import BiliArchiveForm
from media_sink.models import MAX_TAG_COUNT
from subforge_app.tag_groups import TagGroup


class _Form(QObject):
    recommendation_content_changed = Signal()
    category_catalog_changed = Signal()
    tag_groups_changed = Signal()
    category_recommendation_requested = Signal()
    tag_recommendation_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.text = ("原始标题", "原始简介")
        self.category_states: list[tuple[str, bool]] = []
        self.tag_states: list[tuple[str, bool]] = []
        self.category_suggestions: list[tuple[int | None, str]] = []
        self.tag_suggestions: list[tuple[tuple[TagGroup, ...], tuple[str, ...]]] = []
        self.clear_calls = 0
        self.category_tid: int | None = None
        self.category_name = ""
        self.category_state = "idle"
        self.category_manually_edited = False
        self.tag_groups: tuple[TagGroup, ...] = ()
        self.tags: tuple[str, ...] = ()
        self.tag_state = "idle"
        self.tags_manually_edited = False

    def recommendation_text(self) -> tuple[str, str]:
        return self.text

    def recommendation_categories(self) -> tuple[tuple[int, str], ...]:
        return ((12, "知识 / 野生技能协会"),)

    def recommendation_tag_groups(self) -> tuple[TagGroup, ...]:
        return (TagGroup("常用", ("游戏",)),)

    def set_category_recommendation_state(self, state: str, *, busy: bool) -> None:
        self.category_states.append((state, busy))
        self.category_state = state

    def set_tag_recommendation_state(self, state: str, *, busy: bool) -> None:
        self.tag_states.append((state, busy))
        self.tag_state = state

    def set_category_recommendation(self, tid: int | None, name: str = "") -> None:
        self.category_suggestions.append((tid, name))
        self.category_tid = tid
        self.category_name = name

    def set_tag_recommendations(
        self, groups: tuple[TagGroup, ...], tags: tuple[str, ...]
    ) -> None:
        self.tag_suggestions.append((groups, tags))
        self.tag_groups = groups
        self.tags = tags

    def clear_recommendations(self) -> None:
        self.clear_calls += 1
        self.category_tid = None
        self.category_name = ""
        self.category_state = "idle"
        self.category_manually_edited = False
        self.tag_groups = ()
        self.tags = ()
        self.tag_state = "idle"
        self.tags_manually_edited = False

    def recommendation_snapshot(self) -> dict[str, object]:
        return {
            "category_tid": self.category_tid,
            "category_name": self.category_name,
            "category_state": self.category_state,
            "category_manually_edited": self.category_manually_edited,
            "tag_groups": self.tag_groups,
            "tags": self.tags,
            "tag_state": self.tag_state,
            "tags_manually_edited": self.tags_manually_edited,
        }

    def restore_recommendation_snapshot(self, snapshot: dict[str, object]) -> None:
        self.category_tid = snapshot["category_tid"]  # type: ignore[assignment]
        self.category_name = str(snapshot["category_name"])
        self.category_state = str(snapshot["category_state"])
        self.category_manually_edited = bool(
            snapshot["category_manually_edited"]
        )
        self.tag_groups = tuple(snapshot["tag_groups"])  # type: ignore[arg-type]
        self.tags = tuple(snapshot["tags"])  # type: ignore[arg-type]
        self.tag_state = str(snapshot["tag_state"])
        self.tags_manually_edited = bool(snapshot["tags_manually_edited"])


@dataclass
class _DeferredWorker:
    operation: Callable[[], object]
    completed: Callable[[object], None]
    failed: Callable[[object], None]
    released: Callable[[], None]


class _DeferredWorkers:
    def __init__(self) -> None:
        self.workers: list[_DeferredWorker] = []

    def __call__(self, operation, completed, failed, released) -> object:
        self.workers.append(_DeferredWorker(operation, completed, failed, released))
        return object()


def _controller(qtbot) -> tuple[BiliRecommendationController, _Form, _DeferredWorkers]:
    form = _Form()
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test-model"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
    )
    # These tests drive requests explicitly; suppress unrelated timer callbacks.
    controller.set_automatic_enabled(category=False, tags=False)
    return controller, form, workers


@pytest.mark.parametrize("kind", ["category", "tags"])
@pytest.mark.parametrize("empty", [False, True])
def test_completed_result_is_snapshot_while_worker_awaits_release(
    qtbot, kind, empty
) -> None:
    controller, _form, workers = _controller(qtbot)
    assert controller.request(kind, manual=True)
    worker = workers.workers[0]
    result = (
        CategoryRecommendation(None if empty else 12)
        if kind == "category"
        else TagRecommendation((), () if empty else ("finished",))
    )

    worker.completed(result)
    snapshot = controller.snapshot_context()

    expected_state = "empty" if empty else "success"
    assert snapshot["states"][kind] == expected_state
    assert snapshot["signatures"][kind] is not None
    if kind == "category":
        assert snapshot["form"]["category_tid"] == (None if empty else 12)
        assert snapshot["form"]["category_state"] == expected_state
    else:
        assert snapshot["form"]["tags"] == (() if empty else ("finished",))
        assert snapshot["form"]["tag_state"] == expected_state

    worker.released()


def test_combined_manual_button_uses_one_title_free_request(qtbot, monkeypatch) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("原标题")
    form.description_edit.setPlainText("原简介")
    form.set_tag_groups((TagGroup("常用", ("标签甲",)),))
    form.set_combined_recommendation_mode(True)
    workers = _DeferredWorkers()
    calls: list[dict[str, object]] = []
    tid = next(
        candidate_tid
        for candidate_tid, _name in form.recommendation_categories()
        if candidate_tid != form.archive_meta().tid
    )

    def recommend(_config, **kwargs):
        calls.append(kwargs)
        return VideoSubmissionRecommendation("", tid, (0,), ("单标签",))

    monkeypatch.setattr(
        "gui.bili_recommendation_controller.recommend_video_submission", recommend
    )
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
        combined_requests=True,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    controller._auto_timer.stop()

    form.category_recommendation_button.click()

    assert len(workers.workers) == 1
    result = workers.workers[0].operation()
    assert len(calls) == 1
    assert calls[0]["include_title"] is False
    assert calls[0]["include_category"] is True
    assert calls[0]["include_tags"] is True
    assert calls[0]["source_lang"] == calls[0]["target_lang"] == ""
    assert calls[0]["title"] == "原标题"
    workers.workers[0].completed(result)
    workers.workers[0].released()

    assert form.title_edit.text() == "原标题"
    assert form.candidate_snapshot().category_tid == tid
    assert form.candidate_snapshot().tags == ("单标签",)


def test_combined_automatic_request_freezes_inputs_knowledge_and_compact_setting(
    qtbot, monkeypatch
) -> None:
    @dataclass
    class _Term:
        source: str
        target: str
        enable: bool = True

    class _TermManager:
        def __init__(self, source: str) -> None:
            self._items = [_Term(source, "译名")]

        @property
        def items(self):
            return self._items

    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("发起时标题")
    form.description_edit.setPlainText("发起时简介")
    form.set_tag_groups((TagGroup("常用", ("初始标签",)),))
    form.set_combined_recommendation_mode(True)
    qtbot.keyClicks(form.tag_candidate_edit, "manual-candidate")
    workers = _DeferredWorkers()
    glossary = _TermManager("旧术语")
    proper_nouns = _TermManager("旧专名")
    options = {
        "glossary": glossary,
        "proper_noun_manager": proper_nouns,
        "glossary_mode": "prompt_only",
        "prompt_force_all": True,
        "prompt_similarity": 0.71,
        "prompt_min_matching_chars": 3,
        "proper_noun_prompt_force_all": False,
        "proper_noun_prompt_similarity": 0.82,
        "proper_noun_prompt_min_matching_chars": 4,
    }
    compact = {"enabled": True}
    calls: list[dict[str, object]] = []
    tid = next(
        candidate_tid
        for candidate_tid, _name in form.recommendation_categories()
        if candidate_tid != form.archive_meta().tid
    )

    def recommend(_config, **kwargs):
        calls.append(kwargs)
        return VideoSubmissionRecommendation("", tid, (), ())

    monkeypatch.setattr(
        "gui.bili_recommendation_controller.recommend_video_submission", recommend
    )
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
        combined_requests=True,
        compact_prompt_provider=lambda: compact["enabled"],
        knowledge_options_provider=lambda: options,
    )
    controller.set_automatic_enabled(category=True, tags=True)
    controller._auto_timer.stop()

    assert controller.request_combined()
    assert len(workers.workers) == 1
    options["glossary_mode"] = "replace_only"
    glossary.items[0].source = "新术语"
    proper_nouns.items[0].source = "新专名"
    compact["enabled"] = False
    form.title_edit.setText("之后标题")
    form.description_edit.setPlainText("之后简介")
    form.set_tag_groups((TagGroup("后来组", ("后来标签",)),))

    result = workers.workers[0].operation()

    assert len(calls) == 1
    assert calls[0]["title"] == "发起时标题"
    assert calls[0]["description"] == "发起时简介"
    assert calls[0]["include_category"] is True
    assert calls[0]["include_tags"] is False
    assert calls[0]["compact_prompt"] is True
    assert calls[0]["glossary_mode"] == "prompt_only"
    assert calls[0]["glossary"].items[0].source == "旧术语"
    assert calls[0]["proper_noun_manager"].items[0].source == "旧专名"
    assert calls[0]["prompt_force_all"] is True
    assert calls[0]["prompt_similarity"] == 0.71
    assert calls[0]["prompt_min_matching_chars"] == 3
    assert calls[0]["proper_noun_prompt_force_all"] is False
    assert calls[0]["proper_noun_prompt_similarity"] == 0.82
    assert calls[0]["proper_noun_prompt_min_matching_chars"] == 4

    workers.workers[0].completed(result)
    workers.workers[0].released()
    candidates = form.candidate_snapshot()
    assert form.title_edit.text() == "之后标题"
    assert candidates.category_tid == tid
    assert candidates.tags == ("manual-candidate",)
    assert candidates.tags_manually_edited is True


def test_combined_context_switch_cancels_one_worker_and_releases_both_busy_gates(
    qtbot,
) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    form.set_combined_recommendation_mode(True)
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
        combined_requests=True,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    controller._auto_timer.stop()

    form.category_recommendation_button.click()
    assert len(workers.workers) == 1
    category_state = controller._states["category"]
    tag_state = controller._states["tags"]
    cancel_event = category_state.cancel_event
    assert cancel_event is not None and tag_state.cancel_event is cancel_event
    assert category_state.active_request_id == tag_state.active_request_id
    controller.reset_context()
    assert cancel_event.is_set()
    assert not controller.request_combined(manual=True)
    workers.workers[0].completed(
        VideoSubmissionRecommendation("", 12, (0,), ("迟到标签",))
    )
    assert form.candidate_snapshot().category_tid is None
    assert form.candidate_snapshot().tags == ()
    workers.workers[0].released()

    assert category_state.active_request_id == 0
    assert tag_state.active_request_id == 0
    assert form.category_recommendation_button.isEnabled()


def test_combined_failure_notifies_once_and_releases_shared_busy_gate(qtbot) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件")
    form.set_combined_recommendation_mode(True)
    workers = _DeferredWorkers()
    errors: list[str] = []
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=errors.append,
        combined_requests=True,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    controller._auto_timer.stop()

    form.category_recommendation_button.click()
    assert len(workers.workers) == 1
    assert not form.category_recommendation_button.isEnabled()
    workers.workers[0].failed(RuntimeError("offline"))

    assert errors == ["分区和标签推荐失败"]
    workers.workers[0].released()
    assert controller._states["category"].active_request_id == 0
    assert controller._states["tags"].active_request_id == 0
    assert form.category_recommendation_button.isEnabled()


def test_reset_preserves_last_finished_tags_while_refresh_worker_retires(qtbot) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    controller._auto_timer.stop()
    form.set_tag_recommendations((), ("old-tag",))
    controller.adopt_completed_results(category=False, tags=True)

    assert controller.request("tags", manual=True)
    worker = workers.workers[0]
    state = controller._states["tags"]
    cancel_event = state.cancel_event
    assert state.status == "requesting"
    assert state.previous_status == "success"
    assert cancel_event is not None

    controller.reset_context(preserve_tags=True)

    assert cancel_event.is_set()
    assert form.candidate_snapshot().tags == ("old-tag",)
    assert form.candidate_snapshot().tag_state == "success"
    assert state.active_request_id != 0
    worker.completed(TagRecommendation((), ("new-tag",)))
    assert form.candidate_snapshot().tags == ("old-tag",)
    worker.released()

    snapshot = controller.snapshot_context()
    assert state.active_request_id == 0
    assert state.status == "success"
    assert snapshot["states"]["tags"] == "success"
    assert snapshot["form"]["tags"] == ("old-tag",)
    assert snapshot["form"]["tag_state"] == "success"


@pytest.mark.parametrize("kind", ["category", "tags"])
@pytest.mark.parametrize("late_result", ["completed", "failed"])
def test_cancel_pending_request_stays_cancelled_until_manual_refresh(
    qtbot, kind, late_result
) -> None:
    controller, form, workers = _controller(qtbot)
    states = form.category_states if kind == "category" else form.tag_states
    controller.set_automatic_enabled(
        category=kind == "category", tags=kind == "tags"
    )
    controller._auto_timer.stop()

    assert controller.request(kind)
    worker = workers.workers[0]
    cancel_event = controller._states[kind].cancel_event

    controller.cancel_pending_requests()

    assert cancel_event.is_set()
    assert states[-1] == ("cancelled", True)
    assert not controller.request(kind)
    assert not controller.request(kind, manual=True)
    assert len(workers.workers) == 1
    cancelled_snapshot = controller.snapshot_context()

    if late_result == "completed":
        result = (
            CategoryRecommendation(12)
            if kind == "category"
            else TagRecommendation((), ("迟到标签",))
        )
        worker.completed(result)
    else:
        worker.failed(RuntimeError("late recommendation failure"))
    worker.released()

    assert states[-1] == ("cancelled", False)
    controller.restore_context(cancelled_snapshot)
    controller._start_automatic_requests()
    form.text = ("取消后的新标题", "取消后的新简介")
    form.recommendation_content_changed.emit()
    assert len(workers.workers) == 1
    assert states[-1] == ("cancelled", False)
    if kind == "category":
        assert form.category_suggestions == []
    else:
        assert form.tag_suggestions == []

    assert controller.request(kind, manual=True)
    assert len(workers.workers) == 2
    manual_worker = workers.workers[-1]
    manual_worker.completed(
        CategoryRecommendation(12)
        if kind == "category"
        else TagRecommendation((), ("手动刷新标签",))
    )
    manual_worker.released()
    assert states[-1] == ("success", False)


def test_request_freezes_compact_prompt_setting_at_dispatch(qtbot, monkeypatch) -> None:
    form = _Form()
    workers = _DeferredWorkers()
    setting = {"enabled": True}
    captured: list[bool] = []
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _message: None,
        compact_prompt_provider=lambda: setting["enabled"],
    )

    def recommend(_config, **kwargs):
        captured.append(kwargs["compact_prompt"])
        return CategoryRecommendation(12)

    monkeypatch.setattr(
        "gui.bili_recommendation_controller.recommend_category", recommend
    )
    controller.set_automatic_enabled(category=False, tags=False)

    assert controller.request("category", manual=True)
    setting["enabled"] = False
    result = workers.workers[0].operation()

    assert captured == [True]
    workers.workers[0].completed(result)
    workers.workers[0].released()


@pytest.mark.parametrize("kind", ["category", "tags"])
def test_edit_keeps_inflight_recommendation_and_explicit_refresh_uses_current_inputs(qtbot, monkeypatch, kind) -> None:
    controller, form, workers = _controller(qtbot)
    states = form.category_states if kind == "category" else form.tag_states
    inputs = []

    def recommend(_config, **kwargs):
        inputs.append((kwargs["title"], kwargs["description"]))
        if kind == "category":
            return CategoryRecommendation(12)
        return TagRecommendation((), ("新标签",))

    monkeypatch.setattr("gui.bili_recommendation_controller.recommend_category", recommend)
    monkeypatch.setattr("gui.bili_recommendation_controller.recommend_tags", recommend)
    first_inputs = form.recommendation_text()

    assert controller.request(kind)
    cancel_event = controller._states[kind].cancel_event
    form.text = ("修改后的标题", "原始简介")
    form.recommendation_content_changed.emit()

    assert not cancel_event.is_set()
    assert states[-1] == ("requesting", True)
    assert not controller.request(kind, manual=True)
    assert len(workers.workers) == 1

    first_result = workers.workers[0].operation()
    assert inputs == [first_inputs]
    workers.workers[0].completed(first_result)
    assert states[-1][1] is True
    workers.workers[0].released()
    assert states[-1] == ("success", False)

    assert controller.request(kind, manual=True)
    assert states[-1] == ("requesting", True)
    assert len(workers.workers) == 2
    second_result = workers.workers[1].operation()
    assert inputs == [first_inputs, form.recommendation_text()]
    workers.workers[1].completed(second_result)
    workers.workers[1].released()
    assert states[-1] == ("success", False)


@pytest.mark.parametrize("change", ["edit", "reset", "cancel"])
def test_edit_keeps_inflight_result_but_reset_and_cancel_discard_it(qtbot, change) -> None:
    controller, form, workers = _controller(qtbot)
    assert controller.request("category")
    cancel_event = controller._states["category"].cancel_event

    if change == "edit":
        form.text = ("修改后的标题", "原始简介")
        form.recommendation_content_changed.emit()
        assert not cancel_event.is_set()
    elif change == "reset":
        controller.reset_context()
        assert cancel_event.is_set()
    else:
        controller.cancel_all()
        assert cancel_event.is_set()

    workers.workers[0].completed(CategoryRecommendation(12))
    workers.workers[0].released()

    assert len(workers.workers) == 1
    if change == "edit":
        assert form.category_suggestions == [
            (12, form.recommendation_categories()[0][1])
        ]
        assert form.category_states[-1] == ("success", False)
    else:
        assert form.category_suggestions == []
        assert form.category_states[-1][1] is False


@pytest.mark.parametrize("field", ["title", "description"])
def test_automatic_recommendations_can_be_refreshed_from_real_form(qtbot, monkeypatch, field) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("原始标题")
    workers = _DeferredWorkers()
    errors = []
    inputs = []

    def recommend(_config, **kwargs):
        inputs.append((kwargs["title"], kwargs["description"]))
        return CategoryRecommendation(None) if "candidates" in kwargs else TagRecommendation((), ("新标签",))

    monkeypatch.setattr("gui.bili_recommendation_controller.recommend_category", recommend)
    monkeypatch.setattr("gui.bili_recommendation_controller.recommend_tags", recommend)
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(base_url="https://api.example.test/v1", model="test"),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=errors.append,
    )
    initial_inputs = form.recommendation_text()
    controller._start_automatic_requests()
    assert len(workers.workers) == 2
    if field == "title":
        form.title_edit.setText("最新标题")
    else:
        form.description_edit.setPlainText("最新简介")
    buttons = (form.category_recommendation_button, form.tag_recommendation_button)
    for button in buttons:
        assert not button.isEnabled()
        button.click()
    assert len(workers.workers) == 2

    for worker in tuple(workers.workers):
        worker.completed(worker.operation())
        worker.released()
    assert inputs == [initial_inputs] * 2
    assert errors == []
    assert all(button.isEnabled() for button in buttons)

    for button in buttons:
        button.click()
        assert not button.isEnabled()
    assert len(workers.workers) == 4
    current_inputs = form.recommendation_text()
    for worker in workers.workers[2:]:
        worker.completed(worker.operation())
        worker.released()
    assert inputs == [initial_inputs] * 2 + [current_inputs] * 2
    assert errors == []
    assert all(button.isEnabled() for button in buttons)
    assert form._suggested_tags == ("新标签",)


def test_edit_keeps_previous_recommendations_visible_and_usable(qtbot) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("原始标题")
    group = TagGroup("推荐标签组", ("组标签甲", "组标签乙"))
    form.set_tag_groups((group,))
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    tid, category_name = next(
        (tid, name)
        for tid, name in form.recommendation_categories()
        if tid != form.archive_meta().tid
    )

    assert controller.request("category", manual=True)
    assert controller.request("tags", manual=True)
    workers.workers[0].completed(CategoryRecommendation(tid))
    workers.workers[1].completed(TagRecommendation((0,), ("单标签",)))
    workers.workers[0].released()
    workers.workers[1].released()

    form.title_edit.setText("Changed title")

    candidate = form.candidate_snapshot()
    assert candidate.category_state == "success"
    assert candidate.tag_state == "success"
    assert form.category_candidate_combo.currentText() == category_name
    markers = ("\u4fee\u6539\u524d", "\u5df2\u4fee\u6539", "\u8fc7\u671f")
    for label in (
        form.category_recommendation_label,
        form.tag_group_recommendation_label,
        form.tag_recommendation_label,
    ):
        assert not any(marker in label.text() for marker in markers)
    assert form.category_recommendation_apply_button.isEnabled()
    group_button = form.recommended_tag_group_flow.buttons()[0]
    tag_button = form.recommended_tag_flow.buttons()[0]
    assert group_button.text() == "推荐标签组"
    assert tag_button.text() == "单标签"
    assert group_button.isEnabled()
    assert tag_button.isEnabled()

    form.category_recommendation_apply_button.click()
    group_button.click()
    tag_button.click()

    assert form.archive_meta().tid == tid
    assert set(group.tags).issubset(form.archive_meta().tags)
    assert "单标签" in form.archive_meta().tags


def test_edited_draft_keeps_previous_result_during_unfinished_refresh(qtbot) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("原始标题")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    tid, _name = form.recommendation_categories()[0]
    assert controller.request("category", manual=True)
    workers.workers[0].completed(CategoryRecommendation(tid))
    workers.workers[0].released()

    assert controller.request("category", manual=True)
    form.title_edit.setText("修改后的标题")
    snapshot = controller.snapshot_context()

    assert snapshot["form"]["category_tid"] == tid
    assert snapshot["states"]["category"] == "success"
    controller.restore_context(snapshot)
    assert form.candidate_snapshot().category_tid == tid
    assert form.candidate_snapshot().category_state == "success"
    assert not any(
        marker in form.category_recommendation_label.text()
        for marker in ("\u4fee\u6539\u524d", "\u5df2\u4fee\u6539", "\u8fc7\u671f")
    )
    controller.cancel_all()


@pytest.mark.parametrize("empty", [False, True])
def test_finished_session_results_are_reused_but_manual_refresh_still_requests(qtbot, empty):
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    config = APIConfig(base_url="https://api.example.test/v1", model="test")
    controller = BiliRecommendationController(
        form, api_config_provider=lambda: config, launch_worker=workers,
        page_visible=lambda: True, notify_error=lambda _error: None,
    )
    controller.request("tags")
    workers.workers[-1].completed(TagRecommendation((), () if empty else ("标签 A",)))
    workers.workers[-1].released()
    snapshot = controller.snapshot_context()
    controller.reset_context()
    form.title_edit.setText("稿件 B")
    form.title_edit.setText("稿件 A")
    controller.restore_context(snapshot)
    controller.set_automatic_enabled(category=False, tags=True)
    controller._start_automatic_requests()
    assert len(workers.workers) == 1
    assert form._suggested_tags == (() if empty else ("标签 A",))
    assert controller.request("tags", manual=True)
    assert len(workers.workers) == 2
    workers.workers[-1].completed(TagRecommendation((), ("新标签",)))
    workers.workers[-1].released()
    expected_tags = form.candidate_snapshot().tags
    snapshot = controller.snapshot_context()
    config.reasoning_effort = "high"
    controller.restore_context(snapshot)
    controller._start_automatic_requests()
    assert len(workers.workers) == 2
    assert form.candidate_snapshot().tag_state in {"success", "empty"}
    assert form.candidate_snapshot().tags == expected_tags
    controller.cancel_all()


def test_context_revision_keeps_a_finished_candidate_after_restore(qtbot):
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    revision = {"value": 0}
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
        context_revision_provider=lambda: revision["value"],
    )
    controller.set_automatic_enabled(category=False, tags=False)
    assert controller.request("tags", manual=True)
    workers.workers[-1].completed(TagRecommendation((), ("缓存标签",)))
    workers.workers[-1].released()
    snapshot = controller.snapshot_context()

    revision["value"] += 1
    controller.restore_context(snapshot)

    candidate = form.candidate_snapshot()
    assert candidate.tags == ("缓存标签",)
    assert candidate.tag_state == "success"
    assert not any(
        marker in form.tag_recommendation_label.text()
        for marker in ("\u4fee\u6539\u524d", "\u5df2\u4fee\u6539", "\u8fc7\u671f")
    )
    controller.cancel_all()


def test_running_candidate_snapshot_does_not_restore_requesting_state(qtbot):
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    assert controller.request("tags", manual=True)

    snapshot = controller.snapshot_context()

    assert snapshot["states"]["tags"] == "idle"
    assert snapshot["signatures"]["tags"] is None
    assert snapshot["form"]["tag_state"] == "idle"
    controller.reset_context()
    controller.restore_context(snapshot)
    assert form.candidate_snapshot().tag_state == "idle"
    assert not form.candidate_snapshot().tags
    workers.workers[0].released()
    controller.cancel_all()


def test_late_recommendation_does_not_replace_a_manually_adjusted_candidate(qtbot):
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    assert controller.request("tags", manual=True)

    form.tag_candidate_edit.setText("手改标签")
    form._on_tag_candidate_edited("手改标签")
    assert form.candidate_snapshot().tags_manually_edited is True
    workers.workers[0].completed(TagRecommendation((), ("迟到标签",)))

    candidates = form.candidate_snapshot()
    assert candidates.tags == ("手改标签",)
    assert candidates.tags_manually_edited is True
    assert candidates.tag_state == "success"
    workers.workers[0].released()
    controller.cancel_all()


def test_edit_then_restore_still_accepts_an_inflight_result(qtbot) -> None:
    controller, form, workers = _controller(qtbot)

    assert controller.request("category", manual=True)
    form.text = ("编辑后的标题", "原始简介")
    form.recommendation_content_changed.emit()
    form.text = ("原始标题", "原始简介")
    form.recommendation_content_changed.emit()

    workers.workers[0].completed(CategoryRecommendation(12))

    assert form.category_states[-1] == ("success", True)
    workers.workers[0].released()
    assert form.category_suggestions == [
        (12, form.recommendation_categories()[0][1])
    ]
    assert form.category_states[-1] == ("success", False)


def test_context_reset_blocks_same_kind_until_cancelled_worker_releases(qtbot) -> None:
    controller, form, workers = _controller(qtbot)

    assert controller.request("category", manual=True)
    controller.reset_context()

    assert form.clear_calls == 1
    assert form.category_states[-1] == ("idle", True)
    assert not controller.request("category", manual=True)

    workers.workers[0].released()

    assert form.category_states[-1] == ("idle", False)
    assert controller.request("category", manual=True)
    assert len(workers.workers) == 2


@pytest.mark.parametrize("kind", ["category", "tags"])
@pytest.mark.parametrize("prior", ["success", "empty", "failed"])
def test_cancelled_refresh_keeps_previous_candidate_without_automatic_retry(
    qtbot, kind, prior
) -> None:
    controller, form, workers = _controller(qtbot)
    states = form.category_states if kind == "category" else form.tag_states
    controller.set_automatic_enabled(
        category=kind == "category", tags=kind == "tags"
    )
    controller._auto_timer.stop()

    assert controller.request(kind, manual=True)
    first = workers.workers[0]
    if prior == "failed":
        first.failed(RuntimeError("initial recommendation failure"))
    elif kind == "category":
        first.completed(
            CategoryRecommendation(12 if prior == "success" else None)
        )
    else:
        first.completed(
            TagRecommendation((), ("已有标签",) if prior == "success" else ())
        )
    first.released()
    old_candidate = (
        tuple(form.category_suggestions)
        if kind == "category"
        else tuple(form.tag_suggestions)
    )
    old_state = states[-1]
    old_state_index = len(states) - 1
    prior_status = old_state[0]

    assert controller.request(kind, manual=True)
    assert len(workers.workers) == 2
    controller.cancel_pending_requests()
    assert states[-1] == (prior_status, True)
    workers.workers[-1].released()
    assert len(workers.workers) == 2

    controller._start_automatic_requests()
    assert states[-1] == (prior_status, False)
    assert len(workers.workers) == 2
    assert states[old_state_index] == old_state
    if kind == "category":
        assert tuple(form.category_suggestions) == old_candidate
    else:
        assert tuple(form.tag_suggestions) == old_candidate


def test_cancelled_refresh_keeps_manually_edited_form_candidate(qtbot) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=True)
    controller._auto_timer.stop()

    assert controller.request("tags", manual=True)
    workers.workers[0].completed(TagRecommendation((), ("原推荐",)))
    workers.workers[0].released()
    assert controller.request("tags", manual=True)
    form.tag_candidate_edit.setText("手改候选")
    form._on_tag_candidate_edited("手改候选")
    before = form.candidate_snapshot()

    controller.cancel_pending_requests()
    workers.workers[1].released()
    snapshot = controller.snapshot_context()
    controller.restore_context(snapshot)
    controller._start_automatic_requests()

    after = form.candidate_snapshot()
    assert len(workers.workers) == 2
    assert after.tags == before.tags == ("手改候选",)
    assert after.tags_manually_edited is True
    assert after.tag_state == "success"


@pytest.mark.parametrize("kind", ["category", "tags"])
def test_cancel_pending_preserves_never_requested_manual_candidate(
    qtbot, kind
) -> None:
    form = BiliArchiveForm()
    qtbot.addWidget(form)
    form.title_edit.setText("稿件 A")
    workers = _DeferredWorkers()
    controller = BiliRecommendationController(
        form,
        api_config_provider=lambda: APIConfig(
            base_url="https://api.example.test/v1", model="test"
        ),
        launch_worker=workers,
        page_visible=lambda: True,
        notify_error=lambda _error: None,
    )
    controller.set_automatic_enabled(category=False, tags=False)
    controller._auto_timer.stop()
    assert workers.workers == []

    if kind == "tags":
        form.tag_candidate_edit.setText("用户手填标签")
        form._on_tag_candidate_edited("用户手填标签")
        manual_apply_button = form.tag_recommendation_apply_button
    else:
        tid = next(
            candidate_tid
            for candidate_tid, _name in form.recommendation_categories()
            if candidate_tid != form.archive_meta().tid
        )
        index = form.category_candidate_combo.findData(tid)
        assert index >= 0
        form.category_candidate_combo.setCurrentIndex(index)
        manual_apply_button = form.category_recommendation_apply_button

    before = form.candidate_snapshot()
    if kind == "tags":
        assert before.tags == ("用户手填标签",)
        assert before.tags_manually_edited is True
        assert before.tag_state == "success"
        assert before.category_manually_edited is False
    else:
        assert before.category_tid == tid
        assert before.category_manually_edited is True
        assert before.category_state == "success"
        assert before.tags_manually_edited is False
    assert manual_apply_button.isEnabled()

    controller.cancel_pending_requests()
    after_cancel = form.candidate_snapshot()
    if kind == "tags":
        assert after_cancel.tags == before.tags
        assert after_cancel.tags_manually_edited is True
        assert after_cancel.tag_state == before.tag_state == "success"
        assert after_cancel.category_state == "cancelled"
    else:
        assert after_cancel.category_tid == before.category_tid == tid
        assert after_cancel.category_manually_edited is True
        assert after_cancel.category_state == before.category_state == "success"
        assert after_cancel.tag_state == "cancelled"
    assert manual_apply_button.isEnabled()

    snapshot = controller.snapshot_context()
    controller.restore_context(snapshot)
    controller._start_automatic_requests()

    assert workers.workers == []
    after = form.candidate_snapshot()
    if kind == "tags":
        assert after.tags == before.tags
        assert after.tags_manually_edited is True
        assert after.tag_state == "success"
        assert after.category_state == "cancelled"
    else:
        assert after.category_tid == before.category_tid == tid
        assert after.category_manually_edited is True
        assert after.category_state == "success"
        assert after.tag_state == "cancelled"
    assert manual_apply_button.isEnabled()


def test_controller_caps_single_tag_suggestions_in_display_order(qtbot) -> None:
    controller, form, workers = _controller(qtbot)
    tags = tuple(f"标签{index}" for index in range(MAX_TAG_COUNT + 8))

    assert controller.request("tags", manual=True)
    workers.workers[0].completed(TagRecommendation((), tags))

    assert form.tag_suggestions == [((), tags[:MAX_TAG_COUNT])]
