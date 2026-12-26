"""Rendered regressions for standalone titles and custom-painted selections."""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QImage, QPainter
from PyQt5.QtWidgets import (
    QApplication, QGridLayout, QLabel, QListWidgetItem, QStyle,
    QStyleOptionViewItem, QVBoxLayout, QWidget,
)
from qfluentwidgets import FluentIcon, SettingCardGroup, SimpleCardWidget, Theme, qconfig

from gui.components.online_parse_result_list import OnlineParseResultList, OnlineTaskFilterList
from gui.components.submission_record_list import SubmissionRecordList
from gui.components.transcription_input_list import TranscriptionInputList
from gui.components.translation_document_list import TranslationDocumentList
from gui.components.workspace_shell import PillButton, WorkspaceSurface
from gui.design_tokens import swiss_colors
from gui.fluent_theme import (
    apply_fluent_theme, apply_local_qss, apply_page_title_style, refresh_background_styles,
)
from gui.main_window import MainWindow
from gui.pages.translation_workspace_page import _NoticeBar
from gui.subtitle_table import COL_TRANSLATION, SubtitlePreviewTable
from gui.swiss_navigation import SwissNavigationBarPushButton
from gui.translation_workspace_model import PageNotice
from tests.test_background_surfaces import _BackgroundHost, _capture, _model, _sample
from tests.test_swiss_pages import _contrast
from tests.test_translation_document_list import view
from tests.test_window_backdrop_ui import backdrop_ui, _show


pytestmark = pytest.mark.serial


class _HoveredRow(QWidget):
    """Render the real delegate with an explicit hover option, independent of the OS pointer."""

    def __init__(self, view, parent):
        super().__init__(parent)
        self.view = view

    def paintEvent(self, event):
        option = QStyleOptionViewItem()
        option.initFrom(self.view)
        option.rect = self.rect()
        option.state |= QStyle.State_MouseOver
        painter = QPainter(self)
        self.view.itemDelegate().paint(painter, option, self.view.model().index(1, 0))


def _assert_alpha_response(host, probes, opacity):
    """Measure actual composition by changing only the wallpaper behind it."""
    before = host.base_color
    first = host.grab().toImage()
    host.base_color = QColor("#2454d0") if before != QColor("#2454d0") else QColor("#d02535")
    host.update()
    QApplication.processEvents()
    second = host.grab().toImage()
    alpha = round(255 * opacity / 100) / 255
    for widget, point in probes:
        position = widget.mapTo(host, point)
        left, right = first.pixelColor(position), second.pixelColor(position)
        for a, b, back_a, back_b in zip(
            left.getRgb()[:3], right.getRgb()[:3],
            before.getRgb()[:3], host.base_color.getRgb()[:3],
        ):
            assert abs((b - a) - (back_b - back_a) * (1 - alpha)) <= 2, (
                widget.objectName(), type(widget).__name__, point, left.name(), right.name(), opacity,
            )


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("opacity", [0, 50, 100])
def test_custom_titles_rows_and_navigation_share_control_opacity(qapp, qtbot, theme, opacity):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(0)
    host.setProperty("_vrfSurfaceOpacity", 0)
    host.setProperty("_vrfControlOpacity", opacity)
    qtbot.addWidget(host)
    layout = QGridLayout(host)
    title = QLabel("设置")
    apply_page_title_style(title)
    group = SettingCardGroup("背景与材质")
    pill = PillButton("来源视频")
    navigation = SwissNavigationBarPushButton(FluentIcon.VIDEO, "在线视频", True)
    navigation.setSelected(True)
    for column, widget in enumerate((title, group, pill, navigation)):
        layout.addWidget(widget, 0, column)

    surface = WorkspaceSurface()
    layout.addWidget(surface, 1, 0, 1, 4)
    rows_layout = QGridLayout(surface)
    parsed = OnlineParseResultList()
    parsed.set_entries([("one", "https://example.test/one", "已解析"), ("two", "第二个链接", "已取消")])
    parsed.set_current("one")
    filters = OnlineTaskFilterList()
    filters.set_labels(["全部", "下载中"])
    filters.set_current_row(0)
    transcription = TranscriptionInputList()
    for path in ("one.mp4", "two.mp4", "three.mp4"):
        item = QListWidgetItem(path)
        item.setData(Qt.UserRole, path)
        transcription.addItem(item)
    transcription.setCurrentRow(0)
    transcription.item(2).setSelected(True)  # Non-current multi-selection uses a separate paint path.
    translation = TranslationDocumentList()
    translation.set_documents([view("one"), view("two")], (), "one")
    submission = SubmissionRecordList()
    submission.set_entries([("one", "第一个稿件", "草稿"), ("two", "第二个稿件", "草稿")])
    submission.set_current("one")
    card = SimpleCardWidget()
    card.setClickEnabled(True)
    for index, widget in enumerate((parsed, filters, transcription, translation, submission, card)):
        rows_layout.addWidget(widget, index // 3, index % 3)
        widget.setMinimumSize(260, 180)
    lists = [parsed.list_widget, filters.list_widget, transcription,
             translation.list_widget, submission.list_widget]
    notice = _NoticeBar(surface)
    notice.set_notice(PageNotice("warning", "请检查字幕输入"))
    notice.setMinimumHeight(40)
    rows_layout.addWidget(notice, 2, 0, 1, 3)
    host.resize(1100, 600)
    try:
        apply_fluent_theme(qapp, theme)
        apply_local_qss(host)
        with qtbot.waitExposed(host):
            host.show()
        with qtbot.waitActive(host):
            host.raise_()
            host.activateWindow()
        qtbot.mouseMove(host, QPoint(host.width() - 3, host.height() - 3))
        QApplication.processEvents()
        qtbot.mousePress(card, Qt.LeftButton, pos=QPoint(20, 20))
        QApplication.processEvents()
        assert card.isPressed
        probes = [(widget, QPoint(widget.width() - 7, widget.height() // 2))
                  for widget in (title, group.titleLabel)]
        probes += [(pill, QPoint(pill.width() - 25, 5)), (navigation, QPoint(130, 7)),
                   (card, QPoint(20, 20)), (notice, QPoint(notice.width() - 30, 10))]
        for list_widget in lists:
            rect = list_widget.visualItemRect(list_widget.item(0))
            probes.append((list_widget.viewport(), QPoint(rect.right() - 20, rect.top() + 4)))
        third = transcription.visualItemRect(transcription.item(2))
        probes.append((transcription.viewport(), QPoint(third.right() - 20, third.top() + 4)))
        _assert_alpha_response(host, probes, opacity)
        # Existing custom paints and registered heading styles must refresh together.
        host.setProperty("_vrfControlOpacity", 37)
        refresh_background_styles(host)
        QApplication.processEvents()
        _assert_alpha_response(host, probes, 37)
        for list_widget in lists:
            rect = list_widget.visualItemRect(list_widget.item(1))
            hovered = _HoveredRow(list_widget, host)
            hovered.setGeometry(20, host.height() - 80, 280, rect.height())
            hovered.show()
            QApplication.processEvents()
            _assert_alpha_response(host, [(hovered, QPoint(260, 4))], 37)
            hovered.close()
        # The selection marker remains fully visible even when the fill is clear.
        host.setProperty("_vrfControlOpacity", 0)
        refresh_background_styles(host)
        QApplication.processEvents()
        first = parsed.list_widget.visualItemRect(parsed.list_widget.item(0))
        assert _sample(host, parsed.list_widget.viewport(), QPoint(first.left() + 5, first.center().y())) == QColor(swiss_colors().accent)
        for heading in (title, group.titleLabel):
            assert heading.palette().color(heading.foregroundRole()).alpha() == 255
            assert heading.graphicsEffect() is None
        host.setProperty("_vrfBackgroundActive", False)
        refresh_background_styles(host)
        QApplication.processEvents()
        _assert_alpha_response(host, [(widget, point) for widget, point in probes[2:] if widget is not card], 100)
        _capture(host, f"custom-selections-{theme.value.lower()}-{opacity}.png")
    finally:
        if card.isPressed:
            qtbot.mouseRelease(card, Qt.LeftButton, pos=QPoint(20, 20))
        host.close()
        apply_fluent_theme(qapp, previous)


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("opacity", [0, 50, 100])
def test_subtitle_selection_and_hover_follow_surface_opacity(qapp, qtbot, theme, opacity):
    previous = qconfig.themeMode.value
    host = _BackgroundHost(0)
    host.setProperty("_vrfSurfaceOpacity", opacity)
    host.setProperty("_vrfControlOpacity", 100)
    qtbot.addWidget(host)
    table = SubtitlePreviewTable(host)
    _model(table, rows=3)
    QVBoxLayout(host).addWidget(table)
    host.resize(800, 280)
    try:
        apply_fluent_theme(qapp, theme)
        apply_local_qss(host)
        host.show()
        QApplication.processEvents()
        table.selectRow(0)
        delegate = table.itemDelegate()
        delegate.hoverRow = 1
        table.viewport().update()
        probes = []
        for row in (0, 1):
            rect = table.visualRect(table.model().index(row, COL_TRANSLATION))
            probes.append((table.viewport(), QPoint(rect.left() + 20, rect.center().y())))
        # The table surface and its state overlay each apply the preference once.
        alpha = round(255 * opacity / 100) / 255
        combined = 100 * (1 - (1 - alpha) ** 2)
        _assert_alpha_response(host, probes, combined)
        table.setEnabled(False)
        QApplication.processEvents()
        _assert_alpha_response(host, probes, combined)
    finally:
        host.close()
        apply_fluent_theme(qapp, previous)


@pytest.mark.parametrize("theme", [Theme.LIGHT, Theme.DARK])
@pytest.mark.parametrize("width,height", [(800, 620), (1200, 850)])
def test_all_page_headings_have_readable_fills_without_background_mask(
    qtbot, monkeypatch, tmp_path, backdrop_ui, theme, width, height,
):
    source = tmp_path / "bright-background.png"
    image = QImage(640, 400, QImage.Format_RGB32)
    image.fill(QColor("#fff9ef"))
    assert image.save(str(source))
    window = MainWindow()
    _show(qtbot, window)
    window.reduce_motion_switch.setChecked(True)
    apply_fluent_theme(QApplication.instance(), theme)
    monkeypatch.setattr("gui.main_window.FileDialog.getOpenFileName", lambda *args: (str(source), ""))
    window._on_background_image_select()
    window.window_background_opacity_spin.setValue(0)
    window.window_control_opacity_spin.setValue(100)
    window.resize(width, height)
    pages = (
        (window.workspace_page, "translationWorkspaceTitle"),
        (window.whisper_transcribe_page, "speechWorkflowTitle"),
        (window.online_video_page, "onlineVideoTitle"),
        (window.bili_upload_page, "videoSubmissionTitle"),
        (window.settings_page, "settingsTitle"),
    )
    for page, name in pages:
        window.switchTo(page)
        window.stackedWidget.finishTransition()
        QApplication.processEvents()
        heading = page.findChild(QLabel, name)
        assert heading is not None and heading.isVisible()
        assert heading.width() >= heading.sizeHint().width()
        assert heading.height() >= heading.sizeHint().height()
        fill = _sample(window, heading, QPoint(heading.width() - 7, heading.height() // 2))
        assert fill == QColor(swiss_colors().surface)
        assert _contrast(QColor(swiss_colors().text), fill) >= 4.5
        assert heading.graphicsEffect() is None
        _capture(window, f"heading-{name}-{theme.value.lower()}-{width}.png")
    window.settings_page.show_route("appearance-material")
    QApplication.processEvents()
    subtitle = window.settings_page.content_title
    assert _sample(window, subtitle, QPoint(subtitle.width() - 7, subtitle.height() // 2)) == QColor(swiss_colors().surface)
    _capture(window, f"heading-material-{theme.value.lower()}-{width}.png")
