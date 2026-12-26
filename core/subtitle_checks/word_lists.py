"""合并英语词层：Hunspell + 普通词表 + 名称表 + 项目专有名词。

准入语义严格照抄 Subtitle Edit 的 ``SpellChecker.IsWordCorrect`` /
``SpellCheckWordLists``：

1. URL / 邮箱 / hashtag
2. 数字 / 货币 / 百分比
3. 名称（含大写变体、possessive 变体、多词名称、连字符/句点组合名称）
4. HTML / ASSA 标签内文本
5. 用户普通词
6. 用户多词短语
7. Hunspell
8. 首尾撇号剥离后的重试

Hunspell 默认**只加载一套**（``en_US``，见
:data:`~core.subtitle_checks.dictionaries.DEFAULT_DICTIONARY_IDS`），因为纯
Python 的 spylls 解析一套要 0.6 秒上下、求一个词的建议要 0.2 秒，套数是直接的
倍数关系。用户可以在设置里多勾几套换取「英式拼写不再被报错」，代价明码标价。
:attr:`EnglishWordLists.backends` 因此是个元组，多后端合并语义（任一套接受即
已知、建议去重合并）对一套和多套一视同仁。
"""

from __future__ import annotations

import logging
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from .dictionaries import (
    DEFAULT_DICTIONARY_IDS,
    DictionaryFileSet,
    SpellBackend,
    collect_files,
    file_revision,
    load_hunspell,
    load_name_list,
    load_word_list,
)
from .models import Diagnostic, DiagnosticLevel, digest_text, normalize_text, sorted_unique
from .subtitle_edit_tokenizer import (
    PERIOD_AND_DASH,
    SpellCheckWord,
    fix_extra_spaces,
    is_part_of_html_or_assa_tag,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 排除层：URL / 邮箱 / hashtag / 数字
# ---------------------------------------------------------------------------
_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_URL_RE = re.compile(
    r"^(http://www\.|https://www\.|http://|https://)?[a-z0-9]+([\-\.]{1}[a-z0-9]+)*"
    r"\.[a-z]{2,5}(:[0-9]{1,5})?(/.*)?$",
    re.IGNORECASE,
)
_HASHTAG_RE = re.compile(r"^#[a-zA-Z0-9_]+$")
_NUMBER_RE = re.compile(r"^-?(?:\d+|\d{1,3}(?:,\d{3})+)?(?:\.\d+)?$")
_PERCENTAGE_RE = re.compile(r"^-?(?:\d+|\d{1,3}(?:,\d{3})+)?(?:\.\d+)?%$")
_CURRENCY_RE = re.compile(r"^[$£€]?-?(?:\d+|\d{1,3}(?:,\d{3})+)?(?:\.\d+)?$")

#: ``SpellChecker.AllowedTokens``。
ALLOWED_TOKENS = frozenset({"&", "—", "–", "…"})


def is_email_url_or_hashtag(word: str) -> bool:
    """``SpellChecker.IsEmailUrlOrHashTag``。"""
    return (
        ("@" in word and bool(_EMAIL_RE.match(word)))
        or ("." in word and bool(_URL_RE.match(word)))
        or (word.startswith("#") and bool(_HASHTAG_RE.match(word)))
    )


def is_number(word: str) -> bool:
    """``SpellChecker.IsNumber``。"""
    return bool(
        _NUMBER_RE.match(word) or _PERCENTAGE_RE.match(word) or _CURRENCY_RE.match(word)
    )


def normalize_user_dictionary_word(word: str) -> str:
    """``Utilities.NormalizeUserDictionaryWord``：剥空白/控制/格式字符 + NFC + 小写。"""
    if not word or not word.strip():
        return ""
    start, end = 0, len(word) - 1
    while start <= end and _should_trim(word[start]):
        start += 1
    while end >= start and _should_trim(word[end]):
        end -= 1
    if start > end:
        return ""
    return unicodedata.normalize("NFC", word[start:end + 1]).lower()


def _should_trim(char: str) -> bool:
    if char.isspace():
        return True
    return unicodedata.category(char) in ("Cc", "Cf")


def _invert(values, split) -> Dict[str, Tuple[str, ...]]:
    """把「条目 -> 组成部分」翻成「组成部分 -> 条目」，供 O(1) 直查。"""
    index: Dict[str, List[str]] = {}
    for value in values:
        for part in split(value):
            if part:
                index.setdefault(part, []).append(value)
    return {part: tuple(items) for part, items in index.items()}


# ---------------------------------------------------------------------------
# 词层快照
# ---------------------------------------------------------------------------
@dataclass
class EnglishWordLists:
    """一次检查所绑定的、冻结的英语词层集合。

    ``revision`` 覆盖全部 Hunspell 文件、补充词表、名称表和项目专有名词；
    其中任何一项变化，派生出来的拼写结论都必须重算。
    """

    backends: Tuple[SpellBackend, ...] = ()
    names: Set[str] = field(default_factory=set)
    multi_names: Set[str] = field(default_factory=set)
    user_words: Set[str] = field(default_factory=set)
    user_phrases: Set[str] = field(default_factory=set)
    project_names: Set[str] = field(default_factory=set)
    diagnostics: Tuple[Diagnostic, ...] = ()
    revision: str = ""

    def __post_init__(self):
        self._names_uppercase = {name.upper() for name in self.names}
        # ``NameList`` 在构造期就把多词名称的大写形式算好；这里同样只算一次，
        # 否则每判定一个 token 都要重建一次几百条的集合。
        self._multi_names_uppercase = {name.upper() for name in self.multi_names}
        self._names_with_apostrophe: Set[str] = set()
        # ``SpellCheckWordLists`` 只对 ``en_*`` 词典构造 possessive 变体；
        # 本模块专供英语，因此无条件构造。
        for name in self.names:
            if not name.endswith("s"):
                self._names_with_apostrophe.add(name + "'s")
                self._names_with_apostrophe.add(name + "’s")
            elif not name.endswith("'"):
                self._names_with_apostrophe.add(name + "'")
        # ``_wordsWithDashesOrPeriods``：多词名称 ∪ 名称 ∪ 用户词 ∪ 用户短语中
        # 含 '.' 或 '-' 的条目。
        self._words_with_dashes_or_periods = {
            value
            for value in (
                set(self.multi_names)
                | set(self.names)
                | set(self.user_words)
                | set(self.user_phrases)
            )
            if any(char in value for char in PERIOD_AND_DASH)
        }
        # 这两张倒排表把「遍历全部名称」变成「按 token 直查」。判定要跑
        # 每行每词，线性扫描几百上千条名称会把一次检查拖到分钟级。
        self._multi_names_by_part: Dict[str, Tuple[str, ...]] = _invert(
            self.multi_names, lambda value: value.split(" ")
        )
        self._dash_or_period_names_by_part: Dict[str, Tuple[str, ...]] = _invert(
            self._words_with_dashes_or_periods,
            lambda value: re.split(r"[.\-]", value),
        )
        # 项目专有名词按归一化 key 索引：用户在专有名词表里写的大小写不该影响准入。
        self._project_index = {
            normalize_text(value.strip()).casefold()
            for value in self.project_names
            if value and value.strip()
        }
        self._check_cache: Dict[str, bool] = {}

    # -- 状态 --------------------------------------------------------------
    @property
    def spell_available(self) -> bool:
        return bool(self.backends)

    @property
    def has_any_layer(self) -> bool:
        return bool(
            self.backends
            or self.names
            or self.multi_names
            or self.user_words
            or self.user_phrases
            or self._project_index
        )

    def with_project_names(self, names: Sequence[str]) -> "EnglishWordLists":
        """项目专有名词随术语表变化，不必重新加载磁盘词典。"""
        return EnglishWordLists(
            backends=self.backends,
            names=set(self.names),
            multi_names=set(self.multi_names),
            user_words=set(self.user_words),
            user_phrases=set(self.user_phrases),
            project_names={value for value in names if value},
            diagnostics=self.diagnostics,
            revision=digest_text(self.revision, *sorted(names)),
        )

    # -- Hunspell ----------------------------------------------------------
    def do_spell(self, word: str) -> bool:
        """任一套英语 Hunspell 接受即为已知词。"""
        if not word:
            return False
        cached = self._check_cache.get(word)
        if cached is not None:
            return cached
        result = any(backend.check(word) for backend in self.backends)
        self._check_cache[word] = result
        return result

    def suggest(self, word: str, limit: int = 8) -> Tuple[str, ...]:
        """合并全部后端的建议，去重并保持确定性顺序。

        顺序 = 后端加载顺序（按文件名排序）× 各后端自身的建议顺序，
        因此同样的镜像目录永远得到同样的展示顺序。
        """
        if not word or not self.backends:
            return ()
        merged: List[str] = []
        for backend in self.backends:
            merged.extend(backend.suggest(word, limit=limit))
        return sorted_unique(merged)[:limit]

    # -- 名称 --------------------------------------------------------------
    def has_name(self, word: str) -> bool:
        """``SpellCheckWordLists.HasName``。"""
        if word in self.names:
            return True
        if (word.startswith("'") or word.endswith("'")) and word.strip("'") in self.names:
            return True
        return False

    def has_name_extended(self, word: str, text: str) -> bool:
        """``SpellCheckWordLists.HasNameExtended``。"""
        return (
            word in self._names_uppercase
            or word in self._names_with_apostrophe
            or self.is_in_names_multi_word_list(text, word)
            or self._is_part_of_known_dash_or_period_name(word, text)
        )

    def is_in_names_multi_word_list(self, text: str, word: str) -> bool:
        """``NameList.IsInNamesMultiWordList``。

        这是多词名称放行组成 token 的地方：名称表含 ``John Smith`` 且当前**这一行**
        出现了完整的 ``John Smith`` 时，``John`` 与 ``Smith`` 都视为已知名称。
        """
        if not text or not word:
            return False
        if word in self.multi_names:
            return True
        if word.upper() in self._multi_names_uppercase:
            return True
        # 只有把 ``word`` 当成整段成分的多词名称才可能命中，倒排表已经筛掉其余。
        candidates = self._multi_names_by_part.get(word)
        if not candidates:
            return False
        normalized_text = fix_extra_spaces(text.replace("\r\n", " ").replace("\n", " "))
        return any(name in normalized_text for name in candidates)

    def _is_part_of_known_dash_or_period_name(self, word: str, text: str) -> bool:
        """``SpellCheckWordLists.IsPartOfKnownDashOrPeriodName``。

        拼写分词把 ``-`` 和 ``.`` 当分隔符，因此 ``Soo-bin`` 这类名称必须按组成
        部分放行——前提是完整形式确实出现在当前行里。
        """
        if not word:
            return False
        return any(
            combined in text
            for combined in self._dash_or_period_names_by_part.get(word, ())
        )

    def is_name(self, word: str, text: str) -> bool:
        """``SpellChecker.IsName`` + 项目专有名词表中的 source。"""
        if normalize_text(word.strip()).casefold() in self._project_index:
            return True
        return self.has_name(word) or self.has_name_extended(word, text)

    # -- 用户词 ------------------------------------------------------------
    def has_user_word(self, word: str) -> bool:
        """``SpellCheckWordLists.HasUserWord``。"""
        normalized = normalize_user_dictionary_word(word)
        if normalized in self.user_words:
            return True
        return (
            (normalized.startswith("'") or normalized.endswith("'"))
            and normalized.strip("'") in self.user_words
        )

    def is_word_in_user_phrases(self, index: int, words: Sequence[SpellCheckWord]) -> bool:
        """``SpellCheckWordLists.IsWordInUserPhrases``：只看紧邻的前一个/后一个词。"""
        if not self.user_phrases:
            return False
        current = normalize_user_dictionary_word(words[index].text)
        previous = (
            normalize_user_dictionary_word(words[index - 1].text) if index > 0 else "-"
        )
        following = (
            normalize_user_dictionary_word(words[index + 1].text)
            if index < len(words) - 1
            else "-"
        )
        # 只有两个候选串需要比对，``user_phrases`` 本身已经是集合：线性扫描整张
        # 短语表（Subtitle Edit 上游词表就是这个量级）纯属浪费，语义完全等价。
        return (
            f"{current} {following}" in self.user_phrases
            or f"{previous} {current}" in self.user_phrases
        )

    # -- 总判定 ------------------------------------------------------------
    def is_word_correct(
        self,
        spell_word: SpellCheckWord,
        text: str,
        words: Sequence[SpellCheckWord],
        index: int,
    ) -> bool:
        """``SpellCheckManager.IsWordCorrect``，按 Subtitle Edit 的排除顺序。"""
        word = spell_word.text

        if word in ALLOWED_TOKENS:
            return True
        if is_email_url_or_hashtag(word):
            return True
        if is_number(word):
            return True
        if self.is_name(word, text):
            return True
        if is_part_of_html_or_assa_tag(spell_word, text):
            return True
        if self.has_user_word(word):
            return True
        if self.is_word_in_user_phrases(index, words):
            return True

        if self.do_spell(word):
            return True

        # 被单引号当引号包住的词（``'Een ridder …``）在分词时保留了首尾撇号，
        # 撇号不是分隔符（``don't``、``'n`` 必须完整），所以这里再去撇号重试一次。
        trimmed = word.strip("'")
        if trimmed and trimmed != word:
            if self.do_spell(trimmed) or self.is_name(trimmed, text) or self.has_user_word(trimmed):
                return True
        return False


EMPTY_WORD_LISTS = EnglishWordLists()

#: 已加载的磁盘词层，key = (目录, 是否拼写检查, 文件 revision)。
#: 词典文件被换掉时 revision 变化，缓存自然失效，因此不需要手工清理。
#:
#: 启用组合不必单列进 key：``file_revision`` 摘的是 ``files.all_paths``，
#: 而那里只放**实际加载**的 dic/aff，勾选组合一变路径集合就变，revision 跟着变。
#: 也就是说用户在设置里改完词典，下一次检查自然落到另一个 key 上，
#: 既不会串用旧词层，也不需要 :func:`clear_word_list_cache`。
_DISK_LAYER_CACHE: Dict[Tuple[str, bool, str], "EnglishWordLists"] = {}
_CACHE_LOCK = threading.Lock()


def clear_word_list_cache() -> None:
    """丢弃已加载的磁盘词层；仅供测试与词典目录热替换使用。"""
    with _CACHE_LOCK:
        _DISK_LAYER_CACHE.clear()


def build_word_lists(
    directory: Optional[Path] = None,
    *,
    project_names: Sequence[str] = (),
    check_spelling: bool = True,
    dictionary_ids: Union[str, Sequence[str], None] = DEFAULT_DICTIONARY_IDS,
    cancellation: Optional[Any] = None,
) -> EnglishWordLists:
    """从镜像目录加载本次检查要用的英语词层。

    任何一个来源失败都只禁用该来源并留下诊断，不影响其它层，
    更不会退化成“全部未知”。

    纯 Python 的 Hunspell 后端解析一套 ``en_*.dic`` 就要一秒上下，因此按
    ``file_revision`` 缓存磁盘层；项目专有名词不进缓存 key，改词表只走
    :meth:`EnglishWordLists.with_project_names` 这条零成本路径。
    """
    files, diagnostics_tuple = collect_files(directory, dictionary_ids)
    cache_key = (
        str(directory) if directory is not None else "",
        check_spelling,
        file_revision(files.all_paths),
    )
    with _CACHE_LOCK:
        cached = _DISK_LAYER_CACHE.get(cache_key)
    if cached is not None:
        return cached if not project_names else cached.with_project_names(project_names)

    diagnostics: List[Diagnostic] = list(diagnostics_tuple)

    backends: List[SpellBackend] = []
    cancelled = False
    if check_spelling:
        for candidate in files.hunspell:
            # 每套词典之间给一次退出机会：整批解析要好几秒，用户在这段时间里
            # 点“停止检查”不该等到扫描阶段才生效。
            if cancellation is not None and cancellation.cancelled:
                cancelled = True
                break
            backend, load_diagnostics = load_hunspell(candidate)
            diagnostics.extend(load_diagnostics)
            if backend is not None:
                backends.append(backend)
    else:
        diagnostics.append(
            Diagnostic(
                code="spell_check_disabled",
                message="本次只做重复检测，未加载拼写词典",
                level=DiagnosticLevel.INFO,
            )
        )

    user_words: Set[str] = set()
    user_phrases: Set[str] = set()
    for path in files.ordinary_xml:
        words, word_diagnostics = load_word_list(path)
        diagnostics.extend(word_diagnostics)
        for word in words:
            normalized = normalize_user_dictionary_word(word)
            if not normalized:
                continue
            if " " in normalized:
                user_phrases.add(normalized)
            else:
                user_words.add(normalized)

    names: Set[str] = set()
    multi_names: Set[str] = set()
    blacklist: Set[str] = set()
    for path in files.name_xml:
        data, name_diagnostics = load_name_list(path)
        diagnostics.extend(name_diagnostics)
        names.update(data.names)
        multi_names.update(data.multi_names)
        blacklist.update(data.blacklist)

    # blacklist 在所有名称加载完之后统一排除歧义名称（``NameList`` 的顺序）。
    names -= blacklist
    multi_names -= blacklist

    base = EnglishWordLists(
        backends=tuple(backends),
        names=names,
        multi_names=multi_names,
        user_words=user_words,
        user_phrases=user_phrases,
        diagnostics=tuple(diagnostics),
        revision=digest_text(cache_key[2], str(check_spelling)),
    )
    # 两种情况不进缓存：
    # * 加载被中途取消——词层是残缺的，缓存它会让后续每次检查都用错词典；
    # * 目录里一个文件都没有——revision 恒定，用户后来把词典放进去也不会失效。
    if not cancelled and files.all_paths:
        with _CACHE_LOCK:
            _DISK_LAYER_CACHE[cache_key] = base
    word_lists = base.with_project_names(project_names) if project_names else base
    logger.info(
        "[subtitle_checks:word_lists] 词层就绪 | Hunspell %s（目录内共 %s 套可选）| "
        "名称 %s | 多词名称 %s | 用户词 %s | 用户短语 %s | 诊断 %s",
        ", ".join(backend.identity for backend in backends) or "无",
        len(files.available_hunspell),
        len(names), len(multi_names),
        len(user_words), len(user_phrases), len(diagnostics),
    )
    return word_lists
