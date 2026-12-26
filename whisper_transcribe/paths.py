"""解析 whisper-cli / 模型 / VAD 模型 / ffmpeg 路径。

优先级：CLI 参数 > 环境变量 > 相对项目根自动探测。
对应 SubtitleEdit：
  WhisperEngineCpp.GetExecutable()              -> <SpeechToTextFolder>/Cpp/whisper-cli.exe
  WhisperEngineCppCuBlas.GetExecutable()         -> <SpeechToTextFolder>/CppCuBlas/whisper-cli.exe
  WhisperEngineCppCuBlas.GetAndCreateWhisperModelFolder() -> Cpp/Models（CuBlas 共享 Cpp 模型）
  SpeechToTextAdvancedViewModel.GetVadCppFile() -> ggml-silero-v*.bin 搜索（先 Models 后 Cpp）
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from subforge_app.components import ResolutionSource, configured_component_resolver
from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS

from . import config, errors

# 项目根 = whisper_transcribe/ 包目录的上一级。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
# 旧布局：whisper.cpp 套件按 SubtitleEdit 的样子摆在 Cpp/ 与 CppCuBlas/，ffmpeg 摆在
# tools/。三处都只作为兜底——下面每个 resolve_* 都先问 ComponentResolver（托管库
# local_data/components/），旧目录里的副本会在启动维护时被收编并删除
# （subforge_app/components/legacy_migration.py）。
_CPP_DIR = _PROJECT_ROOT / "Cpp"
_CUBLAS_DIR = _PROJECT_ROOT / "CppCuBlas"
_FFMPEG_DIR = _PROJECT_ROOT / "tools"

ENV_WHISPER_CLI = "WHISPER_CLI"
ENV_WHISPER_MODEL = "WHISPER_MODEL"
ENV_WHISPER_VAD_MODEL = "WHISPER_VAD_MODEL"
ENV_WHISPER_FFMPEG = "WHISPER_FFMPEG"
ENV_WHISPER_BACKEND = "WHISPER_BACKEND"

# 匹配 ggml-silero-v6.2.0.bin 这类带版本号的文件名，用于按版本排序。
_VERSION_RE = re.compile(r"ggml-silero-v(\d+(?:\.\d+)+)\.bin$", re.IGNORECASE)


def project_root() -> Path:
    """返回项目根目录（whisper_transcribe 包的父目录）。"""
    return _PROJECT_ROOT


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def _exe_in(folder: Path) -> str:
    """目录下的 whisper-cli 可执行名（跨平台）。"""
    return str(folder / ("whisper-cli.exe" if _is_windows() else "whisper-cli"))


def effective_backend(backend: str | None = None) -> str:
    """最终生效的后端名：``WHISPER_BACKEND`` 环境变量覆盖 ``--backend``。

    后端只能在这一个地方收敛。调用方各读一遍环境变量会互相顶：``transcribe``
    曾按 ``no_gpu`` 推出 ``cpu``，交给 ``resolve_executables`` 后又被
    ``WHISPER_BACKEND=cuda`` 顶回 ``cuda``，于是 CUDA 二进制被排在最前而
    ``no_gpu`` 又刚好关掉了回退，旁边可用的 CPU 二进制永远轮不到。
    """
    return (
        os.environ.get(ENV_WHISPER_BACKEND) or backend or config.BACKEND_DEFAULT
    ).strip().lower()


def resolve_executables(
    explicit: str | None = None,
    backend: str = "auto",
    *,
    respect_env: bool = True,
) -> list[str]:
    """返回按优先级排序、且存在的 whisper-cli 候选可执行路径列表。

    优先级：--whisper-cli 参数 > WHISPER_CLI 环境变量 > 后端探测。
    后端（WHISPER_BACKEND 环境变量覆盖 --backend）：
      auto  -> CppCuBlas(若存在) 在前，Cpp 在后（GPU 优先，CPU 兜底）
      cuda  -> CppCuBlas 在前，Cpp 兜底（GPU 失败可回退）
      cpu   -> 仅 Cpp

    ``respect_env=False`` 表示 ``backend`` 已经过 :func:`effective_backend` 收敛
    并可能被更强的约束（如 ``no_gpu``）改写过，此处不得再套一次环境变量。
    """
    if explicit:
        return [_resolve_command(explicit)]
    env_cli = os.environ.get(ENV_WHISPER_CLI)
    if env_cli:
        return [_resolve_command(env_cli)]
    be = (
        effective_backend(backend)
        if respect_env
        else (backend or config.BACKEND_DEFAULT).strip().lower()
    )

    resolver = configured_component_resolver(
        app_root=_PROJECT_ROOT,
        legacy_candidates={
            "whisper-cpu": (_CPP_DIR,),
            "whisper-cuda": (_CUBLAS_DIR,),
        },
        # A generic PATH whisper-cli has no reliable CPU/CUDA identity. Preserve
        # the old behavior by considering PATH only after both bundles fail.
        which=lambda _command: None,
    )
    component_ids = (
        ("whisper-cpu",) if be == "cpu" else ("whisper-cuda", "whisper-cpu")
    )
    ordered: list[str] = []
    seen: set[str] = set()
    for component_id in component_ids:
        path = resolver.resolve(component_id).path
        if path is None:
            continue
        normalized = os.path.normcase(os.path.abspath(path))
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(str(path))

    if not ordered:
        # Linux 系统安装兜底
        if not _is_windows():
            for c in ("/usr/bin/whisper-cli", "/usr/local/bin/whisper-cli"):
                if os.path.exists(c):
                    ordered.append(c)
        if not ordered:
            ordered.append(_resolve_command("whisper-cli"))
    return ordered


def _resolve_command(value: str) -> str:
    path = Path(value).expanduser()
    if path.is_file():
        return str(path.resolve())
    found = shutil.which(value)
    return str(Path(found).resolve()) if found else value


def resolve_executable(explicit: str | None = None, backend: str = "auto") -> str:
    """返回首选 whisper-cli 可执行路径（候选列表的第一项）。"""
    return resolve_executables(explicit, backend)[0]


_MODEL_PRIORITY = tuple(entry.name for entry in reversed(SUPPORTED_WHISPER_MODELS))


def _auto_detect_model() -> str | None:
    """先探测全部托管模型，再探测 Cpp/Models 等旧目录。

    优先级词缀顺序：large-v3-turbo > large-v3 > medium > small > base；
    同优先级按名字排序取首个。
    对齐 GUI 旧 _refresh_models 的选择逻辑。
    """
    entries_by_name = {entry.name: entry for entry in SUPPORTED_WHISPER_MODELS}
    resolver = configured_component_resolver(
        app_root=_PROJECT_ROOT,
        legacy_candidates={entry.component_id: () for entry in SUPPORTED_WHISPER_MODELS},
        which=lambda _command: None,
    )
    for name in _MODEL_PRIORITY:
        managed = resolver.resolve(entries_by_name[name].component_id)
        if managed.path:
            return str(managed.path)

    seen: set[str] = set()
    found: list[str] = []
    for d in (_CPP_DIR / "Models", _CUBLAS_DIR / "Models"):
        if not d.is_dir():
            continue
        for p in d.glob("*.bin"):
            if "silero" in p.name.lower():
                continue
            if p.name not in seen:
                seen.add(p.name)
                found.append(str(p))
    if not found:
        return None
    low = {p.lower(): p for p in found}
    for pref in _MODEL_PRIORITY:
        hit = next((p for n, p in sorted(low.items()) if pref in n), None)
        if hit:
            return hit
    return sorted(found)[0]


def resolve_model(explicit: str | None = None) -> str:
    """解析 whisper 模型路径。裸名会落到 Cpp/Models/<名>.bin。

    CuBlas 后端共享 Cpp/Models（对齐 WhisperEngineCppCuBlas.GetAndCreateWhisperModelFolder）。
    优先级：--model/JSON model > 环境变量 WHISPER_MODEL > Cpp/Models 自动探测。
    空字符串视为未提供（回落 env 与自动探测）。
    """
    if explicit and explicit.strip():
        p = Path(explicit)
        if p.is_absolute() or p.exists():
            return str(p)
        name = p.name if p.name.endswith(".bin") else p.name + ".bin"
        return str(_CPP_DIR / "Models" / name)
    env = os.environ.get(ENV_WHISPER_MODEL)
    if env and env.strip():
        return env
    auto = _auto_detect_model()
    if auto:
        return auto
    raise errors.ModelNotFound(
        "未提供 whisper 模型（用 --model、环境变量 WHISPER_MODEL，或在 "
        "系统配置的 whisper_transcribe.whisper_cli.model 指定；"
        "也可把 .bin 放入 Cpp/Models 自动探测）"
    )


def resolve_vad_model(explicit: str | None = None) -> str | None:
    """解析 silero VAD 模型路径。找不到返回 None（VAD 关闭时可用）。

    对齐 SubtitleEdit GetVadCppFile()：先在 Cpp/Models 搜索，再在 Cpp 搜索，
    取版本号最高的 ggml-silero-v*.bin；找不到则回退 ggml-silero-vad.bin。
    额外搜索 CppCuBlas/Models、CppCuBlas（保持健壮，通常为空）。
    """
    if explicit:
        return explicit
    env = os.environ.get(ENV_WHISPER_VAD_MODEL)
    if env:
        return env
    managed = configured_component_resolver(
        app_root=_PROJECT_ROOT,
        legacy_candidates={"whisper-vad:silero": ()},
        which=lambda _command: None,
    ).resolve("whisper-vad:silero")
    if managed.root and (managed_path := _find_vad_model(managed.root)):
        return managed_path
    for search_dir in (
        _CPP_DIR / "Models", _CPP_DIR,
        _CUBLAS_DIR / "Models", _CUBLAS_DIR,
    ):
        if path := _find_vad_model(search_dir):
            return path
    return None


def _find_vad_model(search_dir: Path) -> str | None:
    if not search_dir.is_dir():
        return None
    versioned: list[tuple[tuple[int, ...], str]] = []
    for file in search_dir.glob("ggml-silero-v*.bin"):
        match = _VERSION_RE.match(file.name)
        if match:
            versioned.append(
                (tuple(int(part) for part in match.group(1).split(".")), str(file))
            )
    if versioned:
        versioned.sort(key=lambda item: item[0], reverse=True)
        return versioned[0][1]
    fallback = search_dir / "ggml-silero-vad.bin"
    return str(fallback) if fallback.exists() else None


def resolve_ffmpeg(explicit: str | None = None) -> str:
    """解析 ffmpeg 可执行路径。"""
    if explicit:
        return explicit
    env = os.environ.get(ENV_WHISPER_FFMPEG)
    if env:
        return env
    component = configured_component_resolver(app_root=_PROJECT_ROOT).resolve("ffmpeg")
    if component.path:
        return str(component.path)
    if component.source is ResolutionSource.USER_OVERRIDE and component.root:
        # A persisted global default is intentional.  Return its actual value
        # so the caller emits a clear "not found" error instead of quietly
        # running a legacy tools/ copy or PATH executable.
        return str(component.root)
    if _is_windows():
        return str(_FFMPEG_DIR / "ffmpeg.exe")
    return "ffmpeg"
