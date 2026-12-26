"""Render ANSI SGR log output in Qt text editors."""

from __future__ import annotations

import re
from collections.abc import Iterable

from PyQt5.QtGui import QColor, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import QPlainTextEdit, QTextEdit
from subforge_app.performance_trace import traced

#: Both editors are driven through the same cursor API here.  The log panels
#: use ``QPlainTextEdit`` because it is the only one whose layout survives a
#: capped, continuously appended document (see the widget construction sites);
#: ``QTextEdit`` stays accepted so any other caller keeps working.
LogEditor = QTextEdit | QPlainTextEdit


# ``+``/``-`` are not legal parameter bytes, but whisper-cli output containing
# them (``\x1b[38;2;-1;0;0m``) used to fail the match entirely and print a raw
# ESC into the log.  Consume them here and let ``_sgr_values`` reject the
# sequence, which drops it the way a terminal would.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[([0-?+-]*)([ -/]*)([@-~])")
_ANSI_COLORS = (
    "#000000", "#cd3131", "#0dbc79", "#e5e510",
    "#2472c8", "#bc3fbc", "#11a8cd", "#e5e5e5",
)
_BRIGHT_ANSI_COLORS = (
    "#666666", "#f14c4c", "#23d18b", "#f5f543",
    "#3b8eea", "#d66ad6", "#29b8db", "#ffffff",
)
_XTERM_LEVELS = (0, 95, 135, 175, 215, 255)


def _xterm_color(index: int) -> QColor:
    """Convert an xterm 256-color palette index to a Qt color."""
    if 0 <= index < 8:
        return QColor(_ANSI_COLORS[index])
    if 8 <= index < 16:
        return QColor(_BRIGHT_ANSI_COLORS[index - 8])
    if 16 <= index < 232:
        value = index - 16
        red, value = divmod(value, 36)
        green, blue = divmod(value, 6)
        return QColor(_XTERM_LEVELS[red], _XTERM_LEVELS[green], _XTERM_LEVELS[blue])
    if 232 <= index < 256:
        level = 8 + (index - 232) * 10
        return QColor(level, level, level)
    return QColor()


def _sgr_values(params: str) -> list[int]:
    """Parse SGR parameters, yielding nothing for sequences we do not model.

    The escape regex accepts the whole private/colon parameter range, so
    colon-form (T.416) colors and private sequences reach here and used to
    raise ``ValueError`` out of ``int()``.  That escaped through a Qt slot,
    which PyQt5 turns into qFatal + abort, and since one render now walks a
    whole buffer, a single bad line would take the entire log with it.
    """
    if not params:
        return [0]
    values: list[int] = []
    for value in params.split(";"):
        if not value:
            values.append(0)
            continue
        try:
            parsed = int(value)
        except ValueError:
            return []
        # Guaranteeing ints is not enough: an out-of-range one reaches
        # ``QColor(*rgb)`` and raises OverflowError from the same slot.
        if not 0 <= parsed <= 65535:
            return []
        values.append(parsed)
    return values


def _apply_sgr(params: str, char_format: QTextCharFormat) -> QTextCharFormat:
    """Apply a single SGR sequence, returning its current text format."""
    values = _sgr_values(params)
    index = 0
    while index < len(values):
        value = values[index]
        if value == 0:
            char_format = QTextCharFormat()
        elif 30 <= value <= 37:
            char_format.setForeground(QColor(_ANSI_COLORS[value - 30]))
        elif 90 <= value <= 97:
            char_format.setForeground(QColor(_BRIGHT_ANSI_COLORS[value - 90]))
        elif value == 39:
            char_format.clearForeground()
        elif 40 <= value <= 47:
            char_format.setBackground(QColor(_ANSI_COLORS[value - 40]))
        elif 100 <= value <= 107:
            char_format.setBackground(QColor(_BRIGHT_ANSI_COLORS[value - 100]))
        elif value == 49:
            char_format.clearBackground()
        elif value in (38, 48) and index + 1 < len(values):
            # 48 is the background form of the extended-color sequence; it used
            # to fall through to the 38 branch and repaint the foreground.
            mode = values[index + 1]
            color = None
            if mode == 5 and index + 2 < len(values):
                color = _xterm_color(values[index + 2])
                index += 2
            elif mode == 2 and index + 4 < len(values):
                color = QColor(*values[index + 2:index + 5])
                index += 4
            if color is not None and color.isValid():
                if value == 38:
                    char_format.setForeground(color)
                else:
                    char_format.setBackground(color)
        index += 1
    return char_format


_TAIL_VALUE_ATTR = "_ansi_log_tail_value"


def _is_following_tail(editor: LogEditor, scroll_bar) -> bool:
    """Whether the view should keep following new lines.

    An append leaves ``value()`` a few pixels short of ``maximum()`` (the
    document's bottom margin), so an exact comparison reads "user scrolled
    away" on every call after the first.  One line of slack is the natural
    tolerance: scrolled up by less than a line still means following.

    Distance alone is not enough, though.  Resizing the viewport re-wraps long
    lines and grows ``maximum`` without moving ``value``, which looks exactly
    like a user who scrolled up -- and the view would then never follow again.
    So also treat "parked exactly where the last append left it" as following:
    that position can only survive if the user has not touched the scrollbar.
    """
    slack = max(scroll_bar.singleStep(), 4)
    if scroll_bar.maximum() - scroll_bar.value() <= slack:
        return True
    return scroll_bar.value() == getattr(editor, _TAIL_VALUE_ATTR, None)


@traced("logs.append_batch")
def append_ansi_lines(editor: LogEditor, lines: Iterable[str]) -> None:
    """Append log lines in one edit block, rendering ANSI SGR colors."""
    scroll_bar = editor.verticalScrollBar()
    was_following = _is_following_tail(editor, scroll_bar)
    cursor = QTextCursor(editor.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.beginEditBlock()
    try:
        for text in lines:
            if not editor.document().isEmpty():
                cursor.insertBlock()

            char_format = QTextCharFormat()
            offset = 0
            for match in _ANSI_ESCAPE_RE.finditer(text):
                if match.start() > offset:
                    cursor.insertText(text[offset:match.start()], char_format)
                if match.group(3) == "m":
                    char_format = _apply_sgr(match.group(1), char_format)
                offset = match.end()
            if offset < len(text):
                cursor.insertText(text[offset:], char_format)
    finally:
        cursor.endEditBlock()

    # Deliberately not ``setTextCursor``: it moves the widget's own cursor,
    # which collapses whatever the user had selected and drags the view back
    # to the tail even when they had scrolled up to read an earlier error.
    # Following the tail is a scrollbar concern, so do it on the scrollbar.
    if was_following:
        scroll_bar.setValue(scroll_bar.maximum())
        setattr(editor, _TAIL_VALUE_ATTR, scroll_bar.value())


def append_ansi_log(editor: LogEditor, text: str) -> None:
    """Append one ANSI-colored log line."""
    append_ansi_lines(editor, (text,))
