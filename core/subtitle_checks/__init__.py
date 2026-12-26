"""本地字幕检查：重复字幕、重复词与拼写检查。

行为严格参照 Subtitle Edit 上游实现的
*Find double lines*、*Find double words* 与 *Spell check*。

分层约定：

* :mod:`~.models` —— 纯数据契约，不碰 Qt、LLM 与文件系统；
* :mod:`~.subtitle_edit_tokenizer` —— 标签剥离与分词，逐条复刻 Subtitle Edit；
* :mod:`~.dictionaries` —— 发现 legacy 与受管活动 Hunspell；
* :mod:`~.word_lists` —— 合并英语词层与准入判定；
* :mod:`~.checker` —— 三类检查的唯一实现。

GUI worker 只负责线程与信号，不得复制检查规则。
"""

from .checker import SubtitleChecker
from .dictionaries import (
    DEFAULT_DICTIONARY_ID,
    DEFAULT_DICTIONARY_IDS,
    discover_hunspell,
    discover_english_hunspell,
)
from .models import (
    CancellationToken,
    CheckConfig,
    Diagnostic,
    DiagnosticLevel,
    DoubleWordResult,
    DuplicateCueResult,
    SpellingResult,
    SubtitleCheckReport,
    SubtitleCue,
    SubtitleSnapshot,
    digest_text,
    entry_key,
    normalize_text,
)
from .word_lists import EMPTY_WORD_LISTS, EnglishWordLists, build_word_lists

__all__ = [
    "CancellationToken",
    "CheckConfig",
    "DEFAULT_DICTIONARY_ID",
    "DEFAULT_DICTIONARY_IDS",
    "Diagnostic",
    "DiagnosticLevel",
    "DoubleWordResult",
    "DuplicateCueResult",
    "EMPTY_WORD_LISTS",
    "EnglishWordLists",
    "SpellingResult",
    "SubtitleCheckReport",
    "SubtitleChecker",
    "SubtitleCue",
    "SubtitleSnapshot",
    "build_word_lists",
    "discover_english_hunspell",
    "discover_hunspell",
    "digest_text",
    "entry_key",
    "normalize_text",
]
