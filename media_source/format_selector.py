"""Media-format grouping, audio-language scoring, and merge-container selection.

Language alias table and matching steps adapted from FluentYTDL
(https://github.com/SakuraForgot/FluentYTDL, GPL-3.0), ``utils/format_scorer.py``;
modified for this project. See THIRD_PARTY_LICENSES/FluentYTDL-notice.md.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable, Sequence

from .errors import NoFormatsError, ValidationFailedError
from .models import DownloadSelection, MediaFormat, ValidationResult


_BCP47_ALIASES = {
    "zh-hans": {"zh-hans", "zh-cn", "zh-sg", "zh-simplified", "zh"},
    "zh-hant": {"zh-hant", "zh-tw", "zh-hk", "zh-mo", "zh-traditional", "zh"},
    "zh": {"zh", "zh-hans", "zh-cn", "zh-sg", "zh-hant", "zh-tw", "zh-hk", "zh-mo"},
    "en": {"en", "en-us", "en-gb", "en-au", "en-ca"},
}


def bcp47_matches(preferred: str, candidate: str) -> bool:
    preferred = preferred.strip().lower().replace("_", "-")
    candidate = candidate.strip().lower().replace("_", "-")
    if not preferred or not candidate:
        return False
    if preferred == candidate or candidate.startswith(f"{preferred}-"):
        return True
    aliases = _BCP47_ALIASES.get(preferred, {preferred})
    return candidate in aliases


class FormatSelector:
    """Select useful streams without relying on yt-dlp's implicit language sort."""

    @staticmethod
    def video_streams(formats: Iterable[MediaFormat]) -> tuple[MediaFormat, ...]:
        return tuple(media_format for media_format in formats if media_format.is_video_only)

    @staticmethod
    def audio_streams(formats: Iterable[MediaFormat]) -> tuple[MediaFormat, ...]:
        return tuple(media_format for media_format in formats if media_format.is_audio_only)

    @staticmethod
    def muxed_streams(formats: Iterable[MediaFormat]) -> tuple[MediaFormat, ...]:
        return tuple(media_format for media_format in formats if media_format.is_muxed)

    @staticmethod
    def language_rank(media_format: MediaFormat, preferred_languages: Sequence[str]) -> int:
        """Position of this stream's audio language in the user's preference list.

        Lower is better; a stream matching nothing sorts after every preference.
        Applies to muxed streams as much as to audio-only ones: YouTube ships one
        pre-muxed HLS rendition *per dubbed language*, so a language-blind pick
        hands the user a Japanese dub of an English video.
        """
        normalized_preferences = tuple(language.strip().lower() for language in preferred_languages if language.strip())
        for index, preference in enumerate(normalized_preferences):
            if preference == "orig" and media_format.audio_kind == "original":
                return index
            if bcp47_matches(preference, media_format.language):
                return index
        return len(normalized_preferences) + 1

    @staticmethod
    def provenance_rank(media_format: MediaFormat) -> int:
        """Lower is better: an original track beats a dub, a dub beats a synthetic one."""
        return {"original": 0, "dubbed": 1, "standard": 2, "ai": 3}.get(media_format.audio_kind, 2)

    @classmethod
    def audio_score(cls, media_format: MediaFormat, preferred_languages: Sequence[str]) -> tuple[int, int, float, float, int]:
        """Lower is better: language preference, track provenance, then bitrate."""
        return (
            cls.language_rank(media_format, preferred_languages),
            cls.provenance_rank(media_format),
            -(media_format.abr or 0),
            -(media_format.tbr or 0),
            -(media_format.filesize or 0),
        )

    def select_best_audio(
        self,
        formats: Iterable[MediaFormat],
        preferred_languages: Sequence[str],
    ) -> MediaFormat:
        choices = self.audio_streams(formats)
        if not choices:
            raise NoFormatsError("No audio-only stream is available.")
        return min(choices, key=lambda media_format: self.audio_score(media_format, preferred_languages))

    @staticmethod
    def is_mp4_compatible(video: MediaFormat, audio: MediaFormat | None = None) -> bool:
        video_codec = video.vcodec.lower()
        video_ok = video.ext.lower() in {"mp4", "m4v", "mov"} or any(
            codec in video_codec for codec in ("avc", "h264", "hev", "hvc")
        )
        if not video_ok:
            return False
        return audio is None or FormatSelector.is_m4a_compatible(audio)

    @staticmethod
    def is_m4a_compatible(audio: MediaFormat) -> bool:
        if not audio.has_audio or audio.has_video:
            return False
        codec = audio.acodec.lower()
        return audio.ext.lower() in {"m4a", "aac", "mp4", "3gp"} or "aac" in codec or "mp4a" in codec

    @staticmethod
    def normalize_ext(value: str) -> str:
        return value.strip().lower().lstrip(".")

    @classmethod
    def choose_container(
        cls,
        video: MediaFormat | None,
        audio: MediaFormat | None,
        *,
        audio_only: bool,
    ) -> str:
        """The container the finished file will actually have.

        Only a video+audio merge lets us *choose*: ``--merge-output-format``
        makes yt-dlp write the container we ask for.  A lone audio or muxed
        stream is downloaded verbatim with no remux, so its own extension is
        the answer -- claiming ``mkv`` for a file that lands as ``.webm`` made
        the selection, the task badge and the file on disk disagree.
        """
        if audio_only:
            if audio is None:
                return "mkv"
            return cls.normalize_ext(audio.ext) or ("m4a" if cls.is_m4a_compatible(audio) else "mkv")
        if video is not None and audio is None:
            return cls.normalize_ext(video.ext) or "mkv"
        if video and cls.is_mp4_compatible(video, audio):
            return "mp4"
        return "mkv"

    @staticmethod
    def validate_selection(
        formats: Iterable[MediaFormat],
        selection: DownloadSelection,
    ) -> ValidationResult:
        available = {media_format.format_id for media_format in formats}
        selected = tuple(format_id for format_id in (selection.video_format_id, selection.audio_format_id) if format_id)
        errors = tuple(f"Unknown format ID: {format_id}" for format_id in selected if format_id not in available)
        if not selected:
            errors += ("No format ID was selected.",)
        return ValidationResult(valid=not errors, errors=errors)

    def select(
        self,
        formats: Iterable[MediaFormat],
        preferred_languages: Sequence[str] = ("orig", "en"),
        *,
        audio_only: bool = False,
    ) -> DownloadSelection:
        all_formats = tuple(formats)
        if audio_only:
            audio = self.select_best_audio(all_formats, preferred_languages)
            return DownloadSelection(None, audio.format_id, self.choose_container(None, audio, audio_only=True), True)

        video_only = self.video_streams(all_formats)
        audio_only_streams = self.audio_streams(all_formats)
        if video_only and audio_only_streams:
            audio = self.select_best_audio(audio_only_streams, preferred_languages)
            video = max(video_only, key=self._video_score)
            return DownloadSelection(
                video.format_id,
                audio.format_id,
                self.choose_container(video, audio, audio_only=False),
            )
        muxed = self.muxed_streams(all_formats)
        if muxed:
            stream = max(muxed, key=lambda item: self.muxed_score(item, preferred_languages))
            return DownloadSelection(stream.format_id, None, self.choose_container(stream, None, audio_only=False))
        raise NoFormatsError("No video and audio combination is available.")

    # ------------------------------------------------------------ re-matching

    @staticmethod
    def _codec_family(codec: str) -> str:
        normalized = codec.lower()
        for family in ("avc", "h264", "hev", "hvc", "av01", "vp9", "vp09", "vp8", "opus", "mp4a", "aac", "ec-3", "flac"):
            if family in normalized:
                return {"h264": "avc", "hvc": "hev", "vp09": "vp9", "aac": "mp4a"}.get(family, family)
        return normalized.split(".")[0]

    @classmethod
    def _match_video(cls, old: MediaFormat, candidates: Sequence[MediaFormat]) -> MediaFormat | None:
        """Find the freshly parsed stream that is the same *quality* as ``old``.

        Format IDs are not stable across parses, but height is: it is the one
        attribute the user actually chose.  Everything else only breaks ties.
        """
        same_height = [item for item in candidates if (item.height or 0) == (old.height or 0)]
        if not same_height:
            return None
        old_family = cls._codec_family(old.vcodec)
        old_ext = cls.normalize_ext(old.ext)
        old_language = old.language.strip().lower()
        return min(
            same_height,
            key=lambda item: (
                # A muxed rendition carries its audio language: 16 HLS variants
                # share one height, so height alone would re-match a re-parsed
                # selection onto a different dub.
                bool(old_language) and item.language.strip().lower() != old_language,
                item.audio_kind != old.audio_kind,
                cls._codec_family(item.vcodec) != old_family,
                cls.normalize_ext(item.ext) != old_ext,
                abs((item.fps or 0) - (old.fps or 0)),
                abs((item.tbr or 0) - (old.tbr or 0)),
            ),
        )

    @classmethod
    def _match_audio(cls, old: MediaFormat, candidates: Sequence[MediaFormat]) -> MediaFormat | None:
        same_track = [
            item
            for item in candidates
            if item.audio_kind == old.audio_kind
            and (
                item.language.strip().lower() == old.language.strip().lower()
                or bcp47_matches(old.language, item.language)
            )
        ]
        if not same_track:
            return None
        old_family = cls._codec_family(old.acodec)
        return min(
            same_track,
            key=lambda item: (
                cls._codec_family(item.acodec) != old_family,
                abs((item.abr or 0) - (old.abr or 0)),
                abs((item.tbr or 0) - (old.tbr or 0)),
            ),
        )

    @classmethod
    def rematch_selection(
        cls,
        old_formats: Iterable[MediaFormat],
        new_formats: Iterable[MediaFormat],
        selection: DownloadSelection,
    ) -> DownloadSelection | None:
        """Re-resolve ``selection`` against ``new_formats`` by stable quality attributes.

        A re-parse hands back the same video with new format IDs, so reusing the
        old IDs makes ``validate_selection`` reject the retry immediately and the
        "重新解析并重试" recovery never actually recovers.  Returns ``None`` when
        the chosen quality is simply not on offer any more; the caller must then
        ask the user to pick again rather than guess.
        """
        if selection.subtitle_only:
            # 字幕任务不引用任何 format_id，重新解析没有任何东西会失效；
            # 走下面的按画质匹配只会得到 None，把一条本可重试的任务判死。
            return selection
        remapped = cls._remap_media_selection(old_formats, new_formats, selection)
        if remapped is None or not selection.wants_subtitles:
            return remapped
        # 重映射只重算 format_id/容器；字幕语言与作者/自动之分不依赖 format，
        # 漏掉它们会让「下载视频 + 在线字幕」的任务重试成一条纯视频任务。
        return replace(
            remapped,
            subtitle_languages=selection.subtitle_languages,
            subtitle_automatic=selection.subtitle_automatic,
        )

    @classmethod
    def _remap_media_selection(
        cls,
        old_formats: Iterable[MediaFormat],
        new_formats: Iterable[MediaFormat],
        selection: DownloadSelection,
    ) -> DownloadSelection | None:
        old_index = {item.format_id: item for item in old_formats}
        new_all = tuple(new_formats)
        old_video = old_index.get(selection.video_format_id or "")
        old_audio = old_index.get(selection.audio_format_id or "")

        if selection.audio_only:
            if old_audio is None:
                return None
            audio = cls._match_audio(old_audio, cls.audio_streams(new_all))
            if audio is None:
                return None
            return DownloadSelection(
                None, audio.format_id, cls.choose_container(None, audio, audio_only=True), True
            )

        if old_video is None:
            return None
        pool = cls.muxed_streams(new_all) if old_video.is_muxed else cls.video_streams(new_all)
        video = cls._match_video(old_video, pool)
        if video is None:
            return None
        if selection.audio_format_id is None:
            return DownloadSelection(
                video.format_id, None, cls.choose_container(video, None, audio_only=False)
            )
        if old_audio is None:
            return None
        audio = cls._match_audio(old_audio, cls.audio_streams(new_all))
        if audio is None:
            return None
        return DownloadSelection(
            video.format_id,
            audio.format_id,
            cls.choose_container(video, audio, audio_only=False),
        )

    @staticmethod
    def _video_score(media_format: MediaFormat) -> tuple[int, float, float, int]:
        return (
            media_format.height or 0,
            media_format.fps or 0,
            media_format.tbr or 0,
            media_format.filesize or 0,
        )

    @classmethod
    def muxed_score(
        cls,
        media_format: MediaFormat,
        preferred_languages: Sequence[str] = ("orig", "en"),
    ) -> tuple[int, int, int, float, float, int]:
        """Higher is better: audio language first, only then picture quality.

        Language outranks resolution deliberately.  When YouTube forces SABR the
        only downloadable streams are pre-muxed HLS renditions, one per dubbed
        language, all at the same resolutions -- so ranking by height alone picks
        whichever dub happens to come first in the manifest.  A slightly smaller
        picture in the language the user asked for beats a perfect picture in a
        language they cannot understand.
        """
        return (
            -cls.language_rank(media_format, preferred_languages),
            -cls.provenance_rank(media_format),
            *cls._video_score(media_format),
        )


def require_valid_selection(formats: Iterable[MediaFormat], selection: DownloadSelection) -> None:
    result = FormatSelector.validate_selection(formats, selection)
    if not result.valid:
        raise ValidationFailedError("; ".join(result.errors))
