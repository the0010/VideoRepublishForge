from __future__ import annotations

import json
import logging
import threading
from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4
from typing import List, Optional
from urllib.parse import urlparse

import requests

from core.redaction import redact_text
from core.llm.codex_app_server import CodexAppServerClient, CodexModel
from core.llm.opencode_cli import OpenCodeCLIClient
from core.llm.types import (
    APIConfig,
    APIError,
    DEFAULT_USER_AGENT,
    ErrorKind,
    OPENAI_COMPATIBLE_PROVIDERS,
    PROVIDER_NVIDIA_NIM,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_OPENCODE_ZEN,
    PROVIDER_CODEX_LOCAL,
    PROVIDER_OPENCODE_LOCAL,
    LOCAL_CLI_PROVIDERS,
    REQUEST_ENDPOINT_CHAT,
    REQUEST_ENDPOINT_EXACT,
    REQUEST_ENDPOINT_RESPONSES,
    RequestOptions,
    RETRYABLE_STATUS_CODES,
    TranslationStoppedError,
    _wait_interruptible,
    compute_backoff,
    kind_for_status,
    parse_retry_after,
    provider_extra_headers,
)

logger = logging.getLogger(__name__)

# Connection checks are independent of translation requests, which continue to
# use APIConfig.timeout.  A slow /models endpoint should not time out at 10 s.
DEFAULT_CONNECTION_CHECK_TIMEOUT = 30

#: 取消后等待请求线程收尾的时间上限；等不到也不阻塞用户，响应由线程自己关闭。
_ABANDON_JOIN_SECONDS = 1.0

_NVIDIA_NIM_HOST = "integrate.api.nvidia.com"
_NVIDIA_LAGUNA_XS_MODEL = "poolside/laguna-xs-2.1"
_NVIDIA_LAGUNA_XS_MAX_TOKENS = 16_384


def is_official_nvidia_nim_endpoint(base_url: str) -> bool:
    """Return whether ``base_url`` targets NVIDIA's hosted NIM endpoint.

    The hostname comparison is deliberately exact: a user-configured gateway
    may be OpenAI-compatible, but it must not inherit NVIDIA-only constraints
    merely because its name contains the official hostname.
    """
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host == _NVIDIA_NIM_HOST


def _uses_nvidia_non_streaming(provider: str, base_url: str) -> bool:
    """Whether a chat request must explicitly opt out of streaming.

    Existing generic configurations that point at NVIDIA's official hostname
    need the same protection as the new provider.  Conversely, a user who
    chose the NVIDIA provider for a compatible reverse proxy still gets the
    standard ``stream=False`` field without receiving NVIDIA-only limits.
    """
    return provider == PROVIDER_NVIDIA_NIM or is_official_nvidia_nim_endpoint(base_url)


def _structured_error_mentions_parameter(value: object, parameter: str) -> bool:
    """Conservatively inspect structured API error location fields only."""
    parameter = parameter.lower()

    def _matches(candidate: object) -> bool:
        if isinstance(candidate, str):
            return parameter in candidate.lower()
        if isinstance(candidate, (list, tuple)):
            return any(_matches(item) for item in candidate)
        return False

    if isinstance(value, dict):
        for key in ("param", "parameter", "field", "loc", "path"):
            if _matches(value.get(key)):
                return True
        return any(
            _structured_error_mentions_parameter(value.get(key), parameter)
            for key in ("detail", "error", "errors")
            if key in value
        )
    if isinstance(value, list):
        return any(_structured_error_mentions_parameter(item, parameter) for item in value)
    return False


def _nvidia_422_rejects_parameter(response, parameter: str) -> bool:
    """Recognize an NVIDIA validation error without inspecting arbitrary text."""
    if getattr(response, "status_code", None) != 422:
        return False
    try:
        return _structured_error_mentions_parameter(response.json(), parameter)
    except (AttributeError, TypeError, ValueError):
        return False



def _close_quietly(response) -> None:
    try:
        response.close()
    except Exception as error:  # pragma: no cover - 关闭失败不影响取消结果
        logger.debug("关闭被放弃的响应时出错: %s", error)


def parse_token_usage(response_data: object) -> dict[str, Optional[int]]:
    """Normalize common OpenAI-compatible, DeepSeek, and Responses usage fields."""
    usage = response_data.get("usage") if isinstance(response_data, dict) else None
    if not isinstance(usage, dict):
        usage = {}

    def valid_count(*values: object) -> Optional[int]:
        for value in values:
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return None

    prompt_details = usage.get("prompt_tokens_details")
    input_details = usage.get("input_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    input_details = input_details if isinstance(input_details, dict) else {}
    return {
        "input_tokens": valid_count(usage.get("prompt_tokens"), usage.get("input_tokens")),
        "output_tokens": valid_count(
            usage.get("completion_tokens"), usage.get("output_tokens")
        ),
        "total_tokens": valid_count(usage.get("total_tokens")),
        "cache_hit_tokens": valid_count(
            usage.get("prompt_cache_hit_tokens"),
            usage.get("cache_read_input_tokens"),
            usage.get("cache_read_tokens"),
            prompt_details.get("cached_tokens"),
            input_details.get("cached_tokens"),
            prompt_details.get("cache_read_input_tokens"),
            input_details.get("cache_read_input_tokens"),
        ),
        "cache_miss_tokens": valid_count(
            usage.get("prompt_cache_miss_tokens"),
            usage.get("cache_miss_input_tokens"),
            prompt_details.get("cache_miss_tokens"),
            input_details.get("cache_miss_tokens"),
        ),
    }


def _usage_value(value: Optional[int]) -> str:
    return str(value) if value is not None else "未提供"


def _log_token_usage(response_data: object, context: str | None = None) -> None:
    usage = parse_token_usage(response_data)
    logger.info(
        "API返回用量%s | 输入=%s tokens | 输出=%s tokens | 总计=%s tokens | "
        "缓存命中=%s tokens | 缓存未命中=%s tokens",
        f" [{context}]" if context else "",
        _usage_value(usage["input_tokens"]),
        _usage_value(usage["output_tokens"]),
        _usage_value(usage["total_tokens"]),
        _usage_value(usage["cache_hit_tokens"]),
        _usage_value(usage["cache_miss_tokens"]),
    )


class LLMClient:
    """统一的大模型 API 客户端。

    负责 chat/completions、/models 列表、连通性检查以及请求取消。
    所有与服务器通信的逻辑集中于此，避免在翻译器、上下文分析器、
    设置对话框中重复实现 HTTP 请求与重试。
    """

    MAX_JSON_SCHEMA_FAILURES = 3

    def __init__(self, config: APIConfig):
        self.config = config
        self._lock = threading.Lock()
        self._session = requests.Session()
        self._cancelled = False
        self._json_schema_failures = 0
        self.request_limiter = None
        # Local conversation identity; never reuse another application's session.
        self._opencode_session_id = f"ses_{uuid4().hex}"
        self._codex = CodexAppServerClient(config.codex_cli_path)
        self._opencode = OpenCodeCLIClient(config.opencode_cli_path)

    def cancel(self):
        """Cancel any in-flight HTTP request by closing the session.

        取消是**粘性**的：``_cancelled`` 置位后，后续每一次请求都会立刻抛
        :class:`TranslationStoppedError`。这是刻意的——停止之后翻译循环可能还
        会发出几次请求，快速失败比再打一次服务端更可取。想让同一个实例继续被
        使用，必须显式调用 :meth:`resume`。
        """
        with self._lock:
            self._cancelled = True
            old = self._session
            self._session = requests.Session()
        try:
            old.close()
        except Exception as e:
            logger.debug("关闭旧 session 时出错: %s", e)
        self._codex.cancel()
        self._opencode.cancel()

    def resume(self) -> None:
        """解除 :meth:`cancel` 留下的粘性取消状态，让实例重新可用。

        ``cancel()`` 已经换上了新的 ``Session``，所以复位标志就足够；不复位就
        没有任何入口能让客户端复活，实例只能丢弃重建。
        """
        with self._lock:
            self._cancelled = False
        self._codex.resume()
        self._opencode.resume()

    def close(self):
        with self._lock:
            self._session.close()
        self._codex.close()
        self._opencode.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _base_url(self) -> str:
        return self.config.base_url.rstrip("/")

    def _models_url(self) -> str:
        base_url = self._base_url()
        if self.config.provider == PROVIDER_OPENAI_COMPATIBLE:
            for suffix in ("/chat/completions", "/responses"):
                if base_url.endswith(suffix):
                    base_url = base_url[: -len(suffix)]
                    break
            if (self.config.request_endpoint != REQUEST_ENDPOINT_EXACT
                    and not base_url.endswith("/v1")):
                base_url = f"{base_url}/v1"
        return f"{base_url}/models"

    def _auth_headers(self, content_type: bool = False) -> dict:
        headers = {"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT}
        # provider 专属头先落，Content-Type / Authorization 后落：这张表由代码写死，
        # 但让它有机会覆盖鉴权头没有任何好处。
        extra_headers = provider_extra_headers(self.config.provider, self.config.base_url)
        headers.update(extra_headers)
        if content_type and self.config.provider == PROVIDER_OPENCODE_ZEN and extra_headers:
            # One identity per client, one message identity per logical chat call.
            # chat() builds headers outside its retry loop, preserving both on retries.
            headers.update({
                "x-opencode-session": self._opencode_session_id,
                "x-opencode-request": f"msg_{uuid4().hex}",
                "x-opencode-client": "desktop",
            })
        if content_type:
            headers["Content-Type"] = "application/json"
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def _active_session(self):
        """Return the current active session under lock."""
        with self._lock:
            if self._cancelled:
                raise TranslationStoppedError("请求已被终止")
            return self._session

    def _request_slot(self, stop_checker=None):
        # The permit lives on the physical HTTP thread, including after its
        # caller cancels. A late response must not free capacity prematurely.
        if self.request_limiter is None:
            return nullcontext()
        return self.request_limiter.slot(
            lambda: self._cancelled or (stop_checker and stop_checker())
        )

    def _error_response_body(self, body: str, limit: int) -> str:
        """Redact the complete upstream body before applying display limits."""
        return redact_text(
            body or "",
            extra_secrets=(self.config.api_key, self.config.backup_api_key),
        )[:limit]

    @staticmethod
    def _response_summary(data: object, raw_length: int) -> str:
        """Return diagnostic metadata without logging model output or reasoning."""
        try:
            choices = data.get("choices") if isinstance(data, dict) else None
            choice = choices[0] if isinstance(choices, list) and choices else {}
            message = choice.get("message") if isinstance(choice, dict) else {}
            content = message.get("content") if isinstance(message, dict) else None
            has_reasoning = isinstance(message, dict) and bool(
                message.get("reasoning_content") or message.get("reasoning")
            )
            finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
            content_length = len(content) if isinstance(content, str) else 0
            return (
                f"bytes={raw_length} | choices={len(choices) if isinstance(choices, list) else 0} "
                f"| content_length={content_length} | has_reasoning={has_reasoning} "
                f"| finish_reason={finish_reason!r}"
            )
        except Exception:
            return f"bytes={raw_length} | response metadata unavailable"

    @staticmethod
    def _matches_json_schema(value: object, schema: dict) -> bool:
        """Validate the small JSON-schema subset used by structured responses."""
        expected_type = schema.get("type")
        if expected_type == "object":
            if not isinstance(value, dict):
                return False
            if any(key not in value for key in schema.get("required", [])):
                return False
            return all(
                key not in value or LLMClient._matches_json_schema(value[key], child_schema)
                for key, child_schema in schema.get("properties", {}).items()
            )
        if expected_type == "array":
            return isinstance(value, list) and all(
                LLMClient._matches_json_schema(item, schema.get("items", {}))
                for item in value
            )
        if expected_type == "string":
            return isinstance(value, str)
        if expected_type == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        return True

    @staticmethod
    def _retry_after(resp) -> Optional[float]:
        """读取响应里的 Retry-After，服务端没给就返回 None。"""
        try:
            return parse_retry_after(resp.headers.get("Retry-After"))
        except Exception:
            return None

    def _mark_json_schema_unsupported(self, reason: str) -> None:
        """Use json_object for all later calls made through this client."""
        self._json_schema_failures = self.MAX_JSON_SCHEMA_FAILURES
        logger.info("json_schema 能力失败，后续切换 json_object | 原因: %s", reason)

    def check_connection(self, timeout: int = DEFAULT_CONNECTION_CHECK_TIMEOUT) -> None:
        """Check the selected provider's model endpoint without sending a translation."""
        if self.config.provider == PROVIDER_OPENCODE_LOCAL:
            with self._request_slot():
                self._opencode.check_connection(timeout=timeout)
            return
        if self.config.provider == PROVIDER_CODEX_LOCAL:
            if self._cancelled:
                raise TranslationStoppedError("请求已被终止")
            with self._request_slot():
                self._codex.check_connection(timeout=timeout)
            return
        url = self._models_url()
        logger.info("GET %s", url)
        try:
            with self._request_slot():
                session = self._active_session()
                r = session.get(url, headers=self._auth_headers(), timeout=timeout)
        except requests.exceptions.ConnectionError as e:
            raise APIError(
                f"无法连接服务器 (请检查 Base URL: {self.config.base_url})\n{str(e)[:200]}",
                fatal=True,
                kind=ErrorKind.NETWORK,
            ) from e
        except requests.exceptions.Timeout:
            raise APIError(
                f"连接检查超时 ({timeout}s): {url}",
                fatal=False,
                kind=ErrorKind.TIMEOUT,
            ) from None
        except requests.exceptions.RequestException as e:
            raise APIError(
                f"连接检查失败: {str(e)[:200]}",
                fatal=True,
                kind=ErrorKind.NETWORK,
            ) from e
        except TranslationStoppedError:
            raise

        # 只记录状态与长度：/models 的响应可能带回服务端自定义正文。
        logger.info("HTTP %s | 响应长度: %s", r.status_code, len(r.text or ""))
        if r.status_code == 200:
            return
        if r.status_code in RETRYABLE_STATUS_CODES:
            raise APIError(
                f"连接检查遇到可重试 HTTP {r.status_code}",
                fatal=False,
                kind=kind_for_status(r.status_code),
                status_code=r.status_code,
                retry_after=self._retry_after(r),
            )
        body = self._error_response_body(r.text or "", 300)
        raise APIError(
            f"连接检查失败: HTTP {r.status_code}\n{body}",
            fatal=True,
            kind=kind_for_status(r.status_code),
            status_code=r.status_code,
        )


    def list_models(self, timeout: int = 10) -> List[str]:
        """拉取服务器模型列表，返回去重后的模型 id 列表。"""
        if self.config.provider == PROVIDER_OPENCODE_LOCAL:
            return self._opencode.list_models(timeout=timeout)
        if self.config.provider == PROVIDER_CODEX_LOCAL:
            if self._cancelled:
                raise TranslationStoppedError("请求已被终止")
            return self._codex.list_models(timeout=timeout)
        url = self._models_url()
        logger.info("GET %s", url)
        try:
            session = self._active_session()
            r = session.get(url, headers=self._auth_headers(), timeout=timeout)
        except requests.exceptions.ConnectionError as e:
            raise APIError(
                f"无法连接服务器 (请检查 Base URL: {self.config.base_url})\n{str(e)[:200]}",
                fatal=True,
                kind=ErrorKind.NETWORK,
            ) from e
        except requests.exceptions.Timeout:
            raise APIError(
                f"请求超时 ({timeout}s): {url}",
                fatal=False,
                kind=ErrorKind.TIMEOUT,
            ) from None
        except requests.exceptions.RequestException as e:
            raise APIError(
                f"网络错误: {str(e)[:300]}",
                fatal=False,
                kind=ErrorKind.NETWORK,
            ) from e
        except TranslationStoppedError:
            raise

        if r.status_code != 200:
            body = self._error_response_body(r.text or "", 200)
            raise APIError(
                f"HTTP {r.status_code} — {body}",
                fatal=True,
                kind=kind_for_status(r.status_code),
                status_code=r.status_code,
                retry_after=self._retry_after(r),
            )

        try:
            data = r.json()
        except ValueError as e:
            raise APIError(
                f"/models 响应不是有效 JSON（响应长度: {len(r.text or '')}）",
                fatal=True,
                kind=ErrorKind.BAD_REQUEST,
            ) from e

        if (
            not isinstance(data, dict)
            or "data" not in data
            or not isinstance(data["data"], list)
        ):
            raise APIError(
                "响应缺少 data[] 数组，不是 OpenAI /models 格式",
                fatal=True,
                kind=ErrorKind.BAD_REQUEST,
            )

        ids: List[str] = []
        seen = set()
        for item in data["data"]:
            if isinstance(item, dict) and "id" in item:
                mid = str(item["id"]).strip()
                if mid and mid not in seen:
                    ids.append(mid)
                    seen.add(mid)
        logger.info("提取到 %s 个模型 id", len(ids))
        return ids

    def list_model_catalog(self, timeout: int = 10) -> list[CodexModel]:
        """Return dynamic Codex model capabilities for settings controls."""
        if self.config.provider == PROVIDER_CODEX_LOCAL:
            if self._cancelled:
                raise TranslationStoppedError("请求已被终止")
            return self._codex.list_model_catalog(timeout=timeout)
        return [
            CodexModel(model_id, model_id, (), "")
            for model_id in self.list_models(timeout=timeout)
        ]

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        options: Optional[RequestOptions] = None,
    ) -> str:
        """发送文本补全请求并返回模型文本内容。"""
        options = options or RequestOptions()
        if self.config.provider in LOCAL_CLI_PROVIDERS:
            result = self._chat_codex(options, system_prompt, user_prompt)
            logger.info(
                "API返回用量%s | %s 当前未提供可读取的 token usage",
                f" [{options.usage_context}]" if options.usage_context else "",
                "OpenCode CLI" if self.config.provider == PROVIDER_OPENCODE_LOCAL else "Codex app-server",
            )
            return result
        # Muse Spark is exposed by OpenCode Zen through the OpenAI Responses API;
        # its chat/completions route returns a generic HTTP 500.
        uses_responses_api = (
            self.config.provider == PROVIDER_OPENCODE_ZEN
            and self.config.model.startswith("muse-spark-")
        )
        if self.config.provider == PROVIDER_OPENAI_COMPATIBLE:
            endpoint = self.config.request_endpoint
            if endpoint not in (REQUEST_ENDPOINT_CHAT, REQUEST_ENDPOINT_RESPONSES,
                                REQUEST_ENDPOINT_EXACT):
                endpoint = REQUEST_ENDPOINT_CHAT
            if endpoint == REQUEST_ENDPOINT_EXACT:
                url = self.config.base_url.strip()
                uses_responses_api = urlparse(url).path.rstrip("/").endswith("/responses")
            else:
                base_url = self._base_url()
                if not base_url.endswith("/v1"):
                    base_url = f"{base_url}/v1"
                url = f"{base_url}/{endpoint}"
                uses_responses_api = endpoint == REQUEST_ENDPOINT_RESPONSES
        else:
            endpoint = "responses" if uses_responses_api else "chat/completions"
            url = f"{self._base_url()}/{endpoint}"
        logger.info(
            "URL: %s | Model: %s | MaxRetries: %s | MaxTotalAttempts: %s",
            url,
            self.config.model,
            options.max_retries,
            options.max_total_attempts,
        )

        headers = self._auth_headers(content_type=True)

        temperature = (
            options.temperature
            if options.temperature is not None
            else self.config.temperature
        )
        is_official_nvidia_laguna = (
            is_official_nvidia_nim_endpoint(self.config.base_url)
            and self.config.model == _NVIDIA_LAGUNA_XS_MODEL
        )
        if (
            is_official_nvidia_laguna
            and isinstance(temperature, (int, float))
            and not isinstance(temperature, bool)
        ):
            bounded_temperature = min(max(temperature, 0.0), 1.0)
            if bounded_temperature != temperature:
                logger.info(
                    "NVIDIA Laguna temperature limited to its supported 0-1 range"
                )
            temperature = bounded_temperature
        if uses_responses_api:
            payload = {
                "model": self.config.model or "default",
                "instructions": system_prompt,
                "input": user_prompt,
                "temperature": temperature,
            }
        else:
            payload = {
                "model": self.config.model or "default",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature,
            }

        if _uses_nvidia_non_streaming(self.config.provider, self.config.base_url):
            # NVIDIA's hosted service does not have one universal streaming
            # default across all models.  State the protocol explicitly rather
            # than relying on the server default; this also covers a backup
            # endpoint that inherited its primary provider name.
            payload["stream"] = False

        # 只有显式配置了正数上限才发 ``max_tokens``。推理模型把思考算进同一个
        # 预算，写死一个上限时最常见的失败不是"回复太长"，而是模型还没开始写
        # 译文就被截断（``finish_reason="length"`` + 空内容 / 半截 JSON）。
        # 单次请求的兜底交给 ``timeout``，它按时间计，不受思考长度影响。
        max_tokens = (
            options.max_tokens
            if options.max_tokens is not None
            else self.config.max_tokens
        )
        if (
            is_official_nvidia_laguna
            and isinstance(max_tokens, (int, float))
            and not isinstance(max_tokens, bool)
            and max_tokens > _NVIDIA_LAGUNA_XS_MAX_TOKENS
        ):
            raise APIError(
                "NVIDIA Laguna max_tokens 不能超过 16384，请降低输出上限。",
                fatal=True,
                kind=ErrorKind.BAD_REQUEST,
            )
        if max_tokens and max_tokens > 0:
            payload["max_output_tokens" if uses_responses_api else "max_tokens"] = max_tokens
        else:
            logger.info("不限制 max_tokens，仅由 timeout 兜底")

        force_json = (
            options.force_json
            if options.force_json is not None
            else self.config.force_json
        )
        if force_json:
            if (
                options.json_schema
                and self._json_schema_failures < self.MAX_JSON_SCHEMA_FAILURES
                and (
                    self.config.provider not in OPENAI_COMPATIBLE_PROVIDERS
                    or self.config.try_schema_in_compatible
                )
            ):
                json_schema_format = {
                    "type": "json_schema",
                    "name": "subtitle_translations",
                    "strict": True,
                    "schema": options.json_schema,
                }
                if uses_responses_api:
                    payload["text"] = {"format": json_schema_format}
                else:
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": json_schema_format,
                    }
                logger.info(
                    "使用 json_schema 模式 (已累计失败 %s 次)",
                    self._json_schema_failures,
                )
            else:
                if uses_responses_api:
                    payload["text"] = {"format": {"type": "json_object"}}
                else:
                    payload["response_format"] = {"type": "json_object"}
                logger.info("使用 json_object 模式")

        if (
            self.config.provider in OPENAI_COMPATIBLE_PROVIDERS
            and self.config.try_reasoning_effort
            and not uses_responses_api
        ):
            payload["reasoning_effort"] = self.config.reasoning_effort
            logger.info("使用 reasoning_effort: %s", self.config.reasoning_effort)

        # Track the existing compatibility fallbacks separately:
        # json_schema -> json_object -> prompt-only JSON.
        response_format_downgrades = 0
        reasoning_effort_downgraded = False
        last_error: Optional[APIError] = None
        attempt = 0
        # 至少发一次：``max_retries <= 0`` 原本会跳过整个循环，最后抛一个既没有
        # kind 也没有 status_code 的「未知错误」，把主备切换决策带偏。
        effective_max = max(1, options.max_retries)
        hard_attempt_limit = options.max_total_attempts
        if hard_attempt_limit is not None:
            if (
                isinstance(hard_attempt_limit, bool)
                or not isinstance(hard_attempt_limit, int)
                or hard_attempt_limit <= 0
            ):
                raise ValueError("max_total_attempts 必须是正整数或 None")
        timeout = options.timeout if options.timeout is not None else self.config.timeout
        stop_checker = options.stop_checker

        def _can_retry() -> bool:
            """Whether another physical request fits both retry budgets."""
            return attempt < effective_max and (
                hard_attempt_limit is None or attempt < hard_attempt_limit
            )

        def _compatibility_budget_exhausted(kind: ErrorKind) -> APIError:
            """Return the local failure used when a downgrade cannot make a retry."""
            return APIError(
                "请求尝试次数已达上限，未执行兼容性降级后的额外请求。",
                fatal=False,
                kind=kind,
            )

        while _can_retry():
            attempt += 1
            if stop_checker and stop_checker():
                raise TranslationStoppedError("请求已被终止")

            logger.info("尝试 %s/%s ...", attempt, effective_max)

            resp_box: list = []
            err_box: list = []
            done_event = threading.Event()
            # 取消后到达的响应没有任何人再去读它。没有这个旗标，它就一直挂着一条
            # 连接不放；requests 也不保证换掉 session 能打断已在飞行中的请求，
            # 所以关闭动作必须由「先到者」执行，而不是只在主流程里做一次。
            abandoned = threading.Event()
            box_lock = threading.Lock()

            def _do_request():
                try:
                    with self._request_slot(stop_checker):
                        session = self._active_session()
                        r = session.post(
                            url,
                            json=payload,
                            headers=headers,
                            timeout=timeout,
                        )
                    with box_lock:
                        orphaned = abandoned.is_set()
                        if not orphaned:
                            resp_box.append(r)
                    if orphaned:
                        _close_quietly(r)
                except TranslationStoppedError as ex:
                    err_box.append(ex)
                except Exception as ex:
                    err_box.append(ex)
                finally:
                    done_event.set()

            t = threading.Thread(target=_do_request, daemon=True)
            t.start()

            def _abandon_in_flight_request():
                """放弃这次请求：关掉已到达的响应，并给工作线程一点收尾时间。"""
                abandoned.set()
                with box_lock:
                    pending = list(resp_box)
                    resp_box.clear()
                for response in pending:
                    _close_quietly(response)
                t.join(timeout=_ABANDON_JOIN_SECONDS)

            try:
                while not done_event.wait(timeout=0.2):
                    if stop_checker and stop_checker():
                        logger.info("请求被用户终止，正在取消连接...")
                        self.cancel()
                        _abandon_in_flight_request()
                        raise TranslationStoppedError("请求已被终止")
            except TranslationStoppedError:
                raise

            if stop_checker and stop_checker():
                _abandon_in_flight_request()
                raise TranslationStoppedError("请求已被终止")

            if err_box:
                e = err_box[0]
                if isinstance(e, requests.exceptions.ConnectionError):
                    logger.info(
                        "连接错误 (尝试 %s/%s): %s",
                        attempt,
                        effective_max,
                        str(e)[:200],
                    )
                    last_error = APIError(
                        f"无法连接服务器 (尝试 {attempt}/{effective_max})\n"
                        f"请检查 Base URL: {self.config.base_url}\n{str(e)[:200]}",
                        fatal=True,
                        kind=ErrorKind.NETWORK,
                    )
                    if _can_retry():
                        wait = compute_backoff(attempt)
                        logger.info("等待 %.1fs 后重试...", wait)
                        _wait_interruptible(wait, stop_checker)
                        continue
                    logger.info("重试耗尽，最终错误: %s", last_error)
                    raise last_error

                if isinstance(e, requests.exceptions.Timeout):
                    logger.info(
                        "超时错误 (尝试 %s/%s): timeout=%ss",
                        attempt,
                        effective_max,
                        timeout,
                    )
                    last_error = APIError(
                        f"请求超时 ({timeout}s) (尝试 {attempt}/{effective_max})",
                        fatal=False,
                        kind=ErrorKind.TIMEOUT,
                    )
                    if _can_retry():
                        wait = compute_backoff(attempt)
                        logger.info("等待 %.1fs 后重试...", wait)
                        _wait_interruptible(wait, stop_checker)
                        continue
                    logger.info("重试耗尽，最终错误: %s", last_error)
                    raise last_error

                if isinstance(e, requests.exceptions.RequestException):
                    logger.info("网络错误: %s", str(e)[:300])
                    raise APIError(
                        f"网络错误: {str(e)[:300]}",
                        fatal=False,
                        kind=ErrorKind.NETWORK,
                    ) from e

                raise e

            resp = resp_box[0]

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as e:
                    raise APIError(
                        f"响应不是有效 JSON（响应长度: {len(resp.text or '')}）",
                        fatal=True,
                        kind=ErrorKind.SCHEMA,
                    ) from e
                logger.info("HTTP 200 响应收到 | %s", self._response_summary(data, len(resp.text or "")))
                _log_token_usage(data, options.usage_context)
                if uses_responses_api:
                    try:
                        output = data["output"]
                        content = "\n".join(
                            part["text"]
                            for item in output
                            if isinstance(item, dict) and item.get("type") == "message"
                            for part in item.get("content", [])
                            if isinstance(part, dict)
                            and part.get("type") == "output_text"
                            and isinstance(part.get("text"), str)
                        )
                    except (KeyError, TypeError) as e:
                        raise APIError(
                            f"无法读取 Responses 输出 ({e})（原始响应已省略）",
                            fatal=True,
                            kind=ErrorKind.SCHEMA,
                        ) from e
                    finish_reason = data.get("status") if isinstance(data, dict) else None
                    has_reasoning = any(
                        isinstance(item, dict) and item.get("type") == "reasoning"
                        for item in output
                    )
                else:
                    try:
                        choice = data["choices"][0]
                        message = choice["message"]
                        content = message["content"]
                    except (KeyError, IndexError, TypeError) as e:
                        raise APIError(
                            f"无法读取 message ({e})（原始响应已省略）",
                            fatal=True,
                            kind=ErrorKind.SCHEMA,
                        ) from e
                    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
                    has_reasoning = bool(
                        message.get("reasoning_content") or message.get("reasoning")
                    )
                logger.info("HTTP 200 finish_reason=%r", finish_reason)
                current_format = (
                    payload.get("text", {}).get("format", {})
                    if uses_responses_api
                    else payload.get("response_format", {})
                )
                using_json_schema = (
                    isinstance(current_format, dict)
                    and current_format.get("type") == "json_schema"
                )

                schema_failure = ""
                if using_json_schema:
                    if not isinstance(content, str) or not content.strip():
                        schema_failure = "空内容"
                    else:
                        try:
                            parsed_content = json.loads(content)
                        except (TypeError, ValueError):
                            schema_failure = "内容不是有效 JSON"
                        else:
                            if parsed_content == options.json_schema:
                                schema_failure = "返回了 schema 回显"
                            elif not self._matches_json_schema(parsed_content, options.json_schema or {}):
                                schema_failure = "内容未通过结构校验"
                if schema_failure:
                    self._mark_json_schema_unsupported(schema_failure)
                    if (
                        hard_attempt_limit is not None
                        and attempt >= hard_attempt_limit
                    ):
                        raise _compatibility_budget_exhausted(ErrorKind.SCHEMA)
                    if uses_responses_api:
                        payload["text"] = {"format": {"type": "json_object"}}
                    else:
                        payload["response_format"] = {"type": "json_object"}
                    response_format_downgrades += 1
                    effective_max += 1
                    continue

                only_reasoning = (
                    not isinstance(content, str) or not content.strip()
                ) and has_reasoning
                if (
                    finish_reason == "length"
                    and only_reasoning
                    and not reasoning_effort_downgraded
                    and "reasoning_effort" in payload
                    and isinstance(current_format, dict)
                    and current_format.get("type") == "json_object"
                ):
                    logger.info("仅返回 reasoning 且长度截断，移除 reasoning_effort 后重试")
                    if (
                        hard_attempt_limit is not None
                        and attempt >= hard_attempt_limit
                    ):
                        raise _compatibility_budget_exhausted(ErrorKind.EMPTY_CONTENT)
                    payload.pop("reasoning_effort", None)
                    reasoning_effort_downgraded = True
                    effective_max += 1
                    continue

                if not isinstance(content, str) or not content.strip():
                    detail = (
                        f"模型因长度限制返回空内容 (finish_reason={finish_reason})；"
                        f"本地未设 max_tokens，上限来自服务端，可减小单批字幕数或降低推理强度"
                        if finish_reason == "length"
                        else f"模型返回了空内容 (finish_reason={finish_reason})"
                    )
                    last_error = APIError(
                        detail, fatal=False, kind=ErrorKind.EMPTY_CONTENT
                    )
                    if _can_retry():
                        # 与连接错误/超时/可重试状态码三个分支对齐：空内容通常
                        # 是模型侧瞬时过载，裸 continue 会连续打三枪，也压缩了
                        # 用户按停止的窗口。
                        wait = compute_backoff(attempt)
                        logger.info("空内容，等待 %.1fs 后重试...", wait)
                        _wait_interruptible(wait, stop_checker)
                        continue
                    raise last_error
                return content.strip()

            nvidia_response_format_rejection = (
                is_official_nvidia_nim_endpoint(self.config.base_url)
                and _nvidia_422_rejects_parameter(resp, "response_format")
            )
            if (
                (resp.status_code == 400 or nvidia_response_format_rejection)
                and response_format_downgrades < 2
                and ("text" in payload if uses_responses_api else "response_format" in payload)
            ):
                # Raw bodies are only used by the pre-existing HTTP 400
                # compatibility path.  A 422 must identify the rejected
                # parameter in structured location fields before it can
                # trigger a retry.
                body = (resp.text or "").lower() if resp.status_code == 400 else ""
                current_format = (
                    payload.get("text", {}).get("format", {})
                    if uses_responses_api
                    else payload.get("response_format", {})
                )
                was_json_schema = (
                    isinstance(current_format, dict)
                    and current_format.get("type") == "json_schema"
                )
                # OpenCode Zen may hide a provider's json_schema rejection
                # behind this generic 400.  Treat it as a format rejection only
                # while json_schema is active; a generic failure from
                # json_object may have an unrelated upstream cause.
                zen_schema_rejection = (
                    was_json_schema and "upstream request failed" in body
                )
                if (
                    nvidia_response_format_rejection
                    or "response_format" in body
                    or "json_object" in body
                    or "json_schema" in body
                    or zen_schema_rejection
                ):
                    logger.info(
                        "HTTP %s 响应，降级 response_format | 响应长度: %s | 响应体已省略",
                        resp.status_code,
                        len(resp.text or ""),
                    )
                    if was_json_schema:
                        self._mark_json_schema_unsupported(
                            f"HTTP {resp.status_code} response_format"
                        )
                    if (
                        hard_attempt_limit is not None
                        and attempt >= hard_attempt_limit
                    ):
                        raise _compatibility_budget_exhausted(ErrorKind.BAD_REQUEST)
                    if was_json_schema:
                        if uses_responses_api:
                            payload["text"] = {"format": {"type": "json_object"}}
                        else:
                            payload["response_format"] = {"type": "json_object"}
                    else:
                        payload.pop("text" if uses_responses_api else "response_format", None)
                    response_format_downgrades += 1
                    effective_max += 1
                    continue

            nvidia_reasoning_rejection = (
                is_official_nvidia_nim_endpoint(self.config.base_url)
                and _nvidia_422_rejects_parameter(resp, "reasoning_effort")
            )
            if (
                (resp.status_code == 400 or nvidia_reasoning_rejection)
                and not reasoning_effort_downgraded
                and "reasoning_effort" in payload
            ):
                body = (resp.text or "").lower() if resp.status_code == 400 else ""
                if (
                    nvidia_reasoning_rejection
                    or "reasoning_effort" in body
                    or "reasoning" in body
                ):
                    logger.info(
                        "HTTP %s 响应，降级移除 reasoning_effort | 响应长度: %s",
                        resp.status_code,
                        len(resp.text or ""),
                    )
                    if (
                        hard_attempt_limit is not None
                        and attempt >= hard_attempt_limit
                    ):
                        raise _compatibility_budget_exhausted(ErrorKind.BAD_REQUEST)
                    payload.pop("reasoning_effort", None)
                    reasoning_effort_downgraded = True
                    effective_max += 1
                    continue

            if resp.status_code in RETRYABLE_STATUS_CODES:
                logger.info(
                    "可重试 HTTP %s (尝试 %s/%s) | 响应长度: %s | 响应体已省略",
                    resp.status_code,
                    attempt,
                    effective_max,
                    len(resp.text or ""),
                )
                retry_after = self._retry_after(resp)
                last_error = APIError(
                    f"HTTP {resp.status_code} (尝试 {attempt}/{effective_max})"
                    "（原始响应已省略）",
                    fatal=False,
                    kind=kind_for_status(resp.status_code),
                    status_code=resp.status_code,
                    retry_after=retry_after,
                )
                if _can_retry():
                    wait = compute_backoff(attempt, retry_after=retry_after)
                    logger.info("等待 %.1fs 后重试...", wait)
                    _wait_interruptible(wait, stop_checker)
                    continue
                logger.info("重试耗尽，最终错误: %s", last_error)
                raise last_error

            logger.info(
                "不可重试 HTTP %s | 响应长度: %s | 响应体已省略",
                resp.status_code,
                len(resp.text or ""),
            )
            if resp.status_code == 403 and is_official_nvidia_nim_endpoint(
                self.config.base_url
            ):
                try:
                    detail = resp.json().get("detail")
                except (AttributeError, TypeError, ValueError):
                    detail = None
                if isinstance(detail, str) and detail.strip().lower() == "authorization failed":
                    raise APIError(
                        "NVIDIA 推理请求未获授权 (HTTP 403)。请核对或重新生成 API 密钥，"
                        "并确认账户有该模型的推理权限；模型列表可匿名访问，不能验证密钥。",
                        fatal=True,
                        kind=ErrorKind.AUTH,
                        status_code=403,
                    )
            raise APIError(
                f"HTTP {resp.status_code}（原始响应已省略）",
                fatal=True,
                kind=kind_for_status(resp.status_code),
                status_code=resp.status_code,
            )

        logger.info("所有重试均失败，返回最后错误")
        raise last_error or APIError("未知错误", fatal=False)

    def _chat_codex(
        self, options: RequestOptions, system_prompt: str, user_prompt: str
    ) -> str:
        """Run a text request through the selected official local CLI."""
        force_json = (
            options.force_json
            if options.force_json is not None
            else self.config.force_json
        )
        timeout = options.timeout if options.timeout is not None else self.config.timeout
        reasoning_effort = (
            self.config.reasoning_effort if self.config.try_reasoning_effort else None
        )
        adapter = self._opencode if self.config.provider == PROVIDER_OPENCODE_LOCAL else self._codex
        label = "OpenCode" if self.config.provider == PROVIDER_OPENCODE_LOCAL else "Codex"
        max_attempts = max(1, options.max_retries)
        if options.max_total_attempts is not None:
            if (
                isinstance(options.max_total_attempts, bool)
                or not isinstance(options.max_total_attempts, int)
                or options.max_total_attempts <= 0
            ):
                raise ValueError("max_total_attempts 必须是正整数或 None")
            max_attempts = min(max_attempts, options.max_total_attempts)

        last_error: Optional[APIError] = None
        for attempt in range(1, max_attempts + 1):
            if options.stop_checker and options.stop_checker():
                raise TranslationStoppedError("请求已被终止")
            try:
                with self._request_slot(options.stop_checker):
                    content = adapter.chat(
                        system_prompt,
                        user_prompt,
                        model=self.config.model,
                        reasoning_effort=reasoning_effort,
                        force_json=force_json,
                        json_schema=options.json_schema,
                        timeout=timeout,
                        stop_checker=options.stop_checker,
                    )
                if force_json:
                    try:
                        parsed = json.loads(content)
                    except (TypeError, ValueError) as error:
                        raise APIError(
                            f"{label} 返回内容不是有效 JSON。",
                            kind=ErrorKind.SCHEMA,
                        ) from error
                    if options.json_schema and not self._matches_json_schema(
                        parsed, options.json_schema
                    ):
                        raise APIError(
                            f"{label} 返回的 JSON 未通过所需结构校验。",
                            kind=ErrorKind.SCHEMA,
                        )
                return content
            except TranslationStoppedError:
                raise
            except APIError as error:
                last_error = error
                if error.kind not in {
                    ErrorKind.RATE_LIMIT,
                    ErrorKind.SERVER_ERROR,
                    ErrorKind.NETWORK,
                    ErrorKind.TIMEOUT,
                    ErrorKind.EMPTY_CONTENT,
                } or attempt >= max_attempts:
                    raise
                wait = compute_backoff(attempt, retry_after=error.retry_after)
                logger.info("%s 请求失败，将在 %.1fs 后重试 (attempt %s/%s)", label, wait, attempt, max_attempts)
                _wait_interruptible(
                    wait,
                    lambda: self._cancelled
                    or (options.stop_checker and options.stop_checker()),
                )
        raise last_error or APIError(f"{label} 请求未完成。", kind=ErrorKind.UNKNOWN)


def check_api_connection(
    config: APIConfig, *, timeout: int = DEFAULT_CONNECTION_CHECK_TIMEOUT
) -> None:
    """Check one provider using a short-lived client and a config snapshot.

    The caller may pass the primary config or ``build_backup_config(config)``.
    An :class:`APIError` describes failure; success returns ``None``.  The
    check's timeout never changes the timeout used by translation requests.
    """
    client = LLMClient(replace(config))
    try:
        client.check_connection(timeout=timeout)
    finally:
        client.close()
