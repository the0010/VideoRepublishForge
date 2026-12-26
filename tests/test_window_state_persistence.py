"""窗口几何的注册表持久化。

从 `tests/test_frameless_frame_sync.py`（81 条，已归档到 `tests/archive/`）里抽出来
的通用断言：那个模块测的无边框边框哨兵已随迁移计划阶段 2 一并删除，但
`_save_window_state()` / `_restore_window_state()` 是**保留**下来的（只去掉了夹在
中间的「夹进可用区」），跨版本读旧注册表又是验收项 §七·6，所以这条路径得继续钉住。

用 `_WindowStateProbe` 而不是真的 `MainWindow`：这两个方法只碰 QSettings 和几个
QWidget 自带的几何访问器，而建一个 MainWindow 要连带起八个页面与后台服务。
注册表键由 conftest 的 `isolated_persistent_storage` 改指 `SubForgeTest/MainWindowTest`
并清空，用例碰不到用户正在用的那份配置。
"""

from __future__ import annotations

import pytest
from PyQt5.QtCore import QPoint, QRect, QSize
from PyQt5.QtWidgets import QWidget

from gui.main_window import MainWindow


class _WindowStateProbe(QWidget):
    """只借这三个方法的替身，其余状态一概不需要。"""

    def __init__(self):
        super().__init__()
        import gui.main_window as main_window_module
        self._window_settings_identity = (main_window_module._QSETTINGS_ORG, main_window_module._QSETTINGS_APP)

    _save_window_state = MainWindow._save_window_state
    _restore_window_state = MainWindow._restore_window_state
    _frame_offset = MainWindow._frame_offset


#: 本机 150% 缩放下实测的标准标题栏边框厚度 `frameMargins()[left, top]`。
#: 用固定值而不是真去读一个已 show 的窗口：CI/无头/不同 DPI 上真实值各不相同，
#: 而这里要钉的是「存读两端换算对不对」，与具体厚度无关。
_FRAME_OFFSET = QPoint(1, 30)


@pytest.fixture
def probe(qtbot):
    widget = _WindowStateProbe()
    qtbot.addWidget(widget)
    return widget


def _record_geometry_calls(monkeypatch, widget):
    """截下 resize/move/showMaximized，顺序与入参都要能断言。"""
    calls: list = []
    monkeypatch.setattr(widget, "resize", lambda size: calls.append(("resize", size)))
    monkeypatch.setattr(widget, "move", lambda point: calls.append(("move", point)))
    monkeypatch.setattr(
        widget, "showMaximized", lambda: calls.append(("showMaximized", None))
    )
    return calls


def test_the_geometry_round_trips_through_the_registry(probe, monkeypatch, qtbot):
    """存下的还原态几何要能被下一次启动原样读回来。"""
    monkeypatch.setattr(probe, "normalGeometry", lambda: QRect(200, 150, 1300, 950))
    probe._save_window_state()

    reopened = _WindowStateProbe()
    qtbot.addWidget(reopened)
    calls = _record_geometry_calls(monkeypatch, reopened)
    reopened._restore_window_state()

    assert calls == [("resize", QSize(1300, 950)), ("move", QPoint(200, 150))]


def test_the_restore_path_sizes_before_it_moves(probe, monkeypatch, qtbot):
    """顺序不能倒过来：先 move 后 resize 会以左上角为锚把窗口撑出目标位置。"""
    monkeypatch.setattr(probe, "normalGeometry", lambda: QRect(300, 200, 900, 700))
    probe._save_window_state()

    reopened = _WindowStateProbe()
    qtbot.addWidget(reopened)
    calls = _record_geometry_calls(monkeypatch, reopened)
    reopened._restore_window_state()

    assert [name for name, _value in calls] == ["resize", "move"]


def test_a_maximized_window_reopens_maximized(probe, monkeypatch, qtbot):
    """PyQt5 的 QSettings 把 bool 从注册表读回来是字符串 `'true'`（PySide6 返回真 bool）。

    所以 `_restore_window_state()` 里那段白名单判断不能退化成 `bool(value)`——
    退化了的话 `'false'` 也为真，每次启动都最大化。这条用例就是钉这个的。
    """
    monkeypatch.setattr(probe, "normalGeometry", lambda: QRect(0, 0, 800, 620))
    monkeypatch.setattr(probe, "isMaximized", lambda: True)
    probe._save_window_state()

    reopened = _WindowStateProbe()
    qtbot.addWidget(reopened)
    calls = _record_geometry_calls(monkeypatch, reopened)
    reopened._restore_window_state()

    assert ("showMaximized", None) in calls


def test_a_normal_window_does_not_reopen_maximized(probe, monkeypatch, qtbot):
    """白名单的另一半：存的是 False，读回来是字符串 `'false'`，不该被当成真。"""
    monkeypatch.setattr(probe, "normalGeometry", lambda: QRect(0, 0, 800, 620))
    monkeypatch.setattr(probe, "isMaximized", lambda: False)
    probe._save_window_state()

    reopened = _WindowStateProbe()
    qtbot.addWidget(reopened)
    calls = _record_geometry_calls(monkeypatch, reopened)
    reopened._restore_window_state()

    assert [name for name, _value in calls] == ["resize", "move"]


def _probe_with_frame(qtbot, monkeypatch, frame_top_left):
    """造一个「有标准标题栏」的替身：客户区在 frame 左上角加一圈边框之后。

    上面那些用例的替身从没 `show()` 过，没有原生句柄，`_frame_offset()` 恒为
    (0, 0)——两套坐标重合，所以它们**看不见**存客户区/读 frame 的不对称。这里
    把边框厚度直接钉死，让不对称暴露出来。
    """
    widget = _WindowStateProbe()
    qtbot.addWidget(widget)
    monkeypatch.setattr(widget, "_frame_offset", lambda: _FRAME_OFFSET)
    monkeypatch.setattr(
        widget,
        "normalGeometry",
        lambda: QRect(frame_top_left + _FRAME_OFFSET, QSize(1024, 768)),
    )
    return widget


def test_a_framed_window_does_not_drift_down_every_restart(probe, monkeypatch, qtbot):
    """存 `normalGeometry()`（客户区）、读 `move()`（frame）会每轮多吃一条标题栏。

    这是阶段 2 换标准标题栏带出来的回归：无边框时代 frame 与客户区恒等，看不
    出来；标准标题栏下窗口每次启动往下爬一整条标题栏的高度，爬十几次就掉出
    屏幕下沿。存的必须是 frame 坐标。
    """
    monkeypatch.setattr(probe, "_frame_offset", lambda: _FRAME_OFFSET)
    monkeypatch.setattr(
        probe, "normalGeometry", lambda: QRect(QPoint(201, 230), QSize(1024, 768))
    )
    probe._save_window_state()

    reopened = _WindowStateProbe()
    qtbot.addWidget(reopened)
    calls = _record_geometry_calls(monkeypatch, reopened)
    reopened._restore_window_state()

    # move() 拿到的必须是 frame 左上角 (200, 150)，不是客户区的 (201, 230)。
    assert calls == [("resize", QSize(1024, 768)), ("move", QPoint(200, 200))]


def test_repeated_save_restore_cycles_stay_put(monkeypatch, qtbot):
    """连跑三轮存读，位置必须原地不动——单轮偏移看着小，累积起来才是故障。"""
    origin = QPoint(200, 200)
    positions = []
    for _cycle in range(3):
        saver = _probe_with_frame(qtbot, monkeypatch, origin)
        saver._save_window_state()

        reopened = _WindowStateProbe()
        qtbot.addWidget(reopened)
        calls = _record_geometry_calls(monkeypatch, reopened)
        reopened._restore_window_state()

        moved = next(value for name, value in calls if name == "move")
        positions.append(moved)
        # 下一轮以这次真正落到的 frame 位置为起点，模拟「关掉再开」。
        origin = moved

    assert positions == [QPoint(200, 200)] * 3


@pytest.mark.parametrize(
    ("pos", "size"),
    [
        ("not-a-point", QSize(800, 620)),
        (QPoint(100, 100), "not-a-size"),
        (QPoint(100, 100), QSize(-1, 620)),
    ],
)
def test_bad_persisted_geometry_falls_back_to_widget_defaults(
    probe, monkeypatch, pos, size
):
    """损坏或不可用的注册表值不能传给 QWidget.resize/move。"""
    from PyQt5.QtCore import QSettings

    settings = QSettings("SubForgeTest", "MainWindowTest")
    settings.setValue("pos", pos)
    settings.setValue("size", size)
    calls = _record_geometry_calls(monkeypatch, probe)

    probe._restore_window_state()

    assert calls == []
