import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

_MIN_PYTHON = (3, 11)


def _require_python_version(version=None) -> None:
    """拦住「用 Python 3.10 或更低版本启动」，别让它炸成一句看不懂的 ImportError。

    `subforge_app/components/installer.py` 与 `subforge_app/components/providers.py`
    使用 `from datetime import UTC`，这个别名 3.11 才有。在 3.10 上，本文件下方的
    `from gui.main_window import MainWindow` 会在导入链深处抛
    `ImportError: cannot import name 'UTC' from 'datetime'` —— 与真正的原因
    「解释器版本太低」一个字都对不上。README 声明的下限也是 3.11。

    这道断言与 `_require_pyqt5_fluent_widgets` 属于同一层「启动前环境拦截」，但
    **必须在任何项目模块 import 之前**以模块级调用执行（见紧随其后的调用），
    不能放进 `main()` —— 那时 3.10 的 ImportError 早就抛出来了。
    """
    current = tuple(sys.version_info[:2]) if version is None else tuple(version)
    if current >= _MIN_PYTHON:
        return
    raise SystemExit(
        f"VideoRepublishForge 需要 Python {_MIN_PYTHON[0]}.{_MIN_PYTHON[1]} 或更高版本，"
        f"当前解释器是 Python {current[0]}.{current[1]}。\n"
        f"  当前解释器: {sys.executable}\n"
        "\n"
        "原因：subforge_app/components 在启动路径上使用 datetime.UTC，"
        f"该别名从 Python {_MIN_PYTHON[0]}.{_MIN_PYTHON[1]} 才开始提供。\n"
        "\n"
        "请用 3.11 或更高版本重建项目 venv：\n"
        "  py -3.11 -m venv .venv\n"
        "  .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt\n"
        "  .\\.venv\\Scripts\\python.exe main.py"
    )


_require_python_version()

# Select the experimental host before importing any Widgets or the old window.
# Importing this module keeps the existing Qt-facing test API unchanged.
if __name__ == "__main__":
    from subforge_app.frontend_launch import dispatch_frontend

    _frontend_result = dispatch_frontend(sys.argv[1:])
    if _frontend_result is not None:
        raise SystemExit(_frontend_result)

from subforge_app import performance_trace
from subforge_app import crash_report, logging_setup
from subforge_app.windows_job import WindowsJobError, enable_windows_job

logging_setup.configure_logging()
# 必须紧跟 configure_logging()：崩溃与卡顿现场都靠它落盘，而这两类故障恰好在
# 滚动主日志里一个字都留不下（见 subforge_app/crash_report.py 的模块文档）。
crash_report.install()

#: 与 PyQt5 争抢顶级模块名 `qfluentwidgets` 的其它 Qt 绑定。
#: PyQt6-Fluent-Widgets / PySide2-Fluent-Widgets / PySide6-Fluent-Widgets 都是
#: 真实发行包，装进同一个解释器时占用同一个包目录。
_FOREIGN_QT_BINDINGS = ("PySide6", "PySide2", "PyQt6")


def _binding_hint(reason: str) -> str:
    """「解释器用错了」这件事的统一指路文案。"""
    return (
        f"{reason}\n"
        f"  当前解释器: {sys.executable}\n"
        f"  qfluentwidgets: {getattr(sys.modules.get('qfluentwidgets'), '__file__', '?')}\n"
        "\n"
        "请改用项目 venv 启动：\n"
        "  .\\.venv\\Scripts\\python.exe main.py\n"
        "\n"
        "venv 还没建的话：\n"
        "  py -3.11 -m venv .venv\n"
        "  .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt"
    )


try:
    from PyQt5 import sip
    from PyQt5.QtCore import Qt
    from PyQt5.QtGui import QGuiApplication, QIcon
    from PyQt5.QtWidgets import QApplication, QMessageBox

    from qfluentwidgets import Theme
except ImportError as exc:  # 全局 Python 最常见的形态就是「根本没装 PyQt5」
    # 这一层不能省：`_require_pyqt5_fluent_widgets()` 在 `main()` 里才跑，缺
    # PyQt5 时这几行先抛 ModuleNotFoundError，用户拿到的是裸 traceback 而不是
    # 下面这段指路文案。
    raise SystemExit(
        _binding_hint(f"VideoRepublishForge 需要 PyQt5 版的 qfluentwidgets，但当前解释器导入失败：{exc}")
    ) from exc

with performance_trace.span("startup.gui_module_import"):
    from gui.fluent_theme import apply_fluent_theme
    from gui.main_window import MainWindow
from subforge_app.single_instance import SingleInstanceError, SingleInstanceGuard
from subforge_app.user_settings import default_user_settings, load_user_settings
from subforge_app.accent_colors import DEFAULT_ACCENT_COLOR


from subforge_app.local_data_paths import APP_ICON_PATH as _APP_ICON_PATH


def _load_theme_pref() -> Theme:
    """Read the preferred theme from native user settings."""
    data = load_user_settings()
    val = str(data.get("theme") or default_user_settings()["theme"]).lower()
    # `auto`（跟随系统）是产品自己承认的合法取值：`gui/fluent_theme.py` 的文档、
    # `gui/main_window.py` 的 `_THEME_ENUM_TO_VALUE`，以及 `_current_theme_value()`
    # 拿不到已知枚举时的回落值都是它。旧写法的兜底分支查的是常量 `default_user_settings()
    # ["theme"]`（恒为 `"light"`），永远命中，`Theme.AUTO` 是取不到的死代码——
    # Windows 处于深色模式时程序仍然全白，且没有任何提示。
    return {
        "light": Theme.LIGHT,
        "dark": Theme.DARK,
        "auto": Theme.AUTO,
    }.get(val, Theme.LIGHT)


def _require_pyqt5_fluent_widgets(loaded_modules=None) -> None:
    """拦住「用全局 Python 启动」，别让它炸成一屏别家绑定的函数签名。

    全局 Python 里装的往往是 PySide6-Fluent-Widgets，而本项目是 PyQt5。用错
    解释器时程序能一路 import 成功，直到 `MainWindow()` 构造导航栏才崩：
    `NavigationBar.__init__` 的 `super().__init__(parent=parent)` 此时父类是
    别家绑定的 `QWidget`、parent 却是 PyQt5 的 widget，抛出的 ValueError
    会连带打印四十行签名，真正的原因「解释器用错了」一个字都看不见。

    判据是「除 PyQt5 外的任何 Qt 绑定是否已被导入」：qfluentwidgets 在本模块顶部
    就 import 过了，它是哪家的版本，哪家的绑定此刻必然已经被拉进来。只认 PySide6
    会放过同样真实存在的 PyQt6-Fluent-Widgets 与 PySide2-Fluent-Widgets。
    """
    modules = sys.modules if loaded_modules is None else loaded_modules
    intruders = [name for name in _FOREIGN_QT_BINDINGS if name in modules]
    if not intruders:
        return
    raise SystemExit(
        _binding_hint(
            "VideoRepublishForge 需要 PyQt5 版的 qfluentwidgets，但当前解释器里装的是 "
            f"{' / '.join(intruders)} 版。"
        )
    )


def _enable_high_dpi() -> None:
    """把 Qt5 的高 DPI 语义拉回 Qt6 基线。必须在 QApplication 构造前调用。

    Qt6 默认 PerMonitorV2，Qt5 默认完全不缩放。本机 2560x1600 @ 150% 下实测：
    不设这些属性时 logicalDPI=144 / dpr=1.0 —— 点号字体按 144 DPI 放大
    （app 字体 9pt → 18px），而 qfluentwidgets 全套 QSS 用的是 `px`，不跟着
    放大。两者比例就反了：QFormLayout 自动生成的普通 QLabel（在线视频页的
    「Cookie:」「POT Provider:」那种）比周围 Fluent 控件明显大一圈，同时整个
    Fluent 界面按 1:1 物理像素画，在 150% 屏上物理观感只有应有的 2/3。

    三行加上之后实测 logicalDPI=96 / dpr=1.5 / 屏幕逻辑尺寸 1707x1067 /
    普通 QLabel 行高 15px / BodyLabel 行高 19px —— 与归档 PySide6 (Qt 6.11)
    的四个量逐个数字完全相同。

    PassThrough 不能省：Qt5 默认的舍入策略会把 1.5 进位成 2.0（logicalDPI 96
    但 dpr=2.0、屏幕缩成 1280x800），整个界面反过来大 33%。
    """
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)


def _show_primary_window(window: MainWindow) -> None:
    show_when_ready = getattr(window, "show_when_ready", None)
    if callable(show_when_ready):
        show_when_ready(activate=True)
        return
    state = window.windowState()
    if state & Qt.WindowMinimized:
        window.setWindowState((state & ~Qt.WindowMinimized) | Qt.WindowActive)
    window.show()
    window.raise_()
    window.activateWindow()


def _run_startup_maintenance() -> None:
    """搬迁根目录用户数据、收编旧组件、回收未完成的下载；失败只记日志，不挡启动。

    放在 `MainWindow` 之前：各页在补建时就会解析组件，迁移必须先于它们完成，
    否则第一次启动仍然看到旧路径那份。放在单实例守卫之后：同一时刻只有一个
    进程动组件目录。具体步骤与先后理由见 `subforge_app.startup_maintenance`，
    WinUI 宿主调用同一个函数。
    """

    from subforge_app.startup_maintenance import run_startup_maintenance_steps

    run_startup_maintenance_steps()


def _run_desktop_application(app: QApplication) -> int:
    if _APP_ICON_PATH.exists():
        app.setWindowIcon(QIcon(str(_APP_ICON_PATH)))
    app.setApplicationName("VideoRepublishForge")
    app.setApplicationDisplayName("VideoRepublishForge")
    instance = SingleInstanceGuard(parent=app)
    try:
        if not instance.acquire():
            return 0
    except SingleInstanceError as exc:
        QMessageBox.critical(None, "VideoRepublishForge 启动失败", str(exc))
        return 1

    _run_startup_maintenance()
    with performance_trace.span("startup.theme"):
        appearance_settings = load_user_settings()
        apply_fluent_theme(
            app,
            _load_theme_pref(),
            accent_color=appearance_settings.get(
                "accent_color", DEFAULT_ACCENT_COLOR
            ),
            font_bold=appearance_settings.get("font_bold", False),
        )
    # 分段构建在隐藏窗口上进行，事件循环仍处理激活与会话恢复。
    # 等页面、用户设置和字幕会话全部就绪后才显示，避免曝光不可用的外壳。
    with performance_trace.span("startup.main_window_construct"):
        window = MainWindow(defer_startup=True)
    instance.activation_requested.connect(lambda: _show_primary_window(window))
    show_when_ready = getattr(window, "show_when_ready", window.show)
    show_when_ready()
    # 心跳定时器必须挂在 GUI 线程上、事件循环开始之前；巡检线程自己是独立的。
    crash_report.start_stall_watchdog(app)
    performance_trace.start_gui_heartbeat(app)
    try:
        return app.exec()
    finally:
        try:
            performance_trace.shutdown()
        finally:
            try:
                crash_report.stop_stall_watchdog()
            finally:
                # QApplication 清理全局对象表时，窗口销毁回调可能创建对象并扩容对象表；
                # 因此要在 QApplication 开始全局清理前先销毁整棵窗口树。
                if not sip.isdeleted(window):
                    sip.delete(window)


def main() -> int:
    try:
        enable_windows_job()
    except WindowsJobError as exc:
        print(f"VideoRepublishForge 启动失败：{exc}", file=sys.stderr)
        return 1
    _require_pyqt5_fluent_widgets()
    _enable_high_dpi()
    return _run_desktop_application(QApplication(sys.argv))


if __name__ == "__main__":
    sys.exit(main())
