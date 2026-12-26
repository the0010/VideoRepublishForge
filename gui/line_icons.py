"""Small, original outline glyphs sharing Fluent's theme-aware icon interface.

All artwork is authored here as text: no downloaded assets or icon fonts.
"""

from __future__ import annotations

from enum import Enum

from PyQt5.QtCore import QByteArray, QRectF
from PyQt5.QtGui import QColor, QIcon
from PyQt5.QtSvg import QSvgRenderer
from qfluentwidgets import FluentIconBase, Theme, isDarkTheme
from qfluentwidgets.common.icon import SvgIconEngine

from gui.design_tokens import swiss_colors


class LineIcon(FluentIconBase, Enum):
    DOWNLOAD = '<path d="M12 4v11m-4-4 4 4 4-4M5 16v3a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-3"/>'
    FILM = '<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M8 5v14M16 5v14M3.5 10h4.5m8 0h4.5M3.5 14h4.5m8 0h4.5"/>'
    CODE = '<path d="m8 7-5 5 5 5m8-10 5 5-5 5M14 4l-4 16"/>'
    LINK = '<path d="m9 8 2-2a4.2 4.2 0 0 1 6 6l-2 2m-6-4-2 2a4.2 4.2 0 0 0 6 6l2-2m-7-1 8-8"/>'
    MICROPHONE = '<rect x="9" y="3" width="6" height="12" rx="3"/><path d="M6 10v2a6 6 0 0 0 12 0v-2m-6 8v3m-3 0h6"/>'
    CHIP = '<rect x="6" y="6" width="12" height="12" rx="3"/><rect x="10" y="10" width="4" height="4" rx=".5"/><path d="M9 3v3m6-3v3M9 18v3m6-3v3M3 9h3m-3 6h3m12-6h3m-3 6h3"/>'
    WAVE = '<path d="M3 10v4m4-7v10m5-14v18m5-14v10m4-7v4"/>'
    BOOK = '<path d="M12 6C9 4 6 4 3 5v14c3-1 6-1 9 1 3-2 6-2 9-1V5c-3-1-6-1-9 1Zm0 0v14"/>'
    PACKAGE = '<path d="m12 3-9 5 9 5 9-5-9-5ZM3 8v9l9 5 9-5V8m-9 5v9M7.5 5.5l9 5"/>'
    FOLDER = '<path d="M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v2M3 7h5l2 3h11l-2 9H4L3 7Z"/>'
    INFO = '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v6m0-10v.2"/>'
    RELOAD = '<path d="M19 9a7.5 7.5 0 1 0 .2 6M19 4v5h-5"/>'
    CLOSE = '<path d="m6 6 12 12M6 18 18 6"/>'
    EDIT = '<path d="m6 14-2 6 6-2L20 8l-4-4L6 14Zm8-8 4 4M6 14l4 4"/>'
    SEND = '<path d="m3 4 18 8-18 8 3-8-3-8Zm3 8h15"/>'
    SETTINGS = '<path d="M4 6h16M4 12h16M4 18h16"/><rect x="7" y="3.5" width="4" height="5" rx="1.5"/><rect x="14" y="9.5" width="4" height="5" rx="1.5"/><rect x="7" y="15.5" width="4" height="5" rx="1.5"/>'

    def path(self, theme=Theme.AUTO) -> str:
        # These glyphs are rendered from memory through icon()/render().
        return ""

    def _svg(self, theme=Theme.AUTO, color=None) -> str:
        dark = isDarkTheme() if theme == Theme.AUTO else theme == Theme.DARK
        stroke = QColor(swiss_colors(dark).text if color is None else color)
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
                f'fill="none" stroke="{stroke.name()}" stroke-opacity="{stroke.alphaF()}" '
                f'stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
                f'{self.value}</svg>')

    def icon(self, theme=Theme.AUTO, color=None) -> QIcon:
        return QIcon(SvgIconEngine(self._svg(theme, color)))

    def render(self, painter, rect, theme=Theme.AUTO, indexes=None, **attributes):
        svg = self._svg(theme, attributes.get("stroke", attributes.get("fill")))
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        renderer.render(painter, QRectF(rect))
