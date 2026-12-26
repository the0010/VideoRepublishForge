"""Small allowlist of Whisper models supported by component management."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class WhisperModelCatalogEntry:
    name: str
    component_id: str
    local_filename: str
    upstream_filename: str


SUPPORTED_WHISPER_MODELS = tuple(
    WhisperModelCatalogEntry(
        name=name,
        component_id=f"whisper-model:{name}",
        local_filename=f"{name}.bin",
        upstream_filename=f"ggml-{name}.bin",
    )
    for name in ("base", "small", "medium", "large-v3", "large-v3-turbo")
)

WHISPER_MODEL_CATALOG = MappingProxyType(
    {entry.component_id: entry for entry in SUPPORTED_WHISPER_MODELS}
)
