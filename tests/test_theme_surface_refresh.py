"""First-paint theme correctness and foreground opacity without page clicks."""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import QApplication, QDialog, QFrame, QMenu, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import TextEdit, Theme, qconfig

from gui import fluent_theme
from gui.components.task_state_badge import TaskStateBadge
from gui.components.transcription_input_list import TranscriptionInputList
from gui.components.workspace_shell import WorkspaceSurface
from gui.design_tokens import swiss_colors
from gui.subtitle_table import SubtitlePreviewTable
from gui.theme_surfaces import control_color, control_window


pytestmark = pytest.mark.serial


class _Host(QWidget):
    def __init__(self):
        super().__init__()
        self.base = QColor("#b32551")
        self.setProperty("_vrfBackgroundActive", True)
        self.setProperty("_vrfSurfaceOpacity", 0)
        self.setProperty("_vrfControlOpacity", 0)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.base)


@pytest.mark.parametrize("initial,target", [(Theme.LIGHT, Theme.DARK), (Theme.DARK, Theme.LIGHT)])
def test_hidden_scroll_areas_resolve_theme_before_viewport_paint(qapp, qtbot, initial, target):
    previous = qconfig.themeMode.value
    host = _Host()
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    stack = QStackedWidget(host)
    layout.addWidget(stack)
    stack.addWidget(QWidget())
    page = QWidget()
    page_layout = QVBoxLayout(page)
    edit = TextEdit(page)
    edit.setPlainText("URL input keeps its text")
    table = SubtitlePreviewTable(page)
    page_layout.addWidget(edit)
    page_layout.addWidget(table)
    stack.addWidget(page)
    host.resize(800, 400)
    try:
        fluent_theme.apply_fluent_theme(qapp, initial)
        fluent_theme.apply_local_qss(host)
        host.show()
        QApplication.processEvents()
        edit.ensurePolished()
        table.ensurePolished()
        fluent_theme.set_fluent_theme(target)
        assert edit.property("dirty-qss")
        # Deliver the viewport path directly: it must resolve its owner's QSS
        # even when the scroll area's own Paint never happens.
        fluent_theme._swiss_polish_filter.eventFilter(edit.viewport(), QEvent(QEvent.Show))
        assert not edit.property("dirty-qss")
        colors = swiss_colors(target == Theme.DARK)
        assert f"color: {colors.text}" in edit.styleSheet()
        stack.setCurrentWidget(page)
        QApplication.processEvents()
        assert f"color: {colors.muted}" in table.styleSheet()
        assert not table.property("dirty-qss")
        assert edit.toPlainText() == "URL input keeps its text"
    finally:
        host.close()
        fluent_theme.set_fluent_theme(previous)


def test_transcription_empty_viewport_reveals_single_card_surface(qapp, qtbot):
    host = _Host()
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    card = WorkspaceSurface(host)
    card_layout = QVBoxLayout(card)
    view = TranscriptionInputList(card)
    card_layout.addWidget(view)
    layout.addWidget(card)
    host.resize(700, 320)
    fluent_theme.apply_fluent_theme(qapp, qconfig.themeMode.value)
    fluent_theme.apply_local_qss(host)
    host.show()
    QApplication.processEvents()
    point = view.viewport().mapTo(host, QPoint(view.viewport().width() - 20, view.viewport().height() - 20))
    assert host.grab().toImage().pixelColor(point) == host.base
    host.base = QColor("#2154ad")
    host.update()
    QApplication.processEvents()
    assert host.grab().toImage().pixelColor(point) == host.base
    host.close()


@pytest.mark.parametrize("opacity", [0, 50, 100])
def test_popup_controls_inherit_owner_opacity_but_dialogs_are_independent(qapp, qtbot, opacity):
    host = _Host()
    host.setProperty("_vrfControlOpacity", opacity)
    qtbot.addWidget(host)
    popup = QMenu(host)
    popup.addAction("Task action")
    dialog = QDialog(host)
    qtbot.addWidget(dialog)
    dialog_menu = QMenu(dialog)
    assert control_window(popup) is host
    assert control_color(popup).alpha() == round(255 * opacity / 100)
    assert control_window(dialog_menu) is dialog
    assert control_color(dialog_menu).alpha() == 255
    fluent_theme.apply_fluent_theme(qapp, qconfig.themeMode.value)
    popup.ensurePolished()
    assert popup.testAttribute(Qt.WA_TranslucentBackground)
    host.resize(320, 180)
    host.show()
    popup.popup(host.mapToGlobal(QPoint(20, 20)))
    QApplication.processEvents()
    action_rect = popup.actionGeometry(popup.actions()[0])
    fill = popup.grab().toImage().pixelColor(action_rect.right() - 20, action_rect.center().y())
    assert abs(fill.alpha() - round(255 * opacity / 100)) <= 1
    popup.close()
    badge = TaskStateBadge(host)
    badge.set_state("failed", "失败")
    assert "color: #" in badge.styleSheet()
    assert f", {round(255 * opacity / 100)})" in badge.styleSheet()
    host.close()


def test_identical_background_refresh_does_not_walk_tree_or_rebuild_qss(qapp, qtbot, monkeypatch):
    host = _Host()
    qtbot.addWidget(host)
    fluent_theme.apply_fluent_theme(qapp, qconfig.themeMode.value)
    fluent_theme.apply_local_qss(host)
    fluent_theme.refresh_background_styles(host)

    def unexpected(*args, **kwargs):
        raise AssertionError("unchanged background must not traverse widgets or build QSS")

    monkeypatch.setattr(host, "findChildren", unexpected)
    monkeypatch.setattr(fluent_theme, "current_local_qss", unexpected)
    monkeypatch.setattr(fluent_theme, "getStyleSheet", unexpected)
    host.setProperty("_vrfBackgroundOpacity", 12)
    fluent_theme.refresh_background_styles(host)
