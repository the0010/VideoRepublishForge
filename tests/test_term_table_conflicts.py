"""归一化重复条目：保留 + 在管理界面显式标注。

历史 ``terms.json`` 里可能已经存在同一张表内 ``trim + NFC + casefold(source)``
相同的多条记录。契约有两半：

* **不得静默丢失** —— 加载、编辑、确定都要原样保留每一条；
* **必须显式显示冲突** —— 管理界面要把它们标出来，由用户自己决定留哪一条。

判重只在本表内进行：字段替换表和专有名词表之间不存在跨表冲突。
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest
from PyQt5.QtCore import Qt

from core.terms.matching import conflicting_source_groups
from subforge_app.glossary_manager import GlossaryManager
from gui.glossary_dialog import GlossaryDialog
from gui.proper_noun_dialog import ProperNounDialog
from gui.term_table_dialog import _conflict_colors
from core.terms.matching import Rule
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager


@pytest.fixture
def terms_path(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "terms.json"
    monkeypatch.setattr("core.terms.storage._DEFAULT_TERMS_PATH", path)
    return path


# ---------------------------------------------------------------------------
# 纯函数：分组
# ---------------------------------------------------------------------------
def test_case_space_and_nfc_variants_form_one_group():
    groups = conflicting_source_groups(["Wembuu", " wembuu ", "WEMBUU"])
    assert list(groups.values()) == [[0, 1, 2]]


def test_distinct_sources_never_conflict():
    assert conflicting_source_groups(["Wembuu", "Zzarro", "Dream"]) == {}


def test_a_single_occurrence_is_not_a_conflict():
    assert conflicting_source_groups(["Wembuu"]) == {}


def test_blank_sources_are_not_conflicts():
    """新增的空行是正常编辑状态，不是数据问题。"""
    assert conflicting_source_groups(["", "   ", ""]) == {}


def test_several_independent_groups_are_reported_separately():
    groups = conflicting_source_groups(["A", "B", "a", "C", "b"])
    assert sorted(groups.values()) == [[0, 2], [1, 4]]


def test_nfc_normalization_folds_decomposed_forms():
    # "é" 的合成形式 (U+00E9) 与分解形式 (e + U+0301) 必须落进同一组。
    composed = unicodedata.normalize("NFC", "André")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    assert list(conflicting_source_groups([composed, decomposed]).values()) == [[0, 1]]


def test_grouping_reports_indices_in_table_order():
    groups = conflicting_source_groups(["x", "y", "X", "Y", "x"])
    assert groups[list(groups)[0]] == [0, 2, 4]


# ---------------------------------------------------------------------------
# 加载：不得静默丢失
# ---------------------------------------------------------------------------
def test_historical_duplicates_survive_loading(terms_path):
    terms_path.write_text(
        json.dumps(
            {
                "format": "subforge.terms",
                "schema_version": 1,
                "glossary": [
                    {"source": "Wembuu", "target": "Wembu", "enable": True, "match_mode": "full"},
                    {"source": " wembuu ", "target": "Wemboo", "enable": True},
                ],
                "proper_nouns": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manager = GlossaryManager()
    assert [(rule.source, rule.target) for rule in manager.rules] == [
        ("Wembuu", "Wembu"),
        (" wembuu ", "Wemboo"),
    ]


def test_confirming_the_dialog_keeps_every_duplicate(qtbot, terms_path):
    manager = GlossaryManager()
    manager.set_items([Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")])
    dialog = GlossaryDialog(manager)
    qtbot.addWidget(dialog)

    dialog._on_ok()

    assert [(rule.source, rule.target) for rule in manager.rules] == [
        ("Wembuu", "Wembu"),
        ("wembuu", "Wemboo"),
    ]


# ---------------------------------------------------------------------------
# 字段替换对话框：标注
# ---------------------------------------------------------------------------
def _glossary_dialog(qtbot, rules) -> GlossaryDialog:
    manager = GlossaryManager()
    manager.set_items(list(rules))
    dialog = GlossaryDialog(manager)
    qtbot.addWidget(dialog)
    return dialog


def test_conflicting_rows_are_reported(qtbot, terms_path):
    dialog = _glossary_dialog(
        qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗"), Rule(" WEMBUU ", "Wemboo")]
    )
    assert dialog.conflict_rows() == (0, 2)


def test_a_clean_table_reports_no_conflicts(qtbot, terms_path):
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗")])
    assert dialog.conflict_rows() == ()


def test_conflicting_rows_are_painted_and_clean_rows_are_not(qtbot, terms_path):
    dialog = _glossary_dialog(
        qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗"), Rule("wembuu", "Wemboo")]
    )
    source_column = dialog._source_column
    expected_background, expected_foreground = _conflict_colors()

    conflicting = dialog.table.item(0, source_column)
    assert conflicting.background().color() == expected_background
    assert conflicting.foreground().color() == expected_foreground

    clean = dialog.table.item(1, source_column)
    assert clean.background().style() == Qt.BrushStyle.NoBrush
    assert clean.background().color() != expected_background


def test_the_tooltip_names_the_other_conflicting_rows(qtbot, terms_path):
    dialog = _glossary_dialog(
        qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗"), Rule("wembuu", "Wemboo")]
    )
    tooltip = dialog.table.item(0, dialog._source_column).toolTip()
    assert "第 3 行" in tooltip
    assert "保留" in tooltip


def test_a_clean_row_carries_no_tooltip(qtbot, terms_path):
    dialog = _glossary_dialog(
        qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗"), Rule("wembuu", "Wemboo")]
    )
    assert dialog.table.item(1, dialog._source_column).toolTip() == ""


def test_the_banner_appears_only_when_something_conflicts(qtbot, terms_path):
    clean = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu")])
    assert clean.conflict_label.isVisibleTo(clean) is False

    dirty = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")])
    assert dirty.conflict_label.isVisibleTo(dirty) is True
    assert "2 条" in dirty.conflict_label.text()


def test_every_column_of_a_conflicting_row_is_marked(qtbot, terms_path):
    """整行都要读起来像被标记过，只标源文本一格容易被漏看。"""
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")])
    for column in range(dialog._source_column, dialog.table.columnCount()):
        assert dialog.table.item(0, column).toolTip() != ""


# ---------------------------------------------------------------------------
# 编辑之后必须重算
# ---------------------------------------------------------------------------
def test_editing_a_source_into_a_duplicate_marks_it(qtbot, terms_path):
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗")])
    assert dialog.conflict_rows() == ()

    dialog.table.item(1, dialog._source_column).setText("WEMBUU")

    assert dialog.conflict_rows() == (0, 1)
    assert dialog.conflict_label.isVisibleTo(dialog) is True


def test_editing_a_source_away_from_a_duplicate_clears_the_mark(qtbot, terms_path):
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")])
    assert dialog.conflict_rows() == (0, 1)

    dialog.table.item(1, dialog._source_column).setText("Zzarro")

    assert dialog.conflict_rows() == ()
    assert dialog.table.item(0, dialog._source_column).toolTip() == ""
    assert dialog.conflict_label.isVisibleTo(dialog) is False


def test_deleting_one_of_a_pair_clears_the_mark(qtbot, terms_path):
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")])
    dialog.table.selectRow(1)

    dialog._on_delete()

    assert dialog.table.rowCount() == 1
    assert dialog.conflict_rows() == ()


def test_adding_a_blank_row_conflicts_with_nothing(qtbot, terms_path):
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu"), Rule("Zzarro", "扎罗")])

    dialog._on_add()

    assert dialog.table.rowCount() == 3
    assert dialog.conflict_rows() == ()


def test_importing_a_conflicting_file_marks_the_draft(qtbot, terms_path, tmp_path):
    source = tmp_path / "import.json"
    source.write_text(
        json.dumps(
            [
                {"source": "Dream", "target": "梦", "enable": True},
                {"source": "dream", "target": "德里姆", "enable": True},
            ]
        ),
        encoding="utf-8",
    )
    dialog = _glossary_dialog(qtbot, [Rule("Wembuu", "Wembu")])

    assert dialog.import_from(str(source)) is True

    assert dialog.conflict_rows() == (0, 1)


def test_reordering_rows_moves_the_mark_with_them(qtbot, terms_path):
    dialog = _glossary_dialog(
        qtbot, [Rule("Zzarro", "扎罗"), Rule("Wembuu", "Wembu"), Rule("wembuu", "Wemboo")]
    )
    assert dialog.conflict_rows() == (1, 2)

    dialog.table.selectRow(2)
    dialog._move_selected(-1)

    assert dialog.conflict_rows() == (1, 2)
    assert dialog.table.item(0, dialog._source_column).toolTip() == ""


# ---------------------------------------------------------------------------
# 专有名词表：同样标注，且不与字段替换跨表冲突
# ---------------------------------------------------------------------------
def _proper_noun_dialog(qtbot, entries) -> ProperNounDialog:
    manager = ProperNounManager()
    manager.set_items(list(entries))
    dialog = ProperNounDialog(manager)
    qtbot.addWidget(dialog)
    return dialog


def test_the_proper_noun_table_marks_its_own_duplicates(qtbot, terms_path):
    dialog = _proper_noun_dialog(
        qtbot, [ProperNounEntry("Dream", "梦"), ProperNounEntry(" DREAM ", "")]
    )
    assert dialog.conflict_rows() == (0, 1)
    assert dialog.conflict_label.isVisibleTo(dialog) is True


def test_the_proper_noun_source_column_follows_enable(qtbot, terms_path):
    """专有名词表的启用列在前，源文本在第 1 列。"""
    dialog = _proper_noun_dialog(qtbot, [ProperNounEntry("Dream", "梦")])
    assert dialog._source_column == 1


def test_an_empty_proper_noun_target_still_counts_as_a_row(qtbot, terms_path):
    """目标可以为空；判重只看 source。"""
    dialog = _proper_noun_dialog(
        qtbot, [ProperNounEntry("Dream", ""), ProperNounEntry("dream", "")]
    )
    assert dialog.conflict_rows() == (0, 1)


def test_the_same_source_in_both_tables_is_not_a_conflict(qtbot, terms_path):
    """判重只在各自表内进行，不跨表。"""
    glossary = _glossary_dialog(qtbot, [Rule("Dream", "Dreem")])
    nouns = _proper_noun_dialog(qtbot, [ProperNounEntry("Dream", "梦")])

    assert glossary.conflict_rows() == ()
    assert nouns.conflict_rows() == ()


# ---------------------------------------------------------------------------
# 删除与搜索可见性
#
# S8「过滤生效时删除词条会把整张表藏起来」经复核为误报：`QTableWidget.removeRow`
# 连同该 section 的隐藏标记一并删除，剩余行的标记跟着行走；搜索命中又只取决于该行
# 自身的值。下面两条把「删除后剩余行的隐藏状态仍与当前查询一致」钉死，防止后来的人
# 按报告的描述再改一次 `_on_delete`。
# ---------------------------------------------------------------------------
def _hidden_flags(dialog) -> list:
    return [dialog.table.isRowHidden(row) for row in range(dialog.table.rowCount())]


def _expected_hidden(dialog) -> list:
    """按当前查询独立重算一遍应有的隐藏状态，不依赖 `_on_delete` 的实现路径。"""
    query = dialog.search_edit.text().strip().casefold()
    return [
        bool(query) and dialog._search_sort_key(dialog._row_values(row), query)[0] == 5
        for row in range(dialog.table.rowCount())
    ]


def _filtered_dialog(qtbot):
    """Zzarro 与查询毫无字符重叠，被隐藏；它排在两条命中之前，删除会让行号整体前移。"""
    dialog = _glossary_dialog(
        qtbot,
        [Rule("Zzarro", "扎罗"), Rule("Wembuu", "Wembu"), Rule("Wembuux", "Wemb2")],
    )
    dialog.search_edit.setText("wembuu")
    assert _hidden_flags(dialog) == [True, False, False]
    return dialog


def test_deleting_a_hit_under_a_filter_keeps_the_other_hit_visible(qtbot, terms_path):
    dialog = _filtered_dialog(qtbot)
    dialog.table.selectRow(1)

    dialog._on_delete()

    assert [values[1] for values in dialog._collect_values()] == ["Zzarro", "Wembuux"]
    assert _hidden_flags(dialog) == [True, False]
    assert _hidden_flags(dialog) == _expected_hidden(dialog)


def test_deleting_the_last_hit_under_a_filter_leaves_the_non_hit_hidden(qtbot, terms_path):
    dialog = _filtered_dialog(qtbot)
    dialog.table.selectRow(2)

    dialog._on_delete()

    assert [values[1] for values in dialog._collect_values()] == ["Zzarro", "Wembuu"]
    assert _hidden_flags(dialog) == [True, False]
    assert _hidden_flags(dialog) == _expected_hidden(dialog)


# ---------------------------------------------------------------------------
# 上移/下移与搜索过滤（S8 P3）
#
# `_move_selected` 走 `_set_table_values()`，它 `setRowCount(0)` 重建整张表，隐藏
# 标记随之全部清空，而搜索框里的查询还在——用户看到「搜索框有内容、表格却是全量」。
#
# 同报告点名的 `_on_add` 经实测**不成立**：它只 `insertRow`，既有行的隐藏标记原样
# 保留；新增的空行可见也是应有表现（补一条正向对照钉住这一点，防止有人照报告去补
# 一次 `_apply_search()` 把刚添加的空行立刻藏起来）。
# ---------------------------------------------------------------------------
def test_moving_a_row_under_a_filter_keeps_the_filter_applied(qtbot, terms_path):
    dialog = _filtered_dialog(qtbot)

    dialog.table.selectRow(2)
    dialog._move_selected(-1)

    assert [values[1] for values in dialog._collect_values()] == [
        "Zzarro",
        "Wembuux",
        "Wembuu",
    ], "上移必须真的换了位置"
    assert dialog.search_edit.text() == "wembuu", "查询没有被清掉，隐藏标记就不能被清掉"
    assert _hidden_flags(dialog) == [True, False, False]
    assert _hidden_flags(dialog) == _expected_hidden(dialog)
    assert dialog.table.currentRow() == 1, "移动后选中必须跟到新行号上"


def test_moving_a_row_without_a_filter_still_reorders_and_selects(qtbot, terms_path):
    """正向对照：没有查询时，上移/下移的既有表现一字不变、且不隐藏任何行。"""
    dialog = _glossary_dialog(
        qtbot, [Rule("Zzarro", "扎罗"), Rule("Wembuu", "Wembu")]
    )

    dialog.table.selectRow(1)
    dialog._move_selected(-1)

    assert [values[1] for values in dialog._collect_values()] == ["Wembuu", "Zzarro"]
    assert _hidden_flags(dialog) == [False, False]
    assert dialog.table.currentRow() == 0


def test_adding_a_row_under_a_filter_keeps_the_new_row_visible(qtbot, terms_path):
    """`_on_add` 不清过滤（既有行标记保留），新增的空行必须可见。"""
    dialog = _filtered_dialog(qtbot)

    dialog._on_add()

    assert _hidden_flags(dialog) == [True, False, False, False]
    assert dialog._row_values(3)[1] == "", "新增的就是一行待填的空行"
