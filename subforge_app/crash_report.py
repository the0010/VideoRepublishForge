"""崩溃与卡顿现场记录。

`logging_setup` 只记「程序自己说出口的话」。它记不下两类故障，而这两类恰好是
用户唯一会形容成「卡住了」「崩了」的：

1. **进程被硬终止**——原生段错误、`abort()`、Windows「结束未响应的程序」。
   Python 层没有任何机会写日志，`logging` 的最后一行停在故障前几分钟，看上去
   一切正常。`faulthandler` 是唯一能在这种时刻留下调用栈的手段：它在信号处理
   器里直接写已打开的文件描述符，不经过解释器。
2. **GUI 线程长时间不返回**——事件循环没死，只是被某个槽函数占着。日志里同样
   什么都没有，因为卡住的那段代码本来就不打算记日志。这里用「心跳 + 独立线程
   巡检」抓它：心跳停多久就等于 GUI 卡了多久，超阈值时由巡检线程转储**全部**
   线程的栈——栈顶就是罪魁槽函数。

现场统一写 `local_data/logs/crash.log`（与滚动主日志分开：`faulthandler` 的输出
不走 `logging`，混进同一个文件会把两边都撕碎）。整个 `local_data/` 已在
`.gitignore` 中，崩溃栈里带的本地路径不会入库。
"""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Optional, TextIO

from core.redaction import redact_text
from subforge_app.logging_setup import LOG_DIR


logger = logging.getLogger(__name__)

CRASH_LOG_PATH = LOG_DIR / "crash.log"

#: GUI 心跳间隔。必须远小于 `STALL_THRESHOLD_S`，否则正常的一拍间隔就会被当成卡顿。
HEARTBEAT_INTERVAL_MS = 500
#: 巡检线程的采样间隔。
_POLL_INTERVAL_S = 0.5
#: 超过这么久没有心跳就认定 GUI 线程卡住并转储现场。
#:
#: 5 秒是「用户已经察觉、但还没去杀进程」的窗口。再短会被正常的重负载操作（打开
#: 大字幕、切换主题）误报；再长就赶不及在用户动手前留下现场。
STALL_THRESHOLD_S = 5.0

_crash_file: Optional[TextIO] = None
_installed = False
_watchdog: Optional["_StallWatchdog"] = None


def _open_crash_file() -> Optional[TextIO]:
    """以追加方式打开崩溃日志；不可写时静默降级——拿不到现场远好过开不了程序。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        # 行缓冲：硬终止时缓冲区里的内容是拿不回来的。
        return open(CRASH_LOG_PATH, "a", encoding="utf-8", buffering=1)
    except OSError:
        return None


def _banner(kind: str) -> str:
    bar = "=" * 78
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return f"\n{bar}\n{stamp}  {kind}  pid={os.getpid()}\n{bar}\n"


def _redacted(text: str) -> str:
    """脱敏一段崩溃文本；脱敏自身出问题时宁可丢掉这段内容也不原样落盘。

    崩溃文本里最常见的秘密不是配置文件，而是异常值本身：`RuntimeError` 带着
    上游返回的 `Authorization: Bearer ...`、Qt 消息里带着请求头、槽函数把用户
    未发布的草稿正文拼进了报错。栈帧的类型、文件和行号才是诊断信息，取值不是
    （N-06）。
    """
    try:
        return redact_text(text)
    except Exception:  # pragma: no cover - 正则实现本身损坏
        return "[redaction failed; crash text withheld]\n"


def _write(text: str) -> None:
    if _crash_file is None:
        return
    try:
        _crash_file.write(text)
        _crash_file.flush()
    except (OSError, ValueError):  # pragma: no cover - 句柄已关闭
        pass


# ---------------------------------------------------------------------------
# 未捕获异常
# ---------------------------------------------------------------------------
def _install_excepthooks() -> None:
    """把主线程与工作线程的未捕获异常同时写进 logging 和崩溃日志。

    PyQt5 从 5.5 起，槽函数里逃出来的异常会直接 `abort()` 整个进程。默认的
    `sys.excepthook` 把 traceback 打到 stderr——`LinguaForge-Qt.bat` 双击启动时那个
    控制台会随进程一起消失，用户拿到的就是「窗口忽然没了」。
    """
    previous = sys.excepthook

    def hook(exc_type, exc_value, exc_tb) -> None:
        text = _redacted(
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        )
        _write(_banner("UNCAUGHT EXCEPTION") + text)
        try:
            logger.critical("未捕获异常，现场已写入 %s\n%s", CRASH_LOG_PATH, text)
        except Exception:  # pragma: no cover - 日志系统本身已损坏
            pass
        previous(exc_type, exc_value, exc_tb)

    sys.excepthook = hook

    previous_thread_hook = getattr(threading, "excepthook", None)
    if previous_thread_hook is None:  # pragma: no cover - Python < 3.8
        return

    def thread_hook(args) -> None:
        text = _redacted(
            "".join(
                traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                )
            )
        )
        name = getattr(args.thread, "name", "?")
        _write(_banner(f"UNCAUGHT EXCEPTION IN THREAD {name}") + text)
        try:
            logger.critical("线程 %s 未捕获异常，现场已写入 %s\n%s", name, CRASH_LOG_PATH, text)
        except Exception:  # pragma: no cover
            pass
        previous_thread_hook(args)

    threading.excepthook = thread_hook


# ---------------------------------------------------------------------------
# Qt 自己的消息
# ---------------------------------------------------------------------------
def _install_qt_message_handler() -> None:
    """把 Qt 的 warning/critical/fatal 引到 logging。

    这些消息默认只到 stderr。`QtFatalMsg` 之后 Qt 立刻 `abort()`，那一行往往是硬
    终止前唯一的线索（典型如「跨线程访问 QPixmap」）。
    """
    try:
        from PyQt5.QtCore import (
            QtCriticalMsg,
            QtDebugMsg,
            QtFatalMsg,
            QtInfoMsg,
            QtWarningMsg,
            qInstallMessageHandler,
        )
    except ImportError:  # pragma: no cover - 无 Qt 环境
        return

    levels = {
        QtDebugMsg: logging.DEBUG,
        QtInfoMsg: logging.INFO,
        QtWarningMsg: logging.WARNING,
        QtCriticalMsg: logging.ERROR,
        QtFatalMsg: logging.CRITICAL,
    }

    def handler(mode, context, message) -> None:
        level = levels.get(mode, logging.INFO)
        where = ""
        if getattr(context, "file", None):
            where = f" ({context.file}:{context.line})"
        safe_message = _redacted(str(message))
        try:
            logging.getLogger("qt").log(level, "%s%s", safe_message, where)
        except Exception:  # pragma: no cover
            pass
        if mode == QtFatalMsg:
            # abort() 就在返回之后，Python 层再没有第二次机会。
            _write(_banner("Qt FATAL") + f"{safe_message}{where}\n")
            _write(_redacted("".join(traceback.format_stack())))

    qInstallMessageHandler(handler)


# ---------------------------------------------------------------------------
# GUI 线程卡顿
# ---------------------------------------------------------------------------
class _StallWatchdog:
    """心跳停摆超过阈值就转储全部线程的栈。

    巡检必须跑在独立的 `threading.Thread` 上，不能是 `QTimer`：GUI 线程卡住时，
    它上面的任何定时器都一起停摆，等于让病人给自己量体温。
    """

    def __init__(self, threshold_s: float = STALL_THRESHOLD_S):
        self._threshold = threshold_s
        self._beat = time.monotonic()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._timer: Optional[Any] = None
        #: 本轮卡顿是否已经转储过。同一次卡顿只留一份现场，避免刷屏。
        self._reported = False

    # -- GUI 侧 --------------------------------------------------------
    def beat(self) -> None:
        now = time.monotonic()
        with self._lock:
            stalled_for = now - self._beat
            was_reported = self._reported
            self._beat = now
            self._reported = False
        if was_reported:
            logger.warning(
                "[stall] GUI 线程恢复响应，本次卡顿约 %.1fs（现场见 %s）",
                stalled_for,
                CRASH_LOG_PATH,
            )

    # -- 巡检侧 --------------------------------------------------------
    def _poll(self) -> None:
        while not self._stop.wait(_POLL_INTERVAL_S):
            with self._lock:
                elapsed = time.monotonic() - self._beat
                if elapsed < self._threshold or self._reported:
                    continue
                self._reported = True
            self._dump(elapsed)

    def _dump(self, elapsed: float) -> None:
        _write(
            _banner("GUI THREAD STALL")
            + f"GUI 线程已 {elapsed:.1f}s 没有处理事件；以下是全部线程的调用栈。\n"
            "栈顶通常就是占住 GUI 线程的那个槽函数。\n\n"
        )
        if _crash_file is not None:
            try:
                # faulthandler 只能写真实文件描述符，不能直接写进 StringIO 后脱敏；
                # 先截获原始输出，再逐行走与其它崩溃文本相同的 fail-closed 路由。
                with tempfile.TemporaryFile(mode="w+b") as raw_dump:
                    faulthandler.dump_traceback(file=raw_dump, all_threads=True)
                    raw_dump.flush()
                    raw_dump.seek(0)
                    for raw_line in raw_dump:
                        _write(_redacted(raw_line.decode("utf-8", errors="replace")))
            except Exception:  # pragma: no cover
                _write(_redacted("".join(traceback.format_stack())))
        try:
            logger.error(
                "[stall] GUI 线程已卡住 %.1fs，全部线程调用栈已写入 %s",
                elapsed,
                CRASH_LOG_PATH,
            )
        except Exception:  # pragma: no cover
            pass

    # -- 生命周期 ------------------------------------------------------
    def start(self, parent: Optional[Any] = None) -> None:
        from PyQt5.QtCore import QTimer

        timer = QTimer(parent)
        timer.setInterval(HEARTBEAT_INTERVAL_MS)
        timer.timeout.connect(self.beat)
        timer.start()
        self._timer = timer

        self._thread = threading.Thread(
            target=self._poll, name="gui-stall-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def install() -> None:
    """装上崩溃现场记录。必须在 `configure_logging()` 之后、建窗口之前调用。"""
    global _crash_file, _installed
    if _installed:
        return
    _installed = True

    _crash_file = _open_crash_file()
    if _crash_file is not None:
        _write(_banner("SESSION START"))
        try:
            # 段错误 / abort 之类的致命信号都靠它落盘。
            faulthandler.enable(file=_crash_file, all_threads=True)
        except (RuntimeError, ValueError):  # pragma: no cover - 无有效 fd
            pass
    _install_excepthooks()
    _install_qt_message_handler()


def start_stall_watchdog(
    parent: Optional[Any] = None, threshold_s: float = STALL_THRESHOLD_S
) -> None:
    """开始监视 GUI 线程。必须在 GUI 线程上、`app.exec()` 之前调用。"""
    global _watchdog
    if _watchdog is not None:
        return
    _watchdog = _StallWatchdog(threshold_s)
    _watchdog.start(parent)


def stop_stall_watchdog() -> None:
    global _watchdog
    if _watchdog is None:
        return
    _watchdog.stop()
    _watchdog = None
