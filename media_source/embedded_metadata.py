"""Discover video metadata already embedded in a media container by ffprobe.

Complements ``metadata_mapper`` for the case where the only thing the user
handed the app is a media file (e.g. dragged into the Whisper transcribe
page) rather than a freshly parsed online-video URL.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, unquote

from .models import MediaInfo
from .yt_dlp_runner import YtDlpRunner


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    key: str
    title: str = ""
    description: str = ""
    source_url: str = ""
    uploader: str = ""
    handle: str = ""
    media_path: str = ""
    origin: str = "embedded"
    download_root: str = ""


@dataclass(frozen=True, slots=True)
class EmbeddedMetadataReadResult:
    """Structured outcome from a local ffprobe probe."""

    status: str
    metadata: VideoMetadata | None = None
    detail: str = ""


_VIDEO_URL_SUFFIXES = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v", ".ts"}
)


def _safe_source_url(value: str) -> str:
    raw = value.strip() if isinstance(value, str) else ""
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if (
            parts.scheme.casefold() not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
            or any(
                _sensitive_query_key(key)
                for key, _item in parse_qsl(parts.query, keep_blank_values=True)
            )
            or parts.fragment
            or Path(unquote(parts.path)).suffix.casefold() in _VIDEO_URL_SUFFIXES
        ):
            return ""
        return raw
    except (TypeError, ValueError):
        return ""


def _safe_archive_source(value: object) -> str:
    """Preserve free-form attribution, but sanitize source URLs consistently."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if "://" in raw or raw.casefold().startswith(("http:", "https:")):
        return _safe_source_url(raw)
    return value


def _sensitive_query_key(value: str) -> bool:
    key = value
    for _ in range(4):
        decoded = unquote(key)
        if decoded == key:
            break
        key = decoded
    key = key.casefold().replace("-", "_")
    return (
        key in {"key", "api_key", "apikey", "token", "access_token", "auth", "authorization", "signature", "sign", "sig", "expires", "expiry", "policy", "credential", "awsaccesskeyid", "cookie", "cookies", "session", "sessionid", "password", "passwd", "authentication"}
        or "token" in key
        or "signature" in key
        or "cookie" in key
        or "credential" in key
        or key.startswith(("x_amz_", "x_goog_", "googleaccessid"))
        or key.endswith(("_auth", "_key", "_sig"))
    )


def read_embedded_metadata_result(
    path: str | Path,
    ffprobe_path: str | Path,
    timeout_seconds: float = 10.0,
    *,
    cancel_event: threading.Event | None = None,
) -> EmbeddedMetadataReadResult:
    """Read embedded tags and distinguish local probe failure modes.

    Cancellation terminates and reaps only the ffprobe child created here.
    """
    media_path = Path(path)
    executable = str(ffprobe_path or "").strip()
    if not executable:
        return EmbeddedMetadataReadResult("missing_tool", detail="ffprobe is not configured")
    if cancel_event is not None and cancel_event.is_set():
        return EmbeddedMetadataReadResult("cancelled")
    if not Path(executable).is_file():
        resolved = shutil.which(executable)
        if resolved is None:
            return EmbeddedMetadataReadResult("missing_tool", detail="ffprobe was not found")
        executable = resolved
    try:
        if not media_path.is_file():
            return EmbeddedMetadataReadResult("invalid_media", detail="media file is missing")
    except OSError as error:
        return EmbeddedMetadataReadResult("invalid_media", detail=str(error))
    command = [executable, "-v", "error", "-show_format", "-of", "json", str(media_path)]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except OSError as error:
        return EmbeddedMetadataReadResult("missing_tool", detail=str(error))

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))

    def stop_and_reap(*, terminate: bool) -> bool:
        if terminate:
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.communicate(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    process.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    return False
        except OSError:
            try:
                process.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                return False
        finally:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        return process.poll() is not None

    while True:
        if cancel_event is not None and cancel_event.is_set():
            stop_and_reap(terminate=True)
            return EmbeddedMetadataReadResult("cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stop_and_reap(terminate=False)
            return EmbeddedMetadataReadResult("timeout", detail="ffprobe timed out")
        try:
            stdout, stderr = process.communicate(timeout=min(0.1, remaining))
            break
        except subprocess.TimeoutExpired:
            continue
        except OSError as error:
            stop_and_reap(terminate=True)
            return EmbeddedMetadataReadResult("invalid_media", detail=str(error))

    if process.returncode != 0:
        detail = YtDlpRunner.decode_output(stderr).strip()
        return EmbeddedMetadataReadResult("invalid_media", detail=detail or "ffprobe rejected the media")
    try:
        payload = json.loads(YtDlpRunner.decode_output(stdout))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return EmbeddedMetadataReadResult("invalid_json", detail=str(error))
    if not isinstance(payload, dict) or not isinstance(payload.get("format"), dict):
        return EmbeddedMetadataReadResult("invalid_media", detail="ffprobe returned no format object")
    tags = payload["format"].get("tags")
    if tags is None:
        tags = {}
    if not isinstance(tags, dict):
        return EmbeddedMetadataReadResult("invalid_json", detail="format.tags is not an object")
    lowered = {str(key).casefold(): value for key, value in tags.items()}

    def text(*keys: str) -> str:
        for key in keys:
            value = lowered.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    title = text("title")
    description = text("description", "synopsis")
    metadata = VideoMetadata(
        key=str(media_path),
        title=title,
        description=description,
        source_url=_safe_source_url(text("purl", "comment")),
        uploader=text("artist"),
        handle="",
        media_path=str(media_path),
        origin="embedded",
        download_root=str(media_path.parent),
    )
    if not title and not description:
        return EmbeddedMetadataReadResult("no_tags", metadata)
    return EmbeddedMetadataReadResult("ok", metadata)


def read_embedded_metadata(
    path: str | Path,
    ffprobe_path: str | Path,
    timeout_seconds: float,
) -> VideoMetadata | None:
    """Compatibility wrapper returning metadata only when historical code would."""
    result = read_embedded_metadata_result(path, ffprobe_path, timeout_seconds)
    return result.metadata if result.status == "ok" else None


def from_media_info(
    media: MediaInfo,
    media_path: str = "",
    download_root: str = "",
) -> VideoMetadata:
    """Build a ``VideoMetadata`` from a freshly parsed online video."""
    uploader_id = media.raw_metadata.get("uploader_id", "")
    handle = uploader_id.lstrip("@") if isinstance(uploader_id, str) else ""
    uploader = media.uploader or handle
    return VideoMetadata(
        key=media_path or media.source_url,
        title=media.title,
        description=media.description,
        source_url=media.source_url,
        uploader=uploader,
        handle=handle,
        media_path=media_path,
        origin="online",
        download_root=download_root,
    )
