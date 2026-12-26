from __future__ import annotations

import json

from subforge_app.user_settings import (
    UserSettingsStore,
    clear_user_settings_cache,
    default_user_settings,
)
from tests.support import test_qsettings as QSettings
from whisper_transcribe import config, transcriber


EXPECTED_ADVANCED_VAD = {
    "enabled": True,
    "threshold": 0.55,
    "min_speech_duration_ms": 300,
    "min_silence_duration_ms": 300,
    "max_speech_duration_s": 7.0,
    "speech_pad_ms": 100,
    "samples_overlap": 0.21,
    "model": "",
}

EXPECTED_ADVANCED_CLI = {
    "threads": 4,
    "processors": 1,
    "offset_t": 0,
    "offset_n": 0,
    "duration": 0,
    "max_context": 64,
    "max_len": 74,
    "split_on_word": True,
    "no_gpu": False,
    "best_of": 5,
    "beam_size": 5,
    "audio_ctx": 0,
    "word_thold": 0.01,
    "entropy_thold": 2.40,
    "logprob_thold": -1.00,
    "no_speech_thold": 0.60,
    "temperature": 0.00,
    "temperature_inc": 0.20,
    "debug_mode": False,
    "diarize": False,
    "tinydiarize": False,
    "no_fallback": False,
    "output_words": False,
    "no_prints": False,
    "print_special": False,
    "print_colors": False,
    "print_confidence": False,
    "no_timestamps": False,
    "detect_language": False,
    "log_score": False,
    "flash_attn": True,
    "suppress_nst": True,
    "font_path": "",
    "prompt": "",
    "ov_e_device": "CPU",
    "dtw": "",
    "suppress_regex": "",
    "grammar": "",
    "grammar_rule": "",
    "grammar_penalty": 100.0,
}


def _assert_advanced_defaults(settings: dict) -> None:
    for key, expected in EXPECTED_ADVANCED_VAD.items():
        assert settings["vad"][key] == expected
    for key, expected in EXPECTED_ADVANCED_CLI.items():
        assert settings["whisper_cli"][key] == expected
    for key in (
        "debug_mode",
        "no_prints",
        "print_special",
        "print_colors",
        "print_confidence",
        "log_score",
    ):
        assert settings["whisper_cli"][key] is False


def test_whisper_parameter_defaults_match_the_documented_target():
    params_block = config.default_params_block()
    user_whisper = default_user_settings()["whisper_transcribe"]
    sources = (
        {"vad": config.DEFAULT_VAD, "whisper_cli": config.DEFAULT_WHISPER_CLI},
        {"vad": params_block["vad"], "whisper_cli": params_block["whisper_cli"]},
        config.load_params({}),
        user_whisper,
    )

    for settings in sources:
        _assert_advanced_defaults(settings)


def test_whisper_parameter_saved_values_and_snapshot_recovery_keep_custom_settings(
    tmp_path,
):
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/whisper_transcribe/vad/min_speech_duration_ms", 450)
    native.setValue("settings/whisper_transcribe/vad/max_speech_duration_s", 12.5)
    native.setValue("settings/whisper_transcribe/whisper_cli/max_context", -1)
    native.setValue("settings/whisper_transcribe/whisper_cli/max_len", 123)
    native.setValue(
        "settings/whisper_transcribe/whisper_cli/prompt", "Names: Ada, Grace"
    )
    native.setValue(
        "settings/whisper_transcribe/whisper_cli/print_confidence", True
    )
    native.setValue("settings/theme", "dark")
    native.sync()
    clear_user_settings_cache()

    store = UserSettingsStore(legacy_path=snapshot_path)
    loaded = store.load()
    whisper = loaded["whisper_transcribe"]
    assert whisper["vad"]["min_speech_duration_ms"] == 450
    assert whisper["vad"]["max_speech_duration_s"] == 12.5
    assert whisper["vad"]["min_silence_duration_ms"] == 300
    assert whisper["vad"]["speech_pad_ms"] == 100
    assert whisper["vad"]["samples_overlap"] == 0.21
    assert whisper["whisper_cli"]["max_context"] == -1
    assert whisper["whisper_cli"]["max_len"] == 123
    assert whisper["whisper_cli"]["prompt"] == "Names: Ada, Grace"
    assert whisper["whisper_cli"]["print_confidence"] is True
    assert whisper["whisper_cli"]["threads"] == 4
    assert loaded["theme"] == "dark"

    store.save(loaded)
    store.update_section("whisper_transcribe", store.load()["whisper_transcribe"])
    reloaded = UserSettingsStore(legacy_path=snapshot_path).load()
    assert json.loads(snapshot_path.read_text(encoding="utf-8")) == reloaded
    assert reloaded["theme"] == "dark"

    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    restored = UserSettingsStore(legacy_path=snapshot_path).load()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert restored == snapshot
    assert restored["whisper_transcribe"]["vad"]["min_speech_duration_ms"] == 450
    assert restored["whisper_transcribe"]["whisper_cli"]["max_context"] == -1
    assert restored["theme"] == "dark"


def test_whisper_parameter_loader_preserves_valid_values_and_repairs_invalid_types():
    valid = config.load_params({
        "whisper_transcribe": {
            "vad": {
                "min_speech_duration_ms": 450,
                "max_speech_duration_s": 12.5,
            },
            "whisper_cli": {
                "max_context": -1,
                "max_len": 123,
                "prompt": "Names: Ada, Grace",
                "print_confidence": True,
            },
        }
    })
    assert valid["vad"]["min_speech_duration_ms"] == 450
    assert valid["vad"]["max_speech_duration_s"] == 12.5
    assert valid["whisper_cli"]["max_context"] == -1
    assert valid["whisper_cli"]["max_len"] == 123
    assert valid["whisper_cli"]["prompt"] == "Names: Ada, Grace"
    assert valid["whisper_cli"]["print_confidence"] is True

    invalid = config.load_params({
        "whisper_transcribe": {
            "vad": {"min_speech_duration_ms": "bad"},
            "whisper_cli": {
                "max_context": None,
                "print_confidence": "yes",
                "prompt": 123,
            },
        }
    })
    assert invalid["vad"]["min_speech_duration_ms"] == 300
    assert invalid["whisper_cli"]["max_context"] == 64
    assert invalid["whisper_cli"]["print_confidence"] is False
    assert invalid["whisper_cli"]["prompt"] == ""


def test_whisper_parameter_vad_arguments_use_shared_defaults_and_overrides(
    tmp_path, monkeypatch
):
    vad_model = tmp_path / "vad.bin"
    vad_model.write_bytes(b"test model")
    monkeypatch.setattr(
        transcriber.paths, "resolve_vad_model", lambda _configured=None: str(vad_model)
    )

    missing = transcriber._build_vad_args({})
    complete = transcriber._build_vad_args(config.load_params({})["vad"])
    assert missing == complete
    expected_values = {
        "--vad-threshold": "0.55",
        "--vad-min-speech-duration-ms": "300",
        "--vad-min-silence-duration-ms": "300",
        "--vad-max-speech-duration-s": "7",
        "--vad-speech-pad-ms": "100",
        "--vad-samples-overlap": "0.21",
    }
    for flag, expected in expected_values.items():
        assert missing[missing.index(flag) + 1] == expected
    assert transcriber._build_vad_args({"enabled": False}) == []

    explicit = transcriber._build_vad_args({
        **config.DEFAULT_VAD,
        "max_speech_duration_s": 12.5,
    })
    assert explicit[explicit.index("--vad-max-speech-duration-s") + 1] == "12.50"


def test_whisper_parameter_cli_arguments_match_defaults_and_explicit_overrides():
    default_cli = config.load_params({})["whisper_cli"]
    args = transcriber._build_advanced_args(default_cli)
    expected_values = {
        "-mc": "64",
        "-ml": "74",
        "-oved": "CPU",
    }
    for flag, expected in expected_values.items():
        assert args[args.index(flag) + 1] == expected
    for flag in ("-sow", "-fa", "-sns"):
        assert flag in args
    assert "--prompt" not in args
    assert "--print-confidence" not in args

    overridden = transcriber._build_advanced_args({
        **default_cli,
        "prompt": "Names: Ada, Grace",
        "print_confidence": True,
    })
    assert overridden[overridden.index("--prompt") + 1] == "Names: Ada, Grace"
    assert "--print-confidence" in overridden
