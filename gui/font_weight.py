"""Reversible font weight override for existing and newly created UI text."""

from __future__ import annotations

import gc

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject
from PyQt5.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox,
    QLabel, QLineEdit, QPlainTextEdit, QTextEdit, QWidget,
)
from qfluentwidgets import NavigationWidget


_BOLD_QSS = '\nQWidget[_vrfBoldFont="true"] { font-weight: bold; }'
_TEXT_WIDGETS = (
    QAbstractButton, QAbstractItemView, QAbstractSpinBox, QComboBox, QLabel,
    QLineEdit, QPlainTextEdit, QTextEdit, NavigationWidget,
)
_controller: _FontWeightFilter | None = None


class _FontWeightFilter(QObject):
    def __init__(self, app: QApplication) -> None:
        super().__init__(app)
        self.enabled = False
        self._applying = False

    def base_stylesheet(self, widget: QWidget) -> str:
        current = widget.styleSheet()
        applied = widget.property("_vrfFontAppliedQss")
        return widget.property("_vrfFontBaseQss") if applied is not None and current == applied else current

    def apply(self, widget: QWidget) -> None:
        if self._applying or sip.isdeleted(widget) or not isinstance(widget, _TEXT_WIDGETS):
            return
        if not self.enabled and not widget.property("_vrfBoldFont"):
            return
        self._applying = True
        try:
            base = self.base_stylesheet(widget)
            if self.enabled:
                # Declaration-only label styles must remain valid when a rule
                # is appended. Retain their exact original text for restoration.
                qss = f"* {{ {base} }}" if base.strip() and "{" not in base else base
                qss += _BOLD_QSS
                # Qt properties survive temporary Python wrappers for native
                # child controls; a weak Python map would lose their originals.
                widget.setProperty("_vrfFontBaseQss", base)
                widget.setProperty("_vrfFontAppliedQss", qss)
                widget.setProperty("_vrfBoldFont", True)
            else:
                qss = base
                widget.setProperty("_vrfFontBaseQss", None)
                widget.setProperty("_vrfFontAppliedQss", None)
                widget.setProperty("_vrfBoldFont", False)
            if widget.styleSheet() != qss:
                widget.setStyleSheet(qss)
        finally:
            self._applying = False

    def eventFilter(self, watched, event) -> bool:
        if (isinstance(watched, QWidget) and not sip.isdeleted(watched)
                and event.type() in (QEvent.Polish, QEvent.StyleChange)):
            # Theme refreshes and Fluent's lazy first paint can replace QSS.
            # Reapply only our weight rule, retaining the newest source style.
            if self.enabled or watched.property("_vrfBoldFont"):
                self.apply(watched)
        return False


def base_font_stylesheet(widget: QWidget) -> str:
    """Read the widget's own style without the temporary font override."""
    return _controller.base_stylesheet(widget) if _controller else widget.styleSheet()


def font_bold_enabled() -> bool:
    """Return the preference for delegates that construct their own fonts."""
    return bool(_controller and _controller.enabled)


def set_font_bold(app: QApplication, enabled: bool) -> None:
    """Apply bold text without changing font families, sizes or source styles."""
    global _controller
    if _controller is None:
        _controller = _FontWeightFilter(app)
        app.installEventFilter(_controller)
    _controller.enabled = bool(enabled)
    # Style callbacks may register Fluent widgets. Keep cyclic Qt destruction
    # callbacks out of its weak registry while the synchronous update runs.
    collecting = gc.isenabled()
    gc.disable()
    try:
        for widget in app.allWidgets():
            _controller.apply(widget)
    finally:
        if collecting:
            gc.enable()
