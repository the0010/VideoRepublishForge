"""Build 16:10 bilibili cover JPEGs with ffmpeg instead of Pillow.

This module replaces the image-processing half of upstream biliup's
``bili_webup.py:728`` ``cover_up()``.  The centre-crop-to-16:10 algorithm is
ported from that function (biliup, MIT, Copyright (c) 2019 ForgQi; the licence
text lives in ``THIRD_PARTY_LICENSES/biliup-MIT.txt``).

Local change: upstream opens the image with Pillow and crops in-process.  This
project deliberately does not depend on Pillow, so the identical crop is
expressed as an ffmpeg ``crop`` filter and executed with the bundled
``tools/ffmpeg.exe``.  Only the cropping/encoding is done here -- the resulting
JPEG bytes are handed to ``media_sink.bili.client.cover_up(image_bytes)``, which
owns the base64 + HTTP part of the upstream function.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from .errors import (
    CoverFailedError,
    ToolNotFoundError,
    VideoNotFoundError,
    VideoUnreadableError,
)

__all__ = [
    "DEFAULT_JPEG_QUALITY",
    "FALLBACK_JPEG_QUALITY",
    "MAX_COVER_BYTES",
    "build_cover_from_image",
    "build_cover_from_video",
    "compute_crop",
    "probe_dimensions",
]


#: ffmpeg ``-q:v`` for the mjpeg encoder: 2 is best, 31 is worst.  3 keeps the
#: cover visually indistinguishable from the source at a fraction of the size of
#: q=2, which is what a 1080p-sourced cover wants.
DEFAULT_JPEG_QUALITY = 3

#: Re-encode quality used once when the first pass overshoots ``MAX_COVER_BYTES``.
#: 8 is still comfortably "good" mjpeg territory and typically cuts the byte
#: count by more than half compared with q=3.
FALLBACK_JPEG_QUALITY = 8

#: Conservative byte budget for the encoded JPEG.  The bilibili web cover
#: endpoint receives the image base64-encoded (upstream bili_webup.py:750), and
#: base64 inflates payloads by 4/3.  The documented web ceiling for a cover is
#: 5 MB, so 2 MiB of raw JPEG (~2.7 MiB once encoded, plus form overhead) leaves
#: a wide margin instead of sitting on the limit.
MAX_COVER_BYTES = 2 * 1024 * 1024

#: Upstream's target aspect ratio, spelled exactly as in bili_webup.py:739-744.
_TARGET_RATIO = 1.6

#: Fraction of the duration used when the caller does not pick a timestamp.
#: Videos routinely open on black frames, titles or fades; 10% is far enough in
#: to land on real content while still being early enough to stay on the
#: subject of a short clip.
_DEFAULT_FRAME_POSITION = 0.10

_STDERR_SUMMARY_LIMIT = 600


def compute_crop(width: int, height: int) -> tuple[int, int, int, int]:
    """Return the ``(w, h, x, y)`` centre crop that makes ``width x height`` 16:10.

    Port of biliup ``bili_webup.py:739-744``::

        if xsize / ysize > 1.6:
            delta = xsize - ysize * 1.6
            region = im.crop((delta / 2, 0, xsize - delta / 2, ysize))
        else:
            delta = ysize - xsize * 10 / 16
            region = im.crop((0, delta / 2, xsize, ysize - delta / 2))

    A PIL crop box is ``(left, upper, right, lower)``; the ffmpeg ``crop`` filter
    wants ``w:h:x:y``.  The mapping is therefore ``x = left``, ``y = upper``,
    ``w = right - left``, ``h = lower - upper``.

    Rounding: upstream hands ``crop`` raw floats, and Pillow normalises a crop
    box with ``map(int, map(round, box))``.  This function reproduces that with
    Python's built-in :func:`round` on each edge (not ``int()`` truncation) so
    the two implementations agree edge-for-edge, including the half-to-even case
    that shows up whenever ``delta / 2`` lands exactly on ``.5``.  Pillow is not
    installed here, so this equivalence is asserted from Pillow's documented
    ``_crop`` normalisation rather than measured; if it ever has to be revisited,
    the single place to change is this function.

    The result is clamped into the source rectangle and to a minimum of 1x1 so a
    degenerate input can never produce an ffmpeg filter that fails to parse.
    """
    if width <= 0 or height <= 0:
        raise CoverFailedError(f"invalid source dimensions: {width}x{height}")

    if width / height > _TARGET_RATIO:
        delta = width - height * _TARGET_RATIO
        left = round(delta / 2)
        right = round(width - delta / 2)
        upper = 0
        lower = height
    else:
        delta = height - width * 10 / 16
        left = 0
        right = width
        upper = round(delta / 2)
        lower = round(height - delta / 2)

    left = min(max(int(left), 0), width - 1)
    upper = min(max(int(upper), 0), height - 1)
    right = min(max(int(right), left + 1), width)
    lower = min(max(int(lower), upper + 1), height)
    return right - left, lower - upper, left, upper


def probe_dimensions(path: str | Path, *, ffprobe_path: str | Path | None = None) -> tuple[int, int]:
    """Return the ``(width, height)`` of the first video/image stream of ``path``."""
    source = _existing_file(path)
    command = [
        str(_resolve_tool("ffprobe", ffprobe_path)),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        str(source),
    ]
    completed = _run(command, timeout=30)
    payload = _load_json(completed.stdout)
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        raise VideoUnreadableError(f"ffprobe reported no video stream for {source.name}")
    try:
        width = int(streams[0]["width"])
        height = int(streams[0]["height"])
    except (KeyError, TypeError, ValueError) as error:
        raise VideoUnreadableError(f"ffprobe returned no usable dimensions for {source.name}") from error
    if width <= 0 or height <= 0:
        raise VideoUnreadableError(f"ffprobe returned non-positive dimensions {width}x{height}")
    return width, height


def probe_duration(path: str | Path, *, ffprobe_path: str | Path | None = None) -> float:
    """Return the container duration of ``path`` in seconds."""
    source = _existing_file(path)
    command = [
        str(_resolve_tool("ffprobe", ffprobe_path)),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(source),
    ]
    completed = _run(command, timeout=30)
    payload = _load_json(completed.stdout)
    container = payload.get("format") if isinstance(payload, dict) else None
    try:
        duration = float(container["duration"])  # type: ignore[index]
    except (KeyError, TypeError, ValueError) as error:
        raise VideoUnreadableError(f"ffprobe returned no duration for {source.name}") from error
    if not math.isfinite(duration) or duration <= 0:
        raise VideoUnreadableError(f"ffprobe returned an unusable duration ({duration}) for {source.name}")
    return duration


def build_cover_from_image(
    image_path: str | Path,
    *,
    ffmpeg_path: str | Path | None = None,
    ffprobe_path: str | Path | None = None,
    quality: int = DEFAULT_JPEG_QUALITY,
    max_bytes: int = MAX_COVER_BYTES,
    timeout: int = 30,
) -> bytes:
    """Centre-crop ``image_path`` to 16:10 and return the encoded JPEG bytes.

    The bytes are what ``media_sink.bili.client.cover_up`` expects: an already
    cropped JPEG, never a file path.
    """
    source = _existing_file(image_path)
    width, height = probe_dimensions(source, ffprobe_path=ffprobe_path)
    crop = compute_crop(width, height)
    executable = _resolve_tool("ffmpeg", ffmpeg_path)

    def encode(level: int) -> bytes:
        command = [
            str(executable),
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(source),
            "-vf",
            _crop_filter(crop),
            "-frames:v",
            "1",
            "-q:v",
            str(level),
            "-pix_fmt",
            "yuvj420p",
            "-f",
            "image2",
            "-vcodec",
            "mjpeg",
            "-",
        ]
        return _encode_jpeg(command, timeout=timeout)

    return _encode_within_budget(encode, quality=quality, max_bytes=max_bytes)


def build_cover_from_video(
    video_path: str | Path,
    *,
    timestamp: float | None = None,
    ffmpeg_path: str | Path | None = None,
    ffprobe_path: str | Path | None = None,
    quality: int = DEFAULT_JPEG_QUALITY,
    max_bytes: int = MAX_COVER_BYTES,
    timeout: int = 30,
) -> bytes:
    """Grab one frame from ``video_path``, crop it to 16:10 and return JPEG bytes.

    ``timestamp=None`` picks 10% of the duration (see ``_DEFAULT_FRAME_POSITION``)
    so the "translation finished -> submit straight away" path gets an
    automatic cover that is not the black frame most videos start on.
    Seeking and cropping happen in a single ffmpeg invocation.
    """
    source = _existing_file(video_path)
    width, height = probe_dimensions(source, ffprobe_path=ffprobe_path)
    crop = compute_crop(width, height)
    executable = _resolve_tool("ffmpeg", ffmpeg_path)

    if timestamp is None:
        duration = probe_duration(source, ffprobe_path=ffprobe_path)
        # Stay a hair inside the last frame so the seek cannot land past EOF.
        position = min(duration * _DEFAULT_FRAME_POSITION, max(duration - 0.05, 0.0))
    else:
        if not math.isfinite(timestamp) or timestamp < 0:
            raise CoverFailedError(f"invalid cover timestamp: {timestamp}")
        position = float(timestamp)

    def encode(level: int) -> bytes:
        command = [
            str(executable),
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            # -ss before -i seeks by keyframe (fast); -accurate_seek keeps the
            # decoded frame at the requested position rather than the keyframe.
            "-accurate_seek",
            "-ss",
            f"{position:.3f}",
            "-i",
            str(source),
            "-vf",
            _crop_filter(crop),
            "-frames:v",
            "1",
            "-q:v",
            str(level),
            "-pix_fmt",
            "yuvj420p",
            "-f",
            "image2",
            "-vcodec",
            "mjpeg",
            "-",
        ]
        return _encode_jpeg(command, timeout=timeout)

    return _encode_within_budget(encode, quality=quality, max_bytes=max_bytes)


# --------------------------------------------------------------------------- #
# internals
# --------------------------------------------------------------------------- #


def _crop_filter(crop: tuple[int, int, int, int]) -> str:
    crop_w, crop_h, crop_x, crop_y = crop
    return f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y}"


def _encode_within_budget(encode: Callable[[int], bytes], *, quality: int, max_bytes: int) -> bytes:
    """Encode once, and retry a single time at lower quality if it is too large."""
    level = _clamp_quality(quality)
    data = encode(level)
    if max_bytes > 0 and len(data) > max_bytes:
        retry_level = _clamp_quality(max(level + 1, FALLBACK_JPEG_QUALITY))
        if retry_level > level:
            retried = encode(retry_level)
            if len(retried) < len(data):
                data = retried
        if len(data) > max_bytes:
            raise CoverFailedError(
                f"encoded cover is {len(data)} bytes, above the {max_bytes} byte budget "
                f"even at -q:v {retry_level}"
            )
    return data


def _clamp_quality(quality: int) -> int:
    try:
        level = int(quality)
    except (TypeError, ValueError) as error:
        raise CoverFailedError(f"invalid JPEG quality: {quality!r}") from error
    # ffmpeg mjpeg accepts -q:v 2 (best) .. 31 (worst).
    return min(31, max(2, level))


def _encode_jpeg(command: list[str], *, timeout: int) -> bytes:
    completed = _run(command, timeout=timeout, error=CoverFailedError)
    data = completed.stdout or b""
    if not data.startswith(b"\xff\xd8"):
        raise CoverFailedError(
            "ffmpeg did not return JPEG data: " + (_summarize(completed.stderr) or "empty output")
        )
    return data


def _run(
    command: list[str],
    *,
    timeout: int,
    error: type[CoverFailedError] | type[VideoUnreadableError] = VideoUnreadableError,
) -> subprocess.CompletedProcess[bytes]:
    """Run a bundled tool without a console window and with a hard timeout."""
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as failure:
        raise error(f"{Path(command[0]).name} timed out after {timeout}s") from failure
    except OSError as failure:
        raise error(f"{Path(command[0]).name} could not be started: {failure}") from failure
    if completed.returncode != 0:
        summary = _summarize(completed.stderr)
        raise error(
            f"{Path(command[0]).name} exited with {completed.returncode}"
            + (f": {summary}" if summary else "")
        )
    return completed


def _load_json(raw: bytes | None) -> object:
    try:
        return json.loads(_decode(raw))
    except json.JSONDecodeError as error:
        raise VideoUnreadableError("ffprobe returned invalid JSON") from error


def _decode(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return value.decode("utf-8-sig")
    except UnicodeDecodeError:
        return value.decode("utf-8", errors="replace")


def _summarize(stderr: bytes | str | None, *, limit: int = _STDERR_SUMMARY_LIMIT) -> str:
    """Return the last meaningful stderr line, ANSI-stripped and length-capped."""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", _decode(stderr))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1][-limit:]


def _existing_file(path: str | Path) -> Path:
    candidate = Path(path)
    try:
        if not candidate.is_file():
            raise VideoNotFoundError(f"missing cover source: {candidate}")
        if candidate.stat().st_size <= 0:
            raise VideoUnreadableError(f"cover source is empty: {candidate}")
    except OSError as error:
        raise VideoUnreadableError(f"cover source cannot be read: {candidate}") from error
    return candidate


def _resolve_tool(name: str, override: str | Path | None) -> Path:
    """Locate ffmpeg/ffprobe: caller override first, then the component store.

    ``media_sink`` has no tool-path setting of its own (``UploadSettings`` carries
    none), so the override argument is how a caller injects the path its own
    component resolver already picked -- which is what ``gui/pages/bili_upload_page``
    does.

    没有 override 时曾经只看项目根的 ``tools/ffmpeg.exe`` 一处。组件管理器把 ffmpeg
    收编进 ``local_data/components/`` 并删掉 ``tools/`` 里那份之后，这条兜底就永远
    落空：磁盘上装着可用的 ffmpeg，不经 GUI 注入的调用方（测试、脚本、未来的直连
    路径）却只会拿到 ``ToolNotFoundError``。因此这里改成走同一个 ``ComponentResolver``
    ——它自己就按「托管库 → 旧版 ``tools/`` → PATH」的顺序找，旧布局照旧命中。

    延迟导入：正常路径由 GUI 注入路径，走不到这里；组件解析要读磁盘上的指针文件，
    不该在 ``media_sink`` 被 import 时就付这份代价。
    """
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
        raise ToolNotFoundError(name, f"configured path does not exist: {candidate}")

    from subforge_app.components import ComponentResolver

    # This helper intentionally keeps the directly injectable resolver seam:
    # callers that do not go through the desktop settings layer (including the
    # cover-builder integration) still resolve the managed component store.
    resolved = ComponentResolver().resolve("ffmpeg")
    if resolved.root is not None:
        executable = f"{name}.exe" if os.name == "nt" else name
        bundled = resolved.root / executable
        if bundled.is_file():
            return bundled

    found = shutil.which(name)
    if found:
        return Path(found)

    raise ToolNotFoundError(name, f"{name} not found and no path was provided")
