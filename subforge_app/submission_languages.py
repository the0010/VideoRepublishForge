"""Subtitle language codes accepted by bilibili, without any widget.

Shared by the Qt subtitle list and the WinUI submission domain. bilibili takes bare
ISO 639-1 codes (``zh`` is Simplified Chinese; ``zh-CN`` is rejected).
"""

from __future__ import annotations

#: Display names for the codes the server verifiably accepts (order = combo order).
LANGUAGE_CHOICES: tuple[tuple[str, str], ...] = (
    ("zh", "中文（简体）"),
    ("en", "英语"),
    ("zh-Hant", "中文（繁体）"),
    ("ja", "日语"),
    ("ko", "韩语"),
)

#: Settings-page language name (casefolded) -> language code. Only the five verified codes;
#: other target languages have no trustworthy code and stay empty.
SETTINGS_LANGUAGE_CODES: dict[str, str] = {
    "english": "en",
    "simplified chinese": "zh",
    "traditional chinese": "zh-Hant",
    "japanese": "ja",
    "korean": "ko",
}


def subtitle_language_for(setting_name: str) -> str:
    """The bilibili code for a settings-page language name, or ``""``."""
    return SETTINGS_LANGUAGE_CODES.get((setting_name or "").strip().casefold(), "")
