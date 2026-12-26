"""Strict SRT input parsing and atomic publication of speech results."""

from __future__ import annotations

import math
import os
import json
import re
import time
import uuid
from pathlib import Path
from typing import Callable

from .contracts import (
    SourceCue,
    SpeechCancelled,
    SpeechError,
    SpeechJobRequest,
    SpeechResult,
)
from .exporters import render_result
from whisper_transcribe.temp_cleanup import pid_is_alive as _pid_is_alive


_TIMESTAMP = re.compile(
    r"(?P<hours>\d{2,}):(?P<minutes>[0-5]\d):(?P<seconds>[0-5]\d),(?P<millis>\d{3})"
)
_TIMESTAMP_PATTERN = r"\d{2,}:[0-5]\d:[0-5]\d,\d{3}"
_TIMING_LINE = re.compile(
    rf"^({_TIMESTAMP_PATTERN}) --> ({_TIMESTAMP_PATTERN})$"
)
_BLOCK_SEPARATOR = re.compile(r"\n[ \t]*\n")
_FORMATS = frozenset({"txt", "json", "csv", "srt", "vtt", "lrc"})


def _parse_timestamp(value: str) -> float:
    match = _TIMESTAMP.fullmatch(value)
    if match is None:
        raise ValueError("SRT timestamp must use HH:MM:SS,mmm format")
    groups = match.groupdict()
    hours = int(groups["hours"])
    minutes = int(groups["minutes"])
    seconds = int(groups["seconds"])
    millis = int(groups["millis"])
    return hours * 3600 + minutes * 60 + seconds + millis / 1000


def parse_srt(text: str) -> tuple[SourceCue, ...]:
    """Parse SRT cues without sorting or changing their IDs and text lines."""

    if not isinstance(text, str):
        raise TypeError("SRT input must be text")
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[SourceCue] = []
    for block in _BLOCK_SEPARATOR.split(normalized):
        if not block:
            continue
        lines = block.splitlines()
        if len(lines) < 2:
            raise ValueError("SRT cue is missing a timing line or text")
        if _TIMING_LINE.fullmatch(lines[0]):
            cue_id = str(len(cues) + 1)
            timing_line_index = 0
        else:
            cue_id = lines[0]
            timing_line_index = 1
            if not cue_id:
                raise ValueError("SRT cue ID must not be empty")
        if timing_line_index >= len(lines) - 1:
            raise ValueError("SRT cue is missing text")
        timing = lines[timing_line_index]
        timing_match = _TIMING_LINE.fullmatch(timing)
        if timing_match is None:
            raise ValueError("SRT timing line is malformed")
        left, right = timing.split(" --> ", 1)
        start = _parse_timestamp(left)
        end = _parse_timestamp(right)
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            raise ValueError("SRT cue must have a positive duration")
        cue_text = "\n".join(lines[timing_line_index + 1 :])
        if not cue_text:
            raise ValueError("SRT cue is missing text")
        cues.append(SourceCue(cue_id=cue_id, text=cue_text, start=start, end=end))
    return tuple(cues)


def read_source_cues(request: SpeechJobRequest) -> tuple[SourceCue, ...]:
    """Read only explicitly selected cue data or an explicitly selected SRT."""

    if request.source_cues:
        return tuple(request.source_cues)
    if not request.text_path:
        return ()
    path = Path(request.text_path)
    if path.suffix.casefold() != ".srt":
        return ()
    try:
        source_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise SpeechError("text_input_failed", "The selected SRT text file could not be read.") from error
    return parse_srt(source_text)


def _output_suffix(request: SpeechJobRequest) -> str:
    if request.task_type == "align" and request.aligner == "qwen3_forced_aligner":
        return "qwen3-aligned"
    if request.engine == "qwen3_asr":
        return request.model_id
    return "speech-result"


def output_path_for(request: SpeechJobRequest) -> Path:
    if request.output_format.casefold() not in _FORMATS:
        raise SpeechError("unsupported_format", "The selected speech output format is unsupported.")
    media = Path(request.media_path)
    directory = Path(request.output_directory) if request.output_directory else media.parent
    return directory / f"{media.stem}.{_output_suffix(request)}.{request.output_format.casefold()}"


def _same_file_path(first: str | Path, second: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(first).resolve(strict=False))) == os.path.normcase(
            str(Path(second).resolve(strict=False))
        )
    except (OSError, RuntimeError):
        return os.path.normcase(os.path.abspath(str(first))) == os.path.normcase(
            os.path.abspath(str(second))
        )


def _reclaim_stale_lock(lock_path: Path) -> bool:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = int(payload["pid"])
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False
    try:
        age = max(0.0, time.time() - lock_path.stat().st_mtime)
    except OSError:
        return False
    if _pid_is_alive(pid) and age < 7 * 24 * 60 * 60:
        return False
    try:
        lock_path.unlink()
        return True
    except OSError:
        return False


def _reserve_output(candidate: Path, job_id: str) -> tuple[Path, Path]:
    base = candidate.with_suffix("")
    extension = candidate.suffix
    index = 1
    while True:
        target = candidate if index == 1 else base.parent / f"{base.name}_{index}{extension}"
        lock_path = target.with_name(target.name + ".whisper.lock")
        if target.exists():
            if lock_path.exists():
                _reclaim_stale_lock(lock_path)
            index += 1
            continue
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _reclaim_stale_lock(lock_path):
                continue
            index += 1
            continue
        try:
            payload = json.dumps(
                {"pid": os.getpid(), "job_id": job_id},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            os.write(descriptor, payload)
        except OSError:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        finally:
            os.close(descriptor)
        return target, lock_path


def _change_owned_file_manifest(
    manifest_path: str | Path | None,
    request: SpeechJobRequest,
    file_path: Path,
    *,
    add: bool,
) -> None:
    if manifest_path is None:
        return
    manifest = Path(manifest_path)
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SpeechError("scratch_manifest_invalid", "The speech task ownership record is invalid.") from error
    if (
        not isinstance(payload, dict)
        or payload.get("job_id") != request.job_id
        or payload.get("token") != request.job_id
        or payload.get("pid") != os.getpid()
        or not isinstance(payload.get("process_start_time"), (int, float))
        or not isinstance(payload.get("owned_files"), list)
    ):
        raise SpeechError("scratch_manifest_invalid", "The speech task ownership record is invalid.")
    owned = [
        str(Path(item).resolve(strict=False))
        for item in payload["owned_files"]
        if isinstance(item, str)
    ]
    path_value = str(file_path.resolve(strict=False))
    if add and path_value not in owned:
        owned.append(path_value)
    elif not add:
        owned = [item for item in owned if item != path_value]
    payload["owned_files"] = owned
    manifest.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def validate_output_capability(request: SpeechJobRequest, result: SpeechResult) -> str:
    output_format = request.output_format.casefold()
    if request.engine == "qwen3_asr" and request.aligner == "none":
        if output_format not in {"txt", "json"}:
            raise SpeechError(
                "time_format_requires_alignment",
                "Qwen text-only output supports TXT or JSON until an aligner is selected.",
            )
    if output_format in {"srt", "vtt", "lrc"} and not result.cues:
        raise SpeechError(
            "timed_output_unavailable",
            "The selected output format requires valid aligned cue times.",
        )
    if output_format in {"srt", "vtt", "lrc", "csv"}:
        for cue in result.cues:
            try:
                start, end = float(cue.start), float(cue.end)
                valid = (
                    not isinstance(cue.start, bool)
                    and not isinstance(cue.end, bool)
                    and math.isfinite(start)
                    and math.isfinite(end)
                    and start >= 0
                    and end > start
                )
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                raise SpeechError(
                    "timed_result_invalid",
                    "The aligned cue times fall outside the supported media timeline.",
                )
        for unit in result.units:
            try:
                start, end = float(unit.start), float(unit.end)
                valid = (
                    not isinstance(unit.start, bool)
                    and not isinstance(unit.end, bool)
                    and math.isfinite(start)
                    and math.isfinite(end)
                    and start >= 0
                    and end >= start
                )
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                raise SpeechError(
                    "timed_result_invalid",
                    "The aligned unit times fall outside the supported media timeline.",
                )
    try:
        return render_result(result, output_format)
    except (TypeError, ValueError, OverflowError) as error:
        raise SpeechError("invalid_result", "The speech result could not be validated for export.") from error


def publish_result(
    request: SpeechJobRequest,
    result: SpeechResult,
    *,
    cancelled: Callable[[], bool] | None = None,
    owner_manifest: str | Path | None = None,
) -> Path:
    """Validate, reserve, and atomically publish one result on its target volume."""

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise SpeechCancelled()

    check_cancelled()
    content = validate_output_capability(request, result)
    candidate = output_path_for(request)
    if request.text_path and _same_file_path(candidate, request.text_path):
        raise SpeechError("source_output_conflict", "The aligned output cannot replace its source text.")
    check_cancelled()
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise SpeechError("output_unavailable", "The selected output directory is unavailable.") from error

    try:
        target, lock_path = _reserve_output(candidate, request.job_id)
    except OSError as error:
        raise SpeechError("output_unavailable", "The output file could not be reserved.") from error
    temporary: Path | None = None
    temporary_created = False
    manifest_recorded = False
    try:
        check_cancelled()
        if request.text_path and _same_file_path(target, request.text_path):
            raise SpeechError(
                "source_output_conflict", "The aligned output cannot replace its source text."
            )
        if target.exists():
            raise SpeechError("output_conflict", "The reserved speech output path is already occupied.")
        task_token = uuid.uuid5(uuid.NAMESPACE_URL, request.job_id).hex
        temporary = target.parent / f"subforge-whisper-{task_token}.tmp_whisper"
        _change_owned_file_manifest(owner_manifest, request, temporary, add=True)
        manifest_recorded = owner_manifest is not None
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        temporary_created = True
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        check_cancelled()
        if target.exists():
            raise SpeechError("output_conflict", "The reserved speech output path is already occupied.")
        os.replace(temporary, target)
        temporary_created = False
        if manifest_recorded:
            try:
                _change_owned_file_manifest(owner_manifest, request, temporary, add=False)
            except (OSError, SpeechError):
                pass
            manifest_recorded = False
        temporary = None
        return target
    except OSError as error:
        raise SpeechError("output_publish_failed", "The speech result could not be published.") from error
    finally:
        if temporary is not None and temporary_created:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        if temporary is not None and manifest_recorded:
            try:
                _change_owned_file_manifest(owner_manifest, request, temporary, add=False)
            except (OSError, SpeechError):
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
