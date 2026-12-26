from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from base64 import b64decode
from pathlib import Path
from threading import Event

import pytest

from dataclasses import replace

from media_source.auth.auth_service import AuthService, CookieCredential
from media_source.auth.cookie_sentinel import CookieSentinel
from media_source.auth.pot_manager import PotProviderManager, PotProviderStatus
from media_source.auth import uac_refresh as uac_refresh_module
from media_source.auth.uac_refresh import UacCookieRefresher
from media_source import download_service as download_service_module
from media_source.download_service import DownloadService, _ProgressMerger
from media_source.errors import (
    CancelledError,
    CookieOrLoginRequiredError,
    DiskFullError,
    DownloadFailedError,
    FormatUnavailableError,
    NetworkError,
    PermissionDeniedError,
    ValidationError,
    ValidationFailedError,
)
from media_source.format_selector import FormatSelector
from media_source.media_validator import MediaValidator
from media_source.models import (
    DownloadSelection,
    ExecutionProfile,
    MediaFormat,
    MediaInfo,
    OnlineVideoSettings,
    SubtitleTrack,
)
from media_source.yt_dlp_runner import ProcessOutput, YtDlpRunner


class _PageWorkerStub:
    def __init__(self, *, running: bool = False) -> None:
        self.running = running
        self.cancelled = False
        self.deleted = False
        self.wait_calls: list[int] = []

    def cancel(self) -> None:
        self.cancelled = True

    def wait(self, timeout_ms: int) -> bool:
        self.wait_calls.append(timeout_ms)
        return not self.running

    def isRunning(self) -> bool:
        return self.running

    def deleteLater(self) -> None:
        self.deleted = True


def _netscape_cookie() -> str:
    names = ("SID", "HSID", "SSID", "SAPISID", "APISID")
    rows = ["# Netscape HTTP Cookie File"]
    rows.extend(f".youtube.com\tTRUE\t/\tTRUE\t0\t{name}\tsecret" for name in names)
    return "\n".join(rows) + "\n"


def _media(audio_only: bool = False) -> MediaInfo:
    audio = MediaFormat("audio", "https://cdn.test/audio", "m4a", acodec="mp4a.40.2", abr=128)
    if audio_only:
        formats = (audio,)
    else:
        video = MediaFormat("video", "https://cdn.test/video", "mp4", vcodec="avc1", height=720)
        formats = (video, audio)
    return MediaInfo("https://example.test/watch", "video", "A title", 100, formats)


def _tools(tmp_path: Path) -> OnlineVideoSettings:
    yt_dlp = tmp_path / "yt-dlp.exe"
    ffprobe = tmp_path / "ffprobe.exe"
    ffmpeg = tmp_path / "ffmpeg.exe"
    for executable in (yt_dlp, ffprobe, ffmpeg):
        executable.touch()
    return OnlineVideoSettings(
        yt_dlp_path=str(yt_dlp),
        ffprobe_path=str(ffprobe),
        ffmpeg_path=str(ffmpeg),
    )


def test_online_video_shutdown_reports_live_owned_worker_and_defers_service_close(
    qtbot, monkeypatch
):
    from gui.pages.online_video_page import OnlineVideoPage

    page = OnlineVideoPage(object())
    qtbot.addWidget(page)
    worker = _PageWorkerStub(running=True)
    page._function_workers.add(worker)
    closed: list[bool] = []
    monkeypatch.setattr(page.download_service, "close", lambda: closed.append(True))

    assert page.shutdown() is False
    assert worker in page._function_workers, "a live QThread must remain strongly owned"
    assert worker.wait_calls == [1000]
    assert closed == [], "services used by a live worker must remain available"

    worker.running = False
    assert page.shutdown() is True
    assert closed == [True]


def test_online_video_finished_workers_delete_later_without_clearing_new_generation(qtbot):
    from gui.pages.online_video_page import OnlineVideoPage

    page = OnlineVideoPage(object())
    qtbot.addWidget(page)

    old_parse = _PageWorkerStub()
    new_parse = _PageWorkerStub()
    page._parse_worker = new_parse
    page._clear_parse_worker(old_parse)
    assert page._parse_worker is new_parse
    assert old_parse.deleted

    old_thumbnail = _PageWorkerStub()
    new_thumbnail = _PageWorkerStub()
    page._thumbnail_workers.update((old_thumbnail, new_thumbnail))
    page._thumbnail_worker = new_thumbnail
    thumbnail_data = b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    page._set_thumbnail(old_thumbnail, thumbnail_data)
    assert page.thumbnail_label.pixmap() is None
    page._clear_thumbnail_worker(old_thumbnail)
    assert page._thumbnail_worker is new_thumbnail
    assert old_thumbnail not in page._thumbnail_workers
    assert old_thumbnail.deleted

    old_function = _PageWorkerStub()
    new_function = _PageWorkerStub()
    page._function_workers.update((old_function, new_function))
    page._cookie_refresh_worker = new_function
    page._clear_cookie_refresh_worker(old_function)
    assert page._cookie_refresh_worker is new_function
    assert old_function not in page._function_workers
    assert old_function.deleted

    page._parse_worker = None
    page._thumbnail_worker = None
    page._thumbnail_workers.clear()
    page._function_workers.clear()
    page._cookie_refresh_worker = None
    assert page.shutdown() is True


def test_cookie_sentinel_tracks_source_expiry_and_never_needs_cookie_metadata(tmp_path: Path):
    source = tmp_path / "manual-cookies.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)

    status = sentinel.install_from_file(source, source="manual")

    assert status.valid and status.source == "manual"
    metadata = json.loads(sentinel.metadata_path.read_text(encoding="utf-8"))
    assert metadata["source"] == "manual"
    assert "secret" not in sentinel.metadata_path.read_text(encoding="utf-8")
    expired = tmp_path / "expired.txt"
    expired.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1\tSID\tsecret\n", encoding="utf-8")
    assert sentinel.inspect(expired).state == "expired"


def test_cookie_sentinel_compliance_cleaning_keeps_only_active_youtube_session_cookies(tmp_path: Path):
    source = tmp_path / "cookies.txt"
    expiry_ms = int((time.time() + 3600) * 1000)
    required = ("SID", "HSID", "SSID", "SAPISID", "APISID")
    rows = ["# Netscape HTTP Cookie File"]
    rows.extend(f".youtube.com\tTRUE\t/\tTRUE\t{expiry_ms}\t{name}\tsecret" for name in required)
    rows.extend(
        (
            f".youtube.com\tTRUE\t/\tTRUE\t{expiry_ms}\tYSC\tvisitor",
            f".youtube.com\tTRUE\t/\tTRUE\t{expiry_ms}\tTRACKING\tremove",
            f".example.com\tTRUE\t/\tTRUE\t{expiry_ms}\tSID\tremove",
            ".youtube.com\tTRUE\t/\tTRUE\t1\tPREF\texpired",
        )
    )
    source.write_text("\n".join(rows) + "\n", encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)

    status = sentinel.install_from_file(source, source="manual")
    installed = sentinel.cookies_path.read_text(encoding="utf-8")

    assert status.valid
    assert status.cookie_count == 6
    assert "TRACKING" not in installed and "example.com" not in installed and "expired" not in installed
    assert str(expiry_ms) not in installed


def test_auth_service_cleans_existing_managed_cookie_before_passing_it_to_ytdlp(tmp_path: Path):
    source = tmp_path / "cookies.txt"
    expiry = int(time.time() + 3600)
    required = ("SID", "HSID", "SSID", "SAPISID", "APISID")
    rows = ["# Netscape HTTP Cookie File"]
    rows.extend(f".youtube.com\tTRUE\t/\tTRUE\t{expiry}\t{name}\tsecret" for name in required)
    rows.append(f".youtube.com\tTRUE\t/\tTRUE\t{expiry}\tTRACKING\tremove")
    source.write_text("\n".join(rows) + "\n", encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)
    sentinel.cleaning_enabled = False
    assert sentinel.install_from_file(source, source="manual").valid

    credential = AuthService(OnlineVideoSettings(auth_source="file"), sentinel).resolve_cookie()

    assert credential.path == sentinel.cookies_path
    assert "TRACKING" not in sentinel.cookies_path.read_text(encoding="utf-8")


def test_auth_service_ignores_invalid_manual_cookie_and_uses_managed_cookie(tmp_path: Path):
    invalid = tmp_path / "bad.txt"
    invalid.write_text("{}", encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)
    managed_source = tmp_path / "valid.txt"
    managed_source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel.install_from_file(managed_source, source="managed")

    credential = AuthService(OnlineVideoSettings(cookies_path=str(invalid)), sentinel).resolve_cookie()

    assert credential.path == sentinel.cookies_path
    assert credential.source == "managed"


def test_auth_service_imports_browser_cookie_into_the_single_managed_file(monkeypatch, tmp_path: Path):
    names = ("SID", "HSID", "SSID", "SAPISID", "APISID")
    monkeypatch.setattr(
        AuthService,
        "_extract_browser",
        staticmethod(lambda _source: [{"name": name, "value": "secret", "domain": "youtube.com"} for name in names]),
    )
    sentinel = CookieSentinel(tmp_path)
    service = AuthService(OnlineVideoSettings(auth_source="firefox"), sentinel)

    status = service.refresh()

    assert status.valid and status.source == "firefox"
    assert service.resolve_cookie().path == sentinel.cookies_path


def test_auth_service_disables_a_previously_managed_cookie_when_source_is_none(tmp_path: Path):
    source = tmp_path / "valid.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)
    sentinel.install_from_file(source, source="firefox")

    credential = AuthService(OnlineVideoSettings(auth_source="none"), sentinel).resolve_cookie()

    assert credential.path is None and credential.source == "disabled"


def test_uac_refresh_uses_derived_paths_and_atomic_request_result_files(
    tmp_path: Path, monkeypatch
):
    source = tmp_path / "source.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)
    replacements: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def tracked_replace(source_path, target_path):
        replacements.append((Path(source_path), Path(target_path)))
        return real_replace(source_path, target_path)

    monkeypatch.setattr(uac_refresh_module.os, "replace", tracked_replace)

    def successful_launcher(request_path: Path) -> bool:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request == {"source_path": str(source)}
        result_path = request_path.with_name(
            request_path.name.replace(".request.json", ".result.json")
        )
        uac_refresh_module._atomic_write_json(
            result_path,
            {
                "success": True,
                "category": "success",
                "reason": "",
                "residual_risk": uac_refresh_module.UAC_SECURITY_RESIDUAL,
            },
        )
        return True

    result = UacCookieRefresher(sentinel, launcher=successful_launcher).refresh_from_file(source)

    assert result.success and result.category == "success"
    assert "ACL" in result.residual_risk and "TOCTOU" in result.residual_risk
    protocol_targets = [
        target
        for _, target in replacements
        if ".request.json" in target.name or ".result.json" in target.name
    ]
    assert len(protocol_targets) == 2
    assert all(
        source_path.suffix == ".tmp"
        for source_path, target in replacements
        if target in protocol_targets
    )


def test_uac_helper_exception_returns_structured_failure_without_parent_timeout(
    tmp_path: Path, monkeypatch
):
    source = tmp_path / "source.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)

    class ExplodingSentinel:
        def __init__(self, app_root):
            assert Path(app_root) == tmp_path

        def install_from_file(self, *_args, **_kwargs):
            raise RuntimeError("injected helper failure")

    monkeypatch.setattr(uac_refresh_module, "CookieSentinel", ExplodingSentinel)

    def helper_launcher(request_path: Path) -> bool:
        assert uac_refresh_module._run_helper(request_path) == 1
        return True

    started = time.monotonic()
    result = UacCookieRefresher(sentinel, launcher=helper_launcher).refresh_from_file(
        source, timeout_seconds=5
    )

    assert time.monotonic() - started < 1
    assert not result.success
    assert result.category == "helper_exception"
    assert "RuntimeError" in result.reason
    assert "timed out" not in result.reason.lower()


def test_uac_helper_rejects_payload_paths_and_non_whitelisted_browser(tmp_path: Path):
    state_dir = tmp_path / "local_data" / "online_video"
    state_dir.mkdir(parents=True)
    token = "a" * 32
    request_path = state_dir / f"uac-{token}.request.json"
    result_path = state_dir / f"uac-{token}.result.json"
    attacker_result = tmp_path / "attacker-result.json"
    request_path.write_text(
        json.dumps(
            {
                "browser": "__dict__",
                "app_root": str(tmp_path / "attacker-root"),
                "result_path": str(attacker_result),
            }
        ),
        encoding="utf-8",
    )

    assert uac_refresh_module._run_helper(request_path) == 1

    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["category"] == "invalid_request"
    assert not attacker_result.exists()

    request_path.write_text(json.dumps({"browser": "__dict__"}), encoding="utf-8")
    result_path.unlink()
    assert uac_refresh_module._run_helper(request_path) == 1
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["category"] == "unsupported_browser"


def test_uac_helper_rejects_request_symlink_or_reparse(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "local_data" / "online_video"
    state_dir.mkdir(parents=True)
    token = "b" * 32
    request_path = state_dir / f"uac-{token}.request.json"
    result_path = state_dir / f"uac-{token}.result.json"
    request_path.write_text(json.dumps({"browser": "chrome"}), encoding="utf-8")
    real_is_reparse_point = uac_refresh_module._is_reparse_point

    def request_is_reparse_point(path: Path) -> bool:
        return path == request_path or real_is_reparse_point(path)

    monkeypatch.setattr(
        uac_refresh_module, "_is_reparse_point", request_is_reparse_point
    )

    assert uac_refresh_module._run_helper(request_path) == 1

    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["category"] == "unsafe_request_path"
    assert "reparse" in payload["reason"].lower() or "symlink" in payload["reason"].lower()


def test_uac_refresh_timeout_remains_distinct_when_no_helper_result_exists(tmp_path: Path):
    source = tmp_path / "source.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    result = UacCookieRefresher(
        CookieSentinel(tmp_path), launcher=lambda _: True
    ).refresh_from_file(source, timeout_seconds=0)

    assert not result.success and result.category == "timeout"


def _legacy_pot_bundle(tmp_path: Path) -> Path:
    root = tmp_path / "tools" / "pot-provider"
    executable = root / "bgutil-pot-provider.exe"
    extractor = (
        root
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    extractor.mkdir(parents=True)
    executable.touch()
    for name in (
        "getpot_bgutil.py",
        "getpot_bgutil_http.py",
        "getpot_bgutil_cli.py",
    ):
        (extractor / name).touch()
    return executable


def test_pot_provider_start_failure_and_stop_cleanup(tmp_path: Path, monkeypatch):
    _legacy_pot_bundle(tmp_path)
    monkeypatch.setattr(PotProviderManager, "_shutdown", staticmethod(lambda _url: None))

    class Process:
        def __init__(self):
            self.terminated = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    created: list[Process] = []

    def factory(*args, **kwargs):
        process = Process()
        created.append(process)
        return process

    settings = OnlineVideoSettings(pot_provider_enabled=True, pot_provider_timeout_seconds=0.01)
    manager = PotProviderManager(settings, tmp_path, process_factory=factory, health_check=lambda _: False)
    status = manager.start_if_enabled()
    assert not status.running and status.degraded_reason
    assert created[0].terminated

    ready = PotProviderManager(settings, tmp_path, process_factory=factory, health_check=lambda _: True)
    assert ready.start_if_enabled().running
    ready.stop()
    assert created[-1].terminated


class _LingeringProcess:
    def __init__(self):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


def test_pot_manager_release_keeps_provider_alive_for_other_leaseholders(tmp_path: Path):
    _legacy_pot_bundle(tmp_path)
    created: list[_LingeringProcess] = []

    def factory(*args, **kwargs):
        process = _LingeringProcess()
        created.append(process)
        return process

    settings = OnlineVideoSettings(pot_provider_enabled=True, pot_provider_timeout_seconds=1)
    manager = PotProviderManager(settings, tmp_path, process_factory=factory, health_check=lambda _: True)

    manager.start_if_enabled()
    manager.start_if_enabled()

    manager.release(stop_when_idle=True)
    assert not created[0].terminated, "one remaining lease must keep the shared provider running"

    manager.release(stop_when_idle=True)
    assert created[0].terminated


@pytest.mark.serial
def test_concurrent_start_if_enabled_spawns_one_process(tmp_path: Path):
    _legacy_pot_bundle(tmp_path)
    created: list[_LingeringProcess] = []
    factory_lock = threading.Lock()

    def factory(*args, **kwargs):
        with factory_lock:
            process = _LingeringProcess()
            created.append(process)
        return process

    settings = OnlineVideoSettings(pot_provider_enabled=True, pot_provider_timeout_seconds=1)
    manager = PotProviderManager(settings, tmp_path, process_factory=factory, health_check=lambda _: True)
    results: list[PotProviderStatus] = []
    results_lock = threading.Lock()

    def worker():
        status = manager.start_if_enabled()
        with results_lock:
            results.append(status)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert len(created) == 1
    assert len(results) == 5
    assert all(status.running for status in results)


class _NoopValidator:
    def __init__(self):
        self.calls: list[tuple[Path, float | None]] = []

    def validate(self, path, *, expected_duration=None):
        self.calls.append((Path(path), expected_duration))


class _RejectingValidator:
    """Refuse every artifact, the way a truncated or audio-less download would."""

    def __init__(self):
        self.calls: list[Path] = []

    def validate(self, path, *, expected_duration=None):
        self.calls.append(Path(path))
        raise ValidationError("Downloaded media has no audio stream.")


class _Auth:
    def __init__(self, cookie_path: Path | None = None):
        self.cookie_path = cookie_path

    def resolve_cookie(self, *, use_cookies=True):
        return CookieCredential(self.cookie_path if use_cookies else None, "test", None)


class _Pot:
    def __init__(self):
        self.stopped = False
        self.released = False
        self.starts = 0

    def start_if_enabled(self):
        self.starts += 1
        return PotProviderStatus(False, False)

    def stop(self):
        self.stopped = True

    def release(self, *, stop_when_idle: bool = False) -> None:
        self.released = True


class _StreamingRunner(YtDlpRunner):
    """Simulate yt-dlp writing into the sandbox given by --paths, not the final target_dir."""

    def __init__(
        self,
        settings,
        final_name: str,
        *,
        failure: str = "",
        cancel: bool = False,
        cancel_after_exit: bool = False,
        write_output_before_failure: bool = False,
        output_bytes: bytes = b"media",
        sidecars: tuple[str, ...] = (),
        sidecar_contents: dict[str, str | bytes] | None = None,
    ):
        # Keep component resolution inside the synthetic tmp root (settings come from _tools()).
        super().__init__(settings, app_root=Path(settings.yt_dlp_path).parent)
        self.final_name = final_name
        self.failure = failure
        self.cancel = cancel
        self.cancel_after_exit = cancel_after_exit
        self.write_output_before_failure = write_output_before_failure
        self.output_bytes = output_bytes
        self.sidecars = sidecars
        self.sidecar_contents = sidecar_contents or {}
        self.commands: list[list[str]] = []
        self.sandbox_dir: Path | None = None

    def run_stream(self, command, *, on_line, cancel_event=None, pause_event=None):
        self.commands.append(list(command))
        temporary_path = Path(command[command.index("--paths") + 1].split(":", 1)[1])
        self.sandbox_dir = temporary_path
        if self.cancel:
            (temporary_path / "leftover.part").write_bytes(b"part")
            raise CancelledError()
        on_line("__SUBFORGE_PROGRESS__|50.0%|50|100|100|10|5|result.part")
        (temporary_path / "leftover.part").write_bytes(b"part")
        if self.failure and not self.write_output_before_failure:
            return ProcessOutput(tuple(command), 1, self.failure, "")
        final_path = temporary_path / self.final_name
        final_path.write_bytes(self.output_bytes)
        for name in self.sidecars:
            sidecar_path = temporary_path / name
            content = self.sidecar_contents.get(name)
            if content is None and sidecar_path.suffix.lower() == ".srt":
                content = "1\n00:00:01,000 --> 00:00:02,000\nsubtitle\n"
            if isinstance(content, str):
                sidecar_path.write_text(content, encoding="utf-8")
            elif isinstance(content, bytes):
                sidecar_path.write_bytes(content)
            else:
                sidecar_path.write_bytes(b"sidecar")
        on_line(f"__SUBFORGE_FINAL__|{final_path}")
        if self.cancel_after_exit and cancel_event is not None:
            # yt-dlp has already exited; the user clicks 取消 while validation
            # and the commit are still ahead of us.
            cancel_event.set()
        return ProcessOutput(tuple(command), 1 if self.failure else 0, self.failure, "")


def test_download_service_reports_progress_cleans_parts_and_keeps_audio_original(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = _StreamingRunner(settings, "result.m4a")
    validator = _NoopValidator()
    progress = []
    service = DownloadService(runner, _Auth(), validator, _Pot())

    result = service.download(
        _media(audio_only=True),
        DownloadSelection(None, "audio", "m4a", True),
        tmp_path,
        "result",
        on_progress=progress.append,
    )

    landed = tmp_path / "result.m4a"
    assert result.success and result.output_path == str(landed)
    assert landed.is_file()
    assert progress[0].percent == 50.0 and progress[0].speed_bytes_per_second == 10
    assert "-x" not in runner.commands[0] and "--audio-format" not in runner.commands[0]
    assert "--no-playlist" in runner.commands[0]
    assert ["--write-thumbnail", "--convert-thumbnails", "jpg"] == runner.commands[0][
        runner.commands[0].index("--write-thumbnail"):runner.commands[0].index("--write-thumbnail") + 3
    ]
    assert "--embed-metadata" in runner.commands[0]
    assert not (tmp_path / DownloadService.TEMP_DIR_NAME).exists()


def test_video_merge_uses_the_validated_ffmpeg_executable(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = YtDlpRunner(settings, app_root=tmp_path)

    command = runner.build_download_command(
        "https://example.test/watch", DownloadSelection("video", "audio", "mp4"), str(tmp_path / "out.%(ext)s")
    )

    assert command[command.index("--ffmpeg-location") + 1] == settings.ffmpeg_path
    assert command[command.index("--merge-output-format") + 1] == "mp4"


def test_download_service_reports_yt_dlp_postprocess_phase():
    progress = DownloadService._parse_progress("__SUBFORGE_POSTPROCESS__|started|FFmpegMetadata")

    assert progress is not None
    assert progress.phase == "嵌入元数据开始"


def test_download_progress_preserves_estimated_total_and_stream_filename():
    progress = DownloadService._parse_progress(
        "__SUBFORGE_PROGRESS__|50.0%|50|NA|100|10|5|result.f137.mp4.part"
    )

    assert progress is not None
    assert progress.total_bytes == 100
    assert progress.total_bytes_is_estimate is True
    assert progress.filename == "result.f137.mp4.part"


def test_progress_merger_preserves_last_download_progress_during_postprocess():
    merger = _ProgressMerger()

    download = merger.consume(
        "__SUBFORGE_PROGRESS__|75.0%|75|100|100|12.5|4|result.f137.mp4.part"
    )
    assert download is not None
    assert download.phase == "download"
    assert download.percent == 75.0
    assert download.speed_bytes_per_second == 12.5
    assert download.eta_seconds == 4
    assert download.filename == "result.f137.mp4.part"

    postprocess = merger.consume("__SUBFORGE_POSTPROCESS__|finished|FFmpegThumbnailsConvertor")
    assert postprocess is not None
    assert postprocess.phase == "转换封面完成"
    assert postprocess.percent == 75.0
    assert postprocess.speed_bytes_per_second == 12.5
    assert postprocess.eta_seconds == 4
    assert postprocess.downloaded_bytes == 75
    assert postprocess.total_bytes == 100


@pytest.mark.parametrize(
    ("processor", "expected"),
    (
        # What yt-dlp actually reports: pp_key() strips the trailing "PP" and any
        # leading "FFmpeg", so keying the map on "FFmpegThumbnailsConvertor" made
        # every lookup miss and leaked the raw English name into the task list.
        ("ThumbnailsConvertor", "转换封面完成"),
        ("Merger", "合并音视频完成"),
        ("Metadata", "嵌入元数据完成"),
        ("FixupM4a", "修复音频容器完成"),
        ("MoveFilesAfterDownload", "整理文件完成"),
        # The prefixed spellings stay accepted so nothing regresses if yt-dlp ever
        # reports the undecorated class name.
        ("FFmpegThumbnailsConvertor", "转换封面完成"),
        ("FFmpegMergerPP", "合并音视频完成"),
        # Unknown processors still fall back to their own name.
        ("SponsorBlock", "SponsorBlock完成"),
        ("", "后处理完成"),
    ),
)
def test_postprocess_phase_localizes_yt_dlp_pp_key_names(processor, expected):
    merger = _ProgressMerger()

    progress = merger.consume(f"__SUBFORGE_POSTPROCESS__|finished|{processor}")

    assert progress is not None
    assert progress.phase == expected


def test_two_progress_mergers_do_not_share_state():
    merger_a = _ProgressMerger()
    merger_b = _ProgressMerger()

    merger_a.consume("__SUBFORGE_PROGRESS__|10.0%|10|100|100|1|90|a.part")
    merger_b.consume("__SUBFORGE_PROGRESS__|90.0%|90|100|100|9|10|b.part")

    postprocess_a = merger_a.consume("__SUBFORGE_POSTPROCESS__|finished|FFmpegMerger")
    postprocess_b = merger_b.consume("__SUBFORGE_POSTPROCESS__|finished|FFmpegMerger")

    assert postprocess_a.percent == 10.0
    assert postprocess_b.percent == 90.0


def test_download_service_allows_disabling_thumbnail_per_download(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = _StreamingRunner(settings, "result.m4a")
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(
        _media(audio_only=True),
        DownloadSelection(None, "audio", "m4a", True),
        tmp_path,
        "result",
        download_thumbnail=False,
    )

    assert result.success
    assert "--write-thumbnail" not in runner.commands[0]
    assert "--convert-thumbnails" not in runner.commands[0]


def test_download_service_accepts_a_valid_artifact_after_ytdlp_nonzero_exit(tmp_path: Path):
    runner = _StreamingRunner(
        _tools(tmp_path),
        "result.mp4",
        failure="ERROR: unable to delete .part-Frag",
        write_output_before_failure=True,
        output_bytes=b"x" * (DownloadService._MIN_VALID_MEDIA_BYTES + 1),
    )
    validator = _NoopValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())

    result = service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    landed = tmp_path / "result.mp4"
    assert result.success and result.output_path == str(landed)
    assert result.error_summary == "ERROR: unable to delete .part-Frag"
    # Validation ran on the sandboxed artifact, before it was committed.
    assert validator.calls == [(runner.sandbox_dir / "result.mp4", 100)]


def test_download_service_keeps_format_unavailable_as_a_failure(tmp_path: Path):
    runner = _StreamingRunner(
        _tools(tmp_path),
        "result.mp4",
        failure="ERROR: [youtube] id: Requested format is not available",
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(FormatUnavailableError):
        service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")


def test_download_service_revalidates_format_and_supports_cookie_free_retry(tmp_path: Path):
    settings = _tools(tmp_path)
    cookie = tmp_path / "cookies.txt"
    cookie.write_text(_netscape_cookie(), encoding="utf-8")
    runner = _StreamingRunner(settings, "result.mp4", failure="ERROR: Login required")
    service = DownloadService(runner, _Auth(cookie), _NoopValidator(), _Pot())
    selection = DownloadSelection("video", "audio", "mp4")

    with pytest.raises(CookieOrLoginRequiredError) as error:
        service.download(_media(), selection, tmp_path, "result")
    assert error.value.can_retry_without_cookies
    first_command = runner.commands[-1]
    runner.failure = ""
    service.download(_media(), selection, tmp_path, "result", use_cookies=False)
    retry_command = runner.commands[-1]
    assert first_command[-1] == retry_command[-1] == "https://example.test/watch"
    assert first_command[first_command.index("-f") + 1] == retry_command[retry_command.index("-f") + 1] == "video+audio"
    assert "--cookies" in first_command and "--cookies" not in retry_command

    with pytest.raises(ValidationFailedError):
        service.download(_media(), DownloadSelection("missing", "audio", "mp4"), tmp_path, "bad")


def test_download_service_releases_provider_lease_when_cancelled(tmp_path: Path):
    """Cancelling one task must not force-stop a provider shared by other concurrent tasks."""
    runner = _StreamingRunner(_tools(tmp_path), "never.mp4", cancel=True)
    pot = _Pot()
    service = DownloadService(runner, _Auth(), _NoopValidator(), pot)

    with pytest.raises(CancelledError):
        service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "cancel")

    assert pot.released
    assert not pot.stopped


def test_task_key_is_stable_and_changes_with_any_component():
    url = "https://example.test/watch"
    selection = DownloadSelection("video", "audio", "mp4")
    key = DownloadService.task_key(url, selection, "result")

    assert DownloadService.task_key(url, selection, "result") == key
    assert DownloadService.task_key(url + "x", selection, "result") != key
    assert DownloadService.task_key(url, DownloadSelection("other", "audio", "mp4"), "result") != key
    assert DownloadService.task_key(url, DownloadSelection("video", "audio", "webm"), "result") != key
    assert DownloadService.task_key(url, DownloadSelection(None, "audio", "m4a", True), "result") != key
    assert DownloadService.task_key(url, selection, "different") != key


def test_build_download_command_keeps_output_template_bare_and_wires_both_paths(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = YtDlpRunner(settings, app_root=tmp_path)
    temp_dir = tmp_path / DownloadService.TEMP_DIR_NAME / "task_abc"

    command = runner.build_download_command(
        "https://example.test/watch",
        DownloadSelection("video", "audio", "mp4"),
        "result.%(ext)s",
        temporary_dir=temp_dir,
    )

    output_template = command[command.index("-o") + 1]
    assert "/" not in output_template and "\\" not in output_template
    paths_values = [command[i + 1] for i, value in enumerate(command) if value == "--paths"]
    assert f"home:{temp_dir}" in paths_values
    assert f"temp:{temp_dir}" in paths_values


def test_download_command_forces_progress_because_print_implies_quiet(tmp_path: Path):
    """``--print`` implies ``--quiet``, and yt-dlp derives ``noprogress`` from ``quiet``.

    Without an explicit ``--progress`` the ``download:`` progress template is silently
    never emitted, so only postprocess phases reach the UI and a running task looks
    frozen. Guard the pairing rather than the flag alone.
    """
    settings = _tools(tmp_path)
    runner = YtDlpRunner(settings, app_root=tmp_path)

    command = runner.build_download_command(
        "https://example.test/watch",
        DownloadSelection("video", "audio", "mp4"),
        "result.%(ext)s",
    )

    assert any(value.startswith("--print") or value == "-O" for value in command)
    assert "--progress" in command
    assert "--quiet" not in command and "-q" not in command


def test_commit_artifacts_moves_completed_files_and_skips_part_leftovers(tmp_path: Path):
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / "task_x"
    task_dir.mkdir(parents=True)
    (task_dir / "result.mp4").write_bytes(b"media")
    (task_dir / "result.jpg").write_bytes(b"thumb")
    (task_dir / "result.f303.part").write_bytes(b"part")
    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())

    landed, _plan = service._commit_artifacts(task_dir, tmp_path, task_dir / "result.mp4")

    assert landed == tmp_path / "result.mp4"
    assert (tmp_path / "result.mp4").is_file()
    assert (tmp_path / "result.jpg").is_file()
    assert not (tmp_path / "result.f303.part").exists()
    assert not task_dir.exists()


def test_commit_classifies_disk_full_and_logs_redacted_stage_detail(
    caplog, monkeypatch, tmp_path: Path
):
    settings = replace(_tools(tmp_path), po_token="PO_TOKEN_SECRET")
    service = DownloadService(YtDlpRunner(settings, app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    original = OSError(errno.ENOSPC, "disk full po_token=PO_TOKEN_SECRET")

    def fail_commit(*_args, **_kwargs):
        raise original

    monkeypatch.setattr(service, "_commit_artifacts", fail_commit)
    with caplog.at_level(logging.WARNING, logger="media_source.download_service"):
        with pytest.raises(DiskFullError) as error:
            service._commit(task_dir, tmp_path, task_dir / "result.mp4")

    assert error.value.detail == f"commit downloaded files: {original}"
    assert "download file operation failed (commit downloaded files)" in caplog.text
    assert "po_token=[redacted]" in caplog.text
    assert "PO_TOKEN_SECRET" not in caplog.text


def test_output_directory_mkdir_permission_error_is_classified_and_logged_redacted(
    caplog, monkeypatch, tmp_path: Path
):
    settings = replace(_tools(tmp_path), po_token="PO_TOKEN_SECRET")
    service = DownloadService(YtDlpRunner(settings, app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    output_dir = tmp_path / "blocked-output"
    original = OSError(errno.EACCES, "Permission denied po_token=PO_TOKEN_SECRET")
    real_mkdir = Path.mkdir

    def fail_output_mkdir(path, *args, **kwargs):
        if Path(path) == output_dir:
            raise original
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_output_mkdir)
    with caplog.at_level(logging.WARNING, logger="media_source.download_service"):
        with pytest.raises(PermissionDeniedError) as error:
            service.download(
                _media(),
                DownloadSelection("video", "audio", "mp4"),
                output_dir,
                "result",
            )

    assert error.value.detail == f"create output directory: {original}"
    assert "download file operation failed (create output directory)" in caplog.text
    assert "po_token=[redacted]" in caplog.text
    assert "PO_TOKEN_SECRET" not in caplog.text


def test_cookie_copyfile_disk_error_keeps_original_detail_and_cleans_snapshot(
    caplog, monkeypatch, tmp_path: Path
):
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_text("private cookie material", encoding="utf-8")
    settings = replace(
        _tools(tmp_path),
        auth_file_path=str(cookie_path),
        po_token="PO_TOKEN_SECRET",
    )
    service = DownloadService(
        YtDlpRunner(settings, app_root=tmp_path), _Auth(cookie_path), _NoopValidator(), _Pot()
    )
    session_temp = tmp_path / "session-temp"
    monkeypatch.setattr(download_service_module, "SESSION_TEMP_DIR", session_temp)
    original = OSError(errno.ENOSPC, "disk full po_token=PO_TOKEN_SECRET")

    def fail_copyfile(*_args, **_kwargs):
        raise original

    monkeypatch.setattr(download_service_module.shutil, "copyfile", fail_copyfile)
    with caplog.at_level(logging.WARNING, logger="media_source.download_service"):
        with pytest.raises(DiskFullError) as error:
            service.download(
                _media(),
                DownloadSelection("video", "audio", "mp4"),
                tmp_path / "output",
                "result",
            )

    assert error.value.detail == f"copy cookie snapshot: {original}"
    assert "download file operation failed (copy cookie snapshot)" in caplog.text
    assert "po_token=[redacted]" in caplog.text
    assert "PO_TOKEN_SECRET" not in caplog.text
    assert list(session_temp.iterdir()) == []


def test_download_failure_preserves_task_dir_and_success_removes_it(tmp_path: Path):
    settings = _tools(tmp_path)
    selection = DownloadSelection("video", "audio", "mp4")
    key = DownloadService.task_key("https://example.test/watch", selection, "result")
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / f"task_{key}"

    failing_runner = _StreamingRunner(settings, "result.mp4", failure="ERROR: connection reset by peer")
    service = DownloadService(failing_runner, _Auth(), _NoopValidator(), _Pot())
    with pytest.raises(NetworkError):
        service.download(_media(), selection, tmp_path, "result")

    assert task_dir.is_dir()
    assert (task_dir / "leftover.part").is_file()

    resuming_runner = _StreamingRunner(settings, "result.mp4")
    service = DownloadService(resuming_runner, _Auth(), _NoopValidator(), _Pot())
    result = service.download(_media(), selection, tmp_path, "result")

    assert result.success
    assert not task_dir.exists()


def test_cancel_discards_task_dir_unless_partials_preserved(tmp_path: Path):
    settings = _tools(tmp_path)
    selection = DownloadSelection("video", "audio", "mp4")
    key = DownloadService.task_key("https://example.test/watch", selection, "result")
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / f"task_{key}"
    runner = _StreamingRunner(settings, "result.mp4", cancel=True)
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(CancelledError):
        service.download(_media(), selection, tmp_path, "result")
    assert not task_dir.exists()

    preserve = Event()
    preserve.set()
    with pytest.raises(CancelledError):
        service.download(_media(), selection, tmp_path, "result", preserve_partials=preserve)
    assert task_dir.is_dir()
    assert (task_dir / "leftover.part").is_file()


@pytest.mark.serial
def test_run_stream_pause_event_gates_line_delivery(tmp_path: Path):
    runner = YtDlpRunner(_tools(tmp_path), app_root=tmp_path)
    pause_event = Event()
    delivered: list[str] = []
    started = tmp_path / "pause-process-started"
    script = (
        "import pathlib\n"
        f"pathlib.Path({str(started)!r}).write_text('ready')\n"
        "for i in range(3):\n    print(f'line-{i}', flush=True)\n"
    )
    command = [sys.executable, "-c", script]
    result_box: dict = {}

    def worker() -> None:
        result_box["output"] = runner.run_stream(command, on_line=delivered.append, pause_event=pause_event)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert started.exists()
    assert delivered == []

    pause_event.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert delivered == ["line-0", "line-1", "line-2"]
    assert result_box["output"].returncode == 0


@pytest.mark.serial
def test_run_stream_cancel_event_terminates_process_while_paused(
    tmp_path: Path, monkeypatch
):
    runner = YtDlpRunner(_tools(tmp_path), app_root=tmp_path)
    cancel_event = Event()
    reader_paused = Event()
    setup_finished = Event()
    spawned: list[subprocess.Popen] = []
    delivered: list[str] = []

    class ObservedPauseEvent(Event):
        def __init__(self):
            super().__init__()
            self.reader_thread: threading.Thread | None = None

        def wait(self, timeout=None):
            self.reader_thread = threading.current_thread()
            reader_paused.set()
            return super().wait(timeout)

    pause_event = ObservedPauseEvent()
    script = (
        "import time\n"
        "i = 0\n"
        "while True:\n"
        "    print(f'line-{i}', flush=True)\n"
        "    i += 1\n"
        "    time.sleep(0.05)\n"
    )
    command = [sys.executable, "-c", script]
    error_box: dict = {}
    real_popen = subprocess.Popen

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        if args and args[0] == command:
            spawned.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", capture_popen)

    def worker() -> None:
        try:
            runner.run_stream(
                command,
                on_line=delivered.append,
                cancel_event=cancel_event,
                pause_event=pause_event,
            )
        except BaseException as error:
            error_box["error"] = error
        finally:
            setup_finished.set()
            reader_paused.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        # Wait until the stdout reader has reached its actual pause gate.
        reader_paused.wait()
        assert not setup_finished.is_set()
        assert len(spawned) == 1
        process = spawned[0]
        assert process.poll() is None
        assert not pause_event.is_set()
        assert delivered == []

        cancel_event.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert isinstance(error_box.get("error"), CancelledError)
        reader_thread = pause_event.reader_thread
        assert reader_thread is not None
        reader_thread.join(timeout=5)
        assert not reader_thread.is_alive()
        assert process.poll() is not None
        assert delivered == []
    finally:
        cancel_event.set()
        thread.join(timeout=5)
        for process in spawned:
            if process.poll() is None:
                runner._terminate_process_tree(process)
        reader_thread = pause_event.reader_thread
        if reader_thread is not None:
            reader_thread.join(timeout=5)
        pause_event.set()
        thread.join(timeout=5)


def test_probe_resumable_bytes_reports_existing_part_size_and_zero_when_absent(tmp_path: Path):
    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    media = _media()
    selection = DownloadSelection("video", "audio", "mp4")

    assert service.probe_resumable_bytes(tmp_path, media, selection, "result") == 0

    key = DownloadService.task_key(media.source_url, selection, "result")
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / f"task_{key}"
    task_dir.mkdir(parents=True)
    (task_dir / "result.f303.part").write_bytes(b"x" * 100)
    (task_dir / "result.f251.part").write_bytes(b"x" * 50)

    assert service.probe_resumable_bytes(tmp_path, media, selection, "result") == 150


def test_sweep_skips_every_live_task_key(tmp_path: Path):
    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    temp_root = tmp_path / DownloadService.TEMP_DIR_NAME
    live_dir = temp_root / "task_live"
    stale_dir = temp_root / "task_stale"
    live_dir.mkdir(parents=True)
    stale_dir.mkdir(parents=True)
    old_time = time.time() - service._ORPHAN_MAX_AGE_SECONDS - 3600
    os.utime(live_dir, (old_time, old_time))
    os.utime(stale_dir, (old_time, old_time))

    service._sweep_orphan_task_dirs(temp_root, frozenset({"live"}))

    assert live_dir.is_dir(), "a resumed task's sandbox must survive even with an old mtime"
    assert not stale_dir.exists()


def test_sweep_reads_live_keys_at_delete_time_not_from_a_stale_snapshot(tmp_path: Path, monkeypatch):
    """并发启动：B 在 A 取到保护集之后才登记，A 不得删掉 B 正在续传的旧沙箱。"""

    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    temp_root = tmp_path / DownloadService.TEMP_DIR_NAME
    sibling_dir = temp_root / "task_deadbeefdeadbeef"
    stale_dir = temp_root / "task_stale"
    sibling_dir.mkdir(parents=True)
    stale_dir.mkdir(parents=True)
    (sibling_dir / "v.mp4.part").write_bytes(b"resumable")
    old_time = time.time() - service._ORPHAN_MAX_AGE_SECONDS - 3600
    for path in (sibling_dir, sibling_dir / "v.mp4.part", stale_dir):
        os.utime(path, (old_time, old_time))

    real_newest_mtime = download_service_module.newest_mtime

    def register_sibling_mid_sweep(path: Path) -> float:
        # 交错点：A 已经开始扫描，B 此刻才把自己登记进 _active_keys。
        with service._active_lock:
            service._active_keys.add("deadbeefdeadbeef")
        return real_newest_mtime(path)

    monkeypatch.setattr(download_service_module, "newest_mtime", register_sibling_mid_sweep)
    service._sweep_orphan_task_dirs(temp_root)

    assert (sibling_dir / "v.mp4.part").is_file(), (
        "另一个任务正在续传的沙箱被扫掉了，断点会静默地从 0 重来"
    )
    assert not stale_dir.exists(), "真正的孤儿沙箱仍必须被回收"


def test_sweep_still_reclaims_orphans_when_nothing_is_active(tmp_path: Path):
    """正向对照：没有在途任务时，超龄沙箱照常回收。"""

    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    temp_root = tmp_path / DownloadService.TEMP_DIR_NAME
    orphan = temp_root / "task_orphan"
    fresh = temp_root / "task_fresh"
    orphan.mkdir(parents=True)
    fresh.mkdir(parents=True)
    old_time = time.time() - service._ORPHAN_MAX_AGE_SECONDS - 3600
    os.utime(orphan, (old_time, old_time))

    service._sweep_orphan_task_dirs(temp_root)

    assert not orphan.exists()
    assert fresh.is_dir()


def test_download_start_preserves_orphan_task_sandboxes(tmp_path: Path):
    temp_root = tmp_path / DownloadService.TEMP_DIR_NAME
    orphan = temp_root / "task_orphan"
    orphan.mkdir(parents=True)
    partial = orphan / "result.mp4.part"
    partial.write_bytes(b"resumable data")
    old_time = time.time() - DownloadService._ORPHAN_MAX_AGE_SECONDS - 3600
    os.utime(orphan, (old_time, old_time))
    os.utime(partial, (old_time, old_time))

    settings = _tools(tmp_path)
    service = DownloadService(
        _StreamingRunner(settings, "result.mp4"),
        _Auth(),
        _NoopValidator(),
        _Pot(),
    )
    service.download(
        _media(),
        DownloadSelection("video", "audio", "mp4"),
        tmp_path,
        "result",
    )

    assert partial.is_file(), "download startup must not remove an existing resumable sandbox"


@pytest.mark.serial
def test_simultaneous_landing_of_same_filename_does_not_clobber(tmp_path: Path):
    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    task_dir_a = tmp_path / DownloadService.TEMP_DIR_NAME / "task_a"
    task_dir_b = tmp_path / DownloadService.TEMP_DIR_NAME / "task_b"
    task_dir_a.mkdir(parents=True)
    task_dir_b.mkdir(parents=True)
    (task_dir_a / "result.mp4").write_bytes(b"first")
    (task_dir_b / "result.mp4").write_bytes(b"second")
    results: dict[str, Path | None] = {}

    def land(name: str, task_dir: Path, reported: Path) -> None:
        results[name] = service._commit_artifacts(task_dir, tmp_path, reported)[0]

    thread_a = threading.Thread(target=land, args=("a", task_dir_a, task_dir_a / "result.mp4"))
    thread_b = threading.Thread(target=land, args=("b", task_dir_b, task_dir_b / "result.mp4"))
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=5)
    thread_b.join(timeout=5)

    landed_paths = {results["a"], results["b"]}
    assert landed_paths == {tmp_path / "result.mp4", tmp_path / "result (2).mp4"}
    first_content = (tmp_path / "result.mp4").read_bytes()
    second_content = (tmp_path / "result (2).mp4").read_bytes()
    assert {first_content, second_content} == {b"first", b"second"}


def test_existing_target_media_is_never_overwritten_by_a_new_download(tmp_path: Path):
    """A sequential re-download (or a restart) must not silently destroy the old file."""
    runner = _StreamingRunner(_tools(tmp_path), "result.mp4")
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    existing = tmp_path / "result.mp4"
    existing.write_bytes(b"previous-session-download")

    result = service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    assert existing.read_bytes() == b"previous-session-download"
    assert result.output_path == str(tmp_path / "result (2).mp4")
    assert (tmp_path / "result (2).mp4").read_bytes() == b"media"


def test_main_media_and_sidecars_commit_under_one_shared_unique_stem(tmp_path: Path):
    runner = _StreamingRunner(
        _tools(tmp_path), "result.mp4", sidecars=("result.jpg", "result.description")
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    (tmp_path / "result.mp4").write_bytes(b"previous-media")
    (tmp_path / "result.jpg").write_bytes(b"previous-thumb")

    result = service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    assert result.output_path == str(tmp_path / "result (2).mp4")
    assert (tmp_path / "result (2).jpg").read_bytes() == b"sidecar"
    assert (tmp_path / "result (2).description").read_bytes() == b"sidecar"
    assert (tmp_path / "result.mp4").read_bytes() == b"previous-media"
    assert (tmp_path / "result.jpg").read_bytes() == b"previous-thumb"


def test_validation_runs_in_the_sandbox_and_failure_leaves_the_output_dir_untouched(tmp_path: Path):
    selection = DownloadSelection("video", "audio", "mp4")
    key = DownloadService.task_key("https://example.test/watch", selection, "result")
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / f"task_{key}"
    runner = _StreamingRunner(_tools(tmp_path), "result.mp4", sidecars=("result.jpg",))
    validator = _RejectingValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())
    existing = tmp_path / "result.mp4"
    existing.write_bytes(b"previous-session-download")

    with pytest.raises(ValidationError):
        service.download(_media(), selection, tmp_path, "result")

    assert validator.calls == [task_dir / "result.mp4"]
    assert existing.read_bytes() == b"previous-session-download"
    assert not (tmp_path / "result (2).mp4").exists()
    assert not (tmp_path / "result.jpg").exists()
    assert task_dir.is_dir(), "a rejected artifact must keep its resumable sandbox"


def test_salvaged_nonzero_exit_artifact_is_validated_before_it_is_committed(tmp_path: Path):
    selection = DownloadSelection("video", "audio", "mp4")
    key = DownloadService.task_key("https://example.test/watch", selection, "result")
    task_dir = tmp_path / DownloadService.TEMP_DIR_NAME / f"task_{key}"
    runner = _StreamingRunner(
        _tools(tmp_path),
        "result.mp4",
        failure="ERROR: unable to delete .part-Frag",
        write_output_before_failure=True,
        output_bytes=b"x" * (DownloadService._MIN_VALID_MEDIA_BYTES + 1),
    )
    validator = _RejectingValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())
    existing = tmp_path / "result.mp4"
    existing.write_bytes(b"previous-session-download")

    with pytest.raises(DownloadFailedError):
        service.download(_media(), selection, tmp_path, "result")

    assert validator.calls == [task_dir / "result.mp4"]
    assert existing.read_bytes() == b"previous-session-download"
    assert not (tmp_path / "result (2).mp4").exists()


def test_cancel_after_ytdlp_exit_blocks_the_commit(tmp_path: Path):
    selection = DownloadSelection("video", "audio", "mp4")
    runner = _StreamingRunner(_tools(tmp_path), "result.mp4", cancel_after_exit=True)
    validator = _NoopValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())
    cancel_event = Event()

    with pytest.raises(CancelledError):
        service.download(_media(), selection, tmp_path, "result", cancel_event=cancel_event)

    assert not (tmp_path / "result.mp4").exists()
    assert not list(tmp_path.glob("result*.mp4"))


def test_cancel_before_validation_never_touches_an_existing_target(tmp_path: Path):
    selection = DownloadSelection("video", "audio", "mp4")
    runner = _StreamingRunner(_tools(tmp_path), "result.mp4", cancel_after_exit=True)
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    existing = tmp_path / "result.mp4"
    existing.write_bytes(b"previous-session-download")

    with pytest.raises(CancelledError):
        service.download(_media(), selection, tmp_path, "result", cancel_event=Event())

    assert existing.read_bytes() == b"previous-session-download"


def test_audio_only_selection_container_matches_the_committed_extension(tmp_path: Path):
    """A single stream is never remuxed, so the reported container must be its own."""
    audio = MediaFormat("audio", "https://cdn.test/audio", "webm", acodec="opus", abr=160)
    media = MediaInfo("https://example.test/watch", "video", "A title", 100, (audio,))
    container = FormatSelector.choose_container(None, audio, audio_only=True)
    selection = DownloadSelection(None, "audio", container, True)
    runner = _StreamingRunner(_tools(tmp_path), f"result.{container}")
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(media, selection, tmp_path, "result")

    assert container == "webm"
    assert Path(result.output_path).suffix.lstrip(".") == selection.container


def test_muxed_selection_container_matches_the_committed_extension(tmp_path: Path):
    muxed = MediaFormat(
        "muxed", "https://cdn.test/muxed", "webm", vcodec="vp9", acodec="opus", height=720
    )
    media = MediaInfo("https://example.test/watch", "video", "A title", 100, (muxed,))
    container = FormatSelector.choose_container(muxed, None, audio_only=False)
    selection = DownloadSelection("muxed", None, container)
    runner = _StreamingRunner(_tools(tmp_path), f"result.{container}")
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(media, selection, tmp_path, "result")

    assert container == "webm"
    assert Path(result.output_path).suffix.lstrip(".") == selection.container


def test_download_inherits_the_parsers_degraded_execution_profile(tmp_path: Path):
    cookie = tmp_path / "cookies.txt"
    cookie.write_text(_netscape_cookie(), encoding="utf-8")
    media = replace(
        _media(),
        execution_profile=ExecutionProfile(
            used_cookies=False,
            used_pot_provider=False,
            degradation_reason="Cookie 会话被拒绝，已改用无 Cookie 解析。",
        ),
    )
    runner = _StreamingRunner(_tools(tmp_path), "result.mp4")
    pot = _Pot()
    service = DownloadService(runner, _Auth(cookie), _NoopValidator(), pot)

    result = service.download(media, DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    assert "--cookies" not in runner.commands[0]
    assert pot.starts == 0, "a parse that succeeded without the provider must not re-enable it"
    assert result.degradation_reason == "Cookie 会话被拒绝，已改用无 Cookie 解析。"


def test_download_keeps_every_other_setting_when_it_inherits_a_degraded_profile(tmp_path: Path):
    settings = _tools(tmp_path)
    settings = replace(settings, proxy="http://proxy.test:8080")
    media = replace(
        _media(),
        execution_profile=ExecutionProfile(used_cookies=False, used_pot_provider=False),
    )
    runner = _StreamingRunner(settings, "result.mp4")
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    service.download(
        media,
        DownloadSelection("video", "audio", "mp4"),
        tmp_path,
        "result",
        download_thumbnail=True,
    )

    command = runner.commands[0]
    assert command[-1] == "https://example.test/watch"
    assert command[command.index("--proxy") + 1] == "http://proxy.test:8080"
    assert command[command.index("-f") + 1] == "video+audio"
    assert "--write-thumbnail" in command
    assert f"home:{runner.sandbox_dir}" in command


@pytest.mark.serial
def test_resolve_cookie_is_serialized(tmp_path: Path):
    source = tmp_path / "cookies.txt"
    source.write_text(_netscape_cookie(), encoding="utf-8")
    sentinel = CookieSentinel(tmp_path)
    sentinel.install_from_file(source, source="manual")
    service = AuthService(OnlineVideoSettings(auth_source="file", auth_file_path=str(source)), sentinel)
    concurrent = 0
    max_concurrent = 0
    tracking_lock = threading.Lock()
    original_inspect = sentinel.inspect

    def tracked_inspect(*args, **kwargs):
        nonlocal concurrent, max_concurrent
        with tracking_lock:
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
        time.sleep(0.02)
        try:
            return original_inspect(*args, **kwargs)
        finally:
            with tracking_lock:
                concurrent -= 1

    sentinel.inspect = tracked_inspect

    threads = [threading.Thread(target=service.resolve_cookie) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert max_concurrent == 1


def test_cookie_snapshot_is_pid_named_and_permission_tightened(tmp_path: Path, monkeypatch):
    """强杀时 finally 不执行，快照里留着完整可用的明文会话 Cookie：
    目录名必须带属主 PID，文件权限必须跟源文件一样收紧到 0600。"""

    settings = _tools(tmp_path)
    cookie_source = tmp_path / "source" / "cookies.txt"
    cookie_source.parent.mkdir()
    cookie_source.write_text(_netscape_cookie(), encoding="utf-8")
    fake_temp = tmp_path / "fake-temp"
    fake_temp.mkdir()
    monkeypatch.setattr(
        download_service_module.tempfile, "gettempdir", lambda: str(fake_temp)
    )
    runner = _StreamingRunner(settings, "result.mp4")
    service = DownloadService(runner, _Auth(cookie_source), _NoopValidator(), _Pot())
    seen: dict[str, Path] = {}
    real_chmod = os.chmod

    def record_chmod(path, mode):
        seen[str(path)] = mode
        return real_chmod(path, mode)

    monkeypatch.setattr(download_service_module.os, "chmod", record_chmod)

    service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    command = runner.commands[0]
    used_cookie_path = Path(command[command.index("--cookies") + 1])
    assert used_cookie_path.parent.name.startswith(
        f"{DownloadService.COOKIE_SNAPSHOT_PREFIX}{os.getpid()}-"
    )
    assert seen.get(str(used_cookie_path)) == 0o600


def test_sweep_reclaims_cookie_snapshots_of_dead_owners(tmp_path: Path):
    """正向对照的另一半：属主还活着的快照绝不能被别的任务扫掉。"""

    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    prefix = DownloadService.COOKIE_SNAPSHOT_PREFIX
    dead = tmp_path / f"{prefix}4242-abc"
    live = tmp_path / f"{prefix}{os.getpid()}-abc"
    other_live = tmp_path / f"{prefix}4243-abc"
    unrelated = tmp_path / "somebody-elses-dir"
    for path in (dead, live, other_live, unrelated):
        path.mkdir()
        (path / "cookies.txt").write_text("secret", encoding="utf-8")

    removed = service.sweep_cookie_snapshots(
        temp_dir=tmp_path, is_pid_alive=lambda pid: pid != 4242
    )

    assert removed == 1
    assert not dead.exists()
    assert live.is_dir() and other_live.is_dir() and unrelated.is_dir()


def test_sweep_reclaims_legacy_snapshots_without_a_pid_once_they_age_out(tmp_path: Path):
    """旧版本留下的、不带 PID 的快照只能靠年龄兜底回收。"""

    service = DownloadService(YtDlpRunner(_tools(tmp_path), app_root=tmp_path), _Auth(), _NoopValidator(), _Pot())
    prefix = DownloadService.COOKIE_SNAPSHOT_PREFIX
    legacy_old = tmp_path / f"{prefix}ab12cd34"
    legacy_new = tmp_path / f"{prefix}ef56ab78"
    for path in (legacy_old, legacy_new):
        path.mkdir()
        (path / "cookies.txt").write_text("secret", encoding="utf-8")
    when = time.time() - service._COOKIE_SNAPSHOT_MAX_AGE_SECONDS - 3600
    for path in (legacy_old / "cookies.txt", legacy_old):
        os.utime(path, (when, when))

    removed = service.sweep_cookie_snapshots(temp_dir=tmp_path, is_pid_alive=lambda _: False)

    assert removed == 1
    assert not legacy_old.exists()
    assert legacy_new.is_dir()


def test_download_snapshots_the_cookie_file_outside_the_sandbox(tmp_path: Path):
    settings = _tools(tmp_path)
    cookie_source = tmp_path / "source" / "cookies.txt"
    cookie_source.parent.mkdir()
    cookie_source.write_text(_netscape_cookie(), encoding="utf-8")
    runner = _StreamingRunner(settings, "result.mp4")
    service = DownloadService(runner, _Auth(cookie_source), _NoopValidator(), _Pot())

    result = service.download(_media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result")

    assert result.success
    command = runner.commands[0]
    used_cookie_path = Path(command[command.index("--cookies") + 1])
    assert used_cookie_path != cookie_source
    assert not str(used_cookie_path).startswith(str(tmp_path))
    assert not used_cookie_path.exists(), "the snapshot dir must be cleaned up once download() returns"


@pytest.mark.parametrize(
    ("probe_payload", "expected_duration", "message"),
    [
        ({"format": {"duration": "10"}, "streams": []}, None, "no audio"),
        ({"format": {"duration": "200"}, "streams": [{"codec_type": "audio"}]}, 100, "does not match"),
    ],
)
def test_media_validator_rejects_missing_audio_and_duration_mismatch(monkeypatch, tmp_path: Path, probe_payload, expected_duration, message):
    media_file = tmp_path / "media.mp4"
    media_file.write_bytes(b"media")
    runner = YtDlpRunner(_tools(tmp_path), app_root=tmp_path)
    completed = subprocess.CompletedProcess([], 0, json.dumps(probe_payload).encode(), b"")
    monkeypatch.setattr("media_source.media_validator.subprocess.run", lambda *args, **kwargs: completed)

    with pytest.raises(ValidationError, match=message):
        MediaValidator(runner).validate(media_file, expected_duration=expected_duration)


def test_media_validator_rejects_zero_byte_file(tmp_path: Path):
    empty = tmp_path / "empty.m4a"
    empty.touch()

    with pytest.raises(ValidationError, match="missing or empty"):
        MediaValidator(YtDlpRunner(_tools(tmp_path), app_root=tmp_path)).validate(empty)


class _SubtitleRunner(YtDlpRunner):
    """Stand in for ``yt-dlp --skip-download``: only sidecars land in the sandbox."""

    def __init__(
        self,
        settings,
        written: tuple[str, ...],
        *,
        returncode: int = 0,
        contents: dict[str, str | bytes] | None = None,
    ):
        # Keep component resolution inside the synthetic tmp root (settings come from _tools()).
        super().__init__(settings, app_root=Path(settings.yt_dlp_path).parent)
        self.written = written
        self.returncode = returncode
        self.contents = contents or {}
        self.commands: list[list[str]] = []

    def run_stream(self, command, *, on_line, cancel_event=None, pause_event=None):
        self.commands.append(list(command))
        sandbox = Path(command[command.index("--paths") + 1].split(":", 1)[1])
        for name in self.written:
            path = sandbox / name
            content = self.contents.get(
                name, "1\n00:00:01,000 --> 00:00:02,000\nhi\n"
            )
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        return ProcessOutput(tuple(command), self.returncode, "", "")


def _subtitled_media(automatic: bool = False) -> MediaInfo:
    media = _media()
    return MediaInfo(
        media.source_url,
        media.media_id,
        media.title,
        media.duration_seconds,
        media.formats,
        subtitles=(SubtitleTrack("en", "https://cdn.test/en.vtt", "vtt", automatic=automatic),),
    )


def _subtitle_selection(language: str = "en", automatic: bool = False) -> DownloadSelection:
    return DownloadSelection(
        None, None, "srt",
        subtitle_only=True,
        subtitle_languages=(language,),
        subtitle_automatic=automatic,
    )


_ROLLING_SRT = (
    "1\n00:00:00,000 --> 00:00:00,010\n\nold\n\n"
    "2\n00:00:00,010 --> 00:00:00,200\nold\nnew\n\n"
)


def test_subtitle_command_skips_the_download_and_asks_for_srt(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = YtDlpRunner(settings, app_root=tmp_path)

    command = runner.build_download_command(
        "https://example.test/watch",
        _subtitle_selection(),
        "out.%(ext)s",
        temporary_dir=tmp_path,
    )

    assert "--skip-download" in command
    assert "--write-subs" in command and "--write-auto-subs" not in command
    assert command[command.index("--sub-langs") + 1] == "en"
    assert command[command.index("--convert-subs") + 1] == "srt"
    # 没有选任何档位，任何 -f / 合并参数出现在这里都说明走错了分支。
    assert "-f" not in command and "--merge-output-format" not in command
    assert "--write-thumbnail" not in command and "--embed-metadata" not in command


def test_an_automatic_caption_is_requested_with_write_auto_subs(tmp_path: Path):
    """``--write-subs`` 对自动字幕会安静地什么都不写，最后表现为下载失败。"""
    runner = YtDlpRunner(_tools(tmp_path), app_root=tmp_path)

    command = runner.build_download_command(
        "https://example.test/watch",
        _subtitle_selection(automatic=True),
        "out.%(ext)s",
        temporary_dir=tmp_path,
    )

    assert "--write-auto-subs" in command and "--write-subs" not in command


def test_subtitle_download_commits_the_srt_without_validating_it_as_media(tmp_path: Path):
    settings = _tools(tmp_path)
    runner = _SubtitleRunner(settings, ("result.en.srt",))
    validator = _NoopValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())

    result = service.download(
        _subtitled_media(), _subtitle_selection(), tmp_path, "result"
    )

    # 语言标签落在主干里，下游一律按 stem 取名（打包导出拿它当目录名）。
    landed = tmp_path / "result.srt"
    assert result.success and result.output_path == str(landed)
    assert landed.is_file()
    # 字幕不是媒体：拿 ffprobe 的时长校验去量它只会把好文件判死。
    assert validator.calls == []
    assert not (tmp_path / DownloadService.TEMP_DIR_NAME).exists()


def test_youtube_automatic_subtitle_only_is_normalized_before_commit(tmp_path: Path):
    settings = replace(_tools(tmp_path), normalize_online_subtitles=True)
    runner = _SubtitleRunner(
        settings,
        ("result.en.srt",),
        contents={"result.en.srt": _ROLLING_SRT},
    )
    validator = _NoopValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://www.youtube.com/watch?v=video",
    )

    result = service.download(media, _subtitle_selection(automatic=True), tmp_path, "result")

    assert result.success is True
    assert (tmp_path / "result.srt").read_text(encoding="utf-8") == (
        "1\n00:00:00,000 --> 00:00:00,010\nold\n\n"
        "2\n00:00:00,010 --> 00:00:00,200\nnew\n\n"
    )
    assert validator.calls == []


def test_empty_subtitle_only_fails_without_replacing_an_existing_target(tmp_path: Path):
    target = tmp_path / "result.srt"
    target.write_text("keep existing output", encoding="utf-8")
    runner = _SubtitleRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        ("result.en.srt",),
        contents={"result.en.srt": "1\n00:00:01,000 --> 00:00:02,000\n\n"},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(DownloadFailedError):
        service.download(_subtitled_media(), _subtitle_selection(), tmp_path, "result")

    assert target.read_text(encoding="utf-8") == "keep existing output"


def test_nonzero_exit_salvage_commits_only_after_subtitle_normalization(tmp_path: Path):
    runner = _SubtitleRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        ("result.en.srt",),
        returncode=1,
        contents={"result.en.srt": _ROLLING_SRT},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://youtu.be/video",
    )

    result = service.download(media, _subtitle_selection(automatic=True), tmp_path, "result")

    assert result.success is True
    assert (tmp_path / "result.srt").read_text(encoding="utf-8").count("\nold\n") == 1
    assert "\nnew\n" in (tmp_path / "result.srt").read_text(encoding="utf-8")


def test_media_and_automatic_subtitle_commit_under_one_clean_stem(tmp_path: Path):
    selection = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",), subtitle_automatic=True
    )
    runner = _StreamingRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        "result.mp4",
        sidecars=("result.en.srt",),
        sidecar_contents={"result.en.srt": _ROLLING_SRT},
    )
    validator = _NoopValidator()
    service = DownloadService(runner, _Auth(), validator, _Pot())
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://m.youtube.com/watch?v=video",
    )

    result = service.download(media, selection, tmp_path, "result")

    assert result.success is True
    assert result.output_path == str(tmp_path / "result.mp4")
    assert result.subtitle_path == str(tmp_path / "result.srt")
    assert (tmp_path / "result.srt").read_text(encoding="utf-8").endswith("\nnew\n\n")
    assert runner.sandbox_dir is not None
    assert validator.calls == [
        (runner.sandbox_dir / "result.mp4", media.duration_seconds)
    ]


def test_bad_or_undecodable_subtitle_does_not_block_a_valid_video(tmp_path: Path):
    selection = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",), subtitle_automatic=True
    )
    runner = _StreamingRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        "result.mp4",
        sidecars=("result.en.srt",),
        sidecar_contents={"result.en.srt": b"\xffnot utf8"},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://www.youtube.com/watch?v=video",
    )

    result = service.download(media, selection, tmp_path, "result")

    assert result.success is True
    assert result.subtitle_path == ""
    assert (tmp_path / "result.mp4").is_file()
    assert not (tmp_path / "result.srt").exists()


def test_all_requested_languages_are_normalized(tmp_path: Path):
    tracks = (
        SubtitleTrack("en", "https://cdn.test/en.vtt", "vtt", automatic=True),
        SubtitleTrack("fr", "https://cdn.test/fr.vtt", "vtt", automatic=True),
    )
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://youtube-nocookie.com/embed/video",
        subtitles=tracks,
    )
    selection = replace(
        _subtitle_selection(automatic=True), subtitle_languages=("en", "fr")
    )
    runner = _SubtitleRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        ("result.en.srt", "result.fr.srt"),
        contents={"result.en.srt": _ROLLING_SRT, "result.fr.srt": _ROLLING_SRT},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(media, selection, tmp_path, "result")

    assert result.success is True
    assert (tmp_path / "result.srt").read_text(encoding="utf-8").endswith("\nnew\n\n")
    assert (tmp_path / "result.fr.srt").read_text(encoding="utf-8").endswith("\nnew\n\n")


def test_non_youtube_automatic_multiline_srt_keeps_both_rows(tmp_path: Path):
    runner = _SubtitleRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True),
        ("result.en.srt",),
        contents={"result.en.srt": _ROLLING_SRT},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    media = replace(_subtitled_media(automatic=True), source_url="https://notyoutube.com/watch")

    service.download(media, _subtitle_selection(automatic=True), tmp_path, "result")

    landed = (tmp_path / "result.srt").read_text(encoding="utf-8")
    assert "old\nnew" in landed


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        (False, _ROLLING_SRT),
        (
            True,
            "1\n00:00:00,000 --> 00:00:00,010\nold\n\n"
            "2\n00:00:00,010 --> 00:00:00,200\nnew\n\n",
        ),
    ],
)
def test_subtitle_normalization_switch_controls_the_landed_content(
    tmp_path: Path, enabled: bool, expected: str
):
    settings = replace(_tools(tmp_path), normalize_online_subtitles=enabled)
    runner = _SubtitleRunner(
        settings,
        ("result.en.srt",),
        contents={"result.en.srt": _ROLLING_SRT},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://www.youtube.com/watch?v=video",
    )

    result = service.download(media, _subtitle_selection(automatic=True), tmp_path, "result")

    assert result.success is True
    assert (tmp_path / "result.srt").read_text(encoding="utf-8") == expected
    assert runner.contents["result.en.srt"] == _ROLLING_SRT


def test_disabled_normalization_preserves_a_media_attached_subtitle(tmp_path: Path):
    runner = _StreamingRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=False),
        "result.mp4",
        sidecars=("result.en.srt",),
        sidecar_contents={"result.en.srt": _ROLLING_SRT},
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    selection = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",), subtitle_automatic=True
    )
    media = replace(
        _subtitled_media(automatic=True),
        source_url="https://www.youtube.com/watch?v=video",
    )

    result = service.download(media, selection, tmp_path, "result")

    assert result.success is True
    assert (tmp_path / "result.srt").read_text(encoding="utf-8") == _ROLLING_SRT


def test_plain_media_download_does_not_call_subtitle_normalizer(tmp_path: Path):
    runner = _StreamingRunner(
        replace(_tools(tmp_path), normalize_online_subtitles=True), "result.mp4"
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())
    calls: list[Path] = []
    service._normalize_sandbox_subtitles = lambda task_dir, **_kwargs: calls.append(task_dir)

    result = service.download(
        _media(), DownloadSelection("video", "audio", "mp4"), tmp_path, "result"
    )

    assert result.success is True
    assert calls == []


def test_subtitle_download_prefers_srt_over_a_leftover_source_format(tmp_path: Path):
    """转换成功时沙箱里可能同时留着 vtt；交出去的必须是翻译页读得懂的那一份。"""
    runner = _SubtitleRunner(_tools(tmp_path), ("result.en.vtt", "result.en.srt"))
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(
        _subtitled_media(), _subtitle_selection(), tmp_path, "result"
    )

    assert result.output_path == str(tmp_path / "result.srt")


def test_a_subtitle_that_never_became_srt_is_not_handed_over_as_a_result(
    tmp_path: Path,
):
    """转换失败只留下 VTT 时，任务必须失败，而不是交出一份下游读不了的字幕。

    原来这里照样 success，在线视频页于是报「已加入翻译队列」并切页，而翻译页
    拒收非 SRT——队列里其实什么都没有（N-09）。
    """
    runner = _SubtitleRunner(_tools(tmp_path), ("result.en.vtt",))
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(DownloadFailedError) as error:
        service.download(_subtitled_media(), _subtitle_selection(), tmp_path, "result")

    assert "SRT" in str(error.value)
    assert list(tmp_path.glob("*.vtt")) == []


def test_a_media_task_whose_subtitle_never_became_srt_keeps_the_video(tmp_path: Path):
    """视频本身是好的：字幕转换失败只该让 ``subtitle_path`` 空着（N-09）。"""
    selection = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",), subtitle_automatic=False
    )
    runner = _StreamingRunner(
        _tools(tmp_path), "result.mp4", sidecars=("result.en.vtt",)
    )
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    result = service.download(_subtitled_media(), selection, tmp_path, "result")

    assert result.success is True
    assert result.subtitle_path == ""


def test_subtitle_download_reports_a_language_the_site_never_wrote(tmp_path: Path):
    runner = _SubtitleRunner(_tools(tmp_path), ())
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(DownloadFailedError):
        service.download(_subtitled_media(), _subtitle_selection(), tmp_path, "result")


def test_subtitle_download_refuses_a_language_the_parse_never_offered(tmp_path: Path):
    """先于网络往返拒掉：yt-dlp 对不存在的语言会 0 退出且什么都不写。"""
    runner = _SubtitleRunner(_tools(tmp_path), ("result.fr.srt",))
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(ValidationFailedError):
        service.download(
            _subtitled_media(), _subtitle_selection("fr"), tmp_path, "result"
        )
    assert runner.commands == []


def test_an_automatic_track_is_not_accepted_as_the_published_one(tmp_path: Path):
    runner = _SubtitleRunner(_tools(tmp_path), ("result.en.srt",))
    service = DownloadService(runner, _Auth(), _NoopValidator(), _Pot())

    with pytest.raises(ValidationFailedError):
        service.download(
            _subtitled_media(automatic=True), _subtitle_selection(), tmp_path, "result"
        )


def test_a_subtitle_task_gets_its_own_sandbox_key(tmp_path: Path):
    """字幕任务与同名媒体任务共用沙箱会让两边互相踩对方的中间产物。"""
    media_key = DownloadService.task_key(
        "https://example.test/watch", DownloadSelection("video", "audio", "mp4"), "result"
    )
    subtitle_key = DownloadService.task_key(
        "https://example.test/watch", _subtitle_selection(), "result"
    )
    automatic_key = DownloadService.task_key(
        "https://example.test/watch", _subtitle_selection(automatic=True), "result"
    )

    assert len({media_key, subtitle_key, automatic_key}) == 3


def test_a_media_command_can_also_write_the_online_subtitles(tmp_path: Path):
    """「跳过转录」不是「跳过下载」：格式选择照旧，只是多了字幕开关。"""
    runner = YtDlpRunner(_tools(tmp_path), app_root=tmp_path)
    selection = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",), subtitle_automatic=True
    )

    command = runner.build_download_command(
        "https://example.test/watch", selection, "out.%(ext)s"
    )

    assert command[0] == str(tmp_path / "yt-dlp.exe")
    assert command[command.index("--ffmpeg-location") + 1] == str(tmp_path / "ffmpeg.exe")
    assert "--skip-download" not in command
    assert command[command.index("-f") + 1] == "video+audio"
    assert "--write-auto-subs" in command and "--write-subs" not in command
    assert command[command.index("--sub-langs") + 1] == "en"
    assert command[command.index("--convert-subs") + 1] == "srt"


def test_a_media_selection_with_subtitles_gets_its_own_sandbox():
    """字幕不是媒体的一部分，两条任务的 .part 集合不能互相当成对方的续传。"""
    media_only = DownloadSelection("video", "audio", "mp4")
    with_subtitles = DownloadSelection(
        "video", "audio", "mp4", subtitle_languages=("en",)
    )

    assert DownloadService.task_key(
        "https://example.test/watch", media_only, "result"
    ) != DownloadService.task_key(
        "https://example.test/watch", with_subtitles, "result"
    )


def test_reparsing_keeps_the_subtitle_track_of_a_remapped_media_selection():
    """重新解析只换 format_id；漏掉字幕字段会把任务悄悄降级成纯视频下载。"""
    old_formats = (
        MediaFormat("v1", "", "mp4", height=720, vcodec="avc1"),
        MediaFormat("a1", "", "m4a", acodec="mp4a"),
    )
    new_formats = (
        MediaFormat("v9", "", "mp4", height=720, vcodec="avc1"),
        MediaFormat("a9", "", "m4a", acodec="mp4a"),
    )
    selection = DownloadSelection(
        "v1", "a1", "mp4", subtitle_languages=("en",), subtitle_automatic=True
    )

    remapped = FormatSelector.rematch_selection(old_formats, new_formats, selection)

    assert remapped is not None
    assert (remapped.video_format_id, remapped.audio_format_id) == ("v9", "a9")
    assert remapped.subtitle_languages == ("en",)
    assert remapped.subtitle_automatic is True


def test_reparsing_keeps_a_subtitle_selection_untouched():
    """字幕任务不引用 format_id：按画质重匹配只会把可重试的任务判成不可用。"""
    selection = _subtitle_selection()

    rematched = FormatSelector.rematch_selection(
        _media().formats, _media().formats, selection
    )

    assert rematched == selection


# ---------------------------------------------------------------------------
# POT Provider 的就绪判据：ping 通不等于签得出 Token。
# ---------------------------------------------------------------------------


class _StubProvider:
    """A local bgutil-shaped HTTP server whose ``/get_pot`` can be made to fail."""

    def __init__(self, *, mints: bool) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 静音：pytest 的输出不该被访问日志淹没
                pass

            def _reply(self, status: int, document: dict) -> None:
                payload = json.dumps(document).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._reply(200, {"server_uptime": 1, "version": "0.8.1"})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if outer.mints:
                    self._reply(200, {"poToken": "token-value"})
                else:
                    self._reply(500, {"error": "BotGuard challenge failed"})

        self.mints = mints
        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_pot_provider_that_pings_but_cannot_mint_is_not_considered_ready(tmp_path: Path):
    """插件与 yt-dlp 版本不匹配时，provider 照样 ping 得通、签不出 Token。

    只看 ping 的后果是解析「成功」返回，但 YouTube 把要 PO Token 的字幕全丢掉、
    把 DASH 档位降级成预合流 HLS —— 界面上就是空的音频下拉框和空的字幕下拉框。
    """
    provider = _StubProvider(mints=False)
    try:
        manager = PotProviderManager(
            OnlineVideoSettings(pot_provider_enabled=True, pot_provider_timeout_seconds=5),
            tmp_path,
        )
        assert not manager._probe_provider(provider.base_url)
        assert "PO Token" in manager._probe_reason
    finally:
        provider.close()


def test_pot_provider_readiness_is_rechecked_after_a_successful_mint(tmp_path: Path):
    """一次合成 Token 不能永久证明后续真实请求仍能签发。"""
    provider = _StubProvider(mints=True)
    try:
        manager = PotProviderManager(
            OnlineVideoSettings(pot_provider_enabled=True, pot_provider_timeout_seconds=5),
            tmp_path,
        )
        assert manager._probe_provider(provider.base_url)
        assert not manager._probe_reason

        # Provider 可能在运行中失效；下一次就绪检查必须重新签发。
        provider.mints = False
        assert not manager._probe_provider(provider.base_url)
        assert manager._probe_reason
    finally:
        provider.close()
