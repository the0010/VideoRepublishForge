"""Subtitle Edit 的标签剥离与分词，逐条复刻。

规则复刻自 Subtitle Edit（MIT，Copyright (c) 2026 Nikolaj Olsson），
许可证全文见 THIRD_PARTY_LICENSES/subtitleedit-MIT.txt。

参考实现（https://github.com/SubtitleEdit/subtitleedit）：

* ``HtmlUtil.RemoveHtmlTags(input, alsoSsaTags: true)``
  —— `src/libse/Common/HtmlUtil.cs`
* ``Utilities.RemoveSsaTags`` —— `src/libse/Common/Utilities.cs`
* ``SpellCheckWordLists.SplitChars`` / ``Split`` / ``AddWord``
  —— `src/libuilogic/SpellCheck/SpellCheckWordLists.cs`
* ``FindDoubleWordsViewModel.GetDoubleWordMatch``
  —— `src/ui/Features/SpellCheck/FindDoubleWords/FindDoubleWordsViewModel.cs`

**不要在这里加"增强"**：重复词的标点处理是不对称的，重复字幕不折叠空白也不
trim，拼写分词把 `-` 和 `.` 当分隔符——这些看起来像 bug 的行为都是 Subtitle Edit
的既有语义，改掉就对不上参考实现了。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import List, Tuple

# `Environment.NewLine` 在 Subtitle Edit 的目标平台（Windows）上是 "\r\n"，
# 但字幕文本在本项目里已经统一成 "\n"。SSA 的 `\N` 展开成换行即可——
# 后续两个消费者（重复词按 \r\n\t 空格切、重复字幕按整串比较）都不区分具体形式。
_SSA_NEWLINE = "\n"


def remove_ssa_tags(text: str) -> str:
    """``Utilities.RemoveSsaTags``：去掉 ``{\\...}`` / ``{Kara Effector...}``，
    展开 ``\\n`` / ``\\N`` 为换行、``\\h`` 为空格。"""
    if not text:
        return text
    if "{" not in text and "\\" not in text:
        return text

    out: List[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "{":
            closing = text.find("}", index + 1)
            if closing != -1:
                if text[index + 1: index + 2] == "\\" or text[index:closing + 1].startswith(
                    "{Kara Effector"
                ):
                    index = closing + 1
                    continue
        elif char == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt in ("n", "N"):
                out.append(_SSA_NEWLINE)
                index += 2
                continue
            if nxt == "h":
                out.append(" ")
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


_INVALID_ITALIC_RE = re.compile(r"<\s*(/?)\s*([iIbBuU])\s*>")
_SIMPLE_TAGS = frozenset("iIbBuU")


def _fix_invalid_italic_tags(text: str) -> str:
    """``HtmlUtil.FixInvalidItalicTags`` 的相关子集：``< i >`` -> ``<i>``。

    Subtitle Edit 只有在文本里出现 ``"< "`` 时才调用它；这里保持同样的守卫，
    避免对正常文本做多余的正则替换。
    """
    return _INVALID_ITALIC_RE.sub(lambda m: f"<{m.group(1)}{m.group(2)}>", text)


def _try_get_tag_length(text: str, index: int) -> int:
    """``HtmlUtil.TryGetTagLength``：返回该位置的已知标签长度，0 表示不是标签。"""
    rest = len(text) - index
    if rest >= 3 and text[index + 2] == ">" and text[index + 1] in _SIMPLE_TAGS:
        return 3
    if rest >= 4 and text[index + 3] == ">":
        if text[index + 1] == "/" and text[index + 2] in _SIMPLE_TAGS:
            return 4
        if text[index + 2] == "/" and text[index + 1] in _SIMPLE_TAGS:
            return 4
    lowered = text[index: index + 8].lower()
    if lowered.startswith("<font"):
        end = text.find(">", index)
        if end != -1:
            return end - index + 1
    if lowered.startswith("</font>"):
        return 7
    if lowered.startswith("< /font>") or lowered.startswith("</ font>"):
        return 8
    return 0


def _remove_common_html_tags(text: str) -> str:
    """``HtmlUtil.RemoveCommonHtmlTags``。"""
    if not text:
        return text
    out: List[str] = []
    index = 0
    length = len(text)
    while index < length:
        if text[index] == "<":
            tag_length = _try_get_tag_length(text, index)
            if tag_length:
                index += tag_length
                continue
        out.append(text[index])
        index += 1
    return "".join(out)


def remove_html_tags(text: str, also_ssa_tags: bool = True) -> str:
    """``HtmlUtil.RemoveHtmlTags(input, alsoSsaTags)``。

    注意开头的 ``len(input) < 3`` 早退：Subtitle Edit 对 ``"<i"`` 这类过短输入
    原样返回，连 SSA 标签都不剥。这个边界必须保留。
    """
    if text is None or len(text) < 3:
        return text

    result = text
    if also_ssa_tags:
        result = remove_ssa_tags(result)

    if "<" not in result:
        return result

    if "< " in result:
        result = _fix_invalid_italic_tags(result)

    has_b_tag = has_v_tag = has_c_tag = False
    index = result.find("<")
    while 0 <= index < len(result) - 1:
        nxt = result[index + 1]
        if nxt == "/" and index + 2 < len(result):
            nxt = result[index + 2]
        if nxt == "b":
            has_b_tag = True
        elif nxt == "v":
            has_v_tag = True
        elif nxt == "c":
            has_c_tag = True
        index = result.find("<", index + 1)

    if has_b_tag:
        result = result.replace("<box>", "").replace("</box>", "")

    if has_v_tag:
        while True:
            start = result.find("<v ")
            if start < 0:
                start = result.find("<v.")
            if start < 0:
                break
            end = result.find(">", start)
            if end < 0:
                break
            result = result[:start] + result[end + 1:]
        result = result.replace("</v>", "")

    if has_c_tag:
        while True:
            start = result.find("<c.")
            if start < 0:
                break
            end = result.find(">", start)
            if end < 0:
                break
            result = result[:start] + result[end + 1:]
        result = result.replace("</c>", "")

    return _remove_common_html_tags(result)


# ---------------------------------------------------------------------------
# Find double lines
# ---------------------------------------------------------------------------
def duplicate_line_key(text: str) -> str:
    """Find double lines 的比较值：只剥标签，不折叠空白，不 trim。

    ``string.Equals(a, b, OrdinalIgnoreCase)`` 对应 Python 的 casefold 比较。
    """
    return remove_html_tags(text or "", True).casefold()


def is_null_or_whitespace(text: str) -> bool:
    """``string.IsNullOrWhiteSpace``。"""
    return text is None or text.strip() == ""


# ---------------------------------------------------------------------------
# Find double words
# ---------------------------------------------------------------------------
_DOUBLE_WORD_SEPARATORS = (" ", "\t", "\r", "\n")
_DOUBLE_WORD_TRIM_END = ".,!?"


def _split_on(text: str, separators: Tuple[str, ...]) -> List[str]:
    """``string.Split(separators, StringSplitOptions.RemoveEmptyEntries)``。"""
    pattern = "[" + "".join(re.escape(char) for char in separators) + "]"
    return [piece for piece in re.split(pattern, text) if piece]


def _is_all_letters(word: str) -> bool:
    """``FindDoubleWordsViewModel.IsAllLetters``（``char.IsLetter`` 逐字符）。"""
    if not word:
        return True
    return all(unicodedata.category(char)[0] == "L" for char in word)


def find_double_words(text: str) -> Tuple[str, ...]:
    """``FindDoubleWordsViewModel.GetDoubleWordMatch``，逐条复刻。

    刻意保留的两个不对称点：

    * ``prev`` 用的是**未 trim** 的原词，``trimmed_word`` 才去掉结尾
      ``. , ! ?``——所以 ``"word word."`` 命中，``"word. word"`` 不命中；
    * 只比较相邻单词，不检测重复的多词短语，``John Smith John Smith``
      因此不会被报告。
    """
    if is_null_or_whitespace(text):
        return ()

    stripped = remove_html_tags(text, True)
    words = _split_on(stripped, _DOUBLE_WORD_SEPARATORS)

    hits: List[str] = []
    prev: str | None = None
    for word in words:
        if is_null_or_whitespace(word):
            prev = word
            continue
        if prev is not None and not _is_all_letters(prev):
            prev = word
            continue
        trimmed_word = word.rstrip(_DOUBLE_WORD_TRIM_END)
        if prev is not None and prev.casefold() == trimmed_word.casefold():
            hits.append(trimmed_word)
        prev = word
    return tuple(hits)


# ---------------------------------------------------------------------------
# Spell check split
# ---------------------------------------------------------------------------
#: ``SpellCheckWordLists.SplitChars``，逐字符照抄。
SPLIT_CHARS = frozenset(
    " -.,?!:;\\\"“”()[]{}|<>/+\r\n"
    "¿¡…—–♪♫„«»‹›؛،؟"
    "\u00A0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200A\u200B\u200E\u200F\u2028\u2029\u202A\u202B\u202C\u202D\u202E\u202F"
    "\u3000\uFEFF"
)

#: ``SpellCheckWordLists.ApostropheChars``：只由这些字符构成的 token 是标点，不是词。
APOSTROPHE_CHARS = "'‘’"

#: ``SpellCheckWordLists.PeriodAndDash``：多词/连字名称的组成分隔符。
PERIOD_AND_DASH = ".-"


def _is_control(char: str) -> bool:
    """``char.IsControl``。"""
    return unicodedata.category(char) == "Cc"


@dataclass(frozen=True)
class SpellCheckWord:
    """``SpellCheckWord``：``Index`` 是在**原始行文本**中的偏移。"""

    text: str
    index: int

    @property
    def length(self) -> int:
        return len(self.text)


def split_spell_check_words(text: str) -> List[SpellCheckWord]:
    """``SpellCheckWordLists.Split``。

    撇号刻意**不是**分隔符（``don't``、``'n`` 要保持完整），因此纯撇号 token
    要在 ``AddWord`` 里丢掉，否则它会被当成未知词报出来。
    """
    words: List[SpellCheckWord] = []
    buffer: List[str] = []
    for index, char in enumerate(text or ""):
        if char in SPLIT_CHARS or _is_control(char):
            if buffer:
                _add_word(words, "".join(buffer), index - len(buffer))
            buffer.clear()
        else:
            buffer.append(char)
    if buffer:
        _add_word(words, "".join(buffer), len(text) - len(buffer))
    return words


def _add_word(words: List[SpellCheckWord], text: str, index: int) -> None:
    """``SpellCheckWordLists.AddWord``。"""
    if len(text.strip(APOSTROPHE_CHARS)) == 0:
        return
    words.append(SpellCheckWord(text=text, index=index))


def is_part_of_html_or_assa_tag(word: SpellCheckWord, text: str) -> bool:
    """``SpellChecker.IsPartOfHtmlOrAssaTag``：token 落在未闭合的 ``<``/``{`` 之后。"""
    if "<" not in text and "{" not in text:
        return False
    index = word.index
    while index >= 0:
        char = text[index]
        if char == "<":
            return text.find(">", index) > index
        if char == "{":
            return text.find("}", index) > index
        if char in (">", "}"):
            return False
        index -= 1
    return False


def fix_extra_spaces(text: str) -> str:
    """``StringExtensions.FixExtraSpaces``：保留行首空格串，其余空格串折叠成一个；
    紧邻换行的空格串直接删除。"""
    if not text:
        return text
    length = len(text)
    first = 0
    while first < length and text[first] == " ":
        first += 1

    out: List[str] = [text[:first]]
    index = first
    while index < length:
        char = text[index]
        if char != " ":
            out.append(char)
            index += 1
            continue
        run_start = index
        while index + 1 < length and text[index + 1] == " ":
            index += 1
        run_end = index
        before = text[run_start - 1] if run_start > 0 else ""
        after = text[run_end + 1] if run_end + 1 < length else ""
        if before in ("\r", "\n") or after in ("\r", "\n"):
            pass  # 紧邻换行：整段删除
        else:
            out.append(" ")
        index = run_end + 1
    return "".join(out)
