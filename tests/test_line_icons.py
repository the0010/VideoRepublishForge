"""Outline glyphs stay visible in both themes and honor semantic recoloring."""

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QImage, QPainter
from qfluentwidgets import Theme

from gui.design_tokens import swiss_colors
from gui.line_icons import LineIcon


@pytest.mark.parametrize("icon", list(LineIcon))
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_outline_glyph_pixels_follow_explicit_theme(qapp, icon, theme):
    image = icon.icon(theme).pixmap(48, 48).toImage()
    target = QColor(swiss_colors(theme == Theme.DARK).text)
    pixels = [image.pixelColor(x, y) for y in range(48) for x in range(48)]
    assert any(pixel.alpha() == 0 for pixel in pixels)
    assert sum(pixel.alpha() > 200 and pixel.rgb() == target.rgb() for pixel in pixels) > 20


def test_outline_glyph_honors_navigation_color(qapp):
    image = QImage(48, 48, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    LineIcon.FILM.render(painter, image.rect(), fill="#2563eb")
    painter.end()
    assert any(image.pixelColor(x, y) == QColor("#2563eb")
               for y in range(48) for x in range(48))
