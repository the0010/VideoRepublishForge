from __future__ import annotations

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QScrollArea, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition

from gui.components import opencode_cli_card as card_module
from gui.pages.components_settings_page import ComponentsSettingsPage


pytestmark = pytest.mark.serial


@pytest.mark.parametrize("width", [480, 700, 1100])
def test_opencode_card_is_in_external_tools_with_horizontal_actions(qtbot, width):
    scroll = QScrollArea()
    qtbot.addWidget(scroll)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    page = ComponentsSettingsPage(scroll, resolver=object(), defer_build=True)
    scroll.setWidget(page)
    page.build_chunk("tools")
    scroll.resize(width, 700)
    scroll.show()
    QApplication.processEvents()
    try:
        card = page.opencode_cli_card
        assert card.parentWidget().titleLabel.text() == "外部工具"
        assert page._body_layout.indexOf(card) == -1
        assert card.width() <= scroll.viewport().width()
        buttons = [card.install_button, card.select_button, card.folder_button, card.check_button]
        assert len({button.geometry().center().y() for button in buttons}) == 1
        for previous, following in zip(buttons, buttons[1:]):
            assert following.x() - previous.geometry().right() - 1 == 8
        for button in buttons:
            assert card.rect().contains(button.geometry())
        assert card.width() - buttons[-1].geometry().right() - 1 == 16
        assert not card.contentLabel.isHidden()
        assert card.titleLabel.width() >= card.titleLabel.fontMetrics().horizontalAdvance("OpenCode")
        assert card.contentLabel.height() >= card.contentLabel.heightForWidth(card.contentLabel.width())
        assert card.check_button.text() == "检查"
    finally:
        page.shutdown()


@pytest.mark.parametrize("failure", [False, True])
def test_check_reports_result_and_can_be_repeated(qtbot, monkeypatch, tmp_path, failure):
    monkeypatch.setattr(card_module, "OPENCODE_CLI_PATH", tmp_path / "missing.exe")
    calls = []
    notifications = []

    def version(_client):
        calls.append(True)
        if failure:
            raise RuntimeError("synthetic failure")
        return "2.0.32"

    monkeypatch.setattr(card_module.OpenCodeCLIClient, "version", version)
    level = "error" if failure else "success"
    monkeypatch.setattr(card_module.InfoBar, level, lambda **kwargs: notifications.append(kwargs))
    host = QWidget()
    qtbot.addWidget(host)
    card = card_module.OpenCodeCLICard(host)
    try:
        for _ in range(2):
            card.check_button.click()
            assert not card.check_button.isEnabled()
            assert "正在检查" in card.contentLabel.text()
            assert not card.contentLabel.isHidden()
            qtbot.waitUntil(lambda: card._worker is None, timeout=5000)
            assert card.check_button.isEnabled() and card.select_button.isEnabled()
            assert card.install_button.isEnabled()
        assert len(calls) == len(notifications) == 2
        result = notifications[-1]
        assert result["position"] == InfoBarPosition.TOP_RIGHT
        assert result["parent"] is host
        expected = "检查失败" if failure else "已就绪 · v2.0.32"
        assert expected in result["content"] and expected in card.contentLabel.text()
    finally:
        card.shutdown()


def test_result_popup_is_visible_at_top_right(qtbot):
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(1000, 500)
    card = card_module.OpenCodeCLICard(host)
    card.resize(900, 90)
    host.show()
    card._show_result("success", "已就绪 · v2.0.32")
    QApplication.processEvents()
    bars = host.findChildren(InfoBar)
    assert len(bars) == 1
    bar = bars[0]
    assert bar.isVisible()
    assert bar.position == InfoBarPosition.TOP_RIGHT
    qtbot.waitUntil(lambda: bar.geometry().right() >= host.width() - 30, timeout=1000)
    bar.close()
