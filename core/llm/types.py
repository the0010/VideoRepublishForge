from __future__ import annotations

import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional
from urllib.parse import urlparse, urlsplit

# 落盘位置由 subforge_app.local_data_paths 统一定义（现行位置 local_data/config/）。
# 这里不再自己从 __file__ 推算：路径散在两个模块里，搬一次目录就会漏改一处，
# 而漏改的后果是密钥写进旧位置、下次启动读不到。
from subforge_app.local_data_paths import API_CONFIG_PATH

_DEFAULT_CONFIG_PATH = str(API_CONFIG_PATH)
logger = logging.getLogger(__name__)


def _atomic_write(path: Path, payload: bytes) -> None:
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


class TranslationStoppedError(Exception):
    """当用户请求停止翻译时，跨调用栈传播的信号异常。"""


class ErrorKind(str, Enum):
    """一次 API 失败的结构化归因。

    重试与主备切换都按 kind 决策；靠子串匹配错误文案判断故障类型会被响应
    长度、token 数、超时秒数这类无关数字误触发，所以抛错点必须把它已经
    知道的信息带出来，而不是丢进字符串里。
    """

    AUTH = "auth"                    # 401/403：凭据或权限问题
    BAD_REQUEST = "bad_request"      # 400/404/422：请求本身不合法
    RATE_LIMIT = "rate_limit"        # 429
    SERVER_ERROR = "server_error"    # 5xx
    NETWORK = "network"              # 连不上
    TIMEOUT = "timeout"              # 超时 / 408
    EMPTY_CONTENT = "empty_content"  # HTTP 200 但模型没给内容
    SCHEMA = "schema"                # 结构化输出被拒绝或不合规
    VALIDATION = "validation"        # 内容拿到了但没通过译文校验
    UNKNOWN = "unknown"


#: 传输层/服务端故障：主 API 确实不可用，换备用有意义。
TRANSPORT_ERROR_KINDS = frozenset({
    ErrorKind.RATE_LIMIT,
    ErrorKind.SERVER_ERROR,
    ErrorKind.NETWORK,
    ErrorKind.TIMEOUT,
})

#: 请求体问题在备用 API 上仍会失败；主 API 的凭据失效不代表备用凭据也失效。
NON_FAILOVER_KINDS = frozenset({ErrorKind.BAD_REQUEST})

#: 模型输出质量问题：值得升温重试，但换到更弱的备用模型通常更差。
CONTENT_ERROR_KINDS = frozenset({
    ErrorKind.EMPTY_CONTENT,
    ErrorKind.SCHEMA,
    ErrorKind.VALIDATION,
})


class APIError(RuntimeError):
    """API 调用错误。

    ``fatal`` 是历史字段，仅表示"重试同一请求大概率无意义"；真正的重试与
    主备决策请读 ``kind``。``status_code`` 与 ``retry_after`` 在抛出点已知
    时一并带上，避免调用方再去解析文案。
    """

    def __init__(
        self,
        message: str,
        fatal: bool = False,
        *,
        kind: "ErrorKind" = ErrorKind.UNKNOWN,
        status_code: Optional[int] = None,
        retry_after: Optional[float] = None,
    ):
        super().__init__(message)
        self.fatal = fatal
        self.kind = kind
        self.status_code = status_code
        self.retry_after = retry_after


def kind_for_status(status_code: int) -> ErrorKind:
    """把 HTTP 状态码映射成 :class:`ErrorKind`。"""
    if status_code in (401, 403, 407):
        return ErrorKind.AUTH
    if status_code == 429:
        return ErrorKind.RATE_LIMIT
    if status_code in (408, 425, 499):
        return ErrorKind.TIMEOUT
    if status_code >= 500:
        return ErrorKind.SERVER_ERROR
    if 400 <= status_code < 500:
        return ErrorKind.BAD_REQUEST
    return ErrorKind.UNKNOWN


# 只认带前缀的写法："HTTP 500"、"status code 429"、"status_code=503"、
# "Error code: 429"、"429 Client Error"。裸数字在错误文案里太常见（响应长度、
# token 数、超时秒数、端口号），当作状态码会导致大面积误判。
#
# ``error`` 这一支强制跟着 ``code``：允许裸 ``error 500`` 的话，
# "error 500 tokens exceeded" 会被判成 SERVER_ERROR。代价是丢掉 ``error=502``
# 这种写法，比误判划算。三位数限定 1xx–5xx，"status: 999" 不算状态码。
_STATUS_IN_TEXT = re.compile(
    r"(?:http|status)[\s_:=-]*(?:code)?[\s_:=-]*([1-5]\d{2})\b"
    r"|error[\s_:=-]*code[\s_:=-]*([1-5]\d{2})\b"
    r"|\b([1-5]\d{2})\s+(?:client|server)\s+error\b",
    re.IGNORECASE,
)


def classify_error(error: BaseException) -> ErrorKind:
    """归因一个异常；结构化信息优先，缺失时才退回文案启发式。

    文案启发式只服务于第三方/历史代码抛出的裸 ``APIError``——本仓库的抛出点
    都应显式给出 ``kind``。
    """
    kind = getattr(error, "kind", None)
    if isinstance(kind, ErrorKind) and kind is not ErrorKind.UNKNOWN:
        return kind

    status_code = getattr(error, "status_code", None)
    if isinstance(status_code, int):
        return kind_for_status(status_code)

    text = str(error)
    match = _STATUS_IN_TEXT.search(text)
    if match:
        # 带默认值：三个分支目前各有一个非空捕获组，但将来加一条没有捕获组的
        # 分支时，裸 next() 会在异常处理器内部抛 StopIteration——那是上游任何
        # except APIError 都接不住的。
        captured = next((g for g in match.groups() if g), None)
        if captured:
            return kind_for_status(int(captured))

    lowered = text.lower()
    if "超时" in text or "timeout" in lowered or "timed out" in lowered:
        return ErrorKind.TIMEOUT
    if (
        "无法连接" in text
        or "连接错误" in text
        or "connectionerror" in lowered
        or "max retries" in lowered
        or "connection" in lowered
    ):
        return ErrorKind.NETWORK
    if (
        "response_format" in lowered
        or "json_schema" in lowered
        or "json_object" in lowered
        or "结构校验" in text
    ):
        return ErrorKind.SCHEMA
    if "空内容" in text or "empty content" in lowered:
        return ErrorKind.EMPTY_CONTENT
    return ErrorKind.UNKNOWN


#: 即使服务器在 Retry-After 里要求更久，也不会真的等超过这个秒数。
RETRY_AFTER_CAP_SECONDS = 120.0


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """解析 ``Retry-After``；支持秒数与 HTTP-date 两种写法。"""
    if not value:
        return None
    raw = value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        # HTTP-date 按定义是 GMT，但 parsedate_to_datetime 对 "-0000" 之类的
        # 写法会返回 naive datetime，而 .timestamp() 会把它当本地时间解释——
        # 在非 UTC 机器上算出来的等待时间会整整差一个时区偏移。
        when = when.replace(tzinfo=timezone.utc)
    try:
        delta = when.timestamp() - time.time()
    except (OverflowError, OSError, ValueError):
        return None
    return max(0.0, delta)


def compute_backoff(
    attempt: int,
    *,
    base: float = 1.0,
    cap: float = 30.0,
    retry_after: Optional[float] = None,
    rng: Optional[random.Random] = None,
) -> float:
    """带抖动的指数退避。

    抖动是必需的：批次是并发发出的，没有抖动时所有批次会在同一时刻一起重
    试，把刚缓过来的服务端再次打垮。区间取 ``[0.5, 1.0]`` 而不是标准的
    ``[0, 1]``——后者会给出接近 0 的等待，对 429 毫无意义。

    ``retry_after`` 是服务端的明确要求，永远不会被抖动缩短，但也不会让我们
    等超过 :data:`RETRY_AFTER_CAP_SECONDS`。
    """
    exponent = max(0, attempt - 1)
    # 2 ** exponent 在 attempt 很大时会溢出成天文数字，先按 cap 反推上界。
    if base > 0 and exponent > 32:
        exponent = 32
    delay = min(cap, base * (2 ** exponent)) if base > 0 else 0.0
    delay = delay * (rng or random).uniform(0.5, 1.0)
    if retry_after is not None and retry_after > 0:
        delay = max(delay, min(float(retry_after), RETRY_AFTER_CAP_SECONDS))
    return max(0.0, delay)


def _wait_interruptible(
    wait_time: float, stop_checker: Optional[Callable[[], bool]]
) -> None:
    """可被 stop_checker 随时打断的 sleep 替代方案。

    周期为 0.5 秒，检测到停止信号时立即抛出 TranslationStoppedError。
    """
    if wait_time <= 0:
        return
    steps = int(wait_time / 0.5)
    for _ in range(steps):
        if stop_checker and stop_checker():
            raise TranslationStoppedError("请求已被终止")
        time.sleep(0.5)
    remainder = wait_time - steps * 0.5
    if remainder > 0:
        if stop_checker and stop_checker():
            raise TranslationStoppedError("请求已被终止")
        time.sleep(remainder)


PROVIDER_LM_STUDIO = "LM Studio"
PROVIDER_OPENCODE_ZEN = "OpenCode Zen"
PROVIDER_NVIDIA_NIM = "NVIDIA NIM"
PROVIDER_OPENAI_COMPATIBLE = "OpenAI-Compatible"
PROVIDER_CODEX_LOCAL = "Codex (local-CC-Switch-compatible)"
PROVIDER_CODEX_LOCAL_LEGACY = "Codex (local)"
PROVIDER_OPENCODE_LOCAL = "OpenCode (local)"

REQUEST_ENDPOINT_CHAT = "chat/completions"
REQUEST_ENDPOINT_RESPONSES = "responses"
REQUEST_ENDPOINT_EXACT = "exact"
REQUEST_ENDPOINTS = frozenset({
    REQUEST_ENDPOINT_CHAT, REQUEST_ENDPOINT_RESPONSES, REQUEST_ENDPOINT_EXACT,
})

PROVIDER_DEFAULTS = {
    PROVIDER_LM_STUDIO: {
        "base_url": "http://localhost:1234/v1",
        "api_key": "lm-studio",
        "model": "default",
    },
    PROVIDER_OPENCODE_ZEN: {
        "base_url": "https://opencode.ai/zen/v1",
        "api_key": "",
        "model": "deepseek-v4-flash-free",
    },
    PROVIDER_OPENCODE_LOCAL: {
        "base_url": "",
        "api_key": "",
        "model": "opencode/big-pickle",
    },
    PROVIDER_NVIDIA_NIM: {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key": "",
        "model": "z-ai/glm-5.3-flash",
    },
    PROVIDER_OPENAI_COMPATIBLE: {
        "base_url": "",
        "api_key": "",
        "model": "",
    },
    PROVIDER_CODEX_LOCAL: {
        "base_url": "",
        "api_key": "",
        "model": "",
    },
}


def _is_official_opencode_zen_url(value: object) -> bool:
    """Match only the official HTTPS Zen API root, allowing trailing slashes."""
    if not isinstance(value, str) or not value.strip():
        return False
    value = value.strip()
    # Even empty query/fragment delimiters are not part of the canonical root.
    if "?" in value or "#" in value:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and parsed.hostname is not None
        and parsed.hostname.lower() == "opencode.ai"
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and parsed.path.rstrip("/") == "/zen/v1"
    )


LOCAL_CODEX_PROVIDERS = frozenset({PROVIDER_CODEX_LOCAL})
LOCAL_CLI_PROVIDERS = LOCAL_CODEX_PROVIDERS | {PROVIDER_OPENCODE_LOCAL}


def canonical_provider(provider: str) -> str:
    return PROVIDER_CODEX_LOCAL if provider == PROVIDER_CODEX_LOCAL_LEGACY else provider


#: 说标准 OpenAI 兼容协议、且 json_schema / reasoning_effort 需要按用户开关试探的
#: provider。LM Studio 不在其中：本地模型无条件先试 json_schema。
OPENAI_COMPATIBLE_PROVIDERS = frozenset(
    {
        PROVIDER_OPENAI_COMPATIBLE,
        PROVIDER_OPENCODE_ZEN,
        PROVIDER_NVIDIA_NIM,
    }
)


#: 默认 User-Agent。requests 自带的 ``python-requests/x.y`` 会被部分网关当成匿名
#: 脚本流量，显式声明一个能认出本应用的值。
DEFAULT_USER_AGENT = "LinguaForge/1.0"


#: provider 专属的附加请求头。
#:
#: ``hosts`` 是这组头的作用域：只有当请求真的发往这些域名时才会附加。光看
#: ``provider`` 字段不够——备用 API 复用主 API 的 provider 名（见
#: ``_build_backup_config``），主用 OpenCode Zen、备用挂 SiliconFlow 时，仅按
#: provider 判断就会把伪装成 opencode 客户端的 UA 发给一个毫不相干的服务商。
#: 域名这一层保证这类标识不会外泄。
#:
#: 与本机 OpenCode 1.16.2 桌面端的 UA 一致。UA 不是完整的请求上下文；
#: LLMClient 还为模型请求添加本地会话、消息和客户端标识，作用域沿用这里的域名守卫。
PROVIDER_EXTRA_HEADERS = {
    PROVIDER_OPENCODE_ZEN: {
        "hosts": ("opencode.ai",),
        "headers": {"User-Agent": "opencode/1.16.2"},
    },
}


def provider_extra_headers(provider: str, base_url: str) -> dict:
    """``provider`` 在向 ``base_url`` 发请求时应额外携带的头。

    provider 不认识、没有专属头、或地址不在该 provider 的域名下时返回空 dict。
    """
    entry = PROVIDER_EXTRA_HEADERS.get(provider)
    if not entry:
        return {}
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:  # 畸形 URL：不附加任何东西，让请求照常失败在它该失败的地方
        return {}
    if not host:
        return {}
    for allowed in entry["hosts"]:
        if host == allowed or host.endswith("." + allowed):
            return dict(entry["headers"])
    return {}


# 408 Request Timeout / 425 Too Early / 529 Overloaded（Anthropic 及多家网关
# 在过载时返回）同样是"等一下再来"，此前被当成不可重试的硬错误。
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504, 529}


#: ``APIConfig.backup_trigger`` 的取值。
BACKUP_TRIGGER_TRANSPORT_ONLY = "transport_only"
BACKUP_TRIGGER_ANY_ERROR = "any_error"
BACKUP_TRIGGER_NEVER = "never"
BACKUP_TRIGGERS = (
    BACKUP_TRIGGER_TRANSPORT_ONLY,
    BACKUP_TRIGGER_ANY_ERROR,
    BACKUP_TRIGGER_NEVER,
)


@dataclass
class APIConfig:
    provider: str = PROVIDER_OPENAI_COMPATIBLE
    base_url: str = ""
    #: ``repr=False``：见下方 `API_SECRET_FIELDS`。这个 dataclass 会被 worker、
    #: 客户端和若干诊断路径持有，一次 `logger.debug("cfg=%s", config)` 或一个
    #: f-string 就足以把密钥写进磁盘日志。把它挡在类型层面，所有持有点一起兜住。
    #: `asdict()`（`save()` 用它落盘）与 `==` 不受影响，只有 `repr()` 变。
    api_key: str = field(default="", repr=False)
    #: 每个主服务商的密钥；`api_key` 始终只保存当前主服务商使用的密钥。
    provider_api_keys: dict[str, str] = field(default_factory=dict, repr=False)
    #: GitHub public-release discovery credential. It is sent only to
    #: ``api.github.com`` by the component provider, never to artifact hosts.
    github_token: str = field(default="", repr=False)
    model: str = ""
    #: Optional explicit Codex CLI executable. Empty resolves ``codex`` from PATH.
    codex_cli_path: str = ""
    #: Empty uses the project's local component, then PATH. No credentials stored.
    opencode_cli_path: str = ""
    temperature: float = 0.3
    timeout: int = 120
    force_json: bool = True
    #: 单次回复的输出上限。``0``（默认）表示**不发送** ``max_tokens``，由服务端
    #: 自己决定上限。推理模型会把思考也算进这个预算里，一个固定的 4096 经常在
    #: 思考阶段就被耗尽，返回 ``finish_reason="length"`` 的空内容或半截 JSON；
    #: 真正需要兜底的是「一次请求最多花多少时间」，那由 ``timeout`` 负责。
    #: 仍然保留这个字段：确实需要压上限的接口可以在 api_config.json 里填正数。
    max_tokens: int = 0
    try_schema_in_compatible: bool = False
    try_reasoning_effort: bool = False
    reasoning_effort: str = "medium"
    custom_models: List[str] = field(default_factory=list)

    backup_enabled: bool = False
    #: Empty preserves the historical behavior of inheriting the primary provider.
    #: A Codex primary with an HTTP backup resolves this legacy value to
    #: OpenAI-Compatible so the configured URL remains usable.
    backup_provider: str = ""
    backup_base_url: str = ""
    backup_api_key: str = field(default="", repr=False)
    #: 备用服务商的密钥与地址独立于主服务商保存。
    backup_provider_api_keys: dict[str, str] = field(default_factory=dict, repr=False)
    backup_provider_base_urls: dict[str, str] = field(default_factory=dict)
    backup_model: str = ""
    auto_check_connection: bool = True
    #: 什么样的失败才允许启用备用 API。这个判断只在主 API 把自己的重试预算
    #: 全部用完之后才做，所以默认放宽到 ``any_error``：此时真正的取舍是"用更弱
    #: 的备用模型"还是"整批字幕丢失"，前者更好。``transport_only`` 只在限流/
    #: 5xx/连接/超时时切换，适合宁可失败也不接受模型降级的场景。
    #: 401/403 的主 API 凭据错误允许在 ``any_error`` 下切换；400/404/422
    #: 这类请求错误在任何取值下都不会切换。
    backup_trigger: str = BACKUP_TRIGGER_ANY_ERROR
    request_endpoint: str = REQUEST_ENDPOINT_CHAT
    backup_request_endpoint: str = REQUEST_ENDPOINT_CHAT

    def __post_init__(self) -> None:
        # Normalize both loaded files and callers still constructing the legacy
        # name. Keep all explicit models, endpoints and provider-scoped values.
        self.provider = canonical_provider(self.provider)
        self.backup_provider = canonical_provider(self.backup_provider)
        for name in ("provider_api_keys", "backup_provider_api_keys", "backup_provider_base_urls"):
            values = getattr(self, name)
            if isinstance(values, dict) and PROVIDER_CODEX_LOCAL_LEGACY in values:
                values = dict(values)
                legacy = values.pop(PROVIDER_CODEX_LOCAL_LEGACY)
                values.setdefault(PROVIDER_CODEX_LOCAL, legacy)
                setattr(self, name, values)

    def is_ready(self) -> bool:
        """Whether the selected provider has its minimum required settings."""
        model_ready = isinstance(self.model, str) and bool(self.model.strip())
        if self.provider == PROVIDER_CODEX_LOCAL:
            return isinstance(self.model, str)  # Empty model follows the CLI configuration.
        if self.provider in LOCAL_CLI_PROVIDERS:
            return model_ready
        return model_ready and isinstance(self.base_url, str) and bool(self.base_url.strip())

    def save(self, path: Optional[str] = None):
        p = Path(path or _DEFAULT_CONFIG_PATH)
        # 现行位置在 local_data/config/ 下，首次运行时该目录还不存在，而
        # `_atomic_write` 的临时文件就开在 `p.parent` 里。
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            p,
            json.dumps(asdict(self), ensure_ascii=False, indent=2).encode("utf-8"),
        )

    @classmethod
    def load(cls, path: Optional[str] = None) -> "APIConfig":
        p = Path(path or _DEFAULT_CONFIG_PATH)
        if not p.exists():
            return cls()
        raw: Optional[bytes] = None
        try:
            raw = p.read_bytes()
            data = json.loads(raw.decode("utf-8"))
            known = {f.name for f in cls.__dataclass_fields__.values()}
            filtered = {k: v for k, v in data.items() if k in known}
            config = cls(**filtered)
            # The previous release sent generic requests directly to a full URL.
            for endpoint_field, url_field in (
                ("request_endpoint", "base_url"),
                ("backup_request_endpoint", "backup_base_url"),
            ):
                if endpoint_field not in data and str(data.get(url_field, "")).rstrip("/").endswith(
                    ("/chat/completions", "/responses")
                ):
                    setattr(config, endpoint_field, REQUEST_ENDPOINT_EXACT)
                elif getattr(config, endpoint_field) not in REQUEST_ENDPOINTS:
                    setattr(config, endpoint_field, REQUEST_ENDPOINT_CHAT)
            # Restore the historical Zen HTTP provider without moving any
            # existing HTTP configuration to the optional local CLI adapter.
            if config.provider not in PROVIDER_DEFAULTS:
                config.provider = PROVIDER_OPENAI_COMPATIBLE
            if config.backup_provider not in PROVIDER_DEFAULTS:
                config.backup_provider = ""
            original_provider = config.provider
            backup_provider = resolved_backup_provider(config)
            if (
                config.provider == PROVIDER_OPENAI_COMPATIBLE
                and _is_official_opencode_zen_url(config.base_url)
            ):
                config.provider = PROVIDER_OPENCODE_ZEN
            if (
                backup_provider == PROVIDER_OPENAI_COMPATIBLE
                and _is_official_opencode_zen_url(config.backup_base_url)
            ):
                config.backup_provider = PROVIDER_OPENCODE_ZEN
            elif not config.backup_provider and config.provider != original_provider:
                # A non-Zen inherited backup must keep its original HTTP identity.
                config.backup_provider = backup_provider
            if config.backup_trigger not in BACKUP_TRIGGERS:
                config.backup_trigger = BACKUP_TRIGGER_ANY_ERROR
            return config
        except Exception as exc:
            logger.warning("API 配置加载失败，使用默认配置: %s (%s)", p, exc)
            if raw is not None:
                diagnostic_path = p.with_name(f"{p.name}.corrupt.bak")
                try:
                    _atomic_write(diagnostic_path, raw)
                except OSError as backup_exc:
                    logger.warning(
                        "API 配置诊断副本保留失败: %s (%s)",
                        diagnostic_path,
                        backup_exc,
                    )
            return cls()


#: 绝不进入日志、配置快照指纹或恢复契约的字段。
#: 这些字段在 `APIConfig` 上都声明了 `repr=False`，因此 `repr()` / `%s` /
#: f-string 也拿不到它们；`tests/test_credential_redaction.py` 用这个元组
#: 遍历校验，新增密钥字段时把它加进来即可自动被守卫覆盖。
API_SECRET_FIELDS = (
    "api_key", "provider_api_keys", "backup_api_key", "backup_provider_api_keys",
    "github_token",
)


def api_semantic_payload(config: Optional["APIConfig"]) -> Optional[dict]:
    """会改变译文内容的 API 语义，**不含任何密钥**。

    换模型、换 endpoint、改温度或改 JSON/推理开关都会让同一段原文得到不同
    译文，因此它们既是运行快照指纹的一部分，也是恢复契约的一部分。密钥不是
    语义：换一把指向同一模型的 key 不该让已有进度作废，更不该被写进任何摘要。
    """
    if config is None:
        return None
    payload = {
        "provider": getattr(config, "provider", None),
        "base_url": getattr(config, "base_url", None),
        "model": getattr(config, "model", None),
        "codex_cli_path": getattr(config, "codex_cli_path", None),
        "opencode_cli_path": getattr(config, "opencode_cli_path", None),
        "temperature": getattr(config, "temperature", None),
        "max_tokens": getattr(config, "max_tokens", None),
        "force_json": getattr(config, "force_json", None),
        "try_schema_in_compatible": getattr(config, "try_schema_in_compatible", None),
        "try_reasoning_effort": getattr(config, "try_reasoning_effort", None),
        "reasoning_effort": getattr(config, "reasoning_effort", None),
        "backup_enabled": getattr(config, "backup_enabled", None),
        "backup_provider": getattr(config, "backup_provider", None),
        "backup_base_url": getattr(config, "backup_base_url", None),
        "backup_model": getattr(config, "backup_model", None),
    }
    for secret in API_SECRET_FIELDS:
        payload.pop(secret, None)
    return payload


def resolved_backup_provider(config: APIConfig) -> str:
    """Resolve new explicit backup selection and legacy inherited settings."""
    provider = canonical_provider(str(getattr(config, "backup_provider", "") or "").strip())
    if provider in PROVIDER_DEFAULTS:
        return provider
    if config.provider in LOCAL_CLI_PROVIDERS:
        return PROVIDER_OPENAI_COMPATIBLE
    return config.provider


def has_backup_configuration(config: APIConfig) -> bool:
    if not getattr(config, "backup_enabled", False):
        return False
    provider = resolved_backup_provider(config)
    if provider == PROVIDER_CODEX_LOCAL:
        return isinstance(getattr(config, "backup_model", ""), str)
    if provider in LOCAL_CLI_PROVIDERS:
        return bool(str(getattr(config, "backup_model", "") or "").strip())
    return bool(
        str(getattr(config, "backup_base_url", "") or "").strip()
        or str(getattr(config, "backup_model", "") or "").strip()
    )


def build_backup_config(config: APIConfig) -> APIConfig:
    """Build a client config for the selected backup, preserving shared options."""
    provider = resolved_backup_provider(config)
    local_codex = provider in LOCAL_CLI_PROVIDERS
    return APIConfig(
        provider=provider,
        base_url="" if local_codex else config.backup_base_url,
        request_endpoint=config.backup_request_endpoint,
        api_key="" if local_codex else config.backup_api_key,
        model=config.backup_model,
        codex_cli_path=config.codex_cli_path,
        opencode_cli_path=config.opencode_cli_path,
        temperature=config.temperature,
        timeout=config.timeout,
        force_json=config.force_json,
        max_tokens=config.max_tokens,
        try_schema_in_compatible=config.try_schema_in_compatible,
        try_reasoning_effort=config.try_reasoning_effort,
        reasoning_effort=config.reasoning_effort,
        custom_models=config.custom_models,
        backup_enabled=False,
    )


@dataclass
class RequestOptions:
    """一次 LLM 调用的可选项；None 表示沿用 APIConfig 的默认值。"""

    max_retries: int = 3
    #: 逻辑调用允许发出的 HTTP 请求总数硬上限。``None`` 保持历史行为：普通
    #: 重试及兼容性降级（json_schema / reasoning 参数）都可额外尝试。需要绝对
    #: 单次计费边界的调用方可设为正整数；预算用尽时不会退避或再发请求。
    max_total_attempts: Optional[int] = None
    json_schema: Optional[dict] = None
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    stop_checker: Optional[Callable[[], bool]] = None
    force_json: Optional[bool] = None
    timeout: Optional[int] = None
    #: 仅用于给本地用量日志标注请求来源，不发送给服务商。
    usage_context: Optional[str] = None
