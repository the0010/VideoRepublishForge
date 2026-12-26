"""Frozen speech-job preparation shared by the Qt page and the WinUI speech domain.

Everything here is plain Python: it resolves and leases the installed models and
runtimes, freezes the request and writes ``request.json`` into a per-job work
directory. It imports no Qt. The Qt ``WhisperTranscribePage`` keeps thin static
wrappers that call :func:`prepare_speech_job` with its own (patchable) helpers, so
its behaviour and tests do not change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from subforge_app.speech.contracts import SourceCue, SpeechJobRequest, thaw_json
from subforge_app.speech.registry import qwen_language
from subforge_app.srt_parser import parse_with_diagnostics

logger = logging.getLogger(__name__)


def input_key(path: str) -> str:
    """De-duplication key of an input path: ``normcase(abspath(...))``."""
    return os.path.normcase(os.path.abspath(path))


def speech_timestamp_seconds(value: str) -> float:
    match = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})", str(value).strip())
    if match is None:
        raise ValueError(f"字幕时间格式无效：{value!r}")
    hours, minutes, seconds, millis = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis.ljust(3, "0")) / 1000


def speech_request_payload(request: SpeechJobRequest) -> dict:
    return {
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
            {"cue_id": cue.cue_id, "text": cue.text, "start": cue.start, "end": cue.end}
            for cue in request.source_cues
        ],
        "runtime_lock_digest": request.runtime_lock_digest,
        "model_revision": request.model_revision,
        "aligner_revision": request.aligner_revision,
        "automation": thaw_json(request.automation),
    }


def speech_model_revision(model_id: str, model_directory: str) -> str:
    from subforge_app.components.speech_models import resolved_model_revision

    return resolved_model_revision(model_id, model_directory)


def speech_text_digest(text: str, source_cues: tuple[SourceCue, ...]) -> str:
    if source_cues:
        source = [
            {"cue_id": cue.cue_id, "text": cue.text, "start": float(cue.start), "end": float(cue.end)}
            for cue in source_cues
        ]
        content = json.dumps(source, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    else:
        content = text.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def speech_cues_from_srt(path: str) -> tuple[SourceCue, ...]:
    subtitles, diagnostics = parse_with_diagnostics(path)
    if diagnostics or not subtitles:
        raise ValueError("Whisper 的原始 SRT 无法完整解析，已保留该文件供手动检查")
    return tuple(
        SourceCue(
            str(subtitle.id),
            subtitle.text,
            speech_timestamp_seconds(subtitle.start),
            speech_timestamp_seconds(subtitle.end),
        )
        for subtitle in subtitles
    )


def freeze_alignment_locator(settings: dict, leases: list) -> dict:
    """Freeze an installed ASR model for long text; short jobs need only the aligner."""
    from subforge_app.components.package_leases import acquire_package_lease
    from subforge_app.components.speech_models import resolve_speech_model, resolved_model_revision

    qwen = settings.get("qwen3_asr", {})
    model_id = qwen.get("model_id", "qwen3-asr-0.6b")
    try:
        root = resolve_speech_model(model_id, user_override=qwen.get("model_directory_override", ""))
        revision = resolved_model_revision(model_id, root)
        lease = acquire_package_lease(root, owner_pid=os.getpid())
    except (ValueError, OSError):
        # Missing locator is reported only if decoded audio needs it. Never
        # choose a different model or download a dependency implicitly.
        return {}
    leases.append(lease)
    return {"model_id": model_id, "model_directory": str(Path(root).resolve()),
            "model_revision": revision, "context": str(qwen.get("context") or "")}


def prepare_speech_job(
    input_path: str,
    snapshot: dict,
    settings_snapshot: dict,
    source_srt: str,
    task_override: str | None,
    *,
    work_root: str | os.PathLike[str],
    freeze_locator: Callable[[dict, list], dict] = freeze_alignment_locator,
    cues_from_srt: Callable[[str], tuple[SourceCue, ...]] = speech_cues_from_srt,
    model_revision: Callable[[str, str], str] = speech_model_revision,
    text_digest: Callable[[str, tuple[SourceCue, ...]], str] = speech_text_digest,
    request_payload: Callable[[SpeechJobRequest], dict] = speech_request_payload,
) -> dict:
    """Build the frozen request without reading or updating any widget."""
    settings = snapshot.get("settings", {})
    settings = settings if isinstance(settings, dict) else {}
    inputs = snapshot.get("inputs", {})
    inputs = deepcopy(inputs) if isinstance(inputs, dict) else {}
    paired = inputs.pop("text_inputs", {}).get(input_key(input_path))
    if paired:
        inputs.update(paired)
    alignments = settings.get("alignment_by_engine", {})
    engine = str(settings.get("selected_engine") or "whisper_cpp")
    aligner = str(alignments.get(engine, "none")) if isinstance(alignments, dict) else "none"
    task_type = task_override or str(settings.get("task_type") or "transcribe")
    if source_srt:
        inputs["text_path"] = str(Path(source_srt).resolve())
        inputs["source_cues"] = ()
        inputs["text"] = ""

    job_id = uuid.uuid4().hex
    work_dir = Path(work_root) / job_id
    leases = []
    try:
        if source_srt:
            inputs["source_cues"] = cues_from_srt(source_srt)
            inputs["text"] = "\n".join(cue.text for cue in inputs["source_cues"])
        media = Path(input_path).expanduser().resolve(strict=True)
        if not media.is_file():
            raise ValueError("媒体文件不存在")
        media_stat = media.stat()
        output_dir = Path(
            settings_snapshot.get("output") or media.parent
        ).expanduser().resolve(strict=True)
        if not output_dir.is_dir():
            raise ValueError("输出目录不可用")

        model_id = ""
        model_directory = ""
        model_revision_value = ""
        aligner_model_id = {
            "qwen3_forced_aligner": "qwen3-forced-aligner-0.6b",
        }.get(aligner, "")
        aligner_directory = ""
        aligner_revision = ""
        runtime_directory = ""
        alignment_runtime_directory = ""
        runtime_profiles: list[str] = []
        runtime_paths: dict[str, str] = {}
        runtime_digests: dict[str, str] = {}

        from subforge_app.components.package_leases import acquire_package_lease
        from subforge_app.components.speech_models import (
            resolve_speech_model,
        )
        from subforge_app.speech.runtime import (
            resolve_runtime,
            runtime_lock_digest,
            validate_runtime_directory,
        )

        if task_type == "transcribe" and engine == "qwen3_asr":
            qwen_settings = settings.get("qwen3_asr", {})
            qwen_settings = qwen_settings if isinstance(qwen_settings, dict) else {}
            model_id = str(qwen_settings.get("model_id") or "")
            model_directory_path = resolve_speech_model(
                model_id,
                user_override=str(qwen_settings.get("model_directory_override") or ""),
            )
            model_directory = str(Path(model_directory_path).resolve(strict=True))
            leases.append(acquire_package_lease(model_directory, owner_pid=os.getpid()))
            model_revision_value = model_revision(model_id, model_directory)
            profile_id = str(qwen_settings.get("runtime_profile") or "qwen-transformers-4.57.6")
            runtime_path = resolve_runtime(profile_id)
            runtime_directory = str(Path(runtime_path).resolve(strict=True))
            leases.append(acquire_package_lease(runtime_directory, owner_pid=os.getpid()))
            validate_runtime_directory(profile_id, runtime_directory)
            runtime_profiles.append(profile_id)
            runtime_paths[profile_id] = runtime_directory
            runtime_digests[profile_id] = runtime_lock_digest(profile_id)

        if aligner != "none":
            aligner_settings = settings.get(aligner, {})
            aligner_settings = aligner_settings if isinstance(aligner_settings, dict) else {}
            aligner_directory_path = resolve_speech_model(
                aligner_model_id,
                user_override=str(aligner_settings.get("model_directory_override") or ""),
            )
            aligner_directory = str(Path(aligner_directory_path).resolve(strict=True))
            leases.append(acquire_package_lease(aligner_directory, owner_pid=os.getpid()))
            aligner_revision = model_revision(aligner_model_id, aligner_directory)
            if aligner == "qwen3_forced_aligner" and task_type == "transcribe" and engine == "qwen3_asr":
                profile_id = str(
                    settings.get("qwen3_asr", {}).get("runtime_profile", "qwen-transformers-4.57.6")
                )
                runtime_path = runtime_directory
            else:
                profile_id = str(
                    settings.get("qwen3_asr", {}).get("runtime_profile", "qwen-transformers-4.57.6")
                )
                runtime_path = str(Path(resolve_runtime(profile_id)).resolve(strict=True))
                if profile_id not in runtime_digests:
                    leases.append(acquire_package_lease(runtime_path, owner_pid=os.getpid()))
                validate_runtime_directory(profile_id, runtime_path)
                if profile_id not in runtime_digests:
                    runtime_profiles.append(profile_id)
                    runtime_paths[profile_id] = runtime_path
                    runtime_digests[profile_id] = runtime_lock_digest(profile_id)
            alignment_runtime_directory = runtime_path

        if task_type == "align":
            model_id = aligner_model_id
            model_directory = aligner_directory
            model_revision_value = ""

        text_path = str(inputs.get("text_path") or "")
        text = str(inputs.get("text") or "")
        source_cues = tuple(inputs.get("source_cues") or ())
        if source_srt:
            text_path = str(Path(source_srt).resolve(strict=True))
        elif text_path and Path(text_path).suffix.lower() == ".txt":
            # The complete TXT content is already frozen in request.text.
            # A worker must never reread a user's live text file.
            text_path = ""

        language = None
        context = ""
        if task_type == "transcribe" and engine == "qwen3_asr":
            qwen_settings = settings.get("qwen3_asr", {})
            qwen_settings = qwen_settings if isinstance(qwen_settings, dict) else {}
            language = qwen_settings.get("language")
            context = str(qwen_settings.get("context") or "")
        elif aligner == "qwen3_forced_aligner":
            aligner_settings = settings.get("qwen3_forced_aligner", {})
            aligner_settings = aligner_settings if isinstance(aligner_settings, dict) else {}
            language = qwen_language(aligner_settings.get("language"), required=True)

        output_format = "srt" if source_srt else str(snapshot.get("output_format") or "")
        if task_type == "transcribe" and engine == "qwen3_asr":
            qwen_settings = settings.get("qwen3_asr", {})
            qwen_settings = qwen_settings if isinstance(qwen_settings, dict) else {}
            output_format = str(qwen_settings.get("output_format") or output_format)
        elif task_type == "transcribe" and engine == "whisper_cpp":
            output_format = "srt"
        if not output_format:
            raise ValueError("未选择语音输出格式")

        automation = {
            "media_identity": {
                "size": int(media_stat.st_size),
                "mtime_ns": int(media_stat.st_mtime_ns),
                "path": str(media),
            },
            "ffmpeg_path": str(snapshot.get("ffmpeg_path") or ""),
            "auto_translate_results": bool(snapshot.get("auto_translate_results", True)),
            "runtime_lock_digests": dict(runtime_digests),
        }
        if (task_type == "transcribe" and engine == "qwen3_asr") or task_type == "align":
            automation["qwen_inference"] = {
                key: settings["qwen3_asr"][key]
                for key in ("max_inference_batch_size", "max_new_tokens")
                if settings["qwen3_asr"].get(key) is not None
            }
            automation["qwen_windowing"] = deepcopy(settings["qwen3_asr"].get("windowing", {"target_seconds": 20, "max_seconds": 30}))
            automation["qwen_cue_grouping"] = deepcopy(settings["qwen3_asr"].get("cue_grouping", {"line_chars": 42, "max_chars": 84, "pause_ms": 600}))
        resume_id = inputs.get("qwen_resume_jobs", {}).get(input_key(input_path))
        if resume_id and task_type == "transcribe" and engine == "qwen3_asr":
            automation["qwen_resume_job_id"] = resume_id
        automation["require_start_gate"] = True
        if task_type == "align":
            automation["alignment_locator"] = freeze_locator(settings, leases)
        if source_cues or text:
            automation["text_sha256"] = text_digest(text, source_cues)
        request = SpeechJobRequest(
            job_id=job_id,
            media_path=str(media),
            task_type=task_type,
            engine=engine,
            model_id=model_id,
            aligner=aligner,
            language=language,
            context=context,
            model_directory=model_directory,
            aligner_directory=aligner_directory,
            runtime_directory=runtime_directory,
            alignment_runtime_directory=alignment_runtime_directory,
            text_path=text_path,
            text=text,
            output_directory=str(output_dir),
            output_format=output_format,
            audio_track=int(inputs.get("audio_track", 0)),
            source_cues=source_cues,
            runtime_lock_digest=(runtime_digests[runtime_profiles[0]] if runtime_profiles else ""),
            model_revision=model_revision_value,
            aligner_revision=aligner_revision,
            automation=automation,
        )

        work_dir.mkdir(parents=True, exist_ok=False)
        request_path = work_dir / "request.json"
        payload = {"schema_version": 1, **request_payload(request)}
        request_path.write_text(
            json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
            encoding="utf-8",
        )
        return {"request": request, "work_dir": work_dir, "leases": leases, "inputs": inputs}
    except Exception:
        for lease in reversed(leases):
            try:
                lease.release()
            except Exception:
                logger.exception("Failed to release failed speech preflight lease")
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def validate_speech_result_path(
    output_path: object,
    request: SpeechJobRequest,
    output_dir: str,
    base_output: str = "",
) -> str:
    """Check a worker's reported result against the frozen output target.

    Returns the resolved committed path or raises ``ValueError`` with a short reason.
    Mirrors the checks the Qt page makes on the ``result`` event.
    """
    if not isinstance(output_path, str) or not os.path.isabs(output_path):
        raise ValueError("speech result output path is not absolute")
    try:
        candidate = Path(output_path).resolve(strict=True)
        target_parent = Path(output_dir).resolve(strict=True)
        target_stem = Path(request.media_path).stem
    except (OSError, RuntimeError, ValueError):
        raise ValueError("speech result output is unavailable") from None
    expected_extension = "." + request.output_format.casefold()
    if request.task_type == "align" and request.aligner == "qwen3_forced_aligner":
        target_suffix = "qwen3-aligned"
    elif request.engine == "qwen3_asr":
        target_suffix = request.model_id
    else:
        target_suffix = "speech-result"
    expected_base = f"{target_stem}.{target_suffix}"
    candidate_base = candidate.name[: -len(expected_extension)] if candidate.name.casefold().endswith(expected_extension) else ""
    expected_name = candidate_base == expected_base or bool(
        re.fullmatch(re.escape(expected_base) + r"_\d+", candidate_base)
    )
    if (not candidate.is_file() or candidate.parent != target_parent
            or candidate.suffix.casefold() != expected_extension or not expected_name):
        raise ValueError("speech result is outside the frozen output target")
    for protected, reason in ((request.text_path, "its source text"), (base_output, "the retained base SRT")):
        if not protected:
            continue
        try:
            if candidate == Path(protected).resolve(strict=False):
                raise ValueError(f"speech result would replace {reason}")
        except (OSError, RuntimeError):
            raise ValueError("speech protected path is invalid") from None
    return str(candidate)


def build_whisper_args(
    snapshot: dict,
    input_path: str,
    job_token: str | None = None,
    params_file: str | None = None,
    scratch_dir: str | None = None,
) -> list[str]:
    """Command-line arguments of the ``whisper_transcribe.py`` shim for one input."""
    from whisper_transcribe.config import DEFAULT_VAD as default_vad

    cli = snapshot.get("whisper_cli", {})
    vad = snapshot.get("vad", {})
    repair = snapshot.get("timestamp_repair", {})
    args = ["--input", input_path, "--backend", snapshot.get("backend", "auto")]
    if job_token:
        args += ["--job-token", job_token]
    if params_file:
        args += ["--params-file", params_file]
    if scratch_dir:
        args += ["--scratch-dir", scratch_dir]
    out_dir = snapshot.get("output", "")
    if out_dir:
        args += ["--output", out_dir]
    for key in ("model", "language"):
        value = cli.get(key, "")
        if value:
            args += [f"--{key}", value]
    if cli.get("translate"):
        args.append("--translate")
    if cli.get("no_gpu"):
        args.append("--no-gpu")
    args += ["--format", cli.get("output_format", "srt")]
    args += [
        f"--vad-enabled={str(vad.get('enabled', True)).lower()}",
        f"--vad-threshold={vad.get('threshold', default_vad['threshold'])}",
        f"--vad-model={vad.get('model', '')}",
        f"--vad-min-speech-duration-ms={vad.get('min_speech_duration_ms', default_vad['min_speech_duration_ms'])}",
        f"--vad-min-silence-duration-ms={vad.get('min_silence_duration_ms', default_vad['min_silence_duration_ms'])}",
        f"--vad-max-speech-duration-s={vad.get('max_speech_duration_s', default_vad['max_speech_duration_s'])}",
        f"--vad-speech-pad-ms={vad.get('speech_pad_ms', default_vad['speech_pad_ms'])}",
        f"--vad-samples-overlap={vad.get('samples_overlap', default_vad['samples_overlap'])}",
        f"--repair-enabled={str(repair.get('enabled', True)).lower()}",
        f"--repair-min-duration-ms={repair.get('min_duration_ms', 800)}",
        f"--repair-max-duration-ratio={repair.get('max_duration_ratio', 2.0)}",
    ]
    return args


def resolve_existing_output(
    out_path: str,
    input_path: str,
    started_at: float,
    *,
    output_dir: str | None,
    fmt: str | None,
) -> str:
    """Find the file a legacy Whisper run produced.

    Prefers the path the shim printed; falls back to the newest ``<stem>[_n].<ext>`` in the
    output directory that is not older than the run.
    """
    from whisper_transcribe.config import OUTPUT_FORMAT_EXTENSIONS

    if out_path and os.path.isfile(out_path):
        return str(Path(out_path).resolve())
    if not input_path:
        return ""
    media = Path(input_path)
    directory = Path(output_dir) if output_dir else media.parent
    if not directory.is_dir():
        return ""
    resolved_fmt = fmt or "srt"
    extension = OUTPUT_FORMAT_EXTENSIONS.get(resolved_fmt, f".{resolved_fmt}")
    candidates = []
    for path in directory.glob(f"*{extension}"):
        if path.stem == media.stem or path.stem.startswith(f"{media.stem}_"):
            try:
                if path.stat().st_mtime >= started_at - 2:
                    candidates.append(path)
            except OSError:
                pass
    if not candidates:
        return ""
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return str(candidates[0].resolve())
