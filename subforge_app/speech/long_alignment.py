"""Locate original text from observed ASR words; never infer time from text size.

The pinned standalone Qwen aligner does not partition an external transcript.
We use bounded, timed ASR only as evidence for unique text boundaries, then
force-align the original text in those audio windows. Source subtitle times
are deliberately absent from this planner.
"""

from __future__ import annotations

import math
import unicodedata
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from .contracts import AlignmentUnit, AudioWindow, SourceCue, SpeechError
from .text_mapping import _mapped_characters, normalized_match_text


ALIGNMENT_WINDOW_SECONDS = 180
_CONTEXT = 12
_PADDING = 1.0


def _unreliable(detail: str) -> SpeechError:
    return SpeechError(
        "text_location_unreliable",
        f"无法可靠定位原文：{detail}。请确认文本与所选音轨一致，或分开配对对应片段后重试。",
    )


@dataclass(frozen=True)
class _Boundary:
    position: int
    source_offset: int
    observed_position: int
    left_end: float
    right_start: float


def _word_boundary(text: str, offset: int) -> bool:
    if offset == 0 or offset == len(text):
        return True
    left, right = text[offset - 1], text[offset]
    if not (left.isalnum() and right.isalnum()):
        return True
    return any(
        part in unicodedata.name(left, "") or part in unicodedata.name(right, "")
        for part in ("CJK", "HIRAGANA", "KATAKANA", "HANGUL")
    )


def plan_located_windows(
    text: str, units: tuple[AlignmentUnit, ...], duration: float, sample_rate: int = 16000,
) -> tuple[AudioWindow, ...]:
    """Partition all original characters at unique, monotonic observed word edges.

    A boundary needs 12 exact normalized context characters unique in both
    texts. Gaps/ASR errors inside each window are checked by bounded sequence
    matching. Repetition, insufficient evidence and mismatched scripts fail
    explicitly. Times come only from observed word edges, plus audio context.
    """
    if not math.isfinite(duration) or duration <= 0:
        raise _unreliable("音轨为空")
    source_spans = [
        (folded, start, end)
        for character, start, end in _mapped_characters(text, 0)
        for folded in character.casefold()
    ]
    source = "".join(char for char, _, _ in source_spans)
    observed_parts: list[str] = []
    observed_units: list[AlignmentUnit] = []
    char_units: list[int] = []
    previous_start = -1.0
    for unit in units:
        if (not math.isfinite(unit.start) or not math.isfinite(unit.end)
                or unit.start < previous_start or unit.start < 0
                or unit.end < unit.start or unit.end > duration):
            raise _unreliable("识别定位时间无效或顺序不一致")
        previous_start = unit.start
        normalized = normalized_match_text(unit.text).casefold()
        if normalized:
            char_units.extend([len(observed_units)] * len(normalized))
            observed_units.append(unit)
            observed_parts.append(normalized)
    observed = "".join(observed_parts)
    if min(len(source), len(observed)) < _CONTEXT:
        raise _unreliable("可核对的语音文字不足")

    def contexts(value: str):
        return (value[index:index + _CONTEXT] for index in range(len(value) - _CONTEXT + 1))

    source_counts = Counter(contexts(source))
    observed_counts = Counter(contexts(observed))
    unique_positions = {
        source[index:index + _CONTEXT]: index
        for index in range(len(source) - _CONTEXT + 1)
        if source_counts[source[index:index + _CONTEXT]] == 1
    }
    observed_positions = {
        observed[index:index + _CONTEXT]: index
        for index in range(len(observed) - _CONTEXT + 1)
        if observed_counts[observed[index:index + _CONTEXT]] == 1
    }

    # Endpoints can trim long leading/trailing silence only with exact evidence.
    first = observed_positions.get(source[:_CONTEXT])
    last = observed_positions.get(source[-_CONTEXT:])
    first = first if source_counts[source[:_CONTEXT]] == 1 else None
    last = last if source_counts[source[-_CONTEXT:]] == 1 else None
    start_time, start_position = 0.0, 0
    end_time, end_position = duration, len(observed)
    if first is not None and (first == 0 or char_units[first - 1] != char_units[first]):
        start_time = observed_units[char_units[first]].start
        start_position = first
    if last is not None:
        last_end = last + _CONTEXT
        if last_end == len(observed) or char_units[last_end - 1] != char_units[last_end]:
            end_time = observed_units[char_units[last_end - 1]].end
            end_position = last_end
    boundaries = [_Boundary(0, 0, start_position, start_time, start_time)]
    half = _CONTEXT // 2
    for position in range(half, len(observed) - half + 1):
        if char_units[position - 1] == char_units[position]:
            continue  # Never interpolate inside a model word.
        context = observed[position - half:position + half]
        source_start = unique_positions.get(context)
        if source_start is None or observed_counts[context] != 1:
            continue
        source_position = source_start + half
        if source_spans[source_position][1] == source_spans[source_position - 1][1]:
            continue  # Case folding may expand a single source character.
        offset = source_spans[source_position][1]
        if not _word_boundary(text, offset):
            continue
        left = observed_units[char_units[position - 1]]
        right = observed_units[char_units[position]]
        if source_position <= boundaries[-1].position:
            raise _unreliable("原文与识别段落顺序不一致")
        boundaries.append(_Boundary(source_position, offset, position, left.end, right.start))
    boundaries.append(_Boundary(len(source), len(text), end_position, end_time, end_time))

    result: list[AudioWindow] = []
    cursor = 0
    while cursor < len(boundaries) - 1:
        current = boundaries[cursor]
        start = max(0, math.floor((current.right_start - _PADDING) * sample_rate))
        candidates = []
        for index in range(cursor + 1, len(boundaries)):
            candidate = boundaries[index]
            end = min(round(duration * sample_rate), math.ceil((candidate.left_end + _PADDING) * sample_rate))
            span = (end - start) / sample_rate
            if span <= 0 or span > ALIGNMENT_WINDOW_SECONDS:
                break
            candidates.append((index, end, span))
        if not candidates:
            raise _unreliable("相邻可靠位置之间超过模型窗口，或存在重复且无法区分的段落")
        preferred = [entry for entry in candidates if entry[2] <= 120]
        next_index, end, _span = (preferred or candidates)[-1]
        following = boundaries[next_index]
        expected = source[current.position:following.position]
        actual = observed[current.observed_position:following.observed_position]
        if max(len(expected), len(actual)) > 8192:
            raise _unreliable("单段文字密度异常")
        matcher = SequenceMatcher(None, expected, actual, autojunk=False)
        missing = max((i2 - i1 for op, i1, i2, _j1, _j2 in matcher.get_opcodes() if op != "equal"), default=0)
        if matcher.ratio() < 0.65 or missing > 64:
            raise _unreliable("原文与该段语音差异过大")
        fragment = text[current.source_offset:following.source_offset]
        cue = SourceCue(str(len(result)), fragment, start / sample_rate, end / sample_rate)
        result.append(AudioWindow(len(result), start, end, sample_rate, (cue,)))
        cursor = next_index
    if "".join(window.cues[0].text for window in result) != text:
        raise _unreliable("分段未覆盖全文")
    return tuple(result)
