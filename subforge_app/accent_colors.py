"""Pure color preferences shared by persistence and the GUI theme layer."""

from __future__ import annotations

import re
from dataclasses import dataclass


DEFAULT_ACCENT_COLOR = "#f16b52"
ACCENT_PALETTE_VERSION = 2


@dataclass(frozen=True)
class AccentPreset:
    name: str
    color: str


# Original light colors, used only to migrate settings predating palette v1.
LEGACY_ACCENT_COLORS = (
    "#cd3e28", "#2563eb", "#0f766e", "#2f7d44", "#7c3aed", "#be3f72",
)

BASIC_ACCENT_COLORS = (
    AccentPreset("朱红", "#f16b52"),
    AccentPreset("蓝色", "#6b9ff8"),
    AccentPreset("青绿", "#54bcae"),
    AccentPreset("森林绿", "#62b880"),
    AccentPreset("紫色", "#b28afa"),
    AccentPreset("玫红", "#ee8baa"),
)

ACCENT_PRESETS = tuple(
    AccentPreset(color.name + ("（默认）" if index == 0 else ""), color.color)
    for index, color in enumerate(BASIC_ACCENT_COLORS)
)

_HEX_3 = re.compile(r"^#[0-9a-fA-F]{3}$")
_HEX_6 = re.compile(r"^#[0-9a-fA-F]{6}$")


def normalize_accent_color(value: object, default: str = DEFAULT_ACCENT_COLOR) -> str:
    """Normalize a strict CSS hex color or return the application default.

    Names, alpha channels, QSS fragments and non-string values are intentionally
    rejected so persisted preferences stay a single, unambiguous color value.
    """
    if not isinstance(value, str):
        return default
    text = value.strip()
    if _HEX_6.fullmatch(text):
        return text.lower()
    if _HEX_3.fullmatch(text):
        return "#" + "".join(character * 2 for character in text[1:]).lower()
    return default
