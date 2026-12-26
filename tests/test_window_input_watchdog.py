"""窗口输入自愈看门狗：泄漏要能修，正常模态不能误伤。"""

from __future__ import annotations

import ctypes
import logging
import sys

import pytest
from PyQt5.QtWidgets import QMainWindow

import gui.window_input_watchdog as watchdog_module
from gui.window_input_watchdog import (
    STRIKES_BEFORE_HEAL,
    _user32,
    _Watchdog,
    install_window_input_watchdog,
    modal_trail,
    native_modal,
)


pytestmark = [
    pytest.mark.serial,
    pytest.mark.skipif(
        sys.platform != "win32", reason="EnableWindow 泄漏是 Windows 特有的失效模式"
    ),
]


def _shown_window(qtbot) -> QMainWindow:
    window = QMainWindow()
    qtbot.addWidget(window)
    window.resize(320, 200)
    window.show()
    qtbot.waitExposed(window)
    return window


def _is_enabled(window: QMainWindow) -> bool:
    return bool(ctypes.windll.user32.IsWindowEnabled(int(window.winId())))


def test_watchdog_restores_input_after_an_enable_window_leak(qtbot):
    window = _shown_window(qtbot)
    healed: list[str] = []
    watchdog = _Watchdog(window, healed.append)

    ctypes.windll.user32.EnableWindow(int(window.winId()), False)
    assert not _is_enabled(window)
    # Qt 侧对这次禁用一无所知，这正是泄漏难以察觉的原因。
    assert window.isEnabled()

    for _ in range(STRIKES_BEFORE_HEAL):
        watchdog.check()

    assert _is_enabled(window)
    assert len(healed) == 1
    # 现场必须带调用栈，否则下次仍然定位不到是谁漏的。
    assert 'File "' in healed[0]


def test_watchdog_needs_repeated_strikes_before_healing(qtbot):
    """模态开关的瞬间会有一拍不一致，单次命中不能就动手。"""
    window = _shown_window(qtbot)
    healed: list[str] = []
    watchdog = _Watchdog(window, healed.append)

    ctypes.windll.user32.EnableWindow(int(window.winId()), False)
    watchdog.check()

    assert not _is_enabled(window)
    assert healed == []

    ctypes.windll.user32.EnableWindow(int(window.winId()), True)


def test_watchdog_ignores_a_window_disabled_by_a_real_modal(qtbot):
    window = _shown_window(qtbot)
    other = _shown_window(qtbot)  # 真模态就长这样：本进程另一个可见顶层窗口
    healed: list[str] = []
    watchdog = _Watchdog(window, healed.append)

    ctypes.windll.user32.EnableWindow(int(window.winId()), False)
    for _ in range(STRIKES_BEFORE_HEAL + 1):
        watchdog.check()

    assert not _is_enabled(window)
    assert healed == []

    ctypes.windll.user32.EnableWindow(int(window.winId()), True)
    other.close()


def test_healing_dismisses_a_windowless_zombie_modal(qtbot, monkeypatch):
    """`EnableWindow(TRUE)` 只还回输入，不会替用户收掉那个僵尸弹窗。

    `MaskDialogBase` 系（qfluentwidgets `MessageBox`）没有自己的原生窗口，泄漏期间
    它既盖着界面也点不动。自愈时必须顺手按下「取消」，否则用户面前仍然是一个关不掉
    的框——恢复了也看不出来。
    """
    from qfluentwidgets import MessageBox

    window = _shown_window(qtbot)
    box = MessageBox("配置已变化", "probe", window)
    qtbot.addWidget(box)
    # 刻意不 show()：`MaskDialogBase.showEvent` 会起一个淡出/淡入动画，它的
    # `finished` 槽持着 widget 的裸引用。测试结束后 widget 先被析构、动画才回调，
    # 整个进程会以 access violation 崩掉。本条测试要验的是「没有原生窗口的模态会
    # 被收掉」，与它显示与否无关。
    assert box.windowHandle() is None

    # 断言在 `reject()` 这一层，而不是等 `rejected` 信号：`MaskDialogBase.done` 会
    # 先跑一段淡出动画才真正 reject，等信号就把这条测试绑在了动画时序上。
    rejected: list[int] = []
    monkeypatch.setattr(box, "reject", lambda: rejected.append(1))
    watchdog = _Watchdog(window, None)
    monkeypatch.setattr(watchdog_module, "_active_modal_widget", lambda: box)

    ctypes.windll.user32.EnableWindow(int(window.winId()), False)
    for _ in range(STRIKES_BEFORE_HEAL):
        watchdog.check()

    assert _is_enabled(window)
    assert rejected == [1]


def test_native_modal_restores_a_leaked_disable_at_its_own_exit(qtbot, caplog):
    """模态出口就地校验：漏掉的那次当场补回来，并留下是谁漏的。"""
    window = _shown_window(qtbot)

    with caplog.at_level(logging.ERROR, logger="gui.window_input_watchdog"):
        with native_modal("FakeDialog", window):
            # 模拟「模态退出了但 EnableWindow 没还回来」。
            ctypes.windll.user32.EnableWindow(int(window.winId()), False)

    assert _is_enabled(window)
    assert any("FakeDialog" in record.message for record in caplog.records)
    assert "open:FakeDialog" in modal_trail()
    assert "close:FakeDialog" in modal_trail()


def test_native_modal_leaves_a_legitimately_disabled_host_alone(qtbot, monkeypatch):
    """嵌套模态：外层还开着的时候宿主本来就该是禁用的，别乱动。"""
    window = _shown_window(qtbot)
    outer = _shown_window(qtbot)
    monkeypatch.setattr(watchdog_module, "_active_modal_widget", lambda: outer)

    ctypes.windll.user32.EnableWindow(int(window.winId()), False)
    with native_modal("InnerDialog", window):
        pass

    assert not _is_enabled(window), "外层模态还开着，内层退出时不该把宿主放开"

    ctypes.windll.user32.EnableWindow(int(window.winId()), True)
    outer.close()


def test_install_keeps_the_watchdog_alive(qtbot):
    """PyQt 对绑定方法只持弱引用，装完就被回收的话定时器等于没装。"""
    window = _shown_window(qtbot)
    healed: list[str] = []
    timer = install_window_input_watchdog(window, log=healed.append)

    assert timer is not None
    assert timer.isActive()
    assert any(isinstance(child, _Watchdog) for child in window.children())


# ---------------------------------------------------------------------------
# ctypes 签名与失败可见性（S8 P3）
# ---------------------------------------------------------------------------
def test_the_user32_signatures_accept_a_handle_beyond_32_bit_range():
    """未声明 `argtypes` 时 ctypes 按 `c_int` 传参，超范围的 HWND 直接 `OverflowError`。

    传一个必然无效、但数值超出 32 位有符号范围的句柄：调用本身必须能发出去
    （返回 0 / FALSE），而不是在参数转换阶段就抛异常。
    """
    from ctypes import wintypes  # Windows 专用，非 win32 上连导入都会失败

    user32 = _user32()
    bogus = 0x1_0000_0001

    assert user32.IsWindowEnabled(bogus) == 0
    assert user32.IsWindowVisible(bogus) == 0

    pid = wintypes.DWORD()
    assert user32.GetWindowThreadProcessId(bogus, ctypes.byref(pid)) == 0


def test_a_real_window_handle_still_reads_back_correctly(qtbot):
    """正向对照：声明签名之后，真实句柄的读写语义一字不变。"""
    window = _shown_window(qtbot)
    hwnd = int(window.winId())

    assert bool(_user32().IsWindowEnabled(hwnd)) is True
    _user32().EnableWindow(hwnd, False)
    assert bool(_user32().IsWindowEnabled(hwnd)) is False
    _user32().EnableWindow(hwnd, True)
    assert bool(_user32().IsWindowEnabled(hwnd)) is True


def test_a_failing_check_leaves_a_trace_instead_of_vanishing(qtbot, caplog):
    """看门狗吞掉异常可以，但不能一声不吭——静默失效等于没有自愈能力。"""

    class _ExplodingWindow:
        def isVisible(self):
            raise RuntimeError("winId 炸了")

    watchdog = _Watchdog(_shown_window(qtbot), None)
    watchdog._window = _ExplodingWindow()

    with caplog.at_level(logging.DEBUG, logger="gui.window_input_watchdog"):
        watchdog.check()  # 绝不能把异常放出来

    assert any("window_input_watchdog" in record.message for record in caplog.records), (
        "本轮检查异常没有留下任何痕迹"
    )
