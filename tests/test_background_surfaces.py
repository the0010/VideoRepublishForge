"""Background surfaces are scoped, composited once, and cheap to refresh."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication, QDialog, QFrame, QLineEdit, QMenu, QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon, SettingCard, SimpleCardWidget, Theme, qconfig

from core.subtitles import PostProcessSettings, SubtitleDocument
from gui.component_update_presenter import ComponentUpdatePresenter
from gui.components.component_update_card import ComponentUpdateCard
from gui.design_tokens import _contrast, swiss_colors
from gui.fluent_theme import (
    apply_fluent_theme, apply_local_qss,
    refresh_background_styles, theme_change_notifier,
)
from gui.subtitle_table import COL_TRANSLATION, SubtitlePreviewTable, SubtitleTableModel
from gui.theme_surfaces import background_opacity, has_background, surface_color, surface_opacity
from subforge_app.srt_parser import Subtitle


class _BackgroundHost(QWidget):
    def __init__(self, opacity):
        super().__init__()
        self.base_color = QColor("#d02535")
        self.setProperty("_vrfBackgroundActive", True)
        self.setProperty("_vrfBackgroundOpacity", opacity)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.base_color)
        tint = QColor(swiss_colors().background)
        tint.setAlpha(round(255 * background_opacity(self) / 100))
        painter.fillRect(self.rect(), tint)


def _model(table, rows=1):
    model = SubtitleTableModel(table)
    table.setModel(model)
    document = SubtitleDocument(subtitles=[
        Subtitle(i + 1, "00:00:00,000", "00:00:01,000", "source")
        for i in range(rows)
    ])
    model.set_document(document, PostProcessSettings())
    return model


def _sample(host, widget, point):
    pos = widget.mapTo(host, point)
    return host.grab().toImage().pixelColor(pos)


def _capture(host, name):
    configured = os.environ.get("VRF_UI_CAPTURE_DIR")
    if configured:
        output = Path(configured)
        assert output.is_absolute()
        output.mkdir(parents=True, exist_ok=True)
        assert host.grab().save(str(output / name))


@pytest.mark.serial
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("opacity", [0, 70, 100])
def test_cards_and_preview_pixels_follow_background(qapp, qtbot, theme, opacity):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(opacity)
    host.setProperty("_vrfSurfaceOpacity", opacity)
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    setting = SettingCard(FluentIcon.SETTING, "Setting surface", parent=host)
    simple = SimpleCardWidget(host)
    simple.setFixedHeight(46)
    component = ComponentUpdateCard(
        FluentIcon.APPLICATION, ComponentUpdatePresenter("ffmpeg").view_state, host,
    )
    preview = QFrame(host)
    preview.setObjectName("previewCard")
    preview.setProperty("swissCard", True)
    preview_layout = QVBoxLayout(preview)
    table = SubtitlePreviewTable(preview)
    preview_layout.addWidget(table)
    _model(table)
    for card in (setting, simple, component, preview):
        layout.addWidget(card)
    host.resize(1100, 530)
    try:
        apply_fluent_theme(qapp, theme)
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()
        table.subtitle_delegate.setHoverRow(-1)
        # Sample clear interiors, avoiding text, borders, controls and hover.
        probes = [
            (setting, QPoint(setting.width() // 2, setting.height() - 8)),
            (simple, QPoint(100, 20)),
            (component, QPoint(100, component.height() - 5)),
            (preview, QPoint(5, preview.height() - 5)),
            (table.viewport(), QPoint(table.columnWidth(0) + table.columnWidth(1) - 8, table.rowHeight(0) - 8)),
            (table.viewport(), QPoint(80, table.viewport().height() - 20)),
            (table.horizontalHeader(), QPoint(80, 4)),
        ]
        first = [_sample(host, widget, point) for widget, point in probes]
        host.base_color = QColor("#2454d0")
        host.update()
        QApplication.processEvents()
        table.subtitle_delegate.setHoverRow(-1)
        second = [_sample(host, widget, point) for widget, point in probes]
        # Normal rows, empty viewport and headers reveal the same single preview
        # surface; another opaque or translucent table layer changes these.
        assert first[4:] == [first[3]] * 3
        assert second[4:] == [second[3]] * 3
        for before, after in zip(first, second):
            if opacity == 100:
                assert before == after
            else:
                assert before != after
        _capture(host, f"background-surfaces-{theme.value.lower()}-{opacity}.png")
    finally:
        host.close()
        apply_fluent_theme(qapp, previous)


def test_surface_scope_and_opacity(qapp, qtbot):
    host = _BackgroundHost(70)
    qtbot.addWidget(host)
    child = QWidget(host)
    dialog = QDialog(host)
    popup = QMenu(host)
    unrelated = QWidget()
    for widget in (dialog, popup, unrelated):
        qtbot.addWidget(widget)
        assert not has_background(widget)
        assert surface_color(widget).alpha() == 255
    assert has_background(child)
    assert 0 < surface_color(child).alpha() < 255
    assert surface_color(child, role="editor").alpha() == 255
    assert surface_color(child, role="popup").alpha() == 255
    host.setProperty("_vrfSurfaceOpacity", -30)
    assert surface_opacity(child) == 0
    assert surface_color(child).alpha() == 0
    host.setProperty("_vrfSurfaceOpacity", 300)
    assert surface_opacity(child) == 100
    assert surface_color(child).alpha() == 255
    host.setProperty("_vrfSurfaceOpacity", 35)
    for opacity in (0, 70, 100):
        host.setProperty("_vrfBackgroundOpacity", opacity)
        assert surface_color(child).alpha() == round(255 * .35)
        assert surface_color(child, role="editor").alpha() == 255


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("wallpaper", ["#000000", "#ffffff"])
def test_opaque_foreground_preserves_secondary_text_contrast_at_zero_background_opacity(qapp, qtbot, dark, wallpaper):
    host = _BackgroundHost(0)
    host.setProperty("_vrfSurfaceOpacity", 100)
    qtbot.addWidget(host)
    surface = surface_color(host, dark)
    behind = QColor(wallpaper)
    alpha = surface.alphaF()
    composite = QColor(*[round(front * alpha + back * (1 - alpha)) for front, back in zip(
        surface.getRgb()[:3], behind.getRgb()[:3])])
    assert _contrast(swiss_colors(dark).text, composite.name()) >= 4.5
    assert _contrast(swiss_colors(dark).muted, composite.name()) >= 4.5


@pytest.mark.serial
def test_local_background_refresh_preserves_editor_selection_scroll_and_model(qapp, qtbot):
    host = _BackgroundHost(70)
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    table = SubtitlePreviewTable(host)
    layout.addWidget(table)
    model = _model(table, 50)
    host.resize(1000, 240)
    apply_fluent_theme(qapp, qconfig.themeMode.value)
    apply_local_qss(host)
    host.show()
    QApplication.processEvents()
    table.selectRow(10)
    index = model.index(10, COL_TRANSLATION)
    table.scrollTo(index)
    table.edit(index)
    QApplication.processEvents()
    editor = table.findChild(QLineEdit)
    assert editor is not None
    editor.setText("keep pending text")
    editor.setSelection(2, 5)
    selected_text = editor.selectedText()
    selection = table.selected_rows()
    scroll = table.verticalScrollBar().value()
    height = table.rowHeight(0)
    changes = QSignalSpy(model.dataChanged)
    themes = QSignalSpy(theme_change_notifier().theme_changed)
    for opacity in (0, 70, 100):
        host.setProperty("_vrfSurfaceOpacity", opacity)
        host.setProperty("_vrfControlOpacity", opacity)
        refresh_background_styles(host)
        QApplication.processEvents()
        assert editor.text() == "keep pending text"
        assert editor.selectedText() == selected_text
        assert table.selected_rows() == selection
        assert table.verticalScrollBar().value() == scroll
        assert table.rowHeight(0) == height
    assert len(changes) == len(themes) == 0
    assert surface_color(editor, role="editor").alpha() == 255
    host.close()


@pytest.mark.serial
def test_parented_dialog_card_remains_opaque_under_background_qss(qapp, qtbot):
    host = _BackgroundHost(0)
    qtbot.addWidget(host)
    apply_fluent_theme(qapp, qconfig.themeMode.value)
    apply_local_qss(host)
    dialog = QDialog(host)
    qtbot.addWidget(dialog)
    layout = QVBoxLayout(dialog)
    frame = QFrame(dialog)
    frame.setProperty("swissCard", True)
    layout.addWidget(frame)
    setting = SettingCard(FluentIcon.SETTING, "Opaque dialog surface", parent=dialog)
    layout.addWidget(setting)
    dialog.resize(500, 220)
    dialog.show()
    QApplication.processEvents()
    expected = QColor(swiss_colors().surface)
    assert frame.grab().toImage().pixelColor(20, 20) == expected
    assert setting.grab().toImage().pixelColor(250, setting.height() - 8) == expected
    dialog.close()


@pytest.mark.serial
@pytest.mark.parametrize("component", [False, True], ids=["setting", "component"])
def test_hidden_setting_card_first_dark_paint_refreshes_label_pixels(qapp, qtbot, component):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(70)
    qtbot.addWidget(host)
    try:
        apply_fluent_theme(qapp, Theme.LIGHT)
        layout = QVBoxLayout(host)
        if component:
            card = ComponentUpdateCard(
                FluentIcon.APPLICATION, ComponentUpdatePresenter("ffmpeg").view_state, host,
            )
        else:
            card = SettingCard(
                FluentIcon.SETTING, "Setting title MMMMM", "Setting content MMMMM", host,
            )
        layout.addWidget(card)
        host.resize(1100, 180)
        apply_local_qss(host)
        card.ensurePolished()
        assert not host.isVisible()
        apply_fluent_theme(qapp, Theme.DARK)
        assert card.property("dirty-qss")
        host.show()
        QApplication.processEvents()
        image = host.grab().toImage()
        assert not card.property("dirty-qss")
        colors = swiss_colors(True)
        for label, expected in ((card.titleLabel, colors.text), (card.contentLabel, colors.muted)):
            assert label.isVisible() and label.text()
            origin = label.mapTo(host, QPoint(0, 0))
            target = QColor(expected)
            matching = 0
            for y in range(origin.y(), origin.y() + label.height()):
                for x in range(origin.x(), origin.x() + label.width()):
                    pixel = image.pixelColor(x, y)
                    if max(abs(pixel.red() - target.red()),
                           abs(pixel.green() - target.green()),
                           abs(pixel.blue() - target.blue())) <= 8:
                        matching += 1
            assert matching >= 5, (label.text(), expected, matching)
        _capture(host, f"background-hidden-card-dark-{'component' if component else 'setting'}.png")
    finally:
        host.close()
        apply_fluent_theme(qapp, previous)
