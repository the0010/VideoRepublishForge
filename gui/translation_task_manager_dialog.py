"""On-demand task catalog for translation documents."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import PurePath
from gui.animated_visibility import set_animated_visible
from typing import Any, Iterable

from PyQt5.QtCore import QItemSelectionModel, Qt, pyqtSignal
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QAction,
    QDialog,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QShortcut,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    ComboBox,
    PrimaryPushButton,
    PushButton,
    SearchLineEdit,
    TransparentPushButton,
)

from gui.native_title_bar import install_native_title_bar_sync
from gui.fluent_theme import apply_primary_button_style
from gui.translation_workspace_model import (
    TranslationDocumentView,
    coerce_document_view,
    document_status_label,
)


class TranslationTaskActions:
    """Shared task intents and capability rules for embedded and legacy views."""

    _FILTERS = (
        ("当前任务", "current"),
        ("全部记录", "all"),
        ("等待", "waiting"),
        ("翻译中", "running"),
        ("已暂停／可继续", "paused"),
        ("失败／未完成", "failed"),
        ("已完成", "completed"),
        ("已移除但保留断点", "hidden"),
    )

    def _refresh_actions(self, *_args) -> None:
        ids = self.selected_document_ids()
        views = [self._views[document_id] for document_id in ids if document_id in self._views]
        active_views = [view for view in views if view.visible]
        hidden_views = [view for view in views if not view.visible]
        active_states = {view.normalized_status for view in active_views}
        self.selection_count_label.setText(f"已选 {len(ids)} 项")
        self.btn_continue.setEnabled(
            bool(active_views)
            and any(
                view.effective_untranslated_count > 0
                or view.has_incomplete_operation
                or view.conflict
                or view.source_missing
                or view.source_changed
                or view.source_conflict
                for view in active_views
            )
        )
        self.btn_pause_selected.setEnabled(
            any(
                state in {"queued", "waiting", "preparing", "running"}
                for state in active_states
            )
        )
        self.btn_export.setEnabled(any(view.translated_count > 0 for view in views))
        self.action_view.setEnabled(len(active_views) == 1 and len(ids) == 1)
        self.action_pause_all.setEnabled(
            any(
                view.normalized_status
                in {"queued", "waiting", "preparing", "running", "stop_requested", "draining"}
                for view in self._views.values()
            )
        )
        self.action_forget.setEnabled(bool(active_views))
        self.action_restore.setEnabled(bool(hidden_views))
        self.action_delete.setEnabled(bool(ids))
        self.action_cleanup.setEnabled(
            any(
                view.normalized_status == "completed"
                for view in self._views.values()
                if view.visible
            )
        )

    def _request_continue(self) -> None:
        ids = self._visible_selected_ids()
        if ids:
            self.continueRequested.emit(ids)

    def _request_pause_selected(self) -> None:
        ids = self._visible_selected_ids()
        if ids:
            self.pauseSelectedRequested.emit(ids)

    def _request_export(self) -> None:
        ids = self.selected_document_ids()
        if ids:
            self.exportRequested.emit(ids)

    def _request_forget(self) -> None:
        ids = self._visible_selected_ids()
        if ids:
            self.forgetRequested.emit(ids, False)

    def _request_restore(self) -> None:
        hidden = self._hidden_selected_ids()
        if hidden:
            self.restoreRequested.emit(hidden)

    def _request_delete(self) -> None:
        ids = self.selected_document_ids()
        if not ids:
            return
        answer = QMessageBox.question(
            self,
            "删除翻译记录和断点",
            f"确定删除所选 {len(ids)} 项的本机翻译记录和断点吗？源字幕、视频和导出文件不会被删除。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer == QMessageBox.Yes:
            self.forgetRequested.emit(ids, True)

    def _request_cleanup_completed(self) -> None:
        ids = tuple(
            document_id
            for document_id in self._ordered_ids
            if document_id in self._views
            and self._views[document_id].visible
            and self._views[document_id].normalized_status == "completed"
        )
        if ids:
            self.forgetRequested.emit(ids, False)

    def _visible_selected_ids(self) -> tuple[str, ...]:
        return tuple(
            document_id
            for document_id in self.selected_document_ids()
            if document_id in self._views and self._views[document_id].visible
        )

    def _hidden_selected_ids(self) -> tuple[str, ...]:
        return tuple(
            document_id
            for document_id in self.selected_document_ids()
            if document_id in self._views and not self._views[document_id].visible
        )


class TranslationTaskManagerDialog(TranslationTaskActions, QDialog):
    """Searchable task catalog that emits intent to MainWindow."""

    viewRequested = pyqtSignal(str)
    continueRequested = pyqtSignal(tuple)
    pauseSelectedRequested = pyqtSignal(tuple)
    pauseAllRequested = pyqtSignal()
    forgetRequested = pyqtSignal(tuple, bool)
    restoreRequested = pyqtSignal(tuple)
    exportRequested = pyqtSignal(tuple)

    _COLUMNS = ("字幕文件", "状态", "已译／总数")


    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        document_views: Iterable[Any] = (),
        hidden_document_views: Iterable[Any] = (),
    ) -> None:
        super().__init__(parent)
        self.setObjectName("translationTaskManagerDialog")
        self.setWindowTitle("管理翻译任务")
        self.setMinimumWidth(660)
        self.resize(820, 520)
        install_native_title_bar_sync(self)
        self._views: dict[str, TranslationDocumentView] = {}
        self._ordered_ids: list[str] = []
        self._building_table = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)

        toolbar = QHBoxLayout()
        self.search_edit = SearchLineEdit(self)
        self.search_edit.setPlaceholderText("搜索字幕文件名或路径")
        self.search_edit.setClearButtonEnabled(True)
        self.filter_combo = ComboBox(self)
        for label, value in self._FILTERS:
            self.filter_combo.addItem(label, userData=value)
        toolbar.addWidget(self.search_edit, 1)
        toolbar.addWidget(self.filter_combo)
        outer.addLayout(toolbar)

        self.table = QTableWidget(0, len(self._COLUMNS), self)
        self.table.setHorizontalHeaderLabels(self._COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(False)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 126)
        self.table.setColumnWidth(2, 112)
        self.table.setMinimumWidth(0)
        self.table.setToolTip("单击选择，Ctrl/Shift 多选，双击查看，Ctrl+A 全选当前可见项。")
        outer.addWidget(self.table, 1)

        self.selection_count_label = QLabel("已选 0 项", self)
        selection_row = QHBoxLayout()
        selection_row.addWidget(self.selection_count_label)
        selection_row.addStretch(1)
        self.btn_select_all = PushButton("全选／取消全选", self)
        self.btn_details = TransparentPushButton("详情", self)
        self.btn_details.setCheckable(True)
        selection_row.addWidget(self.btn_select_all)
        selection_row.addWidget(self.btn_details)
        outer.addLayout(selection_row)

        self.detail_edit = QPlainTextEdit(self)
        self.detail_edit.setObjectName("translationTaskDetails")
        self.detail_edit.setReadOnly(True)
        self.detail_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.detail_edit.setMinimumHeight(52)
        self.detail_edit.setMaximumHeight(96)
        self.detail_edit.setPlaceholderText("选择字幕可查看路径、来源、进度和错误详情。")
        self.detail_edit.setVisible(False)
        outer.addWidget(self.detail_edit)

        action_row = QHBoxLayout()
        self.btn_continue = PrimaryPushButton("开始／继续", self)
        apply_primary_button_style(self.btn_continue)
        self.btn_pause_selected = PushButton("暂停所选", self)
        self.btn_export = PushButton("导出译文", self)
        self.btn_more = PushButton("更多", self)
        self.btn_close = PushButton("关闭", self)
        action_row.addWidget(self.btn_continue)
        action_row.addWidget(self.btn_pause_selected)
        action_row.addWidget(self.btn_export)
        action_row.addWidget(self.btn_more)
        action_row.addStretch(1)
        action_row.addWidget(self.btn_close)
        outer.addLayout(action_row)

        self.more_menu = self.btn_more.menu()
        if self.more_menu is None:
            from PyQt5.QtWidgets import QMenu

            self.more_menu = QMenu(self.btn_more)
            self.btn_more.setMenu(self.more_menu)
        self.action_view = self.more_menu.addAction("查看字幕")
        self.action_pause_all = self.more_menu.addAction("暂停全部")
        self.more_menu.addSeparator()
        self.action_forget = self.more_menu.addAction("仅移除记录")
        self.action_restore = self.more_menu.addAction("恢复记录")
        self.action_delete = self.more_menu.addAction("删除记录和断点")
        self.action_delete.setProperty("danger", True)
        self.action_cleanup = QAction("清理已完成", self)

        # Keep the historical action names available to callers and UI tests.
        self.btn_view = self.action_view
        self.btn_pause_all = self.action_pause_all
        self.btn_forget = self.action_forget
        self.btn_restore = self.action_restore
        self.btn_delete = self.action_delete
        self.btn_cleanup = self.action_cleanup

        self.search_edit.textChanged.connect(self._apply_filter)
        self.filter_combo.currentIndexChanged.connect(self._apply_filter)
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.table.currentCellChanged.connect(self._refresh_detail)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        self.btn_continue.clicked.connect(self._request_continue)
        self.btn_pause_selected.clicked.connect(self._request_pause_selected)
        self.btn_export.clicked.connect(self._request_export)
        self.btn_select_all.clicked.connect(self._toggle_visible_selection)
        self.btn_details.toggled.connect(self._toggle_details)
        self.btn_close.clicked.connect(self.accept)
        self.action_view.triggered.connect(self._request_view)
        self.action_pause_all.triggered.connect(
            lambda _checked=False: self.pauseAllRequested.emit()
        )
        self.action_forget.triggered.connect(
            lambda _checked=False: self._request_forget()
        )
        self.action_restore.triggered.connect(
            lambda _checked=False: self._request_restore()
        )
        self.action_delete.triggered.connect(
            lambda _checked=False: self._request_delete()
        )
        self.action_cleanup.triggered.connect(
            lambda _checked=False: self._request_cleanup_completed()
        )

        select_all = QShortcut(QKeySequence.SelectAll, self.table)
        select_all.activated.connect(self._toggle_visible_selection)
        clear_selection = QShortcut(QKeySequence("Ctrl+Shift+A"), self.table)
        clear_selection.activated.connect(self.table.clearSelection)
        self._select_all_shortcut = select_all
        self._clear_selection_shortcut = clear_selection

        self.set_documents(document_views, hidden_document_views)

    def set_documents(
        self,
        document_views: Iterable[Any],
        hidden_document_views: Iterable[Any] = (),
    ) -> None:
        """Refresh rows while restoring visible selections by stable ID."""

        selected_ids = set(self.selected_document_ids()) if hasattr(self, "table") else set()
        current_id = self._current_document_id() if hasattr(self, "table") else None
        scroll_bar = self.table.verticalScrollBar() if hasattr(self, "table") else None
        scroll_value = scroll_bar.value() if scroll_bar is not None else 0

        visible = [coerce_document_view(item) for item in document_views]
        hidden = [coerce_document_view(item) for item in hidden_document_views]
        hidden = [
            view
            if not view.visible or view.normalized_status == "hidden"
            else replace(view, visible=False, status="hidden")
            for view in hidden
        ]
        all_views = [view for view in visible if view.visible] + hidden
        all_views = [view for view in all_views if view.document_id]
        self._views = {view.document_id: view for view in all_views}
        self._ordered_ids = [view.document_id for view in all_views]

        self._building_table = True
        blocked = self.table.blockSignals(True)
        try:
            self.table.setRowCount(0)
            for view in all_views:
                row = self.table.rowCount()
                self.table.insertRow(row)
                self.table.setRowHeight(row, 32)
                tooltip = _details_for_view(view)
                name_item = _text_item(view.display_name or _path_name(view.path), tooltip)
                name_item.setData(Qt.ItemDataRole.UserRole, view.document_id)
                self.table.setItem(row, 0, name_item)
                self.table.setItem(
                    row, 1, _text_item(document_status_label(view.status), tooltip)
                )
                self.table.setItem(
                    row,
                    2,
                    _text_item(f"{view.translated_count}/{view.total_count}", tooltip),
                )
        finally:
            self.table.blockSignals(blocked)
            self._building_table = False

        self._apply_filter(refresh=False)
        for row, document_id in enumerate(self._ordered_ids):
            if document_id in selected_ids and not self.table.isRowHidden(row):
                self.table.selectionModel().select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

        current_row = self._row_for_id(current_id) if current_id else -1
        if current_row >= 0 and not self.table.isRowHidden(current_row):
            self.table.setCurrentCell(
                current_row, 0, QItemSelectionModel.NoUpdate
            )
        else:
            selected_rows = self.table.selectionModel().selectedRows()
            replacement_row = selected_rows[0].row() if selected_rows else -1
            if replacement_row < 0:
                replacement_row = next(
                    (
                        row
                        for row in range(self.table.rowCount())
                        if not self.table.isRowHidden(row)
                    ),
                    -1,
                )
            self.table.setCurrentCell(
                replacement_row, 0, QItemSelectionModel.NoUpdate
            )

        if scroll_bar is not None:
            scroll_bar.setValue(min(scroll_value, scroll_bar.maximum()))
        self._refresh_actions()
        self._refresh_detail()

    def selected_document_ids(self) -> tuple[str, ...]:
        selected_rows = {
            index.row() for index in self.table.selectionModel().selectedRows()
        }
        selected_ids = {
            self._row_document_id(row)
            for row in selected_rows
            if not self.table.isRowHidden(row)
        }
        return tuple(
            document_id
            for document_id in self._ordered_ids
            if document_id in selected_ids
        )

    def _apply_filter(self, *_args, refresh: bool = True) -> None:
        query = self.search_edit.text().strip().casefold()
        filter_key = self.filter_combo.currentData()
        selection = self.table.selectionModel()
        current_row = self.table.currentRow()
        for row in range(self.table.rowCount()):
            document_id = self._row_document_id(row)
            view = self._views.get(document_id or "")
            if view is None:
                visible = False
            else:
                searchable = f"{view.display_name} {view.path}".casefold()
                visible = (not query or query in searchable) and _matches_filter(
                    view, filter_key
                )
            self.table.setRowHidden(row, not visible)
            if not visible:
                selection.select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Deselect | QItemSelectionModel.Rows,
                )

        if current_row >= 0 and self.table.isRowHidden(current_row):
            self.table.setCurrentCell(-1, -1, QItemSelectionModel.NoUpdate)
        if refresh:
            self._refresh_actions()
            self._refresh_detail()

    def _refresh_detail(self, *_args) -> None:
        row = self.table.currentRow()
        if row < 0 or self.table.isRowHidden(row):
            self.detail_edit.clear()
            return
        view = self._views.get(self._row_document_id(row) or "")
        self.detail_edit.setPlainText(_details_for_view(view) if view is not None else "")

    def _toggle_visible_selection(self) -> None:
        visible_rows = [
            row for row in range(self.table.rowCount()) if not self.table.isRowHidden(row)
        ]
        selected = {
            index.row() for index in self.table.selectionModel().selectedRows()
        }
        if visible_rows and all(row in selected for row in visible_rows):
            self.table.clearSelection()
            return
        self.table.clearSelection()
        for row in visible_rows:
            self.table.selectionModel().select(
                self.table.model().index(row, 0),
                QItemSelectionModel.Select | QItemSelectionModel.Rows,
            )

    def _toggle_details(self, expanded: bool) -> None:
        set_animated_visible(self.detail_edit, bool(expanded))
        self.btn_details.setText("收起详情" if expanded else "详情")

    def _request_view(self, *_args) -> None:
        ids = self.selected_document_ids()
        if len(ids) == 1 and ids[0] in self._views and self._views[ids[0]].visible:
            self.viewRequested.emit(ids[0])
            self.accept()

    def _on_row_double_clicked(self, row: int, _column: int) -> None:
        if row < 0 or self.table.isRowHidden(row):
            return
        document_id = self._row_document_id(row)
        view = self._views.get(document_id or "")
        if document_id and view is not None and view.visible:
            self.viewRequested.emit(document_id)
            self.accept()

    def _row_document_id(self, row: int) -> str | None:
        item = self.table.item(row, 0) if row >= 0 else None
        value = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return str(value) if value else None

    def _row_for_id(self, document_id: str | None) -> int:
        if not document_id:
            return -1
        for row in range(self.table.rowCount()):
            if self._row_document_id(row) == document_id:
                return row
        return -1

    def _current_document_id(self) -> str | None:
        return self._row_document_id(self.table.currentRow())


def _text_item(text: str, tooltip: str = "") -> QTableWidgetItem:
    item = QTableWidgetItem(str(text or ""))
    item.setToolTip(str(tooltip or text or ""))
    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
    return item


def _details_for_view(view: TranslationDocumentView | None) -> str:
    if view is None:
        return ""
    details = [
        f"字幕文件：{view.path}",
        f"来源：{_origin_label(view.origin)}",
        f"更新日期：{_format_updated_at(view.updated_at)}",
        f"状态：{document_status_label(view.status)}",
        f"已译：{view.translated_count} / 总数：{view.total_count}",
        f"已保存：{view.saved_count}" if view.persistent else "保存状态：本次内存",
    ]
    if view.pending_operation_summary:
        details.append(f"断点：{view.pending_operation_summary}")
    if view.error_summary:
        details.append(f"错误：{view.error_summary}")
    if view.source_video_path:
        details.append(f"对应视频：{view.source_video_path}")
    elif view.video_link_state:
        details.append(f"对应视频：{view.video_link_state}")
    if view.export_status != "none":
        details.append(f"导出：{view.export_status}")
        details.extend(view.export_paths)
    if view.export_error:
        details.append(f"导出错误：{view.export_error}")
    return "\n".join(details)


def _matches_filter(view: TranslationDocumentView, filter_key: str) -> bool:
    status = view.normalized_status
    if filter_key == "current":
        return view.visible
    if filter_key == "all":
        return True
    if filter_key == "waiting":
        return view.visible and status in {"idle", "queued", "waiting"}
    if filter_key == "running":
        return view.visible and status in {"preparing", "running", "stop_requested", "draining"}
    if filter_key == "paused":
        return view.visible and status in {"paused", "incomplete", "resumable", "deferred"}
    if filter_key == "failed":
        return view.visible and status in {"failed", "incomplete", "save_failed", "source_missing", "source_changed"}
    if filter_key == "completed":
        return view.visible and status == "completed"
    if filter_key == "hidden":
        return not view.visible or status == "hidden"
    return True


def _origin_label(origin: str) -> str:
    labels = {
        "manual": "手动导入",
        "online_video": "在线视频",
        "online_subtitle": "在线视频字幕",
        "whisper": "Whisper",
        "whisper_transcription": "Whisper",
        "subtitle_auto_link": "字幕关联",
        "restored": "已恢复",
    }
    return labels.get(origin, origin or "—")


def _path_name(path: str) -> str:
    return PurePath(path).name or path


def _format_updated_at(value: Any) -> str:
    if value in (None, ""):
        return "—"
    if isinstance(value, datetime):
        return value.astimezone().strftime("%Y-%m-%d %H:%M") if value.tzinfo else value.strftime("%Y-%m-%d %H:%M")
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
        text = str(value).strip()
        normalized = text.replace("Z", "+00:00")
        try:
            numeric = float(text)
        except ValueError:
            numeric = None
        if numeric is not None:
            return datetime.fromtimestamp(numeric).strftime("%Y-%m-%d %H:%M")
        parsed = datetime.fromisoformat(normalized)
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M") if parsed.tzinfo else parsed.strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, TypeError, ValueError):
        return str(value)
