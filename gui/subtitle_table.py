"""翻译预览表：qfluentwidgets Model/View 表格。

`SubtitleTableModel` 直接以 `SubtitleDocument` 为数据源，更新一行只发
`dataChanged`；`SubtitleItemDelegate` 为文本列换行并按字体计算固定行高；
`SubtitlePreviewTable` 使用垂直表头显示行号，并提供合并、删除和重新翻译菜单。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterable, List, Optional

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, QRect, QSize, Qt, pyqtSignal as Signal
from PyQt5.QtGui import QBrush, QColor, QFont, QFontMetrics, QKeyEvent, QPalette, QPainter
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QProxyStyle,
    QStyle,
    QStyleOptionViewItem,
)
from qfluentwidgets import (
    Action,
    FluentIcon,
    RoundMenu,
    TableItemDelegate,
    TableView,
    getFont,
)
from gui.design_tokens import swiss_colors
from gui.font_weight import font_bold_enabled
from gui.theme_surfaces import control_qss_color, has_background, surface_color, surface_qss_color

from core.subtitles.postprocess import PostProcessSettings
from core.subtitles.model import SubtitleDocument

logger = logging.getLogger(__name__)

COL_START = 0
COL_END = 1
COL_SOURCE = 2
COL_TRANSLATION = 3
COLUMN_COUNT = 4

COLUMN_TITLES = ("开始时间", "结束时间", "原文", "译文")

# 时间列按 `hh:mm:ss.mmm` 定宽。
# 四列里没有 ResizeToContents —— 那个模式每次 dataChanged 都要遍历整列求
# sizeHint，逐批写入译文时会随字幕条数线性变慢。
TIME_COLUMN_WIDTH = 120

# 行高下限，取自 VideoCaptioner 的 `setDefaultSectionSize(50)`。
DEFAULT_ROW_HEIGHT = 50
# 与 Fluent table_view.qss 的 `QTableView::item` padding-top/bottom 一致。
ITEM_V_PADDING = 6
# 一行单元格里放得下几行文本。行高由它和字体算死，与列宽、内容都无关——
# 这是切断「行高 ↔ 列宽 ↔ 滚动条」反馈环的关键：Stretch 列宽变化不再改变
# 任何一行的高度，也就不会再反过来让滚动条出现/消失。
# 2 / 3 / 5 对应「紧凑 / 标准 / 宽松」三档，经 set_visible_lines() 切换。
DEFAULT_VISIBLE_LINES = 3
# 与 TableItemDelegate.initStyleOption 里的 `getFont(13)` 保持一致，否则算出的
# 行高和实际排版对不上。
ITEM_FONT_SIZE = 13

def _table_qss(dark: bool, widget=None) -> str:
    colors = swiss_colors(dark)
    background = colors.surface
    header = colors.surface
    if has_background(widget):
        # The containing card or workspace surface owns the only surface layer.
        # A standalone preview table needs that layer on the table itself.
        parent = widget.parentWidget()
        while parent is not None and parent is not widget.window():
            if parent.property("swissCard") or parent.property("swissSurface"):
                break
            parent = parent.parentWidget()
        in_card = parent is not None and parent is not widget.window()
        background = "transparent" if in_card else surface_qss_color(widget, dark)
        header = "transparent"
    return f"""
QTableView#translationPreviewTable {{
    color: {colors.text};
    background-color: {background};
    alternate-background-color: transparent;
    border: 1px solid {colors.line};
    border-radius: 3px;
    selection-background-color: {colors.selected};
    selection-color: {colors.text};
    gridline-color: {colors.line};
}}
QTableView#translationPreviewTable > QWidget#qt_scrollarea_viewport {{ background: transparent; }}
QTableView#translationPreviewTable QHeaderView {{ background: {header}; border: none; }}
QTableView#translationPreviewTable QHeaderView::section {{
    color: {colors.muted};
    background: {header};
    border: none;
    border-bottom: 1px solid {colors.line};
    padding: 6px;
}}
QTableView#translationPreviewTable QTableCornerButton::section {{
    background: {header}; border: none; border-bottom: 1px solid {colors.line};
}}
QTableView#translationPreviewTable QLineEdit {{
    color: {colors.text};
    background: {control_qss_color(widget, dark)};
    border: 1px solid {colors.accent};
    border-radius: 3px;
    selection-color: {colors.text};
    selection-background-color: {colors.selected};
}}
QTableView#translationPreviewTable QLineEdit:disabled {{
    color: {colors.muted}; background: {control_qss_color(widget, dark, 'hover')}; border-color: {colors.line};
}}
"""


def _format_timestamp(value: str) -> str:
    """SRT 的 `00:00:01,234` 展示为 `00:00:01.234`。"""
    return (value or "").replace(",", ".")


class SubtitleTableModel(QAbstractTableModel):
    """以 SubtitleDocument 为数据源的预览表模型。"""

    #: 用户在译文列改完一行后发出，携带字幕 ID。
    translationEdited = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._document: Optional[SubtitleDocument] = None
        self._settings = PostProcessSettings()
        self._editing_enabled = True

    # ------------------------------------------------------------------ 数据源

    @property
    def document(self) -> Optional[SubtitleDocument]:
        return self._document

    @property
    def settings(self) -> PostProcessSettings:
        return self._settings

    def set_document(
        self, document: Optional[SubtitleDocument], settings: PostProcessSettings
    ) -> None:
        self.beginResetModel()
        self._document = document
        self._settings = settings
        self.endResetModel()

    def set_editing_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._editing_enabled == enabled:
            return
        self._editing_enabled = enabled
        if self.rowCount() > 0:
            self.dataChanged.emit(
                self.index(0, COL_TRANSLATION),
                self.index(self.rowCount() - 1, COL_TRANSLATION),
            )

    @contextmanager
    def structural_change(self):
        """包住会增删 `SubtitleDocument.subtitles` 的操作。

        文档是模型的数据源且被就地修改，`rowCount()` 会在调用方还没通知视图时
        就已经变了；不发 reset 的话视图仍按旧行数取值，选中/滚动/行高全部错位。
        合并、删除都必须走这里。
        """
        self.beginResetModel()
        try:
            yield
        finally:
            self.endResetModel()

    def sub_id_at(self, row: int) -> Optional[int]:
        if self._document is None or not 0 <= row < len(self._document.subtitles):
            return None
        return self._document.subtitles[row].id

    # ------------------------------------------------------------------ 刷新

    def refresh_rows(self, sub_ids: Iterable[int]) -> None:
        """只刷新给定字幕 ID 对应的行。"""
        if self._document is None:
            return
        rows = sorted(
            {
                row
                for sub_id in sub_ids
                if (row := self._document.id_to_row.get(sub_id)) is not None
            }
        )
        if not rows:
            return
        last_column = COLUMN_COUNT - 1
        start = previous = rows[0]
        for row in rows[1:]:
            if row == previous + 1:
                previous = row
                continue
            self.dataChanged.emit(self.index(start, 0), self.index(previous, last_column))
            start = previous = row
        self.dataChanged.emit(self.index(start, 0), self.index(previous, last_column))

    def refresh_all(self) -> None:
        """整表重发 dataChanged（主题切换、显示设置变化后调用）。

        不走 reset：保留选中行、滚动位置与正在进行的编辑。
        """
        rows = self.rowCount()
        if rows <= 0:
            return
        self.dataChanged.emit(
            self.index(0, 0), self.index(rows - 1, COLUMN_COUNT - 1)
        )

    # ------------------------------------------------------------------ Qt 接口

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid() or self._document is None:
            return 0
        return len(self._document.subtitles)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else COLUMN_COUNT

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            if orientation == Qt.Orientation.Horizontal:
                if 0 <= section < COLUMN_COUNT:
                    return COLUMN_TITLES[section]
                return None
            # 行号走垂直表头，把原来的 "#" 列让给时间列。
            return str(section + 1)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignCenter)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == COL_TRANSLATION and self._editing_enabled:
            return base | Qt.ItemFlag.ItemIsEditable
        return base

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self._document is None:
            return None
        row, column = index.row(), index.column()
        if not 0 <= row < len(self._document.subtitles):
            return None
        subtitle = self._document.subtitles[row]

        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self._display_text(row, column, subtitle, role)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if column in (COL_START, COL_END):
                return int(Qt.AlignmentFlag.AlignCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(row, column, subtitle)
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if (
            role != Qt.ItemDataRole.EditRole
            or not index.isValid()
            or index.column() != COL_TRANSLATION
            or self._document is None
            or not self._editing_enabled
        ):
            return False
        row = index.row()
        if not 0 <= row < len(self._document.subtitles):
            return False

        text = "" if value is None else str(value)
        display = text if text.strip() else ""
        sub_id = self._document.subtitles[row].id
        self._document.update_translation(sub_id, display, self._settings)
        self.dataChanged.emit(
            self.index(row, 0), self.index(row, COLUMN_COUNT - 1)
        )
        self.translationEdited.emit(sub_id)
        return True

    # ------------------------------------------------------------------ 取值

    def _display_text(self, row: int, column: int, subtitle, role: int) -> str:
        if column == COL_START:
            return _format_timestamp(subtitle.start)
        if column == COL_END:
            return _format_timestamp(subtitle.end)
        if column == COL_SOURCE:
            return subtitle.text
        if column == COL_TRANSLATION:
            return self._document.translations.get(subtitle.id, "")
        return ""

    def _tooltip(self, row: int, column: int, subtitle) -> Optional[str]:
        # 行高定死后长文本会被 ElideRight 截断，所以两个文本列一律把完整内容
        # 挂进 tooltip。
        if column == COL_SOURCE:
            return subtitle.text or None
        if column == COL_TRANSLATION:
            return self._document.translations.get(subtitle.id, "") or None
        return None


class SubtitleItemDelegate(TableItemDelegate):
    """Fluent 表格代理 + 文本换行 + 定高行。

    行高是常量，由字体和 `visibleLines` 算出，**不看内容也不看列宽**。按内容
    实测行高曾经是这里的核心逻辑，但它让行高依赖列宽，而原文/译文两列是
    Stretch、列宽又依赖纵向滚动条在不在——三者串成一个自激的反馈环，后台
    翻译每写入一批译文就给它喂一次料。定高把第一环直接拆掉。

    代价是超出 `visibleLines` 的文本看不全，由 ElideRight + 完整文本 tooltip
    兜底，双击进编辑器仍然能看到全文。
    """

    #: 需要按列宽换行的列。
    WRAP_COLUMNS = (COL_SOURCE, COL_TRANSLATION)

    def __init__(
        self,
        parent,
        visible_lines: int = DEFAULT_VISIBLE_LINES,
        font_size: int = ITEM_FONT_SIZE,
    ):
        super().__init__(parent)
        self.minimumRowHeight = DEFAULT_ROW_HEIGHT
        self._visible_lines = max(1, int(visible_lines))
        self._font_size = max(1, int(font_size))
        self.rowHeight = self._compute_row_height()

    @property
    def visibleLines(self) -> int:
        return self._visible_lines

    @property
    def fontSize(self) -> int:
        return self._font_size

    def set_visible_lines(self, lines: int) -> None:
        """切换「紧凑 / 标准 / 宽松」三档（2 / 3 / 5 行）。"""
        self._visible_lines = max(1, int(lines))
        self.refresh_row_height()

    def set_font_size(self, size: int) -> None:
        """改单元格字号。行高随之重算，字号本身不参与任何导出逻辑。"""
        self._font_size = max(1, int(size))
        self.refresh_row_height()

    def refresh_row_height(self) -> int:
        """字体或主题变化后重算一次行高。"""
        self.rowHeight = self._compute_row_height()
        return self.rowHeight

    def _compute_row_height(self) -> int:
        metrics = QFontMetrics(self._item_font())
        padding = 2 * (ITEM_V_PADDING + self.margin)
        # 下限按字体算，而不是固定的 50px：固定值会让「紧凑」档在小字号下完全
        # 不起作用——算出来 40 也照样被抬回 50。
        self.minimumRowHeight = metrics.lineSpacing() + padding
        height = metrics.lineSpacing() * self._visible_lines + padding
        return max(height, self.minimumRowHeight)

    def _item_font(self) -> QFont:
        return getFont(self._font_size, QFont.Bold if font_bold_enabled() else QFont.Normal)

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        super().initStyleOption(option, index)
        role_foreground = index.data(Qt.ForegroundRole)
        colors = swiss_colors()
        enabled = self.parent().isEnabled() and bool(
            option.state & QStyle.StateFlag.State_Enabled
        )
        if role_foreground is not None:
            foreground = QBrush(role_foreground).color()
        else:
            foreground = (
                colors.muted
                if not enabled or index.column() in (COL_START, COL_END)
                else colors.text
            )
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            value = colors.muted if group == QPalette.Disabled else foreground
            option.palette.setColor(group, QPalette.Text, QColor(value))
            option.palette.setColor(group, QPalette.WindowText, QColor(value))
            # Keep selected cells on the same Swiss text color instead of allowing
            # the host palette's HighlightedText to replace it.
            option.palette.setColor(group, QPalette.HighlightedText, QColor(value))
        # 基类按固定的 getFont(13) 设字体，用户调过字号就得覆盖掉——否则行高变了
        # 字却没变，一格里空出半行。
        option.font = self._item_font()
        if index.column() in self.WRAP_COLUMNS:
            # 交给 QStyle 原生换行绘制：这样 TableItemDelegate 设好的字体与
            # ForegroundRole 文本色都还生效，不必自己画 QTextDocument。
            option.features |= QStyleOptionViewItem.ViewItemFeature.WrapText
            # 行高定死之后放不下的文本必须省略，否则最后一行会被裁掉半个字。
            option.textElideMode = Qt.TextElideMode.ElideRight

    def _drawBackground(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        colors = swiss_colors()
        role_background = index.data(Qt.ItemDataRole.BackgroundRole)
        if role_background is not None:
            brush = role_background if isinstance(role_background, QBrush) else QBrush(role_background)
            painter.fillRect(option.rect, brush)
        else:
            enabled = self.parent().isEnabled() and bool(
                option.state & QStyle.StateFlag.State_Enabled
            )
            selected = index.row() in self.selectedRows
            hovered = self.hoverRow == index.row()
            role = (
                "hover"
                if not enabled
                else "selected"
                if selected
                else "hover"
                if hovered
                else "surface"
            )
            if not (enabled and not selected and not hovered and has_background(self.parent())):
                painter.fillRect(option.rect, surface_color(self.parent(), role=role))
        # Fluent's paint() has already inset option.rect vertically by margin.
        # Keep that inset for text/highlights, but put the separator on the full
        # row's last pixel, where QHeaderView paints its section border-bottom.
        # fillRect avoids the inherited antialiasing splitting a 1px drawLine
        # between adjacent scanlines.
        painter.fillRect(
            QRect(option.rect.left(), option.rect.bottom() + self.margin,
                  option.rect.width(), 1),
            QColor(colors.line),
        )

    def _drawIndicator(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        colors = swiss_colors()
        rect = option.rect
        top_inset = min(7, max(0, rect.height() // 4))
        indicator = QRect(rect.left() + 3, rect.top() + top_inset, 3,
                          max(1, rect.height() - top_inset * 2))
        painter.fillRect(indicator, QColor(colors.accent))

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        """常量高度：不读 DisplayRole、不看列宽、不做任何实测。

        垂直表头本身是 Fixed + defaultSectionSize，正常路径根本不会走到这里；
        真被问到时也要给出同一个值，免得某处 resizeRowToContents 又把行高拉回
        跟内容相关。
        """
        return QSize(option.rect.width(), self.rowHeight)


class _NoNativeRowHighlightStyle(QProxyStyle):
    """吞掉 PE_PanelItemViewRow，把选中行的外观完全交给 Fluent 代理。

    Qt5 与 Qt6 的 `QTableView` **都会**为每个可见单元格发一次
    PE_PanelItemViewRow（实测 6 行 × 5 列 = 每帧 30 次，两边计数一致），
    差别在基类样式画不画它：Qt6 的 Windows 11 原生样式会给选中行的**每一格**
    左侧填一条系统强调色竖线，于是一行选中看上去像插了五根蓝条；Qt5 的 Vista
    样式对这个 primitive 什么都不画。TableItemDelegate 已经画了行底色和首列
    指示条，这一层纯属重复，直接不画。

    所以本类在 Qt 5.15 下是**行为上的 no-op**——实测吞与不吞逐像素零差异
    （浅/深 × 无选中/单选/多选 六组全部 0/511104）——但它不是死代码：
    primitive 每帧每格都真实到达这里，只是基类当前不画。保留它，是为了将来
    任何 Qt6 回迁不必重新踩一遍五根蓝条。
    """

    def drawPrimitive(self, element, option, painter, widget=None) -> None:
        if element == QStyle.PrimitiveElement.PE_PanelItemViewRow:
            return
        super().drawPrimitive(element, option, painter, widget)


class SubtitlePreviewTable(TableView):
    """翻译预览表：Fluent 外观 + 行号表头 + 合并/删除/重译右键菜单。"""

    mergeRequested = Signal(list)
    deleteRequested = Signal(list)
    retranslateRequested = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("translationPreviewTable")
        self.setAccessibleName("翻译预览表")
        self.setAccessibleDescription("包含字幕时间轴、原文和可编辑译文")

        self.setBorderVisible(True)
        # Resolve colors against this table's actual top-level window each time
        # Fluent repolishes it; no global alpha or model data refresh is needed.
        from gui.fluent_theme import _register_dynamic_style
        _register_dynamic_style(self, lambda widget, dark: _table_qss(dark, widget), "_swissPreviewStyleRegistered")
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        # 右键先选中命中的行，菜单里的合并/删除才作用在用户看到的那一行上。
        self.setSelectRightClickedRow(True)

        self.subtitle_delegate = SubtitleItemDelegate(self)
        self.setItemDelegate(self.subtitle_delegate)

        vertical = self.verticalHeader()
        vertical.setVisible(True)
        vertical.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        # 等高行让 QHeaderView 走 run-length 快速路径：beginResetModel 之后的
        # 整表布局从 O(rows) 降到 O(1)。
        vertical.setDefaultSectionSize(self.subtitle_delegate.rowHeight)
        vertical.setMinimumWidth(32)
        vertical.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)

        horizontal = self.horizontalHeader()
        horizontal.setMinimumSectionSize(60)
        horizontal.setHighlightSections(False)

        self._actions_enabled = True
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        # 不传 baseStyle：QProxyStyle 会接管传入样式的所有权，把 QApplication
        # 共享的样式交出去，析构时就是二次释放。无参构造则动态回退到应用样式。
        self._row_highlight_style = _NoNativeRowHighlightStyle()
        self._row_highlight_style.setParent(self)
        self.setStyle(self._row_highlight_style)

    def refresh_background_surface(self) -> None:
        from gui.fluent_theme import refresh_widget_theme_style
        refresh_widget_theme_style(self)
        self.viewport().update()
        self.horizontalHeader().viewport().update()
        self.verticalHeader().viewport().update()

    def showEvent(self, event) -> None:
        # Parent changes and hidden pages must not retain an old opaque fill.
        self.refresh_background_surface()
        super().showEvent(event)

    def setBorderVisible(self, isVisible: bool) -> None:
        # 基类用 setStyle(QApplication.style()) 触发重新 polish，会把上面那层
        # 代理样式顶掉；重新装回去。
        super().setBorderVisible(isVisible)
        style = getattr(self, "_row_highlight_style", None)
        if style is not None:
            self.setStyle(style)

    # ------------------------------------------------------------------ 布局

    def setModel(self, model) -> None:
        previous = self.model()
        if previous is not None:
            try:
                previous.modelReset.disconnect(self._on_model_reset)
            except (RuntimeError, TypeError):
                pass
        super().setModel(model)
        if model is not None:
            model.modelReset.connect(self._on_model_reset)
        self.apply_column_layout()

    def _on_model_reset(self) -> None:
        """模型 reset 后把代理里的行状态清干净。

        qfluentwidgets 的 `TableBase` 只在鼠标/键盘事件与 selectRow 之类的入口里
        同步 `delegate.selectedRows`，没有接 selectionChanged，也不理会 modelReset。
        于是换文档时视图的选区已经清空，代理却还按旧行号把某一行画成选中态——
        表格上出现一条谁也取消不掉的高亮行，而「重新翻译选中」按钮是灰的。
        """
        self.delegate.setHoverRow(-1)
        self.delegate.setPressedRow(-1)
        self.updateSelectedRows()

    def apply_column_layout(self) -> None:
        """时间列定宽，原文/译文平分可见宽度。"""
        if self.model() is None or self.model().columnCount() < COLUMN_COUNT:
            return
        header = self.horizontalHeader()
        for column, width in ((COL_START, TIME_COLUMN_WIDTH), (COL_END, TIME_COLUMN_WIDTH)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.setColumnWidth(column, width)
        header.setSectionResizeMode(COL_SOURCE, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_TRANSLATION, QHeaderView.ResizeMode.Stretch)

    def refresh_row_height(self) -> None:
        """字体/主题变化后重设一次定高行高。"""
        self.verticalHeader().setDefaultSectionSize(
            self.subtitle_delegate.refresh_row_height()
        )

    def set_visible_lines(self, lines: int) -> None:
        """紧凑(2) / 标准(3) / 宽松(5) 三档行高。"""
        self.subtitle_delegate.set_visible_lines(lines)
        self._apply_row_height()

    def set_font_size(self, size: int) -> None:
        """改单元格字号，行高随之重算。"""
        self.subtitle_delegate.set_font_size(size)
        self._apply_row_height()

    def set_appearance(self, visible_lines: int, font_size: int) -> None:
        """一次性设置行数与字号，只重排一次。

        分两次调用会连着改两回 defaultSectionSize，千行表要多做一遍整表布局。
        """
        self.subtitle_delegate.set_visible_lines(visible_lines)
        self.subtitle_delegate.set_font_size(font_size)
        self._apply_row_height()

    def _apply_row_height(self) -> None:
        self.verticalHeader().setDefaultSectionSize(self.subtitle_delegate.rowHeight)
        self.viewport().update()

    # ------------------------------------------------------------------ 选择

    def selected_rows(self) -> List[int]:
        selection = self.selectionModel()
        if selection is None:
            return []
        return sorted({index.row() for index in selection.selectedIndexes()})

    def has_selection(self) -> bool:
        selection = self.selectionModel()
        return bool(selection is not None and selection.hasSelection())

    # ------------------------------------------------------------------ 交互

    def set_actions_enabled(self, enabled: bool) -> None:
        """翻译进行中禁用结构性编辑：改动 ID 会让在途批次的结果对不上行。"""
        self._actions_enabled = enabled

    def _show_context_menu(self, pos) -> None:
        rows = self.selected_rows()
        if not rows:
            return

        menu = RoundMenu(parent=self)
        merge_action = Action(FluentIcon.LINK, "合并")
        merge_action.setShortcut("Ctrl+M")
        merge_action.setEnabled(self._actions_enabled and len(rows) > 1)
        merge_action.triggered.connect(lambda: self.mergeRequested.emit(rows))

        delete_action = Action(FluentIcon.DELETE, "删除")
        delete_action.setShortcut("Delete")
        delete_action.setEnabled(self._actions_enabled)
        delete_action.triggered.connect(lambda: self.deleteRequested.emit(rows))

        retranslate_action = Action(FluentIcon.SYNC, "重新翻译")
        retranslate_action.setShortcut("Ctrl+T")
        retranslate_action.setEnabled(self._actions_enabled)
        retranslate_action.triggered.connect(lambda: self.retranslateRequested.emit(rows))

        menu.addAction(merge_action)
        menu.addAction(delete_action)
        menu.addSeparator()
        menu.addAction(retranslate_action)
        menu.exec(self.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        rows = self.selected_rows()
        modifiers = event.modifiers()
        key = event.key()
        if rows and self._actions_enabled:
            if modifiers == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_M:
                if len(rows) > 1:
                    self.mergeRequested.emit(rows)
                event.accept()
                return
            if modifiers == Qt.KeyboardModifier.NoModifier and key == Qt.Key.Key_Delete:
                self.deleteRequested.emit(rows)
                event.accept()
                return
            if modifiers == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_T:
                self.retranslateRequested.emit(rows)
                event.accept()
                return
        super().keyPressEvent(event)
