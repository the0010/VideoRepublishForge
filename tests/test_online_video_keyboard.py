"""Online video keyboard regions, view-specific shortcuts and Tab order."""

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence

from gui.animated_visibility import set_disclosure_motion
from gui.pages.online_video_page import OnlineVideoPage, ParseResult
from tests.test_online_video_ui import _WhisperStub, _media_at_url


pytestmark = pytest.mark.serial


@pytest.fixture
def page(qtbot):
    widget = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(widget)
    set_disclosure_motion(widget, False)
    yield widget
    widget.shutdown()


def _show_page(qtbot, page, width=1100):
    page.show()
    qtbot.waitExposed(page)
    page.resize(width, 600 if width == 680 else 760)
    qtbot.wait(50)
    with qtbot.waitActive(page):
        page.activateWindow()


def _shortcuts(page):
    return {shortcut.key().toString(): shortcut for shortcut in page._shortcuts}


def _add_results(page):
    for index in range(2):
        url = f"https://example.test/{index}"
        result = ParseResult(f"parse-{index}", url, state="success",
                             media=_media_at_url(url, f"Synthetic clip {index}"))
        page._parse_results[result.result_id] = result
        page._parse_result_order.append(result.result_id)
    page._selected_result_id = page._parse_result_order[0]
    page._refresh_parse_results_combo()
    page._render_selected_result()


def _wait_focus(qtbot, widget):
    qtbot.waitUntil(lambda: widget.hasFocus(), timeout=1000)


def test_shortcuts_registered_and_follow_visibility(qtbot, page):
    shortcuts = _shortcuts(page)
    assert set(shortcuts) == {"F6", "Shift+F6", "Ctrl+L", QKeySequence(QKeySequence.Find).toString()}
    assert all(shortcut.context() == Qt.WindowShortcut for shortcut in shortcuts.values())
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())
    _show_page(qtbot, page)
    assert all(shortcut.isEnabled() for shortcut in shortcuts.values())
    page.hide()
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())
    page.show()
    qtbot.waitExposed(page)
    assert all(shortcut.isEnabled() for shortcut in shortcuts.values())


@pytest.mark.parametrize("width", [1100, 680], ids=["docked", "drawer"])
def test_f6_cycles_parse_regions(qtbot, page, width):
    _add_results(page)
    _show_page(qtbot, page, width)
    assert page.is_pane_collapsed("parse") == (width == 680)
    left = page.btn_toggle_parse_pane if width == 680 else page.parse_result_list
    assert page.parameters_button.isEnabled()
    page.view_navigation.items["parse"].setFocus()
    for target in (left, page._scroll_area, page.parameters_button, left):
        page.cycle_focus(1)
        _wait_focus(qtbot, target)
    for target in (page.parameters_button, page._scroll_area, left):
        page.cycle_focus(-1)
        _wait_focus(qtbot, target)
    if width == 680:
        # The URL editor is also in region zero while its drawer is open.
        page.open_parse_drawer()
        page.url_edit.setFocus()
        _wait_focus(qtbot, page.url_edit)
        _shortcuts(page)["F6"].activated.emit()
        _wait_focus(qtbot, page._scroll_area)
        assert not page.is_pane_drawer_open("parse")
        assert page.parse_drawer.isHidden()
    else:
        left.setFocus()
        _wait_focus(qtbot, left.list_widget)
        qtbot.keyClick(left.list_widget, Qt.Key_Down)
        assert page._selected_result_id == page._parse_result_order[1]


@pytest.mark.parametrize("width", [1100, 680], ids=["docked", "drawer"])
def test_f6_cycles_queue_regions(qtbot, page, width):
    _show_page(qtbot, page, width)
    page.show_view("queue")
    assert page.is_pane_collapsed("queue")
    left = page.btn_toggle_queue_pane
    assert not page.clear_finished_button.isEnabled()
    page.view_navigation.items["queue"].setFocus()
    for target in (left, page.task_search_edit, page.queue_actions_button, left):
        page.cycle_focus(1)
        _wait_focus(qtbot, target)
    for target in (page.queue_actions_button, page.task_search_edit, left):
        page.cycle_focus(-1)
        _wait_focus(qtbot, target)
    if width == 680:
        page.open_queue_drawer()
        _wait_focus(qtbot, page.task_filter_list.list_widget)
        page.cycle_focus(1)
        _wait_focus(qtbot, page.task_search_edit)
        assert not page.is_pane_drawer_open("queue")
        assert page.queue_drawer.isHidden()
    else:
        page.open_queue_drawer()
        _wait_focus(qtbot, page.task_filter_list.list_widget)
        qtbot.keyClick(page.task_filter_list.list_widget, Qt.Key_Down)
        assert page.task_filter_combo.currentData() == "running"


@pytest.mark.parametrize("width", [1100, 680], ids=["docked", "drawer"])
def test_ctrl_l_focuses_url_edit(qtbot, page, width):
    _show_page(qtbot, page, width)
    shortcut = _shortcuts(page)["Ctrl+L"]
    shortcut.activated.emit()
    _wait_focus(qtbot, page.url_edit)
    assert page.is_pane_drawer_open("parse") == (width == 680)
    page.show_view("queue")
    page.task_search_edit.setFocus()
    _wait_focus(qtbot, page.task_search_edit)
    shortcut.activated.emit()
    _wait_focus(qtbot, page.url_edit)
    assert page.is_pane_drawer_open("parse") == (width == 680)
    assert page.queue_card.isVisible()


def test_ctrl_f_focuses_search_only_in_queue(qtbot, page):
    _show_page(qtbot, page)
    page.url_edit.setFocus()
    _wait_focus(qtbot, page.url_edit)
    shortcut = _shortcuts(page)[QKeySequence(QKeySequence.Find).toString()]
    shortcut.activated.emit()
    _wait_focus(qtbot, page.url_edit)
    assert not page.task_search_edit.hasFocus()
    page.show_view("queue")
    page.task_search_edit.setText("Synthetic query")
    page.queue_actions_button.setFocus()
    shortcut.activated.emit()
    _wait_focus(qtbot, page.task_search_edit)
    assert page.task_search_edit.selectedText() == "Synthetic query"


def test_empty_parse_uses_url_and_skips_disabled_commands(qtbot, page):
    _show_page(qtbot, page)
    assert not page.parameters_button.isEnabled()
    page.view_navigation.items["parse"].setFocus()
    for target in (page.url_edit, page._scroll_area, page.parse_button):
        page.cycle_focus(1)
        _wait_focus(qtbot, target)
    page.parse_button.setEnabled(False)
    page._scroll_area.setFocus()
    page.cycle_focus(1)
    _wait_focus(qtbot, page.url_edit)


def test_tab_order_runs_from_navigation_through_each_view(qtbot, page):
    _add_results(page)
    _show_page(qtbot, page)
    pivot = page.view_navigation.items["parse"]
    expected = [
        pivot, page.view_navigation.items["queue"], page.btn_toggle_parse_pane,
        page.url_edit, page.add_urls_button, page.replace_urls_button, page.parse_button,
        page.parse_result_list.list_widget, page._scroll_area, page.parameters_button,
        page.btn_toggle_queue_pane, page.task_filter_list.list_widget, page.task_search_edit,
        page.task_sort_combo, page.select_visible_tasks_button, page.deselect_tasks_button,
        page.batch_start_button, page.batch_pause_button, page.selection_actions_button,
        page.queue_scroll, page.clear_finished_button, page.queue_actions_button,
    ]
    chain, widget = [], pivot
    for _ in range(600):
        if widget in expected and widget not in chain:
            chain.append(widget)
        widget = widget.nextInFocusChain()
        if widget is pivot:
            break
    assert chain == expected
