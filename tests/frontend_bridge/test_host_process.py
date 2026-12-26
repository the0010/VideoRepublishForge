"""Synthetic process integration; never acquires the product instance guard."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest
from PyQt5.QtCore import QProcess

import subforge_app.frontend_bridge.host_process as host_module
from subforge_app.frontend_bridge.host_process import SyntheticFrontendHost
from subforge_app.frontend_bridge.protocol import ProtocolError, make_message


PROJECT_ROOT = Path(__file__).resolve().parents[2]

# The helper is deliberately independent from the Python codec. This exercises
# real byte pipes rather than serializing and parsing with the same functions.
CHILD_HELPER = r'''
import json
from pathlib import Path
import sys
import time

mode, result_path = sys.argv[1:3]
session = sys.argv[sys.argv.index("--bridge-session") + 1]
common = {"protocol_major": 1, "protocol_minor": 0, "session_id": session}
host_hello = json.loads(sys.stdin.buffer.readline())
assert host_hello["type"] == "hello" and host_hello["session_id"] == session

def send(value, fragmented=False):
    frame = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if fragmented:
        # The three writes cross JSON and multibyte UTF-8 boundaries.
        split = frame.find("中".encode("utf-8")) + 1
        if split < 1:
            split = len(frame) // 2
        for part in (frame[:1], frame[1:split], frame[split:]):
            sys.stdout.buffer.write(part)
            sys.stdout.buffer.flush()
            time.sleep(0.002)
    else:
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()

def request(identity, method, payload, operation=None):
    frame = dict(common, type="request", request_id=identity, method=method, payload=payload)
    if operation is not None:
        frame["operation_id"] = operation
    send(frame, fragmented=True)
    while True:
        response = json.loads(sys.stdin.buffer.readline())
        if response["type"] == "response":
            assert response["request_id"] == identity
            return response

if mode == "eof":
    raise SystemExit(0)
if mode == "partial":
    sys.stdout.buffer.write(b'{"type":')
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if mode == "invalid":
    sys.stdout.buffer.write(b'not-json\n')
    sys.stdout.buffer.flush()
    sys.stdin.buffer.read()
    raise SystemExit(0)
if mode == "before-hello":
    send(dict(common, type="request", request_id="early", method="app.bootstrap", payload={}))
    sys.stdin.buffer.read()
    raise SystemExit(0)
if mode == "stall":
    sys.stdin.buffer.read()
    raise SystemExit(0)

hello = dict(common, type="hello", payload={
    "capabilities": host_hello["payload"]["capabilities"],
    "max_frame_bytes": 1048576, "app_version": "independent-test-peer",
    "description": "中文握手\n多行测试",
})
if mode == "version":
    hello["protocol_major"] = 2
if mode == "wrong-session":
    hello["session_id"] = "different-session"
send(hello, fragmented=True)
if mode in {"version", "wrong-session"}:
    sys.stdin.buffer.read()
    raise SystemExit(0)

responses = []
if mode == "before-bootstrap":
    responses.append(request("early-edit", "documents.edit", {"value": "unapproved"}, "early-operation"))
responses.append(request("bootstrap", "app.bootstrap", {}))
responses.append(request("edit-1", "documents.edit", {"value": "中文第一行\n第二行字幕"}, "operation-1"))
# Reuse the logical operation with a new request identity; no double execution.
responses.append(request("edit-2", "documents.edit", {"value": "中文第一行\n第二行字幕"}, "operation-1"))
responses.append(request("close", "app.request_close", {}, "close-operation"))
Path(result_path).write_text(json.dumps({"hello": host_hello, "responses": responses}, ensure_ascii=False), encoding="utf-8")
assert responses[-1]["ok"] and responses[-1]["payload"]["can_exit"]
'''


class RecordingService:
    def __init__(self):
        self.edits = []
        self.methods = {
            "app.bootstrap": lambda payload: {"synthetic": True, "message": "中文快照\n第二行"},
            "documents.edit": self.edit,
            "app.request_close": lambda payload: {"can_exit": True},
        }
        self.side_effect_methods = {"documents.edit", "app.request_close"}

    def edit(self, payload):
        self.edits.append(dict(payload))
        return {"value": payload["value"], "revision": 1}

    def tick(self):
        return []

    def disconnect(self):
        pass


def make_child_host(tmp_path, mode):
    helper = tmp_path / "synthetic frontend helper.py"
    helper.write_text(CHILD_HELPER, encoding="utf-8")
    result = tmp_path / "pipe-result.json"
    service = RecordingService()
    host = SyntheticFrontendHost(
        Path(sys.executable), service, session_id="integration-session",
        arguments=["-I", "-S", str(helper), mode, str(result)],
    )
    return host, service, result


def cleanup(host):
    host.stop()
    if host.process.state() != QProcess.NotRunning:
        host.process.kill()
        assert host.process.waitForFinished(3000)


@pytest.mark.serial
@pytest.mark.parametrize("mode", ["normal", "before-bootstrap"])
def test_real_pipe_unicode_split_frames_dedup_and_normal_close(qtbot, tmp_path, mode):
    host, service, result_path = make_child_host(tmp_path, mode)
    try:
        with qtbot.waitSignal(host.finished, timeout=5000) as finished:
            host.start()
        assert finished.args == [0], host.failure_code
        assert host.failure_code is None
        assert host.handshake_complete and host.bootstrapped
        assert host.process.state() == QProcess.NotRunning
        assert service.edits == [{"value": "中文第一行\n第二行字幕"}]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        responses = result["responses"]
        if mode == "before-bootstrap":
            early = responses.pop(0)
            assert early["error"]["code"] == "bootstrap_required"
            assert early["operation_id"] == "early-operation"
        assert responses[0]["payload"]["message"] == "中文快照\n第二行"
        assert responses[1]["payload"] == responses[2]["payload"]
        assert responses[1]["request_id"] != responses[2]["request_id"]
        assert responses[3]["payload"]["can_exit"]
    finally:
        cleanup(host)


@pytest.mark.serial
@pytest.mark.parametrize("mode,expected", [
    ("before-hello", "handshake_required"),
    ("invalid", "invalid_json"),
    ("partial", "truncated_frame"),
    ("eof", "unexpected_frontend_exit"),
    ("version", "version_mismatch"),
    ("wrong-session", "handshake_required"),
])
def test_real_pipe_protocol_failure_stops_only_owned_child(qtbot, tmp_path, mode, expected):
    host, service, _ = make_child_host(tmp_path, mode)
    try:
        with qtbot.waitSignal(host.finished, timeout=5000) as finished:
            host.start()
        assert finished.args == [1]
        assert host.failure_code == expected
        assert host.process.state() == QProcess.NotRunning
        assert service.edits == []
    finally:
        cleanup(host)


@pytest.mark.serial
def test_real_child_handshake_deadline_cleans_up_without_wall_clock_race(qtbot, tmp_path):
    host, service, _ = make_child_host(tmp_path, "stall")
    try:
        with qtbot.waitSignal(host.process.started, timeout=5000):
            host.start()
        with qtbot.waitSignal(host.finished, timeout=5000) as finished:
            # Trigger the existing timer signal after process startup instead
            # of inventing a short machine-sensitive startup deadline.
            host._handshake_timer.timeout.emit()
        assert finished.args == [1]
        assert host.failure_code == "handshake_timeout"
        assert host.process.state() == QProcess.NotRunning
        assert service.edits == []
    finally:
        cleanup(host)


@pytest.mark.serial
def test_missing_frontend_reports_start_failure_and_emits_finished_once(qtbot, tmp_path):
    host = SyntheticFrontendHost(tmp_path / "missing frontend.exe", RecordingService())
    emissions = []
    host.finished.connect(emissions.append)
    try:
        with qtbot.waitSignal(host.finished, timeout=5000):
            host.start()
        host.stop()
        host.stop()
        assert emissions == [1]
        assert host.failure_code == "frontend_start_failed"
        assert host.process.state() == QProcess.NotRunning
    finally:
        cleanup(host)


class FakePipe:
    def __init__(self, *, pending=0, accept=True):
        self.pending = pending
        self.accept = accept
        self.writes = []
        self.closed = False

    def bytesToWrite(self):
        return self.pending

    def write(self, frame):
        self.writes.append(frame)
        return len(frame) if self.accept else -1

    def closeWriteChannel(self):
        self.closed = True

    def state(self):
        return QProcess.NotRunning


def test_output_backpressure_refuses_frame_before_any_write(qapp, monkeypatch, tmp_path):
    host = SyntheticFrontendHost(tmp_path / "not-started.exe", RecordingService())
    pipe = FakePipe(pending=host_module.MAX_QUEUED_BYTES)
    monkeypatch.setattr(host, "process", pipe)
    assert not host._send(host._hello())
    assert host.failure_code == "output_backpressure"
    assert host.exit_code == 1
    assert pipe.writes == [] and pipe.closed


def test_output_write_failure_is_explicit_and_idempotent(qapp, monkeypatch, tmp_path):
    host = SyntheticFrontendHost(tmp_path / "not-started.exe", RecordingService())
    pipe = FakePipe(accept=False)
    monkeypatch.setattr(host, "process", pipe)
    emissions = []
    host.finished.connect(emissions.append)
    assert not host._send(host._hello())
    assert host.failure_code == "output_closed"
    assert not host._send(host._hello())
    host.stop()
    assert emissions == [1]
    assert len(pipe.writes) == 1 and pipe.closed


def test_handshake_missing_capability_and_reduced_limit_never_enable_business(qapp, tmp_path):
    for payload, expected in [
        ({"capabilities": [], "max_frame_bytes": 1048576}, "missing_capability"),
        ({"capabilities": ["app.bootstrap"], "max_frame_bytes": True}, "unsupported_limit"),
        ({"capabilities": ["app.bootstrap"], "max_frame_bytes": 65536}, "unsupported_limit"),
    ]:
        host = SyntheticFrontendHost(tmp_path / "not-started.exe", RecordingService(), session_id="session-1")
        with pytest.raises(ProtocolError) as caught:
            host.handle_message(make_message("hello", "session-1", payload=payload))
        assert caught.value.code == expected
        assert not host.handshake_complete
        host.stop()


@pytest.mark.serial
def test_main_winui_selection_imports_no_widgets_and_runs_no_real_host():
    script = r'''
import json
from pathlib import Path
import runpy
import sys
sys.path.insert(0, sys.argv[1])
from subforge_app.frontend_bridge import host_process
host_process.run_synthetic_host = lambda **kwargs: 0
main = Path(sys.argv[1]) / "main.py"
sys.argv = [str(main), "--frontend", "winui", "--synthetic"]
try:
    runpy.run_path(str(main), run_name="__main__")
except SystemExit as error:
    assert error.code == 0
else:
    raise AssertionError("WinUI dispatch did not exit before Qt imports")
assert "PyQt5.QtWidgets" not in sys.modules
assert not any(name == "gui" or name.startswith("gui.") for name in sys.modules)
print(json.dumps({"widgets": False, "legacy_gui": False}))
'''
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(PROJECT_ROOT)],
        cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"widgets": False, "legacy_gui": False}


@pytest.mark.parametrize("code,expected", [
    (0xC0000374, "0xC0000374 (heap corruption)"),
    (0xC0000005, "0xC0000005 (access violation)"),
    (0xC0000409, "0xC0000409 (stack buffer overrun)"),
    (-1073740940, "0xC0000374 (heap corruption)"),  # signed form of the same status
    (3, "0x00000003"),
])
def test_exit_code_is_unsigned_hex_with_known_ntstatus_label(code, expected):
    assert host_module.format_exit_code(code) == expected


def test_stderr_tail_is_bounded_single_line_and_printable():
    data = b"head-marker\n" + b"x" * 10000 + b"\nline\x00two\ntail-marker\n"
    text = host_module.sanitize_stderr_tail(data)
    assert len(text) <= host_module.STDERR_TAIL_BYTES + 16
    assert "\n" not in text and "\x00" not in text
    assert text.endswith("line?two | tail-marker") and "head-marker" not in text


# Reads the host hello first so the pipe is open, then writes stderr and exits.
EXIT_HELPER = r'''
import os
import sys

sys.stdin.buffer.readline()
noise, tail, code = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
sys.stderr.write("start-marker\n" + "n" * noise + "\n" + tail + "\n")
sys.stderr.flush()
os._exit(code - 2**32 if code >= 2**31 else code)  # Windows takes a signed int
'''


def run_exit_child(qtbot, tmp_path, code, *, noise=0, tail="fault-line"):
    helper = tmp_path / "exit helper.py"
    helper.write_text(EXIT_HELPER, encoding="utf-8")
    host = SyntheticFrontendHost(
        Path(sys.executable), RecordingService(), session_id="exit-session",
        arguments=["-I", "-S", str(helper), str(noise), tail, str(code)],
    )
    try:
        with qtbot.waitSignal(host.finished, timeout=5000) as finished:
            host.start()
        assert finished.args == [1]
        assert host.process.state() == QProcess.NotRunning
        return host
    finally:
        cleanup(host)


@pytest.mark.serial
@pytest.mark.parametrize("code,label", [
    (0xC0000374, "0xC0000374 (heap corruption)"),
    (0xC0000005, "0xC0000005 (access violation)"),
    (0xC0000409, "0xC0000409 (stack buffer overrun)"),
])
def test_native_crash_exit_code_and_stderr_tail_reach_log(qtbot, tmp_path, caplog, code, label):
    with caplog.at_level("INFO", logger=host_module.logger.name):
        host = run_exit_child(qtbot, tmp_path, code)
    assert host.failure_code in {"frontend_process_error", "unexpected_frontend_exit"}
    assert label in host.exit_summary and "fault-line" in host.stderr_tail_text
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "exited abnormally" in r.getMessage()]
    assert len(errors) == 1
    assert label in errors[0].getMessage() and "fault-line" in errors[0].getMessage()


@pytest.mark.serial
def test_plain_nonzero_exit_reports_hex_code_and_bounds_stderr(qtbot, tmp_path):
    host = run_exit_child(qtbot, tmp_path, 3, noise=300_000, tail="last-line")
    assert host.exit_summary == "exit_code=0x00000003 status=NormalExit"
    assert host.failure_code == "unexpected_frontend_exit"
    assert len(host.stderr_tail_text) <= host_module.STDERR_TAIL_BYTES
    assert host.stderr_tail_text.endswith("last-line") and "start-marker" not in host.stderr_tail_text
    assert len(host._stderr_tail) <= host_module.STDERR_TAIL_BYTES


@pytest.mark.serial
def test_clean_exit_after_normal_close_records_no_crash_diagnostics(qtbot, tmp_path):
    host, _, _ = make_child_host(tmp_path, "normal")
    try:
        with qtbot.waitSignal(host.finished, timeout=5000) as finished:
            host.start()
        assert finished.args == [0]
        assert host.exit_summary is None and host.stderr_tail_text == ""
    finally:
        cleanup(host)


@pytest.mark.serial
def test_production_service_hello_is_marked_real_and_bootstrap_serves_real_state(tmp_path, qtbot):
    """A real QProcess child handshakes with the production service (no WinUI, no user data)."""
    from subforge_app.application.production import ProductionApplicationService
    from subforge_app.application.settings import MemorySettingsStore
    from subforge_app.application.workspace import WorkspaceStore

    child = tmp_path / "child.py"
    result = tmp_path / "result.json"
    child.write_text(r'''
import json, sys
session = sys.argv[sys.argv.index("--bridge-session") + 1]
common = {"protocol_major": 1, "protocol_minor": 0, "session_id": session}
host_hello = json.loads(sys.stdin.buffer.readline())
def send(value):
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")); sys.stdout.buffer.flush()
send(dict(common, type="hello", payload={"capabilities": host_hello["payload"]["capabilities"], "max_frame_bytes": 1048576, "default_page_rows": 200}))
send(dict(common, type="request", request_id="boot", method="app.bootstrap", payload={}))
boot = json.loads(sys.stdin.buffer.readline())
send(dict(common, type="request", request_id="close", operation_id="close-1", method="app.request_close", payload={}))
close = json.loads(sys.stdin.buffer.readline())
open(sys.argv[1], "w", encoding="utf-8").write(json.dumps({"hello": host_hello["payload"], "boot": boot, "close": close}))
''', encoding="utf-8")
    # qtbot retains the shared application and owns the bounded signal wait. Do not
    # call app.exit or leave a singleShot timer that could quit a later GUI test.
    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), api_config_path=str(tmp_path / "api.json"),
        workspace_store=WorkspaceStore(tmp_path / "ws.json"), terms_loader=lambda p: (None, None))
    host = SyntheticFrontendHost(Path(sys.executable), service, arguments=[str(child), str(result)])
    try:
        with qtbot.waitSignal(host.finished, timeout=20_000):
            host.start()
        data = json.loads(result.read_text(encoding="utf-8"))
        assert data["hello"]["synthetic"] is False
        assert {"translation.start", "documents.import_files", "api.update"} <= set(data["hello"]["capabilities"])
        boot = data["boot"]["payload"]
        assert data["boot"]["ok"] and boot["synthetic"] is False and boot["documents"] == [] and "api" in boot
        assert data["close"]["payload"]["can_exit"] is True
    finally:
        cleanup(host)
        service.close(1.0)
