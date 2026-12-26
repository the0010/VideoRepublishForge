from __future__ import annotations

import json
from pathlib import Path
from tests.support import save_glossary_fixture

import pytest

from core.terms.matching import Rule
from core.terms.presets import (
    DEFAULT_PRESET_ID,
    TermPresetCatalog,
    TermTables,
)
from core.terms.storage import TermsStore
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager


def _catalog(tmp_path: Path) -> TermPresetCatalog:
    return TermPresetCatalog(
        default_path=tmp_path / "terms.json",
        presets_dir=tmp_path / "term_presets",
        index_path=tmp_path / "term_presets" / "index.json",
    )


def _tables(path: Path) -> TermTables:
    store = TermsStore(path, migrate_legacy=False)
    return TermTables(
        glossary=GlossaryManager(terms_store=store),
        proper_nouns=ProperNounManager(terms_store=store),
    )


def test_default_preset_maps_directly_to_existing_terms_file(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            {
                "format": "subforge.terms",
                "schema_version": 2,
                "glossary": [{"source": "A", "target": "甲", "enable": True}],
                "proper_nouns": [{"source": "Ada", "target": "艾达"}],
            }
        ),
        encoding="utf-8",
    )

    catalog = _catalog(tmp_path)
    original = terms_path.read_bytes()
    default = catalog.list()[0]
    tables = catalog.open(DEFAULT_PRESET_ID)

    assert default.path == terms_path
    assert [rule.source for rule in tables.glossary.rules] == ["A"]
    assert [entry.source for entry in tables.proper_nouns.entries] == ["Ada"]
    assert terms_path.read_bytes() == original
    assert not (tmp_path / "term_presets").exists()


def test_create_copy_rename_and_delete_preserve_independent_tables(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    source = _tables(tmp_path / "source.json")
    source.glossary.set_items([Rule("A", "甲")])
    source.proper_nouns.set_items([ProperNounEntry("Ada", "艾达")])

    from core.terms.common_word_risk import check_rules
    from core.terms.glossary_save import SaveDecision
    copied = catalog.create("副本", source, risk_decision=SaveDecision(
        check_rules(source.glossary.rules), "copy", catalog.copy_target("副本")))
    opened = catalog.open(copied.id)
    opened.glossary.set_items([Rule("B", "乙")])
    save_glossary_fixture(opened.glossary)

    assert [rule.source for rule in source.glossary.rules] == ["A"]
    assert [entry.source for entry in catalog.open(copied.id).proper_nouns.entries] == ["Ada"]

    catalog.rename(copied.id, "已重命名")
    assert catalog.list()[1].name == "已重命名"
    catalog.delete(copied.id)
    assert [preset.id for preset in catalog.list()] == [DEFAULT_PRESET_ID]
    assert not copied.path.exists()


def test_custom_preset_never_imports_legacy_tables(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.json"
    legacy.write_text('[{"source":"Legacy","target":"旧"}]', encoding="utf-8")
    store = TermsStore(
        tmp_path / "custom.json",
        legacy_glossary_path=legacy,
        migrate_legacy=False,
    )

    assert GlossaryManager(terms_store=store).rules == []
    assert not store.path.exists()


def test_open_rejects_a_partially_unreadable_preset(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    preset = catalog.create("坏预设")
    preset.path.write_text('{"format":"subforge.terms"}', encoding="utf-8")

    with pytest.raises(ValueError, match="无法加载术语预设"):
        catalog.open(preset.id)


def test_default_preset_is_protected(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)

    with pytest.raises(ValueError, match="不能重命名"):
        catalog.rename(DEFAULT_PRESET_ID, "新名字")
    with pytest.raises(ValueError, match="不能删除"):
        catalog.delete(DEFAULT_PRESET_ID)


def test_missing_custom_file_is_a_load_failure(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    preset = catalog.create("稍后丢失")
    preset.path.unlink()

    with pytest.raises(ValueError, match="文件不存在"):
        catalog.open(preset.id)


def test_corrupt_index_cannot_be_overwritten_by_a_mutation(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    catalog.create("现有预设")
    index_path = tmp_path / "term_presets" / "index.json"
    index_path.write_text("{broken", encoding="utf-8")

    assert [preset.id for preset in catalog.list()] == [DEFAULT_PRESET_ID]
    with pytest.raises(ValueError, match="无法读取术语预设索引"):
        catalog.create("不能覆盖")
    assert index_path.read_text(encoding="utf-8") == "{broken"


def test_delete_restores_the_preset_file_when_index_commit_fails(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = _catalog(tmp_path)
    preset = catalog.create("保留我")
    original = preset.path.read_bytes()
    monkeypatch.setattr(
        catalog,
        "_write_index",
        lambda _records: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        catalog.delete(preset.id)

    assert preset.path.read_bytes() == original
