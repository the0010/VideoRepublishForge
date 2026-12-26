"""Speech workspace keyboard: F6 regions, Ctrl+O, Tab order and run focus."""

import pytest
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import QApplication

from gui.animated_visibility import set_disclosure_motion
from gui.pages.whisper_transcribe_page import WhisperTranscribePage


pytestmark = pytest.mark.serial


def _page(qtbot, monkeypatch):
    monkeypatch.setattr(WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None)
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    page.take_settings_subpages()
    return page


def _shortcuts(page):
    return {shortcut.key().toString(): shortcut for shortcut in page._shortcuts}


def _media(tmp_path, count=2):
    paths = []
    for index in range(count):
        path = tmp_path / f"Synthetic-{index}.mp4"
        path.touch()
        paths.append(str(path))
    return paths


@pytest.mark.parametrize("width", [1100, 680], ids=["docked", "drawer"])
def test_f6_cycles_list_log_and_primary_and_follows_visibility(qtbot, monkeypatch, tmp_path, width):
    page = _page(qtbot, monkeypatch)
    page._add_input_paths(_media(tmp_path), probe_metadata=False)
    shortcuts = _shortcuts(page)
    assert set(shortcuts) == {"F6", "Shift+F6", QKeySequence(QKeySequence.Open).toString()}
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())
    set_disclosure_motion(page, False)
    page.resize(width, 640)
    page.show()
    qtbot.waitExposed(page)
    QApplication.processEvents()
    assert all(shortcut.isEnabled() for shortcut in shortcuts.values())
    state = page._pane_states["task"]
    assert state["collapsed"] == (width == 680)
    files = state["toggle"] if state["collapsed"] else page.input_list

    focus = page.window().focusWidget
    page.log_area.setFocus()
    shortcuts["F6"].activated.emit()
    assert focus() is page.start_btn
    shortcuts["F6"].activated.emit()
    assert focus() is files
    shortcuts["F6"].activated.emit()
    assert focus() is page.log_area
    shortcuts["Shift+F6"].activated.emit()
    assert focus() is files

    if state["collapsed"]:
        # F6 out of the open drawer closes it and lands on the log.
        page.open_input_drawer()
        assert focus() is page.input_list
        shortcuts["F6"].activated.emit()
        assert focus() is page.log_area
        assert not state["open"]
        qtbot.waitUntil(state["drawer"].isHidden)

    # A collapsed log keeps the region reachable through its status-bar toggle.
    page._set_log_expanded(False)
    page.start_btn.setFocus()
    shortcuts["Shift+F6"].activated.emit()
    assert focus() is page.log_toggle_button

    page.hide()
    assert not any(shortcut.isEnabled() for shortcut in shortcuts.values())


def test_empty_and_text_pages_cycle_their_own_regions(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    shortcuts = _shortcuts(page)
    page.resize(1100, 640)
    page.show()
    qtbot.waitExposed(page)
    focus = page.window().focusWidget

    # Empty list: only the centered add button is reachable (start is disabled).
    shortcuts["F6"].activated.emit()
    assert focus() is page.empty_add_inputs_button
    shortcuts["F6"].activated.emit()
    assert focus() is page.empty_add_inputs_button

    media = _media(tmp_path, 1)[0]
    page.add_text_pair(media, {"text": "Complete synthetic text."})
    page._switch_subpage("text-task")
    QApplication.processEvents()
    page.text_input_list.setFocus()
    shortcuts["F6"].activated.emit()
    assert focus() is page.text_view_log_button
    shortcuts["F6"].activated.emit()
    assert focus() is page.text_start_button
    shortcuts["F6"].activated.emit()
    assert focus() is page.text_input_list


def test_ctrl_o_adds_through_the_current_subpage(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    calls = []
    monkeypatch.setattr(page, "_browse_input", lambda: calls.append("media"))
    monkeypatch.setattr(page, "_add_text_input", lambda: calls.append("text"))
    page.resize(1100, 640)
    page.show()
    qtbot.waitExposed(page)
    open_shortcut = _shortcuts(page)[QKeySequence(QKeySequence.Open).toString()]
    open_shortcut.activated.emit()
    page._switch_subpage("text-task")
    open_shortcut.activated.emit()
    # The heading button's enabled state also gates the shortcut.
    page.add_text_button.setEnabled(False)
    open_shortcut.activated.emit()
    assert calls == ["media", "text"]


def test_tab_order_runs_from_heading_through_list_log_and_status_bar(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    page._add_input_paths(_media(tmp_path), probe_metadata=False)
    page.input_list.setCurrentRow(0)
    page.input_list.item(0).setSelected(True)
    page.resize(1100, 640)
    page.show()
    qtbot.waitExposed(page)
    QApplication.processEvents()
    pivot = page.sub_navigation.items["task"]
    expected = [
        pivot, page.sub_navigation.items["text-task"], page.add_inputs_button,
        page.input_list, page.remove_inputs_button, page.clear_inputs_button,
        page.open_input_folder_button, page.show_all_logs_btn, page.clear_log_view_btn,
        page.log_area, page.log_toggle_button, page.output_edit, page.output_browse_button,
        page.retry_qwen_time_btn, page.start_btn,
    ]
    chain, widget = [], pivot
    for _ in range(600):
        if widget in expected and widget not in chain:
            chain.append(widget)
        widget = widget.nextInFocusChain()
        if widget is pivot:
            break
    assert chain == expected


def test_running_keeps_focus_on_the_current_run_command(qtbot, monkeypatch, tmp_path):
    page = _page(qtbot, monkeypatch)
    paths = _media(tmp_path, 1)
    page._add_input_paths(paths, probe_metadata=False)
    page.resize(1100, 640)
    page.show()
    qtbot.waitExposed(page)
    with qtbot.waitActive(page):
        page.activateWindow()
    page.start_btn.setFocus()
    assert page.start_btn.hasFocus()
    # A queued input is enough for the stack to swap to the stop command.
    page._pending_inputs.append(paths[0])
    page._refresh_run_buttons()
    assert page.run_command_stack.currentWidget() is page.stop_btn
    assert page.stop_btn.hasFocus()
    page._pending_inputs.clear()
    page._refresh_run_buttons()
    assert page.start_btn.hasFocus()

    # The text task's start/stop pair hands focus over the same way.
    page.add_text_pair(paths[0], {"text": "Complete synthetic text."})
    page._switch_subpage("text-task")
    QApplication.processEvents()
    page.text_start_button.setFocus()
    assert page.text_start_button.hasFocus()
    page._pending_inputs.append(paths[0])
    page._refresh_text_commands()
    assert page.text_stop_button.hasFocus()
    page._pending_inputs.clear()
    page._refresh_text_commands()
    assert page.text_start_button.hasFocus()
