"""Speech job supervisor; model libraries run only in child stages."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .audio import (
    SAMPLE_RATE,
    WaveInfo,
    decode_audio_track,
    read_wave_info,
    terminate_process_tree,
)
from .contracts import (
    AlignmentUnit,
    AudioWindow,
    SourceCue,
    SpeechCancelled,
    SpeechError,
    SpeechJobRequest,
    SpeechResult,
    thaw_json,
)
from .output import parse_srt, publish_result, read_source_cues
from .protocol import SCHEMA_VERSION, encode_event


REQUEST_FIELDS = frozenset(
    {
        "job_id",
        "media_path",
        "task_type",
        "engine",
        "model_id",
        "aligner",
        "language",
        "context",
        "model_directory",
        "aligner_directory",
        "runtime_directory",
        "alignment_runtime_directory",
        "text_path",
        "text",
        "output_directory",
        "output_format",
        "audio_track",
        "source_cues",
        "runtime_lock_digest",
        "model_revision",
        "aligner_revision",
        "automation",
    }
)
QWEN_MODEL_IDS = frozenset({"qwen3-asr-0.6b", "qwen3-asr-1.7b"})
QWEN_ALIGNER_KIND = "qwen3_forced_aligner"
QWEN_ALIGNER_MODEL_ID = "qwen3-forced-aligner-0.6b"
QWEN_RUNTIME_PROFILE = "qwen-transformers-4.57.6"


class _Emitter:
    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self._seq = 0
        self._terminal = False

    def emit(self, event_type: str, **payload: Any) -> None:
        if self._terminal:
            return
        self._seq += 1
        event = {
            "schema_version": SCHEMA_VERSION,
            "job_id": self.job_id,
            "seq": self._seq,
            "type": event_type,
            **payload,
        }
        try:
            sys.stdout.write(encode_event(event))
            sys.stdout.flush()
        finally:
            if event_type in {"result", "error", "cancelled"}:
                self._terminal = True


def request_to_payload(request: SpeechJobRequest) -> dict[str, Any]:
    if not isinstance(request, SpeechJobRequest):
        raise TypeError("request must be a SpeechJobRequest")
    payload: dict[str, Any] = {
        "job_id": request.job_id,
        "media_path": request.media_path,
        "task_type": request.task_type,
        "engine": request.engine,
        "model_id": request.model_id,
        "aligner": request.aligner,
        "language": request.language,
        "context": request.context,
        "model_directory": request.model_directory,
        "aligner_directory": request.aligner_directory,
        "runtime_directory": request.runtime_directory,
        "alignment_runtime_directory": request.alignment_runtime_directory,
        "text_path": request.text_path,
        "text": request.text,
        "output_directory": request.output_directory,
        "output_format": request.output_format,
        "audio_track": request.audio_track,
        "source_cues": [
            {
                "cue_id": cue.cue_id,
                "text": cue.text,
                "start": cue.start,
                "end": cue.end,
            }
            for cue in request.source_cues
        ],
        "runtime_lock_digest": request.runtime_lock_digest,
        "model_revision": request.model_revision,
        "aligner_revision": request.aligner_revision,
        "automation": thaw_json(request.automation),
    }
    return payload


def request_from_payload(payload: Any) -> SpeechJobRequest:
    if not isinstance(payload, dict) or set(payload) != REQUEST_FIELDS:
        raise SpeechError("invalid_request", "The frozen speech request does not match its schema.")
    string_fields = REQUEST_FIELDS - {"language", "audio_track", "source_cues", "automation"}
    if any(not isinstance(payload.get(field), str) for field in string_fields):
        raise SpeechError("invalid_request", "The frozen speech request contains invalid fields.")
    if payload.get("language") is not None and not isinstance(payload["language"], str):
        raise SpeechError("invalid_request", "The frozen speech language is invalid.")
    if type(payload.get("audio_track")) is not int or payload["audio_track"] < 0:
        raise SpeechError("invalid_request", "The selected audio track is invalid.")
    if not isinstance(payload.get("automation"), dict):
        raise SpeechError("invalid_request", "The frozen automation settings are invalid.")
    from .settings import qwen_inference_options, qwen_window_options, qwen_cue_options
    try:
        qwen_inference_options(payload["automation"].get("qwen_inference", {}))
        qwen_window_options(payload["automation"].get("qwen_windowing"))
        qwen_cue_options(payload["automation"].get("qwen_cue_grouping"))
    except ValueError as error:
        raise SpeechError("invalid_request", str(error)) from error
    cues = payload.get("source_cues")
    if not isinstance(cues, list):
        raise SpeechError("invalid_request", "The frozen source cues are invalid.")
    source_cues: list[SourceCue] = []
    for cue in cues:
        if not isinstance(cue, dict) or set(cue) != {"cue_id", "text", "start", "end"}:
            raise SpeechError("invalid_request", "The frozen source cue fields are invalid.")
        if not isinstance(cue.get("cue_id"), str) or not isinstance(cue.get("text"), str):
            raise SpeechError("invalid_request", "The frozen source cue text is invalid.")
        source_cues.append(SourceCue(**cue))
    values = dict(payload)
    values["source_cues"] = tuple(source_cues)
    try:
        request = SpeechJobRequest(**values)
    except (TypeError, ValueError) as error:
        raise SpeechError("invalid_request", "The frozen speech request is invalid.") from error
    if not request.job_id:
        raise SpeechError("invalid_request", "The frozen speech request has no job ID.")
    return request


def write_request(path: str | Path, request: SpeechJobRequest) -> Path:
    """Write the complete immutable job request as versioned JSON."""

    destination = Path(path)
    payload = {"schema_version": SCHEMA_VERSION, **request_to_payload(request)}
    content = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, destination)
    return destination


def read_request(path: str | Path) -> SpeechJobRequest:
    raw_path = Path(path).expanduser()
    try:
        metadata = raw_path.lstat()
    except OSError as error:
        raise SpeechError("invalid_request", "The speech job request file is unavailable.") from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise SpeechError("invalid_request", "The speech job request must be a regular local file.")
    try:
        payload = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SpeechError("invalid_request", "The speech job request file is unreadable.") from error
    if not isinstance(payload, dict):
        raise SpeechError("invalid_request", "The speech job request must be a JSON object.")
    if payload.get("schema_version") != SCHEMA_VERSION or type(payload.get("schema_version")) is not int:
        raise SpeechError("invalid_request", "The speech job request schema is unsupported.")
    values = dict(payload)
    values.pop("schema_version", None)
    return request_from_payload(values)


def _check_cancelled(stop_file: str | Path) -> None:
    if Path(stop_file).exists():
        raise SpeechCancelled()


def _record_scratch_owner(scratch: Path, request: SpeechJobRequest) -> None:
    marker = scratch / "speech-worker-owner.json"
    payload = {
        "token": request.job_id,
        "job_id": request.job_id,
        "pid": os.getpid(),
        "created_at": time.time(),
        "process_start_time": _process_start_time(),
        "owned_files": [],
    }
    try:
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise SpeechError("scratch_conflict", "The speech task scratch directory is already owned.") from error
    try:
        os.write(
            descriptor,
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        )
    finally:
        os.close(descriptor)


def _persist_recognized_text(scratch: Path, text: str) -> Path:
    """Keep usable ASR text privately when a later alignment stage fails."""

    if not text:
        raise ValueError("recognized text must not be empty")
    destination = scratch / "recognized.txt"
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    return destination


def _write_scratch_diagnostics(
    scratch: Path, request: SpeechJobRequest, code: str, message: str
) -> Path:
    destination = scratch / "diagnostics.json"
    temporary = scratch / f"diagnostics-{uuid.uuid4().hex}.tmp"
    payload = {
        "schema_version": 1,
        "job_id": request.job_id,
        "code": code,
        "message": message,
    }
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, destination)
    return destination


def _process_start_time() -> float:
    """Return the current process creation time for stale-PID protection."""

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _FileTime(ctypes.Structure):
                _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
            ]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, os.getpid())
            if not handle:
                return time.time()
            creation, _exit, _kernel, _user = _FileTime(), _FileTime(), _FileTime(), _FileTime()
            try:
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(_exit),
                    ctypes.byref(_kernel),
                    ctypes.byref(_user),
                ):
                    return time.time()
            finally:
                kernel32.CloseHandle(handle)
            filetime = (int(creation.high) << 32) | int(creation.low)
            return filetime / 10_000_000 - 11_644_473_600
        except (AttributeError, OSError, TypeError, ValueError):
            return time.time()
    return time.time()


def _is_reparse_or_link(path: Path) -> bool:
    try:
        value = path.lstat()
    except OSError as error:
        raise SpeechError("task_directory_invalid", "The speech task directory is unavailable.") from error
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(value.st_mode) or bool(
        getattr(value, "st_file_attributes", 0) & reparse_flag
    )


def _validate_owned_job_context(
    request_path: str | Path,
    stop_file: str | Path,
    request: SpeechJobRequest,
) -> tuple[Path, Path, Path]:
    from subforge_app.local_data_paths import SPEECH_TEMP_DIR

    if re.fullmatch(r"[0-9a-f]{32}", request.job_id) is None:
        raise SpeechError("invalid_job_id", "The speech job ID must be a 32 character lowercase token.")
    raw_request = Path(request_path).expanduser()
    raw_task_root = Path(SPEECH_TEMP_DIR).expanduser().absolute()
    raw_expected_scratch = raw_task_root / request.job_id
    try:
        request_file = raw_request.resolve(strict=True)
        scratch = request_file.parent.resolve(strict=True)
        expected_scratch = raw_expected_scratch.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise SpeechError("task_directory_invalid", "The speech task directory is unavailable.") from error
    if os.path.normcase(str(scratch)) != os.path.normcase(str(expected_scratch)):
        raise SpeechError("task_directory_invalid", "The speech request is outside its owned task directory.")
    directory_chain = tuple(
        reversed((*raw_task_root.parents, raw_task_root, raw_expected_scratch))
    )
    for directory in directory_chain:
        if _is_reparse_or_link(directory) or not directory.is_dir():
            raise SpeechError("task_directory_invalid", "The speech task directory is not a plain directory.")
    if _is_reparse_or_link(raw_request):
        raise SpeechError("request_file_invalid", "The speech request must be a regular local file.")
    try:
        request_stat = raw_request.lstat()
    except OSError as error:
        raise SpeechError("request_file_invalid", "The speech request file is unavailable.") from error
    if not stat.S_ISREG(request_stat.st_mode):
        raise SpeechError("request_file_invalid", "The speech request must be a regular local file.")

    raw_stop = Path(stop_file).expanduser()
    try:
        stop_parent = raw_stop.parent.resolve(strict=True)
        resolved_stop = stop_parent / raw_stop.name
    except (OSError, RuntimeError) as error:
        raise SpeechError("stop_file_invalid", "The speech stop marker is outside its task directory.") from error
    if os.path.normcase(str(stop_parent)) != os.path.normcase(str(expected_scratch)):
        raise SpeechError("stop_file_invalid", "The speech stop marker is outside its task directory.")
    if resolved_stop.exists():
        if _is_reparse_or_link(resolved_stop) or not resolved_stop.is_file():
            raise SpeechError("stop_file_invalid", "The speech stop marker must be a plain local file.")
    return request_file, expected_scratch, resolved_stop


def _validate_media_identity(request: SpeechJobRequest) -> Path:
    try:
        media = Path(request.media_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise SpeechError("media_unavailable", "The selected media file is unavailable.") from error
    if not media.is_file():
        raise SpeechError("media_unavailable", "The selected media file is unavailable.")
    identity = request.automation.get("media_identity")
    if identity is not None:
        if not isinstance(identity, Mapping) or set(identity) != {"size", "mtime_ns", "path"}:
            raise SpeechError("input_identity_invalid", "The frozen media identity is invalid.")
        if type(identity.get("size")) is not int or type(identity.get("mtime_ns")) is not int:
            raise SpeechError("input_identity_invalid", "The frozen media identity is invalid.")
        if not isinstance(identity.get("path"), str):
            raise SpeechError("input_identity_invalid", "The frozen media identity is invalid.")
        try:
            stat = media.stat()
            expected_path = Path(identity["path"]).expanduser().resolve(strict=True)
        except OSError as error:
            raise SpeechError("media_unavailable", "The selected media file is unavailable.") from error
        if (
            os.path.normcase(str(media)) != os.path.normcase(str(expected_path))
            or stat.st_size != identity["size"]
            or stat.st_mtime_ns != identity["mtime_ns"]
        ):
            raise SpeechError("media_changed", "The selected media file changed after this task was created.")
    return media


def _text_snapshot_bytes(request: SpeechJobRequest) -> bytes | None:
    if request.source_cues:
        cues = [
            {
                "cue_id": cue.cue_id,
                "text": cue.text,
                "start": float(cue.start),
                "end": float(cue.end),
            }
            for cue in request.source_cues
        ]
        return json.dumps(
            cues, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    if request.text_path:
        try:
            content = Path(request.text_path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise SpeechError("text_input_failed", "The selected source text could not be read.") from error
        return content.encode("utf-8")
    if request.text:
        return request.text.encode("utf-8")
    return None


def _validate_text_identity(request: SpeechJobRequest) -> None:
    expected = request.automation.get("text_sha256")
    if expected is None:
        return
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-fA-F]{64}", expected) is None:
        raise SpeechError("text_identity_invalid", "The frozen source text identity is invalid.")
    actual = hashlib.sha256(_text_snapshot_bytes(request) or b"").hexdigest()
    if not hmac.compare_digest(actual, expected.lower()):
        raise SpeechError("text_changed", "The selected source text changed after this task was created.")


def _resolve_ffmpeg_tools(request: SpeechJobRequest) -> tuple[Path, Path]:
    from subforge_app.components.resolver import ComponentResolver

    explicit = request.automation.get("ffmpeg_path")
    if not isinstance(explicit, str) or not explicit:
        raise SpeechError("ffmpeg_unavailable", "The frozen FFmpeg path is missing.")
    try:
        resolved = ComponentResolver(strict_overrides=True).resolve("ffmpeg", explicit=explicit)
    except (KeyError, OSError, ValueError) as error:
        raise SpeechError("ffmpeg_unavailable", "The frozen FFmpeg package could not be resolved.") from error
    if not resolved.available:
        raise SpeechError("ffmpeg_unavailable", "FFmpeg and FFprobe are not available locally.")
    files = tuple(Path(file_path) for file_path in resolved.files)
    ffmpeg = next((path for path in files if path.name.casefold() in {"ffmpeg.exe", "ffmpeg"}), None)
    ffprobe = next((path for path in files if path.name.casefold() in {"ffprobe.exe", "ffprobe"}), None)
    if ffmpeg is None and resolved.root is not None:
        candidate = Path(resolved.root) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if candidate.is_file():
            ffmpeg = candidate
    if ffprobe is None and ffmpeg is not None:
        candidate = ffmpeg.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if candidate.is_file():
            ffprobe = candidate
    if ffmpeg is None or ffprobe is None:
        raise SpeechError("ffmpeg_unavailable", "FFmpeg and its FFprobe sibling are incomplete.")
    return ffmpeg.resolve(), ffprobe.resolve()


def _model_revision(model_id: str, directory: str, expected: str) -> tuple[Path, str]:
    if not directory:
        raise SpeechError("model_unavailable", "The selected speech model directory is missing.")
    from subforge_app.components.speech_models import (
        resolved_model_revision,
        validate_resolved_model_directory,
    )

    try:
        root = validate_resolved_model_directory(model_id, directory)
        revision = resolved_model_revision(model_id, root)
    except (OSError, RuntimeError, ValueError) as error:
        raise SpeechError("model_invalid", "The selected speech model files are incomplete or invalid.") from error
    if not isinstance(revision, str) or not revision:
        raise SpeechError("model_revision_missing", "The selected speech model revision could not be verified.")
    if expected and expected != revision:
        raise SpeechError("model_revision_mismatch", "The selected speech model revision changed.")
    return Path(root).resolve(strict=True), revision


def _runtime_profiles(request: SpeechJobRequest) -> tuple[tuple[str, str, str], ...]:
    profiles: list[tuple[str, str, str]] = []
    if request.task_type == "transcribe" and request.engine == "qwen3_asr":
        if not request.runtime_directory:
            raise SpeechError("runtime_unavailable", "The selected Qwen runtime directory is missing.")
        profiles.append(("qwen", QWEN_RUNTIME_PROFILE, request.runtime_directory))
        if request.aligner == QWEN_ALIGNER_KIND and request.alignment_runtime_directory:
            first = Path(request.runtime_directory).resolve(strict=False)
            second = Path(request.alignment_runtime_directory).resolve(strict=False)
            if os.path.normcase(str(first)) != os.path.normcase(str(second)):
                raise SpeechError(
                    "runtime_profile_mismatch",
                    "Integrated Qwen alignment requires one frozen Qwen runtime profile.",
                )
    if request.aligner == QWEN_ALIGNER_KIND and not (
        request.task_type == "transcribe" and request.engine == "qwen3_asr"
    ):
        if not request.alignment_runtime_directory:
            raise SpeechError("runtime_unavailable", "The selected Qwen alignment runtime is missing.")
        profiles.append(("alignment", QWEN_RUNTIME_PROFILE, request.alignment_runtime_directory))
    return tuple(profiles)


def _validate_runtime_snapshot(
    request: SpeechJobRequest,
) -> tuple[dict[str, Path], dict[str, str]]:
    from subforge_app.speech.runtime import (
        SpeechRuntimeError,
        runtime_lock_digest,
        validate_runtime_directory,
    )

    paths: dict[str, Path] = {}
    digests: dict[str, str] = {}
    profiles = _runtime_profiles(request)
    if not profiles:
        raise SpeechError("runtime_unavailable", "No speech runtime profile was selected.")
    supplied = request.automation.get("runtime_lock_digests", {})
    if not isinstance(supplied, Mapping):
        raise SpeechError("runtime_lock_mismatch", "The frozen runtime lock list is invalid.")
    for index, (role, profile_id, raw_path) in enumerate(profiles):
        try:
            path = Path(validate_runtime_directory(profile_id, raw_path)).resolve(strict=True)
            actual_digest = runtime_lock_digest(profile_id)
        except (OSError, ValueError, SpeechRuntimeError) as error:
            raise SpeechError("runtime_invalid", "The selected speech runtime failed validation.") from error
        if not path.is_dir() or not isinstance(actual_digest, str) or not actual_digest:
            raise SpeechError("runtime_invalid", "The selected speech runtime failed validation.")
        expected_digest = (
            request.runtime_lock_digest if index == 0 else supplied.get(profile_id)
        )
        if not isinstance(expected_digest, str) or not expected_digest:
            raise SpeechError("runtime_lock_missing", "The frozen speech runtime lock is missing.")
        if expected_digest != actual_digest:
            raise SpeechError("runtime_lock_mismatch", "The selected speech runtime changed after this task was created.")
        paths[role] = path
        digests[profile_id] = actual_digest
    return paths, digests


def _preflight_request(
    request: SpeechJobRequest,
) -> tuple[dict[str, str], dict[str, Path], dict[str, str], dict[str, str]]:
    if request.task_type not in {"transcribe", "align"}:
        raise SpeechError("unsupported_task", "The selected speech task type is unsupported.")
    if request.task_type == "transcribe" and request.engine != "qwen3_asr":
        raise SpeechError("unsupported_engine", "Whisper transcription stays on its existing worker path.")
    if request.task_type == "align" and request.engine not in {"whisper_cpp", "qwen3_asr"}:
        raise SpeechError("unsupported_engine", "The selected alignment source is unsupported.")
    if request.aligner not in {"none", QWEN_ALIGNER_KIND}:
        raise SpeechError("unsupported_aligner", "The selected text aligner is unsupported.")
    if request.task_type == "align" and request.aligner == "none":
        raise SpeechError("aligner_required", "Choose a text aligner for an alignment task.")
    if request.aligner == QWEN_ALIGNER_KIND and request.language:
        from .adapters.qwen import QWEN_ALIGN_LANGUAGES
        if request.language not in QWEN_ALIGN_LANGUAGES:
            raise SpeechError("unsupported_language", "Qwen 对齐不支持所选语言；可选择支持的语言或将 Qwen ASR 改为 TXT / JSON 文本输出。")
    if request.task_type == "transcribe" and request.engine == "qwen3_asr":
        if request.model_id not in QWEN_MODEL_IDS:
            raise SpeechError("model_unavailable", "The selected Qwen model is unsupported.")

    revisions: dict[str, str] = {}
    model_paths: dict[str, str] = {}
    if request.task_type == "transcribe" and request.engine == "qwen3_asr":
        model_path, revision = _model_revision(
            request.model_id, request.model_directory, request.model_revision
        )
        model_paths["model_directory"] = str(model_path)
        revisions["model"] = revision
    if request.aligner == QWEN_ALIGNER_KIND:
        aligner_path, revision = _model_revision(
            QWEN_ALIGNER_MODEL_ID, request.aligner_directory, request.aligner_revision
        )
        model_paths["aligner_directory"] = str(aligner_path)
        revisions["aligner"] = revision
    runtime_paths, runtime_digests = _validate_runtime_snapshot(request)
    return revisions, runtime_paths, runtime_digests, model_paths


def _serialize_cues(cues: tuple[SourceCue, ...]) -> list[dict[str, Any]]:
    return [
        {"cue_id": cue.cue_id, "text": cue.text, "start": cue.start, "end": cue.end}
        for cue in cues
    ]


def _serialize_windows(windows: tuple[AudioWindow, ...]) -> list[dict[str, Any]]:
    return [
        {
            "index": window.index,
            "start_sample": window.start_sample,
            "end_sample": window.end_sample,
            "sample_rate": window.sample_rate,
            "cues": _serialize_cues(window.cues),
        }
        for window in windows
    ]


def _stage_process_options() -> dict[str, Any]:
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        return {"creationflags": flags}
    return {"start_new_session": True}


def _consume_stage_progress(path: Path, offset: int, emitter: _Emitter) -> int:
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read()
            next_offset = stream.tell()
    except OSError:
        return offset
    complete = data.splitlines(keepends=True)
    consumed = 0
    for line in complete:
        if not line.endswith(b"\n"):
            break
        consumed += len(line)
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            continue
        if (
            isinstance(record, dict)
            and isinstance(record.get("stage"), str)
            and type(record.get("current")) is int
            and (record.get("total") is None or type(record.get("total")) is int)
        ):
            emitter.emit(
                "progress",
                stage=record["stage"],
                current=record["current"],
                total=record.get("total"),
                **{key: record[key] for key in ("sample_rate", "start_sample", "end_sample", "segments_done", "segments_total") if key in record},
            )
    return offset + consumed


def _run_stage(
    request: SpeechJobRequest,
    stage: str,
    profile_id: str,
    runtime_directory: Path,
    audio_path: Path,
    scratch: Path,
    stop_file: str | Path,
    emitter: _Emitter,
    *,
    duration: float | None = None,
    cues: tuple[SourceCue, ...] = (),
    windows: tuple[AudioWindow, ...] = (),
    transcriptions: list[dict[str, Any]] | None = None,
    fingerprint: str = "",
    aligned: dict | None = None,
) -> dict[str, Any]:
    _check_cancelled(stop_file)
    stage_token = uuid.uuid4().hex
    config_path = scratch / f"speech-stage-{stage_token}.json"
    output_path = scratch / f"speech-stage-{stage_token}.result.json"
    error_path = config_path.with_suffix(".error")
    progress_path = scratch / f"speech-stage-{stage_token}.progress.jsonl"
    for path in (output_path, error_path, progress_path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    config: dict[str, Any] = {
        "schema_version": 1,
        "stage": stage,
        "job_id": request.job_id,
        "profile_id": profile_id,
        "runtime_directory": str(runtime_directory),
        "model_directory": request.model_directory,
        "aligner_directory": request.aligner_directory,
        "audio_path": str(audio_path),
        "output_path": str(output_path),
        "progress_path": str(progress_path),
        "stop_file": str(stop_file),
        "request": request_to_payload(request),
        "duration": duration,
        "cues": _serialize_cues(cues),
        "windows": _serialize_windows(windows),
        "transcriptions": transcriptions or [],
        "fingerprint": fingerprint,
        "aligned": aligned or {},
    }
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        encoding="utf-8",
    )
    emitter.emit("stage", stage=stage)
    _check_cancelled(stop_file)
    command = [
        sys.executable,
        "-I",
        "-S",
        str(Path(__file__).with_name("inference_stage.py").resolve()),
        str(config_path.resolve()),
    ]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_stage_process_options(),
        )
    except OSError as error:
        raise SpeechError("worker_start_failed", "The isolated inference stage could not be started.") from error
    progress_offset = 0
    cancelled_at: float | None = None
    try:
        while process.poll() is None:
            progress_offset = _consume_stage_progress(progress_path, progress_offset, emitter)
            if Path(stop_file).exists():
                if cancelled_at is None:
                    cancelled_at = time.monotonic()
                if time.monotonic() - cancelled_at >= 3.0:
                    terminate_process_tree(process)
                    raise SpeechCancelled()
            time.sleep(0.1)
    finally:
        if process.poll() is None:
            terminate_process_tree(process)
    progress_offset = _consume_stage_progress(progress_path, progress_offset, emitter)
    if Path(stop_file).exists():
        raise SpeechCancelled()
    if process.returncode != 0:
        try:
            error_payload = json.loads(error_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            error_payload = {}
        code = error_payload.get("code") if isinstance(error_payload, dict) else None
        if error_payload.get("cancelled") if isinstance(error_payload, dict) else False:
            raise SpeechCancelled()
        if not isinstance(code, str) or not code:
            code = "inference_stage_failed"
        message = error_payload.get("message") if isinstance(error_payload, dict) else None
        if not isinstance(message, str) or not message:
            message = "The speech inference stage failed."
        raise SpeechError(code, message)
    try:
        result = json.loads(output_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SpeechError("inference_stage_failed", "The speech inference stage returned no result.") from error
    if not isinstance(result, dict):
        raise SpeechError("inference_stage_failed", "The speech inference stage returned an invalid result.")
    return result


def _unit_from_payload(payload: Any) -> AlignmentUnit:
    if not isinstance(payload, dict) or not {"text", "start", "end"}.issubset(payload):
        raise SpeechError("invalid_alignment", "The speech aligner returned invalid units.")
    if not isinstance(payload.get("text"), str):
        raise SpeechError("invalid_alignment", "The speech aligner returned invalid text units.")
    try:
        return AlignmentUnit(
            text=payload["text"],
            start=float(payload["start"]),
            end=float(payload["end"]),
            char_start=payload.get("char_start"),
            char_end=payload.get("char_end"),
            cue_id=payload.get("cue_id"),
            window_index=payload.get("window_index"),
        )
    except (TypeError, ValueError) as error:
        raise SpeechError("invalid_alignment", "The speech aligner returned invalid timestamps.") from error


def _validate_raw_units(units: tuple[AlignmentUnit, ...], limit: float) -> None:
    for unit in units:
        if not math.isfinite(unit.start) or not math.isfinite(unit.end):
            raise SpeechError("invalid_alignment", "The speech aligner returned non-finite timestamps.")
        if unit.start < 0 or unit.end < unit.start or unit.end > limit:
            raise SpeechError("invalid_alignment", "The speech aligner returned timestamps outside its audio window.")


def _shift_units(units: tuple[AlignmentUnit, ...], offset: float) -> tuple[AlignmentUnit, ...]:
    return tuple(replace(unit, start=unit.start + offset, end=unit.end + offset) for unit in units)


def _shift_cues(cues: tuple[SourceCue, ...], offset: float) -> tuple[SourceCue, ...]:
    return tuple(replace(cue, start=cue.start + offset, end=cue.end + offset) for cue in cues)


def _group_window_punctuation(
    window_texts: list[str],
    window_units: list[tuple[AlignmentUnit, ...]],
) -> tuple[SourceCue, ...]:
    """Keep punctuationless ASR windows as separate cues with global IDs."""

    from .text_mapping import group_punctuation

    if len(window_texts) != len(window_units):
        raise SpeechError("text_mapping_failed", "Recognized text does not match its audio windows.")
    cues: list[SourceCue] = []
    for text, units in zip(window_texts, window_units):
        for cue in group_punctuation(text, units):
            cues.append(replace(cue, cue_id=str(len(cues) + 1)))
    return tuple(cues)


def _raw_units_payload(
    units: tuple[AlignmentUnit, ...], *, window_index: int | None = None
) -> list[dict[str, Any]]:
    return [
        {
            "text": unit.text,
            "start": unit.start,
            "end": unit.end,
            "window_index": window_index if window_index is not None else unit.window_index,
        }
        for unit in units
    ]


def _source_input(request: SpeechJobRequest) -> tuple[tuple[SourceCue, ...], str]:
    cues = read_source_cues(request)
    if cues:
        return cues, "\n".join(cue.text for cue in cues)
    if request.text_path:
        path = Path(request.text_path)
        if path.suffix.casefold() == ".srt":
            cues = parse_srt(path.read_text(encoding="utf-8-sig"))
            return cues, "\n".join(cue.text for cue in cues)
        if path.suffix.casefold() != ".txt":
            raise SpeechError("unsupported_text_input", "Select an SRT or TXT file for alignment.")
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise SpeechError("text_input_failed", "The selected text file could not be read.") from error
        return (), text
    if request.text:
        return (), request.text
    raise SpeechError("text_input_missing", "Choose an SRT, TXT, or explicit text value to align.")


def _window_from_payload(payload: Any) -> AudioWindow:
    if not isinstance(payload, dict):
        raise SpeechError("invalid_alignment", "The inference stage returned an invalid window.")
    try:
        cues = tuple(SourceCue(**cue) for cue in payload["cues"])
        return AudioWindow(
            index=payload["index"],
            start_sample=payload["start_sample"],
            end_sample=payload["end_sample"],
            sample_rate=payload["sample_rate"],
            cues=cues,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise SpeechError("invalid_alignment", "The inference stage returned an invalid window.") from error


def _timed_result_from_windows(
    stage_result: dict[str, Any],
    relative_cues: tuple[SourceCue, ...],
) -> tuple[tuple[AlignmentUnit, ...], tuple[SourceCue, ...], list[dict[str, Any]]]:
    from .text_mapping import map_units_to_cues

    all_units: list[AlignmentUnit] = []
    all_cues: list[SourceCue] = []
    raw_units: list[dict[str, Any]] = []
    windows = stage_result.get("windows")
    if not isinstance(windows, list):
        raise SpeechError("invalid_alignment", "The inference stage returned no aligned windows.")
    cue_cursor = 0
    for record in windows:
        if not isinstance(record, dict) or not isinstance(record.get("units"), list):
            raise SpeechError("invalid_alignment", "The inference stage returned malformed aligned units.")
        window = _window_from_payload(record.get("window"))
        units = tuple(_unit_from_payload(item) for item in record["units"])
        window_duration = (window.end_sample - window.start_sample) / window.sample_rate
        _validate_raw_units(units, window_duration)
        raw_units.extend(_raw_units_payload(units, window_index=window.index))
        window_cues = relative_cues[cue_cursor : cue_cursor + len(window.cues)]
        if len(window_cues) != len(window.cues) or any(
            current.cue_id != returned.cue_id or current.text != returned.text
            for current, returned in zip(window_cues, window.cues)
        ):
            raise SpeechError("invalid_alignment", "An aligned window references an unknown source cue.")
        source_char_offset = sum(len(cue.text) for cue in relative_cues[:cue_cursor])
        cue_cursor += len(window.cues)
        if not window_cues:
            raise SpeechError("invalid_alignment", "An aligned window has no source text.")
        local_offset = window.start_sample / window.sample_rate
        try:
            mapped_units, mapped_cues = map_units_to_cues(
                window_cues,
                units,
                window_offset=local_offset,
                window_index=window.index,
            )
        except (TypeError, ValueError) as error:
            raise SpeechError(
                "text_mapping_failed",
                "The aligner output could not be mapped to the selected source text.",
            ) from error
        all_units.extend(
            replace(
                unit,
                char_start=(unit.char_start + source_char_offset)
                if unit.char_start is not None
                else None,
                char_end=(unit.char_end + source_char_offset)
                if unit.char_end is not None
                else None,
            )
            for unit in mapped_units
        )
        all_cues.extend(mapped_cues)
    if cue_cursor != len(relative_cues):
        raise SpeechError("invalid_alignment", "The aligner did not return every source cue window.")
    return tuple(all_units), tuple(all_cues), raw_units


def _qwen_fingerprint(request, audio_info, revisions, runtime_digests):
    from .settings import qwen_window_options, qwen_cue_options
    media = Path(request.media_path).resolve(strict=True)
    info = media.stat()
    identity = {
        "schema": 1, "media": [os.path.normcase(str(media)), info.st_size, info.st_mtime_ns],
        "audio": [request.audio_track, audio_info.sample_count, audio_info.sample_rate],
        "mapping": thaw_json(request.automation.get("audio_mapping", {})),
        "model": [request.model_id, request.model_directory, request.aligner_directory],
        "revisions": revisions, "runtime": runtime_digests,
        "language": request.language, "context": request.context,
        "inference": thaw_json(request.automation.get("qwen_inference", {})),
        "windowing": qwen_window_options(request.automation.get("qwen_windowing")),
        "cue_grouping": qwen_cue_options(request.automation.get("qwen_cue_grouping")),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _load_qwen_resume(request, scratch, fingerprint, total_samples):
    from subforge_app.local_data_paths import SPEECH_TEMP_DIR
    from whisper_transcribe.temp_cleanup import pid_is_alive
    from .qwen_pipeline import validate_records, validate_aligned, write_checkpoint

    source_id = request.automation.get("qwen_resume_job_id")
    if source_id is None:
        return None, {}
    if not isinstance(source_id, str) or not re.fullmatch(r"[0-9a-f]{32}", source_id) or source_id == request.job_id:
        raise SpeechError("resume_invalid", "重试来源无效，请重新转录。")
    root = Path(SPEECH_TEMP_DIR).absolute()
    source = root / source_id
    try:
        if (_is_reparse_or_link(root) or _is_reparse_or_link(source)
                or source.resolve(strict=True).parent != root.resolve(strict=True)):
            raise ValueError("unsafe resume path")
        def read(name):
            path = source / name
            if _is_reparse_or_link(path):
                raise ValueError("linked checkpoint")
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("invalid checkpoint")
            return value
        owner = read("speech-worker-owner.json")
        if owner.get("job_id") != source_id or type(owner.get("pid")) is not int or owner["pid"] <= 0 or pid_is_alive(owner["pid"]):
            raise ValueError("resume source still active or unowned")
        recognition = read("qwen-recognition.json")
        if recognition.get("schema_version") != 1 or recognition.get("fingerprint") != fingerprint or recognition.get("complete") is not True or recognition.get("total_samples") != total_samples:
            raise ValueError("resume identity changed")
        records = recognition["records"]
        validate_records(records, total_samples)
        alignment = read("qwen-alignment.json") if (source / "qwen-alignment.json").exists() else {}
        cached = alignment.get("aligned", {})
        if alignment and (alignment.get("schema_version") != 1 or alignment.get("fingerprint") != fingerprint or not isinstance(cached, dict)):
            raise ValueError("alignment identity changed")
        by_id = {record["segment_id"]: record for record in records}
        if set(cached) - set(by_id):
            raise ValueError("unknown alignment segment")
        for key, payload in cached.items():
            validate_aligned(by_id[key], payload)
        write_checkpoint(scratch / "qwen-recognition.json", recognition)
        if cached:
            write_checkpoint(scratch / "qwen-alignment.json", alignment)
        return records, cached
    except (OSError, ValueError, KeyError, TypeError, SpeechError) as error:
        raise SpeechError("resume_identity_changed", "识别缓存已失效、仍在使用或与当前输入/模型/参数不符。请使用普通转录重新开始。") from error


def _qwen_recognize_and_align(request, wav_path, audio_info, scratch, stop_file, emitter,
                              runtime_path, fingerprint, *, stage="qwen_transcribe", timed=True):
    from .asr_windowing import plan_asr_windows
    from .qwen_pipeline import validate_records, join_texts, has_voice_text
    from .settings import qwen_window_options

    records, cached = _load_qwen_resume(request, scratch, fingerprint, audio_info.sample_count)
    if records is None:
        emitter.emit("stage", stage="segmenting")
        windows = plan_asr_windows(wav_path, audio_info.sample_count,
                                  cancelled=lambda: Path(stop_file).exists(),
                                  **qwen_window_options(request.automation.get("qwen_windowing")))
        generated = _run_stage(request, stage, QWEN_RUNTIME_PROFILE, runtime_path,
                               wav_path, scratch, stop_file, emitter, windows=windows, fingerprint=fingerprint)
        records = generated.get("transcriptions")
    try:
        validate_records(records, audio_info.sample_count)
    except (ValueError, KeyError, TypeError) as error:
        raise SpeechError("inference_failed", "Qwen 的识别片段没有完整覆盖音轨。") from error
    _check_cancelled(stop_file)
    text = join_texts(record["text"] for record in records)
    if not has_voice_text(text):
        raise SpeechError("empty_transcription", "未检测到可转录语音。")
    # Reused recognition needs its own private text copy before time generation.
    if not (scratch / "recognized.txt").exists():
        _persist_recognized_text(scratch, text)
    if not timed:
        return records, None
    result = _run_stage(request, "qwen_align_transcriptions", QWEN_RUNTIME_PROFILE,
                        runtime_path, wav_path, scratch, stop_file, emitter,
                        transcriptions=records, fingerprint=fingerprint, aligned=cached)
    return records, result


def _mapped_qwen_windows(records, aligned_result):
    from .qwen_pipeline import record_window, validate_aligned, has_voice_text
    from .text_mapping import map_units_to_cues

    returned = aligned_result.get("windows")
    if not isinstance(returned, list) or len(returned) != len(records):
        raise SpeechError("invalid_alignment", "对齐结果没有覆盖全部识别片段。")
    mapped_windows = []
    for leaf_index, (record, aligned) in enumerate(zip(records, returned)):
        if not isinstance(aligned, dict) or aligned.get("record") != record:
            raise SpeechError("invalid_alignment", "对齐结果改变了识别片段。")
        try:
            raw = validate_aligned(record, aligned["units"])
            window = record_window(record)
            if has_voice_text(record["text"]):
                source = SourceCue(record["segment_id"], record["text"], 0,
                                   (window.end_sample - window.start_sample) / window.sample_rate)
                mapped, _ = map_units_to_cues((source,), raw,
                                              window_offset=window.start_sample / window.sample_rate,
                                              window_index=leaf_index)
            else:
                mapped = ()
            mapped_windows.append((mapped, raw))
        except (ValueError, KeyError, TypeError) as error:
            raise SpeechError("text_mapping_failed", "Qwen 字幕时间未完整匹配识别文本，识别片段已保留。") from error
    return mapped_windows


def _handle_qwen_transcription(request, wav_path, audio_info, audio_offset, scratch,
                               stop_file, emitter, runtime_paths, revisions, runtime_digests):
    from .qwen_pipeline import join_texts
    from .settings import qwen_cue_options
    from .text_mapping import group_readable_cues

    fingerprint = _qwen_fingerprint(request, audio_info, revisions, runtime_digests)
    records, aligned = _qwen_recognize_and_align(
        request, wav_path, audio_info, scratch, stop_file, emitter,
        runtime_paths["qwen"], fingerprint, timed=request.aligner != "none",
    )
    text = join_texts(record["text"] for record in records)
    languages = list(dict.fromkeys(record["language"] for record in records if record["language"]))
    language = ",".join(languages) or request.language
    all_units, all_cues, raw_units = [], [], []
    if aligned is not None:
        char_offset = 0
        assembled = ""
        for record, (mapped, raw) in zip(records, _mapped_qwen_windows(records, aligned)):
            _check_cancelled(stop_file)
            fragment = record["text"]
            next_text = join_texts((assembled, fragment))
            char_offset = len(next_text) - len(fragment)
            local_cues = group_readable_cues(fragment, mapped, **qwen_cue_options(request.automation.get("qwen_cue_grouping")))
            cue_base = len(all_cues)
            all_cues.extend(replace(cue, cue_id=str(cue_base + index + 1),
                                    start=cue.start + audio_offset, end=cue.end + audio_offset)
                            for index, cue in enumerate(local_cues))
            all_units.extend(replace(unit, start=unit.start + audio_offset, end=unit.end + audio_offset,
                                     char_start=unit.char_start + char_offset if unit.char_start is not None else None,
                                     char_end=unit.char_end + char_offset if unit.char_end is not None else None)
                             for unit in mapped)
            raw_units.extend({**payload, "segment_id": record["segment_id"],
                              "start_sample": record["start_sample"], "end_sample": record["end_sample"]}
                             for payload in _raw_units_payload(raw, window_index=record["root_index"]))
            assembled = next_text
    provenance = _provenance(request, revisions, runtime_digests, audio_offset, audio_info, {
        "window_strategy": "application_complete_sample_windows", "recognition_segments": records,
        "qwen_context": request.context, "qwen_inference": thaw_json(request.automation.get("qwen_inference", {})),
        "raw_units": raw_units,
    })
    return SpeechResult(text, language, tuple(all_units), tuple(all_cues), (), provenance)


def _handle_alignment(
    request: SpeechJobRequest,
    wav_path: Path,
    audio_info: WaveInfo,
    audio_offset: float,
    scratch: Path,
    stop_file: str | Path,
    emitter: _Emitter,
    runtime_paths: dict[str, Path],
    revisions: dict[str, str],
    runtime_digests: dict[str, str],
) -> SpeechResult:
    from .long_alignment import ALIGNMENT_WINDOW_SECONDS, plan_located_windows
    from .text_mapping import group_punctuation, map_units_to_cues

    original_cues, text = _source_input(request)
    if not text:
        raise SpeechError("text_input_missing", "The selected source text is empty.")
    if audio_info.duration <= 0:
        raise SpeechError("audio_empty", "The selected audio track contains no samples.")
    relative_cues = tuple(
        SourceCue(cue.cue_id, cue.text, 0.0, audio_info.duration) for cue in original_cues
    ) or (SourceCue("1", text, 0.0, audio_info.duration),)

    if request.aligner == QWEN_ALIGNER_KIND:
        if not request.language:
            raise SpeechError(
                "language_required",
                "Choose a supported language before using the standalone Qwen aligner.",
            )
        windows: tuple[AudioWindow, ...] = ()
        locator_details: dict[str, Any] = {}
        if audio_info.duration > ALIGNMENT_WINDOW_SECONDS:
            locator = request.automation.get("alignment_locator", {})
            if not isinstance(locator, Mapping) or locator.get("model_id") not in QWEN_MODEL_IDS:
                raise SpeechError(
                    "alignment_locator_required",
                    "长音视频需要 Qwen ASR 定位原文。请在组件管理安装所选 Qwen ASR 模型，并检查 Qwen ASR 模型目录设置后重试。",
                )
            model_path, revision = _model_revision(
                locator["model_id"], locator.get("model_directory", ""), locator.get("model_revision", "")
            )
            locator_request = replace(
                request, model_id=locator["model_id"], model_directory=str(model_path),
                model_revision=revision, context=str(locator.get("context", "")),
            )
            fingerprint = _qwen_fingerprint(locator_request, audio_info, {**revisions, "locator": revision}, runtime_digests)
            records, located = _qwen_recognize_and_align(
                locator_request, wav_path, audio_info, scratch, stop_file, emitter,
                runtime_paths["alignment"], fingerprint, stage="qwen_locate_text",
            )
            _check_cancelled(stop_file)
            observed = tuple(unit for mapped, _raw in _mapped_qwen_windows(records, located) for unit in mapped)
            _validate_raw_units(observed, audio_info.duration)
            windows = plan_located_windows(text, observed, audio_info.duration)
            locator_details = {
                "locator_model_id": locator["model_id"], "locator_model_revision": revision,
                "locator_window_strategy": "application_complete_sample_windows",
                "alignment_window_count": len(windows),
            }
        stage_result = _run_stage(
            request,
            "qwen_align_cues",
            QWEN_RUNTIME_PROFILE,
            runtime_paths["alignment"],
            wav_path,
            scratch,
            stop_file,
            emitter,
            duration=audio_info.duration,
            cues=relative_cues,
            windows=windows,
        )
        if windows:
            returned = stage_result.get("windows", [])
            if (not isinstance(returned, list) or len(returned) != len(windows)
                    or any(not isinstance(record, dict) or _window_from_payload(record.get("window")) != expected
                           for record, expected in zip(returned, windows))):
                raise SpeechError("invalid_alignment", "The aligner changed the located text windows.")
            fragments = tuple(window.cues[0] for window in windows)
            units, _fragments, raw_units = _timed_result_from_windows(stage_result, fragments)
            try:
                units, cues = map_units_to_cues(relative_cues, units)
            except (ValueError, TypeError) as error:
                raise SpeechError("text_mapping_failed", "对齐结果未完整覆盖原文，请检查文本与音轨后重试。") from error
        else:
            units, cues, raw_units = _timed_result_from_windows(stage_result, relative_cues)
        if not original_cues:
            cues = group_punctuation(text, units)
        units = _shift_units(units, audio_offset)
        cues = _shift_cues(cues, audio_offset)
        provenance = _provenance(
            request,
            revisions,
            runtime_digests,
            audio_offset,
            audio_info,
            {
                "window_strategy": "asr_located_original_text" if windows else "complete_audio_window",
                **locator_details,
                "raw_units": raw_units,
                "qwen_inference": thaw_json(request.automation.get("qwen_inference", {})),
            },
        )
        return SpeechResult(text, request.language, units, cues, (), provenance)

    raise SpeechError("unsupported_aligner", "The selected text aligner is unsupported.")


def _provenance(
    request: SpeechJobRequest,
    revisions: dict[str, str],
    runtime_digests: dict[str, str],
    audio_offset: float,
    audio_info: WaveInfo,
    details: dict[str, Any],
) -> dict[str, Any]:
    return {
        "engine": request.engine,
        "model_id": request.model_id if request.task_type == "transcribe" and request.engine == "qwen3_asr" else None,
        "model_revision": revisions.get("model"),
        "aligner": request.aligner,
        "aligner_revision": revisions.get("aligner"),
        "runtime_lock_digests": runtime_digests,
        "audio_track": request.audio_track,
        "audio_mapping": thaw_json(request.automation.get("audio_mapping", {})),
        "audio_stream_start": request.automation.get("audio_stream_start"),
        "media_origin": request.automation.get("media_origin"),
        "audio_origin_kind": request.automation.get("audio_origin_kind"),
        "audio_offset_seconds": audio_offset,
        "sample_rate": audio_info.sample_rate,
        "sample_count": audio_info.sample_count,
        **details,
    }


def _process_request(
    request: SpeechJobRequest,
    media_path: Path,
    audio_info: WaveInfo,
    audio_offset: float,
    wav_path: Path,
    scratch: Path,
    stop_file: str | Path,
    emitter: _Emitter,
    revisions: dict[str, str],
    runtime_paths: dict[str, Path],
    runtime_digests: dict[str, str],
) -> SpeechResult:
    _check_cancelled(stop_file)
    if request.task_type == "transcribe":
        return _handle_qwen_transcription(
            request,
            wav_path,
            audio_info,
            audio_offset,
            scratch,
            stop_file,
            emitter,
            runtime_paths,
            revisions,
            runtime_digests,
        )
    return _handle_alignment(
        request,
        wav_path,
        audio_info,
        audio_offset,
        scratch,
        stop_file,
        emitter,
        runtime_paths,
        revisions,
        runtime_digests,
    )


def _emit_failure(
    emitter: _Emitter | None,
    scratch: Path | None,
    request: SpeechJobRequest | None,
    *,
    code: str,
    message: str,
    cancelled: bool = False,
) -> None:
    if emitter is None:
        return
    extra: dict[str, Any] = {}
    if scratch is not None and request is not None:
        try:
            _write_scratch_diagnostics(scratch, request, code, message)
            extra["diagnostics_dir"] = str(scratch.resolve())
            recognized = scratch / "recognized.txt"
            if recognized.exists() and recognized.is_file() and not _is_reparse_or_link(recognized):
                extra["recognized_text_path"] = str(recognized.resolve())
                state_path = scratch / "qwen-recognition.json"
                if state_path.is_file() and not _is_reparse_or_link(state_path):
                    from .qwen_pipeline import validate_records
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    if state.get("complete") is True:
                        validate_records(state["records"], state["total_samples"])
                        extra["recognition_complete"] = True
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, SpeechError):
            pass
    if cancelled:
        emitter.emit("cancelled", **extra)
    else:
        emitter.emit("error", code=code, message=message, **extra)


def run_worker(request_path: str | Path, stop_file: str | Path) -> int:
    emitter: _Emitter | None = None
    request: SpeechJobRequest | None = None
    scratch: Path | None = None
    wav_path: Path | None = None
    try:
        request = read_request(request_path)
        emitter = _Emitter(request.job_id)
        emitter.emit("started")
        _, scratch, stop_file = _validate_owned_job_context(
            request_path, stop_file, request
        )
        _check_cancelled(stop_file)
        _validate_text_identity(request)
        media_path = _validate_media_identity(request)
        _record_scratch_owner(scratch, request)
        if request.automation.get("require_start_gate") is True:
            deadline = time.monotonic() + 30
            while not (scratch / "start.flag").is_file():
                _check_cancelled(stop_file)
                if time.monotonic() >= deadline:
                    raise SpeechError("worker_start_failed", "语音进程未取得进程树管理权限，任务未启动。")
                time.sleep(0.05)

        emitter.emit("stage", stage="preflight")
        revisions, runtime_paths, runtime_digests, model_paths = _preflight_request(request)
        request = replace(request, **model_paths)
        ffmpeg_path, ffprobe_path = _resolve_ffmpeg_tools(request)

        _check_cancelled(stop_file)
        wav_path = scratch / "speech-decoded.wav"
        emitter.emit("stage", stage="decoding")
        audio_info, media_timing = decode_audio_track(
            ffmpeg_path,
            ffprobe_path,
            media_path,
            request.audio_track,
            wav_path,
            cancelled=lambda: Path(stop_file).exists(),
        )
        if audio_info.sample_count <= 0:
            raise SpeechError("audio_empty", "The selected audio track contains no samples.")
        request_automation = thaw_json(request.automation)
        request_automation["audio_mapping"] = {
            "selected_stream_index": media_timing.selected_stream_index,
            "audio_stream_count": media_timing.audio_stream_count,
            "audio_stream_start": media_timing.audio_stream_start,
            "media_origin": media_timing.media_origin,
            "audio_offset_seconds": media_timing.audio_offset,
            "origin_kind": media_timing.origin_kind,
        }
        request_automation["audio_stream_start"] = media_timing.audio_stream_start
        request_automation["media_origin"] = media_timing.media_origin
        request_automation["audio_origin_kind"] = media_timing.origin_kind
        request = replace(request, automation=request_automation)

        _check_cancelled(stop_file)
        emitter.emit("stage", stage="inference")
        result = _process_request(
            request,
            media_path,
            audio_info,
            media_timing.audio_offset,
            wav_path,
            scratch,
            stop_file,
            emitter,
            revisions,
            runtime_paths,
            runtime_digests,
        )
        _check_cancelled(stop_file)
        _validate_media_identity(request)
        _validate_text_identity(request)
        emitter.emit("stage", stage="publish")
        output = publish_result(
            request,
            result,
            cancelled=lambda: Path(stop_file).exists(),
            owner_manifest=scratch / "speech-worker-owner.json",
        )
        emitter.emit("result", outputs=[str(output.resolve())])
        return 0
    except SpeechCancelled:
        _emit_failure(
            emitter,
            scratch,
            request,
            code="cancelled",
            message="Speech processing was cancelled.",
            cancelled=True,
        )
        return 3
    except SpeechError as error:
        _emit_failure(
            emitter,
            scratch,
            request,
            code=error.code,
            message=error.message,
        )
        return 2
    except BaseException:
        _emit_failure(
            emitter,
            scratch,
            request,
            code="worker_failed",
            message="The speech worker failed.",
        )
        return 2
    finally:
        if wav_path is not None:
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass
