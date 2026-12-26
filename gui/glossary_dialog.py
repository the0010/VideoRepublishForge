"""字段替换管理对话框。

只有三列：启用 / 源文本 / 目标文本。逐条匹配模式已经删除——三个处理阶段各自
使用固定算法（翻译前精确、提示词相似度、译后 80% 模糊）。

**行顺序就是执行顺序**：规则按表中的持久化顺序依次执行并允许级联
（``A -> B``、``B -> C`` 让 ``A`` 最终得到 ``C``），所以这个对话框不排序，
只提供上移/下移。
"""

from __future__ import annotations

import logging
from typing import List

from PyQt5.QtWidgets import QHBoxLayout, QLabel
from qfluentwidgets import PushButton

from subforge_app.glossary_manager import GlossaryManager
from gui.term_table_dialog import TermTableDialog

logger = logging.getLogger(__name__)


class GlossaryDialog(TermTableDialog):
    def __init__(self, glossary: GlossaryManager, parent=None, source_language: str = "English"):
        self._source_language = source_language
        super().__init__(
            manager=glossary,
            column_labels=["启用", "源文本", "目标文本"],
            title="字段替换管理",
            enable_column=True,
            preserve_order=True,
            parent=parent,
        )

    def _init_ui(self):
        super()._init_ui()
        row = QHBoxLayout()
        hint = QLabel(
            "规则按表中顺序依次执行并允许级联；更新已有项时保持其原位置。"
        )
        hint.setProperty("muted", True)
        hint.setWordWrap(True)
        row.addWidget(hint)
        row.addStretch()

        self.btn_move_up = PushButton("上移")
        self.btn_move_up.setAccessibleName("上移规则")
        self.btn_move_up.clicked.connect(lambda: self._move_selected(-1))
        self.btn_move_down = PushButton("下移")
        self.btn_move_down.setAccessibleName("下移规则")
        self.btn_move_down.clicked.connect(lambda: self._move_selected(1))
        row.addWidget(self.btn_move_up)
        row.addWidget(self.btn_move_down)

        # 插在搜索框上方，靠近表格但不挤占按钮行。
        self.layout().insertLayout(2, row)

    def _move_selected(self, delta: int) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if len(rows) != 1:
            return
        row = rows[0]
        target = row + delta
        if not (0 <= target < self.table.rowCount()):
            return
        values = self._collect_values()
        values[row], values[target] = values[target], values[row]
        self._set_table_values(values)
        # `_set_table_values` 从 `setRowCount(0)` 重建整张表，隐藏标记随之全部清空，
        # 而搜索框里的查询还在——不补这一下，用户会看到「搜索框有内容、表格却是全量」。
        # 顺序是固定的：先写回交换后的值，再按当前查询重算隐藏标记，最后才选中新行号。
        self._apply_search()
        self.table.selectRow(target)
