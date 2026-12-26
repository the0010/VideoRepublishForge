"""API configuration commands with masked secrets.

The persistent file and its schema are the existing ones (``core.llm.types.APIConfig``,
``local_data/config/api_config.json``). This module only adds a protocol view:

* ordinary views never contain a key: only ``configured`` flags;
* a key can be *submitted* (``secrets``) or *cleared* (``clear_secrets``); it is
  never echoed back and never logged;
* provider switching keeps the per-provider key tables exactly like the Qt form
  (``gui/api_settings_form.py``), so a configuration saved here opens unchanged in Qt.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import fields, replace
from typing import Any

from core.llm.types import (
    BACKUP_TRIGGERS,
    LOCAL_CLI_PROVIDERS,
    OPENAI_COMPATIBLE_PROVIDERS,
    PROVIDER_CODEX_LOCAL,
    PROVIDER_OPENCODE_LOCAL,
    PROVIDER_DEFAULTS,
    REQUEST_ENDPOINTS,
    APIConfig,
    resolved_backup_provider,
    canonical_provider,
)
from subforge_app.frontend_bridge.protocol import ProtocolError

from .documents import integer

logger = logging.getLogger(__name__)

#: Plain (non-secret) fields the front end may change.
EDITABLE_FIELDS = (
    "provider", "base_url", "request_endpoint", "model", "temperature", "timeout",
    "try_schema_in_compatible", "try_reasoning_effort", "reasoning_effort",
    "codex_cli_path", "opencode_cli_path", "custom_models",
    "backup_enabled", "backup_provider", "backup_base_url", "backup_request_endpoint",
    "backup_model", "backup_trigger", "auto_check_connection",
)
SECRET_FIELDS = ("api_key", "backup_api_key")
#: Listed on the page as "configure in the Qt front end"; values are preserved.
QT_ONLY_FIELDS = ("provider_api_keys", "backup_provider_api_keys", "backup_provider_base_urls")
_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_TEXT_LIMIT = 2048
MAX_CUSTOM_MODELS = 500
_EFFORT_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")


def provider_kind(name: str) -> str:
    """Which controls a provider needs: ``codex`` / ``opencode`` (a local CLI: no address or key), ``compatible`` (an
    OpenAI-style endpoint that may take ``json_schema`` and a reasoning effort) or ``hosted`` (a fixed service)."""
    if canonical_provider(name) == PROVIDER_CODEX_LOCAL:
        return "codex"
    if name == PROVIDER_OPENCODE_LOCAL:
        return "opencode"
    return "compatible" if name in OPENAI_COMPATIBLE_PROVIDERS else "hosted"


def _text(value: Any, name: str, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > _TEXT_LIMIT or "\x00" in value or "\n" in value or "\r" in value:
        raise ProtocolError("invalid_setting", f"{name} 必须是单行文字且不超过 {_TEXT_LIMIT} 个字符。")
    value = value.strip()
    if not value and not allow_empty:
        raise ProtocolError("invalid_setting", f"{name} 不能为空。")
    return value


def _url(value: Any, name: str) -> str:
    value = _text(value, name)
    if value and not value.lower().startswith(("http://", "https://")):
        raise ProtocolError("invalid_setting", f"{name} 必须以 http:// 或 https:// 开头。")
    return value


def _model_list(value: Any) -> list[str]:
    """The persisted custom model list: unique, non-empty, single-line, sorted like the Qt form."""
    if not isinstance(value, list) or len(value) > MAX_CUSTOM_MODELS:
        raise ProtocolError("invalid_setting", f"自定义模型列表必须是不超过 {MAX_CUSTOM_MODELS} 项的列表。")
    models: set[str] = set()
    for item in value:
        models.add(_text(item, "自定义模型", allow_empty=False))
    return sorted(models)


class ApiConfigService:
    """Authoritative in-memory copy of the API configuration, saved atomically."""

    def __init__(self, path: str | None = None, *, config: APIConfig | None = None) -> None:
        self._path = path
        self._config = config if config is not None else APIConfig.load(path)
        self.revision = 0

    # -- reads ---------------------------------------------------------------
    def current(self) -> APIConfig:
        """A private copy for freezing into a translation run snapshot."""
        return replace(self._config, provider_api_keys=dict(self._config.provider_api_keys),
                       backup_provider_api_keys=dict(self._config.backup_provider_api_keys),
                       backup_provider_base_urls=dict(self._config.backup_provider_base_urls),
                       custom_models=list(self._config.custom_models))

    def is_ready(self) -> bool:
        return self._config.is_ready()

    def get(self, payload: dict | None = None) -> dict:
        config = self._config
        return {
            "revision": self.revision,
            "ready": config.is_ready(),
            "config": {name: copy.deepcopy(getattr(config, name)) for name in EDITABLE_FIELDS},
            "secrets": {
                "api_key": {"configured": bool(config.api_key)},
                "backup_api_key": {"configured": bool(config.backup_api_key)},
            },
            "resolved_backup_provider": resolved_backup_provider(config),
            "providers": [
                {"name": name, "base_url": defaults.get("base_url", ""),
                 "model": defaults.get("model", ""), "local_cli": name in LOCAL_CLI_PROVIDERS,
                 "kind": provider_kind(name)}
                for name, defaults in PROVIDER_DEFAULTS.items()
            ],
            "request_endpoints": sorted(REQUEST_ENDPOINTS),
            "backup_triggers": list(BACKUP_TRIGGERS),
            "reasoning_efforts": list(_REASONING_EFFORTS),
            "qt_only_fields": list(QT_ONLY_FIELDS),
            "persistence": "saved",
        }

    # -- writes --------------------------------------------------------------
    def update(self, payload: dict) -> dict:
        expected = integer(payload.get("expected_revision"), "expected_revision")
        if expected != self.revision:
            raise ProtocolError("revision_conflict", "API 配置已变化，请刷新后重新提交。", actions=("refresh",))
        changes = payload.get("changes", {})
        secrets = payload.get("secrets", {})
        clear = payload.get("clear_secrets", [])
        if not isinstance(changes, dict) or not isinstance(secrets, dict) or not isinstance(clear, list):
            raise ProtocolError("invalid_argument", "API 配置更新的参数格式不正确。")
        if not changes and not secrets and not clear:
            raise ProtocolError("invalid_argument", "请提供要更新的 API 配置项。")
        if set(changes) - set(EDITABLE_FIELDS):
            raise ProtocolError("invalid_setting", "请求包含此前端不支持修改的 API 配置项。")
        if set(secrets) - set(SECRET_FIELDS) or any(item not in SECRET_FIELDS for item in clear):
            raise ProtocolError("invalid_setting", "请求包含未知的密钥项。")
        candidate = self.current()
        try:
            self._apply(candidate, changes, secrets, clear)
        except ProtocolError:
            raise
        try:
            candidate.save(self._path)
        except Exception as error:
            # Never include the exception text: it can echo paths, never keys.
            logger.warning("API 配置保存失败: %s", type(error).__name__)
            raise ProtocolError("api_config_save_failed", "API 配置保存失败，原配置未改变，请重试。", actions=("retry",)) from None
        self._config = candidate
        self.revision += 1
        return self.get()

    def _apply(self, config: APIConfig, changes: dict, secrets: dict, clear: list) -> None:
        defaults_of = PROVIDER_DEFAULTS
        # -- primary provider switch (mirrors ApiSettingsForm._on_provider_changed)
        if "provider" in changes:
            provider = canonical_provider(changes["provider"])
            if provider not in defaults_of:
                raise ProtocolError("invalid_setting", "未知的服务商。")
            if provider != config.provider:
                config.provider_api_keys[config.provider] = config.api_key
                defaults = defaults_of[provider]
                config.provider = provider
                config.api_key = config.provider_api_keys.get(provider, defaults.get("api_key", ""))
                if defaults.get("base_url") and "base_url" not in changes:
                    config.base_url = defaults["base_url"]
                if (defaults.get("model") or provider == PROVIDER_CODEX_LOCAL) and "model" not in changes:
                    config.model = defaults["model"]
                if provider == PROVIDER_CODEX_LOCAL and not config.try_reasoning_effort:
                    config.reasoning_effort = "low"
        for name in ("base_url",):
            if name in changes:
                config.base_url = _url(changes[name], name)
        if "request_endpoint" in changes:
            if changes["request_endpoint"] not in REQUEST_ENDPOINTS:
                raise ProtocolError("invalid_setting", "未知的请求端点类型。")
            config.request_endpoint = changes["request_endpoint"]
        if "model" in changes:
            config.model = _text(changes["model"], "model")
        for name in ("codex_cli_path", "opencode_cli_path"):
            if name in changes:
                setattr(config, name, _text(changes[name], name))
        if "temperature" in changes:
            value = changes["temperature"]
            if type(value) not in {int, float} or not 0 <= value <= 2:
                raise ProtocolError("invalid_setting", "temperature 必须在 0 到 2 之间。")
            config.temperature = float(value)
        if "timeout" in changes:
            config.timeout = integer(changes["timeout"], "timeout", minimum=5, maximum=3600)
        for name in ("try_schema_in_compatible", "try_reasoning_effort", "backup_enabled", "auto_check_connection"):
            if name in changes:
                if type(changes[name]) is not bool:
                    raise ProtocolError("invalid_setting", f"{name} 必须是开关值。")
                setattr(config, name, changes[name])
        if "custom_models" in changes:
            config.custom_models = _model_list(changes["custom_models"])
        if "reasoning_effort" in changes:
            effort = changes["reasoning_effort"]
            # Codex advertises its own per-model choices (A05), so any plain lowercase token is accepted.
            if not isinstance(effort, str) or not (effort in _REASONING_EFFORTS or _EFFORT_PATTERN.match(effort)):
                raise ProtocolError("invalid_setting", "未知的推理强度。")
            config.reasoning_effort = effort
        # -- backup provider (mirrors _switch_backup_provider)
        if "backup_provider" in changes:
            backup = canonical_provider(changes["backup_provider"])
            if backup != "" and backup not in defaults_of:
                raise ProtocolError("invalid_setting", "未知的备用服务商。")
            previous = resolved_backup_provider(config)
            config.backup_provider = backup
            current = resolved_backup_provider(config)
            if current != previous:
                config.backup_provider_api_keys[previous] = config.backup_api_key
                config.backup_provider_base_urls[previous] = config.backup_base_url
                defaults = defaults_of.get(current, {})
                config.backup_api_key = config.backup_provider_api_keys.get(current, defaults.get("api_key", ""))
                if "backup_base_url" not in changes:
                    config.backup_base_url = config.backup_provider_base_urls.get(current, defaults.get("base_url", ""))
                if current == PROVIDER_CODEX_LOCAL and "backup_model" not in changes:
                    config.backup_model = ""
                elif defaults.get("model") and "backup_model" not in changes and not config.backup_model:
                    config.backup_model = defaults["model"]
        if "backup_base_url" in changes:
            config.backup_base_url = _url(changes["backup_base_url"], "backup_base_url")
        if "backup_request_endpoint" in changes:
            if changes["backup_request_endpoint"] not in REQUEST_ENDPOINTS:
                raise ProtocolError("invalid_setting", "未知的备用请求端点类型。")
            config.backup_request_endpoint = changes["backup_request_endpoint"]
        if "backup_model" in changes:
            config.backup_model = _text(changes["backup_model"], "backup_model")
        if "backup_trigger" in changes:
            if changes["backup_trigger"] not in BACKUP_TRIGGERS:
                raise ProtocolError("invalid_setting", "未知的备用触发条件。")
            config.backup_trigger = changes["backup_trigger"]
        # -- secrets: submitted values replace, cleared values become empty
        for name in SECRET_FIELDS:
            if name in clear:
                setattr(config, name, "")
            if name in secrets:
                value = secrets[name]
                if not isinstance(value, str) or not value.strip() or len(value) > _TEXT_LIMIT or "\x00" in value:
                    raise ProtocolError("invalid_setting", "密钥必须是非空文字且不超过长度限制。")
                setattr(config, name, value.strip())
        # keep the per-provider tables in sync with the active values, like _apply()
        config.provider_api_keys[config.provider] = config.api_key
        active_backup = resolved_backup_provider(config)
        config.backup_provider_api_keys[active_backup] = config.backup_api_key
        config.backup_provider_base_urls[active_backup] = config.backup_base_url


def editable_field_names() -> tuple[str, ...]:
    known = {item.name for item in fields(APIConfig)}
    return tuple(name for name in EDITABLE_FIELDS if name in known)
