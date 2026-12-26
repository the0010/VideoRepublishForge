"""Subtitle Edit 分词与标签剥离的特征测试（计划 §4、§12、§14.1）。

参考实现：https://github.com/SubtitleEdit/subtitleedit

* ``HtmlUtil.RemoveHtmlTags`` / ``Utilities.RemoveSsaTags``
* ``SpellCheckWordLists.SplitChars`` / ``Split`` / ``AddWord``
* ``FindDoubleWordsViewModel.GetDoubleWordMatch``

这里钉死的几条行为看起来像 bug，但都是 Subtitle Edit 的既有语义：重复词的标点
处理是**不对称**的，重复字幕**不折叠空白也不 trim**，拼写分词把 ``-`` 和 ``.``
当分隔符而撇号**不是**分隔符。改掉任何一条就对不上参考实现了。
"""

from __future__ import annotations

import pytest

from core.subtitle_checks.subtitle_edit_tokenizer import (
    APOSTROPHE_CHARS,
    SPLIT_CHARS,
    duplicate_line_key,
    find_double_words,
    fix_extra_spaces,
    is_null_or_whitespace,
    is_part_of_html_or_assa_tag,
    remove_html_tags,
    remove_ssa_tags,
    split_spell_check_words,
)


# ---------------------------------------------------------------------------
# 标签剥离
# ---------------------------------------------------------------------------
def test_removes_simple_italic_and_bold_tags():
    assert remove_html_tags("<i>Hello</i> <b>there</b>") == "Hello there"


def test_removes_font_tags_with_attributes():
    assert remove_html_tags('<font color="#ffffff">Hello</font>') == "Hello"


def test_repairs_spaced_italic_tags_before_stripping():
    assert remove_html_tags("< i >Hello< /i >") == "Hello"


def test_inputs_shorter_than_three_chars_are_returned_untouched():
    """Subtitle Edit 的 ``input.Length < 3`` 早退：连 SSA 标签都不剥。"""
    assert remove_html_tags("<i") == "<i"
    assert remove_html_tags("") == ""


def test_ssa_tags_are_dropped_and_escapes_expanded():
    assert remove_ssa_tags(r"{\an8}Hello") == "Hello"
    assert remove_ssa_tags(r"one\Ntwo") == "one\ntwo"
    assert remove_ssa_tags(r"one\htwo") == "one two"


def test_ssa_braces_without_a_backslash_are_kept():
    """``{note}`` 不是 SSA 标签，它是正文的一部分。"""
    assert remove_ssa_tags("{note} Hello") == "{note} Hello"


# ---------------------------------------------------------------------------
# Find double lines
# ---------------------------------------------------------------------------
def test_duplicate_key_ignores_case_and_tags():
    assert duplicate_line_key("<i>Hello</i>") == duplicate_line_key("HELLO")


def test_duplicate_key_does_not_fold_whitespace():
    """Subtitle Edit 用 ``string.Equals`` 直接比较，不折叠空白。"""
    assert duplicate_line_key("Hello  there") != duplicate_line_key("Hello there")


def test_duplicate_key_does_not_trim():
    assert duplicate_line_key(" Hello") != duplicate_line_key("Hello")


def test_duplicate_key_treats_a_line_break_as_content():
    assert duplicate_line_key("Hello\nthere") != duplicate_line_key("Hello there")


def test_is_null_or_whitespace_matches_dotnet():
    assert is_null_or_whitespace(None)
    assert is_null_or_whitespace("")
    assert is_null_or_whitespace("   \n\t")
    assert not is_null_or_whitespace(" x ")


# ---------------------------------------------------------------------------
# Find double words
# ---------------------------------------------------------------------------
def test_adjacent_duplicate_word_is_reported():
    assert find_double_words("the the cat") == ("the",)


def test_duplicate_detection_ignores_case():
    assert find_double_words("The the cat") == ("the",)


def test_trailing_punctuation_on_the_second_word_still_matches():
    """``trimmed_word`` 去掉结尾 ``. , ! ?``，所以 ``word word.`` 命中。"""
    assert find_double_words("word word.") == ("word",)
    assert find_double_words("word word!") == ("word",)


def test_punctuation_on_the_first_word_blocks_the_match():
    """``prev`` 用的是**未 trim** 的原词，因此 ``word. word`` 不命中。"""
    assert find_double_words("word. word") == ()


def test_repeated_multi_word_phrases_are_not_reported():
    """只比较相邻单词，不检测重复短语。"""
    assert find_double_words("John Smith John Smith") == ()


def test_tags_are_stripped_before_splitting():
    assert find_double_words("<i>the</i> the cat") == ("the",)


def test_every_hit_in_a_line_is_returned():
    assert find_double_words("the the big big cat") == ("the", "big")


def test_non_letter_previous_word_is_skipped():
    """``IsAllLetters(prev)`` 为假时直接跳过，数字重复不算重复词。"""
    assert find_double_words("12 12 cats") == ()


def test_empty_and_whitespace_lines_produce_nothing():
    assert find_double_words("") == ()
    assert find_double_words("   ") == ()


# ---------------------------------------------------------------------------
# Spell check split
# ---------------------------------------------------------------------------
def _texts(text: str) -> list[str]:
    return [word.text for word in split_spell_check_words(text)]


def test_split_uses_the_subtitle_edit_split_chars():
    assert _texts("Hello, world!") == ["Hello", "world"]
    for char in " -.,?!:;()[]{}":
        assert char in SPLIT_CHARS


def test_apostrophes_are_not_separators():
    """``don't`` / ``'n`` 必须保持完整，撇号刻意不在 SplitChars 里。"""
    assert _texts("don't") == ["don't"]
    assert _texts("rock 'n' roll") == ["rock", "'n'", "roll"]
    for char in APOSTROPHE_CHARS:
        assert char not in SPLIT_CHARS


def test_pure_apostrophe_tokens_are_dropped():
    """``AddWord`` 丢掉只由撇号构成的 token，否则它会被报成未知词。"""
    assert _texts("he said ' ok") == ["he", "said", "ok"]


def test_hyphenated_and_dotted_names_split_into_parts():
    """``-`` 和 ``.`` 是分隔符，所以组合名称必须靠名称层整体放行。"""
    assert _texts("Soo-bin") == ["Soo", "bin"]
    assert _texts("St.Clair") == ["St", "Clair"]


def test_word_index_points_into_the_original_line():
    words = split_spell_check_words("Hello, Wembuu!")
    assert [(w.text, w.index) for w in words] == [("Hello", 0), ("Wembuu", 7)]


def test_control_characters_split_like_separators():
    assert _texts("a\x01b") == ["a", "b"]


def test_tokens_inside_an_open_tag_are_recognised():
    text = '<font color="red">Hello</font>'
    words = split_spell_check_words(text)
    inside = next(w for w in words if w.text == "red")
    outside = next(w for w in words if w.text == "Hello")
    assert is_part_of_html_or_assa_tag(inside, text)
    assert not is_part_of_html_or_assa_tag(outside, text)


# ---------------------------------------------------------------------------
# FixExtraSpaces
# ---------------------------------------------------------------------------
def test_fix_extra_spaces_collapses_runs_but_keeps_leading_indent():
    assert fix_extra_spaces("  Hello   there") == "  Hello there"


def test_fix_extra_spaces_deletes_runs_touching_a_line_break():
    assert fix_extra_spaces("Hello  \n  there") == "Hello\nthere"


@pytest.mark.parametrize("text", ["", "Hello", "Hello there"])
def test_fix_extra_spaces_is_a_noop_on_clean_text(text):
    assert fix_extra_spaces(text) == text
