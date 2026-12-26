"""Local user-data paths resolved relative to the application source.

目录分工只有两条，新增落盘位置时按它们归位，别再往根目录加文件：

``resources/``
    随应用发布的**只读资源**。不含任何用户数据，进源码归档白名单。
``local_data/``
    本机产生的**全部用户数据与运行时数据**：配置、术语、组件库、词典、日志。
    整个目录在 `.gitignore` 中，一个字节都不进仓库、不进发布包；反过来说，
    「删掉 local_data/」就等于把本机数据重置回首次运行。

历史上 `api_config.json`、`ui_settings.json`、`terms.json` 和 `legacy_json/` 直接
躺在项目根，和源码混在一起。现行位置是下面的 ``CONFIG_DIR`` 与 ``LEGACY_JSON_DIR``；
旧位置由 :mod:`subforge_app.user_data_migration` 在启动时一次性搬过来，本模块只保留
``ROOT_*`` 常量供它引用，产品代码一律不得再读旧位置。
"""

from __future__ import annotations

import re
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 随应用发布的只读资源根目录（组件兜底清单、内置词典等）。
RESOURCES_DIR = PROJECT_ROOT / "resources"
BRAND_RESOURCES_DIR = RESOURCES_DIR / "branding"
APP_ICON_PATH = BRAND_RESOURCES_DIR / "videorepublishforge.svg"
#: 随应用发布的只读词典资源；仅用于首次导入内置 en_US。
BUILTIN_DICTIONARIES_DIR = RESOURCES_DIR / "hunspell"

#: 本地运行数据根目录；整个目录都在 .gitignore 中，不得提交。
LOCAL_DATA_DIR = PROJECT_ROOT / "local_data"
#: Application logs live under local_data so they remain local and are excluded from releases.
LOGS_DIR = LOCAL_DATA_DIR / "logs"
#: Optional performance diagnostics emitted only when explicitly enabled.
PERFORMANCE_DIR = LOGS_DIR / "performance"
PERF_TRACE_PATH = PERFORMANCE_DIR / "trace.jsonl"
#: 用户配置与术语数据；程序启动后由 user_data_migration 保证存在。
CONFIG_DIR = LOCAL_DATA_DIR / "config"
#: 旧版 JSON 配置的留存位置；只被一次性迁移读取，程序不再写入。
LEGACY_JSON_DIR = LOCAL_DATA_DIR / "legacy_json"
#: 运行时词典目录；en_US 首次从只读内置资源导入，其它语言由组件中心管理。
DICTIONARIES_DIR = LOCAL_DATA_DIR / "dictionaries"
#: 组件管理器的全部运行时数据；继承 local_data/ 的忽略规则。
COMPONENTS_DIR = LOCAL_DATA_DIR / "components"
COMPONENT_DOWNLOADS_DIR = COMPONENTS_DIR / "downloads"
COMPONENT_PACKAGES_DIR = COMPONENTS_DIR / "packages"
COMPONENT_ACTIVE_DIR = COMPONENTS_DIR / "active"
COMPONENT_STATE_DIR = COMPONENTS_DIR / "state"
# Optional official CLI, downloaded or copied locally; never bundled in source releases.
OPENCODE_CLI_PATH = COMPONENTS_DIR / "opencode_cli" / "opencode.exe"
OPENCODE_DOWNLOAD_DIR = COMPONENT_DOWNLOADS_DIR / "opencode_cli"
OPENCODE_STATE_DIR = LOCAL_DATA_DIR / "opencode_cli"

# WinUI 前端（计划/原型阶段，frontend/ 源码目录与构建入口尚未落地）的受管落盘位置。
# 全部位于 local_data/ 之下，继承整目录的忽略规则：构建中间文件与输出、NuGet/.NET CLI
# 缓存、经校验安装的 UI 运行目录、下载暂存与脱敏前端日志都不得出现在源码树里。
#: 构建中间文件、构建输出与发布暂存；按项目/架构/配置再分子目录由构建入口负责。
LOCAL_BUILD_DIR = LOCAL_DATA_DIR / "build"
FRONTEND_WINUI_BUILD_DIR = LOCAL_BUILD_DIR / "winui"
#: 构建时由 ``frontend/winui/branding/make_icon.py`` 从 ``APP_ICON_PATH`` 的 SVG 生成的多尺寸 ICO；
#: 只存在于受管构建目录，不入库、不进入源码归档。
FRONTEND_WINUI_APP_ICON_PATH = FRONTEND_WINUI_BUILD_DIR / "branding" / "VideoRepublishForge.ico"
#: 项目可控的工具缓存根目录（不同于语音的 ``SPEECH_CACHE_DIR``）。
LOCAL_CACHE_DIR = LOCAL_DATA_DIR / "cache"
NUGET_CACHE_DIR = LOCAL_CACHE_DIR / "nuget"
DOTNET_CACHE_DIR = LOCAL_CACHE_DIR / "dotnet"
#: 经校验安装的 UI 运行目录根；实际目录为 ``<根>/<版本>/<架构>/``，见
#: :func:`frontend_winui_component_dir`。版本目录不可原地覆盖。
FRONTEND_WINUI_COMPONENT_DIR = COMPONENTS_DIR / "frontend_winui"
#: UI 制品的下载/安装暂存；校验后安装，失败保留诊断信息并清理无效暂存。
FRONTEND_WINUI_DOWNLOAD_DIR = COMPONENT_DOWNLOADS_DIR / "frontend_winui"
#: 脱敏前端日志、合成截图与验收产物；不入库，大小与保留周期由调用方控制。
FRONTEND_LOGS_DIR = LOGS_DIR / "frontend"

# Durable subtitle translation sessions. The index contains catalog metadata;
# each document's complete working state is stored separately by UUID.
TRANSLATION_STATE_DIR = LOCAL_DATA_DIR / "translation"
TRANSLATION_SESSION_PATH = TRANSLATION_STATE_DIR / "session.json"
TRANSLATION_DOCUMENTS_DIR = TRANSLATION_STATE_DIR / "documents"
#: WinUI 前端宿主私有的翻译工作区快照（打开的字幕文件与其译文）。刻意放在
#: ``session.json`` / ``documents/`` 之外：Qt 前端的会话格式与它互不读写。
WINUI_WORKSPACE_PATH = TRANSLATION_STATE_DIR / "winui_workspace.json"
#: WinUI 前端的窗口位置、客户区大小与最大化状态。与 Qt 的 QSettings 窗口键分开保存：两个前端的
#: 窗口框架坐标语义不同，互相读写会让窗口每次启动偏移。
WINUI_WINDOW_STATE_PATH = CONFIG_DIR / "winui_window_state.json"

#: 应用自有的短寿命任务文件。这里与用户输出目录的 ``.subforge_temp``
#: 有意分开：前者属于应用，可按任务生命周期回收；后者属于用户选择的输出卷，
#: 要保留断点续传和同卷提交语义，不能按同一套规则清理。
TEMP_DIR = LOCAL_DATA_DIR / "temp"
#: Whisper 的 WAV、任务参数和任务身份文件。每个任务使用自己的子目录，避免
#: 在系统 TEMP 中混入无关应用的文件，也让崩溃恢复可以按任务边界判断。
WHISPER_TEMP_DIR = TEMP_DIR / "whisper"
# Temporary request/event files and per-job working data for the new speech
# workers. They remain under local_data and are removed with their task.
SPEECH_TEMP_DIR = TEMP_DIR / "speech"
# Speech model/runtime caches and logs are kept local and are never published.
SPEECH_CACHE_DIR = LOCAL_DATA_DIR / "speech_cache"
SPEECH_LOGS_DIR = LOGS_DIR / "speech"
#: 在线视频下载的短寿命敏感会话快照（例如 Cookie）。不得和组件缓存或输出
#: 沙箱混放，正常任务结束后立即删除。
SESSION_TEMP_DIR = TEMP_DIR / "sessions"
# Ephemeral working directories for the official local Codex app-server. Every
# request uses an empty child directory here so project instructions and files
# are outside the model context; request directories are removed on shutdown.
CODEX_RUNTIME_DIR = TEMP_DIR / "codex_app_server"
OPENCODE_RUNTIME_DIR = TEMP_DIR / "opencode_cli"

#: B 站投稿的本地运行状态：凭据（media_sink/bili/credential.py）与草稿。
#:
#: 历史位置是项目根的 ``state/bili_upload/``，也就是除 ``resources/`` 和
#: ``local_data/`` 之外的第三个落盘根。明文 Cookie 和用户未发布的草稿散在那里，
#: 「删掉 local_data/ 等于重置本机数据」这句话就是假的（N-13）。现行位置在
#: ``local_data/`` 之下，旧位置由 :mod:`subforge_app.user_data_migration` 在启动时
#: 一次性搬过来。
BILI_UPLOAD_STATE_DIR = LOCAL_DATA_DIR / "bili_upload"
#: 投稿草稿列表；含用户未发布的稿件文本与本地路径，随 local_data/ 一同被忽略。
BILI_DRAFTS_PATH = BILI_UPLOAD_STATE_DIR / "bili_drafts.json"

#: 在线视频运行状态，包括下载任务、断点登记和托管 Cookie。
#: 内容位于 local_data/，测试与迁移必须保护其中的用户文件。
ONLINE_VIDEO_STATE_DIR = LOCAL_DATA_DIR / "online_video"
ONLINE_VIDEO_TASKS_PATH = ONLINE_VIDEO_STATE_DIR / "tasks.json"
ONLINE_VIDEO_PARTIALS_PATH = ONLINE_VIDEO_STATE_DIR / "partials.json"
ONLINE_VIDEO_COOKIES_PATH = ONLINE_VIDEO_STATE_DIR / "cookies.txt"
ONLINE_VIDEO_COOKIES_METADATA_PATH = ONLINE_VIDEO_STATE_DIR / "cookies.meta.json"

# Video submission forms have an independent session store so the translation
# resume preference never controls their lifecycle.
VIDEO_SUBMISSION_STATE_DIR = LOCAL_DATA_DIR / "video_submission"
VIDEO_SUBMISSION_SESSION_PATH = (
    VIDEO_SUBMISSION_STATE_DIR / "video_submission_session.json"
)
#: WinUI 前端宿主私有的逐视频投稿会话（稿件列表、手动编辑标记与当前项）。不读写 Qt 的
#: ``video_submission_session.json``；含未发布稿件文本与本机路径，随 local_data/ 一同禁止入库与发布。
WINUI_SUBMISSION_SESSION_PATH = VIDEO_SUBMISSION_STATE_DIR / "winui_submission_session.json"

#: LLM 接口配置，含明文密钥。
API_CONFIG_PATH = CONFIG_DIR / "api_config.json"
UI_SETTINGS_PATH = CONFIG_DIR / "ui_settings.json"
TERMS_PATH = CONFIG_DIR / "terms.json"
#: 自定义术语预设；默认预设仍直接使用 TERMS_PATH。
TERM_PRESETS_DIR = LOCAL_DATA_DIR / "term_presets"
TERM_PRESETS_INDEX_PATH = TERM_PRESETS_DIR / "index.json"

LEGACY_ONLINE_VIDEO_SETTINGS_PATH = LEGACY_JSON_DIR / "online_video_settings.json"
LEGACY_GLOSSARY_PATH = LEGACY_JSON_DIR / "glossary.json"
LEGACY_PROPER_NOUNS_PATH = LEGACY_JSON_DIR / "proper_nouns.json"

#: 搬迁前的旧位置。**只有** `subforge_app.user_data_migration` 该引用它们。
ROOT_LEGACY_JSON_DIR = PROJECT_ROOT / "legacy_json"
ROOT_API_CONFIG_PATH = PROJECT_ROOT / "api_config.json"
ROOT_UI_SETTINGS_PATH = PROJECT_ROOT / "ui_settings.json"
ROOT_TERMS_PATH = PROJECT_ROOT / "terms.json"
#: 投稿凭据与草稿搬迁前的旧位置（项目根的第三个落盘根）。同上，只有迁移模块该用它。
ROOT_BILI_UPLOAD_STATE_DIR = PROJECT_ROOT / "state" / "bili_upload"
ROOT_ONLINE_VIDEO_STATE_DIR = PROJECT_ROOT / "state" / "online_video"


def online_video_state_dir(app_root: str | Path | None = None) -> Path:
    """Return the centralized online-video state directory for an app root.

    The optional root exists for isolated test installations. Production callers
    should use the constants above; the one-time migration module is the only
    product code that may read ``ROOT_ONLINE_VIDEO_STATE_DIR``.
    """
    if app_root is None or Path(app_root) == PROJECT_ROOT:
        return ONLINE_VIDEO_STATE_DIR
    return Path(app_root) / "local_data" / "online_video"


def translation_state_dir(app_root: str | Path | None = None) -> Path:
    """Return the centralized translation-session directory for an app root.

    Tests and isolated app instances pass an explicit root. Production callers
    should use :data:`TRANSLATION_STATE_DIR` or inject a document directory.
    """
    if app_root is None or Path(app_root) == PROJECT_ROOT:
        return TRANSLATION_STATE_DIR
    return Path(app_root) / "local_data" / "translation"


def video_submission_state_dir(app_root: str | Path | None = None) -> Path:
    """Return the independent video-submission state directory for an app root."""
    if app_root is None or Path(app_root) == PROJECT_ROOT:
        return VIDEO_SUBMISSION_STATE_DIR
    return Path(app_root) / "local_data" / "video_submission"


_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._+-]{0,62}[A-Za-z0-9])?")
_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)


def _safe_path_segment(value: str, label: str) -> str:
    """Return *value* if it is one plain, Windows-safe path segment.

    版本与架构会成为目录名，必须拒绝分隔符、``..``、空白、尾部点号和 Windows
    保留设备名，避免调用方传入的字符串逃出受管根目录。
    """
    if (
        not isinstance(value, str)
        or _PATH_SEGMENT_RE.fullmatch(value) is None
        or value.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES
    ):
        raise ValueError(f"Unsafe {label} for a managed directory name: {value!r}")
    return value


def frontend_winui_component_dir(
    version: str,
    architecture: str,
    app_root: str | Path | None = None,
) -> Path:
    """Return ``frontend_winui/<version>/<architecture>`` below the components root.

    The optional root exists for isolated test installations; production callers
    omit it. Only the path is computed: nothing is created, read or hashed, and
    no architecture is declared supported by being accepted here.
    """
    version = _safe_path_segment(version, "version")
    architecture = _safe_path_segment(architecture, "architecture")
    if app_root is None or Path(app_root) == PROJECT_ROOT:
        base = FRONTEND_WINUI_COMPONENT_DIR
    else:
        base = Path(app_root) / "local_data" / "components" / "frontend_winui"
    return base / version / architecture


def frontend_winui_development_executable(configuration: str = "Debug") -> Path:
    """Resolve an explicit development build, without scanning installed payloads.

    This is not an installed-component resolver. Only the synthetic launcher
    uses this path; production startup remains Qt.
    """
    if configuration not in {"Debug", "Release"}:
        raise ValueError("Unsupported frontend build configuration")
    return (LOCAL_DATA_DIR / "build" / "winui" / "bin"
            / "VideoRepublishForge.Frontend" / "x64" / configuration
            / "net8.0-windows10.0.19041.0" / "win-x64"
            / "VideoRepublishForge.Frontend.exe")


def frontend_winui_build_paths() -> dict[str, str]:
    """Read-only build entry contract, also consumed by PowerShell with -B."""
    return {
        "build": str(LOCAL_DATA_DIR / "build" / "winui"),
        "nuget": str(LOCAL_DATA_DIR / "cache" / "nuget"),
        "dotnet": str(LOCAL_DATA_DIR / "cache" / "dotnet"),
        "temp": str(LOCAL_DATA_DIR / "temp" / "winui-build"),
        "logs": str(LOGS_DIR / "frontend"),
        "app_icon": str(FRONTEND_WINUI_APP_ICON_PATH),
    }


def frontend_winui_executable_candidates() -> tuple[Path, ...]:
    """Ordered development-build locations of the WinUI front end.

    Release is preferred over Debug, a self-contained build (``win-x64`` runtime
    sub-folder) over a framework-dependent one. Only the path list is computed;
    nothing is read, hashed or created.
    """
    root = (LOCAL_DATA_DIR / "build" / "winui" / "bin"
            / "VideoRepublishForge.Frontend" / "x64")
    framework = "net8.0-windows10.0.19041.0"
    name = "VideoRepublishForge.Frontend.exe"
    candidates: list[Path] = []
    for configuration in ("Release", "Debug"):
        base = root / configuration / framework
        candidates.append(base / "win-x64" / name)
        candidates.append(base / name)
    return tuple(candidates)


def find_frontend_winui_executable(candidates: "tuple[Path, ...] | None" = None) -> Path | None:
    """The most recently built existing EXE among :func:`frontend_winui_executable_candidates`.

    The newest build wins, so a stale self-contained or Debug leftover can never shadow a
    fresh build. Ties fall back to the candidate order (Release before Debug).
    """
    existing = [item for item in (candidates if candidates is not None else frontend_winui_executable_candidates())
                if item.is_file()]
    if not existing:
        return None
    return max(existing, key=lambda item: (item.stat().st_mtime_ns, -existing.index(item)))
