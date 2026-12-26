from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from media_source.models import OnlineVideoSettings
from media_source.settings import (
    clear_dangling_tool_paths,
    load_online_video_settings,
    save_online_video_settings,
    settings_from_mapping,
    settings_to_mapping,
)
from subforge_app.tag_groups import TagGroup, load_tag_groups, tag_groups_to_mapping
from subforge_app.user_settings import (
    UserSettingsStore,
    _flatten_keys,
    _settings_digest,
    clear_user_settings_cache,
    default_user_settings,
)
from tests.support import test_qsettings as QSettings


@pytest.mark.parametrize("radius, opacity, expected", [
    (-1, -1, (0, 0)), (200, 200, (64, 100)),
    (36.8, 92.7, (36, 92)), (True, False, (24, 85)),
    (float("nan"), float("inf"), (24, 85)), (None, "bad", (24, 85)),
])
def test_popup_frost_settings_normalize_and_sync_complete_snapshot(tmp_path, radius, opacity, expected):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data.update(window_popup_blur_radius=radius, window_popup_opacity=opacity)
    store.save(data)
    saved = store.load()
    assert (saved["window_popup_blur_radius"], saved["window_popup_opacity"]) == expected
    assert json.loads(snapshot.read_text(encoding="utf-8")) == saved


@pytest.mark.parametrize("source", ["snapshot", "native"])
def test_retired_reading_protection_is_removed_without_resetting_custom_appearance(tmp_path, source):
    snapshot = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    custom = {
        "window_reading_surface_protected": True,
        "window_background_enabled": False,
        "window_background_opacity": 23,
        "window_surface_opacity": 47,
        "window_control_opacity": 61,
        "future_ui_setting": {"keep": "value"},
    }
    if source == "snapshot":
        snapshot.write_text(json.dumps(custom), encoding="utf-8")
    else:
        for key, value in custom.items():
            if isinstance(value, dict):
                for child, child_value in value.items():
                    native.setValue(f"settings/{key}/{child}", child_value)
            else:
                native.setValue(f"settings/{key}", value)
        native.sync()
    store = UserSettingsStore(legacy_path=snapshot)
    complete = store.load()
    for key, value in custom.items():
        if key != "window_reading_surface_protected":
            assert complete[key] == value
    assert "window_reading_surface_protected" not in complete
    assert not native.contains("settings/window_reading_surface_protected")
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete
    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    assert store.load() == complete


@pytest.mark.parametrize("key", ["reduce_motion"])
@pytest.mark.parametrize("value,expected", [(True, True), (False, False), ("true", False), (1, False), (None, False)])
def test_appearance_accessibility_flags_are_strict_and_snapshot_complete(tmp_path, key, value, expected):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data[key] = value
    data["future_ui_setting"] = {"keep": 3}
    store.save(data)
    clear_user_settings_cache()
    restored = UserSettingsStore(legacy_path=snapshot).load()
    assert restored[key] is expected
    assert restored["future_ui_setting"] == {"keep": 3}
    assert json.loads(snapshot.read_text(encoding="utf-8")) == restored


@pytest.mark.parametrize("value,expected", [
    (True, 50), (False, 50), (None, 50), ("25", 50), ({}, 50),
    (float("inf"), 50), (float("nan"), 50), (-10, 0), (150, 100), (25.9, 25),
])
def test_background_opacity_validates_before_scalar_coercion(tmp_path, value, expected):
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    data = store.load()
    data["window_background_opacity"] = value
    store.save(data)
    assert store.load()["window_background_opacity"] == expected


@pytest.mark.parametrize("value,expected", [
    (True, 70), (False, 70), (None, 70), ("25", 70), ({}, 70),
    (float("inf"), 70), (float("nan"), 70), (-10, 0), (150, 100), (25.9, 25),
])
def test_surface_opacity_validates_and_preserves_complete_snapshot(tmp_path, value, expected):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data["window_surface_opacity"] = value
    data["future_setting"] = {"preserve": "value"}
    store.save(data)
    complete = store.load()
    assert complete["window_surface_opacity"] == expected
    assert complete["future_setting"] == data["future_setting"]
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete


@pytest.mark.parametrize("value,expected", [
    (True, 70), (False, 70), (None, 70), ("25", 70), ({}, 70),
    (float("inf"), 70), (float("nan"), 70), (-10, 0), (150, 100), (25.9, 25),
])
def test_interactive_opacity_validates_and_snapshots_complete_state(tmp_path, value, expected):
    key = "window_control_opacity"
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data[key] = value
    data["future_setting"] = {"preserve": "value"}
    store.save(data)
    complete = store.load()
    assert complete[key] == expected
    assert complete["future_setting"] == data["future_setting"]
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete


@pytest.mark.parametrize("value,expected", [
    (True, 24), (False, 24), (None, 24), ("18", 24), ({}, 24),
    (float("inf"), 24), (float("nan"), 24), (-10, 0), (150, 64), (18.9, 18),
])
def test_background_blur_validates_and_snapshots_complete_state(tmp_path, value, expected):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data["window_background_blur_radius"] = value
    data["future_setting"] = {"preserved": "value"}
    store.save(data)
    assert store.load()["window_background_blur_radius"] == expected
    saved = json.loads(snapshot.read_text(encoding="utf-8"))
    assert saved["window_background_blur_radius"] == expected
    assert saved["future_setting"] == {"preserved": "value"}
    assert "whisper_transcribe" in saved


@pytest.mark.parametrize("value", [None, True, 23, [], "relative.png"])
def test_background_image_rejects_nonabsolute_paths(tmp_path, value):
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    data = store.load()
    data["window_background_image_path"] = value
    store.save(data)
    assert store.load()["window_background_image_path"] == ""


@pytest.mark.parametrize("old_enabled,image,control,tab,expected_opacity", [
    (False, True, 37, 62, 37), (True, False, None, 28, 28),
    (False, False, 50, 80, 50),
])
def test_old_background_settings_migrate_without_losing_wallpaper(
    tmp_path, old_enabled, image, control, tab, expected_opacity,
):
    snapshot = tmp_path / "ui_settings.json"
    legacy = {
        "window_transparency_enabled": old_enabled,
        "window_background_image_path": str(tmp_path / "wallpaper.png") if image else "",
        "window_tab_opacity": tab,
    }
    if control is not None:
        legacy["window_control_opacity"] = control
    snapshot.write_text(json.dumps(legacy), encoding="utf-8")
    complete = UserSettingsStore(legacy_path=snapshot).load()
    assert complete["window_background_enabled"] is (old_enabled or image)
    assert complete["window_control_opacity"] == expected_opacity
    assert "window_transparency_enabled" not in complete
    assert "window_tab_opacity" not in complete
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete


def test_background_fields_complete_snapshot_and_native_boundary(tmp_path):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data.update(window_background_opacity=0, window_background_image_path=str(tmp_path / "missing.png"))
    data["window_background_blur_radius"] = 0
    data["future_settings"] = {"keep": "complete"}
    store.save(data)
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/window_background_opacity", "35")
    native.setValue("settings/window_background_blur_radius", "18")
    native.setValue("settings/window_surface_opacity", "42")
    native.setValue("settings/window_control_opacity", "37")
    native.setValue("settings/window_tab_opacity", "28")
    native.sync()
    clear_user_settings_cache()
    complete = store.load()
    assert complete["window_background_opacity"] == 35
    assert complete["window_background_blur_radius"] == 18
    assert complete["window_surface_opacity"] == 42
    assert complete["window_control_opacity"] == 37
    assert "window_tab_opacity" not in complete
    assert complete["window_background_image_path"] == str(tmp_path / "missing.png")
    assert complete["future_settings"] == {"keep": "complete"}
    assert json.loads(snapshot.read_text(encoding="utf-8")) == complete
    native.beginGroup("settings")
    native.remove("")
    native.endGroup()
    native.sync()
    clear_user_settings_cache()
    assert store.load() == complete


@pytest.mark.parametrize("enabled", [False, True])
def test_snapshot_recovery_save_keeps_background_switch_with_remembered_image(tmp_path, enabled):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data["window_background_enabled"] = enabled
    data["window_background_image_path"] = str(tmp_path / "wallpaper.png")
    store.save(data)
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    store.save({"theme": "dark"})
    recovered = store.load()
    assert recovered["window_background_enabled"] is enabled
    assert recovered["window_background_image_path"] == data["window_background_image_path"]
    assert json.loads(snapshot.read_text(encoding="utf-8")) == recovered


@pytest.mark.parametrize("invalid", ["true", "false", 1, 0, None, [], {}])
def test_window_transparency_only_accepts_external_booleans(tmp_path, invalid):
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    data = store.load()
    assert data["window_background_enabled"] is True
    data["window_background_enabled"] = invalid
    store.save(data)
    assert store.load()["window_background_enabled"] is True


def test_window_transparency_round_trips_complete_snapshot_and_native_recovery(tmp_path):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data["window_background_enabled"] = True
    data["theme"] = "dark"
    data["whisper_transcribe"]["whisper_cli"]["threads"] = 8
    data["future_settings"] = {"keep": "user value"}
    store.save(data)
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/window_background_enabled", "true")
    native.sync()
    clear_user_settings_cache()
    saved = store.load()
    assert saved["window_background_enabled"] is True
    assert json.loads(snapshot.read_text(encoding="utf-8")) == saved
    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    restored = UserSettingsStore(legacy_path=snapshot).load()
    assert restored == saved
    assert restored["future_settings"] == {"keep": "user value"}
    assert restored["whisper_transcribe"]["whisper_cli"]["threads"] == 8


def test_translation_resume_native_false_and_snapshot_boolean_round_trip(tmp_path):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    data = store.load()
    data["translation_resume_enabled"] = False
    store.save(data)
    native = QSettings("SubForgeTest", "UserSettingsTest")
    # Exercise the representation used by the Windows registry backend.
    native.setValue("settings/translation_resume_enabled", "false")
    native.sync()
    assert store.load()["translation_resume_enabled"] is False
    assert json.loads(snapshot.read_text(encoding="utf-8"))["translation_resume_enabled"] is False


def test_translation_resume_rejects_string_boolean_in_external_mapping(tmp_path):
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    data = store.load()
    data["translation_resume_enabled"] = "false"
    store.save(data)
    assert store.load()["translation_resume_enabled"] is True


def test_term_preset_id_defaults_round_trips_and_recovers_from_snapshot(tmp_path):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    assert store.load()["current_term_preset_id"] == "default"
    data = store.load()
    data["current_term_preset_id"] = "a" * 32
    store.save(data)
    assert UserSettingsStore(legacy_path=snapshot).load()["current_term_preset_id"] == "a" * 32
    assert json.loads(snapshot.read_text(encoding="utf-8")) == store.load()
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.remove("settings")
    native.sync()
    clear_user_settings_cache()
    restored = UserSettingsStore(legacy_path=snapshot).load()
    assert restored["current_term_preset_id"] == "a" * 32
    assert native.value("settings/current_term_preset_id") == "a" * 32


def test_legacy_json_is_imported_once_then_native_store_is_authoritative(
    monkeypatch, tmp_path
) -> None:
    legacy_path = tmp_path / "ui_settings.json"
    legacy_path.write_text(
        json.dumps(
            {
                "source_lang": "Japanese",
                "theme": "dark",
                "whisper_transcribe": {"whisper_cli": {"threads": 8}},
                "future_settings": {"download_dir": "D:/downloads"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", legacy_path)

    store = UserSettingsStore()
    imported = store.load()

    assert imported["source_lang"] == "Japanese"
    assert imported["theme"] == "dark"
    assert imported["whisper_transcribe"]["whisper_cli"]["threads"] == 8
    assert imported["future_settings"]["download_dir"] == "D:/downloads"
    assert (
        QSettings("SubForgeTest", "UserSettingsTest").value(
            "migration/legacy_import_version"
        )
        == 1
    )

    legacy_path.write_text(json.dumps({"theme": "light"}), encoding="utf-8")

    assert UserSettingsStore().load()["theme"] == "dark"


def test_emptied_native_store_is_rebuilt_from_the_snapshot(
    monkeypatch, tmp_path
) -> None:
    """注册表被清空后，快照必须反向重建，而不是被默认值覆盖。"""
    legacy_path = tmp_path / "ui_settings.json"
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", legacy_path)
    UserSettingsStore().save({"theme": "dark", "batch_limit": 16})
    assert json.loads(legacy_path.read_text(encoding="utf-8"))["theme"] == "dark"

    native = QSettings("SubForgeTest", "UserSettingsTest")
    # 迁移标记置位：旧版导入不会再跑，只有快照重建能救回这份配置。
    native.setValue("migration/legacy_import_version", 1)
    native.setValue("migration/online_video_import_version", 1)
    native.remove("settings")
    native.sync()

    restored = UserSettingsStore().load()

    assert restored["theme"] == "dark"
    assert restored["batch_limit"] == 16
    assert (
        QSettings("SubForgeTest", "UserSettingsTest").value("settings/theme") == "dark"
    )
    assert json.loads(legacy_path.read_text(encoding="utf-8"))["theme"] == "dark"


def test_native_settings_take_precedence_over_legacy_json(
    monkeypatch, tmp_path
) -> None:
    legacy_path = tmp_path / "ui_settings.json"
    legacy_path.write_text(
        json.dumps({"theme": "dark", "video_form": {"title_template": "legacy"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", legacy_path)
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/theme", "light")
    native.sync()

    loaded = UserSettingsStore().load()
    assert loaded["theme"] == "light"
    assert loaded["video_form"]["title_template"] == "legacy"


def test_native_settings_are_normalized_to_schema_types() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/auto_retry", "false")
    native.setValue("settings/batch_limit", "8")
    native.setValue("settings/whisper_transcribe/vad/threshold", "0.48")
    native.setValue("settings/future_settings/preferred_audio_languages", ["ja", "en"])
    native.sync()

    data = UserSettingsStore().load()

    assert data["auto_retry"] is False
    assert data["batch_limit"] == 8
    assert data["whisper_transcribe"]["vad"]["threshold"] == 0.48
    assert data["future_settings"]["preferred_audio_languages"] == ["ja", "en"]


def test_invalid_native_boolean_falls_back_to_schema_default() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue(
        "settings/whisper_transcribe/srt_postprocess/remove_punctuation_only_cues",
        "garbage",
    )
    native.sync()

    data = UserSettingsStore().load()

    assert (
        data["whisper_transcribe"]["srt_postprocess"]["remove_punctuation_only_cues"]
        is True
    )


def test_invalid_native_boolean_container_falls_back_to_schema_default() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue(
        "settings/whisper_transcribe/srt_postprocess/remove_punctuation_only_cues",
        [],
    )
    native.sync()

    data = UserSettingsStore().load()

    assert (
        data["whisper_transcribe"]["srt_postprocess"]["remove_punctuation_only_cues"]
        is True
    )


def test_invalid_native_string_falls_back_to_schema_default() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/theme", ["dark"])
    native.sync()

    assert UserSettingsStore().load()["theme"] == "light"


def test_invalid_native_mapping_falls_back_to_schema_default() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video", "invalid")
    native.sync()

    loaded = UserSettingsStore().load()

    assert isinstance(loaded["online_video"], dict)
    assert loaded["online_video"]["timeout_seconds"] == 30


def test_load_synchronizes_complete_qsettings_snapshot(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/theme", "dark")
    native.setValue("settings/future_settings/value", "kept")
    native.sync()

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert snapshot == loaded
    assert snapshot["theme"] == "dark"
    assert snapshot["future_settings"] == {"value": "kept"}
    assert snapshot["online_video"]["max_concurrent_downloads"] == 3
    assert "migration" not in snapshot


def test_native_whisper_vad_duration_above_five_is_preserved(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue(
        "settings/whisper_transcribe/vad/max_speech_duration_s",
        12.5,
    )
    native.sync()

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert loaded["whisper_transcribe"]["vad"]["max_speech_duration_s"] == 12.5
    assert snapshot == loaded


def test_update_section_keeps_complete_snapshot(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    initial = store.load()
    initial["future_settings"] = {"value": "kept"}
    store.save(initial)

    store.update_section("video_form", {"title_template": "${title}"})
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert snapshot["future_settings"] == {"value": "kept"}
    assert snapshot["video_form"]["title_template"] == "${title}"
    assert snapshot["video_form"]["description_template"] == ""
    assert snapshot["online_video"]["preferred_audio_languages"] == ["orig", "en"]


def test_snapshot_replace_failure_rolls_back_qsettings_and_keeps_old_snapshot(
    monkeypatch, tmp_path
) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    initial = store.load()
    initial["theme"] = "dark"
    store.save(initial)

    native = QSettings("SubForgeTest", "UserSettingsTest")
    old_native = {key: native.value(key) for key in native.allKeys()}
    old_snapshot = snapshot_path.read_bytes()
    changed = dict(initial)
    changed["theme"] = "light"

    def fail_replace(_source, _destination):
        raise OSError("injected replace failure")

    monkeypatch.setattr("subforge_app.user_settings.os.replace", fail_replace)

    with pytest.raises(OSError, match="injected replace failure"):
        store.save(changed)

    restored = QSettings("SubForgeTest", "UserSettingsTest")
    assert {key: restored.value(key) for key in restored.allKeys()} == old_native
    assert snapshot_path.read_bytes() == old_snapshot


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute semantics")
def test_a_read_only_snapshot_is_made_writable_before_replacement(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    changed = store.load()
    changed["theme"] = "dark"
    os.chmod(snapshot_path, stat.S_IREAD)

    try:
        store.save(changed)
    finally:
        if snapshot_path.exists():
            os.chmod(snapshot_path, stat.S_IWRITE)

    assert json.loads(snapshot_path.read_text(encoding="utf-8"))["theme"] == "dark"
    assert QSettings("SubForgeTest", "UserSettingsTest").value("settings/theme") == "dark"


def test_components_settings_are_no_longer_part_of_user_settings() -> None:
    assert "components" not in default_user_settings()


def test_component_update_settings_have_a_complete_safe_default() -> None:
    assert default_user_settings()["component_updates"] == {
        "auto_check_enabled": True,
        "interval_hours": 24,
        "last_attempt_at": 0.0,
        "last_success_at": 0.0,
    }


def test_component_update_settings_normalize_and_round_trip_completely(tmp_path) -> None:
    store = UserSettingsStore()
    data = store.load()
    data["theme"] = "dark"
    data["component_updates"] = {
        "auto_check_enabled": "invalid",
        "interval_hours": 999,
        "last_attempt_at": float("nan"),
        "last_success_at": -1,
    }
    store.save(data)

    loaded = store.load()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert loaded["theme"] == "dark"
    assert loaded["component_updates"] == {
        "auto_check_enabled": True,
        "interval_hours": 168,
        "last_attempt_at": 0.0,
        "last_success_at": 0.0,
    }
    assert snapshot == loaded
    assert _native().value("settings/component_updates/interval_hours") == 168


def test_component_update_settings_reject_an_infinite_interval() -> None:
    store = UserSettingsStore()
    data = store.load()
    data["component_updates"]["interval_hours"] = float("inf")
    store.save(data)

    assert UserSettingsStore().load()["component_updates"]["interval_hours"] == 24


def test_component_update_settings_reject_an_overflowing_timestamp() -> None:
    store = UserSettingsStore()
    data = store.load()
    data["component_updates"]["last_attempt_at"] = 10**10000
    store.save(data)

    assert UserSettingsStore().load()["component_updates"]["last_attempt_at"] == 0.0


def test_component_update_section_update_preserves_other_settings(tmp_path) -> None:
    store = UserSettingsStore()
    initial = store.load()
    initial["future_settings"] = {"kept": True}
    initial["theme"] = "dark"
    store.save(initial)

    store.update_section(
        "component_updates",
        {
            "auto_check_enabled": False,
            "interval_hours": 12,
            "last_attempt_at": 1.0,
            "last_success_at": 2.0,
        },
    )

    loaded = store.load()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert loaded["theme"] == "dark"
    assert loaded["future_settings"] == {"kept": "true"}
    assert loaded["component_updates"] == {
        "auto_check_enabled": False,
        "interval_hours": 12,
        "last_attempt_at": 1.0,
        "last_success_at": 2.0,
    }
    assert snapshot == loaded


def test_retired_components_section_is_removed_from_qsettings_and_snapshot(
    tmp_path,
) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    legacy = default_user_settings()
    legacy["components"] = {
        "update_source": "fallback",
        "fallback_manifest_url": "https://components.example/manifest.json",
        "future_option": "kept",
    }
    snapshot_path.write_text(json.dumps(legacy), encoding="utf-8")
    store = UserSettingsStore(legacy_path=snapshot_path)

    loaded = store.load()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    native = QSettings("SubForgeTest", "UserSettingsTest")

    assert "components" not in loaded
    assert native.value("settings/components/update_source") is None
    assert native.value("settings/components/future_option") is None
    assert native.value("settings/components/fallback_manifest_url") is None
    assert loaded["component_updates"] == default_user_settings()["component_updates"]
    assert snapshot == loaded
    assert snapshot["online_video"]["yt_dlp_path"] == ""


def test_video_form_templates_default_to_empty() -> None:
    video_form = UserSettingsStore().load()["video_form"]

    assert video_form == {
        "title_template": "",
        "description_template": "",
        "tag_groups": [],
    }


def test_online_video_legacy_file_only_fills_missing_native_values(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    legacy_online_path = tmp_path / "legacy_json" / "online_video_settings.json"
    legacy_online_path.write_text(
        json.dumps(
            {
                "proxy": "http://legacy-proxy",
                "timeout_seconds": "45",
                "pot_provider_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video/proxy", "")
    native.sync()

    store = UserSettingsStore(
        legacy_path=snapshot_path,
        online_video_legacy_path=legacy_online_path,
    )
    loaded = store.load()

    assert loaded["online_video"]["proxy"] == ""
    assert loaded["online_video"]["timeout_seconds"] == 45
    assert loaded["online_video"]["pot_provider_enabled"] is True
    assert native.value("migration/online_video_import_version") == 1

    legacy_online_path.write_text(json.dumps({"timeout_seconds": 90}), encoding="utf-8")
    assert store.load()["online_video"]["timeout_seconds"] == 45


def test_invalid_online_video_legacy_file_is_not_marked_as_migrated(tmp_path) -> None:
    legacy_online_path = tmp_path / "legacy_json" / "online_video_settings.json"
    legacy_online_path.write_text("{invalid", encoding="utf-8")

    UserSettingsStore(
        legacy_path=tmp_path / "ui_settings.json",
        online_video_legacy_path=legacy_online_path,
    ).load()

    native = QSettings("SubForgeTest", "UserSettingsTest")
    assert native.value("migration/online_video_import_version") is None
    assert legacy_online_path.read_text(encoding="utf-8") == "{invalid"


def test_invalid_ui_snapshot_is_backed_up_before_synchronization(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    snapshot_path.write_bytes(b"{invalid")

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()

    assert json.loads(snapshot_path.read_text(encoding="utf-8")) == loaded
    assert (tmp_path / "ui_settings.before_invalid").read_bytes() == b"{invalid"


def test_non_object_ui_snapshot_is_backed_up_before_synchronization(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    snapshot_path.write_text("[]", encoding="utf-8")

    UserSettingsStore(legacy_path=snapshot_path).load()

    assert (tmp_path / "ui_settings.before_invalid").read_text(encoding="utf-8") == "[]"


def test_online_video_section_prunes_retired_keys_from_store_and_snapshot(
    tmp_path,
) -> None:
    """``download_dir``/``auto_transcribe`` are retired; a stale value may not linger."""
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video/download_dir", "D:/old-downloads")
    native.setValue("settings/online_video/auto_transcribe", "true")
    native.setValue("settings/online_video/proxy", "http://proxy.test")
    native.sync()

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert "download_dir" not in loaded["online_video"]
    assert "auto_transcribe" not in loaded["online_video"]
    assert loaded["online_video"]["proxy"] == "http://proxy.test"
    assert snapshot == loaded
    assert (
        QSettings("SubForgeTest", "UserSettingsTest").value(
            "settings/online_video/download_dir"
        )
        is None
    )


def test_online_video_section_round_trips_every_active_field(tmp_path) -> None:
    settings = OnlineVideoSettings(
        yt_dlp_path="C:/tools/yt-dlp.exe",
        ffmpeg_path="C:/tools/ffmpeg.exe",
        ffprobe_path="C:/tools/ffprobe.exe",
        auth_source="chrome",
        auth_file_path="C:/tools/cookies.txt",
        auth_auto_refresh=False,
        cookie_cleaning_enabled=False,
        proxy="http://proxy.test:8080",
        timeout_seconds=45,
        retries=7,
        preferred_audio_languages=("ja", "en"),
        po_token="token-value",
        pot_provider_enabled=True,
        pot_provider_timeout_seconds=25,
        download_thumbnail=False,
        embed_metadata=False,
        max_concurrent_downloads=6,
        auto_switch_to_result_page=False,
        normalize_online_subtitles=True,
    )

    save_online_video_settings(settings)
    reloaded = load_online_video_settings()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    native = QSettings("SubForgeTest", "UserSettingsTest")

    assert reloaded == settings
    assert native.value(
        "settings/online_video/normalize_online_subtitles", False, type=bool
    ) is True
    assert snapshot["online_video"]["normalize_online_subtitles"] is True
    assert snapshot["online_video"] == settings_to_mapping(settings)


def test_online_subtitle_normalization_setting_defaults_false_and_round_trips_booleans():
    assert settings_from_mapping({}).normalize_online_subtitles is False

    for enabled in (False, True):
        settings = settings_from_mapping({"normalize_online_subtitles": enabled})
        mapping = settings_to_mapping(settings)

        assert settings.normalize_online_subtitles is enabled
        assert mapping["normalize_online_subtitles"] is enabled


def test_existing_online_video_tool_overrides_are_preserved_in_native_settings(
    tmp_path,
) -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video/yt_dlp_path", "C:/custom/yt-dlp.exe")
    native.setValue("settings/online_video/ffmpeg_path", "C:/custom/ffmpeg.exe")
    native.setValue("settings/online_video/ffprobe_path", "C:/custom/ffprobe.exe")
    native.sync()

    loaded = UserSettingsStore().load()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))

    assert loaded["online_video"]["yt_dlp_path"] == "C:/custom/yt-dlp.exe"
    assert loaded["online_video"]["ffmpeg_path"] == "C:/custom/ffmpeg.exe"
    assert loaded["online_video"]["ffprobe_path"] == "C:/custom/ffprobe.exe"
    assert snapshot == loaded


def test_online_video_default_load_and_save_use_user_settings(tmp_path) -> None:
    settings = OnlineVideoSettings(
        proxy="http://proxy.test",
        timeout_seconds=18,
        preferred_audio_languages=("ja", "en"),
    )

    save_online_video_settings(settings)
    loaded = load_online_video_settings()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))

    assert loaded == settings
    assert snapshot["online_video"]["proxy"] == "http://proxy.test"
    assert snapshot["online_video"]["preferred_audio_languages"] == ["ja", "en"]


# ---------------------------------------------------------------------------
# 字段替换设置的迁移（计划 §11.2、§11.3、§14.5）
# ---------------------------------------------------------------------------
_RETIRED_SETTINGS = (
    "dictionary_directory",
    "dictionary_id",
    "context_dictionary_warning_enabled",
    "reference_names_enabled",
    "use_context_analysis",
    "compact_system_prompt",
    "overlong_enabled",
    "overlong_chars",
    "overlong_prompt_limit",
)


def test_retired_dictionary_settings_are_gone_from_the_schema() -> None:
    defaults = default_user_settings()
    for key in _RETIRED_SETTINGS:
        assert key not in defaults


def test_retired_settings_left_in_qsettings_are_cleaned_up(tmp_path) -> None:
    """留在 QSettings 里会一直被读回并写进快照，看得见却改不动。"""
    native = QSettings("SubForgeTest", "UserSettingsTest")
    for key in _RETIRED_SETTINGS:
        native.setValue(f"settings/{key}", "stale")
    native.sync()

    data = UserSettingsStore().load()
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))

    for key in _RETIRED_SETTINGS:
        assert key not in data
        assert key not in snapshot


def test_retired_overlong_settings_are_pruned_from_all_settings_writes(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    legacy = default_user_settings()
    legacy.update(
        {
            "theme": "dark",
            "target_visual_chars": 21,
            "hard_max_visual_chars": 25,
            "overlong_enabled": True,
            "overlong_chars": 200,
            "overlong_prompt_limit": 60,
            "future_settings": {"value": "kept"},
        }
    )
    snapshot_path.write_text(json.dumps(legacy), encoding="utf-8")
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/theme", "dark")
    native.setValue("settings/target_visual_chars", 21)
    native.setValue("settings/hard_max_visual_chars", 25)
    native.setValue("settings/future_settings/value", "kept")
    native.setValue("settings/whisper_transcribe/vad/max_speech_duration_s", 12.5)
    native.setValue("settings/overlong_enabled", True)
    native.setValue("settings/overlong_chars", 200)
    native.setValue("settings/overlong_prompt_limit", 60)
    native.sync()

    store = UserSettingsStore(legacy_path=snapshot_path)

    def assert_complete_without_retired(data):
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert snapshot == data
        assert data["theme"] == "dark"
        assert data["target_visual_chars"] == 21
        assert data["hard_max_visual_chars"] == 25
        assert data["future_settings"] == {"value": "kept"}
        assert data["whisper_transcribe"]["vad"]["max_speech_duration_s"] == 12.5
        assert "overlong_enabled" not in data
        assert "overlong_chars" not in data
        assert "overlong_prompt_limit" not in data
        native_keys = set(native.allKeys())
        stored_settings_keys = {
            key for key in native_keys if key.startswith("settings/")
        }
        assert stored_settings_keys == {
            f"settings/{key}" for key in _flatten_keys(data)
        }
        assert not any(
            key.endswith(f"/settings/{retired}") or key == f"settings/{retired}"
            for key in native_keys
            for retired in ("overlong_enabled", "overlong_chars", "overlong_prompt_limit")
        )

    loaded = store.load()
    assert_complete_without_retired(loaded)
    store.save(loaded)
    assert_complete_without_retired(store.load())
    store.update_section("video_form", {"title_template": "${title}"})
    assert_complete_without_retired(store.load())


def test_legacy_compact_prompt_setting_does_not_override_low_cost_mode() -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/compact_system_prompt", True)
    native.setValue("settings/low_cost_mode", False)
    native.sync()

    data = UserSettingsStore().load()

    assert data["low_cost_mode"] is False
    assert "compact_system_prompt" not in data
    assert native.value("settings/compact_system_prompt") is None


def test_prompt_matching_settings_are_part_of_the_default_schema() -> None:
    from subforge_app.user_settings import default_user_settings

    defaults = default_user_settings()
    assert defaults["glossary_mode"] == "pre_prompt_post"
    assert defaults["glossary_prompt_force_all"] is False
    assert defaults["glossary_prompt_similarity"] == 0.50
    assert defaults["glossary_prompt_min_matching_chars"] == 5
    assert defaults["proper_noun_prompt_force_all"] is False
    assert defaults["proper_noun_prompt_similarity"] == 0.50
    assert defaults["proper_noun_prompt_min_matching_chars"] == 5
    assert defaults["low_cost_mode"] is True
    assert defaults["bili_recommendations"]["compact_prompt"] is True


def test_bili_recommendation_compact_prompt_defaults_when_missing(tmp_path) -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/bili_recommendations/auto_category", False)
    native.setValue("settings/bili_recommendations/auto_tags", True)
    native.sync()

    data = UserSettingsStore().load()

    assert data["bili_recommendations"] == {
        "auto_title": False,
        "auto_category": False,
        "auto_tags": True,
        "compact_prompt": True,
    }
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["bili_recommendations"]["compact_prompt"] is True


def test_bili_recommendation_auto_title_opt_in_round_trips_completely(tmp_path) -> None:
    store = UserSettingsStore()
    data = store.load()
    assert data["bili_recommendations"]["auto_title"] is False
    store.update_section("bili_recommendations", {**data["bili_recommendations"], "auto_title": True})
    native = QSettings("SubForgeTest", "UserSettingsTest")
    assert native.value("settings/bili_recommendations/auto_title", type=bool) is True
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["bili_recommendations"] == data["bili_recommendations"] | {"auto_title": True}
    assert store.load() == snapshot


def test_bili_recommendation_compact_prompt_false_round_trips_completely(
    tmp_path,
) -> None:
    store = UserSettingsStore()
    data = store.load()
    store.update_section(
        "bili_recommendations",
        {
            **data["bili_recommendations"],
            "compact_prompt": False,
        },
    )

    native = QSettings("SubForgeTest", "UserSettingsTest")
    assert native.value(
        "settings/bili_recommendations/compact_prompt", type=bool
    ) is False
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["bili_recommendations"]["compact_prompt"] is False
    assert snapshot["bili_recommendations"] == data["bili_recommendations"] | {
        "compact_prompt": False
    }

    loaded = UserSettingsStore().load()
    assert loaded["bili_recommendations"]["compact_prompt"] is False
    assert loaded == snapshot


def test_prompt_matching_settings_round_trip_through_qsettings_and_snapshot(
    tmp_path,
) -> None:
    """Gate: 断言前不得再调用会自动修复 snapshot 的 ``load()``。"""
    store = UserSettingsStore()
    data = store.load()
    data.update(
        {
            "glossary_mode": "replace_only",
            "glossary_prompt_force_all": True,
            "glossary_prompt_similarity": 0.75,
            "glossary_prompt_min_matching_chars": 3,
            "proper_noun_prompt_force_all": True,
            "proper_noun_prompt_similarity": 0.65,
            "proper_noun_prompt_min_matching_chars": 4,
        }
    )
    store.save(data)

    native = QSettings("SubForgeTest", "UserSettingsTest")
    assert native.value("settings/glossary_mode") == "replace_only"

    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["glossary_mode"] == "replace_only"
    assert snapshot["glossary_prompt_force_all"] is True
    assert snapshot["glossary_prompt_similarity"] == 0.75
    assert snapshot["glossary_prompt_min_matching_chars"] == 3
    assert snapshot["proper_noun_prompt_force_all"] is True
    assert snapshot["proper_noun_prompt_similarity"] == 0.65
    assert snapshot["proper_noun_prompt_min_matching_chars"] == 4
    # 完整快照：修改字段替换设置不能把其它 section 丢掉
    assert snapshot["source_lang"]
    assert "whisper_transcribe" in snapshot
    assert "online_video" in snapshot
    assert "video_form" in snapshot


def test_prompt_matching_settings_survive_a_reload(tmp_path) -> None:
    store = UserSettingsStore()
    data = store.load()
    data["glossary_prompt_min_matching_chars"] = 3
    data["proper_noun_prompt_min_matching_chars"] = 4
    store.save(data)

    assert UserSettingsStore().load()["glossary_prompt_min_matching_chars"] == 3
    assert UserSettingsStore().load()["proper_noun_prompt_min_matching_chars"] == 4


@pytest.mark.parametrize(
    "legacy,expected",
    [
        ("prompt_only", "prompt_only"),
        ("post_replace_only", "replace_only"),
        ("prompt_and_post_replace", "pre_prompt_post"),
        ("detect_prompt_and_post_replace", "pre_prompt_post"),
        ("nonsense", "pre_prompt_post"),
    ],
)
def test_legacy_glossary_modes_are_migrated_on_load(tmp_path, legacy, expected) -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/glossary_mode", legacy)
    native.setValue("settings/glossary_prompt_force_all", True)
    native.sync()

    data = UserSettingsStore().load()

    assert data["glossary_mode"] == expected
    if legacy != expected:
        assert data["glossary_prompt_force_all"] is False, (
            "两个旧的「提示词 + 后处理」模式合并后都关闭强制全量注入"
        )


def test_out_of_range_matching_settings_are_clamped(tmp_path) -> None:
    store = UserSettingsStore()
    data = store.load()
    data["glossary_prompt_similarity"] = 4.2
    data["glossary_prompt_min_matching_chars"] = -3
    data["proper_noun_prompt_similarity"] = 4.2
    data["proper_noun_prompt_min_matching_chars"] = 99
    store.save(data)

    reloaded = UserSettingsStore().load()
    assert reloaded["glossary_prompt_similarity"] == 1.0
    assert reloaded["glossary_prompt_min_matching_chars"] == 0
    assert reloaded["proper_noun_prompt_similarity"] == 1.0
    assert reloaded["proper_noun_prompt_min_matching_chars"] == 50


def test_missing_proper_noun_prompt_settings_do_not_copy_glossary_values(tmp_path) -> None:
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/glossary_prompt_force_all", True)
    native.setValue("settings/glossary_prompt_similarity", 0.9)
    native.setValue("settings/glossary_prompt_min_matching_chars", 2)
    native.sync()

    data = UserSettingsStore().load()

    assert data["proper_noun_prompt_force_all"] is False
    assert data["proper_noun_prompt_similarity"] == 0.50
    assert data["proper_noun_prompt_min_matching_chars"] == 5


def test_derived_scan_state_is_never_persisted(tmp_path) -> None:
    store = UserSettingsStore()
    store.save(store.load())
    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))

    for forbidden in ("possible_false_detection", "scan_results", "row_selection"):
        assert forbidden not in snapshot


# ---------------------------------------------------------------------------
# 拼写词典组合（任务 A：允许同时启用多套）
# ---------------------------------------------------------------------------
def test_spell_dictionary_ids_default_to_a_single_dictionary() -> None:
    """默认只有一套：每多一套，加载与求建议的耗时就多一份。"""
    from subforge_app.user_settings import default_user_settings

    assert default_user_settings()["spell_dictionary_ids"] == ["en_US"]


def test_spell_dictionary_ids_round_trip_through_qsettings_and_snapshot(
    tmp_path,
) -> None:
    store = UserSettingsStore()
    data = store.load()
    data["spell_dictionary_ids"] = ["en_US", "en_GB"]
    store.save(data)

    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["spell_dictionary_ids"] == ["en_US", "en_GB"]
    assert UserSettingsStore().load()["spell_dictionary_ids"] == ["en_US", "en_GB"]


def test_an_empty_dictionary_list_falls_back_to_the_default() -> None:
    """零词典不是配置，是悄悄关掉拼写检查——检查照跑，却一个错都报不出来。"""
    store = UserSettingsStore()
    data = store.load()
    data["spell_dictionary_ids"] = []
    store.save(data)

    assert UserSettingsStore().load()["spell_dictionary_ids"] == ["en_US"]


def test_a_bare_string_is_read_back_as_one_id() -> None:
    """QSettings 在部分后端会把单元素列表塌成裸字符串，别把它当成没存过。"""
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/spell_dictionary_ids", "en_GB")
    native.sync()

    assert UserSettingsStore().load()["spell_dictionary_ids"] == ["en_GB"]


def _native() -> QSettings:
    return QSettings("SubForgeTest", "UserSettingsTest")


def _failing_replace(*_args, **_kwargs):
    raise OSError("disk is full")


def _stored_theme(tmp_path) -> str:
    return json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))[
        "theme"
    ]


def _half_failed_rollback(patch, store_settings) -> None:
    """把存储打成「回滚半途失败」：设置组被清空，事务标记停在 rollback。"""

    def wipe_then_fail(self, group, values):
        self._settings.remove("settings")
        self._settings.sync()
        raise OSError("cannot write settings")

    patch.setattr("subforge_app.user_settings.os.replace", _failing_replace)
    patch.setattr(UserSettingsStore, "_replace_group", wipe_then_fail)
    with pytest.raises(OSError, match="cannot write settings"):
        UserSettingsStore().save(store_settings)


def test_failed_snapshot_replace_rolls_back_without_losing_settings(
    monkeypatch, tmp_path
) -> None:
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)

    changed = dict(saved)
    changed["theme"] = "light"
    # 用 context 而不是 undo：undo 会连带撤销 conftest 的隔离夹具，把测试
    # 打到用户真实的设置存储上。
    with monkeypatch.context() as patch:
        patch.setattr("subforge_app.user_settings.os.replace", _failing_replace)
        with pytest.raises(OSError, match="disk is full"):
            UserSettingsStore().save(changed)

    # 回滚成功：设置组完好、事务标记已清、迁移标记未被波及。
    assert _native().value("settings/theme") == "dark"
    assert not _native().value("transaction/pending_stage")
    assert _native().value("migration/legacy_import_version") == 1
    assert _stored_theme(tmp_path) == "dark"
    assert UserSettingsStore().load()["theme"] == "dark"


def test_half_failed_rollback_keeps_marker_and_next_load_restores_from_snapshot(
    monkeypatch, tmp_path
) -> None:
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)
    snapshot_before = (tmp_path / "ui_settings.json").read_text(encoding="utf-8")

    def wipe_then_fail(self, group, values):
        """模拟回滚半途失败：设置组已被清空，回灌没能落盘。"""
        self._settings.remove("settings")
        self._settings.sync()
        raise OSError("cannot write settings")

    changed = dict(saved)
    changed["theme"] = "light"
    with monkeypatch.context() as patch:
        patch.setattr("subforge_app.user_settings.os.replace", _failing_replace)
        patch.setattr(UserSettingsStore, "_replace_group", wipe_then_fail)
        with pytest.raises(OSError, match="cannot write settings"):
            UserSettingsStore().save(changed)

    # 设置组确实被打空了，但事务标记留着，且快照文件仍是事务前的完整状态。
    assert _native().value("settings/theme") is None
    assert _native().value("transaction/pending_stage") == "rollback"
    assert (tmp_path / "ui_settings.json").read_text(
        encoding="utf-8"
    ) == snapshot_before

    # 下次 load() 必须从快照把用户设置救回来，而不是把空状态固化。
    recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert _native().value("settings/theme") == "dark"
    assert not _native().value("transaction/pending_stage")


def test_marker_left_by_a_crash_before_replace_completes_forward(tmp_path) -> None:
    """QSettings 已落盘、快照尚未替换：以 QSettings 为权威向前完成。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)

    native = _native()
    native.setValue("transaction/pending_stage", "commit")
    native.sync()
    (tmp_path / "ui_settings.json").write_text('{"theme": "light"}', encoding="utf-8")

    recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert (
        json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
        == recovered
    )
    assert not _native().value("transaction/pending_stage")


def test_a_legacy_bool_marker_over_an_empty_group_restores_from_snapshot(
    tmp_path,
) -> None:
    """旧版只写过布尔标记；设置组是空的，只能以快照为权威。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)

    native = _native()
    native.remove("settings")
    native.setValue("transaction/snapshot_pending", True)
    native.sync()

    recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert _native().value("settings/theme") == "dark"
    assert not _native().value("transaction/snapshot_pending")


def test_a_failed_marker_clear_does_not_report_a_committed_save_as_failed(
    monkeypatch, tmp_path
) -> None:
    store = UserSettingsStore()
    saved = store.load()
    original_stage = UserSettingsStore._set_transaction_stage

    def failing_clear(self, stage, *, digest=""):
        if stage is None:
            raise OSError("cannot clear marker")
        return original_stage(self, stage, digest=digest)

    changed = dict(saved)
    changed["theme"] = "dark"
    with monkeypatch.context() as patch:
        patch.setattr(UserSettingsStore, "_set_transaction_stage", failing_clear)
        UserSettingsStore().save(changed)

    # 保存本身没有报错，两侧都已是新值，只剩一个待下次校验的标记。
    assert _native().value("settings/theme") == "dark"
    assert _stored_theme(tmp_path) == "dark"
    assert _native().value("transaction/pending_stage") == "commit"
    assert UserSettingsStore().load()["theme"] == "dark"
    assert not _native().value("transaction/pending_stage")


def test_update_section_after_a_half_failed_rollback_restores_user_settings(
    monkeypatch, tmp_path
) -> None:
    """回滚半途失败后，下一步若是 update_section 而不是 load，也不能丢设置。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    saved["source_lang"] = "Japanese"
    store.save(saved)

    def wipe_then_fail(self, group, values):
        self._settings.remove("settings")
        self._settings.sync()
        raise OSError("cannot write settings")

    changed = dict(saved)
    changed["theme"] = "light"
    with monkeypatch.context() as patch:
        patch.setattr("subforge_app.user_settings.os.replace", _failing_replace)
        patch.setattr(UserSettingsStore, "_replace_group", wipe_then_fail)
        with pytest.raises(OSError, match="cannot write settings"):
            UserSettingsStore().save(changed)

    assert _native().value("settings/theme") is None
    assert _native().value("transaction/pending_stage") == "rollback"

    UserSettingsStore().update_section("video_form", {"title_template": "T"})

    # 用户设置被救回，而不是被「默认值 + 新 section」覆盖。
    assert _native().value("settings/theme") == "dark"
    restored = UserSettingsStore().load()
    assert restored["theme"] == "dark"
    assert restored["source_lang"] == "Japanese"
    assert restored["video_form"]["title_template"] == "T"
    assert not _native().value("transaction/pending_stage")

    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["theme"] == "dark"
    assert snapshot["source_lang"] == "Japanese"


def test_save_after_a_half_failed_rollback_settles_the_transaction_first(
    monkeypatch, tmp_path
) -> None:
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)

    def wipe_then_fail(self, group, values):
        self._settings.remove("settings")
        self._settings.sync()
        raise OSError("cannot write settings")

    with monkeypatch.context() as patch:
        patch.setattr("subforge_app.user_settings.os.replace", _failing_replace)
        patch.setattr(UserSettingsStore, "_replace_group", wipe_then_fail)
        with pytest.raises(OSError, match="cannot write settings"):
            UserSettingsStore().save(dict(saved, theme="light"))

    assert _native().value("transaction/pending_stage") == "rollback"

    later = UserSettingsStore()
    later.save(dict(later.load(), preview_font_size=17))

    assert not _native().value("transaction/pending_stage")
    reloaded = UserSettingsStore().load()
    assert reloaded["theme"] == "dark"
    assert reloaded["preview_font_size"] == 17


def test_commit_refuses_to_overwrite_an_unresolved_rollback() -> None:
    """守卫：任何未经恢复的提交都必须被拒绝，而不是抹掉恢复线索。"""
    store = UserSettingsStore()
    data = store.load()
    native = _native()
    native.setValue("transaction/pending_stage", "rollback")
    native.sync()

    with pytest.raises(OSError, match="rollback"):
        UserSettingsStore()._commit_complete_settings(data)

    assert _native().value("transaction/pending_stage") == "rollback"


def test_a_temporarily_unreadable_snapshot_is_never_overwritten_with_defaults(
    monkeypatch, tmp_path
) -> None:
    """快照被临时占用不等于快照没了：两侧都不许动，本次操作必须明确报错。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    saved["batch_limit"] = 16
    store.save(saved)
    snapshot_path = tmp_path / "ui_settings.json"
    snapshot_before = snapshot_path.read_bytes()

    with monkeypatch.context() as patch:
        _half_failed_rollback(patch, dict(saved, theme="light"))
    assert _native().value("transaction/pending_stage") == "rollback"

    original_read_text = Path.read_text

    def deny_snapshot_read(self, *args, **kwargs):
        # 只堵快照的读路径：临时文件写入与 os.replace 照常可用，模拟杀软扫描或
        # 备份工具造成的短暂共享冲突。
        if self == snapshot_path:
            raise PermissionError(13, "snapshot is locked")
        return original_read_text(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", deny_snapshot_read)
        with pytest.raises(OSError, match="Unable to read the settings snapshot"):
            UserSettingsStore().load()

    # 唯一完好的一份必须逐字节保留，回滚意图也不许被降级掉。
    assert snapshot_path.read_bytes() == snapshot_before
    assert _native().value("transaction/pending_stage") == "rollback"

    # 占用结束后照样能救回用户设置，说明报错不是把存储锁死。
    recovered = UserSettingsStore().load()
    assert recovered["theme"] == "dark"
    assert recovered["batch_limit"] == 16
    assert not _native().value("transaction/pending_stage")


def test_a_missing_snapshot_downgrades_the_rollback_instead_of_locking_the_store(
    monkeypatch, tmp_path
) -> None:
    """快照确实不存在时只剩 QSettings 一份，必须允许降级，不能永久拒绝写入。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)
    snapshot_path = tmp_path / "ui_settings.json"

    with monkeypatch.context() as patch:
        _half_failed_rollback(patch, dict(saved, theme="light"))
    snapshot_path.unlink()

    # 解开守卫靠清标记，不是降级成 commit：commit 阶段本来就会自愈，留着它只会
    # 让下次入口把双写白重写一遍。
    assert UserSettingsStore()._resolve_interrupted_transaction() is True
    assert not _native().value("transaction/pending_stage")

    loaded = UserSettingsStore().load()

    assert not _native().value("transaction/pending_stage")
    assert json.loads(snapshot_path.read_text(encoding="utf-8")) == loaded

    UserSettingsStore().save(dict(loaded, preview_font_size=17))
    assert UserSettingsStore().load()["preview_font_size"] == 17


def test_a_failed_marker_clear_after_recovery_still_returns_restored_settings(
    monkeypatch, tmp_path
) -> None:
    """恢复已经落盘，清标记失败不得把一次成功的恢复变成启动崩溃。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    saved["source_lang"] = "Japanese"
    store.save(saved)

    with monkeypatch.context() as patch:
        _half_failed_rollback(patch, dict(saved, theme="light"))
    assert _native().value("transaction/pending_stage") == "rollback"

    original_stage = UserSettingsStore._set_transaction_stage

    def failing_clear(self, stage, *, digest=""):
        if stage is None:
            raise OSError("cannot clear marker")
        return original_stage(self, stage, digest=digest)

    with monkeypatch.context() as patch:
        patch.setattr(UserSettingsStore, "_set_transaction_stage", failing_clear)
        recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert recovered["source_lang"] == "Japanese"
    assert _native().value("settings/theme") == "dark"
    assert _stored_theme(tmp_path) == "dark"


def test_save_rebuilds_the_emptied_native_store_instead_of_defaulting_it(
    monkeypatch, tmp_path
) -> None:
    """`save()` 曾是唯一不做「QSettings 丢失则从快照重建」的写入入口。

    设置组丢失（注册表清理、配置重建、换机器只带走项目目录）而迁移标记已置位时，
    下一次写入若是 `save()`，未传入的字段会被打回默认值，并用这份残缺结构覆盖掉
    仅存的 `ui_settings.json`——用户配置不可逆丢失且没有任何提示。
    """
    legacy_path = tmp_path / "ui_settings.json"
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", legacy_path)
    UserSettingsStore().save(
        {"theme": "dark", "batch_limit": 16, "source_lang": "Japanese"}
    )

    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("migration/legacy_import_version", 1)
    native.setValue("migration/online_video_import_version", 1)
    native.remove("settings")
    native.sync()

    UserSettingsStore().save({"theme": "light"})

    snapshot = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert snapshot["theme"] == "light", "本次写入的字段照常生效"
    assert snapshot["batch_limit"] == 16
    assert snapshot["source_lang"] == "Japanese"
    assert UserSettingsStore().load()["batch_limit"] == 16


def test_save_still_resets_unlisted_fields_when_the_native_store_is_intact(
    monkeypatch, tmp_path
) -> None:
    """正向对照：原生存储还在时，`save()` 的既有语义不变——调用方给的就是全部。"""
    legacy_path = tmp_path / "ui_settings.json"
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", legacy_path)
    store = UserSettingsStore()
    store.save({"theme": "dark", "batch_limit": 16})
    assert store.load()["batch_limit"] == 16

    store.save({"theme": "light"})

    assert store.load()["batch_limit"] == default_user_settings()["batch_limit"]
    assert store.load()["theme"] == "light"


# ---------------------------------------------------------------------------
# 批次 8a：S2 P3
# ---------------------------------------------------------------------------
def test_an_unchanged_load_does_not_rewrite_the_snapshot(tmp_path) -> None:
    """「两侧都没变就跳过」原本是死代码。

    注册表后端把 bool/float 读回成 ``'true'``/``'0.5'``，原始比较恒不相等，于是
    每次 load() 都白跑一遍临时文件 + os.replace + 事务标记 + 整组重写。
    """
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    store.load()
    first = snapshot_path.read_bytes()
    stat_before = snapshot_path.stat().st_mtime_ns

    store.load()

    assert snapshot_path.read_bytes() == first
    assert snapshot_path.stat().st_mtime_ns == stat_before, "无变更的 load() 不该重写快照"


def test_a_changed_save_still_rewrites_the_snapshot(tmp_path) -> None:
    """正向对照：真有变更时必须照常落盘。"""
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    data = store.load()
    data["source_lang"] = "Japanese"

    store.save(data)

    assert json.loads(snapshot_path.read_text(encoding="utf-8"))["source_lang"] == "Japanese"
    assert store.load()["source_lang"] == "Japanese"


def test_a_snapshot_with_a_bom_is_not_treated_as_corrupt(tmp_path) -> None:
    """记事本存出的 UTF-8 BOM 快照是可读的，不该每次 load() 都留一份备份。

    ``_read_snapshot_mapping`` 用 ``utf-8-sig`` 能读，提交路径却用 ``utf-8``，
    两处判据不一致就会无限堆 ``.before_invalid`` 备份。
    """
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    data = store.load()
    data["source_lang"] = "Japanese"
    store.save(data)
    snapshot_path.write_bytes(
        b"\xef\xbb\xbf" + snapshot_path.read_bytes()
    )

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()

    assert loaded["source_lang"] == "Japanese"
    assert not list(tmp_path.glob("ui_settings.before_invalid*")), "BOM 不是损坏"


def test_a_genuinely_corrupt_snapshot_is_still_backed_up_but_capped(tmp_path) -> None:
    """正向对照：真正损坏的快照照常备份；备份个数必须有上限。"""
    snapshot_path = tmp_path / "ui_settings.json"
    for _ in range(12):
        snapshot_path.write_bytes(b"{invalid")
        UserSettingsStore(legacy_path=snapshot_path).load()

    backups = list(tmp_path.glob("ui_settings.before_invalid*"))
    assert backups, "损坏快照仍要留证据"
    assert len(backups) <= 6


@pytest.mark.parametrize("section", ["theme", "source_lang", "nope"])
def test_update_section_refuses_scalar_and_unknown_sections(tmp_path, section) -> None:
    """写错分组名不是可以静默接受的输入。

    标量槽位被写成字典后，下次 load() 的 ``_coerce`` 会把它救回默认值——用户原本
    的取值就这样被无声吞掉；未知分组则永久留在注册表和快照里。
    """
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    store.load()

    with pytest.raises(ValueError):
        store.update_section(section, {"foo": "bar"})

    snapshot = json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8"))
    assert snapshot["theme"] == default_user_settings()["theme"]
    assert "nope" not in snapshot


def test_update_section_still_accepts_every_real_dict_section(tmp_path) -> None:
    """正向对照：schema 里真实存在的字典分组一律照常写入。"""
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    store.load()
    real_sections = [
        key for key, value in default_user_settings().items() if isinstance(value, dict)
    ]
    assert real_sections

    for name in real_sections:
        store.update_section(name, {})

    assert store.load()["video_form"]["title_template"] == ""


# ------------------------------------------------------------ load() 的读缓存


def _count_native_reads(monkeypatch) -> list[str]:
    """把 `QSettings.value` 的每一次调用记下来，用来数「真的读了注册表几次」。"""
    from PyQt5.QtCore import QSettings as _QSettings

    reads: list[str] = []
    original = _QSettings.value

    def counted(self, key, *args, **kwargs):
        reads.append(str(key))
        return original(self, key, *args, **kwargs)

    monkeypatch.setattr(_QSettings, "value", counted)
    return reads


def test_repeated_loads_do_not_re_read_qsettings(monkeypatch, tmp_path) -> None:
    """一次启动要 load() 三次，读的是同一份数据。

    本机实测三次共 0.128 秒、1728 次 `QSettings.value`，其中后两次纯属重复。
    """
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    first = store.load()

    reads = _count_native_reads(monkeypatch)
    second = store.load()

    assert reads == []
    assert second == first


def test_a_second_store_instance_shares_the_cache(monkeypatch, tmp_path) -> None:
    """三次 load() 分属不同实例（在线视频页每次都新建一个），缓存必须是进程级的。"""
    snapshot_path = tmp_path / "ui_settings.json"
    UserSettingsStore(legacy_path=snapshot_path).load()

    reads = _count_native_reads(monkeypatch)
    UserSettingsStore(legacy_path=snapshot_path).load()

    assert reads == []


def test_the_cache_never_hands_back_the_same_mutable_object(tmp_path) -> None:
    """调用方普遍就地改完再 save()，交出缓存本体会让下一个读者拿到改过的值。"""
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    first = store.load()
    first["theme"] = "tampered"
    first["whisper_transcribe"]["backend"] = "tampered"

    second = store.load()

    assert second["theme"] != "tampered"
    assert second["whisper_transcribe"]["backend"] != "tampered"


def test_save_invalidates_the_cache(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    data = store.load()
    data["theme"] = "dark"
    store.save(data)

    assert store.load()["theme"] == "dark"
    assert UserSettingsStore(legacy_path=snapshot_path).load()["theme"] == "dark"


def test_update_section_invalidates_the_cache(tmp_path) -> None:
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    store.load()

    store.update_section("video_form", {"title_template": "${title}"})

    assert store.load()["video_form"]["title_template"] == "${title}"


def test_a_failed_save_leaves_no_stale_cache(monkeypatch, tmp_path) -> None:
    """save() 抛错时会回滚 QSettings，此刻缓存里任何一份副本都不可信。"""
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    initial = store.load()

    def fail_replace(_source, _destination):
        raise OSError("injected replace failure")

    monkeypatch.setattr("subforge_app.user_settings.os.replace", fail_replace)
    changed = dict(initial)
    changed["theme"] = "light" if initial["theme"] != "light" else "dark"
    with pytest.raises(OSError, match="injected replace failure"):
        store.save(changed)
    monkeypatch.undo()

    reads = _count_native_reads(monkeypatch)
    reloaded = store.load()

    assert reads, "回滚之后的第一次 load() 必须重新读注册表"
    assert reloaded["theme"] == initial["theme"]


def test_the_cache_key_follows_the_qsettings_namespace(monkeypatch, tmp_path) -> None:
    """夹具会把 organization 换成隔离命名空间，换了之后不能读到上一份缓存。"""
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    store.load()

    monkeypatch.setattr(
        "subforge_app.user_settings._QSETTINGS_APP", "UserSettingsTestOther"
    )
    reads = _count_native_reads(monkeypatch)
    UserSettingsStore(legacy_path=snapshot_path).load()

    assert reads, "换了命名空间之后必须重新读注册表"


def test_the_clear_hook_forces_the_next_load_to_hit_qsettings(
    monkeypatch, tmp_path
) -> None:
    """绕过本模块直接改 QSettings 的代码（夹具、诊断工具）靠这个钩子把缓存作废。"""
    snapshot_path = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot_path)
    store.load()

    clear_user_settings_cache()
    reads = _count_native_reads(monkeypatch)
    store.load()

    assert reads


def test_video_form_tag_groups_survive_a_save_and_load(tmp_path) -> None:
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    stored = tag_groups_to_mapping([TagGroup("常用", ("搬运", "熟肉"))])

    store.update_section("video_form", {"tag_groups": stored})

    assert load_tag_groups(store.load()["video_form"]["tag_groups"]) == (
        TagGroup("常用", ("搬运", "熟肉")),
    )


def test_unreadable_tag_group_entries_never_reach_the_page(tmp_path) -> None:
    store = UserSettingsStore(legacy_path=tmp_path / "ui_settings.json")
    good = tag_groups_to_mapping([TagGroup("常用", ("a",))])

    store.update_section("video_form", {"tag_groups": [*good, "not json"]})

    assert store.load()["video_form"]["tag_groups"] == good


def test_a_tool_path_whose_file_is_gone_is_cleared(tmp_path) -> None:
    """组件被收编进托管库后，指向已删除旧文件的手填路径必须让位。

    这些字段优先级高于组件管理器：不清空的话，工具解析会停在一个不存在的文件上，
    用户看到的是「刚装好却报找不到」。
    """
    missing = tmp_path / "tools" / "yt-dlp.exe"
    survivor = tmp_path / "custom" / "ffmpeg.exe"
    survivor.parent.mkdir(parents=True)
    survivor.write_bytes(b"ffmpeg")
    save_online_video_settings(
        OnlineVideoSettings(
            yt_dlp_path=str(missing),
            ffmpeg_path=str(survivor),
        )
    )

    cleared = clear_dangling_tool_paths()

    reloaded = load_online_video_settings()
    assert cleared == ("yt_dlp_path",)
    assert reloaded.yt_dlp_path == ""
    # 用户自己另装的一份还在磁盘上，不属于失效路径。
    assert reloaded.ffmpeg_path == str(survivor)


def test_clearing_tool_paths_is_a_no_op_when_every_file_exists(tmp_path) -> None:
    tool = tmp_path / "ffprobe.exe"
    tool.write_bytes(b"ffprobe")
    save_online_video_settings(OnlineVideoSettings(ffprobe_path=str(tool)))

    assert clear_dangling_tool_paths() == ()
    assert load_online_video_settings().ffprobe_path == str(tool)


# ---------------------------------------------------------------------------
# N-05：commit 标记必须能证明整组真的写完了
# ---------------------------------------------------------------------------
def _die_mid_group_write(self, group, values):
    """整组覆盖写到一半进程就没了：留下非空、但新旧混合的残缺组。

    抛 ``KeyboardInterrupt`` 而不是 ``OSError``：``_commit_complete_settings``
    的回滚挂在 ``except Exception`` 上，BaseException 直接穿出去，正好等于
    「进程在这一刻消失，没有任何回滚跑过」。
    """
    self._settings.remove("settings")
    self._settings.setValue("settings/theme", "light")
    self._settings.sync()
    raise KeyboardInterrupt("process died mid-write")


@pytest.mark.serial
def test_a_commit_marker_over_a_partial_group_rolls_back_to_the_full_snapshot(
    monkeypatch, tmp_path
) -> None:
    """N-05：非空 ≠ 完整。残缺的新旧混合组不得覆盖事务前那份完整快照。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    saved["source_lang"] = "Japanese"
    store.save(saved)
    snapshot_before = (tmp_path / "ui_settings.json").read_text(encoding="utf-8")

    with monkeypatch.context() as patch:
        patch.setattr(UserSettingsStore, "_replace_group", _die_mid_group_write)
        with pytest.raises(KeyboardInterrupt):
            UserSettingsStore().save(dict(saved, theme="light"))

    # 前提：标记停在 commit，组非空但只剩一个键，快照仍是事务前的完整状态。
    assert _native().value("transaction/pending_stage") == "commit"
    assert _native().value("settings/theme") == "light"
    assert _native().value("settings/source_lang") is None
    assert (tmp_path / "ui_settings.json").read_text(
        encoding="utf-8"
    ) == snapshot_before

    clear_user_settings_cache()
    recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert recovered["source_lang"] == "Japanese"
    assert _native().value("settings/source_lang") == "Japanese"
    assert not _native().value("transaction/pending_stage")
    assert json.loads(
        (tmp_path / "ui_settings.json").read_text(encoding="utf-8")
    ) == recovered


@pytest.mark.serial
def test_a_commit_marker_over_the_complete_target_group_still_completes_forward(
    tmp_path,
) -> None:
    """正向对照：组确实等于目标时，仍然以 QSettings 为权威向前完成。"""
    store = UserSettingsStore()
    saved = store.load()
    saved["theme"] = "dark"
    store.save(saved)

    # 只把快照换成旧内容，QSettings 一个字节都不动：这正是「已 sync、未 replace」。
    native = _native()
    native.setValue("transaction/pending_stage", "commit")
    native.setValue("transaction/pending_digest", _settings_digest(store.load()))
    native.sync()
    (tmp_path / "ui_settings.json").write_text('{"theme": "light"}', encoding="utf-8")
    clear_user_settings_cache()

    recovered = UserSettingsStore().load()

    assert recovered["theme"] == "dark"
    assert not _native().value("transaction/pending_stage")


# ---------------------------------------------------------------------------
# N-15：旧键必须在默认值 merge 之前迁移
# ---------------------------------------------------------------------------
@pytest.mark.serial
def test_the_legacy_auto_switch_key_survives_the_default_merge(tmp_path) -> None:
    """N-15：旧键明确为 false 时，升级后不得被新键的默认 true 遮蔽。"""
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video/auto_switch_to_whisper", False)
    native.sync()
    clear_user_settings_cache()

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()

    assert loaded["online_video"]["auto_switch_to_result_page"] is False
    # 迁移之后旧键不再留在存储或快照里。
    assert "auto_switch_to_whisper" not in loaded["online_video"]
    assert (
        QSettings("SubForgeTest", "UserSettingsTest").value(
            "settings/online_video/auto_switch_to_whisper"
        )
        is None
    )
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["online_video"]["auto_switch_to_result_page"] is False


@pytest.mark.serial
def test_an_explicit_new_key_wins_over_a_stale_legacy_key(tmp_path) -> None:
    """正向对照：新键真的存在时，旧键不得反过来把它改回去。"""
    snapshot_path = tmp_path / "ui_settings.json"
    native = QSettings("SubForgeTest", "UserSettingsTest")
    native.setValue("settings/online_video/auto_switch_to_whisper", False)
    native.setValue("settings/online_video/auto_switch_to_result_page", True)
    native.sync()
    clear_user_settings_cache()

    loaded = UserSettingsStore(legacy_path=snapshot_path).load()

    assert loaded["online_video"]["auto_switch_to_result_page"] is True


def test_online_output_directory_round_trips_through_complete_settings(tmp_path):
    snapshot = tmp_path / "ui_settings.json"
    store = UserSettingsStore(legacy_path=snapshot)
    settings = store.load()
    settings["target_lang"] = "French"
    settings["online_video"]["output_dir"] = str(tmp_path / "output")
    settings["online_video"]["retries"] = 7
    store.save(settings)
    saved = store.load()
    assert saved["online_video"]["output_dir"] == str(tmp_path / "output")
    assert json.loads(snapshot.read_text(encoding="utf-8")) == saved
    clear_user_settings_cache()
    recovered = UserSettingsStore(legacy_path=snapshot).load()
    assert recovered == saved and recovered["target_lang"] == "French"
    assert recovered["online_video"]["retries"] == 7
