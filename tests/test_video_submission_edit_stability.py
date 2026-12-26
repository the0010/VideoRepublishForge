from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, Qt, pyqtSignal as Signal
from PyQt5.QtGui import QInputMethodEvent
from PyQt5.QtWidgets import QApplication, QScrollArea

from gui.bili_upload_queue import UploadTaskState
from gui.components.bili_archive_form import BiliArchiveForm
from gui.components.video_submission_templates import VideoSubmissionTemplates
from gui.pages.bili_upload_page import BiliUploadPage
from media_sink.models import UploadSettings
from media_source.embedded_metadata import VideoMetadata
from subforge_app.tag_groups import TagGroup, tag_groups_to_mapping


class _IdleQueue(QObject):
    task_added = Signal(str)
    task_updated = Signal(str)
    task_failed = Signal(str, object)
    task_removed = Signal(str)

    def tasks(self):
        return iter(())

    @staticmethod
    def counts():
        return {state: 0 for state in UploadTaskState}


class _EmptyDraftStore:
    def load(self):
        return ()


def _page(qtbot) -> BiliUploadPage:
    settings = UploadSettings()
    page = BiliUploadPage(
        settings=settings,
        service=SimpleNamespace(settings=settings),
        queue=_IdleQueue(),
        draft_store=_EmptyDraftStore(),
    )
    page._launch_media_discovery = lambda *_args: None
    qtbot.addWidget(page)
    return page


def _metadata(key: str, title: str) -> VideoMetadata:
    return VideoMetadata(
        key=key,
        title=title,
        description=f"Description for {title}",
        source_url=f"https://example.test/{key}",
        uploader="Uploader",
        handle="Uploader",
        media_path="",
        origin="online",
    )


def test_render_result_for_does_not_change_current_preview(qtbot) -> None:
    templates = VideoSubmissionTemplates()
    qtbot.addWidget(templates)
    templates.title_template_edit.setText("${title}")
    templates.description_template_edit.setPlainText("${desc}")
    templates.render_for({"title": "Current", "desc": "Current description"})
    before_values = dict(templates._render_values)
    before_result = templates._render_result
    before_title_preview = templates.title_preview_edit.text()
    before_description_preview = templates.description_preview_edit.toPlainText()

    result = templates.render_result_for(
        {"title": "Background", "desc": "Background description"}
    )

    assert result.title == "Background"
    assert result.description == "Background description"
    assert templates._render_values == before_values
    assert templates._render_result is before_result
    assert templates.title_preview_edit.text() == before_title_preview
    assert templates.description_preview_edit.toPlainText() == before_description_preview


def test_update_derived_text_leaves_other_archive_fields_alone(qtbot) -> None:
    form = BiliArchiveForm(UploadSettings())
    qtbot.addWidget(form)
    original_selection = form.selection()
    original_tags = form.archive_meta().tags
    changed_calls: list[None] = []
    form.changed.connect(lambda: changed_calls.append(None))

    assert form.update_derived_text("Rendered title", "Rendered description")

    assert form.title_edit.text() == "Rendered title"
    assert form.description_edit.toPlainText() == "Rendered description"
    assert form.selection() == original_selection
    assert form.archive_meta().tags == original_tags
    assert not changed_calls
    assert not form.update_derived_text("Rendered title", "Rendered description")


def test_template_edit_updates_records_without_restoring_the_archive_form(
    qtbot, monkeypatch
) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "First"))
    page.record_metadata(_metadata("b", "Second"))
    records = tuple(page.session.records)
    restore_calls: list[None] = []
    subtitle_calls: list[None] = []
    selector_clear_calls: list[None] = []
    form_type = type(page.archive_form)
    original_restore = form_type.restore_session_snapshot
    subtitle_type = type(page.archive_form.subtitle_list)
    original_set_tracks = subtitle_type.set_tracks
    selector_type = type(page.archive_selector)
    original_clear = selector_type.clear

    def count_restore(instance, snapshot):
        if instance is page.archive_form:
            restore_calls.append(None)
        return original_restore(instance, snapshot)

    def count_tracks(instance, tracks):
        if instance is page.archive_form.subtitle_list:
            subtitle_calls.append(None)
        return original_set_tracks(instance, tracks)

    def count_selector_clear(instance):
        if instance is page.archive_selector:
            selector_clear_calls.append(None)
        return original_clear(instance)

    monkeypatch.setattr(form_type, "restore_session_snapshot", count_restore)
    monkeypatch.setattr(subtitle_type, "set_tracks", count_tracks)
    monkeypatch.setattr(selector_type, "clear", count_selector_clear)
    page.templates_form.title_template_edit.setText("投稿：${title}")

    assert [record.archive_meta.title for record in records] == [
        "投稿：First",
        "投稿：Second",
    ]
    assert page.archive_form.title_edit.text() == page.session.current.archive_meta.title
    assert not restore_calls
    assert not subtitle_calls
    assert not selector_clear_calls


def test_tag_group_edits_keep_the_selected_group_and_deletion_uses_default(qtbot) -> None:
    form = BiliArchiveForm(UploadSettings())
    qtbot.addWidget(form)
    original = (
        TagGroup("Main", ("one",), is_default=True),
        TagGroup("Other", ("two",)),
    )
    form.set_tag_groups(original)
    form.tag_group_combo.setCurrentIndex(1)

    form.set_tag_groups(
        (
            original[0],
            TagGroup("Renamed", ("two",)),
        )
    )
    assert form.tag_group_combo.currentIndex() == 1
    assert form.tag_group_combo.currentText() == "Renamed"
    form.set_tag_groups(
        (original[0], TagGroup("Renamed", ("two", "three")))
    )
    assert form.tag_group_combo.currentIndex() == 1

    form.set_tag_groups((original[0], TagGroup("Third", ("four",))))
    form.set_tag_groups((original[0],))
    assert form.tag_group_combo.currentIndex() == 0
    assert form.tag_group_combo.currentText() == "Main"


def test_repeating_same_tag_groups_and_category_candidates_is_idempotent(
    qtbot, monkeypatch
) -> None:
    form = BiliArchiveForm(UploadSettings())
    qtbot.addWidget(form)
    assert not form.tag_group_combo.isEnabled()
    assert not form.tag_group_apply_button.isEnabled()

    empty_form = BiliArchiveForm(UploadSettings())
    qtbot.addWidget(empty_form)
    assert not empty_form.tag_group_combo.isEnabled()
    assert not empty_form.tag_group_apply_button.isEnabled()

    groups = (TagGroup("Main", ("one",), is_default=True),)
    form.set_tag_groups(groups)
    tag_combo = form.tag_group_combo
    empty_tag_combo = empty_form.tag_group_combo
    combo_type = type(tag_combo)
    original_clear = combo_type.clear
    clear_calls: list[object] = []
    changed_calls: list[object] = []
    empty_form.tag_groups_changed.connect(lambda: changed_calls.append(None))

    def tracked_clear(instance):
        if instance in (tag_combo, empty_tag_combo, form.category_candidate_combo):
            clear_calls.append(instance)
        return original_clear(instance)

    monkeypatch.setattr(combo_type, "clear", tracked_clear)
    empty_form.set_tag_groups(())
    empty_form.set_tag_groups(())
    assert not empty_form.tag_group_combo.isEnabled()
    assert not empty_form.tag_group_apply_button.isEnabled()
    assert empty_tag_combo not in clear_calls
    assert not changed_calls

    form.set_tag_groups(groups)
    form.set_category_recommendation(None)

    assert not clear_calls
    assert form.tag_group_combo.count() == 1
    assert form.category_candidate_combo.count() > 0


def test_source_edits_refresh_applied_tag_group_variables_without_rebuilding(
    qtbot, monkeypatch
) -> None:
    page = _page(qtbot)
    page.record_metadata(_metadata("a", "Title A"))
    page.templates_form.apply_settings(
        {
            "tag_groups": tag_groups_to_mapping((
                TagGroup(
                    "Variables", ("${name}", "${TRtitle}"), is_default=True
                ),
            ))
        }
    )
    page.source_form.uploader_edit.setText("New Author")
    page.source_form.translated_title_edit.setText("Localized A")

    form = page.archive_form
    assert form.tag_group_combo.currentText() == "Variables"
    form.tags_edit.clear()
    form.apply_selected_tag_group()
    assert form.archive_meta().tags == ("New Author", "Localized A")

    tag_combo = form.tag_group_combo
    combo_type = type(tag_combo)
    original_clear = combo_type.clear
    clear_calls: list[object] = []

    def tracked_clear(instance):
        if instance is tag_combo:
            clear_calls.append(instance)
        return original_clear(instance)

    monkeypatch.setattr(combo_type, "clear", tracked_clear)
    record = page.session.current
    assert record is not None
    page._apply_derived_fields(record.record_id)

    assert not clear_calls
    assert form.tag_group_combo.currentText() == "Variables"


@pytest.mark.serial
@pytest.mark.parametrize("size", [(1100, 900), (850, 700)])
def test_expanded_template_typing_keeps_focus_scroll_and_undo(qtbot, size) -> None:
    page = _page(qtbot)
    page.resize(*size)
    page.record_metadata(_metadata("a", "First"))
    page.show()
    qtbot.waitExposed(page)
    # 模板与标签组由「设置 → 投稿模板与标签组」接管；这里用同样的滚动区承载它。
    host = QScrollArea()
    host.setWidgetResizable(True)
    host.setWidget(page.take_templates_form())
    qtbot.addWidget(host)
    host.resize(size[0] - 300, size[1] - 300)
    host.show()
    qtbot.waitExposed(host)
    scroll_area = host
    title_edit = page.templates_form.title_template_edit
    description_edit = page.templates_form.description_template_edit
    scroll_bar = scroll_area.verticalScrollBar()

    def settle_layout() -> None:
        for _ in range(3):
            QApplication.processEvents()
            qtbot.wait(0)

    def scroll_to_editor(editor) -> int:
        scroll_area.ensureWidgetVisible(editor, 24, 48)
        settle_layout()
        assert scroll_bar.maximum() - scroll_bar.minimum() >= 96
        value = min(
            max(scroll_bar.value(), scroll_bar.minimum() + 40),
            scroll_bar.maximum() - 40,
        )
        scroll_bar.setValue(value)
        settle_layout()
        assert scroll_bar.value() - scroll_bar.minimum() >= 40
        assert scroll_bar.maximum() - scroll_bar.value() >= 40
        return scroll_bar.value()

    title_scroll_value = scroll_to_editor(title_edit)
    title_edit.setFocus()
    title_edit.clear()
    qtbot.keyClicks(title_edit, "X${title}")
    settle_layout()

    assert QApplication.focusWidget() is title_edit
    assert title_edit.text() == "X${title}"
    assert title_edit.cursorPosition() == len("X${title}")
    assert title_edit.isUndoAvailable()
    assert scroll_bar.value() == title_scroll_value
    qtbot.keyClick(title_edit, Qt.Key_Z, modifier=Qt.ControlModifier)
    settle_layout()
    assert title_edit.text() != "X${title}"
    assert QApplication.focusWidget() is title_edit
    assert scroll_bar.value() == title_scroll_value

    description_edit.clear()
    description_scroll_value = scroll_to_editor(description_edit)
    description_edit.setFocus()
    qtbot.keyClicks(description_edit, "Opening")
    qtbot.keyClick(description_edit, Qt.Key_Return)
    qtbot.keyClicks(description_edit, "${unknown}")
    settle_layout()
    assert description_edit.toPlainText() == "Opening\n${unknown}"
    assert QApplication.focusWidget() is description_edit
    assert description_edit.textCursor().position() == len("Opening\n${unknown}")
    assert description_edit.document().isUndoAvailable()
    assert "${unknown}" in page.templates_form.template_error_label.text()
    assert page.templates_form.template_error_label.isVisible()
    assert scroll_bar.value() == description_scroll_value

    qtbot.keyClick(description_edit, Qt.Key_Home)
    qtbot.keyClick(
        description_edit, Qt.Key_End, modifier=Qt.ShiftModifier
    )
    qtbot.keyClicks(description_edit, "${desc}")
    settle_layout()
    assert description_edit.toPlainText() == "Opening\n${desc}"
    assert QApplication.focusWidget() is description_edit
    assert description_edit.textCursor().position() == len("Opening\n${desc}")
    assert not page.templates_form.template_error_label.isVisible()
    assert scroll_bar.value() == description_scroll_value

    qtbot.keyClick(description_edit, Qt.Key_Z, modifier=Qt.ControlModifier)
    settle_layout()
    assert description_edit.toPlainText() == "Opening\n${unknown}"
    assert QApplication.focusWidget() is description_edit
    assert "${unknown}" in page.templates_form.template_error_label.text()
    assert page.templates_form.template_error_label.isVisible()
    assert scroll_bar.value() == description_scroll_value
    qtbot.keyClick(description_edit, Qt.Key_Home)
    qtbot.keyClick(
        description_edit, Qt.Key_End, modifier=Qt.ShiftModifier
    )
    qtbot.keyClicks(description_edit, "${desc}")
    settle_layout()
    assert description_edit.toPlainText() == "Opening\n${desc}"
    assert not page.templates_form.template_error_label.isVisible()
    assert scroll_bar.value() == description_scroll_value

    before_ime = description_edit.toPlainText()
    ime_event = QInputMethodEvent()
    ime_event.setCommitString("中文")
    QApplication.sendEvent(description_edit, ime_event)
    settle_layout()
    expected_with_ime = before_ime + "中文"
    assert description_edit.toPlainText() == expected_with_ime
    assert QApplication.focusWidget() is description_edit
    assert description_edit.textCursor().position() == len(expected_with_ime)
    assert description_edit.document().isUndoAvailable()
    assert scroll_bar.value() == description_scroll_value
    qtbot.keyClick(description_edit, Qt.Key_Z, modifier=Qt.ControlModifier)
    settle_layout()
    assert description_edit.toPlainText() == before_ime
    assert QApplication.focusWidget() is description_edit
    assert description_edit.textCursor().position() == len(before_ime)
    assert scroll_bar.value() == description_scroll_value
    ime_event = QInputMethodEvent()
    ime_event.setCommitString("中文")
    QApplication.sendEvent(description_edit, ime_event)
    settle_layout()
    assert description_edit.toPlainText() == expected_with_ime
    assert scroll_bar.value() == description_scroll_value

    page.templates_form.apply_settings(
        {
            "tag_groups": tag_groups_to_mapping((
                TagGroup("Main", ("one",), is_default=True),
                TagGroup("Selected", ("two",)),
            ))
        }
    )
    page.templates_form.tag_group_selector.setCurrentIndex(1)
    assert page.archive_form.tag_group_combo.currentText() == "Main"
    page.archive_form.tag_group_combo.setCurrentIndex(1)
    assert page.templates_form.tag_group_selector.currentIndex() == 1
    assert page.templates_form.tag_group_name_edit.text() == "Selected"
    assert page.archive_form.tag_group_combo.currentIndex() == 1
    assert page.archive_form.tag_group_combo.currentText() == "Selected"
    scroll_area.ensureWidgetVisible(page.templates_form.tag_group_name_edit)
    settle_layout()
    page.templates_form.tag_group_name_edit.setFocus()
    page.templates_form.tag_group_name_edit.selectAll()
    scroll_value = scroll_bar.value()
    qtbot.keyClicks(page.templates_form.tag_group_name_edit, "Renamed")
    settle_layout()
    assert QApplication.focusWidget() is page.templates_form.tag_group_name_edit
    assert page.templates_form.tag_group_name_edit.text() == "Renamed"
    assert page.templates_form.tag_group_selector.currentIndex() == 1
    assert page.archive_form.tag_group_combo.currentText() == "Renamed"
    assert page.archive_form.tag_group_combo.currentIndex() == 1
    assert scroll_bar.value() == scroll_value

    page.templates_form.tag_group_tags_edit.setFocus()
    scroll_value = scroll_bar.value()
    qtbot.keyClicks(page.templates_form.tag_group_tags_edit, ",new")
    settle_layout()
    assert QApplication.focusWidget() is page.templates_form.tag_group_tags_edit
    assert page.templates_form.tag_group_tags_edit.text().endswith(",new")
    assert page.archive_form.tag_group_combo.currentText() == "Renamed"
    assert page.archive_form.tag_group_combo.currentIndex() == 1
    assert scroll_bar.value() == scroll_value
