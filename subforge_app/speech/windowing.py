"""Audio window planning that never pads or splits source cues."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Callable, Sequence

from .contracts import AudioWindow, SourceCue
from .text_mapping import normalized_match_text


SAMPLE_RATE = 16000


def _seconds_to_sample_float(seconds: float) -> float | int:
    scaled = seconds * SAMPLE_RATE
    nearest = round(scaled)
    if abs(scaled - nearest) <= 4 * math.ulp(scaled):
        return nearest
    return scaled


def _sample_boundaries(start_seconds: float, end_seconds: float) -> tuple[int, int]:
    return (
        math.floor(_seconds_to_sample_float(start_seconds)),
        math.ceil(_seconds_to_sample_float(end_seconds)),
    )


def _finite_positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return number


def _cue_text_has_voice(text: str) -> bool:
    normalized = normalized_match_text(text)
    return any(unicodedata.category(character)[0] in ("L", "N") for character in normalized)


def _validate_cues(cues: Sequence[SourceCue], duration: float) -> tuple[SourceCue, ...]:
    materialized = tuple(cues)
    previous_start = -math.inf
    for cue in materialized:
        if not isinstance(cue, SourceCue):
            raise TypeError("cues must contain SourceCue values")
        if not isinstance(cue.text, str) or not cue.text:
            raise ValueError("source cue text must not be empty")
        if isinstance(cue.start, bool) or isinstance(cue.end, bool):
            raise ValueError("source cue times must be finite numbers")
        try:
            start = float(cue.start)
            end = float(cue.end)
        except (TypeError, ValueError) as error:
            raise ValueError("source cue times must be finite numbers") from error
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("source cue times must be finite numbers")
        if start < 0 or end <= start or end > duration:
            raise ValueError("source cue times must be positive and within the audio duration")
        if start < previous_start:
            raise ValueError("source cues must be ordered by start time")
        if not _cue_text_has_voice(cue.text):
            raise ValueError("source cue must contain voiced text")
        previous_start = start
    return materialized


def _token_count(text: str, token_counter: Callable[[str], int], max_tokens: int) -> int:
    count = token_counter(text)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("token_counter must return a non-negative integer")
    if count > max_tokens:
        raise ValueError("a source cue exceeds the token limit and cannot be split")
    return count


def plan_cue_windows(
    cues: Sequence[SourceCue],
    duration: float,
    max_seconds: float,
    token_counter: Callable[[str], int] | None = None,
    max_tokens: int | None = None,
) -> tuple[AudioWindow, ...]:
    """Group whole source cues by elapsed span and optional combined token cap."""

    audio_duration = _finite_positive(duration, "duration")
    window_limit = _finite_positive(max_seconds, "max_seconds")
    window_limit_samples = math.floor(_seconds_to_sample_float(window_limit))
    if window_limit_samples < 1:
        raise ValueError("max_seconds is shorter than one sample")
    if max_tokens is not None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
            raise ValueError("max_tokens must be a positive integer")
        if token_counter is None:
            raise ValueError("token_counter is required when max_tokens is set")

    source_cues = _validate_cues(cues, audio_duration)
    if not source_cues:
        return ()

    groups: list[tuple[SourceCue, ...]] = []
    current: list[SourceCue] = []

    def current_text(items: Sequence[SourceCue]) -> str:
        return "\n".join(cue.text for cue in items)

    def fits(candidate: Sequence[SourceCue]) -> bool:
        start = float(candidate[0].start)
        end = max(float(cue.end) for cue in candidate)
        start_sample, end_sample = _sample_boundaries(start, end)
        if end_sample - start_sample > window_limit_samples:
            return False
        if max_tokens is not None and token_counter is not None:
            count = token_counter(current_text(candidate))
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("token_counter must return a non-negative integer")
            return count <= max_tokens
        return True

    for cue in source_cues:
        single = (cue,)
        if not fits(single):
            span = float(cue.end) - float(cue.start)
            if span > window_limit:
                raise ValueError("a source cue exceeds the window duration and cannot be split")
            if max_tokens is not None and token_counter is not None:
                _token_count(cue.text, token_counter, max_tokens)
            raise ValueError("a source cue cannot fit within the requested window limits")

        candidate = (*current, cue)
        if current and not fits(candidate):
            groups.append(tuple(current))
            current = [cue]
        else:
            current.append(cue)
    if current:
        groups.append(tuple(current))

    windows: list[AudioWindow] = []
    for index, group in enumerate(groups):
        start_sample, end_sample = _sample_boundaries(
            float(group[0].start), max(float(cue.end) for cue in group)
        )
        windows.append(
            AudioWindow(
                index=index,
                start_sample=start_sample,
                end_sample=end_sample,
                sample_rate=SAMPLE_RATE,
                cues=group,
            )
        )
    return tuple(windows)


def fixed_windows(
    total_samples: int,
    max_seconds: float = 30,
    sample_rate: int = SAMPLE_RATE,
) -> tuple[AudioWindow, ...]:
    """Split a sample count into adjacent fixed-size windows without padding."""

    if isinstance(total_samples, bool) or not isinstance(total_samples, int) or total_samples < 0:
        raise ValueError("total_samples must be a non-negative integer")
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
        raise ValueError("sample_rate must be a positive integer")
    seconds = _finite_positive(max_seconds, "max_seconds")
    window_samples = math.floor(seconds * sample_rate)
    if window_samples <= 0:
        raise ValueError("max_seconds is shorter than one sample")
    result: list[AudioWindow] = []
    start = 0
    index = 0
    while start < total_samples:
        end = min(total_samples, start + window_samples)
        result.append(
            AudioWindow(
                index=index,
                start_sample=start,
                end_sample=end,
                sample_rate=sample_rate,
                cues=(),
            )
        )
        start = end
        index += 1
    return tuple(result)
