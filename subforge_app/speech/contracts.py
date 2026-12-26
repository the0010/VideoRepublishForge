"""Immutable, runtime-independent data contracts for speech processing."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any


def freeze_json(value: Any) -> Any:
    """Copy a JSON value into recursively immutable containers.

    Only JSON values are accepted so callers cannot smuggle mutable objects or
    custom serializers into a request/result snapshot.
    """

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            frozen[key] = freeze_json(item)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item) for item in value)
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def thaw_json(value: Any) -> Any:
    """Return ordinary JSON containers from a recursively frozen value."""

    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


@dataclass(frozen=True)
class SourceCue:
    cue_id: str
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class AudioWindow:
    index: int
    start_sample: int
    end_sample: int
    sample_rate: int = 16000
    cues: tuple[SourceCue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cues", tuple(self.cues))


@dataclass(frozen=True)
class AlignmentUnit:
    text: str
    start: float
    end: float
    char_start: int | None = None
    char_end: int | None = None
    cue_id: str | None = None
    window_index: int | None = None


@dataclass(frozen=True)
class SpeechResult:
    text: str
    language: str | None
    units: tuple[AlignmentUnit, ...] = ()
    cues: tuple[SourceCue, ...] = ()
    diagnostics: tuple[str, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "units", tuple(self.units))
        object.__setattr__(self, "cues", tuple(self.cues))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "provenance", freeze_json(self.provenance))


@dataclass(frozen=True)
class SpeechJobRequest:
    job_id: str
    media_path: str
    task_type: str = "transcribe"
    engine: str = "whisper_cpp"
    model_id: str = "qwen3-asr-0.6b"
    aligner: str = "none"
    language: str | None = None
    context: str = ""
    model_directory: str = ""
    aligner_directory: str = ""
    runtime_directory: str = ""
    alignment_runtime_directory: str = ""
    text_path: str = ""
    text: str = ""
    output_directory: str = ""
    output_format: str = "srt"
    audio_track: int = 0
    source_cues: tuple[SourceCue, ...] = ()
    runtime_lock_digest: str = ""
    model_revision: str = ""
    aligner_revision: str = ""
    automation: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_cues", tuple(self.source_cues))
        object.__setattr__(self, "automation", freeze_json(self.automation))


class SpeechError(Exception):
    """A stable, user-facing speech processing error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SpeechCancelled(Exception):
    """Raised when a speech job is cancelled by its caller."""
