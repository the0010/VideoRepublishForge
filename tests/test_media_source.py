from __future__ import annotations

import dataclasses
import errno
import io
import json
import logging
import subprocess
from pathlib import Path
from threading import Event
from types import MappingProxyType

import pytest

from media_source.embedded_metadata import from_media_info, read_embedded_metadata
from media_source.errors import (
    AccessDeniedError,
    CancelledError,
    CookieHeaderTooLargeError,
    CookieOrLoginRequiredError,
    DiskFullError,
    EmptyJsonError,
    FileAlreadyExistsError,
    FileLockedError,
    FormatUnavailableError,
    HttpError,
    InvalidJsonError,
    NetworkError,
    NoFormatsError,
    PathTooLongError,
    ParseFailedError,
    PermissionDeniedError,
    RecoveryAction,
    RobotVerificationError,
    UnsupportedUrlError,
    classify_os_error,
    classify_yt_dlp_error,
)
from media_source.auth.cookie_cleaner import CookieCleaner
from media_source.auth.cookie_sentinel import CookieSentinel
from media_source.download_service import DownloadService
from media_source.format_selector import FormatSelector, bcp47_matches
from media_source.metadata_mapper import MetadataMapper
from media_source.models import (
    DownloadSelection,
    ExecutionProfile,
    MediaFormat,
    MediaInfo,
    OnlineVideoSettings,
)
from media_source.size_estimator import estimate_format_size, estimate_selection_size
from media_source.auth.pot_manager import PotProviderStatus
from media_source.auth.auth_service import AuthService, CookieCredential
from media_source.settings import (
    load_online_video_settings,
    save_online_video_settings,
    settings_from_mapping,
    settings_to_mapping,
)
from media_source.yt_dlp_parser import YtDlpParser
from media_source.yt_dlp_runner import ProcessOutput, YtDlpRunner


def _format(
    format_id: str,
    *,
    ext: str = "m4a",
    vcodec: str = "none",
    acodec: str = "aac",
    language: str = "en",
    audio_kind: str = "standard",
    abr: float | None = 128,
    height: int | None = None,
) -> MediaFormat:
    return MediaFormat(
        format_id=format_id,
        url=f"https://example.test/{format_id}",
        ext=ext,
        vcodec=vcodec,
        acodec=acodec,
        language=language,
        audio_kind=audio_kind,
        abr=abr,
        height=height,
    )


class _FakeRunner:
    def __init__(self, stdout: str, stderr: str = "", returncode: int = 0) -> None:
        self.output = ProcessOutput(("yt-dlp",), returncode, stdout, stderr)

    def build_metadata_command(self, url: str, *, use_cookies: bool = True) -> list[str]:
        return ["yt-dlp", "-J", "--no-playlist", url]

    def run(self, command, cancel_event=None) -> ProcessOutput:
        return self.output

    @staticmethod
    def error_summary(stdout: str, stderr: str) -> str:
        return stderr or stdout


class _SequenceRunner:
    def __init__(self, outputs: list[ProcessOutput]) -> None:
        self.outputs = iter(outputs)
        self.commands: list[tuple[str, bool, str]] = []

    def build_metadata_command(
        self,
        url: str,
        *,
        use_cookies: bool = True,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
    ) -> list[str]:
        self.commands.append((url, use_cookies, pot_provider_url))
        return ["yt-dlp", "-J", url]

    def run(self, command, cancel_event=None) -> ProcessOutput:
        return next(self.outputs)

    @staticmethod
    def error_summary(stdout: str, stderr: str) -> str:
        return stderr or stdout

    @staticmethod
    def pot_provider_url(requested_url: str) -> str:
        return requested_url


class _PotManager:
    def __init__(self) -> None:
        self.stopped = False
        self.released_stop_when_idle: list[bool] = []
        self.degraded_reasons: list[str] = []

    def start_if_enabled(self) -> PotProviderStatus:
        return PotProviderStatus(True, True, "http://127.0.0.1:4416")

    def stop(self) -> None:
        self.stopped = True

    def release(self, *, stop_when_idle: bool = False) -> None:
        self.released_stop_when_idle.append(stop_when_idle)

    def report_degraded(self, reason: str) -> None:
        self.degraded_reasons.append(reason)


class _AuthService:
    def resolve_cookie(self, *, use_cookies: bool = True) -> CookieCredential:
        return CookieCredential(Path("C:/cookies.txt") if use_cookies else None, "firefox", None)


def test_settings_loads_standalone_json_and_defaults(tmp_path: Path):
    settings_path = tmp_path / "online_video_settings.json"
    settings_path.write_text(
        json.dumps({"timeout_seconds": "12", "preferred_audio_languages": ["zh-Hans", "en"]}),
        encoding="utf-8",
    )

    settings = load_online_video_settings(settings_path)

    assert settings.timeout_seconds == 12
    assert settings.preferred_audio_languages == ("zh-Hans", "en")
    assert settings.cookie_cleaning_enabled
    assert settings.download_thumbnail
    assert settings.embed_metadata


def test_settings_fall_back_to_defaults_when_standalone_json_is_missing(tmp_path: Path):
    settings = load_online_video_settings(tmp_path / "missing.json")

    assert settings == OnlineVideoSettings()


def test_settings_save_writes_only_standalone_core_fields(tmp_path: Path):
    settings_path = tmp_path / "online_video_settings.json"
    settings = OnlineVideoSettings(
        yt_dlp_path="C:/tools/yt-dlp.exe",
        auth_source="chrome",
        preferred_audio_languages=("ja", "en"),
    )

    save_online_video_settings(settings, settings_path)

    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["yt_dlp_path"] == "C:/tools/yt-dlp.exe"
    assert saved["preferred_audio_languages"] == ["ja", "en"]
    assert saved["max_concurrent_downloads"] == 3
    assert saved["auto_switch_to_result_page"] is True
    assert saved["auto_translate_subtitles"] is True
    assert "download_dir" not in saved
    assert "auto_transcribe" not in saved


def test_retired_settings_fields_are_dropped_from_the_dto_and_the_mapping():
    """``download_dir``/``auto_transcribe`` were readable but never written or consumed."""
    field_names = {field.name for field in dataclasses.fields(OnlineVideoSettings)}

    assert "download_dir" not in field_names
    assert "auto_transcribe" not in field_names
    # Loading a legacy payload that still carries them must not explode.
    settings = settings_from_mapping({"download_dir": "D:/old", "auto_transcribe": True, "retries": 7})
    assert settings.retries == 7
    assert "download_dir" not in settings_to_mapping(settings)


def test_online_video_settings_round_trip_every_active_field():
    """Every active field must survive save -> load; the schema may not be write-only."""
    field_names = {field.name for field in dataclasses.fields(OnlineVideoSettings)}
    # ``cookies_path`` is the one documented legacy input: it is migrated into
    # ``auth_source``/``auth_file_path`` on load and deliberately never persisted.
    assert field_names - {"cookies_path"} == set(settings_to_mapping(OnlineVideoSettings()))

    settings = OnlineVideoSettings(
        yt_dlp_path="C:/tools/yt-dlp.exe",
        ffmpeg_path="C:/tools/ffmpeg.exe",
        ffprobe_path="C:/tools/ffprobe.exe",
        auth_source="chrome",
        auth_file_path="C:/tools/cookies.txt",
        auth_auto_refresh=False,
        auth_refresh_before_parse=True,
        cookie_cleaning_enabled=False,
        proxy="http://proxy.test:8080",
        timeout_seconds=45,
        retries=7,
        preferred_audio_languages=("ja", "en"),
        po_token="token-value",
        pot_provider_enabled=True,
        pot_provider_timeout_seconds=25,
        download_thumbnail=False,
        embed_metadata=False,
        max_concurrent_downloads=6,
        auto_switch_to_result_page=False,
    )

    assert settings_from_mapping(settings_to_mapping(settings)) == settings


def test_settings_keeps_the_legacy_auto_switch_choice_under_its_new_key():
    """改名不得让已经关掉自动跳转的用户在升级后又被自动切页。"""
    migrated = settings_from_mapping({"auto_switch_to_whisper": False})

    assert migrated.auto_switch_to_result_page is False
    # 迁移后只写新键，和 ``cookies_path`` 一样是只读入不回写的旧键。
    assert "auto_switch_to_whisper" not in settings_to_mapping(migrated)
    # 新键优先：两个键同时存在时以用户当前这一版的选择为准。
    both = settings_from_mapping(
        {"auto_switch_to_whisper": False, "auto_switch_to_result_page": True}
    )
    assert both.auto_switch_to_result_page is True


def test_settings_migrates_legacy_cookie_path_and_drops_default_audio_mode():
    settings = settings_from_mapping({"cookies_path": "C:/cookies.txt", "default_audio_only": True})

    assert settings.auth_source == "file"
    assert settings.auth_file_path == "C:/cookies.txt"
    assert not hasattr(settings, "default_audio_only")


def test_settings_parses_false_boolean_strings_from_legacy_json(tmp_path: Path):
    settings_path = tmp_path / "online_video_settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "auth_auto_refresh": "false",
                "auth_refresh_before_parse": "yes",
                "pot_provider_enabled": "0",
                "download_thumbnail": "no",
            }
        ),
        encoding="utf-8",
    )

    settings = load_online_video_settings(settings_path)

    assert settings.auth_auto_refresh is False
    assert settings.auth_refresh_before_parse is True
    assert settings.pot_provider_enabled is False
    assert settings.download_thumbnail is False


def test_metadata_mapper_cleans_invalid_formats_and_duration():
    media = MetadataMapper().map(
        {
            "id": "video-id",
            "title": "   ",
            "webpage_url": "https://example.test/video",
            "duration": float("nan"),
            "formats": [
                # 批次 8b（S4 P3）：可下载性只看 format_id——下载命令用
                # `-f <format_id>` 加页面 URL，MediaFormat.url 全项目无消费者。
                # 这一档改为「没有 format_id」，仍是必须被清掉的无效档位。
                {"format_id": "", "url": "https://no-id", "vcodec": "avc1", "acodec": "none"},
                {"format_id": "bad-codecs", "url": "https://bad", "vcodec": "none", "acodec": "none"},
                {
                    "format_id": "good",
                    "url": "https://good",
                    "ext": "M4A",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "filesize_approx": 321,
                },
            ],
            "subtitles": {"en": [{"url": "https://sub", "ext": "vtt"}]},
        }
    )

    assert media.title == "video-id"
    assert media.duration_seconds is None
    assert [item.format_id for item in media.formats] == ["good"]
    assert media.formats[0].filesize == 321
    assert media.formats[0].filesize_is_estimate is True
    assert media.formats[0].ext == "m4a"
    assert media.subtitles[0].language == "en"


def test_size_estimator_prefers_the_reported_filesize_over_the_bitrate_guess():
    exact = MediaFormat("v", "https://cdn", "mp4", filesize=1024, vcodec="avc1", tbr=9999)
    approx = MediaFormat(
        "a", "https://cdn", "m4a", filesize=512, filesize_is_estimate=True, acodec="mp4a"
    )

    assert estimate_format_size(exact, 100) == (1024, False)
    assert estimate_format_size(approx, 100) == (512, True)


def test_size_estimator_falls_back_to_bitrate_times_duration():
    """DASH 档位通常两个 filesize 字段都没有，只留下码率。"""
    video = MediaFormat("v", "https://cdn", "mp4", vcodec="avc1", tbr=1000)
    audio = MediaFormat("a", "https://cdn", "m4a", acodec="mp4a", abr=128)

    assert estimate_format_size(video, 60) == (1000 * 1000 / 8 * 60, True)
    assert estimate_format_size(audio, 60) == (128 * 1000 / 8 * 60, True)
    # 没有时长或没有码率时是「未知」，不得退化成 0。
    assert estimate_format_size(video, None) == (None, True)
    assert estimate_format_size(MediaFormat("x", "https://cdn", "mp4", vcodec="avc1"), 60) == (
        None,
        True,
    )


def test_selection_size_sums_both_streams_and_stays_unknown_if_one_is():
    media = MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Example video",
        duration_seconds=100,
        formats=(
            MediaFormat("video", "https://cdn", "mp4", vcodec="avc1", filesize=1_000_000),
            MediaFormat("audio", "https://cdn", "m4a", acodec="mp4a", abr=128),
            MediaFormat("mystery", "https://cdn", "webm", vcodec="vp9"),
        ),
    )

    assert estimate_selection_size(media, DownloadSelection("video", "audio", "mp4")) == (
        1_000_000 + 1_600_000,
        True,
    )
    assert estimate_selection_size(media, DownloadSelection("video", None, "mp4")) == (
        1_000_000,
        False,
    )
    # 合并下载里少了一路就整体未知：只报视频那一路会低报整个下载量。
    assert estimate_selection_size(media, DownloadSelection("mystery", "audio", "mkv")) == (
        None,
        True,
    )
    assert estimate_selection_size(media, DownloadSelection("gone", None, "mp4")) == (None, True)


def test_metadata_mapper_captures_uploader_id_into_raw_metadata():
    media = MetadataMapper().map({"id": "video-id", "title": "T", "uploader_id": "@Ozryl"})

    assert media.raw_metadata["uploader_id"] == "@Ozryl"


def test_parser_rejects_invalid_json_empty_formats_and_collections():
    parser = YtDlpParser(_FakeRunner("not json"))
    with pytest.raises(InvalidJsonError):
        parser.parse("https://example.test/video")

    parser = YtDlpParser(_FakeRunner(""))
    with pytest.raises(EmptyJsonError):
        parser.parse("https://example.test/video")

    parser = YtDlpParser(_FakeRunner(json.dumps({"id": "x", "webpage_url": "https://x", "formats": []})))
    with pytest.raises(NoFormatsError):
        parser.parse("https://example.test/video")

    parser = YtDlpParser(_FakeRunner(json.dumps({"_type": "playlist", "entries": []})))
    with pytest.raises(UnsupportedUrlError):
        parser.parse("https://example.test/video")


def test_parser_classifies_nonzero_robot_failure_for_cookie_free_retry():
    parser = YtDlpParser(_FakeRunner("", "ERROR: Sign in to confirm you're not a bot", 1))

    with pytest.raises(RobotVerificationError) as error:
        parser.parse("https://example.test/video")

    assert error.value.can_retry_without_cookies is True


def test_parser_classifies_nonzero_cookie_failure_for_cookie_free_retry():
    parser = YtDlpParser(_FakeRunner("", "ERROR: Login required; use --cookies", 1))

    with pytest.raises(CookieOrLoginRequiredError) as error:
        parser.parse("https://example.test/video")

    assert error.value.can_retry_without_cookies is True


def test_parser_nonzero_exit_is_parse_failure():
    parser = YtDlpParser(_FakeRunner("", "ERROR: extractor failed", 1))

    with pytest.raises(ParseFailedError):
        parser.parse("https://example.test/video")


def test_parser_retries_cookie_backed_format_failure_without_cookies():
    success = json.dumps(
        {
            "id": "video-id",
            "webpage_url": "https://example.test/video",
            "formats": [{"format_id": "good", "url": "https://example.test/good", "vcodec": "avc1"}],
        }
    )
    runner = _SequenceRunner(
        [
            ProcessOutput(("yt-dlp",), 1, "", "ERROR: Requested format is not available"),
            ProcessOutput(("yt-dlp",), 0, success, ""),
        ]
    )
    parser = YtDlpParser(runner, auth_service=_AuthService())

    media = parser.parse("https://example.test/video")

    assert media.formats[0].format_id == "good"
    assert [command[1] for command in runner.commands] == [True, False]


def test_parser_retries_failed_pot_metadata_without_the_provider():
    success = json.dumps(
        {
            "id": "video-id",
            "webpage_url": "https://example.test/video",
            "formats": [{"format_id": "good", "url": "https://example.test/good", "vcodec": "avc1"}],
        }
    )
    runner = _SequenceRunner(
        [
            ProcessOutput(("yt-dlp",), 1, "", "ERROR: extractor failed"),
            ProcessOutput(("yt-dlp",), 0, success, ""),
        ]
    )
    pot_manager = _PotManager()
    parser = YtDlpParser(runner, pot_manager=pot_manager)

    media = parser.parse("https://example.test/video")

    assert media.formats[0].format_id == "good"
    assert [command[2] for command in runner.commands] == ["http://127.0.0.1:4416", ""]
    assert pot_manager.released_stop_when_idle == [True]


def test_successful_parse_releases_its_pot_lease():
    success = json.dumps(
        {
            "id": "video-id",
            "webpage_url": "https://example.test/video",
            "formats": [{"format_id": "good", "url": "https://example.test/good", "vcodec": "avc1"}],
        }
    )
    runner = _SequenceRunner([ProcessOutput(("yt-dlp",), 0, success, "")])
    pot_manager = _PotManager()
    parser = YtDlpParser(runner, pot_manager=pot_manager)

    media = parser.parse("https://example.test/video")

    assert media.formats[0].format_id == "good"
    assert pot_manager.released_stop_when_idle == [False]


class _CancellingRunner:
    """A runner whose provider URL is never usable and whose run() always cancels."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, bool, str]] = []

    def build_metadata_command(
        self,
        url: str,
        *,
        use_cookies: bool = True,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
    ) -> list[str]:
        self.commands.append((url, use_cookies, pot_provider_url))
        return ["yt-dlp", "-J", url]

    def run(self, command, cancel_event=None):
        raise CancelledError()

    @staticmethod
    def error_summary(stdout: str, stderr: str) -> str:
        return stderr or stdout

    @staticmethod
    def pot_provider_url(requested_url: str) -> str:
        return ""


def test_cancel_after_unusable_provider_releases_exactly_once():
    """Regression guard: the unusable-provider branch already released the lease;
    a naive finally must not release it a second time on top of that."""
    runner = _CancellingRunner()
    pot_manager = _PotManager()
    parser = YtDlpParser(runner, pot_manager=pot_manager)

    with pytest.raises(CancelledError):
        parser.parse("https://example.test/video")

    assert pot_manager.released_stop_when_idle == [False]
    assert not pot_manager.stopped, "an over-release must never force-stop a shared provider"


_PARSE_SUCCESS = json.dumps(
    {
        "id": "video-id",
        "webpage_url": "https://example.test/video",
        "formats": [{"format_id": "good", "url": "https://example.test/good", "vcodec": "avc1"}],
    }
)


def test_parser_records_the_cookie_free_profile_it_finally_succeeded_with():
    runner = _SequenceRunner(
        [
            ProcessOutput(("yt-dlp",), 1, "", "ERROR: Requested format is not available"),
            ProcessOutput(("yt-dlp",), 0, _PARSE_SUCCESS, ""),
        ]
    )
    parser = YtDlpParser(runner, auth_service=_AuthService())

    media = parser.parse("https://example.test/video")

    assert media.execution_profile is not None
    assert media.execution_profile.used_cookies is False
    assert media.execution_profile.degradation_reason


def test_parser_records_dropping_the_pot_provider_in_its_profile():
    runner = _SequenceRunner(
        [
            ProcessOutput(("yt-dlp",), 1, "", "ERROR: extractor failed"),
            ProcessOutput(("yt-dlp",), 0, _PARSE_SUCCESS, ""),
        ]
    )
    parser = YtDlpParser(runner, pot_manager=_PotManager())

    media = parser.parse("https://example.test/video")

    assert media.execution_profile is not None
    assert media.execution_profile.used_pot_provider is False
    assert media.execution_profile.degradation_reason


def test_parser_profile_reports_a_clean_run_without_degradation():
    runner = _SequenceRunner([ProcessOutput(("yt-dlp",), 0, _PARSE_SUCCESS, "")])
    parser = YtDlpParser(runner, auth_service=_AuthService(), pot_manager=_PotManager())

    media = parser.parse("https://example.test/video")

    assert media.execution_profile == ExecutionProfile(
        used_cookies=True, used_pot_provider=True, degradation_reason=""
    )


def test_successful_parse_does_not_claim_a_missing_gvs_token_was_used():
    warning = (
        "WARNING: [youtube] video-id: mweb client https formats require a GVS "
        "PO Token which was not provided. They will be skipped"
    )
    manager = _PotManager()
    runner = _SequenceRunner([ProcessOutput(("yt-dlp",), 0, _PARSE_SUCCESS, warning)])

    media = YtDlpParser(runner, pot_manager=manager).parse("https://example.test/video")

    assert media.execution_profile is not None
    assert media.execution_profile.used_pot_provider is False
    assert "GVS PO Token" in media.execution_profile.degradation_reason
    assert manager.degraded_reasons == [media.execution_profile.degradation_reason]


def test_successful_parse_does_not_claim_rotated_cookies_were_used():
    warning = (
        "WARNING: [youtube] The provided YouTube account cookies are no longer valid. "
        "They have likely been rotated in the browser as a security measure."
    )
    runner = _SequenceRunner([ProcessOutput(("yt-dlp",), 0, _PARSE_SUCCESS, warning)])

    media = YtDlpParser(runner, auth_service=_AuthService()).parse(
        "https://example.test/video"
    )

    assert media.execution_profile is not None
    assert media.execution_profile.used_cookies is False
    assert "Cookie" in media.execution_profile.degradation_reason


def test_execution_profile_never_carries_a_secret():
    profile = ExecutionProfile(used_cookies=True, used_pot_provider=True)

    assert {field.name for field in dataclasses.fields(ExecutionProfile)} == {
        "used_cookies",
        "used_pot_provider",
        "degradation_reason",
    }
    assert isinstance(profile.used_cookies, bool)


def test_single_stream_container_reports_the_actual_source_extension():
    """Nothing remuxes a lone stream, so mp4/mkv labels on a .webm would be a lie."""
    muxed_webm = _format("muxed", ext="webm", vcodec="vp9", acodec="opus", height=720)
    opus = _format("opus", ext="webm", acodec="opus")
    muxed_mp4 = _format("muxed-mp4", ext="mp4", vcodec="avc1", acodec="aac", height=720)

    assert FormatSelector.choose_container(muxed_webm, None, audio_only=False) == "webm"
    assert FormatSelector.choose_container(None, opus, audio_only=True) == "webm"
    assert FormatSelector.choose_container(muxed_mp4, None, audio_only=False) == "mp4"


def test_selecting_a_muxed_only_media_reports_its_own_container():
    selector = FormatSelector()
    muxed = _format("muxed", ext="webm", vcodec="vp9", acodec="opus", height=720)

    assert selector.select((muxed,)).container == "webm"


def _stream(format_id: str, **overrides) -> MediaFormat:
    values = dict(
        ext="mp4",
        vcodec="avc1.640028",
        acodec="none",
        language="",
        audio_kind="standard",
        abr=None,
        height=1080,
    )
    values.update(overrides)
    return _format(format_id, **values)


def test_rematch_selection_maps_stale_ids_onto_equivalent_new_streams():
    old = (
        _stream("137"),
        _format("140", ext="m4a", acodec="mp4a.40.2", language="en", audio_kind="original", abr=128),
    )
    new = (
        _stream("137-2024"),
        _format("140-2024", ext="m4a", acodec="mp4a.40.2", language="en", audio_kind="original", abr=128),
        _format("251", ext="webm", acodec="opus", language="en", audio_kind="original", abr=160),
    )

    rematched = FormatSelector.rematch_selection(old, new, DownloadSelection("137", "140", "mp4"))

    assert rematched == DownloadSelection("137-2024", "140-2024", "mp4")


def test_rematch_selection_refuses_when_the_selected_quality_disappeared():
    old = (_stream("137"), _format("140"))
    new = (_stream("136", height=720), _format("140b"))

    assert FormatSelector.rematch_selection(old, new, DownloadSelection("137", "140", "mp4")) is None


def test_rematch_selection_recomputes_the_container_for_the_new_streams():
    """Same 1080p/en quality, different codecs: the container must follow the streams."""
    old = (_stream("137"), _format("140", ext="m4a", acodec="mp4a.40.2", abr=128))
    new = (
        _stream("248", ext="webm", vcodec="vp9"),
        _format("251", ext="webm", acodec="opus", abr=128),
    )

    rematched = FormatSelector.rematch_selection(old, new, DownloadSelection("137", "140", "mp4"))

    assert rematched == DownloadSelection("248", "251", "mkv")


def test_rematch_selection_handles_audio_only_and_muxed_selections():
    old_audio = (_format("140", ext="m4a", acodec="mp4a.40.2", language="en", abr=128),)
    new_audio = (_format("140-x", ext="m4a", acodec="mp4a.40.2", language="en", abr=128),)

    rematched = FormatSelector.rematch_selection(
        old_audio, new_audio, DownloadSelection(None, "140", "m4a", True)
    )

    assert rematched == DownloadSelection(None, "140-x", "m4a", True)

    old_muxed = (_format("18", ext="mp4", vcodec="avc1", acodec="aac", height=360),)
    new_muxed = (_format("18-x", ext="mp4", vcodec="avc1", acodec="aac", height=360),)

    assert FormatSelector.rematch_selection(
        old_muxed, new_muxed, DownloadSelection("18", None, "mp4")
    ) == DownloadSelection("18-x", None, "mp4")


class _LeakingProcess:
    """A yt-dlp whose diagnostics echo back every secret it was handed."""

    returncode = 1

    def __init__(self, message: str) -> None:
        self._message = message.encode("utf-8")

    def poll(self):
        return 1

    def communicate(self, timeout=None):
        return self._message, b""


def test_runner_logs_never_leak_cookies_tokens_or_proxy_credentials(caplog, monkeypatch, tmp_path: Path):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    cookie_path = tmp_path / "private" / "youtube-cookies.txt"
    cookie_path.parent.mkdir()
    cookie_path.write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSESSION_SECRET\n",
        encoding="utf-8",
    )
    settings = OnlineVideoSettings(
        yt_dlp_path=str(executable),
        auth_file_path=str(cookie_path),
        proxy="http://alice:hunter2@proxy.test:8080",
        po_token="PO_TOKEN_SECRET",
    )
    runner = YtDlpRunner(settings, tmp_path)
    leak = (
        f"ERROR: --cookies {cookie_path} rejected; Cookie: SID=SESSION_SECRET; "
        "po_token=PO_TOKEN_SECRET; proxy http://alice:hunter2@proxy.test:8080 refused; "
        "prompt=my private whisper prompt"
    )
    monkeypatch.setattr(
        "media_source.yt_dlp_runner.subprocess.Popen",
        lambda *args, **kwargs: _LeakingProcess(leak),
    )

    with caplog.at_level(logging.INFO, logger="media_source.yt_dlp_runner"):
        runner.run(runner.build_metadata_command("https://example.test/v", cookie_path=cookie_path))

    logged = caplog.text
    # 正向对照：先证明这两条日志真的产生了、脱敏真的跑过。没有这一段，
    # 「秘密不在日志里」在 caplog 为空时恒真——把整条脱敏链路删掉也照样绿。
    assert caplog.records, "没有捕获到任何日志，下面的负向断言会恒真"
    assert "yt-dlp metadata request: cookies_requested=True" in logged
    assert "yt-dlp metadata failed (exit=1)" in logged
    for redacted in (
        "--cookies [redacted]",
        "Cookie: [redacted]",
        "po_token=[redacted]",
        "proxy [redacted] refused",
        "prompt=[redacted]",
    ):
        assert redacted in logged, f"缺少脱敏后的替代文本: {redacted!r}"

    for secret in (
        "SESSION_SECRET",
        "PO_TOKEN_SECRET",
        "hunter2",
        "alice:hunter2",
        str(cookie_path),
        "my private whisper prompt",
    ):
        assert secret not in logged, f"{secret!r} leaked into the logs"


def test_download_stream_logs_are_redacted_the_same_way(caplog, monkeypatch, tmp_path: Path):
    executable = tmp_path / "yt-dlp.exe"
    ffmpeg = tmp_path / "ffmpeg.exe"
    executable.touch()
    ffmpeg.touch()
    cookie_path = tmp_path / "private-cookies.txt"
    cookie_path.write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSESSION_SECRET\n",
        encoding="utf-8",
    )
    settings = OnlineVideoSettings(
        yt_dlp_path=str(executable),
        ffmpeg_path=str(ffmpeg),
        auth_file_path=str(cookie_path),
        proxy="http://alice:hunter2@proxy.test:8080",
        po_token="PO_TOKEN_SECRET",
    )
    runner = YtDlpRunner(settings, tmp_path)
    command = runner.build_download_command(
        "https://example.test/v",
        DownloadSelection("video", "audio", "mp4"),
        "result.%(ext)s",
        cookie_path=cookie_path,
    )

    # 正向对照的前半段：命令行里确实带着这四样秘密。否则「日志里没有秘密」
    # 只是因为输入本来就没有秘密，这条用例什么都没守住。
    assert "--proxy" in command
    assert "http://alice:hunter2@proxy.test:8080" in command
    assert any("PO_TOKEN_SECRET" in part for part in command)
    assert str(cookie_path) in command

    with caplog.at_level(logging.INFO, logger="media_source.yt_dlp_runner"):
        runner.log_download_request(command)

    logged = caplog.text
    # 后半段：这条日志真的写出来了，而且只写形状。
    assert caplog.records, "没有捕获到任何日志，下面的负向断言会恒真"
    assert "yt-dlp download request: cookies_requested=True" in logged
    assert "pot_requested=" in logged and "js_runtime=" in logged

    for secret in ("SESSION_SECRET", "PO_TOKEN_SECRET", "hunter2", str(cookie_path)):
        assert secret not in logged, f"{secret!r} leaked into the logs"


def test_download_stream_logs_redacted_summary_when_ytdlp_exits_with_an_error(
    caplog, monkeypatch, tmp_path: Path
):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    settings = OnlineVideoSettings(
        yt_dlp_path=str(executable),
        proxy="http://alice:hunter2@proxy.test:8080",
        po_token="PO_TOKEN_SECRET",
    )
    runner = YtDlpRunner(settings, tmp_path)
    diagnostic = (
        "ERROR: unable to write data: [WinError 5] Permission denied; "
        "po_token=PO_TOKEN_SECRET; proxy http://alice:hunter2@proxy.test:8080"
    )

    class _FailedProcess:
        stdout = io.StringIO(diagnostic + "\n")
        returncode = 1

        def poll(self):
            return self.returncode

    monkeypatch.setattr(
        "media_source.yt_dlp_runner.subprocess.Popen",
        lambda *args, **kwargs: _FailedProcess(),
    )

    with caplog.at_level(logging.WARNING, logger="media_source.yt_dlp_runner"):
        result = runner.run_stream([str(executable)], on_line=lambda _line: None)

    assert result.returncode == 1
    assert "yt-dlp download failed (exit=1)" in caplog.text
    assert "po_token=[redacted]" in caplog.text
    assert "proxy [redacted]" in caplog.text
    for secret in ("PO_TOKEN_SECRET", "hunter2", "alice:hunter2"):
        assert secret not in caplog.text


def test_download_process_start_error_is_classified_with_redacted_stage_diagnostic(
    caplog, monkeypatch, tmp_path: Path
):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(
        OnlineVideoSettings(yt_dlp_path=str(executable), po_token="PO_TOKEN_SECRET"),
        tmp_path,
    )
    original = OSError(errno.EACCES, "Permission denied po_token=PO_TOKEN_SECRET")

    def fail_start(*_args, **_kwargs):
        raise original

    monkeypatch.setattr("media_source.yt_dlp_runner.subprocess.Popen", fail_start)
    with caplog.at_level(logging.WARNING, logger="media_source.yt_dlp_runner"):
        with pytest.raises(PermissionDeniedError) as error:
            runner.run_stream([str(executable)], on_line=lambda _line: None)

    assert error.value.detail == f"start yt-dlp: {original}"
    assert "yt-dlp download could not start" in caplog.text
    assert "po_token=[redacted]" in caplog.text
    assert "PO_TOKEN_SECRET" not in caplog.text


def test_format_selector_scores_language_audio_kind_and_bitrate():
    selector = FormatSelector()
    original = _format("original", language="en", audio_kind="original", abr=64)
    dubbed = _format("dubbed", language="en", audio_kind="dubbed", abr=192)
    ai = _format("ai", language="zh-hans", audio_kind="ai", abr=256)
    human = _format("human", language="zh-hans", audio_kind="dubbed", abr=96)

    assert bcp47_matches("zh-Hans", "zh-CN")
    assert selector.select_best_audio((original, dubbed, ai, human), ("zh-Hans", "en")).format_id == "human"
    assert selector.select_best_audio((original, dubbed, ai, human), ("orig", "zh-Hans")).format_id == "original"


def test_format_selector_groups_streams_and_selects_container():
    selector = FormatSelector()
    video = _format("video", ext="mp4", vcodec="avc1.640028", acodec="none", abr=None, height=1080)
    audio = _format("audio", ext="m4a", acodec="mp4a.40.2")
    incompatible_audio = _format("opus", ext="webm", acodec="opus")
    muxed = _format("muxed", ext="mp4", vcodec="avc1", acodec="aac", height=720)

    assert selector.video_streams((video, audio, muxed)) == (video,)
    assert selector.audio_streams((video, audio, muxed)) == (audio,)
    assert selector.muxed_streams((video, audio, muxed)) == (muxed,)
    assert selector.choose_container(video, audio, audio_only=False) == "mp4"
    assert selector.choose_container(video, incompatible_audio, audio_only=False) == "mkv"
    assert selector.choose_container(None, audio, audio_only=True) == "m4a"
    assert selector.select((video, audio)).container == "mp4"


def test_runner_builds_utf8_metadata_command_and_validates_netscape_cookies(tmp_path: Path):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tFALSE\t0\tname\tvalue\n", encoding="utf-8")
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable), po_token="token"), app_root=tmp_path)

    command = runner.build_metadata_command("https://example.test/video", cookie_path=cookie_file)

    assert command[:6] == [
        str(executable),
        "--ignore-config",
        "--no-color",
        "-J",
        "--no-playlist",
        "--encoding",
    ]
    assert "--cookies" in command
    # 同一个 extractor 的参数必须合并成一条：重复传 `--extractor-args youtube:`
    # 时只有最后一条生效，分开传会让 po_token 和 player_client 互相覆盖。
    assert ["--extractor-args", "youtube:po_token=token;player_client=default,mweb"] == command[-3:-1]


def test_runner_uses_bundled_deno_before_path_runtimes(tmp_path: Path, monkeypatch):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    deno = tmp_path / "tools" / "deno" / "deno.exe"
    deno.parent.mkdir(parents=True)
    deno.touch()
    monkeypatch.setattr("media_source.yt_dlp_runner.shutil.which", lambda _: "C:/node.exe")
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)

    command = runner.build_metadata_command("https://example.test/video")

    assert command[command.index("--js-runtimes") + 1] == f"deno:{deno}"


def test_runner_uses_node_when_deno_is_unavailable(tmp_path: Path, monkeypatch):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    monkeypatch.setattr(
        "media_source.yt_dlp_runner.shutil.which",
        lambda name: "C:/node.exe" if name == "node" else None,
    )
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)

    command = runner.build_metadata_command("https://example.test/video")

    assert command[command.index("--js-runtimes") + 1] == "node"


def test_runner_maps_qjs_executable_to_ytdlp_quickjs_runtime(tmp_path: Path, monkeypatch):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    monkeypatch.setattr(
        "media_source.yt_dlp_runner.shutil.which",
        lambda name: "C:/qjs.exe" if name == "qjs" else None,
    )
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)

    command = runner.build_metadata_command("https://example.test/video")

    assert command[command.index("--js-runtimes") + 1] == "quickjs"


def test_runner_keeps_pot_arguments_identical_for_metadata_and_download(tmp_path: Path):
    executable = tmp_path / "tools" / "yt-dlp.exe"
    executable.parent.mkdir()
    executable.touch()
    plugin_dir = (
        tmp_path
        / "tools"
        / "yt-dlp"
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
    )
    extractor = plugin_dir / "yt_dlp_plugins" / "extractor"
    extractor.mkdir(parents=True)
    for name in (
        "getpot_bgutil.py",
        "getpot_bgutil_http.py",
        "getpot_bgutil_cli.py",
    ):
        (extractor / name).touch()
    ffmpeg = tmp_path / "tools" / "ffmpeg.exe"
    ffmpeg.touch()
    runner = YtDlpRunner(
        OnlineVideoSettings(yt_dlp_path=str(executable), ffmpeg_path=str(ffmpeg)), tmp_path
    )
    provider_url = "http://127.0.0.1:4416"

    metadata = runner.build_metadata_command(
        "https://example.test/watch", pot_provider_url=runner.pot_provider_url(provider_url)
    )
    download = runner.build_download_command(
        "https://example.test/watch",
        DownloadSelection("video", "audio", "mp4"),
        str(tmp_path / "out.%(ext)s"),
        pot_provider_url=runner.pot_provider_url(provider_url),
    )

    expected = [
        "--plugin-dirs",
        str(plugin_dir.parent),
        "--extractor-args",
        f"youtubepot-bgutilhttp:base_url={provider_url}",
    ]
    assert runner.has_pot_plugin()
    assert expected == metadata[metadata.index("--plugin-dirs") : metadata.index("--plugin-dirs") + 4]
    assert expected == download[download.index("--plugin-dirs") : download.index("--plugin-dirs") + 4]


def test_runner_omits_pot_arguments_from_metadata_and_download_without_plugin(tmp_path: Path):
    executable = tmp_path / "yt-dlp.exe"
    ffmpeg = tmp_path / "ffmpeg.exe"
    executable.touch()
    ffmpeg.touch()
    runner = YtDlpRunner(
        OnlineVideoSettings(yt_dlp_path=str(executable), ffmpeg_path=str(ffmpeg)), tmp_path
    )
    provider_url = runner.pot_provider_url("http://127.0.0.1:4416")

    metadata = runner.build_metadata_command("https://example.test/watch", pot_provider_url=provider_url)
    download = runner.build_download_command(
        "https://example.test/watch",
        DownloadSelection("video", "audio", "mp4"),
        str(tmp_path / "out.%(ext)s"),
        pot_provider_url=provider_url,
    )

    assert not runner.has_pot_plugin()
    assert provider_url == ""
    assert "--plugin-dirs" not in metadata and "youtubepot-bgutilhttp" not in " ".join(metadata)
    assert "--plugin-dirs" not in download and "youtubepot-bgutilhttp" not in " ".join(download)


def test_runner_cancellation_terminates_process_tree(monkeypatch, tmp_path: Path):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)))
    cancelled = Event()
    cancelled.set()
    calls: list[object] = []

    class FakeProcess:
        pid = 123

        def poll(self):
            return None

        def kill(self):
            calls.append("kill")

        def communicate(self, timeout=None):
            calls.append(("communicate", timeout))
            return b"", b""

    monkeypatch.setattr("media_source.yt_dlp_runner.subprocess.Popen", lambda *args, **kwargs: FakeProcess())
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda process: calls.append(process))

    with pytest.raises(CancelledError):
        runner.run([str(executable), "-J"], cancelled)

    assert calls and isinstance(calls[0], FakeProcess)


def test_runner_decodes_utf8_and_extracts_error_summary(tmp_path: Path):
    # error_summary 现在要读 self.settings 才能脱敏这个 runner 自己的秘密，
    # 因此不再是 staticmethod；决定「取哪一行」的语义一字未改。
    runner = YtDlpRunner(OnlineVideoSettings(), tmp_path)
    assert YtDlpRunner.decode_output("中文".encode("utf-8")) == "中文"
    assert runner.error_summary("ordinary output", "\x1b[31mERROR: broken\x1b[0m") == "ERROR: broken"


def _leaky_runner(tmp_path: Path) -> tuple[YtDlpRunner, str]:
    cookie_path = tmp_path / "subforge-cookie-abc123" / "cookies.txt"
    cookie_path.parent.mkdir()
    cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    settings = OnlineVideoSettings(
        auth_file_path=str(cookie_path),
        proxy="http://alice:hunter2@proxy.test:8080",
        po_token="PO_TOKEN_SECRET",
    )
    return YtDlpRunner(settings, tmp_path), str(cookie_path)


def test_error_summary_is_redacted_for_every_caller_not_only_the_log(tmp_path: Path):
    """摘要同时是日志行和抛给用户的异常消息，两者必须是同一条脱敏管线。

    `download_service` / `yt_dlp_parser` / `media_validator` 把这个返回值直接
    塞进 `DownloadFailedError` 与 `MediaSourceError.detail`，最终显示在 GUI 上。
    过去只有 `run()` 里那一条 `logger.warning` 走了脱敏。
    """
    runner, cookie_path = _leaky_runner(tmp_path)
    stderr = (
        f"ERROR: unable to open cookie file {cookie_path}; "
        "proxy http://alice:hunter2@proxy.test:8080 refused; "
        "po_token=PO_TOKEN_SECRET; "
        "https://cdn.test/v?sig=SIGNED_VALUE&token=TOKEN_VALUE"
    )

    summary = runner.error_summary("", stderr)

    # 正向对照：真的选到了那条 ERROR 行，而且脱敏真的替换过。
    assert summary.startswith("ERROR: unable to open cookie file ")
    assert "redacted" in summary
    for secret in (
        cookie_path,
        "subforge-cookie-abc123",
        "hunter2",
        "PO_TOKEN_SECRET",
        "SIGNED_VALUE",
        "TOKEN_VALUE",
    ):
        assert secret not in summary, f"{secret!r} 泄露进用户可见文本: {summary}"


def test_the_raised_download_error_message_is_redacted(tmp_path: Path):
    """从摘要到异常 message 的整条路径上都不该有秘密。"""
    runner, cookie_path = _leaky_runner(tmp_path)
    summary = runner.error_summary(
        "", f"ERROR: unable to open cookie file {cookie_path}"
    )

    error = classify_yt_dlp_error(summary, download=True)

    assert "unable to open cookie file" in str(error), "诊断信息被脱敏吃掉了"
    assert cookie_path not in str(error)
    assert getattr(error, "detail", "") == "" or cookie_path not in error.detail


def test_error_summary_keeps_ordinary_diagnostics_readable(tmp_path: Path):
    """负向对照的反面：不含秘密的错误行必须原样保留，否则脱敏毁掉了排查价值。"""
    runner, _ = _leaky_runner(tmp_path)

    assert (
        runner.error_summary("", "ERROR: [youtube] id: Video unavailable")
        == "ERROR: [youtube] id: Video unavailable"
    )


def test_parser_classifies_cookie_header_overflow_for_recovery():
    parser = YtDlpParser(
        _FakeRunner("", "ERROR: [youtube] id: Unable to download API page: HTTP Error 413: Request Entity Too Large", 1)
    )

    with pytest.raises(CookieHeaderTooLargeError) as error:
        parser.parse("https://example.test/video")

    assert error.value.can_retry_without_cookies is True


def test_error_classifier_identifies_format_changes_and_network_failures():
    format_error = classify_yt_dlp_error(
        "ERROR: [youtube] id: Requested format is not available", download=True
    )
    network_error = classify_yt_dlp_error("ERROR: Connection timed out", download=True)

    assert isinstance(format_error, FormatUnavailableError)
    assert format_error.detail.endswith("Requested format is not available")
    assert isinstance(network_error, NetworkError)


def test_error_classifier_keeps_parse_format_failure_out_of_download_recovery():
    error = classify_yt_dlp_error("ERROR: Requested format is not available")

    assert isinstance(error, ParseFailedError)
    assert not isinstance(error, FormatUnavailableError)
    assert "Requested format is not available" not in str(error)


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        ("ERROR: unable to write data: [WinError 112] 磁盘空间不足。", DiskFullError),
        ("ERROR: unable to write data: [WinError 39] 磁盘已满。", DiskFullError),
        (
            "ERROR: unable to open for writing: [WinError 32] 另一个程序正在使用此文件",
            FileLockedError,
        ),
        ("ERROR: [WinError 33] 另一个程序已锁定文件的一部分", FileLockedError),
        ("ERROR: sharing violation while writing data", FileLockedError),
        (
            "ERROR: unable to rename file: [WinError 183] 当文件已存在时，无法创建该文件",
            FileAlreadyExistsError,
        ),
        ("ERROR: unable to create file: [WinError 206] 文件名或扩展名太长", PathTooLongError),
        ("ERROR: File name too long", PathTooLongError),
    ],
)
def test_localized_windows_disk_and_file_errors_are_classified_by_winerror_code(
    summary, expected
):
    """Localized WinErrors and clear file-operation signatures remain actionable."""

    assert isinstance(classify_yt_dlp_error(summary, download=True), expected)


def test_english_disk_and_permission_errors_keep_their_existing_classification():
    """正向对照：原有的英文判据不得被改坏。"""

    assert isinstance(
        classify_yt_dlp_error(
            "ERROR: unable to write data: [Errno 28] No space left on device",
            download=True,
        ),
        DiskFullError,
    )
    assert isinstance(
        classify_yt_dlp_error("ERROR: [WinError 5] Permission denied", download=True),
        PermissionDeniedError,
    )
    assert isinstance(
        classify_yt_dlp_error("ERROR: Permission denied", download=True),
        PermissionDeniedError,
    )
    assert isinstance(
        classify_yt_dlp_error(
            "ERROR: unable to open for writing: Permission denied", download=True
        ),
        PermissionDeniedError,
    )
    assert isinstance(
        classify_yt_dlp_error(
            "ERROR: unable to rename file: target already exists", download=True
        ),
        FileAlreadyExistsError,
    )


@pytest.mark.parametrize(
    ("error_number", "message", "expected"),
    [
        (errno.ENOSPC, "disk full", DiskFullError),
        (errno.EACCES, "Permission denied", PermissionDeniedError),
        (errno.ENAMETOOLONG, "File name too long", PathTooLongError),
        (errno.EBUSY, "Device or resource busy", FileLockedError),
        (errno.EEXIST, "File exists", FileAlreadyExistsError),
    ],
)
def test_os_file_errors_have_actionable_class_and_keep_original_detail(
    error_number, message, expected
):
    original = OSError(error_number, message, "result.mp4")

    error = classify_os_error(original, operation="commit downloaded files")

    assert isinstance(error, expected)
    assert error.detail == f"commit downloaded files: {original}"


def test_winerror_183_stays_distinct_when_windows_errno_also_looks_like_permission():
    original = OSError(errno.EACCES, "target already exists")
    original.winerror = 183

    error = classify_os_error(original)

    assert isinstance(error, FileAlreadyExistsError)
    assert error.detail == str(original)


def test_site_access_denial_is_not_misclassified_as_local_permission_failure():
    http_error = classify_yt_dlp_error(
        "ERROR: HTTP Error 403: Forbidden (Access Denied)", download=True
    )
    member_error = classify_yt_dlp_error(
        "ERROR: Private video: Access Denied. Sign in if you've been granted access",
        download=True,
    )

    assert isinstance(http_error, HttpError)
    assert isinstance(member_error, AccessDeniedError)


@pytest.mark.parametrize(
    "summary",
    [
        "ERROR: Private video. Sign in if you've been granted access to this video",
        "ERROR: Join this channel to get access to members-only content",
    ],
)
def test_permission_failures_never_offer_a_doomed_cookie_free_retry(summary):
    """权限不足与会话失效方向相反：去掉 Cookie 只会让还有希望的请求彻底没戏。"""

    error = classify_yt_dlp_error(summary, download=True)

    assert isinstance(error, AccessDeniedError)
    assert error.can_retry_without_cookies is False
    assert RecoveryAction.RETRY_WITHOUT_COOKIES not in error.recovery_actions
    assert error.recovery_actions[0] is RecoveryAction.REFRESH_COOKIES


def test_expired_session_failures_still_offer_the_cookie_free_retry():
    """正向对照：会话过期/被拒仍然应该先试一次无 Cookie。"""

    error = classify_yt_dlp_error("ERROR: Sign in to confirm your age", download=True)

    assert isinstance(error, CookieOrLoginRequiredError)
    assert error.can_retry_without_cookies is True
    assert error.recovery_actions[0] is RecoveryAction.RETRY_WITHOUT_COOKIES


def test_a_network_failure_mentioning_cookies_is_not_stolen_by_the_cookie_branch():
    """cookie 分支排在网络分支之前，摘要里只要带一句 cookies 就会抢走 DNS 失败。"""

    error = classify_yt_dlp_error(
        "ERROR: unable to download video data: <urlopen error [Errno 11001] "
        "getaddrinfo failed>; cookies file was used",
        download=True,
    )

    assert isinstance(error, NetworkError)


class _FakeCompletedProcess:
    def __init__(self, returncode: int = 0, stdout: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self.stdout = None
        self.stderr = None

    def communicate(self, timeout=None):
        return self._stdout, b""

    def poll(self):
        return self.returncode


def _ffprobe_payload(tags: dict) -> bytes:
    return json.dumps({"format": {"tags": tags}}).encode("utf-8")


def test_read_embedded_metadata_extracts_uppercase_mkv_tags(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mkv"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)
    tags = {
        "title": "Original Title",
        "DESCRIPTION": "Full description text",
        "PURL": "https://example.test/watch?v=abc",
        "ARTIST": "Ozryl",
    }
    monkeypatch.setattr(
        "media_source.embedded_metadata.subprocess.Popen",
        lambda *args, **kwargs: _FakeCompletedProcess(stdout=_ffprobe_payload(tags)),
    )

    meta = read_embedded_metadata(media_path, "ffprobe.exe", 5)

    assert meta is not None
    assert meta.title == "Original Title"
    assert meta.description == "Full description text"
    assert meta.source_url == "https://example.test/watch?v=abc"
    assert meta.uploader == "Ozryl"
    assert meta.handle == ""
    assert meta.origin == "embedded"
    assert meta.key == str(media_path)
    assert meta.download_root == str(tmp_path)


def test_read_embedded_metadata_extracts_lowercase_mp4_tags_and_synopsis_fallback(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)
    tags = {"title": "T", "synopsis": "S", "comment": "https://example.test/x", "artist": "A"}
    monkeypatch.setattr(
        "media_source.embedded_metadata.subprocess.Popen",
        lambda *args, **kwargs: _FakeCompletedProcess(stdout=_ffprobe_payload(tags)),
    )

    meta = read_embedded_metadata(media_path, "ffprobe.exe", 5)

    assert meta is not None
    assert meta.description == "S"
    assert meta.source_url == "https://example.test/x"
    assert meta.uploader == "A"


def test_read_embedded_metadata_discards_comment_that_is_not_a_url(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)
    tags = {"title": "T", "comment": "not a url"}
    monkeypatch.setattr(
        "media_source.embedded_metadata.subprocess.Popen",
        lambda *args, **kwargs: _FakeCompletedProcess(stdout=_ffprobe_payload(tags)),
    )

    meta = read_embedded_metadata(media_path, "ffprobe.exe", 5)

    assert meta is not None
    assert meta.source_url == ""


def test_read_embedded_metadata_returns_none_when_title_and_description_missing(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)
    tags = {"artist": "A"}
    monkeypatch.setattr(
        "media_source.embedded_metadata.subprocess.Popen",
        lambda *args, **kwargs: _FakeCompletedProcess(stdout=_ffprobe_payload(tags)),
    )

    assert read_embedded_metadata(media_path, "ffprobe.exe", 5) is None


def test_read_embedded_metadata_returns_none_on_nonzero_exit(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)
    monkeypatch.setattr(
        "media_source.embedded_metadata.subprocess.Popen",
        lambda *args, **kwargs: _FakeCompletedProcess(returncode=1),
    )

    assert read_embedded_metadata(media_path, "ffprobe.exe", 5) is None


def test_read_embedded_metadata_returns_none_on_timeout(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)

    class TimedOut(_FakeCompletedProcess):
        stopped = False
        def communicate(self, timeout=None):
            if not self.stopped:
                raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=timeout)
            return b"", b""
        def terminate(self):
            self.stopped = True
        def kill(self):
            self.stopped = True
    process = TimedOut()
    monkeypatch.setattr("media_source.embedded_metadata.subprocess.Popen", lambda *args, **kwargs: process)
    assert read_embedded_metadata(media_path, "ffprobe.exe", 0) is None
    assert process.stopped


def test_read_embedded_metadata_returns_none_on_missing_executable(monkeypatch, tmp_path: Path):
    media_path = tmp_path / "video.mp4"
    media_path.touch()
    monkeypatch.setattr("media_source.embedded_metadata.shutil.which", lambda value: value)

    def _raise(*args, **kwargs):
        raise OSError("not found")

    monkeypatch.setattr("media_source.embedded_metadata.subprocess.Popen", _raise)

    assert read_embedded_metadata(media_path, "missing-ffprobe.exe", 5) is None


def test_from_media_info_falls_back_to_uploader_id_for_name_and_handle():
    media = MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Untitled",
        duration_seconds=None,
        formats=(),
        uploader="",
        raw_metadata=MappingProxyType({"uploader_id": "@Ozryl"}),
    )

    meta = from_media_info(media, download_root="C:/custom-downloads")

    assert meta.uploader == "Ozryl"
    assert meta.handle == "Ozryl"
    assert meta.origin == "online"
    assert meta.key == media.source_url
    assert meta.download_root == "C:/custom-downloads"


def test_from_media_info_prefers_uploader_over_uploader_id():
    media = MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Untitled",
        duration_seconds=None,
        formats=(),
        uploader="Ozryl",
        raw_metadata=MappingProxyType({"uploader_id": "@other-handle"}),
    )

    meta = from_media_info(media)

    assert meta.uploader == "Ozryl"
    assert meta.handle == "other-handle"


# --- 批次 8b：S4 P3 ---


@pytest.mark.parametrize("rendered", ["inf", "-inf", "1e400", "nan"])
def test_a_non_finite_progress_field_is_ignored_instead_of_killing_the_download(rendered):
    """`inf` 过去让 int(float(...)) 抛 OverflowError，冒出读循环打断整个下载。"""

    line = f"__SUBFORGE_PROGRESS__| 50.0%|100|{rendered}|NA|1000|10|out.mp4"

    progress = DownloadService._parse_progress(line)

    assert progress is not None
    assert progress.total_bytes is None
    assert DownloadService._integer(rendered) is None
    assert DownloadService._number(rendered) is None


def test_a_normal_progress_line_is_parsed_unchanged():
    """正向对照：正常数值必须照常解析。"""

    line = "__SUBFORGE_PROGRESS__| 50.0%|100|200|NA|1000|10|out.mp4"

    progress = DownloadService._parse_progress(line)

    assert (progress.downloaded_bytes, progress.total_bytes) == (100, 200)
    assert progress.speed_bytes_per_second == 1000


def test_a_format_without_a_top_level_url_is_still_offered():
    """只有 manifest_url / fragment_base_url 的档位照样能下，不得被静默丢掉。"""

    media = MetadataMapper().map(
        {
            "id": "video-id",
            "title": "T",
            "formats": [
                {
                    "format_id": "dash-video",
                    "manifest_url": "https://example.test/manifest.mpd",
                    "vcodec": "avc1",
                    "acodec": "none",
                },
            ],
        }
    )

    assert [item.format_id for item in media.formats] == ["dash-video"]


def test_a_format_without_a_format_id_is_still_dropped():
    """正向对照：真正无法用 `-f` 指定的档位仍然必须被清掉。"""

    media = MetadataMapper().map(
        {
            "id": "video-id",
            "title": "T",
            "formats": [
                {"url": "https://example.test/x", "vcodec": "avc1", "acodec": "none"},
                {"format_id": "sb0", "url": "https://x", "vcodec": "none", "acodec": "none"},
            ],
        }
    )

    assert media.formats == ()


def test_a_stray_line_does_not_void_every_other_cookie_in_the_file():
    text = (
        "# Netscape HTTP Cookie File\n"
        "这是用户手工加的说明行\n"
        ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tv1\n"
        ".youtube.com\tTRUE\t/\tTRUE\t0\tHSID\tv2\n"
    )

    parsed, reason = CookieSentinel._parse_netscape(text)

    assert reason == ""
    assert [item[3] for item in parsed] == ["SID", "HSID"]


def test_an_alternative_cookie_header_is_accepted():
    text = "# HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tv1\n"

    parsed, reason = CookieSentinel._parse_netscape(text)

    assert reason == ""
    assert len(parsed) == 1


def test_a_file_without_a_single_usable_cookie_still_fails_and_names_the_line():
    """正向对照：一条合法 Cookie 都没有时仍然判失败，并报出首个不合规行号。"""

    text = "# Netscape HTTP Cookie File\nnot a cookie at all\n"

    parsed, reason = CookieSentinel._parse_netscape(text)

    assert parsed == []
    assert "line 2" in reason

    missing_header, header_reason = CookieSentinel._parse_netscape(
        ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tv1\n"
    )
    assert missing_header == []
    assert "header" in header_reason


def test_googleapis_cookies_survive_cleaning_like_the_other_extracted_domains():
    cookies = [
        {"domain": ".youtube.com", "path": "/", "secure": "TRUE", "expires": "0", "name": "SID", "value": "a", "flag": "TRUE"},
        {"domain": ".googleapis.com", "path": "/", "secure": "TRUE", "expires": "0", "name": "SID", "value": "b", "flag": "TRUE"},
    ]

    kept = CookieCleaner.clean(cookies)

    assert {item["domain"] for item in kept} == {".youtube.com", ".googleapis.com"}
    assert CookieCleaner.PLATFORM_DOMAINS["youtube"] == set(CookieSentinel._RELEVANT_DOMAINS)


def test_an_unrelated_domain_is_still_removed_by_cleaning():
    """正向对照：白名单之外的域仍然必须被剔除。"""

    cookies = [
        {"domain": ".example.test", "path": "/", "secure": "TRUE", "expires": "0", "name": "SID", "value": "a", "flag": "TRUE"},
    ]

    assert CookieCleaner.clean(cookies) == []


def test_a_long_title_is_trimmed_so_the_sandbox_path_fits_max_path():
    deep = Path("C:/Users/example/Downloads/LinguaForge/" + "d" * 60)
    task_dir = deep / DownloadService.TEMP_DIR_NAME / f"task_{'a' * 16}"

    stem = DownloadService._fit_to_sandbox("t" * 300, task_dir)

    worst_case = len(str(task_dir / f"{stem}.f616.webm.part"))
    assert worst_case <= 259
    assert len(stem) >= DownloadService.SANDBOX_MIN_STEM


def test_a_short_output_directory_still_keeps_the_full_filename_budget():
    """正向对照：目录短时不得无谓地砍短文件名，续传键也不能跟着变。"""

    task_dir = Path("D:/dl") / DownloadService.TEMP_DIR_NAME / f"task_{'a' * 16}"

    stem = DownloadService._fit_to_sandbox("t" * 300, task_dir)

    assert stem == DownloadService._safe_filename("t" * 300)
    assert len(stem) == 180


def _browser_cookies():
    return [
        {"domain": ".youtube.com", "path": "/", "secure": True, "expires": 0, "name": name, "value": "v"}
        for name in ("SID", "HSID", "SSID", "SAPISID", "APISID")
    ]


def test_cookie_validation_never_writes_the_plaintext_to_disk(tmp_path: Path, monkeypatch):
    sentinel = CookieSentinel(tmp_path)
    written: list[str] = []
    original = Path.write_text

    def recording(self, data, *args, **kwargs):
        written.append(self.name)
        return original(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", recording)

    status = sentinel.install_browser_cookies(_browser_cookies(), source="edge")

    assert status.valid
    assert not [name for name in written if name.startswith(".cookie-")]
    assert not list((tmp_path / "state" / "online_video").glob(".cookie-*"))


def test_cookie_cleaning_validation_also_stays_in_memory(tmp_path: Path, monkeypatch):
    """正向对照：清洗既有托管 Cookie 的那条路径同样不得落盘校验文件。"""

    sentinel = CookieSentinel(tmp_path)
    assert sentinel.install_browser_cookies(_browser_cookies(), source="edge").valid
    sentinel.cookies_path.write_text(
        sentinel.cookies_path.read_text(encoding="utf-8-sig")
        + ".example.test\tTRUE\t/\tTRUE\t0\tJUNK\tv\n",
        encoding="utf-8",
        newline="\n",
    )
    written: list[str] = []
    original = Path.write_text

    def recording(self, data, *args, **kwargs):
        written.append(self.name)
        return original(self, data, *args, **kwargs)

    sentinel.cleaning_enabled = True
    monkeypatch.setattr(Path, "write_text", recording)

    assert sentinel.clean_managed_cookie().valid
    assert not [name for name in written if name.startswith(".cookie-")]


class _HangingProcess:
    returncode = None

    def poll(self):
        return None

    def communicate(self, timeout=None):
        raise subprocess.TimeoutExpired("yt-dlp", timeout)


def test_a_hung_metadata_process_is_terminated_by_a_wall_clock_deadline(tmp_path: Path, monkeypatch):
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)
    monkeypatch.setattr(runner, "metadata_deadline_seconds", lambda: 0.2)
    killed: list[object] = []
    monkeypatch.setattr(
        "media_source.yt_dlp_runner.subprocess.Popen",
        lambda *args, **kwargs: _HangingProcess(),
    )
    monkeypatch.setattr(
        YtDlpRunner, "_terminate_process_tree", lambda self, process: killed.append(process)
    )

    with pytest.raises(NetworkError):
        runner.run(runner.build_metadata_command("https://example.test/v"))

    assert killed


def test_a_prompt_metadata_process_is_never_interrupted_by_the_deadline(tmp_path: Path, monkeypatch):
    """正向对照：正常返回的进程不得被超时逻辑碰到。"""

    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)
    monkeypatch.setattr(
        "media_source.yt_dlp_runner.subprocess.Popen",
        lambda *args, **kwargs: _LeakingProcess("ERROR: nothing secret"),
    )

    output = runner.run(runner.build_metadata_command("https://example.test/v"))

    assert output.returncode == 1
    assert runner.metadata_deadline_seconds() >= YtDlpRunner.MIN_METADATA_DEADLINE_SECONDS


def test_a_failed_browser_refresh_reports_the_real_reason(tmp_path: Path, monkeypatch):
    settings = OnlineVideoSettings(auth_source="edge")
    service = AuthService(settings, CookieSentinel(tmp_path))

    def boom(_source):
        raise RuntimeError("rookiepy is required to import browser cookies.")

    monkeypatch.setattr(AuthService, "_extract_browser", staticmethod(boom))

    status = service.refresh()

    assert not status.valid
    assert "rookiepy" in status.reason


def test_a_successful_browser_refresh_still_reports_the_installed_status(tmp_path: Path, monkeypatch):
    """正向对照：提取成功时状态仍来自真正安装下去的 Cookie 文件。"""

    settings = OnlineVideoSettings(auth_source="edge")
    service = AuthService(settings, CookieSentinel(tmp_path))
    monkeypatch.setattr(
        AuthService, "_extract_browser", staticmethod(lambda _source: _browser_cookies())
    )

    status = service.refresh()

    assert status.valid
    assert status.source == "edge"


# ---------------------------------------------------------------------------
# SABR / PO Token 退化：一次退出码为 0 的「成功」解析可能什么都没带回来。
# ---------------------------------------------------------------------------


def _muxed(format_id: str, *, language: str, audio_kind: str, height: int) -> MediaFormat:
    return _format(
        format_id,
        ext="mp4",
        vcodec="avc1",
        acodec="mp4a",
        language=language,
        audio_kind=audio_kind,
        height=height,
    )


def test_muxed_selection_prefers_the_original_audio_language_over_resolution():
    """站点强制 SABR 时只剩预合流档位，每种配音语言各一条。

    按画质排序会把「排在清单最前面的那条配音」当成最佳档位——用户点下载，拿到
    一整部日语配音的英文视频。语言必须排在画质前面。
    """
    formats = (
        _muxed("301-0", language="ja", audio_kind="dubbed", height=1080),
        _muxed("301-15", language="en-US", audio_kind="original", height=1080),
        _muxed("300-15", language="en-US", audio_kind="original", height=720),
    )

    selection = FormatSelector().select(formats, ("orig", "en"))

    assert selection.video_format_id == "301-15"
    assert selection.audio_format_id is None


def test_muxed_selection_accepts_lower_resolution_to_keep_the_requested_language():
    """反向对照：正确语言只有 720p 时，宁可降画质也不换语言。"""
    formats = (
        _muxed("301-0", language="ja", audio_kind="dubbed", height=1080),
        _muxed("300-15", language="en-US", audio_kind="original", height=720),
    )

    selection = FormatSelector().select(formats, ("orig", "en"))

    assert selection.video_format_id == "300-15"


def test_rematching_a_muxed_selection_keeps_the_same_audio_language():
    """重新解析后 format_id 会变，按画质重匹配会把选择挪到另一条配音上。"""
    old = (_muxed("301-15", language="en-US", audio_kind="original", height=1080),)
    new = (
        _muxed("301-0", language="ja", audio_kind="dubbed", height=1080),
        _muxed("301-9", language="en-US", audio_kind="original", height=1080),
    )
    selection = DownloadSelection("301-15", None, "mp4")

    remapped = FormatSelector.rematch_selection(old, new, selection)

    assert remapped is not None and remapped.video_format_id == "301-9"


def test_metadata_command_merges_every_youtube_extractor_argument(tmp_path: Path):
    """yt-dlp 对同一个 extractor 只认最后一条 `--extractor-args`。

    分开传 po_token 和 player_client 时，前一条会被整条覆盖掉——表现为
    player_client 静默失效，解析退回默认客户端链。
    """
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(
        OnlineVideoSettings(yt_dlp_path=str(executable), po_token="secret"), tmp_path
    )

    command = runner.build_metadata_command("https://example.test/video")

    youtube_args = [
        command[index + 1]
        for index, part in enumerate(command)
        if part == "--extractor-args" and command[index + 1].startswith("youtube:")
    ]
    assert len(youtube_args) == 1
    assert "po_token=secret" in youtube_args[0]
    assert "player_client=default,mweb" in youtube_args[0]


def test_metadata_command_omits_mweb_without_any_po_token(tmp_path: Path):
    """反向对照：mweb 客户端没有 PO Token 就拿不到档位，白搭一次 player 请求。"""
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)

    command = runner.build_metadata_command("https://example.test/video")

    assert not any(
        part.startswith("youtube:") for part in command if isinstance(part, str)
    )


def test_a_successful_run_still_logs_the_warnings_it_printed(tmp_path: Path):
    """退出码 0 不等于什么都没丢：字幕与 DASH 档位是被 yt-dlp 静默丢弃的。"""
    executable = tmp_path / "yt-dlp.exe"
    executable.touch()
    runner = YtDlpRunner(OnlineVideoSettings(yt_dlp_path=str(executable)), tmp_path)
    stderr = (
        "WARNING: [youtube] [pot:bgutil:http] Error reaching GET /ping\n"
        "[debug] some noise that is not a warning\n"
    )

    notices = runner._degradation_notices(stderr)

    assert len(notices) == 1
    assert "pot:bgutil:http" in notices[0]
