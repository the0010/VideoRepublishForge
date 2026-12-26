"""Widgets that keep long dynamic text from setting their parent's width."""

from __future__ import annotations

from PyQt5.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PyQt5.QtGui import QPainter
from PyQt5.QtWidgets import (
    QLabel,
    QLayout,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QSizePolicy,
    QWidgetItem,
)
from qfluentwidgets import ComboBox, PushButton, isDarkTheme
from qfluentwidgets.common.icon import FluentIcon


_MAX_HINT_WIDTH = 240


class ResponsiveComboBox(ComboBox):
    """A Fluent combo box whose displayed text is elided at paint time."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setToolTip(self.text())

    def setText(self, text: str) -> None:
        # The displayed value stays complete for currentText/itemText and signal
        # consumers.  Only paintEvent substitutes an elided option string.
        super().setText(text)
        self.setToolTip(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(min(hint.width(), _MAX_HINT_WIDTH), hint.height())

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, max(hint.height(), self.sizeHint().height()))

    def paintEvent(self, event) -> None:
        option = QStyleOptionButton()
        self.initStyleOption(option)

        contents = self.style().subElementRect(
            QStyle.SE_PushButtonContents, option, self
        )
        # qfluentwidgets paints its chevron at width - 22, so keep that region
        # clear when calculating the text displayed by the push-button style.
        text_rect = contents.adjusted(0, 0, -26, 0)
        option.text = self.fontMetrics().elidedText(
            option.text, Qt.ElideRight, max(0, text_rect.width())
        )

        painter = QStylePainter(self)
        painter.drawControl(QStyle.CE_PushButton, option)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if self.isHover:
            painter.setOpacity(0.8)
        elif self.isPressed:
            painter.setOpacity(0.7)
        arrow = QRectF(
            self.width() - 22,
            self.height() / 2 - 5 + self.arrowAni.y,
            10,
            10,
        )
        if isDarkTheme():
            FluentIcon.ARROW_DOWN.render(painter, arrow)
        else:
            FluentIcon.ARROW_DOWN.render(painter, arrow, fill="#646464")
        painter.restore()


class RecommendationButton(PushButton):
    """A no-icon recommendation button with a capped, elided visual label."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setText(text)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().invalidate()
            parent.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(min(hint.width(), _MAX_HINT_WIDTH), hint.height())

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, max(hint.height(), self.sizeHint().height()))

    def paintEvent(self, event) -> None:
        option = QStyleOptionButton()
        self.initStyleOption(option)
        contents = self.style().subElementRect(
            QStyle.SE_PushButtonContents, option, self
        )
        option.text = self.fontMetrics().elidedText(
            option.text, Qt.ElideRight, max(0, contents.width())
        )
        painter = QStylePainter(self)
        painter.drawControl(QStyle.CE_PushButton, option)


class ElidingLabel(QLabel):
    """A single-line label that retains complete text while painting an ellipsis."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(min(hint.width(), _MAX_HINT_WIDTH), hint.height())

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def paintEvent(self, event) -> None:
        rect = self.contentsRect().adjusted(
            self.margin(), self.margin(), -self.margin(), -self.margin()
        )
        text = self.fontMetrics().elidedText(
            self.text(), Qt.ElideRight, max(0, rect.width())
        )
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter,
            rect,
            self.alignment() | Qt.TextSingleLine,
            self.palette(),
            self.isEnabled(),
            text,
            self.foregroundRole(),
        )


class ResponsiveFlowLayout(QLayout):
    """Wrap child widgets while keeping height-for-width accurate when hidden.

    ``FlowLayout`` in Fluent 1.11.2 bases wrapping on size hints but reports only
    the largest child's size as its minimum hint.  This small layout reports a
    useful natural one-row hint, computes wrapped height for the assigned width,
    and skips only explicitly hidden widgets (children of a not-yet-shown parent
    still contribute to the layout).
    """

    def __init__(
        self,
        parent=None,
        *,
        horizontal_spacing: int = 8,
        vertical_spacing: int = 6,
    ) -> None:
        super().__init__(parent)
        self._items = []
        self._horizontal_spacing = max(0, int(horizontal_spacing))
        self._vertical_spacing = max(0, int(vertical_spacing))

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, max(0, width), 0), False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, True)

    @staticmethod
    def _item_width(item) -> int:
        """Natural width of ``item``, including widgets that ignore their hint.

        ``QWidgetItem.sizeHint()`` reports width 0 for an ``Ignored`` horizontal
        policy (``ResponsiveComboBox``, ``ElidingLabel``), which would let the
        next item land on top of a widget that still paints at its own minimum
        or hint width.  Such widgets contribute the larger of their own hint
        and explicit minimum width instead.
        """
        width = item.sizeHint().width()
        widget = item.widget()
        if widget is not None and widget.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored:
            width = max(width, widget.sizeHint().width(), widget.minimumWidth())
            width = min(width, widget.maximumWidth())
        return width

    def _item_size(self, item, available: int | None = None) -> QSize:
        hint = item.sizeHint()
        width = self._item_width(item)
        widget = item.widget()
        if (
            available is not None
            and widget is not None
            and widget.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
        ):
            # A shrinkable item may use at most the row; it wraps to its own row
            # first rather than being laid out past the right edge.
            width = min(width, max(0, available))
        return QSize(width, hint.height())

    def sizeHint(self) -> QSize:
        items = self._visible_items()
        if not items:
            return self.minimumSize()
        margins = self.contentsMargins()
        width = sum(self._item_width(item) for item in items)
        width += self._horizontal_spacing * max(0, len(items) - 1)
        height = max(item.sizeHint().height() for item in items)
        return QSize(
            width + margins.left() + margins.right(),
            height + margins.top() + margins.bottom(),
        )

    def minimumSize(self) -> QSize:
        items = self._visible_items()
        margins = self.contentsMargins()
        width = max((item.minimumSize().width() for item in items), default=0)
        height = max((item.minimumSize().height() for item in items), default=0)
        return QSize(
            width + margins.left() + margins.right(),
            height + margins.top() + margins.bottom(),
        )

    def _visible_items(self):
        return [
            item
            for item in self._items
            if item.widget() is None or not item.widget().isHidden()
        ]

    def _do_layout(self, rect: QRect, move: bool) -> int:
        margins = self.contentsMargins()
        left = rect.x() + margins.left()
        right = rect.x() + rect.width() - margins.right()
        x = left
        y = rect.y() + margins.top()
        row_height = 0
        items = self._visible_items()

        for item in items:
            hint = self._item_size(item, right - left)
            next_x = x + hint.width()
            if row_height and next_x > right:
                x = left
                y += row_height + self._vertical_spacing
                next_x = x + hint.width()
                row_height = 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x + self._horizontal_spacing
            row_height = max(row_height, hint.height())

        if not items:
            return margins.top() + margins.bottom()
        return y + row_height + margins.bottom() - rect.y()
