from __future__ import annotations

import re


_TRAILING_CLOSERS = frozenset("\"'”’」』》〉】〕）)]}")
_TERMINAL_PERIODS = frozenset(".。")
_CLOSING_TAG_RE = re.compile(r"</[A-Za-z][A-Za-z0-9:_-]*\s*>$")
_ANY_TAG_RE = re.compile(r"<[^<>]+>")
_SPACED_ELLIPSIS_RE = re.compile(r"[.。](?:\s+[.。])+$")


def remove_terminal_period(text: str) -> str:
    """Remove one sentence-final period while preserving layout and ellipses."""
    if not text:
        return text

    content_end = len(text)
    while content_end > 0 and text[content_end - 1].isspace():
        content_end -= 1
    if content_end == 0:
        return text

    period_index = content_end - 1
    if text[period_index] not in _TERMINAL_PERIODS:
        while period_index >= 0:
            if text[period_index].isspace():
                period_index -= 1
                continue
            if text[period_index] in _TRAILING_CLOSERS:
                period_index -= 1
                continue
            if text[period_index] == ">":
                match = _CLOSING_TAG_RE.search(text[: period_index + 1])
                if match:
                    period_index = match.start() - 1
                    continue
            break
        if period_index < 0 or text[period_index] not in _TERMINAL_PERIODS:
            return text

    # Treat repeated full stops as an ellipsis-like expression.
    if period_index > 0 and text[period_index - 1] in _TERMINAL_PERIODS:
        return text
    if _SPACED_ELLIPSIS_RE.search(text[: period_index + 1]):
        return text

    prefix_without_tags = _ANY_TAG_RE.sub("", text[:period_index])
    meaningful_prefix = any(
        not char.isspace() and char not in _TRAILING_CLOSERS
        for char in prefix_without_tags
    )
    if not meaningful_prefix:
        return text

    return text[:period_index] + text[period_index + 1 :]
