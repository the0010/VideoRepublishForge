from __future__ import annotations

import json
import logging

import pytest

from core.terms.presets import DEFAULT_PRESET_ID, TermPresetCatalog
from gui.main_window import MainWindow
from subforge_app.user_settings import UserSettingsStore, clear_user_settings_cache


pytestmark = pytest.mark.serial


def _terms(source: str) -> str:
    return json.dumps({
        "format": "subforge.terms",
        "schema_version": 2,
        "glossary": [{"source": source, "target": "保留规则", "enable": True}],
        "proper_nouns": [{"source": "Ada", "target": "艾达"}],
    }, ensure_ascii=False)


@pytest.mark.parametrize("stage", ["startup", "reload"])
def test_deleted_saved_preset_recovers_default_and_preserves_complete_settings(
    qtbot, caplog, tmp_path, stage,
):
    catalog = TermPresetCatalog()
    default_path = catalog.list()[0].path
    default_path.write_text(_terms("DefaultRule"), encoding="utf-8")
    removed = catalog.create("已删除预设")
    retained = catalog.create("保留预设")
    retained.path.write_text(_terms("RetainedRule"), encoding="utf-8")
    catalog.delete(removed.id)
    preserved = {
        path: path.read_bytes()
        for path in (default_path, retained.path, tmp_path / "term_presets/index.json")
    }
    store = UserSettingsStore()
    saved = store.load()
    saved.update(current_term_preset_id=removed.id, window_surface_opacity=37,
                 batch_limit=43, future_setting={"keep": "value"})
    store.save(saved)
    if stage == "reload":
        initial = dict(saved, current_term_preset_id=retained.id)
        store.save(initial)
        window = MainWindow()
        qtbot.addWidget(window)
        assert window._current_term_preset_id == retained.id
        store.save(saved)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        if stage == "startup":
            window = MainWindow()
            qtbot.addWidget(window)
        else:
            window._load_ui_settings()

    assert window._startup_complete
    assert window._current_term_preset_id == DEFAULT_PRESET_ID
    assert window.term_preset_combo.currentData() == DEFAULT_PRESET_ID
    assert [rule.source for rule in window.glossary.rules] == ["DefaultRule"]
    assert [entry.source for entry in window.proper_noun_manager.entries] == ["Ada"]
    expected = dict(saved, current_term_preset_id=DEFAULT_PRESET_ID)
    assert json.loads((tmp_path / "ui_settings.json").read_text(encoding="utf-8")) == expected
    assert store._settings.value("settings/current_term_preset_id") == DEFAULT_PRESET_ID
    clear_user_settings_cache()
    assert store.load() == expected
    assert {path: path.read_bytes() for path in preserved} == preserved
    assert not removed.path.exists()
    records = [record for record in caplog.records if record.name == "gui.main_window"]
    assert any("默认预设" in record.message and removed.id in record.message for record in records)
    assert all(record.levelno < logging.ERROR and record.exc_info is None for record in records)

    caplog.clear()
    window._load_ui_settings()
    assert not any(removed.id in record.message for record in caplog.records)


@pytest.mark.parametrize("failure", ["missing_file", "corrupt_file"])
def test_unreadable_saved_preset_keeps_load_error_and_original_terms(
    qtbot, caplog, failure,
):
    catalog = TermPresetCatalog()
    default_path = catalog.list()[0].path
    default_path.write_text(_terms("DefaultRule"), encoding="utf-8")
    original = default_path.read_bytes()
    preset = catalog.create("无法读取预设")
    if failure == "missing_file":
        preset.path.unlink()
    else:
        preset.path.write_text('{"format":"subforge.terms"}', encoding="utf-8")
    store = UserSettingsStore()
    saved = store.load()
    saved["current_term_preset_id"] = preset.id
    store.save(saved)

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window = MainWindow()
        qtbot.addWidget(window)

    assert window._startup_complete
    assert window._current_term_preset_id == DEFAULT_PRESET_ID
    assert store.load()["current_term_preset_id"] == DEFAULT_PRESET_ID
    assert default_path.read_bytes() == original
    assert any(record.levelno == logging.ERROR and record.exc_info
               and preset.id in record.message for record in caplog.records)
    assert preset.id in {item.id for item in catalog.list()}
