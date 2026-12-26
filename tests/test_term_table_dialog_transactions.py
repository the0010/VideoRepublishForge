"""P8：词表对话框的事务语义。

Gate：导入/编辑/删除后取消，live manager 与 canonical `terms.json` 不变；
用户明确执行的导出目标文件保留。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.support import save_glossary_fixture

from subforge_app.glossary_manager import GlossaryManager
from gui.glossary_dialog import GlossaryDialog
from gui.proper_noun_dialog import ProperNounDialog
from core.terms.matching import Rule
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager
from gui.term_table_dialog import _checkbox_from_cell


_IMPORTED = [
    {"source": "Imported", "target": "导入的", "enable": True},
]


@pytest.mark.parametrize("proper_nouns", [False, True])
def test_select_all_delete_and_cancel_leave_values_and_storage_untouched(
    qtbot, terms_path, proper_nouns
):
    manager = ProperNounManager() if proper_nouns else GlossaryManager()
    item_type = ProperNounEntry if proper_nouns else Rule
    manager.set_items([item_type("Alice", "甲"), item_type("Bob", "乙", enable=False)])
    if proper_nouns:
        manager.auto_save()
    else:
        save_glossary_fixture(manager)
    original = terms_path.read_bytes()
    original_items = [item.to_dict() for item in manager.items]
    dialog = ProperNounDialog(manager) if proper_nouns else GlossaryDialog(manager)
    qtbot.addWidget(dialog)
    draft = dialog._collect_values()

    dialog.btn_select_all.click()

    assert {index.row() for index in dialog.table.selectedIndexes()} == {0, 1}
    assert dialog._collect_values() == draft
    assert [item.to_dict() for item in manager.items] == original_items
    assert terms_path.read_bytes() == original
    dialog.btn_delete.click()
    assert dialog.table.rowCount() == 0
    dialog.reject()
    assert [item.to_dict() for item in manager.items] == original_items
    assert terms_path.read_bytes() == original


def test_proper_noun_enable_checkbox_commits_on_ok(qtbot, terms_path):
    manager = ProperNounManager()
    manager.set_items([ProperNounEntry("Alice", "甲")])
    manager.auto_save()
    dialog = ProperNounDialog(manager)
    qtbot.addWidget(dialog)
    assert dialog.column_labels == ["启用", "源文本", "目标文本"]
    _checkbox_from_cell(dialog.table, 0, 0).setChecked(False)
    assert manager.entries[0].enable is True
    dialog._on_ok()
    assert manager.entries[0].enable is False
    # 与主窗口一致：对话框接受草稿后，调用方才持久化。
    manager.auto_save()
    assert ProperNounManager().entries[0].enable is False


@pytest.fixture
def terms_path(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "terms.json"
    monkeypatch.setattr("core.terms.storage._DEFAULT_TERMS_PATH", path)
    return path


@pytest.fixture
def glossary(terms_path) -> GlossaryManager:
    manager = GlossaryManager()
    manager.set_items([Rule("Zzarro", "扎罗")])
    manager.auto_save()
    return manager


def _dialog(qtbot, glossary) -> GlossaryDialog:
    dialog = GlossaryDialog(glossary)
    qtbot.addWidget(dialog)
    return dialog


def _visible_sources(dialog) -> set[str]:
    return {
        dialog._row_values(row)[dialog._source_column]
        for row in range(dialog.table.rowCount())
        if not dialog.table.isRowHidden(row)
    }


def _canonical(terms_path: Path) -> list:
    if not terms_path.exists():
        return []
    return json.loads(terms_path.read_text(encoding="utf-8")).get("glossary", [])


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------
def test_import_only_touches_the_draft(qtbot, glossary, terms_path, tmp_path):
    source = tmp_path / "import.json"
    source.write_text(json.dumps(_IMPORTED), encoding="utf-8")

    dialog = _dialog(qtbot, glossary)
    assert dialog.import_from(str(source)) is True

    assert [row for row in range(dialog.table.rowCount())], "草稿里已经有导入的行"
    assert dialog.table.item(0, 1).text() == "Imported"
    assert [rule.source for rule in glossary.rules] == ["Zzarro"], "live manager 未被修改"
    assert [entry["source"] for entry in _canonical(terms_path)] == ["Zzarro"]
    dialog.close()


def test_cancel_after_import_leaves_everything_untouched(qtbot, glossary, terms_path, tmp_path):
    source = tmp_path / "import.json"
    source.write_text(json.dumps(_IMPORTED), encoding="utf-8")

    dialog = _dialog(qtbot, glossary)
    dialog.import_from(str(source))
    dialog.reject()

    assert [rule.source for rule in glossary.rules] == ["Zzarro"]
    assert [entry["source"] for entry in _canonical(terms_path)] == ["Zzarro"]
    dialog.close()


def test_ok_after_import_commits_the_draft(qtbot, glossary, terms_path, tmp_path, monkeypatch):
    source = tmp_path / "import.json"
    source.write_text(json.dumps(_IMPORTED), encoding="utf-8")

    dialog = _dialog(qtbot, glossary)
    dialog.import_from(str(source))

    warnings = []

    def accept_warning(warning, *_args):
        warnings.append(warning)
        return GlossaryDialog.Accepted

    monkeypatch.setattr("gui.common_word_warning.exec_modal", accept_warning)
    dialog._on_ok()
    assert len(warnings) == 1
    assert warnings[0].table.item(0, 2).text() == "Imported"

    from core.terms.glossary_save import commit_glossary
    assert glossary.rules[0].source == "Zzarro"
    commit_glossary(glossary, dialog.pending_items, dialog.risk_decision)
    assert [rule.source for rule in glossary.rules] == ["Imported"]
    dialog.close()


def test_failed_import_reports_and_keeps_the_draft(qtbot, glossary, tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{ not json", encoding="utf-8")

    dialog = _dialog(qtbot, glossary)
    assert dialog.import_from(str(broken)) is False
    assert dialog.table.item(0, 1).text() == "Zzarro"
    assert [rule.source for rule in glossary.rules] == ["Zzarro"]
    dialog.close()


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def test_export_reads_the_draft_without_committing(qtbot, glossary, terms_path, tmp_path):
    dialog = _dialog(qtbot, glossary)
    dialog.table.item(0, 1).setText("EditedOnly")
    target = tmp_path / "exported.json"

    assert dialog.export_to(str(target)) is True
    payload = json.loads(target.read_text(encoding="utf-8"))

    assert [entry["source"] for entry in payload] == ["EditedOnly"], "导出用的是草稿"
    assert [rule.source for rule in glossary.rules] == ["Zzarro"], "导出不是一次隐式提交"
    assert [entry["source"] for entry in _canonical(terms_path)] == ["Zzarro"]
    dialog.close()


def test_cancel_after_export_keeps_the_exported_file(qtbot, glossary, terms_path, tmp_path):
    dialog = _dialog(qtbot, glossary)
    target = tmp_path / "exported.json"
    dialog.export_to(str(target))
    dialog.reject()

    assert target.exists(), "用户明确执行的导出必须保留"
    assert [rule.source for rule in glossary.rules] == ["Zzarro"]
    assert [entry["source"] for entry in _canonical(terms_path)] == ["Zzarro"]
    dialog.close()


# ---------------------------------------------------------------------------
# 编辑与删除
# ---------------------------------------------------------------------------
def test_cancel_after_edit_and_delete_changes_nothing(qtbot, glossary, terms_path):
    glossary.set_items([Rule("Zzarro", "扎罗"), Rule("Qqxx", "奇")])
    glossary.auto_save()

    dialog = _dialog(qtbot, glossary)
    dialog.table.item(0, 2).setText("改过的译文")
    dialog.table.removeRow(1)
    dialog.reject()

    assert [(rule.source, rule.target) for rule in glossary.rules] == [
        ("Qqxx", "奇"),
        ("Zzarro", "扎罗"),
    ] or [(rule.source, rule.target) for rule in glossary.rules] == [
        ("Zzarro", "扎罗"),
        ("Qqxx", "奇"),
    ]
    assert len(_canonical(terms_path)) == 2
    dialog.close()


def test_ok_commits_edits(qtbot, glossary, terms_path):
    dialog = _dialog(qtbot, glossary)
    dialog.table.item(0, 2).setText("改过的译文")
    dialog._on_ok()

    from core.terms.glossary_save import commit_glossary
    assert glossary.rules[0].target == "扎罗"
    commit_glossary(glossary, dialog.pending_items, dialog.risk_decision)
    assert glossary.rules[0].target == "改过的译文"
    dialog.close()


# ---------------------------------------------------------------------------
# 加载保护
# ---------------------------------------------------------------------------
def test_load_failed_manager_cannot_be_written_back(qtbot, glossary, terms_path):
    glossary._auto_load_failed = True
    before = _canonical(terms_path)

    dialog = _dialog(qtbot, glossary)
    assert dialog.btn_ok.isEnabled() is False

    dialog.table.item(0, 1).setText("Sneaky")
    dialog._on_ok()

    assert [rule.source for rule in glossary.rules] == ["Zzarro"]
    assert _canonical(terms_path) == before
    assert dialog.result() != GlossaryDialog.Accepted
    dialog.close()


def test_load_failed_still_allows_export(qtbot, glossary, tmp_path):
    glossary._auto_load_failed = True
    dialog = _dialog(qtbot, glossary)
    target = tmp_path / "backup.json"
    assert dialog.export_to(str(target)) is True
    assert target.exists()
    dialog.close()


# ---------------------------------------------------------------------------
# 专有名词对话框共享同一套语义
# ---------------------------------------------------------------------------
def test_proper_noun_dialog_is_transactional_too(qtbot, terms_path, tmp_path):
    manager = ProperNounManager()
    manager.set_items([ProperNounEntry("Wembuu", "温布")])
    manager.auto_save()

    dialog = ProperNounDialog(manager)
    qtbot.addWidget(dialog)
    source = tmp_path / "nouns.json"
    source.write_text(
        json.dumps([{"source": "Imported", "target": "导入的"}]), encoding="utf-8"
    )
    dialog.import_from(str(source))
    dialog.reject()

    assert [entry.source for entry in manager.entries] == ["Wembuu"]
    dialog.close()


def test_read_items_does_not_mutate_the_manager(terms_path, tmp_path):
    manager = GlossaryManager()
    manager.set_items([Rule("Zzarro", "扎罗")])
    source = tmp_path / "import.json"
    source.write_text(json.dumps(_IMPORTED), encoding="utf-8")

    items = manager.read_items(str(source))

    assert [item.source for item in items] == ["Imported"]
    assert [rule.source for rule in manager.rules] == ["Zzarro"]


def test_export_items_serializes_the_given_list(terms_path, tmp_path):
    manager = GlossaryManager()
    manager.set_items([Rule("Zzarro", "扎罗")])
    target = tmp_path / "out.json"

    from core.terms.common_word_risk import check_rules
    from core.terms.glossary_save import SaveDecision
    items = [Rule("Other", "别的")]
    manager.export_items(items, str(target), decision=SaveDecision(check_rules(items), "export", str(target)))

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert [entry["source"] for entry in payload] == ["Other"]
    assert [rule.source for rule in manager.rules] == ["Zzarro"]


# ---------------------------------------------------------------------------
# 只读模式的可发现性由基类统一提供（S8 P3）
#
# 原先只有 `GlossaryDialog._init_ui` 禁用「确定」，`ProperNounDialog` 完全没有这段，
# 用户要先白编辑一轮、点下去才被 `_on_ok` 的 InfoBar 挡住。
# ---------------------------------------------------------------------------
def test_a_read_only_proper_noun_dialog_disables_its_ok_button(qtbot, terms_path):
    manager = ProperNounManager()
    manager.set_items([ProperNounEntry("Wembuu", "温布")])
    manager._auto_load_failed = True

    dialog = ProperNounDialog(manager)
    qtbot.addWidget(dialog)

    assert dialog.btn_ok.isEnabled() is False
    assert "只读" in dialog.btn_ok.toolTip()
    dialog.close()


@pytest.mark.parametrize("proper_nouns", [False, True])
def test_search_requires_a_contiguous_source_or_target_match(qtbot, terms_path, proper_nouns):
    """Search is an NFC/casefolded substring filter, never fuzzy character overlap."""
    manager = ProperNounManager() if proper_nouns else GlossaryManager()
    item_type = ProperNounEntry if proper_nouns else Rule
    composed = "André"
    manager.set_items(
        [
            item_type("camera", "镜头"),
            item_type("Dreaming", "做梦"),
            item_type("other", "Dream target"),
            item_type(composed, "安德烈"),
            item_type("hel", "lo"),
        ]
    )
    dialog = ProperNounDialog(manager) if proper_nouns else GlossaryDialog(manager)
    qtbot.addWidget(dialog)

    dialog.search_edit.setText("  dReAm  ")
    assert _visible_sources(dialog) == {"Dreaming", "other"}

    # NFC-equivalent input remains a match without rewriting the stored entry.
    dialog.search_edit.setText("Andre\u0301")
    assert _visible_sources(dialog) == {composed}

    # Search must not match across the source/target boundary or on one shared letter.
    dialog.search_edit.setText("hello")
    assert _visible_sources(dialog) == set()

    dialog.search_edit.clear()
    assert _visible_sources(dialog) == {"camera", "Dreaming", "other", composed, "hel"}
    dialog.close()


def test_hidden_search_rows_stay_in_the_draft_and_export(qtbot, glossary, tmp_path, monkeypatch):
    monkeypatch.setattr("gui.common_word_warning.exec_modal", lambda *args: GlossaryDialog.Accepted)
    glossary.set_items([Rule("camera", "镜头"), Rule("Dream", "梦")])
    dialog = _dialog(qtbot, glossary)
    dialog.search_edit.setText("dream")
    target = tmp_path / "filtered-export.json"

    assert _visible_sources(dialog) == {"Dream"}
    assert dialog.export_to(str(target)) is True

    exported = json.loads(target.read_text(encoding="utf-8"))
    assert {item["source"] for item in exported} == {"camera", "Dream"}
    dialog._on_ok()
    assert {rule.source for rule in glossary.rules} == {"camera", "Dream"}
    dialog.close()


def test_a_healthy_proper_noun_dialog_keeps_its_ok_button(qtbot, terms_path):
    """正向对照：守卫不能退化成「永远禁用」。"""
    manager = ProperNounManager()
    manager.set_items([ProperNounEntry("Wembuu", "温布")])

    dialog = ProperNounDialog(manager)
    qtbot.addWidget(dialog)

    assert manager.load_failed is False
    assert dialog.btn_ok.isEnabled() is True
    assert dialog.btn_ok.toolTip() == ""
    dialog.close()


@pytest.mark.parametrize("proper_nouns", [False, True], ids=["glossary", "proper-nouns"])
def test_new_filtered_row_stays_visible_until_the_search_changes(
    qtbot, terms_path, proper_nouns
):
    manager = ProperNounManager() if proper_nouns else GlossaryManager()
    item_type = ProperNounEntry if proper_nouns else Rule
    manager.set_items(
        [item_type("Zzzfill000", "Target000"), item_type("Wembuu", "Wembu")]
    )
    manager.auto_save()
    original_items = [item.to_dict() for item in manager.items]
    original_storage = terms_path.read_bytes()
    dialog = ProperNounDialog(manager) if proper_nouns else GlossaryDialog(manager)
    qtbot.addWidget(dialog)

    dialog.search_edit.setText("Zzzfill")
    assert _visible_sources(dialog) == {"Zzzfill000"}
    dialog.btn_add.click()
    new_row = dialog.table.rowCount() - 1
    assert not dialog.table.isRowHidden(new_row)

    dialog.table.item(new_row, dialog._source_column).setText("Zzark")
    dialog.table.item(new_row, dialog._target_column).setText("Zark")
    assert not dialog.table.isRowHidden(new_row)
    assert _visible_sources(dialog) == {"Zzzfill000", "Zzark"}
    assert dialog._row_values(new_row)[dialog._target_column] == "Zark"

    dialog.search_edit.setText("Wembuu")
    assert dialog.table.isRowHidden(new_row)
    assert _visible_sources(dialog) == {"Wembuu"}
    assert len(dialog._collect_values()) == 3
    dialog.reject()

    assert [item.to_dict() for item in manager.items] == original_items
    assert terms_path.read_bytes() == original_storage


@pytest.mark.parametrize("proper_nouns", [False, True], ids=["glossary", "proper-nouns"])
def test_transient_search_rows_follow_persistent_indexes_after_deletion(
    qtbot, terms_path, proper_nouns
):
    manager = ProperNounManager() if proper_nouns else GlossaryManager()
    item_type = ProperNounEntry if proper_nouns else Rule
    manager.set_items([item_type("Zzzfill000", "Target000")])
    manager.auto_save()
    original_items = [item.to_dict() for item in manager.items]
    original_storage = terms_path.read_bytes()
    dialog = ProperNounDialog(manager) if proper_nouns else GlossaryDialog(manager)
    qtbot.addWidget(dialog)

    dialog.search_edit.setText("Zzzfill")
    dialog.btn_add.click()
    first_added_row = dialog.table.rowCount() - 1
    dialog.btn_add.click()
    assert dialog.table.rowCount() == 3
    assert not dialog.table.isRowHidden(first_added_row)
    assert not dialog.table.isRowHidden(first_added_row + 1)

    dialog.table.selectRow(first_added_row)
    dialog.btn_delete.click()
    assert dialog.table.rowCount() == 2
    remaining_row = dialog.table.rowCount() - 1
    assert not dialog.table.isRowHidden(remaining_row)

    dialog.table.item(remaining_row, dialog._source_column).setText("Zzark")
    dialog.table.item(remaining_row, dialog._target_column).setText("Zark")
    assert not dialog.table.isRowHidden(remaining_row)
    assert _visible_sources(dialog) == {"Zzzfill000", "Zzark"}
    assert dialog._row_values(remaining_row)[dialog._target_column] == "Zark"
    dialog.reject()

    assert [item.to_dict() for item in manager.items] == original_items
    assert terms_path.read_bytes() == original_storage


def test_the_glossary_dialog_still_disables_ok_after_the_guard_moved_to_the_base(
    qtbot, glossary, terms_path
):
    """把这段上移到基类之后，字段替换对话框的既有表现必须一字不变。"""
    glossary._auto_load_failed = True

    dialog = _dialog(qtbot, glossary)

    assert dialog.btn_ok.isEnabled() is False
    assert dialog.btn_ok.toolTip() == "词表加载失败，已进入只读模式"
    dialog.close()
