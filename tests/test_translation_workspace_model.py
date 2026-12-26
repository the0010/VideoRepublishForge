from __future__ import annotations

import pytest

from gui.translation_workspace_model import (
    ACTION_RETRANSLATE_ROWS,
    ACTION_RESUME_MISSING,
    SCOPE_ALL_PENDING,
    SCOPE_CURRENT,
    TranslationDocumentView,
    TranslationRequest,
    build_action_view,
    resolve_request_targets,
)


def _view(
    document_id: str,
    *,
    status: str = "idle",
    translated: int = 0,
    total: int = 3,
    untranslated: int | None = None,
    operation_pending: bool = False,
    source_changed: bool = False,
) -> TranslationDocumentView:
    if untranslated is None:
        untranslated = max(0, total - translated)
    return TranslationDocumentView(
        document_id=document_id,
        path=f"C:/subs/{document_id}.srt",
        display_name=f"{document_id}.srt",
        status=status,
        translated_count=translated,
        total_count=total,
        untranslated_count=untranslated,
        operation_pending=operation_pending,
        source_changed=source_changed,
        conflict=source_changed,
    )


def test_current_and_all_targets_use_their_frozen_scope() -> None:
    current = _view("current", status="completed", translated=3, untranslated=0)
    other = _view("other", status="paused", translated=2, untranslated=1)
    views = (current, other)

    assert resolve_request_targets(SCOPE_CURRENT, "current", views) == ()
    assert resolve_request_targets(SCOPE_ALL_PENDING, "current", views) == ("other",)

    current_action = build_action_view(
        target_ids=(),
        document_views=views,
        scope_document_ids=("current",),
    )
    assert current_action.primary_label == "已完成"
    assert not current_action.primary_enabled

    all_action = build_action_view(
        target_ids=("other",),
        document_views=views,
        scope_document_ids=("current", "other"),
    )
    assert all_action.primary_label == "继续翻译"
    assert all_action.primary_enabled


def test_completed_rows_with_an_incomplete_operation_remain_resumable() -> None:
    view = _view(
        "document",
        status="paused",
        translated=3,
        untranslated=0,
        operation_pending=True,
    )

    assert resolve_request_targets(SCOPE_ALL_PENDING, None, (view,)) == ("document",)
    action = build_action_view(
        target_ids=("document",), document_views=(view,), scope_document_ids=("document",)
    )
    assert action.primary_label == "继续翻译"


def test_source_conflicts_require_an_explicit_gate_request() -> None:
    changed = _view(
        "changed",
        status="source_changed",
        translated=3,
        untranslated=0,
        source_changed=True,
    )

    assert resolve_request_targets(SCOPE_CURRENT, "changed", (changed,)) == ()
    assert resolve_request_targets(
        SCOPE_CURRENT, "changed", (changed,), include_conflicts=True
    ) == ("changed",)


def test_translation_request_freezes_unique_document_and_integer_row_ids() -> None:
    request = TranslationRequest(
        document_ids=("a", "b", "a"),
        action=ACTION_RETRANSLATE_ROWS,
        row_ids=(4, 1, 4),
        origin="manual",
    )

    assert request.document_ids == ("a", "b")
    assert request.row_ids == (4, 1)
    assert request.action == ACTION_RETRANSLATE_ROWS
    with pytest.raises(TypeError):
        TranslationRequest(
            document_ids=("a",),
            action=ACTION_RETRANSLATE_ROWS,
            row_ids=("4",),
        )


def test_row_retranslation_requires_selected_row_ids() -> None:
    with pytest.raises(ValueError):
        TranslationRequest(document_ids=("a",), action=ACTION_RETRANSLATE_ROWS)

    assert TranslationRequest(
        document_ids=("a",), action=ACTION_RESUME_MISSING
    ).row_ids == ()


def test_page_state_empty_catalog_disables_commands_and_scope() -> None:
    from gui.translation_workspace_model import COMMAND_START, build_page_state

    state = build_page_state()
    assert state.empty
    assert not state.has_document
    assert state.primary_command == COMMAND_START
    assert not state.actions.primary_enabled
    assert state.actions.primary_tooltip == "请先导入字幕"
    assert not state.scope_enabled
    assert not state.cleanup_enabled
    assert state.current_progress_text == "当前：—"
    assert state.notice is None
    assert state.video is None


def test_page_state_current_document_drives_primary_and_header() -> None:
    from gui.translation_workspace_model import COMMAND_START, build_page_state

    view = _view("a", status="paused", translated=1, total=3)
    state = build_page_state(
        document_views=(view, _view("b")),
        active_id="a",
        document_path=view.path,
        document_total=3,
        document_translated=1,
        selected_row_count=2,
    )
    assert state.primary_command == COMMAND_START
    assert state.actions.primary_label == "继续翻译"
    assert state.actions.primary_enabled
    assert state.document_title == "a.srt"
    assert state.document_header_visible
    assert state.current_progress_text == "当前：1/3 · 已保存 0"
    assert state.scope_enabled
    assert state.retranslate_selected_enabled
    assert state.retranslate_current_enabled and state.retranslate_all_enabled
    assert state.actions.export_original_enabled and state.actions.export_translated_enabled
    assert state.selected_row_count == 2


def test_page_state_running_selects_pause_and_locks_editing() -> None:
    from gui.translation_workspace_model import COMMAND_PAUSE, build_page_state

    view = _view("a", status="running", translated=1)
    state = build_page_state(
        document_views=(view,), active_id="a", document_path=view.path,
        document_total=3, document_translated=1, running=True,
        can_mutate_document=False, selected_row_count=1,
    )
    assert state.primary_command == COMMAND_PAUSE
    assert state.actions.pause_enabled and state.actions.pause_label == "暂停本次"
    assert not state.editable
    assert not state.retranslate_selected_enabled
    pausing = build_page_state(
        document_views=(view,), active_id="a", document_path=view.path,
        document_total=3, running=True, pausing=True, can_mutate_document=False,
    )
    assert pausing.actions.pause_label == "正在暂停"
    assert not pausing.actions.pause_enabled


def test_page_state_completed_scope_exports_matching_range() -> None:
    from gui.translation_workspace_model import COMMAND_EXPORT, build_page_state

    done = _view("a", status="completed", translated=3, total=3)
    other = _view("b", status="completed", translated=3, total=3)
    current = build_page_state(
        document_views=(done, other), active_id="a", document_path=done.path,
        document_total=3, document_translated=3,
    )
    assert current.primary_command == COMMAND_EXPORT
    assert current.export_command_label == "导出译文"
    assert current.export_command_enabled
    assert current.cleanup_enabled
    every = build_page_state(
        document_views=(done, other), active_id="a", scope=SCOPE_ALL_PENDING,
        document_path=done.path, document_total=3, document_translated=3,
    )
    assert every.primary_command == COMMAND_EXPORT
    assert every.export_command_label == "导出全部译文"
    assert every.export_command_enabled


def test_page_state_without_loaded_document_never_enables_start() -> None:
    from gui.translation_workspace_model import build_page_state

    state = build_page_state(
        document_views=(_view("a"), _view("b")), active_id=None, scope=SCOPE_ALL_PENDING,
    )
    assert state.actions.primary_label == "开始翻译"
    assert not state.actions.primary_enabled


def test_page_state_pending_activation_and_restore_block_actions() -> None:
    from gui.translation_workspace_model import NOTICE_INFO, build_page_state

    view = _view("a", translated=1)
    pending = build_page_state(
        document_views=(view,), active_id="a", pending_activation=True,
    )
    assert pending.document_loading and pending.document_header_visible
    assert pending.document_title == "a.srt"
    assert pending.current_progress_text == "当前：正在加载所选字幕…"
    assert not pending.table_enabled and not pending.video_controls_enabled
    assert not pending.actions.primary_enabled
    assert pending.notice.kind == NOTICE_INFO
    restoring = build_page_state(document_views=(view,), restoring=True)
    assert not restoring.import_enabled
    assert not restoring.editable
    assert not restoring.cleanup_enabled
    assert restoring.notice.text == "正在恢复上次的翻译任务…"
    closing = build_page_state(closing=True)
    assert not closing.import_enabled


@pytest.mark.parametrize(
    ("kwargs", "kind", "fragment"),
    [
        (dict(source_changed=True), "warning", "源字幕文件已变化"),
        (dict(status="save_failed"), "error", "字幕保存失败"),
    ],
)
def test_page_state_notice_reports_source_and_save_problems(kwargs, kind, fragment) -> None:
    from gui.translation_workspace_model import build_page_state

    view = _view("a", **kwargs)
    state = build_page_state(document_views=(view,), active_id="a",
                             document_path=view.path, document_total=3)
    assert state.notice.kind == kind
    assert fragment in state.notice.text


def test_page_state_missing_source_notice() -> None:
    from gui.translation_workspace_model import build_page_state

    view = TranslationDocumentView("a", "C:/subs/a.srt", total_count=2, source_missing=True)
    state = build_page_state(document_views=(view,), active_id="a")
    assert state.notice.text.startswith("源字幕文件缺失")


@pytest.mark.parametrize(
    ("state", "path", "detail", "label", "status_text"),
    [
        ("pending", "", "", "正在查找视频", "对应视频：正在查找对应视频"),
        ("pending", "D:/v/a.mp4", "", "正在读取视频信息", "对应视频：正在读取视频信息（a.mp4）"),
        ("linked", "D:/v/a.mp4", "", "已关联视频", "对应视频：a.mp4"),
        ("not_found", "", "", "未找到视频", "对应视频：未找到"),
        ("ambiguous", "", "", "选择对应视频", "对应视频：请选择候选"),
        ("probe_failed", "D:/v/a.mp4", "timeout", "读取视频失败", "对应视频：读取超时（a.mp4）"),
        ("probe_failed", "", "other", "读取视频失败", "对应视频：读取失败"),
        ("out_of_scope", "", "", "已跳过视频关联", "对应视频：候选路径超出字幕目录"),
        ("incomplete", "", "", "视频查找未完成", "对应视频：查找未完成，可重试"),
        ("cancelled", "", "", "视频查找已取消", "对应视频：查找已取消，可重试"),
        ("", "", "", "未关联视频", "对应视频：未关联"),
    ],
)
def test_video_link_view_texts(state, path, detail, label, status_text) -> None:
    from gui.translation_workspace_model import build_video_link_view

    view = build_video_link_view(state, video_path=path, detail=detail)
    assert view.label == label
    assert view.status_text == status_text


def test_video_link_view_candidates_select_current_path_case_insensitively() -> None:
    from gui.translation_workspace_model import build_video_link_view

    view = build_video_link_view(
        "ambiguous",
        video_path="D:/V/B.mp4",
        candidates=(("D:/v/a.mp4", "a.mp4"), ("D:/v/b.mp4", ""), ("", "skip")),
    )
    assert view.candidates == (("a.mp4", "D:/v/a.mp4"), ("b.mp4", "D:/v/b.mp4"))
    assert view.selected_path == "D:/v/b.mp4"
