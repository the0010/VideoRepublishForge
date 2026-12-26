from __future__ import annotations

import pytest

from media_source.subtitle_normalizer import normalize_online_srt


def _cue(identifier: int, start: str, end: str, upper: str, lower: str) -> str:
    return f"{identifier}\n{start} --> {end}\n{upper}\n{lower}"


def _document(*cues: str) -> str:
    return "\n\n".join(cues) + "\n\n"


def test_normal_subtitles_keep_real_multiline_text_and_repeated_cues():
    source = _document(
        "8\n00:00:01,000 --> 00:00:02,000\nfirst line\nsecond line",
        "10\n00:00:02,000 --> 00:00:03,000\nrepeat",
        "11\n00:00:03,000 --> 00:00:04,000\nrepeat",
    )

    assert normalize_online_srt(source) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\nfirst line\nsecond line",
        "2\n00:00:02,000 --> 00:00:03,000\nrepeat",
        "3\n00:00:03,000 --> 00:00:04,000\nrepeat",
    )


def test_clock_text_after_a_numeric_body_row_is_preserved_as_multiline_dialogue():
    source = _document(
        "7\n00:00:01,000 --> 00:00:02,000\n"
        "00:00:10 is a timestamp mentioned in the dialogue.\n"
        "12\n00:00:20 is another quoted time."
    )

    assert normalize_online_srt(source) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\n"
        "00:00:10 is a timestamp mentioned in the dialogue.\n"
        "12\n00:00:20 is another quoted time."
    )


def test_clock_text_without_a_real_cue_header_is_not_a_timed_document():
    with pytest.raises(ValueError, match="no timed cues"):
        normalize_online_srt(
            "12\n00:00:20 is another quoted time.\n"
            "00:00:10 is a timestamp mentioned in the dialogue."
        )


def test_bom_crlf_and_an_empty_first_body_row_are_parsed_without_losing_text():
    source = "\ufeff9\r\n0:00:01.5 --> 0:00:02.05\r\n\r\n  hello  \r\n"

    assert normalize_online_srt(source) == (
        "1\n00:00:01,500 --> 00:00:02,050\nhello\n\n"
    )


def test_ten_millisecond_carry_emits_the_new_lower_row_only():
    source = _document(
        _cue(1, "00:00:00,000", "00:00:00,010", "", "old"),
        _cue(2, "00:00:00,010", "00:00:00,200", "old", "new"),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:00,000 --> 00:00:00,010\nold",
        "2\n00:00:00,010 --> 00:00:00,200\nnew",
    )


def test_blank_lower_carry_extends_the_visible_line_for_its_full_duration():
    source = _document(
        _cue(1, "00:00:31,160", "00:00:31,400", "", "Brilliant"),
        _cue(2, "00:00:31,400", "00:00:40,620", "Brilliant", ""),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:31,160 --> 00:00:40,620\nBrilliant"
    )


def test_last_whitespace_only_lower_row_is_kept_without_a_trailing_separator():
    source = (
        _cue(1, "00:00:01,000", "00:00:02,000", "", "A")
        + "\n\n"
        + _cue(2, "00:00:02,000", "00:00:09,220", "A", " ")
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:01,000 --> 00:00:09,220\nA"
    )


def test_ambiguous_music_and_single_word_rows_are_retained():
    source = _document(
        _cue(1, "00:00:01,000", "00:00:02,000", "♪", "♪ music"),
        _cue(2, "00:00:02,000", "00:00:03,000", "", "word"),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\n♪\n♪ music",
        "2\n00:00:02,000 --> 00:00:03,000\nword",
    )


def test_music_and_single_words_are_retained_when_the_rolling_chain_is_valid():
    source = _document(
        _cue(1, "00:00:01,000", "00:00:02,000", "", "[music]"),
        _cue(2, "00:00:02,000", "00:00:03,000", "[music]", "word"),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\n[music]",
        "2\n00:00:02,000 --> 00:00:03,000\nword",
    )


def test_identical_upper_and_lower_rows_are_two_speech_events():
    source = _document(
        _cue(1, "00:00:01,000", "00:00:02,000", "", "echo"),
        _cue(2, "00:00:02,000", "00:00:03,000", "echo", "echo"),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\necho",
        "2\n00:00:02,000 --> 00:00:03,000\necho",
    )


@pytest.mark.parametrize(
    ("cues", "expected"),
    [
        (
            (
                _cue(1, "00:00:01,000", "00:00:02,000", "", "A"),
                _cue(2, "00:00:02,000", "00:00:03,000", "", ""),
                _cue(3, "00:00:03,000", "00:00:04,000", "A", ""),
            ),
            (
                "1\n00:00:01,000 --> 00:00:02,000\nA",
                "2\n00:00:03,000 --> 00:00:04,000\nA",
            ),
        ),
        (
            (
                _cue(1, "00:00:01,000", "00:00:02,000", "", "A"),
                _cue(2, "00:00:02,100", "00:00:04,000", "A", ""),
            ),
            (
                "1\n00:00:01,000 --> 00:00:02,000\nA",
                "2\n00:00:02,100 --> 00:00:04,000\nA",
            ),
        ),
    ],
)
def test_empty_cues_and_time_gaps_break_carry_extension(cues, expected):
    assert normalize_online_srt(
        _document(*cues), youtube_automatic=True
    ) == _document(*expected)


@pytest.mark.parametrize(
    "cues",
    [
        (
            _cue(1, "00:00:01,000", "00:00:02,000", "", "A"),
            _cue(2, "00:00:02,000", "00:00:03,000", "wrong", "B"),
        ),
        (
            _cue(1, "00:00:01,000", "00:00:02,000", "old", "new"),
            _cue(2, "00:00:02,000", "00:00:03,000", "new", "next"),
        ),
    ],
)
def test_inconsistent_rolling_shape_falls_back_without_dropping_rows(cues):
    source = _document(*cues)
    expected = _document(
        "1\n00:00:01,000 --> 00:00:02,000\n" + "\n".join(
            line for line in cues[0].split("\n")[2:] if line.strip()
        ),
        "2\n00:00:02,000 --> 00:00:03,000\n" + "\n".join(
            line for line in cues[1].split("\n")[2:] if line.strip()
        ),
    )

    assert normalize_online_srt(source, youtube_automatic=True) == expected


def test_automatic_captions_from_non_youtube_sources_keep_both_rows():
    source = _document(
        _cue(1, "00:00:01,000", "00:00:02,000", "", "A"),
        _cue(2, "00:00:02,000", "00:00:03,000", "A", "B"),
    )

    assert normalize_online_srt(source, youtube_automatic=False) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\nA",
        "2\n00:00:02,000 --> 00:00:03,000\nA\nB",
    )


@pytest.mark.parametrize(
    "source",
    [
        "",
        _document(_cue(1, "00:00:01,000", "00:00:02,000", "", "")),
        "1\nsubtitle without a time\ntext\n\n",
        "1\n00:00:02,000 --> 00:00:01,000\nbackwards\n\n",
        "1\n00:61:02,000 --> 00:61:03,000\ninvalid minutes\n\n",
        "00:00:01,000 --> 00:00:02,000\nmissing id\n\n",
    ],
)
def test_empty_or_malformed_documents_fail(source):
    with pytest.raises(ValueError):
        normalize_online_srt(source)


def test_empty_body_blocks_are_removed_and_remaining_ids_are_renumbered():
    source = _document(
        "42\n00:00:00,000 --> 00:00:01,000\n   ",
        "99\n0:00:01.1 --> 0:00:02.2\n  \\h word \\h  ",
    )

    normalized = normalize_online_srt(source)

    assert normalized == "1\n00:00:01,100 --> 00:00:02,200\nword\n\n"
    assert normalized.count("\n\n") == 1


def test_multiple_separator_blank_rows_are_cleaned_without_losing_real_lines():
    source = (
        "17\n00:00:01,000 --> 00:00:02,000\nfirst\n\n\n\nsecond\n\n\n"
        "23\n00:00:02,000 --> 00:00:03,000\nthird\n\n"
    )

    assert normalize_online_srt(source) == _document(
        "1\n00:00:01,000 --> 00:00:02,000\nfirst\nsecond",
        "2\n00:00:02,000 --> 00:00:03,000\nthird",
    )
