"""Normalize SRT files produced by online subtitle downloads."""

from __future__ import annotations

from dataclasses import dataclass

from subforge_app.srt_parser import TIMESTAMP_PATTERN, normalize_timestamp

@dataclass(frozen=True)
class _Cue:
    start: str
    end: str
    start_ms: int
    end_ms: int
    # Keep the physical rows until rolling-caption detection is complete.
    body_lines: tuple[str, ...]


@dataclass
class _OutputCue:
    start: str
    end: str
    text: str


def _timestamp_ms(value: str) -> tuple[str, int]:
    normalized = normalize_timestamp(value)
    hours, minutes, remainder = normalized.split(":", 2)
    seconds, millis = remainder.split(",", 1)
    if int(minutes) >= 60 or int(seconds) >= 60:
        raise ValueError("SRT contains an invalid timestamp.")
    total = (((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000) + int(millis)
    return normalized, total


def _parse_cues(text: str) -> list[_Cue]:
    normalized = text.removeprefix("\ufeff").replace("\\h", " ")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()

    headers: list[tuple[int, str, str, int, int]] = []
    header_lines: set[int] = set()
    for index in range(len(lines) - 1):
        identifier = lines[index].strip()
        timing = lines[index + 1].strip()
        if not identifier.isdigit() or "-->" not in timing:
            continue
        match = TIMESTAMP_PATTERN.fullmatch(timing)
        if match is None:
            raise ValueError("SRT contains an invalid timestamp.")
        start, start_ms = _timestamp_ms(match.group(1))
        end, end_ms = _timestamp_ms(match.group(2))
        if end_ms <= start_ms:
            raise ValueError("SRT contains an invalid time range.")
        headers.append((index, start, end, start_ms, end_ms))
        header_lines.add(index + 1)

    if not headers:
        raise ValueError("SRT contains no timed cues.")
    if any(
        TIMESTAMP_PATTERN.fullmatch(line.strip()) is not None
        for index, line in enumerate(lines)
        if index not in header_lines
    ):
        raise ValueError("SRT contains an invalid cue header.")

    if any(line.strip() for line in lines[: headers[0][0]]):
        raise ValueError("SRT contains text outside its timed cues.")

    cues: list[_Cue] = []
    for position, (header_index, start, end, start_ms, end_ms) in enumerate(headers):
        body_start = header_index + 2
        body_end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
        body = list(lines[body_start:body_end])
        # An empty physical row is the SRT block separator. Keep whitespace-only
        # rows: they may be an intentionally blank rolling-caption row.
        if body and body[-1] == "":
            body.pop()
        cues.append(_Cue(start, end, start_ms, end_ms, tuple(body)))
    return cues


def _clean_line(line: str) -> str:
    return line.strip()


def _clean_text(lines: tuple[str, ...]) -> str:
    cleaned = [_clean_line(line) for line in lines]
    return "\n".join(line for line in cleaned if line.strip())


def _rolling_outputs(cues: list[_Cue]) -> list[_OutputCue] | None:
    """Decode a file only when its complete cue and carry chain is explicit."""
    output: list[_OutputCue] = []
    latest_lower = ""
    previous_end_ms: int | None = None
    previous_cue_active = False
    saw_carry = False

    for cue in cues:
        if len(cue.body_lines) != 2:
            return None
        upper = _clean_line(cue.body_lines[0])
        lower = _clean_line(cue.body_lines[1])
        if not upper and not lower:
            latest_lower = ""
            previous_end_ms = None
            previous_cue_active = False
            continue

        adjacent = previous_cue_active and previous_end_ms == cue.start_ms
        if not adjacent:
            latest_lower = ""

        if upper:
            # The first all-text cue is ambiguous: its upper row could be
            # genuine subtitle text, so never infer a carry without evidence.
            if not latest_lower or upper != latest_lower or not adjacent:
                return None
            saw_carry = True

        if lower:
            output.append(_OutputCue(cue.start, cue.end, lower))
            latest_lower = lower
        elif upper:
            if not output or output[-1].text != upper:
                return None
            output[-1].end = cue.end

        previous_end_ms = cue.end_ms
        previous_cue_active = True

    return output if saw_carry else None


def _serialize(cues: list[_OutputCue]) -> str:
    if not cues:
        return ""
    blocks = []
    for index, cue in enumerate(cues, start=1):
        blocks.append(f"{index}\n{cue.start} --> {cue.end}\n{cue.text}")
    return "\n\n".join(blocks) + "\n\n"


def normalize_online_srt(text: str, *, youtube_automatic: bool = False) -> str:
    """Return a clean, continuously numbered SRT document.

    YouTube rolling captions are decoded only when every cue has the expected
    two-row shape and the entire carry chain is consistent. Ambiguous files
    retain every non-empty subtitle row through the ordinary cleanup path.
    """
    cues = _parse_cues(text)
    rolling = _rolling_outputs(cues) if youtube_automatic else None
    if rolling is not None:
        output = rolling
    else:
        output = []
        for cue in cues:
            cleaned = _clean_text(cue.body_lines)
            if cleaned:
                output.append(_OutputCue(cue.start, cue.end, cleaned))

    result = _serialize(output)
    if not result:
        raise ValueError("SRT contains no non-empty subtitle cues.")
    return result
