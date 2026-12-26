from __future__ import annotations

import logging
import unicodedata

logger = logging.getLogger(__name__)

import re
from typing import List

DEFAULT_TARGET_VISUAL_CHARS = 14
DEFAULT_HARD_MAX_VISUAL_CHARS = 18

EMPTY_PLACEHOLDER = "[翻译为空]"

SPLIT_PUNCTUATION = frozenset(
    " \u3000"
    "，。！？；：、…—·\"'」』"
    ",.!?;:'\"`()[]{}-—…·"
)

_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)

# 只匹配「模型把整批译文当成编号列表输出」这一真实场景，不匹配译文内容里的数字：
#   * 序号最多 3 位（4 位以上是年份、编号、比分之类的内容，不是列表序号）；
#   * 分隔符只认半角 `.` 与 `)`；全角 `：`/`）`/`、` 和裸 `:` 一律不动；
#   * 分隔符后必须紧跟至少一个空白，`1.5`、`3:30`、`1997：` 都不会命中。
# 详见 `docs/bug_reports/repair/batch4_text_pipeline.md`「文本内容口径」。
_LIST_NUMBER_BLANK = " \t　"
_LEADING_NUMBER_RE = re.compile(
    r"^[" + _LIST_NUMBER_BLANK + r"]*"
    r"(?:#[" + _LIST_NUMBER_BLANK + r"]*)?"
    r"\d{1,3}[.)]"
    r"[" + _LIST_NUMBER_BLANK + r"]+"
)


def _char_visual_weight(char: str) -> float:
    cp = ord(char)
    if (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0x3000 <= cp <= 0x303F
        or 0xFF00 <= cp <= 0xFFEF
    ):
        return 1.0
    return 0.5


def _get_visual_length(text: str) -> float:
    total = 0.0
    for ch in text:
        total += _char_visual_weight(ch)
    return total


def _is_ascii_alnum(char: str) -> bool:
    return char.isalnum() and char.isascii()


def _is_single_punctuation_line(text: str) -> bool:
    """Return whether a line is one removable non-period punctuation character.

    「可移除」只在**一次分割产生了多段**时成立：那种孤立标点是断句算法留下的
    碎片。整条译文本身就只有一个标点（破折号表示话被打断/换说话人，是字幕的
    标准写法）时不得删除，见 `format_subtitle_lines`。
    """
    stripped = text.strip()
    if len(stripped) != 1:
        return False
    char = stripped[0]
    return (
        unicodedata.category(char).startswith("P")
        and char not in ".。"
        and "ELLIPSIS" not in unicodedata.name(char, "")
    )


def _normalize_br_tags(text: str) -> str:
    if not text or "<br" not in text.lower():
        return text
    return _BR_TAG_RE.sub("\n", text)


def _strip_leading_number(text: str) -> str:
    """剥掉模型输出的列表序号前缀（`1. ` / `2) ` / `#3. `）。

    这是**内容改写**，结果会被导出，因此判定必须窄：只有 `_LEADING_NUMBER_RE`
    描述的形状才剥离，且剩余文本必须非空、且不以数字开头（`1. 2 号线` 这类
    仍然原样保留）。年份 + 全角冒号（`1997：那年夏天`）、单数字 + 裸冒号
    （`24: 倒计时`）、时间（`3:30 开始`）、小数（`1.5 倍速`）都不属于列表序号。
    """
    m = _LEADING_NUMBER_RE.match(text)
    if not m:
        return text
    suffix = text[m.end():]
    if not suffix.strip():
        return text
    if suffix[0].isdigit():
        return text
    return suffix.lstrip()


def _find_split_index(
    line: str,
    target: int = DEFAULT_TARGET_VISUAL_CHARS,
    hard_max: int = DEFAULT_HARD_MAX_VISUAL_CHARS,
) -> int:
    current_visual_len = 0.0
    start = target - 3
    best_idx = -1
    best_dist = float("inf")
    for i, ch in enumerate(line):
        w = _char_visual_weight(ch)
        if current_visual_len + w > hard_max:
            break
        current_visual_len += w
        if current_visual_len >= start and ch in SPLIT_PUNCTUATION:
            d = abs(current_visual_len - target)
            if d < best_dist:
                best_dist = d
                best_idx = i
    return best_idx


def _split_long_line(
    line: str,
    target: int = DEFAULT_TARGET_VISUAL_CHARS,
    hard_max: int = DEFAULT_HARD_MAX_VISUAL_CHARS,
) -> List[str]:
    """把过长的一行切成多段。

    尾段用**循环**而不是递归处理：递归深度等于段数，模型复读 / 死循环输出
    （几万字的单条译文是现实故障形态）会直接把 GUI 线程打成 ``RecursionError``：
    ``format_translation_for_display`` 就在 GUI 线程上调用它。尾递归改写成循环
    是纯结构变换，分段结果逐字不变。
    """
    target = min(target, hard_max)
    pieces: List[str] = []
    remaining = line

    while True:
        visual_len = _get_visual_length(remaining)
        if visual_len <= target:
            pieces.append(remaining)
            break

        split_idx = _find_split_index(remaining, target, hard_max)

        if split_idx == -1:
            # 没有合适标点：若未超过 hard_max，保持原样；否则在 hard_max 处硬截断
            if visual_len <= hard_max:
                pieces.append(remaining)
                break

            logger.debug(f"[line_splitter:_split_long_line] 未找到标点断句点，使用硬截断 | 视觉长度: {visual_len:.1f} | target: {target} | hard_max: {hard_max} | 前40字符: {remaining[:40]}")
            current_visual_len = 0.0
            split_idx = 0
            for i, ch in enumerate(remaining):
                w = _char_visual_weight(ch)
                if current_visual_len + w > hard_max:
                    split_idx = i - 1
                    break
                current_visual_len += w
                split_idx = i
            if split_idx <= 0:
                split_idx = max(0, len(remaining) - 1)

            if split_idx < len(remaining) - 1:
                if _is_ascii_alnum(remaining[split_idx]) and _is_ascii_alnum(remaining[split_idx + 1]):
                    for backtrack in range(1, 6):
                        idx = split_idx - backtrack
                        if idx <= 0:
                            break
                        if not _is_ascii_alnum(remaining[idx]):
                            split_idx = idx
                            break

            if split_idx >= len(remaining) - 1:
                logger.debug(f"[line_splitter:_split_long_line] 无法分割，返回原始行")
                pieces.append(remaining)
                break

        head = remaining[: split_idx + 1].strip()
        tail = remaining[split_idx + 1 :]
        if tail and tail[0] in (" ", "　"):
            tail = tail[1:]
        tail = tail.strip()
        pieces.append(head)
        if not tail:
            break
        remaining = tail

    if len(pieces) > 1:
        logger.debug(f"[line_splitter:_split_long_line] 分割为 {len(pieces)} 段 | target={target} hard_max={hard_max} | 段1: {pieces[0][:30]}...")
    return pieces


def _is_cjk_or_punct(char: str) -> bool:
    cp = ord(char)
    return (
        0x2000 <= cp <= 0x206F
        or 0x2E80 <= cp <= 0x9FFF
        or 0x3000 <= cp <= 0x303F
        or 0x3400 <= cp <= 0x4DBF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE30 <= cp <= 0xFE4F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x2FA1F
    )


def flatten_to_single_line(text: str) -> str:
    if not text:
        return text
    original = text
    text = _normalize_br_tags(text)
    text = _strip_leading_number(text)
    parts = text.split()
    if not parts:
        return ""
    result = parts[0]
    for part in parts[1:]:
        if _is_cjk_or_punct(result[-1]) and _is_cjk_or_punct(part[0]):
            result += part
        else:
            result += " " + part
    if original != result:
        logger.info(f"[line_splitter:flatten_to_single_line] 文本展平 | 长度: {len(original)} -> {len(result)}")
    return result


def format_subtitle_lines(
    text: str,
    target: int = DEFAULT_TARGET_VISUAL_CHARS,
    hard_max: int = DEFAULT_HARD_MAX_VISUAL_CHARS,
) -> str:
    if not text:
        return text
    text = _normalize_br_tags(text)
    original_line_count = len(text.split("\n"))
    out: List[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        pieces = _split_long_line(line, target, hard_max)
        if len(pieces) > 1:
            # 只丢弃分割产生的孤立标点碎片；全部碎片都是单标点时宁可保留原样，
            # 也不能让整行（继而整条译文）凭空消失变成 [翻译为空]。
            kept = [
                piece for piece in pieces if not _is_single_punctuation_line(piece)
            ]
            if kept:
                pieces = kept
        out.extend(pieces)
    result = "\n".join(out)
    if original_line_count != len(out):
        logger.debug(f"[line_splitter:format_subtitle_lines] 行数变化: {original_line_count} -> {len(out)}")
    return result


def format_translation_for_display(
    text: str,
    preserve_model_linebreaks: bool,
    target_visual_chars: int = DEFAULT_TARGET_VISUAL_CHARS,
    hard_max_visual_chars: int = DEFAULT_HARD_MAX_VISUAL_CHARS,
) -> str:
    """Format a raw API translation for display."""
    text = str(text or "")
    text = _normalize_br_tags(text)

    if not preserve_model_linebreaks:
        text = flatten_to_single_line(text)
        text = format_subtitle_lines(
            text, target_visual_chars, hard_max_visual_chars
        )

    if not text.strip():
        text = EMPTY_PLACEHOLDER

    return text
