"""添加到字段替换 / 专有名词表的独立确认窗口。

点「添加到…」不会直接写库——必须先经过这里，用户可以改内容再保存。两种表的
差别只有一条：字段替换的目标文本必填（源和目标都用于英文人名纠错，空目标会
让后处理删掉命中文本），专有名词的目标允许为空（表示"这是专名，但未指定译名"）。

判重在各自的表内进行，key 是 ``trim + Unicode NFC + casefold(source)``，
因此 ``Wembuu`` / ``wembuu`` / `` Wembuu `` 是同一条。命中已有项时先提示、
显示已有目标值，用户确认后**就地更新**，不创建重复条目也不改变它的位置。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Sequence

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
)
from qfluentwidgets import InfoBar, LineEdit, PushButton

from core.terms.matching import rule_key
from core.terms.glossary_save import SaveDecision
from gui.components.responsive_widgets import ResponsiveComboBox
from gui.native_title_bar import install_native_title_bar_sync

logger = logging.getLogger(__name__)

TARGET_GLOSSARY = "glossary"
TARGET_PROPER_NOUN = "proper_noun"

#: 建议下拉框的首项：占位，绝不自动选中任何一条 Hunspell 建议。
_NO_SUGGESTION = "（不使用建议）"


@dataclass(frozen=True)
class TermConfirmation:
    """用户确认后的结果。"""

    table: str
    source: str
    target: str
    updated_existing: bool = False
    risk_decision: SaveDecision | None = None


class TermConfirmationDialog(QDialog):
    """字段替换 / 专有名词的共用确认窗口。"""

    def __init__(
        self,
        table: str,
        source_text: str,
        manager,
        parent=None,
        suggestions: Sequence[str] = (),
        context: str = "",
    ):
        super().__init__(parent)
        self.table = table
        self.manager = manager
        self._suggestions = tuple(suggestions)
        self._context = context
        self._result: Optional[TermConfirmation] = None
        self._existing_index = -1

        is_glossary = table == TARGET_GLOSSARY
        self.setWindowTitle("添加到字段替换" if is_glossary else "添加到专有名词表")
        self.setMinimumWidth(520)
        install_native_title_bar_sync(self)
        self._init_ui(source_text)
        self._refresh_existing()

    # -- UI ----------------------------------------------------------------
    def _init_ui(self, source_text: str) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        if self.table == TARGET_GLOSSARY:
            hint = (
                "源文本和目标文本都用于英文人名纠错，不代表翻译映射。\n"
                "左侧是可能出现的错误/变体拼写，右侧是规范英文拼写。"
            )
        else:
            hint = (
                "目标文本可以留空。留空表示「这是专有名词，但未指定译名」，\n"
                "由模型结合上下文自行决定翻译、音译或保留。"
            )
        hint_label = QLabel(hint)
        hint_label.setWordWrap(True)
        hint_label.setProperty("muted", True)
        layout.addWidget(hint_label)

        if self._context:
            context_label = QLabel(f"上下文: {self._context}")
            context_label.setWordWrap(True)
            context_label.setProperty("muted", True)
            context_label.setAccessibleName("检测结果上下文")
            layout.addWidget(context_label)

        form = QFormLayout()
        form.setSpacing(10)
        self.source_edit = LineEdit()
        self.source_edit.setText(source_text)
        self.source_edit.setAccessibleName("源文本")
        self.source_edit.textChanged.connect(self._on_source_changed)
        form.addRow("源文本", self.source_edit)

        self.target_edit = LineEdit()
        self.target_edit.setAccessibleName("目标文本")
        self.target_edit.setPlaceholderText(
            "必填：规范英文拼写"
            if self.table == TARGET_GLOSSARY
            else "可留空：仅声明这是专有名词"
        )
        self.target_edit.textChanged.connect(self._update_ok_enabled)
        form.addRow("目标文本", self.target_edit)

        if self._suggestions:
            self.suggestion_combo = ResponsiveComboBox()
            # 首项是占位符：拼写建议只是候选，绝不自动填进目标文本。
            self.suggestion_combo.addItems([_NO_SUGGESTION, *self._suggestions])
            self.suggestion_combo.setCurrentIndex(0)
            self.suggestion_combo.setAccessibleName("拼写建议")
            self.suggestion_combo.currentIndexChanged.connect(self._on_suggestion_picked)
            form.addRow("拼写建议", self.suggestion_combo)
        else:
            self.suggestion_combo = None

        layout.addLayout(form)

        self.existing_label = QLabel("")
        self.existing_label.setWordWrap(True)
        self.existing_label.setAccessibleName("已存在提示")
        layout.addWidget(self.existing_label)

        button_row = QHBoxLayout()
        button_row.addStretch()
        self.btn_ok = PushButton("保存")
        self.btn_cancel = PushButton("取消")
        self.btn_ok.clicked.connect(self._on_ok)
        self.btn_cancel.clicked.connect(self.reject)
        button_row.addWidget(self.btn_ok)
        button_row.addWidget(self.btn_cancel)
        layout.addLayout(button_row)

        self._update_ok_enabled()

    # -- 判重 --------------------------------------------------------------
    def _on_source_changed(self, *_args) -> None:
        self._refresh_existing()
        self._update_ok_enabled()

    def _refresh_existing(self) -> None:
        source = self.source_edit.text()
        self._existing_index = (
            self.manager.find_index_by_source(source) if rule_key(source) else -1
        )
        if self._existing_index < 0:
            self.existing_label.setText("")
            self.btn_ok.setText("保存")
            return
        existing = self.manager.items[self._existing_index]
        current_target = getattr(existing, "target", "") or "（空）"
        self.existing_label.setText(
            f"该源文本已存在（第 {self._existing_index + 1} 条），"
            f"已有目标值：{current_target}。确认后将更新这一条，不会新增重复条目。"
        )
        self.btn_ok.setText("更新已有项")

    def _on_suggestion_picked(self, index: int) -> None:
        if self.suggestion_combo is None or index <= 0:
            return
        self.target_edit.setText(self.suggestion_combo.currentText())

    def _update_ok_enabled(self, *_args) -> None:
        has_source = bool(rule_key(self.source_edit.text()))
        if self.table == TARGET_GLOSSARY:
            # 空目标会让译后替换删掉命中文本，所以字段替换必须填目标。
            self.btn_ok.setEnabled(has_source and bool(self.target_edit.text().strip()))
        else:
            self.btn_ok.setEnabled(has_source)

    # -- 确认 --------------------------------------------------------------
    def _on_ok(self) -> None:
        source = self.source_edit.text().strip()
        target = self.target_edit.text().strip()
        if not source:
            InfoBar.warning(
                title="源文本为空", content="请填写源文本。", parent=self, duration=3000
            )
            return
        if self.table == TARGET_GLOSSARY and not target:
            InfoBar.warning(
                title="目标文本必填",
                content="字段替换的目标文本用于英文人名纠错，不能为空。",
                parent=self,
                duration=4000,
            )
            return
        decision = None
        if self.table == TARGET_GLOSSARY:
            from gui.common_word_warning import approve_glossary
            from core.terms.common_word_risk import rules_digest
            try:
                candidates = self.manager.candidate_upsert(source, target)
                decision = approve_glossary(candidates, "save", self.manager.default_path, self)
                if decision is None:
                    return
                if (source != self.source_edit.text().strip() or target != self.target_edit.text().strip()
                        or rules_digest(self.manager.candidate_upsert(source, target)) != decision.input_rules_digest):
                    raise ValueError("规则草稿已变化，请重新保存")
            except Exception as exc:
                InfoBar.error(title="保存检查失败", content=str(exc), parent=self, duration=-1)
                return
        self._result = TermConfirmation(
            table=self.table,
            source=source,
            target=target,
            updated_existing=self._existing_index >= 0,
            risk_decision=decision,
        )
        self.accept()

    def confirmation(self) -> Optional[TermConfirmation]:
        """用户确认后的结果；取消时返回 ``None``。"""
        return self._result
