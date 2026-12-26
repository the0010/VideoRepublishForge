from __future__ import annotations

import ctypes
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Callable, Optional

from subforge_app.local_data_paths import LOCAL_DATA_DIR


DEFAULT_FORMAT = "[%(name)s:%(funcName)s] %(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s:%(funcName)s] %(message)s"

#: 磁盘日志落在 local_data/ 下——整个目录已在 .gitignore 中，日志本身也带敏感
#: 路径与文件名，绝不能入库。
LOG_DIR = LOCAL_DATA_DIR / "logs"
LOG_PATH = LOG_DIR / "subforge.log"
LOG_MAX_BYTES = 5_000_000
LOG_BACKUP_COUNT = 3

#: 只给这些 logger 开 DEBUG，其余一律留在根级别（INFO）。
#:
#: 范围必须窄。根 logger 一旦降到 DEBUG，全进程每一次 `logger.debug()` 都会真的
#: 构造 LogRecord 并分发给所有处理器——urllib3 会给每个 HTTP 请求写好几行，
#: `line_splitter` 更是逐条字幕都要记，翻译一次就是成千上万次磁盘写入落在热路径
#: 上。窗口失步的诊断只出自 `gui`，那就只开 `gui`：其它包的 debug 调用在级别检查
#: 处直接短路，一分钱开销都不产生。
DEBUG_LOG_PREFIXES = ("gui",)

#: 文件处理器的兜底白名单，防止某个依赖库自己把 logger 调到 DEBUG 之后灌满日志。
APP_LOG_PREFIXES = (
    "gui",
    "core",
    "subforge_app",
    "media_source",
    "whisper_transcribe",
    "__main__",
)


class _AppDebugFilter(logging.Filter):
    """放行自家包的全部记录，第三方只收 INFO 及以上。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.INFO:
            return True
        return record.name.split(".", 1)[0] in APP_LOG_PREFIXES


#: Windows 控制台模式位。ctypes 不带这些常量，就地写死并注明各自作用于哪个句柄。
_STD_INPUT_HANDLE = -10
_STD_OUTPUT_HANDLE = -11
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004  # 输出句柄：让 ANSI 转义序列生效
_ENABLE_QUICK_EDIT_MODE = 0x0040  # 输入句柄：鼠标框选
_ENABLE_EXTENDED_FLAGS = 0x0080  # 改上面那位时必须一并置位，否则整次调用被忽略


def _enable_windows_ansi() -> None:
    """Enable ANSI escape code processing on Windows 10+ consoles."""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(
                handle, mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING
            )
    except Exception:
        pass


def _disable_console_quick_edit() -> None:
    """关掉控制台的「快速编辑」，否则在黑窗口里点一下就能冻住整个 GUI。

    快速编辑开启时，用户在控制台内点击或框选会让控制台进入选择状态，此后**任何**
    写 stdout 的调用都阻塞到选择被取消为止。控制台处理器挂在 root 上、且排在文件
    处理器前面，于是 GUI 线程随便一次 `logger.info()` 就整个停住——2026-08-22 那次
    就是卡在 `closeEvent` 的词表自动保存上：窗口关不掉，盘上日志也停在冻结前的最后
    一行，只剩 stall 转储能看出发生了什么。用户在自己的启动窗口里点一下鼠标不该有
    这种后果，所以启动时直接关掉；要复制日志仍可从 local_data/logs/ 取。

    句柄不指向控制台时（输出重定向到文件、pythonw 起的无控制台进程）GetConsoleMode
    会失败，和上面一样静默跳过。
    """
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(_STD_INPUT_HANDLE)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(
                handle,
                (mode.value | _ENABLE_EXTENDED_FLAGS) & ~_ENABLE_QUICK_EDIT_MODE,
            )
    except Exception:
        pass


class _QtDiagnosticFilter(logging.Filter):
    """Keep Qt diagnostics out of the text widget that can trigger them.

    Qt may emit a warning while laying out or painting a log line. Echoing that
    warning into the same widget can synchronously start another layout pass
    and re-enter Qt's message handler. Root console and file handlers still
    receive these records for diagnosis.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name != "qt" and not record.name.startswith("qt.")


class _GuiLogHandler(logging.Handler):
    """Bridge log records to a GUI log callback (e.g. MainWindow._log)."""

    def __init__(self, log_func: Callable[[str], None], level: int = logging.INFO):
        super().__init__(level)
        self._log_func = log_func
        self.addFilter(_QtDiagnosticFilter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._log_func(msg)
        except Exception:
            self.handleError(record)


def _install_rotating_file_handler() -> Optional[logging.Handler]:
    """挂一个只写磁盘的 DEBUG 处理器，控制台与 GUI 面板都不受影响。

    窗口错位、唤醒后失步这类故障只在用户手边复现，等复现完再让人开调试开关
    就已经晚了——诊断数据必须默认就落在盘上。日志目录不可写（只读安装位置、
    权限受限）时静默降级成只有控制台：拿不到日志远好过开不了程序。
    """
    root = logging.getLogger()
    for existing in root.handlers[:]:
        if getattr(existing, "_subforge_debug_file", False):
            root.removeHandler(existing)
            existing.close()

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_PATH,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        return None

    handler._subforge_debug_file = True
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(FILE_FORMAT))
    handler.addFilter(_AppDebugFilter())
    root.addHandler(handler)
    return handler


def configure_logging(
    level: int = logging.INFO,
    fmt: str = DEFAULT_FORMAT,
) -> logging.Handler:
    """Configure root logger with a console handler and a rotating debug file.

    Returns the created console handler so callers can adjust its level later.
    """
    _enable_windows_ansi()
    _disable_console_quick_edit()
    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicate handlers if called more than once.
    for handler in root.handlers[:]:
        if isinstance(handler, logging.StreamHandler) and handler.stream is sys.stdout:
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(fmt))
    root.addHandler(handler)
    if _install_rotating_file_handler() is not None:
        # 记录本身要过得了发起方 logger 的级别检查才会产生，所以 DEBUG 只在需要
        # 诊断的那几个 logger 上单独放开——根级别保持不动，其余包照旧短路。
        # 放开的记录仍会向上冒泡到根的处理器，控制台与 GUI 面板各自按 INFO 过滤。
        for name in DEBUG_LOG_PREFIXES:
            logging.getLogger(name).setLevel(logging.DEBUG)
    return handler


def attach_gui_handler(
    log_func: Callable[[str], None],
    level: int = logging.INFO,
    fmt: str = DEFAULT_FORMAT,
) -> logging.Handler:
    """Attach a handler that forwards records to a GUI callback."""
    handler = _GuiLogHandler(log_func, level)
    handler.setFormatter(logging.Formatter(fmt))
    logging.getLogger().addHandler(handler)
    return handler


def detach_handler(handler: Optional[logging.Handler]) -> None:
    """Remove and close a previously attached logging handler."""
    if handler is None:
        return
    root = logging.getLogger()
    if handler in root.handlers:
        root.removeHandler(handler)
    handler.close()


def set_level(level: int, handler: Optional[logging.Handler] = None) -> None:
    """Convenience helper to adjust the logging level of a handler or the root."""
    if handler is not None:
        handler.setLevel(level)
    else:
        logging.getLogger().setLevel(level)
