from __future__ import annotations

import pytest
from PyQt5.QtCore import QRect, Qt
from PyQt5.QtGui import QColor, QImage, QPainter, QPalette
from PyQt5.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QWidget
from qfluentwidgets import (
    CheckBox,
    IndeterminateProgressBar,
    Pivot,
    ProgressBar,
    RadioButton,
    Slider,
    SwitchButton,
    Theme,
    qconfig,
)

from gui.accent_controls import apply_accent_control_colors
from gui.components.translation_document_list import TranslationDocumentList
from gui.design_tokens import get_accent_color, swiss_colors
from gui.translation_workspace_model import TranslationDocumentView
from gui.fluent_theme import apply_fluent_theme, set_fluent_accent_color, set_fluent_theme


pytestmark = pytest.mark.serial


@pytest.fixture
def accent_theme(qapp):
    previous_theme = qconfig.themeMode.value
    previous_accent = get_accent_color()
    previous_palette = QPalette(qapp.palette())
    apply_fluent_theme(qapp, Theme.LIGHT, accent_color="#cd3e28")
    try:
        yield
    finally:
        apply_fluent_theme(qapp, previous_theme, accent_color=previous_accent)
        qapp.setPalette(previous_palette)
        QApplication.processEvents()


def _controls(host):
    return (
        CheckBox("Check", host),
        SwitchButton(host),
        RadioButton("Radio", host),
        Pivot(host),
        ProgressBar(host, useAni=False),
        IndeterminateProgressBar(host, start=False),
        Slider(Qt.Horizontal, host),
    )


def _assert_colors(controls):
    light, dark = swiss_colors(False), swiss_colors(True)
    accent = (QColor(light.accent), QColor(dark.accent))
    text = (QColor(light.text), QColor(dark.text))
    check, switch, radio, pivot, progress, indeterminate, slider = controls
    assert (check.lightCheckedColor, check.darkCheckedColor) == accent
    assert (switch.indicator.lightCheckedColor, switch.indicator.darkCheckedColor) == accent
    for widget in (radio, pivot):
        assert (widget.lightIndicatorColor, widget.darkIndicatorColor) == accent
    for widget in (check, switch, radio):
        assert (widget.lightTextColor, widget.darkTextColor) == text
    for widget in (progress, indeterminate):
        assert (widget.lightBarColor(), widget.darkBarColor()) == accent
        assert widget.barColor().name() == swiss_colors().accent
    assert (progress.lightBackgroundColor, progress.darkBackgroundColor) == (
        QColor(light.line), QColor(dark.line),
    )
    assert (slider.lightGrooveColor, slider.darkGrooveColor) == accent
    assert (slider.handle.lightHandleColor, slider.handle.darkHandleColor) == accent


def test_existing_and_later_controls_follow_both_swiss_theme_colors(
    qapp, qtbot, accent_theme
):
    host = QWidget()
    qtbot.addWidget(host)
    existing = _controls(host)
    for widget in existing:
        widget.ensurePolished()
    for color in ("#cd3e28", "#2563eb", "#000000", "#ffffff"):
        for theme in (Theme.LIGHT, Theme.DARK):
            set_fluent_accent_color(color)
            set_fluent_theme(theme)
            QApplication.processEvents()
            _assert_colors(existing)
            later_host = QWidget(host)
            later = _controls(later_host)
            for widget in later:
                widget.ensurePolished()
            QApplication.processEvents()
            _assert_colors(later)
            later_host.deleteLater()


def test_accent_control_application_is_idempotent(qtbot, accent_theme, monkeypatch):
    host = QWidget()
    qtbot.addWidget(host)
    controls = _controls(host)
    setters = (
        ("setCheckedColor", "setTextColor"),
        ("setCheckedIndicatorColor", "setTextColor"),
        ("setIndicatorColor", "setTextColor"),
        ("setIndicatorColor",),
        ("setCustomBarColor", "setCustomBackgroundColor"),
        ("setCustomBarColor",),
        ("setThemeColor",),
    )
    for widget, names in zip(controls, setters):
        assert apply_accent_control_colors(widget)
        for name in names:
            monkeypatch.setattr(widget, name, lambda *_args: pytest.fail("unchanged color refreshed"))
        assert apply_accent_control_colors(widget)
    assert apply_accent_control_colors(host) is False


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_progress_accent_refresh_preserves_pause_and_error(qtbot, accent_theme, theme):
    host = QWidget()
    qtbot.addWidget(host)
    progress = ProgressBar(host, useAni=False)
    indeterminate = IndeterminateProgressBar(host, start=False)
    set_fluent_theme(theme)
    for widget in (progress, indeterminate):
        if isinstance(widget, IndeterminateProgressBar):
            widget.start()
        widget.pause()
        paused_color = QColor(widget.barColor())
        assert widget.isPaused()
        set_fluent_accent_color("#000000")
        apply_accent_control_colors(widget)
        assert widget.isPaused()
        assert widget.barColor() == paused_color
        if isinstance(widget, ProgressBar):
            widget.resume()
        widget.error()
        error_color = QColor(widget.barColor())
        set_fluent_accent_color("#ffffff")
        apply_accent_control_colors(widget)
        assert widget.isError()
        assert widget.barColor() == error_color
        if isinstance(widget, IndeterminateProgressBar):
            assert not widget.isStarted()


@pytest.mark.parametrize("color", ["#000000", "#2563eb"])
@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_document_list_selected_indicator_paints_swiss_accent(
    qtbot, accent_theme, color, theme
):
    set_fluent_accent_color(color)
    set_fluent_theme(theme)
    documents = TranslationDocumentList()
    qtbot.addWidget(documents)
    documents.set_documents(
        (TranslationDocumentView(document_id="one", path=r"D:\Shows\one.srt"),), (), "one"
    )
    listing = documents.list_widget
    option = QStyleOptionViewItem()
    option.initFrom(listing)
    option.rect = QRect(0, 0, 360, 52)
    option.state |= QStyle.State_Selected
    image = QImage(360, 52, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    try:
        listing.itemDelegate().paint(painter, option, listing.model().index(0, 0))
    finally:
        painter.end()
    # The sampled pixel is inside the opaque three-pixel active-row indicator,
    # away from its antialiased rounded ends and the translucent row fill.
    assert image.pixelColor(5, 26) == QColor(swiss_colors(theme == Theme.DARK).accent)
