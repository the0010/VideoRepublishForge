from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests import run_tests


class RecordingRunner:
    def __init__(self, returncodes=(), timeout_on_call=None) -> None:
        self.returncodes = iter(returncodes)
        self.timeout_on_call = timeout_on_call
        self.calls = []

    def __call__(self, command, *, check, timeout):
        self.calls.append((command, check, timeout))
        if len(self.calls) == self.timeout_on_call:
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(returncode=next(self.returncodes, 0))


def _marker(command) -> str:
    return command[command.index("-m", 3) + 1]


def _open_process_handle(pid: int):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    )
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x00100001, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _wait_for_process_handle(handle, timeout_ms: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    result = kernel32.WaitForSingleObject(handle, timeout_ms)
    if result == 0:
        return True
    if result == 258:
        return False
    raise ctypes.WinError(ctypes.get_last_error())


def _terminate_process_handle(handle) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.TerminateProcess.restype = wintypes.BOOL
    if not kernel32.TerminateProcess(handle, 1):
        error = ctypes.get_last_error()
        if not _wait_for_process_handle(handle, 0):
            raise ctypes.WinError(error)


def _close_process_handle(handle) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)


def test_default_lanes_run_parallel_then_serial_with_exact_arguments() -> None:
    runner = RecordingRunner()

    assert run_tests.main([], runner) == 0

    assert [_marker(command) for command, _check, _timeout in runner.calls] == [
        "not network and not serial",
        "serial and not network",
    ]
    parallel, serial = [command for command, _check, _timeout in runner.calls]
    assert parallel[-2:] == ["-n", "2"]
    assert "-n" not in serial
    assert all(command[:3] == [run_tests.sys.executable, "-m", "pytest"] for command in (parallel, serial))
    assert all(check is False for _command, check, _timeout in runner.calls)
    assert [timeout for _command, _check, timeout in runner.calls] == [1200, 1200]


def test_network_lane_is_last_and_single_process() -> None:
    runner = RecordingRunner()

    assert run_tests.main(["--network"], runner) == 0

    commands = [command for command, _check, _timeout in runner.calls]
    assert [_marker(command) for command in commands] == [
        "not network and not serial",
        "serial and not network",
        "network",
    ]
    assert "-n" not in commands[-1]
    assert [timeout for _command, _check, timeout in runner.calls] == [1200, 1200, 1800]


def test_first_failing_lane_short_circuits_and_preserves_exit_code() -> None:
    runner = RecordingRunner([17, 0])

    assert run_tests.main(["--network"], runner) == 17
    assert len(runner.calls) == 1


def test_serial_failure_prevents_network_lane() -> None:
    runner = RecordingRunner([0, 9, 0])

    assert run_tests.main(["--network"], runner) == 9
    assert [_marker(command) for command, _check, _timeout in runner.calls] == [
        "not network and not serial",
        "serial and not network",
    ]


def test_help_and_invalid_arguments_do_not_start_pytest(capsys) -> None:
    runner = RecordingRunner()

    assert run_tests.main(["--help"], runner) == 0
    help_output = capsys.readouterr()
    assert run_tests.USAGE in help_output.out

    assert run_tests.main(["--unknown"], runner) == 2
    invalid_output = capsys.readouterr()
    assert "Unknown argument: --unknown" in invalid_output.err
    assert run_tests.USAGE in invalid_output.err
    assert runner.calls == []


def test_parallel_timeout_returns_124_reports_context_and_stops(capsys) -> None:
    runner = RecordingRunner(timeout_on_call=1)

    assert run_tests.main(["--network"], runner) == 124

    assert len(runner.calls) == 1
    command, check, timeout = runner.calls[0]
    assert check is False
    assert timeout == 1200
    error = capsys.readouterr().err
    assert "lane=parallel" in error
    assert "timeout=1200s" in error
    assert f"command={subprocess.list2cmdline(command)}" in error
    assert "origin=lane-watchdog" in error


def test_serial_timeout_prevents_network_lane(capsys) -> None:
    runner = RecordingRunner([0], timeout_on_call=2)

    assert run_tests.main(["--network"], runner) == 124

    assert [_marker(command) for command, _check, _timeout in runner.calls] == [
        "not network and not serial",
        "serial and not network",
    ]
    assert "lane=serial" in capsys.readouterr().err


def test_network_timeout_uses_30_minutes_after_default_lanes(capsys) -> None:
    runner = RecordingRunner([0, 0], timeout_on_call=3)

    assert run_tests.main(["--network"], runner) == 124

    assert [timeout for _command, _check, timeout in runner.calls] == [1200, 1200, 1800]
    error = capsys.readouterr().err
    assert "lane=network" in error
    assert "timeout=1800s" in error
    assert "origin=lane-watchdog" in error


def test_pytest_124_is_preserved_and_identified(capsys) -> None:
    runner = RecordingRunner([124])

    assert run_tests.main([], runner) == 124

    assert "lane=parallel origin=pytest exit_code=124" in capsys.readouterr().err


def test_windows_taskkill_failure_falls_back_to_controller(monkeypatch) -> None:
    class Process:
        pid = 123

        def __init__(self) -> None:
            self.killed = False
            self.waited = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout=None) -> int:
            self.waited = True
            return 0

    process = Process()
    monkeypatch.setattr(run_tests.sys, "platform", "win32")
    monkeypatch.setattr(
        run_tests.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=5, stderr="Access is denied."
        ),
    )

    diagnostic = run_tests._terminate_process_tree(process)

    assert process.killed
    assert process.waited
    assert "taskkill failed with exit code 5" in diagnostic
    assert "descendant cleanup could not be guaranteed" in diagnostic


def test_windows_cleanup_collects_kill_and_wait_exceptions(monkeypatch) -> None:
    class Process:
        pid = 123

        def kill(self) -> None:
            raise PermissionError("kill denied")

        def wait(self, timeout=None) -> int:
            raise OSError("wait failed")

    monkeypatch.setattr(run_tests.sys, "platform", "win32")

    def fail_taskkill(*args, **kwargs):
        raise OSError("taskkill unavailable")

    monkeypatch.setattr(run_tests.subprocess, "run", fail_taskkill)

    diagnostic = run_tests._terminate_process_tree(Process())

    assert "taskkill failed: taskkill unavailable" in diagnostic
    assert "controller kill failed: kill denied" in diagnostic
    assert "controller wait failed: wait failed" in diagnostic


def test_posix_killpg_exception_falls_back_without_raising(monkeypatch) -> None:
    class Process:
        pid = 123

        def __init__(self) -> None:
            self.killed = False
            self.waited = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout=None) -> int:
            self.waited = True
            return 0

    process = Process()
    monkeypatch.setattr(run_tests.sys, "platform", "linux")

    def fail_killpg(*args, **kwargs):
        raise PermissionError("group kill denied")

    monkeypatch.setattr(run_tests.os, "killpg", fail_killpg, raising=False)

    diagnostic = run_tests._terminate_process_tree(process)

    assert process.killed
    assert process.waited
    assert "process-group SIGTERM failed: group kill denied" in diagnostic
    assert "descendant cleanup could not be guaranteed" in diagnostic


@pytest.mark.serial
@pytest.mark.skipif(sys.platform != "win32", reason="Windows process-tree integration")
def test_windows_watchdog_terminates_controller_and_child(tmp_path) -> None:
    child_pid_path = tmp_path / "child.pid"
    controller_code = """
import subprocess
import sys
import time

child_code = "import os, sys, time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii'); time.sleep(30)"
# The Windows venv python.exe can be a launcher whose PID may exit before
# taskkill visits it after the interpreter child exits. Record the sleeping
# interpreter PID so the handle below verifies the actual descendant.
child = subprocess.Popen([sys.executable, "-c", child_code, sys.argv[1]])
time.sleep(30)
"""
    controller = subprocess.Popen(
        [run_tests.sys.executable, "-c", controller_code, str(child_pid_path)],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_handle = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                child_pid = int(child_pid_path.read_text(encoding="ascii"))
                break
            except (FileNotFoundError, OSError, ValueError):
                if controller.poll() is not None:
                    pytest.fail(f"controller exited before publishing child PID: {controller.returncode}")
                time.sleep(0.05)
        else:
            pytest.fail("controller did not publish child PID within 10 seconds")

        child_handle = _open_process_handle(child_pid)
        assert not _wait_for_process_handle(child_handle, 0), "child exited before watchdog cleanup"

        cleanup_diagnostic = run_tests._terminate_process_tree(controller)
        controller.wait(timeout=10)
        assert _wait_for_process_handle(child_handle, 10_000), (
            "child survived watchdog cleanup; "
            f"diagnostic={cleanup_diagnostic!r}"
        )
    finally:
        if controller.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(controller.pid), "/T", "/F"],
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                controller.kill()
            try:
                controller.wait(timeout=5)
            except subprocess.TimeoutExpired:
                controller.kill()
        if child_handle is None:
            try:
                child_handle = _open_process_handle(
                    int(child_pid_path.read_text(encoding="ascii"))
                )
            except (FileNotFoundError, OSError, ValueError):
                pass
        if child_handle is not None:
            if not _wait_for_process_handle(child_handle, 0):
                _terminate_process_handle(child_handle)
                _wait_for_process_handle(child_handle, 5_000)
            _close_process_handle(child_handle)
