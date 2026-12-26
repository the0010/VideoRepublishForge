"""「检查字幕与人名」结果窗口：三个页签 + 两个添加入口。

窗口本身不做任何检查——报告由 :class:`gui.worker.SubtitleCheckWorker` 在后台
线程算完后整体交进来，这里只负责展示和分流。

每个页签都提供「添加到字段替换」和「添加到专有名词表」两个**独立**按钮；
两者都会先打开 :class:`~gui.term_confirmation_dialog.TermConfirmationDialog`，
用户改完内容确认后才落盘。每次确认立即保存，关闭本窗口不会撤销已确认的条目。
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import InfoBar, PushButton, TabBar, TabCloseButtonDisplayMode

from core.subtitle_checks.models import SubtitleCheckReport
from gui.fluent_dialogs import exec_modal
from gui.native_title_bar import install_native_title_bar_sync
from gui.subtitle_check_model import (
    TAB_DOUBLE_WORDS,
    TAB_DUPLICATE_CUES,
    TAB_SPELLING,
    TAB_TITLES,
    CheckSelection,
    DoubleWordModel,
    DuplicateCueModel,
    SpellingModel,
)
from gui.term_confirmation_dialog import (
    TARGET_GLOSSARY,
    TARGET_PROPER_NOUN,
    TermConfirmation,
    TermConfirmationDialog,
)

logger = logging.getLogger(__name__)


class _CheckTab(QWidget):
    """一个页签：一张只读表 + 两个添加按钮。"""

    def __init__(self, model, on_add: Callable[[str, CheckSelection], None], parent=None):
        super().__init__(parent)
        self.model = model
        self._on_add = on_add

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        self.table = QTableView()
        self.table.setModel(model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in range(model.columnCount()):
            header.setSectionResizeMode(
                column,
                QHeaderView.ResizeMode.Stretch
                if column == model.columnCount() - 1
                else QHeaderView.ResizeMode.ResizeToContents,
            )
        self.table.selectionModel().selectionChanged.connect(self._sync_buttons)
        self.table.doubleClicked.connect(lambda *_: self._add(TARGET_GLOSSARY))
        layout.addWidget(self.table)

        button_row = QHBoxLayout()
        self.count_label = QLabel("")
        self.count_label.setProperty("muted", True)
        button_row.addWidget(self.count_label)
        button_row.addStretch()
        self.btn_add_glossary = PushButton("添加到字段替换")
        self.btn_add_glossary.setAccessibleName("添加到字段替换")
        self.btn_add_glossary.clicked.connect(lambda: self._add(TARGET_GLOSSARY))
        self.btn_add_proper_noun = PushButton("添加到专有名词表")
        self.btn_add_proper_noun.setAccessibleName("添加到专有名词表")
        self.btn_add_proper_noun.clicked.connect(lambda: self._add(TARGET_PROPER_NOUN))
        button_row.addWidget(self.btn_add_glossary)
        button_row.addWidget(self.btn_add_proper_noun)
        layout.addLayout(button_row)

        self.refresh_count()
        self._sync_buttons()

    def refresh_count(self) -> None:
        self.count_label.setText(f"共 {self.model.rowCount()} 条")

    def selected_row(self) -> int:
        indexes = self.table.selectionModel().selectedRows()
        return indexes[0].row() if indexes else -1

    def current_selection(self) -> Optional[CheckSelection]:
        row = self.selected_row()
        return self.model.selection_at(row) if row >= 0 else None

    def _sync_buttons(self, *_args) -> None:
        enabled = self.selected_row() >= 0
        self.btn_add_glossary.setEnabled(enabled)
        self.btn_add_proper_noun.setEnabled(enabled)

    def _add(self, table: str) -> None:
        selection = self.current_selection()
        if selection is None:
            return
        self._on_add(table, selection)


class SubtitleCheckDialog(QDialog):
    """三页签结果窗口。

    ``glossary`` / ``proper_noun_manager`` 是活动 manager：每次确认后立即
    ``auto_save()``，翻译任务进行中也允许添加——当前 worker 用的是启动时冻结
    的旧规则快照，规则对当前文档的重新处理由上层延迟到任务结束后执行。
    """

    def __init__(
        self,
        report: SubtitleCheckReport,
        glossary,
        proper_noun_manager,
        parent=None,
        on_terms_changed: Optional[Callable[[str], None]] = None,
        word_lists=None,
    ):
        super().__init__(parent)
        self.report = report
        self.glossary = glossary
        self.proper_noun_manager = proper_noun_manager
        self._on_terms_changed = on_terms_changed
        # 求 Hunspell 建议比查词慢两个数量级，所以扫描阶段不算；这里保留词层，
        # 等用户真的要把某个未知词加进词表时，只为那一个词算一次。
        self._word_lists = word_lists
        self._suggestion_cache: Dict[str, Tuple[str, ...]] = {}
        self.confirmations: List[TermConfirmation] = []

        self.setWindowTitle("检查字幕与人名")
        self.setMinimumSize(880, 560)
        self.resize(960, 640)
        install_native_title_bar_sync(self)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 12, 20, 16)
        layout.setSpacing(10)

        counts = self.report.counts
        summary = QLabel(
            f"重复字幕 {counts['duplicate_cues']} 条 | "
            f"重复词 {counts['double_words']} 条 | "
            f"拼写检查 {counts['spelling']} 条"
        )
        summary.setAccessibleName("检查结果摘要")
        layout.addWidget(summary)

        if self.report.diagnostics:
            messages = "；".join(d.message for d in self.report.diagnostics)
            diagnostic_label = QLabel(f"词典提示: {messages}")
            diagnostic_label.setWordWrap(True)
            diagnostic_label.setProperty("muted", True)
            layout.addWidget(diagnostic_label)

        self.tab_bar = TabBar(self)
        self.tab_bar.setAddButtonVisible(False)
        self.tab_bar.setMovable(False)
        # 页签是固定的三块，关不掉也加不回来。TabBar 默认 ALWAYS 画关闭按钮，而
        # 它自己只发 tabCloseRequested、不删页签——这里没接那个信号，于是那三个
        # X 点了没反应，还各吃掉页签约 27px 的文字宽度（见 TabItem._drawText 里
        # 关闭按钮可见时 dw 从 20 涨到 47）。必须在 addTab 之前设：addTab 是照着
        # TabBar 当时的 closeButtonDisplayMode 初始化每个 TabItem 的。
        self.tab_bar.setCloseButtonDisplayMode(TabCloseButtonDisplayMode.NEVER)
        self.tab_bar.setTabMaximumWidth(200)
        layout.addWidget(self.tab_bar)

        self.tabs: Dict[str, _CheckTab] = {}
        self._stack: List[_CheckTab] = []
        models = {
            TAB_DUPLICATE_CUES: DuplicateCueModel(self.report.duplicate_cues, self),
            TAB_DOUBLE_WORDS: DoubleWordModel(self.report.double_words, self),
            TAB_SPELLING: SpellingModel(self.report.spelling, self),
        }
        for key in (TAB_DUPLICATE_CUES, TAB_DOUBLE_WORDS, TAB_SPELLING):
            tab = _CheckTab(models[key], self._on_add_requested, self)
            self.tabs[key] = tab
            self._stack.append(tab)
            layout.addWidget(tab)
            count = models[key].rowCount()
            self.tab_bar.addTab(key, f"{TAB_TITLES[key]} ({count})")
        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        self._on_tab_changed(0)

        close_row = QHBoxLayout()
        close_row.addStretch()
        self.btn_close = PushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        close_row.addWidget(self.btn_close)
        layout.addLayout(close_row)

    def _on_tab_changed(self, index: int) -> None:
        for position, tab in enumerate(self._stack):
            tab.setVisible(position == index)

    # -- 建议 --------------------------------------------------------------
    def _suggestions_for(self, selection: CheckSelection) -> Tuple[str, ...]:
        """按需取拼写建议：报告里已有就直接用，否则现场算一次并缓存。

        只有拼写页签的行需要建议，而且一次只算用户点中的那一个词——
        整表预先算建议正是这个功能之前点下去就没有响应的原因。
        """
        if selection.suggestions:
            return selection.suggestions
        if selection.tab != TAB_SPELLING or self._word_lists is None:
            return ()
        word = selection.text
        if not word:
            return ()
        cached = self._suggestion_cache.get(word)
        if cached is not None:
            return cached
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            suggestions = tuple(self._word_lists.suggest(word))
        except Exception as exc:  # 词典损坏不该挡住手动添加
            logger.warning("[subtitle_check_dialog] 取拼写建议失败: %s", exc)
            suggestions = ()
        finally:
            QApplication.restoreOverrideCursor()
        self._suggestion_cache[word] = suggestions
        return suggestions

    # -- 分流 --------------------------------------------------------------
    def _on_add_requested(self, table: str, selection: CheckSelection) -> None:
        manager = self.glossary if table == TARGET_GLOSSARY else self.proper_noun_manager
        if getattr(manager, "load_failed", False):
            InfoBar.warning(
                title="只读模式",
                content="词表加载失败，已阻止写回以免覆盖无法解析的记录。",
                parent=self,
                duration=6000,
            )
            return
        if not selection.has_text:
            InfoBar.info(
                title="没有可添加的文本",
                content="该结果没有默认带入文本，请手动在词表中添加。",
                parent=self,
                duration=3000,
            )
            return

        dialog = TermConfirmationDialog(
            table=table,
            source_text=selection.text,
            manager=manager,
            parent=self,
            suggestions=self._suggestions_for(selection),
            context=selection.context,
        )
        if exec_modal(dialog, "TermConfirmationDialog", self) != QDialog.DialogCode.Accepted:
            return
        confirmation = dialog.confirmation()
        if confirmation is None:
            return
        self._commit(confirmation, manager)

    def _commit(self, confirmation: TermConfirmation, manager) -> None:
        """立即更新 manager 并原子保存 ``terms.json``。

        保存失败时不把这条计入 ``confirmations``——上层据此决定是否刷新文档。
        因此内存视图也必须一起退回去：只回退一半会让活动 manager 比磁盘多出一条
        用户以为「没保存上」的规则，它照样参与本次会话的翻译，还会在下一次任意
        一条术语保存成功时被整份写盘。
        """
        snapshot = manager.items
        try:
            if confirmation.table == TARGET_GLOSSARY:
                from core.terms.glossary_save import commit_glossary
                from gui.common_word_warning import approve_glossary
                candidates = manager.candidate_upsert(confirmation.source, confirmation.target)
                decision = confirmation.risk_decision
                if decision is None:
                    decision = approve_glossary(candidates, "save", manager.default_path, self)
                    if decision is None:
                        return
                created = manager.find_index_by_source(confirmation.source) < 0
                commit_glossary(manager, candidates, decision)
            else:
                _index, created = manager.upsert(confirmation.source, confirmation.target)
                manager.auto_save()
        except Exception as exc:
            logger.exception("[subtitle_check_dialog] 保存词表失败: %s", exc)
            manager.set_items(snapshot)
            InfoBar.error(
                title="保存失败",
                content=f"无法写入 terms.json：{exc}",
                parent=self,
                duration=-1,
            )
            return

        self.confirmations.append(confirmation)
        if self._on_terms_changed is not None:
            self._on_terms_changed(confirmation.table)
        label = "字段替换" if confirmation.table == TARGET_GLOSSARY else "专有名词表"
        InfoBar.success(
            title="已保存",
            content=(
                f"已新增到{label}: {confirmation.source}"
                if created
                else f"已更新{label}中的已有项: {confirmation.source}"
            ),
            parent=self,
            duration=3000,
        )
