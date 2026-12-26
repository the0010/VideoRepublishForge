"""Settings intentions preserve the complete schema and one injected writer."""

from __future__ import annotations

import copy
import os
from typing import Any, Protocol

from subforge_app.frontend_bridge.protocol import ProtocolError

from .documents import integer


class SettingsStore(Protocol):
    def load(self) -> dict[str, Any]: ...
    def save(self, data: dict[str, Any]) -> None: ...


def _normalized(values: dict[str, Any]) -> dict[str, Any]:
    # These functions only transform mappings. No UserSettingsStore is
    # constructed in the synthetic host, so QSettings and snapshots stay closed.
    from subforge_app.user_settings import _merge, _normalize_complete_settings, default_user_settings

    return _normalize_complete_settings(_merge(default_user_settings(), values))


class MemorySettingsStore:
    """Synthetic-only full-schema store; never reads a native user setting."""

    def __init__(self) -> None:
        self._values = _normalized({})

    def load(self) -> dict:
        return copy.deepcopy(self._values)

    def save(self, data: dict) -> None:
        self._values = _normalized(copy.deepcopy(data))


def _merge_changes(current: dict, changes: dict) -> dict:
    merged = copy.deepcopy(current)
    for key, value in changes.items():
        if key not in current:
            raise ProtocolError("invalid_setting", "请求包含未知设置项。")
        if isinstance(current[key], dict):
            if not isinstance(value, dict):
                raise ProtocolError("invalid_setting", "设置分组必须是对象。")
            # Dynamic maps (such as component_overrides) are intentionally not
            # exposed as synthetic settings edit targets.
            merged[key] = _merge_changes(current[key], value)
        else:
            original = current[key]
            if isinstance(original, bool):
                valid = type(value) is bool
            elif isinstance(original, int):
                valid = type(value) is int
            elif isinstance(original, float):
                valid = type(value) in {int, float}
            else:
                valid = isinstance(value, type(original))
            if not valid:
                raise ProtocolError("invalid_setting", "设置值的类型与当前设置项不匹配。")
            if key == "theme" and value not in {"light", "dark", "auto"}:
                raise ProtocolError("invalid_setting", "请选择浅色、深色或跟随系统主题。")
            merged[key] = copy.deepcopy(value)
    return merged


class SettingsService:
    """Inject UserSettingsStore for isolated tests or a future production host.

    The default remains in-memory. Saving passes a complete mapping to the
    existing store transaction and returns its normalized authoritative result.
    """

    def __init__(self, store: SettingsStore | None = None) -> None:
        self.store = store if store is not None else MemorySettingsStore()
        self.memory_only = isinstance(self.store, MemorySettingsStore)
        self.revision = 0
        self._values = self.store.load()

    def get(self, payload: dict) -> dict:
        return {"revision": self.revision, "settings": copy.deepcopy(self._values), "persistence": "memory_only" if self.memory_only else "saved"}

    def update(self, payload: dict) -> dict:
        expected = integer(payload.get("expected_revision"), "expected_revision")
        if expected != self.revision:
            raise ProtocolError("revision_conflict", "设置已变化，请刷新后重新提交。", actions=("refresh",))
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ProtocolError("invalid_argument", "请提供要更新的设置项。")
        candidate = _merge_changes(self._values, changes)
        try:
            self.store.save(candidate)
            actual = self.store.load()
        except Exception as exc:
            # Never imply success or advance the revision on transaction failure.
            raise ProtocolError("settings_save_failed", "设置保存失败，请重试。", actions=("retry",)) from exc
        self._values = actual
        self.revision += 1
        return self.get({})



#: Settings the WinUI settings page may read and change. Everything else in the
#: complete settings structure (speech, online video, upload, component and window
#: preferences, ...) is never sent to the front end and is carried through every
#: save untouched by ``SettingsService._merge_changes``.
TRANSLATION_SETTING_KEYS = (
    "source_lang", "target_lang", "batch_mode_index", "batch_limit", "batch_thread_count",
    "context_size", "force_json", "auto_retry", "translate_filename", "remove_terminal_period",
    "low_cost_mode", "target_visual_chars", "hard_max_visual_chars", "preserve_model_linebreaks",
    "glossary_mode", "glossary_prompt_force_all", "glossary_prompt_similarity",
    "glossary_prompt_min_matching_chars", "proper_noun_prompt_force_all",
    "proper_noun_prompt_similarity", "proper_noun_prompt_min_matching_chars",
    "context_revision", "skip_duplicate_subtitles", "duplicate_subtitle_threshold",
    "use_glossary", "use_proper_nouns", "resume_config_change", "translation_resume_enabled",
    "batch_output_dir", "batch_auto_export", "batch_pack_export", "current_term_preset_id",
    "spell_dictionary_ids",
)
APPEARANCE_SETTING_KEYS = (
    "theme", "accent_color", "font_bold", "reduce_motion",
    "window_background_enabled", "window_background_opacity", "window_surface_opacity",
    "window_control_opacity", "window_background_blur_radius", "window_popup_blur_radius",
    "window_popup_opacity", "window_background_image_path", "winui_background_mode",
    "preview_visible_lines", "preview_font_size",
)
#: Preview density choices (label, visible lines per cell); the same table as the Qt settings page.
PREVIEW_DENSITY = (("紧凑", 2), ("标准", 3), ("宽松", 5))

_INTEGER_RANGES = {
    "batch_mode_index": (0, 2), "batch_limit": (1, 100_000), "batch_thread_count": (1, 16),
    "context_size": (0, 200), "target_visual_chars": (1, 200), "hard_max_visual_chars": (1, 200),
    "glossary_prompt_min_matching_chars": (0, 50), "proper_noun_prompt_min_matching_chars": (0, 50),
    "duplicate_subtitle_threshold": (1, 1000),
    "window_background_opacity": (0, 100), "window_surface_opacity": (0, 100),
    "window_control_opacity": (0, 100), "window_popup_opacity": (0, 100),
    "window_background_blur_radius": (0, 64), "window_popup_blur_radius": (0, 64),
    "preview_font_size": (9, 24),
}
_FLOAT_RANGES = {"glossary_prompt_similarity": (0.0, 1.0), "proper_noun_prompt_similarity": (0.0, 1.0)}
_TEXT_LIMITS = {"source_lang": 128, "target_lang": 128, "batch_output_dir": 1024,
                "accent_color": 16, "current_term_preset_id": 128, "window_background_image_path": 1024}


def _setting_choices() -> dict[str, frozenset]:
    from core.terms.prompt_policy import GLOSSARY_MODES
    from subforge_app.user_settings import RESUME_CONFIG_CHANGE_CHOICES, WINUI_BACKGROUND_MODES

    return {
        "theme": frozenset({"light", "dark", "auto"}),
        "winui_background_mode": frozenset(WINUI_BACKGROUND_MODES),
        "glossary_mode": frozenset(GLOSSARY_MODES),
        "context_revision": frozenset({"force_all", "disabled"}),
        "resume_config_change": frozenset(RESUME_CONFIG_CHANGE_CHOICES),
        "preview_visible_lines": frozenset(lines for _label, lines in PREVIEW_DENSITY),
    }


class ProductionSettingsService(SettingsService):
    """Real settings through ``UserSettingsStore`` with a restricted front-end view.

    ``get`` returns only ``view_keys``; ``update`` accepts only those keys, checks
    ranges and choices, then lets the base class merge into the *complete*
    structure and save it as one transaction.
    """

    def __init__(self, store: SettingsStore, view_keys: tuple[str, ...] | None = None) -> None:
        super().__init__(store)
        self.view_keys = tuple(view_keys or (*TRANSLATION_SETTING_KEYS, *APPEARANCE_SETTING_KEYS))
        self.memory_only = False

    def values(self) -> dict:
        """The complete authoritative settings (host-internal; never sent as is)."""
        return copy.deepcopy(self._values)

    def group(self, name: str) -> dict:
        """A copy of one complete settings group (host-internal, e.g. ``whisper_transcribe``)."""
        value = self._values.get(name)
        return copy.deepcopy(value) if isinstance(value, dict) else {}

    def update_group(self, name: str, changes: dict) -> dict:
        return self.update_groups({name: changes})[name]

    def update_groups(self, changes_by_group: dict[str, dict]) -> dict[str, dict]:
        """Deep-merge changes into several non-view groups in ONE saved transaction.

        Used by the speech and online-video domains for their own groups. It does not touch
        the settings-page revision (their keys are never part of the page's view) and the
        complete, normalized structure is always written; a failed save leaves the memory
        copy unchanged.
        """
        if not isinstance(changes_by_group, dict) or not changes_by_group:
            raise ProtocolError("invalid_setting", "设置变更必须是对象。")
        for name, changes in changes_by_group.items():
            if name not in self._values or not isinstance(self._values[name], dict):
                raise ProtocolError("invalid_setting", "未知的设置分组。")
            if not isinstance(changes, dict):
                raise ProtocolError("invalid_setting", "设置变更必须是对象。")

        def merge(target: dict, delta: dict) -> dict:
            result = copy.deepcopy(target)
            for key, value in delta.items():
                if isinstance(value, dict) and isinstance(result.get(key), dict):
                    result[key] = merge(result[key], value)
                else:
                    result[key] = copy.deepcopy(value)
            return result

        candidate = copy.deepcopy(self._values)
        for name, changes in changes_by_group.items():
            candidate[name] = merge(candidate[name], changes)
        try:
            self.store.save(candidate)
            actual = self.store.load()
        except Exception as exc:
            raise ProtocolError("settings_save_failed", "设置保存失败，请重试。", actions=("retry",)) from exc
        self._values = actual
        return {name: self.group(name) for name in changes_by_group}

    def set_values(self, changes: dict) -> None:
        """Change top-level settings on behalf of a host domain (for example the current term preset).

        Unlike :meth:`update` this is not limited to the keys the settings page shows and it takes no
        expected revision, but it saves the complete normalized structure in one transaction and advances
        the revision, so a settings page that loaded earlier is told to refresh before it saves.
        """
        if not isinstance(changes, dict) or not changes or any(key not in self._values for key in changes):
            raise ProtocolError("invalid_setting", "未知的设置项。")
        candidate = {**copy.deepcopy(self._values), **copy.deepcopy(changes)}
        try:
            self.store.save(candidate)
            actual = self.store.load()
        except Exception as exc:
            raise ProtocolError("settings_save_failed", "设置保存失败，请重试。", actions=("retry",)) from exc
        self._values = actual
        self.revision += 1

    def get(self, payload: dict) -> dict:
        from gui.appearance_presets import APPEARANCE_PRESETS
        from subforge_app.accent_colors import ACCENT_PRESETS

        view = {key: copy.deepcopy(self._values[key]) for key in self.view_keys if key in self._values}
        return {"revision": self.revision, "settings": view, "persistence": "saved",
                "view_keys": list(self.view_keys),
                "appearance_presets": [
                    {"key": item.key, "title": item.title, "description": item.description,
                     "background_opacity": item.background_opacity, "surface_opacity": item.surface_opacity,
                     "blur_radius": item.blur_radius} for item in APPEARANCE_PRESETS],
                "accent_presets": [{"name": item.name, "color": item.color} for item in ACCENT_PRESETS],
                "preview_density": [{"label": label, "lines": lines} for label, lines in PREVIEW_DENSITY]}

    def update(self, payload: dict) -> dict:
        changes = payload.get("changes")
        if isinstance(changes, dict):
            from subforge_app.accent_colors import normalize_accent_color

            changes = dict(changes)
            payload = {**payload, "changes": changes}
            choices = _setting_choices()
            for key, value in changes.items():
                if key not in self.view_keys:
                    raise ProtocolError("invalid_setting", "该设置项不能在此前端修改，请在 Qt 前端设置。")
                if key in choices and value not in choices[key]:
                    raise ProtocolError("invalid_setting", f"设置 {key} 的取值不在允许范围内。")
                if key in _INTEGER_RANGES:
                    low, high = _INTEGER_RANGES[key]
                    if type(value) is not int or not low <= value <= high:
                        raise ProtocolError("invalid_setting", f"设置 {key} 必须是 {low} 到 {high} 的整数。")
                if key in _FLOAT_RANGES:
                    low, high = _FLOAT_RANGES[key]
                    if type(value) not in {int, float} or not low <= value <= high:
                        raise ProtocolError("invalid_setting", f"设置 {key} 必须在 {low} 到 {high} 之间。")
                if key in _TEXT_LIMITS:
                    if not isinstance(value, str) or len(value) > _TEXT_LIMITS[key] or "\x00" in value:
                        raise ProtocolError("invalid_setting", f"设置 {key} 的文字无效或过长。")
                    if key in {"source_lang", "target_lang"} and not value.strip():
                        raise ProtocolError("invalid_setting", "语言不能为空。")
                    if key == "accent_color":
                        normalized = normalize_accent_color(value, "")
                        if not normalized:
                            raise ProtocolError("invalid_setting", "强调色必须是 #RRGGBB 形式的颜色。")
                        changes[key] = normalized
                    if key == "window_background_image_path" and value and not os.path.isabs(value):
                        raise ProtocolError("invalid_setting", "背景图片必须是绝对路径或留空。")
                if key == "spell_dictionary_ids":
                    if (not isinstance(value, list) or len(value) > 40
                            or any(not isinstance(item, str) or not 0 < len(item) <= 64 or "\x00" in item for item in value)):
                        raise ProtocolError("invalid_setting", "拼写词典必须是最多 40 个词典编号的列表。")
                    changes[key] = list(dict.fromkeys(value))
            merged = {**self._values, **{k: v for k, v in changes.items() if k in self._values}}
            if merged.get("target_visual_chars", 1) > merged.get("hard_max_visual_chars", 1):
                raise ProtocolError("invalid_setting", "断句目标不能大于断句上限。")
        return super().update(payload)
