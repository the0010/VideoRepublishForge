"""Built-in component definitions used by the local resolver."""

from __future__ import annotations

from types import MappingProxyType
from typing import Iterator

from .hunspell_catalog import INSTALLABLE_HUNSPELL_ENTRIES
from .models import ComponentKind, ComponentSpec, RequiredFile
from .runtime_catalog import RUNTIME_COMPONENT_SPECS
from .speech_models import SPEECH_MODEL_COMPONENT_SPECS
from .whisper_models import SUPPORTED_WHISPER_MODELS


WHISPER_CUDA_ABI_MAJOR = 12


_BASE_SPECS = (
    ComponentSpec(
        id="yt-dlp",
        display_name="yt-dlp",
        kind=ComponentKind.EXECUTABLE,
        required_files=(RequiredFile("yt-dlp.exe", executable=True),),
        version_args=("--version",),
        install_category="standalone-executable",
        path_names=("yt-dlp", "yt-dlp.exe"),
        legacy_candidates=("tools/yt-dlp/yt-dlp.exe", "tools/yt-dlp.exe"),
    ),
    ComponentSpec(
        id="ffmpeg",
        display_name="FFmpeg / FFprobe 工具包",
        kind=ComponentKind.BUNDLE,
        required_files=(
            RequiredFile("ffmpeg.exe", executable=True),
            RequiredFile("ffprobe.exe", executable=True),
        ),
        version_args=("-version",),
        install_category="archive-bundle",
        path_names=("ffmpeg", "ffmpeg.exe"),
        legacy_candidates=("tools/ffmpeg.exe",),
    ),
    ComponentSpec(
        id="deno",
        display_name="Deno",
        kind=ComponentKind.EXECUTABLE,
        required_files=(RequiredFile("deno.exe", executable=True),),
        version_args=("--version",),
        install_category="standalone-executable",
        path_names=("deno", "deno.exe"),
        legacy_candidates=("tools/deno/deno.exe", "tools/deno.exe"),
    ),
    ComponentSpec(
        id="pot-provider",
        display_name="PO Token Provider bundle",
        kind=ComponentKind.BUNDLE,
        # 这个组件有两种真实布局，两种都必须能解析：
        #   1) 托管安装（`service._extract_controlled_zip`）把 exe 和三个插件放进同一个
        #      package root，即下面 `relative_path` 记的那套「扁平」布局；
        #   2) README 教用户手工摆的那套：exe 在 `tools/pot-provider/`，插件在
        #      `tools/yt-dlp/yt-dlp-plugins/...`——两者的公共根是 `tools/`。
        # 旧实现只有扁平布局 + 唯一 legacy 候选 `tools/pot-provider`，而那里只有 exe，
        # 于是四个文件全部装齐了 `resolve()` 依然返回 missing，`pot_manager` 拿到
        # `path is None` 直接降级，PO Token 鉴权对用户静默失效。
        # `alt_relative_paths` 只是多给一个查找位置：四个文件仍须落在同一个候选根下，
        # 少一个就照旧 missing。
        required_files=(
            RequiredFile(
                "bgutil-pot-provider.exe",
                executable=True,
                alt_relative_paths=("pot-provider/bgutil-pot-provider.exe",),
            ),
            RequiredFile(
                "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                "yt_dlp_plugins/extractor/getpot_bgutil.py",
                alt_relative_paths=(
                    "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil.py",
                ),
            ),
            RequiredFile(
                "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                "yt_dlp_plugins/extractor/getpot_bgutil_http.py",
                alt_relative_paths=(
                    "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil_http.py",
                ),
            ),
            RequiredFile(
                "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                "yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
                alt_relative_paths=(
                    "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
                ),
            ),
        ),
        version_args=("--version",),
        install_category="archive-bundle",
        # 先窄后宽：整包被手工摆进 `tools/pot-provider/` 时按扁平布局命中，
        # README 那套分居布局则由公共根 `tools/` 命中。
        legacy_candidates=("tools/pot-provider", "tools"),
    ),
    ComponentSpec(
        id="whisper-cpu",
        display_name="Whisper.cpp CPU bundle",
        kind=ComponentKind.BUNDLE,
        required_files=(
            RequiredFile("whisper-cli.exe", executable=True),
            RequiredFile("whisper.dll"),
            RequiredFile("ggml.dll"),
            RequiredFile("ggml-base.dll"),
            RequiredFile("ggml-cpu*.dll", allow_multiple=True),
        ),
        # whisper.cpp 直到 v1.9.1 才真正实现 --version，更早的构建会把它当未知参数并 exit(0)。
        # 核心 DLL 仍由 Windows loader 验证；CPU backend 则由 ggml 动态加载，布局可能是
        # 旧版 ggml-cpu.dll 或新版的一组 ggml-cpu-*.dll，因此上面显式保留全部匹配项。
        version_args=("--version",),
        install_category="archive-bundle",
        path_names=("whisper-cli", "whisper-cli.exe"),
        legacy_candidates=("Cpp",),
    ),
    ComponentSpec(
        id="whisper-cuda",
        display_name="Whisper.cpp CUDA bundle",
        kind=ComponentKind.BUNDLE,
        required_files=(
            RequiredFile("whisper-cli.exe", executable=True),
            RequiredFile("whisper.dll"),
            RequiredFile("ggml.dll"),
            RequiredFile("ggml-base.dll"),
            RequiredFile("ggml-cpu*.dll", allow_multiple=True),
            RequiredFile("ggml-cuda.dll"),
            RequiredFile(f"cudart64_{WHISPER_CUDA_ABI_MAJOR}.dll"),
            RequiredFile(f"cublas64_{WHISPER_CUDA_ABI_MAJOR}.dll"),
            RequiredFile(f"cublasLt64_{WHISPER_CUDA_ABI_MAJOR}.dll"),
        ),
        # 同 whisper-cpu：这里校验的是静态导入链能否在 loader 阶段解析，而非版本查询本身。
        version_args=("--version",),
        install_category="archive-bundle",
        legacy_candidates=("CppCuBlas",),
    ),
    ComponentSpec(
        id="whisper-vad:silero",
        display_name="Whisper VAD model: Silero",
        kind=ComponentKind.MODEL,
        required_files=(RequiredFile("ggml-silero-v*.bin"),),
        install_category="model",
        legacy_candidates=("Cpp", "Cpp/Models", "CppCuBlas", "CppCuBlas/Models"),
    ),
)

_WHISPER_MODEL_SPECS = tuple(
    ComponentSpec(
        id=entry.component_id,
        display_name=f"Whisper model: {entry.name}",
        kind=ComponentKind.MODEL,
        required_files=(RequiredFile(entry.local_filename),),
        install_category="model",
        legacy_candidates=(f"Cpp/Models/{entry.local_filename}",),
    )
    for entry in SUPPORTED_WHISPER_MODELS
)

_HUNSPELL_SPECS = tuple(
    ComponentSpec(
        id=entry.component_id,
        display_name=f"Hunspell dictionary: {entry.display_name}",
        kind=ComponentKind.DICTIONARY,
        required_files=(
            RequiredFile(f"{entry.dictionary_id}.aff"),
            RequiredFile(f"{entry.dictionary_id}.dic"),
        ),
        install_category="dictionary",
        legacy_candidates=("local_data/dictionaries",),
    )
    for entry in INSTALLABLE_HUNSPELL_ENTRIES
)

_SPEECH_MODEL_SPECS = tuple(SPEECH_MODEL_COMPONENT_SPECS.values())
_RUNTIME_SPECS = tuple(RUNTIME_COMPONENT_SPECS.values())

_SPECS = (
    _BASE_SPECS
    + _WHISPER_MODEL_SPECS
    + _SPEECH_MODEL_SPECS
    + _RUNTIME_SPECS
    + _HUNSPELL_SPECS
)

COMPONENT_CATALOG = MappingProxyType({spec.id: spec for spec in _SPECS})


def get_component_spec(component_id: str) -> ComponentSpec:
    """Return a built-in component definition or raise ``KeyError``."""

    return COMPONENT_CATALOG[component_id]


def iter_component_specs() -> Iterator[ComponentSpec]:
    return iter(_SPECS)
