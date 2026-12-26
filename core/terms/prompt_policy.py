"""`PromptKnowledgePolicy`：知识进入提示词的唯一决策点。

字段替换与专有名词原本各有一套散落的准入分支，"为什么 `Dream` 会出现在提示词里"
只能靠搜索整段 prompt 才能回答。这里把准入决策收敛成一次
:meth:`PromptKnowledgePolicy.compile`，并输出结构化 :class:`AdmissionTrace`，
让测试可以直接断言原因而不是断言字符串。

三条必须保持的语义：

* **target 不参与 source 命中** —— 相似度检测只扫描 source；
* **检测基线是处理前的原始文本** —— 用已经前处理过的预览文本检测，
  会让被修好的拼写永远匹配不上自己的规则；
 * **两张表独立筛选** —— 字段替换与专有名词各自使用自己的 force-all 和阈值。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.subtitle_checks.models import digest_text

from .matching import (
    POST_REPLACE_ALGORITHM_VERSION,
    PRE_REPLACE_ALGORITHM_VERSION,
    PROMPT_MATCH_ALGORITHM_VERSION,
    DetectText,
    PromptMatchConfig,
    Rule,
    apply_post_replacements,
    select_prompt_rules,
)

logger = logging.getLogger(__name__)

POLICY_VERSION = "3"

TERM_USAGE_INSTRUCTION = (
    "术语优先于自由翻译：字段表箭头右侧是规范拼写，按语境确认命中后使用，勿强改相似普通词。"
    "专名表箭头右侧（target）是指定译名，确认命中后必须使用且同名同译；原文已规范化也要应用专名映射，左右相同则保留。"
    "无指定译名的人名保留原文，不自行音译或意译。"
)

#: 仅提示词：不改源字幕预览，也不做译后替换。
GLOSSARY_MODE_PROMPT_ONLY = "prompt_only"
#: 仅处理替换：翻译前精确替换 + 译后模糊替换，规则不进提示词。
GLOSSARY_MODE_REPLACE_ONLY = "replace_only"
#: 先处理替换 + 提示词 + 后处理替换。
GLOSSARY_MODE_PRE_PROMPT_POST = "pre_prompt_post"

GLOSSARY_MODES = (
    GLOSSARY_MODE_PROMPT_ONLY,
    GLOSSARY_MODE_REPLACE_ONLY,
    GLOSSARY_MODE_PRE_PROMPT_POST,
)

_PROMPT_MODES = (GLOSSARY_MODE_PROMPT_ONLY, GLOSSARY_MODE_PRE_PROMPT_POST)
_PRE_REPLACE_MODES = (GLOSSARY_MODE_REPLACE_ONLY, GLOSSARY_MODE_PRE_PROMPT_POST)
_POST_REPLACE_MODES = (GLOSSARY_MODE_REPLACE_ONLY, GLOSSARY_MODE_PRE_PROMPT_POST)

#: 旧模式 -> 新模式。两个旧的"提示词 + 后处理"模式合并后都关闭 force_all。
LEGACY_MODE_MIGRATION = {
    "prompt_only": GLOSSARY_MODE_PROMPT_ONLY,
    "post_replace_only": GLOSSARY_MODE_REPLACE_ONLY,
    "prompt_and_post_replace": GLOSSARY_MODE_PRE_PROMPT_POST,
    "detect_prompt_and_post_replace": GLOSSARY_MODE_PRE_PROMPT_POST,
}


def migrate_glossary_mode(value: Any) -> str:
    """把任意历史模式值映射到三种新模式之一；无法识别时回到默认。"""
    text = str(value or "")
    if text in GLOSSARY_MODES:
        return text
    return LEGACY_MODE_MIGRATION.get(text, GLOSSARY_MODE_PRE_PROMPT_POST)


# ---------------------------------------------------------------------------
# 渲染：整个项目只有这一处生成这两个段落
# ---------------------------------------------------------------------------
GLOSSARY_HEADER = (
    "Spelling normalization hints for names and proper nouns that may appear in the source:"
)

_GLOSSARY_NOTE = (
    "- Each entry is written as \"possible source spelling\" -> \"canonical English spelling\".\n"
    "- The left side may be a misspelling or a variant; the right side is the correct English form.\n"
    "- These are hints from an approximate match, NOT unconditional replacement commands.\n"
    "- Decide from the surrounding subtitle context whether an occurrence really is that name.\n"
    "- This list is NOT exhaustive. A name missing from it is still a name.\n"
    "- Never translate or drop a name just because the similarity check did not list it here."
)

PROPER_NOUN_HEADER = "Proper nouns appearing in this subtitle:"

_PROPER_NOUN_NOTE = (
    "- These are possible proper-noun matches. Decide from the surrounding context whether each applies.\n"
    "- An entry with a target gives the translation you must use after confirming that proper noun.\n"
    "- An entry without a target only declares that the source text IS a proper noun.\n"
    "  For a person's name, keep the source unchanged; for other proper nouns, decide from context whether to translate, transliterate, or keep it as-is."
)


#: 单个段落最多渲染多少条术语。
MAX_PROMPT_ENTRIES = 500
#: 单个段落（含表头与说明）最多渲染多少字符。
MAX_PROMPT_SECTION_CHARS = 20000

_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_term_text(value: str) -> str:
    """把一条术语压成**一行、不会破坏列表结构**的文本。

    术语文本可以来自任何地方：重复字幕检查一键带入的默认文本本身就是整条 cue
    （SRT 单条 cue 天然可以跨行），外部导入的 ``.json`` 更是完全不受控。原样插进
    ``- "source" -> "target"`` 里，换行会让一条术语看起来像好几行合法列表项，
    引号会提前闭合，两者都能让注入内容与真实条目在提示词里无法区分。

    所以：所有空白（含换行/制表符）折叠成单个空格，反斜杠与双引号转义。
    """
    if not value:
        return ""
    folded = _WHITESPACE_RE.sub(" ", str(value)).strip()
    return folded.replace("\\", "\\\\").replace('"', '\\"')


def _limit_pairs(
    pairs: Sequence[Tuple[str, str]], overhead: int
) -> Tuple[List[Tuple[str, str]], int]:
    """按条数与字符数截断，返回 ``(保留的条目, 被丢弃的条数)``。

    ``force_all`` 会把整张表无条件注入提示词，大词表能直接把上下文撑爆（实测两万
    条渲染出近 60 万字符）。上限是唯一拦得住这件事的东西。
    """
    kept: List[Tuple[str, str]] = []
    used = overhead
    for index, pair in enumerate(pairs):
        if index >= MAX_PROMPT_ENTRIES:
            break
        # 按实际渲染前的安全形态预算：反斜杠和引号会被转义，不能拿原始长度
        # 乐观估算后让整段越过上限。
        sanitized = _sanitized_pairs((pair,))[0]
        # 单条渲染出来的长度上界：两侧文本 + 引号/箭头等固定装饰 + 换行。
        cost = len(sanitized[0]) + len(sanitized[1]) + 16
        if used + cost > MAX_PROMPT_SECTION_CHARS:
            break
        used += cost
        kept.append(pair)
    return kept, len(pairs) - len(kept)


def _sanitized_pairs(pairs: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    return [(sanitize_term_text(source), sanitize_term_text(target)) for source, target in pairs]


def render_glossary_section(pairs: Sequence[Tuple[str, str]]) -> str:
    if not pairs:
        return ""
    lines = [GLOSSARY_HEADER, _GLOSSARY_NOTE]
    lines.extend(f'- "{source}" -> "{target}"' for source, target in _sanitized_pairs(pairs))
    return "\n".join(lines)


def render_proper_noun_section(pairs: Sequence[Tuple[str, str]]) -> str:
    if not pairs:
        return ""
    lines = [PROPER_NOUN_HEADER, _PROPER_NOUN_NOTE]
    for source, target in _sanitized_pairs(pairs):
        if target:
            lines.append(f'- "{source}" -> "{target}"')
        else:
            lines.append(f'- "{source}" (proper noun; translation not specified)')
    return "\n".join(lines)


def limit_glossary_pairs(
    pairs: Sequence[Tuple[str, str]],
) -> Tuple[List[Tuple[str, str]], int]:
    return _limit_pairs(pairs, len(GLOSSARY_HEADER) + len(_GLOSSARY_NOTE) + 2)


def limit_proper_noun_pairs(
    pairs: Sequence[Tuple[str, str]],
) -> Tuple[List[Tuple[str, str]], int]:
    return _limit_pairs(pairs, len(PROPER_NOUN_HEADER) + len(_PROPER_NOUN_NOTE) + 2)


# ---------------------------------------------------------------------------
# 输入快照
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class GlossaryRuleView:
    """规则的只读视图；``identity`` 是内容摘要加表内序号，不是持久化 ID。"""

    source: str
    target: str
    enable: bool = True
    index: int = 0

    @property
    def identity(self) -> str:
        return f"g{self.index}:{digest_text(self.source, self.target)[:8]}"

    def to_rule(self) -> Rule:
        return Rule(source=self.source, target=self.target, enable=self.enable)


@dataclass(frozen=True)
class ProperNounView:
    source: str
    target: str
    index: int = 0
    enable: bool = True

    @property
    def identity(self) -> str:
        return f"p{self.index}:{digest_text(self.source, self.target, str(self.enable))[:8]}"

    def to_rule(self) -> Rule:
        return Rule(source=self.source, target=self.target, enable=self.enable)


@dataclass(frozen=True)
class KnowledgeSnapshot:
    """一次编译所使用的、冻结的知识来源。"""

    glossary_rules: Tuple[GlossaryRuleView, ...] = ()
    proper_nouns: Tuple[ProperNounView, ...] = ()

    @classmethod
    def capture(
        cls,
        glossary: Any = None,
        proper_noun_manager: Any = None,
    ) -> "KnowledgeSnapshot":
        rules: List[GlossaryRuleView] = []
        if glossary is not None:
            for index, rule in enumerate(getattr(glossary, "rules", []) or []):
                rules.append(
                    GlossaryRuleView(
                        source=getattr(rule, "source", ""),
                        target=getattr(rule, "target", ""),
                        enable=bool(getattr(rule, "enable", True)),
                        index=index,
                    )
                )
        nouns: List[ProperNounView] = []
        if proper_noun_manager is not None:
            for index, entry in enumerate(getattr(proper_noun_manager, "entries", []) or []):
                nouns.append(
                    ProperNounView(
                        source=getattr(entry, "source", ""),
                        target=getattr(entry, "target", ""),
                        index=index,
                        enable=bool(getattr(entry, "enable", True)),
                    )
                )
        return cls(glossary_rules=tuple(rules), proper_nouns=tuple(nouns))

    @property
    def enabled_rules(self) -> Tuple[GlossaryRuleView, ...]:
        return tuple(rule for rule in self.glossary_rules if rule.enable)

    @property
    def digest(self) -> str:
        return digest_text(
            *[rule.identity for rule in self.glossary_rules],
            *[noun.identity for noun in self.proper_nouns],
        )


@dataclass(frozen=True)
class PolicyConfig:
    """两个 use 开关、glossary mode 和两张表各自的提示词筛选参数。"""

    use_glossary: bool = True
    use_proper_nouns: bool = True
    glossary_mode: str = GLOSSARY_MODE_PRE_PROMPT_POST
    prompt_force_all: bool = False
    prompt_similarity: float = 0.50
    prompt_min_matching_chars: int = 5
    proper_noun_prompt_force_all: bool = False
    proper_noun_prompt_similarity: float = 0.50
    proper_noun_prompt_min_matching_chars: int = 5

    @classmethod
    def from_translate_config(cls, translate_config: Any) -> "PolicyConfig":
        return cls(
            use_glossary=bool(getattr(translate_config, "use_glossary", True)),
            use_proper_nouns=bool(getattr(translate_config, "use_proper_nouns", True)),
            glossary_mode=migrate_glossary_mode(
                getattr(translate_config, "glossary_mode", GLOSSARY_MODE_PRE_PROMPT_POST)
            ),
            prompt_force_all=bool(
                getattr(translate_config, "glossary_prompt_force_all", False)
            ),
            prompt_similarity=float(
                getattr(translate_config, "glossary_prompt_similarity", 0.50)
            ),
            prompt_min_matching_chars=int(
                getattr(translate_config, "glossary_prompt_min_matching_chars", 5)
            ),
            proper_noun_prompt_force_all=bool(
                getattr(translate_config, "proper_noun_prompt_force_all", False)
            ),
            proper_noun_prompt_similarity=float(
                getattr(translate_config, "proper_noun_prompt_similarity", 0.50)
            ),
            proper_noun_prompt_min_matching_chars=int(
                getattr(translate_config, "proper_noun_prompt_min_matching_chars", 5)
            ),
        )

    @property
    def prompt_match_config(self) -> PromptMatchConfig:
        return PromptMatchConfig(
            force_all=self.prompt_force_all,
            similarity=self.prompt_similarity,
            min_matching_chars=self.prompt_min_matching_chars,
        )

    @property
    def proper_noun_prompt_match_config(self) -> PromptMatchConfig:
        return PromptMatchConfig(
            force_all=self.proper_noun_prompt_force_all,
            similarity=self.proper_noun_prompt_similarity,
            min_matching_chars=self.proper_noun_prompt_min_matching_chars,
        )

    @property
    def applies_pre_replace(self) -> bool:
        return self.use_glossary and self.glossary_mode in _PRE_REPLACE_MODES

    @property
    def digest(self) -> str:
        return digest_text(
            POLICY_VERSION,
            str(self.use_glossary),
            str(self.use_proper_nouns),
            self.glossary_mode,
            self.prompt_match_config.identity,
            self.proper_noun_prompt_match_config.identity,
            PRE_REPLACE_ALGORITHM_VERSION,
            POST_REPLACE_ALGORITHM_VERSION,
        )


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
class AdmissionKind:
    GLOSSARY = "glossary"
    PROPER_NOUN = "proper_noun"


class AdmissionStage:
    PROMPT = "prompt"
    POST_REPLACE = "post_replace"


class AdmissionReason:
    DISABLED_BY_SWITCH = "disabled_by_switch"
    NO_SOURCE = "no_source"
    RULE_DISABLED = "rule_disabled"
    MODE_SENDS_ALL = "mode_sends_all"
    MODE_PROMPT_EXCLUDED = "mode_excludes_prompt"
    #: 译后替换阶段专用：该模式根本不做译后替换。复用
    #: ``MODE_PROMPT_EXCLUDED`` 会给出一个说反了的原因码，把排查引向提示词。
    MODE_POST_REPLACE_EXCLUDED = "mode_excludes_post_replace"
    FORCED_ALL = "forced_all"
    MATCHED_IN_BATCH = "matched_in_batch"
    NOT_IN_BATCH = "not_in_batch"
    ADMITTED = "admitted"
    #: 本该进提示词，但整段已达条数/字符上限而被截断。
    PROMPT_LIMIT_EXCEEDED = "prompt_limit_exceeded"


@dataclass(frozen=True)
class AdmissionTrace:
    kind: str
    identity: str
    admitted: bool
    reason: str
    stage: str = AdmissionStage.PROMPT

    def __str__(self) -> str:  # pragma: no cover - 仅用于调试输出
        verdict = "+" if self.admitted else "-"
        return f"{verdict}{self.kind}/{self.stage}:{self.identity}({self.reason})"


@dataclass(frozen=True)
class PromptKnowledge:
    glossary_section: str = ""
    proper_noun_section: str = ""
    post_replace_rules: Tuple[GlossaryRuleView, ...] = ()
    trace: Tuple[AdmissionTrace, ...] = ()
    knowledge_digest: str = ""
    policy_digest: str = ""
    policy_version: str = POLICY_VERSION

    def admitted(self, kind: str, stage: str = AdmissionStage.PROMPT) -> Tuple[str, ...]:
        return tuple(
            item.identity
            for item in self.trace
            if item.kind == kind and item.stage == stage and item.admitted
        )

    def reason_for(
        self, identity: str, stage: str = AdmissionStage.PROMPT
    ) -> Optional[str]:
        for item in self.trace:
            if item.identity == identity and item.stage == stage:
                return item.reason
        return None

    def reasons(self, stage: str = AdmissionStage.PROMPT) -> Dict[str, str]:
        return {
            item.identity: item.reason for item in self.trace if item.stage == stage
        }

    @property
    def summary(self) -> Dict[str, int]:
        """只含计数的日志摘要——绝不记录术语或字幕正文。"""
        return {
            "glossary_prompt": len(self.admitted(AdmissionKind.GLOSSARY)),
            "glossary_post_replace": len(self.post_replace_rules),
            "proper_nouns": len(self.admitted(AdmissionKind.PROPER_NOUN)),
        }


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------
def detect_text_of(payload: Any) -> str:
    """相似度检测实际扫描的文本。

    ``payload`` 里的 ``text`` 必须是**处理前**的原文：``force_all`` 上下文修订会把
    一部分上文放进真正的 ``subtitles_to_translate``，只扫描名义批次会漏掉这些行
    需要的规则，所以 seam 放在 payload 构造之后。
    """
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Sequence):
        return "\n".join(str(segment or "") for segment in payload)
    if isinstance(payload, dict):
        return "\n".join(detect_segments_of(payload))
    return ""


def detect_segments_of(payload: Any) -> Tuple[str, ...]:
    """同一份检测输入，但按 cue 切分成互不相连的片段。

    :func:`detect_text_of` 用 ``\\n`` 把整批拼成一段，滑窗因此会跨越 cue 边界，
    把"上一条的尾词 + 下一条的首词"当成本批次存在的短语（假阳性）。匹配层拿到
    片段序列就不会在边界上开窗；cue 内部的排版换行仍留在同一段里。
    """
    if isinstance(payload, str):
        return (payload,) if payload else ()
    if isinstance(payload, Sequence):
        return tuple(str(segment or "") for segment in payload)
    if isinstance(payload, dict):
        return tuple(
            str(item.get("detect_text", item.get("text", "")) or "")
            for item in payload.get("subtitles_to_translate", []) or []
        )
    return ()


class PromptKnowledgePolicy:
    """编译一次批次的知识准入结果。"""

    def compile(
        self,
        payload: Any,
        knowledge: KnowledgeSnapshot,
        policy_config: PolicyConfig,
    ) -> PromptKnowledge:
        trace: List[AdmissionTrace] = []
        detect_text = detect_segments_of(payload)
        prompt_rules, post_rules = self._compile_glossary(
            detect_text, knowledge, policy_config, trace
        )
        nouns = self._compile_proper_nouns(
            detect_text, knowledge, policy_config, trace
        )

        result = PromptKnowledge(
            glossary_section=render_glossary_section(
                [(rule.source, rule.target) for rule in prompt_rules]
            ),
            proper_noun_section=render_proper_noun_section(
                [(noun.source, noun.target) for noun in nouns]
            ),
            post_replace_rules=tuple(post_rules),
            trace=tuple(trace),
            knowledge_digest=knowledge.digest,
            policy_digest=policy_config.digest,
        )
        logger.info("[terms:prompt_policy] 准入统计 | %s", result.summary)
        return result

    # -- glossary ----------------------------------------------------------
    def _compile_glossary(
        self,
        detect_text: DetectText,
        knowledge: KnowledgeSnapshot,
        policy: PolicyConfig,
        trace: List[AdmissionTrace],
    ):
        if not policy.use_glossary or not knowledge.glossary_rules:
            for rule in knowledge.glossary_rules:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.GLOSSARY,
                        rule.identity,
                        False,
                        AdmissionReason.DISABLED_BY_SWITCH,
                    )
                )
            return (), ()

        enabled: List[GlossaryRuleView] = []
        for rule in knowledge.glossary_rules:
            if not rule.enable:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.GLOSSARY,
                        rule.identity,
                        False,
                        AdmissionReason.RULE_DISABLED,
                    )
                )
                continue
            if not rule.source:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.GLOSSARY,
                        rule.identity,
                        False,
                        AdmissionReason.NO_SOURCE,
                    )
                )
                continue
            enabled.append(rule)

        prompt_rules: List[GlossaryRuleView] = []
        if policy.glossary_mode not in _PROMPT_MODES:
            for rule in enabled:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.GLOSSARY,
                        rule.identity,
                        False,
                        AdmissionReason.MODE_PROMPT_EXCLUDED,
                    )
                )
        else:
            if policy.prompt_force_all:
                candidates = list(enabled)
                admitted_reason = AdmissionReason.FORCED_ALL
                rejected_reason = AdmissionReason.NOT_IN_BATCH
            else:
                matched = select_prompt_rules(
                    detect_text,
                    [rule.to_rule() for rule in enabled],
                    policy.prompt_match_config,
                )
                matched_keys = {(rule.source, rule.target) for rule in matched}
                candidates = [
                    rule for rule in enabled if (rule.source, rule.target) in matched_keys
                ]
                admitted_reason = AdmissionReason.MATCHED_IN_BATCH
                rejected_reason = AdmissionReason.NOT_IN_BATCH

            # 截断必须发生在写 trace 之前：被上限挡下的条目要留下自己的原因，
            # 不能先记成"已准入"再悄悄消失在渲染里。
            kept_pairs, dropped_count = limit_glossary_pairs(
                [(rule.source, rule.target) for rule in candidates]
            )
            prompt_rules = candidates[: len(kept_pairs)]
            admitted_identities = {rule.identity for rule in prompt_rules}
            candidate_identities = {rule.identity for rule in candidates}
            if dropped_count:
                logger.warning(
                    "[terms:prompt_policy] 术语段超出上限，已截断 | 丢弃 %s 条",
                    dropped_count,
                )
            for rule in enabled:
                if rule.identity in admitted_identities:
                    reason, admitted = admitted_reason, True
                elif rule.identity in candidate_identities:
                    reason, admitted = AdmissionReason.PROMPT_LIMIT_EXCEEDED, False
                else:
                    reason, admitted = rejected_reason, False
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.GLOSSARY, rule.identity, admitted, reason
                    )
                )

        # 译后替换遍历全部启用规则：即便 prompt 只带了相似命中的子集。
        post_rules: List[GlossaryRuleView] = []
        if policy.glossary_mode in _POST_REPLACE_MODES:
            post_rules = list(enabled)
        post_identities = {rule.identity for rule in post_rules}
        for rule in enabled:
            admitted = rule.identity in post_identities
            trace.append(
                AdmissionTrace(
                    AdmissionKind.GLOSSARY,
                    rule.identity,
                    admitted,
                    AdmissionReason.MODE_SENDS_ALL
                    if admitted
                    else AdmissionReason.MODE_POST_REPLACE_EXCLUDED,
                    stage=AdmissionStage.POST_REPLACE,
                )
            )
        return prompt_rules, post_rules

    # -- proper nouns ------------------------------------------------------
    def _compile_proper_nouns(
        self,
        detect_text: DetectText,
        knowledge: KnowledgeSnapshot,
        policy: PolicyConfig,
        trace: List[AdmissionTrace],
    ) -> List[ProperNounView]:
        """筛选当前请求中可能出现的专名，保留原条目的身份和表内顺序。"""
        if not policy.use_proper_nouns or not knowledge.proper_nouns:
            for noun in knowledge.proper_nouns:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.PROPER_NOUN,
                        noun.identity,
                        False,
                        AdmissionReason.DISABLED_BY_SWITCH,
                    )
                )
            return []

        enabled: List[ProperNounView] = []
        for noun in knowledge.proper_nouns:
            if not noun.enable:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.PROPER_NOUN,
                        noun.identity,
                        False,
                        AdmissionReason.RULE_DISABLED,
                    )
                )
                continue
            if not noun.source:
                trace.append(
                    AdmissionTrace(
                        AdmissionKind.PROPER_NOUN,
                        noun.identity,
                        False,
                        AdmissionReason.NO_SOURCE,
                    )
                )
                continue
            enabled.append(noun)
        if not enabled:
            return []

        if policy.proper_noun_prompt_force_all:
            candidates = list(enabled)
            admitted_reason = AdmissionReason.FORCED_ALL
        else:
            # ``select_prompt_rules`` 返回传入的同一个 Rule 对象；按对象身份映射回
            # ProperNounView，重复 source 也不会合并或丢失。
            paired_rules = [(noun, noun.to_rule()) for noun in enabled]
            selected_rule_ids = {
                id(rule)
                for rule in select_prompt_rules(
                    detect_text,
                    [rule for _noun, rule in paired_rules],
                    policy.proper_noun_prompt_match_config,
                )
            }
            candidates = [
                noun for noun, rule in paired_rules if id(rule) in selected_rule_ids
            ]
            admitted_reason = AdmissionReason.MATCHED_IN_BATCH

        kept_pairs, dropped_count = limit_proper_noun_pairs(
            [(noun.source, noun.target) for noun in candidates]
        )
        kept = candidates[: len(kept_pairs)]
        if dropped_count:
            logger.warning(
                "[terms:prompt_policy] 专有名词段超出上限，已截断 | 丢弃 %s 条",
                dropped_count,
            )
        kept_identities = {noun.identity for noun in kept}
        candidate_identities = {noun.identity for noun in candidates}
        for noun in enabled:
            if noun.identity in kept_identities:
                reason, in_prompt = admitted_reason, True
            elif noun.identity in candidate_identities:
                reason, in_prompt = AdmissionReason.PROMPT_LIMIT_EXCEEDED, False
            else:
                reason, in_prompt = AdmissionReason.NOT_IN_BATCH, False
            trace.append(
                AdmissionTrace(
                    AdmissionKind.PROPER_NOUN,
                    noun.identity,
                    in_prompt,
                    reason,
                )
            )
        return kept


DEFAULT_POLICY = PromptKnowledgePolicy()


def compile_knowledge(
    payload: Any,
    glossary: Any = None,
    proper_noun_manager: Any = None,
    translate_config: Any = None,
    policy_config: Optional[PolicyConfig] = None,
) -> PromptKnowledge:
    """给 translator / filename translator 用的便捷入口。"""
    knowledge = KnowledgeSnapshot.capture(glossary, proper_noun_manager)
    config = policy_config or PolicyConfig.from_translate_config(translate_config)
    return DEFAULT_POLICY.compile(payload, knowledge, config)


def apply_post_replace(text: str, knowledge: PromptKnowledge) -> str:
    """按编译结果执行译后模糊替换；没有准入规则时原样返回。"""
    if not text or not knowledge.post_replace_rules:
        return text
    result, _hits = apply_post_replacements(
        text, [rule.to_rule() for rule in knowledge.post_replace_rules]
    )
    return result


def enabled_pre_replace_rules(
    glossary: Any, policy_config: PolicyConfig
) -> List[Rule]:
    """当前模式下用于翻译前精确替换的有序规则；模式不含前处理时返回空列表。"""
    if not policy_config.applies_pre_replace:
        return []
    snapshot = KnowledgeSnapshot.capture(glossary=glossary)
    return [rule.to_rule() for rule in snapshot.enabled_rules if rule.source]
