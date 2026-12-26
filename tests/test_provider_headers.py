"""provider 专属请求头的守卫。

这些头是「只对某一家服务商成立」的东西——OpenCode Zen 那个伪装成官方客户端的
User-Agent 尤其如此。每条用例都带正向对照：先证明该带的时候真的带上了，
再断言不该带的时候一个字都没漏出去。少了正向对照，
`assert "opencode" not in ua` 在整套机制被删掉时恒真。
"""

from __future__ import annotations

import pytest

from core.llm.client import LLMClient
from core.llm.types import (
    APIConfig,
    DEFAULT_USER_AGENT,
    PROVIDER_DEFAULTS,
    PROVIDER_LM_STUDIO,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_OPENCODE_ZEN,
    provider_extra_headers,
)

ZEN_URL = "https://opencode.ai/zen/v1"
#: 第三方服务商，用来验证 zen 的 UA 不会跟着跑到别人家去。
OTHER_URL = "https://api.siliconflow.cn/v1"


def _headers(provider: str, base_url: str, api_key: str = "sk-test") -> dict:
    config = APIConfig(provider=provider, base_url=base_url, api_key=api_key)
    return LLMClient(config)._auth_headers(content_type=True)


def test_opencode_zen_is_selectable() -> None:
    assert PROVIDER_OPENCODE_ZEN in PROVIDER_DEFAULTS


def test_zen_request_to_opencode_carries_the_opencode_user_agent() -> None:
    """正向对照：选了 Zen 又确实在打 opencode.ai 时，UA 必须能被网关认出来。"""
    headers = _headers(PROVIDER_OPENCODE_ZEN, ZEN_URL)
    assert "opencode" in headers["User-Agent"].lower()


@pytest.mark.parametrize(
    "provider, base_url",
    [
        # 选了 Zen，但请求发往别家（备用 API 会复用主 provider 名，正是这个形状）
        (PROVIDER_OPENCODE_ZEN, OTHER_URL),
        # 地址是 zen，但用户选的是通用兼容项——没选就不该替他伪装身份
        (PROVIDER_OPENAI_COMPATIBLE, ZEN_URL),
        (PROVIDER_OPENAI_COMPATIBLE, OTHER_URL),
        (PROVIDER_LM_STUDIO, "http://localhost:1234/v1"),
    ],
)
def test_opencode_identity_never_leaks_to_other_endpoints(
    provider: str, base_url: str
) -> None:
    headers = _headers(provider, base_url)
    assert headers["User-Agent"] == DEFAULT_USER_AGENT
    assert not any(key.startswith("x-opencode-") for key in headers)
    assert "opencode" not in " ".join(headers.values()).lower()


def test_lookalike_hostnames_do_not_get_the_zen_headers() -> None:
    """域名判断是精确匹配加子域，不是子串——``opencode.ai.evil.com`` 不算。"""
    for host in ("https://opencode.ai.evil.com/v1", "https://notopencode.ai/v1"):
        assert provider_extra_headers(PROVIDER_OPENCODE_ZEN, host) == {}
        assert not any(key.startswith("x-opencode-") for key in _headers(PROVIDER_OPENCODE_ZEN, host))
    # 正向对照：真子域仍然算
    assert provider_extra_headers(PROVIDER_OPENCODE_ZEN, "https://api.opencode.ai/v1")


def test_provider_headers_never_shadow_authorization_or_content_type() -> None:
    headers = _headers(PROVIDER_OPENCODE_ZEN, ZEN_URL, api_key="sk-REAL")
    assert headers["Authorization"] == "Bearer sk-REAL"
    assert headers["Content-Type"] == "application/json"


def test_malformed_base_url_yields_no_extra_headers() -> None:
    for bad in ("", "not a url", "http://"):
        assert provider_extra_headers(PROVIDER_OPENCODE_ZEN, bad) == {}


def test_legacy_zen_config_saved_as_compatible_is_migrated(tmp_path) -> None:
    """Zen 独立成项之前只能选 OpenAI-Compatible，按地址把这类配置认回来。"""
    path = tmp_path / "api_config.json"
    APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE, base_url=ZEN_URL, model="x"
    ).save(str(path))

    loaded = APIConfig.load(str(path))

    assert loaded.provider == PROVIDER_OPENCODE_ZEN
    assert "opencode" in _headers(loaded.provider, loaded.base_url)["User-Agent"].lower()


def test_migration_leaves_other_compatible_endpoints_alone(tmp_path) -> None:
    path = tmp_path / "api_config.json"
    APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE, base_url=OTHER_URL, model="x"
    ).save(str(path))

    assert APIConfig.load(str(path)).provider == PROVIDER_OPENAI_COMPATIBLE


def test_backup_leg_of_a_zen_config_does_not_send_the_opencode_user_agent() -> None:
    """主用 Zen、备用挂别家时，故障转移那一腿不能把 zen 的身份带过去。"""
    from subforge_app.translator import Translator

    config = APIConfig(
        provider=PROVIDER_OPENCODE_ZEN,
        base_url=ZEN_URL,
        api_key="sk-zen",
        backup_enabled=True,
        backup_base_url=OTHER_URL,
        backup_api_key="sk-other",
        backup_model="THUDM/GLM-Z1-9B-0414",
    )
    backup = Translator._build_backup_config(None, config)

    # 正向对照：主腿确实带着 zen 的 UA，两腿走的是同一套取头逻辑。
    assert "opencode" in _headers(config.provider, config.base_url)["User-Agent"].lower()

    backup_headers = LLMClient(backup)._auth_headers(content_type=True)
    assert backup_headers["User-Agent"] == DEFAULT_USER_AGENT
    assert "opencode" not in " ".join(backup_headers.values()).lower()
