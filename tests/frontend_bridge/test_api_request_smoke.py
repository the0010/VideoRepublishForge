"""WinUI production API path smoke: real worker and client, fake HTTP transport only.

All addresses, credentials and files are synthetic. The host handshake, JSONL encoding,
router, API configuration, API tools, translator and QThread remain production code.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PyQt5.QtCore import QCoreApplication

from core.terms.presets import TermPresetCatalog
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.host_process import SyntheticFrontendHost
from subforge_app.frontend_bridge.protocol import JsonlDecoder, encode_message, make_message

pytestmark = pytest.mark.serial
MAIN_KEY = "smoke-main-secret-98765"
BACKUP_KEY = "smoke-backup-secret-43210"
MAIN = "https://main.example.invalid/v1"
BACKUP = "https://backup.example.invalid/v1"
SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"


class Transport:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.main_post_status = 200
        self.get_mode = "ok"

    def send(self, _session, request, **kwargs):
        # This hook is below requests' request preparation, so assert real method,
        # headers and serialized request body. No physical socket is permitted.
        assert request.url.startswith((MAIN + "/", BACKUP + "/")), request.url
        body = json.loads(request.body) if request.body else None
        with self.lock:
            self.calls.append({"method": request.method, "url": request.url,
                               "authorization": request.headers.get("Authorization"), "body": body})
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = 200
        if request.method == "GET":
            if self.get_mode == "auth":
                response.status_code = 401
                content = {"error": request.headers.get("Authorization", "").removeprefix("Bearer ")}
            elif self.get_mode == "malformed":
                content = {"unexpected": []}
            else:
                content = {"data": [{"id": "model-z"}, {"id": "model-a"}, {"id": "model-z"}]}
        elif request.method == "POST":
            if request.url.startswith(MAIN) and self.main_post_status != 200:
                response.status_code = self.main_post_status
                content = {"error": request.headers.get("Authorization", "").removeprefix("Bearer ")}
            else:
                translated = json.dumps({"tsl": [{"id": 1, "txt": "你好"}]}, ensure_ascii=False)
                if request.url.endswith("/responses"):
                    content = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": translated}]}]}
                else:
                    content = {"choices": [{"message": {"content": translated}, "finish_reason": "stop"}]}
        else:
            raise AssertionError(f"unexpected method {request.method}")
        response._content = json.dumps(content, ensure_ascii=False).encode("utf-8")
        response.encoding = "utf-8"
        return response


class Harness:
    def __init__(self, service, root):
        self.service = service
        self.host = SyntheticFrontendHost(root / "not-started.exe", service, session_id="api-smoke")
        self.messages = []
        self.serial = 0
        # Capture the exact encoded frames, including events from host._tick().
        def capture(message):
            decoded = JsonlDecoder().feed(encode_message(message))
            self.messages.extend(decoded)
            return True
        self.host._send = capture
        self.host.handle_message(make_message("hello", "api-smoke", payload={
            "capabilities": list(self.host.router.handlers), "max_frame_bytes": 1048576}))
        self.call("app.bootstrap")

    def call(self, method, payload=None, *, operation=None, ok=True):
        self.serial += 1
        kwargs = {"request_id": f"request-{self.serial}", "method": method, "payload": payload or {}}
        if operation:
            kwargs["operation_id"] = operation
        self.host.handle_message(make_message("request", "api-smoke", **kwargs))
        reply = self.messages[-1]
        assert reply["type"] == "response" and reply["request_id"] == kwargs["request_id"]
        assert reply["ok"] is ok, reply
        return reply

    def pump(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            self.host._tick()
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("Timed out waiting for host event")

    def close(self):
        self.host._event_timer.stop()
        self.service.close(5.0)
        self.host.stop()


@pytest.fixture
def harness(tmp_path, monkeypatch, qapp):
    transport = Transport()
    monkeypatch.setattr(requests.Session, "send", lambda session, request, **kw: transport.send(session, request, **kw))
    null_partials = SimpleNamespace(record=lambda *a, **k: None, forget=lambda *a, **k: None,
                                    register_pending=lambda *a, **k: None, entries=lambda: ())
    store = SimpleNamespace(load=lambda: [], save=lambda rows: None, notice="")
    drafts = SimpleNamespace(load=lambda: (), load_detailed=lambda: SimpleNamespace(drafts=(), degraded=False, backup_path=""),
                             upsert=lambda *a: True, remove=lambda *a: True)
    catalog = TermPresetCatalog(default_path=tmp_path / "terms.json", presets_dir=tmp_path / "presets",
                                index_path=tmp_path / "presets.json")
    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), api_config_path=str(tmp_path / "api.json"),
        workspace_store=WorkspaceStore(tmp_path / "workspace.json"), terms_loader=lambda preset: (None, None),
        speech_options={"work_root": tmp_path / "speech", "preflight_checks": lambda *a: [],
                        "ffmpeg_resolver": lambda: ""},
        online_options={"services_factory": lambda s: (_ for _ in ()).throw(RuntimeError("offline")),
                        "partials": null_partials, "task_store": store, "output_dir": str(tmp_path)},
        submission_options={"draft_store": drafts, "service_factory": lambda s: SimpleNamespace(
            credential_store=SimpleNamespace(directory=tmp_path / "credentials"))},
        terms_options={"catalog": catalog}, components_options={"groups": {}, "fallback_ids": frozenset(),
                                                                  "resolver": SimpleNamespace()})
    host = None
    try:
        host = Harness(service, tmp_path)
        yield host, transport, tmp_path
    finally:
        if host is not None:
            host.close()
        else:
            service.close(5.0)


def configure(host, endpoint="chat/completions", backup=False):
    changes = {"provider": "OpenAI-Compatible", "base_url": MAIN, "model": "main-model",
               "request_endpoint": endpoint, "backup_enabled": backup}
    secrets = {"api_key": MAIN_KEY}
    if backup:
        changes.update(backup_provider="OpenAI-Compatible", backup_base_url=BACKUP,
                       backup_model="backup-model", backup_request_endpoint=endpoint, backup_trigger="any_error")
        secrets["backup_api_key"] = BACKUP_KEY
    update = {"expected_revision": 0, "changes": changes, "secrets": secrets}
    first = host.call("api.update", update, operation="configure")
    replay = host.call("api.update", update, operation="configure")
    assert first["payload"] == replay["payload"] and replay["payload"]["revision"] == 1
    stale = host.call("api.update", {"expected_revision": 0, "changes": {"model": "other"}},
                      operation="stale", ok=False)
    assert stale["error"]["code"] == "revision_conflict"
    return host.call("api.get")["payload"]


def wait_tools(host):
    host.pump(lambda: not host.service.api_tools.state()["checking"] and not host.service.api_tools.state()["fetching"])
    return host.call("api.tools_state")["payload"]


def start_translation(host, root):
    path = root / "source.srt"
    path.write_text(SRT, encoding="utf-8")
    doc = host.call("documents.import_files", {"paths": [str(path)]}, operation="import")["payload"]["imported"][0]["document_id"]
    payload = {"scope": "current", "document_id": doc}
    first = host.call("translation.start", payload, operation="translate")
    again = host.call("translation.start", payload, operation="translate")
    assert first["payload"] == again["payload"]
    task = first["payload"]["task"]
    host.pump(lambda: any(m.get("event") == "tasks.changed" and m.get("task_id") == task["task_id"]
                          and m["payload"]["terminal"] for m in host.messages))
    end = host.call("tasks.get", {"task_id": task["task_id"], "run_id": task["run_id"]})["payload"]
    rows = host.call("documents.rows", {"document_id": doc})["payload"]["rows"]
    return task, end, rows, doc


def assert_no_secrets(host, caplog):
    public = json.dumps(host.messages, ensure_ascii=False) + caplog.text
    assert MAIN_KEY not in public and BACKUP_KEY not in public


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
def test_bridge_real_api_and_translation_request(harness, caplog, endpoint):
    host, transport, root = harness
    caplog.set_level(logging.INFO)
    view = configure(host, endpoint)
    assert view["ready"] and view["secrets"]["api_key"]["configured"]
    assert host.call("app.bootstrap")["payload"]["api"]["revision"] == 1
    host.call("api.check", operation="check")
    state = wait_tools(host)
    assert state["results"] == [{"label": "主 API", "ok": True, "detail": "模型列表可访问（推理未验证）"}]
    host.call("api.fetch_models", {"side": "main"}, operation="models")
    assert wait_tools(host)["models"]["main"] == ["model-a", "model-z"]
    task, end, rows, doc = start_translation(host, root)
    assert end["state"] == "completed" and end["completed"] == 1
    assert rows[0]["translation"] == "你好"
    assert any(m.get("event") == "documents.rows_changed" and m.get("document_id") == doc for m in host.messages)
    assert any(m.get("event") == "tasks.changed" and m.get("task_id") == task["task_id"]
               and m.get("run_id") == task["run_id"] and m["payload"]["terminal"] for m in host.messages)
    calls = transport.calls
    gets = [c for c in calls if c["method"] == "GET"]
    posts = [c for c in calls if c["method"] == "POST"]
    assert len(gets) == 2 and all(c["url"] == MAIN + "/models" and c["authorization"] == "Bearer " + MAIN_KEY for c in gets)
    assert len(posts) == 1
    post = posts[0]
    assert post["url"] == MAIN + "/" + endpoint and post["authorization"] == "Bearer " + MAIN_KEY
    assert post["body"]["model"] == "main-model"
    if endpoint == "responses":
        assert post["body"]["instructions"] and "Hello there." in post["body"]["input"]
    else:
        assert [m["role"] for m in post["body"]["messages"]] == ["system", "user"]
        assert "Hello there." in post["body"]["messages"][1]["content"]
    assert_no_secrets(host, caplog)



def test_backup_after_auth_failure_and_check_both_endpoints(harness, caplog):
    host, transport, root = harness
    caplog.set_level(logging.INFO)
    configure(host, backup=True)
    host.call("api.check", operation="check")
    assert [x["ok"] for x in wait_tools(host)["results"]] == [True, True]
    host.call("api.fetch_models", {"side": "backup"}, operation="backup-models")
    assert wait_tools(host)["models"]["backup"] == ["model-a", "model-z"]
    transport.main_post_status = 401
    _, end, rows, _ = start_translation(host, root)
    assert end["state"] == "completed" and rows[0]["translation"] == "你好"
    posts = [c for c in transport.calls if c["method"] == "POST"]
    assert [(c["url"], c["authorization"], c["body"]["model"]) for c in posts] == [
        (MAIN + "/chat/completions", "Bearer " + MAIN_KEY, "main-model"),
        (BACKUP + "/chat/completions", "Bearer " + BACKUP_KEY, "backup-model")]
    assert any(c["url"] == BACKUP + "/models" and c["authorization"] == "Bearer " + BACKUP_KEY for c in transport.calls)
    assert_no_secrets(host, caplog)


@pytest.mark.parametrize("mode", ["auth", "malformed"])
def test_api_tools_failures_are_redacted_and_operation_replay_does_not_retry(harness, caplog, mode):
    host, transport, _ = harness
    caplog.set_level(logging.INFO)
    configure(host)
    transport.get_mode = mode
    if mode == "auth":
        method, payload = "api.check", {}
    else:
        method, payload = "api.fetch_models", {"side": "main"}
    first = host.call(method, payload, operation="failed-tool")
    state = wait_tools(host)
    if mode == "auth":
        assert state["results"][0]["ok"] is False and "401" in state["results"][0]["detail"]
    else:
        assert "main" in state["model_errors"] and "main" not in state["models"]
    count = len(transport.calls)
    assert host.call(method, payload, operation="failed-tool")["payload"] == first["payload"]
    host.host._tick()
    assert len(transport.calls) == count == 1
    assert_no_secrets(host, caplog)


def test_translation_auth_failure_never_produces_a_successful_file_or_replays(harness, caplog):
    host, transport, root = harness
    caplog.set_level(logging.INFO)
    configure(host)
    transport.main_post_status = 401
    task, end, rows, doc = start_translation(host, root)
    assert end["files"][0]["status"] in {"error", "incomplete"}
    assert end["errors"] and rows[0]["status"] != "translated"
    count = len([c for c in transport.calls if c["method"] == "POST"])
    replay = host.call("translation.start", {"scope": "current", "document_id": doc}, operation="translate")
    assert replay["payload"]["task"]["task_id"] == task["task_id"]
    assert len([c for c in transport.calls if c["method"] == "POST"]) == count == 1
    assert_no_secrets(host, caplog)


# Standard-library peer for a real JSONL pipe; the production service remains
# in the parent and external HTTP is still intercepted at its transport boundary.
API_SMOKE_PEER = r'''
import json
import sys
from pathlib import Path

source, result_path = sys.argv[1:3]
session = sys.argv[sys.argv.index("--bridge-session") + 1]
common = {"protocol_major": 1, "protocol_minor": 0, "session_id": session}
events = []

def receive():
    line = sys.stdin.buffer.readline()
    if not line:
        raise RuntimeError("host pipe closed")
    return json.loads(line)

def send(frame):
    sys.stdout.buffer.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()

def request(identity, method, payload, operation=None):
    frame = dict(common, type="request", request_id=identity, method=method, payload=payload)
    if operation:
        frame["operation_id"] = operation
    send(frame)
    while True:
        frame = receive()
        if frame["type"] == "event":
            events.append(frame)
            continue
        assert frame["type"] == "response" and frame["request_id"] == identity, frame
        assert frame["ok"], frame
        return frame

def wait_event(predicate):
    while True:
        for event in events:
            if predicate(event):
                return event
        frame = receive()
        assert frame["type"] == "event", frame
        events.append(frame)

hello = receive()
assert hello["type"] == "hello" and hello["session_id"] == session
send(dict(common, type="hello", payload={"capabilities": hello["payload"]["capabilities"],
                                          "max_frame_bytes": 1048576}))
boot = request("boot", "app.bootstrap", {})
update_payload = {"expected_revision": 0, "changes": {"provider": "OpenAI-Compatible",
    "base_url": "https://main.example.invalid/v1", "model": "main-model",
    "request_endpoint": "chat/completions"}, "secrets": {"api_key": "smoke-main-secret-98765"}}
update = request("update", "api.update", update_payload, "configure")
replay = request("update-replay", "api.update", update_payload, "configure")
check = request("check", "api.check", {}, "check-op")
checked = wait_event(lambda e: e["event"] == "api.tools_changed" and
                     not e["payload"]["checking"] and bool(e["payload"]["results"]))
models = request("models", "api.fetch_models", {"side": "main"}, "models-op")
listed = wait_event(lambda e: e["event"] == "api.tools_changed" and
                    e["payload"]["models"].get("main") == ["model-a", "model-z"])
imported = request("import", "documents.import_files", {"paths": [source]}, "import-op")
doc = imported["payload"]["imported"][0]["document_id"]
start_payload = {"scope": "current", "document_id": doc}
start = request("start", "translation.start", start_payload, "translate-op")
start_replay = request("start-replay", "translation.start", start_payload, "translate-op")
task = start["payload"]["task"]
terminal = wait_event(lambda e: e["event"] == "tasks.changed" and
                      e.get("task_id") == task["task_id"] and e["payload"]["terminal"])
rows = request("rows", "documents.rows", {"document_id": doc})
close = request("close", "app.request_close", {}, "close-op")
if not close["payload"]["can_exit"]:
    wait_event(lambda e: e["event"] == "app.shutdown" and e["payload"]["can_exit"])
Path(result_path).write_text(json.dumps({"hello": hello, "boot": boot, "update": update,
    "replay": replay, "check": check, "checked": checked, "models": models, "listed": listed,
    "start": start, "start_replay": start_replay, "terminal": terminal, "rows": rows,
    "close": close, "events": events}, ensure_ascii=False), encoding="utf-8")
'''


def test_real_process_pipe_api_and_translation(harness, tmp_path, qtbot):
    import sys
    from PyQt5.QtCore import QProcess

    memory_host, transport, _ = harness
    memory_host.host._event_timer.stop()
    source = tmp_path / "pipe-source.srt"
    source.write_text(SRT, encoding="utf-8")
    peer = tmp_path / "api_smoke_peer.py"
    peer.write_text(API_SMOKE_PEER, encoding="utf-8")
    result = tmp_path / "api_smoke_result.json"
    host = SyntheticFrontendHost(Path(sys.executable), memory_host.service, session_id="pipe-smoke",
                                 arguments=["-I", "-S", str(peer), str(source), str(result)])
    try:
        with qtbot.waitSignal(host.finished, timeout=30000) as finished:
            host.start()
        assert finished.args == [0], (host.failure_code, host.stderr_tail_text)
        assert host.failure_code is None and host.handshake_complete and host.bootstrapped
        assert host.process.state() == QProcess.NotRunning
        data = json.loads(result.read_text(encoding="utf-8"))
        assert data["hello"]["payload"]["synthetic"] is False
        assert data["boot"]["payload"]["synthetic"] is False
        assert data["update"]["payload"] == data["replay"]["payload"]
        assert data["update"]["payload"]["revision"] == 1
        assert data["checked"]["payload"]["results"][0]["ok"]
        assert data["listed"]["payload"]["models"]["main"] == ["model-a", "model-z"]
        assert data["start"]["payload"] == data["start_replay"]["payload"]
        task = data["start"]["payload"]["task"]
        terminal = data["terminal"]
        assert terminal["task_id"] == task["task_id"] and terminal["run_id"] == task["run_id"]
        assert terminal["payload"]["state"] == "completed" and terminal["payload"]["completed"] == 1
        assert data["rows"]["payload"]["rows"][0]["translation"] == "你好"
        doc = task["document_id"]
        assert any(e["event"] == "documents.rows_changed" and e.get("document_id") == doc for e in data["events"])
        assert data["close"]["payload"]["can_exit"] or any(
            e["event"] == "app.shutdown" and e["payload"]["can_exit"] for e in data["events"])
        assert MAIN_KEY not in json.dumps(data, ensure_ascii=False)
        assert [(c["method"], c["url"], c["authorization"]) for c in transport.calls] == [
            ("GET", MAIN + "/models", "Bearer " + MAIN_KEY),
            ("GET", MAIN + "/models", "Bearer " + MAIN_KEY),
            ("POST", MAIN + "/chat/completions", "Bearer " + MAIN_KEY),
        ]
        assert transport.calls[-1]["body"]["model"] == "main-model"
    finally:
        host.stop()
        if host.process.state() != QProcess.NotRunning:
            host.process.kill()
            assert host.process.waitForFinished(3000)
