from __future__ import annotations

import pytest

from core.subtitles import PostProcessSettings, SubtitleDocument
from subforge_app.line_splitter import (
    EMPTY_PLACEHOLDER,
    flatten_to_single_line,
    format_subtitle_lines,
    format_translation_for_display,
)
from subforge_app.srt_parser import Subtitle, generate_translated_srt, parse
from subforge_app.translator import build_payload
from subforge_app.validator import validate


def test_pending_empty_and_real_translation_states_remain_distinct():
    document = SubtitleDocument(
        subtitles=[
            Subtitle(1, "00:00:00,000", "00:00:01,000", "One."),
            Subtitle(2, "00:00:01,000", "00:00:02,000", "Two."),
        ]
    )
    document.set_translation(1, "  ", PostProcessSettings())

    assert document.empty_translation_ids == {1}
    assert document.is_pending(2)
    assert document.empty_translation_ids == {1}
    assert document.translated_count() == 0

    assert document.fill_missing_as_empty() == [2]
    assert document.empty_translation_ids == {1, 2}
    assert not document.is_pending(2)

    document.set_translation(1, "译文", PostProcessSettings())
    assert document.empty_translation_ids == {2}
    assert document.translated_count() == 1


def test_clear_translations_resets_only_translation_state():
    document = SubtitleDocument(
        subtitles=[
            Subtitle(1, "00:00:00,000", "00:00:01,000", "One."),
            Subtitle(2, "00:00:01,000", "00:00:02,000", "Two."),
        ]
    )
    document.set_translation(1, "译文", PostProcessSettings())
    document.fill_missing_as_empty()
    document.record_translation_source("fingerprint-a")

    assert document.clear_translations() == [1, 2]
    assert document.translations == document.raw_translations == {}
    assert document.empty_translation_ids == set()
    assert document.translated_count() == 0
    assert document.untranslated_ids() == [1, 2]
    assert document.translation_fingerprint == ""
    assert document.is_pending(1)


def test_deleting_rows_rebuilds_empty_translation_ids_from_current_document():
    document = SubtitleDocument(
        subtitles=[
            Subtitle(1, "00:00:00,000", "00:00:01,000", "One."),
            Subtitle(2, "00:00:01,000", "00:00:02,000", "Two."),
            Subtitle(3, "00:00:02,000", "00:00:03,000", "Three."),
        ]
    )
    document.set_translation(1, "译文一", PostProcessSettings())
    document.fill_missing_as_empty()

    document.delete_rows([0])

    assert document.empty_translation_ids == {1, 2}
    assert document.translated_count() == 0


def test_merging_rows_keeps_empty_translation_state_on_renumbered_ids():
    document = SubtitleDocument(
        subtitles=[
            Subtitle(1, "00:00:00,000", "00:00:01,000", "One."),
            Subtitle(2, "00:00:01,000", "00:00:02,000", "Two."),
            Subtitle(3, "00:00:02,000", "00:00:03,000", "Three."),
        ]
    )
    document.set_translation(1, "", PostProcessSettings())
    document.fill_missing_as_empty()

    document.merge_rows([0, 1], PostProcessSettings())

    assert document.empty_translation_ids == {1, 2}


def test_translated_export_uses_placeholder_for_missing_translation():
    subtitles = [Subtitle(1, "00:00:00,000", "00:00:01,000", "Source")]

    exported = generate_translated_srt(subtitles, {})

    assert EMPTY_PLACEHOLDER in exported
    assert "\nSource\n" not in exported


def test_parse_rejects_duplicate_subtitle_ids(tmp_path):
    path = tmp_path / "duplicate.srt"
    path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nOne\n\n"
        "1\n00:00:01,000 --> 00:00:02,000\nTwo\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="重复"):
        parse(str(path))


def test_validator_rejects_boolean_id_and_blank_translation():
    assert not validate('{"tsl": [{"id": true, "txt": "译文"}]}', [1]).success
    assert not validate('{"tsl": [{"id": 1, "txt": "  "}]}', [1]).success


def test_initial_translation_payload_keeps_complete_source():
    subtitle = Subtitle(1, "00:00:00,000", "00:00:01,000", "x" * 30)

    payload = build_payload([subtitle], [subtitle], 0, {})

    assert payload["subtitles_to_translate"] == [{"id": 1, "text": "x" * 30}]


def test_hard_max_is_enforced_when_target_exceeds_it():
    text = format_subtitle_lines("中" * 12, target=20, hard_max=8)

    assert all(len(line) <= 8 for line in text.splitlines())


def test_system_rewrap_preserves_single_period_and_ellipsis_lines():
    period = format_translation_for_display(
        "中" * 8 + "。", False, target_visual_chars=8, hard_max_visual_chars=8
    )
    assert period.splitlines() == ["中" * 8, "。"]

    for ellipsis in ("…", "……", "..."):
        display = format_translation_for_display(
            "中" * 8 + ellipsis,
            False,
            target_visual_chars=8,
            hard_max_visual_chars=8,
        )
        assert display.splitlines() == ["中" * 8, ellipsis]


def test_preserving_model_linebreaks_keeps_punctuation_line():
    text = format_translation_for_display(
        "译文\n。", True, target_visual_chars=8, hard_max_visual_chars=8
    )

    assert text == "译文\n。"


@pytest.mark.parametrize(
    "text",
    [
        "1997：那年夏天",
        "24: 倒计时",
        "3:30 开始",
        "1.5 倍速",
        "1997. 那年夏天",
        "1、第一点",
        "1）第一点",
        "1：一比零",
        "100.5 公里",
        "1.第一条",
        "1. 2 号线",
    ],
)
def test_leading_numbers_in_translation_are_not_deleted(text):
    assert flatten_to_single_line(text) == text
    assert format_translation_for_display(text, False) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. 第一条", "第一条"),
        ("2) 第二条", "第二条"),
        ("#3. 第三条", "第三条"),
        ("  10.  第十条", "第十条"),
        ("100. 第一百条", "第一百条"),
    ],
)
def test_model_emitted_list_numbering_is_stripped(text, expected):
    assert flatten_to_single_line(text) == expected


def test_number_prefixed_translation_survives_into_export():
    document = SubtitleDocument(
        subtitles=[Subtitle(1, "00:00:00,000", "00:00:01,000", "1997. That summer")]
    )
    document.set_translation(1, "1997：那年夏天", PostProcessSettings())

    assert document.translations[1] == "1997：那年夏天"
    assert "1997：那年夏天" in generate_translated_srt(
        document.subtitles, document.translations
    )


@pytest.mark.parametrize("text", ["—", "–", "~", "?", "!", "、"])
def test_single_punctuation_translation_is_kept(text):
    assert format_subtitle_lines(text) == text
    assert format_translation_for_display(text, False) == text


def test_single_punctuation_translation_is_real_and_exported():
    document = SubtitleDocument(
        subtitles=[
            Subtitle(1, "00:00:00,000", "00:00:01,000", "But then—")
        ]
    )
    document.set_translation(1, "—", PostProcessSettings())

    assert document.translations[1] == "—"
    assert document.empty_translation_ids == set()
    assert document.is_real_translation(1)
    assert document.translated_count() == 1
    assert document.untranslated_ids() == []
    assert "\n—\n" in generate_translated_srt(
        document.subtitles, document.translations
    )


def test_punctuation_fragment_filtering_keeps_all_punctuation_only_lines():
    text = format_subtitle_lines("- - -", target=1, hard_max=2)
    assert text.splitlines() == ["-", "-", "-"]


def test_punctuation_fragments_from_a_split_are_dropped():
    text = format_subtitle_lines("中" * 8 + "—", target=8, hard_max=8)
    assert text.splitlines() == ["中" * 8]


def test_display_settings_reject_invalid_bounds():
    with pytest.raises(ValueError, match="目标"):
        PostProcessSettings(target_visual_chars=20, hard_max_visual_chars=10)
    with pytest.raises(ValueError):
        PostProcessSettings(target_visual_chars=0)


def test_runaway_translation_is_wrapped_without_losing_text():
    runaway = "中" * 30000
    text = format_translation_for_display(
        runaway, False, target_visual_chars=18, hard_max_visual_chars=22
    )

    lines = text.splitlines()
    assert len(lines) > 1000
    assert "".join(lines) == runaway


def test_normal_length_translation_is_unchanged():
    short = "中" * 8 + "。" + "中" * 8
    assert format_translation_for_display(
        short, False, target_visual_chars=18, hard_max_visual_chars=22
    ) == short

    text = format_translation_for_display(
        "中" * 20 + "。" + "中" * 20,
        False,
        target_visual_chars=18,
        hard_max_visual_chars=22,
    )
    assert text.splitlines() == ["中" * 20 + "。", "中" * 20]
