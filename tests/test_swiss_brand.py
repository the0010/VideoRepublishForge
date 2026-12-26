from __future__ import annotations

import pytest
from PyQt5.QtCore import QByteArray, QPoint, QRect, QSize, Qt
from PyQt5.QtGui import QColor, QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QLabel, QMainWindow, QWidget

from gui.main_window import MainWindow
from subforge_app.local_data_paths import APP_ICON_PATH, PROJECT_ROOT


@pytest.mark.parametrize("background", ["#ffffff", "#000000", "#358a72"])
def test_brand_svg_cutouts_reveal_any_background(background):
    renderer = QSvgRenderer(QByteArray(APP_ICON_PATH.read_bytes()))
    assert renderer.isValid()
    image = QImage(100, 100, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    renderer.render(painter)
    painter.end()
    assert image.pixelColor(12, 50) == QColor("#cd3e28")
    assert image.pixelColor(35, 50).alpha() == 0
    assert image.pixelColor(75, 50).alpha() == 0
    canvas = QImage(image.size(), image.format())
    canvas.fill(QColor(background))
    painter = QPainter(canvas)
    painter.drawImage(0, 0, image)
    painter.end()
    assert canvas.pixelColor(35, 50) == QColor(background)
    assert canvas.pixelColor(75, 50) == QColor(background)


@pytest.mark.serial
def test_swiss_brand_shell_and_routes(qtbot, monkeypatch) -> None:
    expected_brand_dir = (PROJECT_ROOT / "resources" / "branding").resolve()
    assert APP_ICON_PATH.resolve().is_relative_to(expected_brand_dir)
    svg = APP_ICON_PATH.read_text(encoding="utf-8")
    assert "VideoRepublishForge" in svg

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()

    assert isinstance(window, QMainWindow)
    assert window.windowTitle() == "VideoRepublishForge"
    assert not (window.windowFlags() & Qt.FramelessWindowHint)
    for size in (16, 32, 64):
        pixmap = window.windowIcon().pixmap(size, size)
        assert not pixmap.isNull()

    assert window.navigationInterface.width() >= 176
    header = window.navigationInterface.brand_header
    assert header.minimumHeight() == 88
    qtbot.waitUntil(lambda: header.width() > 0 and header.height() >= 88)
    assert header.height() >= max(88, header.minimumSizeHint().height())
    assert header.findChild(QLabel, "swissBrandCaption") is None
    assert all(label.text() != "字幕 · 视频 · 投稿" for label in header.findChildren(QLabel))
    brand_labels = header.findChildren(QLabel, "swissBrandName")
    assert brand_labels == []
    logo = header.findChild(QLabel, "swissBrandIcon")
    assert logo is not None
    assert logo.size() == QSize(32, 32)
    logo_rect = QRect(logo.mapTo(header, QPoint(0, 0)), logo.size())
    assert header.rect().contains(logo_rect)
    routes = [
        window.stackedWidget.widget(index).objectName()
        for index in range(window.stackedWidget.count())
    ]
    assert routes == [
        "translationWorkspaceInterface",
        "whisperTranscribeInterface",
        "onlineVideoInterface",
        "videoSubmissionInterface",
        "settingsInterface",
    ]

    assert window.findChild(QWidget, "swissPageHeader") is None
    assert not hasattr(window, "page_title_label")
    assert window.page_container.layout().count() == 1
    assert window.page_container.layout().itemAt(0).widget() is window.stackedWidget
    pages = {
        window.stackedWidget.widget(index).objectName(): window.stackedWidget.widget(index)
        for index in range(window.stackedWidget.count())
    }
    for route in routes:
        window.navigationInterface.widget(route).click()
        qtbot.waitUntil(lambda route=route: window.stackedWidget.currentWidget() is pages[route])
        assert window.navigationInterface.widget(route).isSelected

    theme_calls: list[bool] = []
    monkeypatch.setattr("gui.main_window.toggle_theme", lambda: theme_calls.append(True))
    current_page = window.stackedWidget.currentWidget()
    window.theme_toggle_button.click()
    assert theme_calls == [True]
    assert window.stackedWidget.currentWidget() is current_page
    assert len(window.navigationInterface.items) == 5
