"""标准 Windows 标题栏的深/浅跟随应用主题（DWM 属性）。

主窗口与对话框共用 `install_native_title_bar_sync`：主窗口回到
`QMainWindow` 之后标题栏由系统画，这个模块正是让它别一直顶着系统的深浅。

可选 Desktop Acrylic 由 `gui.window_backdrop` 管理；此处仅同步标准标题栏。
"""

from __future__ import annotations

import ctypes
import sys
import weakref

from PyQt5.QtCore import QObject, pyqtSlot as Slot
from PyQt5.QtWidgets import QWidget
from qfluentwidgets import isDarkTheme
from gui.design_tokens import swiss_colors
from gui.window_backdrop import typed_dwm_setter


DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36
DWMWA_COLOR_DEFAULT = -1

_LIGHT_CAPTION = swiss_colors(dark=False).background
_LIGHT_TEXT = swiss_colors(dark=False).text
_DARK_CAPTION = swiss_colors(dark=True).background
_DARK_TEXT = swiss_colors(dark=True).text


class _TitleBarThemeSync(QObject):
    """主题信号的接收方，作为 `widget` 的子对象存在。

    连接必须挂在一个能随窗口一起消失的接收方上：`theme_change_notifier()` 是活到
    进程结束的模块级单例，PyQt 对普通闭包槽持强引用，于是每构造一次装了标题栏
    同步的对话框就往它身上加一条永不断开的连接（术语确认窗口批量加词时一条一条
    弹，增长最快）。窗口本身有 `weakref` 兜着不会泄漏，但连接表无界增长，每次
    主题切换都要空跑全部历史连接。
    """

    def __init__(self, widget: QWidget):
        super().__init__(widget)
        self._widget_ref = weakref.ref(widget)

    @Slot()
    def reapply(self) -> None:
        target = self._widget_ref()
        if target is not None:
            apply_native_title_bar_theme(target)


def install_native_title_bar_sync(widget: QWidget) -> None:
    """Keep a native Windows title bar aligned with the app theme."""
    apply_native_title_bar_theme(widget)
    try:
        from gui.fluent_theme import theme_change_notifier

        notifier = theme_change_notifier()
        syncer = _TitleBarThemeSync(widget)
        notifier.theme_changed.connect(syncer.reapply)
    except Exception:
        pass


def apply_native_title_bar_theme(widget: QWidget) -> None:
    """Apply DWM title bar colors on Windows, no-op elsewhere."""
    if sys.platform != "win32":
        return

    try:
        hwnd = int(widget.winId())
        dark = isDarkTheme()
        _set_dwm_int(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if dark else 0)
        if widget.property("_vrfAcrylicActive"):
            _set_dwm_int(hwnd, DWMWA_CAPTION_COLOR, DWMWA_COLOR_DEFAULT)
        else:
            _set_dwm_color(hwnd, DWMWA_CAPTION_COLOR, _DARK_CAPTION if dark else _LIGHT_CAPTION)
        _set_dwm_color(hwnd, DWMWA_TEXT_COLOR, _DARK_TEXT if dark else _LIGHT_TEXT)
        _set_dwm_color(hwnd, DWMWA_BORDER_COLOR, _DARK_CAPTION if dark else _LIGHT_CAPTION)
    except Exception:
        pass


def sync_native_frame_theme(widget: QWidget) -> None:
    """只让非客户区（Win11 那圈 1px 边框）的深浅跟随应用主题。

    `apply_native_title_bar_theme` 的一个子集：只写 immersive dark mode，不碰
    标题栏/文字/边框那三种颜色。给「只想翻边框深浅、不想覆盖配色」的调用方留着。
    """
    if sys.platform != "win32":
        return

    try:
        _set_dwm_int(
            int(widget.winId()),
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            1 if isDarkTheme() else 0,
        )
    except Exception:
        pass


def _set_dwm_int(hwnd: int, attribute: int, value: int) -> None:
    val = ctypes.c_int(value)
    typed_dwm_setter(ctypes.windll.dwmapi)(
        ctypes.c_void_p(hwnd),
        ctypes.c_uint(attribute),
        ctypes.byref(val),
        ctypes.sizeof(val),
    )


def _set_dwm_color(hwnd: int, attribute: int, color: str) -> None:
    val = ctypes.c_int(_to_colorref(color))
    typed_dwm_setter(ctypes.windll.dwmapi)(
        ctypes.c_void_p(hwnd),
        ctypes.c_uint(attribute),
        ctypes.byref(val),
        ctypes.sizeof(val),
    )


def _to_colorref(color: str) -> int:
    color = color.lstrip("#")
    red = int(color[0:2], 16)
    green = int(color[2:4], 16)
    blue = int(color[4:6], 16)
    return red | (green << 8) | (blue << 16)
