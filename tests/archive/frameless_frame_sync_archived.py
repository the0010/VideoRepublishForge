"""无边框窗口的边框失步哨兵与纠正路径。

这些用例全部用打桩的几何访问器驱动，并直接调用被排进事件循环的回调，不依赖
真实定时器——否则在没有窗口管理器介入的测试环境里既不稳定又会拖慢整轮。
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes

import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QWidget
from qfluentwidgets import qconfig

import gui.main_window as main_window_module
from gui.main_window import MainWindow
from subforge_app import logging_setup


# 本机实测的健康值（Qt 6.10.3 / Windows 26200 / 150% 缩放）：正常态与最大化
# 各有一组不同的正确边距，都不是零。生产代码里绝不能写死这些数。
_HEALTHY_NORMAL_MARGINS = (-7, 0, -7, -7)
_HEALTHY_MAXIMIZED_MARGINS = (0, 7, 0, 0)


class _FrameProbe(QWidget):
    """只承载边框哨兵所需状态的替身，方法直接借用 MainWindow 的实现。

    这些方法都只碰自身属性和几个几何访问器，而访问器在用例里几乎全被打了桩，
    真正需要的只是一个活着的 QWidget。反过来，每建一个 MainWindow 都要连带建起
    五个页面、预览表和后台服务；本模块二十多条用例各建一个，会在整轮测试里堆出
    可观的 Qt 对象与句柄，实测足以让后面依赖 QThread 的用例起不来线程而超时。

    用零参 `super()` 的那几个（nativeEvent、changeEvent）借不过来——它们绑死了
    MainWindow 这个类，需要它们的用例走 `real_window`。
    """

    _screen_key = MainWindow._screen_key
    _screen_for_rect = MainWindow._screen_for_rect
    _apply_minimum_size = MainWindow._apply_minimum_size
    _log_minimum_size_floor = MainWindow._log_minimum_size_floor
    _clamp_to_available_geometry = MainWindow._clamp_to_available_geometry
    _normal_geometry_offscreen = MainWindow._normal_geometry_offscreen
    _clamp_normal_geometry = MainWindow._clamp_normal_geometry
    _verify_clamped_geometry = MainWindow._verify_clamped_geometry
    _user_is_holding_the_mouse = MainWindow._user_is_holding_the_mouse
    _arm_clamp_normal_geometry = MainWindow._arm_clamp_normal_geometry
    _clamp_normal_geometry_unless_dragging = (
        MainWindow._clamp_normal_geometry_unless_dragging
    )
    _invalidate_user_placed_geometry = MainWindow._invalidate_user_placed_geometry
    _restore_window_state = MainWindow._restore_window_state
    _verify_restored_geometry = MainWindow._verify_restored_geometry
    _save_window_state = MainWindow._save_window_state
    _qt_frame_margins = MainWindow._qt_frame_margins
    _capture_frame_margin_baseline = MainWindow._capture_frame_margin_baseline
    _frame_margin_desync = MainWindow._frame_margin_desync
    _client_rect_desync = MainWindow._client_rect_desync
    _frame_desync = MainWindow._frame_desync
    _track_minimize_drift = MainWindow._track_minimize_drift
    _log_frame_state = MainWindow._log_frame_state
    _schedule_frame_resync = MainWindow._schedule_frame_resync
    _resync_native_frame = MainWindow._resync_native_frame
    _confirm_frame_desync = MainWindow._confirm_frame_desync
    _verify_frame_resync = MainWindow._verify_frame_resync
    _report_frame_resync = MainWindow._report_frame_resync
    _jitter_window_size = MainWindow._jitter_window_size
    _finish_frame_jitter = MainWindow._finish_frame_jitter
    _repaint_everything = MainWindow._repaint_everything

    def __init__(self):
        super().__init__()
        self.resize(1200, 920)
        # 与 MainWindow.__init__ 里那一组同名状态保持一致
        self._frame_resync_reason = "unknown"
        self._pending_desync = None
        self._frame_transient_count = 0
        self._frame_margin_baseline = {}
        self._frame_baseline_key = None
        self._minimized_normal_geometry = None
        self._frame_force_jitter = False
        self._frame_jitter_active = False
        self._frame_jitter_restore = None
        self._clamp_retry_remaining = 0
        self._user_is_sizing_or_moving = False
        self._sizemove_saw_user_press = False
        self._sizemove_entry_geometry = None
        self._user_placed_normal_geometry = None
        self._min_size_floor_warned = set()
        self._restored_geometry_request = None
        self._frame_resync_timer = QTimer(self)
        self._frame_resync_timer.setSingleShot(True)
        self._frame_resync_timer.setInterval(main_window_module._FRAME_RESYNC_DELAY_MS)
        self._frame_resync_timer.timeout.connect(self._resync_native_frame)


@pytest.fixture
def window(qtbot):
    probe = _FrameProbe()
    qtbot.addWidget(probe)
    return probe


@pytest.fixture
def real_window(qtbot):
    """需要真实 MainWindow 的用例专用：借不过来的那几个覆写方法只在它身上成立。"""
    win = MainWindow()
    qtbot.addWidget(win)
    yield win
    win.close()


@pytest.fixture
def deferred(monkeypatch):
    """截下 QTimer.singleShot 排队的回调，由用例自己决定何时执行。"""
    calls: list = []

    class _StubTimer(QTimer):
        @staticmethod
        def singleShot(interval, callback):
            calls.append((interval, callback))

    monkeypatch.setattr(main_window_module, "QTimer", _StubTimer)
    return calls


def _run_deferred(deferred, index=0):
    _interval, callback = deferred.pop(index)
    callback()


def _clamped_landing(win, calls) -> QRect:
    """把截下来的 (resize, move) 实参换算回窗口最终的**客户区**矩形。

    `move()` 对顶层窗口设的是 frame 左上角，而夹取读入与比对的都是客户区矩形，两者
    差一个边框环（H13）。用例必须换算回来才是在检查「窗口真的落在哪」——直接拿 move
    的实参当落点，锁住的正是那个差一环的错误行为。
    """
    size = next(value for name, value in calls if name == "resize")
    point = next(value for name, value in calls if name == "move")
    margins = win._qt_frame_margins()
    return QRect(point + QPoint(margins[0], margins[1]), size)


def _stub_geometry(monkeypatch, win, *, margins, maximized=False):
    """把窗口伪装成某个显示状态，避开真实窗口管理器的不确定性。"""
    monkeypatch.setattr(win, "isVisible", lambda: True)
    monkeypatch.setattr(win, "isMinimized", lambda: False)
    monkeypatch.setattr(win, "isMaximized", lambda: maximized)
    monkeypatch.setattr(win, "_qt_frame_margins", lambda: margins)
    monkeypatch.setattr(win, "_screen_key", lambda: ("TEST", 144, 150))


# --------------------------------------------------------------------------
# 边距基准哨兵
# --------------------------------------------------------------------------


def test_healthy_margins_are_recorded_as_baseline_and_do_not_flag(window, monkeypatch):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)

    assert window._frame_margin_desync() is None
    assert window._frame_margin_baseline[False] == _HEALTHY_NORMAL_MARGINS
    # 基准建立之后再看一次同样的值，仍然不该报警
    assert window._frame_margin_desync() is None


def test_healthy_maximized_margins_do_not_flag(window, monkeypatch):
    _stub_geometry(
        monkeypatch, window, margins=_HEALTHY_MAXIMIZED_MARGINS, maximized=True
    )

    assert window._frame_margin_desync() is None
    assert window._frame_margin_desync() is None
    assert window._frame_margin_baseline == {True: _HEALTHY_MAXIMIZED_MARGINS}


def test_margins_deviating_from_the_baseline_flag_a_desync(window, monkeypatch):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    assert window._frame_margin_desync() is None

    monkeypatch.setattr(window, "_qt_frame_margins", lambda: (0, 0, 0, 0))
    result = window._frame_margin_desync()

    assert result is not None
    margins, baseline, delta = result
    assert margins == (0, 0, 0, 0)
    assert baseline == _HEALTHY_NORMAL_MARGINS
    assert delta == (7, 0, 7, 7)


def test_margin_drift_within_tolerance_is_not_a_desync(window, monkeypatch):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    assert window._frame_margin_desync() is None

    tolerated = tuple(
        value + main_window_module._FRAME_SYNC_TOLERANCE_PX
        for value in _HEALTHY_NORMAL_MARGINS
    )
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: tolerated)

    assert window._frame_margin_desync() is None


def test_each_window_state_keeps_its_own_baseline(window, monkeypatch):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    assert window._frame_margin_desync() is None

    maximized = {"value": False}
    monkeypatch.setattr(window, "isMaximized", lambda: maximized["value"])
    maximized["value"] = True
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_MAXIMIZED_MARGINS)

    # 最大化的正确值跟正常态完全不同，不能被正常态的基准判成失步
    assert window._frame_margin_desync() is None
    assert window._frame_margin_baseline == {
        False: _HEALTHY_NORMAL_MARGINS,
        True: _HEALTHY_MAXIMIZED_MARGINS,
    }

    # 反过来也一样：正常态的那组值出现在最大化状态下就是真失步
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    result = window._frame_margin_desync()
    assert result is not None
    assert result[1] == _HEALTHY_MAXIMIZED_MARGINS

    maximized["value"] = False
    assert window._frame_margin_desync() is None


def test_screen_change_rebuilds_the_baseline_instead_of_flagging(window, monkeypatch):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    assert window._frame_margin_desync() is None

    monkeypatch.setattr(window, "_screen_key", lambda: ("OTHER", 96, 100))
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: (-4, 0, -4, -4))

    assert window._frame_margin_desync() is None
    assert window._frame_margin_baseline == {False: (-4, 0, -4, -4)}


# --------------------------------------------------------------------------
# 最小化漂移哨兵
# --------------------------------------------------------------------------


def _arm_minimize_drift(monkeypatch, win, before: QRect):
    minimized = {"value": True}
    monkeypatch.setattr(win, "isVisible", lambda: True)
    monkeypatch.setattr(win, "isMinimized", lambda: minimized["value"])
    monkeypatch.setattr(win, "_screen_key", lambda: ("TEST", 144, 150))
    monkeypatch.setattr(win, "normalGeometry", lambda: before)
    assert win._track_minimize_drift() is False
    minimized["value"] = False
    return minimized


def test_unchanged_geometry_across_minimize_restore_is_not_drift(window, monkeypatch):
    before = QRect(120, 80, 1300, 950)
    _arm_minimize_drift(monkeypatch, window, before)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(before))

    assert window._track_minimize_drift() is False


def test_geometry_drift_across_minimize_restore_forces_a_repair(window, monkeypatch):
    scheduled = []
    before = QRect(120, 80, 1300, 950)
    _arm_minimize_drift(monkeypatch, window, before)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(112, 73, 1300, 950))
    monkeypatch.setattr(
        window,
        "_schedule_frame_resync",
        lambda reason, force_jitter=False: scheduled.append((reason, force_jitter)),
    )

    assert window._track_minimize_drift() is True
    assert scheduled == [("minimize drift", True)]


def test_drift_is_ignored_when_the_display_changed_in_between(window, monkeypatch):
    before = QRect(120, 80, 1300, 950)
    _arm_minimize_drift(monkeypatch, window, before)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(60, 40, 650, 475))
    monkeypatch.setattr(window, "_screen_key", lambda: ("OTHER", 96, 100))

    assert window._track_minimize_drift() is False


def test_unclaimed_drift_also_clamps_the_normal_geometry(window, monkeypatch):
    """漂移那条路径已经证明用户没碰过窗口，第三路哨兵才敢动手纠正。"""
    clamped = []
    before = QRect(120, 80, 1300, 950)
    _arm_minimize_drift(monkeypatch, window, before)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(112, 73, 1300, 950))
    monkeypatch.setattr(window, "_schedule_frame_resync", lambda *a, **k: None)
    monkeypatch.setattr(
        window, "_clamp_normal_geometry", lambda reason: clamped.append(reason) or True
    )

    assert window._track_minimize_drift() is True
    assert clamped == ["minimize drift"]


# --------------------------------------------------------------------------
# 还原态几何越出可用区（第三路哨兵与夹取）
# --------------------------------------------------------------------------


class _FakeScreen:
    """只提供 availableGeometry 的屏幕替身，免得用例依赖本机的实际分辨率。"""

    def __init__(self, available: QRect):
        self._available = available

    def availableGeometry(self) -> QRect:
        return QRect(self._available)


# 故障日志里那块屏：2560x1600，任务栏吃掉底部之后工作区 2560x1528
_AVAILABLE = QRect(0, 0, 2560, 1528)


def _stub_screen(monkeypatch, win, available: QRect = _AVAILABLE):
    screen = _FakeScreen(available)
    monkeypatch.setattr(win, "_screen_for_rect", lambda rect: screen)
    return screen


def test_clamping_leaves_a_geometry_that_already_fits_untouched(window, monkeypatch):
    _stub_screen(monkeypatch, window)
    rect = QRect(200, 150, 1300, 950)

    assert window._clamp_to_available_geometry(rect) == rect


def test_clamping_shrinks_a_geometry_larger_than_the_available_area(window, monkeypatch):
    _stub_screen(monkeypatch, window)

    # 比可用区还大：先缩到可用区大小，再贴到可用区左上角
    result = window._clamp_to_available_geometry(QRect(-100, -80, 3000, 1700))

    assert result == QRect(0, 0, 2560, 1528)


def test_clamping_slides_an_offscreen_geometry_back_inside(window, monkeypatch):
    _stub_screen(monkeypatch, window)

    # 日志里实测过的形态之一：宽度顶满屏宽、上下左右都越界
    result = window._clamp_to_available_geometry(QRect(115, 0, 2560, 1512))

    assert result == QRect(0, 0, 2560, 1512)
    assert _AVAILABLE.contains(result)


def test_clamping_without_a_usable_screen_returns_the_rect_unchanged(window, monkeypatch):
    monkeypatch.setattr(window, "_screen_for_rect", lambda rect: None)
    rect = QRect(-500, -400, 3000, 1700)

    assert window._clamp_to_available_geometry(rect) == rect


def test_a_geometry_inside_the_available_area_is_not_flagged(window, monkeypatch):
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(200, 150, 1300, 950))

    assert window._normal_geometry_offscreen() is None


def test_a_window_the_user_dragged_partly_offscreen_is_not_flagged(window, monkeypatch):
    """把窗口拖出屏幕一点是完全合法的操作，哨兵不能跟用户较劲。"""
    _stub_screen(monkeypatch, window)
    nudge = main_window_module._NORMAL_GEOMETRY_OFFSCREEN_PX - 1
    monkeypatch.setattr(
        window, "normalGeometry", lambda: QRect(2560 - 1300 + nudge, -nudge, 1300, 950)
    )

    assert window._normal_geometry_offscreen() is None


def test_a_geometry_far_outside_the_available_area_is_flagged(window, monkeypatch):
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(115, 0, 2560, 1512))

    result = window._normal_geometry_offscreen()

    assert result is not None
    geometry, available, overflow = result
    assert geometry == QRect(115, 0, 2560, 1512)
    assert available == _AVAILABLE
    # (左, 上, 右, 下)：右边探出 115px，其余都在里面
    assert overflow == (-115, 0, 115, -16)


def test_an_overhang_that_swallows_a_title_bar_button_is_flagged(window, monkeypatch):
    """越界量落在「手动拖得出来」与「实测故障值」之间的那一段也必须报。

    这一段正是阈值定高了就会漏掉的地方：标题栏三个按钮各 46 逻辑宽、贴最右端，
    右边越界 48 就已经让整个关闭按钮够不到了，可它离实测那三组越界量（89 / 77 /
    98）还差得远。守住这条用例，阈值就不会再被随手调回那种「控件已经死了、哨兵
    还不响」的量级。
    """
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(1308, 100, 1300, 950))

    result = window._normal_geometry_offscreen()

    assert result is not None
    _, _, overflow = result
    assert overflow[2] == 48


def test_a_geometry_bigger_than_the_available_area_is_flagged(window, monkeypatch):
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(0, 0, 2560, 1600))

    assert window._normal_geometry_offscreen() is not None


def test_clamping_the_normal_geometry_resizes_before_moving(window, monkeypatch, deferred):
    """旧断言锁的是 clamped 与落点差一个边框环的错误行为（H13）。

    原来这里写的是 `calls[1][1].x() == 0`，即「move 的实参必须等于 clamped.x()」。
    可 `move()` 设的是 frame 左上角、`normalGeometry()` 读的是客户区，两者差一个
    边框环——按旧断言写回，客户区会落在 −margins 处，每夹一次就朝左上挪一格。
    """
    calls = []
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(115, 0, 2560, 1512))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    assert window._clamp_normal_geometry("minimize drift") is True
    assert [name for name, _value in calls] == ["resize", "move"]
    # resize 设的就是客户区尺寸，与 clamped.size() 同坐标系，原样传
    assert calls[0][1] == QSize(2560, 1512)
    # move 要按边框环反向补偿：p = clamped.topLeft() - (left, top) 边距
    assert calls[1][1] == QPoint(0, 0) - QPoint(
        _HEALTHY_NORMAL_MARGINS[0], _HEALTHY_NORMAL_MARGINS[1]
    )
    # 换算之后客户区正好落在 clamped 上，这才是这条用例真正要守的东西
    assert _clamped_landing(window, calls) == QRect(0, 0, 2560, 1512)


def test_clamping_compensates_the_frame_ring_so_the_client_lands_on_the_clamp(
    window, monkeypatch, deferred
):
    """H13 的核心：写回必须换算到与读入同一套坐标系。

    实测边距 (-7, 0, -7, -7)、要求夹到 x=522 时，日志里随后回读到的是 x=515——
    差值逐位等于 margins 的 (左, 上)。夹取自己成了漂移泵，每夹一次左移 7px。
    """
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(
        window, "normalGeometry", lambda: QRect(_USER_PLACED_2026_07_31)
    )
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    assert window._clamp_normal_geometry("display change") is True

    clamped = QRect(522, 74, 1185, 863)
    assert calls[0][1] == clamped.size()
    # 522 - (-7) = 529：frame 落在 529，客户区才落回 522
    assert calls[1][1] == QPoint(529, 74)
    assert _clamped_landing(window, calls) == clamped


def test_clamping_introduces_no_offset_when_there_is_no_frame_ring(
    window, monkeypatch, deferred
):
    """边距全 0 时补偿必须是恒等的，别为了修 H13 反过来引入一个新偏移。"""
    calls = []
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: (0, 0, 0, 0))
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(115, 0, 2560, 1512))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    assert window._clamp_normal_geometry("minimize drift") is True
    assert calls[1][1] == QPoint(0, 0)
    assert calls[0][1] == QSize(2560, 1512)


def test_a_clamp_that_landed_where_it_was_asked_logs_no_error(
    window, monkeypatch, deferred, caplog
):
    """回读一致就该安静：这条日志一旦变成常态就没人再看它。"""
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    geometry = {"value": QRect(_DRIFTED_2026_07_31)}
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(geometry["value"]))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    assert window._clamp_normal_geometry("window state change") is True
    # 回读排在 0ms 上，因为 Qt 要回到事件循环才更新几何
    assert [interval for interval, _cb in deferred] == [0]

    # 窗口真的落到了要求的位置
    geometry["value"] = _clamped_landing(window, calls)
    with caplog.at_level(logging.ERROR, logger="gui.main_window"):
        _run_deferred(deferred)

    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


def test_a_clamp_that_missed_its_target_is_reported_without_clamping_again(
    window, monkeypatch, deferred, caplog
):
    """H13 只有回读才抓得住：原来的日志只记「要求什么」，从不记「落在哪」。

    自检不许自己再夹一次——夹完再读、读完再夹会组成一个自激的震荡环。
    """
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    geometry = {"value": QRect(_DRIFTED_2026_07_31)}
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(geometry["value"]))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    assert window._clamp_normal_geometry("window state change") is True
    landed = _clamped_landing(window, calls)
    # 修补之前的实际落点：整体差一个边框环
    geometry["value"] = landed.translated(
        _HEALTHY_NORMAL_MARGINS[0], _HEALTHY_NORMAL_MARGINS[1]
    )
    calls.clear()

    with caplog.at_level(logging.ERROR, logger="gui.main_window"):
        _run_deferred(deferred)

    reports = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and "did not land where it was asked to" in record.getMessage()
    ]
    assert len(reports) == 1
    # 只记日志，不再夹一次，也不再排一次回读
    assert calls == []
    assert deferred == []


def test_clamping_the_normal_geometry_is_a_noop_when_it_already_fits(window, monkeypatch):
    calls = []
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(200, 150, 1300, 950))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    assert window._clamp_normal_geometry("minimize drift") is False
    assert calls == []


def test_clamping_is_deferred_while_the_window_is_maximized(window, monkeypatch):
    """最大化时 resize/move 都是空操作，硬夹只会把最大化状态弄坏。"""
    calls = []
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(115, 0, 2560, 1512))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    assert window._clamp_normal_geometry("minimize drift") is False
    assert calls == []


# --------------------------------------------------------------------------
# 最小尺寸：DPI 折算 + 按当前屏可用区取小
# --------------------------------------------------------------------------

# 1080p @150%：逻辑可用区约 1280x672。旧的 setMinimumSize(1200, 920) 在这块屏上
# 高度就已经无解，_MIN_WINDOW_SIZE 必须整个装得下。
_AVAILABLE_1080P_150 = QRect(0, 0, 1280, 672)


def test_the_minimum_size_is_the_constant_on_a_roomy_screen(window, monkeypatch):
    _stub_screen(monkeypatch, window)

    window._apply_minimum_size()

    assert window.minimumSize() == main_window_module._MIN_WINDOW_SIZE


def test_the_minimum_size_fits_a_1080p_150_percent_screen(window, monkeypatch):
    """这条用例就是本次改动的目的：常量本身必须装得进小屏，无需被压。"""
    _stub_screen(monkeypatch, window, _AVAILABLE_1080P_150)

    window._apply_minimum_size()

    assert window.minimumSize() == main_window_module._MIN_WINDOW_SIZE
    assert window.minimumSize().width() <= _AVAILABLE_1080P_150.width()
    assert window.minimumSize().height() <= _AVAILABLE_1080P_150.height()


def test_the_minimum_size_is_capped_per_axis_by_a_tiny_screen(window, monkeypatch):
    """比常量还小的可用区（超低分辨率 / 巨大任务栏）要逐轴压下来，不能整体缩放。"""
    _stub_screen(monkeypatch, window, QRect(0, 0, 1024, 480))

    window._apply_minimum_size()

    assert window.minimumSize() == QSize(
        main_window_module._MIN_WINDOW_SIZE.width(), 480
    )


def test_the_minimum_size_falls_back_to_the_constant_without_a_screen(
    window, monkeypatch
):
    monkeypatch.setattr(window, "_screen_for_rect", lambda rect: None)

    window._apply_minimum_size()

    assert window.minimumSize() == main_window_module._MIN_WINDOW_SIZE


def test_a_display_event_recomputes_the_minimum_size_before_clamping(
    window, monkeypatch, deferred
):
    """顺序不能反：夹取按最小尺寸算位置，先夹后改等于用上一块屏的下限夹这一块。"""
    order = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(window, "_jitter_window_size", lambda reason: True)
    monkeypatch.setattr(
        window, "_apply_minimum_size", lambda: order.append("minimum size")
    )
    monkeypatch.setattr(
        window, "_arm_clamp_normal_geometry", lambda reason: order.append("clamp")
    )
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)

    window._schedule_frame_resync("display change", force_jitter=True)
    window._resync_native_frame()

    assert order == ["minimum size", "clamp"]


# --------------------------------------------------------------------------
# 可用区比窗口真实下限还小：夹取只能贴边，而且必须说出来
# --------------------------------------------------------------------------

# 下限比可用区大的极端局面。真实下限 = max(setMinimumSize, 布局 minimumSizeHint)，
# 裸 QWidget 没有布局，所以在探针上直接 setMinimumSize 就等于设定了真实下限。
_TOO_SMALL_AVAILABLE = QRect(0, 0, 700, 500)
_FLOOR = QSize(800, 620)


def test_clamping_uses_the_real_floor_when_the_available_area_is_smaller(
    window, monkeypatch
):
    """按 min(rect, available) 算会得到一个窗口根本达不到的尺寸，位置也就跟着错。

    Qt 不会把窗口缩到最小尺寸以下，那种「夹完仍越界却自认成功」正是哨兵一直在报、
    重试链路一直在空转的原因。
    """
    window.setMinimumSize(_FLOOR)
    _stub_screen(monkeypatch, window, _TOO_SMALL_AVAILABLE)

    result = window._clamp_to_available_geometry(QRect(-40, -30, 1000, 900))

    # 尺寸落在真实下限上，而不是可用区大小
    assert result.size() == _FLOOR
    # 贴住可用区左上角：溢出免不了，但必须溢在右下，别把标题栏推出屏幕上沿
    assert result.topLeft() == _TOO_SMALL_AVAILABLE.topLeft()
    assert result.right() + 1 - _TOO_SMALL_AVAILABLE.width() == (
        _FLOOR.width() - _TOO_SMALL_AVAILABLE.width()
    )
    assert result.bottom() + 1 - _TOO_SMALL_AVAILABLE.height() == (
        _FLOOR.height() - _TOO_SMALL_AVAILABLE.height()
    )


def test_an_unclampable_available_area_is_reported_once_per_screen(
    window, monkeypatch, caplog
):
    """夹取挂在重试链与每次显示环境事件上，不去重会把一条真信息刷成几十行。"""
    window.setMinimumSize(_FLOOR)
    _stub_screen(monkeypatch, window, _TOO_SMALL_AVAILABLE)
    rect = QRect(-40, -30, 1000, 900)

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window._clamp_to_available_geometry(rect)
        window._clamp_to_available_geometry(rect)
        window._clamp_to_available_geometry(rect)

    reports = [
        record
        for record in caplog.records
        if "smaller than the window's minimum size" in record.getMessage()
    ]
    assert len(reports) == 1

    # 换一块同样装不下的屏：那是新情况，要再报一次
    _stub_screen(monkeypatch, window, QRect(0, 0, 640, 480))
    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window._clamp_to_available_geometry(rect)

    reports = [
        record
        for record in caplog.records
        if "smaller than the window's minimum size" in record.getMessage()
    ]
    assert len(reports) == 2


def test_a_roomy_available_area_is_never_reported(window, monkeypatch, caplog):
    """可用区装得下时一个字都不该记——这条日志一旦变成常态就没人再看它。"""
    window.setMinimumSize(_FLOOR)
    _stub_screen(monkeypatch, window)

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window._clamp_to_available_geometry(QRect(-100, -80, 3000, 1700))

    assert not [
        record
        for record in caplog.records
        if "smaller than the window's minimum size" in record.getMessage()
    ]


# --------------------------------------------------------------------------
# 状态切换点与显示环境事件上的夹取（含「用户正在拖动」护栏）
# --------------------------------------------------------------------------

# 2026-07-31 实测的漂移签名：尺寸恒定、只有位置游走，落在可用区之外
_DRIFTED_2026_07_31 = QRect(138, 131, 1621, 933)
_AVAILABLE_2026_07_31 = QRect(0, 0, 1707, 1019)
# 2026-07-31 19:57 用户亲手把窗口拖出屏幕右边之后松手的那个位置（日志原值），
# 当时被夹成 (522, 74, 1185, 863)——横着拽回了 156px，正是本次要修的「闪回」。
_USER_PLACED_2026_07_31 = QRect(678, 74, 1185, 863)
# 拖动解除最大化之前那一刻的还原态几何（同一条日志）
_MAXIMIZED_NORMAL_2026_07_31 = QRect(685, 81, 1171, 848)
# 2026-07-31 20:49:55 的日志原值：右边越界 574px（关闭按钮才 46 宽），当时却被
# 「用户亲手放的」凭证豁免掉了——H14 的现场。
_OVERFLOWING_2026_07_31_2049 = QRect(1110, 133, 1171, 849)


def _stub_mouse_buttons(monkeypatch):
    """把全局按键状态换成用例可摆布的替身，返回它。

    模态循环里 Qt 的按键缓存不可信，凭证的第一条签发条件问的正是「进这一轮循环时
    用户手上有没有按着键」，所以用例必须能自己决定这个答案。
    """

    class _FakeGuiApp:
        pressed = Qt.MouseButton.NoButton

        @staticmethod
        def mouseButtons():
            return _FakeGuiApp.pressed

    monkeypatch.setattr(main_window_module, "QGuiApplication", _FakeGuiApp)
    return _FakeGuiApp


def _stub_restored_state(monkeypatch, win, *, held: bool = False):
    monkeypatch.setattr(win, "isMinimized", lambda: False)
    monkeypatch.setattr(win, "isMaximized", lambda: False)
    monkeypatch.setattr(win, "_user_is_holding_the_mouse", lambda: held)


def test_the_drag_guard_reads_the_global_mouse_button_state(window, monkeypatch):
    """护栏必须查全局按键状态：拖标题栏时 Qt 根本收不到 mouseMoveEvent。"""

    class _FakeGuiApp:
        pressed = Qt.MouseButton.NoButton

        @staticmethod
        def mouseButtons():
            return _FakeGuiApp.pressed

    monkeypatch.setattr(main_window_module, "QGuiApplication", _FakeGuiApp)

    assert window._user_is_holding_the_mouse() is False

    _FakeGuiApp.pressed = Qt.MouseButton.LeftButton
    assert window._user_is_holding_the_mouse() is True


def test_the_drag_guard_also_covers_the_native_move_loop(window, monkeypatch, deferred):
    """拖标题栏跑在 SC_MOVE 的原生模态循环里，那时 Qt 的按键缓存不可信。

    2026-07-31 19:57 的日志就是这么漏的：模态循环里 `mouseButtons()` 报 NoButton，
    护栏放行，用户一松手窗口就被横 move 156px 拽了回去。
    """
    calls = []

    class _FakeGuiApp:
        @staticmethod
        def mouseButtons():
            return Qt.MouseButton.NoButton

    monkeypatch.setattr(main_window_module, "QGuiApplication", _FakeGuiApp)
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMinimized", lambda: False)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))
    window._user_is_sizing_or_moving = True

    assert window._user_is_holding_the_mouse() is True

    window._arm_clamp_normal_geometry("window state change")

    assert calls == []
    assert [interval for interval, _cb in deferred] == [
        main_window_module._CLAMP_RETRY_DELAY_MS
    ]


def test_landing_on_the_restored_state_clamps_an_offscreen_geometry(
    window, monkeypatch, deferred
):
    """2026-07-31 的漂移全在最大化↔还原切换上，一次都不经过最小化。

    旧闸门只认 `_track_minimize_drift()` 的「无人认领的位移」，所以哨兵报了
    WARNING 却没有任何东西去纠正。这条用例守住新开的那个入口。
    """
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    window._arm_clamp_normal_geometry("window state change")

    assert [name for name, _value in calls] == ["resize", "move"]
    assert _AVAILABLE_2026_07_31.contains(_clamped_landing(window, calls))


def test_a_window_state_change_arms_the_clamp(real_window, monkeypatch):
    """changeEvent 的接线：没被漂移那条路接管时才夹，接管了就让它自己夹。

    两个分支合在一条用例里是刻意的——`changeEvent` 用零参 `super()`，借不到
    `_FrameProbe` 上，只能建真的 MainWindow，而每多建一个都会给后面依赖 QThread
    的用例增加起不来线程的风险（见 `_FrameProbe` 的 docstring）。
    """
    armed = []
    drifted = {"value": False}
    monkeypatch.setattr(real_window, "_track_minimize_drift", lambda: drifted["value"])
    monkeypatch.setattr(real_window, "_schedule_frame_resync", lambda *a, **k: None)
    monkeypatch.setattr(
        real_window, "_arm_clamp_normal_geometry", lambda reason: armed.append(reason)
    )

    real_window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert armed == ["window state change"]

    # 漂移那条路自己会夹，这里不能再夹一遍
    drifted["value"] = True
    real_window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert armed == ["window state change"]


def test_a_held_mouse_button_defers_the_clamp_until_it_is_released(
    window, monkeypatch, deferred
):
    """从最大化拖标题栏下拉会触发 unmaximize，窗口正跟着光标走。

    此刻夹取等于把窗口从用户手里抢走、把拖拽打断，所以必须等到松手。
    """
    calls = []
    held = {"value": True}
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_user_is_holding_the_mouse", lambda: held["value"])
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    window._arm_clamp_normal_geometry("window state change")

    # 还按着：一个像素都不许动，只排一次重试
    assert calls == []
    assert [interval for interval, _cb in deferred] == [
        main_window_module._CLAMP_RETRY_DELAY_MS
    ]

    _run_deferred(deferred)
    assert calls == []

    # 松手之后那笔越界仍然要被纠正，护栏只是推迟，不是豁免
    held["value"] = False
    _run_deferred(deferred)

    assert [name for name, _value in calls] == ["resize", "move"]
    # 重试链到此为止；队列里剩下的那条 0ms 是夹取自己排的回读自检（H13），不是重试
    assert [interval for interval, _cb in deferred] == [0]


def test_the_deferred_clamp_gives_up_instead_of_retrying_forever(
    window, monkeypatch, deferred
):
    """重试要有上限：一直挂着会在窗口关掉之后还空转，兜底另有三处。"""
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window, held=True)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    window._arm_clamp_normal_geometry("window state change")

    for _ in range(main_window_module._CLAMP_RETRY_LIMIT):
        assert len(deferred) == 1
        _run_deferred(deferred)

    assert deferred == []
    assert calls == []


# --------------------------------------------------------------------------
# 「这个越界位置是用户自己放的」豁免（H12）
# --------------------------------------------------------------------------


def _send_native_message(win, message, wparam=0):
    """给窗口投一条伪造的 Win32 消息，只走 `nativeEvent` 的分发。"""
    msg = wintypes.MSG()
    msg.hWnd = int(win.winId())
    msg.message = message
    msg.wParam = wparam

    class _MessagePointer:
        def __int__(self):
            return ctypes.addressof(msg)

    win.nativeEvent(b"windows_generic_MSG", _MessagePointer())


def _stub_user_placed(monkeypatch, win, geometry: QRect):
    """窗口停在 `geometry` 上，且这个位置是用户亲手放的。"""
    calls = []
    _stub_screen(monkeypatch, win, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, win)
    monkeypatch.setattr(win, "normalGeometry", lambda: QRect(geometry))
    monkeypatch.setattr(win, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(win, "move", lambda point: calls.append(("move", point)))
    win._user_placed_normal_geometry = QRect(_USER_PLACED_2026_07_31)
    return calls


def test_a_geometry_the_user_placed_by_hand_is_never_clamped(window, monkeypatch):
    """把窗口拖出屏幕一部分是合法操作，松手之后不许再把它拽回来。"""
    calls = _stub_user_placed(monkeypatch, window, _USER_PLACED_2026_07_31)

    # 前提：这个位置确实越界，也就是说不夹是豁免的结果，不是哨兵没报
    assert window._normal_geometry_offscreen() is not None
    assert window._clamp_normal_geometry("window state change") is False
    assert calls == []


def test_the_user_placement_is_matched_with_the_frame_sync_tolerance(
    window, monkeypatch
):
    """逐边容差比而不是相等：分数缩放下换算本就有 1px 舍入，严格相等会废掉豁免。"""
    nudge = main_window_module._FRAME_SYNC_TOLERANCE_PX
    geometry = _USER_PLACED_2026_07_31.translated(nudge, -nudge)
    calls = _stub_user_placed(monkeypatch, window, geometry)

    assert window._clamp_normal_geometry("window state change") is False
    assert calls == []


def test_a_geometry_beyond_the_tolerance_is_still_clamped(window, monkeypatch, deferred):
    """豁免只护着用户放的那一个位置；真故障漂移离它多远都照夹不误。"""
    nudge = main_window_module._FRAME_SYNC_TOLERANCE_PX + 1
    geometry = _USER_PLACED_2026_07_31.translated(nudge, 0)
    calls = _stub_user_placed(monkeypatch, window, geometry)

    assert window._clamp_normal_geometry("window state change") is True
    assert [name for name, _value in calls] == ["resize", "move"]


def test_revoking_the_placement_lets_the_clamp_run_again(window, monkeypatch, deferred):
    """安全阀：授权一作废，同一个越界几何立刻回到原来的纠正链路上。"""
    calls = _stub_user_placed(monkeypatch, window, _USER_PLACED_2026_07_31)
    assert window._clamp_normal_geometry("window state change") is False

    window._invalidate_user_placed_geometry()

    assert window._clamp_normal_geometry("display change") is True
    assert [name for name, _value in calls] == ["resize", "move"]
    # 旧断言写的是 `QRect(calls[1][1], calls[0][1])`，锁的是 clamped 与落点差一个
    # 边框环的错误行为（H13）：move 的实参是 frame 左上角，换算回客户区才是落点。
    assert _clamped_landing(window, calls) == QRect(522, 74, 1185, 863)


def test_unclaimed_minimize_drift_revokes_the_placement(window, monkeypatch):
    """最小化期间用户碰不到窗口，那笔位移必然是故障，旧授权不该继续护着它。"""
    before = QRect(120, 80, 1300, 950)
    _arm_minimize_drift(monkeypatch, window, before)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(112, 73, 1300, 950))
    monkeypatch.setattr(window, "_schedule_frame_resync", lambda *a, **k: None)
    monkeypatch.setattr(window, "_clamp_normal_geometry", lambda reason: False)
    window._user_placed_normal_geometry = QRect(before)

    assert window._track_minimize_drift() is True
    assert window._user_placed_normal_geometry is None


def test_the_native_move_loop_signs_and_revokes_the_user_placement(
    real_window, monkeypatch, deferred
):
    """`nativeEvent` 上的全部接线合在一条用例里：三条签发条件、以及各条作废路径。

    合并是刻意的——`nativeEvent` 用零参 `super()`，借不到 `_FrameProbe` 上，只能建
    真的 MainWindow，而每多建一个都会给后面依赖 QThread 的用例增加风险（见
    `_FrameProbe` 的 docstring）。

    旧版本只送一对 ENTER/EXIT 就断言签发成功，锁的正是 H14 那个太松的签发条件：
    `WM_EXITSIZEMOVE` 并不等于「用户松手」，系统驱动的模态循环（标题栏最大化/还原、
    贴边 snap、qframelesswindow 的 SC_MOVE）同样会发它。
    """
    calls = []
    mouse = _stub_mouse_buttons(monkeypatch)
    maximized = {"value": False}
    state = {"geometry": QRect(_MAXIMIZED_NORMAL_2026_07_31)}
    monkeypatch.setattr(real_window, "_schedule_frame_resync", lambda *a, **k: None)
    monkeypatch.setattr(real_window, "isMinimized", lambda: False)
    monkeypatch.setattr(real_window, "isMaximized", lambda: maximized["value"])
    monkeypatch.setattr(real_window, "normalGeometry", lambda: QRect(state["geometry"]))

    # 条件 1：这一轮模态循环里根本没有用户按键 ⇒ 系统驱动的循环，不签发
    mouse.pressed = Qt.MouseButton.NoButton
    _send_native_message(real_window, main_window_module._WM_ENTERSIZEMOVE)
    assert real_window._user_is_sizing_or_moving is True
    # 模态循环期间 Qt 的按键缓存不可信，护栏得靠这个标志
    assert real_window._user_is_holding_the_mouse() is True
    state["geometry"] = QRect(_USER_PLACED_2026_07_31)
    _send_native_message(real_window, main_window_module._WM_EXITSIZEMOVE)
    assert real_window._user_is_sizing_or_moving is False
    assert real_window._user_placed_normal_geometry is None

    # 条件 3：按着键，但整轮循环里几何一动没动 ⇒ 谈不上「用户把它放在这」
    mouse.pressed = Qt.MouseButton.LeftButton
    _send_native_message(real_window, main_window_module._WM_ENTERSIZEMOVE)
    _send_native_message(real_window, main_window_module._WM_EXITSIZEMOVE)
    assert real_window._user_placed_normal_geometry is None

    # 三条全满足：按着键、还原态、几何真的动过 ⇒ 这才是用户亲手放的
    state["geometry"] = QRect(_MAXIMIZED_NORMAL_2026_07_31)
    _send_native_message(real_window, main_window_module._WM_ENTERSIZEMOVE)
    state["geometry"] = QRect(_USER_PLACED_2026_07_31)
    _send_native_message(real_window, main_window_module._WM_EXITSIZEMOVE)
    assert real_window._user_placed_normal_geometry == _USER_PLACED_2026_07_31

    # 条件 2：最大化态下 normalGeometry 是系统保管的旧值，不代表用户的手：不签发，
    # 还要把上一张凭证清掉
    maximized["value"] = True
    _send_native_message(real_window, main_window_module._WM_ENTERSIZEMOVE)
    state["geometry"] = QRect(_MAXIMIZED_NORMAL_2026_07_31)
    _send_native_message(real_window, main_window_module._WM_EXITSIZEMOVE)
    assert real_window._user_placed_normal_geometry is None
    maximized["value"] = False
    state["geometry"] = QRect(_USER_PLACED_2026_07_31)

    # 显示环境一变授权立刻作废，三条入口一条都不能漏
    for message, wparam in (
        (main_window_module._WM_DISPLAYCHANGE, 0),
        (main_window_module._WM_DPICHANGED, 0),
        (
            main_window_module._WM_POWERBROADCAST,
            main_window_module._PBT_APMRESUMEAUTOMATIC,
        ),
    ):
        real_window._user_placed_normal_geometry = QRect(_USER_PLACED_2026_07_31)
        _send_native_message(real_window, message, wparam)
        assert real_window._user_placed_normal_geometry is None

    # 作废之后，同一个越界几何这次要被夹回来
    _stub_screen(monkeypatch, real_window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(
        real_window, "resize", lambda size: calls.append(("resize", size))
    )
    monkeypatch.setattr(real_window, "move", lambda point: calls.append(("move", point)))

    assert real_window._clamp_normal_geometry("display change") is True
    assert [name for name, _value in calls] == ["resize", "move"]

    # 新的作废点：任何一次窗口状态切换。凭证只护「这一次拖动之后、下一次状态变化
    # 之前」这一小段，否则一张误签的凭证就把纠正永久关掉了（H14）。
    calls.clear()
    monkeypatch.setattr(real_window, "_track_minimize_drift", lambda: False)
    real_window._user_placed_normal_geometry = QRect(_OVERFLOWING_2026_07_31_2049)
    state["geometry"] = QRect(_OVERFLOWING_2026_07_31_2049)
    mouse.pressed = Qt.MouseButton.NoButton

    real_window.changeEvent(QEvent(QEvent.Type.WindowStateChange))

    assert real_window._user_placed_normal_geometry is None
    # 20:49:55 那个右越界 574px 的几何（关闭按钮才 46 宽，用户不可能亲手放成这样）
    # 这次必须被夹回可用区，而不是再被「用户亲手放的」豁免掉
    assert [name for name, _value in calls] == ["resize", "move"]
    assert _AVAILABLE_2026_07_31.contains(_clamped_landing(real_window, calls))


def test_dragging_out_of_the_screen_after_unmaximizing_is_not_snapped_back(
    real_window, monkeypatch, deferred
):
    """复现 2026-07-31 19:57 那条时序：松手瞬间窗口被横着拽回 156px。

    最大化 → 拖标题栏下拉解除最大化 → 继续拖出屏幕右边 → 松手。护栏只覆盖「按键
    按着」那一刻，所以挂着的重试链一到点就把用户亲手放的位置夹掉了。
    """
    calls = []
    state = {
        "maximized": True,
        "geometry": QRect(_MAXIMIZED_NORMAL_2026_07_31),
    }
    # 这一轮是用户真的按着标题栏在拖：H14 收紧后的第一条签发条件问的就是这个
    mouse = _stub_mouse_buttons(monkeypatch)
    mouse.pressed = Qt.MouseButton.LeftButton
    _stub_screen(monkeypatch, real_window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(real_window, "_schedule_frame_resync", lambda *a, **k: None)
    monkeypatch.setattr(real_window, "isMinimized", lambda: False)
    monkeypatch.setattr(real_window, "isMaximized", lambda: state["maximized"])
    monkeypatch.setattr(real_window, "normalGeometry", lambda: QRect(state["geometry"]))
    monkeypatch.setattr(
        real_window, "resize", lambda size: calls.append(("resize", size))
    )
    monkeypatch.setattr(real_window, "move", lambda point: calls.append(("move", point)))

    # 19:57:54 按住标题栏往下拖，此刻还是最大化态
    _send_native_message(real_window, main_window_module._WM_ENTERSIZEMOVE)
    real_window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    assert calls == []

    # 解除最大化，窗口跟着光标走到屏幕右边之外
    state["maximized"] = False
    state["geometry"] = QRect(_USER_PLACED_2026_07_31)
    real_window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    # 还在模态循环里：一个像素都不许动，只挂一次重试
    assert calls == []
    assert len(deferred) == 1

    # 19:57:55 松手：按过键、还原态、几何确实动过，三条都满足，这个位置是用户亲手放的
    mouse.pressed = Qt.MouseButton.NoButton
    _send_native_message(real_window, main_window_module._WM_EXITSIZEMOVE)
    assert real_window._user_placed_normal_geometry == _USER_PLACED_2026_07_31

    # 挂着的重试链到点——修补之前正是这一下把窗口横着拽回了 156px
    _run_deferred(deferred)

    assert calls == []
    assert deferred == []


# --------------------------------------------------------------------------
# 最大化态拿还原态几何去比可用区：先换算到同一套坐标系（H13 同源）
# --------------------------------------------------------------------------

# 右边越界 20px（>_NORMAL_GEOMETRY_OFFSCREEN_PX）；按还原态基准边距换算后只剩
# 13px，落回阈值以内——差的正好是那个边框环
_MAXIMIZED_NORMAL_OVERHANG = QRect(127, 0, 1600, 900)


def test_a_maximized_window_compares_after_converting_with_the_restored_baseline(
    window, monkeypatch
):
    """最大化态读到的还原态几何和可用区差一个边框环，比之前要先换算。"""
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    monkeypatch.setattr(
        window, "normalGeometry", lambda: QRect(_MAXIMIZED_NORMAL_OVERHANG)
    )
    window._frame_margin_baseline[False] = _HEALTHY_NORMAL_MARGINS

    assert window._normal_geometry_offscreen() is None


def test_a_maximized_window_without_a_restored_baseline_keeps_the_old_comparison(
    window, monkeypatch
):
    """拿不到基准就维持现状：宁可报一个近似值，也不要凭空猜一个边框环。"""
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    monkeypatch.setattr(
        window, "normalGeometry", lambda: QRect(_MAXIMIZED_NORMAL_OVERHANG)
    )
    window._frame_margin_baseline.clear()

    result = window._normal_geometry_offscreen()

    assert result is not None
    geometry, _available, overflow = result
    assert geometry == _MAXIMIZED_NORMAL_OVERHANG
    assert overflow[2] == 20


def test_the_deferred_warning_says_whether_the_geometry_is_approximate(
    window, monkeypatch, caplog
):
    """没换算过的那条 deferring WARNING 必须自报「近似」，否则会被当成实测值核对。"""
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    window._frame_margin_baseline.clear()

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        assert window._clamp_normal_geometry("window state change") is False
    assert "approximate=True" in caplog.records[-1].getMessage()

    caplog.clear()
    window._frame_margin_baseline[False] = _HEALTHY_NORMAL_MARGINS
    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        assert window._clamp_normal_geometry("window state change") is False
    assert "approximate=False" in caplog.records[-1].getMessage()


def test_the_guard_defers_while_maximized_without_scheduling_retries(
    window, monkeypatch, deferred
):
    """最大化时 resize/move 是空操作，等下去也不会变——延后处理是现有行为。"""
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMinimized", lambda: False)
    monkeypatch.setattr(window, "isMaximized", lambda: True)
    monkeypatch.setattr(window, "_user_is_holding_the_mouse", lambda: True)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    window._arm_clamp_normal_geometry("window state change")

    assert calls == []
    assert deferred == []


def test_the_guard_does_nothing_while_minimized(window, monkeypatch, deferred):
    calls = []
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    monkeypatch.setattr(window, "isMinimized", lambda: True)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "_user_is_holding_the_mouse", lambda: False)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    window._arm_clamp_normal_geometry("window state change")

    assert calls == []
    assert deferred == []


def test_a_display_change_clamps_the_normal_geometry(window, monkeypatch, deferred):
    """显示环境事件之后必须真的夹一次，不能只记一条 WARNING。

    `WM_DISPLAYCHANGE` / `WM_DPICHANGED` / power resume 三类触发器绝无可能是用户
    在拖窗口，所以这条路径上放宽纠正是安全的。
    """
    calls = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(window, "_jitter_window_size", lambda reason: True)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)

    window._schedule_frame_resync("display change", force_jitter=True)
    window._resync_native_frame()

    assert [name for name, _value in calls] == ["resize", "move"]
    # 旧断言直接拿 move 的实参当落点，锁的是 clamped 与落点差一个边框环的错误行为
    # （H13）：move 设的是 frame 左上角，要加回边距才是客户区落点。
    assert _AVAILABLE_2026_07_31.contains(_clamped_landing(window, calls))


def test_the_clamp_stays_out_of_the_jitter_chain(window, monkeypatch, deferred):
    """夹取必须独立于 ±1px 抖动链路。

    抖动修的是 Qt 的边框账本，对几何越界无效——把两者并在一起只会白抖一次并污染
    基线（见基准报告 §二.2）。这里没有任何边框失步，夹取仍然要发生。
    """
    calls = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    _stub_screen(monkeypatch, window, _AVAILABLE_2026_07_31)
    _stub_restored_state(monkeypatch, window)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(_DRIFTED_2026_07_31))
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)

    window._schedule_frame_resync("dpi change")
    window._resync_native_frame()

    assert [name for name, _value in calls] == ["resize", "move"]
    # 没有失步就不该排确认窗口，更不该抖；队列里只剩夹取自排的那次 0ms 回读自检
    assert [interval for interval, _cb in deferred] == [0]


# --------------------------------------------------------------------------
# 窗口几何的持久化
# --------------------------------------------------------------------------


class _FakeSettings:
    """替掉真的 QSettings：用例绝不能去碰用户正在运行的那份注册表配置。"""

    store: dict = {}

    def __init__(self, *_args):
        pass

    def value(self, key, defaultValue=None):
        return type(self).store.get(key, defaultValue)

    def setValue(self, key, value):
        type(self).store[key] = value


@pytest.fixture
def fake_settings(monkeypatch):
    class _Settings(_FakeSettings):
        store: dict = {}

    monkeypatch.setattr(main_window_module, "QSettings", _Settings)
    return _Settings


def test_restore_window_state_clamps_the_persisted_geometry(
    window, monkeypatch, fake_settings
):
    calls = []
    _stub_screen(monkeypatch, window)
    fake_settings.store.update({"pos": QPoint(115, 0), "size": QSize(2560, 1512)})
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    window._restore_window_state()

    # 顺序不能变：无边框窗口先 move 后 resize 会把位置算错
    assert [name for name, _value in calls] == ["resize", "move"]
    assert calls[0][1] == QSize(2560, 1512)
    assert calls[1][1] == QPoint(0, 0)


def test_restore_window_state_keeps_a_healthy_geometry_exact(
    window, monkeypatch, fake_settings
):
    calls = []
    _stub_screen(monkeypatch, window)
    fake_settings.store.update({"pos": QPoint(200, 150), "size": QSize(1300, 950)})
    monkeypatch.setattr(window, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(window, "move", lambda point: calls.append(("move", point)))

    window._restore_window_state()

    assert calls == [("resize", QSize(1300, 950)), ("move", QPoint(200, 150))]


def test_the_restore_path_records_what_it_asked_for(window, monkeypatch, fake_settings):
    """H15 的回读要有比对对象：恢复时先把「要求落到哪」记下来。"""
    _stub_screen(monkeypatch, window)
    fake_settings.store.update({"pos": QPoint(200, 150), "size": QSize(1300, 950)})
    monkeypatch.setattr(window, "resize", lambda size: None)
    monkeypatch.setattr(window, "move", lambda point: None)

    window._restore_window_state()

    assert window._restored_geometry_request == QRect(200, 150, 1300, 950)


def test_a_restored_geometry_that_landed_exactly_logs_nothing(
    window, monkeypatch, caplog
):
    """两端本来就一致（H15 作废那种结局）时一个字都不该记。"""
    requested = QRect(200, 150, 1300, 950)
    window._restored_geometry_request = QRect(requested)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(requested))

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window._verify_restored_geometry()

    assert caplog.records == []
    # 一次性消费：下一轮没有请求可比，不该再自说自话
    assert window._restored_geometry_request is None


def test_a_restored_geometry_that_missed_is_reported_without_being_corrected(
    window, monkeypatch, caplog
):
    """H15 待证实：只把 requested/actual/delta/margins 摆出来，绝不在这里纠正。

    这条路径与夹取那次不同——`_restore_window_state()` 跑在 show 之前，`move()` 到底
    被当成 frame 还是 client 坐标解释是不确定的。原本没错配却盲目补一个环，等于新造
    一个每次启动偏 7px 的 bug。
    """
    calls = []
    requested = QRect(200, 150, 1300, 950)
    window._restored_geometry_request = QRect(requested)
    monkeypatch.setattr(window, "_qt_frame_margins", lambda: _HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(
        window,
        "normalGeometry",
        lambda: requested.translated(_HEALTHY_NORMAL_MARGINS[0], 0),
    )
    monkeypatch.setattr(window, "resize", lambda size: calls.append(size))
    monkeypatch.setattr(window, "move", lambda point: calls.append(point))

    with caplog.at_level(logging.WARNING, logger="gui.main_window"):
        window._verify_restored_geometry()

    reports = [
        record
        for record in caplog.records
        if "The persisted geometry did not land where it was asked to"
        in record.getMessage()
    ]
    assert len(reports) == 1
    # 尚未证实是缺陷，所以是 WARNING，不是 H13 那条 ERROR
    assert reports[0].levelno == logging.WARNING
    assert "delta=(-7, 0, 0, 0)" in reports[0].getMessage()
    # 只记日志：一个像素都没动
    assert calls == []


def test_save_window_state_never_persists_an_offscreen_geometry(
    window, monkeypatch, fake_settings
):
    """当前这次故障正是靠这条持久化跨重启复发的。"""
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(147, -19, 2560, 1512))

    window._save_window_state()

    saved = QRect(fake_settings.store["pos"], fake_settings.store["size"])
    assert _AVAILABLE.contains(saved)
    assert fake_settings.store["maximized"] is False


def test_save_window_state_keeps_a_healthy_geometry_exact(
    window, monkeypatch, fake_settings
):
    _stub_screen(monkeypatch, window)
    monkeypatch.setattr(window, "isMaximized", lambda: False)
    monkeypatch.setattr(window, "normalGeometry", lambda: QRect(200, 150, 1300, 950))

    window._save_window_state()

    assert fake_settings.store["pos"] == QPoint(200, 150)
    assert fake_settings.store["size"] == QSize(1300, 950)


# --------------------------------------------------------------------------
# 探测 → 确认 → 纠正
# --------------------------------------------------------------------------


def test_transient_desync_settles_without_jittering(window, monkeypatch, deferred):
    jitters = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(
        window, "_jitter_window_size", lambda reason: jitters.append(reason) or True
    )
    monkeypatch.setattr(window, "_frame_desync", lambda: (None, ((0, 0, 0, 0), _HEALTHY_NORMAL_MARGINS, (7, 0, 7, 7))))

    window._resync_native_frame()
    assert window._pending_desync is not None
    assert len(deferred) == 1

    # 确认窗口到点时差异已经自己消失
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    transients_before = window._frame_transient_count
    _run_deferred(deferred)

    assert window._frame_transient_count == transients_before + 1
    assert jitters == []
    assert window._pending_desync is None


def test_confirmed_desync_jitters_and_restores_the_size(window, monkeypatch, deferred):
    refreshes = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(
        main_window_module,
        "_refresh_windows_frame",
        lambda window_id: refreshes.append(window_id) or True,
    )
    monkeypatch.setattr(
        window,
        "_frame_desync",
        lambda: (None, ((0, 0, 0, 0), _HEALTHY_NORMAL_MARGINS, (7, 0, 7, 7))),
    )

    window.resize(900, 700)
    original = window.size()

    window._pending_desync = None
    window._confirm_frame_desync()
    assert refreshes == [int(window.winId())]
    assert len(deferred) == 1

    _run_deferred(deferred)  # _verify_frame_resync -> 抖动
    assert window.size() == QSize(original.width(), original.height() + 1)

    # 抖动排了两条：先还尺寸（0ms），再复核（VERIFY_MS）
    assert [interval for interval, _cb in deferred] == [
        0,
        main_window_module._FRAME_RESYNC_VERIFY_MS,
    ]
    _run_deferred(deferred)
    assert window.size() == original
    assert window._frame_jitter_active is False


def test_jitter_refuses_to_start_while_one_is_in_flight(window, monkeypatch, deferred):
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    window.resize(900, 700)
    original = window.size()

    assert window._jitter_window_size("test") is True
    assert window._jitter_window_size("test") is False
    assert window.size() == QSize(original.width(), original.height() + 1)

    _run_deferred(deferred)
    assert window.size() == original


def test_maximized_jitter_goes_through_win32_and_restores_the_rect(
    window, monkeypatch, deferred
):
    rect = (0, 0, 1707, 1026)
    applied = []
    _stub_geometry(
        monkeypatch, window, margins=_HEALTHY_MAXIMIZED_MARGINS, maximized=True
    )
    monkeypatch.setattr(main_window_module, "_native_window_rect", lambda _wid: rect)
    monkeypatch.setattr(
        main_window_module,
        "_set_native_window_rect",
        lambda _wid, x, y, w, h: applied.append((x, y, w, h)) or True,
    )

    assert window._jitter_window_size("test") is True
    assert applied == [(0, 0, 1707, 1027)]

    _run_deferred(deferred)
    assert applied == [(0, 0, 1707, 1027), rect]


def test_jitter_restore_is_skipped_when_the_window_disappeared(
    window, monkeypatch, deferred
):
    restores = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    window.resize(900, 700)

    assert window._jitter_window_size("test") is True
    monkeypatch.setattr(window, "isVisible", lambda: False)
    monkeypatch.setattr(window, "resize", lambda *args: restores.append(args))

    _run_deferred(deferred)
    assert restores == []
    assert window._frame_jitter_active is False


# --------------------------------------------------------------------------
# 唤醒后的无条件纠正
# --------------------------------------------------------------------------


def test_power_resume_jitters_without_any_desync(window, monkeypatch, deferred):
    jitters = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(
        window, "_jitter_window_size", lambda reason: jitters.append(reason) or True
    )

    window._schedule_frame_resync("power resume", force_jitter=True)
    window._resync_native_frame()

    assert jitters == ["power resume"]
    assert window._frame_force_jitter is False
    assert deferred == []


def test_ordinary_state_change_does_not_jitter(window, monkeypatch, deferred):
    jitters = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(
        window, "_jitter_window_size", lambda reason: jitters.append(reason) or True
    )

    window._schedule_frame_resync("window state change")
    window._resync_native_frame()

    assert jitters == []


def test_a_pending_forced_jitter_survives_later_plain_events(window, monkeypatch):
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)

    window._schedule_frame_resync("power resume", force_jitter=True)
    window._schedule_frame_resync("window state change")

    assert window._frame_force_jitter is True


def test_a_forced_jitter_survives_a_resync_that_lands_while_minimized(
    window, monkeypatch, deferred
):
    """睡眠时程序常常是最小化的，唤醒那条消息会落在窗口不可见的时候。

    这一轮什么都做不了，但强制标志必须留着，等窗口回到前台再兑现——丢掉它就
    等于唤醒后的预防性纠正从未发生，而漂移恰恰是从还原的那一下开始累加的。
    """
    jitters = []
    _stub_geometry(monkeypatch, window, margins=_HEALTHY_NORMAL_MARGINS)
    monkeypatch.setattr(window, "_repaint_everything", lambda: None)
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: None)
    monkeypatch.setattr(window, "_frame_desync", lambda: None)
    monkeypatch.setattr(
        window, "_jitter_window_size", lambda reason: jitters.append(reason) or True
    )

    monkeypatch.setattr(window, "isMinimized", lambda: True)
    window._schedule_frame_resync("power resume", force_jitter=True)
    window._resync_native_frame()

    assert jitters == []
    assert window._frame_force_jitter is True

    monkeypatch.setattr(window, "isMinimized", lambda: False)
    window._resync_native_frame()

    assert jitters == ["power resume"]
    assert window._frame_force_jitter is False


def test_power_broadcast_message_arms_the_forced_jitter(real_window, monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        real_window,
        "_schedule_frame_resync",
        lambda reason, force_jitter=False: scheduled.append((reason, force_jitter)),
    )

    msg = wintypes.MSG()
    msg.hWnd = int(real_window.winId())
    msg.message = main_window_module._WM_POWERBROADCAST
    msg.wParam = main_window_module._PBT_APMRESUMEAUTOMATIC

    class _MessagePointer:
        def __int__(self):
            return ctypes.addressof(msg)

    real_window.nativeEvent(b"windows_generic_MSG", _MessagePointer())

    assert scheduled == [("power resume", True)]


def test_dpi_change_drops_the_baseline_without_forcing_a_jitter(real_window, monkeypatch):
    scheduled = []
    real_window._frame_margin_baseline[False] = _HEALTHY_NORMAL_MARGINS
    real_window._frame_baseline_key = ("TEST", 144, 150)
    monkeypatch.setattr(
        real_window,
        "_schedule_frame_resync",
        lambda reason, force_jitter=False: scheduled.append((reason, force_jitter)),
    )

    msg = wintypes.MSG()
    msg.hWnd = int(real_window.winId())
    msg.message = main_window_module._WM_DPICHANGED

    class _MessagePointer:
        def __int__(self):
            return ctypes.addressof(msg)

    real_window.nativeEvent(b"windows_generic_MSG", _MessagePointer())

    assert real_window._frame_margin_baseline == {}
    assert real_window._frame_baseline_key is None
    assert scheduled == [("dpi change", False)]


# --------------------------------------------------------------------------
# Mica 云母背板（2026-07-31 起为对照实验关闭，见 _MICA_EFFECT_ENABLED）
# --------------------------------------------------------------------------


class _MicaProbe(QWidget):
    """只承载 Mica 开关状态的替身，方法借自 MainWindow。

    理由同 `_FrameProbe`：这几个方法只碰 `isMicaEffectEnabled()` 与两个模块级
    函数，不值得为它们各建一个 MainWindow。
    """

    _mica_effect_active = MainWindow._mica_effect_active
    _sync_mica_backdrop = MainWindow._sync_mica_backdrop
    _apply_mica_effect_setting = MainWindow._apply_mica_effect_setting

    def __init__(self, enabled: bool):
        super().__init__()
        self._enabled = enabled
        self.requested: list[bool] = []

    def isMicaEffectEnabled(self) -> bool:
        return self._enabled

    def setMicaEffectEnabled(self, enabled: bool) -> None:
        self.requested.append(enabled)
        self._enabled = enabled


@pytest.fixture
def backdrop_calls(monkeypatch):
    """截下两条主题同步出口，用例只看谁被调用了。"""
    calls = {"backdrop": [], "frame": []}
    monkeypatch.setattr(
        main_window_module,
        "sync_mica_backdrop_theme",
        lambda widget: calls["backdrop"].append(widget),
    )
    monkeypatch.setattr(
        main_window_module,
        "sync_native_frame_theme",
        lambda widget: calls["frame"].append(widget),
    )
    return calls


def test_the_window_asks_for_the_configured_mica_state_at_startup(qtbot):
    """`_MICA_EFFECT_ENABLED` 是唯一的开关，启动时原样传给 qfluentwidgets。"""
    probe = _MicaProbe(enabled=True)
    qtbot.addWidget(probe)

    probe._apply_mica_effect_setting()

    assert probe.requested == [main_window_module._MICA_EFFECT_ENABLED]


def test_a_theme_change_leaves_the_backdrop_alone_while_mica_is_off(
    qtbot, backdrop_calls
):
    """Mica 关着时不许再写 Mica 背板，但非客户区仍要跟着主题走。"""
    probe = _MicaProbe(enabled=False)
    qtbot.addWidget(probe)

    probe._sync_mica_backdrop()

    assert backdrop_calls["backdrop"] == []
    assert backdrop_calls["frame"] == [probe]


def test_the_backdrop_sync_returns_when_mica_is_switched_back_on(
    qtbot, backdrop_calls
):
    """守住「改回去」那条路：Mica 一旦开着，背板同步必须照旧执行。"""
    probe = _MicaProbe(enabled=True)
    qtbot.addWidget(probe)

    probe._sync_mica_backdrop()

    assert backdrop_calls["backdrop"] == [probe]
    # 边框那半由 sync_mica_backdrop_theme 自己负责，这里它是桩，所以不该被直接调
    assert backdrop_calls["frame"] == []


def test_mica_stays_off_across_a_theme_change_on_a_real_window(
    real_window, backdrop_calls
):
    """整条主题切换链路：两个信号都到得了，且一次都没碰背板。

    qfluentwidgets 在 `showEvent` 与 `_onThemeChangedFinished` 里都会重设 Mica，
    两处都先判 `isMicaEffectEnabled()`——这条用例就是守着「关掉之后没有任何路径
    把它打开」这个前提，换 qfluentwidgets 版本时它会先响。
    """
    assert real_window.isMicaEffectEnabled() is main_window_module._MICA_EFFECT_ENABLED

    qconfig.themeChanged.emit(qconfig.theme)
    qconfig.themeChangedFinished.emit()

    assert real_window.isMicaEffectEnabled() is main_window_module._MICA_EFFECT_ENABLED
    # qconfig 的信号是全局的，本模块早先建的 MainWindow 还挂在上面，所以只数自己。
    assert [w for w in backdrop_calls["backdrop"] if w is real_window] == []
    assert [w for w in backdrop_calls["frame"] if w is real_window] == [
        real_window,
        real_window,
    ]


# --------------------------------------------------------------------------
# 磁盘日志
# --------------------------------------------------------------------------


def _debug_file_handlers(root):
    return [h for h in root.handlers if getattr(h, "_subforge_debug_file", False)]


@pytest.fixture
def pristine_root_logger():
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    # configure_logging 会单独调高这几个 logger 的级别，用例之间必须还原，
    # 否则后面的用例会平白多出一路 DEBUG 记录。
    saved_prefix_levels = {
        name: logging.getLogger(name).level
        for name in logging_setup.DEBUG_LOG_PREFIXES
    }
    root.handlers = []
    try:
        yield root
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        root.handlers = saved_handlers
        root.setLevel(saved_level)
        for name, level in saved_prefix_levels.items():
            logging.getLogger(name).setLevel(level)


def test_configure_logging_writes_a_debug_file(monkeypatch, tmp_path, pristine_root_logger):
    root = pristine_root_logger
    monkeypatch.setattr(logging_setup, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(logging_setup, "LOG_PATH", tmp_path / "logs" / "subforge.log")

    console = logging_setup.configure_logging()

    assert console.level == logging.INFO
    # 根级别保持 INFO：全进程放开 DEBUG 会让每个依赖库的调试调用都真的产生记录
    assert root.level == logging.INFO
    assert logging.getLogger("gui").level == logging.DEBUG
    assert len(_debug_file_handlers(root)) == 1

    logging.getLogger("gui.main_window").debug("margins=%s", _HEALTHY_NORMAL_MARGINS)
    _debug_file_handlers(root)[0].flush()

    written = (tmp_path / "logs" / "subforge.log").read_text(encoding="utf-8")
    assert "margins=(-7, 0, -7, -7)" in written
    assert "DEBUG" in written


def test_third_party_debug_is_kept_out_of_the_log_file(
    monkeypatch, tmp_path, pristine_root_logger
):
    """根级别放到 DEBUG 是为了自家诊断，不是为了给依赖库开闸。

    翻译期间 urllib3 会为每个请求写好几行 DEBUG，放它们进来既拖慢主循环，又会
    让滚动窗口在真正需要查窗口失步时早就把现场冲掉了。
    """
    root = pristine_root_logger
    monkeypatch.setattr(logging_setup, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(logging_setup, "LOG_PATH", tmp_path / "logs" / "subforge.log")

    logging_setup.configure_logging()

    logging.getLogger("urllib3.connectionpool").debug("starting new HTTPS connection")
    logging.getLogger("urllib3.connectionpool").warning("connection pool is full")
    logging.getLogger("gui.main_window").debug("frame state after power resume")
    _debug_file_handlers(root)[0].flush()

    written = (tmp_path / "logs" / "subforge.log").read_text(encoding="utf-8")
    assert "starting new HTTPS connection" not in written
    assert "connection pool is full" in written
    assert "frame state after power resume" in written


def test_configure_logging_is_idempotent(monkeypatch, tmp_path, pristine_root_logger):
    root = pristine_root_logger
    monkeypatch.setattr(logging_setup, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(logging_setup, "LOG_PATH", tmp_path / "logs" / "subforge.log")

    logging_setup.configure_logging()
    console = logging_setup.configure_logging()

    console_handlers = [
        handler
        for handler in root.handlers
        if getattr(handler, "stream", None) is sys.stdout
    ]

    assert len(_debug_file_handlers(root)) == 1
    assert console_handlers == [console]
    assert console.level == logging.INFO


def test_configure_logging_degrades_to_console_when_the_file_is_unusable(
    monkeypatch, tmp_path, pristine_root_logger
):
    root = pristine_root_logger
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(logging_setup, "LOG_DIR", blocker / "logs")
    monkeypatch.setattr(logging_setup, "LOG_PATH", blocker / "logs" / "subforge.log")

    console = logging_setup.configure_logging()

    assert console.level == logging.INFO
    assert _debug_file_handlers(root) == []


def test_gui_handler_only_receives_info_and_above(monkeypatch, tmp_path, pristine_root_logger):
    records: list[str] = []
    monkeypatch.setattr(logging_setup, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(logging_setup, "LOG_PATH", tmp_path / "logs" / "subforge.log")
    logging_setup.configure_logging()
    handler = logging_setup.attach_gui_handler(records.append)
    try:
        logging.getLogger("subforge.test").debug("noise")
        logging.getLogger("subforge.test").info("signal")
    finally:
        logging_setup.detach_handler(handler)

    assert records == ["[subforge.test:test_gui_handler_only_receives_info_and_above] signal"]
