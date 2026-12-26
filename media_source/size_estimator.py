"""Byte sizes for streams that have not been downloaded yet.

yt-dlp only fills ``filesize`` for a minority of entries: DASH/HLS formats --
which is what every modern site serves for the higher resolutions -- carry
``filesize_approx`` at best and frequently neither.  Falling back to
``bitrate x duration`` is exactly what yt-dlp's own ``-F`` listing does, so a
missing field degrades into an approximate number the user can still judge a
download by instead of an empty cell.

Every result is paired with an ``is_estimate`` flag so callers can mark the
approximate ones; a size that is merely *unknown* comes back as ``None`` and
must never be rendered as ``0 B``.
"""

from __future__ import annotations

from .models import DownloadSelection, MediaFormat, MediaInfo


def estimate_format_size(
    media_format: MediaFormat,
    duration_seconds: float | None,
) -> tuple[int | None, bool]:
    """Bytes one stream will occupy, plus whether the number is approximate."""
    if media_format.filesize is not None:
        return media_format.filesize, media_format.filesize_is_estimate
    bitrate = media_format.tbr or media_format.abr
    if not bitrate or not duration_seconds:
        return None, True
    return int(bitrate * 1000 / 8 * duration_seconds), True


def estimate_selection_size(
    media: MediaInfo,
    selection: DownloadSelection,
) -> tuple[int | None, bool]:
    """Total bytes of everything ``selection`` downloads (video plus audio).

    A single unknown stream makes the whole total unknown: reporting the video
    track alone as "the size" of a video+audio merge understates it by however
    much the audio weighs.
    """
    formats = {item.format_id: item for item in media.formats}
    selected_ids = tuple(
        format_id
        for format_id in (selection.video_format_id, selection.audio_format_id)
        if format_id
    )
    if not selected_ids:
        return None, True
    total = 0
    estimated = False
    for format_id in selected_ids:
        media_format = formats.get(format_id)
        if media_format is None:
            return None, True
        size, is_estimate = estimate_format_size(media_format, media.duration_seconds)
        if size is None:
            return None, True
        total += size
        estimated = estimated or is_estimate
    return total, estimated
