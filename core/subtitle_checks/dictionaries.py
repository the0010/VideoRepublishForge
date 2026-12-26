"""Legacy and managed Hunspell discovery plus subtitle-check word-list loading.

运行时读取两个受控位置：

* 不访问 ``%APPDATA%``；
* 默认 ``local_data/dictionaries/`` 缺少 en_US 时，从只读内置资源离线首次导入；
* 读取组件管理器验证过的活动 Hunspell package，且 managed 同 ID 优先；
* 其它语言由组件中心管理，不会从 Subtitle Edit 资源目录批量复制；
* 不按源语言切换目录——源语言不是英语时也不警告、不禁用入口。

两个位置都属于本地运行数据，已在 `.gitignore` 中忽略。
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Protocol, Sequence, Tuple, Union
from urllib.parse import unquote

from subforge_app.components.bootstrap import (
    BuiltinDictionaryBootstrapError,
    ensure_builtin_en_us,
)
from subforge_app.components.installer import ActivePointerError, read_active_package
from subforge_app.local_data_paths import (
    BUILTIN_DICTIONARIES_DIR,
    COMPONENT_ACTIVE_DIR,
    COMPONENT_PACKAGES_DIR,
    DICTIONARIES_DIR,
)

from .models import Diagnostic, DiagnosticLevel, digest_text, normalize_text

logger = logging.getLogger(__name__)

#: 单个词表 XML 的大小上限；超过即拒绝解析，避免 UI 线程被巨型文件拖死。
MAX_XML_BYTES = 8 * 1024 * 1024

#: 断字词典不是拼写词典。
_HYPHENATION_PREFIX = "hyph"

#: 默认启用的 Hunspell 词典 id。
#:
#: Subtitle Edit 同时**只**加载一套：``SpellChecker`` 里只有一个
#: ``_hunspellWeCantSpell``，由用户从 ``GetDictionaryLanguages()`` 列出的
#: ``*.dic`` 里挑，``DoSpell`` 和 ``GetSuggestions`` 都走它。
#:
#: 本项目原先把 ``local_data/dictionaries/`` 下六套 ``en_*`` 全部加载并合并，
#: 于是加载耗时和求建议耗时都是六倍——纯 Python 的 spylls 本来就比 SE 用的
#: WeCantSpell 慢，六倍之后一次检查就卡到分钟级。所以默认只开这一套。
DEFAULT_DICTIONARY_ID = "en_US"

#: 默认启用的组合。
#:
#: 允许多选是因为「只开 en_US」会把 colour / realise / theatre 这类英式拼写
#: 一律报成错误，而英美混排的片源确实存在；但每多一套就多付一份加载与求建议
#: 的时间，所以这个默认值仍然只有一套，多开是用户显式选择的结果。
DEFAULT_DICTIONARY_IDS: Tuple[str, ...] = (DEFAULT_DICTIONARY_ID,)


def dictionary_directory() -> Path:
    """运行时 legacy 目录；内置 en_US 首次导入后的读取位置。"""
    return DICTIONARIES_DIR


# ---------------------------------------------------------------------------
# Hunspell 发现
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HunspellCandidate:
    dictionary_id: str
    dic_path: Path
    aff_path: Path

    @property
    def base_path(self) -> Path:
        return self.dic_path.with_suffix("")


def file_revision(paths: Sequence[Path]) -> str:
    """路径 + 大小 + mtime 的摘要；词典文件被换掉时缓存必须失效。"""
    parts: List[str] = []
    for path in sorted(paths, key=lambda item: str(item).lower()):
        try:
            stat = path.stat()
            parts.append(f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}")
        except OSError:
            parts.append(f"{path}|missing")
    return digest_text(*parts)


def _paired_candidate(directory: Path, dictionary_id: str) -> HunspellCandidate | None:
    try:
        files = {
            path.name.casefold(): path
            for path in directory.iterdir()
            if path.is_file()
        }
    except OSError:
        return None
    dic_path = files.get(f"{dictionary_id}.dic".casefold())
    aff_path = files.get(f"{dictionary_id}.aff".casefold())
    if dic_path is None or aff_path is None:
        return None
    return HunspellCandidate(dictionary_id, dic_path, aff_path)


def discover_hunspell(
    directory: Optional[Path] = None,
    *,
    packages_dir: Optional[Path] = None,
    active_dir: Optional[Path] = None,
) -> Tuple[Tuple[HunspellCandidate, ...], Tuple[Diagnostic, ...]]:
    """Discover installed pairs, bootstrapping en_US only for the default directory."""

    uses_default_legacy = directory is None
    legacy_directory = Path(directory) if directory is not None else dictionary_directory()
    package_root = Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    active_root = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    candidates: Dict[str, HunspellCandidate] = {}
    diagnostics: List[Diagnostic] = []

    if uses_default_legacy:
        try:
            ensure_builtin_en_us(BUILTIN_DICTIONARIES_DIR, legacy_directory)
        except BuiltinDictionaryBootstrapError as exc:
            diagnostics.append(
                Diagnostic(
                    code="builtin_dictionary_bootstrap_failed",
                    message="内置 en_US 词典首次导入失败，已跳过拼写词典",
                    level=DiagnosticLevel.WARNING,
                    detail=str(exc),
                )
            )

    if active_root.is_dir():
        try:
            pointers = sorted(active_root.glob("*.json"), key=lambda item: item.name.casefold())
        except OSError as exc:
            diagnostics.append(
                Diagnostic(
                    code="managed_dictionary_directory_unreadable",
                    message="受管词典目录读取失败",
                    level=DiagnosticLevel.ERROR,
                    detail=str(exc),
                )
            )
            pointers = []
        for pointer in pointers:
            component_id = unquote(pointer.stem)
            if not component_id.startswith("hunspell:"):
                continue
            dictionary_id = component_id.removeprefix("hunspell:")
            if not dictionary_id or "/" in dictionary_id or "\\" in dictionary_id:
                continue
            try:
                package = read_active_package(
                    component_id,
                    packages_dir=package_root,
                    active_dir=active_root,
                    repair=False,
                )
            except ActivePointerError as exc:
                diagnostics.append(
                    Diagnostic(
                        code="managed_dictionary_invalid",
                        message=f"受管词典 {dictionary_id} 的活动安装无效",
                        level=DiagnosticLevel.WARNING,
                        detail=str(exc),
                    )
                )
                continue
            if package is None:
                continue
            candidate = _paired_candidate(package, dictionary_id)
            if candidate is None:
                diagnostics.append(
                    Diagnostic(
                        code="managed_dictionary_pair_missing",
                        message=f"受管词典 {dictionary_id} 缺少 .dic/.aff 配对",
                        level=DiagnosticLevel.WARNING,
                        detail=str(package),
                    )
                )
                continue
            candidates[dictionary_id.casefold()] = candidate

    if not legacy_directory.is_dir():
        diagnostics.append(
            Diagnostic(
                code="dictionary_directory_missing",
                message="项目内旧版词典目录不存在",
                level=DiagnosticLevel.WARNING,
                detail=str(legacy_directory),
            )
        )
    else:
        try:
            entries = sorted(
                (
                    item
                    for item in legacy_directory.iterdir()
                    if item.is_file() and item.suffix.casefold() == ".dic"
                ),
                key=lambda item: item.name.casefold(),
            )
        except OSError as exc:
            diagnostics.append(
                Diagnostic(
                    code="dictionary_directory_unreadable",
                    message="词典目录读取失败",
                    level=DiagnosticLevel.ERROR,
                    detail=str(exc),
                )
            )
            entries = []
        for dic_path in entries:
            dictionary_id = dic_path.stem
            if dictionary_id.casefold().startswith(_HYPHENATION_PREFIX):
                continue
            candidate = _paired_candidate(legacy_directory, dictionary_id)
            if candidate is None:
                diagnostics.append(
                    Diagnostic(
                        code="dictionary_missing_aff",
                        message=f"词典 {dictionary_id} 缺少配对的 .aff 文件",
                        level=DiagnosticLevel.WARNING,
                    )
                )
                continue
            candidates.setdefault(dictionary_id.casefold(), candidate)

    ordered = tuple(
        sorted(candidates.values(), key=lambda item: item.dictionary_id.casefold())
    )
    if not ordered:
        diagnostics.append(
            Diagnostic(
                code="dictionary_none_found",
                message="没有找到可用的 Hunspell .dic/.aff 配对",
                level=DiagnosticLevel.WARNING,
            )
        )
    logger.info(
        "[subtitle_checks:discover] Hunspell 候选 %s 套 | 诊断 %s 条",
        len(ordered), len(diagnostics),
    )
    return ordered, tuple(diagnostics)


def discover_english_hunspell(
    directory: Optional[Path] = None,
    *,
    packages_dir: Optional[Path] = None,
    active_dir: Optional[Path] = None,
) -> Tuple[
    Tuple[HunspellCandidate, ...], Tuple[Diagnostic, ...]
]:
    """Compatibility facade returning only installed ``en_*`` dictionaries.

    返回**全部**可用候选，等价于 Subtitle Edit 的
    ``SpellChecker.GetDictionaryLanguages()``——这是"有哪些可选"，
    真正启用哪几套由 :func:`select_hunspells` 决定。
    """
    candidates, diagnostics = discover_hunspell(
        directory, packages_dir=packages_dir, active_dir=active_dir
    )
    english = tuple(
        candidate
        for candidate in candidates
        if candidate.dictionary_id.casefold().startswith("en_")
    )
    if candidates and not english:
        diagnostics += (
            Diagnostic(
                code="dictionary_none_found",
                message="没有找到可用的英语 Hunspell .dic/.aff 配对",
                level=DiagnosticLevel.WARNING,
            ),
        )
    return english, diagnostics


def normalize_dictionary_ids(
    dictionary_ids: Union[str, Sequence[str], None],
) -> Tuple[str, ...]:
    """把调用方给的 id 归一成去重后的元组，保持首次出现的顺序。

    单个字符串会被当成**一个** id 而不是逐字符拆开：``str`` 本身就是
    ``Sequence[str]``，"en_US" 被迭代成六个字母是那种一路静默走到「一套都
    没匹配上」的错误，与其兜住不如在入口就挡掉。
    """
    if dictionary_ids is None:
        return DEFAULT_DICTIONARY_IDS
    if isinstance(dictionary_ids, str):
        dictionary_ids = (dictionary_ids,)
    normalized: List[str] = []
    seen: set = set()
    for value in dictionary_ids:
        text = str(value).strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        normalized.append(text)
    return tuple(normalized) if normalized else DEFAULT_DICTIONARY_IDS


def select_hunspells(
    candidates: Sequence[HunspellCandidate],
    dictionary_ids: Union[str, Sequence[str], None] = DEFAULT_DICTIONARY_IDS,
) -> Tuple[Tuple[HunspellCandidate, ...], Tuple[Diagnostic, ...]]:
    """从候选里挑出要加载的那几套。

    **返回顺序取候选自身的顺序**（即 :func:`discover_english_hunspell` 的文件名
    排序），不取调用方传 id 的顺序。因为这个顺序会一路传到
    ``EnglishWordLists.suggest()`` 的合并顺序上：同一组词典无论用户是先勾
    en_GB 还是先勾 en_US，拼写建议的排列都必须一模一样，否则同一份字幕两次
    检查会给出顺序不同的建议列表。

    找不到某个 id 时跳过它并留一条诊断；一个都没找到时才退回到候选首位。
    两种情况都不静默——换掉词典会让拼写结论跟着变，却无迹可寻。
    """
    if not candidates:
        return (), ()
    requested = normalize_dictionary_ids(dictionary_ids)
    available = {candidate.dictionary_id.lower() for candidate in candidates}
    matched = {value.lower() for value in requested if value.lower() in available}
    missing = [value for value in requested if value.lower() not in available]

    if not matched:
        fallback = next(
            (
                candidate
                for candidate in candidates
                if candidate.dictionary_id.casefold().startswith("en_")
            ),
            None,
        )
        if fallback is None:
            return (), (
                Diagnostic(
                    code="dictionary_default_missing",
                    message=f"未找到词典 {'、'.join(requested)}，未自动启用非英语词典",
                    level=DiagnosticLevel.WARNING,
                ),
            )
        return (fallback,), (
            Diagnostic(
                code="dictionary_default_missing",
                message=f"未找到词典 {'、'.join(requested)}，改用 {fallback.dictionary_id}",
                level=DiagnosticLevel.WARNING,
            ),
        )

    selected = tuple(
        candidate for candidate in candidates if candidate.dictionary_id.lower() in matched
    )
    diagnostics = tuple(
        Diagnostic(
            code="dictionary_missing",
            message=f"未找到词典 {value}，本次跳过",
            level=DiagnosticLevel.WARNING,
        )
        for value in missing
    )
    return selected, diagnostics


# ---------------------------------------------------------------------------
# Hunspell adapter
# ---------------------------------------------------------------------------
class SpellBackend(Protocol):
    """窄接口；第三方类型不得越过这层。"""

    identity: str

    def check(self, word: str) -> bool: ...

    def suggest(self, word: str, limit: int = 8) -> List[str]: ...


class _SpyllsSpellBackend:
    """``spylls``（纯 Python Hunspell）的最小封装。

    全文扫描只调用 :meth:`check`；:meth:`suggest` 由 UI 展开某一条时才触发，
    因为它比 check 慢两个数量级。
    """

    def __init__(self, identity: str, backend: object):
        self.identity = identity
        self._backend = backend
        self._cache: Dict[str, bool] = {}

    def check(self, word: str) -> bool:
        if not word:
            return False
        cached = self._cache.get(word)
        if cached is not None:
            return cached
        try:
            result = bool(self._backend.lookup(word))  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - 词典损坏时退化为“未知”
            result = False
        self._cache[word] = result
        return result

    def suggest(self, word: str, limit: int = 8) -> List[str]:
        if not word:
            return []
        try:
            suggestions: List[str] = []
            for item in self._backend.suggest(word):  # type: ignore[attr-defined]
                suggestions.append(str(item))
                if len(suggestions) >= limit:
                    break
            return suggestions
        except Exception:  # pragma: no cover
            return []


def load_hunspell(
    candidate: HunspellCandidate,
) -> Tuple[Optional[SpellBackend], Tuple[Diagnostic, ...]]:
    """加载一套 Hunspell；失败时返回 ``None`` 和诊断，绝不抛给 UI。"""
    try:
        from spylls.hunspell import Dictionary  # type: ignore
    except ImportError as exc:
        return None, (
            Diagnostic(
                code="spell_backend_unavailable",
                message="拼写检查后端不可用，已跳过拼写判断",
                level=DiagnosticLevel.WARNING,
                detail=str(exc),
            ),
        )
    try:
        backend = Dictionary.from_files(str(candidate.base_path))
    except Exception as exc:
        return None, (
            Diagnostic(
                code="dictionary_load_failed",
                message=f"词典 {candidate.dictionary_id} 加载失败",
                level=DiagnosticLevel.ERROR,
                detail=f"{type(exc).__name__}: {exc}",
            ),
        )
    return _SpyllsSpellBackend(candidate.dictionary_id, backend), ()


# ---------------------------------------------------------------------------
# 词表 XML
# ---------------------------------------------------------------------------
def _safe_read_xml(path: Path) -> Tuple[Optional[ElementTree.Element], Tuple[Diagnostic, ...]]:
    """先查大小，再显式拒绝 DTD/实体，最后才解析。"""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, (
            Diagnostic(
                code="xml_unreadable",
                message=f"无法读取 {path.name}",
                level=DiagnosticLevel.WARNING,
                detail=str(exc),
            ),
        )
    if size > MAX_XML_BYTES:
        return None, (
            Diagnostic(
                code="xml_too_large",
                message=f"{path.name} 超过大小上限，已跳过",
                level=DiagnosticLevel.WARNING,
                detail=f"{size} bytes",
            ),
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, (
            Diagnostic(
                code="xml_unreadable",
                message=f"无法读取 {path.name}",
                level=DiagnosticLevel.WARNING,
                detail=str(exc),
            ),
        )
    # 必须扫全文而不是只看前 4096 字节：XML 允许在根元素之前放任意长的注释/
    # 空白，把 DOCTYPE 推到窗口之外就能绕过这道守卫，让 expat 去展开无上限的
    # 内部实体（8MB 的 MAX_XML_BYTES 之内足够构造实体膨胀）。
    lowered = raw.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        return None, (
            Diagnostic(
                code="xml_dtd_rejected",
                message=f"{path.name} 含 DTD/实体声明，出于安全考虑已拒绝解析",
                level=DiagnosticLevel.WARNING,
            ),
        )
    try:
        parser = ElementTree.XMLParser()
        parser.feed(raw)
        return parser.close(), ()
    except ElementTree.ParseError as exc:
        return None, (
            Diagnostic(
                code="xml_parse_failed",
                message=f"{path.name} 解析失败，该来源已禁用",
                level=DiagnosticLevel.WARNING,
                detail=str(exc),
            ),
        )


def load_word_list(path: Path) -> Tuple[Tuple[str, ...], Tuple[Diagnostic, ...]]:
    """读取 ``<words><word>…`` 形态的普通词表（``*_se.xml``、``*_user.xml``）。"""
    root, diagnostics = _safe_read_xml(path)
    if root is None:
        return (), diagnostics
    words = [
        normalize_text(node.text.strip())
        for node in root.iter("word")
        if node.text and node.text.strip()
    ]
    return tuple(words), diagnostics


@dataclass(frozen=True)
class NameListData:
    """``NameList`` 的加载结果：单词名称、多词名称与 blacklist 分开保存。"""

    names: Tuple[str, ...] = ()
    multi_names: Tuple[str, ...] = ()
    blacklist: Tuple[str, ...] = ()


def load_name_list(path: Path) -> Tuple[NameListData, Tuple[Diagnostic, ...]]:
    """读取名称 XML。

    与 ``NameList.LoadNamesList`` 一致：含空格的条目进多词表，其余进单词表；
    ``<blacklist>`` 里的条目在所有名称加载完之后统一排除。
    """
    root, diagnostics = _safe_read_xml(path)
    if root is None:
        return NameListData(), diagnostics

    blacklist: List[str] = []
    for element in root.iter("blacklist"):
        for node in element.iter("name"):
            if node.text and node.text.strip():
                blacklist.append(normalize_text(node.text.strip()))
    blacklist_set = set(blacklist)

    names: List[str] = []
    multi_names: List[str] = []
    # ElementTree 的 iter() 会连 blacklist 里的 <name> 一起遍历，按节点身份跳过；
    # 只靠文本比对会漏掉 blacklist 与正表大小写不同的条目。
    blacklisted_nodes = {
        id(node) for element in root.iter("blacklist") for node in element.iter("name")
    }
    for node in root.iter("name"):
        if id(node) in blacklisted_nodes:
            continue
        if not node.text or not node.text.strip():
            continue
        value = normalize_text(node.text.strip())
        if value in blacklist_set:
            continue
        if " " in value:
            multi_names.append(value)
        else:
            names.append(value)

    return (
        NameListData(
            names=tuple(names),
            multi_names=tuple(multi_names),
            blacklist=tuple(blacklist),
        ),
        diagnostics,
    )


# ---------------------------------------------------------------------------
# 目录内的文件角色
# ---------------------------------------------------------------------------
_NAME_FILE_RE = re.compile(r"(?:^|_)names(?:_user)?\.xml$", re.IGNORECASE)
_ORDINARY_FILE_RE = re.compile(r"_(?:se|user)\.xml$", re.IGNORECASE)


def is_name_xml(path: Path) -> bool:
    """``names.xml``、``en_names.xml``、``en_names_user.xml`` 都属于名称层。"""
    name = path.name.lower()
    return name == "names.xml" or bool(_NAME_FILE_RE.search(name))


def is_ordinary_word_xml(path: Path) -> bool:
    """``*_se.xml`` / ``*_user.xml`` 属于普通词层——但名称文件必须先被排除。

    仅按 ``*_user.xml`` 通配会把 ``en_names_user.xml`` 误当普通词，
    进而让真实人名的准入证据被记成“普通词”。
    """
    if is_name_xml(path):
        return False
    return bool(_ORDINARY_FILE_RE.search(path.name.lower()))


@dataclass
class DictionaryFileSet:
    """一次检查实际会读取的文件清单。

    ``hunspell`` 是**实际加载**的那几套（见 :func:`select_hunspells`）；
    ``available_hunspell`` 是目录里的全部候选，供设置页列出可勾选项，
    本身不参与加载，也不进 ``all_paths``。
    """

    hunspell: List[HunspellCandidate] = field(default_factory=list)
    ordinary_xml: List[Path] = field(default_factory=list)
    name_xml: List[Path] = field(default_factory=list)
    available_hunspell: List[HunspellCandidate] = field(default_factory=list)

    @property
    def all_paths(self) -> List[Path]:
        paths: List[Path] = []
        for candidate in self.hunspell:
            paths.extend([candidate.dic_path, candidate.aff_path])
        paths.extend(self.ordinary_xml)
        paths.extend(self.name_xml)
        return paths


def collect_files(
    directory: Optional[Path] = None,
    dictionary_ids: Union[str, Sequence[str], None] = DEFAULT_DICTIONARY_IDS,
) -> Tuple[DictionaryFileSet, Tuple[Diagnostic, ...]]:
    """收集本次检查要读的文件：选中的几套 Hunspell + 全部普通词表和名称表。

    名称表和普通词表照旧全读——它们是小 XML，而且 Subtitle Edit 也是把
    ``en_names.xml`` / ``names.xml`` / ``*_user.xml`` 一起加载的。
    只有 Hunspell 按用户勾选收敛。
    """
    uses_default_legacy = directory is None
    directory = Path(directory) if directory is not None else dictionary_directory()
    result = DictionaryFileSet()
    candidates, discovery_diagnostics = discover_hunspell(
        None if uses_default_legacy else directory
    )
    result.available_hunspell.extend(candidates)
    selected, selection_diagnostics = select_hunspells(candidates, dictionary_ids)
    result.hunspell.extend(selected)
    diagnostics = discovery_diagnostics + selection_diagnostics
    if not directory.is_dir():
        return result, diagnostics

    for path in sorted(directory.glob("*.xml"), key=lambda item: item.name.lower()):
        if is_name_xml(path):
            result.name_xml.append(path)
        elif is_ordinary_word_xml(path):
            result.ordinary_xml.append(path)
    return result, diagnostics
