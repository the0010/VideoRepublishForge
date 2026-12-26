"""Bounded PCM boundary search. Every sample belongs to exactly one window."""

from __future__ import annotations

from array import array
from collections.abc import Callable, Sequence
import sys
import wave

from .contracts import AudioWindow, SpeechCancelled, SpeechError


def check_cancelled(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise SpeechCancelled()


def quiet_boundary(path, lower: int, upper: int, preferred: int, sample_rate: int) -> int:
    """Search at most four seconds, using 20 ms mean-square PCM bins.

    Silence ties choose the bin nearest the requested cut. No sample is removed,
    and only a bounded PCM slice is read, including for multi-hour recordings.
    """
    lower = max(lower, preferred - 2 * sample_rate)
    upper = min(upper, preferred + 2 * sample_rate)
    if lower >= upper:
        return preferred
    with wave.open(str(path), "rb") as source:
        if source.getframerate() != sample_rate or source.getnchannels() != 1 or source.getsampwidth() != 2:
            raise ValueError("boundary search requires mono PCM16 at the window sample rate")
        source.setpos(lower)
        samples = array("h", source.readframes(upper - lower))
    if len(samples) != upper - lower:
        raise SpeechError("audio_read_failed", "A boundary-search window is missing PCM samples.")
    if sys.byteorder != "little":
        samples.byteswap()
    step = max(1, sample_rate // 50)
    choices = []
    for index in range(0, len(samples), step):
        block = samples[index:index + step]
        center = lower + index + len(block) // 2
        energy = sum(value * value for value in block) / len(block)
        choices.append((energy, abs(center - preferred), center))
    return min(choices)[2] if choices else preferred


def validate_cover(windows: Sequence[AudioWindow], total_samples: int, sample_rate: int = 16000) -> None:
    cursor = 0
    for window in windows:
        if (type(window.start_sample) is not int or type(window.end_sample) is not int
                or window.sample_rate != sample_rate or window.start_sample != cursor
                or window.end_sample <= cursor or window.end_sample > total_samples):
            raise ValueError("audio windows do not cover the samples exactly once")
        cursor = window.end_sample
    if cursor != total_samples:
        raise ValueError("audio windows leave uncovered samples")


def plan_asr_windows(path, total_samples: int, *, target_seconds: int = 20,
                     max_seconds: int = 30, sample_rate: int = 16000,
                     cancelled: Callable[[], bool] = lambda: False) -> tuple[AudioWindow, ...]:
    if (type(total_samples) is not int or total_samples < 0 or type(sample_rate) is not int
            or sample_rate <= 0 or not 1 <= target_seconds <= max_seconds <= 30):
        raise ValueError("invalid ASR window policy")
    result = []
    start = 0
    while start < total_samples:
        check_cancelled(cancelled)
        remaining = total_samples - start
        if remaining <= target_seconds * sample_rate:
            end = total_samples
        else:
            preferred = start + target_seconds * sample_rate
            end = quiet_boundary(path, start + sample_rate,
                                 min(total_samples - sample_rate, start + max_seconds * sample_rate),
                                 preferred, sample_rate)
            end = min(start + max_seconds * sample_rate, max(start + 1, end))
        result.append(AudioWindow(len(result), start, end, sample_rate))
        start = end
    validate_cover(result, total_samples, sample_rate)
    return tuple(result)


def subdivide_window(path, window: AudioWindow, *, min_seconds: int = 1) -> tuple[AudioWindow, AudioWindow] | None:
    minimum = min_seconds * window.sample_rate
    if window.end_sample - window.start_sample < 2 * minimum:
        return None
    center = (window.start_sample + window.end_sample) // 2
    cut = quiet_boundary(path, window.start_sample + minimum,
                         window.end_sample - minimum, center, window.sample_rate)
    cut = max(window.start_sample + minimum, min(window.end_sample - minimum, cut))
    return (AudioWindow(window.index, window.start_sample, cut, window.sample_rate),
            AudioWindow(window.index, cut, window.end_sample, window.sample_rate))
