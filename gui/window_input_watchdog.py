"""主窗口输入自愈：发现 `WS_DISABLED` 泄漏就恢复，并留下定位用的现场。

Qt 在 Windows 上就是靠 `EnableWindow(FALSE)` 实现模态的——弹模态窗口时禁用被阻塞
的顶层窗口，关掉时再恢复。正常流程没问题；问题出在这个恢复丢了的时候（模态窗口被
异常销毁、或模态状态泄漏）：主窗口从此永久停在 `WS_DISABLED`，Windows 直接丢弃所有
发往它的鼠标消息，而 Qt 侧一无所知——`QWidget.isEnabled()` 仍是 True，事件循环仍在
跑，界面仍在刷新。

qfluentwidgets 的 `MaskDialogBase`（`MessageBox` / `MessageBoxBase`）会把这件事放大
成"应用卡死"：它用 `setWindowFlags(Qt.FramelessWindowHint)` 把窗口类型退化成
`Qt::Widget`，只是主窗口里的一个子控件，没有自己的原生窗口。主窗口一禁用，它自己
也点不动——用户看到的就是一个既点不了按钮、也关不掉的弹窗。

判据是「Qt 认为可用 + Win32 认为禁用 + 本进程没有别的可见顶层窗口」。第三个条件用来
排除真有模态窗口开着的正常状态。命中就恢复输入，并把调用栈记进日志，方便定位到底是
谁漏的——栈顶通常就是当时卡住的那个对话框的 `exec()`。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import traceback
from contextlib import contextmanager
from typing import Callable, Iterator, List, Optional

from PyQt5.QtCore import QObject, QTimer
from PyQt5.QtWidgets import QApplication, QDialog, QWidget


logger = logging.getLogger(__name__)

# 500ms × 2 拍 = 最坏 1s 恢复。原来是 2000ms × 2 拍，最坏 4s——那已经长到用户会
# 认定「程序卡死了」并去杀进程（实测日志里就是这么结束的）。
CHECK_INTERVAL_MS = 500
# 连续命中多少次才认定是泄漏。原生模态开关的瞬间会有一拍不一致，别把它当故障。
STRIKES_BEFORE_HEAL = 2

_signatures_declared = False


def _user32():
    """取 `user32` 并保证参数/返回类型已声明（只声明一次）。

    ctypes 默认按 `c_int` 传参：HWND 一旦超出 32 位有符号范围就抛 `OverflowError`，
    而 `check()` 的兜底 `except` 会把它整个吞掉——看门狗从此静默失效，正好与这个
    模块「必须留下定位现场」的设计意图相反。
    """
    global _signatures_declared
    user32 = ctypes.windll.user32
    if _signatures_declared:
        return user32
    from ctypes import wintypes

    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.restype = wintypes.BOOL
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.EnableWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _signatures_declared = True
    return user32


#: 最近若干次原生模态的开关流水。看门狗命中时一并记进日志——「主窗口为什么是
#: WS_DISABLED」的答案几乎总是「上一个原生模态没把 EnableWindow 还回来」，而光看
#: 调用栈只看得到当时卡住的那个框，看不到真正漏掉的那个。
_MODAL_TRAIL: List[str] = []
_MODAL_TRAIL_LIMIT = 12


def note_modal(event: str, label: str) -> None:
    """记一笔原生模态现场。``event`` 取 ``open`` / ``close``。"""
    _MODAL_TRAIL.append(f"{event}:{label}")
    del _MODAL_TRAIL[:-_MODAL_TRAIL_LIMIT]


def describe_last_modal() -> str:
    return " -> ".join(_MODAL_TRAIL) if _MODAL_TRAIL else "(无)"


def modal_trail() -> List[str]:
    """给测试用的只读视图。"""
    return list(_MODAL_TRAIL)


def _active_modal_widget() -> Optional[QWidget]:
    """当前的模态控件。独立成函数是给测试留的注入点——真正要覆盖的失效模式
    （没有原生窗口的模态）在 headless 测试里造不出来。"""
    return QApplication.activeModalWidget()


@contextmanager
def native_modal(label: str, owner: Optional[QWidget] = None) -> Iterator[None]:
    """跑一个原生模态，并在它退出时就地校验宿主窗口的输入有没有被还回来。

    Qt 在 Windows 上靠 `EnableWindow(FALSE)` 实现模态，退出时再还回去。还不回去的
    那一次就是本模块要治的病根。看门狗是最后一道兜底（最坏 1 秒），但它只能在事后
    从「Qt 说可用、Win32 说禁用」这个组合上反推；在每个模态的出口顺手查一遍，既能
    当场修好（用户根本察觉不到），又能把 `label` 记进流水，直接指认是哪个对话框漏
    的——光靠看门狗的调用栈只看得到**当时卡住**的那个框，看不到**真正漏掉**的那个。
    """
    note_modal("open", label)
    try:
        yield
    finally:
        note_modal("close", label)
        _restore_window_input(owner, label)


def _restore_window_input(owner: Optional[QWidget], label: str) -> None:
    if sys.platform != "win32" or owner is None:
        return
    try:
        window = owner.window()
        if window is None or not window.isVisible() or not window.isEnabled():
            return
        # 还有别的原生模态开着时，宿主本来就该是禁用的（嵌套对话框）。
        if _active_modal_widget() is not None:
            return
        user32 = _user32()
        hwnd = int(window.winId())
        if user32.IsWindowEnabled(hwnd):
            return
        user32.EnableWindow(hwnd, True)
        user32.SetForegroundWindow(hwnd)
        logger.error(
            "[window_input_watchdog] %s 退出后宿主窗口仍是 WS_DISABLED，已就地恢复。"
            " hwnd=%s 模态流水=%s",
            label,
            hwnd,
            describe_last_modal(),
        )
    except Exception:
        # 与 `_Watchdog.check` 同理：这层护栏永远不能反过来弄崩调用方。
        logger.debug(
            "[window_input_watchdog] %s 的出口校验异常，已跳过", label, exc_info=True
        )


def install_window_input_watchdog(
    window: QWidget,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[QTimer]:
    """给 ``window`` 装上自愈定时器；非 Windows 平台直接返回 None。"""
    if sys.platform != "win32":
        return None

    # 必须挂在 window 下：PyQt 对绑定方法的连接只持弱引用，纯 Python 对象会被
    # 立刻回收，定时器照常触发但槽已经断了。
    watchdog = _Watchdog(window, log)
    timer = QTimer(window)
    timer.setInterval(CHECK_INTERVAL_MS)
    timer.timeout.connect(watchdog.check)
    timer.start()
    return timer


class _Watchdog(QObject):
    def __init__(self, window: QWidget, log: Optional[Callable[[str], None]]) -> None:
        super().__init__(window)
        self._window = window
        self._log = log
        self._strikes = 0

    def check(self) -> None:
        try:
            self._check()
        except Exception:
            # 看门狗自身永远不能弄崩主窗口，但也不能一声不吭地失效：
            # 静默的自愈能力等于没有自愈能力。
            logger.debug("[window_input_watchdog] 本轮检查异常，已跳过", exc_info=True)

    def _check(self) -> None:
        window = self._window
        if window is None or not window.isVisible():
            self._strikes = 0
            return

        user32 = _user32()
        hwnd = int(window.winId())

        # Qt 认为可用、Win32 认为禁用 —— 只有这个组合才是我们要找的泄漏。
        if not window.isEnabled() or user32.IsWindowEnabled(hwnd):
            self._strikes = 0
            return

        # 真有原生模态开着时，它是本进程另一个可见的顶层窗口。那是正常状态。
        if _has_other_visible_top_level(hwnd):
            self._strikes = 0
            return

        self._strikes += 1
        if self._strikes < STRIKES_BEFORE_HEAL:
            return
        self._strikes = 0

        modal = _active_modal_widget()
        popup = QApplication.activePopupWidget()
        message = (
            "[window_input_watchdog] 主窗口被 Win32 禁用但没有原生模态在开，"
            "判定为 EnableWindow 泄漏，已自动恢复输入。"
            f" hwnd={hwnd} activeModalWidget={modal!r} activePopupWidget={popup!r}"
            f" 最近的模态现场={describe_last_modal()}\n"
            "检测时的调用栈（栈顶通常就是卡住的那个对话框的 exec()）:\n"
            + "".join(traceback.format_stack())
        )
        user32.EnableWindow(hwnd, True)

        # 恢复了「窗口可点」还不够：焦点仍在那个不存在的模态上，用户要先自己点一下
        # 标题栏才拿得回键盘。
        user32.SetForegroundWindow(hwnd)
        window.activateWindow()

        # 屏幕上要是还挂着一个没有原生窗口的僵尸模态（MaskDialogBase 系），它会继续
        # 盖住界面、并且照样点不动——EnableWindow 只还回了输入，没还回它的窗口。
        # 直接按「取消」把它收掉：确认框的安全默认永远是不做事。
        if isinstance(modal, QDialog) and modal.windowHandle() is None:
            logger.error(
                "[window_input_watchdog] 收掉无原生窗口的僵尸模态: %r", modal
            )
            try:
                modal.reject()
            except RuntimeError:
                pass

        if self._log is not None:
            self._log(message)


def _has_other_visible_top_level(self_hwnd: int) -> bool:
    """本进程是否还有别的可见顶层窗口（原生模态就长这样）。"""
    from ctypes import wintypes

    user32 = _user32()
    kernel32 = ctypes.windll.kernel32
    own_pid = kernel32.GetCurrentProcessId()
    found: List[int] = []

    # 回调的返回类型是 Win32 `BOOL`（`c_int`），不是 `c_bool`。
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        # 声明成 HWND（`c_void_p`）之后回调收到的是 int 或 None，不再是句柄对象。
        handle = int(hwnd or 0)
        if pid.value == own_pid and handle != self_hwnd:
            if user32.IsWindowVisible(hwnd):
                found.append(handle)
                return False
        return True

    user32.EnumWindows(callback, None)
    return bool(found)
