"""QtCore-only owner of one opt-in WinUI process.

Two entries share one transport: ``run_synthetic_host`` (in-memory synthetic data,
no production startup) and ``run_production_host`` (real user data after the normal
start-up maintenance). QProcess signals route all application calls on the host
event-loop thread. No transport callback constructs a widget.
"""

from __future__ import annotations

import logging
import sys
import uuid
from pathlib import Path
from typing import Any

from PyQt5.QtCore import QCoreApplication, QObject, QProcess, QTimer, pyqtSignal

from subforge_app.frontend_bridge.protocol import (
    JsonlDecoder,
    ProtocolError,
    RequestRouter,
    encode_message,
    make_message,
    negotiate_hello,
)
from subforge_app.frontend_bridge.flow_control import EventOutbox


logger = logging.getLogger(__name__)
MAX_QUEUED_BYTES = 4 * 1024 * 1024
HANDSHAKE_TIMEOUT_MS = 10_000
STOP_TIMEOUT_MS = 3_000
STDERR_TAIL_BYTES = 2048

# Well-known Windows exit codes for a native child that died abnormally.
_EXIT_CODE_LABELS = {
    0xC0000005: "access violation",
    0xC0000374: "heap corruption",
    0xC0000409: "stack buffer overrun",
    0xC0000135: "dll not found",
    0xC0000139: "entry point not found",
    0xC0000142: "dll initialization failed",
    0xC000013A: "terminated by control-c/close",
    0xE0434352: "unhandled .NET exception",
}


def format_exit_code(code: int) -> str:
    """Return the exit code as unsigned hex, with a label for well-known codes."""
    value = code & 0xFFFFFFFF
    label = _EXIT_CODE_LABELS.get(value)
    return f"0x{value:08X}" + (f" ({label})" if label else "")


def sanitize_stderr_tail(data: bytes, limit: int = STDERR_TAIL_BYTES) -> str:
    """Bounded printable single-line form of the child's last stderr bytes."""
    text = bytes(data[-limit:]).decode("utf-8", "replace").strip()
    text = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    return "".join(ch if ch.isprintable() else "?" for ch in text)


class SyntheticFrontendHost(QObject):
    """A bounded transport with deterministic shutdown of its own child only."""

    finished = pyqtSignal(int)

    def __init__(self, executable: Path, service: Any, *, session_id: str | None = None,
                 arguments: list[str] | None = None, parent: QObject | None = None):
        super().__init__(parent)
        self.session_id = session_id or uuid.uuid4().hex
        self.service = service
        #: Reported to the front end in ``hello``; the production service sets it False.
        self.synthetic = bool(getattr(service, "synthetic", True))
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.SeparateChannels)
        self.process.setProgram(str(executable))
        self.process.setWorkingDirectory(str(executable.parent))
        self.process.setArguments([*(arguments or []), "--bridge-session", self.session_id])
        self.decoder = JsonlDecoder()
        self.outbox = EventOutbox(self.session_id)
        self.router = RequestRouter(
            self.session_id,
            {**service.methods, "app.activate": self._activate},
            side_effect_methods=service.side_effect_methods,
            cache_size=4096,
        )
        self.handshake_complete = False
        self.bootstrapped = False
        self.exit_code = 0
        self.failure_code: str | None = None
        self._completed = False
        self._stopping = False
        self._stderr_bytes = 0
        self._stderr_tail = bytearray()
        self._child_crashed = False
        self.exit_summary: str | None = None
        self.stderr_tail_text = ""
        self._close_allowed = False
        self._event_timer = QTimer(self)
        self._event_timer.setInterval(100)
        self._event_timer.timeout.connect(self._tick)
        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.timeout.connect(lambda: self.fail("handshake_timeout"))
        self._kill_timer = QTimer(self)
        self._kill_timer.setSingleShot(True)
        self._kill_timer.timeout.connect(self.process.kill)
        self.process.started.connect(self._started)
        self.process.readyReadStandardOutput.connect(self._read_output)
        self.process.readyReadStandardError.connect(self._read_error)
        self.process.finished.connect(self._process_finished)
        self.process.errorOccurred.connect(self._process_error)

    def start(self) -> None:
        self.process.start()

    def _hello(self) -> dict:
        return {
            "type": "hello", "protocol_major": 1, "protocol_minor": 0,
            "session_id": self.session_id,
            "payload": {"application": "VideoRepublishForge", "synthetic": self.synthetic,
                        "app_version": "0.1.0", "default_page_rows": 200,
                        "capabilities": list(self.router.handlers), "max_frame_bytes": 1024 * 1024},
        }

    def _started(self) -> None:
        if self._send(self._hello()):
            self._handshake_timer.start(HANDSHAKE_TIMEOUT_MS)

    def _send(self, message: dict) -> bool:
        if self._stopping:
            return False
        try:
            frame = encode_message(message)
        except ProtocolError:
            self.fail("invalid_outbound_frame")
            return False
        if self.process.bytesToWrite() + len(frame) > MAX_QUEUED_BYTES:
            self.fail("output_backpressure")
            return False
        if self.process.write(frame) != len(frame):
            self.fail("output_closed")
            return False
        return True

    def _read_output(self) -> None:
        if self._stopping:
            self.process.readAllStandardOutput()
            return
        try:
            data = bytes(self.process.readAllStandardOutput())
            for message in self.decoder.feed(data):
                self.handle_message(message)
                if self._stopping:
                    break
        except ProtocolError as error:
            self.fail(error.code)
        except Exception:
            # Do not log payloads, paths, settings or exception strings here.
            self.fail("host_dispatch_failed")

    def handle_message(self, message: dict) -> None:
        if not self.handshake_complete:
            if message.get("type") != "hello" or message.get("session_id") != self.session_id:
                raise ProtocolError("handshake_required", "请先完成本次会话握手。")
            if message.get("protocol_major") != 1:
                raise ProtocolError("version_mismatch", "前后端协议版本不兼容。")
            negotiated = negotiate_hello(message, self.session_id, self.router.handlers)
            if "app.bootstrap" not in negotiated["payload"]["capabilities"]:
                raise ProtocolError("missing_capability", "前端不支持初始快照。")
            frame_limit = message["payload"].get("max_frame_bytes")
            if type(frame_limit) is not int or frame_limit < 1024 * 1024:
                raise ProtocolError("unsupported_limit", "前端不支持本版消息上限。")
            self.handshake_complete = True
            self._handshake_timer.stop()
            self._event_timer.start()
            return
        if message.get("type") != "request":
            raise ProtocolError("unexpected_message", "宿主只接受请求消息。")
        if message.get("session_id") != self.session_id:
            raise ProtocolError("invalid_session", "请求会话不匹配。")
        if not self.bootstrapped and message.get("method") not in {"app.bootstrap", "app.request_close", "app.activate"}:
            # This response never invokes a service or reserves a side effect.
            identities = {"operation_id": message["operation_id"]} if "operation_id" in message else {}
            self._send(make_message("response", self.session_id,
                request_id=message["request_id"], ok=False,
                error=ProtocolError("bootstrap_required", "请先取得初始快照。").to_dict(), **identities))
            return
        response = self.router.handle(message)
        if message.get("method") == "app.bootstrap" and response.get("ok"):
            self.bootstrapped = True
        if response.get("ok") and message.get("method") in {"app.request_close", "app.close_action"}:
            self._close_allowed = bool(response.get("payload", {}).get("can_exit"))
        self._send(response)

    def _tick(self) -> None:
        if self._stopping:
            return
        try:
            for event in self.service.tick():
                payload = event["payload"]
                terminal = payload.get("state") in {"completed", "cancelled", "failed"}
                identity = {key: event[key] for key in ("task_id", "run_id", "document_id", "revision") if key in event}
                stream = (f"{event['task_id']}:{event['run_id']}" if "task_id" in event and "run_id" in event
                          else str(event.get("document_id") or "app"))
                # A domain may mark an event replaceable with ``"critical": False``;
                # progress-style events default to replaceable, everything else never drops.
                critical = event.get("critical", event["event"] not in {"tasks.progress", "documents.progress"})
                self.outbox.publish(event["event"], stream, payload,
                                    critical=critical, terminal=terminal, **identity)
                if event["event"] == "app.shutdown":
                    self._close_allowed = bool(payload.get("can_exit"))
            self._drain_events()
        except ProtocolError as error:
            self.fail(error.code)
        except Exception:
            self.fail("host_tick_failed")

    def _drain_events(self) -> None:
        # A bounded turn preserves request processing and cancellation under load.
        for _ in range(64):
            event = self.outbox.pop()
            if event is None or not self._send(event):
                break

    def _activate(self, payload: dict) -> dict:
        self.activate()
        return {"accepted": True}

    def activate(self) -> None:
        if self.handshake_complete and not self._stopping:
            try:
                self.outbox.publish("app.activation_requested", "app.activation", {})
                self._drain_events()
            except ProtocolError as error:
                self.fail(error.code)

    def _read_error(self) -> None:
        # Drain stderr even after its diagnostic budget is exhausted. Only a
        # bounded tail is kept, and it is logged only when the child exits
        # abnormally; it is never sent through the protocol.
        data = bytes(self.process.readAllStandardError())
        self._stderr_bytes += len(data)
        self._stderr_tail = (self._stderr_tail + data)[-STDERR_TAIL_BYTES:]
        if self._stderr_bytes > MAX_QUEUED_BYTES:
            self.fail("stderr_limit")

    def fail(self, code: str) -> None:
        if self._completed or self._stopping:
            return
        self.failure_code = code
        self.exit_code = 1
        logger.error("WinUI host stopped: %s", code)
        self.stop()

    def stop(self) -> None:
        if self._stopping or self._completed:
            return
        self._stopping = True
        self._handshake_timer.stop()
        self._event_timer.stop()
        self.service.disconnect()
        self.process.closeWriteChannel()
        if self.process.state() == QProcess.NotRunning:
            self._complete()
        else:
            self.process.terminate()
            self._kill_timer.start(STOP_TIMEOUT_MS)

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.FailedToStart:
            self.failure_code = "frontend_start_failed"
            self.exit_code = 1
            self._complete()
        elif error in {QProcess.Crashed, QProcess.ReadError, QProcess.WriteError}:
            self._child_crashed = self._child_crashed or error == QProcess.Crashed
            self.fail("frontend_process_error")

    def _process_finished(self, code: int, status: QProcess.ExitStatus) -> None:
        self._handshake_timer.stop()
        self._kill_timer.stop()
        self._record_exit(code, status)
        if not self._stopping:
            self._read_output()
            self._read_error()
            try:
                self.decoder.finish()
            except ProtocolError:
                self.failure_code = "truncated_frame"
                self.exit_code = 1
            if not self.handshake_complete or not self._close_allowed or status != QProcess.NormalExit or code:
                self.failure_code = self.failure_code or "unexpected_frontend_exit"
                self.exit_code = 1
        self._complete()

    def _record_exit(self, code: int, status: QProcess.ExitStatus) -> None:
        """Keep the exit code and stderr tail of an abnormal child exit."""
        try:
            self._read_error()
        except Exception:
            pass
        if status == QProcess.NormalExit and not code:
            return
        self.exit_summary = f"exit_code={format_exit_code(code)} status={'CrashExit' if status == QProcess.CrashExit else 'NormalExit'}"
        self.stderr_tail_text = sanitize_stderr_tail(bytes(self._stderr_tail))
        # A termination requested by this host is expected; a crash never is.
        requested = self._stopping and not self._child_crashed
        logger.log(
            logging.INFO if requested else logging.ERROR,
            "WinUI frontend exited abnormally: %s host_stop=%s failure=%s stderr_tail=%r",
            self.exit_summary, requested, self.failure_code, self.stderr_tail_text,
        )

    def _complete(self) -> None:
        if self._completed:
            return
        self._completed = True
        self.service.disconnect()
        self._handshake_timer.stop()
        self._event_timer.stop()
        self._kill_timer.stop()
        self.finished.emit(self.exit_code)


def run_synthetic_host(*, executable: Path | None = None) -> int:
    from subforge_app.application.service import SyntheticApplicationService
    from subforge_app.local_data_paths import (
        find_frontend_winui_executable, frontend_winui_development_executable,
    )
    from subforge_app.single_instance import SingleInstanceError, SingleInstanceGuard
    from subforge_app.windows_job import WindowsJobError, enable_windows_job

    path = executable or find_frontend_winui_executable() or frontend_winui_development_executable()
    if not path.is_absolute() or not path.is_file() or path.suffix.lower() != ".exe":
        print(
            "WinUI 开发程序不存在。请先运行 frontend\\winui\\build.ps1 -Task Build -SelfContained，"
            "或指定 --winui-executable 的完整 EXE 路径。\n"
            "日常启动：.\\.venv\\Scripts\\python.exe main.py --frontend qt",
            file=sys.stderr,
        )
        return 2
    from subforge_app import crash_report, logging_setup

    logging_setup.configure_logging()
    crash_report.install()
    try:
        enable_windows_job()
    except WindowsJobError as error:
        print(str(error), file=sys.stderr)
        return 1
    app = QCoreApplication([sys.argv[0]])
    app.setApplicationName("VideoRepublishForge")
    guard = SingleInstanceGuard(parent=app)
    try:
        if not guard.acquire():
            return 0
    except SingleInstanceError as error:
        print(str(error), file=sys.stderr)
        return 1
    host = SyntheticFrontendHost(path, SyntheticApplicationService(), parent=app)
    guard.activation_requested.connect(host.activate)
    host.finished.connect(app.exit)
    app.aboutToQuit.connect(host.stop)
    host.start()
    try:
        result = app.exec()
        if host.failure_code:
            detail = f"（{host.exit_summary}）" if host.exit_summary else ""
            print(f"WinUI 实验连接已结束{detail}，请用 main.py --frontend qt 返回现行界面。", file=sys.stderr)
        return result
    finally:
        host.stop()
        if host.process.state() != QProcess.NotRunning:
            host.process.kill()
            host.process.waitForFinished(STOP_TIMEOUT_MS)
        guard.close()


FrontendHost = SyntheticFrontendHost

_MISSING_EXECUTABLE_HELP = (
    "找不到已构建的 WinUI 前端程序（local_data\\build\\winui 下的 VideoRepublishForge.Frontend.exe）。\n"
    "请先构建：  powershell -File frontend\\winui\\build.ps1 -Task Build\n"
    "（可加 -Configuration Release；也可用 --winui-executable 指定完整 EXE 路径。）\n"
    "日常使用请改用 Qt 前端：  .\\.venv\\Scripts\\python.exe main.py"
)


def resolve_frontend_executable(executable: Path | None) -> Path | None:
    from subforge_app.local_data_paths import find_frontend_winui_executable

    path = executable if executable is not None else find_frontend_winui_executable()
    if path is None or not path.is_absolute() or not path.is_file() or path.suffix.lower() != ".exe":
        return None
    return path


def run_production_host(*, executable: Path | None = None, service_factory: Any = None) -> int:
    """Run the WinUI front end against the user's real data (QtCore host, no Widgets).

    Order: executable lookup, logging/crash hooks, Windows Job, QCoreApplication,
    single-instance ownership, THEN start-up maintenance (user data migration, component
    maintenance), THEN the application service and its state restore.
    """
    from subforge_app.single_instance import SingleInstanceError, SingleInstanceGuard
    from subforge_app.windows_job import WindowsJobError, enable_windows_job

    path = resolve_frontend_executable(executable)
    if path is None:
        print(_MISSING_EXECUTABLE_HELP, file=sys.stderr)
        return 2
    from subforge_app import crash_report, logging_setup

    logging_setup.configure_logging()
    crash_report.install()
    try:
        enable_windows_job()
    except WindowsJobError as error:
        print(str(error), file=sys.stderr)
        return 1
    app = QCoreApplication([sys.argv[0]])
    app.setApplicationName("VideoRepublishForge")
    guard = SingleInstanceGuard(parent=app)
    try:
        if not guard.acquire():
            return 0
    except SingleInstanceError as error:
        print(str(error), file=sys.stderr)
        return 1
    service = None
    host = None
    try:
        from subforge_app.startup_maintenance import run_startup_maintenance_steps

        run_startup_maintenance_steps()
        if service_factory is None:
            from subforge_app.application.production import ProductionApplicationService

            service_factory = ProductionApplicationService
        service = service_factory()
        service.restore_state()
        background = getattr(service, "start_background_checks", None)
        if callable(background):
            background()
        host = SyntheticFrontendHost(path, service, parent=app)
        guard.activation_requested.connect(host.activate)
        host.finished.connect(app.exit)
        app.aboutToQuit.connect(host.stop)
        host.start()
        result = app.exec()
        if host.failure_code:
            detail = f"（{host.exit_summary}）" if host.exit_summary else ""
            print(f"WinUI 前端连接已结束{detail}，可用 main.py（Qt 前端）继续使用。", file=sys.stderr)
        return result
    finally:
        if host is not None:
            host.stop()
            if host.process.state() != QProcess.NotRunning:
                host.process.kill()
                host.process.waitForFinished(STOP_TIMEOUT_MS)
        if service is not None:
            try:
                service.close()
            except Exception:
                logger.exception("WinUI 宿主清理失败")
        guard.close()
