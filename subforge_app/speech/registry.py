"""Pinned speech model metadata and capability helpers."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class ModelRegistryEntry:
    model_id: str
    repository: str
    revision: str
    role: str
    license: str
    component_id: str


_MODEL_ENTRIES = (
    ModelRegistryEntry(
        model_id="qwen3-asr-0.6b",
        repository="Qwen/Qwen3-ASR-0.6B",
        revision="5eb144179a02acc5e5ba31e748d22b0cf3e303b0",
        role="asr",
        license="Apache-2.0",
        component_id="speech-model:qwen3-asr-0.6b",
    ),
    ModelRegistryEntry(
        model_id="qwen3-asr-1.7b",
        repository="Qwen/Qwen3-ASR-1.7B",
        revision="7278e1e70fe206f11671096ffdd38061171dd6e5",
        role="asr",
        license="Apache-2.0",
        component_id="speech-model:qwen3-asr-1.7b",
    ),
    ModelRegistryEntry(
        model_id="qwen3-forced-aligner-0.6b",
        repository="Qwen/Qwen3-ForcedAligner-0.6B",
        revision="c7cbfc2048c462b0d63a45797104fc9db3ad62b7",
        role="aligner",
        license="Apache-2.0",
        component_id="speech-model:qwen3-forced-aligner-0.6b",
    ),
)

MODEL_REGISTRY = MappingProxyType({entry.model_id: entry for entry in _MODEL_ENTRIES})

ENGINE_IDS = ("whisper_cpp", "qwen3_asr")
ALIGNER_IDS = ("none", "qwen3_forced_aligner")

QWEN_ALIGNER_LANGUAGES = (
    "Chinese",
    "Cantonese",
    "English",
    "German",
    "Spanish",
    "French",
    "Italian",
    "Portuguese",
    "Russian",
    "Korean",
    "Japanese",
)

QWEN_ASR_LANGUAGES = (
    "Chinese",
    "English",
    "Cantonese",
    "Arabic",
    "German",
    "French",
    "Spanish",
    "Portuguese",
    "Indonesian",
    "Italian",
    "Korean",
    "Russian",
    "Thai",
    "Vietnamese",
    "Japanese",
    "Turkish",
    "Hindi",
    "Malay",
    "Dutch",
    "Swedish",
    "Danish",
    "Finnish",
    "Polish",
    "Czech",
    "Filipino",
    "Persian",
    "Greek",
    "Romanian",
    "Hungarian",
    "Macedonian",
)

_QWEN_LANGUAGE_NAMES = MappingProxyType(
    {
        "zh": "Chinese",
        "en": "English",
        "yue": "Cantonese",
        "de": "German",
        "fr": "French",
        "es": "Spanish",
        "ko": "Korean",
        "ja": "Japanese",
        "pt": "Portuguese",
        "ru": "Russian",
        "it": "Italian",
    }
)

# Whisper's language codes are translated explicitly before they are passed to
# either Qwen aligner. The set is intentionally limited to the aligner catalog.
_WHISPER_LANGUAGE_CODES = MappingProxyType(
    {
        "zh": "Chinese",
        "en": "English",
        "yue": "Cantonese",
        "de": "German",
        "fr": "French",
        "es": "Spanish",
        "ko": "Korean",
        "ja": "Japanese",
        "pt": "Portuguese",
        "ru": "Russian",
        "it": "Italian",
    }
)


def qwen_language(code: str | None, required: bool = False) -> str | None:
    """Translate a language code/display name to the aligner's exact name.

    ``auto`` deliberately maps to ``None``. Independent alignment must pass
    ``required=True`` so it cannot accidentally send an absent language.
    """

    value = code.strip() if isinstance(code, str) else ""
    if value.casefold() == "auto" or not value:
        language = None
    else:
        language = next(
            (name for name in QWEN_ALIGNER_LANGUAGES if name.casefold() == value.casefold()),
            _QWEN_LANGUAGE_NAMES.get(value.lower()),
        )
    if language is None and required:
        raise ValueError(f"language {code!r} is not supported by the Qwen aligner")
    return language


def whisper_language(code: str | None, required: bool = False) -> str | None:
    """Return an exact aligner language name for a Whisper language code."""

    key = code.strip().lower() if isinstance(code, str) else ""
    language = _WHISPER_LANGUAGE_CODES.get(key)
    if language is None and required:
        raise ValueError(f"language {code!r} is not supported by the selected aligner")
    return language


def output_formats(
    engine: str,
    aligner: str,
    task_type: str = "transcribe",
) -> tuple[str, ...]:
    """Return formats supported by the selected speech path.

    Whisper's existing no-align path retains its complete legacy format set.
    New ASR without an aligner offers only text and structured JSON; aligned
    output can produce the timed subtitle and table formats.
    """

    if engine not in ENGINE_IDS:
        raise ValueError(f"unknown speech engine: {engine}")
    if aligner not in ALIGNER_IDS:
        raise ValueError(f"unknown speech aligner: {aligner}")
    if task_type not in ("transcribe", "align"):
        raise ValueError(f"unknown speech task: {task_type}")

    text_formats = ("txt", "json")
    timed_formats = ("srt", "vtt", "lrc", "json", "csv", "txt")
    if aligner != "none":
        if task_type == "transcribe" and engine == "whisper_cpp":
            return ("srt",)
        return timed_formats
    if task_type == "align":
        raise ValueError("an alignment task requires a selected aligner")
    if engine == "whisper_cpp":
        return ("srt", "vtt", "txt", "lrc", "csv", "json", "json-full")
    return text_formats
