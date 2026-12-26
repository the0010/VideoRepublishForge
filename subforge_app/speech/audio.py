"""Audio decoding and bounded window reads for isolated speech workers."""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .contracts import AudioWindow, SpeechCancelled, SpeechError


SAMPLE_RATE = 16_000
SAMPLE_WIDTH = 2


@dataclass(frozen=True)
class WaveInfo:
    sample_rate: int
    sample_count: int
    channels: int
    sample_width: int

    @property
    def duration(self) -> float:
        return self.sample_count / self.sample_rate


@dataclass(frozen=True)
class MediaTiming:
    audio_stream_count: int
    selected_stream_index: int
    audio_stream_start: float
    media_origin: float
    audio_offset: float
    origin_kind: str


def _creation_options() -> dict[str, int | bool]:
    options: dict[str, int | bool] = {}
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        options["start_new_session"] = True
    return options


def build_ffmpeg_decode_args(
    ffmpeg_path: str | Path,
    media_path: str | Path,
    audio_track: int,
    wav_path: str | Path,
) -> list[str]:
    """Build the conversion-only ffmpeg command for one selected audio track."""

    if type(audio_track) is not int or audio_track < 0:
        raise ValueError("audio_track must be a non-negative integer")
    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(media_path),
        "-map",
        f"0:a:{audio_track}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(wav_path),
    ]


def probe_media_timing(
    ffprobe_path: str | Path,
    media_path: str | Path,
    audio_track: int,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> MediaTiming:
    """Read the selected audio stream's offset from the video/media origin."""

    if type(audio_track) is not int or audio_track < 0:
        raise ValueError("audio_track must be a non-negative integer")
    if cancelled is not None and cancelled():
        raise SpeechCancelled()
    command = [
        str(ffprobe_path),
        "-v",
        "error",
        "-show_entries",
        "stream=index,codec_type,start_time:format=start_time",
        "-of",
        "json",
        str(media_path),
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_creation_options(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SpeechError("ffprobe_failed", "FFprobe could not inspect the selected media.") from error
    if cancelled is not None and cancelled():
        raise SpeechCancelled()
    if completed.returncode != 0:
        raise SpeechError("ffprobe_failed", "FFprobe could not inspect the selected media.")
    try:
        payload = json.loads(completed.stdout)
        streams = payload["streams"]
        if not isinstance(streams, list):
            raise ValueError
        audio_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ]
        video_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ]
        if audio_track >= len(audio_streams):
            raise SpeechError(
                "audio_track_unavailable",
                f"The selected audio track {audio_track} is unavailable.",
            )
        selected = audio_streams[audio_track]
        selected_start_value = selected.get("start_time")
        format_info = payload.get("format")
        format_start_value = (
            format_info.get("start_time") if isinstance(format_info, dict) else None
        )
        origin_kind = "declared_stream_timestamps"
        if video_streams:
            audio_start = _finite_time(selected_start_value, "audio stream start")
            media_origin = _finite_time(
                video_streams[0].get("start_time"), "video stream origin"
            )
        elif selected_start_value is not None:
            audio_start = _finite_time(selected_start_value, "audio stream start")
            if format_start_value is not None:
                media_origin = _finite_time(format_start_value, "media origin")
            else:
                media_origin = audio_start
                origin_kind = "audio_stream_start"
        else:
            if len(audio_streams) != 1:
                raise ValueError("audio stream origin is ambiguous")
            if format_start_value is not None:
                audio_start = _finite_time(format_start_value, "media origin")
                media_origin = audio_start
                origin_kind = "audio_format_start"
            else:
                # A single audio-only stream with no declared timestamps has
                # an unambiguous sample-zero origin. Missing timestamps in a
                # video or multi-audio container remain unsupported.
                audio_start = 0.0
                media_origin = 0.0
                origin_kind = "audio_samples_zero"
        selected_index = selected.get("index")
        if type(selected_index) is not int:
            raise ValueError
        return MediaTiming(
            audio_stream_count=len(audio_streams),
            selected_stream_index=selected_index,
            audio_stream_start=audio_start,
            media_origin=media_origin,
            audio_offset=audio_start - media_origin,
            origin_kind=origin_kind,
        )
    except SpeechError:
        raise
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise SpeechError(
            "media_timing_unsupported",
            "FFprobe could not establish the selected audio track's offset from the media origin.",
        ) from error


def _finite_time(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} is unavailable")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} is unavailable") from error
    if not math.isfinite(result):
        raise ValueError(f"{label} is unavailable")
    return result


def decode_audio_track(
    ffmpeg_path: str | Path,
    ffprobe_path: str | Path,
    media_path: str | Path,
    audio_track: int,
    wav_path: str | Path,
    *,
    cancelled: Callable[[], bool] | None = None,
    poll_interval: float = 0.1,
) -> tuple[WaveInfo, MediaTiming]:
    """Decode one track to mono 16 kHz PCM16 without gain, filters, or padding."""

    if type(audio_track) is not int or audio_track < 0:
        raise ValueError("audio_track must be a non-negative integer")
    output = Path(wav_path)
    if cancelled is not None and cancelled():
        raise SpeechCancelled()
    media_timing = probe_media_timing(
        ffprobe_path, media_path, audio_track, cancelled=cancelled
    )
    command = build_ffmpeg_decode_args(ffmpeg_path, media_path, audio_track, output)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_creation_options(),
        )
    except OSError as error:
        raise SpeechError("ffmpeg_unavailable", "FFmpeg could not be started.") from error
    try:
        while process.poll() is None:
            if cancelled is not None and cancelled():
                terminate_process_tree(process)
                raise SpeechCancelled()
            time.sleep(max(0.01, poll_interval))
        if cancelled is not None and cancelled():
            raise SpeechCancelled()
        if process.returncode != 0:
            raise SpeechError(
                "audio_decode_failed",
                f"Audio track {audio_track} could not be decoded.",
            )
        return read_wave_info(output), media_timing
    except BaseException:
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_wave_info(wav_path: str | Path) -> WaveInfo:
    try:
        with wave.open(str(wav_path), "rb") as source:
            info = WaveInfo(
                sample_rate=source.getframerate(),
                sample_count=source.getnframes(),
                channels=source.getnchannels(),
                sample_width=source.getsampwidth(),
            )
            compression = source.getcomptype()
    except (OSError, wave.Error) as error:
        raise SpeechError("audio_decode_failed", "The decoded WAV file is invalid.") from error
    if (
        info.sample_rate != SAMPLE_RATE
        or info.channels != 1
        or info.sample_width != SAMPLE_WIDTH
        or compression != "NONE"
    ):
        raise SpeechError(
            "audio_decode_failed",
            "The decoded audio is not mono 16 kHz PCM16.",
        )
    return info


def read_window_samples(wav_path: str | Path, window: AudioWindow):
    """Read one exact PCM window as normalized float32 samples."""

    if window.sample_rate != SAMPLE_RATE:
        raise ValueError("audio window sample rate does not match the worker WAV")
    if window.start_sample < 0 or window.end_sample < window.start_sample:
        raise ValueError("audio window sample bounds are invalid")
    try:
        import numpy as np
    except ImportError as error:
        raise SpeechError("runtime_incomplete", "The selected speech runtime lacks NumPy.") from error
    try:
        with wave.open(str(wav_path), "rb") as source:
            if window.end_sample > source.getnframes():
                raise ValueError("audio window extends beyond the decoded samples")
            source.setpos(window.start_sample)
            raw = source.readframes(window.end_sample - window.start_sample)
    except (OSError, wave.Error) as error:
        raise SpeechError("audio_read_failed", "A decoded audio window could not be read.") from error
    if len(raw) != (window.end_sample - window.start_sample) * 2:
        raise SpeechError("audio_read_failed", "A decoded audio window is missing PCM samples.")
    samples = np.frombuffer(raw, dtype="<i2")
    return samples.astype(np.float32) / 32768.0


def terminate_process_tree(process: subprocess.Popen, grace_seconds: float = 0.5) -> None:
    """Stop a child process group without exposing a visible console window."""

    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
                **_creation_options(),
            )
        except (OSError, subprocess.SubprocessError):
            try:
                process.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=grace_seconds)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                try:
                    process.kill()
                except OSError:
                    pass
    try:
        process.wait(timeout=max(0.1, grace_seconds))
    except (OSError, subprocess.TimeoutExpired):
        pass
