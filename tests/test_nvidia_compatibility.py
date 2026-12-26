"""Offline contracts for NVIDIA NIM's OpenAI-compatible integration."""

from __future__ import annotations

import copy
import json

import pytest

from core.llm.client import LLMClient, is_official_nvidia_nim_endpoint
from core.llm.types import (
    PROVIDER_DEFAULTS,
    PROVIDER_NVIDIA_NIM,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_OPENCODE_ZEN,
    APIConfig,
    APIError,
    ErrorKind,
    RequestOptions,
)
from core.redaction import REDACTED, redact_text
from gui.api_settings_form import ApiSettingsForm
from subforge_app.translator import Translator

NVIDIA_URL = "https://integrate.api.nvidia.com/v1"
ZEN_URL = "https://opencode.ai/zen/v1"
GLM_MODEL = "z-ai/glm-5.3-flash"
LAGUNA_MODEL = "poolside/laguna-xs-2.1"


class _Response:
    def __init__(self, data: object, status_code: int = 200) -> None:
        self.data = data
        self.status_code = status_code
        self.text = json.dumps(data)
        self.headers: dict[str, str] = {}

    def json(self) -> object:
        return self.data


class _Session:
    def __init__(self, responses: list[_Response]) -> None:
        self.responses = iter(responses)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, **kwargs) -> _Response:
        self.calls.append((url, copy.deepcopy(kwargs)))
        return next(self.responses)

    def close(self) -> None:
        pass


def _success() -> _Response:
    return _Response({"choices": [{"message": {"content": "translated"}}]})


def _client(responses: list[_Response], **overrides) -> tuple[LLMClient, _Session]:
    values = {
        "provider": PROVIDER_NVIDIA_NIM,
        "base_url": NVIDIA_URL,
        "api_key": "nvapi-test-token-12345678",
        "model": GLM_MODEL,
    }
    values.update(overrides)
    client = LLMClient(APIConfig(**values))
    session = _Session(responses)
    client._session.close()
    client._session = session
    return client, session


def test_nvidia_provider_defaults_are_available() -> None:
    defaults = PROVIDER_DEFAULTS[PROVIDER_NVIDIA_NIM]

    assert defaults == {
        "base_url": NVIDIA_URL,
        "api_key": "",
        "model": GLM_MODEL,
    }


def test_nvidia_provider_round_trips_without_migrating_generic_configs(tmp_path) -> None:
    nvidia_path = tmp_path / "nvidia.json"
    nvidia = APIConfig(
        provider=PROVIDER_NVIDIA_NIM,
        base_url=NVIDIA_URL,
        api_key="nvapi-example-token-12345678",
        model=GLM_MODEL,
    )
    nvidia.save(str(nvidia_path))
    assert APIConfig.load(str(nvidia_path)) == nvidia

    generic_path = tmp_path / "generic.json"
    generic = APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        base_url=NVIDIA_URL,
        model=GLM_MODEL,
    )
    generic.save(str(generic_path))
    assert APIConfig.load(str(generic_path)).provider == PROVIDER_OPENAI_COMPATIBLE


@pytest.mark.parametrize(
    "url, expected",
    [
        (NVIDIA_URL, True),
        ("https://integrate.api.nvidia.com/v1/", True),
        ("https://integrate.api.nvidia.com.evil.test/v1", False),
        ("https://not-integrate.api.nvidia.com/v1", False),
        ("https://api.nvidia.com/v1", False),
        ("not a URL", False),
    ],
)
def test_official_nvidia_endpoint_matching_is_exact(url: str, expected: bool) -> None:
    assert is_official_nvidia_nim_endpoint(url) is expected


@pytest.mark.parametrize(
    "provider, base_url",
    [
        (PROVIDER_NVIDIA_NIM, NVIDIA_URL),
        (PROVIDER_NVIDIA_NIM, "https://nvidia-proxy.example/v1"),
        (PROVIDER_OPENAI_COMPATIBLE, NVIDIA_URL),
        # Backup configurations deliberately inherit the primary provider.
        (PROVIDER_OPENCODE_ZEN, NVIDIA_URL),
    ],
)
def test_nvidia_routes_explicitly_disable_streaming(
    provider: str, base_url: str
) -> None:
    client, session = _client(
        [_success()], provider=provider, base_url=base_url
    )

    assert client.chat("system", "user") == "translated"
    payload = session.calls[0][1]["json"]
    assert payload["stream"] is False


def test_zen_official_route_is_not_forced_to_nvidia_non_streaming() -> None:
    client, session = _client(
        [_success()], provider=PROVIDER_OPENCODE_ZEN, base_url=ZEN_URL
    )

    client.chat("system", "user")

    assert session.calls[0][1]["json"].get("stream") is not False


def test_nvidia_chat_payload_is_non_streaming_and_keeps_existing_defaults() -> None:
    client, session = _client([_success()])

    client.chat("system", "user", RequestOptions(max_tokens=0, force_json=False))

    url, call = session.calls[0]
    payload = call["json"]
    assert url == NVIDIA_URL + "/chat/completions"
    assert payload["stream"] is False
    assert "max_tokens" not in payload
    assert "response_format" not in payload
    assert "reasoning_effort" not in payload
    assert "top_p" not in payload
    assert call["headers"]["Authorization"] == "Bearer nvapi-test-token-12345678"
    assert not any(key.startswith("x-opencode-") for key in call["headers"])


def test_nvidia_default_json_payload_is_a_json_object() -> None:
    client, session = _client([_success()])

    client.chat("system", "user")

    assert session.calls[0][1]["json"]["response_format"] == {"type": "json_object"}


def test_nvidia_422_response_format_rejection_downgrades_once() -> None:
    client, session = _client(
        [
            _Response(
                {"detail": [{"loc": ["body", "response_format"]}]},
                status_code=422,
            ),
            _success(),
        ]
    )

    assert client.chat("system", "user") == "translated"
    assert len(session.calls) == 2
    assert "response_format" in session.calls[0][1]["json"]
    assert "response_format" not in session.calls[1][1]["json"]


def test_nvidia_unrelated_422_does_not_trigger_a_json_retry() -> None:
    client, session = _client(
        [_Response({"detail": [{"loc": ["body", "temperature"]}]}, status_code=422)]
    )

    with pytest.raises(APIError) as caught:
        client.chat("system", "user")

    assert caught.value.status_code == 422
    assert len(session.calls) == 1


def test_nvidia_authorization_failure_explains_403_without_echoing_body() -> None:
    client, session = _client(
        [_Response({"detail": "Authorization failed"}, status_code=403)]
    )

    with pytest.raises(APIError, match="NVIDIA 推理请求未获授权") as caught:
        client.chat("system", "user", RequestOptions(max_retries=3))

    assert caught.value.status_code == 403
    assert caught.value.kind is ErrorKind.AUTH
    assert "模型列表" in str(caught.value)
    assert "nvapi-test-token" not in str(caught.value)
    assert len(session.calls) == 1


def test_nvidia_other_403_keeps_generic_error() -> None:
    client, _session = _client(
        [_Response({"detail": "Different access policy"}, status_code=403)]
    )

    with pytest.raises(APIError) as caught:
        client.chat("system", "user")

    assert str(caught.value) == "HTTP 403（原始响应已省略）"


def test_nvidia_422_reasoning_rejection_removes_only_reasoning_effort() -> None:
    client, session = _client(
        [
            _Response(
                {"detail": [{"loc": ["body", "reasoning_effort"]}]},
                status_code=422,
            ),
            _success(),
        ],
        try_reasoning_effort=True,
    )

    assert client.chat("system", "user") == "translated"
    first_payload = session.calls[0][1]["json"]
    second_payload = session.calls[1][1]["json"]
    assert first_payload["reasoning_effort"] == "medium"
    assert "reasoning_effort" not in second_payload
    assert second_payload["response_format"] == {"type": "json_object"}


def test_nvidia_compatibility_downgrade_honors_a_single_request_budget() -> None:
    client, session = _client(
        [
            _Response(
                {"detail": [{"loc": ["body", "response_format"]}]},
                status_code=422,
            )
        ]
    )

    with pytest.raises(APIError, match="次数已达上限"):
        client.chat("system", "user", RequestOptions(max_total_attempts=1))

    assert len(session.calls) == 1


def test_official_laguna_clamps_temperature_without_mutating_config() -> None:
    client, session = _client(
        [_success()], model=LAGUNA_MODEL, temperature=1.5
    )

    client.chat("system", "user", RequestOptions(force_json=False))

    assert session.calls[0][1]["json"]["temperature"] == 1.0
    assert client.config.temperature == 1.5


def test_official_laguna_rejects_an_excessive_explicit_token_limit() -> None:
    client, session = _client([_success()], model=LAGUNA_MODEL)

    with pytest.raises(APIError, match="16384"):
        client.chat("system", "user", RequestOptions(max_tokens=16_385))

    assert session.calls == []


def test_custom_nvidia_proxy_keeps_its_own_parameter_rules() -> None:
    client, session = _client(
        [_success()],
        base_url="https://nvidia-proxy.example/v1",
        model=LAGUNA_MODEL,
        temperature=1.5,
    )

    client.chat("system", "user", RequestOptions(max_tokens=20_000, force_json=False))

    payload = session.calls[0][1]["json"]
    assert payload["stream"] is False
    assert payload["temperature"] == 1.5
    assert payload["max_tokens"] == 20_000


def test_zen_primary_nvidia_backup_uses_the_backup_credential_and_non_streaming() -> None:
    primary = APIConfig(
        provider=PROVIDER_OPENCODE_ZEN,
        base_url=ZEN_URL,
        api_key="zen-key",
        model="ling-3.0-flash-fin-free",
        backup_enabled=True,
        backup_base_url=NVIDIA_URL,
        backup_api_key="nvapi-backup-token-12345678",
        backup_model=GLM_MODEL,
    )
    backup = Translator._build_backup_config(None, primary)
    client, session = _client([_success()], **backup.__dict__)

    client.chat("system", "user")

    call = session.calls[0][1]
    assert call["json"]["stream"] is False
    assert call["headers"]["Authorization"] == "Bearer nvapi-backup-token-12345678"
    assert not any(key.startswith("x-opencode-") for key in call["headers"])


def test_nvidia_provider_has_its_own_key_without_overwriting_another_provider(qtbot) -> None:
    config = APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        base_url="https://gateway.example/v1",
        api_key="existing-user-key",
        model="custom-model",
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)

    form.provider_combo.setCurrentText(PROVIDER_NVIDIA_NIM)

    assert form.base_url_edit.text() == NVIDIA_URL
    assert form.model_picker.current_model() == GLM_MODEL
    assert form.api_key_edit.text() == ""
    assert config.provider_api_keys[PROVIDER_OPENAI_COMPATIBLE] == "existing-user-key"
    form.provider_combo.setCurrentText(PROVIDER_OPENAI_COMPATIBLE)
    assert form.api_key_edit.text() == "existing-user-key"


def test_bare_nvidia_token_is_redacted() -> None:
    token = "nvapi-FAKE_TOKEN-12345678"
    rendered = redact_text("upstream echoed " + token)

    assert REDACTED in rendered
    assert token not in rendered
