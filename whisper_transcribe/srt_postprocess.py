from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from pathlib import Path

from subforge_app.text_postprocess import remove_terminal_period

from . import errors
from .timestamp_repair import TIMESTAMP_LINE_RE


@dataclass(frozen=True)
class SrtPostprocessResult:
    total_entries: int
    modified_entries: int


@dataclass(frozen=True)
class PunctuationFilterResult:
    total_entries: int
    deleted_entries: int


def _write_lines(source: Path, lines: list[str], has_bom: bool) -> None:
    output = "".join(lines).encode("utf-8")
    if has_bom:
        output = b"\xef\xbb\xbf" + output
    temp_path = source.with_name(source.name + ".tmp_postprocess")
    try:
        temp_path.write_bytes(output)
        temp_path.replace(source)
    except OSError as exc:
        errors.raise_if_windows_path_too_long(exc, errors.TranscribeFailed)
        raise
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _is_punctuation_only(text: str) -> bool:
    characters = [char for char in text if not char.isspace()]
    return bool(characters) and all(
        unicodedata.category(char).startswith("P") for char in characters
    )


def remove_punctuation_only_cues(path: str | Path) -> PunctuationFilterResult:
    """Delete single-line punctuation-only cues and renumber remaining cues."""
    source = Path(path)
    data = source.read_bytes()
    has_bom = data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig" if has_bom else "utf-8")
    lines = text.splitlines(keepends=True)

    entries: list[tuple[int, int, int, bool]] = []
    block_start = 0
    while block_start < len(lines):
        if not lines[block_start].strip():
            block_start += 1
            continue

        block_end = block_start
        while block_end < len(lines) and lines[block_end].strip():
            block_end += 1
        full_end = block_end
        while full_end < len(lines) and not lines[full_end].strip():
            full_end += 1

        timestamp_index = next(
            (
                index
                for index in range(block_start, block_end)
                if TIMESTAMP_LINE_RE.match(lines[index].rstrip("\r\n"))
            ),
            None,
        )
        if (
            timestamp_index is not None
            and timestamp_index > block_start
            and lines[timestamp_index - 1].strip().isdigit()
        ):
            text_lines = lines[timestamp_index + 1 : block_end]
            should_delete = (
                len(text_lines) == 1
                and _is_punctuation_only(text_lines[0].rstrip("\r\n"))
            )
            entries.append(
                (block_start, full_end, timestamp_index - 1, should_delete)
            )
        block_start = full_end

    deleted_entries = sum(entry[3] for entry in entries)
    if deleted_entries:
        deleted_ranges = {(start, end) for start, end, _id, delete in entries if delete}
        next_id = 1
        for _start, _end, id_index, delete in entries:
            if delete:
                continue
            original = lines[id_index]
            body = original.rstrip("\r\n")
            line_end = original[len(body) :]
            lines[id_index] = str(next_id) + line_end
            next_id += 1

        output_lines: list[str] = []
        cursor = 0
        for start, end in sorted(deleted_ranges):
            output_lines.extend(lines[cursor:start])
            cursor = end
        output_lines.extend(lines[cursor:])
        _write_lines(source, output_lines, has_bom)

    return PunctuationFilterResult(len(entries), deleted_entries)


def remove_srt_terminal_periods(path: str | Path) -> SrtPostprocessResult:
    """Remove terminal periods from SRT cue text without normalizing the file."""
    source = Path(path)
    data = source.read_bytes()
    has_bom = data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig" if has_bom else "utf-8")
    lines = text.splitlines(keepends=True)

    total_entries = 0
    modified_entries = 0
    for timestamp_index, line in enumerate(lines):
        if not TIMESTAMP_LINE_RE.match(line.rstrip("\r\n")):
            continue
        total_entries += 1

        last_text_index: int | None = None
        for text_index in range(timestamp_index + 1, len(lines)):
            line_body = lines[text_index].rstrip("\r\n")
            if not line_body.strip():
                break
            last_text_index = text_index

        if last_text_index is None:
            continue

        original_line = lines[last_text_index]
        line_body = original_line.rstrip("\r\n")
        line_end = original_line[len(line_body) :]
        processed = remove_terminal_period(line_body)
        if processed == line_body:
            continue
        lines[last_text_index] = processed + line_end
        modified_entries += 1

    if modified_entries:
        _write_lines(source, lines, has_bom)

    return SrtPostprocessResult(total_entries, modified_entries)
