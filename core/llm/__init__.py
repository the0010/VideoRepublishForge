"""LLM 接入层的公共导出面。

`LLMClient` 是这里唯一昂贵的名字：`core.llm.client` 依赖 `requests`，而
`requests` 会连带拖进 urllib3、http.client 和 importlib.metadata，本机实测约
0.29 秒。这个代价原本落在**每一个** `core.llm` 的导入者身上——包括只想要
`APIConfig` 的 `gui.main_window`：`from core.llm.types import APIConfig` 也要先
执行父包的 `__init__`。桌面程序启动时不发任何请求，这 0.29 秒纯属白等。

所以 `LLMClient` 改成 PEP 562 的模块级 `__getattr__` 惰性导入：
`from core.llm import LLMClient` 与 `core.llm.LLMClient` 的写法一个字都不用改，
但 `requests` 推迟到第一次真正取这个名字时才进来。

代价是导入期错误的暴露时机变了：`core.llm.client` 里的语法错误、缺依赖等问题
不再在 `import core.llm` 时抛出，而是在第一次访问 `LLMClient` 时。`__all__`
未变，`from core.llm import *` 仍会把它拉进来（并在那一刻付掉导入代价）。

注意这条路径干净了不等于启动不再导入 `requests`：`subforge_app.components`
的 `__init__` 仍然 eager 导入 `.providers`，而后者 import requests，
`core.subtitle_checks.dictionaries` 与 `gui.pages.components_settings_page`
都会走到那里。所以本次改动在 `import gui.main_window` 的总耗时上量不出差别，
省下的那份代价要等组件层也照此办理才兑现得了。钉住这条边的是
`tests/test_lazy_imports.py`。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.llm.types import (
    APIConfig,
    APIError,
    BACKUP_TRIGGER_ANY_ERROR,
    BACKUP_TRIGGER_NEVER,
    BACKUP_TRIGGER_TRANSPORT_ONLY,
    BACKUP_TRIGGERS,
    CONTENT_ERROR_KINDS,
    DEFAULT_USER_AGENT,
    ErrorKind,
    LOCAL_CODEX_PROVIDERS,
    NON_FAILOVER_KINDS,
    OPENAI_COMPATIBLE_PROVIDERS,
    PROVIDER_DEFAULTS,
    PROVIDER_CODEX_LOCAL,
    PROVIDER_OPENCODE_LOCAL,
    PROVIDER_EXTRA_HEADERS,
    PROVIDER_LM_STUDIO,
    PROVIDER_NVIDIA_NIM,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_OPENCODE_ZEN,
    RETRYABLE_STATUS_CODES,
    RequestOptions,
    TRANSPORT_ERROR_KINDS,
    TranslationStoppedError,
    classify_error,
    build_backup_config,
    compute_backoff,
    has_backup_configuration,
    kind_for_status,
    parse_retry_after,
    provider_extra_headers,
    resolved_backup_provider,
    _wait_interruptible,
)

if TYPE_CHECKING:  # 类型检查器和 IDE 照常看得见这个名字。
    from core.llm.client import LLMClient

#: 惰性导出：名字 -> 它所在的子模块。往这里加名字之前先确认该子模块真的贵，
#: 便宜的模块直接在上面 import 更省事，也不用付「错误延后暴露」这个代价。
_LAZY_EXPORTS = {"LLMClient": "core.llm.client"}


def __getattr__(name: str):
    """PEP 562：只有真的去取 `LLMClient` 时才导入 `core.llm.client`。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    # 缓存到模块全局：第二次访问就不再走 __getattr__，也不再查 sys.modules。
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


__all__ = [
    "LLMClient",
    "APIConfig",
    "APIError",
    "ErrorKind",
    "RequestOptions",
    "TranslationStoppedError",
    "_wait_interruptible",
    "classify_error",
    "compute_backoff",
    "kind_for_status",
    "parse_retry_after",
    "PROVIDER_DEFAULTS",
    "PROVIDER_CODEX_LOCAL",
    "PROVIDER_OPENCODE_LOCAL",
    "LOCAL_CODEX_PROVIDERS",
    "PROVIDER_EXTRA_HEADERS",
    "PROVIDER_LM_STUDIO",
    "PROVIDER_NVIDIA_NIM",
    "PROVIDER_OPENAI_COMPATIBLE",
    "PROVIDER_OPENCODE_ZEN",
    "OPENAI_COMPATIBLE_PROVIDERS",
    "DEFAULT_USER_AGENT",
    "provider_extra_headers",
    "resolved_backup_provider",
    "has_backup_configuration",
    "build_backup_config",
    "RETRYABLE_STATUS_CODES",
    "TRANSPORT_ERROR_KINDS",
    "NON_FAILOVER_KINDS",
    "CONTENT_ERROR_KINDS",
    "BACKUP_TRIGGER_TRANSPORT_ONLY",
    "BACKUP_TRIGGER_ANY_ERROR",
    "BACKUP_TRIGGER_NEVER",
    "BACKUP_TRIGGERS",
]
