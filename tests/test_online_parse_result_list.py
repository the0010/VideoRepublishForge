"""Online video explorer panes mirror the hidden combos that stay the data source."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication
from qfluentwidgets import Theme

from gui.animated_visibility import set_disclosure_motion
from gui.components.online_parse_result_list import OnlineParseResultList, OnlineTaskFilterList
from gui.components.workspace_shell import WorkspaceSurface
from gui.fluent_theme import apply_fluent_theme
from gui.online_video_queue import DownloadTaskState
from gui.pages.online_video_page import OnlineVideoPage, ParseResult
from tests.test_online_video_ui import _QueuedPage, _WhisperStub, _media_at_url


def _page(qtbot) -> OnlineVideoPage:
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    return page


def _add_results(page: OnlineVideoPage) -> tuple[str, str, str]:
    """Two parsed videos and one failure, written straight into the page's model."""
    first = ParseResult("parse-a", "https://example.test/a", state="success",
                        media=_media_at_url("https://example.test/a", "Synthetic  clip A"))
    second = ParseResult("parse-b", "https://example.test/b", state="success",
                         media=_media_at_url("https://example.test/b", "Synthetic clip B"),
                         download_state="queued")
    failed = ParseResult("parse-c", "https://example.test/c", state="error",
                         error_message="synthetic failure")
    for result in (first, second, failed):
        page._parse_results[result.result_id] = result
        page._parse_result_order.append(result.result_id)
    page._selected_result_id = first.result_id
    page._refresh_parse_results_combo()
    page._render_selected_result()
    return first.result_id, second.result_id, failed.result_id


def test_parse_view_uses_one_surface_and_hides_the_result_combo(qtbot):
    page = _page(qtbot)
    surface = page.parse_workspace_surface
    assert isinstance(surface, WorkspaceSurface)
    assert surface.isAncestorOf(page.content_splitter)
    assert page.content_splitter.widget(0) is page.parse_details_pane
    assert page.content_splitter.widget(1) is page.queue_card
    assert not isinstance(page.queue_card, WorkspaceSurface)
    assert surface.isAncestorOf(page.url_edit)
    assert surface.isAncestorOf(page.parse_result_list)
    assert page.parse_status_bar.isAncestorOf(page.status_label)
    assert page.parse_status_bar.isAncestorOf(page.parameters_button)
    assert page._media_card.isAncestorOf(page._scroll_area)
    assert page._media_card.objectName() == "onlineParseResultsCard"
    # The combo remains the only data source but is no longer laid out.
    assert page.parse_results_combo.parentWidget() is page
    assert page.parse_results_combo.isHidden()
    assert not surface.isAncestorOf(page.parse_results_combo)
    assert page.status_label.text() == "就绪"
    assert page.media_header_title.text() == "未选择解析结果"
    assert page.parse_result_list.list_widget.objectName() == "onlineParseResultList"
    page.shutdown()


def test_result_list_mirrors_combo_entries_and_echoes_the_selection(qtbot):
    page = _page(qtbot)
    first, second, failed = _add_results(page)
    results = page.parse_result_list
    combo = page.parse_results_combo
    assert results.result_ids() == tuple(combo.itemData(row) for row in range(combo.count()))
    assert results.result_ids() == (first, second, failed)
    assert results.current_result_id() == first
    assert results.count_label.text() == "3 个"
    widget = results.list_widget
    assert widget.item(0).text() == "Synthetic clip A"
    assert widget.item(0).data(Qt.UserRole + 1) == "已解析"
    assert widget.item(1).data(Qt.UserRole + 1) == "已解析 · 已加入下载队列"
    assert widget.item(2).data(Qt.UserRole + 1) == "解析失败"
    assert page.btn_toggle_parse_pane.text() == "链接与结果（3）"
    assert page.media_header_title.text() == "Synthetic clip A"
    assert page.media_header_meta.text() == page.duration_label.text()

    # A user choice in the list is forwarded to the combo and its handler.
    activated = []
    results.resultActivated.connect(activated.append)
    widget.setCurrentRow(1)
    assert activated == [second]
    assert combo.currentData() == second
    assert page._selected_result_id == second
    assert page.title_label.text() == "Synthetic clip B"

    # Changing the combo directly (as older callers do) is echoed in the list.
    combo.setCurrentIndex(combo.findData(failed))
    assert results.current_result_id() == failed
    assert page.media_header_title.text() == "https://example.test/c"
    assert page.media_header_meta.text() == "解析失败"
    assert "synthetic failure" in page.selected_result_message.text()
    assert not page.parameters_button.isEnabled()

    # A rebuild keeps the current row on the selected result without emitting.
    activated.clear()
    page._refresh_parse_results_combo()
    assert activated == []
    assert results.current_result_id() == failed
    page.shutdown()


def test_set_entries_and_set_current_never_emit(qtbot):
    results = OnlineParseResultList()
    qtbot.addWidget(results)
    activated = []
    results.resultActivated.connect(activated.append)
    results.set_entries([("a", "A", "已解析"), ("b", "B", "解析中")])
    results.set_current("b")
    results.set_current(None)
    assert activated == []
    assert results.current_result_id() is None
    results.set_entries([])
    assert results.count_label.text() == ""


def test_state_filter_list_drives_the_hidden_combo_and_counts_tasks(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    combo = page.task_filter_combo
    filters = page.task_filter_list
    widget = filters.list_widget
    assert widget.objectName() == "onlineTaskFilterList"
    assert combo.parentWidget() is page and combo.isHidden()
    assert [widget.item(row).text() for row in range(widget.count())] == [
        "全部", "下载中", "等待中", "已暂停 / 可续传", "已完成", "失败", "已取消",
    ]
    assert [filters.count_at(row) for row in range(widget.count())] == [0] * 7
    assert page.empty_tasks_label.text() == "暂无下载任务"

    done = harness.submit("A", "queue", media=_media_at_url("https://example.test/a", "Clip A"))
    harness.complete(done, "A")
    paused = harness.submit("B", "queue", media=_media_at_url("https://example.test/b", "Clip B"))
    page.queue.pause(paused)
    harness.submit("C", "queue", media=_media_at_url("https://example.test/c", "Clip C"))
    page._refresh_queue_summary()
    counts = page.queue.counts()
    assert filters.count_at(0) == 3
    assert filters.count_at(1) == counts[DownloadTaskState.RUNNING]
    assert filters.count_at(2) == counts[DownloadTaskState.QUEUED]
    assert filters.count_at(3) == counts[DownloadTaskState.PAUSED] + counts[DownloadTaskState.SUSPENDED]
    assert filters.count_at(4) == 1
    assert filters.count_at(5) == filters.count_at(6) == 0

    # A row click goes through the combo, which filters the task rows.
    widget.setCurrentRow(4)
    assert combo.currentData() == "completed"
    visible = [task_id for task_id, row in page._task_rows.items() if not row.isHidden()]
    assert visible == [done]
    assert page.btn_toggle_queue_pane.text() == "已完成（1）"
    # A programmatic combo change moves the list's current row.
    combo.setCurrentIndex(0)
    assert widget.currentRow() == 0
    assert sum(not row.isHidden() for row in page._task_rows.values()) == 3
    assert page.btn_toggle_queue_pane.text() == "全部（3）"
    page.shutdown()


def test_filter_list_helpers_never_emit(qtbot):
    filters = OnlineTaskFilterList()
    qtbot.addWidget(filters)
    rows = []
    filters.rowActivated.connect(rows.append)
    filters.set_labels(["全部", "下载中"])
    filters.set_counts([5, 2])
    filters.set_current_row(1)
    assert rows == []
    assert filters.count_at(0) == 5
    assert filters.list_widget.item(1).toolTip() == "下载中：2 项"


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_three_columns_fold_without_losing_results_or_queue_state(qtbot, tmp_path: Path, theme):
    apply_fluent_theme(QApplication.instance(), theme)
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    first, second, _failed = _add_results(page)
    task_id = harness.submit("A", "queue", media=_media_at_url("https://example.test/a", "Clip A"))
    page.url_edit.setText("https://example.test/next")
    page._task_rows[task_id].selection_checkbox.setChecked(True)
    page.show_view("parse")
    page.resize(620, 600)
    page.show()
    qtbot.waitExposed(page)
    QApplication.processEvents()
    # The source drawer and the hidden queue never force the window wider.
    assert page.width() == 620
    assert page.is_pane_collapsed("parse") and page.is_pane_collapsed("queue")
    assert page.btn_toggle_parse_pane.isVisible()
    assert not page.source_pane.isVisible()
    assert page.parameters_button.isVisible()

    # Opening animates; turning on reduced motion finishes the slide at once.
    page.open_parse_drawer()
    state = page._pane_states["parse"]
    assert state["animation"].state() == state["animation"].Running
    set_disclosure_motion(page, False)
    assert state["animation"].state() == state["animation"].Stopped
    assert page.parse_drawer.pos() == page.parse_pane_splitter.pos()
    assert page.url_edit.isVisible()
    assert page.parse_result_list.list_widget.hasFocus()
    widget = page.parse_result_list.list_widget
    qtbot.mouseClick(widget.viewport(), Qt.LeftButton, pos=widget.visualItemRect(widget.item(1)).center())
    assert page._selected_result_id == second
    assert not page.is_pane_drawer_open("parse")
    assert page.parse_drawer.isHidden()
    page.open_parse_drawer()
    qtbot.keyClick(widget, Qt.Key_Escape)
    assert not page.is_pane_drawer_open("parse")
    assert page.btn_toggle_parse_pane.hasFocus()

    page.show_view("queue")
    QApplication.processEvents()
    assert page.btn_toggle_queue_pane.isVisible()
    page.open_queue_drawer()
    filters = page.task_filter_list.list_widget
    assert filters.hasFocus()
    qtbot.mouseClick(filters.viewport(), Qt.LeftButton, pos=filters.visualItemRect(filters.item(4)).center())
    assert page.task_filter_combo.currentData() == "completed"
    assert not page.is_pane_drawer_open("queue")
    assert page.empty_tasks_label.isVisible()

    page.task_filter_combo.setCurrentIndex(0)
    page.task_search_edit.setText("Clip")
    page.resize(1680, 850)
    QApplication.processEvents()
    assert page.width() == 1680
    assert page._content_side_by_side, (
        page.content_splitter.width(), page.parse_pane_splitter.sizes(),
        page.parse_pane_splitter.width(), page.source_pane.width(),
    )
    assert page.view_navigation.isHidden()
    assert page.source_pane.isVisible()
    assert page.parse_details_pane.isVisible() and page.queue_card.isVisible()
    source_right = page.source_pane.mapTo(page, page.source_pane.rect().topRight()).x()
    details_left = page._media_card.mapTo(page, page._media_card.rect().topLeft()).x()
    details_right = page._media_card.mapTo(page, page._media_card.rect().topRight()).x()
    queue_left = page.queue_card.mapTo(page, page.queue_card.rect().topLeft()).x()
    assert source_right < details_left < details_right < queue_left
    assert page.parse_status_bar.isAncestorOf(page.parameters_button)
    assert page.queue_status_bar.isAncestorOf(page.queue_actions_button)
    capture_dir = os.environ.get("VRF_UI_CAPTURE_DIR")
    if capture_dir:
        target = Path(capture_dir)
        assert target.is_absolute()
        target.mkdir(parents=True, exist_ok=True)
        assert page.grab().save(str(target / f"online-three-columns-{theme.value}.png"))
    # Choosing either region in the wide layout leaves all three columns visible.
    for route in ("queue", "parse"):
        page.show_view(route)
        QApplication.processEvents()
        assert page.parse_details_pane.isVisible() and page.queue_card.isVisible()
    assert not page.is_pane_collapsed("parse")
    assert page.parse_pane_splitter.widget(0) is page.source_pane
    assert page.is_pane_collapsed("queue")
    assert page.btn_toggle_queue_pane.isVisible()
    page.resize(620, 600)
    QApplication.processEvents()
    assert page.width() == 620
    assert not page._content_side_by_side
    assert page.view_navigation.isVisible()
    page.show_view("queue")
    assert page.queue_card.isVisible() and not page.parse_details_pane.isVisible()
    page.open_parse_drawer()
    page._on_parse_result_activated(second)
    assert page.parse_details_pane.isVisible() and not page.queue_card.isVisible()
    page.resize(1680, 850)
    QApplication.processEvents()
    assert page.url_edit.isVisible() and page.parse_button.isVisible()
    assert page.url_edit.text() == "https://example.test/next"
    assert page.task_search_edit.text() == "Clip"
    assert page._selected_task_ids == {task_id}
    assert page._task_rows[task_id].selection_checkbox.isChecked()
    assert page._selected_result_id == second
    assert page.parse_result_list.current_result_id() == second
    page.shutdown()
