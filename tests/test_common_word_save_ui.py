from __future__ import annotations

import json
from dataclasses import replace

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtWidgets import QDialog, QStyle, QStyleOptionButton
from qfluentwidgets import CheckBox

from core.terms.common_word_risk import check_rules
from core.terms import common_word_risk
from core.terms.glossary_save import commit_glossary
from core.terms.matching import Rule
from gui.common_word_warning import CommonWordWarningDialog, effect_text
from gui.glossary_dialog import GlossaryDialog
from gui.proper_noun_dialog import ProperNounDialog
from gui.term_confirmation_dialog import TermConfirmationDialog, TARGET_GLOSSARY
from gui.subtitle_check_dialog import SubtitleCheckDialog
from tests.test_subtitle_check_ui import window, _report
from tests.support import save_glossary_fixture
from subforge_app.glossary_manager import GlossaryManager


def click_selector(qtbot, selector):
    selector.ensurePolished()
    option = QStyleOptionButton()
    option.initFrom(selector)
    indicator = selector.style().subElementRect(
        QStyle.SE_CheckBoxIndicator, option, selector
    )
    qtbot.mouseClick(selector, Qt.LeftButton, pos=indicator.center())


@pytest.fixture(autouse=True)
def _use_embedded_fallback_only(monkeypatch):
    monkeypatch.setattr(
        common_word_risk,
        "_load_common_word_backend",
        lambda: (None, "内置词表 test", "fallback-test-digest"),
    )


@pytest.fixture
def seed(window):
    window.glossary.set_items([Rule("minute", "Minitech"), Rule("silver", "silver", False),
                              Rule("Wembuu", "Wembu")])
    save_glossary_fixture(window.glossary)
    return window.glossary


def choose(monkeypatch, accepted):
    calls = []
    def modal(dialog, *_args):
        calls.append(dialog)
        return QDialog.Accepted if accepted else QDialog.Rejected
    monkeypatch.setattr("gui.common_word_warning.exec_modal", modal)
    return calls


@pytest.mark.parametrize("accepted", [False, True])
def test_management_scans_hidden_disabled_and_existing_rules_each_save(window, seed, qtbot, monkeypatch, accepted):
    calls = choose(monkeypatch, accepted)
    before = seed._terms_store.path.read_bytes()
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    dialog.search_edit.setText("Wembuu")
    dialog.table.item(2, 2).setText("NewWembu")
    draft = dialog._collect_values()
    dialog._on_ok()
    assert len(calls) == 1
    assert calls[0].table.rowCount() == 2
    assert calls[0].table.item(1, 4).text() == "未启用"
    assert seed.rules[2].target == "Wembu"
    assert seed._terms_store.path.read_bytes() == before
    assert dialog._collect_values() == draft
    assert dialog.search_edit.text() == "Wembuu"
    assert dialog.table.isRowHidden(0)
    if accepted:
        commit_glossary(seed, dialog.pending_items, dialog.risk_decision)
        assert seed.rules[2].target == "NewWembu"
        assert not seed.rules[1].enable
        second = GlossaryDialog(seed, window)
        qtbot.addWidget(second)
        second._on_ok()
        assert len(calls) == 2  # Unedited existing rules have no exemption.
        second.reject()
    else:
        assert dialog.result() != QDialog.Accepted
    dialog.reject()


def test_parent_and_child_confirm_once_and_preserve_proper_nouns(window, seed, monkeypatch):
    calls = choose(monkeypatch, True)
    window.proper_noun_manager.upsert("Ada", "艾达")
    window.proper_noun_manager.auto_save()
    def manage(dialog, *_args):
        dialog._on_ok()
        return dialog.result()
    monkeypatch.setattr("gui.main_window.exec_modal", manage)
    window._on_manage_glossary()
    assert len(calls) == 1
    assert window.proper_noun_manager.entries[0].source == "Ada"
    assert seed._terms_store.load_section("proper_nouns")[0]["source"] == "Ada"
    window._on_manage_glossary()
    assert len(calls) == 2


@pytest.mark.parametrize("accepted", [False, True])
def test_single_add_checks_entire_candidate_and_preserves_edits(window, seed, qtbot, monkeypatch, accepted):
    calls = []
    def modal(dialog, *_args):
        calls.append(dialog)
        if accepted:
            dialog.close_all()
        return QDialog.Accepted if accepted else QDialog.Rejected
    monkeypatch.setattr("gui.common_word_warning.exec_modal", modal)
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Zzarro", seed, window)
    qtbot.addWidget(dialog)
    dialog.target_edit.setText("Zarro")
    before = seed._terms_store.path.read_bytes()
    dialog._on_ok()
    assert len(calls) == 1
    assert calls[0].table.rowCount() == 2
    assert seed.find_index_by_source("Zzarro") == -1
    if accepted:
        check = SubtitleCheckDialog(_report(), seed, window.proper_noun_manager, window)
        qtbot.addWidget(check)
        check._commit(dialog.confirmation(), seed)
        assert seed.find_index_by_source("Zzarro") == 3
        assert [rule.enable for rule in seed.rules] == [False, False, True, True]
        assert len(calls) == 1
        assert len(check.confirmations) == 1
        check.close()
    else:
        assert dialog.confirmation() is None
        assert dialog.source_edit.text() == "Zzarro"
        assert dialog.target_edit.text() == "Zarro"
        assert seed._terms_store.path.read_bytes() == before
    dialog.reject()


def test_single_confirmation_invalidated_before_commit(window, seed, qtbot, monkeypatch):
    choose(monkeypatch, True)
    dialog = TermConfirmationDialog(TARGET_GLOSSARY, "Wembuu", seed, window)
    qtbot.addWidget(dialog)
    dialog.target_edit.setText("NewWembu")
    dialog._on_ok()
    seed.rules[0].target = "Changed"  # Models deliberately return shallow copies.
    before = seed._terms_store.path.read_bytes()
    check = SubtitleCheckDialog(_report(), seed, window.proper_noun_manager, window)
    qtbot.addWidget(check)
    check._commit(dialog.confirmation(), seed)
    assert seed.rules[2].target == "Wembu"
    assert check.confirmations == []
    assert seed._terms_store.path.read_bytes() == before
    seed.set_items(GlossaryManager(terms_store=seed._terms_store).rules)
    check.close()
    dialog.reject()


@pytest.mark.parametrize("accepted", [False, True])
def test_direct_import_reads_candidate_before_warning(window, seed, monkeypatch, tmp_path, accepted):
    path = tmp_path / "import.json"
    path.write_text(json.dumps([Rule("silver", "SilverIsMe").to_dict()]), encoding="utf-8")
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: (str(path), ""))
    before = seed._terms_store.path.read_bytes()
    original = seed.rules
    calls = []
    def modal(dialog, *_args):
        assert seed.rules == original
        assert seed._terms_store.path.read_bytes() == before
        calls.append(dialog)
        if accepted:
            dialog.close_all()
        return QDialog.Accepted if accepted else QDialog.Rejected
    monkeypatch.setattr("gui.common_word_warning.exec_modal", modal)
    changed = []
    monkeypatch.setattr(window, "_on_terms_changed", lambda *args: changed.append(True))
    window._on_import_glossary()
    assert len(calls) == 1
    if accepted:
        assert seed.rules == [Rule("silver", "SilverIsMe", False)]
        assert changed == [True]
    else:
        assert seed.rules == original
        assert seed._terms_store.path.read_bytes() == before
        assert changed == []


@pytest.mark.parametrize("existing", [False, True])
def test_export_cancel_does_not_create_or_overwrite(window, seed, qtbot, monkeypatch, tmp_path, existing):
    choose(monkeypatch, False)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    path = tmp_path / "out.json"
    if existing:
        path.write_bytes(b"original")
    before = seed._terms_store.path.read_bytes()
    assert not dialog.export_to(str(path))
    assert path.read_bytes() == b"original" if existing else not path.exists()
    assert seed._terms_store.path.read_bytes() == before
    dialog.reject()


def test_export_batch_close_writes_final_copy_without_mutating_manager(window, seed, qtbot, monkeypatch, tmp_path):
    calls = []

    def close_risks(warning, *_args):
        calls.append(warning)
        warning.close_all()
        return QDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", close_risks)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    path = tmp_path / "out.json"
    before_items = [rule.to_dict() for rule in seed.rules]
    assert dialog.export_to(str(path))
    exported = json.loads(path.read_text(encoding="utf-8"))
    assert [record["enable"] for record in exported] == [False, False, True]
    assert [rule.to_dict() for rule in seed.rules] == before_items
    assert len(calls) == 1
    dialog.reject()


def test_copy_cancel_leaves_no_body_or_index(window, seed, monkeypatch):
    calls = choose(monkeypatch, False)
    monkeypatch.setattr("gui.main_window.ask_preset_name", lambda *args: "copy")
    original = window._term_preset_catalog.list()
    window._on_copy_term_preset()
    assert len(calls) == 1
    assert window._term_preset_catalog.list() == original
    assert not window._term_preset_catalog._index_path.exists()
    assert not window._term_preset_catalog._presets_dir.exists()


def test_copy_batch_close_changes_only_new_preset(window, seed, monkeypatch):
    def close_risks(warning, *_args):
        warning.close_all()
        return QDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", close_risks)
    monkeypatch.setattr("gui.main_window.ask_preset_name", lambda *args: "copy")
    source_before = [rule.to_dict() for rule in seed.rules]
    window._on_copy_term_preset()
    assert [rule.to_dict() for rule in seed.rules] == source_before
    copied = window._term_preset_catalog.open(window._current_term_preset_id)
    assert [rule.enable for rule in copied.glossary.rules] == [False, False, True]


def test_preset_switch_rename_and_proper_noun_save_do_not_warn(window, seed, qtbot, monkeypatch):
    calls = choose(monkeypatch, False)
    dialog = ProperNounDialog(window.proper_noun_manager, window)
    qtbot.addWidget(dialog)
    dialog._on_ok()
    window.proper_noun_manager.auto_save()
    preset = window._term_preset_catalog.create("empty")
    window._term_preset_catalog.rename(preset.id, "renamed")
    assert window._activate_term_preset(preset.id, persist=False)
    assert window._activate_term_preset("default", persist=False)
    assert calls == []


def test_embedded_fallback_uses_normal_complete_warning(window, seed, qtbot, monkeypatch):
    calls = choose(monkeypatch, True)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    dialog._on_ok()
    assert calls[0].windowTitle() == "这些规则的源文本包含常用词"
    assert calls[0].save_button.text() == "仍然保存"
    assert dialog.risk_decision.report.status == "complete"
    dialog.reject()


def test_close_with_no_changes_does_not_save_glossary(window, seed, monkeypatch):
    calls = choose(monkeypatch, False)
    monkeypatch.setattr(seed, "auto_save", lambda: pytest.fail("redundant glossary save"))
    event = QCloseEvent()
    completions = []
    monkeypatch.setattr(window, "_flush_work_sessions_for_close", lambda: completions.append(True))
    window.closeEvent(event)
    assert not event.isAccepted()
    assert completions == [True]
    window._session_flush_complete = True
    final_event = QCloseEvent()
    window.closeEvent(final_event)
    assert final_event.isAccepted()
    assert calls == []


def test_close_pending_cancel_happens_before_shutdown(window, seed, monkeypatch):
    calls = choose(monkeypatch, False)
    seed.set_items(seed.candidate_upsert("Zzarro", "Zarro"))
    before = seed._terms_store.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(window.translation_controller._translation_tasks, "begin_closing", lambda: pytest.fail("shutdown before decision"))
        event = QCloseEvent()
        window.closeEvent(event)
    assert not event.isAccepted()
    assert len(calls) == 1
    assert seed._terms_store.path.read_bytes() == before
    seed.set_items(GlossaryManager(terms_store=seed._terms_store).rules)


def test_warning_explains_disabled_identical_case_and_different_effects():
    report = check_rules([Rule("minute", "Minitech"), Rule("silver", "silver"),
                          Rule("Silver", "SILVER", False)])
    assert "普通句" in effect_text(report.risks[0])
    assert "源和目标相同" in effect_text(report.risks[1])
    assert "未启用" in effect_text(report.risks[2])
    assert "大小写" in effect_text(report.risks[2])


def test_warning_checkbox_state_controls_pending_close_and_restore(qtbot):
    from gui.term_table_dialog import _checkbox_from_cell

    rules = [Rule("Wembuu", "Wembu"), Rule("minute", "Minitech"),
             Rule("silver", "silver", False), Rule("Silver", "SILVER")]
    before = [rule.to_dict() for rule in rules]
    dialog = CommonWordWarningDialog(check_rules(rules))
    qtbot.addWidget(dialog)
    assert dialog.table.columnCount() == 5
    assert dialog.table.rowCount() == 3
    assert all(isinstance(_checkbox_from_cell(dialog.table, row), CheckBox)
               for row in range(3))
    assert [selector.isChecked() for selector in dialog._selectors] == [True, False, True]
    assert [selector.isEnabled() for selector in dialog._selectors] == [True, False, True]

    minute_row = next(i for i, risk in enumerate(dialog._risks_by_view_row)
                      if risk.row_index == 1)
    off_row = next(i for i, risk in enumerate(dialog._risks_by_view_row)
                   if risk.row_index == 2)
    second_enabled_row = next(i for i, risk in enumerate(dialog._risks_by_view_row)
                              if risk.row_index == 3)
    click_selector(qtbot, dialog._selectors[minute_row])

    assert dialog.disabled_rows == {1}
    assert dialog._selectors[minute_row].isEnabled()
    assert not dialog._selectors[minute_row].isChecked()
    assert dialog.table.item(minute_row, 4).text() == "待关闭"
    assert "确认保存后生效" in dialog.table.item(minute_row, 4).toolTip()
    assert dialog._selectors[off_row].isChecked() is False
    assert dialog._selectors[off_row].isEnabled() is False
    assert dialog._selectors[second_enabled_row].isChecked()
    assert "1 条保留启用" in dialog.summary_label.text()
    assert "1 条待关闭" in dialog.summary_label.text()
    assert dialog.save_button.text() == "关闭并保存"
    assert dialog.close_all_button.isEnabled()
    assert dialog.restore_button.isEnabled()

    click_selector(qtbot, dialog._selectors[minute_row])
    assert dialog.disabled_rows == set()
    assert dialog.table.item(minute_row, 4).text() == "启用"
    assert dialog.save_button.text() == "仍然保存"
    click_selector(qtbot, dialog._selectors[minute_row])
    dialog.close_all_button.click()
    assert dialog.disabled_rows == {1, 3}
    assert all(not dialog._selectors[row].isChecked()
               for row, risk in enumerate(dialog._risks_by_view_row) if risk.enabled)
    for row, risk in enumerate(dialog._risks_by_view_row):
        if risk.enabled:
            assert dialog.table.item(row, 4).text() == "待关闭"
            for column in (1, 2, 3, 4):
                assert "待关闭，确认保存后生效" in dialog.table.item(row, column).toolTip()
    assert dialog._selectors[off_row].isChecked() is False
    assert dialog._selectors[off_row].isEnabled() is False
    assert not dialog.close_all_button.isEnabled()
    assert dialog.restore_button.isEnabled()
    dialog.close_all()
    assert dialog.disabled_rows == {1, 3}

    dialog.restore_button.click()
    assert dialog.disabled_rows == set()
    assert all(dialog._selectors[row].isChecked()
               for row, risk in enumerate(dialog._risks_by_view_row) if risk.enabled)
    assert dialog.table.item(minute_row, 4).text() == "启用"
    assert dialog.table.item(minute_row, 4).toolTip() == (
        f"{effect_text(dialog._risks_by_view_row[minute_row])}\n"
        f"命中词：{dialog._risks_by_view_row[minute_row].matched_entry}"
    )
    assert not dialog.restore_button.isEnabled()
    dialog.restore_original()
    assert [rule.to_dict() for rule in rules] == before
    dialog.reject()
    assert [rule.to_dict() for rule in rules] == before


def test_unavailable_warning_disables_selectors_and_batch_actions(qtbot):
    report = replace(
        check_rules([Rule("minute", "Minitech")]),
        status="unavailable",
        diagnostic="test",
    )
    dialog = CommonWordWarningDialog(report)
    qtbot.addWidget(dialog)
    assert dialog._selectors
    assert all(not selector.isEnabled() for selector in dialog._selectors)
    assert not dialog.close_all_button.isEnabled()
    assert not dialog.restore_button.isEnabled()

    dialog.close_all()
    dialog.restore_original()
    dialog._selectors[0].setChecked(False)
    dialog._on_selector_changed(0)
    assert dialog.disabled_rows == set()
    assert dialog._selectors[0].isChecked()
    assert not dialog._selectors[0].isEnabled()


@pytest.mark.parametrize(
    ("mode", "expected_disabled"),
    [("keep", ()), ("disable", (0,)), ("disable_then_restore", ())],
)
def test_management_mixed_checkbox_modes_commit_current_selection(
    window, seed, qtbot, monkeypatch, mode, expected_disabled
):
    mixed_rules = [
        Rule("minute", "Minitech"),
        Rule("silver", "silver", False),
        Rule("Silver", "SILVER"),
        Rule("Wembuu", "Wembu"),
    ]
    seed.set_items(mixed_rules)
    original = [rule.to_dict() for rule in seed.rules]
    warning_calls = []

    def decide(warning, *_args):
        warning_calls.append(warning)
        view_row = next(
            row for row, risk in enumerate(warning._risks_by_view_row)
            if risk.row_index == 0
        )
        selector = warning._selectors[view_row]
        if mode in {"disable", "disable_then_restore"}:
            click_selector(qtbot, selector)
        if mode == "disable_then_restore":
            click_selector(qtbot, selector)
        return QDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", decide)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    dialog._on_ok()

    expected_rows = set(expected_disabled)
    assert len(warning_calls) == 1
    assert warning_calls[0].disabled_rows == expected_rows
    assert dialog.risk_decision.disabled_rows == tuple(sorted(expected_rows))
    commit_glossary(seed, dialog.pending_items, dialog.risk_decision)
    expected_enabled = [record["enable"] for record in original]
    for row in expected_rows:
        expected_enabled[row] = False
    assert [rule.enable for rule in seed.rules] == expected_enabled
    assert [rule.source for rule in seed.rules] == [
        "minute", "silver", "Silver", "Wembuu"
    ]
    assert seed.rules[1].enable is False
    assert seed.rules[3].enable is True


def test_management_single_uncheck_rejection_leaves_rules_and_file_unchanged(
    window, seed, qtbot, monkeypatch
):
    mixed_rules = [
        Rule("minute", "Minitech"),
        Rule("silver", "silver", False),
        Rule("Silver", "SILVER"),
        Rule("Wembuu", "Wembu"),
    ]
    seed.set_items(mixed_rules)
    original = [rule.to_dict() for rule in seed.rules]
    original_file = seed._terms_store.path.read_bytes()
    warning_calls = []

    def cancel_after_uncheck(warning, *_args):
        warning_calls.append(warning)
        view_row = next(
            row for row, risk in enumerate(warning._risks_by_view_row)
            if risk.row_index == 0
        )
        click_selector(qtbot, warning._selectors[view_row])
        return QDialog.Rejected

    monkeypatch.setattr("gui.common_word_warning.exec_modal", cancel_after_uncheck)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    dialog._on_ok()
    assert len(warning_calls) == 1
    assert warning_calls[0].disabled_rows == {0}
    assert dialog.result() != QDialog.Accepted
    assert [rule.to_dict() for rule in seed.rules] == original
    assert seed._terms_store.path.read_bytes() == original_file


def test_management_batch_close_persists_only_risk_rules_and_keeps_order(window, seed, monkeypatch):
    calls = []

    def close_risks(dialog, *_args):
        calls.append(dialog)
        dialog.close_all()
        return QDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", close_risks)
    dialog = GlossaryDialog(seed, window)
    dialog._on_ok()
    assert len(calls) == 1
    assert calls[0].disabled_rows == {0}
    commit_glossary(seed, dialog.pending_items, dialog.risk_decision)
    assert [rule.source for rule in seed.rules] == ["minute", "silver", "Wembuu"]
    assert [rule.enable for rule in seed.rules] == [False, False, True]


def test_cancel_after_batch_close_keeps_draft_manager_and_file_unchanged(window, seed, qtbot, monkeypatch):
    calls = []

    def close_then_cancel(dialog, *_args):
        calls.append(dialog)
        dialog.close_all()
        return QDialog.Rejected

    monkeypatch.setattr("gui.common_word_warning.exec_modal", close_then_cancel)
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    draft = dialog._collect_values()
    original_items = [rule.to_dict() for rule in seed.rules]
    original_file = seed._terms_store.path.read_bytes()
    dialog._on_ok()
    assert len(calls) == 1
    assert dialog.result() != QDialog.Accepted
    assert dialog._collect_values() == draft
    assert [rule.to_dict() for rule in seed.rules] == original_items
    assert seed._terms_store.path.read_bytes() == original_file
    dialog.reject()


@pytest.mark.parametrize("operation", ["save", "export"])
def test_dialog_draft_changed_during_warning_invalidates_decision(window, seed, qtbot, monkeypatch, tmp_path, operation):
    dialog = GlossaryDialog(seed, window)
    qtbot.addWidget(dialog)
    def modal(*args):
        dialog.table.item(2, 2).setText("ChangedWhileWarningOpen")
        return QDialog.Accepted
    monkeypatch.setattr("gui.common_word_warning.exec_modal", modal)
    before = seed._terms_store.path.read_bytes()
    if operation == "save":
        dialog._on_ok()
        assert dialog.result() != QDialog.Accepted
    else:
        target = tmp_path / "export.json"
        assert not dialog.export_to(str(target))
        assert not target.exists()
    assert seed._terms_store.path.read_bytes() == before
    assert seed.rules[2].target == "Wembu"
    dialog.reject()


def test_risky_parent_save_failure_sends_no_success_refresh(window, seed, monkeypatch):
    calls = []

    def close_and_accept(warning, *_args):
        calls.append(warning)
        warning.close_all()
        return QDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", close_and_accept)
    before = seed._terms_store.path.read_bytes()
    original = seed.rules
    changed = []
    monkeypatch.setattr(window, "_on_terms_changed", lambda *args: changed.append(True))
    def manage(dialog, *args):
        dialog.table.item(2, 2).setText("Candidate")
        dialog._on_ok()
        return dialog.result()
    monkeypatch.setattr("gui.main_window.exec_modal", manage)
    monkeypatch.setattr(seed, "auto_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    window._on_manage_glossary()
    assert len(calls) == 1
    assert seed.rules == original
    assert seed._terms_store.path.read_bytes() == before
    assert changed == []


def test_direct_import_target_switched_during_warning_preserves_both_presets(window, seed, monkeypatch, tmp_path):
    preset = window._term_preset_catalog.create("other")
    before = seed._terms_store.path.read_bytes()
    imported = tmp_path / "import.json"
    imported.write_text(json.dumps([Rule("silver", "SilverIsMe").to_dict()]), encoding="utf-8")
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: (str(imported), ""))
    def modal(*args):
        assert window._activate_term_preset(preset.id, persist=False)
        return QDialog.Accepted
    monkeypatch.setattr("gui.common_word_warning.exec_modal", modal)
    window._on_import_glossary()
    assert window.glossary.rules == []
    assert seed._terms_store.path.read_bytes() == before
    assert window._term_preset_catalog.open(preset.id).glossary.rules == []


@pytest.mark.serial
@pytest.mark.parametrize("dark", [False, True])
def test_warning_long_list_in_both_themes(qtbot, tmp_path, dark):
    from PyQt5.QtWidgets import QApplication
    from qfluentwidgets import Theme, qconfig
    from gui.fluent_theme import apply_fluent_theme
    from gui.term_table_dialog import _checkbox_from_cell
    previous = qconfig.themeMode.value
    try:
        apply_fluent_theme(QApplication.instance(), Theme.DARK if dark else Theme.LIGHT)
        rules = [Rule("minute", "Minitech"), Rule("silver", "silver", False), Rule("Silver", "SILVER")]
        rules += [Rule("dream", "DreamName", False) for _ in range(97)]
        dialog = CommonWordWarningDialog(check_rules(rules))
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitExposed(dialog)
        assert dialog.table.rowCount() == 100
        assert dialog.table.verticalScrollBar().maximum() > 0
        assert isinstance(_checkbox_from_cell(dialog.table, 0), CheckBox)
        assert dialog.table.rowHeight(0) >= dialog._selectors[0].sizeHint().height()
        assert dialog.table.columnWidth(0) >= dialog._selectors[0].sizeHint().width()
        assert dialog.table.item(0, 2).text() == "minute"
        click_selector(qtbot, dialog._selectors[0])
        assert dialog.table.item(0, 4).text() == "待关闭"
        assert "确认保存后生效" in dialog.table.item(0, 4).toolTip()
        assert not dialog._selectors[1].isChecked()
        assert not dialog._selectors[1].isEnabled()
        assert dialog.table.item(1, 4).text() == "未启用"
        path = tmp_path / ("warning-dark.png" if dark else "warning-light.png")
        screenshot = dialog.grab()
        background = screenshot.toImage().pixelColor(2, 2).lightness()
        assert background < 128 if dark else background > 128
        assert screenshot.save(str(path))
        print(f"Warning visual QA: {path}")
        dialog.table.scrollToBottom()
        qtbot.mouseClick(dialog.save_button, Qt.LeftButton)
        assert dialog.result() == QDialog.Accepted
    finally:
        apply_fluent_theme(QApplication.instance(), previous)


@pytest.mark.serial
@pytest.mark.parametrize("key", [Qt.Key_Return, Qt.Key_Escape])
def test_real_warning_keys_default_to_return(qtbot, key):
    dialog = CommonWordWarningDialog(check_rules([Rule("minute", "Minitech")]))
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert dialog.return_button.isDefault()
    assert not dialog.save_button.isDefault()
    qtbot.keyClick(dialog, key)
    assert dialog.result() == QDialog.Rejected
    assert not dialog.isVisible()
