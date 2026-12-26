from __future__ import annotations

import logging
import unicodedata
from typing import List, Optional, Tuple

from PyQt5.QtCore import QPersistentModelIndex, QRect, QSignalBlocker, QTimer, Qt
from PyQt5.QtGui import QBrush, QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
from qfluentwidgets import CheckBox, ComboBox, InfoBar, PushButton, SearchLineEdit

from core.terms import TermTableManager
from core.terms.matching import conflicting_source_groups
from gui.fluent_dialogs import FileDialog
from gui.native_title_bar import install_native_title_bar_sync

logger = logging.getLogger(__name__)


def _checkbox_from_cell(table: QTableWidget, row: int, col: int = 0) -> Optional[CheckBox]:
    """从 cell widget 包装器中取出 CheckBox（不存在则返回 None）。"""
    widget = table.cellWidget(row, col)
    if isinstance(widget, QWidget):
        children = widget.findChildren(CheckBox)
        if children:
            return children[0]
    return None


_HEADER_CHECK_SIZE = 20


def _is_dark_theme() -> bool:
    try:
        from qfluentwidgets import isDarkTheme

        return isDarkTheme()
    except Exception:
        return False


def _header_colors() -> tuple[QColor, QColor]:
    if _is_dark_theme():
        return QColor("#f0f0f0"), QColor("#252526")
    return QColor("#1f1f1f"), QColor("#fafafa")


def _conflict_colors() -> tuple[QColor, QColor]:
    """冲突行的 (底色, 前景色)。深色主题下必须自带前景色，否则红底黑字不可读。"""
    if _is_dark_theme():
        return QColor("#5c2b2b"), QColor("#ffc4c4")
    return QColor("#fdecea"), QColor("#8a1f11")


class _CheckableHeader(QHeaderView):
    """表头复选框：仅作用于第 0 列，用于「启用」整列全选/全不选。"""

    checkStateChanged = None

    def __init__(self, table: QTableWidget, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setSectionsClickable(True)
        self._table = table
        self._check_state: Qt.CheckState = Qt.CheckState.Checked
        self._manually_changing = False
        self._indicator = CheckBox(self.viewport())
        self._indicator.setText("")
        self._indicator.setTristate(True)
        self._indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._indicator.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._indicator.hide()
        self.geometriesChanged.connect(self._sync_indicator_geometry)
        self.sectionResized.connect(self._sync_indicator_geometry)
        self.sectionMoved.connect(self._sync_indicator_geometry)

    def set_check_state(self, state: Qt.CheckState):
        if state != self._check_state:
            self._check_state = state
            self._apply_to_all_rows(state)
        self._sync_indicator()
        self.viewport().update()

    def _apply_to_all_rows(self, state: Qt.CheckState):
        self._manually_changing = True
        try:
            checked = state == Qt.CheckState.Checked
            for row in range(self._table.rowCount()):
                checkbox = _checkbox_from_cell(self._table, row, 0)
                if checkbox is not None:
                    checkbox.setChecked(checked)
                else:
                    item = self._table.item(row, 0)
                    if item is not None:
                        item.setCheckState(state)
        finally:
            self._manually_changing = False

    def refresh_header_state(self):
        if self._manually_changing:
            return
        total = self._table.rowCount()
        if total == 0:
            new_state = Qt.CheckState.Checked
        else:
            checked = 0
            for r in range(total):
                checkbox = _checkbox_from_cell(self._table, r, 0)
                if checkbox is not None:
                    if checkbox.isChecked():
                        checked += 1
                else:
                    item = self._table.item(r, 0)
                    if item is not None and item.checkState() == Qt.CheckState.Checked:
                        checked += 1
            if checked == total:
                new_state = Qt.CheckState.Checked
            elif checked == 0:
                new_state = Qt.CheckState.Unchecked
            else:
                new_state = Qt.CheckState.PartiallyChecked
        if new_state != self._check_state:
            self._check_state = new_state
        self._sync_indicator()
        self.viewport().update()

    def paintSection(self, painter, rect, logicalIndex):
        painter.save()
        try:
            super().paintSection(painter, rect, logicalIndex)
        finally:
            painter.restore()
        if logicalIndex != 0 or not self._enable_column_active():
            return
        size = _HEADER_CHECK_SIZE
        x = rect.left() + 8
        text_rect = QRect(
            x + size + 6,
            rect.top(),
            rect.right() - (x + size + 6),
            rect.height(),
        )
        text_color, _base_color = _header_colors()
        painter.save()
        painter.setPen(text_color)
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._header_text(),
        )
        painter.restore()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_indicator_geometry()

    def _sync_indicator(self):
        blocker = QSignalBlocker(self._indicator)
        self._indicator.setCheckState(self._check_state)
        del blocker
        self._sync_indicator_geometry()

    def _sync_indicator_geometry(self, *_args):
        if not hasattr(self, "_indicator"):
            return
        if (
            not self._enable_column_active()
            or self.isSectionHidden(0)
            or self.sectionSize(0) <= 0
        ):
            self._indicator.hide()
            return

        rect = QRect(
            self.sectionViewportPosition(0) + 8,
            max(0, (self.viewport().height() - _HEADER_CHECK_SIZE) // 2),
            _HEADER_CHECK_SIZE,
            _HEADER_CHECK_SIZE,
        )
        if self._indicator.geometry() != rect:
            self._indicator.setGeometry(rect)
        if self._indicator.isHidden():
            self._indicator.show()

    def _enable_column_active(self) -> bool:
        return bool(self._table.property("_enable_column"))

    def _header_text(self) -> str:
        return str(self._table.property("_enable_header_text") or "启用")

    def sectionSizeFromContents(self, logicalIndex: int):
        size = super().sectionSizeFromContents(logicalIndex)
        if logicalIndex != 0 or not self._enable_column_active():
            return size
        metrics = self.fontMetrics()
        text_width = metrics.horizontalAdvance(self._header_text())
        # checkbox + text + 左内边距 + 中间距 + 右内边距
        width = _HEADER_CHECK_SIZE + text_width + 8 + 6 + 8
        size.setWidth(max(size.width(), width))
        return size

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        logical = self.logicalIndexAt(event.pos())
        if logical != 0 or not self._enable_column_active():
            super().mousePressEvent(event)
            return
        new_state = Qt.CheckState.Unchecked if self._check_state == Qt.CheckState.Checked else Qt.CheckState.Checked
        self.set_check_state(new_state)
        event.accept()


class TermTableDialog(QDialog):
    """通用「源→目标」词表编辑对话框。"""

    def __init__(
        self,
        manager: TermTableManager,
        column_labels: List[str],
        title: str,
        enable_column: bool = False,
        derived_columns: int = 0,
        preserve_order: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.manager = manager
        self.column_labels = list(column_labels)
        self.enable_column = enable_column
        # 末尾若干列是派生的只读状态：不参与 item 值收集，也不进入导入/导出 JSON。
        self.derived_columns = max(0, int(derived_columns))
        self.value_column_count = len(self.column_labels) - self.derived_columns
        # 字段替换的行顺序就是执行顺序（级联替换依赖它），因此加载、编辑、保存
        # 和导入都不得隐式按 source 排序。
        self.preserve_order = bool(preserve_order)
        self._updating_table = False
        self._transient_search_rows: set[QPersistentModelIndex] = set()
        self._pending_item_refresh = False
        self._item_refresh_timer = QTimer(self)
        self._item_refresh_timer.setSingleShot(True)
        self._item_refresh_timer.timeout.connect(self._flush_pending_item_refresh)
        self.setWindowTitle(title)
        self.setMinimumSize(760, 500)
        self.resize(820, 560)
        install_native_title_bar_sync(self)
        self._init_ui()
        self._refresh_table()

    def _init_ui(self):
        layout = QVBoxLayout(self)

        btn_row = QHBoxLayout()
        self.btn_import = PushButton("导入 JSON")
        self.btn_export = PushButton("导出 JSON")
        self.btn_add = PushButton("添加")
        self.btn_select_all = PushButton("全选")
        self.btn_delete = PushButton("删除选中")
        btn_row.addWidget(self.btn_import)
        btn_row.addWidget(self.btn_export)
        btn_row.addStretch()
        btn_row.addWidget(self.btn_add)
        btn_row.addWidget(self.btn_select_all)
        btn_row.addWidget(self.btn_delete)
        layout.addLayout(btn_row)

        self.search_edit = SearchLineEdit()
        self.search_edit.setPlaceholderText("搜索源文本或目标文本...")
        layout.addWidget(self.search_edit)

        # 冲突可能落在长表格的任何位置，只靠行底色会被翻页翻过去。
        self.conflict_label = QLabel("")
        self.conflict_label.setWordWrap(True)
        self.conflict_label.setAccessibleName("重复条目提示")
        self.conflict_label.setVisible(False)
        layout.addWidget(self.conflict_label)

        self.table = QTableWidget()
        self.table.setColumnCount(len(self.column_labels))
        self.table.setHorizontalHeaderLabels(self.column_labels)
        header = _CheckableHeader(self.table, self.table)
        self.table.setHorizontalHeader(header)
        self.table.setProperty("_enable_column", self.enable_column)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive if self.enable_column else QHeaderView.ResizeMode.Stretch)
        if self.enable_column:
            header_item = self.table.horizontalHeaderItem(0)
            if header_item is not None:
                self.table.setProperty("_enable_header_text", header_item.text())
                header_item.setText("")
                header_item.setToolTip("点击全选/取消全选")
        # 禁用左上角 corner button（默认会选中整个表格，易造成误操作）
        self.table.setCornerButtonEnabled(False)
        # 统一拉高行高，让 CheckBox 与 ComboBox 更舒展
        self.table.verticalHeader().setDefaultSectionSize(36)
        h_view = self.table.horizontalHeader()
        for i in range(len(self.column_labels)):
            if self.enable_column and i == 0:
                h_view.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
            else:
                h_view.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)

        close_row = QHBoxLayout()
        close_row.addStretch()
        self.btn_ok = PushButton("确定")
        self.btn_cancel = PushButton("取消")
        close_row.addWidget(self.btn_ok)
        close_row.addWidget(self.btn_cancel)
        layout.addLayout(close_row)

        self.btn_import.clicked.connect(self._on_import)
        self.btn_export.clicked.connect(self._on_export)
        self.btn_add.clicked.connect(self._on_add)
        self.btn_select_all.clicked.connect(self.table.selectAll)
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_ok.clicked.connect(self._on_ok)
        self.btn_cancel.clicked.connect(self.reject)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.itemDelegate().closeEditor.connect(self._queue_pending_item_refresh)

        # 只读模式的可发现性必须由基类统一提供：`_on_ok` 的 InfoBar 只是兜底，
        # 用户不该先白编辑一轮再被拦下。放在这里，两个子类共享同一套表现。
        if getattr(self.manager, "load_failed", False):
            self.btn_ok.setEnabled(False)
            self.btn_ok.setToolTip("词表加载失败，已进入只读模式")

    def _on_item_changed(self, item: QTableWidgetItem):
        if self._updating_table or item is None:
            return
        if item.column() in (self._source_column, self._target_column):
            if self.table.state() == QAbstractItemView.EditingState:
                self._pending_item_refresh = True
                return
        if item.column() == self._source_column:
            # 改了源文本就可能制造或解除一次冲突，必须立刻重算。
            self._refresh_conflict_marks()
        if item.column() in (self._source_column, self._target_column):
            # 编辑提交后只更新这一行；重建表格会中断正在进行的编辑。
            self._apply_search_to_row(item.row())
        if item.column() != 0 or not self.enable_column:
            return
        header = self.table.horizontalHeader()
        if isinstance(header, _CheckableHeader):
            header.refresh_header_state()

    def _queue_pending_item_refresh(self, *_args) -> None:
        if self._pending_item_refresh:
            self._item_refresh_timer.start(0)

    def _flush_pending_item_refresh(self) -> None:
        if self.table.state() == QAbstractItemView.EditingState:
            return
        if not self._pending_item_refresh:
            return
        self._pending_item_refresh = False
        self._refresh_conflict_marks()
        self._apply_search_visibility(self._search_query())

    def _on_checkbox_state_changed(self, *_):
        header = self.table.horizontalHeader()
        if isinstance(header, _CheckableHeader):
            header.refresh_header_state()

    # -- 归一化重复的显式标注 ------------------------------------------------
    @property
    def _source_column(self) -> int:
        """源文本所在列；启用列存在时它排在第 1 列。"""
        return 1 if self.enable_column else 0

    @property
    def _target_column(self) -> int:
        return self._source_column + 1

    def conflict_rows(self) -> Tuple[int, ...]:
        """当前草稿中归一化 source 相同的行号（升序）。

        判重 key 与 ``upsert`` 完全一致：``trim + NFC + casefold(source)``。
        """
        rows: set[int] = set()
        for peers in conflicting_source_groups(self._draft_sources()).values():
            rows.update(peers)
        return tuple(sorted(rows))

    def _draft_sources(self) -> List[str]:
        column = self._source_column
        return [
            values[column] if column < len(values) else ""
            for values in self._collect_values()
        ]

    def _mark_conflicts(self) -> None:
        """给归一化重复的行加底色和 tooltip；调用方必须已持有 ``_updating_table``。

        历史数据里的这些记录是被**原样保留**下来的，程序不会替用户挑一条留下。
        标注的作用就是让它们在管理界面里无法被忽略，由用户自己删除或改写。
        """
        groups = conflicting_source_groups(self._draft_sources())
        peers_of: dict[int, List[int]] = {}
        for peers in groups.values():
            for row in peers:
                peers_of[row] = [other for other in peers if other != row]

        background, foreground = _conflict_colors()
        for row in range(self.table.rowCount()):
            peers = peers_of.get(row)
            tooltip = ""
            if peers is not None:
                listed = "、".join(str(other + 1) for other in peers)
                tooltip = (
                    f"源文本与第 {listed} 行归一化后相同"
                    "（trim + Unicode NFC + casefold）。\n"
                    "这些重复条目已原样保留，不会被自动合并或丢弃；"
                    "请自行删除或改写多余的条目。"
                )
            for column in range(self.table.columnCount()):
                item = self.table.item(row, column)
                if item is None:
                    # 启用列是 cell widget，没有 item——tooltip 挂到 widget 上。
                    widget = self.table.cellWidget(row, column)
                    if widget is not None:
                        widget.setToolTip(tooltip)
                    continue
                item.setToolTip(tooltip)
                if peers is None:
                    item.setBackground(QBrush())
                    item.setForeground(QBrush())
                else:
                    item.setBackground(background)
                    item.setForeground(foreground)
        self._update_conflict_banner(groups)

    def _update_conflict_banner(self, groups: dict) -> None:
        if not hasattr(self, "conflict_label"):
            return
        if not groups:
            self.conflict_label.setText("")
            self.conflict_label.setVisible(False)
            return
        rows = sum(len(peers) for peers in groups.values())
        _background, foreground = _conflict_colors()
        self.conflict_label.setText(
            f"⚠ 有 {rows} 条记录的源文本归一化后重复（涉及 {len(groups)} 组，已标红）。"
            "这些冲突记录已原样保留、不会被自动合并或丢弃，"
            "请自行删除或改写多余的条目。"
        )
        self.conflict_label.setStyleSheet(f"color: {foreground.name()};")
        self.conflict_label.setVisible(True)

    def _refresh_conflict_marks(self) -> None:
        """在表格已经建好之后单独重算标注（编辑、增删行之后）。"""
        self._updating_table = True
        try:
            self._mark_conflicts()
        finally:
            self._updating_table = False

    def _refresh_table(self):
        values_list = [self.manager.item_values(item) for item in self.manager.items]
        self._set_table_values(self._sorted_values(values_list))
        self._apply_search()

    def _sorted_items(self, items):
        if self.preserve_order:
            return list(items)
        return sorted(items, key=lambda item: self._sort_key(self.manager.item_values(item)))

    def _sorted_values(self, values_list: List[List[str]]) -> List[List[str]]:
        if self.preserve_order:
            return list(values_list)
        return sorted(values_list, key=self._sort_key)

    def _sort_key(self, values: List[str]):
        source = values[1] if (self.enable_column and len(values) > 1) else (values[0] if values else "")
        return str(source).casefold()

    def _set_table_values(self, values_list: List[List[str]]):
        self._item_refresh_timer.stop()
        self._pending_item_refresh = False
        self._transient_search_rows.clear()
        self._updating_table = True
        try:
            self.table.setRowCount(0)
            for values in values_list:
                self._add_table_row(values)
            self._mark_conflicts()
        finally:
            self._updating_table = False
        header = self.table.horizontalHeader()
        if isinstance(header, _CheckableHeader):
            header.refresh_header_state()

    def _add_table_row(self, values: Optional[List[str]] = None):
        values = list(values or [""] * self.value_column_count)
        row = self.table.rowCount()
        self.table.insertRow(row)
        for col, val in enumerate(values[: self.value_column_count]):
            self._set_cell(row, col, val)
        for col in range(self.value_column_count, len(self.column_labels)):
            item = QTableWidgetItem("")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row, col, item)

    def _set_cell(self, row: int, col: int, val):
        # 启用列（第 0 列）：使用 Fluent CheckBox 适配深色模式
        if self.enable_column and col == 0:
            checkbox = CheckBox()
            checkbox.setChecked(str(val).strip().lower() not in ("false", "0", "no", "off", ""))
            checkbox.stateChanged.connect(self._on_checkbox_state_changed)

            container = QWidget()
            container.setAutoFillBackground(False)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(checkbox)

            self.table.setCellWidget(row, col, container)
            return
        # 普通文本列
        self.table.setItem(row, col, QTableWidgetItem(str(val)))

    def _apply_search_if_active(self, *_):
        if self.search_edit.text().strip():
            self._apply_search()

    def _apply_search(self, *_):
        if self._updating_table or not hasattr(self, "search_edit"):
            return
        if self.preserve_order:
            # 顺序即执行顺序：搜索只隐藏不相关行，绝不按相关性重排。
            self._apply_search_visibility(self._search_query())
            return

        query = self._search_query()
        values_list = self._collect_values()
        if query:
            values_list = sorted(
                values_list,
                key=lambda values: self._search_sort_key(values, query),
            )
        else:
            values_list = self._sorted_values(values_list)
        self._set_table_values(values_list)
        self._apply_search_visibility(query)
        if query:
            self.table.scrollToTop()

    def _on_search_changed(self, *_):
        self._transient_search_rows.clear()
        self._apply_search()

    def _search_query(self) -> str:
        return unicodedata.normalize("NFC", self.search_edit.text().strip()).casefold()

    def _apply_search_visibility(self, query: str) -> None:
        for row in range(self.table.rowCount()):
            self._apply_search_to_row(row, query)

    def _apply_search_to_row(self, row: int, query: Optional[str] = None) -> None:
        if query is None:
            query = self._search_query()
        if query and self._is_transient_search_row(row):
            self.table.setRowHidden(row, False)
            return
        self.table.setRowHidden(
            row,
            bool(query) and not self._search_matches(self._row_values(row), query),
        )

    def _is_transient_search_row(self, row: int) -> bool:
        self._transient_search_rows = {
            index for index in self._transient_search_rows if index.isValid()
        }
        source_index = QPersistentModelIndex(
            self.table.model().index(row, self._source_column)
        )
        return source_index in self._transient_search_rows

    def _search_matches(self, values: List[str], query: str) -> bool:
        return not query or any(query in value for value in self._searchable_values(values))

    def _searchable_values(self, values: List[str]) -> List[str]:
        # 只分别检查源/目标两列：不能让关键字跨列拼接，也不能让启用列参与搜索。
        return [
            unicodedata.normalize("NFC", str(values[column])).casefold()
            for column in (self._source_column, self._target_column)
            if column < len(values)
        ]

    def _search_sort_key(self, values: List[str], query: str) -> Tuple[int, int, str]:
        text_values = self._searchable_values(values)
        source_key = self._sort_key(values)
        if not query:
            return (0, 0, source_key)
        if any(value == query for value in text_values):
            return (0, 0, source_key)
        if any(value.startswith(query) for value in text_values):
            return (1, 0, source_key)
        positions = [value.find(query) for value in text_values if query in value]
        if positions:
            return (2, min(positions), source_key)
        return (5, 0, source_key)

    def _collect_values(self) -> List[List[str]]:
        return [self._row_values(row) for row in range(self.table.rowCount())]

    def _row_values(self, row: int) -> List[str]:
        values = []
        for col in range(self.value_column_count):
            if self.enable_column and col == 0:
                checkbox = _checkbox_from_cell(self.table, row, col)
                if checkbox is not None:
                    values.append("true" if checkbox.isChecked() else "false")
                else:
                    item = self.table.item(row, col)
                    checked = item is not None and item.checkState() == Qt.CheckState.Checked
                    values.append("true" if checked else "false")
                continue
            widget = self.table.cellWidget(row, col)
            if isinstance(widget, ComboBox):
                values.append(widget.currentText())
                continue
            item = self.table.item(row, col)
            values.append((item.text() if item else "").strip())
        return values

    def _collect_items(self):
        items = []
        for row, values in enumerate(self._collect_values()):
            try:
                items.append(self.manager.new_item(values))
            except Exception as e:
                logger.warning("忽略无效行 %s: %s", row, e)
        return items

    def _on_import(self):
        path, _ = FileDialog.getOpenFileName(
            self, "导入 JSON", "", "JSON 文件 (*.json)"
        )
        if path:
            self.import_from(path)

    def import_from(self, path: str) -> bool:
        """导入只更新对话框草稿：点击“取消”必须能把它整个丢掉。"""
        try:
            items = self.manager.read_items(path)
        except Exception as e:
            InfoBar.error(title="导入错误", content=str(e), parent=self, duration=-1)
            return False
        values_list = [self.manager.item_values(item) for item in items]
        self._set_table_values(self._sorted_values(values_list))
        self._apply_search()
        self._on_draft_changed()
        return True

    def _on_export(self):
        path, _ = FileDialog.getSaveFileName(
            self, "导出 JSON", "", "JSON 文件 (*.json)"
        )
        if path:
            self.export_to(path)

    def export_to(self, path: str) -> bool:
        """从草稿序列化；不经过 live manager，因此导出不再是一次隐式提交。"""
        try:
            items = self._sorted_items(self._collect_items())
            if self.manager._section_name == "glossary":
                from gui.common_word_warning import approve_glossary
                from core.terms.common_word_risk import rules_digest
                decision = approve_glossary(items, "export", str(path), self)
                if decision is None:
                    return False
                if rules_digest(self._sorted_items(self._collect_items())) != decision.input_rules_digest:
                    raise ValueError("草稿已变化，请重新导出")
                self.manager.export_items(items, path, decision=decision)
            else:
                self.manager.export_items(items, path)
            return True
        except Exception as e:
            InfoBar.error(title="导出错误", content=str(e), parent=self, duration=-1)
            return False

    def _on_draft_changed(self):
        """子类挂钩：草稿发生变化时重新计算派生列。"""
        return None

    def _on_add(self):
        row = self.table.rowCount()
        self._add_table_row()
        # 过滤中的新空行是用户下一步要填写的草稿，必须保持可见可编辑；下次改变
        # 查询时它会按普通空记录处理。
        if self._search_query():
            source_index = self.table.model().index(row, self._source_column)
            self._transient_search_rows.add(QPersistentModelIndex(source_index))
            self.table.setRowHidden(row, False)
        self.table.scrollToBottom()
        self._refresh_conflict_marks()
        header = self.table.horizontalHeader()
        if isinstance(header, _CheckableHeader):
            header.refresh_header_state()

    def _on_delete(self):
        rows = sorted(set(idx.row() for idx in self.table.selectedIndexes()), reverse=True)
        for row in rows:
            self.table.removeRow(row)
        # 删掉一行可能让剩下那条不再冲突；行号也整体前移，tooltip 必须重算。
        # 这里不需要改调 `_apply_search()`：`removeRow` 会连同该 section 的隐藏标记一起
        # 删除，剩余行的标记跟着行走不会错位；而搜索命中只取决于该行自身的值，删别的行
        # 不会改变它。实测两种写法的行数、值、隐藏状态、tooltip 完全一致，改调
        # `_apply_search()` 只会额外重排、重建表格并滚回顶部。见下方回归测试。
        self._refresh_conflict_marks()
        header = self.table.horizontalHeader()
        if isinstance(header, _CheckableHeader):
            header.refresh_header_state()

    def _on_ok(self):
        # 加载失败时内存视图是不完整的，写回去等于删掉无法解析的记录。
        if getattr(self.manager, "load_failed", False):
            InfoBar.warning(
                title="只读模式",
                content="词表加载失败，已阻止写回以免覆盖无法解析的记录。",
                parent=self, duration=6000,
            )
            return
        items = self._sorted_items(self._collect_items())
        if self.manager._section_name == "glossary":
            from gui.common_word_warning import approve_glossary
            from core.terms.common_word_risk import rules_digest
            try:
                self.risk_decision = approve_glossary(items, "save", self.manager.default_path, self)
                if self.risk_decision is None:
                    return
                if rules_digest(self._sorted_items(self._collect_items())) != self.risk_decision.input_rules_digest:
                    raise ValueError("草稿已变化，请重新保存")
            except Exception as exc:
                InfoBar.error(title="保存检查失败", content=str(exc), parent=self, duration=-1)
                return
        if self.manager._section_name == "glossary":
            self.pending_items = items
        else:
            self.manager.set_items(items)
        self.accept()
