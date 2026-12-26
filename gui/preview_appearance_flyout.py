"""预览表外观的就地调节面板。

行高和字号是「一边看效果一边调」的参数，跑去设置页改完再切回来看根本对不上。
所以主入口放在预览表上方的「显示」按钮里，设置页那份只是同一组值的另一个入口，
两边通过 MainWindow 互相同步。
"""

from __future__ import annotations

from PyQt5.QtCore import Qt, pyqtSignal as Signal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout
from qfluentwidgets import ComboBox, FlyoutViewBase, SpinBox
from gui.design_tokens import swiss_colors

#: 档位名 -> 每格可见文本行数。与设置页「外观」分栏共用同一张表。
PREVIEW_DENSITY = (("紧凑", 2), ("标准", 3), ("宽松", 5))


class PreviewAppearanceView(FlyoutViewBase):
    """浮出面板：每格行数 + 字号。"""

    #: (每格行数, 字号)
    changed = Signal(int, int)

    def backgroundColor(self):
        return QColor(swiss_colors().surface)

    def borderColor(self):
        return QColor(swiss_colors().line)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QLabel("预览显示")
        title.setStyleSheet("font-size: 14px; font-weight: 600;")
        layout.addWidget(title)

        self.density_combo = ComboBox()
        for label, lines in PREVIEW_DENSITY:
            self.density_combo.addItem(label, userData=lines)
        self.density_combo.setCurrentIndex(1)
        self.density_combo.setFixedWidth(140)
        layout.addLayout(self._row("每格行数", self.density_combo))

        self.font_spin = SpinBox()
        self.font_spin.setRange(9, 24)
        self.font_spin.setValue(13)
        self.font_spin.setSuffix(" px")
        self.font_spin.setFixedWidth(140)
        layout.addLayout(self._row("字号", self.font_spin))

        note = QLabel("只改预览表的显示，不影响导出的字幕")
        note.setProperty("muted", True)
        note.setStyleSheet("font-size: 11px;")
        layout.addWidget(note)

        self.density_combo.currentIndexChanged.connect(self._emit_changed)
        self.font_spin.valueChanged.connect(self._emit_changed)

    @staticmethod
    def _row(label_text: str, control) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        label = QLabel(label_text)
        row.addWidget(label)
        row.addStretch(1)
        row.addWidget(control, 0, Qt.AlignmentFlag.AlignRight)
        return row

    def _emit_changed(self, *_args) -> None:
        lines = self.density_combo.currentData()
        self.changed.emit(int(lines or 3), self.font_spin.value())

    def sync_from(self, visible_lines: int | None, font_size: int) -> None:
        """对齐到外部的当前值，不回发 changed，避免和设置页来回打架。"""
        index = self.density_combo.findData(visible_lines)
        for widget, setter, value in (
            (self.density_combo, self.density_combo.setCurrentIndex, index),
            (self.font_spin, self.font_spin.setValue, int(font_size)),
        ):
            if value is None or (widget is self.density_combo and index < 0):
                continue
            widget.blockSignals(True)
            setter(value)
            widget.blockSignals(False)
