"""Speech row wording and painting do not require a window or a global theme."""

import pytest
from PyQt5.QtCore import QRect, Qt
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtWidgets import QListWidgetItem, QStyle, QStyleOptionViewItem

from gui.components import transcription_input_list as rows
from gui.design_tokens import PANE_ROW_HEIGHT, swiss_colors


@pytest.mark.parametrize("state,label", [
    ("pending", "待转录"), ("queued", "排队中"), ("running", "转录中"),
    ("done", "已完成"), ("failed", "失败"), ("stopped", "已停止"),
    ("unrecognized", "待转录"),
])
def test_state_labels(state, label):
    assert rows.state_label(state, text_task=False, progress=None) == label


def test_text_state_and_running_progress_labels():
    assert rows.state_label("pending", text_task=True, progress=None) == "待生成字幕"
    assert rows.state_label("running", text_task=True, progress=42) == "生成时间中 42%"
    assert rows.state_label("running", text_task=False, progress=0) == "转录中 0%"
    assert rows.state_label("done", text_task=True, progress=100) == "已完成"


@pytest.mark.parametrize("dark", [False, True])
def test_delegate_paints_current_and_multiple_selection(qtbot, monkeypatch, dark):
    # Local color substitution avoids changing the application's global theme.
    monkeypatch.setattr(rows, "swiss_colors", lambda: swiss_colors(dark))
    monkeypatch.setattr(rows, "isDarkTheme", lambda: dark)
    view = rows.TranscriptionInputList()
    qtbot.addWidget(view)
    for number in range(2):
        item = QListWidgetItem(f"clip-{number}.mp4")
        item.setData(Qt.UserRole, f"C:/synthetic/clip-{number}.mp4")
        item.setData(rows.PRESENTATION_ROLE, {"state": "running", "progress": 42})
        view.addItem(item)
    view.setCurrentRow(0)
    image = QImage(280, 120, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    try:
        for number in range(2):
            option = QStyleOptionViewItem()
            option.rect = QRect(0, number * 56, 280, 56)
            option.font = view.font()
            option.widget = view
            option.state = QStyle.State_Enabled | QStyle.State_Selected | QStyle.State_HasFocus
            index = view.model().index(number, 0)
            assert view.itemDelegate().sizeHint(option, index).height() == PANE_ROW_HEIGHT + 4
            view.itemDelegate().paint(painter, option, index)
    finally:
        painter.end()
    assert any(image.pixelColor(6, y).alpha() for y in range(120))
