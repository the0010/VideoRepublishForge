"""三阶段匹配算法的单元契约（计划 §8、§14.2）。

============  ============================================  ==================
阶段          算法                                          谁来决定
============  ============================================  ==================
翻译前替换    精确词语/短语匹配（不区分大小写 + NFC）        固定，无阈值
提示词检测    完整词语精确命中，或编辑距离 + 最少相同字符数  模糊匹配可调
翻译后替换    最长公共子串模糊匹配，阈值固定 80%             固定
============  ============================================  ==================

三个阈值不得互相串用：把提示词的 50% 拿到译后替换上会让模型输出被过度改写。
"""

from __future__ import annotations

import unicodedata

import pytest

from core.terms.matching import (
    DEFAULT_PROMPT_MIN_MATCHING_CHARS,
    DEFAULT_PROMPT_SIMILARITY,
    POST_REPLACE_THRESHOLD,
    PromptMatchConfig,
    Rule,
    algorithm_versions,
    apply_post_replacements,
    apply_pre_replacements,
    apply_pre_replacements_to_texts,
    damerau_levenshtein,
    find_exact_spans,
    find_match_spans,
    has_boundary_conflict,
    matches_prompt_rule,
    normalize,
    rule_key,
    rules_identity,
    select_prompt_rules,
)


# ---------------------------------------------------------------------------
# 阶段一：翻译前精确替换
# ---------------------------------------------------------------------------
def test_exact_match_is_case_insensitive():
    assert find_exact_spans("wembuu", "WEMBUU arrives") == [(0, 6)]


def test_exact_match_requires_full_word_boundaries():
    assert find_exact_spans("Wem", "Wembuu") == []
    assert find_exact_spans("Wembuu", "xWembuu") == []


def test_hyphen_and_apostrophe_count_as_boundaries():
    assert find_exact_spans("Wembuu", "Wembuu-san") == [(0, 6)]
    assert find_exact_spans("Wembuu", "Wembuu's hat") == [(0, 6)]


def test_digits_do_not_count_as_a_boundary():
    """数字是词内字符：``Wembuu2`` 不是 ``Wembuu``。"""
    assert find_exact_spans("Wembuu", "Wembuu2") == []


def test_unicode_is_normalized_on_both_sides():
    decomposed_text = unicodedata.normalize("NFD", "José")
    composed_source = unicodedata.normalize("NFC", "José")
    assert find_exact_spans(composed_source, decomposed_text) == [(0, 4)]


def test_exact_spans_are_returned_in_original_coordinates():
    """span 必须能直接切原串。

    ``casefold`` 会改变长度（``ß``→``ss``），返回 casefold 坐标会让调用方切错位。
    """
    text = "Straße Wembuu arrives."
    spans = find_exact_spans("Wembuu", text)
    assert spans == [(7, 13)]
    assert [text[start:end] for start, end in spans] == ["Wembuu"]


@pytest.mark.parametrize(
    "text, expected",
    [
        # ß -> ss，连字 ﬁ -> fi，İ -> i + 组合点：casefold 后长度都会变。
        ("Straße Wembuu arrives.", "Straße Wembu arrives."),
        ("ﬁne Wembuu arrives.", "ﬁne Wembu arrives."),
        ("İstanbul Wembuu here", "İstanbul Wembu here"),
        ("plain Wembuu arrives.", "plain Wembu arrives."),
    ],
)
def test_casefold_length_changes_do_not_shift_replacements(text, expected):
    assert apply_pre_replacements(text, [Rule("Wembuu", "Wembu")])[0] == expected


def test_pre_replace_hit_reports_the_real_original_segment():
    """错位会连 ``RuleHit`` 一起污染，规则命中面板显示的片段也就是错的。"""
    _, hits = apply_pre_replacements(
        "Straße Wembuu arrives.", [Rule("Wembuu", "Wembu")]
    )
    assert [hit.original_segment for hit in hits] == ["Wembuu"]
    assert [(hit.start, hit.end) for hit in hits] == [(7, 13)]


def test_multi_word_phrases_replace_exactly():
    result, hits = apply_pre_replacements(
        "Bani Suwayf and bani suwayf", [Rule("Bani Suwayf", "Beni Suef")]
    )
    assert result == "Beni Suef and Beni Suef"
    assert len(hits) == 2


def test_rules_cascade_in_the_given_order():
    assert apply_pre_replacements("Aaa", [Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")])[0] == "Ccc"
    assert apply_pre_replacements("Aaa", [Rule("Bbb", "Ccc"), Rule("Aaa", "Bbb")])[0] == "Bbb"


def test_disabled_and_empty_rules_are_skipped():
    rules = [Rule("Aaa", "Bbb", enable=False), Rule("", "X")]
    assert apply_pre_replacements("Aaa", rules) == ("Aaa", [])


def test_batch_pre_replace_treats_each_line_independently():
    texts = ["Wembuu here", "nothing", "wembuu again"]
    assert apply_pre_replacements_to_texts(texts, [Rule("Wembuu", "Wembu")]) == [
        "Wembu here",
        "nothing",
        "Wembu again",
    ]


def test_batch_pre_replace_without_rules_only_normalizes():
    decomposed = unicodedata.normalize("NFD", "José")
    assert apply_pre_replacements_to_texts([decomposed], []) == [normalize(decomposed)]


def test_pre_replace_is_idempotent_when_rerun_from_the_same_baseline():
    baseline = "Wembuu arrives"
    once, _ = apply_pre_replacements(baseline, [Rule("Wembuu", "Wembu")])
    twice, _ = apply_pre_replacements(baseline, [Rule("Wembuu", "Wembu")])
    assert once == twice == "Wembu arrives"


# ---------------------------------------------------------------------------
# 阶段二：Damerau-Levenshtein
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "left,right,distance",
    [
        ("wembuu", "wembuu", 0),
        ("wembuu", "wembu", 1),      # 删除
        ("wembu", "wembuu", 1),      # 插入
        ("wembuu", "wemboo", 2),     # 替换
        ("wembuu", "wemubu", 1),     # 换位：算一步，不是两步
        ("abcd", "badc", 2),         # 两次换位
    ],
)
def test_edit_distance_covers_all_four_operations(left, right, distance):
    assert damerau_levenshtein(left, right).distance == distance


def test_similarity_is_normalized_by_the_longer_string():
    result = damerau_levenshtein("wembuu", "wembu")
    assert result.similarity == pytest.approx(1 - 1 / 6)


def test_empty_strings_are_handled():
    assert damerau_levenshtein("", "").similarity == 1.0
    assert damerau_levenshtein("abc", "").similarity == 0.0


def test_matching_chars_counts_the_best_alignment_not_a_substring():
    """散布在对齐里的相同字符同样计入，不是最长公共子串。"""
    result = damerau_levenshtein("dream", "dreaming")
    assert result.matching_chars == 5


def test_defaults_match_the_documented_settings():
    assert DEFAULT_PROMPT_SIMILARITY == 0.50
    assert DEFAULT_PROMPT_MIN_MATCHING_CHARS == 5
    config = PromptMatchConfig()
    assert (config.similarity, config.min_matching_chars) == (0.50, 5)


def test_similarity_threshold_gates_the_hit():
    rule = Rule("wembuu", "Wembu")
    # 相似度 0.5，正好等于默认阈值，但相同字符只有 3 个 < 5。
    assert matches_prompt_rule("wemmmb arrives", rule, PromptMatchConfig()) is None
    assert matches_prompt_rule(
        "wemmmb arrives", rule, PromptMatchConfig(min_matching_chars=3)
    ) is not None
    assert matches_prompt_rule(
        "wemmmb arrives", rule, PromptMatchConfig(similarity=0.6, min_matching_chars=3)
    ) is None


def test_minimum_matching_chars_gates_the_hit():
    rule = Rule("Dream", "梦")
    assert matches_prompt_rule("I was Dreaming", rule, PromptMatchConfig()) is not None
    assert matches_prompt_rule(
        "I was Dreaming", rule, PromptMatchConfig(min_matching_chars=6)
    ) is None


@pytest.mark.parametrize(
    "source,text",
    [
        ("mace", "The $10,000,000 God Mace"),
        ("tp", "Use TP now"),
        ("UHC", "Play uhc!"),
        ("1v1", "A 1V1 duel"),
        ("C++", "Learn C++ today"),
        ("mace", "Mace's power"),
        ("mace", "Mace-powered attack"),
        ("é", "An e\u0301 appears"),
        ("ss", "A ß appears"),
        ("no ai", "NO\nAI used"),
        (" no  ai ", "NO\tAI used"),
    ],
)
def test_exact_prompt_matches_bypass_fuzzy_thresholds(source, text):
    result = matches_prompt_rule(
        text, Rule(source, "target"),
        PromptMatchConfig(similarity=1.0, min_matching_chars=50),
    )
    assert result is not None
    assert result.similarity == 1.0
    assert result.distance == 0


@pytest.mark.parametrize("text", ["Maceman", "premace", "Mace2", "2Mace", "maze", "maec"])
def test_short_nonexact_matches_still_need_fuzzy_thresholds(text):
    assert matches_prompt_rule(text, Rule("mace", "重锤"), PromptMatchConfig()) is None


def test_short_exact_phrases_never_cross_input_segments():
    assert matches_prompt_rule(
        ["NO", "AI"], Rule("no ai", "target"),
        PromptMatchConfig(similarity=1.0, min_matching_chars=50),
    ) is None


def test_exact_prompt_matching_respects_unicode_character_boundaries():
    assert matches_prompt_rule(
        "ß", Rule("s", "target"), PromptMatchConfig(),
    ) is None


def test_single_word_rules_are_compared_against_single_words():
    """整段文本做 DL 距离没有意义——长度差本身就会把相似度压到 0。"""
    rule = Rule("Wembuu", "Wembu")
    long_text = "a very long subtitle line that happens to contain Wembuu somewhere"
    assert matches_prompt_rule(long_text, rule, PromptMatchConfig()) is not None


def test_phrase_rules_are_compared_against_equal_length_word_windows():
    rule = Rule("Bani Suwayf", "Beni Suef")
    assert matches_prompt_rule("we visited Bani Suwayf today", rule, PromptMatchConfig())
    assert matches_prompt_rule(
        "we visited Qqxx Zzyyww today", rule, PromptMatchConfig()
    ) is None


def test_a_phrase_rule_needs_a_window_at_least_as_long_as_itself():
    """两词规则要有两个词才能比对；单词文本里没有等长窗口。"""
    rule = Rule("Bani Suwayf", "Beni Suef")
    assert matches_prompt_rule("Bani", rule, PromptMatchConfig()) is None


def test_force_all_bypasses_every_filter():
    rules = [Rule("abcabc", "X"), Rule("qwrtpz", "Y")]
    assert select_prompt_rules("nothing alike", rules, PromptMatchConfig()) == []
    assert select_prompt_rules(
        "nothing alike", rules, PromptMatchConfig(force_all=True)
    ) == rules


def test_force_all_still_drops_disabled_and_empty_rules():
    rules = [Rule("abcabc", "X", enable=False), Rule("", "Y")]
    assert select_prompt_rules("x", rules, PromptMatchConfig(force_all=True)) == []


def test_selected_rules_keep_the_table_order():
    rules = [Rule("qwrtpz", "Y"), Rule("abcabc", "X")]
    assert select_prompt_rules(
        "abcabc and qwrtpz", rules, PromptMatchConfig()
    ) == rules


def test_empty_text_selects_nothing_unless_forced():
    rules = [Rule("abcabc", "X")]
    assert select_prompt_rules("", rules, PromptMatchConfig()) == []
    assert select_prompt_rules("", rules, PromptMatchConfig(force_all=True)) == rules


def test_prompt_config_identity_tracks_every_tunable():
    base = PromptMatchConfig().identity
    assert base != PromptMatchConfig(force_all=True).identity
    assert base != PromptMatchConfig(similarity=0.6).identity
    assert base != PromptMatchConfig(min_matching_chars=3).identity


# ---------------------------------------------------------------------------
# 阶段三：翻译后模糊替换
# ---------------------------------------------------------------------------
def test_post_replace_threshold_is_eighty_percent():
    assert POST_REPLACE_THRESHOLD == 0.8


def test_six_char_source_matches_a_five_char_run():
    assert find_match_spans("Wembuu", "Wembu is here", 0.8) == [(0, 5)]


def test_below_threshold_runs_are_not_matched():
    assert find_match_spans("Wembuu", "Wem is here", 0.8) == []


def test_fuzzy_replacement_rewrites_a_near_miss():
    result, hits = apply_post_replacements("Wembu 在这里", [Rule("Wembuu", "温布")])
    assert result == "温布 在这里"
    assert len(hits) == 1


def test_short_sources_are_forced_exact():
    """长度 <= 5 的 source 阈值被抬到 1.0。"""
    assert apply_post_replacements("Drea 在这里", [Rule("Dream", "梦")])[0] == "Drea 在这里"
    assert apply_post_replacements("Dream 在这里", [Rule("Dream", "梦")])[0] == "梦 在这里"


def test_multi_word_sources_are_forced_exact():
    rule = Rule("Bani Suwayf", "Beni Suef")
    assert apply_post_replacements("Bani Suway 在这里", [rule])[0] == "Bani Suway 在这里"
    assert apply_post_replacements("Bani Suwayf 在这里", [rule])[0] == "Beni Suef 在这里"


def test_ascii_boundary_conflicts_are_rejected_and_traced():
    assert has_boundary_conflict("aWembuub", 1, 7)
    result, hits = apply_post_replacements("aWembuub", [Rule("Wembuu", "温布")])
    assert result == "aWembuub"
    assert [hit.rejected for hit in hits] == [True]


def test_text_already_showing_the_target_is_left_alone():
    assert apply_post_replacements("温布 在这里", [Rule("Wembuu", "温布")])[0] == "温布 在这里"


def test_post_replace_cascades_in_order():
    result, _ = apply_post_replacements(
        "Uncle Bob", [Rule("Uncle", "(SB737)"), Rule("Bob", "Robert")]
    )
    assert result == "(SB737) Robert"


def test_post_replace_skips_disabled_rules_and_empty_text():
    assert apply_post_replacements("Wembu", [Rule("Wembuu", "温布", enable=False)])[0] == "Wembu"
    assert apply_post_replacements("", [Rule("Wembuu", "温布")]) == ("", [])


# ---------------------------------------------------------------------------
# 摘要
# ---------------------------------------------------------------------------
def test_rule_key_normalizes_trim_case_and_unicode():
    assert rule_key(" Wembuu ") == rule_key("wembuu") == "wembuu"
    assert rule_key(unicodedata.normalize("NFD", "José")) == rule_key("josé")


def test_rules_identity_depends_on_order():
    a, b = Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")
    assert rules_identity([a, b]) != rules_identity([b, a])
    assert rules_identity([a, b]) == rules_identity([Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")])


def test_rules_identity_depends_on_the_enable_flag():
    assert rules_identity([Rule("A", "B")]) != rules_identity([Rule("A", "B", enable=False)])


def test_algorithm_versions_cover_all_three_stages():
    versions = algorithm_versions()
    assert set(versions) == {"pre_replace", "prompt_match", "post_replace"}
    assert all(versions.values())


# ---------------------------------------------------------------------------
# 相邻命中不是重叠命中（批次 7a / S1 P2）
# ---------------------------------------------------------------------------
def test_two_touching_hits_stay_two_spans():
    """首尾相接的两处命中曾被当成"重叠"合并成一段。

    合并后整段只被替换成一个 target，第二次出现被静默吃掉——中文译文里两个术语
    紧挨着没有空格分隔，正是最常见的形态。
    """
    spans = find_match_spans("维姆布乌乌", "维姆布乌乌维姆布乌乌", 1.0)
    assert spans == [(0, 5), (5, 10)]

    text, hits = apply_post_replacements(
        "维姆布乌乌维姆布乌乌", [Rule("维姆布乌乌", "维姆布")]
    )
    assert text == "维姆布维姆布"
    assert len([hit for hit in hits if not hit.rejected]) == 2


def test_touching_hits_never_collapse_into_a_single_replacement():
    """ASCII 紧邻命中受边界守卫拒绝，但绝不能因为被合并而丢字。"""
    text, _hits = apply_post_replacements("Wembuuwembuu", [Rule("Wembuu", "Wembu")])
    assert text == "Wembuuwembuu"


def test_separated_hits_are_still_replaced_one_by_one():
    """正向对照：有分隔符时两处命中照常各替换一次。"""
    text, _hits = apply_post_replacements("Wembuu wembuu", [Rule("Wembuu", "Wembu")])
    assert text == "Wembu Wembu"


def test_overlapping_spans_are_still_merged():
    """正向对照：真正重叠（start < last_end）的区间仍然合并成一段。"""
    assert find_match_spans("aaaaa", "aaaaaa", 0.8) == [(0, 6)]


# ---------------------------------------------------------------------------
# 候选窗口不跨 cue 边界（批次 8a：S1 P3）
# ---------------------------------------------------------------------------
def test_phrase_windows_do_not_span_two_cues():
    """上一条的尾词 + 下一条的首词凑成的短语，在本批次里并不存在。

    整批用 ``\n`` 拼成一段时滑窗照样跨过去，规则被假阳性地注入提示词。
    """
    rule = Rule("Bani Suwayf", "Beni Suef")
    segments = ["we visited Bani", "Suwayf was closed"]

    assert matches_prompt_rule(segments, rule, PromptMatchConfig()) is None
    assert select_prompt_rules(segments, [rule], PromptMatchConfig()) == []


def test_a_phrase_inside_one_cue_still_matches():
    """正向对照：真正落在同一条 cue 里的短语必须照常命中。"""
    rule = Rule("Bani Suwayf", "Beni Suef")

    assert matches_prompt_rule(
        ["we visited Bani Suwayf today", "next line"], rule, PromptMatchConfig()
    ) is not None


def test_a_phrase_across_a_line_break_inside_one_cue_still_matches():
    """cue 内部的排版换行是同一句话，短语跨行是真实命中，不能一起挡掉。"""
    rule = Rule("Bani Suwayf", "Beni Suef")

    assert matches_prompt_rule(
        ["we visited Bani\nSuwayf today"], rule, PromptMatchConfig()
    ) is not None


def test_a_plain_string_still_behaves_as_one_segment():
    """向后兼容：传字符串时语义与从前完全一致。"""
    rule = Rule("Bani Suwayf", "Beni Suef")

    assert matches_prompt_rule(
        "we visited Bani Suwayf today", rule, PromptMatchConfig()
    ) is not None
    assert select_prompt_rules([], [rule], PromptMatchConfig()) == []
