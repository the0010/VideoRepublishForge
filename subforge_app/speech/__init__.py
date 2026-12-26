"""Speech transcription and alignment contracts.

This package deliberately contains only standard-library code. Backend adapters
can depend on it without importing Qt, Torch, or a model runtime.
"""

from .contracts import (
    AlignmentUnit,
    AudioWindow,
    SourceCue,
    SpeechCancelled,
    SpeechError,
    SpeechJobRequest,
    SpeechResult,
)

__all__ = [
    "AlignmentUnit",
    "AudioWindow",
    "SourceCue",
    "SpeechCancelled",
    "SpeechError",
    "SpeechJobRequest",
    "SpeechResult",
]
