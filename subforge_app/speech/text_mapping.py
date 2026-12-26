"""Strict sequential text-to-alignment mapping and punctuation grouping."""

from __future__ import annotations

import math
import unicodedata
from dataclasses import replace
from collections.abc import Sequence

from .contracts import AlignmentUnit, SourceCue


def _is_skipped(character: str) -> bool:
    return character.isspace() or unicodedata.category(character).startswith("P")


def normalized_match_text(text: str) -> str:
    """NFC text with markup, punctuation, and whitespace removed."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    output: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "<":
            tag_end = text.find(">", index + 1)
            if tag_end >= 0:
                index = tag_end + 1
                continue
        end = index + 1
        while end < len(text) and unicodedata.combining(text[end]):
            end += 1
        cluster = unicodedata.normalize("NFC", text[index:end])
        output.extend(character for character in cluster if not _is_skipped(character))
        index = end
    return "".join(output)


def _mapped_characters(text: str, base_offset: int) -> list[tuple[str, int, int]]:
    """Return normalized characters with original half-open source spans."""

    mapped: list[tuple[str, int, int]] = []
    index = 0
    while index < len(text):
        if text[index] == "<":
            tag_end = text.find(">", index + 1)
            if tag_end >= 0:
                index = tag_end + 1
                continue
        end = index + 1
        while end < len(text) and unicodedata.combining(text[end]):
            end += 1
        cluster = unicodedata.normalize("NFC", text[index:end])
        for character in cluster:
            if not _is_skipped(character):
                mapped.append((character, base_offset + index, base_offset + end))
        index = end
    return mapped


def _finite_time(value: float, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be a finite number") from error
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _validate_units(units: Sequence[AlignmentUnit]) -> tuple[AlignmentUnit, ...]:
    materialized = tuple(units)
    for unit in materialized:
        if not isinstance(unit, AlignmentUnit):
            raise TypeError("units must contain AlignmentUnit values")
        if not isinstance(unit.text, str):
            raise TypeError("alignment unit text must be a string")
        start = _finite_time(unit.start, "alignment unit start")
        end = _finite_time(unit.end, "alignment unit end")
        if start < 0 or end < start:
            raise ValueError("alignment unit times must be non-negative and ordered")
    return materialized


def _validate_cues(cues: Sequence[SourceCue]) -> tuple[SourceCue, ...]:
    materialized = tuple(cues)
    previous_start = -math.inf
    for cue in materialized:
        if not isinstance(cue, SourceCue):
            raise TypeError("cues must contain SourceCue values")
        if not isinstance(cue.cue_id, str) or not isinstance(cue.text, str):
            raise TypeError("source cue id and text must be strings")
        start = _finite_time(cue.start, "source cue start")
        end = _finite_time(cue.end, "source cue end")
        if start < 0 or end <= start:
            raise ValueError("source cue must have a positive duration")
        if start < previous_start:
            raise ValueError("source cues must be ordered by start time")
        if not normalized_match_text(cue.text):
            raise ValueError("source cue has no matchable voiced characters")
        previous_start = start
    return materialized


def map_units_to_cues(
    cues: Sequence[SourceCue],
    units: Sequence[AlignmentUnit],
    window_offset: float = 0,
    window_index: int | None = None,
) -> tuple[tuple[AlignmentUnit, ...], tuple[SourceCue, ...]]:
    """Map timed units onto source text in sequence, without text/time repair.

    Character spans refer to the concatenation of original cue strings, with
    no inserted separators. Unit times are relative to the supplied window;
    the offset is applied exactly once to returned units and cues.
    """

    source_cues = _validate_cues(cues)
    alignment_units = _validate_units(units)
    offset = _finite_time(window_offset, "window_offset")
    if offset < 0:
        raise ValueError("window_offset must be non-negative")
    if window_index is not None and (isinstance(window_index, bool) or not isinstance(window_index, int)):
        raise ValueError("window_index must be an integer or None")

    source_chars: list[tuple[str, int, int, int]] = []
    cue_base_offsets: list[int] = []
    global_offset = 0
    for cue_index, cue in enumerate(source_cues):
        cue_base_offsets.append(global_offset)
        source_chars.extend(
            (character, char_start, char_end, cue_index)
            for character, char_start, char_end in _mapped_characters(cue.text, global_offset)
        )
        global_offset += len(cue.text)

    source_text = "".join(character for character, _, _, _ in source_chars)
    consumed = 0
    mapped_units: list[AlignmentUnit] = []
    unit_indexes_by_cue: list[list[int]] = [[] for _ in source_cues]

    for unit in alignment_units:
        normalized = normalized_match_text(unit.text)
        if not normalized:
            if consumed < len(source_chars):
                position = source_chars[consumed][1]
                cue_id = source_cues[source_chars[consumed][3]].cue_id
            elif source_chars:
                position = source_chars[-1][2]
                cue_id = source_cues[source_chars[-1][3]].cue_id
            else:
                position = 0
                cue_id = None
            mapped_units.append(
                replace(
                    unit,
                    start=float(unit.start) + offset,
                    end=float(unit.end) + offset,
                    char_start=position,
                    char_end=position,
                    cue_id=cue_id,
                    window_index=window_index if window_index is not None else unit.window_index,
                )
            )
            continue

        next_end = consumed + len(normalized)
        if next_end > len(source_chars) or source_text[consumed:next_end] != normalized:
            expected = source_text[consumed : consumed + len(normalized)]
            raise ValueError(
                f"alignment text does not match source sequence at character {consumed}: "
                f"expected {expected!r}, got {normalized!r}"
            )
        matched = source_chars[consumed:next_end]
        cue_indexes = list(dict.fromkeys(character[3] for character in matched))
        if len(cue_indexes) != 1:
            raise ValueError(
                "an alignment unit crosses a source cue boundary and cannot be mapped unambiguously"
            )
        char_start = matched[0][1]
        char_end = matched[-1][2]
        cue_id = source_cues[cue_indexes[0]].cue_id
        mapped_index = len(mapped_units)
        for cue_index in cue_indexes:
            unit_indexes_by_cue[cue_index].append(mapped_index)
        mapped_units.append(
            replace(
                unit,
                start=float(unit.start) + offset,
                end=float(unit.end) + offset,
                char_start=char_start,
                char_end=char_end,
                cue_id=cue_id,
                window_index=window_index if window_index is not None else unit.window_index,
            )
        )
        consumed = next_end

    if consumed != len(source_chars):
        missing = source_text[consumed:]
        raise ValueError(f"alignment text is missing source characters: {missing!r}")
    if source_cues and not alignment_units:
        raise ValueError("alignment units are missing source characters")

    mapped_cues: list[SourceCue] = []
    for cue_index, cue in enumerate(source_cues):
        unit_indexes = unit_indexes_by_cue[cue_index]
        if not unit_indexes:
            raise ValueError(f"source cue {cue.cue_id!r} has no corresponding alignment unit")
        first = mapped_units[unit_indexes[0]]
        last = mapped_units[unit_indexes[-1]]
        start = first.start
        end = last.end
        if end <= start:
            raise ValueError(f"source cue {cue.cue_id!r} has no positive aligned duration")
        mapped_cues.append(replace(cue, start=start, end=end))

    return tuple(mapped_units), tuple(mapped_cues)


_SENTENCE_ENDINGS = frozenset(".!?。！？…‥")


def group_readable_cues(text: str, units: Sequence[AlignmentUnit], *, line_chars: int = 42,
                        max_chars: int = 84, pause_ms: int = 600) -> tuple[SourceCue, ...]:
    """ASR-only cue grouping; every cut uses an actual aligned unit boundary.

    Source TXT/SRT alignment retains its existing, separate cue contract. A
    single indivisible alignment unit can exceed the requested text limit;
    neither its text nor its time is divided proportionally.
    """
    voiced = [unit for unit in _validate_units(units) if normalized_match_text(unit.text)]
    if not voiced:
        return ()
    if any(unit.char_start is None or unit.char_end is None for unit in voiced):
        raise ValueError("readable cues require source-mapped alignment units")
    cues = []
    first = 0
    text_start = 0
    for index, unit in enumerate(voiced):
        last = index == len(voiced) - 1
        next_unit = None if last else voiced[index + 1]
        boundary = len(text) if last else next_unit.char_start
        gap = text[unit.char_start:boundary]
        sentence = any(character in _SENTENCE_ENDINGS for character in gap)
        pause = next_unit is not None and (next_unit.start - unit.end) * 1000 >= pause_ms
        overflow = next_unit is not None and next_unit.char_end - text_start > max_chars
        clause = len(text[text_start:boundary]) >= line_chars and any(character in ",;，；：:" for character in gap)
        if not (last or sentence or pause or overflow or clause):
            continue
        cue_text = text[text_start:boundary].strip()
        # A line break can only be inserted between the same aligned units.
        if len(cue_text) > line_chars:
            cuts = [voiced[position].char_start - text_start for position in range(first + 1, index + 1)]
            if cuts:
                cut = min(cuts, key=lambda value: (abs(value - line_chars), value))
                raw = text[text_start:boundary]
                cue_text = raw[:cut].strip() + "\n" + raw[cut:].strip()
        if unit.end <= voiced[first].start:
            raise ValueError("readable cue has no positive aligned duration")
        cues.append(SourceCue(str(len(cues) + 1), cue_text, voiced[first].start, unit.end))
        first = index + 1
        text_start = boundary
    return tuple(cues)


def _is_closing_punctuation(character: str) -> bool:
    category = unicodedata.category(character)
    return category in ("Pe", "Pf") or character in ('"', "'", "”", "’", "」", "』", "】", "》", "〉")


def group_punctuation(text: str, units: Sequence[AlignmentUnit]) -> tuple[SourceCue, ...]:
    """Build sentence cues from aligned units while preserving the input text."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    alignment_units = _validate_units(units)
    source_chars = _mapped_characters(text, 0)
    normalized_source = "".join(character for character, _, _ in source_chars)
    if not normalized_source:
        if alignment_units:
            raise ValueError("alignment units contain text but source text is empty")
        return ()

    spans: list[tuple[int, int, int, int]] = []
    consumed = 0
    for unit in alignment_units:
        normalized = normalized_match_text(unit.text)
        if not normalized:
            continue
        next_end = consumed + len(normalized)
        if next_end > len(source_chars) or normalized_source[consumed:next_end] != normalized:
            expected = normalized_source[consumed : consumed + len(normalized)]
            raise ValueError(
                f"alignment text does not match source sequence at character {consumed}: "
                f"expected {expected!r}, got {normalized!r}"
            )
        matched = source_chars[consumed:next_end]
        spans.append((matched[0][1], matched[-1][2], len(spans), len(spans)))
        consumed = next_end
    if consumed != len(source_chars):
        raise ValueError("alignment units are missing source characters")

    # Rebuild unit-to-source spans including punctuation-only units, which have
    # no voice characters but still retain their timing in the original result.
    unit_ranges: list[tuple[int, int, AlignmentUnit]] = []
    consumed = 0
    for unit in alignment_units:
        normalized = normalized_match_text(unit.text)
        if normalized:
            next_end = consumed + len(normalized)
            matched = source_chars[consumed:next_end]
            unit_ranges.append((matched[0][1], matched[-1][2], unit))
            consumed = next_end

    boundaries: list[int] = []
    index = 0
    while index < len(text):
        if text[index] in _SENTENCE_ENDINGS:
            end = index + 1
            while end < len(text) and (
                text[end] in _SENTENCE_ENDINGS or _is_closing_punctuation(text[end])
            ):
                end += 1
            while end < len(text) and text[end].isspace():
                end += 1
            boundaries.append(end)
            index = end
        else:
            index += 1

    segments: list[tuple[int, int]] = []
    segment_start = 0
    for boundary in boundaries:
        if boundary > segment_start:
            segments.append((segment_start, boundary))
            segment_start = boundary
    if segment_start < len(text):
        segments.append((segment_start, len(text)))
    if not segments:
        segments = [(0, len(text))]

    cues: list[SourceCue] = []
    for segment_index, (start_offset, end_offset) in enumerate(segments, start=1):
        corresponding = [
            unit
            for unit_start, unit_end, unit in unit_ranges
            if unit_start < end_offset and unit_end > start_offset
        ]
        if not corresponding:
            # A punctuation-only tail belongs to the preceding sentence.
            if cues:
                previous = cues[-1]
                cues[-1] = replace(previous, text=previous.text + text[start_offset:end_offset])
                continue
            raise ValueError("text segment has no corresponding alignment units")
        start = float(corresponding[0].start)
        end = float(corresponding[-1].end)
        if end <= start:
            raise ValueError("sentence cue has no positive aligned duration")
        cues.append(
            SourceCue(
                cue_id=str(segment_index),
                text=text[start_offset:end_offset],
                start=start,
                end=end,
            )
        )
    return tuple(cues)
