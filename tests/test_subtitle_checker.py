"""三类本地检查的汇总行为（计划 §4.3–§4.5、§14.1）。

* 重复字幕 —— Subtitle Edit *Find double lines*
* 重复词   —— Subtitle Edit *Find double words*
* 拼写检查 —— Subtitle Edit *Spell check*

检查只定位与汇总，**绝不**修改字幕、绝不自动加规则；扫描输入必须是调用方给的
内存快照（当前处理后预览），而不是磁盘上的 SRT。
"""

from __future__ import annotations

import pytest

from core.subtitle_checks import (
    CancellationToken,
    CheckConfig,
    SubtitleChecker,
    SubtitleCue,
    SubtitleSnapshot,
)
from core.subtitle_checks.checker import occurrences_of
from core.subtitle_checks.word_lists import EnglishWordLists

from tests.test_subtitle_check_word_lists import FakeBackend


def _snapshot(*texts: str, key: str = "D:/x.srt") -> SubtitleSnapshot:
    return SubtitleSnapshot(
        document_key=key,
        cues=tuple(
            SubtitleCue(id=index, text=text) for index, text in enumerate(texts, start=1)
        ),
    )


def _checker(known=(), names=(), suggestions=()) -> SubtitleChecker:
    return SubtitleChecker(
        EnglishWordLists(
            backends=(FakeBackend("en_US", known=known, suggestions=suggestions),),
            names=set(names),
        )
    )


_KNOWN = ["he", "said", "the", "cat", "is", "here", "a", "and", "arrives", "city"]


# ---------------------------------------------------------------------------
# 重复字幕
# ---------------------------------------------------------------------------
def test_adjacent_identical_cues_are_both_reported():
    report = _checker(_KNOWN).check(_snapshot("Hello", "Hello"))
    assert [item.cue_id for item in report.duplicate_cues] == [1, 2]


def test_three_identical_cues_each_appear_once():
    report = _checker(_KNOWN).check(_snapshot("Hello", "Hello", "Hello"))
    assert [item.cue_id for item in report.duplicate_cues] == [1, 2, 3]


def test_non_adjacent_duplicates_are_not_reported():
    report = _checker(_KNOWN).check(_snapshot("Hello", "Other", "Hello"))
    assert report.duplicate_cues == ()


def test_a_cue_that_is_only_tags_is_skipped():
    report = _checker(_KNOWN).check(_snapshot("<i></i>", "<i></i>"))
    assert report.duplicate_cues == ()


def test_duplicate_detection_ignores_case_and_tags():
    report = _checker(_KNOWN).check(_snapshot("<i>Hello</i>", "HELLO"))
    assert len(report.duplicate_cues) == 2


def test_duplicate_default_term_text_is_the_whole_line():
    report = _checker(_KNOWN).check(_snapshot("Hello there", "Hello there"))
    assert report.duplicate_cues[0].default_term_text == "Hello there"


# ---------------------------------------------------------------------------
# 重复词
# ---------------------------------------------------------------------------
def test_double_words_are_grouped_per_cue():
    report = _checker(_KNOWN).check(_snapshot("the the cat", "the big big cat"))
    assert [(item.cue_id, item.words) for item in report.double_words] == [
        (1, ("the",)),
        (2, ("big",)),
    ]


def test_double_word_default_term_text_is_the_repeated_word():
    report = _checker(_KNOWN).check(_snapshot("the the cat"))
    assert report.double_words[0].default_term_text == "the"
    assert report.double_words[0].joined_words == "the"


def test_double_word_detection_can_be_switched_off():
    report = _checker(_KNOWN).check(
        _snapshot("the the cat"), CheckConfig(detect_double_words=False)
    )
    assert report.double_words == ()


# ---------------------------------------------------------------------------
# 拼写
# ---------------------------------------------------------------------------
def test_unknown_words_are_summarised_by_normalized_key():
    """``Zzarro`` / ``zzarro`` / ``ZZARRO`` 汇总成一行，但保留首次表面形式。"""
    report = _checker(_KNOWN).check(_snapshot("Zzarro here", "zzarro here", "ZZARRO here"))

    assert len(report.spelling) == 1
    entry = report.spelling[0]
    assert entry.first_surface == "Zzarro"
    assert entry.count == 3
    assert entry.cue_ids == (1, 2, 3)
    assert entry.default_term_text == "Zzarro"


def test_spelling_results_are_ordered_by_count_then_key():
    report = _checker(_KNOWN).check(
        _snapshot("Qqxx here", "Zzarro here", "Zzarro here", "Aaywq here")
    )
    assert [entry.first_surface for entry in report.spelling] == [
        "Zzarro",
        "Aaywq",
        "Qqxx",
    ]


def test_the_same_input_produces_the_same_order_every_time():
    checker = _checker(_KNOWN)
    snapshot = _snapshot("Qqxx Zzarro", "Aaywq Qqxx")
    first = [entry.key for entry in checker.check(snapshot).spelling]
    second = [entry.key for entry in checker.check(snapshot).spelling]
    assert first == second


def test_context_samples_are_captured_and_capped():
    report = _checker(_KNOWN).check(
        _snapshot(*[f"line {index} Zzarro here" for index in range(5)]),
        CheckConfig(max_samples_per_word=2),
    )
    entry = report.spelling[0]
    assert len(entry.samples) == 2
    assert "Zzarro" in entry.samples[0]


def test_suggestions_come_from_the_word_lists():
    report = _checker(_KNOWN, suggestions=["Zarro", "Bizarro"]).check(
        _snapshot("Zzarro here"), CheckConfig(include_suggestions=True)
    )
    assert report.spelling[0].suggestions == ("Zarro", "Bizarro")


def test_suggestions_are_not_computed_during_the_scan_by_default():
    """Hunspell 出建议比查词慢两个数量级，扫描阶段绝不能顺手全算一遍。

    整表预先求建议会让一次检查从秒级变成分钟级，中途既没有进度也无法取消。
    交互式调用只在用户展开某一条时单独求那一个词的建议。
    """
    asked: list[str] = []

    class RecordingBackend(FakeBackend):
        def suggest(self, word: str, limit: int = 8):
            asked.append(word)
            return super().suggest(word, limit=limit)

    word_lists = EnglishWordLists(
        backends=(RecordingBackend("en_US", known=_KNOWN, suggestions=["Zarro"]),),
        revision="test",
    )
    report = SubtitleChecker(word_lists).check(_snapshot("Zzarro here"))

    assert report.spelling[0].first_surface == "Zzarro"
    assert report.spelling[0].suggestions == ()
    assert asked == []
    # 词层照常交给上层，按需求建议时用的就是它。
    assert word_lists.suggest("Zzarro") == ("Zarro",)


def test_known_names_never_reach_the_spelling_tab():
    report = _checker(_KNOWN, names=["Wembuu"]).check(_snapshot("Wembuu arrives"))
    assert report.spelling == ()


def test_spell_check_can_be_switched_off():
    report = _checker(_KNOWN).check(
        _snapshot("Zzarro here"), CheckConfig(check_spelling=False)
    )
    assert report.spelling == ()


def test_missing_spell_backend_skips_spelling_and_preserves_diagnostics():
    from core.subtitle_checks.models import Diagnostic

    checker = SubtitleChecker(
        EnglishWordLists(
            user_words={"known-locally"},
            diagnostics=(
                Diagnostic(code="dictionary_load_failed", message="词典加载失败"),
            ),
        )
    )

    report = checker.check(_snapshot("Every word would otherwise look unknown"))

    assert report.spelling == ()
    assert [item.code for item in report.diagnostics] == [
        "dictionary_load_failed",
        "spell_backend_unavailable",
    ]
    assert "已跳过拼写" in report.diagnostics[-1].message


def test_occurrences_expand_a_summary_back_into_positions():
    report = _checker(_KNOWN).check(_snapshot("Zzarro here", "Zzarro here"))
    occurrences = occurrences_of(report.spelling[0])
    assert [item.cue_id for item in occurrences] == [1, 2]


# ---------------------------------------------------------------------------
# 报告契约
# ---------------------------------------------------------------------------
def test_report_counts_cover_all_three_tabs():
    report = _checker(_KNOWN).check(_snapshot("the the cat", "the the cat", "Zzarro"))
    assert report.counts == {"duplicate_cues": 2, "double_words": 2, "spelling": 1}


def test_report_binds_the_document_key_and_digest():
    snapshot = _snapshot("Hello", key="D:/movie.srt")
    report = _checker(_KNOWN).check(snapshot)
    assert report.document_key == "D:/movie.srt"
    assert report.document_digest == snapshot.document_digest


def test_document_digest_changes_with_the_text():
    assert _snapshot("Hello").document_digest != _snapshot("Hello!").document_digest


def test_the_scan_input_is_the_in_memory_preview_not_the_disk_file(tmp_path):
    """处理后预览才是扫描输入：已被规则纠正的拼写不该再报成错误。"""
    from core.subtitles.model import SubtitleDocument
    from core.terms.matching import Rule

    srt = tmp_path / "movie.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nWembuu arrives\n\n", encoding="utf-8"
    )
    document = SubtitleDocument.load(str(srt))
    document.apply_source_rules([Rule("Wembuu", "Wembu")])

    snapshot = SubtitleSnapshot.from_subtitles(str(srt), document.subtitles)
    report = _checker(_KNOWN, names=["Wembu"]).check(snapshot)

    assert snapshot.cues[0].text == "Wembu arrives"
    assert report.spelling == (), "被前处理修好的拼写不应再出现"
    assert srt.read_text(encoding="utf-8").count("Wembuu") == 1, "磁盘文件未被改动"


def test_cancellation_stops_the_scan_and_marks_the_report():
    token = CancellationToken()
    token.cancel()
    report = _checker(_KNOWN).check(_snapshot("Zzarro", "Zzarro"), None, token)

    assert report.cancelled is True
    assert report.completed is False
    assert report.spelling == ()


def test_cancellation_token_refuses_implicit_truthiness():
    with pytest.raises(TypeError):
        bool(CancellationToken())


def test_word_list_diagnostics_are_carried_into_the_report():
    from core.subtitle_checks.models import Diagnostic

    checker = SubtitleChecker(
        EnglishWordLists(diagnostics=(Diagnostic(code="x", message="词典缺失"),))
    )
    report = checker.check(_snapshot("Hello"))
    assert report.diagnostics[0].message == "词典缺失"
    assert [item.code for item in report.diagnostics] == [
        "x",
        "spell_backend_unavailable",
    ]


def test_snapshot_from_subtitles_parses_timecodes():
    from subforge_app.srt_parser import Subtitle

    snapshot = SubtitleSnapshot.from_subtitles(
        "D:/x.srt",
        [Subtitle(id=1, start="00:00:01,500", end="00:00:02,000", text="Hi")],
    )
    assert snapshot.cues[0].start_ms == 1500
    assert snapshot.cues[0].end_ms == 2000


# ---------------------------------------------------------------------------
# 定位与取消（批次 7a / S1 P2）
# ---------------------------------------------------------------------------
def test_occurrence_context_belongs_to_its_own_cue():
    """样本上限按 cue 计，且必须与 cue 一一对应。

    文本相同的两条 cue 曾被样本去重合并掉，导致 `occurrences_of` 用同一个下标
    索引两个长度不同的列表：第二条拿到第三条 cue 的上下文，最后一条拿到空串。
    """
    report = _checker(_KNOWN).check(
        _snapshot("Zzarro", "Zzarro", "he said Zzarro here")
    )
    entry = report.spelling[0]
    assert entry.cue_ids == (1, 2, 3)

    occurrences = occurrences_of(entry)
    assert [item.cue_id for item in occurrences] == [1, 2, 3]
    samples = {item.cue_id: item.sample for item in occurrences}
    assert samples[1] == "Zzarro"
    assert samples[2] == "Zzarro"
    assert samples[3] == "he said Zzarro here"


def test_occurrence_without_a_captured_sample_is_empty_but_never_borrowed():
    """正向对照：样本上限用完后，多出来的 cue 只是没有样本，不会借用别人的。"""
    report = _checker(_KNOWN).check(
        _snapshot("a Zzarro", "the Zzarro", "he said Zzarro here"),
        CheckConfig(max_samples_per_word=2),
    )
    occurrences = occurrences_of(report.spelling[0])
    assert [item.cue_id for item in occurrences] == [1, 2, 3]
    assert occurrences[0].sample == "a Zzarro"
    assert occurrences[1].sample == "the Zzarro"
    assert occurrences[2].sample == ""


def test_cancelling_during_suggestions_keeps_every_unknown_word():
    """取消发生在求建议阶段时，报告不得悄悄丢掉剩余未知词。

    旧实现直接 `break` 出组装循环，而 `cancelled` 只由 cue 扫描循环设置，
    最终得到一份 `completed=True` 却缺条目的报告，调用方会把它当完整结果落地。
    """
    token = CancellationToken()

    class CancellingWordLists(EnglishWordLists):
        def suggest(self, word: str, limit: int = 8):
            token.cancel()
            return super().suggest(word, limit=limit)

    checker = SubtitleChecker(
        CancellingWordLists(
            backends=(FakeBackend("en_US", known=_KNOWN, suggestions=["Zarro"]),),
        )
    )
    report = checker.check(
        _snapshot("Zzarro", "Qqxx", "Aaywq"), CheckConfig(include_suggestions=True), token
    )

    assert report.completed is True
    assert report.cancelled is False
    assert sorted(entry.first_surface for entry in report.spelling) == [
        "Aaywq",
        "Qqxx",
        "Zzarro",
    ]


def test_suggestions_are_still_computed_when_nothing_is_cancelled():
    """正向对照：没有取消时，建议照常一条不落地算出来。"""
    report = _checker(_KNOWN, suggestions=["Zarro"]).check(
        _snapshot("Zzarro", "Qqxx"), CheckConfig(include_suggestions=True)
    )
    assert all(entry.suggestions == ("Zarro",) for entry in report.spelling)
