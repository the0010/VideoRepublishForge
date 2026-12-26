"""Accessible preset and custom-color control for the appearance settings."""

from __future__ import annotations

from PyQt5.QtCore import QPointF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QPolygonF
from PyQt5.QtWidgets import (
    QButtonGroup,
    QColorDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QDialog,
)

from gui.design_tokens import swiss_colors
from gui.fluent_dialogs import exec_modal
from gui.fluent_theme import apply_local_qss, theme_change_notifier
from gui.native_title_bar import install_native_title_bar_sync
from subforge_app.accent_colors import (
    BASIC_ACCENT_COLORS,
    ACCENT_PRESETS,
    DEFAULT_ACCENT_COLOR,
    normalize_accent_color,
)


class _AccentSwatchButton(QPushButton):
    def __init__(self, name: str, color: str, parent=None) -> None:
        super().__init__(parent)
        self._preset_name = name
        self._base_color = color
        self.setCheckable(True)
        self.setFixedSize(30, 30)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setStyleSheet("background: transparent; border: none; padding: 0px;")

    def set_base_color(self, color: str) -> None:
        self._base_color = normalize_accent_color(color)
        self.update()

    def paintEvent(self, event) -> None:
        del event
        colors = swiss_colors()
        effective = swiss_colors(accent_color=self._base_color)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        outer = self.rect().adjusted(1, 1, -1, -1)
        if self.hasFocus():
            focus_pen = QPen(QColor(colors.text), 1, Qt.DashLine)
            painter.setPen(focus_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(outer, 4, 4)

        swatch = outer.adjusted(3, 3, -3, -3)
        painter.setPen(QPen(QColor(colors.line), 1))
        painter.setBrush(QColor(effective.accent))
        painter.drawRoundedRect(swatch, 3, 3)

        if self.isChecked():
            painter.setPen(
                QPen(QColor(effective.on_accent), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            )
            center_x = swatch.center().x()
            center_y = swatch.center().y()
            painter.drawPolyline(
                QPolygonF(
                    [
                        QPointF(center_x - 5, center_y),
                        QPointF(center_x - 1.5, center_y + 3.5),
                        QPointF(center_x + 5.5, center_y - 4),
                    ]
                )
            )


class AccentColorPicker(QWidget):
    """Basic swatches and a custom color shared by both appearances."""

    color_changed = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._default_color = DEFAULT_ACCENT_COLOR
        self._presets = tuple(
            (color.name, color.color)
            for color in BASIC_ACCENT_COLORS
        )
        self._color = self._default_color
        self.setMinimumWidth(330)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[_AccentSwatchButton] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(7)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(5)
        for name, color in self._presets:
            button = _AccentSwatchButton(name, color, self)
            button.setAccessibleName(name)
            button.setAccessibleDescription(
                f"{name}强调色，{color.upper()}"
            )
            button.setToolTip(f"{name}\n{color.upper()}")
            self._group.addButton(button)
            self._buttons.append(button)
            controls.addWidget(button)
            button.clicked.connect(
                lambda _checked=False, color=color: self._choose_color(color)
            )

        self.custom_button = QPushButton("自定义…", self)
        self.custom_button.setFixedHeight(30)
        self.custom_button.setAccessibleName("自定义强调色")
        self.custom_button.clicked.connect(self._open_custom_dialog)
        controls.addSpacing(4)
        controls.addWidget(self.custom_button)
        controls.addStretch(1)
        root.addLayout(controls)

        self.current_label = QLabel(self)
        self.current_label.setObjectName("accentColorCurrentLabel")
        self.current_label.setAccessibleName("当前强调色")
        root.addWidget(self.current_label)
        root.addStretch(1)

        theme_change_notifier().theme_changed.connect(self._refresh_swatch_colors)
        self._refresh_swatch_colors()
        self.set_color(self._color)
        # SettingCard stretches right-side controls to the card height. Keep the
        # picker at its content height so the card's own vertical padding centers it.
        self.setFixedHeight(root.sizeHint().height())

    def color(self) -> str:
        return self._color

    def set_color(self, color: object) -> None:
        """Synchronize selection and label without emitting ``color_changed``."""
        self._color = normalize_accent_color(color, self._default_color)
        self._set_checked_color(self._color)
        name = next(
            (name for name, value in self._presets if value == self._color),
            next((preset.name for preset in ACCENT_PRESETS
                  if preset.color == self._color), "自定义"),
        )
        self.current_label.setText(f"当前：{name} · {self._color.upper()}")
        self._refresh_swatch_colors()

    def _set_checked_color(self, color: str) -> None:
        self._group.setExclusive(False)
        for (_name, value), button in zip(self._presets, self._buttons):
            button.blockSignals(True)
            button.setChecked(value == color)
            button.blockSignals(False)
        self._group.setExclusive(True)

    def _choose_color(self, color: str) -> None:
        self.set_color(color)
        self.color_changed.emit(color)

    def _refresh_swatch_colors(self) -> None:
        for (name, color), button in zip(self._presets, self._buttons):
            button.set_base_color(color)
            button.setAccessibleDescription(
                f"{name}强调色，{color.upper()}"
            )
            button.setToolTip(f"{name}\n{color.upper()}")
            button.update()
        self.updateGeometry()

    def _open_custom_dialog(self) -> None:
        dialog = QColorDialog(QColor(self._color), self.window())
        dialog.setWindowTitle("自定义强调色")
        dialog.setWindowFlags(
            dialog.windowFlags() & ~Qt.WindowContextHelpButtonHint
        )
        dialog.setOption(QColorDialog.ShowAlphaChannel, False)
        dialog.setOption(QColorDialog.DontUseNativeDialog, True)
        install_native_title_bar_sync(dialog)
        apply_local_qss(dialog)
        try:
            result = exec_modal(dialog, "AccentColorDialog", self.window())
            if result != QDialog.Accepted:
                return
            selected = dialog.selectedColor()
            if selected.isValid():
                color = normalize_accent_color(selected.name(QColor.HexRgb))
                self.set_color(color)
                self.color_changed.emit(color)
        finally:
            dialog.deleteLater()
