"""Safe subprocess integration for the standalone yt-dlp executable."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from queue import Empty, Queue
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable, Sequence

from core.redaction import redact_text
from subforge_app.components import ResolutionSource, configured_component_resolver

from .errors import (
    CancelledError,
    ExecutableNotFoundError,
    NetworkError,
    ValidationFailedError,
    classify_os_error,
)
from .models import DownloadSelection, OnlineVideoSettings


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProcessOutput:
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class YtDlpRunner:
    """Locate yt-dlp and execute isolated CLI commands with UTF-8 output."""

    _POT_PLUGIN_FILES = (
        "getpot_bgutil.py",
        "getpot_bgutil_http.py",
        "getpot_bgutil_cli.py",
    )

    _TOOL_NAMES = {
        "yt_dlp": ("yt_dlp_path", "yt-dlp", "yt-dlp.exe", "yt-dlp"),
        "ffmpeg": ("ffmpeg_path", "ffmpeg", "ffmpeg.exe", "ffmpeg"),
        "ffprobe": ("ffprobe_path", "ffmpeg", "ffprobe.exe", "ffprobe"),
    }

    def __init__(self, settings: OnlineVideoSettings, app_root: str | Path | None = None) -> None:
        self.settings = settings
        self.app_root = Path(app_root) if app_root else Path(__file__).resolve().parent.parent
        # Feature-specific settings are checked in locate_tool() first.  This
        # adapter then contributes a persisted global default before managed,
        # legacy and PATH resolution.
        self._component_resolver = configured_component_resolver(app_root=self.app_root)

    def locate_tool(self, tool: str) -> Path:
        try:
            setting_name, component_id, bundled_name, path_name = self._TOOL_NAMES[tool]
        except KeyError as error:
            raise ValueError(f"Unknown tool: {tool}") from error
        configured = Path(getattr(self.settings, setting_name)) if getattr(self.settings, setting_name) else None
        if configured and configured.is_file():
            if component_id == "ffmpeg":
                logger.debug("Using explicitly configured standalone %s path for compatibility", tool)
            return configured
        component = self._component_resolver.resolve(component_id)
        if component.available:
            for member in component.files:
                if member.name.casefold() == bundled_name.casefold():
                    return member

        # Keep the former non-Windows command fallback; the built-in catalog
        # intentionally validates the Windows application bundles.
        if os.name != "nt":
            resolved = shutil.which(path_name) or shutil.which(bundled_name)
            if resolved:
                return Path(resolved)
        raise ExecutableNotFoundError(bundled_name)

    def has_pot_plugin(self) -> bool:
        """Whether the selected yt-dlp can load the shipped HTTP POT plugin."""
        return self.pot_plugin_dir() is not None

    def pot_plugin_dir(self) -> Path | None:
        """Locate the provider package for the selected or bundled yt-dlp layout."""
        plugin_roots: list[Path] = []
        provider = self._component_resolver.resolve("pot-provider")
        if provider.source is ResolutionSource.MANAGED and provider.root is not None:
            plugin_roots.append(
                provider.root
                / "yt-dlp-plugins"
                / "bgutil-ytdlp-pot-provider"
            )
        try:
            executable = self.locate_tool("yt_dlp")
        except ExecutableNotFoundError:
            executable = None
        if executable is not None:
            plugin_roots.append(
                executable.parent
                / "yt-dlp-plugins"
                / "bgutil-ytdlp-pot-provider"
            )
        plugin_roots.append(
            self.app_root / "tools" / "yt-dlp" / "yt-dlp-plugins" / "bgutil-ytdlp-pot-provider",
        )
        for root in plugin_roots:
            extractor = root / "yt_dlp_plugins" / "extractor"
            if all((extractor / name).is_file() for name in self._POT_PLUGIN_FILES):
                return root.resolve()
        return None

    def pot_provider_url(self, requested_url: str) -> str:
        """Use a Provider only when the selected yt-dlp can load its plugin."""
        return requested_url if requested_url and self.pot_plugin_dir() else ""

    def build_metadata_command(
        self,
        url: str,
        *,
        use_cookies: bool = True,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
    ) -> list[str]:
        command = [
            str(self.locate_tool("yt_dlp")),
            "--ignore-config",
            "--no-color",
            "-J",
            "--no-playlist",
            "--encoding",
            "utf-8",
            "--socket-timeout",
            str(self.settings.timeout_seconds),
            "--retries",
            str(self.settings.retries),
        ]
        # 元数据请求本身不转码，但 yt-dlp 仍会检查 ffmpeg 并在缺失时告警；既然
        # 本项目自带 ffmpeg，就把位置指过去，免得每次解析都在日志里留下一条
        # 「ffmpeg not found」——那是一条会把人带偏的假故障。
        if (ffmpeg := self._locate_optional_tool("ffmpeg")) is not None:
            command.extend(("--ffmpeg-location", str(ffmpeg)))
        command.extend(
            self._common_options(
                use_cookies=use_cookies,
                cookie_path=cookie_path,
                pot_provider_url=pot_provider_url,
            )
        )
        command.append(url)
        return command

    def build_download_command(
        self,
        url: str,
        selection: DownloadSelection,
        output_template: str,
        *,
        use_cookies: bool = True,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
        temporary_dir: str | Path | None = None,
        download_thumbnail: bool | None = None,
    ) -> list[str]:
        if selection.subtitle_only:
            return self.build_subtitle_command(
                url,
                selection,
                output_template,
                use_cookies=use_cookies,
                cookie_path=cookie_path,
                pot_provider_url=pot_provider_url,
                temporary_dir=temporary_dir,
            )
        if not selection.format_spec:
            raise ValidationFailedError("A download selection must contain at least one format ID.")
        command = [
            str(self.locate_tool("yt_dlp")),
            "--ignore-config",
            "--no-color",
            "--no-playlist",
            "--newline",
            # The ``--print after_move:`` below implies ``--quiet``, and yt-dlp derives
            # ``noprogress`` from ``quiet`` -- without this the download progress template
            # is never emitted and only postprocess phases reach the UI.
            "--progress",
            "--encoding",
            "utf-8",
            "--socket-timeout",
            str(self.settings.timeout_seconds),
            "--retries",
            str(self.settings.retries),
            "--fragment-retries",
            str(self.settings.retries),
            "--continue",
            "-f",
            selection.format_spec,
            "-o",
            output_template,
            "--progress-template",
            "download:__SUBFORGE_PROGRESS__|%(progress._percent_str)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(progress.filename)s",
            "--progress-template",
            "postprocess:__SUBFORGE_POSTPROCESS__|%(progress.status)s|%(progress.postprocessor)s",
            "--print",
            "after_move:__SUBFORGE_FINAL__|%(filepath)s",
        ]
        if temporary_dir:
            command.extend(("--paths", f"home:{temporary_dir}"))
            command.extend(("--paths", f"temp:{temporary_dir}"))
        thumbnail = self.settings.download_thumbnail if download_thumbnail is None else download_thumbnail
        needs_ffmpeg = (
            bool(selection.video_format_id and selection.audio_format_id and not selection.audio_only)
            or thumbnail
            or self.settings.embed_metadata
            # --convert-subs 只在源字幕不是 srt 时才真正调用 ffmpeg，但这条命令
            # 已经因为合流/封面而需要它，多指一次没有代价。
            or selection.wants_subtitles
        )
        if needs_ffmpeg:
            command.extend(("--ffmpeg-location", str(self.locate_tool("ffmpeg"))))
        if selection.wants_subtitles:
            # 与视频一起下站点自带的字幕：它替代的是本地 Whisper 转录，不是下载
            # 本身，所以这里既不加 --skip-download 也不改动格式选择。作者字幕与
            # ASR 字幕是两个不同的开关，选错的那个会静默地什么都不写。
            command.extend(
                (
                    "--write-auto-subs" if selection.subtitle_automatic else "--write-subs",
                    "--sub-langs",
                    ",".join(selection.subtitle_languages),
                    "--convert-subs",
                    "srt",
                )
            )
        if thumbnail:
            command.extend(("--write-thumbnail", "--convert-thumbnails", "jpg"))
        if self.settings.embed_metadata:
            command.append("--embed-metadata")
        if selection.video_format_id and selection.audio_format_id and not selection.audio_only:
            command.extend(("--merge-output-format", selection.container))
        command.extend(
            self._common_options(
                use_cookies=use_cookies,
                cookie_path=cookie_path,
                pot_provider_url=pot_provider_url,
            )
        )
        command.append(url)
        return command

    def build_subtitle_command(
        self,
        url: str,
        selection: DownloadSelection,
        output_template: str,
        *,
        use_cookies: bool = True,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
        temporary_dir: str | Path | None = None,
    ) -> list[str]:
        """Fetch the site's own subtitles as SRT, without touching a media stream.

        ``--skip-download`` means there is no format to select and no progress
        stream worth merging; the whole point of this path is that it costs a
        few kilobytes instead of a whole video.  Author-provided tracks and ASR
        captions are requested by *different* flags, so a track the user picked
        as automatic must never be requested with ``--write-subs`` -- yt-dlp
        would silently write nothing and the task would look like a failure.
        """
        if not selection.subtitle_languages:
            raise ValidationFailedError("A subtitle download must name at least one language.")
        command = [
            str(self.locate_tool("yt_dlp")),
            "--ignore-config",
            "--no-color",
            "--no-playlist",
            "--newline",
            "--progress",
            "--encoding",
            "utf-8",
            "--socket-timeout",
            str(self.settings.timeout_seconds),
            "--retries",
            str(self.settings.retries),
            "--skip-download",
            "--write-auto-subs" if selection.subtitle_automatic else "--write-subs",
            "--sub-langs",
            ",".join(selection.subtitle_languages),
            # SRT is what the translation workspace reads; VTT/JSON3 sources are
            # converted by ffmpeg rather than handed on in a format that would
            # be rejected one page later.
            "--convert-subs",
            "srt",
            "-o",
            output_template,
        ]
        # ffmpeg 只在源字幕不是 srt 时才被 SubtitlesConvertor 用到，缺它不该让
        # 一条本来就下得下来的字幕直接失败：找得到就指过去，找不到就交给 yt-dlp
        # 自己的转换（并在真的需要外部转换时由它报错）。
        ffmpeg = self._locate_optional_tool("ffmpeg")
        if ffmpeg is not None:
            command.extend(("--ffmpeg-location", str(ffmpeg)))
        if temporary_dir:
            command.extend(("--paths", f"home:{temporary_dir}"))
            command.extend(("--paths", f"temp:{temporary_dir}"))
        command.extend(
            self._common_options(
                use_cookies=use_cookies,
                cookie_path=cookie_path,
                pot_provider_url=pot_provider_url,
            )
        )
        command.append(url)
        return command

    def _common_options(
        self,
        *,
        use_cookies: bool,
        cookie_path: str | Path | None = None,
        pot_provider_url: str = "",
    ) -> list[str]:
        options: list[str] = []
        if self.settings.proxy:
            options.extend(("--proxy", self.settings.proxy))
        if runtime := self.javascript_runtime():
            options.extend(("--js-runtimes", runtime))
        selected_cookie_path = Path(cookie_path) if cookie_path else None
        if use_cookies and selected_cookie_path and self._is_netscape_cookie_file(selected_cookie_path):
            options.extend(("--cookies", str(selected_cookie_path)))
        plugin_dir = self.pot_plugin_dir() if pot_provider_url else None
        if plugin_dir:
            options.extend(("--plugin-dirs", str(plugin_dir.parent)))
            options.extend(("--extractor-args", f"youtubepot-bgutilhttp:base_url={pot_provider_url}"))
        youtube_args: list[str] = []
        if self.settings.po_token:
            youtube_args.append(f"po_token={self.settings.po_token}")
        if pot_provider_url or self.settings.po_token:
            # YouTube 对默认客户端链（tv → web_safari → android_vr）强制 SABR 的
            # 视频只剩预合流 HLS：没有独立音频流，也就没法选音轨、没法只下音频。
            # `mweb` 是目前仍然返回完整 DASH 档位的客户端，但它要求 PO Token，
            # 所以只在真的拿得到 Token 时才追加——否则白搭一次 player 请求。
            # `default,` 前缀保留 yt-dlp 自己的顺序，mweb 只作兜底。
            youtube_args.append("player_client=default,mweb")
        if youtube_args:
            # 同一个 extractor 的多个参数必须合并成一条：重复传 `--extractor-args
            # youtube:` 只有最后一条生效，前面的会被整条覆盖掉。
            options.extend(("--extractor-args", f"youtube:{';'.join(youtube_args)}"))
        return options

    def javascript_runtime(self) -> str:
        """Choose a supported JavaScript runtime without forcing a YouTube client."""
        deno = self._component_resolver.resolve("deno")
        if deno.path:
            return "deno" if deno.source is ResolutionSource.PATH else f"deno:{deno.path}"
        for executable, runtime in (("node", "node"), ("bun", "bun"), ("qjs", "quickjs")):
            if shutil.which(executable):
                return runtime
        return ""

    def _locate_optional_tool(self, tool: str) -> Path | None:
        try:
            return self.locate_tool(tool)
        except ExecutableNotFoundError:
            return None

    @staticmethod
    def _is_netscape_cookie_file(path: Path) -> bool:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            return False
        has_header = False
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("# Netscape HTTP Cookie File"):
                has_header = True
                continue
            if stripped.startswith("#HttpOnly_"):
                line = line.replace("#HttpOnly_", "", 1)
            elif stripped.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) == 7:
                domain = fields[0].lstrip(".").lower()
                if has_header and any(
                    domain == suffix or domain.endswith(f".{suffix}")
                    for suffix in ("youtube.com", "google.com", "googleapis.com")
                ):
                    return True
        return False

    #: 元数据请求的墙钟下限：网络再慢也该在这之内返回，否则就是挂死。
    MIN_METADATA_DEADLINE_SECONDS = 60.0

    def metadata_deadline_seconds(self) -> float:
        """Wall-clock budget for one metadata run, derived from the user's settings."""
        settings = getattr(self, "settings", None)
        timeout = float(getattr(settings, "timeout_seconds", 0) or 0)
        retries = int(getattr(settings, "retries", 0) or 0)
        return max(self.MIN_METADATA_DEADLINE_SECONDS, timeout * (retries + 1) * 2)

    def run(self, command: Sequence[str], cancel_event: Event | None = None) -> ProcessOutput:
        """Run a command while allowing cancellation to tear down child processes."""
        logger.info("yt-dlp metadata request: %s", self._command_diagnostics(command))
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        process = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            startupinfo=self._windows_startupinfo(),
            creationflags=self._windows_creation_flags(),
            env=env,
        )
        # `settings.timeout_seconds` 只作为 `--socket-timeout` 传给 yt-dlp，
        # 不约束进程本身的生命周期：元数据进程挂死（例如本地 POT Provider 无响应）
        # 且调用方没传 cancel_event 时，这个循环会 100ms 一轮永远转下去。
        budget = self.metadata_deadline_seconds()
        deadline = time.monotonic() + budget
        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    self._terminate_process_tree(process)
                    raise CancelledError()
                if time.monotonic() >= deadline:
                    self._terminate_process_tree(process)
                    raise NetworkError(
                        f"yt-dlp 元数据请求超过 {budget:.0f} 秒仍未返回，已终止。"
                        "请检查网络、代理或本地 POT Provider 后重试。",
                        detail=f"metadata request exceeded {budget:.0f}s",
                    )
                try:
                    stdout, stderr = process.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if process.poll() is None:
                self._terminate_process_tree(process)
            raise
        output = ProcessOutput(
            command=tuple(str(part) for part in command),
            returncode=process.returncode or 0,
            stdout=self.decode_output(stdout),
            stderr=self.decode_output(stderr),
        )
        if output.returncode:
            logger.warning(
                "yt-dlp metadata failed (exit=%s): %s",
                output.returncode,
                # error_summary() already redacts; see its docstring.
                self.error_summary(output.stdout, output.stderr),
            )
        else:
            self._log_diagnostic_notices(output.stderr)
        return output

    def _degradation_notices(self, stderr: str, *, limit: int = 8) -> tuple[str, ...]:
        """The WARNING/ERROR lines yt-dlp printed while still exiting 0.

        Without ``-v`` these are rare and every one of them is worth keeping, so
        there is no filtering beyond de-duplication and a cap: the point is that
        an exit-0 run currently leaves *no* trace of why it degraded.
        """
        plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", stderr)
        notices: list[str] = []
        for line in plain.splitlines():
            stripped = line.strip()
            lowered = stripped.lower()
            if "warning:" not in lowered and "error:" not in lowered:
                continue
            notice = self._redact_diagnostic(stripped[:400])
            if notice not in notices:
                notices.append(notice)
            if len(notices) >= limit:
                break
        return tuple(notices)

    def _log_diagnostic_notices(self, stderr: str) -> None:
        """Record why a run that "succeeded" may still have handed back less.

        yt-dlp exits 0 while silently dropping every PO-Token-gated subtitle and
        every SABR-gated DASH format.  Without this the log says the request was
        made and nothing else, and the only visible symptom is an empty audio
        dropdown two dialogs later.
        """
        for notice in self._degradation_notices(stderr):
            logger.warning("yt-dlp notice on a successful run: %s", notice)

    def run_stream(
        self,
        command: Sequence[str],
        *,
        on_line: Callable[[str], None],
        cancel_event: Event | None = None,
        pause_event: Event | None = None,
    ) -> ProcessOutput:
        """Stream UTF-8 yt-dlp output while retaining a concise diagnostic tail."""
        self.log_download_request(command)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            process = subprocess.Popen(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                startupinfo=self._windows_startupinfo(),
                creationflags=self._windows_creation_flags(),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as error:
            logger.warning("yt-dlp download could not start: %s", self.redact_diagnostic(str(error)))
            raise classify_os_error(error, operation="start yt-dlp") from error
        lines: list[str] = []
        pending: Queue[str] = Queue()

        def read_output() -> None:
            if process.stdout is None:
                return
            for line in iter(process.stdout.readline, ""):
                while pause_event is not None and not pause_event.is_set():
                    if cancel_event and cancel_event.is_set():
                        return
                    pause_event.wait(timeout=0.5)
                pending.put(line.rstrip("\r\n"))

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        try:
            while process.poll() is None or not pending.empty():
                if cancel_event and cancel_event.is_set():
                    self._terminate_process_tree(process)
                    raise CancelledError()
                try:
                    line = pending.get(timeout=0.1)
                except Empty:
                    continue
                lines.append(line)
                if len(lines) > 200:
                    lines.pop(0)
                on_line(line)
            reader.join(timeout=1)
            while not pending.empty():
                line = pending.get_nowait()
                lines.append(line)
                on_line(line)
        except BaseException:
            if process.poll() is None:
                self._terminate_process_tree(process)
            raise
        output = "\n".join(lines)
        result = ProcessOutput(tuple(str(part) for part in command), process.returncode or 0, output, "")
        if result.returncode:
            logger.warning(
                "yt-dlp download failed (exit=%s): %s",
                result.returncode,
                self.error_summary(result.stdout, result.stderr),
            )
        else:
            # run_stream merges stderr into the streamed stdout pipe.
            self._log_diagnostic_notices(result.stdout)
        return result

    @staticmethod
    def decode_output(value: bytes | str | None) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        try:
            return value.decode("utf-8-sig")
        except UnicodeDecodeError:
            return value.decode("utf-8", errors="replace")

    def error_summary(self, stdout: str, stderr: str, *, limit: int = 600) -> str:
        """Return the most actionable yt-dlp error line without ANSI escapes.

        The summary is redacted here rather than at each call site. It does not
        only reach the log: ``download_service`` and ``yt_dlp_parser`` turn it
        straight into ``DownloadFailedError``/``MediaSourceError`` messages that
        surface in the UI, so "safe to log" and "safe to raise" must be the same
        text. Redacting in one place is what makes that true.
        """
        combined = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", f"{stderr}\n{stdout}")
        lines = [line.strip() for line in combined.splitlines() if line.strip()]
        summary = ""
        for line in reversed(lines):
            if "error:" in line.lower():
                summary = line[-limit:]
                break
        else:
            for line in reversed(lines):
                if "warning:" not in line.lower():
                    summary = line[-limit:]
                    break
            else:
                summary = lines[-1][-limit:] if lines else ""
        return self._redact_diagnostic(summary)

    @classmethod
    def _command_diagnostics(cls, command: Sequence[str]) -> str:
        """Shape-only description of an invocation: never a path, token or cookie."""
        values = tuple(str(part) for part in command)
        runtime = cls._option_value(values, "--js-runtimes") or "none"
        # ``deno:C:/Users/<name>/.../deno.exe`` would put a private path in the log.
        runtime = runtime.split(":", 1)[0] or "none"
        return (
            f"cookies_requested={'--cookies' in values} "
            f"pot_requested={'youtubepot-bgutilhttp' in ' '.join(values)} "
            f"js_runtime={runtime}"
        )

    def log_download_request(self, command: Sequence[str]) -> None:
        """Record that a download started, without recording how it authenticates."""
        logger.info("yt-dlp download request: %s", self._command_diagnostics(command))

    @staticmethod
    def _option_value(command: Sequence[str], option: str) -> str:
        try:
            return command[command.index(option) + 1]
        except (ValueError, IndexError):
            return ""

    def _redact_diagnostic(self, value: str) -> str:
        """Strip this runner's own secrets plus every generic secret shape.

        The pattern table used to live here. It now lives in
        ``core.redaction`` so the whisper command renderer and the API settings
        form share one implementation instead of three drifting copies; the
        settings-specific values below are what only this runner can know.
        """
        return self.redact_diagnostic(value)

    def redact_diagnostic(self, value: str) -> str:
        """Redact a free-form diagnostic before another media layer logs it."""
        return redact_text(
            value,
            extra_secrets=(
                self.settings.auth_file_path,
                self.settings.proxy,
                self.settings.po_token,
                self.settings.cookies_path,
            ),
        )

    @staticmethod
    def _windows_startupinfo() -> subprocess.STARTUPINFO | None:
        if os.name != "nt" or not hasattr(subprocess, "STARTUPINFO"):
            return None
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
        return startupinfo

    @staticmethod
    def _windows_creation_flags() -> int:
        return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                pass
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.communicate(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
