"""本地字幕检查的纯数据契约。

本模块是 :mod:`core.subtitle_checks` 的地基，必须保持：

* 不导入 GUI 绑定（PyQt5）、LLM 客户端或任何网络库；
* 不读写文件系统；
* 所有区间都是 Python code point 的左闭右开 ``[start, end)``。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# 归一化与摘要
# ---------------------------------------------------------------------------
def normalize_text(value: str) -> str:
    """Unicode NFC 归一化；不改动大小写，也不折叠撇号。

    Subtitle Edit 的词表匹配是**逐字符**的（`_names.Contains(word)`），
    因此这里绝不能像旧的上下文分析那样把 ``’`` 悄悄换成 ``'``——
    那会让 ``don’t`` 与词典里的 ``don't`` 混为一谈，改变准入结论。
    """
    if not value:
        return ""
    return unicodedata.normalize("NFC", value)


def entry_key(value: str) -> str:
    """字段替换 / 专有名词 / 拼写结果统一的归一化 key：trim + NFC + casefold。"""
    return normalize_text(value.strip()).casefold()


def digest_text(*parts: str) -> str:
    """稳定的短摘要；只用于比对，不用于安全用途。"""
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(normalize_text(part).encode("utf-8"))
        hasher.update(b"\x1f")
    return hasher.hexdigest()[:32]


_TIMECODE_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*$")


def parse_timecode_ms(value: str) -> Optional[int]:
    """解析 ``HH:MM:SS,mmm`` / ``HH:MM:SS.mmm``；无法解析时返回 ``None``。"""
    if not isinstance(value, str):
        return None
    match = _TIMECODE_RE.match(value)
    if not match:
        return None
    hours, minutes, seconds, millis = match.groups()
    return (
        int(hours) * 3_600_000
        + int(minutes) * 60_000
        + int(seconds) * 1_000
        + int(millis.ljust(3, "0"))
    )


# ---------------------------------------------------------------------------
# 输入快照
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SubtitleCue:
    id: int
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None

    @property
    def text_digest(self) -> str:
        return digest_text(self.text)


@dataclass(frozen=True)
class SubtitleSnapshot:
    """一次检查所绑定的、不可变的字幕内容。

    ``document_key`` 通常是字幕文件路径，但检查本身不会去读这个路径——
    快照必须由调用方从**内存预览**构造，否则字段替换处理后的文本、
    以及尚未落盘的合并/删除都不会被扫描到。
    """

    document_key: str
    cues: Tuple[SubtitleCue, ...]
    source_language: str = ""
    target_language: str = ""

    @classmethod
    def from_subtitles(
        cls,
        document_key: str,
        subtitles: Iterable[object],
        source_language: str = "",
        target_language: str = "",
    ) -> "SubtitleSnapshot":
        """从 ``srt_parser.Subtitle``（或任何具备同名属性的对象）构造快照。"""
        cues: List[SubtitleCue] = []
        for subtitle in subtitles:
            start = getattr(subtitle, "start", None)
            end = getattr(subtitle, "end", None)
            cues.append(
                SubtitleCue(
                    id=int(getattr(subtitle, "id")),
                    text=str(getattr(subtitle, "text", "") or ""),
                    start_ms=start if isinstance(start, int) else parse_timecode_ms(start or ""),
                    end_ms=end if isinstance(end, int) else parse_timecode_ms(end or ""),
                )
            )
        return cls(
            document_key=document_key,
            cues=tuple(cues),
            source_language=source_language,
            target_language=target_language,
        )

    @property
    def cue_count(self) -> int:
        return len(self.cues)

    @property
    def document_digest(self) -> str:
        hasher = hashlib.sha256()
        for cue in self.cues:
            hasher.update(str(cue.id).encode("utf-8"))
            hasher.update(b"\x1e")
            hasher.update(normalize_text(cue.text).encode("utf-8"))
            hasher.update(b"\x1f")
        return hasher.hexdigest()[:32]

    def cue_by_id(self, cue_id: int) -> Optional[SubtitleCue]:
        for cue in self.cues:
            if cue.id == cue_id:
                return cue
        return None


# ---------------------------------------------------------------------------
# 检查结果
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DuplicateCueResult:
    """一条参与相邻重复的 cue；``A/A/A`` 中每条各出现一次。"""

    cue_id: int
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None

    @property
    def default_term_text(self) -> str:
        """分流到确认窗口时的默认带入文本：完整字幕行。"""
        return self.text


@dataclass(frozen=True)
class DoubleWordResult:
    """一条含相邻重复词的 cue；``words`` 是该 cue 中的全部命中。"""

    cue_id: int
    text: str
    words: Tuple[str, ...] = ()

    @property
    def joined_words(self) -> str:
        return ", ".join(self.words)

    @property
    def default_term_text(self) -> str:
        """默认带入文本：重复单词本身（多个命中时取第一个）。"""
        return self.words[0] if self.words else ""


@dataclass(frozen=True)
class SpellingOccurrence:
    cue_id: int
    surface: str
    sample: str = ""


@dataclass(frozen=True)
class SpellingResult:
    """一个未知词的汇总结果。

    按 ``trim + NFC + casefold`` 汇总，同一未知词只显示一行，
    但首次表面形式、出现次数、全部 cue 位置和示例上下文都保留。
    """

    key: str
    first_surface: str
    count: int
    cue_ids: Tuple[int, ...] = ()
    samples: Tuple[str, ...] = ()
    #: 与 ``samples`` 逐项对齐的 cue id。样本数受上限约束、cue 数不受，两者
    #: 长度不同，只有这张对照表能把"某条上下文属于哪条 cue"说清楚。
    sample_cue_ids: Tuple[int, ...] = ()
    suggestions: Tuple[str, ...] = ()

    @property
    def default_term_text(self) -> str:
        """默认带入文本：未知 token 的首次表面形式。"""
        return self.first_surface


class DiagnosticLevel:
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    level: str = DiagnosticLevel.WARNING
    detail: str = ""


@dataclass(frozen=True)
class SubtitleCheckReport:
    """一次「检查字幕与人名」的完整结果。"""

    document_key: str
    document_digest: str
    dictionary_revision: str = ""
    duplicate_cues: Tuple[DuplicateCueResult, ...] = ()
    double_words: Tuple[DoubleWordResult, ...] = ()
    spelling: Tuple[SpellingResult, ...] = ()
    diagnostics: Tuple[Diagnostic, ...] = ()
    completed: bool = True
    cancelled: bool = False

    @property
    def counts(self) -> Dict[str, int]:
        return {
            "duplicate_cues": len(self.duplicate_cues),
            "double_words": len(self.double_words),
            "spelling": len(self.spelling),
        }


@dataclass(frozen=True)
class CheckConfig:
    """检查的可调项；``revision`` 参与缓存 key。"""

    detect_duplicate_cues: bool = True
    detect_double_words: bool = True
    check_spelling: bool = True
    max_samples_per_word: int = 3
    max_suggestions: int = 8
    #: 是否在扫描结束时就把每个未知词的 Hunspell 建议算出来。
    #: 默认关闭：Hunspell 出建议比查词慢两个数量级（每词约 0.2 秒），
    #: 几百个未知词会让一次检查跑到分钟级。
    #: 交互式调用应保持关闭，等用户真的要添加某一条时再单独算。
    include_suggestions: bool = False

    @property
    def revision(self) -> str:
        return digest_text(
            *[
                str(getattr(self, name))
                for name in (
                    "detect_duplicate_cues",
                    "detect_double_words",
                    "check_spelling",
                    "max_samples_per_word",
                    "max_suggestions",
                    "include_suggestions",
                )
            ]
        )


class CancellationToken:
    """协作式取消；扫描在每条 cue 边界检查一次。"""

    def __init__(self):
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def __bool__(self) -> bool:  # pragma: no cover - 防止误用真值判断
        raise TypeError("请显式判断 CancellationToken.cancelled")


def sorted_unique(values: Sequence[str]) -> Tuple[str, ...]:
    """建议列表的确定性顺序：保持首次出现顺序并去重。

    多个 Hunspell 后端会给出大量重叠建议，用集合排序会让展示顺序
    随词典加载顺序抖动；这里固定成「先出现的先展示」。
    """
    seen: set = set()
    result: List[str] = []
    for value in values:
        if not value:
            continue
        key = normalize_text(value)
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return tuple(result)
