from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Callable, Optional

from core.terms.prompt_policy import (
    GLOSSARY_MODE_PRE_PROMPT_POST,
    PolicyConfig,
    apply_post_replace,
    compile_knowledge,
    migrate_glossary_mode,
)
from core.llm import LLMClient
from core.llm.types import (
    APIConfig,
    APIError,
    BACKUP_TRIGGER_ANY_ERROR,
    ErrorKind,
    RequestOptions,
    TRANSPORT_ERROR_KINDS,
    build_backup_config,
    classify_error,
    has_backup_configuration,
)

logger = logging.getLogger(__name__)


def fallback_translation_stem(source_stem: str) -> str:
    """Keep translated output distinct when no translated filename is available.

    住在这里而不是 GUI 层：「输出名不得等于源名」是与界面无关的约定，无界面调用方
    也要遵守，而 ``gui.worker`` 在导入时就会拉起 PyQt5。
    """
    return f"译文_{source_stem}"


_FILENAME_SYSTEM_PROMPT = """你是一个文件名翻译助手。

【任务】
将用户给出的源语言文件名翻译为目标语言，只返回翻译后的文件名（不含扩展名）。

【要求】
- 只输出翻译后的文件名，禁止输出解释、说明、标点符号或 Markdown 格式。
- 文件名应简洁自然，符合目标语言习惯。
- 禁止保留原文，禁止返回空内容。
- 不要包含文件扩展名。
- 如果下方提供了“字段替换规则”或“专有名词表”，其中的源文本出现在原始文件名时，必须使用对应的指定译法；专有名词映射要求保留原文时，按映射保留。
- 专有名词表中的人名仅作映射参考，并非穷举；你必须自行识别文件名中的所有人名。
- 未出现在字段替换规则或专有名词表中的人名必须保留原文，不得擅自音译、意译或翻译；不要把普通词、动词或节目标题误判为人名。

{GLOSSARY_SECTION}

{PROPER_NOUN_SECTION}"""

_FILENAME_USER_PROMPT = """源语言: {source_lang}
目标语言: {target_lang}
原始文件名（不含扩展名）: {stem}

请只返回翻译后的文件名（不含扩展名）。"""

_TITLE_SYSTEM_PROMPT = """你是一个视频标题翻译助手。
将原标题翻译为目标语言，只返回完整的标题译文，不添加解释或 Markdown。
保留标题的含义、必要标点、数字和符号，不按文件名规则删减或截短。
遵守下方的字段替换规则和专有名词指定译法；未指定译法的人名保留原文。
原标题已是目标语言时可原样返回。

{GLOSSARY_SECTION}

{PROPER_NOUN_SECTION}"""

_TITLE_USER_PROMPT = """源语言: {source_lang}
目标语言: {target_lang}
原标题: {stem}

请只返回完整的标题译文。"""


#: Windows 保留设备名。``CON.srt`` 这类路径打开时会落到设备上而不是文件，
#: 导出因此失败，且报错原因对用户完全不可理解。
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_filename(text: str) -> str:
    """清理文件名中的非法字符并限制长度。

    模型返回的是任意文本，因此除了非法字符还要挡住三件 Windows 特有的事：
    控制字符、结尾的点号/空格（会被系统悄悄截掉，得到与预期不同的文件名），
    以及 ``CON``/``COM1`` 这类保留设备名。
    """
    text = re.sub(r'[\\/:*?"<>|]', "", text)
    # 换行先变空格再统一清控制字符，避免 \n 被吃成空串把两个词粘在一起。
    text = text.replace("\n", " ").replace("\r", " ")
    text = _CONTROL_CHARS_RE.sub("", text)
    text = text.strip()
    if len(text) > 100:
        text = text[:100].strip()
    # 截断可能又留下结尾点号，所以放在长度限制之后。
    text = text.rstrip(". ")
    if text.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    return text


def translation_stem_from_title(title: str) -> str:
    """Return a Windows-safe stem for a submission title, or empty if unusable."""
    return _sanitize_filename(str(title or ""))


def _compile_knowledge(
    glossary,
    proper_noun_manager,
    glossary_mode: str,
    stem: str,
    prompt_force_all: bool = False,
    prompt_similarity: float = 0.50,
    prompt_min_matching_chars: int = 5,
    proper_noun_prompt_force_all: bool = False,
    proper_noun_prompt_similarity: float = 0.50,
    proper_noun_prompt_min_matching_chars: int = 5,
):
    """复用字幕侧的同一套准入策略。

    文件名没有经过字段替换前处理，所以 stem 本身就是相似度检测的基线文本。
    """
    policy_config = PolicyConfig(
        use_glossary=True,
        use_proper_nouns=True,
        glossary_mode=migrate_glossary_mode(glossary_mode),
        prompt_force_all=prompt_force_all,
        prompt_similarity=prompt_similarity,
        prompt_min_matching_chars=prompt_min_matching_chars,
        proper_noun_prompt_force_all=proper_noun_prompt_force_all,
        proper_noun_prompt_similarity=proper_noun_prompt_similarity,
        proper_noun_prompt_min_matching_chars=proper_noun_prompt_min_matching_chars,
    )
    knowledge = compile_knowledge(
        stem,
        glossary=glossary,
        proper_noun_manager=proper_noun_manager,
        policy_config=policy_config,
    )
    return knowledge, policy_config


def translate_filename(
    stem: str,
    source_lang: str,
    target_lang: str,
    api_config: APIConfig,
    glossary=None,
    proper_noun_manager=None,
    glossary_mode: str = GLOSSARY_MODE_PRE_PROMPT_POST,
    prompt_force_all: bool = False,
    prompt_similarity: float = 0.50,
    prompt_min_matching_chars: int = 5,
    max_total_calls: int = 2,
    stop_requested: Optional[Callable[[], bool]] = None,
    client_callback: Optional[Callable[[Optional[LLMClient]], None]] = None,
    title_mode: bool = False,
    proper_noun_prompt_force_all: bool = False,
    proper_noun_prompt_similarity: float = 0.50,
    proper_noun_prompt_min_matching_chars: int = 5,
) -> Optional[str]:
    """Translate a filename stem using the primary API; fall back to backup
    only when the primary returns HTTP 429/503.

    The total number of API calls will not exceed ``max_total_calls``.

    Returns ``None`` when the translation failed. Returning the *source* stem
    instead would be indistinguishable from a successful identity translation,
    and callers that compose ``f"{translated}_{source}"`` would emit
    ``source_source.srt``.
    """
    if not stem or not stem.strip():
        return stem

    if not api_config.is_ready():
        logger.warning("[filename_translator] API 未配置，无法翻译文件名")
        return None

    original_stem = stem

    knowledge, policy_config = _compile_knowledge(
        glossary,
        proper_noun_manager,
        glossary_mode,
        stem,
        prompt_force_all=prompt_force_all,
        prompt_similarity=prompt_similarity,
        prompt_min_matching_chars=prompt_min_matching_chars,
        proper_noun_prompt_force_all=proper_noun_prompt_force_all,
        proper_noun_prompt_similarity=proper_noun_prompt_similarity,
        proper_noun_prompt_min_matching_chars=proper_noun_prompt_min_matching_chars,
    )

    system_prompt = (_TITLE_SYSTEM_PROMPT if title_mode else _FILENAME_SYSTEM_PROMPT).format(
        GLOSSARY_SECTION=knowledge.glossary_section,
        PROPER_NOUN_SECTION=knowledge.proper_noun_section,
    )
    user_prompt = (_TITLE_USER_PROMPT if title_mode else _FILENAME_USER_PROMPT).format(
        source_lang=source_lang,
        target_lang=target_lang,
        stem=stem,
    )

    clients: list[tuple[LLMClient, str]] = [(LLMClient(api_config), "主")]
    if has_backup_configuration(api_config):
        backup_config = build_backup_config(api_config)
        clients.append((LLMClient(backup_config), "备用"))

    calls_made = 0
    last_error: Optional[Exception] = None

    for client, label in clients:
        if stop_requested is not None and stop_requested():
            break
        if calls_made >= max_total_calls:
            break
        calls_made += 1
        try:
            if client_callback is not None:
                client_callback(client)
            logger.info("[filename_translator] %s API 调用 | stem=%s", label, stem)
            response = client.chat(
                system_prompt,
                user_prompt,
                RequestOptions(
                    max_retries=1,
                    force_json=False,
                ),
            )
            replaced = apply_post_replace(response, knowledge)
            if title_mode:
                cleaned = _CONTROL_CHARS_RE.sub("", replaced.replace("\n", " ").replace("\r", " ")).strip()
            else:
                cleaned = _sanitize_filename(replaced)
            if stop_requested is not None and stop_requested():
                return None
            if cleaned:
                logger.info("[filename_translator] %s API 成功 | 长度=%s", label, len(cleaned))
                return cleaned
            logger.warning("[filename_translator] %s API 返回空，继续", label)
            last_error = APIError("模型返回空文件名", fatal=False)
        except APIError as e:
            kind = classify_error(e)
            logger.warning(
                "[filename_translator] %s API 错误 | kind=%s | %s",
                label,
                kind.value,
                str(e)[:200],
            )
            last_error = e
            # 主、备凭据独立；主 API 凭据失效时，any_error 允许备用接手。
            if label == "主" and (
                kind in TRANSPORT_ERROR_KINDS
                or (
                    kind is ErrorKind.AUTH
                    and api_config.backup_trigger == BACKUP_TRIGGER_ANY_ERROR
                )
            ):
                continue
            break
        except Exception as e:
            logger.warning(
                "[filename_translator] %s API 异常: %s",
                label,
                str(e)[:200],
            )
            last_error = e
            break
        finally:
            if client_callback is not None:
                client_callback(None)

    logger.warning(
        "[filename_translator] 文件名翻译失败（最后错误: %s），返回 None 以便调用方保留原文件名",
        str(last_error)[:200] if last_error else "无",
    )
    del original_stem
    return None
