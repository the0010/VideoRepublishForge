"""Deterministic text, subtitle, table, and JSON speech result exporters."""

from __future__ import annotations

import csv
import io
import json
import math
from decimal import Decimal, ROUND_HALF_UP

from .contracts import AlignmentUnit, SourceCue, SpeechResult, thaw_json


SUPPORTED_FORMATS = ("txt", "json", "csv", "srt", "vtt", "lrc")


def _validate_cues(cues: tuple[SourceCue, ...]) -> None:
    for cue in cues:
        if not isinstance(cue, SourceCue):
            raise TypeError("cues must contain SourceCue values")
        if not isinstance(cue.text, str):
            raise TypeError("cue text must be a string")
        if isinstance(cue.start, bool) or isinstance(cue.end, bool):
            raise ValueError("cue times must be finite numbers")
        try:
            start = float(cue.start)
            end = float(cue.end)
        except (TypeError, ValueError) as error:
            raise ValueError("cue times must be finite numbers") from error
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            raise ValueError("timed cues must have finite, non-negative, positive-duration times")


def _milliseconds(value: float) -> int:
    return int((Decimal(str(value)) * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _timestamp(value_ms: int, decimal_mark: str) -> str:
    hours, remainder = divmod(value_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{decimal_mark}{milliseconds:03d}"


def _timed_cues(cues: tuple[SourceCue, ...]) -> tuple[tuple[SourceCue, int, int], ...]:
    _validate_cues(cues)
    timed: list[tuple[SourceCue, int, int]] = []
    for cue in cues:
        start_ms = _milliseconds(float(cue.start))
        end_ms = _milliseconds(float(cue.end))
        if end_ms <= start_ms:
            raise ValueError("cue duration collapses at millisecond precision")
        timed.append((cue, start_ms, end_ms))
    return tuple(timed)


def _unit_json(unit: AlignmentUnit) -> dict[str, object]:
    return {
        "text": unit.text,
        "start": unit.start,
        "end": unit.end,
        "char_start": unit.char_start,
        "char_end": unit.char_end,
        "cue_id": unit.cue_id,
        "window_index": unit.window_index,
    }


def _cue_json(cue: SourceCue) -> dict[str, object]:
    return {"cue_id": cue.cue_id, "text": cue.text, "start": cue.start, "end": cue.end}


def _render_srt(cues: tuple[SourceCue, ...]) -> str:
    parts: list[str] = []
    for index, (cue, start_ms, end_ms) in enumerate(_timed_cues(cues), start=1):
        cue_id = cue.cue_id if cue.cue_id else str(index)
        parts.append(
            f"{cue_id}\n{_timestamp(start_ms, ',')} --> {_timestamp(end_ms, ',')}\n{cue.text}"
        )
    return "\n\n".join(parts) + ("\n" if parts else "")


def _render_vtt(cues: tuple[SourceCue, ...]) -> str:
    parts: list[str] = ["WEBVTT"]
    for cue, start_ms, end_ms in _timed_cues(cues):
        cue_id = f"{cue.cue_id}\n" if cue.cue_id else ""
        parts.append(
            f"{cue_id}{_timestamp(start_ms, '.')} --> {_timestamp(end_ms, '.')}\n{cue.text}"
        )
    return "\n\n".join(parts) + "\n"


def _centiseconds(value: float) -> int:
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _render_lrc(cues: tuple[SourceCue, ...]) -> str:
    _validate_cues(cues)
    lines: list[str] = []
    for cue in cues:
        total_cs = _centiseconds(float(cue.start))
        minutes, centiseconds = divmod(total_cs, 6000)
        seconds, centiseconds = divmod(centiseconds, 100)
        lines.append(f"[{minutes:02d}:{seconds:02d}.{centiseconds:02d}]{cue.text}")
    return "\n".join(lines) + ("\n" if lines else "")


def _render_csv(cues: tuple[SourceCue, ...]) -> str:
    _validate_cues(cues)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("cue_id", "start", "end", "text"))
    for cue in cues:
        writer.writerow((cue.cue_id, repr(float(cue.start)), repr(float(cue.end)), cue.text))
    return output.getvalue()


def _render_units_csv(units: tuple[AlignmentUnit, ...]) -> str:
    """Export unrounded model units and their source mapping as CSV rows."""

    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        (
            "unit_index",
            "cue_id",
            "text",
            "start",
            "end",
            "char_start",
            "char_end",
            "window_index",
        )
    )
    for index, unit in enumerate(units, start=1):
        if not isinstance(unit, AlignmentUnit):
            raise TypeError("units must contain AlignmentUnit values")
        if (
            isinstance(unit.start, bool)
            or isinstance(unit.end, bool)
            or not math.isfinite(float(unit.start))
            or not math.isfinite(float(unit.end))
        ):
            raise ValueError("unit times must be finite numbers")
        writer.writerow(
            (
                index,
                unit.cue_id or "",
                unit.text,
                repr(float(unit.start)),
                repr(float(unit.end)),
                "" if unit.char_start is None else unit.char_start,
                "" if unit.char_end is None else unit.char_end,
                "" if unit.window_index is None else unit.window_index,
            )
        )
    return output.getvalue()


def render_result(result: SpeechResult, format: str) -> str:
    """Render a speech result in one of the supported output formats."""

    if not isinstance(result, SpeechResult):
        raise TypeError("result must be a SpeechResult")
    output_format = format.lower() if isinstance(format, str) else ""
    if output_format not in SUPPORTED_FORMATS:
        raise ValueError(f"unsupported speech output format: {format}")

    if output_format == "txt":
        return result.text
    if output_format == "json":
        document = {
            "schema_version": 1,
            "text": result.text,
            "language": result.language,
            "units": [_unit_json(unit) for unit in result.units],
            "cues": [_cue_json(cue) for cue in result.cues],
            "diagnostics": list(result.diagnostics),
            "provenance": thaw_json(result.provenance),
        }
        return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if output_format == "csv":
        return _render_units_csv(result.units) if result.units else _render_csv(result.cues)
    if output_format == "srt":
        return _render_srt(result.cues)
    if output_format == "vtt":
        return _render_vtt(result.cues)
    if output_format == "lrc":
        return _render_lrc(result.cues)
    raise AssertionError("unreachable output format")
