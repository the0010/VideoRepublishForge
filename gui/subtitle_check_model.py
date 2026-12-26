"""检查结果的表格模型与分流数据。

三个页签共用一套「行 -> 默认带入文本」的契约，这样确认窗口不必知道自己是被
哪个页签打开的：

* 重复字幕 -> 完整字幕行
* 重复词   -> 重复单词
* 拼写检查 -> 未知 token

模型本身不写任何东西：点「添加到…」只是把 :class:`CheckSelection` 交给上层，
真正的落盘由 manager + `terms.json` 负责。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt

from core.subtitle_checks.models import (
    DoubleWordResult,
    DuplicateCueResult,
    SpellingResult,
)

TAB_DUPLICATE_CUES = "duplicate_cues"
TAB_DOUBLE_WORDS = "double_words"
TAB_SPELLING = "spelling"

TAB_TITLES = {
    TAB_DUPLICATE_CUES: "重复字幕",
    TAB_DOUBLE_WORDS: "重复词",
    TAB_SPELLING: "拼写检查",
}


@dataclass(frozen=True)
class CheckSelection:
    """一条被选中的检查结果，用于打开确认窗口。"""

    tab: str
    text: str
    cue_ids: Tuple[int, ...] = ()
    suggestions: Tuple[str, ...] = ()
    context: str = ""

    @property
    def has_text(self) -> bool:
        return bool(self.text.strip())


def _format_cue_ids(cue_ids: Sequence[int], limit: int = 12) -> str:
    ids = list(cue_ids)
    shown = ", ".join(str(value) for value in ids[:limit])
    if len(ids) > limit:
        shown += f" …(共 {len(ids)} 处)"
    return shown


class _BaseCheckModel(QAbstractTableModel):
    """只读表格模型；行数据来自一次冻结的检查报告。"""

    headers: Tuple[str, ...] = ()
    tab: str = ""

    def __init__(self, rows: Sequence[Any] = (), parent=None):
        super().__init__(parent)
        self._rows = list(rows)

    def set_rows(self, rows: Sequence[Any]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section: int, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole or orientation != Qt.Orientation.Horizontal:
            return None
        return self.headers[section] if 0 <= section < len(self.headers) else None

    def row_at(self, row: int) -> Optional[Any]:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def selection_at(self, row: int) -> Optional[CheckSelection]:
        raise NotImplementedError


class DuplicateCueModel(_BaseCheckModel):
    """重复字幕：``A/A/A`` 中每条参与重复的 cue 各占一行。"""

    headers = ("字幕编号", "字幕文本")
    tab = TAB_DUPLICATE_CUES

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.ToolTipRole,
        ):
            return None
        item: DuplicateCueResult = self._rows[index.row()]
        if index.column() == 0:
            return str(item.cue_id)
        if role == Qt.ItemDataRole.ToolTipRole:
            return item.text
        return item.text.replace("\n", " ⏎ ")

    def selection_at(self, row: int) -> Optional[CheckSelection]:
        item: Optional[DuplicateCueResult] = self.row_at(row)
        if item is None:
            return None
        return CheckSelection(
            tab=self.tab,
            text=item.default_term_text,
            cue_ids=(item.cue_id,),
            context=item.text,
        )


class DoubleWordModel(_BaseCheckModel):
    """重复词：每个受影响的 cue 一行，列出该 cue 中的全部命中。"""

    headers = ("字幕编号", "重复词", "字幕文本")
    tab = TAB_DOUBLE_WORDS

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.ToolTipRole,
        ):
            return None
        item: DoubleWordResult = self._rows[index.row()]
        column = index.column()
        if column == 0:
            return str(item.cue_id)
        if column == 1:
            return item.joined_words
        if role == Qt.ItemDataRole.ToolTipRole:
            return item.text
        return item.text.replace("\n", " ⏎ ")

    def selection_at(self, row: int) -> Optional[CheckSelection]:
        item: Optional[DoubleWordResult] = self.row_at(row)
        if item is None:
            return None
        return CheckSelection(
            tab=self.tab,
            text=item.default_term_text,
            cue_ids=(item.cue_id,),
            context=item.text,
        )


class SpellingModel(_BaseCheckModel):
    """拼写检查：同一未知词只显示一行，保留次数、位置与示例上下文。"""

    headers = ("未知词", "次数", "出现位置", "示例")
    tab = TAB_SPELLING

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.ToolTipRole,
        ):
            return None
        item: SpellingResult = self._rows[index.row()]
        column = index.column()
        if column == 0:
            return item.first_surface
        if column == 1:
            return str(item.count)
        if column == 2:
            return _format_cue_ids(item.cue_ids)
        sample = item.samples[0] if item.samples else ""
        if role == Qt.ItemDataRole.ToolTipRole:
            return "\n".join(item.samples) or sample
        return sample

    def selection_at(self, row: int) -> Optional[CheckSelection]:
        item: Optional[SpellingResult] = self.row_at(row)
        if item is None:
            return None
        return CheckSelection(
            tab=self.tab,
            text=item.default_term_text,
            cue_ids=item.cue_ids,
            # 合并后的 Hunspell 建议；确认窗口展示但**不自动选择**第一项。
            suggestions=item.suggestions,
            context=item.samples[0] if item.samples else "",
        )
