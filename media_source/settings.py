"""Load and persist settings for the online-video execution core."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from .models import OnlineVideoSettings


DEFAULT_ONLINE_VIDEO_SETTINGS = OnlineVideoSettings()
def _string(value: Any, default: str = "") -> str:
    return value.strip() if isinstance(value, str) else default


def _integer(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, parsed))


def _boolean(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return default


def settings_from_mapping(value: Mapping[str, Any] | None) -> OnlineVideoSettings:
    """Normalize persisted values into an immutable settings DTO.

    Unknown keys are dropped rather than carried along, so what a caller writes
    back is exactly the schema this module can express.  Retired keys go the
    same way: ``download_dir`` was superseded by the per-download output
    directory in the parameter dialog, ``auto_transcribe`` by the per-download
    "下载并立即转录" action plus ``auto_switch_to_result_page``, and
    ``default_audio_only`` by the dialog's own checkbox.  All three used to be
    readable but unwritable, which meant a value the user could neither change
    through the UI nor keep across a save.

    ``auto_switch_to_whisper`` is the one legacy key still *read*: it was
    renamed when the jump stopped being whisper-only, and an installed profile
    must keep the choice its owner already made.  Like ``cookies_path`` it is
    migrated on load and never written back.
    """
    data = value if isinstance(value, Mapping) else {}
    languages = data.get("preferred_audio_languages", DEFAULT_ONLINE_VIDEO_SETTINGS.preferred_audio_languages)
    if isinstance(languages, (list, tuple)):
        preferred_audio_languages = tuple(
            language.strip() for language in languages if isinstance(language, str) and language.strip()
        )
    else:
        preferred_audio_languages = DEFAULT_ONLINE_VIDEO_SETTINGS.preferred_audio_languages
    if not preferred_audio_languages:
        preferred_audio_languages = DEFAULT_ONLINE_VIDEO_SETTINGS.preferred_audio_languages

    auth_source = _string(data.get("auth_source"), "")
    legacy_cookie_path = _string(data.get("cookies_path"))
    auth_file_path = _string(data.get("auth_file_path"))
    if not auth_source and legacy_cookie_path:
        auth_source = "file"
        auth_file_path = legacy_cookie_path

    return OnlineVideoSettings(
        output_dir=_string(data.get("output_dir")),
        yt_dlp_path=_string(data.get("yt_dlp_path")),
        ffmpeg_path=_string(data.get("ffmpeg_path")),
        ffprobe_path=_string(data.get("ffprobe_path")),
        auth_source=auth_source or "none",
        auth_file_path=auth_file_path,
        auth_auto_refresh=_boolean(data.get("auth_auto_refresh"), True),
        auth_refresh_before_parse=_boolean(data.get("auth_refresh_before_parse"), False),
        cookie_cleaning_enabled=_boolean(data.get("cookie_cleaning_enabled"), True),
        proxy=_string(data.get("proxy")),
        timeout_seconds=_integer(data.get("timeout_seconds"), 30, minimum=1, maximum=3600),
        retries=_integer(data.get("retries"), 3, minimum=0, maximum=100),
        preferred_audio_languages=preferred_audio_languages,
        po_token=_string(data.get("po_token")),
        pot_provider_enabled=_boolean(data.get("pot_provider_enabled"), False),
        pot_provider_timeout_seconds=_integer(
            data.get("pot_provider_timeout_seconds"), 10, minimum=1, maximum=60
        ),
        download_thumbnail=_boolean(data.get("download_thumbnail"), True),
        embed_metadata=_boolean(data.get("embed_metadata"), True),
        max_concurrent_downloads=_integer(data.get("max_concurrent_downloads"), 3, minimum=1, maximum=10),
        auto_switch_to_result_page=_boolean(
            data.get("auto_switch_to_result_page", data.get("auto_switch_to_whisper")),
            True,
        ),
        auto_translate_subtitles=_boolean(data.get("auto_translate_subtitles"), True),
        normalize_online_subtitles=_boolean(data.get("normalize_online_subtitles"), False),
    )


def settings_to_mapping(settings: OnlineVideoSettings) -> dict[str, Any]:
    """Return the canonical persisted online-video settings mapping."""
    return {
        "output_dir": settings.output_dir,
        "yt_dlp_path": settings.yt_dlp_path,
        "ffmpeg_path": settings.ffmpeg_path,
        "ffprobe_path": settings.ffprobe_path,
        "auth_source": settings.auth_source,
        "auth_file_path": settings.auth_file_path,
        "auth_auto_refresh": settings.auth_auto_refresh,
        "auth_refresh_before_parse": settings.auth_refresh_before_parse,
        "cookie_cleaning_enabled": settings.cookie_cleaning_enabled,
        "proxy": settings.proxy,
        "timeout_seconds": settings.timeout_seconds,
        "retries": settings.retries,
        "preferred_audio_languages": list(settings.preferred_audio_languages),
        "po_token": settings.po_token,
        "pot_provider_enabled": settings.pot_provider_enabled,
        "pot_provider_timeout_seconds": settings.pot_provider_timeout_seconds,
        "download_thumbnail": settings.download_thumbnail,
        "embed_metadata": settings.embed_metadata,
        "max_concurrent_downloads": settings.max_concurrent_downloads,
        "auto_switch_to_result_page": settings.auto_switch_to_result_page,
        "auto_translate_subtitles": settings.auto_translate_subtitles,
        "normalize_online_subtitles": settings.normalize_online_subtitles,
    }


def load_online_video_settings(path: str | Path | None = None) -> OnlineVideoSettings:
    """Load active settings, or an explicitly supplied legacy JSON file."""
    if path is None:
        from subforge_app.user_settings import load_user_settings

        return settings_from_mapping(load_user_settings().get("online_video"))

    settings_path = Path(path)
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        data = {}
    return settings_from_mapping(data if isinstance(data, Mapping) else None)


#: 由用户在设置里手填、指向单个可执行文件的工具路径。
TOOL_PATH_FIELDS = ("yt_dlp_path", "ffmpeg_path", "ffprobe_path")


def clear_dangling_tool_paths() -> tuple[str, ...]:
    """清空指向已不存在文件的工具路径，返回被清空的字段名。

    这些字段的优先级高于组件管理器（见 `YtDlpRunner.locate_tool`）：只要它们非空
    就一直用手填的那份。组件被收编进托管库、旧文件随之消失之后，留着它们只会让
    工具解析报「找不到」——清空即回落到托管副本，也就是当前生效的那个版本。
    用户指向别处（自己另装的一份）的路径只要文件还在，就原样保留。
    """

    settings = load_online_video_settings()
    cleared = tuple(
        name
        for name in TOOL_PATH_FIELDS
        if getattr(settings, name) and not Path(getattr(settings, name)).is_file()
    )
    if cleared:
        save_online_video_settings(
            replace(settings, **{name: "" for name in cleared})
        )
    return cleared


def save_online_video_settings(
    settings: OnlineVideoSettings,
    path: str | Path | None = None,
) -> None:
    """Persist active settings, or write an explicitly supplied legacy file."""
    data = settings_to_mapping(settings)
    if path is None:
        from subforge_app.user_settings import UserSettingsStore

        UserSettingsStore().update_section("online_video", data)
        return

    settings_path = Path(path)
    settings_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
