"""Short directional page transitions with a stationary window background."""

from __future__ import annotations

from PyQt5 import sip
from PyQt5.QtCore import (
    QEasingCurve, QPoint, QPointF, QPropertyAnimation, Qt, pyqtProperty, pyqtSignal,
)
from PyQt5.QtGui import QPainter, QPixmap, QRegion
from PyQt5.QtWidgets import (
    QAbstractScrollArea, QApplication, QFrame, QHBoxLayout, QStackedWidget, QWidget,
)

from qfluentwidgets.window.stacked_widget import StackedWidget


class _PageTransitionLayer(QWidget):
    """Animate cached page pixels, without effects or relayout on live controls."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.outgoing = QPixmap()
        self.incoming = QPixmap()
        self.direction = 1
        self._progress = 0.0
        self._motion_curve = QEasingCurve(QEasingCurve.OutCubic)
        self._fade_curve = QEasingCurve(QEasingCurve.InOutSine)
        self.hide()

    @pyqtProperty(float)
    def progress(self):
        return self._progress

    @progress.setter
    def progress(self, value):
        self._progress = value
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        progress = self._progress
        motion = self._motion_curve.valueForProgress(progress)
        # The old page leaves early, so text from different pages only overlaps
        # briefly. The new page settles gently over a short travel distance.
        painter.setOpacity(1 - self._fade_curve.valueForProgress(min(1.0, progress / 0.38)))
        painter.drawPixmap(QPointF(0, -self.direction * 10 * motion), self.outgoing)
        painter.setOpacity(self._fade_curve.valueForProgress(min(1.0, progress / 0.85)))
        painter.drawPixmap(QPointF(0, self.direction * 22 * (1 - motion)), self.incoming)

    def clear(self):
        self.hide()
        self.outgoing = QPixmap()
        self.incoming = QPixmap()


class _DirectionalTransitionView(QStackedWidget):
    aniStart = pyqtSignal()
    aniFinished = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.isAnimationEnabled = True
        self._layer = _PageTransitionLayer(self)
        self._ani = QPropertyAnimation(self._layer, b"progress", self)
        self._ani.setStartValue(0.0)
        self._ani.setEndValue(1.0)
        self._ani.setEasingCurve(QEasingCurve.Linear)
        self._ani.finished.connect(self._complete_transition)
        self._transition_active = False
        self._restore_focus = None

    def _snapshot(self, widget):
        dpr = self.devicePixelRatioF()
        pixmap = QPixmap(round(widget.width() * dpr), round(widget.height() * dpr))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.transparent)
        # Exclude palette autofill/ancestor wallpaper, retaining page and child
        # paint events. Translucent cards stay over a stationary background.
        widget.render(pixmap, QPoint(), QRegion(), QWidget.DrawChildren)
        return pixmap

    def _complete_transition(self):
        if not self._transition_active:
            return
        self._transition_active = False
        self._layer.clear()
        current = self.currentWidget()
        if current is not None:
            current.show()
        focus = self._restore_focus
        self._restore_focus = None
        if (focus is not None and not sip.isdeleted(focus) and focus.isVisible()
                and QApplication.focusWidget() is None):
            focus.setFocus(Qt.OtherFocusReason)
        self.aniFinished.emit()

    def _finish_transition(self):
        self._ani.stop()
        self._complete_transition()

    def setAnimationEnabled(self, isEnabled: bool):
        if not isEnabled:
            self._finish_transition()
        self.isAnimationEnabled = isEnabled

    def setCurrentIndex(
        self, index: int, needPopOut: bool = False,
        showNextWidgetDirectly: bool = True, duration: int = 260,
        easingCurve=QEasingCurve.OutCubic,
    ):
        if index < 0 or index >= self.count() or index == self.currentIndex():
            return
        previous_index = self.currentIndex()
        animate = self.isVisible() and self.isAnimationEnabled and duration > 0
        # Retarget from the visible blended frame, avoiding a jump to the previous
        # destination when navigation changes before the animation completes.
        outgoing = QPixmap()
        if animate and self.currentWidget() is not None:
            outgoing = self._snapshot(self._layer if self._transition_active else self.currentWidget())
        self._finish_transition()
        QStackedWidget.setCurrentIndex(self, index)
        if not animate or outgoing.isNull():
            return
        incoming = self.currentWidget()
        incoming.setGeometry(self.contentsRect())
        incoming.ensurePolished()
        if incoming.layout() is not None:
            incoming.layout().activate()
        self._layer.setGeometry(self.contentsRect())
        self._layer.outgoing = outgoing
        self._layer.incoming = self._snapshot(incoming)
        self._layer.direction = 1 if index > previous_index else -1
        self._layer._motion_curve = QEasingCurve(easingCurve)
        self._layer.progress = 0.0
        focus = QApplication.focusWidget()
        self._restore_focus = focus if focus is not None and incoming.isAncestorOf(focus) else None
        incoming.hide()
        self._transition_active = True
        self._layer.show()
        self._layer.raise_()
        self._ani.setDuration(duration)
        self._ani.start()
        self.aniStart.emit()

    def setCurrentWidget(self, widget, *args, **kwargs):
        self.setCurrentIndex(self.indexOf(widget), *args, **kwargs)

    def removeWidget(self, widget):
        if self.indexOf(widget) >= 0:
            self._finish_transition()
            super().removeWidget(widget)

    def resizeEvent(self, event):
        self._finish_transition()
        super().resizeEvent(event)

    def hideEvent(self, event):
        self._finish_transition()
        super().hideEvent(event)


class DirectionalStackedWidget(StackedWidget):
    """StackedWidget-compatible shell with upward/downward page transitions."""

    def __init__(self, parent=None):
        QFrame.__init__(self, parent=parent)
        self.hBoxLayout = QHBoxLayout(self)
        self.view = _DirectionalTransitionView(self)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.addWidget(self.view)
        self.view.currentChanged.connect(self.currentChanged)
        self.setAttribute(Qt.WA_StyledBackground)

    def setCurrentWidget(self, widget, popOut=True):
        index = self.indexOf(widget)
        if index < 0 or index == self.currentIndex():
            return
        if isinstance(widget, QAbstractScrollArea):
            widget.verticalScrollBar().setValue(0)
        self.view.setCurrentIndex(index)

    def setCurrentIndex(self, index, popOut=True):
        if 0 <= index < self.count():
            self.setCurrentWidget(self.widget(index), popOut)

    def finishTransition(self):
        """Reveal live controls before changing their theme or background."""
        self.view._finish_transition()
