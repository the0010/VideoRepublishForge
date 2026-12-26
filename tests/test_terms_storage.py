"""`terms.json` 的存储契约与 v1 -> v2 迁移（计划 §6.1、§11.1、§14.5）。

固定三件事：

* schema v2 丢弃 ``match_mode``，但条目本身和**顺序**必须原样保留；
* 首次以 v2 覆盖 v1 文件之前留下 ``terms.json.bak`` 原始字节备份；
* 两个 section 仍然各自独立导入/导出，互不覆盖。
"""

from __future__ import annotations

import json
from pathlib import Path
from tests.support import save_glossary_fixture

import pytest

from core.terms.storage import TERMS_SCHEMA_VERSION, TermsStore
from subforge_app.glossary_manager import GlossaryManager
from core.terms.matching import Rule
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager


def _terms_document(*, glossary=None, proper_nouns=None, schema_version=None) -> dict:
    return {
        "format": "subforge.terms",
        "schema_version": (
            TERMS_SCHEMA_VERSION if schema_version is None else schema_version
        ),
        "glossary": glossary or [],
        "proper_nouns": proper_nouns or [],
    }


def _rule(source: str, target: str) -> dict:
    """新 schema 下的一条规则记录：没有 ``match_mode``。"""
    return {"source": source, "target": target, "enable": True}


def _legacy_rule(source: str, target: str) -> dict:
    return {
        "source": source,
        "target": target,
        "match_mode": "partial",
        "enable": True,
    }


# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------
def test_default_store_merges_legacy_files_when_terms_is_missing(tmp_path: Path) -> None:
    legacy_json_dir = tmp_path / "legacy_json"
    (legacy_json_dir / "glossary.json").write_text(
        json.dumps([_legacy_rule("Show", "节目")]),
        encoding="utf-8",
    )
    (legacy_json_dir / "proper_nouns.json").write_text(
        json.dumps([{"source": "Ada", "target": "艾达"}]),
        encoding="utf-8",
    )

    glossary = GlossaryManager()
    proper_nouns = ProperNounManager()
    saved = json.loads((tmp_path / "terms.json").read_text(encoding="utf-8"))

    assert [rule.source for rule in glossary.rules] == ["Show"]
    assert [entry.source for entry in proper_nouns.entries] == ["Ada"]
    assert saved == _terms_document(
        glossary=[_rule("Show", "节目")],
        proper_nouns=[{"source": "Ada", "target": "艾达"}],
    )
    assert (legacy_json_dir / "glossary.json").exists()
    assert (legacy_json_dir / "proper_nouns.json").exists()


def test_v1_document_loads_and_drops_match_mode_but_keeps_order(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                schema_version=1,
                glossary=[
                    _legacy_rule("Aaa", "Bbb"),
                    _legacy_rule("Bbb", "Ccc"),
                    _legacy_rule("Ccc", "Ddd"),
                ],
            )
        ),
        encoding="utf-8",
    )

    glossary = GlossaryManager()

    assert [rule.source for rule in glossary.rules] == ["Aaa", "Bbb", "Ccc"]
    assert not hasattr(glossary.rules[0], "match_mode")
    assert set(glossary.rules[0].to_dict()) == {"source", "target", "enable"}


def test_saving_over_a_v1_file_backs_up_the_original_bytes(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    original = json.dumps(
        _terms_document(schema_version=1, glossary=[_legacy_rule("Show", "节目")])
    )
    terms_path.write_text(original, encoding="utf-8")

    glossary = GlossaryManager()
    glossary.set_items([Rule("New", "新")])
    save_glossary_fixture(glossary)

    backup = terms_path.with_name("terms.json.bak")
    assert backup.exists(), "首次以新 schema 覆盖旧文件前必须留下备份"
    assert backup.read_text(encoding="utf-8") == original
    saved = json.loads(terms_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == TERMS_SCHEMA_VERSION
    assert saved["glossary"] == [_rule("New", "新")]


def test_saving_an_already_v2_file_does_not_create_a_backup(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(_terms_document(glossary=[_rule("Show", "节目")])), encoding="utf-8"
    )

    glossary = GlossaryManager()
    glossary.set_items([Rule("New", "新")])
    save_glossary_fixture(glossary)

    assert not terms_path.with_name("terms.json.bak").exists()


def test_record_order_is_preserved_through_a_save_load_round_trip(tmp_path: Path) -> None:
    """顺序是契约：``A -> B``、``B -> C`` 换个位置结果就不同。"""
    glossary = GlossaryManager()
    glossary.set_items([Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")])
    glossary.auto_save()

    reloaded = GlossaryManager()
    assert [(r.source, r.target) for r in reloaded.rules] == [
        ("Aaa", "Bbb"),
        ("Bbb", "Ccc"),
    ]

    glossary.set_items([Rule("Bbb", "Ccc"), Rule("Aaa", "Bbb")])
    glossary.auto_save()
    assert [r.source for r in GlossaryManager().rules] == ["Bbb", "Aaa"]


def test_unknown_record_fields_are_projected_away(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[
                    {
                        "source": "Show",
                        "target": "节目",
                        "enable": True,
                        "match_mode": "partial",
                        "derived_cache": {"anything": 1},
                    }
                ]
            )
        ),
        encoding="utf-8",
    )

    records = TermsStore(terms_path).load_section("glossary")

    assert records == [_rule("Show", "节目")]


# ---------------------------------------------------------------------------
# 两个 section 的独立性
# ---------------------------------------------------------------------------
def test_existing_terms_document_is_authoritative_over_legacy_files(tmp_path: Path) -> None:
    (tmp_path / "terms.json").write_text(
        json.dumps(_terms_document(glossary=[_rule("Current", "当前")])),
        encoding="utf-8",
    )
    (tmp_path / "legacy_json" / "glossary.json").write_text(
        json.dumps([_legacy_rule("Legacy", "旧")]),
        encoding="utf-8",
    )

    glossary = GlossaryManager()

    assert [rule.source for rule in glossary.rules] == ["Current"]


def test_combined_import_selects_only_the_requested_section(tmp_path: Path) -> None:
    terms_path = tmp_path / "imported_terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[_rule("Show", "节目")],
                proper_nouns=[{"source": "Ada", "target": "艾达"}],
            )
        ),
        encoding="utf-8",
    )

    glossary = GlossaryManager()
    proper_nouns = ProperNounManager()
    glossary.load(str(terms_path))
    proper_nouns.load(str(terms_path))

    assert [rule.source for rule in glossary.rules] == ["Show"]
    assert [entry.source for entry in proper_nouns.entries] == ["Ada"]


def test_import_rejects_the_other_legacy_section(tmp_path: Path) -> None:
    entries_path = tmp_path / "entries.json"
    entries_path.write_text(
        json.dumps({"entries": [{"source": "Ada", "target": "艾达"}]}),
        encoding="utf-8",
    )
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps({"rules": [_rule("Show", "节目")]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="entries"):
        GlossaryManager().load(str(entries_path))
    with pytest.raises(ValueError, match="rules"):
        ProperNounManager().load(str(rules_path))


def test_saving_one_section_preserves_the_other_section(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[_rule("Old", "旧")],
                proper_nouns=[{"source": "Ada", "target": "艾达"}],
            )
        ),
        encoding="utf-8",
    )
    glossary = GlossaryManager()
    glossary.set_items([Rule("New", "新")])

    save_glossary_fixture(glossary)
    saved = json.loads(terms_path.read_text(encoding="utf-8"))

    assert saved["glossary"] == [_rule("New", "新")]
    assert saved["proper_nouns"] == [{"source": "Ada", "target": "艾达"}]


def test_clearing_one_section_keeps_the_document_and_other_section(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[_rule("Show", "节目")],
                proper_nouns=[{"source": "Ada", "target": "艾达"}],
            )
        ),
        encoding="utf-8",
    )
    proper_nouns = ProperNounManager()
    proper_nouns.clear()

    proper_nouns.auto_save()
    saved = json.loads(terms_path.read_text(encoding="utf-8"))

    assert saved["glossary"] == [_rule("Show", "节目")]
    assert saved["proper_nouns"] == []


def test_section_export_remains_a_legacy_flat_array(tmp_path: Path) -> None:
    export_path = tmp_path / "glossary-export.json"
    glossary = GlossaryManager()
    glossary.set_items([Rule("Show", "节目")])

    from core.terms.common_word_risk import check_rules
    from core.terms.glossary_save import SaveDecision
    glossary.export_items(glossary.rules, str(export_path), decision=SaveDecision(
        check_rules(glossary.rules), "export", str(export_path)))

    assert json.loads(export_path.read_text(encoding="utf-8")) == [_rule("Show", "节目")]


def test_proper_noun_export_remains_a_legacy_flat_array(tmp_path: Path) -> None:
    export_path = tmp_path / "proper-nouns-export.json"
    proper_nouns = ProperNounManager()
    proper_nouns.set_items([ProperNounEntry("Ada", "艾达")])

    proper_nouns.save(str(export_path))

    assert json.loads(export_path.read_text(encoding="utf-8")) == [
        {"source": "Ada", "target": "艾达", "enable": True}
    ]


# ---------------------------------------------------------------------------
# 失败保护
# ---------------------------------------------------------------------------
def test_failed_canonical_load_is_not_overwritten_by_auto_save(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    original = b'{"format":"subforge.terms","schema_version":999}'
    terms_path.write_bytes(original)

    glossary = GlossaryManager()
    glossary.auto_save()

    assert glossary.rules == []
    assert terms_path.read_bytes() == original


def test_terms_schema_version_must_be_an_integer(tmp_path: Path) -> None:
    terms_path = tmp_path / "float-version.json"
    document = _terms_document()
    document["schema_version"] = 2.0
    terms_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="schema_version"):
        GlossaryManager().load(str(terms_path))


def test_default_and_explicit_paths_extract_the_correct_sections(tmp_path: Path) -> None:
    """同一份 terms.json，走默认路径和走显式路径必须抽出同样的两个 section。

    默认路径由 `conftest.isolated_persistent_storage` 指到 `tmp_path/terms.json`，
    与这里显式写入的是同一个文件，所以两条路径的结果应当逐字段相等。
    """
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[_rule("Show", "节目")],
                proper_nouns=[{"source": "Ada", "target": "艾达"}],
            )
        ),
        encoding="utf-8",
    )

    default_glossary = GlossaryManager()
    default_proper_nouns = ProperNounManager()
    explicit_glossary = GlossaryManager(default_path=str(terms_path))
    explicit_proper_nouns = ProperNounManager(default_path=str(terms_path))

    assert [rule.source for rule in default_glossary.rules] == ["Show"]
    assert [entry.source for entry in default_proper_nouns.entries] == ["Ada"]
    assert [rule.source for rule in explicit_glossary.rules] == ["Show"]
    assert [entry.source for entry in explicit_proper_nouns.entries] == ["Ada"]


# ---------------------------------------------------------------------------
# 字段类型校验（批次 7a / S1 P2）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "record",
    [
        {"source": "Ada", "target": None, "enable": True},
        {"source": 123, "target": "艾达", "enable": True},
        {"source": "Ada", "target": "艾达", "enable": "yes"},
    ],
)
def test_non_string_term_fields_are_rejected_at_load(tmp_path: Path, record) -> None:
    """`Rule.from_dict` 对任何值都会 `str()`：`target: null` 会变成字面量 "None"
    并被真的替换进字幕，而且这条路径不触发只读保护，坏值还会被写回。"""
    terms_path = tmp_path / "bad-types.json"
    terms_path.write_text(
        json.dumps(_terms_document(glossary=[record])), encoding="utf-8"
    )

    with pytest.raises(ValueError):
        TermsStore(path=terms_path).load_section("glossary")


def test_valid_term_records_still_load(tmp_path: Path) -> None:
    """正向对照：合法记录照常通过，校验没有把正常数据一起挡掉。"""
    terms_path = tmp_path / "good-types.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                glossary=[_rule("Show", "节目")],
                proper_nouns=[{"source": "Ada", "target": "艾达"}],
            )
        ),
        encoding="utf-8",
    )
    store = TermsStore(path=terms_path)
    assert store.load_section("glossary") == [
        {"source": "Show", "target": "节目", "enable": True}
    ]
    assert store.load_section("proper_nouns") == [{"source": "Ada", "target": "艾达"}]


def test_null_target_never_becomes_the_literal_string_none(tmp_path: Path) -> None:
    terms_path = tmp_path / "terms.json"
    original = json.dumps(
        _terms_document(glossary=[{"source": "Ada", "target": None, "enable": True}])
    ).encode("utf-8")
    terms_path.write_bytes(original)

    glossary = GlossaryManager()
    assert [rule.target for rule in glossary.rules] == []

    glossary.auto_save()
    assert terms_path.read_bytes() == original, "坏值不得被自动保存原样写回"


def test_proper_noun_enable_state_round_trips_and_legacy_entries_default_on(
    tmp_path: Path,
) -> None:
    terms_path = tmp_path / "terms.json"
    terms_path.write_text(
        json.dumps(
            _terms_document(
                proper_nouns=[
                    {"source": "Ada", "target": "艾达"},
                    {"source": "Grace", "target": "格蕾丝", "enable": False},
                ]
            )
        ),
        encoding="utf-8",
    )

    manager = ProperNounManager(
        terms_store=TermsStore(path=terms_path, migrate_legacy=False)
    )
    assert [entry.enable for entry in manager.entries] == [True, False]

    manager.auto_save()
    saved = json.loads(terms_path.read_text(encoding="utf-8"))
    assert [entry["enable"] for entry in saved["proper_nouns"]] == [True, False]
    reloaded = ProperNounManager(
        terms_store=TermsStore(path=terms_path, migrate_legacy=False)
    )
    assert [entry.enable for entry in reloaded.entries] == [True, False]
    assert [entry.source for entry in reloaded.entries] == ["Ada", "Grace"]
    assert "Grace" not in reloaded.get_prompt_text()
