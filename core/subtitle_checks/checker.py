"""`SubtitleChecker`：三类本地检查的唯一实现。

规则复刻自 Subtitle Edit（MIT，Copyright (c) 2026 Nikolaj Olsson），
许可证全文见 THIRD_PARTY_LICENSES/subtitleedit-MIT.txt。

* **重复字幕** —— Subtitle Edit *Find double lines*
* **重复词**   —— Subtitle Edit *Find double words*
* **拼写检查** —— Subtitle Edit *Spell check*

只负责定位与汇总，绝不修改字幕、绝不自动加规则。不导入 Qt、不创建 LLM 客户端、
不写文件；词层由调用方以 :class:`EnglishWordLists` 注入，便于用 fake 词典测试。
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .models import (
    CancellationToken,
    CheckConfig,
    Diagnostic,
    DoubleWordResult,
    DuplicateCueResult,
    SpellingOccurrence,
    SpellingResult,
    SubtitleCheckReport,
    SubtitleCue,
    SubtitleSnapshot,
    entry_key,
)
from .subtitle_edit_tokenizer import (
    duplicate_line_key,
    find_double_words,
    is_null_or_whitespace,
    remove_html_tags,
    split_spell_check_words,
)
from .word_lists import EMPTY_WORD_LISTS, EnglishWordLists

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")

#: 未知词的上下文片段最多保留多少字符（每侧）。
_SAMPLE_RADIUS = 24


class SubtitleChecker:
    """把字幕快照变成三份检查结果。"""

    def __init__(self, word_lists: Optional[EnglishWordLists] = None):
        self.word_lists = word_lists or EMPTY_WORD_LISTS

    def check(
        self,
        snapshot: SubtitleSnapshot,
        config: Optional[CheckConfig] = None,
        cancellation: Optional[CancellationToken] = None,
    ) -> SubtitleCheckReport:
        config = config or CheckConfig()
        cancelled = False
        diagnostics = list(self.word_lists.diagnostics)
        spell_enabled = config.check_spelling and self.word_lists.spell_available
        if config.check_spelling and not spell_enabled and not any(
            item.code == "spell_backend_unavailable" for item in diagnostics
        ):
            diagnostics.append(
                Diagnostic(
                    code="spell_backend_unavailable",
                    message="拼写检查后端不可用，已跳过拼写判断",
                )
            )

        duplicate_cues: Tuple[DuplicateCueResult, ...] = ()
        if config.detect_duplicate_cues:
            duplicate_cues = self.find_duplicate_cues(snapshot.cues)

        double_words: List[DoubleWordResult] = []
        spelling: Dict[str, _SpellingAccumulator] = {}

        for cue in snapshot.cues:
            if cancellation is not None and cancellation.cancelled:
                cancelled = True
                break
            if not cue.text:
                continue
            if config.detect_double_words:
                words = find_double_words(cue.text)
                if words:
                    double_words.append(
                        DoubleWordResult(cue_id=cue.id, text=cue.text, words=words)
                    )
            if spell_enabled:
                self._scan_spelling(cue, spelling, config)

        report = SubtitleCheckReport(
            document_key=snapshot.document_key,
            document_digest=snapshot.document_digest,
            dictionary_revision=self.word_lists.revision,
            duplicate_cues=duplicate_cues if not cancelled else (),
            double_words=tuple(double_words),
            spelling=self._summarize_spelling(spelling, config, cancellation),
            diagnostics=tuple(diagnostics),
            completed=not cancelled,
            cancelled=cancelled,
        )
        logger.info(
            "[subtitle_checks:check] 完成 | cue=%s | 重复字幕=%s | 重复词=%s | 未知词=%s | 取消=%s",
            snapshot.cue_count,
            len(report.duplicate_cues),
            len(report.double_words),
            len(report.spelling),
            cancelled,
        )
        return report

    # -- 重复字幕 ----------------------------------------------------------
    @staticmethod
    def find_duplicate_cues(cues: Sequence[SubtitleCue]) -> Tuple[DuplicateCueResult, ...]:
        """``FindDoubleLinesViewModel.Initialize``，逐条复刻。

        只比较相邻 cue；两侧去标签后任一为空即跳过；``A/A/A`` 中每条各显示一次。
        """
        results: List[DuplicateCueResult] = []
        added: set[int] = set()
        for index in range(len(cues) - 1):
            current, following = cues[index], cues[index + 1]
            current_text = remove_html_tags(current.text or "", True)
            next_text = remove_html_tags(following.text or "", True)
            if is_null_or_whitespace(current_text) or is_null_or_whitespace(next_text):
                continue
            if duplicate_line_key(current.text) != duplicate_line_key(following.text):
                continue
            for position, cue in ((index, current), (index + 1, following)):
                if position in added:
                    continue
                added.add(position)
                results.append(
                    DuplicateCueResult(
                        cue_id=cue.id,
                        text=cue.text,
                        start_ms=cue.start_ms,
                        end_ms=cue.end_ms,
                    )
                )
        return tuple(results)

    # -- 拼写 --------------------------------------------------------------
    def _scan_spelling(
        self,
        cue: SubtitleCue,
        accumulator: Dict[str, "_SpellingAccumulator"],
        config: CheckConfig,
    ) -> None:
        words = split_spell_check_words(cue.text)
        for index, word in enumerate(words):
            if self.word_lists.is_word_correct(word, cue.text, words, index):
                continue
            key = entry_key(word.text)
            if not key:
                continue
            entry = accumulator.get(key)
            if entry is None:
                entry = _SpellingAccumulator(key=key, first_surface=word.text)
                accumulator[key] = entry
            entry.count += 1
            if cue.id not in entry.cue_ids:
                entry.cue_ids.append(cue.id)
            # 样本按 cue 存：上限是"最多留几条 cue 的上下文"，不是"最多留几段
            # 不同文本"。按文本去重会让样本与 cue_ids 的下标语义彻底错开，
            # UI 的「定位」就会把另一条 cue 的上下文安到这条头上。
            if cue.id not in entry.samples and len(entry.samples) < config.max_samples_per_word:
                sample = self._context_sample(cue.text, word.index, word.length)
                if sample:
                    entry.samples[cue.id] = sample

    @staticmethod
    def _context_sample(text: str, start: int, length: int) -> str:
        low = max(0, start - _SAMPLE_RADIUS)
        high = min(len(text), start + length + _SAMPLE_RADIUS)
        return _WHITESPACE_RE.sub(" ", text[low:high]).strip()

    def _summarize_spelling(
        self,
        accumulator: Dict[str, "_SpellingAccumulator"],
        config: CheckConfig,
        cancellation: Optional[CancellationToken] = None,
    ) -> Tuple[SpellingResult, ...]:
        """汇总未知词。

        建议默认**不在这里算**：Hunspell 的 suggest 比 check 慢两个数量级，
        对几百个未知词逐个求建议会把一次检查从秒级拖到分钟级，而且这段时间
        既没有进度也无法取消。交互式调用改为在用户展开某一条时按需求建议，
        见 :attr:`CheckConfig.include_suggestions`。

        取消发生在这一步时**只跳过建议计算**，条目照常组装：建议是可选增强，
        为了它把剩余未知词整批丢掉，会让调用方拿到一份残缺却自称完整的报告。
        """
        results: List[SpellingResult] = []
        for entry in accumulator.values():
            suggestions: Tuple[str, ...] = ()
            if config.include_suggestions and not (
                cancellation is not None and cancellation.cancelled
            ):
                suggestions = self.word_lists.suggest(
                    entry.first_surface, limit=config.max_suggestions
                )
            results.append(
                SpellingResult(
                    key=entry.key,
                    first_surface=entry.first_surface,
                    count=entry.count,
                    cue_ids=tuple(entry.cue_ids),
                    samples=tuple(entry.samples.values()),
                    sample_cue_ids=tuple(entry.samples.keys()),
                    suggestions=suggestions,
                )
            )
        # 出现次数只影响排序，不代表确认；排序必须完全确定，便于测试与比对。
        results.sort(key=lambda item: (-item.count, item.key))
        return tuple(results)


class _SpellingAccumulator:
    __slots__ = ("key", "first_surface", "count", "cue_ids", "samples")

    def __init__(self, key: str, first_surface: str):
        self.key = key
        self.first_surface = first_surface
        self.count = 0
        self.cue_ids: List[int] = []
        #: cue_id -> 该 cue 里的上下文片段（插入顺序即 cue 出现顺序）。
        self.samples: Dict[int, str] = {}


def occurrences_of(result: SpellingResult) -> Tuple[SpellingOccurrence, ...]:
    """把汇总结果展开成逐次出现的位置，供 UI「定位」使用。

    样本按 cue_id 查，不按下标：``samples`` 有条数上限而 ``cue_ids`` 没有，
    用同一个下标索引两个列表会把上下文安到别的 cue 上。
    """
    sample_by_cue = dict(zip(result.sample_cue_ids, result.samples))
    return tuple(
        SpellingOccurrence(
            cue_id=cue_id,
            surface=result.first_surface,
            sample=sample_by_cue.get(cue_id, ""),
        )
        for cue_id in result.cue_ids
    )
