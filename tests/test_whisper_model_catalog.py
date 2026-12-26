from __future__ import annotations

from subforge_app.components.whisper_models import (
    SUPPORTED_WHISPER_MODELS,
    WHISPER_MODEL_CATALOG,
)


def test_whisper_model_catalog_is_small_explicit_and_unquantized():
    assert [entry.name for entry in SUPPORTED_WHISPER_MODELS] == [
        "base",
        "small",
        "medium",
        "large-v3",
        "large-v3-turbo",
    ]
    assert set(WHISPER_MODEL_CATALOG) == {
        f"whisper-model:{entry.name}" for entry in SUPPORTED_WHISPER_MODELS
    }
    assert all("q5" not in entry.name and "q8" not in entry.name for entry in SUPPORTED_WHISPER_MODELS)


def test_whisper_model_catalog_maps_component_local_and_upstream_names():
    for entry in SUPPORTED_WHISPER_MODELS:
        assert entry.component_id == f"whisper-model:{entry.name}"
        assert entry.local_filename == f"{entry.name}.bin"
        assert entry.upstream_filename == f"ggml-{entry.name}.bin"
