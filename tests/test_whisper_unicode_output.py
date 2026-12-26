from __future__ import annotations

import argparse
from io import StringIO
from pathlib import Path

import pytest

from whisper_transcribe import errors
from whisper_transcribe.transcriber import TranscribeRunContext, transcribe


_SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello\n\n"


def _prepare_transcribe(monkeypatch, tmp_path: Path, output: Path, *, exit_code=0):
    input_path = tmp_path / "audio.wav"
    model = tmp_path / "model.bin"
    executable = tmp_path / "whisper-cli.exe"
    for path in (input_path, model, executable):
        path.write_bytes(b"test")

    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, command, **kwargs):
            self.command = command
            calls.append(command)
            self.stdout = StringIO("")
            self.stderr = StringIO("fatal: simulated CLI failure\n" if exit_code else "")
            self.returncode = exit_code
            # This fake models the reported Windows behavior: when -of contains
            # Unicode, whisper-cli exits 0 without creating the requested file.
            stem = Path(command[command.index("-of") + 1])
            if str(stem).isascii():
                stem.with_suffix(".srt").write_text(
                    _SRT if exit_code == 0 else "partial output",
                    encoding="utf-8",
                )

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            pass

    import whisper_transcribe.transcriber as transcriber

    monkeypatch.delenv(transcriber.paths.ENV_WHISPER_CLI, raising=False)
    monkeypatch.setattr(
        transcriber.paths,
        "resolve_executables",
        lambda *_args, **_kwargs: [str(executable)],
    )
    monkeypatch.setattr(transcriber.subprocess, "Popen", FakePopen)

    scratch_dir = tmp_path / "local_data" / "temp" / "whisper" / ("a" * 32)
    context = TranscribeRunContext(job_token="a" * 32, scratch_dir=scratch_dir)
    args = argparse.Namespace(
        input=str(input_path),
        output=str(output),
        format="srt",
        language=None,
        model=str(model),
        translate=None,
        no_gpu=True,
        no_preprocess=True,
        whisper_cli=None,
        ffmpeg=None,
        backend="cpu",
        extra=None,
        timeout=0,
    )
    overrides = {
        "vad": {"enabled": False},
        "timestamp_repair": {"enabled": False},
        "srt_postprocess": {
            "remove_punctuation_only_cues": False,
            "remove_trailing_period": False,
        },
        "whisper_cli": {"print_progress": False},
    }
    return args, overrides, context, calls


def test_unicode_output_parent_uses_ascii_cli_stem_and_keeps_final_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_dir = tmp_path / "字幕输出"
    args, overrides, context, calls = _prepare_transcribe(
        monkeypatch, tmp_path, output_dir
    )

    result = transcribe(args, overrides=overrides, context=context)

    final_output = output_dir / "audio.srt"
    cli_stem = Path(calls[0][calls[0].index("-of") + 1])
    assert result == str(final_output)
    assert final_output.read_text(encoding="utf-8") == _SRT
    assert str(cli_stem).isascii()
    assert cli_stem.parent == context.ensure_scratch_dir()
    assert (output_dir / "audio.srt.whisper.lock").exists() is False
    assert list(context.ensure_scratch_dir().iterdir()) == []


def test_unicode_explicit_file_overwrite_is_published_after_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "old字幕.srt"
    target.write_text("old user output", encoding="utf-8")
    args, overrides, context, calls = _prepare_transcribe(monkeypatch, tmp_path, target)

    result = transcribe(args, overrides=overrides, context=context)

    cli_stem = Path(calls[0][calls[0].index("-of") + 1])
    assert result == str(target)
    assert target.read_text(encoding="utf-8") == _SRT
    assert str(cli_stem).isascii()
    assert list(context.ensure_scratch_dir().iterdir()) == []


def test_failed_unicode_overwrite_preserves_old_output_and_cleans_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "old字幕.srt"
    target.write_text("old user output", encoding="utf-8")
    args, overrides, context, calls = _prepare_transcribe(
        monkeypatch, tmp_path, target, exit_code=7
    )

    with pytest.raises(errors.TranscribeFailed):
        transcribe(args, overrides=overrides, context=context)

    cli_stem = Path(calls[0][calls[0].index("-of") + 1])
    assert str(cli_stem).isascii()
    assert target.read_text(encoding="utf-8") == "old user output"
    assert list(context.ensure_scratch_dir().iterdir()) == []
    assert list(tmp_path.glob("*.tmp_whisper")) == []


def test_output_publish_failure_does_not_retry_a_cpu_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "old字幕.srt"
    target.write_text("old user output", encoding="utf-8")
    args, overrides, context, calls = _prepare_transcribe(monkeypatch, tmp_path, target)

    import whisper_transcribe.transcriber as transcriber

    original_replace = transcriber.os.replace

    def fail_publish_replace(source, destination):
        if Path(source).name.startswith("subforge-whisper-"):
            raise PermissionError("destination busy")
        return original_replace(source, destination)

    second_executable = tmp_path / "cpu-whisper-cli.exe"
    second_executable.write_bytes(b"test")
    monkeypatch.setattr(
        transcriber.paths,
        "resolve_executables",
        lambda *_args, **_kwargs: [str(tmp_path / "whisper-cli.exe"), str(second_executable)],
    )
    monkeypatch.setattr(
        transcriber.os,
        "replace",
        fail_publish_replace,
    )
    args.no_gpu = False
    args.backend = "auto"

    with pytest.raises(errors.TranscribeFailed, match="无法保存转录输出") as excinfo:
        transcribe(args, overrides=overrides, context=context)

    assert "error: output publication failed" in excinfo.value.stderr
    assert len(calls) == 1
    assert target.read_text(encoding="utf-8") == "old user output"
    assert list(context.ensure_scratch_dir().iterdir()) == []


def test_scratch_setup_failure_releases_the_dedupe_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output_dir = tmp_path / "字幕输出"
    args, overrides, context, _calls = _prepare_transcribe(
        monkeypatch, tmp_path, output_dir
    )

    def fail_scratch_setup():
        raise PermissionError("scratch directory unavailable")

    monkeypatch.setattr(context, "ensure_scratch_dir", fail_scratch_setup)

    with pytest.raises(PermissionError, match="scratch directory unavailable"):
        transcribe(args, overrides=overrides, context=context)

    assert not (output_dir / "audio.srt.whisper.lock").exists()
