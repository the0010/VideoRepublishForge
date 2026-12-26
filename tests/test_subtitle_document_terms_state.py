"""字幕文档的双层文本状态（计划 §9、§14.3）。

* ``baseline_texts`` —— 字段替换处理**前**的当前结构文本，供相似度检测使用；
* ``subtitles[*].text`` —— 从基线和当前规则派生的**处理后**文本；
* ``raw_translations`` —— 模型原始译文；
* ``translations`` —— 译后替换 + 排版后的展示译文。

核心不变量：派生层永远从各自的基线重建，绝不在上一次结果上再跑一遍——
后者会让 ``A -> B``、``B -> C`` 的级联在第二次调用时把 ``B`` 再变成 ``C``。
"""

from __future__ import annotations

import pytest

from core.subtitles import PostProcessSettings
from core.subtitles.model import SubtitleDocument, TranslationInput
from core.terms.matching import Rule
from subforge_app.srt_parser import Subtitle


def _settings(**overrides) -> PostProcessSettings:
    defaults = dict(
        preserve_model_linebreaks=False,
        target_visual_chars=18,
        hard_max_visual_chars=22,
    )
    defaults.update(overrides)
    return PostProcessSettings(**defaults)


def _document(*texts: str, path: str = "D:/movie.srt") -> SubtitleDocument:
    return SubtitleDocument(
        path=path,
        subtitles=[
            Subtitle(
                id=index,
                start=f"00:00:0{index},000",
                end=f"00:00:0{index + 1},000",
                text=text,
            )
            for index, text in enumerate(texts, start=1)
        ],
    )


# ---------------------------------------------------------------------------
# 导入与派生
# ---------------------------------------------------------------------------
def test_import_updates_the_in_memory_preview_without_touching_the_source_srt(tmp_path):
    srt = tmp_path / "movie.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nWembuu arrives\n\n", encoding="utf-8"
    )
    original = srt.read_bytes()

    document = SubtitleDocument.load(str(srt))
    document.apply_source_rules([Rule("Wembuu", "Wembu")])

    assert document.subtitles[0].text == "Wembu arrives"
    assert srt.read_bytes() == original, "处理后文本只存在于内存里"


def test_baseline_keeps_the_pre_processing_text():
    document = _document("Wembuu arrives")
    document.apply_source_rules([Rule("Wembuu", "Wembu")])

    assert document.subtitles[0].text == "Wembu arrives"
    assert document.baseline_text(1) == "Wembuu arrives"
    assert document.detect_texts() == {1: "Wembuu arrives"}


def test_disabling_every_rule_restores_the_baseline_losslessly():
    document = _document("Wembuu arrives")
    document.apply_source_rules([Rule("Wembuu", "Wembu")])
    document.apply_source_rules([])

    assert document.subtitles[0].text == "Wembuu arrives"


def test_changing_a_rule_rebuilds_from_the_baseline_not_the_previous_result():
    document = _document("Wembuu arrives")
    document.apply_source_rules([Rule("Wembuu", "Wembu")])
    document.apply_source_rules([Rule("Wembuu", "Wemboo")])

    assert document.subtitles[0].text == "Wemboo arrives"


def test_repeated_application_never_accumulates_a_cascade():
    """``A -> B``、``B -> C`` 跑两遍不得把结果推到 ``C`` 之外。"""
    document = _document("Aaa")
    rules = [Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")]

    document.apply_source_rules(rules)
    assert document.subtitles[0].text == "Ccc"

    document.apply_source_rules(rules, force=True)
    assert document.subtitles[0].text == "Ccc", "从基线重建，不是在 Ccc 上再跑一遍"


def test_the_same_rule_set_is_skipped_unless_forced():
    document = _document("Wembuu arrives")
    rules = [Rule("Wembuu", "Wembu")]

    assert document.apply_source_rules(rules) == [1]
    assert document.apply_source_rules(rules) == [], "规则摘要未变，跳过"
    assert document.applied_rules_identity


def test_baseline_subtitles_carry_the_pre_processing_text():
    document = _document("Wembuu arrives", "plain")
    document.apply_source_rules([Rule("Wembuu", "Wembu")])

    assert [sub.text for sub in document.baseline_subtitles()] == [
        "Wembuu arrives",
        "plain",
    ]


# ---------------------------------------------------------------------------
# 译文层
# ---------------------------------------------------------------------------
def test_reapplying_translation_rules_starts_from_the_raw_translation():
    document = _document("x")
    settings = _settings()
    document.set_translation(1, "Aaa 在这里", settings)

    document.reapply_translation_rules([Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")], settings)
    assert document.translations[1] == "Ccc 在这里"

    document.reapply_translation_rules([Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")], settings)
    assert document.translations[1] == "Ccc 在这里", "不得在展示译文上累计替换"
    assert document.raw_translations[1] == "Aaa 在这里", "原始译文保持不变"


def test_clearing_the_rules_restores_the_raw_translation():
    document = _document("x")
    settings = _settings()
    document.set_translation(1, "Wembu 在这里", settings)
    document.reapply_translation_rules([Rule("Wembuu", "温布")], settings)
    # 展示文本会按当前断句设置重新排版，中日韩之间不插空格。
    assert document.translations[1] == "温布在这里"

    document.reapply_translation_rules([], settings)
    assert document.translations[1] == "Wembu 在这里"


def test_reapplying_rules_reports_no_change_for_a_wrapped_translation():
    """判据必须同源：展示文本已换行，不能拿它和未排版的 raw 派生结果比。"""
    document = _document("x")
    settings = _settings(target_visual_chars=6, hard_max_visual_chars=8)
    document.set_translation(1, "中" * 30, settings)
    assert "\n" in document.translations[1], "前提：这一行确实被自动换行过"
    wrapped = document.translations[1]

    rules = [Rule("Zzz", "Qqq")]  # 匹配不到任何东西
    assert document.reapply_translation_rules(rules, settings) == []
    assert document.reapply_translation_rules(rules, settings) == [], "必须幂等"
    assert document.translations[1] == wrapped


def test_untranslated_and_placeholder_rows_are_left_alone():
    from subforge_app.line_splitter import EMPTY_PLACEHOLDER

    document = _document("x", "y")
    settings = _settings()
    document.set_translation(2, EMPTY_PLACEHOLDER, settings)

    assert document.reapply_translation_rules([Rule("Wembuu", "温布")], settings) == []
    assert document.is_pending(1)


# ---------------------------------------------------------------------------
# 结构编辑后的对齐
# ---------------------------------------------------------------------------
def test_merge_keeps_both_layers_aligned():
    document = _document("Wembuu here", "Wembuu there")
    rules = [Rule("Wembuu", "Wembu")]
    settings = _settings()
    document.apply_source_rules(rules)

    document.merge_rows([0, 1], settings, rules)

    assert len(document.subtitles) == 1
    assert document.baseline_text(1) == "Wembuu here Wembuu there"
    assert document.subtitles[0].text == "Wembu here Wembu there"


def test_delete_keeps_both_layers_aligned():
    document = _document("Wembuu one", "plain", "Wembuu three")
    rules = [Rule("Wembuu", "Wembu")]
    settings = _settings()
    document.apply_source_rules(rules)

    document.delete_rows([1], rules)

    assert [sub.text for sub in document.subtitles] == ["Wembu one", "Wembu three"]
    assert document.detect_texts() == {1: "Wembuu one", 2: "Wembuu three"}


def test_ids_are_renumbered_and_the_baseline_follows():
    document = _document("a", "b", "c")
    document.delete_rows([0], [])

    assert [sub.id for sub in document.subtitles] == [1, 2]
    assert document.baseline_texts == {1: "b", 2: "c"}


def test_restoring_a_snapshot_restores_the_baseline_too():
    document = _document("Wembu arrives")
    document.restore(
        translations={1: "译文"},
        raw_translations={1: "raw"},
        baseline_texts={1: "Wembuu arrives"},
    )

    assert document.detect_texts() == {1: "Wembuu arrives"}
    assert document.raw_translations == {1: "raw"}


# ---------------------------------------------------------------------------
# Worker 输入契约
# ---------------------------------------------------------------------------
def test_translation_input_freezes_the_processed_text_and_the_baseline():
    document = _document("Wembuu arrives", "plain")
    document.apply_source_rules([Rule("Wembuu", "Wembu")])

    task_input = TranslationInput.from_document(document)

    assert [sub.text for sub in task_input.subtitles] == ["Wembu arrives", "plain"]
    assert task_input.detect_texts == {1: "Wembuu arrives", 2: "plain"}


def test_the_frozen_snapshot_ignores_later_document_edits():
    document = _document("Wembuu arrives")
    task_input = TranslationInput.from_document(document)

    document.apply_source_rules([Rule("Wembuu", "Wemboo")])

    assert task_input.subtitles[0].text == "Wembuu arrives"


def test_translation_input_carries_raw_translations_for_resume():
    document = _document("x")
    document.set_translation(1, "原始译文", _settings())

    assert TranslationInput.from_document(document).existing_translations == {
        1: "原始译文"
    }
    assert TranslationInput.from_document(
        document, include_existing=False
    ).existing_translations == {}


def test_translation_input_from_subtitles_uses_the_text_as_its_own_baseline():
    """没有 SubtitleDocument 的调用方（API、CLI）没有前处理，基线就是文本本身。"""
    task_input = TranslationInput.from_subtitles(
        "D:/x.srt", [Subtitle(id=1, start="0", end="1", text="Wembuu")]
    )
    assert task_input.detect_texts == {1: "Wembuu"}


def test_selected_ids_narrow_the_subtitle_list():
    document = _document("a", "b", "c")
    task_input = TranslationInput.from_document(document, selected_ids=[1, 3])

    assert [sub.id for sub in task_input.selected_subtitles] == [1, 3]
    assert len(task_input.subtitles) == 3, "整篇仍然随任务一起冻结"


def test_no_selection_means_the_whole_document():
    document = _document("a", "b")
    task_input = TranslationInput.from_document(document)
    assert task_input.selected_ids is None
    assert len(task_input.selected_subtitles) == 2


def test_duplicate_ids_are_rejected_up_front():
    with pytest.raises(ValueError, match="重复 ID"):
        SubtitleDocument(
            path="D:/x.srt",
            subtitles=[
                Subtitle(id=1, start="0", end="1", text="a"),
                Subtitle(id=1, start="1", end="2", text="b"),
            ],
        )


# ---------------------------------------------------------------------------
# restore() 的基线恢复不变量（批次 8a：S1 P3）
# ---------------------------------------------------------------------------
def test_restoring_a_new_baseline_lets_the_same_rules_run_again():
    """恢复了新基线却不复位规则摘要，``apply_source_rules`` 会因摘要没变而短路，
    处理后文本停留在上一份文档上——正是这个类努力避免的双层原文漂移。
    """
    document = _document("line 1")
    rules = [Rule("NEW", "OLD")]
    document.apply_source_rules(rules)

    document.restore(
        translations={},
        baseline_texts={1: "NEW BASELINE"},
    )
    changed = document.apply_source_rules(rules)

    assert changed == [1]
    assert document.subtitles[0].text == "OLD BASELINE"


def test_restoring_without_a_baseline_keeps_the_rules_identity():
    """正向对照：没换基线就不该白白重跑一遍规则。"""
    document = _document("line 1")
    rules = [Rule("line", "LINE")]
    document.apply_source_rules(rules)

    document.restore(
        translations={},
    )

    assert document.apply_source_rules(rules) == []
