"""Bilibili 上传任务行的无线程、无网络控件测试。"""

from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QSizePolicy

from gui.bili_upload_queue import UploadTask, UploadTaskState
from gui.components.bili_upload_task_row import BiliUploadTaskRow
from media_sink.errors import UploadFailedError
from media_sink.models import ArchiveMeta, UploadProgress, UploadResult, UploadSelection


def _task(
    *,
    state: UploadTaskState = UploadTaskState.QUEUED,
    progress: UploadProgress | None = None,
    result: object | None = None,
    error: object | None = None,
    copyright: int = 1,
    title: str = "示例稿件",
) -> UploadTask:
    return UploadTask(
        task_id="task-1",
        meta=ArchiveMeta(
            title=title,
            tid=122,
            tags=("示例",),
            copyright=copyright,
            source="不能出现在任务行中的转载来源",
            desc="不能出现在任务行中的简介",
            dynamic="不能出现在任务行中的动态",
        ),
        selection=UploadSelection(video_path=r"C:\private\selected-video.mp4"),
        service=object(),
        started=state is UploadTaskState.RUNNING,
        final_state=None if state in {UploadTaskState.QUEUED, UploadTaskState.RUNNING} else state,
        worker=object() if state is UploadTaskState.RUNNING else None,
        progress=progress,
        result=result,
        error=error,
    )


def _visible_actions(row: BiliUploadTaskRow) -> set[str]:
    return {name for name, button in row.buttons.items() if not button.isHidden()}


def test_structure_header_badge_and_queued_state(qtbot) -> None:
    row = BiliUploadTaskRow(_task(copyright=2))
    qtbot.addWidget(row)

    assert row.objectName() == "biliUploadTaskRow"
    assert row.title_label.objectName() == "biliUploadTaskTitle"
    assert row.phase_label.objectName() == "biliUploadTaskPhase"
    assert row.progress_bar.objectName() == "biliUploadTaskProgress"
    assert row.status_label.objectName() == "biliUploadTaskStatus"
    assert row.title_label.textFormat() == Qt.TextFormat.PlainText
    assert row.title_label.text() == "示例稿件"
    assert row.badge_label.text() == "转载 · TID 122"
    assert row.phase_label.text() == "排队"
    assert row.status_label.text() == "等待上传"
    assert (row.progress_bar.minimum(), row.progress_bar.maximum()) == (0, 100)
    assert row.progress_bar.value() == 0
    assert _visible_actions(row) == {"cancel"}
    assert row.buttons["cancel"].objectName() == "biliUploadTaskCancelButton"
    assert row.buttons["open_archive"].objectName() == "biliUploadTaskOpenArchiveButton"
    assert row.buttons["details"].objectName() == "biliUploadTaskDetailsButton"
    assert row.buttons["reconfirm"].objectName() == "biliUploadTaskReconfirmButton"
    assert row.buttons["remove"].objectName() == "biliUploadTaskRemoveButton"
    assert row.buttons["edit_draft"].objectName() == "biliUploadTaskEditDraftButton"
    assert (
        row.buttons["publish_draft"].objectName() == "biliUploadTaskPublishDraftButton"
    )


def test_long_queue_title_does_not_set_row_minimum_width(qtbot) -> None:
    title = "非常长的任务标题 EnglishWithoutBreaks" * 100
    row = BiliUploadTaskRow(_task(title=title))
    qtbot.addWidget(row)

    assert row.title_label.text() == title
    assert row.title_label.minimumSizeHint().width() == 0
    assert row.title_label.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
    row.title_label.setGeometry(0, 0, 140, 28)
    assert row.title_label.text() == title


def test_all_upload_phases_have_chinese_labels(qtbot) -> None:
    expected = {
        "validate": "校验",
        "login": "登录",
        "upload": "上传",
        "merge": "合并",
        "cover": "封面",
        "submit": "提交",
        "done": "完成",
    }
    row = BiliUploadTaskRow(_task(state=UploadTaskState.RUNNING))
    qtbot.addWidget(row)

    for phase, label in expected.items():
        row.apply(
            _task(
                state=UploadTaskState.RUNNING,
                progress=UploadProgress(phase=phase),
            )
        )
        assert row.phase_label.text() == label


def test_progress_modes_and_terminal_states_retain_last_percent(qtbot) -> None:
    row = BiliUploadTaskRow(
        _task(
            state=UploadTaskState.RUNNING,
            progress=UploadProgress(phase="login"),
        )
    )
    qtbot.addWidget(row)
    assert (row.progress_bar.minimum(), row.progress_bar.maximum()) == (0, 0)

    upload = UploadProgress(phase="upload", percent=42.9)
    row.apply(_task(state=UploadTaskState.RUNNING, progress=upload))
    assert (row.progress_bar.minimum(), row.progress_bar.maximum()) == (0, 100)
    assert row.progress_bar.value() == 42

    row.apply(_task(state=UploadTaskState.FAILED, progress=UploadProgress(phase="submit")))
    assert (row.progress_bar.minimum(), row.progress_bar.maximum()) == (0, 100)
    assert row.progress_bar.value() == 42

    row.apply(_task(state=UploadTaskState.CANCELLED, progress=upload))
    assert row.progress_bar.value() == 42
    assert row.status_label.text() == "已取消"
    assert _visible_actions(row) == {"reconfirm", "remove"}

    row.apply(_task(state=UploadTaskState.COMPLETED))
    assert row.progress_bar.value() == 100

    row.apply(_task())
    assert row.progress_bar.value() == 0


def test_upload_status_formats_metrics_and_shows_basename_only(qtbot) -> None:
    progress = UploadProgress(
        phase="upload",
        percent=25.5,
        uploaded_bytes=1024,
        total_bytes=4096,
        speed_bytes_per_second=2048,
        eta_seconds=65,
        filename=r"C:\Users\private\secret-video.mp4",
    )
    row = BiliUploadTaskRow(_task(state=UploadTaskState.RUNNING, progress=progress))
    qtbot.addWidget(row)

    status = row.status_label.text()
    assert "secret-video.mp4" in status
    assert "C:\\Users\\private" not in status
    assert "1.0 KB / 4.0 KB" in status
    assert "2.0 KB/s" in status
    assert "剩余 1 分 5 秒" in status
    assert "25.5%" in status
    assert _visible_actions(row) == {"cancel"}


def test_failure_uses_stable_message_redacted_detail_and_reconfirm(qtbot) -> None:
    error = UploadFailedError(
        "Cookie: session-secret\nC:\\private\\selected-video.mp4 failed\n"
        "不能出现在任务行中的简介"
    )
    row = BiliUploadTaskRow(_task(state=UploadTaskState.FAILED, error=error))
    qtbot.addWidget(row)

    assert row.status_label.text() == "投稿失败，请稍后重试。（可查看详情）"
    assert "session-secret" not in row.status_label.toolTip()
    assert "[redacted]" in row.status_label.toolTip()
    assert "C:\\private\\selected-video.mp4" not in row.status_label.toolTip()
    assert "不能出现在任务行中的简介" not in row.status_label.toolTip()
    assert row.buttons["details"].toolTip() == row.status_label.toolTip()
    assert _visible_actions(row) == {"details", "reconfirm", "remove"}
    rendered = "\n".join(
        (
            row.title_label.text(),
            row.badge_label.text(),
            row.phase_label.text(),
            row.status_label.text(),
            row.status_label.toolTip(),
        )
    )
    assert "不能出现在任务行中的简介" not in rendered
    assert "不能出现在任务行中的动态" not in rendered
    assert "不能出现在任务行中的转载来源" not in rendered


def test_plain_exception_detail_is_available_but_not_headline(qtbot) -> None:
    row = BiliUploadTaskRow(
        _task(
            state=UploadTaskState.FAILED,
            error=RuntimeError("Bearer private-token"),
        )
    )
    qtbot.addWidget(row)

    assert row.status_label.text() == "投稿失败（可查看详情）"
    assert row.status_label.toolTip() == "Bearer [redacted]"
    assert _visible_actions(row) == {"details", "reconfirm", "remove"}


def test_completed_state_safely_shows_identifiers_and_actions(qtbot) -> None:
    result = UploadResult(bvid="BV1TEST", aid=123, success=True)
    row = BiliUploadTaskRow(
        _task(state=UploadTaskState.COMPLETED, result=result)
    )
    qtbot.addWidget(row)

    assert row.phase_label.text() == "完成"
    assert "BV1TEST" in row.status_label.text()
    assert "123" in row.status_label.text()
    assert _visible_actions(row) == {"open_archive", "remove"}

    row.apply(
        _task(
            state=UploadTaskState.COMPLETED,
            result=UploadResult(bvid="", aid=None, success=True),
        )
    )
    assert _visible_actions(row) == {"remove"}


def test_buttons_emit_only_requested_action_tokens(qtbot) -> None:
    row = BiliUploadTaskRow(_task())
    qtbot.addWidget(row)
    actions: list[str] = []
    row.action_requested.connect(actions.append)

    for action in ("cancel", "open_archive", "details", "reconfirm", "remove"):
        row.buttons[action].click()

    assert actions == ["cancel", "open_archive", "details", "reconfirm", "remove"]
    assert "retry" not in row.buttons


# --------------------------------------------------------------------- 草稿


def _draft(
    *,
    title: str = "草稿标题",
    tags: tuple[str, ...] = ("示例",),
    video_path: str = r"C:\private\selected-video.mp4",
    updated_at: float = 1_700_000_000.0,
) -> UploadTask:
    return UploadTask(
        task_id="draft-task",
        meta=ArchiveMeta(
            title=title,
            tid=122,
            tags=tags,
            copyright=1,
            desc="不能出现在任务行中的简介",
        ),
        selection=UploadSelection(video_path=video_path),
        service=None,
        is_draft=True,
        draft_id="draft-1",
        updated_at=updated_at,
    )


def test_draft_row_offers_only_the_draft_actions(qtbot) -> None:
    row = BiliUploadTaskRow(_draft())
    qtbot.addWidget(row)

    assert _visible_actions(row) == {"edit_draft", "publish_draft", "remove"}
    assert row.buttons["edit_draft"].text() == "载入编辑"
    assert row.buttons["publish_draft"].text() == "发布"
    assert row.phase_label.text() == "草稿"
    assert row.title_label.text() == "草稿标题"
    # 草稿从未上传过，进度条必须是确定的 0，不是不确定的转圈。
    assert (row.progress_bar.minimum(), row.progress_bar.maximum()) == (0, 100)
    assert row.progress_bar.value() == 0


def test_draft_status_says_unpublished_and_when_it_was_saved(qtbot) -> None:
    row = BiliUploadTaskRow(_draft())
    qtbot.addWidget(row)

    status = row.status_label.text()
    assert status.startswith("草稿 · 未发布")
    assert "保存于 " in status
    # 完整的草稿不该被说成不完整。
    assert "信息不完整" not in status


def test_an_incomplete_draft_says_so(qtbot) -> None:
    row = BiliUploadTaskRow(_draft(title="", tags=(), video_path=""))
    qtbot.addWidget(row)

    assert "信息不完整，发布前需补全" in row.status_label.text()
    assert row.title_label.text() == "未命名草稿"


def test_a_draft_without_a_save_time_omits_it(qtbot) -> None:
    row = BiliUploadTaskRow(_draft(updated_at=0.0))
    qtbot.addWidget(row)

    assert "保存于" not in row.status_label.text()


def test_draft_row_never_echoes_private_fields(qtbot) -> None:
    task = _draft()
    row = BiliUploadTaskRow(task)
    qtbot.addWidget(row)

    rendered = " ".join(
        (
            row.title_label.text(),
            row.status_label.text(),
            row.phase_label.text(),
            row.status_label.toolTip(),
        )
    )
    assert task.meta.desc not in rendered
    assert task.selection.video_path not in rendered


def test_a_promoted_draft_renders_as_an_ordinary_queued_task(qtbot) -> None:
    task = _draft()
    row = BiliUploadTaskRow(task)
    qtbot.addWidget(row)

    task.is_draft = False
    task.service = object()
    row.apply(task)

    assert task.effective_state is UploadTaskState.QUEUED
    assert row.phase_label.text() == "排队"
    assert row.status_label.text() == "等待上传"
    assert _visible_actions(row) == {"cancel"}
