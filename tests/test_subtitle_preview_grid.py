"""Preview row separators share the header's full section geometry."""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import QAbstractItemView, QApplication
from qfluentwidgets import Theme, qconfig

from core.subtitles import PostProcessSettings, SubtitleDocument
from gui import subtitle_table as table_module
from gui.design_tokens import swiss_colors
from gui.fluent_theme import apply_fluent_theme, set_fluent_theme
from gui.subtitle_table import SubtitlePreviewTable, SubtitleTableModel
from subforge_app.srt_parser import Subtitle


pytestmark = pytest.mark.serial


def _pixel(image, point):
    ratio = image.devicePixelRatio()
    return image.pixelColor(int((point.x() + .5) * ratio), int((point.y() + .5) * ratio))


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK], ids=["light", "dark"])
@pytest.mark.parametrize("family,font_size,visible_lines,bold", [
    ("Segoe UI", 9, 2, False),
    ("Microsoft YaHei", 13, 3, True),
    ("Arial", 24, 5, False),
], ids=["compact-small", "standard-bold", "roomy-large"])
def test_preview_row_lines_join_header_across_columns_and_scroll(
    qapp, qtbot, monkeypatch, theme, family, font_size, visible_lines, bold,
):
    def item_font(size, weight=QFont.Normal):
        font = QFont(family)
        font.setPixelSize(size)
        font.setWeight(weight)
        return font

    monkeypatch.setattr(table_module, "getFont", item_font)
    monkeypatch.setattr(table_module, "font_bold_enabled", lambda: bold)
    previous_theme = qconfig.themeMode.value
    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    model = SubtitleTableModel(table)
    table.setModel(model)
    document = SubtitleDocument(subtitles=[
        Subtitle(row + 1, "00:00:01,000", "00:00:02,500", "source 原文")
        for row in range(40)
    ])
    model.set_document(document, PostProcessSettings())
    table.set_appearance(visible_lines, font_size)
    table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    table.resize(860, 360)
    header = table.verticalHeader()
    header.setFont(item_font(font_size))
    try:
        apply_fluent_theme(qapp, theme)
        table.show()
        QApplication.processEvents()
        line = QColor(swiss_colors(theme == Theme.DARK).line)
        row_height = table.subtitle_delegate.rowHeight
        for offset in (0, row_height + 7):
            table.verticalScrollBar().setValue(offset)
            row = table.rowAt(0)
            for state in ("normal", "selected", "hovered"):
                table.clearSelection()
                table.subtitle_delegate.setHoverRow(-1)
                if state == "selected":
                    table.selectRow(row)
                elif state == "hovered":
                    table.subtitle_delegate.setHoverRow(row)
                table.viewport().update()
                QApplication.processEvents()
                image = table.grab().toImage()
                header_bottom = header.sectionViewportPosition(row) + header.sectionSize(row) - 1
                boundary = header.viewport().mapTo(table, QPoint(0, header_bottom)).y()
                left = header.viewport().mapTo(table, QPoint(1, 0)).x()
                right = table.viewport().mapTo(table, QPoint(table.viewport().width() - 2, 0)).x()
                # Fluent's floating scrollbar can cover the last body pixels;
                # check the content through the last unobscured column edge.
                overlay = table.scrollDelagate.vScrollBar
                if overlay.isVisible():
                    right = min(right, overlay.mapTo(table, QPoint(0, 0)).x() - 1)
                assert 0 <= header_bottom < header.viewport().height()
                # Every pixel through the row-number header and all four body
                # columns belongs to the same crisp horizontal separator.
                for x in range(left, right + 1):
                    assert _pixel(image, QPoint(x, boundary)) == line, (
                        family, font_size, visible_lines, state, offset, x, boundary,
                    )
                for column in range(model.columnCount()):
                    rect = table.visualRect(model.index(row, column))
                    bottom = table.viewport().mapTo(table, rect.bottomLeft()).y()
                    assert bottom == boundary
                    # No second separator may remain at the old inset bottom.
                    inset = table.viewport().mapTo(
                        table, QPoint(rect.center().x(), rect.bottom() - table.subtitle_delegate.margin)
                    )
                    assert _pixel(image, inset) != line
                    assert table.rowHeight(row) == row_height
    finally:
        table.close()
        set_fluent_theme(previous_theme)


def test_showing_unchanged_preview_reuses_its_resolved_stylesheet(qapp, qtbot, monkeypatch):
    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    table.resize(640, 300)
    table.show()
    QApplication.processEvents()
    table.refresh_background_surface()

    def unexpected(_qss):
        raise AssertionError("unchanged preview must not reapply its stylesheet on show")

    monkeypatch.setattr(table, "setStyleSheet", unexpected)
    table.refresh_background_surface()
    table.hide()
    table.show()
    QApplication.processEvents()
