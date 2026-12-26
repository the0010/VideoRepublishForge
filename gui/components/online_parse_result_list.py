"""Left-pane rows for the online video page.

``OnlineParseResultList`` mirrors the page's hidden parse-results combo, and
``OnlineTaskFilterList`` mirrors its hidden download-state filter combo. The
combos stay the only data sources; these lists display their entries and
forward the user's choice back to them.
"""

from __future__ import annotations

from PyQt5.QtCore import QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter
from PyQt5.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from gui.components.workspace_shell import paint_pane_row_background
from gui.design_tokens import PANE_ROW_HEIGHT, PANE_ROW_RADIUS, swiss_colors


_RESULT_ID_ROLE = Qt.UserRole
_META_ROLE = Qt.UserRole + 1
_COUNT_ROLE = Qt.UserRole + 2
#: 状态筛选行比对象行矮：只有一行文字和右侧数量。
FILTER_ROW_HEIGHT = 34


def _paint_row_base(delegate, painter, option, index) -> QRectF:
    rect = QRectF(option.rect).adjusted(4, 1, -4, -1)
    view = delegate.parent()
    paint_pane_row_background(
        painter, rect, active=index == view.currentIndex(),
        hovered=bool(option.state & QStyle.State_MouseOver),
        focused=bool(option.state & QStyle.State_HasFocus),
    )
    return rect


class _ResultRowDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, PANE_ROW_HEIGHT)

    def paint(self, painter, option, index):
        colors = swiss_colors()
        painter.save()
        _paint_row_base(self, painter, option, index)
        bounds = option.rect.adjusted(14, 6, -12, -6)
        font = QFont(option.font)
        font.setPixelSize(13)
        font.setWeight(QFont.Medium)
        painter.setFont(font)
        painter.setPen(QColor(colors.text))
        title_rect = QRect(bounds.left(), bounds.top(), bounds.width(), 20)
        painter.drawText(title_rect, Qt.AlignVCenter, QFontMetrics(font).elidedText(
            str(index.data(Qt.DisplayRole) or ""), Qt.ElideRight, title_rect.width()))
        font.setPixelSize(12)
        font.setWeight(QFont.Normal)
        painter.setFont(font)
        painter.setPen(QColor(colors.muted))
        meta_rect = QRect(bounds.left(), bounds.top() + 21, bounds.width(), 18)
        painter.drawText(meta_rect, Qt.AlignVCenter, QFontMetrics(font).elidedText(
            str(index.data(_META_ROLE) or ""), Qt.ElideRight, meta_rect.width()))
        painter.restore()


class _FilterRowDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, FILTER_ROW_HEIGHT)

    def paint(self, painter, option, index):
        colors = swiss_colors()
        painter.save()
        _paint_row_base(self, painter, option, index)
        bounds = option.rect.adjusted(14, 0, -12, 0)
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        count = str(index.data(_COUNT_ROLE) or 0)
        count_width = QFontMetrics(font).horizontalAdvance(count) + 4
        count_rect = QRect(bounds.right() - count_width, bounds.top(), count_width, bounds.height())
        painter.setPen(QColor(colors.muted))
        painter.drawText(count_rect, Qt.AlignRight | Qt.AlignVCenter, count)
        font.setPixelSize(13)
        painter.setFont(font)
        painter.setPen(QColor(colors.text))
        label_rect = QRect(bounds.left(), bounds.top(),
                           max(0, count_rect.left() - bounds.left() - 8), bounds.height())
        painter.drawText(label_rect, Qt.AlignVCenter, QFontMetrics(font).elidedText(
            str(index.data(Qt.DisplayRole) or ""), Qt.ElideRight, label_rect.width()))
        painter.restore()


class _PaneListWidget(QListWidget):
    """Frameless pane list with an optional one-line empty hint."""

    def __init__(self, empty_text: str = "", parent=None) -> None:
        super().__init__(parent)
        self._empty_text = empty_text
        self.setFrameShape(QListWidget.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setUniformItemSizes(True)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count() or not self._empty_text:
            return
        painter = QPainter(self.viewport())
        font = QFont(self.font())
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(swiss_colors().muted))
        rect = self.viewport().rect().adjusted(12, 12, -12, -12)
        painter.drawText(rect, Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap, self._empty_text)
        painter.end()


def _pane_heading(text: str, count: QLabel) -> QWidget:
    heading = QWidget()
    layout = QHBoxLayout(heading)
    layout.setContentsMargins(10, 8, 10, 6)
    title = QLabel(text)
    title.setStyleSheet("font-size: 13px; font-weight: 600;")
    layout.addWidget(title)
    count.setProperty("muted", True)
    layout.addWidget(count, 1)
    return heading


class OnlineParseResultList(QWidget):
    """Titled list of parse results; ``set_current`` never emits."""

    resultActivated = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.count_label = QLabel("")
        layout.addWidget(_pane_heading("解析结果", self.count_label))
        self.list_widget = _PaneListWidget("解析后的视频显示在这里")
        self.list_widget.setObjectName("onlineParseResultList")
        self.list_widget.setAccessibleName("解析结果列表")
        self.list_widget.setItemDelegate(_ResultRowDelegate(self.list_widget))
        self.list_widget.currentItemChanged.connect(self._current_changed)
        self.list_widget.itemClicked.connect(self._emit_item)
        self.list_widget.itemActivated.connect(self._emit_item)
        layout.addWidget(self.list_widget, 1)
        self._updating = False

    def result_ids(self) -> tuple[str, ...]:
        return tuple(str(self.list_widget.item(row).data(_RESULT_ID_ROLE))
                     for row in range(self.list_widget.count()))

    def current_result_id(self) -> str | None:
        item = self.list_widget.currentItem()
        return str(item.data(_RESULT_ID_ROLE)) if item is not None else None

    def set_entries(self, entries) -> None:
        """Replace the rows with ``(result_id, title, meta)`` entries."""
        current = self.current_result_id()
        self._updating = True
        try:
            self.list_widget.clear()
            for result_id, title, meta in entries:
                item = QListWidgetItem(title)
                item.setData(_RESULT_ID_ROLE, result_id)
                item.setData(_META_ROLE, meta)
                item.setToolTip(f"{title}\n{meta}" if meta else title)
                self.list_widget.addItem(item)
        finally:
            self._updating = False
        count = len(entries)
        self.count_label.setText(f"{count} 个" if count else "")
        self.set_current(current)

    def set_current(self, result_id: str | None) -> None:
        self._updating = True
        try:
            for row in range(self.list_widget.count()):
                if self.list_widget.item(row).data(_RESULT_ID_ROLE) == result_id:
                    self.list_widget.setCurrentRow(row)
                    break
            else:
                self.list_widget.setCurrentRow(-1)
        finally:
            self._updating = False
        self.list_widget.viewport().update()

    def _current_changed(self, current, _previous) -> None:
        if not self._updating and current is not None:
            self.resultActivated.emit(str(current.data(_RESULT_ID_ROLE)))

    def _emit_item(self, item) -> None:
        if not self._updating and item is not None:
            self.resultActivated.emit(str(item.data(_RESULT_ID_ROLE)))


class OnlineTaskFilterList(QWidget):
    """Titled state filter rows with counts; ``set_current_row`` never emits."""

    rowActivated = pyqtSignal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.count_label = QLabel("")
        layout.addWidget(_pane_heading("状态", self.count_label))
        self.list_widget = _PaneListWidget()
        self.list_widget.setObjectName("onlineTaskFilterList")
        self.list_widget.setAccessibleName("下载任务状态筛选")
        self.list_widget.setItemDelegate(_FilterRowDelegate(self.list_widget))
        self.list_widget.currentRowChanged.connect(self._row_changed)
        self.list_widget.itemClicked.connect(self._emit_item)
        self.list_widget.itemActivated.connect(self._emit_item)
        layout.addWidget(self.list_widget, 1)
        self._updating = False

    def set_labels(self, labels) -> None:
        self._updating = True
        try:
            self.list_widget.clear()
            for label in labels:
                item = QListWidgetItem(label)
                item.setData(_COUNT_ROLE, 0)
                self.list_widget.addItem(item)
        finally:
            self._updating = False

    def set_counts(self, counts) -> None:
        for row, count in enumerate(counts):
            item = self.list_widget.item(row)
            if item is not None:
                item.setData(_COUNT_ROLE, int(count))
                item.setToolTip(f"{item.text()}：{int(count)} 项")
        self.list_widget.viewport().update()

    def count_at(self, row: int) -> int:
        item = self.list_widget.item(row)
        return int(item.data(_COUNT_ROLE) or 0) if item is not None else 0

    def set_current_row(self, row: int) -> None:
        self._updating = True
        try:
            self.list_widget.setCurrentRow(row)
        finally:
            self._updating = False

    def _row_changed(self, row: int) -> None:
        if not self._updating and row >= 0:
            self.rowActivated.emit(row)

    def _emit_item(self, item) -> None:
        if not self._updating and item is not None:
            self.rowActivated.emit(self.list_widget.row(item))
