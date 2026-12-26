"""Rendered control fills follow their own opacity without fading content."""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAction, QApplication, QComboBox, QDialog, QLineEdit, QPlainTextEdit, QPushButton,
    QSpinBox, QTextEdit, QVBoxLayout,
)
from qfluentwidgets import ComboBox, LineEdit, Pivot, PlainTextEdit, PushButton, RoundMenu, SpinBox, TextEdit, Theme, qconfig

from gui.fluent_theme import apply_fluent_theme, apply_local_qss, refresh_background_styles
from gui.design_tokens import swiss_colors
from gui.preview_appearance_flyout import PreviewAppearanceView
from gui.theme_surfaces import control_color, control_qss_color, control_window, has_background
from tests.test_background_surfaces import _BackgroundHost, _capture, _sample


pytestmark = pytest.mark.serial


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("opacity", [0, 50, 100])
@pytest.mark.parametrize("disabled", [False, True])
def test_controls_and_tabs_share_opacity(qapp, qtbot, theme, opacity, disabled):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(0)
    host.setProperty("_vrfSurfaceOpacity", 25)
    host.setProperty("_vrfControlOpacity", opacity)
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    controls = [cls(host) for cls in (
        ComboBox, QComboBox, LineEdit, QLineEdit, SpinBox, QSpinBox, PushButton, QPushButton,
        PlainTextEdit, QPlainTextEdit, TextEdit, QTextEdit,
    )]
    for widget in controls:
        widget.setFixedSize(240, 36)
        widget.setEnabled(not disabled)
        layout.addWidget(widget)
    pivot = Pivot(host)
    tab = pivot.addItem("first", "")
    pivot.addItem("second", "")
    pivot.setCurrentItem("first")
    tab.setEnabled(not disabled)
    tab.setFixedSize(140, 40)
    layout.addWidget(pivot)
    host.resize(520, 650)
    try:
        apply_fluent_theme(qapp, theme)
        apply_local_qss(host)
        host.show()
        qtbot.mouseMove(host, QPoint(host.width() - 5, host.height() - 5))
        QApplication.processEvents()
        probes = [(widget, QPoint(150, 5)) for widget in controls] + [(tab, QPoint(100, 5))]
        first = [_sample(host, widget, point) for widget, point in probes]
        before = host.base_color
        host.base_color = QColor("#2454d0")
        host.update()
        QApplication.processEvents()
        second = [_sample(host, widget, point) for widget, point in probes]
        # Changing the wallpaper measures the true alpha, including accidentally
        # opaque hover/disabled styles and nested spin-box editor backgrounds.
        for index, (a, b) in enumerate(zip(first, second)):
            alpha = round(255 * opacity / 100) / 255
            for actual_a, actual_b, back_a, back_b in zip(
                a.getRgb()[:3], b.getRgb()[:3], before.getRgb()[:3], host.base_color.getRgb()[:3],
            ):
                assert abs((actual_b - actual_a) - (back_b - back_a) * (1 - alpha)) <= 2, (type(probes[index][0]), a.name(), b.name())
        for widget in controls + [tab]:
            assert widget.graphicsEffect() is None
        # Refresh existing registrations, then create a control on a hidden page.
        host.setProperty("_vrfControlOpacity", 37)
        refresh_background_styles(host)
        late = ComboBox(host)
        late.setGeometry(270, 10, 230, 36)
        late.show()
        QApplication.processEvents()
        expected = control_color(late)
        alpha = expected.alphaF()
        actual = _sample(host, late, QPoint(150, 5))
        for a, f, b in zip(actual.getRgb()[:3], expected.getRgb()[:3], host.base_color.getRgb()[:3]):
            assert abs(a - round(f * alpha + b * (1 - alpha))) <= 2
        _capture(host, f"controls-{theme.value.lower()}-{opacity}-{'disabled' if disabled else 'normal'}.png")
        host.setProperty("_vrfBackgroundActive", False)
        refresh_background_styles(host)
        QApplication.processEvents()
        opaque = [_sample(host, widget, point) for widget, point in probes]
        host.base_color = QColor("#d02535")
        host.update()
        QApplication.processEvents()
        assert [_sample(host, widget, point) for widget, point in probes] == opaque
    finally:
        host.close()
        apply_fluent_theme(qapp, previous)


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
def test_hover_focus_and_pressed_fills_keep_selected_opacity(qapp, qtbot, theme):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(0)
    host.setProperty("_vrfControlOpacity", 0)
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    controls = [cls(host) for cls in (ComboBox, LineEdit, SpinBox, PushButton)]
    for widget in controls:
        widget.setFixedSize(240, 36)
        layout.addWidget(widget)
    pivot = Pivot(host)
    controls.append(pivot.addItem("first", ""))
    controls.append(pivot.addItem("second", ""))
    pivot.setCurrentItem("first")
    for tab in controls[-2:]:
        tab.setFixedSize(180, 40)
    layout.addWidget(pivot)
    host.resize(520, 350)
    try:
        apply_fluent_theme(qapp, theme)
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()
        for widget in controls:
            qtbot.mouseMove(widget, QPoint(150, 5))
            widget.setFocus(Qt.OtherFocusReason)
            QApplication.processEvents()
            assert _sample(host, widget, QPoint(150, 5)) == host.base_color
            if isinstance(widget, QPushButton):
                widget.setDown(True)
                QApplication.processEvents()
                assert _sample(host, widget, QPoint(150, 5)) == host.base_color
                widget.setDown(False)
    finally:
        host.close()
        apply_fluent_theme(qapp, previous)


def test_dialog_and_its_popup_controls_keep_opaque_fills(qapp, qtbot):
    host = _BackgroundHost(0)
    host.setProperty("_vrfControlOpacity", 0)
    qtbot.addWidget(host)
    apply_fluent_theme(qapp, qconfig.themeMode.value)
    apply_local_qss(host)
    dialog = QDialog(host)
    qtbot.addWidget(dialog)
    layout = QVBoxLayout(dialog)
    combo = QComboBox(dialog)
    combo.addItems(["first", "second"])
    layout.addWidget(combo)
    fluent = ComboBox(dialog)
    layout.addWidget(fluent)
    dialog.show()
    QApplication.processEvents()
    for widget in (combo, fluent, combo.view()):
        assert not has_background(widget)
        assert control_color(widget).alpha() == 255
    before = dialog.grab().toImage()
    host.base_color = QColor("#2454d0")
    refresh_background_styles(host)
    QApplication.processEvents()
    assert dialog.grab().toImage() == before
    dialog.close()


def test_native_control_with_own_stylesheet_keeps_its_appearance(qapp, qtbot):
    host = _BackgroundHost(0)
    host.setProperty("_vrfControlOpacity", 0)
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    button = QPushButton("Custom", host)
    button.setStyleSheet("QPushButton { background: #754f91; color: white; border: none; }")
    button.setFixedSize(240, 36)
    layout.addWidget(button)
    host.resize(520, 100)
    apply_fluent_theme(qapp, qconfig.themeMode.value)
    apply_local_qss(host)
    host.show()
    QApplication.processEvents()
    for value in (0, 50, 100):
        host.setProperty("_vrfControlOpacity", value)
        refresh_background_styles(host)
        QApplication.processEvents()
        assert _sample(host, button, QPoint(150, 5)) == QColor("#754f91")
    host.close()


@pytest.mark.parametrize("opacity", [0, 50, 100])
def test_combo_popup_and_submenu_follow_owner_control_opacity(qapp, qtbot, opacity):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(0)
    host.setProperty("_vrfControlOpacity", opacity)
    qtbot.addWidget(host)
    combo = ComboBox(host)
    combo.addItems(["First", "Selected", "Disabled"])
    combo.setCurrentIndex(1)
    combo.setItemEnabled(2, False)
    combo.setGeometry(30, 30, 240, 36)
    host.resize(520, 280)
    menu = RoundMenu("Root", host)
    panel = PreviewAppearanceView()
    qtbot.addWidget(panel)
    panel.adjustSize()
    sub = RoundMenu("Submenu", menu)
    sub.addAction(QAction("Nested option", sub))
    menu.addMenu(sub)
    try:
        for theme in (Theme.LIGHT, Theme.DARK, Theme.LIGHT):
            apply_fluent_theme(qapp, theme)
            apply_local_qss(host)
            host.show()
            QApplication.processEvents()
            colors = swiss_colors()
            panel.show()
            QApplication.processEvents()
            assert panel.grab().toImage().pixelColor(8, 8) == QColor(colors.surface)
            _capture(panel, f"flyout-{theme.value.lower()}.png")
            panel.hide()
            qtbot.mouseClick(combo, Qt.LeftButton)
            popup = combo.dropMenu
            assert popup is not None
            # The menu's opening animation masks partially exposed rows.
            # Color checks need its settled content, independent of timing.
            popup.aniManager.ani.setCurrentTime(popup.aniManager.ani.duration())
            QApplication.processEvents()
            for view in (popup.view, sub.view):
                view.ensurePolished()
                view.grab()  # Hidden submenus complete Fluent's lazy refresh on first paint.
                assert view.property("_swissStyleRegistered")
                assert f"background: {control_qss_color(view)}" in view.styleSheet()
                assert f"background: {control_qss_color(view, role='selected')}" in view.styleSheet()
                assert f"color: {colors.muted}" in view.styleSheet()
                assert not has_background(view)
                assert control_window(view) is host
            assert "background: transparent; border: none" in popup.styleSheet()
            view = popup.view
            _capture(popup, f"popup-{theme.value.lower()}.png")
            # Measure the panel fill without the menu's intentional blurred
            # drop shadow contributing extra alpha behind its translucent face.
            popup.shadowEffect.setEnabled(False)
            view.setCurrentRow(1)
            assert view.item(1).isSelected()
            # A child view's grab also renders inherited parent backgrounds;
            # sample the actual popup composition, where the face paints once.
            image = popup.grab().toImage()
            rect = view.visualItemRect(view.item(0))
            point = view.viewport().mapTo(popup, QPoint(rect.right() - 20, rect.center().y()))
            fill = image.pixelColor(point)
            assert abs(fill.alpha() - round(255 * opacity / 100)) <= 1
            if opacity == 100:
                assert fill == QColor(colors.surface)
            selected_rect = view.visualItemRect(view.item(1))
            point = view.viewport().mapTo(popup, QPoint(selected_rect.right() - 20, selected_rect.center().y()))
            selected = image.pixelColor(point)
            # A selected row is another fill over the menu's own surface.
            alpha = round(255 * opacity / 100) / 255
            assert abs(selected.alpha() - round(255 * (1 - (1 - alpha) ** 2))) <= 1
            if opacity == 100:
                assert selected == QColor(colors.selected)
            popup.close()
    finally:
        host.close()
        menu.close()
        panel.close()
        apply_fluent_theme(qapp, previous)
