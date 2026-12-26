"""Single-runtime inference subprocess for one Qwen stage."""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any


_STAGE_KEYS = frozenset(
    {
        "schema_version",
        "stage",
        "job_id",
        "profile_id",
        "runtime_directory",
        "model_directory",
        "aligner_directory",
        "audio_path",
        "output_path",
        "progress_path",
        "stop_file",
        "request",
        "duration",
        "cues",
        "windows",
        "transcriptions",
        "fingerprint",
        "aligned",
    }
)


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _add_project_source_path() -> None:
    global __package__
    project_root = str(_project_root())
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    sys.dont_write_bytecode = True
    sys.path.insert(0, project_root)
    __package__ = "subforge_app.speech"


def _load_json(path: str | Path) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("inference stage request is unreadable") from error
    if not isinstance(value, dict) or set(value) - _STAGE_KEYS:
        raise ValueError("inference stage request contains unknown fields")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported inference stage schema")
    for key in ("stage", "job_id", "profile_id", "runtime_directory", "audio_path", "output_path"):
        if not isinstance(value.get(key), str) or not value[key]:
            raise ValueError(f"inference stage request is missing {key}")
    if not isinstance(value.get("request"), dict):
        raise ValueError("inference stage request has no frozen job request")
    if value.get("cues", []) is not None and not isinstance(value.get("cues", []), list):
        raise ValueError("inference stage cues must be a list")
    if value.get("windows", []) is not None and not isinstance(value.get("windows", []), list):
        raise ValueError("inference stage windows must be a list")
    if value.get("transcriptions", []) is not None and not isinstance(
        value.get("transcriptions", []), list
    ):
        raise ValueError("inference stage transcriptions must be a list")
    if value["stage"] in {"qwen_transcribe", "qwen_locate_text", "qwen_align_transcriptions"}:
        fingerprint = value.get("fingerprint")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(character not in "0123456789abcdef" for character in fingerprint):
            raise ValueError("inference stage checkpoint identity is invalid")
        if not isinstance(value.get("aligned", {}), dict):
            raise ValueError("inference stage aligned checkpoints are invalid")
    return value


def _validate_request_payload(payload: dict[str, Any]):
    from .contracts import SourceCue, SpeechJobRequest

    expected = {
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
    if set(payload) != expected:
        raise ValueError("inference stage job request fields do not match the frozen schema")
    cues = payload.get("source_cues")
    if not isinstance(cues, list):
        raise ValueError("inference stage source cues are invalid")
    source_cues = []
    for cue in cues:
        if not isinstance(cue, dict) or set(cue) != {"cue_id", "text", "start", "end"}:
            raise ValueError("inference stage source cue fields are invalid")
        source_cues.append(SourceCue(**cue))
    values = dict(payload)
    values["source_cues"] = tuple(source_cues)
    return SpeechJobRequest(**values)


def _cue_payload(cue: Any) -> dict[str, Any]:
    if isinstance(cue, dict):
        if set(cue) != {"cue_id", "text", "start", "end"}:
            raise ValueError("inference stage source cue fields are invalid")
        return cue
    return {
        "cue_id": cue.cue_id,
        "text": cue.text,
        "start": cue.start,
        "end": cue.end,
    }


def _unit_payload(unit: Any) -> dict[str, Any]:
    return {
        "text": unit.text,
        "start": unit.start,
        "end": unit.end,
        "char_start": unit.char_start,
        "char_end": unit.char_end,
        "cue_id": unit.cue_id,
        "window_index": unit.window_index,
    }


def _window_payload(window: Any) -> dict[str, Any]:
    return {
        "index": window.index,
        "start_sample": window.start_sample,
        "end_sample": window.end_sample,
        "sample_rate": window.sample_rate,
        "cues": [_cue_payload(cue) for cue in window.cues],
    }


def _window_from_payload(payload: dict[str, Any]):
    from .contracts import AudioWindow, SourceCue

    if not isinstance(payload, dict) or set(payload) != {
        "index",
        "start_sample",
        "end_sample",
        "sample_rate",
        "cues",
    }:
        raise ValueError("inference stage audio window fields are invalid")
    cues = tuple(SourceCue(**cue) for cue in payload["cues"])
    return AudioWindow(
        index=payload["index"],
        start_sample=payload["start_sample"],
        end_sample=payload["end_sample"],
        sample_rate=payload["sample_rate"],
        cues=cues,
    )


def _emit_progress(config: dict[str, Any], stage: str, current: int, total: int, **extra) -> None:
    progress_path = config.get("progress_path")
    if not progress_path:
        return
    record = {"stage": stage, "current": current, "total": total, **extra}
    with Path(progress_path).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()


def _cancelled(config: dict[str, Any]) -> bool:
    marker = config.get("stop_file")
    return bool(marker and Path(marker).exists())


def _prepare_runtime(config: dict[str, Any]) -> Path:
    from .runtime import validate_runtime_directory

    profile_id = config["profile_id"]
    runtime_path = validate_runtime_directory(profile_id, config["runtime_directory"])
    runtime_path = Path(runtime_path).resolve(strict=True)
    if not runtime_path.is_dir():
        raise ValueError("validated runtime path is not a directory")
    # The only non-application path added is the runtime explicitly validated
    # for this stage. -S keeps its .pth files inert.
    if str(runtime_path) not in sys.path:
        sys.path.append(str(runtime_path))
    if os.name == "nt":
        torch_dll = runtime_path / "torch" / "lib"
        if torch_dll.is_dir() and callable(getattr(os, "add_dll_directory", None)):
            _DLL_HANDLES.append(os.add_dll_directory(str(torch_dll)))
    return runtime_path


_DLL_HANDLES: list[Any] = []


def _run_stage(config: dict[str, Any]) -> dict[str, Any]:
    from .audio import read_window_samples
    from .contracts import SpeechCancelled, SpeechError

    request = _validate_request_payload(config["request"])
    if _cancelled(config):
        raise SpeechCancelled()
    _prepare_runtime(config)
    stage = config["stage"]
    audio_path = config["audio_path"]

    if stage in {"qwen_transcribe", "qwen_locate_text"}:
        from .adapters.qwen import QwenASRAdapter
        from .qwen_pipeline import recognize

        windows = tuple(_window_from_payload(item) for item in config["windows"])
        adapter = QwenASRAdapter(
            request.model_directory,
            inference_options=request.automation.get("qwen_inference", {}),
        )
        records = recognize(
            adapter, Path(audio_path), windows, context=request.context, language=request.language,
            inference=request.automation.get("qwen_inference", {}), read_samples=read_window_samples,
            cancelled=lambda: _cancelled(config),
            progress=lambda stage, current, total, **extra: _emit_progress(config, stage, current, total, **extra),
            checkpoint=Path(config["output_path"]).parent / "qwen-recognition.json",
            fingerprint=config["fingerprint"],
        )
        return {"transcriptions": records}

    if stage == "qwen_align_transcriptions":
        from .adapters.qwen import QwenForcedAlignerAdapter
        from .qwen_pipeline import align_records

        windows = align_records(
            lambda: QwenForcedAlignerAdapter(request.aligner_directory), Path(audio_path),
            config["transcriptions"], read_samples=read_window_samples,
            cancelled=lambda: _cancelled(config),
            progress=lambda stage, current, total, **extra: _emit_progress(config, stage, current, total, **extra),
            checkpoint=Path(config["output_path"]).parent / "qwen-alignment.json",
            fingerprint=config["fingerprint"], cached=config.get("aligned", {}),
        )
        return {"windows": windows}

    if stage == "qwen_align_cues":
        from .adapters.qwen import QWEN_ALIGN_LANGUAGES, QwenForcedAlignerAdapter
        from .windowing import plan_cue_windows

        if not request.language or request.language not in QWEN_ALIGN_LANGUAGES:
            raise SpeechError(
                "unsupported_language",
                "Choose a supported language before using the Qwen forced aligner.",
            )
        cues = tuple(_cue_payload(cue) for cue in config["cues"])
        from .contracts import SourceCue

        source_cues = tuple(SourceCue(**cue) for cue in cues)
        try:
            windows = (
                tuple(_window_from_payload(item) for item in config["windows"])
                if config.get("windows") else plan_cue_windows(source_cues, config["duration"], 180)
            )
        except ValueError as error:
            code = "audio_window_limit" if "duration" in str(error).casefold() or "window" in str(error).casefold() else "invalid_source_cues"
            raise SpeechError(code, "The source cues do not fit valid Qwen alignment windows.") from error
        adapter = QwenForcedAlignerAdapter(request.aligner_directory)
        results: list[dict[str, Any]] = []
        for position, window in enumerate(windows, start=1):
            if _cancelled(config):
                raise SpeechCancelled()
            samples = read_window_samples(audio_path, window)
            transcript = "\n".join(cue.text for cue in window.cues)
            units = adapter.align((samples, window.sample_rate), transcript, request.language)
            results.append(
                {
                    "window": _window_payload(window),
                    "units": [_unit_payload(unit) for unit in units],
                }
            )
            _emit_progress(config, "alignment", position, len(windows))
            if _cancelled(config):
                raise SpeechCancelled()
        return {
            "windows": results,
            "diagnostics": [],
            "provenance": {"window_strategy": "application_cue_windows_180_seconds"},
        }


    raise ValueError("unknown inference stage")


def _write_result(path: str | Path, result: dict[str, Any]) -> None:
    destination = Path(path)
    temporary = destination.with_name(f".{destination.name}.tmp")
    payload = json.dumps(
        result, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, destination)


def _classify_stage_error(error: BaseException, stage: str) -> tuple[str, str, bool]:
    from .contracts import SpeechCancelled, SpeechError
    from .runtime import SpeechRuntimeError

    if isinstance(error, SpeechCancelled):
        return "cancelled", "Speech processing was cancelled.", True
    if isinstance(error, SpeechError):
        return error.code, error.message, False
    if isinstance(error, SpeechRuntimeError):
        return (
            "runtime_invalid",
            "The selected speech runtime failed its local integrity check.",
            False,
        )
    error_name = type(error).__name__
    message = str(error).casefold()
    if "outofmemory" in error_name.casefold() or "cuda out of memory" in message:
        return (
            "gpu_out_of_memory",
            f"The selected model ran out of GPU memory during {stage}.",
            False,
        )
    if any(
        marker in message
        for marker in (
            "not compiled with cuda",
            "no cuda-capable device",
            "driver version is insufficient",
            "cuda error",
            "cuda initialization",
            "device capability",
            "unsupported device",
            "bfloat16",
            "bf16",
            "cuda driver",
        )
    ):
        return (
            "gpu_profile_unavailable",
            f"The selected GPU profile is unavailable during {stage}.",
            False,
        )
    if isinstance(error, (ImportError, ModuleNotFoundError)):
        return (
            "runtime_incomplete",
            f"The selected speech runtime is missing a dependency required for {stage}.",
            False,
        )
    if isinstance(error, AttributeError):
        return (
            "runtime_incompatible",
            f"The selected speech runtime does not match the required interface for {stage}.",
            False,
        )
    return (
        "inference_stage_failed",
        f"Speech {stage} failed ({error_name}).",
        False,
    )


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        return 2
    _add_project_source_path()
    try:
        config = _load_json(arguments[0])
        result_path = config["output_path"]
        with contextlib.redirect_stdout(sys.stderr):
            result = _run_stage(config)
        if _cancelled(config):
            from .contracts import SpeechCancelled

            raise SpeechCancelled()
        _write_result(result_path, result)
        return 0
    except BaseException as error:
        try:
            stage = config.get("stage", "inference")
        except UnboundLocalError:
            stage = "inference"
        code, message, cancelled = _classify_stage_error(error, stage)
        try:
            Path(arguments[0]).with_suffix(".error").write_text(
                json.dumps(
                    {
                        "code": code,
                        "message": message,
                        "cancelled": cancelled,
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
        return 3 if cancelled else 1


if __name__ == "__main__":
    raise SystemExit(main())
