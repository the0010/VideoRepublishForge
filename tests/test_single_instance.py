from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QSignalSpy

import subforge_app.single_instance as single_instance_module
from subforge_app.single_instance import SingleInstanceError, SingleInstanceGuard


# 这个模块里绝大多数用例起真实子进程或依赖本机时序，必须独占空载运行；但并非
# 全部——`serial` lane 要独占整台机器，把不需要独占的用例塞进去是纯浪费。因此这里
# 不用模块级 `pytestmark`，而是逐条显式标注，让「为什么需要独占」可核查。
# 未标注的两条（重复启动的早退路径、`_show_primary_window` 的窗口状态计算）
# 既不起进程、不碰真实窗口、也没有超时判据。


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_INSTANCE_HELPER = """
import sys

from PyQt5.QtCore import QCoreApplication

from subforge_app.single_instance import SingleInstanceGuard

app = QCoreApplication([])
guard = SingleInstanceGuard(sys.argv[1])
if not guard.acquire():
    print("blocked", flush=True)
    raise SystemExit(0)

print("acquired", flush=True)
sys.stdin.readline()
"""
_DELAYED_PRIMARY_HELPER = """
import sys

from PyQt5.QtCore import QCoreApplication, QSharedMemory, QTimer
from PyQt5.QtNetwork import QLocalServer

app = QCoreApplication([])
name = sys.argv[1]
ownership = QSharedMemory(name)
if not ownership.create(1):
    print("ownership-error", flush=True)
    raise SystemExit(1)

server = QLocalServer()
server.setSocketOptions(QLocalServer.UserAccessOption)

def accept_connection():
    print("activated", flush=True)
    app.quit()

def start_server():
    if not server.listen(f"{name}-activation"):
        print("listen-error", flush=True)
        app.quit()

def time_out():
    print("timeout", flush=True)
    app.quit()

server.newConnection.connect(accept_connection)
print("owned", flush=True)
QTimer.singleShot(800, start_server)
QTimer.singleShot(3500, time_out)
app.exec()
"""


def _run_instance(name: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _INSTANCE_HELPER, name],
        cwd=_PROJECT_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_delayed_primary(name: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _DELAYED_PRIMARY_HELPER, name],
        cwd=_PROJECT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _finish_instance(process: subprocess.Popen[str]) -> None:
    if process.stdin is not None:
        process.stdin.close()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


@pytest.mark.serial
def test_second_process_cannot_acquire_the_same_application_instance():
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    first = _run_instance(name)
    try:
        assert first.stdout is not None
        first_status = first.stdout.readline().strip()
        assert first_status == "acquired", (
            first.stderr.read() if first.stderr is not None else ""
        )

        second = _run_instance(name)
        second_stdout, second_stderr = second.communicate(timeout=5)

        assert second.returncode == 0, second_stderr
        assert second_stdout.strip() == "blocked"
    finally:
        _finish_instance(first)


@pytest.mark.serial
def test_duplicate_process_requests_activation_from_the_primary(qtbot):
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    primary = SingleInstanceGuard(name)
    duplicate = SingleInstanceGuard(name)
    spy = QSignalSpy(primary.activation_requested)
    try:
        assert primary.acquire()
        assert not duplicate.acquire()

        qtbot.waitUntil(lambda: len(spy) == 1, timeout=2000)
    finally:
        duplicate.close()
        primary.close()


@pytest.mark.serial
def test_duplicate_retries_activation_while_primary_starts_its_server():
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    primary = _run_delayed_primary(name)
    try:
        assert primary.stdout is not None
        assert primary.stdout.readline().strip() == "owned"

        duplicate = _run_instance(name)
        duplicate_stdout, duplicate_stderr = duplicate.communicate(timeout=5)
        primary_stdout, primary_stderr = primary.communicate(timeout=5)

        assert duplicate.returncode == 0, duplicate_stderr
        assert duplicate_stdout.strip() == "blocked"
        assert primary.returncode == 0, primary_stderr
        assert primary_stdout.strip() == "activated"
    finally:
        if primary.poll() is None:
            primary.kill()
            primary.wait(timeout=5)


@pytest.mark.serial
def test_instance_ownership_is_released_after_the_primary_is_killed():
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    first = _run_instance(name)
    replacement = None
    try:
        assert first.stdout is not None
        assert first.stdout.readline().strip() == "acquired"
        first.kill()
        first.wait(timeout=5)

        replacement = _run_instance(name)
        assert replacement.stdout is not None
        assert replacement.stdout.readline().strip() == "acquired", (
            replacement.stderr.read() if replacement.stderr is not None else ""
        )
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)
        if replacement is not None:
            _finish_instance(replacement)


def test_duplicate_desktop_launch_exits_before_constructing_main_window(
    qapp, monkeypatch
):
    import main as app_main

    class DuplicateInstance:
        def __init__(self, parent=None):
            self.parent = parent

        def acquire(self):
            return False

    def unexpected_main_window():
        raise AssertionError("a duplicate process must not construct MainWindow")

    monkeypatch.setattr(app_main, "SingleInstanceGuard", DuplicateInstance)
    monkeypatch.setattr(app_main, "MainWindow", unexpected_main_window)

    assert app_main._run_desktop_application(qapp) == 0


def test_duplicate_activation_preserves_a_minimized_maximized_window():
    import main as app_main

    class Window:
        def __init__(self):
            self.state = Qt.WindowMinimized | Qt.WindowMaximized

        def windowState(self):
            return self.state

        def setWindowState(self, state):
            self.state = state

        def show(self):
            pass

        def raise_(self):
            pass

        def activateWindow(self):
            pass

    window = Window()

    app_main._show_primary_window(window)

    assert window.state & Qt.WindowMaximized
    assert not window.state & Qt.WindowMinimized


def test_duplicate_activation_waits_for_a_window_still_preparing():
    import main as app_main

    class PreparingWindow:
        def __init__(self):
            self.requests = []

        def show_when_ready(self, *, activate=False):
            self.requests.append(activate)

    window = PreparingWindow()
    app_main._show_primary_window(window)
    assert window.requests == [True]


class _FlakyServer:
    """只在第一次 listen 上失败的假服务端：模拟残留管道/socket 名占用。"""

    def __init__(self, fail_times: int = 1):
        self.fail_times = fail_times
        self.attempts: list[str] = []
        self.listening = False
        self.closed = False

    def listen(self, name: str) -> bool:
        self.attempts.append(name)
        if len(self.attempts) <= self.fail_times:
            return False
        self.listening = True
        return True

    def errorString(self) -> str:
        return "address in use"

    def isListening(self) -> bool:
        return self.listening

    def close(self) -> None:
        self.closed = True
        self.listening = False


def _patch_local_server(monkeypatch, removed: list[str]):
    import subforge_app.single_instance as module
    from types import SimpleNamespace

    monkeypatch.setattr(
        module,
        "QLocalServer",
        SimpleNamespace(removeServer=removed.append, UserAccessOption=0),
    )


@pytest.mark.serial
def test_listen_failure_cleans_up_the_stale_name_and_retries(monkeypatch):
    """残留的命名管道/socket 不得让程序永远启动不了。

    旧实现在 listen() 失败时直接 detach + raise，全路径没有一次 removeServer：
    只要残留物不消失，每次启动都失败，没有任何自愈路径。
    """
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    guard = SingleInstanceGuard(name)
    server = _FlakyServer()
    guard._server = server
    removed: list[str] = []
    _patch_local_server(monkeypatch, removed)

    try:
        assert guard.acquire() is True
        assert server.attempts == [f"{name}-activation", f"{name}-activation"]
        assert removed == [f"{name}-activation"]
    finally:
        guard.close()

    # close() 同样要清掉服务端名称，否则它就是下次启动要面对的残骸。
    assert removed[-1] == f"{name}-activation"
    assert server.closed is True


@pytest.mark.serial
def test_listen_failing_twice_still_reports_and_releases_ownership(monkeypatch):
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    guard = SingleInstanceGuard(name)
    guard._server = _FlakyServer(fail_times=99)
    removed: list[str] = []
    _patch_local_server(monkeypatch, removed)

    with pytest.raises(SingleInstanceError):
        guard.acquire()
    assert removed == [f"{name}-activation"]
    assert guard._ownership.isAttached() is False


@pytest.mark.serial
def test_a_healthy_listen_needs_no_cleanup(monkeypatch):
    """正向对照：一次就监听成功时不做任何清理。"""
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    guard = SingleInstanceGuard(name)
    server = _FlakyServer(fail_times=0)
    guard._server = server
    removed: list[str] = []
    _patch_local_server(monkeypatch, removed)

    try:
        assert guard.acquire() is True
        assert server.attempts == [f"{name}-activation"]
        assert removed == []
    finally:
        guard.close()


@pytest.mark.serial
def test_a_timed_out_duplicate_makes_one_final_notification_attempt(monkeypatch):
    """门禁超时后静默退出，用户双击图标就什么都不会发生。

    循环里每轮最多只给通知 100ms，主实例正忙/管道积压时可能一轮都连不上；没有
    这次独立预算的尽力通知，第二个进程当作「已被拦截」直接退出，既不开新窗口，
    已有窗口也不会置前。
    """
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    primary = SingleInstanceGuard(name)
    duplicate = SingleInstanceGuard(name)
    budgets: list[int] = []

    def never_reaches_the_primary(timeout_ms: int) -> bool:
        budgets.append(timeout_ms)
        return False

    monkeypatch.setattr(duplicate, "_notify_primary", never_reaches_the_primary)
    try:
        assert primary.acquire() is True
        assert duplicate.acquire(timeout_ms=0) is False
    finally:
        duplicate.close()
        primary.close()

    assert budgets, "至少要尝试通知一次"
    assert budgets[-1] == single_instance_module.FINAL_NOTIFY_TIMEOUT_MS
    assert budgets[-1] > 100, "最后一次必须有独立于循环预算的时间"


@pytest.mark.serial
def test_a_duplicate_that_gets_through_does_not_retry(monkeypatch):
    """正向对照：一次就通知成功时不追加任何尝试。"""
    name = f"LinguaForgeTest-{uuid.uuid4().hex}"
    primary = SingleInstanceGuard(name)
    duplicate = SingleInstanceGuard(name)
    budgets: list[int] = []

    def reaches_the_primary(timeout_ms: int) -> bool:
        budgets.append(timeout_ms)
        return True

    monkeypatch.setattr(duplicate, "_notify_primary", reaches_the_primary)
    try:
        assert primary.acquire() is True
        assert duplicate.acquire(timeout_ms=0) is False
    finally:
        duplicate.close()
        primary.close()

    assert len(budgets) == 1
