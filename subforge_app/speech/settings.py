"""Strict, Whisper-independent normalization for speech backend preferences."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from .registry import (
    ALIGNER_IDS,
    ENGINE_IDS,
    QWEN_ALIGNER_LANGUAGES,
    QWEN_ASR_LANGUAGES,
)


_OUTPUT_FORMATS = ("srt", "vtt", "lrc", "json", "csv", "txt")
_SCHEMA_VERSION = 1
# Default of Qwen3ASRModel.from_pretrained in the pinned qwen-asr runtime.
QWEN_DEFAULT_MAX_NEW_TOKENS = 512
QWEN_WINDOW_DEFAULTS = {"target_seconds": 20, "max_seconds": 30}
QWEN_CUE_DEFAULTS = {"line_chars": 42, "max_chars": 84, "pause_ms": 600}


def qwen_window_options(value: Any = None) -> dict[str, int]:
    raw = {} if value is None else value
    if not isinstance(raw, Mapping) or set(raw) - set(QWEN_WINDOW_DEFAULTS):
        raise ValueError("Invalid Qwen window policy")
    result = {**QWEN_WINDOW_DEFAULTS, **raw}
    if any(type(number) is not int for number in result.values()) or not (
        1 <= result["target_seconds"] <= result["max_seconds"] <= 30
    ):
        raise ValueError("Qwen windows require 1 <= target <= maximum <= 30 seconds")
    return result


def qwen_cue_options(value: Any = None) -> dict[str, int]:
    raw = {} if value is None else value
    if not isinstance(raw, Mapping) or set(raw) - set(QWEN_CUE_DEFAULTS):
        raise ValueError("Invalid Qwen cue policy")
    result = {**QWEN_CUE_DEFAULTS, **raw}
    if any(type(number) is not int for number in result.values()) or not (
        10 <= result["line_chars"] <= result["max_chars"] <= 240
        and 100 <= result["pause_ms"] <= 5000
    ):
        raise ValueError("Invalid Qwen cue limits")
    return result


def qwen_inference_options(value: Any) -> dict[str, int]:
    """Validate a frozen request without silently changing inference options."""
    if not isinstance(value, Mapping) or set(value) - {"max_inference_batch_size", "max_new_tokens"}:
        raise ValueError("Invalid Qwen inference parameters")
    result = {}
    for key, number in value.items():
        maximum = 1024 if key == "max_inference_batch_size" else 32768
        if type(number) is not int or not 1 <= number <= maximum:
            raise ValueError(f"Invalid Qwen {key}")
        result[key] = number
    return result


def default_speech_settings() -> dict[str, Any]:
    """Return only reusable, non-session speech preferences."""

    return {
        "schema_version": _SCHEMA_VERSION,
        "task_type": "transcribe",
        "selected_engine": "whisper_cpp",
        "selected_engine_status": "available",
        "alignment_by_engine": {
            "whisper_cpp": "none",
            "qwen3_asr": "qwen3_forced_aligner",
        },
        "qwen3_asr": {
            "model_id": "qwen3-asr-0.6b",
            "model_directory_override": "",
            "language": None,
            "context": "",
            "max_inference_batch_size": None,
            "max_new_tokens": QWEN_DEFAULT_MAX_NEW_TOKENS,
            "windowing": dict(QWEN_WINDOW_DEFAULTS),
            "cue_grouping": dict(QWEN_CUE_DEFAULTS),
            "inference_profile": "official-defaults",
            "runtime_profile": "qwen-transformers-4.57.6",
            "output_format": "srt",
            "output_format_by_mode": {"text": "txt", "timed": "srt"},
        },
        "qwen3_forced_aligner": {
            "model_directory_override": "",
            "language": "",
        },
        "new_backend_max_gpu_jobs": 1,
        "online_subtitle_timing": "original",
        "cue_grouping": "source-cues-or-punctuation",
        "enhancements": {"enabled": False},
    }


def _safe_path(value: Any, default: str = "") -> str:
    if not isinstance(value, str) or "\x00" in value:
        return default
    return value.strip()


def _safe_text(value: Any, default: str = "") -> str:
    if not isinstance(value, str) or "\x00" in value:
        return default
    return value


def _language(value: Any, supported: tuple[str, ...], default: Any) -> Any:
    if value is None and default is None:
        return None
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text or text.casefold() == "auto":
        return None if default is None else default
    for language in supported:
        if language.casefold() == text.casefold():
            return language
    return default


def normalize_speech_settings(value: Any) -> dict[str, Any]:
    """Normalize the new speech group without invoking Whisper parameter code.

    Unknown selected engine IDs are kept verbatim and surfaced through an
    explicit unavailable status. This lets a newer setting survive a downgrade
    without silently selecting Whisper.
    """

    defaults = default_speech_settings()
    raw = value if isinstance(value, Mapping) else {}
    result = deepcopy(defaults)

    raw_version = raw.get("schema_version", _SCHEMA_VERSION)
    if isinstance(raw_version, int) and not isinstance(raw_version, bool) and raw_version > 0:
        result["schema_version"] = min(raw_version, _SCHEMA_VERSION)

    # Alignment is an internal stage chosen from a task's paired text input.
    # Old global alignment mode must not change subsequent video imports.
    result["task_type"] = "transcribe"

    selected_engine = raw.get("selected_engine")
    if isinstance(selected_engine, str) and selected_engine.strip() and "\x00" not in selected_engine:
        result["selected_engine"] = selected_engine.strip()
    result["selected_engine_status"] = (
        "available" if result["selected_engine"] in ENGINE_IDS else "unavailable"
    )

    raw_alignments = raw.get("alignment_by_engine")
    if isinstance(raw_alignments, Mapping):
        alignments = dict(result["alignment_by_engine"])
        for engine in ENGINE_IDS:
            aligner = raw_alignments.get(engine)
            if isinstance(aligner, str) and aligner in ALIGNER_IDS:
                alignments[engine] = aligner
        result["alignment_by_engine"] = alignments

    raw_asr = raw.get("qwen3_asr")
    if isinstance(raw_asr, Mapping):
        asr = result["qwen3_asr"]
        model_id = raw_asr.get("model_id")
        if model_id in ("qwen3-asr-0.6b", "qwen3-asr-1.7b"):
            asr["model_id"] = model_id
        asr["model_directory_override"] = _safe_path(
            raw_asr.get("model_directory_override")
        )
        asr["language"] = _language(raw_asr.get("language"), QWEN_ASR_LANGUAGES, None)
        asr["context"] = _safe_text(raw_asr.get("context"), "")
        for key, validate in (("windowing", qwen_window_options), ("cue_grouping", qwen_cue_options)):
            try:
                asr[key] = validate(raw_asr.get(key))
            except ValueError:
                pass
        for key, maximum in (("max_inference_batch_size", 1024), ("max_new_tokens", 32768)):
            number = raw_asr.get(key, asr[key])
            asr[key] = number if type(number) is int and 1 <= number <= maximum else None
        if raw_asr.get("inference_profile") == "official-defaults":
            asr["inference_profile"] = "official-defaults"
        if raw_asr.get("runtime_profile") == "qwen-transformers-4.57.6":
            asr["runtime_profile"] = "qwen-transformers-4.57.6"
        output_format = raw_asr.get("output_format")
        if isinstance(output_format, str) and output_format in _OUTPUT_FORMATS:
            asr["output_format"] = output_format
        formats_by_mode = raw_asr.get("output_format_by_mode")
        if isinstance(formats_by_mode, Mapping):
            text_format = formats_by_mode.get("text")
            timed_format = formats_by_mode.get("timed")
            if text_format in ("txt", "json"):
                asr["output_format_by_mode"]["text"] = text_format
            if timed_format in ("srt", "vtt", "lrc", "json", "csv", "txt"):
                asr["output_format_by_mode"]["timed"] = timed_format

    raw_aligner = raw.get("qwen3_forced_aligner")
    if isinstance(raw_aligner, Mapping):
        aligner = result["qwen3_forced_aligner"]
        aligner["model_directory_override"] = _safe_path(
            raw_aligner.get("model_directory_override")
        )
        aligner["language"] = _language(
            raw_aligner.get("language"), QWEN_ALIGNER_LANGUAGES, ""
        ) or ""

    if raw.get("online_subtitle_timing") in ("original", "qwen"):
        result["online_subtitle_timing"] = raw["online_subtitle_timing"]

    # The GPU slot count and disabled enhancements are deliberate first-release
    # constraints, not user-controlled values masquerading as tuning knobs.
    result["new_backend_max_gpu_jobs"] = 1
    result["cue_grouping"] = "source-cues-or-punctuation"
    result["enhancements"] = {"enabled": False}

    # Reject accidental persistence of per-run payloads, even when callers pass
    # a whole UI mapping instead of the dedicated speech section.
    for transient_key in (
        "text_path",
        "text",
        "source_cues",
        "audio_track",
        "noncommercial_accepted",
        "input_files",
        "files",
        "private_payload",
    ):
        result.pop(transient_key, None)
    return result
