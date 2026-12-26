from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

import subforge_app.windows_job as windows_job
from subforge_app.windows_job import WindowsJobError


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_GRANDCHILD = """
import time

time.sleep(60)
"""
_CHILD = f"""
import os
import subprocess
import sys
import time

grandchild = subprocess.Popen(
    [sys.executable, "-c", {_GRANDCHILD!r}],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(f"{{os.getpid()}} {{grandchild.pid}}", flush=True)
time.sleep(60)
"""
_OWNER = f"""
import os
import subprocess
import sys
import time

from subforge_app.windows_job import enable_windows_job

enable_windows_job()
child = subprocess.Popen(
    [sys.executable, "-c", {_CHILD!r}],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    close_fds=False,
)
line = child.stdout.readline().strip()
print(f"{{os.getpid()}} {{line}}", flush=True)
time.sleep(60)
"""


def test_non_windows_enable_is_a_no_op(monkeypatch):
    monkeypatch.setattr(windows_job, "_IS_WINDOWS", False)
    monkeypatch.setattr(windows_job, "_job_handle", None)
    monkeypatch.setattr(
        windows_job,
        "_create_windows_job_owner",
        lambda: pytest.fail("non-Windows must not call Win32"),
    )

    assert windows_job.enable_windows_job() is None
    assert windows_job._job_handle is None


def test_windows_owner_is_created_once_and_retained(monkeypatch):
    created = []
    monkeypatch.setattr(windows_job, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows_job, "_job_handle", None)
    monkeypatch.setattr(
        windows_job,
        "_create_windows_job_owner",
        lambda: created.append(1234) or 1234,
    )

    windows_job.enable_windows_job()
    windows_job.enable_windows_job()

    assert created == [1234]
    assert windows_job._job_handle == 1234


def test_windows_owner_failure_is_not_silenced_or_retained(monkeypatch):
    monkeypatch.setattr(windows_job, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows_job, "_job_handle", None)

    def fail():
        raise WindowsJobError("无法将 LinguaForge 加入 Windows Job Object")

    monkeypatch.setattr(windows_job, "_create_windows_job_owner", fail)

    with pytest.raises(WindowsJobError, match="无法将 LinguaForge"):
        windows_job.enable_windows_job()
    assert windows_job._job_handle is None


def test_main_enables_job_before_qapplication(monkeypatch):
    import main as app_main

    calls = []
    monkeypatch.setattr(app_main, "enable_windows_job", lambda: calls.append("job"))
    monkeypatch.setattr(
        app_main,
        "_require_pyqt5_fluent_widgets",
        lambda: calls.append("binding"),
    )
    monkeypatch.setattr(app_main, "_enable_high_dpi", lambda: calls.append("dpi"))
    monkeypatch.setattr(
        app_main,
        "QApplication",
        lambda _argv: calls.append("qapplication") or object(),
    )
    monkeypatch.setattr(
        app_main,
        "_run_desktop_application",
        lambda _app: calls.append("run") or 17,
    )

    assert app_main.main() == 17
    assert calls == ["job", "binding", "dpi", "qapplication", "run"]


def test_main_surfaces_job_failure_before_qapplication(monkeypatch, capsys):
    import main as app_main

    def fail():
        raise WindowsJobError("Windows 错误 5: 拒绝访问")

    monkeypatch.setattr(app_main, "enable_windows_job", fail)
    monkeypatch.setattr(
        app_main,
        "QApplication",
        lambda _argv: pytest.fail("QApplication must not be created after Job failure"),
    )

    assert app_main.main() == 1
    stderr = capsys.readouterr().err
    assert "VideoRepublishForge 启动失败" in stderr
    assert "Windows 错误 5" in stderr


def _process_is_running(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    )
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    process = kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return False
    try:
        exit_code = wintypes.DWORD()
        return bool(
            kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code))
            and exit_code.value == 259
        )
    finally:
        kernel32.CloseHandle(process)


def _taskkill(pid: int, *, tree: bool) -> subprocess.CompletedProcess[str]:
    command = ["taskkill", "/PID", str(pid)]
    if tree:
        command.append("/T")
    command.append("/F")
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.serial
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object integration")
def test_killing_owner_terminates_child_and_grandchild_processes():
    owner = subprocess.Popen(
        [sys.executable, "-c", _OWNER],
        cwd=_PROJECT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    pids = [owner.pid]
    try:
        assert owner.stdout is not None
        status = owner.stdout.readline().strip()
        assert status, owner.stderr.read() if owner.stderr is not None else ""
        owner_pid, child_pid, grandchild_pid = map(int, status.split())
        pids.extend((owner_pid, child_pid, grandchild_pid))
        assert all(
            _process_is_running(pid)
            for pid in (owner_pid, child_pid, grandchild_pid)
        )

        killed = _taskkill(owner_pid, tree=False)
        assert killed.returncode == 0, killed.stderr or killed.stdout
        owner.wait(timeout=10)

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(
            _process_is_running(pid) for pid in (child_pid, grandchild_pid)
        ):
            time.sleep(0.05)

        assert not _process_is_running(child_pid)
        assert not _process_is_running(grandchild_pid)
    finally:
        for pid in reversed(pids):
            _taskkill(pid, tree=True)
