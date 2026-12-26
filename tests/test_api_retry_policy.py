"""主/备 API 重试策略的行为契约。

这些用例钉住的是改造前明确错掉的几件事：主 API 只要失败一次就把预算让给备用、
用子串匹配错误文案判断故障类型、切到备用后永远回不来。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core.llm.types import (
    APIConfig,
    APIError,
    BACKUP_TRIGGER_ANY_ERROR,
    BACKUP_TRIGGER_NEVER,
    BACKUP_TRIGGER_TRANSPORT_ONLY,
    ErrorKind,
    RETRYABLE_STATUS_CODES,
    TranslationStoppedError,
    classify_error,
    compute_backoff,
    parse_retry_after,
)
from subforge_app.translator import (
    BatchConfig,
    TranslateConfig,
    Translator,
    _PrimaryHealthBreaker,
)
from subforge_app.translator import BATCH_MODE_FIXED


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _ok_response(ids=(1,)) -> str:
    return json.dumps({"tsl": [{"id": i, "txt": f"译文{i}"} for i in ids]})


class _ScriptedClient:
    """按脚本依次返回结果或抛错；记录每次收到的 RequestOptions。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def chat(self, system_prompt, user_prompt, options):
        self.calls.append(options)
        item = self.script.pop(0) if self.script else self.script_default()
        if isinstance(item, BaseException):
            raise item
        return item

    def script_default(self):
        return APIError("脚本已耗尽", kind=ErrorKind.SERVER_ERROR)

    def cancel(self):
        pass


def _translator(
    primary_script,
    backup_script=None,
    *,
    backup_trigger=BACKUP_TRIGGER_ANY_ERROR,
    **config_overrides,
) -> Translator:
    translator = Translator.__new__(Translator)
    translator._stop_flag = False
    translator.logged = []
    translator._log = translator.logged.append
    translator.progress_callback = None
    config = TranslateConfig(batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4))
    for key, value in config_overrides.items():
        setattr(config, key, value)
    translator.config = config
    translator.api_config = APIConfig(
        base_url="http://primary.invalid/v1",
        model="primary",
        backup_enabled=backup_script is not None,
        backup_base_url="http://backup.invalid/v1",
        backup_model="backup",
        backup_trigger=backup_trigger,
    )
    translator._client = _ScriptedClient(primary_script)
    translator._backup_client = (
        _ScriptedClient(backup_script) if backup_script is not None else None
    )
    return translator


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """退避是策略的一部分，但测试不该真的等。记录时长，不消耗墙钟。"""
    waited = []
    monkeypatch.setattr(
        "subforge_app.translator._wait_interruptible",
        lambda seconds, stop_checker=None: waited.append(seconds),
    )
    return waited


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------
def test_classification_prefers_structured_kind_over_message_text():
    error = APIError("bytes=429 content_length=503", kind=ErrorKind.EMPTY_CONTENT)
    assert classify_error(error) is ErrorKind.EMPTY_CONTENT


def test_bare_digits_in_a_message_are_not_read_as_status_codes():
    """旧实现的 `"429" in err_text` 会把这条错误误判成限流并切走备用。"""
    assert classify_error(APIError("bytes=429 | content_length=503")) is ErrorKind.UNKNOWN


@pytest.mark.parametrize(
    "status, expected",
    [
        (401, ErrorKind.AUTH),
        (403, ErrorKind.AUTH),
        (400, ErrorKind.BAD_REQUEST),
        (429, ErrorKind.RATE_LIMIT),
        (408, ErrorKind.TIMEOUT),
        (503, ErrorKind.SERVER_ERROR),
        (529, ErrorKind.SERVER_ERROR),
    ],
)
def test_status_codes_map_to_kinds(status, expected):
    assert classify_error(APIError(f"HTTP {status}", status_code=status)) is expected


def test_overload_and_request_timeout_are_retryable():
    for status in (408, 425, 529):
        assert status in RETRYABLE_STATUS_CODES


# ---------------------------------------------------------------------------
# 退避
# ---------------------------------------------------------------------------
def test_backoff_is_jittered_and_capped():
    samples = {round(compute_backoff(5, base=1.0, cap=8.0), 6) for _ in range(50)}
    assert len(samples) > 1, "没有抖动的话并发批次会一起重试，把服务端再打垮一次"
    assert all(4.0 <= value <= 8.0 for value in samples)


def test_retry_after_is_never_shortened_by_jitter():
    for _ in range(20):
        assert compute_backoff(1, base=1.0, cap=30.0, retry_after=12.0) >= 12.0


def test_retry_after_accepts_seconds_and_http_date():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("Wed, 21 Oct 2099 07:28:00 GMT") > 0
    assert parse_retry_after(None) is None
    assert parse_retry_after("nonsense") is None


def test_retry_after_treats_a_naive_http_date_as_utc():
    """parsedate_to_datetime 对 "-0000" 返回 naive datetime；按本地时区解释它
    会让非 UTC 机器上的等待时间整整差一个时区偏移（UTC+8 下 60s 变成 0）。

    断言必须对着独立算出的 UTC 期望值，而不是拿 GMT 写法互相比对——在 UTC
    机器上「按本地时区解释」恰好等于正确答案，那种断言修复前后都会通过。
    """
    expected = (
        datetime(2099, 10, 21, 7, 28, tzinfo=timezone.utc).timestamp() - time.time()
    )
    naive = parse_retry_after("Wed, 21 Oct 2099 07:28:00 -0000")
    assert abs(naive - expected) < 1.0


@pytest.mark.parametrize(
    "message, expected",
    [
        ("Request failed with status code 429", ErrorKind.RATE_LIMIT),
        ("status_code=503", ErrorKind.SERVER_ERROR),
        ("Error code: 429 - {'error': ...}", ErrorKind.RATE_LIMIT),
        ("429 Client Error: Too Many Requests", ErrorKind.RATE_LIMIT),
        # 反例：这些数字不是状态码，误判会导致无谓的失败转移
        ("bytes=429 | content_length=503", ErrorKind.UNKNOWN),
        ("响应不是有效 JSON（响应长度: 429）", ErrorKind.UNKNOWN),
        # 裸 error + 三位数是计数而非状态码的常见写法
        ("error 500 tokens exceeded", ErrorKind.UNKNOWN),
        ("validation error 404 items were dropped", ErrorKind.UNKNOWN),
        # 三位数超出 HTTP 状态码范围
        ("status: 999", ErrorKind.UNKNOWN),
        ("HTTPSConnectionPool(host='x', port=443)", ErrorKind.NETWORK),
    ],
)
def test_third_party_status_phrasings(message, expected):
    assert classify_error(APIError(message)) is expected


# ---------------------------------------------------------------------------
# 主 API 的重试预算
# ---------------------------------------------------------------------------
def test_primary_exhausts_its_own_budget_before_the_backup_is_used():
    """改造前：主 API 失败一次就切备用，实际是主 1 次 / 备用 3 次。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 3
    assert len(translator._backup_client.calls) == 1


def test_transient_failure_then_success_stays_on_the_primary():
    translator = _translator(
        [APIError("HTTP 503", status_code=503), _ok_response()],
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 2
    assert translator._backup_client.calls == []


def test_attempt_budgets_derive_from_max_retries():
    config = TranslateConfig(max_retries=3)
    assert (config.primary_max_attempts, config.backup_max_attempts) == (3, 2)
    off = TranslateConfig(max_retries=1)
    assert (off.primary_max_attempts, off.backup_max_attempts) == (1, 1)


# ---------------------------------------------------------------------------
# 凭据错误与不切换的请求错误
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_failure_skips_primary_retries_and_uses_the_backup(status_code):
    """主、备凭据独立；主 API 的凭据失效不应挡住备用。"""
    translator = _translator(
        [APIError(f"HTTP {status_code}", status_code=status_code)] * 3,
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 1, "凭据错误重试多少次都是同一个答案"
    assert len(translator._backup_client.calls) == 1


def test_transport_only_trigger_does_not_fail_over_on_auth_errors():
    translator = _translator(
        [APIError("HTTP 401", status_code=401)],
        backup_script=[_ok_response()],
        backup_trigger=BACKUP_TRIGGER_TRANSPORT_ONLY,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert translator._backup_client.calls == []


def test_auth_failure_does_not_retry_the_primary_after_backup_failure():
    translator = _translator(
        [APIError("HTTP 401", status_code=401)] * 3,
        backup_script=[APIError("HTTP 503", status_code=503)] * 2,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert len(translator._backup_client.calls) == 2


@pytest.mark.parametrize("status_code", [401, 403])
def test_filename_translation_uses_backup_after_primary_auth_error(monkeypatch, status_code):
    from subforge_app import filename_translator

    calls = []

    class FakeClient:
        def __init__(self, config):
            self.model = config.model

        def chat(self, system_prompt, user_prompt, options):
            calls.append(self.model)
            if self.model == "primary":
                raise APIError(f"HTTP {status_code}", status_code=status_code)
            return "译文"

    monkeypatch.setattr(filename_translator, "LLMClient", FakeClient)
    result = filename_translator.translate_filename(
        "source",
        "English",
        "Chinese",
        APIConfig(
            base_url="http://primary.invalid/v1",
            model="primary",
            backup_enabled=True,
            backup_base_url="http://backup.invalid/v1",
            backup_model="backup",
        ),
    )

    assert result == "译文"
    assert calls == ["primary", "backup"]


def test_bad_request_aborts_immediately():
    translator = _translator(
        [APIError("HTTP 404", status_code=404)] * 3,
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._backup_client.calls == []


def test_transport_only_trigger_refuses_to_fail_over_on_content_errors():
    translator = _translator(
        [APIError("模型返回了空内容", kind=ErrorKind.EMPTY_CONTENT)] * 3,
        backup_script=[_ok_response()],
        backup_trigger=BACKUP_TRIGGER_TRANSPORT_ONLY,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._backup_client.calls == []


def test_never_trigger_disables_failover_entirely():
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[_ok_response()],
        backup_trigger=BACKUP_TRIGGER_NEVER,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._backup_client.calls == []


def test_never_trigger_also_holds_when_the_breaker_is_open():
    """熔断打开后的**起始选路**同样必须尊重 never——这类用户要的就是
    "宁可失败也不要悄悄换成弱模型"。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[_ok_response()],
        backup_trigger=BACKUP_TRIGGER_NEVER,
    )
    translator._breaker.force_open("测试")

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._backup_client.calls == []


def test_transport_only_does_not_let_content_errors_open_the_breaker():
    """拒绝了单次转移却把熔断记满，等于让后续每一批都从备用弱模型起跑——
    绕开 transport_only 自己的契约。"""
    translator = _translator(
        [APIError("空内容", kind=ErrorKind.EMPTY_CONTENT)] * 3,
        backup_script=[_ok_response()],
        backup_trigger=BACKUP_TRIGGER_TRANSPORT_ONLY,
    )

    for _ in range(5):
        translator._call_with_retry("sys", "usr", [1])
        translator._client.script = [
            APIError("空内容", kind=ErrorKind.EMPTY_CONTENT)
        ] * 3

    assert translator._breaker.state == _PrimaryHealthBreaker.CLOSED
    assert translator._backup_client.calls == []


def test_transport_only_still_opens_the_breaker_for_transport_errors():
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[APIError("HTTP 503", status_code=503)] * 2,
        backup_trigger=BACKUP_TRIGGER_TRANSPORT_ONLY,
    )

    for _ in range(3):
        translator._call_with_retry("sys", "usr", [1])
        translator._client.script = [APIError("HTTP 503", status_code=503)] * 4
        translator._backup_client.script = [APIError("HTTP 503", status_code=503)] * 2

    assert translator._breaker.state == _PrimaryHealthBreaker.OPEN


def test_a_permanently_unsupported_5xx_is_not_retried_on_the_same_api():
    """501 不在可重试白名单里：同一个 API 上重试纯属浪费，换一个仍有意义。"""
    translator = _translator(
        [APIError("HTTP 501", status_code=501)] * 3,
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 1
    assert len(translator._backup_client.calls) == 1


def test_a_misconfigured_backup_does_not_cost_the_primary_its_fallback():
    """备用模型名写错（400/404）只说明备用配错了，不该因此丢掉整批。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3 + [_ok_response()],
        backup_script=[APIError("HTTP 404 model not found", status_code=404)],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._backup_client.calls) == 1, "备用的 404 不该被重试"
    assert len(translator._client.calls) == 4, "主 API 的兜底腿必须仍然执行"


def test_a_broken_backup_never_leaves_the_primary_uncontacted():
    """熔断打开 + 关闭自动重试时备用是唯一一条腿；它配错了不该让主 API
    在整个冷却期里一次都联系不上——哪怕主 API 此刻是好的。"""
    translator = _translator(
        [_ok_response()],
        backup_script=[APIError("HTTP 404 model not found", status_code=404)],
        max_retries=1,
        primary_max_attempts=1,
        backup_max_attempts=1,
    )
    translator._prefer_backup = True

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 1


def test_auto_retry_off_sends_exactly_one_request_per_api():
    """用户勾掉「自动重试」(max_retries=1) 后不该被悄悄多发请求。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)],
        backup_script=[APIError("HTTP 503", status_code=503)],
        max_retries=1,
        primary_max_attempts=1,
        backup_max_attempts=1,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert len(translator._backup_client.calls) == 1


def test_auto_retry_off_holds_even_when_the_backup_is_misconfigured():
    """补主 API 腿的逻辑不能把「关掉自动重试」的契约反过来破坏掉：
    主 API 已经联系过一次了，就不该因为备用配错再补一次。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503), _ok_response()],
        backup_script=[APIError("HTTP 404 model not found", status_code=404)],
        max_retries=1,
        primary_max_attempts=1,
        backup_max_attempts=1,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert len(translator._backup_client.calls) == 1


# ---------------------------------------------------------------------------
# 备用不是终点
# ---------------------------------------------------------------------------
def test_primary_gets_a_final_attempt_after_the_backup_also_fails():
    """备用跑完这段时间里主 API 完全可能已经恢复，别白白丢掉整批。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3 + [_ok_response()],
        backup_script=[APIError("HTTP 503", status_code=503)] * 2,
    )

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._client.calls) == 4
    assert len(translator._backup_client.calls) == 2


# ---------------------------------------------------------------------------
# 温度只在内容类失败后抬升
# ---------------------------------------------------------------------------
def test_network_retries_keep_the_configured_temperature():
    """上一次请求根本没到模型，改温度解决不了问题，只会让译文风格漂移。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503), _ok_response()],
    )

    translator._call_with_retry("sys", "usr", [1])

    assert [call.temperature for call in translator._client.calls] == [None, None]


def test_content_failures_do_raise_the_temperature():
    translator = _translator(
        [APIError("模型返回了空内容", kind=ErrorKind.EMPTY_CONTENT), _ok_response()],
    )

    translator._call_with_retry("sys", "usr", [1])

    assert [call.temperature for call in translator._client.calls] == [None, 1.0]


def test_validation_failure_counts_as_a_content_failure():
    translator = _translator(['{"tsl": []}', _ok_response()])

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert [call.temperature for call in translator._client.calls] == [None, 1.0]


def test_schema_rejection_downgrades_json_schema_for_later_attempts():
    translator = _translator(
        [APIError("response_format 不支持", kind=ErrorKind.SCHEMA), _ok_response()],
    )

    translator._call_with_retry("sys", "usr", [1])

    assert translator._client.calls[0].json_schema is not None
    assert translator._client.calls[1].json_schema is None


def test_schema_downgrade_carries_over_to_the_backup():
    translator = _translator(
        [APIError("json_schema 不支持", kind=ErrorKind.SCHEMA)] * 3,
        backup_script=[_ok_response()],
    )

    translator._call_with_retry("sys", "usr", [1])

    assert translator._backup_client.calls[0].json_schema is None


# ---------------------------------------------------------------------------
# 退避档位
# ---------------------------------------------------------------------------
def test_content_failures_use_the_short_backoff(_no_real_sleep):
    """base=0.5s：服务端是好的，等 8 秒毫无意义，换个温度立刻再试更划算。"""
    translator = _translator(
        [APIError("空内容", kind=ErrorKind.EMPTY_CONTENT)] * 2 + [_ok_response()],
    )
    translator._call_with_retry("sys", "usr", [1])

    assert 0.25 <= _no_real_sleep[0] <= 0.5
    assert 0.5 <= _no_real_sleep[1] <= 1.0


def test_transport_failures_use_the_long_backoff(_no_real_sleep):
    """base=1.0s 且逐次翻倍：真正的服务端故障需要给对方喘息时间。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 2 + [_ok_response()],
    )
    translator._call_with_retry("sys", "usr", [1])

    assert 0.5 <= _no_real_sleep[0] <= 1.0
    assert 1.0 <= _no_real_sleep[1] <= 2.0


def test_rate_limit_honours_retry_after(_no_real_sleep):
    translator = _translator(
        [
            APIError("HTTP 429", status_code=429, retry_after=25.0),
            _ok_response(),
        ],
    )
    translator._call_with_retry("sys", "usr", [1])

    assert _no_real_sleep[0] >= 25.0


# ---------------------------------------------------------------------------
# 传输压力：退避跨调用累积
# ---------------------------------------------------------------------------
def test_transport_pressure_lifts_the_backoff_of_the_next_call(_no_real_sleep):
    """拆分回退会把一个批次变成多次调用；退避不能每次都从最低档重新起算。

    这是"限流时反而打得更密"的根因：调用内部的 attempt 计数一归零，
    第二次调用的第一次重试又回到 1 秒档。
    """
    translator = _translator([APIError("HTTP 429", status_code=429)] * 8)

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._transport_pressure == 1
    assert 0.5 <= _no_real_sleep[0] <= 1.0
    _no_real_sleep.clear()

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._transport_pressure == 2
    # 第二次调用的首次重试已经站在 attempt=2 的档位上。
    assert 1.0 <= _no_real_sleep[0] <= 2.0


def test_transport_pressure_stops_at_the_configured_cap(_no_real_sleep):
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 40, transport_pressure_cap=2
    )
    for _ in range(5):
        translator._call_with_retry("sys", "usr", [1])

    assert translator._transport_pressure == 2


def test_a_successful_call_lets_the_pressure_fall_back(_no_real_sleep):
    """服务端缓过来了就不该继续背历史包袱。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3 + [_ok_response()],
    )
    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert translator._transport_pressure == 1

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert translator._transport_pressure == 0


def test_content_failures_do_not_build_transport_pressure(_no_real_sleep):
    """空响应说明服务端是好的，等更久只是白白拖慢整轮任务。"""
    translator = _translator([APIError("空内容", kind=ErrorKind.EMPTY_CONTENT)] * 8)

    assert translator._call_with_retry("sys", "usr", [1]) is None

    assert translator._transport_pressure == 0


# ---------------------------------------------------------------------------
# 熔断器
# ---------------------------------------------------------------------------
def test_breaker_opens_only_after_the_threshold():
    clock = SimpleNamespace(now=0.0)
    breaker = _PrimaryHealthBreaker(
        failure_threshold=3, cooldown_seconds=60.0, clock=lambda: clock.now
    )

    assert breaker.record_failure() is None
    assert breaker.record_failure() is None
    assert breaker.should_use_backup() is False
    assert breaker.record_failure() == 60.0
    assert breaker.should_use_backup() is True


def test_breaker_probes_the_primary_after_the_cooldown_and_recovers():
    clock = SimpleNamespace(now=0.0)
    breaker = _PrimaryHealthBreaker(
        failure_threshold=1, cooldown_seconds=60.0, clock=lambda: clock.now
    )
    breaker.record_failure()

    clock.now = 59.0
    assert breaker.should_use_backup() is True

    clock.now = 61.0
    assert breaker.should_use_backup() is False, "冷却结束必须放行一次主 API 探测"
    breaker.record_success()
    assert breaker.state == _PrimaryHealthBreaker.CLOSED
    assert breaker.should_use_backup() is False


def test_a_failed_probe_doubles_the_cooldown_up_to_the_cap():
    clock = SimpleNamespace(now=0.0)
    breaker = _PrimaryHealthBreaker(
        failure_threshold=1,
        cooldown_seconds=10.0,
        max_cooldown_seconds=25.0,
        clock=lambda: clock.now,
    )
    breaker.record_failure()

    clock.now = 11.0
    breaker.should_use_backup()          # -> HALF_OPEN
    assert breaker.record_failure() == 20.0

    clock.now = 32.0
    breaker.should_use_backup()          # -> HALF_OPEN
    assert breaker.record_failure() == 25.0, "冷却时间必须封顶"


def test_one_batch_records_at_most_one_breaker_failure():
    """熔断阈值的单位是"调用"；主 API 的预算腿与兜底腿合起来只能记一次，
    否则 threshold=3 实际一批半就触发了。"""
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 4,
        backup_script=[APIError("HTTP 503", status_code=503)] * 2,
    )

    translator._call_with_retry("sys", "usr", [1])

    assert translator._breaker._consecutive_failures == 1


def test_the_breaker_stays_closed_when_no_backup_is_configured():
    """没有可切换的目标时打开熔断毫无意义，只会在汇总里报告不存在的降级。"""
    translator = _translator([APIError("HTTP 503", status_code=503)] * 3)

    for _ in range(5):
        translator._call_with_retry("sys", "usr", [1])
        translator._client.script = [APIError("HTTP 503", status_code=503)] * 3

    assert translator._breaker.state == _PrimaryHealthBreaker.CLOSED
    assert translator._breaker.opened_count == 0


def test_prefer_backup_stays_readable_and_writable():
    """旧代码与测试仍在读写 _prefer_backup；它现在是熔断状态的视图。"""
    translator = _translator([_ok_response()])

    assert translator._prefer_backup is False
    translator._prefer_backup = True
    assert translator._prefer_backup is True
    translator._prefer_backup = False
    assert translator._prefer_backup is False


def test_prefer_backup_reports_false_while_probing_the_primary():
    """HALF_OPEN 期间实际选路是走主 API 探测；此时报告"偏好备用"会误导调用方。"""
    clock = SimpleNamespace(now=0.0)
    translator = _translator([_ok_response()], backup_script=[_ok_response()])
    translator._breaker_impl = _PrimaryHealthBreaker(
        failure_threshold=1, cooldown_seconds=60.0, clock=lambda: clock.now
    )
    translator._breaker.record_failure()
    assert translator._prefer_backup is True

    clock.now = 61.0
    assert translator._breaker.should_use_backup() is False   # -> HALF_OPEN
    assert translator._prefer_backup is False
    # 读属性不得推进状态机
    assert translator._breaker.state == _PrimaryHealthBreaker.HALF_OPEN


def test_an_open_breaker_starts_on_the_backup_but_keeps_a_primary_fallback():
    translator = _translator(
        [_ok_response()],
        backup_script=[APIError("HTTP 503", status_code=503)] * 2,
    )
    translator._prefer_backup = True

    assert translator._call_with_retry("sys", "usr", [1]) is not None
    assert len(translator._backup_client.calls) == 2
    assert len(translator._client.calls) == 1
    assert translator._prefer_backup is False, "主 API 探测成功后必须切回去"


# ---------------------------------------------------------------------------
# 独立连接检查
# ---------------------------------------------------------------------------
def test_connection_check_uses_its_own_timeout_and_closes_client(monkeypatch):
    import core.llm.client as client_module

    config = APIConfig(base_url="https://example.invalid/v1", timeout=180)
    events = []

    class FakeClient:
        def __init__(self, snapshot):
            events.append(("create", snapshot))

        def check_connection(self, timeout):
            events.append(("check", timeout))

        def close(self):
            events.append(("close",))

    monkeypatch.setattr(client_module, "LLMClient", FakeClient)
    client_module.check_api_connection(config)

    assert events[0][1] is not config
    assert events[1:] == [("check", 30), ("close",)]
    assert config.timeout == 180


def test_connection_check_closes_client_after_failure(monkeypatch):
    import core.llm.client as client_module

    closed = []

    class FakeClient:
        def __init__(self, snapshot):
            pass

        def check_connection(self, timeout):
            raise APIError("服务器不可达", kind=ErrorKind.NETWORK)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(client_module, "LLMClient", FakeClient)
    with pytest.raises(APIError, match="服务器不可达"):
        client_module.check_api_connection(APIConfig(), timeout=45)
    assert closed == [True]


# ---------------------------------------------------------------------------
# 用户中止
# ---------------------------------------------------------------------------
def test_a_stop_signal_from_the_client_is_not_retried_or_failed_over():
    translator = _translator(
        [TranslationStoppedError("已中止")],
        backup_script=[_ok_response()],
    )

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert translator._backup_client.calls == []


def test_a_stop_flag_raised_during_backoff_ends_the_batch(monkeypatch):
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[_ok_response()],
    )

    def stop_midway(seconds, stop_checker=None):
        translator._stop_flag = True
        raise TranslationStoppedError("已中止")

    monkeypatch.setattr("subforge_app.translator._wait_interruptible", stop_midway)

    assert translator._call_with_retry("sys", "usr", [1]) is None
    assert len(translator._client.calls) == 1
    assert translator._backup_client.calls == []


# ---------------------------------------------------------------------------
# 可观测性
# ---------------------------------------------------------------------------
def _always_failing_translator(log_callback):
    """一个能跑完整 translate() 的 Translator，主备都持续返回 503。"""
    from core.subtitles.model import Subtitle

    class _Dead:
        def chat(self, s, u, o):
            raise APIError("HTTP 503", status_code=503)

        def check_connection(self, timeout=10):
            raise AssertionError("翻译时不应触发连接检查")

        def cancel(self):
            pass

    translator = Translator(
        api_config=APIConfig(
            base_url="http://p/v1",
            model="p",
            backup_enabled=True,
            backup_base_url="http://b/v1",
            backup_model="b",
        ),
        translate_config=TranslateConfig(
            batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=1),
            use_glossary=False,
            use_proper_nouns=False,
        ),
        log_callback=log_callback,
    )
    translator._client = _Dead()
    translator._backup_client = _Dead()
    subtitles = [
        Subtitle(id=i, start=f"00:00:0{i},000", end=f"00:00:0{i + 1},000", text=f"hi {i}")
        for i in range(1, 5)
    ]
    return translator, subtitles


def test_the_summary_is_emitted_when_the_run_aborts():
    """汇总原本只在成功路径打印——而翻译失败恰恰是最需要知道主/备分工的时候。"""
    logs = []
    translator, subtitles = _always_failing_translator(logs.append)

    with pytest.raises(APIError):
        translator.translate(subtitles)

    assert any("API 调用汇总" in line for line in logs)


def test_the_summary_is_emitted_when_the_user_stops_mid_run():
    logs = []
    holder = {}

    def log_and_stop(message):
        logs.append(message)
        if "FAILED after retries" in message:
            holder["translator"]._stop_flag = True

    translator, subtitles = _always_failing_translator(log_and_stop)
    holder["translator"] = translator

    translator.translate(subtitles)

    assert any("Translation stopped by user." in line for line in logs)
    assert any("API 调用汇总" in line for line in logs)


def test_a_throwing_log_callback_cannot_replace_the_real_exception():
    """汇总跑在 finally 里；GUI 侧的 _log 是 PyQt 信号，对象销毁后 emit 会抛。
    纯观测代码绝不能顶替掉正在传播的真实异常。"""

    def exploding_log(message):
        if "API 调用汇总" in message:
            raise RuntimeError("wrapped C/C++ object has been deleted")

    translator, subtitles = _always_failing_translator(exploding_log)

    with pytest.raises(APIError, match="连续 3 个批次"):
        translator.translate(subtitles)


def test_run_summary_reports_how_much_each_api_carried():
    translator = _translator(
        [APIError("HTTP 503", status_code=503)] * 3,
        backup_script=[_ok_response()],
    )
    translator._call_with_retry("sys", "usr", [1])
    translator._log_api_summary()

    summary = "\n".join(translator.logged)
    assert "主 API: 0/3" in summary
    assert "备用 API: 1/1" in summary
    assert "server_error=3" in summary
