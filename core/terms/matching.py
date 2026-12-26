"""字段替换的三阶段匹配算法。

字段替换的用途是**英文人名/专名的拼写纠正**，不是翻译映射。三个阶段各有各的
匹配语义，任何一个都不能拿另一个的阈值来跑：

============  ============================================  ==================
阶段          算法                                          谁来决定
============  ============================================  ==================
翻译前替换    精确词语/短语匹配（不区分大小写 + NFC）        固定，无阈值
提示词检测    完整词语精确命中，或编辑距离 + 最少相同字符数  模糊匹配可调
翻译后替换    最长公共子串模糊匹配，阈值固定 80%             固定
============  ============================================  ==================

规则按字段替换表中的**持久化顺序**依次执行并允许级联（``A -> B``、``B -> C``
让 ``A`` 最终得到 ``C``），因此调用方绝不能在传进来之前排序。
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)

#: 提示词相似度检测的输入：整段文本，或"每条 cue 一段"的片段序列。
#: 用片段序列时，候选滑窗不会跨越片段边界。
DetectText = Union[str, Sequence[str]]

#: 前处理算法版本；进入进度契约，变更后旧批次译文不可复用。
PRE_REPLACE_ALGORITHM_VERSION = "pre-exact-1"
#: 提示词匹配算法版本。
PROMPT_MATCH_ALGORITHM_VERSION = "prompt-dl-2"
#: 译后处理算法版本。
POST_REPLACE_ALGORITHM_VERSION = "post-fuzzy-1"

#: 译后模糊替换的固定阈值。提示词检测的 50% 绝不能复用到这里——
#: 那会让模型输出被过度改写。
POST_REPLACE_THRESHOLD = 0.8

#: 提示词相似度检测的默认值，与 QSettings 默认保持一致。
DEFAULT_PROMPT_SIMILARITY = 0.50
DEFAULT_PROMPT_MIN_MATCHING_CHARS = 5


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------
@dataclass
class Rule:
    """一条字段替换规则：``source`` 是可能出现的错误/变体拼写，``target`` 是规范拼写。

    没有 ``match_mode``——逐条匹配模式已经删除，三个阶段各自使用固定算法。
    """

    source: str
    target: str
    enable: bool = True

    def __post_init__(self):
        self.source = str(self.source)
        self.target = str(self.target)
        self.enable = bool(self.enable)

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "target": self.target,
            "enable": self.enable,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        try:
            source = str(d["source"])
            target = str(d["target"])
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Rule missing required field: {exc}")
        return cls(source=source, target=target, enable=bool(d.get("enable", True)))


@dataclass
class RuleHit:
    rule: Rule
    start: int
    end: int
    original_segment: str
    replacement: str
    boundary_warning: bool = False
    rejected: bool = False


def normalize(value: str) -> str:
    """Unicode NFC 归一化。三个阶段共用同一个归一化入口。"""
    return unicodedata.normalize("NFC", value) if value else ""


def rule_key(value: str) -> str:
    """判重 key：``trim + NFC + casefold``。``Wembuu`` / ``wembuu`` / `` Wembuu `` 同源。"""
    return normalize(str(value).strip()).casefold()


def conflicting_source_groups(sources: Sequence[str]) -> Dict[str, List[int]]:
    """按 :func:`rule_key` 分组，只返回出现多次的组：``key -> [下标, ...]``。

    历史 ``terms.json`` 里可能已经存在同一张表内归一化后相同的多条记录。加载时
    它们被**原样保留**——丢掉任何一条都是静默的数据损失——所以需要这个函数把
    冲突挑出来，交给管理界面显式标注，由用户自己决定留哪一条。

    空 source 不参与判重：新增的空行是正常编辑状态，不是数据冲突。判重只在
    传入的这一组内部进行，两张表之间不存在跨表冲突。
    """
    groups: Dict[str, List[int]] = {}
    for index, source in enumerate(sources):
        key = rule_key(source)
        if not key:
            continue
        groups.setdefault(key, []).append(index)
    return {key: rows for key, rows in groups.items() if len(rows) > 1}


# ---------------------------------------------------------------------------
# 阶段一：翻译前精确词语/短语替换
# ---------------------------------------------------------------------------
def _is_word_char(char: str) -> bool:
    """词语边界的判定字符集：字母、数字、组合附加符。

    连字符和撇号**不算**词内字符：``Wembuu-san`` 中的 ``Wembuu`` 应当被替换，
    而 ``Wembuuxyz`` 不应当。
    """
    return unicodedata.category(char)[0] in ("L", "M", "N")


def _has_word_boundary(text: str, start: int, end: int) -> bool:
    if start > 0 and _is_word_char(text[start - 1]):
        return False
    if end < len(text) and _is_word_char(text[end]):
        return False
    return True


def _casefold_with_offsets(text: str) -> Tuple[str, List[int]]:
    """逐字符 casefold，并给出 casefold 串每个位置对应的原串下标。

    ``casefold`` 会改变长度——``ß``→``ss``、连字 ``ﬁ``→``fi``、``İ``→两个 code
    point，Unicode 中共一百多个。直接拿 casefold 坐标去切原串会错位，所以匹配用
    casefold 串、返回坐标用这张偏移表换算回原串。

    ``casefold`` 不依赖上下文（不像小写化的词尾 sigma），逐字符折叠与整串折叠
    等价。偏移表末尾补一项 ``len(text)``，让「结束位置」也能直接换算。
    """
    folded: List[str] = []
    offsets: List[int] = []
    for index, char in enumerate(text):
        piece = char.casefold()
        folded.append(piece)
        offsets.extend([index] * len(piece))
    offsets.append(len(text))
    return "".join(folded), offsets


def _is_fold_boundary(offsets: Sequence[int], position: int) -> bool:
    """``position`` 是否落在原串某个字符的折叠结果开头。

    落在展开中间（例如 ``ß``→``ss`` 的第二个 ``s``）的匹配无法映射回原串坐标，
    只能拒绝，否则会切出一个错位或空的区间。
    """
    return position == 0 or offsets[position] != offsets[position - 1]


def find_exact_spans(source: str, text: str) -> List[Tuple[int, int]]:
    """找出 ``text`` 中所有满足完整词语/短语边界的 ``source`` 出现位置。

    不区分大小写；两侧都先做 NFC 归一化。不使用编辑距离，也不使用模糊前缀。
    返回的坐标是 **NFC 归一化后原串**的坐标，可以直接用来切 ``normalize(text)``。
    """
    if not source or not text:
        return []
    normalized = normalize(text)
    haystack, offsets = _casefold_with_offsets(normalized)
    needle = normalize(source).casefold()
    if not needle:
        return []
    spans: List[Tuple[int, int]] = []
    start = haystack.find(needle)
    while start >= 0:
        end = start + len(needle)
        if (
            _is_fold_boundary(offsets, start)
            and _is_fold_boundary(offsets, end)
            and _has_word_boundary(haystack, start, end)
        ):
            spans.append((offsets[start], offsets[end]))
            start = haystack.find(needle, end)
        else:
            start = haystack.find(needle, start + 1)
    return spans


def apply_pre_replacements(
    text: str, rules: Iterable[Rule]
) -> Tuple[str, List[RuleHit]]:
    """翻译前对源文本执行一次精确词语替换，按规则顺序级联。

    ``Wembuu -> Wembu`` 会把 ``Wembuu arrives.`` 变成 ``Wembu arrives.``；
    ``wemmmb arrives.`` 不会被改动——它由提示词相似度检测决定是否注入规则。
    """
    if not text:
        return text, []
    hits: List[RuleHit] = []
    current = normalize(text)
    for rule in rules:
        if not rule.enable or not rule.source:
            continue
        spans = find_exact_spans(rule.source, current)
        if not spans:
            continue
        for start, end in reversed(spans):
            segment = current[start:end]
            if segment == rule.target:
                continue
            hits.append(
                RuleHit(
                    rule=rule,
                    start=start,
                    end=end,
                    original_segment=segment,
                    replacement=rule.target,
                )
            )
            current = current[:start] + rule.target + current[end:]
    if hits:
        logger.info(
            "[terms:pre_replace] 精确替换 | 命中 %s 处 | 文本长度 %s -> %s",
            len(hits), len(text), len(current),
        )
    return current, hits


def apply_pre_replacements_to_texts(
    texts: Sequence[str], rules: Sequence[Rule]
) -> List[str]:
    """对一组字幕行分别执行前处理；行与行之间互不影响。"""
    ordered = [rule for rule in rules if rule.enable and rule.source]
    if not ordered:
        return [normalize(text) for text in texts]
    return [apply_pre_replacements(text, ordered)[0] for text in texts]


# ---------------------------------------------------------------------------
# 阶段二：提示词相似度检测（归一化 Damerau-Levenshtein）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SimilarityResult:
    """一次相似度比对的完整结果。

    ``matching_chars`` 是最优编辑对齐中**保持不变**的字符数，不是最长公共子串——
    对齐里散布的相同字符同样计入。
    """

    similarity: float
    distance: int
    matching_chars: int


def damerau_levenshtein(left: str, right: str) -> SimilarityResult:
    """带换位的编辑距离（Optimal String Alignment）+ 对齐中的相同字符数。

    换位算一步：``Wembuu`` vs ``Wemubu`` 的距离是 1，而不是 2。
    """
    if not left and not right:
        return SimilarityResult(similarity=1.0, distance=0, matching_chars=0)
    if not left or not right:
        return SimilarityResult(
            similarity=0.0, distance=max(len(left), len(right)), matching_chars=0
        )

    rows, cols = len(left) + 1, len(right) + 1
    distance = [[0] * cols for _ in range(rows)]
    matches = [[0] * cols for _ in range(rows)]
    for i in range(rows):
        distance[i][0] = i
    for j in range(cols):
        distance[0][j] = j

    for i in range(1, rows):
        for j in range(1, cols):
            same = left[i - 1] == right[j - 1]
            cost = 0 if same else 1
            candidates = (
                (distance[i - 1][j] + 1, matches[i - 1][j]),                 # 删除
                (distance[i][j - 1] + 1, matches[i][j - 1]),                 # 插入
                (distance[i - 1][j - 1] + cost,
                 matches[i - 1][j - 1] + (1 if same else 0)),                # 替换/保持
            )
            best_distance = min(item[0] for item in candidates)
            # 距离相同时取相同字符更多的对齐：这条 tie-break 决定了
            # “最少匹配字数”门槛看到的是最有利的那个对齐。
            best_matches = max(
                item[1] for item in candidates if item[0] == best_distance
            )
            if (
                i > 1
                and j > 1
                and left[i - 1] == right[j - 2]
                and left[i - 2] == right[j - 1]
            ):
                transposed = distance[i - 2][j - 2] + 1
                if transposed < best_distance:
                    best_distance = transposed
                    best_matches = matches[i - 2][j - 2]
                elif transposed == best_distance:
                    best_matches = max(best_matches, matches[i - 2][j - 2])
            distance[i][j] = best_distance
            matches[i][j] = best_matches

    total = max(len(left), len(right))
    final_distance = distance[-1][-1]
    return SimilarityResult(
        similarity=1.0 - (final_distance / total) if total else 1.0,
        distance=final_distance,
        matching_chars=matches[-1][-1],
    )


@dataclass(frozen=True)
class PromptMatchConfig:
    """提示词模糊匹配的用户可调参数；完整词语精确命中不受阈值限制。"""

    force_all: bool = False
    similarity: float = DEFAULT_PROMPT_SIMILARITY
    min_matching_chars: int = DEFAULT_PROMPT_MIN_MATCHING_CHARS

    @property
    def identity(self) -> str:
        return (
            f"{PROMPT_MATCH_ALGORITHM_VERSION}|{int(self.force_all)}|"
            f"{self.similarity:.4f}|{self.min_matching_chars}"
        )


_WORD_SCAN_RE = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)


def _candidate_windows(text: str, length: int) -> List[str]:
    """从原始文本里取出可能与 ``source`` 对应的候选片段。

    单词规则只和单词比；含空格的短语规则和等长的连续单词序列比。
    直接拿整段文本做 DL 距离没有意义——长度差本身就会把相似度压到 0。
    """
    words = _WORD_SCAN_RE.findall(text)
    if not words:
        return []
    if length <= 1:
        return words
    windows: List[str] = []
    for index in range(len(words) - length + 1):
        windows.append(" ".join(words[index:index + length]))
    return windows


def _detect_segments(text: DetectText) -> List[str]:
    """把检测输入归一成"互不相连的片段"列表。

    片段之间不开滑窗：一条 cue 的尾词和下一条 cue 的首词凑成的短语在本批次里
    并不存在，据此注入规则是纯粹的假阳性与 token 成本。cue **内部**的换行仍留
    在同一个片段里——那是同一句话的排版换行，短语跨行是真实命中。
    """
    if isinstance(text, str):
        return [text] if text else []
    return [segment for segment in text if segment]


def matches_prompt_rule(
    text: DetectText, rule: Rule, config: PromptMatchConfig
) -> Optional[SimilarityResult]:
    """判断 ``rule`` 是否因精确或相似命中而进入提示词。

    完整词语/短语精确命中直接准入，忽略大小写、NFC 和同一片段内的空白差异。
    其余候选必须同时达到相似度和最少相同字符数，短词的近似拼写仍受门槛限制。
    返回最佳命中的 :class:`SimilarityResult`，未命中返回 ``None``。

    ``text`` 可以是单段字符串，也可以是片段序列（每条 cue 一段）——后者不会在
    cue 边界上开滑窗。
    """
    segments = _detect_segments(text)
    if not rule.source or not segments:
        return None
    source = normalize(rule.source.strip()).casefold()
    if not source:
        return None
    # 门槛用于约束不确定的近似拼写，不能把完全出现的短词（mace、tp 等）挡掉。
    # 复用精确替换的完整词语与 Unicode 边界守卫；仅在单个片段内折叠排版空白，
    # 不把相邻字幕或独立请求字段拼成一条本不存在的短语。
    exact_source = " ".join(source.split())
    for segment in segments:
        if find_exact_spans(exact_source, " ".join(segment.split())):
            return SimilarityResult(similarity=1.0, distance=0, matching_chars=len(exact_source))
    word_count = len(source.split())
    windows: List[str] = []
    for segment in segments:
        windows.extend(_candidate_windows(normalize(segment).casefold(), word_count))
    best: Optional[SimilarityResult] = None
    for window in windows:
        result = damerau_levenshtein(source, window)
        if result.similarity < config.similarity:
            continue
        if result.matching_chars < config.min_matching_chars:
            continue
        if best is None or result.similarity > best.similarity:
            best = result
    return best


def select_prompt_rules(
    text: DetectText, rules: Sequence[Rule], config: PromptMatchConfig
) -> List[Rule]:
    """挑出应当进入提示词的规则，保持表中顺序。

    ``force_all`` 打开时跳过全部编辑距离筛选，直接注入所有启用规则。
    检测对象必须是**翻译前处理之前的原始文本**——用已经替换过的预览文本来检测，
    会让已经被前处理修好的拼写永远匹配不上自己的规则。
    传入片段序列（每条 cue 一段）时，滑窗不会跨越 cue 边界。
    """
    enabled = [rule for rule in rules if rule.enable and rule.source]
    if config.force_all:
        return enabled
    if not _detect_segments(text):
        return []
    return [rule for rule in enabled if matches_prompt_rule(text, rule, config) is not None]


# ---------------------------------------------------------------------------
# 阶段三：翻译后模糊替换（兜底）
# ---------------------------------------------------------------------------
def _min_match_length(pattern: str, threshold_ratio: float) -> int:
    if not pattern:
        return 0
    return max(1, math.ceil(len(pattern) * threshold_ratio))


def find_match_spans(
    pattern: str, text: str, threshold_ratio: float
) -> List[Tuple[int, int]]:
    """找出 ``text`` 中与 ``pattern`` 的最长公共子串达到阈值长度的所有区间。

    使用经典的 O(len(pattern) * len(text)) 动态规划表，结果是精确的——
    ``difflib.SequenceMatcher.get_matching_blocks`` 返回的是不重叠的**子序列**，
    对 ``wembu`` vs ``wemmbo`` 这类接近但不相同的串会悄悄丢掉真正的最长公共子串。
    每个结束位置只保留最长的一个匹配，**重叠**区间合并后返回。

    首尾相接（``start == last_end``）**不算**重叠：``WembuuWembuu`` 是两次出现，
    合并成一段会被整体替换成一个 target，静默吃掉一次替换。
    """
    if not pattern or not text:
        return []
    n, m = len(pattern), len(text)
    min_match = _min_match_length(pattern, threshold_ratio)

    prev = [0] * (m + 1)
    max_len = [0] * (m + 1)

    for i in range(1, n + 1):
        curr = [0] * (m + 1)
        pch = pattern[i - 1].lower()
        for j in range(1, m + 1):
            if pch == text[j - 1].lower():
                curr[j] = prev[j - 1] + 1
                if curr[j] > max_len[j]:
                    max_len[j] = curr[j]
        prev = curr

    spans: List[Tuple[int, int]] = []
    for j in range(1, m + 1):
        if max_len[j] >= min_match:
            spans.append((j - max_len[j], j))

    if not spans:
        return []
    spans.sort()
    merged = [spans[0]]
    for start, end in spans[1:]:
        last_start, last_end = merged[-1]
        if start < last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def has_boundary_conflict(text: str, start: int, end: int) -> bool:
    """模糊匹配紧邻 ASCII 字母时拒绝：它多半只咬中了某个更长单词的一截。"""
    left_conflict = start > 0 and text[start - 1].isascii() and text[start - 1].isalpha()
    right_conflict = end < len(text) and text[end].isascii() and text[end].isalpha()
    return left_conflict or right_conflict


def _normalize_target_identifier(value: str) -> str:
    """比较目标标识时忽略展示用标点。"""
    return "".join(char.lower() for char in value if char.isalnum())


def _is_already_target_text(text: str, start: int, end: int, target: str) -> bool:
    """避免把已经呈现为该规则 target 的文本再匹配一次。"""
    if not target:
        return False
    target_lower = target.lower()
    for target_start in range(len(text)):
        target_end = target_start + len(target)
        if (
            text[target_start:target_end].lower() == target_lower
            and target_start <= start
            and end <= target_end
        ):
            return True
    target_identifier = _normalize_target_identifier(target)
    prefix_identifier = _normalize_target_identifier(text[:start])
    return bool(target_identifier) and prefix_identifier.endswith(target_identifier)


def _requires_exact(source: str) -> bool:
    """短词和多词短语强制精确：模糊匹配在这两种形状上误伤率最高。"""
    return len(source) <= 5 or " " in source


def _apply_post_rule(text: str, rule: Rule, hits: List[RuleHit]) -> str:
    threshold = 1.0 if _requires_exact(rule.source) else POST_REPLACE_THRESHOLD
    spans = find_match_spans(rule.source, text, threshold)
    if not spans:
        return text
    spans = [
        (start, end)
        for start, end in spans
        if not _is_already_target_text(text, start, end, rule.target)
    ]
    if not spans:
        return text

    accepted: List[Tuple[int, int]] = []
    for start, end in spans:
        if has_boundary_conflict(text, start, end):
            hits.append(
                RuleHit(
                    rule=rule,
                    start=start,
                    end=end,
                    original_segment=text[start:end],
                    replacement=rule.target,
                    rejected=True,
                )
            )
            continue
        accepted.append((start, end))
    if not accepted:
        return text

    result = text
    for start, end in reversed(accepted):
        segment = result[start:end]
        if segment == rule.target:
            continue
        hits.append(
            RuleHit(
                rule=rule,
                start=start,
                end=end,
                original_segment=segment,
                replacement=rule.target,
            )
        )
        result = result[:start] + rule.target + result[end:]
    return result


def apply_post_replacements(
    text: str, rules: Iterable[Rule]
) -> Tuple[str, List[RuleHit]]:
    """翻译后的模糊兜底替换，按规则顺序级联。阈值固定 80%。"""
    if not text:
        return text, []
    hits: List[RuleHit] = []
    current = text
    for rule in rules:
        if not rule.enable or not rule.source:
            continue
        current = _apply_post_rule(current, rule, hits)
    if hits:
        logger.info(
            "[terms:post_replace] 模糊替换 | 命中 %s 处 | 文本长度 %s -> %s",
            len(hits), len(text), len(current),
        )
    return current, hits


# ---------------------------------------------------------------------------
# 摘要：进入进度契约
# ---------------------------------------------------------------------------
def rules_identity(rules: Sequence[Rule]) -> str:
    """有序规则摘要。顺序变化必须让摘要变化——级联结果依赖顺序。"""
    parts = [
        f"{index}\x1f{rule.source}\x1f{rule.target}\x1f{int(rule.enable)}"
        for index, rule in enumerate(rules)
    ]
    from core.subtitle_checks.models import digest_text

    return digest_text(*parts)


def algorithm_versions() -> Dict[str, str]:
    return {
        "pre_replace": PRE_REPLACE_ALGORITHM_VERSION,
        "prompt_match": PROMPT_MATCH_ALGORITHM_VERSION,
        "post_replace": POST_REPLACE_ALGORITHM_VERSION,
    }
