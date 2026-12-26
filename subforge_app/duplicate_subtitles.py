"""Utilities for finding consecutive runs of identical subtitle text."""

from __future__ import annotations

from collections.abc import Sequence


def consecutive_duplicate_spans(
    texts: Sequence[str | None], threshold: int
) -> list[tuple[int, int]]:
    """Return ``[start, end)`` spans whose exact nonempty text runs exceed a limit.

    ``threshold`` is the allowed run length. A threshold of ten therefore
    reports the eleventh identical cue. Empty and missing cues break a run, and
    text is compared byte-for-byte after the caller's decoding: whitespace,
    case, and punctuation are all significant.
    """
    try:
        allowed = max(1, int(threshold))
    except (TypeError, ValueError, OverflowError):
        allowed = 10

    spans: list[tuple[int, int]] = []
    start = 0
    previous: str | None = None

    def finish(end: int) -> None:
        if previous is not None and end - start > allowed:
            spans.append((start, end))

    for index, text in enumerate(texts):
        if not isinstance(text, str) or text == "":
            finish(index)
            start = index + 1
            previous = None
            continue
        if previous is None:
            start = index
            previous = text
            continue
        if text != previous:
            finish(index)
            start = index
            previous = text

    finish(len(texts))
    return spans


def format_ordinal_spans(spans: Sequence[tuple[int, int]]) -> str:
    """Format zero-based ``[start, end)`` spans as one-based file cue ranges."""
    return "、".join(f"第{start + 1}–{end}条" for start, end in spans)


def format_id_ranges(ids: Sequence[int]) -> str:
    """Compress adjacent numeric subtitle IDs while preserving file order."""
    if not ids:
        return ""
    ranges: list[str] = []
    start = previous = int(ids[0])
    for raw_id in ids[1:]:
        sub_id = int(raw_id)
        if sub_id == previous + 1:
            previous = sub_id
            continue
        ranges.append(
            str(start) if start == previous else f"{start}–{previous}"
        )
        start = previous = sub_id
    ranges.append(str(start) if start == previous else f"{start}–{previous}")
    return "、".join(ranges)
