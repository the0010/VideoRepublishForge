"""Single-video yt-dlp metadata parsing with explicit collection rejection."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from threading import Event
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from .errors import EmptyJsonError, InvalidJsonError, NoFormatsError, UnsupportedUrlError
from .metadata_mapper import MetadataMapper
from .models import ExecutionProfile, MediaInfo
from .yt_dlp_runner import YtDlpRunner
from .errors import classify_yt_dlp_error


logger = logging.getLogger(__name__)


class YtDlpParser:
    """Parse exactly one video through ``yt-dlp -J --no-playlist``."""

    def __init__(
        self,
        runner: YtDlpRunner,
        mapper: MetadataMapper | None = None,
        *,
        auth_service=None,
        pot_manager=None,
    ) -> None:
        self.runner = runner
        self.mapper = mapper or MetadataMapper()
        self.auth_service = auth_service
        self.pot_manager = pot_manager

    def parse(self, url: str, cancel_event: Event | None = None, *, use_cookies: bool = True) -> MediaInfo:
        self._validate_single_video_url(url)
        command_kwargs = {"use_cookies": use_cookies}
        has_cookie_credential = False
        if self.auth_service is not None:
            credential = self.auth_service.resolve_cookie(
                use_cookies=use_cookies
            )
            command_kwargs["cookie_path"] = credential.path
            has_cookie_credential = credential.path is not None
        pot_leased = False
        degradation_reasons: list[str] = []
        if self.pot_manager is not None:
            provider = self.pot_manager.start_if_enabled()
            pot_leased = True
            requested_provider_url = provider.base_url if provider.running else ""
            command_kwargs["pot_provider_url"] = self.runner.pot_provider_url(requested_provider_url)
            if requested_provider_url and not command_kwargs["pot_provider_url"]:
                self.pot_manager.release()
                pot_leased = False
            elif provider.degraded_reason:
                degradation_reasons.append(provider.degraded_reason)
        used_pot_provider = bool(command_kwargs.get("pot_provider_url"))
        try:
            output = self._run_metadata(url, command_kwargs, cancel_event)
            if output.returncode != 0:
                summary = self.runner.error_summary(output.stdout, output.stderr)
                if command_kwargs.get("pot_provider_url"):
                    logger.warning("yt-dlp metadata failed with the local POT Provider; retrying without it.")
                    command_kwargs["pot_provider_url"] = ""
                    used_pot_provider = False
                    degradation_reasons.append("本地 POT Provider 解析失败，已改用无 Provider 解析。")
                    if pot_leased:
                        self.pot_manager.release(stop_when_idle=True)
                        pot_leased = False
                    output = self._run_metadata(url, command_kwargs, cancel_event)
                    summary = self.runner.error_summary(output.stdout, output.stderr)
                if output.returncode != 0 and has_cookie_credential and self._should_retry_without_cookies(summary):
                    logger.warning("yt-dlp metadata rejected the current Cookie session; retrying without cookies.")
                    command_kwargs["use_cookies"] = False
                    command_kwargs.pop("cookie_path", None)
                    has_cookie_credential = False
                    degradation_reasons.append("当前 Cookie 会话被拒绝，已改用无 Cookie 解析。")
                    output = self._run_metadata(url, command_kwargs, cancel_event)
                    summary = self.runner.error_summary(output.stdout, output.stderr)
                if output.returncode != 0:
                    raise classify_yt_dlp_error(summary, download=False)
        finally:
            if pot_leased:
                self.pot_manager.release()
        if used_pot_provider and self._missing_gvs_token(output.stderr):
            reason = "本地 POT Provider 已启动，但 yt-dlp 没有获得 mweb 所需的 GVS PO Token。"
            used_pot_provider = False
            degradation_reasons.append(reason)
            self.pot_manager.report_degraded(reason)
        if has_cookie_credential and self._cookies_were_rejected(output.stderr):
            command_kwargs["use_cookies"] = False
            has_cookie_credential = False
            degradation_reasons.append("当前 Cookie 会话已被 YouTube 判定为失效或轮换。")
        # Whatever combination finally worked is what the download must start
        # from; re-enabling the option that was just rejected only wastes a
        # round trip and re-triggers the same bot check.
        profile = ExecutionProfile(
            used_cookies=bool(command_kwargs.get("use_cookies")) and has_cookie_credential,
            used_pot_provider=used_pot_provider,
            degradation_reason=" ".join(degradation_reasons),
        )
        payload = output.stdout.strip()
        if not payload:
            raise EmptyJsonError(self.runner.error_summary(output.stdout, output.stderr))
        try:
            raw = json.loads(payload)
        except json.JSONDecodeError as error:
            raise InvalidJsonError(str(error)) from error
        if not isinstance(raw, Mapping):
            raise InvalidJsonError("Metadata JSON must be an object.")
        self._reject_non_single_video(raw)
        media = self.mapper.map(raw, source_url=url)
        if not media.formats:
            raise NoFormatsError("yt-dlp metadata does not contain usable formats.")
        self._log_media_summary(media, profile)
        return replace(media, execution_profile=profile)

    @staticmethod
    def _log_media_summary(media: MediaInfo, profile: ExecutionProfile) -> None:
        """Record what the parse actually yielded, not just that it was attempted.

        「没有音频流」和「没有在线字幕」在界面上都只是一个空下拉框，而它们各自
        对应一种可修的故障（站点强制 SABR / PO Token 没拿到）。把数量记下来，
        下一次至少能从日志里一眼看出是哪一种，而不用重跑一遍 yt-dlp。
        """
        audio_only = sum(1 for item in media.formats if item.is_audio_only)
        video_only = sum(1 for item in media.formats if item.is_video_only)
        muxed = sum(1 for item in media.formats if item.is_muxed)
        authored = sum(1 for item in media.subtitles if not item.automatic)
        automatic = len(media.subtitles) - authored
        logger.info(
            "[parser:parse] 解析完成 | 档位 %d（音频 %d / 视频 %d / 合流 %d） | "
            "字幕 作者 %d / 自动 %d | cookies=%s pot=%s",
            len(media.formats),
            audio_only,
            video_only,
            muxed,
            authored,
            automatic,
            profile.used_cookies,
            profile.used_pot_provider,
        )
        if not audio_only and muxed:
            logger.warning(
                "[parser:parse] 站点只提供了预合流档位（%d 条），没有独立音频流："
                "无法单独选择音轨或仅下载音频。常见原因是 YouTube 对当前客户端"
                "强制 SABR，或本地 POT Provider 未能签发 PO Token。",
                muxed,
            )
        if not media.subtitles:
            logger.warning(
                "[parser:parse] 该视频没有解析到任何在线字幕（作者字幕与自动字幕都为空）："
                "若视频实际有字幕，通常是 PO Token 缺失导致 yt-dlp 主动丢弃了字幕轨。"
            )

    def _run_metadata(
        self,
        url: str,
        command_kwargs: dict[str, object],
        cancel_event: Event | None,
    ):
        return self.runner.run(self.runner.build_metadata_command(url, **command_kwargs), cancel_event)

    @staticmethod
    def _should_retry_without_cookies(summary: str) -> bool:
        normalized = summary.lower()
        return any(
            token in normalized
            for token in (
                "requested format is not available",
                "provided youtube account cookies are no longer valid",
                "sign in to confirm",
                "not a bot",
                "login required",
                "cookies are no longer valid",
            )
        )

    @staticmethod
    def _missing_gvs_token(stderr: str) -> bool:
        normalized = stderr.lower()
        return "gvs po token" in normalized and any(
            marker in normalized
            for marker in (
                "was not provided",
                "could not be fetched",
                "no po token could be fetched",
            )
        )

    @staticmethod
    def _cookies_were_rejected(stderr: str) -> bool:
        normalized = stderr.lower()
        return "cookie" in normalized and any(
            marker in normalized
            for marker in (
                "cookies are no longer valid",
                "cookies have been rotated",
                "cookies are invalid",
            )
        )

    @staticmethod
    def _validate_single_video_url(url: str) -> None:
        parsed = urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            from .errors import InvalidUrlError

            raise InvalidUrlError("Only absolute HTTP(S) URLs are supported.")
        host = parsed.netloc.lower().split(":", 1)[0]
        path = parsed.path.rstrip("/").lower()
        query = parse_qs(parsed.query)
        if host.endswith(("youtube.com", "youtube-nocookie.com")):
            channel_roots = ("/channel/", "/c/", "/user/", "/feed/")
            is_handle_root = path.startswith("/@") and path.count("/") == 1
            if path == "/playlist" or path.startswith(channel_roots) or is_handle_root:
                raise UnsupportedUrlError("Playlist and channel URLs are not supported.")
            if "list" in query and "v" not in query:
                raise UnsupportedUrlError("Playlist URLs are not supported.")

    @staticmethod
    def _reject_non_single_video(raw: Mapping[str, Any]) -> None:
        item_type = str(raw.get("_type", "")).lower()
        if item_type in {"playlist", "multi_video", "channel", "batch"} or "entries" in raw:
            raise UnsupportedUrlError("Playlists, channels, and batch results are not supported.")
        projection = str(raw.get("projection", "")).lower()
        if raw.get("is_vr") is True or raw.get("stereo3d") or projection in {
            "equirectangular",
            "mesh",
            "cubemap",
        }:
            raise UnsupportedUrlError("Recognized VR video is not supported.")
