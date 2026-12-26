from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, errors

log = logging.getLogger("whisper_transcribe")

TIMESTAMP = r"\d{2}:\d{2}:\d{2},\d{3}"
TIMESTAMP_LINE_RE = re.compile(
    rf"^(?P<prefix>\s*)(?P<start>{TIMESTAMP})(?P<sep>\s*-->\s*)"
    rf"(?P<end>{TIMESTAMP})(?P<suffix>.*)$"
)

ELLIPSES = ("...", "……", "…")
PUNCTUATION_MS = {
    ",": 200,
    "，": 200,
    "、": 100,
    ";": 300,
    "；": 300,
    ":": 300,
    "：": 300,
    ".": 500,
    "。": 500,
    "?": 550,
    "？": 550,
    "!": 500,
    "！": 500,
}


@dataclass(frozen=True)
class TimestampRepairSettings:
    enabled: bool = True
    min_duration_ms: int = 800
    max_duration_ratio: float = 2.0


@dataclass(frozen=True)
class TimestampRepairResult:
    total_entries: int
    repaired_entries: int


def load_settings(raw: dict[str, Any] | None) -> TimestampRepairSettings:
    defaults = config.DEFAULT_TIMESTAMP_REPAIR
    raw = raw or {}

    enabled = raw.get("enabled", defaults["enabled"])
    if not isinstance(enabled, bool):
        log.warning("timestamp_repair.enabled 非法，回退默认值: %r", enabled)
        enabled = defaults["enabled"]

    min_duration_ms = raw.get("min_duration_ms", defaults["min_duration_ms"])
    try:
        min_duration_ms = int(min_duration_ms)
    except (TypeError, ValueError):
        log.warning("timestamp_repair.min_duration_ms 非法，回退默认值: %r", min_duration_ms)
        min_duration_ms = defaults["min_duration_ms"]
    if min_duration_ms <= 0:
        log.warning("timestamp_repair.min_duration_ms 非法，回退默认值: %r", min_duration_ms)
        min_duration_ms = defaults["min_duration_ms"]

    max_duration_ratio = raw.get("max_duration_ratio", defaults["max_duration_ratio"])
    try:
        max_duration_ratio = float(max_duration_ratio)
    except (TypeError, ValueError):
        log.warning("timestamp_repair.max_duration_ratio 非法，回退默认值: %r", max_duration_ratio)
        max_duration_ratio = defaults["max_duration_ratio"]
    if max_duration_ratio < 1:
        log.warning("timestamp_repair.max_duration_ratio 非法，回退默认值: %r", max_duration_ratio)
        max_duration_ratio = defaults["max_duration_ratio"]

    return TimestampRepairSettings(
        enabled=enabled,
        min_duration_ms=min_duration_ms,
        max_duration_ratio=max_duration_ratio,
    )


def estimate_text_duration_ms(text: str, min_duration_ms: int = 800) -> int:
    total = 0
    i = 0
    while i < len(text):
        matched_ellipsis = False
        for ellipsis in ELLIPSES:
            if text.startswith(ellipsis, i):
                total += 800
                i += len(ellipsis)
                matched_ellipsis = True
                break
        if matched_ellipsis:
            continue

        char = text[i]
        if char.isalpha() or char.isdigit():
            total += 90
        elif char.isspace():
            pass
        else:
            total += PUNCTUATION_MS.get(char, 0)
        i += 1
    return max(total, min_duration_ms)


def timestamp_to_ms(value: str) -> int:
    hours = int(value[0:2])
    minutes = int(value[3:5])
    seconds = int(value[6:8])
    millis = int(value[9:12])
    return (((hours * 60) + minutes) * 60 + seconds) * 1000 + millis


def ms_to_timestamp(value: int) -> str:
    value = max(0, value)
    millis = value % 1000
    total_seconds = value // 1000
    seconds = total_seconds % 60
    total_minutes = total_seconds // 60
    minutes = total_minutes % 60
    hours = total_minutes // 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def repair_srt_timestamps(
    path: str | Path,
    raw_settings: dict[str, Any] | TimestampRepairSettings | None = None,
) -> TimestampRepairResult:
    settings = (
        raw_settings
        if isinstance(raw_settings, TimestampRepairSettings)
        else load_settings(raw_settings)
    )
    if not settings.enabled:
        return TimestampRepairResult(total_entries=0, repaired_entries=0)

    p = Path(path)
    data = p.read_bytes()
    has_bom = data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig" if has_bom else "utf-8")
    lines = text.splitlines(keepends=True)

    total_entries = 0
    repaired_entries = 0
    previous_end_ms: int | None = None

    for index, line in enumerate(lines):
        line_body = line.rstrip("\r\n")
        line_end = line[len(line_body):]
        match = TIMESTAMP_LINE_RE.match(line_body)
        if not match:
            continue

        total_entries += 1
        start_text = match.group("start")
        end_text = match.group("end")
        start_ms = timestamp_to_ms(start_text)
        end_ms = timestamp_to_ms(end_text)
        actual_duration_ms = end_ms - start_ms
        subtitle_id = _read_subtitle_id(lines, index)

        if actual_duration_ms <= 0:
            previous_end_ms = end_ms
            continue

        subtitle_text = _read_subtitle_text(lines, index + 1)
        estimated_ms = estimate_text_duration_ms(
            subtitle_text,
            settings.min_duration_ms,
        )
        if actual_duration_ms < estimated_ms * settings.max_duration_ratio:
            previous_end_ms = end_ms
            continue

        new_start_ms = end_ms - estimated_ms
        if previous_end_ms is not None and new_start_ms <= previous_end_ms:
            new_start_ms = previous_end_ms + 1
        if new_start_ms >= end_ms:
            previous_end_ms = end_ms
            continue

        new_start_text = ms_to_timestamp(new_start_ms)
        lines[index] = (
            f"{match.group('prefix')}{new_start_text}{match.group('sep')}"
            f"{end_text}{match.group('suffix')}{line_end}"
        )
        repaired_entries += 1
        log.info(
            "修复异常字幕时间戳: id=%s start=%s end=%s new_start=%s "
            "actual_ms=%s estimated_ms=%s",
            subtitle_id,
            start_text,
            end_text,
            new_start_text,
            actual_duration_ms,
            estimated_ms,
        )
        previous_end_ms = end_ms

    if repaired_entries:
        output = "".join(lines)
        encoded = output.encode("utf-8")
        if has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
        temp_path = p.with_name(p.name + ".tmp_repair")
        try:
            temp_path.write_bytes(encoded)
            temp_path.replace(p)
        except OSError as exc:
            log.error("SRT 时间戳修复文件写入失败: %s", exc)
            errors.raise_if_windows_path_too_long(exc, errors.TranscribeFailed)
            raise
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    log.info("SRT 时间戳修复完成: total=%s repaired=%s", total_entries, repaired_entries)
    return TimestampRepairResult(total_entries=total_entries, repaired_entries=repaired_entries)


def _read_subtitle_id(lines: list[str], timestamp_line_index: int) -> int | str:
    if timestamp_line_index <= 0:
        return "?"
    previous_line = lines[timestamp_line_index - 1].strip()
    if previous_line.isdigit():
        return int(previous_line)
    return "?"


def _read_subtitle_text(lines: list[str], start_index: int) -> str:
    text_lines: list[str] = []
    for line in lines[start_index:]:
        if not line.strip():
            break
        text_lines.append(line.rstrip("\r\n"))
    return "\n".join(text_lines)
