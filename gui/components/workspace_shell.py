"""Explorer-style workspace pieces shared by the main pages.

A page lays out a left pane and its content on one :class:`WorkspaceSurface`
(the single foreground layer), separates regions with :class:`Divider`, and
puts a :class:`StatusProgressBar` along the top edge of its status bar. In
narrow windows the left pane moves into a :class:`PaneDrawer` overlay.
Everything inside the surface stays transparent so the user's surface opacity
is applied exactly once.
"""

from __future__ import annotations

from PyQt5.QtCore import QEvent, QPoint, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QFrame,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from gui.design_tokens import (
    PANE_ROW_RADIUS,
    STATUS_BAR_PROGRESS_HEIGHT,
    WORKSPACE_SURFACE_RADIUS,
    swiss_colors,
)
from gui.theme_surfaces import control_color, surface_color


class WorkspaceSurface(QFrame):
    """The page's single foreground layer.

    One rounded fill, with the left pane's area in the sidebar tone of the same
    surface opacity, and a 1 px outline. Everything inside stays transparent so
    the surface opacity is applied exactly once.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("swissSurface", True)
        self._file_pane = None

    def set_file_pane(self, pane: QWidget | None) -> None:
        """Paint the docked pane's area in the sidebar tone; None when it is in the drawer."""
        if self._file_pane is not None:
            self._file_pane.removeEventFilter(self)
        self._file_pane = pane
        if pane is not None:
            pane.installEventFilter(self)
        self.update()

    def eventFilter(self, watched, event):
        if watched is self._file_pane and event.type() in (
            QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.Hide,
        ):
            self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        outline = QPainterPath()
        outline.addRoundedRect(rect, WORKSPACE_SURFACE_RADIUS, WORKSPACE_SURFACE_RADIUS)
        content = outline
        pane = self._file_pane
        if pane is not None and pane.isVisible():
            origin = pane.mapTo(self, QPoint(0, 0))
            pane_area = QPainterPath()
            pane_area.addRect(QRectF(
                0, origin.y(), origin.x() + pane.width(), pane.height(),
            ))
            painter.fillPath(outline.intersected(pane_area),
                             surface_color(self, role="sidebar"))
            content = outline.subtracted(pane_area)
        painter.fillPath(content, surface_color(self))
        painter.setPen(QPen(QColor(swiss_colors().line), 1))
        painter.drawPath(outline)
        painter.end()


class PaneDrawer(QFrame):
    """The left pane as an overlay over the content area in narrow windows.

    It is a temporary layer over the translucent content, like a popup, so it
    paints an opaque sidebar fill instead of stacking a second surface opacity.
    """

    closeRequested = pyqtSignal()

    def __init__(self, parent=None, *, accessible_name: str = "") -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 1, 0)
        layout.setSpacing(0)
        if accessible_name:
            self.setAccessibleName(accessible_name)

    def keyPressEvent(self, event) -> None:
        # Lists and search boxes leave Escape unhandled, so it arrives here.
        if event.key() == Qt.Key_Escape and not event.modifiers():
            self.closeRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def set_pane(self, pane: QWidget) -> None:
        self.layout().addWidget(pane)
        pane.show()

    def paintEvent(self, event) -> None:
        colors = swiss_colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect())
        # Only the top-left corner follows the workspace's rounded outline.
        radius = WORKSPACE_SURFACE_RADIUS - 1
        shape = QPainterPath()
        shape.addRoundedRect(rect, radius, radius)
        square = QPainterPath()
        square.addRect(rect.adjusted(radius, 0, 0, 0))
        square.addRect(rect.adjusted(0, radius, 0, 0))
        painter.fillPath(shape.united(square), QColor(colors.sidebar))
        painter.fillRect(QRectF(rect.right(), rect.top(), 1, rect.height()), QColor(colors.line))
        painter.end()


class PillButton(QPushButton):
    """A compact rounded button with a menu arrow, painted from theme colors."""

    _HEIGHT = 26
    _RADIUS = 7

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 38, self._HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.updateGeometry()

    def paintEvent(self, event) -> None:
        colors = swiss_colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self.isDown():
            fill = control_color(self, role="selected")
        elif self.underMouse():
            fill = control_color(self, role="hover")
        else:
            fill = control_color(self, role="soft")
        painter.setPen(QPen(QColor(colors.accent if self.hasFocus() else colors.line), 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, self._RADIUS, self._RADIUS)
        painter.setPen(QColor(colors.text if self.isEnabled() else colors.muted))
        text_rect = QRectF(rect.left() + 12, rect.top(), rect.width() - 34, rect.height())
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, self.text())
        arrow = QPainterPath()
        center_x, center_y = rect.right() - 13, rect.center().y()
        arrow.moveTo(center_x - 3.5, center_y - 1.5)
        arrow.lineTo(center_x, center_y + 2)
        arrow.lineTo(center_x + 3.5, center_y - 1.5)
        pen = QPen(QColor(colors.muted), 1.4)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(arrow)
        painter.end()


class Divider(QWidget):
    """A 1 px horizontal line in the shared line color."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedHeight(1)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(swiss_colors().line))
        painter.end()


class StatusProgressBar(QProgressBar):
    """Run progress drawn as a thin line along the status bar's top edge."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setTextVisible(False)
        self.setRange(0, 100)
        self.setValue(0)
        self.setFixedHeight(STATUS_BAR_PROGRESS_HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def paintEvent(self, event) -> None:
        colors = swiss_colors()
        painter = QPainter(self)
        painter.fillRect(0, 0, self.width(), 1, QColor(colors.line))
        span = self.maximum() - self.minimum()
        if span > 0 and self.value() > self.minimum():
            fraction = (self.value() - self.minimum()) / span
            painter.fillRect(0, 0, round(self.width() * fraction), self.height(),
                             QColor(colors.accent))
        painter.end()


def paint_pane_row_background(
    painter: QPainter,
    rect: QRectF,
    *,
    active: bool,
    hovered: bool,
    focused: bool,
) -> None:
    """Paint a left-pane row: selected fill with a 3 px accent bar, hover, focus ring.

    The active row, hover and keyboard focus are drawn separately so each state
    stays visible on its own. Callers paint the row's text afterwards.
    """
    colors = swiss_colors()
    device = painter.device()
    widget = device if isinstance(device, QWidget) else None
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    if active:
        painter.setPen(Qt.NoPen)
        painter.setBrush(control_color(widget, role="selected"))
        painter.drawRoundedRect(rect, PANE_ROW_RADIUS, PANE_ROW_RADIUS)
        painter.setBrush(QColor(colors.accent))
        bar_inset = min(9.0, max(0.0, (rect.height() - 12) / 2))
        painter.drawRoundedRect(
            QRectF(rect.left(), rect.top() + bar_inset, 3, rect.height() - bar_inset * 2),
            1.5, 1.5,
        )
    elif hovered:
        painter.setPen(Qt.NoPen)
        painter.setBrush(control_color(widget, role="hover"))
        painter.drawRoundedRect(rect, PANE_ROW_RADIUS, PANE_ROW_RADIUS)
    if focused:
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(colors.accent), 1))
        painter.drawRoundedRect(
            rect.adjusted(0.5, 0.5, -0.5, -0.5), PANE_ROW_RADIUS, PANE_ROW_RADIUS
        )
    painter.restore()
