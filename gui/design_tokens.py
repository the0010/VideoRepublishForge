"""Shared colors and page spacing for VideoRepublishForge's Swiss themes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache

from qfluentwidgets import isDarkTheme

from subforge_app.accent_colors import (
    DEFAULT_ACCENT_COLOR,
    normalize_accent_color,
)


# Keep the first section clear of the native title bar on every main page.
PAGE_CONTENT_MARGINS = (24, 16, 24, 16)
PAGE_SECTION_SPACING = 12
PAGE_TITLE_PIXEL_SIZE = 22
DOCUMENT_TITLE_PIXEL_SIZE = 15
PANEL_CONTENT_MARGINS = (14, 12, 14, 12)
TOOLBAR_SPACING = 8
PANEL_RADIUS = 12
COMPACT_CONTENT_WIDTH = 760
AUXILIARY_CONTENT_WIDTH = 960
AUXILIARY_COLUMN_WIDTH = 280
# Explorer-style workspaces (translation, speech, online video, submission):
# resizable left pane, the page-owned status bar's progress line and the log
# drawer above it. See gui/components/workspace_shell.py.
PANE_DEFAULT_WIDTH = 260
PANE_MIN_WIDTH = 220
PANE_MAX_WIDTH = 360
PANE_ROW_RADIUS = 6
PANE_ROW_HEIGHT = 52
STATUS_BAR_PROGRESS_HEIGHT = 3
LOG_DRAWER_MAX_HEIGHT = 160
WORKSPACE_SURFACE_RADIUS = 12
# Left-pane lists whose delegates paint the focus ring on the current row via
# paint_pane_row_background(); the theme draws no outer focus frame for them.
PANE_ROW_LIST_NAMES = frozenset({
    "translationDocumentList",
    "translationTaskList",
    "transcriptionInputList",
    "onlineParseResultList",
    "onlineTaskFilterList",
    "videoSubmissionRecordList",
})
# Card rows on a WorkspaceSurface in dark mode: how far their outline moves
# from the line token toward the text color (see surface_row_line_color()).
SURFACE_ROW_LINE_DARK_MIX = 0.22
# Settings: category navigation on the left, one category's cards on the right.
SETTINGS_NAV_WIDTH = 216
# Level 1 (category header) reads stronger than level 2 (route): larger, heavier,
# full text color, taller row. Level-2 text is indented past the header text.
SETTINGS_NAV_HEADER_HEIGHT = 38
SETTINGS_NAV_ROW_HEIGHT = 32
SETTINGS_NAV_HEADER_FONT_SIZE = 14
SETTINGS_NAV_ROW_FONT_SIZE = 13
SETTINGS_NAV_TEXT_INSET = 14
SETTINGS_NAV_ROW_INDENT = 14
SETTINGS_NAV_GROUP_SPACING = 2
# Selection slide and scroll-into-view, in ms (OutCubic). Expand/collapse uses
# DISCLOSURE_DURATION_MS in gui/animated_visibility.py.
SETTINGS_NAV_SLIDE_MS = 200
SETTINGS_CONTENT_MAX_WIDTH = 920


@dataclass(frozen=True)
class SwissColors:
    background: str
    surface: str
    sidebar: str
    text: str
    muted: str
    line: str
    hover: str
    selected: str
    accent: str
    accent_text: str
    on_accent: str
    soft: str
    danger: str
    danger_soft: str


_LIGHT = SwissColors(
    background="#f3f2ee",
    surface="#fffefa",
    sidebar="#eae9e4",
    text="#202323",
    muted="#646865",
    line="#d4d6cf",
    hover="#e8e8e1",
    selected="#eeeee7",
    accent=DEFAULT_ACCENT_COLOR,
    accent_text=DEFAULT_ACCENT_COLOR,
    on_accent="#ffffff",
    soft="#f6e8e1",
    danger="#cd3e28",
    danger_soft="#f6e8e1",
)

_DARK = SwissColors(
    background="#1b1c1e",
    surface="#242628",
    sidebar="#17191b",
    text="#ecece7",
    muted="#a7adaa",
    line="#414547",
    hover="#303336",
    selected="#33373a",
    accent=DEFAULT_ACCENT_COLOR,
    accent_text=DEFAULT_ACCENT_COLOR,
    on_accent="#17191b",
    soft="#392b27",
    danger="#f16b52",
    danger_soft="#392b27",
)

_current_accent_color = DEFAULT_ACCENT_COLOR


def get_accent_color() -> str:
    """Return the exact saved accent shared by both appearances."""
    return _current_accent_color


def set_accent_color(color: object) -> str:
    """Store the shared accent without triggering Qt refresh work."""
    global _current_accent_color
    _current_accent_color = normalize_accent_color(color)
    return _current_accent_color


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _hex(red: int, green: int, blue: int) -> str:
    return f"#{red:02x}{green:02x}{blue:02x}"


def _linear_channel(value: int) -> float:
    normalized = value / 255
    return normalized / 12.92 if normalized <= 0.04045 else ((normalized + 0.055) / 1.055) ** 2.4


def _luminance(color: str) -> float:
    red, green, blue = _rgb(color)
    return (
        0.2126 * _linear_channel(red)
        + 0.7152 * _linear_channel(green)
        + 0.0722 * _linear_channel(blue)
    )


def _contrast(first: str, second: str) -> float:
    light, dark = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _mix(first: str, second: str, amount: float) -> str:
    left = _rgb(first)
    right = _rgb(second)
    return _hex(
        *(round(a + (b - a) * amount) for a, b in zip(left, right))
    )


def _on_accent(accent: str) -> str:
    if _contrast("#ffffff", accent) >= 4.5:
        return "#ffffff"
    near_black = "#17191b"
    if _contrast(near_black, accent) >= 4.5:
        return near_black
    pure_black = "#000000"
    if _contrast(pure_black, accent) >= 4.5:
        return pure_black
    # One of black or white always reaches 4.5 for an opaque sRGB color. Keep a
    # final defensive choice if rounding ever brings a boundary value below it.
    return pure_black if _contrast(pure_black, accent) >= _contrast("#ffffff", accent) else "#ffffff"


@lru_cache(maxsize=128)
def _accented_colors(dark: bool, accent: str) -> SwissColors:
    base = _DARK if dark else _LIGHT
    soft = _mix(base.surface, accent, 0.12 if dark else 0.09)
    return replace(
        base,
        accent=accent,
        accent_text=accent,
        on_accent=_on_accent(accent),
        soft=soft,
    )


def swiss_colors(
    dark: bool | None = None, *, accent_color: object | None = None
) -> SwissColors:
    """Return theme tokens, optionally computed for a pure color preference."""
    if dark is None:
        try:
            dark = bool(isDarkTheme())
        except Exception:
            dark = False
    base_accent = (
        get_accent_color()
        if accent_color is None
        else normalize_accent_color(accent_color)
    )
    return _accented_colors(bool(dark), base_accent)


def surface_row_line_color(dark: bool) -> str:
    """Outline of a card row (download/upload task) on a ``WorkspaceSurface``.

    The dark ``line`` token nearly disappears against the dark surface, so
    rows there use a line moved slightly toward the text color. Light keeps
    the shared ``line`` token.
    """
    colors = swiss_colors(dark)
    if not dark:
        return colors.line
    return _mix(colors.line, colors.text, SURFACE_ROW_LINE_DARK_MIX)
