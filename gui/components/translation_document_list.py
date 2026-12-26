"""The translation page's single document list.

One row per subtitle document: a check box for batch operations, the file
name, and "status · translated/total" with a thin progress line. Opening a
document (click or Enter) and checking it (the box or Space) are separate
intents; arrow keys only move keyboard focus. Batch actions appear only while
something is checked.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from pathlib import PurePath
from typing import Any, Iterable

from PyQt5.QtCore import QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QKeySequence, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QActionGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, PrimaryPushButton, PushButton, SearchLineEdit

from gui.animated_visibility import set_animated_visible
from gui.components.workspace_shell import paint_pane_row_background
from gui.design_tokens import PANE_ROW_HEIGHT, TOOLBAR_SPACING, swiss_colors
from gui.fluent_theme import apply_primary_button_style
from gui.translation_task_manager_dialog import (
    TranslationTaskActions,
    _details_for_view,
    _matches_filter,
)
from gui.translation_workspace_model import (
    TranslationDocumentView,
    coerce_document_view,
    document_status_label,
)


ROW_HEIGHT = PANE_ROW_HEIGHT
_CHECK_HIT_WIDTH = 34
_NAME_ROLE = Qt.UserRole + 1
_META_ROLE = Qt.UserRole + 2
_PROGRESS_ROLE = Qt.UserRole + 3
_RETAINED_ROLE = Qt.UserRole + 4

# Short labels for the filter button; the menu shows the full wording.
_FILTER_SHORT_LABELS = {
    "current": "本次任务",
    "all": "全部记录",
    "waiting": "等待",
    "running": "翻译中",
    "paused": "可继续",
    "failed": "未完成",
    "completed": "已完成",
    "hidden": "已移除",
}
_RETAINED_FILTERS = {"all", "hidden"}
_RUNNING_STATES = {"preparing", "running", "stop_requested", "draining"}


class _DocumentItemDelegate(QStyledItemDelegate):
    """Paint check box, two lines of text, progress and the active marker."""

    def __init__(self, owner: "TranslationDocumentList", view: QListWidget) -> None:
        super().__init__(view)
        self._owner = owner
        self._view = view

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, ROW_HEIGHT)

    def editorEvent(self, event, model, option, index) -> bool:
        # Checking is handled by the list itself, so a click never toggles twice.
        return False

    def paint(self, painter: QPainter, option, index) -> None:
        colors = swiss_colors()
        document_id = str(index.data(Qt.UserRole) or "")
        rect = QRectF(option.rect).adjusted(4, 1, -4, -1)
        active = document_id and document_id == self._owner.current_document_id
        hovered = bool(option.state & QStyle.State_MouseOver)
        focused = bool(option.state & QStyle.State_HasFocus) and self._view.hasFocus()
        checked = index.data(Qt.CheckStateRole) == Qt.Checked
        retained = bool(index.data(_RETAINED_ROLE))

        paint_pane_row_background(
            painter, rect, active=bool(active), hovered=hovered, focused=focused
        )
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        box = QRectF(rect.left() + 11, rect.center().y() - 8, 16, 16)
        if checked:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors.accent))
            painter.drawRoundedRect(box, 4, 4)
            mark = QPainterPath(QPointF(box.left() + 4, box.center().y()))
            mark.lineTo(box.left() + 7, box.bottom() - 4.5)
            mark.lineTo(box.right() - 3.5, box.top() + 4.5)
            pen = QPen(QColor(colors.on_accent), 1.8)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(mark)
        else:
            painter.setPen(QPen(QColor(colors.muted), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)

        text_left = box.right() + 10
        text_width = max(0.0, rect.right() - 10 - text_left)
        name_font = QFont(option.font)
        name_font.setPixelSize(13)
        name_font.setWeight(QFont.Medium)
        painter.setFont(name_font)
        painter.setPen(QColor(colors.muted if retained else colors.text))
        name = painter.fontMetrics().elidedText(
            str(index.data(_NAME_ROLE) or ""), Qt.ElideMiddle, int(text_width)
        )
        painter.drawText(QRectF(text_left, rect.top() + 7, text_width, 19),
                         Qt.AlignLeft | Qt.AlignVCenter, name)
        meta_font = QFont(option.font)
        meta_font.setPixelSize(12)
        painter.setFont(meta_font)
        painter.setPen(QColor(colors.muted))
        meta = painter.fontMetrics().elidedText(
            str(index.data(_META_ROLE) or ""), Qt.ElideRight, int(text_width)
        )
        painter.drawText(QRectF(text_left, rect.top() + 26, text_width, 16),
                         Qt.AlignLeft | Qt.AlignVCenter, meta)

        progress = index.data(_PROGRESS_ROLE)
        if progress is not None:
            track = QRectF(text_left, rect.bottom() - 5, text_width, 2)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors.line))
            painter.drawRoundedRect(track, 1, 1)
            painter.setBrush(QColor(colors.accent))
            painter.drawRoundedRect(
                QRectF(track.left(), track.top(), track.width() * float(progress), 2), 1, 1
            )
        painter.restore()


class _DocumentListView(QListWidget):
    """Mouse and keyboard intents for the document rows."""

    def __init__(self, owner: "TranslationDocumentList") -> None:
        super().__init__(owner)
        self._owner = owner
        self.setObjectName("translationDocumentList")
        self.setAccessibleName("字幕文件列表")
        self.setAccessibleDescription("单击或回车打开字幕；空格勾选当前条目后可批量操作。")
        self.setFrameShape(QFrame.NoFrame)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumWidth(0)
        self.setItemDelegate(_DocumentItemDelegate(owner, self))

    def mousePressEvent(self, event) -> None:
        item = self.itemAt(event.pos())
        super().mousePressEvent(event)
        if item is None or event.button() != Qt.LeftButton:
            return
        document_id = str(item.data(Qt.UserRole))
        row_rect = self.visualItemRect(item)
        if event.pos().x() - row_rect.left() < _CHECK_HIT_WIDTH:
            self._owner.toggle_checked(document_id)
        else:
            self._owner.open_document(document_id)

    def keyPressEvent(self, event) -> None:
        item = self.currentItem()
        if event.key() == Qt.Key_Space and not event.modifiers():
            if item is not None:
                self._owner.toggle_checked(str(item.data(Qt.UserRole)))
            event.accept()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if item is not None:
                self._owner.open_document(str(item.data(Qt.UserRole)))
            event.accept()
            return
        if event.matches(QKeySequence.SelectAll):
            self._owner.toggle_visible_checked()
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if self.currentItem() is None or self.currentItem().isHidden():
            active = self._owner.item_for(self._owner.current_document_id)
            if active is None:
                active = next((self.item(row) for row in range(self.count())
                               if not self.item(row).isHidden()), None)
            if active is not None:
                self.setCurrentItem(active)


class _BatchBar(QWidget):
    """Checked-item count with batch commands; wraps the commands when narrow."""

    def __init__(self, selection, commands, parent=None) -> None:
        super().__init__(parent)
        self._selection = selection
        self._commands = commands
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(10, 8, 10, 10)
        self._grid.setHorizontalSpacing(TOOLBAR_SPACING)
        self._grid.setVerticalSpacing(6)
        self._mode = None
        self._arrange()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self) -> None:
        margins = self._grid.contentsMargins()
        available = self.width() - margins.left() - margins.right()
        required = (self._selection.sizeHint().width() + self._grid.horizontalSpacing()
                    + self._commands.sizeHint().width())
        mode = "wide" if required <= available else "stacked"
        if mode == self._mode:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        if mode == "wide":
            self._grid.addWidget(self._selection, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.addWidget(self._commands, 0, 1, Qt.AlignRight | Qt.AlignVCenter)
        else:
            self._grid.addWidget(self._selection, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.addWidget(self._commands, 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        self._mode = mode


class TranslationDocumentList(TranslationTaskActions, QWidget):
    """Search, filter, rows and batch commands for every translation document."""

    documentSelected = pyqtSignal(str)
    selectionCleared = pyqtSignal()
    continueRequested = pyqtSignal(tuple)
    pauseSelectedRequested = pyqtSignal(tuple)
    pauseAllRequested = pyqtSignal()
    forgetRequested = pyqtSignal(tuple, bool)
    restoreRequested = pyqtSignal(tuple)
    exportRequested = pyqtSignal(tuple)
    retainedCatalogRequested = pyqtSignal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("translationDocumentPane")
        self.setMinimumWidth(0)
        self._views: dict[str, Any] = {}
        self._ordered_ids: list[str] = []
        self._document_ids: list[str] = []
        self._items: dict[str, QListWidgetItem] = {}
        self._active_id: str | None = None
        self._filter_key = "current"
        self._animation_enabled = True

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        toolbar = QWidget(self)
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(10, 10, 10, 6)
        toolbar_layout.setSpacing(6)
        self.search_edit = SearchLineEdit(toolbar)
        self.search_edit.setPlaceholderText("搜索字幕")
        self.search_edit.setAccessibleName("搜索字幕文件")
        self.search_edit.setMinimumWidth(0)
        self.search_edit.textChanged.connect(self._apply_filter)
        toolbar_layout.addWidget(self.search_edit, 1)
        self.btn_filter = PushButton(_FILTER_SHORT_LABELS["current"], toolbar)
        self.btn_filter.setObjectName("translationDocumentFilter")
        self.btn_filter.setToolTip("筛选字幕：本次任务")
        filter_menu = QMenu(self.btn_filter)
        group = QActionGroup(filter_menu)
        group.setExclusive(True)
        self._filter_actions = {}
        for label, key in self._FILTERS:
            action = filter_menu.addAction("本次任务" if key == "current" else label)
            action.setCheckable(True)
            action.setChecked(key == self._filter_key)
            action.setData(key)
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, value=key: self.set_filter(value))
            self._filter_actions[key] = action
        self.btn_filter.setMenu(filter_menu)
        self.filter_menu = filter_menu
        toolbar_layout.addWidget(self.btn_filter)
        outer.addWidget(toolbar)

        self.list_widget = _DocumentListView(self)
        outer.addWidget(self.list_widget, 1)
        self.empty_label = QLabel("", self)
        self.empty_label.setObjectName("translationDocumentListEmpty")
        self.empty_label.setProperty("muted", True)
        self.empty_label.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.empty_label.setWordWrap(True)
        self.empty_label.setContentsMargins(12, 16, 12, 0)
        self.empty_label.hide()
        outer.addWidget(self.empty_label, 1)

        outer.addWidget(self._build_batch_bar())
        self.set_documents(())

    def _build_batch_bar(self) -> QWidget:
        selection = QWidget(self)
        selection_layout = QHBoxLayout(selection)
        selection_layout.setContentsMargins(0, 0, 0, 0)
        selection_layout.setSpacing(6)
        self.btn_select_all = CheckBox("", selection)
        self.btn_select_all.setTristate(True)
        self.btn_select_all.setToolTip("全选或取消当前筛选结果中的字幕")
        self.btn_select_all.setAccessibleName("全选当前筛选结果")
        self.btn_select_all.clicked.connect(lambda *_: self.toggle_visible_checked())
        self.selection_count_label = QLabel("已选 0 项", selection)
        selection_layout.addWidget(self.btn_select_all)
        selection_layout.addWidget(self.selection_count_label)

        commands = QWidget(self)
        commands_layout = QHBoxLayout(commands)
        commands_layout.setContentsMargins(0, 0, 0, 0)
        commands_layout.setSpacing(6)
        self.btn_continue = PrimaryPushButton("继续", commands)
        apply_primary_button_style(self.btn_continue)
        self.btn_continue.setToolTip("开始或继续翻译勾选的字幕")
        self.btn_pause_selected = PushButton("暂停", commands)
        self.btn_pause_selected.setToolTip("暂停勾选字幕中正在等待或翻译的部分")
        self.btn_more = PushButton("更多", commands)
        for button in (self.btn_continue, self.btn_pause_selected, self.btn_more):
            commands_layout.addWidget(button)

        menu = QMenu(self.btn_more)
        self.action_view = menu.addAction("查看字幕")
        self.action_export = menu.addAction("导出所选译文…")
        self.btn_export = self.action_export
        self.action_pause_all = menu.addAction("暂停全部")
        menu.addSeparator()
        self.action_forget = menu.addAction("仅移除记录")
        self.action_restore = menu.addAction("恢复记录")
        self.action_cleanup = menu.addAction("清理已完成")
        menu.addSeparator()
        self.action_delete = menu.addAction("删除记录和断点…")
        self.action_delete.setProperty("danger", True)
        self.btn_more.setMenu(menu)
        self.more_menu = menu
        self.action_view.triggered.connect(self._request_view)
        self.action_export.triggered.connect(self._request_export)
        self.action_pause_all.triggered.connect(lambda *_: self.pauseAllRequested.emit())
        self.action_forget.triggered.connect(self._request_forget)
        self.action_restore.triggered.connect(self._request_restore)
        self.action_cleanup.triggered.connect(self._request_cleanup_completed)
        self.action_delete.triggered.connect(self._request_delete)
        self.btn_continue.clicked.connect(self._request_continue)
        self.btn_pause_selected.clicked.connect(self._request_pause_selected)

        bar = _BatchBar(selection, commands, self)
        bar.setObjectName("translationBatchBar")
        bar.setAccessibleName("批量操作")
        bar.hide()
        self.batch_bar = bar
        return bar

    # ------------------------------------------------------------------
    # Content

    def set_documents(self, document_views: Iterable[Any], hidden_document_views: Iterable[Any] = (),
                      active_id: str | None = None) -> None:
        """Refresh rows in place, keeping checks, scroll position and keyboard focus."""

        views = [coerce_document_view(view) for view in document_views]
        views = [view for view in views if view.document_id and view.visible]
        visible_ids = {view.document_id for view in views}
        retained = [
            replace(coerce_document_view(view), visible=False, status="hidden")
            for view in hidden_document_views
        ]
        retained = [view for view in retained
                    if view.document_id and view.document_id not in visible_ids]
        all_views = list({view.document_id: view for view in (*views, *retained)}.values())
        checked = set(self.checked_document_ids())
        focus_item = self.list_widget.currentItem()
        focus_id = str(focus_item.data(Qt.UserRole)) if focus_item is not None else None
        scroll = self.list_widget.verticalScrollBar().value()
        labels = _labels_for_views(all_views)

        blocked = self.list_widget.blockSignals(True)
        try:
            wanted = [view.document_id for view in all_views]
            if wanted != self._ordered_ids:
                self.list_widget.clear()
                self._items = {}
                for document_id in wanted:
                    item = QListWidgetItem(self.list_widget)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                    item.setData(Qt.UserRole, document_id)
                    item.setSizeHint(QSize(0, ROW_HEIGHT))
                    self._items[document_id] = item
            self._ordered_ids = wanted
            self._document_ids = [view.document_id for view in views]
            self._views = {view.document_id: view for view in all_views}
            for view in all_views:
                label, _tooltip = labels[view.document_id]
                item = self._items[view.document_id]
                self._set_item_content(item, view, label)
                item.setCheckState(Qt.Checked if view.document_id in checked else Qt.Unchecked)
            if active_id is not None or self._active_id not in self._document_ids:
                self._active_id = active_id if active_id in self._document_ids else None
            if focus_id in self._items:
                self.list_widget.setCurrentItem(self._items[focus_id])
            self._apply_filter()
            self.list_widget.verticalScrollBar().setValue(
                min(scroll, self.list_widget.verticalScrollBar().maximum())
            )
        finally:
            self.list_widget.blockSignals(blocked)
        self._refresh_checks()
        self.list_widget.viewport().update()

    def update_document(self, document_view: Any) -> bool:
        view = coerce_document_view(document_view)
        if view.document_id not in self._views:
            return False
        if not self._views[view.document_id].visible:
            view = replace(view, visible=False, status="hidden")
        self._views[view.document_id] = view
        labels = _labels_for_views(tuple(self._views.values()))
        for document_id, item in self._items.items():
            self._set_item_content(item, self._views[document_id], labels[document_id][0])
        self._refresh_actions()
        self.list_widget.viewport().update()
        return True

    def _set_item_content(self, item: QListWidgetItem, view, label: str) -> None:
        display = label.rsplit(" · ", 2)[0] if label.count(" · ") >= 2 else label
        status = document_status_label(view.status)
        retained = not view.visible
        meta = status if retained else f"{status} · {view.translated_count}/{view.total_count}"
        item.setText(label)
        item.setData(_NAME_ROLE, display)
        item.setData(_META_ROLE, meta)
        item.setData(_RETAINED_ROLE, retained)
        item.setData(Qt.AccessibleTextRole, label)
        item.setData(Qt.AccessibleDescriptionRole, meta)
        item.setToolTip(_details_for_view(view))
        progress = None
        total = max(0, int(view.total_count or 0))
        done = max(0, int(view.translated_count or 0))
        if not retained and total and (
            view.normalized_status in _RUNNING_STATES or 0 < done < total
        ):
            progress = min(1.0, done / total)
        item.setData(_PROGRESS_ROLE, progress)

    # ------------------------------------------------------------------
    # Active document

    @property
    def current_document_id(self) -> str | None:
        return self._active_id

    @property
    def document_ids(self) -> tuple[str, ...]:
        return tuple(self._document_ids)

    def view_for_id(self, document_id: str):
        return self._views.get(str(document_id))

    def item_for(self, document_id: str | None) -> QListWidgetItem | None:
        return self._items.get(document_id) if document_id else None

    def set_active_document_id(self, document_id: str | None, *, emit: bool = True) -> bool:
        document_id = str(document_id) if document_id else None
        if document_id is not None and document_id not in self._document_ids:
            return False
        previous = self._active_id
        self._active_id = document_id
        item = self.item_for(document_id)
        if item is not None and not item.isHidden():
            blocked = self.list_widget.blockSignals(True)
            self.list_widget.setCurrentItem(item)
            self.list_widget.blockSignals(blocked)
            self.list_widget.scrollToItem(item, QAbstractItemView.EnsureVisible)
        self.list_widget.viewport().update()
        changed = previous != document_id
        if changed and emit:
            if document_id:
                self.documentSelected.emit(document_id)
            else:
                self.selectionCleared.emit()
        return changed

    def set_current_document_id(self, document_id, *, emit: bool = True) -> bool:
        return self.set_active_document_id(document_id, emit=emit)

    def open_document(self, document_id: str) -> None:
        """User intent: show this document in the content area."""
        view = self._views.get(document_id)
        if view is None or not view.visible:
            return
        self.set_active_document_id(document_id)

    def count(self) -> int:
        return len(self._document_ids)

    def findData(self, value: Any, role: int = Qt.UserRole, flags=Qt.MatchExactly) -> int:
        for row in range(self.count()):
            if self.itemData(row, role) == value:
                return row
        return -1

    def itemData(self, index: int, role: int = Qt.UserRole):
        if 0 <= index < len(self._document_ids):
            return self._items[self._document_ids[index]].data(role)
        return None

    def itemText(self, index: int) -> str:
        if 0 <= index < len(self._document_ids):
            return self._items[self._document_ids[index]].text()
        return ""

    def currentIndex(self) -> int:
        return self.findData(self._active_id) if self._active_id else -1

    def setCurrentIndex(self, index: int) -> None:
        index = int(index)
        self.set_active_document_id(
            self._document_ids[index] if 0 <= index < len(self._document_ids) else None
        )

    def currentData(self):
        return self._active_id

    def currentText(self) -> str:
        return self.itemText(self.currentIndex())

    # ------------------------------------------------------------------
    # Checks and batch commands

    def checked_document_ids(self) -> tuple[str, ...]:
        return tuple(
            document_id for document_id in self._ordered_ids
            if document_id in self._items
            and self._items[document_id].checkState() == Qt.Checked
            and not self._items[document_id].isHidden()
        )

    selected_document_ids = checked_document_ids

    def set_checked(self, document_id: str, checked: bool) -> None:
        item = self._items.get(document_id)
        if item is None or item.isHidden():
            return
        state = Qt.Checked if checked else Qt.Unchecked
        if item.checkState() != state:
            item.setCheckState(state)
            self._refresh_checks()

    def toggle_checked(self, document_id: str) -> None:
        item = self._items.get(document_id)
        if item is not None:
            self.set_checked(document_id, item.checkState() != Qt.Checked)

    def toggle_visible_checked(self) -> None:
        visible = [document_id for document_id in self._ordered_ids
                   if not self._items[document_id].isHidden()]
        check = len(self.checked_document_ids()) != len(visible)
        for document_id in visible:
            self._items[document_id].setCheckState(Qt.Checked if check else Qt.Unchecked)
        self._refresh_checks()

    def clear_checks(self) -> None:
        for item in self._items.values():
            item.setCheckState(Qt.Unchecked)
        self._refresh_checks()

    def _refresh_checks(self) -> None:
        self._refresh_actions()
        checked = len(self.checked_document_ids())
        visible = sum(not item.isHidden() for item in self._items.values())
        blocked = self.btn_select_all.blockSignals(True)
        self.btn_select_all.setCheckState(
            Qt.Checked if visible and checked == visible
            else Qt.PartiallyChecked if checked else Qt.Unchecked
        )
        self.btn_select_all.blockSignals(blocked)
        if self.batch_bar.isHidden() == bool(checked):
            set_animated_visible(self.batch_bar, bool(checked),
                                 animated=self._animation_enabled)
        self.list_widget.viewport().update()

    def set_animation_enabled(self, enabled: bool) -> None:
        self._animation_enabled = bool(enabled)

    def _request_view(self) -> None:
        ids = self.checked_document_ids()
        if len(ids) == 1 and self._views[ids[0]].visible:
            self.open_document(ids[0])

    # ------------------------------------------------------------------
    # Search and filter

    def filter_key(self) -> str:
        return self._filter_key

    def set_filter(self, key: str) -> None:
        if key not in _FILTER_SHORT_LABELS:
            return
        changed = key != self._filter_key
        self._filter_key = key
        self._filter_actions[key].setChecked(True)
        self.btn_filter.setText(_FILTER_SHORT_LABELS[key])
        self.btn_filter.setToolTip(f"筛选字幕：{self._filter_actions[key].text()}")
        self._apply_filter()
        if changed and key in _RETAINED_FILTERS:
            # Removed records with kept checkpoints are read on demand.
            self.retainedCatalogRequested.emit()

    def _apply_filter(self, *_args) -> None:
        query = self.search_edit.text().strip().casefold()
        shown = 0
        for document_id in self._ordered_ids:
            view = self._views[document_id]
            visible = ((not query or query in f"{view.display_name} {view.path}".casefold())
                       and _matches_filter(view, self._filter_key))
            item = self._items[document_id]
            item.setHidden(not visible)
            if not visible:
                item.setCheckState(Qt.Unchecked)
            shown += int(visible)
        self.list_widget.setVisible(bool(shown))
        self.empty_label.setVisible(not shown)
        self.empty_label.setText(
            "没有匹配的字幕，试试其他关键词或筛选条件。" if self._views
            else "暂无字幕，导入后即可开始翻译。"
        )
        self._refresh_checks()


def _labels_for_views(
    document_views: Iterable[TranslationDocumentView],
) -> dict[str, tuple[str, str]]:
    views = tuple(document_views)
    by_name: dict[str, list[TranslationDocumentView]] = defaultdict(list)
    for view in views:
        by_name[_file_name(view).casefold()].append(view)

    labels: dict[str, tuple[str, str]] = {}
    for view in views:
        file_name = _file_name(view)
        suffix = _shortest_distinguishing_parent(view, by_name[file_name.casefold()])
        display = f"{file_name} · {suffix}" if suffix else file_name
        status = document_status_label(view.status)
        count = f"{view.translated_count}/{view.total_count}"
        saved = f"已保存 {view.saved_count}" if view.persistent else "本次内存"
        label = f"{display} · {status} · {count}"
        details = [view.path, f"状态：{status}", f"已显示：{count}", saved]
        if view.export_status != "none":
            details.append(f"导出：{view.export_status}")
            details.extend(view.export_paths)
        if view.export_error:
            details.append(f"导出错误：{view.export_error}")
        if view.pending_operation_summary:
            details.append(f"进度：{view.pending_operation_summary}")
        if view.error_summary:
            details.append(f"错误：{view.error_summary}")
        if view.source_video_path:
            details.append(f"对应视频：{view.source_video_path}")
        elif view.video_link_state:
            details.append(f"对应视频：{view.video_link_state}")
        labels[view.document_id] = (label, "\n".join(item for item in details if item))
    return labels


def _file_name(view: TranslationDocumentView) -> str:
    if view.display_name:
        return view.display_name
    return PurePath(view.path).name or view.path or view.document_id


def _shortest_distinguishing_parent(
    view: TranslationDocumentView,
    same_name_views: Iterable[TranslationDocumentView],
) -> str:
    group = tuple(same_name_views)
    if len(group) <= 1:
        return ""
    own_parts = _parent_parts(view.path)
    other_parts = [_parent_parts(other.path) for other in group]
    max_depth = max((len(parts) for parts in other_parts), default=0)
    for depth in range(1, max_depth + 1):
        suffix = _last_parts(own_parts, depth)
        if not suffix:
            continue
        key = suffix.casefold()
        matching = sum(_last_parts(parts, depth).casefold() == key for parts in other_parts)
        if matching == 1:
            return suffix
    return view.path


def _parent_parts(path: str) -> tuple[str, ...]:
    parent = PurePath(path).parent
    return tuple(part for part in parent.parts if part not in {"/", "\\", ""})


def _last_parts(parts: tuple[str, ...], depth: int) -> str:
    if not parts:
        return ""
    return "/".join(parts[-depth:])
