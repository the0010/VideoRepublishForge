"""OpenCode Zen Responses API compatibility."""

from __future__ import annotations

from core.llm.client import LLMClient
from core.llm.types import (
    APIConfig,
    PROVIDER_OPENCODE_ZEN,
    RequestOptions,
)


class _Response:
    headers = {}
    status_code = 200
    text = '{"status": "completed"}'

    def json(self):
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"tsl": []}'}],
                }
            ],
        }


class _Session:
    def __init__(self):
        self.calls = []

    def post(self, url, json, headers, timeout):
        self.calls.append((url, json, headers, timeout))
        return _Response()


def test_muse_spark_uses_responses_api_and_its_structured_output_format():
    schema = {
        "type": "object",
        "properties": {"tsl": {"type": "array"}},
        "required": ["tsl"],
    }
    client = LLMClient(
        APIConfig(
            provider=PROVIDER_OPENCODE_ZEN,
            base_url="https://opencode.ai/zen/v1",
            model="muse-spark-1.3-contributor-free",
            try_schema_in_compatible=True,
            try_reasoning_effort=True,
        )
    )
    session = _Session()
    client._session = session

    result = client.chat(
        "Translate subtitles.",
        "Translate this.",
        RequestOptions(max_retries=1, json_schema=schema),
    )

    assert result == '{"tsl": []}'
    url, payload, _headers, _timeout = session.calls[0]
    assert url == "https://opencode.ai/zen/v1/responses"
    assert payload["instructions"] == "Translate subtitles."
    assert payload["input"] == "Translate this."
    assert "messages" not in payload
    assert payload["text"]["format"] == {
        "type": "json_schema",
        "name": "subtitle_translations",
        "strict": True,
        "schema": schema,
    }
    assert "response_format" not in payload
    assert "reasoning_effort" not in payload

    assert _headers["x-opencode-client"] == "desktop"
    assert _headers["x-opencode-session"].startswith("ses_")
    assert _headers["x-opencode-request"].startswith("msg_")
    client.chat("Translate subtitles.", "Another subtitle.", RequestOptions(max_retries=1))
    next_headers = session.calls[1][2]
    assert next_headers["x-opencode-session"] == _headers["x-opencode-session"]
    assert next_headers["x-opencode-request"] != _headers["x-opencode-request"]
    other = LLMClient(client.config)
    try:
        assert other._auth_headers(True)["x-opencode-session"] != _headers["x-opencode-session"]
        assert "x-opencode-session" not in other._auth_headers()
    finally:
        other.close()
