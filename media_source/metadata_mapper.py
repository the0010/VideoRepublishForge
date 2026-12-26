"""Convert yt-dlp's loose JSON document into clean immutable media DTOs."""

from __future__ import annotations

import math
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .models import MediaFormat, MediaInfo, SubtitleTrack


class MetadataMapper:
    """Defensively map only fields needed by downloading and diagnostics."""

    _RAW_METADATA_FIELDS = (
        "extractor",
        "extractor_key",
        "webpage_url",
        "original_url",
        "uploader",
        "uploader_id",
        "channel",
        "upload_date",
        "availability",
        "live_status",
    )

    def map(self, raw: Mapping[str, Any], source_url: str = "") -> MediaInfo:
        media_id = self._text(raw.get("id"))
        resolved_source_url = self._first_text(raw, "webpage_url", "original_url", "url") or self._text(source_url)
        title = self._text(raw.get("title")) or media_id or "Untitled video"
        formats = tuple(self._map_formats(raw.get("formats")))
        subtitles = tuple(self._map_subtitles(raw))
        raw_metadata = MappingProxyType(
            {
                key: self._freeze_json(raw[key])
                for key in self._RAW_METADATA_FIELDS
                if key in raw and raw[key] not in (None, "")
            }
        )
        return MediaInfo(
            source_url=resolved_source_url,
            media_id=media_id,
            title=title,
            duration_seconds=self._duration(raw.get("duration")),
            formats=formats,
            subtitles=subtitles,
            uploader=self._first_text(raw, "uploader", "channel", "creator"),
            thumbnail_url=self._thumbnail_url(raw.get("thumbnails"), raw.get("thumbnail")),
            description=self._text(raw.get("description")),
            raw_metadata=raw_metadata,
        )

    def _map_formats(self, value: Any) -> Iterable[MediaFormat]:
        if not isinstance(value, list):
            return ()
        formats: list[MediaFormat] = []
        seen: set[str] = set()
        for raw_format in value:
            if not isinstance(raw_format, Mapping):
                continue
            format_id = self._text(raw_format.get("format_id"))
            # `url` 不是可下载性的判据：下载命令只用 `-f <format_id>` 加页面
            # URL，全项目没有任何 MediaFormat.url 的消费者。只有 manifest_url /
            # fragment_base_url 的档位照样能下，按 url 过滤等于静默丢清晰度。
            url = self._text(raw_format.get("url"))
            if not format_id or format_id in seen:
                continue
            vcodec = self._codec(raw_format.get("vcodec"))
            acodec = self._codec(raw_format.get("acodec"))
            if vcodec == "none" and acodec == "none":
                continue
            filesize = self._positive_int(raw_format.get("filesize"))
            filesize_approx = self._positive_int(raw_format.get("filesize_approx"))
            seen.add(format_id)
            formats.append(
                MediaFormat(
                    format_id=format_id,
                    url=url,
                    ext=self._text(raw_format.get("ext")).lower(),
                    protocol=self._text(raw_format.get("protocol")),
                    filesize=filesize or filesize_approx,
                    filesize_is_estimate=filesize is None and filesize_approx is not None,
                    width=self._positive_int(raw_format.get("width")),
                    height=self._positive_int(raw_format.get("height")),
                    fps=self._nonnegative_number(raw_format.get("fps")),
                    tbr=self._nonnegative_number(raw_format.get("tbr")),
                    abr=self._nonnegative_number(raw_format.get("abr")),
                    vcodec=vcodec,
                    acodec=acodec,
                    language=self._text(raw_format.get("language")).lower(),
                    language_preference=self._integer(raw_format.get("language_preference")),
                    format_note=self._text(raw_format.get("format_note")),
                    audio_kind=self._audio_kind(raw_format),
                )
            )
        return formats

    def _map_subtitles(self, raw: Mapping[str, Any]) -> Iterable[SubtitleTrack]:
        tracks: list[SubtitleTrack] = []
        seen: set[tuple[str, str]] = set()
        for field, automatic in (("subtitles", False), ("automatic_captions", True)):
            by_language = raw.get(field)
            if not isinstance(by_language, Mapping):
                continue
            for language, entries in by_language.items():
                normalized_language = self._text(language).lower()
                if not normalized_language or not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    url = self._text(entry.get("url"))
                    ext = self._text(entry.get("ext")).lower()
                    key = (normalized_language, url)
                    if not url or not ext or key in seen:
                        continue
                    seen.add(key)
                    tracks.append(
                        SubtitleTrack(
                            language=normalized_language,
                            url=url,
                            ext=ext,
                            name=self._text(entry.get("name")),
                            automatic=automatic,
                        )
                    )
        return tracks

    @staticmethod
    def _text(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    def _first_text(self, raw: Mapping[str, Any], *keys: str) -> str:
        for key in keys:
            value = self._text(raw.get(key))
            if value:
                return value
        return ""

    @staticmethod
    def _codec(value: Any) -> str:
        return value.strip().lower() if isinstance(value, str) and value.strip() else "none"

    @staticmethod
    def _integer(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _positive_int(cls, value: Any) -> int | None:
        result = cls._integer(value)
        return result if result and result > 0 else None

    @staticmethod
    def _nonnegative_number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) and result >= 0 else None

    @classmethod
    def _duration(cls, value: Any) -> float | None:
        duration = cls._nonnegative_number(value)
        return duration if duration is not None and duration <= 7 * 24 * 60 * 60 else None

    @staticmethod
    def _thumbnail_url(thumbnails: Any, fallback: Any) -> str:
        if isinstance(thumbnails, list):
            candidates = [item for item in thumbnails if isinstance(item, Mapping)]
            for candidate in reversed(candidates):
                url = candidate.get("url")
                if isinstance(url, str) and url.strip():
                    return url.strip()
        return fallback.strip() if isinstance(fallback, str) else ""

    def _audio_kind(self, raw_format: Mapping[str, Any]) -> str:
        audio_track = raw_format.get("audio_track")
        if isinstance(audio_track, Mapping):
            if audio_track.get("audio_is_original") is True:
                return "original"
            kind = self._text(audio_track.get("audio_kind")).lower()
            if kind:
                return self._normalize_audio_kind(kind)
        note = " ".join(
            self._text(raw_format.get(key)).lower() for key in ("format_note", "format", "language")
        )
        return self._normalize_audio_kind(note)

    @staticmethod
    def _normalize_audio_kind(value: str) -> str:
        if "original" in value or "orig" in value:
            return "original"
        if any(token in value for token in ("auto", "translated", "translation", " ai", "synth")):
            return "ai"
        if any(token in value for token in ("dub", "dubbing", "voiceover")):
            return "dubbed"
        return "standard"

    @classmethod
    def _freeze_json(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            return MappingProxyType({str(key): cls._freeze_json(item) for key, item in value.items()})
        if isinstance(value, list):
            return tuple(cls._freeze_json(item) for item in value)
        return value
