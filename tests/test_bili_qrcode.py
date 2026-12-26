"""``media_sink.bili.qrcode_login`` 的状态映射、取消/超时与脱敏用例。

全部进默认 lane（``not network and not serial``）：这里**没有一条真实联网用例**，
client 一律是本文件里的打桩对象，``request_json`` 由每个用例自己喂响应。

假值一律带 ``do-not-log`` 字样，这样「URL / Cookie 有没有漏进日志或异常消息」的
断言可以直接 ``assert VALUE not in text``——口径与 ``tests/test_bili_credential.py``
完全一致。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import pytest

from media_sink.errors import (
    BiliUploadError,
    CookieInvalidError,
    LoginFailedError,
    RecoveryAction,
    UploadErrorCode,
    UploadFailedError,
)
from media_sink.bili.credential import REQUIRED_COOKIE_KEYS, normalize_cookies
from media_sink.bili.qrcode_login import (
    APP_KEY,
    QRCODE_AUTH_CODE_URL,
    QRCODE_POLL_URL,
    QrcodePollResult,
    QrcodeSession,
    QrcodeState,
    poll_qrcode,
    request_qrcode,
    wait_for_scan,
)


QRCODE_URL = "https://passport.bilibili.com/h5-app/passport/login/scan?auth_code=fake-authcode-do-not-log"
AUTH_CODE = "fake-authcode-do-not-log"
SESSDATA_VALUE = "fake-sessdata-do-not-log"
BILI_JCT_VALUE = "fake-bilijct-do-not-log"
DEDE_USER_ID_VALUE = "12345678"


def _success_payload() -> dict[str, Any]:
    """上游 TV 登录成功响应的嵌套形状（bili_webup.py:352 读的就是这个结构）。"""
    return {
        "code": 0,
        "message": "0",
        "data": {
            "token_info": {
                "mid": 12345678,
                "access_token": "fake-access-token-do-not-log",
                "refresh_token": "fake-refresh-token-do-not-log",
            },
            "cookie_info": {
                "cookies": [
                    {"name": "SESSDATA", "value": SESSDATA_VALUE, "http_only": 1},
                    {"name": "bili_jct", "value": BILI_JCT_VALUE, "http_only": 0},
                    {"name": "DedeUserID", "value": DEDE_USER_ID_VALUE, "http_only": 0},
                ]
            },
        },
    }


class StubClient:
    """只实现 ``BiliBiliClient`` 扩展面里本模块用到的两个公开方法。"""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.secrets: list[str] = []

    def request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError("打桩 client 的响应用完了，说明被多轮询了一次")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def register_secret(self, value: str | None) -> None:
        if value:
            self.secrets.append(value)


class RecordingEvent(threading.Event):
    """真实 ``threading.Event``，额外记录每次 ``wait`` 的时长。

    用它替代「量墙钟」的写法：轮询间隔是否被尊重可以确定性断言，不引入
    时序竞态，也就不必进 serial lane。
    """

    def __init__(self, *, set_after: int | None = None) -> None:
        super().__init__()
        self.waits: list[float | None] = []
        self._set_after = set_after

    def wait(self, timeout: float | None = None) -> bool:  # type: ignore[override]
        self.waits.append(timeout)
        if self._set_after is not None and len(self.waits) >= self._set_after:
            self.set()
        return self.is_set()


def _session(**kwargs: Any) -> QrcodeSession:
    params: dict[str, Any] = {"url": QRCODE_URL, "auth_code": AUTH_CODE}
    params.update(kwargs)
    return QrcodeSession(**params)


# ----------------------------------------------------------------- 申请二维码


def test_request_qrcode_returns_session_with_url_and_auth_code() -> None:
    client = StubClient([{"code": 0, "data": {"url": QRCODE_URL, "auth_code": AUTH_CODE}}])
    session = request_qrcode(client)

    assert session.url == QRCODE_URL
    assert session.auth_code == AUTH_CODE
    assert not session.is_expired
    assert session.seconds_remaining > 0

    method, url, kwargs = client.calls[0]
    assert (method, url) == ("post", QRCODE_AUTH_CODE_URL)
    payload = kwargs["data"]
    assert payload["appkey"] == APP_KEY
    assert payload["local_id"] == "0"
    # 签名必须存在且是 md5 十六进制串（上游 bili_webup.py:213-214）。
    assert len(payload["sign"]) == 32
    assert int(payload["sign"], 16) >= 0


def test_request_qrcode_registers_url_as_secret() -> None:
    client = StubClient([{"code": 0, "data": {"url": QRCODE_URL, "auth_code": AUTH_CODE}}])
    request_qrcode(client)
    # 二维码 URL 在有效期内等同于凭据，必须让 client 知道它不可入日志。
    assert QRCODE_URL in client.secrets
    assert AUTH_CODE in client.secrets


def test_request_qrcode_rejects_non_zero_code() -> None:
    """用户此刻在登录，界面不能再说「投稿失败」。"""
    client = StubClient([{"code": -400, "message": "请求错误"}])
    with pytest.raises(LoginFailedError) as excinfo:
        request_qrcode(client)

    error = excinfo.value
    assert error.code is UploadErrorCode.LOGIN_FAILED
    assert "投稿" not in str(error)
    # 原始 code/message 只走诊断通道。
    assert error.detail == "code=-400, message=请求错误"
    assert "-400" not in str(error)
    # 二维码申请失败的出路是重新生成一张，不是重发同一个请求。
    assert RecoveryAction.NEW_QRCODE in error.recovery_actions
    assert RecoveryAction.RETRY not in error.recovery_actions


def test_request_qrcode_rejects_incomplete_payload() -> None:
    client = StubClient([{"code": 0, "data": {"url": QRCODE_URL}}])
    with pytest.raises(LoginFailedError) as excinfo:
        request_qrcode(client)
    assert QRCODE_URL not in str(excinfo.value)
    assert QRCODE_URL not in (excinfo.value.detail or "")


def test_request_qrcode_rejects_a_response_without_a_data_object() -> None:
    client = StubClient([{"code": 0, "data": None}])
    with pytest.raises(LoginFailedError) as excinfo:
        request_qrcode(client)
    assert excinfo.value.code is UploadErrorCode.LOGIN_FAILED


def test_request_qrcode_still_reports_rate_limiting_as_rate_limiting() -> None:
    """限流是传输层性质：登录口径不会把它一并吞成「登录失败」。"""
    client = StubClient([{"code": 1, "message": "请求过于频繁"}])
    with pytest.raises(BiliUploadError) as excinfo:
        request_qrcode(client)
    assert excinfo.value.code is UploadErrorCode.RATE_LIMITED


def test_expiry_and_cancel_stay_return_values_not_exceptions() -> None:
    """回归护栏：登录语义的错误类不得把这两个正常终态改写成异常。

    过期与用户取消是流程的正常出口，必须仍然是 ``QrcodePollResult``。
    """
    expired_session = _session(ttl_seconds=0.0)
    result = poll_qrcode(StubClient([]), expired_session)  # 没有预置响应＝不该发请求
    assert result.state is QrcodeState.EXPIRED

    event = RecordingEvent()
    event.set()
    cancelled = wait_for_scan(StubClient([]), _session(), timeout=5.0, cancel_event=event)
    assert cancelled.state is QrcodeState.CANCELLED


# --------------------------------------------------------------- 状态码映射


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, QrcodeState.SUCCESS),
        (86038, QrcodeState.EXPIRED),
        (86090, QrcodeState.SCANNED),
        (86039, QrcodeState.WAITING),
        (86101, QrcodeState.WAITING),
        # 未知非零 code 保守地按「继续等」处理，不猜成过期。
        (12345, QrcodeState.WAITING),
    ],
)
def test_poll_maps_code_to_state(code: int, expected: QrcodeState) -> None:
    payload = _success_payload() if code == 0 else {"code": code, "message": "stub"}
    client = StubClient([payload])
    result = poll_qrcode(client, _session())
    assert result.state is expected
    assert result.code == code


def test_poll_terminal_states() -> None:
    assert QrcodePollResult(state=QrcodeState.SUCCESS).is_final
    assert QrcodePollResult(state=QrcodeState.EXPIRED).is_final
    assert QrcodePollResult(state=QrcodeState.CANCELLED).is_final
    assert not QrcodePollResult(state=QrcodeState.WAITING).is_final
    assert not QrcodePollResult(state=QrcodeState.SCANNED).is_final


def test_poll_sends_auth_code_and_signature() -> None:
    client = StubClient([{"code": 86039}])
    poll_qrcode(client, _session())
    method, url, kwargs = client.calls[0]
    assert (method, url) == ("post", QRCODE_POLL_URL)
    assert kwargs["data"]["auth_code"] == AUTH_CODE
    assert len(kwargs["data"]["sign"]) == 32


# --------------------------------------------------------------------- 过期


def test_expired_session_short_circuits_without_request() -> None:
    client = StubClient([])  # 一条响应都没有：真发请求就会 AssertionError
    stale = _session(created_at=time.monotonic() - 10.0, ttl_seconds=1.0)
    assert stale.is_expired
    result = poll_qrcode(client, stale)
    assert result.state is QrcodeState.EXPIRED
    assert client.calls == []


def test_session_ttl_countdown() -> None:
    fresh = _session(ttl_seconds=100.0)
    assert 0 < fresh.seconds_remaining <= 100.0
    assert not fresh.is_expired


# ------------------------------------------------------------- 成功后 cookie


def test_success_cookies_match_normalize_cookies_shape() -> None:
    client = StubClient([_success_payload()])
    result = poll_qrcode(client, _session())

    assert result.state is QrcodeState.SUCCESS
    cookies = dict(result.cookies)
    # 形状必须与 credential.normalize_cookies 的输出完全一致，才能直接 save()。
    assert cookies == normalize_cookies(_success_payload()["data"])
    assert REQUIRED_COOKIE_KEYS <= set(cookies)
    assert cookies["SESSDATA"] == SESSDATA_VALUE
    assert all(isinstance(name, str) and isinstance(value, str) for name, value in cookies.items())


def test_success_cookies_are_registered_as_secrets() -> None:
    client = StubClient([_success_payload()])
    poll_qrcode(client, _session())
    assert SESSDATA_VALUE in client.secrets
    assert BILI_JCT_VALUE in client.secrets


def test_success_missing_required_cookie_is_rejected() -> None:
    payload = _success_payload()
    payload["data"]["cookie_info"]["cookies"] = [
        {"name": "SESSDATA", "value": SESSDATA_VALUE},
        {"name": "DedeUserID", "value": DEDE_USER_ID_VALUE},
    ]
    client = StubClient([payload])
    with pytest.raises(CookieInvalidError) as excinfo:
        poll_qrcode(client, _session())
    surface = str(excinfo.value) + (excinfo.value.detail or "")
    assert "bili_jct" in surface  # 报的是键名
    assert SESSDATA_VALUE not in surface  # 不是取值


def test_success_without_cookie_info_is_rejected() -> None:
    payload = _success_payload()
    payload["data"] = {"token_info": {"mid": 1}}
    client = StubClient([payload])
    with pytest.raises(BiliUploadError):
        poll_qrcode(client, _session())


# --------------------------------------------------- wait_for_scan：取消与超时


def test_wait_for_scan_returns_success_after_intermediate_states() -> None:
    client = StubClient([{"code": 86101}, {"code": 86090}, _success_payload()])
    event = RecordingEvent()
    seen: list[QrcodeState] = []

    result = wait_for_scan(
        client, _session(), timeout=30.0, interval=0.0, cancel_event=event, on_state=seen.append
    )

    assert result.state is QrcodeState.SUCCESS
    assert seen == [QrcodeState.WAITING, QrcodeState.SCANNED, QrcodeState.SUCCESS]
    assert dict(result.cookies)["bili_jct"] == BILI_JCT_VALUE


def test_wait_for_scan_honours_poll_interval() -> None:
    """轮询间隔必须真的被等待，而不是被忽略掉打成忙轮询。"""
    client = StubClient([{"code": 86101}, {"code": 86090}, _success_payload()])
    event = RecordingEvent()

    wait_for_scan(client, _session(), timeout=30.0, interval=1.25, cancel_event=event)

    # 三次轮询之间有两次间隔等待，且时长就是传入的 interval。
    assert event.waits == [1.25, 1.25]


def test_wait_for_scan_cancel_event_stops_immediately() -> None:
    event = RecordingEvent()
    event.set()
    client = StubClient([])  # 已取消：一次请求都不该发出

    result = wait_for_scan(client, _session(), timeout=30.0, interval=5.0, cancel_event=event)

    assert result.state is QrcodeState.CANCELLED
    assert client.calls == []


def test_wait_for_scan_cancel_between_polls() -> None:
    # 第二次间隔等待时置位：应在第三次轮询发出前就返回 CANCELLED。
    event = RecordingEvent(set_after=2)
    client = StubClient([{"code": 86101}, {"code": 86090}])
    seen: list[QrcodeState] = []

    result = wait_for_scan(
        client, _session(), timeout=30.0, interval=0.01, cancel_event=event, on_state=seen.append
    )

    assert result.state is QrcodeState.CANCELLED
    assert len(client.calls) == 2
    assert seen[-1] is QrcodeState.CANCELLED


def test_wait_for_scan_timeout_returns_expired() -> None:
    client = StubClient([])  # timeout=0：还没轮询就到期
    result = wait_for_scan(client, _session(), timeout=0.0, interval=0.0)
    assert result.state is QrcodeState.EXPIRED
    assert client.calls == []


def test_wait_for_scan_stops_on_server_expiry() -> None:
    client = StubClient([{"code": 86101}, {"code": 86038}])
    event = RecordingEvent()
    result = wait_for_scan(
        client, _session(), timeout=30.0, interval=0.0, cancel_event=event
    )
    assert result.state is QrcodeState.EXPIRED
    assert len(client.calls) == 2


def test_wait_for_scan_propagates_transport_error() -> None:
    client = StubClient([UploadFailedError("boom")])
    with pytest.raises(BiliUploadError):
        wait_for_scan(client, _session(), timeout=30.0, interval=0.0)


# ------------------------------------------------------------------- 脱敏


def test_repr_never_leaks_url_or_auth_code() -> None:
    session = _session()
    for rendered in (repr(session), str(session), f"{session}"):
        assert QRCODE_URL not in rendered
        assert AUTH_CODE not in rendered
        assert "<redacted>" in rendered


def test_poll_result_repr_never_leaks_cookie_values() -> None:
    client = StubClient([_success_payload()])
    result = poll_qrcode(client, _session())
    for rendered in (repr(result), str(result), f"{result}"):
        assert SESSDATA_VALUE not in rendered
        assert BILI_JCT_VALUE not in rendered
        assert "SESSDATA" in rendered  # 键名可见，取值不可见


def test_logs_never_contain_qrcode_url_or_cookies(caplog: pytest.LogCaptureFixture) -> None:
    client = StubClient(
        [
            {"code": 0, "data": {"url": QRCODE_URL, "auth_code": AUTH_CODE}},
            {"code": 86090},
            _success_payload(),
        ]
    )
    with caplog.at_level(logging.DEBUG, logger="media_sink.bili.qrcode_login"):
        session = request_qrcode(client)
        poll_qrcode(client, session)
        poll_qrcode(client, session)

    text = caplog.text
    assert text  # 确实记了日志，否则这条断言毫无意义
    assert QRCODE_URL not in text
    assert AUTH_CODE not in text
    assert SESSDATA_VALUE not in text
    assert BILI_JCT_VALUE not in text


def test_server_message_is_redacted_into_result(caplog: pytest.LogCaptureFixture) -> None:
    client = StubClient([{"code": 86039, "message": f"Cookie: {SESSDATA_VALUE}"}])
    result = poll_qrcode(client, _session())
    assert SESSDATA_VALUE not in result.message
    assert "[redacted]" in result.message
