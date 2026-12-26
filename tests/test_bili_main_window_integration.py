"""统一视频投稿工作台的主窗口导航与会话集成测试。"""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QTimer
from types import SimpleNamespace

from gui.main_window import MainWindow
from media_source.embedded_metadata import VideoMetadata
from subforge_app.tag_groups import TagGroup


def test_video_submission_is_one_primary_page_before_settings(qtbot) -> None:
    window = MainWindow()
    qtbot.addWidget(window)

    routes = [
        window.stackedWidget.widget(index).objectName()
        for index in range(window.stackedWidget.count())
    ]

    assert routes[:4] == [
        "translationWorkspaceInterface",
        "whisperTranscribeInterface",
        "onlineVideoInterface",
        "videoSubmissionInterface",
    ]
    assert routes[-1] == "settingsInterface"
    assert routes.count("videoSubmissionInterface") == 1
    assert "videoFormInterface" not in routes
    assert window.navigationInterface.items["videoSubmissionInterface"].text() == "视频投稿"


@pytest.mark.serial
def test_source_metadata_and_template_fill_the_unified_submission_page(qtbot, tmp_path) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    page = window.bili_upload_page
    video = tmp_path / "translated.mp4"
    video.write_bytes(b"video")
    covers = tmp_path / "nested" / "covers"
    covers.mkdir(parents=True)
    cover = covers / "translated-cover.jpg"
    cover.write_bytes(b"cover")
    source = "https://example.test/watch"
    page.templates_form.title_template_edit.setText("【熟】${TRtitle}")
    page.record_metadata(
        VideoMetadata(
            key=str(video),
            title="Original title",
            description="Original description",
            source_url=source,
            uploader="Uploader",
            handle="uploader",
            media_path=str(video),
            origin="online",
        )
    )
    record = page.session.find_by_url(source)
    assert record is not None
    assert page.set_translated_title(record.record_id, "翻译标题") is True
    window.switchTo(page)

    assert window.stackedWidget.currentWidget() is page
    form = page.archive_form
    assert form.selection().video_path == str(video)
    assert form.archive_meta().title == "【熟】翻译标题"
    assert page.source_form.url_edit.text() == source
    qtbot.waitUntil(
        lambda: form.archive_meta().cover_path == str(cover),
        timeout=3000,
    )


def test_tag_groups_created_in_the_workbench_apply_to_its_archive_form(qtbot) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    page = window.bili_upload_page
    combo = page.archive_form.tag_group_combo

    assert not combo.isEnabled()

    page.templates_form._create_tag_group()
    page.templates_form.tag_group_name_edit.setText("常用")
    page.templates_form.tag_group_tags_edit.setText("搬运, 熟肉")

    assert combo.isEnabled()
    assert combo.currentText() == "常用"

    page.archive_form.tags_edit.clear()
    page.archive_form.apply_selected_tag_group()

    assert page.archive_form.archive_meta().tags == ("搬运", "熟肉")


def test_saved_tag_groups_load_into_the_unified_page(qtbot) -> None:
    window = MainWindow()
    qtbot.addWidget(window)

    window.bili_upload_page.apply_video_form_settings(
        {"tag_groups": ['{"name": "常用", "tags": ["a"]}']}
    )

    assert window.bili_upload_page.templates_form.tag_groups() == (
        TagGroup("常用", ("a",)),
    )
    assert window.bili_upload_page.archive_form.tag_group_combo.currentText() == "常用"



class _CloseEvent:
    def __init__(self) -> None:
        self.ignored = 0
        self.accepted = 0

    def ignore(self) -> None:
        self.ignored += 1

    def accept(self) -> None:
        self.accepted += 1


@pytest.fixture
def controlled_close(qtbot, monkeypatch, qapp):
    """Keep real pages and drive both durability phases before page shutdown."""
    window = MainWindow()
    qtbot.addWidget(window)
    video_callbacks, subtitle_callbacks, order = [], [], []
    with monkeypatch.context() as patch:
        patch.setattr(window.bili_upload_page, "flush_video_session", video_callbacks.append)
        patch.setattr(
            window.translation_controller._translation_session_manager,
            "flush_async",
            lambda callback: (order.append("subtitle"), subtitle_callbacks.append(callback)),
        )
        patch.setattr(window, "_retry_requested_close", lambda: None)

        def first_phase():
            event = _CloseEvent()
            window.closeEvent(event)
            assert (event.ignored, event.accepted) == (1, 0)
            assert window._close_requested
            assert window.translation_controller._translation_tasks.closing
            assert window._close_retry_timer.isActive()
            window._close_retry_timer.stop()
            assert window._session_flush_pending
            assert len(video_callbacks) == 1
            assert not subtitle_callbacks
            QTimer.singleShot(0, lambda: order.append("video references"))
            video_callbacks[0](True)
            assert not subtitle_callbacks
            assert not window._session_flush_complete
            qtbot.waitUntil(lambda: bool(subtitle_callbacks), timeout=3000)
            assert order == ["video references", "subtitle"]
            subtitle_callbacks[0](True)
            assert window._session_flush_complete
            assert not window._session_flush_pending
            return video_callbacks[0], subtitle_callbacks[0]

        try:
            yield window, patch, first_phase, video_callbacks, subtitle_callbacks
        finally:
            patch.undo()
            window._cancel_translation_closing()
            qapp.processEvents()


@pytest.mark.serial
def test_a_refused_close_lets_the_unified_page_undo_its_shutdown(controlled_close) -> None:
    """B-05：closeEvent 拒绝关闭后，页面必须能把 shutdown() 撤回。

    否则队列此后永远停在 shutting-down：submit/add_draft 返回 None，
    _pump 立刻 return，用户只能重启程序。
    """
    window, patch, first_phase, _, _ = controlled_close
    cancelled = []
    patch.setattr(window.online_video_page, "shutdown", lambda: True)
    patch.setattr(window.bili_upload_page, "shutdown", lambda: False)
    patch.setattr(window.bili_upload_page, "cancel_shutdown", lambda: cancelled.append(True))
    first_phase()
    assert not cancelled
    event = _CloseEvent()
    window.closeEvent(event)

    assert (event.ignored, event.accepted) == (1, 0)
    assert cancelled == [True], "拒绝关闭之后必须撤回 shutdown"
    assert window._close_requested
    assert window.translation_controller._translation_tasks.closing


@pytest.mark.serial
def test_a_refused_close_undoes_every_page_that_already_shut_down(controlled_close) -> None:
    """关闭必须是全有或全无：先停好的页面也要跟着被撤回。

    closeEvent 依次 shutdown 多个页面。旧实现只撤回失败的那一个，于是排在前面、
    已经停干净的页面（download_service 已关、队列已标记停摆）留在半关闭状态，
    而窗口还要继续用——那一页此后彻底不接活。
    """
    window, patch, first_phase, _, _ = controlled_close
    shutdowns, cancelled = [], []
    patch.setattr(window.online_video_page, "shutdown", lambda: (shutdowns.append("first"), True)[1])
    patch.setattr(window.bili_upload_page, "shutdown", lambda: (shutdowns.append("second"), False)[1])
    patch.setattr(window.online_video_page, "cancel_shutdown", lambda: cancelled.append("first"))
    patch.setattr(window.bili_upload_page, "cancel_shutdown", lambda: cancelled.append("second"))
    first_phase()
    assert not shutdowns
    event = _CloseEvent()
    window.closeEvent(event)

    assert (event.ignored, event.accepted) == (1, 0)
    assert shutdowns == ["first", "second"]
    assert cancelled.count("second") == 1, "失败的页面要撤回"
    assert cancelled.count("first") == 1, "已经成功停掉的页面同样要撤回"


@pytest.mark.serial
def test_a_page_without_cancel_shutdown_does_not_break_a_refused_close(controlled_close) -> None:
    """老页面/测试替身没有这个方法，closeEvent 不能因此炸掉。"""
    window, patch, first_phase, _, _ = controlled_close
    patch.setattr(window.online_video_page, "shutdown", lambda: True)
    patch.setattr(window.bili_upload_page, "shutdown", lambda: False)
    # Shadow only the absent optional interface, retaining the real serializer.
    patch.setattr(window.bili_upload_page, "cancel_shutdown", None)
    first_phase()
    event = _CloseEvent()
    window.closeEvent(event)

    assert (event.ignored, event.accepted) == (1, 0)


@pytest.mark.serial
def test_page_rollback_keeps_automatic_requests_paused_until_return(controlled_close) -> None:
    window, patch, first_phase, _, _ = controlled_close
    page = window.bili_upload_page
    patch.setattr(window.online_video_page, "shutdown", lambda: True)
    patch.setattr(window.bili_upload_page, "shutdown", lambda: False)
    first_phase()
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/closing",
            title="Original title",
            source_url="https://example.test/closing",
            origin="online",
        )
    )
    record = page.session.find_by_url("https://example.test/closing")
    assert record is not None
    patch.setattr(page, "_api_config", SimpleNamespace(is_ready=lambda: True))
    page._automatic_submission_ready = True
    page._automatic_submission_timer.stop()
    event = _CloseEvent()
    window.closeEvent(event)
    assert (event.ignored, event.accepted) == (1, 0)
    assert not page._shutdown_complete
    assert not page._automatic_submission_timer.isActive()
    assert not page._automatic_recommendation_allowed()
    assert not page._start_submission_request(
        record.record_id,
        automatic=True,
        include_title=True,
        include_category=False,
        include_tags=False,
    )
    requests = []
    patch.setattr(page, "_start_submission_request", lambda *args, **kwargs: requests.append((args, kwargs)))
    page._schedule_automatic_submissions()
    # A callback queued before close must recheck the same gate at execution.
    page._start_automatic_submissions()
    assert not requests
    assert not page._automatic_submission_timer.isActive()
    window._cancel_translation_closing()
    assert not window.translation_controller._translation_tasks.closing
    assert not window._close_requested
    assert page._automatic_recommendation_allowed()
    assert page._automatic_submission_timer.isActive()
    page._automatic_submission_timer.stop()
    page._start_automatic_submissions()
    assert len(requests) == 1
    assert requests[0][1]["automatic"] is True


@pytest.mark.serial
def test_return_rejects_stale_flush_callbacks_and_saves_again(controlled_close, qapp) -> None:
    window, patch, first_phase, video_callbacks, subtitle_callbacks = controlled_close
    saves = []
    save_settings = window._save_ui_settings
    patch.setattr(window, "_save_ui_settings", lambda: (saves.append(True), save_settings()))
    old_video, old_subtitle = first_phase()
    assert saves == [True]
    old_token = window._session_flush_token
    window._explicit_unsaved_exit = True
    window._cancel_translation_closing()
    assert not window._explicit_unsaved_exit
    assert window._session_flush_token > old_token
    assert not window._close_state_saved
    assert not window._session_flush_complete
    event = _CloseEvent()
    window.closeEvent(event)
    window._close_retry_timer.stop()
    assert saves == [True, True]
    assert len(video_callbacks) == 2
    assert window._session_flush_pending
    old_video(True)
    old_subtitle(True)
    qapp.processEvents()
    assert len(subtitle_callbacks) == 1
    assert window._session_flush_pending
    assert not window._session_flush_complete


@pytest.mark.serial
def test_retry_save_callback_is_scoped_to_its_close_attempt(controlled_close) -> None:
    window, patch, first_phase, video_callbacks, _ = controlled_close
    retry_callbacks = []
    patch.setattr(
        window.translation_controller._translation_session_manager,
        "retry_pending_async",
        lambda *, callback: retry_callbacks.append(callback),
    )
    first_phase()
    window._retry_close_save()
    assert len(retry_callbacks) == 1
    assert len(video_callbacks) == 1
    retry_callbacks[0](True)
    assert len(video_callbacks) == 2
    assert window._session_flush_pending
    window._cancel_translation_closing()
    retry_callbacks[0](True)
    assert len(video_callbacks) == 2
    assert not window._session_flush_pending
    window.closeEvent(_CloseEvent())
    window._close_retry_timer.stop()
    assert len(video_callbacks) == 3
    retry_callbacks[0](True)
    assert len(video_callbacks) == 3
    assert window._session_flush_pending


def test_unified_page_expands_tag_group_for_current_video(qtbot) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    page = window.bili_upload_page
    page.apply_video_form_settings(
        {
            "tag_groups": [
                '{"name":"常用","tags":["${name}","固定标签"],"default":true}'
            ]
        }
    )
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/watch",
            title="Video",
            source_url="https://example.test/watch",
            uploader="Alice",
            media_path="",
            origin="online",
        )
    )

    window.switchTo(page)
    form = page.archive_form
    form.tags_edit.clear()
    form.apply_selected_tag_group()

    assert form.archive_meta().tags == ("Alice", "固定标签")
