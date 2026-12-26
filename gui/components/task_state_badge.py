"""Theme-aware task states with opaque text and a configurable semantic fill."""

from PyQt5.QtWidgets import QLabel

from gui.fluent_theme import _register_dynamic_style, refresh_widget_theme_style
from gui.theme_surfaces import apply_control_opacity, qss_color


# Each pair is (foreground, background); independent of the brand accent.
STATE_COLORS = {
    "neutral": (("#515652", "#eeeee7"), ("#c6ccc8", "#33373a")),
    "running": (("#255c86", "#e6f0f7"), ("#9dcbec", "#223747")),
    "paused": (("#795307", "#fff1cf"), ("#f0cc83", "#45391e")),
    "completed": (("#176242", "#e7f3ec"), ("#87d7b0", "#233b30")),
    "failed": (("#9f2b20", "#fbe9e5"), ("#ffb4a6", "#4a2925")),
}


class TaskStateBadge(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = None
        _register_dynamic_style(self, _state_style, "_swissStateStyleRegistered")

    def set_state(self, state: str, title: str) -> None:
        self.setText(title)
        self.setAccessibleName(f"任务状态：{title}")
        if self._state == state:
            return
        self._state = state
        self.setProperty("dirty-qss", True)
        refresh_widget_theme_style(self)


def _state_style(widget: TaskStateBadge, dark: bool) -> str:
    text, background = STATE_COLORS.get(widget._state, STATE_COLORS["neutral"])[int(dark)]
    fill = qss_color(apply_control_opacity(widget, background))
    return (f"QLabel {{ color: {text}; background-color: {fill}; border: none; "
            "border-radius: 5px; padding: 3px 8px; font-size: 12px; }")
