"""Cached, local backdrop for menus; only background pixels are blurred."""

from __future__ import annotations

import weakref

from PyQt5.QtCore import QPoint, QRect, QRectF, Qt
from PyQt5.QtGui import QColor, QImage, QPainter, QPainterPath
from PyQt5.QtWidgets import QAbstractItemView, QMenu, QWidget
from qfluentwidgets import RoundMenu

from gui.design_tokens import swiss_colors
from gui.theme_surfaces import control_color, control_window, has_background
from gui.window_background import WindowBackgroundImage


def frost_settings(widget: QWidget) -> tuple[int, int]:
    owner = control_window(widget)
    if owner is None or not has_background(owner):
        return 0, 0
    return (int(owner.property("_vrfPopupBlurRadius") or 0),
            int(owner.property("_vrfPopupOpacity") or 0))


class PopupFrost:
    def __init__(self):
        self._images = weakref.WeakKeyDictionary()
        self._capturing = False

    def discard(self, popup: QWidget) -> None:
        self._images.pop(popup, None)

    def paint(self, widget: QWidget, event) -> bool:
        popup = widget.window()
        if popup.windowType() != Qt.Popup or self._capturing:
            return False
        if isinstance(widget, RoundMenu):
            # Fluent paints its face in the child list. Its outer QMenu only
            # reserves transparent margins for the shadow and must stay clear.
            return False
        parent = widget.parentWidget()
        viewport = isinstance(parent, QAbstractItemView) and widget is parent.viewport()
        if not isinstance(widget, QMenu) and not viewport:
            return False
        radius, opacity = frost_settings(widget)
        if radius <= 0:
            return False
        owner = control_window(widget)
        origin = widget.mapToGlobal(QPoint())
        key = (origin.x(), origin.y(), widget.width(), widget.height(),
               owner.width(), owner.height(), radius, opacity, swiss_colors().surface)
        panels = self._images.setdefault(popup, weakref.WeakKeyDictionary())
        cached = panels.get(widget)
        if cached is None or cached[0] != key:
            # Capture only the application window, never the screen or a menu's
            # own pixels. A padded crop avoids hard blur seams at the panel rim.
            pad = radius * 2 + 2
            area = QRect(owner.mapFromGlobal(origin), widget.size()).adjusted(-pad, -pad, pad, pad)
            image = QImage(area.size(), QImage.Format_ARGB32_Premultiplied)
            image.fill(QColor(swiss_colors().surface))
            visible = area.intersected(owner.rect())
            self._capturing = True
            try:
                if not visible.isEmpty():
                    pixels = owner.grab(visible)
                    painter = QPainter(image)
                    painter.drawPixmap(visible.topLeft() - area.topLeft(), pixels)
                    painter.end()
            finally:
                self._capturing = False
            background = WindowBackgroundImage()
            background.image = image
            blurred = background._frosted_image(image.size(), radius)
            # Wallpaper blur returns a reduced working image. Restore logical
            # pixel dimensions before cropping the panel out of its padding.
            blurred = blurred.scaled(image.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            # Keep a bounded per-open-menu snapshot, discarded when it closes.
            cached = (key, blurred.copy(pad, pad, widget.width(), widget.height()))
            panels[widget] = cached
        native_menu = isinstance(widget, QMenu)
        if native_menu:
            # QMenu clears its panel before drawing actions. Let its ordinary
            # painter preserve every action/check/submenu/scroll indicator, then
            # place the backdrop *behind* those pixels without erasing text.
            widget.paintEvent(event)
        painter = QPainter(widget)
        painter.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(widget.rect()), 6, 6)
        painter.setClipPath(clip)
        if native_menu:
            painter.setCompositionMode(QPainter.CompositionMode_DestinationOver)
        else:
            painter.fillRect(widget.rect(), QColor(swiss_colors().surface))
        painter.drawImage(widget.rect(), cached[1])
        if viewport:
            # List rows paint next, above the frosted backdrop and its tint.
            tint = control_color(widget)
            painter.fillRect(widget.rect(), tint)
        if native_menu:
            painter.fillRect(widget.rect(), QColor(swiss_colors().surface))
        painter.end()
        return native_menu
