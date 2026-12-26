from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import json
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.terms.prompt_policy import (
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODE_PROMPT_ONLY,
    GLOSSARY_MODE_REPLACE_ONLY,
    AdmissionKind,
    KnowledgeSnapshot,
    PolicyConfig,
    PromptKnowledge,
    PromptKnowledgePolicy,
    TERM_USAGE_INSTRUCTION,
    apply_post_replace,
    compile_knowledge,
    migrate_glossary_mode,
)
from core.llm import LLMClient, RequestOptions
from core.llm.types import (
    APIConfig,
    APIError,
    BACKUP_TRIGGER_ANY_ERROR,
    BACKUP_TRIGGER_NEVER,
    BACKUP_TRIGGER_TRANSPORT_ONLY,
    CONTENT_ERROR_KINDS,
    ErrorKind,
    NON_FAILOVER_KINDS,
    RETRYABLE_STATUS_CODES,
    TRANSPORT_ERROR_KINDS,
    TranslationStoppedError,
    _wait_interruptible,
    build_backup_config,
    classify_error,
    compute_backoff,
    has_backup_configuration,
)
from .glossary_manager import GlossaryManager
from .progress_events import (
    PHASE_PLANNED,
    PHASE_RETRYING,
    PHASE_RUNNING,
    TranslationProgress,
)
from .progress_manager import build_progress_contract
from .proper_noun_manager import ProperNounManager
from .srt_parser import Subtitle
from .text_postprocess import remove_terminal_period
from .validator import validate
from .duplicate_subtitles import (
    consecutive_duplicate_spans,
    format_id_ranges,
    format_ordinal_spans,
)


BATCH_MODE_FIXED = "fixed_count"
BATCH_MODE_CHARS = "max_chars"
BATCH_MODE_TOKENS = "max_tokens"

CTX_REVISION_DISABLED = "disabled"
CTX_REVISION_FORCE_ALL = "force_all"


def unpack_batch_payload(payload: Dict) -> Dict[int, str]:
    """拆出批次译文，并兼容旧的裸 ``id -> text`` 负载。"""
    if "translations" in payload:
        return payload.get("translations") or {}
    return payload

BOUNDARY_COHESION_RULE = (
    "- **衔接历史译文**：`previous_context` 中如果包含了 `txt`"
    "（上一批次的真实译文），你必须仔细比对。确保当前批次的翻译与上一批次的结尾完美衔接。"
    "**绝对不要重复翻译上一批次已经翻译过的词意，也绝对不能遗漏上一句未翻译完的语义！"
)

def _get_translate_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "tsl": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "integer",
                            "description": "The subtitle id, must match input exactly"
                        },
                        "txt": {
                            "type": "string",
                            "description": "The translated subtitle text. The field name MUST be exactly 'txt', not 'text'."
                        }
                    },
                    "required": ["id", "txt"]
                }
            }
        },
        "required": ["tsl"]
    }

SYSTEM_PROMPT_BASE = (
    "你是专业字幕译者。把源字幕自然、准确地译为目标语言，尽量保留原意、语气和断句。\n\n"
    "仅翻译 `subtitles_to_translate`，逐条保留原 ID，不得漏译、合并或拆分。`previous_context` 与 `next_context` 只作只读参考，不得输出其内容。\n"
    + TERM_USAGE_INSTRUCTION
    + "\n保留原文换行和未完句的语气。只返回 JSON：{\"tsl\":[{\"id\":1,\"txt\":\"译文\"}]}，每条只含对应 ID 与译文，不附解释或 Markdown。"
)

SYSTEM_PROMPT_LOW_COST = (
    "把待译字幕译为目标语言，表达自然且忠实原意。\n"
    "只译 `subtitles_to_translate`，逐条原样返回 ID，不得遗漏、合并或拆分；上下文只读，不得输出。"
    + TERM_USAGE_INSTRUCTION
    + "保持断句和换行。仅返回合法 JSON：{\"tsl\":[{\"id\":1,\"txt\":\"译文\"}]}，不加说明。"
)

# 默认固定规则前缀用于提高支持前缀缓存的服务商复用机会。动态术语和字幕数据
# 始终留在 user 消息中；实际缓存命中由服务商决定。
SYSTEM_PROMPT_CACHE_BASE = SYSTEM_PROMPT_BASE
USER_PROMPT_TEMPLATE = """{DYNAMIC_INSTRUCTIONS}
只翻译 `subtitles_to_translate`，准确返回 {subtitle_count} 条 JSON 结果。
{CONTEXT_DATA_INSTRUCTION}
输出前核对人名与术语映射，纠正漏用；只返回结果。
输入数据：{json_data}"""

USER_PROMPT_CACHE_TEMPLATE = USER_PROMPT_TEMPLATE


@dataclass
class BatchConfig:
    mode: str = BATCH_MODE_TOKENS
    max_count: int = 100
    max_chars: int = 3000
    max_tokens: int = 1000
    context_size: int = 20


@dataclass
class TranslateConfig:
    source_lang: str = "English"
    target_lang: str = "Simplified Chinese"
    batch: BatchConfig = field(default_factory=BatchConfig)
    #: 单个 API 的尝试次数基线。历史字段，同时进入运行语义指纹，因此保留原名
    #: 与默认值；主/备的实际预算由下面两个字段解析（见 ``__post_init__``）。
    max_retries: int = 3
    #: 主 API 的尝试次数。None 表示沿用 ``max_retries``。
    primary_max_attempts: Optional[int] = None
    #: 备用 API 的尝试次数。None 表示 ``max(1, max_retries - 1)``——备用通常是更
    #: 弱的模型，给它和主 API 同样的预算只会把失败的批次拖得更久。
    backup_max_attempts: Optional[int] = None
    #: 传输层失败（限流/5xx/连接/超时）的退避参数，单位秒。
    retry_backoff_base: float = 1.0
    retry_backoff_cap: float = 30.0
    #: 内容类失败（空响应/结构不合规/校验不过）的退避参数。服务端本身是好的，
    #: 没必要久等，立刻换个温度再试一次更划算。
    content_backoff_base: float = 0.5
    content_backoff_cap: float = 2.0
    #: 传输压力的上限档位。拆分回退会把一个批次变成多次 _call_with_retry，每次
    #: 都从 attempt=1 重新起算退避——压力档位让退避跨调用继续累积，限流时不会
    #: 因为拆分而把请求频率重新拉满。0 表示关闭该机制。
    transport_pressure_cap: int = 4
    #: 连续多少次调用在主 API 上耗尽预算后打开熔断，冷却期内直接走备用。
    #: 计数单位是 ``_call_with_retry`` 调用，拆分回退会让一个大批次产生多次。
    breaker_failure_threshold: int = 3
    breaker_cooldown_seconds: float = 60.0
    breaker_max_cooldown_seconds: float = 600.0
    force_json: bool = True
    use_glossary: bool = True
    glossary_mode: str = GLOSSARY_MODE_PRE_PROMPT_POST
    # 字段替换提示词相似度筛选。
    glossary_prompt_force_all: bool = False
    glossary_prompt_similarity: float = 0.50
    glossary_prompt_min_matching_chars: int = 5
    use_proper_nouns: bool = True
    # 专有名词提示词筛选独立于字段替换；从不参与文本替换。
    proper_noun_prompt_force_all: bool = False
    proper_noun_prompt_similarity: float = 0.50
    proper_noun_prompt_min_matching_chars: int = 5
    target_visual_chars: int = 14
    hard_max_visual_chars: int = 18
    preserve_model_linebreaks: bool = False
    context_revision: str = CTX_REVISION_FORCE_ALL
    remove_terminal_period: bool = True
    #: 控制约束文字的精简程度；默认保留标准提示，较大的云端模型可选择开启。
    low_cost_mode: bool = False
    #: 旧调用方兼容字段。缓存友好布局现在总是启用，值不再影响提示词或运行身份。
    compact_system_prompt: bool = False
    #: 连续重复原文超过阈值时复用成功译文，避免重复请求。
    skip_duplicate_subtitles: bool = True
    duplicate_subtitle_threshold: int = 10

    def __post_init__(self):
        # 旧配置文件里可能仍是四种模式之一；在唯一的入口处收敛成三种。
        self.glossary_mode = migrate_glossary_mode(self.glossary_mode)
        try:
            self.duplicate_subtitle_threshold = min(
                1000, max(1, int(self.duplicate_subtitle_threshold))
            )
        except (TypeError, ValueError, OverflowError):
            self.duplicate_subtitle_threshold = 10
        baseline = max(1, int(self.max_retries or 1))
        if self.primary_max_attempts is None:
            self.primary_max_attempts = baseline
        if self.backup_max_attempts is None:
            self.backup_max_attempts = max(1, baseline - 1)
        self.primary_max_attempts = max(1, int(self.primary_max_attempts))
        self.backup_max_attempts = max(1, int(self.backup_max_attempts))


def estimate_tokens(text: str) -> float:
    """Legacy batch-sizing heuristic; do not treat as a usage or billing estimate."""
    return len(text) / 3.5


def estimate_prompt_tokens_coarse(text: str) -> int:
    """Estimate prompt tokens from characters without a tokenizer dependency.

    CJK codepoints count approximately one each; ASCII alphanumeric runs use a
    rough four-character grouping; punctuation and other visible characters
    count individually. This is a planning aid only, not provider usage.
    """
    estimate = 0.0
    ascii_run = 0

    def flush_ascii_run() -> None:
        nonlocal estimate, ascii_run
        if ascii_run:
            estimate += max(1, round(ascii_run / 4))
            ascii_run = 0

    for char in str(text or ""):
        if char.isspace():
            flush_ascii_run()
            continue
        if char.isascii() and char.isalnum():
            ascii_run += 1
        else:
            flush_ascii_run()
            estimate += 1.0
    flush_ascii_run()
    return int(round(estimate))


def estimate_translation_output_tokens(payload: dict, target_lang: str) -> int:
    """Roughly estimate subtitle JSON output size from source text and row count."""
    items = payload.get("subtitles_to_translate", []) if isinstance(payload, dict) else []
    items = items if isinstance(items, list) else []
    source_text = "\n".join(
        str(item.get("text", "") or "")
        for item in items
        if isinstance(item, dict)
    )
    source_tokens = estimate_prompt_tokens_coarse(source_text)
    language = str(target_lang or "").casefold()
    cjk_target = any(
        marker in language
        for marker in ("chinese", "中文", "japanese", "日本", "korean", "한국")
    )
    translated_text_tokens = round(source_tokens * (1.2 if cjk_target else 1.0))
    # The compact `tsl` JSON still spends tokens on brackets, keys, quotes and IDs.
    return max(1, translated_text_tokens + len(items) * 7 + 6)


def _log_translation_token_estimate(
    system_prompt: str,
    user_prompt: str,
    payload: dict,
    target_lang: str,
) -> None:
    system_estimate = estimate_prompt_tokens_coarse(system_prompt)
    user_estimate = estimate_prompt_tokens_coarse(user_prompt)
    logger.info(
        "[translator:token_estimate] 字符/脚本规则粗估，仅含提示文本、不含消息与schema开销，"
        "非服务端usage/计费数据 | system≈%s | 本批user≈%s | 合计≈%s tokens | "
        "预计可见输出≈%s tokens（不含隐藏推理tokens，非限制值）",
        system_estimate,
        user_estimate,
        system_estimate + user_estimate,
        estimate_translation_output_tokens(payload, target_lang),
    )


def _is_safe_split(left_text: str, right_text: str) -> bool:
    left = left_text.strip()
    right = right_text.strip()
    if not left or not right:
        return True

    sentence_enders = ".!?。！？…\"'」』"

    if right[0].islower():
        return False

    if left[-1] not in sentence_enders:
        return False

    return True


def split_batches(
    subtitles: List[Subtitle], config: BatchConfig
) -> List[List[Subtitle]]:
    logger.info(f"[translator:split_batches] 输入: {len(subtitles)} 条字幕 | 模式: {config.mode}")
    batches: List[List[Subtitle]] = []
    i = 0
    while i < len(subtitles):
        batch: List[Subtitle] = []
        accumulated = 0.0

        while i < len(subtitles):
            sub = subtitles[i]

            should_break = False
            if config.mode == BATCH_MODE_FIXED:
                # ``batch and`` 不能省：``max_count <= 0`` 时空批次立刻 break，
                # 外层 ``if batch:`` 不追加、``i`` 不前进，整个翻译线程无声死循环。
                # 每批至少吃掉一条才能保证 while 一定收敛。
                if batch and len(batch) >= config.max_count:
                    should_break = True
            else:
                if config.mode == BATCH_MODE_TOKENS:
                    text_len = estimate_tokens(sub.text)
                else:
                    text_len = len(sub.text)

                if batch and accumulated + text_len > (
                    config.max_chars if config.mode == BATCH_MODE_CHARS else config.max_tokens
                ):
                    should_break = True

            if should_break:
                if batch and not _is_safe_split(batch[-1].text, sub.text):
                    safe_idx = -1
                    for k in range(len(batch) - 1, 0, -1):
                        if _is_safe_split(batch[k - 1].text, batch[k].text):
                            safe_idx = k - 1
                            break

                    if safe_idx != -1 and safe_idx >= len(batch) // 2:
                        revert_count = len(batch) - 1 - safe_idx
                        i -= revert_count
                        batch = batch[: safe_idx + 1]
                        logger.info(f"[translator:split_batches] 安全回退 {revert_count} 条 | 批次将包含 {len(batch)} 条")
                    else:
                        logger.info(f"[translator:split_batches] 硬截断: 找不到安全断句点 | sub.id={sub.id}")
                else:
                    logger.info(f"[translator:split_batches] 正常断句: 批次达上限 | sub.id={sub.id}")
                break

            batch.append(sub)
            if config.mode != BATCH_MODE_FIXED:
                accumulated += text_len
            i += 1

        if batch:
            batch_ids = [s.id for s in batch]
            logger.info(f"[translator:split_batches] 批次 {len(batches)+1}: {len(batch)} 条 | ID范围 {batch_ids[0]}-{batch_ids[-1]} | 累计 {accumulated:.1f}")
            batches.append(batch)

    logger.info(f"[translator:split_batches] 共分割 {len(batches)} 个批次")
    return batches


def split_selected_batches(
    all_subtitles: List[Subtitle], selected_ids: List[int], config: BatchConfig
) -> List[List[Subtitle]]:
    """Split a sparse selection into batches that never cross unselected rows."""
    selected_id_set = set(selected_ids)
    selected_runs: List[List[Subtitle]] = []
    current_run: List[Subtitle] = []

    for subtitle in all_subtitles:
        if subtitle.id in selected_id_set:
            current_run.append(subtitle)
        elif current_run:
            selected_runs.append(current_run)
            current_run = []
    if current_run:
        selected_runs.append(current_run)

    batches = [batch for run in selected_runs for batch in split_batches(run, config)]
    logger.info(
        "[translator:split_selected_batches] 选中 %s 条字幕，分为 %s 个连续段、%s 个批次",
        len(selected_id_set), len(selected_runs), len(batches),
    )
    return batches


def build_payload(
    all_subtitles: List[Subtitle],
    batch: List[Subtitle],
    context_size: int,
    current_translations: Dict[int, str],
    context_revision: str = CTX_REVISION_FORCE_ALL,
) -> dict:
    if not batch:
        return {}

    all_ids = {s.id: idx for idx, s in enumerate(all_subtitles)}
    first_idx = all_ids.get(batch[0].id, 0)
    last_idx = all_ids.get(batch[-1].id, len(all_subtitles) - 1)

    def _source_text(sub: Subtitle) -> str:
        """首次翻译必须保留完整原文，避免静默漏译尾部内容。"""
        return sub.text

    if context_revision == CTX_REVISION_FORCE_ALL:
        # 需要强制重译的紧邻上文也作为待翻译文本
        translatable_start = max(0, first_idx - context_size)
        translatable_end = last_idx + 1
        subs_to_translate = [
            {"id": s.id, "text": _source_text(s)}
            for s in all_subtitles[translatable_start:translatable_end]
        ]

        # 上文的上文作为已翻译的参考上下文
        prev_ctx_start = max(0, translatable_start - context_size)
        prev_ctx_end = translatable_start
        prev_context = []
        for s in all_subtitles[prev_ctx_start:prev_ctx_end]:
            item = {"text": s.text}
            if s.id in current_translations:
                item["txt"] = current_translations[s.id]
            prev_context.append(item)

        # 下文作为未翻译的参考上下文
        next_ctx_start = last_idx + 1
        next_ctx_end = min(len(all_subtitles), last_idx + 1 + context_size)
        next_context = [
            {"text": s.text}
            for s in all_subtitles[next_ctx_start:next_ctx_end]
        ]
    else:
        # 禁用修正：保持原有上下文逻辑
        ctx_start = max(0, first_idx - context_size)
        ctx_end = min(len(all_subtitles), last_idx + 1 + context_size)

        prev_context = []
        for s in all_subtitles[ctx_start:first_idx]:
            item = {"text": s.text}
            if s.id in current_translations:
                item["txt"] = current_translations[s.id]
            prev_context.append(item)

        next_context = [{"text": s.text} for s in all_subtitles[last_idx + 1 : ctx_end]]
        subs_to_translate = [{"id": s.id, "text": _source_text(s)} for s in batch]

    logger.info(f"[translator:build_payload] subtitles_to_translate: {len(subs_to_translate)} 条 | "
          f"prev_context: {len(prev_context)} 条 | next_context: {len(next_context)} 条")
    return {
        "previous_context": prev_context,
        "subtitles_to_translate": subs_to_translate,
        "next_context": next_context,
    }


def _build_context_data_instruction(
    context_revision: str, *, low_cost_mode: bool = False
) -> str:
    if context_revision == CTX_REVISION_FORCE_ALL:
        if low_cost_mode:
            return (
                '仅翻译 "subtitles_to_translate" 中的内容（其中已包含需重译的紧邻上文）。'
                '"previous_context" 与 "next_context" 只作参考，不要输出。'
            )
        return (
            '"subtitles_to_translate" 数组中的每一条字幕都必须翻译，包括当前批次和紧邻的上文。\n'
            '"previous_context" 是上文的上文，其中的 `txt` 是已有译文，仅供你理解更前面的语境，'
            '**绝对不要翻译 previous_context，也不要把它拼接到 subtitles_to_translate 的译文中**。\n'
            '"next_context" 里的文本仅供理解后续剧情参考，绝对不要翻译。'
        )
    if low_cost_mode:
        return '上下文仅供参考，不要翻译或拼接到结果中。'
    return (
        '"previous_context" 和 "next_context" 里的文本只给你看，帮你理解剧情的，'
        '**绝对不要把它们翻译出来，也不要把它们拼接到你的译文中！**'
    )


def assemble_system_prompt(
    knowledge: PromptKnowledge,
    translate_config: TranslateConfig,
    has_prev_context: bool = False,
) -> str:
    """把已编译的知识段落填进系统提示词模板。

    准入决策全部发生在 :class:`PromptKnowledgePolicy`；这里只负责排版，
    不再有第二处“要不要发送这条规则”的分支。
    """
    logger.info(
        "[translator:assemble_system_prompt] has_prev_context=%s | context_revision=%s | "
        "glossary_mode=%s | 准入=%s",
        has_prev_context,
        translate_config.context_revision,
        translate_config.glossary_mode,
        knowledge.summary,
    )
    source_lang = re.sub(r"\s+", " ", str(translate_config.source_lang or "")).strip()
    target_lang = re.sub(r"\s+", " ", str(translate_config.target_lang or "")).strip()
    base = (
        SYSTEM_PROMPT_LOW_COST
        if bool(getattr(translate_config, "low_cost_mode", False))
        else SYSTEM_PROMPT_BASE
    )
    prompt = (
        f"{base}\n\n源语言：{source_lang}；目标语言：{target_lang}。"
    )
    # 只记录长度，绝不记录提示词正文：它可能含敏感字幕与术语。
    logger.info(
        "[translator:assemble_system_prompt] 布局=稳定规则前缀 | 字数=%s | 低成本模式=%s",
        len(prompt),
        bool(getattr(translate_config, "low_cost_mode", False)),
    )
    return prompt


def build_system_prompt(
    glossary: Optional[GlossaryManager],
    proper_noun_manager: Optional[ProperNounManager],
    translate_config: TranslateConfig,
    has_prev_context: bool = False,
    detect_text: str = "",
) -> str:
    """便捷入口：调用方手上只有一段检测文本而没有完整 payload。

    ``detect_text`` 必须是**字段替换前处理之前**的原始文本；空串在非 force_all
    模式下等价于"没有任何规则相似命中"。
    """
    knowledge = compile_knowledge(
        detect_text,
        glossary=glossary,
        proper_noun_manager=proper_noun_manager,
        translate_config=translate_config,
    )
    return assemble_system_prompt(knowledge, translate_config, has_prev_context)


def build_user_prompt(
    payload: dict,
    source_lang: str,
    target_lang: str,
    context_revision: str = CTX_REVISION_FORCE_ALL,
    compact_json: bool = False,
    prompt_knowledge: Optional[PromptKnowledge] = None,
    cache_optimized: bool = False,
    low_cost_mode: bool = False,
) -> str:
    # 紧凑 JSON 与稳定 system 前缀默认生效，不再受旧 compact_system_prompt
    # 配置影响。保留两个旧入参只为兼容外部调用方。
    json_data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    subtitle_count = len(payload.get("subtitles_to_translate", []))
    has_context = len(payload.get("previous_context", [])) > 0
    context_data_instruction = _build_context_data_instruction(
        context_revision, low_cost_mode=low_cost_mode
    )
    dynamic_instructions = []
    if prompt_knowledge is not None:
        if prompt_knowledge.glossary_section:
            dynamic_instructions.append(
                "【本批字段拼写提示】\n" + prompt_knowledge.glossary_section
            )
        if prompt_knowledge.proper_noun_section:
            dynamic_instructions.append(
                "【本批专有名词候选】\n" + prompt_knowledge.proper_noun_section
            )
    dynamic_text = "\n\n".join(dynamic_instructions)
    result = USER_PROMPT_TEMPLATE.format(
        source_lang=source_lang,
        target_lang=target_lang,
        subtitle_count=subtitle_count,
        json_data=json_data,
        CONTEXT_DATA_INSTRUCTION=context_data_instruction,
        DYNAMIC_INSTRUCTIONS=dynamic_text,
    )
    logger.info(f"[translator:build_user_prompt] 用户提示词字符数: {len(result)} | "
          f"subtitle_count={subtitle_count} | has_context={has_context}")
    return result


class _PrimaryHealthBreaker:
    """跨批次共享的主 API 健康状态。

    没有它，每个批次都要独立地把主 API 重试到耗尽才肯换备用——主 API 真的宕
    了时，这笔学费按批次数重复缴纳。反过来，旧实现里那个一旦置位就永不复位的
    ``_prefer_backup`` 又是另一个极端：主 API 恢复了也回不去，整轮翻译被锁死在
    更弱的备用模型上。熔断器同时解决这两头。

    状态机::

        CLOSED  --连续 threshold 次调用级失败-->  OPEN
        OPEN    --冷却结束-->                    HALF_OPEN（放行一次探测）
        HALF_OPEN --探测成功-->                  CLOSED（冷却时间复位）
                  --探测失败-->                  OPEN（冷却时间翻倍，封顶）
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        max_cooldown_seconds: float = 600.0,
        clock: Optional[Callable[[], float]] = None,
    ):
        self._failure_threshold = max(1, int(failure_threshold))
        self._base_cooldown = max(0.0, float(cooldown_seconds))
        self._max_cooldown = max(self._base_cooldown, float(max_cooldown_seconds))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._state = self.CLOSED
        self._consecutive_failures = 0
        self._cooldown = self._base_cooldown
        self._opened_at = 0.0
        self.opened_count = 0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def is_cooling_down(self) -> bool:
        """只读查询：现在是否处于"主 API 冷却中"。不改变状态。"""
        with self._lock:
            return (
                self._state == self.OPEN
                and self._clock() - self._opened_at < self._cooldown
            )

    def should_use_backup(self) -> bool:
        """冷却期内返回 True；冷却结束则转 HALF_OPEN 并放行一次主 API 探测。"""
        with self._lock:
            if self._state != self.OPEN:
                return False
            if self._clock() - self._opened_at < self._cooldown:
                return True
            self._state = self.HALF_OPEN
            logger.info("[breaker] 冷却结束，转入 HALF_OPEN，放行一次主 API 探测")
            return False

    def record_success(self) -> None:
        with self._lock:
            if self._state != self.CLOSED:
                logger.info("[breaker] 主 API 探测成功，熔断关闭")
            self._state = self.CLOSED
            self._consecutive_failures = 0
            self._cooldown = self._base_cooldown

    def record_failure(self) -> Optional[float]:
        """记一次调用级的主 API 失败；返回新打开的冷却秒数，未打开则 None。"""
        with self._lock:
            self._consecutive_failures += 1
            if self._state == self.HALF_OPEN:
                # 探测也失败：主 API 还没缓过来，冷却时间翻倍再等。
                self._cooldown = min(self._max_cooldown, max(self._cooldown, 1.0) * 2)
                return self._open_locked()
            if (
                self._state == self.CLOSED
                and self._consecutive_failures >= self._failure_threshold
            ):
                return self._open_locked()
            return None

    def force_open(self, reason: str) -> float:
        """Directly open the breaker for an explicit temporary failover."""
        with self._lock:
            self._consecutive_failures = max(
                self._consecutive_failures, self._failure_threshold
            )
            logger.info("[breaker] 强制打开熔断 | 原因: %s", reason)
            return self._open_locked() or self._cooldown

    def force_close(self) -> None:
        self.record_success()

    def _open_locked(self) -> float:
        self._state = self.OPEN
        self._opened_at = self._clock()
        self.opened_count += 1
        logger.info(
            "[breaker] 熔断打开 | 连续失败 %s 次 | 冷却 %.0fs",
            self._consecutive_failures,
            self._cooldown,
        )
        return self._cooldown


@dataclass
class _LegOutcome:
    """一条"在某个 API 上把预算用完"的调用腿的结果。"""

    data: Optional[dict] = None
    error: Optional[BaseException] = None
    kind: ErrorKind = ErrorKind.UNKNOWN
    #: True 表示当前 API 不应继续重试；主 API 的凭据错误仍可切到备用。
    abort: bool = False


class Translator:
    def __init__(
        self,
        api_config: APIConfig,
        translate_config: TranslateConfig,
        glossary: Optional[GlossaryManager] = None,
        proper_noun_manager: Optional[ProperNounManager] = None,
        progress: Optional[Any] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        batch_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        existing_translations: Optional[Dict[int, str]] = None,
        detect_texts: Optional[Dict[int, str]] = None,
        progress_callback: Optional[Callable[[TranslationProgress], None]] = None,
        request_limiter=None,
        checkpoint_sink=None,
        operation_binding=None,
    ):
        self.api_config = api_config
        self.checkpoint_sink = checkpoint_sink
        self.operation_binding = operation_binding
        self.committed_translations: Dict[int, str] = {}
        self.config = translate_config
        self.glossary = glossary
        self.proper_noun_manager = proper_noun_manager
        # 字段替换前处理之前的原始文本，按字幕 ID 索引。提示词相似度检测必须
        # 扫描它而不是 payload 里已经替换过的文本，否则被前处理修好的拼写
        # 永远匹配不上自己的规则。缺失的 ID 回退到 payload 自身的文本。
        self.detect_texts: Dict[int, str] = dict(detect_texts or {})
        self.progress = progress
        self._log = log_callback or (lambda msg: None)
        self.batch_callback = batch_callback
        # 结构化进度：批次序号由这里直接发出，调用方不得再从日志字符串里提取。
        self.progress_callback = progress_callback
        self._progress_target_ids: set[int] = set()
        self._progress_succeeded_ids: set[int] = set()
        self._progress_failed_ids: set[int] = set()
        self._progress_total_batches = 0
        self._last_progress = TranslationProgress()
        self._client = LLMClient(api_config)
        self._client.request_limiter = request_limiter
        self._backup_client: Optional[LLMClient] = None
        if has_backup_configuration(api_config):
            backup_config = self._build_backup_config(api_config)
            self._backup_client = LLMClient(backup_config)
            self._backup_client.request_limiter = request_limiter
            logger.info("[translator:__init__] 备用 API 已启用 | base_url=%s | model=%s", backup_config.base_url, backup_config.model)
        self._stop_flag = False
        # 主 API 的健康状态跨批次共享，取代了旧的、一旦置位就再也回不去的
        # _prefer_backup 布尔值（后者仍作为属性保留，见下）。
        self._breaker_impl = self._new_breaker()
        self._api_stats: Dict[str, Counter] = {
            "主": Counter(),
            "备用": Counter(),
        }
        self._api_wait_seconds = 0.0
        self._transport_pressure = 0
        self.existing_translations: Dict[int, str] = dict(existing_translations or {})
        self._duplicate_groups: Dict[int, List[int]] = {}
        self._duplicate_alias_to_rep: Dict[int, int] = {}
        self._duplicate_source_runs: List[List[int]] = []
        self._duplicate_scope_ids: set[int] = set()
        self._duplicate_reused_ids: set[int] = set()

    def _new_breaker(self) -> _PrimaryHealthBreaker:
        config = getattr(self, "config", None)
        return _PrimaryHealthBreaker(
            failure_threshold=getattr(config, "breaker_failure_threshold", 3),
            cooldown_seconds=getattr(config, "breaker_cooldown_seconds", 60.0),
            max_cooldown_seconds=getattr(config, "breaker_max_cooldown_seconds", 600.0),
        )

    @property
    def _breaker(self) -> _PrimaryHealthBreaker:
        """懒创建：测试会用 ``Translator.__new__`` 绕过 ``__init__``。"""
        breaker = getattr(self, "_breaker_impl", None)
        if breaker is None:
            breaker = self._new_breaker()
            self._breaker_impl = breaker
        return breaker

    @property
    def _stats(self) -> Dict[str, Counter]:
        stats = getattr(self, "_api_stats", None)
        if stats is None:
            stats = {"主": Counter(), "备用": Counter()}
            self._api_stats = stats
        return stats

    @property
    def _prefer_backup(self) -> bool:
        """兼容旧接口：主 API 正在冷却时等价于"优先用备用"。

        用 :meth:`is_cooling_down` 而不是 ``state != CLOSED``：HALF_OPEN 期间实际
        选路是**走主 API 探测**，此时报告"偏好备用"会误导调用方。也不能直接调
        ``should_use_backup()``——那是个会推进状态机的动作，不该藏在属性读取里。
        """
        return self._breaker.is_cooling_down()

    @_prefer_backup.setter
    def _prefer_backup(self, value: bool) -> None:
        if value:
            self._breaker.force_open("_prefer_backup 被显式置位")
        else:
            self._breaker.force_close()

    def _build_backup_config(self, config: APIConfig) -> APIConfig:
        return build_backup_config(config)

    def _backup_allowed(self) -> bool:
        """备用 API 在这一轮里是否被允许使用（不看具体错误）。

        起始选路（熔断打开时）和失败转移都必须过这一关，否则
        ``backup_trigger="never"`` 会在熔断打开后被绕过——那类用户恰恰是最
        在意"宁可失败也不要悄悄换成弱模型"的。
        """
        if self._backup_client is None:
            return False
        if not getattr(self.api_config, "backup_enabled", False):
            return False
        trigger = getattr(self.api_config, "backup_trigger", BACKUP_TRIGGER_ANY_ERROR)
        return trigger != BACKUP_TRIGGER_NEVER

    def _should_switch_to_backup(self, e: BaseException) -> bool:
        """主 API 已经把预算用完之后，这个错误值不值得换备用重来一遍。

        按 :class:`ErrorKind` 判断，不再对错误文案做子串匹配——``"429" in text``
        会被响应长度、token 数、超时秒数这类无关数字误触发。主 API 的
        凭据错误可以由独立配置的备用 API 接手；请求体错误仍不可切换。
        """
        if not self._backup_allowed():
            return False
        trigger = getattr(
            self.api_config, "backup_trigger", BACKUP_TRIGGER_ANY_ERROR
        )
        kind = classify_error(e)
        if kind in NON_FAILOVER_KINDS:
            return False
        if trigger == BACKUP_TRIGGER_TRANSPORT_ONLY:
            return kind in TRANSPORT_ERROR_KINDS
        # any_error：除请求体错误外都允许。主 API 的预算此时已经耗尽，
        # 真正的取舍是"更弱的模型"还是"整批丢失"，前者更好。
        return True

    def _primary_attempts(self) -> int:
        return max(1, int(getattr(self.config, "primary_max_attempts", None)
                          or getattr(self.config, "max_retries", 1) or 1))

    def _backup_attempts(self) -> int:
        configured = getattr(self.config, "backup_max_attempts", None)
        if configured is not None:
            return max(1, int(configured))
        return max(1, self._primary_attempts() - 1)

    def _record_attempt(self, label: str, outcome: str, kind: Optional[ErrorKind] = None) -> None:
        stats = self._stats.setdefault(label, Counter())
        stats["attempts"] += 1
        stats[outcome] += 1
        if kind is not None:
            stats[f"kind:{kind.value}"] += 1

    def _log_api_summary(self) -> None:
        """把这一轮主/备各自承担了多少、为什么失败，一次性说清楚。

        备用通常是明显更弱的模型；它到底扛了 5% 还是 95% 的翻译量，直接决定
        译文质量，用户有权知道，而不是只能从满屏 INFO 里自己拼。

        整体吞异常：它跑在 ``translate()`` 的 finally 里，而 ``self._log`` 是调用
        方传进来的回调（GUI 侧是 PyQt 信号，对象销毁后 emit 会抛）。纯观测代码
        绝不能顶替掉正在传播的真实异常。
        """
        try:
            self._emit_api_summary()
        except Exception:
            logger.exception("[translator:api_summary] 汇总输出失败，已忽略")

    def _emit_api_summary(self) -> None:
        parts = []
        for label in ("主", "备用"):
            stats = self._stats.get(label) or Counter()
            if not stats.get("attempts"):
                continue
            reasons = ", ".join(
                f"{key.split(':', 1)[1]}={value}"
                for key, value in sorted(stats.items())
                if key.startswith("kind:")
            )
            part = (
                f"{label} API: {stats.get('success', 0)}/{stats['attempts']} 次成功"
            )
            if reasons:
                part += f"（失败归因: {reasons}）"
            parts.append(part)
        if not parts:
            return
        summary = " | ".join(parts)
        summary += f" | 退避等待合计 {getattr(self, '_api_wait_seconds', 0.0):.0f}s"
        if self._breaker.opened_count:
            summary += f" | 主 API 熔断 {self._breaker.opened_count} 次"
        logger.info("[translator:api_summary] %s", summary)
        self._log(f"API 调用汇总 — {summary}")

    def stop(self):
        self._stop_flag = True
        self._client.cancel()
        if self._backup_client is not None:
            self._backup_client.cancel()

    @property
    def policy_config(self) -> PolicyConfig:
        """冻结两个 use 开关、glossary mode 与提示词匹配参数。"""
        return PolicyConfig.from_translate_config(self.config)

    def detect_text_for(self, payload: Any) -> tuple[str, ...] | str:
        """本批次相似度检测所用的**处理前**原始文本。

        seam 必须在 payload 构造之后：``force_all`` 会把一部分上文放进真正的
        ``subtitles_to_translate``，只扫描名义批次会漏掉那些行需要的规则。
        """
        if not isinstance(payload, dict):
            return str(payload or "")
        # 保留 cue 边界：匹配层会按片段开候选窗口，拼成一个字符串会把前一条
        # 结尾和下一条开头伪造成同一句短语。
        return tuple(
            str(self.detect_texts.get(item.get("id"), item.get("text", "")) or "")
            for item in payload.get("subtitles_to_translate", []) or []
        )

    @staticmethod
    def _has_translation(translations: Dict[int, str], sub_id: int) -> bool:
        return bool(str(translations.get(sub_id, "") or "").strip())

    def _configure_duplicate_groups(
        self,
        subtitles: List[Subtitle],
        scope_ids: set[int],
        current_translations: Dict[int, str],
        *,
        retranslate: bool = False,
    ) -> None:
        """Build file-order duplicate groups using pre-processing source text."""
        self._duplicate_groups = {}
        self._duplicate_alias_to_rep = {}
        self._duplicate_source_runs = []
        self._duplicate_scope_ids = set(scope_ids)
        self._duplicate_reused_ids = set()

        if not bool(getattr(self.config, "skip_duplicate_subtitles", True)):
            return

        threshold = max(1, int(getattr(self.config, "duplicate_subtitle_threshold", 10)))
        source_texts = [
            str(self.detect_texts.get(item.id, item.text) or "")
            for item in subtitles
        ]
        duplicate_descriptions: List[str] = []
        for start, end in consecutive_duplicate_spans(source_texts, threshold):
            run_ids = [subtitle.id for subtitle in subtitles[start:end]]
            self._duplicate_source_runs.append(run_ids)
            active_ids = [sub_id for sub_id in run_ids if sub_id in scope_ids]
            if not active_ids:
                continue

            original_rep = run_ids[0]
            if retranslate:
                # A manual retranslation must generate one fresh result from
                # within the selection; old translations are only context.
                if len(active_ids) < 2:
                    continue
                representative = active_ids[0]
            elif original_rep in active_ids or self._has_translation(
                current_translations, original_rep
            ):
                representative = original_rep
            else:
                representative = active_ids[0]

            aliases = [sub_id for sub_id in active_ids if sub_id != representative]
            if aliases:
                self._duplicate_groups[representative] = aliases
                self._duplicate_alias_to_rep.update(
                    {sub_id: representative for sub_id in aliases}
                )
                ordinal = format_ordinal_spans([(start, end)])
                expected_ids = list(range(start + 1, end + 1))
                id_note = (
                    f"（字幕 ID {format_id_ranges(run_ids)}）"
                    if run_ids != expected_ids
                    else ""
                )
                duplicate_descriptions.append(f"{ordinal}{id_note}")

        alias_count = sum(len(aliases) for aliases in self._duplicate_groups.values())
        if alias_count:
            message = (
                f"检测到 {len(self._duplicate_groups)} 组连续重复字幕；"
                f"超过 {threshold} 条时只翻译代表字幕，其余复用成功译文。"
                f"位置：{'、'.join(duplicate_descriptions)}。"
            )
            logger.info("[translator:duplicate_subtitles] %s", message)
            self._log(message)

    def _filter_duplicate_payload(
        self,
        payload: Dict[str, Any],
        current_translations: Dict[int, str],
        preferred_ids: Optional[set[int]] = None,
    ) -> None:
        """Keep one exact-text representative in a payload, including force_all context."""
        items = payload.get("subtitles_to_translate", [])
        source_runs = getattr(self, "_duplicate_source_runs", [])
        duplicate_groups = getattr(self, "_duplicate_groups", {})
        alias_to_rep = getattr(self, "_duplicate_alias_to_rep", {})
        if not items or not source_runs:
            return

        preferred_ids = preferred_ids or set()
        payload_ids = {item.get("id") for item in items}
        remove_ids: set[int] = set()
        active_representatives = {
            sub_id: [sub_id, *aliases]
            for sub_id, aliases in duplicate_groups.items()
        }
        for run_ids in source_runs:
            present = [sub_id for sub_id in run_ids if sub_id in payload_ids]
            if not present:
                continue

            preferred = next(
                (
                    representative
                    for representative, members in active_representatives.items()
                    if representative in run_ids
                    and representative in present
                    and representative in preferred_ids
                ),
                None,
            )
            if preferred is None:
                preferred = next(
                    (
                        sub_id for sub_id in present
                        if sub_id in preferred_ids
                        and alias_to_rep.get(sub_id) in run_ids
                    ),
                    None,
                )
            if preferred is None:
                # A user may request just one cue from a duplicate run. It is
                # still an explicit fresh translation target (especially for
                # manual retranslation), even when no scoped group was formed.
                preferred = next(
                    (sub_id for sub_id in present if sub_id in preferred_ids),
                    None,
                )
            if preferred is None and len(present) < 2:
                # A lone duplicate alias in a later force_all payload is still
                # redundant when its source representative already succeeded.
                representative = alias_to_rep.get(present[0])
                if representative is None:
                    representative = run_ids[0]
                if representative is not None and self._has_translation(
                    current_translations, representative
                ):
                    remove_ids.add(present[0])
                continue
            if preferred is None and run_ids[0] in present:
                preferred = run_ids[0]
            if preferred is None:
                available = next(
                    (
                        sub_id for sub_id in run_ids
                        if self._has_translation(current_translations, sub_id)
                    ),
                    None,
                )
                if available is not None:
                    # A real translation already exists for this exact text.
                    # The outer batch will copy it to every in-scope alias.
                    remove_ids.update(present)
                    continue
                # The original representative failed earlier or was outside a
                # sparse selection. Translate one real cue as a fallback.
                preferred = present[0]
            remove_ids.update(sub_id for sub_id in present if sub_id != preferred)

        if remove_ids:
            payload["subtitles_to_translate"] = [
                item for item in items if item.get("id") not in remove_ids
            ]

    def _batch_without_duplicate_aliases(
        self, batch: List[Subtitle], current_translations: Dict[int, str]
    ) -> List[Subtitle]:
        duplicate_groups = getattr(self, "_duplicate_groups", {})
        if not duplicate_groups:
            return batch
        batch_ids = {subtitle.id for subtitle in batch}
        remove_ids: set[int] = set()
        for representative, aliases in duplicate_groups.items():
            present_aliases = [sub_id for sub_id in aliases if sub_id in batch_ids]
            if representative not in batch_ids and not present_aliases:
                continue

            existing = next(
                (
                    sub_id for sub_id in [representative, *aliases]
                    if self._has_translation(current_translations, sub_id)
                ),
                None,
            )
            if existing is not None:
                # The run already has a successful translation. Its rows are
                # materialized below without another model request.
                remove_ids.update(batch_ids.intersection([representative, *aliases]))
            elif representative in batch_ids:
                remove_ids.update(present_aliases)
            elif present_aliases:
                # If the representative was not successful in an earlier
                # batch, one alias can make a real translation attempt.
                remove_ids.update(present_aliases[1:])
        return [subtitle for subtitle in batch if subtitle.id not in remove_ids]

    def _propagate_duplicate_translations(
        self,
        updates: Dict[int, str],
        current_translations: Dict[int, str],
        *,
        attempted_ids: Optional[set[int]] = None,
        current_batch_ids: Optional[set[int]] = None,
    ) -> None:
        """Copy only a real successful result across the qualifying run."""
        attempted_ids = attempted_ids or set()
        current_batch_ids = current_batch_ids or set()
        duplicate_groups = getattr(self, "_duplicate_groups", {})
        for representative, aliases in duplicate_groups.items():
            value = updates.get(representative, "")
            source_id = representative
            if not str(value or "").strip():
                fallback = next(
                    (
                        sub_id for sub_id in aliases
                        if str(updates.get(sub_id, "") or "").strip()
                    ),
                    None,
                )
                if fallback is not None:
                    source_id = fallback
                    value = updates[fallback]
                    # A fallback alias was translated by the model, so it is a
                    # genuine result for every cue in this exact-text run.
                    updates[representative] = value
                elif representative not in attempted_ids:
                    source_id = next(
                        (
                            sub_id for sub_id in [representative, *aliases]
                            if self._has_translation(current_translations, sub_id)
                        ),
                        representative,
                    )
                    value = current_translations.get(source_id, "")
                    if str(value or "").strip() and (
                        source_id != representative
                        or representative in current_batch_ids
                    ):
                        updates[representative] = value
            if not str(value or "").strip():
                continue

            current_translations[representative] = value
            for sub_id in aliases:
                if (
                    sub_id not in current_batch_ids
                    and not self._has_translation(current_translations, sub_id)
                ):
                    continue
                self._duplicate_reused_ids = getattr(
                    self, "_duplicate_reused_ids", set()
                )
                self._duplicate_reused_ids.add(sub_id)
                updates[sub_id] = value
                current_translations[sub_id] = value

    def _compile_knowledge(self, payload: Any, label: str = "") -> PromptKnowledge:
        knowledge = compile_knowledge(
            self.detect_text_for(payload),
            glossary=self.glossary,
            proper_noun_manager=self.proper_noun_manager,
            policy_config=self.policy_config,
        )
        logger.info(
            "[translator:_compile_knowledge] %s准入 %s | 待翻译 %s 条",
            f"{label}: " if label else "",
            knowledge.summary,
            len(payload.get("subtitles_to_translate", [])) if isinstance(payload, dict) else 0,
        )
        return knowledge

    def _post_replace_knowledge(self) -> PromptKnowledge:
        """译后替换只依赖启用规则集合，与当前批次无关，因此整轮只编译一次。

        运行期间 glossary 是 worker 冻结的快照，不会中途变化。
        """
        cached = getattr(self, "_post_knowledge_cache", None)
        if cached is None:
            cached = compile_knowledge(
                "",
                glossary=self.glossary,
                proper_noun_manager=None,
                policy_config=self.policy_config,
            )
            self._post_knowledge_cache = cached
        return cached

    def _translate_sub_batch(
        self,
        all_subtitles: List[Subtitle],
        batch: List[Subtitle],
        current_translations: Dict[int, str],
        batch_idx: int,
        total_batches: int,
    ) -> Optional[Dict[str, Any]]:
        """Translate a single batch and return its translations.

        Returns ``None`` if the batch failed after all retries (including the
        caller's recursive split fallback if any). This helper keeps the main
        ``translate`` loop readable and makes re-batching possible.

        """
        payload = build_payload(
            all_subtitles, batch, self.config.batch.context_size,
            current_translations, self.config.context_revision,
        )
        self._filter_duplicate_payload(
            payload,
            current_translations,
            preferred_ids={subtitle.id for subtitle in batch},
        )
        has_prev_context = len(payload.get("previous_context", [])) > 0

        knowledge = self._compile_knowledge(
            payload, label=f"批次 {batch_idx + 1}/{total_batches}"
        )

        system_prompt = assemble_system_prompt(
            knowledge, self.config, has_prev_context
        )
        user_prompt = build_user_prompt(
            payload, self.config.source_lang, self.config.target_lang,
            self.config.context_revision,
            prompt_knowledge=knowledge,
            low_cost_mode=self.config.low_cost_mode,
        )
        _log_translation_token_estimate(
            system_prompt, user_prompt, payload, self.config.target_lang
        )

        expected_ids = [item["id"] for item in payload["subtitles_to_translate"]]
        if not expected_ids:
            return {"translations": {}}

        logger.info(
            "[translator:translate] 批次 %s/%s: 调用 _call_with_retry | 待翻译 %s 条",
            batch_idx + 1, total_batches, len(expected_ids),
        )
        api_result = self._call_with_retry(
            system_prompt, user_prompt, expected_ids,
            self.config.context_revision
        )

        if api_result is None:
            return None

        batch_result: Dict[int, str] = {}
        for item in api_result["translations"]:
            sub_id = item["id"]
            batch_result[sub_id] = self._post_process(sub_id, item["translated_text"])

        # 句末句号只剥一次：`_post_process` 已经完成处理。函数本身不是幂等的——
        # `完。）。` 第一次变成 `完。）`，第二次会把
        # 收尾符前那个句号也删掉，连删两个。这里绝不能再来一遍。

        return {
            "translations": batch_result,
        }

    def _translate_batch_with_split_fallback(
        self,
        all_subtitles: List[Subtitle],
        batch: List[Subtitle],
        current_translations: Dict[int, str],
        batch_idx: int,
        total_batches: int,
    ) -> Optional[Dict[str, Any]]:
        """Translate a batch, recursively bisecting failures down to one item.

        A failed leaf returns an empty translation mapping so successful sibling
        branches are preserved. ``None`` is reserved for a user-requested stop.
        """
        batch_result = self._translate_sub_batch(
            all_subtitles, batch, current_translations, batch_idx, total_batches
        )
        if batch_result is not None:
            normalized = self._normalize_batch_result(batch_result)
            self._commit_checkpoint(normalized["translations"], batch_idx,
                                    getattr(self, "_checkpoint_batch_ids", {}).get(batch_idx,
                                        [subtitle.id for subtitle in batch]), completed=False)
            return normalized
        if self._stop_flag:
            return (
                self._normalize_batch_result(batch_result)
                if batch_result is not None
                else None
            )
        if len(batch) <= 1:
            return {"translations": {}}

        mid = len(batch) // 2
        first_half = batch[:mid]
        second_half = batch[mid:]
        self._log(
            f"Batch {batch_idx + 1}/{total_batches}: 当前分组重试耗尽，"
            f"继续拆分为 {len(first_half)} + {len(second_half)} 条"
        )
        # 递归拆分不产生新的顶层批次，只改变 phase：总批次数必须保持稳定，
        # 否则分母会在失败时莫名其妙地变大。
        self._emit_progress(PHASE_RETRYING, batch_idx + 1)
        logger.info(
            f"[translator:_translate_batch_with_split_fallback] "
            f"批次 {batch_idx + 1}/{total_batches} 递归拆分："
            f"{len(first_half)} + {len(second_half)} 条"
        )
        self._wait_before_split(f"Batch {batch_idx + 1}/{total_batches}")
        if self._stop_flag:
            return None

        first_result = self._translate_batch_with_split_fallback(
            all_subtitles,
            first_half,
            current_translations,
            batch_idx,
            total_batches,
        )
        if self._stop_flag:
            return first_result
        if first_result and first_result["translations"]:
            # The second half may use this successful half as translated context.
            current_translations.update(first_result["translations"])

        second_result = self._translate_batch_with_split_fallback(
            all_subtitles,
            second_half,
            current_translations,
            batch_idx,
            total_batches,
        )
        if first_result is None or second_result is None:
            return first_result or second_result

        translations = {
            **first_result["translations"],
            **second_result["translations"],
        }
        first_missing_ids = self._missing_batch_ids(first_half, first_result["translations"])
        second_missing_ids = self._missing_batch_ids(second_half, second_result["translations"])
        if first_missing_ids or second_missing_ids:
            failed_parts = []
            if first_missing_ids:
                failed_parts.append("前半")
            if second_missing_ids:
                failed_parts.append("后半")
            self._log(
                f"Batch {batch_idx + 1}/{total_batches}: "
                f"拆分后仍失败（{'、'.join(failed_parts)}失败）"
            )

        return {"translations": translations}

    @staticmethod
    def _missing_batch_ids(
        batch: List[Subtitle], translations: Optional[Dict[int, str]]
    ) -> set[int]:
        """Find requested IDs that are absent from a translation result.

        Forced context revision intentionally includes preceding subtitle IDs in
        the returned mapping. A batch is complete when its own IDs are present,
        not when the result has the same number of entries.
        """
        return {subtitle.id for subtitle in batch}.difference(translations or {})

    @staticmethod
    def _normalize_batch_result(result: Dict) -> Dict[str, Any]:
        """兼容递归拆批测试/扩展仍返回纯 ``id -> text`` 的旧结果形状。"""
        return {"translations": unpack_batch_payload(result)}

    def _emit_batch(self, translations: Dict[int, str]) -> None:
        """把本批译文交给 GUI。"""
        if self.batch_callback:
            self.batch_callback({"translations": translations})

    def progress_snapshot(self) -> TranslationProgress:
        """最近一次发出的进度事件；终态事件由 worker 基于它构造。"""
        return self._last_progress

    def _reset_progress_counters(
        self, target_ids: set[int], total_batches: int
    ) -> None:
        self._progress_target_ids = set(target_ids)
        self._progress_succeeded_ids = set()
        self._progress_failed_ids = set()
        self._progress_total_batches = total_batches

    def _mark_progress_settled(self, ids, succeeded: bool) -> None:
        """按字幕 ID 落定结果。

        用集合而不是累加器：重放存档、递归拆分和重试都可能重复报告同一条
        字幕，集合天然幂等，计数因此只增不减也不会虚高。
        """
        for sub_id in ids:
            if sub_id not in self._progress_target_ids:
                continue
            if succeeded:
                self._progress_failed_ids.discard(sub_id)
                self._progress_succeeded_ids.add(sub_id)
            elif sub_id not in self._progress_succeeded_ids:
                self._progress_failed_ids.add(sub_id)

    def _emit_progress(self, phase: str, batch_index: int = 0) -> TranslationProgress:
        """发出一条结构化进度事件（``run_id``/``path``/``sequence`` 由 worker 补齐）。"""
        succeeded = len(self._progress_succeeded_ids)
        failed = len(self._progress_failed_ids)
        event = TranslationProgress(
            batch_index=batch_index,
            total_batches=self._progress_total_batches,
            target_count=len(self._progress_target_ids),
            settled_count=succeeded + failed,
            succeeded_count=succeeded,
            failed_count=failed,
            duplicate_reused_count=len(
                getattr(self, "_duplicate_reused_ids", set())
            ),
            phase=phase,
        )
        self._last_progress = event
        if self.progress_callback is not None:
            try:
                self.progress_callback(event)
            except Exception:
                # 进度是展示通道；它出问题绝不能中断正在进行的翻译。
                logger.exception("[translator:_emit_progress] 进度回调异常")
        return event

    def translate(
        self,
        subtitles: List[Subtitle],
        selected_ids: Optional[List[int]] = None,
    ) -> Dict[int, str]:
        if self._stop_flag:
            raise TranslationStoppedError("翻译已被用户中止")
        all_translations: Dict[int, str] = dict(self.existing_translations)
        self._resume_committed_ids: set[int] = set()

        # 分母与分子必须用同一套口径：文档里不存在的选中 ID 不会进任何批次，
        # 却曾照样计入 target_count，于是 settled_count < target_count 恒成立，
        # 进度停在小于 100% 的位置、没有失败提示，任务看起来像卡死了。
        # （重新加载文件后沿用旧选择、行被删除、批量队列换了文档都会走到这里。）
        effective_ids: Optional[List[int]] = None
        if selected_ids is not None:
            document_ids = {subtitle.id for subtitle in subtitles}
            unique_ids = list(dict.fromkeys(selected_ids))
            effective_ids = [sid for sid in unique_ids if sid in document_ids]
            missing_ids = [sid for sid in unique_ids if sid not in document_ids]
            if missing_ids:
                logger.warning(
                    "[translator:translate] 选中的 %s 个 ID 不在当前文档中，已忽略 | 前若干: %s",
                    len(missing_ids), missing_ids[:10],
                )
                self._log(
                    f"忽略 {len(missing_ids)} 个不属于当前文档的选中字幕 ID。"
                )

        batches = (
            split_selected_batches(subtitles, effective_ids, self.config.batch)
            if effective_ids is not None
            else split_batches(subtitles, self.config.batch)
        )
        total_batches = len(batches)
        self._checkpoint_batch_ids = {index: [subtitle.id for subtitle in batch]
                                      for index, batch in enumerate(batches)}
        logger.info(
            "[translator:translate] 开始 | 字幕 %s 条 | 选中 %s 条 | 批次 %s | 有进度=%s | 已有译文 %s 条",
            len(subtitles),
            len(effective_ids) if effective_ids is not None else len(subtitles),
            total_batches,
            self.progress is not None,
            len(self.existing_translations),
        )
        self._log(f"Split into {total_batches} batches (mode: {self.config.batch.mode})")
        self._reset_progress_counters(
            set(effective_ids) if effective_ids is not None
            else {subtitle.id for subtitle in subtitles},
            total_batches,
        )

        if self.progress is not None:
            contract = build_progress_contract(
                subtitles,
                self.config,
                glossary=getattr(self, "glossary", None),
                proper_noun_manager=getattr(self, "proper_noun_manager", None),
                detect_texts=self.detect_texts,
                selected_ids=effective_ids,
                api_config=getattr(self, "api_config", None),
            )
            ensure = getattr(self.progress, "ensure_contract", None)
            if callable(ensure) and not ensure(contract):
                self._log("检测到字幕或分批/提示词配置已变化，旧进度已作废，将重新翻译。")
            # Seed from the merged store so later-batch context revisions
            # (force_all) survive a resume instead of being shadowed by an
            # earlier batch's stored text.
            stored = self.progress.get_all_translations()
            self._resume_committed_ids = set(stored)
            if stored:
                all_translations.update(stored)

        self._configure_duplicate_groups(
            subtitles,
            set(effective_ids) if effective_ids is not None
            else {subtitle.id for subtitle in subtitles},
            all_translations,
        )

        # 已完成批次一次性从进度存储初始化，而不是在循环里边跑边快速累加：
        # 后者会让进度条在续译开头猛跳一段，掩盖真实的起点。
        precompleted = [False] * total_batches
        if self.progress is not None:
            for idx, batch in enumerate(batches):
                if self._batch_already_completed(idx, [s.id for s in batch]):
                    precompleted[idx] = True
                    self._mark_progress_settled((s.id for s in batch), succeeded=True)
        self._emit_progress(PHASE_PLANNED)

        if self._stop_flag:
            raise TranslationStoppedError("翻译已被用户中止")

        # 汇总放在 finally 里：用户中止和"连续 N 批失败"都会从循环里 raise 出去，
        # 而那恰恰是最需要知道主/备各承担了多少的时候。
        try:
            return self._run_batches(
                subtitles, batches, all_translations, precompleted, total_batches
            )
        finally:
            if self._duplicate_reused_ids:
                self._log(
                    f"已复用 {len(self._duplicate_reused_ids)} 条连续重复字幕的译文。"
                )
            self._log_api_summary()

    def _run_batches(
        self,
        subtitles: List[Subtitle],
        batches: List[List[Subtitle]],
        all_translations: Dict[int, str],
        precompleted: List[bool],
        total_batches: int,
    ) -> Dict[int, str]:
        consecutive_failures = 0
        MAX_CONSECUTIVE_FAILURES = 3

        for batch_idx, batch in enumerate(batches):
            if self._stop_flag:
                self._log("Translation stopped by user.")
                break

            batch_ids = [s.id for s in batch]
            if precompleted[batch_idx]:
                logger.info(
                    "[translator:translate] 批次 %s/%s SKIP (已完成) | %s 条",
                    batch_idx + 1, total_batches, len(batch),
                )
                self._log(
                    f"Batch {batch_idx + 1}/{total_batches}: skipped (already completed)"
                )
                # 恢复该批次「完整」的存档内容：force_all 下它还包含对上一批
                # 尾部的修订，按批次序号后写覆盖，修订才不会被旧译文盖掉。
                merged = self._stored_batch_translations(batch_idx)
                latest = self.progress.get_all_translations()
                merged = {key: latest.get(key, value) for key, value in merged.items()}
                if merged:
                    all_translations.update(merged)
                    self._propagate_duplicate_translations(
                        merged,
                        all_translations,
                        current_batch_ids=set(batch_ids),
                    )
                    self._emit_batch(merged)
                    logger.info(
                        "[translator:translate] 批次 %s/%s 恢复 %s 条旧译文",
                        batch_idx + 1, total_batches, len(merged),
                    )
                consecutive_failures = 0
                # 计数在 planned 时已包含这一批；这里只推进批次序号。
                self._emit_progress(PHASE_RUNNING, batch_idx + 1)
                continue

            logger.info(
                "[translator:translate] 批次 %s/%s PROCESS | %s 条",
                batch_idx + 1, total_batches, len(batch),
            )
            self._log(
                f"Batch {batch_idx + 1}/{total_batches}: "
                f"{len(batch)} to translate"
            )
            self._emit_progress(PHASE_RUNNING, batch_idx + 1)

            request_batch = self._batch_without_duplicate_aliases(
                batch, all_translations
            )
            saved_context = {}
            if getattr(self, "_resume_committed_ids", None):
                saved_context = {subtitle.id: all_translations[subtitle.id] for subtitle in batch
                                 if subtitle.id in self._resume_committed_ids
                                 and self._has_translation(all_translations, subtitle.id)}
                request_batch = [subtitle for subtitle in request_batch if subtitle.id not in saved_context]
            if request_batch:
                batch_result = self._translate_batch_with_split_fallback(
                    subtitles, request_batch, all_translations, batch_idx, total_batches
                )
            else:
                batch_result = {"translations": {}}

            if batch_result is None:
                if self._stop_flag:
                    self._log("Translation stopped by user during batch processing.")
                    break

                # A recursive split only returns None when it is stopped, but
                # retain this guard for custom implementations of the helper.
                batch_result = {"translations": {}}

            batch_translations = batch_result["translations"]
            batch_translations = {**saved_context, **batch_translations}

            attempted_ids = {subtitle.id for subtitle in request_batch}
            # When a representative fails, make one real API attempt using the
            # first alias in that batch. If it succeeds, its actual result can
            # stand for the identical source text; a failed attempt never does.
            for representative, aliases in self._duplicate_groups.items():
                if (
                    representative not in batch_ids
                    or representative not in attempted_ids
                    or self._has_translation(batch_translations, representative)
                ):
                    continue
                fallback = next((sid for sid in aliases if sid in batch_ids), None)
                if fallback is None:
                    continue
                fallback_subtitle = next(
                    (subtitle for subtitle in batch if subtitle.id == fallback), None
                )
                if fallback_subtitle is None:
                    continue
                fallback_result = self._translate_batch_with_split_fallback(
                    subtitles, [fallback_subtitle], all_translations,
                    batch_idx, total_batches,
                )
                if fallback_result is None:
                    continue
                fallback_translations = fallback_result["translations"]
                batch_translations.update(fallback_translations)
                attempted_ids.add(fallback)

            self._propagate_duplicate_translations(
                batch_translations,
                all_translations,
                attempted_ids=attempted_ids,
                current_batch_ids=set(batch_ids),
            )
            # Context revisions and duplicate fallback can settle earlier or
            # current target IDs in this response. A later real success must
            # clear an earlier failed count for the same ID.
            self._mark_progress_settled(
                (
                    sub_id for sub_id, translated_text in batch_translations.items()
                    if sub_id in self._progress_target_ids
                    and str(translated_text or "").strip()
                ),
                succeeded=True,
            )
            missing_ids = self._missing_batch_ids(batch, batch_translations)
            self._mark_progress_settled(
                (sub_id for sub_id in batch_ids if sub_id not in missing_ids),
                succeeded=True,
            )
            self._mark_progress_settled(missing_ids, succeeded=False)
            self._emit_progress(PHASE_RUNNING, batch_idx + 1)
            if missing_ids:
                self._commit_checkpoint(batch_translations, batch_idx, batch_ids, completed=False)
                if batch_translations:
                    all_translations.update(batch_translations)
                    self._emit_batch(batch_translations)

                consecutive_failures += 1
                fail_msg = (
                    f"Batch {batch_idx + 1}/{total_batches}: FAILED after retries "
                    f"({consecutive_failures}/{MAX_CONSECUTIVE_FAILURES}); "
                    f"missing IDs: {sorted(missing_ids)}"
                )
                self._log(fail_msg)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise APIError(
                        f"连续 {MAX_CONSECUTIVE_FAILURES} 个批次未能成功，"
                        f"停止翻译以避免产生大量空结果。",
                        fatal=True,
                    )
                continue

            consecutive_failures = 0
            all_translations.update(batch_translations)
            self._commit_checkpoint(batch_translations, batch_idx, batch_ids, completed=True)

            if self.progress is not None and getattr(self, "checkpoint_sink", None) is None:
                logger.info(
                    "[translator:translate] save_batch | batch_idx=%s | %s 条",
                    batch_idx, len(batch_translations),
                )
                self.progress.save_batch(batch_idx, batch_translations)

            self._emit_batch(batch_translations)

            context_revision_count = len(batch_translations) - len(batch)
            completed_detail = f"{len(batch)} subtitles"
            if context_revision_count > 0:
                completed_detail += f", {context_revision_count} context revisions"
            self._log(f"Batch {batch_idx + 1}/{total_batches}: completed ({completed_detail})")

        logger.info("[translator:translate] 翻译完成 | 总译文: %s 条", len(all_translations))
        return all_translations

    def _commit_checkpoint(self, delta, batch_index, target_ids, *, completed):
        clean = {key: value for key, value in delta.items()
                 if isinstance(value, str) and value.strip()}
        if not hasattr(self, "committed_translations"):
            self.committed_translations = {}
        self.committed_translations.update(clean)
        sink = getattr(self, "checkpoint_sink", None)
        if sink is not None:
            sink.commit_chunk(self.operation_binding, clean, batch_index=batch_index,
                              target_ids=target_ids, completed=completed)

    def _batch_already_completed(self, batch_idx: int, batch_ids: List[int]) -> bool:
        """Only skip a batch when the store really holds all of its IDs."""
        try:
            return bool(self.progress.is_batch_completed(batch_idx, batch_ids))
        except TypeError:
            # Custom/legacy progress objects without the id-aware signature:
            # fall back, but verify the IDs ourselves rather than trusting the
            # bare index.
            if not self.progress.is_batch_completed(batch_idx):
                return False
            saved = self.progress.get_all_translations()
            return all(sub_id in saved for sub_id in batch_ids)

    def _stored_batch_translations(self, batch_idx: int) -> Dict[int, str]:
        getter = getattr(self.progress, "get_batch_translations", None)
        if callable(getter):
            return getter(batch_idx)
        return dict(self.progress.get_all_translations())

    @staticmethod
    def _strip_unmatched_quotes(text: str) -> str:
        if "\u201d" in text and "\u201c" not in text:
            text = text.replace("\u201d", "")
        if "\u300d" in text and "\u300c" not in text:
            text = text.replace("\u300d", "")
        if "\u2019" in text and "\u2018" not in text:
            text = text.replace("\u2019", "")
        return text

    def _post_process(self, sub_id: int, text: str) -> str:
        text = str(text or "")
        logger.info(
            "[translator:_post_process] sub_id=%s | 原始译文长度: %s", sub_id, len(text)
        )
        text = self._strip_unmatched_quotes(text)
        # 译后替换的规则集合同样由 policy 决定：detect 模式下 prompt 只带命中子集，
        # 但后处理仍遍历全部启用规则——这是既有语义，由特征化测试固定。
        knowledge = self._post_replace_knowledge()
        if knowledge.post_replace_rules:
            before_glossary = text
            text = apply_post_replace(text, knowledge)
            if text != before_glossary:
                logger.info(f"[translator:_post_process] 字段替换生效 | sub_id={sub_id}")
        if self.config.remove_terminal_period:
            text = remove_terminal_period(text)
        logger.info(
            "[translator:_post_process] 完成 | sub_id=%s | 处理后长度: %s", sub_id, len(text)
        )
        return text

    def _backoff_for(self, kind: ErrorKind, attempt: int, retry_after: Optional[float]) -> float:
        """按故障类型选退避档位。

        内容类失败（空响应/结构不合规/校验不过）说明服务端是好的，等 8 秒毫无
        意义；换个温度立刻再试一次更划算。传输类失败才需要真正的指数退避。
        """
        if kind in CONTENT_ERROR_KINDS:
            return compute_backoff(
                attempt,
                base=getattr(self.config, "content_backoff_base", 0.5),
                cap=getattr(self.config, "content_backoff_cap", 2.0),
            )
        # 传输压力直接抬高指数档位：拆分回退产生的每一次子批调用都从
        # ``attempt=1`` 起算，不叠加压力的话，服务端越是限流、我们打得越密。
        return compute_backoff(
            attempt + getattr(self, "_transport_pressure", 0),
            base=getattr(self.config, "retry_backoff_base", 1.0),
            cap=getattr(self.config, "retry_backoff_cap", 30.0),
            retry_after=retry_after,
        )

    def _transport_pressure_cap(self) -> int:
        return max(0, int(getattr(self.config, "transport_pressure_cap", 4)))

    def _note_call_outcome(self, kind: Optional[ErrorKind], succeeded: bool) -> None:
        """把一次 ``_call_with_retry`` 的结果记进跨调用的传输压力档位。

        计数单位刻意是"整次调用"而不是"单次尝试"：同一次调用内部的退避已经
        由 ``attempt`` 负责翻倍，再叠一层会让第一次重试就等到天上去。压力只
        在一个批次把预算全部打光之后才升一档，成功则回落一档——服务端缓过来
        时不该继续背着历史包袱。
        """
        current = getattr(self, "_transport_pressure", 0)
        if succeeded:
            updated = max(0, current - 1)
        elif kind in TRANSPORT_ERROR_KINDS:
            updated = min(self._transport_pressure_cap(), current + 1)
        else:
            # 内容类/配置类失败与服务端负载无关，压力既不升也不降。
            updated = current
        if updated != current:
            logger.info(
                "[translator:_call_with_retry] 传输压力档位 %s -> %s", current, updated
            )
        self._transport_pressure = updated

    def _wait_before_split(self, label: str) -> None:
        """拆分前先还上退避的债。

        一个批次是在传输类故障上耗尽预算的，紧接着拆成两半立刻再发，等于把
        请求量翻倍、间隔清零——正是限流下最不该做的事。等待时长按当前压力档
        位算，与重试用的是同一条曲线。
        """
        pressure = getattr(self, "_transport_pressure", 0)
        if pressure <= 0:
            return
        wait = self._backoff_for(ErrorKind.SERVER_ERROR, 0, None)
        if wait <= 0:
            return
        self._log(f"{label}: 拆分前等待 {wait:.1f}s（传输压力 {pressure} 档）")
        logger.info(
            "[translator:_translate_batch_with_split_fallback] "
            "拆分前等待 %.1fs | 压力档位=%s", wait, pressure,
        )
        self._api_wait_seconds = getattr(self, "_api_wait_seconds", 0.0) + wait
        try:
            _wait_interruptible(wait, lambda: self._stop_flag)
        except TranslationStoppedError:
            # 主循环靠 ``None`` + ``_stop_flag`` 收尾并落盘已完成的批次；从这里
            # 抛出去会跳过那段收尾逻辑，把已经翻好的部分一起丢掉。
            logger.info(
                "[translator:_translate_batch_with_split_fallback] 拆分前等待被用户中止"
            )

    def _wait_before_retry(self, kind: ErrorKind, attempt: int, retry_after: Optional[float]) -> None:
        wait = self._backoff_for(kind, attempt, retry_after)
        if wait <= 0:
            return
        logger.info("[translator:_call_with_retry] 等待 %.1fs 后重试...", wait)
        self._api_wait_seconds = getattr(self, "_api_wait_seconds", 0.0) + wait
        _wait_interruptible(wait, lambda: self._stop_flag)

    def _run_api_leg(
        self,
        label: str,
        client: LLMClient,
        budget: int,
        state: Dict[str, Any],
        system_prompt: str,
        user_prompt: str,
        expected_ids: List[int],
    ) -> _LegOutcome:
        """在一个 API 上把 ``budget`` 次尝试用完，或提前拿到合格结果。

        ``state`` 在同一批次的各条腿之间共享，携带 json_schema 降级标记和内容
        失败计数——这些结论换个 API 依然成立，不该重新学一遍。
        """
        json_schema = state["json_schema"]
        last_error: Optional[BaseException] = None
        last_kind = ErrorKind.UNKNOWN

        for attempt in range(1, budget + 1):
            if self._stop_flag:
                raise TranslationStoppedError("翻译已被用户中止")

            logger.info(
                "[translator:_call_with_retry] %s API 尝试 %s/%s", label, attempt, budget
            )
            try:
                # 只有内容类失败才升温：网络失败时上一次请求根本没到模型，
                # 改温度既解决不了问题，还白白让译文风格漂移。
                retry_temperature = 1.0 if state["content_failures"] > 0 else None
                current_schema = None if state["json_schema_downgraded"] else json_schema
                response_text = client.chat(
                    system_prompt,
                    user_prompt,
                    RequestOptions(
                        max_retries=1,
                        json_schema=current_schema,
                        temperature=retry_temperature,
                        stop_checker=lambda: self._stop_flag,
                        # 每次请求都显式携带当前的 force_json，避免它只停留
                        # 在 TranslateConfig 里而对实际 HTTP 请求无效。
                        force_json=self.config.force_json,
                    ),
                )
                logger.info(
                    "[translator:_call_with_retry] API 返回文本 | 长度: %s",
                    len(response_text),
                )
            except TranslationStoppedError:
                raise
            except Exception as e:
                if isinstance(e, APIError):
                    kind = classify_error(e)
                    retry_after = e.retry_after
                    logger.info(
                        "[translator:_call_with_retry] API 错误 (%s API %s/%s) | kind=%s | %s",
                        label, attempt, budget, kind.value, str(e)[:200],
                    )
                elif isinstance(e, RuntimeError):
                    kind = classify_error(e)
                    retry_after = None
                    logger.info(
                        "[translator:_call_with_retry] 运行时错误 (%s API %s/%s): %s",
                        label, attempt, budget, str(e)[:200],
                    )
                else:
                    kind = ErrorKind.UNKNOWN
                    retry_after = None
                    logger.exception(
                        "[translator:_call_with_retry] 未知错误 (%s API %s/%s): %s",
                        label, attempt, budget, str(e)[:200],
                    )

                last_error, last_kind = e, kind
                self._record_attempt(label, "failure", kind)
                self._log(f"  {label} API 错误 (尝试 {attempt}/{budget}): {e}")

                if kind is ErrorKind.SCHEMA and not state["json_schema_downgraded"]:
                    state["json_schema_downgraded"] = True
                    logger.info(
                        "[translator:_call_with_retry] json_schema 降级标记已设置，"
                        "后续重试将使用 json_object 模式"
                    )
                if kind in CONTENT_ERROR_KINDS:
                    state["content_failures"] += 1

                # 凭据错误或请求体不合法：同一个 API 上重试不会有不同结果。
                # 凭据错误仍可尝试使用独立凭据的备用 API。
                if kind in {ErrorKind.AUTH, ErrorKind.BAD_REQUEST}:
                    logger.info(
                        "[translator:_call_with_retry] %s API kind=%s 不可重试",
                        label, kind.value,
                    )
                    return _LegOutcome(error=e, kind=kind, abort=True)

                # 501/505 这类"服务端永久不支持"的 5xx 不在可重试白名单里：
                # 在同一个 API 上重试纯属浪费，但换一个 API 仍有意义。
                status_code = getattr(e, "status_code", None)
                if (
                    isinstance(status_code, int)
                    and status_code >= 400
                    and status_code not in RETRYABLE_STATUS_CODES
                ):
                    logger.info(
                        "[translator:_call_with_retry] %s API HTTP %s 不可重试，结束本腿",
                        label, status_code,
                    )
                    return _LegOutcome(error=e, kind=kind)

                if attempt < budget:
                    self._wait_before_retry(kind, attempt, retry_after)
                continue

            result = validate(response_text, expected_ids)
            logger.info(
                "[translator:_call_with_retry] 验证结果: success=%s", result.success
            )
            if result.success:
                self._record_attempt(label, "success")
                translations_count = len(result.data.get("translations", []))
                logger.info(
                    "[translator:_call_with_retry] 验证通过 | %s API | translations=%s 条",
                    label, translations_count,
                )
                return _LegOutcome(data=result.data)

            last_error = APIError(
                f"译文校验失败: {result.error}", kind=ErrorKind.VALIDATION
            )
            last_kind = ErrorKind.VALIDATION
            state["content_failures"] += 1
            self._record_attempt(label, "failure", ErrorKind.VALIDATION)
            self._log(f"  {label} API 校验失败 (尝试 {attempt}/{budget}): {result.error}")
            if attempt < budget:
                self._wait_before_retry(ErrorKind.VALIDATION, attempt, None)

        return _LegOutcome(error=last_error, kind=last_kind)

    def _call_with_retry(
        self,
        system_prompt: str,
        user_prompt: str,
        expected_ids: List[int],
        context_revision: str = CTX_REVISION_FORCE_ALL,
    ) -> Optional[dict]:
        """按"主 API 预算 → 备用 API 预算 → 主 API 兜底一次"的顺序完成一批。

        旧实现里主 API 只要失败一次就立刻切备用并把计数器清零，实际效果是主 API
        一次机会、备用三次。现在主 API 先把自己的预算跑完；只有确实拿不下来、
        且失败类型值得换 API 时，备用才接手。
        """
        state: Dict[str, Any] = {
            "json_schema": _get_translate_schema(),
            "json_schema_downgraded": False,
            "content_failures": 0,
        }
        start_on_backup = self._backup_allowed() and self._breaker.should_use_backup()
        # 用户关掉"自动重试"（max_retries=1）时不追加任何兜底腿：他要的是
        # "失败就失败"，而不是被悄悄多发两次请求、其中一次还用了弱模型。
        salvage_enabled = self._primary_attempts() > 1
        logger.info(
            "[translator:_call_with_retry] 开始 | 期望 %s 条 | context_revision=%s | 起始 API=%s",
            len(expected_ids),
            context_revision,
            "备用" if start_on_backup else "主",
        )

        legs: List[Tuple[str, LLMClient, int]] = []
        if start_on_backup:
            legs.append(("备用", self._backup_client, self._backup_attempts()))
            if salvage_enabled:
                # 熔断期内仍给主 API 留一次兜底：它可能刚好在这一批恢复。
                legs.append(("主", self._client, 1))
        else:
            legs.append(("主", self._client, self._primary_attempts()))

        backup_scheduled = start_on_backup
        # 熔断阈值的单位是"一次 _call_with_retry 调用"，所以主 API 的两条腿
        # （预算腿 + 兜底腿）合起来只记一次失败，否则阈值 3 一批半就触发了。
        primary_failure_recorded = False
        primary_contacted = False
        last_kind = ErrorKind.UNKNOWN
        index = 0
        try:
            while index < len(legs):
                label, client, budget = legs[index]
                index += 1
                if label == "主":
                    primary_contacted = True
                outcome = self._run_api_leg(
                    label, client, budget, state,
                    system_prompt, user_prompt, expected_ids,
                )
                if outcome.error is not None:
                    last_kind = outcome.kind
                if outcome.data is not None:
                    self._note_call_outcome(None, succeeded=True)
                    if label == "主":
                        # 主 API 成功即视为已恢复：这同时是 HALF_OPEN 探测的
                        # 成功信号，熔断在此关闭。
                        self._breaker.record_success()
                    return outcome.data

                if outcome.abort and label == "主" and outcome.kind in NON_FAILOVER_KINDS:
                    # 请求体错误换备用也无效，不计入健康统计。
                    self._log(
                        f"  主 API 返回不可重试错误，放弃本批: {outcome.error}"
                    )
                    return None
                if outcome.abort and label == "备用":
                    # 备用的 401/404（key 过期、模型名写错）只说明备用配错了，
                    # 与主 API 无关——绝不能因此丢掉后面那条主 API 兜底腿。
                    self._log(
                        f"  备用 API 配置有误，已跳过: {outcome.error}"
                    )
                    logger.info(
                        "[translator:_call_with_retry] 备用 API 不可用 (kind=%s)，继续后续腿",
                        outcome.kind.value,
                    )
                    # 熔断打开 + 关闭自动重试时，备用是唯一一条腿。它配错了就
                    # 意味着主 API 一次都联系不上——哪怕主 API 此刻是好的。
                    # 只在主 API 确实还没被联系过时补：否则关掉自动重试的用户
                    # 会因为备用配错而平白多吃一次主 API 请求。
                    if not primary_contacted and not any(
                        leg[0] == "主" for leg in legs[index:]
                    ):
                        legs.append(("主", self._client, 1))
                        logger.info(
                            "[translator:_call_with_retry] 备用不可用且无主 API 腿，补一次主 API"
                        )

                # 「这个错误值不值得切备用」与「要不要为它记熔断账」必须是同一个
                # 判据。否则 transport_only 下一串空响应虽然拒绝了单次转移，却仍
                # 会把熔断记满、让后续每一批都从备用弱模型起跑——绕开它自己的契约。
                failover_ok = outcome.error is not None and self._should_switch_to_backup(
                    outcome.error
                )

                if label == "主" and not primary_failure_recorded and failover_ok:
                    primary_failure_recorded = True
                    self._breaker.record_failure()

                if label == "主" and not backup_scheduled and failover_ok:
                    backup_scheduled = True
                    self._log("  主 API 预算已耗尽，切换至备用 API")
                    logger.info(
                        "[translator:_call_with_retry] 主 API 预算耗尽 (kind=%s)，切换至备用 API",
                        outcome.kind.value,
                    )
                    legs.append(("备用", self._backup_client, self._backup_attempts()))
                    if salvage_enabled and outcome.kind is not ErrorKind.AUTH:
                        # 备用也失败时再回主 API 试最后一次：这中间已经过去了
                        # 若干次请求的时间，主 API 完全可能已经缓过来。
                        # 凭据错误不会随时间自行恢复，无需再请求一次。
                        legs.append(("主", self._client, 1))

            logger.info("[translator:_call_with_retry] 所有 API 均失败，返回 None")
            self._note_call_outcome(last_kind, succeeded=False)
            return None
        except TranslationStoppedError:
            logger.info(
                "[translator:_call_with_retry] 捕获到用户中断信号，返回 None"
            )
            return None

    def _retranslate_ids(
        self,
        all_subtitles: List[Subtitle],
        current_translations: Dict[int, str],
        selected_ids: List[int],
    ) -> Optional[Dict[int, str]]:
        """重译公共核心：用完整原文构建 payload 并重译。

        返回仅包含成功获取译文的 id；不做"未命中清空"动作，由调用方决定。
        """
        if self._stop_flag or not selected_ids:
            return None

        selected_subs = [s for s in all_subtitles if s.id in selected_ids]
        if not selected_subs:
            return None

        payload = build_payload(
            all_subtitles, selected_subs,
            self.config.batch.context_size,
            current_translations,
            self.config.context_revision,
        )
        self._filter_duplicate_payload(
            payload,
            current_translations,
            preferred_ids={subtitle.id for subtitle in selected_subs},
        )
        has_prev_context = len(payload.get("previous_context", [])) > 0

        knowledge = self._compile_knowledge(payload, label="重译")

        system_prompt = assemble_system_prompt(
            knowledge, self.config, has_prev_context
        )
        user_prompt = build_user_prompt(
            payload, self.config.source_lang, self.config.target_lang,
            self.config.context_revision,
            prompt_knowledge=knowledge,
            low_cost_mode=self.config.low_cost_mode,
        )
        _log_translation_token_estimate(
            system_prompt, user_prompt, payload, self.config.target_lang
        )

        expected_ids = [item["id"] for item in payload["subtitles_to_translate"]]
        if not expected_ids:
            return {}

        logger.info(f"[translator:_retranslate_ids] 重译 {len(selected_ids)} 条")
        self._log(f"重新翻译 {len(selected_ids)} 条字幕...")

        api_result = self._call_with_retry(
            system_prompt, user_prompt, expected_ids,
            self.config.context_revision,
        )

        if api_result is None:
            return None

        new_translations: Dict[int, str] = {}
        for item in api_result.get("translations", []):
            sub_id = item["id"]
            new_translations[sub_id] = self._post_process(sub_id, item["translated_text"])
        return new_translations

    def retranslate_selected(
        self,
        all_subtitles: List[Subtitle],
        current_translations: Dict[int, str],
        selected_ids: List[int],
    ) -> Optional[Dict[int, str]]:
        """重新翻译指定字幕（使用上下文），返回 {id: translated_text} 或 None。

        用户手动的"重新翻译选中"也走这里。
        """
        selected_id_set = set(selected_ids)
        batches = split_selected_batches(all_subtitles, selected_ids, self.config.batch)
        working_translations = dict(current_translations)
        new_translations: Dict[int, str] = {}
        self._configure_duplicate_groups(
            all_subtitles,
            selected_id_set,
            working_translations,
            retranslate=True,
        )

        def retranslate_with_split_fallback(batch: List[Subtitle]) -> Optional[Dict[int, str]]:
            result = self._retranslate_ids(
                all_subtitles,
                working_translations,
                [subtitle.id for subtitle in batch],
            )
            if result is not None or self._stop_flag:
                return result
            if len(batch) <= 1:
                return {}

            mid = len(batch) // 2
            self._wait_before_split("重新翻译")
            if self._stop_flag:
                return None
            first_result = retranslate_with_split_fallback(batch[:mid])
            if first_result is None or self._stop_flag:
                return None
            working_translations.update(first_result)

            second_result = retranslate_with_split_fallback(batch[mid:])
            if second_result is None:
                return None
            return {**first_result, **second_result}

        for batch_idx, batch in enumerate(batches, start=1):
            request_batch = [
                subtitle for subtitle in batch
                if subtitle.id not in self._duplicate_alias_to_rep
            ]
            result = retranslate_with_split_fallback(request_batch)
            if result is None:
                return None
            self._propagate_duplicate_translations(
                result,
                working_translations,
                attempted_ids={subtitle.id for subtitle in request_batch},
                current_batch_ids={subtitle.id for subtitle in batch},
            )
            missing_ids = self._missing_batch_ids(batch, result)
            if missing_ids:
                self._log(
                    f"重新翻译批次 {batch_idx}/{len(batches)} 失败；"
                    f"缺少 ID: {sorted(missing_ids)}"
                )
                return None
            working_translations.update(result)
            new_translations.update(result)

        # 上文修正可能额外返回紧邻的上文 ID；它们也应更新到界面。选中 ID
        # 必须全部存在，否则上面的批次校验已经作为失败处理。
        if not selected_id_set.issubset(new_translations):
            return None
        return new_translations
