from __future__ import annotations

import json

import pytest

from gui.design_tokens import swiss_colors
from subforge_app.accent_colors import (
    ACCENT_PRESETS, BASIC_ACCENT_COLORS, ACCENT_PALETTE_VERSION, LEGACY_ACCENT_COLORS,
    DEFAULT_ACCENT_COLOR,
    normalize_accent_color,
)
from subforge_app.user_settings import UserSettingsStore, default_user_settings
from tests.support import test_qsettings as QSettings


_CUSTOM_ACCENT_COLORS = (
    "#ffffff", "#000000", "#ffff00", "#00ffff", "#ff00ff", "#808080", "#102030"
)


def _linear(value: int) -> float:
    channel = value / 255
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _luminance(color: str) -> float:
    red, green, blue = (
        int(color[index : index + 2], 16) for index in (1, 3, 5)
    )
    return 0.2126 * _linear(red) + 0.7152 * _linear(green) + 0.0722 * _linear(blue)


def _contrast(first: str, second: str) -> float:
    high, low = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        object(),
        "red",
        "#1234",
        "#12345678",
        "123456",
        "#12 4567",
        "QPushButton { color: #123456; }",
    ],
)
def test_invalid_accent_values_fall_back_to_default(value) -> None:
    assert normalize_accent_color(value) == DEFAULT_ACCENT_COLOR


def test_accent_hex_normalization_and_default_schema() -> None:
    assert normalize_accent_color("  #A1B2C3  ") == "#a1b2c3"
    assert normalize_accent_color(" #AbC ") == "#aabbcc"
    assert default_user_settings()["accent_color"] == DEFAULT_ACCENT_COLOR
    assert default_user_settings()["font_bold"] is False
    assert ACCENT_PRESETS[0].color == DEFAULT_ACCENT_COLOR == "#f16b52"


def test_accent_preference_round_trips_with_complete_snapshot(tmp_path) -> None:
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    settings = store.load()
    settings["accent_color"] = "#12AB34"
    settings["font_bold"] = True
    store.save(settings)

    assert store.load()["accent_color"] == "#12ab34"
    assert store.load()["font_bold"] is True
    assert json.loads(snapshot.read_text(encoding="utf-8")) == store.load()

    store.update_section("component_updates", {"auto_check_enabled": False})
    assert store.load()["accent_color"] == "#12ab34"
    assert store.load()["font_bold"] is True
    assert json.loads(snapshot.read_text(encoding="utf-8")) == store.load()


def test_accent_is_recovered_when_native_settings_group_is_empty(tmp_path) -> None:
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    settings = store.load()
    settings.update({"accent_color": "#345678", "font_bold": True, "batch_limit": 17})
    store.save(settings)

    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.remove("settings")
    native.sync()
    from subforge_app.user_settings import clear_user_settings_cache

    clear_user_settings_cache()
    restored = UserSettingsStore(legacy_path=snapshot).load()

    assert restored["accent_color"] == "#345678"
    assert restored["font_bold"] is True
    assert restored["batch_limit"] == 17
    assert json.loads(snapshot.read_text(encoding="utf-8")) == restored


def test_nonempty_native_accent_wins_over_snapshot(tmp_path) -> None:
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    settings = store.load()
    settings["accent_color"] = "#345678"
    settings["font_bold"] = True
    store.save(settings)

    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/accent_color", "#abcdef")
    native.setValue("settings/font_bold", False)
    native.sync()
    from subforge_app.user_settings import clear_user_settings_cache

    clear_user_settings_cache()
    loaded = UserSettingsStore(legacy_path=snapshot).load()

    assert loaded["accent_color"] == "#abcdef"
    assert loaded["font_bold"] is False
    assert json.loads(snapshot.read_text(encoding="utf-8")) == loaded


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_exact_accent_keeps_readable_button_text_and_fixed_danger_colors(dark) -> None:
    colors_to_check = [preset.color for preset in ACCENT_PRESETS]
    colors_to_check.extend(_CUSTOM_ACCENT_COLORS)
    base = swiss_colors(dark, accent_color=DEFAULT_ACCENT_COLOR)
    neutral_fields = (
        "background",
        "surface",
        "sidebar",
        "text",
        "muted",
        "line",
        "hover",
        "selected",
        "danger",
        "danger_soft",
    )

    for raw_color in colors_to_check:
        colors = swiss_colors(dark, accent_color=raw_color)
        assert colors.accent == raw_color
        assert colors.accent_text == raw_color
        assert _contrast(colors.on_accent, colors.accent) >= 4.5
        assert tuple(getattr(colors, field) for field in neutral_fields) == tuple(
            getattr(base, field) for field in neutral_fields
        )

    assert base.danger == ("#f16b52" if dark else "#cd3e28")
    assert base.danger_soft == ("#392b27" if dark else "#f6e8e1")


@pytest.mark.parametrize(
    "raw_color", [preset.color for preset in ACCENT_PRESETS] + list(_CUSTOM_ACCENT_COLORS)
)
def test_selected_color_is_never_lightened_or_darkened(raw_color) -> None:
    light = swiss_colors(False, accent_color=raw_color)
    dark = swiss_colors(True, accent_color=raw_color)
    assert light.accent == dark.accent == raw_color
    # Hex normalization cannot change the effective colors in either mode.
    assert swiss_colors(False, accent_color=f" {raw_color.upper()} ") == light
    assert swiss_colors(True, accent_color=f" {raw_color.upper()} ") == dark


@pytest.mark.parametrize("source", ["native", "snapshot"])
@pytest.mark.parametrize("legacy,expected", [("#2563EB", "#6b9ff8"), ("#123ABC", "#123abc")])
def test_legacy_single_accent_migrates_once(tmp_path, source, legacy, expected):
    _check_migration(tmp_path, source, {"accent_color": legacy}, expected)


@pytest.mark.parametrize("source", ["native", "snapshot"])
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("index", range(len(BASIC_ACCENT_COLORS)))
def test_mode_pair_migrates_to_current_light_and_recovers_once(tmp_path, source, version, index):
    old_light = LEGACY_ACCENT_COLORS[index] if version == 0 else BASIC_ACCENT_COLORS[index].color
    raw = {"accent_color_light": old_light, "accent_color_dark": "#123456",
           "accent_palette_version": version}
    _check_migration(tmp_path, source, raw, BASIC_ACCENT_COLORS[index].color)


@pytest.mark.parametrize("source", ["native", "snapshot"])
@pytest.mark.parametrize("light", ["#123ABC", "invalid", "#cd3e28"])
def test_current_custom_light_wins_over_dark_even_if_it_matches_an_old_preset(tmp_path, source, light):
    _check_migration(tmp_path, source,
                     {"accent_color_light": light, "accent_color_dark": "#abcdef",
                      "accent_palette_version": 1}, normalize_accent_color(light))


def _check_migration(tmp_path, source, raw, expected):
    from subforge_app.user_settings import clear_user_settings_cache

    snapshot = tmp_path / "ui_settings.json"
    raw = {**raw, "batch_limit": 17}
    native = QSettings("SubForgeTest", "UserSettingsTest")
    if source == "native":
        for key, value in raw.items():
            native.setValue(f"settings/{key}", value)
        native.sync()
    else:
        snapshot.write_text(json.dumps(raw), encoding="utf-8")
    store = UserSettingsStore(legacy_path=snapshot)
    loaded = store.load()
    assert loaded["accent_color"] == expected
    assert loaded["accent_palette_version"] == ACCENT_PALETTE_VERSION
    assert loaded["batch_limit"] == 17
    assert "accent_color_light" not in loaded
    assert "accent_color_dark" not in loaded
    assert json.loads(snapshot.read_text(encoding="utf-8")) == loaded
    native.beginGroup("settings")
    try:
        assert "accent_color_light" not in native.allKeys()
        assert "accent_color_dark" not in native.allKeys()
    finally:
        native.endGroup()

    # New explicit choices must never be reinterpreted after save or recovery.
    loaded["accent_color"] = "#2563eb"
    store.save(loaded)
    clear_user_settings_cache()
    assert store.load() == loaded
    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    assert store.load() == loaded
    assert json.loads(snapshot.read_text(encoding="utf-8")) == loaded


def test_basic_swatches_match_presets_and_keep_former_light_values():
    assert [basic.color for basic in BASIC_ACCENT_COLORS] == [preset.color for preset in ACCENT_PRESETS]
    assert BASIC_ACCENT_COLORS[0].color == "#f16b52"
