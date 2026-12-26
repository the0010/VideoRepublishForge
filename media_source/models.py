"""Immutable data transfer objects used by the online-video core."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping


def _empty_metadata() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True)
class OnlineVideoSettings:
    """Every field here is round-tripped by ``settings_to_mapping``.

    The one exception is ``cookies_path``: it is a legacy *input* migrated into
    ``auth_source``/``auth_file_path`` on load and deliberately never persisted.
    Never add a field that ``settings_to_mapping`` cannot write back -- a
    read-only field is a setting the user can neither change nor keep.
    """

    yt_dlp_path: str = ""
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    auth_source: str = "none"
    auth_file_path: str = ""
    auth_auto_refresh: bool = True
    #: 每次解析在线视频前，先用当前保存的 Cookie 来源刷新一次托管 Cookie。
    #: 与 ``auth_auto_refresh`` 是两件事：那一条只在托管 Cookie 已经失效时补救，
    #: 而站点通常在 Cookie 过期*之前*就开始要人机校验，等失效再刷已经晚了。
    auth_refresh_before_parse: bool = False
    cookie_cleaning_enabled: bool = True
    # Retained only for callers constructing the old DTO directly.  Settings
    # loading migrates this value to ``auth_file_path`` and never persists it.
    cookies_path: str = ""
    proxy: str = ""
    timeout_seconds: int = 30
    retries: int = 3
    preferred_audio_languages: tuple[str, ...] = ("orig", "en")
    po_token: str = ""
    pot_provider_enabled: bool = False
    pot_provider_timeout_seconds: int = 10
    download_thumbnail: bool = True
    embed_metadata: bool = True
    max_concurrent_downloads: int = 3
    #: 下载完成后自动跳转到该任务对应的页面（转录任务去语音转字幕页，
    #: 在线字幕任务去翻译页）。旧键名 ``auto_switch_to_whisper`` 仍可读入。
    auto_switch_to_result_page: bool = True
    #: 在线字幕导入翻译队列后自动开始翻译。转录那条路上的同名开关是语音转字幕页
    #: 的「转录完成后自动导入批量队列并翻译」；在线字幕根本不经过那一页，没有这个
    #: 开关就只能导入完停在那里等人手动点一次。
    auto_translate_subtitles: bool = True
    #: 清理在线字幕正文中的空白行与滚动字幕重复旧行；关闭时保留下载内容原样。
    normalize_online_subtitles: bool = False
    #: WinUI 的默认输出目录，Qt 设置对话框保留但不修改。
    output_dir: str = ""


@dataclass(frozen=True, slots=True)
class MediaFormat:
    format_id: str
    url: str
    ext: str
    protocol: str = ""
    filesize: int | None = None
    filesize_is_estimate: bool = False
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    tbr: float | None = None
    abr: float | None = None
    vcodec: str = "none"
    acodec: str = "none"
    language: str = ""
    language_preference: int | None = None
    format_note: str = ""
    audio_kind: str = "standard"

    @property
    def has_video(self) -> bool:
        return self.vcodec.lower() != "none"

    @property
    def has_audio(self) -> bool:
        return self.acodec.lower() != "none"

    @property
    def is_video_only(self) -> bool:
        return self.has_video and not self.has_audio

    @property
    def is_audio_only(self) -> bool:
        return self.has_audio and not self.has_video

    @property
    def is_muxed(self) -> bool:
        return self.has_video and self.has_audio


@dataclass(frozen=True, slots=True)
class SubtitleTrack:
    language: str
    url: str
    ext: str
    name: str = ""
    automatic: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    """How the yt-dlp invocation that actually succeeded was configured.

    Carries no secret: only whether cookies / the local POT Provider were in
    play and a human-readable reason, so the download can start from the exact
    configuration that parsing proved to work instead of re-enabling the very
    options that had just been rejected.
    """

    used_cookies: bool = True
    used_pot_provider: bool = True
    degradation_reason: str = ""


@dataclass(frozen=True, slots=True)
class MediaInfo:
    source_url: str
    media_id: str
    title: str
    duration_seconds: float | None
    formats: tuple[MediaFormat, ...]
    subtitles: tuple[SubtitleTrack, ...] = ()
    uploader: str = ""
    thumbnail_url: str = ""
    description: str = ""
    raw_metadata: Mapping[str, Any] = field(default_factory=_empty_metadata)
    # ``None`` means "no parse-time evidence"; the download then applies the
    # user's plain settings exactly as before.
    execution_profile: ExecutionProfile | None = None


@dataclass(frozen=True, slots=True)
class DownloadSelection:
    """What one queued task downloads: media streams, subtitles, or both.

    ``subtitle_languages`` is orthogonal to the format fields.  Non-empty with
    ``subtitle_only`` false is the common case behind "下载在线字幕并跳过转录":
    the video is downloaded exactly as any other task, and the site's own
    captions land next to it as an ``.srt`` sidecar, replacing Whisper rather
    than the download.  ``subtitle_only`` is the narrower kind: no format is
    selected at all, yt-dlp runs with ``--skip-download`` and the sidecar is the
    only artifact.  All kinds share this DTO so the queue, the sandbox and the
    commit path stay single-implementation; every consumer that reads
    ``format_spec`` must first ask whether this is a subtitle-only task, because
    that spec is empty by design.
    """

    video_format_id: str | None
    audio_format_id: str | None
    container: str
    audio_only: bool = False
    subtitle_only: bool = False
    subtitle_languages: tuple[str, ...] = ()
    #: True when the chosen track is an ASR/automatic caption rather than an
    #: author-provided one; it decides ``--write-auto-subs`` vs ``--write-subs``.
    subtitle_automatic: bool = False

    @property
    def wants_subtitles(self) -> bool:
        """Whether yt-dlp must write the site's captions for this task."""
        return bool(self.subtitle_languages)

    @property
    def format_spec(self) -> str:
        if self.video_format_id and self.audio_format_id:
            return f"{self.video_format_id}+{self.audio_format_id}"
        return self.video_format_id or self.audio_format_id or ""


@dataclass(frozen=True, slots=True)
class DownloadResult:
    output_path: str
    selection: DownloadSelection
    success: bool
    error_summary: str = ""
    degradation_reason: str = ""
    #: Committed path of the online-subtitle sidecar, when one was requested
    #: alongside the media.  Empty for plain media tasks; for a subtitle-only
    #: task the sidecar *is* ``output_path`` and this stays empty.
    subtitle_path: str = ""


@dataclass(frozen=True, slots=True)
class ValidationResult:
    valid: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProgressInfo:
    phase: str
    percent: float | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed_bytes_per_second: float | None = None
    eta_seconds: float | None = None
    filename: str = ""
    total_bytes_is_estimate: bool = False
