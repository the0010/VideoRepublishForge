"""Default-cancel warning and one-use approval for glossary saves."""
from __future__ import annotations

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CheckBox, PushButton

from core.terms.common_word_risk import check_rules, rules_digest
from core.terms.glossary_save import SaveDecision, finalize_save_decision, validate_save
from core.terms.matching import Rule
from gui.fluent_dialogs import exec_modal
from gui.fluent_theme import apply_local_qss
from gui.native_title_bar import install_native_title_bar_sync


def effect_text(risk):
    prefix = "规则未启用。 " if not risk.enabled else ""
    if risk.effect_kind == "identical":
        return prefix + "源和目标相同，替换文本不变；仍会作为专名候选。"
    if risk.effect_kind == "case_only":
        return prefix + "只改变大小写，仍可能被模型当作专名。"
    return prefix + "普通句中的词可能被替换，或被模型误认为专名。"


class CommonWordWarningDialog(QDialog):
    def __init__(self, report, parent=None):
        super().__init__(parent)
        self.report = report
        self.disabled_rows: set[int] = set()
        self._updating_table = False
        self._row_resize_scheduled = False
        self._selectors: list[CheckBox] = []
        self._risks_by_view_row = list(report.risks)
        apply_local_qss(self)
        self.setWindowTitle("这些规则的源文本包含常用词" if report.status == "complete"
                            else "常用词检查未完成")
        self.resize(900, 520)
        install_native_title_bar_sync(self)

        layout = QVBoxLayout(self)
        self.summary_label = QLabel(self)
        self.summary_label.setTextFormat(Qt.PlainText)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        action_row = QHBoxLayout()
        self.close_all_button = PushButton("关闭全部风险项", self)
        self.restore_button = PushButton("恢复原状态", self)
        action_row.addWidget(self.close_all_button)
        action_row.addWidget(self.restore_button)
        action_row.addStretch()
        layout.addLayout(action_row)

        self.table = QTableWidget(self)
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(["保留启用", "原表行号", "源文本", "目标文本", "状态"])
        self.table.setRowCount(len(report.risks))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setWordWrap(True)
        self.table.verticalHeader().hide()
        self.table.setCornerButtonEnabled(False)
        header = self.table.horizontalHeader()
        for column in (0, 1, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        for column in (2, 3):
            header.setSectionResizeMode(column, QHeaderView.Stretch)

        available = report.status == "complete"
        self._updating_table = True
        try:
            for view_row, risk in enumerate(self._risks_by_view_row):
                selector = CheckBox(self.table)
                selector.setChecked(bool(risk.enabled))
                selector.setEnabled(available and bool(risk.enabled))
                selector.setAutoFillBackground(False)
                selector.setMinimumHeight(24)
                selector.stateChanged.connect(
                    lambda _state, row=view_row: self._on_selector_changed(row)
                )
                self._selectors.append(selector)

                cell = QWidget(self.table)
                cell.setAutoFillBackground(False)
                cell.setMinimumHeight(28)
                cell_layout = QHBoxLayout(cell)
                cell_layout.setContentsMargins(0, 0, 0, 0)
                cell_layout.setAlignment(Qt.AlignCenter)
                cell_layout.addWidget(selector)
                self.table.setCellWidget(view_row, 0, cell)

                risk_details = f"{effect_text(risk)}\n命中词：{risk.matched_entry}"
                values = [str(risk.row_index + 1), risk.source, risk.target]
                for column, value in enumerate(values, start=1):
                    item = QTableWidgetItem(value)
                    item.setToolTip(f"{value}\n{risk_details}")
                    self.table.setItem(view_row, column, item)
                status = QTableWidgetItem("未启用" if not risk.enabled else "启用")
                status.setFlags(status.flags() & ~Qt.ItemIsEditable)
                status.setToolTip(risk_details)
                self.table.setItem(view_row, 4, status)
        finally:
            self._updating_table = False
        for view_row in range(len(self._risks_by_view_row)):
            self._refresh_row_state(view_row)
        self.table.resizeColumnToContents(0)
        self.table.resizeRowsToContents()
        layout.addWidget(self.table)

        self.detail_label = QLabel(
            f"词表：{report.lexicon_version or '不可用'}。", self
        )
        self.detail_label.setProperty("muted", True)
        self.detail_label.setWordWrap(True)
        layout.addWidget(self.detail_label)

        button_row = QHBoxLayout()
        button_row.addStretch()
        self.return_button = PushButton("返回修改", self)
        self.save_button = PushButton(self)
        self.save_button.setAutoDefault(False)
        self.return_button.setAutoDefault(True)
        self.return_button.setDefault(True)
        self.return_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self.accept)
        button_row.addWidget(self.return_button)
        button_row.addWidget(self.save_button)
        layout.addLayout(button_row)

        self.close_all_button.clicked.connect(self.close_all)
        self.restore_button.clicked.connect(self.restore_original)
        for button in (self.close_all_button, self.restore_button):
            button.setAutoDefault(False)

        self._refresh_summary()
        self._refresh_controls()
        self.return_button.setFocus()

    def _on_selector_changed(self, view_row: int) -> None:
        if self._updating_table:
            return
        if self.report.status != "complete":
            self._selectors[view_row].setChecked(
                bool(self._risks_by_view_row[view_row].enabled)
            )
            return
        risk = self._risks_by_view_row[view_row]
        selector = self._selectors[view_row]
        if not risk.enabled:
            self._updating_table = True
            try:
                selector.setChecked(False)
            finally:
                self._updating_table = False
            return
        if selector.isChecked():
            self.disabled_rows.discard(risk.row_index)
        else:
            self.disabled_rows.add(risk.row_index)
        self._refresh_row_state(view_row)
        self._refresh_summary()
        self._refresh_controls()

    def _refresh_row_state(self, view_row: int) -> None:
        risk = self._risks_by_view_row[view_row]
        status = self.table.item(view_row, 4)
        pending = risk.enabled and risk.row_index in self.disabled_rows
        status.setText("待关闭" if pending else "启用" if risk.enabled else "未启用")
        if pending:
            current_effect = (
                f"待关闭，确认保存后生效。\n当前启用效果：{effect_text(risk)}"
            )
        else:
            current_effect = effect_text(risk)
        details = f"{current_effect}\n命中词：{risk.matched_entry}"
        self._selectors[view_row].setToolTip(details)
        for column in (1, 2, 3):
            item = self.table.item(view_row, column)
            item.setToolTip(f"{item.text()}\n{details}")
        status.setToolTip(details)

    def close_all(self) -> None:
        if self.report.status != "complete":
            return
        self._updating_table = True
        try:
            for view_row, risk in enumerate(self._risks_by_view_row):
                if risk.enabled:
                    self._selectors[view_row].setChecked(False)
        finally:
            self._updating_table = False
        self.disabled_rows = {
            risk.row_index for risk in self._risks_by_view_row if risk.enabled
        }
        for view_row in range(len(self._risks_by_view_row)):
            self._refresh_row_state(view_row)
        self._refresh_summary()
        self._refresh_controls()

    def restore_original(self) -> None:
        if self.report.status != "complete":
            return
        self._updating_table = True
        try:
            for view_row, risk in enumerate(self._risks_by_view_row):
                self._selectors[view_row].setChecked(bool(risk.enabled))
        finally:
            self._updating_table = False
        self.disabled_rows.clear()
        for view_row in range(len(self._risks_by_view_row)):
            self._refresh_row_state(view_row)
        self._refresh_summary()
        self._refresh_controls()

    def _refresh_summary(self) -> None:
        if self.report.status != "complete":
            self.summary_label.setText(
                "常用词检查未完成，无法判断本次规则。\n" + self.report.diagnostic
            )
            return
        enabled = sum(
            risk.enabled and risk.row_index not in self.disabled_rows
            for risk in self._risks_by_view_row
        )
        self.summary_label.setText(
            f"命中 {len(self.report.risks)} 条风险规则，其中 {enabled} 条保留启用，"
            f"{len(self.disabled_rows)} 条待关闭。取消勾选可关闭规则，确认保存后生效。"
        )

    def _refresh_controls(self) -> None:
        available = self.report.status == "complete"
        can_close_all = any(
            risk.enabled and self._selectors[view_row].isChecked()
            for view_row, risk in enumerate(self._risks_by_view_row)
        )
        self.close_all_button.setEnabled(available and can_close_all)
        self.restore_button.setEnabled(available and bool(self.disabled_rows))
        self.save_button.setText(
            "关闭并保存" if self.disabled_rows else
            "仍然保存" if available else "未检查仍然保存"
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_row_resize()

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule_row_resize()

    def _schedule_row_resize(self):
        if self._row_resize_scheduled or not hasattr(self, "table"):
            return
        self._row_resize_scheduled = True
        QTimer.singleShot(0, self._resize_rows_to_contents)

    def _resize_rows_to_contents(self):
        self._row_resize_scheduled = False
        self.table.resizeRowsToContents()
        for view_row in range(self.table.rowCount()):
            cell = self.table.cellWidget(view_row, 0)
            if cell is not None:
                height = max(cell.sizeHint().height(), self._selectors[view_row].sizeHint().height())
                self.table.setRowHeight(view_row, max(self.table.rowHeight(view_row), height))


def approve_glossary(rules, operation, target, parent=None):
    original_digest = rules_digest(rules)
    initial_report = check_rules(rules)
    disabled_rows: tuple[int, ...] = ()
    if initial_report.risks or initial_report.status != "complete":
        dialog = CommonWordWarningDialog(initial_report, parent)
        if exec_modal(dialog, "CommonWordWarningDialog", parent) != QDialog.Accepted:
            return None
        disabled_rows = tuple(sorted(dialog.disabled_rows))

    return finalize_save_decision(
        rules, operation, target,
        initial_report=initial_report, original_digest=original_digest,
        disabled_rows=disabled_rows,
    )
