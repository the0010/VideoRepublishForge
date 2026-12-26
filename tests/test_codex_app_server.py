from __future__ import annotations

import json
import os
import queue
import threading
from pathlib import Path

import pytest

from core.llm import APIConfig, APIError, ErrorKind, RequestOptions, TranslationStoppedError
from core.llm import codex_app_server as codex_module
from core.llm.codex_app_server import CodexAppServerClient
from core.llm.client import LLMClient
from core.llm.types import PROVIDER_CODEX_LOCAL, PROVIDER_OPENAI_COMPATIBLE
from subforge_app.translator import _get_translate_schema


pytestmark = pytest.mark.serial


class _FakeStdout:
    def __init__(self, process: "_FakeProcess") -> None:
        self.process = process

    def readline(self, _limit: int = -1) -> str:
        line = self.process.output.get()
        return "" if line is None else line

    def close(self) -> None:
        self.process.output.put(None)


class _FakeStdin:
    def __init__(self, process: "_FakeProcess") -> None:
        self.process = process
        self.buffer = ""
        self.closed = False

    def write(self, text: str) -> int:
        if self.closed:
            raise BrokenPipeError("closed")
        if self.process.block_writes:
            self.process.write_started.set()
            self.process.write_release.wait()
            if self.closed:
                raise BrokenPipeError("closed")
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            if line:
                self.process.handle(json.loads(line))
        return len(text)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self.process.write_release.set()


class _FakeProcess:
    def __init__(
        self,
        *,
        account_type: str = "chatgpt",
        requires_auth: bool = True,
        config: dict | None = None,
        turn_modes=None,
        block_writes: bool = False,
        delay_model_list: bool = False,
        mismatch_ids: str = "",
        paginate: bool = False,
    ) -> None:
        self.output: queue.Queue[str | None] = queue.Queue()
        self.stdout = _FakeStdout(self)
        self.stdin = _FakeStdin(self)
        self.returncode: int | None = None
        self.account_type = account_type
        self.requires_auth = requires_auth
        self.config = config
        self.turn_modes = list(turn_modes or [])
        self.requests: list[dict] = []
        self.turn_number = 0
        self.thread_number = 0
        self.thread_id = ""
        self.block_writes = block_writes
        self.write_started = threading.Event()
        self.write_release = threading.Event()
        if not block_writes:
            self.write_release.set()
        self.delay_model_list = delay_model_list
        self.model_list_started = threading.Event()
        self.mismatch_ids = mismatch_ids
        self.paginate = paginate

    def emit(self, message: dict) -> None:
        self.output.put(json.dumps(message) + "\n")

    def handle(self, message: dict) -> None:
        self.requests.append(message)
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialized":
            return
        if request_id is None:
            return
        if method == "initialize":
            result = {"serverInfo": {"name": "codex", "version": "test"}}
        elif method == "account/read":
            result = {
                "account": {"type": self.account_type} if self.account_type else None,
                # This is expected for a ChatGPT account with Codex auth.
                "requiresOpenaiAuth": self.requires_auth,
            }
        elif method == "config/read":
            result = {
                "config": self.config if self.config is not None else {
                    "model": "gpt-6-luna",
                    "model_provider": "openai",
                    "model_providers": {},
                    "mcp_servers": {
                        "inherited-server": {
                            "enabled": True,
                            "url": "https://private.example/secret",
                        }
                    },
                }
            }
        elif method == "model/list":
            self.model_list_started.set()
            if self.delay_model_list:
                return
            if self.paginate and message.get("params", {}).get("cursor"):
                result = {
                    "data": [
                        {
                            "id": "gpt-6-astra",
                            "model": "gpt-6-astra",
                            "displayName": "GPT-6-Astra",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": value, "description": value}
                                for value in ("low", "medium", "high", "xhigh", "max", "ultra")
                            ],
                        }
                    ],
                    "nextCursor": None,
                }
            elif self.paginate:
                result = {
                    "data": [
                        {
                            "id": "gpt-6-luna",
                            "model": "gpt-6-luna",
                            "displayName": "GPT-6-Luna",
                            "isDefault": True,
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": value, "description": value}
                                for value in ("low", "medium", "high", "xhigh", "max")
                            ],
                        }
                    ],
                    "nextCursor": "page-2",
                }
            else:
                result = {
                    "data": [
                        {
                            "id": "gpt-6-luna",
                            "model": "gpt-6-luna",
                            "displayName": "GPT-6-Luna",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": value, "description": value}
                                for value in ("low", "medium", "high", "xhigh", "max")
                            ],
                        },
                        {
                            "id": "gpt-6-astra",
                            "model": "gpt-6-astra",
                            "displayName": "GPT-6-Astra",
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": value, "description": value}
                                for value in ("low", "medium", "high", "xhigh", "max", "ultra")
                            ],
                        },
                    ],
                    "nextCursor": None,
                }
        elif method == "thread/start":
            self.thread_number += 1
            self.thread_id = f"thread-{self.thread_number}"
            result = {"thread": {"id": self.thread_id}}
        elif method == "turn/start":
            self.turn_number += 1
            turn_id = f"turn-{self.turn_number}"
            mode = self.turn_modes.pop(0) if self.turn_modes else "success"
            if mode == "tool_request":
                self.emit(
                    {
                        "id": "approval-request-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": self.thread_id, "turnId": turn_id},
                    }
                )
            if mode in ("mismatch_thread", "mismatch_turn"):
                self.emit(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": "wrong-thread" if mode == "mismatch_thread" else self.thread_id,
                            "turn": {
                                "id": "wrong-turn" if mode == "mismatch_turn" else turn_id,
                                "status": "completed",
                                "items": [],
                            },
                        },
                    }
                )
            if mode == "success":
                # These notifications intentionally arrive before the RPC
                # response to verify the client defers/replays early events.
                self.emit(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": self.thread_id,
                            "turnId": turn_id,
                            "completedAtMs": 1,
                            "item": {
                                "id": "commentary-1",
                                "type": "agentMessage",
                                "phase": "commentary",
                                "text": "不要返回这一句",
                            },
                        },
                    }
                )
                self.emit(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": self.thread_id,
                            "turnId": turn_id,
                            "completedAtMs": 2,
                            "item": {
                                "id": f"final-{turn_id}",
                                "type": "agentMessage",
                                "phase": "final_answer",
                                "text": '{"translation":"译文"}',
                            },
                        },
                    }
                )
            if mode not in ("tool_request", "mismatch_thread", "mismatch_turn"):
                status = "failed" if mode == "failed" else "completed"
                self.emit(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": self.thread_id,
                            "turn": {
                                "id": turn_id,
                                "status": status,
                                "items": [],
                                "error": (
                                    {"codexErrorInfo": "unknown"} if status == "failed" else None
                                ),
                            },
                        },
                    }
                )
            result = {"turn": {"id": turn_id, "status": "inProgress", "items": []}}
        elif method == "thread/unsubscribe":
            result = {"status": "unsubscribed"}
        else:
            raise AssertionError(f"unexpected method: {method}")
        self.emit({"id": request_id, "result": result})

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9
            self.output.put(None)

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.fixture
def fake_codex(monkeypatch, tmp_path):
    processes: list[_FakeProcess] = []

    def _popen(_args, **_kwargs):
        process = _FakeProcess()
        processes.append(process)
        return process

    monkeypatch.setattr(codex_module, "_command_for", lambda _path: "codex-test")
    monkeypatch.setattr(codex_module.subprocess, "Popen", _popen)
    monkeypatch.setattr(codex_module, "CODEX_RUNTIME_DIR", tmp_path / "codex-runtime")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    return processes


def test_codex_app_server_uses_chatgpt_account_dynamic_catalog_and_final_answer(
    fake_codex,
) -> None:
    client = CodexAppServerClient()
    schema = {
        "type": "object",
        "properties": {"translation": {"type": "string"}},
        "required": ["translation"],
        "additionalProperties": False,
    }
    try:
        models = client.list_model_catalog(timeout=2)
        assert [model.model for model in models] == ["gpt-6-luna", "gpt-6-astra"]
        assert models[1].supported_efforts[-1] == "ultra"

        content = client.chat(
            "Translate the subtitle.",
            "source text",
            model="gpt-6-luna",
            reasoning_effort=None,
            force_json=True,
            json_schema=schema,
            timeout=2,
        )
        assert content == '{"translation":"译文"}'

        assert len(fake_codex) == 2
        assert fake_codex[0].poll() is not None
        process = fake_codex[1]
        methods = [
            message.get("method") for message in process.requests if "id" in message
        ]
        assert methods.index("account/read") < methods.index("model/list")
        assert methods.index("account/read") < methods.index("thread/start")
        thread_request = next(item for item in process.requests if item.get("method") == "thread/start")
        assert "modelProvider" not in thread_request["params"]
        assert thread_request["params"]["approvalPolicy"] == "never"
        assert thread_request["params"]["sandbox"] == "read-only"
        assert thread_request["params"]["ephemeral"] is True
        assert thread_request["params"]["config"]["mcp_servers"] == {
            "inherited-server": {"enabled": False}
        }
        assert thread_request["params"]["config"]["agents"] == {"enabled": False}
        assert "secret" not in json.dumps(thread_request)
        assert "Do not use tools" in thread_request["params"]["baseInstructions"]
        turn_request = next(item for item in process.requests if item.get("method") == "turn/start")
        assert turn_request["params"]["effort"] == "low"
        assert turn_request["params"]["outputSchema"] == schema
        assert turn_request["params"]["cwd"].startswith(str(codex_module.CODEX_RUNTIME_DIR))
        assert any(item.get("method") == "thread/unsubscribe" for item in process.requests)
    finally:
        client.close()


def test_codex_auth_errors_come_from_the_backend_without_prejudging_account_null(
    fake_codex, monkeypatch
) -> None:
    process = _FakeProcess(account_type=None)
    original_handle = process.handle

    def handle(message):
        if message.get("method") == "turn/start":
            process.requests.append(message)
            process.emit({"id": message["id"], "error": {
                "code": -32000, "message": "unauthorized synthetic-private-token",
            }})
        else:
            original_handle(message)

    process.handle = handle
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    try:
        with pytest.raises(APIError) as error:
            client.chat("Translate.", "Hello.", model="gpt-6-luna", reasoning_effort=None,
                        force_json=False, json_schema=None, timeout=2)
        assert error.value.kind is ErrorKind.AUTH
        assert "synthetic-private-token" not in str(error.value)
        methods = [
            message.get("method") for message in process.requests if "id" in message
        ]
        assert methods[:2] == ["initialize", "account/read"]
        assert "model/list" in methods
        assert "thread/start" in methods
        assert "turn/start" in methods
        assert process.poll() is not None
    finally:
        client.close()


def test_codex_empty_second_turn_does_not_reuse_first_turn_text(fake_codex, monkeypatch) -> None:
    client = CodexAppServerClient()
    try:
        assert client.chat(
            "system",
            "first",
            model="gpt-6-luna",
            reasoning_effort="low",
            force_json=False,
            json_schema=None,
            timeout=2,
        ) == '{"translation":"译文"}'
        process = _FakeProcess(turn_modes=["empty"])
        monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
        with pytest.raises(APIError) as error:
            client.chat(
                "system",
                "second",
                model="gpt-6-luna",
                reasoning_effort="low",
                force_json=False,
                json_schema=None,
                timeout=2,
            )
        assert error.value.kind is ErrorKind.EMPTY_CONTENT
    finally:
        client.close()


def test_codex_rejects_an_effort_not_advertised_for_the_selected_model(fake_codex) -> None:
    client = CodexAppServerClient()
    try:
        with pytest.raises(APIError) as error:
            client.chat(
                "system",
                "source",
                model="gpt-6-luna",
                reasoning_effort="ultra",
                force_json=False,
                json_schema=None,
                timeout=2,
            )
        assert error.value.kind is ErrorKind.BAD_REQUEST
        assert "thread/start" not in [m.get("method") for m in fake_codex[0].requests]
    finally:
        client.close()


def test_codex_catalog_follows_all_pages(fake_codex, monkeypatch) -> None:
    process = _FakeProcess(paginate=True)
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    try:
        assert [model.model for model in client.list_model_catalog(timeout=2)] == [
            "gpt-6-luna",
            "gpt-6-astra",
        ]
        pages = [
            request.get("params", {}).get("cursor")
            for request in process.requests
            if request.get("method") == "model/list"
        ]
        assert pages == [None, "page-2"]
    finally:
        client.close()


def test_codex_prompt_only_json_is_added_before_thread_start(fake_codex) -> None:
    client = CodexAppServerClient()
    try:
        client.chat(
            "Translate the supplied text.",
            "source",
            model="gpt-6-luna",
            reasoning_effort=None,
            force_json=True,
            json_schema=None,
            timeout=2,
        )
        process = fake_codex[0]
        thread_request = next(
            item for item in process.requests if item.get("method") == "thread/start"
        )
        turn_request = next(
            item for item in process.requests if item.get("method") == "turn/start"
        )
        assert "Return only one valid JSON value" in thread_request["params"]["developerInstructions"]
        assert "outputSchema" not in turn_request["params"]
    finally:
        client.close()


@pytest.mark.parametrize("account_type,requires_auth", [("apiKey", True), (None, False), (None, True), ("chatgpt", True)])
@pytest.mark.parametrize("provider", ["custom", "openai"])
def test_cc_switch_provider_auth_custom_models_and_schema_are_delegated(
    fake_codex, monkeypatch, account_type, requires_auth, provider
) -> None:
    process = _FakeProcess(
        account_type=account_type, requires_auth=requires_auth,
        config={"model_provider": provider, "model": "flash-test",
                "model_providers": {provider: {
                    "base_url": "https://gateway.invalid/v1", "wire_api": "responses",
                    "env_key": "CUSTOM_TOKEN", "experimental_bearer_token": "synthetic-secret",
                }}, "mcp_servers": {"private": {"enabled": True}}},
    )
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    schema = {"type": "object", "properties": {"translation": {"type": "string"}}, "required": ["translation"]}
    try:
        assert client.chat("Translate.", "Hello.", model="", reasoning_effort=None,
                           force_json=True, json_schema=schema, timeout=2) == '{"translation":"译文"}'
        assert list(client.model_catalog) == ["flash-test"]
        thread = next(m["params"] for m in process.requests if m.get("method") == "thread/start")
        turn = next(m["params"] for m in process.requests if m.get("method") == "turn/start")
        assert thread["model"] == turn["model"] == "flash-test"
        assert "modelProvider" not in thread
        assert "effort" not in turn  # No invented OpenAI capabilities for custom models.
        assert turn["outputSchema"]["additionalProperties"] is False
        assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert thread["config"]["mcp_servers"] == {"private": {"enabled": False}}
        assert all(value is False for value in thread["config"]["features"].values())
        assert "synthetic-secret" not in json.dumps(process.requests)
        assert not any(m.get("method") == "model/list" for m in process.requests)
    finally:
        client.close()


def test_cc_switch_changes_are_read_on_each_operation_without_recreating_the_client(fake_codex, monkeypatch):
    processes = []
    environments = []

    def popen(_args, **kwargs):
        number = len(processes) + 1
        process = _FakeProcess(account_type=None, requires_auth=False, config={
            "model_provider": f"custom-{number}", "model": f"flash-{number}",
            "model_providers": {f"custom-{number}": {"base_url": f"https://p{number}.invalid"}},
        })
        processes.append(process)
        environments.append(kwargs["env"])
        return process

    monkeypatch.setattr(codex_module.subprocess, "Popen", popen)
    client = CodexAppServerClient()
    try:
        monkeypatch.setenv("CUSTOM_TOKEN", "synthetic-first")
        assert client.list_models(timeout=2) == ["flash-1"]
        monkeypatch.setenv("CUSTOM_TOKEN", "synthetic-second")
        client.check_connection(timeout=2)
        client.chat("Translate.", "Hello.", model="", reasoning_effort=None,
                    force_json=False, json_schema=None, timeout=2)
        assert len(processes) == 3
        assert all(p.poll() is not None for p in processes[:-1])
        assert environments[0]["CUSTOM_TOKEN"] == "synthetic-first"
        assert environments[1]["CUSTOM_TOKEN"] == "synthetic-second"
        turn = next(m["params"] for m in processes[2].requests if m.get("method") == "turn/start")
        assert turn["model"] == "flash-3"
        assert list(client.model_catalog) == ["flash-3"]
    finally:
        client.close()


def test_custom_model_override_is_not_rejected_by_the_openai_catalog(fake_codex):
    client = CodexAppServerClient()
    try:
        client.chat("Translate.", "Hello.", model="manual-flash", reasoning_effort="high",
                    force_json=False, json_schema=None, timeout=2)
        turn = next(m["params"] for m in fake_codex[0].requests if m.get("method") == "turn/start")
        assert turn["model"] == "manual-flash" and turn["effort"] == "high"
    finally:
        client.close()


def test_official_default_without_an_explicit_config_model_uses_catalog_default(fake_codex, monkeypatch):
    process = _FakeProcess(config={"model_provider": "openai"}, paginate=True)
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    try:
        client.chat("Translate.", "Hello.", model="", reasoning_effort=None,
                    force_json=False, json_schema=None, timeout=2)
        turn = next(m["params"] for m in process.requests if m.get("method") == "turn/start")
        assert turn["model"] == "gpt-6-luna"
    finally:
        client.close()


def test_custom_provider_without_default_can_check_and_use_an_explicit_model(fake_codex, monkeypatch):
    processes = []

    def popen(*_args, **_kwargs):
        process = _FakeProcess(account_type=None, requires_auth=False, config={"model_provider": "custom"})
        processes.append(process)
        return process

    monkeypatch.setattr(codex_module.subprocess, "Popen", popen)
    client = CodexAppServerClient()
    try:
        assert client.list_models(timeout=2) == []
        client.check_connection(timeout=2)
        client.chat("Translate.", "Hello.", model="manual-flash", reasoning_effort=None,
                    force_json=False, json_schema=None, timeout=2)
        turn = next(m["params"] for m in processes[-1].requests if m.get("method") == "turn/start")
        assert turn["model"] == "manual-flash"
        assert "effort" not in turn
    finally:
        client.close()


def test_server_command_preserves_provider_selection_and_disables_tools(monkeypatch):
    monkeypatch.setattr(codex_module, "_command_for", lambda _path: "codex-test")
    command = codex_module._server_command("")
    assert not any("model_provider=" in item or "forced_login_method=" in item for item in command)
    for feature in ("shell_tool", "unified_exec", "plugins", "apps", "multi_agent", "hooks",
                    "code_mode", "computer_use", "browser_use", "view_image", "apply_patch_freeform",
                    "code_mode_host"):
        assert f"features.{feature}=false" in command
    assert 'web_search="disabled"' in command
    assert "notify=[]" in command and "project_doc_max_bytes=0" in command


def test_real_subtitle_schema_is_strictly_normalized_without_mutating_it() -> None:
    schema = _get_translate_schema()
    original = json.loads(json.dumps(schema))
    normalized = codex_module._normalize_output_schema(schema)
    object_nodes: list[dict] = []

    def visit(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                object_nodes.append(node)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(normalized)
    assert len(object_nodes) == 2
    assert all(node["additionalProperties"] is False for node in object_nodes)
    assert all(set(node.get("properties", {})) == set(node.get("required", [])) for node in object_nodes)
    assert schema == original
    assert "additionalProperties" not in schema


def test_codex_rejects_open_object_schema_instead_of_silently_changing_it() -> None:
    with pytest.raises(APIError) as error:
        codex_module._normalize_output_schema(
            {"type": "object", "properties": {}, "additionalProperties": True}
        )
    assert error.value.kind is ErrorKind.BAD_REQUEST


@pytest.mark.parametrize("mode", ["mismatch_thread", "mismatch_turn"])
def test_codex_rejects_completion_for_another_thread_or_turn(
    fake_codex, monkeypatch, mode
) -> None:
    process = _FakeProcess(turn_modes=[mode])
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    try:
        with pytest.raises(APIError) as error:
            client.chat(
                "system",
                "source",
                model="gpt-6-luna",
                reasoning_effort=None,
                force_json=False,
                json_schema=None,
                timeout=2,
            )
        assert error.value.kind is ErrorKind.SCHEMA
    finally:
        client.close()


def test_codex_rejects_server_tool_and_approval_requests(fake_codex, monkeypatch) -> None:
    process = _FakeProcess(turn_modes=["tool_request"])
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    try:
        with pytest.raises(APIError) as error:
            client.chat(
                "system",
                "source",
                model="gpt-6-luna",
                reasoning_effort=None,
                force_json=False,
                json_schema=None,
                timeout=2,
            )
        assert error.value.kind is ErrorKind.BAD_REQUEST
        assert process.poll() is not None
    finally:
        client.close()


def test_codex_cancellation_interrupts_a_blocked_reader(fake_codex, monkeypatch) -> None:
    process = _FakeProcess(delay_model_list=True)
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    failures: list[BaseException] = []

    def _list_models() -> None:
        try:
            client.list_model_catalog(timeout=10)
        except BaseException as error:
            failures.append(error)

    worker = threading.Thread(target=_list_models)
    worker.start()
    assert process.model_list_started.wait(timeout=2)
    client.cancel()
    worker.join(timeout=2)
    try:
        assert not worker.is_alive()
        assert failures and isinstance(failures[0], TranslationStoppedError)
        assert process.poll() is not None
    finally:
        client.close()


def test_codex_cancellation_interrupts_a_blocked_writer(fake_codex, monkeypatch) -> None:
    process = _FakeProcess(block_writes=True)
    monkeypatch.setattr(codex_module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    client = CodexAppServerClient()
    failures: list[BaseException] = []

    def _list_models() -> None:
        try:
            client.list_model_catalog(timeout=10)
        except BaseException as error:
            failures.append(error)

    worker = threading.Thread(target=_list_models)
    worker.start()
    assert process.write_started.wait(timeout=2)
    client.cancel()
    worker.join(timeout=2)
    try:
        assert not worker.is_alive()
        assert failures and isinstance(failures[0], TranslationStoppedError)
        assert process.poll() is not None
    finally:
        client.close()


def test_codex_timeout_cleans_runtime_and_a_later_request_can_restart(
    fake_codex, monkeypatch
) -> None:
    processes: list[_FakeProcess] = []
    working_dirs: list[Path] = []

    def _popen(_args, **kwargs):
        process = _FakeProcess(delay_model_list=not processes)
        processes.append(process)
        working_dirs.append(Path(kwargs["cwd"]))
        return process

    monkeypatch.setattr(codex_module.subprocess, "Popen", _popen)
    client = CodexAppServerClient()
    try:
        with pytest.raises(APIError) as error:
            client.list_model_catalog(timeout=0.35)
        assert error.value.kind is ErrorKind.TIMEOUT
        assert processes[0].poll() is not None
        assert not working_dirs[0].exists()
        assert [model.model for model in client.list_model_catalog(timeout=2)] == [
            "gpt-6-luna",
            "gpt-6-astra",
        ]
        assert len(processes) == 2
    finally:
        client.close()


def test_waiting_codex_caller_can_be_cancelled_without_taking_the_slot(
    fake_codex, monkeypatch
) -> None:
    processes: list[_FakeProcess] = []
    process_created = threading.Event()

    def _popen(_args, **_kwargs):
        process = _FakeProcess(delay_model_list=not processes)
        processes.append(process)
        process_created.set()
        return process

    monkeypatch.setattr(codex_module.subprocess, "Popen", _popen)
    first = CodexAppServerClient()
    second = CodexAppServerClient()
    first_failures: list[BaseException] = []
    second_failures: list[BaseException] = []
    second_started = threading.Event()

    def _run(client, failures, started=None):
        if started is not None:
            started.set()
        try:
            client.list_model_catalog(timeout=10)
        except BaseException as error:
            failures.append(error)

    first_worker = threading.Thread(target=_run, args=(first, first_failures))
    first_worker.start()
    assert process_created.wait(timeout=2)
    assert processes[0].model_list_started.wait(timeout=2)
    second_worker = threading.Thread(
        target=_run, args=(second, second_failures, second_started)
    )
    second_worker.start()
    assert second_started.wait(timeout=1)
    second.cancel()
    first.cancel()
    first_worker.join(timeout=2)
    second_worker.join(timeout=2)
    try:
        assert not first_worker.is_alive()
        assert not second_worker.is_alive()
        assert first_failures and isinstance(first_failures[0], TranslationStoppedError)
        assert second_failures and isinstance(second_failures[0], TranslationStoppedError)
        assert len(processes) == 1
    finally:
        first.close()
        second.close()


def test_codex_cli_falls_back_to_newest_default_install_when_path_is_missing(
    monkeypatch, tmp_path
) -> None:
    install_root = tmp_path / "OpenAI" / "Codex" / "bin"
    older = install_root / "older-hash" / "codex.exe"
    newer = install_root / "newer-hash" / "codex.exe"
    older.parent.mkdir(parents=True)
    newer.parent.mkdir(parents=True)
    older.write_text("stub", encoding="ascii")
    newer.write_text("stub", encoding="ascii")
    os.utime(older, ns=(1, 1))
    os.utime(newer, ns=(2, 2))
    monkeypatch.setattr(codex_module.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert Path(codex_module._command_for("")) == newer


def test_codex_turn_errors_use_embedded_http_status_without_leaking_unknown_labels() -> None:
    unauthorized = CodexAppServerClient._turn_error(
        {"httpConnectionFailed": {"httpStatusCode": 401}}
    )
    limited = CodexAppServerClient._turn_error(
        {"responseStreamConnectionFailed": {"httpStatusCode": 429}}
    )
    unknown = CodexAppServerClient._turn_error("private-server-message-with-secret")
    assert unauthorized.kind is ErrorKind.AUTH
    assert limited.kind is ErrorKind.RATE_LIMIT
    assert "private-server-message-with-secret" not in str(unknown)


def test_llm_client_validates_codex_json_locally(monkeypatch) -> None:
    client = LLMClient(
        APIConfig(provider=PROVIDER_CODEX_LOCAL, model="gpt-6-luna")
    )
    monkeypatch.setattr(client._codex, "chat", lambda *_args, **_kwargs: "not-json")
    try:
        with pytest.raises(APIError) as error:
            client.chat(
                "system",
                "source",
                RequestOptions(force_json=True, max_retries=1),
            )
        assert error.value.kind is ErrorKind.SCHEMA
    finally:
        client.close()


def test_codex_environment_preserves_provider_auth_and_routing_but_blocks_agent_hosts(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
    monkeypatch.setenv("CODEX_API_KEY", "codex-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://wrong.example")
    monkeypatch.setenv("CODEX_CODE_MODE_HOST", "https://wrong-host.example")
    monkeypatch.setenv("CODEX_HOME", "C:\\Users\\example\\.codex")
    monkeypatch.setenv("CUSTOM_PROVIDER_TOKEN", "custom-secret")

    env = codex_module._safe_environment()

    assert env["OPENAI_API_KEY"] == "openai-secret"
    assert env["CODEX_API_KEY"] == "codex-secret"
    assert env["OPENAI_BASE_URL"] == "https://wrong.example"
    assert env["CUSTOM_PROVIDER_TOKEN"] == "custom-secret"
    assert "CODEX_CODE_MODE_HOST" not in env
    assert env["CODEX_HOME"] == "C:\\Users\\example\\.codex"
