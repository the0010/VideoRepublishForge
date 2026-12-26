"""``media_sink.bili.archives`` 的稿件列表、稿件编辑与「追加分 P 不可用」用例。

全部走打桩 client，**没有任何真实网络请求**，也没有 ``serial`` / ``network``
标记：这些用例只验证「发出去的请求长什么样」与「响应怎么解析」，不依赖真实
时序、真实窗口或真实外网。

稿件编辑（``x/vu/web/edit``）会**不可逆地覆盖线上已发布稿件**，因此本文件里
绝不允许出现真实调用该接口的用例。``_StubClient`` 只记录请求、返回预置响应，
永远不会把请求真正发出去；``assert_no_requests`` 则用来断言「拒绝路径上一个
请求都没发」——这是本模块最重要的安全性质。
"""

from __future__ import annotations

from typing import Any

import pytest

from media_sink.bili.archives import (
    APPEND_UNSUPPORTED_DETAIL,
    ARCHIVE_EDIT_URL,
    ARCHIVES_URL,
    MAX_ARCHIVE_PAGES,
    STATUS_ALL,
    STATUS_PUBLISHED,
    ArchiveSummary,
    append_video_to_archive,
    build_edit_payload,
    edit_archive,
    fetch_archive_page,
    list_all_archives,
    list_archives,
)
from media_sink.errors import (
    ArchiveAppendUnsupportedError,
    BiliUploadError,
    CookieExpiredError,
    MetaInvalidError,
    NotLoggedInError,
    RecoveryAction,
    ResourceNotFoundError,
    SubmitRejectedError,
    UploadErrorCode,
    UploadFailedError,
)
from media_sink.models import ArchiveMeta


# --------------------------------------------------------------------------- #
# 打桩 client
# --------------------------------------------------------------------------- #
class _StubClient:
    """只暴露 ``client.py`` 的三个扩展点：``csrf`` / ``request_json`` / ``register_secret``。

    刻意不继承 ``BiliBiliClient``：继承会带进真实 ``requests.Session``，一旦被测
    代码走错分支就可能真的发出请求。这里的 ``request_json`` 是唯一出口，任何
    请求都只会变成 ``self.calls`` 里的一条记录。
    """

    def __init__(self, responses: list[Any] | None = None, *, csrf: str = "jct-do-not-log") -> None:
        self._csrf = csrf
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    @property
    def csrf(self) -> str:
        return self._csrf

    def register_secret(self, value: str | None) -> None:  # pragma: no cover - 未被本模块调用
        pass

    def request_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": kwargs.get("params"),
                "json": kwargs.get("json"),
                "timeout": kwargs.get("timeout"),
            }
        )
        if not self._responses:
            raise AssertionError(f"打桩 client 收到了未预置响应的请求：{method} {url}")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _archive(**overrides: Any) -> dict[str, Any]:
    """一条 ``arc_audits[i].Archive``，字段名取自上游 ``Archive`` 结构体。"""
    entry = {
        "aid": 123456,
        "bvid": "BV1test",
        "title": "标题",
        "cover": "//i0.hdslb.com/cover.jpg",
        "reject_reason": "",
        "reject_reason_url": "",
        "duration": 61,
        "desc": "简介",
        "state": 0,
        "state_desc": "已发布",
        "dtime": 0,
        "ptime": 1700000000,
        "ctime": 1699999999,
    }
    entry.update(overrides)
    return entry


def _page(ps: int, count: int, entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "code": 0,
        "message": "0",
        "data": {
            "page": {"ps": ps, "count": count},
            "arc_audits": [{"Archive": entry} for entry in entries],
        },
    }


def assert_no_requests(client: _StubClient) -> None:
    assert client.calls == [], f"拒绝路径上不应发出任何请求，实际发出了 {client.calls}"


# --------------------------------------------------------------------------- #
# 列表：请求形状
# --------------------------------------------------------------------------- #
def test_list_archives_sends_upstream_query_shape() -> None:
    client = _StubClient([_page(10, 1, [_archive()])])

    list_archives(client)

    (call,) = client.calls
    assert call["method"] == "get"
    assert call["url"] == ARCHIVES_URL
    # 上游 bilibili.rs:880 只发 status 与 pn 两个参数。
    assert call["params"] == {"status": STATUS_ALL, "pn": 1}
    assert call["json"] is None
    assert call["timeout"] is not None


def test_list_archives_omits_ps_unless_requested() -> None:
    client = _StubClient([_page(10, 1, [_archive()]), _page(30, 1, [_archive()])])

    list_archives(client)
    assert "ps" not in client.calls[0]["params"]

    list_archives(client, status=STATUS_PUBLISHED, pn=2, ps=30)
    assert client.calls[1]["params"] == {"status": STATUS_PUBLISHED, "pn": 2, "ps": 30}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "all"},  # 上游把 "all" 翻译成三元组后才发出，不是接口认识的词
        {"status": "deleted"},
        {"pn": 0},
        {"ps": 0},
    ],
)
def test_list_archives_rejects_bad_arguments_without_requesting(kwargs: dict[str, Any]) -> None:
    client = _StubClient()

    with pytest.raises(MetaInvalidError):
        list_archives(client, **kwargs)

    assert_no_requests(client)


# --------------------------------------------------------------------------- #
# 列表：响应解析
# --------------------------------------------------------------------------- #
def test_list_archives_parses_every_declared_field() -> None:
    client = _StubClient([_page(10, 1, [_archive(state=-30, state_desc="审核中")])])

    (archive,) = list_archives(client)

    assert isinstance(archive, ArchiveSummary)
    assert archive.aid == 123456
    assert archive.bvid == "BV1test"
    assert archive.title == "标题"
    assert archive.cover == "//i0.hdslb.com/cover.jpg"
    assert archive.reject_reason == ""
    assert archive.reject_reason_url == ""
    assert archive.duration == 61
    assert archive.desc == "简介"
    assert archive.state == -30
    assert archive.state_desc == "审核中"
    assert archive.dtime == 0
    assert archive.ptime == 1700000000
    assert archive.ctime == 1699999999


def test_unknown_response_fields_survive_in_raw() -> None:
    client = _StubClient([_page(10, 1, [_archive(no_reprint=1, extra={"a": 1})])])

    (archive,) = list_archives(client)

    # 没有上游依据的字段不做成 DTO 字段，但也不能丢。
    assert archive.raw["no_reprint"] == 1
    assert archive.raw["extra"] == {"a": 1}
    assert not hasattr(archive, "no_reprint")


def test_empty_account_returns_empty_tuple() -> None:
    client = _StubClient([{"code": 0, "data": {"page": {"ps": 10, "count": 0}}}])

    assert list_archives(client) == ()


def test_missing_entries_on_non_empty_result_is_an_error() -> None:
    """上游 :276-279 在这里报错而不是返回空列表，本地保留该行为。"""
    client = _StubClient([{"code": 0, "data": {"page": {"ps": 10, "count": 7}}}])

    with pytest.raises(UploadFailedError):
        list_archives(client)


def test_malformed_entry_is_reported_not_silently_dropped() -> None:
    client = _StubClient(
        [{"code": 0, "data": {"page": {"ps": 10, "count": 1}, "arc_audits": [{"unexpected": {}}]}}]
    )

    with pytest.raises(UploadFailedError):
        list_archives(client)


def test_missing_pagination_metadata_is_an_error() -> None:
    client = _StubClient([{"code": 0, "data": {"arc_audits": []}}])

    with pytest.raises(UploadFailedError):
        list_archives(client)


# --------------------------------------------------------------------------- #
# 列表：错误码分类
# --------------------------------------------------------------------------- #
def test_expired_session_code_is_classified() -> None:
    client = _StubClient([{"code": -101, "message": "账号未登录", "data": None}])

    with pytest.raises(CookieExpiredError):
        list_archives(client)


def test_unknown_error_code_falls_back_to_upload_failed_with_detail() -> None:
    client = _StubClient([{"code": 20001, "message": "", "data": None}])

    with pytest.raises(UploadFailedError) as excinfo:
        list_archives(client)

    assert "20001" in excinfo.value.detail


# --------------------------------------------------------------------------- #
# 列表：分页
# --------------------------------------------------------------------------- #
def test_pagination_walks_every_page() -> None:
    client = _StubClient(
        [
            _page(2, 5, [_archive(aid=1), _archive(aid=2)]),
            _page(2, 5, [_archive(aid=3), _archive(aid=4)]),
            _page(2, 5, [_archive(aid=5)]),
        ]
    )

    page = fetch_archive_page(client)

    assert [call["params"]["pn"] for call in client.calls] == [1, 2, 3]
    assert [archive.aid for archive in page.archives] == [1, 2, 3, 4, 5]
    assert page.page_size == 2
    assert page.total == 5
    assert page.total_pages == 3
    assert page.fetched_pages == 3
    assert page.truncated is False


def test_max_pages_clamps_the_walk_and_flags_truncation() -> None:
    client = _StubClient(
        [
            _page(2, 5, [_archive(aid=1), _archive(aid=2)]),
            _page(2, 5, [_archive(aid=3), _archive(aid=4)]),
        ]
    )

    page = fetch_archive_page(client, max_pages=2)

    assert len(client.calls) == 2
    assert page.fetched_pages == 2
    assert page.total_pages == 3
    assert page.truncated is True


def test_unbounded_request_is_still_capped_at_the_module_ceiling() -> None:
    """``max_pages=None`` 不代表无限翻页——上限仍是 ``MAX_ARCHIVE_PAGES``。"""
    total = MAX_ARCHIVE_PAGES * 10 + 5  # 比上限多出一页
    client = _StubClient([_page(1, total, [_archive(aid=i)]) for i in range(MAX_ARCHIVE_PAGES)])

    page = fetch_archive_page(client, max_pages=None)

    assert len(client.calls) == MAX_ARCHIVE_PAGES
    assert page.fetched_pages == MAX_ARCHIVE_PAGES
    assert page.truncated is True


def test_pagination_metadata_change_between_pages_is_an_error() -> None:
    client = _StubClient(
        [
            _page(2, 5, [_archive(aid=1), _archive(aid=2)]),
            _page(2, 9, [_archive(aid=3), _archive(aid=4)]),
        ]
    )

    with pytest.raises(UploadFailedError):
        fetch_archive_page(client)


def test_from_page_beyond_the_result_is_rejected() -> None:
    client = _StubClient([_page(10, 5, [_archive()])])

    with pytest.raises(MetaInvalidError):
        fetch_archive_page(client, from_page=3)


def test_list_all_archives_projects_to_the_entries() -> None:
    client = _StubClient([_page(10, 2, [_archive(aid=1), _archive(aid=2)])])

    archives = list_all_archives(client)

    assert [archive.aid for archive in archives] == [1, 2]


@pytest.mark.parametrize("kwargs", [{"from_page": 0}, {"max_pages": 0}, {"status": "nope"}])
def test_fetch_archive_page_validates_before_requesting(kwargs: dict[str, Any]) -> None:
    client = _StubClient()

    with pytest.raises(MetaInvalidError):
        fetch_archive_page(client, **kwargs)

    assert_no_requests(client)


# --------------------------------------------------------------------------- #
# 编辑：payload 构造
# --------------------------------------------------------------------------- #
def _meta() -> ArchiveMeta:
    return ArchiveMeta(
        title="改后的标题",
        tid=122,
        tags=("标签一", "标签二"),
        copyright=2,
        source="https://example.invalid/original",
        desc="改后的简介",
    )


def test_build_edit_payload_reuses_the_submit_payload_and_adds_aid_only() -> None:
    videos = [{"title": "P1", "filename": "abc", "desc": ""}]

    payload = build_edit_payload(_meta(), aid=987, videos=videos, cover_url="//cover")

    # 与投稿同形：这些键必须来自 build_submit_payload，不是本模块另写一份。
    assert payload["title"] == "改后的标题"
    assert payload["tid"] == 122
    assert payload["tag"] == "标签一,标签二"
    assert payload["cover"] == "//cover"
    assert payload["videos"] == videos
    assert payload["subtitle"] == {"open": 0, "lan": ""}
    # 标识字段只有 aid（上游 Studio.aid）；bvid 不在 Studio 里，不能凭空加。
    assert payload["aid"] == 987
    assert "bvid" not in payload


def test_build_edit_payload_rejects_a_missing_aid() -> None:
    with pytest.raises(MetaInvalidError):
        build_edit_payload(_meta(), aid=0, videos=[{"filename": "abc"}], cover_url="")


# --------------------------------------------------------------------------- #
# 编辑：请求形状与拒绝路径
# --------------------------------------------------------------------------- #
def _edit_payload() -> dict[str, Any]:
    return build_edit_payload(
        _meta(), aid=987, videos=[{"title": "P1", "filename": "abc", "desc": ""}], cover_url="//c"
    )


def test_edit_archive_posts_csrf_in_the_query_and_payload_in_the_body() -> None:
    client = _StubClient([{"code": 0, "message": "0", "data": {"aid": 987, "bvid": "BV1test"}}])

    response = edit_archive(client, _edit_payload())

    (call,) = client.calls
    assert call["method"] == "post"
    assert call["url"] == ARCHIVE_EDIT_URL
    # csrf 走 query string（上游 bilibili.rs:588 / bili_webup_sync.py:731），不进 body。
    assert call["params"]["csrf"] == "jct-do-not-log"
    assert isinstance(call["params"]["t"], int)
    assert "csrf" not in call["json"]
    assert call["json"]["aid"] == 987
    assert call["json"]["title"] == "改后的标题"
    assert response["data"]["bvid"] == "BV1test"


def test_edit_archive_refuses_before_requesting_when_not_logged_in() -> None:
    client = _StubClient(csrf="")

    with pytest.raises(NotLoggedInError):
        edit_archive(client, _edit_payload())

    assert_no_requests(client)


def test_edit_archive_refuses_a_payload_without_aid() -> None:
    payload = _edit_payload()
    payload.pop("aid")
    client = _StubClient()

    with pytest.raises(MetaInvalidError):
        edit_archive(client, payload)

    assert_no_requests(client)


def test_edit_archive_refuses_a_payload_without_videos() -> None:
    """少发 ``videos`` 不是「不改分 P」，而是把线上分 P 删光——必须提前挡住。"""
    payload = _edit_payload()
    payload.pop("videos")
    client = _StubClient()

    with pytest.raises(MetaInvalidError):
        edit_archive(client, payload)

    assert_no_requests(client)


def test_edit_archive_classifies_a_rejected_response() -> None:
    client = _StubClient([{"code": 21138, "message": "", "data": None}])

    with pytest.raises(SubmitRejectedError) as excinfo:
        edit_archive(client, _edit_payload())

    assert "21138" in excinfo.value.detail


def test_edit_archive_classifies_a_bad_request_response() -> None:
    client = _StubClient([{"code": -400, "message": "请求错误", "data": None}])

    with pytest.raises(MetaInvalidError):
        edit_archive(client, _edit_payload())


# --------------------------------------------------------------------------- #
# 追加分 P：显式不可用
# --------------------------------------------------------------------------- #
def test_append_video_to_archive_refuses_with_an_explanatory_error() -> None:
    client = _StubClient()

    with pytest.raises(ArchiveAppendUnsupportedError) as excinfo:
        append_video_to_archive(client, aid=987, video={"filename": "abc", "desc": ""})

    error = excinfo.value
    # 语义是「能力不可用」，不再借用投稿失败的错误码。
    assert error.code is UploadErrorCode.NOT_SUPPORTED
    assert_no_requests(client)
    # 面向用户的文案要说清「为什么不行」和「去哪儿做」。
    assert "追加分 P" in str(error)
    assert "Cookie" in str(error)
    # 诊断通道要说清缺口本身，便于日后补齐。
    assert error.detail == APPEND_UNSUPPORTED_DETAIL
    assert "access_key" in error.detail
    # 重试永远不会成功，因此不能给出 RETRY。
    assert RecoveryAction.RETRY not in error.recovery_actions
    assert RecoveryAction.CANCEL in error.recovery_actions


def test_append_refusal_is_a_subclass_never_the_base_class() -> None:
    """硬约束：所有异常必须是 ``BiliUploadError`` 的子类，不能直接实例化基类。"""
    client = _StubClient()

    with pytest.raises(BiliUploadError) as excinfo:
        append_video_to_archive(client, aid=987, video={})

    assert type(excinfo.value) is not BiliUploadError
    assert isinstance(excinfo.value, ArchiveAppendUnsupportedError)
    assert_no_requests(client)


def test_a_deleted_archive_is_reported_as_a_missing_resource() -> None:
    """稿件 id 失效不是「稿件提交被拒绝」，重试同一个 aid 也没有意义。"""
    client = _StubClient([{"code": 20001, "message": "稿件不存在", "data": None}])

    with pytest.raises(ResourceNotFoundError) as excinfo:
        edit_archive(client, _edit_payload())

    error = excinfo.value
    assert error.code is UploadErrorCode.RESOURCE_NOT_FOUND
    assert "20001" in error.detail
    assert RecoveryAction.RETRY not in error.recovery_actions
