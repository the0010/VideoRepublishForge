"""Native per-user settings for the desktop application."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from PyQt5.QtCore import QSettings

from core.terms.prompt_policy import (
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODES,
    migrate_glossary_mode,
)
from .local_data_paths import LEGACY_ONLINE_VIDEO_SETTINGS_PATH, UI_SETTINGS_PATH
from .accent_colors import (
    ACCENT_PALETTE_VERSION, BASIC_ACCENT_COLORS, LEGACY_ACCENT_COLORS, DEFAULT_ACCENT_COLOR,
    normalize_accent_color,
)
from media_source.settings import (
    DEFAULT_ONLINE_VIDEO_SETTINGS,
    settings_from_mapping as online_video_settings_from_mapping,
    settings_to_mapping as online_video_settings_to_mapping,
)
from media_sink.settings import (
    DEFAULT_UPLOAD_SETTINGS,
    load_upload_settings,
    upload_settings_to_mapping,
)
from subforge_app.speech.settings import (
    default_speech_settings,
    normalize_speech_settings,
)
from .tag_groups import load_tag_groups, tag_groups_to_mapping
from whisper_transcribe.config import default_params_block, load_params

# Historical keys intentionally remain "SubForge" so existing user settings stay readable.
_QSETTINGS_ORG = "SubForge"
_QSETTINGS_APP = "UserSettings"
_SETTINGS_GROUP = "settings"
_MIGRATION_GROUP = "migration"
#: 双写事务标记，记录中断发生在哪个阶段，决定恢复时哪一侧是权威：
#: - commit：QSettings 已写好、快照尚未替换，向前完成（以 QSettings 为权威）。
#: - rollback：提交失败正在还原，快照文件仍是事务前的完整状态，向后回滚
#:   （以快照为权威），这样即使还原中途再次失败也不会把残缺状态固化。
#: 标记只在对应阶段确认成功后才清除，失败必须留着让下次 load() 接手。
_TRANSACTION_GROUP = "transaction"
_TRANSACTION_STAGE_KEY = "pending_stage"
#: 本次提交的**目标**内容摘要，与 commit 标记同写同清。
#:
#: 光有 commit 标记不能证明 QSettings 已经写完：`_replace_group` 是逐键覆盖，
#: 进程在中途消失会留下一个「非空但新旧混合」的组。旧实现只看组是否非空就向前
#: 完成，于是这份残缺状态反过来把事务前仍然完整的快照覆盖掉（N-05）。带上目标
#: 摘要之后，只有归一化后的原生组真的等于目标才允许向前完成，否则从快照回滚。
_TRANSACTION_DIGEST_KEY = "pending_digest"
_TRANSACTION_STAGE_COMMIT = "commit"
_TRANSACTION_STAGE_ROLLBACK = "rollback"
#: 旧版本只写过一个布尔标记，读到时按 commit 阶段处理。
_LEGACY_TRANSACTION_PENDING_KEY = "snapshot_pending"
_LEGACY_IMPORT_VERSION = 1
_ONLINE_VIDEO_IMPORT_VERSION = 1
_DUPLICATE_THRESHOLD_DEFAULTS_VERSION = 2
_LEGACY_SETTINGS_PATH = UI_SETTINGS_PATH
_LEGACY_ONLINE_VIDEO_SETTINGS_PATH = LEGACY_ONLINE_VIDEO_SETTINGS_PATH
_SETTINGS_LOCK = threading.RLock()
_LOGGER = logging.getLogger(__name__)
#: `load()` 的进程内缓存，键是「这份存储是谁」（见 `_cache_key`）。
#:
#: 一次启动要 load() 三次（在线视频页、主窗口构造、`_finish_startup` 的设置回
#: 填），每次都把整个 settings 组从注册表逐键读出来——本机实测 3 次共 0.128 秒、
#: 1728 次 `QSettings.value`。三次读的是同一份数据，后两次纯属重复。
#:
#: 缓存只影响读：任何一次成功的 `save()` / `update_section()` 都会把它清掉
#: （失败也清，宁可多读一次也不能留下一份可能已经不对的副本）。绕过本模块直接
#: 写 QSettings 的代码看不到——测试里这样做的话用
#: :func:`clear_user_settings_cache`。
_LOAD_CACHE: dict[tuple, dict[str, Any]] = {}
#: 快照读取的重试次数与退避间隔。杀毒软件扫描、备份工具和资源管理器预览都会短暂
#: 独占 ui_settings.json；这种冲突通常几十毫秒就结束，退避重试比直接判定「快照没
#: 了」划算得多——后者会让恢复逻辑拿残缺的 QSettings 覆盖掉唯一完好的一份。
_SNAPSHOT_READ_ATTEMPTS = 3
_SNAPSHOT_READ_RETRY_DELAY_SEC = 0.05
#: 「损坏快照」备份的保留个数上限（.before_invalid 及其 _1.._N）。
_MAX_INVALID_SNAPSHOT_BACKUPS = 5
#: PyQt5 的 Qt 枚举是裸 int，没有 PySide6 那个 `.name`（Python enum 才有）。这张表只
#: 服务报错文案：查不到就退回数值，别让诊断信息自己抛 AttributeError 把真正的 OSError
#: 盖掉——尤其这条路径只在写注册表已经失败时才走，那时最不该再多一个假死因。
_QSETTINGS_STATUS_NAMES = {
    int(QSettings.Status.NoError): "NoError",
    int(QSettings.Status.AccessError): "AccessError",
    int(QSettings.Status.FormatError): "FormatError",
}


def clear_user_settings_cache() -> None:
    """丢弃 `load()` 的进程内缓存；供测试与「绕过本模块改了 QSettings」的场合使用。"""
    with _SETTINGS_LOCK:
        _LOAD_CACHE.clear()


class SnapshotUnavailableError(OSError):
    """快照暂时读不到（被占用、权限被拒），而不是确定不存在。

    这两种情况必须分开：确定不存在时只剩 QSettings 一份数据，只能以它为准；
    暂时读不到时快照很可能完好无损，此时任何一侧的写入都可能把用户配置抹掉，
    所以宁可让本次操作带着明确错误失败。
    """


#: 「续译遇到配置变化」的三种处置。默认每次询问；用户选定后不再打断。
RESUME_CONFIG_CHANGE_ASK = "ask"
RESUME_CONFIG_CHANGE_CONTINUE = "continue"
RESUME_CONFIG_CHANGE_RETRANSLATE = "retranslate"
WINUI_BACKGROUND_MODES = ("legacy", "image", "mica", "acrylic")
RESUME_CONFIG_CHANGE_CHOICES = (
    RESUME_CONFIG_CHANGE_ASK,
    RESUME_CONFIG_CHANGE_CONTINUE,
    RESUME_CONFIG_CHANGE_RETRANSLATE,
)


#: 已退休的设置键。留在 QSettings 里会一直被读回并写进
#: ui_settings.json 快照，看得见却改不动，所以在归一化时统一清掉。
_RETIRED_KEYS = (
    "window_reading_surface_protected",
    "dictionary_directory",
    "dictionary_id",
    "context_dictionary_warning_enabled",
    "reference_names_enabled",
    "use_context_analysis",
    # 旧键只切换稳定提示词布局；现在缓存友好布局始终默认生效。
    "compact_system_prompt",
    "overlong_enabled",
    "overlong_chars",
    "overlong_prompt_limit",
)


def _flatten_keys(values: Mapping[str, Any], prefix: str = "") -> set[str]:
    """Return every QSettings key path a nested mapping would write."""
    keys: set[str] = set()
    for key, value in values.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping):
            keys |= _flatten_keys(value, f"{path}/")
        else:
            keys.add(path)
    return keys


def _settings_digest(data: Mapping[str, Any]) -> str:
    """Return a canonical digest of one complete, normalized settings mapping.

    键排序 + 紧凑分隔符：同一份设置在任何一次运行里都得到同一个串，否则摘要
    比对会因为字典序不同而永远不相等，事务恢复就退化成「每次都回滚」。
    """
    canonical = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: 只在 raw 层做的键改名：`旧键 -> 新键`，按 schema 分组。
#:
#: 必须发生在 `_merge(default_user_settings(), raw)` **之前**。默认值一旦并进来，
#: 新键就总是存在，DTO 里那句「新键缺失时读旧键」再也不会命中，用户在旧版本里
#: 明确关掉的开关会被默认值悄悄打开（N-15）。
_RAW_RENAMES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("online_video",), "auto_switch_to_whisper", "auto_switch_to_result_page"),
)


def _migrate_raw_settings(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Migrate raw settings before current defaults are merged in."""
    migrated = copy.deepcopy(dict(raw))
    if ("window_background_enabled" not in migrated
            and ("window_transparency_enabled" in migrated or "window_background_image_path" in migrated)):
        migrated["window_background_enabled"] = (
            migrated.get("window_transparency_enabled") is True
            or (isinstance(migrated.get("window_background_image_path"), str)
                and Path(migrated["window_background_image_path"]).is_absolute()
                and "\x00" not in migrated["window_background_image_path"])
        )
    migrated.pop("window_transparency_enabled", None)
    if "window_tab_opacity" in migrated:
        migrated.setdefault("window_control_opacity", migrated.pop("window_tab_opacity"))
    try:
        palette_version = int(migrated.get("accent_palette_version", 0))
    except (TypeError, ValueError, OverflowError):
        palette_version = 0
    # Preserve the current light preference when collapsing the former pair.
    # Palette v0 still needs its historical correction exactly once.
    if palette_version < ACCENT_PALETTE_VERSION and "accent_color_light" in migrated:
        migrated["accent_color"] = migrated["accent_color_light"]
    if palette_version < 1 and "accent_color" in migrated:
        value = normalize_accent_color(migrated["accent_color"])
        migrated["accent_color"] = next(
            (preset.color for old, preset in zip(LEGACY_ACCENT_COLORS, BASIC_ACCENT_COLORS)
             if old == value), value,
        )
    migrated.pop("accent_color_light", None)
    migrated.pop("accent_color_dark", None)
    migrated["accent_palette_version"] = ACCENT_PALETTE_VERSION
    for path, old_key, new_key in _RAW_RENAMES:
        section: Any = migrated
        for name in path:
            section = section.get(name) if isinstance(section, dict) else None
            if section is None:
                break
        if not isinstance(section, dict) or old_key not in section:
            continue
        legacy_value = section.pop(old_key)
        section.setdefault(new_key, legacy_value)

    try:
        threshold_version = int(
            migrated.get("duplicate_threshold_defaults_version", 0)
        )
    except (TypeError, ValueError, OverflowError):
        threshold_version = 0
    if threshold_version < _DUPLICATE_THRESHOLD_DEFAULTS_VERSION:
        if migrated.get("duplicate_subtitle_threshold") in (5, "5"):
            migrated["duplicate_subtitle_threshold"] = 10
        whisper = migrated.get("whisper_transcribe")
        if isinstance(whisper, dict) and whisper.get(
            "duplicate_warning_threshold"
        ) in (5, "5"):
            whisper["duplicate_warning_threshold"] = 10
        migrated[
            "duplicate_threshold_defaults_version"
        ] = _DUPLICATE_THRESHOLD_DEFAULTS_VERSION
    return migrated


def default_user_settings() -> dict[str, Any]:
    """Return the complete default desktop settings schema."""
    return {
        "source_lang": "English",
        "target_lang": "Simplified Chinese",
        "batch_mode_index": 2,
        "batch_limit": 25,
        "batch_thread_count": 2,
        "context_size": 4,
        "force_json": True,
        "auto_retry": True,
        "translate_filename": True,
        "remove_terminal_period": True,
        "low_cost_mode": True,
        "target_visual_chars": 18,
        "hard_max_visual_chars": 22,
        "glossary_mode": GLOSSARY_MODE_PRE_PROMPT_POST,
        # 字段替换提示词相似度筛选。
        "glossary_prompt_force_all": False,
        "glossary_prompt_similarity": 0.50,
        "glossary_prompt_min_matching_chars": 5,
        # 专有名词提示词筛选独立于字段替换；仅控制提示词准入。
        "proper_noun_prompt_force_all": False,
        "proper_noun_prompt_similarity": 0.50,
        "proper_noun_prompt_min_matching_chars": 5,
        "preserve_model_linebreaks": False,
        "context_revision": "force_all",
        "skip_duplicate_subtitles": True,
        "duplicate_subtitle_threshold": 10,
        "duplicate_threshold_defaults_version": _DUPLICATE_THRESHOLD_DEFAULTS_VERSION,
        "use_glossary": True,
        "use_proper_nouns": True,
        "current_term_preset_id": "default",
        # 续译时发现「文档里的已有译文来自另一套配置」该怎么办。
        # ask=每次询问 / continue=总是继续（混用）/ retranslate=先重译整篇。
        "resume_config_change": RESUME_CONFIG_CHANGE_ASK,
        # 本次翻译运行开始时冻结；关闭只停用新续译保存，不清除已有会话。
        "translation_resume_enabled": True,
        # 参与拼写检查的 Hunspell 词典。默认只有一套：每多一套，词典加载和求
        # 拼写建议的耗时就多一份，纯 Python 的 spylls 扛不住无脑全开。
        "spell_dictionary_ids": ["en_US"],
        "batch_output_dir": "",
        "batch_auto_export": True,
        "batch_pack_export": True,
        # 预览表的纯外观参数：只改看到的样子，不进任何导出结果。
        "preview_visible_lines": 3,
        "preview_font_size": 13,
        "theme": "light",
        "accent_color": DEFAULT_ACCENT_COLOR,
        "accent_palette_version": ACCENT_PALETTE_VERSION,
        "font_bold": False,
        "reduce_motion": False,
        "window_background_enabled": True,
        "window_background_opacity": 50,
        "window_surface_opacity": 70,
        "window_control_opacity": 70,
        "window_background_blur_radius": 24,
        "window_popup_blur_radius": 24,
        "window_popup_opacity": 85,
        "window_background_image_path": "",
        # WinUI only: legacy | image | mica | acrylic. Qt ignores it and keeps it through its saves.
        "winui_background_mode": "legacy",
        "whisper_transcribe": {
            **default_params_block(),
            "output": "",
            "backend": "auto",
            "auto_import": {
                "folder": "",
                "trigger_mode": 2,
                "interval_sec": 30,
            },
            "auto_translate_results": True,
            "duplicate_warning_enabled": True,
            "duplicate_warning_threshold": 10,
        },
        "speech_backends": default_speech_settings(),
        "video_form": {
            "title_template": "",
            "description_template": "",
            # 命名标签组：在视频表单页制作，在 B 站投稿页使用。每组一条 JSON
            # 字符串，理由见 ``subforge_app.tag_groups.tag_groups_to_mapping``。
            "tag_groups": [],
        },
        "online_video": online_video_settings_to_mapping(DEFAULT_ONLINE_VIDEO_SETTINGS),
        "bili_upload": upload_settings_to_mapping(DEFAULT_UPLOAD_SETTINGS),
        # Kept outside ``bili_upload`` because UploadSettings deliberately
        # normalizes unknown keys away.  These are UI auto-trigger preferences,
        # not reusable upload defaults.
        "bili_recommendations": {
            # WinUI automatic title suggestions require an explicit opt-in.
            "auto_title": False,
            "auto_category": True,
            "auto_tags": True,
            "compact_prompt": True,
        },
        # 全局组件覆盖只保存用户明确选择的路径。功能专用的旧设置（如
        # online_video.ffmpeg_path）仍优先于它，不能因为升级被静默扩大作用域。
        "component_overrides": {},
        "component_updates": {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        },
    }


def _merge(defaults: dict[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(defaults)
    for key, value in values.items():
        default_value = merged.get(key)
        if isinstance(default_value, dict):
            if isinstance(value, Mapping):
                merged[key] = _merge(default_value, value)
        elif key in {
            "window_background_opacity", "window_surface_opacity", "window_control_opacity",
            "window_background_blur_radius", "window_background_image_path",
            "window_popup_blur_radius", "window_popup_opacity",
        }:
            # Validate external values before generic scalar coercion (bool is int).
            merged[key] = copy.deepcopy(value)
        elif key in {"translation_resume_enabled", "window_background_enabled",
                     "reduce_motion"}:
            merged[key] = value if isinstance(value, bool) else default_value
        else:
            merged[key] = _coerce(value, default_value)
    return merged


def _merge_missing(
    current: Mapping[str, Any], legacy: Mapping[str, Any]
) -> dict[str, Any]:
    merged = copy.deepcopy(dict(current))
    for key, value in legacy.items():
        if key not in merged:
            merged[key] = copy.deepcopy(value)
        elif isinstance(merged[key], Mapping) and isinstance(value, Mapping):
            merged[key] = _merge_missing(merged[key], value)
    return merged


def _coerce(value: Any, default: Any) -> Any:
    """Restore QSettings scalar values to the application's schema types."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes"}:
                return True
            if normalized in {"false", "0", "no"}:
                return False
            return default
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        return default
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(default, list):
        if isinstance(value, (list, tuple)):
            return list(value)
        # QSettings 的部分后端会把单元素列表读回成裸字符串。丢掉它等于把用户
        # 「只勾了一项」的选择静默换成默认值，所以按一个元素还原回去。
        if isinstance(value, str) and value.strip():
            return [value]
        return copy.deepcopy(default)
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    return copy.deepcopy(value)


def _normalize_complete_settings(data: dict[str, Any]) -> dict[str, Any]:
    data["accent_color"] = normalize_accent_color(data.get("accent_color"))
    for key, default in (
        ("window_background_opacity", 50), ("window_surface_opacity", 70),
        ("window_control_opacity", 70),
        ("window_popup_opacity", 85),
    ):
        opacity = data.get(key)
        if (isinstance(opacity, bool) or not isinstance(opacity, (int, float))
                or (isinstance(opacity, float) and not math.isfinite(opacity))):
            opacity = default
        data[key] = int(max(0, min(100, opacity)))
    radius = data.get("window_background_blur_radius")
    if (isinstance(radius, bool) or not isinstance(radius, (int, float))
            or (isinstance(radius, float) and not math.isfinite(radius))):
        radius = 24
    data["window_background_blur_radius"] = int(max(0, min(64, radius)))
    radius = data.get("window_popup_blur_radius")
    if (isinstance(radius, bool) or not isinstance(radius, (int, float))
            or (isinstance(radius, float) and not math.isfinite(radius))):
        radius = 24
    data["window_popup_blur_radius"] = int(max(0, min(64, radius)))
    image_path = data.get("window_background_image_path")
    data["window_background_image_path"] = (
        image_path if isinstance(image_path, str) and Path(image_path).is_absolute()
        and "\x00" not in image_path else ""
    )
    if not isinstance(data.get("window_background_enabled"), bool):
        data["window_background_enabled"] = True
    if data.get("winui_background_mode") not in WINUI_BACKGROUND_MODES:
        data["winui_background_mode"] = "legacy"
    if not isinstance(data.get("translation_resume_enabled"), bool):
        data["translation_resume_enabled"] = True
    for key in _RETIRED_KEYS:
        data.pop(key, None)
    # 四种旧模式合并为三种；两个"提示词 + 后处理"模式迁移后都关闭强制全量注入。
    raw_mode = data.get("glossary_mode")
    if raw_mode not in GLOSSARY_MODES:
        data["glossary_mode"] = migrate_glossary_mode(raw_mode)
        data["glossary_prompt_force_all"] = False
    similarity = data.get("glossary_prompt_similarity")
    if isinstance(similarity, (int, float)):
        # 相似度是比例；把越界值夹回 [0, 1] 而不是让匹配阶段拿到无意义的阈值。
        data["glossary_prompt_similarity"] = min(1.0, max(0.0, float(similarity)))
    min_chars = data.get("glossary_prompt_min_matching_chars")
    if isinstance(min_chars, int):
        data["glossary_prompt_min_matching_chars"] = max(0, min_chars)

    proper_noun_similarity = data.get("proper_noun_prompt_similarity")
    if isinstance(proper_noun_similarity, (int, float)) and not isinstance(
        proper_noun_similarity, bool
    ):
        data["proper_noun_prompt_similarity"] = min(
            1.0, max(0.0, float(proper_noun_similarity))
        )
    else:
        data["proper_noun_prompt_similarity"] = 0.50
    proper_noun_min_chars = data.get("proper_noun_prompt_min_matching_chars")
    if isinstance(proper_noun_min_chars, int) and not isinstance(
        proper_noun_min_chars, bool
    ):
        data["proper_noun_prompt_min_matching_chars"] = min(
            50, max(0, proper_noun_min_chars)
        )
    else:
        data["proper_noun_prompt_min_matching_chars"] = 5

    duplicate_threshold = data.get("duplicate_subtitle_threshold")
    if isinstance(duplicate_threshold, int) and not isinstance(
        duplicate_threshold, bool
    ):
        data["duplicate_subtitle_threshold"] = min(1000, max(1, duplicate_threshold))
    else:
        data["duplicate_subtitle_threshold"] = 10

    threshold_version = data.get("duplicate_threshold_defaults_version")
    data["duplicate_threshold_defaults_version"] = (
        max(_DUPLICATE_THRESHOLD_DEFAULTS_VERSION, threshold_version)
        if isinstance(threshold_version, int) and not isinstance(threshold_version, bool)
        else _DUPLICATE_THRESHOLD_DEFAULTS_VERSION
    )

    # 存坏了退回「每次询问」：未知取值绝不能被当成「总是继续」而悄悄混用配置。
    if data.get("resume_config_change") not in RESUME_CONFIG_CHANGE_CHOICES:
        data["resume_config_change"] = RESUME_CONFIG_CHANGE_ASK

    # 空列表等于「一套词典都不加载」，那是悄悄关掉拼写检查而不是一个可选配置；
    # 存坏了就退回默认的一套，不让它变成查不出原因的"什么错都报不出来"。
    raw_dictionary_ids = data.get("spell_dictionary_ids")
    if isinstance(raw_dictionary_ids, str):
        raw_dictionary_ids = [raw_dictionary_ids]
    if not isinstance(raw_dictionary_ids, (list, tuple)):
        raw_dictionary_ids = []
    dictionary_ids: list[str] = []
    for value in raw_dictionary_ids:
        text = str(value).strip()
        if text and text not in dictionary_ids:
            dictionary_ids.append(text)
    data["spell_dictionary_ids"] = dictionary_ids or list(
        default_user_settings()["spell_dictionary_ids"]
    )

    data.pop("components", None)

    raw_overrides = data.get("component_overrides")
    normalized_overrides: dict[str, str] = {}
    if isinstance(raw_overrides, Mapping):
        for component_id, value in raw_overrides.items():
            # Component IDs are catalog-owned strings.  Preserve an explicitly
            # entered path even when it no longer exists so resolution can report
            # that error rather than silently running a different executable.
            if not isinstance(component_id, str) or not component_id.strip():
                continue
            if isinstance(value, str) and value.strip():
                normalized_overrides[component_id.strip()] = value.strip()
    data["component_overrides"] = normalized_overrides

    component_updates = data.get("component_updates")
    if not isinstance(component_updates, dict):
        component_updates = {}
        data["component_updates"] = component_updates
    default_component_updates = default_user_settings()["component_updates"]
    enabled = component_updates.get("auto_check_enabled")
    component_updates["auto_check_enabled"] = (
        enabled
        if isinstance(enabled, bool)
        else default_component_updates["auto_check_enabled"]
    )
    interval = component_updates.get("interval_hours")
    try:
        normalized_interval = int(interval)
    except (TypeError, ValueError):
        normalized_interval = default_component_updates["interval_hours"]
    if isinstance(interval, bool):
        normalized_interval = default_component_updates["interval_hours"]
    component_updates["interval_hours"] = min(168, max(1, normalized_interval))
    for key in ("last_attempt_at", "last_success_at"):
        value = component_updates.get(key)
        if isinstance(value, bool):
            component_updates[key] = 0.0
            continue
        try:
            timestamp = float(value)
        except (TypeError, ValueError, OverflowError):
            component_updates[key] = 0.0
            continue
        component_updates[key] = (
            timestamp if math.isfinite(timestamp) and timestamp >= 0 else 0.0
        )

    online_video = data.get("online_video")
    if isinstance(online_video, dict):
        # Round-trip the section through its own DTO so the stored shape is
        # exactly what the schema can express: retired keys left behind by an
        # older build (``download_dir``, ``auto_transcribe``) are dropped here
        # instead of lingering in QSettings and the ui_settings.json snapshot
        # forever, readable but unwritable.
        data["online_video"] = online_video_settings_to_mapping(
            online_video_settings_from_mapping(online_video)
        )
    video_form = data.get("video_form")
    if isinstance(video_form, dict):
        # 脏的标签组条目在这里就被丢掉，不传播到页面：读回一遍再写回存储形态。
        video_form["tag_groups"] = tag_groups_to_mapping(
            load_tag_groups(video_form.get("tag_groups"))
        )
    bili_upload = data.get("bili_upload")
    if isinstance(bili_upload, dict):
        data["bili_upload"] = upload_settings_to_mapping(
            load_upload_settings(bili_upload)
        )
    recommendations = data.get("bili_recommendations")
    defaults = default_user_settings()["bili_recommendations"]
    if not isinstance(recommendations, dict):
        recommendations = {}
    data["bili_recommendations"] = {
        "auto_title": (
            recommendations.get("auto_title")
            if isinstance(recommendations.get("auto_title"), bool)
            else defaults["auto_title"]
        ),
        "auto_category": (
            recommendations.get("auto_category")
            if isinstance(recommendations.get("auto_category"), bool)
            else defaults["auto_category"]
        ),
        "auto_tags": (
            recommendations.get("auto_tags")
            if isinstance(recommendations.get("auto_tags"), bool)
            else defaults["auto_tags"]
        ),
        "compact_prompt": (
            recommendations.get("compact_prompt")
            if isinstance(recommendations.get("compact_prompt"), bool)
            else defaults["compact_prompt"]
        ),
    }
    data["speech_backends"] = normalize_speech_settings(data.get("speech_backends"))
    whisper = data.get("whisper_transcribe")
    if not isinstance(whisper, dict):
        return data
    normalized = load_params({"whisper_transcribe": whisper})
    for section, values in normalized.items():
        whisper[section] = values
    warning_threshold = whisper.get("duplicate_warning_threshold", 10)
    if isinstance(warning_threshold, int) and not isinstance(warning_threshold, bool):
        whisper["duplicate_warning_threshold"] = min(
            1000, max(1, warning_threshold)
        )
    else:
        whisper["duplicate_warning_threshold"] = 10
    return data


class UserSettingsStore:
    """Own the application's native user-settings schema and legacy import."""

    def __init__(
        self,
        legacy_path: Path | None = None,
        online_video_legacy_path: Path | None = None,
    ) -> None:
        self._legacy_path = legacy_path or _LEGACY_SETTINGS_PATH
        self._online_video_legacy_path = (
            online_video_legacy_path or _LEGACY_ONLINE_VIDEO_SETTINGS_PATH
        )
        self._settings = QSettings(_QSETTINGS_ORG, _QSETTINGS_APP)
        #: 本实例是否已亲自了结过一次待恢复的回滚。恢复成功但清标记失败时，磁盘
        #: 上的标记还写着 rollback，可两侧其实已经一致；没有这个内存旁证，提交
        #: 守卫会把一次成功的恢复挡成失败。
        self._rollback_resolved = False

    @contextlib.contextmanager
    def _invalidating_cache(self):
        """写入入口的护栏：进来先清缓存，出去（含抛异常）再清一次。

        进来时清，是因为写入路径自己也会 `_read_mapping` 读现状，那一份必须是
        注册表里的真东西。出去时再清一次，是为了兜住失败：`save()` 中途抛错会
        触发回滚，此刻磁盘上是什么状态由回滚结果决定，缓存里任何一份副本都不
        可信。宁可下一次 load() 多读一遍注册表。
        """
        _LOAD_CACHE.clear()
        try:
            yield
        finally:
            _LOAD_CACHE.clear()

    def _cache_key(self) -> tuple:
        """标识「这份存储」的所有东西。

        QSettings 的 organization/application 也要进键：测试夹具会把它们改到隔离
        的命名空间，只按路径做键的话，换了命名空间还会读到上一份缓存。
        """
        return (
            _QSETTINGS_ORG,
            _QSETTINGS_APP,
            str(self._legacy_path),
            str(self._online_video_legacy_path),
        )

    def load(self) -> dict[str, Any]:
        with _SETTINGS_LOCK:
            cached = _LOAD_CACHE.get(self._cache_key())
            if cached is not None:
                # 深拷贝再交出去：调用方普遍就地改完再 save()（`_save_ui_settings`
                # 就是这么写的），交出缓存本体会让它连带被改掉。
                return copy.deepcopy(cached)
            return self._load_uncached()

    def _load_uncached(self) -> dict[str, Any]:
        with _SETTINGS_LOCK:
            self._import_legacy_settings_once()
            self._import_online_video_settings_once()
            interrupted = self._resolve_interrupted_transaction()
            restored = self._restore_native_from_snapshot_if_lost()
            raw = _merge(default_user_settings(), self._read_settings_group())
            data = _normalize_complete_settings(raw)
            self._commit_complete_settings(
                data, recover_snapshot=interrupted or restored
            )
            # 只有走完整条路（含可能发生的旧版导入、事务恢复、快照重建）之后
            # 才进缓存：此刻 QSettings、快照和 data 三者已经一致。
            _LOAD_CACHE[self._cache_key()] = copy.deepcopy(data)
            return data

    def save(self, data: Mapping[str, Any]) -> None:
        with _SETTINGS_LOCK, self._invalidating_cache():
            # 每个写入入口都必须先了结上一次被中断的事务，否则会把残缺状态
            # 当成现状写死，并抹掉唯一的恢复线索。
            interrupted = self._resolve_interrupted_transaction()
            # 三个写入入口的口径必须一致：QSettings 整组丢失时先用快照重建，
            # 否则这次写入会拿"默认值 + 调用方传的字段"覆盖掉仅存的快照，
            # 用户配置不可逆丢失且没有任何提示。
            restored = self._restore_native_from_snapshot_if_lost()
            base = default_user_settings()
            if restored:
                # 只有刚被重建时才以原生存储为底：正常路径上 save() 的语义仍然是
                # "调用方给的就是完整结构"，不额外把旧值粘回来。
                base = _merge(base, self._read_settings_group())
            complete = _normalize_complete_settings(
                _merge(base, _migrate_raw_settings(data))
            )
            self._commit_complete_settings(
                complete, recover_snapshot=interrupted or restored
            )

    def update_section(self, section: str, data: Mapping[str, Any]) -> None:
        """整段覆盖 ``section``。

        ``section`` 必须是 schema 里真实存在的**字典**槽位。写错名字或写到标量
        槽位（如 ``theme``）不是可以静默接受的输入：前者会在快照与注册表里留下
        一个永不被清理的未知节点，后者会让 ``_coerce`` 在下次 load() 时把该槽位
        救回默认值，用户原本的取值就这样被无声吞掉。
        """
        with _SETTINGS_LOCK, self._invalidating_cache():
            section_default = default_user_settings().get(section)
            if not isinstance(section_default, dict):
                raise ValueError(
                    f"未知或非字典的设置分组: {section!r}"
                )
            self._import_legacy_settings_once()
            self._import_online_video_settings_once()
            # 必须在读取设置组之前恢复：否则读到的是被中断事务打残的内容，
            # 合并默认值后会把用户设置永久覆盖掉。
            interrupted = self._resolve_interrupted_transaction()
            restored = self._restore_native_from_snapshot_if_lost()
            complete_section = _merge(section_default, data)
            complete = _merge(default_user_settings(), self._read_settings_group())
            complete[section] = complete_section
            complete = _normalize_complete_settings(complete)
            self._commit_complete_settings(
                complete, recover_snapshot=interrupted or restored
            )

    def _import_legacy_settings_once(self) -> None:
        self._settings.beginGroup(_MIGRATION_GROUP)
        imported_version = self._settings.value("legacy_import_version", 0, int)
        self._settings.endGroup()
        if imported_version >= _LEGACY_IMPORT_VERSION:
            return

        legacy_data: dict[str, Any] = {}
        try:
            loaded = json.loads(self._legacy_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                legacy_data = loaded
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass

        if legacy_data:
            current = self._read_mapping(_SETTINGS_GROUP)
            self._settings.remove(_SETTINGS_GROUP)
            self._write_mapping(_SETTINGS_GROUP, _merge_missing(current, legacy_data))
        self._settings.beginGroup(_MIGRATION_GROUP)
        self._settings.setValue("legacy_import_version", _LEGACY_IMPORT_VERSION)
        self._settings.endGroup()
        self._sync_native()

    def _import_online_video_settings_once(self) -> None:
        self._settings.beginGroup(_MIGRATION_GROUP)
        imported_version = self._settings.value("online_video_import_version", 0, int)
        self._settings.endGroup()
        if imported_version >= _ONLINE_VIDEO_IMPORT_VERSION:
            return

        legacy_data: dict[str, Any] = {}
        if self._online_video_legacy_path.exists():
            # 读不了 / 不是对象时**故意**直接返回而不置迁移标记：损坏的旧配置随时
            # 可能被用户修好，置了标记就再也不会被导入了。代价只是每次 load() 多
            # 读一次这个小文件，换来的是「修好就能生效」。
            # 该口径由 tests/test_user_settings.py::
            # test_invalid_online_video_legacy_file_is_not_marked_as_migrated 锁定。
            try:
                loaded = json.loads(
                    self._online_video_legacy_path.read_text(encoding="utf-8-sig")
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return
            if not isinstance(loaded, dict):
                return
            legacy_data = loaded

        if legacy_data:
            existing = self._read_mapping(f"{_SETTINGS_GROUP}/online_video")
            normalized = online_video_settings_to_mapping(
                online_video_settings_from_mapping(legacy_data)
            )
            for key in normalized.keys() & legacy_data.keys():
                if key not in existing:
                    existing[key] = normalized[key]
            if legacy_data.get("cookies_path"):
                if "auth_source" not in existing:
                    existing["auth_source"] = normalized["auth_source"]
                if "auth_file_path" not in existing:
                    existing["auth_file_path"] = normalized["auth_file_path"]
            if existing:
                self._write_mapping(f"{_SETTINGS_GROUP}/online_video", existing)

        self._settings.beginGroup(_MIGRATION_GROUP)
        self._settings.setValue(
            "online_video_import_version", _ONLINE_VIDEO_IMPORT_VERSION
        )
        self._settings.endGroup()
        self._sync_native()

    def _commit_complete_settings(
        self, data: Mapping[str, Any], *, recover_snapshot: bool = False
    ) -> None:
        """Commit native settings and their complete snapshot as one transaction.

        ``recover_snapshot`` forces the write path so an interrupted previous
        transaction is rewritten consistently on both sides.
        """
        if (
            not self._rollback_resolved
            and self._transaction_stage() == _TRANSACTION_STAGE_ROLLBACK
        ):
            # 守卫：未了结的回滚意味着 QSettings 可能是残缺的，此时提交会把
            # 残缺状态写进快照并抹掉恢复线索。调用方必须先跑恢复。
            raise OSError(
                "Refusing to commit settings while an interrupted rollback is "
                "unresolved; transaction recovery must run first"
            )
        serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        snapshot_matches = False
        invalid_snapshot = False
        try:
            # utf-8-sig 与 _read_snapshot_mapping 对齐：用 utf-8 读会让带 BOM 的
            # 快照（记事本等编辑器的默认存法）在这里解析失败并被判为「损坏」，
            # 每次 load() 都留下一份 .before_invalid 备份，而那份快照其实可读。
            current = self._legacy_path.read_text(encoding="utf-8-sig")
            if current == serialized:
                snapshot_matches = True
            elif not isinstance(json.loads(current), dict):
                invalid_snapshot = True
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            invalid_snapshot = True
        except OSError:
            pass

        old_group = self._read_settings_group()
        # 直接比 old_group 与 data 恒不相等：Windows 注册表后端把 bool/float 读回
        # 成 'true'/'0.5' 这样的字符串，于是这段「两侧都没变就跳过」是死代码，
        # 每次 load() 都白跑一遍临时文件 + os.replace + 事务标记 + 整组重写。
        # 归一化后再比，才能真的跳过无变更的提交。
        native_matches = self._native_complete(old_group) == data
        if native_matches and snapshot_matches and not recover_snapshot:
            self._check_native_status()
            return

        self._legacy_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._legacy_path.parent,
                prefix=f".{self._legacy_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(serialized)
                temporary_path = Path(temporary.name)
            if invalid_snapshot:
                self._backup_invalid_snapshot()

            # 标记里带上目标摘要：下次启动才分得清「组已经写完，只差换快照」和
            # 「组写到一半就没了」。
            self._set_transaction_stage(
                _TRANSACTION_STAGE_COMMIT, digest=_settings_digest(data)
            )
            try:
                self._replace_group(_SETTINGS_GROUP, data)
                self._sync_native()
                snapshot_mode: int | None = None
                if os.name == "nt":
                    try:
                        snapshot_mode = self._legacy_path.stat().st_mode
                    except FileNotFoundError:
                        pass
                    if snapshot_mode is not None and not snapshot_mode & stat.S_IWRITE:
                        os.chmod(self._legacy_path, snapshot_mode | stat.S_IWRITE)
                try:
                    os.replace(temporary_path, self._legacy_path)
                except Exception:
                    if (
                        snapshot_mode is not None
                        and not snapshot_mode & stat.S_IWRITE
                        and self._legacy_path.exists()
                    ):
                        with contextlib.suppress(OSError):
                            os.chmod(self._legacy_path, snapshot_mode)
                    raise
            except Exception:
                self._rollback_settings_group(old_group)
                raise
            # 快照已经替换成功，提交完成。清标记失败只影响下次启动多校验一次，
            # 绝不能把一次已生效的保存报成失败。
            try:
                self._set_transaction_stage(None)
            except OSError:
                _LOGGER.warning(
                    "设置已提交，但事务标记未能清除；下次启动会重新校验双写一致性",
                    exc_info=True,
                )
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _rollback_settings_group(self, old_group: Mapping[str, Any]) -> None:
        """Restore the settings group, keeping the marker unless it fully succeeds."""
        # 又出现了一次尚未了结的回滚，之前的「已了结」旁证就此作废。
        self._rollback_resolved = False
        try:
            # 先把权威切到快照一侧：此刻快照文件仍是事务前的完整状态，
            # 万一还原过程再次失败，下次 load() 才知道该从快照重建。
            self._set_transaction_stage(_TRANSACTION_STAGE_ROLLBACK)
        except OSError:
            _LOGGER.warning("未能标记回滚阶段，将按提交阶段恢复", exc_info=True)
        try:
            self._replace_group(_SETTINGS_GROUP, old_group)
            self._settings.sync()
            self._check_native_status()
        except Exception:
            # 保留事务标记，交给下次 load() 从快照恢复；不覆盖触发回滚的原始异常。
            _LOGGER.warning(
                "设置回滚未能完成，事务标记保留，下次启动将从快照恢复", exc_info=True
            )
            return
        try:
            self._set_transaction_stage(None)
        except OSError:
            # 标记残留只会让下次从快照重建一次同样的旧状态，结果一致。
            _LOGGER.warning("回滚已完成，但事务标记未能清除", exc_info=True)

    def _resolve_interrupted_transaction(self) -> bool:
        """Settle any interrupted double write; report whether one was pending.

        每个读写入口（load/save/update_section）都要在做别的事之前调用它，
        调用方拿返回值强制重写双写，让两侧重新一致。
        """
        stage = self._transaction_stage()
        if stage is None:
            return False
        self._recover_interrupted_transaction(stage)
        return True

    def _recover_interrupted_transaction(self, stage: str) -> None:
        """Repair a double write that a crash or a failed rollback left in progress."""
        current = self._read_settings_group()
        if stage != _TRANSACTION_STAGE_ROLLBACK and current:
            expected = self._transaction_digest()
            if not expected:
                # 旧版本（以及只写过布尔标记的更老版本）没有目标摘要可比。此时
                # 「非空即完整」是唯一还能用的判据，保持原有的向前完成语义。
                return
            if _settings_digest(self._native_complete(current)) == expected:
                # 提交只差最后的快照替换，QSettings 确实已是目标状态，向前完成。
                return
            # 非空但不是目标：整组覆盖写到一半进程就没了，留下的是新旧混合的
            # 残缺组。它绝不能被当成提交结果去覆盖那份仍然完整的旧快照。
            _LOGGER.warning(
                "设置提交被中断且原生组与目标摘要不符，改从 ui_settings.json 快照回滚"
            )
        # 快照只是暂时读不到时这里会抛 SnapshotUnavailableError：两侧一律不动，
        # 让调用方带着明确错误失败。宁可这次起不来，也不能拿残缺的 QSettings
        # 把那份很可能完好的快照覆盖掉——那是不可逆的数据丢失。
        snapshot = self._read_snapshot_mapping()
        if snapshot is None:
            # 快照确实不存在或内容已不可用：只剩 QSettings 里幸存的内容。必须解开
            # 提交守卫，否则它会把设置存储永久锁死，谁也再存不进去。
            if stage == _TRANSACTION_STAGE_ROLLBACK:
                _LOGGER.warning(
                    "回滚待恢复，但快照已不存在；改以 QSettings 现有内容为准了结"
                )
                try:
                    # 清标记而不是降级成 commit：这一步的唯一目的就是解开守卫，
                    # 而 commit 阶段本身不产生价值——它要兜的「已 sync、未 replace」
                    # 窗口，靠 _commit_complete_settings 逐字节比对快照本来就会自愈。
                    # 写 None 语义更干净，还省掉下次入口一次无谓的强制重写。
                    self._set_transaction_stage(None)
                except OSError:
                    # 磁盘上的两侧都还没动。写不进去就保留 rollback 让守卫继续拦着，
                    # 下次再试，不能让一次注册表抖动直接把启动变成崩溃。这里刻意不置
                    # _rollback_resolved：什么都没恢复，守卫本轮就该继续拦。
                    _LOGGER.warning(
                        "未能了结待恢复的回滚，事务标记保留待下次处理",
                        exc_info=True,
                    )
            return
        self._replace_group(_SETTINGS_GROUP, self._native_complete(snapshot))
        self._sync_native()
        # 两侧已重新一致，被中断的回滚到此彻底了结，守卫可以放行后续提交。
        self._rollback_resolved = True
        try:
            self._set_transaction_stage(None)
        except OSError:
            # 恢复本身已经落盘生效，清标记失败只让下次启动多校验一次；沿用提交
            # 路径的既有约定，绝不能把一次成功的恢复报成失败让 GUI 起不来。
            _LOGGER.warning(
                "已从快照恢复设置，但事务标记未能清除；下次启动会重新校验双写一致性",
                exc_info=True,
            )

    def _restore_native_from_snapshot_if_lost(self) -> bool:
        """Rebuild the emptied native store from the snapshot; report whether it ran.

        QSettings 是权威，但它整个消失是现实会发生的事：注册表被清理工具删掉、
        换机器、用户配置重建。此时旧版导入标记早已置位，`_import_legacy_settings_once`
        不会再回灌，load() 就会拿一份全默认值把快照覆盖掉——用户设置全没了，
        而且没有任何提示。快照本来就是当前配置的完整同步副本，权威侧空了就用
        它重建，绝不能反过来拿默认值把仅存的一份抹掉。

        只在设置组彻底为空时触发：非空说明权威侧还在，它照常压过快照。
        """
        if self._read_mapping(_SETTINGS_GROUP):
            return False
        snapshot = self._read_snapshot_mapping()
        if snapshot is None:
            return False
        _LOGGER.warning("原生设置为空，已从 ui_settings.json 快照重建")
        self._replace_group(_SETTINGS_GROUP, self._native_complete(snapshot))
        self._sync_native()
        return True

    def _read_snapshot_mapping(self) -> dict[str, Any] | None:
        """Return the snapshot mapping, or ``None`` when it is absent or unusable.

        只有「文件确实不存在」和「内容确实不可用（解码失败、JSON 损坏、不是
        对象、空对象）」才返回 None——这两种情况下快照里没有可救的东西。其余
        OSError 都是暂时性的占用/权限冲突，短暂退避重试后仍失败就抛
        ``SnapshotUnavailableError``，让调用方明确知道「读不到」不等于「没有」。
        """
        last_error: OSError | None = None
        for attempt in range(_SNAPSHOT_READ_ATTEMPTS):
            try:
                text = self._legacy_path.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                return None
            except UnicodeDecodeError:
                return None
            except OSError as error:
                last_error = error
                if attempt + 1 < _SNAPSHOT_READ_ATTEMPTS:
                    time.sleep(_SNAPSHOT_READ_RETRY_DELAY_SEC)
                continue
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                # 损坏的快照走 _commit_complete_settings 的 invalid_snapshot 分支
                # 备份后重建，这里当成「没有可用内容」即可。
                return None
            return value if isinstance(value, dict) and value else None
        raise SnapshotUnavailableError(
            f"Unable to read the settings snapshot at {self._legacy_path}: {last_error}"
        )

    def _transaction_stage(self) -> str | None:
        self._settings.beginGroup(_TRANSACTION_GROUP)
        stage = self._settings.value(_TRANSACTION_STAGE_KEY, "", str)
        legacy = self._settings.value(_LEGACY_TRANSACTION_PENDING_KEY, False, bool)
        self._settings.endGroup()
        text = str(stage or "").strip()
        if text:
            return (
                _TRANSACTION_STAGE_ROLLBACK
                if text == _TRANSACTION_STAGE_ROLLBACK
                else _TRANSACTION_STAGE_COMMIT
            )
        return _TRANSACTION_STAGE_COMMIT if legacy else None

    def _transaction_digest(self) -> str:
        """Return the target digest stored with a commit marker, or ``""``.

        空串同时覆盖两种情况：本次事务没写摘要（旧版本留下的标记），以及标记
        本身已被清掉。两者都退回「非空即完整」的旧判据。
        """
        self._settings.beginGroup(_TRANSACTION_GROUP)
        digest = self._settings.value(_TRANSACTION_DIGEST_KEY, "", str)
        self._settings.endGroup()
        return str(digest or "").strip()

    def _set_transaction_stage(self, stage: str | None, *, digest: str = "") -> None:
        self._settings.beginGroup(_TRANSACTION_GROUP)
        # 清除写空串而不是 remove：删掉最后一个键会让 Qt 连注册表子键一起删掉，
        # 下一次提交再重建。这种「删了又建」在 Windows 上会间歇性撞上
        # ERROR_KEY_DELETED，把随机一次保存变成 AccessError。留着键最省事。
        self._settings.setValue(_TRANSACTION_STAGE_KEY, stage or "")
        # 摘要与标记同写同清：留下一个属于上一次事务的摘要，比完全没有摘要更糟。
        self._settings.setValue(_TRANSACTION_DIGEST_KEY, digest or "")
        if stage is None:
            self._settings.remove(_LEGACY_TRANSACTION_PENDING_KEY)
        self._settings.endGroup()
        self._sync_native()

    def _backup_invalid_snapshot(self) -> None:
        if not self._legacy_path.exists():
            return
        backup_path = self._legacy_path.with_name(
            f"{self._legacy_path.stem}.before_invalid"
        )
        # 上限是必需的：没有它，任何反复出现的「损坏」判据都会无休止地堆备份。
        # 达到上限后复用最后一个名字覆盖写——最近一次的损坏内容才是有诊断价值的。
        suffix = 1
        while backup_path.exists() and suffix <= _MAX_INVALID_SNAPSHOT_BACKUPS:
            backup_path = self._legacy_path.with_name(
                f"{self._legacy_path.stem}.before_invalid_{suffix}"
            )
            suffix += 1
        backup_path.write_bytes(self._legacy_path.read_bytes())

    def _sync_native(self) -> None:
        self._settings.sync()
        self._check_native_status()

    def _check_native_status(self) -> None:
        status = self._settings.status()
        if status != QSettings.Status.NoError:
            raise OSError(
                "Unable to synchronize QSettings: "
                f"{_QSETTINGS_STATUS_NAMES.get(int(status), int(status))}"
            )

    def _read_settings_group(self) -> dict[str, Any]:
        """Read the settings group and rename retired keys before anything merges."""
        return _migrate_raw_settings(self._read_mapping(_SETTINGS_GROUP))

    def _native_complete(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """Return the complete, normalized settings a raw mapping stands for."""
        return _normalize_complete_settings(
            _merge(default_user_settings(), _migrate_raw_settings(raw))
        )

    def _read_mapping(self, group: str) -> dict[str, Any]:
        self._settings.beginGroup(group)
        values = {key: self._settings.value(key) for key in self._settings.childKeys()}
        # Native Windows QSettings encodes booleans as the strings true/false.
        # Decode only at the native boundary: JSON input remains strictly boolean.
        for key in ("translation_resume_enabled", "window_background_enabled", "window_transparency_enabled",
                    "reduce_motion"):
            value = values.get(key)
            if isinstance(value, str) and value.casefold() in {"true", "false"}:
                values[key] = value.casefold() == "true"
        for key in (
            "window_background_opacity", "window_surface_opacity", "window_control_opacity",
            "window_tab_opacity", "window_background_blur_radius",
            "window_popup_blur_radius", "window_popup_opacity",
        ):
            value = values.get(key)
            if isinstance(value, str):
                try:
                    values[key] = float(value)
                except ValueError:
                    pass
        for child in self._settings.childGroups():
            values[child] = self._read_mapping(child)
        self._settings.endGroup()
        return values

    def _replace_group(self, group: str, values: Mapping[str, Any]) -> None:
        """Overwrite a group in place, then drop leftover keys.

        先覆盖再裁剪，而不是先 remove 再写：中途失败只会留下新旧混合的完整键
        集合，绝不会像先删后写那样在失败时留下一个空组。
        """
        self._write_mapping(group, values)
        desired = _flatten_keys(values)
        self._settings.beginGroup(group)
        try:
            stale = [key for key in self._settings.allKeys() if key not in desired]
            for key in stale:
                self._settings.remove(key)
        finally:
            self._settings.endGroup()

    def _write_mapping(self, group: str, values: Mapping[str, Any]) -> None:
        self._settings.beginGroup(group)
        for key, value in values.items():
            if isinstance(value, Mapping):
                self._write_mapping(key, value)
            else:
                self._settings.setValue(key, value)
        self._settings.endGroup()


def load_user_settings() -> dict[str, Any]:
    """Load desktop settings from the native system store."""
    return UserSettingsStore().load()
