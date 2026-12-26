"""英语词层的准入顺序与合并语义（计划 §3、§4.5、§14.1）。

复刻 ``SpellChecker.IsWordCorrect`` / ``SpellCheckWordLists`` 的排除顺序：

1. AllowedTokens  2. URL/邮箱/hashtag  3. 数字/货币/百分比  4. 名称
5. HTML/ASSA 标签内文本  6. 用户普通词  7. 用户多词短语  8. Hunspell
9. 首尾撇号剥离后的重试

Hunspell 默认只加载**一套**（``en_US``），用户可以在设置里多勾几套换取「英式拼写
不被误报」；判定层按多后端合并写（任一套接受即已知），一套和多套走同一条路径。
测试全部使用假词典，不读 ``local_data/dictionaries/``。
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.subtitle_checks.dictionaries as dictionaries_module

from core.subtitle_checks.subtitle_edit_tokenizer import (
    SpellCheckWord,
    split_spell_check_words,
)
from core.subtitle_checks.dictionaries import (
    collect_files,
    discover_english_hunspell,
    discover_hunspell,
)
from subforge_app.components.installer import install_component_files
from core.subtitle_checks.word_lists import (
    EnglishWordLists,
    build_word_lists,
    is_email_url_or_hashtag,
    is_number,
    normalize_user_dictionary_word,
)


class FakeBackend:
    """最小 :class:`SpellBackend`：只认给定的词。"""

    def __init__(self, identity: str, known=(), suggestions=()):
        self.identity = identity
        self._known = {word.lower() for word in known}
        self._suggestions = list(suggestions)

    def check(self, word: str) -> bool:
        return word.lower() in self._known

    def suggest(self, word: str, limit: int = 8):
        return self._suggestions[:limit]


def _lists(**kwargs) -> EnglishWordLists:
    return EnglishWordLists(**kwargs)


def _is_correct(word_lists: EnglishWordLists, text: str, target: str) -> bool:
    words = split_spell_check_words(text)
    index = next(i for i, w in enumerate(words) if w.text == target)
    return word_lists.is_word_correct(words[index], text, words, index)


# ---------------------------------------------------------------------------
# 排除层
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("token", ["&", "—", "–", "…"])
def test_allowed_tokens_are_always_correct(token):
    assert _lists().is_word_correct(SpellCheckWord(token, 0), token, [], 0)


@pytest.mark.parametrize(
    "word", ["ada@example.com", "https://example.com", "example.com/x", "#tag_1"]
)
def test_urls_emails_and_hashtags_are_excluded(word):
    assert is_email_url_or_hashtag(word)


@pytest.mark.parametrize("word", ["12", "1,234", "3.5", "-7", "50%", "$12.50"])
def test_numbers_currency_and_percentages_are_excluded(word):
    assert is_number(word)


def test_a_plain_unknown_word_is_reported():
    assert not _lists(backends=(FakeBackend("en_US", known=["hello"]),)).is_word_correct(
        SpellCheckWord("Zzarro", 0), "Zzarro", [], 0
    )


# ---------------------------------------------------------------------------
# 名称层
# ---------------------------------------------------------------------------
def test_a_plain_name_is_accepted():
    assert _is_correct(_lists(names={"Wembuu"}), "Wembuu arrives", "Wembuu")


def test_uppercase_variant_of_a_name_is_accepted():
    assert _is_correct(_lists(names={"Wembuu"}), "WEMBUU arrives", "WEMBUU")


def test_possessive_variants_of_a_name_are_accepted():
    word_lists = _lists(names={"Wembuu"})
    assert _is_correct(word_lists, "Wembuu's hat", "Wembuu's")
    assert _is_correct(word_lists, "Wembuu’s hat", "Wembuu’s")


def test_possessive_of_a_name_already_ending_in_s():
    assert _is_correct(_lists(names={"Jones"}), "Jones' hat", "Jones'")


def test_multi_word_name_admits_its_component_tokens():
    """名称表含 ``Bani Suwayf`` 且**这一行**出现完整形式时，两个 token 都放行。"""
    word_lists = _lists(multi_names={"Bani Suwayf"})
    text = "Bani Suwayf is a city"
    assert _is_correct(word_lists, text, "Bani")
    assert _is_correct(word_lists, text, "Suwayf")


def test_a_component_token_alone_is_still_unknown():
    """完整形式不在本行时，组成 token 不能靠多词名称蒙混过关。"""
    word_lists = _lists(multi_names={"Bani Suwayf"})
    assert not _is_correct(word_lists, "Bani arrives alone", "Bani")


def test_hyphenated_name_admits_its_parts_when_the_whole_is_present():
    word_lists = _lists(names={"Soo-bin"})
    text = "Soo-bin arrives"
    assert _is_correct(word_lists, text, "Soo")
    assert _is_correct(word_lists, text, "bin")


def test_dotted_name_admits_its_parts_when_the_whole_is_present():
    word_lists = _lists(names={"St.Clair"})
    text = "St.Clair arrives"
    assert _is_correct(word_lists, text, "St")
    assert _is_correct(word_lists, text, "Clair")


def test_project_proper_nouns_count_as_names_regardless_of_case():
    word_lists = _lists(project_names={"Wembuu"})
    assert _is_correct(word_lists, "wembuu arrives", "wembuu")
    assert _is_correct(word_lists, "WEMBUU arrives", "WEMBUU")


def test_with_project_names_returns_a_new_snapshot_and_revision():
    base = _lists(names={"Wembuu"}, revision="base")
    updated = base.with_project_names(["Zzarro"])

    assert "Zzarro" in updated.project_names
    assert base.project_names == set(), "原快照不被修改"
    assert updated.revision != base.revision


# ---------------------------------------------------------------------------
# 用户词层
# ---------------------------------------------------------------------------
def test_user_words_are_normalized_before_lookup():
    word_lists = _lists(user_words={"zzarro"})
    assert _is_correct(word_lists, "Zzarro arrives", "Zzarro")


def test_user_phrases_only_look_at_the_immediate_neighbours():
    word_lists = _lists(user_phrases={"zzarro qqxx"})
    assert _is_correct(word_lists, "Zzarro Qqxx here", "Zzarro")
    assert _is_correct(word_lists, "Zzarro Qqxx here", "Qqxx")
    assert not _is_correct(word_lists, "Zzarro then Qqxx", "Zzarro")


def test_normalize_user_dictionary_word_strips_and_lowercases():
    assert normalize_user_dictionary_word("  Wembuu​ ") == "wembuu"
    assert normalize_user_dictionary_word("   ") == ""


# ---------------------------------------------------------------------------
# Hunspell 合并
# ---------------------------------------------------------------------------
def test_any_of_the_english_dictionaries_accepting_is_enough():
    """判定层的多后端合并语义：任一套接受即已知词。

    默认只装一套（``en_US``），所以这条现在不会被真实配置触发；保留它是为了
    以后接词典选择入口、或允许同时启用多套时，合并语义仍然成立。
    """
    word_lists = _lists(
        backends=(
            FakeBackend("en_US", known=["color"]),
            FakeBackend("en_GB", known=["colour"]),
        )
    )
    assert word_lists.do_spell("color")
    assert word_lists.do_spell("colour")
    assert not word_lists.do_spell("kolor")


def test_suggestions_merge_across_backends_without_duplicates():
    word_lists = _lists(
        backends=(
            FakeBackend("en_AU", suggestions=["Wembu", "Wemb"]),
            FakeBackend("en_US", suggestions=["Wembu", "Wembley"]),
        )
    )
    assert word_lists.suggest("Wembuu") == ("Wembu", "Wemb", "Wembley")


def test_suggestion_order_is_deterministic_across_calls():
    word_lists = _lists(
        backends=(
            FakeBackend("en_AU", suggestions=["b", "a"]),
            FakeBackend("en_US", suggestions=["c"]),
        )
    )
    assert word_lists.suggest("x") == word_lists.suggest("x") == ("b", "a", "c")


def test_suggestions_respect_the_limit():
    word_lists = _lists(backends=(FakeBackend("en_US", suggestions=list("abcdefghij")),))
    assert len(word_lists.suggest("x", limit=3)) == 3


def test_no_backend_means_no_suggestions():
    assert _lists().suggest("anything") == ()


def test_quoted_word_is_retried_without_its_apostrophes():
    word_lists = _lists(backends=(FakeBackend("en_US", known=["ridder"]),))
    assert _is_correct(word_lists, "'ridder here", "'ridder")


# ---------------------------------------------------------------------------
# 从磁盘构建词层
# ---------------------------------------------------------------------------
def _write_dictionary_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "dictionaries"
    directory.mkdir()
    (directory / "en_names.xml").write_text(
        """<names>
  <name>Wembuu</name>
  <name>Bani Suwayf</name>
  <name>Bill</name>
  <blacklist><name>Bill</name></blacklist>
</names>""",
        encoding="utf-8",
    )
    (directory / "en_US_se.xml").write_text(
        """<words>
  <word>zzarro</word>
  <word>rock n roll</word>
</words>""",
        encoding="utf-8",
    )
    return directory


def test_build_word_lists_reads_names_multi_names_and_user_words(tmp_path):
    word_lists = build_word_lists(_write_dictionary_dir(tmp_path), check_spelling=False)

    assert "Wembuu" in word_lists.names
    assert "Bani Suwayf" in word_lists.multi_names
    assert "zzarro" in word_lists.user_words
    assert "rock n roll" in word_lists.user_phrases


def test_blacklisted_names_are_removed_after_every_source_is_loaded(tmp_path):
    word_lists = build_word_lists(_write_dictionary_dir(tmp_path), check_spelling=False)
    assert "Bill" not in word_lists.names


def test_a_missing_directory_degrades_to_a_diagnostic_not_an_exception(tmp_path):
    word_lists = build_word_lists(tmp_path / "does-not-exist")

    assert not word_lists.spell_available
    codes = {diagnostic.code for diagnostic in word_lists.diagnostics}
    assert "dictionary_directory_missing" in codes


def test_default_discovery_degrades_when_the_builtin_source_is_missing(
    tmp_path, monkeypatch
):
    target = tmp_path / "runtime-dictionaries"
    monkeypatch.setattr(
        dictionaries_module, "BUILTIN_DICTIONARIES_DIR", tmp_path / "missing-source"
    )
    monkeypatch.setattr(dictionaries_module, "DICTIONARIES_DIR", target)

    candidates, diagnostics = discover_hunspell(
        packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )

    assert candidates == ()
    assert "builtin_dictionary_bootstrap_failed" in {
        diagnostic.code for diagnostic in diagnostics
    }


def test_explicit_discovery_directory_never_runs_builtin_bootstrap(
    tmp_path, monkeypatch
):
    directory = _write_dictionary_dir(tmp_path)
    called = []
    monkeypatch.setattr(
        dictionaries_module,
        "ensure_builtin_en_us",
        lambda *args: called.append(args),
    )

    discover_hunspell(
        directory,
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    assert called == []


def test_disabling_spell_check_skips_loading_hunspell(tmp_path):
    word_lists = build_word_lists(_write_dictionary_dir(tmp_path), check_spelling=False)
    assert not word_lists.spell_available
    assert "spell_check_disabled" in {d.code for d in word_lists.diagnostics}


def test_a_broken_xml_disables_only_that_source(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    (directory / "en_broken_user.xml").write_text("<words><word>", encoding="utf-8")

    word_lists = build_word_lists(directory, check_spelling=False)

    assert "zzarro" in word_lists.user_words, "其它来源不受影响"
    assert "xml_parse_failed" in {d.code for d in word_lists.diagnostics}


def test_xml_with_a_dtd_is_refused(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    (directory / "en_dtd_user.xml").write_text(
        '<!DOCTYPE words [<!ENTITY x "y">]><words><word>x</word></words>',
        encoding="utf-8",
    )

    word_lists = build_word_lists(directory, check_spelling=False)
    assert "xml_dtd_rejected" in {d.code for d in word_lists.diagnostics}


# ---------------------------------------------------------------------------
# Hunspell 选套（对齐 Subtitle Edit 的单词典模型）
# ---------------------------------------------------------------------------
def _write_hunspell_pairs(directory: Path, *dictionary_ids: str) -> None:
    for dictionary_id in dictionary_ids:
        (directory / f"{dictionary_id}.dic").write_text("1\nword\n", encoding="utf-8")
        (directory / f"{dictionary_id}.aff").write_text("SET UTF-8\n", encoding="utf-8")


def test_only_one_hunspell_is_loaded_even_when_several_are_present(tmp_path):
    """Subtitle Edit 的 ``SpellChecker`` 只持有一个 ``_hunspellWeCantSpell``。

    六套 ``en_*`` 全加载会让加载耗时和求建议耗时都变成六倍——纯 Python 的
    spylls 本来就慢，六倍之后一次检查就卡到分钟级。
    """
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_AU", "en_GB", "en_US", "en_ZA")

    files, _ = collect_files(directory)

    assert [c.dictionary_id for c in files.hunspell] == ["en_US"]
    assert len(files.available_hunspell) == 4, "候选清单保留完整，供以后的选择入口用"
    assert [p.name for p in files.all_paths if p.suffix == ".dic"] == ["en_US.dic"]


def test_a_missing_default_dictionary_falls_back_and_says_so(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_ZA")

    files, diagnostics = collect_files(directory)

    assert [c.dictionary_id for c in files.hunspell] == ["en_GB"]
    assert "dictionary_default_missing" in {d.code for d in diagnostics}


def test_the_dictionary_can_be_chosen_explicitly(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US")

    files, diagnostics = collect_files(directory, "en_GB")

    assert [c.dictionary_id for c in files.hunspell] == ["en_GB"]
    assert diagnostics == ()


def test_generic_discovery_includes_non_english_but_english_facade_does_not(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_US", "fr")
    managed = tmp_path / "managed"

    all_candidates, _ = discover_hunspell(
        directory,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )
    english, _ = discover_english_hunspell(
        directory,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    assert [candidate.dictionary_id for candidate in all_candidates] == ["en_US", "fr"]
    assert [candidate.dictionary_id for candidate in english] == ["en_US"]


def test_managed_dictionary_wins_over_legacy_duplicate(tmp_path):
    legacy = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(legacy, "fr")
    managed = tmp_path / "managed"
    aff = tmp_path / "managed-fr.aff"
    dic = tmp_path / "managed-fr.dic"
    aff.write_text("SET UTF-8\n", encoding="utf-8")
    dic.write_text("1\nmanaged\n", encoding="utf-8")
    package = install_component_files(
        "hunspell:fr",
        "revision1",
        [(aff, "fr.aff"), (dic, "fr.dic")],
        required_files=("fr.aff", "fr.dic"),
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    candidates, _ = discover_hunspell(
        legacy,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    assert len(candidates) == 1
    assert candidates[0].dictionary_id == "fr"
    assert candidates[0].dic_path == package / "fr.dic"


def test_non_english_dictionary_is_not_enabled_without_explicit_selection(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "fr")

    default_files, default_diagnostics = collect_files(directory)
    selected_files, selected_diagnostics = collect_files(directory, "fr")

    assert default_files.hunspell == []
    assert "dictionary_default_missing" in {item.code for item in default_diagnostics}
    assert [candidate.dictionary_id for candidate in selected_files.hunspell] == ["fr"]
    assert selected_diagnostics == ()


# ---------------------------------------------------------------------------
# 多套词典（用户可以拿加载时间换英式拼写不被误报）
# ---------------------------------------------------------------------------
def test_several_dictionaries_can_be_enabled_at_once(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_AU", "en_GB", "en_US", "en_ZA")

    files, diagnostics = collect_files(directory, ("en_US", "en_GB"))

    assert [c.dictionary_id for c in files.hunspell] == ["en_GB", "en_US"]
    assert diagnostics == ()
    assert [p.name for p in files.all_paths if p.suffix == ".dic"] == [
        "en_GB.dic",
        "en_US.dic",
    ]


def test_enabled_order_follows_the_directory_not_the_request(tmp_path):
    """建议合并顺序跟着加载顺序走，勾选先后不能影响它。

    否则同一份字幕、同一组词典，只因为用户当初先点了 en_GB 还是先点了 en_US，
    展开同一条拼写错误就会看到顺序不同的建议列表。
    """
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US", "en_ZA")

    forward, _ = collect_files(directory, ("en_US", "en_ZA", "en_GB"))
    backward, _ = collect_files(directory, ("en_GB", "en_ZA", "en_US"))

    assert [c.dictionary_id for c in forward.hunspell] == ["en_GB", "en_US", "en_ZA"]
    assert [c.dictionary_id for c in forward.hunspell] == [
        c.dictionary_id for c in backward.hunspell
    ]


def test_a_single_string_is_one_id_not_six_letters(tmp_path):
    """``str`` 也是 ``Sequence[str]``，被逐字符拆开会一路静默走到"一套都没匹配上"。"""
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US")

    files, diagnostics = collect_files(directory, "en_US")

    assert [c.dictionary_id for c in files.hunspell] == ["en_US"]
    assert diagnostics == ()


def test_an_unavailable_id_is_skipped_and_said_so(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US")

    files, diagnostics = collect_files(directory, ("en_US", "en_NZ"))

    assert [c.dictionary_id for c in files.hunspell] == ["en_US"]
    assert [d.code for d in diagnostics] == ["dictionary_missing"]
    assert "en_NZ" in diagnostics[0].message


def test_every_requested_id_missing_falls_back_to_the_first_candidate(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_ZA")

    files, diagnostics = collect_files(directory, ("en_US", "en_NZ"))

    assert [c.dictionary_id for c in files.hunspell] == ["en_GB"]
    assert [d.code for d in diagnostics] == ["dictionary_default_missing"]


def test_backend_count_follows_the_enabled_dictionaries(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US", "en_ZA")

    one = build_word_lists(directory, dictionary_ids=("en_US",))
    three = build_word_lists(directory, dictionary_ids=("en_US", "en_GB", "en_ZA"))

    assert [b.identity for b in one.backends] == ["en_US"]
    assert [b.identity for b in three.backends] == ["en_GB", "en_US", "en_ZA"]


def test_the_disk_cache_separates_enabled_combinations(tmp_path):
    """缓存 key 里的 file_revision 摘的是实际加载的 dic/aff，换组合自然换 key。

    所以设置页改完词典不需要 ``clear_word_list_cache()``——那反而会把别的
    目录、别的组合已经付过一遍加载代价的词层一起丢掉。
    """
    directory = _write_dictionary_dir(tmp_path)
    _write_hunspell_pairs(directory, "en_GB", "en_US")

    single = build_word_lists(directory, dictionary_ids=("en_US",))
    both = build_word_lists(directory, dictionary_ids=("en_US", "en_GB"))

    assert single.revision != both.revision
    assert single.revision == build_word_lists(
        directory, dictionary_ids=("en_US",)
    ).revision
    assert len(single.backends) == 1 and len(both.backends) == 2


def test_revision_changes_when_project_names_change(tmp_path):
    directory = _write_dictionary_dir(tmp_path)
    base = build_word_lists(directory, check_spelling=False)
    other = build_word_lists(directory, project_names=["Zzarro"], check_spelling=False)

    assert base.revision != other.revision
    assert base.revision == build_word_lists(directory, check_spelling=False).revision


def test_a_dtd_pushed_past_the_head_window_is_still_refused(tmp_path):
    """DTD 守卫必须扫全文：XML 允许在根元素前放任意长的注释。

    只看前 4096 字节时，一段长注释就能把 DOCTYPE 顶出窗口，交给 expat 去展开
    无上限的内部实体。
    """
    directory = _write_dictionary_dir(tmp_path)
    padding = "<!-- " + "p" * 6000 + " -->"
    (directory / "en_fardtd_user.xml").write_text(
        f'{padding}<!DOCTYPE words [<!ENTITY x "y">]><words><word>x</word></words>',
        encoding="utf-8",
    )

    word_lists = build_word_lists(directory, check_spelling=False)

    assert "xml_dtd_rejected" in {d.code for d in word_lists.diagnostics}
    assert "zzarro" in word_lists.user_words, "正向对照：其它来源不受影响"


def test_a_long_comment_without_a_dtd_still_parses(tmp_path):
    """正向对照：只是长，没有 DTD 的文件不能被误拒。"""
    directory = _write_dictionary_dir(tmp_path)
    padding = "<!-- " + "p" * 6000 + " -->"
    (directory / "en_long_user.xml").write_text(
        f"{padding}<words><word>qqlong</word></words>", encoding="utf-8"
    )

    word_lists = build_word_lists(directory, check_spelling=False)

    assert "qqlong" in word_lists.user_words
    assert "xml_dtd_rejected" not in {d.code for d in word_lists.diagnostics}


def test_user_phrases_lookup_handles_the_first_and_last_word(tmp_path):
    """短语判定改成集合查找后，首/末词的 ``-`` 哨兵语义必须不变。"""
    word_lists = _lists(user_phrases={"zzarro qqxx"})
    assert _is_correct(word_lists, "Zzarro Qqxx", "Zzarro"), "首词看后邻"
    assert _is_correct(word_lists, "Zzarro Qqxx", "Qqxx"), "末词看前邻"
    assert not _is_correct(word_lists, "- Zzarro", "Zzarro"), "哨兵不得凑成短语"
