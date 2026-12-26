"""Window-scoped fill opacity; text and independent dialogs stay opaque."""

from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QWidget

from gui.design_tokens import swiss_colors


def has_background(widget: QWidget | None) -> bool:
    """Only the actual top-level window can opt into background surfaces."""
    return bool(widget is not None and widget.window().property("_vrfBackgroundActive"))


def background_opacity(widget: QWidget | None) -> int:
    value = widget.window().property("_vrfBackgroundOpacity") if widget is not None else None
    try:
        return max(0, min(100, int(value))) if value is not None else 50
    except (TypeError, ValueError, OverflowError):
        return 50


def surface_opacity(widget: QWidget | None) -> int:
    value = widget.window().property("_vrfSurfaceOpacity") if widget is not None else None
    try:
        return max(0, min(100, int(value))) if value is not None else 70
    except (TypeError, ValueError, OverflowError):
        return 70


def control_opacity(widget: QWidget | None) -> int:
    owner = control_window(widget)
    value = owner.property("_vrfControlOpacity") if owner is not None else None
    try:
        return max(0, min(100, int(value))) if value is not None else 70
    except (TypeError, ValueError, OverflowError):
        return 70


def control_window(widget: QWidget | None) -> QWidget | None:
    """Let transient menus follow their invoking window, stopping at dialogs.

    A popup is a separate Qt window even when it belongs to a control. Dialogs
    are independent surfaces and deliberately do not inherit this preference.
    """
    window = widget.window() if widget is not None else None
    while window is not None and window.windowType() == Qt.Popup:
        parent = window.parentWidget()
        if parent is None:
            break
        window = parent.window()
    return window


def apply_control_opacity(widget: QWidget | None, value: QColor | str) -> QColor:
    """Apply the control fill preference to a token or semantic color."""
    color = QColor(value)
    owner = control_window(widget)
    if has_background(owner):
        opacity = control_opacity(widget)
        if widget is not None and widget.window().windowType() == Qt.Popup:
            if owner.property("_vrfPopupBlurRadius"):
                opacity = max(opacity, int(owner.property("_vrfPopupOpacity") or 0))
        color.setAlpha(round(color.alpha() * opacity / 100))
    return color


def qss_color(color: QColor) -> str:
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {color.alpha()})"


def control_color(
    widget: QWidget | None, dark: bool | None = None, role: str = "surface",
) -> QColor:
    colors = swiss_colors(dark)
    return apply_control_opacity(widget, getattr(colors, role, colors.surface))


def control_qss_color(
    widget: QWidget | None, dark: bool | None = None, role: str = "surface",
) -> str:
    color = control_color(widget, dark, role)
    return qss_color(color)


def surface_color(widget: QWidget | None, dark: bool | None = None, role: str = "surface") -> QColor:
    colors = swiss_colors(dark)
    color = QColor(getattr(colors, role, colors.surface))
    # Only the fill changes; controls and popups have their own fill policies.
    # Keep this independent from the wallpaper/desktop tint behind the cards.
    if has_background(widget) and role not in {"editor", "popup"}:
        color.setAlpha(round(255 * surface_opacity(widget) / 100))
    return color


def surface_qss_color(widget: QWidget | None, dark: bool | None = None, role: str = "surface") -> str:
    color = surface_color(widget, dark, role)
    return qss_color(color)
