"""Contract tests for speech windowing, alignment, and export helpers."""

from __future__ import annotations

import csv
import io
import json
import re

import pytest

from subforge_app.speech.contracts import (
    AlignmentUnit,
    SourceCue,
    SpeechJobRequest,
    SpeechResult,
)
from subforge_app.speech.exporters import render_result
from subforge_app.speech.registry import (
    MODEL_REGISTRY,
    QWEN_ASR_LANGUAGES,
    output_formats,
    qwen_language,
)
from subforge_app.speech.text_mapping import group_punctuation, map_units_to_cues
from subforge_app.speech.windowing import fixed_windows, plan_cue_windows


def test_nested_json_mappings_are_deeply_immutable_copies() -> None:
    nested = {"provider": {"flags": ["safe", {"depth": 2}]}}
    result = SpeechResult("hello", "en", provenance=nested)
    request = SpeechJobRequest("job", "video.mp4", automation=nested)
    nested["provider"]["flags"][1]["depth"] = 9

    assert result.provenance["provider"]["flags"][1]["depth"] == 2
    assert request.automation["provider"]["flags"][1]["depth"] == 2
    with pytest.raises(TypeError):
        result.provenance["provider"]["new"] = True
    with pytest.raises(TypeError):
        result.provenance["provider"]["flags"][1]["depth"] = 3


def test_registry_has_the_pinned_asr_and_aligner_revisions() -> None:
    expected = {
        "qwen3-asr-0.6b": "5eb144179a02acc5e5ba31e748d22b0cf3e303b0",
        "qwen3-asr-1.7b": "7278e1e70fe206f11671096ffdd38061171dd6e5",
        "qwen3-forced-aligner-0.6b": "c7cbfc2048c462b0d63a45797104fc9db3ad62b7",
    }
    assert {model_id: entry.revision for model_id, entry in MODEL_REGISTRY.items()} == expected
    assert MODEL_REGISTRY["qwen3-asr-0.6b"].component_id == "speech-model:qwen3-asr-0.6b"


def test_alignment_language_and_format_capabilities_are_explicit() -> None:
    assert qwen_language("en", required=True) == "English"
    assert qwen_language("zh", required=True) == "Chinese"
    assert qwen_language("Italian", required=True) == "Italian"
    assert qwen_language("auto") is None
    assert qwen_language("Arabic") is None
    assert len(QWEN_ASR_LANGUAGES) == 30
    assert qwen_language("xx") is None
    with pytest.raises(ValueError):
        qwen_language("xx", required=True)
    assert output_formats("qwen3_asr", "none") == ("txt", "json")
    assert output_formats("qwen3_asr", "qwen3_forced_aligner") == (
        "srt", "vtt", "lrc", "json", "csv", "txt"
    )
    assert "srt" in output_formats("whisper_cpp", "none")
    with pytest.raises(ValueError):
        output_formats("qwen3_asr", "none", "translate")


def test_fixed_windows_are_contiguous_and_never_pad() -> None:
    windows = fixed_windows(total_samples=16_000 * 65, max_seconds=30)
    assert [(window.start_sample, window.end_sample) for window in windows] == [
        (0, 480_000),
        (480_000, 960_000),
        (960_000, 1_040_000),
    ]
    assert all(left.end_sample == right.start_sample for left, right in zip(windows, windows[1:]))


def test_cue_windows_use_elapsed_span_including_gaps_and_allow_overlap() -> None:
    cues = (
        SourceCue("a", "first", 0.25, 1.0),
        SourceCue("b", "overlap", 0.75, 1.5),
        SourceCue("c", "after gap", 2.0, 2.5),
        SourceCue("d", "later", 30.0, 30.5),
    )
    windows_30 = plan_cue_windows(cues, duration=40, max_seconds=30)
    assert len(windows_30) == 2
    assert windows_30[0].start_sample == 4_000
    assert windows_30[0].end_sample == 40_000
    assert windows_30[0].cues == cues[:3]
    assert windows_30[1].cues == cues[3:]

    windows_180 = plan_cue_windows(cues, duration=40, max_seconds=180)
    assert len(windows_180) == 1
    assert windows_180[0].start_sample == 4_000
    assert windows_180[0].end_sample == 488_000
    assert windows_180[0].cues == cues


@pytest.mark.parametrize("start", (1.001, 30.001, 3600.001))
def test_cue_window_sample_rounding_keeps_exact_thirty_second_cues(start: float) -> None:
    cue = SourceCue("exact", "whole cue", start, start + 30)
    window = plan_cue_windows((cue,), duration=start + 40, max_seconds=30)[0]
    start_sample = round(start * 16_000)
    assert (window.start_sample, window.end_sample) == (
        start_sample,
        start_sample + 480_000,
    )


def test_cue_window_rejects_sampled_span_over_thirty_seconds() -> None:
    start = 1.00101
    cue = SourceCue("over", "whole cue", start, start + 30)
    with pytest.raises(ValueError, match="cannot fit|window duration"):
        plan_cue_windows((cue,), duration=start + 40, max_seconds=30)


def test_cue_window_rejects_dense_single_cue_by_token_count() -> None:
    cue = SourceCue("dense", "a" * 448, 0, 2)
    with pytest.raises(ValueError, match="token limit"):
        plan_cue_windows(
            (cue,),
            duration=10,
            max_seconds=30,
            token_counter=lambda text: len(text),
            max_tokens=447,
        )


def test_repeated_words_map_sequentially_and_preserve_source_text() -> None:
    cues = (SourceCue("keep-me", "same, same!\n", 0.0, 3.0),)
    units = (
        AlignmentUnit("same", 0.1, 0.7),
        AlignmentUnit("same", 1.0, 1.8),
    )
    mapped_units, mapped_cues = map_units_to_cues(cues, units, window_offset=5, window_index=2)
    assert [unit.char_start for unit in mapped_units] == [0, 6]
    assert [unit.char_end for unit in mapped_units] == [4, 10]
    assert [unit.start for unit in mapped_units] == [5.1, 6.0]
    assert [unit.window_index for unit in mapped_units] == [2, 2]
    assert mapped_cues == (SourceCue("keep-me", "same, same!\n", 5.1, 6.8),)


def test_nfc_chinese_markup_punctuation_and_newlines_keep_originals() -> None:
    cue = SourceCue("source-id", "<i>Cafe\u0301</i>，你好！\n", 0.0, 5.0)
    units = (
        AlignmentUnit("Café", 0.2, 1.0),
        AlignmentUnit("你好", 1.2, 2.0),
    )
    mapped_units, mapped_cues = map_units_to_cues((cue,), units)
    assert mapped_units[0].char_start == 3
    assert mapped_units[0].char_end == 8
    assert mapped_units[1].cue_id == "source-id"
    assert mapped_cues[0].text == cue.text
    assert mapped_cues[0].cue_id == "source-id"


@pytest.mark.parametrize(
    "units",
    [
        (AlignmentUnit("hello", 0.0, 1.0),),
        (AlignmentUnit("hello brave world!", 0.0, 1.0),),
    ],
)
def test_mapping_rejects_dropped_or_inserted_words(units: tuple[AlignmentUnit, ...]) -> None:
    with pytest.raises(ValueError):
        map_units_to_cues((SourceCue("1", "hello world", 0, 2),), units)


def test_mapping_applies_window_offset_once_and_allows_zero_duration_unit() -> None:
    cue = SourceCue("c", "one two", 0.0, 3.0)
    units = (
        AlignmentUnit("one", 0.0, 0.0),
        AlignmentUnit("two", 0.5, 1.0),
    )
    mapped_units, mapped_cues = map_units_to_cues((cue,), units, window_offset=10)
    assert [(unit.start, unit.end) for unit in mapped_units] == [(10.0, 10.0), (10.5, 11.0)]
    assert mapped_cues[0].start == 10.0
    assert mapped_cues[0].end == 11.0
    with pytest.raises(ValueError, match="positive aligned duration"):
        map_units_to_cues((SourceCue("bad", "one", 0, 1),), (AlignmentUnit("one", 0, 0),))


def test_mapping_rejects_alignment_unit_crossing_source_cue_ids() -> None:
    cues = (
        SourceCue("left", "hel", 0.0, 1.0),
        SourceCue("right", "lo", 1.0, 2.0),
    )
    with pytest.raises(ValueError, match="crosses a source cue boundary"):
        map_units_to_cues(cues, (AlignmentUnit("hello", 0.1, 1.5),))


def test_sentence_grouping_preserves_original_text_and_end_punctuation() -> None:
    text = "Hello world!\n你好。"
    units = (
        AlignmentUnit("Hello", 0.0, 0.5),
        AlignmentUnit("world", 0.6, 1.2),
        AlignmentUnit("你好", 1.5, 2.0),
    )
    cues = group_punctuation(text, units)
    assert [cue.text for cue in cues] == ["Hello world!\n", "你好。"]
    assert "".join(cue.text for cue in cues) == text
    assert len(
        group_punctuation(
            "hello there",
            (AlignmentUnit("hello", 0.0, 0.5), AlignmentUnit("there", 0.6, 1.2)),
        )
    ) == 1


def test_exporters_round_trip_timed_formats_and_keep_ids_precision_and_overlap() -> None:
    result = SpeechResult(
        "one\ntwo",
        "en",
        units=(AlignmentUnit("one", 0.123456789, 0.9, 0, 3, "first"),),
        cues=(
            SourceCue("first", "one", 0.1234, 1.2345),
            SourceCue("second", "two", 1.0, 2.0),
        ),
        provenance={"model": {"revision": "abc"}},
    )
    srt = render_result(result, "srt")
    assert "first\n00:00:00,123 --> 00:00:01,235\none" in srt
    assert "second\n00:00:01,000 --> 00:00:02,000\ntwo" in srt
    parsed_srt = re.findall(r"(?m)^([^\n]+)\n(\d\d:\d\d:\d\d,\d{3}) --> (\d\d:\d\d:\d\d,\d{3})\n([^\n]+)$", srt)
    assert [row[0] for row in parsed_srt] == ["first", "second"]

    vtt = render_result(result, "vtt")
    assert vtt.startswith("WEBVTT\n\n")
    assert "00:00:00.123 --> 00:00:01.235" in vtt
    assert render_result(result, "lrc").startswith("[00:00.12]one")

    parsed_csv = list(csv.DictReader(io.StringIO(render_result(result, "csv"))))
    assert [row["unit_index"] for row in parsed_csv] == ["1"]
    assert parsed_csv[0]["start"] == repr(0.123456789)
    assert parsed_csv[0]["end"] == repr(0.9)
    cue_csv = render_result(
        SpeechResult("one\ntwo", "en", cues=result.cues), "csv"
    )
    parsed_cues = list(csv.DictReader(io.StringIO(cue_csv)))
    assert [row["cue_id"] for row in parsed_cues] == ["first", "second"]
    assert parsed_cues[0]["start"] == repr(0.1234)

    parsed_json = json.loads(render_result(result, "json"))
    assert parsed_json["schema_version"] == 1
    assert parsed_json["units"][0]["start"] == 0.123456789
    assert parsed_json["provenance"]["model"]["revision"] == "abc"


def test_subtitle_export_rejects_zero_or_millisecond_collapsed_duration() -> None:
    with pytest.raises(ValueError, match="positive-duration"):
        render_result(
            SpeechResult("tiny", "en", cues=(SourceCue("x", "tiny", 1.0, 1.0),)),
            "srt",
        )
    with pytest.raises(ValueError, match="collapses"):
        render_result(
            SpeechResult("tiny", "en", cues=(SourceCue("x", "tiny", 1.0, 1.0001),)),
            "vtt",
        )
