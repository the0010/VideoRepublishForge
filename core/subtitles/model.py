from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from subforge_app.line_splitter import (
    EMPTY_PLACEHOLDER,
    _is_cjk_or_punct,
    format_translation_for_display,
)
from subforge_app.srt_parser import Subtitle, SrtDiagnostic, parse, parse_with_diagnostics

from core.subtitles.postprocess import PostProcessSettings

logger = logging.getLogger(__name__)

# (start, end, baseline_text, translation, raw_translation)；
# translation/raw 为 None 表示该行尚未翻译。
# 第三项存的是**检测基线**文本：处理后文本随时可以从基线 + 当前规则重建，
# 反过来不行，所以能整体重建文档的行列表必须携带基线。
DocumentEntry = Tuple[str, str, str, Optional[str], Optional[str]]


def join_subtitle_text(parts: Iterable[str]) -> str:
    """把多条字幕的文本拼成一条：中日韩之间不插空格，其余按空格连接。

    合并行时原有的换行只是「这一条字幕分两行显示」的排版，拼接后不再成立，
    因此先折叠成单行再连接；译文的重新断行交给 `set_translation` 按当前
    PostProcessSettings 处理。
    """
    result = ""
    for part in parts:
        piece = " ".join((part or "").split())
        if not piece:
            continue
        if not result:
            result = piece
        elif _is_cjk_or_punct(result[-1]) and _is_cjk_or_punct(piece[0]):
            result += piece
        else:
            result += " " + piece
    return result


@dataclass
class SubtitleDocument:
    """一份字幕文档的统一状态：原文、译文和 ID 映射等。

    取代原先散落在 main_window 中的字幕文本与 ID 映射状态。

    **双层原文**（`05_LOCAL_SUBTITLE_CHECK_AND_TERM_REWORK_PLAN.md` §9）：

    * ``baseline_texts`` —— 字段替换处理**前**的当前结构文本。不受规则启用、
      禁用或修改影响，供提示词相似度检测使用。
    * ``subtitles[*].text`` —— 从基线和当前规则快照派生的**处理后**文本。
      预览表、批次划分、翻译 payload 和"导出处理后原文"都用它。

    绝不能把上一次处理后的结果当成下一次规则应用的输入——那会产生不可逆的
    累计替换（``A -> B`` 跑两遍就变成了 ``A -> C``）。

    **双层译文**同理：``raw_translations`` 是模型原始译文，``translations``
    是字段替换后的展示译文；规则变化时从原始译文重新执行译后处理。
    """

    path: str = ""
    subtitles: List[Subtitle] = field(default_factory=list)
    # 宽松解析时被丢弃的 cue。非空 => 内存文档比磁盘文件少行，导出前必须确认。
    diagnostics: List[SrtDiagnostic] = field(default_factory=list)

    def __post_init__(self):
        ids = [sub.id for sub in self.subtitles]
        if len(ids) != len(set(ids)):
            raise ValueError("字幕文档存在重复 ID")
        self._id_to_row = {sub.id: row for row, sub in enumerate(self.subtitles)}
        # 检测基线：初始等于导入时的原文，此后只随合并/删除等结构编辑变化。
        self.baseline_texts: Dict[int, str] = {sub.id: sub.text for sub in self.subtitles}
        self.translations: Dict[int, str] = {}
        self.raw_translations: Dict[int, str] = {}
        # 用户在预览表里合并/删除过行：内存中的字幕已与磁盘上的 SRT 不一致，
        # 后续翻译必须改用内存列表，否则 worker 重新解析文件会把编辑丢掉。
        self.structure_edited: bool = False
        # 当前处理后文本对应的规则摘要；重复应用同一套规则时可以直接跳过。
        self._applied_rules_identity: str = ""
        # 已有译文来自哪一份运行配置（``TranslationRunSnapshot`` 的语义指纹）。
        # 续译前用它判断新配置能否与旧译文混用；空串表示还没有译文或来源未知。
        self.translation_fingerprint: str = ""

    # -- 双层原文 ----------------------------------------------------------
    def baseline_text(self, sub_id: int) -> str:
        """该行处理前的原始文本；缺失时回退到当前文本。"""
        if sub_id in self.baseline_texts:
            return self.baseline_texts[sub_id]
        row = self._id_to_row.get(sub_id)
        return self.subtitles[row].text if row is not None else ""

    def baseline_subtitles(self) -> List[Subtitle]:
        """按当前结构返回一份携带**基线文本**的字幕列表。"""
        return [
            Subtitle(id=sub.id, start=sub.start, end=sub.end, text=self.baseline_text(sub.id))
            for sub in self.subtitles
        ]

    def detect_texts(self) -> Dict[int, str]:
        """提示词相似度检测的输入：``id -> 处理前原文``。"""
        return {sub.id: self.baseline_text(sub.id) for sub in self.subtitles}

    @property
    def applied_rules_identity(self) -> str:
        return self._applied_rules_identity

    def apply_source_rules(self, rules: Sequence[object], force: bool = False) -> List[int]:
        """从基线重建处理后文本，返回文本实际变化的行 ID。

        每次都从 ``baseline_texts`` 出发，绝不在上一次结果上再跑一遍——
        后者会让 ``A -> B``、``B -> C`` 这样的级联在第二次调用时把 ``B`` 再变成
        ``C``，而基线里根本没有 ``B``。

        ``rules`` 为空时等价于"把处理后文本还原成基线"，因此关闭全部规则可以
        无损回到原文。
        """
        from core.terms.matching import apply_pre_replacements, rules_identity

        ordered = [
            rule
            for rule in rules
            if getattr(rule, "enable", True) and getattr(rule, "source", "")
        ]
        identity = rules_identity(ordered)
        if not force and identity == self._applied_rules_identity:
            return []

        changed: List[int] = []
        for sub in self.subtitles:
            baseline = self.baseline_text(sub.id)
            processed = (
                apply_pre_replacements(baseline, ordered)[0] if ordered else baseline
            )
            if processed != sub.text:
                sub.text = processed
                changed.append(sub.id)
        self._applied_rules_identity = identity
        if changed:
            logger.info(
                "[SubtitleDocument:apply_source_rules] 规则 %s 条 | 变更 %s 行",
                len(ordered), len(changed),
            )
        return changed

    def reapply_translation_rules(
        self, rules: Sequence[object], settings: PostProcessSettings
    ) -> List[int]:
        """用当前规则从**模型原始译文**重跑译后处理，返回变化的行 ID。

        永远从 ``raw_translations`` 出发：在已经处理过的展示译文上再做一次
        模糊替换会累计改写模型输出。
        """
        from core.terms.matching import apply_post_replacements

        ordered = [
            rule
            for rule in rules
            if getattr(rule, "enable", True) and getattr(rule, "source", "")
        ]
        changed: List[int] = []
        for sub in self.subtitles:
            raw = self.raw_translations.get(sub.id)
            if raw is None:
                continue
            if raw == EMPTY_PLACEHOLDER or not raw.strip():
                continue
            processed = apply_post_replacements(raw, ordered)[0] if ordered else raw
            # 必须拿**同源**的两个展示文本比较：`processed` 还没排版，而
            # `translations` 里存的是已经排版（可能已换行）的展示文本，直接比会
            # 让每一行换行过的译文都被谎报成「已变更」。
            display = format_translation_for_display(
                processed,
                settings.preserve_model_linebreaks,
                settings.target_visual_chars,
                settings.hard_max_visual_chars,
            )
            if self.translations.get(sub.id) != display:
                self.translations[sub.id] = display
                changed.append(sub.id)
        if changed:
            logger.info(
                "[SubtitleDocument:reapply_translation_rules] 规则 %s 条 | 变更 %s 行",
                len(ordered), len(changed),
            )
        return changed

    @classmethod
    def load(cls, path: str, strict: bool = True) -> "SubtitleDocument":
        """Load an SRT file.

        ``strict`` propagates :class:`SrtParseError`. The lenient path keeps the
        readable cues but records ``diagnostics`` so the caller can refuse to
        export a document that is quietly missing lines.
        """
        logger.info("加载字幕文档: %s", path)
        if strict:
            return cls(path=path, subtitles=parse(path))
        subtitles, diagnostics = parse_with_diagnostics(path)
        return cls(path=path, subtitles=subtitles, diagnostics=list(diagnostics))

    @property
    def has_diagnostics(self) -> bool:
        return bool(self.diagnostics)

    @property
    def id_to_row(self) -> Dict[int, int]:
        return self._id_to_row

    @property
    def empty_translation_ids(self) -> set[int]:
        """当前已收到结果、但没有有效译文的字幕 ID。"""
        return {
            sub.id
            for sub in self.subtitles
            if sub.id in self.translations and not self.is_real_translation(sub.id)
        }

    def is_pending(self, sub_id: int) -> bool:
        """该行是否尚未收到任何译文（翻译进行中，尚未轮到这一批）。

        与「空文本」不同：pending 表示还没写入过结果，只有在翻译完成 /
        中断 / 停止时调用 `fill_missing_as_empty` 落定后，才会变成空文本。
        """
        return sub_id not in self.translations

    def is_real_translation(self, sub_id: int) -> bool:
        """该行是否已有真正有效的译文（非空、非占位符）。"""
        text = self.translations.get(sub_id, "")
        return bool(text) and bool(text.strip()) and text != EMPTY_PLACEHOLDER

    def untranslated_ids(self) -> List[int]:
        return [s.id for s in self.subtitles if not self.is_real_translation(s.id)]

    def set_translation(
        self,
        sub_id: int,
        raw_text: str,
        settings: PostProcessSettings,
    ) -> str:
        """接收 API 原始译文，格式化后存入文档并返回展示文本。"""
        self._require_subtitle_id(sub_id)
        display = format_translation_for_display(
            raw_text,
            settings.preserve_model_linebreaks,
            settings.target_visual_chars,
            settings.hard_max_visual_chars,
        )
        self.raw_translations[sub_id] = raw_text
        self.translations[sub_id] = display
        return display

    def update_translation(
        self,
        sub_id: int,
        display_text: str,
        settings: PostProcessSettings,
    ) -> None:
        """用户手动编辑表格译文后调用。"""
        self._require_subtitle_id(sub_id)
        if not display_text.strip():
            display_text = EMPTY_PLACEHOLDER
        self.translations[sub_id] = display_text
        self.raw_translations[sub_id] = display_text

    def fill_missing_as_empty(self) -> List[int]:
        """把尚未翻译的行标记为 [翻译为空]，便于在 UI/导出中暴露。

        返回实际被改写的 id 列表，调用方可据此只重绘这些行，避免为一次
        中断而整表刷新。
        """
        changed: List[int] = []
        for sub in self.subtitles:
            if not self.is_real_translation(sub.id):
                if self.translations.get(sub.id) != EMPTY_PLACEHOLDER:
                    changed.append(sub.id)
                self.translations[sub.id] = EMPTY_PLACEHOLDER
                self.raw_translations.pop(sub.id, None)
        return changed

    def clear_translations(self) -> List[int]:
        """丢弃全部译文，回到「一条都没翻过」的状态。

        整篇重译的起点：不清空的话，旧译文会在整轮跑完前一直摆在表格里，
        用户看到的和「继续翻译」完全一样。原文侧的状态（基线文本、已应用的
        规则状态）与译文无关，一律保留。

        返回原先带有译文的 id 列表，调用方可据此决定刷新范围。
        """
        changed = sorted(self.translations)
        self.translations.clear()
        self.raw_translations.clear()
        # 没有译文就谈不上「来自哪套配置」；留着旧指纹会让下一次续译拿它
        # 与新配置比对，得出一个没有译文可混用的兼容性结论。
        self.translation_fingerprint = ""
        if changed:
            logger.info(
                "[SubtitleDocument:clear_translations] 清空译文 | %s 行", len(changed)
            )
        return changed

    def _entries(self) -> List[DocumentEntry]:
        """把当前文档摊平成可整体重建的行列表（携带**基线**文本）。"""
        return [
            (
                sub.start,
                sub.end,
                self.baseline_text(sub.id),
                self.translations.get(sub.id),
                self.raw_translations.get(sub.id),
            )
            for sub in self.subtitles
        ]

    def _apply_entries(
        self,
        entries: List[DocumentEntry],
        source_rules: Optional[Sequence[object]] = None,
    ) -> None:
        """用行列表整体重建文档，ID 重新编号为 1..N。

        译文、raw 译文与基线文本都以 ID 为键，合并/删除会让原有
        编号出现空洞；就地删改会留下悬空 ID（导出时 `generate_translated_srt`
        按 subtitles 取译文，取不到就变成空文本）。所以这里连同映射一起重建。

        入参携带的是**基线**文本，重建后再按 ``source_rules`` 重新派生处理后
        文本——否则合并/删除之后基线与处理后文本就会各自漂移。
        """
        subtitles: List[Subtitle] = []
        baseline_texts: Dict[int, str] = {}
        translations: Dict[int, str] = {}
        raw_translations: Dict[int, str] = {}
        for new_id, (start, end, text, translation, raw) in enumerate(
            entries, start=1
        ):
            subtitles.append(Subtitle(id=new_id, start=start, end=end, text=text))
            baseline_texts[new_id] = text
            if translation is not None:
                translations[new_id] = translation
            if raw is not None:
                raw_translations[new_id] = raw

        self.subtitles = subtitles
        self._id_to_row = {sub.id: row for row, sub in enumerate(subtitles)}
        self.baseline_texts = baseline_texts
        self.translations = translations
        self.raw_translations = raw_translations
        # 结构变了，处理后文本必须从新的基线重新派生（force：规则摘要没变，
        # 但行的身份全变了）。
        self._applied_rules_identity = ""
        if source_rules is not None:
            self.apply_source_rules(source_rules, force=True)
        self.structure_edited = True

    def delete_rows(
        self,
        rows: Iterable[int],
        source_rules: Optional[Sequence[object]] = None,
    ) -> int:
        """删除指定行（行号，非 ID），返回实际删除的条数。"""
        total = len(self.subtitles)
        dropped = {row for row in rows if 0 <= row < total}
        if not dropped:
            return 0
        entries = [
            entry for row, entry in enumerate(self._entries()) if row not in dropped
        ]
        self._apply_entries(entries, source_rules)
        logger.info("[SubtitleDocument:delete_rows] 删除 %s 行，剩余 %s 条", len(dropped), len(entries))
        return len(dropped)

    def merge_rows(
        self,
        rows: Iterable[int],
        settings: PostProcessSettings,
        source_rules: Optional[Sequence[object]] = None,
    ) -> Optional[int]:
        """把选中行合并成一条，返回合并后那一行的行号；不足两行时返回 None。

        取 [min, max] 的整段而不是只取被选中的行：中间若留下未选中的行，
        合并后的时间轴（首行 start → 末行 end）会把它整个覆盖，SRT 里就出现
        了重叠字幕。整段合并是用户选择跨行时唯一自洽的语义。
        """
        total = len(self.subtitles)
        valid = sorted({row for row in rows if 0 <= row < total})
        if len(valid) < 2:
            return None

        entries = self._entries()
        span = list(range(valid[0], valid[-1] + 1))
        merged_text = join_subtitle_text(entries[row][2] for row in span)
        translated = [entries[row][3] for row in span]
        raws = [entries[row][4] for row in span]

        merged_translation: Optional[str] = None
        merged_raw: Optional[str] = None
        if any(text is not None for text in translated):
            # 有任意一行翻译过就保留译文列；占位符不参与拼接，全为占位符时
            # 合并结果仍是占位符，避免把 "[翻译为空]" 拼进真实译文里。
            merged_translation = (
                join_subtitle_text(
                    text
                    for text in translated
                    if text and text.strip() and text != EMPTY_PLACEHOLDER
                )
                or EMPTY_PLACEHOLDER
            )
            merged_raw = (
                join_subtitle_text(
                    text
                    for text in raws
                    if text and text.strip() and text != EMPTY_PLACEHOLDER
                )
                or None
            )

        merged_entry: DocumentEntry = (
            entries[span[0]][0],
            entries[span[-1]][1],
            merged_text,
            merged_translation,
            merged_raw,
        )
        new_entries = entries[: span[0]] + [merged_entry] + entries[span[-1] + 1 :]
        self._apply_entries(new_entries, source_rules)

        merged_row = span[0]
        if merged_raw is not None:
            # 拼接后的译文是一整行长文本，按当前断句设置重新排版。
            self.set_translation(self.subtitles[merged_row].id, merged_raw, settings)
        logger.info(
            "[SubtitleDocument:merge_rows] 合并 %s 行为第 %s 条，剩余 %s 条",
            len(span),
            merged_row + 1,
            len(new_entries),
        )
        return merged_row

    def reformat_translations(self, settings: PostProcessSettings) -> List[int]:
        """用一套设置对整份文档的展示译文做一次原子重排，返回变化的行 ID。

        运行途中修改排版设置时用它：逐批套用新设置会让同一份文档的前后批次
        格式不同，正确做法是等本次任务结束后整份重排一次。永远从模型原始译文
        出发，重排不会累计改写模型输出。
        """
        changed: List[int] = []
        for sub in self.subtitles:
            raw = self.raw_translations.get(sub.id)
            if raw is None:
                continue
            if raw == EMPTY_PLACEHOLDER or not raw.strip():
                continue
            display = format_translation_for_display(
                raw,
                settings.preserve_model_linebreaks,
                settings.target_visual_chars,
                settings.hard_max_visual_chars,
            )
            if self.translations.get(sub.id) == display:
                continue
            self.translations[sub.id] = display
            changed.append(sub.id)
        if changed:
            logger.info(
                "[SubtitleDocument:reformat_translations] 统一重排 | 变更 %s 行",
                len(changed),
            )
        return changed

    def record_translation_source(self, fingerprint: str) -> None:
        """记下已有译文来自哪一份运行配置。"""
        self.translation_fingerprint = str(fingerprint or "")

    def translation_source_matches(self, fingerprint: str) -> bool:
        """新配置能否与文档中已有的译文混用。

        文档还没有译文，或来源未知（旧会话遗留），都视为兼容——此时没有任何
        可混用的旧结果，拦下来只会平白挡住用户。
        """
        if not self.translation_fingerprint:
            return True
        if not any(
            self.is_real_translation(sub.id) for sub in self.subtitles
        ):
            return True
        return self.translation_fingerprint == str(fingerprint or "")

    def _require_subtitle_id(self, sub_id: int) -> None:
        if sub_id not in self.id_to_row:
            raise KeyError(f"字幕 ID 不属于当前文档: {sub_id}")

    def restore(
        self,
        translations: Dict[int, str],
        raw_translations: Optional[Dict[int, str]] = None,
        baseline_texts: Optional[Dict[int, str]] = None,
    ) -> None:
        """从外部快照恢复译文（用于批量文件切换）。

        ``raw_translations`` 与显示文本必须分开恢复：省略它会让 raw 停留在上
        一份文档，续译时把旧原始译文当成当前文档的已有结果。
        ``baseline_texts`` 同理——省略它会让检测基线停留在处理后的文本上。

        """
        if baseline_texts is not None:
            self.baseline_texts = dict(baseline_texts)
            # 基线换了，处理后文本必须从新基线重新派生；不复位摘要，
            # apply_source_rules 会因"规则没变"而短路，处理后文本停留在上一份
            # 文档上——正是这个类努力避免的双层原文漂移。
            self._applied_rules_identity = ""
        self.translations = dict(translations)
        self.raw_translations = dict(
            raw_translations if raw_translations is not None else translations
        )

    def translated_count(self) -> int:
        return sum(1 for s in self.subtitles if self.is_real_translation(s.id))

    def export_work_state(self) -> Dict[str, object]:
        """Return the complete editable subtitle state used by resume storage.

        The caller owns metadata and credential filtering. This public codec keeps
        baseline/processed source and raw/display translations separate so a
        restore never reapplies replacements or formatting to already edited text.
        """
        cues = [
            {
                "id": subtitle.id,
                "start": subtitle.start,
                "end": subtitle.end,
                "baseline_text": self.baseline_text(subtitle.id),
                "processed_text": subtitle.text,
            }
            for subtitle in self.subtitles
        ]
        return {
            "path": self.path,
            "cues": cues,
            "structure_edited": bool(self.structure_edited),
            "applied_rules_identity": self._applied_rules_identity,
            "diagnostics": [
                {
                    "block_index": item.block_index,
                    "reason": item.reason,
                    "detail": item.detail,
                }
                for item in self.diagnostics
            ],
            "raw_translations": {str(key): value for key, value in self.raw_translations.items()},
            "translations": {str(key): value for key, value in self.translations.items()},
            "translation_fingerprint": self.translation_fingerprint,
        }

    @classmethod
    def from_work_state(cls, value: Dict[str, object]) -> "SubtitleDocument":
        """Rebuild a working document without parsing or touching its source file."""
        cues = value.get("cues") or []
        subtitles = [
            Subtitle(
                id=int(item["id"]),
                start=str(item["start"]),
                end=str(item["end"]),
                text=str(item["processed_text"]),
            )
            for item in cues
        ]
        diagnostics = [
            SrtDiagnostic(
                block_index=int(item["block_index"]),
                reason=str(item["reason"]),
                detail=str(item["detail"]),
            )
            for item in (value.get("diagnostics") or [])
        ]
        document = cls(path=str(value.get("path") or ""), subtitles=subtitles, diagnostics=diagnostics)
        document.restore_work_state(value)
        return document

    def restore_work_state(self, value: Dict[str, object]) -> None:
        """Restore the complete public editable state from a validated payload."""
        cues = value.get("cues") or []
        cue_ids = {int(item["id"]) for item in cues}
        if len(cue_ids) != len(cues):
            raise ValueError("subtitle IDs must be unique")
        subtitles = [
            Subtitle(
                id=int(item["id"]),
                start=str(item["start"]),
                end=str(item["end"]),
                text=str(item["processed_text"]),
            )
            for item in cues
        ]
        baseline = {
            int(item["id"]): str(item["baseline_text"])
            for item in cues
        }
        raw_translations = {
            int(key): str(text)
            for key, text in (value.get("raw_translations") or {}).items()
        }
        translations = {
            int(key): str(text)
            for key, text in (value.get("translations") or {}).items()
        }
        if not set(raw_translations).issubset(cue_ids) or not set(translations).issubset(cue_ids):
            raise ValueError("translation IDs must belong to the restored document")
        diagnostics = [
            item if isinstance(item, SrtDiagnostic) else SrtDiagnostic(
                block_index=int(item["block_index"]),
                reason=str(item["reason"]),
                detail=str(item["detail"]),
            )
            for item in (value.get("diagnostics") or [])
        ]
        self.path = str(value.get("path") or "")
        self.subtitles = subtitles
        self._id_to_row = {subtitle.id: row for row, subtitle in enumerate(subtitles)}
        self.baseline_texts = baseline
        self.raw_translations = raw_translations
        self.translations = translations
        self.structure_edited = bool(value.get("structure_edited", False))
        self._applied_rules_identity = str(value.get("applied_rules_identity") or "")
        self.translation_fingerprint = str(value.get("translation_fingerprint") or "")
        self.diagnostics = diagnostics


@dataclass(frozen=True)
class TranslationInput:
    """翻译任务的统一输入契约。

    单文件、批量、继续翻译、选中重译和动态加入队列全部使用这一份结构：
    worker 拿到的是**冻结的内存快照**，绝不在 worker 里重新解析磁盘 SRT——
    合并/删除和字段替换前处理都还没写回文件。

    * ``subtitles`` —— 处理后的源文本，直接作为翻译 payload；
    * ``detect_texts`` —— 处理前的原文，供提示词相似度检测；
    * ``existing_translations`` —— 模型**原始**译文，续译时作为已有结果；
    * ``selected_ids`` —— ``None`` 表示整篇。
    """

    path: str
    subtitles: Tuple[Subtitle, ...] = ()
    detect_texts: Dict[int, str] = field(default_factory=dict)
    existing_translations: Dict[int, str] = field(default_factory=dict)
    selected_ids: Optional[Tuple[int, ...]] = None
    # Kept separately from the current missing set so a restored operation can
    # preserve its original batch/selection contract.
    operation_target_ids: Optional[Tuple[int, ...]] = None

    @classmethod
    def from_document(
        cls,
        document: "SubtitleDocument",
        selected_ids: Optional[Iterable[int]] = None,
        include_existing: bool = True,
    ) -> "TranslationInput":
        return cls(
            path=document.path,
            subtitles=tuple(
                Subtitle(id=s.id, start=s.start, end=s.end, text=s.text)
                for s in document.subtitles
            ),
            detect_texts=document.detect_texts(),
            existing_translations=(
                dict(document.raw_translations) if include_existing else {}
            ),
            selected_ids=tuple(selected_ids) if selected_ids is not None else None,
            operation_target_ids=(
                tuple(selected_ids)
                if selected_ids is not None
                else tuple(sub.id for sub in document.subtitles)
            ),
        )

    @classmethod
    def for_operation(
        cls,
        document: "SubtitleDocument",
        *,
        action: str,
        target_ids: Optional[Iterable[int]] = None,
        committed_translations: Optional[Dict[int, str]] = None,
    ) -> "TranslationInput":
        """Freeze input for a stable operation target, including resumed work."""
        targets = tuple(target_ids) if target_ids is not None else None
        existing = dict(document.raw_translations)
        if action in {"retranslate", "selected_retranslate"} and targets is not None:
            for sub_id in targets:
                existing.pop(sub_id, None)
        if committed_translations:
            existing.update(committed_translations)
        return cls(
            path=document.path,
            subtitles=tuple(
                Subtitle(id=s.id, start=s.start, end=s.end, text=s.text)
                for s in document.subtitles
            ),
            detect_texts=document.detect_texts(),
            existing_translations=existing,
            selected_ids=targets,
            operation_target_ids=(
                targets
                if targets is not None
                else tuple(sub.id for sub in document.subtitles)
            ),
        )

    @classmethod
    def from_subtitles(
        cls,
        path: str,
        subtitles: Iterable[Subtitle],
        selected_ids: Optional[Iterable[int]] = None,
        existing_translations: Optional[Dict[int, str]] = None,
    ) -> "TranslationInput":
        """没有 SubtitleDocument 的调用方（API、CLI）用这个构造。

        没有字段替换前处理时，检测基线就等于字幕自身的文本。
        """
        frozen = tuple(
            Subtitle(id=s.id, start=s.start, end=s.end, text=s.text) for s in subtitles
        )
        return cls(
            path=path,
            subtitles=frozen,
            detect_texts={s.id: s.text for s in frozen},
            existing_translations=dict(existing_translations or {}),
            selected_ids=tuple(selected_ids) if selected_ids is not None else None,
        )

    @property
    def selected_subtitles(self) -> List[Subtitle]:
        if self.selected_ids is None:
            return list(self.subtitles)
        wanted = set(self.selected_ids)
        return [s for s in self.subtitles if s.id in wanted]
