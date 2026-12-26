from __future__ import annotations

import hashlib
import unicodedata
from time import perf_counter
from pathlib import Path

import pytest

from core.terms import common_word_risk
from core.terms.common_words_en import (
    COMMON_WORDS_EN,
    COMMON_WORDS_EN_CONTENT_SHA256,
    COMMON_WORDS_EN_ENTRY_COUNT,
    COMMON_WORDS_EN_TEXT,
    COMMON_WORDS_EN_VERSION,
)
from core.terms.common_word_risk import (CommonWordLexicon, check_rules, parse_lexicon,
                                         rules_digest, scan_rules)
from core.terms.glossary_save import (RiskConfirmationRequired, SaveDecision,
                                     commit_glossary, prepare_rules, validate_save)
from core.terms.matching import Rule
from core.terms.presets import TermPresetCatalog, TermTables
from core.terms.storage import TermsStore
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.proper_noun_manager import ProperNounManager


@pytest.fixture(autouse=True)
def _use_embedded_fallback_only(monkeypatch):
    monkeypatch.setattr(
        common_word_risk,
        "_load_common_word_backend",
        lambda: (None, "内置词表 test", "fallback-test-digest"),
    )


def decision(rules, operation, target):
    return SaveDecision(check_rules(rules), operation, str(target))


def test_complete_exact_matching_keeps_all_rows_and_inputs():
    rules = [Rule(" SILVER ", "SilverIsMe"), Rule("minute", "Minitech"),
             Rule("silver", "silver", False), Rule("Silver", "SILVER"),
             Rule("SilverIsMe", "silver"), Rule("minite", "X"), Rule("Skilly", "X"),
             Rule("silver apple", "X"), Rule("silver medal", "X"),
             Rule("", "minute"), Rule("中文", "silver")]
    before = [r.to_dict() for r in rules]
    report = check_rules(rules)
    assert report.status == "complete"
    assert [r.row_index for r in report.risks] == [0, 1, 2, 3, 8]
    assert [r.effect_kind for r in report.risks[:4]] == ["different", "different", "identical", "case_only"]
    assert report.risks[2].enabled is False
    assert check_rules(rules) == report
    assert [r.to_dict() for r in rules] == before


def test_nfc_casefold_alignment_without_nfkc_or_punctuation_expansion():
    lexicon = parse_lexicon("# version: test\nAndré\nStraße\nsilver\n".encode("utf-8"))
    report = scan_rules([Rule("Andre\u0301", "X"), Rule("Straße", "X"),
                         Rule("ｓｉｌｖｅｒ", "X"), Rule("sil\u200bver", "X"),
                         Rule("silver!", "X")], lexicon)
    assert [r.row_index for r in report.risks] == [0, 1]


@pytest.mark.parametrize("raw", [b"", b"# version: v1\n", b"minute\n", b"\xff",
                                  b"# version: v1\nminute/AB\n", b"# version: v1\nsilver#tag\n",
                                  b"# version: v1\nsilver\nSILVER\n"])
def test_bad_lexicon_cannot_report_no_risk(tmp_path, raw):
    path = tmp_path / "words.txt"
    path.write_bytes(raw)
    report = check_rules([Rule("Wembuu", "Wembu")], path)
    assert report.status == "unavailable"
    assert report.diagnostic
    with pytest.raises((ValueError, UnicodeError)):
        parse_lexicon(raw)


def test_explicit_missing_lexicon_is_unavailable_but_default_fallback_is_complete(tmp_path):
    path = tmp_path / "words.txt"
    rules = [Rule("minute", "Minitech")]
    assert check_rules(rules, path).status == "unavailable"
    assert check_rules(rules).status == "complete"


@pytest.mark.parametrize("change", ["source", "target", "enable", "order", "safe", "operation", "preset"])
def test_confirmation_invalidates_on_every_snapshot_change(tmp_path, monkeypatch, change):
    rules = [Rule("minute", "Minitech"), Rule("Zzarro", "Zarro")]
    approved = decision(rules, "save", "preset1")
    operation, target = "save", "preset1"
    if change in ("source", "target", "enable"):
        setattr(rules[0], change, False if change == "enable" else "changed")
    elif change == "order":
        rules.reverse()
    elif change == "safe":
        rules[1].target = "new safe target"
    elif change == "operation":
        operation = "export"
    elif change == "preset":
        target = "preset2"
    with pytest.raises(ValueError, match="失效"):
        validate_save(rules, operation, target, approved)


@pytest.mark.parametrize("change", ["version", "digest"])
def test_confirmation_invalidates_when_dictionary_identity_changes(monkeypatch, change):
    identity = {"version": "Hunspell en_US + 内置词表", "digest": "dict-a"}
    monkeypatch.setattr(
        common_word_risk,
        "_load_common_word_backend",
        lambda: (None, identity["version"], identity["digest"]),
    )
    rules = [Rule("minute", "Minitech")]
    approved = decision(rules, "save", "target")
    identity[change] = "dict-b" if change == "digest" else "Hunspell en_GB + 内置词表"
    with pytest.raises(ValueError, match="失效"):
        validate_save(rules, "save", "target", approved)


def test_decisions_are_consumed_and_next_save_requires_new_decision():
    rules = [Rule("minute", "Minitech")]
    approved = decision(rules, "save", "preset")
    validate_save(rules, "save", "preset", approved)
    with pytest.raises(ValueError, match="失效"):
        validate_save(rules, "save", "preset", approved)
    with pytest.raises(RiskConfirmationRequired):
        validate_save(rules, "save", "preset")
    assert rules_digest(rules) != rules_digest([Rule("minute", "Minitech", False)])


def test_prepare_rules_applies_confirmed_rows_and_storage_writes_final_snapshot(tmp_path):
    original = [Rule("minute", "Minitech"), Rule("Zzarro", "Zarro")]
    final = [Rule(rule.source, rule.target, rule.enable) for rule in original]
    final[0].enable = False
    decision = SaveDecision(
        check_rules(final),
        "save",
        str(tmp_path / "terms.json"),
        original_rules_digest=rules_digest(original),
        disabled_rows=(0,),
    )

    prepared = prepare_rules(original, decision)
    assert prepared == final
    assert prepared is not original and prepared[0] is not original[0]
    prepared[1].enable = False
    assert original[1].enable is True
    assert prepare_rules(final, decision) == final
    with pytest.raises(ValueError, match="失效"):
        prepare_rules([Rule("minute", "Changed"), original[1]], decision)

    store = TermsStore(tmp_path / "terms.json", migrate_legacy=False)
    records = [rule.to_dict() for rule in original]
    store.save_section("glossary", records, risk_decision=decision)
    saved = store.load_section("glossary")
    assert [record["source"] for record in saved] == ["minute", "Zzarro"]
    assert [record["enable"] for record in saved] == [False, True]
    with pytest.raises(RiskConfirmationRequired):
        store.save_section("glossary", saved)


def test_programmatic_storage_export_and_copy_require_decision_before_writes(tmp_path):
    store = TermsStore(tmp_path / "terms.json", migrate_legacy=False)
    manager = GlossaryManager(terms_store=store)
    rules = [Rule("minute", "Minitech", False)]
    with pytest.raises(RiskConfirmationRequired):
        store.save_section("glossary", [r.to_dict() for r in rules])
    manager.set_items(rules)
    with pytest.raises(RiskConfirmationRequired):
        manager.auto_save()
    with pytest.raises(RiskConfirmationRequired):
        manager.save(str(tmp_path / "export.json"))
    catalog = TermPresetCatalog(default_path=store.path, presets_dir=tmp_path / "presets",
                                index_path=tmp_path / "presets" / "index.json")
    source = TermTables(manager, ProperNounManager(terms_store=store))
    with pytest.raises(RiskConfirmationRequired):
        catalog.create("copy", source)
    assert not store.path.exists()
    assert not (tmp_path / "export.json").exists()
    assert not (tmp_path / "presets").exists()
    copied = catalog.create("copy", source, risk_decision=decision(rules, "copy", catalog.copy_target("copy")))
    assert catalog.open(copied.id).glossary.rules == rules


def test_commit_failure_rolls_back_manager_and_preserves_both_tables(tmp_path, monkeypatch):
    store = TermsStore(tmp_path / "terms.json", migrate_legacy=False)
    store.save_section("proper_nouns", [{"source": "silver", "target": "银"}])
    manager = GlossaryManager(terms_store=store)
    original = store.path.read_bytes()
    rules = [Rule("minute", "Minitech", False)]
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_document", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            commit_glossary(manager, rules, decision(rules, "save", manager.default_path))
    assert manager.rules == []
    assert not manager.has_pending_changes
    assert store.path.read_bytes() == original
    commit_glossary(manager, rules, decision(rules, "save", manager.default_path))
    assert store.load_section("proper_nouns") == [{"source": "silver", "target": "银"}]
    assert manager.rules == rules
    assert not manager.has_pending_changes


def test_embedded_lexicon_count_content_and_deterministic_order():
    entries = COMMON_WORDS_EN_TEXT.splitlines()
    sort_keys = [unicodedata.normalize("NFC", item.strip()).casefold() for item in entries]
    assert len(entries) == 1918
    assert COMMON_WORDS_EN_ENTRY_COUNT == 1918
    assert sort_keys == sorted(sort_keys)
    assert len(set(sort_keys)) == len(sort_keys) == len(COMMON_WORDS_EN)
    assert {"minute", "silver", "skill", "dream", "flame", "swipe", "leak", "uncle"} <= COMMON_WORDS_EN
    assert COMMON_WORDS_EN_VERSION
    assert COMMON_WORDS_EN_CONTENT_SHA256 == hashlib.sha256(
        COMMON_WORDS_EN_TEXT.encode("utf-8")
    ).hexdigest()


def _configure_synthetic_hunspell(monkeypatch, tmp_path):
    dictionary_dir = tmp_path / "dictionaries"
    dictionary_dir.mkdir()
    (dictionary_dir / "en_US.dic").write_text(
        "2\nwalk/S\nLondon\n", encoding="utf-8"
    )
    (dictionary_dir / "en_US.aff").write_text(
        "SET UTF-8\nSFX S Y 1\nSFX S 0 s .\n", encoding="utf-8"
    )
    monkeypatch.setattr(common_word_risk, "DICTIONARIES_DIR", dictionary_dir)
    monkeypatch.setattr(common_word_risk, "BUILTIN_DICTIONARIES_DIR", tmp_path / "no-builtin")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_ACTIVE_DIR", tmp_path / "no-active")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_PACKAGES_DIR", tmp_path / "no-packages")
    common_word_risk._cached_hunspell_backend.cache_clear()
    monkeypatch.setattr(common_word_risk, "_load_common_word_backend", _REAL_LOAD_COMMON_WORD_BACKEND)

    class SyntheticBackend:
        def __init__(self):
            self.checked = []

        def check(self, word):
            self.checked.append(word)
            return word in {"walk", "walks", "London"}

    backend = SyntheticBackend()
    loads = []

    def load(candidate):
        assert candidate.dictionary_id == "en_US"
        assert "walk/S" in candidate.dic_path.read_text(encoding="utf-8")
        assert "SFX S 0 s ." in candidate.aff_path.read_text(encoding="utf-8")
        loads.append(candidate)
        return backend, ()

    monkeypatch.setattr("core.subtitle_checks.dictionaries.load_hunspell", load)
    return backend, loads, dictionary_dir


_REAL_LOAD_COMMON_WORD_BACKEND = common_word_risk._load_common_word_backend


def test_hunspell_checks_normalized_full_words_and_rejects_capital_only_name(monkeypatch, tmp_path):
    backend, _loads, _directory = _configure_synthetic_hunspell(monkeypatch, tmp_path)
    monkeypatch.setattr(
        common_word_risk,
        "_BUILTIN_LEXICON",
        CommonWordLexicon("en", "test", "test-digest", frozenset()),
    )
    report = check_rules([Rule("walks", "Walks"), Rule("London", "Londonish")])
    assert report.status == "complete"
    assert report.lexicon_version == "Hunspell en_US + 内置词表"
    assert [risk.source for risk in report.risks] == ["walks"]
    assert "walks" in backend.checked
    assert "london" in backend.checked


def test_real_hunspell_word_form_and_capital_only_entry(tmp_path, monkeypatch):
    dictionary_dir = tmp_path / "dictionaries"
    dictionary_dir.mkdir()
    (dictionary_dir / "en_US.dic").write_text(
        "2\nwalk/S\nLondon\n", encoding="utf-8"
    )
    (dictionary_dir / "en_US.aff").write_text(
        "SET UTF-8\nSFX S Y 1\nSFX S 0 s .\n", encoding="utf-8"
    )
    monkeypatch.setattr(common_word_risk, "DICTIONARIES_DIR", dictionary_dir)
    monkeypatch.setattr(common_word_risk, "BUILTIN_DICTIONARIES_DIR", tmp_path / "no-builtin")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_ACTIVE_DIR", tmp_path / "no-active")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_PACKAGES_DIR", tmp_path / "no-packages")
    monkeypatch.setattr(common_word_risk, "_load_common_word_backend", _REAL_LOAD_COMMON_WORD_BACKEND)
    common_word_risk._cached_hunspell_backend.cache_clear()

    report = check_rules([
        Rule("walks", "X"),
        Rule("London", "X"),
        Rule("silver apple", "X"),
    ])
    sources = {risk.source for risk in report.risks}
    assert report.status == "complete"
    assert report.lexicon_version.startswith("Hunspell en_US + 内置词表")
    assert sources == {"walks"}


def test_hunspell_load_failure_falls_back_without_writing_and_is_not_cached(monkeypatch, tmp_path):
    dictionary_dir = tmp_path / "dictionaries"
    dictionary_dir.mkdir()
    (dictionary_dir / "en_US.dic").write_text("1\nwalk/S\n", encoding="utf-8")
    (dictionary_dir / "en_US.aff").write_text("SET UTF-8\n", encoding="utf-8")
    builtin_dir = tmp_path / "no-builtin"
    monkeypatch.setattr(common_word_risk, "DICTIONARIES_DIR", dictionary_dir)
    monkeypatch.setattr(common_word_risk, "BUILTIN_DICTIONARIES_DIR", builtin_dir)
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_ACTIVE_DIR", tmp_path / "no-active")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_PACKAGES_DIR", tmp_path / "no-packages")
    monkeypatch.setattr(common_word_risk, "_load_common_word_backend", _REAL_LOAD_COMMON_WORD_BACKEND)
    common_word_risk._cached_hunspell_backend.cache_clear()
    calls = []

    def fail(_candidate):
        calls.append(True)
        return None, ()

    monkeypatch.setattr("core.subtitle_checks.dictionaries.load_hunspell", fail)
    for _ in range(2):
        report = check_rules([Rule("minute", "Minitech")])
        assert report.status == "complete"
        assert report.lexicon_version.startswith("内置词表 ")
        assert [risk.source for risk in report.risks] == ["minute"]
    assert len(calls) == 2
    assert not builtin_dir.exists()


def test_missing_dictionaries_uses_fallback_without_creating_directories(monkeypatch, tmp_path):
    dictionary_dir = tmp_path / "missing-dictionaries"
    builtin_dir = tmp_path / "missing-builtin"
    monkeypatch.setattr(common_word_risk, "DICTIONARIES_DIR", dictionary_dir)
    monkeypatch.setattr(common_word_risk, "BUILTIN_DICTIONARIES_DIR", builtin_dir)
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_ACTIVE_DIR", tmp_path / "no-active")
    monkeypatch.setattr("core.subtitle_checks.dictionaries.COMPONENT_PACKAGES_DIR", tmp_path / "no-packages")
    monkeypatch.setattr(common_word_risk, "_load_common_word_backend", _REAL_LOAD_COMMON_WORD_BACKEND)
    report = check_rules([Rule("minute", "Minitech")])
    assert report.status == "complete"
    assert [risk.source for risk in report.risks] == ["minute"]
    assert report.lexicon_version.startswith("内置词表 ")
    assert not dictionary_dir.exists()
    assert not builtin_dir.exists()


def test_hunspell_cache_reuses_load_and_dictionary_digest_invalidates_decision(monkeypatch, tmp_path):
    _backend, loads, dictionary_dir = _configure_synthetic_hunspell(monkeypatch, tmp_path)
    rules = [Rule("walks", "Walks")]
    first = check_rules(rules)
    same = check_rules(rules)
    assert first == same
    assert len(loads) == 1

    approved = SaveDecision(first, "save", "target")
    aff_path = dictionary_dir / "en_US.aff"
    aff_path.write_text(
        "SET UTF-8\nSFX S Y 1\nSFX S 0 s .\n# changed\n", encoding="utf-8"
    )
    changed = check_rules(rules)
    assert changed.lexicon_digest != first.lexicon_digest
    assert len(loads) == 2
    with pytest.raises(ValueError, match="失效"):
        validate_save(rules, "save", "target", approved)


def test_empty_rules_skip_hunspell_discovery(monkeypatch):
    monkeypatch.setattr(
        common_word_risk,
        "_load_common_word_backend",
        lambda: pytest.fail("empty glossary must skip Hunspell initialization"),
    )
    report = check_rules([])
    assert report.status == "complete"
    assert report.lexicon_version == f"内置词表 {COMMON_WORDS_EN_VERSION}"


def test_large_offline_scan_records_performance_without_timeout_gate():
    entries = frozenset(f"word{i}" for i in range(5000))
    lexicon = CommonWordLexicon("en", "benchmark", "digest", entries)
    rules = [Rule(f"word{i}", "target") for i in range(1000)]
    start = perf_counter()
    report = scan_rules(rules, lexicon)
    print(f"5000 entries / 1000 rules: {(perf_counter() - start) * 1000:.3f} ms")
    assert len(report.risks) == 1000
