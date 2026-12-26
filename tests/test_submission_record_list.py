"""The submission page's record list mirrors the hidden record selector."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtWidgets import QApplication

from gui.components.submission_record_list import EMPTY_TEXT, SubmissionRecordList
from gui.components.workspace_shell import WorkspaceSurface
from tests.test_video_form_page import _online_meta, _page


def _entries(page):
    return page.record_list.entries()


def test_record_list_mirrors_selector_entries_and_splits_prefixes(qtbot, tmp_path) -> None:
    page = _page(qtbot)
    assert page.record_list.count() == 0
    assert page.btn_toggle_record_pane.text() == "稿件（0）"
    assert page.archive_selector.isHidden()
    assert page.archive_selector_hint.isHidden()
    assert page.record_list.list_widget.toolTip() == page.archive_selector_hint.text()
    assert page.record_list.isAncestorOf(page.remove_archive_profile_button)

    first = page.record_metadata(
        _online_meta(key="a", source_url="https://example.test/a", title="First")
    )
    second = page.record_metadata(
        _online_meta(key="b", source_url="https://example.test/b", title="Second")
    )
    video = tmp_path / "episode03.mp4"
    video.write_bytes(b"video")
    third = page.record_local_source(str(video))

    selector = page.archive_selector
    assert page.record_list.record_ids() == tuple(
        selector.itemData(index) for index in range(selector.count())
    )
    assert page.record_list.count() == 3
    assert page.btn_toggle_record_pane.text() == "稿件（3）"
    assert page.record_list.count_label.text() == "3"
    titles = {record_id: (title, subtitle) for record_id, title, subtitle in _entries(page)}
    assert titles[first.record_id][0] == "First"
    assert titles[second.record_id][0] == "Second"
    third_subtitle = Path(third.upload_selection.video_path).name
    assert titles[third.record_id][1] == third_subtitle
    assert page.record_list.current_record_id() == page.session.current_record_id

    # 「草稿 · 」「失败任务 · 」前缀移到第二行，标题只留名称。
    selector.blockSignals(True)
    selector.setItemText(selector.findData(first.record_id), "草稿 · First")
    selector.setItemText(selector.findData(second.record_id), "失败任务 · Second")
    selector.blockSignals(False)
    page._sync_record_list()
    titles = {record_id: (title, subtitle) for record_id, title, subtitle in _entries(page)}
    assert titles[first.record_id] == ("First", "草稿")
    assert titles[second.record_id] == ("Second", "失败任务")


def test_record_list_activation_drives_the_selector_without_loops(qtbot) -> None:
    page = _page(qtbot)
    first = page.record_metadata(
        _online_meta(key="a", source_url="https://example.test/a", title="First")
    )
    second = page.record_metadata(
        _online_meta(key="b", source_url="https://example.test/b", title="Second")
    )
    assert page.session.current_record_id == first.record_id
    selections: list[int] = []
    page.archive_selector.currentIndexChanged.connect(selections.append)
    activations: list[str] = []
    page.record_list.recordActivated.connect(activations.append)

    page.record_list.activate(second.record_id)
    assert activations == [second.record_id]
    assert page.session.current_record_id == second.record_id
    assert page.archive_selector.currentData() == second.record_id
    assert page.record_list.current_record_id() == second.record_id
    # 选择器重建（_switching_record 期间）只同步列表，不再反向触发切换。
    assert selections == [page.archive_selector.findData(second.record_id)]

    # 再次激活当前稿件不会重复切换。
    page.record_list.activate(second.record_id)
    assert selections == [page.archive_selector.findData(second.record_id)]

    # set_current 只标记，不发信号。
    page.record_list.set_current(first.record_id)
    assert activations == [second.record_id, second.record_id]
    assert page.session.current_record_id == second.record_id


def test_record_list_follows_selector_enabled_state(qtbot) -> None:
    page = _page(qtbot)
    page.record_metadata(_online_meta(key="a", source_url="https://example.test/a", title="First"))
    other = page.record_metadata(
        _online_meta(key="b", source_url="https://example.test/b", title="Second")
    )
    assert page.record_list.list_widget.isEnabled()

    # 提交校验期间选择器被单独禁用，列表跟着禁用，激活不再切换稿件。
    page.archive_selector.setEnabled(False)
    assert not page.record_list.list_widget.isEnabled()
    activations: list[str] = []
    page.record_list.recordActivated.connect(activations.append)
    page.record_list.activate(other.record_id)
    assert activations == []

    page.archive_selector.setEnabled(True)
    assert page.record_list.list_widget.isEnabled()
    page._submission_busy = True
    page._refresh_archive_profile_selector()
    assert not page.record_list.list_widget.isEnabled()
    page._submission_busy = False
    page._refresh_archive_profile_selector()
    assert page.record_list.list_widget.isEnabled()


@pytest.mark.serial
def test_record_list_click_and_keys_activate_rows(qtbot) -> None:
    widget = SubmissionRecordList()
    qtbot.addWidget(widget)
    widget.resize(260, 300)
    widget.set_entries([("a", "First", "草稿"), ("b", "Second", "episode02.mp4")])
    widget.set_current("a")
    widget.show()
    qtbot.waitExposed(widget)
    activated: list[str] = []
    widget.recordActivated.connect(activated.append)

    view = widget.list_widget
    rect = view.visualItemRect(view.item(1))
    qtbot.mouseClick(view.viewport(), Qt.LeftButton, pos=rect.center())
    assert activated == ["b"]
    # 方向键只移动焦点，回车才切换稿件。
    view.setCurrentItem(view.item(0))
    qtbot.keyClick(view, Qt.Key_Down)
    assert activated == ["b"]
    qtbot.keyClick(view, Qt.Key_Return)
    assert activated == ["b", "b"]
    assert widget.current_record_id() == "a"

    # 同样的条目不重建行。
    first_item = view.item(0)
    widget.set_entries([("a", "First", "草稿"), ("b", "Second", "episode02.mp4")])
    assert view.item(0) is first_item
    widget.set_entries([])
    assert widget.count() == 0
    assert widget.current_record_id() is None
    # 空列表画一行提示；只确认绘制路径可用。
    assert not view.viewport().grab().isNull()
    assert EMPTY_TEXT.startswith("暂无稿件")


def test_queue_view_and_summary_follow_the_queue(qtbot) -> None:
    page = _page(qtbot)
    assert page.current_view() == "edit"
    assert page.view_navigation.items["queue"].text() == "投稿队列 · 0"
    assert page.empty_queue_label.text() == "暂无投稿任务"
    # 投稿队列与稿件内容共用一层工作区表面，宽时并排、窄时由页头切换。
    assert not isinstance(page.queue_card, WorkspaceSurface)
    assert page.workspace_surface.isAncestorOf(page.queue_card)
    assert page.content_splitter.widget(0) is page.content_pane
    assert page.content_splitter.widget(1) is page.queue_card
    assert page.queue_card.isAncestorOf(page.queue_container)
    assert page.queue_card.isAncestorOf(page.clear_finished_button)
    assert page.content_pane.isAncestorOf(page.operations_card)

    page._update_content_mode(600)
    assert not page.is_queue_side_by_side()
    assert not page.view_navigation.isHidden()
    page.show_view("queue")
    assert page.current_view() == "queue"
    assert not page.queue_card.isHidden() and page.content_pane.isHidden()
    page.show_view("edit")
    assert page.current_view() == "edit"
    assert page.queue_card.isHidden() and not page.content_pane.isHidden()
    page._update_content_mode(1200)
    assert page.is_queue_side_by_side()
    assert page.view_navigation.isHidden()
    assert not page.queue_card.isHidden() and not page.content_pane.isHidden()
    assert page.workspace_surface.isAncestorOf(page.operations_card)
    assert page.workspace_surface.isAncestorOf(page.scroll_area)


@pytest.mark.serial
def test_record_drawer_opens_in_narrow_pages_and_closes_after_choice(qtbot) -> None:
    page = _page(qtbot)
    first = page.record_metadata(
        _online_meta(key="a", source_url="https://example.test/a", title="First")
    )
    second = page.record_metadata(
        _online_meta(key="b", source_url="https://example.test/b", title="Second")
    )
    # 减少动态效果：抽屉开合立即到位。
    page.setProperty("reduceDisclosureMotion", True)
    page.resize(1300, 760)
    page.show()
    qtbot.waitExposed(page)
    QApplication.processEvents()
    assert not page.is_record_pane_collapsed()
    assert page.btn_toggle_record_pane.isHidden()
    assert page.record_splitter.indexOf(page.record_pane) == 0

    page.resize(760, 760)
    qtbot.waitUntil(page.is_record_pane_collapsed)
    assert page.btn_toggle_record_pane.isVisible()
    assert page.btn_toggle_record_pane.text() == "稿件（2）"
    assert page.record_drawer.isAncestorOf(page.record_pane)

    page.btn_toggle_record_pane.click()
    assert page.is_record_drawer_open()
    assert page.record_drawer.isVisible()
    assert page.record_drawer.pos() == page.record_splitter.pos()

    page.record_list.activate(second.record_id)
    assert page.session.current_record_id == second.record_id
    assert not page.is_record_drawer_open()
    assert page.record_drawer.isHidden()

    page.open_record_drawer()
    qtbot.keyClick(page.record_list.list_widget, Qt.Key_Escape)
    assert not page.is_record_drawer_open()

    page.resize(1300, 760)
    qtbot.waitUntil(lambda: not page.is_record_pane_collapsed())
    assert page.record_splitter.indexOf(page.record_pane) == 0
    assert page.btn_toggle_record_pane.isHidden()
    assert page.record_pane.width() >= 220
    origin = page.record_pane.mapTo(page.workspace_surface, QPoint(0, 0))
    assert origin.x() <= 2
    assert page.session.current_record_id != first.record_id
