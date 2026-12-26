"""Native modal lifecycle coverage for the source/target term dialogs."""

from __future__ import annotations

import pytest

from PyQt5.QtCore import QPoint, QTimer, Qt
from PyQt5.QtWidgets import QDialog, QLineEdit
from qfluentwidgets import CheckBox, Theme, isDarkTheme, qconfig

from core.terms.matching import Rule
from gui.fluent_dialogs import exec_modal
from gui.fluent_theme import apply_fluent_theme
from gui.glossary_dialog import GlossaryDialog
from gui.proper_noun_dialog import ProperNounDialog
from subforge_app.proper_noun_manager import ProperNounEntry
from tests.test_subtitle_check_ui import window


def _visible_table_editors(table) -> list[QLineEdit]:
    return [
        editor
        for editor in table.viewport().findChildren(QLineEdit)
        if editor.isVisible()
    ]


def _manager_snapshot(manager) -> list[tuple[str, str, bool]]:
    return [
        (item.source, item.target, item.enable)
        for item in manager.items
    ]


def _enabled_states(dialog) -> list[bool]:
    states = []
    for row in range(dialog.table.rowCount()):
        cell = dialog.table.cellWidget(row, 0)
        checkboxes = cell.findChildren(CheckBox) if cell is not None else []
        assert len(checkboxes) == 1
        states.append(checkboxes[0].isChecked())
    return states


def _header_labels(dialog) -> tuple[str, str, str]:
    return (
        str(dialog.table.property("_enable_header_text")),
        dialog.table.horizontalHeaderItem(1).text(),
        dialog.table.horizontalHeaderItem(2).text(),
    )


def _source_target_rows(dialog) -> list[tuple[str, str]]:
    return [
        (
            dialog.table.item(row, dialog._source_column).text(),
            dialog.table.item(row, dialog._target_column).text(),
        )
        for row in range(dialog.table.rowCount())
    ]


def _assert_enable_header_text_visible(dialog) -> None:
    header = dialog.table.horizontalHeader()
    indicator = header.viewport().findChild(CheckBox)
    assert indicator is not None and indicator.isVisible()

    pixmap = header.viewport().grab()
    image = pixmap.toImage()
    assert not image.isNull()
    scale = pixmap.devicePixelRatio()
    section_right = (
        header.sectionViewportPosition(0) + header.sectionSize(0) - 2
    )
    left = round((indicator.geometry().right() + 6) * scale)
    right = round(section_right * scale)
    font_height = header.fontMetrics().height()
    center_y = header.viewport().height() / 2
    top = round((center_y - font_height / 2) * scale)
    bottom = round((center_y + font_height / 2) * scale)
    assert right > left and bottom > top

    lightness = [
        image.pixelColor(x, y).lightness()
        for y in range(max(0, top), min(image.height(), bottom))
        for x in range(max(0, left), min(image.width(), right))
    ]
    assert lightness
    if isDarkTheme():
        assert max(lightness) > 128
    else:
        assert min(lightness) < 128


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK], ids=["light", "dark"])
@pytest.mark.parametrize(
    "proper_nouns", [False, True], ids=["glossary", "proper-nouns"]
)
def test_term_dialog_native_modal_editing_and_theme_lifecycle(
    qtbot, qapp, window, theme, proper_nouns
) -> None:
    previous_theme = qconfig.themeMode.value
    dialog = None
    try:
        apply_fluent_theme(qapp, theme)
        with qtbot.waitExposed(window):
            window.show()

        if proper_nouns:
            manager = window.proper_noun_manager
            manager.set_items(
                [
                    ProperNounEntry("Zzarro", "Zarro", True),
                    ProperNounEntry("Wembuu", "Wembu", False),
                ]
            )
            dialog = ProperNounDialog(manager, window)
        else:
            manager = window.glossary
            manager.set_items(
                [Rule("Zzarro", "Zarro", True), Rule("Wembuu", "Wembu", False)]
            )
            dialog = GlossaryDialog(manager, window)

        original_items = _manager_snapshot(manager)
        qtbot.addWidget(dialog)
        callback_errors: list[tuple[BaseException, object]] = []

        def exercise_open_modal() -> None:
            try:
                assert dialog.isVisible()
                with qtbot.waitExposed(dialog):
                    pass
                with qtbot.waitActive(dialog):
                    dialog.activateWindow()
                assert qapp.activeModalWidget() is dialog

                dialog.btn_add.click()
                assert dialog.table.rowCount() == 3
                new_row = 2

                dialog.table.editItem(
                    dialog.table.item(new_row, dialog._source_column)
                )
                source_editors = _visible_table_editors(dialog.table)
                assert len(source_editors) == 1
                source_editors[0].setFocus(Qt.OtherFocusReason)
                qtbot.keyClicks(source_editors[0], "Zzark")
                assert source_editors[0].text() == "Zzark"
                qtbot.keyClick(source_editors[0], Qt.Key_Return)
                qapp.processEvents()
                assert dialog.table.item(
                    new_row, dialog._source_column
                ).text() == "Zzark"

                dialog.table.editItem(
                    dialog.table.item(new_row, dialog._target_column)
                )
                target_editors = _visible_table_editors(dialog.table)
                assert len(target_editors) == 1
                target_editor = target_editors[0]
                target_editor.setFocus(Qt.OtherFocusReason)
                qtbot.keyClicks(target_editor, "Zark")
                assert target_editor.text() == "Zark"
                assert dialog.table.item(
                    new_row, dialog._target_column
                ).text() == ""

                changed_theme = Theme.DARK if theme == Theme.LIGHT else Theme.LIGHT
                apply_fluent_theme(qapp, changed_theme)
                assert target_editor.isVisible()
                assert target_editor in _visible_table_editors(dialog.table)
                assert target_editor.text() == "Zark"
                assert dialog.table.item(
                    new_row, dialog._target_column
                ).text() == ""

                qtbot.keyClick(target_editor, Qt.Key_Return)
                qapp.processEvents()
                assert dialog.table.item(
                    new_row, dialog._target_column
                ).text() == "Zark"

                expected_rows = (
                    [
                        ("Wembuu", "Wembu"),
                        ("Zzarro", "Zarro"),
                        ("Zzark", "Zark"),
                    ]
                    if proper_nouns
                    else [
                        ("Zzarro", "Zarro"),
                        ("Wembuu", "Wembu"),
                        ("Zzark", "Zark"),
                    ]
                )
                assert _source_target_rows(dialog) == expected_rows
                original_headers = _header_labels(dialog)
                assert original_headers == ("启用", "源文本", "目标文本")
                assert _enabled_states(dialog) == (
                    [False, True, False]
                    if proper_nouns
                    else [True, False, False]
                )

                header = dialog.table.horizontalHeader()
                header_point = QPoint(
                    header.sectionViewportPosition(0)
                    + header.sectionSize(0) // 2,
                    header.viewport().height() // 2,
                )
                qtbot.mouseClick(header.viewport(), Qt.LeftButton, pos=header_point)
                assert _enabled_states(dialog) == [True, True, True]
                qtbot.mouseClick(header.viewport(), Qt.LeftButton, pos=header_point)
                assert _enabled_states(dialog) == [False, False, False]
                assert _header_labels(dialog) == original_headers
                assert _source_target_rows(dialog) == expected_rows

                dialog.resize(dialog.width() + 40, dialog.height() + 20)
                qapp.processEvents()
                assert not dialog.grab().isNull()
                _assert_enable_header_text_visible(dialog)
                dialog.table.scrollToBottom()
                qapp.processEvents()
                assert not dialog.table.viewport().grab().isNull()
            except BaseException as error:
                callback_errors.append((error, error.__traceback__))
            finally:
                dialog.reject()

        QTimer.singleShot(0, exercise_open_modal)
        result = exec_modal(dialog, "TermTableDialog native lifecycle", window)

        if callback_errors:
            error, traceback = callback_errors[0]
            raise error.with_traceback(traceback)
        assert result == QDialog.Rejected
        assert _manager_snapshot(manager) == original_items
    finally:
        if dialog is not None and dialog.isVisible():
            dialog.reject()
        apply_fluent_theme(qapp, previous_theme)


def _edit_text_cell(dialog, qtbot, qapp, row: int, column: int, text: str) -> None:
    dialog.table.setCurrentCell(row, column)
    dialog.table.editItem(dialog.table.item(row, column))
    editors = _visible_table_editors(dialog.table)
    assert len(editors) == 1
    editor = editors[0]
    editor.setFocus(Qt.OtherFocusReason)
    qtbot.keyClicks(editor, text)
    assert editor.text() == text
    qtbot.keyClick(editor, Qt.Key_Return)
    qapp.processEvents()
    assert dialog.table.item(row, column).text() == text


def _scroll_and_grab(dialog, qapp) -> None:
    for scroll in (
        dialog.table.scrollToBottom,
        dialog.table.scrollToTop,
        dialog.table.scrollToBottom,
    ):
        scroll()
        qapp.processEvents()
        for widget in (dialog, dialog.table.viewport()):
            image = widget.grab().toImage()
            assert not image.isNull()
            assert image.width() > 0 and image.height() > 0
            assert image.pixelColor(0, 0).isValid()
    _assert_enable_header_text_visible(dialog)


def _click_header_select_and_clear(dialog, qtbot) -> None:
    assert sum(_enabled_states(dialog)) == 109
    header = dialog.table.horizontalHeader()
    point = QPoint(
        header.sectionViewportPosition(0) + header.sectionSize(0) // 2,
        header.viewport().height() // 2,
    )
    qtbot.mouseClick(header.viewport(), Qt.LeftButton, pos=point)
    assert all(_enabled_states(dialog))
    qtbot.mouseClick(header.viewport(), Qt.LeftButton, pos=point)
    assert not any(_enabled_states(dialog))


def _row_for_source(dialog, source: str) -> int:
    for row in range(dialog.table.rowCount()):
        if dialog.table.item(row, dialog._source_column).text() == source:
            return row
    raise AssertionError(f"missing source row: {source}")


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK], ids=["light", "dark"])
@pytest.mark.parametrize(
    "proper_nouns", [False, True], ids=["glossary", "proper-nouns"]
)
def test_term_dialog_bulk_native_modal_lifecycle(
    qtbot, qapp, window, theme, proper_nouns
) -> None:
    previous_theme = qconfig.themeMode.value
    dialog = None
    try:
        apply_fluent_theme(qapp, theme)
        with qtbot.waitExposed(window):
            window.show()

        if proper_nouns:
            manager = window.proper_noun_manager
            initial_items = [
                ProperNounEntry("Zzarro", "Zarro", True),
                ProperNounEntry("Wembuu", "Wembu", False),
            ]
            initial_items.extend(
                ProperNounEntry(
                    f"Zzzfill{index:03d}",
                    f"Target{index:03d}",
                    index < 108,
                )
                for index in range(125)
            )
        else:
            manager = window.glossary
            initial_items = [
                Rule("Zzarro", "Zarro", True),
                Rule("Wembuu", "Wembu", False),
            ]
            initial_items.extend(
                Rule(
                    f"Zzzfill{index:03d}",
                    f"Target{index:03d}",
                    index < 108,
                )
                for index in range(125)
            )

        manager.set_items(initial_items)
        original_items = _manager_snapshot(manager)
        assert len(original_items) == 127
        assert sum(enabled for _source, _target, enabled in original_items) == 109
        dialog_type = ProperNounDialog if proper_nouns else GlossaryDialog

        for cycle in range(3):
            dialog = dialog_type(manager, window)
            qtbot.addWidget(dialog)
            callback_errors: list[tuple[BaseException, object]] = []

            def exercise_open_modal() -> None:
                try:
                    assert dialog.isVisible()
                    with qtbot.waitExposed(dialog):
                        pass
                    with qtbot.waitActive(dialog):
                        dialog.activateWindow()
                    assert qapp.activeModalWidget() is dialog
                    _scroll_and_grab(dialog, qapp)

                    if cycle == 0:
                        qtbot.mouseClick(dialog.btn_add, Qt.LeftButton)
                        new_row = 127
                        assert dialog.table.rowCount() == 128
                        _edit_text_cell(
                            dialog,
                            qtbot,
                            qapp,
                            new_row,
                            dialog._source_column,
                            "Zzark",
                        )
                        _edit_text_cell(
                            dialog,
                            qtbot,
                            qapp,
                            new_row,
                            dialog._target_column,
                            "Zark",
                        )
                        _click_header_select_and_clear(dialog, qtbot)
                        _scroll_and_grab(dialog, qapp)
                    elif cycle == 1:
                        dialog.search_edit.setText("Zzzfill")
                        assert sum(
                            not dialog.table.isRowHidden(row)
                            for row in range(dialog.table.rowCount())
                        ) == 125
                        qtbot.mouseClick(dialog.btn_add, Qt.LeftButton)
                        new_row = 127
                        assert dialog.table.rowCount() == 128
                        assert not dialog.table.isRowHidden(new_row)

                        dialog.table.setCurrentCell(
                            new_row, dialog._source_column
                        )
                        _edit_text_cell(
                            dialog,
                            qtbot,
                            qapp,
                            new_row,
                            dialog._source_column,
                            "Zzark",
                        )
                        assert not dialog.table.isRowHidden(new_row)
                        _edit_text_cell(
                            dialog,
                            qtbot,
                            qapp,
                            new_row,
                            dialog._target_column,
                            "Zark",
                        )
                        assert len(dialog._collect_values()) == 128
                        assert dialog._row_values(new_row) == [
                            "false",
                            "Zzark",
                            "Zark",
                        ]

                        dialog.search_edit.setText("Target000")
                        filtered_row = _row_for_source(dialog, "Zzark")
                        assert dialog.table.isRowHidden(filtered_row)
                        visible_sources = [
                            dialog.table.item(row, dialog._source_column).text()
                            for row in range(dialog.table.rowCount())
                            if not dialog.table.isRowHidden(row)
                        ]
                        assert "Zzark" not in visible_sources

                        dialog.search_edit.clear()
                        restored_row = _row_for_source(dialog, "Zzark")
                        assert not dialog.table.isRowHidden(restored_row)
                        assert (
                            dialog.table.item(
                                restored_row, dialog._target_column
                            ).text()
                            == "Zark"
                        )
                        _scroll_and_grab(dialog, qapp)
                    else:
                        assert dialog.table.rowCount() == 127
                        _click_header_select_and_clear(dialog, qtbot)
                        _scroll_and_grab(dialog, qapp)
                except BaseException as error:
                    callback_errors.append((error, error.__traceback__))
                finally:
                    dialog.reject()

            QTimer.singleShot(0, exercise_open_modal)
            result = exec_modal(
                dialog,
                f"TermTableDialog bulk native lifecycle {cycle}",
                window,
            )
            if callback_errors:
                error, traceback = callback_errors[0]
                raise error.with_traceback(traceback)
            assert result == QDialog.Rejected
            assert _manager_snapshot(manager) == original_items
            dialog = None
    finally:
        if dialog is not None and dialog.isVisible():
            dialog.reject()
        apply_fluent_theme(qapp, previous_theme)


@pytest.mark.serial
@pytest.mark.parametrize(
    "proper_nouns", [False, True], ids=["glossary", "proper-nouns"]
)
def test_search_refresh_waits_until_tab_navigation_finishes_editing(
    qtbot, qapp, window, proper_nouns
) -> None:
    if proper_nouns:
        manager = window.proper_noun_manager
        manager.set_items(
            [
                ProperNounEntry("Zzarro", "Zarro", True),
                ProperNounEntry("Wembuu", "Wembu", False),
            ]
        )
        dialog = ProperNounDialog(manager, window)
    else:
        manager = window.glossary
        manager.set_items(
            [Rule("Zzarro", "Zarro", True), Rule("Wembuu", "Wembu", False)]
        )
        dialog = GlossaryDialog(manager, window)

    original_items = _manager_snapshot(manager)
    qtbot.addWidget(dialog)
    with qtbot.waitExposed(window):
        window.show()
    callback_errors: list[tuple[BaseException, object]] = []

    def exercise_open_modal() -> None:
        try:
            assert dialog.isVisible()
            with qtbot.waitExposed(dialog):
                pass
            with qtbot.waitActive(dialog):
                dialog.activateWindow()
            assert qapp.activeModalWidget() is dialog

            dialog.search_edit.setText("Zzarro")
            source_row = next(
                row
                for row in range(dialog.table.rowCount())
                if dialog.table.item(row, dialog._source_column).text() == "Zzarro"
            )
            assert not dialog.table.isRowHidden(source_row)
            dialog.table.setCurrentCell(source_row, dialog._source_column)
            dialog.table.editItem(
                dialog.table.item(source_row, dialog._source_column)
            )
            source_editors = _visible_table_editors(dialog.table)
            assert len(source_editors) == 1
            source_editor = source_editors[0]
            source_editor.setFocus(Qt.OtherFocusReason)
            assert source_editor.hasFocus()
            source_editor.selectAll()
            qtbot.keyClicks(source_editor, "OutOfQuery")
            assert source_editor.text() == "OutOfQuery"

            qtbot.keyClick(source_editor, Qt.Key_Tab)
            qapp.processEvents()

            assert dialog.table.currentRow() == source_row
            assert dialog.table.currentColumn() == dialog._target_column
            assert dialog.table.item(
                source_row, dialog._source_column
            ).text() == "OutOfQuery"
            assert not dialog.table.isRowHidden(source_row)
            target_editors = _visible_table_editors(dialog.table)
            assert len(target_editors) == 1
            target_editor = target_editors[0]
            assert target_editor.isVisible()

            target_editor.selectAll()
            qtbot.keyClicks(target_editor, "EditedTarget")
            qapp.processEvents()
            assert target_editor.isVisible()
            assert target_editor.text() == "EditedTarget"
            assert not dialog.table.isRowHidden(source_row)

            qtbot.keyClick(target_editor, Qt.Key_Return)
            qapp.processEvents()
            assert dialog.table.item(
                source_row, dialog._target_column
            ).text() == "EditedTarget"
            qtbot.waitUntil(lambda: dialog.table.isRowHidden(source_row))
        except BaseException as error:
            callback_errors.append((error, error.__traceback__))
        finally:
            dialog.reject()

    QTimer.singleShot(0, exercise_open_modal)
    result = exec_modal(dialog, "TermTableDialog Tab edit lifecycle", window)

    if callback_errors:
        error, traceback = callback_errors[0]
        raise error.with_traceback(traceback)
    assert result == QDialog.Rejected
    assert _manager_snapshot(manager) == original_items
