from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from PyQt5.QtCore import QItemSelectionModel, QPoint, Qt
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox, QWidget
from qfluentwidgets import Theme, qconfig

from gui.design_tokens import swiss_colors
from gui.translation_task_manager_dialog import TranslationTaskManagerDialog
from gui.translation_workspace_model import TranslationDocumentView


@pytest.mark.serial
@pytest.mark.parametrize("initial_theme", [Theme.LIGHT, Theme.DARK])
def test_task_manager_search_and_filter_colors_follow_theme(
    qtbot, qapp, tmp_path, initial_theme
) -> None:
    from gui.fluent_theme import apply_fluent_theme, apply_local_qss, set_fluent_theme

    original_theme = qconfig.themeMode.value
    original_palette = QPalette(qapp.palette())
    dialog = None
    try:
        # Reproduce a light system palette left behind while the app is dark.
        palette = qapp.palette()
        palette.setColor(QPalette.PlaceholderText, QColor("#000000"))
        qapp.setPalette(palette)
        apply_fluent_theme(qapp, initial_theme)
        parent = QWidget()
        qtbot.addWidget(parent)
        apply_local_qss(parent)
        dialog = TranslationTaskManagerDialog(parent)
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitExposed(dialog)
        opposite_theme = Theme.DARK if initial_theme == Theme.LIGHT else Theme.LIGHT
        for index, theme in enumerate((initial_theme, opposite_theme, initial_theme)):
            # Also cover the lazy refresh when reopening a hidden dialog.
            if index == 2:
                dialog.hide()
            set_fluent_theme(theme)
            dialog.show()
            qtbot.waitExposed(dialog)
            dialog.btn_close.setFocus()
            qtbot.mouseMove(dialog.btn_close)
            QApplication.processEvents()
            screenshot = tmp_path / f"task-manager-{initial_theme.value}-{index}.png"
            rendered = dialog.grab()
            assert rendered.save(str(screenshot))
            print(f"Task manager visual QA: {screenshot}")
            image = rendered.toImage()
            scale = rendered.devicePixelRatio()
            for control in (dialog.search_edit, dialog.filter_combo):
                point = control.mapTo(dialog, QPoint(7, control.height() // 2))
                lightness = image.pixelColor(round(point.x() * scale), round(point.y() * scale)).lightness()
                assert lightness < 100 if theme == Theme.DARK else lightness > 180, (
                    control.metaObject().className(), theme, lightness
                )
            # Inspect the actual glyphs, excluding the border and search icon.
            origin = dialog.search_edit.mapTo(dialog, QPoint(12, 5))
            text_area = image.copy(
                round(origin.x() * scale), round(origin.y() * scale),
                round(300 * scale), round((dialog.search_edit.height() - 10) * scale),
            )
            glyph_lightness = [
                text_area.pixelColor(x, y).lightness()
                for y in range(text_area.height()) for x in range(text_area.width())
            ]
            assert max(glyph_lightness) > 128 if theme == Theme.DARK else min(glyph_lightness) < 128, (
                theme, min(glyph_lightness), max(glyph_lightness)
            )
    finally:
        # pytest-qt pumps events after the test call, before closing its weakly
        # registered widgets. Stop painting while the Python owner is still held.
        if dialog is not None:
            dialog.close()
        apply_fluent_theme(qapp, original_theme)
        qapp.setPalette(original_palette)


@pytest.mark.serial
@pytest.mark.skipif(
    sys.platform != "win32" or sys.getwindowsversion().build < 22000,
    reason="Explicit native frame colors require Windows 11",
)
@pytest.mark.parametrize("initial_theme", [Theme.LIGHT, Theme.DARK])
def test_task_manager_native_frame_follows_initial_and_changed_theme(
    qtbot, qapp, monkeypatch, initial_theme
) -> None:
    import gui.native_title_bar as title_bar
    from gui.fluent_theme import apply_fluent_theme, set_fluent_theme
    from gui.native_title_bar import (
        DWMWA_BORDER_COLOR,
        DWMWA_CAPTION_COLOR,
        DWMWA_TEXT_COLOR,
    )

    colors = {}
    set_native_color = title_bar._set_dwm_color

    def record_native_color(hwnd, attribute, color):
        colors[hwnd, attribute] = color
        set_native_color(hwnd, attribute, color)

    monkeypatch.setattr(title_bar, "_set_dwm_color", record_native_color)
    original_theme = qconfig.theme
    dialog = None
    try:
        apply_fluent_theme(qapp, initial_theme)
        dialog = TranslationTaskManagerDialog()
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitExposed(dialog)
        assert not dialog.windowFlags() & Qt.FramelessWindowHint
        hwnd = int(dialog.winId())
        opposite_theme = Theme.DARK if initial_theme == Theme.LIGHT else Theme.LIGHT
        for theme in (initial_theme, opposite_theme, initial_theme):
            set_fluent_theme(theme)
            colors_for_theme = swiss_colors(dark=theme == Theme.DARK)
            caption = colors_for_theme.background
            text = colors_for_theme.text
            for attribute, expected in (
                (DWMWA_CAPTION_COLOR, caption),
                (DWMWA_BORDER_COLOR, caption),
                (DWMWA_TEXT_COLOR, text),
            ):
                assert colors.get((hwnd, attribute)) == expected
    finally:
        if dialog is not None:
            dialog.close()
        set_fluent_theme(original_theme)


def _view(
    document_id: str,
    *,
    name: str | None = None,
    status: str = "idle",
    visible: bool = True,
    translated: int = 0,
    total: int = 4,
) -> TranslationDocumentView:
    return TranslationDocumentView(
        document_id=document_id,
        path=f"D:/Shows/{document_id}.srt",
        display_name=name or f"{document_id}.srt",
        origin="manual",
        status=status,
        translated_count=translated,
        total_count=total,
        untranslated_count=max(0, total - translated),
        visible=visible,
        updated_at="2026-10-08T12:00:00",
        error_summary="sample failure" if status == "failed" else "",
    )


def test_task_manager_row_selection_filtering_and_refresh_use_visible_ids(qtbot) -> None:
    dialog = TranslationTaskManagerDialog()
    qtbot.addWidget(dialog)
    views = (
        _view("one", name="intro.srt", status="paused", translated=2),
        _view("two", name="outro.srt", status="completed", translated=4),
        _view("three", name="third.srt", status="running", translated=1),
    )
    hidden = _view("hidden", name="hidden.srt", status="hidden", visible=False)
    dialog.set_documents(views, (hidden,))

    assert dialog.table.columnCount() == 3
    assert dialog.table.rowCount() == 4
    assert dialog.filter_combo.currentData() == "current"
    assert dialog.table.item(0, 0).data(Qt.UserRole) == "one"
    assert dialog.table.item(0, 2).text() == "2/4"
    assert not dialog.table.item(0, 0).flags() & Qt.ItemIsUserCheckable
    assert dialog.table.isRowHidden(3)

    dialog.table.selectRow(0)
    dialog.table.selectionModel().select(
        dialog.table.model().index(1, 0),
        QItemSelectionModel.Select | QItemSelectionModel.Rows,
    )
    dialog.table.setCurrentCell(1, 0, QItemSelectionModel.NoUpdate)
    assert dialog.selected_document_ids() == ("one", "two")
    assert dialog.selection_count_label.text() == "已选 2 项"

    reordered = (views[2], views[1], views[0])
    dialog.set_documents(reordered, (hidden,))
    assert dialog.selected_document_ids() == ("two", "one")
    assert dialog._current_document_id() == "two"
    assert [dialog.table.item(row, 0).data(Qt.UserRole) for row in range(3)] == [
        "three", "two", "one"
    ]

    dialog.search_edit.setText("third")
    assert dialog.selected_document_ids() == ()
    dialog.search_edit.clearButton.click()
    assert dialog.search_edit.text() == ""
    assert dialog.selected_document_ids() == ()

    dialog._toggle_visible_selection()
    assert dialog.selected_document_ids() == ("three", "two", "one")
    dialog._toggle_visible_selection()
    assert dialog.selected_document_ids() == ()


@pytest.mark.serial
def test_task_manager_double_click_opens_the_clicked_document_id(qtbot) -> None:
    dialog = TranslationTaskManagerDialog()
    qtbot.addWidget(dialog)
    dialog.set_documents(
        (
            _view("one", name="first.srt"),
            _view("two", name="second.srt"),
        )
    )
    dialog.resize(820, 520)
    dialog.show()
    qtbot.waitExposed(dialog)

    opened = QSignalSpy(dialog.viewRequested)
    index = dialog.table.model().index(1, 0)
    rect = dialog.table.visualRect(index)
    qtbot.mouseClick(dialog.table.viewport(), Qt.LeftButton, pos=rect.center())
    qtbot.mouseDClick(dialog.table.viewport(), Qt.LeftButton, pos=rect.center())

    assert len(opened) == 1
    assert opened[0][0] == "two"
    assert dialog.result() == QDialog.Accepted
    assert not dialog.isVisible()


def test_task_manager_does_not_open_removed_record_on_double_click(qtbot) -> None:
    dialog = TranslationTaskManagerDialog()
    qtbot.addWidget(dialog)
    hidden = replace(_view("hidden", status="hidden"), visible=False)
    dialog.set_documents((_view("one", name="first.srt"),), (hidden,))
    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("hidden"))

    opened = QSignalSpy(dialog.viewRequested)
    dialog.table.cellDoubleClicked.emit(1, 0)

    assert len(opened) == 0
    assert dialog.result() == QDialog.Rejected


def test_task_manager_visible_selection_and_collapsible_details(qtbot) -> None:
    dialog = TranslationTaskManagerDialog()
    qtbot.addWidget(dialog)
    dialog.set_documents(
        (
            _view("one", name="first.srt", translated=2),
            _view("two", name="second.srt", translated=3),
        )
    )
    dialog.table.setCurrentCell(0, 0, QItemSelectionModel.NoUpdate)

    assert dialog.detail_edit.isHidden()
    detail_text = dialog.detail_edit.toPlainText()
    assert "D:/Shows/one.srt" in detail_text
    dialog.btn_details.click()
    assert not dialog.detail_edit.isHidden()
    assert dialog.detail_edit.toPlainText() == detail_text
    assert dialog.btn_details.text() == "收起详情"
    dialog.btn_details.click()
    assert dialog.detail_edit.isHidden()
    assert dialog.detail_edit.toPlainText() == detail_text

    dialog.btn_select_all.click()
    assert dialog.selected_document_ids() == ("one", "two")
    dialog.btn_select_all.click()
    assert dialog.selected_document_ids() == ()


def test_task_manager_actions_keep_pause_restore_cleanup_and_delete_semantics(
    qtbot, monkeypatch
) -> None:
    dialog = TranslationTaskManagerDialog()
    qtbot.addWidget(dialog)
    active = (
        _view("paused", status="paused", translated=2),
        _view("running", name="running.srt", status="running", translated=1),
        _view("done", name="done.srt", status="completed", translated=4),
    )
    hidden = replace(_view("hidden", status="hidden"), visible=False)
    dialog.set_documents(active, (hidden,))

    continue_spy = QSignalSpy(dialog.continueRequested)
    pause_spy = QSignalSpy(dialog.pauseSelectedRequested)
    pause_all_spy = QSignalSpy(dialog.pauseAllRequested)
    export_spy = QSignalSpy(dialog.exportRequested)
    forget_spy = QSignalSpy(dialog.forgetRequested)
    restore_spy = QSignalSpy(dialog.restoreRequested)

    dialog.table.selectRow(0)
    dialog.btn_continue.click()
    assert len(continue_spy) == 1 and continue_spy[0][0] == ("paused",)
    assert not dialog.btn_pause_selected.isEnabled()
    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("running"))
    assert dialog.selected_document_ids() == ()
    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("current"))
    dialog.table.selectRow(1)
    dialog.btn_pause_selected.click()
    assert len(pause_spy) == 1 and pause_spy[0][0] == ("running",)
    dialog.table.clearSelection()
    dialog.table.selectRow(0)
    dialog.btn_export.click()
    assert len(export_spy) == 1 and export_spy[0][0] == ("paused",)
    dialog.btn_forget.trigger()
    assert len(forget_spy) == 1
    assert forget_spy[0][0] == ("paused",) and forget_spy[0][1] is False

    dialog.action_pause_all.trigger()
    assert len(pause_all_spy) == 1

    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("hidden"))
    dialog.table.selectRow(3)
    dialog.btn_restore.trigger()
    assert len(restore_spy) == 1 and restore_spy[0][0] == ("hidden",)

    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("completed"))
    dialog.btn_cleanup.trigger()
    assert len(forget_spy) == 2
    assert forget_spy[1][0] == ("done",) and forget_spy[1][1] is False

    dialog.filter_combo.setCurrentIndex(dialog.filter_combo.findData("current"))
    dialog.table.selectRow(0)
    monkeypatch.setattr(
        "gui.translation_task_manager_dialog.QMessageBox.question",
        lambda *_args, **_kwargs: QMessageBox.Yes,
    )
    dialog.btn_delete.trigger()
    assert len(forget_spy) == 3
    assert forget_spy[2][0] == ("paused",) and forget_spy[2][1] is True
