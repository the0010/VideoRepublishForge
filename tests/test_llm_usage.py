from __future__ import annotations

import json
import logging

from core.llm.client import LLMClient, parse_token_usage
from core.llm.types import APIConfig, PROVIDER_CODEX_LOCAL, RequestOptions


def test_parse_openai_chat_and_deepseek_usage_shapes():
    openai_usage = parse_token_usage(
        {
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 31,
                "total_tokens": 151,
                "prompt_tokens_details": {"cached_tokens": 80},
            }
        }
    )
    assert openai_usage == {
        "input_tokens": 120,
        "output_tokens": 31,
        "total_tokens": 151,
        "cache_hit_tokens": 80,
        "cache_miss_tokens": None,
    }

    deepseek_usage = parse_token_usage(
        {
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 31,
                "total_tokens": 151,
                "prompt_cache_hit_tokens": 80,
                "prompt_cache_miss_tokens": 40,
            }
        }
    )
    assert deepseek_usage["cache_hit_tokens"] == 80
    assert deepseek_usage["cache_miss_tokens"] == 40


def test_parse_responses_usage_and_reject_invalid_counts():
    responses_usage = parse_token_usage(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_tokens_details": {"cached_tokens": 70},
            }
        }
    )
    assert responses_usage["input_tokens"] == 100
    assert responses_usage["output_tokens"] == 20
    assert responses_usage["cache_hit_tokens"] == 70
    assert responses_usage["cache_miss_tokens"] is None

    invalid = parse_token_usage(
        {
            "usage": {
                "prompt_tokens": True,
                "completion_tokens": "20",
                "prompt_tokens_details": {"cached_tokens": -1},
                "cache_creation_input_tokens": 12,
            }
        }
    )
    assert all(value is None for value in invalid.values())
    assert all(value is None for value in parse_token_usage({}).values())


class _Response:
    status_code = 200
    headers = {}

    def __init__(self, data: dict):
        self.data = data
        self.text = json.dumps(data)

    def json(self):
        return self.data

    def close(self):
        return None


class _Session:
    def __init__(self, data: dict):
        self.data = data

    def post(self, *_args, **_kwargs):
        return _Response(self.data)

    def close(self):
        return None


def test_http_200_usage_is_visible_without_logging_prompt_or_key(caplog):
    client = LLMClient(
        APIConfig(
            base_url="https://example.invalid/v1",
            model="test-model",
            api_key="usage-test-secret",
        )
    )
    client._session = _Session(
        {
            "choices": [
                {"message": {"content": "safe result"}, "finish_reason": "stop"}
            ],
            "usage": {
                "prompt_tokens": 19,
                "completion_tokens": 4,
                "total_tokens": 23,
                "prompt_tokens_details": {"cached_tokens": 10},
            },
        }
    )
    with caplog.at_level(logging.INFO, logger="core.llm.client"):
        assert client.chat(
            "private system text",
            "private user text",
            RequestOptions(
                force_json=False, usage_context="视频投稿标题翻译与推荐"
            ),
        ) == "safe result"

    output = "\n".join(record.getMessage() for record in caplog.records)
    assert "API返回用量" in output
    assert "API返回用量 [视频投稿标题翻译与推荐]" in output
    assert "输入=19 tokens" in output
    assert "输出=4 tokens" in output
    assert "缓存命中=10 tokens" in output
    assert "缓存未命中=未提供 tokens" in output
    assert "private system text" not in output
    assert "private user text" not in output
    assert "usage-test-secret" not in output
    client.close()


def test_missing_usage_is_logged_as_not_provided(caplog):
    client = LLMClient(
        APIConfig(base_url="https://example.invalid/v1", model="test-model")
    )
    client._session = _Session(
        {"choices": [{"message": {"content": "safe result"}, "finish_reason": "stop"}]}
    )
    with caplog.at_level(logging.INFO, logger="core.llm.client"):
        client.chat("system", "user", RequestOptions(force_json=False))

    usage_line = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("API返回用量")
    )
    assert usage_line.count("未提供") == 5
    client.close()


def test_codex_app_server_reports_usage_as_unavailable(monkeypatch, caplog):
    client = LLMClient(
        APIConfig(provider=PROVIDER_CODEX_LOCAL, model="gpt-6-luna")
    )
    monkeypatch.setattr(
        client,
        "_chat_codex",
        lambda _options, _system_prompt, _user_prompt: "safe result",
    )
    with caplog.at_level(logging.INFO, logger="core.llm.client"):
        assert client.chat("system", "user", RequestOptions()) == "safe result"

    assert any(
        "Codex app-server 当前未提供可读取的 token usage" in record.getMessage()
        for record in caplog.records
    )
    client.close()
