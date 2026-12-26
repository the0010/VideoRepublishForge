from __future__ import annotations

import json

from subforge_app.speech.settings import default_speech_settings, normalize_speech_settings
from subforge_app.user_settings import UserSettingsStore


def test_speech_settings_are_independent_and_reject_session_payloads() -> None:
    defaults = default_speech_settings()
    assert defaults["selected_engine"] == "whisper_cpp"
    assert defaults["qwen3_asr"]["max_new_tokens"] == 512
    assert normalize_speech_settings({})["qwen3_asr"]["max_new_tokens"] == 512
    assert normalize_speech_settings({"qwen3_asr": {}})["qwen3_asr"]["max_new_tokens"] == 512
    assert normalize_speech_settings({"qwen3_asr": {"max_new_tokens": None}})["qwen3_asr"]["max_new_tokens"] is None
    assert defaults["alignment_by_engine"] == {
        "whisper_cpp": "none",
        "qwen3_asr": "qwen3_forced_aligner",
    }

    normalized = normalize_speech_settings(
        {
            **defaults,
            "selected_engine": "future-speech-engine",
            "qwen3_asr": {
                **defaults["qwen3_asr"],
                "model_directory_override": "bad\x00path",
                "language": "Klingon",
                "output_format_by_mode": {"text": "json", "timed": "vtt"},
                "text": "private input should not persist",
            },
            "text_path": "private.srt",
            "source_cues": [{"text": "private"}],
            "input_files": ["private.mp4"],
        }
    )
    assert normalized["selected_engine"] == "future-speech-engine"
    assert normalized["selected_engine_status"] == "unavailable"
    assert normalized["qwen3_asr"]["model_directory_override"] == ""
    assert normalized["qwen3_asr"]["language"] is None
    assert normalized["qwen3_asr"]["output_format_by_mode"] == {
        "text": "json",
        "timed": "vtt",
    }
    assert "text_path" not in normalized
    assert "source_cues" not in normalized
    assert "input_files" not in normalized
    assert "text" not in normalized["qwen3_asr"]


def test_missing_speech_group_preserves_custom_whisper_settings_and_full_snapshot(tmp_path) -> None:
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    initial = store.load()
    initial["whisper_transcribe"]["whisper_cli"]["threads"] = 7
    initial["whisper_transcribe"]["whisper_cli"]["beam_size"] = 13
    initial["whisper_transcribe"]["whisper_cli"]["language"] = "en"
    expected_whisper = json.loads(json.dumps(initial["whisper_transcribe"]))
    initial.pop("speech_backends", None)

    store.save(initial)
    restored = store.load()

    assert restored["whisper_transcribe"] == expected_whisper
    assert restored["speech_backends"] == default_speech_settings()
    assert json.loads(snapshot.read_text(encoding="utf-8")) == restored


def test_speech_group_and_whisper_group_round_trip_in_one_complete_save(tmp_path) -> None:
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    complete = store.load()
    complete["whisper_transcribe"]["whisper_cli"]["threads"] = 9
    complete["whisper_transcribe"]["whisper_cli"]["temperature"] = 0.27
    speech = complete["speech_backends"]
    speech["selected_engine"] = "qwen3_asr"
    speech["qwen3_asr"]["model_id"] = "qwen3-asr-1.7b"
    speech["qwen3_asr"]["output_format_by_mode"] = {"text": "json", "timed": "vtt"}
    complete["speech_backends"] = speech

    store.save(complete)
    restored = UserSettingsStore(legacy_path=snapshot).load()

    assert restored["whisper_transcribe"]["whisper_cli"]["threads"] == 9
    assert restored["whisper_transcribe"]["whisper_cli"]["temperature"] == 0.27
    assert restored["speech_backends"]["selected_engine"] == "qwen3_asr"
    assert restored["speech_backends"]["qwen3_asr"]["model_id"] == "qwen3-asr-1.7b"
    assert restored["speech_backends"]["qwen3_asr"]["output_format_by_mode"] == {
        "text": "json",
        "timed": "vtt",
    }
    assert json.loads(snapshot.read_text(encoding="utf-8")) == restored
