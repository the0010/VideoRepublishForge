"""Swiss-style navigation chrome for the VideoRepublishForge desktop shell."""

from __future__ import annotations

from PyQt5.QtCore import QByteArray, Qt, QRectF
from PyQt5.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QPixmap
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QWidget

from qfluentwidgets import NavigationBar, NavigationItemPosition
from qfluentwidgets.common.icon import drawIcon
from qfluentwidgets.common.style_sheet import setCustomStyleSheet
from qfluentwidgets.components.navigation.navigation_bar import NavigationBarPushButton

from gui.design_tokens import swiss_colors
from gui.fluent_theme import theme_change_notifier
from gui.theme_surfaces import control_color, has_background, surface_color
from subforge_app.local_data_paths import APP_ICON_PATH


ROUTE_NUMBERS = {
    "translationWorkspaceInterface": "01",
    "whisperTranscribeInterface": "02",
    "onlineVideoInterface": "03",
    "videoSubmissionInterface": "04",
    "settingsInterface": "05",
}


class SwissNavigationBarPushButton(NavigationBarPushButton):
    """A wide, quiet navigation row with an accent active marker and page number."""

    def __init__(self, icon, text, isSelectable, selectedIcon=None, parent=None, number=""):
        super().__init__(icon, text, isSelectable, selectedIcon, parent)
        self.number = number
        self.setFixedSize(158, 44)
        font = QFont(self.font())
        font.setPixelSize(13)
        self.setFont(font)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(text)
        self.setAccessibleDescription("按空格或回车打开此工作区")

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter) and self.isEnabled():
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()

    def setSelected(self, isSelected: bool) -> None:
        if isSelected == self.isSelected:
            return
        self.isSelected = isSelected
        self.isAboutSelected = False
        self.update()
        self.selectedChanged.emit(isSelected)

    def paintEvent(self, event) -> None:
        del event
        colors = swiss_colors()
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.Antialiasing
            | QPainter.TextAntialiasing
            | QPainter.SmoothPixmapTransform
        )
        painter.setPen(Qt.NoPen)

        if self.isSelected:
            # Navigation feedback follows the same fill preference as other controls.
            fill = QLinearGradient(0, 0, 0, self.height())
            fill.setColorAt(0, control_color(self))
            fill.setColorAt(1, control_color(self, role="selected" if self.isPressed else "hover"))
            painter.setBrush(fill)
            painter.setPen(QPen(QColor(colors.line), 1))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(colors.accent))
            painter.drawRoundedRect(QRectF(0, 12, 3, self.height() - 24), 1.5, 1.5)
        elif self.isEnter and self.isEnabled():
            painter.setBrush(control_color(self, role="selected" if self.isPressed else "hover"))
            painter.drawRoundedRect(QRectF(self.rect()), 9, 9)

        icon_color = colors.muted if not self.isEnabled() else colors.text
        if not self.isEnabled():
            painter.setOpacity(0.68)
        drawIcon(
            self._selectedIcon or self._icon,
            painter,
            QRectF(14, 13, 18, 18),
            fill=icon_color,
        )

        painter.setOpacity(1.0)
        painter.setFont(self.font())
        painter.setPen(QColor(colors.muted if not self.isEnabled() else colors.text))
        painter.drawText(
            QRectF(43, 0, self.width() - 79, self.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            self.text(),
        )

        # Small page numbers need the same strong contrast as route names when
        # the rail has an image/desktop behind it, including very dark images.
        number_color = colors.text if has_background(self) else colors.muted
        painter.setPen(QColor(number_color))
        number_font = QFont(self.font())
        number_font.setPixelSize(10)
        painter.setFont(number_font)
        painter.drawText(
            QRectF(self.width() - 34, 0, 22, self.height()),
            Qt.AlignVCenter | Qt.AlignRight,
            self.number,
        )
        if self.hasFocus():
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(colors.text), 1, Qt.DashLine))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(5, 5, -5, -5), 5, 5)


class _BrandHeader(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("swissBrandHeader")
        self.setMinimumHeight(88)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.logo = QLabel(self)
        self.logo.setObjectName("swissBrandIcon")
        self.logo.setFixedSize(32, 32)
        self.logo.setScaledContents(False)
        self._icon_svg = APP_ICON_PATH.read_bytes()
        self._refresh_logo()
        layout.addWidget(self.logo, 0, Qt.AlignLeft | Qt.AlignVCenter)

        layout.addStretch(1)

        setCustomStyleSheet(
            self,
            """
            QWidget#swissBrandHeader { background: transparent; }
            QLabel[brandName="true"] { color: #202323; background: transparent; }
            """,
            """
            QWidget#swissBrandHeader { background: transparent; }
            QLabel[brandName="true"] { color: #ecece7; background: transparent; }
            """,
        )

        # Bound QObject method: deleting the navigation header disconnects the
        # notification automatically, with no closure retaining the widget.
        theme_change_notifier().theme_changed.connect(self._refresh_logo)

    def _refresh_logo(self) -> None:
        colors = swiss_colors()
        svg = self._icon_svg.replace(
            b"#cd3e28", colors.accent.encode("ascii")
        )
        renderer = QSvgRenderer(QByteArray(svg))
        if not renderer.isValid():
            return
        dpr = max(1.0, self.logo.devicePixelRatioF())
        width = max(1, round(self.logo.width() * dpr))
        height = max(1, round(self.logo.height() * dpr))
        pixmap = QPixmap(width, height)
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        renderer.render(
            painter,
            QRectF(0, 0, self.logo.width(), self.logo.height()),
        )
        painter.end()
        self.logo.setPixmap(pixmap)


class SwissNavigationBar(NavigationBar):
    """NavigationBar-compatible side rail with the existing qfluentwidgets API."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("swissNavigationBar")
        self.setFixedWidth(184)
        self.setIndicatorAnimationEnabled(False)
        self.vBoxLayout.setContentsMargins(0, 8, 0, 8)
        self.vBoxLayout.setSpacing(4)
        for layout in (self.topLayout, self.bottomLayout, self.scrollLayout):
            layout.setContentsMargins(12, 0, 12, 0)
            layout.setSpacing(6)

        self.scrollArea.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
        )
        self.scrollWidget.setStyleSheet(
            "QWidget#scrollWidget { background: transparent; }"
        )
        self.brand_header = _BrandHeader(self)
        self.vBoxLayout.insertWidget(0, self.brand_header, 0)
        theme_change_notifier().theme_changed.connect(self._refresh_navigation)

    def _refresh_navigation(self) -> None:
        self.update()
        for button in self.items.values():
            try:
                button.update()
            except RuntimeError:
                continue

    def addItem(
        self,
        routeKey,
        icon,
        text,
        onClick=None,
        selectable=True,
        selectedIcon=None,
        position=NavigationItemPosition.TOP,
    ):
        return self.insertItem(
            -1,
            routeKey,
            icon,
            text,
            onClick,
            selectable,
            selectedIcon,
            position,
        )

    def insertItem(
        self,
        index,
        routeKey,
        icon,
        text,
        onClick=None,
        selectable=True,
        selectedIcon=None,
        position=NavigationItemPosition.TOP,
    ):
        if routeKey in self.items:
            return self.items[routeKey]
        item = SwissNavigationBarPushButton(
            icon,
            text,
            selectable,
            selectedIcon,
            self,
            number=ROUTE_NUMBERS.get(routeKey, ""),
        )
        self.insertWidget(index, routeKey, item, onClick, position)
        return item

    def paintEvent(self, event) -> None:
        del event
        colors = swiss_colors()
        painter = QPainter(self)
        painter.fillRect(self.rect(), surface_color(self, role="sidebar"))
        painter.setPen(QPen(QColor(colors.line), 1))
        painter.drawLine(self.width() - 1, 0, self.width() - 1, self.height())
