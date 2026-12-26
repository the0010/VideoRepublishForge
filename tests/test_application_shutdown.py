from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from PyQt5 import sip
from PyQt5.QtWidgets import QMainWindow


@pytest.mark.serial
def test_main_destroys_window_before_qapplication_cleanup(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    logs_dir = tmp_path / "logs"
    script = textwrap.dedent(
        """\
        import os
        import sys
        from pathlib import Path

        from PyQt5.QtCore import QObject, QTimer
        from PyQt5.QtWidgets import QApplication, QMainWindow
        from subforge_app import logging_setup
        import subforge_app.crash_report as crash_report

        logs_dir = Path(sys.argv[1])
        logs_dir.mkdir(parents=True, exist_ok=True)
        logging_setup.LOG_DIR = logs_dir
        logging_setup.LOG_PATH = logs_dir / "subforge.log"
        crash_report.LOG_DIR = logs_dir
        crash_report.CRASH_LOG_PATH = logs_dir / "crash.log"

        import main

        kept = []
        destroyed_callbacks = []

        def on_destroyed(*_args):
            destroyed_callbacks.append(True)
            kept.extend(QObject(QApplication.instance()) for _ in range(25000))

        class SyntheticWindow(QMainWindow):
            def __init__(self, **kwargs):
                super().__init__()
                kept.append(self)
                self.destroyed.connect(on_destroyed)
                QTimer.singleShot(0, self.close)

        main.MainWindow = SyntheticWindow
        real_guard_class = main.SingleInstanceGuard

        def unique_guard_factory(*, parent=None):
            return real_guard_class(
                name=f"LinguaForgeShutdown-{os.getpid()}", parent=parent
            )

        main.SingleInstanceGuard = unique_guard_factory
        main._run_startup_maintenance = lambda: None
        main.apply_fluent_theme = lambda *args, **kwargs: None
        main._load_theme_pref = lambda: None
        main.load_user_settings = lambda: {}
        main.enable_windows_job = lambda: None
        main.crash_report.start_stall_watchdog = lambda _app: None
        main.performance_trace.start_gui_heartbeat = lambda _app: None

        result = main.main()
        assert result == 0
        assert destroyed_callbacks
        assert QApplication.instance() is None
        print("shutdown-ok")
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(logs_dir)],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=35,
    )

    assert completed.returncode == 0, (
        "shutdown subprocess exited with "
        f"{completed.returncode} (0x{completed.returncode & 0xFFFFFFFF:08X})\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    assert "shutdown-ok" in completed.stdout


class _ActivationSignal:
    def connect(self, _callback) -> None:
        pass


class _SingleInstanceGuardStub:
    def __init__(self, *, parent=None) -> None:
        self.activation_requested = _ActivationSignal()

    def acquire(self) -> bool:
        return True


def _prepare_desktop_runner(monkeypatch, tmp_path: Path, qapp):
    import main

    windows = []

    class HiddenMainWindow(QMainWindow):
        def __init__(self, **kwargs):
            super().__init__()
            windows.append(self)

        def show(self) -> None:
            pass

    monkeypatch.setattr(main, "MainWindow", HiddenMainWindow)
    monkeypatch.setattr(main, "SingleInstanceGuard", _SingleInstanceGuardStub)
    monkeypatch.setattr(main, "_APP_ICON_PATH", tmp_path / "missing-icon.ico")
    monkeypatch.setattr(main, "_run_startup_maintenance", lambda: None)
    monkeypatch.setattr(main, "apply_fluent_theme", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "_load_theme_pref", lambda: None)
    monkeypatch.setattr(main, "load_user_settings", lambda: {})
    monkeypatch.setattr(main.crash_report, "start_stall_watchdog", lambda _app: None)
    monkeypatch.setattr(
        main.performance_trace, "start_gui_heartbeat", lambda _app: None
    )
    return main, windows


def test_desktop_runner_preserves_exit_code_and_cleanup_order(
    qapp, monkeypatch, tmp_path: Path
) -> None:
    main, windows = _prepare_desktop_runner(monkeypatch, tmp_path, qapp)
    cleanup_order = []
    monkeypatch.setattr(qapp, "exec", lambda: 17)
    monkeypatch.setattr(
        main.performance_trace,
        "shutdown",
        lambda: cleanup_order.append("performance_trace.shutdown"),
    )
    monkeypatch.setattr(
        main.crash_report,
        "stop_stall_watchdog",
        lambda: cleanup_order.append("crash_report.stop_stall_watchdog"),
    )

    result = main._run_desktop_application(qapp)

    assert result == 17
    assert cleanup_order == [
        "performance_trace.shutdown",
        "crash_report.stop_stall_watchdog",
    ]
    assert len(windows) == 1
    assert sip.isdeleted(windows[0])
    assert not sip.isdeleted(qapp)


def test_desktop_runner_requests_ready_display_before_starting_event_loop(
    qapp, monkeypatch, tmp_path: Path,
) -> None:
    main, windows = _prepare_desktop_runner(monkeypatch, tmp_path, qapp)
    calls = []
    monkeypatch.setattr(main.MainWindow, "show_when_ready", lambda self: calls.append("ready"), raising=False)
    monkeypatch.setattr(qapp, "exec", lambda: (calls.append("event_loop"), 0)[1])
    monkeypatch.setattr(main.performance_trace, "shutdown", lambda: None)
    monkeypatch.setattr(main.crash_report, "stop_stall_watchdog", lambda: None)

    assert main._run_desktop_application(qapp) == 0
    assert calls == ["ready", "event_loop"]
    assert sip.isdeleted(windows[0])


def test_desktop_runner_skips_redeleting_an_already_deleted_window(
    qapp, monkeypatch, tmp_path: Path
) -> None:
    main, windows = _prepare_desktop_runner(monkeypatch, tmp_path, qapp)
    monkeypatch.setattr(qapp, "exec", lambda: (sip.delete(windows[0]), 23)[1])
    monkeypatch.setattr(main.performance_trace, "shutdown", lambda: None)
    monkeypatch.setattr(main.crash_report, "stop_stall_watchdog", lambda: None)

    result = main._run_desktop_application(qapp)

    assert result == 23
    assert sip.isdeleted(windows[0])
    assert not sip.isdeleted(qapp)


@pytest.mark.parametrize(
    "failing_cleanup",
    ["performance_trace.shutdown", "crash_report.stop_stall_watchdog"],
)
def test_desktop_runner_deletes_window_when_cleanup_raises(
    qapp, monkeypatch, tmp_path: Path, failing_cleanup: str
) -> None:
    main, windows = _prepare_desktop_runner(monkeypatch, tmp_path, qapp)
    cleanup_order = []
    monkeypatch.setattr(qapp, "exec", lambda: 0)

    def shutdown() -> None:
        cleanup_order.append("performance_trace.shutdown")
        if failing_cleanup == "performance_trace.shutdown":
            raise RuntimeError(failing_cleanup)

    def stop_stall_watchdog() -> None:
        cleanup_order.append("crash_report.stop_stall_watchdog")
        if failing_cleanup == "crash_report.stop_stall_watchdog":
            raise RuntimeError(failing_cleanup)

    monkeypatch.setattr(main.performance_trace, "shutdown", shutdown)
    monkeypatch.setattr(main.crash_report, "stop_stall_watchdog", stop_stall_watchdog)

    with pytest.raises(RuntimeError, match=failing_cleanup):
        main._run_desktop_application(qapp)

    assert cleanup_order == [
        "performance_trace.shutdown",
        "crash_report.stop_stall_watchdog",
    ]
    assert len(windows) == 1
    assert sip.isdeleted(windows[0])
    assert not sip.isdeleted(qapp)
