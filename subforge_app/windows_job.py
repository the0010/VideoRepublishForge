"""Application-level Windows Job Object ownership."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes


_IS_WINDOWS = sys.platform == "win32"
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_HANDLE_FLAG_INHERIT = 0x00000001


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    )


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class WindowsJobError(RuntimeError):
    """Raised when LinguaForge cannot establish its process-tree owner."""


_job_handle: int | None = None


def _configure_kernel32(kernel32) -> None:
    kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetHandleInformation.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = ()
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = (
        wintypes.HANDLE,
        wintypes.HANDLE,
    )
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL


def _failure(action: str, error_code: int) -> WindowsJobError:
    try:
        detail = ctypes.FormatError(error_code).strip()
    except OSError:
        detail = "无法取得 Windows 错误说明"
    return WindowsJobError(
        f"无法{action}（Windows 错误 {error_code}: {detail}）。"
        "为避免后台下载或转录进程失去宿主管理，VideoRepublishForge 未启动。"
    )


def _create_windows_job_owner(process_handle=None) -> int:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_kernel32(kernel32)
    except (AttributeError, OSError) as exc:
        raise WindowsJobError(
            f"无法加载 Windows Job Object 支持：{exc}。"
            "为避免后台下载或转录进程失去宿主管理，VideoRepublishForge 未启动。"
        ) from exc

    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise _failure("创建 Windows Job Object", ctypes.get_last_error())

    def require(result, action: str) -> None:
        if result:
            return
        error_code = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise _failure(action, error_code)

    require(
        kernel32.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, 0),
        "将 Windows Job Object 句柄设为不可继承",
    )

    limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    require(
        kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ),
        "启用 Windows Job Object 的进程树随宿主退出终止策略",
    )
    require(
        kernel32.AssignProcessToJobObject(
            handle, kernel32.GetCurrentProcess() if process_handle is None else process_handle
        ),
        "将 VideoRepublishForge 加入 Windows Job Object",
    )
    return handle


class WindowsChildJob:
    """Own one child tree, including descendants surviving their CLI parent."""

    def __init__(self, process) -> None:
        self.handle = _create_windows_job_owner(int(process._handle)) if _IS_WINDOWS else None

    def close(self) -> None:
        if self.handle is not None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _configure_kernel32(kernel32)
            kernel32.CloseHandle(self.handle)
            self.handle = None


class WindowsPidJob:
    """Own a gated speech supervisor and wait for all its descendants to exit."""

    def __init__(self, pid: int) -> None:
        self.handle = None
        if not _IS_WINDOWS:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_kernel32(kernel32)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        process = kernel32.OpenProcess(0x0100 | 0x0001 | 0x0400, False, pid)
        if not process:
            raise WindowsJobError(f"无法管理语音进程（Windows 错误 {ctypes.get_last_error()}），语音任务未启动。")
        try:
            try:
                self.handle = _create_windows_job_owner(process)
            except WindowsJobError as error:
                raise WindowsJobError("无法建立语音进程树管理，语音任务未启动。请检查 Windows 权限后重试。") from error
        finally:
            kernel32.CloseHandle(process)

    def terminate_and_wait(self) -> None:
        if self.handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _configure_kernel32(kernel32)
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID)
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL

        class Accounting(ctypes.Structure):
            _fields_ = (("user", ctypes.c_longlong), ("kernel", ctypes.c_longlong),
                        ("period_user", ctypes.c_longlong), ("period_kernel", ctypes.c_longlong),
                        ("faults", wintypes.DWORD), ("total", wintypes.DWORD),
                        ("active", wintypes.DWORD), ("terminated", wintypes.DWORD))

        # Called only on the lease-owning background thread. Keep leases held
        # if the OS cannot confirm exit; never unlock an in-use component.
        while True:
            kernel32.TerminateJobObject(self.handle, 3)
            info = Accounting()
            if kernel32.QueryInformationJobObject(self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None) and info.active == 0:
                break
            time.sleep(0.05)
        kernel32.CloseHandle(self.handle)
        self.handle = None


def enable_windows_job() -> None:
    """Own all descendant processes until the LinguaForge process exits."""
    global _job_handle

    if not _IS_WINDOWS or _job_handle is not None:
        return
    _job_handle = _create_windows_job_owner()
