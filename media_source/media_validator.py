"""Validate completed media with ffprobe before it can be transcribed."""

from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

from .errors import ValidationError
from .models import ValidationResult
from .yt_dlp_runner import YtDlpRunner


class MediaValidator:
    def __init__(self, runner: YtDlpRunner) -> None:
        self.runner = runner

    def validate(self, path: str | Path, *, expected_duration: float | None = None) -> ValidationResult:
        media_path = Path(path)
        if media_path.suffix.lower() == ".part":
            raise ValidationError("The completed download is still a .part file.")
        try:
            if not media_path.is_file() or media_path.stat().st_size <= 0:
                raise ValidationError("Downloaded file is missing or empty.")
        except OSError as error:
            raise ValidationError("Downloaded file cannot be read.") from error
        command = [
            str(self.runner.locate_tool("ffprobe")),
            "-v",
            "error",
            "-show_streams",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(media_path),
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.runner.settings.timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValidationError("ffprobe could not inspect the downloaded file.") from error
        if completed.returncode != 0:
            detail = self.runner.error_summary(
                self.runner.decode_output(completed.stdout),
                self.runner.decode_output(completed.stderr),
            )
            raise ValidationError(detail or "ffprobe could not read the downloaded file.")
        try:
            payload = json.loads(self.runner.decode_output(completed.stdout))
        except json.JSONDecodeError as error:
            raise ValidationError("ffprobe returned invalid JSON.") from error
        streams = payload.get("streams") if isinstance(payload, dict) else None
        if not isinstance(streams, list) or not any(
            isinstance(stream, dict) and stream.get("codec_type") == "audio" for stream in streams
        ):
            raise ValidationError("Downloaded media has no audio stream.")
        duration = self._duration(payload)
        if duration is None:
            raise ValidationError("Downloaded media has no valid duration.")
        if expected_duration is not None and expected_duration > 0:
            tolerance = max(10.0, expected_duration * 0.1)
            if abs(duration - expected_duration) > tolerance:
                raise ValidationError("Downloaded duration does not match the parsed media duration.")
        return ValidationResult(True)

    @staticmethod
    def _duration(payload: object) -> float | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("format"), dict):
            return None
        try:
            duration = float(payload["format"].get("duration"))
        except (TypeError, ValueError):
            return None
        return duration if math.isfinite(duration) and duration > 0 else None
