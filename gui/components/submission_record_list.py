"""The video submission page's record list (left pane).

One row per submission record: the title, and a muted second line with
「草稿」「失败任务」 or the video file name. The page keeps its hidden
``archive_selector`` combo box as the single source of entries and mirrors it
here; activating a row (click, Enter or Space) only emits ``recordActivated``,
so switching records keeps going through the page's existing selector logic.
Arrow keys move keyboard focus without switching records.
"""

from __future__ import annotations

from collections.abc import Iterable

from PyQt5.QtCore import QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QFrame,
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
from gui.design_tokens import TOOLBAR_SPACING, swiss_colors


ROW_HEIGHT = 44
EMPTY_TEXT = "暂无稿件，选择视频或从在线视频导入"
_TITLE_ROLE = Qt.UserRole + 1
_SUBTITLE_ROLE = Qt.UserRole + 2

# 列表自己负责透明底色与无边框：行背景、选中竖条和焦点框都由委托绘制。
# 原生控件带有自身样式表时，全局主题不会再覆盖它（见 fluent_theme）。
_LIST_STYLE = (
    "QListWidget { background: transparent; border: none; padding: 0px; }"
    "QListWidget > QWidget#qt_scrollarea_viewport { background: transparent; }"
)


class _RecordItemDelegate(QStyledItemDelegate):
    """Paint the row background, then the title and the muted second line."""

    def __init__(self, owner: "SubmissionRecordList", view: QListWidget) -> None:
        super().__init__(view)
        self._owner = owner
        self._view = view

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        colors = swiss_colors()
        record_id = str(index.data(Qt.UserRole) or "")
        rect = QRectF(option.rect).adjusted(4, 1, -4, -1)
        active = bool(record_id) and record_id == self._owner.current_record_id()
        hovered = bool(option.state & QStyle.State_MouseOver)
        focused = bool(option.state & QStyle.State_HasFocus) and self._view.hasFocus()
        enabled = self._view.isEnabled()
        paint_pane_row_background(
            painter, rect, active=active, hovered=hovered and enabled, focused=focused
        )
        painter.save()
        text_left = rect.left() + 12
        text_width = max(0.0, rect.right() - 10 - text_left)
        title_font = QFont(option.font)
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.Medium)
        painter.setFont(title_font)
        painter.setPen(QColor(colors.text if enabled else colors.muted))
        title = painter.fontMetrics().elidedText(
            str(index.data(_TITLE_ROLE) or ""), Qt.ElideRight, int(text_width)
        )
        subtitle = str(index.data(_SUBTITLE_ROLE) or "")
        # 没有第二行时标题垂直居中。
        title_top = rect.top() + 4 if subtitle else rect.center().y() - 9.5
        painter.drawText(QRectF(text_left, title_top, text_width, 19),
                         Qt.AlignLeft | Qt.AlignVCenter, title)
        if subtitle:
            subtitle_font = QFont(option.font)
            subtitle_font.setPixelSize(12)
            painter.setFont(subtitle_font)
            painter.setPen(QColor(colors.muted))
            subtitle = painter.fontMetrics().elidedText(subtitle, Qt.ElideMiddle, int(text_width))
            painter.drawText(QRectF(text_left, rect.top() + 22, text_width, 16),
                             Qt.AlignLeft | Qt.AlignVCenter, subtitle)
        painter.restore()


class _RecordListView(QListWidget):
    """Mouse and keyboard intents for the record rows, plus the empty hint."""

    def __init__(self, owner: "SubmissionRecordList") -> None:
        super().__init__(owner)
        self._owner = owner
        self.setObjectName("videoSubmissionRecordList")
        self.setAccessibleName("稿件列表")
        self.setStyleSheet(_LIST_STYLE)
        self.setFrameShape(QFrame.NoFrame)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumWidth(0)
        self.setItemDelegate(_RecordItemDelegate(owner, self))

    def mousePressEvent(self, event) -> None:
        item = self.itemAt(event.pos())
        super().mousePressEvent(event)
        if item is not None and event.button() == Qt.LeftButton:
            self._owner.activate(str(item.data(Qt.UserRole)))

    def keyPressEvent(self, event) -> None:
        item = self.currentItem()
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space) and not (
            event.modifiers() & ~Qt.KeypadModifier
        ):
            if item is not None:
                self._owner.activate(str(item.data(Qt.UserRole)))
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if self.currentItem() is None:
            active = self._owner.item_for(self._owner.current_record_id())
            if active is None and self.count():
                active = self.item(0)
            if active is not None:
                self.setCurrentItem(active)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.count():
            return
        painter = QPainter(self.viewport())
        font = QFont(self.font())
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(swiss_colors().muted))
        area = QRectF(self.viewport().rect()).adjusted(12, 16, -12, -12)
        painter.drawText(area, Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap, EMPTY_TEXT)
        painter.end()


class SubmissionRecordList(QWidget):
    """Heading with the record count, the record rows, and a footer for commands."""

    recordActivated = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("videoSubmissionRecordPane")
        self.setMinimumWidth(0)
        self._entries: tuple[tuple[str, str, str], ...] = ()
        self._items: dict[str, QListWidgetItem] = {}
        self._current_id: str | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        heading = QWidget(self)
        heading_layout = QHBoxLayout(heading)
        heading_layout.setContentsMargins(12, 10, 12, 6)
        heading_layout.setSpacing(6)
        self.title_label = QLabel("稿件", heading)
        self.title_label.setObjectName("videoSubmissionRecordTitle")
        title_font = QFont(self.title_label.font())
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.DemiBold)
        self.title_label.setFont(title_font)
        heading_layout.addWidget(self.title_label)
        self.count_label = QLabel("0", heading)
        self.count_label.setObjectName("videoSubmissionRecordCount")
        self.count_label.setProperty("muted", True)
        heading_layout.addWidget(self.count_label)
        heading_layout.addStretch(1)
        outer.addWidget(heading)

        self.list_widget = _RecordListView(self)
        outer.addWidget(self.list_widget, 1)

        self.footer = QWidget(self)
        self.footer.setObjectName("videoSubmissionRecordFooter")
        self._footer_layout = QHBoxLayout(self.footer)
        self._footer_layout.setContentsMargins(10, 8, 10, 10)
        self._footer_layout.setSpacing(TOOLBAR_SPACING)
        self._footer_layout.addStretch(1)
        outer.addWidget(self.footer)

    def add_footer_widget(self, widget: QWidget) -> None:
        """Put a pane command (such as removing the current record) in the footer."""
        self._footer_layout.addWidget(widget)

    def set_entries(self, entries: Iterable[tuple[str, str, str]]) -> None:
        """Show ``(record_id, title, subtitle)`` rows; unchanged entries keep their rows."""
        entries = tuple((str(record_id), str(title), str(subtitle))
                        for record_id, title, subtitle in entries)
        if entries == self._entries:
            return
        view = self.list_widget
        focused_id = None
        if view.currentItem() is not None:
            focused_id = str(view.currentItem().data(Qt.UserRole))
        view.clear()
        self._items = {}
        for record_id, title, subtitle in entries:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, record_id)
            item.setData(_TITLE_ROLE, title)
            item.setData(_SUBTITLE_ROLE, subtitle)
            item.setData(Qt.AccessibleTextRole, f"{title}，{subtitle}" if subtitle else title)
            item.setToolTip(f"{title}\n{subtitle}" if subtitle else title)
            view.addItem(item)
            self._items[record_id] = item
        self._entries = entries
        if self._current_id not in self._items:
            self._current_id = None
        self.count_label.setText(str(len(entries)))
        restore = self._items.get(focused_id or "")
        if restore is not None:
            view.setCurrentItem(restore)
        view.viewport().update()

    def entries(self) -> tuple[tuple[str, str, str], ...]:
        return self._entries

    def record_ids(self) -> tuple[str, ...]:
        return tuple(entry[0] for entry in self._entries)

    def count(self) -> int:
        return len(self._entries)

    def item_for(self, record_id: str | None) -> QListWidgetItem | None:
        return self._items.get(record_id or "")

    def current_record_id(self) -> str | None:
        return self._current_id

    def set_current(self, record_id: str | None) -> None:
        """Mark the page's current record without emitting ``recordActivated``."""
        record_id = record_id if record_id in self._items else None
        if record_id == self._current_id:
            return
        self._current_id = record_id
        item = self.item_for(record_id)
        if item is not None:
            self.list_widget.scrollToItem(item)
        self.list_widget.viewport().update()

    def set_list_enabled(self, enabled: bool) -> None:
        self.list_widget.setEnabled(bool(enabled))

    def activate(self, record_id: str) -> None:
        if record_id in self._items and self.list_widget.isEnabled():
            self.recordActivated.emit(record_id)


__all__ = ["EMPTY_TEXT", "SubmissionRecordList"]
