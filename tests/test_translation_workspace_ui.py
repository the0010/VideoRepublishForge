from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtWidgets import QAction, QLabel, QPushButton

from gui.pages.translation_workspace_page import TranslationWorkspacePage
from gui.translation_workspace_model import TranslationDocumentView


def _view(document_id: str, path: str, *, status: str = "paused", count: int = 4):
    return TranslationDocumentView(
        document_id=document_id,
        path=path,
        display_name="intro.srt",
        status=status,
        translated_count=count,
        total_count=10,
        untranslated_count=10 - count,
    )


def _page(qtbot):
    page = TranslationWorkspacePage()
    qtbot.addWidget(page)
    page.build()
    return page


def test_page_owns_its_controls_and_video_candidates_keep_full_path_tooltips(qtbot) -> None:
    from gui.translation_workspace_model import build_page_state, build_video_link_view

    page = _page(qtbot)
    chosen = []
    page.videoCandidateChosen.connect(chosen.append)

    assert not hasattr(page, "file_edit")
    assert not hasattr(page, "translation_video_candidate_combo")
    assert not hasattr(page, "btn_retry_video_link")
    assert page.translation_document_list.list_widget.count() == 0
    assert not hasattr(page, "translation_document_selector")
    assert not hasattr(page, "translation_task_panel")
    assert page.translation_scope_combo.count() == 2

    candidates = (
        r"D:\Shows\Season 1\Episode 1.mp4",
        r"D:\Shows\Season 1\Episode 1 (alt).mp4",
    )
    view = _view("one", r"D:\Shows\Season 1\Episode 1.srt")
    video = build_video_link_view(
        "ambiguous",
        candidates=tuple((path, path.rsplit("\\", 1)[-1]) for path in candidates),
    )
    page.render_state(build_page_state(document_views=(view,), active_id="one", video=video))
    button = page.translation_video_button
    assert not button.isHidden()
    assert button.text() == "选择对应视频"
    actions = page.video_candidate_actions
    assert len(actions) == 2
    assert [action.data() for action in actions] == list(candidates)
    assert "Episode 1.mp4" in actions[0].text()
    assert [action.toolTip() for action in actions] == list(candidates)
    assert not any(action.isChecked() for action in actions)
    assert all(action in page.video_menu.actions() for action in actions)
    assert page.video_menu.toolTipsVisible()

    actions[1].trigger()
    assert actions[1].isChecked()
    assert chosen == [candidates[1]]


VIDEO_STATES = (
    ("pending", {}, "正在查找视频", "正在查找对应视频"),
    ("pending", {"video_path": r"D:\Shows\clip.mp4"}, "正在读取视频信息", "正在读取视频信息（clip.mp4）"),
    ("linked", {"video_path": r"D:\Shows\clip.mp4"}, "已关联视频", "对应视频：clip.mp4"),
    ("not_found", {}, "未找到视频", "对应视频：未找到"),
    ("ambiguous", {"candidates": ((r"D:\Shows\a.mp4", "a.mp4"), (r"D:\Shows\b.mp4", "b.mp4"))},
     "选择对应视频", "对应视频：请选择候选"),
    ("probe_failed", {"video_path": r"D:\Shows\clip.mp4", "detail": "timeout"},
     "读取视频失败", "对应视频：读取超时（clip.mp4）"),
    ("out_of_scope", {}, "已跳过视频关联", "对应视频：候选路径超出字幕目录"),
    ("incomplete", {}, "视频查找未完成", "对应视频：查找未完成，可重试"),
    ("cancelled", {}, "视频查找已取消", "对应视频：查找已取消，可重试"),
)


@pytest.mark.parametrize("state, kwargs, label, status", VIDEO_STATES,
                         ids=[f"{item[0]}-{index}" for index, item in enumerate(VIDEO_STATES)])
def test_video_link_pill_shows_each_state_and_keeps_relink_in_its_menu(qtbot, state, kwargs, label, status):
    from gui.translation_workspace_model import build_page_state, build_video_link_view

    page = _page(qtbot)
    relinks, chosen = [], []
    page.videoRelinkRequested.connect(lambda: relinks.append(True))
    page.videoCandidateChosen.connect(chosen.append)
    view = _view("one", r"D:\Shows\one.srt")
    page.render_state(build_page_state(document_views=(view,), active_id="one",
                                       document_path=view.path, document_total=10,
                                       video=build_video_link_view(state, **kwargs)))
    button = page.translation_video_button
    assert not button.isHidden()
    assert button.isEnabled()
    assert button.text() == label
    assert status in button.toolTip()
    assert button.accessibleDescription().endswith(status.split("：")[-1])
    texts = [action.text() for action in page.video_menu.actions() if not action.isSeparator()]
    assert status.split("：")[-1] in texts[0]
    assert not page.video_menu.actions()[0].isEnabled()
    if kwargs.get("video_path"):
        assert kwargs["video_path"] in texts
        assert kwargs["video_path"] in button.toolTip()
    candidates = kwargs.get("candidates", ())
    assert len(page.video_candidate_actions) == (len(candidates) if len(candidates) > 1 else 0)
    assert page.video_menu.actions()[-1] is page.action_relink_video
    assert page.action_relink_video.isEnabled()
    page.action_relink_video.trigger()
    assert relinks == [True]
    assert chosen == []
    # The pill sits in the command bar; there is no separate candidate row.
    assert page.preview_toolbar.isAncestorOf(button)

    loading = build_page_state(document_views=(view,), active_id="one", pending_activation=True,
                               video=build_video_link_view(state, **kwargs))
    page.render_state(loading)
    assert not button.isEnabled()
    assert not page.action_relink_video.isEnabled()


def test_video_link_pill_is_hidden_without_a_link_view(qtbot):
    from gui.translation_workspace_model import build_page_state, build_video_link_view

    page = _page(qtbot)
    view = _view("one", r"D:\Shows\one.srt")
    page.render_state(build_page_state(document_views=(view,), active_id="one",
                                       document_path=view.path, document_total=10,
                                       video=build_video_link_view("linked", video_path=r"D:\Shows\one.mp4")))
    assert not page.translation_video_button.isHidden()
    page.render_state(build_page_state(document_views=(view,), active_id="one",
                                       document_path=view.path, document_total=10))
    assert page.translation_video_button.isHidden()
    assert page.translation_video_button.toolTip() == ""
    assert page.video_candidate_actions == ()


def test_document_title_shows_file_name_with_full_path_menu(qtbot):
    from PyQt5.QtCore import QUrl
    from PyQt5.QtWidgets import QApplication
    from gui.design_tokens import DOCUMENT_TITLE_PIXEL_SIZE
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    opened = []
    page._open_url = lambda url: opened.append(url) or True
    title = page.translation_document_title_label
    assert not hasattr(page, "translation_path_label")
    assert title.font().pixelSize() == DOCUMENT_TITLE_PIXEL_SIZE
    assert title.contextMenuPolicy() == Qt.CustomContextMenu
    page.render_state(build_page_state())
    assert title.text() == ""
    assert title.toolTip() == ""
    assert not page.action_copy_document_path.isEnabled()
    assert not page.action_open_document_folder.isEnabled()

    path = r"D:\Shows\Season 1\Episode 1.srt"
    view = _view("one", path)
    page.render_state(build_page_state(document_views=(view,), active_id="one",
                                       document_path=path, document_total=10))
    assert title.text() == "Episode 1.srt"
    assert title.toolTip() == path
    assert [action.text() for action in page.document_path_menu.actions()] == ["复制路径", "打开所在文件夹"]
    page.action_copy_document_path.trigger()
    assert QApplication.clipboard().text() == path
    page.action_open_document_folder.trigger()
    assert opened == [QUrl.fromLocalFile(r"D:\Shows\Season 1")]
    # No muted "字幕路径" caption remains in the content header.
    assert not [label for label in page.content_pane.findChildren(QLabel) if label.text() == "字幕路径"]


def test_notice_bar_renders_page_notice_and_takes_no_space_when_clear(qtbot):
    from gui.translation_workspace_model import NOTICE_ERROR, NOTICE_INFO, NOTICE_WARNING, build_page_state

    page = _page(qtbot)
    bar = page.notice_bar
    page.render_state(build_page_state())
    assert bar.isHidden()
    assert bar.notice() is None
    assert page.content_pane.isAncestorOf(bar)

    page.render_state(build_page_state(restoring=True))
    assert not bar.isHidden()
    assert bar.kind() == NOTICE_INFO
    assert bar.text() == "正在恢复上次的翻译任务…"

    missing = _view("one", r"D:\Shows\one.srt", status="source_missing")
    page.render_state(build_page_state(document_views=(missing,), active_id="one"))
    assert bar.kind() == NOTICE_WARNING
    assert bar.text().startswith("源字幕文件缺失")
    assert r"D:\Shows\one.srt" in bar.toolTip()

    failed = TranslationDocumentView(
        document_id="one", path=r"D:\Shows\one.srt", display_name="one.srt", status="save_failed",
        translated_count=4, total_count=10, untranslated_count=6, error_summary="磁盘已满",
    )
    page.render_state(build_page_state(document_views=(failed,), active_id="one"))
    assert bar.kind() == NOTICE_ERROR
    assert bar.text() == "字幕保存失败：磁盘已满"
    assert bar.accessibleDescription() == bar.text()

    healthy = _view("one", r"D:\Shows\one.srt")
    page.render_state(build_page_state(document_views=(healthy,), active_id="one",
                                       document_path=healthy.path, document_total=10))
    assert bar.isHidden()
    assert bar.text() == ""


def test_preview_export_actions_stay_in_the_menu_and_emit_export_scope(qtbot) -> None:
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    exports = []
    retranslate = []
    page.exportRequested.connect(exports.append)
    page.retranslateSelectedRequested.connect(lambda: retranslate.append(True))
    export_menu = page.btn_export_menu.menu()
    assert export_menu is not None
    assert [action.text() for action in export_menu.actions() if not action.isSeparator()] == [
        "当前原文 SRT…", "当前译文 SRT…", "全部已译文件…"
    ]
    assert not hasattr(page, "btn_export_translated")

    assert not page.action_export_original.isEnabled()
    assert not page.action_export_translated.isEnabled()
    assert not page.action_export_all_translated.isEnabled()
    assert not page.btn_retranslate_selected.isEnabled()
    page.btn_retranslate_selected.click()
    assert retranslate == []

    view = _view("one", "one.srt", status="paused", count=4)
    page.render_state(build_page_state(
        document_views=(view,), active_id="one", document_path="one.srt",
        document_total=10, document_translated=4, selected_row_count=1,
    ))
    assert page.btn_retranslate_selected.isEnabled()
    assert all(action in export_menu.actions() for action in (
        page.action_export_original,
        page.action_export_translated,
        page.action_export_all_translated,
    ))
    page.action_export_original.trigger()
    page.action_export_translated.trigger()
    page.action_export_all_translated.trigger()
    page.btn_retranslate_selected.click()
    assert exports == ["original", "translated", "all"]
    assert retranslate == [True]


def test_workflow_command_follows_stage_and_exports_the_chosen_scope(qtbot):
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    exports = []
    page.exportRequested.connect(exports.append)
    page.render_state(build_page_state())
    assert page.command_stack.currentWidget() is page.btn_translate
    assert not page.btn_translate.isEnabled()
    assert [button for button in page.findChildren(QPushButton)
            if button.text() == "导入字幕"] == [page.btn_import_subtitles]
    assert page.action_retranslate_selected not in page.btn_more_translation_actions.menu().actions()
    assert not page.btn_pause_run.property("danger")

    view = _view("one", "one.srt")
    loaded = dict(document_views=(view,), active_id="one", document_path="one.srt",
                  document_total=10, document_translated=4)
    page.render_state(build_page_state(**loaded))
    assert page.command_stack.currentWidget() is page.btn_translate
    page.render_state(build_page_state(**loaded, running=True, can_mutate_document=False))
    assert page.command_stack.currentWidget() is page.btn_pause_run

    done = _view("one", "one.srt", status="completed", count=10)
    finished = dict(document_views=(done,), active_id="one", document_path="one.srt",
                    document_total=10, document_translated=10)
    page.render_state(build_page_state(**finished))
    assert page.command_stack.currentWidget() is page.export_command
    page.export_command.click()
    assert exports == ["translated"]
    page.translation_scope_combo.setCurrentIndex(1)
    page.render_state(build_page_state(**finished, scope=page.scope()))
    assert page.export_command.text() == "导出全部译文"
    page.export_command.click()
    assert exports == ["translated", "all"]


def test_preview_selection_commands_keep_the_exact_row_scope(qtbot):
    from core.subtitles import SubtitleDocument, PostProcessSettings
    from subforge_app.srt_parser import Subtitle
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    deleted = []
    page.rowsDeleteRequested.connect(deleted.append)
    document = SubtitleDocument(path="one.srt", subtitles=[
        Subtitle(id=i + 1, start="00:00:00,000", end="00:00:01,000", text=str(i))
        for i in range(3)
    ])
    page.preview_model.set_document(document, PostProcessSettings())
    page.preview_table.selectRow(1)
    view = _view("one", "one.srt")
    state = dict(document_views=(view,), active_id="one", document_path="one.srt",
                 document_total=3)
    page.render_state(build_page_state(**state, selected_row_count=len(page.preview_table.selected_rows())))
    assert page.preview_selection_label.text() == "已选 1 行"
    assert not page.btn_delete_selected.isHidden()
    page.btn_delete_selected.click()
    assert deleted == [[1]]
    page.preview_table.clearSelection()
    page.render_state(build_page_state(**state))
    assert page.btn_delete_selected.isHidden()


def test_status_bar_merges_status_text_into_one_elided_summary(qtbot) -> None:
    page = _page(qtbot)
    summary = page.status_summary_label
    assert summary.text() == "就绪"

    long_status = "已完成: " + "very-long-subtitle-name-" * 12 + " (128 条)"
    page.progress_label.setText(long_status)
    page.current_document_progress_label.setText("当前：12/40 · 已保存 12")
    page.preview_count_label.setText("共 40 条 | 已翻译 12")
    assert page.progress_label.text() == long_status
    assert summary.text() == " · ".join(
        (long_status, "当前：12/40 · 已保存 12", "共 40 条 | 已翻译 12")
    )
    assert summary.toolTip().splitlines() == [
        long_status, "当前：12/40 · 已保存 12", "共 40 条 | 已翻译 12",
    ]
    assert summary.accessibleDescription() == summary.text()

    hint = page.duplicate_skip_hint_label
    assert hint.isHidden()
    hint.setText("连续重复字幕已复用 4 条译文")
    assert "已复用" not in summary.text()
    hint.show()
    assert summary.text().split(" · ")[1] == "连续重复字幕已复用 4 条译文"
    hint.clear()
    hint.hide()
    page.current_document_progress_label.setText("当前：—")
    assert "当前" not in summary.text()

    # The status bar is outside both panes: progress line on its top edge,
    # summary and primary command on the row below.
    bar = page.translation_status_bar
    assert not page.pane_splitter.isAncestorOf(bar)
    bar.resize(680, bar.sizeHint().height())
    bar.layout().activate()
    assert page.progress_bar.y() == 0
    assert page.progress_bar.width() == bar.width()
    assert summary.mapTo(bar, QPoint(0, 0)).y() >= page.progress_bar.height()
    assert bar.isAncestorOf(page.command_stack)
    assert bar.isAncestorOf(page.translation_scope_combo)
    assert page.content_pane.isAncestorOf(page.translation_document_metadata_summary)
    assert page.content_pane.isAncestorOf(page.btn_export_menu)
    assert page.file_pane.isAncestorOf(page.translation_document_list)


@pytest.mark.serial
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
@pytest.mark.parametrize("size", [QSize(800, 620), QSize(1200, 850)], ids=["small", "normal"])
def test_file_pane_list_scrolls_without_growing_workspace_or_hiding_preview(qtbot, qapp, request, dark, size):
    import os
    from pathlib import Path
    from PyQt5.QtGui import QFont, QFontMetrics
    from gui.fluent_theme import apply_fluent_theme
    from qfluentwidgets import Theme, qconfig
    from core.subtitles.model import SubtitleDocument
    from core.subtitles.postprocess import PostProcessSettings
    from subforge_app.srt_parser import Subtitle
    from gui.components.translation_document_list import _META_ROLE
    from gui.translation_workspace_model import build_page_state, build_video_link_view

    previous_theme = qconfig.themeMode.value
    request.addfinalizer(lambda: apply_fluent_theme(qapp, previous_theme))
    apply_fluent_theme(qapp, Theme.DARK if dark else Theme.LIGHT)
    page = _page(qtbot)
    activated_documents = []
    page.documentActivated.connect(activated_documents.append)
    views = tuple(_view(f"doc-{i}", rf"D:\Shows\Season {i}\long-subtitle-name-{i}.srt") for i in range(30))
    page.render_state(build_page_state(
        document_views=views, active_id="doc-7", document_path=views[7].path, document_total=10,
        video=build_video_link_view("not_found"),
    ))
    documents = page.translation_document_list
    assert page.body_stack.currentWidget() is page.pane_splitter
    page.preview_model.set_document(SubtitleDocument(path=views[0].path, subtitles=[
        Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text="Preview stays visible.")
    ]), PostProcessSettings())
    page.set_preview_visible(True)
    page.resize(size)
    page.show()
    qtbot.waitExposed(page)
    # At 800 px the file pane is folded into the drawer; open it to use the list.
    assert page.is_file_pane_collapsed() == (size.width() < 1000)
    if page.is_file_pane_collapsed():
        page.open_file_drawer()
        qtbot.waitUntil(lambda: page.file_drawer.pos() == page.body_stack.pos())

    # Every document is listed in the file pane; the list scrolls by itself
    # instead of growing the page or pushing the status bar away.
    task_list = documents.list_widget
    assert page.size() == size
    assert task_list.isVisible()
    assert task_list.count() == 30
    qtbot.waitUntil(lambda: task_list.verticalScrollBar().maximum() > 0)
    assert page.file_pane.isAncestorOf(task_list)
    active_item = documents.item_for("doc-7")
    qtbot.waitUntil(lambda: task_list.viewport().rect().contains(task_list.visualItemRect(active_item)))
    # The "status · translated/total" line fits next to the check box.
    meta = active_item.data(_META_ROLE)
    assert meta == "已暂停 · 4/10"
    meta_font = QFont(task_list.font())
    meta_font.setPixelSize(12)
    assert QFontMetrics(meta_font).horizontalAdvance(meta) < task_list.visualItemRect(active_item).width() - 60

    # Checking is separate from opening: the batch bar appears in the pane.
    assert documents.batch_bar.isHidden()
    documents.toggle_checked("doc-6")
    assert documents.selected_document_ids() == ("doc-6",)
    assert documents.current_document_id == "doc-7"
    qtbot.waitUntil(lambda: documents.btn_continue.isVisible())
    assert page.file_pane.isAncestorOf(documents.batch_bar)
    assert page.file_pane.rect().contains(QRect(
        documents.btn_continue.mapTo(page.file_pane, QPoint(0, 0)), documents.btn_continue.size()))

    # Clicking a row opens it without changing the checked set.
    target = documents.item_for("doc-5")
    task_list.scrollToItem(target)
    rect = task_list.visualItemRect(target)
    qtbot.mouseClick(task_list.viewport(), Qt.LeftButton, pos=QPoint(rect.left() + 120, rect.center().y()))
    assert activated_documents[-1] == "doc-5"
    assert documents.selected_document_ids() == ("doc-6",)

    row = page.preview_model.index(0, 0)
    qtbot.waitUntil(lambda: page.preview_table.viewport().rect().contains(page.preview_table.visualRect(row)))
    capture_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture_dir:
        output = Path(capture_dir)
        output.mkdir(parents=True, exist_ok=True)
        assert page.grab().save(str(output / f"file-pane-{'dark' if dark else 'light'}-{size.width()}-checked.png"))
    documents.toggle_checked("doc-6")
    qtbot.waitUntil(documents.batch_bar.isHidden)
    assert documents.selected_document_ids() == ()
    assert page.size() == size
    assert page.preview_table.viewport().rect().contains(page.preview_table.visualRect(row))
    if capture_dir:
        assert page.grab().save(str(output / f"file-pane-{'dark' if dark else 'light'}-{size.width()}-unchecked.png"))


@pytest.mark.serial
def test_single_document_workspace_keeps_preview_visible_at_small_size(qtbot) -> None:
    from core.subtitles.model import SubtitleDocument
    from core.subtitles.postprocess import PostProcessSettings
    from subforge_app.srt_parser import Subtitle
    from gui.design_tokens import PANE_MAX_WIDTH, PANE_MIN_WIDTH
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    view = _view("one", r"D:\Shows\Episode 1.srt")
    page.render_state(build_page_state(document_views=(view,), active_id="one",
                                 document_path=view.path, document_total=10))
    document = SubtitleDocument(
        path=view.path,
        subtitles=[
            Subtitle(
                id=1,
                start="00:00:00,000",
                end="00:00:01,000",
                text="A preview row should remain visible beside the file pane.",
            )
        ],
    )
    page.preview_model.set_document(document, PostProcessSettings())
    page.set_preview_visible(True)
    page.resize(800, 620)
    page.show()
    qtbot.waitExposed(page)

    documents = page.translation_document_list
    # 800 px is narrower than COMPACT_CONTENT_WIDTH: the table gets the whole
    # content width and the list waits behind the "文件（N）" button.
    assert page.is_file_pane_collapsed()
    assert page.pane_splitter.indexOf(page.file_pane) == -1
    assert page.btn_toggle_file_pane.isVisible()
    assert page.btn_toggle_file_pane.text() == "文件（1）"
    assert not page.file_drawer.isVisible()
    assert page.content_pane.width() >= page.workspace_surface.width() - 4
    assert documents.list_widget.count() == 1
    assert documents.current_document_id == "one"
    assert documents.batch_bar.isHidden()
    row_rect = page.preview_table.visualRect(page.preview_model.index(0, 0))
    assert page.preview_table.viewport().rect().contains(row_rect)
    assert not hasattr(page, "btn_export_translated")
    assert page.action_export_translated in page.btn_export_menu.menu().actions()
    assert page.btn_retranslate_selected.isVisible()


def _drag_splitter(qtbot, splitter, dx):
    from PyQt5.QtCore import QEvent, QPointF
    from PyQt5.QtGui import QMouseEvent
    from PyQt5.QtWidgets import QApplication

    handle = splitter.handle(1)
    center = handle.rect().center()
    qtbot.mousePress(handle, Qt.LeftButton, pos=center)
    target = center + QPoint(dx, 0)
    QApplication.sendEvent(handle, QMouseEvent(
        QEvent.MouseMove, QPointF(target), QPointF(handle.mapToGlobal(target)),
        Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
    ))
    qtbot.mouseRelease(handle, Qt.LeftButton, pos=target)


@pytest.mark.serial
def test_narrow_workspace_folds_file_pane_into_drawer_and_restores_its_width(qtbot) -> None:
    from core.subtitles.model import SubtitleDocument
    from core.subtitles.postprocess import PostProcessSettings
    from subforge_app.srt_parser import Subtitle
    from gui.design_tokens import COMPACT_CONTENT_WIDTH, PANE_DEFAULT_WIDTH
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    activated = []
    page.documentActivated.connect(activated.append)
    views = tuple(_view(f"doc-{i}", rf"D:\Shows\episode-{i}.srt") for i in range(3))
    page.render_state(build_page_state(document_views=views, active_id="doc-0",
                                       document_path=views[0].path, document_total=10))
    page.preview_model.set_document(SubtitleDocument(path=views[0].path, subtitles=[
        Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text="Row")
    ]), PostProcessSettings())
    page.set_preview_visible(True)
    page.set_task_animation_enabled(False)
    page.resize(1100, 700)
    page.show()
    qtbot.waitExposed(page)

    splitter = page.pane_splitter
    assert not page.is_file_pane_collapsed()
    assert page.workspace_surface.width() >= COMPACT_CONTENT_WIDTH
    assert page.btn_toggle_file_pane.isHidden()
    assert splitter.indexOf(page.file_pane) == 0
    assert splitter.sizes()[0] == PANE_DEFAULT_WIDTH
    _drag_splitter(qtbot, splitter, 30)
    qtbot.waitUntil(lambda: splitter.sizes()[0] == PANE_DEFAULT_WIDTH + 30)

    page.resize(700, 600)
    qtbot.waitUntil(page.is_file_pane_collapsed)
    toggle = page.btn_toggle_file_pane
    assert toggle.isVisible()
    assert toggle.text() == "文件（3）"
    assert splitter.indexOf(page.file_pane) == -1
    assert not page.file_drawer.isVisible()

    # The drawer overlays the content area from the left edge of the body.
    toggle.click()
    assert page.is_file_drawer_open()
    drawer = page.file_drawer
    qtbot.waitUntil(drawer.isVisible)
    assert drawer.geometry().topLeft() == page.body_stack.geometry().topLeft()
    assert drawer.height() == page.body_stack.height()
    assert drawer.width() < page.body_stack.width()
    assert drawer.isAncestorOf(page.translation_document_list.list_widget)
    assert page.window().focusWidget() is page.translation_document_list.list_widget

    # Escape closes it and gives focus back to the toggle.
    qtbot.keyClick(page.translation_document_list.list_widget, Qt.Key_Escape)
    qtbot.waitUntil(lambda: not drawer.isVisible())
    assert not page.is_file_drawer_open()
    assert page.window().focusWidget() is toggle

    # Opening a document from the drawer closes it; checking does not.
    toggle.click()
    qtbot.waitUntil(drawer.isVisible)
    page.translation_document_list.toggle_checked("doc-2")
    assert drawer.isVisible()
    task_list = page.translation_document_list.list_widget
    rect = task_list.visualItemRect(page.translation_document_list.item_for("doc-1"))
    qtbot.mouseClick(task_list.viewport(), Qt.LeftButton, pos=QPoint(rect.left() + 120, rect.center().y()))
    assert activated == ["doc-1"]
    qtbot.waitUntil(lambda: not drawer.isVisible())

    # A click on the content area also closes it.
    toggle.click()
    qtbot.waitUntil(drawer.isVisible)
    qtbot.mouseClick(page.content_pane, Qt.LeftButton, pos=QPoint(page.content_pane.width() - 10, 10))
    qtbot.waitUntil(lambda: not drawer.isVisible())

    # Widening docks the pane again with the width the user dragged.
    toggle.click()
    qtbot.waitUntil(drawer.isVisible)
    page.resize(1100, 700)
    qtbot.waitUntil(lambda: not page.is_file_pane_collapsed())
    assert not drawer.isVisible()
    assert toggle.isHidden()
    assert splitter.indexOf(page.file_pane) == 0
    qtbot.waitUntil(lambda: splitter.sizes()[0] == PANE_DEFAULT_WIDTH + 30)
    assert page.translation_document_list.selected_document_ids() == ("doc-2",)


@pytest.mark.serial
@pytest.mark.parametrize("width", [1100, 700], ids=["docked", "drawer"])
def test_f6_cycles_panes_and_shortcuts_follow_page_visibility(qtbot, width) -> None:
    from PyQt5.QtGui import QKeySequence
    from gui.translation_workspace_model import build_page_state

    page = _page(qtbot)
    imports = []
    page.importFilesRequested.connect(lambda: imports.append(True))
    views = tuple(_view(f"doc-{i}", rf"D:\Shows\episode-{i}.srt") for i in range(2))
    page.render_state(build_page_state(document_views=views, active_id="doc-0",
                                       document_path=views[0].path, document_total=10))
    page.set_preview_visible(True)
    page.set_task_animation_enabled(False)

    shortcuts = {shortcut.key().toString(): shortcut for shortcut in page._shortcuts}
    assert set(shortcuts) == {
        "F6", "Shift+F6", QKeySequence(QKeySequence.Open).toString(),
        QKeySequence(QKeySequence.Find).toString(),
    }
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())
    page.resize(width, 600)
    page.show()
    qtbot.waitExposed(page)
    assert all(shortcut.isEnabled() for shortcut in shortcuts.values())
    assert page.is_file_pane_collapsed() == (width < 1000)

    focus = page.window().focusWidget
    files = (page.btn_toggle_file_pane if page.is_file_pane_collapsed()
             else page.translation_document_list.list_widget)
    page.preview_table.setFocus()
    shortcuts["F6"].activated.emit()
    assert focus() is page.command_stack.currentWidget()
    shortcuts["F6"].activated.emit()
    assert focus() is files
    shortcuts["F6"].activated.emit()
    assert focus() is page.preview_table
    shortcuts["Shift+F6"].activated.emit()
    assert focus() is files

    shortcuts[QKeySequence(QKeySequence.Find).toString()].activated.emit()
    assert focus() is page.translation_document_list.search_edit
    assert page.is_file_drawer_open() == page.is_file_pane_collapsed()
    if page.is_file_pane_collapsed():
        # F6 out of the open drawer closes it.
        shortcuts["F6"].activated.emit()
        assert focus() is page.preview_table
        qtbot.waitUntil(lambda: not page.file_drawer.isVisible())

    shortcuts[QKeySequence(QKeySequence.Open).toString()].activated.emit()
    assert imports == [True]
    page.hide()
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())


def test_tab_order_runs_from_import_through_list_table_and_status_bar(qtbot) -> None:
    page = _page(qtbot)
    documents = page.translation_document_list
    expected = [
        page.btn_import_subtitles, documents.search_edit, documents.btn_filter,
        documents.list_widget, page.btn_toggle_file_pane, page.translation_video_button,
        page.btn_retranslate_selected, page.btn_delete_selected,
        page.btn_preview_appearance, page.btn_export_menu, page.preview_table,
        page.log_toggle_btn, page.translation_scope_combo,
        page.btn_more_translation_actions, page.btn_translate,
    ]
    chain, widget = [], page.btn_import_subtitles
    for _ in range(400):
        if widget in expected and widget not in chain:
            chain.append(widget)
        widget = widget.nextInFocusChain()
        if widget is page.btn_import_subtitles:
            break
    assert chain == expected
