"""崩溃现场记录的脱敏（N-06）。

`crash.log` 与 `subforge.log` 是用户唯一会主动打包发出来的两份文件。异常值和 Qt
消息里带着的 Authorization / Cookie / 令牌一旦原样落进去，就等于把凭据随诊断信息
一起交出去。这里对四条写入路径各做一次正向对照：**秘密取值没了，异常类型、文件名
和行号还在**——后者才是诊断价值所在，脱敏不能顺手把它们一起抹掉。
"""

from __future__ import annotations

import io
import logging
import sys
import threading

import pytest

from subforge_app import crash_report, logging_setup


SECRET = "CRASH_SECRET_123"
COOKIE_SECRET = "SESSDATA_abcdef123456"


@pytest.fixture
def crash_buffer(monkeypatch):
    """把崩溃文件换成内存缓冲，并在用例结束后还原全部全局 hook。

    三条路径装的都是**进程级**的东西（`sys.excepthook`、`threading.excepthook`、
    Qt 消息处理器）。不还原的话，后面所有用例都会跑在本用例装上去的 hook 下。
    """
    buffer = io.StringIO()
    monkeypatch.setattr(crash_report, "_crash_file", buffer)
    original_excepthook = sys.excepthook
    original_thread_hook = threading.excepthook
    # 装之前先把「前一个 hook」换成空实现：产品代码会链式调用它，而 pytest 自己的
    # 那两个 hook 会把这次故意制造的异常当成真实故障报出来。
    sys.excepthook = lambda *_args: None
    threading.excepthook = lambda _args: None
    try:
        yield buffer
    finally:
        sys.excepthook = original_excepthook
        threading.excepthook = original_thread_hook


def _raise_with_secret() -> tuple:
    """产生一个异常值里带着秘密的真实 traceback。"""
    try:
        raise RuntimeError(f"upstream said: Authorization: Bearer {SECRET}")
    except RuntimeError:
        return sys.exc_info()


def _dump_secret_stack(*, file, all_threads) -> None:
    """模拟 faulthandler 通过文件描述符写出带秘密的全部线程栈。"""
    assert all_threads is True
    file.write(
        (
            'Thread 0x00001234 (most recent call first):\n'
            '  File "test_crash_report.py", line 246 in _raise_with_secret\n'
            f"RuntimeError: Authorization: Bearer {SECRET}\n"
        ).encode("utf-8")
    )


@pytest.mark.serial
def test_the_main_thread_hook_redacts_the_exception_value(crash_buffer, caplog) -> None:
    crash_report._install_excepthooks()
    exc_type, exc_value, exc_tb = _raise_with_secret()

    with caplog.at_level(logging.CRITICAL, logger="subforge_app.crash_report"):
        sys.excepthook(exc_type, exc_value, exc_tb)

    written = crash_buffer.getvalue()
    assert "UNCAUGHT EXCEPTION" in written, "前提：这条现场真的写出去了"
    assert SECRET not in written
    assert SECRET not in caplog.text
    # 诊断信息必须原样保留：异常类型、抛出点的文件与函数名。
    assert "RuntimeError" in written
    assert "test_crash_report.py" in written
    assert "_raise_with_secret" in written


@pytest.mark.serial
def test_the_threading_hook_redacts_the_exception_value(crash_buffer, caplog) -> None:
    crash_report._install_excepthooks()
    exc_type, exc_value, exc_tb = _raise_with_secret()

    class _Args:
        pass

    args = _Args()
    args.exc_type = exc_type
    args.exc_value = exc_value
    args.exc_traceback = exc_tb
    args.thread = threading.current_thread()

    with caplog.at_level(logging.CRITICAL, logger="subforge_app.crash_report"):
        threading.excepthook(args)

    written = crash_buffer.getvalue()
    assert "UNCAUGHT EXCEPTION IN THREAD" in written, "前提：这条现场真的写出去了"
    assert SECRET not in written
    assert SECRET not in caplog.text
    assert "RuntimeError" in written
    assert "test_crash_report.py" in written


@pytest.mark.serial
def test_the_qt_fatal_handler_redacts_the_message(monkeypatch, crash_buffer, caplog) -> None:
    """Qt handler 不真的装进 Qt：捕获它再直接调用，避免污染整个进程的消息处理。"""
    from PyQt5 import QtCore

    installed: list = []
    monkeypatch.setattr(QtCore, "qInstallMessageHandler", installed.append)
    crash_report._install_qt_message_handler()
    assert installed, "前提：handler 真的被安装了一次"

    class _Context:
        file = "qcoreapplication.cpp"
        line = 1234

    with caplog.at_level(logging.CRITICAL, logger="qt"):
        installed[0](
            QtCore.QtFatalMsg,
            _Context(),
            f"cross-thread access; Cookie: SESSDATA={COOKIE_SECRET}",
        )

    written = crash_buffer.getvalue()
    assert "Qt FATAL" in written, "前提：致命消息真的写进了崩溃文件"
    assert COOKIE_SECRET not in written
    assert COOKIE_SECRET not in caplog.text
    # Qt 自己的源文件与行号没有秘密，是定位问题的全部线索，必须留着。
    assert "qcoreapplication.cpp:1234" in written
    assert "qcoreapplication.cpp:1234" in caplog.text
    assert "cross-thread access" in written


@pytest.mark.serial
def test_qt_diagnostics_stay_out_of_the_gui_log_but_remain_logged(
    monkeypatch, crash_buffer, caplog
) -> None:
    """Qt warning 保留给日志处理器，但不回写可能触发它的文本控件。"""
    from PyQt5 import QtCore

    installed: list = []
    monkeypatch.setattr(QtCore, "qInstallMessageHandler", installed.append)
    crash_report._install_qt_message_handler()
    gui_messages: list[str] = []
    gui_handler = logging_setup.attach_gui_handler(gui_messages.append)

    class _Context:
        file = ""
        line = 0

    try:
        with caplog.at_level(logging.WARNING, logger="qt"):
            installed[0](
                QtCore.QtWarningMsg, _Context(), f"retrying with Bearer {SECRET}"
            )
            # Also cover namespaced Qt platform diagnostics, and prove that the
            # filter does not suppress ordinary application messages.
            logging.getLogger("qt.qpa").warning("platform warning")
            logging.getLogger("application").warning("application warning")
    finally:
        logging_setup.detach_handler(gui_handler)

    assert "retrying with" in caplog.text, "前提：这条警告真的记下来了"
    assert SECRET not in caplog.text
    assert "platform warning" in caplog.text
    assert len(gui_messages) == 1
    assert "application warning" in gui_messages[0]
    assert "platform warning" not in gui_messages[0]
    assert crash_buffer.getvalue() == "", "非致命消息不占用崩溃文件"


@pytest.mark.serial
@pytest.mark.parametrize("sink_kind", ["memory", "crash.log"])
def test_the_stall_watchdog_redacts_faulthandler_output(
    monkeypatch, tmp_path, sink_kind
) -> None:
    """全部线程栈先截获再脱敏，内存输出和实际 crash.log 行为一致。"""
    monkeypatch.setattr(crash_report.faulthandler, "dump_traceback", _dump_secret_stack)

    if sink_kind == "memory":
        sink = io.StringIO()
        monkeypatch.setattr(crash_report, "_crash_file", sink)
        crash_report._StallWatchdog()._dump(6.25)
        written = sink.getvalue()
    else:
        crash_path = tmp_path / "crash.log"
        with crash_path.open("a", encoding="utf-8", buffering=1) as sink:
            monkeypatch.setattr(crash_report, "_crash_file", sink)
            crash_report._StallWatchdog()._dump(6.25)
        written = crash_path.read_text(encoding="utf-8")

    assert "GUI THREAD STALL" in written, "前提：watchdog 现场真的写出去了"
    assert SECRET not in written
    assert "RuntimeError" in written
    assert "test_crash_report.py" in written
    assert "line 246" in written
    assert "_raise_with_secret" in written
    assert "Bearer [redacted]" in written


@pytest.mark.serial
def test_the_stall_watchdog_redacts_the_format_stack_fallback(monkeypatch) -> None:
    """faulthandler 不可用时，Python fallback 也不得绕过脱敏。"""
    buffer = io.StringIO()
    monkeypatch.setattr(crash_report, "_crash_file", buffer)

    def fail_dump_traceback(*, file, all_threads) -> None:
        raise RuntimeError("faulthandler unavailable")

    monkeypatch.setattr(
        crash_report.faulthandler, "dump_traceback", fail_dump_traceback
    )
    monkeypatch.setattr(
        crash_report.traceback,
        "format_stack",
        lambda: [
            '  File "test_crash_report.py", line 321 in fallback_frame\n'
            f"RuntimeError: Authorization: Bearer {SECRET}\n"
        ],
    )

    crash_report._StallWatchdog()._dump(6.25)

    written = buffer.getvalue()
    assert SECRET not in written
    assert "RuntimeError" in written
    assert "test_crash_report.py" in written
    assert "line 321" in written
    assert "fallback_frame" in written
    assert "Bearer [redacted]" in written


@pytest.mark.serial
def test_the_stall_watchdog_withholds_raw_output_if_redaction_fails(
    monkeypatch,
) -> None:
    """脱敏器自身损坏时沿用 _redacted() 的 fail-closed 语义。"""
    buffer = io.StringIO()
    monkeypatch.setattr(crash_report, "_crash_file", buffer)
    monkeypatch.setattr(crash_report.faulthandler, "dump_traceback", _dump_secret_stack)

    def fail_redaction(_text) -> str:
        raise RuntimeError("redaction unavailable")

    monkeypatch.setattr(crash_report, "redact_text", fail_redaction)

    crash_report._StallWatchdog()._dump(6.25)

    written = buffer.getvalue()
    assert SECRET not in written
    assert "[redaction failed; crash text withheld]" in written
