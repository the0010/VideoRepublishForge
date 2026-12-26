"""``submit_web`` 传输层失败的**相位分类**用例（对应 B-01 / B-03 的「验证」一节）。

``/x/vu/web/add`` 是整条投稿链路上唯一**不可幂等**的调用：服务端一旦受理，
稿件就已经存在。因此本文件断言的核心性质只有一条——

    只要能确认请求已经送达服务端（哪怕响应体读不出来、解析不了），
    就必须归类为 ``SubmitAmbiguousError``（``published_unknown is True``、
    恢复动作里**没有** ``RETRY``）；只有「请求证明没离开本机」才允许
    归类为可安全重试的 ``NetworkError``。

分类错一次的代价是不对称的：把「可能已发布」误判成「可安全重试」，用户点一下
重试就会多出一条重复稿件；反过来只是让用户白跑一趟创作中心。

用例全部离线：要么用假 session 直接投喂异常/响应对象，要么连本机一个已关闭的
端口。没有任何请求会发往 B 站。
"""

from __future__ import annotations

import socket
from typing import Any

import pytest
import requests
import urllib3

from media_sink.bili import client as client_module
from media_sink.bili.client import BiliBiliClient
from media_sink.errors import (
    NetworkError,
    RecoveryAction,
    SubmitAmbiguousError,
    SubmitRejectedError,
    UploadErrorCode,
)

PAYLOAD: dict[str, Any] = {"title": "t", "tid": 17, "videos": []}
CSRF = "jct-must-never-be-logged"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
class _FakeSession:
    """只实现 ``post``：要么抛出预置异常，要么返回预置 ``requests.Response``。"""

    def __init__(self, outcome: BaseException | requests.Response) -> None:
        self._outcome = outcome
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append({"url": url, **kwargs})
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    def close(self) -> None:  # pragma: no cover - 仅供 client.close()
        pass


def _client(outcome: BaseException | requests.Response) -> BiliBiliClient:
    client = BiliBiliClient()
    client._session = _FakeSession(outcome)  # type: ignore[assignment]
    client._bili_jct = CSRF
    client.register_secret(CSRF)
    return client


def _response(body: bytes, *, status: int = 200, content_type: str = "text/html") -> requests.Response:
    """一个内容已就位的真实 ``requests.Response``，好让 ``.json()`` 真的去解析。"""
    response = requests.Response()
    response.status_code = status
    response.url = client_module.SUBMIT_WEB_URL
    response.encoding = "utf-8"
    response.headers["Content-Type"] = content_type
    response._content = body
    response._content_consumed = True
    return response


class _BrokenRaw:
    """``urllib3`` 响应的最小替身：流到一半连接断掉。

    走 ``Response.iter_content`` 的真实路径——``requests`` 会把 ``ProtocolError``
    包成 ``ChunkedEncodingError``，正是「服务端已回 200、socket 中途断」的形状。
    """

    def stream(self, *_args: Any, **_kwargs: Any) -> Any:
        yield b'{"code": 0, "data": '
        raise urllib3.exceptions.ProtocolError("connection broken: IncompleteRead")

    def release_conn(self) -> None:
        pass


def _truncated_response() -> requests.Response:
    response = _response(b"", content_type="application/json")
    response._content = False  # type: ignore[assignment]
    response._content_consumed = False
    response.raw = _BrokenRaw()  # type: ignore[assignment]
    return response


def _assert_ambiguous(error: Any) -> None:
    """危险路径的完整契约，四个场景共用。"""
    assert isinstance(error, SubmitAmbiguousError)
    assert not isinstance(error, SubmitRejectedError)
    assert error.code is UploadErrorCode.SUBMIT_AMBIGUOUS
    assert error.published_unknown is True
    # 最关键的一条：绝不能给出直接重试入口，否则就是重复投稿。
    assert RecoveryAction.RETRY not in error.recovery_actions
    assert CSRF not in error.detail
    assert CSRF not in str(error)


# --------------------------------------------------------------------------- #
# 1. 连接被拒 —— 请求证明没离开本机 → NetworkError（可安全重试）
# --------------------------------------------------------------------------- #
def test_connection_refused_is_retryable_network_error() -> None:
    # ``requests`` 把 urllib3 的连接期异常包进 ``ConnectionError``，原异常留在
    # ``__context__`` 里（因为包装发生在 ``except`` 块内）——这里照搬这个形状。
    underlying = urllib3.exceptions.NewConnectionError(
        None,  # type: ignore[arg-type]
        "Failed to establish a new connection: [Errno 111] Connection refused",
    )
    refused = requests.ConnectionError(underlying)
    refused.__context__ = underlying
    with pytest.raises(NetworkError) as excinfo:
        _client(refused).submit_web(PAYLOAD)

    error = excinfo.value
    assert not isinstance(error, SubmitAmbiguousError)
    assert error.published_unknown is False
    assert RecoveryAction.RETRY in error.recovery_actions


def test_real_socket_connection_refused_is_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一条性质，但走真实 ``requests``——保证异常链的形状不是我们臆造的。"""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # 端口此刻已关闭：连接会被立即拒绝，不会有任何字节发出去。
    monkeypatch.setattr(client_module, "SUBMIT_WEB_URL", f"http://127.0.0.1:{port}/x/vu/web/add")

    client = BiliBiliClient()
    client._bili_jct = CSRF
    try:
        with pytest.raises(NetworkError) as excinfo:
            client.submit_web(PAYLOAD)
    finally:
        client.close()
    assert not isinstance(excinfo.value, SubmitAmbiguousError)


def test_dns_failure_is_network_error() -> None:
    chained = requests.ConnectionError("nodename nor servname provided")
    chained.__cause__ = socket.gaierror(-2, "Name or service not known")
    with pytest.raises(NetworkError):
        _client(chained).submit_web(PAYLOAD)


def test_connect_timeout_is_network_error() -> None:
    with pytest.raises(NetworkError):
        _client(requests.ConnectTimeout("connect timed out")).submit_web(PAYLOAD)


# --------------------------------------------------------------------------- #
# 2. 连接成功后读超时 —— 请求已发出 → 危险
# --------------------------------------------------------------------------- #
def test_read_timeout_is_ambiguous() -> None:
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(requests.ReadTimeout("read timed out")).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)


def test_submit_uses_split_connect_read_timeouts() -> None:
    """读取阶段必须留足时间，否则慢响应会被误当成失败（B-01 的起因）。"""
    client = _client(requests.ReadTimeout("read timed out"))
    with pytest.raises(SubmitAmbiguousError):
        client.submit_web(PAYLOAD)
    timeout = client._session.calls[0]["timeout"]  # type: ignore[attr-defined]
    assert timeout == (
        client_module.SUBMIT_CONNECT_TIMEOUT_SECONDS,
        client_module.SUBMIT_READ_TIMEOUT_SECONDS,
    )
    assert client_module.SUBMIT_READ_TIMEOUT_SECONDS >= 120


# --------------------------------------------------------------------------- #
# 3. 服务端已 200 但 socket 中断 —— 服务端答过了 → 危险
# --------------------------------------------------------------------------- #
def test_body_dies_mid_read_is_ambiguous() -> None:
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_truncated_response()).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)
    assert isinstance(excinfo.value.__cause__, requests.exceptions.ChunkedEncodingError)


# --------------------------------------------------------------------------- #
# 4. 200 但响应体不是合法 JSON —— 回归：曾被误判为 SubmitRejectedError
# --------------------------------------------------------------------------- #
GATEWAY_HTML = b"<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>"


def test_html_error_page_is_ambiguous_not_rejected() -> None:
    """``requests.exceptions.JSONDecodeError`` 同时继承 ``ValueError`` 与
    ``RequestException``；早先 ``except ValueError`` 排在前面，于是网关返回的
    HTML 页被判成「提交被拒、可直接重试」——而此时稿件可能已经被受理。
    """
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_response(GATEWAY_HTML, status=502)).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)
    assert isinstance(excinfo.value.__cause__, ValueError)
    assert "502" in excinfo.value.detail


def test_two_hundred_with_unparseable_body_is_ambiguous() -> None:
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_response(b"not json at all", content_type="application/json")).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)


def test_empty_body_is_ambiguous() -> None:
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_response(b"", content_type="application/json")).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)


def test_json_decode_error_subclasses_both_bases() -> None:
    """守住上面那条修复的前提：类型层级一旦变了，分支顺序的推理就得重做。"""
    assert issubclass(requests.exceptions.JSONDecodeError, ValueError)
    assert issubclass(requests.exceptions.JSONDecodeError, requests.RequestException)


# --------------------------------------------------------------------------- #
# 5. 正常路径不受影响
# --------------------------------------------------------------------------- #
def test_valid_json_body_is_returned_unchanged() -> None:
    response = _response(b'{"code": 0, "data": {"bvid": "BV1"}}', content_type="application/json")
    assert _client(response).submit_web(PAYLOAD) == {"code": 0, "data": {"bvid": "BV1"}}


def test_business_rejection_still_reaches_the_caller() -> None:
    """业务层拒绝（合法 JSON、非 0 code）仍由 ``submit`` 分类，不该被误伤。"""
    response = _response(
        '{"code": 21001, "message": "标题不合法"}'.encode("utf-8"),
        content_type="application/json",
    )
    assert _client(response).submit_web(PAYLOAD)["code"] == 21001


# --------------------------------------------------------------------------- #
# 6. 合法 JSON 但不是完整业务结果（N-03）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "body",
    [
        b"[]",  # 合法 JSON 数组
        b"null",
        b'"ok"',
        b"123",
        b'{"message": "accepted"}',  # 对象，但没有 code
        b'{"code": "0"}',  # code 是字符串
        b'{"code": null}',
        b'{"code": 0.0}',  # 浮点，不能证明是业务 code
        b"true",  # bool 不是 code：True == 1 会被读成「被拒绝」
    ],
)
def test_json_that_is_not_a_business_result_is_ambiguous(body: bytes) -> None:
    """N-03：能被 ``json.loads`` 解析 ≠ 能证明服务端做了什么。

    ``/x/vu/web/add`` 已经发出去了。响应体是 ``[]``、``null``、缺 ``code`` 或
    ``code`` 不是整数时，旧实现原样返回，``submit`` 随后在 ``ret.get()`` /
    ``int(...)`` 上炸掉，被服务层翻译成普通的可重试失败——而稿件可能已经发布，
    用户一点重试就是第二条稿件。凡是不能证明的，一律按「可能已发布」处理。
    """
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_response(body, content_type="application/json")).submit_web(PAYLOAD)
    _assert_ambiguous(excinfo.value)


def test_ambiguous_shape_detail_never_leaks_the_csrf_token() -> None:
    with pytest.raises(SubmitAmbiguousError) as excinfo:
        _client(_response(b"[]", content_type="application/json")).submit_web(PAYLOAD)
    assert CSRF not in excinfo.value.detail


def test_a_business_rejection_object_is_still_returned_not_swallowed() -> None:
    """收紧不能误伤真实的业务拒绝：整数 ``code`` 就是完整结果。"""
    response = _response(
        b'{"code": -400, "message": "request error"}', content_type="application/json"
    )
    assert _client(response).submit_web(PAYLOAD)["code"] == -400
