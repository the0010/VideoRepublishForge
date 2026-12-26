"""Single-task yt-dlp download orchestration with authentication and validation.

Size checks for salvaging a finished file partly adapted from FluentYTDL
(https://github.com/SakuraForgot/FluentYTDL, GPL-3.0), ``download/executor.py``;
modified for this project. See THIRD_PARTY_LICENSES/FluentYTDL-notice.md.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from threading import Event
from typing import Callable, Iterable
from urllib.parse import urlsplit

from core.redaction import redact_text

from .auth.auth_service import AuthService
from .auth.pot_manager import PotProviderManager
from .errors import (
    CancelledError,
    DownloadFailedError,
    ValidationError,
    ValidationFailedError,
    classify_yt_dlp_error,
    classify_os_error,
)
from .format_selector import FormatSelector
from .media_validator import MediaValidator
from .models import DownloadResult, DownloadSelection, MediaInfo, ProgressInfo
from .partial_registry import newest_mtime
from .subtitle_normalizer import normalize_online_srt
from .yt_dlp_runner import YtDlpRunner
from subforge_app.local_data_paths import SESSION_TEMP_DIR


# Serializes the whole commit traversal so two concurrently-completing tasks
# never interleave their dest-collision checks with their actual file moves.
_LANDING_LOCK = threading.Lock()
logger = logging.getLogger(__name__)


def _pid_is_alive(pid: int) -> bool:
    """Whether ``pid`` still names a running process.

    复用 whisper 侧已有的实现（Windows 上是 ``OpenProcess`` + ``GetExitCodeProcess``，
    不需要对目标进程的写权限），避免第二份 ctypes 代码。延迟导入以免把清理工具
    拉进 media_source 的导入链。
    """

    from whisper_transcribe.temp_cleanup import pid_is_alive

    return pid_is_alive(pid)


class _ProgressMerger:
    """Merge postprocess-only phases with the last known download progress numbers.

    yt-dlp stops emitting download progress while postprocessors run, so the UI
    would blank out percent/speed/eta. Preserve the last download snapshot so the
    stage label can still show e.g. "转换封面完成" while the progress bar and
    counters keep the last known values. One instance per ``download()`` call so
    concurrent downloads never share this state.
    """

    def __init__(self) -> None:
        self._last_download_progress: ProgressInfo | None = None

    def consume(self, line: str) -> ProgressInfo | None:
        progress = DownloadService._parse_progress(line)
        if progress is None:
            return None
        if progress.phase == "download":
            self._last_download_progress = progress
            return progress
        if self._last_download_progress is None:
            return progress
        last = self._last_download_progress
        return ProgressInfo(
            phase=progress.phase,
            percent=last.percent,
            downloaded_bytes=last.downloaded_bytes,
            total_bytes=last.total_bytes,
            speed_bytes_per_second=last.speed_bytes_per_second,
            eta_seconds=last.eta_seconds,
            filename=last.filename,
            total_bytes_is_estimate=last.total_bytes_is_estimate,
        )


class DownloadService:
    """Download one already-parsed video; it owns no queue or persisted task state."""

    _PROGRESS_PREFIX = "__SUBFORGE_PROGRESS__|"
    _POSTPROCESS_PREFIX = "__SUBFORGE_POSTPROCESS__|"
    _FINAL_PREFIX = "__SUBFORGE_FINAL__|"
    _AUXILIARY_SUFFIXES = frozenset({".description", ".jpeg", ".jpg", ".json", ".png", ".webp"})
    _MIN_VALID_MEDIA_BYTES = 10 * 1024

    TEMP_DIR_NAME = ".subforge_temp"
    #: 明文 Cookie 快照目录的前缀，后接属主 PID 供强杀后回收。
    COOKIE_SNAPSHOT_PREFIX = "subforge-cookie-"
    _ORPHAN_MAX_AGE_SECONDS = 7 * 24 * 3600
    #: PID 会被系统复用，快照回收再加一道年龄上限兜底。
    _COOKIE_SNAPSHOT_MAX_AGE_SECONDS = 24 * 3600

    def __init__(
        self,
        runner: YtDlpRunner,
        auth_service: AuthService,
        validator: MediaValidator | None = None,
        pot_manager: PotProviderManager | None = None,
    ) -> None:
        self.runner = runner
        self.auth_service = auth_service
        self.validator = validator or MediaValidator(runner)
        self.pot_manager = pot_manager or PotProviderManager(runner.settings, runner.app_root)
        self._active_lock = threading.Lock()
        self._active_keys: set[str] = set()
        self._landed_targets: set[Path] = set()
        self._landed_by_task: dict[Path, list[Path]] = {}

    @staticmethod
    def task_key(source_url: str, selection: DownloadSelection, filename: str) -> str:
        """Stable per-(url, format, name) key so a retried download reuses its .part files."""
        parts = [
            source_url,
            selection.format_spec,
            selection.container,
            "audio" if selection.audio_only else "video",
            DownloadService._safe_filename(filename),
        ]
        if selection.wants_subtitles:
            # Appended rather than substituted: every media task must keep the
            # exact key its existing .part files were written under, or this
            # change would strand every interrupted download on disk.  A media
            # task that also writes captions is a different task from the same
            # media without them, so it gets its own sandbox rather than
            # inheriting one whose sidecar was never requested.
            parts.append(
                "subtitle:"
                + ",".join(selection.subtitle_languages)
                + ("|auto" if selection.subtitle_automatic else "")
            )
        payload = "\x1f".join(parts)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]

    def download(
        self,
        media: MediaInfo,
        selection: DownloadSelection,
        output_dir: str | Path,
        filename: str,
        *,
        on_progress: Callable[[ProgressInfo], None] | None = None,
        cancel_event: Event | None = None,
        pause_event: Event | None = None,
        preserve_partials: Event | None = None,
        use_cookies: bool = True,
        download_thumbnail: bool | None = None,
    ) -> DownloadResult:
        if selection.subtitle_only:
            self._validate_subtitle_selection(media, selection)
            # A sidecar .srt is not a media file: it has no format, no cover and
            # no duration to validate against.
            download_thumbnail = False
        else:
            self._validate_selection(media, selection)
            if selection.wants_subtitles:
                # 同一道前置校验：站点没有这条语言时 yt-dlp 会 0 退出且不写文件，
                # 等到下载完再发现「没有字幕」就白花了一整个视频的流量。
                self._validate_subtitle_selection(media, selection)
        target_dir = Path(output_dir)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self._raise_file_operation_error("create output directory", error)
        key = self.task_key(media.source_url, selection, filename)
        temp_root = target_dir / self.TEMP_DIR_NAME
        with self._active_lock:
            self._active_keys.add(key)
        task_dir = temp_root / f"task_{key}"
        try:
            # New snapshots live in our private session root.  Also make one
            # narrow, prefix-only compatibility pass over the old system-TEMP
            # location; it never treats arbitrary TEMP entries as ours.
            self.sweep_cookie_snapshots(include_legacy=True)
            try:
                task_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self._raise_file_operation_error("create download workspace", error)
            output_template = (
                f"{self._fit_to_sandbox(filename or media.title, task_dir)}.%(ext)s"
            )

            # Start from the configuration the parse actually succeeded with, so a
            # download never re-enables the cookie session or POT Provider that
            # metadata parsing had just been forced to drop.
            profile = media.execution_profile
            if profile is not None and not profile.used_cookies:
                use_cookies = False

            cookie_snapshot_dir: str | None = None
            pot_lease_active = False
            try:
                credential = self.auth_service.resolve_cookie(use_cookies=use_cookies)
                cookie_path = credential.path
                if credential.path is not None:
                    # Snapshot outside the task sandbox: the commit moves every
                    # non-.part file in the sandbox into the user's output directory,
                    # so a cookie file placed there would leak into their Downloads.
                    # 目录名带上属主 PID：`finally` 覆盖异常但不覆盖进程被强杀，
                    # 过去那份明文会话 Cookie 没有任何清扫路径会回收；现在
                    # sweep_cookie_snapshots() 能按 PID 认领并删除它。
                    try:
                        SESSION_TEMP_DIR.mkdir(parents=True, exist_ok=True)
                        cookie_snapshot_dir = tempfile.mkdtemp(
                            prefix=f"{self.COOKIE_SNAPSHOT_PREFIX}{os.getpid()}-",
                            dir=str(SESSION_TEMP_DIR),
                        )
                    except OSError as error:
                        self._raise_file_operation_error("create cookie snapshot", error)
                    cookie_path = Path(cookie_snapshot_dir) / credential.path.name
                    try:
                        shutil.copyfile(credential.path, cookie_path)
                    except OSError as error:
                        self._raise_file_operation_error("copy cookie snapshot", error)
                    # copyfile 只复制内容不复制权限，源文件是 0600，快照也必须是。
                    try:
                        os.chmod(cookie_path, 0o600)
                    except OSError:
                        pass

                degradation_reason = profile.degradation_reason if profile is not None else ""
                if profile is not None and not profile.used_pot_provider:
                    provider_url = ""
                else:
                    provider_status = self.pot_manager.start_if_enabled()
                    pot_lease_active = True
                    degradation_reason = provider_status.degraded_reason or degradation_reason
                    requested_provider_url = provider_status.base_url if provider_status.running else ""
                    provider_url = self.runner.pot_provider_url(requested_provider_url)
                    if requested_provider_url and not provider_url:
                        self.pot_manager.release(stop_when_idle=True)
                        pot_lease_active = False
                        degradation_reason = (
                            "The selected yt-dlp cannot load the local POT plugin; "
                            "using static PO Token or no-cookie fallback."
                        )
                final_path: Path | None = None
                expected_total_bytes = 0
                merger = _ProgressMerger()

                def consume(line: str) -> None:
                    nonlocal expected_total_bytes, final_path
                    progress = merger.consume(line)
                    if progress and progress.total_bytes:
                        expected_total_bytes = max(expected_total_bytes, progress.total_bytes)
                    if progress and on_progress:
                        on_progress(progress)
                    if line.startswith(self._FINAL_PREFIX):
                        candidate = Path(line[len(self._FINAL_PREFIX):].strip())
                        if candidate.suffix.lower() not in self._AUXILIARY_SUFFIXES and candidate.suffix.lower() != ".part":
                            final_path = candidate

                try:
                    command = self.runner.build_download_command(
                        media.source_url,
                        selection,
                        output_template,
                        use_cookies=use_cookies,
                        cookie_path=cookie_path,
                        pot_provider_url=provider_url,
                        temporary_dir=task_dir,
                        download_thumbnail=download_thumbnail,
                    )
                    result = self.runner.run_stream(
                        command, on_line=consume, cancel_event=cancel_event, pause_event=pause_event
                    )
                    # yt-dlp has exited, but validation and the commit are still
                    # ahead: a cancel that arrives now must still stop the task.
                    self._raise_if_cancelled(cancel_event)
                    if selection.wants_subtitles and self.runner.settings.normalize_online_subtitles:
                        self._normalize_sandbox_subtitles(
                            task_dir,
                            youtube_automatic=(
                                selection.subtitle_automatic
                                and self._is_youtube_host(media.source_url)
                            ),
                            subtitle_only=selection.subtitle_only,
                        )
                    if selection.subtitle_only:
                        # yt-dlp prints ``after_move:%(filepath)s`` for the media
                        # file only, and ``--skip-download`` means there is none;
                        # the sandbox itself is the report.
                        final_path = self._drop_subtitle_language(
                            self._sandbox_subtitle(task_dir)
                        )
                    # 同理，媒体+字幕的任务里 after_move 只报视频，字幕得自己找。
                    sandbox_subtitle = (
                        self._drop_subtitle_language(self._sandbox_subtitle(task_dir))
                        if selection.wants_subtitles and not selection.subtitle_only
                        else None
                    )
                    if result.returncode != 0:
                        error_summary = self.runner.error_summary(result.stdout, result.stderr)
                        if final_path is not None and (
                            selection.subtitle_only
                            or self._is_valid_completed_artifact(
                                final_path, expected_total_bytes, media.duration_seconds
                            )
                        ):
                            self._raise_if_cancelled(cancel_event)
                            if on_progress:
                                on_progress(ProgressInfo("正在整理文件"))
                            committed, plan = self._commit(
                                task_dir, target_dir, final_path, cancel_event
                            )
                            if committed is not None:
                                return DownloadResult(
                                    str(committed),
                                    selection,
                                    True,
                                    error_summary,
                                    degradation_reason,
                                    self._committed_subtitle(plan, task_dir, sandbox_subtitle),
                                )
                        raise classify_yt_dlp_error(error_summary, download=True)
                    if final_path is None or not final_path.is_file() or final_path.suffix.lower() == ".part":
                        raise DownloadFailedError(
                            self._missing_subtitle_reason(task_dir)
                            if selection.subtitle_only
                            else "yt-dlp did not report a completed output file."
                        )
                    if not selection.subtitle_only:
                        # Validate while the artifact is still sandboxed: a rejected
                        # file must never have existed in the user's output folder.
                        self.validator.validate(final_path, expected_duration=media.duration_seconds)
                    self._raise_if_cancelled(cancel_event)
                    if on_progress:
                        on_progress(ProgressInfo("正在整理文件"))
                    committed, plan = self._commit(task_dir, target_dir, final_path, cancel_event)
                    if committed is None:
                        raise DownloadFailedError("yt-dlp did not report a completed output file.")
                    return DownloadResult(
                        str(committed),
                        selection,
                        True,
                        degradation_reason=degradation_reason,
                        subtitle_path=self._committed_subtitle(plan, task_dir, sandbox_subtitle),
                    )
                except CancelledError:
                    if pot_lease_active:
                        self.pot_manager.release()
                        pot_lease_active = False
                    if preserve_partials is None or not preserve_partials.is_set():
                        self._discard_task_dir(task_dir)
                    raise
                finally:
                    if pot_lease_active:
                        self.pot_manager.release()
            finally:
                if cookie_snapshot_dir is not None:
                    shutil.rmtree(cookie_snapshot_dir, ignore_errors=True)
        finally:
            with self._active_lock:
                self._active_keys.discard(key)
            for dest in self._landed_by_task.pop(task_dir, ()):
                self._landed_targets.discard(dest)

    def retry_without_cookies(
        self,
        media: MediaInfo,
        selection: DownloadSelection,
        output_dir: str | Path,
        filename: str,
        *,
        on_progress: Callable[[ProgressInfo], None] | None = None,
        cancel_event: Event | None = None,
        download_thumbnail: bool | None = None,
    ) -> DownloadResult:
        """Repeat the same single-task request with only cookie options removed."""
        return self.download(
            media,
            selection,
            output_dir,
            filename,
            on_progress=on_progress,
            cancel_event=cancel_event,
            use_cookies=False,
            download_thumbnail=download_thumbnail,
        )

    def close(self) -> None:
        """Release the optional local Provider on application shutdown."""
        self.pot_manager.stop()

    @classmethod
    def task_sandbox(
        cls,
        output_dir: str | Path,
        media: MediaInfo,
        selection: DownloadSelection,
        filename: str,
    ) -> Path:
        """Where this exact (url, format, name) triple keeps its .part files."""
        key = cls.task_key(media.source_url, selection, filename)
        return Path(output_dir) / cls.TEMP_DIR_NAME / f"task_{key}"

    def probe_resumable_bytes(
        self,
        output_dir: str | Path,
        media: MediaInfo,
        selection: DownloadSelection,
        filename: str,
    ) -> int:
        """Best-effort byte count of a prior interrupted download's .part files."""
        task_dir = self.task_sandbox(output_dir, media, selection, filename)
        if not task_dir.is_dir():
            return 0
        total = 0
        for part in task_dir.rglob("*.part"):
            try:
                total += part.stat().st_size
            except OSError:
                continue
        return total

    @staticmethod
    def _safe_filename(value: str) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(". ")
        return cleaned[:180] or "online-video"

    @staticmethod
    def safe_filename(value: str) -> str:
        """公开入口：调用方判断「两个任务是否落到同一个文件」时必须用它。

        队列的重复判据过去比的是清洗**前**的字符串，而真正落盘的是清洗后的名字：
        `Best of 2024: Part 1` 与 `Best of 2024_ Part 1` 因此双双被放行，最终指向
        同一个文件。`task_key` 一直用的就是这套清洗，两条判据必须同源。
        """
        return DownloadService._safe_filename(value)

    #: yt-dlp 在沙箱里写的中间产物比成品长：`.f616.webm.part` 一类后缀最坏要 20 字符。
    SANDBOX_SUFFIX_BUDGET = 20
    #: 留给 MAX_PATH(259) 的余量，避免刚好卡在边界上。
    SANDBOX_PATH_BUDGET = 250
    #: 再挤也要给文件名留下可辨认的长度；比这还短说明输出目录本身就不可用。
    SANDBOX_MIN_STEM = 40

    @classmethod
    def _fit_to_sandbox(cls, value: str, task_dir: Path) -> str:
        """把输出模板的主干裁到「沙箱路径 + 中间产物后缀」不越过 MAX_PATH。

        固定 180 字符上限只保证了成品名恰好能过，真正越界的是 yt-dlp 的
        `.fNNN.<ext>.part` 中间产物，症状因此表现为「下载中途失败」。
        注意这里**不能**改 `_safe_filename`：`task_key` 用它算续传键，
        键随输出目录长度变化会让既有的断点全部失效。
        """
        stem = cls._safe_filename(value)
        available = (
            cls.SANDBOX_PATH_BUDGET
            - len(str(task_dir))
            - 1
            - cls.SANDBOX_SUFFIX_BUDGET
        )
        limit = max(cls.SANDBOX_MIN_STEM, min(len(stem), available))
        trimmed = stem[:limit].strip(". ")
        return trimmed or "online-video"

    #: 唯一可交付的字幕格式：翻译页、打包导出和 B 站字幕接口都只解析 ``.srt``。
    _TRANSLATION_READY_SUFFIX = ".srt"
    #: ``--convert-subs srt`` 失败时留在沙箱里的原始格式。它们只用来把「转换失败」
    #: 和「站点根本没写字幕」区分开，绝不作为结果交出去（N-09）。
    _RAW_SUBTITLE_SUFFIXES = (".vtt", ".ass", ".ssa", ".ttml", ".srv3")

    @classmethod
    def _sandbox_subtitle(cls, task_dir: Path) -> Path | None:
        """The converted SRT ``--convert-subs`` left in the sandbox, if any.

        原始 VTT/ASS 不算数：下游（翻译队列、B 站字幕）一份都读不了，把它当成结果
        交出去只会变成一个「已加入翻译队列」的假消息，队列里其实什么都没有。
        """
        return next(
            (
                path
                for path in sorted(task_dir.rglob("*"))
                if path.is_file()
                and path.suffix.lower() == cls._TRANSLATION_READY_SUFFIX
            ),
            None,
        )

    @classmethod
    def _missing_subtitle_reason(cls, task_dir: Path) -> str:
        """Why a subtitle-only task has nothing to hand over."""
        raw = cls._sandbox_unconverted_subtitle(task_dir)
        if raw is None:
            return "yt-dlp did not write a subtitle file for the selected language."
        return (
            "yt-dlp could not convert the subtitle to SRT "
            f"(left {raw.suffix.lower()}); 请确认组件里的 ffmpeg 可用后重试。"
        )

    @classmethod
    def _sandbox_unconverted_subtitle(cls, task_dir: Path) -> Path | None:
        """A raw subtitle left behind because the SRT conversion never happened."""
        return next(
            (
                path
                for path in sorted(task_dir.rglob("*"))
                if path.is_file() and path.suffix.lower() in cls._RAW_SUBTITLE_SUFFIXES
            ),
            None,
        )

    @staticmethod
    def _is_youtube_host(source_url: str) -> bool:
        try:
            host = urlsplit(source_url).hostname
        except ValueError:
            return False
        if not host:
            return False
        host = host.lower().rstrip(".")
        return any(
            host == domain or host.endswith("." + domain)
            for domain in ("youtube.com", "youtu.be", "youtube-nocookie.com")
        )

    def _normalize_sandbox_subtitles(
        self,
        task_dir: Path,
        *,
        youtube_automatic: bool,
        subtitle_only: bool,
    ) -> None:
        """Normalize every downloaded SRT before any language renaming or commit."""
        try:
            subtitle_files = sorted(
                path
                for path in task_dir.rglob("*")
                if path.is_file() and path.suffix.lower() == self._TRANSLATION_READY_SUFFIX
            )
        except OSError as error:
            self._raise_file_operation_error("find downloaded subtitles", error)

        for path in subtitle_files:
            try:
                original = path.read_text(encoding="utf-8-sig")
                normalized = normalize_online_srt(
                    original, youtube_automatic=youtube_automatic
                )
            except OSError as error:
                self._raise_file_operation_error("read downloaded subtitle", error)
            except (UnicodeError, ValueError):
                logger.warning(
                    "discarding invalid downloaded subtitle (%s)",
                    path.name,
                )
                try:
                    path.unlink()
                except OSError as unlink_error:
                    self._raise_file_operation_error(
                        "remove invalid downloaded subtitle", unlink_error
                    )
                if subtitle_only:
                    raise DownloadFailedError(
                        "The downloaded subtitle is not a valid non-empty SRT file."
                    )
                continue
            if normalized != original:
                try:
                    path.write_text(normalized, encoding="utf-8")
                except OSError as error:
                    self._raise_file_operation_error("write normalized subtitle", error)

    #: ``en`` / ``en-US`` / ``zh-Hans`` / ``en-orig``：yt-dlp 写字幕时固定把语言
    #: 标签插在扩展名前，谁都关不掉。
    _SUBTITLE_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*$")

    @classmethod
    def _drop_subtitle_language(cls, path: Path | None) -> Path | None:
        """把沙箱里的 ``video.en-US.srt`` 改名成 ``video.srt``。

        语言标签落在**主干**里，下游一律按 stem 取名——打包导出就是拿它当目录
        名，于是一条英文字幕会开出一个叫 ``video.en-US`` 的文件夹。在提交前改
        名，`_plan_destinations` 的同族判定（``video.`` 前缀）照旧成立。
        目标名已被占用（同时下了多条语言）时保持原样，宁可带标签也不覆盖。
        """
        if path is None:
            return None
        stem = path.name[: -len(path.suffix)] if path.suffix else path.name
        head, _, tag = stem.rpartition(".")
        if not head or not cls._SUBTITLE_LANGUAGE_TAG.match(tag):
            return path
        target = path.with_name(f"{head}{path.suffix}")
        if target.exists():
            return path
        try:
            path.rename(target)
        except OSError:
            return path
        return target

    @staticmethod
    def _committed_subtitle(
        plan: dict[Path, Path], task_dir: Path, sandbox_subtitle: Path | None
    ) -> str:
        """Where the sidecar the sandbox held ended up after the shared-stem move."""
        if sandbox_subtitle is None:
            return ""
        try:
            rel = sandbox_subtitle.relative_to(task_dir)
        except ValueError:
            return ""
        landed = plan.get(rel)
        return str(landed) if landed is not None else ""

    @staticmethod
    def _validate_subtitle_selection(media: MediaInfo, selection: DownloadSelection) -> None:
        """Refuse a language the parse never reported, before yt-dlp runs.

        ``--write-subs`` for a language the site does not carry exits 0 and
        writes nothing, which would surface as the far less useful "yt-dlp did
        not write a subtitle file" at the end of a network round trip.
        """
        if not selection.subtitle_languages:
            raise ValidationFailedError("A subtitle download must name at least one language.")
        available = {(track.language, track.automatic) for track in media.subtitles}
        missing = [
            language
            for language in selection.subtitle_languages
            if (language, selection.subtitle_automatic) not in available
        ]
        if missing:
            kind = "automatic" if selection.subtitle_automatic else "published"
            raise ValidationFailedError(
                f"This video has no {kind} subtitles for: {', '.join(missing)}."
            )

    def _validate_selection(self, media: MediaInfo, selection: DownloadSelection) -> None:
        result = FormatSelector.validate_selection(media.formats, selection)
        if not result.valid:
            raise ValidationFailedError("; ".join(result.errors))
        formats = {media_format.format_id: media_format for media_format in media.formats}
        video = formats.get(selection.video_format_id or "")
        audio = formats.get(selection.audio_format_id or "")
        if selection.audio_only:
            if video is not None or audio is None or not audio.is_audio_only:
                raise ValidationFailedError("Audio-only download requires a selected audio-only stream.")
            return
        if video is None or not video.has_video:
            raise ValidationFailedError("Video download requires a selected video stream.")
        if audio is not None and not audio.is_audio_only:
            raise ValidationFailedError("Selected audio stream is invalid.")
        expected_container = FormatSelector.choose_container(video, audio, audio_only=False)
        if selection.container != expected_container:
            raise ValidationFailedError("Selected output container is incompatible with the selected streams.")

    @classmethod
    def _parse_progress(cls, line: str) -> ProgressInfo | None:
        if line.startswith(cls._POSTPROCESS_PREFIX):
            values = line[len(cls._POSTPROCESS_PREFIX):].split("|", 1)
            status = values[0].strip() if values else ""
            processor = values[1].strip() if len(values) > 1 else ""
            return ProgressInfo(cls._postprocess_phase(status, processor))
        if not line.startswith(cls._PROGRESS_PREFIX):
            return None
        values = line[len(cls._PROGRESS_PREFIX):].split("|", 6)
        if len(values) != 7:
            return None
        percent = cls._number(values[0].strip().rstrip("%"))
        downloaded = cls._integer(values[1])
        total = cls._integer(values[2])
        estimated_total = cls._integer(values[3])
        total_is_estimate = total is None and estimated_total is not None
        total = total or estimated_total
        speed = cls._number(values[4])
        eta = cls._number(values[5])
        filename = values[6].strip()
        if filename == "NA":
            filename = ""
        return ProgressInfo(
            "download",
            percent,
            downloaded,
            total,
            speed,
            eta,
            filename,
            total_is_estimate,
        )

    # yt-dlp fills %(progress.postprocessor)s from PostProcessor.pp_key(), which
    # strips the trailing "PP" *and* any leading "FFmpeg" -- the reported name is
    # "ThumbnailsConvertor", never "FFmpegThumbnailsConvertorPP". Keying this map
    # on the prefixed spelling made every lookup miss and leaked the raw English
    # processor name into the task list.
    _POSTPROCESS_NAMES = {
        "Merger": "合并音视频",
        "Metadata": "嵌入元数据",
        "ThumbnailsConvertor": "转换封面",
        "EmbedThumbnail": "嵌入封面",
        "ExtractAudio": "提取音频",
        "FixupM4a": "修复音频容器",
        "FixupM3u8": "修复媒体流",
        "MoveFilesAfterDownload": "整理文件",
    }

    @classmethod
    def _postprocess_phase(cls, status: str, processor: str) -> str:
        key = processor[6:] if processor.startswith("FFmpeg") else processor
        if key.endswith("PP"):
            key = key[:-2]
        action = cls._POSTPROCESS_NAMES.get(key, key or "后处理")
        states = {"started": "开始", "processing": "处理中", "finished": "完成"}
        return f"{action}{states.get(status, '')}"

    @staticmethod
    def _number(value: str) -> float | None:
        # `inf` / `nan` 会被 float() 接受，随后作为速度或 ETA 一路进到界面。
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None

    @staticmethod
    def _integer(value: str) -> int | None:
        # yt-dlp 的进度模板可能渲染出 `inf` / `1e400`（估算字段）：int(float(...))
        # 对无穷大抛的是 OverflowError，只捕 ValueError 会让它冒出读循环，
        # 整个下载以一个与真实原因无关的 OverflowError 失败。
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed):
            return None
        return int(parsed) if parsed >= 0 else None

    @staticmethod
    def _raise_if_cancelled(cancel_event: Event | None) -> None:
        """Every stage after yt-dlp exits is still cancellable until the commit runs."""
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()

    def _commit(
        self,
        task_dir: Path,
        target_dir: Path,
        reported_path: Path | None,
        cancel_event: Event | None = None,
    ) -> tuple[Path | None, dict[Path, Path]]:
        """Commit and report *where every artifact landed*, not just the main one.

        A media task that also wrote an online subtitle needs the committed path
        of that sidecar, and only the landing plan knows it: the shared-stem
        rename means it cannot be reconstructed from the main path alone.
        """
        try:
            return self._commit_artifacts(task_dir, target_dir, reported_path, cancel_event)
        except OSError as error:
            self._raise_file_operation_error("commit downloaded files", error)

    def _raise_file_operation_error(self, operation: str, error: OSError) -> None:
        """Log a redacted local-file diagnostic and raise its actionable error."""
        redactor = getattr(self.runner, "redact_diagnostic", None)
        detail = redactor(str(error)) if callable(redactor) else redact_text(str(error))
        logger.warning("download file operation failed (%s): %s", operation, detail)
        raise classify_os_error(error, operation=operation) from error

    def _commit_artifacts(
        self,
        task_dir: Path,
        target_dir: Path,
        reported_path: Path | None,
        cancel_event: Event | None = None,
    ) -> tuple[Path | None, dict[Path, Path]]:
        """Atomically publish validated sandbox output into ``target_dir``.

        Contract, in order of importance:

        * An existing file in ``target_dir`` is *never* unlinked or overwritten.
          A collision -- with a previous session, a restart, or a concurrently
          finishing task -- always resolves to a fresh ``name (2).ext``.
        * The main media and all of its sidecars (cover, description, subtitle)
          commit under **one** shared stem, so ``video (2).mp4`` is always paired
          with ``video (2).jpg`` instead of being renamed independently.
        * Nothing moves until every destination has been reserved, and any
          failure mid-move rolls the already-moved files back into the sandbox,
          leaving the resumable ``.part`` set intact.

        Serialized by ``_LANDING_LOCK`` against every other task's reservation.
        """
        reported_rel: Path | None = None
        if reported_path is not None:
            try:
                reported_rel = reported_path.relative_to(task_dir)
            except ValueError:
                reported_rel = None
        artifacts = self._collect_artifacts(task_dir)
        if not artifacts:
            return None, {}
        if reported_rel is None or reported_rel not in artifacts:
            reported_rel = next(
                (rel for rel in artifacts if rel.suffix.lower() not in self._AUXILIARY_SUFFIXES),
                None,
            )
            if reported_rel is None:
                return None, {}

        claimed = self._landed_by_task.setdefault(task_dir, [])
        moved: list[tuple[Path, Path]] = []
        with _LANDING_LOCK:
            plan = self._plan_destinations(target_dir, artifacts, reported_rel)
            self._raise_if_cancelled(cancel_event)
            for dest in plan.values():
                self._landed_targets.add(dest)
                claimed.append(dest)
            try:
                for rel, dest in plan.items():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(task_dir / rel), str(dest))
                    moved.append((task_dir / rel, dest))
            except OSError:
                for source, dest in reversed(moved):
                    try:
                        shutil.move(str(dest), str(source))
                    except OSError:
                        pass
                for dest in plan.values():
                    self._landed_targets.discard(dest)
                    if dest in claimed:
                        claimed.remove(dest)
                raise
        shutil.rmtree(task_dir, ignore_errors=True)
        try:
            task_dir.parent.rmdir()
        except OSError:
            pass
        return plan[reported_rel], plan

    @staticmethod
    def _collect_artifacts(task_dir: Path) -> list[Path]:
        """Sandbox-relative paths worth committing, .part/.ytdl leftovers excluded."""
        artifacts: list[Path] = []
        for root, _dirs, files in os.walk(task_dir):
            for name in sorted(files):
                if Path(name).suffix.lower() in (".part", ".ytdl"):
                    continue
                artifacts.append((Path(root) / name).relative_to(task_dir))
        return artifacts

    def _plan_destinations(
        self,
        target_dir: Path,
        artifacts: list[Path],
        main_rel: Path,
    ) -> dict[Path, Path]:
        """Map every sandbox artifact to a free destination, sharing one stem."""
        base_stem = main_rel.name[: -len(main_rel.suffix)] if main_rel.suffix else main_rel.name
        family = [
            rel
            for rel in artifacts
            if rel.parent == main_rel.parent
            and (rel.name == main_rel.name or rel.name.startswith(f"{base_stem}."))
        ]
        marker = self._free_stem_marker(target_dir, main_rel.parent, base_stem, family)
        plan: dict[Path, Path] = {}
        for rel in family:
            renamed = f"{base_stem}{marker}{rel.name[len(base_stem):]}"
            plan[rel] = target_dir / rel.parent / renamed
        for rel in artifacts:
            if rel in plan:
                continue
            plan[rel] = self._unique_destination(target_dir / rel, plan.values())
        return plan

    def _free_stem_marker(
        self,
        target_dir: Path,
        parent: Path,
        base_stem: str,
        family: list[Path],
    ) -> str:
        """Smallest `` (N)`` suffix under which *every* family member is free."""
        counter = 1
        while True:
            marker = "" if counter == 1 else f" ({counter})"
            candidates = [
                target_dir / parent / f"{base_stem}{marker}{rel.name[len(base_stem):]}"
                for rel in family
            ]
            if not any(
                candidate in self._landed_targets or candidate.exists() for candidate in candidates
            ):
                return marker
            counter += 1

    def _unique_destination(self, dest: Path, reserved: Iterable[Path] = ()) -> Path:
        taken = set(reserved)
        counter = 2
        candidate = dest
        while candidate in self._landed_targets or candidate in taken or candidate.exists():
            candidate = dest.with_name(f"{dest.stem} ({counter}){dest.suffix}")
            counter += 1
        return candidate

    @staticmethod
    def _discard_task_dir(task_dir: Path) -> None:
        """Destroy a cancelled task's sandbox, retrying past Windows file-lock delays."""
        if not task_dir.exists():
            return
        time.sleep(1.0)
        for _ in range(5):
            shutil.rmtree(task_dir, ignore_errors=True)
            if not task_dir.exists():
                break
            time.sleep(0.5)
        try:
            task_dir.parent.rmdir()
        except OSError:
            pass

    def sweep_cookie_snapshots(
        self,
        *,
        temp_dir: str | Path | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
        include_legacy: bool = False,
    ) -> int:
        """Delete cookie snapshots whose owning process is gone; returns the count.

        强杀 / 崩溃 / 断电时 ``finally`` 不执行，受控 session 目录里会留下完整
        可用的明文会话 Cookie。``include_legacy`` 仅在实际开始下载时额外清扫旧
        ``%TEMP%`` 的同前缀目录，绝不扫描或删除不匹配的系统临时文件。
        目录名带属主 PID，据此回收；PID 会被系统复用，再加一道年龄上限兜底——
        年龄兜底同时回收旧版本留下的、不带 PID 的遗留快照。
        """

        alive = is_pid_alive or _pid_is_alive
        root = Path(temp_dir) if temp_dir is not None else SESSION_TEMP_DIR
        removed = self._sweep_cookie_snapshot_root(root, alive)
        if include_legacy and temp_dir is None:
            legacy_root = Path(tempfile.gettempdir())
            try:
                same_root = legacy_root.resolve() == root.resolve()
            except OSError:
                same_root = legacy_root == root
            if not same_root:
                removed += self._sweep_cookie_snapshot_root(legacy_root, alive)
        return removed

    def _sweep_cookie_snapshot_root(
        self, root: Path, alive: Callable[[int], bool]
    ) -> int:
        """Sweep one known root; callers choose current versus legacy scope."""

        try:
            entries = sorted(root.iterdir())
        except OSError:
            return 0
        cutoff = time.time() - self._COOKIE_SNAPSHOT_MAX_AGE_SECONDS
        removed = 0
        for entry in entries:
            if not entry.name.startswith(self.COOKIE_SNAPSHOT_PREFIX):
                continue
            owner, _, _ = entry.name[len(self.COOKIE_SNAPSHOT_PREFIX):].partition("-")
            pid = int(owner) if owner.isdigit() else None
            if pid == os.getpid():
                continue
            try:
                if not entry.is_dir():
                    continue
                expired = newest_mtime(entry) < cutoff
            except OSError:
                continue
            if pid is not None and alive(pid) and not expired:
                continue
            if pid is None and not expired:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                removed += 1
        return removed

    def _protected_task_names(self, extra_keys: frozenset[str] = frozenset()) -> set[str]:
        with self._active_lock:
            keys = set(self._active_keys)
        keys.update(extra_keys)
        return {f"task_{key}" for key in keys}

    def _sweep_orphan_task_dirs(
        self, temp_root: Path, protected_keys: frozenset[str] = frozenset()
    ) -> None:
        """Reclaim sandboxes left behind by crashes/interrupts older than the retention window.

        保护集覆盖本进程内**所有**在途任务，而不只是当前这一个：续传任务的沙箱
        mtime 可以早于保留窗口，并发启动的同伴不得把它扫掉。因此保护集必须**实时**
        从 ``_active_keys`` 读，且在真正删除前再读一次——快照会在锁外老化，另一个
        任务在快照之后登记的沙箱会被连同 ``.part`` 一起删掉，断点续传静默归零。
        ``protected_keys`` 只是额外补充的保护键（测试与调用方的显式保护）。
        """
        if not temp_root.is_dir():
            return
        cutoff = time.time() - self._ORPHAN_MAX_AGE_SECONDS
        for entry in temp_root.iterdir():
            if not entry.is_dir() or not entry.name.startswith("task_"):
                continue
            if entry.name in self._protected_task_names(protected_keys):
                continue
            if newest_mtime(entry) < cutoff:
                # 扫描 mtime 期间可能又有任务登记进来，删除前复核最后一次。
                if entry.name in self._protected_task_names(protected_keys):
                    continue
                shutil.rmtree(entry, ignore_errors=True)

    def _is_valid_completed_artifact(
        self,
        path: Path | None,
        expected_total_bytes: int,
        expected_duration: float | None,
    ) -> bool:
        """Accept a valid final file when Windows cleanup makes yt-dlp exit non-zero.

        Runs entirely against the still-sandboxed artifact, so a salvage attempt
        that turns out to be unusable never reaches the user's output directory.
        """
        if path is None or path.suffix.lower() == ".part":
            return False
        try:
            actual_size = path.stat().st_size
        except OSError:
            return False
        if actual_size < self._MIN_VALID_MEDIA_BYTES:
            return False
        if expected_total_bytes and actual_size / expected_total_bytes < 0.5:
            return False
        try:
            self.validator.validate(path, expected_duration=expected_duration)
        except ValidationError:
            return False
        return True
