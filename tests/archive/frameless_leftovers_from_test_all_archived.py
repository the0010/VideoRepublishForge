"""从 `tests/test_all.py` 摘出来的 6 条无边框遗留用例（归档，不参与收集）。

它们和 `frameless_frame_sync_archived.py` 是同一类：目标代码在迁移计划阶段 2
随自研无边框层一起删掉了——`_refresh_windows_frame` / `_schedule_frame_resync` /
`_resync_native_frame` / `_repaint_everything` 现在都不存在，`_restore_window_state`
里那道「夹进可用区」也是有意去掉的（标准标题栏由系统管边框，不会漂出屏幕）。

摘出来只为留档，原样保留 PySide6 时代的写法，故意不换绑定。
"""

def test_offscreen_window_state_is_pulled_back_on_restore(qtbot, monkeypatch, tmp_path):
    """显示拓扑抖动之后存下的屏外几何，绝不能跨重启把窗口再开到够不到的地方。"""
    _isolate_ui_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(main_window_module, "_QSETTINGS_ORG", "SubForgeTest")
    monkeypatch.setattr(main_window_module, "_QSETTINGS_APP", "MainWindowTest")
    available = QGuiApplication.primaryScreen().availableGeometry()
    settings = QSettings("SubForgeTest", "MainWindowTest")
    settings.clear()
    # 日志里实测过的形态：宽度顶满屏宽、左上角在屏外
    settings.setValue("pos", QPoint(available.left() + 115, available.top() - 19))
    settings.setValue("size", QSize(available.width(), available.height()))
    settings.setValue("maximized", False)

    window = MainWindow()
    qtbot.addWidget(window)

    assert available.contains(QRect(window.pos(), window.size()))
    settings.clear()


def test_windows_frame_refresh_requests_client_area_recalculation(monkeypatch):
    calls = []

    class _User32:
        @staticmethod
        def SetWindowPos(*args):
            calls.append(args)
            return 1

    class _WinDll:
        user32 = _User32()

    monkeypatch.setattr(main_window_module.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", _WinDll(), raising=False)

    assert main_window_module._refresh_windows_frame(123) is True
    assert calls == [
        (
            123,
            0,
            0,
            0,
            0,
            0,
            main_window_module._SWP_NOMOVE
            | main_window_module._SWP_NOSIZE
            | main_window_module._SWP_NOZORDER
            | main_window_module._SWP_NOACTIVATE
            | main_window_module._SWP_FRAMECHANGED,
        )
    ]


def test_windows_frame_refresh_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(main_window_module.sys, "platform", "linux")

    assert main_window_module._refresh_windows_frame(123) is False


def test_initial_show_refreshes_the_frame_once(isolated_main_window, qtbot, monkeypatch):
    window = isolated_main_window
    refresh_calls = []
    repaint_calls = []
    monkeypatch.setattr(
        main_window_module,
        "_refresh_windows_frame",
        lambda window_id: refresh_calls.append(window_id) or True,
    )
    monkeypatch.setattr(
        window,
        "_repaint_everything",
        lambda: repaint_calls.append(1),
    )

    window.show()
    qtbot.waitUntil(lambda: len(refresh_calls) == 1)
    window.hide()
    window.show()
    qtbot.wait(20)

    assert refresh_calls == [int(window.winId())]
    assert repaint_calls == [1]


def test_frame_resync_schedule_restarts_for_each_event(isolated_main_window, monkeypatch):
    window = isolated_main_window
    starts = []
    monkeypatch.setattr(main_window_module.sys, "platform", "win32")
    monkeypatch.setattr(window._frame_resync_timer, "start", lambda: starts.append(1))

    window._schedule_frame_resync("window state change")
    window._schedule_frame_resync("display change")

    assert starts == [1, 1]
    assert window._frame_resync_reason == "display change"


def test_settled_frame_resync_repaints_everything(isolated_main_window, monkeypatch):
    window = isolated_main_window
    calls = []
    monkeypatch.setattr(window, "isVisible", lambda: True)
    monkeypatch.setattr(window, "isMinimized", lambda: False)
    monkeypatch.setattr(
        window, "_repaint_everything", lambda: calls.append("repaint")
    )
    monkeypatch.setattr(window, "_client_rect_desync", lambda: None)
    monkeypatch.setattr(main_window_module, "_native_client_rect", lambda _wid: None)

    window._resync_native_frame()

    assert calls == ["repaint"]


