from dataclasses import replace

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QMessageBox

from gui.components.translation_document_list import ROW_HEIGHT, TranslationDocumentList
from gui.translation_workspace_model import TranslationDocumentView


def view(document_id, *, status="paused", translated=2, total=10, visible=True):
    return TranslationDocumentView(
        document_id=document_id, display_name=f"{document_id}.srt",
        path=rf"D:\Shows\{document_id}.srt", status=status, visible=visible,
        translated_count=translated, total_count=total, untranslated_count=total - translated,
    )


def _list(qtbot, *views, hidden=(), active=None):
    documents = TranslationDocumentList()
    qtbot.addWidget(documents)
    documents.set_documents(views, hidden, active)
    return documents


def test_opening_and_checking_are_separate_and_batches_use_exact_checked_ids(qtbot):
    documents = _list(qtbot, view("one"), view("two", status="running"), active="one")
    opened = QSignalSpy(documents.documentSelected)
    continued = QSignalSpy(documents.continueRequested)
    paused = QSignalSpy(documents.pauseSelectedRequested)
    exported = QSignalSpy(documents.exportRequested)
    assert documents.current_document_id == "one"
    assert documents.batch_bar.isHidden()

    documents.toggle_checked("two")
    assert documents.current_document_id == "one"
    assert len(opened) == 0
    assert documents.checked_document_ids() == ("two",)
    assert not documents.batch_bar.isHidden()
    assert documents.selection_count_label.text() == "已选 1 项"
    documents.btn_continue.click()
    documents.btn_pause_selected.click()
    documents.action_export.trigger()
    assert continued[0][0] == paused[0][0] == exported[0][0] == ("two",)

    documents.open_document("two")
    assert [call[0] for call in opened] == ["two"]
    assert documents.current_document_id == "two"
    documents.open_document("two")
    assert len(opened) == 1

    documents.toggle_checked("two")
    assert documents.checked_document_ids() == ()
    assert documents.batch_bar.isHidden()


def test_refresh_keeps_checks_active_row_and_reports_progress_and_details(qtbot):
    one, two = view("one"), view("two", status="running", translated=4)
    documents = _list(qtbot, one, two, active="two")
    documents.toggle_checked("one")
    documents.set_documents((replace(one, translated_count=5), two), (), "two")
    assert documents.checked_document_ids() == ("one",)
    assert documents.current_document_id == "two"
    row = documents.findData("one")
    assert documents.itemText(row).endswith("已暂停 · 5/10")
    item = documents.item_for("one")
    assert "字幕文件：D:\\Shows\\one.srt" in item.toolTip()
    # Running or partially translated rows carry a progress fraction.
    assert documents.item_for("two").data(Qt.UserRole + 3) == pytest.approx(0.4)
    documents.set_documents((replace(one, translated_count=10, status="completed"), two), (), "two")
    assert documents.item_for("one").data(Qt.UserRole + 3) is None
    documents.set_documents((two, one), (), "two")
    assert documents.checked_document_ids() == ("one",)
    assert documents.document_ids == ("two", "one")


def test_same_named_documents_are_disambiguated_and_updates_keep_rows_and_selection(qtbot):
    one = replace(view("one"), display_name="intro.srt", path=r"D:\Shows\Season 1\intro.srt")
    two = replace(view("two", status="running", translated=6), display_name="intro.srt",
                  path=r"D:\Shows\Season 2\intro.srt")
    documents = _list(qtbot, one, two, active="two")
    selected = QSignalSpy(documents.documentSelected)
    first, second = documents.item_for("one"), documents.item_for("two")
    assert "Season 1" in documents.itemText(0) and "Season 2" in documents.itemText(1)
    assert r"D:\Shows\Season 2\intro.srt" in second.toolTip()

    assert documents.update_document(replace(one, status="completed", translated_count=10))
    assert documents.current_document_id == "two"
    assert "已完成" in documents.itemText(0) and "10/10" in documents.itemText(0)
    assert documents.item_for("one") is first and documents.item_for("two") is second
    assert not documents.update_document(view("missing"))
    assert len(selected) == 0


def test_saved_count_stays_in_the_tooltip(qtbot):
    saved = replace(view("saved", status="completed", translated=10),
                    persistent=True, saved_count=10)
    documents = _list(qtbot, saved, active="saved")
    assert "已保存" not in documents.currentText()
    assert "已保存：10" in documents.item_for("saved").toolTip()


def test_search_and_filters_drop_hidden_targets_and_retained_records_load_on_demand(qtbot):
    documents = _list(qtbot, view("one"), view("two", status="completed", translated=10),
                      hidden=(view("old", visible=False),))
    retained = QSignalSpy(documents.retainedCatalogRequested)
    assert documents.item_for("old").isHidden()
    assert documents.count() == 2
    documents.toggle_visible_checked()
    assert documents.checked_document_ids() == ("one", "two")
    documents.search_edit.setText("two")
    assert documents.checked_document_ids() == ("two",)
    assert documents.item_for("one").isHidden()
    documents.search_edit.setText("no-match")
    assert not documents.empty_label.isHidden()
    assert documents.list_widget.isHidden()
    assert documents.batch_bar.isHidden()
    documents.search_edit.clear()

    documents.set_filter("completed")
    assert [i for i in ("one", "two") if not documents.item_for(i).isHidden()] == ["two"]
    assert documents.btn_filter.text() == "已完成"
    assert len(retained) == 0
    documents.set_filter("hidden")
    assert len(retained) == 1
    assert not documents.item_for("old").isHidden()
    documents.toggle_checked("old")
    assert documents.action_restore.isEnabled()
    assert not documents.btn_continue.isEnabled()
    restored = QSignalSpy(documents.restoreRequested)
    documents.action_restore.trigger()
    assert restored[0][0] == ("old",)
    documents.set_filter("hidden")
    assert len(retained) == 1


def test_delete_and_cleanup_confirm_or_target_only_completed_records(qtbot, monkeypatch):
    documents = _list(qtbot, view("one"), view("two", status="completed", translated=10))
    forgotten = QSignalSpy(documents.forgetRequested)
    documents.action_cleanup.trigger()
    assert forgotten[-1] == [("two",), False]
    documents.toggle_checked("one")
    answers = iter((QMessageBox.Cancel, QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: next(answers))
    documents.action_delete.trigger()
    assert len(forgotten) == 1
    documents.action_delete.trigger()
    assert forgotten[-1] == [("one",), True]
    assert documents.action_delete.property("danger") is True


def test_selector_compatible_api_follows_the_active_document(qtbot):
    documents = _list(qtbot, view("one"), view("two"))
    selected = QSignalSpy(documents.documentSelected)
    cleared = QSignalSpy(documents.selectionCleared)
    assert documents.current_document_id is None
    assert documents.currentIndex() == -1
    documents.setCurrentIndex(1)
    assert documents.current_document_id == "two"
    assert documents.currentData() == "two"
    assert [call[0] for call in selected] == ["two"]
    assert documents.set_active_document_id("one", emit=False)
    assert len(selected) == 1
    assert not documents.set_active_document_id("missing")
    documents.set_active_document_id(None)
    assert len(cleared) == 1
    assert documents.itemData(5) is None and documents.itemText(5) == ""


@pytest.mark.serial
def test_mouse_and_keyboard_intents_on_real_rows(qtbot):
    documents = _list(qtbot, view("one"), view("two"), view("three"), active="one")
    documents.resize(280, 420)
    documents.show()
    qtbot.waitExposed(documents)
    opened = QSignalSpy(documents.documentSelected)
    rows = documents.list_widget
    second = rows.visualItemRect(documents.item_for("two"))
    assert second.height() == ROW_HEIGHT

    # The check box column checks without opening the document.
    qtbot.mouseClick(rows.viewport(), Qt.LeftButton, pos=QPoint(second.left() + 18, second.center().y()))
    assert documents.checked_document_ids() == ("two",)
    assert len(opened) == 0
    # Anywhere else on the row opens it.
    qtbot.mouseClick(rows.viewport(), Qt.LeftButton, pos=second.center())
    assert [call[0] for call in opened] == ["two"]

    # Arrow keys only move focus; Space checks and Enter opens.
    rows.setFocus()
    qtbot.keyClick(rows, Qt.Key_Down)
    assert rows.currentItem() is documents.item_for("three")
    assert documents.current_document_id == "two"
    qtbot.keyClick(rows, Qt.Key_Space)
    assert documents.checked_document_ids() == ("two", "three")
    qtbot.keyClick(rows, Qt.Key_Return)
    assert documents.current_document_id == "three"
    assert [call[0] for call in opened] == ["two", "three"]
    qtbot.keyClick(rows, Qt.Key_A, Qt.ControlModifier)
    assert documents.checked_document_ids() == ("one", "two", "three")
    qtbot.waitUntil(lambda: documents.batch_bar.isVisible())
    assert documents.batch_bar.geometry().bottom() <= documents.height()
