from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.llm import APIConfig, APIError, ErrorKind, RequestOptions, TranslationStoppedError
from core.llm.client import LLMClient
from core.llm import opencode_cli as cli
from core.llm.types import (
    PROVIDER_OPENCODE_LOCAL, PROVIDER_OPENCODE_ZEN, PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_DEFAULTS, build_backup_config, has_backup_configuration,
)

pytestmark = pytest.mark.serial


def events(text):
    return (json.dumps({"type": "step_start"}) + "\n" + json.dumps(
        {"type": "text", "part": {"text": text}}, ensure_ascii=False) + "\n").encode()


@pytest.fixture
def isolated_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "OPENCODE_RUNTIME_DIR", tmp_path / "requests")
    monkeypatch.setattr(cli, "OPENCODE_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "OPENCODE_CLI_PATH", tmp_path / "missing.exe")
    return tmp_path


@pytest.fixture
def fake_cli(isolated_cli, monkeypatch):
    real_popen = subprocess.Popen
    processes = []

    def install(body):
        script = isolated_cli / "fake.py"
        script.write_text("import json, os, sys, time\n"
                          "if sys.argv[1] == '--version':\n    print('opencode v2.0.32'); sys.exit()\n" + body, encoding="utf-8")
        monkeypatch.setattr(cli, "_command_for", lambda _: sys.executable)

        def spawn(command, **kwargs):
            if command[0] == sys.executable:
                command = [sys.executable, str(script), *command[1:]]
            process = real_popen(command, **kwargs)
            if command[0] == sys.executable:
                processes.append(process)
            return process

        monkeypatch.setattr(cli.subprocess, "Popen", spawn)
        return processes

    return install


def test_unicode_multiline_stdin_permissions_and_empty_directory(fake_cli, monkeypatch, isolated_cli):
    monkeypatch.setenv("OPENCODE_API_KEY", "DO_NOT_INHERIT")
    monkeypatch.setenv("OPENCODE_CONFIG", "private-config.json")
    monkeypatch.setenv("OPENAI_API_KEY", "DO_NOT_INHERIT")
    processes = fake_cli('''
payload = {"prompt": sys.stdin.buffer.read().decode("utf-8"), "argv": sys.argv[1:],
           "files": os.listdir(), "env": dict(os.environ)}
print(json.dumps({"type":"text", "part":{"text":json.dumps(payload, ensure_ascii=False)}}))
''')
    client = cli.OpenCodeCLIClient()
    result = json.loads(client.chat("翻译规则", "首行\n第二行\n--file 秘密.txt", model=cli.DEFAULT_MODEL,
                                   force_json=True, json_schema={"type": "object"}, timeout=10))
    assert "首行\n第二行\n--file 秘密.txt" in result["prompt"]
    assert "翻译规则" in result["prompt"]
    assert result["argv"] == ["run", "--standalone", "--format", "json", "--model", cli.DEFAULT_MODEL]
    assert result["files"] == []
    env = result["env"]
    assert "OPENCODE_API_KEY" not in env and "OPENAI_API_KEY" not in env
    assert "OPENCODE_CONFIG" not in env
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert Path(env["GIT_CEILING_DIRECTORIES"]).parent == isolated_cli / "requests"
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["policies"] == cli.DENY_TOOLS
    assert str(isolated_cli) in env["XDG_DATA_HOME"]
    assert not list((isolated_cli / "requests").iterdir())
    assert all(process.poll() is not None for process in processes)


@pytest.mark.parametrize("action", ["models", "run"])
def test_request_git_discovery_stays_out_of_parent_checkout(fake_cli, isolated_cli, action):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required to exercise parent repository discovery")
    subprocess.run(
        [git, "init", "--quiet", "--template=", str(isolated_cli)], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    fake_cli(f'''
import subprocess
from pathlib import Path
# OpenCode's own Git subprocess does not preserve the ceiling override.
environment = dict(os.environ)
environment.pop("GIT_CEILING_DIRECTORIES", None)
root = subprocess.run([{git!r}, "rev-parse", "--show-toplevel"], env=environment,
                      check=True, capture_output=True, text=True).stdout.strip()
assert Path(root).resolve() == Path.cwd().parent.resolve(), root
assert list(Path.cwd().iterdir()) == []
remote = subprocess.run([{git!r}, "remote"], env=environment,
                        check=True, capture_output=True, text=True).stdout.strip()
assert not remote, remote
if sys.argv[1] == "models":
    print("opencode/big-pickle")
else:
    print(json.dumps({{"type": "text", "part": {{"text": "isolated"}}}}))
''')
    client = cli.OpenCodeCLIClient()
    if action == "models":
        assert client.list_models() == [cli.DEFAULT_MODEL]
    else:
        assert client.chat("", "", model=cli.DEFAULT_MODEL, force_json=False,
                           json_schema=None, timeout=10) == "isolated"
    assert not list((isolated_cli / "requests").iterdir())


@pytest.mark.parametrize("action", ["models", "run"])
def test_plugin_activation_failure_has_safe_actionable_error(fake_cli, action):
    fake_cli('''
print("ServiceUnavailableError: Location plugins did not finish activating", file=sys.stderr)
print("private subtitle and Bearer sensitive-token", file=sys.stderr)
sys.exit(1)
''')
    with pytest.raises(APIError, match="插件初始化未完成") as caught:
        cli.OpenCodeCLIClient()._run([action, "--standalone"], b"", 10)
    assert caught.value.kind == ErrorKind.UNKNOWN
    assert "重试" in str(caught.value)
    assert "private" not in str(caught.value)
    assert "sensitive-token" not in str(caught.value)


def test_requests_ignore_saved_login_and_remove_their_own_database(fake_cli, isolated_cli):
    saved_database = isolated_cli / "state" / "data" / "opencode" / "opencode.db"
    saved_database.parent.mkdir(parents=True)
    saved_database.write_text("synthetic saved login", encoding="utf-8")
    fake_cli('''
from pathlib import Path
database = Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
if database.exists():
    print("ServiceUnavailableError: Location plugins did not finish activating", file=sys.stderr)
    sys.exit(1)
database.parent.mkdir(parents=True, exist_ok=True)
database.write_text("synthetic request session", encoding="utf-8")
if sys.argv[1] == "models":
    print("opencode/big-pickle")
else:
    print(json.dumps({"type": "text", "part": {"text": "anonymous"}}))
''')
    client = cli.OpenCodeCLIClient()
    assert client.list_models() == [cli.DEFAULT_MODEL]
    assert client.chat("", "", model=cli.DEFAULT_MODEL, force_json=False,
                       json_schema=None, timeout=10) == "anonymous"
    assert saved_database.read_text(encoding="utf-8") == "synthetic saved login"
    assert not list((isolated_cli / "requests").iterdir())


@pytest.mark.parametrize("body, kind, message", [
    ('print(json.dumps({"type":"error", "error":{"type":"provider.no-route", "message":"private"}})); sys.exit(1)',
     ErrorKind.BAD_REQUEST, "provider.no-route"),
    ('print(json.dumps({"type":"text", "part":{"text":"partial"}})); sys.exit(7)', ErrorKind.UNKNOWN, "7"),
    ('sys.exit(3)', ErrorKind.UNKNOWN, "3"),
    ('print("broken JSON")', ErrorKind.SCHEMA, "事件流"),
    ('print(json.dumps({"type":"step_start"}))', ErrorKind.EMPTY_CONTENT, "空内容"),
    ('print(json.dumps({"type":"tool_use", "part":{"tool":"bash", "input":"delete"}}))', ErrorKind.BAD_REQUEST, "工具事件"),
])
def test_errors_and_nonzero_exit_never_return_partial_success(fake_cli, body, kind, message):
    fake_cli(body)
    with pytest.raises(APIError, match=message) as caught:
        cli.OpenCodeCLIClient().chat("", "", model=cli.DEFAULT_MODEL, force_json=False, json_schema=None, timeout=10)
    assert caught.value.kind == kind
    assert "private" not in str(caught.value)


def test_text_events_need_no_step_finish_and_preserve_newlines():
    assert cli.parse_events(events("你好\n第二行")) == "你好\n第二行"
    assert cli.parse_events(events("一") + events("二")) == "一二"


def test_native_status_and_malformed_error_are_safe():
    for native, expected in [({"type": "provider.response", "status": 429}, ErrorKind.RATE_LIMIT),
                             ({"type": {"unexpected": "value"}}, ErrorKind.UNKNOWN)]:
        with pytest.raises(APIError) as caught:
            cli.parse_events(json.dumps({"type": "error", "error": native}).encode())
        assert caught.value.kind == expected


def test_native_quota_error_does_not_suggest_a_cli_version_problem():
    event = {"type": "error", "error": {"type": "provider.quota", "status": 429,
                                         "message": "private upstream details"}}
    with pytest.raises(APIError, match="模型额度不足") as caught:
        cli.parse_events(json.dumps(event).encode())
    assert caught.value.kind == ErrorKind.RATE_LIMIT
    assert caught.value.status_code == 429
    assert "private" not in str(caught.value)
    assert "CLI 版本" not in str(caught.value)


def test_unsupported_cli_is_rejected_before_model_call(fake_cli, isolated_cli):
    processes = fake_cli('raise AssertionError("must not run a model with v1")')
    script = isolated_cli / "fake.py"
    script.write_text(script.read_text().replace("2.0.32", "1.16.2"), encoding="utf-8")
    with pytest.raises(APIError, match="需要 OpenCode v2"):
        cli.OpenCodeCLIClient()._run(["run"], b"test", 10)
    assert len(processes) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows child job cleanup")
def test_parent_exit_does_not_leave_standalone_child(
    fake_cli, isolated_cli, monkeypatch
):
    import ctypes
    from ctypes import wintypes
    pid_file = isolated_cli / "child-pid.txt"
    processes = fake_cli(f'''
import subprocess
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(pid_file)!r}, "w") as stream: stream.write(str(child.pid))
sys.exit(0)
''')
    readiness_started = None
    deadline_armed = False

    def controlled_clock():
        nonlocal readiness_started, deadline_armed
        if len(processes) < 2:
            return 0.0
        if readiness_started is None:
            readiness_started = time.monotonic()
        parent_exit_code = processes[-1].poll()
        if parent_exit_code is not None and parent_exit_code != 0:
            assert parent_exit_code == 0, (
                "fake run parent exited before recording its child PID"
            )
        if pid_file.is_file() and parent_exit_code == 0:
            deadline_armed = True
            return 2.0
        assert time.monotonic() - readiness_started < 5, (
            "fake run parent did not exit after recording its child PID"
        )
        return 0.0

    # Startup overhead must not replace the parent-exited/child-holds-pipe
    # premise; blocked_stdin separately covers a real wall-clock timeout.
    monkeypatch.setattr(
        cli, "time", SimpleNamespace(monotonic=controlled_clock)
    )
    with pytest.raises(APIError) as caught:
        cli.OpenCodeCLIClient()._run(["run"], b"", 1)
    assert deadline_armed
    assert caught.value.kind == ErrorKind.TIMEOUT
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, int(pid_file.read_text()))
    if handle:
        try:
            status = wintypes.DWORD()
            assert kernel.GetExitCodeProcess(handle, ctypes.byref(status))
            assert status.value != 259
        finally:
            kernel.CloseHandle(handle)


def test_model_directory_is_dynamic_and_not_a_fallback(fake_cli):
    fake_cli('print("opencode/space-bunny-free\\nopencode/big-pickle\\nother/paid\\nopencode/big-pickle")')
    assert cli.OpenCodeCLIClient().list_models() == ["opencode/big-pickle", "opencode/space-bunny-free"]


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_bounded_output_stops_process(fake_cli, monkeypatch, stream):
    processes = fake_cli(f'sys.{stream}.buffer.write(b"x" * 50000); sys.{stream}.flush(); time.sleep(60)')
    monkeypatch.setattr(cli, "MAX_OUTPUT_BYTES", 4096)
    with pytest.raises(APIError, match="安全上限"):
        cli.OpenCodeCLIClient()._run(["run"], b"", 10)
    assert all(p.poll() is not None for p in processes)


def test_timeout_reaps_tree_even_with_blocked_stdin(fake_cli):
    processes = fake_cli('time.sleep(60)')
    with pytest.raises(APIError) as caught:
        cli.OpenCodeCLIClient()._run(["run"], b"x" * 1024 * 1024, 0.3)
    assert caught.value.kind == ErrorKind.TIMEOUT
    assert all(p.poll() is not None for p in processes)


def test_cancel_and_resume_are_sticky(fake_cli):
    processes = fake_cli('time.sleep(60)')
    client = cli.OpenCodeCLIClient()
    errors = []

    def run():
        try:
            client._run(["run"], b"", 10)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.monotonic() + 5
    while not processes and time.monotonic() < deadline:
        time.sleep(0.01)
    client.cancel()
    worker.join(5)
    assert not worker.is_alive()
    assert isinstance(errors[0], TranslationStoppedError)
    with pytest.raises(TranslationStoppedError):
        client._run(["run"], b"", 10)
    client.resume()
    with pytest.raises(APIError) as caught:
        client._run(["run"], b"", 0.2)
    assert caught.value.kind == ErrorKind.TIMEOUT
    assert all(p.poll() is not None for p in processes)


def test_stop_checker_and_input_limit_prevent_spawn(isolated_cli, monkeypatch):
    client = cli.OpenCodeCLIClient()
    monkeypatch.setattr(cli, "_command_for", lambda _: pytest.fail("must not spawn"))
    with pytest.raises(TranslationStoppedError):
        client._run(["run"], b"", 10, lambda: True)
    monkeypatch.setattr(cli, "MAX_INPUT_BYTES", 2)
    with pytest.raises(APIError, match="输入过大"):
        client._run(["run"], b"123", 10)


def test_explicit_path_and_local_component_resolution(isolated_cli, monkeypatch):
    local = isolated_cli / "local.exe"
    local.write_text("synthetic fixture")
    monkeypatch.setattr(cli, "OPENCODE_CLI_PATH", local)
    assert cli._command_for("") == str(local)
    with pytest.raises(APIError, match="路径无效"):
        cli._command_for(str(isolated_cli / "missing.exe"))


def test_main_backup_and_json_validation(monkeypatch):
    config = APIConfig(provider=PROVIDER_OPENCODE_LOCAL, model=cli.DEFAULT_MODEL,
                       backup_enabled=True, backup_provider=PROVIDER_OPENCODE_LOCAL,
                       backup_model="opencode/space-bunny-free", opencode_cli_path="custom.exe")
    assert config.is_ready() and has_backup_configuration(config)
    backup = build_backup_config(config)
    assert backup.provider == PROVIDER_OPENCODE_LOCAL
    assert backup.opencode_cli_path == "custom.exe" and backup.base_url == "" and backup.api_key == ""
    client = LLMClient(config)
    monkeypatch.setattr(client._opencode, "chat", lambda *args, **kwargs: '{"text":"你好"}')
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    assert json.loads(client.chat("", "", RequestOptions(max_retries=1, json_schema=schema)))["text"] == "你好"
    monkeypatch.setattr(client._opencode, "chat", lambda *args, **kwargs: '{"wrong":1}')
    with pytest.raises(APIError) as caught:
        client.chat("", "", RequestOptions(max_retries=1, json_schema=schema))
    assert caught.value.kind == ErrorKind.SCHEMA
    client.close()


def test_zen_preserves_http_config(tmp_path):
    path = tmp_path / "api_config.json"
    config = APIConfig(provider=PROVIDER_OPENCODE_ZEN, base_url="https://opencode.ai/zen/v1",
                       api_key="synthetic", model="previous-model", backup_provider=PROVIDER_OPENCODE_ZEN)
    config.save(str(path))
    loaded = APIConfig.load(str(path))
    assert PROVIDER_OPENCODE_ZEN in PROVIDER_DEFAULTS
    assert loaded.provider == loaded.backup_provider == PROVIDER_OPENCODE_ZEN
    assert (loaded.base_url, loaded.api_key, loaded.model) == (config.base_url, config.api_key, config.model)


def test_settings_and_component_card(qtbot, monkeypatch, tmp_path):
    from gui.api_settings_form import ApiSettingsForm
    from gui.components import opencode_cli_card as card_module
    from gui.components.opencode_cli_card import OpenCodeCLICard
    config = APIConfig()
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    form.provider_combo.setCurrentText(PROVIDER_OPENCODE_LOCAL)
    assert config.model == cli.DEFAULT_MODEL and config.is_ready()
    assert form.base_url_card.isHidden() and form.api_key_card.isHidden()
    assert not form.opencode_cli_card.isHidden()
    assert form.provider_combo.findText(PROVIDER_OPENCODE_ZEN) >= 0
    form.opencode_cli_path_edit.setText("custom.exe")
    form._apply()
    assert config.opencode_cli_path == "custom.exe"
    form.shutdown()
    monkeypatch.setattr(card_module, "OPENCODE_CLI_PATH", tmp_path / "opencode.exe")
    card = OpenCodeCLICard()
    qtbot.addWidget(card)
    assert "未安装" in card.contentLabel.text()
    assert "v2 CLI" in card.contentLabel.toolTip()
    card.shutdown()
