"""Apply Swiss accent tokens to Fluent controls that paint their own colors."""

from __future__ import annotations

from collections.abc import Callable

from PyQt5 import sip
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QWidget
from qfluentwidgets import (
    CheckBox,
    IndeterminateProgressBar,
    Pivot,
    ProgressBar,
    RadioButton,
    Slider,
    SwitchButton,
)

from gui.design_tokens import swiss_colors


def _set_colors(
    setter: Callable,
    current: tuple[QColor, QColor],
    light: str,
    dark: str,
) -> None:
    # Avoid repeated repolishes (notably setTextColor's custom stylesheet) when
    # the application revisits an already styled control during theme refresh.
    if current != (QColor(light), QColor(dark)):
        setter(light, dark)


def apply_accent_control_colors(widget: QWidget) -> bool:
    """Set both theme colors through public Fluent APIs; return if supported.

    Call after the control has finished construction. Keeping both colors on
    the control avoids Fluent deriving a second dark variant from the light
    accent. Progress status colors and the library's indicator glyphs retain
    their existing behavior.
    """
    if sip.isdeleted(widget):
        return False
    if not isinstance(
        widget,
        (CheckBox, SwitchButton, RadioButton, Pivot, ProgressBar, IndeterminateProgressBar, Slider),
    ):
        return False

    light, dark = swiss_colors(False), swiss_colors(True)
    if isinstance(widget, CheckBox):
        _set_colors(
            widget.setCheckedColor,
            (widget.lightCheckedColor, widget.darkCheckedColor),
            light.accent, dark.accent,
        )
    elif isinstance(widget, SwitchButton):
        _set_colors(
            widget.setCheckedIndicatorColor,
            (widget.indicator.lightCheckedColor, widget.indicator.darkCheckedColor),
            light.accent, dark.accent,
        )
    elif isinstance(widget, (RadioButton, Pivot)):
        _set_colors(
            widget.setIndicatorColor,
            (widget.lightIndicatorColor, widget.darkIndicatorColor),
            light.accent, dark.accent,
        )
    elif isinstance(widget, Slider):
        expected = (QColor(light.accent), QColor(dark.accent))
        if (
            (widget.lightGrooveColor, widget.darkGrooveColor) != expected
            or (widget.handle.lightHandleColor, widget.handle.darkHandleColor) != expected
        ):
            widget.setThemeColor(light.accent, dark.accent)
    elif isinstance(widget, (ProgressBar, IndeterminateProgressBar)):
        _set_colors(
            widget.setCustomBarColor,
            (widget.lightBarColor(), widget.darkBarColor()),
            light.accent, dark.accent,
        )
        if isinstance(widget, ProgressBar):
            _set_colors(
                widget.setCustomBackgroundColor,
                (widget.lightBackgroundColor, widget.darkBackgroundColor),
                light.line, dark.line,
            )

    if isinstance(widget, (CheckBox, SwitchButton, RadioButton)):
        _set_colors(
            widget.setTextColor,
            (widget.lightTextColor, widget.darkTextColor),
            light.text, dark.text,
        )
    return True
