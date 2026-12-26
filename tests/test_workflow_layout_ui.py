"""Workflow commands stay reachable at desktop and minimum window sizes."""

from dataclasses import replace
import os
from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, QRect, Qt
from PyQt5.QtWidgets import QApplication, QScrollArea
from qfluentwidgets import Theme

from gui.fluent_theme import set_fluent_theme
from gui.main_window import MainWindow
from tests.test_window_backdrop_ui import backdrop_ui, _show
from tests.test_online_video_queue import _FakeDownloadWorker, _ServiceStub
from tests.test_online_video_ui import _media


pytestmark = pytest.mark.serial


def _inside(widget, parent):
    origin = widget.mapTo(parent, QPoint(0, 0))
    return widget.isVisible() and parent.rect().contains(widget.rect().translated(origin))


def _capture(window, name):
    configured = os.environ.get("VRF_UI_CAPTURE_DIR")
    if configured:
        target = Path(configured)
        assert target.is_absolute()
        target.mkdir(parents=True, exist_ok=True)
        assert window.grab().save(str(target / f"workflow-{name}.png"))


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_workflow_commands_and_field_navigation_at_two_window_sizes(
    qtbot, monkeypatch, tmp_path, backdrop_ui, dark
):
    window = MainWindow()
    _show(qtbot, window)
    set_fluent_theme(Theme.DARK if dark else Theme.LIGHT)
    source = tmp_path / "Quiet City.en.srt"
    source.write_text(
        "\n\n".join(
            f"{index}\n00:00:{(index - 1) * 2:02d},000 --> "
            f"00:00:{index * 2:02d},000\nQuiet streets {index}."
            for index in range(1, 7)
        ) + "\n",
        encoding="utf-8",
    )
    window.translation_controller._import_subtitle_paths([str(source)], activate=True)
    qtbot.waitUntil(lambda: window.translation_controller._document is not None and len(window.translation_controller._document.subtitles) == 6)
    window.workspace_page.preview_table.selectRow(0)
    online = window.online_video_page
    online.queue._worker_factory = lambda task: _FakeDownloadWorker(task, [])
    online._on_parse_completed(_media())
    for index in range(8):
        media = replace(_media(), media_id=f"clip-{index}",
                        source_url=f"https://example.test/clip-{index}", title=f"Quiet City · {index}")
        from media_source.models import DownloadSelection
        online.queue.submit(_ServiceStub(), media, DownloadSelection("video", "audio", "mp4"),
                            str(tmp_path), f"Quiet City {index}", "queue")
    online._on_task_selected(next(iter(online._task_rows)), True)
    transcribe = window.whisper_transcribe_page
    transcribe._add_input_paths([str(tmp_path / f"clip-{i}.wav") for i in range(3)], probe_metadata=False)
    transcribe.input_list.item(1).setSelected(True)
    submission = window.bili_upload_page

    for width, height in ((1200, 850), (800, 620)):
        window.resize(width, height)
        QApplication.processEvents()
        assert window.width() == width
        for name, page in (("translation", window.workspace_page), ("transcription", transcribe),
                           ("parse", online), ("download-queue", online), ("submission", submission)):
            window.switchTo(page)
            window.stackedWidget.finishTransition()
            if page is online:
                online.show_view("queue" if name == "download-queue" else "parse")
            QApplication.processEvents()
            if name == "translation":
                assert _inside(window.workspace_page.translation_scope_combo, page)
                assert _inside(page.command_stack, page)
                assert _inside(window.workspace_page.btn_retranslate_selected, page.content_pane)
                assert _inside(window.workspace_page.btn_delete_selected, page.content_pane)
                assert window.workspace_page.preview_table.selected_rows() == [0]
                assert window.workspace_page.btn_retranslate_selected.isEnabled()
                more_actions = window.workspace_page.btn_more_translation_actions.menu().actions()
                assert page.action_cleanup_completed in more_actions
                assert page.log_drawer.isHidden()
                assert not window.workspace_page.log_text.isVisible()
                table = window.workspace_page.preview_table
                table.verticalScrollBar().setValue(0)
                # Plan targets: header plus 5 rows at 800x620, 9 rows at 1200x850.
                assert _inside(table.horizontalHeader(), table)
                target_rows = min(5 if width == 800 else 9, table.model().rowCount())
                first_rows = [
                    table.visualRect(table.model().index(row, 0))
                    for row in range(target_rows)
                ]
                assert all(
                    not rect.isEmpty() and table.viewport().rect().contains(rect)
                    for rect in first_rows
                )

                # 800 px folds the file pane into a drawer; 1200 px keeps it docked.
                documents = page.translation_document_list
                assert page.is_file_pane_collapsed() == (width == 800)
                if page.is_file_pane_collapsed():
                    assert _inside(page.btn_toggle_file_pane, page.content_pane)
                    page.open_file_drawer()
                    qtbot.waitUntil(lambda: page.file_drawer.pos() == page.body_stack.pos())
                assert _inside(documents.list_widget, page.file_pane)
                assert documents.batch_bar.isHidden()

                # Checking a document shows the batch bar inside the file pane
                # without pushing the status bar's primary command away.
                document_id = documents.document_ids[0]
                documents.toggle_checked(document_id)
                qtbot.waitUntil(lambda: _inside(documents.btn_continue, page.file_pane))
                assert _inside(page.command_stack, page)
                documents.toggle_checked(document_id)
                qtbot.waitUntil(documents.batch_bar.isHidden)
                assert _inside(page.command_stack, page)
                page.close_file_drawer(animated=False)
            elif name == "transcription":
                assert _inside(transcribe.start_btn, page)
                assert transcribe.start_btn.text() == "转录选中 1 个文件"
                # Logs are the right pane's primary content and start expanded.
                assert not transcribe.log_area.isHidden()
                assert transcribe.log_area.height() >= 48
                assert _inside(transcribe.log_area, transcribe.input_content_pane)
                transcribe.log_toggle_button.click()
                qtbot.waitUntil(transcribe.log_area.isHidden)
                assert _inside(transcribe.log_collapsed_label, transcribe.input_content_pane)
                assert window.height() == height
                assert _inside(transcribe.start_btn, page)
                _capture(window, f"transcription-collapsed-log-{'dark' if dark else 'light'}-{width}")
                transcribe.log_toggle_button.click()
                qtbot.waitUntil(lambda: transcribe.log_area._height_transition.animation.state()
                                == transcribe.log_area._height_transition.animation.Stopped)
                assert _inside(transcribe.log_area, page)
                assert transcribe._pane_states["task"]["collapsed"] == (width == 800)
                if width == 800:
                    transcribe.open_input_drawer()
                    qtbot.waitUntil(lambda: transcribe.input_drawer.pos() == transcribe.input_body_stack.pos())
                assert _inside(transcribe.input_list, transcribe.input_card)
                transcribe.close_input_drawer(animated=False)
                _capture(window, f"transcription-log-{'dark' if dark else 'light'}-{width}")
            elif name == "parse":
                # 800 px folds the link pane into a drawer; 1200 px keeps it docked.
                assert online.is_pane_collapsed("parse") == (width == 800)
                if width == 800:
                    assert _inside(online.btn_toggle_parse_pane, page)
                    online.open_parse_drawer()
                    qtbot.waitUntil(lambda: online.parse_drawer.pos()
                                    == online.parse_pane_splitter.pos())
                assert _inside(online.parse_button, page)
                assert _inside(online.parameters_button, page)
                online._scroll_area.verticalScrollBar().setValue(100000)
                assert _inside(online.parse_button, page)
                assert _inside(online.parameters_button, page)
                online.close_parse_drawer(animated=False)
            elif name == "download-queue":
                online.queue_scroll.verticalScrollBar().setValue(100000)
                QApplication.processEvents()
                for command in (online.task_search_edit, online.queue_actions_button,
                                online.clear_finished_button,
                                online.batch_start_button, online.selection_actions_button):
                    assert _inside(command, page)
                assert online.queue_scroll.verticalScrollBar().maximum() > 0
            else:
                # 800 px 时稿件列表收进抽屉；1200 px 时停靠在左侧。
                assert submission.is_record_pane_collapsed() == (width == 800)
                if submission.is_record_pane_collapsed():
                    assert _inside(submission.btn_toggle_record_pane, submission.content_pane)
                    submission.open_record_drawer()
                    qtbot.waitUntil(lambda: submission.record_drawer.pos()
                                    == submission.record_splitter.pos())
                    assert _inside(submission.record_list.list_widget, submission.record_drawer)
                    submission.close_record_drawer(animated=False)
                else:
                    assert _inside(submission.record_list.list_widget, submission.record_pane)
                footer_origin = submission.operations_card.mapTo(page, QPoint(0, 0))
                submission.scroll_area.verticalScrollBar().setValue(100000)
                QApplication.processEvents()
                assert submission.operations_card.mapTo(page, QPoint(0, 0)) == footer_origin
                assert _inside(submission.submit_button, page)
                assert _inside(submission.save_draft_button, page)
                assert _inside(submission.locate_issue_button, page)
                targets = submission.archive_form.validation_targets()
                target = targets[submission._validation_target_index % len(targets)]
                submission.locate_issue_button.click()
                QApplication.processEvents()
                _capture(window, f"submission-focus-{'dark' if dark else 'light'}-{width}")
                viewport = submission.scroll_area.viewport()
                assert _inside(target, viewport), (
                    width, target.mapTo(viewport, QPoint(0, 0)), target.size(), viewport.size(),
                    [widget.objectName() for widget in submission.archive_form.validation_targets()],
                    submission._validation_target_index,
                )
                assert target.hasFocus()
            _capture(window, f"{name}-{'dark' if dark else 'light'}-{width}")
    # With no objects, the two panes merge into one centered import action.
    transcribe._clear_inputs()
    window.switchTo(transcribe)
    window.stackedWidget.finishTransition()
    assert transcribe.input_body_stack.currentWidget() is transcribe._pane_states["task"]["empty"]
    assert _inside(transcribe.empty_add_inputs_button, transcribe)
    assert _inside(transcribe.start_btn, transcribe)
    assert window.width() == 800
    assert window.height() == 620
    assert not transcribe.start_btn.isEnabled()
    _capture(window, f"transcription-empty-{'dark' if dark else 'light'}-800")
    window.close()
    QApplication.processEvents()


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_settings_categories_fit_and_remain_reachable(qtbot, backdrop_ui, dark):
    window = MainWindow()
    _show(qtbot, window)
    set_fluent_theme(Theme.DARK if dark else Theme.LIGHT)
    window.reduce_motion_switch.setChecked(True)
    settings = window.settings_page
    window.switchTo(settings)
    window.stackedWidget.finishTransition()

    from gui.pages.settings_page import NAV_GROUPS

    keys = tuple(key for _, specs in NAV_GROUPS for key, _, _ in specs)
    assert tuple(settings.navigation.items) == keys

    theme_name = "dark" if dark else "light"
    for width, height in ((1200, 850), (800, 620)):
        window.resize(width, height)
        QApplication.processEvents()
        for key in keys:
            settings.show_route(key)
            QApplication.processEvents()
            qtbot.waitUntil(
                lambda: settings.stack.currentWidget().objectName() == key
                and settings.navigation.is_route_visible(key)
            )

            page = settings.stack.currentWidget()
            assert page.isVisible()
            assert page.width() <= settings.stack.width()
            if isinstance(page, QScrollArea):
                assert page.horizontalScrollBar().maximum() == 0, (key, width)
                assert page.widget().width() <= page.viewport().width()
            if key == "terms":
                controls = (
                    window.term_preset_combo, window.btn_term_preset_create,
                    window.btn_term_preset_copy, window.btn_term_preset_rename,
                    window.btn_term_preset_delete, window.btn_import_glossary,
                    window.btn_manage_glossary, window.radio_prompt_only,
                    window.radio_replace_only, window.radio_pre_prompt_post,
                )
            elif key == "bili-account":
                account = window.bili_upload_page
                controls = (account.browser_combo, account.browser_import_button,
                            account.cookie_file_import_button, account.login_test_button)
            else:
                controls = ()
            for control in controls:
                assert control.isVisible(), (key, width, control.objectName())
                assert control.parentWidget().rect().contains(control.geometry()), (
                    key, width, control.objectName(),
                )
            if key == "terms":
                # 「当前预设」下拉框与四个按钮同属一个换行行：任意两者不得相交（下拉框
                # 横向策略为 Ignored，曾被后面的「新建」盖住）。
                preset = controls[:5]
                rects = [
                    QRect(control.mapTo(page, QPoint(0, 0)), control.size()) for control in preset
                ]
                for index, first in enumerate(rects):
                    for other_index in range(index + 1, len(rects)):
                        assert not first.intersects(rects[other_index]), (
                            width, preset[index].objectName() or preset[index].text(),
                            preset[other_index].text(),
                        )
                assert rects[0].width() >= 150, (width, rects[0])
            _capture(window, f"settings-{key}-{theme_name}-{width}")

    window.close()
    QApplication.processEvents()
