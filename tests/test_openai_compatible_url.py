"""OpenAI-Compatible selects the request route and matching wire format."""

from __future__ import annotations

import pytest

from core.llm.client import LLMClient
from core.llm.types import (
    APIConfig,
    PROVIDER_OPENAI_COMPATIBLE,
    REQUEST_ENDPOINT_CHAT,
    REQUEST_ENDPOINT_EXACT,
    REQUEST_ENDPOINT_RESPONSES,
    build_backup_config,
)


class _Response:
    status_code = 200
    text = ""

    def __init__(self, data: dict) -> None:
        self.data = data

    def json(self) -> dict:
        return self.data


class _Session:
    def __init__(self) -> None:
        self.post_urls: list[str] = []
        self.post_payloads: list[dict] = []
        self.get_urls: list[str] = []

    def post(self, url: str, **kwargs) -> _Response:
        self.post_urls.append(url)
        self.post_payloads.append(kwargs["json"])
        if url.endswith("/responses"):
            return _Response({"output": [{"type": "message", "content": [
                {"type": "output_text", "text": "translated"}
            ]}]})
        return _Response({"choices": [{"message": {"content": "translated"}}]})

    def get(self, url: str, **_kwargs) -> _Response:
        self.get_urls.append(url)
        return _Response({"data": [{"id": "test-model"}]})

    def close(self) -> None:
        pass


def _client(url: str, endpoint: str = REQUEST_ENDPOINT_CHAT) -> tuple[LLMClient, _Session]:
    client = LLMClient(APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        base_url=url,
        request_endpoint=endpoint,
        model="test-model",
    ))
    session = _Session()
    client._session.close()
    client._session = session
    return client, session


@pytest.mark.parametrize("base_url, endpoint, expected_url, response_format", [
    ("https://api.example.test", REQUEST_ENDPOINT_CHAT,
     "https://api.example.test/v1/chat/completions", False),
    ("https://api.example.test/v1", REQUEST_ENDPOINT_CHAT,
     "https://api.example.test/v1/chat/completions", False),
    ("https://api.example.test/v1", REQUEST_ENDPOINT_RESPONSES,
     "https://api.example.test/v1/responses", True),
    ("https://api.example.test/custom/chat", REQUEST_ENDPOINT_EXACT,
     "https://api.example.test/custom/chat", False),
    ("https://api.example.test/v1/responses", REQUEST_ENDPOINT_EXACT,
     "https://api.example.test/v1/responses", True),
])
def test_chat_selects_url_and_matching_request_format(
    base_url: str, endpoint: str, expected_url: str, response_format: bool,
) -> None:
    client, session = _client(base_url, endpoint)

    assert client.chat("system", "user") == "translated"
    assert session.post_urls == [expected_url]
    assert ("input" in session.post_payloads[0]) is response_format


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
def test_model_requests_use_sibling_models_route(endpoint: str) -> None:
    client, session = _client(f"https://api.example.test/v1/{endpoint}")

    client.check_connection()
    assert client.list_models() == ["test-model"]
    assert session.get_urls == ["https://api.example.test/v1/models"] * 2


def test_backup_uses_its_own_endpoint_selection() -> None:
    config = APIConfig(
        base_url="https://main.example.test/v1",
        request_endpoint=REQUEST_ENDPOINT_CHAT,
        backup_enabled=True,
        backup_provider=PROVIDER_OPENAI_COMPATIBLE,
        backup_base_url="https://backup.example.test/v1",
        backup_request_endpoint=REQUEST_ENDPOINT_RESPONSES,
        backup_model="test-model",
    )

    backup = build_backup_config(config)
    assert backup.request_endpoint == REQUEST_ENDPOINT_RESPONSES
    client, session = _client(backup.base_url, backup.request_endpoint)
    assert client.chat("system", "user") == "translated"
    assert session.post_urls == ["https://backup.example.test/v1/responses"]
