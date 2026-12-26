from __future__ import annotations

import pytest
from PyQt5.QtCore import QAbstractAnimation, QPoint, Qt
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QLineEdit, QVBoxLayout, QWidget

from gui.directional_stacked_widget import DirectionalStackedWidget


pytestmark = pytest.mark.serial


def _make_stack(qtbot, initial_index=0, *, show=True):
    stack = DirectionalStackedWidget()
    qtbot.addWidget(stack)
    stack.resize(400, 300)
    pages = [QWidget() for _ in range(3)]
    for page in pages:
        stack.addWidget(page)
    stack.setCurrentIndex(initial_index)
    if show:
        stack.show()
        qtbot.waitExposed(stack)
    return stack, pages


def _assert_entrance(stack, index, direction):
    view = stack.view
    assert view.currentIndex() == index
    assert view._ani.state() == QAbstractAnimation.Running
    assert view._layer.direction == direction
    assert view._layer.isVisible()
    assert not view._layer.incoming.isNull()
    assert view._ani.startValue() == 0.0
    assert view._ani.endValue() == 1.0
    return view._ani


def _assert_settled(stack, pages, current_index):
    assert stack.currentIndex() == current_index
    assert stack.currentWidget() is pages[current_index]
    assert not stack.view._layer.isVisible()
    assert stack.view._layer.incoming.isNull()
    assert stack.view._layer.outgoing.isNull()
    for index, page in enumerate(pages):
        assert page.pos() == QPoint(0, 0)
        assert page.isVisible() == (index == current_index)


@pytest.mark.parametrize("source,target", [(0, 1), (1, 0), (0, 2), (2, 0)])
@pytest.mark.parametrize("pop_out", [True, False])
def test_entrance_direction_follows_page_order(qtbot, source, target, pop_out):
    stack, pages = _make_stack(qtbot, source)
    starts = QSignalSpy(stack.view.aniStart)
    changes = QSignalSpy(stack.currentChanged)

    stack.setCurrentWidget(pages[target], popOut=pop_out)

    animation = _assert_entrance(stack, target, 1 if target > source else -1)
    assert len(starts) == 1
    assert list(changes) == [[target]]
    qtbot.waitUntil(lambda: animation.state() == QAbstractAnimation.Stopped)
    _assert_settled(stack, pages, target)


def test_same_page_does_not_restart_a_running_entrance(qtbot):
    stack, pages = _make_stack(qtbot)
    starts = QSignalSpy(stack.view.aniStart)
    stack.setCurrentIndex(1)
    animation = _assert_entrance(stack, 1, 1)

    stack.setCurrentIndex(1, popOut=False)
    stack.setCurrentWidget(pages[1])
    stack.view.setCurrentWidget(pages[1], needPopOut=True)

    assert len(starts) == 1
    assert animation.state() == QAbstractAnimation.Running
    qtbot.waitUntil(lambda: animation.state() == QAbstractAnimation.Stopped)
    stack.setCurrentWidget(pages[1])
    assert len(starts) == 1
    _assert_settled(stack, pages, 1)


class _PaintedPage(QWidget):
    def __init__(self, color):
        super().__init__()
        self.color = QColor(color)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(40, 40, 180, 100, self.color)


def test_transition_fades_content_keeps_background_clear_and_retargets_visible_frame(qtbot):
    stack = DirectionalStackedWidget()
    qtbot.addWidget(stack)
    stack.resize(400, 300)
    pages = [_PaintedPage(color) for color in ("#ff0000", "#0000ff", "#00ff00")]
    for page in pages:
        stack.addWidget(page)
    stack.show()
    qtbot.waitExposed(stack)
    stack.setCurrentIndex(1)
    animation = _assert_entrance(stack, 1, 1)
    animation.pause()
    layer = stack.view._layer
    assert layer.incoming.toImage().pixelColor(300, 200).alpha() == 0
    assert layer.outgoing.toImage().pixelColor(300, 200).alpha() == 0
    animation.setCurrentTime(130)
    blended = stack.view._snapshot(layer).toImage()
    pixel = blended.pixelColor(100, 85)
    assert pixel.blue() > 240 and pixel.red() < 10
    assert 0 < pixel.alpha() < 255
    assert blended.pixelColor(300, 200).alpha() == 0
    assert all(page.pos() == QPoint() and page.graphicsEffect() is None for page in pages)

    stack.setCurrentIndex(2)
    assert stack.view._layer.outgoing.toImage() == blended
    stack.view._ani.setCurrentTime(stack.view._ani.duration())
    _assert_settled(stack, pages, 2)


@pytest.mark.parametrize("action", ["resize", "hide", "remove"])
def test_interrupted_transition_releases_snapshots_and_keeps_pages_usable(qtbot, action):
    stack, pages = _make_stack(qtbot)
    editor = QLineEdit(pages[1])
    layout = QVBoxLayout(pages[1])
    layout.addWidget(editor)
    editor.setText("preserve pending edit")
    stack.setCurrentIndex(1)
    _assert_entrance(stack, 1, 1)
    if action == "resize":
        stack.resize(500, 340)
    elif action == "hide":
        stack.hide()
        stack.show()
    else:
        stack.removeWidget(pages[0])
    qtbot.waitUntil(lambda: stack.view._ani.state() == QAbstractAnimation.Stopped)
    assert not stack.view._layer.isVisible()
    assert stack.view._layer.incoming.isNull()
    assert stack.currentWidget() is pages[1]
    assert editor.isVisible()
    assert editor.text() == "preserve pending edit"
    editor.setFocus(Qt.OtherFocusReason)
    qtbot.keyClicks(editor, "!")
    assert editor.text().endswith("!")


def test_rapid_direction_changes_settle_every_page_and_resize(qtbot):
    stack, pages = _make_stack(qtbot)
    starts = QSignalSpy(stack.view.aniStart)
    finishes = QSignalSpy(stack.view.aniFinished)
    changes = QSignalSpy(stack.currentChanged)

    for index, direction in [(1, 1), (2, 1), (0, -1), (2, 1)]:
        stack.setCurrentIndex(index)
        animation = _assert_entrance(stack, index, direction)
        for other_index, page in enumerate(pages):
            if other_index != index:
                assert page.pos() == QPoint(0, 0)
                assert not page.isVisible()

    assert len(starts) == 4
    assert len(finishes) == 3
    assert list(changes) == [[1], [2], [0], [2]]
    qtbot.waitUntil(lambda: animation.state() == QAbstractAnimation.Stopped)
    assert len(finishes) == 4
    _assert_settled(stack, pages, 2)

    stack.resize(620, 420)
    qtbot.waitUntil(lambda: pages[2].size() == stack.view.contentsRect().size())
    _assert_settled(stack, pages, 2)


def test_disabled_animation_settles_active_transition_and_switches_directly(qtbot):
    stack, pages = _make_stack(qtbot)
    starts = QSignalSpy(stack.view.aniStart)
    stack.setCurrentIndex(2)
    animation = _assert_entrance(stack, 2, 1)

    stack.setAnimationEnabled(False)

    assert not stack.isAnimationEnabled()
    assert animation.state() == QAbstractAnimation.Stopped
    _assert_settled(stack, pages, 2)
    stack.setCurrentWidget(pages[0], popOut=True)
    assert len(starts) == 1
    _assert_settled(stack, pages, 0)


def test_hidden_stack_switches_directly_and_visible_view_uses_direction(qtbot):
    stack, pages = _make_stack(qtbot, show=False)
    starts = QSignalSpy(stack.view.aniStart)
    stack.setCurrentIndex(2)
    assert stack.currentWidget() is pages[2]
    assert len(starts) == 0
    assert all(page.pos() == QPoint(0, 0) for page in pages)

    stack.show()
    qtbot.waitExposed(stack)
    stack.view.setCurrentWidget(pages[0], needPopOut=True)
    animation = _assert_entrance(stack, 0, -1)
    assert len(starts) == 1
    qtbot.waitUntil(lambda: animation.state() == QAbstractAnimation.Stopped)
    _assert_settled(stack, pages, 0)


def test_invalid_targets_leave_running_animation_and_current_page_intact(qtbot):
    stack, pages = _make_stack(qtbot)
    unregistered = QWidget()
    qtbot.addWidget(unregistered)
    starts = QSignalSpy(stack.view.aniStart)
    changes = QSignalSpy(stack.currentChanged)
    stack.setCurrentIndex(1)
    animation = _assert_entrance(stack, 1, 1)

    stack.setCurrentIndex(-1)
    stack.setCurrentIndex(stack.count())
    stack.setCurrentWidget(unregistered)
    stack.view.setCurrentIndex(-1)
    stack.view.setCurrentIndex(stack.count())
    stack.view.setCurrentWidget(unregistered)

    assert stack.currentWidget() is pages[1]
    assert animation.state() == QAbstractAnimation.Running
    assert len(starts) == 1
    assert list(changes) == [[1]]
    qtbot.waitUntil(lambda: animation.state() == QAbstractAnimation.Stopped)
    _assert_settled(stack, pages, 1)
