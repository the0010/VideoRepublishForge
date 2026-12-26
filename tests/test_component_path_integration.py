from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from media_source.auth.pot_manager import PotProviderManager
from media_source.models import OnlineVideoSettings
from media_source.yt_dlp_runner import YtDlpRunner
from subforge_app.components import (
    ComponentResolver,
    ComponentService,
    OfficialSourceProvider,
    OperationPhase,
)
from subforge_app.components.installer import install_component_files
from whisper_transcribe import paths as whisper_paths


def _managed_package(app_root: Path, component_id: str, files: tuple[str, ...]) -> Path:
    resolver = ComponentResolver(app_root=app_root)
    sources = app_root / ".component-test-sources" / resolver._path_id(component_id)
    source_files = []
    for relative_path in files:
        path = sources / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test component")
        source_files.append((path, relative_path))
    return install_component_files(
        component_id,
        "test-version",
        source_files,
        required_files=files,
        packages_dir=resolver.managed_root / "packages",
        active_dir=resolver.managed_root / "active",
    )


def _whisper_bundle_files(*, cuda: bool = False) -> tuple[str, ...]:
    files = (
        "whisper-cli.exe",
        "whisper.dll",
        "ggml.dll",
        "ggml-base.dll",
        "ggml-cpu.dll",
    )
    if not cuda:
        return files
    return files + (
        "ggml-cuda.dll",
        "cudart64_12.dll",
        "cublas64_12.dll",
        "cublasLt64_12.dll",
    )


def test_ytdlp_managed_beats_legacy_and_explicit_beats_managed(tmp_path: Path):
    legacy = tmp_path / "tools" / "yt-dlp.exe"
    legacy.parent.mkdir(parents=True)
    legacy.touch()
    managed = _managed_package(tmp_path, "yt-dlp", ("yt-dlp.exe",))
    explicit = tmp_path / "explicit" / "yt-dlp.exe"
    explicit.parent.mkdir()
    explicit.touch()

    assert (
        YtDlpRunner(OnlineVideoSettings(), tmp_path).locate_tool("yt_dlp")
        == (managed / "yt-dlp.exe").resolve()
    )
    assert (
        YtDlpRunner(
            OnlineVideoSettings(yt_dlp_path=str(explicit)), tmp_path
        ).locate_tool("yt_dlp")
        == explicit
    )


def test_ffmpeg_and_ffprobe_resolve_from_one_managed_bundle(tmp_path: Path):
    legacy_ffmpeg = tmp_path / "tools" / "ffmpeg.exe"
    legacy_ffprobe = tmp_path / "tools" / "ffprobe.exe"
    legacy_ffmpeg.parent.mkdir(parents=True)
    legacy_ffmpeg.touch()
    legacy_ffprobe.touch()
    managed = _managed_package(tmp_path, "ffmpeg", ("ffmpeg.exe", "ffprobe.exe"))
    runner = YtDlpRunner(OnlineVideoSettings(), tmp_path)

    assert runner.locate_tool("ffmpeg") == (managed / "ffmpeg.exe").resolve()
    assert runner.locate_tool("ffprobe") == (managed / "ffprobe.exe").resolve()


def test_explicit_standalone_ffprobe_remains_compatible(tmp_path: Path):
    _managed_package(tmp_path, "ffmpeg", ("ffmpeg.exe", "ffprobe.exe"))
    explicit = tmp_path / "custom-ffprobe.exe"
    explicit.touch()

    runner = YtDlpRunner(
        OnlineVideoSettings(ffprobe_path=str(explicit)), app_root=tmp_path
    )

    assert runner.locate_tool("ffprobe") == explicit


def test_pot_provider_uses_managed_before_legacy(tmp_path: Path):
    legacy = tmp_path / "tools" / "pot-provider" / "bgutil-pot-provider.exe"
    legacy.parent.mkdir(parents=True)
    legacy.touch()
    managed = _managed_package(
        tmp_path,
        "pot-provider",
        (
            "bgutil-pot-provider.exe",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil.py",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_http.py",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
        ),
    )
    commands: list[list[str]] = []

    class Process:
        pid = None

        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            return None

    def process_factory(command, **_kwargs):
        commands.append(command)
        return Process()

    manager = PotProviderManager(
        OnlineVideoSettings(pot_provider_enabled=True),
        tmp_path,
        process_factory=process_factory,
        health_check=lambda _url: True,
    )
    try:
        assert manager.start_if_enabled().running
        assert commands[0][0] == str((managed / "bgutil-pot-provider.exe").resolve())
    finally:
        manager.stop()


def test_ytdlp_prefers_complete_managed_pot_plugin_before_adjacent_and_legacy(
    tmp_path: Path,
):
    yt_dlp = _managed_package(tmp_path, "yt-dlp", ("yt-dlp.exe",))
    managed = _managed_package(
        tmp_path,
        "pot-provider",
        (
            "bgutil-pot-provider.exe",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil.py",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_http.py",
            "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
        ),
    )
    adjacent = yt_dlp / "yt-dlp-plugins" / "bgutil-ytdlp-pot-provider"
    legacy = (
        tmp_path / "tools" / "yt-dlp" / "yt-dlp-plugins" / "bgutil-ytdlp-pot-provider"
    )
    for root in (adjacent, legacy):
        extractor = root / "yt_dlp_plugins" / "extractor"
        extractor.mkdir(parents=True)
        for name in (
            "getpot_bgutil.py",
            "getpot_bgutil_http.py",
            "getpot_bgutil_cli.py",
        ):
            (extractor / name).touch()

    runner = YtDlpRunner(OnlineVideoSettings(), tmp_path)

    assert (
        runner.pot_plugin_dir()
        == (managed / "yt-dlp-plugins" / "bgutil-ytdlp-pot-provider").resolve()
    )


def test_real_shape_pot_provider_installs_and_is_discovered_by_ytdlp_offline(
    tmp_path: Path,
):
    executable = b"test executable payload"
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "yt_dlp_plugins/extractor/getpot_bgutil_http.py", b"http plugin"
        )
        archive.writestr("yt_dlp_plugins/extractor/getpot_bgutil_cli.py", b"cli plugin")
        archive.writestr("yt_dlp_plugins/extractor/getpot_bgutil.py", b"base plugin")
    plugin_zip = output.getvalue()
    executable_url = (
        "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/"
        "download/v0.8.1/bgutil-pot-windows-x86_64.exe"
    )
    plugin_url = (
        "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/"
        "download/v0.8.1/bgutil-ytdlp-pot-provider-rs.zip"
    )
    payloads = {executable_url: executable, plugin_url: plugin_zip}
    release_response = {
        "id": 295926782,
        "tag_name": "v0.8.1",
        "updated_at": "2026-03-12T00:37:59Z",
        "assets": [
            {
                "id": 371935137,
                "name": "bgutil-pot-windows-x86_64.exe",
                "size": len(executable),
                "digest": f"sha256:{hashlib.sha256(executable).hexdigest()}",
                "browser_download_url": executable_url,
            },
            {
                "id": 371931911,
                "name": "bgutil-ytdlp-pot-provider-rs.zip",
                "size": len(plugin_zip),
                "digest": f"sha256:{hashlib.sha256(plugin_zip).hexdigest()}",
                "browser_download_url": plugin_url,
            },
        ],
    }

    class Response:
        status_code = 200
        url = "https://api.github.com/repos/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest"

        @staticmethod
        def json():
            return release_response

    class Session:
        @staticmethod
        def get(_url, **_kwargs):
            return Response()

    def download(
        url,
        destination,
        _expected_sha256,
        *,
        expected_size,
        cancellation_token,
        progress,
    ):
        cancellation_token.raise_if_cancelled()
        data = payloads[url]
        assert len(data) == expected_size
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        progress(len(data), expected_size)
        return destination

    managed_root = tmp_path / "local_data" / "components"
    service = ComponentService(
        OfficialSourceProvider(session=Session()),
        download=download,
        downloads_dir=managed_root / "downloads",
        packages_dir=managed_root / "packages",
        active_dir=managed_root / "active",
        health_check=lambda _package: True,
    )

    completed = service.install(service.check("pot-provider").operation_id)
    _managed_package(tmp_path, "yt-dlp", ("yt-dlp.exe",))
    runner = YtDlpRunner(OnlineVideoSettings(), tmp_path)

    assert completed.phase is OperationPhase.COMPLETE
    assert runner.has_pot_plugin()
    assert (
        runner.pot_plugin_dir()
        == (
            managed_root
            / "packages"
            / "pot-provider"
            / "v0.8.1"
            / "yt-dlp-plugins"
            / "bgutil-ytdlp-pot-provider"
        ).resolve()
    )


def test_whisper_environment_values_keep_priority_over_managed(
    tmp_path: Path, monkeypatch
):
    _managed_package(tmp_path, "whisper-cpu", _whisper_bundle_files())
    _managed_package(tmp_path, "whisper-model:large-v3-turbo", ("large-v3-turbo.bin",))
    _managed_package(tmp_path, "whisper-vad:silero", ("ggml-silero-v6.2.0.bin",))
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.setenv("WHISPER_CLI", "environment-whisper-cli")
    monkeypatch.setenv("WHISPER_MODEL", "environment-model.bin")
    monkeypatch.setenv("WHISPER_VAD_MODEL", "environment-vad.bin")

    explicit_cli = tmp_path / "explicit-whisper-cli.exe"
    explicit_model = tmp_path / "explicit-model.bin"
    explicit_vad = tmp_path / "explicit-vad.bin"
    explicit_cli.touch()
    explicit_model.touch()
    explicit_vad.touch()

    assert whisper_paths.resolve_executable(str(explicit_cli)) == str(
        explicit_cli.resolve()
    )
    assert whisper_paths.resolve_model(str(explicit_model)) == str(explicit_model)
    assert whisper_paths.resolve_vad_model(str(explicit_vad)) == str(explicit_vad)
    assert whisper_paths.resolve_executable() == "environment-whisper-cli"
    assert whisper_paths.resolve_model() == "environment-model.bin"
    assert whisper_paths.resolve_vad_model() == "environment-vad.bin"


def test_whisper_managed_cuda_falls_back_to_managed_cpu(tmp_path: Path, monkeypatch):
    cpu = _managed_package(tmp_path, "whisper-cpu", _whisper_bundle_files())
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_CLI", raising=False)
    monkeypatch.delenv("WHISPER_BACKEND", raising=False)

    assert whisper_paths.resolve_executables(backend="cuda") == [
        str((cpu / "whisper-cli.exe").resolve())
    ]


def test_whisper_env_backend_never_overrides_a_forced_cpu_selection(
    tmp_path: Path, monkeypatch
):
    """``no_gpu`` 已把后端收敛成 cpu 时，``WHISPER_BACKEND`` 不得再顶回 cuda。

    顶回去的后果是：CUDA 二进制被排到最前，而 ``no_gpu`` 恰好关掉了回退，旁边
    可用的 CPU 二进制永远轮不到，任务整个失败。
    """
    cpu = _managed_package(tmp_path, "whisper-cpu", _whisper_bundle_files())
    cuda = _managed_package(
        tmp_path, "whisper-cuda", _whisper_bundle_files(cuda=True)
    )
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_CLI", raising=False)
    monkeypatch.setenv("WHISPER_BACKEND", "cuda")

    assert whisper_paths.effective_backend("auto") == "cuda"
    assert whisper_paths.resolve_executables(backend="cpu", respect_env=False) == [
        str((cpu / "whisper-cli.exe").resolve())
    ]
    # respect_env 默认为真时保持原有语义：环境变量覆盖 --backend。
    assert whisper_paths.resolve_executables(backend="cpu") == [
        str((cuda / "whisper-cli.exe").resolve()),
        str((cpu / "whisper-cli.exe").resolve()),
    ]


def test_whisper_model_and_vad_keep_legacy_auto_detection(tmp_path: Path, monkeypatch):
    models = tmp_path / "Cpp" / "Models"
    models.mkdir(parents=True)
    model = models / "ggml-medium.bin"
    older_vad = models / "ggml-silero-v5.1.0.bin"
    newer_vad = models / "ggml-silero-v6.2.0.bin"
    model.touch()
    older_vad.touch()
    newer_vad.touch()
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    monkeypatch.delenv("WHISPER_VAD_MODEL", raising=False)

    assert whisper_paths.resolve_model() == str(model)
    assert whisper_paths.resolve_vad_model() == str(newer_vad)


def test_whisper_managed_models_beat_legacy_models(tmp_path: Path, monkeypatch):
    models = tmp_path / "Cpp" / "Models"
    models.mkdir(parents=True)
    (models / "ggml-medium.bin").touch()
    (models / "ggml-silero-v9.0.0.bin").touch()
    managed_model = _managed_package(
        tmp_path, "whisper-model:large-v3-turbo", ("large-v3-turbo.bin",)
    )
    managed_vad = _managed_package(
        tmp_path,
        "whisper-vad:silero",
        ("ggml-silero-v5.0.0.bin", "ggml-silero-v6.2.0.bin"),
    )
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    monkeypatch.delenv("WHISPER_VAD_MODEL", raising=False)

    assert whisper_paths.resolve_model() == str(
        (managed_model / "large-v3-turbo.bin").resolve()
    )
    assert whisper_paths.resolve_vad_model() == str(
        managed_vad / "ggml-silero-v6.2.0.bin"
    )


def test_whisper_managed_model_priority_checks_all_managed_before_legacy(
    tmp_path: Path, monkeypatch
):
    models = tmp_path / "Cpp" / "Models"
    models.mkdir(parents=True)
    legacy_turbo = models / "ggml-large-v3-turbo.bin"
    legacy_turbo.touch()
    _managed_package(tmp_path, "whisper-model:small", ("small.bin",))
    managed_large = _managed_package(
        tmp_path, "whisper-model:large-v3", ("large-v3.bin",)
    )
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_MODEL", raising=False)

    assert whisper_paths.resolve_model() == str(
        (managed_large / "large-v3.bin").resolve()
    )
    assert whisper_paths.resolve_model() != str(legacy_turbo)


def test_whisper_legacy_model_priority_includes_large_v3_and_small(
    tmp_path: Path, monkeypatch
):
    cpp_models = tmp_path / "Cpp" / "Models"
    cublas_models = tmp_path / "CppCuBlas" / "Models"
    cpp_models.mkdir(parents=True)
    cublas_models.mkdir(parents=True)
    small = cpp_models / "ggml-small.bin"
    large = cublas_models / "ggml-large-v3.bin"
    small.touch()
    large.touch()
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(whisper_paths, "_CPP_DIR", tmp_path / "Cpp")
    monkeypatch.setattr(whisper_paths, "_CUBLAS_DIR", tmp_path / "CppCuBlas")
    monkeypatch.delenv("WHISPER_MODEL", raising=False)

    assert whisper_paths.resolve_model() == str(large)

    large.unlink()
    assert whisper_paths.resolve_model() == str(small)


def test_whisper_ffmpeg_explicit_and_environment_precede_managed(
    tmp_path: Path, monkeypatch
):
    managed = _managed_package(tmp_path, "ffmpeg", ("ffmpeg.exe", "ffprobe.exe"))
    monkeypatch.setattr(whisper_paths, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("WHISPER_FFMPEG", "environment-ffmpeg")

    assert whisper_paths.resolve_ffmpeg("explicit-ffmpeg") == "explicit-ffmpeg"
    assert whisper_paths.resolve_ffmpeg() == "environment-ffmpeg"

    monkeypatch.delenv("WHISPER_FFMPEG")
    assert whisper_paths.resolve_ffmpeg() == str((managed / "ffmpeg.exe").resolve())


# ------------------------------------------------- POT provider 的关停路径

# 这条路径整段跑在关窗的 GUI 线程上（closeEvent -> online_video_page.shutdown()
# -> download_service -> PotProviderManager.stop）。本机实测改动前最坏约 3.5 秒，
# 其中 1.086 秒是往一个没人监听的端口发 POST 的连接超时，0.454 秒是 taskkill。


class _FakeProcess:
    """够 `_stop_locked` 用的最小 Popen 替身。"""

    def __init__(self, *, exited: bool = False, terminate_works: bool = True) -> None:
        self.pid = 4242
        self._exited = exited
        self._terminate_works = terminate_works
        self.calls: list[str] = []

    def poll(self):
        return 0 if self._exited else None

    def terminate(self):
        self.calls.append("terminate")
        if self._terminate_works:
            self._exited = True

    def wait(self, timeout=None):
        self.calls.append(f"wait({timeout})")
        if not self._exited:
            import subprocess as _subprocess

            raise _subprocess.TimeoutExpired("provider", timeout)
        return 0

    def kill(self):
        self.calls.append("kill")
        self._exited = True


def _stopped_manager(tmp_path: Path, process, base_url: str = "http://127.0.0.1:1"):
    manager = PotProviderManager(OnlineVideoSettings(pot_provider_enabled=True), tmp_path)
    manager._process = process
    manager._base_url = base_url
    return manager


def test_stop_skips_the_http_shutdown_when_the_process_already_exited(
    tmp_path: Path, monkeypatch
):
    """进程都没了，端口后面就没有任何东西——那一秒是纯等连接超时。"""
    shutdowns: list[str] = []
    monkeypatch.setattr(
        PotProviderManager, "_shutdown", staticmethod(shutdowns.append)
    )
    manager = _stopped_manager(tmp_path, _FakeProcess(exited=True))

    manager.stop()

    assert shutdowns == []


def test_stop_still_asks_a_live_provider_to_shut_itself_down(tmp_path: Path, monkeypatch):
    """进程还活着时那次 POST 仍要发：让 provider 自己收尾比强杀干净。"""
    shutdowns: list[str] = []
    monkeypatch.setattr(
        PotProviderManager, "_shutdown", staticmethod(shutdowns.append)
    )
    manager = _stopped_manager(tmp_path, _FakeProcess())

    manager.stop()

    assert shutdowns == ["http://127.0.0.1:1"]


def test_taskkill_is_only_a_fallback_after_terminate_fails(tmp_path: Path, monkeypatch):
    """正常情况下 `terminate()` 就够；taskkill 是一次白付的进程创建（本机 0.454 秒）。"""
    monkeypatch.setattr(PotProviderManager, "_shutdown", staticmethod(lambda _url: None))
    killed: list[list[str]] = []
    monkeypatch.setattr(
        "media_source.auth.pot_manager.subprocess.run",
        lambda command, **_kwargs: killed.append(command),
    )
    process = _FakeProcess()

    _stopped_manager(tmp_path, process).stop()

    assert process.calls == ["terminate", "wait(2)"]
    assert killed == []


def test_a_process_that_ignores_terminate_still_gets_the_tree_kill(
    tmp_path: Path, monkeypatch
):
    """provider 会派生子进程，`kill()` 只管得了它自己，所以兜底必须是 /T 整棵树。"""
    monkeypatch.setattr(PotProviderManager, "_shutdown", staticmethod(lambda _url: None))
    killed: list[list[str]] = []
    monkeypatch.setattr(
        "media_source.auth.pot_manager.subprocess.run",
        lambda command, **_kwargs: killed.append(command),
    )
    process = _FakeProcess(terminate_works=False)

    _stopped_manager(tmp_path, process).stop()

    assert killed and killed[0][:4] == ["taskkill", "/F", "/T", "/PID"]
    assert "kill" in process.calls


@pytest.mark.serial
def test_stopping_against_a_dead_port_reaps_the_process_quickly(tmp_path: Path):
    """端到端量一次真实子进程：既要快，也要真的把进程收掉。

    验收看 `poll()` 而不是日志——「发过 kill」和「进程没了」是两件事。
    """
    import socket
    import subprocess
    import sys
    import time

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = int(probe.getsockname()[1])

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    manager = _stopped_manager(tmp_path, process, f"http://127.0.0.1:{dead_port}")
    try:
        started = time.perf_counter()
        manager.stop()
        elapsed = time.perf_counter() - started
    finally:
        if process.poll() is None:  # pragma: no cover - 只在回归时才走到
            process.kill()

    assert process.poll() is not None, "provider 进程必须真的被收掉"
    # 改动前这一条本机实测 1.485 秒（1 秒连接超时 + taskkill）。
    assert elapsed < 0.6, elapsed
