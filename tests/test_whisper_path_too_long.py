from __future__ import annotations

import os
from pathlib import Path

import pytest

from whisper_transcribe import errors, timestamp_repair
from whisper_transcribe.transcriber import (
    _dedupe,
    _postprocess_srt_output,
    _preprocess_audio,
    _run_one,
)


def _path_too_long() -> OSError:
    exc = OSError("The filename or extension is too long")
    exc.winerror = 206
    return exc


def _assert_readable_path_failure(
    excinfo: pytest.ExceptionInfo[BaseException],
    cause: OSError,
) -> None:
    message = str(excinfo.value)
    assert "Windows 路径过长" in message
    assert "缩短输入文件名" in message
    assert "输出目录" in message
    assert excinfo.value.__cause__ is cause


@pytest.mark.parametrize("operation", ["mkdir", "open"])
def test_output_lock_maps_winerror_206_to_readable_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
) -> None:
    cause = _path_too_long()
    if operation == "mkdir":
        monkeypatch.setattr(Path, "mkdir", lambda *args, **kwargs: (_ for _ in ()).throw(cause))
    else:
        monkeypatch.setattr(
            "whisper_transcribe.transcriber.os.open",
            lambda *args, **kwargs: (_ for _ in ()).throw(cause),
        )

    with pytest.raises(errors.WhisperTranscribeError) as excinfo:
        _dedupe(tmp_path / "audio.srt", job_id="job")

    assert type(excinfo.value) is errors.WhisperTranscribeError
    _assert_readable_path_failure(excinfo, cause)


class _Args:
    language = None
    translate = None
    no_gpu = True
    extra = None
    timeout = 0


def test_whisper_popen_maps_winerror_206_to_transcribe_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cause = _path_too_long()
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(cause),
    )

    with pytest.raises(errors.TranscribeFailed) as excinfo:
        _run_one(
            str(tmp_path / "whisper-cli.exe"),
            _Args(),
            str(tmp_path / "model.bin"),
            "--output-srt",
            [],
            [],
            {},
            str(tmp_path / "audio.wav"),
            str(tmp_path / "output"),
            str(tmp_path / "output.srt"),
        )

    _assert_readable_path_failure(excinfo, cause)


def test_ffmpeg_popen_maps_winerror_206_to_transcribe_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cause = _path_too_long()
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(cause),
    )

    with pytest.raises(errors.TranscribeFailed) as excinfo:
        _preprocess_audio("input.wav", "ffmpeg")

    _assert_readable_path_failure(excinfo, cause)


def test_timestamp_repair_replace_maps_winerror_206(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "audio.srt"
    source.write_text(
        "1\n00:00:00,000 --> 00:00:10,000\nShort\n\n",
        encoding="utf-8",
    )
    cause = _path_too_long()
    monkeypatch.setattr(os, "replace", lambda *args, **kwargs: (_ for _ in ()).throw(cause))

    with pytest.raises(errors.TranscribeFailed) as excinfo:
        timestamp_repair.repair_srt_timestamps(source)

    _assert_readable_path_failure(excinfo, cause)


def test_srt_postprocess_replace_failure_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "audio.srt"
    source.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHello.\n\n",
        encoding="utf-8",
    )
    cause = _path_too_long()
    monkeypatch.setattr(os, "replace", lambda *args, **kwargs: (_ for _ in ()).throw(cause))

    with pytest.raises(errors.TranscribeFailed) as excinfo:
        _postprocess_srt_output(
            str(source),
            "srt",
            {"enabled": False},
            {
                "remove_punctuation_only_cues": False,
                "remove_trailing_period": True,
            },
        )

    _assert_readable_path_failure(excinfo, cause)


def test_non_206_popen_keeps_the_existing_executable_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cause = OSError("permission denied")
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.subprocess.Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(cause),
    )

    with pytest.raises(errors.ExecutableNotFound) as excinfo:
        _run_one(
            str(tmp_path / "whisper-cli.exe"),
            _Args(),
            str(tmp_path / "model.bin"),
            "--output-srt",
            [],
            [],
            {},
            str(tmp_path / "audio.wav"),
            str(tmp_path / "output"),
            str(tmp_path / "output.srt"),
        )

    assert excinfo.value.__cause__ is None
