from __future__ import annotations

from gui.term_table_dialog import TermTableDialog
from subforge_app.proper_noun_manager import ProperNounManager


class ProperNounDialog(TermTableDialog):
    def __init__(self, manager: ProperNounManager, parent=None):
        super().__init__(
            manager=manager,
            column_labels=["启用", "源文本", "目标文本"],
            title="专有名词表管理",
            enable_column=True,
            parent=parent,
        )
